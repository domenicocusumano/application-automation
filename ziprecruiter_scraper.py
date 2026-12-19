#!/usr/bin/env python3
"""
ZipRecruiter scraper — collects candidates from a ziprecruiter.com search URL,
then hands them to resume_pipeline (scoring, resume build, sheet logging) the
same way Dynamite/Indeed do. SCRAPE_ONLY = True prints candidates and stops
before that hand-off (for checking the scrape without spending Claude calls).

ARCHITECTURE: an unauthenticated request is served Cloudflare's "Just a
moment..." interstitial (403) — checked live — so this needs a saved session
from relogin_ziprecruiter.py (a real login plus a hand-solved challenge, which
yields cf_clearance). Like indeed_scraper.py it uses real Google Chrome with
its GENUINE user-agent (never overridden) because Cloudflare binds clearance to
the browser fingerprint. Only the "Headless" token is stripped from the UA.

Layout: left pane lists roles, right pane shows whichever one was clicked.
Each kept role is clicked to read its description and apply type:
  - "1-click apply": ZipRecruiter hosts the application. NEVER clicked (that
    would submit one). Its listing URL goes in "Linked In URL" and also stands
    in for "URL" (no external address exists).
  - plain "Apply": opens the employer's site in a new window; that address is
    captured and goes in "URL", with the listing URL in "Linked In URL".

Pagination is path-based: page 2 is /jobs-search/2?<same query string>.
"""

import asyncio
import json
import os
import random
import re
import sys
from pathlib import Path
from typing import Optional, List
from urllib.parse import urlparse, urlencode, parse_qsl, urlunparse

from dotenv import load_dotenv
from playwright.async_api import async_playwright

from dedup_common import pairs_match
from dynamite_scraper import (
    is_excluded_title, is_matching_title, is_valid_location, seniority_score,
    load_applied_jobs,
    _DEFAULT_EXCLUDED_TITLES, _DEFAULT_EXCLUDED_TITLE_WORDS,
    _DEFAULT_TITLE_KEYWORDS, _DEFAULT_SENIORITY_TIERS,
)

load_dotenv()

SCRIPT_DIR     = Path(__file__).parent
CONFIG_FILE    = SCRIPT_DIR / "config.json"
SESSION_FILE   = SCRIPT_DIR / "ziprecruiter_session.json"
DEBUG_HTML     = SCRIPT_DIR / "ziprecruiter_debug.html"
MAX_PAGES      = 20
MAX_CANDIDATES = 10
NAV_TIMEOUT    = 40_000
SCRAPE_ONLY    = False
DETAIL_PAUSE_RANGE = (1.5, 3.0)

BROWSER_ARGS = ["--no-sandbox", "--disable-blink-features=AutomationControlled"]


def log(msg: str):
    print(msg, flush=True)


def load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text())
    except Exception:
        return {}


def check_ziprecruiter_session():
    """Cookie-only expiry check, mirrors check_indeed_session(). Returns (valid, reason)."""
    import time
    if not SESSION_FILE.exists():
        return False, "No session file found"
    try:
        data = json.loads(SESSION_FILE.read_text())
        cookies = [c for c in data.get("cookies", []) if "ziprecruiter.com" in c.get("domain", "")]
        if not cookies:
            return False, "No ziprecruiter.com cookies — please re-login"
        now = time.time()
        if all(c.get("expires", -1) != -1 and c["expires"] < now for c in cookies):
            return False, "Session cookies expired — please re-login"
        return True, "Session active"
    except Exception as e:
        return False, f"Could not read session file: {e}"


def _unheadless(ua: str) -> str:
    return ua.replace("HeadlessChrome/", "Chrome/")


