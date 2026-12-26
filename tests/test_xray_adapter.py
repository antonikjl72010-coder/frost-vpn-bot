import sqlite3
import unittest
import uuid
from datetime import datetime, timedelta, timezone

from xray_adapter import (
    VlessProvisioningError,
    build_vless_reality_uri,
    get_or_create_client_uuid,
    issue_user_vless_uri,
)


class VlessAdapterTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""
            CREATE TABLE users (
                user_id INTEGER PRIMARY KEY,
                active INTEGER NOT NULL DEFAULT 0,
                expires_at TEXT
            )
        """)
        self.now = datetime(2026, 12, 27, tzinfo=timezone.utc)
        self.server = {
            "code": "de-1", "host": "vpn.example.net", "port": 443,
            "public_key": "test-public-key", "sni": "www.example.net",
            "short_id": "a1b2c3d4", "status": "online", "enabled": 1,
        }

    def test_uuid_is_stable_per_user_and_unique(self):
        first = get_or_create_client_uuid(self.db, 101, self.now)
        again = get_or_create_client_uuid(self.db, 101, self.now)
        other = get_or_create_client_uuid(self.db, 202, self.now)
        self.assertEqual(first, again)
        self.assertNotEqual(first, other)
        self.assertEqual(str(uuid.UUID(first)), first)

    def test_inactive_or_expired_subscription_is_rejected(self):
        self.db.execute("INSERT INTO users VALUES (1, 0, ?)", ((self.now + timedelta(days=2)).isoformat(),))
        with self.assertRaisesRegex(VlessProvisioningError, "subscription_inactive"):
            issue_user_vless_uri(self.db, 1, self.server, self.now)
        self.db.execute("UPDATE users SET active=1, expires_at=? WHERE user_id=1",
                        ((self.now - timedelta(seconds=1)).isoformat(),))
        with self.assertRaisesRegex(VlessProvisioningError, "subscription_expired"):
            issue_user_vless_uri(self.db, 1, self.server, self.now)

    def test_offline_server_is_rejected(self):
        self.db.execute("INSERT INTO users VALUES (1, 1, ?)", ((self.now + timedelta(days=2)).isoformat(),))
        offline = dict(self.server, status="offline")
        with self.assertRaisesRegex(VlessProvisioningError, "server_unavailable"):
            issue_user_vless_uri(self.db, 1, offline, self.now)

    def test_valid_profile_contains_user_uuid_and_reality_fields(self):
        self.db.execute("INSERT INTO users VALUES (1, 1, ?)", ((self.now + timedelta(days=2)).isoformat(),))
        uri = issue_user_vless_uri(self.db, 1, self.server, self.now)
        self.assertTrue(uri.startswith("vless://"))
        self.assertIn("@vpn.example.net:443?", uri)
        self.assertIn("security=reality", uri)
        self.assertIn("pbk=test-public-key", uri)

    def test_incomplete_node_is_rejected(self):
        with self.assertRaisesRegex(VlessProvisioningError, "reality_sni_not_configured"):
            build_vless_reality_uri(str(uuid.uuid4()), dict(self.server, sni=""))


if __name__ == "__main__":
    unittest.main()
