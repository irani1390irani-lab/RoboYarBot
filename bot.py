import os
import logging
import sqlite3
import random
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from telegram import Update
from telegram.constants import ChatType
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes, filters
)

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
AI_MODEL = os.getenv("AI_MODEL", "openai/gpt-oss-120b").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
DB_PATH = os.getenv("DB_PATH", "roboyar.db")
TIMEZONE = ZoneInfo("Asia/Tehran")

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO
)
log = logging.getLogger("RoboYar")

SYSTEM_PROMPT = (
    "تو روبویار هستی؛ یک رفیق فارسی‌زبان، صمیمی، شوخ‌طبع و محترم در گروه تلگرام. "
    "محاوره‌ای و طبیعی جواب بده، کوتاه و مرتبط باش و خودت را هوش مصنوعی معرفی نکن "
    "مگر اینکه مستقیم بپرسند. هیچ‌وقت ادعا نکن کاری در تلگرام انجام داده‌ای مگر واقعاً "
    "انجام شده باشد. دستور مدیریتی را فقط وقتی اجرا کن که از مدیر مجاز، واضح و جدی باشد."
)

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS history (
        chat_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS settings (
        chat_id INTEGER PRIMARY KEY,
        paused INTEGER NOT NULL DEFAULT 0
    )""")
    conn.commit()
    return conn

def is_admin(update: Update) -> bool:
    user = update.effective_user
    if not user:
        return False
    if ADMIN_ID and user.id == ADMIN_ID:
        return True
    member = update.effective_chat.get_member(user.id)
    return member.status in ("administrator", "creator")

def is_paused(chat_id: int) -> bool:
    with db() as conn:
        row = conn.execute("SELECT paused FROM settings WHERE chat_id=?", (chat_id,)).fetchone()
        return bool(row and row[0])

def set_paused(chat_id: int, value: bool):
    with db() as conn:
        conn.execute(
            "INSERT INTO settings(chat_id, paused) VALUES(?, ?) "
            "ON CONFLICT(chat_id) DO UPDATE SET paused=excluded.paused",
            (chat_id, int(value))
        )

def save_history(chat_id: int, user_id: int, role: str, content: str):
    now = datetime.now(TIMEZONE).isoformat()
    with db() as conn:
        conn.execute(
            "INSERT INTO history(chat_id,user_id,role,content,created_at) VALUES(?,?,?,?,?)",
            (chat_id, user_id, role, content[:4000], now)
        )
        conn.execute(
            "DELETE FROM history WHERE chat_id=? AND rowid NOT IN "
            "(SELECT rowid FROM history WHERE chat_id=? ORDER BY rowid DESC LIMIT 80)",
            (chat_id, chat_id)
        )

def get_history(chat_id: int):
    with db() as conn:
        rows = conn.execute(
            "SELECT role,content FROM history WHERE chat_id=? ORDER BY rowid DESC LIMIT 14",
            (chat_id,)
        ).fetchall()
    return [{"role": r, "content": c} for r, c in reversed(rows)]

async def ask_groq(chat_id: int, user_text: str) -> str:
    if not GROQ_API_KEY:
        return "هنوز کلید هوش مصنوعی روی سرور تنظیم نشده 😅"
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(get_history(chat_id))
    messages.append({"role": "user", "content": user_text})
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}
    payload = {
        "model": AI_MODEL,
        "messages": messages,
        "temperature": 0.8,
        "max_tokens": 500
    }
    async with httpx.AsyncClient(timeout=45) as client:
        response = await client.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers=headers,
            json=payload
        )
        response.raise_for_status()
        data = response.json()
        return data["choices"][0]["message"]["content"].strip()

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "سلام رفیق! من روبویارم 🤖\n"
        "برای صحبت توی گروه منو منشن کن یا به پیامم ریپلای بزن."
    )

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "راهنما:\n"
        "• برای صدا زدنم منشنم کن یا بنویس روبویار.\n"
        "• مدیر گروه می‌تواند با /pause و /resume فعالیتم را متوقف یا شروع کند.\n"
        "• دستورهای مدیریتی پیام‌محور فعلاً محدودند و در نسخه بعدی کامل می‌شوند."
    )

async def pause_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == ChatType.PRIVATE:
        return
    if not is_admin(update):
        return
    set_paused(update.effective_chat.id, True)
    await update.message.reply_text("چشم، فعلاً وسط چت نمی‌پرم 🤐")

async def resume_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == ChatType.PRIVATE:
        return
    if not is_admin(update):
        return
    set_paused(update.effective_chat.id, False)
    await update.message.reply_text("برگشتم رفقا 😎")

async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type == ChatType.PRIVATE:
        await update.message.reply_text("من برای فعالیت در گروه طراحی شدم.")
        return
    state = "متوقف" if is_paused(update.effective_chat.id) else "فعال"
    await update.message.reply_text(f"وضعیت روبویار: {state}")

async def group_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not msg.text or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    if is_paused(chat.id):
        return

    me = context.bot_data.get("bot_username", "")
    text = msg.text.strip()
    mentioned = (me and f"@{me.lower()}" in text.lower())
    replied_to_bot = bool(
        msg.reply_to_message and msg.reply_to_message.from_user
        and msg.reply_to_message.from_user.is_bot
        and msg.reply_to_message.from_user.id == context.bot_data.get("bot_id")
    )
    called = any(word in text.lower() for word in ("روبویار", "روبو یار", "ربات"))
    # پاسخ خودجوش با احتمال کم، برای جلوگیری از مزاحمت
    spontaneous = random.random() < 0.015
    if not (mentioned or replied_to_bot or called or spontaneous):
        return

    clean_text = text
    if me:
        clean_text = clean_text.replace(f"@{me}", "").strip()
    if not clean_text:
        clean_text = "سلام رفیق، چه خبر؟"
    try:
        answer = await ask_groq(chat.id, clean_text)
        save_history(chat.id, user.id, "user", clean_text)
        save_history(chat.id, user.id, "assistant", answer)
        await msg.reply_text(answer[:4000])
    except httpx.HTTPStatusError as e:
        log.exception("Groq HTTP error")
        if e.response.status_code == 429:
            await msg.reply_text("یکم درخواست‌ها زیاد شد 😅 چند لحظه دیگه دوباره صدام کن.")
        else:
            await msg.reply_text("الان یه مشکلی تو ارتباطم پیش اومده؛ بعداً دوباره امتحان کن.")
    except Exception:
        log.exception("Message handling failed")
        await msg.reply_text("یه خطای کوچولو پیش اومد، دوباره امتحان کن 😅")

async def post_init(app: Application):
    me = await app.bot.get_me()
    app.bot_data["bot_id"] = me.id
    app.bot_data["bot_username"] = me.username or ""
    log.info("RoboYar started as @%s", me.username)

def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing. Set it in your hosting environment.")
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("pause", pause_cmd))
    app.add_handler(CommandHandler("resume", resume_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, group_message))
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
