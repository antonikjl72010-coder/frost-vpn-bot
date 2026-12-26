"""Lightweight FrostVPN node heartbeat agent.

Install this script on a managed node after Xray is configured.
It reports ONLINE only while the configured systemd service is active.
"""
import json
import os
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


API_BASE = os.environ["FROST_API_URL"].rstrip("/")
NODE_CODE = os.environ["FROST_NODE_CODE"]
NODE_TOKEN = os.environ["FROST_NODE_TOKEN"]
SERVICE_NAME = os.getenv("FROST_XRAY_SERVICE", "xray")
INTERVAL = max(15, int(os.getenv("FROST_HEARTBEAT_INTERVAL", "30")))
TIMEOUT = max(3, int(os.getenv("FROST_HEARTBEAT_TIMEOUT", "8")))


def xray_is_active():
    """Return True only when systemd confirms that the Xray service is active."""
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "--quiet", SERVICE_NAME],
            check=False,
            timeout=TIMEOUT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def send_heartbeat():
    payload = json.dumps({"code": NODE_CODE}).encode("utf-8")
    request = Request(
        API_BASE + "/internal/server/heartbeat",
        data=payload,
        headers={
            "Content-Type": "application/json",
            "X-Frost-Node-Token": NODE_TOKEN,
        },
        method="POST",
    )
    with urlopen(request, timeout=TIMEOUT) as response:
        return response.status == 200


def main():
    while True:
        if xray_is_active():
            try:
                send_heartbeat()
            except (HTTPError, URLError, TimeoutError, OSError):
                pass
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
