"""Веб-интерфейс Telegram Mini App для проекта «Наш бюджет».

Использует существующий bot.py и ту же SQLite-базу через DB_PATH.
Не создаёт отдельную базу и не переносит старые операции.
"""

import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qsl

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

import bot


ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
INDEX_FILE = STATIC_DIR / "index.html"
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

# Один процесс Telegram polling на один Railway-сервис.
# Не запускайте несколько реплик этого сервиса без выноса бота в отдельный worker.
bot_process = None


class OperationInput(BaseModel):
    kind: str = Field(pattern=r"^(Расход|Доход)$")
    category: str = Field(min_length=1, max_length=60)
    amount: float = Field(gt=0, le=1_000_000_000)
    note: str = Field(default="", max_length=200)


def verify_telegram_init_data(init_data: str):
    """Проверяет подпись Telegram Web App initData и возвращает данные пользователя."""
    if not BOT_TOKEN:
        raise HTTPException(status_code=503, detail="На сервере не настроен BOT_TOKEN")
    if not init_data:
        raise HTTPException(status_code=401, detail="Открой приложение через Telegram")

    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
        values = dict(pairs)
    except (ValueError, TypeError):
        raise HTTPException(status_code=401, detail="Некорректные данные Telegram")

    received_hash = values.pop("hash", None)
    # signature используется для отдельной Ed25519-проверки Telegram и
    # не входит в HMAC data-check-string для проверки через токен бота.
    values.pop("signature", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="В данных Telegram отсутствует подпись")

    data_check_string = "\n".join(
        f"{key}={value}" for key, value in sorted(values.items())
    )
    secret_key = hmac.new(
        key=b"WebAppData", msg=BOT_TOKEN.encode("utf-8"), digestmod=hashlib.sha256
    ).digest()
    calculated_hash = hmac.new(
        key=secret_key,
        msg=data_check_string.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(status_code=401, detail="Не удалось проверить подпись Telegram")

    try:
        auth_date = int(values.get("auth_date", "0"))
        user = json.loads(values.get("user", "{}"))
        user_id = int(user["id"])
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="В данных Telegram нет корректного пользователя")

    now = int(time.time())
    # Не принимаем данные из будущего и сессии старше суток.
    if auth_date > now + 60 or now - auth_date > 86400:
        raise HTTPException(status_code=401, detail="Сессия устарела. Закрой и заново открой приложение в Telegram")

    # Сохраняем ту же модель доступа, что и у Telegram-бота:
    # владелец или уже добавленный участник семьи.
    family_id = bot.get_family_id(user_id)
    if bot.OWNER_ID is not None and user_id != bot.OWNER_ID and family_id is None:
        raise HTTPException(status_code=403, detail="Нет доступа к семейному бюджету. Сначала попроси приглашение владельца.")

    # Для владельца/нового пользователя создаём семейную запись так же,
    # как это делает сам бот. Старые операции с family_id=NULL не затрагиваются.
    if family_id is None:
        family_id = bot.ensure_user(user_id)

    return user, user_id, family_id


def get_authorized_user(authorization: str):
    """Извлекает initData из заголовка Authorization: tma <initData>."""
    if not authorization:
        raise HTTPException(status_code=401, detail="Нет авторизации Telegram")
    scheme, separator, credentials = authorization.partition(" ")
    if not separator or scheme.lower() != "tma":
        raise HTTPException(status_code=401, detail="Неверный формат авторизации")
    return verify_telegram_init_data(credentials.strip())


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Подготовка базы и запуск существующего Telegram-бота."""
    global bot_process

    if not INDEX_FILE.is_file():
        raise RuntimeError("Не найден файл static/index.html. Проверь загрузку папки static в GitHub.")
    if not (ROOT / "bot.py").is_file():
        raise RuntimeError("Не найден bot.py. Веб-интерфейс должен лежать рядом с bot.py.")

    # Используем функцию и DB_PATH из существующего bot.py.
    bot.init_db()

    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных Railway.")

    if bot_process is None or bot_process.poll() is not None:
        bot_process = subprocess.Popen(
            [sys.executable, str(ROOT / "bot.py")],
            cwd=str(ROOT),
            env=os.environ.copy(),
        )

    try:
        yield
    finally:
        if bot_process is not None and bot_process.poll() is None:
            bot_process.terminate()
            try:
                bot_process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                bot_process.kill()
                bot_process.wait(timeout=5)
        bot_process = None


app = FastAPI(
    title="Наш бюджет",
    description="Веб-интерфейс семейного бюджета",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)


@app.get("/", include_in_schema=False)
def index():
    if not INDEX_FILE.is_file():
        raise HTTPException(status_code=404, detail="Не найден интерфейс приложения")
    return FileResponse(INDEX_FILE)


@app.get("/health", include_in_schema=False)
def health():
    return {"status": "ok", "service": "nash-byudzhet"}


@app.get("/api/dashboard")
def dashboard(authorization: str = Header(default="", alias="Authorization")):
    user, _user_id, family_id = get_authorized_user(authorization)
    month = bot.month_key()
    rows = bot.family_totals(family_id, month)

    income = sum(float(row["amount"] or 0) for row in rows if row["kind"] == "Доход")
    expense = sum(float(row["amount"] or 0) for row in rows if row["kind"] == "Расход")
    savings = sum(
        float(row["amount"] or 0)
        for row in rows
        if row["kind"] == "Перевод в накопления"
    )
    categories = [
        {"name": row["category"], "amount": float(row["amount"] or 0)}
        for row in rows
        if row["kind"] == "Расход"
    ]

    # В выборку попадают только операции, явно относящиеся к этой семье.
    # Старые приватные строки с family_id=NULL не раскрываются.
    with bot.db() as connection:
        recent = connection.execute(
            """SELECT id, kind, category, amount, note, created_at
               FROM operations
               WHERE family_id = ?
               ORDER BY id DESC
               LIMIT 8""",
            (family_id,),
        ).fetchall()

    first_name = user.get("first_name") or "Пользователь"
    return {
        "name": first_name,
        "family": bot.family_name(family_id),
        "month": month,
        "income": income,
        "expense": expense,
        "savings": savings,
        "balance": income - expense - savings,
        "categories": categories,
        "operations": [dict(row) for row in recent],
    }


@app.get("/api/operations")
def list_operations(
    authorization: str = Header(default="", alias="Authorization"),
    limit: int = Query(default=30, ge=1, le=100),
):
    _user, _user_id, family_id = get_authorized_user(authorization)
    with bot.db() as connection:
        rows = connection.execute(
            """SELECT id, kind, category, amount, note, created_at
               FROM operations
               WHERE family_id = ?
               ORDER BY id DESC
               LIMIT ?""",
            (family_id, limit),
        ).fetchall()
    return {"items": [dict(row) for row in rows]}


@app.post("/api/operations")
def create_operation(
    data: OperationInput,
    authorization: str = Header(default="", alias="Authorization"),
):
    _user, user_id, family_id = get_authorized_user(authorization)
    category = data.category.strip()
    note = data.note.strip()
    if not category:
        raise HTTPException(status_code=422, detail="Укажи категорию операции")

    try:
        bot.save_operation(
            user_id,
            family_id,
            data.kind,
            category,
            data.amount,
            note,
        )
    except Exception:
        # Подробности ошибки остаются в серверных логах, клиенту не отдаём SQL/пути.
        raise HTTPException(status_code=500, detail="Не удалось сохранить операцию")

    return JSONResponse({"ok": True}, status_code=201)
