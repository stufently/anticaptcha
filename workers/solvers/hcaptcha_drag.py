"""hCaptcha drag puzzles: what goes where, and a human-like drag.

The whole puzzle is one canvas (live DOM 2026-12-03): no element is dragged,
the page reads mouse down / move / up on the canvas and moves the piece drawn
under the pointer. "Drag the TWO shapes to their matching outlines" shows, on
a colourful field, several light outlines of hexagon clusters and, on a grey
panel to the right, the pieces (dark or silver), each on a light card. A piece fits the
outline of the same silhouette at the same scale and orientation, so the
match is plain geometry: fill each outline, lay it over each piece centroid
on centroid and take the overlap (IoU). The model is not needed for it.

All coordinates are pixels of the screenshot passed in.
"""
import asyncio
import itertools
import math
import random
from typing import Awaitable, Callable, List, NamedTuple, Sequence, Tuple

import cv2
import numpy as np

from workers.solvers.hcaptcha_arrows import decode_png

Point = Tuple[float, float]

HEADER_SHARE = 0.27       # top of the canvas that holds the task text
EDGE = 12                 # px of frame around the field
PANEL_MAX_SATURATION = 30 # mean HSV S of a column of the grey piece panel
CARD_MIN_VALUE = 160      # the light card a piece lies on
CARD_MAX_SATURATION = 25
CARD_MIN_AREA = 2500
CARD_SOLID = 9            # px square a card fills everywhere off its piece
CARD_MIN_FILL = 0.3       # card pixels / card bounding box (a piece covers the rest)
CARD_RIM = 3              # px of card edge left out of the piece search
PIECE_CONTRAST = 20       # HSV V a piece pixel differs from the card's grey by
PIECE_MAX_SATURATION = 45 # a piece is grey; the navy "Move" label is not
LABEL_MAX_VALUE = 120
LABEL_MARGIN = 3
PIECE_MIN_AREA = 600
PIECE_MIN_CELL = 60       # px: a smaller blob on a card is a corner or a speck
EDGE_LOW, EDGE_HIGH = 40, 120   # Canny thresholds for the drawn edges of piece cells
EDGE_GREY = 2             # px of grey an edge pixel needs on every side
PIECE_CLOSE = 7           # px kernel that joins the cells of one piece
LINE_TOPHAT = 35          # outline strokes: brighter than their surroundings by this
LINE_MIN_VALUE = 140
LINE_MAX_SATURATION = 90
LINE_MIN_AREA = 120
OUTLINE_MIN_AREA = 800    # filled outline
MATCH_WINDOW = 80         # px around a centroid that the overlap compares
MAX_AREA_RATIO = 1.5      # a piece and its outline differ in area by less than this
MIN_IOU = 0.8             # a fit below this is no fit
MIN_MARGIN = 0.1          # best fit of a piece over its runner-up
MAX_OUTLINES = 10         # more is noise read as outlines, not a puzzle (4 seen live)


class Shape(NamedTuple):
    centroid: Point
    mask: np.ndarray       # uint8 0/1, the size of the image


def _components(mask: np.ndarray, min_area: int):
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), 8)
    return [((labels == i).astype(np.uint8), stats[i]) for i in range(1, count)
            if stats[i][cv2.CC_STAT_AREA] >= min_area]


