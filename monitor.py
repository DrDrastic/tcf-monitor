"""Watches one or more web pages and sends a Telegram message when the visible text changes.

Configuration (environment variables):
  TARGET_URL          one or more URLs, separated by spaces or new lines   (required)
  TELEGRAM_BOT_TOKEN  token from @BotFather                                (required for alerts)
  TELEGRAM_CHAT_ID    your chat id                                         (required for alerts)
  RENDER_URL          optional: URLs of JavaScript-built pages, loaded in headless Chrome
  RENDER_SELECTOR     optional: part of those pages to watch (default "main")
  CSS_SELECTOR        optional: only watch this part of the page, e.g. "main" or "#sessions"
  INTERVAL            seconds between checks (default 45)
  RUN_FOR             seconds to keep looping before exiting (default 270)
"""
import hashlib
import os
import pathlib
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup

def load_dotenv():
    """Read KEY=value lines from a .env file next to this script. Real environment variables win."""
    path = pathlib.Path(__file__).resolve().parent / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.replace("export ", "").strip()
        value = value.strip().strip('"').strip("'")
        if value and not os.environ.get(key):
            os.environ[key] = value


load_dotenv()

URLS = os.environ.get("TARGET_URL", "").split()
RENDER_URLS = os.environ.get("RENDER_URL", "").split()   # pages built by JavaScript
SELECTOR = os.environ.get("CSS_SELECTOR", "").strip()
RENDER_SELECTOR = os.environ.get("RENDER_SELECTOR", "main").strip()
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
INTERVAL = int(os.environ.get("INTERVAL") or 45)
RUN_FOR = int(os.environ.get("RUN_FOR") or 270)
STATE_DIR = pathlib.Path("state")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Cache-Control": "no-cache",
}


def notify(text):
    print(text, flush=True)
    if sys.platform == "darwin":  # when run on a Mac: banner with sound as well
        try:
            import subprocess
            first = " - ".join(text.splitlines()[:2]).replace('"', "'").replace("\\", "")
            subprocess.run(["osascript", "-e",
                            f'display notification "{first}" with title "TCF monitor" sound name "Glass"'],
                           timeout=10)
        except Exception:
            pass
    if not (TOKEN and CHAT_ID):
        print("(Telegram not configured, message only printed)", flush=True)
        return True
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TOKEN}/sendMessage",
            data={"chat_id": CHAT_ID, "text": text[:4000], "disable_web_page_preview": "true"},
            timeout=20,
        )
        r.raise_for_status()
        return True
    except Exception as e:  # never let a failed alert kill the monitor
        print(f"Telegram send failed: {e}", flush=True)
        return False


_browser = None


class SiteError(RuntimeError):
    """The site answered with an error code (4xx/5xx) or its bot-check (e.g. Cloudflare) screen."""


def render_html(url):
    """Load a JavaScript-built page in headless Chrome and return its HTML once content has appeared."""
    global _browser
    if _browser is None:
        from playwright.sync_api import sync_playwright
        pw = sync_playwright().start()
        try:
            _browser = pw.chromium.launch(channel="chrome")   # Chrome already installed (GitHub runners, most Macs)
        except Exception:
            _browser = pw.chromium.launch()                   # needs: playwright install chromium
    page = _browser.new_page(user_agent=HEADERS["User-Agent"])
    status = {}
    page.on("response", lambda r: status.update(code=r.status)
            if r.request.resource_type == "document" and r.frame == page.main_frame else None)
    try:
        page.goto(url, wait_until="load", timeout=45000)
        try:   # let script-loaded content arrive; some pages never go fully quiet (analytics, videos)
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        # The site's own bot-check screen (e.g. Cloudflare's "security verification") clears by itself in a
        # real browser and then loads the actual page. Keep looking until the real page is there (max ~45 s).
        deadline = time.time() + 45
        while True:
            try:
                text = page.inner_text("body", timeout=5000).strip()
            except Exception:          # the page is navigating from the check screen to the real page
                text = ""
            if len(text) > 20 and not looks_like_challenge(text):
                break
            if time.time() > deadline:
                break                  # still the check screen: check() reports it, nothing is saved
            page.wait_for_timeout(1500)
        page.wait_for_timeout(1500)
        code = status.get("code", 200)
        if code >= 400 and not looks_like_challenge(text):
            raise SiteError(f"HTTP {code} error from the site")
        return page.content()
    finally:
        page.close()


