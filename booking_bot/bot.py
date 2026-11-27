"""Booking bot demo for a fictional beauty studio.

Clients pick a service, a day and a free time slot, leave their name and phone,
and get a confirmation plus a reminder 2 hours before the visit. The owner gets
a notification for every new booking or cancellation and can list upcoming
bookings with /bookings.
"""
import asyncio
import logging
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton as Btn,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

TOKEN = os.getenv("BOOKING_BOT_TOKEN", "")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID") or 0)
TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Yerevan"))
DB_PATH = Path(__file__).with_name("bookings.db")

BUSINESS = "Glow Beauty Studio"
ADDRESS = "12 Example Street (demo address)"
# key: (name, minutes, price in USD)
SERVICES = {
    "haircut": ("Haircut", 60, 15),
    "color": ("Hair coloring", 120, 45),
    "manicure": ("Manicure", 60, 20),
    "brows": ("Brow shaping", 30, 10),
}
OPEN_HOUR, CLOSE_HOUR = 10, 19
SLOT_STEP_MIN = 30
DAYS_AHEAD = 7
CLOSED_WEEKDAYS = {6}  # Sunday
REMINDER_BEFORE = timedelta(hours=2)

SERVICE, DAY, SLOT, NAME, PHONE, CONFIRM = range(6)

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("booking_bot")


# ---------- storage ----------

