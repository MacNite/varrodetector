"""Headless detection core shared by the browser interface.

The algorithms here are the ones used by the desktop application
(``varroa_mite_gui.py``): image conversion, green-string detection, YOLO
inference and the filter priority that decides which boxes are counted.
They live in a separate module so the web backend can run without Tk, an X
server or any display at all -- ``varroa_mite_gui.py`` imports customtkinter
at module level and therefore cannot be imported headlessly.

Keeping the desktop application untouched is deliberate: it is the original,
released program and nothing in the container should be able to break it.
"""

from __future__ import annotations

import csv
import math
import os
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

import cv2
import numpy as np
from PIL import Image
from pillow_heif import register_heif_opener
from scipy.spatial.distance import euclidean

register_heif_opener()

ROOT = Path(__file__).resolve().parent
MODEL_PATH = ROOT / "model" / "weights" / "best.pt"

#: Extensions the desktop application accepts.
SUPPORTED_SUFFIXES = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".dng"}

#: Inference resolution. The desktop application hard-codes 6016; it is
#: configurable here because a container may have less memory available.
IMGSZ = int(os.environ.get("VD_IMGSZ", "6016"))

#: Base confidence used for the master detection pass. Everything above this
#: is kept and filtered later, exactly like the desktop "predict 0.1" folder.
BASE_CONFIDENCE = 0.1

_MODEL = None
_MODEL_LOCK = threading.Lock()


def get_model():
    """Load the YOLO model once, lazily, on first use."""
    global _MODEL
    with _MODEL_LOCK:
        if _MODEL is None:
            from ultralytics import YOLO

            _MODEL = YOLO(str(MODEL_PATH), verbose=False)
    return _MODEL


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


def get_angle(a, b, c):
    ang = math.degrees(math.atan2(c[1] - b[1], c[0] - b[0]) - math.atan2(a[1] - b[1], a[0] - b[0]))
    return abs(ang) - 180 if abs(ang) > 180 else abs(ang)


def find_intersection(x1, y1, x2, y2, x3, y3, x4, y4):
    denominator = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if denominator == 0:
        return None, None
    px = ((x1 * y2 - y1 * x2) * (x3 - x4) - (x1 - x2) * (x3 * y4 - y3 * x4)) / denominator
    py = ((x1 * y2 - y1 * x2) * (y3 - y4) - (y1 - y2) * (x3 * y4 - y3 * x4)) / denominator
    return px, py


def slope(x1, y1, x2, y2):
    if x2 != x1:
        return (y2 - y1) / (x2 - x1)
    return "NA"


def draw_line(image, x1, y1, x2, y2, color=(0, 255, 0)):
    """Draw the line through (x1, y1)-(x2, y2), extended across the image."""
    m = slope(x1, y1, x2, y2)
    h, w = image.shape[:2]
    if m != "NA":
        px, py = 0, -(x1 - 0) * m + y1
        qx, qy = w, -(x2 - w) * m + y2
    else:
        px, py = x1, 0
        qx, qy = x1, h
    cv2.line(image, (int(px), int(py)), (int(qx), int(qy)), color, 3)


