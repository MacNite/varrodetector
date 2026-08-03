/* VarroDetector browser interface.
 *
 * The viewer mirrors the desktop application: pan and zoom over the full
 * resolution picture, boxes that can be drawn, moved, resized and deleted, a
 * per-image confidence threshold, green-string filtering and a polygonal
 * region of interest. All state lives on the server, so a reload picks the
 * workspace back up where it was left.
 */

'use strict';

/* A finger is a far blunter instrument than a mouse pointer, so the grab
   radius and the "was that a drag or a tap?" threshold both grow on touch. */
const COARSE = window.matchMedia('(pointer: coarse)').matches;
const HANDLE_PX = COARSE ? 18 : 9;   // grab radius for resize handles, screen px
const MIN_BOX_PX = COARSE ? 14 : 4;  // ignore accidental drags smaller than this
const LONG_PRESS_MS = 500;           // press-and-hold on a box deletes it
const DOUBLE_TAP_MS = 320;
const UNDO_DEPTH = 30;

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
    // A session that ran out mid-use looks like any other failure to the code
    // that asked, so catch it here and put the sign-in screen back up rather
    // than leaving a workspace on screen that no longer answers.
    if (response.status === 401 && account.enabled && !url.startsWith('/api/auth')) {
      showGate('login', { title: 'Sign in', text: 'Your session has ended. Please sign in again.' });
    }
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
      const size = COARSE ? 12 : 6;
      for (const [hx, hy] of [[sx1, sy1], [sx2, sy1], [sx1, sy2], [sx2, sy2]]) {
        ctx.fillRect(hx - size / 2, hy - size / 2, size, size);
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

function fitScale() {
  if (!state.img) return 1;
  const wrap = el('canvas-wrap');
  return Math.min(
    wrap.clientWidth / state.img.naturalWidth,
    wrap.clientHeight / state.img.naturalHeight,
  );
}

function fitToWindow() {
  if (!state.img) return;
  const wrap = el('canvas-wrap');
  const scale = fitScale();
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
  const boxes = visibleBoxes();
  for (let i = boxes.length - 1; i >= 0; i--) {
    const { index, box } = boxes[i];
    const [x1, y1, x2, y2] = box;
    // The grab radius is a screen distance, so zoomed out it covers a huge
    // area of the picture: at "fit" on a phone a mite is a few pixels across
    // and every tap would land on some box, making it impossible to draw a
    // new one. Never reach further than the box is big.
    const grab = Math.min(
      HANDLE_PX / state.view.scale,
      Math.max(x2 - x1, y2 - y1) * 0.6,
    );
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

/* Boxes are easy to nudge by accident with a thumb and, on a touchscreen,
   there is no right-click to take a mistake back — so every change to the box
   list is undoable. The stack holds whole box lists: they are small, and it
   keeps undo correct no matter what kind of edit was made. */
const undoStack = [];

function snapshotBoxes() {
  return state.detail ? state.detail.boxes.map((box) => box.slice()) : null;
}

function pushUndo(snapshot) {
  const boxes = snapshot || snapshotBoxes();
  if (!boxes) return;
  undoStack.push(boxes);
  if (undoStack.length > UNDO_DEPTH) undoStack.shift();
  updateUndoButton();
}

function undo() {
  const previous = undoStack.pop();
  updateUndoButton();
  if (!previous || !state.detail) return;
  state.detail.boxes = previous;
  state.hover = null;
  persistBoxes();
  scheduleDraw();
}

function updateUndoButton() {
  el('undo-btn').disabled = !undoStack.length;
}

function deleteBox(index) {
  if (!state.detail || !state.detail.boxes[index]) return;
  pushUndo();
  state.detail.boxes.splice(index, 1);
  state.hover = null;
  persistBoxes();
  scheduleDraw();
}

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

/* Every pointer currently on the canvas. One is a drag; two are a pinch. */
const pointers = new Map();
let pinch = null;
let longPress = null;
let longPressTimer = null;
let lastTap = { time: 0, x: 0, y: 0 };
let ignoreTapsUntil = 0;

function cancelLongPress() {
  clearTimeout(longPressTimer);
  longPressTimer = null;
  longPress = null;
}

/** Undo an in-flight drag, e.g. when a second finger turns it into a pinch. */
function abortDrag() {
  const drag = state.drag;
  state.drag = null;
  canvas.classList.remove('is-panning');
  if (!drag) return;
  if ((drag.type === 'move' || drag.type === 'resize') && state.detail) {
    state.detail.boxes[drag.index] = drag.original.slice();
  }
  scheduleDraw();
}

function beginPinch() {
  abortDrag();
  cancelLongPress();
  const [a, b] = [...pointers.values()];
  pinch = {
    distance: Math.hypot(a[0] - b[0], a[1] - b[1]) || 1,
    x: (a[0] + b[0]) / 2,
    y: (a[1] + b[1]) / 2,
  };
}

function updatePinch() {
  const [a, b] = [...pointers.values()];
  const distance = Math.hypot(a[0] - b[0], a[1] - b[1]) || 1;
  const x = (a[0] + b[0]) / 2;
  const y = (a[1] + b[1]) / 2;
  // Two fingers do both jobs at once: the midpoint drags the picture and the
  // spread between them scales it around that same midpoint.
  state.view.x += x - pinch.x;
  state.view.y += y - pinch.y;
  pinch.x = x;
  pinch.y = y;
  zoomAt(x, y, distance / pinch.distance);
  pinch.distance = distance;
}

function handleDoubleTap(px, py) {
  const now = performance.now();
  const isDouble = now - lastTap.time < DOUBLE_TAP_MS && Math.hypot(px - lastTap.x, py - lastTap.y) < 34;
  lastTap = isDouble ? { time: 0, x: 0, y: 0 } : { time: now, x: px, y: py };
  if (!isDouble) return false;
  // Zoomed out: jump in on the tapped spot. Zoomed in: back to the whole sheet.
  const fit = fitScale();
  if (state.view.scale < fit * 2) zoomAt(px, py, (fit * 4) / state.view.scale);
  else fitToWindow();
  return true;
}

canvas.addEventListener('wheel', (event) => {
  event.preventDefault();
  const [x, y] = pointerPos(event);
  zoomAt(x, y, event.deltaY < 0 ? 1.15 : 1 / 1.15);
}, { passive: false });

canvas.addEventListener('pointerdown', (event) => {
  if (!state.img || event.button === 2) return;
  const [px, py] = pointerPos(event);
  const [ix, iy] = toImage(px, py);

  pointers.set(event.pointerId, [px, py]);
  if (pointers.size === 2) { beginPinch(); return; }
  if (pointers.size > 2 || pinch) return;
  // A finger lifting out of a pinch must not start a fresh box or pan.
  if (performance.now() < ignoreTapsUntil) return;

  // Capturing keeps a drag alive when the finger or cursor leaves the canvas,
  // but it throws if the pointer is already gone. Losing capture only costs a
  // little robustness at the edges; letting it throw here would abort the
  // handler and drop the drag entirely.
  try {
    canvas.setPointerCapture(event.pointerId);
  } catch (_) { /* pointer no longer active */ }

  if (event.pointerType === 'touch' && handleDoubleTap(px, py)) return;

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
      if (Math.hypot(fx - px, fy - py) <= HANDLE_PX + 6) { finishRoi(); return; }
    }
    state.roiDraft.push([ix, iy]);
    scheduleDraw();
    return;
  }

  const hit = hitTest(ix, iy);
  // A finger has no hover, so a touched box stays highlighted: without that
  // the resize handles are never drawn and resizing cannot be discovered.
  if (event.pointerType === 'touch' && (hit ? hit.index : null) !== state.hover) {
    state.hover = hit ? hit.index : null;
    scheduleDraw();
  }
  if (hit) {
    state.drag = {
      type: hit.handle === 'move' ? 'move' : 'resize',
      handle: hit.handle,
      index: hit.index,
      startX: ix,
      startY: iy,
      original: state.detail.boxes[hit.index].slice(),
      snapshot: snapshotBoxes(),
    };
    // Touch has no right-click, so press-and-hold on a box removes it.
    if (event.pointerType === 'touch') {
      longPress = { x: px, y: py, index: hit.index };
      longPressTimer = setTimeout(() => {
        const index = longPress.index;
        cancelLongPress();
        abortDrag();
        deleteBox(index);
        if (navigator.vibrate) navigator.vibrate(25);
        toast('Box deleted — press ↶ to undo');
      }, LONG_PRESS_MS);
    }
  } else {
    state.drag = { type: 'new', startX: ix, startY: iy, rect: null };
  }
});

canvas.addEventListener('pointermove', (event) => {
  if (!state.img) return;
  const [px, py] = pointerPos(event);
  const [ix, iy] = toImage(px, py);
  const drag = state.drag;

  if (pointers.has(event.pointerId)) pointers.set(event.pointerId, [px, py]);
  if (pinch) {
    if (pointers.size >= 2) updatePinch();
    return;
  }
  if (longPress && Math.hypot(px - longPress.x, py - longPress.y) > 12) cancelLongPress();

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

function endPointer(event) {
  pointers.delete(event.pointerId);
  cancelLongPress();
  if (canvas.hasPointerCapture && canvas.hasPointerCapture(event.pointerId)) {
    canvas.releasePointerCapture(event.pointerId);
  }
  if (pinch) {
    if (pointers.size < 2) {
      pinch = null;
      // Whichever finger is still down would otherwise resume as a one-finger
      // gesture the moment the other one lifts.
      ignoreTapsUntil = performance.now() + 300;
      abortDrag();
    }
    return true;
  }
  return false;
}

canvas.addEventListener('pointerup', (event) => {
  if (endPointer(event)) return;

  const drag = state.drag;
  state.drag = null;
  canvas.classList.remove('is-panning');
  if (!drag) return;

  if (drag.type === 'pan') return;

  if (drag.type === 'new') {
    const rect = drag.rect;
    if (rect && (rect[2] - rect[0]) * state.view.scale > MIN_BOX_PX
             && (rect[3] - rect[1]) * state.view.scale > MIN_BOX_PX) {
      // User-drawn boxes get confidence 1.0, as in the desktop application.
      pushUndo();
      state.detail.boxes.push([Math.round(rect[0]), Math.round(rect[1]), Math.round(rect[2]), Math.round(rect[3]), 1.0]);
      persistBoxes();
    }
    scheduleDraw();
    return;
  }

  const box = state.detail.boxes[drag.index];
  for (let i = 0; i < 4; i++) box[i] = Math.round(box[i]);
  const moved = drag.original.some((value, index) => index < 4 && Math.round(value) !== box[index]);
  if (!moved) return;
  pushUndo(drag.snapshot);
  persistBoxes();
});

canvas.addEventListener('pointercancel', endPointer);

canvas.addEventListener('contextmenu', (event) => {
  event.preventDefault();
  if (!state.img || !state.detail || state.mode !== 'boxes') return;
  const [px, py] = pointerPos(event);
  const hit = hitTest(...toImage(px, py));
  if (hit) deleteBox(hit.index);
});

window.addEventListener('keydown', (event) => {
  const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName);
  if (event.code === 'Space' && !event.repeat && event.target === document.body) {
    event.preventDefault();
    state.spaceDown = true;
    canvas.style.cursor = 'grab';
  }
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'z' && !typing) {
    event.preventDefault();
    undo();
    return;
  }
  if (state.mode === 'roi' && state.roiDraft) {
    if (event.key === 'Enter') finishRoi();
    if (event.key === 'Escape') { state.roiDraft = null; scheduleDraw(); }
  }
  if (event.key === 'Escape') closeSheets();
  if (!typing && !state.roiDraft) {
    if (event.key === 'ArrowLeft') stepImage(-1);
    if (event.key === 'ArrowRight') stepImage(1);
  }
});

window.addEventListener('keyup', (event) => {
  if (event.code === 'Space') { state.spaceDown = false; canvas.style.cursor = ''; }
});

/* Kept in step with the phone breakpoint in style.css. */
const PHONE = window.matchMedia('(max-width: 820px), (max-height: 520px) and (max-width: 1180px)');

window.addEventListener('resize', () => {
  resizeCanvas();
  if (!PHONE.matches) closeSheets();
});

// Turning a phone changes the canvas shape completely; refit rather than
// leaving the picture anchored off in a corner.
window.addEventListener('orientationchange', () => {
  setTimeout(() => { resizeCanvas(); fitToWindow(); }, 250);
});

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
    item.addEventListener('click', () => {
      // On a phone the list is a sheet over the picture: picking one should
      // show it, not leave the sheet covering what was just chosen.
      closeSheets();
      selectImage(image.rel_path);
    });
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
  // Undo entries hold box lists for one picture only.
  undoStack.length = 0;
  updateUndoButton();
  renderImageList();
  updateFilmstrip();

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
  // The count matters most while looking at the picture, and on a phone the
  // statistics panel is a sheet away, so it also floats over the viewer.
  const count = el('hud-count');
  count.hidden = !state.current;
  count.textContent = `${stats.image} mite${stats.image === 1 ? '' : 's'} · ${stats.total} total`;
  renderImageList();
  updateFilmstrip();
}

