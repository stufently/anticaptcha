"""Pick the hCaptcha arrows that point at the shape, deterministically.

The vision model finds the star and every arrowhead well, but asked directly
which arrows point at the star it is right about one time in three. So the
model only locates, and the choice is geometry: around each arrow point the
light pastel shape is segmented, the deepest convexity defect of its hull is
the notch between the two barbs, and the tip is the hull point farthest from
the middle of those barbs. The arrow points along centroid -> tip; the arrows
whose direction is closest to centroid -> star win.

All coordinates are pixels of the screenshot passed in.
"""
import math
from typing import List, Optional, Sequence, Tuple

import cv2
import numpy as np

CROP_RADIUS = 45          # px around an arrow point that the segmentation sees
MIN_VALUE = 150           # HSV V above this: the light shape (and its white outline)
MAX_SATURATION = 140      # HSV S below this: pastel, not the saturated background
MIN_AREA = 150            # px^2: smaller blobs are noise
MAX_POINT_DISTANCE = 15   # px a point may lie outside its contour
SAME_ARROW_DISTANCE = 10  # px: centroids closer than this are one arrow

Point = Tuple[float, float]


def decode_png(image_png: bytes) -> np.ndarray:
    """BGR array of an encoded image; ValueError when it does not decode."""
    image = cv2.imdecode(np.frombuffer(image_png, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("arrow picker: image does not decode")
    return image


def _shape_mask(image: np.ndarray) -> np.ndarray:
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    mask = ((hsv[:, :, 2] > MIN_VALUE) & (hsv[:, :, 1] < MAX_SATURATION)).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    return cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))


def _contour_at(image: np.ndarray, point: Point) -> Optional[np.ndarray]:
    """Outer contour of the light shape under `point`, in image pixels; None if none."""
    x, y = point
    height, width = image.shape[:2]
    x0, y0 = max(0, int(x - CROP_RADIUS)), max(0, int(y - CROP_RADIUS))
    x1, y1 = min(width, int(x + CROP_RADIUS)), min(height, int(y + CROP_RADIUS))
    if x1 <= x0 or y1 <= y0:
        return None
    contours, _ = cv2.findContours(
        _shape_mask(image[y0:y1, x0:x1]), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE
    )
    best, best_distance = None, math.inf
    for contour in contours:
        if cv2.contourArea(contour) < MIN_AREA:
            continue
        # pointPolygonTest is positive inside: distance outside is its negation
        distance = -cv2.pointPolygonTest(contour, (float(x - x0), float(y - y0)), True)
        if distance < best_distance:
            best, best_distance = contour, distance
    if best is None or best_distance > MAX_POINT_DISTANCE:
        return None
    return best + np.array([[x0, y0]])


def arrow_at(image: np.ndarray, point: Point) -> Optional[Tuple[Point, Point]]:
    """(centroid, tip) of the arrowhead under `point`; None when there is none."""
    contour = _contour_at(image, point)
    if contour is None:
        return None
    moments = cv2.moments(contour)
    if not moments["m00"]:
        return None
    centroid = (moments["m10"] / moments["m00"], moments["m01"] / moments["m00"])
    try:
        hull = cv2.convexHull(contour, returnPoints=False)
        defects = cv2.convexityDefects(contour, hull) if len(hull) > 3 else None
    except cv2.error:
        return None  # a self-intersecting contour has no usable hull
    if defects is None or not len(defects):
        return None
    start, end, _, _ = max(defects.reshape(-1, 4), key=lambda defect: defect[3])
    # The deepest defect is the notch, flanked by the two barbs (start, end).
    # The tip is the hull point farthest from the middle of the barbs; the one
    # farthest from the notch itself is wrong (6 of 16 on real screenshots).
    barbs = (contour[start][0].astype(float) + contour[end][0].astype(float)) / 2
    hull_points = contour[hull.reshape(-1)][:, 0].astype(float)
    tip = hull_points[np.argmax(np.hypot(hull_points[:, 0] - barbs[0], hull_points[:, 1] - barbs[1]))]
    return centroid, (float(tip[0]), float(tip[1]))


def _angle_off(centroid: Point, tip: Point, star: Point) -> float:
    """Degrees between centroid -> tip and centroid -> star, 0..180."""
    pointing = math.atan2(tip[1] - centroid[1], tip[0] - centroid[0])
    wanted = math.atan2(star[1] - centroid[1], star[0] - centroid[0])
    return abs((math.degrees(pointing - wanted) + 180) % 360 - 180)


def pick_arrows(image_png: bytes, star: Point, arrows: Sequence[Point], k: int) -> List[Tuple[int, int]]:
    """Centroids of the (at most) k arrows that point at `star` most exactly.

    An arrow point without a light shape under it, or a shape without a
    convexity defect, is skipped; fewer than k found -> fewer returned.
    """
    image = decode_png(image_png)
    scored = []
    for point in arrows:
        found = arrow_at(image, point)
        if found is None:
            continue
        centroid, tip = found
        scored.append((_angle_off(centroid, tip, star), centroid))
    scored.sort(key=lambda item: item[0])
    picked: List[Point] = []
    for _, centroid in scored:
        # the model may name one arrow twice
        if all(math.hypot(centroid[0] - p[0], centroid[1] - p[1]) >= SAME_ARROW_DISTANCE for p in picked):
            picked.append(centroid)
    return [(round(x), round(y)) for x, y in picked[:max(0, k)]]
