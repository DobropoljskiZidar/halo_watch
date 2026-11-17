#!/usr/bin/env python3
"""
Halo Oglasi watcher
-------------------
Checks your Halo Oglasi searches and sends new listings to Telegram.

Normally you start it through the settings page:  python app.py
It can also run on its own:
  python halo_watch.py --find-chat-id   # after messaging your bot, prints your chat id
  python halo_watch.py --test           # one check: prints what it finds, sends a test message
  python halo_watch.py --diagnose       # page-by-page report: repeats, out-of-range ads, counts
  python halo_watch.py                  # run continuously (no settings page)
"""
import argparse
import html as html_lib
import json
import os
import random
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup
from curl_cffi import requests

BASE = "https://www.halooglasi.com"
HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
SEEN_PATH = HERE / "seen.json"
DEBUG_HTML = HERE / "last_page.html"

MIN_INTERVAL_MINUTES = 5
MAX_PAGES = 10

# Ad URLs look like /nekretnine/prodaja-stanova/<slug>/<long numeric id>?kid=...
AD_RE = re.compile(r"/nekretnine/[^?#\s\"']+/(\d{6,})")


# ---------------------------------------------------------------- helpers
def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


def load_config():
    if not CONFIG_PATH.exists():
        raise FileNotFoundError("config.json not found. Put it in the same folder as this script.")
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    # Older config format had a plain list of URLs
    if "searches" not in cfg:
        cfg["searches"] = [
            {"name": f"Search {i + 1}", "url": u, "enabled": True}
            for i, u in enumerate(cfg.get("search_urls", []))
        ]
    cfg.pop("search_urls", None)
    cfg.setdefault("check_every_minutes", 20)
    cfg.setdefault("pages_to_check", 2)
    cfg.setdefault("filters", {})
    return cfg


def save_config(cfg):
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)


def active_searches(cfg):
    return [s for s in cfg.get("searches", []) if s.get("enabled", True) and s.get("url")]


def load_state():
    """ids: every listing already seen. seeded: search URLs whose existing listings were recorded."""
    if not SEEN_PATH.exists():
        return {"ids": set(), "seeded": set(), "pages": None}
    data = json.loads(SEEN_PATH.read_text(encoding="utf-8"))
    if isinstance(data, list):  # older format: treat current searches as already seeded
        return {"ids": set(data), "seeded": None, "pages": None}
    return {"ids": set(data.get("ids", [])), "seeded": set(data.get("seeded", [])),
            "pages": data.get("pages")}


def save_state(state):
    tmp = SEEN_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"ids": sorted(state["ids"]), "seeded": sorted(state["seeded"]),
                               "pages": state.get("pages")}),
                   encoding="utf-8")
    os.replace(tmp, SEEN_PATH)


def page_url(url, page):
    if page == 1:
        return url
    parts = urlparse(url)
    q = parse_qs(parts.query, keep_blank_values=True)
    q["page"] = [str(page)]
    return urlunparse(parts._replace(query=urlencode(q, doseq=True)))


def parse_int(text):
    """'150.000 €' -> 150000"""
    if not text:
        return None
    digits = re.sub(r"[^\d]", "", str(text))
    return int(digits) if digits else None


def parse_decimal(text):
    """'2,5 sobe' -> 2.5, '64 m2' -> 64.0"""
    if not text:
        return None
    m = re.search(r"\d+(?:[.,]\d+)?", str(text))
    return float(m.group(0).replace(",", ".")) if m else None


def fmt_num(n):
    return f"{n:,.0f}".replace(",", ".")


# ---------------------------------------------------------------- fetching
class Blocked(Exception):
    pass


def fetch(session, url):
    r = session.get(url, timeout=30)
    text = r.text
    head = text[:6000]
    if r.status_code in (403, 429, 503) or "Just a moment" in head or "cf-chl" in head:
        raise Blocked(f"HTTP {r.status_code} (looks like bot protection)")
    r.raise_for_status()
    return text


