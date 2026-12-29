import hashlib, hmac, json, os, time, threading
from pathlib import Path
from urllib.parse import parse_qsl
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
import bot

ROOT = Path(__file__).resolve().parent
TOKEN = os.getenv("BOT_TOKEN", "").strip()
app = FastAPI(title="Наш бюджет", docs_url=None, redoc_url=None)
bot_process = None

def verify(init_data):
    if not TOKEN or not init_data:
        raise HTTPException(401, "Открой приложение через Telegram")
    values = dict(parse_qsl(init_data, keep_blank_values=True))
    received = values.pop("hash", None)
    if not received:
        raise HTTPException(401, "Некорректная авторизация Telegram")
    check = "\n".join(f"{k}={v}" for k,v in sorted(values.items()))
    secret = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        raise HTTPException(401, "Не удалось проверить Telegram")
    try:
        auth_date = int(values.get("auth_date", "0"))
        user = json.loads(values.get("user", "{}"))
        uid = int(user["id"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        raise HTTPException(401, "Повреждены данные Telegram")
    if time.time() - auth_date > 86400:
        raise HTTPException(401, "Сессия устарела. Открой приложение заново")
    if bot.OWNER_ID is not None and uid != bot.OWNER_ID and bot.get_family_id(uid) is None:
        raise HTTPException(403, "Нет доступа к семейному бюджету")
    fid = bot.get_family_id(uid) or bot.ensure_user(uid)
    return user, uid, fid

def auth_user(authorization):
    return verify(authorization.removeprefix("tma ").strip())

class Operation(BaseModel):
    kind: str = Field(pattern="^(Расход|Доход)$")
    category: str = Field(min_length=1, max_length=60)
    amount: float = Field(gt=0, le=1_000_000_000)
    note: str = Field(default="", max_length=200)

@app.on_event("startup")
def init_database():
    global bot_process
    # Веб-интерфейс и Telegram-бот используют одну и ту же DB_PATH.
    bot.init_db()
    if bot_process is None or bot_process.poll() is not None:
        bot_process = subprocess.Popen([sys.executable, str(ROOT / "bot.py")])

@app.on_event("shutdown")
def stop_telegram_bot():
    global bot_process
    if bot_process is not None and bot_process.poll() is None:
        bot_process.terminate()
        try:
            bot_process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            bot_process.kill()

@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")

@app.get("/health")
def health():
    return {"status":"ok"}

@app.get("/api/dashboard")
def dashboard(authorization: str = Header(default="", alias="Authorization")):
    user, uid, fid = auth_user(authorization)
    rows = bot.family_totals(fid, bot.month_key())
    income = sum(float(r["amount"]) for r in rows if r["kind"] == "Доход")
    expense = sum(float(r["amount"]) for r in rows if r["kind"] == "Расход")
    savings = sum(float(r["amount"]) for r in rows if r["kind"] == "Перевод в накопления")
    cats = [{"name":r["category"],"amount":float(r["amount"])} for r in rows if r["kind"]=="Расход"]
    with bot.db() as con:
        ops = con.execute("SELECT id,kind,category,amount,note,created_at FROM operations WHERE family_id=? ORDER BY id DESC LIMIT 8",(fid,)).fetchall()
    return {"name":user.get("first_name","Друг"),"family":bot.family_name(fid),"month":bot.month_key(),
            "income":income,"expense":expense,"savings":savings,"balance":income-expense-savings,
            "categories":cats,"operations":[dict(x) for x in ops]}

@app.get("/api/operations")
def operations(authorization: str = Header(default="", alias="Authorization"), limit:int=30):
    _,_,fid = auth_user(authorization)
    with bot.db() as con:
        rows=con.execute("SELECT id,kind,category,amount,note,created_at FROM operations WHERE family_id=? ORDER BY id DESC LIMIT ?",(fid,max(1,min(limit,100)))).fetchall()
    return {"items":[dict(x) for x in rows]}

@app.post("/api/operations")
def add_operation(data:Operation, authorization:str=Header(default="",alias="Authorization")):
    _,uid,fid=auth_user(authorization)
    bot.save_operation(uid,fid,data.kind,data.category.strip(),data.amount,data.note.strip())
    return {"ok":True}
