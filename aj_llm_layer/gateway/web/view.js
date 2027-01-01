/* Turns the gateway's figures into the words, bars and colours on the approved boards. No figure is made up here: what
   the gateway doesn't know is shown as "Unknown". */
'use strict';
/* ---------- names and logos ---------- */
const KNOWN = {
  ajassistant: ['AJ Assistant', 'aj_assistant.svg'], calibre: ['Caliber', 'caliber.svg'], caliber: ['Caliber', 'caliber.svg'],
  caliberqa: ['Caliber QA', 'caliber.svg'], calibreqa: ['Caliber QA', 'caliber.svg'], quadrahelm: ['Quadrahelm', 'quadrahelm.svg'], quadrahelmqa: ['Quadrahelm QA', 'quadrahelm.svg'], qa: ['Quadrahelm QA', 'quadrahelm.svg'],
  paymentschaser: ['Payments Chaser', 'arena.svg'],   /* the first letter of the Arena wordmark: the whole word can't be read at this size */
  ledgerslab: ['Ledgers Lab', ['ledgerslab-symbol-light.svg', 'ledgerslab-symbol-ink.svg']] };
const known = (id) => KNOWN[String(id).toLowerCase().replace(/[^a-z0-9]/g, '')];
const plain = (id) => { const s = String(id).replace(/[_-]+/g, ' ').trim(); return s.charAt(0).toUpperCase() + s.slice(1); };
const nameOf = (id) => (known(id) || [plain(id)])[0];
const logoUrl = (id, light) => { const k = known(id); return k ? '/dashboard/' + (Array.isArray(k[1]) ? k[1][light ? 1 : 0] : k[1]) : ''; };
const isBare = (id) => Array.isArray((known(id) || [])[1]);
/* a platform we hold no logo for gets an empty outline, never an invented logo */
const logoCss = (id, light) => { const u = logoUrl(id, light); return !u ? 'border:1.5px dashed var(--ink3)' : `background-image:url("${u}")` + (isBare(id) ? ';border-radius:0;background-size:128%' : ';box-shadow:0 0 0 1px var(--edge)'); };
/* ---------- the AI companies' own marks (see THIRD_PARTY.txt). One we hold no mark for shows its name only ---------- */
const MARKS = 'ai21 amazon_nova anthropic azure baseten bedrock byteplus cerebras cloudflare cohere databricks deepinfra deepseek fireworks friendli gemini gmi groq huggingface hyperbolic inception meta minimax mistral moonshot nebius novita nvidia openai openrouter perplexity qianfan qwen reka sambanova stepfun tencent together vercel xai xiaomi zai'.split(' ');
const MAKERS = [[/^(gpt|o\d|chatgpt)|^openai\//, 'openai'], [/claude|^anthropic\//, 'anthropic'], [/grok/, 'xai'], [/gemini|gemma/, 'gemini'], [/^(mistral|ministral|magistral|codestral|devstral)/, 'mistral'], [/deepseek/, 'deepseek'], [/qwen|qwq/, 'qwen'], [/kimi|^moonshot/, 'moonshot'], [/^glm|^z-ai\//, 'zai'],
  [/minimax/, 'minimax'], [/^command|^cohere\//, 'cohere'], [/^meta\/|^meta-llama\/|^(llama|muse)-/, 'meta'], [/^amazon\/|^nova-/, 'amazon_nova'], [/^nvidia\/|nemotron/, 'nvidia'], [/^stepfun\/|^step-/, 'stepfun'], [/^xiaomi\/|^mimo-/, 'xiaomi'], [/^tencent\/|^hunyuan/, 'tencent']];
const makerOf = (model) => (MAKERS.find(([re]) => re.test(String(model).toLowerCase())) || [])[1];
const markUrl = (company) => MARKS.includes(company) ? `/dashboard/ai-${company}.svg` : '';
/* always on white, in the company's own colours, so no mark is ever recoloured */
const markCss = (company) => { const u = markUrl(company); return u ? `background:#fff url("${u}") center/76% no-repeat;box-shadow:0 0 0 1px var(--edge)` : 'display:none'; };
const pictures = {};
function picture(u, bare) { if (!u) return null; if (!pictures[u]) { pictures[u] = new Image(); pictures[u].src = u; pictures[u].bare = bare; } const p = pictures[u]; return p.complete && p.naturalWidth ? p : null; }
const logoPicture = (id, light) => picture(logoUrl(id, light), isBare(id)), markPicture = (model) => picture(markUrl(makerOf(model)), false);

/* ---------- numbers as words. All days and times are UTC, like the gateway's own ---------- */
const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'];
const num = (v) => Math.round(v).toLocaleString('en-GB');
const money = (v) => v > 0 && v < .005 ? '<$0.01' : '$' + v.toLocaleString('en-GB', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const whole = (v) => v === 0 ? '$0' : v < 10 ? money(v) : '$' + num(v);
const small = (v) => v == null ? 'Unknown' : v >= .1 ? '$' + v.toFixed(2) : v >= .01 ? '$' + v.toFixed(3) : v >= .0001 || v === 0 ? '$' + v.toFixed(4) : '<$0.0001';
const mill = (v) => v >= 1e6 ? (v / 1e6).toFixed(1) + 'M' : v >= 1e3 ? Math.round(v / 1e3) + 'k' : num(v);
const pct = (v) => (v * 100).toFixed(1) + '%', pc = (v) => Math.round(v * 100) + '%';
const secs = (ms) => ms == null ? 'Unknown' : (ms / 1000).toFixed(1) + ' s';
const tiny = (ms) => ms == null ? 'Unknown' : ms < 10 ? ms.toFixed(1) + ' ms' : ms < 1000 ? Math.round(ms) + ' ms' : secs(ms);
const p2 = (n) => String(n).padStart(2, '0');
const clock = (ts) => { const d = new Date(ts * 1000); return p2(d.getUTCHours()) + ':' + p2(d.getUTCMinutes()); };
const dayMonth = (ts) => { const d = new Date(ts * 1000); return d.getUTCDate() + ' ' + MONTHS[d.getUTCMonth()].slice(0, 3); };
const monthOf = (ym) => MONTHS[Number(ym.slice(5, 7)) - 1];
const count = (n, one, many) => num(n) + ' ' + (n === 1 ? one : many || one + 's');
const inWords = (n) => ['no', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine'][n] || num(n);
const familyName = (f) => plain(f);
const provider = (p) => ({ openai: 'OpenAI', anthropic: 'Anthropic', xai: 'xAI', openrouter: 'OpenRouter', deepseek: 'DeepSeek', qwen: 'Alibaba Qwen', moonshot: 'Moonshot', zai: 'Z.ai', gemini: 'Google Gemini', bedrock: 'Amazon Bedrock', minimax: 'MiniMax' }[p] || plain(p));
const unbroken = (id) => id.replace(/-/g, '\u2060-\u2060');
const ENDED = { timeout: 'timed out', rate_limit: 'rate limited', unavailable: 'provider outage', quota: 'out of credit', auth: 'provider refused our key', refused: 'refused', bad_request: 'request not accepted', not_configured: 'no model available', too_costly: 'too large a call for the account', app_limit: 'over its weekly limit', internal: 'gateway fault' };
/* the likely range of a quality score, and how many of its grades are real answers */
const range = (r) => r.accuracy_lower_bound == null ? '–' : r.accuracy_upper_bound == null ? pc(r.accuracy_lower_bound) : `${Math.round(r.accuracy_lower_bound * 100)}–${pc(r.accuracy_upper_bound)}`;
const marks = (r) => (r.self_tests ? `${num(r.graded - r.self_tests)} real, ${num(r.self_tests)} own tests` : r.graded ? num(r.graded) + ' real' : '0') + (r.checks ? `, ${num(r.checks)} checked by apps (${num(r.checks_right)} right)` : '');
/* what was tried before a call ended. Accounts are numbers: a key is never here */
const TRY = { ...ENDED, failed_check: 'answer failed a check', 'skipped:cooling_down': 'resting', 'skipped:spend_limit_reached': 'over its limit' };
const tryText = (t, same) => `${provider(t.provider)}${t.account ? ' account ' + t.account : ''}, ${t.model && t.model !== same ? t.model + ', ' : ''}${TRY[t.outcome.split(':').slice(0, 2).join(':')] || plain(t.outcome.replace(/^skipped:/, '')).toLowerCase()}`;
const failedTries = (c) => (c.tries || []).filter((t) => t.outcome !== 'ok').map((t) => tryText(t, c.model));
const accountOf = (c) => { const last = c.ok && (c.tries || []).filter((t) => t.outcome === 'ok').pop(); return last && last.account || ''; };
const ended = (k) => ENDED[k] || plain(k).toLowerCase();
const MOSTLY = { timeout: 'timeouts', rate_limit: 'rate limits', unavailable: 'provider outages', refused: 'refusals', bad_request: 'requests not accepted', too_costly: 'calls too large for the account', app_limit: 'calls over its weekly limit', internal: 'gateway faults' };
const mostly = (k) => MOSTLY[k] || ended(k);

function viewModel(d, ui) {
  const { view, light } = ui, T = d.totals, set = { bar: pc(d.settings.min_quality), samples: num(d.settings.min_samples) };
  const LG = (id) => logoCss(id, light), NOLOGO = LG(''), HIDE = 'display:none', AI = (model) => markCss(makerOf(model));
  const go = {}; ['platforms', 'live', 'compare', 'models', 'choose', 'brain', 'efficiency', 'keys', 'budgets', 'companies', 'news'].forEach((v) => { go[v] = () => ui.go(v); });
  const open = (id) => () => ui.go('platform', id), all4 = ui.app === 'all', flipAll = (v) => () => ui.go(v, all4 ? '' : 'all');
  go.evidence = () => ui.go('efficiency', 'all');
  const now = d.generated_at, today = (ts) => dayMonth(ts) === dayMonth(now) && now - ts < 86400;
  const when = (ts) => ts == null ? 'Never' : today(ts) ? 'Today ' + clock(ts) : dayMonth(ts);
  /* what the figures cover: every label below says which */
  const PERIODS = { today: ['Today', 'today', 'yet today'], week: ['7 days', 'in 7 days', 'in 7 days'], month: ['This month', 'this month', 'this month'] };
  const [HEAD, SPAN, YET] = PERIODS[d.period], monthly = d.period === 'month', spent = (v) => v ? money(v) : '$0';
  const periods = Object.entries(PERIODS).map(([k, [name]]) => ({ name, on: k === d.period, cls: k === d.period ? 'on' : '', pick: () => ui.setPeriod(k) }));
  const headline = (calls, spend, total) => [[num(calls), 'calls ' + SPAN], [money(spend), 'spent ' + SPAN], ...(monthly ? [] : [[whole(total), 'this month']])];
  const month = monthOf(d.month.name), shortMonth = month.slice(0, 3), left = d.month.days - d.month.day, daysLeft = left ? `with ${count(left, 'day')} left` : 'on the last day';
  const mark = (d.month.share * 100).toFixed(1) + '%';
  const meter = (f, hot) => ({ track: '', fill: 'width:' + Math.min(100, Math.max(0, f || 0) * 100).toFixed(1) + '%;background:' + (hot ? 'var(--amb)' : 'var(--grad)') + ';box-shadow:0 0 10px ' + (hot ? 'rgba(255,196,107,.5)' : 'rgba(124,147,255,.6)') });
  const bud = (name, spent, cap, id, company) => { const hot = !!cap && spent >= cap; return { name, lg: id ? LG(id) : markCss(company), ink: hot ? 'var(--warn)' : 'var(--ink2)', text: cap ? whole(spent) + ' of ' + whole(cap) : whole(spent) + (id ? ', no budget set' : ', no limit set'), now: cap ? mark : '0;display:none', ...meter(cap ? spent / cap : 0, hot) }; };
  const apps = d.platforms, hot = (a) => a.trouble.length > 0, over = (a) => a.trouble.includes('over_budget'), bad = (a) => a.trouble.includes('errors');
  const err = (a) => a.calls ? a.failed / a.calls : 0, sq = (a) => 'sq' + (hot(a) ? ' w' : a.calls ? '' : ' o');
  const trouble = (a) => over(a) ? 'over budget' : pct(a.error_share_today) + (d.period === 'today' ? ' errors' : ' errors today');
  const idle = (a) => a.key === 'removed' ? 'no key now' : a.last_call ? 'no calls ' + SPAN : 'never called';
  const cap1 = (s) => s.charAt(0).toUpperCase() + s.slice(1);

  /* a platform's colour: blues for those kept to private companies, violets for those that may use every company */
  const TINTS = light ? { kept: ['#0B7A96', '#2F5FE0', '#0B7F5C', '#4A78B8', '#0A6470'], free: ['#7A3FE0', '#C2268F', '#5040D8', '#B8436F', '#9A2CC9'] } : { kept: ['#38E1FF', '#5B93FF', '#2FE6B4', '#7FA8FF', '#1FB6C9'], free: ['#B07CFF', '#FF70D2', '#8878FF', '#FF9EC4', '#DD66FF'] };
  const tint = {}; for (const kind of ['kept', 'free']) apps.filter((a) => (kind === 'kept') === !!a.private).map((a) => a.id).sort().forEach((id, i) => { tint[id] = TINTS[kind][i % 5]; });
  const shareOf = (a) => T.spend > 0 ? a.spend / T.spend : 0, sharePc = (v) => v > 0 && v < .01 ? '<1%' : pc(v);

  /* the centre */
  const orbApps = apps.map((a, i) => ({ id: a.id, name: nameOf(a.id), calls: a.calls, hot: hot(a), runs: a.slots.map((s) => s / 4 + .125),
    sub: a.calls ? count(a.calls, 'call') + ', ' + money(a.spend) : idle(a), tint: tint[a.id], share: shareOf(a), pct: sharePc(shareOf(a)), days: a.spend_days.slice(-14), rule: a.private ? 'Private companies only' : 'May use every company', month: whole(a.spend_month) + ' this month', top: a.models.slice(0, 3).map((m) => [m.model, money(m.spend)]), home: over(a) ? 'budgets' : hot(a) ? 'need' : !a.calls ? 'keys' : i % 2 ? 'keys' : 'brain' }));
  const tags = orbApps.map((a) => ({ name: a.name, sub: a.sub, pick: open(a.id) }));
  const cards = apps.map((a) => ({ name: nameOf(a.id), lg: LG(a.id), pick: open(a.id), sq: sq(a), line: a.calls ? num(a.calls) + ' · ' + money(a.spend) : 'No calls', sub: hot(a) ? cap1(trouble(a)) : a.calls ? pct(err(a)) + ' errors' : a.last_call || a.key === 'removed' ? cap1(idle(a)) : 'Key never used', subCls: hot(a) ? 'amber' : 'dim' }));
  /* every platform's spend, in the ring's colours */
  const topShare = Math.max(...apps.map((a) => a.spend_month), 1e-9);
  const split = [...apps].sort((x, y) => y.spend - x.spend || y.spend_month - x.spend_month || y.calls - x.calls).slice(0, 9).map((a) => ({ name: nameOf(a.id), lg: LG(a.id), pick: open(a.id), spend: spent(a.spend), second: monthly ? num(a.calls) : whole(a.spend_month), fill: `width:${(a.spend_month / topShare * 100).toFixed(1)}%;background:${tint[a.id]};box-shadow:0 0 10px ${tint[a.id]}` }));
  const kpis = [{ v: T.p50_ms == null ? '–' : secs(T.p50_ms), l: 'typical answer time' }, { v: T.p95_ms == null ? '–' : secs(T.p95_ms), l: 'slowest 1 in 20' }, { v: T.per_call == null ? '–' : small(T.per_call), l: 'average cost of a call' },
    { v: mill(T.tokens), l: 'tokens ' + SPAN }, { v: num(d.models.filter((m) => m.calls).length), l: 'models used ' + SPAN }, { v: T.calls ? pct(T.failed / T.calls) : '–', l: 'calls that failed ' + SPAN }];
  const dayTotals = apps.length ? apps[0].spend_days.map((_, i) => apps.reduce((s, a) => s + a.spend_days[i], 0)) : [0];
  const all = { month: whole(T.spend_month), label: `Spend by all platforms for each day of ${month} so far`, chart: { points: dayTotals, colour: '#7C93FF' } };

  /* every platform side by side, then the entries that don't work */
  const side = apps.map((a) => ({ name: nameOf(a.id), lg: LG(a.id), pick: open(a.id), sq: sq(a), key: a.key === 'active' ? 'Active' : 'No key now', kInk: a.key === 'active' ? 'inherit' : 'var(--ink3)',
    calls: num(a.calls), tokens: mill(a.tokens_in + a.tokens_out), spend: spent(a.spend), month: whole(a.spend_month), mInk: over(a) ? 'var(--warn)' : 'inherit',
    trend: a.trend == null ? '–' : (a.trend < 0 ? '−' : '+') + Math.abs(Math.round(a.trend * 100)) + '%', err: a.calls ? pct(err(a)) : '–', eInk: bad(a) ? 'var(--warn)' : 'inherit',
    p50: a.p50_ms == null ? '–' : secs(a.p50_ms), p95: a.p95_ms == null ? '–' : secs(a.p95_ms), q: a.quality == null ? 'Unknown' : pc(a.quality), cpc: small(a.cost_per_correct) }));
  d.keys.skipped.filter((e) => !(e.app && apps.some((a) => a.id === e.app && a.key === 'active'))).forEach((e) => side.push({ name: e.app ? nameOf(e.app) : 'Entry ' + e.entry, lg: e.app ? LG(e.app) : NOLOGO, key: 'Not working', kInk: 'var(--warn)', pick: go.keys, sq: 'sq w', calls: '0', tokens: '0', spend: '$0', month: '$0', mInk: 'inherit', trend: '–', err: '–', eInk: 'inherit', p50: '–', p95: '–', q: '–', cpc: '–' }));

  /* savings */
  const why = (f, i) => { const n = nameOf(f.app), fam = familyName(f.family).toLowerCase(), same = `Not proven worse means both clear the ${set.bar} bar and their likely ranges overlap. That doesn’t prove they are equal. ` + (f.real ? '' : 'Some of these grades are the brain’s own tests, so try it on real work first. ');
    if (f.pinned) return same + `${n} names ${f.model} itself, so nothing else is tried. To act on it, have it stop naming a model.`;
    if (f.suggested_tier === f.asked_tier) return same + 'The gateway is set to a fixed order. To act on it, set AJ_LLM_SELECTION to routed.';
    return (i ? `${n} asks for the ${f.asked_tier} tier, so the cheaper ${f.suggested_tier} model is never considered. ` : same) + `To act on it, have ${n} ask for the ${f.suggested_tier} tier for ${fam}. Move a few first: these grades may come from easier calls.`; };
  const findings = d.findings.map((f, i) => ({ lg: LG(f.app), app: f.app, title: `${nameOf(f.app)}’s ${familyName(f.family).toLowerCase()} calls${d.findings.some((g) => g !== f && g.app === f.app && g.family === f.family) ? ' on ' + unbroken(f.model) : ''} would cost ${pc(f.less)} less on ${unbroken(f.suggested)}, which isn’t proven worse.`, save: whole(f.saving), why: why(f, i),
    rows: f.rows.map((r) => ({ id: r.model, ai: AI(r.model), role: r.role, lb: range(r), graded: marks(r), cpc: small(r.cost_per_correct_usd), p95: secs(r.latency_p95_ms), cost: r.cost < 1 ? money(r.cost) : '$' + num(r.cost) })) }));
  const STAKES = 'High-stakes work moves only to a model that people have marked right at least 95% of the time, over 500 answers.';
  const notWhy = (r) => ({
    personal_data: `${r.other} is cheaper and not proven worse, but ${provider(r.other_provider)} isn’t approved for personal data.`,
    current_unproven: r.restricted ? STAKES : r.graded < d.settings.min_samples ? `Can’t say yet: ${r.model}, used now, has ${num(r.graded)} of the ${set.samples} graded answers needed.` : `Can’t compare: ${r.model}, used now, doesn’t clear the ${set.bar} bar itself or its grades are too old.`,
    learning: r.restricted ? STAKES : r.stale ? `Can’t say yet: the grades for ${r.other} are too old to count.` : `Can’t say yet: ${r.other} has ${num(r.graded)} of the ${set.samples} graded answers needed.`,
    below_bar: `${r.other} is cheaper, but it doesn’t clear the ${set.bar} bar.`, lower_quality: `${r.other} is cheaper and clears the bar, but it is measurably worse than ${r.model}.`,
    no_key: `${r.other} is cheaper and not proven worse, but there is no ${provider(r.other_provider)} key.`, routing_already_prefers: `Nothing to do: routing already prefers ${r.other} for new calls.`,
    worse_value: `${r.other} is cheaper and clears the bar, but it is slower or less often right, so ${r.model} is better value.` }[r.reason] || '');
  const nots = d.not_suggested.map((r) => ({ lg: LG(r.app), app: r.app, t: `${nameOf(r.app)}’s ${familyName(r.family).toLowerCase()}.`, d: notWhy(r) }));
  const step = (s) => {
    const n = nameOf(s.app), fam = s.family && familyName(s.family).toLowerCase(), perDay = (c) => num(Math.max(1, c * d.month.to_full_month / d.month.days));
    if (s.kind === 'move') { const share = s.cost_after / s.cost_now, half = share >= .45 && share <= .55, quick = s.p95_now && s.p95_after < s.p95_now / 2;
      return { t: s.pinned ? `Stop ${n} forcing one model` : s.suggested_tier !== s.asked_tier ? `Move ${n}’s ${fam} to the ${s.suggested_tier} tier` : `Move ${n}’s ${fam} to ${s.suggested}`,
        d: (s.pinned ? `It names ${s.model} for ${fam}. ` : '') + `${s.suggested} clears the same ${half && !quick ? '' : set.bar + ' '}bar ${quick ? 'and answers in less than half the time' : half ? 'at half the price' : `for ${pc(share)} of the cost`}.` + (s.real ? '' : ' Some grades are the brain’s own tests, so test it on real work first.'), v: '−' + whole(s.saving) }; }
    if (s.kind === 'stop_forcing') return { t: `Stop ${n} forcing one model`, d: `It names ${s.model} on ${perDay(s.calls)} calls a day, so cheaper models are never tried. Saving unknown until ${set.samples} answers are graded.`, v: 'Unknown' };
    if (s.kind === 'drop_tools') return { t: `Stop sending ${s.unused} of ${n}’s ${s.different} tools`, d: `No model used ${s.unused === 1 ? 'it' : 'them'} once on ${count(s.calls, 'call')} in 30 days. Without ${s.unused === 1 ? 'it' : 'them'}, each call is about ${num(s.tokens)} tokens lighter.`, v: 'Faster' };
    return { t: `Give ${n} a budget`, d: (d.plan.steps.filter((x) => x.kind === 'set_budget').length === 1 ? 'It is the only busy platform without one.' : 'It has none.') + ' This saves nothing by itself, but you’d be alerted.', v: 'Control' };
  };
  const moves = d.plan.steps.filter((s) => s.kind === 'move').length;
  const plan = { now: whole(d.plan.month_now), after: whole(d.plan.month_after), save: whole(d.plan.saving), pct: d.plan.month_now ? pc(d.plan.saving / d.plan.month_now) : '0%', steps: d.plan.steps.map((s, i) => ({ n: String(i + 1), lg: LG(s.app), ...step(s) })).slice(0, all4 ? 99 : 4),
    short: moves ? `Could save about ${whole(d.plan.saving)} a month with ${inWords(moves)} change${moves === 1 ? '' : 's'}. A forecast, ${d.plan.saving_real >= d.plan.saving - .005 ? 'from real grades' : d.plan.saving_real > 0 ? 'partly from the brain’s own tests' : 'resting on the brain’s own tests'}.` : 'Nothing to suggest yet. It needs graded answers to compare models.' };

  /* the opened platform */
  const a = apps.find((x) => x.id === ui.app) || apps[0];
  const p = !a ? {} : (() => {
    const o = over(a), e = bad(a), answered = a.calls - a.failed - a.stopped, tip = findings.find((f) => f.app === a.id), not = nots.find((n) => n.app === a.id);
    return { name: nameOf(a.id), lg: LG(a.id), lgR: isBare(a.id) ? '0' : '9px', sq: sq(a), spend: spent(a.spend), second: monthly ? money(a.spend_month / d.month.day) : whole(a.spend_month), secondL: monthly ? 'a day, on average' : 'this month',
      trend: a.trend == null ? '' : `${a.trend < 0 ? 'Down' : 'Up'} ${Math.abs(Math.round(a.trend * 100))}% on last month`, trendCls: o ? 'amber' : 'mid', spendPanel: 'panel' + (o ? ' warm' : ''), outPanel: 'panel' + (e ? ' warm' : ''),
      tin: mill(a.tokens_in), tout: mill(a.tokens_out), note: a.note, hasNote: !!a.note, last: when(a.last_call).replace('Today ', ''), busy: a.calls > 0, none: !a.models.length, noModels: a.last_call ? `None ${SPAN}.` : 'None yet. This key has never made a call.',
      from: '1 ' + shortMonth, to: d.month.day + ' ' + shortMonth, chartLabel: `Spend for each day of ${month} so far`, chart: { points: a.spend_days, colour: o ? (light ? '#D98A12' : '#FFC46B') : '#7C93FF' },
      budgetLine: a.budget ? (o ? `${whole(a.spend_month - a.budget)} over its ${whole(a.budget)} budget, ${daysLeft}.` : `${whole(a.budget - a.spend_month)} left of ${whole(a.budget)}.`) : 'No budget set.', budgetCls: o ? 'amber' : 'mid',
      line: a.key === 'removed' ? 'This platform’s key is no longer in the list, so it can’t call.' : !a.last_call ? 'The key works, but nothing has called with it yet.' : [o && 'Over budget. Calls are still being answered.', e && `More errors than usual, mostly ${mostly(Object.keys(a.errors_today)[0])}.`].filter(Boolean).join(' ') || (a.calls ? 'Working normally.' : `No calls ${YET}.`), lineCls: hot(a) ? 'amber' : 'mid',
      tasks: Object.entries(a.families).slice(0, 5).map(([k, n]) => ({ name: familyName(k), n: num(n), fill: meter(n / a.calls).fill })),
      models: a.models.map((m) => ({ id: m.model, ai: AI(m.model), text: count(m.calls, 'call') + ', ' + money(m.spend), ...meter(m.calls / a.calls) })),
      stats: a.calls ? [{ v: num(a.calls), l: 'calls ' + SPAN, c: 'inherit' }, { v: pct(err(a)), l: 'errors', c: e ? 'var(--warn)' : 'inherit' }, { v: secs(a.p50_ms), l: 'p50 latency', c: 'inherit' }, { v: secs(a.p95_ms), l: 'p95 latency', c: 'inherit' }, { v: a.quality == null ? 'Unknown' : pc(a.quality), l: 'right answers', c: 'inherit' }, { v: small(a.cost_per_correct), l: 'per right answer', c: 'inherit' }]
        : [{ v: '0', l: 'calls ' + SPAN, c: 'inherit' }, { v: 'Unknown', l: 'errors and latency', c: 'inherit' }],
      out: [{ l: 'Answered first time', v: num(answered - a.fallback), sq: 'sq' }, { l: 'Answered by a fallback', v: num(a.fallback), sq: 'sq' }, ...Object.entries(a.errors).map(([k, n]) => ({ l: 'Failed: ' + ended(k), v: num(n), sq: e ? 'sq w' : 'sq o' })), ...Object.entries(a.failed_tries).map(([k, n]) => ({ l: 'Single try failed: ' + ended(k), v: num(n), sq: 'sq o' })), ...(a.stopped ? [{ l: 'Stopped by the platform', v: num(a.stopped), sq: 'sq o' }] : [])],
      tools: !a.tools ? [{ l: 'Tools sent with each call', v: 'None' }] : [{ l: 'Tools sent with each call', v: String(Math.round(a.tools.per_call)) }, { l: 'Tokens they add to each call', v: num(a.tools.tokens_per_call) }, { l: 'Never used in 30 days', v: `${a.tools.unused.length} of ${a.tools.different}` }],
      own: a.own_p50_ms == null ? [] : [{ l: 'Delay added by AJ-LLM', v: tiny(a.own_p50_ms) }, { l: 'Slowest 1 in 20', v: tiny(a.own_p95_ms) }],
      dropTools: !!(a.tools && a.tools.unused.length), dropText: a.tools && a.tools.unused.length ? `${nameOf(a.id)} can stop sending: ${a.tools.unused.slice(0, 6).join(', ')}${a.tools.unused.length > 6 ? ` and ${count(a.tools.unused.length - 6, 'other')}` : ''}.` + (a.tools.unused_usd >= 1 ? ` They cost up to ${whole(a.tools.unused_usd)} in 30 days.` : '') : '',
      toolPanel: 'panel' + (a.tools && a.tools.unused.length ? ' warm' : ''),
      tip: tip ? tip.title : not ? not.t.replace(/\.$/, ': ') + not.d.charAt(0).toLowerCase() + not.d.slice(1) : 'Nothing to change. No cheaper model is proven for its work.' };
  })();

  /* the call log: one line for each call. ui.calls is null until it arrives */
  const HOW = { pinned: 'named by the platform', only_choice: 'the only model it allowed', backup: 'backup, the first choices failed', ordered: 'fixed order', proven: 'best on evidence', untested: 'cheapest untested', explore: 'trying it out', compare: 'comparing models', stronger_tier: 'stronger backup', escalated: 'stronger, after a weak answer', proven_poor: 'last resort', resting: 'last resort' };
  const logged = ui.calls && ui.calls.rows, log = (logged || []).map((c) => ({ day: today(c.at) ? 'Today' : dayMonth(c.at), time: clock(c.at) + ':' + p2(c.at % 60), lg: LG(c.app), app: nameOf(c.app),
    what: c.purpose ? plain(c.purpose) : familyName(c.family), kind: c.purpose ? familyName(c.family) : c.purpose === undefined ? 'purpose not recorded' : 'no purpose given',
    model: c.model || 'None', ai: AI(c.model), tried: failedTries(c).length ? (c.ok ? 'Tried first: ' : 'Tried: ') + failedTries(c).join('; ') : '', how: [c.provider && provider(c.provider) + (accountOf(c) ? ' account ' + accountOf(c) : ''), HOW[c.selection]].filter(Boolean).join(', '), tin: num(c.tokens_in), tout: num(c.tokens_out), cost: c.cost_usd == null ? (c.ok ? 'Unknown' : '–') : small(c.cost_usd), took: secs(c.latency_ms),
    sq: c.ok ? 'sq' : c.error === 'stopped' ? 'sq o' : 'sq w', result: c.ok ? (c.fallback ? 'Answered by a fallback' : 'Answered') : c.error === 'stopped' ? 'Stopped by the platform' : cap1(ended(c.error)), grade: c.correct == null ? '' : c.correct ? 'graded right' : 'graded wrong',
    from: c.source || c.client || (c.address ? 'No name given' : 'Not recorded'), where: [c.source && c.client, c.address].filter(Boolean).join(', ') }));

  const one = view === 'calls' && apps.some((x) => x.id === ui.app), keptDays = ui.calls ? ui.calls.days : 30, C = ui.calls, F = ui.filters;
  const matched = C && C.matched != null ? C.matched : log.length, filtered = !!(F.q || F.model || F.result || F.min_cost);
  const record = { latest: log.slice(0, view === 'platforms' ? 14 : 6), rows: log, none: !!logged && !log.length, noneText: filtered ? 'No calls match. Try fewer filters.' : view === 'calls' ? `No calls ${YET}.` : 'No calls kept yet.', waiting: !logged, title: one ? nameOf(ui.app) : 'All platforms', lg: one ? LG(ui.app) : HIDE, one,
    shown: C && C.matched != null ? `${count(matched, 'call')} ${SPAN}${filtered ? ' that match' + (matched === 1 ? 'es' : '') : ''}, ${spent(C.cost)}` + (matched > log.length ? `. Showing the newest ${num(log.length)}` : '') : '', more: matched > log.length && log.length < 1000, showMore: ui.moreCalls,
    table: 't stack tight log' + (one ? ' one' : ''), openLog: a ? () => ui.go('calls', a.id) : go.compare, openAll: () => ui.go('calls', ''), openApp: one ? open(ui.app) : go.platforms,
    download: ui.download, saveText: ui.saving || 'Download for Excel', some: matched > 0, filtered, clear: () => ui.setFilters({ q: '', model: '', result: '', min_cost: '' }), q: F.q, model: F.model, result: F.result, min_cost: F.min_cost, app: one ? ui.app : '',
    setQ: (v) => ui.setFilters({ q: v }), setModel: (v) => ui.setFilters({ model: v }), setResult: (v) => ui.setFilters({ result: v }), setCost: (v) => ui.setFilters({ min_cost: v }), setApp: (v) => ui.go('calls', v),
    apps: [{ v: '', t: 'Every platform' }, ...apps.map((x) => ({ v: x.id, t: nameOf(x.id) }))], models: [{ v: '', t: 'Every model' }, ...[...new Set([F.model, ...d.models.filter((m) => m.calls).map((m) => m.model)])].filter(Boolean).map((m) => ({ v: m, t: m }))],
    results: [{ v: '', t: 'Any result' }, { v: 'answered', t: 'Answered' }, { v: 'failed', t: 'Not answered' }], costs: [{ v: '', t: 'Any cost' }, ...['0.01', '0.05', '0.25', '1'].map((v) => ({ v, t: `$${v} or more` }))] };

  /* every model */
  const ms = d.models, calls = ms.reduce((s, m) => s + m.calls, 0), spend = ms.reduce((s, m) => s + m.spend, 0), part = (n, of) => of ? n / of : 0;
  const models = ms.map((m) => ({ id: m.model, ai: AI(m.model), lg: m.calls ? LG(m.used_most_by) : HIDE, who: m.calls ? 'Used most by ' + nameOf(m.used_most_by) : 'Not used ' + SPAN, cs: pc(part(m.calls, calls)), cf: meter(part(m.calls, calls)).fill, ss: pc(part(m.spend, spend)), sf: meter(part(m.spend, spend), part(m.spend, spend) > 1.5 * part(m.calls, calls)).fill,
    spend: spent(m.spend), each: m.per_call == null ? '–' : small(m.per_call), p95: m.p95_ms == null ? '–' : secs(m.p95_ms), q: m.quality == null ? 'Unknown' : pc(m.quality) }));
  const used = ms.filter((m) => m.calls), inUse = used.length, dear = [...used].sort((x, y) => y.spend - x.spend)[0], each = used.filter((m) => m.per_call != null).sort((x, y) => y.per_call - x.per_call)[0], first = used[0];
  const tops = !first ? [{ l: 'Used the most', id: 'None yet', ai: HIDE, d: `No calls ${YET}.` }] : [{ l: 'Used the most', id: first.model, ai: AI(first.model), d: `${count(first.calls, 'call')} ${SPAN}, ${pc(part(first.calls, calls))} of them` }, { l: 'Costs the most', id: dear.model, ai: AI(dear.model), d: `${whole(dear.spend)} ${SPAN}, ${pc(part(dear.spend, spend))} of spend` },
    ...(each ? [{ l: 'Dearest per call', id: each.model, ai: AI(each.model), d: `${small(each.per_call)} a call` + (each !== first && first.per_call ? `, ${(each.per_call / first.per_call).toFixed(each.per_call / first.per_call < 3 ? 1 : 0)} times the most used` : '') }] : [])];

  /* forced or chosen */
  const H = d.how, sum = H.chosen + H.trying + H.forced, C3 = ['var(--grad)', '#3BC9DB', 'var(--amb)'], seg = (n, c) => `width:${(part(n, sum) * 100).toFixed(1)}%;background:${c}`, dot = (c) => 'width:12px;height:12px;border-radius:3px;background:' + c;
  const forcers = [...new Set(H.forced_by.map((f) => f.app))];
  const how = { label: `${pc(part(H.chosen, sum))} chosen, ${pc(part(H.trying, sum))} trying an untested model, ${pc(part(H.forced, sum))} forced`, a: seg(H.chosen, C3[0]), b: seg(H.trying, C3[1]), c: seg(H.forced, C3[2]), keys: [
    { v: pc(part(H.chosen, sum)), dot: dot(C3[0]), lg: HIDE, t: 'Chosen on evidence', d: 'Quality must pass, then the best value wins.' }, { v: pc(part(H.trying, sum)), dot: dot(C3[1]), lg: HIDE, t: 'Trying an untested model', d: 'How the brain keeps learning.' },
    { v: pc(part(H.forced, sum)), dot: dot(C3[2]), lg: forcers[0] ? LG(forcers[0]) : HIDE, t: H.fixed_order ? 'Forced by a setting' : 'Forced by the platform', d: H.fixed_order ? 'The gateway is set to a fixed order (AJ_LLM_SELECTION).' : !forcers.length ? 'No platform names its own model.' : H.forced_by.some((f) => f.how !== 'pinned') ? `${nameOf(forcers[0])}${forcers.length > 1 ? ' and ' + count(forcers.length - 1, 'other') : ''} left the brain only one model to use.` : forcers.length === 1 ? nameOf(forcers[0]) + ' names its own model.' : `${nameOf(forcers[0])} and ${count(forcers.length - 1, 'other')} name their own model.` }] };
  const decide = { best_value: ['Best value wins', 'The bill, the risk of a wrong answer and the wait are added up. The lowest total wins.'], cost_efficient: ['Cost decides', 'Lowest cost per right answer wins. If two tie, the faster one wins.'], quality_first: ['Quality decides', 'The most accurate wins, then the lowest cost.'], balanced: ['A balance decides', 'Quality, cost and speed are weighed together.'], latency_sensitive: ['Speed decides', 'The fastest that passes wins.'] }[d.settings.strategy];
  const steps = [['Read the call', 'What kind of task is it, and does it need a fast, standard or smart model?'], ['Rule out', 'No key, no credit, over its limit, too long, or not approved for personal data.'], ['Quality must pass', `Proven at least ${set.bar} right, on ${set.samples} or more graded answers, and reliable.`], decide, ['Have a backup', 'If it fails, try the next model, then a stronger one.']].map(([t, x], i) => ({ n: String(i + 1), t, d: x }));
  const D = d.decision;
  const RULED = { personal_data_not_approved: 'its provider isn’t approved for personal data', no_api_key: 'no key for its provider', spend_limit_reached: 'its provider is over the spend limit', context_limit: 'the call was too long for it', output_limit: 'the answer could be too long for it', provider_not_configured: 'its provider isn’t set up' };
  const best = D && D.models[0], cost = (m) => m && m.cost_per_correct_usd, passed = D ? D.models.filter((m) => m.why === 'proven') : [];
  const cheapest = cost(best) != null && passed.every((m) => cost(m) == null || cost(m) >= cost(best));
  const runnerUp = (m) => cost(best) == null || cost(m) == null ? 'Passes, but ranked lower' : cost(m) < cost(best) ? 'Passes, but ranked lower on the rule in step 4'
    : `Passes, but costs ${cost(m) < cost(best) * 1.1 ? 'slightly more' : 'more'}` + (m.latency_p95_ms > best.latency_p95_ms ? ' and is slower' : ' per right answer');
  const reason = (m) => { const [k, v, more] = m.why.split(':'); return {
    picked: ['sq', { proven: cheapest ? 'Picked: passes, and costs least per right answer' : 'Picked: passes, and best on the rule in step 4', explore: 'Picked: an unproven model, tried so the brain keeps learning', compare: 'Picked: its turn, while this platform compares models', untested: 'Picked: nothing is proven yet, so the cheapest goes first', only_choice: 'Picked: the only model this platform allowed', stronger_tier: 'Picked: a stronger model, after the others couldn’t answer', backup: 'Picked: the backup, after the first choices failed', escalated: 'Picked: a stronger model, after a weaker answer failed a check', proven_poor: 'Picked as a last resort: nothing better was available' }[v] || 'Picked'],
    proven: ['sq o', runnerUp(m)], untested: ['sq o', 'Not proven yet, so it waits behind proven models'], explore: ['sq o', 'Unproven: tried first, but it didn’t answer'], compare: ['sq o', 'Its turn in the comparison, but it didn’t answer'], proven_poor: ['sq w', 'Below the bar: last resort'], backup: ['sq o', 'Backup: used only if the first choices all fail'], stronger_tier: ['sq o', 'Backup only: a stronger' + (cost(m) > cost(best) ? ', dearer' : '') + ' tier'],
    weaker_tier: ['sq w', `Not considered: ${D.asked ? nameOf(D.app) + ' asked for' : 'this call needed'} ${D.tier}, not ${v}`], resting: ['sq w', 'Resting after failing three times in a row'], skipped: ['sq w', 'Ruled out: ' + (RULED[v] || (v === 'cooling_down' ? 'its provider is resting after ' + ended(more) : plain(v || '').toLowerCase()))] }[k] || ['sq o', plain(k)]; };
  /* one row for each reason; the rest are a tap away */
  const kinds = new Set(), firstOfEach = D ? D.models.filter((m) => { const k = m.why.split(':').slice(0, 2).join(':'); return !kinds.has(k) && kinds.add(k); }) : [];
  const whyRows = D ? (all4 ? D.models : firstOfEach).map((m) => { const [s, t] = reason(m); return { id: m.model, ai: AI(m.model), sq: s, t, lb: range(m), cpc: small(m.cost_per_correct_usd), p95: secs(m.latency_p95_ms) }; }) : [];
  const dec = D && { lg: LG(D.app), line: `${nameOf(D.app)}, ${familyName(D.family).toLowerCase()}, ${D.tier} tier, ${today(D.at) ? clock(D.at) : when(D.at) + '. The figures are as they stand now'}`, more: D.models.length > firstOfEach.length, moreText: all4 ? 'Show fewer' : 'Show all', flip: flipAll('choose') };

  /* the brain */
  const fams = d.families_by_use, fam = fams.includes(ui.family) ? ui.family : fams[0], rows = fam ? d.families[fam] : [];
  const NOTE = { proven: 'Proven', poor: 'Below the bar, last resort' };
  const board = rows.map((m, i) => ({ id: m.model, ai: AI(m.model), note: m.state === 'learning' ? (m.restricted ? 'High stakes, needs 500 marked answers' : m.stale ? 'Grades too old to count' : m.graded ? `Still learning, ${num(m.graded)} of ${set.samples}` : 'Not tested yet') : i === 0 && m.state === 'proven' ? 'Best value' : NOTE[m.state], noteCls: m.state === 'poor' ? 'amber' : i === 0 && m.state === 'proven' ? 'mid' : 'dim',
    lb: range(m), graded: marks(m), cpc: small(m.cost_per_correct_usd), p95: secs(m.latency_p95_ms), fail: m.failure_rate == null ? 'Unknown' : pct(m.failure_rate), pick: m.picked_share == null ? '–' : pc(m.picked_share), track: 'flex:0 1 116px;min-width:70px', fill: meter(m.accuracy_lower_bound, m.state === 'poor').fill + (m.state === 'learning' ? ';opacity:.45' : '') }));
  const seen = d.learned.months.filter((m) => m.cost_per_correct != null), ends = (m) => m ? monthOf(m.month).slice(0, 3) + ' ' + small(m.cost_per_correct) : '';
  const LEARNED = { proven: (e) => `${e.model} ${e.family === 'code_review' ? 'reached' : 'passed'} ${set.samples} graded answers and ${e.best ? 'became best value' : (e.family === 'code_review' ? 'can now be compared' : `cleared the ${set.bar} bar`)}.`, poor: (e) => `${e.model} fell below the ${set.bar} bar and moved to last resort.`, best: (e) => `${e.model} overtook ${e.over} as the best value.` };
  const events = d.learned.events.slice(0, 5).map((e) => ({ d: dayMonth(e.at), t: familyName(e.family) + ': ' + LEARNED[e.kind](e) + (e.self_tests ? ` ${num(e.self_tests)} of ${num(e.graded)} were its own tests.` : '') }));
  const learn = { chart: { points: seen.length ? seen.map((m) => m.cost_per_correct) : [0], colour: light ? '#137A4C' : '#3ECF8E' }, label: seen.length ? `Cost per right answer, ${ends(seen[0])} to ${ends(seen[seen.length - 1])}` : 'Not enough graded answers yet', from: seen.length ? ends(seen[0]) : 'Not enough graded answers yet', to: seen.length > 1 ? ends(seen[seen.length - 1]) : '',
    items: events.length ? events : [{ d: '', t: 'Nothing yet. Changes appear here as answers are graded.' }] };
  /* on the home screen: the best model for each task once any is proven, and until then where the money goes */
  const best1 = fams.filter((f) => d.families[f][0] && d.families[f][0].state === 'proven').slice(0, 5).map((f) => ({ l: familyName(f), lAi: HIDE, r: d.families[f][0].model, ai: AI(d.families[f][0].model) }));
  const dearest = [...used].sort((x, y) => y.spend - x.spend).slice(0, 5).map((m) => ({ l: m.model, lAi: AI(m.model), r: `${spent(m.spend)}, ${pc(part(m.spend, spend))}`, ai: HIDE }));
  const value = best1.length ? { title: 'Best value by task', open: go.brain, rows: best1, none: false } : { title: 'Spend by model', open: go.models, rows: dearest, none: !dearest.length };
  const ownTests = Object.values(d.families).reduce((s, f) => s + f.reduce((q, m) => q + m.self_tests, 0), 0), gradedWord = 'graded answers' + (ownTests ? `, ${num(ownTests)} its own tests` : '');
  const graded = Object.values(d.families).reduce((s, f) => s + f.reduce((q, m) => q + m.graded, 0), 0);

  const B = d.brain, mind = [{ l: 'Questions it asked models today', v: num(B.tests_today) }, { l: 'Spent on that today', v: `${small(B.spend_today)} of ${small(B.cap)}` }, { l: 'Companies answering', v: B.checked ? `${B.answering} of ${B.checked}` : 'Not checked yet' }, { l: 'Last checked', v: B.last_check ? when(B.last_check) : 'Never' }, { l: 'Prices last read', v: B.prices_at ? when(B.prices_at) : 'Never' }];

  /* budgets */
  /* over budget first, then close to it, then the biggest spenders */
  const rank = (x) => over(x) ? 2 : x.spend_month >= .8 * x.budget ? 1 : 0, budgeted = apps.filter((x) => x.budget).sort((x, y) => rank(y) - rank(x) || y.spend_month - x.spend_month);
  const alerts = d.alerts.slice(0, 6).map((x) => { const app = x.kind === 'app', n = app ? nameOf(x.id) : provider(x.id), c = whole(x.cap); return { lg: app ? LG(x.id) : markCss(x.id), when: Number(x.date.slice(8)) + ' ' + shortMonth, t: x.level < 1 ? `${n} passed ${pc(x.level)} of its ${app ? 'budget' : 'limit'}.` : app ? `${n} went over its ${c} budget.` : `${n} reached its ${c} limit, so its calls stopped.` }; });
  const by = d.spend_by_month, most = Math.max(...by.map((m) => m.spend), 1e-9);

  /* the AI companies we hold a key for: failing ones first, then the ones that work */
  const DOWN = { quota: ['No credit, or its own limit reached', 'no credit or over limit', 'To do: top it up, or raise the limit, on its own site.'], auth: ['Key refused', 'key refused', 'To do: check the key, and the region it was made in.'], rate_limit: ['Too many calls', 'too many calls', 'It is tried again within the hour.'] };
  const down = (why) => DOWN[why] || ['Not answering', 'not answering', 'It is tried again within the hour.'];
  const ORDER = ['failing', 'limit', 'unchecked', 'working', 'no_models'], held = d.providers.filter((x) => x.key_configured).sort((x, y) => ORDER.indexOf(x.state) - ORDER.indexOf(y.state) || y.calls - x.calls || (x.id < y.id ? -1 : 1));
  const failing = held.filter((x) => x.state === 'failing'), works = held.filter((x) => x.state === 'working').length, asked = held.filter((x) => x.state !== 'no_models').length;
  const STATE = { working: ['sq', 'Working', ''], limit: ['sq w', 'Over the limit set here', 'To do: raise its limit, or wait for next month.'], unchecked: ['sq o', 'Not checked yet', 'It is checked every hour.'], no_models: ['sq o', 'Not used', 'We list none of its models, so no call goes to it.'] };
  const companies = held.map((x) => { const [dotCls, says, todo] = x.state === 'failing' ? ['sq w', down(x.why)[0], down(x.why)[2]] : STATE[x.state];
    return { name: provider(x.id), lg: markCss(x.id), nameCls: markUrl(x.id) ? 'marked' : '', sq: dotCls, says, todo, ink: x.state === 'failing' || x.state === 'limit' ? 'var(--warn)' : 'inherit', at: x.check ? when(x.check.at) : 'Never', reply: x.check && !x.check.error && x.check.latency_ms != null ? secs(x.check.latency_ms) : '–', calls: num(x.calls), err: x.calls ? pct(x.failed / x.calls) : '–', spend: spent(x.spend), may: x.personal_data_approved ? 'Yes' : 'No', code: x.code_approved ? 'Yes' : 'No' }; });
  const co = { list: companies, some: held.length > 0, none: !held.length, count: asked ? `${works} of ${asked} OK` : '', panel: 'panel coP', ink: failing.length ? 'var(--warn)' : 'var(--ink2)' };
  const noKey = d.providers.filter((x) => !x.key_configured).map((x) => provider(x.id)).sort((x, y) => x.localeCompare(y)); co.noKey = noKey.join(', '); co.hasNoKey = noKey.length > 0;
  const downNote = (n) => ({ company: true, lg: markCss(n.provider), t: provider(n.provider) + (n.kind === 'provider_quota' ? ' is out of credit' : n.kind === 'provider_auth' ? ' refused our key' : ' isn’t answering'), d: n.kind === 'provider_quota' ? 'Or it reached the limit on its own site. Its calls go to other companies.' : n.kind === 'provider_auth' ? 'Check the key and its region. Its calls go to other companies.' : 'Its calls go to other companies. It is tried again within the hour.', a: 'Open companies', go: go.companies });
  const allDown = (list) => { const by = {}; for (const n of list) (by[down(n.why)[1]] = by[down(n.why)[1]] || []).push(provider(n.provider));
    return { company: true, lg: HIDE, t: `${cap1(inWords(list.length))} AI companies aren’t working`, d: Object.entries(by).map(([why, names]) => `${names.length > 1 ? names.slice(0, -1).join(', ') + ' and ' + names[names.length - 1] : names[0]}: ${why}.`).join(' ') + ' Other companies answer instead.', a: 'Open companies', go: go.companies }; };

  /* what each company says about our account. A figure it doesn't give says why, and is never shown as zero */
  const cash = (f, v = f.amount) => (v < 0 ? '−' : '') + (f.currency === 'USD' ? money(Math.abs(v)) : f.currency + ' ' + money(Math.abs(v)).replace('$', ''));
  const NOT = { not_shared: 'Not available', needs_key: 'Needs a key', refused: 'Key refused', failed: 'Couldn’t read', waiting: 'Not read yet', none: 'None found' };
  const EVERY = { month: 'a month', week: 'a week', day: 'a day' };
  const fact = (l, f, about) => { const known = f.state === 'known', low = known && (f.left != null ? f.left <= f.amount * .1 : l === 'Balance left' && f.amount <= 0);
    return { l, v: known ? cash(f) : NOT[f.state], cls: known ? 'mono' : 'dim', ink: low ? 'var(--warn)' : known ? 'inherit' : 'var(--ink3)', sub: known ? [about(f), f.error && 'not refreshed since ' + when(f.at).replace('Today ', '')].filter(Boolean).join(', ') : '' }; };
  const whose = (f) => ({ key: 'this key', seen: 'all this key can see' })[f.of] || 'whole account';
  const balances = d.providers.filter((x) => x.account).sort((x, y) => y.spend_month - x.spend_month || (x.id < y.id ? -1 : 1)).flatMap((x) => [[x.account, ''], ...(x.account.second ? [[x.account.second, ', second account']] : [])].map(([own, which]) => ({ name: provider(x.id) + which, lg: markCss(x.id), cells: [
    fact('Balance left', own.balance, (f) => (f.also || []).map((b) => 'and ' + cash(b)).join(' ')),
    fact('Limit', own.limit, (f) => [f.left != null && cash(f, f.left) + ' left', whose(f) + ', ' + (EVERY[f.every] || 'in total')].filter(Boolean).join(', ')),
    fact('Spent this month', own.spend, whose), { l: 'Through the Layer', v: which ? 'Counted above' : spent(x.spend_month), cls: which ? 'dim' : 'mono', ink: which ? 'var(--ink3)' : 'inherit', sub: '' }] })));
  const wanting = [...new Set(d.providers.flatMap((x) => [...Object.values(x.account || {}), ...Object.values((x.account || {}).second || {})]).filter((f) => f.state === 'needs_key').map((f) => f.key))];
  const balanceKeys = { some: wanting.length > 0, text: `To fill in “Needs a key”, add ${wanting.join(', ')} to the gateway’s settings. They only read these figures and are never used for a call.` };

  /* the full list on the Models page: what can be called now, and what only needs a key */
  const M = ui.shelf, sells = M && M.sellers ? Object.entries(M.sellers) : [], SF = ui.shelfFor, sold = (keep) => sells.filter(([, s]) => keep(s)).reduce((n, [, s]) => n + s.models, 0);
  const stateOf = Object.fromEntries(d.providers.map((x) => [x.id, x])), perM = (v) => v == null ? 'Unknown' : v === 0 ? 'Free' : '$' + v.toLocaleString('en-GB', { minimumFractionDigits: 2, maximumFractionDigits: v < .1 ? 3 : 2 });
  const sellerOf = (id) => (M && M.sellers && M.sellers[id] || {}).label || provider(id);
  const onSale = (m) => { const x = stateOf[m.provider] || {}; return !m.ready ? ['sq o', 'Needs a key'] : x.state === 'working' ? ['sq', 'Working'] : x.state === 'failing' ? ['sq w', { quota: 'No credit', auth: 'Key refused' }[x.why] || 'Not answering'] : x.state === 'limit' ? ['sq w', 'Over its limit'] : ['sq o', 'Not checked yet']; };
  const market = { rows: ((M && M.models) || []).map((m) => { const [s, says] = onSale(m); return { id: m.model, ai: markCss(makerOf(m.model)), by: sellerOf(m.provider), pin: perM(m.input_per_m), pout: perM(m.output_per_m), ctx: m.context ? mill(m.context) : 'Unknown', priv: m.private ? 'Private' : 'Not private', sq: s, says, pick: !m.tier ? 'No, by name' : m.ready ? 'Yes, ' + m.tier : 'Once it has a key' }; }),
    counts: sells.length ? [[sold((s) => s.state === 'ready'), 'connected now'], [(M.sellers.openrouter || { models: 0 }).models, 'through OpenRouter'], [M.picked, 'the brain can pick itself'], [sold((s) => s.state !== 'ready'), 'more with a key']].map(([n, l]) => ({ v: num(n), l })) : [],
    counted: sells.length > 0, live: M && M.sellers && M.sellers.openrouter ? M.sellers.openrouter.live ? 'OpenRouter’s list was read from OpenRouter itself.' : 'OpenRouter’s own list couldn’t be read, so this shows only the ones we keep on file.' : '',
    shown: M && M.models ? count(M.total, 'model') + (M.total > M.models.length ? `, showing ${num(M.models.length)}` : '') : '', none: !!(M && M.models && !M.models.length), waiting: !M, failed: !!(M && M.failed), more: !!(M && M.models && M.total > M.models.length && M.models.length < 2000), showMore: ui.moreShelf,
    q: SF.q, provider: SF.provider, status: SF.status, private: SF.private, sort: SF.sort, setQ: (v) => ui.setShelf({ q: v }), setProvider: (v) => ui.setShelf({ provider: v }), setStatus: (v) => ui.setShelf({ status: v }), setPrivate: (v) => ui.setShelf({ private: v }), setSort: (v) => ui.setShelf({ sort: v }),
    filtered: !!(SF.q || SF.provider || SF.status || SF.private), clear: () => ui.setShelf({ q: '', provider: '', status: '', private: '' }),
    providers: [{ v: '', t: 'Every company' }, ...sells.sort(([a, x], [b, y]) => (y.state === 'ready') - (x.state === 'ready') || (b === 'openrouter') - (a === 'openrouter') || y.models - x.models).map(([v, s]) => ({ v, t: `${sellerOf(v)} (${num(s.models)})` }))],
    statuses: [{ v: '', t: 'Any' }, { v: 'ready', t: 'Connected' }, { v: 'picked', t: 'The brain picks it' }, { v: 'no_key', t: 'Needs a key' }], privates: [{ v: '', t: 'Any' }, { v: 'true', t: 'Private only' }], sorts: [{ v: '', t: 'Connected first' }, { v: 'price', t: 'Cheapest first' }, { v: 'name', t: 'Name' }] };

  /* what needs a look */
  const LOOK = {
    over_budget: (n) => ({ lg: LG(n.app), t: nameOf(n.app) + ' is over budget', d: `${whole(n.spend)} of ${whole(n.cap)}, ${daysLeft}.`, a: 'Open ' + nameOf(n.app), go: open(n.app) }),
    daily_spend: (n) => ({ lg: LG(n.app), t: nameOf(n.app) + ' passed its daily spend alert', d: `${money(n.spend)} today, past its ${whole(n.cap)} daily alert. Calls are still being answered.`, a: 'Open ' + nameOf(n.app), go: open(n.app) }),
    errors: (n) => ({ lg: LG(n.app), t: nameOf(n.app) + ' has more errors', d: `${pct(n.share)} today. Mostly ${mostly(n.mostly)}.`, a: 'Open ' + nameOf(n.app), go: open(n.app) }),
    skipped_key: (n) => ({ lg: n.app ? LG(n.app) : NOLOGO, t: 'One key entry was skipped', d: `${n.app || 'Entry ' + n.entry}: ${/^key shorter/.test(n.why) ? 'key too short' : n.why}.`, a: 'Open keys', go: go.keys }),
    provider_quota: downNote, provider_auth: downNote, provider_down: downNote,
    provider_limit: (n) => ({ lg: markCss(n.provider), t: provider(n.provider) + ' reached its limit', d: `Calls to it stopped at ${whole(n.cap)} this month.`, a: 'Open budgets', go: go.budgets }),
    storage_down: () => ({ lg: HIDE, t: 'The history store can’t be reached', d: 'These figures may be missing calls.', a: 'Open platforms', go: go.compare }),
    storage_memory: () => ({ lg: HIDE, t: 'History isn’t being kept', d: 'It is lost when the gateway restarts. Set AJ_LLM_STATE_REDIS_URL.', a: 'Open budgets', go: go.budgets }) };
  const isDown = (n) => LOOK[n.kind] === downNote, downs = d.attention.filter(isDown), needs = d.attention.filter((n) => !(downs.length > 1 && isDown(n) && n !== downs[0])).map((n) => downs.length > 1 && isDown(n) ? allDown(downs) : LOOK[n.kind](n)), N = needs.length, calm = !N;
  const silent = apps.filter((x) => x.error_share_today === 1 && Object.values(x.errors_today).reduce((s, n) => s + n, 0) >= 3), K = d.keys;
  const skips = K.skipped.map((e) => ({ lg: e.app ? LG(e.app) : NOLOGO, t: `Entry ${e.entry}` + (e.app ? ', ' + e.app : ''), d: (/^key shorter/.test(e.why) ? `The ${e.why.replace('shorter', 'is shorter')}, so this app can’t sign in.` : `Skipped: ${e.why}. This app can’t sign in.`) + (K.active > 1 ? ` The other ${inWords(K.active)} keep working.` : '') + (e.failed_sign_ins ? ` It has tried ${count(e.failed_sign_ins, 'time')} in 7 days.` : '') }));
  const keyRows = apps.filter((x) => x.key === 'active').map((x) => ({ name: nameOf(x.id), lg: LG(x.id), id: x.note || x.id, sq: 'sq', state: 'Active', last: when(x.last_call), calls: num(x.calls), failed: num(x.failed_sign_ins) }));

  const full = d.plan.month_now, SUB = {
    calls: ['Every call', `One line for each call: when, what for, which model, what it cost and where it came from. Kept for ${keptDays} days. Never what was asked or answered.`, one ? headline(a.calls, a.spend, a.spend_month) : headline(T.calls, T.spend, T.spend_month)],
    companies: ['AI companies', 'The companies we hold a key for, and whether each one is answering. Each is checked every hour. When one fails, its calls go to another allowed company.', [[asked ? `${works} of ${asked}` : '0', 'working'], [String(failing.length), 'not working'], [money(T.spend), 'spent ' + SPAN]]],
    models: ['Models', 'Which ones you use most, and which ones cost the most.', [...headline(T.calls, T.spend, T.spend_month), [String(inUse), 'models used ' + SPAN]]],
    choose: ['The brain', 'How it decides which model answers each call.', [[set.bar, 'right answers needed to pass'], [num(graded), gradedWord]]],
    compare: ['Compare platforms', 'Side by side, busiest first. Choose one to open it.', headline(T.calls, T.spend, T.spend_month)],
    brain: ['The brain', 'Which model gives right answers for each kind of task, and what a right answer costs.', [[num(graded), gradedWord], [pc(d.settings.explore_rate), 'of calls try an untested model']]],
    efficiency: ['Savings', 'Where a cheaper model isn’t proven worse. These are forecasts, and nothing here changes routing.', [[whole(d.findings.reduce((s, f) => s + f.saving, 0)), 'might have been saved this month'], [String(findings.length), findings.length === 1 ? 'finding with enough evidence' : 'findings with enough evidence']]],
    keys: ['Keys', 'Who can call the gateway, and who tried and couldn’t.', [[num(K.active), K.active === 1 ? 'active key' : 'active keys'], [num(K.skipped.length), K.skipped.length === 1 ? 'skipped entry' : 'skipped entries'], [num(K.failed_sign_ins), 'failed sign-ins, 7 days']]],
    budgets: ['Budgets', 'What each AI company says is left, and spend against every budget and limit you’ve set. The upright line is today.', [[whole(T.spend_month), 'spent this month'], [whole(full), `expected by ${d.month.days} ${month}`]]] };
  /* the news page. ui.news is null until it arrives */
  const N0 = ui.news, news = !N0 ? { waiting: !ui.newsFailed, failed: !!ui.newsFailed, ready: false } : (() => {
    const u = ui.newsUi, day = (iso) => { const [y, m, dd] = iso.split('-').map(Number); return dd + ' ' + MONTHS[m - 1].slice(0, 3) + (y > new Date(now * 1000).getUTCFullYear() ? ' ' + y : ''); };
    const cents = (v) => '$' + (v >= .1 || !v ? v.toFixed(2) : String(+v.toFixed(3))), both = (p) => cents(p[0]) + ', ' + cents(p[1]);
    const list = (xs) => xs.length < 2 ? xs.join('') : xs.slice(0, -1).join(', ') + ' and ' + xs[xs.length - 1];
    const trill = (n) => n >= 1e14 ? num(n / 1e12) + 'T' : n >= 1e12 ? (n / 1e12).toFixed(1) + 'T' : num(n / 1e9) + 'B', seen = (who, iso) => iso ? who + ', ' + day(iso) : who, W = N0.days;
    const tile = (mark, name) => mark ? { ai: markCss(mark), letter: '' } : { ai: 'background:var(--track);font:600 11px/18px Inter,sans-serif;text-align:center;color:var(--ink2)', letter: name.charAt(0) };   /* a letter where we have no logo */
    const nth = (n) => n + (n % 100 > 10 && n % 100 < 14 ? 'th' : ['th', 'st', 'nd', 'rd'][n % 10] || 'th');
    const CAN = { picks: 'The brain can pick it', ready: 'You can call it by name', limited: 'Access is limited by its maker', 'no key': 'Needs a key' };
    const fits = N0.items.filter((i) => (!u.kind || i.kind === u.kind) && (!u.company || i.company === u.company)), few = u.all ? fits : fits.slice(0, 6), days = [];
    for (const i of few) { const name = today(i.at) ? 'Today' : now - i.at < 172800 && dayMonth(i.at) === dayMonth(now - 86400) ? 'Yesterday' : dayMonth(i.at);
      if (!days.length || days[days.length - 1].name !== name) days.push({ name, items: [] });
      days[days.length - 1].items.push({ title: (i.kind === 'model' ? 'New model: ' : '') + i.title, url: i.url, lg: i.mark ? markCss(i.mark) : 'background:var(--track);font:600 13px/24px Inter,sans-serif;text-align:center', source: i.source, letter: i.mark ? '' : i.company.charAt(0), fresh: ui.unread(i) }); }
    const tab = (key, pairs) => pairs.map(([v, name]) => ({ name, on: u[key] === v, cls: u[key] === v ? 'on' : '', pick: () => ui.setNews({ [key]: v, all: false }) }));
    const least = (f) => (x, y) => (f(x) == null) - (f(y) == null) || f(x) - f(y), ORDER = { quality: least((m) => m.quality == null ? null : -m.quality), accounting: least((m) => m.accounting == null ? null : -m.accounting), votes: least((m) => m.votes == null ? null : -m.votes), price: least((m) => m.price[0] + m.price[1]), tokens: least((m) => m.tokens == null ? null : -m.tokens), first: least((m) => m.first_ms), newest: least((m) => -m.at) };
    const sorted = [...N0.compare].sort(ORDER[u.sort]), mineOut = N0.retiring.filter((r) => r.use || r.apps.length);
    return { waiting: false, failed: false, ready: true, shown: count(fits.length, 'story', 'stories') + ', newest first', kinds: tab('kind', [['', 'Everything'], ['model', 'New models'], ['news', 'Company news'], ['price', 'Price changes']]),
      company: u.company, setCompany: (v) => ui.setNews({ company: v, all: false }), companies: [{ v: '', t: 'Every company' }, ...[...new Set(N0.items.map((i) => i.company))].sort((x, y) => x.localeCompare(y)).map((c) => ({ v: c, t: c }))],
      days, none: !fits.length, more: fits.length > 6, moreText: u.all ? 'Show fewer' : `Show all ${fits.length}`, showMore: () => ui.setNews({ all: !u.all }),
      heads: { price: seen('OpenRouter', W.price), quality: seen('Artificial Analysis', W.quality), votes: seen('Arena', W.votes), tokens: seen('OpenRouter', W.tokens), first: seen('OpenRouter', W.first) }, links: N0.links, noModels: !sorted.length,
      accounting: u.sort === 'accounting', tests: N0.tests, jobs: N0.jobs.map((j) => ({ ...j, src: j.id === 'speech' ? 'See the ranking at Artificial Analysis' : j.day ? j.source + ', ' + day(j.day) : 'Not read yet', top: j.top.map((t) => ({ ...t, value: t.value == null ? '' : num(t.value), ...tile(t.mark, t.title) })) })),
      sites: N0.sites.map((s) => ({ name: s.name, what: s.what, url: s.url, leader: s.leader, ...tile(s.mark, s.leader), value: s.value == null ? '' : s.id === 'tokens' ? trill(s.value) : num(s.value), note: s.id === 'livebench' ? 'Link only: it doesn’t clearly say its figures may be reused' : s.leader ? { quality: 'Best of the models sold on OpenRouter', votes: 'Points on the text leaderboard', tokens: 'Tokens in a week', epoch: 'Epoch Capabilities Index' }[s.id] + ', ' + day(s.day) : 'Not read yet' })),
      sorts: tab('sort', [['quality', 'Best quality'], ['accounting', 'Best for accounting'], ['votes', 'Most votes'], ['price', 'Cheapest'], ['tokens', 'Most used'], ['first', 'Fastest'], ['newest', 'Newest']]),
      compare: (u.models ? sorted : sorted.slice(0, 10)).map((m) => ({ title: m.title, url: m.url, ...tile(m.mark, m.title), use: CAN[m.use], price: both(m.price), quality: m.quality == null ? '–' : String(m.quality), bar: `width:${m.quality || 0}%;background:var(--grad)`, accounting: m.accounting == null ? '–' : String(m.accounting), abar: `width:${m.accounting || 0}%;background:var(--grad)`, good: m.good ? nth(m.good.place) + ' in ' + list(m.good.areas) : '', votes: m.votes == null ? '–' : num(m.votes), tokens: m.tokens == null ? '–' : trill(m.tokens), first: m.first_ms ? secs(m.first_ms) : '–' })),
      moreModels: sorted.length > 10, moreModelsText: u.models ? 'Show fewer' : `Show all ${sorted.length}`, allModels: () => ui.setNews({ models: !u.models }),
      retiringCount: String(N0.retiring.length), mine: mineOut.length ? list(mineOut.slice(0, 3).map((r) => r.title)) + (mineOut.length > 3 ? ` and ${mineOut.length - 3} more` : '') + (mineOut.length === 1 ? ' is' : ' are') + ' in use here, so a replacement is needed.' : N0.retiring.length ? 'The brain doesn’t use any of them, so there is nothing for you to do.' : 'None are listed at the moment.', mineCls: mineOut.length ? 'amber' : 'mid',
      retiring: (u.retiring ? N0.retiring : N0.retiring.slice(0, 4)).map((r) => ({ title: r.title, url: r.url, ...tile(r.mark, r.title), day: r.day === new Date(now * 1000).toISOString().slice(0, 10) ? 'Today' : day(r.day) })), flipRetiring: () => ui.setNews({ retiring: !u.retiring }), retiringMore: N0.retiring.length > 4, retiringText: u.retiring ? 'Show fewer' : `Show all ${N0.retiring.length}` };
  })();
  const fresh = N0 ? N0.items.filter(ui.isUnread) : [], note = { show: ui.noteOpen && view !== 'news' && fresh.length > 0, title: count(fresh.length, 'new story', 'new stories'), text: fresh[0] ? fresh[0].title : '', open: () => ui.go('news'), close: ui.closeNote };
  const recent = N0 ? N0.items.filter((i) => i.kind === 'model' && now - i.at < 7 * 86400).length : 0;
  SUB.news = ['News', 'How the models compare, which is best for each job, and the latest news. Choose any story or figure to open the page it came from.', [[N0 ? String(ui.unreadThen) : '–', 'new since you last looked'], [N0 ? String(recent) : '–', 'new models in 7 days'], [N0 && N0.models_total ? num(N0.models_total) : '–', 'text models on sale at OpenRouter']]];
  const sb = SUB[view] || SUB.brain, isBrain = view === 'brain' || view === 'choose', is = {};
  ['platforms', 'live', 'platform', 'compare', 'calls', 'models', 'choose', 'brain', 'efficiency', 'keys', 'budgets', 'companies', 'news'].forEach((v) => { is[v] = v === view; });

  /* the health bar: one line for how things are, a light for each part, and the last 24 hours. While the gateway can't be reached
     only its own light says anything, because the rest would be old news */
  const LIGHT = { good: 'sq', warn: 'sq w', bad: 'sq b', none: 'sq o' }, RANK = ['none', 'good', 'warn', 'bad'], tally = (...ks) => d.attention.filter((n) => ks.includes(n.kind)).length;
  const spentUp = tally('over_budget'), capped = tally('provider_limit'), rushed = tally('daily_spend'), erring = apps.filter(bad).length;
  const parts = [
    ['Gateway', ui.stale ? 'bad' : 'good', ui.stale ? 'Can’t be reached' : 'Answering', go.platforms],
    ['AI companies', !asked || (!works && failing.length) ? 'bad' : failing.length || capped ? 'warn' : works ? 'good' : 'none', !asked ? 'No key set' : works || failing.length ? `${works} of ${asked} working` : 'Not checked yet', go.companies],
    ['Platforms', silent.length ? 'bad' : erring ? 'warn' : T.calls ? 'good' : 'none', silent.length ? count(silent.length, 'platform') + ' getting no answers' : erring ? count(erring, 'platform') + ' with more errors' : T.calls ? 'Getting answers' : 'No calls ' + YET, go.compare],
    ['Budgets', spentUp || capped || rushed ? 'warn' : 'good', spentUp || capped || rushed ? [spentUp && count(spentUp, 'platform') + ' over budget', capped && count(capped, 'AI company', 'AI companies') + ' at the limit', rushed && count(rushed, 'platform') + ' past a daily alert'].filter(Boolean).join(', ') : 'Nothing over', go.budgets],
    ['Keys', K.skipped.length ? 'warn' : 'good', K.skipped.length ? count(K.skipped.length, 'entry', 'entries') + ' skipped' : 'All in order', go.keys],
    ['History', tally('storage_down', 'storage_memory') ? 'warn' : 'good', tally('storage_down') ? 'Can’t be reached' : tally('storage_memory') ? 'Not being kept' : 'Being kept', go.compare],
  ].map(([name, level, says, pick], i) => { const l = ui.stale && i ? 'none' : level; return { name, level: l, sq: LIGHT[l], says: ui.stale && i ? 'Not known just now' : says, pick, cls: l === 'warn' || l === 'bad' ? l : '' }; });
  const worst = parts.reduce((w, x) => RANK.indexOf(x.level) > RANK.indexOf(w) ? x.level : w, 'none'), H24 = d.hours, sumOf = (k) => H24.reduce((n, h) => n + h[k], 0), answers = sumOf('answered'), fails = sumOf('failed');
  const health = { parts, cls: 'health ' + worst, sq: LIGHT[worst],
    text: ui.stale ? 'Can’t reach the gateway' : silent.length ? nameOf(silent[0].id) + ' isn’t getting answers' : !T.calls ? 'No calls ' + YET : calm ? 'All quiet' : 'All platforms answering',
    more: ui.stale ? 'trying again' : calm ? 'nothing needs you' : N === 1 && needs[0].company ? (failing.length === 1 ? provider(failing[0].id) + ' is down' : failing.length + ' AI companies down') : count(N, 'thing needs a look', 'things need a look'), moreCls: calm && !ui.stale ? 'dim' : 'amber',
    hours: H24.map((h) => ({ cls: h.state, title: `${clock(h.at)} to ${clock(h.at + 3600)}: ` + (h.state === 'none' ? 'no calls recorded' : `${num(h.answered)} answered, ${num(h.failed)} failed`) })),
    hoursLabel: 'The last 24 hours, one bar an hour: ' + (answers + fails ? `${num(answers)} answered, ${num(fails)} failed.` : 'no calls recorded.') };

  return { market, news, note, set, go, periods, HEAD, SPAN, head2: monthly ? 'calls' : 'this month', co, value,  split, kpis, dots: { kept: 'background:' + TINTS.kept[0], free: 'background:' + TINTS.free[0] }, tags, cards, record, p, all, side, plan, moreSavings: d.plan.steps.length > 4 || findings.length > 2 || nots.length > 2, savingsText: all4 ? 'Show fewer' : 'Show all', flipSavings: flipAll('efficiency'), models, tops, how, steps, dec, why: whyRows, learn, mind, isBrain, board, findings: all4 ? findings : findings.slice(0, 2), nots: all4 ? nots : nots.slice(0, 2), hasNots: nots.length > 0, orbApps, is, notLive: !is.live, isSub: !!SUB[view], calm, alerts: alerts.length ? alerts : [{ lg: HIDE, when: '', t: 'No alerts this month.' }],
    nowHour: (now % 86400) / 3600, orbLabel: `${count(apps.length, 'glass lobe')}, one for each platform, turning slowly inside a ring split by share of spend ${SPAN}. A bigger lobe has made more calls. Blue may only use private companies, violet may use every company. Amber means errors or overspend.`,
    core: { v: view === 'platform' ? p.spend : money(T.spend), l: SPAN, calls: count(T.calls, 'call') }, sw: { c: view === 'choose' ? 'on' : '', b: view === 'brain' ? 'on' : '' }, flip: ui.flip, signOut: ui.signOut, flipLabel: light ? 'Switch to dark' : 'Switch to light',
    updated: (ui.stale ? 'Can’t refresh, from ' : 'Updated ') + clock(now), health,
    goHome: go.platforms,
    nav: [['platforms', 'Platforms'], ['live', 'Live'], ['models', 'Models'], ['choose', 'Brain'], ['efficiency', 'Savings'], ['keys', 'Keys'], ['budgets', 'Budgets'], ['news', 'News']].map(([v, name]) => { const on = v === view || (v === 'platforms' && (is.platform || is.compare || is.calls)) || (v === 'choose' && is.brain) || (v === 'models' && is.companies); return { name, on, count: v === 'news' && !on && ui.unreadNow ? String(ui.unreadNow) : '', cls: on ? 'on' : '', go: go[v] }; }),
    totals: [...headline(T.calls, T.spend, T.spend_month).map(([v, l]) => ({ v, l })), { v: T.calls ? pct(T.failed / T.calls) : '–', l: 'errors' }],
    balances, balanceKeys, topBudgets: budgeted.slice(0, 3).map((x) => bud(nameOf(x.id), x.spend_month, x.budget, x.id)), budgetNote: budgeted.length ? `The line marks today, ${d.month.day} of ${d.month.days} days.` : 'No platform budgets are set yet.', budgetPanel: 'panel' + (apps.some(over) || alerts.length ? ' warm' : ''),
    appBudgets: apps.filter((x) => x.spend_month || x.budget).map((x) => bud(nameOf(x.id), x.spend_month, x.budget, x.id)), provBudgets: d.providers.filter((x) => x.key_configured).sort((x, y) => y.spend_month - x.spend_month).map((x) => bud(provider(x.id), x.spend_month, x.limit, '', x.id)), noProv: !d.providers.some((x) => x.key_configured),
    needPanel: 'panel' + (calm ? ' ok' : ' warm'), need: { title: calm ? 'All quiet' : 'Needs a look', count: N ? String(N) : '', items: needs }, calmText: `Every platform is answering and inside budget.${asked && works === asked ? ' Every AI company is working.' : ''} No badly formed keys.`,
    keys: { active: num(K.active), never: num(K.never_called), skipped: num(K.skipped.length), skipSq: K.skipped.length ? 'sq w' : 'sq o', skipCls: K.skipped.length ? 'amber' : '', failed: num(K.failed_sign_ins), unmatched: num(K.unmatched.count),
      unmatchedText: K.unmatched.count ? `Failed sign-ins in 7 days where the caller gave a wrong key and no app name. Last one ${when(K.unmatched.last).replace(/^Today/, 'today at')}.` : 'None in 7 days. A wrong key with no app name would be counted here.' }, skips, noSkips: !skips.length, skipPanel: 'panel' + (skips.length ? ' warm' : ' ok'), keyRows,
    fams: fams.map((f) => ({ name: familyName(f), on: f === fam, cls: f === fam ? 'on' : '', pick: () => ui.setFamily(f) })), famName: fam ? familyName(fam) : 'No calls yet', famNote: rows.some((m) => m.restricted) ? ' High-stakes work needs 500 answers marked by people, at least 95% right, before a model is trusted with it.' : '',
    sub: { title: sb[0], text: sb[1], facts: sb[2].map(([v, l]) => ({ v, l })) },
    months: by.map((m, i) => ({ v: m.spend ? whole(m.spend) : '–', l: monthOf(m.month).charAt(0), title: `${monthOf(m.month)} ${m.month.slice(0, 4)}: ${whole(m.spend)}`, style: `height:${Math.max(m.spend ? 6 : 1, Math.round(m.spend / most * 78))}px;border-radius:4px 4px 0 0;background:var(--grad);opacity:${i === by.length - 1 ? 1 : .55}` })),
    foot: 'US dollars, at catalogue prices. Days and times are UTC. Counts, timings and costs only: no prompts, answers or keys are kept.' + (d.since ? ` Recording since ${dayMonth(d.since)} ${new Date(d.since * 1000).getUTCFullYear()}.` : '') + (T.unpriced ? ` ${count(T.unpriced, 'answer')} ${SPAN} came from a model with no known price, so spend is higher than shown.` : '') };
}
