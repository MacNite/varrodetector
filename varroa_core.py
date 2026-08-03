"""Headless detection core shared by the browser interface.

The algorithms here follow the desktop application (``varroa_mite_gui.py``):
image conversion, green-string detection, YOLO inference and the filter
priority that decides which boxes are counted. They live in a separate module
so the web backend can run without Tk, an X server or any display at all --
``varroa_mite_gui.py`` imports customtkinter at module level and therefore
cannot be imported headlessly.

Keeping the desktop application untouched is deliberate: it is the original,
released program and nothing in the container should be able to break it.

Two parts of the pipeline are deliberately *not* a straight copy, because the
container runs on hardware the desktop program never had to cope with:

* **Inference is tiled.** A single 6016 px pass needs several gigabytes of
  RAM, which is what makes the container fall over on a small NAS. The picture
  is scaled exactly as a whole-image pass would scale it and then walked in
  overlapping tiles, so the mites keep the size the model was trained on while
  peak memory stays at one tile. Overlapping duplicates are merged afterwards.
* **Green strings are fitted, not picked.** Instead of trusting the single
  longest Hough segment, the segments are grouped into two orientations and a
  line is fitted through each group. The counting mask is then built from the
  exact geometry at full resolution instead of upscaling a small bitmap.

Both can be switched back or tuned with the ``VD_*`` environment variables
documented in the README.
"""

from __future__ import annotations

import csv
import math
import os
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Sequence

import cv2
import numpy as np
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

register_heif_opener()

ROOT = Path(__file__).resolve().parent
MODEL_PATH = ROOT / "model" / "weights" / "best.pt"

#: Extensions the desktop application accepts.
SUPPORTED_SUFFIXES = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".dng"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


#: Working resolution. The desktop application hard-codes 6016: the picture is
#: scaled so its long side is this many pixels, which is the size the mites had
#: during training. With tiling on it no longer drives peak memory, so it can
#: be raised on a machine that has the time for it.
IMGSZ = _env_int("VD_IMGSZ", 6016)

#: How far a small picture may be enlarged to reach :data:`IMGSZ`. Phone photos
#: of a sticky sheet are often well under 6016 px and the model needs the mites
#: at roughly the size it was trained on, so some enlargement is wanted.
MAX_UPSCALE = _env_float("VD_MAX_UPSCALE", 4.0)

#: Base confidence used for the master detection pass. Everything above this
#: is kept and filtered later, exactly like the desktop "predict 0.1" folder.
BASE_CONFIDENCE = 0.1

#: ``auto`` tiles whenever the working picture is larger than a tile, ``on``
#: always tiles, ``off`` runs the old single whole-image pass.
TILE_MODE = os.environ.get("VD_TILE_MODE", "auto").strip().lower()
TILE_SIZE = _env_int("VD_TILE", 1536)
#: Overlap between neighbouring tiles, in working pixels. It only has to be
#: comfortably wider than a mite so no mite is cut by every tile it appears in.
TILE_OVERLAP = _env_int("VD_TILE_OVERLAP", 192)
#: Tiles handed to the model at once. Higher is faster and needs more memory.
TILE_BATCH = max(1, _env_int("VD_TILE_BATCH", 4))

#: Duplicate merging for boxes coming from different tiles.
MERGE_IOU = _env_float("VD_MERGE_IOU", 0.45)
#: A box this deeply buried inside a stronger one is a duplicate of it.
MERGE_CONTAINMENT = _env_float("VD_MERGE_CONTAINMENT", 0.7)

#: Fraction of a box that has to lie inside the green-string region for the
#: box to count. 1.0 is the desktop behaviour (the whole box must be inside),
#: which drops mites sitting on the string itself.
MASK_COVERAGE = min(1.0, max(0.0, _env_float("VD_MASK_COVERAGE", 0.5)))

#: HSV window for the green strings, as ``H,S,V:H,S,V``. Widen it if the
#: strings on your frames photograph darker or more yellow.
GREEN_RANGE = os.environ.get("VD_GREEN_HSV", "30,25,40:140,255,255")

_MODEL = None
_MODEL_LOCK = threading.Lock()
_DEVICE: str | None = None


def _parse_green_range() -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    try:
        low, high = GREEN_RANGE.split(":")
        lower = tuple(int(part) for part in low.split(","))
        upper = tuple(int(part) for part in high.split(","))
        if len(lower) == 3 and len(upper) == 3:
            return lower, upper  # type: ignore[return-value]
    except ValueError:
        pass
    return (30, 25, 40), (140, 255, 255)


GREEN_LOWER, GREEN_UPPER = _parse_green_range()


