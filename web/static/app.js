/* VarroDetector browser interface.
 *
 * The viewer mirrors the desktop application: pan and zoom over the full
 * resolution picture, boxes that can be drawn, moved, resized and deleted, a
 * per-image confidence threshold, green-string filtering and a polygonal
 * region of interest. All state lives on the server, so a reload picks the
 * workspace back up where it was left.
 */

'use strict';

const HANDLE_PX = 9;      // grab radius for resize handles, in screen pixels
const MIN_BOX_PX = 4;     // ignore accidental click-drags smaller than this

const state = {
  images: [],
  current: null,
  detail: null,
  mode: 'boxes',
  view: { scale: 1, x: 0, y: 0 },
  img: null,
  imgVariant: 'base',
  roiDraft: null,
  hover: null,
  drag: null,
  spaceDown: false,
  polling: false,
  lastSavedRun: null,
};

const el = (id) => document.getElementById(id);
const canvas = el('canvas');
const ctx = canvas.getContext('2d');

/* ------------------------------------------------------------------ api */

function encodePath(path) {
  return path.split('/').map(encodeURIComponent).join('/');
}

async function api(url, options = {}) {
  const response = await fetch(url, options);
  if (!response.ok) {
    let detail = response.statusText;
    try { detail = (await response.json()).detail || detail; } catch (_) { /* not json */ }
    throw new Error(detail);
  }
  const type = response.headers.get('content-type') || '';
  return type.includes('application/json') ? response.json() : response;
}

const apiJson = (url, method, body) =>
  api(url, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });

let toastTimer = null;
function toast(message, kind = '') {
  const node = el('toast');
  node.textContent = message;
  node.className = 'toast' + (kind ? ` toast--${kind}` : '');
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.hidden = true; }, 4200);
}

/* -------------------------------------------------------------- geometry */

function pointInPolygon(x, y, polygon) {
  if (!polygon || polygon.length < 3) return false;
  let inside = false;
  for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i++) {
    const [xi, yi] = polygon[i];
    const [xj, yj] = polygon[j];
    if ((yi > y) !== (yj > y) && x < ((xj - xi) * (y - yi)) / (yj - yi + 1e-12) + xi) inside = !inside;
  }
  return inside;
}

/** Boxes that currently count, with their position in the master list. */
function visibleBoxes() {
  const detail = state.detail;
  if (!detail) return [];
  const threshold = detail.threshold;
  const above = detail.boxes
    .map((box, index) => ({ index, box }))
    .filter(({ box }) => box[4] >= threshold);

  if (detail.roi && detail.roi.length >= 3) {
    return above.filter(({ box }) =>
      pointInPolygon((box[0] + box[2]) / 2, (box[1] + box[3]) / 2, detail.roi));
  }
  if (detail.string_detection && detail.mask_indices) {
    const allowed = new Set(detail.mask_indices);
    return above.filter(({ index }) => allowed.has(index));
  }
  return above;
}

const toScreen = (x, y) => [x * state.view.scale + state.view.x, y * state.view.scale + state.view.y];
const toImage = (x, y) => [(x - state.view.x) / state.view.scale, (y - state.view.y) / state.view.scale];

function pointerPos(event) {
  const rect = canvas.getBoundingClientRect();
  return [event.clientX - rect.left, event.clientY - rect.top];
}

/* -------------------------------------------------------------- painting */

let drawScheduled = false;
function scheduleDraw() {
  if (drawScheduled) return;
  drawScheduled = true;
  requestAnimationFrame(() => { drawScheduled = false; draw(); });
}

function resizeCanvas() {
  const wrap = el('canvas-wrap');
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.max(1, Math.round(wrap.clientWidth * ratio));
  canvas.height = Math.max(1, Math.round(wrap.clientHeight * ratio));
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  scheduleDraw();
}

