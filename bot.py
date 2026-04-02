import asyncio
import html
import logging
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, KeyboardButton, Message, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder

# =========================================================
# НАСТРОЙКИ - ВСЕ В ОДНОМ ФАЙЛЕ
# =========================================================
BOT_TOKEN = "8731355621:AAGBnukT61jO9OOjZFepx_Tqgk1-w3n1gg4"
ADMIN_IDS = [626387429]
ADMIN_GROUP_IDS = [5104133949]
WITHDRAW_CHANNEL_ID = -1003785698154
DB_PATH = "bot.db"
BOT_USERNAME_FALLBACK = "esim_service_bot"

MIN_WITHDRAW = 10.0
DEFAULT_HOLD_MINUTES = 15
DEFAULT_TREASURY_BALANCE = 0.0

CRYPTOBOT_PAYOUT_MODE = "manual_treasury"

OPERATORS = {
    "mts": {"title": "МТС", "price": 4.00, "command": "/mts"},
    "bil": {"title": "Билайн", "price": 4.50, "command": "/bil"},
    "mega": {"title": "Мегафон", "price": 5.00, "command": "/mega"},
    "t2": {"title": "Tele2", "price": 4.20, "command": "/t2"},
}
# =========================================================

logging.basicConfig(level=logging.INFO)
router = Router()


class SubmitStates(StatesGroup):
    waiting_mode = State()
    waiting_operator = State()
    waiting_qr = State()


class WithdrawStates(StatesGroup):
    waiting_amount = State()


class AdminStates(StatesGroup):
    waiting_hold = State()
    waiting_min_withdraw = State()
    waiting_treasury_add = State()
    waiting_treasury_sub = State()
    waiting_operator_price = State()


@dataclass
class QueueItem:
    id: int
    user_id: int
    username: str
    full_name: str
    operator_key: str
    phone_label: str
    normalized_phone: str
    qr_file_id: str
    status: str
    price: float
    created_at: str
    taken_by_admin: Optional[int]
    taken_at: Optional[str]
    hold_until: Optional[str]
    work_started_at: Optional[str]
    mode: str
    started_notice_sent: int


