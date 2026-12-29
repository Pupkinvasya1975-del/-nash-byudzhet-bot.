import os
import re
import sqlite3
import secrets
import string
import shutil
from pathlib import Path
from datetime import datetime, date, timedelta
from decimal import Decimal, InvalidOperation

from dotenv import load_dotenv
from telegram import Update, ReplyKeyboardMarkup, KeyboardButton
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes, filters
)

# ============================================================
# НАШ БЮДЖЕТ — единый модульный Telegram-бот
# Совместим с прежними таблицами operations и plans.
# Миграции только добавляют таблицы/поля; старые записи не удаляются.
# ============================================================

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID_RAW = os.getenv("OWNER_TELEGRAM_ID", "").strip()
OWNER_ID = int(OWNER_ID_RAW) if OWNER_ID_RAW else None
DB_PATH = Path(os.getenv("DB_PATH", "family_wallet.sqlite3"))
CURRENCY = os.getenv("CURRENCY", "₽")
APP_NAME = "Наш бюджет"

# Состояния диалога в памяти процесса. Незавершённый ввод не записывается в БД.
USER_STATE = {}

EXPENSE_CATEGORIES = [
    "Кредит", "Рассрочка №1", "Рассрочка №2", "Бензин", "Продукты",
    "Коммунальные услуги", "Связь и интернет", "Дети и лекарства",
    "Гигиена", "Бытовые покупки", "Транспорт", "Одежда",
    "Развлечения", "Прочее",
]
INCOME_CATEGORIES = ["Зарплата", "Пенсия", "Другой доход"]
DEFAULT_PLAN = {
    "Кредит": 8550, "Рассрочка №1": 4500, "Рассрочка №2": 17000 / 6,
    "Бензин": 14352, "Продукты": 21000, "Коммунальные услуги": 5000,
    "Связь и интернет": 3000, "Дети и лекарства": 4000, "Накопления": 7000,
    "Зарплата": 73000, "Пенсия": 4600,
}

def now_iso():
    return datetime.now().isoformat(timespec="seconds")

def month_key():
    return datetime.now().strftime("%Y-%m")

def rub(value):
    return f"{float(value):,.0f}".replace(",", " ") + f" {CURRENCY}"

def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con

