/* Signs the owner in, reads the figures, and draws the page. Read only: every request here is a GET. */
'use strict';
const REFRESH_MS = 60000;
const VIEWS = ['platforms', 'live', 'platform', 'compare', 'calls', 'models', 'choose', 'brain', 'efficiency', 'keys', 'budgets', 'companies', 'news'];
const root = document.getElementById('app');
let calls = null, wanted = 0;   /* the call log on screen: { page, app, limit, rows, days, matched, cost } */
const NO_FILTERS = { q: '', model: '', result: '', min_cost: '' };
const NO_SHELF = { q: '', provider: '', status: '', private: '', sort: '' };
let shelf = null, shelfFor = NO_SHELF, shelfAsked = 0;   /* the full model list, read only when the Models page is open */
let period = 'today', filters = NO_FILTERS, saving = '', typing = 0;
/* News is read after the page is drawn, and only now and then. What has been read is remembered in this browser */
const NEWS_UI = { kind: '', company: '', all: false, sort: 'quality', models: false, retiring: false };
let news = null, newsAt = 0, newsFailed = false, newsUi = NEWS_UI, before = 0, noteOpen = true;   /* the note shows once for each sign-in */
const seen = () => { try { return Number(localStorage.getItem('newsSeen')) || 0; } catch { return 0; } };
const isNew = (i, since) => i.found > (since || news.generated_at - 7 * 86400);
const unread = (since) => news ? news.items.filter((i) => isNew(i, since)).length : 0;
function openNews(staying) { if (!news) return; noteOpen = false; if (!staying) before = seen();   /* what was new stays marked for the whole visit */
  try { localStorage.setItem('newsSeen', news.generated_at); } catch { /* private window */ } }
async function loadNews() {
  if (Date.now() - newsAt < 600000) return; newsAt = Date.now();
  let next = null; try { const r = await read('news'); if (r.ok) next = await r.json(); } catch { /* the page says it couldn't be read */ }
  if (!data) return;
  const had = !!news; newsFailed = !next; if (next) news = next; else newsAt = 0;
  if (next && place().view === 'news') openNews(had);
  if (!choosing()) draw();
}
let adminKey = '', data = null, stale = false, timer = 0, family = '', asked = 0;

/* ---------- a small template filler. It only ever sets text and attributes, never HTML, so nothing in the figures
   can become markup. Styles go through the style object because the page's policy allows no inline styles. ---------- */
const look = (scope, path) => path.split('.').reduce((v, k) => (v == null ? v : v[k]), scope);
const words = (scope, s) => s.replace(/\{\{(.+?)\}\}/g, (_, p) => { const v = look(scope, p); return v == null ? '' : String(v); });
function fill(from, to, scope) {
  for (const n of from.childNodes) {
    if (n.nodeType === Node.TEXT_NODE) { to.append(words(scope, n.data)); continue; }
    if (n.nodeType !== Node.ELEMENT_NODE) continue;
    if (n.localName === 'template') {
      if (n.dataset.each) { for (const item of look(scope, n.dataset.each) || []) fill(n.content, to, { ...scope, [n.dataset.as]: item }); }
      else if (look(scope, n.dataset.if)) fill(n.content, to, scope);
      continue;
    }
    const el = document.createElementNS(n.namespaceURI, n.localName);
    for (const a of n.attributes) {
      if (a.name === 'data-s') el.style.cssText = words(scope, a.value);
      else if (a.name === 'data-click') el.addEventListener('click', look(scope, a.value));
      else if (a.name === 'data-chart') el.append(chart(look(scope, a.value)));
      else el.setAttribute(a.name, words(scope, a.value));
    }
    fill(n, el, scope);
    /* form fields: what they hold, and what to do when it changes. A list needs its options first. */
    if (n.dataset.value) el.value = look(scope, n.dataset.value);
    for (const kind of ['input', 'change']) if (n.dataset[kind]) { const then = look(scope, n.dataset[kind]); el.addEventListener(kind, () => then(el.value)); }
    to.append(el);
  }
}
let charts = 0;
function chart({ points, colour }) {
  const make = (name, attrs, ...kids) => { const e = document.createElementNS('http://www.w3.org/2000/svg', name); for (const k in attrs) e.setAttribute(k, attrs[k]); e.append(...kids); return e; };
  const top = Math.max(...points, 1e-9), list = points.length === 1 ? [points[0], points[0]] : points, id = 'fade' + (++charts);
  const at = list.map((v, i) => (i * 320 / Math.max(1, list.length - 1)).toFixed(1) + ',' + (98 - v / top * 90).toFixed(1)).join(' ');
  return make('svg', { viewBox: '0 0 320 104', preserveAspectRatio: 'none', class: 'chart', 'aria-hidden': 'true' },
    make('defs', {}, make('linearGradient', { id, x2: 0, y2: 1 }, make('stop', { 'stop-color': colour, 'stop-opacity': .45 }), make('stop', { offset: 1, 'stop-color': colour, 'stop-opacity': 0 }))),
    make('polygon', { points: '0,104 ' + at + ' 320,104', fill: `url(#${id})` }),
    make('polyline', { points: at, fill: 'none', stroke: colour, 'stroke-width': 2, 'vector-effect': 'non-scaling-stroke' }));
}