function draw() {
  const width = canvas.width / (window.devicePixelRatio || 1);
  const height = canvas.height / (window.devicePixelRatio || 1);
  ctx.clearRect(0, 0, width, height);
  if (!state.img) return;

  const { scale, x, y } = state.view;
  ctx.imageSmoothingQuality = 'high';
  ctx.drawImage(state.img, x, y, state.img.naturalWidth * scale, state.img.naturalHeight * scale);

  // Region of interest, drawn under the boxes.
  const roi = state.roiDraft || (state.detail && state.detail.roi);
  if (roi && roi.length) {
    ctx.beginPath();
    roi.forEach(([px, py], index) => {
      const [sx, sy] = toScreen(px, py);
      index === 0 ? ctx.moveTo(sx, sy) : ctx.lineTo(sx, sy);
    });
    if (!state.roiDraft) ctx.closePath();
    ctx.strokeStyle = '#2563eb';
    ctx.lineWidth = 2;
    ctx.setLineDash(state.roiDraft ? [7, 5] : []);
    ctx.stroke();
    ctx.setLineDash([]);
    if (!state.roiDraft) {
      ctx.fillStyle = 'rgba(37, 99, 235, .08)';
      ctx.fill();
    }
    roi.forEach(([px, py]) => {
      const [sx, sy] = toScreen(px, py);
      ctx.fillStyle = '#2563eb';
      ctx.beginPath();
      ctx.arc(sx, sy, 4, 0, Math.PI * 2);
      ctx.fill();
    });
  }

  // Detection boxes.
  const boxes = visibleBoxes();
  ctx.lineWidth = 2;
  for (const { index, box } of boxes) {
    const [sx1, sy1] = toScreen(box[0], box[1]);
    const [sx2, sy2] = toScreen(box[2], box[3]);
    const hovered = state.hover === index;
    ctx.strokeStyle = hovered ? '#f59e0b' : '#ef4444';
    ctx.strokeRect(sx1, sy1, sx2 - sx1, sy2 - sy1);
    if (hovered && state.mode === 'boxes') {
      ctx.fillStyle = '#f59e0b';
      for (const [hx, hy] of [[sx1, sy1], [sx2, sy1], [sx1, sy2], [sx2, sy2]]) {
        ctx.fillRect(hx - 3, hy - 3, 6, 6);
      }
    }
  }

  // Box being drawn right now.
  if (state.drag && state.drag.type === 'new' && state.drag.rect) {
    const [sx1, sy1] = toScreen(state.drag.rect[0], state.drag.rect[1]);
    const [sx2, sy2] = toScreen(state.drag.rect[2], state.drag.rect[3]);
    ctx.strokeStyle = '#2563eb';
    ctx.setLineDash([5, 4]);
    ctx.strokeRect(sx1, sy1, sx2 - sx1, sy2 - sy1);
    ctx.setLineDash([]);
  }
}

function fitToWindow() {
  if (!state.img) return;
  const wrap = el('canvas-wrap');
  const scale = Math.min(
    wrap.clientWidth / state.img.naturalWidth,
    wrap.clientHeight / state.img.naturalHeight,
  );
  state.view.scale = scale;
  state.view.x = (wrap.clientWidth - state.img.naturalWidth * scale) / 2;
  state.view.y = (wrap.clientHeight - state.img.naturalHeight * scale) / 2;
  updateZoomLabel();
  scheduleDraw();
}

function zoomAt(screenX, screenY, factor) {
  if (!state.img) return;
  const next = Math.min(20, Math.max(0.02, state.view.scale * factor));
  const ratio = next / state.view.scale;
  state.view.x = screenX - (screenX - state.view.x) * ratio;
  state.view.y = screenY - (screenY - state.view.y) * ratio;
  state.view.scale = next;
  updateZoomLabel();
  scheduleDraw();
}

function updateZoomLabel() {
  el('zoom-label').textContent = `${Math.round(state.view.scale * 100)}%`;
}

/* --------------------------------------------------------- hit detection */

function hitTest(imageX, imageY) {
  const grab = HANDLE_PX / state.view.scale;
  const boxes = visibleBoxes();
  for (let i = boxes.length - 1; i >= 0; i--) {
    const { index, box } = boxes[i];
    const [x1, y1, x2, y2] = box;
    const nearLeft = Math.abs(imageX - x1) <= grab;
    const nearRight = Math.abs(imageX - x2) <= grab;
    const nearTop = Math.abs(imageY - y1) <= grab;
    const nearBottom = Math.abs(imageY - y2) <= grab;
    const withinX = imageX >= x1 - grab && imageX <= x2 + grab;
    const withinY = imageY >= y1 - grab && imageY <= y2 + grab;

    if (withinX && withinY) {
      if (nearLeft && nearTop) return { index, handle: 'nw' };
      if (nearRight && nearTop) return { index, handle: 'ne' };
      if (nearLeft && nearBottom) return { index, handle: 'sw' };
      if (nearRight && nearBottom) return { index, handle: 'se' };
      if (nearLeft) return { index, handle: 'w' };
      if (nearRight) return { index, handle: 'e' };
      if (nearTop) return { index, handle: 'n' };
      if (nearBottom) return { index, handle: 's' };
      if (imageX >= x1 && imageX <= x2 && imageY >= y1 && imageY <= y2) return { index, handle: 'move' };
    }
  }
  return null;
}

