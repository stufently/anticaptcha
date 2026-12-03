"""1.4.5: hCaptcha drag puzzles.

Live (2026-12-03) the puzzle is one canvas: "Drag the TWO shapes to their
matching outlines" shows light hexagon outlines on a colourful field and two
pieces on light cards in a grey panel; a mouse press on a piece, moves and a
release over an outline put it there, and the submit button turns from
"Skip Challenge" to "Verify Answers". The fixtures are four such canvases
whose pairs hCaptcha accepted with a token.
"""
import asyncio
import json
import math
import random
from pathlib import Path

import cv2
import numpy as np
import pytest

from workers.classifiers.vision_backends import DRAGS_SCHEMA, codex_schema, parse_drags
from workers.solvers import hcaptcha as hcaptcha_mod
from workers.solvers import hcaptcha_drag as D

import hcaptcha_drag_scene as scene_mod
from hcaptcha_drag_scene import scene
from test_m5_hcaptcha_unit import PAGE, TOKEN, StubVision, _run, _solver, _uri

FIXTURES = Path(__file__).parent / "fixtures" / "hcaptcha_drag"

# piece centroid -> outline centroid, screenshot px; each set got a token live
LIVE = {
    "live1.png": [((421, 185), (171, 219)), ((408, 348), (259, 294))],
    "live2.png": [((412, 193), (256, 322)), ((411, 335), (134, 380))],
    "live3.png": [((419, 186), (235, 246)), ((420, 336), (116, 232))],
    "live4.png": [((415, 185), (192, 221)), ((422, 341), (85, 271))],
}


def _near(a, b, tolerance=4):
    return math.hypot(a[0] - b[0], a[1] - b[1]) <= tolerance


def _same_pairs(found, expected, tolerance=4):
    return len(found) == len(expected) and all(
        _near(f[0], e[0], tolerance) and _near(f[1], e[1], tolerance)
        for f, e in zip(found, expected))


# --- what goes where ------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(LIVE))
def test_D01_live_canvases_match_what_hcaptcha_accepted(name):
    png = (FIXTURES / name).read_bytes()
    assert _same_pairs(D.match_shapes(png, 2), LIVE[name])
    image = D.decode_png(png)
    split = D.panel_split(image)
    assert 325 <= split <= 335
    assert len(D.find_pieces(image, split)) == 2
    assert len(D.find_outlines(image, split)) == 4


def test_D02_live_count_must_match_the_pieces():
    png = (FIXTURES / "live1.png").read_bytes()
    assert D.match_shapes(png, 1) == []
    assert D.match_shapes(png, 3) == []
    assert D.match_shapes(png, 0) == []


def test_D03_synthetic_scene_pairs_each_piece_with_its_outline():
    png, sources, targets = scene(["vee", "hook"], ["bar", "hook", "blob", "vee"])
    pairs = D.match_shapes(png, 2)
    assert _same_pairs(pairs, [(sources[0], targets[3]), (sources[1], targets[1])], 3)


def test_D04_silver_piece_is_found():
    png, sources, targets = scene(["zig", "blob"], ["blob", "zig", "bar", "hook"], shades=(235, 50))
    assert _same_pairs(D.match_shapes(png, 2), [(sources[0], targets[1]), (sources[1], targets[0])], 3)


def test_D05_two_alike_outlines_are_not_guessed():
    # the piece fits two outlines equally: the margin refuses the answer
    png, _, _ = scene(["vee", "hook"], ["vee", "hook", "blob", "vee"])
    assert D.match_shapes(png, 2) == []


def test_D06_no_fitting_outline_is_no_answer():
    png, _, _ = scene(["vee", "hook"], ["bar", "hook", "blob", "zig"])
    assert D.match_shapes(png, 2) == []


def test_D07_fewer_outlines_than_pieces():
    png, _, _ = scene(["vee", "hook"], ["vee"])
    assert D.match_shapes(png, 2) == []