/* ------------------------------------------------- picture navigation */

function analysedImages() {
  return state.images.filter((image) => image.analyzed);
}

function stepImage(delta) {
  const list = analysedImages();
  if (list.length < 2) return;
  const index = list.findIndex((image) => image.rel_path === state.current);
  const next = list[((index < 0 ? 0 : index + delta) + list.length) % list.length];
  if (next && next.rel_path !== state.current) selectImage(next.rel_path);
}

function updateFilmstrip() {
  const list = analysedImages();
  const strip = el('filmstrip');
  strip.hidden = list.length < 2 || !state.current;
  if (strip.hidden) return;
  const index = list.findIndex((image) => image.rel_path === state.current);
  el('filmstrip-label').textContent = `${index + 1} / ${list.length}`;
  el('prev-image').disabled = list.length < 2;
  el('next-image').disabled = list.length < 2;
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
  const analysed = analysedImages().length;
  el('analyze-btn').disabled = !state.images.length && !state.pendingUploads;
  el('save-btn').disabled = analysed === 0;
  el('download-btn').disabled = !state.lastSavedRun;
  updateFilmstrip();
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

const HINTS = COARSE ? {
  boxes: 'Drag to add a box · drag to move · press and hold a box to delete · pinch to zoom',
  pan: 'Drag to move the picture · pinch or double-tap to zoom',
  roi: 'Tap to place points · tap the first point again to close',
} : {
  boxes: 'Drag to add a box · drag a box to move · corners to resize · right-click to delete',
  pan: 'Drag to move the picture · scroll to zoom',
  roi: 'Click to place points · click the first point or press Enter to close · Esc to cancel',
};

el('mode-hint').textContent = HINTS.boxes;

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

el('undo-btn').addEventListener('click', undo);
el('prev-image').addEventListener('click', () => stepImage(-1));
el('next-image').addEventListener('click', () => stepImage(1));

/* --------------------------------------------------------- phone sheets */
/* Below 820 px the two side panels are bottom sheets driven by the tab bar.
   The same DOM serves both layouts: on a desktop these classes do nothing. */

let openSheetButton = null;

function setSheet(button) {
  const id = button ? button.dataset.sheet : null;
  document.querySelectorAll('.panel').forEach((panel) => {
    panel.classList.toggle('is-open', panel.id === id);
  });
  document.querySelectorAll('.tabbar__btn').forEach((other) => {
    other.classList.toggle('is-active', other === button);
  });
  el('scrim').hidden = !id;
  openSheetButton = button;

  if (button && button.dataset.focus) {
    const target = el(button.dataset.focus);
    if (target) requestAnimationFrame(() => target.scrollIntoView({ block: 'start' }));
  }
}

function closeSheets() {
  if (openSheetButton) setSheet(null);
}

document.querySelectorAll('.tabbar__btn[data-sheet]').forEach((button) => {
  button.addEventListener('click', () => setSheet(openSheetButton === button ? null : button));
});

document.querySelectorAll('[data-close-sheet]').forEach((button) => {
  button.addEventListener('click', closeSheets);
});

el('scrim').addEventListener('click', closeSheets);

el('tab-analyze').addEventListener('click', () => {
  closeSheets();
  el(el('cancel-btn').hidden ? 'analyze-btn' : 'cancel-btn').click();
});

/* ------------------------------------------------------------- uploading */

el('upload-btn').addEventListener('click', () => el('file-input').click());
el('camera-btn').addEventListener('click', () => el('camera-input').click());

const onFilesChosen = (event) => {
  const files = Array.from(event.target.files || []);
  event.target.value = '';
  if (files.length) uploadFiles(files);
};

el('file-input').addEventListener('change', onFilesChosen);
el('camera-input').addEventListener('change', onFilesChosen);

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

el('cancel-btn').addEventListener('click', async () => {
  el('cancel-btn').disabled = true;
  try {
    await api('/api/cancel', { method: 'POST' });
    toast('Stopping after the current picture…');
  } catch (error) {
    toast(error.message, 'error');
  } finally {
    el('cancel-btn').disabled = false;
  }
});

function setProgress(fraction, message) {
  el('progress-bar').style.width = `${Math.round(fraction * 100)}%`;
  el('progress-label').textContent = message;
}

/** Show the analysis as running or idle across the top bar and the tab bar. */
function setRunning(job) {
  const running = Boolean(job && job.running);
  el('cancel-btn').hidden = !(running && job.cancellable);
  el('analyze-btn').disabled = running || !(state.images.length || state.pendingUploads);
  const tab = el('tab-analyze');
  tab.classList.toggle('is-active', running);
  tab.querySelector('.tabbar__icon').textContent = running ? '■' : '▶';
  tab.querySelector('.tabbar__label').textContent = running ? 'Stop' : 'Analyse';
  tab.disabled = running && !job.cancellable;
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
    setRunning(job);
    if (!job.running) {
      if (job.error) toast(`Analysis failed: ${job.error}`, 'error');
      await refreshStats();
      const first = state.images.find((image) => image.analyzed);
      if (!state.current && first) await selectImage(first.rel_path);
      else if (state.current) await selectImage(state.current);
      else el('canvas-message').innerHTML = '<p>Nothing to show yet.</p>';
      break;
    }
    await new Promise((resolve) => setTimeout(resolve, 700));
  }
  setRunning(null);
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

/* -------------------------------------------------------------- accounts */
/* Only in play when the server was started with VD_AUTH=1; otherwise the
   status call reports "disabled" and none of this is ever shown. The server
   decides everything — this only asks what to put on screen. */

const account = { enabled: false, user: null, minPassword: 10, emailEnabled: false };

function gateError(message) {
  const node = el('gate-error');
  node.textContent = message || '';
  node.hidden = !message;
}

function showGate(mode, { title, text } = {}) {
  // A dialog lives in the browser's top layer, above everything: leaving one
  // open would float over the sign-in screen.
  document.querySelectorAll('dialog[open]').forEach((dialog) => dialog.close());
  el('auth-gate').hidden = false;
  el('gate-title').textContent = title || 'Sign in';
  el('gate-text').textContent = text || '';
  el('gate-text').hidden = !text;
  el('login-form').hidden = mode !== 'login';
  el('setup-form').hidden = mode !== 'setup';
  el('invite-form').hidden = mode !== 'invite';
  gateError('');
  const first = document.querySelector('.gate__form:not([hidden]) input:not([readonly])');
  if (first) first.focus();
}

function updateAccountButton() {
  const button = el('account-btn');
  button.hidden = !account.enabled || !account.user;
  if (!account.user) return;
  el('account-name').textContent = account.user.username;
  button.title = account.user.role === 'admin' ? 'Administrator — manage users' : 'Your account';
  el('manage-users-btn').hidden = account.user.role !== 'admin';
}

/** Called once the browser holds a valid session: drop the gate and start. */
async function signedIn(user) {
  account.user = user;
  el('auth-gate').hidden = true;
  updateAccountButton();
  // An invitation link has been used up; leave it out of the address bar so a
  // reload (or a bookmark) does not come back to a dead token.
  if (new URLSearchParams(location.search).has('invite')) {
    history.replaceState({}, '', location.pathname);
  }
  await init();
}

function samePassword(first, second) {
  if (first !== second) { gateError('The two passwords are not the same.'); return false; }
  if (first.length < account.minPassword) {
    gateError(`The password must be at least ${account.minPassword} characters long.`);
    return false;
  }
  return true;
}

el('login-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  gateError('');
  try {
    const result = await apiJson('/api/auth/login', 'POST', {
      username: el('login-username').value.trim(),
      password: el('login-password').value,
    });
    el('login-password').value = '';
    await signedIn(result.user);
  } catch (error) {
    gateError(error.message);
  }
});

