// The blog picture editor in the publish panel: choose a frame, move and zoom the crop
// (spec 2026-12-20-post-picture-editor section 5). It stages an `image`; the form's own Save sends it.
import { el, icon } from '../drawer.js';
import { base, reasonOf } from './model.js';
import { attach, button } from './ui.js';

const POLL_MS = 1000;
const WHEEL_RATE = 0.001; // one notch of a mouse wheel (about 100) is about 10% of the width

// --- crop arithmetic: the same integers as pipeline/framing.py, which checks every saved rect again ---

const OUT_W = 1200;
const OUT_H = 630;
const MIN_CROP_W = 400;
const MAX_ZOOM = 4;

/** Python's round() for a positive number: an exact half goes to the even integer (Math.round takes it up). */
const pyRound = (n) => {
  const low = Math.floor(n);
  return n - low === 0.5 ? low + (low % 2) : Math.round(n);
};
const clamp = (n, low, high) => Math.min(high, Math.max(low, n));
const centreOf = (r) => ({ x: r.x + r.w / 2, y: r.y + r.h / 2 });

export const maxWidth = (frameW, frameH) => Math.min(frameW, Math.floor((frameH * OUT_W) / OUT_H));

export function minWidth(frameW, frameH) {
  const widest = maxWidth(frameW, frameH);
  return Math.min(widest, Math.max(MIN_CROP_W, Math.ceil(widest / MAX_ZOOM)));
}

/** About `width` wide, centred on (cx, cy), then moved, never shrunk, to lie inside the frame. */
export function rectFor(frameW, frameH, width, cx, cy) {
  const w = clamp(pyRound(width), minWidth(frameW, frameH), maxWidth(frameW, frameH));
  const h = pyRound((w * OUT_H) / OUT_W);
  return { x: clamp(Math.floor(cx - w / 2), 0, frameW - w), y: clamp(Math.floor(cy - h / 2), 0, frameH - h), w, h };
}

export function clampRect(frameW, frameH, rect) {
  const { x, y } = centreOf(rect);
  return rectFor(frameW, frameH, rect.w, x, y);
}

// --- the editor ---

const isPicture = (asset) => asset.role === 'featured_image';
/** The edit a package holds, or null: its picture is the automatic one. */
const editOf = (pkg) => pkg.assets.find((a) => isPicture(a) && a.edit)?.edit ?? null;
const key = (edit) => JSON.stringify(edit && [edit.frame, edit.rect.x, edit.rect.y, edit.rect.w, edit.rect.h]);
const percent = (part, whole) => `${(100 * part) / whole}%`;
const seconds = (frame) => `${frame.timestamp_s.toFixed(1)} s`;

/** Only when it changed: setting the same src again reloads the image. */
const showImage = (img, src) => {
  if (img.getAttribute('src') !== src) img.setAttribute('src', src);
};

