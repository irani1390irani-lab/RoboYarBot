import os, re, logging, sqlite3, random
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import httpx
from dotenv import load_dotenv
from telegram import Update, ChatPermissions
from telegram.constants import ChatType
from telegram.error import TelegramError, BadRequest, Forbidden
from telegram.ext import Application, CommandHandler, MessageHandler, ContextTypes, filters

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
AI_MODEL = os.getenv("AI_MODEL", "openai/gpt-oss-120b").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0") or 0)
DB_PATH = os.getenv("DB_PATH", "roboyar.db")
TZ = ZoneInfo("Asia/Tehran")

logging.basicConfig(format="%(asctime)s | %(levelname)s | %(name)s | %(message)s", level=logging.INFO)
log = logging.getLogger("RoboYar")
# Prevent httpx INFO logs from exposing Telegram bot tokens embedded in request URLs.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

SYSTEM_PROMPT = (
    "تو روبویار هستی؛ رفیقی فارسی‌زبان، صمیمی، شوخ‌طبع و محترم در گروه تلگرام. "
    "محاوره‌ای و طبیعی جواب بده. درباره انجام عملیات تلگرامی ادعای موفقیت نکن؛ "
    "دستورات مدیریتی فقط توسط منطق برنامه بررسی و اجرا می‌شوند."
)

def db():
    c = sqlite3.connect(DB_PATH)
    c.execute("CREATE TABLE IF NOT EXISTS history(chat_id INTEGER,user_id INTEGER,role TEXT,content TEXT,created_at TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS settings(chat_id INTEGER PRIMARY KEY,paused INTEGER DEFAULT 0)")
    c.commit()
    return c

def norm(s):
    s = (s or "").lower().replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    return re.sub(r"\\s+", " ", s).strip()

async def check_admin(update, context):
    user, chat = update.effective_user, update.effective_chat
    if not user or not chat:
        return False, False
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        return member.status in ("administrator", "creator"), True
    except TelegramError:
        log.exception("Admin verification failed")
        return False, False

async def bot_is_admin(chat_id, context):
    try:
        me = await context.bot.get_me()
        member = await context.bot.get_chat_member(chat_id, me.id)
        return member.status in ("administrator", "creator")
    except TelegramError:
        log.exception("Bot admin verification failed")
        return False

def paused(chat_id):
    with db() as c:
        row = c.execute("SELECT paused FROM settings WHERE chat_id=?", (chat_id,)).fetchone()
        return bool(row and row[0])

def set_paused(chat_id, value):
    with db() as c:
        c.execute("INSERT INTO settings(chat_id,paused) VALUES(?,?) ON CONFLICT(chat_id) DO UPDATE SET paused=excluded.paused",
                  (chat_id, int(value)))

def history(chat_id):
    with db() as c:
        rows = c.execute("SELECT role,content FROM history WHERE chat_id=? ORDER BY rowid DESC LIMIT 14", (chat_id,)).fetchall()
    return [{"role": r, "content": t} for r, t in reversed(rows)]

def save(chat_id, user_id, role, content):
    with db() as c:
        c.execute("INSERT INTO history VALUES(?,?,?,?,?)", (chat_id, user_id, role, content[:4000], datetime.now(TZ).isoformat()))
        c.execute("DELETE FROM history WHERE chat_id=? AND rowid NOT IN (SELECT rowid FROM history WHERE chat_id=? ORDER BY rowid DESC LIMIT 80)", (chat_id, chat_id))

async def ask_groq(chat_id, text):
    if not GROQ_API_KEY:
        return "هنوز کلید هوش مصنوعی روی سرور تنظیم نشده 😅"
    messages = [{"role":"system","content":SYSTEM_PROMPT}] + history(chat_id) + [{"role":"user","content":text}]
    async with httpx.AsyncClient(timeout=45) as client:
        r = await client.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            json={"model":AI_MODEL,"messages":messages,"temperature":0.8,"max_tokens":500}
        )
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"].strip()