def _filled(mask: np.ndarray) -> np.ndarray:
    contours, _ = cv2.findContours(mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    out = np.zeros(mask.shape, np.uint8)
    cv2.drawContours(out, contours, -1, 1, -1)
    return out


def _shape(mask: np.ndarray) -> Shape:
    ys, xs = np.nonzero(mask)
    return Shape((float(xs.mean()), float(ys.mean())), mask)


def _field(shape) -> np.ndarray:
    height, width = shape[:2]
    field = np.zeros((height, width), bool)
    field[int(height * HEADER_SHARE):height - EDGE, EDGE:width - EDGE] = True
    return field


def panel_split(image: np.ndarray) -> int:
    """x where the grey piece panel starts: columns from there to the right
    edge are grey (low mean saturation); the image width when there is none."""
    height, width = image.shape[:2]
    saturation = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)[int(height * HEADER_SHARE):height - EDGE, :, 1]
    grey = saturation.mean(axis=0) < PANEL_MAX_SATURATION
    split = width
    for x in range(width - EDGE - 1, width // 3, -1):
        if not grey[x]:
            break
        split = x
    return split


def find_pieces(image: np.ndarray, split: int) -> List[Shape]:
    """The pieces right of `split`, each on a light card. A piece is dark or
    silver: whatever on the card differs from the card's own grey."""
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV).astype(int)
    saturation, value = hsv[:, :, 1], hsv[:, :, 2]
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    field = _field(image.shape)
    field[:, :split] = False
    card_pixels = (value > CARD_MIN_VALUE) & (saturation < CARD_MAX_SATURATION) & field
    # a card is solid; a light patch of the panel's texture next to it is not
    # and must not stretch the card's box
    solid = cv2.morphologyEx(card_pixels.astype(np.uint8), cv2.MORPH_OPEN,
                             np.ones((CARD_SOLID, CARD_SOLID), np.uint8)).astype(bool)
    pieces = []
    for mask, _ in _components(card_pixels, CARD_MIN_AREA):
        core = mask.astype(bool) & solid
        if core.sum() < CARD_MIN_AREA // 2:
            continue
        ys, xs = np.nonzero(core)
        x, y, w, h = xs.min(), ys.min(), xs.max() - xs.min() + 1, ys.max() - ys.min() + 1
        if core.sum() / float(w * h) < CARD_MIN_FILL:
            continue
        # the card's box, its rim off: the panel shows through the rounded
        # corners, and a piece may reach the card's edge (no hole to fill)
        card = np.zeros(field.shape, bool)
        card[y + CARD_RIM:y + h - CARD_RIM, x + CARD_RIM:x + w - CARD_RIM] = True
        # the navy "Move" label sits on the card's top edge: it and its
        # white text are kept out of the piece
        label = _filled((saturation >= PIECE_MAX_SATURATION) & (value < LABEL_MAX_VALUE) & card)
        card &= ~cv2.dilate(label, np.ones((2 * LABEL_MARGIN + 1,) * 2, np.uint8)).astype(bool)
        grey = float(np.median(value[card & card_pixels]))
        grey_pixels = saturation < PIECE_MAX_SATURATION
        piece = (np.abs(value - grey) > PIECE_CONTRAST) & grey_pixels & card
        piece = cv2.morphologyEx(piece.astype(np.uint8), cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        # a silver cell may shade through the card's grey: its drawn edges
        # close it, and the fill below makes it solid. Only edges with grey
        # all around count: the rim of a coloured mark on the card is no cell.
        grey_around = cv2.erode(grey_pixels.astype(np.uint8),
                                np.ones((2 * EDGE_GREY + 1,) * 2, np.uint8)).astype(bool)
        edges = cv2.Canny(gray, EDGE_LOW, EDGE_HIGH).astype(bool) & card & grey_around
        piece |= cv2.dilate(edges.astype(np.uint8), np.ones((3, 3), np.uint8))
        # the cells of a piece are drawn apart by a thin seam of card grey
        piece = cv2.morphologyEx(piece, cv2.MORPH_CLOSE,
                                 cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (PIECE_CLOSE,) * 2))
        cells = [mask for mask, _ in _components(piece, PIECE_MIN_CELL)]
        if not cells:
            continue
        union = _filled(np.bitwise_or.reduce(cells))
        if union.sum() >= PIECE_MIN_AREA:
            pieces.append(_shape(union))
    return pieces