def test_D26_too_many_outlines_is_noise(monkeypatch):
    png, sources, targets = scene(["vee", "hook"], ["bar", "hook", "blob", "vee"])
    monkeypatch.setattr(D, "MAX_OUTLINES", 4)
    assert len(D.match_shapes(png, 2)) == 2
    monkeypatch.setattr(D, "MAX_OUTLINES", 3)
    assert D.match_shapes(png, 2) == []


def test_D08_overlap_scales_area_and_refuses_a_size_mismatch():
    def shape(cells, origin=(150, 150), radius=scene_mod.HEX):
        mask = np.zeros((300, 300), np.uint8)
        for centre in scene_mod.hex_centres(cells, origin):
            cv2.fillPoly(mask, [np.round(scene_mod.hexagon(centre, radius)).astype(np.int32)], 1)
        return D._shape(mask)

    vee = scene_mod.SHAPES["vee"]
    a = shape(vee)
    assert D.overlap(a, a) == pytest.approx(1.0)
    # the same silhouette 1.1x larger (a stroke's half width) is still a fit
    assert D.overlap(a, shape(vee, radius=scene_mod.HEX * 1.1)) > 0.9
    # elsewhere in the picture: the centroids are laid on each other
    assert D.overlap(a, shape(vee, origin=(120, 170))) == pytest.approx(1.0, abs=0.02)
    assert D.overlap(a, shape(scene_mod.SHAPES["hook"])) < 0.8
    # an area 1.5x off is no fit at all, however alike the outline
    def scaled(factor):
        big = cv2.resize(a.mask, None, fx=factor, fy=factor, interpolation=cv2.INTER_NEAREST)
        return D._shape(big)

    assert D.overlap(a, scaled(1.2)) > 0.9          # area 1.44x
    assert D.overlap(a, scaled(1.25)) == 0.0        # area 1.56x
    assert D.overlap(scaled(1.25), a) == 0.0
    assert D.overlap(a, D.Shape(a.centroid, np.zeros_like(a.mask))) == 0.0


def test_D09_panel_split():
    png, _, _ = scene(["vee", "hook"], ["vee", "hook"])
    assert 328 <= D.panel_split(D.decode_png(png)) <= 332
    colourful = scene_mod.background()
    colourful[:, scene_mod.SPLIT:] = colourful[:, 100:100 + scene_mod.W - scene_mod.SPLIT]
    assert D.panel_split(colourful) == scene_mod.W


def test_D10_not_a_png():
    with pytest.raises(ValueError):
        D.match_shapes(b"not a png", 2)


def test_D11_outlines_task():
    assert D.outlines_task("Drag the TWO shapes to their matching outlines")
    assert D.outlines_task("drag the shape to its OUTLINE")
    assert not D.outlines_task("Put the correct piece in the missing spot")
    assert not D.outlines_task("Drag the outline")
    assert not D.outlines_task("Drag the shape")
    assert not D.outlines_task(None)


# --- the drag -------------------------------------------------------------------


def test_D12_path_runs_from_start_to_end_eased_and_bounded():
    start, end = (420.0, 190.0), (150.0, 300.0)
    length = math.hypot(end[0] - start[0], end[1] - start[1])
    for seed in range(20):
        path = D.drag_path(start, end, random.Random(seed))
        assert path[0] == start and path[-1] == end
        assert D.DRAG_STEPS[0] + 1 <= len(path) <= D.DRAG_STEPS[1] + 1
        for point in path:
            # never farther off the straight line than the bow and the noise allow
            cross = abs((end[0] - start[0]) * (point[1] - start[1])
                        - (end[1] - start[1]) * (point[0] - start[0])) / length
            assert cross <= D.CURVE * length + D.JITTER * 1.5
        # eased: short first and last steps, a long one in the middle
        steps = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(path, path[1:])]
        assert max(steps[0], steps[-1]) < max(steps) / 2
        # progress along the line, the noise aside, only goes forward
        along = [((p[0] - start[0]) * (end[0] - start[0]) + (p[1] - start[1]) * (end[1] - start[1])) / length
                 for p in path]
        assert all(b >= a - 2 * D.JITTER for a, b in zip(along, along[1:]))
    # paths differ from drag to drag
    assert D.drag_path(start, end, random.Random(1)) != D.drag_path(start, end, random.Random(2))
    # a zero-length drag does not divide by zero
    assert D.drag_path(start, start, random.Random(0))[-1] == start