def get_device() -> str:
    """Pick the fastest backend that is actually present."""
    global _DEVICE
    if _DEVICE is None:
        _DEVICE = os.environ.get("VD_DEVICE", "").strip()
        if not _DEVICE:
            try:
                import torch

                if torch.cuda.is_available():
                    _DEVICE = "cuda"
                elif getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
                    _DEVICE = "mps"
                else:
                    _DEVICE = "cpu"
            except Exception:  # pragma: no cover - torch missing or broken
                _DEVICE = "cpu"
    return _DEVICE


def get_model():
    """Load the YOLO model once, lazily, on first use."""
    global _MODEL
    with _MODEL_LOCK:
        if _MODEL is None:
            from ultralytics import YOLO

            _MODEL = YOLO(str(MODEL_PATH), verbose=False)
    return _MODEL


def warm_up() -> None:
    """Load the weights and run one tiny inference.

    Doing this while the browser is still showing an empty workspace keeps the
    first real analysis from stalling for many seconds on the model load.
    """
    try:
        model = get_model()
        blank = np.zeros((TILE_SIZE, TILE_SIZE, 3), dtype=np.uint8)
        model(blank, imgsz=TILE_SIZE, conf=0.9, max_det=1, verbose=False, device=get_device())
    except Exception as exc:  # pragma: no cover - depends on the environment
        print(f"Model warm-up skipped: {exc}", flush=True)


# ---------------------------------------------------------------------------
# Image conversion
# ---------------------------------------------------------------------------


def adjust_dynamic_brightness(rgb_image, target_brightness=150):
    """Scale an image so its mean brightness approaches ``target_brightness``."""
    current_brightness = np.mean(rgb_image)
    brightness_factor = target_brightness / current_brightness if current_brightness > 0 else 1
    return np.clip(rgb_image * brightness_factor, 0, 255).astype(np.uint8)


def process_dng(file_path):
    """Process a DNG file and return a BGR image."""
    import rawpy

    try:
        with rawpy.imread(str(file_path)) as raw:
            rgb_image = raw.postprocess(
                gamma=(2.0, 4.5),
                no_auto_bright=False,
                output_bps=16,
                use_camera_wb=True,
                user_sat=0.9,
                highlight_mode=1,
            )
        rgb_image = (rgb_image / 256).astype(np.uint8)
        rgb_image = adjust_dynamic_brightness(rgb_image, target_brightness=150)
        return cv2.cvtColor(rgb_image, cv2.COLOR_RGB2BGR)
    except Exception as exc:  # pragma: no cover - depends on the raw file
        print(f"Error processing DNG file: {exc}")
        return None


def process_heic(filepath):
    """Process a HEIC/HEIF file and return a BGR image."""
    try:
        with Image.open(filepath) as pil_image:
            # Phones record the orientation in EXIF rather than rotating the
            # pixels. Without this a sheet photographed in portrait arrives
            # sideways, and every box the user draws is sideways with it.
            pil_image = ImageOps.exif_transpose(pil_image)
            rgb_image = np.array(pil_image.convert("RGB"))
        rgb_image = adjust_dynamic_brightness(rgb_image, target_brightness=150)
        return cv2.cvtColor(rgb_image, cv2.COLOR_RGB2BGR)
    except Exception as exc:  # pragma: no cover - depends on the source file
        print(f"Error processing HEIC file: {exc}")
        return None


