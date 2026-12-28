/* Signs the owner in, reads the figures, and draws the page. Read only: every request here is a GET. */
'use strict';
const REFRESH_MS = 60000;
const VIEWS = ['platforms', 'platform', 'compare', 'calls', 'models', 'choose', 'brain', 'efficiency', 'keys', 'budgets'];
const root = document.getElementById('app');
let calls = null, wanted = 0;   /* the call log on screen: { app, limit, rows, days } */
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
const orb = new Orb({ logo: logoPicture, mark: markPicture, pick: (id) => go('platform', id) });

function draw() {
  if (!data) return door('');
  const { view, app } = place(), log = calls && calls.app === app ? calls : null;
  const scope = viewModel(data, { view, app, family, calls: log, moreCalls: () => loadCalls(Math.min(1000, (calls ? calls.limit : 60) * 4)), light: theme() === 'light', stale, go,
    setFamily: (f) => { family = f; draw(); }, flip: () => { setTheme(theme() === 'light' ? 'dark' : 'light'); draw(); }, signOut: () => { forget(); door(''); } });
  /* redrawing replaces the page, so put the reader back where they were */
  const held = document.activeElement, mark = (e) => e.localName + '|' + (e.getAttribute('aria-label') || e.textContent.trim()), was = root.contains(held) ? mark(held) : '', y = scrollY;
  const next = document.createDocumentFragment();
  fill(document.getElementById('dashboard').content, next, scope);
  root.style.minHeight = root.offsetHeight + 'px'; root.replaceChildren(next); root.style.minHeight = '';
  scrollTo(0, y);
  if (was) { const back = [...root.querySelectorAll('button')].find((e) => mark(e) === was); if (back) back.focus({ preventScroll: true }); }
  orb.set({ apps: scope.orbApps, now: scope.nowHour, view, open: app, light: theme() === 'light' });
  const shown = [...root.querySelectorAll('[data-ref=orb]')].find((c) => c.clientWidth) || null;
  blocks.attach(root.querySelector('[data-ref=blocks]'), theme() === 'light');
  orb.attach(shown, root.querySelector('[data-ref=lines]'));
}

/* ---------- signing in and refreshing ---------- */
/* the call log is only read when a page shows it */
async function loadCalls(limit) {
  const { view, app } = place(), mine = ++wanted; if (!['platforms', 'platform', 'calls'].includes(view)) return;
  const most = limit || (calls && calls.app === app ? calls.limit : 60);
  try {
    const r = await fetch('/v1/admin/usage/calls?limit=' + most + (app ? '&app=' + encodeURIComponent(app) : ''), { headers: { Authorization: 'Bearer ' + adminKey }, cache: 'no-store', credentials: 'omit' });
    if (!r.ok) return; const body = await r.json();
    if (mine !== wanted || !data) return;   /* moved on, or signed out, while waiting */
    calls = { app, limit: most, rows: body.calls, days: body.days }; draw();
  } catch { /* the page keeps what it has, and tries again at the next refresh */ }
}
function forget() { adminKey = ''; data = null; calls = null; wanted++; blocks.stop(); asked++; clearTimeout(timer); orb.stop(); orb.t0 = null; }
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
      const r = await fetch('/v1/admin/usage/overview', { headers: { Authorization: 'Bearer ' + adminKey }, cache: 'no-store', credentials: 'omit' });
      status = r.status; if (r.ok) fresh = await r.json();
    }
  } catch { status = 0; }
  if (mine !== asked) return;   /* signed out, or asked again, while waiting */
  if (REFUSED[status]) { forget(); return door(REFUSED[status]); }
  if (!fresh && !data) { adminKey = ''; return door('Couldn’t reach the gateway. Try again.'); }
  if (fresh) data = fresh;
  stale = !fresh;
  draw(); loadCalls();
  timer = setTimeout(load, REFRESH_MS);
}
addEventListener('hashchange', () => { if (data) { draw(); scrollTo(0, 0); loadCalls(); } });
document.addEventListener('visibilitychange', () => { if (data && !document.hidden && Date.now() / 1000 - data.generated_at > REFRESH_MS / 1000) load(); });
addEventListener('resize', () => { if (data && orb.cv && !orb.cv.clientWidth) draw(); });
if (document.fonts) document.fonts.load('600 17px Inter');
door('');
