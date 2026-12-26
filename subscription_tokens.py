"""Opaque, revocable per-user subscription links for FrostVPN."""
import hashlib
import secrets
from datetime import datetime, timezone


def ensure_subscription_tokens_schema(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS subscription_tokens (
            user_id INTEGER PRIMARY KEY,
            token_hash TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL,
            rotated_at TEXT NOT NULL,
            revoked_at TEXT
        )
    """)
    connection.execute("""
        CREATE INDEX IF NOT EXISTS idx_subscription_tokens_hash
        ON subscription_tokens(token_hash)
    """)


def _hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def get_or_create_subscription_token(connection, user_id, now=None):
    """Return an existing plaintext token only if retained; otherwise create one.

    Plaintext tokens are intentionally not stored. The caller receives a new token
    only at creation/rotation time, so this function uses a separate link secret
    table design and returns the token only when it is first created.
    """
    ensure_subscription_tokens_schema(connection)
    row = connection.execute(
        "SELECT token_hash, revoked_at FROM subscription_tokens WHERE user_id=?",
        (user_id,),
    ).fetchone()
    if row and not row["revoked_at"]:
        return None

    token = secrets.token_urlsafe(32)
    now_text = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    connection.execute("""
        INSERT INTO subscription_tokens(user_id, token_hash, created_at, rotated_at, revoked_at)
        VALUES (?, ?, ?, ?, NULL)
        ON CONFLICT(user_id) DO UPDATE SET
            token_hash=excluded.token_hash,
            created_at=excluded.created_at,
            rotated_at=excluded.rotated_at,
            revoked_at=NULL
    """, (user_id, _hash_token(token), now_text, now_text))
    return token


def rotate_subscription_token(connection, user_id, now=None):
    ensure_subscription_tokens_schema(connection)
    token = secrets.token_urlsafe(32)
    now_text = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    connection.execute("""
        INSERT INTO subscription_tokens(user_id, token_hash, created_at, rotated_at, revoked_at)
        VALUES (?, ?, ?, ?, NULL)
        ON CONFLICT(user_id) DO UPDATE SET
            token_hash=excluded.token_hash,
            rotated_at=excluded.rotated_at,
            revoked_at=NULL
    """, (user_id, _hash_token(token), now_text, now_text))
    return token


def revoke_subscription_token(connection, user_id, now=None):
    ensure_subscription_tokens_schema(connection)
    now_text = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    connection.execute(
        "UPDATE subscription_tokens SET revoked_at=?, token_hash=? WHERE user_id=? AND revoked_at IS NULL",
        (now_text, _hash_token(secrets.token_urlsafe(32)), user_id),
    )


def find_user_by_subscription_token(connection, token):
    if not isinstance(token, str) or not 32 <= len(token) <= 128:
        return None
    ensure_subscription_tokens_schema(connection)
    return connection.execute("""
        SELECT u.user_id, u.active, u.plan, u.expires_at
        FROM subscription_tokens t
        JOIN users u ON u.user_id=t.user_id
        WHERE t.token_hash=? AND t.revoked_at IS NULL
        LIMIT 1
    """, (_hash_token(token),)).fetchone()
