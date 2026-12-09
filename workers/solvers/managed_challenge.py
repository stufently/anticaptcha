"""Cloudflare managed challenge ("Just a moment...") solver.

A managed challenge is the interstitial Cloudflare puts in front of a whole
site, not a widget the site embeds (that is Turnstile, see turnstile.py): the
challenge page runs its checks in the browser and, once they pass, sets the
`cf_clearance` cookie and reloads the real page. The worker opens `page_url`,
waits for that to happen and returns Cloudflare's cookies for the page
(cf_clearance, __cf_bm, ...; the site's own session cookies are not returned:
the result is stored in the task row) together with the browser's User-Agent: Cloudflare binds `cf_clearance` to the
User-Agent (and the IP, hence the optional `proxy`) it was issued to.

The solver only waits; it does not click. A challenge that turns interactive
(a checkbox inside the interstitial) ends with a timeout.

Success needs a challenge seen first (JavaScript Detections set cf_clearance
on ordinary pages too; only its markup counts, never a title), then both
signals, held for two polls in a row on the same document:
- no challenge markup left in the DOM (challenge form/containers,
  `window._cf_chl_opt`) and no challenge title ("Just a moment..."). The title
  is only an auxiliary sign: Cloudflare localises the interstitial. The
  challenge-platform script is no sign at all: JavaScript Detections inject it
  into ordinary, already cleared pages too;
- a `cf_clearance` cookie the browser sends to the page's URL
  (`BrowserContext.cookies(url)` applies domain, path and Secure; cookies
  partitioned under another top-level site or a cross-site frame are dropped
  here).
DOM and cookies of a poll must come from one document (same URL and
`performance.timeOrigin`), otherwise the poll counts as unknown.
"""
import asyncio
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from app.utils.browser import browser_manager
from app.utils.captcha_solver import BaseSolver
from workers.solvers.proxy import parse_proxy
from workers.solvers.url_guard import validate_page_url

GOTO_TIMEOUT_MS = 30000
POLL_INTERVAL = 1.0
DEFAULT_TIMEOUT = 120
# two passed polls one POLL_INTERVAL apart, plus slack for slow page calls
MIN_TIMEOUT = 5
MAX_TIMEOUT = 300
# Consecutive polls with both signals before the pass is reported
SETTLE_POLLS = 2
# A page that showed no challenge markup by then is not behind a managed
# challenge: fail instead of waiting out the whole timeout.
NO_CHALLENGE_GRACE = 10.0
# Lower bound for one page call, so a call right at the deadline gets a try
MIN_CALL_TIMEOUT = 0.5
CLEARANCE_COOKIE = "cf_clearance"
# Cookie names Cloudflare documents; an allow-list, not prefixes, so a site's
# own "cf_session" never reaches the task row
CF_COOKIE_NAMES = frozenset(
    {"cf_clearance", "__cf_bm", "__cflb", "_cfuvid", "__cfruid", "__cfseq", "__cfwaitingroom"}
)
CF_COOKIE_PREFIX = "cf_chl_"

STATE_JS = """() => {
    const selectors = [
        '#challenge-form', '#challenge-running', '#challenge-stage',
        '#challenge-body-text', '#cf-challenge-running', '.cf-browser-verification',
        'form[action*="__cf_chl"]',
    ];
    const markup = selectors.some(s => document.querySelector(s) !== null)
        || typeof window._cf_chl_opt !== 'undefined';
    return {markup: markup, title: document.title || '', doc: performance.timeOrigin};
}"""

# Auxiliary only: a page still titled like this is not passed, but a title
# never proves that a challenge was there (only the markup does)
CHALLENGE_TITLES = (
    "just a moment",
    "attention required",
    "checking your browser",
)


def _challenge_title(title: str) -> bool:
    lowered = title.lower()
    return any(marker in lowered for marker in CHALLENGE_TITLES)


def _timeout(value: Any) -> float:
    if value is None:
        return float(DEFAULT_TIMEOUT)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("timeout must be a number of seconds")
    if not MIN_TIMEOUT <= value <= MAX_TIMEOUT:
        raise ValueError(f"timeout must be between {MIN_TIMEOUT} and {MAX_TIMEOUT} seconds")
    return float(value)


def _cf_cookies(cookies: List[Dict[str, Any]], url: str) -> List[Dict[str, Any]]:
    """Cloudflare cookies (by name) that the top-level page at url gets.

    cookies(url) applies domain, path and Secure but not CHIPS partitions: a
    cookie partitioned under another top-level site (the host was framed
    there earlier) is not sent to this page and is dropped."""
    host = _host(url).lower()
    kept = []
    for c in cookies:
        name = str(c.get("name", ""))
        if name not in CF_COOKIE_NAMES and not name.startswith(CF_COOKIE_PREFIX):
            continue
        if c.get("_crHasCrossSiteAncestor"):
            continue  # partitioned under a cross-site frame: not sent top-level
        partition = c.get("partitionKey")
        if partition:
            site = _host(str(partition)).lower()
            if not (host == site or host.endswith("." + site)):
                continue
        kept.append(c)
    return kept


