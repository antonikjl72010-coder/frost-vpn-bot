import importlib
import os
import sys
import unittest
from unittest.mock import patch


class NodeAgentConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = patch.dict(os.environ, {
            "FROST_API_URL": "https://api.example.invalid",
            "FROST_NODE_CODE": "test-1",
            "FROST_NODE_TOKEN": "test-token",
            "FROST_XRAY_INBOUND_TAG": "frost-vless-in",
        })
        cls.env.start()
        sys.modules.pop("node_agent", None)
        cls.agent = importlib.import_module("node_agent")

    @classmethod
    def tearDownClass(cls):
        sys.modules.pop("node_agent", None)
        cls.env.stop()

    def test_candidate_replaces_only_managed_clients(self):
        config = {
            "inbounds": [{
                "tag": "frost-vless-in",
                "protocol": "vless",
                "settings": {"clients": [
                    {"id": "legacy-id", "email": "manual-admin"},
                    {"id": "old-id", "email": "frostvpn-user-12"},
                ]},
            }]
        }
        desired = [{"id": "new-id", "email": "frostvpn-user-13", "flow": "xtls-rprx-vision"}]
        result = self.agent.build_candidate_config(config, desired)
        clients = result["inbounds"][0]["settings"]["clients"]
        self.assertEqual([item["email"] for item in clients], ["manual-admin", "frostvpn-user-13"])

    def test_missing_or_wrong_inbound_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "exactly one"):
            self.agent.build_candidate_config({"inbounds": []}, [])
        config = {"inbounds": [{"tag": "frost-vless-in", "protocol": "trojan", "settings": {}}]}
        with self.assertRaisesRegex(RuntimeError, "must use VLESS"):
            self.agent.build_candidate_config(config, [])

    def test_managed_client_namespace_is_enforced(self):
        with self.assertRaisesRegex(RuntimeError, "Invalid or duplicate"):
            self.agent.build_candidate_config(
                {"inbounds": [{"tag": "frost-vless-in", "protocol": "vless", "settings": {"clients": []}}]},
                [{"id": "abc", "email": "unmanaged-client"}],
            )


if __name__ == "__main__":
    unittest.main()
