import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import main


class FrostVPNApiSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.db_path_patch = patch.object(main, "DB_PATH", str(Path(cls.temp_dir.name) / "frostvpn-test.db"))
        cls.db_path_patch.start()
        main.init_db()
        with main.db_connection() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS community_users (
                    user_id INTEGER PRIMARY KEY,
                    referrer INTEGER,
                    points INTEGER NOT NULL DEFAULT 0,
                    last_daily TEXT,
                    joined TEXT NOT NULL
                )
            """)
        def verify_test_init_data(value):
            if isinstance(value, str) and value.startswith("test-signed-data:"):
                try:
                    return {"id": int(value.rsplit(":", 1)[1])}
                except ValueError:
                    return None
            return None

        # The engagement route captures its verifier during app registration.
        cls.verify_patch = patch.object(
            main, "verify_telegram_init_data", side_effect=verify_test_init_data
        )
        cls.verify_patch.start()
        cls.app = main.create_api_app()
        cls.app.config.update(TESTING=True)
        cls.client = cls.app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls.verify_patch.stop()
        cls.db_path_patch.stop()
        cls.temp_dir.cleanup()

    def test_health_endpoint(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "ok")

    def test_changelog_endpoint(self):
        response = self.client.get("/changelog")
        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload["version"], main.APP_VERSION)
        self.assertTrue(payload["entries"])
        self.assertIn("items", payload["entries"][0])

    def test_changelog_options(self):
        response = self.client.options("/changelog")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(
            response.headers.get("Access-Control-Allow-Origin"),
            "https://antonikjl72010-coder.github.io",
        )

    def test_server_status_shape_without_configured_nodes(self):
        with patch.dict(os.environ, {"FROSTVPN_NODES_JSON": "{}"}):
            response = self.client.get("/servers/status")
        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload["summary"]["total"], 12)
        self.assertEqual(payload["summary"]["not_configured"], 12)
        self.assertFalse(payload["vpn_tunnel_connected"])
        self.assertIsNone(payload["recommended_server"])

    def test_miniapp_profile_rejects_missing_init_data(self):
        response = self.client.post("/webapp/me", json={"initData": ""})
        self.assertEqual(response.status_code, 401)

    def test_miniapp_profile_returns_stable_frost_id_stats_and_history(self):
        first = self.client.post(
            "/webapp/me", json={"initData": "test-signed-data:70005"}
        )
        self.assertEqual(first.status_code, 200)
        profile = first.get_json()["profile"]
        self.assertRegex(profile["frost_id"], r"^FROST-[A-F0-9]{8}$")
        self.assertGreaterEqual(profile["account_age_days"], 1)
        self.assertEqual(profile["stats"]["demo_orders"], 0)
        self.assertEqual(profile["stats"]["support_tickets"], 0)
        self.assertTrue(any(event["event_type"] == "account_created" for event in profile["events"]))
        second = self.client.post(
            "/webapp/me", json={"initData": "test-signed-data:70005"}
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.get_json()["profile"]["frost_id"], profile["frost_id"])

    def test_payments_reject_missing_init_data(self):
        response = self.client.post("/webapp/payments", json={"action": "list"})
        self.assertEqual(response.status_code, 401)

    def test_demo_payment_expires_after_ten_minutes_and_queues_notice(self):
        now = main.datetime.now(main.timezone.utc)
        created = (now - main.timedelta(minutes=11)).isoformat()
        expiry = (now - main.timedelta(minutes=1)).isoformat()
        with main.db_connection() as connection:
            connection.execute("""
                INSERT INTO test_payments
                    (payment_ref,user_id,plan_code,plan_title,amount_rub,amount_stars,
                     status,mode,created_at,updated_at,payment_method,expires_at)
                VALUES ('TEST-EXPIRY-10M',70010,'frost_mini','Frost Mini',49,25,
                        'pending','test_only',?,?, 'telegram_stars_demo',?)
            """, (created, created, expiry))
            expired_count = main.expire_pending_test_payments(connection, now)
            payment = connection.execute(
                "SELECT status FROM test_payments WHERE payment_ref='TEST-EXPIRY-10M'"
            ).fetchone()
            notice = connection.execute(
                "SELECT title,message FROM notifications WHERE user_id=70010 ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertEqual(expired_count, 1)
        self.assertEqual(payment["status"], "expired")
        self.assertIsNotNone(notice)
        self.assertIn("истёк", notice["title"].lower())
        self.assertIn("10 минут", notice["message"])

    def test_admin_can_assign_test_plan_and_reset_usage_and_bonuses(self):
        with main.db_connection() as connection:
            connection.execute(
                """INSERT OR REPLACE INTO subscription_plans
                   (code,title,price_rub,duration_days,quota_gb,active,updated_at)
                   VALUES ('frost_mini','Frost Mini',0,30,10,1,'2026-12-26')"""
            )
            connection.execute(
                """INSERT OR REPLACE INTO users
                   (user_id,active,plan,started_at,expires_at,quota_gb,used_bytes,
                    bonus_gb,bonus_month,last_reset_month)
                   VALUES (8352668304,0,'free',NULL,NULL,30,987654321,7,'2026-12','2026-11')"""
            )
        with main.db_connection() as connection:
            connection.execute(
                """INSERT OR REPLACE INTO app_admins
                   (user_id,added_by,created_at,role)
                   VALUES (999,999,'2026-12-26','admin')"""
            )
        with patch.object(main, "verify_telegram_init_data", return_value={"id": 999}):
            response = self.client.post(
                "/webapp/admin/users/8352668304/subscription",
                json={"initData": "test-signed-data", "action": "set_plan",
                      "plan": "frost_mini", "days": 30, "quota_gb": 10},
            )
        self.assertEqual(response.status_code, 200, response.get_json())
        with main.db_connection() as connection:
            user = connection.execute(
                """SELECT active,plan,quota_gb,used_bytes,bonus_gb,bonus_month,
                          started_at,expires_at
                   FROM users WHERE user_id=8352668304"""
            ).fetchone()
        self.assertEqual(user["active"], 1)
        self.assertEqual(user["plan"], "frost_mini")
        self.assertEqual(user["quota_gb"], 10)
        self.assertEqual(user["used_bytes"], 0)
        self.assertEqual(user["bonus_gb"], 0)
        self.assertIsNone(user["bonus_month"])
        self.assertTrue(user["started_at"])
        self.assertTrue(user["expires_at"])




    def test_community_endpoint_rejects_missing_init_data(self):
        response = self.client.post("/webapp/community", json={"action": "list"})
        self.assertEqual(response.status_code, 401)

    def test_community_endpoint_lists_verified_demo_tasks(self):
        response = self.client.post(
            "/webapp/community",
            json={"initData": "test-signed-data:70001", "action": "list"},
        )
        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payload["points"], 0)
        self.assertEqual(payload["level"], "Новичок")
        self.assertTrue(payload["demo_only"])
        self.assertEqual(
            {task["key"] for task in payload["tasks"]},
            {"daily", "invite_one", "invite_five", "promo", "demo_order", "streak_seven"},
        )

    def test_community_daily_reward_can_only_be_claimed_once(self):
        first = self.client.post(
            "/webapp/community",
            json={"initData": "test-signed-data:70002", "action": "claim", "task": "daily"},
        )
        second = self.client.post(
            "/webapp/community",
            json={"initData": "test-signed-data:70002", "action": "claim", "task": "daily"},
        )
        listing = self.client.post(
            "/webapp/community",
            json={"initData": "test-signed-data:70002", "action": "list"},
        )
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.get_json()["error"], "already_claimed")
        self.assertEqual(listing.get_json()["points"], 5)
        self.assertTrue(
            next(task for task in listing.get_json()["tasks"] if task["key"] == "daily")["claimed"]
        )

    def test_community_returns_server_calculated_achievements(self):
        response = self.client.post(
            "/webapp/community",
            json={"initData": "test-signed-data:70004", "action": "list"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["demo_only"])
        self.assertEqual(payload["points"], 0)
        self.assertEqual(payload["achievement_count"], 0)
        self.assertGreaterEqual(len(payload["achievements"]), 6)
        self.assertTrue(all(
            {"key", "icon", "title", "description", "unlocked"} <= set(item)
            for item in payload["achievements"]
        ))

    def test_community_task_requires_completion(self):
        response = self.client.post(
            "/webapp/community",
            json={"initData": "test-signed-data:70003", "action": "claim", "task": "invite_one"},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["error"], "task_not_completed")

    def test_admin_news_route_is_registered_and_protected(self):
        self.assertIn("/webapp/admin/news", {
            rule.rule for rule in self.app.url_map.iter_rules()
        })
        response = self.client.post("/webapp/admin/news", json={"message": "test"})
        self.assertEqual(response.status_code, 401)

    def test_admin_team_reminder_route_is_registered_and_protected(self):
        self.assertIn("/webapp/admin/team-reminder", {
            rule.rule for rule in self.app.url_map.iter_rules()
        })
        response = self.client.post(
            "/webapp/admin/team-reminder",
            json={"initData": ""},
        )
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
