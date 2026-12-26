"""Frost VPN API.

Provides Telegram Mini App authentication and subscription metadata.
Traffic counters are reset lazily on the first API request on/after
the monthly reset date. Real traffic measurement requires a VPN server.
"""

import hashlib
import hmac
import json
import os
import sqlite3
import time
from calendar import monthrange
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import parse_qsl
from urllib.request import Request, urlopen
from urllib.error import URLError, HTTPError

from flask import Flask, jsonify, request


VERSION = "4.3"
APP_ORIGIN = "https://antonikjl72010-coder.github.io"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("DB_PATH", os.path.join(BASE_DIR, "frostvpn.db"))
BOT_TOKEN = os.getenv("BOT_TOKEN")
TRAFFIC_QUOTA_GB = 30

app = Flask(__name__)


@contextmanager
def db_connection():
    """Open a database connection and always close it."""
    connection = sqlite3.connect(DB_PATH, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def init_db():
    """Create the users table and add columns from newer versions."""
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


def register_user(user_id):
    """Create a user record without changing an existing subscription."""
    import secrets

    with db_connection() as connection:
        connection.execute(
            """
            INSERT OR IGNORE INTO users (user_id, token, active, plan)
            VALUES (?, ?, 0, 'free')
            """,
            (user_id, secrets.token_urlsafe(32)),
        )


def reset_monthly_traffic(connection, user_id, row, now):
    """Reset the traffic counter once the monthly reset date is reached."""
    reset_day = min(30, monthrange(now.year, now.month)[1])
    reset_month = now.strftime("%Y-%m")
    last_reset_month = row["last_reset_month"]
    used_bytes = max(0, row["used_bytes"] or 0)

    if now.day >= reset_day and last_reset_month != reset_month:
        connection.execute(
            """
            UPDATE users
            SET used_bytes = 0, last_reset_month = ?
            WHERE user_id = ?
            """,
            (reset_month, user_id),
        )
        used_bytes = 0

    return used_bytes, reset_month, reset_day


def get_subscription(user_id):
    """Return subscription details and apply a due traffic reset."""
    now = datetime.now(timezone.utc)

    with db_connection() as connection:
        row = connection.execute(
            """
            SELECT active, plan, started_at, expires_at, quota_gb,
                   used_bytes, last_reset_month
            FROM users
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()

        if row is None:
            return None

        used_bytes, reset_month, reset_day = reset_monthly_traffic(
            connection, user_id, row, now
        )

        active = bool(row["active"])
        expires_at = row["expires_at"]

        if active and expires_at:
            try:
                expiry = datetime.fromisoformat(expires_at)
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)

                if now >= expiry.astimezone(timezone.utc):
                    connection.execute(
                        "UPDATE users SET active = 0 WHERE user_id = ?",
                        (user_id,),
                    )
                    active = False
            except ValueError:
                app.logger.warning(
                    "Invalid expires_at for user %s", user_id
                )

        quota_gb = row["quota_gb"] or TRAFFIC_QUOTA_GB
        used_gb = used_bytes / (1024 ** 3)

        return {
            "active": active,
            "status": "active" if active else "inactive",
            "plan": row["plan"] or "free",
            "started_at": row["started_at"],
            "expires_at": expires_at,
            "duration_years": 5,
            "quota_gb": quota_gb,
            "used_gb": round(used_gb, 3),
            "remaining_gb": round(max(0, quota_gb - used_gb), 3),
            "traffic_reset_rule": (
                "30-го числа каждого месяца; в феврале — в последний день"
            ),
            "last_reset_month": row["last_reset_month"] or None,
            "reset_day_this_month": reset_day,
        }


@app.after_request
def add_cors(response):
    """Allow requests from the published Mini App origin."""
    origin = request.headers.get("Origin")
    if origin == APP_ORIGIN:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Vary"] = "Origin"
    return response


def verify_telegram_data(init_data):
    """Validate Telegram Web App initData using the bot token."""
    if not BOT_TOKEN or not init_data:
        return None

    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return None

        auth_date = int(pairs.get("auth_date", "0"))
        current_time = int(time.time())

        if (
            auth_date <= 0
            or current_time - auth_date > 86400
            or auth_date > current_time + 60
        ):
            return None

        check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(pairs.items())
        )
        secret_key = hmac.new(
            b"WebAppData",
            BOT_TOKEN.encode(),
            hashlib.sha256,
        ).digest()
        calculated_hash = hmac.new(
            secret_key,
            check_string.encode(),
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        user = json.loads(pairs["user"])
        return user if isinstance(user, dict) else None

    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


@app.route("/")
def home():
    return jsonify(
        {
            "service": "Frost VPN API",
            "version": VERSION,
            "status": "online",
            "vpn_server": "not_connected",
        }
    )


SERVER_REGIONS = [
    {"id": "nl", "name": "Нидерланды", "flag": "🇳🇱", "region": "Европа", "kind": "primary"},
    {"id": "de", "name": "Германия", "flag": "🇩🇪", "region": "Европа", "kind": "primary"},
    {"id": "fi", "name": "Финляндия", "flag": "🇫🇮", "region": "Северная Европа", "kind": "primary"},
    {"id": "us", "name": "США", "flag": "🇺🇸", "region": "Северная Америка", "kind": "primary"},
    {"id": "pl", "name": "Польша", "flag": "🇵🇱", "region": "Центральная Европа", "kind": "backup"},
    {"id": "se", "name": "Швеция", "flag": "🇸🇪", "region": "Северная Европа", "kind": "backup"},
    {"id": "fr", "name": "Франция", "flag": "🇫🇷", "region": "Западная Европа", "kind": "backup"},
    {"id": "ch", "name": "Швейцария", "flag": "🇨🇭", "region": "Центральная Европа", "kind": "backup"},
    {"id": "gb", "name": "Великобритания", "flag": "🇬🇧", "region": "Западная Европа", "kind": "backup"},
    {"id": "ca", "name": "Канада", "flag": "🇨🇦", "region": "Северная Америка", "kind": "backup"},
    {"id": "jp", "name": "Япония", "flag": "🇯🇵", "region": "Восточная Азия", "kind": "backup"},
    {"id": "sg", "name": "Сингапур", "flag": "🇸🇬", "region": "Юго-Восточная Азия", "kind": "backup"},
]

_SERVER_STATUS_CACHE = {"checked_at": 0, "data": None}


def get_server_statuses():
    """Check only operator-configured node health URLs; never accepts URLs from users."""
    now = time.monotonic()
    cached = _SERVER_STATUS_CACHE["data"]
    if cached is not None and now - _SERVER_STATUS_CACHE["checked_at"] < 20:
        return cached

    try:
        configured = json.loads(os.getenv("FROSTVPN_NODES_JSON", "{}"))
        if not isinstance(configured, dict):
            configured = {}
    except (TypeError, json.JSONDecodeError):
        app.logger.warning("FROSTVPN_NODES_JSON is not valid JSON")
        configured = {}

    results = []
    for region in SERVER_REGIONS:
        node = configured.get(region["id"])
        health_url = node.get("health_url") if isinstance(node, dict) else None
        status = "not_configured"
        latency_ms = None

        if isinstance(health_url, str) and health_url.startswith("https://"):
            started = time.monotonic()
            try:
                req = Request(health_url, headers={"User-Agent": "FrostVPN-Monitor/1.0"})
                with urlopen(req, timeout=3) as response:
                    payload = json.loads(response.read(4096).decode("utf-8"))
                    if response.status == 200 and isinstance(payload, dict) and payload.get("status") in ("ok", "online"):
                        status = "online"
                    else:
                        status = "offline"
                latency_ms = round((time.monotonic() - started) * 1000)
            except (HTTPError, URLError, TimeoutError, ValueError, OSError):
                status = "offline"

        results.append({
            **region,
            "status": status,
            "latency_ms": latency_ms,
        })

    online = [item for item in results if item["status"] == "online"]
    recommended = online[0]["id"] if online else None
    data = {
        "status": "ok",
        "vpn_tunnel_connected": False,
        "automatic_failover": "not_available",
        "recommended_server": recommended,
        "servers": results,
        "checked_at": int(time.time()),
    }
    _SERVER_STATUS_CACHE["checked_at"] = now
    _SERVER_STATUS_CACHE["data"] = data
    return data


@app.route("/servers/status")
def servers_status():
    return jsonify(get_server_statuses())


@app.route("/health")
def health():
    try:
        with db_connection() as connection:
            connection.execute("SELECT 1")

        return jsonify(
            {
                "status": "ok",
                "version": VERSION,
                "database": "connected",
                "vpn_server": "not_connected",
            }
        )
    except sqlite3.Error:
        app.logger.exception("Database health check failed")
        return jsonify(
            {"status": "error", "database": "unavailable"}
        ), 500


@app.route("/webapp/me", methods=["POST", "OPTIONS"])
def webapp_profile():
    if request.method == "OPTIONS":
        return "", 204

    data = request.get_json(silent=True) or {}
    user = verify_telegram_data(data.get("initData", ""))

    if not user:
        return jsonify(
            {
                "status": "unauthorized",
                "message": "Telegram authentication failed",
            }
        ), 401

    user_id = user.get("id")
    if not isinstance(user_id, int) or user_id <= 0:
        return jsonify({"status": "unauthorized"}), 401

    try:
        register_user(user_id)
        subscription = get_subscription(user_id)
    except sqlite3.Error:
        app.logger.exception("Could not load Mini App profile")
        return jsonify(
            {
                "status": "error",
                "message": "Database unavailable",
            }
        ), 500

    active = subscription["active"]

    return jsonify(
        {
            "status": "ok",
            "version": VERSION,
            "user": {
                "id": user_id,
                "first_name": user.get("first_name", ""),
                "last_name": user.get("last_name", ""),
                "username": user.get("username", ""),
            },
            "active": active,
            "subscription_active": active,
            "subscription": subscription,
            "vpn_server": "not_connected",
        }
    )


@app.route("/subscription/<token>")
def check_subscription(token):
    if not token or len(token) > 256:
        return jsonify({"status": "not_found"}), 404

    try:
        with db_connection() as connection:
            row = connection.execute(
                "SELECT user_id FROM users WHERE token = ?",
                (token,),
            ).fetchone()

        if row is None:
            return jsonify(
                {
                    "status": "not_found",
                    "message": "Подписка не найдена",
                }
            ), 404

        subscription = get_subscription(row["user_id"])

    except sqlite3.Error:
        app.logger.exception("Could not check subscription")
        return jsonify({"status": "error"}), 500

    if subscription is None:
        return jsonify({"status": "not_found"}), 404

    return jsonify(
        {
            **subscription,
            "message": (
                "Подписка активна"
                if subscription["active"]
                else "Подписка неактивна"
            ),
            "vpn_server": "not_connected",
        }
    )


init_db()