def detect_action(text):
    t = norm(text)
    if any(x in t for x in ("فعلا وسط چت نپر","فعلاً وسط چت نپر","ساکت باش روبویار","ربات سکوت کن")): return "pause"
    if any(x in t for x in ("دوباره فعال شو","روبویار فعال شو","ربات برگرد")): return "resume"
    if any(x in t for x in ("آن پین","ان پین","از پین دربیار","پین رو بردار","پین را بردار","unpin")): return "unpin"
    if "پین" in t and any(x in t for x in ("کن","بزن","بشه","بذار")): return "pin"
    if any(x in t for x in ("رفع سکوت","از سکوت دربیار","آزادش کن","آن میوت","ان میوت","unmute")): return "unmute"
    if any(x in t for x in ("ساکت کن","میوت کن","mute کن","محدودش کن","محدود کن")): return "mute"
    if any(x in t for x in ("حذف کن","پاک کن","این پیام رو بردار","این پیام را بردار","delete")): return "delete"
    if any(x in t for x in ("قفل رو باز کن","قفل را باز کن","گروه رو باز کن","گروه را باز کن","بازگشایی گروه","unlock")): return "unlock"
    if any(x in t for x in ("گروه رو قفل کن","گروه را قفل کن","گروه رو ببند","گروه را ببند","قفل کن","lock")): return "lock"
    return None

def chat_permissions(allow):
    return ChatPermissions(
        can_send_messages=allow, can_send_audios=allow, can_send_documents=allow,
        can_send_photos=allow, can_send_videos=allow, can_send_video_notes=allow,
        can_send_voice_notes=allow, can_send_polls=allow,
        can_send_other_messages=allow, can_add_web_page_previews=allow
    )

async def run_admin_action(update, context, action):
    msg, chat = update.effective_message, update.effective_chat
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        await msg.reply_text("این دستور فقط داخل گروه قابل اجراست."); return
    allowed, verified = await check_admin(update, context)
    if not verified:
        await msg.reply_text("الان نتونستم مدیر بودن شما رو از تلگرام بررسی کنم. دوباره امتحان کن."); return
    if not allowed:
        await msg.reply_text("⛔ شما مدیر گروه نیستید و اجازه انجام این کار رو ندارید."); return
    if action == "pause":
        set_paused(chat.id, True); await msg.reply_text("چشم، فعلاً وسط چت نمی‌پرم 🤐"); return
    if action == "resume":
        set_paused(chat.id, False); await msg.reply_text("برگشتم رفقا 😎"); return

    target = msg.reply_to_message
    if action in ("pin","unpin","delete","mute","unmute") and not target:
        await msg.reply_text("برای این دستور روی پیام موردنظر ریپلای کن و دوباره دستور بده."); return
    if not await bot_is_admin(chat.id, context):
        await msg.reply_text("⛔ ربات باید مدیر گروه باشد و مجوز مدیریتی لازم را داشته باشد."); return

    try:
        if action == "pin":
            await context.bot.pin_chat_message(chat.id, target.message_id, disable_notification=True)
            await msg.reply_text("📌 پیام با موفقیت پین شد.")
        elif action == "unpin":
            await context.bot.unpin_chat_message(chat.id, target.message_id)
            await msg.reply_text("پیام از حالت پین خارج شد.")
        elif action == "delete":
            await context.bot.delete_message(chat.id, target.message_id)
            await msg.reply_text("پیام حذف شد.")
        elif action in ("mute","unmute"):
            if not target.from_user or target.from_user.is_bot:
                await msg.reply_text("برای این دستور روی پیام یک کاربر عادی ریپلای کن."); return
            if action == "mute":
                await context.bot.restrict_chat_member(chat.id, target.from_user.id,
                    permissions=chat_permissions(False),
                    until_date=datetime.now(TZ) + timedelta(hours=1))
                await msg.reply_text("🔇 کاربر به مدت یک ساعت محدود شد.")
            else:
                await context.bot.restrict_chat_member(chat.id, target.from_user.id,
                    permissions=chat_permissions(True))
                await msg.reply_text("🔊 محدودیت کاربر برداشته شد.")
        elif action in ("lock","unlock"):
            await context.bot.set_chat_permissions(chat.id, permissions=chat_permissions(action == "unlock"))
            await msg.reply_text("🔓 گروه باز شد." if action == "unlock" else "🔒 ارسال پیام در گروه قفل شد.")
    except Forbidden:
        await msg.reply_text("⛔ دسترسی کافی ندارم. مجوزهای مدیریتی ربات رو بررسی کن.")
    except BadRequest as e:
        log.warning("Admin action rejected: %s", e)
        await msg.reply_text("تلگرام این عملیات رو نپذیرفت؛ شاید پیام یا کاربر قابل مدیریت نباشه یا مجوز کافی وجود نداره.")
    except TelegramError:
        log.exception("Admin action failed")
        await msg.reply_text("در اجرای دستور مشکلی پیش اومد. لاگ سرور رو بررسی کن.")

