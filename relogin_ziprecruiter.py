"""
Standalone re-login script. Run by the web UI via /relogin-ziprecruiter SSE
endpoint. Opens a visible Chrome window, waits for the user to log into
ZipRecruiter, then — because ZipRecruiter sits behind a Cloudflare challenge
that headless runs can't pass cold — loads the configured search page in the
same window so any "Just a moment..." check gets solved by hand before the
session (including the cf_clearance cookie) is saved.

Browser setup matches ziprecruiter_scraper.py exactly (real Chrome, genuine
UA): Cloudflare binds cf_clearance to the fingerprint that earned it.
"""
import json
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

SCRIPT_DIR   = Path(__file__).parent
SESSION_FILE = SCRIPT_DIR / "ziprecruiter_session.json"
CONFIG_FILE  = SCRIPT_DIR / "config.json"
BROWSER_ARGS = ["--no-sandbox", "--disable-blink-features=AutomationControlled"]

LOGIN_URL     = "https://www.ziprecruiter.com/authn/login"
FALLBACK_URL  = "https://www.ziprecruiter.com/jobs-search?search=Product+Manager"
LOGIN_MARKERS = ["/authn/", "/login", "/register", "accounts.google.com", "appleid.apple.com", "facebook.com"]


def log(msg):
    print(msg, flush=True)


def _search_url() -> str:
    try:
        url = json.loads(CONFIG_FILE.read_text()).get("ziprecruiter_url", "").strip()
    except Exception:
        url = ""
    return url or FALLBACK_URL


def _challenged(page) -> bool:
    try:
        return "just a moment" in (page.title() or "").lower()
    except Exception:
        return True


def main():
    log("Opening browser — log into ZipRecruiter in the window that appears...")
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=False, args=BROWSER_ARGS)
        except Exception:
            log("Google Chrome not found — falling back to Playwright's bundled Chromium.")
            browser = p.chromium.launch(headless=False, args=BROWSER_ARGS)
        context = browser.new_context(viewport={"width": 1280, "height": 900}, locale="en-US")
        page = context.new_page()
        page.goto(LOGIN_URL, wait_until="domcontentloaded")

        log("Waiting for you to log in (solve any security check shown)...")
        try:
            page.wait_for_url(
                lambda url: "ziprecruiter.com" in url and not any(x in url for x in LOGIN_MARKERS),
                timeout=300_000,
            )
        except Exception:
            log("ERROR: Timed out — please try again.")
            browser.close()
            sys.exit(1)

        log("Logged in — loading your search page to clear the security check...")
        try:
            page.goto(_search_url(), wait_until="domcontentloaded", timeout=45_000)
        except Exception:
            pass
        for _ in range(60):  # up to ~2 min for a manual challenge solve
            if not _challenged(page):
                break
            log("Security check showing — please complete it in the browser window...")
            page.wait_for_timeout(2000)
        else:
            log("ERROR: Security check not completed — please try again.")
            browser.close()
            sys.exit(1)

        page.wait_for_timeout(1500)
        context.storage_state(path=str(SESSION_FILE))
        browser.close()
        log("Session saved. You can close this and run the pipeline.")
        sys.exit(0)


if __name__ == "__main__":
    main()
