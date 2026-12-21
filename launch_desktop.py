#!/usr/bin/env python3
"""Start the local workspace if needed, then open its default browser URL."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from urllib.request import ProxyHandler, build_opener


APP_DIR = Path(__file__).resolve().parent
APP_URL = "http://127.0.0.1:8768/"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "lgad-web"
HTTP = build_opener(ProxyHandler({}))


def server_ready():
    try:
        with HTTP.open(APP_URL + "api/health", timeout=0.5) as response:
            health = json.load(response)
        return health.get("ok") is True and health.get("application") == "LGAD Measurement Studio"
    except (OSError, ValueError, AttributeError):
        return False


def ensure_server():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log_path = STATE_DIR / "server.log"
    with (STATE_DIR / "startup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if server_ready():
            return
        with log_path.open("a", encoding="utf-8") as log:
            # Make both environments available from the desktop shortcut.
            # The browser still requires an explicit Start for an acquisition.
            process = subprocess.Popen(
                [sys.executable, str(APP_DIR / "run_web.py"), "--port", "8768", "--allow-hardware"],
                cwd=APP_DIR,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if server_ready():
                return
            if process.poll() is not None:
                break
            time.sleep(0.1)
        raise RuntimeError(f"Unable to start LGAD Measurement Studio. See {log_path}")


def main():
    parser = argparse.ArgumentParser(description="Launch LGAD Measurement Studio")
    parser.add_argument("--no-browser", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args()
    try:
        ensure_server()
        if not options.no_browser:
            subprocess.Popen(
                ["xdg-open", APP_URL],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    except Exception as error:
        message = str(error)
        print(message, file=sys.stderr)
        if not options.no_browser and shutil.which("zenity"):
            subprocess.run(["zenity", "--error", "--title=LGAD Measurement Studio", "--text=" + message], check=False)
        return 1
    print(APP_URL)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
