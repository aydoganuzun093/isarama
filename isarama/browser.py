import json
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from .config import CDP_HOST, CDP_PORT, CHROME_MAC_PATH, CHROME_PROFILE_DIR


def pick_chrome_command() -> str:
    candidates = [
        CHROME_MAC_PATH,
        shutil.which("google-chrome"),
        shutil.which("chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
    ]

    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate

    raise RuntimeError("Google Chrome bulunamadı. Sisteminizde Chrome yolunu doğrulayın.")


def is_cdp_alive() -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.4)
    try:
        return sock.connect_ex((CDP_HOST, CDP_PORT)) == 0
    finally:
        sock.close()


def has_cdp_page_target() -> bool:
    try:
        with urllib.request.urlopen(f"http://{CDP_HOST}:{CDP_PORT}/json/list", timeout=0.8) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError, urllib.error.HTTPError):
        return False

    if not isinstance(payload, list):
        return False

    return any(
        isinstance(item, dict) and item.get("type") == "page"
        for item in payload
    )


def wait_for_cdp_ready(timeout_seconds: float = 15.0) -> bool:
    started_at = time.time()
    while time.time() - started_at < timeout_seconds:
        if is_cdp_alive() and has_cdp_page_target():
            return True
        time.sleep(0.25)
    return False


def ensure_chrome_running() -> bool:
    if is_cdp_alive() and wait_for_cdp_ready(timeout_seconds=5.0):
        return False

    chrome_command = pick_chrome_command()
    CHROME_PROFILE_DIR.mkdir(parents=True, exist_ok=True)

    subprocess.Popen(
        [
            chrome_command,
            f"--remote-debugging-port={CDP_PORT}",
            f"--user-data-dir={CHROME_PROFILE_DIR}",
            "--new-window",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    if not wait_for_cdp_ready():
        raise RuntimeError("Chrome remote debugging portu hazırlanamadı.")
    return True
