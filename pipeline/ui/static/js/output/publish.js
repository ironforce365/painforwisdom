// Publish panel for any target, rendered only from the C9 package and its field_specs (spec 2026-11-03 §1.2, 2026-11-05 §2 P).
import { el, icon, RENDER } from '../drawer.js';
import { fmtDuration } from '../format.js';
import { pictureEditor } from './crop.js';
import { base, reasonOf, SECTION_OF, targetLabel } from './model.js';
import { button, linkEl, sync } from './ui.js';

const PREVIEW_POLL_MS = 1000;
const PUBLISHING_TEXT = { youtube: 'Uploading to YouTube', wordpress: 'Publishing to WordPress', blog: 'Pushing to the blog site' };
const UNPUBLISHING_TEXT = { blog: 'Removing the post from the blog site' }; // the targets that can unpublish
const BUSY = new Set(['publishing', 'unpublishing']);

function plainInput(tag, props, value) {
  const input = el(tag, props);
  input.value = value;
  const control = { node: input, input, read: () => input.value, touched: false };
  input.addEventListener('input', () => { control.touched = true; });
  return control;
}

const CONTROLS = {
  string: (id, spec, value) => plainInput('input', { type: 'text', 'data-testid': `field-${id}`, 'aria-label': spec.label }, value),
  url: (id, spec, value) => plainInput('input', { type: 'url', 'data-testid': `field-${id}`, 'aria-label': spec.label }, value),
  date: (id, spec, value) => plainInput('input', { type: 'date', 'data-testid': `field-${id}`, 'aria-label': spec.label }, value),
  datetime: (id, spec, value) => plainInput('input', { type: 'datetime-local', 'data-testid': `field-${id}`, 'aria-label': spec.label }, value),
  text: (id, spec, value) => plainInput('textarea', { rows: 4, 'data-testid': `field-${id}`, 'aria-label': spec.label }, value),
  markdown: (id, spec, value) => {
    const control = plainInput('textarea', { class: 'ed-input', 'data-testid': `field-${id}`, 'aria-label': spec.label }, value);
    const preview = el('div', { class: 'ed-preview', 'data-testid': `preview-${id}` }, RENDER.markdown(value));
    control.input.addEventListener('input', () => preview.replaceChildren(RENDER.markdown(control.input.value)));
    control.node = el('div', { class: 'ed-panes' }, control.input, preview);
    return control;
  },
  enum: (id, spec, value) => {
    const input = el('select', { 'data-testid': `field-${id}`, 'aria-label': spec.label },
      ...spec.options.map((o) => el('option', { value: o }, o)));
    input.value = value;
    return { node: input, read: () => input.value };
  },
  tags: (id, spec, value) => {
    let tags = [value].flat().filter(Boolean);
    const chips = el('div', { class: 'chips', 'data-testid': `chips-${id}` });
    const draw = () => chips.replaceChildren(...tags.map((tag) => {
      const remove = el('button', { type: 'button', 'data-testid': `chip-remove-${id}`, 'aria-label': `remove ${tag}` }, icon('close'));
      remove.addEventListener('click', () => {
        tags = tags.filter((t) => t !== tag);
        draw();
      });
      return el('span', { class: 'chip', 'data-testid': `chip-${id}` }, tag, remove);
    }));
    const entry = el('input', { type: 'text', 'data-testid': `field-${id}`, 'aria-label': spec.label, placeholder: 'Type and press Enter' });
    // change fires on Enter and on blur, so a typed tag lands before a click on publish reads it.
    entry.addEventListener('change', () => {
      tags = [...tags, ...entry.value.split(',').map((t) => t.trim()).filter(Boolean)];
      entry.value = '';
      draw();
    });
    draw();
    return { node: el('div', { class: 'tags' }, chips, entry), read: () => tags };
  },
};

