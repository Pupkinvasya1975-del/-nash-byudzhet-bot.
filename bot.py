import os
import re
import sqlite3
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dotenv import load_dotenv
from telegram import Update, ReplyKeyboardMarkup, KeyboardButton
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ConversationHandler,
    ContextTypes, filters,
)

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID_RAW = os.getenv("OWNER_TELEGRAM_ID", "").strip()
OWNER_ID = int(OWNER_ID_RAW) if OWNER_ID_RAW else None
DB_PATH = Path(os.getenv("DB_PATH", "family_wallet.sqlite3"))

INCOME, EXPENSE, DESCRIPTION = range(3)

CATEGORIES = {
    "Доход": ["Зарплата", "Пенсия", "Другой доход"],
    "Расход": [
        "Кредит", "Рассрочка №1", "Рассрочка №2", "Бензин", "Продукты",
        "Коммунальные услуги", "Связь и интернет", "Дети и лекарства",
        "Гигиена", "Бытовые покупки", "Транспорт", "Одежда", "Развлечения",
        "Прочее",
    ],
}

# Starting monthly plan based on the figures discussed. Edit with /plan.
DEFAULT_PLAN = {
    "Кредит": 8550,
    "Рассрочка №1": 4500,
    "Рассрочка №2": 17000 / 6,
    "Бензин": 14352,
    "Продукты": 21000,
    "Коммунальные услуги": 5000,
    "Связь и интернет": 3000,
    "Дети и лекарства": 4000,
    "Накопления": 7000,
}
INCOME_PLAN = {"Зарплата": 73000, "Пенсия": 4600}

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def init_db():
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

def allowed(update: Update) -> bool:
    return OWNER_ID is None or (update.effective_user and update.effective_user.id == OWNER_ID)

async def guard(update: Update) -> bool:
    if not allowed(update):
        if update.message:
            await update.message.reply_text("Этот бот закрытый. Доступ не разрешён.")
        return False
    return True

def rub(value):
    return f"{value:,.0f}".replace(",", " ") + " ₽"

def month_key():
    return datetime.now().strftime("%Y-%m")

def save_operation(user_id, kind, category, amount, note=""):
    with db() as con:
        con.execute(
            "INSERT INTO operations(user_id,kind,category,amount,note,created_at) VALUES(?,?,?,?,?,?)",
            (user_id, kind, category, float(amount), note, datetime.now().isoformat(timespec="seconds")),
        )

def totals(user_id, month):
    with db() as con:
        rows = con.execute(
            """SELECT kind, category, SUM(amount) amount FROM operations
               WHERE user_id=? AND substr(created_at,1,7)=?
               GROUP BY kind, category""", (user_id, month)
        ).fetchall()
    return rows

def get_plan(user_id):
    with db() as con:
        rows = con.execute("SELECT category,amount FROM plans WHERE user_id=?", (user_id,)).fetchall()
    if rows:
        return {r["category"]: r["amount"] for r in rows}
    return {**DEFAULT_PLAN, **INCOME_PLAN}

def ensure_plan(user_id):
    with db() as con:
        count = con.execute("SELECT COUNT(*) n FROM plans WHERE user_id=?", (user_id,)).fetchone()["n"]
        if count == 0:
            for cat, amount in {**DEFAULT_PLAN, **INCOME_PLAN}.items():
                con.execute("INSERT OR REPLACE INTO plans(user_id,category,amount) VALUES(?,?,?)",
                            (user_id, cat, amount))

def home_keyboard():
    return ReplyKeyboardMarkup(
        [[KeyboardButton("➕ Расход"), KeyboardButton("💰 Доход")],
         [KeyboardButton("📊 Месяц"), KeyboardButton("💳 Остатки лимитов")],
         [KeyboardButton("❓ Помощь")]],
        resize_keyboard=True
    )

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update): return
    ensure_plan(update.effective_user.id)
    await update.message.reply_text(
        "Привет! Это «Семейный кошелёк».\n\n"
        "Быстрая запись одним сообщением:\n"
        "Расход 1350 продукты\n"
        "Доход 73000 зарплата\n\n"
        "Или нажми кнопки ниже. Команда /month покажет сводку.",
        reply_markup=home_keyboard()
    )

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update): return
    await update.message.reply_text(
        "Команды:\n"
        "/start — главное меню\n"
        "/month — доходы, расходы и остаток за месяц\n"
        "/limits — лимиты по категориям\n"
        "/plan Категория сумма — изменить месячный план\n"
        "/undo — удалить последнюю операцию\n"
        "/id — показать твой Telegram ID\n\n"
        "Быстрая запись:\n"
        "Расход 552 бензин\n"
        "Доход 4600 пенсия\n"
        "Сумма указывается в рублях. Категорию можно писать обычными словами."
    )

def parse_quick(text):
    m = re.match(r"^\s*(расход|доход|накопления)\s+([\d\s.,]+)\s+(.+?)\s*$", text, re.I)
    if not m:
        return None
    kind_raw, amount_raw, category = m.groups()
    try:
        amount = Decimal(amount_raw.replace(" ", "").replace(",", "."))
    except InvalidOperation:
        return None
    if amount <= 0:
        return None
    kind = "Доход" if kind_raw.lower() == "доход" else ("Перевод в накопления" if kind_raw.lower() == "накопления" else "Расход")
    return kind, category.strip(), float(amount)

