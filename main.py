"""Telegram bot entry point for FrostVPN."""

import os
import asyncio
import base64
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl, unquote
from urllib.request import Request as URLRequest, urlopen
from urllib.error import HTTPError
from html import escape
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.constants import ParseMode
from telegram import ChatPermissions
from telegram.ext import MessageHandler, filters
from flask import Flask, jsonify, request
from werkzeug.middleware.proxy_fix import ProxyFix
from changelog import get_changelog
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("DB_PATH", os.path.join(BASE_DIR, "frostvpn.db"))
BOT_TOKEN = os.getenv("BOT_TOKEN")
APP_URL = "https://antonikjl72010-coder.github.io/FrostVPN/"
APP_VERSION = "10.0"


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


def write_admin_audit(connection, action, subject_user_id, actor_id, actor_role, details=None, created_at=None):
    """Write a compact admin event without secrets or raw Telegram initData."""
    safe_details = dict(details or {})
    safe_details.update({"actor": int(actor_id), "role": str(actor_role)})
    connection.execute(
        "INSERT INTO admin_audit (action, user_id, details, created_at) VALUES (?, ?, ?, ?)",
        (
            str(action)[:80],
            int(subject_user_id or actor_id or 0),
            json.dumps(safe_details, ensure_ascii=False, separators=(",", ":")),
            created_at or datetime.now(timezone.utc).isoformat(),
        ),
    )


def queue_user_notification(connection, user_id, category, title, message, created_at=None):
    """Persist an in-app event and queue Telegram delivery from synchronous API routes."""
    created_at = created_at or datetime.now(timezone.utc).isoformat()
    connection.execute(
        """
        INSERT OR IGNORE INTO notification_preferences
            (user_id, telegram_enabled, app_enabled, updated_at)
        VALUES (?, 1, 1, ?)
        """,
        (user_id, created_at),
    )
    preferences = connection.execute(
        """
        SELECT telegram_enabled, app_enabled
        FROM notification_preferences WHERE user_id = ?
        """,
        (user_id,),
    ).fetchone()
    if preferences["app_enabled"]:
        connection.execute(
            """
            INSERT INTO notifications (user_id, category, title, message, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, category, title, message, created_at),
        )
    if preferences["telegram_enabled"]:
        connection.execute(
            """
            INSERT INTO notification_delivery_queue
                (user_id, title, message, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (user_id, title, message, created_at),
        )


def ensure_support_message_schema(connection):
    """Create a durable conversation timeline and migrate legacy ticket messages."""
    connection.execute("""
        CREATE TABLE IF NOT EXISTS support_tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            message TEXT NOT NULL,
            created_at TEXT NOT NULL,
            reply TEXT,
            replied_at TEXT,
            status TEXT NOT NULL DEFAULT 'new'
        )
    """)
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(support_tickets)").fetchall()}
    if "status" not in columns:
        connection.execute("ALTER TABLE support_tickets ADD COLUMN status TEXT NOT NULL DEFAULT 'new'")
    connection.execute("""
        CREATE TABLE IF NOT EXISTS support_ticket_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id INTEGER NOT NULL,
            sender_type TEXT NOT NULL CHECK(sender_type IN ('user','admin')),
            sender_id INTEGER,
            message TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_support_ticket_messages
        ON support_ticket_messages(ticket_id, id)
    """)
    connection.execute("""
        INSERT INTO support_ticket_messages(ticket_id, sender_type, sender_id, message, created_at)
        SELECT t.id, 'user', t.user_id, t.message, t.created_at
        FROM support_tickets t
        WHERE NOT EXISTS (
            SELECT 1 FROM support_ticket_messages m
            WHERE m.ticket_id=t.id AND m.sender_type='user'
        )
    """)
    connection.execute("""
        INSERT INTO support_ticket_messages(ticket_id, sender_type, sender_id, message, created_at)
        SELECT t.id, 'admin', NULL, t.reply, COALESCE(t.replied_at, t.created_at)
        FROM support_tickets t
        WHERE COALESCE(t.reply, '') <> ''
          AND NOT EXISTS (
              SELECT 1 FROM support_ticket_messages m
              WHERE m.ticket_id=t.id AND m.sender_type='admin'
          )
    """)


async def send_user_notification(bot, user_id, category, title, message):
    """Store an in-app notification and optionally deliver it through Telegram."""
    now_text = datetime.now(timezone.utc).isoformat()
    with db_connection() as connection:
        connection.execute(
            """
            INSERT OR IGNORE INTO notification_preferences
                (user_id, telegram_enabled, app_enabled, updated_at)
            VALUES (?, 1, 1, ?)
            """,
            (user_id, now_text),
        )
        preferences = connection.execute(
            """
            SELECT telegram_enabled, app_enabled
            FROM notification_preferences WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()
        if preferences["app_enabled"]:
            connection.execute(
                """
                INSERT INTO notifications
                    (user_id, category, title, message, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, category, title, message, now_text),
            )

    if preferences["telegram_enabled"]:
        try:
            await bot.send_message(
                chat_id=user_id,
                text=f"{title}\n\n{message}",
            )
        except Exception as error:
            print(f"Telegram notification failed for user {user_id}: {error}")


def expire_pending_test_payments(connection, now=None):
    """Expire demo-only orders after ten minutes and notify their owners."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_text = now.isoformat()
    rows = connection.execute("""
        SELECT id,user_id,payment_ref,expires_at
        FROM test_payments
        WHERE status='pending' AND expires_at IS NOT NULL AND expires_at <= ?
    """, (now_text,)).fetchall()
    for payment in rows:
        updated = connection.execute("""
            UPDATE test_payments
            SET status='expired', updated_at=?
            WHERE id=? AND status='pending'
        """, (now_text, payment["id"]))
        if updated.rowcount:
            queue_user_notification(
                connection, payment["user_id"], "payment",
                "⌛ Срок демо-заказа истёк",
                f"Заказ {payment['payment_ref']} автоматически закрыт: прошло 10 минут. "
                "Деньги не списывались, VPN-подписка не активировалась.",
                now_text,
            )
    return len(rows)


def send_role_change_notification(target_user_id, old_role, new_role, actor_id=None):
    """Send a private Telegram message when a FrostVPN team role changes."""
    if not BOT_TOKEN:
        return False

    titles = {
        "user": "Пользователь", "trainee": "Стажёр", "moderator": "Модератор",
        "admin": "Администратор", "senior_admin": "Старший администратор",
        "deputy_owner": "Заместитель владельца", "owner": "Владелец",
    }
    levels = {"user": 0, "trainee": 1, "moderator": 2, "admin": 3,
              "senior_admin": 4, "deputy_owner": 5, "owner": 6}
    old_role = old_role or "user"
    new_role = new_role or "user"
    old_title = titles.get(old_role, old_role)
    new_title = titles.get(new_role, new_role)

    bot_name = "FrostVPN"
    try:
        req = URLRequest("https://api.telegram.org/bot" + BOT_TOKEN + "/getMe", method="GET")
        with urlopen(req, timeout=8) as response:
            data = json.loads(response.read().decode("utf-8"))
        if data.get("ok"):
            bot_name = data.get("result", {}).get("first_name") or bot_name
    except Exception as error:
        print("Could not resolve bot display name:", error)

    owner_id = os.getenv("FROST_OWNER_ID", "").strip()
    actor_name = "владелец проекта"
    if actor_id:
        try:
            with db_connection() as connection:
                profile = connection.execute(
                    "SELECT first_name,last_name,username FROM telegram_profiles WHERE user_id=?",
                    (actor_id,),
                ).fetchone()
            if profile:
                actor_name = " ".join(
                    part for part in (profile["first_name"], profile["last_name"]) if part
                ) or (("@" + profile["username"]) if profile["username"] else actor_name)
        except Exception:
            pass
    if owner_id.isdigit() and actor_id == int(owner_id):
        actor_name = "владелец бота"

    if old_role == new_role:
        return False

    if new_role == "user":
        headline = "⛔ СНЯТИЕ С ДОЛЖНОСТИ"
        description = "Вы больше не занимаете должность в команде FrostVPN."
        icon = "📋"
    elif old_role == "user":
        headline = "🎉 НАЗНАЧЕНИЕ В КОМАНДУ"
        description = "Вы получили новую должность в команде FrostVPN."
        icon = "🎉"
    elif levels.get(new_role, 0) > levels.get(old_role, 0):
        headline = "⬆️ ПОВЫШЕНИЕ ДОЛЖНОСТИ"
        description = "Поздравляем с повышением в команде FrostVPN!"
        icon = "🏅"
    else:
        headline = "⬇️ ПОНИЖЕНИЕ ДОЛЖНОСТИ"
        description = "Ваша должность в команде FrostVPN была изменена."
        icon = "📋"

    message = (
        f"❄️ <b>{escape(bot_name)} · TEAM</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"<b>{headline}</b>\n\n"
        f"{escape(description)}\n\n"
        f"{icon} <b>Изменение роли</b>\n"
        f"├ Было: <b>{escape(old_title)}</b>\n"
        f"└ Стало: <b>{escape(new_title)}</b>\n\n"
        f"👤 <b>Инициатор:</b> {escape(actor_name)}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Если вы не ожидали этого изменения, обратитесь к владельцу проекта."
    )
    try:
        payload = {"chat_id": int(target_user_id), "text": message, "parse_mode": "HTML"}
        req = URLRequest(
            "https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=12) as response:
            result = json.loads(response.read().decode("utf-8"))
        return bool(result.get("ok"))
    except Exception as error:
        print(f"Role-change notification failed for {target_user_id}: {error}")
        return False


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
        connection.execute("""
            CREATE TABLE IF NOT EXISTS server_nodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL UNIQUE,
                country_code TEXT NOT NULL,
                country_name TEXT NOT NULL,
                city TEXT NOT NULL DEFAULT '',
                flag TEXT NOT NULL DEFAULT '🌍',
                region TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'backup',
                heartbeat_token_hash TEXT NOT NULL DEFAULT '',
                last_seen_at TEXT NOT NULL DEFAULT '',
                last_latency_ms INTEGER,
                status TEXT NOT NULL DEFAULT 'not_configured'
                    CHECK(status IN ('not_configured','online','offline','maintenance')),
                enabled INTEGER NOT NULL DEFAULT 0,
                priority INTEGER NOT NULL DEFAULT 100,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_server_nodes_public ON server_nodes(enabled, priority, id)")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS server_node_sync (
                node_code TEXT PRIMARY KEY,
                last_sync_at TEXT NOT NULL DEFAULT '',
                last_sync_ok INTEGER NOT NULL DEFAULT 0,
                synced_clients INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                agent_version TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
        """)
        server_columns = {row["name"] for row in connection.execute("PRAGMA table_info(server_nodes)").fetchall()}
        server_kind_migration = "kind" not in server_columns
        if server_kind_migration:
            connection.execute("ALTER TABLE server_nodes ADD COLUMN kind TEXT NOT NULL DEFAULT 'backup'")
        if "heartbeat_token_hash" not in server_columns:
            connection.execute("ALTER TABLE server_nodes ADD COLUMN heartbeat_token_hash TEXT NOT NULL DEFAULT ''")
        if "last_seen_at" not in server_columns:
            connection.execute("ALTER TABLE server_nodes ADD COLUMN last_seen_at TEXT NOT NULL DEFAULT ''")
        if "last_latency_ms" not in server_columns:
            connection.execute("ALTER TABLE server_nodes ADD COLUMN last_latency_ms INTEGER")
        for column, definition in {
            "host": "TEXT NOT NULL DEFAULT ''",
            "port": "INTEGER",
            "reality_public_key": "TEXT NOT NULL DEFAULT ''",
            "reality_sni": "TEXT NOT NULL DEFAULT ''",
            "reality_short_id": "TEXT NOT NULL DEFAULT ''",
        }.items():
            if column not in server_columns:
                connection.execute(f"ALTER TABLE server_nodes ADD COLUMN {column} {definition}")
        server_seed = [
            ("de-1", "DE", "Германия", "", "🇩🇪", "Европа", "primary", 10),
            ("nl-1", "NL", "Нидерланды", "", "🇳🇱", "Европа", "primary", 20),
            ("fi-1", "FI", "Финляндия", "", "🇫🇮", "Северная Европа", "primary", 30),
            ("us-1", "US", "США", "", "🇺🇸", "Северная Америка", "primary", 40),
            ("pl-1", "PL", "Польша", "", "🇵🇱", "Центральная Европа", "backup", 50),
            ("se-1", "SE", "Швеция", "", "🇸🇪", "Северная Европа", "backup", 60),
            ("fr-1", "FR", "Франция", "", "🇫🇷", "Западная Европа", "backup", 70),
            ("ch-1", "CH", "Швейцария", "", "🇨🇭", "Центральная Европа", "backup", 80),
            ("gb-1", "GB", "Великобритания", "", "🇬🇧", "Западная Европа", "backup", 90),
            ("ca-1", "CA", "Канада", "", "🇨🇦", "Северная Америка", "backup", 100),
            ("jp-1", "JP", "Япония", "", "🇯🇵", "Восточная Азия", "backup", 110),
            ("sg-1", "SG", "Сингапур", "", "🇸🇬", "Юго-Восточная Азия", "backup", 120),
        ]
        seed_now = datetime.now(timezone.utc).isoformat()
        connection.executemany("""
            INSERT OR IGNORE INTO server_nodes
                (code, country_code, country_name, city, flag, region, kind, status, enabled, priority, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'not_configured', 1, ?, ?, ?)
        """, [(*row, seed_now, seed_now) for row in server_seed])
        if server_kind_migration:
            connection.executemany(
                "UPDATE server_nodes SET kind=?, enabled=1, priority=?, updated_at=? WHERE code=?",
                [(row[6], row[7], seed_now, row[0]) for row in server_seed],
            )

        connection.execute("""
            CREATE TABLE IF NOT EXISTS frost_accounts (
                user_id INTEGER PRIMARY KEY,
                frost_id TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS frost_user_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_frost_user_events
            ON frost_user_events(user_id, id DESC)
        """)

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
            "bonus_gb": (
                "ALTER TABLE users ADD COLUMN bonus_gb INTEGER NOT NULL DEFAULT 0"
            ),
            "bonus_month": (
                "ALTER TABLE users ADD COLUMN bonus_month TEXT"
            ),
        }

        for column, statement in migrations.items():
            if column not in columns:
                connection.execute(statement)

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS admin_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                details TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS notification_preferences (
                user_id INTEGER PRIMARY KEY,
                telegram_enabled INTEGER NOT NULL DEFAULT 1,
                app_enabled INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                read_at TEXT
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_notifications_user "
            "ON notifications(user_id, id DESC)"
        )
        connection.execute("""
            CREATE TABLE IF NOT EXISTS notification_delivery_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                sent_at TEXT,
                last_error TEXT
            )
        """)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_notification_delivery_pending "
            "ON notification_delivery_queue(sent_at, attempts, id)"
        )

        connection.execute("""
            CREATE TABLE IF NOT EXISTS app_admins (
                user_id INTEGER PRIMARY KEY,
                added_by INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        admin_columns = {row["name"] for row in connection.execute("PRAGMA table_info(app_admins)").fetchall()}
        if "role" not in admin_columns:
            connection.execute("ALTER TABLE app_admins ADD COLUMN role TEXT NOT NULL DEFAULT 'admin'")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS admin_invitations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code_hash TEXT NOT NULL UNIQUE,
                created_by INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                used_by INTEGER,
                used_at TEXT,
                revoked_at TEXT
            )
        """)
        invitation_columns = {row["name"] for row in connection.execute("PRAGMA table_info(admin_invitations)").fetchall()}
        if "target_user_id" not in invitation_columns:
            connection.execute("ALTER TABLE admin_invitations ADD COLUMN target_user_id INTEGER")
        if "target_username" not in invitation_columns:
            connection.execute("ALTER TABLE admin_invitations ADD COLUMN target_username TEXT")
        # Old global codes are no longer valid: all new invitations must target one Telegram account.
        connection.execute(
            "UPDATE admin_invitations SET revoked_at=? WHERE target_user_id IS NULL AND revoked_at IS NULL",
            (datetime.now(timezone.utc).isoformat(),)
        )
        connection.execute("""
            CREATE TABLE IF NOT EXISTS telegram_profiles (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                updated_at TEXT NOT NULL
            )
        """)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_telegram_profiles_username_nocase ON telegram_profiles(username COLLATE NOCASE)")
        profile_columns = {row["name"] for row in connection.execute("PRAGMA table_info(telegram_profiles)").fetchall()}
        if "photo_url" not in profile_columns:
            connection.execute("ALTER TABLE telegram_profiles ADD COLUMN photo_url TEXT")
        if "display_name" not in profile_columns:
            connection.execute("ALTER TABLE telegram_profiles ADD COLUMN display_name TEXT")
        if "preferences_json" not in profile_columns:
            connection.execute("ALTER TABLE telegram_profiles ADD COLUMN preferences_json TEXT NOT NULL DEFAULT '{}'")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS subscription_plans (
                code TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                price_rub INTEGER NOT NULL DEFAULT 0,
                duration_days INTEGER NOT NULL,
                quota_gb INTEGER NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            )
        """)
        plan_columns = {row["name"] for row in connection.execute("PRAGMA table_info(subscription_plans)").fetchall()}
        if "price_stars" not in plan_columns:
            connection.execute("ALTER TABLE subscription_plans ADD COLUMN price_stars INTEGER NOT NULL DEFAULT 0")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS test_payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                payment_ref TEXT NOT NULL UNIQUE,
                user_id INTEGER NOT NULL,
                plan_code TEXT NOT NULL,
                plan_title TEXT NOT NULL,
                amount_rub INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                mode TEXT NOT NULL DEFAULT 'test_only',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_test_payments_created ON test_payments(created_at DESC)")
        payment_columns = {row["name"] for row in connection.execute("PRAGMA table_info(test_payments)").fetchall()}
        if "configurator" not in payment_columns:
            connection.execute("ALTER TABLE test_payments ADD COLUMN configurator TEXT NOT NULL DEFAULT 'happ'")
        if "payment_method" not in payment_columns:
            connection.execute("ALTER TABLE test_payments ADD COLUMN payment_method TEXT NOT NULL DEFAULT 'demo'")
        if "amount_stars" not in payment_columns:
            connection.execute("ALTER TABLE test_payments ADD COLUMN amount_stars INTEGER NOT NULL DEFAULT 0")
        if "expires_at" not in payment_columns:
            connection.execute("ALTER TABLE test_payments ADD COLUMN expires_at TEXT")
        connection.execute("""
            UPDATE test_payments
            SET expires_at = replace(datetime(created_at, '+10 minutes'), ' ', 'T') || '+00:00'
            WHERE expires_at IS NULL
        """)
        connection.execute("CREATE INDEX IF NOT EXISTS idx_test_payments_expiry ON test_payments(status, expires_at)")

        connection.execute("""
            CREATE TABLE IF NOT EXISTS promo_codes (
                code TEXT PRIMARY KEY,
                days INTEGER NOT NULL DEFAULT 0,
                bonus_gb INTEGER NOT NULL DEFAULT 0,
                max_uses INTEGER NOT NULL DEFAULT 1,
                uses INTEGER NOT NULL DEFAULT 0,
                expires_at TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                created_by INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS promo_redemptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                redeemed_at TEXT NOT NULL,
                UNIQUE(code, user_id)
            )
        """)
        now = datetime.now(timezone.utc).isoformat()
        connection.execute("""
            CREATE TABLE IF NOT EXISTS frost_catalog_migrations (
                migration_key TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
        """)
        catalogue_migrated = connection.execute(
            "SELECT 1 FROM frost_catalog_migrations WHERE migration_key='stars_catalog_v1'"
        ).fetchone()
        default_plans = [
            ("frost_trial", "Frost Trial", 0, 3, 2, 1, now, 5),
            ("frost_mini", "Frost Mini", 29, 7, 5, 1, now, 12),
            ("frost_start", "Frost Start", 79, 14, 10, 1, now, 19),
            ("frost_basic", "Frost Basic", 129, 30, 20, 1, now, 29),
            ("frost_lite", "Frost Lite", 0, 30, 35, 1, now, 39),
            ("frost_plus", "Frost Plus", 179, 30, 50, 1, now, 55),
            ("frost_comfort", "Frost Comfort", 0, 30, 75, 1, now, 69),
            ("frost_pro", "Frost Pro", 249, 30, 100, 1, now, 89),
            ("frost_pro_plus", "Frost Pro+", 349, 60, 150, 1, now, 129),
            ("frost_ultra", "Frost Ultra", 499, 90, 250, 1, now, 179),
            ("frost_ultra_plus", "Frost Ultra+", 799, 120, 350, 1, now, 229),
            ("frost_power", "Frost Power", 0, 180, 500, 1, now, 299),
            ("frost_max", "Frost Max", 1199, 365, 750, 1, now, 399),
            ("frost_infinity", "Frost Infinity", 0, 365, 1024, 1, now, 499),
            ("frost_ultimate", "Frost Ultimate", 0, 365, 2048, 1, now, 699)
        ]
        if not catalogue_migrated:
            connection.executemany("""
                INSERT INTO subscription_plans
                    (code, title, price_rub, duration_days, quota_gb, active, updated_at, price_stars)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    title=excluded.title, price_rub=excluded.price_rub,
                    duration_days=excluded.duration_days, quota_gb=excluded.quota_gb,
                    active=1, updated_at=excluded.updated_at, price_stars=excluded.price_stars
            """, default_plans)
            connection.execute(
                "INSERT INTO frost_catalog_migrations(migration_key, applied_at) VALUES ('stars_catalog_v1', ?)",
                (now,),
            )



def build_garland_line(frame=0):
    """Return one phase of the moving, colorful welcome-screen garland."""
    bulbs = ("🔴", "🟡", "🟢", "🔵", "🟣", "🟠", "🔴", "🟡")
    dim = "⚫"
    return "      " + "─".join(
        bulbs[(index - frame) % len(bulbs)] if index == frame % len(bulbs) else dim
        for index in range(len(bulbs))
    )


def build_welcome_text(first_name, garland_frame=0):
    """Build the FrostVPN Bot 9.2 welcome screen with an animated garland."""
    return (
        "╭━━━━━━━━━━━━━━━━━━━━━━━━━━━━╮\n"
        "       ❄️ <b>FROSTVPN BOT 9.2</b>\n"
        + build_garland_line(garland_frame) + "\n"
        "       <i>WINTER • CONTROL CENTER</i>\n"
        "╰━━━━━━━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        + f"👋 Привет, <b>{first_name}</b>!\n"
        + "Добро пожаловать в FrostVPN — единую экосистему Telegram-бота "
        "и Mini App. Здесь ты можешь изучать возможности проекта, "
        "управлять демонстрационным профилем и следить за обновлениями. ❄️\n\n"
        "╭────── 🧊 <b>ТВОЙ FROSTVPN</b> ──────╮\n\n"
        "💎 <b>Тарифы и подписки</b>\n"
        "Каталог планов и информация о тестовой подписке.\n\n"
        "🧩 <b>Frost Custom</b>\n"
        "Настрой демонстрационный тариф под себя.\n\n"
        "👤 <b>Личный кабинет</b>\n"
        "Профиль, Frost ID и данные аккаунта.\n\n"
        "🏆 <b>Frost Community</b>\n"
        "Уровни, задания, баллы и реферальная программа.\n\n"
        "🎁 <b>Бонусы и розыгрыши</b>\n"
        "Следи за активностями и участвуй в жизни сообщества.\n\n"
        "💬 <b>Поддержка</b>\n"
        "Создавай обращения через центр поддержки Mini App.\n\n"
        "📰 <b>Новости проекта</b>\n"
        "Смотри историю релизов и последние изменения.\n"
        "╰━━━━━━━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        "✨ <b>ВЕРСИЯ 9.2</b>\n"
        "Обновлённое приветствие и главное меню, более понятная "
        "навигация и быстрый доступ к ключевым разделам FrostVPN.\n\n"
        "╭────── ⚠️ <b>ВАЖНО</b> ──────╮\n"
        "Проект находится в демонстрационной стадии. Реальное "
        "VPN-подключение и приём платежей пока не настроены. "
        "Тестовые записи и каталог тарифов не предоставляют VPN-доступ.\n"
        "╰━━━━━━━━━━━━━━━━━━━━━━━━━━━━╯\n\n"
        "💚 <b>Спасибо, что ты с FrostVPN!</b>\n"
        "<i>Your privacy. Your control. Your experience.</i>\n\n"
        "👇 <b>Выбери нужный раздел в меню ниже.</b>"
    )


