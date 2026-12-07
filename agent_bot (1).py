import os
import sqlite3
import logging
import threading
import smtplib
import imaplib
import email
from email.header import decode_header
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime
from dotenv import load_dotenv
from google import genai
from google.genai import types
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import pytz

load_dotenv()


def _clean_env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip().strip('"').strip("'")


GEMINI_API_KEY = _clean_env("GEMINI_API_KEY")
TELEGRAM_BOT_TOKEN = _clean_env("TELEGRAM_BOT_TOKEN")
ALLOWED_USER_ID = _clean_env("ALLOWED_TELEGRAM_USER_ID")
AGENT_NAME = _clean_env("AGENT_NAME", "Kirthik Personal AI")
TIMEZONE = _clean_env("TIMEZONE", "Asia/Kolkata")
MORNING_BRIEFING_TIME = _clean_env("MORNING_BRIEFING_TIME", "08:30")
PORT = int(_clean_env("PORT", "10000") or "10000")

# Optional Gmail credentials (use a 16-character Google App Password)
GMAIL_ADDRESS = _clean_env("GMAIL_ADDRESS")
GMAIL_APP_PASSWORD = _clean_env("GMAIL_APP_PASSWORD")

DB_PATH = "agent_memory.db"

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

SYSTEM_PROMPT = f"""You are {AGENT_NAME}, a 24/7 Personal AI Agent for a founder in Salem, Tamil Nadu, India.
Primary language: Tamil (and Tanglish/English when requested).
You handle ALL tasks proactively:
1. Kirthik Manpower Agency: Staffing quotations, government tender letters, client emails, workforce planning.
2. YouTube & AI Video Studio: High-CTR Shorts SEO packages (Global English & Tamil Mass formats), ElevenLabs phonetic voiceover scripts, thumbnail concepts.
3. Daily Productivity: Task tracking, reminders, research, email summaries, and structured document drafts.
Keep answers clear, structured, and immediately actionable for mobile reading."""