async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update): return
    text = update.message.text.strip()
    if text == "📊 Месяц":
        return await month_cmd(update, context)
    if text == "💳 Остатки лимитов":
        return await limits_cmd(update, context)
    if text == "❓ Помощь":
        return await help_cmd(update, context)
    if text in ("➕ Расход", "💰 Доход"):
        context.user_data["kind"] = "Расход" if text == "➕ Расход" else "Доход"
        cats = CATEGORIES[context.user_data["kind"]]
        await update.message.reply_text(
            "Напиши сумму и категорию, например:\n1350 продукты\n\nКатегории: " + ", ".join(cats)
        )
        return DESCRIPTION
    parsed = parse_quick(text)
    if parsed:
        kind, category, amount = parsed
        save_operation(update.effective_user.id, kind, category, amount)
        await update.message.reply_text(f"Записал: {kind.lower()} {rub(amount)} · {category}", reply_markup=home_keyboard())
        return ConversationHandler.END
    if context.user_data.get("kind") in ("Расход", "Доход"):
        m = re.match(r"^\s*([\d\s.,]+)\s+(.+?)\s*$", text)
        if m:
            try:
                amount = float(m.group(1).replace(" ", "").replace(",", "."))
                category = m.group(2).strip()
                if amount > 0:
                    save_operation(update.effective_user.id, context.user_data["kind"], category, amount)
                    context.user_data.pop("kind", None)
                    await update.message.reply_text(f"Записал: {rub(amount)} · {category}", reply_markup=home_keyboard())
                    return ConversationHandler.END
            except ValueError:
                pass
    await update.message.reply_text("Не распознал запись. Пример: Расход 1350 продукты\nИли нажми «Помощь».", reply_markup=home_keyboard())

async def month_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update): return
    user_id = update.effective_user.id
    rows = totals(user_id, month_key())
    income = sum(r["amount"] for r in rows if r["kind"] == "Доход")
    expense = sum(r["amount"] for r in rows if r["kind"] == "Расход")
    savings = sum(r["amount"] for r in rows if r["kind"] == "Перевод в накопления")
    by_cat = {}
    for r in rows:
        if r["kind"] == "Расход":
            by_cat[r["category"]] = by_cat.get(r["category"], 0) + r["amount"]
    lines = [f"📊 Сводка за {month_key()}", "", f"Доходы: {rub(income)}",
             f"Расходы: {rub(expense)}", f"В накопления: {rub(savings)}",
             f"Остаток по записанным операциям: {rub(income-expense-savings)}"]
    if by_cat:
        lines += ["", "Расходы по категориям:"]
        lines += [f"• {cat}: {rub(val)}" for cat, val in sorted(by_cat.items(), key=lambda x: -x[1])]
    await update.message.reply_text("\n".join(lines), reply_markup=home_keyboard())

async def limits_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update): return
    user_id = update.effective_user.id
    plan = get_plan(user_id)
    rows = totals(user_id, month_key())
    spent = {}
    for r in rows:
        if r["kind"] == "Расход":
            spent[r["category"]] = spent.get(r["category"], 0) + r["amount"]
    lines = [f"💳 Лимиты на {month_key()}"]
    for cat, limit in plan.items():
        if cat in INCOME_PLAN or cat == "Накопления": continue
        used = spent.get(cat, 0)
        lines.append(f"{cat}: {rub(max(0, limit-used))} осталось из {rub(limit)}")
    await update.message.reply_text("\n".join(lines), reply_markup=home_keyboard())

async def plan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update): return
    if len(context.args) < 2:
        await update.message.reply_text("Формат: /plan Продукты 21000")
        return
    try:
        amount = float(context.args[-1].replace(",", "."))
        category = " ".join(context.args[:-1])
        if amount < 0: raise ValueError()
    except ValueError:
        await update.message.reply_text("Сумма должна быть положительным числом.")
        return
    with db() as con:
        con.execute("INSERT OR REPLACE INTO plans(user_id,category,amount) VALUES(?,?,?)",
                    (update.effective_user.id, category, amount))
    await update.message.reply_text(f"План обновлён: {category} — {rub(amount)}")

async def undo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update): return
    with db() as con:
        row = con.execute("SELECT id,kind,category,amount FROM operations WHERE user_id=? ORDER BY id DESC LIMIT 1",
                          (update.effective_user.id,)).fetchone()
        if row:
            con.execute("DELETE FROM operations WHERE id=?", (row["id"],))
    if row:
        await update.message.reply_text(f"Удалил последнюю запись: {row['kind']} {rub(row['amount'])} · {row['category']}")
    else:
        await update.message.reply_text("Пока нечего удалять.")

async def id_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Твой Telegram ID: {update.effective_user.id}")

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("kind", None)
    await update.message.reply_text("Отменил.", reply_markup=home_keyboard())
    return ConversationHandler.END

def main():
    if not TOKEN:
        raise SystemExit("Не найден BOT_TOKEN. Создай файл .env по примеру .env.example.")
    init_db()
    app = Application.builder().token(TOKEN).build()
    conv = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex(r"^(➕ Расход|💰 Доход)$"), text_handler)],
        states={DESCRIPTION: [MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler)]},
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("month", month_cmd))
    app.add_handler(CommandHandler("limits", limits_cmd))
    app.add_handler(CommandHandler("plan", plan_cmd))
    app.add_handler(CommandHandler("undo", undo_cmd))
    app.add_handler(CommandHandler("id", id_cmd))
    app.add_handler(conv)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    print("Family Wallet bot is running...")
    app.run_polling()

if __name__ == "__main__":
    main()
