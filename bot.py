import asyncio
import html
import logging
from logging.handlers import RotatingFileHandler
import os
import random
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

# --- НАСТРОЙКИ ПО УМОЛЧАНИЮ ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "ВСТАВЬТЕ_ВАШ_ТОКЕН_ОТ_BOTFATHER")
DB_PATH = os.getenv("DB_PATH", "reading_club.db")
LOG_FILE = os.getenv("LOG_FILE", "bot.log")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

DEFAULT_UTC_OFFSET = 5       # UTC+5
DEFAULT_DEADLINE_HOUR = 0    # 00:00
DEFAULT_DEADLINE_MINUTE = 0
DEFAULT_REMIND_HOURS = 2     # за 2 часа до дедлайна


# --- НАСТРОЙКА ЛОГИРОВАНИЯ ---
def setup_logging() -> logging.Logger:
    level = getattr(logging, LOG_LEVEL, logging.INFO)
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    file_handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=5 * 1024 * 1024,  # 5 МБ на файл
        backupCount=3,             # хранить до 3 старых файлов (bot.log.1 .. .3)
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    root_logger.handlers.clear()
    root_logger.addHandler(console_handler)
    root_logger.addHandler(file_handler)

    # Убираем ежеминутный служебный спам от планировщика
    logging.getLogger("apscheduler").setLevel(logging.WARNING)

    return logging.getLogger("reading_club_bot")


logger = setup_logging()

# --- ФРАЗЫ ДЛЯ ПОДДЕРЖКИ ---
CHECKIN_PHRASES = [
    "Молодец! Так держать! 🔥",
    "Красавчик! +10 минут в копилку команды 💪",
    "Отличная работа! Книга сама себя не прочитает 📖",
    "Супер! Ещё один шаг к нашему голу ⚽️",
    "Вперёд! Отличный темп 🚀",
    "Умничка! Команда тобой гордится 👏",
    "Засчитано! Мозг скажет спасибо 🧠",
    "Есть контакт! Продолжаем в том же духе ✨",
    "Браво! Лень сегодня не пройдёт 🛡️",
]

REMINDER_PHRASES = [
    "Вперёд, ребята! Чуть-чуть осталось — не дадим лени забить гол! ⚽️",
    "Давай, всего 10 минут! Команда верит в вас 💪",
    "Финишная прямая! Хватайте книгу, вы точно успеете 📖",
    "Эй, чемпионы! Осталось немного времени — давайте доведём день до победы 🏆",
    "Не сдаёмся! 10 минут чтения — и гол точно наш 🔥",
    "Последний рывок! Открываем страницы и спасаем счёт 🚀",
    "Ребята, поднажмём! Вся команда ждёт ваших отметок 🙌",
    "Десять минут пролетят незаметно, а победа останется с нами! Вперёд! ✨",
]


# --- РАБОТА С БАЗОЙ ДАННЫХ ---
def ensure_column(conn: sqlite3.Connection, table: str, column: str, col_type: str):
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")
        logger.info("DB migration: добавлена колонка %s.%s (%s)", table, column, col_type)


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(f"""
            CREATE TABLE IF NOT EXISTS chats (
                chat_id INTEGER PRIMARY KEY,
                our_score INTEGER DEFAULT 0,
                their_score INTEGER DEFAULT 0,
                utc_offset INTEGER DEFAULT {DEFAULT_UTC_OFFSET},
                deadline_hour INTEGER DEFAULT {DEFAULT_DEADLINE_HOUR},
                deadline_minute INTEGER DEFAULT {DEFAULT_DEADLINE_MINUTE},
                remind_hours INTEGER DEFAULT {DEFAULT_REMIND_HOURS},
                last_reminded_day TEXT,
                last_tallied_day TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS members (
                chat_id INTEGER,
                user_id INTEGER,
                full_name TEXT,
                frozen_until TEXT,
                last_page INTEGER,
                PRIMARY KEY (chat_id, user_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS checkins (
                chat_id INTEGER,
                user_id INTEGER,
                check_date TEXT,
                page INTEGER,
                PRIMARY KEY (chat_id, user_id, check_date)
            )
        """)
        # Автомиграция для уже существующей БД
        ensure_column(conn, "members", "last_page", "INTEGER")
        ensure_column(conn, "checkins", "page", "INTEGER")
    logger.info("База данных инициализирована: %s", DB_PATH)