const CURSORS = {
  nw: 'nwse-resize', se: 'nwse-resize',
  ne: 'nesw-resize', sw: 'nesw-resize',
  n: 'ns-resize', s: 'ns-resize',
  e: 'ew-resize', w: 'ew-resize',
  move: 'move',
};

/* --------------------------------------------------------- box mutations */

let boxSaveTimer = null;
function persistBoxes() {
  clearTimeout(boxSaveTimer);
  boxSaveTimer = setTimeout(async () => {
    if (!state.current || !state.detail) return;
    try {
      const result = await apiJson(`/api/boxes/${encodePath(state.current)}`, 'PUT', { boxes: state.detail.boxes });
      state.detail.mask_indices = result.mask_indices;
      applyStats(result.stats);
      scheduleDraw();
    } catch (error) {
      toast(`Could not save boxes: ${error.message}`, 'error');
    }
  }, 250);
}

/* ----------------------------------------------------------- interaction */

canvas.addEventListener('wheel', (event) => {
  event.preventDefault();
  const [x, y] = pointerPos(event);
  zoomAt(x, y, event.deltaY < 0 ? 1.15 : 1 / 1.15);
}, { passive: false });

canvas.addEventListener('pointerdown', (event) => {
  if (!state.img || event.button === 2) return;
  const [px, py] = pointerPos(event);
  const [ix, iy] = toImage(px, py);
  // Capturing keeps a drag alive when the finger or cursor leaves the canvas,
  // but it throws if the pointer is already gone. Losing capture only costs a
  // little robustness at the edges; letting it throw here would abort the
  // handler and drop the drag entirely.
  try {
    canvas.setPointerCapture(event.pointerId);
  } catch (_) { /* pointer no longer active */ }

  const wantsPan = state.mode === 'pan' || state.spaceDown || event.button === 1;
  if (wantsPan) {
    state.drag = { type: 'pan', startX: px, startY: py, originX: state.view.x, originY: state.view.y };
    canvas.classList.add('is-panning');
    return;
  }

  if (state.mode === 'roi') {
    if (!state.roiDraft) state.roiDraft = [];
    const first = state.roiDraft[0];
    if (first && state.roiDraft.length >= 3) {
      const [fx, fy] = toScreen(first[0], first[1]);
      if (Math.hypot(fx - px, fy - py) <= 12) { finishRoi(); return; }
    }
    state.roiDraft.push([ix, iy]);
    scheduleDraw();
    return;
  }

  const hit = hitTest(ix, iy);
  if (hit) {
    state.drag = {
      type: hit.handle === 'move' ? 'move' : 'resize',
      handle: hit.handle,
      index: hit.index,
      startX: ix,
      startY: iy,
      original: state.detail.boxes[hit.index].slice(),
    };
  } else {
    state.drag = { type: 'new', startX: ix, startY: iy, rect: null };
  }
});

