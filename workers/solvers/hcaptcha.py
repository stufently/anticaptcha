"""hCaptcha solver"""
import asyncio
import hashlib
import io
import re
import time
from typing import Any, Dict, Optional

from PIL import Image

from workers.classifiers.vision_llm import VisionLLMClassifier
from workers.solvers.hcaptcha_arrows import pick_arrows
from workers.solvers.url_guard import validate_page_url
from workers.solvers.widget_page import check_browser_input, install_widget_page

# Optional: Playwright for browser automation
try:
    from app.utils.captcha_solver import BaseSolver
    from app.utils.browser import browser_manager
    from app.config import settings
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False
    # Fallback base class for testing
    class BaseSolver:
        pass


# The checkbox lives in its own iframe. A broader `hcaptcha` match also catches
# the challenge frame, and clicking through two matched frames is a strict-mode
# violation, so the selector pins the checkbox frame by its URL parameter.
CHECKBOX_FRAME = 'iframe[src*="frame=checkbox"]'
CHALLENGE_FRAME = 'iframe[src*="frame=challenge"]'

TOKEN_JS = """() => {
    const input = document.querySelector('input[name="h-captcha-response"]');
    if (input && input.value) return input.value;
    if (window.hcaptcha && typeof window.hcaptcha.getResponse === 'function') {
        try { return window.hcaptcha.getResponse() || null; } catch (e) { return null; }
    }
    return null;
}"""

# The challenge frame's DOM (checked live 2026-12-03)
PROMPT_TEXT = ".prompt-text"
SUBMIT_BUTTON = ".button-submit"
REFRESH_BUTTON = ".refresh.button"
DISPLAY_ERROR = ".display-error"
CANVAS = "canvas"
TASK = ".task"
TASK_GRID = ".task-grid"
TASK_IMAGE = ".task-image"
GRID_TASKS = 9

TASK_IMAGES_JS = "els => els.map(e => getComputedStyle(e).backgroundImage)"

CHECKBOX_ELEMENT = "#checkbox"
FRAME_TIMEOUT_MS = 20000
CLICK_TIMEOUT_MS = 10000
POLL_INTERVAL = 0.5
DEADLINE_SECONDS = 20
# Each token read is bounded by the time left before the deadline (at least
# this much): hung page JavaScript must not hold the worker past it.
MIN_EVAL_TIMEOUT = 0.5
CHECKBOX_TOKEN_TIMEOUT = 6   # seconds to poll for a token after the checkbox click
CALL_TIMEOUT = 5             # bound on one page call made outside a poll
CHALLENGE_POLL_INTERVAL = 0.25

MAX_ROUNDS = 3
MAX_PAGES = 5
MAX_REFRESHES = 3
OUTCOME_TIMEOUT = 10
# The page sets the size of the canvas / grid: a bigger one is not screenshotted
MAX_SHOT_SIDE = 1000

ARROW_WORD = re.compile(r"\barrows?\b", re.IGNORECASE)
# hCaptcha writes the count as a digit or a word ("Click the TWO points ...")
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                "seven": 7, "eight": 8, "nine": 9, "ten": 10}
NUMBER = re.compile(r"\b(\d+|" + "|".join(NUMBER_WORDS) + r")\b", re.IGNORECASE)
POINTS_LIMIT = 6    # vision_backends.POINTS_MAX
ARROWS_LIMIT = 16   # vision_backends.ARROWS_MAX


