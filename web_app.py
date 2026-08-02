"""Browser-native interface for VarroDetector's YOLO model."""

from __future__ import annotations

import csv
import shutil
import tempfile
import threading
from pathlib import Path

import cv2
import gradio as gr
import numpy as np
import rawpy
from PIL import Image
from pillow_heif import register_heif_opener
from ultralytics import YOLO

register_heif_opener()

ROOT = Path(__file__).resolve().parent
MODEL_PATH = ROOT / "model" / "weights" / "best.pt"
MODEL: YOLO | None = None
MODEL_LOCK = threading.Lock()
SUPPORTED_SUFFIXES = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".dng"}


def get_model() -> YOLO:
    """Load the model once, on the first analysis request."""
    global MODEL
    with MODEL_LOCK:
        if MODEL is None:
            MODEL = YOLO(MODEL_PATH, verbose=False)
    return MODEL


def load_rgb(path: Path) -> np.ndarray:
    """Read all image types supported by the desktop application as RGB."""
    if path.suffix.lower() == ".dng":
        with rawpy.imread(str(path)) as raw:
            image = raw.postprocess(use_camera_wb=True)
        return image
    with Image.open(path) as image:
        return np.asarray(image.convert("RGB"))


def save_labels(result, destination: Path) -> None:
    """Write detections in YOLO class/position/size/confidence format."""
    with destination.open("w", encoding="utf-8") as output:
        for box in result.boxes:
            confidence = float(box.conf[0])
            x, y, width, height = box.xywhn[0].tolist()
            output.write(f"0 {x} {y} {width} {height} {confidence}\n")


def analyze(files: list[str] | None, confidence: float, progress=gr.Progress()):
    """Analyze uploads and return an annotated gallery plus a results archive."""
    if not files:
        raise gr.Error("Choose one or more sticky-sheet images first.")

    invalid = [Path(path).name for path in files if Path(path).suffix.lower() not in SUPPORTED_SUFFIXES]
    if invalid:
        raise gr.Error(f"Unsupported file type: {', '.join(invalid)}")

    output_root = Path(tempfile.mkdtemp(prefix="varrodetector-"))
    images_dir = output_root / "images"
    labels_dir = output_root / "labels"
    images_dir.mkdir()
    labels_dir.mkdir()
    gallery = []
    statistics = []
    model = get_model()

    for index, source_name in enumerate(files):
        source = Path(source_name)
        progress(index / len(files), desc=f"Analyzing {source.name}")
        rgb = load_rgb(source)
        result = model.predict(rgb, imgsz=6016, max_det=2000, conf=confidence, iou=0.5, verbose=False)[0]
        count = len(result.boxes)
        annotated_bgr = result.plot(labels=False, line_width=2)
        annotated_rgb = cv2.cvtColor(annotated_bgr, cv2.COLOR_BGR2RGB)
        image_name = f"{index + 1:03d}_{source.stem}.jpg"
        Image.fromarray(annotated_rgb).save(images_dir / image_name, quality=95)
        save_labels(result, labels_dir / f"{index + 1:03d}_{source.stem}.txt")
        gallery.append((annotated_rgb, f"{source.name} — {count} mites"))
        statistics.append((source.name, confidence, count))

    with (output_root / "statistics.csv").open("w", newline="", encoding="utf-8") as output:
        writer = csv.writer(output)
        writer.writerow(("filename", "threshold", "varroa_count"))
        writer.writerows(statistics)

    download_root = Path(tempfile.mkdtemp(prefix="varrodetector-download-"))
    archive = shutil.make_archive(str(download_root / "varrodetector-results"), "zip", output_root)
    total = sum(row[2] for row in statistics)
    summary = f"### {total} mites detected in {len(statistics)} image{'s' if len(statistics) != 1 else ''}"
    return summary, gallery, archive


CSS = """
.gradio-container { max-width: 1280px !important; }
.hero { text-align: center; margin: 1.5rem auto 0.5rem; }
.hero h1 { color: #d97706; font-size: 2.4rem; margin-bottom: .25rem; }
.hero p { color: #64748b; font-size: 1.05rem; }
"""

with gr.Blocks(title="VarroDetector", theme=gr.themes.Soft(primary_hue="amber"), css=CSS) as app:
    gr.HTML("""
        <div class="hero">
          <h1>🐝 VarroDetector</h1>
          <p>Upload sticky-sheet photographs, count Varroa mites, and download the results.</p>
        </div>
    """)
    with gr.Row():
        with gr.Column(scale=1, min_width=300):
            uploads = gr.File(
                label="Sticky-sheet images",
                file_count="multiple",
                file_types=["image", ".dng", ".heic", ".heif"],
                type="filepath",
            )
            threshold = gr.Slider(0.01, 1.0, value=0.1, step=0.01, label="Confidence threshold")
            run = gr.Button("Analyze images", variant="primary", size="lg")
            download = gr.File(label="Download results (.zip)", interactive=False)
        with gr.Column(scale=3):
            summary = gr.Markdown("### Results will appear here")
            gallery = gr.Gallery(label="Detections", columns=2, height="70vh", object_fit="contain")

    run.click(analyze, inputs=[uploads, threshold], outputs=[summary, gallery, download])


if __name__ == "__main__":
    app.queue(default_concurrency_limit=1).launch(
        server_name="0.0.0.0",
        server_port=7860,
        show_error=True,
    )