async def animate_welcome_garland(message, first_name, reply_markup):
    """Animate the garland briefly by safely editing the same welcome message."""
    for frame in range(1, 7):
        await asyncio.sleep(1.2)
        try:
            await message.edit_text(
                build_welcome_text(first_name, frame),
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        except Exception as error:
            # Telegram may reject an edit if the message was changed or removed.
            print(f"Welcome garland animation stopped: {error}")
            return


def main_menu_keyboard():
    """Compact, clearly grouped navigation for FrostVPN Bot 9.2."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("❄️ ОТКРЫТЬ FROSTVPN MINI APP", web_app=WebAppInfo(url=APP_URL))],
        [InlineKeyboardButton("💎 Тарифы", callback_data="menu:subscription"),
         InlineKeyboardButton("🧩 Frost Custom", callback_data="menu:custom")],
        [InlineKeyboardButton("👤 Профиль", callback_data="menu:profile"),
         InlineKeyboardButton("🪪 Моя подписка", callback_data="menu:my")],
        [InlineKeyboardButton("🏆 Frost Community", callback_data="menu:profile"),
         InlineKeyboardButton("🎁 Розыгрыши", callback_data="give:home")],
        [InlineKeyboardButton("📡 Статус сервиса", callback_data="menu:status"),
         InlineKeyboardButton("💬 Поддержка", callback_data="menu:help")],
        [InlineKeyboardButton("📰 Что нового", callback_data="menu:changelog"),
         InlineKeyboardButton("📖 Команды", callback_data="menu:commands")],
        [InlineKeyboardButton("ℹ️ О проекте", callback_data="menu:about")],
    ])


def back_menu_keyboard():
    """Return a consistent navigation button for submenu screens."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⬅️ Главное меню", callback_data="menu:home")]
    ])