canvas.addEventListener('pointermove', (event) => {
  if (!state.img) return;
  const [px, py] = pointerPos(event);
  const [ix, iy] = toImage(px, py);
  const drag = state.drag;

  if (!drag) {
    if (state.mode === 'boxes') {
      const hit = hitTest(ix, iy);
      const nextHover = hit ? hit.index : null;
      canvas.style.cursor = hit ? CURSORS[hit.handle] : 'crosshair';
      if (nextHover !== state.hover) { state.hover = nextHover; scheduleDraw(); }
    } else {
      canvas.style.cursor = '';
      if (state.hover !== null) { state.hover = null; scheduleDraw(); }
    }
    if (state.mode === 'roi' && state.roiDraft) scheduleDraw();
    return;
  }

  if (drag.type === 'pan') {
    state.view.x = drag.originX + (px - drag.startX);
    state.view.y = drag.originY + (py - drag.startY);
    scheduleDraw();
    return;
  }

  if (drag.type === 'new') {
    drag.rect = [Math.min(drag.startX, ix), Math.min(drag.startY, iy), Math.max(drag.startX, ix), Math.max(drag.startY, iy)];
    scheduleDraw();
    return;
  }

  const box = state.detail.boxes[drag.index];
  const [ox1, oy1, ox2, oy2] = drag.original;
  const dx = ix - drag.startX;
  const dy = iy - drag.startY;

  if (drag.type === 'move') {
    box[0] = ox1 + dx; box[1] = oy1 + dy; box[2] = ox2 + dx; box[3] = oy2 + dy;
  } else {
    let [x1, y1, x2, y2] = [ox1, oy1, ox2, oy2];
    if (drag.handle.includes('w')) x1 = ox1 + dx;
    if (drag.handle.includes('e')) x2 = ox2 + dx;
    if (drag.handle.includes('n')) y1 = oy1 + dy;
    if (drag.handle.includes('s')) y2 = oy2 + dy;
    box[0] = Math.min(x1, x2); box[1] = Math.min(y1, y2);
    box[2] = Math.max(x1, x2); box[3] = Math.max(y1, y2);
  }
  scheduleDraw();
});

canvas.addEventListener('pointerup', (event) => {
  const drag = state.drag;
  state.drag = null;
  canvas.classList.remove('is-panning');
  if (!drag) return;
  if (canvas.hasPointerCapture(event.pointerId)) canvas.releasePointerCapture(event.pointerId);

  if (drag.type === 'pan') return;

  if (drag.type === 'new') {
    const rect = drag.rect;
    if (rect && (rect[2] - rect[0]) * state.view.scale > MIN_BOX_PX
             && (rect[3] - rect[1]) * state.view.scale > MIN_BOX_PX) {
      // User-drawn boxes get confidence 1.0, as in the desktop application.
      state.detail.boxes.push([Math.round(rect[0]), Math.round(rect[1]), Math.round(rect[2]), Math.round(rect[3]), 1.0]);
      persistBoxes();
    }
    scheduleDraw();
    return;
  }

  const box = state.detail.boxes[drag.index];
  for (let i = 0; i < 4; i++) box[i] = Math.round(box[i]);
  persistBoxes();
});

canvas.addEventListener('contextmenu', (event) => {
  event.preventDefault();
  if (!state.img || !state.detail || state.mode !== 'boxes') return;
  const [px, py] = pointerPos(event);
  const hit = hitTest(...toImage(px, py));
  if (!hit) return;
  state.detail.boxes.splice(hit.index, 1);
  state.hover = null;
  persistBoxes();
  scheduleDraw();
});

window.addEventListener('keydown', (event) => {
  if (event.code === 'Space' && !event.repeat && event.target === document.body) {
    event.preventDefault();
    state.spaceDown = true;
    canvas.style.cursor = 'grab';
  }
  if (state.mode === 'roi' && state.roiDraft) {
    if (event.key === 'Enter') finishRoi();
    if (event.key === 'Escape') { state.roiDraft = null; scheduleDraw(); }
  }
});

window.addEventListener('keyup', (event) => {
  if (event.code === 'Space') { state.spaceDown = false; canvas.style.cursor = ''; }
});

window.addEventListener('resize', resizeCanvas);

/* ------------------------------------------------------------------- roi */

async function finishRoi() {
  const points = state.roiDraft;
  state.roiDraft = null;
  if (!points || points.length < 3) { scheduleDraw(); return; }
  try {
    const result = await apiJson(`/api/settings/${encodePath(state.current)}`, 'PUT', { roi: points });
    state.detail.roi = points;
    applyStats(result.stats);
    updateRoiControls();
    scheduleDraw();
    toast('Region of interest applied', 'success');
  } catch (error) {
    toast(`Could not apply the region: ${error.message}`, 'error');
  }
}

async function clearRoi() {
  if (!state.current) return;
  try {
    const result = await apiJson(`/api/settings/${encodePath(state.current)}`, 'PUT', { clear_roi: true });
    state.detail.roi = null;
    state.roiDraft = null;
    applyStats(result.stats);
    updateRoiControls();
    scheduleDraw();
  } catch (error) {
    toast(`Could not clear the region: ${error.message}`, 'error');
  }
}

