import os
import json
import hmac
import hashlib
import sqlite3
import time
from datetime import datetime, timezone
from calendar import monthrange
from urllib.parse import parse_qsl

from flask import Flask, jsonify, request

# FROST VPN API 4.2 - monthly traffic quota reset
VERSION = "4.2"

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB = os.getenv("DB_PATH", os.path.join(BASE_DIR, "frostvpn.db"))
BOT_TOKEN = os.getenv("BOT_TOKEN")
APP_ORIGIN = "https://antonikjl72010-coder.github.io"


def db_connect():
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db_connect() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                token TEXT UNIQUE,
                active INTEGER DEFAULT 0
            )
        """)
        columns = {
            row["name"]
            for row in con.execute("PRAGMA table_info(users)").fetchall()
        }
        if "plan" not in columns:
            con.execute("ALTER TABLE users ADD COLUMN plan TEXT NOT NULL DEFAULT 'free'")
        if "started_at" not in columns:
            con.execute("ALTER TABLE users ADD COLUMN started_at TEXT")
        if "expires_at" not in columns:
            con.execute("ALTER TABLE users ADD COLUMN expires_at TEXT")
        if "quota_gb" not in columns:
            con.execute("ALTER TABLE users ADD COLUMN quota_gb INTEGER NOT NULL DEFAULT 30")
        if "used_bytes" not in columns:
            con.execute("ALTER TABLE users ADD COLUMN used_bytes INTEGER NOT NULL DEFAULT 0")
        if "last_reset_month" not in columns:
            con.execute("ALTER TABLE users ADD COLUMN last_reset_month TEXT")


def register_user(user_id):
    import secrets
    with db_connect() as con:
        con.execute("""
            INSERT OR IGNORE INTO users
                (user_id, token, active, plan)
            VALUES (?, ?, 0, 'free')
        """, (user_id, secrets.token_urlsafe(32)))


def get_subscription(user_id):
    with db_connect() as con:
        row = con.execute("""
            SELECT active, plan, started_at, expires_at, quota_gb,
                   used_bytes, last_reset_month
            FROM users WHERE user_id = ?
        """, (user_id,)).fetchone()

        if row is None:
            return None

        # Reset the monthly quota on the 30th. In February, use its last day.
        now = datetime.now(timezone.utc)
        reset_day = min(30, monthrange(now.year, now.month)[1])
        reset_month = now.strftime("%Y-%m")
        used_bytes = row["used_bytes"]
        last_reset_month = row["last_reset_month"]

        if now.day >= reset_day and last_reset_month != reset_month:
            con.execute("""
                UPDATE users
                SET used_bytes = 0, last_reset_month = ?
                WHERE user_id = ?
            """, (reset_month, user_id))
            used_bytes = 0

        active = bool(row["active"])
        expires_at = row["expires_at"]

        if active and expires_at:
            try:
                expiry = datetime.fromisoformat(expires_at)
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                if now >= expiry.astimezone(timezone.utc):
                    con.execute(
                        "UPDATE users SET active = 0 WHERE user_id = ?",
                        (user_id,)
                    )
                    active = False
            except ValueError:
                app.logger.warning("Invalid expires_at for user %s", user_id)

        return {
            "active": active,
            "status": "active" if active else "inactive",
            "plan": row["plan"] or "free",
            "started_at": row["started_at"],
            "expires_at": expires_at,
            "duration_years": 5,
            "quota_gb": row["quota_gb"],
            "used_gb": round(used_bytes / (1024 ** 3), 3),
            "remaining_gb": round(max(0, row["quota_gb"] - used_bytes / (1024 ** 3)), 3),
            "last_reset_month": reset_month if last_reset_month == reset_month or now.day >= reset_day else last_reset_month
        }


@app.after_request
def add_cors(response):
    origin = request.headers.get("Origin")
    if origin == APP_ORIGIN:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Vary"] = "Origin"
    return response


def verify_telegram_data(init_data):
    if not BOT_TOKEN or not init_data:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return None

        auth_date = int(pairs.get("auth_date", "0"))
        now = int(time.time())
        if auth_date <= 0 or now - auth_date > 86400 or auth_date > now + 60:
            return None

        check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(pairs.items())
        )
        secret_key = hmac.new(
            b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256
        ).digest()
        calculated_hash = hmac.new(
            secret_key, check_string.encode(), hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(calculated_hash, received_hash):
            return None

        user = json.loads(pairs["user"])
        return user if isinstance(user, dict) else None
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


@app.route("/")
def home():
    return jsonify({
        "service": "Frost VPN API",
        "version": VERSION,
        "status": "online",
        "vpn_server": "not_connected"
    })


@app.route("/health")
def health():
    try:
        with db_connect() as con:
            con.execute("SELECT 1")
        return jsonify({
            "status": "ok",
            "version": VERSION,
            "database": "connected",
            "vpn_server": "not_connected"
        })
    except sqlite3.Error:
        app.logger.exception("Database error")
        return jsonify({"status": "error", "database": "unavailable"}), 500


@app.route("/webapp/me", methods=["POST", "OPTIONS"])
def webapp_profile():
    if request.method == "OPTIONS":
        return "", 204

    data = request.get_json(silent=True) or {}
    user = verify_telegram_data(data.get("initData", ""))
    if not user:
        return jsonify({
            "status": "unauthorized",
            "message": "Telegram authentication failed"
        }), 401

    user_id = user.get("id")
    if not isinstance(user_id, int) or user_id <= 0:
        return jsonify({"status": "unauthorized"}), 401

    try:
        register_user(user_id)
        subscription = get_subscription(user_id)
    except sqlite3.Error:
        app.logger.exception("Database error")
        return jsonify({
            "status": "error",
            "message": "Database unavailable"
        }), 500

    active = subscription["active"]
    return jsonify({
        "status": "ok",
        "version": VERSION,
        "user": {
            "id": user_id,
            "first_name": user.get("first_name", ""),
            "last_name": user.get("last_name", ""),
            "username": user.get("username", "")
        },
        "active": active,
        "subscription_active": active,
        "subscription": subscription,
        "vpn_server": "not_connected"
    })


@app.route("/subscription/<token>")
def check_subscription(token):
    if not token or len(token) > 256:
        return jsonify({"status": "not_found"}), 404

    try:
        with db_connect() as con:
            row = con.execute(
                "SELECT user_id FROM users WHERE token = ?", (token,)
            ).fetchone()
        if row is None:
            return jsonify({
                "status": "not_found",
                "message": "Подписка не найдена"
            }), 404

        subscription = get_subscription(row["user_id"])
    except sqlite3.Error:
        app.logger.exception("Database error")
        return jsonify({"status": "error"}), 500

    return jsonify({
        **subscription,
        "message": "Подписка активна" if subscription["active"] else "Подписка неактивна",
        "vpn_server": "not_connected"
    })


init_db()
