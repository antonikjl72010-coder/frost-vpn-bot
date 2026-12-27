"""FrostVPN subscription links with operator-owned and external public profiles.

The opaque subscription token is stored only as a SHA-256 hash. External
profiles are imported from one fixed public source and are clearly identified
as third-party by response metadata; they are not provisioned as FrostVPN
servers and do not receive FrostVPN credentials.
"""
import base64
import hashlib
import json
import hmac
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from urllib.request import Request, urlopen

from flask import jsonify, request, Response


PUBLIC_SOURCE_URL = ""
PUBLIC_SOURCE_MAX_BYTES = 512 * 1024
PUBLIC_PROFILE_LIMIT = 250
PUBLIC_CACHE_TTL_SECONDS = 300
_PUBLIC_CACHE = {"checked_at": 0.0, "profiles": []}
_PUBLIC_CACHE_LOCK = threading.Lock()
_SUPPORTED_SCHEMES = (
    "vless://", "vmess://", "ss://", "shadowsocks://",
    "hysteria2://", "hy2://", "trojan://", "tuic://",
)


def _extract_public_profiles(raw_text):
    """Parse a raw or Base64-encoded share-link subscription without executing it."""
    text = (raw_text or "").lstrip("\ufeff").strip()
    if not text:
        return []

    lines = text.splitlines()
    if not any(line.strip().lower().startswith(_SUPPORTED_SCHEMES) for line in lines):
        compact = "".join(text.split())
        try:
            decoded = base64.b64decode(compact, validate=True).decode("utf-8-sig", errors="replace")
            if any(line.strip().lower().startswith(_SUPPORTED_SCHEMES) for line in decoded.splitlines()):
                lines = decoded.splitlines()
        except Exception:
            pass

    profiles = []
    seen = set()
    for raw_line in lines:
        line = raw_line.strip()
        if not line or len(line) > 8192:
            continue
        if not line.lower().startswith(_SUPPORTED_SCHEMES):
            continue
        if line in seen:
            continue
        seen.add(line)
        profiles.append(line)
        if len(profiles) >= PUBLIC_PROFILE_LIMIT:
            break
    return profiles


def _load_public_profiles(force=False):
    """Fetch RadarHub profiles with bounded response size and stale-cache fallback."""
    if True:  # Third-party nodes disabled; only operator-managed profiles are served.
        return []

    now = time.time()
    with _PUBLIC_CACHE_LOCK:
        if not force and now - _PUBLIC_CACHE["checked_at"] < PUBLIC_CACHE_TTL_SECONDS:
            return list(_PUBLIC_CACHE["profiles"])

        try:
            req = Request(
                PUBLIC_SOURCE_URL,
                headers={"User-Agent": "FrostVPN-Subscription/1.0", "Accept": "text/plain"},
                method="GET",
            )
            with urlopen(req, timeout=8) as response:
                raw = response.read(PUBLIC_SOURCE_MAX_BYTES + 1)
            if len(raw) > PUBLIC_SOURCE_MAX_BYTES:
                raise ValueError("public_subscription_too_large")
            text = raw.decode("utf-8-sig", errors="replace")
            profiles = _extract_public_profiles(text)
            if not profiles:
                raise ValueError("public_subscription_has_no_supported_profiles")
            _PUBLIC_CACHE["checked_at"] = now
            _PUBLIC_CACHE["profiles"] = profiles
            return list(profiles)
        except Exception:
            # Cool down failed refreshes and keep the last known good list.
            _PUBLIC_CACHE["checked_at"] = now
            if _PUBLIC_CACHE["profiles"]:
                return list(_PUBLIC_CACHE["profiles"])
            return []


