#!/usr/bin/env python3
"""
Halo watcher with a settings page.

Run:   python app.py              (opens the settings page in your browser)
       python app.py --no-browser (used by start_halo.bat at login)
Page:  http://127.0.0.1:5000 (only reachable from this PC)
Stop:  Ctrl + C in the terminal, or close the "Halo watcher" window
"""
import socket
import sys
import threading
import traceback
import webbrowser
from pathlib import Path

from flask import Flask, Response, jsonify, request

import halo_watch as hw

HERE = Path(__file__).resolve().parent
HOST, PORT = "127.0.0.1", 5000

app = Flask(__name__)
status = {"started": hw.now_iso(), "recent": [], "checking": False}
wake = threading.Event()
cfg_lock = threading.Lock()


# ---------------------------------------------------------------- pages
@app.get("/")
def index():
    return Response((HERE / "ui.html").read_text(encoding="utf-8"), mimetype="text/html")


# ---------------------------------------------------------------- settings
@app.get("/api/config")
def get_config():
    cfg = hw.load_config()
    f = cfg.get("filters", {})
    return jsonify({
        "searches": cfg["searches"],
        "check_every_minutes": cfg.get("check_every_minutes", 20),
        "pages_to_check": cfg.get("pages_to_check", 2),
        "filters": {
            "must_contain_any": f.get("must_contain_any") or [],
            "must_not_contain": f.get("must_not_contain") or [],
            "max_price_per_m2": f.get("max_price_per_m2"),
        },
        "telegram_ready": hw.telegram_ready(cfg),
        "min_interval": hw.MIN_INTERVAL_MINUTES,
    })


def clean_words(value):
    if not isinstance(value, list):
        return []
    return [str(w).strip() for w in value if str(w).strip()][:50]


@app.post("/api/config")
def save_config():
    data = request.get_json(force=True, silent=True) or {}
    errors = []

    searches = []
    for i, s in enumerate(data.get("searches") or []):
        url = str(s.get("url", "")).strip()
        name = str(s.get("name", "")).strip() or f"Search {i + 1}"
        if not url.startswith("https://www.halooglasi.com/"):
            errors.append(f"“{name}”: the link must start with https://www.halooglasi.com/")
            continue
        searches.append({"name": name[:60], "url": url, "enabled": bool(s.get("enabled", True))})

    try:
        interval = float(data.get("check_every_minutes", 20))
        if not hw.MIN_INTERVAL_MINUTES <= interval <= 1440:
            raise ValueError
        if interval.is_integer():
            interval = int(interval)
    except (TypeError, ValueError):
        errors.append(f"Check interval must be between {hw.MIN_INTERVAL_MINUTES} and 1440 minutes.")
        interval = 20

    try:
        pages = int(data.get("pages_to_check", 2))
        if not 1 <= pages <= hw.MAX_PAGES:
            raise ValueError
    except (TypeError, ValueError):
        errors.append(f"Pages per search must be between 1 and {hw.MAX_PAGES}.")
        pages = 2

    f = data.get("filters") or {}
    max_ppm = f.get("max_price_per_m2")
    if max_ppm in ("", None):
        max_ppm = None
    else:
        try:
            max_ppm = float(max_ppm)
            if max_ppm <= 0:
                raise ValueError
        except (TypeError, ValueError):
            errors.append("Max price per m² must be a positive number, or left empty.")

    if errors:
        return jsonify({"ok": False, "errors": errors}), 400

    with cfg_lock:
        cfg = hw.load_config()  # keeps Telegram token and chat id as they are
        cfg["searches"] = searches
        cfg["check_every_minutes"] = interval
        cfg["pages_to_check"] = pages
        cfg["filters"] = {
            "must_contain_any": clean_words(f.get("must_contain_any")),
            "must_not_contain": clean_words(f.get("must_not_contain")),
            "max_price_per_m2": max_ppm,
        }
        hw.save_config(cfg)
    hw.log("Settings saved from the settings page.")
    return jsonify({"ok": True})


# ---------------------------------------------------------------- status & actions
@app.get("/api/status")
def get_status():
    return jsonify(status | {"now": hw.now_iso()})


@app.post("/api/check-now")
def check_now():
    if status.get("checking"):
        return jsonify({"ok": True, "message": "A check is already running."})
    wake.set()
    return jsonify({"ok": True, "message": "Checking now."})


@app.post("/api/test-telegram")
def test_telegram():
    cfg = hw.load_config()
    ok = hw.tg_send(cfg, "✅ Test message from the Halo watcher settings page.")
    return jsonify({"ok": ok})


# ---------------------------------------------------------------- start
def watcher():
    try:
        hw.run_forever(wake_event=wake, status=status)
    except Exception as e:  # keep the page alive and show what went wrong
        traceback.print_exc()
        status.update(checking=False, last_error=f"The watcher stopped: {e}. Restart app.py.")


def already_running():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(1)
        return s.connect_ex((HOST, PORT)) == 0


if __name__ == "__main__":
    url = f"http://{HOST}:{PORT}"
    open_browser = "--no-browser" not in sys.argv

    # Never run two watchers at once (that would send every alert twice)
    if already_running():
        print(f"Halo watcher is already running. Settings page: {url}")
        if open_browser:
            webbrowser.open(url)
        sys.exit(0)

    threading.Thread(target=watcher, daemon=True).start()
    hw.log(f"Settings page: {url}   (Ctrl + C to stop)")
    if open_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    app.run(host=HOST, port=PORT, debug=False, use_reloader=False)
