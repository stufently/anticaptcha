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