async def launch_browser(pw):
    try:
        browser = await pw.chromium.launch(channel="chrome", headless=True, args=BROWSER_ARGS)
    except Exception as e:
        log(f"[ZipRecruiter] Google Chrome not available ({str(e).splitlines()[0][:80]}) — "
            "falling back to bundled Chromium (more likely to be challenged).")
        browser = await pw.chromium.launch(headless=True, args=BROWSER_ARGS)
    probe = await browser.new_context()
    try:
        ua = await (await probe.new_page()).evaluate("() => navigator.userAgent")
    finally:
        await probe.close()
    return browser, _unheadless(ua)


def _page_url(start_url: str, page_num: int) -> str:
    """page_num is 1-based; page 1 keeps the URL exactly as pasted. Later pages
    put the number in the path (/jobs-search/2?...) and keep the query."""
    u = urlparse(start_url)
    base = re.sub(r"/\d+/?$", "", u.path.rstrip("/")) or "/jobs-search"
    if page_num <= 1:
        return urlunparse(u._replace(path=base))
    return urlunparse(u._replace(path=f"{base}/{page_num}"))


async def _challenged(page) -> bool:
    try:
        title = (await page.title() or "").lower()
    except Exception:
        return True
    return "just a moment" in title or "security check" in title or "attention required" in title


# Runs in the page: finds each result card in the left pane, tags it with
# data-zr-idx (so Python can click exactly that element), and returns its text
# lines. Card text order is company, title, "City, ST · On-site", salary, badges
# ("New", "1-click apply") — parsed positionally unless a heading is present,
# since ZipRecruiter's class names are obfuscated and change.
_EXTRACT_JS = r"""() => {
  const cards = [...document.querySelectorAll('article[data-testid^="job-card-"]')];
  const out = [];
  cards.forEach((card, i) => {
    card.setAttribute('data-zr-idx', String(i));
    const lines = card.innerText.split('\n').map(s => s.trim()).filter(Boolean);
    const h = card.querySelector('[data-testid="serp-job-card-title"], h2');
    const co = card.querySelector('a[href*="/co/"]');
    out.push({ idx: i, lines: lines.slice(0, 25), heading: h ? h.innerText.trim() : '',
               company: co ? co.innerText.trim() : '', href: '' });
  });
  return out;
}"""

# Runs in the page after a card click: reads the right-hand detail pane.
_DETAIL_JS = r"""() => {
  const root = document.querySelector('[data-testid="right-pane"]');
  if (!root) return null;
  const det = root.querySelector('[data-testid="job-details"]') || root;
  const b = root.querySelector('[data-testid="apply-now-button"]');
  if (b) b.setAttribute('data-zr-apply', '1');
  return {
    text: det.innerText.slice(0, 9000),
    applyLabel: b ? ((b.innerText || b.getAttribute('aria-label') || '').trim()) : '',
    applyHref: b && b.tagName === 'A' ? b.href : '',
  };
}"""

_SALARY_RE = re.compile(r"^\$|/(hr|yr|hour|year|mo)\b|\bper (hour|year)\b", re.I)


def _clean_card(raw: dict) -> Optional[dict]:
    lines = raw.get("lines", [])
    heading = (raw.get("heading") or "").split("\n")[0].strip()
    if heading and heading in lines:
        title = heading
        rest = [l for l in lines if l != title]
        company = rest[0] if rest else ""
    elif len(lines) >= 2:
        company, title = lines[0], lines[1]   # company, title, location, salary, badges
        rest = [l for i, l in enumerate(lines) if i not in (0, 1)]
    else:
        return None
    location = next((l for l in lines if "·" in l or re.search(r",\s*[A-Z]{2}\b|remote|hybrid", l, re.I)
                     if l not in (title, company)), "")
    salary = next((l for l in lines if _SALARY_RE.search(l)), "")
    if not title or len(title) > 150:
        return None
    return {
        "title": title, "company": company, "location": location, "salary": salary,
        "href": raw.get("href", ""), "idx": raw["idx"],
        "one_click_badge": any(re.search(r"1-click apply", l, re.I) for l in lines),
        "description": "", "easy_apply": False,
    }


