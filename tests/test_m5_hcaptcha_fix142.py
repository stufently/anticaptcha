"""1.4.2: the hCaptcha failures seen live on 2026-12-03, on the fake DOM.

- the canvas answered while hCaptcha still drew its loading spinner;
- a click waiting forever on a canvas hCaptcha had replaced meanwhile
  (`Locator.click: Timeout 10000ms exceeded`);
- grid pages that all looked alike, so Next "did not change" the page
  (the tile picture is the background of `.task-image .image`);
- "page did not change" / "no outcome" failing the task instead of refreshing;
- drag puzzles sent to the point-locating model.
"""
import asyncio
import io

import numpy as np
from PIL import Image

from workers.solvers import hcaptcha as hcaptcha_mod
from workers.solvers.hcaptcha import HcaptchaSolver, looks_loading, _log_prompt

from test_m5_hcaptcha_unit import (
    CANVAS, CANVAS_H, CANVAS_W, FEATHERS, TOKEN, StubVision, _dom, _near, _run,
    _solve_counting, _solver,
)


def _png(array):
    out = io.BytesIO()
    Image.fromarray(np.asarray(array, dtype=np.uint8)).save(out, format="PNG")
    return out.getvalue()


def _loading_png(w=500, h=470):
    """hCaptcha's loading screen: teal header, #ebebeb field, a dark spinner."""
    img = np.full((h, w, 3), 235, dtype=np.uint8)
    img[: int(h * 0.23)] = (0, 130, 140)
    img[h // 2 - 15: h // 2 + 15, w // 2 - 15: w // 2 + 15] = (40, 40, 50)
    return _png(img)


# The page's loading screen: grey field with a spinner that turns every 100 ms,
# then (after LOAD_MS) the picture the task is about.
LOADING_SCRIPT = """
function spinner(step) {
  const ctx = canvas().getContext('2d');
  ctx.fillStyle = '#ebebeb';
  ctx.fillRect(0, 0, canvas().width, canvas().height);
  ctx.fillStyle = '#28283a';
  const a = step * 0.6;
  ctx.fillRect(canvas().width / 2 + 30 * Math.cos(a) - 6, canvas().height / 2 + 30 * Math.sin(a) - 6, 12, 12);
}
function load(n, ms) {
  let step = 0;
  spinner(0);
  window.__spin = setInterval(function () { spinner(++step); }, 100);
  setTimeout(function () { clearInterval(window.__spin); paint(n); window.__loadedAt = Date.now(); }, ms);
}
"""


def test_H40_looks_loading():
    assert looks_loading(_loading_png())
    # a real page: pastel but coloured background with objects
    rng = np.random.default_rng(1)
    picture = rng.integers(60, 230, size=(470, 500, 3))
    assert not looks_loading(_png(picture))
    # a flat but saturated colour is a picture, not the grey loading field
    assert not looks_loading(_png(np.full((470, 500, 3), (200, 180, 90))))
    # a dark flat field is not the loading screen either
    assert not looks_loading(_png(np.full((470, 500, 3), 120)))
    # the header alone does not decide: grey only above HEADER_SHARE is a picture
    top_grey = rng.integers(60, 230, size=(470, 500, 3))
    top_grey[: int(470 * hcaptcha_mod.HEADER_SHARE) - 2] = 235
    assert not looks_loading(_png(top_grey))
    assert looks_loading(b"not a png")


def test_H41_spinner_is_waited_out_before_the_model_sees_it():
    script = LOADING_SCRIPT + "function onSubmit(n) { setToken('%TOKEN%'); }"
    stub = StubVision(points=[[(500, 500)]])
    calls_at = []

    class Timed(StubVision):
        async def locate_points(self, image_bytes, instruction, max_points=1):
            calls_at.append(image_bytes)
            return await stub.locate_points(image_bytes, instruction, max_points)

    async def body(page):
        token = await _solver(Timed())._solve_challenge(page, page)
        return token, await page.evaluate("[window.__clicks, window.__loadedAt]")

    token, (clicks, loaded_at) = asyncio.run(
        _run(_dom(FEATHERS, script=script, init="load(3, 1500);"), body)
    )
    assert token == TOKEN
    assert loaded_at, "the picture never loaded"
    assert len(calls_at) == 1
    shot = calls_at[0]
    assert not looks_loading(shot)
    # the model saw the painted picture: hsl(141, 60%, 40%) everywhere
    r, g, b = Image.open(io.BytesIO(shot)).convert("RGB").getpixel((CANVAS_W // 2, CANVAS_H // 2))
    assert g > r + 40 and g > b, (r, g, b)
    assert len(clicks) == 1


def test_H53_moving_picture_is_waited_out():
    """Not grey, but still being drawn (a fade-in): the model gets the
    picture only once two shots in a row are the same."""
    script = """
function onSubmit(n) { setToken('%TOKEN%'); }
function fade(ms) {
  let step = 0;
  window.__fade = setInterval(function () {
    step += 1;
    const ctx = canvas().getContext('2d');
    ctx.fillStyle = 'rgb(' + (step * 9 % 200) + ', 40, 160)';
    ctx.fillRect(0, 0, canvas().width, canvas().height);
  }, 80);
  setTimeout(function () { clearInterval(window.__fade); paint(3); }, ms);
}
""".replace("%TOKEN%", TOKEN)
    stub = StubVision(points=[[(500, 500)]])

    async def body(page):
        return await _solver(stub)._solve_challenge(page, page)

    assert asyncio.run(_run(_dom(FEATHERS, script=script, init="fade(1200);"), body)) == TOKEN
    assert len(stub.shots) == 1
    r, g, b = Image.open(io.BytesIO(stub.shots[0])).convert("RGB").getpixel((CANVAS_W // 2, CANVAS_H // 2))
    assert g > r + 40 and g > b, (r, g, b)  # paint(3): green, not the purple fade


def test_H42_never_loading_canvas_is_refreshed(monkeypatch):
    monkeypatch.setattr(hcaptcha_mod, "SETTLE_TIMEOUT", 1.0)
    script = LOADING_SCRIPT + """
function onRefresh(n) { clearInterval(window.__spin); paint(n); }
function onSubmit(n) { setToken('%TOKEN%'); }
"""
    stub = StubVision(points=[[(500, 500)]])
    token, rounds, (clicks, submits, refreshes) = asyncio.run(
        _run(_dom(FEATHERS, script=script, init="load(3, 600000);"),
             lambda page: _solve_counting(page, stub))
    )
    assert token == TOKEN
    assert refreshes == 1
    assert len(stub.calls) == 1  # the spinner never went to the model
    assert not looks_loading(stub.shots[0])


def test_H43_canvas_replaced_while_the_model_thinks():
    """Live: the model took 75 s, hCaptcha swapped the canvas for a new one,
    and `Locator.click` timed out on the gone canvas. Now the answer to the
    old picture is dropped and the new page is answered."""
    script = "function onSubmit(n) { setToken('%TOKEN%'); }"

    class Slow(StubVision):
        page = None

        async def locate_points(self, image_bytes, instruction, max_points=1):
            first = not self.calls
            result = await super().locate_points(image_bytes, instruction, max_points)
            if first:
                # the canvas goes away and a new one, elsewhere, takes its place
                await self.page.evaluate("""() => {
                    const field = document.getElementById('field');
                    field.innerHTML = '';
                    setTimeout(function () {
                      field.style.paddingLeft = '40px';
                      field.innerHTML = '%CANVAS%';
                      paint(8);
                    }, 300);
                }""".replace("%CANVAS%", CANVAS))
            return result

    stub = Slow(points=[[(100, 100)], [(500, 500)]])

    async def body(page):
        stub.page = page
        token = await _solver(stub)._solve_challenge(page, page)
        return token, await page.evaluate("[window.__clicks, window.__submits, window.__refreshes]")

    token, (clicks, submits, refreshes) = asyncio.run(_run(_dom(FEATHERS, script=script), body))
    assert token == TOKEN
    assert refreshes == 0  # the new page was read again, not refreshed away
    assert len(stub.calls) == 2
    assert stub.shots[0] != stub.shots[1]
    # only the answer to the new canvas was clicked, inside the new canvas
    assert len(clicks) == 1 and _near(clicks[0], (CANVAS_W / 2, CANVAS_H / 2), 2), clicks
    assert submits == ["Verify Answers"]


def test_H44_click_lands_on_recreated_canvas_of_page_two():
    """Page 2 brings a NEW canvas element at another place: the click is
    positioned from a fresh bounding box and lands inside it."""
    script = """
function onSubmit(n) {
  if (window.__page === 1) {
    window.__page = 2;
    window.__pageTwoAt = window.__clicks.length;
    const field = document.getElementById('field');
    field.innerHTML = '';
    setTimeout(function () {
      field.style.paddingTop = '60px';
      field.innerHTML = '%CANVAS%';
      paint(5);
      setSubmit('Skip Challenge, page 2 of 2');
    }, 300);
  } else {
    setToken('%TOKEN%');
  }
}
""".replace("%CANVAS%", CANVAS)
    stub = StubVision(points=[[(250, 250)], [(750, 750)]])

    async def body(page):
        token = await _solver(stub)._solve_challenge(page, page)
        return token, await page.evaluate("[window.__clicks, window.__pageTwoAt, window.__submits]")

    token, (clicks, two_at, submits) = asyncio.run(
        _run(_dom(FEATHERS, script=script, pages=2), body)
    )
    assert token == TOKEN
    assert submits == ["Next Challenge, page 1 of 2", "Verify Answers"]
    assert two_at == 1 and len(clicks) == 2, clicks
    assert _near(clicks[0], (0.25 * CANVAS_W, 0.25 * CANVAS_H), 2), clicks
    # offsetX/Y are canvas-relative: the 60 px shift was followed
    assert _near(clicks[1], (0.75 * CANVAS_W, 0.75 * CANVAS_H), 2), clicks


def test_H45_click_failure_is_not_the_end_of_the_task():
    """Whatever the click raises, the page is read again; the task does not fail."""
    script = "function onSubmit(n) { setToken('%TOKEN%'); }"
    stub = StubVision(points=[[(500, 500)]])
    failures = []

    async def body(page):
        solver = _solver(stub)
        real = solver._click_at

        async def flaky(locator, x, y):
            if not failures:
                failures.append((x, y))
                raise TimeoutError("Locator.click: Timeout 10000ms exceeded.")
            return await real(locator, x, y)

        solver._click_at = flaky
        token = await solver._solve_challenge(page, page)
        return token, await page.evaluate("[window.__clicks, window.__refreshes]")

    token, (clicks, refreshes) = asyncio.run(_run(_dom(FEATHERS, script=script), body))
    assert token == TOKEN
    assert refreshes == 0
    assert len(failures) == 1 and len(stub.calls) == 2 and len(clicks) == 1


def _grid_inner(seed):
    """The live grid DOM: the picture is on `.task-image .image`, not on `.task-image`."""
    cells = []
    for idx in range(9):
        cells.append(
            f'<div class="task" data-idx="{idx}" aria-label="Challenge Image {idx + 1}">'
            f'<div class="task-image"><div class="wrapper"><div class="image" '
            f'style="width:120px;height:120px;background: linear-gradient('
            f'rgb({(idx * 25 + seed * 70) % 256}, 90, 140), rgb(20, {(idx * 31 + seed * 50) % 256}, 60))">'
            f'</div></div></div></div>'
        )
    return '<div class="task-grid">' + "".join(cells) + "</div>"


def test_H46_grid_fingerprint_reads_the_inner_image():
    async def body(page):
        solver = _solver(StubVision())
        first = await solver._fingerprint(page)
        await page.evaluate("html => { document.getElementById('field').innerHTML = html; }",
                            _grid_inner(2))
        return first, await solver._fingerprint(page)

    first, second = asyncio.run(_run(_dom("Tap the lamps", field=_grid_inner(1), init=""), body))
    assert first[0] == second[0] == "grid"
    assert all(image.startswith("linear-gradient") for image in first[1]), first
    assert first != second


def test_H47_mixed_canvas_then_grid_pages():
    """Live task 51/55: canvas page, then grid pages; Next on a grid page
    'did not change' anything and the task failed."""
    script = """
function onSubmit(n) {
  const field = document.getElementById('field');
  if (window.__page === 1) {
    window.__page = 2;
    field.innerHTML = '%GRID1%';
    setSubmit('Skip Challenge, page 2 of 3');
  } else if (window.__page === 2) {
    window.__page = 3;
    field.innerHTML = '%GRID2%';
    setSubmit('Skip Challenge, page 3 of 3');
  } else {
    setToken('%TOKEN%');
  }
}
""".replace("%GRID1%", _grid_inner(1)).replace("%GRID2%", _grid_inner(2))
    stub = StubVision(points=[[(500, 500)]], tiles=[[1, 5], [0]])
    token, rounds, (clicks, submits, refreshes) = asyncio.run(
        _run(_dom(FEATHERS, script=script, pages=3), lambda page: _solve_counting(page, stub))
    )
    assert token == TOKEN
    assert rounds == [0] and refreshes == 0
    assert [c[0] for c in stub.calls] == ["locate_points", "classify_tiles", "classify_tiles"]
    assert stub.shots[1] != stub.shots[2]
    assert submits == ["Next Challenge, page 1 of 3", "Next Challenge, page 2 of 3", "Verify Answers"]


def test_H48_page_that_does_not_change_is_refreshed(monkeypatch):
    monkeypatch.setattr(hcaptcha_mod, "OUTCOME_TIMEOUT", 1.0)
    # Next does nothing at all; a refresh brings a one-page task set
    script = """
function onSubmit(n) {
  if (window.__pages === 2) return;
  setToken('%TOKEN%');
}
function onRefresh(n) { window.__pages = 1; window.__page = 1; paint(30 + n); setSubmit('Skip Challenge'); }
"""
    stub = StubVision(points=[[(500, 500)]])
    token, rounds, (clicks, submits, refreshes) = asyncio.run(
        _run(_dom(FEATHERS, script=script, pages=2), lambda page: _solve_counting(page, stub))
    )
    assert token == TOKEN
    assert refreshes == 1
    assert rounds == [0, 1]
    assert submits == ["Next Challenge, page 1 of 2", "Verify Answers"]


def test_H49_no_outcome_after_verify_is_refreshed(monkeypatch):
    monkeypatch.setattr(hcaptcha_mod, "OUTCOME_TIMEOUT", 1.0)
    script = """
function onSubmit(n) { if (n > 1) setToken('%TOKEN%'); }
function onRefresh(n) { paint(40 + n); setSubmit('Skip Challenge'); }
"""
    stub = StubVision(points=[[(500, 500)]])
    token, rounds, (clicks, submits, refreshes) = asyncio.run(
        _run(_dom(FEATHERS, script=script), lambda page: _solve_counting(page, stub))
    )
    assert token == TOKEN
    assert refreshes == 1 and rounds == [0, 1]
    assert submits == ["Verify Answers", "Verify Answers"]


def test_H50_drag_puzzle_is_refreshed_without_the_model():
    script = """
function onRefresh(n) { document.querySelector('.prompt-text').textContent = '%FEATHERS%'; paint(n); }
function onSubmit(n) { setToken('%TOKEN%'); }
""".replace("%FEATHERS%", FEATHERS)
    for prompt in ("Drag the TWO shapes to their matching outlines",
                   "Put the correct piece in the missing spot",
                   "Place the correct animal icon that fits the grid pattern"):
        stub = StubVision(points=[[(500, 500)]])
        token, rounds, (clicks, submits, refreshes) = asyncio.run(
            _run(_dom(prompt, script=script), lambda page: _solve_counting(page, stub))
        )
        assert token == TOKEN, prompt
        assert refreshes == 1, prompt
        assert stub.calls == [("locate_points", FEATHERS, 1)], prompt
        assert len(clicks) == 1


def test_H51_drag_word_inside_a_task_is_not_drag():
    async def body(page):
        return await _solver(StubVision())._read_challenge(page)

    for prompt, kind in (("Please click on the TWO points where the line breaks", "canvas"),
                         ("Click the place where the bird sits", "canvas"),
                         ("Select the item related to sports and games", "canvas"),
                         ("Drag the piece", "drag")):
        assert asyncio.run(_run(_dom(prompt), body))["kind"] == kind, prompt


def test_H52_log_has_prompt_and_click_coordinates(capsys):
    script = "function onSubmit(n) { setToken('%TOKEN%'); }"
    prompt = "Please click on the TWO points where the line breaks"
    stub = StubVision(points=[[(200, 300), (800, 900)]])

    async def body(page):
        return await _solver(stub)._solve_challenge(page, page)

    assert asyncio.run(_run(_dom(prompt, script=script), body)) == TOKEN
    out = capsys.readouterr().out
    assert f"prompt='{prompt}'" in out
    x1, y1 = round(0.2 * CANVAS_W), round(0.3 * CANVAS_H)
    x2, y2 = round(0.8 * CANVAS_W), round(0.9 * CANVAS_H)
    assert f"clicking ({x1},{y1}), ({x2},{y2}) on a {CANVAS_W}x{CANVAS_H} canvas" in out
    # control characters and length of the page's text are bounded in the log
    assert _log_prompt("a\nb\x1bc" + "x" * 500) == "a b c" + "x" * (hcaptcha_mod.PROMPT_LOG_CHARS - 5)


def test_H54_backend_timeout_refreshes_a_limited_number_of_times():
    """Live task 57: qwen timed out (90 s) on one grid and the task failed."""
    from workers.classifiers.vision_llm import VisionLLMDisabledError

    async def timed_out():
        raise RuntimeError("Vision LLM classification timed out")

    async def disabled():
        raise VisionLLMDisabledError("no key")

    async def answer():
        return [(1, 2)]

    solver = HcaptchaSolver()
    for n in range(hcaptcha_mod.MAX_VISION_FAILURES):
        assert asyncio.run(solver._vision(timed_out())) is None, n
    assert asyncio.run(solver._vision(answer())) == [(1, 2)]
    try:
        asyncio.run(solver._vision(timed_out()))
    except RuntimeError as exc:
        assert str(exc) == "hCaptcha: vision classifier unavailable (RuntimeError)"
    else:
        raise AssertionError("a failure past the budget must end the solve")
    # a disabled classifier ends the solve at once
    try:
        asyncio.run(HcaptchaSolver()._vision(disabled()))
    except RuntimeError as exc:
        assert "VisionLLMDisabledError" in str(exc)
    else:
        raise AssertionError("a disabled classifier must end the solve")


def test_H55_timed_out_backend_refreshes_then_solves():
    script = """
function onRefresh(n) { paint(50 + n); }
function onSubmit(n) { setToken('%TOKEN%'); }
"""

    class TimesOutOnce(StubVision):
        async def locate_points(self, image_bytes, instruction, max_points=1):
            if not self.calls:
                self.calls.append(("timeout",))
                raise RuntimeError("Vision LLM classification timed out")
            return await super().locate_points(image_bytes, instruction, max_points)

    stub = TimesOutOnce(points=[[(500, 500)]])
    token, rounds, (clicks, submits, refreshes) = asyncio.run(
        _run(_dom(FEATHERS, script=script), lambda page: _solve_counting(page, stub))
    )
    assert token == TOKEN
    assert refreshes == 1 and len(clicks) == 1
    assert submits == ["Verify Answers"]


EXAMPLE_DIV = ('<div class="challenge-example" style="width:90px;height:90px;'
               'background: rgb(250, 200, 0)"></div>')


def test_H56_grid_example_picture_goes_to_the_model():
    """Live task 60: "Pick all items with the same number of wheels as the
    example" lost 3 rounds; the example sits in the header, outside the grid
    that was screenshotted, so the model never saw it."""
    script = "function onSubmit(n) { setToken('%TOKEN%'); }"
    prompt = "Pick all items with the same number of wheels as the example"
    stub = StubVision(tiles=[[2, 6]])

    async def body(page):
        await page.evaluate("html => document.body.insertAdjacentHTML('afterbegin', html)", EXAMPLE_DIV)
        token = await _solver(stub)._solve_challenge(page, page)
        return token, await page.evaluate("window.__tasks")

    from test_m5_hcaptcha_unit import _grid
    token, tasks = asyncio.run(_run(_dom(prompt, field=_grid(), script=script, init=""), body))
    assert token == TOKEN and tasks == [2, 6]
    assert stub.calls == [("classify_tiles", prompt, "3x3", "example")]
    image = Image.open(io.BytesIO(stub.shots[0])).convert("RGB")
    side = 360 // 3
    sep = hcaptcha_mod.EXAMPLE_SEPARATOR
    assert abs(image.width - 360) <= 4 and abs(image.height - (360 + side + sep)) <= 6, image.size
    # the example (yellow) in the middle of the top strip, the red line, the grid below
    assert image.getpixel((image.width // 2, side // 2)) == (250, 200, 0)
    assert image.getpixel((5, side + sep // 2)) == (220, 0, 0)
    grid_top = image.getpixel((60, side + sep + 60))
    assert grid_top not in ((250, 200, 0), (220, 0, 0), (255, 255, 255)), grid_top


def test_H57_hidden_example_is_not_shown():
    script = "function onSubmit(n) { setToken('%TOKEN%'); }"
    stub = StubVision(tiles=[[1]])
    hidden = EXAMPLE_DIV.replace("width:90px", "display:none;width:90px")

    async def body(page):
        await page.evaluate("html => document.body.insertAdjacentHTML('afterbegin', html)", hidden)
        return await _solver(stub)._solve_challenge(page, page)

    from test_m5_hcaptcha_unit import _grid
    prompt = "Click on boats like the example"
    assert asyncio.run(_run(_dom(prompt, field=_grid(), script=script, init=""), body)) == TOKEN
    assert stub.calls == [("classify_tiles", prompt, "3x3")]
    image = Image.open(io.BytesIO(stub.shots[0]))
    assert abs(image.height - 360) <= 4, image.size


def test_H59_example_box_without_example_task_is_not_shown():
    script = "function onSubmit(n) { setToken('%TOKEN%'); }"
    stub = StubVision(tiles=[[1]])

    async def body(page):
        await page.evaluate("html => document.body.insertAdjacentHTML('afterbegin', html)", EXAMPLE_DIV)
        return await _solver(stub)._solve_challenge(page, page)

    from test_m5_hcaptcha_unit import _grid
    prompt = "Tap everything that lights up when you press a button"
    assert asyncio.run(_run(_dom(prompt, field=_grid(), script=script, init=""), body)) == TOKEN
    assert stub.calls == [("classify_tiles", prompt, "3x3")]


def test_H58_grid_prompt_mentions_example_only_when_shown():
    from workers.classifiers.vision_llm import VisionLLMClassifier
    classifier = object.__new__(VisionLLMClassifier)
    plain = classifier._build_prompt("Pick items like the example", "3x3")
    with_example = classifier._build_prompt("Pick items like the example", "3x3", True)
    assert "red line" not in plain
    assert "red line" in with_example and "not a tile" in with_example
    assert with_example.replace(
        "\n- Above the grid" + with_example.split("\n- Above the grid")[1].split("\n- Task")[0], ""
    ) == plain


# The checkbox frame: clicking #checkbox asks the page to open a new window;
# the page tells it when the window closed, and it shows that in #status.
CHECKBOX_FRAME_HTML = (
    "<div id='checkbox' style='width:30px;height:30px;background:#ccc' "
    "onclick=\"parent.postMessage('reopen', '*')\"></div><div id='status'></div>"
    "<script>addEventListener('message', function (e) {"
    "document.getElementById('status').textContent = e.data; });</script>"
)
CHECKBOX_IFRAME = (
    '<iframe id="cb" style="width:80px;height:60px" src="data:text/html,'
    + CHECKBOX_FRAME_HTML.replace('"', "&quot;").replace("#", "%23")
    + '#frame=checkbox"></iframe>'
)
CLOSING_SCRIPT = """
window.__opened = 0;
function closeWindow() {
  document.querySelector('.prompt-text').textContent = '';
  document.getElementById('field').innerHTML = '';
  document.querySelector('.refresh').style.display = 'none';
  setSubmit('');
  document.getElementById('cb').contentWindow.postMessage('hCaptcha window closed due to timeout.', '*');
}
addEventListener('message', function (e) {
  if (e.data !== 'reopen') return;
  window.__opened += 1;
  document.getElementById('cb').contentWindow.postMessage('', '*');
  setTimeout(function () {
    document.querySelector('.refresh').style.display = '';
    document.querySelector('.prompt-text').textContent = '%FEATHERS%';
    document.getElementById('field').innerHTML = '%CANVAS%';
    newChallenge(60 + window.__opened);
    setSubmit('Verify Answers');
  }, 300);
});
"""


def _closing_dom(on_submit):
    script = (CLOSING_SCRIPT.replace("%FEATHERS%", FEATHERS).replace("%CANVAS%", CANVAS)
              + on_submit)
    return _dom(FEATHERS, script=script).replace("<body>", "<body>" + CHECKBOX_IFRAME, 1)


def _fast_waits(monkeypatch):
    monkeypatch.setattr(hcaptcha_mod, "OUTCOME_TIMEOUT", 1.0)
    monkeypatch.setattr(hcaptcha_mod, "CLICK_TIMEOUT_MS", 1000)
    monkeypatch.setattr(hcaptcha_mod, "CHECKBOX_TOKEN_TIMEOUT", 0.5)


def test_H60_closed_window_is_reopened_by_the_checkbox(monkeypatch):
    """Live task 63: the window closed ~2 min after the checkbox click while the
    model was slow, and the refresh click on the hidden frame failed the task.
    Live probe: clicking the checkbox again opens a new window with a new task."""
    _fast_waits(monkeypatch)
    html = _closing_dom("""
function onSubmit(n) {
  if (n === 1) { setTimeout(closeWindow, 100); return; }
  setToken('%TOKEN%');
}
""")
    stub = StubVision(points=[[(500, 500)]])

    async def body(page):
        solver = _solver(stub)
        rounds = []
        real = solver._play_round

        async def play(page_, root, round_no):
            rounds.append(round_no)
            return await real(page_, root, round_no)

        solver._play_round = play
        token = await solver._solve_challenge(page, page)
        return token, rounds, await page.evaluate("[window.__opened, window.__submits]")

    token, rounds, (opened, submits) = asyncio.run(_run(html, body))
    assert token == TOKEN
    assert opened == 1
    assert rounds == [0, 0]  # the round lost with the window is played again
    assert submits == ["Verify Answers", "Verify Answers"]
    assert len(stub.calls) == 2 and stub.shots[0] != stub.shots[1]


def test_H61_reopens_are_bounded(monkeypatch):
    _fast_waits(monkeypatch)
    html = _closing_dom("function onSubmit(n) { setTimeout(closeWindow, 100); }")
    stub = StubVision(points=[[(500, 500)]])

    async def body(page):
        try:
            await _solver(stub)._solve_challenge(page, page)
        except RuntimeError as exc:
            return str(exc), await page.evaluate("window.__opened")
        return "no error", None

    message, opened = asyncio.run(_run(html, body))
    assert message == "hCaptcha: challenge window closed"
    assert opened == hcaptcha_mod.MAX_REOPENS == 2


def test_H62_failure_with_open_window_is_not_a_reopen(monkeypatch):
    _fast_waits(monkeypatch)
    html = _closing_dom("function onSubmit(n) { setToken('%TOKEN%'); }")

    class Broken(StubVision):
        async def locate_points(self, image_bytes, instruction, max_points=1):
            raise OSError("backend down")

    async def body(page):
        solver = _solver(Broken())
        solver._vision_failures = hcaptcha_mod.MAX_VISION_FAILURES
        closed = await solver._window_closed(page)
        try:
            await solver._solve_challenge(page, page)
        except RuntimeError as exc:
            return closed, str(exc), await page.evaluate("window.__opened")
        return closed, "no error", None

    closed, message, opened = asyncio.run(_run(html, body))
    assert closed is False
    assert message == "hCaptcha: vision classifier unavailable (OSError)"
    assert opened == 0


def test_H63_hidden_challenge_frame_counts_as_closed():
    html = ('<div id="wrap"><iframe src="about:blank#frame=challenge"></iframe></div>'
            '<script>window.__ready = true;</script>')

    async def body(page):
        solver = HcaptchaSolver()
        shown = await solver._window_closed(page)
        await page.evaluate("document.getElementById('wrap').style.visibility = 'hidden'")
        return shown, await solver._window_closed(page)

    assert asyncio.run(_run(html, body)) == (False, True)
