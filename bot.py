# -*- coding: utf-8 -*-
"""
Telegram-бот записи в барбершоп.
Python 3.10+, aiogram 3.x, SQLite.

Настройки (токен, ID администратора) берутся из файла .env,
который лежит рядом с bot.py. Записи хранятся в barbershop.db там же.
"""

import asyncio
import html
import logging
import os
import re
import sqlite3
import sys
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramUnauthorizedError,
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.utils.token import TokenValidationError
from dotenv import load_dotenv

# ───────────────────────── Пути (явные, для Pydroid 3) ─────────────────────────

# По умолчанию — папка, где лежит bot.py. Если Pydroid её не определяет
# (бот пишет «файл .env не найден»), впишите путь вручную, например:
# PROJECT_DIR = Path("/storage/emulated/0/barbershop_bot")
PROJECT_DIR: Path | None = None

if PROJECT_DIR is not None:
    BASE_DIR = Path(PROJECT_DIR)
else:
    try:
        BASE_DIR = Path(__file__).resolve().parent
    except NameError:  # на случай запуска без файла
        BASE_DIR = Path.cwd()

ENV_PATH = BASE_DIR / ".env"
DB_PATH = BASE_DIR / "barbershop.db"

# ───────────────────────── Настройки барбершопа ─────────────────────────

SERVICES = {  # ключ -> название кнопки
    "cut": "Стрижка",
    "beard": "Борода",
    "combo": "Комплекс",
}
WORK_START = "10:00"      # начало работы
WORK_END = "20:00"        # конец работы (последняя запись должна закончиться к этому времени)
SLOT_MINUTES = 60         # длина одного окна записи
DAYS_AHEAD = 7            # на сколько дней вперёд (включая сегодня)
DAYS_OFF: set[int] = set()  # выходные: 0=Пн ... 6=Вс, например {6}
MAX_ACTIVE_BOOKINGS = 3   # сколько активных записей может быть у одного клиента

WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
BTN_BOOK = "Записаться"
BTN_MY = "Мои записи"
BTN_CANCEL = "Отмена"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


# ───────────────────────── Загрузка конфигурации ─────────────────────────

def load_config() -> tuple[str, int, ZoneInfo | None]:
    if ENV_PATH.is_file():
        # utf-8-sig — чтобы не мешал BOM, который добавляют некоторые Android-редакторы
        load_dotenv(dotenv_path=ENV_PATH, encoding="utf-8-sig")
    else:
        print(f"⚠️  Файл .env не найден по пути:\n    {ENV_PATH}")

    token = (os.getenv("BOT_TOKEN") or "").strip().strip("\"'")
    admin_raw = (os.getenv("ADMIN_ID") or "").strip().strip("\"'")
    if not token or not admin_raw.isdigit():
        sys.exit(
            "❌ Не заданы BOT_TOKEN и/или ADMIN_ID (число).\n"
            f"   Создайте файл по этому пути и заполните его по образцу .env.example:\n   {ENV_PATH}"
        )

    tz = None
    tz_name = (os.getenv("TIMEZONE") or "").strip()
    if tz_name:
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            print(f"⚠️  Часовой пояс «{tz_name}» не найден, беру время телефона. "
                  "Установите пакет tzdata и проверьте название.")
    return token, int(admin_raw), tz


BOT_TOKEN, ADMIN_ID, TZ = load_config()


# ───────────────────────── Время и форматирование ─────────────────────────

def now_local() -> datetime:
    """Текущее время барбершопа (без tzinfo, чтобы сравнивать со слотами)."""
    return datetime.now(TZ).replace(tzinfo=None) if TZ else datetime.now()


def now_str() -> str:
    return now_local().strftime("%Y-%m-%d %H:%M")


def build_slots() -> list[str]:
    start = datetime.strptime(WORK_START, "%H:%M")
    end = datetime.strptime(WORK_END, "%H:%M")
    step = timedelta(minutes=SLOT_MINUTES)
    slots, cur = [], start
    while cur + step <= end:
        slots.append(cur.strftime("%H:%M"))
        cur += step
    return slots


SLOTS = build_slots()


def slot_dt(d: date, t: str) -> datetime:
    return datetime.combine(d, datetime.strptime(t, "%H:%M").time())


def parse_date(s: str) -> date | None:
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def available_dates() -> list[date]:
    today = now_local().date()
    days = [today + timedelta(days=i) for i in range(DAYS_AHEAD)]
    return [d for d in days if d.weekday() not in DAYS_OFF]