async def _open_card(page, job: dict) -> Optional[dict]:
    """Clicks the card, waits for the detail pane to switch to it, returns
    {text, applyLabel, applyHref} or None."""
    card = page.locator(f'[data-zr-idx="{job["idx"]}"]').first
    try:
        await card.scroll_into_view_if_needed(timeout=5000)
        # The card is covered by a transparent overlay button that owns the
        # click, so click that directly instead of the visible title.
        await card.locator('[data-testid="job-card-overlay"]').first.dispatch_event("click")
    except Exception as e:
        log(f"     (could not click card: {str(e).splitlines()[0][:80]})")
        return None
    # The pane swaps in place; wait until its text mentions this job's title.
    detail = None
    for _ in range(8):
        await page.wait_for_timeout(700)
        detail = await page.evaluate(_DETAIL_JS)
        if detail and detail["applyLabel"] and job["title"].lower()[:30] in detail["text"].lower():
            return detail
    return detail


def _tidy_url(u: str) -> str:
    """Drop empty query params (ZipRecruiter leaves ~10 of them on the URL)."""
    p = urlparse(u)
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if v != ""]
    return urlunparse(p._replace(query=urlencode(q)))


def _is_zip_host(url: str) -> bool:
    return "ziprecruiter.com" in (urlparse(url).netloc or "").lower()


async def _capture_external_url(page, job: dict, detail: dict) -> str:
    """Plain "Apply" is a link (target=_blank) to a ZipRecruiter /job-redirect
    hop that lands on the employer's site. Rather than fight the new-window
    click, open that same link in a scratch tab, let the redirect chain settle,
    record the final address, and close the tab. Returns "" if it never left
    ZipRecruiter."""
    href = detail.get("applyHref") or ""
    if not href:
        return ""
    if not _is_zip_host(href):
        return href
    tab = await page.context.new_page()
    url, stable = "", 0
    try:
        try:
            await tab.goto(href, wait_until="commit", timeout=20000)
        except Exception as e:
            log(f"     (apply link did not load: {str(e).splitlines()[0][:80]})")
        for _ in range(12):  # ~12s max; done once the address stops changing
            await tab.wait_for_timeout(1000)
            cur = tab.url
            if cur and cur != "about:blank" and not _is_zip_host(cur):
                stable = stable + 1 if cur == url else 0
                url = cur
                if stable >= 2:
                    break
    finally:
        await tab.close()
    return url