async def start(update, context):
    await update.message.reply_text("سلام رفیق! من روبویارم 🤖\nبرای صحبت توی گروه منو منشن کن یا به پیامم ریپلای بزن.")

async def help_cmd(update, context):
    await update.message.reply_text(
        "راهنما:\n• برای چت منشنم کن یا بنویس روبویار.\n"
        "• برای پین، حذف یا سکوت، روی پیام هدف ریپلای کن و دستور بده.\n"
        "• قفل/بازکردن گروه و توقف/فعال‌سازی هم پشتیبانی می‌شه."
    )

async def pause_cmd(update, context): await run_admin_action(update, context, "pause")
async def resume_cmd(update, context): await run_admin_action(update, context, "resume")

async def status_cmd(update, context):
    if update.effective_chat.type == ChatType.PRIVATE:
        await update.message.reply_text("من برای فعالیت در گروه طراحی شدم."); return
    await update.message.reply_text("وضعیت روبویار: " + ("متوقف" if paused(update.effective_chat.id) else "فعال"))

async def group_message(update, context):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not msg.text or not user or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP): return

    action = detect_action(msg.text)
    botname_for_command = context.bot_data.get("bot_username", "")
    addressed_to_bot = bool(
        (botname_for_command and f"@{botname_for_command.lower()}" in msg.text.lower())
        or norm(msg.text).startswith("روبویار")
        or msg.reply_to_message is not None
    )
    if action and addressed_to_bot:
        await run_admin_action(update, context, action)
        return
    if paused(chat.id): return

    botname = context.bot_data.get("bot_username", "")
    text = msg.text.strip()
    mentioned = bool(botname and f"@{botname.lower()}" in text.lower())
    replied = bool(msg.reply_to_message and msg.reply_to_message.from_user
                   and msg.reply_to_message.from_user.id == context.bot_data.get("bot_id"))
    called = any(x in norm(text) for x in ("روبویار","روبو یار"))
    if not (mentioned or replied or called or random.random() < 0.015): return
    if botname:
        text = re.sub(rf"@{re.escape(botname)}", "", text, flags=re.I).strip()
    text = text or "سلام رفیق، چه خبر؟"
    try:
        answer = await ask_groq(chat.id, text)
        save(chat.id, user.id, "user", text); save(chat.id, user.id, "assistant", answer)
        await msg.reply_text(answer[:4000])
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        log.exception("Groq HTTP error: %s", status)
        if status == 401: reply = "کلید اتصال هوش مصنوعی معتبر نیست؛ مدیر ربات باید GROQ_API_KEY رو بررسی کنه."
        elif status == 429: reply = "درخواست‌ها زیاد شده 😅 چند لحظه دیگه دوباره صدام کن."
        else: reply = "الان یه مشکلی تو ارتباطم پیش اومده؛ بعداً دوباره امتحان کن."
        await msg.reply_text(reply)
    except Exception:
        log.exception("Message handling failed")
        await msg.reply_text("یه خطای کوچولو پیش اومد، دوباره امتحان کن 😅")

async def post_init(app):
    me = await app.bot.get_me()
    app.bot_data["bot_id"] = me.id
    app.bot_data["bot_username"] = me.username or ""
    log.info("RoboYar started as @%s", me.username)

def main():
    if not BOT_TOKEN: raise RuntimeError("BOT_TOKEN is missing. Set it in hosting environment.")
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