class Database:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.create_tables()
        self.seed_settings()

    def create_tables(self):
        cur = self.conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                balance REAL DEFAULT 0,
                total_success INTEGER DEFAULT 0,
                total_failed INTEGER DEFAULT 0,
                today_profit REAL DEFAULT 0,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS queue_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT,
                operator_key TEXT NOT NULL,
                phone_label TEXT NOT NULL,
                normalized_phone TEXT NOT NULL,
                qr_file_id TEXT NOT NULL,
                status TEXT NOT NULL,
                price REAL NOT NULL,
                created_at TEXT NOT NULL,
                taken_by_admin INTEGER,
                taken_at TEXT,
                hold_until TEXT,
                work_started_at TEXT,
                mode TEXT DEFAULT 'hold',
                started_notice_sent INTEGER DEFAULT 0
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS withdrawals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount REAL NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                decided_at TEXT,
                admin_id INTEGER,
                payout_check TEXT,
                payout_note TEXT
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        self.conn.commit()

    def seed_settings(self):
        defaults = {
            "hold_minutes": str(DEFAULT_HOLD_MINUTES),
            "min_withdraw": str(MIN_WITHDRAW),
            "treasury_balance": str(DEFAULT_TREASURY_BALANCE),
        }
        for key, value in defaults.items():
            self.conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (key, value))
        for key, data in OPERATORS.items():
            self.conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (f"price_{key}", str(data["price"])),
            )
        self.conn.commit()

    def get_setting(self, key: str, default: Optional[str] = None) -> str:
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str):
        self.conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.conn.commit()

    def upsert_user(self, user_id: int, username: str, full_name: str):
        self.conn.execute(
            """
            INSERT INTO users (user_id, username, full_name)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, full_name=excluded.full_name
            """,
            (user_id, username, full_name),
        )
        self.conn.commit()

    def get_user(self, user_id: int):
        return self.conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()

    def add_balance(self, user_id: int, amount: float):
        self.conn.execute(
            "UPDATE users SET balance = balance + ?, total_success = total_success + 1, today_profit = today_profit + ? WHERE user_id = ?",
            (amount, amount, user_id),
        )
        self.conn.commit()

    def subtract_balance(self, user_id: int, amount: float):
        self.conn.execute("UPDATE users SET balance = balance - ? WHERE user_id = ?", (amount, user_id))
        self.conn.commit()

    def add_failed(self, user_id: int):
        self.conn.execute("UPDATE users SET total_failed = total_failed + 1 WHERE user_id = ?", (user_id,))
        self.conn.commit()

    def get_operator_price(self, operator_key: str) -> float:
        return float(self.get_setting(f"price_{operator_key}", str(OPERATORS[operator_key]["price"])))

    def create_queue_item(self, user_id: int, username: str, full_name: str, operator_key: str, phone_label: str, normalized_phone: str, qr_file_id: str, mode: str):
        price = self.get_operator_price(operator_key)
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT INTO queue_items (
                user_id, username, full_name, operator_key, phone_label, normalized_phone,
                qr_file_id, status, price, created_at, mode
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)
            """,
            (user_id, username, full_name, operator_key, phone_label, normalized_phone, qr_file_id, price, now_str(), mode),
        )
        self.conn.commit()
        return cur.lastrowid

    def get_queue_item(self, item_id: int):
        row = self.conn.execute("SELECT * FROM queue_items WHERE id = ?", (item_id,)).fetchone()
        return QueueItem(**row) if row else None

    def get_next_queue_item(self, operator_key: str):
        row = self.conn.execute(
            "SELECT * FROM queue_items WHERE operator_key = ? AND status = 'queued' ORDER BY id ASC LIMIT 1",
            (operator_key,),
        ).fetchone()
        return QueueItem(**row) if row else None

    def count_waiting(self, operator_key: str, mode: Optional[str] = None) -> int:
        if mode:
            row = self.conn.execute(
                "SELECT COUNT(*) AS c FROM queue_items WHERE operator_key=? AND status='queued' AND mode=?",
                (operator_key, mode),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT COUNT(*) AS c FROM queue_items WHERE operator_key=? AND status='queued'",
                (operator_key,),
            ).fetchone()
        return int(row["c"])

    def take_queue_item(self, item_id: int, admin_id: int):
        self.conn.execute(
            "UPDATE queue_items SET status='taken', taken_by_admin=?, taken_at=? WHERE id=? AND status='queued'",
            (admin_id, now_str(), item_id),
        )
        self.conn.commit()

    def start_hold_work(self, item_id: int):
        hold_minutes = int(float(self.get_setting("hold_minutes", str(DEFAULT_HOLD_MINUTES))))
        start_dt = datetime.now()
        hold_until = start_dt + timedelta(minutes=hold_minutes)
        self.conn.execute(
            "UPDATE queue_items SET status='in_progress', work_started_at=?, hold_until=?, started_notice_sent=1 WHERE id=?",
            (fmt_dt(start_dt), fmt_dt(hold_until), item_id),
        )
        self.conn.commit()
        return hold_until

    def start_no_hold_work(self, item_id: int):
        self.conn.execute(
            "UPDATE queue_items SET status='in_progress', work_started_at=?, started_notice_sent=1 WHERE id=?",
            (now_str(), item_id),
        )
        self.conn.commit()

    def fail_queue_item(self, item_id: int):
        self.conn.execute("UPDATE queue_items SET status='failed' WHERE id=?", (item_id,))
        self.conn.commit()

    def complete_queue_item(self, item_id: int):
        self.conn.execute("UPDATE queue_items SET status='completed' WHERE id=?", (item_id,))
        self.conn.commit()

    def get_expired_holds(self):
        rows = self.conn.execute(
            "SELECT * FROM queue_items WHERE status='in_progress' AND mode='hold' AND hold_until IS NOT NULL AND hold_until <= ?",
            (now_str(),),
        ).fetchall()
        return [QueueItem(**row) for row in rows]

    def create_withdrawal(self, user_id: int, amount: float):
        cur = self.conn.cursor()
        cur.execute(
            "INSERT INTO withdrawals (user_id, amount, status, created_at) VALUES (?, ?, 'pending', ?)",
            (user_id, amount, now_str()),
        )
        self.conn.commit()
        return cur.lastrowid

    def get_withdrawal(self, withdraw_id: int):
        return self.conn.execute("SELECT * FROM withdrawals WHERE id = ?", (withdraw_id,)).fetchone()

    def set_withdrawal_status(self, withdraw_id: int, status: str, admin_id: int, payout_check: Optional[str] = None, payout_note: Optional[str] = None):
        self.conn.execute(
            "UPDATE withdrawals SET status=?, decided_at=?, admin_id=?, payout_check=?, payout_note=? WHERE id=?",
            (status, now_str(), admin_id, payout_check, payout_note, withdraw_id),
        )
        self.conn.commit()

    def count_pending_withdrawals(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS c FROM withdrawals WHERE status='pending'").fetchone()
        return int(row["c"])

    def get_treasury(self) -> float:
        return float(self.get_setting("treasury_balance", str(DEFAULT_TREASURY_BALANCE)))

    def add_treasury(self, amount: float):
        self.set_setting("treasury_balance", str(self.get_treasury() + amount))

    def subtract_treasury(self, amount: float):
        self.set_setting("treasury_balance", str(self.get_treasury() - amount))

    def get_global_stats(self):
        row = self.conn.execute(
            """
            SELECT
                SUM(CASE WHEN status='queued' THEN 1 ELSE 0 END) AS queued,
                SUM(CASE WHEN status='in_progress' THEN 1 ELSE 0 END) AS in_progress,
                SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) AS completed,
                SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed
            FROM queue_items
            """
        ).fetchone()
        return row

    def user_queue_stats(self, user_id: int):
        row = self.conn.execute(
            """
            SELECT
                SUM(CASE WHEN status='queued' THEN 1 ELSE 0 END) AS queued,
                SUM(CASE WHEN status='in_progress' THEN 1 ELSE 0 END) AS in_progress,
                SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) AS completed,
                SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                SUM(CASE WHEN mode='hold' THEN 1 ELSE 0 END) AS hold_total,
                SUM(CASE WHEN mode='no_hold' THEN 1 ELSE 0 END) AS no_hold_total
            FROM queue_items
            WHERE user_id=?
            """,
            (user_id,),
        ).fetchone()
        return row

    def user_operator_stats(self, user_id: int):
        rows = self.conn.execute(
            "SELECT operator_key, COUNT(*) AS total FROM queue_items WHERE user_id=? GROUP BY operator_key ORDER BY total DESC",
            (user_id,),
        ).fetchall()
        return rows


db = Database(DB_PATH)


# ========================= HELPERS =========================
def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def fmt_dt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def usd(amount: float) -> str:
    return f"${amount:.2f}"


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def normalize_phone(raw: str) -> Optional[str]:
    text = (raw or "").strip().replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    if text.startswith("+"):
        digits = text[1:]
        if len(digits) == 11 and digits.startswith("7") and digits.isdigit():
            return digits
        return None
    if len(text) == 11 and text.isdigit() and text[0] in {"7", "8"}:
        return "7" + text[1:]
    return None


def pretty_phone(normalized: str) -> str:
    return f"+{normalized}" if normalized else "-"


def back_markup(text: str = "↩️ Назад"):
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=text)]],
        resize_keyboard=True,
        one_time_keyboard=False,
    )


def main_menu():
    kb = ReplyKeyboardBuilder()
    kb.button(text="📲 Сдать номер")
    kb.button(text="👤 Профиль")
    kb.button(text="💸 Вывод средств")
    kb.adjust(1)
    return kb.as_markup(resize_keyboard=True)


def mode_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="⏳ Холд", callback_data="mode:hold")
    kb.button(text="⚡ Без холда", callback_data="mode:no_hold")
    kb.button(text="↩️ Назад", callback_data="mode:back")
    kb.adjust(2, 1)
    return kb.as_markup()


def operators_kb():
    kb = InlineKeyboardBuilder()
    for key, data in OPERATORS.items():
        kb.button(text=f"📱 {data['title']} • {usd(db.get_operator_price(key))}", callback_data=f"op:{key}")
    kb.button(text="↩️ Назад", callback_data="op:back")
    kb.adjust(1)
    return kb.as_markup()


def admin_queue_kb(item: QueueItem):
    kb = InlineKeyboardBuilder()
    if item.status in {"taken", "queued"}:
        kb.button(text="✅ Встал", callback_data=f"take_start:{item.id}")
    elif item.status == "in_progress":
        if item.mode == "no_hold":
            kb.button(text="💸 Оплатить", callback_data=f"instant_pay:{item.id}")
        kb.button(text="❌ Слет", callback_data=f"slip:{item.id}")
        kb.button(text="⚠️ Ошибка", callback_data=f"error:{item.id}")
    kb.adjust(1)
    return kb.as_markup()


def confirm_withdraw_kb(amount: float):
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Подтвердить", callback_data=f"withdraw_confirm:{amount}")
    kb.button(text="❌ Отменить", callback_data="withdraw_cancel")
    kb.adjust(1)
    return kb.as_markup()


def withdraw_admin_kb(withdraw_id: int):
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Одобрить", callback_data=f"wd_ok:{withdraw_id}")
    kb.button(text="❌ Отклонить", callback_data=f"wd_no:{withdraw_id}")
    kb.adjust(2)
    return kb.as_markup()


def admin_root_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="📊 Сводка", callback_data="admin:summary")
    kb.button(text="🏦 Казна", callback_data="admin:treasury")
    kb.button(text="💸 Выводы", callback_data="admin:withdraws")
    kb.button(text="⏳ Hold", callback_data="admin:hold")
    kb.button(text="💎 Прайсы", callback_data="admin:prices")
    kb.button(text="⚙️ Настройки", callback_data="admin:settings")
    kb.adjust(2, 2, 2)
    return kb.as_markup()


def admin_back_kb(target: str = "admin:home"):
    kb = InlineKeyboardBuilder()
    kb.button(text="↩️ Назад", callback_data=target)
    return kb.as_markup()


def treasury_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Пополнить", callback_data="admin:treasury_add")
    kb.button(text="➖ Списать", callback_data="admin:treasury_sub")
    kb.button(text="↩️ Назад", callback_data="admin:home")
    kb.adjust(2, 1)
    return kb.as_markup()


def hold_manage_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="✏️ Изменить hold", callback_data="admin:set_hold")
    kb.button(text="↩️ Назад", callback_data="admin:home")
    kb.adjust(1)
    return kb.as_markup()


def settings_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="💸 Мин. вывод", callback_data="admin:set_min_withdraw")
    kb.button(text="↩️ Назад", callback_data="admin:home")
    kb.adjust(1)
    return kb.as_markup()


def prices_kb():
    kb = InlineKeyboardBuilder()
    for key, data in OPERATORS.items():
        kb.button(text=f"💎 {data['title']}", callback_data=f"admin:set_price:{key}")
    kb.button(text="↩️ Назад", callback_data="admin:home")
    kb.adjust(2, 2, 1)
    return kb.as_markup()


def render_start(user) -> str:
    price_lines = "\n".join([f"• {v['title']} — {usd(db.get_operator_price(k))}" for k, v in OPERATORS.items()])
    queue_lines = []
    for key, data in OPERATORS.items():
        hold_count = db.count_waiting(key, "hold")
        no_hold_count = db.count_waiting(key, "no_hold")
        total = hold_count + no_hold_count
        if total:
            queue_lines.append(f"• {data['title']} — {total} | hold: {hold_count} | no hold: {no_hold_count}")
    queue_block = "\n".join(queue_lines) if queue_lines else "Нет активных очередей"
    return (
        "<b>Добро пожаловать в сервис приёма номеров ESIM</b>\n\n"
        "━━━━━━━━━━━━━━\n"
        f"🆔 ID: <code>{user['user_id']}</code>\n"
        f"💰 Баланс: <b>{usd(user['balance'])}</b>\n"
        f"💎 Прайсы:\n{price_lines}\n"
        "━━━━━━━━━━━━━━\n"
        f"📤 Очереди:\n{queue_block}\n\n"
        "Вы находитесь в главном меню\n"
        "👇 Выберите нужное действие ниже:"
    )


def render_profile(user) -> str:
    stats = db.user_queue_stats(user["user_id"])
    op_rows = db.user_operator_stats(user["user_id"])
    op_text = "\n".join([f"• {OPERATORS[r['operator_key']]['title']} — {r['total']}" for r in op_rows]) if op_rows else "Пока нет данных"
    username = f"@{html.escape(user['username'])}" if user["username"] else "не указан"
    return (
        "<b>👤 Профиль пользователя</b>\n\n"
        f"🪪 Имя: <b>{html.escape(user['full_name'] or '-')}</b>\n"
        f"🔹 Username: <b>{username}</b>\n"
        f"🆔 ID: <code>{user['user_id']}</code>\n"
        f"💰 Баланс: <b>{usd(user['balance'])}</b>\n"
        f"🗓 Регистрация: <b>{html.escape(user['created_at'])}</b>\n\n"
        "<b>📊 Ваша статистика</b>\n"
        f"✅ Успешно: <b>{stats['completed'] or 0}</b>\n"
        f"❌ Неуспешно: <b>{stats['failed'] or 0}</b>\n"
        f"⏳ В очереди: <b>{stats['queued'] or 0}</b>\n"
        f"🚀 В работе: <b>{stats['in_progress'] or 0}</b>\n"
        f"🔒 Сдано в hold: <b>{stats['hold_total'] or 0}</b>\n"
        f"⚡ Сдано без hold: <b>{stats['no_hold_total'] or 0}</b>\n"
        f"📈 Заработано сегодня: <b>{usd(user['today_profit'])}</b>\n\n"
        "<b>📱 По операторам</b>\n"
        f"{op_text}\n\n"
        "Ниже доступны основные действия 👇"
    )


def render_admin_home() -> str:
    stats = db.get_global_stats()
    hold = int(float(db.get_setting("hold_minutes", str(DEFAULT_HOLD_MINUTES))))
    min_wd = float(db.get_setting("min_withdraw", str(MIN_WITHDRAW)))
    return (
        "<b>👑 Админ-панель</b>\n\n"
        f"🏦 Казна: <b>{usd(db.get_treasury())}</b>\n"
        f"💸 Мин. вывод: <b>{usd(min_wd)}</b>\n"
        f"⏳ Hold: <b>{hold} мин.</b>\n"
        f"📨 Активные выводы: <b>{db.count_pending_withdrawals()}</b>\n\n"
        "<b>📊 Общая сводка</b>\n"
        f"📥 В очереди: <b>{stats['queued'] or 0}</b>\n"
        f"🚀 В работе: <b>{stats['in_progress'] or 0}</b>\n"
        f"✅ Успешно: <b>{stats['completed'] or 0}</b>\n"
        f"❌ Неуспешно: <b>{stats['failed'] or 0}</b>\n\n"
        "Выберите нужный раздел ниже 👇"
    )


def render_admin_summary() -> str:
    stats = db.get_global_stats()
    queues = []
    for key, data in OPERATORS.items():
        queues.append(
            f"• {data['title']} — {db.count_waiting(key)} | hold: {db.count_waiting(key, 'hold')} | no hold: {db.count_waiting(key, 'no_hold')}"
        )
    return (
        "<b>📊 Сводка системы</b>\n\n"
        f"📥 В очереди: <b>{stats['queued'] or 0}</b>\n"
        f"🚀 В работе: <b>{stats['in_progress'] or 0}</b>\n"
        f"✅ Завершено: <b>{stats['completed'] or 0}</b>\n"
        f"❌ Провалов: <b>{stats['failed'] or 0}</b>\n\n"
        "<b>📤 Очереди по операторам</b>\n"
        + "\n".join(queues)
    )


def render_admin_treasury() -> str:
    return (
        "<b>🏦 Управление казной</b>\n\n"
        f"💰 Баланс казны: <b>{usd(db.get_treasury())}</b>\n"
        f"🤖 Режим выплат: <b>{html.escape(CRYPTOBOT_PAYOUT_MODE)}</b>\n\n"
        "Ниже доступны пополнение и списание 👇"
    )


def render_admin_withdraws() -> str:
    return (
        "<b>💸 Выводы</b>\n\n"
        f"📨 Ожидают решения: <b>{db.count_pending_withdrawals()}</b>\n"
        f"🏦 Доступно в казне: <b>{usd(db.get_treasury())}</b>\n"
        f"📉 Минимальный вывод: <b>{usd(float(db.get_setting('min_withdraw', str(MIN_WITHDRAW))))}</b>\n\n"
        "Новые заявки приходят в канал выплат с кнопками подтверждения."
    )


def render_admin_hold() -> str:
    hold = int(float(db.get_setting("hold_minutes", str(DEFAULT_HOLD_MINUTES))))
    return (
        "<b>⏳ Управление hold</b>\n\n"
        f"Текущий hold: <b>{hold} мин.</b>\n\n"
        "Измени значение через кнопку ниже."
    )


def render_admin_settings() -> str:
    min_wd = float(db.get_setting("min_withdraw", str(MIN_WITHDRAW)))
    return (
        "<b>⚙️ Настройки</b>\n\n"
        f"💸 Минимальный вывод: <b>{usd(min_wd)}</b>\n"
        f"📢 Канал выплат: <code>{WITHDRAW_CHANNEL_ID}</code>\n"
        f"👑 Админов: <b>{len(ADMIN_IDS)}</b>\n\n"
        "Изменить можно через кнопки ниже."
    )


def render_admin_prices() -> str:
    lines = [f"• {v['title']} — <b>{usd(db.get_operator_price(k))}</b> — <code>{v['command']}</code>" for k, v in OPERATORS.items()]
    return "<b>💎 Прайсы операторов</b>\n\n" + "\n".join(lines)


def queue_caption(item: QueueItem) -> str:
    op = OPERATORS[item.operator_key]
    mode_title = "hold" if item.mode == "hold" else "без hold"
    return (
        f"📱 <b>{op['title']}</b>\n\n"
        f"🧾 Заявка: <b>{item.id}</b>\n"
        f"👤 От: <b>{html.escape(item.full_name or '-')}</b>\n"
        f"🆔 ID: <code>{item.user_id}</code>\n"
        f"📞 Номер: <code>{html.escape(pretty_phone(item.normalized_phone))}</code>\n"
        f"💰 Цена: <b>{usd(item.price)}</b>\n"
        f"🔄 Режим: <b>{mode_title}</b>"
    )


def calc_work_time(started_at: Optional[str]) -> str:
    if not started_at:
        return "0 мин. 0 сек."
    try:
        started = datetime.strptime(started_at, "%Y-%m-%d %H:%M:%S")
        delta = datetime.now() - started
        mins = int(delta.total_seconds() // 60)
        secs = int(delta.total_seconds() % 60)
        return f"{mins} мин. {secs} сек."
    except Exception:
        return "не определено"


async def notify_user(bot: Bot, user_id: int, text: str):
    try:
        await bot.send_message(user_id, text)
    except Exception:
        logging.exception("Failed to notify user %s", user_id)


# ========================= COMMON =========================
@router.message(F.text == "↩️ Назад")
async def universal_back(message: Message, state: FSMContext):
    await state.clear()
    db.upsert_user(message.from_user.id, message.from_user.username or "", message.from_user.full_name)
    await message.answer("↩️ Возврат в главное меню.", reply_markup=main_menu())


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    user = message.from_user
    db.upsert_user(user.id, user.username or "", user.full_name)
    row = db.get_user(user.id)
    await message.answer(render_start(row), reply_markup=main_menu())


@router.message(F.text == "📲 Сдать номер")
async def submit_number_entry(message: Message, state: FSMContext):
    await state.set_state(SubmitStates.waiting_mode)
    await message.answer(
        "<b>📲 Сдача номера</b>\n\n"
        "Сначала выберите режим работы для номера:\n"
        "⏳ <b>Холд</b> — номер будет засчитан после окончания hold.\n"
        "⚡ <b>Без холда</b> — после старта работы админ сможет сразу оплатить номер.\n\n"
        "Выберите режим ниже 👇",
        reply_markup=mode_kb(),
    )


@router.callback_query(F.data == "mode:back")
async def submit_back_to_menu(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("Возврат в главное меню.")
    await callback.message.answer(render_start(db.get_user(callback.from_user.id)), reply_markup=main_menu())
    await callback.answer()


@router.callback_query(F.data.startswith("mode:"))
async def mode_chosen(callback: CallbackQuery, state: FSMContext):
    mode = callback.data.split(":", 1)[1]
    if mode not in {"hold", "no_hold"}:
        await callback.answer("Неверный режим", show_alert=True)
        return
    await state.update_data(mode=mode)
    await state.set_state(SubmitStates.waiting_operator)
    title = "Холд" if mode == "hold" else "Без холда"
    await callback.message.edit_text(
        "<b>📱 Выбор оператора</b>\n\n"
        f"🔄 Режим: <b>{title}</b>\n\n"
        "Теперь выберите оператора ниже 👇",
        reply_markup=operators_kb(),
    )
    await callback.answer()


@router.callback_query(F.data == "op:back")
async def operator_back(callback: CallbackQuery, state: FSMContext):
    await state.set_state(SubmitStates.waiting_mode)
    await callback.message.edit_text(
        "<b>📲 Сдача номера</b>\n\nВыберите режим работы для номера 👇",
        reply_markup=mode_kb(),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("op:"))
async def operator_chosen(callback: CallbackQuery, state: FSMContext):
    operator_key = callback.data.split(":", 1)[1]
    if operator_key not in OPERATORS:
        await callback.answer("Оператор не найден", show_alert=True)
        return
    data = await state.get_data()
    mode = data.get("mode", "hold")
    await state.update_data(operator_key=operator_key)
    await state.set_state(SubmitStates.waiting_qr)
    mode_title = "Холд" if mode == "hold" else "Без холда"
    await callback.message.edit_text(
        "<b>🧾 Отправьте QR + номер</b>\n\n"
        f"📱 Оператор: <b>{OPERATORS[operator_key]['title']}</b>\n"
        f"💰 Цена: <b>{usd(db.get_operator_price(operator_key))}</b>\n"
        f"🔄 Режим: <b>{mode_title}</b>\n\n"
        "Пришлите <b>фото QR</b>, а в подписи укажите номер.\n\n"
        "<b>Разрешённые форматы:</b>\n"
        "• <code>+79991234567</code>\n"
        "• <code>79991234567</code>\n"
        "• <code>89991234567</code>",
    )
    await callback.answer()


@router.message(SubmitStates.waiting_qr, F.photo)
async def receive_qr(message: Message, state: FSMContext):
    data = await state.get_data()
    operator_key = data.get("operator_key")
    mode = data.get("mode")
    caption = (message.caption or "").strip()
    normalized = normalize_phone(caption)

    if not operator_key or mode not in {"hold", "no_hold"}:
        await state.clear()
        await message.answer("⚠️ Сессия сбилась. Нажмите «Сдать номер» заново.", reply_markup=main_menu())
        return
    if not normalized:
        await message.answer(
            "⚠️ Неверный формат номера.\n\n"
            "Разрешено только:\n"
            "• <code>+79991234567</code>\n"
            "• <code>79991234567</code>\n"
            "• <code>89991234567</code>",
            reply_markup=back_markup(),
        )
        return

    user = message.from_user
    db.upsert_user(user.id, user.username or "", user.full_name)
    item_id = db.create_queue_item(
        user_id=user.id,
        username=user.username or "",
        full_name=user.full_name,
        operator_key=operator_key,
        phone_label=caption,
        normalized_phone=normalized,
        qr_file_id=message.photo[-1].file_id,
        mode=mode,
    )
    await state.clear()
    mode_title = "Холд" if mode == "hold" else "Без холда"
    await message.answer(
        "<b>✅ Номер отправлен в очередь</b>\n\n"
        f"🧾 Заявка: <b>{item_id}</b>\n"
        f"📱 Оператор: <b>{OPERATORS[operator_key]['title']}</b>\n"
        f"📞 Номер: <code>{pretty_phone(normalized)}</code>\n"
        f"🔄 Режим: <b>{mode_title}</b>\n"
        f"💰 Ставка: <b>{usd(db.get_operator_price(operator_key))}</b>\n\n"
        "Как только по номеру начнётся работа — вы сразу получите уведомление.",
        reply_markup=main_menu(),
    )


@router.message(SubmitStates.waiting_qr)
async def qr_wrong_format(message: Message):
    await message.answer("⚠️ Отправьте именно фото QR и укажите номер в подписи.", reply_markup=back_markup())


@router.message(F.text == "👤 Профиль")
async def profile_handler(message: Message, state: FSMContext):
    await state.clear()
    user = message.from_user
    db.upsert_user(user.id, user.username or "", user.full_name)
    await message.answer(render_profile(db.get_user(user.id)), reply_markup=main_menu())


@router.message(F.text == "💸 Вывод средств")
async def withdraw_entry(message: Message, state: FSMContext):
    db.upsert_user(message.from_user.id, message.from_user.username or "", message.from_user.full_name)
    row = db.get_user(message.from_user.id)
    min_withdraw = float(db.get_setting("min_withdraw", str(MIN_WITHDRAW)))
    await state.set_state(WithdrawStates.waiting_amount)
    await message.answer(
        "<b>💸 Вывод средств</b>\n\n"
        f"📉 Минимальный вывод: <b>{usd(min_withdraw)}</b>\n"
        f"💰 Ваш баланс: <b>{usd(row['balance'])}</b>\n\n"
        "Введите сумму вывода в $:",
        reply_markup=back_markup(),
    )


@router.message(WithdrawStates.waiting_amount)
async def withdraw_amount(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if text == "↩️ Назад":
        await state.clear()
        await message.answer("↩️ Возврат в главное меню.", reply_markup=main_menu())
        return

    user_row = db.get_user(message.from_user.id)
    min_withdraw = float(db.get_setting("min_withdraw", str(MIN_WITHDRAW)))
    try:
        amount = float(text.replace(",", "."))
    except Exception:
        await message.answer(
            "<b>💸 Вывод средств</b>\n\n"
            f"📉 Минимальный вывод: <b>{usd(min_withdraw)}</b>\n"
            f"💰 Ваш баланс: <b>{usd(user_row['balance'])}</b>\n\n"
            "⚠️ Введите сумму числом. Например: <code>12.5</code>",
            reply_markup=back_markup(),
        )
        return

    if amount < min_withdraw:
        await message.answer(
            "<b>💸 Вывод средств</b>\n\n"
            f"📉 Минимальный вывод: <b>{usd(min_withdraw)}</b>\n"
            f"💰 Ваш баланс: <b>{usd(user_row['balance'])}</b>\n\n"
            f"⚠️ Сумма должна быть не меньше <b>{usd(min_withdraw)}</b>.",
            reply_markup=back_markup(),
        )
        return
    if amount > user_row["balance"]:
        await message.answer(
            "<b>💸 Вывод средств</b>\n\n"
            f"📉 Минимальный вывод: <b>{usd(min_withdraw)}</b>\n"
            f"💰 Ваш баланс: <b>{usd(user_row['balance'])}</b>\n\n"
            "⚠️ Недостаточно средств на балансе.",
            reply_markup=back_markup(),
        )
        return

    await state.clear()
    await message.answer(
        "<b>📤 Подтверждение вывода</b>\n\n"
        f"🗓 Дата: <b>{now_str()}</b>\n"
        f"💸 Сумма: <b>{usd(amount)}</b>\n"
        "🏦 Способ: <b>Crypto Bot / казна</b>\n\n"
        "Подтвердить создание заявки?",
        reply_markup=confirm_withdraw_kb(amount),
    )
    await message.answer("Возврат в меню доступен кнопкой ниже.", reply_markup=main_menu())


@router.callback_query(F.data.startswith("withdraw_confirm:"))
async def withdraw_confirm(callback: CallbackQuery):
    amount = float(callback.data.split(":", 1)[1])
    user = db.get_user(callback.from_user.id)
    treasury = db.get_treasury()
    if not user or user["balance"] < amount:
        await callback.answer("Недостаточно средств", show_alert=True)
        return
    if treasury < amount:
        await callback.answer("В казне недостаточно средств для выплаты", show_alert=True)
        return

    db.subtract_balance(callback.from_user.id, amount)
    withdraw_id = db.create_withdrawal(callback.from_user.id, amount)
    random_check = f"CHK-{uuid.uuid4().hex[:10].upper()}"
    text = (
        "<b>🆕 Новая заявка на вывод</b>\n\n"
        f"🧾 Заявка: <b>{withdraw_id}</b>\n"
        f"👤 Пользователь: <b>{html.escape(callback.from_user.full_name)}</b>\n"
        f"🆔 ID: <code>{callback.from_user.id}</code>\n"
        f"💸 Сумма: <b>{usd(amount)}</b>\n"
        f"🏦 Казна сейчас: <b>{usd(treasury)}</b>\n"
        f"🎟 Код выплаты: <code>{random_check}</code>\n\n"
        "Код выплаты создаётся отдельно и не привязан к пользователю."
    )
    try:
        await callback.bot.send_message(WITHDRAW_CHANNEL_ID, text, reply_markup=withdraw_admin_kb(withdraw_id))
    except Exception:
        logging.exception("Failed to send withdrawal to channel")
    await callback.message.edit_text("<b>✅ Заявка создана</b>\n\nОжидайте решение администратора.")
    await callback.answer()


@router.callback_query(F.data == "withdraw_cancel")
async def withdraw_cancel(callback: CallbackQuery):
    await callback.message.edit_text("❌ Вывод отменён.")
    await callback.answer()


# ========================= ADMIN =========================
@router.message(Command("admin"))
async def admin_panel(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    await message.answer(render_admin_home(), reply_markup=admin_root_kb())


@router.callback_query(F.data == "admin:home")
async def admin_home(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.clear()
    await callback.message.edit_text(render_admin_home(), reply_markup=admin_root_kb())
    await callback.answer()


@router.callback_query(F.data == "admin:summary")
async def admin_summary(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.edit_text(render_admin_summary(), reply_markup=admin_back_kb())
    await callback.answer()


@router.callback_query(F.data == "admin:treasury")
async def admin_treasury(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.edit_text(render_admin_treasury(), reply_markup=treasury_kb())
    await callback.answer()


@router.callback_query(F.data == "admin:withdraws")
async def admin_withdraws(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.edit_text(render_admin_withdraws(), reply_markup=admin_back_kb())
    await callback.answer()


@router.callback_query(F.data == "admin:hold")
async def admin_hold(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.edit_text(render_admin_hold(), reply_markup=hold_manage_kb())
    await callback.answer()


@router.callback_query(F.data == "admin:settings")
async def admin_settings(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.edit_text(render_admin_settings(), reply_markup=settings_kb())
    await callback.answer()


@router.callback_query(F.data == "admin:prices")
async def admin_prices(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    await callback.message.edit_text(render_admin_prices(), reply_markup=prices_kb())
    await callback.answer()


@router.callback_query(F.data == "admin:set_hold")
async def admin_set_hold(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_hold)
    await callback.message.answer("⏳ Отправьте новое значение hold в минутах.", reply_markup=back_markup())
    await callback.answer()


@router.callback_query(F.data == "admin:set_min_withdraw")
async def admin_set_min_withdraw(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_min_withdraw)
    await callback.message.answer("💸 Отправьте новую минимальную сумму вывода в $.", reply_markup=back_markup())
    await callback.answer()


@router.callback_query(F.data == "admin:treasury_add")
async def admin_treasury_add(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_treasury_add)
    await callback.message.answer("➕ Отправьте сумму пополнения казны в $.", reply_markup=back_markup())
    await callback.answer()


@router.callback_query(F.data == "admin:treasury_sub")
async def admin_treasury_sub(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    await state.set_state(AdminStates.waiting_treasury_sub)
    await callback.message.answer("➖ Отправьте сумму списания из казны в $.", reply_markup=back_markup())
    await callback.answer()


@router.callback_query(F.data.startswith("admin:set_price:"))
async def admin_set_price_start(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        return
    key = callback.data.split(":", 2)[2]
    if key not in OPERATORS:
        await callback.answer("Оператор не найден", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_operator_price)
    await state.update_data(operator_key=key)
    await callback.message.answer(f"💎 Отправьте новую цену для {OPERATORS[key]['title']} в $.", reply_markup=back_markup())
    await callback.answer()


@router.message(AdminStates.waiting_hold)
async def admin_hold_value(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        value = int((message.text or "").strip())
        if value <= 0:
            raise ValueError
    except Exception:
        await message.answer("Введите целое число больше 0.", reply_markup=back_markup())
        return
    db.set_setting("hold_minutes", str(value))
    await state.clear()
    await message.answer(f"✅ Hold обновлён: <b>{value} мин.</b>", reply_markup=main_menu())
    await message.answer(render_admin_home(), reply_markup=admin_root_kb())


@router.message(AdminStates.waiting_min_withdraw)
async def admin_min_withdraw_value(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        value = float((message.text or "").replace(",", ".").strip())
    except Exception:
        await message.answer("Введите сумму числом.", reply_markup=back_markup())
        return
    db.set_setting("min_withdraw", str(value))
    await state.clear()
    await message.answer(f"✅ Минимальный вывод обновлён: <b>{usd(value)}</b>", reply_markup=main_menu())
    await message.answer(render_admin_home(), reply_markup=admin_root_kb())


@router.message(AdminStates.waiting_treasury_add)
async def admin_treasury_add_value(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        value = float((message.text or "").replace(",", ".").strip())
    except Exception:
        await message.answer("Введите сумму числом.", reply_markup=back_markup())
        return
    db.add_treasury(value)
    await state.clear()
    await message.answer(f"✅ Казна пополнена на <b>{usd(value)}</b>", reply_markup=main_menu())
    await message.answer(render_admin_home(), reply_markup=admin_root_kb())


@router.message(AdminStates.waiting_treasury_sub)
async def admin_treasury_sub_value(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    try:
        value = float((message.text or "").replace(",", ".").strip())
    except Exception:
        await message.answer("Введите сумму числом.", reply_markup=back_markup())
        return
    if value > db.get_treasury():
        await message.answer("⚠️ В казне недостаточно средств.", reply_markup=back_markup())
        return
    db.subtract_treasury(value)
    await state.clear()
    await message.answer(f"✅ Из казны списано <b>{usd(value)}</b>", reply_markup=main_menu())
    await message.answer(render_admin_home(), reply_markup=admin_root_kb())


@router.message(AdminStates.waiting_operator_price)
async def admin_operator_price_value(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    data = await state.get_data()
    key = data.get("operator_key")
    if key not in OPERATORS:
        await state.clear()
        await message.answer("Оператор не найден.", reply_markup=main_menu())
        return
    try:
        value = float((message.text or "").replace(",", ".").strip())
    except Exception:
        await message.answer("Введите сумму числом.", reply_markup=back_markup())
        return
    db.set_setting(f"price_{key}", str(value))
    await state.clear()
    await message.answer(f"✅ Цена {OPERATORS[key]['title']} обновлена: <b>{usd(value)}</b>", reply_markup=main_menu())
    await message.answer(render_admin_home(), reply_markup=admin_root_kb())


# ========================= QUEUES =========================
async def send_next_item_for_operator(message: Message, operator_key: str):
    if not is_admin(message.from_user.id):
        return
    if message.chat.id not in ADMIN_GROUP_IDS and message.from_user.id not in ADMIN_IDS:
        await message.answer("Эта команда доступна только в админ-группе или админам в личке.")
        return
    item = db.get_next_queue_item(operator_key)
    if not item:
        await message.answer(f"📭 Очередь {OPERATORS[operator_key]['title']} пуста.")
        return
    db.take_queue_item(item.id, message.from_user.id)
    item = db.get_queue_item(item.id)
    await message.answer_photo(item.qr_file_id, caption=queue_caption(item), reply_markup=admin_queue_kb(item))


@router.message(Command("mts", "mtc"))
async def queue_mts(message: Message):
    await send_next_item_for_operator(message, "mts")


@router.message(Command("bil"))
async def queue_bil(message: Message):
    await send_next_item_for_operator(message, "bil")


@router.message(Command("mega"))
async def queue_mega(message: Message):
    await send_next_item_for_operator(message, "mega")


@router.message(Command("t2"))
async def queue_t2(message: Message):
    await send_next_item_for_operator(message, "t2")


@router.callback_query(F.data.startswith("take_start:"))
async def take_start(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    item_id = int(callback.data.split(":", 1)[1])
    item = db.get_queue_item(item_id)
    if not item:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    if item.status in {"in_progress", "completed", "failed"}:
        await callback.answer("По этой заявке действие уже выполнено", show_alert=True)
        return

    if item.mode == "no_hold":
        db.start_no_hold_work(item_id)
        item = db.get_queue_item(item_id)
        await notify_user(
            callback.bot,
            item.user_id,
            "<b>🚀 По вашему номеру началась работа</b>\n\n"
            f"📞 Номер: <code>{html.escape(pretty_phone(item.normalized_phone))}</code>\n"
            f"📱 Оператор: <b>{OPERATORS[item.operator_key]['title']}</b>\n"
            "⚡ Режим: <b>без hold</b>",
        )
        await callback.message.edit_caption(
            caption=queue_caption(item) + "\n\n🚀 Работа началась\n⚡ Режим без hold.",
            reply_markup=admin_queue_kb(item),
        )
        await callback.answer("Работа началась")
        return

    hold_until = db.start_hold_work(item_id)
    item = db.get_queue_item(item_id)
    hold_minutes = int(float(db.get_setting("hold_minutes", str(DEFAULT_HOLD_MINUTES))))
    await notify_user(
        callback.bot,
        item.user_id,
        "<b>🚀 По вашему номеру началась работа</b>\n\n"
        f"📞 Номер: <code>{html.escape(pretty_phone(item.normalized_phone))}</code>\n"
        f"📱 Оператор: <b>{OPERATORS[item.operator_key]['title']}</b>\n"
        f"⏳ Hold: <b>{hold_minutes} мин.</b>",
    )
    await callback.message.edit_caption(
        caption=queue_caption(item)
        + f"\n\n🚀 Работа началась\n⏳ Hold: <b>{hold_minutes} мин.</b>\n🕓 До: <b>{hold_until.strftime('%Y-%m-%d %H:%M:%S')}</b>",
        reply_markup=admin_queue_kb(item),
    )
    await callback.answer("Холд запущен")


@router.callback_query(F.data.startswith("instant_pay:"))
async def instant_pay(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    item_id = int(callback.data.split(":", 1)[1])
    item = db.get_queue_item(item_id)
    if not item:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    if item.status != "in_progress" or item.mode != "no_hold":
        await callback.answer("Оплата доступна только для режима без hold после старта работы.", show_alert=True)
        return
    db.complete_queue_item(item_id)
    db.add_balance(item.user_id, item.price)
    await notify_user(
        callback.bot,
        item.user_id,
        "<b>✅ Номер успешно принят</b>\n\n"
        f"📞 Номер: <code>{html.escape(pretty_phone(item.normalized_phone))}</code>\n"
        f"💰 Начислено: <b>{usd(item.price)}</b>",
    )
    await callback.message.edit_caption(caption=queue_caption(item) + "\n\n✅ Номер оплачен.", reply_markup=None)
    await callback.answer("Оплачено")


@router.callback_query(F.data.startswith("slip:"))
async def slip_item(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    item_id = int(callback.data.split(":", 1)[1])
    item = db.get_queue_item(item_id)
    if not item:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    if item.status != "in_progress":
        await callback.answer("Кнопка «Слет» доступна только после нажатия «Встал».", show_alert=True)
        return
    db.fail_queue_item(item_id)
    db.add_failed(item.user_id)
    work_time = calc_work_time(item.work_started_at)
    await notify_user(
        callback.bot,
        item.user_id,
        "<b>❌ Номер слетел</b>\n\n"
        f"📞 Номер: <code>{html.escape(pretty_phone(item.normalized_phone))}</code>\n"
        f"⏱ Время работы: <b>{work_time}</b>\n\n"
        "Оплата за номер не начислена.",
    )
    await callback.message.edit_caption(
        caption=queue_caption(item) + f"\n\n❌ Отмечено как слет\n⏱ Время работы: <b>{work_time}</b>",
        reply_markup=None,
    )
    await callback.answer("Помечено как слет")


@router.callback_query(F.data.startswith("error:"))
async def error_item(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    item_id = int(callback.data.split(":", 1)[1])
    item = db.get_queue_item(item_id)
    if not item:
        await callback.answer("Заявка не найдена", show_alert=True)
        return
    if item.status != "in_progress":
        await callback.answer("Кнопка «Ошибка» доступна только после нажатия «Встал».", show_alert=True)
        return
    db.fail_queue_item(item_id)
    db.add_failed(item.user_id)
    work_time = calc_work_time(item.work_started_at)
    await notify_user(
        callback.bot,
        item.user_id,
        "<b>⚠️ По номеру произошла ошибка</b>\n\n"
        f"📞 Номер: <code>{html.escape(pretty_phone(item.normalized_phone))}</code>\n"
        f"⏱ Время работы: <b>{work_time}</b>\n\n"
        "Оплата за номер не начислена.",
    )
    await callback.message.edit_caption(
        caption=queue_caption(item) + f"\n\n⚠️ Отмечено как ошибка\n⏱ Время работы: <b>{work_time}</b>",
        reply_markup=None,
    )
    await callback.answer("Помечено как ошибка")


# ========================= WITHDRAW ADMIN =========================
@router.callback_query(F.data.startswith("wd_ok:"))
async def withdraw_ok(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    withdraw_id = int(callback.data.split(":", 1)[1])
    wd = db.get_withdrawal(withdraw_id)
    if not wd or wd["status"] != "pending":
        await callback.answer("Заявка уже обработана", show_alert=True)
        return
    if db.get_treasury() < wd["amount"]:
        await callback.answer("В казне недостаточно средств", show_alert=True)
        return
    payout_code = f"CRYPTO-{uuid.uuid4().hex[:12].upper()}"
    db.subtract_treasury(float(wd["amount"]))
    db.set_withdrawal_status(withdraw_id, "approved", callback.from_user.id, payout_check=payout_code, payout_note="manual treasury payout")
    await notify_user(
        callback.bot,
        wd["user_id"],
        "<b>✅ Заявка на вывод одобрена</b>\n\n"
        f"💸 Сумма: <b>{usd(wd['amount'])}</b>\n"
        f"🎟 Код выплаты: <code>{payout_code}</code>\n"
        "Код выплаты создан отдельно и не привязан к пользователю.",
    )
    await callback.message.edit_text(
        (callback.message.text or callback.message.caption or "")
        + f"\n\n✅ Одобрено\n🎟 Код: <code>{payout_code}</code>\n🏦 Остаток казны: <b>{usd(db.get_treasury())}</b>"
    )
    await callback.answer("Одобрено")


@router.callback_query(F.data.startswith("wd_no:"))
async def withdraw_no(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет доступа", show_alert=True)
        return
    withdraw_id = int(callback.data.split(":", 1)[1])
    wd = db.get_withdrawal(withdraw_id)
    if not wd or wd["status"] != "pending":
        await callback.answer("Заявка уже обработана", show_alert=True)
        return
    db.set_withdrawal_status(withdraw_id, "rejected", callback.from_user.id, payout_note="rejected by admin")
    db.conn.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (wd["amount"], wd["user_id"]))
    db.conn.commit()
    await notify_user(
        callback.bot,
        wd["user_id"],
        "<b>❌ Заявка на вывод отклонена</b>\n\n"
        f"💸 Сумма возвращена на баланс: <b>{usd(wd['amount'])}</b>",
    )
    await callback.message.edit_text((callback.message.text or callback.message.caption or "") + "\n\n❌ Отклонено")
    await callback.answer("Отклонено")


# ========================= WATCHER =========================
async def hold_watcher(bot: Bot):
    while True:
        try:
            for item in db.get_expired_holds():
                db.complete_queue_item(item.id)
                db.add_balance(item.user_id, item.price)
                await notify_user(
                    bot,
                    item.user_id,
                    "<b>✅ Номер успешно засчитан</b>\n\n"
                    f"📞 Номер: <code>{html.escape(pretty_phone(item.normalized_phone))}</code>\n"
                    f"💰 Начислено: <b>{usd(item.price)}</b>",
                )
        except Exception:
            logging.exception("hold_watcher error")
        await asyncio.sleep(5)


async def main():
    if BOT_TOKEN == "PASTE_YOUR_BOT_TOKEN_HERE":
        raise RuntimeError("Укажи BOT_TOKEN прямо в bot.py")

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    asyncio.create_task(hold_watcher(bot))
    me = await bot.get_me()
    logging.info("Bot started as @%s", me.username or BOT_USERNAME_FALLBACK)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