def ensure_chat(chat_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute("INSERT OR IGNORE INTO chats (chat_id) VALUES (?)", (chat_id,))
        if cur.rowcount > 0:
            logger.info("Зарегистрирован новый чат: chat_id=%s", chat_id)


def get_chat_settings(chat_id: int) -> dict:
    ensure_chat(chat_id)
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            """
            SELECT our_score, their_score, utc_offset, deadline_hour,
                   deadline_minute, remind_hours, last_reminded_day, last_tallied_day
            FROM chats WHERE chat_id = ?
            """,
            (chat_id,),
        ).fetchone()
    return {
        "our_score": row[0],
        "their_score": row[1],
        "utc_offset": row[2],
        "deadline_hour": row[3],
        "deadline_minute": row[4],
        "remind_hours": row[5],
        "last_reminded_day": row[6],
        "last_tallied_day": row[7],
    }


def get_local_now(utc_offset: int) -> datetime:
    return datetime.now(timezone(timedelta(hours=utc_offset)))


def get_next_deadline(now_local: datetime, d_hour: int, d_minute: int) -> datetime:
    deadline_today = now_local.replace(hour=d_hour, minute=d_minute, second=0, microsecond=0)
    if now_local < deadline_today:
        return deadline_today
    return deadline_today + timedelta(days=1)


def get_current_round_key(chat_id: int) -> str:
    cfg = get_chat_settings(chat_id)
    now_local = get_local_now(cfg["utc_offset"])
    next_dl = get_next_deadline(now_local, cfg["deadline_hour"], cfg["deadline_minute"])
    return next_dl.strftime("%Y-%m-%d")


def format_utc(offset: int) -> str:
    sign = "+" if offset >= 0 else ""
    return f"UTC{sign}{offset}"


def mention(user_id: int, full_name: str) -> str:
    return f'<a href="tg://user?id={user_id}">{html.escape(full_name)}</a>'


def read_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📖 Я прочитал(а) 10 минут!", callback_data="mark_read")]
        ]
    )


def get_day_progress(chat_id: int, round_key: str):
    cfg = get_chat_settings(chat_id)
    with sqlite3.connect(DB_PATH) as conn:
        members = conn.execute(
            "SELECT user_id, full_name, frozen_until, last_page FROM members WHERE chat_id = ?",
            (chat_id,),
        ).fetchall()
        checked_map = {
            row[0]: row[1]
            for row in conn.execute(
                "SELECT user_id, page FROM checkins WHERE chat_id = ? AND check_date = ?",
                (chat_id, round_key),
            ).fetchall()
        }

    done, pending, frozen = [], [], []
    for uid, name, frozen_until, last_page in members:
        if frozen_until and frozen_until >= round_key:
            frozen.append((uid, name, frozen_until))
        elif uid in checked_map:
            done.append((uid, name, checked_map[uid]))
        else:
            pending.append((uid, name, last_page))

    return done, pending, frozen, (cfg["our_score"], cfg["their_score"])


# --- ОБРАБОТЧИКИ КОМАНД ---
dp = Dispatcher()


@dp.error()
async def on_error(event: ErrorEvent):
    logger.exception(
        "Необработанная ошибка при обработке update_id=%s",
        getattr(event.update, "update_id", None),
        exc_info=event.exception,
    )


