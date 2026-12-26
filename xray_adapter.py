"""VLESS credential and URI helpers for FrostVPN.

This module deliberately does not install or reload Xray. The control plane can
issue a stable per-user UUID and build a client URI only after a real node has
been configured and verified by its operator.
"""
import json
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from urllib.parse import quote, urlencode


SERVER_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class VlessProvisioningError(ValueError):
    """Raised when a subscription cannot safely receive a VLESS profile."""


def ensure_vpn_credentials_schema(connection):
    """Create the per-user credential store; UUIDs are unique across users."""
    connection.execute("""
        CREATE TABLE IF NOT EXISTS vpn_credentials (
            user_id INTEGER PRIMARY KEY,
            client_uuid TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            revoked_at TEXT
        )
    """)


def _parse_utc(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def get_or_create_client_uuid(connection, user_id, now=None):
    """Return one stable UUID per user, creating it only when absent/revoked."""
    if not isinstance(user_id, int) or user_id <= 0:
        raise VlessProvisioningError("invalid_user_id")
    ensure_vpn_credentials_schema(connection)
    row = connection.execute(
        "SELECT client_uuid, revoked_at FROM vpn_credentials WHERE user_id=?",
        (user_id,),
    ).fetchone()
    if row and not row["revoked_at"]:
        try:
            return str(uuid.UUID(row["client_uuid"]))
        except (ValueError, TypeError, AttributeError):
            pass

    client_uuid = str(uuid.uuid4())
    created_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    connection.execute("""
        INSERT INTO vpn_credentials(user_id, client_uuid, created_at, revoked_at)
        VALUES (?, ?, ?, NULL)
        ON CONFLICT(user_id) DO UPDATE SET
            client_uuid=excluded.client_uuid,
            created_at=excluded.created_at,
            revoked_at=NULL
    """, (user_id, client_uuid, created_at))
    return client_uuid


def revoke_client_uuid(connection, user_id, now=None):
    ensure_vpn_credentials_schema(connection)
    revoked_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    connection.execute(
        "UPDATE vpn_credentials SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
        (revoked_at, user_id),
    )


def build_vless_reality_uri(client_uuid, server, label="FrostVPN"):
    """Build a VLESS Reality/TCP URI from explicit, operator-owned node settings."""
    try:
        client_uuid = str(uuid.UUID(client_uuid))
    except (ValueError, TypeError, AttributeError):
        raise VlessProvisioningError("invalid_client_uuid")

    code = server.get("code", "")
    host = server.get("host", "")
    port = server.get("port")
    public_key = server.get("public_key", "")
    sni = server.get("sni", "")
    short_id = server.get("short_id", "")
    if not SERVER_CODE_RE.fullmatch(str(code)):
        raise VlessProvisioningError("invalid_server_code")
    if not isinstance(host, str) or not host.strip() or len(host) > 253:
        raise VlessProvisioningError("server_host_not_configured")
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise VlessProvisioningError("server_port_not_configured")
    if not isinstance(public_key, str) or not public_key.strip():
        raise VlessProvisioningError("reality_public_key_not_configured")
    if not isinstance(sni, str) or not sni.strip() or len(sni) > 253:
        raise VlessProvisioningError("reality_sni_not_configured")
    if not isinstance(short_id, str) or not re.fullmatch(r"[0-9a-fA-F]{2,16}", short_id):
        raise VlessProvisioningError("reality_short_id_not_configured")

    params = urlencode({
        "type": "tcp",
        "security": "reality",
        "pbk": public_key.strip(),
        "fp": "chrome",
        "sni": sni.strip(),
        "sid": short_id.lower(),
        "encryption": "none",
    })
    safe_label = quote(str(label or "FrostVPN")[:64], safe="-_.")
    return f"vless://{client_uuid}@{host.strip()}:{port}?{params}#{safe_label}"


def issue_user_vless_uri(connection, user_id, server, now=None):
    """Issue a profile only for an active, unexpired account and online node."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)

    account = connection.execute(
        "SELECT active, expires_at FROM users WHERE user_id=?",
        (user_id,),
    ).fetchone()
    if not account or not account["active"]:
        raise VlessProvisioningError("subscription_inactive")
    expiry = _parse_utc(account["expires_at"])
    if not expiry or expiry <= current:
        raise VlessProvisioningError("subscription_expired")

    if server.get("status") != "online" or not server.get("enabled"):
        raise VlessProvisioningError("server_unavailable")

    client_uuid = get_or_create_client_uuid(connection, user_id, current)
    return build_vless_reality_uri(client_uuid, server, f"FrostVPN-{server['code']}")