def fmt_short(d: date) -> str:
    return f"{WEEKDAYS[d.weekday()]} {d:%d.%m}"


def fmt_full(d: date) -> str:
    return f"{WEEKDAYS[d.weekday()]}, {d:%d.%m.%Y}"


def h(value) -> str:
    """Экранирование пользовательского текста для parse_mode=HTML."""
    return html.escape(str(value), quote=False)


def service_title(key: str) -> str:
    return SERVICES.get(key, key)


# ───────────────────────── Проверка ввода ─────────────────────────

def clean_name(raw: str) -> str | None:
    name = " ".join(raw.split())
    if not 2 <= len(name) <= 40:
        return None
    if not name[0].isalpha():
        return None
    if any(not (c.isalpha() or c in " -'.") for c in name):
        return None
    return name


def normalize_phone(raw: str) -> str | None:
    raw = raw.strip()
    if not re.fullmatch(r"\+?[\d\s\-()]{10,25}", raw):
        return None
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+"):
        return "+" + digits if 10 <= len(digits) <= 15 else None
    if len(digits) == 11 and digits[0] in "78":
        return "+7" + digits[1:]
    if len(digits) == 10:  # номер без кода страны считаем российским
        return "+7" + digits
    return None


# ───────────────────────── База данных (SQLite) ─────────────────────────