# ---------------------------------------------------------------- parsing
def parse_listings(page_html, allow_fallback=False):
    soup = BeautifulSoup(page_html, "html.parser")
    ads = {}

    for item in soup.select("div.product-item"):
        link = item.select_one("h3.product-title a[href]") or item.find("a", href=AD_RE)
        if not link:
            continue
        href = link["href"]
        m = AD_RE.search(href)
        ad_id = item.get("data-id") or (m.group(1) if m else None)
        if not ad_id:
            continue

        price_el = item.select_one(".central-feature [data-value]") or item.select_one(".central-feature")
        price = None
        if price_el:
            price = parse_int(price_el.get("data-value") or price_el.get_text(" ", strip=True))

        features = [li.get_text(" ", strip=True) for li in item.select("ul.product-features li")]
        places = [li.get_text(" ", strip=True) for li in item.select("ul.subtitle-places li")]
        date_el = item.select_one(".publish-date")

        area = rooms = None
        floor = ""
        for f in features:
            low = f.lower()
            if area is None and ("m2" in low or "m²" in low or "kvadrat" in low):
                area = parse_decimal(f)
            elif rooms is None and "sob" in low:
                rooms = parse_decimal(f)
            elif not floor and "sprat" in low:
                floor = re.sub(r"\s*spratnost\s*$|\s*sprat\s*$", "", f, flags=re.I).strip()

        ads[ad_id] = {
            "id": ad_id,
            "title": link.get_text(" ", strip=True),
            "url": urljoin(BASE, href),
            "price": price,
            "area": area,
            "rooms": rooms,
            "floor": floor,
            "features": features,
            "location": ", ".join(places),
            "published": date_el.get_text(" ", strip=True) if date_el else "",
            "text": item.get_text(" ", strip=True),
        }

    # Fallback (diagnosis only): if the layout changed, at least show ad links + titles.
    # Never used for alerts: it can pick up promoted/"similar" ads that aren't search results.
    if not ads and allow_fallback:
        for a in soup.find_all("a", href=AD_RE):
            ad_id = AD_RE.search(a["href"]).group(1)
            title = a.get_text(" ", strip=True)
            if ad_id in ads or not title:
                continue
            ads[ad_id] = {
                "id": ad_id, "title": title, "url": urljoin(BASE, a["href"]),
                "price": None, "area": None, "rooms": None, "floor": "",
                "features": [], "location": "", "published": "", "text": title,
            }
    return ads


# ---------------------------------------------------------------- filters
def search_bounds(url):
    q = parse_qs(urlparse(url).query)
    def num(key):
        try:
            return float(q[key][0])
        except (KeyError, ValueError, IndexError):
            return None
    return {"price": (num("cena_d_from"), num("cena_d_to")),
            "area": (num("kvadratura_d_from"), num("kvadratura_d_to"))}


def matches_search(ad, bounds):
    """Rejects anything that isn't a proper result card or falls outside the search's own ranges."""
    if ad.get("price") is None and ad.get("area") is None:
        return False
    for key, slack in (("price", 1.0), ("area", 0.5)):
        value = ad.get(key)
        low, high = bounds[key]
        if value is None:
            continue
        if low is not None and value < low - slack:
            return False
        if high is not None and value > high + slack:
            return False
    return True


def passes_filters(ad, f):
    text = f"{ad['title']} {ad['text']}".lower()
    any_of = [k.lower() for k in f.get("must_contain_any") or [] if k.strip()]
    if any_of and not any(k in text for k in any_of):
        return False
    if any(k.lower() in text for k in f.get("must_not_contain") or [] if k.strip()):
        return False
    max_ppm = f.get("max_price_per_m2")
    if max_ppm and ad["price"] and ad["area"] and ad["price"] / ad["area"] > max_ppm:
        return False
    return True


# ---------------------------------------------------------------- telegram
def telegram_ready(cfg):
    token = str(cfg.get("telegram_token", ""))
    chat = str(cfg.get("telegram_chat_id", ""))
    return bool(token) and bool(chat) and not token.startswith("PASTE") and not chat.startswith("PASTE")


def tg_send(cfg, text):
    """Returns True if Telegram accepted the message."""
    url = f"https://api.telegram.org/bot{cfg.get('telegram_token', '')}/sendMessage"
    try:
        r = requests.post(url, json={
            "chat_id": cfg.get("telegram_chat_id"),
            "text": text,
            "parse_mode": "HTML",
        }, timeout=20)
        if r.status_code != 200:
            log(f"Telegram error {r.status_code}: {r.text[:200]}")
            return False
        return True
    except Exception as e:
        log(f"Telegram send failed: {e}")
        return False


def format_ad(ad):
    e = html_lib.escape
    lines = []
    if ad.get("search_name"):
        lines.append(f"🔎 {e(ad['search_name'])}")
    lines.append(f"🏠 <b>{e(ad['title'])}</b>")
    if ad["price"]:
        p = f"💶 {fmt_num(ad['price'])} €"
        if ad["area"]:
            p += f"  ({fmt_num(ad['price'] / ad['area'])} €/m²)"
        lines.append(p)
    specs = []
    if ad["area"]:
        specs.append(f"📐 {ad['area']:g} m²")
    if ad["rooms"]:
        specs.append(f"🛏 {ad['rooms']:g} sobe")
    if ad["floor"]:
        specs.append(f"🏢 {e(ad['floor'])}")
    if specs:
        lines.append("  ·  ".join(specs))
    elif ad["features"]:
        lines.append(e(" · ".join(ad["features"])))
    if ad["location"]:
        lines.append(f"📍 {e(ad['location'])}")
    if ad["published"]:
        lines.append(f"🕒 {e(ad['published'])}")
    lines.append(ad["url"])
    return "\n".join(lines)


