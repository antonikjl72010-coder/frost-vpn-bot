"""Public subscription links for FrostVPN client apps.

The opaque subscription token is stored only as a SHA-256 hash. The public
endpoint returns a standard base64-encoded subscription body; it does not
create VPN servers or activate accounts.
"""
import base64
import hashlib
import hmac
import secrets
from datetime import datetime, timezone

from flask import jsonify, request, Response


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
            existing = connection.execute(
                "SELECT token_hash FROM vpn_subscription_links WHERE user_id=?",
                (user["id"],),
            ).fetchone()
            if existing:
                token_hash = existing["token_hash"]
                # Existing links are intentionally not recoverable from the hash.
                # A new token is issued only when the user explicitly requests rotation.
                return jsonify({
                    "ok": True,
                    "link_exists": True,
                    "message": "Ссылка уже создана. Для повторного получения используйте сохранённую ссылку.",
                }), 200

            token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
            connection.execute(
                "INSERT INTO vpn_subscription_links(user_id,token_hash,created_at) VALUES(?,?,?)",
                (user["id"], token_hash, now.isoformat()),
            )
        return jsonify({
            "ok": True,
            "subscription_url": request.url_root.rstrip("/") + "/sub/" + token,
            "plan": account["plan"] or "free",
            "expires_at": account["expires_at"],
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
            for node in nodes:
                try:
                    profiles.append(issue_user_vless_uri(connection, link["user_id"], dict(node), now))
                except VlessProvisioningError:
                    continue

        if not profiles:
            return Response("No configured VPN servers available\n", status=503, content_type="text/plain; charset=utf-8")
        payload = base64.b64encode(("\n".join(profiles) + "\n").encode("utf-8")).decode("ascii")
        response = Response(payload, status=200, content_type="text/plain; charset=utf-8")
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Profile-Title"] = "FrostVPN"
        response.headers["Subscription-Userinfo"] = "upload=0; download=0; total=0; expire=0"
        return response
