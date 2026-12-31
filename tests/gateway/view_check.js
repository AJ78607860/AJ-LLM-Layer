/* Fills every view of the dashboard's template from a real overview and reports anything missing or malformed.
   Run by test_dashboard.py: node view_check.js <web folder> < overview.json */
'use strict';
const fs = require('fs'), path = require('path'), vm = require('vm');
const web = process.argv[2], data = JSON.parse(fs.readFileSync(0, 'utf8'));
const html = fs.readFileSync(path.join(web, 'index.html'), 'utf8');
vm.runInThisContext(fs.readFileSync(path.join(web, 'view.js'), 'utf8') + '\nglobalThis.viewModel = viewModel;');
const look = (scope, p) => p.split('.').reduce((v, k) => (v == null ? undefined : v[k]), scope), bad = [], shown = {};

/* the template as a tree of blocks: enough of a parser for our own file */
function parse(text) {
  const top = { kids: [] }, stack = [top], re = /<template data-(each|if)="([^"]+)"(?: data-as="(\w+)")?>|<\/template>/g; let at = 0, m;
  while ((m = re.exec(text))) { stack[stack.length - 1].kids.push(text.slice(at, m.index)); at = re.lastIndex;
    if (m[1]) { const b = { kind: m[1], path: m[2], as: m[3], kids: [] }; stack[stack.length - 1].kids.push(b); stack.push(b); } else stack.pop(); }
  top.kids.push(text.slice(at)); if (stack.length !== 1) bad.push('unbalanced templates'); return top;
}
function walk(block, scope, where) {
  let out = '';
  for (const k of block.kids) {
    if (typeof k === 'string') {
      out += k.replace(/\{\{(.+?)\}\}/g, (_, p) => { const v = look(scope, p); if (v === undefined) bad.push(`${where}: {{${p}}} is missing`); return v; });
      for (const [, p] of k.matchAll(/data-click="([^"]+)"/g)) if (typeof look(scope, p) !== 'function') bad.push(`${where}: click ${p} does nothing`);
      for (const [, p] of k.matchAll(/data-(?:input|change)="([^"]+)"/g)) if (typeof look(scope, p) !== 'function') bad.push(`${where}: field ${p} does nothing`);
      for (const [, p] of k.matchAll(/data-value="([^"]+)"/g)) if (look(scope, p) === undefined) bad.push(`${where}: value ${p} is missing`);
      for (const [, p] of k.matchAll(/data-chart="([^"]+)"/g)) { const c = look(scope, p); if (!c || !c.points.length || !c.points.every(Number.isFinite)) bad.push(`${where}: chart ${p}`); }
    } else if (k.kind === 'if') { const v = look(scope, k.path); if (v === undefined) bad.push(`${where}: if ${k.path} is missing`); if (v) out += walk(k, scope, where); }
    else { const list = look(scope, k.path); if (!Array.isArray(list)) bad.push(`${where}: each ${k.path} is not a list`); else for (const item of list) out += walk(k, { ...scope, [k.as]: item }, where); }
  }
  return out;
}
const a = html.indexOf('<template id="dashboard">') + '<template id="dashboard">'.length;
const tree = parse(html.slice(a, html.lastIndexOf('</template>')));
const views = ['platforms', 'platforms/stale', 'live', 'compare', 'calls', ...data.platforms.map((p) => 'calls/' + p.id), 'models', 'choose', 'brain', 'efficiency', 'keys', 'budgets', 'companies', 'choose/all', 'efficiency/all', 'news', 'news/accounting', 'news/all', ...data.platforms.map((p) => 'platform/' + p.id)];
for (const light of [false, true]) for (const v of views) {
  const [view, app] = v.split('/');
  const nothing = () => {}, page = walk(tree, viewModel(data, { view, app: app || '', family: '', light, stale: app === 'stale', moreCalls: () => {}, news: data.news || null, newsFailed: app === 'failed', newsUi: { kind: '', company: '', all: app === 'all', sort: app === 'accounting' ? 'accounting' : 'quality', models: app === 'all', retiring: app === 'all' }, setNews: () => {}, unread: () => true, unreadThen: 2, unreadNow: 2, isUnread: () => true, noteOpen: true, closeNote: () => {}, shelf: data.shelf || null, shelfFor: { q: '', provider: '', status: '', private: '', sort: '' }, setShelf: () => {}, moreShelf: () => {}, filters: { q: '', model: '', result: '', min_cost: '' }, saving: '', setFilters: nothing, download: nothing, setPeriod: nothing, calls: { limit: 200, days: 30, rows: (data.calls || []).filter((c) => !app || c.app === app) }, go: nothing, setFamily: nothing, flip: nothing, signOut: nothing }), v);
  const words = page.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ');
  for (const w of ['undefined', 'NaN', 'Infinity', '[object', 'null']) if (page.includes(w)) bad.push(`${v}: shows ${w}`);
  shown[v] = words;
}
process.stdout.write(JSON.stringify({ bad: [...new Set(bad)], shown }));