class _Mouse:
    def __init__(self, fail_at=None):
        self.events = []
        self.fail_at = fail_at

    async def move(self, x, y):
        if self.fail_at is not None and len(self.events) == self.fail_at:
            raise RuntimeError("page gone")
        self.events.append(("move", x, y))

    async def down(self):
        self.events.append(("down",))

    async def up(self):
        self.events.append(("up",))


def test_D13_drag_presses_moves_and_releases():
    path = D.drag_path((10.0, 20.0), (200.0, 120.0), random.Random(3))
    mouse, pauses = _Mouse(), []

    async def sleep(seconds):
        pauses.append(seconds)

    asyncio.run(D.drag(mouse, path, random.Random(3), sleep=sleep))
    assert mouse.events[0] == ("move", 10.0, 20.0)
    assert mouse.events[1] == ("down",)
    assert mouse.events[-1] == ("up",)
    assert mouse.events[-2] == ("move", 200.0, 120.0)
    assert [e for e in mouse.events[2:-1] if e[0] != "move"] == []
    assert [e[1:] for e in mouse.events if e[0] == "move"] == path
    # held still after the press and before the release, a pause after every move
    assert len(pauses) == len(path) + 1
    assert D.PRESS_PAUSE[0] <= pauses[0] <= D.PRESS_PAUSE[1]
    assert D.PRESS_PAUSE[0] <= pauses[-1] <= D.PRESS_PAUSE[1]
    assert all(D.STEP_PAUSE[0] <= p <= D.STEP_PAUSE[1] for p in pauses[1:-1])


def test_D14_cut_short_drag_still_releases():
    path = D.drag_path((10.0, 20.0), (200.0, 120.0), random.Random(3))
    mouse = _Mouse(fail_at=5)

    async def sleep(seconds):
        pass

    with pytest.raises(RuntimeError):
        asyncio.run(D.drag(mouse, path, random.Random(3), sleep=sleep))
    assert mouse.events[1] == ("down",) and mouse.events[-1] == ("up",)
    assert [e for e in mouse.events if e[0] == "up"] == [("up",)]


def test_D27_release_comes_after_the_last_pause():
    path = D.drag_path((10.0, 20.0), (200.0, 120.0), random.Random(4))
    mouse = _Mouse()

    async def sleep(seconds):
        mouse.events.append(("sleep", seconds))

    asyncio.run(D.drag(mouse, path, random.Random(4), sleep=sleep))
    assert mouse.events[-1] == ("up",)
    # the last move, its step pause, the pause held before the release
    assert mouse.events[-4] == ("move", 200.0, 120.0)
    assert mouse.events[-3][0] == "sleep" and mouse.events[-2][0] == "sleep"
    assert D.PRESS_PAUSE[0] <= mouse.events[-2][1] <= D.PRESS_PAUSE[1]


def test_D28_failed_release_is_tried_again():
    path = D.drag_path((10.0, 20.0), (200.0, 120.0), random.Random(5))
    mouse, ups = _Mouse(), []

    async def up():
        ups.append(1)
        if len(ups) == 1:
            raise RuntimeError("release lost")

    async def sleep(seconds):
        pass

    mouse.up = up
    with pytest.raises(RuntimeError):
        asyncio.run(D.drag(mouse, path, random.Random(5), sleep=sleep))
    assert len(ups) == 2