def _host(url: str) -> str:
    try:
        return urlsplit(url).hostname or "?"
    except ValueError:
        return "?"


class CloudflareManagedSolver(BaseSolver):
    """Wait out a Cloudflare managed challenge and return the clearance cookies."""

    async def setup(self):
        pass

    async def cleanup(self):
        pass

    async def solve(self, input_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Args:
            input_data: {
                "page_url": "https://example.com/",  # required
                "proxy": "http://user:pass@host:port",  # optional, as SmartCaptcha
                "timeout": 120,  # optional, seconds to wait, 5..300
            }

        Returns:
            {"success": True, "cookies": [...], "url": str, "user_agent": str,
             "elapsed": float}: Cloudflare's cookies of the final page's host,
            cf_clearance among them. Any failure raises, so the task ends as failed.
        """
        page_url = input_data.get("page_url")
        if not page_url or not isinstance(page_url, str):
            raise ValueError("Missing page_url")
        timeout = _timeout(input_data.get("timeout"))

        # SSRF guard and proxy check before the browser is touched
        page_url = await asyncio.to_thread(validate_page_url, page_url)
        proxy = await asyncio.to_thread(parse_proxy, input_data.get("proxy"))

        print(f"Cloudflare managed: opening {_host(page_url)} (wait up to {timeout:.0f}s)")
        page = await browser_manager.new_page(stealth=True, proxy=proxy)
        try:
            try:
                await page.goto(page_url, timeout=GOTO_TIMEOUT_MS, wait_until="domcontentloaded")
            except Exception as exc:
                # Playwright's message repeats the full URL (query tokens
                # included); the task error and the log get the host only.
                raise RuntimeError(
                    f"navigation to {_host(page_url)} failed: {type(exc).__name__}"
                ) from None
            return await self._wait_for_clearance(page, timeout)
        finally:
            # Closes the page and the context created for a proxy
            await browser_manager.close_page(page)

    async def _wait_for_clearance(self, page, timeout: float) -> Dict[str, Any]:
        start = time.monotonic()
        deadline = start + timeout
        user_agent: Optional[str] = None
        seen_challenge = False
        passed_polls = 0
        passed_doc = None
        last_state = "no state read"

        while True:
            url = page.url
            state = await self._call(page.evaluate(STATE_JS), deadline)
            if user_agent is None:
                user_agent = await self._call(page.evaluate("navigator.userAgent"), deadline)
            cookies = await self._call(page.context.cookies([url]), deadline)
            # DOM and cookies must describe one document: same URL and the same
            # performance.timeOrigin (a reload of the same URL changes it)
            if isinstance(state, dict):
                doc = await self._call(page.evaluate("performance.timeOrigin"), deadline)
                if page.url != url or doc is None or doc != state.get("doc"):
                    state = None
            cookies_read = isinstance(cookies, list)

            host_cookies: List[Dict[str, Any]] = _cf_cookies(cookies, url) if cookies_read else []
            has_clearance = any(c.get("name") == CLEARANCE_COOKIE for c in host_cookies)

            if isinstance(state, dict):
                markup = bool(state.get("markup"))
                challenge = markup or _challenge_title(str(state.get("title", "")))
                seen_challenge = seen_challenge or markup
                if challenge:
                    last_state = "challenge still on the page"
                elif not has_clearance:
                    last_state = "challenge gone but no cf_clearance cookie"
                else:
                    last_state = "passed"
            else:
                # the page is navigating (the challenge reloads it) or hung
                challenge = None

            in_time = time.monotonic() < deadline
            # cf_clearance alone is no proof: JavaScript Detections set it on
            # ordinary pages too, so challenge markup must have been seen first
            passed = challenge is False and has_clearance and seen_challenge
            if passed and user_agent and in_time:
                doc = (url, state.get("doc"))
                passed_polls = passed_polls + 1 if passed_doc == doc else 1
                passed_doc = doc
                if passed_polls >= SETTLE_POLLS:
                    elapsed = time.monotonic() - start
                    print(f"Cloudflare managed: cf_clearance received in {elapsed:.1f}s")
                    return {
                        "success": True,
                        "cookies": host_cookies,
                        "url": url,
                        "user_agent": user_agent,
                        "elapsed": round(elapsed, 1),
                    }
            else:
                passed_polls = 0

            now = time.monotonic()
            grace_over = now - start >= NO_CHALLENGE_GRACE
            # decided on this poll's state only, never on a failed read
            if challenge is False and cookies_read and not seen_challenge and grace_over:
                raise RuntimeError("no Cloudflare managed challenge detected on the page")
            if now >= deadline:
                raise RuntimeError(
                    f"Cloudflare managed challenge not passed within {timeout:.0f}s: {last_state}"
                )
            await asyncio.sleep(min(POLL_INTERVAL, max(0.0, deadline - now)))

    async def _call(self, awaitable, deadline: float):
        """One page call bounded by the time left; None if it fails or hangs
        (execution context destroyed by the challenge's reload, hung JS)."""
        try:
            return await asyncio.wait_for(
                awaitable, max(MIN_CALL_TIMEOUT, deadline - time.monotonic())
            )
        except Exception:
            return None