@dp.message(Command("start", "help"))
async def cmd_help(message: Message):
    logger.info(
        "Команда /help | chat_id=%s | user_id=%s (%s)",
        message.chat.id,
        message.from_user.id,
        message.from_user.full_name,
    )
    await message.answer(
        "📖 <b>Читательский клуб — справка по боту</b>\n\n"
        "Каждый день читаем по 10 минут и играем командный матч против лени:\n"
        "• Все активные участники отметились до дедлайна — <b>гол нам (+1)</b> ⚽️\n"
        "• Кто-то не успел — <b>гол пропускаем (+1 лени)</b> 🥅\n"
        "• Перед дедлайном бот сам тегает тех, кто ещё не отметился.\n\n"
        "<b>👤 Команды для участников:</b>\n"
        "<code>/join</code> — вступить в состав клуба\n"
        "<code>/read</code> — отметиться за сегодня (или кнопка под сообщением)\n"
        "<code>/read 145</code> — отметиться и сохранить страницу (закладку)\n"
        "<code>/status</code> — счёт, кто прочитал, закладки и замороженные\n"
        "<code>/freeze</code> — заморозить участие бессрочно\n"
        "<code>/freeze 3</code> — заморозить участие на 3 дня (1–365)\n"
        "<code>/unfreeze</code> — вернуться из заморозки\n"
        "<code>/leave</code> — выйти из состава клуба\n\n"
        "<b>⚙️ Настройки группы (общие для чата):</b>\n"
        "<code>/settings</code> — посмотреть текущие настройки\n"
        "<code>/set_tz +5</code> — часовой пояс (от -12 до +14 UTC)\n"
        "<code>/set_deadline 00:00</code> — время дедлайна (ЧЧ:ММ)\n"
        "<code>/set_remind 2</code> — за сколько часов до дедлайна напоминать (1–12)\n"
        "<code>/set_score 5:2</code> — установить текущий счёт вручную\n"
        "<code>/reset_score</code> — сбросить счёт до 0:0"
    )