def test_D15_to_page_scales_and_clamps():
    box = {"x": 75, "y": 21, "width": 500, "height": 470}
    assert D.to_page((100, 50), box, (500, 470)) == (175, 71)
    assert D.to_page((100, 50), box, (1000, 940)) == (125, 46)
    assert D.to_page((-5, 9999), box, (500, 470)) == (75, 21 + 469)
    assert D.to_page((9999, -1), box, (500, 470)) == (75 + 499, 21)


# --- the model's answer for the other drag tasks --------------------------------


def _drags(*pairs):
    return json.dumps({"drags": [{"from": {"x": a, "y": b}, "to": {"x": c, "y": d}}
                                 for (a, b), (c, d) in pairs]})


def test_D16_parse_drags_strict():
    assert parse_drags(_drags(((1, 2), (3, 4))), 1) == [((1, 2), (3, 4))]
    assert parse_drags(_drags(((0, 0), (1000, 1000)), ((5, 6), (7, 8))), 2) == [
        ((0, 0), (1000, 1000)), ((5, 6), (7, 8))]
    bad = [
        _drags(((1, 2), (3, 4)), ((5, 6), (7, 8))),          # more than max_drags=1
        json.dumps({"drags": []}),
        json.dumps({"drags": [{"from": {"x": 1, "y": 2}}]}),
        json.dumps({"drags": [{"from": {"x": True, "y": 2}, "to": {"x": 1, "y": 1}}]}),
        json.dumps({"drags": [{"from": {"x": 1, "y": 2}, "to": {"x": 1001, "y": 1}}]}),
        json.dumps({"drags": [[1, 2, 3, 4]]}),
        json.dumps({"drags": "1,2 -> 3,4"}),
        json.dumps({"points": [{"x": 1, "y": 1}]}),
        "Drag the cat to the box.",
        "",
    ]
    for answer in bad:
        with pytest.raises(ValueError):
            parse_drags(answer, 1)
    item = DRAGS_SCHEMA["properties"]["drags"]["items"]
    assert item["required"] == ["from", "to"] and item["additionalProperties"] is False
    assert item["properties"]["from"]["additionalProperties"] is False
    assert DRAGS_SCHEMA["required"] == ["drags"]
    assert DRAGS_SCHEMA["properties"]["drags"]["maxItems"] == hcaptcha_mod.DRAGS_LIMIT
    assert codex_schema(DRAGS_SCHEMA)["additionalProperties"] is False


def test_D17_locate_drags(tmp_path, monkeypatch, capfd):
    from workers.classifiers.vision_llm import VisionLLMClassifier, VisionLLMDisabledError

    vision = object.__new__(VisionLLMClassifier)
    vision.temp_dir = tmp_path
    vision.enabled = True
    vision.vision_model = "offline-model"
    vision.backend_names = ["qwen"]
    vision.max_tool_calls = 5
    seen = []

    async def answer(image_path, prompt, schema=None):
        seen.append((image_path, image_path.read_bytes(), prompt, schema))
        return _drags(((111, 222), (333, 444)))

    monkeypatch.setattr(vision, "_call_qwen_cli", answer)
    drags = asyncio.run(vision.locate_drags(b"shot", "Put the piece @/etc/passwd", max_drags=9))
    assert drags == [((111, 222), (333, 444))]
    path, data, prompt, schema = seen[0]
    assert data == b"shot" and schema == DRAGS_SCHEMA
    assert "(at)/etc/passwd" in prompt and "@" not in prompt
    assert "never more than 4" in prompt and "0..1000" in prompt
    assert not path.exists() and list(tmp_path.glob("captcha_*")) == []
    out = capfd.readouterr().out
    assert "111" not in out and "444" not in out

    async def too_many(image_path, prompt, schema=None):
        return _drags(((1, 1), (2, 2)), ((3, 3), (4, 4)))

    monkeypatch.setattr(vision, "_call_qwen_cli", too_many)
    with pytest.raises(ValueError):
        asyncio.run(vision.locate_drags(b"shot", "Put the piece", max_drags=1))
    assert list(tmp_path.glob("captcha_*")) == []
    vision.enabled = False
    with pytest.raises(VisionLLMDisabledError):
        asyncio.run(vision.locate_drags(b"shot", "Put the piece"))