def imread_unicode(path):
    """Read an image even when the path contains non-ASCII characters."""
    data = np.fromfile(str(path), dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


# ---------------------------------------------------------------------------
# Green-string ("g-lined") detection
# ---------------------------------------------------------------------------

#: Long side the picture is reduced to before looking for the strings. Fixed
#: pixels rather than a fixed factor, so the search behaves the same whether
#: the source is a 3 MP phone photo or a 60 MP camera file.
GREEN_WORK_SIZE = _env_int("VD_GREEN_WORK_SIZE", 900)
#: Segments within this many degrees of each other belong to the same string.
GREEN_ANGLE_TOLERANCE = _env_float("VD_GREEN_ANGLE_TOLERANCE", 12.0)
#: How far from a right angle the two strings may cross.
GREEN_PERPENDICULAR_SLACK = _env_float("VD_GREEN_PERPENDICULAR_SLACK", 25.0)
#: How far off a string's line a segment may sit and still belong to it, as a
#: share of the working long side. It has to cover both Canny edges of the
#: string plus a little sag, and stay well below the distance to anything else.
GREEN_COLLINEAR_SLACK = _env_float("VD_GREEN_COLLINEAR_SLACK", 0.03)
#: How many of the longest segments are tried as the seed of a string.
GREEN_SEEDS = _env_int("VD_GREEN_SEEDS", 8)


def _segment_angle(x1: float, y1: float, x2: float, y2: float) -> float:
    """Orientation of a segment in ``[0, 180)`` degrees."""
    return math.degrees(math.atan2(y2 - y1, x2 - x1)) % 180.0


def _angle_delta(first: float, second: float) -> float:
    """Smallest angle between two orientations, in ``[0, 90]`` degrees."""
    delta = abs(first - second) % 180.0
    return min(delta, 180.0 - delta)


def _sample_segment(x1: float, y1: float, x2: float, y2: float, spacing: float = 2.0):
    """Points along a segment, so long segments weigh more in the line fit."""
    length = math.hypot(x2 - x1, y2 - y1)
    steps = max(2, int(length / spacing))
    ts = np.linspace(0.0, 1.0, steps)
    return np.stack([x1 + (x2 - x1) * ts, y1 + (y2 - y1) * ts], axis=1)


def _fit_line(segments) -> tuple[float, float, float, float]:
    """Total-least-squares line through every point of ``segments``."""
    points = np.concatenate([_sample_segment(*segment) for segment in segments]).astype(np.float32)
    vx, vy, x0, y0 = cv2.fitLine(points, cv2.DIST_L2, 0, 0.01, 0.01).ravel()
    return float(vx), float(vy), float(x0), float(y0)


def _segment_line(segment) -> tuple[float, float, float, float]:
    """The infinite line through one segment, as ``(vx, vy, x0, y0)``."""
    x1, y1, x2, y2 = (float(v) for v in segment)
    length = math.hypot(x2 - x1, y2 - y1) or 1.0
    return (x2 - x1) / length, (y2 - y1) / length, x1, y1


def _distance_to_line(points, line) -> np.ndarray:
    """Perpendicular distance from each point to an infinite line."""
    vx, vy, x0, y0 = line
    return np.abs(-vy * (points[:, 0] - x0) + vx * (points[:, 1] - y0))


def _collinear_group(segments, lengths, angles, midpoints, seed: int, allowed, max_distance):
    """The segments that lie on the same straight string as ``segments[seed]``.

    Grouping by orientation alone is not enough: the border of the picture, a
    hive edge or the far side of the frame all produce long segments parallel
    to a string but nowhere near it, and dragging those into the fit tilts the
    resulting line badly. Members must be parallel *and* close to the line.
    """
    seed_angle = angles[seed]
    parallel = allowed & (
        np.array([_angle_delta(angle, seed_angle) for angle in angles]) <= GREEN_ANGLE_TOLERANCE
    )
    if not parallel.any():
        return None

    line = _segment_line(segments[seed])
    members = None
    for _ in range(2):
        close = parallel & (_distance_to_line(midpoints, line) <= max_distance)
        if not close.any():
            return None
        members = close
        line = _fit_line(segments[members])
    return members, float(lengths[members].sum()), line


def _best_string(segments, lengths, angles, midpoints, allowed, max_distance):
    """Pick the string with the most segment length behind it.

    ``segments`` is ordered longest first, so trying a handful of the longest
    allowed segments as seeds and keeping the best-supported group survives a
    picture where the single longest segment is not a string at all.
    """
    best = None
    for seed in np.where(allowed)[0][:GREEN_SEEDS]:
        found = _collinear_group(segments, lengths, angles, midpoints, int(seed), allowed, max_distance)
        if found is not None and (best is None or found[1] > best[1]):
            best = found
    return best


def _polygon_area(polygon: Sequence[Sequence[float]]) -> float:
    if len(polygon) < 3:
        return 0.0
    total = 0.0
    for index in range(len(polygon)):
        x1, y1 = polygon[index - 1]
        x2, y2 = polygon[index]
        total += x1 * y2 - x2 * y1
    return abs(total) / 2.0


def _clip_half_plane(polygon, nx: float, ny: float, c: float):
    """Sutherland-Hodgman: keep the part where ``nx*x + ny*y + c >= 0``."""
    if not polygon:
        return []
    clipped = []
    for index in range(len(polygon)):
        current = polygon[index]
        previous = polygon[index - 1]
        d_current = nx * current[0] + ny * current[1] + c
        d_previous = nx * previous[0] + ny * previous[1] + c
        if (d_current >= 0) != (d_previous >= 0):
            t = d_previous / (d_previous - d_current)
            clipped.append(
                (
                    previous[0] + t * (current[0] - previous[0]),
                    previous[1] + t * (current[1] - previous[1]),
                )
            )
        if d_current >= 0:
            clipped.append(tuple(current))
    return clipped


def _half_plane(line: tuple[float, float, float, float], sign: float):
    """Half-plane coefficients for one side of a fitted line."""
    vx, vy, x0, y0 = line
    nx, ny = -vy * sign, vx * sign
    return nx, ny, -(nx * x0 + ny * y0)


def _line_intersection(first, second):
    vx1, vy1, x1, y1 = first
    vx2, vy2, x2, y2 = second
    denominator = vx1 * vy2 - vy1 * vx2
    if abs(denominator) < 1e-9:
        return None
    t = ((x2 - x1) * vy2 - (y2 - y1) * vx2) / denominator
    return x1 + vx1 * t, y1 + vy1 * t


def _string_lines(img, source_name: str):
    """Fit a line to each of the two green strings, in full-image pixels."""
    height, width = img.shape[:2]
    scale = min(1.0, GREEN_WORK_SIZE / max(height, width))
    if scale < 1.0:
        small = cv2.resize(img, (0, 0), fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    else:
        small = img
    small_h, small_w = small.shape[:2]

    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, GREEN_LOWER, GREEN_UPPER)
    # Open removes speckle, close bridges the gaps where a mite or a shadow
    # sits on the string. Without the close a single string breaks into several
    # short segments and no longer wins the length ranking.
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))

    edges = cv2.Canny(mask, 50, 200, None, 3)
    lines = cv2.HoughLinesP(
        edges,
        1,
        np.pi / 180,
        threshold=30,
        minLineLength=min(small_h, small_w) * 0.15,
        maxLineGap=max(small_h, small_w) * 0.05,
    )
    if lines is None or len(lines) < 2:
        print(f"No green strings detected in {source_name}.")
        return None

    # OpenCV 4 returns shape (N, 1, 4); OpenCV 5 returns (N, 4).
    segments = np.asarray(lines, dtype=np.float32).reshape(-1, 4)
    lengths = np.hypot(segments[:, 2] - segments[:, 0], segments[:, 3] - segments[:, 1])
    order = (-lengths).argsort()
    segments = segments[order]
    lengths = lengths[order]
    angles = np.array([_segment_angle(*segment) for segment in segments])
    midpoints = np.stack(
        [(segments[:, 0] + segments[:, 2]) / 2, (segments[:, 1] + segments[:, 3]) / 2], axis=1
    )
    max_distance = GREEN_COLLINEAR_SLACK * max(small_h, small_w)

    everything = np.ones(len(segments), dtype=bool)
    first = _best_string(segments, lengths, angles, midpoints, everything, max_distance)
    if first is None:
        print(f"No green string found in {source_name}.")
        return None
    in_first, _, line_a = first

    first_angle = math.degrees(math.atan2(line_a[1], line_a[0])) % 180.0
    perpendicular = np.array(
        [_angle_delta(angle, first_angle) >= 90.0 - GREEN_PERPENDICULAR_SLACK for angle in angles]
    )
    second = _best_string(
        segments, lengths, angles, midpoints, ~in_first & perpendicular, max_distance
    )
    if second is None:
        print(f"No second green string found in {source_name}.")
        return None
    in_second, _, line_b = second

    angle_between = _angle_delta(
        first_angle, math.degrees(math.atan2(line_b[1], line_b[0])) % 180.0
    )
    if angle_between < 90.0 - GREEN_PERPENDICULAR_SLACK:
        print(f"Green strings in {source_name} do not cross at a right angle ({angle_between:.0f}°).")
        return None

    crossing = _line_intersection(line_a, line_b)
    if crossing is None:
        print(f"Green strings in {source_name} are parallel.")
        return None
    # A crossing far outside the picture means the two "strings" are edges of
    # something else; cropping to a quadrant would then keep the whole sheet.
    margin_x, margin_y = small_w * 0.15, small_h * 0.15
    if not (-margin_x <= crossing[0] <= small_w + margin_x and -margin_y <= crossing[1] <= small_h + margin_y):
        print(f"Green strings in {source_name} cross outside the picture.")
        return None

    print(
        f"Detected green strings in {source_name}. Crossing angle: {angle_between:.1f}°, "
        f"{int(in_first.sum())} + {int(in_second.sum())} segments."
    )

    # Back to full-image pixels: the direction is scale free, the anchor is not.
    factor = 1.0 / scale
    return (
        (line_a[0], line_a[1], line_a[2] * factor, line_a[3] * factor),
        (line_b[0], line_b[1], line_b[2] * factor, line_b[3] * factor),
    )