function updateRoiControls() {
  el('roi-clear').hidden = !(state.detail && state.detail.roi);
}

/* -------------------------------------------------------------- the list */

function renderImageList() {
  const list = el('image-list');
  list.innerHTML = '';

  if (!state.images.length) {
    list.innerHTML = '<li class="imagelist__empty">No pictures yet. Use <strong>Upload pictures</strong> to begin.</li>';
    return;
  }

  const currentFolder = state.current ? state.current.split('/').slice(0, -1).join('/') : null;

  for (const image of state.images) {
    const folder = image.rel_path.split('/').slice(0, -1).join('/');
    const item = document.createElement('li');
    item.className = 'imagelist__item';
    if (image.rel_path === state.current) item.classList.add('is-active');
    else if (currentFolder !== null && folder === currentFolder) item.classList.add('is-sibling');
    if (!image.analyzed) item.classList.add('is-pending');

    const thumb = document.createElement('img');
    thumb.className = 'imagelist__thumb';
    thumb.loading = 'lazy';
    thumb.alt = '';
    if (image.analyzed) thumb.src = `/api/thumb/${encodePath(image.rel_path)}`;

    // Folder and file are separate elements: a path in a single truncated line
    // reads badly, and the subfolder matters for the statistics.
    const name = document.createElement('span');
    name.className = 'imagelist__name';
    name.title = image.rel_path;
    if (folder) {
      const folderLabel = document.createElement('small');
      folderLabel.className = 'imagelist__folder';
      folderLabel.textContent = folder;
      name.append(folderLabel);
    }
    const fileLabel = document.createElement('span');
    fileLabel.className = 'imagelist__file';
    fileLabel.textContent = image.rel_path.split('/').pop();
    name.append(fileLabel);

    const count = document.createElement('span');
    count.className = 'imagelist__count';
    count.textContent = image.analyzed ? image.count : '–';

    item.append(thumb, name, count);
    item.addEventListener('click', () => selectImage(image.rel_path));
    list.append(item);
  }
}

async function selectImage(relPath) {
  const entry = state.images.find((image) => image.rel_path === relPath);
  if (!entry || !entry.analyzed) {
    toast('This picture has not been analysed yet.');
    return;
  }
  state.current = relPath;
  state.roiDraft = null;
  state.hover = null;
  renderImageList();

  try {
    state.detail = await api(`/api/boxes/${encodePath(relPath)}`);
  } catch (error) {
    toast(`Could not load the picture: ${error.message}`, 'error');
    return;
  }

  el('threshold').disabled = false;
  el('threshold').value = state.detail.threshold;
  el('threshold-value').textContent = Number(state.detail.threshold).toFixed(2);
  el('threshold-all').disabled = false;
  el('string-detection').disabled = !state.detail.has_mask;
  el('string-detection').checked = state.detail.string_detection;
  el('string-all').disabled = false;
  el('string-hint').hidden = state.detail.has_mask;
  updateRoiControls();

  loadImageVariant();
  refreshStats();
}

function loadImageVariant() {
  const detail = state.detail;
  const variant = detail.string_detection && detail.has_glined ? 'glined' : 'base';
  const relPath = state.current;
  const image = new Image();
  image.onload = () => {
    if (state.current !== relPath) return;  // the user moved on while it loaded
    // Only reframe when a different picture arrives; switching between the
    // plain and green-string version keeps the current zoom and pan.
    const isNewPicture = state.imgRel !== relPath;
    state.img = image;
    state.imgRel = relPath;
    state.imgVariant = variant;
    el('canvas-message').hidden = true;
    if (isNewPicture) fitToWindow(); else scheduleDraw();
  };
  image.onerror = () => toast('The picture could not be displayed.', 'error');
  image.src = `/api/image/${encodePath(relPath)}?variant=${variant}`;
}

/* ------------------------------------------------------------ statistics */

function applyStats(stats) {
  if (!stats) return;
  el('stat-image').textContent = stats.image;
  el('stat-subfolder').textContent = stats.subfolder;
  el('stat-subfolder-label').textContent =
    stats.subfolder_name ? `Subfolder (${stats.subfolder_name})` : 'Current subfolder';
  el('stat-total').textContent = stats.total;
  el('stat-images').textContent = `${stats.images} image${stats.images === 1 ? '' : 's'}`;
  for (const image of state.images) {
    if (stats.counts && image.rel_path in stats.counts) image.count = stats.counts[image.rel_path];
  }
  renderImageList();
}