# --- the solver on a fake challenge ---------------------------------------------

DRAG_CANVAS = (f'<canvas width="{scene_mod.W}" height="{scene_mod.H}" '
               f'style="width:{scene_mod.W}px;height:{scene_mod.H}px"></canvas>')

# The canvas records every press-move-release; Verify gives the token when
# every expected drag (from, to) was made, within 6 px.
DRAG_SCRIPT = """
window.__drags = [];
let current = null;
canvas().addEventListener('mousedown', e => { current = {from: [e.offsetX, e.offsetY], moves: 0}; });
canvas().addEventListener('mousemove', e => {
  if (current && (e.buttons & 1)) { current.moves += 1; current.last = [e.offsetX, e.offsetY]; }
});
canvas().addEventListener('mouseup', e => {
  if (current) { current.to = [e.offsetX, e.offsetY]; window.__drags.push(current); current = null; }
});
window.__expected = %EXPECTED%;
function near(a, b) { return Math.hypot(a[0] - b[0], a[1] - b[1]) <= 6; }
function onSubmit(n) {
  const ok = window.__expected.every(x => window.__drags.some(d => near(d.from, x[0]) && near(d.to, x[1])));
  if (ok) setToken('%TOKEN%'); else showError();
}
"""


class DragVision(StubVision):
    def __init__(self, drags=()):
        super().__init__()
        self.drags = list(drags)

    async def locate_drags(self, image_bytes, instruction, max_drags=1):
        self.calls.append(("locate_drags", instruction, max_drags))
        self.shots.append(image_bytes)
        return self.drags.pop(0)


def _drag_dom(prompt, png, expected, extra=""):
    script = DRAG_SCRIPT.replace("%EXPECTED%", json.dumps(expected)) + extra
    return (PAGE.replace("%PROMPT%", prompt).replace("%FIELD%", DRAG_CANVAS)
            .replace("%SUBMIT%", "Skip Challenge").replace("%PAGES%", "1")
            .replace("%SCRIPT%", script.replace("%TOKEN%", TOKEN))
            .replace("%INIT%", f"drawImage('{_uri(png)}');"))


async def _solve_drags(page, stub, solver=None):
    solver = solver or _solver(stub)
    try:
        token = await solver._solve_challenge(page, page)
    except RuntimeError as exc:
        token = exc
    state = await page.evaluate("[window.__drags, window.__submits, window.__refreshes]")
    return token, state


OUTLINES = "Drag the TWO shapes to their matching outlines"


def test_D20_outlines_puzzle_is_dragged_without_the_model():
    png, sources, targets = scene(["vee", "hook"], ["bar", "hook", "blob", "vee"])
    expected = [[list(sources[0]), list(targets[3])], [list(sources[1]), list(targets[1])]]
    stub = DragVision()
    token, (drags, submits, refreshes) = asyncio.run(
        _run(_drag_dom(OUTLINES, png, expected), lambda page: _solve_drags(page, stub)))
    assert token == TOKEN
    assert stub.calls == []
    assert submits == ["Verify Answers"] and refreshes == 0
    assert len(drags) == 2
    for drag, (start, end) in zip(drags, expected):
        assert _near(drag["from"], start, 3) and _near(drag["to"], end, 3)
        # moved with the button held, step by step
        assert drag["moves"] >= D.DRAG_STEPS[0]