/* ---------- where we are: the address bar, so Back works ---------- */
function place() {
  const [view, app] = location.hash.slice(1).split('/');
  if (!VIEWS.includes(view)) return { view: 'platforms', app: '' };
  let id = ''; try { id = decodeURIComponent(app || ''); } catch { /* a mangled link opens the front page */ }
  const known = data && data.platforms.some((p) => p.id === id);
  if (view === 'calls') return { view, app: known ? id : '' };
  return view === 'platform' && !known ? { view: 'platforms', app: '' } : { view, app: id };
}
const go = (view, app) => { location.hash = view + (app ? '/' + encodeURIComponent(app) : ''); };
const theme = () => document.documentElement.dataset.theme || 'dark';
function setTheme(t) { document.documentElement.dataset.theme = t; try { localStorage.setItem('theme', t); } catch { /* private window */ } }
{ let saved = ''; try { saved = localStorage.getItem('theme'); } catch { /* private window */ }
  document.documentElement.dataset.theme = saved === 'light' || saved === 'dark' ? saved : matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark'; }

const blocks = new Blocks();
const live = new Live();
const orb = new Orb({ logo: logoPicture, mark: markPicture, pick: (id) => go('platform', id) });

function draw() {
  if (!data) return door('');
  const { view, app } = place(), log = calls && calls.app === app && calls.page === (view === 'calls') ? calls : null;
  const scope = viewModel(data, { view, app, family, calls: log, moreCalls: () => loadCalls(Math.min(1000, (calls ? calls.limit : 60) * 4)), light: theme() === 'light', stale, go, filters, saving, setFilters, download, shelf, shelfFor, setShelf, moreShelf: () => loadShelf(Math.min(2000, (shelf && shelf.limit || 60) * 4)), news, newsFailed, newsUi, setNews: (some) => { newsUi = { ...newsUi, ...some }; draw(); }, unread: (i) => isNew(i, before), unreadThen: unread(before), unreadNow: unread(seen()), isUnread: (i) => isNew(i, seen()), noteOpen, closeNote: () => { noteOpen = false; draw(); },
    setPeriod: (p) => { if (p !== period) { period = p; load(); } },
    setFamily: (f) => { family = f; draw(); }, flip: () => { setTheme(theme() === 'light' ? 'dark' : 'light'); draw(); }, signOut: () => { forget(); door(''); } });
  /* redrawing replaces the page, so put the reader back where they were */
  const held = document.activeElement, id = root.contains(held) ? held.id : '', caret = id && held.localName === 'input' ? [held.selectionStart, held.selectionEnd] : null, mark = (e) => e.localName + '|' + (e.getAttribute('aria-label') || e.textContent.trim()), was = root.contains(held) ? mark(held) : '', y = scrollY;
  const next = document.createDocumentFragment();
  fill(document.getElementById('dashboard').content, next, scope);
  root.style.minHeight = root.offsetHeight + 'px'; root.replaceChildren(next); root.style.minHeight = '';
  scrollTo(0, y);
  const field = id && document.getElementById(id);
  if (field) { field.focus({ preventScroll: true }); if (caret) field.setSelectionRange(...caret); }
  else if (was) { const back = [...root.querySelectorAll('button')].find((e) => mark(e) === was); if (back) back.focus({ preventScroll: true }); }
  fit();

  orb.set({ apps: scope.orbApps, now: scope.nowHour, view, open: app, light: theme() === 'light' });
  const shown = [...root.querySelectorAll('[data-ref=orb]')].find((c) => c.clientWidth) || null;
  live.set({ apps: scope.orbApps, usual: data.models.filter((m) => m.calls), light: theme() === 'light' });
  live.attach(root.querySelector('[data-ref=live-page]'));
  blocks.attach(view === 'live' ? null : root.querySelector('[data-ref=blocks]'), theme() === 'light');
  orb.attach(shown, root.querySelector('[data-ref=lines]'));
}

/* The home screen's left column runs the height of the window. Extra cards go in, most useful first, while they fit;
   if even the first is too long it is cut to the rows there is room for. A phone scrolls, so it shows them all. */
function fit() {
  const col = root.querySelector('.home .L'); if (!col) return;
  const cards = [...col.querySelectorAll('[data-fit]')].sort((a, b) => a.dataset.fit - b.dataset.fit); cards.forEach((c) => c.classList.remove('in', 'cutoff', 'tall'));
  if (getComputedStyle(cards[0]).display !== 'none') return;
  const room = col.clientHeight, [split, companies, ...rest] = cards;
  /* tries some cards together, and takes them out again if the column grows */
  const fits = (...want) => { const now = want.map((w) => { const [card, ...how] = [].concat(w); card.classList.add('in', ...how); return card; }); if (col.clientHeight <= room + 1) return true; now.forEach((x) => x.classList.remove('in', 'cutoff', 'tall')); return false; };
  if (fits(split, companies)) rest.forEach((x) => fits(x));
  else if (!fits([split, 'cutoff', 'tall'], companies) && !fits(split)) fits([split, 'cutoff']);
}

/* ---------- signing in and refreshing ---------- */
/* the only way this page asks for anything */
const read = (path) => fetch('/v1/admin/usage/' + path, { headers: { Authorization: 'Bearer ' + adminKey }, cache: 'no-store', credentials: 'omit' });
/* an open list would close if the page were redrawn under it */
const choosing = () => { try { return !!root.querySelector('select:open'); } catch { return false; } };
const asking = (limit, app, page) => { const q = new URLSearchParams({ limit }); if (app) q.set('app', app); if (page) { q.set('period', period); for (const k in filters) if (filters[k]) q.set(k, filters[k]); } return 'calls?' + q; };
/* the call log is only read when a page shows it. Only its own page is filtered */
async function loadCalls(limit) {
  const { view, app } = place(), page = view === 'calls', mine = ++wanted; if (!['platforms', 'platform', 'calls'].includes(view)) return;
  const most = limit || (calls && calls.app === app && calls.page === page ? calls.limit : 60);
  try {
    const r = await read(asking(most, app, page));
    if (!r.ok) return; const body = await r.json();
    if (mine !== wanted || !data) return;   /* moved on, or signed out, while waiting */
    calls = { page, app, limit: most, rows: body.calls, days: body.days, matched: body.matched, cost: body.cost }; if (!choosing()) draw();
  } catch { /* the page keeps what it has, and tries again at the next refresh */ }
}
function setFilters(some) { filters = { ...filters, ...some }; clearTimeout(typing); typing = setTimeout(() => loadCalls(60), 'q' in some && some.q ? 300 : 0); }

async function loadShelf(limit) {
  if (place().view !== 'models') return;
  const mine = ++shelfAsked, most = limit || 60, q = new URLSearchParams({ limit: most }); for (const k in shelfFor) if (shelfFor[k]) q.set(k, shelfFor[k]);
  let next = { ...(shelf || {}), failed: true };
  try { const r = await read('market?' + q); if (r.ok) next = { ...await r.json(), limit: most }; } catch { /* the page says it couldn't be read */ }
  if (mine !== shelfAsked || !data) return;
  shelf = next; if (!choosing()) draw();
}
function setShelf(some) { shelfFor = { ...shelfFor, ...some }; clearTimeout(typing); typing = setTimeout(() => loadShelf(), some.q ? 300 : 0); }

/* the Live page asks once a second, and only while it is open and in sight */
let liveTimer = 0;
async function loadLive() {
  clearTimeout(liveTimer); if (!data || place().view !== 'live') return;
  if (!document.hidden) try { const r = await read('live'); if (r.ok) { const snap = await r.json(); if (!data) return; live.update(snap); } else live.miss(); } catch { live.miss(); }
  if (data && place().view === 'live') { clearTimeout(liveTimer); liveTimer = setTimeout(loadLive, 1000); }
}

/* ---------- every matching call as a file Excel opens ---------- */
const save = async (name, text) => { const a = document.createElement('a'); a.href = URL.createObjectURL(new Blob([text], { type: 'text/csv;charset=utf-8' })); a.download = name; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 10000); };
const COLUMNS = { 'Time (UTC)': (c) => new Date(c.at * 1000).toISOString().slice(0, 19).replace('T', ' '), Platform: (c) => nameOf(c.app), 'Data': (c) => ({ personal: 'Personal', code: 'Private code', non_personal: 'Not personal' })[c.data_class] || '', 'What for': (c) => c.purpose ? plain(c.purpose) : '', 'Kind of task': (c) => familyName(c.family), Company: (c) => c.provider ? provider(c.provider) : '', Model: (c) => c.model,
  'Tokens in': (c) => c.tokens_in, 'Tokens out': (c) => c.tokens_out, 'Cost (USD)': (c) => c.cost_usd, 'Time taken (s)': (c) => c.latency_ms == null ? null : c.latency_ms / 1000, Result: (c) => c.ok ? 'Answered' : ended(c.error), Account: (c) => accountOf(c), 'Failed tries': (c) => failedTries(c).join('; '), 'By a fallback': (c) => c.fallback ? 'Yes' : 'No', Graded: (c) => c.correct == null ? '' : c.correct ? 'Right' : 'Wrong', 'Came from': (c) => c.source, Program: (c) => c.client, Address: (c) => c.address };
