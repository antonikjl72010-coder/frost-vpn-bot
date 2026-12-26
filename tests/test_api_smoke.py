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
        cls.app = main.create_api_app()
        cls.app.config.update(TESTING=True)
        cls.client = cls.app.test_client()

    @classmethod
    def tearDownClass(cls):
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

    def test_payments_reject_missing_init_data(self):
        response = self.client.post("/webapp/payments", json={"action": "list"})
        self.assertEqual(response.status_code, 401)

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