def process_green_lines(img, source_name="image"):
    """Detect the two crossing green strings and build the crop mask.

    Returns ``(cropped_image, mask)`` or ``(None, None)`` when no pair of
    roughly perpendicular green lines is found. The mask is a full-resolution
    single-channel image, white where mites are counted.
    """
    height, width = img.shape[:2]
    fitted = _string_lines(img, source_name)
    if fitted is None:
        return None, None
    line_a, line_b = fitted

    rectangle = [(0.0, 0.0), (float(width), 0.0), (float(width), float(height)), (0.0, float(height))]
    best_polygon, best_area = None, 0.0
    for sign_a in (1.0, -1.0):
        for sign_b in (1.0, -1.0):
            polygon = _clip_half_plane(rectangle, *_half_plane(line_a, sign_a))
            polygon = _clip_half_plane(polygon, *_half_plane(line_b, sign_b))
            area = _polygon_area(polygon)
            if area > best_area:
                best_polygon, best_area = polygon, area

    total_area = float(width * height)
    if best_polygon is None or not 0.05 * total_area < best_area < 0.95 * total_area:
        print(f"Green strings in {source_name} do not split the picture usefully.")
        return None, None

    mask = np.zeros((height, width), dtype=np.uint8)
    cv2.fillPoly(mask, [np.round(np.array(best_polygon)).astype(np.int32)], 255)
    return cv2.bitwise_and(img, img, mask=mask), mask


