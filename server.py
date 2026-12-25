
import os
import json
import hmac
import hashlib
import sqlite3
import time
from urllib.parse import parse_qsl

from flask import Flask, jsonify, request

# ==========================================
# FROST VPN API 3.0
# ==========================================

VERSION = "3.0"

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB = os.getenv(
    "DB_PATH",
    os.path.join(BASE_DIR, "frostvpn.db")
)

BOT_TOKEN = os.getenv("BOT_TOKEN")
APP_ORIGIN = "https://antonikjl72010-coder.github.io"


# ==========================================
# DATABASE
# ==========================================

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


def register_user(user_id):
    import secrets

    with db_connect() as con:
        con.execute(
            """
            INSERT OR IGNORE INTO users
            (user_id, token, active)
            VALUES (?, ?, 0)
            """,
            (user_id, secrets.token_urlsafe(32))
        )


def get_subscription(user_id):
    with db_connect() as con:
        row = con.execute(
            "SELECT active FROM users WHERE user_id = ?",
            (user_id,)
        ).fetchone()

    return bool(row["active"]) if row else False


# ==========================================
# CORS
# ==========================================

@app.after_request
def add_cors(response):
    origin = request.headers.get("Origin")

    if origin == APP_ORIGIN:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Vary"] = "Origin"

    return response


# ==========================================
# TELEGRAM AUTH
# ==========================================

def verify_telegram_data(init_data):
    if not BOT_TOKEN or not init_data:
        return None

    try:
        pairs = dict(parse_qsl(
            init_data,
            keep_blank_values=True
        ))

        received_hash = pairs.pop("hash", None)

        if not received_hash:
            return None

        auth_date = int(pairs.get("auth_date", "0"))
        now = int(time.time())

        if auth_date <= 0 or now - auth_date > 86400:
            return None

        if auth_date > now + 60:
            return None

        check_string = "\n".join(
            f"{key}={value}"
            for key, value in sorted(pairs.items())
        )

        secret_key = hmac.new(
            b"WebAppData",
            BOT_TOKEN.encode(),
            hashlib.sha256
        ).digest()

        calculated_hash = hmac.new(
            secret_key,
            check_string.encode(),
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(
            calculated_hash,
            received_hash
        ):
            return None

        user = json.loads(pairs["user"])

        return user if isinstance(user, dict) else None

    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


# ==========================================
# ROUTES
# ==========================================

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

        return jsonify({
            "status": "error",
            "database": "unavailable"
        }), 500


@app.route(
    "/webapp/me",
    methods=["POST", "OPTIONS"]
)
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
        return jsonify({
            "status": "unauthorized"
        }), 401

    try:
        register_user(user_id)
        active = get_subscription(user_id)

    except sqlite3.Error:
        app.logger.exception("Database error")

        return jsonify({
            "status": "error",
            "message": "Database unavailable"
        }), 500

    status = "active" if active else "inactive"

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
        "subscription": {
            "status": status,
            "active": active
        },
        "vpn_server": "not_connected"
    })


@app.route("/subscription/<token>")
def check_subscription(token):

    if not token or len(token) > 256:
        return jsonify({
            "status": "not_found"
        }), 404

    try:
        with db_connect() as con:
            row = con.execute(
                "SELECT active FROM users WHERE token = ?",
                (token,)
            ).fetchone()

    except sqlite3.Error:
        app.logger.exception("Database error")

        return jsonify({
            "status": "error"
        }), 500

    if row is None:
        return jsonify({
            "status": "not_found",
            "message": "Подписка не найдена"
        }), 404

    if not row["active"]:
        return jsonify({
            "status": "inactive",
            "message": "Подписка отключена"
        })

    return jsonify({
        "status": "active",
        "message": "Подписка активна",
        "vpn_server": "not_connected"
    })


# ==========================================
# INITIALIZATION
# ==========================================

init_db()
