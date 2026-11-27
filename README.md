# Telegram bot demos

Three working demo bots for two fictional businesses, written in Python with
[python-telegram-bot](https://python-telegram-bot.org) and SQLite.

| Bot | Business | What it shows |
|---|---|---|
| `booking_bot` | Glow Beauty Studio | Service → day → free time slot → name & phone → confirmation. Overlap-free scheduling, cancellations, reminders 2 h before, owner notifications, `/bookings` for the owner. |
| `shop_bot` | Northwind Coffee | Telegram **Mini App** catalog with cart and checkout, server-side re-pricing (the bot never trusts client prices), free-shipping threshold, Telegram Payments (test mode) or a demo pay button, order history, owner notifications, `/orders` for the owner. |
| `support_bot` | Northwind Coffee | AI support assistant (Claude) that answers only from the business's knowledge base, remembers the conversation, rate-limits spam, and hands over to a human: the owner answers customers by replying in their own chat. |

**Try them in Telegram:** [@glowstudio_booking_demo_bot](https://t.me/glowstudio_booking_demo_bot) ·
[@northwind_shop_demo_bot](https://t.me/northwind_shop_demo_bot) ·
[@northwind_help_demo_bot](https://t.me/northwind_help_demo_bot)

**Shop Mini App in the browser:** [artak03.github.io/telegram-bot-demos/shop_bot/webapp](https://artak03.github.io/telegram-bot-demos/shop_bot/webapp/)

## Setup

1. Create three bots with [@BotFather](https://t.me/BotFather) (`/newbot`) and copy their tokens.
2. Copy `.env.example` to `.env` and fill it in. Send `/id` to any bot to get your `ADMIN_CHAT_ID`.
3. Install and run (Windows PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
.\.venv\Scripts\python booking_bot\bot.py
```

Run `shop_bot\bot.py` and `support_bot\bot.py` the same way, each in its own terminal.

### Shop Mini App

Telegram opens Mini Apps only from a public HTTPS address. Host the `shop_bot/webapp` folder
(for example on GitHub Pages or Netlify) and set `WEBAPP_URL` to its address.
For real-looking card payments, connect a **test** payment provider in @BotFather → Payments and put the
token in `PAYMENT_PROVIDER_TOKEN`; without it the bot shows a demo pay button.

### Support bot

Needs `ANTHROPIC_API_KEY`. Edit `support_bot/knowledge.md` to adapt it to any business.

## Tests

```powershell
.\.venv\Scripts\python -m unittest discover tests
```

## Running 24/7

For public demos, run the bots on a small VPS (or any always-on machine) with a process manager
such as `systemd`, so they restart automatically.