/** The server's required and max checks (pipeline/publish/package.py), as `<field>: <problem>` like its 400. */
function problems(specs, values) {
  return Object.entries(specs).flatMap(([name, spec]) => {
    const text = [values[name]].flat().join('');
    if (spec.required && !text.trim()) return [`${name}: required`];
    return spec.max != null && text.length > spec.max ? [`${name}: over max ${spec.max}`] : [];
  });
}

/**
 * The run converts a video browsers may not decode as soon as its package exists (P13), so the copy is asked for first:
 * ready, it plays at once; on its way, an animation stands in until it is. With no copy, the original plays, and if this
 * browser cannot decode it a copy is converted and swapped in. HEVC from a phone gives no error event: audio plays over
 * a black box, so the signal is a width of 0. The package and the upload keep the original.
 * Keeps following after the section is left: the same element comes back when it is reopened.
 */
function convertWhenUndecodable(env, target, role, media, id, cannotShow, original) {
  const ORIGINAL_SAFE = 'The upload sends the original file.';
  const note = el('small', { class: 'notice', role: 'status', 'data-testid': `asset-preview-${id}` });
  note.hidden = true;
  const spinner = el('div', { class: 'asset-converting', 'data-testid': `asset-converting-${id}`, role: 'img', 'aria-label': 'converting a preview' },
    icon('arc'), el('span', {}, 'Converting a preview…'));
  const waiting = (on) => {
    spinner.hidden = !on;
    media.hidden = on;
  };
  const say = (state, ...content) => {
    note.dataset.state = state;
    note.hidden = false;
    note.replaceChildren(...content);
  };
  const giveUp = () => {
    note.hidden = true;
    waiting(false);
    cannotShow();
  };
  let asked = false;
  let swapped = false;

  const swap = () => {
    const at = media.currentTime;
    media.autoplay = !media.paused;
    media.addEventListener('loadedmetadata', () => { media.currentTime = at; }, { once: true });
    swapped = true;
    waiting(false);
    media.src = env.api.assetPreviewUrl(env.runId, target, role);
  };
  const failed = (error) => {
    const retry = button('Retry', { 'data-testid': `asset-preview-retry-${id}` }, 'bolt');
    retry.addEventListener('click', begin);
    waiting(false);
    if (!media.getAttribute('src')) media.src = original;
    say('failed', `Could not convert a preview: ${error} ${ORIGINAL_SAFE} `, retry);
  };
  const poll = () => setTimeout(() => env.api.assetPreview(env.runId, target, role).then(follow, giveUp), PREVIEW_POLL_MS);
  const follow = ({ status, error }) => {
    if (status === 'none') begin(); // the conversion went away (a restart): ask for one
    else if (status === 'failed') failed(error);
    else if (status === 'ready') {
      swap();
      say('ready', `Showing a converted copy. ${ORIGINAL_SAFE}`);
    } else poll();
  };
  function begin() {
    asked = true;
    waiting(true);
    say('converting', `This browser cannot decode this video. Converting a preview… ${ORIGINAL_SAFE}`);
    env.api.startAssetPreview(env.runId, target, role).then(follow, giveUp);
  }
  const once = () => {
    if (!asked) begin();
  };

  media.addEventListener('loadedmetadata', () => { if (media.videoWidth === 0) once(); });
  media.addEventListener('error', () => { if (swapped) giveUp(); else once(); });
  waiting(false);
  env.api.assetPreview(env.runId, target, role).then(({ status }) => {
    if (status === 'ready') follow({ status });
    else if (status === 'converting') { // the run started it
      asked = true;
      waiting(true);
      say('converting', `Converting a preview of this video… ${ORIGINAL_SAFE}`);
      poll();
    } else media.src = original;
  }, () => { media.src = original; });
  return [note, spinner];
}