def find_chat_id(cfg):
    url = f"https://api.telegram.org/bot{cfg['telegram_token']}/getUpdates"
    data = requests.get(url, timeout=20).json()
    if not data.get("ok"):
        sys.exit(f"Telegram said: {data}. Is the token correct?")
    chats = {}
    for upd in data.get("result", []):
        msg = upd.get("message") or upd.get("channel_post") or {}
        chat = msg.get("chat")
        if chat:
            chats[chat["id"]] = chat.get("first_name") or chat.get("title") or ""
    if not chats:
        sys.exit("No messages found. Open your bot in Telegram, send it 'hi', then run this again.")
    for cid, name in chats.items():
        print(f"chat id: {cid}   ({name})")
    print("Put this number in config.json as telegram_chat_id.")


# ---------------------------------------------------------------- checking
def collect_search(session, url, pages, debug=False, allow_fallback=False):
    found = {}
    for p in range(1, pages + 1):
        page_html = fetch(session, page_url(url, p))
        if debug and p == 1:
            DEBUG_HTML.write_text(page_html, encoding="utf-8")
        ads = parse_listings(page_html, allow_fallback=allow_fallback)
        if not ads or set(ads) <= set(found):
            break
        found.update(ads)
        time.sleep(random.uniform(3, 8))  # be polite between pages
    return found


def check_once(session, cfg, state, debug=False):
    searches = active_searches(cfg)
    pages = max(1, min(MAX_PAGES, int(cfg.get("pages_to_check", 2))))
    if state["seeded"] is None:
        state["seeded"] = {s["url"] for s in searches}
    if state.get("pages") is not None and pages > state["pages"]:
        # Reading deeper now: record the older ads on the extra pages quietly instead of alerting
        log(f"Pages per search raised to {pages}: re-recording existing listings quietly.")
        state["seeded"] = set()
    state["pages"] = pages

    result = {"found": 0, "new": [], "seeded": []}
    for s in searches:
        raw = collect_search(session, s["url"], pages, debug)
        bounds = search_bounds(s["url"])
        found = {k: ad for k, ad in raw.items() if matches_search(ad, bounds)}
        if len(found) < len(raw):
            log(f"'{s.get('name')}': ignored {len(raw) - len(found)} item(s) outside the search criteria.")
        result["found"] += len(found)
        if s["url"] not in state["seeded"]:
            # New or changed search: remember what's there now, alert only on later additions
            state["ids"].update(found)
            state["seeded"].add(s["url"])
            result["seeded"].append((s.get("name") or "Search", len(found)))
            continue
        for ad_id, ad in found.items():
            if ad_id not in state["ids"]:
                state["ids"].add(ad_id)
                ad["search_name"] = s.get("name") or ""
                result["new"].append(ad)
        time.sleep(random.uniform(2, 5))
    save_state(state)
    return result


def summary_of(ad, sent):
    return {k: ad.get(k) for k in ("title", "url", "price", "area", "rooms", "floor",
                                   "location", "search_name")} | {"sent": sent, "seen_at": now_iso()}


