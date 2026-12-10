// Run page: back link, commands, totals and output cards around the graph (spec 2026-11-06-console-dashboards D7).
import { el, icon } from './drawer.js';
import { costTip, fmtCost, fmtCount, fmtDuration } from './format.js';
import { askButton, deleteButton } from './manage.js';
import { linkEl } from './output/ui.js';
import { ACTIVE } from './runs.js';

const PACKAGE_STATE = { published: 'Published', pending: 'Needs you', failed: 'Failed: needs you', publishing: 'Publishing', unpublishing: 'Unpublishing', unpublished: 'Unpublished' };
const NEEDS = new Set(['pending', 'failed']);

/** 2026-07-27-conditions-before-willpower -> Conditions before willpower */
function entryTitle(path) {
  const name = path.split('/').pop().replace(/\.md$/, '');
  const words = name.replace(/^\d{4}-\d{2}-\d{2}-?/, '').replaceAll('-', ' ');
  return words ? words[0].toUpperCase() + words.slice(1) : name;
}

function packageCard(section, label, glyph, pkg, prep) { // prep: null until the first answer
  if (!pkg) {
    return { section, label, glyph, state: prep?.mode === 'off' ? 'Off' : 'Nothing yet', title: prep?.reason ?? '', go: prep?.can ? 'Prepare →' : 'Details →', needs: false };
  }
  const url = pkg.status === 'published' ? pkg.result.url : null;
  const state = url && pkg.result.publish_at ? `Scheduled for ${pkg.result.publish_at.replace('T', ' ')}` : PACKAGE_STATE[pkg.status];
  return { section, label, glyph, state, title: pkg.fields.title, url, urlText: url, needs: NEEDS.has(pkg.status), go: NEEDS.has(pkg.status) ? 'Review and publish →' : 'Details →', packaged: true };
}

/** The same cards, saying what a dry run did instead: there is nothing to publish and nothing was saved. */
function dryCard(card) {
  if (card.section === 'kb') return card.title ? { ...card, state: 'Not saved', go: 'Read what it wrote →' } : card;
  if (card.section === 'blog') return card.title ? { ...card, state: 'In the sandbox table', urlText: 'Open in sandbox Notion' } : card;
  return card.packaged ? { ...card, state: 'Preview only', needs: false, go: 'Preview →' } : card;
}

export function cardsFor(run, publish, result) {
  const entry = run.nodes.kb_curator.outputs.vault_entry_path;
  const blog = result?.blog;
  return realCards(run, publish, blog, entry).map(run.dry_run ? dryCard : (card) => card);
}

function realCards(run, publish, blog, entry) {
  return [
    packageCard('youtube', 'YouTube', 'video', publish?.targets?.youtube, publish?.prepare?.youtube),
    packageCard('wordpress', 'WordPress', 'globe', publish?.targets?.wordpress, publish?.prepare?.wordpress),
    packageCard('site', 'Blog site', 'send', publish?.targets?.blog, publish?.prepare?.blog),
    {
      section: 'blog', label: 'Blog draft', glyph: 'pen', state: blog ? 'In Notion' : 'Nothing yet', title: blog?.title ?? '', url: blog?.url, urlText: 'Open in Notion', needs: false, go: 'Read here →',
    },
    {
      section: 'kb', label: 'Knowledge base entry', glyph: 'book', state: entry ? 'Saved' : 'Nothing yet', title: entry ? entryTitle(entry) : '', needs: false, go: 'Read entry →',
    },
  ];
}

