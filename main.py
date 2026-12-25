
import os
import sqlite3

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.ext import Application, CommandHandler, ContextTypes

TOKEN = os.environ["BOT_TOKEN"]
APP_URL = "https://antonikjl72010-coder.github.io/FrostVPN/"
DB = "frostvpn.db"


def init_db():
    with sqlite3.connect(DB) as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                token TEXT,
                active INTEGER DEFAULT 1
            )
        """)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [[InlineKeyboardButton(
        "❄️ Открыть Frost VPN",
        web_app=WebAppInfo(url=APP_URL)
    )]]

    await update.message.reply_text(
        "❄️ Добро пожаловать в Frost VPN!\n\n"
        "Открой наше приложение:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🟢 Telegram-бот работает.\n"
        "🌐 Mini App опубликован.\n"
        "🔴 VPN-сервер ещё не подключён."
    )


async def subscribe(update: Update, context: ContextTypes.DEFAULT_TYPE):
    import secrets
    user_id = update.effective_user.id

    with sqlite3.connect(DB) as con:
        row = con.execute(
            "SELECT token, active FROM users WHERE user_id = ?",
            (user_id,)
        ).fetchone()

        if row and row[1]:
            token = row[0]
        else:
            token = secrets.token_urlsafe(32)
            con.execute(
                "INSERT OR REPLACE INTO users VALUES (?, ?, 1)",
                (user_id, token)
            )

    await update.message.reply_text(
        "❄️ Тестовый код подписки:\n"
        f"{token}\n\n"
        "⚠️ Это пока не VPN-ссылка."
    )


async def my_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with sqlite3.connect(DB) as con:
        row = con.execute(
            "SELECT token, active FROM users WHERE user_id = ?",
            (update.effective_user.id,)
        ).fetchone()

    if not row:
        await update.message.reply_text("У тебя пока нет подписки.")
    elif not row[1]:
        await update.message.reply_text("Подписка отключена.")
    else:
        await update.message.reply_text(
            f"❄️ Твой тестовый код:\n{row[0]}"
        )


async def cancel_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with sqlite3.connect(DB) as con:
        con.execute(
            "UPDATE users SET active = 0 WHERE user_id = ?",
            (update.effective_user.id,)
        )

    await update.message.reply_text("Подписка отключена.")


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "/start — открыть приложение\n"
        "/status — статус\n"
        "/subscribe — подписка\n"
        "/my_subscription — моя подписка\n"
        "/cancel_subscription — отключить подписку"
    )


def main():
    init_db()

    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("subscribe", subscribe))
    app.add_handler(CommandHandler("my_subscription", my_subscription))
    app.add_handler(CommandHandler("cancel_subscription", cancel_subscription))

    host = os.environ["RENDER_EXTERNAL_HOSTNAME"]
    port = int(os.environ.get("PORT", 10000))

    print("Frost VPN запущен!")

    app.run_webhook(
        listen="0.0.0.0",
        port=port,
        url_path="telegram",
        webhook_url=f"https://{host}/telegram"
    )


if __name__ == "__main__":
    main()