async def start(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Show the branded FrostVPN welcome screen."""
    if update.message is None:
        return

    if update.effective_user:
        profile = update.effective_user
        with db_connection() as connection:
            connection.execute("""
                INSERT INTO telegram_profiles (user_id, username, first_name, last_name, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username=excluded.username, first_name=excluded.first_name,
                    last_name=excluded.last_name, updated_at=excluded.updated_at
            """, (profile.id, profile.username, profile.first_name, profile.last_name, datetime.now(timezone.utc).isoformat()))
    if update.effective_user:
        community_referral(update.effective_user.id, context.args)
    first_name = escape(update.effective_user.first_name if update.effective_user else "друг")
    if update.effective_user:
        try:
            with db_connection() as connection:
                saved_profile = connection.execute(
                    "SELECT display_name FROM telegram_profiles WHERE user_id=?",
                    (update.effective_user.id,),
                ).fetchone()
            if saved_profile and saved_profile["display_name"]:
                first_name = escape(saved_profile["display_name"])
        except Exception as error:
            print(f"Could not load personalized welcome name: {error}")
    keyboard = main_menu_keyboard()
    welcome_message = await update.message.reply_text(
        build_welcome_text(first_name),
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
    )
    context.application.create_task(
        animate_welcome_garland(welcome_message, first_name, keyboard),
        name="welcome-garland-animation",
    )


async def menu_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Handle the refreshed FrostVPN menu."""
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    section = query.data.partition(":")[2]

    if section == "home":
        message = build_welcome_text(escape(query.from_user.first_name))
    elif section == "custom":
        message = (
            "🧩 <b>FROST CUSTOM</b>\n━━━━━━━━━━━━━━━━━━━━\n\n"
            "Настрой тестовый тариф под свои задачи.\n\n"
            "📦 Объём: 5–1000 ГБ\n📅 Срок: 7–365 дней\n"
            "🧮 Формула: 0,10 ₽ × ГБ × дни\n"
            "Пример: 50 ГБ × 30 дней = 150 ₽.\n\n"
            "Конструктор находится в Mini App.\n"
            "🧪 <i>Расчёт демонстрационный, без списания денег и VPN-доступа.</i>"
        )
    elif section == "changelog":
        entries = get_changelog(limit=5)
        lines = []
        for entry in entries:
            lines.append(f"🆕 <b>{escape(entry['title'])}</b> · <code>{escape(entry['date'])}</code>")
            lines.extend(f"• {escape(str(item))}" for item in entry.get("items", []))
            lines.append("")
        message = (
            "🆕 <b>ЧТО НОВОГО В FROSTVPN</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            + ("\n".join(lines).strip() if lines else "Пока нет опубликованных обновлений.")
            + "\n\nИстория обновлений будет пополняться вместе с новыми релизами."
        )
    elif section == "commands":
        message = (
            "📖 <b>КОМАНДЫ БОТА</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "🏠 <b>Основные</b>\n"
            "/start — открыть главное меню\n"
            "/help — справка по боту\n"
            "/status — состояние сервиса\n\n"
            "💎 <b>Подписка и тарифы</b>\n"
            "/subscribe — посмотреть тарифы\n"
            "/my_subscription — проверить тестовую запись\n"
            "/cancel_subscription — отменить тестовую запись\n\n"
            "🧪 <i>Команды подписки работают в демонстрационном режиме. "
            "VPN-доступ и реальные платежи не активированы.</i>"
        )
        if query.message is not None:
            await query.message.reply_text(
                message,
                parse_mode=ParseMode.HTML,
                reply_markup=back_menu_keyboard(),
            )
        return
    elif section == "about":
        message = (
            "ℹ️ <b>О FROSTVPN</b>\n━━━━━━━━━━━━━━━━━━━━\n\n"
            "FrostVPN Bot 9.2 — Telegram-бот и Mini App в единой экосистеме.\n\n"
            "Каталог тарифов, конструктор, профиль и поддержка доступны в интерфейсе.\n\n"
            "🧪 Сейчас проект работает в демонстрационном режиме. "
            "VPN-сервер не подключён, реальные платежи отключены."
        )
    elif section == "my":
        with db_connection() as connection:
            row = connection.execute(
                "SELECT active FROM users WHERE user_id = ?",
                (query.from_user.id,),
            ).fetchone()
        message = (
            "🪪 <b>МОЯ ТЕСТОВАЯ ЗАПИСЬ</b>\n━━━━━━━━━━━━━━━━━━━━\n\n"
            + ("Запись отмечена активной в базе." if row and row["active"] else "Активной тестовой записи нет.")
            + "\n\n<i>Это не означает наличие VPN-доступа. Сервер не подключён.</i>"
        )
    elif section == "status":

        message = (
            "📡 <b>FROSTVPN / СОСТОЯНИЕ СЕРВИСА</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "🟢 <b>Telegram-бот</b> — доступен\n"
            "🟢 <b>Mini App</b> — опубликован\n"
            "🟡 <b>Панель управления</b> — доступна администраторам\n"
            "🔴 <b>VPN-сервер</b> — ещё не подключён\n\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "⚠️ <i>VPN-подключение и учёт трафика пока недоступны. "
            "Тарифы и платежи отображаются в демонстрационном режиме.</i>"
        )
    elif section == "subscription":
        with db_connection() as connection:
            plans = connection.execute(
                """SELECT title, price_stars, duration_days, quota_gb
                   FROM subscription_plans WHERE active=1
                   ORDER BY price_stars ASC"""
            ).fetchall()
        plan_lines = []
        for plan in plans:
            quota = "1 ТБ" if plan["quota_gb"] >= 1024 else f'{plan["quota_gb"]} ГБ'
            plan_lines.append(
                f'• <b>{escape(plan["title"])}</b> — {plan["price_stars"]} ⭐ / '
                f'{plan["duration_days"]} дн. / {quota}'
            )
        message = (
            "💎 <b>ТАРИФЫ FROSTVPN</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            + ("\n".join(plan_lines) if plan_lines else "Тарифы временно недоступны.")
            + "\n\n🧩 <b>Frost Custom</b>\n"
            "От 5 до 1000 ГБ и от 7 до 365 дней.\n"
            "Расчёт: 0,10 ₽ × ГБ × дни.\n"
            "Пример: 50 ГБ на 30 дней — 150 ₽.\n\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "⚠️ <i>Цены приведены для демонстрации интерфейса. "
            "Реальная оплата не принимается, а выбор тарифа "
            "не активирует VPN-доступ. Открой приложение для просмотра тарифов.</i>"
        )
    elif section == "profile":
        await community_profile(update, context)
        return
    else:
        message = (
            "🧊 <b>ЦЕНТР ПОМОЩИ FROSTVPN</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Открой Mini App — там находятся раздел поддержки, "
            "обращения и история ответов.\n\n"
            "Основные команды бота:\n"
            "🏠 /start — главное меню\n"
            "💎 /subscribe — информация о тарифах\n"
            "📡 /status — состояние компонентов\n"
            "🪪 /my_subscription — статус тестовой записи\n"
            "⛔ /cancel_subscription — отключить тестовую запись\n"
            "❔ /help — список команд\n\n"
            "⚠️ <i>Не отправляй пароли, коды входа и данные банковских карт.</i>"
        )
    await query.edit_message_text(
        message,
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_keyboard() if section == "home" else back_menu_keyboard(),
    )

async def status(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Show accurate current component status."""
    if update.message is None:
        return
    await update.message.reply_text(
        f"📡 <b>FROSTVPN • {APP_VERSION}</b>\n\n"
        "🟢 Telegram-бот: доступен\n"
        "🟢 Mini App: опубликован\n"
        "🟡 Админ-панель: доступна администраторам\n"
        "🔴 VPN-сервер: ещё не подключён\n\n"
        "<i>VPN-трафик и реальные подключения пока недоступны. "
        "Тарифы и платежи отображаются в демонстрационном режиме.</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_keyboard(),
    )



async def subscribe(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Show the current catalogue; plan selection is handled in the Mini App."""
    if update.message is None:
        return
    await update.message.reply_text(
        "💎 <b>Тарифы FrostVPN</b>\n\n"
        "Открой приложение, чтобы посмотреть все 15 тарифов "
        "с ценами в Telegram Stars (⭐) и конструктор Frost Custom.\n\n"
        "⚠️ Сейчас это демонстрационный каталог: "
        "реальная оплата не принимается, а VPN-сервер не подключён. "
        "Команда не создаёт и не активирует подписку.",
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_keyboard(),
    )



async def my_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show test record status without exposing tokens."""
    if update.message is None or update.effective_user is None:
        return
    with db_connection() as connection:
        row = connection.execute("SELECT active FROM users WHERE user_id = ?", (update.effective_user.id,)).fetchone()
    status_text = "Тестовая запись активна." if row and row["active"] else "Активной тестовой записи нет."
    await update.message.reply_text(
        "🪪 <b>МОЯ ПОДПИСКА</b>\n\n" + status_text +
        "\n\n🧪 VPN-сервер не подключён. Тестовая запись не даёт VPN-доступа.",
        parse_mode=ParseMode.HTML, reply_markup=main_menu_keyboard(),
    )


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

    await send_user_notification(
        context.bot,
        update.effective_user.id,
        "subscription",
        "Подписка отключена",
        "Тестовая запись FrostVPN отключена."
    )
    await update.message.reply_text("🧪 Тестовая запись отключена. VPN-доступ не предоставляется.", reply_markup=main_menu_keyboard())


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show help for the Telegram bot."""
    if update.message is None:
        return
    await update.message.reply_text(
        "💬 <b>ЦЕНТР ПОМОЩИ FROSTVPN</b>\n\n"
        "Для обращения в поддержку открой Mini App и раздел «Центр поддержки».\n\n"
        "📖 <b>Команды</b>\n"
        "/start — главное меню\n/subscribe — тарифы\n/status — состояние сервиса\n"
        "/my_subscription — тестовая запись\n/cancel_subscription — отключить тестовую запись\n"
        "/help — помощь\n\n"
        "Не отправляй пароли, коды входа и банковские реквизиты.\n"
        "<i>Реальные платежи и VPN-подключение пока недоступны.</i>",
        parse_mode=ParseMode.HTML, reply_markup=main_menu_keyboard(),
    )


async def admin_invitation_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if query is None or query.from_user is None:
        return
    await query.answer()
    try:
        invitation_id = int(query.data.partition(":")[2])
    except (TypeError, ValueError):
        await query.edit_message_text("Это приглашение имеет неверный формат.")
        return
    user_id = query.from_user.id
    now = datetime.now(timezone.utc)
    now_text = now.isoformat()
    result_text = None
    with db_connection() as connection:
        invite = connection.execute("""
            SELECT id, created_by, target_user_id, expires_at, used_by, revoked_at
            FROM admin_invitations WHERE id=?
        """, (invitation_id,)).fetchone()
        if invite is None or invite["target_user_id"] != user_id:
            result_text = "⛔ Это приглашение предназначено другому Telegram-аккаунту."
        elif invite["used_by"] is not None:
            result_text = "ℹ️ Это приглашение уже было использовано."
        elif invite["revoked_at"] is not None:
            result_text = "⛔ Владелец отозвал это приглашение."
        else:
            expiry = datetime.fromisoformat(invite["expires_at"])
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if expiry <= now:
                result_text = "⌛ Срок действия приглашения истёк."
            else:
                updated = connection.execute("""
                    UPDATE admin_invitations SET used_by=?, used_at=?
                    WHERE id=? AND used_by IS NULL AND revoked_at IS NULL
                """, (user_id, now_text, invitation_id))
                if updated.rowcount != 1:
                    result_text = "ℹ️ Приглашение уже обработано."
                else:
                    connection.execute("""
                        INSERT OR IGNORE INTO app_admins (user_id, added_by, created_at)
                        VALUES (?, ?, ?)
                    """, (user_id, invite["created_by"], now_text))
                    result_text = (
                        "❄️ <b>FROSTVPN</b>\n\n"
                        "✅ <b>Приглашение принято!</b>\n"
                        "Тебе выданы права администратора FrostVPN. "
                        "Открой Mini App заново, чтобы увидеть панель управления."
                    )
    if result_text and "Приглашение принято" in result_text:
        send_role_change_notification(user_id, "user", "admin", invite["created_by"])
    await query.edit_message_text(result_text, parse_mode=ParseMode.HTML)


def verify_telegram_init_data(init_data: str):
    """Validate Telegram Mini App initData using the bot token."""
    if not init_data or not BOT_TOKEN:
        return None

    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return None

        data_check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(pairs.items())
        )
        secret_key = hmac.new(
            b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256
        ).digest()
        expected_hash = hmac.new(
            secret_key, data_check_string.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(expected_hash, received_hash):
            return None

        auth_date = int(pairs.get("auth_date", "0"))
        now = int(time.time())
        if auth_date > now + 60 or now - auth_date > 86400:
            return None

        user = json.loads(pairs.get("user", "{}"))
        if not isinstance(user, dict) or not isinstance(user.get("id"), int):
            return None
        return user
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def create_api_app():
    """Create the HTTP API used by the FrostVPN Mini App."""
    api = Flask(__name__)
    # Bot-Hosting terminates HTTPS at its trusted edge and forwards X-Forwarded-Proto.
    # Trust exactly one proxy hop so generated absolute URLs use https://.
    api.wsgi_app = ProxyFix(api.wsgi_app, x_proto=1)

    def effective_node_status(row, now_utc=None):
        """Treat stale heartbeats as offline consistently in admin and public views."""
        status = row["status"]
        if status in ("not_configured", "maintenance") or not row["heartbeat_token_hash"]:
            return status
        last_seen = row["last_seen_at"]
        if not last_seen:
            return "offline"
        try:
            seen_at = datetime.fromisoformat(last_seen.replace("Z", "+00:00"))
            if seen_at.tzinfo is None:
                seen_at = seen_at.replace(tzinfo=timezone.utc)
            age_seconds = ((now_utc or datetime.now(timezone.utc)) - seen_at.astimezone(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            return "offline"
        return "offline" if age_seconds > 90 or age_seconds < -60 else "online"

    from subscription_api import register_subscription_routes
    register_subscription_routes(api, db_connection, verify_telegram_init_data)

    @api.route("/internal/server/clients", methods=["POST", "OPTIONS"])
    def server_clients_sync():
        """Return desired managed VLESS clients to an authenticated node agent."""
        if request.method == "OPTIONS":
            return ("", 204)
        body = request.get_json(silent=True) or {}
        code = body.get("code")
        token = request.headers.get("X-Frost-Node-Token", "")
        if not isinstance(code, str) or not code or not isinstance(token, str) or not token:
            return jsonify({"error": "missing_node_credentials"}), 401
        from xray_adapter import ensure_vpn_credentials_schema, get_or_create_client_uuid
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        with db_connection() as connection:
            node = connection.execute(
                "SELECT id, heartbeat_token_hash, status, enabled FROM server_nodes WHERE code=?",
                (code,),
            ).fetchone()
            if not node or not node["heartbeat_token_hash"]:
                return jsonify({"error": "node_not_enrolled"}), 401
            supplied_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
            if not hmac.compare_digest(supplied_hash, node["heartbeat_token_hash"]):
                return jsonify({"error": "invalid_node_credentials"}), 401

            ensure_vpn_credentials_schema(connection)
            if node["status"] == "maintenance" or not node["enabled"]:
                rows = []
            else:
                rows = connection.execute("""
                    SELECT user_id FROM users
                    WHERE active=1 AND expires_at IS NOT NULL AND expires_at != ''
                """).fetchall()
            clients = []
            for row in rows:
                account = connection.execute(
                    "SELECT expires_at FROM users WHERE user_id=?", (row["user_id"],)
                ).fetchone()
                try:
                    expiry = datetime.fromisoformat(account["expires_at"].replace("Z", "+00:00"))
                    if expiry.tzinfo is None:
                        expiry = expiry.replace(tzinfo=timezone.utc)
                    expiry = expiry.astimezone(timezone.utc)
                except (TypeError, ValueError, AttributeError):
                    continue
                if expiry <= now:
                    connection.execute("UPDATE users SET active=0 WHERE user_id=?", (row["user_id"],))
                    continue
                client_uuid = get_or_create_client_uuid(connection, row["user_id"], now)
                clients.append({
                    "id": client_uuid,
                    "email": "frostvpn-user-" + str(row["user_id"]),
                    "flow": "xtls-rprx-vision",
                })
        return jsonify({
            "ok": True,
            "code": code,
            "generated_at": now_text,
            "clients": clients,
        }), 200

    @api.route("/internal/server/sync-status", methods=["POST", "OPTIONS"])
    def server_sync_status():
        if request.method == "OPTIONS":
            return ("", 204)
        body = request.get_json(silent=True) or {}
        code = body.get("code")
        token = request.headers.get("X-Frost-Node-Token", "")
        ok = body.get("ok")
        count = body.get("synced_clients", 0)
        error_text = body.get("error", "")
        version = body.get("agent_version", "")
        if (not isinstance(code, str) or not code or not isinstance(token, str) or not token
                or not isinstance(ok, bool) or type(count) is not int or not 0 <= count <= 100000
                or not isinstance(error_text, str) or not isinstance(version, str)):
            return jsonify({"error": "invalid_sync_report"}), 400
        with db_connection() as connection:
            node = connection.execute(
                "SELECT id, heartbeat_token_hash FROM server_nodes WHERE code=?", (code,)
            ).fetchone()
            if not node or not node["heartbeat_token_hash"]:
                return jsonify({"error": "node_not_enrolled"}), 401
            supplied_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
            if not hmac.compare_digest(supplied_hash, node["heartbeat_token_hash"]):
                return jsonify({"error": "invalid_node_credentials"}), 401
            now = datetime.now(timezone.utc).isoformat()
            safe_error = " ".join(error_text.split())[:300] if not ok else ""
            connection.execute("""
                INSERT INTO server_node_sync
                    (node_code,last_sync_at,last_sync_ok,synced_clients,last_error,agent_version,updated_at)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(node_code) DO UPDATE SET
                    last_sync_at=excluded.last_sync_at,
                    last_sync_ok=excluded.last_sync_ok,
                    synced_clients=excluded.synced_clients,
                    last_error=excluded.last_error,
                    agent_version=excluded.agent_version,
                    updated_at=excluded.updated_at
            """, (code, now, int(ok), count, safe_error, version[:32], now))
        return jsonify({"ok": True, "recorded_at": now}), 200

    @api.route("/internal/server/heartbeat", methods=["POST", "OPTIONS"])
    def server_heartbeat():
        if request.method == "OPTIONS":
            return ("", 204)
        body = request.get_json(silent=True) or {}
        code = body.get("code")
        token = request.headers.get("X-Frost-Node-Token", "")
        if not isinstance(code, str) or not code or not isinstance(token, str) or not token:
            return jsonify({"error": "missing_node_credentials"}), 401
        with db_connection() as connection:
            node = connection.execute(
                "SELECT id, heartbeat_token_hash, status FROM server_nodes WHERE code=?", (code,)
            ).fetchone()
            if not node or not node["heartbeat_token_hash"]:
                return jsonify({"error": "node_not_enrolled"}), 401
            supplied_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
            if not hmac.compare_digest(supplied_hash, node["heartbeat_token_hash"]):
                return jsonify({"error": "invalid_node_credentials"}), 401
            if node["status"] == "maintenance":
                return jsonify({"error": "node_in_maintenance"}), 409
            latency = body.get("latency_ms")
            if latency is not None and (not isinstance(latency, int) or isinstance(latency, bool) or not 0 <= latency <= 60000):
                return jsonify({"error": "invalid_latency"}), 400
            now = datetime.now(timezone.utc).isoformat()
            connection.execute(
                """UPDATE server_nodes SET status='online', last_seen_at=?, last_latency_ms=?, updated_at=? WHERE id=?""",
                (now, latency, now, node["id"]),
            )
        return jsonify({"ok": True, "code": code, "received_at": now}), 200

    # Public status is backed by persisted node records. A location is never
    # reported online until an actual node health integration is connected.
    # Public third-party node directory. These entries are never written to
    # server_nodes and are never treated as FrostVPN-owned infrastructure.
    public_nodes_cache = {"checked_at": 0, "data": None}
    public_subscription_url = "https://radarhub.top/v2ray.txt"
    public_country_map = [
        ("germany", "de", "Германия", "🇩🇪"), ("deutschland", "de", "Германия", "🇩🇪"),
        ("netherlands", "nl", "Нидерланды", "🇳🇱"), ("holland", "nl", "Нидерланды", "🇳🇱"),
        ("united kingdom", "gb", "Великобритания", "🇬🇧"), ("uk", "gb", "Великобритания", "🇬🇧"),
        ("france", "fr", "Франция", "🇫🇷"), ("italy", "it", "Италия", "🇮🇹"),
        ("poland", "pl", "Польша", "🇵🇱"), ("switzerland", "ch", "Швейцария", "🇨🇭"),
        ("belgium", "be", "Бельгия", "🇧🇪"), ("austria", "at", "Австрия", "🇦🇹"),
        ("lithuania", "lt", "Литва", "🇱🇹"), ("finland", "fi", "Финляндия", "🇫🇮"),
        ("sweden", "se", "Швеция", "🇸🇪"), ("norway", "no", "Норвегия", "🇳🇴"),
        ("united states", "us", "США", "🇺🇸"), ("usa", "us", "США", "🇺🇸"),
        ("canada", "ca", "Канада", "🇨🇦"), ("japan", "jp", "Япония", "🇯🇵"),
        ("singapore", "sg", "Сингапур", "🇸🇬"), ("spain", "es", "Испания", "🇪🇸"),
        ("czech", "cz", "Чехия", "🇨🇿"), ("romania", "ro", "Румыния", "🇷🇴"),
        ("ukraine", "ua", "Украина", "🇺🇦"), ("turkey", "tr", "Турция", "🇹🇷"),
        ("latvia", "lv", "Латвия", "🇱🇻"), ("estonia", "ee", "Эстония", "🇪🇪"),
        ("denmark", "dk", "Дания", "🇩🇰"), ("portugal", "pt", "Португалия", "🇵🇹"),
        ("ireland", "ie", "Ирландия", "🇮🇪"),
    ]

    def get_public_region_catalog():
        now = time.time()
        cached = public_nodes_cache["data"]
        if cached and now - public_nodes_cache["checked_at"] < 600:
            return cached

        try:
            request_headers = {"User-Agent": "FrostVPN-PublicCatalog/1.0"}
            remote_request = URLRequest(public_subscription_url, headers=request_headers)
            with urlopen(remote_request, timeout=8) as response:
                raw_text = response.read(512 * 1024).decode("utf-8", errors="replace")
        except Exception:
            if cached:
                return {**cached, "stale": True}
            raise

        countries = {}
        protocols = {}
        total = 0

        for raw_line in raw_text.splitlines():
            line = raw_line.strip().replace("\\://", "://")
            if not line or "://" not in line:
                continue

            scheme = line.split("://", 1)[0].lower()
            if scheme not in {"vmess", "vless", "ss", "shadowsocks", "hysteria2", "hy2", "trojan", "tuic"}:
                continue

            total += 1
            protocol_name = "Shadowsocks" if scheme in {"ss", "shadowsocks"} else (
                "Hysteria2" if scheme in {"hysteria2", "hy2"} else scheme.upper()
            )
            protocols[protocol_name] = protocols.get(protocol_name, 0) + 1

            label = unquote(line.split("#", 1)[1]) if "#" in line else ""
            if scheme == "vmess":
                try:
                    encoded = line.split("://", 1)[1].split("#", 1)[0]
                    encoded += "=" * (-len(encoded) % 4)
                    decoded = base64.b64decode(encoded).decode("utf-8", errors="replace")
                    config = json.loads(decoded)
                    label = str(config.get("ps") or config.get("name") or label)
                except Exception:
                    pass

            lowered_label = label.lower()
            matched = next((item for item in public_country_map if item[0] in lowered_label), None)
            if matched:
                _, code, country_name, flag = matched
                entry = countries.setdefault(code, {
                    "country_code": code, "name": country_name, "flag": flag,
                    "count": 0, "protocols": {}
                })
                entry["count"] += 1
                entry["protocols"][protocol_name] = entry["protocols"].get(protocol_name, 0) + 1

        result = {
            "status": "ok",
            "source": "RadarHub",
            "source_url": public_subscription_url,
            "total_nodes": total,
            "classified_nodes": sum(item["count"] for item in countries.values()),
            "protocols": protocols,
            "regions": sorted(countries.values(), key=lambda item: (-item["count"], item["name"])),
            "supported_clients": ["v2rayN", "v2rayNG", "Shadowrocket", "NekoBox", "Hiddify", "Karing", "sing-box"],
            "updated_at": int(now),
            "stale": False,
            "notice": "Сторонние публичные узлы RadarHub добавляются в выдаваемые подписки при доступности источника. Не принадлежат FrostVPN, не управляются и не проверяются FrostVPN."
        }
        public_nodes_cache["checked_at"] = now
        public_nodes_cache["data"] = result
        return result

    @api.route("/public-regions", methods=["GET", "OPTIONS"])
    def public_regions():
        if request.method == "OPTIONS":
            return ("", 204)
        try:
            return jsonify(get_public_region_catalog())
        except Exception:
            api.logger.exception("RadarHub public region catalog is unavailable")
            return jsonify({
                "status": "unavailable",
                "source": "RadarHub",
                "source_url": public_subscription_url,
                "message": "Источник временно недоступен. Попробуй обновить позже."
            }), 502

    @api.route("/servers/status", methods=["GET", "OPTIONS"])
    def servers_status():
        if request.method == "OPTIONS":
            return ("", 204)
        with db_connection() as connection:
            rows = connection.execute("""
                SELECT code, country_code, country_name, city, flag, region, kind,
                       heartbeat_token_hash, last_seen_at, last_latency_ms,
                       status, enabled, priority, updated_at
                FROM server_nodes
                WHERE enabled = 1
                ORDER BY priority ASC, id ASC
            """).fetchall()
        now_utc = datetime.now(timezone.utc)
        servers = [{
            "id": row["code"],
            "country_code": row["country_code"],
            "name": row["country_name"],
            "city": row["city"],
            "flag": row["flag"],
            "region": row["region"],
            "kind": row["kind"],
            "enabled": bool(row["enabled"]),
            "status": effective_node_status(row, now_utc),
            "latency_ms": row["last_latency_ms"],
            "last_seen_at": row["last_seen_at"] or None,
            "updated_at": row["updated_at"],
        } for row in rows]
        return jsonify({
            "status": "ok",
            "vpn_tunnel_connected": False,
            "automatic_failover": "not_available",
            "recommended_server": None,
            "summary": {
                "total": len(servers),
                "configured": sum(1 for item in servers if item["status"] != "not_configured"),
                "online": sum(1 for item in servers if item["status"] == "online"),
                "offline": sum(1 for item in servers if item["status"] == "offline"),
                "maintenance": sum(1 for item in servers if item["status"] == "maintenance"),
                "not_configured": sum(1 for item in servers if item["status"] == "not_configured"),
            },
            "servers": servers,
            "checked_at": int(time.time()),
        })

    @api.after_request
    def add_cors_headers(response):
        response.headers["Access-Control-Allow-Origin"] = (
            "https://antonikjl72010-coder.github.io"
        )
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Telegram-Init-Data, Cache-Control"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, DELETE, OPTIONS"
        response.headers["Vary"] = "Origin"
        return response

    @api.route("/webapp/profile", methods=["GET", "POST", "OPTIONS"])
    def webapp_profile():
        if request.method == "OPTIONS":
            return ("", 204)
        body = request.get_json(silent=True) or {}
        init_data = request.headers.get("X-Telegram-Init-Data", "") or body.get("initData", "")
        telegram_user = verify_telegram_init_data(init_data)
        if not telegram_user:
            return jsonify({"error": "invalid_telegram_auth"}), 401

        user_id = telegram_user["id"]
        now = datetime.now(timezone.utc).isoformat()
        with db_connection() as connection:
            connection.execute("""
                INSERT INTO telegram_profiles (user_id, username, first_name, last_name, photo_url, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username=excluded.username,
                    first_name=excluded.first_name,
                    last_name=excluded.last_name,
                    photo_url=COALESCE(excluded.photo_url, telegram_profiles.photo_url),
                    updated_at=excluded.updated_at
            """, (user_id, telegram_user.get("username"), telegram_user.get("first_name"),
                  telegram_user.get("last_name"), telegram_user.get("photo_url"), now))
            if request.method == "POST":
                display_name = body.get("displayName", "")
                if not isinstance(display_name, str):
                    return jsonify({"error": "invalid_display_name"}), 400
                display_name = " ".join(display_name.split())[:24]
                incoming = body.get("preferences", {})
                if not isinstance(incoming, dict):
                    return jsonify({"error": "invalid_preferences"}), 400
                allowed = {
                    "accent": {"blue", "green", "purple", "rose"},
                    "density": {"comfortable", "compact"},
                }
                clean = {}
                for key, choices in allowed.items():
                    value = incoming.get(key)
                    if value in choices:
                        clean[key] = value
                if isinstance(incoming.get("reducedMotion"), bool):
                    clean["reducedMotion"] = incoming["reducedMotion"]
                valid_favorites = {"profile", "subscription", "servers", "payments", "activity",
                                   "notifications", "support", "intelligence", "command", "whatsnew"}
                favorites = incoming.get("favorites")
                if isinstance(favorites, list):
                    clean["favorites"] = list(dict.fromkeys(
                        item for item in favorites if isinstance(item, str) and item in valid_favorites
                    ))[:6]
                connection.execute("""
                    UPDATE telegram_profiles
                    SET display_name=?, preferences_json=?, updated_at=?
                    WHERE user_id=?
                """, (display_name or None, json.dumps(clean, ensure_ascii=False), now, user_id))
            row = connection.execute("""
                SELECT user_id, username, first_name, last_name, photo_url,
                       display_name, preferences_json, updated_at
                FROM telegram_profiles WHERE user_id=?
            """, (user_id,)).fetchone()

        try:
            preferences = json.loads(row["preferences_json"] or "{}")
        except (TypeError, ValueError):
            preferences = {}
        return jsonify({
            "ok": True,
            "profile": {
                "id": row["user_id"],
                "username": row["username"],
                "first_name": row["first_name"],
                "last_name": row["last_name"],
                "photo_url": row["photo_url"],
                "display_name": row["display_name"] or "",
                "preferences": preferences,
                "updated_at": row["updated_at"],
            },
        }), 200

    @api.route("/webapp/vpn/profile", methods=["POST", "OPTIONS"])
    def webapp_vpn_profile():
        if request.method == "OPTIONS":
            return ("", 204)
        body = request.get_json(silent=True) or {}
        user = verify_telegram_init_data(body.get("initData", ""))
        if user is None:
            return jsonify({"error": "invalid_or_expired_init_data"}), 401
        from xray_adapter import issue_user_vless_uri, VlessProvisioningError
        now = datetime.now(timezone.utc)
        with db_connection() as connection:
            account = connection.execute(
                "SELECT active, plan, expires_at FROM users WHERE user_id=?",
                (user["id"],),
            ).fetchone()
            if not account or not account["active"]:
                return jsonify({"error": "subscription_inactive"}), 403
            try:
                expiry = datetime.fromisoformat((account["expires_at"] or "").replace("Z", "+00:00"))
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                if expiry <= now:
                    connection.execute("UPDATE users SET active=0 WHERE user_id=?", (user["id"],))
                    return jsonify({"error": "subscription_expired"}), 403
            except (TypeError, ValueError):
                return jsonify({"error": "subscription_expiry_invalid"}), 409

            nodes = connection.execute("""
                SELECT code, host, port, reality_public_key AS public_key,
                       reality_sni AS sni, reality_short_id AS short_id,
                       status, enabled
                FROM server_nodes
                WHERE enabled=1 AND status='online'
                  AND host != '' AND port IS NOT NULL
                  AND reality_public_key != '' AND reality_sni != '' AND reality_short_id != ''
                ORDER BY priority ASC, id ASC
            """).fetchall()
            if not nodes:
                return jsonify({"error": "no_configured_online_nodes",
                                "message": "Сейчас нет настроенного VPN-сервера."}), 503
            profiles = []
            for node in nodes:
                try:
                    uri = issue_user_vless_uri(connection, user["id"], dict(node), now)
                except VlessProvisioningError as exc:
                    return jsonify({"error": str(exc)}), 409
                profiles.append({"server": node["code"], "uri": uri})
        return jsonify({
            "ok": True,
            "plan": account["plan"] or "free",
            "expires_at": account["expires_at"],
            "profiles": profiles,
            "mode": "vless_reality",
        }), 200

    @api.route("/changelog", methods=["GET", "OPTIONS"])
    def public_changelog():
        if request.method == "OPTIONS":
            return ("", 204)
        return jsonify({
            "status": "ok",
            "version": APP_VERSION,
            "entries": get_changelog(),
        }), 200

    @api.route("/health", methods=["GET", "OPTIONS"])
    def health():
        if request.method == "OPTIONS":
            return ("", 204)

        database_status = "online"
        try:
            with db_connection() as connection:
                connection.execute("SELECT 1").fetchone()
        except Exception:
            database_status = "offline"

        overall_status = "ok" if database_status == "online" else "degraded"
        payload = {
            "status": overall_status,
            "service": "FrostVPN API",
            "version": APP_VERSION,
            "mode": "demo",
            "checks": {
                "api": "online",
                "database": database_status,
                "telegram_bot": "configured" if BOT_TOKEN else "not_configured",
                "vpn_server": "not_connected",
            },
            "vpn_server": "not_connected",
        }
        return jsonify(payload), 200 if overall_status == "ok" else 503

    def admin_authorized():
        """Check the admin token without exposing it in responses."""
        configured_token = os.getenv("FROST_ADMIN_TOKEN", "")
        supplied = request.headers.get("Authorization", "")
        if not configured_token or not supplied.startswith("Bearer "):
            return False
        return hmac.compare_digest(
            supplied[7:].strip(),
            configured_token,
        )

    @api.route("/admin/summary", methods=["GET", "OPTIONS"])
    def admin_summary():
        if request.method == "OPTIONS":
            return ("", 204)
        if not os.getenv("FROST_ADMIN_TOKEN"):
            return jsonify({"error": "admin_not_configured"}), 503
        if not admin_authorized():
            return jsonify({"error": "unauthorized"}), 401

        with db_connection() as connection:
            total = connection.execute(
                "SELECT COUNT(*) AS n FROM users"
            ).fetchone()["n"]
            active = connection.execute(
                "SELECT COUNT(*) AS n FROM users WHERE active = 1"
            ).fetchone()["n"]

        return jsonify({
            "total_users": total,
            "active_test_subscriptions": active,
            "inactive_test_subscriptions": total - active,
            "vpn_server": "not_connected",
            "mode": "read_only_test_admin",
        }), 200

    @api.route("/admin/users", methods=["GET", "OPTIONS"])
    def admin_users():
        if request.method == "OPTIONS":
            return ("", 204)
        if not os.getenv("FROST_ADMIN_TOKEN"):
            return jsonify({"error": "admin_not_configured"}), 503
        if not admin_authorized():
            return jsonify({"error": "unauthorized"}), 401

        try:
            limit = min(max(int(request.args.get("limit", "50")), 1), 100)
            offset = max(int(request.args.get("offset", "0")), 0)
        except ValueError:
            return jsonify({"error": "invalid_pagination"}), 400

        query = request.args.get("q", "").strip()
        with db_connection() as connection:
            if query.isdigit():
                rows = connection.execute(
                    """
                    SELECT user_id, active, plan, started_at, expires_at
                    FROM users WHERE CAST(user_id AS TEXT) LIKE ?
                    ORDER BY started_at DESC, user_id DESC LIMIT ? OFFSET ?
                    """,
                    (f"%{query}%", limit, offset),
                ).fetchall()
                total = connection.execute(
                    "SELECT COUNT(*) AS n FROM users WHERE CAST(user_id AS TEXT) LIKE ?",
                    (f"%{query}%",),
                ).fetchone()["n"]
            else:
                rows = connection.execute(
                    """
                    SELECT user_id, active, plan, started_at, expires_at
                    FROM users ORDER BY started_at DESC, user_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (limit, offset),
                ).fetchall()
                total = connection.execute(
                    "SELECT COUNT(*) AS n FROM users"
                ).fetchone()["n"]

        return jsonify({
            "users": [
                {
                    "user_id": row["user_id"],
                    "active": bool(row["active"]),
                    "plan": row["plan"] or "free",
                    "started_at": row["started_at"],
                    "expires_at": row["expires_at"],
                    "record_type": "test",
                }
                for row in rows
            ],
            "total": total,
            "limit": limit,
            "offset": offset,
        }), 200

    @api.route("/admin/users/<int:user_id>", methods=["GET", "OPTIONS"])
    def admin_user_detail(user_id):
        if request.method == "OPTIONS":
            return ("", 204)
        if not os.getenv("FROST_ADMIN_TOKEN"):
            return jsonify({"error": "admin_not_configured"}), 503
        if not admin_authorized():
            return jsonify({"error": "unauthorized"}), 401

        with db_connection() as connection:
            row = connection.execute(
                """
                SELECT user_id, active, plan, started_at, expires_at,
                       quota_gb, used_bytes
                FROM users WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
        if row is None:
            return jsonify({"error": "user_not_found"}), 404

        return jsonify({
            "user": {
                "user_id": row["user_id"],
                "active": bool(row["active"]),
                "plan": row["plan"] or "free",
                "started_at": row["started_at"],
                "expires_at": row["expires_at"],
                "quota_gb": int(row["quota_gb"] or 0),
                "used_bytes": int(row["used_bytes"] or 0),
                "record_type": "test",
            }
        }), 200

    @api.route("/admin/users/<int:user_id>/subscription", methods=["POST", "OPTIONS"])
    def admin_update_test_subscription(user_id):
        if request.method == "OPTIONS":
            return ("", 204)
        if not os.getenv("FROST_ADMIN_TOKEN"):
            return jsonify({"error": "admin_not_configured"}), 503
        if not admin_authorized():
            return jsonify({"error": "unauthorized"}), 401

        body = request.get_json(silent=True) or {}
        action = body.get("action")
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()

        with db_connection() as connection:
            row = connection.execute(
                "SELECT active, expires_at FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if row is None:
                return jsonify({"error": "user_not_found"}), 404

            old_state = {
                "active": bool(row["active"]),
                "expires_at": row["expires_at"],
            }

            if action == "activate":
                connection.execute(
                    "UPDATE users SET active = 1 WHERE user_id = ?",
                    (user_id,),
                )
                details = {"before": old_state, "after": {"active": True}}
            elif action == "deactivate":
                connection.execute(
                    "UPDATE users SET active = 0 WHERE user_id = ?",
                    (user_id,),
                )
                details = {"before": old_state, "after": {"active": False}}
            elif action == "set_plan":
                code = str(body.get("plan", "")).strip().lower()
                plan = connection.execute(
                    "SELECT code, duration_days, quota_gb FROM subscription_plans WHERE code=? AND active=1",
                    (code,),
                ).fetchone()
                if plan is None:
                    return jsonify({"error": "plan_not_found_or_inactive"}), 404
                try:
                    days = int(body.get("days", plan["duration_days"]))
                    quota = int(body.get("quota_gb", plan["quota_gb"]))
                except (TypeError, ValueError, OverflowError):
                    return jsonify({"error": "invalid_subscription_settings"}), 400
                if not 1 <= days <= 365 or not 1 <= quota <= 10000:
                    return jsonify({"error": "subscription_settings_out_of_range"}), 400
                expiry = (now + timedelta(days=days)).isoformat()
                connection.execute(
                    "UPDATE users SET active=1, plan=?, started_at=?, expires_at=?, quota_gb=?, used_bytes=0, bonus_gb=0, bonus_month=? WHERE user_id=?",
                    (code, now.isoformat(), expiry, quota, now.strftime("%Y-%m"), user_id),
                )
                details = {
                    "before": old_state,
                    "after": {"active": True, "plan": code, "expires_at": expiry, "quota_gb": quota},
                    "days_added": days,
                }
            elif action == "extend_days":
                try:
                    days = int(body.get("days", 0))
                except (TypeError, ValueError):
                    return jsonify({"error": "invalid_days"}), 400
                if days < 1 or days > 365:
                    return jsonify({"error": "days_out_of_range"}), 400
                base = now
                if row["expires_at"]:
                    try:
                        current_expiry = datetime.fromisoformat(row["expires_at"])
                        if current_expiry.tzinfo is None:
                            current_expiry = current_expiry.replace(tzinfo=timezone.utc)
                        if current_expiry > base:
                            base = current_expiry
                    except ValueError:
                        return jsonify({"error": "invalid_existing_expiry"}), 409
                new_expiry = (base + timedelta(days=days)).isoformat()
                connection.execute(
                    """
                    UPDATE users SET active = 1, expires_at = ?,
                        plan = CASE WHEN plan = 'free' THEN 'trial' ELSE plan END
                    WHERE user_id = ?
                    """,
                    (new_expiry, user_id),
                )
                details = {
                    "before": old_state,
                    "after": {"active": True, "expires_at": new_expiry},
                    "days_added": days,
                }
            else:
                return jsonify({"error": "unknown_action"}), 400

            connection.execute(
                """
                INSERT INTO admin_audit (action, user_id, details, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (action, user_id, json.dumps(details, ensure_ascii=False), now_text),
            )
            legacy_event = {
                "activate": ("Тестовая запись активирована", "Администратор активировал тестовую запись FrostVPN. VPN-доступ не предоставляется."),
                "deactivate": ("Тестовая запись отключена", "Администратор отключил тестовую запись FrostVPN."),
                "set_plan": ("Тестовый тариф обновлён", "Администратор назначил тестовый тариф. Реальная оплата и VPN-доступ не предоставляются."),
                "extend_days": ("Срок тестовой записи продлён", f"Администратор продлил тестовую запись на {details.get('days_added', 0)} дн."),
            }.get(action)
            if legacy_event:
                queue_user_notification(connection, user_id, "subscription", legacy_event[0], legacy_event[1], now_text)

            updated = connection.execute(
                "SELECT active, plan, started_at, expires_at FROM users WHERE user_id = ?",
                (user_id,),
            ).fetchone()

        return jsonify({
            "ok": True,
            "user": {
                "user_id": user_id,
                "active": bool(updated["active"]),
                "plan": updated["plan"] or "free",
                "started_at": updated["started_at"],
                "expires_at": updated["expires_at"],
            },
        }), 200

    @api.route("/admin/audit", methods=["GET", "OPTIONS"])
    def admin_audit():
        if request.method == "OPTIONS":
            return ("", 204)
        if not os.getenv("FROST_ADMIN_TOKEN"):
            return jsonify({"error": "admin_not_configured"}), 503
        if not admin_authorized():
            return jsonify({"error": "unauthorized"}), 401

        with db_connection() as connection:
            rows = connection.execute(
                """
                SELECT id, action, user_id, details, created_at
                FROM admin_audit ORDER BY id DESC LIMIT 100
                """
            ).fetchall()
        return jsonify({
            "events": [
                {
                    "id": row["id"],
                    "action": row["action"],
                    "user_id": row["user_id"],
                    "details": json.loads(row["details"]),
                    "created_at": row["created_at"],
                }
                for row in rows
            ]
        }), 200

    @api.route("/webapp/notifications", methods=["GET", "POST", "OPTIONS"])
    def webapp_notifications():
        if request.method == "OPTIONS":
            return ("", 204)

        body = request.get_json(silent=True) or {}
        init_data = (
            body.get("initData", "") if request.method == "POST"
            else request.args.get("initData", "")
        )
        user = verify_telegram_init_data(init_data)
        if user is None:
            return jsonify({"error": "invalid_or_expired_init_data"}), 401

        user_id = user["id"]
        now_text = datetime.now(timezone.utc).isoformat()

        with db_connection() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO notification_preferences
                    (user_id, telegram_enabled, app_enabled, updated_at)
                VALUES (?, 1, 1, ?)
                """,
                (user_id, now_text),
            )

            if request.method == "POST":
                action = str(body.get("action", "preferences")).strip().lower()
                if action == "mark_read":
                    try:
                        notification_id = int(body.get("notification_id", 0))
                    except (TypeError, ValueError):
                        return jsonify({"error": "invalid_notification_id"}), 400
                    if notification_id <= 0:
                        return jsonify({"error": "invalid_notification_id"}), 400
                    connection.execute(
                        """
                        UPDATE notifications SET read_at = ?
                        WHERE id = ? AND user_id = ? AND read_at IS NULL
                        """,
                        (now_text, notification_id, user_id),
                    )
                elif action == "mark_all_read":
                    connection.execute(
                        """
                        UPDATE notifications SET read_at = ?
                        WHERE user_id = ? AND read_at IS NULL
                        """,
                        (now_text, user_id),
                    )
                elif action == "preferences":
                    preferences = body.get("preferences")
                    if not isinstance(preferences, dict):
                        return jsonify({"error": "invalid_preferences"}), 400
                    telegram_enabled = preferences.get("telegram")
                    app_enabled = preferences.get("app")
                    if not isinstance(telegram_enabled, bool) or not isinstance(app_enabled, bool):
                        return jsonify({"error": "preferences_must_be_boolean"}), 400
                    connection.execute(
                        """
                        UPDATE notification_preferences
                        SET telegram_enabled = ?, app_enabled = ?, updated_at = ?
                        WHERE user_id = ?
                        """,
                        (int(telegram_enabled), int(app_enabled), now_text, user_id),
                    )
                else:
                    return jsonify({"error": "unknown_action"}), 400

            pref = connection.execute(
                """
                SELECT telegram_enabled, app_enabled
                FROM notification_preferences WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            rows = connection.execute(
                """
                SELECT id, category, title, message, created_at, read_at
                FROM notifications WHERE user_id = ?
                ORDER BY id DESC LIMIT 50
                """,
                (user_id,),
            ).fetchall()
            unread_count = connection.execute(
                "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND read_at IS NULL",
                (user_id,),
            ).fetchone()[0]

        return jsonify({
            "preferences": {
                "telegram": bool(pref["telegram_enabled"]),
                "app": bool(pref["app_enabled"]),
            },
            "notifications": [
                {
                    "id": row["id"],
                    "category": row["category"],
                    "title": row["title"],
                    "message": row["message"],
                    "created_at": row["created_at"],
                    "read": bool(row["read_at"]),
                }
                for row in rows
            ],
            "unread_count": unread_count,
            "mode": "notification_center_ready_events_pending",
        }), 200

    @api.route("/webapp/me", methods=["POST", "OPTIONS"])
    def webapp_me():
        if request.method == "OPTIONS":
            return ("", 204)

        body = request.get_json(silent=True) or {}
        user = verify_telegram_init_data(body.get("initData", ""))
        if user is None:
            return jsonify({"error": "invalid_or_expired_init_data"}), 401

        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        with db_connection() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS frost_accounts (
                    user_id INTEGER PRIMARY KEY,
                    frost_id TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS frost_user_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    event_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                )
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS idx_frost_user_events
                ON frost_user_events(user_id, id DESC)
            """)
            account = connection.execute(
                "SELECT frost_id, created_at FROM frost_accounts WHERE user_id=?",
                (user["id"],),
            ).fetchone()
            if account is None:
                frost_id = "FROST-" + secrets.token_hex(4).upper()
                connection.execute("""
                    INSERT INTO frost_accounts(user_id, frost_id, created_at, last_seen_at)
                    VALUES (?, ?, ?, ?)
                """, (user["id"], frost_id, now_text, now_text))
                connection.execute("""
                    INSERT INTO frost_user_events(user_id,event_type,title,description,created_at)
                    VALUES(?,?,?,?,?)
                """, (user["id"], "account_created", "Аккаунт Frost создан",
                      "Для аккаунта создан персональный Frost ID.", now_text))
                account = {"frost_id": frost_id, "created_at": now_text}
            else:
                connection.execute(
                    "UPDATE frost_accounts SET last_seen_at=? WHERE user_id=?",
                    (now_text, user["id"]),
                )
                last_event = connection.execute("""
                    SELECT created_at FROM frost_user_events
                    WHERE user_id=? AND event_type='profile_visit'
                    ORDER BY id DESC LIMIT 1
                """, (user["id"],)).fetchone()
                last_visit = None
                if last_event:
                    last_visit = datetime.fromisoformat(last_event["created_at"])
                    if last_visit.tzinfo is None:
                        last_visit = last_visit.replace(tzinfo=timezone.utc)
                if last_visit is None or now - last_visit >= timedelta(hours=24):
                    connection.execute("""
                        INSERT INTO frost_user_events(user_id,event_type,title,description,created_at)
                        VALUES(?,?,?,?,?)
                    """, (user["id"], "profile_visit", "Вход в FrostVPN",
                          "Профиль синхронизирован с Telegram.", now_text))
            payment_count = connection.execute(
                "SELECT COUNT(*) FROM test_payments WHERE user_id=?", (user["id"],)
            ).fetchone()[0]
            ensure_support_message_schema(connection)
            support_count = connection.execute(
                "SELECT COUNT(*) FROM support_tickets WHERE user_id=?", (user["id"],)
            ).fetchone()[0]
            community = connection.execute(
                "SELECT points FROM community_users WHERE user_id=?", (user["id"],)
            ).fetchone()
            points = int(community["points"] or 0) if community else 0
            referrals = connection.execute(
                "SELECT COUNT(*) FROM community_users WHERE referrer=?", (user["id"],)
            ).fetchone()[0]
            created_at = datetime.fromisoformat(account["created_at"])
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            account_age_days = max(1, (now.date() - created_at.date()).days + 1)
            recent_events = connection.execute("""
                SELECT event_type, title, description, created_at
                FROM frost_user_events WHERE user_id=?
                ORDER BY id DESC LIMIT 20
            """, (user["id"],)).fetchall()

        with db_connection() as connection:
            row = connection.execute(
                """
                SELECT u.active, u.plan, u.expires_at, u.quota_gb, u.used_bytes,
                       u.bonus_gb, u.bonus_month, p.title AS plan_title
                FROM users u
                LEFT JOIN subscription_plans p ON p.code = u.plan
                WHERE u.user_id = ?
                """,
                (user["id"],),
            ).fetchone()

        if row is None:
            active = False
            plan = "free"
            expires_at = None
            quota_gb = 30
            used_bytes = 0
        else:
            active = bool(row["active"])
            plan = row["plan"] or "free"
            expires_at = row["expires_at"]
            if expires_at:
                expiry = datetime.fromisoformat(expires_at)
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                if expiry <= datetime.now(timezone.utc):
                    active = False
            current_month = datetime.now(timezone.utc).strftime("%Y-%m")
            bonus_gb = int(row["bonus_gb"] or 0)
            if row["bonus_month"] != current_month:
                bonus_gb = 0
                with db_connection() as connection:
                    connection.execute(
                        "UPDATE users SET bonus_gb = 0, bonus_month = ? WHERE user_id = ?",
                        (current_month, user["id"]),
                    )
            quota_gb = int(row["quota_gb"] or 30) + bonus_gb
            used_bytes = int(row["used_bytes"] or 0)

        used_gb = round(used_bytes / (1024 ** 3), 2)
        remaining_gb = max(0, round(quota_gb - used_gb, 2))

        return jsonify({
            "user": {
                "id": user["id"],
                "first_name": user.get("first_name", ""),
                "username": user.get("username"),
            },
            "active": active,
            "subscription": {
                "active": active,
                "plan": plan,
                "plan_title": (row["plan_title"] if row is not None else None),
                "expires_at": expires_at,
                "quota_gb": quota_gb,
                "used_gb": used_gb,
                "remaining_gb": remaining_gb,
                "traffic_reset_rule": "30-го числа каждого месяца",
            },
            "vpn_server": "not_connected",
            "profile": {
                "frost_id": account["frost_id"],
                "created_at": account["created_at"],
                "account_age_days": account_age_days,
                "stats": {
                    "demo_orders": int(payment_count),
                    "support_tickets": int(support_count),
                    "community_points": points,
                    "referrals": int(referrals),
                },
                "events": [dict(event) for event in recent_events],
            },
        }), 200


    @api.route("/webapp/plans", methods=["GET", "OPTIONS"])
    def webapp_public_plans():
        if request.method == "OPTIONS":
            return ("", 204)
        with db_connection() as connection:
            rows = connection.execute("""
                SELECT code, title, price_rub, price_stars, duration_days, quota_gb
                FROM subscription_plans WHERE active = 1 ORDER BY price_stars
            """).fetchall()
        return jsonify({"plans": [dict(row) for row in rows],
                        "payment_mode": "test_only"}), 200

    @api.route("/webapp/plans/test-activate", methods=["POST", "OPTIONS"])
    def webapp_test_activate_plan():
        if request.method == "OPTIONS":
            return ("", 204)
        body = request.get_json(silent=True) or {}
        user = verify_telegram_init_data(body.get("initData", ""))
        if user is None:
            return jsonify({"error": "invalid_or_expired_init_data"}), 401

        code = str(body.get("code", "")).strip().lower()
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        with db_connection() as connection:
            plan = connection.execute("""
                SELECT code, title, duration_days, quota_gb
                FROM subscription_plans
                WHERE code = ? AND active = 1
            """, (code,)).fetchone()
            if plan is None:
                return jsonify({"error": "plan_not_found_or_inactive"}), 404

            existing = connection.execute(
                "SELECT active, plan, expires_at FROM users WHERE user_id = ?",
                (user["id"],),
            ).fetchone()
            if existing and existing["active"] and existing["expires_at"]:
                try:
                    current_expiry = datetime.fromisoformat(existing["expires_at"])
                    if current_expiry.tzinfo is None:
                        current_expiry = current_expiry.replace(tzinfo=timezone.utc)
                    # Prevent duplicate activation of the same active test plan.
                    # Switching to a different catalogue plan remains available for testing.
                    if current_expiry > now and existing["plan"] == code:
                        return jsonify({"error": "subscription_already_active"}), 409
                except ValueError:
                    return jsonify({"error": "subscription_expiry_invalid"}), 409

            expires_at = (now + timedelta(days=int(plan["duration_days"]))).isoformat()
            connection.execute("""
                INSERT INTO users
                    (user_id, active, plan, started_at, expires_at, quota_gb, used_bytes, bonus_gb, bonus_month)
                VALUES (?, 1, ?, ?, ?, ?, 0, 0, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    active=1, plan=excluded.plan, started_at=excluded.started_at,
                    expires_at=excluded.expires_at, quota_gb=excluded.quota_gb,
                    used_bytes=0, bonus_gb=0, bonus_month=excluded.bonus_month
            """, (user["id"], plan["code"], now_text, expires_at,
                  int(plan["quota_gb"]), now.strftime("%Y-%m")))

        return jsonify({
            "ok": True,
            "mode": "test",
            "plan": {
                "code": plan["code"],
                "title": plan["title"],
                "duration_days": int(plan["duration_days"]),
                "quota_gb": int(plan["quota_gb"]),
            },
            "expires_at": expires_at,
            "payment": "not_charged",
            "vpn_server": "not_connected",
        }), 200

    @api.route("/webapp/plans/custom/test-activate", methods=["POST", "OPTIONS"])
    def webapp_test_activate_custom_plan():
        if request.method == "OPTIONS":
            return ("", 204)
        body = request.get_json(silent=True) or {}
        user = verify_telegram_init_data(body.get("initData", ""))
        if user is None:
            return jsonify({"error": "invalid_or_expired_init_data"}), 401

        try:
            raw_quota = body.get("quota_gb")
            raw_duration = body.get("duration_days")
            if isinstance(raw_quota, bool) or isinstance(raw_duration, bool):
                raise ValueError("boolean_not_allowed")
            quota_gb = int(raw_quota)
            duration_days = int(raw_duration)
            if str(raw_quota).strip() != str(quota_gb) or str(raw_duration).strip() != str(duration_days):
                raise ValueError("whole_numbers_required")
        except (TypeError, ValueError):
            return jsonify({"error": "quota_and_duration_must_be_integers"}), 400

        if not 5 <= quota_gb <= 1000:
            return jsonify({"error": "quota_out_of_range_5_to_1000"}), 400
        if not 7 <= duration_days <= 365:
            return jsonify({"error": "duration_out_of_range_7_to_365"}), 400

        code = f"custom_{quota_gb}_{duration_days}"
        title = f"Frost CUSTOM · {quota_gb} ГБ / {duration_days} дней"
        calculated_price = round(quota_gb * duration_days * 0.10, 2)
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        expires_at = (now + timedelta(days=duration_days)).isoformat()

        with db_connection() as connection:
            existing = connection.execute(
                "SELECT active, plan, expires_at FROM users WHERE user_id = ?",
                (user["id"],),
            ).fetchone()
            if existing and existing["active"] and existing["expires_at"]:
                try:
                    current_expiry = datetime.fromisoformat(existing["expires_at"])
                    if current_expiry.tzinfo is None:
                        current_expiry = current_expiry.replace(tzinfo=timezone.utc)
                    if current_expiry > now and existing["plan"] == code:
                        return jsonify({"error": "subscription_already_active"}), 409
                except ValueError:
                    return jsonify({"error": "subscription_expiry_invalid"}), 409

            connection.execute("""
                INSERT INTO subscription_plans
                    (code, title, price_rub, duration_days, quota_gb, active, updated_at)
                VALUES (?, ?, 0, ?, ?, 0, ?)
                ON CONFLICT(code) DO UPDATE SET
                    title=excluded.title, duration_days=excluded.duration_days,
                    quota_gb=excluded.quota_gb, active=0, updated_at=excluded.updated_at
            """, (code, title, duration_days, quota_gb, now_text))
            connection.execute("""
                INSERT INTO users
                    (user_id, active, plan, started_at, expires_at, quota_gb, used_bytes, bonus_gb, bonus_month)
                VALUES (?, 1, ?, ?, ?, ?, 0, 0, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    active=1, plan=excluded.plan, started_at=excluded.started_at,
                    expires_at=excluded.expires_at, quota_gb=excluded.quota_gb,
                    used_bytes=0, bonus_gb=0, bonus_month=excluded.bonus_month
            """, (user["id"], code, now_text, expires_at,
                  quota_gb, now.strftime("%Y-%m")))

        return jsonify({
            "ok": True,
            "mode": "test",
            "plan": {
                "code": code,
                "title": title,
                "duration_days": duration_days,
                "quota_gb": quota_gb,
                "calculated_price_rub": calculated_price,
            },
            "expires_at": expires_at,
            "payment": "not_charged",
            "vpn_server": "not_connected",
        }), 200


    # V5 support and presence. Presence means recent Mini App activity, not Telegram online status.
    @api.route("/webapp/support", methods=["POST", "OPTIONS"])
    def support_create():
        if request.method == "OPTIONS":
            return ("", 204)
        user = verify_telegram_init_data((request.get_json(silent=True) or {}).get("initData", ""))
        if not user:
            return jsonify(error="invalid_or_expired_init_data"), 401
        body = request.get_json(silent=True) or {}
        action = str(body.get("action", "")).strip()

        if action == "list":
            with db_connection() as c:
                ensure_support_message_schema(c)
                rows = c.execute(
                    "SELECT id, message, created_at, reply, replied_at, status FROM support_tickets WHERE user_id=? ORDER BY id DESC LIMIT 30",
                    (user["id"],),
                ).fetchall()
                tickets = []
                for row in rows:
                    item = dict(row)
                    item["messages"] = [
                        dict(message) for message in c.execute(
                            "SELECT sender_type, sender_id, message, created_at FROM support_ticket_messages WHERE ticket_id=? ORDER BY id",
                            (row["id"],),
                        ).fetchall()
                    ]
                    tickets.append(item)
            return jsonify(tickets=tickets)

        if action == "reply":
            try:
                ticket = int(body.get("ticket", 0))
            except (TypeError, ValueError):
                return jsonify(error="invalid_ticket"), 400
            answer = str(body.get("message", "")).strip()
            if not 1 <= len(answer) <= 1500:
                return jsonify(error="message_length"), 400
            now = datetime.now(timezone.utc).isoformat()
            with db_connection() as c:
                ensure_support_message_schema(c)
                row = c.execute(
                    "SELECT id, status FROM support_tickets WHERE id=? AND user_id=?",
                    (ticket, user["id"]),
                ).fetchone()
                if not row:
                    return jsonify(error="ticket_not_found"), 404
                if row["status"] == "closed":
                    return jsonify(error="ticket_closed"), 409
                c.execute(
                    "INSERT INTO support_ticket_messages(ticket_id,sender_type,sender_id,message,created_at) VALUES(?,'user',?,?,?)",
                    (ticket, user["id"], answer, now),
                )
                c.execute("UPDATE support_tickets SET status='in_progress' WHERE id=?", (ticket,))
            destination = os.getenv("FROST_SUPPORT_CHAT_ID") or os.getenv("FROST_OWNER_ID")
            if destination:
                try:
                    payload = {
                        "chat_id": destination,
                        "text": f"❄️ FrostVPN · Ответ пользователя в тикете #{ticket}\n\n👤 ID: {user['id']}\n💬 {answer}",
                    }
                    req = URLRequest(
                        "https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage",
                        data=json.dumps(payload).encode(),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urlopen(req, timeout=12) as response:
                        if not json.loads(response.read()).get("ok"):
                            raise RuntimeError("delivery")
                except Exception:
                    return jsonify(error="delivery_failed"), 502
            return jsonify(ok=True, ticket=ticket)

        message = str(body.get("message", "")).strip()
        if not 5 <= len(message) <= 1500:
            return jsonify(error="message_length"), 400
        destination = os.getenv("FROST_SUPPORT_CHAT_ID") or os.getenv("FROST_OWNER_ID")
        if not destination or not BOT_TOKEN:
            return jsonify(error="support_not_configured"), 503
        now = datetime.now(timezone.utc).isoformat()
        with db_connection() as c:
            ensure_support_message_schema(c)
            recent = c.execute(
                "SELECT COUNT(*) FROM support_tickets WHERE user_id=? AND created_at>?",
                (user["id"], (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()),
            ).fetchone()[0]
            if recent >= 3:
                return jsonify(error="rate_limited"), 429
            ticket = c.execute(
                "INSERT INTO support_tickets(user_id,message,created_at) VALUES(?,?,?)",
                (user["id"], message, now),
            ).lastrowid
            c.execute("""
                INSERT INTO frost_user_events(user_id,event_type,title,description,created_at)
                VALUES(?,?,?,?,?)
            """, (user["id"], "support_ticket", "Создано обращение в поддержку",
                  f"Номер обращения #{ticket}.", now))
            c.execute(
                "INSERT INTO support_ticket_messages(ticket_id,sender_type,sender_id,message,created_at) VALUES(?,'user',?,?,?)",
                (ticket, user["id"], message, now),
            )
        try:
            payload = {
                "chat_id": destination,
                "text": f"❄️ FROSTVPN  /  ЦЕНТР ПОДДЕРЖКИ\n╭━━━━━━━━━━━━━━━━━━╮\n   🆕  НОВАЯ ЗАЯВКА  #{ticket}\n╰━━━━━━━━━━━━━━━━━━╯\n\n👤  Пользователь: {user['id']}\n\n💬  Сообщение:\n{message}\n\n🟠  Статус: ожидает администратора\n🔔  Требуется ответ команды",
            }
            req = URLRequest(
                "https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=12) as response:
                if not json.loads(response.read()).get("ok"):
                    raise RuntimeError("delivery")
        except Exception:
            return jsonify(error="delivery_failed", ticket=ticket), 502
        return jsonify(ok=True, ticket=ticket)


    @api.route("/webapp/presence", methods=["POST", "OPTIONS"])
    def presence():
        if request.method == "OPTIONS":
            return ("", 204)
        user = verify_telegram_init_data((request.get_json(silent=True) or {}).get("initData", ""))
        if not user:
            return jsonify(error="invalid_or_expired_init_data"), 401
        now = datetime.now(timezone.utc)
        with db_connection() as c:
            c.execute("CREATE TABLE IF NOT EXISTS app_presence (user_id INTEGER PRIMARY KEY, seen_at TEXT NOT NULL)")
            c.execute("INSERT INTO app_presence VALUES (?,?) ON CONFLICT(user_id) DO UPDATE SET seen_at=excluded.seen_at", (user["id"], now.isoformat()))
            c.execute("DELETE FROM app_presence WHERE seen_at < ?", ((now-timedelta(minutes=5)).isoformat(),))
            count = c.execute("SELECT COUNT(*) FROM app_presence WHERE seen_at >= ?", ((now-timedelta(seconds=90)).isoformat(),)).fetchone()[0]
        return jsonify(online=count)


    @api.route("/webapp/admin/support/take", methods=["POST", "OPTIONS"])
    def admin_support_take():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("moderator")
        if error:
            return error
        body = request.get_json(silent=True) or {}
        try:
            ticket = int(body.get("ticket", 0))
        except (ValueError, TypeError):
            return jsonify(error="invalid_ticket"), 400
        user = verify_telegram_init_data(body.get("initData", ""))
        if not user:
            return jsonify(error="invalid_or_expired_init_data"), 401
        name = " ".join(str(user.get(k, "")) for k in ("first_name", "last_name")).strip() or str(user["id"])
        with db_connection() as c:
            c.execute("CREATE TABLE IF NOT EXISTS support_ticket_claims (ticket_id INTEGER PRIMARY KEY, admin_id INTEGER NOT NULL, admin_name TEXT NOT NULL, claimed_at TEXT NOT NULL)")
            row = c.execute("SELECT id, reply FROM support_tickets WHERE id=?", (ticket,)).fetchone()
            if not row or row["reply"]:
                return jsonify(error="ticket_unavailable"), 409
            cur = c.execute("INSERT OR IGNORE INTO support_ticket_claims VALUES(?,?,?,?)", (ticket, user["id"], name, datetime.now(timezone.utc).isoformat()))
            if not cur.rowcount:
                return jsonify(error="ticket_already_taken"), 409
            c.execute("UPDATE support_tickets SET status='in_progress' WHERE id=?", (ticket,))
        destination = os.getenv("FROST_SUPPORT_CHAT_ID") or os.getenv("FROST_OWNER_ID")
        if destination:
            try:
                payload = {"chat_id": destination, "text": f"❄️ FROSTVPN  /  ЦЕНТР ПОДДЕРЖКИ\n╭━━━━━━━━━━━━━━━━━━╮\n   🟢  ТИКЕТ В РАБОТЕ  #{ticket}\n╰━━━━━━━━━━━━━━━━━━╯\n\n👨‍💻  Администратор: {name}\n📌  Статус: назначен и приступил к работе."}
                req = URLRequest("https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
                with urlopen(req, timeout=12) as response:
                    if not json.loads(response.read()).get("ok"):
                        raise RuntimeError("delivery")
            except Exception:
                return jsonify(ok=True, notification_sent=False)
        return jsonify(ok=True, notification_sent=bool(destination))

    @api.route("/webapp/admin/support", methods=["POST", "OPTIONS"])
    def admin_support():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("trainee")
        if error:
            return error
        body = request.get_json(silent=True) or {}
        with db_connection() as c:
            ensure_support_message_schema(c)
            if not body.get("ticket"):
                c.execute("CREATE TABLE IF NOT EXISTS support_ticket_claims (ticket_id INTEGER PRIMARY KEY, admin_id INTEGER NOT NULL, admin_name TEXT NOT NULL, claimed_at TEXT NOT NULL)")
                rows = c.execute("SELECT t.*, a.admin_id, a.admin_name FROM support_tickets t LEFT JOIN support_ticket_claims a ON a.ticket_id=t.id ORDER BY t.id DESC LIMIT 100").fetchall()
                tickets = []
                for ticket_row in rows:
                    item = dict(ticket_row)
                    item["messages"] = [
                        dict(message) for message in c.execute(
                            "SELECT sender_type, sender_id, message, created_at FROM support_ticket_messages WHERE ticket_id=? ORDER BY id",
                            (ticket_row["id"],),
                        ).fetchall()
                    ]
                    tickets.append(item)
                counts = c.execute("SELECT status, COUNT(*) AS total FROM support_tickets GROUP BY status").fetchall()
                return jsonify(tickets=tickets, counts={row["status"]: row["total"] for row in counts})
            if auth[1] == "trainee":
                return jsonify(error="forbidden"), 403
            try:
                ticket = int(body["ticket"])
            except (ValueError, TypeError):
                return jsonify(error="invalid_ticket"), 400
            row = c.execute("SELECT * FROM support_tickets WHERE id=?", (ticket,)).fetchone()
        if not row:
            return jsonify(error="ticket_not_found"), 404
        action = str(body.get("action", "")).strip()
        if action == "status":
            status = str(body.get("status", "")).strip()
            if status not in ("in_progress", "waiting_user", "closed"):
                return jsonify(error="invalid_status"), 400
            with db_connection() as c:
                c.execute("UPDATE support_tickets SET status=? WHERE id=?", (status, ticket))
            return jsonify(ok=True, status=status)
        answer = str(body.get("answer", "")).strip()
        if not 1 <= len(answer) <= 1500:
            return jsonify(error="invalid_ticket_or_answer"), 400
        if row["status"] == "closed":
            return jsonify(error="ticket_closed"), 409
        try:
            payload = {"chat_id": row["user_id"], "text": f"🛟 FrostVPN · Ответ поддержки #{ticket}\n\n{answer}"}
            req = URLRequest("https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urlopen(req, timeout=12) as response:
                if not json.loads(response.read()).get("ok"):
                    raise RuntimeError("delivery")
        except Exception:
            return jsonify(error="delivery_failed"), 502
        now = datetime.now(timezone.utc).isoformat()
        with db_connection() as c:
            ensure_support_message_schema(c)
            c.execute(
                "INSERT INTO support_ticket_messages(ticket_id,sender_type,sender_id,message,created_at) VALUES(?,'admin',?,?,?)",
                (ticket, auth[0]["id"] if isinstance(auth, tuple) and isinstance(auth[0], dict) else None, answer, now),
            )
            c.execute("UPDATE support_tickets SET reply=?, replied_at=?, status='waiting_user' WHERE id=?", (answer, now, ticket))
        return jsonify(ok=True, status="waiting_user")

    @api.route("/webapp/admin/team/tasks", methods=["POST", "OPTIONS"])
    def admin_team_tasks():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("owner")
        if error:
            return error
        body = request.get_json(silent=True) or {}
        action = str(body.get("action", "list")).strip().lower()
        init_moderation_db()
        if action == "list":
            with db_connection() as c:
                rows = c.execute("""
                    SELECT completion.user_id, completion.task_id, completion.status,
                           completion.submitted_at, task.title, task.description,
                           profile.username, profile.first_name, profile.last_name
                    FROM admin_task_completions completion
                    JOIN admin_rank_tasks task ON task.task_id=completion.task_id
                    LEFT JOIN telegram_profiles profile ON profile.user_id=completion.user_id
                    WHERE completion.status='pending'
                    ORDER BY completion.submitted_at ASC
                    LIMIT 100
                """).fetchall()
            return jsonify(tasks=[dict(row) for row in rows])

        if action not in ("approve", "reject"):
            return jsonify(error="invalid_action"), 400
        try:
            target_id = int(body.get("user_id", 0))
            task_id = int(body.get("task_id", 0))
        except (TypeError, ValueError):
            return jsonify(error="invalid_task_reference"), 400
        if target_id <= 0 or task_id <= 0:
            return jsonify(error="invalid_task_reference"), 400
        actor = auth[0]
        now = datetime.now(timezone.utc).isoformat()
        status = "approved" if action == "approve" else "rejected"
        with db_connection() as c:
            cursor = c.execute("""
                UPDATE admin_task_completions
                SET status=?, reviewed_by=?, reviewed_at=?
                WHERE user_id=? AND task_id=? AND status='pending'
            """, (status, actor["id"], now, target_id, task_id))
        if cursor.rowcount != 1:
            return jsonify(error="pending_task_not_found"), 404

        promoted = evaluate_admin_promotion(target_id) if action == "approve" else None
        task_title = ""
        with db_connection() as c:
            task = c.execute("SELECT title FROM admin_rank_tasks WHERE task_id=?", (task_id,)).fetchone()
            if task:
                task_title = task["title"]
        message = (
            f"✅ Задание «{task_title}» подтверждено."
            if action == "approve"
            else f"↩️ Задание «{task_title}» не подтверждено. Свяжись с владельцем, если нужна обратная связь."
        )
        if promoted:
            message += f"\n🏆 Новый ранг: {promoted}."
        message_sent = False
        if BOT_TOKEN:
            try:
                payload = {"chat_id": target_id, "text": "❄️ FrostVPN · Результат проверки задания\n\n" + message}
                req = URLRequest(
                    "https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage",
                    data=json.dumps(payload).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req, timeout=12) as response:
                    message_sent = bool(json.loads(response.read()).get("ok"))
            except Exception:
                message_sent = False
        return jsonify(ok=True, status=status, promoted=promoted, message_sent=message_sent), 200


    @api.route("/webapp/admin/news", methods=["POST", "OPTIONS"])
    def admin_news():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("deputy_owner")
        if error:
            return error
        message = str((request.get_json(silent=True) or {}).get("message", "")).strip()
        if not 1 <= len(message) <= 2000:
            return jsonify(error="invalid_message"), 400
        target = (request.get_json(silent=True) or {}).get("target", "admin")
        if target not in ("admin", "public"):
            return jsonify(error="invalid_target"), 400
        if target == "public":
            auth, error = require_role("owner")
            if error:
                return error
        destination = os.getenv("FROST_PUBLIC_NEWS_CHAT_ID" if target == "public" else "FROST_ADMIN_NEWS_CHAT_ID")
        if not destination:
            return jsonify(error="public_news_channel_not_configured"), 503
        try:
            payload = {"chat_id": destination, "text": "📢 FrostVPN · Официальные новости\n\n" + message}
            req = URLRequest("https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json"}, method="POST")
            with urlopen(req, timeout=12) as response:
                if not json.loads(response.read()).get("ok"):
                    raise RuntimeError("delivery")
        except Exception:
            return jsonify(error="delivery_failed"), 502
        return jsonify(ok=True, target=target), 200

    @api.route("/api/chatgpt/publish-news", methods=["POST", "OPTIONS"])
    def chatgpt_publish_news():
        """Publish an explicitly approved public-channel post from an authenticated integration."""
        if request.method == "OPTIONS":
            return ("", 204)

        configured_token = os.getenv("FROST_CHATGPT_PUBLISH_TOKEN", "").strip()
        supplied_header = request.headers.get("Authorization", "")
        supplied_token = supplied_header[7:].strip() if supplied_header.lower().startswith("bearer ") else ""
        if not configured_token or not supplied_token or not hmac.compare_digest(supplied_token, configured_token):
            return jsonify(error="unauthorized"), 401

        if not BOT_TOKEN:
            return jsonify(error="bot_token_missing"), 503
        destination = os.getenv("FROST_PUBLIC_NEWS_CHAT_ID", "").strip()
        if not destination:
            return jsonify(error="news_channel_not_configured"), 503

        body = request.get_json(silent=True) or {}
        message = str(body.get("message", "")).strip()
        if not 1 <= len(message) <= 3500:
            return jsonify(error="invalid_message", max_length=3500), 400

        payload = {
            "chat_id": destination,
            "text": "📢 FrostVPN · Официальные новости\n\n" + message,
            "disable_web_page_preview": True,
        }
        try:
            req = URLRequest(
                "https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=15) as response:
                result = json.loads(response.read())
            if not result.get("ok"):
                return jsonify(error="telegram_delivery_failed"), 502
            sent = result.get("result", {})
            return jsonify(ok=True, message_id=sent.get("message_id"), chat_id=str(destination)), 200
        except Exception:
            return jsonify(error="telegram_delivery_failed"), 502

    @api.route("/webapp/admin/team-reminder", methods=["POST", "OPTIONS"])
    def admin_team_reminder():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("owner")
        if error:
            return error
        if not BOT_TOKEN:
            return jsonify(error="bot_token_missing"), 503
        message = (
            "📢 FROSTVPN · СООБЩЕНИЕ ДЛЯ КОМАНДЫ\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "Всем администраторам необходимо вступить в наши закрытые ресурсы:\n\n"
            "👥 АДМИНСКАЯ ГРУППА\nhttps://t.me/+nrzGH1omyoFiYmYy\n\n"
            "📣 АДМИНСКИЙ КАНАЛ\nhttps://t.me/+jMxSaCvsUkxkMDgy\n\n"
            "В группе проходит общение команды, а в канале публикуются важные объявления и обновления.\n\n"
            "Пожалуйста, вступите в оба ресурса!"
        )
        with db_connection() as connection:
            rows = connection.execute("SELECT user_id FROM app_admins ORDER BY created_at").fetchall()
            connection.execute("""CREATE TABLE IF NOT EXISTS admin_security_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
                event TEXT NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL
            )""")
        sent = failed = removed = 0
        for row in rows:
            admin_id = int(row["user_id"])
            req = URLRequest(
                "https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage",
                data=json.dumps({"chat_id": admin_id, "text": message}, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST"
            )
            try:
                with urlopen(req, timeout=12) as response:
                    result = json.loads(response.read().decode("utf-8"))
                if result.get("ok"):
                    sent += 1
                else:
                    failed += 1
            except HTTPError as exc:
                failed += 1
                try:
                    details = json.loads(exc.read().decode("utf-8"))
                except Exception:
                    details = {}
                description = str(details.get("description", "")).lower()
                blocked = exc.code == 403 and (
                    "bot was blocked by the user" in description
                    or "bot is blocked by the user" in description
                )
                if blocked:
                    now_text = datetime.now(timezone.utc).isoformat()
                    with db_connection() as connection:
                        cursor = connection.execute("DELETE FROM app_admins WHERE user_id = ?", (admin_id,))
                        if cursor.rowcount:
                            connection.execute(
                                "INSERT INTO admin_security_events (user_id,event,reason,created_at) VALUES (?,?,?,?)",
                                (admin_id, "admin_role_revoked", "telegram_bot_blocked", now_text)
                            )
                            removed += 1
            except Exception:
                failed += 1
        return jsonify(ok=True, total=len(rows), sent=sent, failed=failed, removed_for_blocking=removed), 200


    # Mini App role-based administration. All permissions are verified server-side
    # from Telegram-signed initData; browser-supplied role names are never trusted.
    def miniapp_actor():
        payload = request.get_json(silent=True) or {}
        init_data = (payload.get("initData") or request.args.get("initData", "") or request.headers.get("X-Telegram-Init-Data", ""))
        user = verify_telegram_init_data(init_data)
        if user is None:
            return None, None
        with db_connection() as connection:
            connection.execute("""
                INSERT INTO telegram_profiles (user_id, username, first_name, last_name, photo_url, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username=excluded.username, first_name=excluded.first_name,
                    last_name=excluded.last_name,
                    photo_url=COALESCE(excluded.photo_url, telegram_profiles.photo_url),
                    updated_at=excluded.updated_at
            """, (user["id"], user.get("username"), user.get("first_name"), user.get("last_name"), user.get("photo_url"), datetime.now(timezone.utc).isoformat()))
        owner_id = os.getenv("FROST_OWNER_ID", "").strip()
        if owner_id.isdigit() and user["id"] == int(owner_id):
            return user, "owner"
        with db_connection() as connection:
            row = connection.execute(
                "SELECT role FROM app_admins WHERE user_id = ?", (user["id"],)
            ).fetchone()
        return user, (row["role"] if row else "user")

    ADMIN_RANKS = {
        "trainee": {"title": "Стажёр", "level": 1},
        "moderator": {"title": "Модератор", "level": 2},
        "admin": {"title": "Администратор", "level": 3},
        "senior_admin": {"title": "Старший администратор", "level": 4},
        "deputy_owner": {"title": "Заместитель владельца", "level": 5},
        "owner": {"title": "Владелец", "level": 6},
        "user": {"title": "Пользователь", "level": 0},
    }

    # Single source of truth for the rank hierarchy and Mini App capabilities.
    # A permission is granted only when the verified server-side rank reaches its minimum.
    ADMIN_PERMISSION_MINIMUMS = {
        "support.read": "trainee",
        "support.reply": "moderator",
        "overview": "admin",
        "users": "admin",
        "subscriptions": "admin",
        "payments": "admin",
        "promos": "admin",
        "community": "admin",
        "giveaways": "admin",
        "diagnostics": "admin",
        "audit": "admin",
        "servers.read": "admin",
        "servers.write": "deputy_owner",
        "plans.read": "admin",
        "plans.write": "deputy_owner",
        "promos.write": "senior_admin",
        "news": "deputy_owner",
        "team": "owner",
        "ranks": "owner",
        "invitations": "owner",
        "team.tasks": "owner",
        "team.reminder": "owner",
    }

    def role_level(role):
        return ADMIN_RANKS.get(role, ADMIN_RANKS["user"])["level"]

    def permissions_for_role(role):
        return [
            permission for permission, minimum in ADMIN_PERMISSION_MINIMUMS.items()
            if role_level(role) >= role_level(minimum)
        ]

    def require_role(minimum):
        user, role = miniapp_actor()
        if user is None:
            return None, (jsonify({"error": "invalid_or_expired_init_data"}), 401)
        if minimum not in ADMIN_RANKS:
            return None, (jsonify({"error": "invalid_permission_configuration"}), 500)
        if role_level(role) < role_level(minimum):
            return None, (jsonify({"error": "forbidden"}), 403)
        return (user, role), None

    @api.route("/webapp/admin/servers", methods=["GET", "POST", "OPTIONS"])
    def webapp_admin_servers():
        if request.method == "OPTIONS":
            return ("", 204)
        if request.method == "GET":
            actor, error = require_role("admin")
            if error:
                return error
            with db_connection() as connection:
                rows = connection.execute("""
                    SELECT id, code, country_code, country_name, city, flag, region,
                           status, enabled, priority, created_at, server_nodes.updated_at,
                           CASE WHEN heartbeat_token_hash != '' THEN 1 ELSE 0 END AS heartbeat_configured,
                           last_seen_at, last_latency_ms, host, port,
                           reality_public_key, reality_sni, reality_short_id,
                           CASE WHEN reality_public_key != '' AND reality_sni != '' AND reality_short_id != '' THEN 1 ELSE 0 END AS vless_configured,
                           sync.last_sync_at, COALESCE(sync.last_sync_ok, 0) AS last_sync_ok,
                           COALESCE(sync.synced_clients, 0) AS synced_clients,
                           COALESCE(sync.last_error, '') AS sync_error,
                           COALESCE(sync.agent_version, '') AS agent_version
                    FROM server_nodes
                    LEFT JOIN server_node_sync sync ON sync.node_code=server_nodes.code
                    ORDER BY priority ASC, id ASC
                """).fetchall()
            now_utc = datetime.now(timezone.utc)
            servers = []
            for row in rows:
                item = dict(row)
                item["status"] = effective_node_status(row, now_utc)
                servers.append(item)
            return jsonify({"servers": servers}), 200

        actor, error = require_role("deputy_owner")
        if error:
            return error
        body = request.get_json(silent=True) or {}
        code = body.get("code", "")
        country_code = body.get("country_code", "")
        country_name = body.get("country_name", "")
        city = body.get("city", "")
        flag = body.get("flag", "🌍")
        region = body.get("region", "")
        if (not isinstance(code, str) or not code or len(code) > 32
                or not all(ch.isalnum() or ch in "-_" for ch in code)):
            return jsonify({"error": "invalid_server_code"}), 400
        if (not isinstance(country_code, str) or not country_code.isalpha() or len(country_code) != 2
                or not isinstance(country_name, str) or not country_name.strip() or len(country_name) > 80
                or not isinstance(city, str) or len(city) > 80
                or not isinstance(flag, str) or len(flag) > 16
                or not isinstance(region, str) or len(region) > 80):
            return jsonify({"error": "invalid_server_fields"}), 400
        now = datetime.now(timezone.utc).isoformat()
        try:
            with db_connection() as connection:
                cursor = connection.execute("""
                    INSERT INTO server_nodes
                        (code, country_code, country_name, city, flag, region, status, enabled, priority, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 'not_configured', 0, 100, ?, ?)
                """, (code, country_code.upper(), country_name.strip(), city.strip(), flag, region.strip(), now, now))
                server_id = cursor.lastrowid
                write_admin_audit(connection, "server.create", server_id, actor[0]["id"], actor[1], {"code": code})
        except sqlite3.IntegrityError:
            return jsonify({"error": "server_code_exists"}), 409
        return jsonify({"ok": True, "id": server_id, "code": code}), 201

    @api.route("/webapp/admin/servers/<int:server_id>/heartbeat-token", methods=["POST", "OPTIONS"])
    def webapp_admin_server_heartbeat_token(server_id):
        if request.method == "OPTIONS":
            return ("", 204)
        actor, error = require_role("deputy_owner")
        if error:
            return error
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        with db_connection() as connection:
            row = connection.execute("SELECT code FROM server_nodes WHERE id=?", (server_id,)).fetchone()
            if not row:
                return jsonify({"error": "server_not_found"}), 404
            connection.execute(
                "UPDATE server_nodes SET heartbeat_token_hash=?, last_seen_at='', last_latency_ms=NULL, status='offline', updated_at=? WHERE id=?",
                (token_hash, now, server_id),
            )
            write_admin_audit(connection, "server.heartbeat_token.rotate", server_id, actor[0]["id"], actor[1], {"code": row["code"]})
        return jsonify({"ok": True, "code": row["code"], "token": token, "warning": "Store this token securely. It is shown only once."}), 200

    @api.route("/webapp/admin/servers/<int:server_id>", methods=["PATCH", "DELETE", "OPTIONS"])
    def webapp_admin_server_detail(server_id):
        if request.method == "OPTIONS":
            return ("", 204)
        actor, error = require_role("deputy_owner")
        if error:
            return error
        if request.method == "DELETE":
            with db_connection() as connection:
                row = connection.execute("SELECT code FROM server_nodes WHERE id=?", (server_id,)).fetchone()
                if not row:
                    return jsonify({"error": "server_not_found"}), 404
                connection.execute("DELETE FROM server_nodes WHERE id=?", (server_id,))
                write_admin_audit(connection, "server.delete", server_id, actor[0]["id"], actor[1], {"code": row["code"]})
            return jsonify({"ok": True}), 200

        body = request.get_json(silent=True) or {}
        allowed = {"country_name", "city", "flag", "region", "status", "enabled", "priority",
                   "host", "port", "reality_public_key", "reality_sni", "reality_short_id"}
        if not body or set(body) - allowed:
            return jsonify({"error": "invalid_server_fields"}), 400
        clean = {}
        for key in ("country_name", "city", "flag", "region"):
            if key in body:
                value = body[key]
                limit = 80 if key != "flag" else 16
                if not isinstance(value, str) or len(value) > limit or (key == "country_name" and not value.strip()):
                    return jsonify({"error": "invalid_" + key}), 400
                clean[key] = value.strip()
        if "status" in body:
            if body["status"] not in {"not_configured", "maintenance"}:
                return jsonify({"error": "status_managed_by_heartbeat"}), 400
            clean["status"] = body["status"]
            if body["status"] == "not_configured":
                clean["heartbeat_token_hash"] = ""
                clean["last_seen_at"] = ""
                clean["last_latency_ms"] = None
        if "host" in body:
            value = body["host"]
            if not isinstance(value, str) or len(value.strip()) > 253:
                return jsonify({"error": "invalid_host"}), 400
            clean["host"] = value.strip()
        if "port" in body:
            value = body["port"]
            if value in (None, ""):
                clean["port"] = None
            elif type(value) is int and 1 <= value <= 65535:
                clean["port"] = value
            else:
                return jsonify({"error": "invalid_port"}), 400
        for key, limit in (("reality_public_key", 256), ("reality_sni", 253), ("reality_short_id", 16)):
            if key in body:
                value = body[key]
                if not isinstance(value, str) or len(value.strip()) > limit:
                    return jsonify({"error": "invalid_" + key}), 400
                clean[key] = value.strip()
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                return jsonify({"error": "invalid_enabled"}), 400
            clean["enabled"] = int(body["enabled"])
        if "priority" in body:
            if not isinstance(body["priority"], int) or not 0 <= body["priority"] <= 10000:
                return jsonify({"error": "invalid_priority"}), 400
            clean["priority"] = body["priority"]
        clean["updated_at"] = datetime.now(timezone.utc).isoformat()
        assignments = ", ".join(f"{key}=?" for key in clean)
        values = list(clean.values()) + [server_id]
        with db_connection() as connection:
            row = connection.execute("SELECT code FROM server_nodes WHERE id=?", (server_id,)).fetchone()
            if not row:
                return jsonify({"error": "server_not_found"}), 404
            connection.execute(f"UPDATE server_nodes SET {assignments} WHERE id=?", values)
            write_admin_audit(connection, "server.update", server_id, actor[0]["id"], actor[1], {"code": row["code"], "fields": sorted(clean.keys())})
            updated = connection.execute("""
                SELECT id, code, country_code, country_name, city, flag, region,
                       status, enabled, priority, created_at, updated_at,
                       CASE WHEN heartbeat_token_hash != '' THEN 1 ELSE 0 END AS heartbeat_configured,
                       last_seen_at, last_latency_ms, host, port,
                       CASE WHEN reality_public_key != '' AND reality_sni != '' AND reality_short_id != '' THEN 1 ELSE 0 END AS vless_configured,
                       sync.last_sync_at, COALESCE(sync.last_sync_ok, 0) AS last_sync_ok,
                       COALESCE(sync.synced_clients, 0) AS synced_clients,
                       COALESCE(sync.last_error, '') AS sync_error,
                       COALESCE(sync.agent_version, '') AS agent_version
                FROM server_nodes
                LEFT JOIN server_node_sync sync ON sync.node_code=server_nodes.code
                WHERE server_nodes.id=?
            """, (server_id,)).fetchone()
        return jsonify({"ok": True, "server": dict(updated)}), 200

    @api.route("/webapp/admin/me", methods=["POST", "OPTIONS"])
    def webapp_admin_me():
        if request.method == "OPTIONS":
            return ("", 204)
        user, role = miniapp_actor()
        if user is None:
            return jsonify({"error": "invalid_or_expired_init_data"}), 401
        rank = ADMIN_RANKS.get(role, ADMIN_RANKS["user"])
        return jsonify({
            "user_id": user["id"],
            "role": role,
            "rank_title": rank["title"],
            "rank_level": rank["level"],
            "permissions": permissions_for_role(role),
        }), 200







    def send_admin_invitation_message(target_user_id, target_name, code, invitation_id, expires_at):
        if not BOT_TOKEN:
            raise RuntimeError("bot_token_missing")
        safe_name = escape(target_name or "пользователь")
        text = (
            "❄️ <b>FROSTVPN</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🛡️ <b>ПЕРСОНАЛЬНОЕ ПРИГЛАШЕНИЕ</b>\n\n"
            f"Привет, <b>{safe_name}</b>!\n"
            "Владелец FrostVPN приглашает тебя стать <b>администратором проекта</b>.\n\n"
            "🎟️ <b>ТВОЙ ПЕРСОНАЛЬНЫЙ КОД</b>\n"
            f"<code>{code}</code>\n\n"
            "⏳ Срок действия: <b>7 дней</b>\n"
            "🔒 Код одноразовый и привязан к твоему Telegram-аккаунту.\n\n"
            "Нажми кнопку ниже, чтобы принять приглашение."
        )
        payload = {
            "chat_id": target_user_id,
            "text": text,
            "parse_mode": "HTML",
            "reply_markup": {
                "inline_keyboard": [[{
                    "text": "❄️ Принять приглашение",
                    "callback_data": "admin_invite:" + str(invitation_id)
                }]]
            }
        }
        req = URLRequest(
            "https://api.telegram.org/bot" + BOT_TOKEN + "/sendMessage",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        with urlopen(req, timeout=12) as response:
            result = json.loads(response.read().decode("utf-8"))
        if not result.get("ok"):
            raise RuntimeError("telegram_delivery_failed")
        return result

    @api.route("/webapp/admin/invitations/targets", methods=["GET", "OPTIONS"])
    def webapp_admin_invitation_targets():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("owner")
        if error:
            return error
        q = request.args.get("q", "").strip().lstrip("@").lower()
        with db_connection() as connection:
            if q.isdigit():
                rows = connection.execute("""
                    SELECT p.user_id, p.username, p.first_name, p.last_name,
                           CASE WHEN u.user_id IS NULL THEN 0 ELSE 1 END AS has_account
                    FROM telegram_profiles p LEFT JOIN users u ON u.user_id=p.user_id
                    WHERE p.user_id = ? OR CAST(p.user_id AS TEXT) LIKE ?
                    ORDER BY p.updated_at DESC LIMIT 50
                """, (int(q), q + "%")).fetchall()
            elif q:
                rows = connection.execute("""
                    SELECT p.user_id, p.username, p.first_name, p.last_name,
                           CASE WHEN u.user_id IS NULL THEN 0 ELSE 1 END AS has_account
                    FROM telegram_profiles p LEFT JOIN users u ON u.user_id=p.user_id
                    WHERE p.username LIKE ? COLLATE NOCASE
                    ORDER BY p.updated_at DESC LIMIT 50
                """, (q + "%",)).fetchall()
                # If no username starts with the query, allow matching inside it too.
                # This preserves the fast indexed prefix search for the common case.
                if not rows:
                    rows = connection.execute("""
                        SELECT p.user_id, p.username, p.first_name, p.last_name,
                               CASE WHEN u.user_id IS NULL THEN 0 ELSE 1 END AS has_account
                        FROM telegram_profiles p LEFT JOIN users u ON u.user_id=p.user_id
                        WHERE p.username LIKE ? COLLATE NOCASE
                        ORDER BY p.updated_at DESC LIMIT 50
                    """, ("%" + q + "%",)).fetchall()
            else:
                rows = connection.execute("""
                    SELECT p.user_id, p.username, p.first_name, p.last_name,
                           CASE WHEN u.user_id IS NULL THEN 0 ELSE 1 END AS has_account
                    FROM telegram_profiles p LEFT JOIN users u ON u.user_id=p.user_id
                    ORDER BY p.updated_at DESC LIMIT 50
                """).fetchall()
        return jsonify({"users": [dict(row) for row in rows]}), 200

    @api.route("/webapp/admin/invitations", methods=["GET", "POST", "OPTIONS"])
    def webapp_admin_invitations():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("owner")
        if error:
            return error
        actor, actor_role = auth
        if request.method == "POST":
            body = request.get_json(silent=True) or {}
            try:
                target_user_id = int(body.get("target_user_id", 0))
            except (TypeError, ValueError):
                target_user_id = 0
            if target_user_id <= 0:
                return jsonify({"error": "target_user_required"}), 400
            with db_connection() as connection:
                target = connection.execute(
                    "SELECT user_id, username, first_name, last_name FROM telegram_profiles WHERE user_id=?",
                    (target_user_id,)
                ).fetchone()
                if target is None:
                    return jsonify({"error": "target_not_found_or_never_started_bot"}), 404
                if connection.execute("SELECT 1 FROM app_admins WHERE user_id=?", (target_user_id,)).fetchone():
                    return jsonify({"error": "already_admin"}), 409
                if connection.execute("""
                    SELECT 1 FROM admin_invitations
                    WHERE target_user_id=? AND used_by IS NULL AND revoked_at IS NULL AND expires_at>?
                """, (target_user_id, datetime.now(timezone.utc).isoformat())).fetchone():
                    return jsonify({"error": "active_invitation_exists"}), 409
            alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
            code = "FROST_ADMIN-" + "".join(secrets.choice(alphabet) for _ in range(16))
            now = datetime.now(timezone.utc)
            created_at = now.isoformat()
            expires_at = (now + timedelta(days=7)).isoformat()
            code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
            target_name = " ".join(x for x in [target["first_name"], target["last_name"]] if x) or (("@" + target["username"]) if target["username"] else str(target_user_id))
            with db_connection() as connection:
                cursor = connection.execute("""
                    INSERT INTO admin_invitations
                        (code_hash, created_by, created_at, expires_at, target_user_id, target_username)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (code_hash, actor["id"], created_at, expires_at, target_user_id, target["username"]))
                invitation_id = cursor.lastrowid
                write_admin_audit(
                    connection, "admin_invitation_created", target_user_id,
                    actor["id"], actor_role,
                    {"invitation_id": invitation_id, "expires_at": expires_at},
                    created_at,
                )
            try:
                send_admin_invitation_message(target_user_id, target_name, code, invitation_id, expires_at)
            except Exception as send_error:
                with db_connection() as connection:
                    connection.execute("UPDATE admin_invitations SET revoked_at=? WHERE id=?", (datetime.now(timezone.utc).isoformat(), invitation_id))
                print("Admin invitation delivery failed:", send_error)
                return jsonify({"error": "telegram_delivery_failed_start_bot_first"}), 502
            return jsonify({"ok": True, "invitation_id": invitation_id, "code": code,
                            "target_user_id": target_user_id, "target_name": target_name,
                            "target_username": target["username"], "expires_at": expires_at}), 201
        with db_connection() as connection:
            rows = connection.execute("""
                SELECT id, created_by, created_at, expires_at, target_user_id, target_username,
                       used_by, used_at, revoked_at
                FROM admin_invitations ORDER BY id DESC LIMIT 100
            """).fetchall()
        return jsonify({"invitations": [dict(row) for row in rows]}), 200

    @api.route("/webapp/admin/invitations/<int:invitation_id>", methods=["DELETE", "OPTIONS"])
    def webapp_revoke_admin_invitation(invitation_id):
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("owner")
        if error:
            return error
        actor, actor_role = auth
        now = datetime.now(timezone.utc).isoformat()
        with db_connection() as connection:
            invitation = connection.execute(
                "SELECT target_user_id FROM admin_invitations WHERE id=?",
                (invitation_id,),
            ).fetchone()
            cursor = connection.execute("""
                UPDATE admin_invitations SET revoked_at = ?
                WHERE id = ? AND used_by IS NULL AND revoked_at IS NULL
            """, (now, invitation_id))
            if cursor.rowcount:
                write_admin_audit(
                    connection, "admin_invitation_revoked",
                    invitation["target_user_id"] if invitation else actor["id"],
                    actor["id"], actor_role, {"invitation_id": invitation_id}, now,
                )
        if cursor.rowcount == 0:
            return jsonify({"error": "invitation_not_active"}), 409
        return jsonify({"ok": True}), 200

    @api.route("/webapp/admin/invitations/redeem", methods=["POST", "OPTIONS"])
    def webapp_redeem_admin_invitation():
        if request.method == "OPTIONS":
            return ("", 204)
        body = request.get_json(silent=True) or {}
        init_data = body.get("initData") or request.headers.get("X-Telegram-Init-Data", "")
        user = verify_telegram_init_data(init_data)
        if user is None:
            return jsonify({"error": "invalid_or_expired_init_data"}), 401
        code = str(body.get("code", "")).strip().upper()
        if len(code) != 28 or not code.startswith("FROST_ADMIN-"):
            return jsonify({"error": "invalid_invitation_code"}), 400
        code_hash = hashlib.sha256(code.encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        with db_connection() as connection:
            invite = connection.execute("""
                SELECT id, created_by, target_user_id, expires_at, used_by, revoked_at
                FROM admin_invitations WHERE code_hash = ?
            """, (code_hash,)).fetchone()
            if invite is None:
                return jsonify({"error": "invalid_invitation_code"}), 404
            if invite["target_user_id"] != user["id"]:
                return jsonify({"error": "invitation_for_another_user"}), 403
            if connection.execute("SELECT 1 FROM app_admins WHERE user_id=?", (user["id"],)).fetchone():
                return jsonify({"error": "already_admin"}), 409
            expiry = datetime.fromisoformat(invite["expires_at"])
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if invite["used_by"] is not None:
                return jsonify({"error": "invitation_already_used"}), 409
            if invite["revoked_at"] is not None:
                return jsonify({"error": "invitation_revoked"}), 409
            if expiry <= now:
                return jsonify({"error": "invitation_expired"}), 410
            updated = connection.execute("""
                UPDATE admin_invitations SET used_by = ?, used_at = ?
                WHERE id = ? AND used_by IS NULL AND revoked_at IS NULL
            """, (user["id"], now_text, invite["id"]))
            if updated.rowcount != 1:
                return jsonify({"error": "invitation_already_used"}), 409
            connection.execute("""
                INSERT INTO app_admins (user_id, added_by, created_at) VALUES (?, ?, ?)
            """, (user["id"], invite["created_by"], now_text))
            write_admin_audit(
                connection, "admin_invitation_accepted", user["id"],
                invite["created_by"], "owner",
                {"invitation_id": invite["id"]}, now_text,
            )
        send_role_change_notification(user["id"], "user", "admin", invite["created_by"])
        return jsonify({"ok": True, "role": "admin"}), 200

    @api.route("/webapp/admin/invitations/accept", methods=["POST", "OPTIONS"])
    def webapp_admin_invitation_accept():
        if request.method == "OPTIONS":
            return ("", 204)
        body = request.get_json(silent=True) or {}
        init_data = body.get("initData") or request.headers.get("X-Telegram-Init-Data", "")
        user = verify_telegram_init_data(init_data)
        if user is None:
            return jsonify({"error": "invalid_or_expired_init_data"}), 401
        invitation_id = body.get("invitation_id")
        try:
            invitation_id = int(invitation_id)
        except (TypeError, ValueError):
            return jsonify({"error": "invalid_invitation"}), 400
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        with db_connection() as connection:
            invite = connection.execute("""
                SELECT id, created_by, target_user_id, expires_at, used_by, revoked_at
                FROM admin_invitations WHERE id=?
            """, (invitation_id,)).fetchone()
            if invite is None or invite["target_user_id"] != user["id"]:
                return jsonify({"error": "invitation_not_for_this_account"}), 403
            expiry = datetime.fromisoformat(invite["expires_at"])
            if expiry.tzinfo is None:
                expiry = expiry.replace(tzinfo=timezone.utc)
            if invite["used_by"] is not None or invite["revoked_at"] is not None or expiry <= now:
                return jsonify({"error": "invitation_not_active"}), 409
            updated = connection.execute("""
                UPDATE admin_invitations SET used_by=?, used_at=?
                WHERE id=? AND used_by IS NULL AND revoked_at IS NULL
            """, (user["id"], now_text, invitation_id))
            if updated.rowcount != 1:
                return jsonify({"error": "invitation_not_active"}), 409
            connection.execute("INSERT OR IGNORE INTO app_admins (user_id, added_by, created_at) VALUES (?, ?, ?)",
                               (user["id"], invite["created_by"], now_text))
            write_admin_audit(
                connection, "admin_invitation_accepted", user["id"],
                invite["created_by"], "owner",
                {"invitation_id": invite["id"]}, now_text,
            )
        send_role_change_notification(user["id"], "user", "admin", invite["created_by"])
        return jsonify({"ok": True, "role": "admin"}), 200

    @api.route("/webapp/admin/giveaways/create", methods=["POST", "OPTIONS"])
    def webapp_admin_giveaway_create():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("admin")
        if error:
            return error
        from giveaways import PRIZES, DURATIONS
        body = request.get_json(silent=True) or {}
        prize, count, hours = body.get("prize"), body.get("winners_count"), body.get("hours")
        if prize not in PRIZES or type(count) is not int or count not in (1, 2, 3, 5, 10) or type(hours) is not int or hours not in DURATIONS.values():
            return jsonify(error="invalid_giveaway"), 400
        theme = body.get("theme", "frost")
        custom_text = body.get("custom_text", "")
        from giveaways import THEMES
        if not isinstance(theme, str) or theme not in THEMES or not isinstance(custom_text, str) or len(custom_text) > 800:
            return jsonify(error="invalid_announcement"), 400
        dest = os.getenv("FROST_GIVEAWAY_CHANNEL_ID", "").strip()
        if not dest:
            return jsonify(error="giveaway_channel_not_configured"), 503
        now = datetime.now(timezone.utc)
        with db_connection() as c:
            cur = c.execute("INSERT INTO giveaways(creator,prize,winners_count,created_at,ends_at,channel_id,status,announce_pending,theme,custom_text) VALUES(?,?,?,?,?,?,'open',1,?,?)",
                            (int(auth[0]["id"]), prize, count, now.isoformat(), (now+timedelta(hours=hours)).isoformat(), dest, theme, custom_text.strip()))
            gid = cur.lastrowid
        return jsonify(ok=True, id=gid, publication="queued")

    @api.route("/webapp/admin/giveaways/<int:gid>/action", methods=["POST", "OPTIONS"])
    def webapp_admin_giveaway_action(gid):
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("admin")
        if error:
            return error
        action = (request.get_json(silent=True) or {}).get("action")
        if action not in ("finish", "cancel"):
            return jsonify(error="invalid_action"), 400
        with db_connection() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT status, winners_count FROM giveaways WHERE id=?", (gid,)).fetchone()
            if not row:
                return jsonify(error="giveaway_not_found"), 404
            if row["status"] != "open":
                return jsonify(error="giveaway_already_closed"), 409
            if action == "finish":
                ids = [r["user_id"] for r in c.execute("SELECT user_id FROM giveaway_entries WHERE giveaway_id=?", (gid,))]
                for uid in secrets.SystemRandom().sample(ids, min(len(ids), row["winners_count"])):
                    c.execute("UPDATE giveaway_entries SET winner=1 WHERE giveaway_id=? AND user_id=?", (gid, uid))
            status = "finished" if action == "finish" else "cancelled"
            c.execute("UPDATE giveaways SET status=?, result_pending=1 WHERE id=?", (status, gid))
        return jsonify(ok=True, status=status)

    @api.route("/webapp/admin/community", methods=["POST", "OPTIONS"])
    def webapp_admin_community():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("admin")
        if error:
            return error
        with db_connection() as c:
            def count(sql):
                return c.execute(sql).fetchone()[0]
            stats = {
                "members": count("SELECT COUNT(*) FROM community_users"),
                "referrals": count("SELECT COUNT(*) FROM community_users WHERE referrer IS NOT NULL"),
                "points": count("SELECT COALESCE(SUM(points),0) FROM community_users"),
                "open_draws": count("SELECT COUNT(*) FROM giveaways WHERE status='open'"),
                "finished_draws": count("SELECT COUNT(*) FROM giveaways WHERE status='finished'"),
                "cancelled_draws": count("SELECT COUNT(*) FROM giveaways WHERE status='cancelled'"),
            }
            rows = c.execute("SELECT g.id,g.prize,g.winners_count,g.status,g.created_at,g.ends_at,g.theme,g.custom_text,g.announce_pending,g.result_pending,(SELECT COUNT(*) FROM giveaway_entries e WHERE e.giveaway_id=g.id) AS participants,(SELECT COUNT(*) FROM giveaway_entries e WHERE e.giveaway_id=g.id AND e.winner=1) AS winners FROM giveaways g ORDER BY g.id DESC LIMIT 100").fetchall()
        return jsonify({"stats": stats, "giveaways": [dict(r) for r in rows]})

    @api.route("/webapp/admin/diagnostics", methods=["POST", "OPTIONS"])
    def webapp_admin_diagnostics():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("admin")
        if error:
            return error
        with db_connection() as c:
            c.execute("SELECT 1").fetchone()
            pending = c.execute("SELECT COUNT(*) FROM giveaways WHERE result_pending=1").fetchone()[0]
            announcements = c.execute("SELECT COUNT(*) FROM giveaways WHERE announce_pending=1 AND status='open'").fetchone()[0]
        return jsonify(database="ok", bot_configured=bool(BOT_TOKEN),
                       giveaway_channel_configured=bool(os.getenv("FROST_GIVEAWAY_CHANNEL_ID", "").strip()),
                       vpn_server="not_connected", payments="test_only",
                       pending_results=pending, pending_announcements=announcements)

    @api.route("/webapp/admin/summary", methods=["POST", "OPTIONS"])
    def webapp_admin_summary():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("admin")
        if error:
            return error
        with db_connection() as connection:
            total = connection.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
            active = connection.execute("SELECT COUNT(*) AS n FROM users WHERE active = 1").fetchone()["n"]
            promo_count = connection.execute("SELECT COUNT(*) AS n FROM promo_codes WHERE active = 1").fetchone()["n"]
        return jsonify({"total_users": total, "active_subscriptions": active,
                        "inactive_subscriptions": total-active, "active_promos": promo_count,
                        "vpn_server": "not_connected"}), 200

    @api.route("/webapp/payments", methods=["POST", "OPTIONS"])
    def webapp_user_payments():
        if request.method == "OPTIONS":
            return ("", 204)
        body = request.get_json(silent=True) or {}
        user = verify_telegram_init_data(body.get("initData", ""))
        if user is None:
            return jsonify({"error": "invalid_or_expired_init_data"}), 401

        action = str(body.get("action", "list")).strip().lower()
        now = datetime.now(timezone.utc).isoformat()
        with db_connection() as connection:
            expire_pending_test_payments(connection)
            if action == "cancel":
                try:
                    payment_id = int(body.get("payment_id", 0))
                except (TypeError, ValueError):
                    return jsonify({"error": "invalid_payment_id"}), 400
                payment = connection.execute(
                    "SELECT id,status FROM test_payments WHERE id=? AND user_id=?",
                    (payment_id, user["id"]),
                ).fetchone()
                if payment is None:
                    return jsonify({"error": "payment_not_found"}), 404
                if payment["status"] != "pending":
                    return jsonify({"error": "payment_not_cancellable", "status": payment["status"]}), 409
                connection.execute(
                    "UPDATE test_payments SET status='cancelled',updated_at=? WHERE id=? AND user_id=? AND status='pending'",
                    (now, payment_id, user["id"]),
                )
                queue_user_notification(
                    connection, user["id"], "payment", "Демо-заказ отменён",
                    f"Тестовый заказ #{payment_id} отменён. Денежные средства не списывались.", now
                )
                return jsonify({"ok": True, "payment_id": payment_id, "status": "cancelled", "mode": "test_only"}), 200

            if action == "create":
                plan_code = str(body.get("plan_code", "")).strip().lower()
                configurator = str(body.get("configurator", "happ")).strip().lower()
                if configurator not in {"happ", "incy"}:
                    return jsonify({"error": "invalid_configurator"}), 400
                raw_payment_method = body.get("payment_method")
                payment_method_value = str(raw_payment_method or "").strip().lower()
                payment_method_aliases = {
                    "": "sbp",
                    "demo": "sbp",
                    "sbp_demo": "sbp",
                    "сбп": "sbp",
                    "card_demo": "card",
                    "bank_card": "card",
                    "банковская карта": "card",
                    "карта": "card",
                }
                payment_method_aliases.update({
                    "stars": "telegram_stars_demo",
                    "telegram_stars": "telegram_stars_demo",
                    "telegram_stars_demo": "telegram_stars_demo",
                })
                payment_method = payment_method_aliases.get(payment_method_value, payment_method_value)
                if payment_method not in {"sbp", "card", "telegram_stars_demo"}:
                    return jsonify({"error": "invalid_payment_method"}), 400
                if not plan_code:
                    return jsonify({"error": "plan_required"}), 400
                account = connection.execute(
                    "SELECT user_id FROM users WHERE user_id=?", (user["id"],)
                ).fetchone()
                if account is None:
                    return jsonify({"error": "user_not_found"}), 404
                plan = connection.execute("""
                    SELECT code,title,price_rub,price_stars FROM subscription_plans
                    WHERE code=? AND active=1
                """, (plan_code,)).fetchone()
                if plan is None:
                    return jsonify({"error": "plan_not_found_or_inactive"}), 404
                payment_ref = "TEST-" + secrets.token_hex(5).upper()
                expires_at = (datetime.fromisoformat(now) + timedelta(minutes=10)).isoformat()
                cursor = connection.execute("""
                    INSERT INTO test_payments
                        (payment_ref,user_id,plan_code,plan_title,amount_rub,amount_stars,status,mode,created_at,updated_at,payment_method,expires_at)
                    VALUES (?,?,?,?,?,?,'pending','test_only',?,?,?,?)
                """, (payment_ref,user["id"],plan["code"],plan["title"],
                      int(plan["price_rub"]), int(plan["price_stars"]), now, now, payment_method, expires_at))
                connection.execute("UPDATE test_payments SET configurator=? WHERE id=?", (configurator, cursor.lastrowid))
                connection.execute("""
                    INSERT INTO frost_user_events(user_id,event_type,title,description,created_at)
                    VALUES(?,?,?,?,?)
                """, (user["id"], "demo_order", "Создан демо-заказ",
                      f"Тестовая запись тарифа: {plan['title']}. Оплата не выполнялась.", now))
                queue_user_notification(
                    connection, user["id"], "payment", "❄️ Заказ оформлен!",
                    (
                        "✨ FROSTVPN • ORDER CONFIRMATION\n"
                        "━━━━━━━━━━━━━━━━━━━━\n\n"
                        f"💎 Тариф\n{plan['title']}\n\n"
                        f"🧾 Номер заказа\n{payment_ref}\n\n"
                        f"⭐ Сумма в макете\n{int(plan['price_stars'])} ⭐\n\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "🧪 DEMO MODE · ТЕСТОВАЯ ЗАПИСЬ\n"
                        "Оплата не выполнялась. Деньги не списывались, подписка не активирована."
                    ), now
                )
                return jsonify({
                    "ok": True,
                    "payment_id": cursor.lastrowid,
                    "payment_ref": payment_ref,
                    "plan_title": plan["title"],
                    "amount_rub": int(plan["price_rub"]),
                    "amount_stars": int(plan["price_stars"]),
                    "payment_method": payment_method,
                    "status": "pending",
                    "expires_at": expires_at,
                    "mode": "test_only",
                    "payment_message": "test_record_only_no_charge",
                }), 201

            rows = connection.execute("""
                SELECT id,payment_ref,plan_code,plan_title,amount_rub,amount_stars,status,
                       mode,payment_method,configurator,created_at,updated_at,expires_at
                FROM test_payments
                WHERE user_id=?
                ORDER BY id DESC LIMIT 100
            """, (user["id"],)).fetchall()
        return jsonify({
            "payments": [dict(row) for row in rows],
            "mode": "test_only",
            "real_charges": False,
        }), 200

    @api.route("/webapp/admin/payments", methods=["POST", "OPTIONS"])
    def webapp_admin_payments():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("admin")
        if error:
            return error
        body = request.get_json(silent=True) or {}
        action = str(body.get("action", "list")).strip().lower()

        if action == "create":
            try:
                user_id = int(body.get("user_id", 0))
            except (TypeError, ValueError):
                return jsonify({"error": "invalid_user_id"}), 400
            plan_code = str(body.get("plan_code", "")).strip().lower()
            if user_id <= 0 or not plan_code:
                return jsonify({"error": "user_and_plan_required"}), 400
            now = datetime.now(timezone.utc).isoformat()
            expires_at = (datetime.fromisoformat(now) + timedelta(minutes=10)).isoformat()
            payment_ref = "TEST-" + secrets.token_hex(5).upper()
            with db_connection() as connection:
                expire_pending_test_payments(connection)
                user_row = connection.execute(
                    "SELECT user_id FROM users WHERE user_id=?", (user_id,)
                ).fetchone()
                plan = connection.execute(
                    "SELECT code,title,price_rub FROM subscription_plans WHERE code=? AND active=1",
                    (plan_code,),
                ).fetchone()
                if user_row is None:
                    return jsonify({"error": "user_not_found"}), 404
                if plan is None:
                    return jsonify({"error": "plan_not_found_or_inactive"}), 404
                cursor = connection.execute("""
                    INSERT INTO test_payments
                        (payment_ref,user_id,plan_code,plan_title,amount_rub,status,mode,created_at,updated_at,expires_at)
                    VALUES (?,?,?,?,?,'pending','test_only',?,?,?)
                """, (payment_ref,user_id,plan["code"],plan["title"],int(plan["price_rub"]),now,now,expires_at))
                payment_id = cursor.lastrowid
                connection.execute(
                    "INSERT INTO admin_audit (action,user_id,details,created_at) VALUES (?,?,?,?)",
                    ("test_payment_created", user_id,
                     json.dumps({"payment_id": payment_id, "payment_ref": payment_ref, "plan": plan_code, "mode": "test_only"}, ensure_ascii=False),
                     now)
                )
                queue_user_notification(
                    connection, user_id, "payment", "❄️ Для вас оформлен заказ",
                    (
                        "✨ FROSTVPN • ORDER UPDATE\n"
                        "━━━━━━━━━━━━━━━━━━━━\n\n"
                        f"💎 Тариф: {plan['title']}\n"
                        f"🧾 Заказ: {payment_ref}\n\n"
                        "🛡️ Запись создана администратором в тестовом режиме.\n"
                        "Оплата не выполнялась, деньги не списывались, подписка не активирована."
                    ), now
                )
            return jsonify({"ok": True, "payment_id": payment_id, "payment_ref": payment_ref, "status": "pending", "mode": "test_only"}), 201

        with db_connection() as connection:
            expire_pending_test_payments(connection)
            rows = connection.execute("""
                SELECT p.id,p.payment_ref,p.user_id,p.plan_code,p.plan_title,p.amount_rub,
                       p.status,p.mode,p.payment_method,p.created_at,p.updated_at,p.expires_at,
                       t.username,t.first_name,t.last_name
                FROM test_payments p
                LEFT JOIN telegram_profiles t ON t.user_id=p.user_id
                ORDER BY p.id DESC LIMIT 200
            """).fetchall()
            stats = connection.execute("""
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending,
                       SUM(CASE WHEN status='paid_test' THEN 1 ELSE 0 END) AS paid_test,
                       SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                       SUM(CASE WHEN status='cancelled' THEN 1 ELSE 0 END) AS cancelled,
                       COALESCE(SUM(CASE WHEN status='paid_test' THEN amount_rub ELSE 0 END),0) AS test_total_rub
                FROM test_payments
            """).fetchone()
        return jsonify({"payments": [dict(row) for row in rows], "stats": dict(stats), "mode": "test_only"}), 200

    @api.route("/webapp/admin/payments/<int:payment_id>/status", methods=["POST", "OPTIONS"])
    def webapp_admin_payment_status(payment_id):
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("admin")
        if error:
            return error
        body = request.get_json(silent=True) or {}
        status = str(body.get("status", "")).strip().lower()
        allowed = {"pending", "paid_test", "failed", "cancelled"}
        if status not in allowed:
            return jsonify({"error": "invalid_payment_status"}), 400
        now = datetime.now(timezone.utc).isoformat()
        with db_connection() as connection:
            expire_pending_test_payments(connection)
            payment = connection.execute(
                "SELECT id,user_id,status,payment_ref FROM test_payments WHERE id=?",
                (payment_id,),
            ).fetchone()
            if payment is None:
                return jsonify({"error": "payment_not_found"}), 404
            if payment["status"] != "pending":
                if payment["status"] == status:
                    return jsonify({"ok": True, "payment_id": payment_id, "status": status, "mode": "test_only", "unchanged": True}), 200
                return jsonify({"error": "payment_status_is_final", "current_status": payment["status"]}), 409
            connection.execute(
                "UPDATE test_payments SET status=?,updated_at=? WHERE id=? AND status='pending'",
                (status, now, payment_id),
            )
            actor, role = auth
            connection.execute(
                "INSERT INTO admin_audit (action,user_id,details,created_at) VALUES (?,?,?,?)",
                ("test_payment_status_changed", payment["user_id"],
                 json.dumps({"payment_id": payment_id, "payment_ref": payment["payment_ref"], "from": payment["status"], "to": status, "actor": actor["id"], "role": role, "mode": "test_only"}, ensure_ascii=False),
                 now)
            )
            status_labels = {
                "paid_test": ("Тестовый статус заказа обновлён", "Заказ отмечен как оплаченный в демонстрационном режиме. Реального списания не было."),
                "failed": ("Демо-заказ не завершён", "Для тестового заказа установлена отметка «Не завершён»."),
                "cancelled": ("Демо-заказ отменён", "Тестовый заказ отменён. Денежные средства не списывались."),
                "pending": ("Статус демо-заказа обновлён", "Тестовый заказ снова отмечен как ожидающий."),
            }
            event_title, event_message = status_labels[status]
            queue_user_notification(
                connection, payment["user_id"], "payment", event_title,
                f"{event_message} Номер: {payment['payment_ref']}.", now
            )
        return jsonify({"ok": True, "payment_id": payment_id, "status": status, "mode": "test_only", "subscription_changed": False}), 200

    @api.route("/webapp/admin/users", methods=["POST", "OPTIONS"])
    def webapp_admin_users():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("admin")
        if error:
            return error
        body = request.get_json(silent=True) or {}
        try:
            limit = min(max(int(body.get("limit", 50)), 1), 100)
            offset = max(int(body.get("offset", 0)), 0)
        except (TypeError, ValueError):
            return jsonify({"error": "invalid_pagination"}), 400
        q = str(body.get("q", "")).strip()
        with db_connection() as connection:
            if q.isdigit():
                rows = connection.execute("""
                    SELECT u.user_id, u.active, u.plan, u.started_at, u.expires_at, u.quota_gb,
                           p.username, p.first_name, p.last_name, p.photo_url
                    FROM users u LEFT JOIN telegram_profiles p ON p.user_id=u.user_id
                    WHERE CAST(u.user_id AS TEXT) LIKE ?
                    ORDER BY u.user_id DESC LIMIT ? OFFSET ?
                """, (f"%{q}%", limit, offset)).fetchall()
                total = connection.execute(
                    "SELECT COUNT(*) AS n FROM users WHERE CAST(user_id AS TEXT) LIKE ?", (f"%{q}%",)
                ).fetchone()["n"]
            elif q:
                rows = connection.execute("""
                    SELECT u.user_id, u.active, u.plan, u.started_at, u.expires_at, u.quota_gb,
                           p.username, p.first_name, p.last_name, p.photo_url
                    FROM users u JOIN telegram_profiles p ON p.user_id=u.user_id
                    WHERE LOWER(COALESCE(p.username,'')) LIKE ?
                    ORDER BY u.user_id DESC LIMIT ? OFFSET ?
                """, (f"%{q.lstrip('@').lower()}%", limit, offset)).fetchall()
                total = connection.execute("""
                    SELECT COUNT(*) AS n FROM users u JOIN telegram_profiles p ON p.user_id=u.user_id
                    WHERE LOWER(COALESCE(p.username,'')) LIKE ?
                """, (f"%{q.lstrip('@').lower()}%",)).fetchone()["n"]
            else:
                rows = connection.execute("""
                    SELECT u.user_id, u.active, u.plan, u.started_at, u.expires_at, u.quota_gb,
                           p.username, p.first_name, p.last_name, p.photo_url
                    FROM users u LEFT JOIN telegram_profiles p ON p.user_id=u.user_id
                    ORDER BY u.user_id DESC LIMIT ? OFFSET ?
                """, (limit, offset)).fetchall()
                total = connection.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        return jsonify({"users": [dict(row) for row in rows], "total": total}), 200

    @api.route("/webapp/admin/users/<int:user_id>", methods=["GET", "OPTIONS"])
    def webapp_admin_user_detail(user_id):
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("admin")
        if error:
            return error
        with db_connection() as connection:
            row = connection.execute("""
                SELECT u.user_id, u.active, u.plan, u.started_at, u.expires_at,
                       u.quota_gb, u.used_bytes, p.username, p.first_name
                FROM users u
                LEFT JOIN telegram_profiles p ON p.user_id=u.user_id
                WHERE u.user_id=?
            """, (user_id,)).fetchone()
        if row is None:
            return jsonify({"error": "user_not_found"}), 404
        user = dict(row)
        user["active"] = bool(user["active"])
        user["plan"] = user["plan"] or "free"
        user["record_type"] = "test"
        return jsonify({"user": user}), 200

    @api.route("/webapp/admin/users/<int:user_id>/subscription", methods=["POST", "OPTIONS"])
    def webapp_admin_change_subscription(user_id):
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("admin")
        if error:
            return error
        actor, role = auth
        body = request.get_json(silent=True) or {}
        action = body.get("action")
        now = datetime.now(timezone.utc)
        with db_connection() as connection:
            row = connection.execute(
                "SELECT active, expires_at FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                return jsonify({"error": "user_not_found"}), 404
            if action == "deactivate":
                connection.execute("UPDATE users SET active=0 WHERE user_id=?", (user_id,))
            elif action == "activate":
                connection.execute("UPDATE users SET active=1 WHERE user_id=?", (user_id,))
            elif action == "extend_days":
                try:
                    days = int(body.get("days", 0))
                except (TypeError, ValueError):
                    return jsonify({"error": "invalid_days"}), 400
                if days < 1 or days > 365:
                    return jsonify({"error": "days_out_of_range"}), 400
                base = now
                if row["expires_at"]:
                    try:
                        old = datetime.fromisoformat(row["expires_at"])
                        if old.tzinfo is None:
                            old = old.replace(tzinfo=timezone.utc)
                        if old > base:
                            base = old
                    except ValueError:
                        return jsonify({"error": "invalid_existing_expiry"}), 409
                expiry = (base + timedelta(days=days)).isoformat()
                connection.execute(
                    "UPDATE users SET active=1, expires_at=? WHERE user_id=?", (expiry, user_id)
                )
            elif action == "set_plan":
                plan_code = str(body.get("plan", "")).strip()
                try:
                    days = int(body.get("days", 0))
                    quota_gb = int(body.get("quota_gb", 0))
                except (TypeError, ValueError):
                    return jsonify({"error": "invalid_subscription_values"}), 400
                if not plan_code:
                    return jsonify({"error": "plan_not_found_or_inactive"}), 400
                if days < 1 or days > 365:
                    return jsonify({"error": "days_out_of_range"}), 400
                if quota_gb < 1 or quota_gb > 10000:
                    return jsonify({"error": "quota_out_of_range"}), 400
                plan_row = connection.execute(
                    "SELECT code, title FROM subscription_plans WHERE code=? AND active=1",
                    (plan_code,),
                ).fetchone()
                if plan_row is None:
                    return jsonify({"error": "plan_not_found_or_inactive"}), 404
                started_at = now.isoformat()
                expires_at = (now + timedelta(days=days)).isoformat()
                connection.execute(
                    """
                    UPDATE users
                    SET active=1, plan=?, started_at=?, expires_at=?, quota_gb=?,
                        used_bytes=0, bonus_gb=0, bonus_month=NULL,
                        last_reset_month=?
                    WHERE user_id=?
                    """,
                    (plan_code, started_at, expires_at, quota_gb, now.strftime("%Y-%m"), user_id),
                )
            else:
                return jsonify({"error": "unknown_action"}), 400
            details = json.dumps({
                "action": action,
                "actor": actor["id"],
                "role": role,
                **({"plan": plan_code, "days": days, "quota_gb": quota_gb,
                    "usage_reset": True, "bonuses_reset": True} if action == "set_plan" else {}),
            }, ensure_ascii=False)
            connection.execute(
                "INSERT INTO admin_audit (action,user_id,details,created_at) VALUES (?,?,?,?)",
                (action, user_id, details, now.isoformat())
            )
            updated = connection.execute(
                "SELECT user_id,active,plan,started_at,expires_at,quota_gb FROM users WHERE user_id=?",
                (user_id,)
            ).fetchone()
            subscription_events = {
                "deactivate": ("Тестовая запись отключена", "Администратор отключил тестовую запись FrostVPN."),
                "activate": ("Тестовая запись активирована", "Администратор активировал тестовую запись FrostVPN. VPN-доступ не предоставляется."),
                "extend_days": ("Срок тестовой записи продлён", f"Администратор продлил тестовую запись. Новое окончание: {updated['expires_at'] or 'не указано'}."),
                "set_plan": ("Тестовый тариф обновлён", f"Назначен тестовый тариф {updated['plan']} на {days} дн. Лимит: {quota_gb} ГБ. VPN-доступ не предоставляется."),
            }
            event = subscription_events.get(action)
            if event:
                queue_user_notification(connection, user_id, "subscription", event[0], event[1], now.isoformat())
        return jsonify({"ok": True, "user": dict(updated)}), 200

    @api.route("/webapp/admin/audit", methods=["POST", "OPTIONS"])
    def webapp_admin_audit():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("admin")
        if error:
            return error
        with db_connection() as connection:
            rows = connection.execute("""
                SELECT id,action,user_id,details,created_at FROM admin_audit
                ORDER BY id DESC LIMIT 100
            """).fetchall()
        return jsonify({"events": [dict(row) for row in rows]}), 200

    @api.route("/webapp/admin/team/overview", methods=["POST", "OPTIONS"])
    def webapp_team_overview():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("owner")
        if error:
            return error
        init_moderation_db()
        with db_connection() as c:
            members = c.execute("""
                SELECT a.user_id,a.role,a.created_at,p.first_name,p.last_name,p.username,p.photo_url,
                  (SELECT COUNT(*) FROM admin_task_completions t WHERE t.user_id=a.user_id AND t.status='approved') AS approved_tasks,
                  (SELECT COUNT(*) FROM admin_task_completions t WHERE t.user_id=a.user_id AND t.status='pending') AS pending_tasks,
                  (SELECT COUNT(*) FROM admin_activity_days d WHERE d.user_id=a.user_id AND d.message_count>=3) AS active_days
                FROM app_admins a LEFT JOIN telegram_profiles p ON p.user_id=a.user_id
                ORDER BY a.created_at DESC
            """).fetchall()
            history = c.execute("""
                SELECT h.user_id,h.old_role,h.new_role,h.reason,h.created_at,
                       p.first_name,p.last_name,p.username
                FROM admin_rank_history h LEFT JOIN telegram_profiles p ON p.user_id=h.user_id
                ORDER BY h.id DESC LIMIT 50
            """).fetchall()
            now = datetime.now(timezone.utc)
            since_7 = (now - timedelta(days=7)).isoformat()
            since_30 = (now - timedelta(days=30)).isoformat()
            event_rows = c.execute("""
                SELECT action, COUNT(*) AS count,
                       SUM(CASE WHEN created_at >= ? THEN 1 ELSE 0 END) AS count_7
                FROM admin_audit WHERE created_at >= ?
                GROUP BY action ORDER BY count DESC, action ASC
            """, (since_7, since_30)).fetchall()
            by_action = [dict(row) for row in event_rows]
        analytics = {
            "period_days": 30,
            "events_7d": sum(row["count_7"] for row in by_action),
            "events_30d": sum(row["count"] for row in by_action),
            "by_action": by_action,
            "by_role": {
                key: sum(1 for member in members if member["role"] == key)
                for key in ADMIN_RANKS if key not in ("user", "owner")
            },
        }
        return jsonify(members=[dict(x) for x in members], history=[dict(x) for x in history],
                       analytics=analytics, ranks={k:v["title"] for k,v in ADMIN_RANKS.items()})

    @api.route("/webapp/admin/admins", methods=["GET", "POST", "OPTIONS"])
    def webapp_admins():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("owner")
        if error:
            return error
        init_moderation_db()
        actor, actor_role = auth
        if request.method == "POST":
            body = request.get_json(silent=True) or {}
            try:
                target_id = int(body.get("user_id", 0))
            except (TypeError, ValueError):
                return jsonify({"error": "invalid_user_id"}), 400
            owner_id = int(os.getenv("FROST_OWNER_ID", "0") or 0)
            if target_id <= 0 or target_id == owner_id:
                return jsonify({"error": "invalid_admin_id"}), 400
            rank = str(body.get("role", "admin")).strip()
            if rank not in ADMIN_RANKS or rank in ("user", "owner"):
                return jsonify({"error": "invalid_admin_rank"}), 400
            now = datetime.now(timezone.utc).isoformat()
            with db_connection() as connection:
                previous = connection.execute("SELECT role FROM app_admins WHERE user_id=?", (target_id,)).fetchone()
                old_role = previous["role"] if previous else "user"
                connection.execute(
                    "INSERT INTO app_admins (user_id, added_by, created_at, role) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET role=excluded.role",
                    (target_id, actor["id"], now, rank),
                )
                if old_role != rank:
                    write_admin_audit(
                        connection, "admin_rank_changed", target_id, actor["id"],
                        actor_role, {"from": old_role, "to": rank}, now,
                    )
            notification_sent = False
            if old_role != rank:
                with db_connection() as c:
                    c.execute("INSERT INTO admin_rank_history(user_id,old_role,new_role,reason,created_at) VALUES(?,?,?,?,?)", (target_id,old_role,rank,"manual",now))
                notification_sent = send_role_change_notification(target_id, old_role, rank, actor["id"])
            return jsonify({"ok": True, "user_id": target_id, "role": rank,
                            "notification_sent": notification_sent}), 200
        with db_connection() as connection:
            rows = connection.execute("""
                SELECT a.user_id, a.added_by, a.created_at, a.role,
                       p.username, p.first_name, p.last_name, p.photo_url
                FROM app_admins a
                LEFT JOIN telegram_profiles p ON p.user_id = a.user_id
                ORDER BY a.created_at DESC
            """).fetchall()
        return jsonify({"admins": [dict(row) for row in rows],
                        "ranks": {key: value["title"] for key, value in ADMIN_RANKS.items() if key not in ("user", "owner")}}), 200

    @api.route("/webapp/admin/admins/<int:target_id>", methods=["DELETE", "OPTIONS"])
    def webapp_remove_admin(target_id):
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("owner")
        if error:
            return error
        init_moderation_db()
        if target_id == int(os.getenv("FROST_OWNER_ID", "0") or 0):
            return jsonify({"error": "cannot_change_owner"}), 403
        actor, actor_role = auth
        now = datetime.now(timezone.utc).isoformat()
        with db_connection() as connection:
            previous = connection.execute("SELECT role FROM app_admins WHERE user_id=?", (target_id,)).fetchone()
            if previous is None:
                return jsonify({"error": "admin_not_found"}), 404
            connection.execute("DELETE FROM app_admins WHERE user_id = ?", (target_id,))
            write_admin_audit(
                connection, "admin_removed", target_id, actor["id"], actor_role,
                {"from": previous["role"] or "admin", "to": "user"}, now,
            )
        with db_connection() as c:
            c.execute("INSERT INTO admin_rank_history(user_id,old_role,new_role,reason,created_at) VALUES(?,?,?,?,?)", (target_id,previous["role"] or "admin","user","manual",now))
        notification_sent = send_role_change_notification(target_id, previous["role"] or "admin", "user", auth[0]["id"])
        return jsonify({"ok": True, "notification_sent": notification_sent}), 200

    @api.route("/webapp/admin/admins/<int:target_id>/rank", methods=["POST", "OPTIONS"])
    def webapp_set_admin_rank(target_id):
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("owner")
        if error:
            return error
        init_moderation_db()
        if target_id == int(os.getenv("FROST_OWNER_ID", "0") or 0):
            return jsonify({"error": "cannot_change_owner"}), 403
        body = request.get_json(silent=True) or {}
        rank = str(body.get("role", "")).strip()
        if rank not in ADMIN_RANKS or rank in ("user", "owner"):
            return jsonify({"error": "invalid_admin_rank"}), 400
        actor, actor_role = auth
        now = datetime.now(timezone.utc).isoformat()
        with db_connection() as connection:
            previous = connection.execute("SELECT role FROM app_admins WHERE user_id=?", (target_id,)).fetchone()
            if previous is None:
                return jsonify({"error": "admin_not_found"}), 404
            old_role = previous["role"] or "admin"
            if old_role == rank:
                return jsonify({"ok": True, "user_id": target_id, "role": rank, "notification_sent": False, "unchanged": True}), 200
            connection.execute("UPDATE app_admins SET role=? WHERE user_id=?", (rank, target_id))
            write_admin_audit(
                connection, "admin_rank_changed", target_id, actor["id"],
                actor_role, {"from": old_role, "to": rank}, now,
            )
        with db_connection() as c:
            c.execute("INSERT INTO admin_rank_history(user_id,old_role,new_role,reason,created_at) VALUES(?,?,?,?,?)", (target_id,old_role,rank,"manual",now))
        notification_sent = send_role_change_notification(target_id, old_role, rank, auth[0]["id"])
        return jsonify({"ok": True, "user_id": target_id, "role": rank,
                        "notification_sent": notification_sent}), 200

    @api.route("/webapp/admin/plans", methods=["GET", "POST", "OPTIONS"])
    def webapp_admin_plans():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("deputy_owner" if request.method == "POST" else "admin")
        if error:
            return error
        if request.method == "POST":
            body = request.get_json(silent=True) or {}
            code = str(body.get("code", "")).strip().lower()
            title = str(body.get("title", "")).strip()
            try:
                price = int(body.get("price_rub", 0))
                days = int(body.get("duration_days", 0))
                quota = int(body.get("quota_gb", 0))
            except (TypeError, ValueError):
                return jsonify({"error": "invalid_plan_values"}), 400
            if (not code or len(code) > 32 or not code.replace("_", "").isalnum()
                or not title or len(title) > 60 or price < 0 or price > 1000000
                or days < 1 or days > 3650 or quota < 1 or quota > 100000):
                return jsonify({"error": "plan_values_out_of_range"}), 400
            now = datetime.now(timezone.utc).isoformat()
            actor, actor_role = auth
            with db_connection() as connection:
                previous = connection.execute(
                    "SELECT title,price_rub,duration_days,quota_gb,active FROM subscription_plans WHERE code=?",
                    (code,),
                ).fetchone()
                connection.execute("""
                    INSERT INTO subscription_plans
                        (code, title, price_rub, duration_days, quota_gb, active, updated_at)
                    VALUES (?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(code) DO UPDATE SET title=excluded.title,
                        price_rub=excluded.price_rub, duration_days=excluded.duration_days,
                        quota_gb=excluded.quota_gb, active=1, updated_at=excluded.updated_at
                """, (code, title, price, days, quota, now))
                write_admin_audit(
                    connection, "plan_created" if previous is None else "plan_updated",
                    actor["id"], actor["id"], actor_role,
                    {"code": code, "before": dict(previous) if previous else None,
                     "after": {"title": title, "price_rub": price,
                               "duration_days": days, "quota_gb": quota, "active": True}},
                    now,
                )
            return jsonify({"ok": True}), 200
        with db_connection() as connection:
            rows = connection.execute(
                "SELECT code, title, price_rub, price_stars, duration_days, quota_gb, active FROM subscription_plans ORDER BY price_stars"
            ).fetchall()
        return jsonify({"plans": [dict(row) for row in rows]}), 200

    @api.route("/webapp/admin/promos", methods=["GET", "POST", "OPTIONS"])
    def webapp_admin_promos():
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("senior_admin" if request.method == "POST" else "admin")
        if error:
            return error
        actor, _ = auth
        if request.method == "POST":
            body = request.get_json(silent=True) or {}
            code = str(body.get("code", "")).strip().upper()
            try:
                days = int(body.get("days", 0))
                bonus = int(body.get("bonus_gb", 0))
                max_uses = int(body.get("max_uses", 1))
            except (TypeError, ValueError):
                return jsonify({"error": "invalid_promo_values"}), 400
            expires_at = body.get("expires_at") or None
            if (not code or len(code) > 40 or not code.replace("-", "").replace("_", "").isalnum()
                or days < 0 or days > 3650 or bonus < 0 or bonus > 100000
                or max_uses < 1 or max_uses > 100000 or (days == 0 and bonus == 0)):
                return jsonify({"error": "promo_values_out_of_range"}), 400
            now = datetime.now(timezone.utc).isoformat()
            actor, actor_role = auth
            with db_connection() as connection:
                try:
                    connection.execute("""
                        INSERT INTO promo_codes
                            (code, days, bonus_gb, max_uses, uses, expires_at, active, created_by, created_at)
                        VALUES (?, ?, ?, ?, 0, ?, 1, ?, ?)
                    """, (code, days, bonus, max_uses, expires_at, actor["id"], now))
                except sqlite3.IntegrityError:
                    return jsonify({"error": "promo_code_exists"}), 409
                write_admin_audit(
                    connection, "promo_created", actor["id"], actor["id"], actor_role,
                    {"code": code, "days": days, "bonus_gb": bonus,
                     "max_uses": max_uses, "expires_at": expires_at}, now,
                )
            return jsonify({"ok": True, "code": code}), 200
        with db_connection() as connection:
            rows = connection.execute("""
                SELECT code, days, bonus_gb, max_uses, uses, expires_at, active, created_at
                FROM promo_codes ORDER BY created_at DESC LIMIT 200
            """).fetchall()
        return jsonify({"promos": [dict(row) for row in rows]}), 200

    @api.route("/webapp/admin/promos/<code>", methods=["DELETE", "OPTIONS"])
    def webapp_disable_promo(code):
        if request.method == "OPTIONS":
            return ("", 204)
        auth, error = require_role("senior_admin")
        if error:
            return error
        actor, actor_role = auth
        normalized_code = code.upper()
        now = datetime.now(timezone.utc).isoformat()
        with db_connection() as connection:
            cursor = connection.execute(
                "UPDATE promo_codes SET active = 0 WHERE code = ? AND active = 1",
                (normalized_code,),
            )
            if cursor.rowcount:
                write_admin_audit(
                    connection, "promo_disabled", actor["id"], actor["id"],
                    actor_role, {"code": normalized_code}, now,
                )
        if cursor.rowcount == 0:
            return jsonify({"error": "promo_not_active_or_not_found"}), 404
        return jsonify({"ok": True}), 200

    @api.route("/webapp/promos/redeem", methods=["POST", "OPTIONS"])
    def webapp_redeem_promo():
        if request.method == "OPTIONS":
            return ("", 204)
        body = request.get_json(silent=True) or {}
        user = verify_telegram_init_data(body.get("initData", ""))
        if user is None:
            return jsonify({"error": "invalid_or_expired_init_data"}), 401
        code = str(body.get("code", "")).strip().upper()
        if not code or len(code) > 40:
            return jsonify({"error": "invalid_promo_code"}), 400
        now = datetime.now(timezone.utc)
        now_text = now.isoformat()
        with db_connection() as connection:
            promo = connection.execute(
                "SELECT * FROM promo_codes WHERE code = ?", (code,)
            ).fetchone()
            if promo is None or not promo["active"]:
                return jsonify({"error": "promo_not_found_or_inactive"}), 404
            if promo["expires_at"]:
                try:
                    expiry = datetime.fromisoformat(promo["expires_at"])
                    if expiry.tzinfo is None:
                        expiry = expiry.replace(tzinfo=timezone.utc)
                    if expiry <= now:
                        return jsonify({"error": "promo_expired"}), 410
                except ValueError:
                    return jsonify({"error": "promo_expiry_invalid"}), 409
            if promo["uses"] >= promo["max_uses"]:
                return jsonify({"error": "promo_limit_reached"}), 409
            if connection.execute(
                "SELECT 1 FROM promo_redemptions WHERE code = ? AND user_id = ?",
                (code, user["id"]),
            ).fetchone():
                return jsonify({"error": "promo_already_redeemed"}), 409
            if int(promo["days"]) == 0:
                existing = connection.execute(
                    "SELECT active, expires_at FROM users WHERE user_id = ?", (user["id"],)
                ).fetchone()
                if not existing or not existing["active"] or not existing["expires_at"]:
                    return jsonify({"error": "bonus_requires_active_subscription"}), 409
                try:
                    existing_expiry = datetime.fromisoformat(existing["expires_at"])
                    if existing_expiry.tzinfo is None:
                        existing_expiry = existing_expiry.replace(tzinfo=timezone.utc)
                    if existing_expiry <= now:
                        return jsonify({"error": "bonus_requires_active_subscription"}), 409
                except ValueError:
                    return jsonify({"error": "subscription_expiry_invalid"}), 409
            row = connection.execute(
                "SELECT active, expires_at, quota_gb, bonus_gb, bonus_month FROM users WHERE user_id = ?",
                (user["id"],),
            ).fetchone()
            expiry_base = now
            if row and row["expires_at"]:
                try:
                    current = datetime.fromisoformat(row["expires_at"])
                    if current.tzinfo is None:
                        current = current.replace(tzinfo=timezone.utc)
                    if current > expiry_base:
                        expiry_base = current
                except ValueError:
                    return jsonify({"error": "subscription_expiry_invalid"}), 409
            new_expiry = (expiry_base + timedelta(days=int(promo["days"]))).isoformat() if promo["days"] else (row["expires_at"] if row else None)
            current_month = now.strftime("%Y-%m")
            existing_bonus = int(row["bonus_gb"] or 0) if row and row["bonus_month"] == current_month else 0
            new_bonus = existing_bonus + int(promo["bonus_gb"])
            base_quota = int(row["quota_gb"] if row else 30)
            new_quota = base_quota + new_bonus
            if row:
                connection.execute("""
                    UPDATE users SET active = 1, plan = CASE WHEN ? > 0 THEN 'promo' ELSE plan END,
                        expires_at = ?, bonus_gb = ?, bonus_month = ? WHERE user_id = ?
                """, (int(promo["days"]), new_expiry, new_bonus, current_month, user["id"]))
            else:
                connection.execute("""
                    INSERT INTO users
                        (user_id, active, plan, started_at, expires_at, quota_gb, used_bytes, bonus_gb, bonus_month)
                    VALUES (?, 1, 'promo', ?, ?, ?, 0, ?, ?)
                """, (user["id"], now_text, new_expiry, base_quota, new_bonus, current_month))
            connection.execute(
                "INSERT INTO promo_redemptions (code, user_id, redeemed_at) VALUES (?, ?, ?)",
                (code, user["id"], now_text),
            )
            connection.execute(
                "UPDATE promo_codes SET uses = uses + 1 WHERE code = ?", (code,)
            )
            promo_parts = []
            if int(promo["days"]) > 0:
                promo_parts.append(f"+{int(promo['days'])} дн. к сроку тестовой записи")
            if int(promo["bonus_gb"]) > 0:
                promo_parts.append(f"+{int(promo['bonus_gb'])} ГБ бонусного лимита")
            promo_description = "; ".join(promo_parts) or "Бонус активирован"
            queue_user_notification(
                connection, user["id"], "promo", "Промокод активирован",
                f"Промокод {code} применён: {promo_description}. Это демонстрационные параметры аккаунта, VPN-доступ не предоставляется.",
                now_text
            )
        return jsonify({
            "ok": True, "days_added": int(promo["days"]),
            "bonus_gb_added": int(promo["bonus_gb"]),
            "expires_at": new_expiry, "quota_gb": new_quota
        }), 200

    from engagement import register as register_engagement
    register_engagement(api, db_connection, verify_telegram_init_data)

    from manual_vless import register as register_manual_vless
    register_manual_vless(api, db_connection, require_role)
    return api


def run_api():
    """Run the Mini App API alongside Telegram polling."""
    port = int(os.getenv("PORT", os.getenv("SERVER_PORT", "8080")))
    api = create_api_app()
    print(f"FrostVPN API is starting on port {port}.")
    api.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)


def ensure_ticket_claims(c):
    c.execute("CREATE TABLE IF NOT EXISTS support_tickets (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL, reply TEXT, replied_at TEXT)")
    cols = {r["name"] for r in c.execute("PRAGMA table_info(support_tickets)")}
    if "status" not in cols:
        c.execute("ALTER TABLE support_tickets ADD COLUMN status TEXT NOT NULL DEFAULT 'new'")
    cols = {r["name"] for r in c.execute("PRAGMA table_info(support_tickets)")}
    for name, kind in (("assigned_to", "INTEGER"), ("assigned_name", "TEXT")):
        if name not in cols:
            c.execute(f"ALTER TABLE support_tickets ADD COLUMN {name} {kind}")


async def support_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.effective_chat or not update.message:
        return
    uid = update.effective_user.id
    owner = os.getenv("FROST_OWNER_ID", "").strip()
    with db_connection() as c:
        allowed = (owner.isdigit() and uid == int(owner)) or bool(c.execute("SELECT 1 FROM app_admins WHERE user_id=?", (uid,)).fetchone())
    if not allowed:
        return
    if len(context.args) < 2 or not context.args[0].isdigit():
        await update.message.reply_text("Использование: /reply номер текст ответа")
        return
    ticket = int(context.args[0])
    answer = " ".join(context.args[1:])[:1500]
    with db_connection() as c:
        exists = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='support_tickets'").fetchone()
        row = c.execute("SELECT user_id FROM support_tickets WHERE id=?", (ticket,)).fetchone() if exists else None
    if not row:
        await update.message.reply_text("Заявка не найдена.")
        return
    try:
        await context.bot.send_message(chat_id=row["user_id"], text=f"🛟 FrostVPN · Ответ поддержки #{ticket}\n\n{answer}")
    except Exception:
        await update.message.reply_text("Не удалось доставить ответ пользователю.")
        return
    with db_connection() as c:
        c.execute("UPDATE support_tickets SET reply=?, replied_at=? WHERE id=?", (answer, datetime.now(timezone.utc).isoformat(), ticket))
    await update.message.reply_text("Ответ отправлен.")



# ---------------- FrostVPN group moderation ----------------
MODERATION_CHAT_ID = int(os.getenv("FROST_SUPPORT_CHAT_ID", "0") or 0)
WELCOME_TEXT = (
    "❄️ Добро пожаловать в чат FrostVPN, {name}!\n\n"
    "Пожалуйста, ознакомься с правилами:\n"
    "1. Уважай участников — без оскорблений и травли.\n"
    "2. Не размещай спам, рекламу и реферальные ссылки.\n"
    "3. Запрещены мошенничество и фишинг.\n"
    "4. Не флуди и не отправляй повторяющиеся сообщения.\n"
    "5. Не выдавай себя за администрацию.\n"
    "6. Следуй указаниям модераторов.\n\n"
    "Наказания: предупреждение → мут 1 час → мут 24 часа. "
    "За серьёзные нарушения сообщение может быть удалено, "
    "а случай передан администрации.\n\n"
    "Команда /rules всегда покажет правила."
)
_RULES_TEXT = (
    "╭━━━━━━━━━━━━━━━━━━━━╮\n"
    "       ❄️ FROSTVPN • ПРАВИЛА ЧАТА\n"
    "╰━━━━━━━━━━━━━━━━━━━━╯\n\n"
    "Добро пожаловать! 💙\n"
    "Оставаясь в чате, вы соглашаетесь соблюдать правила.\n\n"
    "🤝 1. Уважение к участникам\n"
    "Общайтесь спокойно. Оскорбления, травля, угрозы, дискриминация и провокации запрещены.\n\n"
    "💬 2. Общение по теме\n"
    "Старайтесь писать по теме FrostVPN, сервиса, подключения и технической помощи.\n\n"
    "🚫 3. Никакого спама\n"
    "Запрещены массовые сообщения, бессмысленный флуд, повторение одного текста и засорение чата.\n\n"
    "📢 4. Реклама только с разрешения\n"
    "Не размещайте рекламу, приглашения в другие чаты, реферальные и промо-ссылки без согласования с администрацией.\n\n"
    "🔐 5. Безопасность прежде всего\n"
    "Запрещены фишинг, мошенничество, вредоносные файлы и подозрительные ссылки. Не просите чужие пароли и коды.\n\n"
    "🕵️ 6. Не выдавайте себя за других\n"
    "Запрещено притворяться владельцем, администратором, поддержкой или другим участником.\n\n"
    "🔒 7. Берегите личные данные\n"
    "Не публикуйте чужие номера, адреса, переписки и другую личную информацию без согласия.\n\n"
    "🧩 8. Не злоупотребляйте поддержкой\n"
    "Описывайте проблему понятно. Не создавайте множество одинаковых обращений и не требуйте мгновенного ответа.\n\n"
    "⚠️ 9. Запрещён обман\n"
    "Не распространяйте заведомо ложную информацию о сервисе, оплате, администраторах или других участниках.\n\n"
    "🖼️ 10. Контент и вложения\n"
    "Не отправляйте шокирующие, неприемлемые материалы, подозрительные архивы и файлы неизвестного происхождения.\n\n"
    "🛡️ 11. Решения модерации\n"
    "Не мешайте работе модераторов. Если не согласны с решением, спокойно обратитесь к администрации в личные сообщения.\n\n"
    "📌 12. Обход наказаний запрещён\n"
    "Не используйте дополнительные аккаунты и другие способы обхода ограничений.\n\n"
    "━━━━━━━━━━━━━━━━━━━━\n"
    "⚖️ СИСТЕМА НАКАЗАНИЙ\n"
    "• 1-е нарушение — предупреждение.\n"
    "• 2-е нарушение — повторное предупреждение.\n"
    "• 3-е нарушение — мут на 1 час.\n"
    "• 4-е и последующие — мут на 24 часа.\n"
    "• За серьёзные нарушения администрация может применить более строгие меры.\n\n"
    "🤖 Бот автоматически отслеживает флуд и повторяющиеся сообщения. Остальные нарушения рассматривает администрация.\n\n"
    "Команда /rules — показать правила ещё раз.\n"
    "╰ Спасибо, что помогаете сохранять FrostVPN комфортным! 💙"
)

def init_moderation_db():
    with db_connection() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS admin_activity_days (
                user_id INTEGER NOT NULL,
                activity_date TEXT NOT NULL,
                message_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(user_id, activity_date)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS admin_task_completions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                task_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                submitted_at TEXT NOT NULL,
                reviewed_by INTEGER,
                reviewed_at TEXT,
                UNIQUE(user_id, task_id)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS admin_rank_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                old_role TEXT NOT NULL,
                new_role TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS admin_rank_tasks (
                task_id INTEGER PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            )
        """)
        c.executemany("""
            INSERT OR IGNORE INTO admin_rank_tasks(task_id,title,description,active)
            VALUES(?,?,?,1)
        """, [
            (1, "Помощь пользователю", "Решить вопрос пользователя и кратко описать результат владельцу."),
            (2, "Проверка правил", "Проверить актуальность правил чата и сообщить о найденных проблемах."),
            (3, "Полезная инструкция", "Подготовить понятную инструкцию по использованию FrostVPN."),
            (4, "Разбор обращения", "Разобрать сложное обращение поддержки и предложить решение."),
            (5, "Проверка качества", "Проверить работу бота и сообщить владельцу о воспроизводимой ошибке."),
            (6, "FAQ для пользователей", "Предложить улучшение часто задаваемых вопросов."),
            (7, "Тестирование интерфейса", "Проверить Mini App и описать найденные ошибки."),
            (8, "Проверка инструкций", "Проверить одну инструкцию на точность и понятность."),
            (9, "Обратная связь", "Собрать предложения пользователей и передать краткий отчёт."),
            (10, "Разбор типовой проблемы", "Подготовить решение одной повторяющейся проблемы."),
            (11, "Проверка уведомлений", "Проверить корректность уведомлений бота."),
            (12, "Улучшение поддержки", "Предложить конкретное улучшение процесса поддержки."),
            (13, "Проверка локализации", "Проверить тексты интерфейса на опечатки."),
            (14, "Тест команды бота", "Проверить одну публичную команду и описать результат."),
            (15, "Отчёт по активности", "Подготовить краткий отчёт о частых вопросах пользователей."),
            (16, "Безопасность аккаунтов", "Составить памятку по безопасному использованию аккаунта."),
            (17, "Проверка правил чата", "Передать владельцу спорные случаи для проверки."),
            (18, "Документация", "Улучшить один раздел внутренней документации."),
            (19, "Предложение улучшения", "Предложить одно обоснованное улучшение FrostVPN."),
            (20, "Итоговый отчёт", "Подготовить сводку выполненной работы за неделю."),
        ])

        c.execute("""
            CREATE TABLE IF NOT EXISTS chat_moderation_warnings (
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                warnings INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(chat_id, user_id)
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS chat_moderation_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                event TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

async def rules_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat and update.effective_chat.type in ("group", "supergroup"):
        await update.effective_message.reply_text(_RULES_TEXT)

RANK_REQUIREMENTS = {
    "trainee": (0, 0),
    "moderator": (5, 7),
    "admin": (10, 14),
    "senior_admin": (20, 30),
}

def evaluate_admin_promotion(user_id):
    with db_connection() as c:
        row = c.execute("SELECT role FROM app_admins WHERE user_id=?", (user_id,)).fetchone()
        if not row:
            return None
        current = row["role"] or "admin"
        order = ["trainee", "moderator", "admin", "senior_admin", "deputy_owner"]
        if current not in order or current == "deputy_owner":
            return None
        idx = order.index(current)
        if idx >= 3:
            return None
        next_role = order[idx + 1]
        required_tasks, required_days = RANK_REQUIREMENTS[next_role]
        tasks = c.execute(
            "SELECT COUNT(*) AS n FROM admin_task_completions WHERE user_id=? AND status='approved'",
            (user_id,),
        ).fetchone()["n"]
        days = c.execute(
            "SELECT COUNT(*) AS n FROM admin_activity_days WHERE user_id=? AND message_count>=3",
            (user_id,),
        ).fetchone()["n"]
        warnings = c.execute("""
            SELECT COUNT(*) AS n FROM chat_moderation_events
            WHERE user_id=? AND event IN ('warning','mute_1h','mute_24h')
              AND created_at >= ?
        """, (user_id, (datetime.now(timezone.utc) - timedelta(days=30)).isoformat())).fetchone()["n"]
        if tasks < required_tasks or days < required_days or warnings > 0:
            return None
        now = datetime.now(timezone.utc).isoformat()
        c.execute("UPDATE app_admins SET role=? WHERE user_id=?", (next_role, user_id))
        c.execute("""
            INSERT INTO admin_rank_history(user_id,old_role,new_role,reason,created_at)
            VALUES(?,?,?,?,?)
        """, (user_id, current, next_role, "approved_tasks_activity_clean_record", now))
    send_role_change_notification(user_id, current, next_role, int(os.getenv("FROST_OWNER_ID", "0") or 0) or None)
    return next_role

async def rank_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    with db_connection() as c:
        row = c.execute("SELECT role FROM app_admins WHERE user_id=?", (user.id,)).fetchone()
        if not row:
            await update.effective_message.reply_text("Эта команда доступна только команде FrostVPN.")
            return
        role = row["role"] or "admin"
        tasks = c.execute("SELECT COUNT(*) AS n FROM admin_task_completions WHERE user_id=? AND status='approved'", (user.id,)).fetchone()["n"]
        pending = c.execute("SELECT COUNT(*) AS n FROM admin_task_completions WHERE user_id=? AND status='pending'", (user.id,)).fetchone()["n"]
        days = c.execute("SELECT COUNT(*) AS n FROM admin_activity_days WHERE user_id=? AND message_count>=3", (user.id,)).fetchone()["n"]
        warnings = c.execute("SELECT COUNT(*) AS n FROM chat_moderation_events WHERE user_id=? AND event IN ('warning','mute_1h','mute_24h')", (user.id,)).fetchone()["n"]
    titles = {"trainee":"Стажёр","moderator":"Модератор","admin":"Администратор","senior_admin":"Старший администратор","deputy_owner":"Заместитель владельца"}
    await update.effective_message.reply_text(
        f"❄️ Твой ранг: {titles.get(role, role)}\n"
        f"✅ Подтверждённые задания: {tasks}\n"
        f"🕓 На проверке: {pending}\n"
        f"📅 Активных дней: {days}\n"
        f"⚠️ Зафиксированные нарушения: {warnings}\n"
        "Повышение требует заданий, активности и чистой дисциплины."
    )

async def tasks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return
    with db_connection() as c:
        rows = c.execute("SELECT task_id,title,description FROM admin_rank_tasks WHERE active=1 ORDER BY task_id").fetchall()
        completed = {r["task_id"]: r["status"] for r in c.execute("SELECT task_id,status FROM admin_task_completions WHERE user_id=?", (user.id,)).fetchall()}
    if not rows:
        await update.effective_message.reply_text("Сейчас заданий нет.")
        return
    lines = ["📋 Задания команды FrostVPN:"]
    for task in rows:
        status = completed.get(task["task_id"])
        marker = "✅ выполнено" if status == "approved" else ("🕓 на проверке" if status == "pending" else "▫️ доступно")
        lines.append(f"{task['task_id']}. {task['title']} — {marker}\n{task['description']}")
    lines.append("\nОтправь /taskdone НОМЕР после выполнения задания.")
    await update.effective_message.reply_text("\n\n".join(lines))

async def taskdone_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Использование: /taskdone НОМЕР")
        return
    task_id = int(context.args[0])
    now = datetime.now(timezone.utc).isoformat()
    with db_connection() as c:
        task = c.execute("SELECT task_id FROM admin_rank_tasks WHERE task_id=? AND active=1", (task_id,)).fetchone()
        admin = c.execute("SELECT 1 FROM app_admins WHERE user_id=?", (user.id,)).fetchone()
        if not admin or not task:
            await update.effective_message.reply_text("Задание или сотрудник не найдены.")
            return
        c.execute("""
            INSERT OR IGNORE INTO admin_task_completions(user_id,task_id,status,submitted_at)
            VALUES(?,?,'pending',?)
        """, (user.id, task_id, now))
        row = c.execute("SELECT status FROM admin_task_completions WHERE user_id=? AND task_id=?", (user.id, task_id)).fetchone()
        if row["status"] == "rejected":
            c.execute("""
                UPDATE admin_task_completions
                SET status='pending', submitted_at=?, reviewed_by=NULL, reviewed_at=NULL
                WHERE user_id=? AND task_id=? AND status='rejected'
            """, (now, user.id, task_id))
            row = {"status": "pending"}
    await update.effective_message.reply_text("Задание отправлено владельцу на проверку." if row["status"]=="pending" else "Это задание уже обработано.")

async def taskapprove_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    owner_id = int(os.getenv("FROST_OWNER_ID", "0") or 0)
    if not user or user.id != owner_id:
        await update.effective_message.reply_text("Команда доступна только владельцу.")
        return
    if len(context.args) < 2 or not all(x.isdigit() for x in context.args[:2]):
        await update.effective_message.reply_text("Использование: /taskapprove USER_ID TASK_ID")
        return
    target_id, task_id = map(int, context.args[:2])
    now = datetime.now(timezone.utc).isoformat()
    with db_connection() as c:
        cur = c.execute("""
            UPDATE admin_task_completions SET status='approved',reviewed_by=?,reviewed_at=?
            WHERE user_id=? AND task_id=? AND status='pending'
        """, (user.id, now, target_id, task_id))
    if cur.rowcount != 1:
        await update.effective_message.reply_text("Ожидающее задание не найдено.")
        return
    promoted = evaluate_admin_promotion(target_id)
    await update.effective_message.reply_text("Задание подтверждено." + (f" Автоматическое повышение: {promoted}." if promoted else ""))
    try:
        await context.bot.send_message(target_id, "✅ Твоё задание подтверждено." + (f" Новый ранг: {promoted}." if promoted else ""))
    except Exception:
        pass

async def warnings_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user or not update.effective_chat or not update.effective_message:
        return
    with db_connection() as c:
        row = c.execute(
            "SELECT warnings FROM chat_moderation_warnings WHERE chat_id=? AND user_id=?",
            (update.effective_chat.id, update.effective_user.id),
        ).fetchone()
    await update.effective_message.reply_text(
        f"⚠️ У тебя предупреждений: {row['warnings'] if row else 0}"
    )

async def welcome_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    if not message or not message.new_chat_members:
        return
    for member in message.new_chat_members:
        if member.is_bot:
            continue
        name = escape(member.first_name or "участник")
        await message.reply_text(WELCOME_TEXT.format(name=name))

async def moderate_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not message or not user or not chat or user.is_bot:
        return
    support_chat_id = int(os.getenv("FROST_SUPPORT_CHAT_ID", "0") or 0)
    if chat.id == support_chat_id and message.text and len(message.text.strip()) >= 12 and not message.text.startswith("/"):
        with db_connection() as c:
            if c.execute("SELECT 1 FROM app_admins WHERE user_id=?", (user.id,)).fetchone():
                today = datetime.now(timezone.utc).date().isoformat()
                c.execute("""
                    INSERT INTO admin_activity_days(user_id,activity_date,message_count)
                    VALUES(?,?,1)
                    ON CONFLICT(user_id,activity_date) DO UPDATE SET message_count=message_count+1
                """, (user.id, today))
    # Never moderate chat administrators or the group owner.
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        if member.status in ("administrator", "creator"):
            promoted = evaluate_admin_promotion(user.id) if chat.id == support_chat_id else None
            if promoted:
                try:
                    await context.bot.send_message(user.id, f"🎉 Автоматическое повышение! Твой новый ранг: {promoted}.")
                except Exception:
                    pass
            return
    except Exception as error:
        print(f"Moderation permission check failed: {error}")
        return

    now = time.time()
    recent = context.application.bot_data.setdefault("mod_recent_messages", {})
    user_key = (chat.id, user.id)
    history = [t for t in recent.get(user_key, []) if now - t < 10]
    history.append(now)
    recent[user_key] = history
    reason = None
    if len(history) >= 6:
        reason = "флуд: 6 сообщений за 10 секунд"
    elif message.text:
        previous = context.application.bot_data.setdefault("mod_last_text", {})
        normalized = " ".join(message.text.lower().split())
        old = previous.get(user_key)
        if normalized and old == normalized:
            repeats = context.application.bot_data.setdefault("mod_repeats", {})
            repeats[user_key] = repeats.get(user_key, 0) + 1
            if repeats[user_key] >= 2:
                reason = "повторяющиеся сообщения"
        else:
            context.application.bot_data.setdefault("mod_repeats", {})[user_key] = 0
        previous[user_key] = normalized

    if not reason:
        promoted = evaluate_admin_promotion(user.id) if chat.id == support_chat_id else None
        if promoted:
            try:
                await context.bot.send_message(user.id, f"🎉 Автоматическое повышение! Твой новый ранг: {promoted}.")
            except Exception:
                pass
        return

    try:
        await message.delete()
    except Exception as error:
        print(f"Could not delete moderated message: {error}")

    with db_connection() as c:
        c.execute("""
            INSERT INTO chat_moderation_warnings(chat_id,user_id,warnings,updated_at)
            VALUES(?,?,1,?)
            ON CONFLICT(chat_id,user_id) DO UPDATE SET
                warnings=warnings+1, updated_at=excluded.updated_at
        """, (chat.id, user.id, datetime.now(timezone.utc).isoformat()))
        row = c.execute(
            "SELECT warnings FROM chat_moderation_warnings WHERE chat_id=? AND user_id=?",
            (chat.id, user.id),
        ).fetchone()
        count = int(row["warnings"])
        c.execute("""
            INSERT INTO chat_moderation_events(chat_id,user_id,event,reason,created_at)
            VALUES(?,?,?,?,?)
        """, (chat.id, user.id, "warning", reason, datetime.now(timezone.utc).isoformat()))

    punishment = "⚠️ Предупреждение"
    if count == 3:
        try:
            await context.bot.restrict_chat_member(
                chat.id, user.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=datetime.now(timezone.utc) + timedelta(hours=1),
            )
            punishment = "🔇 Мут на 1 час"
            event = "mute_1h"
        except Exception as error:
            print(f"Could not apply 1h mute: {error}")
            event = "mute_failed"
    elif count >= 4:
        try:
            await context.bot.restrict_chat_member(
                chat.id, user.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=datetime.now(timezone.utc) + timedelta(hours=24),
            )
            punishment = "🔇 Мут на 24 часа"
            event = "mute_24h"
        except Exception as error:
            print(f"Could not apply 24h mute: {error}")
            event = "mute_failed"
    else:
        event = "warning"

    with db_connection() as c:
        c.execute("""
            INSERT INTO chat_moderation_events(chat_id,user_id,event,reason,created_at)
            VALUES(?,?,?,?,?)
        """, (chat.id, user.id, event, reason, datetime.now(timezone.utc).isoformat()))

    await context.bot.send_message(
        chat_id=chat.id,
        text=f"{punishment}: {user.mention_html()}\nПричина: {reason}\nВсего предупреждений: {count}",
        parse_mode=ParseMode.HTML,
    )

async def subscription_monitor(application):
    """Expire demo records and send at most one reminder per expiry."""
    while True:
        try:
            now = datetime.now(timezone.utc)
            with db_connection() as connection:
                expire_pending_test_payments(connection, now)
                rows = connection.execute(
                    "SELECT user_id, expires_at FROM users WHERE active=1 AND expires_at IS NOT NULL"
                ).fetchall()
            for row in rows:
                try:
                    expiry = datetime.fromisoformat(row["expires_at"])
                    if expiry.tzinfo is None:
                        expiry = expiry.replace(tzinfo=timezone.utc)
                except (ValueError, TypeError):
                    continue
                remaining = (expiry - now).total_seconds()
                if remaining > 86400:
                    continue
                kind = "expired" if remaining <= 0 else "reminder"
                with db_connection() as connection:
                    # Recheck the record under the write lock: it may have been extended.
                    connection.execute("BEGIN IMMEDIATE")
                    current = connection.execute(
                        "SELECT active, expires_at FROM users WHERE user_id=?", (row["user_id"],)
                    ).fetchone()
                    if not current or not current["active"] or current["expires_at"] != row["expires_at"]:
                        continue
                    connection.execute("""
                        CREATE TABLE IF NOT EXISTS subscription_events (
                            user_id INTEGER NOT NULL, expires_at TEXT NOT NULL,
                            kind TEXT NOT NULL, PRIMARY KEY(user_id, expires_at, kind)
                        )
                    """)
                    inserted = connection.execute(
                        "INSERT OR IGNORE INTO subscription_events VALUES (?,?,?)",
                        (row["user_id"], row["expires_at"], kind)
                    ).rowcount
                    if not inserted:
                        continue
                    if kind == "expired":
                        connection.execute("UPDATE users SET active=0 WHERE user_id=?", (row["user_id"],))
                if kind == "expired":
                    title = "Тестовая подписка завершена"
                    message = "Срок тестовой записи FrostVPN истёк. Запись отключена."
                else:
                    title = "Скоро закончится тестовая подписка"
                    message = "До окончания тестовой записи FrostVPN осталось менее 24 часов."
                await send_user_notification(application.bot, row["user_id"], "subscription", title, message)
        except Exception as error:
            print(f"Subscription monitor error: {error}")
        await asyncio.sleep(60)


async def notification_delivery_monitor(application):
    """Deliver queued Telegram notifications with bounded retries."""
    while True:
        try:
            with db_connection() as connection:
                rows = connection.execute(
                    """
                    SELECT id, user_id, title, message
                    FROM notification_delivery_queue
                    WHERE sent_at IS NULL AND attempts < 5
                    ORDER BY id ASC LIMIT 20
                    """
                ).fetchall()
            for row in rows:
                with db_connection() as connection:
                    preference = connection.execute(
                        "SELECT telegram_enabled FROM notification_preferences WHERE user_id = ?",
                        (row["user_id"],),
                    ).fetchone()
                    if not preference or not preference["telegram_enabled"]:
                        connection.execute(
                            "UPDATE notification_delivery_queue SET sent_at = ?, last_error = ? WHERE id = ?",
                            (datetime.now(timezone.utc).isoformat(), "Skipped: Telegram notifications disabled", row["id"]),
                        )
                        continue
                    connection.execute(
                        "UPDATE notification_delivery_queue SET attempts = attempts + 1 WHERE id = ? AND sent_at IS NULL",
                        (row["id"],),
                    )
                try:
                    await application.bot.send_message(
                        chat_id=row["user_id"],
                        text=f"{row['title']}\n\n{row['message']}",
                    )
                except Exception as error:
                    with db_connection() as connection:
                        connection.execute(
                            "UPDATE notification_delivery_queue SET last_error = ? WHERE id = ?",
                            (str(error)[:500], row["id"]),
                        )
                    print(f"Queued Telegram notification {row['id']} failed: {error}")
                else:
                    with db_connection() as connection:
                        connection.execute(
                            "UPDATE notification_delivery_queue SET sent_at = ?, last_error = NULL WHERE id = ?",
                            (datetime.now(timezone.utc).isoformat(), row["id"]),
                        )
        except Exception as error:
            print(f"Notification delivery monitor error: {error}")
        await asyncio.sleep(5)


async def start_subscription_monitor(application):
    application.bot_data["subscription_monitor"] = asyncio.create_task(subscription_monitor(application))
    application.bot_data["notification_delivery_monitor"] = asyncio.create_task(notification_delivery_monitor(application))


async def stop_subscription_monitor(application):
    for task_name in ("subscription_monitor", "notification_delivery_monitor"):
        task = application.bot_data.get(task_name)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


def main():
    """Initialize storage and start the Telegram bot."""
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable is required.")

    init_db()
    init_moderation_db()
    with db_connection() as c:
        ensure_ticket_claims(c)

    application = Application.builder().token(BOT_TOKEN).post_init(start_subscription_monitor).post_stop(stop_subscription_monitor).build()
    application.add_handler(CommandHandler("reply", support_reply))
    application.add_handler(CommandHandler("rules", rules_command))
    application.add_handler(CommandHandler("warnings", warnings_command))
    application.add_handler(CommandHandler("rank", rank_command))
    application.add_handler(CommandHandler("tasks", tasks_command))
    application.add_handler(CommandHandler("taskdone", taskdone_command))
    application.add_handler(CommandHandler("taskapprove", taskapprove_command))
    application.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, welcome_new_members))
    application.add_handler(MessageHandler(filters.ChatType.GROUPS & ~filters.COMMAND, moderate_group_message))
    from giveaways import register as register_giveaways
    register_giveaways(application, db_connection, os.getenv("FROST_OWNER_ID", "").strip())
    global community_referral, community_profile
    from community import register as register_community
    community_referral, community_profile = register_community(application, db_connection, os.getenv("FROST_OWNER_ID", "").strip())
    from admin_tools import register as register_admin_tools
    register_admin_tools(application, db_connection, os.getenv("FROST_OWNER_ID", "").strip())
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CallbackQueryHandler(menu_callback, pattern=r"^menu:"))
    application.add_handler(CallbackQueryHandler(admin_invitation_callback, pattern=r"^admin_invite:"))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("subscribe", subscribe))
    application.add_handler(
        CommandHandler("my_subscription", my_subscription)
    )
    application.add_handler(
        CommandHandler("cancel_subscription", cancel_subscription)
    )

    from threading import Thread
    Thread(target=run_api, daemon=True).start()

    print("FrostVPN Telegram bot is starting (polling).")
    # Python 3.14 no longer creates a default event loop implicitly.
    # python-telegram-bot 21.x run_polling() expects one to exist.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    application.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()