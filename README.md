# VarroDetector

<p>VarroDetector is a <b>free and open-source</b> tool designed to identify and count Varroa mites in images of sticky sheets taken with smartphones.
The software runs in low-range computers (no GPU is needed). <b>Neither installation nor internet connection is needed</b>, just double-click
on the executable.</p>

<p>The detection process is based on a YOLO nano model (currently, YOLOv11 nano) specifically trained on hundreds of images to identify Varroa mites.</p>

##  🟢 🐝  Benefits

The well-known beekeeper <b>[The Apiarist](https://theapiarist.org/)</b> has written <b>[a post about the program](https://theapiarist.org/ai-and-beekeeping-counting-mites/)</b> on his popular blog, highlighting its ease of use and showing how it works, with comments such as:
- *"I'm sure there will be (and maybe already are) other AI applications that benefit bees or beekeepers, but **this is the first that I've seen that is both practical and relevant**."*
- *"I've only analysed a few of my own images so far, but **it’s far more impressive than anything I've seen before**. It's easy and quick to load and automatically process the images, then scan them visually for any glaring omissions or inclusions."*




<kbd>
<img src="readme_video.gif" alt="VarroDetector example"/>
</kbd>

## ⚡ Execution Options

#### Option 1: Executable File (Recommended)
1. Download the VarroDetector executable file for [Windows](https://github.com/jodivaso/varrodetector/releases/download/v0.0.3/VarroDetector.exe) or for [Linux](https://unirioja-my.sharepoint.com/:u:/g/personal/jodivaso_unirioja_es/EVza3D-1f75Iho4fNZDXE0oBI0Y7Zp4Nh5FfCnsU5pR5jQ?e=VkFVKT) (MacOS coming soon).
2. Run the executable file

*Note:* This file is self-contained, so the application takes a few seconds to start since the contents must be unzipped on the fly.

#### Option 2: Run from Source
1. Clone this repository
```bash
git clone https://github.com/jodivaso/VarroDetector.git
```

2. Install the required dependencies:
```bash
pip install -r requirements.txt
```

3. Run the application:
```bash
python varroa_mite_gui.py
```

#### Option 3: Run in Docker (browser interface)

The container serves a browser interface that mirrors the desktop application: the
same zoomable viewer, the same editable boxes, the same per-image confidence
threshold, string detection and region of interest, and the same result files. No X
server, VNC client or desktop streaming is involved — it is an ordinary web page.

1. Build and start the application with Docker Compose:
```bash
docker compose up --build -d
```

2. Open [http://localhost:7860](http://localhost:7860) and press **Upload pictures**.
   Select one or more JPG, PNG, HEIC, HEIF or DNG files (you can also drag them onto
   the page), then press **Analyse**.

3. Stop the application when finished:
```bash
docker compose down
```

The first build downloads PyTorch and takes a while. Inference runs on the CPU, so a
6000-pixel sticky-sheet photograph takes roughly half a minute per image on a typical
laptop.

##### Using the interface

| Control | What it does |
| --- | --- |
| **Upload pictures** | Choose pictures from your computer. Subfolders are preserved when you drag a folder in, so the per-subfolder statistics still work. |
| **Add from mounted folder** | Appears when `data/input` contains pictures; adds them without uploading. |
| **Boxes** tool | Drag on empty space to add a box, drag a box to move it, drag its corners or edges to resize, right-click a box to delete it. Manually added boxes get confidence 1.0, exactly as in the desktop application. |
| **Pan** tool | Drag to move the picture. Holding <kbd>Space</kbd> pans in any mode; the scroll wheel zooms at the pointer. |
| **ROI** tool | Click to place points, then click the first point again (or press <kbd>Enter</kbd>) to close the polygon. Only mites whose centre lies inside are counted. <kbd>Esc</kbd> cancels. |
| **Undo** (↶) | Takes back the last box change — added, moved, resized or deleted. <kbd>Ctrl</kbd>+<kbd>Z</kbd> does the same. The last 30 changes to the current picture are kept. |
| **Confidence threshold** | Per image, applied instantly without re-running the model. **Apply to all images** copies it everywhere. |
| **String detection** | Counts only the mites inside the green strings, using the mask found during analysis. Disabled when no strings were detected in that picture. |
| **Cancel** | Stops a running analysis after the picture it is working on. Everything already counted is kept. |
| **Save to volume** | Writes the full result tree to `data/results/<run name>/results`. |
| **Download .zip** | Downloads the run you last saved. |

<kbd>←</kbd> and <kbd>→</kbd> step through the pictures.

The filter priority matches the desktop application: a manual ROI wins over string
detection, which wins over the plain confidence threshold.

##### On a phone or tablet

The interface is a single screen on a narrow display: the picture fills it, and the
two side panels become bottom sheets opened from the tab bar. Nothing scrolls except
the sheets themselves, so the confidence slider is always two taps away from the
picture it changes.

| Gesture | What it does |
| --- | --- |
| Pinch | Zoom around the two fingers; they also drag the picture at the same time. |
| Double tap | Zoom in on that spot, or back out to the whole sheet if already zoomed. |
| Tap a box | Selects it and shows the resize handles. |
| Press and hold a box | Deletes it — the touch equivalent of a right-click. Press ↶ to take it back. |
| **Take a photo** | Opens the camera directly, for counting a sheet in the apiary. |

Photographs from a phone are usually smaller than the 6016 px the model was trained
on and are enlarged to suit it, and HEIC pictures are turned upright using their
orientation tag instead of arriving sideways.

##### Mounted volumes

The container uses three mount points, so each can be a separate dataset or volume:

| Path | Purpose |
| --- | --- |
| `data/input` | Drop pictures here to analyse them without uploading through the browser. |
| `data/results` | Saved runs: `images/`, `labels/`, `all_information/`, `statistics.csv`, `statistics_subfolders.csv`, `settings.txt` and `roi.txt` — the same layout the desktop application writes. With accounts on, each account keeps its runs in `data/results/<username>/`. |
| `data/work` | Per-session workspaces (converted pictures, masks, thumbnails, boxes). Your work survives `docker compose restart`. |
| `data/auth` | `users.json`: accounts, pending invitations and the cookie-signing secret. Only written when `VD_AUTH=1`. |
| `cache` | PyTorch and Ultralytics downloads (`XDG_CACHE_HOME`, `TORCH_HOME`, `MPLCONFIGDIR`). |
| `config` | Ultralytics settings (`YOLO_CONFIG_DIR`). |

Two further mounts, `./cache` and `./config`, keep the PyTorch and Ultralytics
downloads and settings between restarts. Keeping them separate from `./data` means
each can be its own dataset or volume on a NAS. The container runs as root, so these
files are root-owned on Linux hosts; add `user: "${UID}:${GID}"` to `compose.yaml`
if that matters to you.

##### Tuning the detection

Inference is **tiled**: the picture is scaled the way a single whole-image pass at
`VD_IMGSZ` would scale it, then walked in overlapping tiles, and boxes appearing in
more than one tile are merged. The mites keep the size the model was trained on while
peak memory stays at one tile rather than one 6016-pixel image, which is what used to
make the container run out of memory on a small machine. Because memory no longer
depends on `VD_IMGSZ`, it can be raised rather than lowered when a sheet is
photographed at very high resolution.

| Variable | Default | What it does |
| --- | --- | --- |
| `VD_IMGSZ` | `6016` | Long side the picture is scaled to before detection — the size the desktop application uses. |
| `VD_TILE_MODE` | `auto` | `auto` tiles when the scaled picture is larger than a tile, `on` always tiles, `off` runs the old single whole-image pass. |
| `VD_TILE` | `1536` | Tile size in pixels. Lower it on a machine with very little memory, raise it for speed. |
| `VD_TILE_OVERLAP` | `192` | Overlap between neighbouring tiles. Only has to be wider than a mite. |
| `VD_TILE_BATCH` | `4` | Tiles handed to the model at once. Higher is faster and needs more memory. |
| `VD_MAX_UPSCALE` | `4` | How far a small picture may be enlarged to reach `VD_IMGSZ`. |
| `VD_DEVICE` | auto | `cpu`, `cuda` or `mps`. Detected automatically when unset. |
| `VD_MERGE_IOU` | `0.45` | Overlap above which two boxes are treated as the same mite. |
| `VD_MASK_COVERAGE` | `0.5` | Share of a box that must lie inside the green strings for it to count. `1.0` is the desktop rule, which drops mites lying on a string. |
| `VD_GREEN_HSV` | `30,25,40:140,255,255` | HSV window for the green strings. Widen it if your strings photograph darker or more yellow. |
| `VD_WARMUP` | `1` | Loads the model while the page opens, so the first analysis does not stall on it. |

The green strings are found by grouping the detected line segments into two
orientations and fitting a line through each group, rather than trusting the single
longest segment. Segments have to be both parallel *and* close to the same line, so a
hive edge or the border of the picture no longer drags the fit off. The counting mask
is then built from the exact geometry at full resolution instead of enlarging a small
bitmap.

##### Users and authentication

By default there is no login: Compose binds port `7860` to localhost only, and one
workspace belongs to one browser. Set **`VD_AUTH=1`** to turn the container into a
small multi-user service instead, which is what makes it safe to reach from
outside that machine.

```yaml
services:
  varrodetector:
    environment:
      VD_AUTH: "1"
      VD_COOKIE_SECURE: "1"   # when a proxy in front serves HTTPS
```

With accounts on:

- the first visit runs a setup wizard that creates the **administrator** — there is
  no default password;
- everybody signs in, and a workspace follows the **account**, so the same pictures,
  boxes and thresholds are there on every device;
- saved runs are kept apart per account under `data/results/<username>/<run>/`;
- administrators manage people from **👤 your name → 👥 Users**: create accounts,
  **invite by e-mail**, change roles, reset a password, delete accounts. You cannot
  delete yourself or drop your own administrator role, so a server can never be
  locked out of its own administration.

Two roles are enough for a counting tool: **users** do everything the interface
does, **administrators** additionally manage accounts.

Invitations are one-off links valid for a week. Configure `VD_SMTP_*` and they are
e-mailed; with no relay configured the link is simply shown to the administrator to
pass on. Passwords are salted PBKDF2 hashes, sessions are signed cookies, and both
live in one JSON file (`data/auth/users.json`) — accounts add no dependency to the
image.

| Variable | Default | What it does |
| --- | --- | --- |
| `VD_AUTH` | off | `1` requires a login for everything. |
| `VD_COOKIE_SECURE` | off | Marks the session cookie `Secure`. Set it when the service is served over HTTPS. |
| `VD_TRUST_PROXY` | off | Take the client address from `X-Forwarded-For` — only behind a proxy you control. |
| `VD_PUBLIC_URL` | from the request | Address used in invitation links. |
| `VD_SESSION_TTL_HOURS` | `168` | How long a sign-in lasts. |
| `VD_SMTP_ENABLED`, `VD_SMTP_HOST`, … | off | Relay used to send invitations. |

Before publishing the port: terminate HTTPS in front of it, set `VD_COOKIE_SECURE=1`
and `VD_TRUST_PROXY=1`, and read the rest — settings, recovery from a lock-out, the
API and the honest limits — in **[docs/authentication.md](docs/authentication.md)**.
Without `VD_AUTH` the interface is unauthenticated: keep it on localhost or behind
an authenticated reverse proxy.

##### Build workflow

The GitHub Actions workflow in `.github/workflows/docker.yml` validates the image on pull requests and publishes an `linux/amd64` image to GitHub Container Registry on pushes to the default branch or a `v*` tag. The repository's **Actions** and **Packages: write** permissions must be enabled for publishing.

##### Project layout

| File | Role |
| --- | --- |
| `varroa_mite_gui.py` | The original desktop application, unchanged. |
| `varroa_core.py` | The detection algorithms without any GUI: conversion, green strings, inference, filtering, export. |
| `web/app.py` | FastAPI backend for the browser interface. |
| `web/auth.py` | Accounts, sessions and invitations (standard library only). |
| `web/auth_api.py` | The `/api/auth` endpoints and the guards the rest of the API uses. |
| `web/mailer.py` | Optional SMTP delivery for invitations. |
| `web/test_auth.py` | Tests for the account handling: `pip install fastapi httpx && python web/test_auth.py`. |
| `web/static/` | The browser interface itself (no build step, no external dependencies). |
| `docs/authentication.md` | Users, authentication and what to do before exposing the service. |


## 📖 Citation

If you use this software, please cite this paper:

Yániz, J., Casalongue, M., Martinez-de-Pison, F. J., Silvestre, M. A., Consortium, B., Santolaria, P., & Divasón, J. (2025). *An AI-Based Open-Source Software for Varroa Mite Fall Analysis in Honeybee Colonies*. Agriculture, 15(9), 969. https://doi.org/10.3390/agriculture15090969

Bibtex:
```
@article{VarroDetector,
  title = {An AI-Based Open-Source Software for Varroa Mite Fall Analysis in Honeybee Colonies},
  volume = {15},
  ISSN = {2077-0472},
  url = {http://dx.doi.org/10.3390/agriculture15090969},
  DOI = {10.3390/agriculture15090969},
  number = {9},
  journal = {Agriculture},
  publisher = {MDPI AG},
  author = {Yániz,  Jesús and Casalongue,  Matías and Martinez-de-Pison, Francisco Javier and Silvestre,
Miguel Angel and Consortium,  Beeguards and Santolaria,  Pilar and Divasón,  Jose},
  year = {2025}
}
```

## Features

- **String Detection**: Automatically identifies and crops images based on guide strings
- **AI-powered Detection**: Uses YOLO nano learning model to identify Varroa mites
- **Confidence Threshold**: Adjustable detection sensitivity per image or globally
- **Region of Interest (ROI)**: Define specific areas for mite counting
- **Subfolder Support**: Processes nested folder structures
- **Comprehensive Statistics**: Per-image, subfolder, and total counts
- **Raw File Support**: Processes both JPG and DNG camera files


## User's manual

The program is very easy to use; however, you can [click here](https://unirioja-my.sharepoint.com/:b:/g/personal/jodivaso_unirioja_es/EcD0rAZJ49pHrSW40yprr2sBtFBxz5tAsLZVexBZqLI4cA?e=tb5JJv) 
to download the user's manual in PDF format.

## Controls

- **Zoom**: Mouse wheel
- **Pan**: Middle mouse button
- **Add mite manually**: Left click and drag
- **Delete mite**: Right click on detection box
- **Hide detections**: Press and hold 'h' key
- **View different images**: Click on image names in the list

## Working with Regions of Interest (ROI)

1. Select an image
2. Click "Edit ROI"
3. Left click to add points around your area of interest
4. Double click to complete the polygon (will be drawn in yellow)
5. Statistics will update to count only mites within the ROI
6. Right click to delete the current ROI

## Saving Results

When you click "Save Results", a new folder named "results" will be created in your input folder containing:

- **images/**: All processed images with visible detection boxes
- **labels/**: YOLO format text files with detection coordinates
- **all_information/**: Full information about labels, thresholds, ROIs and custom settings for each image
- **roi.txt**: A text file containing the points of the Region of Interest of the images
- **statistics.csv**: Detailed counts for each image
- **statistics_subfolders.csv**: Summary statistics by subfolder

## Output Format

### statistics.csv
- **filename**: Relative path to the image
- **threshold**: Confidence threshold used for detection
- **varroa_count**: Number of mites detected in this image
- **subfolder_count**: Total mites in this image's subfolder
- **total_count**: Total mites across all images

### statistics_subfolders.csv
- **folder_name**: Subfolder path
- **num_varroa_mites_folder**: Total mites detected in this subfolder
- **threshold**: Confidence threshold(s) used
- **num_images**: Number of images in this subfolder
- **name_images**: List of image filenames

## Sample images

Some sample images to test the program can be downloaded [from here.](https://unirioja-my.sharepoint.com/:u:/g/personal/jodivaso_unirioja_es/EREh4ExsQDNEtqyid0AeL_ABldNzCcpmlQ4J-SzsjvT07w?e=5c65BJ) 

## ☕ Support

The Docker and browser interface in this fork is maintained by
[MacNite](https://github.com/MacNite). If it saves you an evening of counting mites,
you can [buy me a coffee](https://www.buymeacoffee.com/macnite). The sponsor button on
the repository page comes from `.github/funding.yml`, the same configuration
[HiveHub](https://github.com/MacNite/HiveHub) uses.

The research behind VarroDetector itself was funded by the grants listed below.

## Acknowledgments

This research has been funded by: 
- Grant INICIA2023/02 by La Rioja Government (Spain)
- MCIU/AEI/10.13039/501100011033 (grant PID2023-148475OB-I00)
- The EU Horizon Europe (grant 101082073)
- The DGA-FSE (grant A07_23R)

## License
This software uses a YOLOv11 nano model; thus, it is licensed under the GNU Affero General Public License v3.0 (AGPL-3.0).

<img src="ur_logo.png" alt="University of La Rioja" width="200"/>&nbsp;&nbsp;&nbsp;&nbsp;<img src="unizar_logo.png" alt="University of Zaragoza" width="200"/>&nbsp;&nbsp;&nbsp;&nbsp;<img src="beeguards_logo.png" alt="BeeGuards" width="120" />
