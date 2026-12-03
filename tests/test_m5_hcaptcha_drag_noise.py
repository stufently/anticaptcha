"""1.4.5 mutation follow-ups: noise the drag reader must ignore, and edges of
the drag code the first tests did not reach."""
import asyncio
import math
import random

import cv2
import numpy as np
import pytest

from workers.solvers import hcaptcha_drag as D
import hcaptcha_drag_scene as S
from test_m5_hcaptcha_drag import (FIXTURES, DragVision, _drag_dom, _solve_drags, _near,
                                   _same_pairs, OUTLINES)
from test_m5_hcaptcha_unit import TOKEN, _run, _solver


def _png(image):
    ok, png = cv2.imencode(".png", image)
    return png.tobytes()


def test_D03x_grey_stripe_on_field_does_not_move_split():
    image = S.background()
    image[130:460, 200:220] = (128, 128, 128)
    assert 328 <= D.panel_split(image) <= 332


def test_D04x_card_left_of_split_is_not_a_piece():
    image = S.background()
    S.draw_card(image, S.SHAPES["vee"], S.CARDS[0])
    S.draw_card(image, S.SHAPES["hook"], S.CARDS[1])
    S.draw_card(image, S.SHAPES["bar"], (190, 330, 125, 115))
    assert len(D.find_pieces(image, D.panel_split(image))) == 2


def _lattice(image, x0, y0, x1, y1):
    for y in range(y0, y1):
        for x in range(x0, x1):
            if y % 2 == 0 or x % 2 == 0:
                image[y, x] = (200, 200, 200)


def test_D05x_light_texture_next_to_card_does_not_stretch_it():
    clean = S.background()
    src = S.draw_card(clean, S.SHAPES["vee"], S.CARDS[0])
    noisy = clean.copy()
    _lattice(noisy, 335, 150, 360, 255)    # touches the card's left edge
    a = D.find_pieces(clean, 330)
    b = D.find_pieces(noisy, 330)
    assert len(b) == 1 and _near(b[0].centroid, a[0].centroid, 1)


def test_D07x_light_texture_alone_is_not_a_card():
    image = S.background()
    _lattice(image, 360, 150, 480, 250)
    assert D.find_pieces(image, 330) == []


def test_D08x_hollow_light_frame_is_not_a_card():
    image = S.background()
    image[150:165, 360:470] = (190, 190, 190)
    image[150:260, 360:375] = (190, 190, 190)
    assert D.find_pieces(image, 330) == []


def test_D12x_silver_piece_without_edges():
    png, sources, targets = S.scene(["zig", "blob"], ["blob", "zig", "bar", "hook"], shades=(235, 50))
    orig = (D.EDGE_LOW, D.EDGE_HIGH)
    D.EDGE_LOW, D.EDGE_HIGH = 5000, 5000
    try:
        assert _same_pairs(D.match_shapes(png, 2), [(sources[0], targets[1]), (sources[1], targets[0])], 3)
    finally:
        D.EDGE_LOW, D.EDGE_HIGH = orig


def test_D13x_coloured_mark_on_card_is_not_piece():
    clean = S.background()
    S.draw_card(clean, S.SHAPES["vee"], S.CARDS[0])
    marked = clean.copy()
    marked[240:255, 365:380] = (0, 0, 255)
    a, b = D.find_pieces(clean, 330), D.find_pieces(marked, 330)
    assert len(b) == 1 and _near(a[0].centroid, b[0].centroid, 0.5)


def test_D15x_live_pieces_are_one_blob():
    for name in ("live1.png", "live2.png", "live3.png", "live4.png"):
        image = D.decode_png((FIXTURES / name).read_bytes())
        for p in D.find_pieces(image, D.panel_split(image)):
            assert cv2.connectedComponents(p.mask)[0] == 2


def test_D16x_speck_on_card_is_dropped():
    clean = S.background()
    S.draw_card(clean, S.SHAPES["vee"], S.CARDS[0])
    marked = clean.copy()
    marked[250:253, 366:369] = (40, 40, 40)
    a, b = D.find_pieces(clean, 330), D.find_pieces(marked, 330)
    assert (a[0].mask != b[0].mask).sum() == 0


def test_D17x_outlined_piece_is_filled():
    image = S.background()
    for name, slot in zip(["bar", "hook", "blob", "vee"], S.SLOTS):
        S.draw_outline(image, S.SHAPES[name], slot)
    srcs = []
    for name, card in zip(["vee", "hook"], S.CARDS):
        x, y, w, h = card
        image[y:y + h, x:x + w] = (188, 188, 190)
        origin = (x + w / 2, y + h / 2 + 5)
        for c in S.hex_centres(S.SHAPES[name], origin):
            S._poly(image, c, S.HEX - 1, (50, 50, 54), 2)
        srcs.append(origin)
    pieces = D.find_pieces(image, 330)
    assert len(pieces) == 2
    for p in pieces:
        assert p.mask.sum() > 0.8 * 7 * (3 * math.sqrt(3) / 2 * (S.HEX - 1) ** 2)