@dp.message(Command("join"))
async def cmd_join(message: Message):
    chat_id = message.chat.id
    user = message.from_user
    ensure_chat(chat_id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO members (chat_id, user_id, full_name, frozen_until)
            VALUES (?, ?, ?, NULL)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET full_name = excluded.full_name
            """,
            (chat_id, user.id, user.full_name),
        )
    logger.info("Участник вступил в клуб | chat_id=%s | user_id=%s (%s)", chat_id, user.id, user.full_name)
    await message.answer(
        f"✅ {mention(user.id, user.full_name)} теперь в составе читательского клуба!",
        reply_markup=read_keyboard(),
    )


@dp.message(Command("leave"))
async def cmd_leave(message: Message):
    chat_id = message.chat.id
    user = message.from_user
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "DELETE FROM members WHERE chat_id = ? AND user_id = ?",
            (chat_id, user.id),
        )
    logger.info("Участник вышел из клуба | chat_id=%s | user_id=%s (%s)", chat_id, user.id, user.full_name)
    await message.answer(
        f"👋 {mention(user.id, user.full_name)} вышел(а) из ежедневного зачёта."
    )


@dp.message(Command("freeze"))
async def cmd_freeze(message: Message, command: CommandObject):
    chat_id = message.chat.id
    user = message.from_user
    round_key = get_current_round_key(chat_id)

    with sqlite3.connect(DB_PATH) as conn:
        is_member = conn.execute(
            "SELECT 1 FROM members WHERE chat_id = ? AND user_id = ?",
            (chat_id, user.id),
        ).fetchone()
        if not is_member:
            await message.answer("Сначала вступи в состав командой /join.")
            return

        if command.args:
            try:
                days = int(command.args.strip())
                if days < 1 or days > 365:
                    raise ValueError
            except ValueError:
                await message.answer("Укажите число дней от 1 до 365, например: <code>/freeze 3</code>")
                return
            end_date = datetime.strptime(round_key, "%Y-%m-%d") + timedelta(days=days - 1)
            frozen_until = end_date.strftime("%Y-%m-%d")
            info = f"на {days} дн. (до {frozen_until} включительно)"
        else:
            frozen_until = "9999-12-31"
            info = "бессрочно (до команды /unfreeze)"

        conn.execute(
            "UPDATE members SET frozen_until = ? WHERE chat_id = ? AND user_id = ?",
            (frozen_until, chat_id, user.id),
        )

    logger.info(
        "Заморозка | chat_id=%s | user_id=%s (%s) | frozen_until=%s",
        chat_id,
        user.id,
        user.full_name,
        frozen_until,
    )
    await message.answer(
        f"❄️ {mention(user.id, user.full_name)} заморозил(а) участие {info}. Команду это не подведёт!"
    )


@dp.message(Command("unfreeze"))
async def cmd_unfreeze(message: Message):
    chat_id = message.chat.id
    user = message.from_user
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE members SET frozen_until = NULL WHERE chat_id = ? AND user_id = ?",
            (chat_id, user.id),
        )
    logger.info("Разморозка | chat_id=%s | user_id=%s (%s)", chat_id, user.id, user.full_name)
    await message.answer(
        f"🔥 {mention(user.id, user.full_name)} снова в строю! Удачного чтения!",
        reply_markup=read_keyboard(),
    )


async def process_checkin(
    chat_id: int,
    user_id: int,
    full_name: str,
    page: Optional[int] = None,
) -> str:
    round_key = get_current_round_key(chat_id)
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT frozen_until FROM members WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        ).fetchone()
        if not row:
            return "Сначала вступи в состав командой /join."

        # Если участник был заморожен, но всё равно прочитал — размораживаем его
        if row[0] and row[0] >= round_key:
            conn.execute(
                "UPDATE members SET frozen_until = NULL WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            )
            logger.info(
                "Авторазморозка при отметке | chat_id=%s | user_id=%s (%s)",
                chat_id,
                user_id,
                full_name,
            )

        already = conn.execute(
            "SELECT 1 FROM checkins WHERE chat_id = ? AND user_id = ? AND check_date = ?",
            (chat_id, user_id, round_key),
        ).fetchone()

        if already:
            if page is not None:
                conn.execute(
                    "UPDATE checkins SET page = ? WHERE chat_id = ? AND user_id = ? AND check_date = ?",
                    (page, chat_id, user_id, round_key),
                )
                conn.execute(
                    "UPDATE members SET last_page = ? WHERE chat_id = ? AND user_id = ?",
                    (page, chat_id, user_id),
                )
                logger.info(
                    "Обновлена закладка | chat_id=%s | round=%s | user_id=%s (%s) | page=%s",
                    chat_id,
                    round_key,
                    user_id,
                    full_name,
                    page,
                )
                return f"🔖 {mention(user_id, full_name)}, обновил(а) закладку: <b>стр. {page}</b>"
            return (
                f"{mention(user_id, full_name)}, твоя отметка на сегодня уже засчитана 👍\n"
                f"<i>Чтобы сохранить страницу, отправь например <code>/read 145</code></i>"
            )

        conn.execute(
            "INSERT INTO checkins (chat_id, user_id, check_date, page) VALUES (?, ?, ?, ?)",
            (chat_id, user_id, round_key, page),
        )
        if page is not None:
            conn.execute(
                "UPDATE members SET last_page = ? WHERE chat_id = ? AND user_id = ?",
                (page, chat_id, user_id),
            )

    done, pending, _, _ = get_day_progress(chat_id, round_key)
    total = len(done) + len(pending)
    praise = random.choice(CHECKIN_PHRASES)
    page_note = f" (стр. <b>{page}</b>)" if page is not None else ""

    logger.info(
        "Отметка о чтении | chat_id=%s | round=%s | user_id=%s (%s) | page=%s | progress=%s/%s",
        chat_id,
        round_key,
        user_id,
        full_name,
        page,
        len(done),
        total,
    )

    if not pending:
        return (
            f"📖 {mention(user_id, full_name)} отметился(лась){page_note}! ({len(done)}/{total})\n"
            f"{praise}\n\n"
            f"🔥 <b>Вся активная команда в сборе!</b> На дедлайне засчитаем нам гол ⚽️"
        )
    return f"📖 {mention(user_id, full_name)} прочитал(а) 10 минут{page_note}! ({len(done)}/{total})\n{praise}"


@dp.message(Command("read"))
async def cmd_read(message: Message, command: CommandObject):
    page: Optional[int] = None
    if command.args:
        raw = (
            command.args.strip()
            .lower()
            .replace("стр.", "")
            .replace("стр", "")
            .replace("с.", "")
            .strip()
        )
        try:
            page = int(raw)
            if page < 1 or page > 100000:
                raise ValueError
        except ValueError:
            await message.answer(
                "Укажите номер страницы целым числом, например: <code>/read 145</code> "
                "(или просто <code>/read</code> без номера)."
            )
            return

    text = await process_checkin(
        message.chat.id, message.from_user.id, message.from_user.full_name, page=page
    )
    await message.answer(text)


@dp.callback_query(F.data == "mark_read")
async def cb_mark_read(callback: CallbackQuery):
    text = await process_checkin(
        callback.message.chat.id, callback.from_user.id, callback.from_user.full_name
    )
    await callback.answer("Засчитано!")
    await callback.message.answer(text)


@dp.message(Command("status"))
async def cmd_status(message: Message):
    round_key = get_current_round_key(message.chat.id)
    done, pending, frozen, (our, their) = get_day_progress(message.chat.id, round_key)

    if not done and not pending and not frozen:
        await message.answer("В клубе пока никого нет. Вступайте командой /join!")
        return

    done_list = (
        ", ".join(
            f"{html.escape(name)} (стр. {page})" if page is not None else html.escape(name)
            for _, name, page in done
        )
        or "пока никто"
    )
    pending_list = (
        ", ".join(
            f"{html.escape(name)} (закладка: стр. {last_page})"
            if last_page is not None
            else html.escape(name)
            for _, name, last_page in pending
        )
        or "все отметились!"
    )

    text = (
        f"⚽️ <b>Счёт матча:</b> Мы {our} : {their} Лень\n\n"
        f"✅ <b>Прочитали ({len(done)}):</b> {done_list}\n"
        f"⏳ <b>Ждём ({len(pending)}):</b> {pending_list}"
    )
    if frozen:
        frozen_list = ", ".join(html.escape(name) for _, name, _ in frozen)
        text += f"\n❄️ <b>На заморозке ({len(frozen)}):</b> {frozen_list}"

    await message.answer(text, reply_markup=read_keyboard())


@dp.message(Command("settings"))
async def cmd_settings(message: Message):
    cfg = get_chat_settings(message.chat.id)
    await message.answer(
        f"⚙️ <b>Настройки клуба:</b>\n"
        f"🌍 Часовой пояс: <b>{format_utc(cfg['utc_offset'])}</b>\n"
        f"⏰ Дедлайн: <b>{cfg['deadline_hour']:02d}:{cfg['deadline_minute']:02d}</b>\n"
        f"🔔 Напоминание: за <b>{cfg['remind_hours']} ч.</b> до дедлайна\n\n"
        f"Изменить:\n"
        f"<code>/set_tz +5</code> — часовой пояс\n"
        f"<code>/set_deadline 23:30</code> — время дедлайна\n"
        f"<code>/set_remind 2</code> — за сколько часов напоминать\n"
        f"<code>/set_score 5:2</code> — задать текущий счёт"
    )


@dp.message(Command("set_tz"))
async def cmd_set_tz(message: Message, command: CommandObject):
    if not command.args:
        await message.answer("Укажите смещение от UTC, например: <code>/set_tz +5</code> или <code>/set_tz +3</code>")
        return
    try:
        offset = int(command.args.strip().replace("UTC", "").replace("utc", ""))
        if offset < -12 or offset > 14:
            raise ValueError
    except ValueError:
        await message.answer("Неверный формат. Введите целое число от -12 до +14, например: <code>/set_tz +5</code>")
        return

    ensure_chat(message.chat.id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE chats SET utc_offset = ? WHERE chat_id = ?", (offset, message.chat.id))
    logger.info(
        "Изменён часовой пояс | chat_id=%s | by user_id=%s | utc=%s",
        message.chat.id,
        message.from_user.id,
        format_utc(offset),
    )
    await message.answer(f"🌍 Часовой пояс обновлён: <b>{format_utc(offset)}</b>")


@dp.message(Command("set_deadline"))
async def cmd_set_deadline(message: Message, command: CommandObject):
    if not command.args or ":" not in command.args:
        await message.answer("Укажите время в формате ЧЧ:ММ, например: <code>/set_deadline 23:00</code> или <code>/set_deadline 00:00</code>")
        return
    try:
        h_str, m_str = command.args.strip().split(":", 1)
        hour, minute = int(h_str), int(m_str)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError
    except ValueError:
        await message.answer("Неверное время. Пример: <code>/set_deadline 23:30</code>")
        return

    ensure_chat(message.chat.id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE chats SET deadline_hour = ?, deadline_minute = ? WHERE chat_id = ?",
            (hour, minute, message.chat.id),
        )
    logger.info(
        "Изменён дедлайн | chat_id=%s | by user_id=%s | deadline=%02d:%02d",
        message.chat.id,
        message.from_user.id,
        hour,
        minute,
    )
    await message.answer(f"⏰ Новый дедлайн установлен на <b>{hour:02d}:{minute:02d}</b>")


@dp.message(Command("set_remind"))
async def cmd_set_remind(message: Message, command: CommandObject):
    if not command.args:
        await message.answer("Укажите количество часов до дедлайна, например: <code>/set_remind 2</code>")
        return
    try:
        hours = int(command.args.strip())
        if not (1 <= hours <= 12):
            raise ValueError
    except ValueError:
        await message.answer("Введите число от 1 до 12, например: <code>/set_remind 3</code>")
        return

    ensure_chat(message.chat.id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE chats SET remind_hours = ? WHERE chat_id = ?", (hours, message.chat.id))
    logger.info(
        "Изменён интервал напоминания | chat_id=%s | by user_id=%s | remind_hours=%s",
        message.chat.id,
        message.from_user.id,
        hours,
    )
    await message.answer(f"🔔 Напоминание будет приходить за <b>{hours} ч.</b> до дедлайна.")


@dp.message(Command("set_score"))
async def cmd_set_score(message: Message, command: CommandObject):
    if not command.args:
        await message.answer(
            "Укажите счёт в формате <code>/set_score 5:2</code> или <code>/set_score 5 2</code>"
        )
        return

    parts = command.args.strip().replace(":", " ").split()
    if len(parts) != 2:
        await message.answer(
            "Нужно два числа (наш счёт и счёт лени). Пример: <code>/set_score 5:2</code>"
        )
        return

    try:
        our, their = int(parts[0]), int(parts[1])
        if our < 0 or their < 0:
            raise ValueError
    except ValueError:
        await message.answer(
            "Счёт должен состоять из целых чисел не меньше 0. Пример: <code>/set_score 5:2</code>"
        )
        return

    ensure_chat(message.chat.id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE chats SET our_score = ?, their_score = ? WHERE chat_id = ?",
            (our, their, message.chat.id),
        )
    logger.info(
        "Счёт установлен вручную | chat_id=%s | by user_id=%s | score=%s:%s",
        message.chat.id,
        message.from_user.id,
        our,
        their,
    )
    await message.answer(f"📊 Счёт обновлён: <b>Мы {our} : {their} Лень</b>")


@dp.message(Command("reset_score"))
async def cmd_reset_score(message: Message):
    ensure_chat(message.chat.id)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE chats SET our_score = 0, their_score = 0 WHERE chat_id = ?",
            (message.chat.id,),
        )
    logger.info("Счёт сброшен до 0:0 | chat_id=%s | by user_id=%s", message.chat.id, message.from_user.id)
    await message.answer("🔄 Счёт сброшен до 0 : 0. Новый матч начался!")


# --- ПЛАНИРОВЩИК (ПРОВЕРКА КАЖДУЮ МИНУТУ) ---
async def check_schedules(bot: Bot):
    with sqlite3.connect(DB_PATH) as conn:
        chat_ids = [row[0] for row in conn.execute("SELECT chat_id FROM chats").fetchall()]

    for chat_id in chat_ids:
        try:
            cfg = get_chat_settings(chat_id)
            now_local = get_local_now(cfg["utc_offset"])
            d_hour, d_min = cfg["deadline_hour"], cfg["deadline_minute"]

            # 1. Проверка дедлайна (подведение итогов)
            if now_local.hour == d_hour and now_local.minute == d_min:
                ended_round = now_local.strftime("%Y-%m-%d")
                if cfg["last_tallied_day"] != ended_round:
                    await run_tally(bot, chat_id, ended_round)

            # 2. Проверка времени напоминания
            next_dl = get_next_deadline(now_local, d_hour, d_min)
            remind_dt = next_dl - timedelta(hours=cfg["remind_hours"])
            if (
                now_local.year == remind_dt.year
                and now_local.month == remind_dt.month
                and now_local.day == remind_dt.day
                and now_local.hour == remind_dt.hour
                and now_local.minute == remind_dt.minute
            ):
                round_key = next_dl.strftime("%Y-%m-%d")
                if cfg["last_reminded_day"] != round_key:
                    await run_reminder(bot, chat_id, round_key, cfg["remind_hours"])
        except Exception:
            logger.exception("Ошибка планировщика для chat_id=%s", chat_id)


async def run_reminder(bot: Bot, chat_id: int, round_key: str, remind_hours: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE chats SET last_reminded_day = ? WHERE chat_id = ?", (round_key, chat_id))

    _, pending, _, _ = get_day_progress(chat_id, round_key)
    if not pending:
        logger.info("Напоминание пропущено (все отметились) | chat_id=%s | round=%s", chat_id, round_key)
        return

    tags = ", ".join(mention(uid, name) for uid, name, _ in pending)
    phrase = random.choice(REMINDER_PHRASES)
    try:
        await bot.send_message(
            chat_id,
            f"⏰ <b>До дедлайна осталось {remind_hours} ч.!</b>\n"
            f"{phrase}\n\n"
            f"Ещё ждём отметку от:\n{tags}",
            reply_markup=read_keyboard(),
        )
        logger.info(
            "Отправлено напоминание | chat_id=%s | round=%s | pending_count=%s",
            chat_id,
            round_key,
            len(pending),
        )
    except Exception:
        logger.exception("Ошибка отправки напоминания для chat_id=%s", chat_id)


async def run_tally(bot: Bot, chat_id: int, ended_round: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE chats SET last_tallied_day = ? WHERE chat_id = ?", (ended_round, chat_id))

    done, pending, _, (our, their) = get_day_progress(chat_id, ended_round)
    if not done and not pending:
        logger.info("Итоги пропущены (нет активных участников) | chat_id=%s | round=%s", chat_id, ended_round)
        return

    if not pending:
        our += 1
        outcome = "OUR_GOAL"
        text = (
            f"⚽️ <b>ГООООЛ! Мы забили!</b>\n"
            f"Вся активная команда прочитала свои 10 минут. Красавцы!\n\n"
            f"📊 <b>Текущий счёт:</b> Мы {our} : {their} Лень"
        )
    else:
        their += 1
        outcome = "THEIR_GOAL"
        missed = ", ".join(html.escape(name) for _, name, _ in pending)
        text = (
            f"🥅 <b>Нам забили гол...</b>\n"
            f"Не успели отметиться: {missed}\n\n"
            f"📊 <b>Текущий счёт:</b> Мы {our} : {their} Лень"
        )

    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE chats SET our_score = ?, their_score = ? WHERE chat_id = ?",
            (our, their, chat_id),
        )

    logger.info(
        "Подведены итоги дня | chat_id=%s | round=%s | outcome=%s | score=%s:%s | done=%s | missed=%s",
        chat_id,
        ended_round,
        outcome,
        our,
        their,
        len(done),
        len(pending),
    )

    try:
        await bot.send_message(chat_id, text, reply_markup=read_keyboard())
    except Exception:
        logger.exception("Ошибка отправки итогов дня для chat_id=%s", chat_id)


# --- ЗАПУСК ---
async def main():
    logger.info("Запуск Reading Club Bot (log_file=%s, log_level=%s)", LOG_FILE, LOG_LEVEL)
    init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))

    scheduler = AsyncIOScheduler()
    scheduler.add_job(check_schedules, IntervalTrigger(minutes=1), args=[bot])
    scheduler.start()
    logger.info("Планировщик запущен (интервал проверки: 1 мин.)")

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()
        logger.info("Бот остановлен")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Получен сигнал завершения работы")
