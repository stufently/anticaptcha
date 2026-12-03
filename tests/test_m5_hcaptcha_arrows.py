"""M5: the deterministic arrow picker on synthetic scenes (no network, no model).

The scenes copy what the real canvas challenge looks like, not what would be
convenient for the algorithm: a dark, noisy background, pastel arrowheads (a
triangle with a notch at the back) with a white outline, and a pastel star.
The thresholds in `hcaptcha_arrows` come from real screenshots and are not
tuned here.
"""
import io
import math

import numpy as np
from PIL import Image, ImageDraw

from workers.solvers.hcaptcha_arrows import arrow_at, decode_png, pick_arrows

SIZE = (500, 470)
BACKGROUND = (70, 45, 70)
ARROW_FILL = (225, 190, 215)
STAR_FILL = (200, 220, 150)
OUTLINE = (255, 255, 255)
STAR = (250, 300)
# arrowhead outline in arrow units: tip, lower barb, notch, upper barb
ARROW_SHAPE = [(1.0, 0.0), (-0.7, 0.7), (-0.25, 0.0), (-0.7, -0.7)]
ARROW_SCALE = 28


def arrow_polygon(cx, cy, angle):
    cos, sin = math.cos(angle), math.sin(angle)
    return [
        (cx + ARROW_SCALE * (x * cos - y * sin), cy + ARROW_SCALE * (x * sin + y * cos))
        for x, y in ARROW_SHAPE
    ]


def towards(point, target, offset_deg=0.0):
    """Angle from `point` at `target`, turned by `offset_deg`."""
    return math.atan2(target[1] - point[1], target[0] - point[0]) + math.radians(offset_deg)


def draw_scene(arrows, star=STAR, seed=0):
    """PNG of the field: `arrows` are (x, y, angle) anchors; the star at `star`."""
    noise = np.random.RandomState(seed).randint(-15, 15, (SIZE[1], SIZE[0], 3))
    pixels = np.clip(np.array(BACKGROUND, dtype=int) + noise, 0, 255).astype("uint8")
    image = Image.fromarray(pixels, "RGB")
    draw = ImageDraw.Draw(image)
    for x, y, angle in arrows:
        draw.polygon(arrow_polygon(x, y, angle), fill=ARROW_FILL, outline=OUTLINE, width=2)
    if star is not None:
        sx, sy = star
        points = []
        for k in range(10):
            radius = 22 if k % 2 == 0 else 9
            phi = math.pi / 2 + k * math.pi / 5
            points.append((sx + radius * math.cos(phi), sy - radius * math.sin(phi)))
        draw.polygon(points, fill=STAR_FILL, outline=OUTLINE)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


# Seven arrows around the star; only #0 and #3 point at it. The others are
# turned by 90-180 degrees, the way the real distractors are.
SPOTS = [(100, 200), (400, 200), (120, 400), (380, 410), (250, 170), (60, 320), (440, 320)]
OFFSETS = [0, 90, 135, 0, 180, -90, 135]


def seven_arrows(spots=SPOTS, offsets=OFFSETS, star=STAR):
    return [(x, y, towards((x, y), star, off)) for (x, y), off in zip(spots, offsets)]


def near(point, target, tolerance=10):
    return math.hypot(point[0] - target[0], point[1] - target[1]) <= tolerance


def test_H01_picks_two_pointing_at_star():
    png = draw_scene(seven_arrows())
    picked = pick_arrows(png, STAR, SPOTS, 2)
    assert len(picked) == 2, picked
    for want in (SPOTS[0], SPOTS[3]):
        assert sum(near(p, want) for p in picked) == 1, (want, picked)


def test_H02_tip_is_opposite_the_notch():
    center = (250, 235)
    for step in range(8):
        angle = math.radians(45 * step)
        image = decode_png(draw_scene([(center[0], center[1], angle)], star=None, seed=step))
        found = arrow_at(image, center)
        assert found is not None, f"no arrow found at {45 * step} deg"
        (cx, cy), (tx, ty) = found
        got = math.degrees(math.atan2(ty - cy, tx - cx))
        off = abs((got - 45 * step + 180) % 360 - 180)
        assert off <= 15, f"drawn {45 * step} deg, tip says {got:.1f} deg"


def test_H03_point_off_shape_skipped():
    spots = [(100, 200), (400, 200), (380, 410)]
    empty = (60, 60)  # dark background only, far from every shape
    png = draw_scene(seven_arrows(spots, [0, 90, 180]))
    picked = pick_arrows(png, STAR, [spots[0], empty, spots[1], spots[2]], 4)
    assert len(picked) == 3, picked
    assert not any(near(p, empty, 40) for p in picked), picked
    for want in spots:
        assert sum(near(p, want) for p in picked) == 1, (want, picked)
    # the arrow that points at the star still ranks first
    assert near(picked[0], spots[0]), picked