class HcaptchaSolver(BaseSolver):
    """Solve hCaptcha: the checkbox, then the interactive challenge.

    From a datacenter IP the checkbox almost always opens a challenge. It is
    read and answered page by page (a canvas task — arrows or "click the
    object" — or a 3x3 grid) in up to MAX_ROUNDS rounds; anything else is
    refreshed up to MAX_REFRESHES times and then refused with a RuntimeError.

    Every challenge helper takes a `root` — anything with a `.locator()`
    method: in production `page.frame_locator('iframe[src*="frame=challenge"]')`,
    in the unit tests the page itself carrying a fake challenge DOM.
    """

    def __init__(self):
        super().__init__()
        self.vision_classifier = None
        self._refreshes = 0
        self._owns_classifier = False
        self._token = None  # the token a wait saw, kept so it is not re-read

    async def setup(self):
        """Initialize solver: the vision classifier the challenge needs."""
        self._classifier()

    async def cleanup(self):
        """Remove the temp directory of the classifier this solver created."""
        if self._owns_classifier and isinstance(self.vision_classifier, VisionLLMClassifier):
            self.vision_classifier.cleanup()
            self.vision_classifier = None
            self._owns_classifier = False

    def _classifier(self) -> VisionLLMClassifier:
        """The VisionLLMClassifier, created on first need.

        Anything else found here is replaced: the library path (unified.py)
        assigns a HybridClassifier, which cannot locate points. A
        VisionLLMClassifier assigned beforehand is kept as it is.
        """
        if not isinstance(self.vision_classifier, VisionLLMClassifier):
            classifier = VisionLLMClassifier()
            classifier.vision_model = settings.hcaptcha_vision_model
            # qwen4-max sometimes aborts the run on a budget of 5 (2 of 10)
            classifier.max_tool_calls = 10
            self.vision_classifier = classifier
            self._owns_classifier = True
        return self.vision_classifier

    async def solve(self, input_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Solve hCaptcha

        Args:
            input_data: {
                "site_key": "...",
                "page_url": "https://example.com",
                "render_mode": "page" | "widget"  # optional, default "page"
            }

        Returns:
            {"token": "..."}
        """
        site_key, page_url, render_mode = check_browser_input(input_data)

        # SSRF guard before the browser is touched (shared by all URL solvers)
        page_url = await asyncio.to_thread(validate_page_url, page_url)

        page = await browser_manager.new_page(stealth=True)

        try:
            if render_mode == "widget":
                # The client's page may be closed to this IP by a WAF (the public
                # hCaptcha demo answers 403 to datacenters) while the provider's
                # scripts are reachable: serve the widget ourselves.
                await install_widget_page(page, page_url, "hcaptcha", site_key)

            await page.goto(page_url, timeout=60000)

            await page.wait_for_selector(CHECKBOX_FRAME, timeout=FRAME_TIMEOUT_MS)
            await page.frame_locator(CHECKBOX_FRAME).locator(CHECKBOX_ELEMENT).click(
                timeout=CLICK_TIMEOUT_MS
            )
            print("🖱️ hCaptcha: checkbox clicked, polling for the token")

            token = await self._poll_token(page, CHECKBOX_TOKEN_TIMEOUT)
            if not token:
                root = page.frame_locator(CHALLENGE_FRAME)
                token = await self._wait_challenge(page, root)
                if not token:
                    print("⚠️ hCaptcha: interactive challenge, solving it")
                    token = await self._solve_challenge(page, root)
            # the log gets the length only, never the token itself
            print(f"✅ hCaptcha: token received ({len(token)} chars)")
            return {"token": token}

        finally:
            await page.close()

    # --- token ---------------------------------------------------------------

    async def _poll_token(self, page, timeout: Optional[float] = None) -> Optional[str]:
        """Poll the token for `timeout` seconds (DEADLINE_SECONDS when None);
        None when it never arrives."""
        deadline = time.monotonic() + (DEADLINE_SECONDS if timeout is None else timeout)

        while True:
            token = await self._read_token(page, deadline)
            if token:
                return token
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(POLL_INTERVAL)

    async def _read_token(self, page, deadline: Optional[float] = None) -> Optional[str]:
        """One token poll; None when the page is not ready, has no token yet or
        its JavaScript does not answer before the deadline."""
        if deadline is None:
            deadline = time.monotonic() + DEADLINE_SECONDS
        timeout = max(MIN_EVAL_TIMEOUT, deadline - time.monotonic())
        try:
            return await asyncio.wait_for(page.evaluate(TOKEN_JS), timeout) or None
        except Exception:
            return None

    # --- bounded page calls ----------------------------------------------------

    @staticmethod
    def _budget(deadline: Optional[float]) -> float:
        """Seconds one page call may take: what is left of `deadline`, never
        less than MIN_EVAL_TIMEOUT, and CALL_TIMEOUT outside a poll."""
        if deadline is None:
            return CALL_TIMEOUT
        return max(deadline - time.monotonic(), MIN_EVAL_TIMEOUT)

    async def _bounded(self, awaitable, deadline: Optional[float] = None):
        return await asyncio.wait_for(awaitable, self._budget(deadline))

    async def _click(self, locator, **kwargs) -> None:
        await asyncio.wait_for(
            locator.click(timeout=CLICK_TIMEOUT_MS, **kwargs), CLICK_TIMEOUT_MS / 1000 + 1
        )

    async def _screenshot(self, locator, deadline: Optional[float] = None) -> Optional[bytes]:
        """Screenshot of `locator`, or None when the page has made it empty or
        bigger than MAX_SHOT_SIDE since it was read: the size is checked again
        right before the shot (the page sets it, and an unbounded canvas would
        be rendered into memory)."""
        budget = min(CLICK_TIMEOUT_MS / 1000, self._budget(deadline))
        box = await self._bounded(locator.bounding_box(), deadline)
        if not box or not (0 < box["width"] <= MAX_SHOT_SIDE and 0 < box["height"] <= MAX_SHOT_SIDE):
            return None
        return await asyncio.wait_for(locator.screenshot(timeout=budget * 1000), budget + 1)

    async def _text(self, root, selector: str, deadline: Optional[float] = None) -> str:
        """Whitespace-normalized text of the first match; "" when there is none."""
        locator = root.locator(selector).first
        if not await self._bounded(locator.count(), deadline):
            return ""
        text = await self._bounded(locator.text_content(), deadline)
        return " ".join((text or "").split())

    async def _attr(self, root, selector: str, name: str, deadline: Optional[float] = None) -> str:
        locator = root.locator(selector).first
        if not await self._bounded(locator.count(), deadline):
            return ""
        return await self._bounded(locator.get_attribute(name), deadline) or ""

    async def _error_visible(self, root, deadline: Optional[float] = None) -> bool:
        """`.display-error` is shown. It stays in the DOM and keeps an
        offsetParent while hidden, so only `aria-hidden="false"` counts."""
        try:
            return await self._attr(root, DISPLAY_ERROR, "aria-hidden", deadline) == "false"
        except Exception:
            return False

    # --- challenge ---------------------------------------------------------------

    async def _wait_challenge(self, page, root) -> Optional[str]:
        """Wait for the challenge task to appear; a token arriving meanwhile is
        returned instead. None means the challenge is on screen."""
        deadline = time.monotonic() + FRAME_TIMEOUT_MS / 1000
        while True:
            token = await self._read_token(page, deadline)
            if token:
                return token
            try:
                prompt = await self._text(root, PROMPT_TEXT, deadline)
            except Exception:
                prompt = ""  # the frame is not there yet
            if prompt:
                return None
            if time.monotonic() >= deadline:
                raise RuntimeError("hCaptcha: neither token nor challenge")
            await asyncio.sleep(POLL_INTERVAL)

    async def _read_challenge(self, root, deadline: Optional[float] = None) -> dict:
        """What the challenge shows: prompt, kind, submit button aria-label.

        `box` is the bounding box of what gets screenshotted (canvas or grid).
        The page sets its size, so a missing, empty or oversized box makes the
        challenge "unsupported" before any screenshot is taken.
        """
        prompt = await self._text(root, PROMPT_TEXT, deadline)
        tasks = await self._bounded(root.locator(TASK).count(), deadline)
        canvases = await self._bounded(root.locator(CANVAS).count(), deadline)
        submit = await self._attr(root, SUBMIT_BUTTON, "aria-label", deadline)
        if tasks == GRID_TASKS:
            kind, target = "grid", TASK_GRID
        elif canvases and not tasks:
            kind, target = "canvas", CANVAS
        else:
            kind, target = "unsupported", None
        box = None
        if target is not None:
            locator = root.locator(target).first
            if await self._bounded(locator.count(), deadline):
                box = await self._bounded(locator.bounding_box(), deadline)
            if not box or not (0 < box["width"] <= MAX_SHOT_SIDE and 0 < box["height"] <= MAX_SHOT_SIDE):
                kind, box = "unsupported", None
        return {"prompt": prompt, "kind": kind, "submit": submit, "box": box}

    async def _fingerprint(self, root, deadline: Optional[float] = None):
        """What identifies the page on screen: the canvas pixels or the grid
        pictures. The prompt is the same on page 2, so it decides nothing."""
        ch = await self._read_challenge(root, deadline)
        if ch["kind"] == "canvas":
            shot = await self._screenshot(root.locator(CANVAS).first, deadline)
            if shot is not None:
                return ("canvas", hashlib.sha256(shot).hexdigest())
        if ch["kind"] == "grid":
            images = await self._bounded(root.locator(TASK_IMAGE).evaluate_all(TASK_IMAGES_JS), deadline)
            return ("grid", tuple(images))
        return ("unsupported", ch["prompt"], ch["submit"], ch["kind"])

    async def _solve_challenge(self, page, root) -> str:
        """Answer the challenge round after round until hCaptcha issues a token."""
        self._refreshes = 0
        for round_no in range(MAX_ROUNDS):
            token = await self._play_round(page, root, round_no)
            if token:
                return token
            print(f"🔁 hCaptcha: round {round_no + 1} not accepted, trying again")
        raise RuntimeError("hCaptcha: challenge not solved in 3 rounds")

    async def _play_round(self, page, root, round_no: int) -> Optional[str]:
        """Up to MAX_PAGES pages; the token, or None when the round is lost."""
        for page_no in range(MAX_PAGES):
            token = await self._answer_page(page, root, round_no, page_no)
            if token:
                return token
            submit = await self._attr(root, SUBMIT_BUTTON, "aria-label")
            before = await self._fingerprint(root)
            stale_error = await self._error_visible(root)
            await self._click(root.locator(SUBMIT_BUTTON).first)
            if "Verify" in submit:
                outcome = await self._wait_outcome(page, root, OUTCOME_TIMEOUT, stale_error)
                if outcome == "token":
                    return self._token
                if outcome == "retry":
                    return await self._settle_retry(page, root, before)
                raise RuntimeError("hCaptcha: no outcome after verify")
            change = await self._wait_page_change(page, root, before, stale_error)
            if change == "token":
                return self._token
            if change == "retry":
                return await self._settle_retry(page, root, before)
            if change != "changed":
                raise RuntimeError("hCaptcha: page did not change after next")
        return None

    async def _settle_retry(self, page, root, before) -> Optional[str]:
        """After "Please try again" the new task comes ~2 s later: wait for it,
        so the next round does not answer the old picture. The token, if one
        arrives meanwhile; None otherwise (the next round starts either way)."""
        if await self._wait_page_change(page, root, before, stale_error=True) == "token":
            return self._token
        return None

    async def _answer_page(self, page, root, round_no: int, page_no: int) -> Optional[str]:
        """Click the answer to the page on screen; refresh what cannot be
        answered. None once answered; the token if one arrives on a refresh."""
        while True:
            ch = await self._read_challenge(root)
            print(
                f"🎯 hCaptcha round {round_no + 1}/{MAX_ROUNDS} page {page_no + 1}: "
                f"kind={ch['kind']}"
            )
            if ch["kind"] != "unsupported" and await self._answer(root, ch):
                return None
            if self._refreshes >= MAX_REFRESHES:
                raise RuntimeError("hCaptcha: unsupported challenge type")
            self._refreshes += 1
            print(f"🔄 hCaptcha: refresh {self._refreshes}/{MAX_REFRESHES}")
            before = await self._fingerprint(root)
            await self._click(root.locator(REFRESH_BUTTON).first)
            # a refresh is not a page: wait for the new task, but a refresh that
            # shows the same kind of task again is not an error
            if await self._wait_page_change(
                page, root, before, await self._error_visible(root)
            ) == "token":
                return self._token

    async def _answer(self, root, ch) -> bool:
        """Click the answer; False when there is nothing to click."""
        if ch["kind"] == "grid":
            return await self._answer_grid(root, ch)
        return await self._answer_canvas(root, ch)

    @staticmethod
    def _count(prompt: str, limit: int) -> int:
        """How many objects the prompt asks for: its first number (digits or
        a word), else 1."""
        found = NUMBER.search(prompt)
        if not found:
            return 1
        word = found.group(1).lower()
        value = NUMBER_WORDS[word] if word in NUMBER_WORDS else int(word)
        return max(1, min(value, limit))

    async def _vision(self, call):
        """The classifier's answer; None when the answer did not parse (a
        ValueError: wrong shape or count), so the caller refreshes the task
        instead of failing it. Any other failure ends the solve."""
        try:
            return await call
        except asyncio.CancelledError:
            raise
        except ValueError:
            print("hCaptcha: vision answer unusable, refreshing")
            return None
        except Exception as exc:
            # type only: the message may quote the attacker-shaped answer
            raise RuntimeError(
                f"hCaptcha: vision classifier unavailable ({type(exc).__name__})"
            ) from None

    async def _answer_canvas(self, root, ch) -> bool:
        canvas = root.locator(CANVAS).first
        shot = await self._screenshot(canvas)
        if shot is None:
            return False
        shot_w, shot_h = Image.open(io.BytesIO(shot)).size
        classifier = self._classifier()
        prompt = ch["prompt"]
        if ARROW_WORD.search(prompt):
            k = self._count(prompt, ARROWS_LIMIT)
            found = await self._vision(classifier.locate_shape_and_arrows(shot))
            if found is None:
                return False
            star, arrows = found
            scale = (shot_w / 1000, shot_h / 1000)
            picked = pick_arrows(
                shot,
                (star[0] * scale[0], star[1] * scale[1]),
                [(x * scale[0], y * scale[1]) for x, y in arrows],
                k,
            )
            print(f"hCaptcha: {len(arrows)} arrow(s) located, {len(picked)} picked of {k}")
            # fewer than asked is a wrong answer for sure: refresh instead
            if len(picked) < k:
                return False
        else:
            k = self._count(prompt, POINTS_LIMIT)
            points = await self._vision(classifier.locate_points(shot, prompt, max_points=k))
            if points is None:
                return False
            picked = [(x * shot_w / 1000, y * shot_h / 1000) for x, y in points]
            print(f"hCaptcha: {len(picked)} point(s) located")
        if not picked:
            return False
        box = ch["box"]
        for x, y in picked:
            position = {
                "x": min(max(x * box["width"] / shot_w, 0), box["width"] - 1),
                "y": min(max(y * box["height"] / shot_h, 0), box["height"] - 1),
            }
            await self._click(canvas, position=position)
        return True

    async def _answer_grid(self, root, ch) -> bool:
        shot = await self._screenshot(root.locator(TASK_GRID).first)
        if shot is None:
            return False
        indices = await self._vision(self._classifier().classify_tiles(shot, ch["prompt"], "3x3"))
        if indices is None:
            return False
        picked = list(dict.fromkeys(i for i in indices if type(i) is int and 0 <= i < GRID_TASKS))
        print(f"hCaptcha: {len(picked)} tile(s) selected")
        for idx in picked:
            await self._click(root.locator(TASK).nth(idx))
        return bool(picked)

    async def _wait_page_change(self, page, root, before, stale_error: bool = False) -> str:
        """After Next: "token", "retry" (error shown), "changed" or "timeout"."""
        deadline = time.monotonic() + OUTCOME_TIMEOUT
        unsupported_seen = False
        while True:
            self._token = await self._read_token(page, deadline)
            if self._token:
                return "token"
            error = await self._error_visible(root, deadline)
            if error and not stale_error:
                return "retry"
            if not error:
                stale_error = False
            try:
                now = await self._fingerprint(root, deadline)
            except Exception:
                now = None  # a read that did not answer is no news
            if now is not None and now != before:
                if now[0] != "unsupported" or before[0] == "unsupported":
                    return "changed"
                # the old task gone and nothing answerable yet may be the next
                # one still loading: wait for it, and take "unsupported" as
                # the new page only if that is still what shows at the deadline
                unsupported_seen = True
            elif now is not None:
                unsupported_seen = False
            if time.monotonic() >= deadline:
                return "changed" if unsupported_seen else "timeout"
            await asyncio.sleep(CHALLENGE_POLL_INTERVAL)

    async def _wait_outcome(self, page, root, timeout: float = OUTCOME_TIMEOUT,
                            stale_error: bool = False) -> str:
        """What Verify produced: "token", "retry" or "timeout".

        "retry": the error is shown (an error already shown when Verify was
        pressed counts once it has gone and come back), or the challenge is
        back on its first page.
        """
        deadline = time.monotonic() + timeout
        while True:
            self._token = await self._read_token(page, deadline)
            if self._token:
                return "token"
            error = await self._error_visible(root, deadline)
            if error and not stale_error:
                return "retry"
            if not error:
                stale_error = False
            try:
                submit = await self._attr(root, SUBMIT_BUTTON, "aria-label", deadline)
            except Exception:
                submit = ""
            if "page 1 of" in submit:
                return "retry"
            if time.monotonic() >= deadline:
                return "timeout"
            await asyncio.sleep(CHALLENGE_POLL_INTERVAL)
