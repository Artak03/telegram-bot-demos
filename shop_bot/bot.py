"""Shop bot demo for a fictional coffee roastery, with a Telegram Mini App catalog.

The customer opens the shop (a Mini App) from the keyboard, fills a cart and
places the order. The bot re-prices the order from its own catalog (never
trusting prices sent by the client), saves it, and asks for payment:
a real Telegram invoice when PAYMENT_PROVIDER_TOKEN is set (use a test token
from @BotFather), or a "demo payment" button otherwise. The owner is notified
about every new and paid order.
"""
import asyncio
import json
import logging
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    ReplyKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PreCheckoutQueryHandler,
    filters,
)

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

TOKEN = os.getenv("SHOP_BOT_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "")
PAYMENT_PROVIDER_TOKEN = os.getenv("PAYMENT_PROVIDER_TOKEN", "")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID") or 0)
DB_PATH = Path(__file__).with_name("orders.db")
CATALOG = {p["id"]: p for p in json.loads(Path(__file__).with_name("webapp").joinpath("products.json").read_text("utf-8"))}

SHOP_NAME = "Northwind Coffee"
FREE_SHIPPING_FROM = 40.0
SHIPPING = 5.0
MAX_QTY = 20

OPEN_SHOP = "🛍 Open shop"
MY_ORDERS = "📦 My orders"

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("shop_bot")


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
            """CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                customer TEXT NOT NULL,
                items TEXT NOT NULL,
                comment TEXT NOT NULL,
                subtotal REAL NOT NULL,
                shipping REAL NOT NULL,
                total REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'awaiting_payment',
                created_at TEXT NOT NULL
            )"""
        )


# ---------- order logic ----------

class BadOrder(ValueError):
    pass


def build_order(raw: str) -> dict:
    """Validate the Mini App payload and price it from the server-side catalog."""
    try:
        data = json.loads(raw)
        items_in = data["items"]
        comment = str(data.get("comment", ""))[:300]
    except (ValueError, KeyError, TypeError) as exc:
        raise BadOrder("Malformed order") from exc
    if not isinstance(items_in, list) or not items_in or len(items_in) > len(CATALOG):
        raise BadOrder("Empty or oversized cart")

    lines, seen = [], set()
    for item in items_in:
        pid, qty = item.get("id"), item.get("qty")
        if pid not in CATALOG or pid in seen or not isinstance(qty, int) or not 1 <= qty <= MAX_QTY:
            raise BadOrder(f"Bad item: {item!r}")
        seen.add(pid)
        p = CATALOG[pid]
        lines.append({"id": pid, "name": p["name"], "qty": qty, "price": p["price"], "sum": round(p["price"] * qty, 2)})

    subtotal = round(sum(line["sum"] for line in lines), 2)
    shipping = 0.0 if subtotal >= FREE_SHIPPING_FROM else SHIPPING
    return {"lines": lines, "comment": comment, "subtotal": subtotal, "shipping": shipping,
            "total": round(subtotal + shipping, 2)}


def money(n: float) -> str:
    return f"${n:,.2f}".replace(".00", "")


def order_text(order_id: int, order: dict) -> str:
    rows = [f"• {l['name']} × {l['qty']} - {money(l['sum'])}" for l in order["lines"]]
    rows.append(f"Shipping: {'free' if not order['shipping'] else money(order['shipping'])}")
    text = f"🧾 Order #{order_id}\n\n" + "\n".join(rows) + f"\n\nTotal: {money(order['total'])}"
    if order["comment"]:
        text += f"\n📝 {order['comment']}"
    return text


def load_order(order_id: int) -> tuple[sqlite3.Row | None, dict | None]:
    with db() as conn:
        row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not row:
        return None, None
    return row, {"lines": json.loads(row["items"]), "comment": row["comment"], "subtotal": row["subtotal"],
                 "shipping": row["shipping"], "total": row["total"]}


# ---------- handlers ----------

def main_keyboard() -> ReplyKeyboardMarkup:
    # Mini Apps can only send data back (sendData) when opened from a keyboard button.
    shop_btn = KeyboardButton(OPEN_SHOP, web_app=WebAppInfo(WEBAPP_URL)) if WEBAPP_URL else KeyboardButton(OPEN_SHOP)
    return ReplyKeyboardMarkup([[shop_btn], [KeyboardButton(MY_ORDERS)]], resize_keyboard=True)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        f"Welcome to {SHOP_NAME}, {update.effective_user.first_name}! ☕\n\n"
        f"Tap “{OPEN_SHOP}” to browse our coffee, add to cart and order in seconds.\n"
        f"Free shipping on orders from {money(FREE_SHIPPING_FROM)}.",
        reply_markup=main_keyboard(),
    )


async def shop_without_webapp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Only reached when WEBAPP_URL is not configured.
    menu = "\n".join(f"{p['emoji']} {p['name']} - {money(p['price'])}" for p in CATALOG.values())
    await update.message.reply_text(
        "The shop Mini App isn't configured yet (set WEBAPP_URL in .env).\nToday's menu:\n\n" + menu
    )