def calendly_text(url):
    """For a calendly.com booking link: one line per bookable day in the month shown in the link,
    e.g. '2027-01-12: available 09:30, 12:00' or '2027-01-13: unavailable'. The page itself only shows
    this through colours, so it is read from the same public data the page loads."""
    from urllib.parse import urlparse, parse_qs
    import calendar
    u = urlparse(url)
    profile, event = [x for x in u.path.split("/") if x][:2]
    month = parse_qs(u.query).get("month", [datetime.now().strftime("%Y-%m")])[0]
    year, mon = map(int, month.split("-"))
    api = "https://calendly.com/api/booking/event_types"
    r = requests.get(f"{api}/lookup", params={"event_type_slug": event, "profile_slug": profile},
                     headers=HEADERS, timeout=30)
    r.raise_for_status()
    uuid = r.json()["uuid"]
    r = requests.get(f"{api}/{uuid}/calendar/range", headers=HEADERS, timeout=30, params={
        "timezone": "Asia/Calcutta", "diagnostics": "false",
        "range_start": f"{year:04d}-{mon:02d}-01",
        "range_end": f"{year:04d}-{mon:02d}-{calendar.monthrange(year, mon)[1]:02d}"})
    r.raise_for_status()
    days = r.json().get("days", [])
    lines = []
    for d in days:
        times = [s.get("start_time", "")[11:16] for s in d.get("spots", []) if s.get("status") == "available"]
        lines.append(f"{d['date']}: {d['status']}" + (f" {', '.join(times)}" if times else ""))
    return "\n".join(lines) or f"No bookable days listed for {month}"


def fetch_text(url, selector=SELECTOR, render=False):
    """Return the visible text of the page (or of the selector), one item per line."""
    if urlparse_host(url) == "calendly.com":
        return calendly_text(url)
    if render:
        html = render_html(url)
    else:
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        html = r.text
    soup = BeautifulSoup(html, "html.parser")
    SELECTOR = selector
    for tag in soup(["script", "style", "noscript", "template", "svg"]):
        tag.decompose()
    if SELECTOR:
        nodes = soup.select(SELECTOR) or ([soup.body] if render and soup.body else [])
        if not nodes:
            raise ValueError(f"CSS_SELECTOR '{SELECTOR}' matched nothing")
        raw = "\n".join(n.get_text("\n") for n in nodes)
    else:
        raw = soup.get_text("\n")
    lines = [" ".join(line.split()) for line in raw.splitlines()]
    return "\n".join(line for line in lines if line)


def urlparse_host(url):
    from urllib.parse import urlparse
    return (urlparse(url).hostname or "").lower()


CENTRES = {"afdelhi": "Delhi", "bengale": "Kolkata", "bangalore": "Bangalore",
           "bhopal": "Bhopal", "ahmedabad": "Ahmedabad"}


def centre(url):
    """Which Alliance Francaise centre a page belongs to, worked out from its address."""
    low = url.lower()
    for key, name in CENTRES.items():
        if key in low:
            return name
    host = urlparse_host(url)
    if host.endswith(".afindia.org"):
        return host.split(".")[0].title()
    return host


def state_file(url):
    return STATE_DIR / (hashlib.sha1(url.encode()).hexdigest()[:12] + ".txt")


def summarize(old, new):
    """List lines that really appeared or disappeared. Lines that only moved are ignored."""
    old_lines, new_lines = old.splitlines(), new.splitlines()
    added_c = Counter(new_lines) - Counter(old_lines)
    removed_c = Counter(old_lines) - Counter(new_lines)

    def take(lines, counts):
        out = []
        for line in lines:
            if counts[line] > 0:
                out.append(line)
                counts[line] -= 1
        return out

    added, removed = take(new_lines, added_c), take(old_lines, removed_c)
    parts = []
    if added:
        parts.append("NEW:\n" + "\n".join(added[:25]))
    if removed:
        parts.append("REMOVED:\n" + "\n".join(removed[:15]))
    return "\n\n".join(parts)


def same_content(old, new):
    """True when both versions hold exactly the same lines, just in a different order."""
    return Counter(old.splitlines()) == Counter(new.splitlines())


CHALLENGE_MARKERS = (
    "request is being verified",
    "one moment, please",
    "just a moment",
    "checking your browser",
    "verify you are human",
    "verifying you are human",
    "security verification",
    "enable javascript and cookies",
    "access denied",
    "vérification de sécurité",       # Cloudflare's screen in French
    "vérifie que vous n",
    "en attente de la réponse",
    "attention required",
)
SITE_ERROR_ALERT_AFTER = 3   # 4xx/5xx or Cloudflare / bot-check: alert after 3 failed checks in a row
FAIL_ALERT_AFTER = 12        # any other failure (timeouts, network): alert after 12 in a row