export function mount({ back: backRoot, tools, totals, cards, dry }, ctx) {
  const dryText = el('span', {}, 'Nothing from this run is kept. Its knowledge base entry is a scratch copy in the run folder, Notion gets the sandbox tables, and nothing can be published.');
  dry.append(el('b', {}, 'DRY RUN'), dryText);
  const backButton = el('button', { type: 'button', class: 'btn run-back', 'data-testid': 'run-back' }, '← Dashboard');
  backButton.addEventListener('click', ctx.goHome);
  backRoot.append(backButton);

  const tile = (name, note) => {
    const value = el('b', { class: 'tile-value', 'data-testid': `run-total-${name}` }, '–');
    const noteEl = el('span', { class: 'tile-note', 'data-testid': `run-total-${name}-note` }, note);
    const button = el('button', { type: 'button', class: 'stat-tile', 'data-testid': `run-tile-${name}`, title: 'Open the per-step numbers' }, value, noteEl);
    button.addEventListener('click', () => ctx.openMetrics());
    totals.append(button);
    return { value, note: noteEl };
  };
  const time = tile('time', 'total time');
  const tokens = tile('tokens', 'tokens');
  const cost = tile('cost', 'API-equivalent');
  const calls = tile('calls', 'model calls');

  let run = null;
  let publish = null;
  let result = null;
  let loadedSig = '';
  let toolsSig = '';
  let cardsSig = '';
  // Card reads are numbered in the order they are sent; the count is never reset, so no number is reused. A read
  // answer lands only if it is newer than the last answer of its kind applied: an older one answered late is stale.
  let asked = 0;
  let applied = { publish: 0, result: 0 };

  const renderTools = () => {
    const sig = JSON.stringify([run.run_id, run.status, run.manage, run.dry_run]);
    if (sig === toolsSig) return;
    toolsSig = sig;
    const out = [];
    if (run.status === 'done') {
      const rerun = askButton({
        testid: 'run-rerun',
        label: 'Restart with same input',
        question: run.dry_run ? 'Start over from the input, as a new dry run?' : 'Start over from the input, as a new run?',
        yes: 'Yes, restart',
        action: async () => ctx.bus.emit('run:selected', (await ctx.api.restartRun(run.run_id)).run_id),
      });
      if (run.manage.rerun) {
        rerun.trigger.disabled = true;
        rerun.trigger.title = run.manage.rerun;
      }
      out.push(rerun.root);
    }
    if (run.dry_run && !ACTIVE.has(run.status)) {
      const real = askButton({
        testid: 'run-for-real',
        label: 'Run for real',
        question: 'Run this input for real? It writes to the knowledge base and the real Notion tables, and it can be published.',
        yes: 'Yes, run for real',
        action: async () => ctx.bus.emit('run:selected', (await ctx.api.restartRun(run.run_id, false, false)).run_id),
      });
      if (run.manage.rerun) {
        real.trigger.disabled = true;
        real.trigger.title = run.manage.rerun;
      }
      out.push(real.root);
    }
    const del = deleteButton(ctx, run.run_id, 'run-delete');
    if (run.manage.delete) {
      del.trigger.disabled = true;
      del.trigger.title = run.manage.delete;
    }
    out.push(del.root);
    tools.replaceChildren(...out);
  };

  const cardEl = (card) => {
    const open = el('button', { type: 'button', class: 'run-card-open', 'data-testid': `run-card-open-${card.section}` },
      el('span', { class: 'run-card-kind' }, icon(card.glyph), `${card.label} · `, el('span', { 'data-testid': `run-card-state-${card.section}` }, card.state)),
      el('b', { class: 'run-card-title', 'data-testid': `run-card-title-${card.section}` }, card.title),
      el('span', { class: 'run-card-go' }, card.go));
    open.addEventListener('click', () => ctx.bus.emit('output:open', card.section));
    const link = card.url ? [linkEl(card.url, { class: 'run-card-link', 'data-testid': `run-card-link-${card.section}` }, icon('link'), card.urlText)] : [];
    return el('section', { class: 'run-card', 'data-testid': `run-card-${card.section}`, 'data-needs': String(card.needs) }, open, ...link);
  };

  const renderCards = () => {
    const list = cardsFor(run, publish, result);
    const sig = JSON.stringify(list);
    if (sig === cardsSig) return;
    cardsSig = sig;
    cards.replaceChildren(...list.map(cardEl));
  };

  const renderTotals = () => {
    const t = run.telemetry;
    const total = t.tokens.input + t.tokens.output;
    time.value.textContent = fmtDuration(t.total_s);
    tokens.value.textContent = fmtCount(total);
    tokens.note.textContent = `tokens · ${fmtCount(t.tokens.output)} output`;
    cost.value.textContent = fmtCost(t.cost_usd, t.cost_estimated);
    cost.value.title = costTip(t.cost_usd, t.cost_estimated);
    calls.value.textContent = String(t.calls);
  };

  /** Asks only on a change: a poll a second must not ask Notion a second. */
  const load = () => {
    const id = run.run_id;
    const sig = JSON.stringify([id, run.status, run.packages, ctx.state.view]);
    if (sig === loadedSig) return;
    loadedSig = sig;
    read('publish', id, ctx.api.publishPackages, (body) => { publish = body; });
    if (result?.status === 'ready' || ACTIVE.has(run.status)) return;
    read('result', id, ctx.api.getResult, (body) => { result = body; });
  };

  const read = (kind, id, ask, set) => {
    asked += 1;
    const n = asked;
    ask(id).then((body) => {
      if (ctx.state.runId !== id || run?.run_id !== id || n <= applied[kind]) return;
      applied[kind] = n;
      set(body);
      renderCards();
    }, () => {});
  };

  const render = () => {
    dry.hidden = !run.dry_run;
    renderTools();
    renderTotals();
    renderCards();
    load();
  };

  ctx.bus.on('run:selected', () => {
    run = null;
    publish = null;
    result = null;
    loadedSig = '';
    toolsSig = '';
    cardsSig = '';
    applied = { publish: asked, result: asked }; // a read sent before this selection is stale, even for the same run
    tools.replaceChildren();
    cards.replaceChildren();
    dry.hidden = true;
  });
  ctx.bus.on('run:updated', (r) => {
    run = r;
    render();
  });
  ctx.bus.on('view:changed', () => {
    if (run) load(); // back from the Output tab, where a publish may have happened
  });
}
