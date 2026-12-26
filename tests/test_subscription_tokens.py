import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

from subscription_tokens import (
    find_user_by_subscription_token,
    revoke_subscription_token,
    rotate_subscription_token,
)


class SubscriptionTokenTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""
            CREATE TABLE users (
                user_id INTEGER PRIMARY KEY,
                active INTEGER NOT NULL,
                plan TEXT,
                expires_at TEXT
            )
        """)
        self.now = datetime(2026, 12, 27, tzinfo=timezone.utc)
        self.db.execute(
            "INSERT INTO users VALUES (?,?,?,?)",
            (123, 1, "test", (self.now + timedelta(days=7)).isoformat()),
        )

    def test_rotated_token_resolves_only_to_its_user(self):
        token = rotate_subscription_token(self.db, 123, self.now)
        row = find_user_by_subscription_token(self.db, token)
        self.assertEqual(row["user_id"], 123)
        self.assertEqual(row["plan"], "test")

    def test_rotation_invalidates_previous_token(self):
        old_token = rotate_subscription_token(self.db, 123, self.now)
        new_token = rotate_subscription_token(self.db, 123, self.now + timedelta(minutes=1))
        self.assertNotEqual(old_token, new_token)
        self.assertIsNone(find_user_by_subscription_token(self.db, old_token))
        self.assertEqual(find_user_by_subscription_token(self.db, new_token)["user_id"], 123)

    def test_revocation_invalidates_token(self):
        token = rotate_subscription_token(self.db, 123, self.now)
        revoke_subscription_token(self.db, 123, self.now + timedelta(minutes=1))
        self.assertIsNone(find_user_by_subscription_token(self.db, token))

    def test_unknown_or_short_tokens_are_rejected(self):
        self.assertIsNone(find_user_by_subscription_token(self.db, "short"))
        self.assertIsNone(find_user_by_subscription_token(self.db, "x" * 50))


if __name__ == "__main__":
    unittest.main()