class HealthCheckHandler(BaseHTTPRequestHandler):
    """Lightweight HTTP endpoint so Render Web Service & UptimeRobot keep the bot awake 24/7."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(f"{AGENT_NAME} is running 24/7!".encode("utf-8"))

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()

    def log_message(self, format, *args):
        return


def start_health_server():
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthCheckHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Health-check server listening on 0.0.0.0:%s", PORT)


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            category TEXT DEFAULT 'General',
            status TEXT DEFAULT 'pending',
            created_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()


def is_authorized(update: Update) -> bool:
    if not ALLOWED_USER_ID:
        return True
    return str(update.effective_user.id) == ALLOWED_USER_ID


def ask_gemini(prompt: str) -> str:
    if not GEMINI_API_KEY:
        return (
            "GEMINI_API_KEY அமைக்கப்படவில்லை.\n"
            "Render -> Environment -> GEMINI_API_KEY என்பதைச் சேர்த்து Save செய்யவும்."
        )
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.6,
            ),
        )
        return response.text or "பதில் உருவாக்க முடியவில்லை."
    except Exception as exc:
        logger.error("Gemini API error: %s", exc)
        return f"Gemini AI பிழை: {exc}\n\n(Render Environment-இல் GEMINI_API_KEY சரியாக உள்ளதா எனச் சரிபார்க்கவும்.)"


def ask_gemini_voice(audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
    if not GEMINI_API_KEY:
        return "GEMINI_API_KEY அமைக்கப்படவில்லை."
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        audio_part = types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)
        instruction = (
            "Listen carefully to this voice message (it may be in Tamil, Tanglish, or English). "
            "First briefly show what you understood in 1 line, then directly fulfill the user's request clearly in Tamil."
        )
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[instruction, audio_part],
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.5,
            ),
        )
        return response.text or "குரல் மெசேஜை புரிந்துகொள்ள முடியவில்லை."
    except Exception as exc:
        logger.error("Gemini Voice API error: %s", exc)
        return f"குரல் AI பிழை: {exc}"


def _decode_mime_header(value: str) -> str:
    if not value:
        return ""
    parts = decode_header(value)
    decoded = []
    for text, enc in parts:
        if isinstance(text, bytes):
            decoded.append(text.decode(enc or "utf-8", errors="replace"))
        else:
            decoded.append(text)
    return "".join(decoded)


def fetch_recent_emails(limit: int = 5) -> str:
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        return (
            "Gmail இன்னும் இணைக்கப்படவில்லை.\n"
            "Render Environment-இல் GMAIL_ADDRESS மற்றும் GMAIL_APP_PASSWORD (16-எழுத்து Google App Password) சேர்க்கவும்."
        )
    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com")
        mail.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        mail.select("INBOX")
        _, data = mail.search(None, "ALL")
        ids = data[0].split()
        latest_ids = ids[-limit:][::-1]
        if not latest_ids:
            mail.logout()
            return "உங்கள் Gmail Inbox-இல் புதிய மின்னஞ்சல்கள் இல்லை."

        raw_summaries = []
        for msg_id in latest_ids:
            _, msg_data = mail.fetch(msg_id, "(RFC822.HEADER)")
            msg = email.message_from_bytes(msg_data[0][1])
            sender = _decode_mime_header(msg.get("From", "Unknown"))
            subject = _decode_mime_header(msg.get("Subject", "(No Subject)"))
            date_str = msg.get("Date", "")
            raw_summaries.append(f"- From: {sender} | Subject: {subject} | Date: {date_str}")
        mail.logout()

        prompt = (
            "கீழே உள்ள சமீபத்திய 5 Gmail மின்னஞ்சல்களைத் தமிழில் சுருக்கமாகப் பட்டியலிட்டு, "
            "எது முக்கியமானது எனக் குறிப்பிடு:\n\n" + "\n".join(raw_summaries)
        )
        return ask_gemini(prompt)
    except Exception as exc:
        logger.error("Gmail inbox fetch failed: %s", exc)
        return f"Gmail படிப்பதில் பிழை: {exc}"


def send_gmail(to_email: str, subject: str, body: str) -> str:
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        return "Gmail இணைக்கப்படவில்லை. Render-இல் GMAIL_ADDRESS மற்றும் GMAIL_APP_PASSWORD சேர்க்கவும்."
    try:
        msg = EmailMessage()
        msg["From"] = GMAIL_ADDRESS
        msg["To"] = to_email
        msg["Subject"] = subject
        msg.set_content(body)
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
            smtp.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
            smtp.send_message(msg)
        return f"மின்னஞ்சல் வெற்றிகரமாக அனுப்பப்பட்டது!\n• பெறுநர்: {to_email}\n• பொருள்: {subject}"
    except Exception as exc:
        logger.error("Gmail send failed: %s", exc)
        return f"மின்னஞ்சல் அனுப்புவதில் பிழை: {exc}"


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    context.user_data.pop("pending_mode", None)
    msg = (
        f"வணக்கம்! நான் {AGENT_NAME} (24/7 Cloud Active).\n\n"
        "பயன்படுத்தக்கூடிய கட்டளைகள்:\n"
        "🎤 குரல் மெசேஜ் (Voice Note) — தமிழில் பேசி அனுப்பினால் உடனே பதில்!\n"
        "/agency — Kirthik Manpower Agency கோட் / மின்னஞ்சல்\n"
        "/youtube — YouTube Shorts SEO & Phonetic ஸ்கிரிப்ட்\n"
        "/inbox — சமீபத்திய 5 Gmail சுருக்கம்\n"
        "/sendemail to@mail.com | Subject | விவரம் — AI மின்னஞ்சல் அனுப்பு\n"
        "/addtask — புதிய பணி சேர்\n"
        "/tasks — நிலுவைப் பணிகளைப் பார்\n"
        "/done <ID> — பணியை முடித்ததாகக் குறி\n\n"
        "அல்லது எந்தக் கேள்வியையும் நேரடியாகத் தமிழ்/ஆங்கிலத்தில் எழுதி அனுப்புங்கள்!"
    )
    await update.message.reply_text(msg)


async def agency_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    query = " ".join(context.args).strip()
    if not query:
        context.user_data["pending_mode"] = "agency"
        await update.message.reply_text(
            "Kirthik Manpower Agency-க்கு என்ன தயார் செய்ய வேண்டும்?\n"
            "(உதாரணம்: 10 security guards quotation for Salem office) — அடுத்த மெசேஜில் எழுதுங்கள்!"
        )
        return
    context.user_data.pop("pending_mode", None)
    await update.message.reply_text("Kirthik Manpower Agency வரைவு தயாராகிறது...")
    reply = ask_gemini(f"Kirthik Manpower Agency task: {query}")
    await update.message.reply_text(reply[:4000])


async def youtube_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    topic = " ".join(context.args).strip()
    if not topic:
        context.user_data["pending_mode"] = "youtube"
        await update.message.reply_text(
            "எந்த YouTube வீடியோவுக்கு SEO & ஸ்கிரிப்ட் வேண்டும்?\n"
            "(உதாரணம்: Itachi Uchiha Tragic Timeline Global Shorts) — அடுத்த மெசேஜில் எழுதுங்கள்!"
        )
        return
    context.user_data.pop("pending_mode", None)
    await update.message.reply_text("YouTube SEO & ஸ்கிரிப்ட் தயாராகிறது...")
    prompt = (
        f"Create a full YouTube Shorts SEO package (3 High-CTR titles, description, hashtags, "
        f"backend tags, pinned comment, and studio settings) for: {topic}"
    )
    reply = ask_gemini(prompt)
    await update.message.reply_text(reply[:4000])


async def inbox_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    await update.message.reply_text("Gmail Inbox சரிபார்க்கப்படுகிறது...")
    reply = fetch_recent_emails(limit=5)
    await update.message.reply_text(reply[:4000])


async def sendemail_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    raw = " ".join(context.args).strip()
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 3:
        await update.message.reply_text(
            "உதாரணம்:\n/sendemail client@example.com | Manpower Quotation | 10 security guards quotation follow-up"
        )
        return
    to_email, subject, details = parts[0], parts[1], parts[2]
    await update.message.reply_text("மின்னஞ்சல் தயாராகி அனுப்பப்படுகிறது...")
    body = ask_gemini(
        f"Write a clean, professional email body only (no Subject line) from Kirthik Manpower Agency, Salem about: {details}"
    )
    status = send_gmail(to_email, subject, body)
    await update.message.reply_text(status[:4000])


def _save_task(title: str) -> int:
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO tasks (title, category, status, created_at) VALUES (?, ?, 'pending', ?)",
        (title, "General", datetime.now().isoformat()),
    )
    task_id = cur.lastrowid
    conn.commit()
    conn.close()
    return task_id


async def addtask_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    title = " ".join(context.args).strip()
    if not title:
        context.user_data["pending_mode"] = "addtask"
        await update.message.reply_text("சேர்க்க வேண்டிய பணியை அடுத்த மெசேஜில் எழுதுங்கள்:")
        return
    context.user_data.pop("pending_mode", None)
    task_id = _save_task(title)
    await update.message.reply_text(f"பணி சேர்க்கப்பட்டது! (ID: #{task_id})\n• {title}")


async def tasks_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, title FROM tasks WHERE status='pending' ORDER BY id DESC LIMIT 20")
    rows = cur.fetchall()
    conn.close()
    if not rows:
        await update.message.reply_text("நிலுவையில் பணிகள் எதுவும் இல்லை!")
        return
    lines = ["உங்கள் நிலுவைப் பணிகள்:"] + [f"#{r[0]} — {r[1]}" for r in rows]
    lines.append("\nமுடிக்க: /done <ID>")
    await update.message.reply_text("\n".join(lines))


async def done_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("உதாரணம்: /done 1")
        return
    task_id = int(context.args[0])
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("UPDATE tasks SET status='done' WHERE id=?", (task_id,))
    updated = cur.rowcount
    conn.commit()
    conn.close()
    if updated:
        await update.message.reply_text(f"பணி #{task_id} முடிந்ததாகக் குறிக்கப்பட்டது!")
    else:
        await update.message.reply_text(f"பணி #{task_id} கிடைக்கவில்லை.")


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    await update.message.reply_text("🎤 உங்கள் குரல் மெசேஜைக் கேட்கிறேன்...")
    try:
        voice_file = await update.message.voice.get_file()
        audio_bytes = bytes(await voice_file.download_as_bytearray())
        reply = ask_gemini_voice(audio_bytes, mime_type="audio/ogg")
        await update.message.reply_text(reply[:4000])
    except Exception as exc:
        logger.error("Voice handling failed: %s", exc)
        await update.message.reply_text(f"குரல் மெசேஜ் செயலாக்கத்தில் பிழை: {exc}")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    text = (update.message.text or "").strip()
    if not text:
        return

    mode = context.user_data.pop("pending_mode", None)
    if mode == "addtask":
        task_id = _save_task(text)
        await update.message.reply_text(f"பணி சேர்க்கப்பட்டது! (ID: #{task_id})\n• {text}")
        return
    if mode == "agency":
        await update.message.reply_text("Kirthik Manpower Agency வரைவு தயாராகிறது...")
        reply = ask_gemini(f"Kirthik Manpower Agency task: {text}")
        await update.message.reply_text(reply[:4000])
        return
    if mode == "youtube":
        await update.message.reply_text("YouTube SEO & ஸ்கிரிப்ட் தயாராகிறது...")
        prompt = (
            f"Create a full YouTube Shorts SEO package (3 High-CTR titles, description, hashtags, "
            f"backend tags, pinned comment, and studio settings) for: {text}"
        )
        reply = ask_gemini(prompt)
        await update.message.reply_text(reply[:4000])
        return

    await update.message.reply_text("சிந்திக்கிறேன்...")
    reply = ask_gemini(text)
    await update.message.reply_text(reply[:4000])


async def send_morning_briefing(app):
    if not ALLOWED_USER_ID:
        return
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT id, title FROM tasks WHERE status='pending' ORDER BY id DESC LIMIT 10")
    rows = cur.fetchall()
    conn.close()
    task_list = "\n".join([f"• #{r[0]} {r[1]}" for r in rows]) if rows else "• நிலுவைப் பணிகள் இல்லை."
    msg = f"காலை வணக்கம்! ({AGENT_NAME} தினசரி சுருக்கம்)\n\nஇன்றைய பணிகள்:\n{task_list}"
    try:
        await app.bot.send_message(chat_id=int(ALLOWED_USER_ID), text=msg)
    except Exception as exc:
        logger.error("Morning briefing failed: %s", exc)


async def post_init(app):
    tz = pytz.timezone(TIMEZONE)
    hour, minute = (int(x) for x in MORNING_BRIEFING_TIME.split(":"))
    scheduler = AsyncIOScheduler(timezone=tz)
    scheduler.add_job(send_morning_briefing, "cron", hour=hour, minute=minute, args=[app])
    scheduler.start()
    logger.info("Scheduled daily briefing at %s %s", MORNING_BRIEFING_TIME, TIMEZONE)


def main():
    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing in environment variables / .env")
    init_db()
    start_health_server()
    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("agency", agency_cmd))
    app.add_handler(CommandHandler("youtube", youtube_cmd))
    app.add_handler(CommandHandler("inbox", inbox_cmd))
    app.add_handler(CommandHandler("sendemail", sendemail_cmd))
    app.add_handler(CommandHandler("addtask", addtask_cmd))
    app.add_handler(CommandHandler("tasks", tasks_cmd))
    app.add_handler(CommandHandler("done", done_cmd))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    logger.info("%s is running 24/7...", AGENT_NAME)
    app.run_polling()


if __name__ == "__main__":
    main()