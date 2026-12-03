"""hCaptcha solver"""
import asyncio
import hashlib
import io
import random
import re
import time
from typing import Any, Dict, Optional

import numpy as np
from PIL import Image

from workers.classifiers.vision_llm import VisionLLMClassifier, VisionLLMDisabledError
from workers.solvers.hcaptcha_arrows import pick_arrows
from workers.solvers import hcaptcha_drag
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
# "... as the example": the example picture sits in the header, outside the
# grid (live DOM), so the model is shown both
EXAMPLE = ".challenge-example"
EXAMPLE_SEPARATOR = 6   # px of the red line between the example and the grid
# the header keeps an example box on tasks that have none: only a task that
# speaks of an example gets one
EXAMPLE_WORD = re.compile(r"\bexamples?\b", re.IGNORECASE)
GRID_TASKS = 9

# The picture of a grid tile is the background of `.task-image .image`; the
# `.task-image` itself has none (live DOM 2026-12-03), so reading it alone gave
# nine "none" on every page and Next looked like it changed nothing.
TASK_IMAGES_JS = """els => els.map(e => {
    const image = e.querySelector('.image') || e;
    return getComputedStyle(image).backgroundImage;
})"""

CHECKBOX_ELEMENT = "#checkbox"
CHECKBOX_STATUS = "#status"
# The challenge iframe or one of its ancestors is hidden: the window is closed
CHALLENGE_HIDDEN_JS = """() => {
    let e = document.querySelector('iframe[src*="frame=challenge"]');
    for (; e; e = e.parentElement) {
        if (getComputedStyle(e).visibility === 'hidden') return true;
    }
    return false;
}"""
# reopens of a closed window per solve; each gives a new ~2 minute window
MAX_REOPENS = 2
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
# Pages the solver gives up on (an outline picture it cannot read with
# confidence, an unparsed answer) are refreshed away within this budget.
MAX_REFRESHES = 8
OUTCOME_TIMEOUT = 10
# A new page first draws a loading spinner on the canvas (seen live): a page is
# answered only once two screenshots SETTLE_INTERVAL apart are equal and the
# field is not the plain grey loading screen.
SETTLE_INTERVAL = 0.4
SETTLE_TIMEOUT = 8
LOADING_GREY_SHARE = 0.8    # share of light neutral-grey pixels below the header
HEADER_SHARE = 0.25         # top of the canvas that holds the task text
# The model may think for over a minute; hCaptcha may replace the page meanwhile
MAX_STALE = 2
# A backend call that times out or answers nothing (live: qwen past 90 s on a
# hard grid) refreshes the task this many times per solve before it ends it.
MAX_VISION_FAILURES = 2
# The page sets the size of the canvas / grid: a bigger one is not screenshotted
MAX_SHOT_SIDE = 1000

ARROW_WORD = re.compile(r"\barrows?\b", re.IGNORECASE)
# hCaptcha writes the count as a digit or a word ("Click the TWO points ...")
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
                "seven": 7, "eight": 8, "nine": 9, "ten": 10}
NUMBER = re.compile(r"\b(\d+|" + "|".join(NUMBER_WORDS) + r")\b", re.IGNORECASE)
POINTS_LIMIT = 6    # vision_backends.POINTS_MAX
ARROWS_LIMIT = 16   # vision_backends.ARROWS_MAX
# Drag puzzles ("Drag the TWO shapes to their matching outlines", "Put the
# correct piece in the missing spot", "Place the correct animal icon ..."):
# the canvas takes a mouse drag. Outlines are matched by hcaptcha_drag without
# the model; the other kinds ask the model where from and where to.
DRAG_PROMPT = re.compile(r"^\W*(drag|place|put|move|slide)\b", re.IGNORECASE)
DRAGS_LIMIT = 4     # vision_backends.DRAGS_MAX
DRAG_PAUSE = (0.3, 0.7)     # s between two drags
DRAG_TIMEOUT = 15           # bound on one drag (a few dozen mouse moves)
PROMPT_LOG_CHARS = 120

STALE = "stale"     # _answer: the page changed under the answer, read it again


def _log_prompt(prompt: str) -> str:
    """The task text for the log: printable characters only, bounded."""
    text = "".join(c if c.isprintable() else " " for c in prompt or "")
    return text[:PROMPT_LOG_CHARS]