/* a label that starts like a formula gets a quote mark in front, so Excel shows it and never runs it */
const cell = (v) => v == null ? '' : typeof v === 'number' ? String(v) : '"' + String(v).replace(/^[=+\-@\t\r]/, "'$&").replace(/"/g, '""') + '"';
const sheet = (rows) => '\ufeff' + [Object.keys(COLUMNS).map(cell), ...rows.map((c) => Object.values(COLUMNS).map((get) => cell(get(c))))].map((r) => r.join(',')).join('\r\n') + '\r\n';
async function download() {
  const say = (text) => { saving = text; if (data) draw(); }, { app } = place(), days = new Date(data.generated_at * 1000).toISOString().slice(0, 10);
  say('Preparing…');
  try {
    const r = await read(asking(10000, app, true)); if (!r.ok) throw new Error('refused');
    const { calls: rows, matched } = await r.json(); if (!data) return;
    await save(`ai-calls-${app ? app.replace(/[^\w-]+/g, '-') + '-' : ''}${period}-${days}.csv`, sheet(rows));
    say(matched > rows.length ? `Saved the newest ${num(rows.length)}` : 'Saved');
  } catch { say('Couldn’t save. Try again'); }
  setTimeout(() => say(''), 4000);
}
function forget() { adminKey = ''; news = null; newsAt = 0; newsFailed = false; newsUi = NEWS_UI; before = 0; noteOpen = true; data = null; calls = null; wanted++; filters = NO_FILTERS; shelf = null; shelfFor = NO_SHELF; shelfAsked++; period = 'today'; clearTimeout(typing); blocks.stop(); live.clear(); clearTimeout(liveTimer); asked++; clearTimeout(timer); orb.stop(); orb.t0 = null; }
function door(message) {
  const next = document.createDocumentFragment();
  fill(document.getElementById('sign-in').content, next, { message });
  root.replaceChildren(next);
  const form = document.getElementById('door'), key = document.getElementById('key');
  key.focus();
  form.addEventListener('submit', (e) => { e.preventDefault(); adminKey = key.value.trim(); form.querySelector('.go').textContent = 'Opening…'; load(); });
}
const REFUSED = { 401: 'That isn’t the admin key.', 404: 'The gateway is switched off (AJ_LLM_GATEWAY_ENABLED).', 503: 'No admin key is set on the gateway. Add AJ_LLM_ADMIN_KEY, at least 32 characters.' };
async function load() {
  const mine = ++asked; clearTimeout(timer);
  let status = 0, fresh = null;
  try {
    /* a header can only carry plain ASCII, and no real key has anything else */
    if (!/^[\x21-\x7e]+$/.test(adminKey)) status = 401;
    else {
      const r = await read('overview?period=' + period);
      status = r.status; if (r.ok) fresh = await r.json();
    }
  } catch { status = 0; }
  if (mine !== asked) return;   /* signed out, or asked again, while waiting */
  if (REFUSED[status]) { forget(); return door(REFUSED[status]); }
  if (!fresh && !data) { adminKey = ''; return door('Couldn’t reach the gateway. Try again.'); }
  /* the gateway was updated while this tab was open: its figures may not fit this page, so load the new one */
  if (fresh && fresh.build && fresh.build !== document.querySelector('meta[name=build]').content) { forget(); return location.reload(); }
  if (fresh) data = fresh;
  stale = !fresh;
  if (!choosing()) draw(); loadCalls(); loadNews(); loadLive(); if (!shelf || shelf.failed) loadShelf();
  timer = setTimeout(load, REFRESH_MS);
}
addEventListener('hashchange', () => { if (data) { if (place().view === 'news') openNews(); draw(); scrollTo(0, 0); loadCalls(); loadShelf(); loadLive(); } });
document.addEventListener('visibilitychange', () => { if (data && !document.hidden && Date.now() / 1000 - data.generated_at > REFRESH_MS / 1000) load(); });
addEventListener('resize', () => { fit(); if (data && orb.cv && !orb.cv.clientWidth) draw(); });
if (document.fonts) document.fonts.load('600 17px Inter');
door('');