el('setup-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  gateError('');
  if (!samePassword(el('setup-password').value, el('setup-password2').value)) return;
  try {
    const result = await apiJson('/api/auth/setup', 'POST', {
      username: el('setup-username').value.trim(),
      password: el('setup-password').value,
      email: el('setup-email').value.trim() || null,
    });
    await signedIn(result.user);
    toast('Administrator account created', 'success');
  } catch (error) {
    gateError(error.message);
  }
});

el('invite-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  gateError('');
  if (!samePassword(el('invite-password').value, el('invite-password2').value)) return;
  try {
    const result = await apiJson('/api/auth/invite/accept', 'POST', {
      token: new URLSearchParams(location.search).get('invite'),
      username: el('invite-username').value.trim(),
      password: el('invite-password').value,
    });
    await signedIn(result.user);
    toast('Welcome to VarroDetector', 'success');
  } catch (error) {
    gateError(error.message);
  }
});

/* ------------------------------------------------------- account dialog */

el('account-btn').addEventListener('click', () => {
  if (!account.user) return;
  const role = account.user.role === 'admin' ? 'administrator' : 'user';
  el('account-summary').textContent = `${account.user.username} · ${role}`;
  el('account-email').value = account.user.email || '';
  el('account-current').value = '';
  el('account-new').value = '';
  el('account-new2').value = '';
  el('account-modal').showModal();
});