def backup_database():
    """Создаёт резервную копию существующей БД через SQLite backup API."""
    if not DB_PATH.exists() or DB_PATH.stat().st_size == 0:
        return None
    backup_path = DB_PATH.with_name(
        DB_PATH.stem + "_backup_" + datetime.now().strftime("%Y%m%d_%H%M%S") + DB_PATH.suffix
    )
    src = sqlite3.connect(str(DB_PATH))
    dst = sqlite3.connect(str(backup_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return backup_path

def table_columns(con, table):
    return {row["name"] for row in con.execute(f"PRAGMA table_info({table})").fetchall()}

def init_db():
    # До любых миграций делаем физическую копию старой базы.
    backup_database()
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS operations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            category TEXT NOT NULL,
            amount REAL NOT NULL,
            note TEXT DEFAULT '',
            created_at TEXT NOT NULL
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS plans (
            user_id INTEGER NOT NULL,
            category TEXT NOT NULL,
            amount REAL NOT NULL,
            PRIMARY KEY (user_id, category)
        )""")

        # Новые поля добавляются без удаления или переписывания старых операций.
        if "family_id" not in table_columns(con, "operations"):
            con.execute("ALTER TABLE operations ADD COLUMN family_id INTEGER")
        if "family_id" not in table_columns(con, "plans"):
            con.execute("ALTER TABLE plans ADD COLUMN family_id INTEGER")

        con.execute("""CREATE TABLE IF NOT EXISTS families (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            owner_id INTEGER NOT NULL,
            created_at TEXT NOT NULL
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS family_members (
            family_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            role TEXT NOT NULL DEFAULT 'member',
            joined_at TEXT NOT NULL,
            PRIMARY KEY(family_id, user_id),
            FOREIGN KEY(family_id) REFERENCES families(id)
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS invite_codes (
            code TEXT PRIMARY KEY,
            family_id INTEGER NOT NULL,
            created_by INTEGER NOT NULL,
            expires_at TEXT NOT NULL,
            used_by INTEGER,
            created_at TEXT NOT NULL,
            FOREIGN KEY(family_id) REFERENCES families(id)
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            family_id INTEGER NOT NULL,
            created_by INTEGER NOT NULL,
            title TEXT NOT NULL,
            due_date TEXT,
            is_done INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            family_id INTEGER NOT NULL,
            created_by INTEGER NOT NULL,
            title TEXT NOT NULL,
            event_date TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS shopping_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            family_id INTEGER NOT NULL,
            created_by INTEGER NOT NULL,
            item TEXT NOT NULL,
            quantity TEXT DEFAULT '',
            is_done INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS goals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            family_id INTEGER NOT NULL,
            created_by INTEGER NOT NULL,
            title TEXT NOT NULL,
            target_amount REAL NOT NULL,
            current_amount REAL NOT NULL DEFAULT 0,
            due_date TEXT,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER PRIMARY KEY,
            notifications INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )""")
        con.execute("""CREATE TABLE IF NOT EXISTS subscriptions (
            family_id INTEGER PRIMARY KEY,
            plan TEXT NOT NULL DEFAULT 'free',
            status TEXT NOT NULL DEFAULT 'trial',
            provider TEXT DEFAULT '',
            external_id TEXT DEFAULT '',
            expires_at TEXT,
            updated_at TEXT NOT NULL
        )""")

        # Существующие данные остаются у их прежнего пользователя.
        # При OWNER_TELEGRAM_ID все прежние записи привязываются к его личной семье.
        legacy_users = set()
        if OWNER_ID is not None:
            legacy_users.add(OWNER_ID)
        else:
            legacy_users.update(
                r["user_id"] for r in con.execute(
                    "SELECT DISTINCT user_id FROM operations WHERE family_id IS NULL"
                ).fetchall()
            )
            legacy_users.update(
                r["user_id"] for r in con.execute(
                    "SELECT DISTINCT user_id FROM plans WHERE family_id IS NULL"
                ).fetchall()
            )

        for uid in legacy_users:
            family = con.execute(
                "SELECT id FROM families WHERE owner_id=? ORDER BY id LIMIT 1", (uid,)
            ).fetchone()
            if not family:
                cur = con.execute(
                    "INSERT INTO families(name,owner_id,created_at) VALUES(?,?,?)",
                    ("Моя семья", uid, now_iso())
                )
                family_id = cur.lastrowid
                con.execute(
                    "INSERT OR IGNORE INTO family_members(family_id,user_id,role,joined_at) VALUES(?,?,?,?)",
                    (family_id, uid, "owner", now_iso())
                )
                con.execute(
                    "INSERT OR IGNORE INTO subscriptions(family_id,plan,status,updated_at) VALUES(?,?,?,?)",
                    (family_id, "free", "trial", now_iso())
                )
            else:
                family_id = family["id"]
                con.execute(
                    "INSERT OR IGNORE INTO family_members(family_id,user_id,role,joined_at) VALUES(?,?,?,?)",
                    (family_id, uid, "owner", now_iso())
                )
            con.execute(
                "UPDATE operations SET family_id=? WHERE user_id=? AND family_id IS NULL",
                (family_id, uid)
            )
            con.execute(
                "UPDATE plans SET family_id=? WHERE user_id=? AND family_id IS NULL",
                (family_id, uid)
            )

        con.execute("CREATE INDEX IF NOT EXISTS idx_operations_family_date ON operations(family_id, created_at)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_tasks_family_date ON tasks(family_id, due_date)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_events_family_date ON events(family_id, event_date)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_shopping_family ON shopping_items(family_id, is_done)")

def get_family_id(user_id):
    with db() as con:
        row = con.execute(
            """SELECT family_id FROM family_members
               WHERE user_id=? ORDER BY role='owner' DESC LIMIT 1""", (user_id,)
        ).fetchone()
    return row["family_id"] if row else None

def ensure_user(user_id):
    with db() as con:
        row = con.execute(
            "SELECT family_id FROM family_members WHERE user_id=? LIMIT 1", (user_id,)
        ).fetchone()
        if row:
            family_id = row["family_id"]
        else:
            cur = con.execute(
                "INSERT INTO families(name,owner_id,created_at) VALUES(?,?,?)",
                ("Моя семья", user_id, now_iso())
            )
            family_id = cur.lastrowid
            con.execute(
                "INSERT INTO family_members(family_id,user_id,role,joined_at) VALUES(?,?,?,?)",
                (family_id, user_id, "owner", now_iso())
            )
            con.execute(
                "INSERT OR IGNORE INTO subscriptions(family_id,plan,status,updated_at) VALUES(?,?,?,?)",
                (family_id, "free", "trial", now_iso())
            )
        count = con.execute(
            "SELECT COUNT(*) n FROM plans WHERE family_id=?", (family_id,)
        ).fetchone()["n"]
        if count == 0:
            for category, amount in DEFAULT_PLAN.items():
                con.execute(
                    "INSERT OR IGNORE INTO plans(user_id,category,amount,family_id) VALUES(?,?,?,?)",
                    (user_id, category, amount, family_id)
                )
    return family_id

def allowed(update):
    if not update.effective_user:
        return False
    if OWNER_ID is not None and update.effective_user.id == OWNER_ID:
        return True
    # Если OWNER_ID задан, новые участники допускаются только через семейное приглашение.
    if OWNER_ID is not None:
        return get_family_id(update.effective_user.id) is not None
    return True

async def guard(update):
    if not allowed(update):
        if update.effective_message:
            await update.effective_message.reply_text(
                "Сначала создай семейный доступ через приглашение владельца."
            )
        return False
    return True

def home_keyboard():
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("➕ Расход"), KeyboardButton("💰 Доход")],
            [KeyboardButton("📊 Финансы"), KeyboardButton("📜 История")],
            [KeyboardButton("👨‍👩‍👧 Семья"), KeyboardButton("🛒 Покупки")],
            [KeyboardButton("📅 Планировщик"), KeyboardButton("🎯 Цели")],
            [KeyboardButton("📈 Аналитика"), KeyboardButton("⚙️ Настройки")],
            [KeyboardButton("❓ Помощь")],
        ],
        resize_keyboard=True
    )

def normalize_category(kind, raw):
    value = re.sub(r"\s+", " ", raw.strip()).casefold()
    catalog = INCOME_CATEGORIES if kind == "Доход" else EXPENSE_CATEGORIES
    aliases = {
        "еда": "Продукты", "продукты питания": "Продукты", "магазин": "Продукты",
        "бенз": "Бензин", "топливо": "Бензин", "коммуналка": "Коммунальные услуги",
        "жкх": "Коммунальные услуги", "интернет": "Связь и интернет",
        "телефон": "Связь и интернет", "лекарства": "Дети и лекарства",
        "аптека": "Дети и лекарства", "зарплата": "Зарплата", "пенсия": "Пенсия",
        "прочее": "Прочее", "другое": "Другой доход",
    }
    if value in aliases:
        return aliases[value]
    for category in catalog:
        if value == category.casefold():
            return category
    return raw.strip().capitalize()

def save_operation(user_id, family_id, kind, category, amount, note=""):
    with db() as con:
        con.execute(
            """INSERT INTO operations(user_id,kind,category,amount,note,created_at,family_id)
               VALUES(?,?,?,?,?,?,?)""",
            (user_id, kind, category, float(amount), note, now_iso(), family_id)
        )

def parse_amount(raw):
    try:
        amount = Decimal(raw.replace(" ", "").replace(",", "."))
        if amount <= 0 or amount > Decimal("100000000000"):
            return None
        return float(amount)
    except (InvalidOperation, ValueError):
        return None

def parse_quick(text):
    match = re.match(
        r"^\s*(расход|доход|накопления)\s+([\d\s.,]+)\s+(.+?)\s*$", text, re.I
    )
    if not match:
        return None
    raw_kind, raw_amount, category = match.groups()
    amount = parse_amount(raw_amount)
    if amount is None:
        return None
    low = raw_kind.casefold()
    kind = "Доход" if low == "доход" else ("Перевод в накопления" if low == "накопления" else "Расход")
    if kind == "Доход":
        category = normalize_category("Доход", category)
    else:
        category = normalize_category("Расход", category)
    return kind, category, amount

def family_totals(family_id, month):
    with db() as con:
        return con.execute(
            """SELECT kind,category,SUM(amount) amount
               FROM operations
               WHERE family_id=? AND substr(created_at,1,7)=?
               GROUP BY kind,category""", (family_id, month)
        ).fetchall()

def family_name(family_id):
    with db() as con:
        row = con.execute("SELECT name FROM families WHERE id=?", (family_id,)).fetchone()
    return row["name"] if row else "Семья"

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if OWNER_ID is not None and user.id != OWNER_ID and get_family_id(user.id) is None:
        await update.message.reply_text("Доступ закрыт. Попроси владельца прислать приглашение /join КОД.")
        return
    ensure_user(user.id)
    await update.message.reply_text(
        f"Привет! Это «{APP_NAME}» 💰\n\n"
        "Финансы, семейные дела, покупки, задачи и цели — в одном боте.\n"
        "Для начала выбери раздел в меню или отправь запись:\n"
        "Расход 1350 продукты\nДоход 73000 зарплата",
        reply_markup=home_keyboard()
    )

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    text = (
        "📚 Возможности «Нашего бюджета»\n\n"
        "ФИНАНСЫ\n"
        "Расход 1350 продукты\nДоход 73000 зарплата\n"
        "/month — сводка за месяц\n/history — последние операции\n"
        "/limits — остатки лимитов\n/plan Продукты 21000 — изменить лимит\n"
        "/edit ID сумма категория — изменить операцию\n/delete ID — удалить операцию\n"
        "/undo — удалить последнюю свою операцию\n\n"
        "СЕМЬЯ\n/family — участники\n/invite — создать приглашение на 7 дней\n/join КОД — принять приглашение\n\n"
        "ЗАДАЧИ И КАЛЕНДАРЬ\n/task Купить продукты | 2026-12-30\n/tasks — задачи\n/done ID — отметить выполненной\n"
        "/event 2026-12-30 Встреча — событие\n/calendar — ближайшие события\n\n"
        "ПОКУПКИ\n/shop add Молоко 2 л\n/shop list\n/shop done ID\n\n"
        "ЦЕЛИ\n/goal Отпуск 100000\n/goals\n/goaladd ID 5000\n\n"
        "АНАЛИТИКА И НАСТРОЙКИ\n/report — отчёт за текущий месяц\n/settings — настройки\n/tariff — тариф и статус\n"
    )
    await update.message.reply_text(text, reply_markup=home_keyboard())

async def finance_summary(update, context):
    uid = update.effective_user.id
    fid = ensure_user(uid)
    rows = family_totals(fid, month_key())
    income = sum(r["amount"] for r in rows if r["kind"] == "Доход")
    expense = sum(r["amount"] for r in rows if r["kind"] == "Расход")
    savings = sum(r["amount"] for r in rows if r["kind"] == "Перевод в накопления")
    await update.effective_message.reply_text(
        f"📊 Финансы семьи «{family_name(fid)}» за {month_key()}\n\n"
        f"Доходы: {rub(income)}\nРасходы: {rub(expense)}\n"
        f"В накопления: {rub(savings)}\n"
        f"Остаток: {rub(income-expense-savings)}",
        reply_markup=home_keyboard()
    )

async def month_cmd(update, context):
    if await guard(update):
        await finance_summary(update, context)

async def history_cmd(update, context):
    if not await guard(update):
        return
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        rows = con.execute(
            """SELECT id,user_id,kind,category,amount,note,created_at
               FROM operations WHERE family_id=? ORDER BY id DESC LIMIT 10""", (fid,)
        ).fetchall()
    if not rows:
        await update.effective_message.reply_text("Операций пока нет.", reply_markup=home_keyboard())
        return
    lines = ["📜 Последние 10 операций"]
    for row in rows:
        sign = "+" if row["kind"] == "Доход" else ("↗" if row["kind"] == "Перевод в накопления" else "−")
        lines.append(
            f"\n#{row['id']} · {row['created_at'][:16].replace('T',' ')}\n"
            f"{sign}{rub(row['amount'])} · {row['category']}"
            + (f"\n{row['note']}" if row["note"] else "")
        )
    lines.append("\nИзменить: /edit ID сумма категория\nУдалить: /delete ID")
    await update.effective_message.reply_text("\n".join(lines), reply_markup=home_keyboard())

async def limits_cmd(update, context):
    if not await guard(update):
        return
    uid = update.effective_user.id
    fid = ensure_user(uid)
    with db() as con:
        plans = con.execute(
            "SELECT category,amount FROM plans WHERE family_id=?", (fid,)
        ).fetchall()
        spent_rows = con.execute(
            """SELECT category,SUM(amount) amount FROM operations
               WHERE family_id=? AND kind='Расход' AND substr(created_at,1,7)=?
               GROUP BY category""", (fid, month_key())
        ).fetchall()
    spent = {r["category"]: r["amount"] for r in spent_rows}
    lines = [f"💳 Лимиты на {month_key()}"]
    for p in plans:
        cat = p["category"]
        if cat in INCOME_CATEGORIES or cat == "Накопления":
            continue
        used = spent.get(cat, 0)
        remaining = p["amount"] - used
        marker = "⚠️ " if remaining < 0 else ""
        lines.append(f"{marker}{cat}: {rub(remaining)} осталось из {rub(p['amount'])}")
    await update.effective_message.reply_text("\n".join(lines), reply_markup=home_keyboard())

async def plan_cmd(update, context):
    if not await guard(update):
        return
    if len(context.args) < 2:
        await update.message.reply_text("Формат: /plan Продукты 21000")
        return
    amount = parse_amount(context.args[-1])
    category = " ".join(context.args[:-1]).strip()
    if amount is None:
        await update.message.reply_text("Укажи положительную сумму. Например: /plan Продукты 21000")
        return
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        con.execute(
            """INSERT INTO plans(user_id,category,amount,family_id) VALUES(?,?,?,?)
               ON CONFLICT(user_id,category) DO UPDATE SET amount=excluded.amount,family_id=excluded.family_id""",
            (update.effective_user.id, category, amount, fid)
        )
    await update.message.reply_text(f"Лимит обновлён: {category} — {rub(amount)}")

async def edit_cmd(update, context):
    if not await guard(update):
        return
    if len(context.args) < 3:
        await update.message.reply_text("Формат: /edit ID сумма категория")
        return
    try:
        op_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("ID должен быть числом.")
        return
    amount = parse_amount(context.args[1])
    category = " ".join(context.args[2:]).strip()
    if amount is None:
        await update.message.reply_text("Сумма должна быть больше нуля.")
        return
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        row = con.execute(
            "SELECT id FROM operations WHERE id=? AND family_id=?", (op_id, fid)
        ).fetchone()
        if not row:
            await update.message.reply_text("Операция не найдена в вашей семье.")
            return
        con.execute(
            "UPDATE operations SET amount=?,category=? WHERE id=? AND family_id=?",
            (amount, category, op_id, fid)
        )
    await update.message.reply_text(f"Операция #{op_id} обновлена: {rub(amount)} · {category}")

async def delete_cmd(update, context):
    if not await guard(update):
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Формат: /delete ID")
        return
    op_id = int(context.args[0])
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        row = con.execute(
            "SELECT id,kind,category,amount FROM operations WHERE id=? AND family_id=?",
            (op_id, fid)
        ).fetchone()
    if not row:
        await update.message.reply_text("Операция не найдена.")
        return
    USER_STATE[update.effective_user.id] = {"action": "confirm_delete", "id": op_id}
    await update.message.reply_text(
        f"Удалить запись #{op_id}: {row['kind']} {rub(row['amount'])} · {row['category']}?\n"
        "Подтверди командой /confirm или отмени /cancel."
    )

async def confirm_cmd(update, context):
    if not await guard(update):
        return
    state = USER_STATE.get(update.effective_user.id, {})
    if state.get("action") != "confirm_delete":
        await update.message.reply_text("Нет ожидающего удаления.")
        return
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        con.execute(
            "DELETE FROM operations WHERE id=? AND family_id=?", (state["id"], fid)
        )
    USER_STATE.pop(update.effective_user.id, None)
    await update.message.reply_text("Операция удалена.", reply_markup=home_keyboard())

async def undo_cmd(update, context):
    if not await guard(update):
        return
    uid = update.effective_user.id
    fid = ensure_user(uid)
    with db() as con:
        row = con.execute(
            """SELECT id,kind,category,amount FROM operations
               WHERE family_id=? AND user_id=? ORDER BY id DESC LIMIT 1""", (fid, uid)
        ).fetchone()
        if row:
            con.execute("DELETE FROM operations WHERE id=?", (row["id"],))
    if row:
        await update.message.reply_text(
            f"Удалил твою последнюю запись: {row['kind']} {rub(row['amount'])} · {row['category']}"
        )
    else:
        await update.message.reply_text("Твоих операций пока нет.")

async def family_cmd(update, context):
    if not await guard(update):
        return
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        fam = con.execute("SELECT name,owner_id FROM families WHERE id=?", (fid,)).fetchone()
        members = con.execute(
            "SELECT user_id,role FROM family_members WHERE family_id=? ORDER BY role DESC",
            (fid,)
        ).fetchall()
    lines = [f"👨‍👩‍👧 {fam['name']}", f"Владелец Telegram ID: {fam['owner_id']}", "", "Участники:"]
    lines += [f"• {m['user_id']} — {m['role']}" for m in members]
    lines += ["", "Создать приглашение: /invite"]
    await update.message.reply_text("\n".join(lines), reply_markup=home_keyboard())

async def invite_cmd(update, context):
    if not await guard(update):
        return
    uid = update.effective_user.id
    fid = ensure_user(uid)
    with db() as con:
        role = con.execute(
            "SELECT role FROM family_members WHERE family_id=? AND user_id=?", (fid, uid)
        ).fetchone()
        if not role or role["role"] != "owner":
            await update.message.reply_text("Приглашения может создавать только владелец семьи.")
            return
        code = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8))
        expires = (datetime.now() + timedelta(days=7)).isoformat(timespec="seconds")
        con.execute(
            "INSERT INTO invite_codes(code,family_id,created_by,expires_at,created_at) VALUES(?,?,?,?,?)",
            (code, fid, uid, expires, now_iso())
        )
    await update.message.reply_text(
        f"Код приглашения: {code}\nДействует 7 дней.\n"
        "Пусть участник откроет бота и отправит: /join " + code
    )

async def join_cmd(update, context):
    if not context.args:
        await update.message.reply_text("Формат: /join КОД")
        return
    uid = update.effective_user.id
    code = context.args[0].upper().strip()
    with db() as con:
        inv = con.execute(
            "SELECT * FROM invite_codes WHERE code=? AND used_by IS NULL", (code,)
        ).fetchone()
        if not inv or inv["expires_at"] < now_iso():
            await update.message.reply_text("Код недействителен или срок его действия истёк.")
            return
        existing = con.execute(
            "SELECT family_id FROM family_members WHERE user_id=?", (uid,)
        ).fetchone()
        if existing and existing["family_id"] != inv["family_id"]:
            await update.message.reply_text(
                "У тебя уже есть семейный аккаунт. Автоматическое объединение отключено ради сохранности данных."
            )
            return
        con.execute(
            "INSERT OR IGNORE INTO family_members(family_id,user_id,role,joined_at) VALUES(?,?,?,?)",
            (inv["family_id"], uid, "member", now_iso())
        )
        con.execute("UPDATE invite_codes SET used_by=? WHERE code=?", (uid, code))
    await update.message.reply_text(
        f"Ты присоединился к семье «{family_name(inv['family_id'])}».",
        reply_markup=home_keyboard()
    )

async def task_cmd(update, context):
    if not await guard(update):
        return
    raw = " ".join(context.args).strip()
    if not raw:
        await update.message.reply_text("Формат: /task Купить продукты | 2026-12-30")
        return
    parts = [p.strip() for p in raw.split("|", 1)]
    title = parts[0]
    due = parts[1] if len(parts) > 1 else None
    if due:
        try:
            date.fromisoformat(due)
        except ValueError:
            await update.message.reply_text("Дата должна быть в формате ГГГГ-ММ-ДД.")
            return
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        cur = con.execute(
            "INSERT INTO tasks(family_id,created_by,title,due_date,created_at) VALUES(?,?,?,?,?)",
            (fid, update.effective_user.id, title, due, now_iso())
        )
    await update.message.reply_text(f"Задача добавлена: #{cur.lastrowid} · {title}")

async def tasks_cmd(update, context):
    if not await guard(update):
        return
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        rows = con.execute(
            "SELECT id,title,due_date FROM tasks WHERE family_id=? AND is_done=0 ORDER BY COALESCE(due_date,'9999-12-31'),id LIMIT 20",
            (fid,)
        ).fetchall()
    if not rows:
        await update.message.reply_text("Активных задач нет.")
        return
    lines = ["📋 Семейные задачи"]
    lines += [f"#{r['id']} · {r['title']}" + (f" — до {r['due_date']}" if r["due_date"] else "") for r in rows]
    lines.append("\nВыполнить: /done ID")
    await update.message.reply_text("\n".join(lines), reply_markup=home_keyboard())

async def done_cmd(update, context):
    if not await guard(update):
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Формат: /done ID")
        return
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        cur = con.execute(
            "UPDATE tasks SET is_done=1 WHERE id=? AND family_id=? AND is_done=0",
            (int(context.args[0]), fid)
        )
    await update.message.reply_text("Задача отмечена выполненной." if cur.rowcount else "Активная задача не найдена.")

async def event_cmd(update, context):
    if not await guard(update):
        return
    raw = " ".join(context.args).strip()
    match = re.match(r"^(\d{4}-\d{2}-\d{2})\s+(.+)$", raw)
    if not match:
        await update.message.reply_text("Формат: /event 2026-12-30 Встреча")
        return
    event_date, title = match.groups()
    try:
        date.fromisoformat(event_date)
    except ValueError:
        await update.message.reply_text("Некорректная дата.")
        return
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        cur = con.execute(
            "INSERT INTO events(family_id,created_by,title,event_date,created_at) VALUES(?,?,?,?,?)",
            (fid, update.effective_user.id, title, event_date, now_iso())
        )
    await update.message.reply_text(f"Событие добавлено: #{cur.lastrowid} · {event_date} · {title}")

async def calendar_cmd(update, context):
    if not await guard(update):
        return
    fid = ensure_user(update.effective_user.id)
    today = date.today().isoformat()
    with db() as con:
        rows = con.execute(
            "SELECT id,title,event_date FROM events WHERE family_id=? AND event_date>=? ORDER BY event_date LIMIT 20",
            (fid, today)
        ).fetchall()
    if not rows:
        await update.message.reply_text("Предстоящих событий нет.")
        return
    await update.message.reply_text(
        "📅 Ближайшие события\n\n" + "\n".join(
            f"#{r['id']} · {r['event_date']} · {r['title']}" for r in rows
        ), reply_markup=home_keyboard()
    )

async def shop_cmd(update, context):
    if not await guard(update):
        return
    if len(context.args) < 1:
        await update.message.reply_text("Команды: /shop add Молоко 2 л | /shop list | /shop done ID")
        return
    action = context.args[0].lower()
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        if action == "add":
            item = " ".join(context.args[1:]).strip()
            if not item:
                await update.message.reply_text("Напиши товар после add.")
                return
            cur = con.execute(
                "INSERT INTO shopping_items(family_id,created_by,item,created_at) VALUES(?,?,?,?)",
                (fid, update.effective_user.id, item, now_iso())
            )
            await update.message.reply_text(f"Добавил в список: #{cur.lastrowid} · {item}")
        elif action == "list":
            rows = con.execute(
                "SELECT id,item FROM shopping_items WHERE family_id=? AND is_done=0 ORDER BY id",
                (fid,)
            ).fetchall()
            if not rows:
                await update.message.reply_text("Список покупок пуст.")
                return
            await update.message.reply_text(
                "🛒 Нужно купить\n\n" + "\n".join(f"#{r['id']} · {r['item']}" for r in rows)
                + "\n\nОтметить: /shop done ID",
                reply_markup=home_keyboard()
            )
        elif action == "done":
            if len(context.args) < 2 or not context.args[1].isdigit():
                await update.message.reply_text("Формат: /shop done ID")
                return
            cur = con.execute(
                "UPDATE shopping_items SET is_done=1 WHERE id=? AND family_id=? AND is_done=0",
                (int(context.args[1]), fid)
            )
            await update.message.reply_text("Покупка отмечена." if cur.rowcount else "Товар не найден.")
        else:
            await update.message.reply_text("Используй: /shop add, /shop list или /shop done ID")

async def goal_cmd(update, context):
    if not await guard(update):
        return
    raw = " ".join(context.args).strip()
    parts = raw.rsplit(" ", 1)
    if len(parts) != 2:
        await update.message.reply_text("Формат: /goal Отпуск 100000")
        return
    title, amount_raw = parts
    amount = parse_amount(amount_raw)
    if amount is None:
        await update.message.reply_text("Целевая сумма должна быть больше нуля.")
        return
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        cur = con.execute(
            "INSERT INTO goals(family_id,created_by,title,target_amount,created_at) VALUES(?,?,?,?,?)",
            (fid, update.effective_user.id, title, amount, now_iso())
        )
    await update.message.reply_text(f"Цель создана: #{cur.lastrowid} · {title} · {rub(amount)}")

async def goals_cmd(update, context):
    if not await guard(update):
        return
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        rows = con.execute(
            "SELECT id,title,target_amount,current_amount FROM goals WHERE family_id=? AND is_active=1 ORDER BY id",
            (fid,)
        ).fetchall()
    if not rows:
        await update.message.reply_text("Целей пока нет. Создать: /goal Отпуск 100000")
        return
    lines = ["🎯 Семейные цели"]
    for r in rows:
        pct = min(100, (r["current_amount"] / r["target_amount"] * 100)) if r["target_amount"] else 0
        lines.append(
            f"#{r['id']} · {r['title']}\n{rub(r['current_amount'])} из {rub(r['target_amount'])} ({pct:.0f}%)"
        )
    lines.append("\nПополнить: /goaladd ID сумма")
    await update.message.reply_text("\n\n".join(lines), reply_markup=home_keyboard())

async def goaladd_cmd(update, context):
    if not await guard(update):
        return
    if len(context.args) != 2 or not context.args[0].isdigit():
        await update.message.reply_text("Формат: /goaladd ID 5000")
        return
    amount = parse_amount(context.args[1])
    if amount is None:
        await update.message.reply_text("Сумма должна быть больше нуля.")
        return
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        cur = con.execute(
            "UPDATE goals SET current_amount=current_amount+? WHERE id=? AND family_id=? AND is_active=1",
            (amount, int(context.args[0]), fid)
        )
    await update.message.reply_text("Цель пополнена." if cur.rowcount else "Активная цель не найдена.")

async def report_cmd(update, context):
    if not await guard(update):
        return
    fid = ensure_user(update.effective_user.id)
    rows = family_totals(fid, month_key())
    income = sum(r["amount"] for r in rows if r["kind"] == "Доход")
    expense = sum(r["amount"] for r in rows if r["kind"] == "Расход")
    by_cat = {}
    for r in rows:
        if r["kind"] == "Расход":
            by_cat[r["category"]] = by_cat.get(r["category"], 0) + r["amount"]
    lines = [f"📈 Отчёт за {month_key()}", f"Доходы: {rub(income)}", f"Расходы: {rub(expense)}",
             f"Разница: {rub(income-expense)}", "", "Расходы по категориям:"]
    if by_cat:
        lines.extend(f"• {cat}: {rub(val)}" for cat, val in sorted(by_cat.items(), key=lambda x: -x[1]))
    else:
        lines.append("Расходов пока нет.")
    await update.message.reply_text("\n".join(lines), reply_markup=home_keyboard())

async def settings_cmd(update, context):
    if not await guard(update):
        return
    uid = update.effective_user.id
    with db() as con:
        con.execute(
            "INSERT OR IGNORE INTO user_settings(user_id,created_at) VALUES(?,?)", (uid, now_iso())
        )
        row = con.execute("SELECT notifications FROM user_settings WHERE user_id=?", (uid,)).fetchone()
    await update.message.reply_text(
        "⚙️ Настройки\n"
        f"Уведомления: {'включены' if row['notifications'] else 'выключены'}\n"
        "Изменить: /notifications on или /notifications off"
    )

async def notifications_cmd(update, context):
    if not await guard(update):
        return
    if not context.args or context.args[0].lower() not in ("on", "off"):
        await update.message.reply_text("Формат: /notifications on или /notifications off")
        return
    value = 1 if context.args[0].lower() == "on" else 0
    with db() as con:
        con.execute(
            """INSERT INTO user_settings(user_id,notifications,created_at) VALUES(?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET notifications=excluded.notifications""",
            (update.effective_user.id, value, now_iso())
        )
    await update.message.reply_text("Уведомления включены." if value else "Уведомления выключены.")

async def tariff_cmd(update, context):
    if not await guard(update):
        return
    fid = ensure_user(update.effective_user.id)
    with db() as con:
        row = con.execute("SELECT plan,status,expires_at FROM subscriptions WHERE family_id=?", (fid,)).fetchone()
    await update.message.reply_text(
        f"💳 Тариф: {row['plan'] if row else 'free'}\n"
        f"Статус: {row['status'] if row else 'trial'}\n"
        f"Окончание: {row['expires_at'] or 'не задано' if row else 'не задано'}\n\n"
        "Оплата пока не подключена. Тарифная структура подготовлена; для приёма платежей нужен платёжный провайдер."
    )

async def cancel_cmd(update, context):
    USER_STATE.pop(update.effective_user.id, None)
    await update.message.reply_text("Действие отменено.", reply_markup=home_keyboard())

async def id_cmd(update, context):
    await update.message.reply_text(f"Твой Telegram ID: {update.effective_user.id}")

async def text_handler(update, context):
    if not await guard(update):
        return
    text = (update.message.text or "").strip()
    uid = update.effective_user.id
    fid = ensure_user(uid)

    # Подтверждение удаления кнопкой/текстом.
    state = USER_STATE.get(uid)
    if state and state.get("action") == "confirm_delete":
        if text.casefold() in ("да", "подтвердить", "удалить"):
            with db() as con:
                con.execute("DELETE FROM operations WHERE id=? AND family_id=?", (state["id"], fid))
            USER_STATE.pop(uid, None)
            await update.message.reply_text("Операция удалена.", reply_markup=home_keyboard())
        elif text.casefold() in ("нет", "отмена", "отменить"):
            USER_STATE.pop(uid, None)
            await update.message.reply_text("Удаление отменено.", reply_markup=home_keyboard())
        else:
            await update.message.reply_text("Ответь «Да» или «Нет».")
        return

    if text in ("➕ Расход", "💰 Доход"):
        USER_STATE[uid] = {"action": "add_operation", "kind": "Расход" if text == "➕ Расход" else "Доход"}
        await update.message.reply_text(
            "Отправь сумму и категорию одним сообщением.\nНапример: 1350 продукты\n\n"
            "Категории: " + ", ".join(EXPENSE_CATEGORIES if text == "➕ Расход" else INCOME_CATEGORIES)
        )
        return
    if text == "📊 Финансы":
        await finance_summary(update, context); return
    if text == "📜 История":
        await history_cmd(update, context); return
    if text == "👨‍👩‍👧 Семья":
        await family_cmd(update, context); return
    if text == "🛒 Покупки":
        await update.message.reply_text("Покупки:\n/shop add Молоко 2 л\n/shop list\n/shop done ID"); return
    if text == "📅 Планировщик":
        await update.message.reply_text("Планировщик:\n/task Купить продукты | 2026-12-30\n/tasks\n/event 2026-12-30 Встреча\n/calendar"); return
    if text == "🎯 Цели":
        await goals_cmd(update, context); return
    if text == "📈 Аналитика":
        await report_cmd(update, context); return
    if text == "⚙️ Настройки":
        await settings_cmd(update, context); return
    if text == "❓ Помощь":
        await help_cmd(update, context); return

    parsed = parse_quick(text)
    if parsed:
        kind, category, amount = parsed
        save_operation(uid, fid, kind, category, amount)
        await update.message.reply_text(
            f"Записал: {kind.lower()} {rub(amount)} · {category}", reply_markup=home_keyboard()
        )
        return

    if state and state.get("action") == "add_operation":
        match = re.match(r"^\s*([\d\s.,]+)\s+(.+?)\s*$", text)
        if match:
            amount = parse_amount(match.group(1))
            if amount is not None:
                kind = state["kind"]
                category = normalize_category(kind, match.group(2))
                save_operation(uid, fid, kind, category, amount)
                USER_STATE.pop(uid, None)
                await update.message.reply_text(
                    f"Записал: {kind.lower()} {rub(amount)} · {category}",
                    reply_markup=home_keyboard()
                )
                return
        await update.message.reply_text("Не распознал. Пример: 1350 продукты. Для отмены /cancel.")
        return

    # Базовое понимание коротких естественных фраз без внешнего ИИ API.
    low = text.casefold()
    if low.startswith(("добавь задачу ", "задача ")):
        title = text.split(" ", 2)[-1]
        with db() as con:
            con.execute(
                "INSERT INTO tasks(family_id,created_by,title,created_at) VALUES(?,?,?,?)",
                (fid, uid, title, now_iso())
            )
        await update.message.reply_text(f"Добавил задачу: {title}")
        return
    if low.startswith(("купить ", "добавь покупку ")):
        item = text.split(" ", 1)[1] if low.startswith("купить ") else text[len("добавь покупку "):]
        with db() as con:
            con.execute(
                "INSERT INTO shopping_items(family_id,created_by,item,created_at) VALUES(?,?,?,?)",
                (fid, uid, item, now_iso())
            )
        await update.message.reply_text(f"Добавил в покупки: {item}")
        return

    await update.message.reply_text(
        "Не распознал сообщение. Используй кнопки меню или /help.",
        reply_markup=home_keyboard()
    )

def main():
    if not TOKEN:
        raise SystemExit("Не найден BOT_TOKEN. Добавь его в переменные окружения Railway.")
    init_db()
    app = Application.builder().token(TOKEN).build()

    commands = [
        ("start", start), ("help", help_cmd), ("month", month_cmd),
        ("history", history_cmd), ("limits", limits_cmd), ("plan", plan_cmd),
        ("edit", edit_cmd), ("delete", delete_cmd), ("confirm", confirm_cmd),
        ("undo", undo_cmd), ("family", family_cmd), ("invite", invite_cmd),
        ("join", join_cmd), ("task", task_cmd), ("tasks", tasks_cmd),
        ("done", done_cmd), ("event", event_cmd), ("calendar", calendar_cmd),
        ("shop", shop_cmd), ("goal", goal_cmd), ("goals", goals_cmd),
        ("goaladd", goaladd_cmd), ("report", report_cmd), ("settings", settings_cmd),
        ("notifications", notifications_cmd), ("tariff", tariff_cmd),
        ("cancel", cancel_cmd), ("id", id_cmd),
    ]
    for command, handler in commands:
        app.add_handler(CommandHandler(command, handler))

    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    print(f"{APP_NAME} is running...")
    app.run_polling()

if __name__ == "__main__":
    main()
