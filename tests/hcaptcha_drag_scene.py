"""A synthetic "Drag the TWO shapes to their matching outlines" canvas.

Drawn like the live one (2026-12-03, 500x470 CSS px): a teal header with the
task, a colourful field on the left holding light hexagon outlines, a grey
panel on the right holding the dark pieces, each on a light card under a navy
"Move" label. Pieces and outlines are clusters of flat-top hexagons given in
axial coordinates.
"""
import math

import cv2
import numpy as np

W, H = 500, 470
FIELD = (10, 130, 490, 460)       # x0, y0, x1, y1
SPLIT = 330                       # the panel starts here
HEX = 12                          # hexagon radius, px

# polyhexes, axial (q, r); all distinct in silhouette
SHAPES = {
    "bar": [(0, 0), (1, 0), (2, 0), (3, 0), (4, 0), (5, 0)],
    "vee": [(0, 0), (1, 0), (2, 0), (2, -1), (2, -2), (0, 1), (0, 2)],
    "blob": [(0, 0), (1, 0), (0, 1), (1, -1), (-1, 1), (-1, 0), (0, -1)],
    "hook": [(0, 0), (0, 1), (0, 2), (1, 2), (2, 1), (3, 0), (3, -1)],
    "zig": [(0, 0), (1, 0), (1, 1), (2, 1), (2, 2), (3, 2)],
}


def hex_centres(cells, origin):
    """Pixel centres of the cells, shifted so their mean lies at `origin`."""
    points = [(HEX * 1.5 * q, HEX * math.sqrt(3) * (r + q / 2)) for q, r in cells]
    mx = sum(p[0] for p in points) / len(points)
    my = sum(p[1] for p in points) / len(points)
    return [(x - mx + origin[0], y - my + origin[1]) for x, y in points]


def hexagon(centre, radius=HEX):
    return np.array([(centre[0] + radius * math.cos(math.radians(60 * k)),
                      centre[1] + radius * math.sin(math.radians(60 * k))) for k in range(6)],
                    dtype=np.float32)


def _poly(image, centre, radius, colour, thickness):
    pts = np.round(hexagon(centre, radius) * 16).astype(np.int32)
    if thickness < 0:
        cv2.fillPoly(image, [pts], colour, cv2.LINE_AA, shift=4)
    else:
        cv2.polylines(image, [pts], True, colour, thickness, cv2.LINE_AA, shift=4)


def background(seed=0):
    rng = np.random.default_rng(seed)
    image = np.zeros((H, W, 3), np.uint8)
    image[:] = (235, 235, 235)
    image[:108] = (140, 130, 0)                       # teal header (BGR)
    x0, y0, x1, y1 = FIELD
    ys, xs = np.mgrid[y0:y1, x0:SPLIT]
    hue = ((xs * 0.5 + ys * 0.3 + rng.integers(0, 180)) % 180).astype(np.uint8)
    hsv = np.dstack([hue, np.full_like(hue, 170), np.full_like(hue, 150)])
    image[y0:y1, x0:SPLIT] = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
    panel = 128 + rng.integers(-6, 7, size=(y1 - y0, x1 - SPLIT, 1))
    image[y0:y1, SPLIT:x1] = np.repeat(panel, 3, axis=2).astype(np.uint8)
    return image


def draw_outline(image, cells, origin):
    for centre in hex_centres(cells, origin):
        _poly(image, centre, HEX - 1, (235, 240, 240), 2)


def draw_card(image, cells, card, shade=50):
    """A light card (x, y, w, h) with the piece at its centre and a navy label
    on its top edge; returns the piece centroid."""
    x, y, w, h = card
    image[y:y + h, x:x + w] = (188, 188, 190)
    origin = (x + w / 2, y + h / 2 + 5)
    for centre in hex_centres(cells, origin):
        _poly(image, centre, HEX - 1, (shade, shade, shade + 4), -1)
    cv2.rectangle(image, (x + w // 2 - 30, y - 9), (x + w // 2 + 30, y + 9), (60, 40, 35), -1)
    cv2.putText(image, "Move", (x + w // 2 - 16, y + 5), cv2.FONT_HERSHEY_SIMPLEX, 0.4,
                (255, 255, 255), 1, cv2.LINE_AA)
    return origin


CARDS = [(360, 145, 120, 115), (360, 300, 120, 115)]
SLOTS = [(110, 200), (250, 230), (90, 340), (240, 380), (170, 300)]


def scene(pieces, outlines, seed=0, shades=(50, 50)):
    """PNG bytes of a scene, the piece centroids and the outline centroids.

    `pieces` are shape names drawn on CARDS, `outlines` shape names drawn at
    SLOTS in order."""
    image = background(seed)
    targets = []
    for name, slot in zip(outlines, SLOTS):
        draw_outline(image, SHAPES[name], slot)
        targets.append(slot)
    sources = [draw_card(image, SHAPES[name], card, shade)
               for name, card, shade in zip(pieces, CARDS, shades)]
    ok, png = cv2.imencode(".png", image)
    assert ok
    return png.tobytes(), sources, targets