function assetEl(env, target, asset) {
  const id = `${target}-${asset.role}`;
  const url = env.api.packageAssetUrl(env.runId, target, asset.role);
  const missing = el('small', { class: 'error', 'data-testid': `asset-missing-${id}` }, 'This file cannot be shown here.');
  missing.hidden = true;
  const cannotShow = () => { missing.hidden = false; };
  const media = asset.role === 'video'
    ? el('video', { controls: '', preload: 'metadata', 'data-testid': id }) // its source once the copy's state is known
    : el('img', { src: url, alt: asset.role, 'data-testid': id });
  const figure = el('figure', { class: 'asset', 'data-testid': `asset-${id}`, title: asset.path }, media, el('figcaption', {}, base(asset.path)), missing);
  if (asset.role === 'video') figure.prepend(...convertWhenUndecodable(env, target, asset.role, media, id, cannotShow, url));
  else {
    media.addEventListener('error', cannotShow);
    media.addEventListener('load', () => { missing.hidden = true; }); // another picture was saved
  }
  return figure;
}

const formSig = (pkg) => JSON.stringify([pkg.fields, pkg.field_specs, pkg.assets, pkg.readonly]);

function buildForm(first, env) {
  const { target, field_specs: specs } = first;
  const fields = Object.fromEntries(Object.entries(specs).map(([name, spec]) => {
    const id = `${target}-${name}`;
    const control = CONTROLS[spec.type](id, spec, first.fields[name] ?? '');
    const error = el('small', { class: 'error', 'data-testid': `error-${id}`, role: 'alert' });
    const root = el('div', { class: 'field', 'data-field': name }, el('span', { class: 'label' }, spec.label), control.node, error);
    return [name, Object.assign(control, { root, error, spec })];
  }));
  const list = Object.values(fields);
  const figures = first.assets.map((a) => assetEl(env, target, a));
  const picture = pictureEditor(env, first, figures);
  const read = () => Object.fromEntries(Object.entries(fields).map(([name, f]) => [name, f.read()]));
  let sig = formSig(first);
  let baseline = read();
  // The package this form's fields come from: a save or a publish sends it, and the server refuses one from an older
  // package (409).
  let version = first.version;
  let busy = false;
  let messages = [];
  let discard = false; // Reload was asked for: the next package replaces this form, edits or not
  const dirty = () => JSON.stringify(read()) !== JSON.stringify(baseline) || picture.staged() !== undefined;
  /** A write was answered: this form is now the package the server holds, but for what was edited meanwhile. */
  const landed = (pkg, sent) => {
    asked = null;
    baseline = sent;
    sig = formSig(pkg);
    version = pkg.version;
    picture.landed(pkg);
  };

  const status = el('span', { class: 'pub-status', 'data-testid': `status-${target}` });
  const mode = el('span', { class: 'pub-mode', 'data-testid': `mode-${target}` }, first.mode);
  const link = el('span', { class: 'pub-link' });
  const notice = el('span', { class: 'notice', 'data-testid': `publish-notice-${target}`, role: 'status' });
  const save = button('Save', { 'data-testid': `save-${target}` }, 'tick');
  const publish = button(`Publish to ${targetLabel(target)}`, { class: 'btn primary', 'data-testid': `publish-${target}` }, 'send');
  const general = el('div', { class: 'error', 'data-testid': `publish-error-${target}`, role: 'alert' });
  // A save or publish made from an older package was refused: the edits stay here until the operator reloads.
  const reload = button('Reload the package', { 'data-testid': `publish-reload-${target}` }, 'bolt');
  const conflict = el('div', { class: 'error pub-conflict', 'data-testid': `publish-conflict-${target}`, role: 'alert' },
    el('span', {}, 'This package changed elsewhere (another tab, a Prepare or the run) since this form was loaded, so nothing was saved or published. '
      + 'Your edits are still here: copy what you need, then reload to see the current package. Reloading replaces your edits.'),
    reload);
  conflict.hidden = true;
  reload.addEventListener('click', () => {
    reload.disabled = true;
    env.reloadPublish().then(() => {
      discard = true;
      env.changed();
    });
  });
  const dryNote = el('span', { class: 'dry-chip', 'data-testid': `publish-dry-${target}` }, 'Dry run: nothing is published');
  // While it publishes: a moving bar, what it is doing and for how long, so a long upload never looks stuck.
  const progressText = el('span', { 'data-testid': `publish-progress-text-${target}` });
  const progress = el('div', { class: 'pub-progress', 'data-testid': `publish-progress-${target}`, role: 'status' },
    icon('arc'), progressText, el('span', { class: 'pub-progress-bar', 'aria-hidden': 'true' }));
  progress.hidden = true;
  // Readiness warnings (io-8fc1eff4): the server refuses a publish with warnings unless this box is ticked.
  const ack = el('input', { type: 'checkbox', 'data-testid': `publish-ack-${target}` });
  ack.addEventListener('change', () => env.changed());
  let listed = []; // the warnings on screen: what the box acknowledges
  let asked = null; // the list of a refused publish: it is about the fields as sent, which the stored package may not have
  const warnList = el('ul', { 'data-testid': `publish-warning-list-${target}` });
  const warnings = el('div', { class: 'pub-warnings', 'data-testid': `publish-warnings-${target}`, role: 'alert' },
    el('strong', {}, icon('flag'), 'This run may not be ready to publish'), warnList,
    el('label', { class: 'pub-ack' }, ack, 'I have read these warnings and want to publish anyway'));
  let since = null;
  let ticker = null;
  let removing = false;
  const tick = () => {
    const text = (removing ? UNPUBLISHING_TEXT : PUBLISHING_TEXT)[target];
    progressText.textContent = `${text}… ${fmtDuration(Math.floor((Date.now() - since) / 1000))}`;
  };
  const going = (on) => {
    progress.hidden = !on;
    if (on && since === null) {
      since = Date.now();
      ticker = setInterval(tick, 1000);
    } else if (!on && since !== null) {
      since = null;
      clearInterval(ticker);
    }
    if (on) tick();
  };
  const side = list.filter((f) => f.spec.type !== 'markdown').map((f) => f.root);
  const prose = list.filter((f) => f.spec.type === 'markdown').map((f) => f.root);
  const readonly = el('dl', { class: 'readonly', 'data-testid': `readonly-${target}` },
    ...Object.entries(first.readonly).map(([k, v]) => el('div', {}, el('dt', {}, k), el('dd', {}, String(v ?? '–')))));
  const fieldset = el('fieldset', { class: 'pub-body' },
    el('div', { class: 'pub-side' }, ...side, readonly),
    el('div', { class: 'pub-main' }, ...figures, ...prose));

  const show = (errors) => {
    list.forEach((f) => f.error.replaceChildren());
    messages = errors.filter((msg) => {
      const field = fields[msg.split(':')[0]];
      if (field) field.error.append(el('div', {}, msg));
      return !field;
    });
    env.changed();
  };
  const act = (request, done) => {
    env.writing(); // package reads already on their way may be answered after this write: the view drops them
    // What the server gets: typed while the request is on its way is not in it, so it stays an unsaved edit.
    const sent = read();
    busy = true;
    notice.textContent = '';
    conflict.hidden = true;
    if (request.publishing) going(true); // before the answer: the request itself can take a moment
    show([]);
    request.then((pkg) => {
      landed(pkg, sent);
      done();
      env.runChanged();
      return env.setPackage(pkg);
    }, (e) => {
      if (e.status === 409 && e.body?.conflict === 'version') conflict.hidden = false;
      else show(reasonOf(e));
      if (e.body?.warnings) asked = e.body.warnings;
      env.reloadPublish(); // refused, so nothing changed, but the reads it made stale were dropped: read again
    }).finally(() => {
      busy = false;
      env.changed();
    });
  };
  publish.addEventListener('click', () => {
    const values = read();
    const local = problems(specs, values);
    show(local);
    if (local.length) return;
    const image = picture.staged();
    const acked = ack.checked;
    const acknowledged = listed;
    const send = (from) => env.api.publish(env.runId, target, values, acked, from, acknowledged);
    // A publish takes no picture, so one that is not saved yet is saved first: never publish another than the one on screen.
    const request = image ? env.api.savePackage(env.runId, target, values, version, image).then((pkg) => {
      landed(pkg, values);
      env.setPackage(pkg);
      return send(pkg.version);
    }) : send(version);
    act(Object.assign(request, { publishing: true }), () => {});
  });
  save.addEventListener('click', () => {
    act(env.api.savePackage(env.runId, target, read(), version, picture.staged()), () => { notice.textContent = 'Saved'; });
  });

  // Unpublish removes a public page: it asks for the slug typed out, never a click alone.
  const unpublish = button('Unpublish', { 'data-testid': `unpublish-${target}`, 'data-style': 'danger' }, 'cross');
  const slugInput = el('input', { type: 'text', 'data-testid': `unpublish-slug-${target}`, 'aria-label': 'Type the slug to confirm', autocomplete: 'off', spellcheck: 'false' });
  const slugText = el('code', { 'data-testid': `unpublish-want-${target}` });
  const confirmUnpublish = button('Remove from the site', { class: 'btn primary', 'data-testid': `unpublish-confirm-${target}`, 'data-style': 'danger' }, 'cross');
  const cancelUnpublish = button('Cancel', { 'data-testid': `unpublish-cancel-${target}` }, 'dash');
  const unpublishPanel = el('div', { class: 'pub-unpublish', 'data-testid': `unpublish-panel-${target}` },
    el('span', {}, 'This takes the post off the public site. Type its slug to confirm: ', slugText), slugInput, confirmUnpublish, cancelUnpublish);
  unpublishPanel.hidden = true;
  const armed = () => { confirmUnpublish.disabled = busy || slugInput.value !== slugText.textContent; };
  const closeUnpublish = () => {
    unpublishPanel.hidden = true;
    slugInput.value = '';
    env.changed();
  };
  unpublish.addEventListener('click', () => {
    unpublishPanel.hidden = false;
    slugInput.focus();
    env.changed();
  });
  slugInput.addEventListener('input', armed);
  cancelUnpublish.addEventListener('click', closeUnpublish);
  confirmUnpublish.addEventListener('click', () => {
    removing = true;
    act(Object.assign(env.api.unpublish(env.runId, target, slugInput.value), { publishing: true }), closeUnpublish);
  });
  for (const event of ['input', 'change', 'click']) fieldset.addEventListener(event, () => env.changed());

  const prefill = (url) => {
    const f = fields.youtube_url;
    if (f && !fieldset.disabled && !f.input.value && !f.touched) {
      f.input.value = url;
      baseline = { ...baseline, youtube_url: url }; // the form's own suggestion is not an unsaved edit
    }
  };

  return {
    root: el('div', { class: 'pub-form' },
      el('div', { class: 'pub-head' }, el('h2', {}, targetLabel(target)), status, mode, link, notice, el('span', { class: 'pub-actions' }, dryNote, save, publish, unpublish)),
      warnings, progress, general, conflict, unpublishPanel, fieldset),
    dirty,
    /** Replace this form? Never over an edit, unless the package is published and the edit can no longer be saved. */
    stale: (pkg) => {
      if (discard) return true;
      const changed = sig !== formSig(pkg);
      return pkg.status === 'published' ? changed || dirty() : changed && !dirty();
    },
    paint: (pkg, data) => {
      // The same fields, specs and files as this form was built from: a save from it is not stale against this package.
      if (formSig(pkg) === sig) version = pkg.version;
      const live = pkg.status === 'published';
      picture.paint(version, live);
      const finished = live || pkg.status === 'unpublishing' || (pkg.mode === 'auto' && !['failed', 'unpublished'].includes(pkg.status));
      const blocked = env.locked() || BUSY.has(pkg.status);
      fieldset.disabled = blocked || finished;
      if (!busy) removing = pkg.status === 'unpublishing';
      going(BUSY.has(pkg.status) || (busy && since !== null));
      if (!live) unpublishPanel.hidden = true;
      unpublish.hidden = !(target in UNPUBLISHING_TEXT) || !live || !unpublishPanel.hidden;
      unpublish.disabled = busy || blocked;
      slugText.textContent = pkg.fields.slug ?? '';
      armed();
      status.textContent = pkg.status;
      status.dataset.value = pkg.status;
      mode.textContent = pkg.mode;
      const url = pkg.status === 'published' ? pkg.result.url : '';
      const scheduled = url && pkg.result.publish_at ? pkg.result.publish_at.replace('T', ' ') : '';
      sync(link, `${url} ${scheduled}`, () => (url ? [linkEl(url, { 'data-testid': `published-${target}` }, icon('link'), url),
        ...(scheduled ? [el('span', { class: 'pub-scheduled', 'data-testid': `scheduled-${target}` }, `Scheduled: public on ${scheduled}`)] : [])] : []));
      if (data.targets.youtube?.status === 'published') prefill(data.targets.youtube.result.url);
      if (dirty()) notice.textContent = '';
      save.hidden = finished;
      publish.hidden = finished;
      listed = asked ?? data.targetWarnings[target] ?? data.warnings;
      sync(warnList, listed.join('\n'), () => {
        ack.checked = false; // another list: what was read is not what is shown now
        return listed.map((w) => el('li', {}, w));
      });
      warnings.hidden = !listed.length || finished;
      publish.disabled = busy || blocked || data.run.dry_run || (listed.length > 0 && !ack.checked);
      dryNote.hidden = !data.run.dry_run;
      save.disabled = busy || blocked || !dirty();
      general.replaceChildren(...(messages.length ? messages.map((m) => el('div', {}, m)) : [pkg.error ?? '']));
    },
  };
}

