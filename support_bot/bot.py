"""AI customer-support bot demo for a fictional coffee roastery.

Answers customer questions with Claude, using only the business's own knowledge
base (knowledge.md). Remembers the last few messages of each chat, and hands the
conversation to a human on request: customer messages are forwarded to the
owner's chat, and the owner answers by replying to the forwarded message.
"""
import asyncio
import logging
import os
import re
import time
from collections import deque
from pathlib import Path

import anthropic
from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

TOKEN = os.getenv("SUPPORT_BOT_TOKEN", "")
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID") or 0)
MODEL = os.getenv("CLAUDE_MODEL", "claude-opus-5-5")
KNOWLEDGE = Path(__file__).with_name("knowledge.md").read_text("utf-8")

BUSINESS = "Northwind Coffee"
HISTORY_MESSAGES = 12          # last 6 exchanges are sent as context
RATE_LIMIT = (20, 600)         # max 20 questions per 10 minutes per chat
MAX_QUESTION_CHARS = 1000

SYSTEM_PROMPT = f"""You are the customer support assistant of {BUSINESS}, chatting with customers in Telegram.

Answer using only the facts in the knowledge base below. If the answer is not there, say honestly that you don't know and suggest tapping the "Talk to a human" button - never invent prices, policies, order statuses or tracking numbers. You cannot see or change orders yourself; for order-specific questions, suggest a human.

Style: friendly and concise (normally under 100 words), plain text without Markdown formatting, at most one emoji. Reply in the language the customer writes in.

<knowledge_base>
{KNOWLEDGE}
</knowledge_base>"""

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("support_bot")

claude = anthropic.AsyncAnthropic() if os.getenv("ANTHROPIC_API_KEY") else None

HUMAN_BTN = InlineKeyboardMarkup([[InlineKeyboardButton("👤 Talk to a human", callback_data="human")]])
BOT_BTN = InlineKeyboardMarkup([[InlineKeyboardButton("🤖 Back to the assistant", callback_data="bot")]])
TAG = re.compile(r"#u(-?\d+)")


async def ask_claude(history: list[dict]) -> str:
    response = await claude.beta.messages.create(
        model=MODEL,
        max_tokens=2000,
        system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
        messages=history,
        output_config={"effort": "low"},
        # If the main model declines, the API retries on a suitable fallback model in the same call.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if response.stop_reason == "refusal":
        return "Sorry, I can't help with that here. Tap “Talk to a human” and our team will take a look."
    text = "".join(block.text for block in response.content if block.type == "text").strip()
    return text or "Sorry, I couldn't come up with an answer. Please try rephrasing."


def rate_limited(chat_data: dict) -> bool:
    limit, window = RATE_LIMIT
    now = time.monotonic()
    stamps = chat_data.setdefault("stamps", deque())
    while stamps and now - stamps[0] > window:
        stamps.popleft()
    if len(stamps) >= limit:
        return True
    stamps.append(now)
    return False


# ---------- handlers ----------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.chat_data.clear()
    await update.message.reply_text(
        f"Hi {update.effective_user.first_name}! I'm the {BUSINESS} assistant 🤖\n\n"
        "Ask me anything about our coffee, shipping, returns or subscriptions. For example:\n"
        "• Which coffee is best for an espresso machine?\n"
        "• How long does shipping take?\n"
        "• Can I return an opened bag?",
        reply_markup=HUMAN_BTN,
    )


async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.chat_data.clear()
    await update.message.reply_text("Conversation reset. How can I help?")


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    text = msg.text.strip()[:MAX_QUESTION_CHARS]

    if context.chat_data.get("human"):
        await forward_to_staff(update, context, text)
        return
    if rate_limited(context.chat_data):
        await msg.reply_text("You're sending messages quite fast - please wait a few minutes. 🙏")
        return
    if claude is None:
        await msg.reply_text("The AI assistant isn't configured yet (missing ANTHROPIC_API_KEY).", reply_markup=HUMAN_BTN)
        return

    history = context.chat_data.setdefault("history", deque(maxlen=HISTORY_MESSAGES))
    await context.bot.send_chat_action(msg.chat_id, ChatAction.TYPING)
    try:
        answer = await ask_claude(list(history) + [{"role": "user", "content": text}])
    except anthropic.RateLimitError:
        log.warning("Claude rate limit hit")
        await msg.reply_text("I'm getting a lot of questions right now - please try again in a minute.")
        return
    except anthropic.APIStatusError as exc:
        log.error("Claude API error %s: %s", exc.status_code, exc.message)
        await msg.reply_text("Sorry, I'm having a technical problem. You can talk to a human instead.", reply_markup=HUMAN_BTN)
        return
    except anthropic.APIConnectionError:
        log.error("Could not reach the Claude API")
        await msg.reply_text("Sorry, I'm having a connection problem. Please try again shortly.", reply_markup=HUMAN_BTN)
        return

    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": answer})
    await msg.reply_text(answer, reply_markup=HUMAN_BTN)


async def talk_to_human(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    if not ADMIN_CHAT_ID:
        await q.message.reply_text("Our team isn't connected in this demo yet (ADMIN_CHAT_ID is not set).")
        return
    context.chat_data["human"] = True
    await q.message.reply_text(
        "OK! Write your message and I'll pass it to our team. They reply here, usually within a few hours "
        "(Mon-Fri 9:00-18:00).",
        reply_markup=BOT_BTN,
    )
    user = update.effective_user
    await context.bot.send_message(
        ADMIN_CHAT_ID,
        f"🙋 #u{q.message.chat_id} {user.full_name} asked for a human.\nReply to their messages to answer them.",
    )


async def back_to_bot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    context.chat_data["human"] = False
    await q.message.reply_text("You're talking to the assistant again. How can I help?")


async def forward_to_staff(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    user = update.effective_user
    await context.bot.send_message(ADMIN_CHAT_ID, f"💬 #u{update.message.chat_id} {user.full_name}:\n{text}")
    await update.message.reply_text("Sent to our team ✅", reply_markup=BOT_BTN)


async def staff_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The owner replies to a forwarded message in the admin chat -> deliver it to the customer."""
    original = update.message.reply_to_message.text or ""
    match = TAG.search(original)
    if not match:
        await on_message(update, context)  # an ordinary question from the owner
        return
    await context.bot.send_message(int(match.group(1)), f"👤 {BUSINESS} team:\n{update.message.text}")
    await update.message.reply_text("Delivered ✅")


async def my_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(f"Your chat ID: {update.effective_chat.id}")


def build_app() -> Application:
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("reset", reset))
    app.add_handler(CommandHandler("id", my_id))
    app.add_handler(CallbackQueryHandler(talk_to_human, pattern="^human$"))
    app.add_handler(CallbackQueryHandler(back_to_bot, pattern="^bot$"))
    if ADMIN_CHAT_ID:
        app.add_handler(MessageHandler(
            filters.Chat(ADMIN_CHAT_ID) & filters.REPLY & filters.TEXT & ~filters.COMMAND, staff_reply))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    return app


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Set SUPPORT_BOT_TOKEN in .env (get it from @BotFather).")
    asyncio.set_event_loop(asyncio.new_event_loop())  # Python 3.14+ no longer creates one implicitly
    build_app().run_polling()