def test_D18x_card_with_a_tiny_mark_is_not_a_piece():
    image = S.background()
    image[145:260, 360:480] = (188, 188, 190)
    image[200:206, 415:421] = (40, 40, 40)
    assert D.find_pieces(image, 330) == []


def test_D20x_large_piece_on_small_card():
    image = S.background()
    image[145:245, 360:460] = (188, 188, 190)
    image[157:233, 372:448] = (50, 50, 54)   # piece covers over half the card
    pieces = D.find_pieces(image, 330)
    assert len(pieces) == 1 and abs(pieces[0].mask.sum() - 76 * 76) < 0.1 * 76 * 76


def test_D21x_stroke_just_right_of_split_is_not_outline():
    image = S.background()
    cv2.rectangle(image, (334, 180), (358, 222), (235, 240, 240), 2)
    assert D.find_outlines(image, 330) == []


def test_D23x_saturated_ring_is_not_outline():
    image = S.background()
    for name, slot in zip(["bar", "hook", "blob", "vee"], S.SLOTS):
        S.draw_outline(image, S.SHAPES[name], slot)
    cv2.circle(image, (170, 300), 22, (0, 255, 255), 2)
    assert len(D.find_outlines(image, 330)) == 4


def test_D25x_small_ring_is_not_outline():
    image = S.background()
    for name, slot in zip(["bar", "hook", "blob", "vee"], S.SLOTS):
        S.draw_outline(image, S.SHAPES[name], slot)
    cv2.circle(image, (170, 300), 12, (235, 240, 240), 2)
    assert len(D.find_outlines(image, 330)) == 4


def _hexshape(cells, origin=(150, 150)):
    mask = np.zeros((300, 300), np.uint8)
    for c in S.hex_centres(cells, origin):
        cv2.fillPoly(mask, [np.round(S.hexagon(c)).astype(np.int32)], 1)
    return D._shape(mask)


def test_D30x_window_holds_the_whole_shape():
    for name in S.SHAPES:
        a = _hexshape(S.SHAPES[name])
        assert D._window(a).sum() == a.mask.sum()


def test_D34x_overlap_is_iou():
    a, b = _hexshape(S.SHAPES["vee"]), _hexshape(S.SHAPES["hook"])
    wa = D._window(a)
    wb = D._window(b, math.sqrt(a.mask.sum() / b.mask.sum()))
    assert D.overlap(a, b) == pytest.approx((wa & wb).sum() / (wa | wb).sum())


class _Mouse:
    def __init__(self):
        self.events = []

    async def move(self, x, y):
        self.events.append(("move", x, y))

    async def down(self):
        self.events.append(("down",))

    async def up(self):
        self.events.append(("up",))


def test_D52x_cancelled_drag_still_releases():
    path = D.drag_path((10.0, 20.0), (200.0, 120.0), random.Random(3))
    mouse, n = _Mouse(), []

    async def sleep(seconds):
        n.append(seconds)
        if len(n) == 3:
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(D.drag(mouse, path, random.Random(3), sleep=sleep))
    assert mouse.events[-1] == ("up",)


def test_D66x_one_piece_outlines_puzzle():
    png, sources, targets = S.scene(["vee"], ["bar", "vee"])
    expected = [[list(sources[0]), list(targets[1])]]
    stub = DragVision()
    token, (drags, submits, refreshes) = asyncio.run(_run(
        _drag_dom("Drag the shape to its matching outline", png, expected),
        lambda page: _solve_drags(page, stub)))
    assert token == TOKEN and len(drags) == 1 and refreshes == 0


def test_D75x_unsettled_canvas_is_refreshed_not_reread():
    png, sources, targets = S.scene(["vee", "hook"], ["bar", "hook", "blob", "vee"])
    stub = DragVision()
    solver = _solver(stub)

    async def no_shot(locator, check_loading):
        return None

    solver._settled_shot = no_shot

    async def go(page):
        solver._page = page
        return await solver._answer(page, {"kind": "drag", "prompt": OUTLINES})

    assert asyncio.run(_run(_drag_dom(OUTLINES, png, []), go)) is False


def test_D91x_summary_counts_drags_without_coordinates():
    from workers.classifiers.vision_llm import _answer_summary
    s = _answer_summary({"drags": [{"from": {"x": 111, "y": 222}, "to": {"x": 333, "y": 444}}]})
    assert s == "1 drag(s)"