def _mask_to_gray(mask):
    """Accept both the single-channel masks written now and older 3-channel ones."""
    if mask is None:
        return None
    if mask.ndim == 3:
        return mask[:, :, 0]
    return mask


def mask_pass_indices(mask, bboxes, coverage: float | None = None) -> list[int]:
    """Indices of ``bboxes`` that lie inside the white region of ``mask``.

    A box counts when at least ``coverage`` of its area is white. The desktop
    application demands the whole box (``coverage=1.0``); the default here is
    more forgiving so a mite lying across a string is still counted.
    """
    gray = _mask_to_gray(mask)
    if gray is None or not len(bboxes):
        return []

    threshold = MASK_COVERAGE if coverage is None else coverage
    height, width = gray.shape[:2]
    # One integral image answers "how much of this rectangle is white?" for
    # every box with four lookups, instead of slicing the full-size mask once
    # per box -- which matters at up to 2000 boxes per picture.
    integral = cv2.integral((gray >= 128).astype(np.uint8))

    corners = np.asarray([[float(v) for v in bbox[:4]] for bbox in bboxes], dtype=np.float64)
    x1 = np.clip(np.floor(corners[:, 0]), 0, width).astype(np.int64)
    y1 = np.clip(np.floor(corners[:, 1]), 0, height).astype(np.int64)
    x2 = np.clip(np.ceil(corners[:, 2]), 0, width).astype(np.int64)
    y2 = np.clip(np.ceil(corners[:, 3]), 0, height).astype(np.int64)

    areas = (x2 - x1) * (y2 - y1)
    inside = (
        integral[y2, x2].astype(np.int64)
        - integral[y1, x2].astype(np.int64)
        - integral[y2, x1].astype(np.int64)
        + integral[y1, x1].astype(np.int64)
    )
    ratio = np.divide(inside, areas, out=np.zeros(len(areas), dtype=np.float64), where=areas > 0)

    # Centre test as well: a large box can reach the coverage share while its
    # middle -- the mite itself -- sits on the wrong side of a string.
    centre_x = np.clip(((corners[:, 0] + corners[:, 2]) / 2).astype(np.int64), 0, width - 1)
    centre_y = np.clip(((corners[:, 1] + corners[:, 3]) / 2).astype(np.int64), 0, height - 1)
    centre_inside = gray[centre_y, centre_x] >= 128

    passing = (areas > 0) & (ratio >= threshold) & (centre_inside | (ratio >= 0.999))
    return [int(index) for index in np.where(passing)[0]]


def filter_bboxes_by_mask(mask, bboxes):
    """Keep only the boxes that lie inside the white region of ``mask``."""
    keep = set(mask_pass_indices(mask, bboxes))
    return [bbox for index, bbox in enumerate(bboxes) if index in keep]


def point_in_polygon(x, y, polygon):
    """Ray-casting point-in-polygon test, as used by the desktop ROI tool."""
    inside = False
    count = len(polygon)
    if count < 3:
        return False
    j = count - 1
    for i in range(count):
        xi, yi = polygon[i]
        xj, yj = polygon[j]
        if ((yi > y) != (yj > y)) and (x < (xj - xi) * (y - yi) / (yj - yi + 1e-12) + xi):
            inside = not inside
        j = i
    return inside


# ---------------------------------------------------------------------------
# Preprocessing and inference
# ---------------------------------------------------------------------------


@dataclass
class PreparedImage:
    """One source picture converted into the files the viewer works with."""

    rel_path: str  # e.g. "hive-a/sheet1.jpg", always with a .jpg extension
    base_path: Path
    mask_path: Path | None = None
    glined_path: Path | None = None
    width: int = 0
    height: int = 0