el('account-close').addEventListener('click', () => el('account-modal').close());

el('account-email-save').addEventListener('click', async () => {
  try {
    const result = await apiJson('/api/auth/email', 'POST', { email: el('account-email').value.trim() || null });
    account.user.email = result.email;
    toast('E-mail address saved', 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
});

el('account-password-save').addEventListener('click', async () => {
  const next = el('account-new').value;
  if (next !== el('account-new2').value) { toast('The two passwords are not the same.', 'error'); return; }
  try {
    await apiJson('/api/auth/password', 'POST', {
      current_password: el('account-current').value,
      new_password: next,
    });
    el('account-current').value = '';
    el('account-new').value = '';
    el('account-new2').value = '';
    toast('Password changed — other browsers have been signed out', 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
});

el('logout-btn').addEventListener('click', async () => {
  try {
    await api('/api/auth/logout', { method: 'POST' });
  } catch (_) { /* signing out locally is what matters */ }
  location.reload();
});

/* --------------------------------------------------------- user management */

el('manage-users-btn').addEventListener('click', async () => {
  el('account-modal').close();
  el('users-modal').showModal();
  el('invite-hint').textContent = account.emailEnabled
    ? 'The invitation is e-mailed; the link also appears here so you can pass it on yourself.'
    : 'No e-mail relay is configured, so the invitation link appears here for you to send on.';
  await loadUsers();
});

el('users-close').addEventListener('click', () => el('users-modal').close());

async function loadUsers() {
  try {
    const [users, invites] = await Promise.all([api('/api/auth/users'), api('/api/auth/invites')]);
    account.emailEnabled = invites.email_enabled;
    renderUsers(users.users);
    renderInvites(invites.invites);
  } catch (error) {
    toast(error.message, 'error');
  }
}

function tag(text, extra = '') {
  const node = document.createElement('span');
  node.className = `user__tag ${extra}`.trim();
  node.textContent = text;
  return node;
}

function renderUsers(users) {
  const list = el('user-list');
  list.innerHTML = '';
  for (const user of users) {
    const isSelf = account.user && user.id === account.user.id;
    const item = document.createElement('li');

    const name = document.createElement('span');
    name.className = 'user__name';
    name.textContent = user.username;
    item.append(name);
    if (user.role === 'admin') item.append(tag('admin'));
    if (isSelf) item.append(tag('you'));

    const meta = document.createElement('span');
    meta.className = 'user__meta';
    const seen = user.last_login_at ? `last sign-in ${user.last_login_at.slice(0, 10)}` : 'never signed in';
    meta.textContent = user.email ? `${user.email} · ${seen}` : seen;
    item.append(meta);

    const actions = document.createElement('span');
    actions.className = 'user__actions user__spacer';

    // Changing your own role away from admin (and deleting yourself) is refused
    // by the server too; leaving the controls out keeps the offer honest.
    if (!isSelf) {
      const role = document.createElement('select');
      for (const value of ['user', 'admin']) {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = value === 'admin' ? 'Administrator' : 'User';
        option.selected = user.role === value;
        role.append(option);
      }
      role.addEventListener('change', async () => {
        try {
          await apiJson(`/api/auth/users/${user.id}`, 'PATCH', { role: role.value });
          toast(`${user.username} is now ${role.value === 'admin' ? 'an administrator' : 'a user'}`, 'success');
        } catch (error) {
          toast(error.message, 'error');
        }
        loadUsers();
      });
      actions.append(role);
    }

    const reset = document.createElement('button');
    reset.className = 'btn btn--ghost btn--small';
    reset.type = 'button';
    reset.textContent = 'Reset password';
    reset.addEventListener('click', async () => {
      const password = prompt(`New password for ${user.username}:`);
      if (!password) return;
      try {
        await apiJson(`/api/auth/users/${user.id}/password`, 'POST', { password });
        toast(`Password reset for ${user.username}`, 'success');
      } catch (error) {
        toast(error.message, 'error');
      }
    });
    actions.append(reset);

    if (!isSelf) {
      const remove = document.createElement('button');
      remove.className = 'btn btn--danger btn--small';
      remove.type = 'button';
      remove.textContent = 'Delete';
      remove.addEventListener('click', async () => {
        if (!confirm(`Delete the account “${user.username}”? Their saved runs and workspace stay on the volume.`)) return;
        try {
          await api(`/api/auth/users/${user.id}`, { method: 'DELETE' });
          toast(`${user.username} deleted`, 'success');
          loadUsers();
        } catch (error) {
          toast(error.message, 'error');
        }
      });
      actions.append(remove);
    }

    item.append(actions);
    list.append(item);
  }
}

function renderInvites(invites) {
  const list = el('invite-list');
  list.innerHTML = '';
  for (const invite of invites) {
    const item = document.createElement('li');

    const name = document.createElement('span');
    name.className = 'user__name';
    name.textContent = invite.email;
    item.append(name);
    item.append(tag(invite.role === 'admin' ? 'admin' : 'user'));
    if (invite.expired) item.append(tag('expired', 'user__tag--expired'));

    const meta = document.createElement('span');
    meta.className = 'user__meta';
    meta.textContent = `invited by ${invite.invited_by} · expires ${invite.expires_at.slice(0, 10)}`
      + (invite.email_sent ? ' · e-mailed' : '');
    item.append(meta);

    const revoke = document.createElement('button');
    revoke.className = 'btn btn--ghost btn--small user__spacer';
    revoke.type = 'button';
    revoke.textContent = 'Revoke';
    revoke.addEventListener('click', async () => {
      try {
        await api(`/api/auth/invites/${invite.id}`, { method: 'DELETE' });
        loadUsers();
      } catch (error) {
        toast(error.message, 'error');
      }
    });
    item.append(revoke);
    list.append(item);
  }
}

el('invite-btn').addEventListener('click', async () => {
  const email = el('invite-email').value.trim();
  if (!email) { toast('Enter an e-mail address first.', 'error'); return; }
  el('invite-btn').disabled = true;
  try {
    const result = await apiJson('/api/auth/invites', 'POST', { email, role: el('invite-role').value });
    el('invite-email').value = '';
    showInviteLink(result);
    await loadUsers();
  } catch (error) {
    toast(error.message, 'error');
  } finally {
    el('invite-btn').disabled = false;
  }
});

/** Show the one-off link, which is the only copy anybody ever gets. */
function showInviteLink(result) {
  const hint = el('invite-hint');
  hint.textContent = '';
  const line = document.createElement('span');
  line.textContent = result.email_sent
    ? 'Invitation sent. The link, in case it does not arrive: '
    : `Invitation created${result.email_error ? ` (the mail could not be sent: ${result.email_error})` : ''}. Send this link: `;
  const link = document.createElement('code');
  link.textContent = result.link;
  const copy = document.createElement('button');
  copy.className = 'btn btn--ghost btn--small';
  copy.type = 'button';
  copy.textContent = 'Copy';
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(result.link);
      toast('Link copied', 'success');
    } catch (_) {
      toast('Copy it from the box above.', 'error');
    }
  });
  hint.append(line, link, ' ', copy);
  toast(result.email_sent ? `Invitation e-mailed to ${result.invite.email}` : 'Invitation created', 'success');
}

el('create-user-btn').addEventListener('click', async () => {
  try {
    await apiJson('/api/auth/users', 'POST', {
      username: el('new-username').value.trim(),
      password: el('new-password').value,
      role: el('new-role').value,
    });
    el('new-username').value = '';
    el('new-password').value = '';
    toast('Account created', 'success');
    await loadUsers();
  } catch (error) {
    toast(error.message, 'error');
  }
});

/* ----------------------------------------------------------------- start */

async function init() {
  resizeCanvas();
  updateUndoButton();
  try {
    const data = await api('/api/state');
    state.images = data.images;
    el('browse-btn').hidden = !data.input_mounted;
    applyStats(data.stats);
    updateButtons();
    setRunning(data.job);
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

/** Ask the server whether this page needs a sign-in before it may start. */
async function boot() {
  let status = { enabled: false };
  try {
    status = await api('/api/auth/status');
  } catch (_) {
    // An unreachable status endpoint means an older server: carry on without
    // accounts, exactly as that server expects.
  }
  account.enabled = Boolean(status.enabled);
  account.minPassword = status.min_password_length || 10;
  account.emailEnabled = Boolean(status.email_enabled);
  document.body.classList.remove('is-booting');

  if (!account.enabled) { await init(); return; }

  const token = new URLSearchParams(location.search).get('invite');
  if (token) {
    try {
      const invite = await api(`/api/auth/invite/${encodeURIComponent(token)}`);
      account.minPassword = invite.min_password_length || account.minPassword;
      showGate('invite', {
        title: 'Create your account',
        text: `${invite.invited_by} invited ${invite.email} as `
          + `${invite.role === 'admin' ? 'an administrator' : 'a user'}. Choose how you want to sign in.`,
      });
      const username = el('invite-username');
      if (invite.username) { username.value = invite.username; username.readOnly = true; }
      return;
    } catch (error) {
      // Expired or already used: fall through to the ordinary sign-in screen,
      // saying why rather than showing an empty form.
      showGate('login', { title: 'Sign in', text: error.message });
      return;
    }
  }

  if (status.setup_required) {
    showGate('setup', {
      title: 'Welcome to VarroDetector',
      text: 'This server has no accounts yet. The first one is the administrator, '
        + 'who can then invite everybody else.',
    });
    return;
  }

  if (!status.authenticated) {
    showGate('login', { title: 'Sign in', text: 'Sign in to open your workspace.' });
    return;
  }

  await signedIn(status.user);
}

boot();