@contextmanager
def db():
    # Новое соединение на каждую операцию: просто и безопасно для потоков.
    conn = sqlite3.connect(str(DB_PATH), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    with db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                service TEXT NOT NULL,
                book_date TEXT NOT NULL,   -- YYYY-MM-DD
                book_time TEXT NOT NULL,   -- HH:MM
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL
            )
            """
        )
        # Главная защита: два активных заказа на одно время невозможны
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_active_slot "
            "ON bookings(book_date, book_time) WHERE status = 'active'"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS ix_user ON bookings(user_id, status)")


def busy_times(d_iso: str) -> set[str]:
    with db() as conn:
        rows = conn.execute(
            "SELECT book_time FROM bookings WHERE book_date = ? AND status = 'active'",
            (d_iso,),
        ).fetchall()
    return {r["book_time"] for r in rows}


def create_booking(user_id, username, service, d_iso, t, name, phone, now_s):
    """Возвращает ('ok', id) | ('busy', None) | ('limit', None)."""
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM bookings WHERE user_id = ? AND status = 'active' "
                "AND book_date || ' ' || book_time >= ?",
                (user_id, now_s),
            ).fetchone()[0]
            if cnt >= MAX_ACTIVE_BOOKINGS:
                conn.execute("ROLLBACK")
                return "limit", None
            cur = conn.execute(
                "INSERT INTO bookings (user_id, username, service, book_date, book_time, "
                "name, phone, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                (user_id, username, service, d_iso, t, name, phone, now_s),
            )
            booking_id = cur.lastrowid
            conn.execute("COMMIT")
            return "ok", booking_id
        except sqlite3.IntegrityError:
            conn.execute("ROLLBACK")
            return "busy", None
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def user_bookings(user_id: int, now_s: str) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM bookings WHERE user_id = ? AND status = 'active' "
            "AND book_date || ' ' || book_time >= ? ORDER BY book_date, book_time",
            (user_id, now_s),
        ).fetchall()
    return [dict(r) for r in rows]


def get_booking(booking_id: int, user_id: int) -> dict | None:
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM bookings WHERE id = ? AND user_id = ? AND status = 'active'",
            (booking_id, user_id),
        ).fetchone()
    return dict(row) if row else None


def cancel_booking(booking_id: int, user_id: int) -> dict | None:
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM bookings WHERE id = ? AND user_id = ? AND status = 'active'",
            (booking_id, user_id),
        ).fetchone()
        if row:
            conn.execute("UPDATE bookings SET status = 'cancelled' WHERE id = ?", (booking_id,))
        conn.execute("COMMIT")
    return dict(row) if row else None


def day_bookings(d_iso: str) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM bookings WHERE book_date = ? AND status = 'active' ORDER BY book_time",
            (d_iso,),
        ).fetchall()
    return [dict(r) for r in rows]


async def free_times(d: date) -> list[str]:
    """Свободное время на дату: без занятого и без прошедшего."""
    busy = await asyncio.to_thread(busy_times, d.isoformat())
    now = now_local()
    return [t for t in SLOTS if t not in busy and slot_dt(d, t) > now]


# ───────────────────────── Клавиатуры ─────────────────────────

def chunks(n: int, size: int) -> list[int]:
    return [size] * (n // size) + ([n % size] if n % size else [])


def main_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_BOOK), KeyboardButton(text=BTN_MY)]],
        resize_keyboard=True,
    )


def cancel_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=BTN_CANCEL)]], resize_keyboard=True)


def phone_kb() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📱 Мой номер", request_contact=True)],
            [KeyboardButton(text=BTN_CANCEL)],
        ],
        resize_keyboard=True,
    )


def services_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for key, title in SERVICES.items():
        b.button(text=title, callback_data=f"svc:{key}")
    b.button(text=BTN_CANCEL, callback_data="flow_cancel")
    b.adjust(1)
    return b.as_markup()


def dates_kb() -> InlineKeyboardMarkup:
    days = available_dates()
    b = InlineKeyboardBuilder()
    for d in days:
        b.button(text=fmt_short(d), callback_data=f"date:{d.isoformat()}")
    b.button(text="Назад", callback_data="back:svc")
    b.button(text=BTN_CANCEL, callback_data="flow_cancel")
    b.adjust(*chunks(len(days), 3), 2)
    return b.as_markup()


def times_kb(times: list[str]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for t in times:
        b.button(text=t, callback_data=f"time:{t}")
    b.button(text="Назад", callback_data="back:date")
    b.button(text=BTN_CANCEL, callback_data="flow_cancel")
    b.adjust(*chunks(len(times), 4), 2)
    return b.as_markup()


def confirm_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text="✅ Подтвердить", callback_data="confirm")
    b.button(text=BTN_CANCEL, callback_data="flow_cancel")
    b.adjust(2)
    return b.as_markup()


# ───────────────────────── Тексты ─────────────────────────

def summary(service: str, d: date, t: str, name: str, phone: str) -> str:
    return (
        f"Услуга: <b>{h(service_title(service))}</b>\n"
        f"Дата: {fmt_full(d)}\n"
        f"Время: {t}\n"
        f"Имя: {h(name)}\n"
        f"Телефон: {h(phone)}"
    )


def when_text(b: dict) -> str:
    return f"{fmt_full(date.fromisoformat(b['book_date']))}, {b['book_time']}"


def client_link(b: dict) -> str:
    if b.get("username"):
        return "@" + h(b["username"])
    return f'<a href="tg://user?id={int(b["user_id"])}">профиль</a>'


def admin_text(title: str, b: dict) -> str:
    return (
        f"{title} <b>#{b['id']}</b>\n"
        f"Услуга: {h(service_title(b['service']))}\n"
        f"Когда: {when_text(b)}\n"
        f"Клиент: {h(b['name'])}\n"
        f"Телефон: {h(b['phone'])}\n"
        f"Telegram: {client_link(b)}"
    )


async def notify_admin(bot: Bot, text: str) -> None:
    try:
        await bot.send_message(ADMIN_ID, text)
    except TelegramAPIError as e:
        logging.warning("Не удалось отправить уведомление администратору: %s "
                        "(администратор должен хотя бы раз нажать /start у бота)", e)


async def edit_or_send(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup | None = None) -> None:
    """Редактирует сообщение с кнопкой; если нельзя — отправляет новое."""
    msg = cb.message
    if isinstance(msg, Message):
        try:
            await msg.edit_text(text, reply_markup=kb)
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e):
                return
            logging.warning("edit_text не удался: %s", e)
    await cb.bot.send_message(cb.from_user.id, text, reply_markup=kb)


# ───────────────────────── FSM ─────────────────────────

class Booking(StatesGroup):
    service = State()
    date = State()
    time = State()
    name = State()
    phone = State()
    confirm = State()


router = Router()
router.message.filter(F.chat.type == "private")


async def show_dates(cb: CallbackQuery, state: FSMContext, text: str = "Выберите дату:") -> None:
    if not available_dates():
        await state.clear()
        await edit_or_send(cb, "Запись сейчас недоступна.")
        return
    await state.set_state(Booking.date)
    await edit_or_send(cb, text, dates_kb())


# ───────────────────────── Общие команды ─────────────────────────

@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    text = (
        f"Привет, {h(message.from_user.first_name)}! ✂️\n"
        "Здесь можно записаться в барбершоп, посмотреть свои записи и отменить их."
    )
    if message.from_user.id == ADMIN_ID:
        text += "\n\nАдминистратор: /today — записи на сегодня."
    await message.answer(text, reply_markup=main_kb())


@router.message(Command("cancel"))
@router.message(F.text == BTN_CANCEL)
async def cancel_any(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено. Выберите действие 👇", reply_markup=main_kb())


@router.message(Command("book"))
@router.message(F.text == BTN_BOOK)
async def begin_booking(message: Message, state: FSMContext):
    await state.clear()
    active = await asyncio.to_thread(user_bookings, message.from_user.id, now_str())
    if len(active) >= MAX_ACTIVE_BOOKINGS:
        await message.answer(
            f"У вас уже {len(active)} активных записи — это максимум. "
            "Отмените одну в разделе «Мои записи».",
            reply_markup=main_kb(),
        )
        return
    if not available_dates():
        await message.answer("Запись сейчас недоступна.", reply_markup=main_kb())
        return
    await state.set_state(Booking.service)
    await message.answer("Выберите услугу:", reply_markup=services_kb())


# ───────────────────────── Мои записи ─────────────────────────

async def render_my(user_id: int) -> tuple[str, InlineKeyboardMarkup | None]:
    rows = await asyncio.to_thread(user_bookings, user_id, now_str())
    if not rows:
        return "У вас нет активных записей.", None
    lines = ["<b>Ваши записи:</b>"]
    kb = InlineKeyboardBuilder()
    for i, b in enumerate(rows, 1):
        d = date.fromisoformat(b["book_date"])
        lines.append(f"{i}. {h(service_title(b['service']))} — {fmt_short(d)}, {b['book_time']}")
        kb.button(text=f"✖ {fmt_short(d)} {b['book_time']}", callback_data=f"ask_cancel:{b['id']}")
    kb.adjust(1)
    return "\n".join(lines), kb.as_markup()


@router.message(Command("my"))
@router.message(F.text == BTN_MY)
async def show_my(message: Message):
    text, kb = await render_my(message.from_user.id)
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data.regexp(r"^ask_cancel:\d+$"))
async def ask_cancel(cb: CallbackQuery):
    booking_id = int(cb.data.split(":")[1])
    b = await asyncio.to_thread(get_booking, booking_id, cb.from_user.id)
    if not b:
        await cb.answer("Запись не найдена или уже отменена", show_alert=True)
        text, kb = await render_my(cb.from_user.id)
        await edit_or_send(cb, text, kb)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="Да, отменить", callback_data=f"do_cancel:{booking_id}")
    kb.button(text="Нет", callback_data="back_my")
    kb.adjust(2)
    await cb.answer()
    await edit_or_send(
        cb,
        f"Отменить запись?\nУслуга: <b>{h(service_title(b['service']))}</b>\nКогда: {when_text(b)}",
        kb.as_markup(),
    )


@router.callback_query(F.data == "back_my")
async def back_my(cb: CallbackQuery):
    await cb.answer()
    text, kb = await render_my(cb.from_user.id)
    await edit_or_send(cb, text, kb)


@router.callback_query(F.data.regexp(r"^do_cancel:\d+$"))
async def do_cancel(cb: CallbackQuery):
    booking_id = int(cb.data.split(":")[1])
    b = await asyncio.to_thread(cancel_booking, booking_id, cb.from_user.id)
    if not b:
        await cb.answer("Запись не найдена или уже отменена", show_alert=True)
        text, kb = await render_my(cb.from_user.id)
        await edit_or_send(cb, text, kb)
        return
    await cb.answer("Запись отменена")
    await edit_or_send(
        cb,
        f"✅ Запись отменена:\n{h(service_title(b['service']))}, {when_text(b)}",
    )
    await notify_admin(cb.bot, admin_text("❌ Отмена записи", b))


# ───────────────────────── Администратор ─────────────────────────

@router.message(Command("today"))
async def cmd_today(message: Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("Команда доступна только администратору.")
        return
    today = now_local().date()
    rows = await asyncio.to_thread(day_bookings, today.isoformat())
    if not rows:
        await message.answer(f"На сегодня ({fmt_short(today)}) записей нет.")
        return
    lines = [f"<b>Записи на сегодня, {fmt_short(today)}:</b>"]
    for b in rows:
        who = f" ({'@' + h(b['username'])})" if b.get("username") else ""
        lines.append(
            f"\n<b>{b['book_time']}</b> — {h(service_title(b['service']))}\n"
            f"{h(b['name'])}, {h(b['phone'])}{who}"
        )
    await message.answer("\n".join(lines))


# ───────────────────────── Запись: шаги ─────────────────────────

@router.callback_query(F.data == "flow_cancel")
async def on_flow_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.answer()
    await edit_or_send(cb, "Оформление отменено.")
    await cb.bot.send_message(cb.from_user.id, "Выберите действие 👇", reply_markup=main_kb())


@router.callback_query(Booking.service, F.data.startswith("svc:"))
async def on_service(cb: CallbackQuery, state: FSMContext):
    key = cb.data.split(":", 1)[1]
    if key not in SERVICES:
        await cb.answer("Неизвестная услуга", show_alert=True)
        return
    await state.update_data(service=key)
    await cb.answer()
    await show_dates(cb, state)


@router.callback_query(Booking.date, F.data == "back:svc")
async def back_to_services(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Booking.service)
    await cb.answer()
    await edit_or_send(cb, "Выберите услугу:", services_kb())


@router.callback_query(Booking.date, F.data.startswith("date:"))
async def on_date(cb: CallbackQuery, state: FSMContext):
    d = parse_date(cb.data.split(":", 1)[1])
    if d is None or d not in available_dates():
        await cb.answer("Эта дата недоступна", show_alert=True)
        return
    times = await free_times(d)
    if not times:
        await cb.answer("На этот день свободного времени нет", show_alert=True)
        return
    await state.update_data(date=d.isoformat())
    await state.set_state(Booking.time)
    await cb.answer()
    await edit_or_send(cb, f"Свободное время, {fmt_short(d)}:", times_kb(times))


@router.callback_query(Booking.time, F.data == "back:date")
async def back_to_dates(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await show_dates(cb, state)


@router.callback_query(Booking.time, F.data.regexp(r"^time:\d\d:\d\d$"))
async def on_time(cb: CallbackQuery, state: FSMContext):
    t = cb.data[len("time:"):]
    data = await state.get_data()
    d = parse_date(data.get("date", ""))
    if d is None or data.get("service") not in SERVICES:
        await state.clear()
        await cb.answer("Сессия устарела. Нажмите «Записаться».", show_alert=True)
        return

    times = await free_times(d)
    if t not in times:  # занято или уже прошло
        await cb.answer("Это время уже недоступно", show_alert=True)
        if times:
            await edit_or_send(cb, f"Свободное время, {fmt_short(d)}:", times_kb(times))
        else:
            await show_dates(cb, state, "На этот день времени не осталось. Выберите дату:")
        return

    await state.update_data(time=t)
    await cb.answer()

    # Имя и телефон уже введены (например, время заняли, пока клиент думал) — сразу на проверку
    if data.get("name") and data.get("phone"):
        await state.set_state(Booking.confirm)
        await edit_or_send(
            cb,
            "<b>Проверьте запись</b>\n"
            + summary(data["service"], d, t, data["name"], data["phone"]),
            confirm_kb(),
        )
        return

    await state.set_state(Booking.name)
    await edit_or_send(
        cb,
        f"Услуга: <b>{h(service_title(data['service']))}</b>\nДата: {fmt_full(d)}\nВремя: {t}",
    )
    await cb.bot.send_message(cb.from_user.id, "Как вас зовут?", reply_markup=cancel_kb())


@router.message(Booking.name)
async def on_name(message: Message, state: FSMContext):
    name = clean_name(message.text or "")
    if not name:
        await message.answer("Введите имя буквами, от 2 до 40 символов. Например: Иван")
        return
    await state.update_data(name=name)
    await state.set_state(Booking.phone)
    await message.answer(
        "Отправьте номер телефона, например +7 999 123-45-67, "
        "или нажмите «Мой номер».",
        reply_markup=phone_kb(),
    )


@router.message(Booking.phone)
async def on_phone(message: Message, state: FSMContext):
    if message.contact:
        raw = message.contact.phone_number or ""
        if not raw.startswith("+"):
            raw = "+" + raw
    else:
        raw = message.text or ""
    phone = normalize_phone(raw)
    if not phone:
        await message.answer(
            "Не получилось разобрать номер. Пример: +7 999 123-45-67 или 8 999 123 45 67"
        )
        return

    data = await state.get_data()
    d = parse_date(data.get("date", ""))
    if d is None or data.get("service") not in SERVICES or data.get("time") not in SLOTS:
        await state.clear()
        await message.answer("Сессия устарела. Нажмите «Записаться».", reply_markup=main_kb())
        return

    await state.update_data(phone=phone)
    await state.set_state(Booking.confirm)
    await message.answer("Номер принят ✅", reply_markup=ReplyKeyboardRemove())
    await message.answer(
        "<b>Проверьте запись</b>\n"
        + summary(data["service"], d, data["time"], data["name"], phone),
        reply_markup=confirm_kb(),
    )


@router.callback_query(Booking.confirm, F.data == "confirm")
async def on_confirm(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    d = parse_date(data.get("date", ""))
    service, t = data.get("service"), data.get("time")
    name, phone = data.get("name"), data.get("phone")
    if not (d and service in SERVICES and t in SLOTS and name and phone):
        await state.clear()
        await cb.answer("Сессия устарела. Нажмите «Записаться».", show_alert=True)
        return

    await state.set_state(None)  # защита от двойного нажатия; данные сохраняются

    if slot_dt(d, t) <= now_local():
        await cb.answer("Это время уже прошло", show_alert=True)
        await show_dates(cb, state, "Это время уже прошло. Выберите другое:")
        return

    status, booking_id = await asyncio.to_thread(
        create_booking, cb.from_user.id, cb.from_user.username, service,
        d.isoformat(), t, name, phone, now_str(),
    )

    if status == "limit":
        await state.clear()
        await cb.answer("Достигнут лимит активных записей", show_alert=True)
        await edit_or_send(
            cb, "У вас уже максимум активных записей. Отмените одну в разделе «Мои записи»."
        )
        await cb.bot.send_message(cb.from_user.id, "Выберите действие 👇", reply_markup=main_kb())
        return

    if status == "busy":
        await cb.answer("Это время только что заняли", show_alert=True)
        await show_dates(cb, state, "Это время только что заняли. Выберите другое:")
        return

    await state.clear()
    await cb.answer("Запись создана")
    await edit_or_send(
        cb,
        "✅ <b>Вы записаны!</b>\n"
        + summary(service, d, t, name, phone)
        + "\n\nОтменить запись можно в разделе «Мои записи».",
    )
    await cb.bot.send_message(cb.from_user.id, "Ждём вас! ✂️", reply_markup=main_kb())

    booking = {
        "id": booking_id, "user_id": cb.from_user.id, "username": cb.from_user.username,
        "service": service, "book_date": d.isoformat(), "book_time": t,
        "name": name, "phone": phone,
    }
    await notify_admin(cb.bot, admin_text("🆕 Новая запись", booking))


# ───────────────────────── Запасные обработчики (в самом конце) ─────────────────────────

@router.callback_query()
async def stale_callback(cb: CallbackQuery):
    await cb.answer("Кнопка устарела. Нажмите «Записаться».", show_alert=True)


@router.message()
async def fallback(message: Message):
    await message.answer("Не понял вас. Выберите действие в меню 👇", reply_markup=main_kb())


# ───────────────────────── Запуск ─────────────────────────

async def main() -> None:
    init_db()
    logging.info("Файл .env: %s", ENV_PATH)
    logging.info("База данных: %s", DB_PATH)

    try:
        bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    except TokenValidationError:
        sys.exit("❌ BOT_TOKEN в .env выглядит неверно. Скопируйте токен из @BotFather целиком.")

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    logging.info("Подключаюсь к Telegram...")
    try:
        me = await bot.get_me()
    except TelegramUnauthorizedError:
        await bot.session.close()
        sys.exit("❌ Telegram не принял токен. Проверьте BOT_TOKEN в .env.")
    except TelegramNetworkError as e:
        await bot.session.close()
        sys.exit(f"❌ Нет связи с Telegram ({e}).\n   Проверьте интернет и запустите бота снова.")

    user_commands = [
        BotCommand(command="start", description="Меню"),
        BotCommand(command="book", description="Записаться"),
        BotCommand(command="my", description="Мои записи"),
        BotCommand(command="cancel", description="Отменить ввод"),
    ]
    await bot.delete_webhook()
    await bot.set_my_commands(user_commands)
    try:
        await bot.set_my_commands(
            user_commands + [BotCommand(command="today", description="Записи на сегодня")],
            scope=BotCommandScopeChat(chat_id=ADMIN_ID),
        )
    except TelegramAPIError as e:
        logging.warning("Команды администратора не установлены: %s", e)

    logging.info("Бот запущен: @%s", me.username)
    try:
        # handle_signals=False — чтобы не падать там, где нельзя ставить обработчики сигналов
        await dp.start_polling(
            bot,
            allowed_updates=dp.resolve_used_update_types(),
            handle_signals=False,
        )
    finally:
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("Бот остановлен")