def run_forever(debug=False, wake_event=None, status=None):
    """Main loop. Reads config.json before every check, so settings changes apply automatically."""
    session = requests.Session(impersonate="chrome")
    state = load_state()
    wake_event = wake_event or threading.Event()
    status = status if status is not None else {}
    status.setdefault("recent", [])
    backoff = 1
    blocked_notified = False
    empty_runs = 0

    while True:
        cfg = load_config()
        interval = max(MIN_INTERVAL_MINUTES, float(cfg.get("check_every_minutes", 20))) * 60
        searches = active_searches(cfg)
        status["checking"] = True

        try:
            if not searches:
                status.update(last_check=now_iso(), last_found=0, last_new=0, last_sent=0,
                              last_error="No active searches. Turn one on in the settings.")
                log("No active searches.")
            else:
                r = check_once(session, cfg, state, debug)
                for name, n in r["seeded"]:
                    log(f"Started watching '{name}': remembered {n} existing listings.")
                    tg_send(cfg, f"👀 Now watching <b>{html_lib.escape(name)}</b>. "
                                 f"{n} listings are already there; you'll get a message for each new one.")
                sent = 0
                for ad in r["new"]:
                    ok = passes_filters(ad, cfg.get("filters", {}))
                    if ok:
                        tg_send(cfg, format_ad(ad))
                        sent += 1
                        time.sleep(1)
                    status["recent"].insert(0, summary_of(ad, ok))
                del status["recent"][30:]

                empty_runs = empty_runs + 1 if r["found"] == 0 else 0
                if empty_runs == 3:
                    tg_send(cfg, "⚠️ Halo watcher: no listings found 3 times in a row. "
                                 "The site layout may have changed, or the searches are empty.")

                status.update(last_check=now_iso(), last_found=r["found"], last_new=len(r["new"]),
                              last_sent=sent, last_error=None)
                log(f"Checked {r['found']} listings: {len(r['new'])} new, {sent} sent.")
            backoff = 1
            blocked_notified = False

        except Blocked as e:
            log(f"Blocked: {e}. Waiting longer before retrying.")
            status.update(last_check=now_iso(), last_error=f"The site blocked the request ({e}). "
                                                           "Retrying later with longer pauses.")
            if not blocked_notified:
                tg_send(cfg, "⛔ Halo watcher is being blocked by the site. "
                             "It will keep retrying with longer pauses.")
                blocked_notified = True
            backoff = min(backoff * 2, 8)
        except Exception as e:
            log(f"Error: {e}")
            status.update(last_check=now_iso(), last_error=str(e))

        status["checking"] = False
        wait = min(interval * backoff, 2 * 3600) * random.uniform(0.85, 1.15)
        status["next_check"] = (datetime.now() + timedelta(seconds=wait)).isoformat(timespec="seconds")
        log(f"Next check in {wait / 60:.0f} min.")
        if wake_event.wait(wait):
            wake_event.clear()
            log("Check requested from the settings page.")


def run_test():
    cfg = load_config()
    session = requests.Session(impersonate="chrome")
    found = {}
    log("Fetching search page(s)...")
    for s in active_searches(cfg):
        found.update(collect_search(session, s["url"], int(cfg.get("pages_to_check", 2)),
                                    debug=True, allow_fallback=True))
    log(f"Found {len(found)} listings. Last page saved to {DEBUG_HTML.name}.")
    for ad in list(found.values())[:5]:
        print("-" * 60)
        print(format_ad(ad))
    if not found:
        print("\nNo listings parsed. Either the searches have no results, or the page "
              "layout differs from what the script expects.")
    tg_send(cfg, f"✅ Halo watcher test: found {len(found)} listings.")
    if found:
        tg_send(cfg, format_ad(next(iter(found.values()))))
    log("Test message sent to Telegram (check your phone).")


def run_diagnose():
    """Page-by-page report for each active search. Changes nothing, sends nothing."""
    cfg = load_config()
    session = requests.Session(impersonate="chrome")
    pages = max(1, min(MAX_PAGES, int(cfg.get("pages_to_check", 2))))
    for s in active_searches(cfg):
        print(f"\n=== {s.get('name')} ({pages} pages) ===")
        bounds = search_bounds(s["url"])
        earlier, total = set(), 0
        for p in range(1, pages + 1):
            ads = parse_listings(fetch(session, page_url(s["url"], p)))
            repeated = [k for k in ads if k in earlier]
            outside = [k for k, a in ads.items() if k not in earlier and not matches_search(a, bounds)]
            counted = [k for k in ads if k not in earlier and k not in outside]
            total += len(counted)
            print(f"page {p:2}: {len(ads):2} ads | {len(repeated):2} repeated from earlier pages | "
                  f"{len(outside):2} outside criteria | {len(counted):2} counted")
            for k in outside[:3]:
                a = ads[k]
                print(f"          outside: price={a['price']}  size={a['area']}  {a['title'][:45]}")
            earlier.update(ads)
            if not ads:
                print("          (no ads on this page, stopping)")
                break
            time.sleep(random.uniform(3, 6))
        print(f"total counted: {total}")


def main():
    ap = argparse.ArgumentParser(description="Halo Oglasi -> Telegram watcher")
    ap.add_argument("--find-chat-id", action="store_true")
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--diagnose", action="store_true")
    args = ap.parse_args()
    try:
        if args.find_chat_id:
            find_chat_id(load_config())
        elif args.diagnose:
            run_diagnose()
        elif args.test:
            run_test()
        else:
            run_forever(args.debug)
    except FileNotFoundError as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        log("Stopped.")


if __name__ == "__main__":
    main()