def looks_like_challenge(text):
    """True when the site served its bot-check / 'please wait' page instead of the real one."""
    low = text.lower()
    if len(text.splitlines()) >= 40:
        return False
    cloudflare_screen = "ray id" in low and "cloudflare" in low
    return cloudflare_screen or any(m in low for m in CHALLENGE_MARKERS)


def is_site_error(error):
    """4xx/5xx answers and anything Cloudflare / bot-check related."""
    if isinstance(error, SiteError):
        return True
    if isinstance(error, requests.HTTPError):
        return True
    return "cloudflare" in str(error).lower()


def note_result(url, error=None):
    """Count failed checks in a row per page. Site errors (4xx/5xx, Cloudflare) alert after 3 in a row,
    other failures after 12. One alert per bad spell, and one 'Back to normal' when it recovers."""
    import json
    path = STATE_DIR / ("failures_" + state_file(url).name)
    info = {"total": 0, "site": 0, "alerted": False}
    if path.exists():
        raw = path.read_text().strip()
        try:
            info.update(json.loads(raw)) if raw.startswith("{") else info.update(
                total=int(raw or 0), alerted=int(raw or 0) >= FAIL_ALERT_AFTER)   # older format: a plain count
        except ValueError:
            pass
    if error is None:
        if path.exists():
            path.unlink()
        if info["alerted"]:
            notify(f"Centre: {centre(url)}\nBack to normal: {url} can be checked again.")
        return
    site = is_site_error(error)
    info["total"] += 1
    info["site"] = info["site"] + 1 if site else 0
    due = (site and info["site"] >= SITE_ERROR_ALERT_AFTER) or info["total"] >= FAIL_ALERT_AFTER
    if due and not info["alerted"]:
        info["alerted"] = True
        count = info["site"] if site else info["total"]
        notify(f"Centre: {centre(url)}\nHeads-up: {url} failed the last {count} checks in a row "
               f"(latest problem: {str(error)[:200]}). Changes there may be missed; "
               "the other pages are still being watched.")
    path.write_text(json.dumps(info))


def check(url, render=False):
    new = fetch_text(url, RENDER_SELECTOR if render else SELECTOR, render)
    if looks_like_challenge(new):
        raise SiteError("site served its bot-check (Cloudflare) screen; skipped, saved text kept")
    path = state_file(url)
    if path.exists() and looks_like_challenge(path.read_text(encoding="utf-8")):
        path.unlink()   # an earlier version saved a bot-check page; start fresh quietly
        path.write_text(new, encoding="utf-8")
        return
    if not path.exists():
        path.write_text(new, encoding="utf-8")
        notify(f"Centre: {centre(url)}\nMonitoring started for {url}\n({len(new.splitlines())} lines of text recorded)")
        return
    old = path.read_text(encoding="utf-8")
    if new != old:
        path.write_text(new, encoding="utf-8")
        if same_content(old, new):
            return   # only the order of items changed (e.g. menu rendered differently): no alert
        notify(f"Centre: {centre(url)}\nPAGE CHANGED - check now!\n{url}\n\n{summarize(old, new)}")


def daily_heartbeat():
    """Once per calendar day (India time), confirm on Telegram that the monitor is alive."""
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
    path = STATE_DIR / "last_date.txt"
    last = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    if last != today:
        pages = len(URLS) + len(RENDER_URLS)
        if notify(f"TCF monitor is running for {today} (watching {pages} pages)."):
            path.write_text(today, encoding="utf-8")   # only once the message went out


def main():
    if not (URLS or RENDER_URLS):
        sys.exit("TARGET_URL / RENDER_URL is not set")
    STATE_DIR.mkdir(exist_ok=True)
    deadline = time.time() + RUN_FOR
    targets = [(u, False) for u in URLS] + [(u, True) for u in RENDER_URLS]
    while True:
        daily_heartbeat()
        for url, render in targets:
            try:
                check(url, render)
                note_result(url)
                print(f"{time.strftime('%H:%M:%S')} ok {url}", flush=True)
            except Exception as e:  # site hiccups should not raise false alarms
                note_result(url, e)
                print(f"{time.strftime('%H:%M:%S')} error {url}: {e}", flush=True)
        if time.time() + INTERVAL > deadline:
            break
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