async function refreshStats() {
  try {
    const data = await api(`/api/state?current=${encodeURIComponent(state.current || '')}`);
    state.images = data.images;
    applyStats(data.stats);
    updateButtons();
  } catch (error) {
    toast(error.message, 'error');
  }
}

function updateButtons() {
  const analysed = state.images.filter((image) => image.analyzed).length;
  el('analyze-btn').disabled = !state.images.length && !state.pendingUploads;
  el('save-btn').disabled = analysed === 0;
  el('download-btn').disabled = !state.lastSavedRun;
}

/* -------------------------------------------------------------- controls */

let thresholdTimer = null;
el('threshold').addEventListener('input', (event) => {
  const value = Number(event.target.value);
  el('threshold-value').textContent = value.toFixed(2);
  if (!state.detail) return;
  state.detail.threshold = value;
  scheduleDraw();
  clearTimeout(thresholdTimer);
  thresholdTimer = setTimeout(async () => {
    try {
      const result = await apiJson(`/api/settings/${encodePath(state.current)}`, 'PUT', { threshold: value });
      applyStats(result.stats);
    } catch (error) {
      toast(error.message, 'error');
    }
  }, 180);
});

el('threshold-all').addEventListener('click', async () => {
  if (!state.detail) return;
  try {
    const result = await apiJson('/api/apply-all', 'POST', {
      threshold: state.detail.threshold,
      current: state.current,
    });
    applyStats(result.stats);
    toast(`Threshold ${state.detail.threshold.toFixed(2)} applied to every image`, 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
});

el('string-detection').addEventListener('change', async (event) => {
  if (!state.detail) return;
  const enabled = event.target.checked;
  try {
    const result = await apiJson(`/api/settings/${encodePath(state.current)}`, 'PUT', { string_detection: enabled });
    state.detail.string_detection = enabled;
    if (enabled && state.detail.mask_indices === null) {
      state.detail = await api(`/api/boxes/${encodePath(state.current)}`);
    }
    applyStats(result.stats);
    loadImageVariant();
    scheduleDraw();
  } catch (error) {
    toast(error.message, 'error');
    event.target.checked = !enabled;
  }
});

el('string-all').addEventListener('click', async () => {
  if (!state.detail) return;
  try {
    const result = await apiJson('/api/apply-all', 'POST', {
      string_detection: state.detail.string_detection,
      current: state.current,
    });
    applyStats(result.stats);
    toast('String setting applied to every image', 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
});

el('roi-clear').addEventListener('click', clearRoi);
el('zoom-in').addEventListener('click', () => zoomAt(canvas.clientWidth / 2, canvas.clientHeight / 2, 1.25));
el('zoom-out').addEventListener('click', () => zoomAt(canvas.clientWidth / 2, canvas.clientHeight / 2, 1 / 1.25));
el('zoom-fit').addEventListener('click', fitToWindow);

const HINTS = {
  boxes: 'Drag to add a box · drag a box to move · corners to resize · right-click to delete',
  pan: 'Drag to move the picture · scroll to zoom',
  roi: 'Click to place points · click the first point or press Enter to close · Esc to cancel',
};

document.querySelectorAll('.tool[data-mode]').forEach((button) => {
  button.addEventListener('click', () => {
    state.mode = button.dataset.mode;
    document.querySelectorAll('.tool[data-mode]').forEach((other) => other.classList.toggle('is-active', other === button));
    canvas.className = `mode-${state.mode}`;
    el('mode-hint').textContent = HINTS[state.mode];
    if (state.mode !== 'roi') state.roiDraft = null;
    scheduleDraw();
  });
});

/* ------------------------------------------------------------- uploading */

el('upload-btn').addEventListener('click', () => el('file-input').click());

el('file-input').addEventListener('change', (event) => {
  const files = Array.from(event.target.files || []);
  event.target.value = '';
  if (files.length) uploadFiles(files);
});

document.addEventListener('dragover', (event) => event.preventDefault());

document.addEventListener('drop', async (event) => {
  event.preventDefault();
  const transfer = event.dataTransfer;
  if (!transfer) return;

  // Walk dropped directories so a whole folder tree keeps its structure, the
  // way the desktop application reads a folder and its subfolders.
  const entries = Array.from(transfer.items || [])
    .map((item) => (item.webkitGetAsEntry ? item.webkitGetAsEntry() : null))
    .filter(Boolean);

  if (entries.length) {
    const collected = [];
    await Promise.all(entries.map((entry) => walkEntry(entry, '', collected)));
    if (collected.length) uploadFiles(collected);
    return;
  }

  const files = Array.from(transfer.files || []);
  if (files.length) uploadFiles(files.map((file) => ({ file, path: file.name })));
});

/** Depth-first walk of a dropped file or directory entry. */
function walkEntry(entry, prefix, collected) {
  return new Promise((resolve) => {
    const path = prefix ? `${prefix}/${entry.name}` : entry.name;
    if (entry.isFile) {
      entry.file((file) => { collected.push({ file, path }); resolve(); }, resolve);
      return;
    }
    if (!entry.isDirectory) { resolve(); return; }

    const reader = entry.createReader();
    const children = [];
    const readBatch = () => reader.readEntries(async (batch) => {
      if (!batch.length) {
        await Promise.all(children.map((child) => walkEntry(child, path, collected)));
        resolve();
        return;
      }
      children.push(...batch);
      readBatch();  // readEntries returns at most 100 entries per call
    }, resolve);
    readBatch();
  });
}

/** `items` is a list of File objects or {file, path} pairs. */
async function uploadFiles(items) {
  const files = items.map((item) => (item.file ? item : { file: item, path: item.webkitRelativePath || item.name }));
  const form = new FormData();
  for (const { file, path } of files) {
    form.append('files', file, file.name);
    form.append('paths', path);
  }
  setProgress(0.05, `Uploading ${files.length} picture${files.length === 1 ? '' : 's'}…`);
  try {
    const result = await api('/api/upload', { method: 'POST', body: form });
    setProgress(0, 'Ready');
    if (result.rejected.length) {
      toast(`Skipped unsupported file${result.rejected.length === 1 ? '' : 's'}: ${result.rejected.join(', ')}`, 'error');
    }
    if (result.accepted) {
      state.pendingUploads = true;
      toast(`${result.accepted} picture${result.accepted === 1 ? '' : 's'} ready — press Analyse`, 'success');
      el('analyze-btn').disabled = false;
      el('canvas-message').innerHTML = '<p>Pictures uploaded. Press <strong>Analyse</strong> to count the mites.</p>';
    }
    await refreshStats();
  } catch (error) {
    setProgress(0, 'Ready');
    toast(`Upload failed: ${error.message}`, 'error');
  }
}

el('clear-btn').addEventListener('click', async () => {
  if (!confirm('Remove every picture and its detections from this workspace?')) return;
  try {
    await api('/api/images', { method: 'DELETE' });
    state.current = null;
    state.detail = null;
    state.img = null;
    state.pendingUploads = false;
    el('canvas-message').hidden = false;
    el('canvas-message').innerHTML = '<p>Upload sticky-sheet pictures and press <strong>Analyse</strong>.</p>';
    scheduleDraw();
    await refreshStats();
  } catch (error) {
    toast(error.message, 'error');
  }
});

/* ------------------------------------------------------------- analysing */

el('analyze-btn').addEventListener('click', async () => {
  try {
    await api('/api/analyze', { method: 'POST' });
    el('analyze-btn').disabled = true;
    el('canvas-message').hidden = false;
    el('canvas-message').innerHTML = '<p>Analysis in progress, please wait…</p>';
    pollJob();
  } catch (error) {
    toast(error.message, 'error');
  }
});

function setProgress(fraction, message) {
  el('progress-bar').style.width = `${Math.round(fraction * 100)}%`;
  el('progress-label').textContent = message;
}

async function pollJob() {
  if (state.polling) return;
  state.polling = true;
  while (true) {
    let job;
    try {
      job = await api('/api/job');
    } catch (error) {
      break;
    }
    setProgress(job.progress, job.message);
    if (!job.running) {
      if (job.error) toast(`Analysis failed: ${job.error}`, 'error');
      await refreshStats();
      el('analyze-btn').disabled = false;
      const first = state.images.find((image) => image.analyzed);
      if (!state.current && first) await selectImage(first.rel_path);
      else if (state.current) await selectImage(state.current);
      else el('canvas-message').innerHTML = '<p>Nothing to show yet.</p>';
      break;
    }
    await new Promise((resolve) => setTimeout(resolve, 700));
  }
  state.polling = false;
}

/* ---------------------------------------------------------------- saving */

el('save-btn').addEventListener('click', async () => {
  const name = el('run-name').value.trim();
  el('save-btn').disabled = true;
  try {
    const result = await apiJson('/api/save', 'POST', { name: name || null });
    state.lastSavedRun = result.name;
    el('run-name').value = result.name;
    el('download-btn').disabled = false;
    el('save-hint').textContent = `Saved ${result.images} images (${result.total} mites) to ${result.path}`;
    toast(`Results saved as “${result.name}”`, 'success');
  } catch (error) {
    toast(error.message, 'error');
  } finally {
    el('save-btn').disabled = false;
  }
});

el('download-btn').addEventListener('click', () => {
  if (state.lastSavedRun) window.location = `/api/download?name=${encodeURIComponent(state.lastSavedRun)}`;
});

/* -------------------------------------------------------- folder browser */

const browseState = { path: '', selected: new Set() };

el('browse-btn').addEventListener('click', () => {
  browseState.selected.clear();
  loadBrowser('');
  el('browse-modal').showModal();
});

async function loadBrowser(path) {
  try {
    const data = await api(`/api/browse?path=${encodeURIComponent(path)}`);
    browseState.path = data.path;
    el('browse-path').textContent = `/data/input/${data.path}`;
    const list = el('browse-list');
    list.innerHTML = '';

    if (data.parent !== null && data.path) {
      const up = document.createElement('li');
      up.textContent = '⬅ ..';
      up.addEventListener('click', () => loadBrowser(data.parent));
      list.append(up);
    }
    for (const folder of data.folders) {
      const item = document.createElement('li');
      const check = document.createElement('input');
      check.type = 'checkbox';
      check.checked = browseState.selected.has(folder.path);
      check.addEventListener('click', (event) => {
        event.stopPropagation();
        check.checked ? browseState.selected.add(folder.path) : browseState.selected.delete(folder.path);
      });
      const label = document.createElement('span');
      label.textContent = `📁 ${folder.name}`;
      item.append(check, label);
      label.addEventListener('click', () => loadBrowser(folder.path));
      list.append(item);
    }
    for (const image of data.images) {
      const item = document.createElement('li');
      const check = document.createElement('input');
      check.type = 'checkbox';
      check.checked = browseState.selected.has(image.path);
      check.addEventListener('change', () => {
        check.checked ? browseState.selected.add(image.path) : browseState.selected.delete(image.path);
      });
      const label = document.createElement('span');
      label.textContent = `🖼 ${image.name}`;
      item.append(check, label);
      item.addEventListener('click', (event) => { if (event.target !== check) check.click(); });
      list.append(item);
    }
    if (!data.folders.length && !data.images.length) {
      list.innerHTML = '<li>This folder holds no supported pictures.</li>';
    }
  } catch (error) {
    toast(error.message, 'error');
  }
}

el('browse-add').addEventListener('click', async () => {
  const paths = Array.from(browseState.selected);
  if (!paths.length) { toast('Select at least one picture or folder.'); return; }
  try {
    const result = await apiJson('/api/import', 'POST', { paths });
    el('browse-modal').close();
    state.pendingUploads = true;
    el('analyze-btn').disabled = false;
    toast(`${result.accepted} picture${result.accepted === 1 ? '' : 's'} added — press Analyse`, 'success');
    await refreshStats();
  } catch (error) {
    toast(error.message, 'error');
  }
});

/* ----------------------------------------------------------------- start */

async function init() {
  resizeCanvas();
  try {
    const data = await api('/api/state');
    state.images = data.images;
    el('browse-btn').hidden = !data.input_mounted;
    applyStats(data.stats);
    updateButtons();
    if (data.job.running) { pollJob(); return; }
    const first = state.images.find((image) => image.analyzed);
    if (first) await selectImage(first.rel_path);
    else if (state.images.length) {
      state.pendingUploads = true;
      el('analyze-btn').disabled = false;
      el('canvas-message').innerHTML = '<p>Pictures are waiting. Press <strong>Analyse</strong> to count the mites.</p>';
    }
  } catch (error) {
    toast(error.message, 'error');
  }
}

init();