function prepareEls(env, target, prep) {
  const title = el('h2', {}, targetLabel(target));
  const error = el('div', { class: 'error', 'data-testid': `publish-error-${target}`, role: 'alert' });
  if (!prep?.can) {
    return [title, el('p', { class: 'pub-reason', 'data-testid': `prepare-reason-${target}` }, prep?.reason ?? 'Package state is not available yet.'), error];
  }
  const prepare = button(`Prepare the ${targetLabel(target)} package`, { class: 'btn primary', 'data-testid': `prepare-${target}` }, 'pen');
  prepare.addEventListener('click', () => {
    prepare.disabled = true;
    env.writing();
    env.api.preparePackage(env.runId, target).then((pkg) => {
      env.runChanged();
      return env.setPackage(pkg); // a write: a read sent before this answer cannot put the unprepared state back
    }, (e) => {
      error.textContent = reasonOf(e).join('; ');
      prepare.disabled = false;
      return env.reloadPublish(); // the reads it made stale were dropped: read again
    });
  });
  return [title, el('p', { class: 'pub-reason' }, 'This run has no package yet. Prepare builds one from the run\'s files; nothing is published.'), prepare, error];
}

export function publishSection(env, target) {
  const root = el('div', { class: 'out-section pub', 'data-testid': `output-section-${SECTION_OF[target]}` });
  let form = null;
  return {
    root,
    dirty: () => form !== null && form.dirty(),
    update(data) {
      const pkg = data.targets[target];
      if (!pkg) {
        const prep = data.prepare?.[target];
        sync(root, String(JSON.stringify(prep)), () => prepareEls(env, target, prep));
        return;
      }
      if (form === null || form.stale(pkg)) {
        form = buildForm(pkg, env);
        root.replaceChildren(form.root);
      }
      form.paint(pkg, data);
    },
  };
}