def find_outlines(image: np.ndarray, split: int) -> List[Shape]:
    """The light outlines left of `split`, each filled to a silhouette."""
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV).astype(int)
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    tophat = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, np.ones((9, 9), np.uint8)).astype(int)
    field = _field(image.shape)
    field[:, max(0, split - 3):] = False
    lines = (tophat > LINE_TOPHAT) & (hsv[:, :, 2] > LINE_MIN_VALUE) & (hsv[:, :, 1] < LINE_MAX_SATURATION) & field
    lines = cv2.morphologyEx(lines.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    shapes = []
    for mask, _ in _components(lines, LINE_MIN_AREA):
        filled = _filled(mask)
        if filled.sum() >= OUTLINE_MIN_AREA:
            shapes.append(_shape(filled))
    return shapes


def _window(shape: Shape, scale: float = 1.0) -> np.ndarray:
    """The shape's mask, scaled by `scale` about its centroid, in a
    2*MATCH_WINDOW square centred on the centroid."""
    side = 2 * MATCH_WINDOW
    ys, xs = np.nonzero(shape.mask)
    x0, y0 = xs.min(), ys.min()
    crop = shape.mask[y0:ys.max() + 1, x0:xs.max() + 1]
    size = (max(1, round(crop.shape[1] * scale)), max(1, round(crop.shape[0] * scale)))
    crop = cv2.resize(crop, size, interpolation=cv2.INTER_NEAREST)
    cx = (shape.centroid[0] - x0) * scale
    cy = (shape.centroid[1] - y0) * scale
    out = np.zeros((side, side), np.uint8)
    left, top = int(round(MATCH_WINDOW - cx)), int(round(MATCH_WINDOW - cy))
    a0, b0 = max(0, -top), max(0, -left)
    a1, b1 = min(crop.shape[0], side - top), min(crop.shape[1], side - left)
    if a1 > a0 and b1 > b0:
        out[top + a0:top + a1, left + b0:left + b1] = crop[a0:a1, b0:b1]
    return out


def overlap(a: Shape, b: Shape) -> float:
    """IoU of two silhouettes laid centroid on centroid, `b` scaled to the
    area of `a` (a filled outline is the stroke's half width larger than the
    piece it takes, a piece's bevel adds its own rim); 0 when the areas
    differ by more than MAX_AREA_RATIO."""
    area_a, area_b = float(a.mask.sum()), float(b.mask.sum())
    if not area_a or not area_b or max(area_a, area_b) / min(area_a, area_b) > MAX_AREA_RATIO:
        return 0.0
    wa, wb = _window(a), _window(b, math.sqrt(area_a / area_b))
    union = int((wa | wb).sum())
    return float((wa & wb).sum()) / union if union else 0.0


def match_shapes(image_png: bytes, count: int) -> List[Tuple[Point, Point]]:
    """(piece centroid, outline centroid) for `count` pieces; [] when the
    picture is not read with confidence: not exactly `count` pieces, fewer
    outlines, a fit below MIN_IOU or one not MIN_MARGIN ahead of the piece's
    runner-up outline, or more than MAX_OUTLINES outlines."""
    image = decode_png(image_png)
    split = panel_split(image)
    pieces = find_pieces(image, split)
    outlines = find_outlines(image, split)
    if count < 1 or len(pieces) != count or not count <= len(outlines) <= MAX_OUTLINES:
        return []
    scores = [[overlap(p, o) for o in outlines] for p in pieces]
    best = max(itertools.permutations(range(len(outlines)), count),
               key=lambda pick: sum(scores[i][j] for i, j in enumerate(pick)))
    pairs = []
    for i, j in enumerate(best):
        others = [s for k, s in enumerate(scores[i]) if k != j]
        runner_up = max(others) if others else 0.0
        if scores[i][j] < MIN_IOU or scores[i][j] - runner_up < MIN_MARGIN:
            return []
        pairs.append((pieces[i].centroid, outlines[j].centroid))
    return pairs


# --- the drag itself -----------------------------------------------------------

DRAG_STEPS = (18, 30)          # mouse moves between press and release
STEP_PAUSE = (0.008, 0.025)    # s between two moves
PRESS_PAUSE = (0.08, 0.2)      # s held still after the press and before the release
CURVE = 0.12                   # max sideways bow of the path, share of its length
JITTER = 1.0                   # px of noise on the inner points
RELEASE_TIMEOUT = 2            # s for the release after a drag cut short


def drag_path(start: Point, end: Point, rng: random.Random) -> List[Point]:
    """Points from `start` to `end` (both included): eased in and out, bowed
    a little to one side, with a pixel of noise on the inner points."""
    steps = rng.randint(*DRAG_STEPS)
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    normal = (-dy / length, dx / length) if length else (0.0, 0.0)
    bow = rng.uniform(-CURVE, CURVE) * length
    path = []
    for i in range(steps + 1):
        t = i / steps
        eased = t * t * (3 - 2 * t)
        side = bow * 4 * t * (1 - t)
        x = start[0] + dx * eased + normal[0] * side
        y = start[1] + dy * eased + normal[1] * side
        if 0 < i < steps:
            x += rng.uniform(-JITTER, JITTER)
            y += rng.uniform(-JITTER, JITTER)
        path.append((x, y))
    path[0], path[-1] = start, end
    return path


async def drag(mouse, path: Sequence[Point], rng: random.Random,
               sleep: Callable[[float], Awaitable] = asyncio.sleep) -> None:
    """Press at the first point, move through the rest, release at the last.
    A drag cut short (cancelled, a move failing) still releases the button:
    a button left down would turn the next click into a drag."""
    await mouse.move(*path[0])
    await mouse.down()
    released = False
    try:
        await sleep(rng.uniform(*PRESS_PAUSE))
        for point in path[1:]:
            await mouse.move(*point)
            await sleep(rng.uniform(*STEP_PAUSE))
        await sleep(rng.uniform(*PRESS_PAUSE))
        await mouse.up()
        released = True
    finally:
        if not released:
            try:
                await asyncio.wait_for(mouse.up(), RELEASE_TIMEOUT)
            except Exception:
                pass


def outlines_task(prompt: str) -> bool:
    """The "shapes to their matching outlines" task, the one CV answers."""
    lowered = (prompt or "").lower()
    return "outline" in lowered and "shape" in lowered


def to_page(point: Point, box: dict, shot_size: Tuple[int, int]) -> Point:
    """A screenshot pixel as a page point inside the canvas box, clamped to it."""
    x = point[0] * box["width"] / shot_size[0]
    y = point[1] * box["height"] / shot_size[1]
    x = min(max(x, 0), box["width"] - 1)
    y = min(max(y, 0), box["height"] - 1)
    return (box["x"] + x, box["y"] + y)