def ensure_subscription_links_schema(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS vpn_subscription_links (
            user_id INTEGER PRIMARY KEY,
            token_hash TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            rotated_at TEXT
        )
    """)


def _active_account(connection, user_id, now):
    row = connection.execute(
        "SELECT active, plan, expires_at FROM users WHERE user_id=?",
        (user_id,),
    ).fetchone()
    if not row or not row["active"]:
        return None, "subscription_inactive"
    try:
        expiry = datetime.fromisoformat((row["expires_at"] or "").replace("Z", "+00:00"))
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        expiry = expiry.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None, "subscription_expiry_invalid"
    if expiry <= now:
        connection.execute("UPDATE users SET active=0 WHERE user_id=?", (user_id,))
        return None, "subscription_expired"
    return row, None


def register_subscription_routes(api, db_connection, verify_telegram_init_data):
    """Register authenticated link management and public subscription delivery."""

    @api.route("/webapp/vpn/subscription-link", methods=["POST", "OPTIONS"])
    def create_subscription_link():
        if request.method == "OPTIONS":
            return ("", 204)
        body = request.get_json(silent=True) or {}
        user = verify_telegram_init_data(body.get("initData", ""))
        if user is None:
            return jsonify({"error": "invalid_or_expired_init_data"}), 401

        now = datetime.now(timezone.utc)
        with db_connection() as connection:
            ensure_subscription_links_schema(connection)
            account, error = _active_account(connection, user["id"], now)
            if error:
                return jsonify({"error": error}), 403
            # Reissuing the link rotates its secret and immediately invalidates the previous URL.
            token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
            connection.execute("""
                INSERT INTO vpn_subscription_links(user_id,token_hash,created_at,rotated_at)
                VALUES(?,?,?,NULL)
                ON CONFLICT(user_id) DO UPDATE SET
                    token_hash=excluded.token_hash,
                    created_at=excluded.created_at,
                    rotated_at=excluded.created_at
            """, (user["id"], token_hash, now.isoformat()))
        subscription_url = request.url_root.rstrip("/") + "/sub/" + token
        # Best-effort Telegram delivery; failure does not invalidate the URL.
        bot_token = os.getenv("BOT_TOKEN", "").strip()
        notification_sent = False
        if bot_token:
            message = (
                "❄️ FrostVPN · ПЕРСОНАЛЬНАЯ ПОДПИСКА\n\n"
                "Твоя ссылка подписки готова:\n"
                + subscription_url
                + "\n\nДобавь её в совместимый VPN-клиент. "
                "Доступные конфигурации зависят от настроек администратора."
            )
            try:
                telegram_request = Request(
                    "https://api.telegram.org/bot" + bot_token + "/sendMessage",
                    data=json.dumps({
                        "chat_id": user["id"], "text": message,
                        "disable_web_page_preview": True,
                    }, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"}, method="POST",
                )
                with urlopen(telegram_request, timeout=6) as telegram_response:
                    telegram_result = json.loads(telegram_response.read().decode("utf-8"))
                notification_sent = bool(telegram_result.get("ok"))
            except Exception:
                notification_sent = False

        with db_connection() as connection:
            from manual_vless import ensure
            ensure(connection)
            regions = [row["region"] for row in connection.execute("SELECT DISTINCT region FROM manual_vless WHERE enabled=1 ORDER BY region")]
        return jsonify({
            "ok": True,
            "regions": regions,
            "subscription_url": subscription_url,
            "plan": account["plan"] or "free",
            "expires_at": account["expires_at"],
            "telegram_notification_sent": notification_sent,
        }), 201

    @api.route("/sub/<token>", methods=["GET"])
    def deliver_subscription(token):
        if not isinstance(token, str) or not 32 <= len(token) <= 128:
            return Response("Invalid subscription link\n", status=404, content_type="text/plain; charset=utf-8")
        supplied_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc)
        with db_connection() as connection:
            ensure_subscription_links_schema(connection)
            rows = connection.execute(
                "SELECT user_id,token_hash FROM vpn_subscription_links"
            ).fetchall()
            link = next((row for row in rows if hmac.compare_digest(supplied_hash, row["token_hash"])), None)
            if not link:
                return Response("Subscription not found\n", status=404, content_type="text/plain; charset=utf-8")
            account, error = _active_account(connection, link["user_id"], now)
            if error:
                return Response("Subscription inactive\n", status=403, content_type="text/plain; charset=utf-8")

            from manual_vless import profiles as manual_profiles
            region = request.args.get("region", "").strip().lower()
            if region and (len(region)>32 or not all(c.isascii() and (c.isalnum() or c in "-_") for c in region)):
                return Response("Invalid region\n", status=400, content_type="text/plain; charset=utf-8")
            manual = manual_profiles(connection, region or None)
            from xray_adapter import issue_user_vless_uri, VlessProvisioningError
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
            profiles = []
            for node in (nodes if not region else []):
                try:
                    profiles.append(issue_user_vless_uri(connection, link["user_id"], dict(node), now))
                except VlessProvisioningError:
                    continue

        profiles.extend(p for p in manual if p not in profiles)
        public_profiles = []
        # Keep FrostVPN-managed profiles first; public third-party profiles follow.
        seen_profiles = set(profiles)
        profiles.extend(profile for profile in public_profiles if profile not in seen_profiles)
        if not profiles:
            return Response("No VPN profiles are currently available\n", status=503, content_type="text/plain; charset=utf-8")

        payload = base64.b64encode(("\n".join(profiles) + "\n").encode("utf-8")).decode("ascii")
        response = Response(payload, status=200, content_type="text/plain; charset=utf-8")
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Profile-Title"] = "FrostVPN"
        response.headers["Profile-Update-Interval"] = "6"
        response.headers["Subscription-Userinfo"] = "upload=0; download=0; total=0; expire=0"
        response.headers["Announce"] = "FrostVPN"
        return response