def looks_loading(image_png: bytes) -> bool:
    """The canvas shows hCaptcha's loading screen: below the task header the
    field is almost all light neutral grey (a spinner on #ebebeb)."""
    try:
        pixels = np.asarray(Image.open(io.BytesIO(image_png)).convert("RGB")).astype(int)
    except Exception:
        return True
    field = pixels[int(pixels.shape[0] * HEADER_SHARE):]
    if not field.size:
        return True
    spread = field.max(axis=2) - field.min(axis=2)
    grey = (spread < 12) & (field.mean(axis=2) > 200)
    return float(grey.mean()) >= LOADING_GREY_SHARE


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
        self._page = None   # the page of the challenge being solved (mouse clicks)
        self._vision_failures = 0
        self._reopens = 0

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
            kind = "drag" if DRAG_PROMPT.search(prompt) else "canvas"
            target = CANVAS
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
        if ch["kind"] in ("canvas", "drag"):
            shot = await self._screenshot(root.locator(CANVAS).first, deadline)
            if shot is not None:
                return (ch["kind"], hashlib.sha256(shot).hexdigest())
        if ch["kind"] == "grid":
            images = await self._bounded(root.locator(TASK_IMAGE).evaluate_all(TASK_IMAGES_JS), deadline)
            return ("grid", tuple(images))
        return ("unsupported", ch["prompt"], ch["submit"], ch["kind"])

    async def _solve_challenge(self, page, root) -> str:
        """Answer the challenge round after round until hCaptcha issues a token."""
        self._refreshes = 0
        self._page = page  # canvas clicks go through page.mouse
        self._vision_failures = 0
        self._reopens = 0
        round_no = 0
        while round_no < MAX_ROUNDS:
            try:
                token = await self._play_round(page, root, round_no)
            except asyncio.CancelledError:
                raise
            except Exception:
                # the window closed under the round (any call into it fails
                # then, typically the refresh click on the hidden frame)
                if not await self._window_closed(page):
                    raise
                token = await self._reopen(page, root)
                if token:
                    return token
                continue  # the round lost with the window does not count
            if token:
                return token
            print(f"🔁 hCaptcha: round {round_no + 1} not accepted, trying again")
            round_no += 1
        raise RuntimeError("hCaptcha: challenge not solved in 3 rounds")

    async def _window_closed(self, page) -> bool:
        """hCaptcha closed the challenge window. It does so about two minutes
        after the checkbox click whatever the state of the task (live: the
        challenge frame hidden, the checkbox frame's status "hCaptcha window
        closed due to timeout.")."""
        try:
            if await self._bounded(page.evaluate(CHALLENGE_HIDDEN_JS)):
                return True
            status = page.frame_locator(CHECKBOX_FRAME).locator(CHECKBOX_STATUS).first
            if not await self._bounded(status.count()):
                return False
            return "closed" in (await self._bounded(status.text_content()) or "").lower()
        except Exception:
            return False

    async def _reopen(self, page, root) -> Optional[str]:
        """Click the checkbox again: a new challenge window (live: it opens
        with a new task). The token if one comes instead, else None with the
        challenge on screen; RuntimeError after MAX_REOPENS."""
        if self._reopens >= MAX_REOPENS:
            raise RuntimeError("hCaptcha: challenge window closed")
        self._reopens += 1
        print(f"hCaptcha: the challenge window closed, clicking the checkbox again "
              f"({self._reopens}/{MAX_REOPENS})")
        await self._click(page.frame_locator(CHECKBOX_FRAME).locator(CHECKBOX_ELEMENT).first)
        token = await self._poll_token(page, CHECKBOX_TOKEN_TIMEOUT)
        if token:
            return token
        return await self._wait_challenge(page, root)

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
                # neither token nor error: the round is lost, a new task set
                # is fetched instead of failing the whole task
                print("hCaptcha: no outcome after verify, refreshing")
                return await self._refresh(page, root, "no outcome after verify")
            change = await self._wait_page_change(page, root, before, stale_error)
            if change == "token":
                return self._token
            if change == "retry":
                return await self._settle_retry(page, root, before)
            if change != "changed":
                print("hCaptcha: page did not change after next, refreshing")
                return await self._refresh(page, root, "page did not change after next")
        return None

    async def _refresh(self, page, root, reason: str = "unsupported challenge type") -> Optional[str]:
        """Press refresh (a new task set) and wait for it. The token if one
        arrives meanwhile, else None; RuntimeError once MAX_REFRESHES is spent."""
        if self._refreshes >= MAX_REFRESHES:
            raise RuntimeError(f"hCaptcha: {reason}")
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
        stale = 0
        while True:
            ch = await self._read_challenge(root)
            print(
                f"🎯 hCaptcha round {round_no + 1}/{MAX_ROUNDS} page {page_no + 1}: "
                f"kind={ch['kind']} prompt={_log_prompt(ch['prompt'])!r}"
            )
            answered = False
            if ch["kind"] != "unsupported":
                answered = await self._answer(root, ch)
            if answered is STALE and stale < MAX_STALE:
                stale += 1
                print("hCaptcha: the page changed under the answer, reading it again")
                continue
            if answered is True:
                return None
            stale = 0
            if await self._refresh(page, root) is not None:
                return self._token

    async def _answer(self, root, ch):
        """Click the answer: True once clicked, False when there is nothing to
        click (refresh), STALE when the page changed under it (read again).

        A click that fails is never the end of the task: the page went away
        while the model was thinking (seen live: a 75 s answer, the canvas
        replaced by a grid, and `Locator.click` timing out on the gone canvas).
        """
        try:
            if ch["kind"] == "grid":
                return await self._answer_grid(root, ch)
            if ch["kind"] == "drag":
                return await self._answer_drag(root, ch)
            return await self._answer_canvas(root, ch)
        except RuntimeError:
            raise  # the classifier is unavailable: that ends the solve
        except Exception as exc:
            print(f"hCaptcha: answer click failed ({type(exc).__name__}), reading the page again")
            return STALE

    async def _settled_shot(self, locator, check_loading: bool) -> Optional[bytes]:
        """Screenshot of `locator` once the page has finished drawing: two
        shots SETTLE_INTERVAL apart are equal and (canvas) not the loading
        screen. None when it does not settle in SETTLE_TIMEOUT, or is still
        loading then."""
        deadline = time.monotonic() + SETTLE_TIMEOUT
        last = await self._screenshot(locator)
        while True:
            await asyncio.sleep(SETTLE_INTERVAL)
            shot = await self._screenshot(locator)
            if shot is None:
                return None
            loading = check_loading and looks_loading(shot)
            if shot == last and not loading:
                return shot
            if time.monotonic() >= deadline:
                # a picture that never stops moving is still a picture
                return None if loading else shot
            last = shot

    async def _still_shows(self, locator, shot: bytes) -> bool:
        """The page still shows what was screenshotted for the model."""
        try:
            return await self._screenshot(locator) == shot
        except Exception:
            return False

    async def _click_at(self, locator, x: float, y: float) -> None:
        """A real mouse click at (x, y) CSS px inside `locator`, positioned from
        a fresh bounding box: no actionability wait that can hang on a canvas
        hCaptcha has just replaced."""
        box = await self._bounded(locator.bounding_box())
        if not box:
            raise LookupError("hCaptcha: the canvas is gone")
        x = min(max(x, 0), box["width"] - 1)
        y = min(max(y, 0), box["height"] - 1)
        await self._bounded(self._page.mouse.click(box["x"] + x, box["y"] + y))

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
        """The classifier's answer; None when the caller should refresh the
        task instead of failing it: the answer did not parse (a ValueError:
        wrong shape or count), or the backend failed (timeout, no answer) and
        fewer than MAX_VISION_FAILURES such failures were seen in this solve.
        A disabled classifier (no key) and any failure past that end the solve."""
        try:
            return await call
        except asyncio.CancelledError:
            raise
        except ValueError:
            print("hCaptcha: vision answer unusable, refreshing")
            return None
        except Exception as exc:
            if not isinstance(exc, VisionLLMDisabledError) and self._vision_failures < MAX_VISION_FAILURES:
                self._vision_failures += 1
                print(f"hCaptcha: vision backend failed ({type(exc).__name__}), "
                      f"refreshing ({self._vision_failures}/{MAX_VISION_FAILURES})")
                return None
            # type only: the message may quote the attacker-shaped answer
            raise RuntimeError(
                f"hCaptcha: vision classifier unavailable ({type(exc).__name__})"
            ) from None

    async def _answer_canvas(self, root, ch):
        canvas = root.locator(CANVAS).first
        shot = await self._settled_shot(canvas, check_loading=True)
        if shot is None:
            print("hCaptcha: the canvas did not finish loading")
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
        if not await self._still_shows(canvas, shot):
            return STALE
        box = ch["box"]
        clicks = [(x * box["width"] / shot_w, y * box["height"] / shot_h) for x, y in picked]
        # coordinates only (CSS px of the canvas), never the model's text
        print("hCaptcha: clicking " + ", ".join(f"({x:.0f},{y:.0f})" for x, y in clicks)
              + f" on a {box['width']:.0f}x{box['height']:.0f} canvas")
        for x, y in clicks:
            await self._click_at(canvas, x, y)
        return True

    async def _answer_drag(self, root, ch):
        """Drag each piece to its place: True once dragged, False when the
        picture gives no confident answer (refresh), STALE when the page
        changed while it was being read."""
        canvas = root.locator(CANVAS).first
        shot = await self._settled_shot(canvas, check_loading=True)
        if shot is None:
            print("hCaptcha: the canvas did not finish loading")
            return False
        size = Image.open(io.BytesIO(shot)).size
        prompt = ch["prompt"]
        k = self._count(prompt, DRAGS_LIMIT)
        if hcaptcha_drag.outlines_task(prompt):
            pairs = await asyncio.to_thread(hcaptcha_drag.match_shapes, shot, k)
            print(f"hCaptcha: {len(pairs)} of {k} piece(s) matched to outlines")
        else:
            found = await self._vision(self._classifier().locate_drags(shot, prompt, max_drags=k))
            if found is None:
                return False
            scale = (size[0] / 1000, size[1] / 1000)
            pairs = [((a[0] * scale[0], a[1] * scale[1]), (b[0] * scale[0], b[1] * scale[1]))
                     for a, b in found]
            print(f"hCaptcha: {len(pairs)} drag(s) located")
        if len(pairs) != k:
            return False
        if not await self._still_shows(canvas, shot):
            return STALE
        rng = random.Random()
        for n, (start, end) in enumerate(pairs):
            if n:
                await asyncio.sleep(rng.uniform(*DRAG_PAUSE))
            await self._drag_on(canvas, start, end, size, rng)
        return True

    async def _drag_on(self, canvas, start, end, shot_size, rng) -> None:
        """A human-like mouse drag between two screenshot pixels of the canvas,
        placed from a fresh bounding box."""
        box = await self._bounded(canvas.bounding_box())
        if not box:
            raise LookupError("hCaptcha: the canvas is gone")
        a = hcaptcha_drag.to_page(start, box, shot_size)
        b = hcaptcha_drag.to_page(end, box, shot_size)
        # coordinates only (CSS px of the canvas), never the model's text
        print(f"hCaptcha: dragging ({a[0] - box['x']:.0f},{a[1] - box['y']:.0f}) -> "
              f"({b[0] - box['x']:.0f},{b[1] - box['y']:.0f}) on a "
              f"{box['width']:.0f}x{box['height']:.0f} canvas")
        path = hcaptcha_drag.drag_path(a, b, rng)
        await asyncio.wait_for(hcaptcha_drag.drag(self._page.mouse, path, rng), DRAG_TIMEOUT)

    async def _example_shot(self, root) -> Optional[bytes]:
        """Screenshot of the task's example picture; None when there is none
        (or it is hidden, empty or oversized)."""
        locator = root.locator(EXAMPLE).first
        try:
            if not await self._bounded(locator.count()):
                return None
            return await self._screenshot(locator)
        except Exception:
            return None

    @staticmethod
    def _with_example(grid_png: bytes, example_png: bytes) -> bytes:
        """One image for the model: the example (scaled to a tile's height),
        a red line, the grid below."""
        grid = Image.open(io.BytesIO(grid_png)).convert("RGB")
        example = Image.open(io.BytesIO(example_png)).convert("RGB")
        side = max(1, grid.height // 3)
        width = max(1, round(example.width * side / max(1, example.height)))
        example = example.resize((min(width, grid.width), side))
        out = Image.new("RGB", (grid.width, side + EXAMPLE_SEPARATOR + grid.height), "white")
        out.paste(example, ((grid.width - example.width) // 2, 0))
        out.paste((220, 0, 0), (0, side, grid.width, side + EXAMPLE_SEPARATOR))
        out.paste(grid, (0, side + EXAMPLE_SEPARATOR))
        buffer = io.BytesIO()
        out.save(buffer, format="PNG")
        return buffer.getvalue()

    async def _answer_grid(self, root, ch):
        grid = root.locator(TASK_GRID).first
        shot = await self._settled_shot(grid, check_loading=False)
        if shot is None:
            print("hCaptcha: the grid did not finish loading")
            return False
        example = await self._example_shot(root) if EXAMPLE_WORD.search(ch["prompt"]) else None
        image = self._with_example(shot, example) if example else shot
        if example:
            print("hCaptcha: the task has an example picture, shown with the grid")
        indices = await self._vision(
            self._classifier().classify_tiles(image, ch["prompt"], "3x3", example=bool(example))
        )
        if indices is None:
            return False
        picked = list(dict.fromkeys(i for i in indices if type(i) is int and 0 <= i < GRID_TASKS))
        print(f"hCaptcha: {len(picked)} tile(s) selected: {picked}")
        if picked and not await self._still_shows(grid, shot):
            return STALE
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
