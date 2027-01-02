// Where the run got its inputs and what each content type made of them (spec 2027-01-01-activity-source §7.1).
// Text from an activity is untrusted: it reaches the page only as text, through el().
import { el, icon } from '../drawer.js';
import { fmtDuration } from '../format.js';
import { base } from './model.js';
import { sync } from './ui.js';

const KINDS = { transcript: 'transcript', clip_speech: 'words in a clip', caption: 'caption', note: 'note', stats: 'figures', segment: 'segment', photo: 'photo' };
const PLACED_BY = { filename: 'from the time in its file name', creation_time: 'from the creation time in the file' };
const SILENT = 'The stage did not say everything.';

const card = (title, testid, ...children) => el('section', { class: 'in-card', 'data-testid': testid }, el('h3', {}, title), ...children);
const fact = (label, testid, text) => el('div', {}, el('dt', {}, label), el('dd', { 'data-testid': testid }, text));

const windowText = (w) => (w.start_s === null ? w.label : `${w.label} (${fmtDuration(w.start_s)} to ${fmtDuration(w.end_s)})`);

function placeText(video) {
  if (video.timing === 'none') return `Not placed in the activity: ${video.reason}`;
  return `Starts ${fmtDuration(video.start_offset_s)} into the activity, ${PLACED_BY[video.timing]}`;
}

function sourceCard({ source: { kind, name, activity, video }, problem }) {
  const facts = [];
  // The recorded input of an activity-only run is the selection file: the activity below is what it means.
  if (kind !== 'activity') facts.push(fact('File', 'inputs-source-file', `${name ?? 'unknown input'} (${kind ?? 'unknown kind'})`));
  if (activity) {
    facts.push(fact('Activity', 'inputs-source-activity', `${activity.title} (${activity.date})`),
      fact('Parts chosen', 'inputs-source-windows', activity.windows.map(windowText).join(', ')));
  }
  if (video) facts.push(fact('Video', 'inputs-source-video', placeText(video)));
  return card('Source', 'inputs-source', el('dl', { class: 'in-facts' }, ...facts),
    ...(problem ? [el('p', { class: 'error', 'data-testid': 'inputs-problem', role: 'alert' }, problem)] : []),
    ...(activity ? [] : [el('p', { class: 'muted', 'data-testid': 'inputs-no-activity' }, 'This run did not start from an activity: this file is its only input.')]));
}

function outputEl(d, names) {
  const state = d.decision ?? 'unknown';
  return el('li', { class: 'in-output', 'data-testid': `inputs-output-${d.stage}`, 'data-state': state },
    icon({ skip: 'dash', use: 'tick' }[state] ?? 'warn'), el('strong', {}, d.content), el('span', {}, d.reason),
    ...(d.source ? [el('span', { class: 'muted', 'data-testid': `inputs-chosen-${d.stage}` }, `Made from ${[d.source].flat().map(names).join(', ')}.`)] : []),
    ...(d.complete || state === 'unknown' ? [] : [el('span', { class: 'muted', 'data-testid': `inputs-silent-${d.stage}` }, SILENT)]),
    ...(d.rejected.length ? [el('ul', { class: 'in-rejected', 'data-testid': `inputs-rejected-${d.stage}` },
      ...d.rejected.map((r) => el('li', {}, `${names(r.id)}: ${r.reason}`)))] : []));
}

const outputsCard = (title, testid, list, names) => (list.length
  ? [card(title, testid, el('ul', { class: 'in-list' }, ...list.map((d) => outputEl(d, names))))]
  : []);

function useEl(d, id) {
  const { used, reason } = d.inputs.find((i) => i.id === id);
  return el('li', { 'data-testid': `inputs-use-${id}-${d.stage}`, 'data-used': String(used) },
    icon(used ? 'tick' : 'dash'), el('strong', {}, d.content), el('span', { class: 'in-used' }, used ? 'used' : 'not used'), el('span', {}, reason));
}

function inputEl(input, data, labels) {
  const medium = data.media.find((m) => m.id === input.media);
  const file = input.kind === 'transcript' ? data.source.name : medium?.path;
  const about = [
    ...(input.offset_s === null ? [] : [`${fmtDuration(input.offset_s)} into the activity`]),
    ...input.windows.map((id) => labels[id]),
    ...(file ? [base(file)] : []),
  ].join(' · ');
  return el('article', { class: 'in-input', 'data-testid': `inputs-item-${input.id}`, 'data-missing': String(input.missing !== null) },
    el('div', { class: 'in-what' },
      el('div', { class: 'in-head' }, el('strong', {}, input.id), el('span', { class: 'in-kind' }, KINDS[input.kind]), el('span', { class: 'muted' }, about)),
      ...(input.missing === null ? [] : [el('p', { class: 'in-missing', 'data-testid': `inputs-missing-${input.id}` }, icon('warn'), `Missing: ${input.missing}`)]),
      el('p', { class: 'in-text', 'data-testid': `inputs-text-${input.id}` }, input.text)),
    el('ul', { class: 'in-list' }, ...data.decisions.filter((d) => d.inputs.some((i) => i.id === input.id)).map((d) => useEl(d, input.id))));
}

function inputsEls(data) {
  const { decisions, inputs, media, source } = data;
  const labels = Object.fromEntries((source.activity?.windows ?? []).map((w) => [w.id, w.label]));
  const names = (id) => {
    const path = media.find((m) => m.id === id)?.path;
    return path ? `${id} (${base(path)})` : id;
  };
  return [
    ...outputsCard('Outputs skipped', 'inputs-skipped', decisions.filter((d) => d.decision === 'skip'), names),
    sourceCard(data),
    ...outputsCard('Outputs made', 'inputs-made', decisions.filter((d) => d.decision !== 'skip'), names),
    ...(inputs.length ? [card('Inputs', 'inputs-items', ...inputs.map((i) => inputEl(i, data, labels)))] : []),
  ];
}

export function inputsSection() {
  const root = el('div', { class: 'out-section inputs', 'data-testid': 'output-section-inputs' });
  return {
    root,
    dirty: () => false,
    update({ inputs }) {
      if (inputs) sync(root, JSON.stringify(inputs), () => inputsEls(inputs));
    },
  };
}