async def scrape_ziprecruiter(start_url: str, config: dict) -> List[dict]:
    candidates: List[dict] = []
    seen_fp: set = set()

    preferred_locs  = config.get("preferred_locations", ["remote", "miami"])
    seniority_tiers = config.get("seniority_tiers", _DEFAULT_SENIORITY_TIERS)
    title_keywords  = [k.lower() for k in config.get("title_keywords", _DEFAULT_TITLE_KEYWORDS)]
    excl_titles     = [k.lower() for k in config.get("excluded_titles", list(_DEFAULT_EXCLUDED_TITLES))]
    excl_words      = [k.lower() for k in config.get("excluded_title_words", list(_DEFAULT_EXCLUDED_TITLE_WORDS))]
    max_candidates  = int(os.environ.get("MAX_CANDIDATES_OVERRIDE") or config.get("max_candidates") or MAX_CANDIDATES)

    log(f"[ZipRecruiter] Starting — target: {max_candidates} candidates")
    log(f"[ZipRecruiter] Search URL: {start_url}")
    valid, reason = check_ziprecruiter_session()
    log(f"[ZipRecruiter] Session: {reason}")
    if not valid:
        log("[ZipRecruiter] Use Re-login ZipRecruiter on the Run tab first — logged-out requests are blocked by Cloudflare.")
    log("")

    applied_pairs, applied_urls = load_applied_jobs()
    kept = not_pm = excluded = bad_location = already_app = dup = 0

    async with async_playwright() as pw:
        browser, ua = await launch_browser(pw)
        kw = dict(viewport={"width": 1280, "height": 900}, locale="en-US", user_agent=ua)
        if SESSION_FILE.exists():
            kw["storage_state"] = str(SESSION_FILE)
        context = await browser.new_context(**kw)
        page = await context.new_page()

        for page_num in range(1, MAX_PAGES + 1):
            url = _page_url(start_url, page_num)
            log(f"\n[ZipRecruiter] ── Page {page_num} ─────────────────────────────")
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT)
                await page.wait_for_timeout(4000)
            except Exception as e:
                log(f"[ZipRecruiter] ERROR loading page {page_num}: {str(e).splitlines()[0][:120]}")
                break

            if await _challenged(page):
                for _ in range(5):
                    await page.wait_for_timeout(3000)
                    if not await _challenged(page):
                        break
                else:
                    log("[ZipRecruiter] Blocked by Cloudflare security check (status "
                        f"{resp.status if resp else '?'}). Click Re-login ZipRecruiter to solve it, then retry.")
                    break

            # Let lazy-loaded cards render.
            for _ in range(4):
                await page.mouse.wheel(0, 1800)
                await page.wait_for_timeout(600)

            raws = await page.evaluate(_EXTRACT_JS)
            cards = [c for c in (_clean_card(r) for r in raws) if c]
            log(f"[ZipRecruiter] {len(cards)} cards found on page")
            for c in cards:
                log(f"     card: {c['title']} @ {c['company']} | {c['location']}")

            if not cards and page_num > 1:
                log("[ZipRecruiter] No more results — done.")
                break
            if not cards:
                try:
                    DEBUG_HTML.write_text(await page.content(), encoding="utf-8")
                    log(f"[ZipRecruiter] No cards recognised — saved page HTML to {DEBUG_HTML.name} for selector tuning.")
                except Exception:
                    pass
                break

            new_on_page = 0
            for job in cards:
                if len(candidates) >= max_candidates:
                    break
                title = job["title"]
                fp = (job["company"].lower().strip(), title.lower().strip())
                if fp in seen_fp:
                    dup += 1
                    log(f"  – Duplicate (already seen this run): {title} @ {job['company']}")
                    continue
                seen_fp.add(fp)
                new_on_page += 1

                if is_excluded_title(title, excl_titles, excl_words):
                    excluded += 1
                    log(f"  – Excluded title: {title} @ {job['company']}"); continue
                if not is_matching_title(title, title_keywords):
                    not_pm += 1
                    log(f"  – Title doesn't match any Title Keyword: {title} @ {job['company']}"); continue
                if not is_valid_location(job["location"], preferred_locs):
                    bad_location += 1
                    log(f"  – Location filtered ({job['location']}): {title} @ {job['company']}"); continue
                # Pair match only: ZipRecruiter listing URLs carry their identity
                # in the query string, which the sheet-side normalize_url strips,
                # so URL dedup on them would collapse every listing into one.
                if pairs_match(fp[0], fp[1], applied_pairs):
                    already_app += 1
                    log(f"  – Already in Applications/Skips: {title} @ {job['company']}"); continue

                # Passed the cheap card-text filters — now open it for the
                # description and apply type.
                detail = await _open_card(page, job)
                await asyncio.sleep(random.uniform(*DETAIL_PAUSE_RANGE))
                if not detail:
                    log(f"  ✗ Could not read detail pane for: {title} @ {job['company']}")
                    continue

                label = (detail.get("applyLabel") or "").lower()
                listing_url = page.url if page.url != url else job["href"]
                job["listing_url"] = _tidy_url(listing_url or job["href"] or url)
                job["description"] = detail["text"]

                if label in ("applied", "applied!"):
                    job["apply_kind"] = "already applied"
                    already_app += 1
                    log(f"  – Skipping (ZipRecruiter shows Applied): {title} @ {job['company']}")
                    continue
                if job["one_click_badge"] or label in ("1-click apply", "quick apply", "continue"):
                    # Never click — that would submit an application.
                    job["apply_kind"] = "1-click apply"
                    job["apply_url"] = ""
                elif label.startswith("apply"):
                    ext = await _capture_external_url(page, job, detail)
                    job["apply_kind"] = "external" if ext else "external (address not captured)"
                    job["apply_url"] = ext
                    await asyncio.sleep(random.uniform(*DETAIL_PAUSE_RANGE))
                else:
                    job["apply_kind"] = "unknown (no apply button found)"
                    job["apply_url"] = ""

                # URL = employer address; falls back to the listing itself when
                # there isn't one (1-click apply, or capture failed).
                job["url"]          = job["apply_url"] or job["listing_url"]
                job["linkedin_url"] = job["listing_url"]

                score, tier = seniority_score(title, seniority_tiers)
                job["score"]  = score
                job["reason"] = f"Seniority: {tier}" if tier else "No seniority tier matched"
                kept += 1
                candidates.append(job)
                log(f"  ✓ Candidate #{len(candidates)} found: {title} @ {job['company']}  [{job['apply_kind']}]")

            log(f"\n  Kept {kept} | Not PM: {not_pm} | Excluded: {excluded} "
                f"| Bad location: {bad_location} | Already applied: {already_app} | Dup: {dup}")
            log(f"  Candidates so far: {len(candidates)} / {max_candidates}")

            if len(candidates) >= max_candidates:
                log(f"\n[ZipRecruiter] Reached {max_candidates} candidates — done scraping.")
                break
            if new_on_page == 0:
                log("\n[ZipRecruiter] No new jobs on this page — done.")
                break

        await browser.close()

    candidates.sort(key=lambda j: j["score"], reverse=True)

    log(f"\n[ZipRecruiter] {'═' * 52}")
    log(f"[ZipRecruiter] Candidates collected: {len(candidates)} / {max_candidates}")
    if candidates:
        log("\n[ZipRecruiter] Candidate list (sorted by seniority score):")
        for i, job in enumerate(candidates, 1):
            log(f"\n  {i}. {job['title']}  [{job['score']}/10]")
            log(f"     Company:    {job.get('company') or '?'}")
            log(f"     Location:   {job.get('location') or '?'}")
            if job.get("salary"):
                log(f"     Salary:     {job['salary']}")
            log(f"     Apply type: {job.get('apply_kind')}")
            log(f"     URL:        {job['url']}")
            log(f"     Linked In URL: {job['linkedin_url']}")
    else:
        log("[ZipRecruiter] No candidates found. Check your search URL, session, or loosen the filters.")
    return candidates


if __name__ == "__main__":
    _config = load_config()
    _url = _config.get("ziprecruiter_url", "").strip()
    if not _url:
        log("[ZipRecruiter] ERROR: No ZipRecruiter URL set. Go to Settings and enter your search URL.")
        sys.exit(1)

    _candidates = asyncio.run(scrape_ziprecruiter(_url, _config))

    if SCRAPE_ONLY:
        log("\n[ZipRecruiter] Scrape-only mode — not scoring, no resumes built, nothing logged to the sheet.")
        sys.exit(0)

    if not _candidates:
        log("\n[ZipRecruiter] No candidates to score — exiting.")
        sys.exit(0)

    # The right-pane JD was read off the live page moments ago; the pipeline
    # shouldn't re-fetch it (the employer ATS or a session-gated listing page
    # would usually return a worse or empty result).
    for _job in _candidates:
        _job["_use_scraped_description"] = True

    from run_collected import collect_only_path, dump_candidates
    if collect_only_path():
        dump_candidates(_candidates, "ziprecruiter")
        sys.exit(0)

    log("\n[ZipRecruiter] Handing off to resume pipeline...\n")
    from resume_pipeline import run_pipeline
    run_pipeline(_candidates)
