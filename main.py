"""Telegram bot entry point for Frost VPN."""

import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
)


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("DB_PATH", os.path.join(BASE_DIR, "frostvpn.db"))
BOT_TOKEN = os.getenv("BOT_TOKEN")
APP_URL = "https://antonikjl72010-coder.github.io/FrostVPN/"
APP_VERSION = "4.3"


@contextmanager
def db_connection():
    """Open a SQLite connection and always close it."""
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def init_db():
    """Create the shared users table and apply compatible migrations."""
    with db_connection() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                token TEXT UNIQUE,
                active INTEGER NOT NULL DEFAULT 0
            )
            """
        )

        columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(users)"
            ).fetchall()
        }

        migrations = {
            "plan": (
                "ALTER TABLE users ADD COLUMN "
                "plan TEXT NOT NULL DEFAULT 'free'"
            ),
            "started_at": (
                "ALTER TABLE users ADD COLUMN started_at TEXT"
            ),
            "expires_at": (
                "ALTER TABLE users ADD COLUMN expires_at TEXT"
            ),
            "quota_gb": (
                "ALTER TABLE users ADD COLUMN "
                "quota_gb INTEGER NOT NULL DEFAULT 30"
            ),
            "used_bytes": (
                "ALTER TABLE users ADD COLUMN "
                "used_bytes INTEGER NOT NULL DEFAULT 0"
            ),
            "last_reset_month": (
                "ALTER TABLE users ADD COLUMN last_reset_month TEXT"
            ),
        }

        for column, statement in migrations.items():
            if column not in columns:
                connection.execute(statement)


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Send the Mini App launch button."""
    if update.message is None:
        return

    keyboard = [
        [
            InlineKeyboardButton(
                "❄️ Открыть Frost VPN",
                web_app=WebAppInfo(url=APP_URL),
            )
        ]
    ]

    await update.message.reply_text(
        "❄️ Добро пожаловать в Frost VPN!\n\n"
        "Открой личный кабинет:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def status(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Show the current service status without claiming VPN is online."""
    if update.message is None:
        return

    await update.message.reply_text(
        f"🟢 Telegram-бот Frost VPN {APP_VERSION} работает.\n"
        "🌐 Mini App опубликован.\n"
        "🔴 VPN-сервер ещё не подключён."
    )


async def subscribe(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Create or reactivate a clearly labelled test subscription."""
    if update.message is None or update.effective_user is None:
        return

    user_id = update.effective_user.id
    now = datetime.now(timezone.utc).isoformat()

    with db_connection() as connection:
        row = connection.execute(
            "SELECT token, active FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()

        if row is not None:
            token = row["token"] or secrets.token_urlsafe(32)
            connection.execute(
                """
                UPDATE users
                SET token = ?,
                    active = 1,
                    plan = 'free',
                    started_at = COALESCE(started_at, ?)
                WHERE user_id = ?
                """,
                (token, now, user_id),
            )
        else:
            token = secrets.token_urlsafe(32)
            connection.execute(
                """
                INSERT INTO users (user_id, token, active, plan, started_at)
                VALUES (?, ?, 1, 'free', ?)
                """,
                (user_id, token, now),
            )

    await update.message.reply_text(
        "❄️ Тестовый код Frost VPN:\n"
        f"{token}\n\n"
        "⚠️ Это не VPN-ссылка. Реальный VPN-сервер пока не подключён."
    )


async def my_subscription(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Show the user's test subscription status."""
    if update.message is None or update.effective_user is None:
        return

    with db_connection() as connection:
        row = connection.execute(
            "SELECT token, active FROM users WHERE user_id = ?",
            (update.effective_user.id,),
        ).fetchone()

    if row is None:
        message = "У тебя пока нет тестовой подписки."
    elif not row["active"]:
        message = "Тестовая подписка отключена."
    else:
        message = (
            "❄️ Твой тестовый код:\n"
            f"{row['token']}\n\n"
            "⚠️ Это не VPN-ссылка."
        )

    await update.message.reply_text(message)


async def cancel_subscription(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Deactivate the test subscription."""
    if update.message is None or update.effective_user is None:
        return

    with db_connection() as connection:
        connection.execute(
            "UPDATE users SET active = 0 WHERE user_id = ?",
            (update.effective_user.id,),
        )

    await update.message.reply_text("Тестовая подписка отключена.")


async def help_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """List available bot commands."""
    if update.message is None:
        return

    await update.message.reply_text(
        "/start — открыть приложение\n"
        "/status — статус сервисов\n"
        "/subscribe — создать тестовую подписку\n"
        "/my_subscription — моя подписка\n"
        "/cancel_subscription — отключить тестовую подписку"
    )


def main():
    """Initialize storage and start the Telegram webhook."""
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is required.")

    host = os.getenv("RENDER_EXTERNAL_HOSTNAME")
    if not host:
        raise RuntimeError(
            "RENDER_EXTERNAL_HOSTNAME environment variable is required."
        )

    init_db()

    application = Application.builder().token(BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("subscribe", subscribe))
    application.add_handler(
        CommandHandler("my_subscription", my_subscription)
    )
    application.add_handler(
        CommandHandler("cancel_subscription", cancel_subscription)
    )

    port = int(os.getenv("PORT", "10000"))
    webhook_url = f"https://{host}/telegram"

    print("Frost VPN Telegram bot is starting.")

    application.run_webhook(
        listen="0.0.0.0",
        port=port,
        url_path="telegram",
        webhook_url=webhook_url,
    )


if __name__ == "__main__":
    main()