def prepare_image(source: Path, rel_name: str, output_root: Path) -> PreparedImage | None:
    """Convert one source picture and run green-string detection on it.

    Mirrors ``ModernVarroaDetectorGUI.process_images`` for a single file:
    writes ``<name>.jpg`` (always), plus ``<name>.mask.png`` and
    ``<name>.g-lined.jpg`` when green strings are found.
    """
    rel_jpg = str(Path(rel_name).with_suffix(".jpg"))
    base_output = output_root / rel_jpg
    base_output.parent.mkdir(parents=True, exist_ok=True)
    mask_output = base_output.parent / f"{base_output.stem}.mask.png"
    glined_output = base_output.parent / f"{base_output.stem}.g-lined.jpg"

    suffix = source.suffix.lower()
    binary_mask = None

    try:
        if suffix == ".dng":
            img = process_dng(source)
        elif suffix in (".heic", ".heif"):
            img = process_heic(source)
        elif suffix == ".png":
            img = imread_unicode(source)
        else:
            img = imread_unicode(source)

        if img is None:
            return None

        if suffix in (".jpg", ".jpeg"):
            # Nothing was decoded or corrected, so keep the original bytes.
            shutil.copyfile(source, base_output)
        else:
            cv2.imwrite(str(base_output), img)

        crop_img, binary_mask = process_green_lines(img, source_name=rel_name)
        if crop_img is not None:
            cv2.imwrite(str(glined_output), crop_img)
        if binary_mask is not None:
            cv2.imwrite(str(mask_output), binary_mask)
    except Exception as exc:
        print(f"Error processing image {rel_name}: {exc}")
        if not base_output.exists():
            return None

    probe = imread_unicode(base_output)
    if probe is None:
        return None
    height, width = probe.shape[:2]

    return PreparedImage(
        rel_path=rel_jpg,
        base_path=base_output,
        mask_path=mask_output if mask_output.exists() else None,
        glined_path=glined_output if glined_output.exists() else None,
        width=width,
        height=height,
    )


def merge_detections(
    boxes: Sequence[Sequence[float]],
    iou_threshold: float = MERGE_IOU,
    containment: float = MERGE_CONTAINMENT,
) -> list[list[float]]:
    """Drop duplicate boxes, keeping the most confident of each cluster.

    Plain IoU is not enough for tiled inference: a mite cut by a tile edge
    produces a small partial box next to a full one, and those two overlap
    poorly. The containment test -- how much of the *smaller* box the larger
    one swallows -- catches exactly that case.
    """
    if len(boxes) <= 1:
        return [list(box) for box in boxes]

    array = np.asarray(boxes, dtype=np.float64)
    x1, y1, x2, y2, scores = (array[:, index] for index in range(5))
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)

    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size:
        current = int(order[0])
        keep.append(current)
        if order.size == 1:
            break
        rest = order[1:]
        inter_w = np.maximum(0.0, np.minimum(x2[current], x2[rest]) - np.maximum(x1[current], x1[rest]))
        inter_h = np.maximum(0.0, np.minimum(y2[current], y2[rest]) - np.maximum(y1[current], y1[rest]))
        intersection = inter_w * inter_h
        union = np.maximum(areas[current] + areas[rest] - intersection, 1e-9)
        smaller = np.maximum(np.minimum(areas[current], areas[rest]), 1e-9)
        overlapping = (intersection / union >= iou_threshold) | (intersection / smaller >= containment)
        order = rest[~overlapping]

    keep.sort(key=lambda index: (y1[index], x1[index]))
    return [
        [int(round(x1[i])), int(round(y1[i])), int(round(x2[i])), int(round(y2[i])), float(scores[i])]
        for i in keep
    ]


def _tile_origins(extent: int, tile: int, overlap: int) -> list[int]:
    """Left (or top) edges of the tiles covering ``extent`` pixels."""
    if extent <= tile:
        return [0]
    stride = max(1, tile - overlap)
    origins = list(range(0, extent - tile + 1, stride))
    if origins[-1] != extent - tile:
        origins.append(extent - tile)
    return origins


def _predict(images, imgsz: int) -> list[list[float]]:
    """Run the model over a list of same-sized BGR arrays."""
    model = get_model()
    results = model(
        images,
        imgsz=imgsz,
        max_det=2000,
        conf=BASE_CONFIDENCE,
        iou=0.5,
        save=False,
        save_txt=False,
        verbose=False,
        device=get_device(),
    )
    per_image = []
    for result in results:
        boxes = []
        for box in result.boxes:
            x1, y1, x2, y2 = box.xyxy[0].tolist()
            boxes.append([x1, y1, x2, y2, float(box.conf)])
        per_image.append(boxes)
    return per_image


def _working_image(img):
    """Scale a picture the way a whole-image pass at :data:`IMGSZ` would."""
    height, width = img.shape[:2]
    scale = min(MAX_UPSCALE, IMGSZ / max(height, width))
    if abs(scale - 1.0) < 1e-3:
        return img, 1.0
    interpolation = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
    resized = cv2.resize(
        img, (max(1, round(width * scale)), max(1, round(height * scale))), interpolation=interpolation
    )
    return resized, scale


