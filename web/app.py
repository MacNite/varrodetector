"""FastAPI backend for the VarroDetector browser interface.

Each workspace lives on the mounted data volume:

    /data/work/<session>/originals          uploaded or imported pictures
    /data/work/<session>/processed_images   converted JPGs, masks, g-lined
    /data/work/<session>/thumbs             sidebar previews
    /data/work/<session>/state.json         boxes, thresholds, ROIs

Saved runs go to ``/data/results/<name>`` so they survive the container.

Without accounts (the default) a workspace belongs to a browser, identified by
a cookie. With ``VD_AUTH=1`` it belongs to a signed-in account instead, so the
same pictures are there on every device and saved runs are kept apart per
account under ``/data/results/<username>/<name>``. See web/auth.py and
docs/authentication.md.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import threading
import time
import uuid
import zipfile
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

import cv2
from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
# Also this directory, so `auth` and `auth_api` import whether the application
# is started as `python web/app.py` or with `uvicorn web.app:app`.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import auth  # noqa: E402
import auth_api  # noqa: E402
import mailer  # noqa: E402
import varroa_core as core  # noqa: E402

DATA_ROOT = Path(os.environ.get("VD_DATA_DIR", "/data"))
INPUT_ROOT = DATA_ROOT / "input"
RESULTS_ROOT = DATA_ROOT / "results"
WORK_ROOT = DATA_ROOT / "work"
STATIC_DIR = Path(__file__).resolve().parent / "static"

SESSION_COOKIE = "vd_session"

#: Inference is memory hungry, so only one analysis runs at a time per process.
ANALYSIS_LOCK = threading.Lock()

for directory in (INPUT_ROOT, RESULTS_ROOT, WORK_ROOT):
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        # Almost always a read-only or wrongly-owned mount. Say so plainly:
        # a bare traceback here looks like a crash of unknown origin.
        raise SystemExit(
            f"VarroDetector cannot write to {directory}: {exc}\n"
            f"Check that the volume mounted at {DATA_ROOT} exists and is writable "
            f"by the user the container runs as (uid {os.getuid()}, gid {os.getgid()})."
        ) from exc

# A bind-mounted dataset shadows whatever the image created at these paths, so
# the cache and config directories have to be recreated at startup.
for variable in ("XDG_CACHE_HOME", "TORCH_HOME", "MPLCONFIGDIR", "YOLO_CONFIG_DIR"):
    location = os.environ.get(variable)
    if location:
        try:
            Path(location).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            print(f"Could not create {variable}={location}: {exc}", flush=True)


def safe_name(name: str) -> str:
    """Turn an uploaded filename into a path that cannot escape the workspace."""
    parts = []
    for part in Path(name.replace("\\", "/")).parts:
        if part in ("", ".", "..", "/"):
            continue
        parts.append(re.sub(r'[<>:"|?*\x00-\x1f]', "_", part))
    return "/".join(parts) if parts else "image"


class Session:
    """One workspace: the images, their state, and the running analysis job."""

    def __init__(self, sid: str, results_root: Path | None = None):
        self.sid = sid
        #: Where "Save to volume" writes. One shared folder without accounts;
        #: one folder per account with them, so nobody can list or download
        #: somebody else's runs.
        self.results_root = results_root or RESULTS_ROOT
        self.root = WORK_ROOT / sid
        self.originals = self.root / "originals"
        self.processed = self.root / "processed_images"
        self.thumbs = self.root / "thumbs"
        for directory in (self.originals, self.processed, self.thumbs):
            directory.mkdir(parents=True, exist_ok=True)
        self.states: dict[str, core.ImageState] = {}
        self.sources: dict[str, str] = {}  # rel_path -> original file, relative to originals/
        self.lock = threading.Lock()
        self.job = {
            "running": False,
            "progress": 0.0,
            "message": "Ready",
            "error": None,
            "cancellable": False,
        }
        self.cancel = threading.Event()
        self.load()

    # -- persistence --------------------------------------------------------

    @property
    def state_file(self) -> Path:
        return self.root / "state.json"

    def load(self) -> None:
        if not self.state_file.exists():
            return
        try:
            payload = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self.sources = payload.get("sources", {})
        for entry in payload.get("states", []):
            state = core.ImageState(**entry)
            self.states[state.rel_path] = state

    def save(self) -> None:
        payload = {
            "sources": self.sources,
            "states": [asdict(state) for state in self.states.values()],
        }
        tmp = self.state_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(self.state_file)

    # -- helpers ------------------------------------------------------------

    def ordered(self) -> list[core.ImageState]:
        return [self.states[key] for key in sorted(self.states)]

    def get(self, rel_path: str) -> core.ImageState:
        state = self.states.get(rel_path)
        if state is None:
            raise HTTPException(status_code=404, detail=f"Unknown image: {rel_path}")
        return state

    def mask_path(self, rel_path: str) -> Path:
        base = self.processed / rel_path
        return base.parent / f"{base.stem}.mask.png"

    def refresh_mask_indices(self, state: core.ImageState) -> None:
        """Recompute which boxes fall inside the green-string mask."""
        if not state.has_mask:
            state.mask_indices = None
            return
        mask = cv2.imread(str(self.mask_path(state.rel_path)), cv2.IMREAD_UNCHANGED)
        if mask is None:
            state.mask_indices = None
            state.has_mask = False
            return
        state.mask_indices = core.mask_pass_indices(mask, state.boxes)

    def clear(self) -> None:
        for directory in (self.originals, self.processed, self.thumbs):
            shutil.rmtree(directory, ignore_errors=True)
            directory.mkdir(parents=True, exist_ok=True)
        self.states.clear()
        self.sources.clear()
        self.save()

    def stats(self, current: str | None = None) -> dict:
        counts = {state.rel_path: state.count() for state in self.states.values()}
        total = sum(counts.values())
        subfolder = None
        subfolder_count = 0
        if current and current in self.states:
            subfolder = str(Path(current).parent)
            subfolder = "" if subfolder == "." else subfolder
            for rel_path, count in counts.items():
                parent = str(Path(rel_path).parent)
                parent = "" if parent == "." else parent
                if parent == subfolder:
                    subfolder_count += count
        return {
            "counts": counts,
            "total": total,
            "image": counts.get(current, 0) if current else 0,
            "subfolder": subfolder_count,
            "subfolder_name": Path(subfolder).name if subfolder else "",
            "images": len(counts),
        }


_INPUT_SCAN = {"at": 0.0, "found": False}
_INPUT_SCAN_TTL = 30.0


def has_input_pictures() -> bool:
    """Whether the mounted input folder holds anything worth browsing.

    The answer is cached: ``/api/state`` is polled twice a second while an
    analysis runs, and walking a mounted network share that often is slow
    enough to be felt.
    """
    now = time.monotonic()
    if now - _INPUT_SCAN["at"] < _INPUT_SCAN_TTL:
        return bool(_INPUT_SCAN["found"])

    found = False
    if INPUT_ROOT.is_dir():
        for path in INPUT_ROOT.rglob("*"):
            if path.is_file() and path.suffix.lower() in core.SUPPORTED_SUFFIXES:
                found = True
                break
    _INPUT_SCAN.update(at=now, found=found)
    return found


SESSIONS: dict[str, Session] = {}
SESSIONS_LOCK = threading.Lock()


def get_session(request: Request) -> Session:
    """The workspace this request may use.

    Every endpoint that reads or writes pictures goes through here, so this is
    also the single place where the login is enforced: with ``VD_AUTH=1``
    require_user rejects an unauthenticated request before any path is built.
    """
    user = auth_api.require_user(request)  # 401s when accounts are on and absent
    if user is not None:
        sid = auth.workspace_id(user)
        results_root = RESULTS_ROOT / user["username"]
    else:
        sid = request.cookies.get(SESSION_COOKIE)
        if not sid or not re.fullmatch(r"[0-9a-f]{32}", sid):
            raise HTTPException(status_code=401, detail="No session. Reload the page.")
        results_root = RESULTS_ROOT

    with SESSIONS_LOCK:
        session = SESSIONS.get(sid)
        if session is None:
            session = Session(sid, results_root)
            SESSIONS[sid] = session
    return session


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Load the model in the background while the page is still opening, so the
    # first analysis does not stall for many seconds on the weights.
    if os.environ.get("VD_WARMUP", "1") == "1":
        threading.Thread(target=core.warm_up, daemon=True).start()
    yield


app = FastAPI(title="VarroDetector", lifespan=lifespan)
app.include_router(auth_api.router)


@app.get("/")
def index(request: Request) -> Response:
    response = FileResponse(STATIC_DIR / "index.html")
    if auth.AUTH_ENABLED:
        # The workspace follows the account, so there is no anonymous cookie to
        # hand out; the page asks /api/auth/status what to show.
        return response
    sid = request.cookies.get(SESSION_COOKIE)
    if not sid or not re.fullmatch(r"[0-9a-f]{32}", sid):
        sid = uuid.uuid4().hex
        response.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 30)
    return response


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/api/state")
def read_state(request: Request, current: str | None = None) -> dict:
    session = get_session(request)
    with session.lock:
        return {
            "images": [
                {
                    "rel_path": state.rel_path,
                    "width": state.width,
                    "height": state.height,
                    "threshold": state.threshold,
                    "string_detection": state.string_detection,
                    "has_roi": bool(state.roi),
                    "has_mask": state.has_mask,
                    "has_glined": state.has_glined,
                    "analyzed": state.analyzed,
                    "count": state.count(),
                }
                for state in session.ordered()
            ],
            "stats": session.stats(current),
            "job": dict(session.job),
            "input_mounted": has_input_pictures(),
        }


@app.get("/api/job")
def read_job(request: Request) -> dict:
    session = get_session(request)
    return dict(session.job)


# ---------------------------------------------------------------------------
# Adding pictures
# ---------------------------------------------------------------------------


@app.post("/api/upload")
async def upload(
    request: Request,
    files: list[UploadFile] = File(...),
    paths: list[str] | None = Form(None),
) -> dict:
    """Accept pictures chosen with the upload button or dropped on the page."""
    session = get_session(request)
    if session.job["running"]:
        raise HTTPException(status_code=409, detail="An analysis is already running.")

    accepted, rejected = [], []
    for index, upload_file in enumerate(files):
        raw_name = (paths[index] if paths and index < len(paths) else None) or upload_file.filename or "image"
        rel_name = safe_name(raw_name)
        if Path(rel_name).suffix.lower() not in core.SUPPORTED_SUFFIXES:
            rejected.append(Path(rel_name).name)
            continue
        destination = session.originals / rel_name
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("wb") as handle:
            while chunk := await upload_file.read(1024 * 1024):
                handle.write(chunk)
        accepted.append(rel_name)

    with session.lock:
        for rel_name in accepted:
            session.sources[str(Path(rel_name).with_suffix(".jpg"))] = rel_name
        session.save()

    return {"accepted": len(accepted), "rejected": rejected}


@app.get("/api/browse")
def browse(request: Request, path: str = "") -> dict:
    """List the mounted input folder so host pictures can be used directly."""
    get_session(request)
    target = (INPUT_ROOT / path).resolve()
    if not str(target).startswith(str(INPUT_ROOT.resolve())):
        raise HTTPException(status_code=400, detail="Path outside the input folder.")
    if not target.is_dir():
        raise HTTPException(status_code=404, detail="Folder not found.")

    folders, images = [], []
    for entry in sorted(target.iterdir(), key=lambda item: item.name.lower()):
        rel = str(entry.relative_to(INPUT_ROOT.resolve()))
        if entry.is_dir():
            folders.append({"name": entry.name, "path": rel})
        elif entry.suffix.lower() in core.SUPPORTED_SUFFIXES:
            images.append({"name": entry.name, "path": rel})
    parent = str(Path(path).parent) if path else None
    return {
        "path": path,
        "parent": "" if parent == "." else parent,
        "folders": folders,
        "images": images,
    }


class ImportRequest(BaseModel):
    paths: list[str]
    recursive: bool = True


@app.post("/api/import")
def import_from_volume(request: Request, payload: ImportRequest) -> dict:
    """Copy pictures from the mounted input folder into the workspace."""
    session = get_session(request)
    if session.job["running"]:
        raise HTTPException(status_code=409, detail="An analysis is already running.")

    root = INPUT_ROOT.resolve()
    selected: list[Path] = []
    for raw in payload.paths:
        target = (INPUT_ROOT / raw).resolve()
        if not str(target).startswith(str(root)):
            continue
        if target.is_dir() and payload.recursive:
            selected.extend(
                item
                for item in sorted(target.rglob("*"))
                if item.is_file() and item.suffix.lower() in core.SUPPORTED_SUFFIXES
            )
        elif target.is_file() and target.suffix.lower() in core.SUPPORTED_SUFFIXES:
            selected.append(target)

    accepted = []
    for source in selected:
        rel_name = safe_name(str(source.relative_to(root)))
        destination = session.originals / rel_name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        accepted.append(rel_name)

    with session.lock:
        for rel_name in accepted:
            session.sources[str(Path(rel_name).with_suffix(".jpg"))] = rel_name
        session.save()

    return {"accepted": len(accepted)}


@app.delete("/api/images")
def clear_images(request: Request) -> dict:
    session = get_session(request)
    if session.job["running"]:
        raise HTTPException(status_code=409, detail="An analysis is already running.")
    with session.lock:
        session.clear()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------


def run_analysis(session: Session) -> None:
    """Convert pending pictures, detect green strings, then run the model."""
    try:
        with ANALYSIS_LOCK:
            pending = [
                (rel_jpg, original)
                for rel_jpg, original in sorted(session.sources.items())
                if rel_jpg not in session.states or not session.states[rel_jpg].analyzed
            ]
            if not pending:
                session.job.update(
                    running=False, progress=1.0, message="Nothing to analyse", cancellable=False
                )
                return

            total = len(pending)
            prepared: list[core.PreparedImage] = []

            # Preparing is roughly a fifth of the work; the model dominates.
            # Splitting the bar evenly made it stall for minutes at 50%.
            PREPARE_SHARE = 0.2

            session.job.update(message="Step 1 of 2: detecting green strings", progress=0.0)
            for index, (rel_jpg, original) in enumerate(pending, 1):
                if session.cancel.is_set():
                    session.job.update(running=False, progress=0.0, message="Cancelled", cancellable=False)
                    return
                session.job.update(
                    progress=PREPARE_SHARE * (index - 1) / total,
                    message=f"Preparing image {index}/{total}: {Path(rel_jpg).name}",
                )
                result = core.prepare_image(session.originals / original, original, session.processed)
                if result is None:
                    print(f"Skipping unreadable image: {original}")
                    continue
                core.make_thumbnail(result.base_path, session.thumbs / result.rel_path)
                prepared.append(result)

            if not prepared:
                session.job.update(
                    running=False, progress=1.0, message="No readable pictures found", cancellable=False
                )
                return

            session.job.update(message="Step 2 of 2: detecting Varroa mites")
            for index, result in enumerate(prepared, 1):
                if session.cancel.is_set():
                    break
                name = Path(result.rel_path).name
                base = PREPARE_SHARE + (1 - PREPARE_SHARE) * (index - 1) / len(prepared)
                span = (1 - PREPARE_SHARE) / len(prepared)

                def report(fraction: float, _base=base, _span=span, _index=index, _name=name) -> None:
                    session.job.update(
                        progress=_base + _span * fraction,
                        message=f"Analysing image {_index}/{len(prepared)}: {_name} ({fraction * 100:.0f}%)",
                    )

                report(0.0)
                boxes = core.detect(result.base_path, progress=report, cancelled=session.cancel.is_set)
                if session.cancel.is_set():
                    break

                with session.lock:
                    state = session.states.get(result.rel_path) or core.ImageState(rel_path=result.rel_path)
                    state.width = result.width
                    state.height = result.height
                    state.boxes = boxes
                    state.has_mask = result.mask_path is not None
                    state.has_glined = result.glined_path is not None
                    state.analyzed = True
                    session.refresh_mask_indices(state)
                    session.states[result.rel_path] = state
                    session.save()

            if session.cancel.is_set():
                # Whatever finished is kept; only the unstarted pictures are
                # dropped, so the work already paid for is not thrown away.
                session.job.update(
                    running=False, progress=0.0, message="Analysis cancelled", cancellable=False
                )
            else:
                session.job.update(
                    running=False, progress=1.0, message="Analysis complete", cancellable=False
                )
    except Exception as exc:  # pragma: no cover - surfaced to the browser
        print(f"Analysis failed: {exc}")
        session.job.update(
            running=False, progress=0.0, message="Analysis failed", error=str(exc), cancellable=False
        )


@app.post("/api/analyze")
def analyze(request: Request) -> dict:
    session = get_session(request)
    if session.job["running"]:
        raise HTTPException(status_code=409, detail="An analysis is already running.")
    if not session.sources:
        raise HTTPException(status_code=400, detail="Upload some pictures first.")

    session.cancel.clear()
    session.job.update(running=True, progress=0.0, message="Starting…", error=None, cancellable=True)
    threading.Thread(target=run_analysis, args=(session,), daemon=True).start()
    return {"started": True}


@app.post("/api/cancel")
def cancel_analysis(request: Request) -> dict:
    """Ask the running analysis to stop after the picture it is working on."""
    session = get_session(request)
    if not session.job["running"]:
        return {"cancelled": False}
    session.cancel.set()
    session.job.update(message="Cancelling…", cancellable=False)
    return {"cancelled": True}


# ---------------------------------------------------------------------------
# Serving pictures
# ---------------------------------------------------------------------------


@app.get("/api/image/{rel_path:path}")
def serve_image(request: Request, rel_path: str, variant: str = "base") -> Response:
    session = get_session(request)
    state = session.get(rel_path)
    path = session.processed / rel_path
    if variant == "glined" and state.has_glined:
        path = path.parent / f"{path.stem}.g-lined.jpg"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Image not found")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/thumb/{rel_path:path}")
def serve_thumb(request: Request, rel_path: str) -> Response:
    session = get_session(request)
    session.get(rel_path)
    path = session.thumbs / rel_path
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


# ---------------------------------------------------------------------------
# Boxes and per-image settings
# ---------------------------------------------------------------------------


@app.get("/api/boxes/{rel_path:path}")
def read_boxes(request: Request, rel_path: str) -> dict:
    session = get_session(request)
    with session.lock:
        state = session.get(rel_path)
        return {
            "rel_path": state.rel_path,
            "width": state.width,
            "height": state.height,
            "boxes": state.boxes,
            "mask_indices": state.mask_indices,
            "threshold": state.threshold,
            "string_detection": state.string_detection,
            "roi": state.roi,
            "has_mask": state.has_mask,
            "has_glined": state.has_glined,
        }


class BoxesRequest(BaseModel):
    boxes: list[list[float]]


@app.put("/api/boxes/{rel_path:path}")
def write_boxes(request: Request, rel_path: str, payload: BoxesRequest) -> dict:
    """Store manually added, moved, resized or deleted boxes."""
    session = get_session(request)
    with session.lock:
        state = session.get(rel_path)
        state.boxes = [
            [float(box[0]), float(box[1]), float(box[2]), float(box[3]), float(box[4]) if len(box) > 4 else 1.0]
            for box in payload.boxes
        ]
        session.refresh_mask_indices(state)
        session.save()
        return {"count": state.count(), "mask_indices": state.mask_indices, "stats": session.stats(rel_path)}


class SettingsRequest(BaseModel):
    threshold: float | None = None
    string_detection: bool | None = None
    roi: list[list[float]] | None = None
    clear_roi: bool = False


@app.put("/api/settings/{rel_path:path}")
def write_settings(request: Request, rel_path: str, payload: SettingsRequest) -> dict:
    session = get_session(request)
    with session.lock:
        state = session.get(rel_path)
        if payload.threshold is not None:
            state.threshold = max(0.0, min(1.0, float(payload.threshold)))
        if payload.string_detection is not None:
            state.string_detection = bool(payload.string_detection)
            if state.string_detection and state.mask_indices is None:
                session.refresh_mask_indices(state)
        if payload.clear_roi:
            state.roi = None
        elif payload.roi is not None:
            state.roi = [[float(point[0]), float(point[1])] for point in payload.roi]
        session.save()
        return {
            "count": state.count(),
            "has_roi": bool(state.roi),
            "string_detection": state.string_detection,
            "has_mask": state.has_mask,
            "stats": session.stats(rel_path),
        }


class ApplyAllRequest(BaseModel):
    threshold: float | None = None
    string_detection: bool | None = None
    current: str | None = None


@app.post("/api/apply-all")
def apply_all(request: Request, payload: ApplyAllRequest) -> dict:
    """Apply the current threshold or string setting to every image."""
    session = get_session(request)
    with session.lock:
        for state in session.states.values():
            if payload.threshold is not None:
                state.threshold = max(0.0, min(1.0, float(payload.threshold)))
            if payload.string_detection is not None:
                state.string_detection = bool(payload.string_detection)
                if state.string_detection and state.mask_indices is None:
                    session.refresh_mask_indices(state)
        session.save()
        return {"stats": session.stats(payload.current)}


# ---------------------------------------------------------------------------
# Saving and downloading
# ---------------------------------------------------------------------------


class SaveRequest(BaseModel):
    name: str | None = None


@app.post("/api/save")
def save_results(request: Request, payload: SaveRequest) -> dict:
    """Write the full results tree to the mounted results volume."""
    session = get_session(request)
    with session.lock:
        states = [state for state in session.ordered() if state.analyzed]
        if not states:
            raise HTTPException(status_code=400, detail="Nothing to save yet.")

        name = safe_name(payload.name or "").replace("/", "_") or time.strftime("run-%Y%m%d-%H%M%S")
        results_dir = session.results_root / name / "results"
        if results_dir.exists():
            shutil.rmtree(results_dir)
        core.export_results(states, session.processed, results_dir)

        return {
            "name": name,
            "path": str(results_dir),
            "images": len(states),
            "total": sum(state.count() for state in states),
        }


@app.get("/api/download")
def download_results(request: Request, name: str) -> Response:
    """Zip a saved run so it can be downloaded through the browser."""
    session = get_session(request)
    clean = safe_name(name).replace("/", "_")
    results_dir = session.results_root / clean / "results"
    if not results_dir.is_dir():
        raise HTTPException(status_code=404, detail="No saved results with that name.")

    archive = session.root / f"{clean}.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for item in results_dir.rglob("*"):
            if item.is_file():
                bundle.write(item, item.relative_to(results_dir.parent))
    return FileResponse(archive, media_type="application/zip", filename=f"{clean}.zip")


@app.get("/api/runs")
def list_runs(request: Request) -> dict:
    """List previously saved runs on the results volume."""
    session = get_session(request)
    root = session.results_root
    runs = []
    for entry in sorted(root.iterdir(), reverse=True) if root.is_dir() else []:
        if (entry / "results").is_dir():
            runs.append({"name": entry.name, "saved": int((entry / "results").stat().st_mtime)})
    return {"runs": runs}


#: Logos shipped with the project, reused by the browser interface.
LOGOS = {
    "sidebar": core.ROOT / "icon_for_sidebar.png",
    "beeguards": core.ROOT / "beeguards_logo.png",
    "unizar": core.ROOT / "unizar_logo.png",
    "ur": core.ROOT / "ur_logo.png",
}


@app.get("/api/logo/{name}")
def serve_logo(name: str) -> Response:
    path = LOGOS.get(name)
    if path is None or not path.is_file():
        raise HTTPException(status_code=404, detail="Unknown logo")
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.exception_handler(HTTPException)
def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("VD_HOST", "0.0.0.0")
    port = int(os.environ.get("VD_PORT", "7860"))

    # Printed so `docker logs` shows where the server is listening and which
    # paths it is actually using, which is the first thing to check when the
    # page will not open.
    print("VarroDetector browser interface", flush=True)
    print(f"  listening on   http://{host}:{port}", flush=True)
    if auth.AUTH_ENABLED:
        accounts = auth.user_count()
        print(
            f"  accounts       on ({accounts} account{'' if accounts == 1 else 's'}, "
            f"{auth.STORE_PATH})",
            flush=True,
        )
        if accounts == 0:
            print("                 first visit creates the administrator", flush=True)
        if not mailer.email_enabled():
            print("  e-mail         no relay configured; invitation links are shown in the browser", flush=True)
        if not auth.COOKIE_SECURE:
            print("  cookies        not marked Secure — set VD_COOKIE_SECURE=1 when serving over HTTPS", flush=True)
    else:
        print("  accounts       off — anyone who can reach this port has full access", flush=True)
        print("                 set VD_AUTH=1 to require a login (see docs/authentication.md)", flush=True)
    print(f"  data           {DATA_ROOT}", flush=True)
    print(f"  cache          {os.environ.get('XDG_CACHE_HOME', '(default)')}", flush=True)
    print(f"  config         {os.environ.get('YOLO_CONFIG_DIR', '(default)')}", flush=True)
    print(f"  inference size {core.IMGSZ}", flush=True)
    print(f"  tiling         {core.TILE_MODE} ({core.TILE_SIZE} px, {core.TILE_OVERLAP} px overlap)", flush=True)
    print(f"  device         {core.get_device()}", flush=True)

    uvicorn.run(app, host=host, port=port)