def test_D21_other_drag_task_asks_the_model():
    png, _, _ = scene(["vee"], ["bar"])
    prompt = "Put the correct piece in the missing spot"
    w, h = scene_mod.W, scene_mod.H
    start, end = (420, 200), (110, 200)
    answer = [((round(start[0] * 1000 / w), round(start[1] * 1000 / h)),
               (round(end[0] * 1000 / w), round(end[1] * 1000 / h)))]
    stub = DragVision(drags=[answer])
    token, (drags, submits, refreshes) = asyncio.run(
        _run(_drag_dom(prompt, png, [[list(start), list(end)]]), lambda page: _solve_drags(page, stub)))
    assert token == TOKEN
    assert stub.calls == [("locate_drags", prompt, 1)]
    assert len(drags) == 1 and refreshes == 0
    assert _near(drags[0]["from"], start, 2) and _near(drags[0]["to"], end, 2)


def test_D22_unreadable_outlines_are_refreshed_without_the_model():
    bad, _, _ = scene(["vee", "hook"], ["vee", "hook", "blob", "vee"])
    good, sources, targets = scene(["vee", "hook"], ["bar", "hook", "blob", "vee"], seed=5)
    expected = [[list(sources[0]), list(targets[3])], [list(sources[1]), list(targets[1])]]
    refresh = "function onRefresh(n) { drawImage('%s'); }" % _uri(good)
    stub = DragVision()
    token, (drags, submits, refreshes) = asyncio.run(
        _run(_drag_dom(OUTLINES, bad, expected, refresh), lambda page: _solve_drags(page, stub)))
    assert token == TOKEN
    assert refreshes == 1 and len(drags) == 2 and stub.calls == []
    assert submits == ["Verify Answers"]


def test_D23_fewer_drags_than_asked_are_not_made():
    png, _, _ = scene(["vee"], ["bar"])
    prompt = "Drag the TWO animals onto their shadows"
    stub = DragVision(drags=[[((800, 400), (200, 400))]])
    hcaptcha_mod.MAX_REFRESHES, saved = 1, hcaptcha_mod.MAX_REFRESHES
    try:
        token, (drags, submits, refreshes) = asyncio.run(
            _run(_drag_dom(prompt, png, []), lambda page: _solve_drags(page, stub)))
    finally:
        hcaptcha_mod.MAX_REFRESHES = saved
    assert isinstance(token, RuntimeError)
    assert stub.calls[0] == ("locate_drags", prompt, 2)
    assert drags == [] and submits == []


def test_D24_page_changed_while_read_is_read_again():
    png, sources, targets = scene(["vee", "hook"], ["bar", "hook", "blob", "vee"])
    expected = [[list(sources[0]), list(targets[3])], [list(sources[1]), list(targets[1])]]
    stub = DragVision()
    solver = _solver(stub)
    real, checks = solver._still_shows, []

    async def still_shows(locator, shot):
        checks.append(shot)
        return False if len(checks) == 1 else await real(locator, shot)

    solver._still_shows = still_shows
    token, (drags, submits, refreshes) = asyncio.run(
        _run(_drag_dom(OUTLINES, png, expected), lambda page: _solve_drags(page, stub, solver)))
    assert token == TOKEN
    assert len(checks) == 2 and refreshes == 0 and len(drags) == 2


def test_D25_drag_log_has_coordinates_only(capsys):
    png, sources, targets = scene(["vee", "hook"], ["bar", "hook", "blob", "vee"])
    expected = [[list(sources[0]), list(targets[3])], [list(sources[1]), list(targets[1])]]
    asyncio.run(_run(_drag_dom(OUTLINES, png, expected), lambda page: _solve_drags(page, DragVision())))
    out = capsys.readouterr().out
    assert "2 of 2 piece(s) matched to outlines" in out
    sx, sy = sources[0]
    tx, ty = targets[3]
    assert f"dragging ({sx:.0f},{sy:.0f}) -> ({tx:.0f},{ty:.0f}) on a 500x470 canvas" in out