def test_H04_fewer_than_k():
    spot = (120, 200)
    png = draw_scene([(spot[0], spot[1], towards(spot, STAR))])
    picked = pick_arrows(png, STAR, [spot], 2)
    assert len(picked) == 1, picked
    assert near(picked[0], spot), picked


# --- mutation-run follow-ups: each test pins one rule of the algorithm ------

# A real arrowhead is not symmetric: one barb runs further back. Then the hull
# point farthest from the notch is the long barb, and only the rule "farthest
# from the middle of the barbs" still finds the tip.
ASYMMETRIC_SHAPE = [(1.0, 0.0), (-0.7, 0.7), (-0.1, 0.0), (-1.4, -1.0)]


def _blank():
    noise = np.random.RandomState(3).randint(-15, 15, (SIZE[1], SIZE[0], 3))
    return Image.fromarray(np.clip(np.array(BACKGROUND, dtype=int) + noise, 0, 255).astype("uint8"), "RGB")


def _png(image):
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _shape(cx, cy, angle, shape, scale):
    cos, sin = math.cos(angle), math.sin(angle)
    return [(cx + scale * (x * cos - y * sin), cy + scale * (x * sin + y * cos)) for x, y in shape]


def test_H18_tip_of_asymmetric_arrow():
    center = (250, 235)
    for step in range(8):
        drawn = 45 * step + 10
        image = _blank()
        ImageDraw.Draw(image).polygon(
            _shape(*center, math.radians(drawn), ASYMMETRIC_SHAPE, 22),
            fill=ARROW_FILL, outline=OUTLINE, width=2,
        )
        found = arrow_at(decode_png(_png(image)), center)
        assert found is not None, drawn
        (cx, cy), (tx, ty) = found
        got = math.degrees(math.atan2(ty - cy, tx - cx))
        assert abs((got - drawn + 180) % 360 - 180) <= 20, f"drawn {drawn} deg, tip says {got:.1f}"


def test_H19_arrow_named_twice_counts_once():
    spots = [(100, 200), (380, 410), (400, 200)]
    png = draw_scene(seven_arrows(spots, [0, 20, 135]))
    # the model named the best arrow twice, 4 px apart
    named = [spots[0], (spots[0][0] + 4, spots[0][1] + 3), spots[1], spots[2]]
    picked = pick_arrows(png, STAR, named, 2)
    assert len(picked) == 2, picked
    assert sum(near(p, spots[0]) for p in picked) == 1, picked
    assert sum(near(p, spots[1]) for p in picked) == 1, picked


def test_H20_point_beside_arrow_skipped():
    center = (250, 235)
    png = draw_scene([(center[0], center[1], 0.0)], star=None)
    image = decode_png(png)
    beside = (center[0] + 5, center[1] + 38)  # ~28 px off the shape, inside the crop
    assert arrow_at(image, center) is not None  # the arrow itself is found
    assert arrow_at(image, beside) is None
    assert pick_arrows(png, STAR, [beside], 1) == []


def test_H21_small_flecks_skipped():
    image = _blank()
    draw = ImageDraw.Draw(image)
    fleck = (250, 235)
    # a notched fleck of ~50 px^2: arrow-shaped, but below MIN_AREA
    draw.polygon(_shape(*fleck, 0.3, ARROW_SHAPE, 8), fill=ARROW_FILL, outline=OUTLINE, width=1)
    specks = (120, 120)
    for dx, dy in [(0, 0), (8, 3), (-6, 7), (4, -9), (-9, -4)]:
        draw.rectangle((specks[0] + dx, specks[1] + dy, specks[0] + dx + 4, specks[1] + dy + 4),
                       fill=(240, 230, 235))
    png = _png(image)
    assert arrow_at(decode_png(png), fleck) is None
    assert arrow_at(decode_png(png), specks) is None
    assert pick_arrows(png, STAR, [fleck, specks], 2) == []


def test_H22_convex_blob_is_not_an_arrow():
    image = Image.open(io.BytesIO(draw_scene([(100, 200, towards((100, 200), STAR))]))).convert("RGB")
    # a pastel square: a light shape with no notch at all
    ImageDraw.Draw(image).rectangle((360, 180, 400, 220), fill=ARROW_FILL, outline=OUTLINE, width=2)
    png = _png(image)
    assert arrow_at(decode_png(png), (380, 200)) is None
    picked = pick_arrows(png, STAR, [(380, 200), (100, 200)], 2)
    assert len(picked) == 1 and near(picked[0], (100, 200)), picked