def process_green_lines(img, source_name="image"):
    """Detect the two crossing green strings and build the crop mask.

    Returns ``(cropped_image, binary_mask)`` or ``(None, None)`` when no pair
    of roughly perpendicular green lines is found.
    """
    height, width = img.shape[:2]
    img_small = cv2.resize(img, (0, 0), fx=0.1, fy=0.1)

    hsv = cv2.cvtColor(img_small, cv2.COLOR_BGR2HSV)
    mask1 = cv2.inRange(hsv, (30, 25, 40), (140, 255, 255))

    kernel = np.ones((2, 2), np.uint8)
    mask1 = cv2.morphologyEx(mask1, cv2.MORPH_OPEN, kernel)

    edges = cv2.Canny(mask1, 50, 200, None, 3)
    lines = cv2.HoughLinesP(
        edges,
        1,
        np.pi / 180,
        10,
        minLineLength=min(height, width) * 0.1 * 0.7,
        maxLineGap=200,
    )

    if lines is None or len(lines) < 2:
        print(f"No green strings detected in {source_name}.")
        return None, None

    # OpenCV 4 returns shape (N, 1, 4); OpenCV 5 returns (N, 4).
    segments = np.asarray(lines).reshape(-1, 4)

    distances = [euclidean((x1, y1), (x2, y2)) for x1, y1, x2, y2 in segments]
    order = (-np.array(distances)).argsort()
    lines_sorted = [segments[i] for i in order]

    x1, y1, x2, y2 = lines_sorted[0]

    for line in lines_sorted[1:]:
        start_point = (line[0], line[1])
        x_inter, y_inter = find_intersection(x1, y1, x2, y2, *line)
        if x_inter is None:
            continue
        angle = get_angle(start_point, (x_inter, y_inter), (x1, y1))
        if not 80 < angle < 95:
            continue

        mask = np.zeros(img_small.shape[:2], dtype="uint8")
        draw_line(mask, *line, 255)
        draw_line(mask, x1, y1, x2, y2, 255)
        print(f"Detected green strings in {source_name}. Detected angle: {angle}")
        mask = cv2.bitwise_not(mask)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)

        final_mask = np.zeros(img_small.shape, dtype="uint8")
        cv2.drawContours(
            final_mask,
            [max(contours, key=cv2.contourArea)],
            -1,
            (255, 255, 255),
            thickness=cv2.FILLED,
        )
        final_mask = cv2.resize(final_mask, (width, height))

        return cv2.bitwise_and(img, final_mask), final_mask

    print(f"No green strings detected in {source_name}.")
    return None, None


def filter_bboxes_by_mask(mask, bboxes):
    """Keep only boxes lying entirely inside the white region of ``mask``."""
    kept = []
    for bbox in bboxes:
        x1, y1, x2, y2 = (int(v) for v in bbox[:4])

        x1 = max(0, min(x1, mask.shape[1] - 1))
        x2 = max(0, min(x2, mask.shape[1] - 1))
        y1 = max(0, min(y1, mask.shape[0] - 1))
        y2 = max(0, min(y2, mask.shape[0] - 1))

        region = mask[y1:y2, x1:x2]
        if region.size > 0 and np.all(region == 255):
            kept.append(bbox)
    return kept


def mask_pass_indices(mask, bboxes):
    """Indices of ``bboxes`` that survive :func:`filter_bboxes_by_mask`."""
    indices = []
    for index, bbox in enumerate(bboxes):
        if filter_bboxes_by_mask(mask, [bbox]):
            indices.append(index)
    return indices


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
            if img is None:
                return None
            cv2.imwrite(str(base_output), img)
            crop_img, binary_mask = process_green_lines(img, source_name=rel_name)
            if crop_img is not None:
                cv2.imwrite(str(glined_output), crop_img)
        elif suffix in (".heic", ".heif"):
            img = process_heic(source)
            if img is None:
                return None
            cv2.imwrite(str(base_output), img)
            crop_img, binary_mask = process_green_lines(img, source_name=rel_name)
            if crop_img is not None:
                cv2.imwrite(str(glined_output), crop_img)
        elif suffix == ".png":
            img = imread_unicode(source)
            if img is None:
                return None
            cv2.imwrite(str(base_output), img)
            crop_img, binary_mask = process_green_lines(img, source_name=rel_name)
            if crop_img is not None:
                cv2.imwrite(str(glined_output), crop_img)
        else:
            shutil.copyfile(source, base_output)
            img = imread_unicode(source)
            if img is None:
                return None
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


def detect(image_path: Path) -> list[list[float]]:
    """Run the detector and return ``[x1, y1, x2, y2, confidence]`` pixel boxes."""
    model = get_model()
    results = model(
        str(image_path),
        imgsz=IMGSZ,
        max_det=2000,
        conf=BASE_CONFIDENCE,
        iou=0.5,
        save=False,
        save_txt=False,
        verbose=False,
        batch=1,
    )
    boxes = []
    for result in results:
        for box in result.boxes:
            x1, y1, x2, y2 = box.xyxy[0].tolist()
            boxes.append([int(x1), int(y1), int(x2), int(y2), float(box.conf)])
    return boxes


def make_thumbnail(source: Path, destination: Path, width: int = 320) -> None:
    """Write a small sidebar preview of ``source``."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(source) as image:
        image = image.convert("RGB")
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
    for box in boxes:
        x1, y1, x2, y2 = (int(v) for v in box[:4])
        cv2.rectangle(img, (x1, y1), (x2, y2), (0, 0, 255), 2)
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