async def web_app_order(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    try:
        order = build_order(msg.web_app_data.data)
    except BadOrder as exc:
        log.warning("Rejected order from %s: %s", msg.chat_id, exc)
        await msg.reply_text("Sorry, something was wrong with that order. Please try again from the shop.")
        return

    user = update.effective_user
    customer = f"{user.full_name} (@{user.username})" if user.username else user.full_name
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO orders (chat_id, customer, items, comment, subtotal, shipping, total, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (msg.chat_id, customer, json.dumps(order["lines"]), order["comment"], order["subtotal"],
             order["shipping"], order["total"], datetime.now().isoformat(timespec="seconds")),
        )
        order_id = cur.lastrowid

    await msg.reply_text(order_text(order_id, order))
    await notify_admin(context, f"🆕 New order from {customer}\n\n{order_text(order_id, order)}")
    await request_payment(context, msg.chat_id, order_id, order)


async def request_payment(context: ContextTypes.DEFAULT_TYPE, chat_id: int, order_id: int, order: dict) -> None:
    if PAYMENT_PROVIDER_TOKEN:
        prices = [LabeledPrice(f"{l['name']} × {l['qty']}", round(l["sum"] * 100)) for l in order["lines"]]
        if order["shipping"]:
            prices.append(LabeledPrice("Shipping", round(order["shipping"] * 100)))
        await context.bot.send_invoice(
            chat_id=chat_id,
            title=f"{SHOP_NAME} - order #{order_id}",
            description=f"{sum(l['qty'] for l in order['lines'])} item(s)",
            payload=f"order:{order_id}",
            provider_token=PAYMENT_PROVIDER_TOKEN,
            currency="USD",
            prices=prices,
        )
    else:
        await context.bot.send_message(
            chat_id,
            "💳 Payment (demo mode - no real money is charged):",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                f"Pay {money(order['total'])}", callback_data=f"demopay:{order_id}")]]),
        )


async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.pre_checkout_query
    order_id = int(query.invoice_payload.split(":", 1)[1])
    row, _ = load_order(order_id)
    if not row or row["status"] != "awaiting_payment":
        await query.answer(ok=False, error_message="This order is no longer available.")
    elif round(row["total"] * 100) != query.total_amount:
        await query.answer(ok=False, error_message="The order total changed. Please order again.")
    else:
        await query.answer(ok=True)


async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    order_id = int(update.message.successful_payment.invoice_payload.split(":", 1)[1])
    await mark_paid(context, update.message.chat_id, order_id)


async def demo_pay(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    order_id = int(q.data.split(":", 1)[1])
    row, _ = load_order(order_id)
    if not row or row["chat_id"] != q.message.chat_id or row["status"] != "awaiting_payment":
        await q.answer("Already paid or not found.", show_alert=True)
        return
    await q.answer("Payment received (demo)")
    await q.edit_message_reply_markup(None)
    await mark_paid(context, q.message.chat_id, order_id)


async def mark_paid(context: ContextTypes.DEFAULT_TYPE, chat_id: int, order_id: int) -> None:
    with db() as conn:
        conn.execute("UPDATE orders SET status='paid' WHERE id=?", (order_id,))
    row, order = load_order(order_id)
    await context.bot.send_message(
        chat_id, f"✅ Thank you! Order #{order_id} is paid. We'll roast and ship it within 2 business days."
    )
    await notify_admin(context, f"💰 Order #{order_id} paid - {money(order['total'])}\nCustomer: {row['customer']}")


async def my_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM orders WHERE chat_id=? ORDER BY id DESC LIMIT 5", (update.message.chat_id,)
        ).fetchall()
    if not rows:
        await update.message.reply_text("You haven't ordered anything yet.", reply_markup=main_keyboard())
        return
    status = {"awaiting_payment": "⏳ awaiting payment", "paid": "✅ paid"}
    text = "\n".join(f"#{r['id']} · {r['created_at'][:10]} · {money(r['total'])} · {status.get(r['status'], r['status'])}"
                     for r in rows)
    await update.message.reply_text("Your recent orders:\n\n" + text, reply_markup=main_keyboard())


async def admin_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_chat.id != ADMIN_CHAT_ID:
        return
    with db() as conn:
        rows = conn.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 10").fetchall()
    if not rows:
        await update.message.reply_text("No orders yet.")
        return
    text = "\n".join(f"#{r['id']} {r['customer']} · {money(r['total'])} · {r['status']}" for r in rows)
    await update.message.reply_text("📋 Last 10 orders\n\n" + text)


async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(f"Your chat ID: {update.effective_chat.id}")


async def notify_admin(context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    if ADMIN_CHAT_ID:
        await context.bot.send_message(ADMIN_CHAT_ID, text)


def build_app() -> Application:
    init_db()
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("orders", admin_orders))
    app.add_handler(CommandHandler("id", my_id))
    app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, web_app_order))
    app.add_handler(MessageHandler(filters.Text([MY_ORDERS]), my_orders))
    app.add_handler(MessageHandler(filters.Text([OPEN_SHOP]), shop_without_webapp))
    app.add_handler(CallbackQueryHandler(demo_pay, pattern="^demopay:"))
    app.add_handler(PreCheckoutQueryHandler(precheckout))
    app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
    return app


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Set SHOP_BOT_TOKEN in .env (get it from @BotFather).")
    asyncio.set_event_loop(asyncio.new_event_loop())  # Python 3.14+ no longer creates one implicitly
    build_app().run_polling()
