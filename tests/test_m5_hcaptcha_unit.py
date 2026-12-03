"""M5 unit tests, no network: the hCaptcha challenge loop on a fake DOM.

In production the challenge lives in a cross-origin iframe, so every solver
helper works against a "root" that only needs `.locator()`. These tests hand it
the page itself carrying a fake challenge frame: `.prompt-text`, a `canvas` or
nine `.task` in a `.task-grid`, `.button-submit` with the Skip/Next/Verify
aria-labels hCaptcha uses, `.refresh.button`, `.display-error` that is always
in the DOM and toggles `aria-hidden`, and the `h-captcha-response` input the
token is read from. The page's JavaScript plays hCaptcha's part; the
classifier is a stub (the image has no model), the arrow picker is real.
"""
import asyncio
import base64
import io
import math

import pytest
from PIL import Image

from app.utils.browser import browser_manager
from workers.classifiers.vision_llm import VisionLLMClassifier
from workers.solvers import hcaptcha as hcaptcha_mod
from workers.solvers.hcaptcha import HcaptchaSolver

from test_m5_hcaptcha_arrows import SIZE, STAR, draw_scene, seven_arrows

TOKEN = "P1_M5-STUB-TOKEN-" + "x" * 60
CANVAS_W, CANVAS_H = SIZE

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>fake challenge frame</title>
<style>
body { margin: 0; }
.task-grid { display: grid; grid-template-columns: repeat(3, 120px); width: 360px; }
.task { width: 120px; height: 120px; }
.task-image { width: 120px; height: 120px; }
.button { display: inline-block; width: 90px; height: 30px; background: #888; }
.display-error { display: block; height: 20px; }
</style></head>
<body>
<div class="challenge-prompt"><span class="prompt-text">%PROMPT%</span></div>
<div id="field">%FIELD%</div>
<div class="display-error" aria-hidden="true" style="opacity: 0">Please try again.</div>
<div class="refresh button" role="button" aria-label="Refresh Challenge."></div>
<div class="button-submit button" role="button" aria-label="%SUBMIT%">Skip</div>
<input name="h-captcha-response" value="">
<script>
window.__clicks = [];
window.__tasks = [];
window.__submits = [];
window.__refreshes = 0;
window.__page = 1;
window.__pages = %PAGES%;
window.__ready = true;
function setSubmit(label) {
  document.querySelector('.button-submit').setAttribute('aria-label', label);
}
function setToken(value) {
  document.querySelector('input[name="h-captcha-response"]').value = value;
}
function showError() {
  const e = document.querySelector('.display-error');
  e.setAttribute('aria-hidden', 'false'); e.style.opacity = '1';
}
function hideError() {
  const e = document.querySelector('.display-error');
  e.setAttribute('aria-hidden', 'true'); e.style.opacity = '0';
}
function canvas() { return document.querySelector('canvas'); }
function paint(n) {
  const ctx = canvas().getContext('2d');
  ctx.fillStyle = 'hsl(' + (n * 47 % 360) + ', 60%, 40%)';
  ctx.fillRect(0, 0, canvas().width, canvas().height);
}
function drawImage(uri) {
  window.__ready = false;
  const img = new Image();
  img.onload = function () {
    canvas().getContext('2d').drawImage(img, 0, 0);
    window.__ready = true;
  };
  img.src = uri;
}
function answered() {
  setSubmit(window.__page < window.__pages
    ? 'Next Challenge, page ' + window.__page + ' of ' + window.__pages
    : 'Verify Answers');
}
function newChallenge(n) {
  window.__page = 1;
  if (canvas()) paint(n);
  setSubmit('Skip Challenge, page 1 of ' + window.__pages);
}
function onSubmit(n) {}
function onRefresh(n) {}
%SCRIPT%
document.addEventListener('click', function (event) {
  if (event.target.tagName === 'CANVAS') {
    window.__clicks.push([event.offsetX, event.offsetY]);
    answered();
    return;
  }
  const task = event.target.closest('.task');
  if (task) { window.__tasks.push(Number(task.dataset.idx)); answered(); return; }
  if (event.target.closest('.refresh')) { window.__refreshes += 1; onRefresh(window.__refreshes); return; }
  if (event.target.closest('.button-submit')) {
    window.__submits.push(document.querySelector('.button-submit').getAttribute('aria-label'));
    onSubmit(window.__submits.length);
  }
}, true);
%INIT%
</script>
</body></html>
"""

CANVAS = f'<canvas width="{CANVAS_W}" height="{CANVAS_H}" style="width:{CANVAS_W}px;height:{CANVAS_H}px"></canvas>'


def _dom(prompt, field=CANVAS, script="", init="paint(0);", pages=1):
    return (
        PAGE.replace("%PROMPT%", prompt)
        .replace("%FIELD%", field)
        .replace("%SUBMIT%", f"Skip Challenge, page 1 of {pages}")
        .replace("%PAGES%", str(pages))
        .replace("%SCRIPT%", script.replace("%TOKEN%", TOKEN))
        .replace("%INIT%", init)
    )


def _uri(png):
    return "data:image/png;base64," + base64.b64encode(png).decode()


def _grid():
    cells = []
    for idx in range(9):
        cells.append(
            f'<div class="task" data-idx="{idx}" aria-label="Challenge Image {idx + 1}">'
            f'<div class="task-image" style="background-image: linear-gradient(rgb({idx * 25}, 90, 140), '
            f'rgb(20, {idx * 25}, 60))"></div></div>'
        )
    return '<div class="task-grid">' + "".join(cells) + "</div>"


async def _run(html, body, scale=1):
    """Load the fake DOM, run `body(page)`, always release the browser.

    `browser_manager` is a module-level singleton: a transport left behind by
    a closed event loop makes the next test hang, so it is closed inside the
    loop that used it.
    """
    page = None
    try:
        browser = await browser_manager.get_browser()
        page = await browser.new_page(device_scale_factor=scale)
        await page.set_content(html)
        await page.wait_for_function("window.__ready === true")
        return await body(page)
    finally:
        if page is not None:
            await page.close()
        await browser_manager.close()


class StubVision(VisionLLMClassifier):
    """Stands in for VisionLLMClassifier; answers from written-down scripts."""

    def __init__(self, points=(), arrows=(), tiles=()):
        self.points = list(points)
        self.arrows = list(arrows)
        self.tiles = list(tiles)
        self.calls = []  # (method, args) of every call
        self.shots = []

    async def locate_points(self, image_bytes, instruction, max_points=1):
        self.calls.append(("locate_points", instruction, max_points))
        self.shots.append(image_bytes)
        return self.points.pop(0) if len(self.points) > 1 else self.points[0]

    async def locate_shape_and_arrows(self, image_bytes):
        self.calls.append(("locate_shape_and_arrows",))
        self.shots.append(image_bytes)
        return self.arrows.pop(0)

    async def classify_tiles(self, image_bytes, instruction, grid_size="3x3"):
        self.calls.append(("classify_tiles", instruction, grid_size))
        self.shots.append(image_bytes)
        return self.tiles.pop(0)


def _solver(stub):
    solver = HcaptchaSolver()
    solver.vision_classifier = stub
    return solver


def _scaled(point):
    """A canvas pixel as the model reports it: 0..1000 of the screenshot."""
    return (round(point[0] * 1000 / CANVAS_W), round(point[1] * 1000 / CANVAS_H))


def _near(point, target, tolerance):
    return math.hypot(point[0] - target[0], point[1] - target[1]) <= tolerance


# Page 2 of the arrows challenge: another layout, other arrows point at the star.
SPOTS_B = [(90, 180), (410, 190), (130, 410), (370, 400), (250, 160), (70, 330)]
OFFSETS_B = [135, 0, 90, 180, -90, 0]


def test_H09_canvas_two_pages_then_token():
    scene_a = seven_arrows()
    scene_b = seven_arrows(SPOTS_B, OFFSETS_B)
    spots_a = [(x, y) for x, y, _ in scene_a]
    uri_b = _uri(draw_scene(scene_b))
    script = """
function onSubmit(n) {
  if (window.__page === 1) {
    window.__page = 2;
    window.__pageTwoAt = window.__clicks.length;
    window.__ready = false;
    // page 2 loads with a gap: no canvas for a while, which is not a new page
    const field = document.getElementById('field');
    const html = field.innerHTML;
    field.innerHTML = '';
    setTimeout(function () {
      field.innerHTML = html;
      drawImage('%B%');
      setSubmit('Skip Challenge, page 2 of 2');
    }, 600);
  } else {
    setTimeout(function () { setToken('%TOKEN%'); }, 200);
  }
}
""".replace("%B%", uri_b)
    html = _dom("Click the 2 ARROWS pointing towards the shape", script=script,
                init=f"drawImage('{_uri(draw_scene(scene_a))}');", pages=2)
    stub = StubVision(arrows=[
        (_scaled(STAR), [_scaled(p) for p in spots_a]),
        (_scaled(STAR), [_scaled(p) for p in SPOTS_B]),
    ])

    async def body(page):
        token = await _solver(stub)._solve_challenge(page, page)
        return token, await page.evaluate(
            "[window.__clicks, window.__pageTwoAt, window.__submits, window.__refreshes]"
        )

    token, (clicks, page_two_at, submits, refreshes) = asyncio.run(_run(html, body))
    assert token == TOKEN
    assert refreshes == 0  # the loading gap was waited out, not refreshed away
    assert submits == ["Next Challenge, page 1 of 2", "Verify Answers"]
    assert [c[0] for c in stub.calls] == ["locate_shape_and_arrows"] * 2
    first, second = clicks[:page_two_at], clicks[page_two_at:]
    assert len(first) == 2 and len(second) == 2, clicks
    for want in (spots_a[0], spots_a[3]):  # the two that point at the star
        assert sum(_near(c, want, 10) for c in first) == 1, (want, first)
    for want in (SPOTS_B[1], SPOTS_B[5]):
        assert sum(_near(c, want, 10) for c in second) == 1, (want, second)


FEATHERS = "Click the animal with feathers"


def test_H10_wrong_answer_new_round():
    script = """
function onSubmit(n) {
  if (n === 1) {
    setTimeout(showError, 100);
    setTimeout(function () { newChallenge(7); hideError(); }, 500);
  } else {
    setToken('%TOKEN%');
  }
}
"""
    stub = StubVision(points=[[(500, 500)]])

    async def body(page):
        token = await _solver(stub)._solve_challenge(page, page)
        return token, await page.evaluate("[window.__clicks, window.__submits]")

    token, (clicks, submits) = asyncio.run(_run(_dom(FEATHERS, script=script), body))
    assert token == TOKEN
    assert submits == ["Verify Answers", "Verify Answers"]
    assert len(stub.calls) == 2
    # round 2 answered the new picture, not the old one
    assert stub.shots[0] != stub.shots[1]
    assert len(clicks) == 2


def test_H11_rounds_exhausted():
    script = """
function onSubmit(n) {
  setTimeout(showError, 50);
  setTimeout(function () { newChallenge(n); hideError(); }, 250);
}
"""
    stub = StubVision(points=[[(500, 500)]])

    async def body(page):
        with pytest.raises(RuntimeError, match="3 rounds") as caught:
            await _solver(stub)._solve_challenge(page, page)
        return caught, await page.evaluate("window.__submits")

    caught, submits = asyncio.run(_run(_dom(FEATHERS, script=script), body))
    assert "challenge not solved in 3 rounds" in str(caught.value)
    assert submits == ["Verify Answers"] * 3
    assert len(stub.calls) == 3


def test_H12_grid_clicks_indices():
    script = "function onSubmit(n) { setToken('%TOKEN%'); }"
    prompt = "Click on vehicles that travel where the example goes"
    stub = StubVision(tiles=[[0, 4, 4, 9]])

    async def body(page):
        token = await _solver(stub)._solve_challenge(page, page)
        return token, await page.evaluate("[window.__tasks, window.__clicks, window.__submits]")

    token, (tasks, clicks, submits) = asyncio.run(
        _run(_dom(prompt, field=_grid(), script=script, init=""), body)
    )
    assert token == TOKEN
    assert tasks == [0, 4]
    assert clicks == []
    assert submits == ["Verify Answers"]
    assert stub.calls == [("classify_tiles", prompt, "3x3")]
    shot = Image.open(io.BytesIO(stub.shots[0]))
    assert abs(shot.width - 360) <= 4 and abs(shot.height - 360) <= 4, shot.size


def _four_tasks():
    return "".join(
        f'<div class="task" data-idx="{i}"><div class="task-image"></div></div>' for i in range(4)
    )


REFRESH_SCRIPT = """
function onRefresh(n) {
  document.querySelector('.prompt-text').textContent = 'Drag the piece ' + n;
}
"""


def test_H13_unsupported_refresh_then_error():
    stub = StubVision()

    async def body(page):
        solver = _solver(stub)
        ch = await solver._read_challenge(page)
        assert ch["kind"] == "unsupported", ch
        with pytest.raises(RuntimeError, match="unsupported challenge type"):
            await solver._solve_challenge(page, page)
        return await page.evaluate("[window.__refreshes, window.__submits]")

    refreshes, submits = asyncio.run(
        _run(_dom("Drag the piece", field=_four_tasks(), script=REFRESH_SCRIPT, init=""), body)
    )
    assert refreshes == hcaptcha_mod.MAX_REFRESHES == 3
    assert submits == []
    assert stub.calls == []


def test_H14_hidden_display_error_is_not_retry():
    html = _dom(FEATHERS, init="setSubmit('Verify Answers');")

    async def body(page):
        solver = _solver(StubVision())
        # the trap: hidden, yet Playwright calls it visible
        assert await page.locator(".display-error").is_visible()
        hidden = (await solver._error_visible(page), await solver._wait_outcome(page, page, 1))
        await page.evaluate("showError()")
        shown = (await solver._error_visible(page), await solver._wait_outcome(page, page, 1))
        return hidden, shown

    hidden, shown = asyncio.run(_run(html, body))
    assert hidden == (False, "timeout")
    assert shown == (True, "retry")


class _Hybrid:
    """What unified.py assigns: a classifier without locate_*."""


def test_H15_setup_creates_classifier(monkeypatch):
    monkeypatch.delenv("BAILIAN_TOKEN_PLAN_API_KEY", raising=False)
    solver = HcaptchaSolver()
    assert solver.vision_classifier is None
    asyncio.run(solver.setup())
    classifier = solver.vision_classifier
    assert isinstance(classifier, VisionLLMClassifier)
    assert classifier.vision_model == "qwen4-max"
    assert classifier.max_tool_calls == 10
    # the shared vision model stays what reCAPTCHA uses
    assert hcaptcha_mod.settings.vision_model != "qwen4-max"

    preset = StubVision()
    solver = _solver(preset)
    asyncio.run(solver.setup())
    assert solver.vision_classifier is preset

    solver = _solver(_Hybrid())
    asyncio.run(solver.setup())
    assert isinstance(solver.vision_classifier, VisionLLMClassifier)
    assert solver.vision_classifier.vision_model == "qwen4-max"

    # setup() never called (the library path): created on first need
    solver = _solver(_Hybrid())
    lazy = solver._classifier()
    assert isinstance(lazy, VisionLLMClassifier) and solver._classifier() is lazy
    assert lazy.vision_model == "qwen4-max" and lazy.max_tool_calls == 10

    # cleanup removes the temp dir of a classifier the solver made, and only that
    temp_dir = lazy.temp_dir
    assert temp_dir.exists()
    asyncio.run(solver.cleanup())
    assert not temp_dir.exists() and solver.vision_classifier is None
    preset = StubVision()
    solver = _solver(preset)
    asyncio.run(solver.cleanup())
    assert solver.vision_classifier is preset


def test_H16_feathers_uses_locate_points():
    script = "function onSubmit(n) { setToken('%TOKEN%'); }"
    stub = StubVision(points=[[(300, 600)]])

    async def body(page):
        token = await _solver(stub)._solve_challenge(page, page)
        return token, await page.evaluate("[window.__clicks, window.__submits]")

    # device scale 2: the screenshot is twice the CSS size of the canvas
    token, (clicks, submits) = asyncio.run(_run(_dom(FEATHERS, script=script), body, scale=2))
    assert token == TOKEN
    assert stub.calls == [("locate_points", FEATHERS, 1)]
    assert Image.open(io.BytesIO(stub.shots[0])).size == (2 * CANVAS_W, 2 * CANVAS_H)
    assert submits == ["Verify Answers"]
    assert len(clicks) == 1
    # 0..1000 of the screenshot -> CSS px of the canvas
    assert _near(clicks[0], (0.3 * CANVAS_W, 0.6 * CANVAS_H), 2), clicks


def test_H17_late_token_while_waiting_for_challenge(monkeypatch):
    blank = PAGE.replace('<div class="challenge-prompt"><span class="prompt-text">%PROMPT%</span></div>', "")
    late = (
        blank.replace("%FIELD%", "").replace("%SUBMIT%", "").replace("%PAGES%", "1")
        .replace("%SCRIPT%", "").replace("%INIT%", f"setTimeout(function () {{ setToken('{TOKEN}'); }}, 800);")
    )

    async def wait(page):
        return await HcaptchaSolver()._wait_challenge(page, page)

    assert asyncio.run(_run(late, wait)) == TOKEN

    silent = late.replace(f"setToken('{TOKEN}')", "void 0")
    monkeypatch.setattr(hcaptcha_mod, "FRAME_TIMEOUT_MS", 1000)

    async def nothing(page):
        with pytest.raises(RuntimeError, match="neither token nor challenge"):
            await HcaptchaSolver()._wait_challenge(page, page)

    asyncio.run(_run(silent, nothing))

    # a canvas the page made 2000x2000 CSS px is never screenshotted
    huge = '<canvas width="2000" height="2000" style="width:2000px;height:2000px"></canvas>'
    stub = StubVision(points=[[(500, 500)]])
    shots = []

    async def body(page):
        solver = _solver(stub)
        real = solver._screenshot

        async def spy(locator):
            shots.append(locator)
            return await real(locator)

        solver._screenshot = spy
        ch = await solver._read_challenge(page)
        with pytest.raises(RuntimeError, match="unsupported challenge type"):
            await solver._solve_challenge(page, page)
        return ch, await page.evaluate("window.__refreshes")

    ch, refreshes = asyncio.run(_run(_dom(FEATHERS, field=huge, script=REFRESH_SCRIPT), body))
    assert ch["kind"] == "unsupported" and ch["box"] is None, ch
    assert shots == []
    assert stub.calls == []
    assert refreshes == 3