def detect(
    image_path: Path,
    progress: Callable[[float], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> list[list[float]]:
    """Run the detector and return ``[x1, y1, x2, y2, confidence]`` pixel boxes.

    ``progress`` is called with a 0..1 fraction as the tiles are worked
    through, and ``cancelled`` is polled between tiles so a long picture can be
    abandoned without waiting for it to finish.
    """
    img = imread_unicode(image_path)
    if img is None:
        return []

    work, scale = _working_image(img)
    work_h, work_w = work.shape[:2]

    tiled = TILE_MODE == "on" or (TILE_MODE == "auto" and max(work_h, work_w) > TILE_SIZE)
    if not tiled:
        boxes = _predict([work], max(work_h, work_w))[0]
        if progress:
            progress(1.0)
    else:
        tile_w = min(TILE_SIZE, work_w)
        tile_h = min(TILE_SIZE, work_h)
        positions = [
            (x, y)
            for y in _tile_origins(work_h, tile_h, TILE_OVERLAP)
            for x in _tile_origins(work_w, tile_w, TILE_OVERLAP)
        ]

        boxes = []
        done = 0
        for start in range(0, len(positions), TILE_BATCH):
            if cancelled and cancelled():
                return []
            chunk = positions[start : start + TILE_BATCH]
            crops = [work[y : y + tile_h, x : x + tile_w] for x, y in chunk]
            for (offset_x, offset_y), found in zip(chunk, _predict(crops, max(tile_w, tile_h))):
                for x1, y1, x2, y2, confidence in found:
                    boxes.append([x1 + offset_x, y1 + offset_y, x2 + offset_x, y2 + offset_y, confidence])
            done += len(chunk)
            if progress:
                progress(done / len(positions))

    if scale != 1.0:
        boxes = [[x1 / scale, y1 / scale, x2 / scale, y2 / scale, conf] for x1, y1, x2, y2, conf in boxes]

    return merge_detections(boxes)


def make_thumbnail(source: Path, destination: Path, width: int = 320) -> None:
    """Write a small sidebar preview of ``source``."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(source) as image:
        image = ImageOps.exif_transpose(image).convert("RGB")
        ratio = width / image.width
        image = image.resize((width, max(1, int(image.height * ratio))), Image.LANCZOS)
        image.save(destination, "JPEG", quality=80)


# ---------------------------------------------------------------------------
# Filtering: the single source of truth for what counts as a detection
# ---------------------------------------------------------------------------


def final_boxes(
    boxes: Sequence[Sequence[float]],
    threshold: float,
    roi: Sequence[Sequence[float]] | None = None,
    mask_indices: Sequence[int] | None = None,
    string_detection: bool = False,
) -> list[list[float]]:
    """Apply the desktop filter priority: ROI, then strings, then threshold.

    ``mask_indices`` is the cached list of box positions that lie inside the
    green-string mask, which is what makes the string filter cheap to reapply
    while the confidence slider moves.
    """
    thresholded = [list(box) for box in boxes if box[4] >= threshold]

    if roi:
        kept = []
        for box in thresholded:
            center_x = (box[0] + box[2]) / 2
            center_y = (box[1] + box[3]) / 2
            if point_in_polygon(center_x, center_y, roi):
                kept.append(box)
        return kept

    if string_detection and mask_indices is not None:
        allowed = set(mask_indices)
        return [list(box) for index, box in enumerate(boxes) if index in allowed and box[4] >= threshold]

    return thresholded


# ---------------------------------------------------------------------------
# Result rendering and export
# ---------------------------------------------------------------------------


def draw_boxes_on_image(image_path: Path, boxes: Iterable[Sequence[float]], destination: Path) -> None:
    """Save a copy of the image with the counted boxes drawn on it."""
    img = imread_unicode(image_path)
    if img is None:
        return
    # A 2 px outline is invisible on a 24 megapixel sheet, which makes the
    # exported picture useless for checking the count by eye.
    thickness = max(2, round(min(img.shape[:2]) / 600))
    for box in boxes:
        x1, y1, x2, y2 = (int(v) for v in box[:4])
        cv2.rectangle(img, (x1, y1), (x2, y2), (0, 0, 255), thickness)
    destination.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(destination), img)


def write_yolo_labels(
    width: int, height: int, boxes: Iterable[Sequence[float]], destination: Path
) -> None:
    """Write boxes as ``class x_center y_center width height confidence``."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", encoding="utf-8") as handle:
        for box in boxes:
            x1, y1, x2, y2 = (float(v) for v in box[:4])
            confidence = float(box[4]) if len(box) > 4 else 1.0
            x_center = ((x1 + x2) / 2) / width
            y_center = ((y1 + y2) / 2) / height
            box_width = abs(x2 - x1) / width
            box_height = abs(y2 - y1) / height
            handle.write(f"0 {x_center} {y_center} {box_width} {box_height} {confidence}\n")


@dataclass
class ImageState:
    """Everything the interface tracks for a single picture."""

    rel_path: str
    width: int = 0
    height: int = 0
    boxes: list[list[float]] = field(default_factory=list)
    threshold: float = BASE_CONFIDENCE
    string_detection: bool = False
    roi: list[list[float]] | None = None
    mask_indices: list[int] | None = None
    has_mask: bool = False
    has_glined: bool = False
    analyzed: bool = False

    def counted_boxes(self) -> list[list[float]]:
        return final_boxes(
            self.boxes,
            self.threshold,
            self.roi,
            self.mask_indices,
            self.string_detection,
        )

    def count(self) -> int:
        return len(self.counted_boxes())


def export_results(
    states: Sequence[ImageState],
    processed_root: Path,
    results_dir: Path,
) -> Path:
    """Write the full results tree, matching the desktop application's layout.

    Produces ``images/``, ``labels/``, ``all_information/``, ``statistics.csv``,
    ``statistics_subfolders.csv``, ``settings.txt`` and ``roi.txt``.
    """
    images_dir = results_dir / "images"
    labels_dir = results_dir / "labels"
    all_info_dir = results_dir / "all_information"
    for directory in (images_dir, labels_dir, all_info_dir):
        directory.mkdir(parents=True, exist_ok=True)

    subfolder_stats: dict[str, dict] = {}
    for state in states:
        subfolder = str(Path(state.rel_path).parent)
        subfolder = "root" if subfolder == "." else subfolder
        bucket = subfolder_stats.setdefault(
            subfolder, {"count": 0, "image_names": [], "thresholds": set()}
        )
        bucket["count"] += state.count()
        bucket["image_names"].append(Path(state.rel_path).name)
        bucket["thresholds"].add(state.threshold)

    total_count = sum(bucket["count"] for bucket in subfolder_stats.values())

    csv_rows = []
    roi_entries = []

    for state in states:
        counted = state.counted_boxes()
        source_image = processed_root / state.rel_path

        draw_boxes_on_image(source_image, counted, images_dir / state.rel_path)
        write_yolo_labels(
            state.width,
            state.height,
            counted,
            labels_dir / Path(state.rel_path).with_suffix(".txt"),
        )
        write_yolo_labels(
            state.width,
            state.height,
            [box for box in state.boxes if box[4] >= BASE_CONFIDENCE],
            all_info_dir / Path(state.rel_path).with_suffix(".txt"),
        )

        if state.roi:
            roi_entries.append((state.rel_path, state.roi))

        subfolder = str(Path(state.rel_path).parent)
        subfolder = "root" if subfolder == "." else subfolder
        csv_rows.append(
            {
                "filename": state.rel_path,
                "threshold": f"{state.threshold:.2f}",
                "varroa_count": len(counted),
                "subfolder_count": subfolder_stats[subfolder]["count"],
                "total_count": total_count,
            }
        )

    with (results_dir / "statistics.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=["filename", "threshold", "varroa_count", "subfolder_count", "total_count"],
            delimiter=";",
        )
        writer.writeheader()
        writer.writerows(csv_rows)

    with (results_dir / "statistics_subfolders.csv").open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "folder_name",
                "num_varroa_mites_folder",
                "threshold",
                "num_images",
                "name_images",
            ],
            delimiter=";",
        )
        writer.writeheader()
        for folder_name, stats in subfolder_stats.items():
            thresholds = sorted(stats["thresholds"])
            threshold_str = f"{thresholds[0]:.2f}" if len(thresholds) == 1 else "Multiple"
            writer.writerow(
                {
                    "folder_name": folder_name,
                    "num_varroa_mites_folder": stats["count"],
                    "threshold": threshold_str,
                    "num_images": len(stats["image_names"]),
                    "name_images": ", ".join(stats["image_names"]),
                }
            )

    with (results_dir / "settings.txt").open("w", encoding="utf-8") as handle:
        for state in states:
            handle.write(f"[{state.rel_path}]\n")
            handle.write(f"confidence_threshold={state.threshold:.4f}\n")
            handle.write(f"string_detection={'true' if state.string_detection else 'false'}\n")
            if state.roi:
                points = ";".join(f"{p[0]:.2f},{p[1]:.2f}" for p in state.roi)
                handle.write(f"roi={points}\n")
            else:
                handle.write("roi=none\n")
            handle.write("\n")

    if roi_entries:
        with (results_dir / "roi.txt").open("w", encoding="utf-8") as handle:
            for image_name, points in roi_entries:
                handle.write(f"Image: {image_name}\nROI Points:\n")
                for index, point in enumerate(points, 1):
                    handle.write(f"  Point {index}: ({point[0]:.2f}, {point[1]:.2f})\n")
                handle.write("\n")

    return results_dir