function editorOn(env, first, figure) {
  const img = figure.querySelector('img');
  const caption = figure.querySelector('figcaption');
  const url = img.getAttribute('src');

  // An edit is {frame, rect}, null is the automatic picture. `saved` is the package's, `value` the one on screen.
  let saved = editOf(first);
  let value = saved;
  let manifest = null;
  let open = false;
  let asked = false;
  let drag = null; // where the pointer and the crop's centre were when it went down
  let centre = null; // kept through a whole zoom: taken from the rounded rect at each step, it would drift

  const edit = button('Edit picture', { 'data-testid': 'picture-edit', 'aria-expanded': 'false' }, 'image');
  const published = el('p', { class: 'crop-note', 'data-testid': 'picture-published' }, 'Unpublish the post to change its picture.');
  const waitText = el('span', { 'data-testid': 'picture-waiting-text' }, 'Loading the frames…');
  const spinner = el('div', { class: 'asset-converting', role: 'status', 'data-testid': 'picture-extracting' }, icon('arc'), waitText);
  const editor = el('div', { class: 'crop', 'data-testid': 'picture-editor' }, spinner);

  const strip = el('div', { class: 'crop-strip', role: 'group', 'aria-label': 'frames of the video', 'data-testid': 'picture-frames' });
  const whole = el('img', { alt: 'the whole frame', draggable: 'false', 'data-testid': 'picture-whole' });
  const box = el('div', { class: 'crop-box', title: 'Drag to move, scroll to zoom', 'data-testid': 'picture-box' });
  const stage = el('div', { class: 'crop-stage', 'data-testid': 'picture-stage' }, whole, box);
  const cropped = el('img', { alt: 'the picture as it will be cut', 'data-testid': 'picture-preview-image' });
  const what = el('strong', { 'data-testid': 'picture-choice' });
  const where = el('span', { 'data-testid': 'picture-rect' });
  const zoom = el('input', { type: 'range', min: '0', step: '1', 'data-testid': 'picture-zoom' });
  const automatic = button('Use automatic picture', { 'data-testid': 'picture-automatic' }, 'spark');
  const differs = el('p', { class: 'crop-note', 'data-testid': 'picture-reextracted' },
    'These frames were taken from the video again after the run: its automatic picture, shown above when it is in use, can differ from this preview.');
  const work = el('div', { class: 'crop-work' }, stage,
    el('div', { class: 'crop-side' }, el('div', { class: 'crop-preview', 'data-testid': 'picture-preview' }, cropped),
      what, where, el('label', { class: 'crop-zoom' }, 'Zoom', zoom), automatic, differs));

  const byFile = (file) => manifest.frames.find((f) => f.file === file);
  /** The frame and rect on screen: the edit's, or the run's own choice when there is no edit or a replay dropped its frame. */
  const shown = () => {
    const frame = byFile(value?.frame);
    if (frame) return { frame, rect: value.rect, label: 'Your crop' };
    const chosen = byFile(manifest.chosen);
    return { frame: chosen, rect: chosen.auto_rect, label: value ? 'The frame of the saved picture is gone: choose one again' : 'Automatic picture' };
  };

  const draw = () => {
    const { frame, rect, label } = shown();
    const widest = maxWidth(frame.width, frame.height);
    for (const thumb of strip.children) thumb.setAttribute('aria-pressed', String(thumb.dataset.file === frame.file));
    stage.style.setProperty('--frame', frame.width / frame.height);
    showImage(whole, frame.url);
    showImage(cropped, frame.url);
    Object.assign(box.style, {
      left: percent(rect.x, frame.width), top: percent(rect.y, frame.height), width: percent(rect.w, frame.width), height: percent(rect.h, frame.height),
    });
    Object.assign(cropped.style, { left: percent(-rect.x, rect.w), top: percent(-rect.y, rect.h), width: percent(frame.width, rect.w) });
    zoom.max = widest - minWidth(frame.width, frame.height);
    zoom.value = widest - rect.w;
    zoom.setAttribute('aria-valuetext', `${(widest / rect.w).toFixed(2)} times`);
    what.textContent = label;
    where.textContent = `Frame at ${seconds(frame)}: x ${rect.x}, y ${rect.y}, ${rect.w} × ${rect.h} px`;
    automatic.disabled = value === null;
    differs.hidden = value !== null || manifest.source !== 'reextracted';
  };
  const change = (next) => {
    value = next;
    draw();
    env.changed();
  };
  /** Move or resize the crop on screen. One that ends where it was, as at an edge, is no edit. */
  const place = (width, { x, y }) => {
    const { frame, rect } = shown();
    const next = { frame: frame.file, rect: rectFor(frame.width, frame.height, width, x, y) };
    if (key(next) !== key({ frame: frame.file, rect })) change(next);
  };
  const resize = (width) => {
    centre ??= centreOf(shown().rect);
    place(width, centre);
  };

  const candidate = (frame) => {
    const thumb = el('button', { type: 'button', class: 'crop-frame', 'data-file': frame.file, 'data-testid': `frame-${frame.file}` },
      el('img', { src: frame.url, alt: '' }), el('span', { class: 'crop-time' }, icon('tick'), seconds(frame)));
    thumb.addEventListener('click', () => {
      centre = null;
      change({ frame: frame.file, rect: frame.auto_rect });
    });
    return thumb;
  };
  automatic.addEventListener('click', () => {
    centre = null;
    change(null);
  });
  zoom.addEventListener('input', () => {
    const { frame } = shown();
    resize(maxWidth(frame.width, frame.height) - zoom.value);
  });
  stage.addEventListener('wheel', (e) => {
    e.preventDefault(); // or the panel scrolls
    resize(shown().rect.w * Math.exp(e.deltaY * WHEEL_RATE));
  }, { passive: false });
  box.addEventListener('pointerdown', (e) => {
    if (e.button !== 0) return;
    box.setPointerCapture(e.pointerId);
    drag = { x: e.clientX, y: e.clientY, from: centreOf(shown().rect) };
  });
  box.addEventListener('pointermove', (e) => {
    if (!drag) return;
    const { frame, rect } = shown();
    const scale = frame.width / stage.getBoundingClientRect().width; // display pixels to frame pixels
    centre = null;
    place(rect.w, { x: drag.from.x + (e.clientX - drag.x) * scale, y: drag.from.y + (e.clientY - drag.y) * scale });
  });
  box.addEventListener('lostpointercapture', () => { drag = null; }); // the pointer went up, or the browser took it

  const unavailable = (reason) => {
    asked = false; // opening the editor again asks again
    attach(editor, [el('p', { class: 'crop-note', role: 'status', 'data-testid': 'picture-unavailable' }, `The picture cannot be edited: ${reason}`)]);
  };
  const load = () => env.api.pictureFrames(env.runId).then((answer) => {
    if (answer.state === 'extracting') {
      waitText.textContent = 'Taking frames from the video…';
      setTimeout(load, POLL_MS);
    } else if (answer.state === 'ready') {
      manifest = answer.frames;
      saved = answer.current;
      value = saved;
      strip.replaceChildren(...manifest.frames.map(candidate));
      attach(editor, [strip, work]);
      draw();
    } else unavailable(answer.reason);
  }, (e) => unavailable(reasonOf(e).join('; ')));
  edit.addEventListener('click', () => {
    open = !open;
    edit.setAttribute('aria-expanded', String(open));
    if (open && !asked) {
      asked = true;
      attach(editor, [spinner]);
      load();
    }
    env.changed();
  });
  figure.append(edit, published, editor);

  return {
    /** What a save has to send for the picture, or undefined when it is as saved. */
    staged: () => {
      if (key(value) === key(saved)) return undefined;
      return value ? { frame: value.frame, rect: value.rect } : { automatic: true };
    },
    /** The server's answer to a write: a crop moved while it was on its way stays an unsaved edit. */
    landed: (pkg) => {
      saved = editOf(pkg);
      pkg.assets.filter(isPicture).forEach(({ path }) => {
        caption.textContent = base(path);
        figure.title = path;
      });
    },
    /** The picture's address is the same after an edit: the version makes the browser fetch the new file. */
    paint: (version, live) => {
      showImage(img, `${url}?v=${version}`);
      edit.hidden = live;
      published.hidden = !live;
      editor.hidden = live || !open;
    },
  };
}

const NO_EDITOR = { staged: () => undefined, landed: () => {}, paint: () => {} };

/** The editor on the blog post's picture, given the figures of the package's assets. Any other target has none. */
export function pictureEditor(env, first, figures) {
  const at = first.target === 'blog' ? first.assets.findIndex(isPicture) : -1;
  return at < 0 ? NO_EDITOR : editorOn(env, first, figures[at]);
}
