"""FrostVPN node agent: authenticated client sync + Xray health heartbeat.

Client synchronization is opt-in. Set FROST_XRAY_CONFIG and
FROST_XRAY_INBOUND_TAG to let the agent update only the named VLESS inbound.
The agent preserves clients not managed by FrostVPN and validates the candidate
configuration before replacing the active file.
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


API_BASE = os.environ["FROST_API_URL"].rstrip("/")
NODE_CODE = os.environ["FROST_NODE_CODE"]
NODE_TOKEN = os.environ["FROST_NODE_TOKEN"]
SERVICE_NAME = os.getenv("FROST_XRAY_SERVICE", "xray")
AGENT_VERSION = "2.0"
XRAY_BINARY = os.getenv("FROST_XRAY_BINARY", "xray")
XRAY_CONFIG = os.getenv("FROST_XRAY_CONFIG", "")
INBOUND_TAG = os.getenv("FROST_XRAY_INBOUND_TAG", "")
INTERVAL = max(15, int(os.getenv("FROST_HEARTBEAT_INTERVAL", "30")))
SYNC_INTERVAL = max(30, int(os.getenv("FROST_CLIENT_SYNC_INTERVAL", "60")))
TIMEOUT = max(3, int(os.getenv("FROST_HEARTBEAT_TIMEOUT", "8")))
MANAGED_PREFIX = "frostvpn-user-"


def xray_is_active():
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "--quiet", SERVICE_NAME],
            check=False, timeout=TIMEOUT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def api_post(path, payload):
    request = Request(
        API_BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Frost-Node-Token": NODE_TOKEN,
        },
        method="POST",
    )
    with urlopen(request, timeout=TIMEOUT) as response:
        if response.status != 200:
            raise RuntimeError("API returned HTTP " + str(response.status))
        return json.loads(response.read().decode("utf-8"))


def fetch_desired_clients():
    result = api_post("/internal/server/clients", {"code": NODE_CODE})
    clients = result.get("clients")
    if not isinstance(clients, list):
        raise RuntimeError("Invalid client sync response")
    validated = []
    seen_ids = set()
    for item in clients:
        if not isinstance(item, dict):
            raise RuntimeError("Invalid client entry")
        client_id = item.get("id")
        email = item.get("email")
        flow = item.get("flow", "")
        if not isinstance(client_id, str) or not isinstance(email, str):
            raise RuntimeError("Invalid client identity")
        if not email.startswith(MANAGED_PREFIX) or client_id in seen_ids:
            raise RuntimeError("Invalid or duplicate managed client")
        seen_ids.add(client_id)
        entry = {"id": client_id, "email": email}
        if flow:
            entry["flow"] = flow
        validated.append(entry)
    return validated


def build_candidate_config(config, desired_clients):
    if not INBOUND_TAG:
        raise RuntimeError("FROST_XRAY_INBOUND_TAG is required for client sync")
    inbounds = config.get("inbounds")
    if not isinstance(inbounds, list):
        raise RuntimeError("Xray config has no inbounds array")
    matches = [item for item in inbounds if item.get("tag") == INBOUND_TAG]
    if len(matches) != 1:
        raise RuntimeError("Expected exactly one matching VLESS inbound")
    inbound = matches[0]
    if inbound.get("protocol") != "vless":
        raise RuntimeError("Managed inbound must use VLESS")
    settings = inbound.setdefault("settings", {})
    if not isinstance(settings, dict):
        raise RuntimeError("Invalid VLESS inbound settings")
    existing = settings.setdefault("clients", [])
    if not isinstance(existing, list):
        raise RuntimeError("VLESS clients must be an array")
    preserved = [
        item for item in existing
        if not (isinstance(item, dict) and str(item.get("email", "")).startswith(MANAGED_PREFIX))
    ]
    settings["clients"] = preserved + desired_clients
    return config


def validate_xray_config(path):
    result = subprocess.run(
        [XRAY_BINARY, "run", "-test", "-config", path],
        check=False, timeout=max(TIMEOUT, 15),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "unknown validation error")[-1200:]
        raise RuntimeError("Xray config validation failed: " + detail)


def apply_clients_to_xray(desired_clients):
    if not XRAY_CONFIG:
        return False
    if not os.path.isfile(XRAY_CONFIG):
        raise RuntimeError("Xray config file does not exist")
    with open(XRAY_CONFIG, "r", encoding="utf-8") as handle:
        original_text = handle.read()
    original = json.loads(original_text)
    updated = build_candidate_config(original, desired_clients)
    new_text = json.dumps(updated, ensure_ascii=False, indent=2) + "\n"
    if new_text == original_text:
        return False

    directory = os.path.dirname(os.path.abspath(XRAY_CONFIG))
    backup = XRAY_CONFIG + ".frostvpn-backup"
    fd, candidate_path = tempfile.mkstemp(prefix=".frostvpn-xray-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(new_text)
            handle.flush()
            os.fsync(handle.fileno())
        validate_xray_config(candidate_path)
        shutil.copy2(XRAY_CONFIG, backup)
        os.replace(candidate_path, XRAY_CONFIG)
        restarted = subprocess.run(
            ["systemctl", "restart", SERVICE_NAME],
            check=False, timeout=max(TIMEOUT, 20),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if restarted.returncode != 0 or not xray_is_active():
            shutil.copy2(backup, XRAY_CONFIG)
            subprocess.run(
                ["systemctl", "restart", SERVICE_NAME],
                check=False, timeout=max(TIMEOUT, 20),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            raise RuntimeError("Xray restart failed; previous config restored")
        return True
    finally:
        if os.path.exists(candidate_path):
            os.unlink(candidate_path)


def report_sync(ok, synced_clients=0, error=""):
    try:
        api_post("/internal/server/sync-status", {
            "code": NODE_CODE,
            "ok": bool(ok),
            "synced_clients": int(synced_clients),
            "error": str(error)[:300],
            "agent_version": AGENT_VERSION,
        })
    except (HTTPError, URLError, TimeoutError, OSError, ValueError, RuntimeError) as report_error:
        print("FrostVPN sync status report failed:", report_error, flush=True)


def sync_clients():
    if not XRAY_CONFIG:
        return False
    desired = fetch_desired_clients()
    changed = apply_clients_to_xray(desired)
    report_sync(True, len(desired))
    return changed


def send_heartbeat():
    result = api_post("/internal/server/heartbeat", {"code": NODE_CODE})
    return bool(result.get("ok"))


def main():
    last_sync = 0.0
    while True:
        if xray_is_active():
            now = time.monotonic()
            if XRAY_CONFIG and now - last_sync >= SYNC_INTERVAL:
                try:
                    sync_clients()
                    last_sync = now
                except (HTTPError, URLError, TimeoutError, OSError, ValueError, RuntimeError) as error:
                    report_sync(False, 0, error)
                    print("FrostVPN client sync failed:", error, flush=True)
            if xray_is_active():
                try:
                    send_heartbeat()
                except (HTTPError, URLError, TimeoutError, OSError, ValueError) as error:
                    print("FrostVPN heartbeat failed:", error, flush=True)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