@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    """Open a connection, commit on success (rollback on error) and always close it."""
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db() -> None:
    with db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                service TEXT NOT NULL,
                start_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL
            )"""
        )


def active_bookings_on(day: date) -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute(
            "SELECT * FROM bookings WHERE status='active' AND start_at LIKE ?",
            (day.isoformat() + "%",),
        ).fetchall()


def upcoming(chat_id: int | None = None) -> list[sqlite3.Row]:
    now = datetime.now(TZ).isoformat(timespec="minutes")
    sql = "SELECT * FROM bookings WHERE status='active' AND start_at >= ?"
    args: list = [now]
    if chat_id is not None:
        sql += " AND chat_id = ?"
        args.append(chat_id)
    with db() as conn:
        return conn.execute(sql + " ORDER BY start_at", args).fetchall()


# ---------- slot logic ----------

def parse_dt(value: str) -> datetime:
    return datetime.fromisoformat(value).replace(tzinfo=TZ)


def free_slots(day: date, service_key: str, now: datetime | None = None) -> list[datetime]:
    """Start times on `day` where the service fits without overlapping a booking."""
    if day.weekday() in CLOSED_WEEKDAYS:
        return []
    now = now or datetime.now(TZ)
    duration = timedelta(minutes=SERVICES[service_key][1])
    taken = []
    for row in active_bookings_on(day):
        start = parse_dt(row["start_at"])
        taken.append((start, start + timedelta(minutes=SERVICES[row["service"]][1])))

    slots = []
    t = datetime(day.year, day.month, day.day, OPEN_HOUR, tzinfo=TZ)
    close = t.replace(hour=CLOSE_HOUR)
    while t + duration <= close:
        if t > now + timedelta(minutes=30) and all(t + duration <= s or t >= e for s, e in taken):
            slots.append(t)
        t += timedelta(minutes=SLOT_STEP_MIN)
    return slots


def fmt_day(d: date) -> str:
    return d.strftime("%a %d %b")


def fmt_booking(row: sqlite3.Row) -> str:
    start = parse_dt(row["start_at"])
    name, minutes, price = SERVICES[row["service"]]
    return f"{name} - {fmt_day(start.date())}, {start:%H:%M} ({minutes} min, ${price})"


# ---------- keyboards ----------

def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [Btn("📅 Book an appointment", callback_data="book")],
            [Btn("🗂 My bookings", callback_data="mine")],
            [Btn("💅 Services & prices", callback_data="prices")],
        ]
    )


def services_kb() -> InlineKeyboardMarkup:
    rows = [
        [Btn(f"{name} · {minutes} min · ${price}", callback_data=f"svc:{key}")]
        for key, (name, minutes, price) in SERVICES.items()
    ]
    rows.append([Btn("✖ Cancel", callback_data="abort")])
    return InlineKeyboardMarkup(rows)


# ---------- handlers ----------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        f"Hi {update.effective_user.first_name}! 👋\n"
        f"I'm the booking assistant for {BUSINESS}.\n\n"
        "Book a visit in a few taps - I'll send you a reminder before it.",
        reply_markup=main_menu(),
    )


async def prices(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    lines = [f"• {n} - {m} min - ${p}" for n, m, p in SERVICES.values()]
    await q.message.reply_text(
        f"{BUSINESS}\n📍 {ADDRESS}\n🕙 Mon-Sat {OPEN_HOUR}:00-{CLOSE_HOUR}:00\n\n" + "\n".join(lines),
        reply_markup=main_menu(),
    )


async def book(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    context.user_data.clear()
    await q.message.reply_text("Which service would you like?", reply_markup=services_kb())
    return SERVICE


async def pick_service(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    key = q.data.split(":", 1)[1]
    context.user_data["service"] = key
    today = datetime.now(TZ).date()
    days = [today + timedelta(days=i) for i in range(DAYS_AHEAD + 1)]
    days = [d for d in days if free_slots(d, key)]
    if not days:
        await q.edit_message_text("Sorry, no free slots this week. Please try again later.")
        return ConversationHandler.END
    rows = [[Btn(fmt_day(d), callback_data=f"day:{d.isoformat()}")] for d in days]
    rows.append([Btn("⬅ Back", callback_data="back:svc")])
    await q.edit_message_text(
        f"{SERVICES[key][0]} - pick a day:", reply_markup=InlineKeyboardMarkup(rows)
    )
    return DAY


async def pick_day(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    day = date.fromisoformat(q.data.split(":", 1)[1])
    slots = free_slots(day, context.user_data["service"])
    if not slots:
        await q.answer("That day just filled up - pick another one.", show_alert=True)
        return DAY
    await q.answer()
    buttons = [Btn(f"{s:%H:%M}", callback_data=f"slot:{s:%Y-%m-%dT%H:%M}") for s in slots]
    rows = [buttons[i : i + 4] for i in range(0, len(buttons), 4)]
    rows.append([Btn("⬅ Back", callback_data=f"svc:{context.user_data['service']}")])
    await q.edit_message_text(f"{fmt_day(day)} - pick a time:", reply_markup=InlineKeyboardMarkup(rows))
    return SLOT


async def pick_slot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    context.user_data["start_at"] = q.data.split(":", 1)[1]
    await q.edit_message_text("Great! What name should I put the booking under?")
    return NAME


async def got_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data["name"] = update.message.text.strip()[:60]
    kb = ReplyKeyboardMarkup(
        [[KeyboardButton("📱 Share my phone number", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )
    await update.message.reply_text("And your phone number? Tap the button or type it.", reply_markup=kb)
    return PHONE


async def got_phone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    phone = msg.contact.phone_number if msg.contact else msg.text.strip()
    digits = sum(ch.isdigit() for ch in phone)
    if digits < 7:
        await msg.reply_text("That doesn't look like a phone number - please try again.")
        return PHONE
    context.user_data["phone"] = phone[:30]
    ud = context.user_data
    start_at = parse_dt(ud["start_at"])
    name, minutes, price = SERVICES[ud["service"]]
    await msg.reply_text("Thanks!", reply_markup=ReplyKeyboardRemove())
    await msg.reply_text(
        "Please check your booking:\n\n"
        f"💇 {name} ({minutes} min)\n"
        f"📅 {fmt_day(start_at.date())} at {start_at:%H:%M}\n"
        f"💵 ${price}\n"
        f"👤 {ud['name']}, {ud['phone']}",
        reply_markup=InlineKeyboardMarkup(
            [[Btn("✅ Confirm", callback_data="confirm"), Btn("✖ Cancel", callback_data="abort")]]
        ),
    )
    return CONFIRM


async def confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    ud = context.user_data
    start_at = parse_dt(ud["start_at"])
    # Re-check: someone else may have taken the slot while this user was typing.
    if start_at not in free_slots(start_at.date(), ud["service"]):
        await q.edit_message_text("Sorry, that time was just taken. Please pick another one.")
        await q.message.reply_text("Which service would you like?", reply_markup=services_kb())
        return SERVICE

    with db() as conn:
        cur = conn.execute(
            "INSERT INTO bookings (chat_id, name, phone, service, start_at, created_at) VALUES (?,?,?,?,?,?)",
            (q.message.chat_id, ud["name"], ud["phone"], ud["service"], ud["start_at"],
             datetime.now(TZ).isoformat(timespec="seconds")),
        )
        booking_id = cur.lastrowid
        row = conn.execute("SELECT * FROM bookings WHERE id=?", (booking_id,)).fetchone()

    schedule_reminder(context.application, row)
    await q.edit_message_text(
        f"✅ You're booked!\n\n{fmt_booking(row)}\n📍 {ADDRESS}\n\n"
        "I'll remind you 2 hours before. See you soon!"
    )
    await q.message.reply_text("Anything else?", reply_markup=main_menu())
    await notify_admin(context, f"🆕 New booking #{booking_id}\n{fmt_booking(row)}\n👤 {row['name']}, {row['phone']}")
    ud.clear()
    return ConversationHandler.END


async def abort(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    context.user_data.clear()
    await q.edit_message_text("No problem, nothing was booked.")
    await q.message.reply_text("What would you like to do?", reply_markup=main_menu())
    return ConversationHandler.END


async def back_to_services(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer()
    await q.edit_message_text("Which service would you like?", reply_markup=services_kb())
    return SERVICE


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text("Cancelled.", reply_markup=ReplyKeyboardRemove())
    await update.message.reply_text("What would you like to do?", reply_markup=main_menu())
    return ConversationHandler.END


async def my_bookings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    rows = upcoming(q.message.chat_id)
    if not rows:
        await q.message.reply_text("You have no upcoming bookings.", reply_markup=main_menu())
        return
    for row in rows:
        await q.message.reply_text(
            fmt_booking(row),
            reply_markup=InlineKeyboardMarkup([[Btn("Cancel this booking", callback_data=f"cancel:{row['id']}")]]),
        )


async def cancel_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    booking_id = int(q.data.split(":", 1)[1])
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM bookings WHERE id=? AND chat_id=? AND status='active'",
            (booking_id, q.message.chat_id),
        ).fetchone()
        if row:
            conn.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (booking_id,))
    if not row:
        await q.answer("This booking is already cancelled.", show_alert=True)
        return
    await q.answer("Cancelled")
    for job in context.job_queue.get_jobs_by_name(f"remind:{booking_id}"):
        job.schedule_removal()
    await q.edit_message_text(f"❌ Cancelled: {fmt_booking(row)}")
    await notify_admin(context, f"❌ Booking #{booking_id} cancelled\n{fmt_booking(row)}\n👤 {row['name']}, {row['phone']}")


async def admin_bookings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    rows = upcoming()
    if not rows:
        await update.message.reply_text("No upcoming bookings.")
        return
    text = "\n\n".join(f"#{r['id']} {fmt_booking(r)}\n👤 {r['name']}, {r['phone']}" for r in rows)
    await update.message.reply_text("📋 Upcoming bookings\n\n" + text)


async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(f"Your chat ID: {update.effective_chat.id}")


# ---------- notifications ----------

async def notify_admin(context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    if ADMIN_CHAT_ID:
        await context.bot.send_message(ADMIN_CHAT_ID, text)


async def send_reminder(context: ContextTypes.DEFAULT_TYPE) -> None:
    booking_id = context.job.data
    with db() as conn:
        row = conn.execute("SELECT * FROM bookings WHERE id=? AND status='active'", (booking_id,)).fetchone()
    if row:
        await context.bot.send_message(row["chat_id"], f"⏰ Reminder: {fmt_booking(row)}\n📍 {ADDRESS}")


def schedule_reminder(app: Application, row: sqlite3.Row) -> None:
    when = parse_dt(row["start_at"]) - REMINDER_BEFORE
    if when > datetime.now(TZ):
        app.job_queue.run_once(send_reminder, when=when, data=row["id"], name=f"remind:{row['id']}")


async def restore_reminders(app: Application) -> None:
    for row in upcoming():
        schedule_reminder(app, row)


def build_app() -> Application:
    init_db()
    app = Application.builder().token(TOKEN).post_init(restore_reminders).build()
    conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(book, pattern="^book$")],
        states={
            SERVICE: [CallbackQueryHandler(pick_service, pattern="^svc:")],
            DAY: [CallbackQueryHandler(pick_day, pattern="^day:"),
                  CallbackQueryHandler(back_to_services, pattern="^back:svc$")],
            SLOT: [CallbackQueryHandler(pick_slot, pattern="^slot:"),
                   CallbackQueryHandler(pick_service, pattern="^svc:")],
            NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, got_name)],
            PHONE: [MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.CONTACT, got_phone)],
            CONFIRM: [CallbackQueryHandler(confirm, pattern="^confirm$")],
        },
        fallbacks=[CallbackQueryHandler(abort, pattern="^abort$"), CommandHandler("cancel", cancel_cmd)],
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("bookings", admin_bookings))
    app.add_handler(CommandHandler("id", my_id))
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(my_bookings, pattern="^mine$"))
    app.add_handler(CallbackQueryHandler(prices, pattern="^prices$"))
    app.add_handler(CallbackQueryHandler(cancel_booking, pattern="^cancel:"))
    return app


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Set BOOKING_BOT_TOKEN in .env (get it from @BotFather).")
    asyncio.set_event_loop(asyncio.new_event_loop())  # Python 3.14+ no longer creates one implicitly
    build_app().run_polling()
