/* The Live page: the calls being answered this moment. The platforms stand on one side, the AI models on the other and
   the LLM Layer beats between them. A call runs from its platform to the Layer and on to a model; the model moves in and
   fires at the Layer until it has its answer, which then runs back to the platform.
   `Live` only needs snapshots: { now, active: [call], done: [call] }, newest first. It works out what has changed. */
'use strict';
const LIVE_MODELS = 7, LIVE_PLATFORMS = 7, LIVE_ROWS = 5, WINDOW = 300;      /* most shown on each side, and in the list; seconds that "last 5 minutes" covers */
const make = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
const styled = (tag, cls, css) => { const e = make(tag, cls); e.style.cssText = css; return e; };
const seatOf = (c) => c.model ? c.provider + '|' + c.model : '';
const shortModel = (m) => String(m).split('/').pop();
/* "via OpenRouter" when the company that answers isn't the one that made the model */
const viaOf = (c) => c.provider && c.provider !== makerOf(c.model) ? 'via ' + provider(c.provider) : c.provider ? provider(c.provider) : '';
const jobOf = (c) => c.purpose && c.purpose !== 'general' ? plain(c.purpose) : familyName(c.family || 'call');

class Live {
  constructor() { this.apps = []; this.light = false; this.flights = new Map(); this.cuts = []; this.seats = []; this.usual = []; this.snap = null; this.skew = 0; this.rows = new Map(); this.raf = 0; this.at = {}; this.lean = {}; this.lost = false; }
  /* apps: [{ id, name, tint }]; usual: [{ provider, model }], the most used today, which wait at the side until they're called */
  set({ apps, usual, light }) { this.apps = apps; this.usual = usual; this.light = light; }
  clear() { this.stop(); this.flights.clear(); this.cuts = []; this.seats = []; this.snap = null; this.rows.clear(); this.lost = false; }
  stop() { cancelAnimationFrame(this.raf); this.raf = 0; if (this.ro) this.ro.disconnect(); this.ro = null; this.root = null; }
  attach(root) {
    this.stop(); this.rows.clear(); this.root = root; if (!root) return;
    const ref = (n) => root.querySelector(`[data-ref=${n}]`); this.el = { cv: ref('live'), now: ref('live-now'), done: ref('live-done'), models: ref('live-models'), say: ref('live-say') };
    this.still = matchMedia('(prefers-reduced-motion: reduce)'); this.ctx = this.el.cv.getContext('2d');
    this.ro = new ResizeObserver(() => this.size()); this.ro.observe(this.el.cv); this.size(); this.seat(); this.words();
    let last = 0, tick = 0;
    const loop = (n) => { this.raf = requestAnimationFrame(loop); if (document.hidden || n - last < (this.still.matches ? 500 : 16)) return; const dt = Math.min(.1, (n - last) / 1000); last = n; this.draw(n / 1000, dt); if (n - tick > 100) { tick = n; this.timers(); } };
    this.raf = requestAnimationFrame(loop);
  }

  /* ---------- what has changed since the last snapshot ---------- */
  update(snap) {
    const first = !this.snap, t = performance.now() / 1000; this.snap = snap; this.lost = false; this.skew = snap.now - Date.now() / 1000;
    const here = new Map(snap.active.map((c) => [c.id, c])), ended = new Map(snap.done.map((c) => [c.id, c]));
    for (const c of snap.active) { const f = this.flights.get(c.id), key = seatOf(c);
      if (!f) this.flights.set(c.id, { c, key, born: first ? t - 2 : t, sent: first ? t - 2 : t + .45, end: 0 });
      else { if (f.key && key !== f.key) { this.cuts.push({ key: f.key, app: c.app, at: t }); f.sent = t + .35; } f.c = c; f.key = key; } }
    for (const [id, f] of this.flights) if (!f.end && !here.has(id)) { const c = ended.get(id); if (c) this.finish(f, c, t); else f.end = t; }
    /* a call so quick that no snapshot caught it in progress still gets its run across the screen */
    if (!first) for (const c of snap.done) if (!this.flights.has(c.id) && !(this.known || new Set()).has(c.id) && snap.now - c.at < 5) { const f = { c, key: seatOf(c), born: t, sent: t + .45, end: 0 }; this.flights.set(c.id, f); this.finish(f, c, t + .9); }
    this.known = new Set(snap.done.map((c) => c.id));
    if (this.root) { this.seat(); this.words(); }
  }
  finish(f, c, at) { f.c = c; f.end = at; f.ok = c.ok; f.stopped = c.error === 'stopped'; f.key = seatOf(c) || f.key; }

  /* ---------- who stands where. A model keeps its place while it's shown, so nothing jumps about ---------- */
  seat() {
    const s = this.snap, busy = new Set([...this.flights.values()].map((f) => f.key).filter(Boolean)), want = new Map();
    const add = (c) => { const k = seatOf(c); if (k && want.size < LIVE_MODELS && !want.has(k)) want.set(k, c); };
    for (const f of this.flights.values()) if (!f.end) add(f.c);
    if (s) s.done.forEach(add); this.usual.forEach(add);
    this.seats = this.seats.map((x) => x && (want.has(x.key) || busy.has(x.key)) ? x : null);
    for (const [key, c] of want) if (!this.seats.some((x) => x && x.key === key)) { const free = this.seats.indexOf(null), x = { key, provider: c.provider, model: c.model, name: shortModel(c.model), via: viaOf(c) }; if (free >= 0) this.seats[free] = x; else if (this.seats.length < LIVE_MODELS) this.seats.push(x); }
    this.seats = this.seats.filter(Boolean);
    const calling = new Set([...this.flights.values()].map((f) => f.c.app)), recent = new Set(s ? s.done.map((c) => c.app) : []), rank = (a) => (calling.has(a.id) ? 0 : recent.has(a.id) ? 1 : 2);
    const all = [...this.apps]; for (const f of this.flights.values()) if (!all.some((a) => a.id === f.c.app)) all.push({ id: f.c.app, name: nameOf(f.c.app), tint: '#7C93FF' });
    this.shown = all.sort((a, b) => rank(a) - rank(b)).slice(0, LIVE_PLATFORMS).sort((a, b) => a.name.localeCompare(b.name));
    this.place();
  }
  size() { const cv = this.el.cv, dpr = Math.min(2, devicePixelRatio || 1), w = cv.clientWidth, h = cv.clientHeight; if (!w || !h) return; if (cv.width !== Math.round(w * dpr) || cv.height !== Math.round(h * dpr)) { cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr); } this.W = w; this.H = h; this.dpr = dpr; this.place(); }
  place() {
    if (!this.W || !this.shown) return; const { W, H } = this, tall = W < 560, most = tall ? 6 : 7, at = {}, cx = W / 2, cy = H / 2; this.tall = tall; this.gap = 118; this.R = tall ? 50 : Math.min(84, H * .125, W * .11);
    const side = (list, id, dir) => { const n = list.length;
      if (tall) { const per = 3; list.forEach((x, i) => { const row = Math.floor(i / per), inRow = Math.min(per, n - row * per), y = dir < 0 ? 34 + row * 92 : H - 60 - row * 98; at[id(x)] = [W * (i % per + .5) / inRow, y]; }); return; }
      /* evenly spaced from top to bottom, along a curve that bows out round the Layer */
      const gap = Math.min(118, (H - 126) / Math.max(1, n - 1)), rx = W / 2 - Math.min(88, W * .12); if (n > 1) this.gap = Math.min(this.gap, gap);
      list.forEach((x, i) => { const y = (i - (n - 1) / 2) * gap; at[id(x)] = [cx + dir * rx * Math.sqrt(1 - Math.pow(y / (H * .72), 2)), cy - 10 + y]; }); };
    side(this.shown.slice(0, most), (a) => 'a:' + a.id, -1); side(this.seats.slice(0, most), (m) => 'm:' + m.key, 1); this.to = at; this.c = [cx, tall ? cy - 6 : cy];
    for (const k in at) if (!this.at[k]) this.at[k] = [...at[k]];
  }

  /* ---------- the drawing ---------- */
  draw(t, dt) {
    const { ctx: g, W, H, light, R } = this; if (!W || !this.to) return; const [CX, CY] = this.c, quiet = this.still.matches, T = quiet ? 0 : t;
    g.setTransform(this.dpr, 0, 0, this.dpr, 0, 0); g.clearRect(0, 0, W, H);
    const ink = light ? '#11142A' : '#E9ECF6', ink2 = light ? '#3A4060' : '#AEB8D6', GOOD = light ? [19, 122, 76] : [62, 207, 142], WARN = light ? [190, 110, 0] : [255, 196, 107], rgba = (c, a) => `rgba(${c[0]},${c[1]},${c[2]},${Math.max(0, a)})`;
    const tintOf = {}; for (const a of this.shown) tintOf[a.id] = hexRgb(a.tint);
    const ease = (x) => x <= 0 ? 0 : x >= 1 ? 1 : 1 - Math.pow(1 - x, 3), lerp = (a, b, f) => a + (b - a) * f;
    const now = performance.now() / 1000, work = {}, calls = {};
    for (const [id, f] of this.flights) { if (f.end && now - f.end > 1.7) { this.flights.delete(id); continue; } const on = !f.end || now < f.end; if (on) { calls[f.c.app] = (calls[f.c.app] || 0) + 1; if (f.key && now > f.sent) (work[f.key] = work[f.key] || []).push(f); } }
    this.cuts = this.cuts.filter((c) => now - c.at < 1.1);
    /* everyone glides to their place; a model at work moves in on the Layer */
    for (const k in this.to) { const p = this.at[k], q = this.to[k], f = Math.min(1, dt * 5); p[0] = lerp(p[0], q[0], f); p[1] = lerp(p[1], q[1], f); const on = k[0] === 'm' ? !!work[k.slice(2)] : !!calls[k.slice(2)]; this.lean[k] = lerp(this.lean[k] || 0, on ? 1 : 0, Math.min(1, dt * 4)); }
    const beat = (id, every) => { let h = 0; for (const ch of id) h = (h * 31 + ch.charCodeAt(0)) >>> 0; return { u: (T / every + (h % 97) / 97) % 1, h }; };
    const pos = (k) => { const p = this.at[k] || this.c, l = ease(this.lean[k] || 0), m = k[0] === 'm', hit = m && l > .5 ? Math.exp(-Math.pow((beat(k, 1.15).u - .12) / .09, 2)) * .07 : 0, f = l * (m ? .2 : .06) + hit; return this.tall ? [p[0], p[1] + Math.sign(CY - p[1]) * (l * 9 + hit * 60)] : [lerp(p[0], CX, f), p[1]]; };
    const bend = (a, b, n) => { const dx = b[0] - a[0], dy = b[1] - a[1]; return [(a[0] + b[0]) / 2 - dy * n, (a[1] + b[1]) / 2 + dx * n]; };
    const on = (a, m, b, u) => { const v = 1 - u; return [v * v * a[0] + 2 * v * u * m[0] + u * u * b[0], v * v * a[1] + 2 * v * u * m[1] + u * u * b[1]]; };
    const comet = (a, m, b, u, col, big) => { if (u <= 0 || u >= 1.25) return; for (let q = 14; q >= 0; q--) { const e = u - q * .017; if (e < 0 || e > 1) continue; const p = on(a, m, b, e), k = 1 - q / 15; g.fillStyle = rgba(col, .75 * k * k); g.beginPath(); g.arc(p[0], p[1], big * (.35 + .65 * k), 0, 7); g.fill(); }
      if (u <= 1) { const p = on(a, m, b, u), h = g.createRadialGradient(p[0], p[1], 0, p[0], p[1], big * 5); h.addColorStop(0, rgba(col, .55)); h.addColorStop(1, rgba(col, 0)); g.fillStyle = h; g.fillRect(p[0] - big * 5, p[1] - big * 5, big * 10, big * 10); g.fillStyle = light ? rgba(col, 1) : '#fff'; g.beginPath(); g.arc(p[0], p[1], big * .62, 0, 7); g.fill(); } };
    const ripple = (p, r, u, col) => { if (u <= 0 || u >= 1) return; g.strokeStyle = rgba(col, .9 * (1 - u)); g.lineWidth = 3 * (1 - u) + .5; g.beginPath(); g.arc(p[0], p[1], r * (1 + .75 * u), 0, 7); g.stroke(); };

    /* one minute round the Layer: a mark for each second, longer when more answers came in it, amber if one failed */
    const RR = R + 26, clockNow = this.time(), marks = {}; if (this.snap) for (const c of this.snap.done) { const ago = Math.floor(clockNow - c.at); if (ago >= 0 && ago < 60) { const m = marks[ago] = marks[ago] || [0, 0]; m[0]++; if (!c.ok && c.error !== 'stopped') m[1]++; } }
    for (let q = 0; q < 60; q++) { const a = -Math.PI / 2 - q / 60 * 6.2832, m = marks[q], l = m ? 7 + 5 * Math.min(3, m[0]) : 4, col = m ? (m[1] ? WARN : GOOD) : [123, 147, 255], x = Math.cos(a), y = Math.sin(a); g.strokeStyle = rgba(col, m ? 1 - q / 90 : light ? .3 : .22); g.lineWidth = m ? 2.6 : 1.4; g.beginPath(); g.moveTo(CX + x * RR, CY + y * RR); g.lineTo(CX + x * (RR + l), CY + y * (RR + l)); g.stroke(); }

    /* the beams, under everyone */
    let flash = 0; const lanes = {}, hits = [];
    for (const [id, f] of this.flights) {
      const a = pos('a:' + f.c.app), mk = 'm:' + f.key, col = tintOf[f.c.app] || [124, 147, 255], seated = f.key && this.at[mk] && this.to[mk], lane = lanes[f.c.app + mk] = (lanes[f.c.app + mk] || 0) + 1, n = (lane % 2 ? 1 : -1) * Math.floor(lane / 2) * .1;
      const am = bend(a, [CX, CY], .1 + n), age = now - f.born, sent = now - f.sent, over = f.end ? now - f.end : -1, fade = over > 0 ? 1 - ease(over / .9) : 1, wide = lane > 4 ? 0 : 1;
      if (wide) { g.strokeStyle = rgba(col, .38 * ease(age / .5) * fade); g.lineWidth = 1.5; g.beginPath(); g.moveTo(...a); g.quadraticCurveTo(...am, CX, CY); g.stroke(); }
      if (!quiet) comet(a, am, [CX, CY], age / .5, col, 4.2);
      if (!seated) { if (f.end && !quiet) comet([CX, CY], am, a, (over - .1) / .6, f.ok ? GOOD : WARN, 4.6); continue; }
      const p = pos(mk), pm = bend(p, [CX, CY], -.09 - n);
      if (sent > 0 || quiet) { const s = quiet ? 1 : ease(sent / .4);
        if (wide) { const gr = g.createLinearGradient(...p, CX, CY); gr.addColorStop(0, rgba(col, .95 * s * fade)); gr.addColorStop(1, rgba(col, .25 * s * fade)); g.strokeStyle = rgba(col, .16 * s * fade); g.lineWidth = 11; g.beginPath(); g.moveTo(...p); g.quadraticCurveTo(...pm, CX, CY); g.stroke(); g.strokeStyle = gr; g.lineWidth = 2.4; g.stroke(); }
        if (!quiet) { comet([CX, CY], pm, p, sent / .4, col, 4.2);
          if (over < 0 && sent > .4) { const { u, h } = beat(mk, 1.15); comet(p, pm, [CX, CY], (u - .12) / .3, col, 5); const hit = u - .42; if (hit > 0 && hit < .3) { const e = Math.atan2(pm[1] - CY, pm[0] - CX); hits.push([e, hit / .3, col]); flash = Math.max(flash, 1 - hit / .3); }
            for (let q = 0; q < 5; q++) { const d = on(p, pm, [CX, CY], (T * .55 + q / 5 + h % 7 / 7) % 1); g.fillStyle = rgba(col, .8); g.fillRect(d[0] - 1.6, d[1] - 1.6, 3.2, 3.2); } } } }
      if (over > 0 && !quiet) { const c2 = f.ok ? GOOD : f.stopped ? [140, 150, 180] : WARN; comet(p, pm, [CX, CY], over / .42, c2, 5.6); comet([CX, CY], [am[0], am[1]], a, (over - .42) / .5, c2, 5.6); ripple(a, 26, (over - .88) / .7, c2); ripple(p, 28, over / .7, c2); }
    }
    /* a model that failed: its beam breaks up and the call goes to the next one */
    for (const c of this.cuts) { const mk = 'm:' + c.key; if (!this.to[mk]) continue; const p = pos(mk), pm = bend(p, [CX, CY], -.09), u = (now - c.at) / 1.1; for (let q = 1; q < 16; q++) { const d = on(p, pm, [CX, CY], q / 16), j = Math.sin(q * 12.9 + 4) * 26 * u; g.fillStyle = rgba(WARN, 1 - u); g.fillRect(d[0] + j - 2.5, d[1] + Math.cos(q * 7.7) * 26 * u - 2.5, 5 * (1 - u) + 1, 5 * (1 - u) + 1); } ripple(p, 28, u, WARN); ripple(p, 28, u * 1.5, WARN); }

    /* the Layer */
    const some = Object.values(calls).reduce((p, q) => p + q, 0), puls = Math.pow(Math.max(0, Math.sin(T * (some ? 3.4 : 1.6))), 6), r = R * (1 + .035 * puls + .04 * flash);
    const halo = g.createRadialGradient(CX, CY, r * .7, CX, CY, r * (2 + .4 * flash)); halo.addColorStop(0, rgba([76, 110, 245], (light ? .32 : .5) + .2 * flash)); halo.addColorStop(1, rgba([76, 110, 245], 0)); g.fillStyle = halo; g.beginPath(); g.arc(CX, CY, r * 2.4, 0, 7); g.fill();
    const ball = g.createRadialGradient(CX - r * .35, CY - r * .45, r * .05, CX, CY, r); ball.addColorStop(0, '#6F8BFF'); ball.addColorStop(.55, '#3F5FEA'); ball.addColorStop(1, '#2A3FB8'); g.fillStyle = ball; g.beginPath(); g.arc(CX, CY, r, 0, 7); g.fill(); g.strokeStyle = 'rgba(205,218,255,.9)'; g.lineWidth = 1.6; g.stroke();
    g.strokeStyle = 'rgba(123,147,255,.6)'; g.lineWidth = 2; for (const [sp, more] of [[.5, 9], [-.35, 15]]) for (const q of [0, 2.1, 4.2]) { g.beginPath(); g.arc(CX, CY, r + more, T * sp * (some ? 2 : 1) + q, T * sp * (some ? 2 : 1) + q + 1.1); g.stroke(); }
    for (const [a, u, col] of hits) { g.strokeStyle = rgba(light ? col : [255, 255, 255], 1 - u); g.lineWidth = 4 * (1 - u) + 1; g.beginPath(); g.arc(CX, CY, r + 4 + 16 * u, a - .32 - .3 * u, a + .32 + .3 * u); g.stroke(); }
    g.fillStyle = '#fff'; g.textAlign = 'center'; g.textBaseline = 'middle'; g.font = `600 ${Math.round(R * .56)}px "JetBrains Mono", monospace`; g.fillText(this.snap ? String(some) : '–', CX, CY - R * .12); g.font = `500 ${Math.max(13, Math.round(R * .18))}px Inter, system-ui, sans-serif`; g.fillText(!this.snap ? 'connecting' : some === 1 ? 'call now' : 'calls now', CX, CY + R * .34);

    /* the platforms, then the models */
    const label = (x, y, name, sub, lit, col) => { const max = this.tall ? W / 3 - 8 : Math.min(170, W * .24); g.textAlign = 'center'; g.textBaseline = 'middle'; const put = (s, font, y0, c) => { g.font = font; let v = s; while (v.length > 4 && g.measureText(v).width > max) v = v.slice(0, -2).trimEnd() + '…'; const half = g.measureText(v).width / 2 + 5, x0 = Math.max(half, Math.min(W - half, x)); g.fillStyle = light ? 'rgba(240,243,253,.82)' : 'rgba(8,11,28,.72)'; g.beginPath(); g.roundRect(x0 - half, y0 - 9, half * 2, 18, 5); g.fill(); g.fillStyle = c; g.fillText(v, x0, y0); };
      put(name, `600 ${this.tall ? 13 : 14}px Inter, system-ui, sans-serif`, y, lit ? ink : ink2); if (sub) put(sub, `500 13px Inter, system-ui, sans-serif`, y + 17, lit ? (light ? rgba(col.map((v) => v * .8), 1) : rgba(col.map((v) => v + (255 - v) * .35), 1)) : ink2); };
    for (const a of this.shown) { const k = 'a:' + a.id; if (!this.to[k]) continue; const [x, y] = pos(k), l = ease(this.lean[k] || 0), s = (this.tall ? 17 : Math.min(20, this.gap * .215)) * (1 + .1 * l), col = tintOf[a.id], n = calls[a.id] || 0; g.globalAlpha = .62 + .38 * l;
      if (l > .02) { const h = g.createRadialGradient(x, y, s, x, y, s * 2.5); h.addColorStop(0, rgba(col, .4 * l)); h.addColorStop(1, rgba(col, 0)); g.fillStyle = h; g.beginPath(); g.arc(x, y, s * 2.5, 0, 7); g.fill(); }
      const pic = logoPicture(a.id, light); g.save(); g.beginPath(); g.roundRect(x - s, y - s, s * 2, s * 2, s * .46); g.fillStyle = light ? '#fff' : '#0E1226'; g.fill(); g.save(); g.clip(); if (pic) { const z = pic.bare ? s * .74 : s; g.drawImage(pic, x - z, y - z, z * 2, z * 2); } g.restore(); g.strokeStyle = rgba(col, .5 + .5 * l); g.lineWidth = 1.6 + 1.2 * l; if (!pic) g.setLineDash([3, 3]); g.stroke(); g.restore();
      if (n > 1) { g.globalAlpha = 1; g.fillStyle = light ? rgba(col, 1) : '#fff'; g.beginPath(); g.arc(x + s, y - s, 10, 0, 7); g.fill(); g.fillStyle = light ? '#fff' : '#0B0E1C'; g.font = '600 13px Inter, system-ui, sans-serif'; g.textAlign = 'center'; g.textBaseline = 'middle'; g.fillText(String(n), x + s, y - s + .5); }
      const mine = n && [...this.flights.values()].filter((f) => f.c.app === a.id && !f.end); label(x, y + s + 14, a.name, mine && mine.length ? jobOf(mine[mine.length - 1].c) : '', l > .4, col); g.globalAlpha = 1; }
    for (const m of this.seats) { const k = 'm:' + m.key; if (!this.to[k]) continue; const [x, y] = pos(k), l = ease(this.lean[k] || 0), s = (this.tall ? 18 : Math.min(22, this.gap * .225)) * (1 + .12 * l), jobs = work[m.key] || [], col = (jobs.length && tintOf[jobs[jobs.length - 1].c.app]) || [124, 147, 255]; g.globalAlpha = .62 + .38 * l;
      if (l > .02) { const h = g.createRadialGradient(x, y, s, x, y, s * 2.7); h.addColorStop(0, rgba(col, .5 * l)); h.addColorStop(1, rgba(col, 0)); g.fillStyle = h; g.beginPath(); g.arc(x, y, s * 2.7, 0, 7); g.fill(); g.strokeStyle = rgba(col, .9 * l); g.lineWidth = 2; for (let q = 0; q < 3; q++) { g.beginPath(); g.arc(x, y, s + 7, T * 2.4 + q * 2.094, T * 2.4 + q * 2.094 + 1.25); g.stroke(); } }
      g.fillStyle = '#fff'; g.beginPath(); g.arc(x, y, s, 0, 7); g.fill(); g.strokeStyle = rgba(l > .3 ? col : [124, 147, 255], .45 + .55 * l); g.lineWidth = 1.8 + l; g.stroke(); const pic = markPicture(m.model), z = s * .6; if (pic) g.drawImage(pic, x - z, y - z, z * 2, z * 2);
      label(x, y + s + 16, m.name, m.via, l > .4, l > .4 ? col : [124, 147, 255]); g.globalAlpha = 1; }
  }

  /* ---------- the lists beside it. Text only, never markup ---------- */
  time() { return Date.now() / 1000 + this.skew; }
  timers() { const now = this.time(); for (const { t, c } of this.rows.values()) t.textContent = Math.max(0, now - c.since).toFixed(1) + ' s'; }
  words() {
    const { el, snap: s, light } = this; if (!s) return; const now = s.now, recent = s.done.filter((c) => now - c.at <= WINDOW);
    const with_ = (c) => { const m = make('span', 'mono cut lm'); m.append(styled('i', 'lg ai', markCss(makerOf(c.model))), c.model ? shortModel(c.model) : 'Choosing a model'); return m; };
    /* happening now: a row stays put while its call runs */
    const live = new Set(s.active.map((c) => c.id)); for (const [id, r] of this.rows) if (!live.has(id)) { r.row.remove(); this.rows.delete(id); }
    for (const c of [...s.active].sort((a, b) => a.since - b.since).slice(0, LIVE_ROWS)) { const sign = seatOf(c) + '|' + (c.tried || []).length, had = this.rows.get(c.id); if (had && had.sign === sign) { had.c = c; continue; }
      const row = make('div', 'lcall'), top = make('div', 'ltop'), low = make('div', 'llow'), t = make('span', 'mono lt'), name = make('span', 'lname cut'); name.append(make('b', '', nameOf(c.app)), make('span', 'mid', jobOf(c))); top.append(styled('i', 'lg', logoCss(c.app, light)), name, t); low.append(with_(c), make('span', 'dim', c.model ? viaOf(c) : '')); row.append(top, low);
      const was = (c.tried || []).slice(-1)[0]; if (was) row.append(make('p', 'amber', `Took over from ${shortModel(was.model)}: ${ended(was.outcome)}`));
      const tint = (this.apps.find((a) => a.id === c.app) || {}).tint || '#7C93FF'; row.style.setProperty('--c', tint); if (had) had.row.replaceWith(row); else el.now.append(row); this.rows.set(c.id, { row, t, c, sign }); }
    el.now.classList.toggle('none', !s.active.length); this.timers();
    const lastOne = s.done[0]; el.say.textContent = s.active.length > LIVE_ROWS ? `and ${num(s.active.length - LIVE_ROWS)} more` : s.active.length ? '' : lastOne ? `No calls right now. The last was ${nameOf(lastOne.app)}, at ${clock(lastOne.at)}.` : 'No calls right now. The next one shows here as it starts.';
    /* just finished */
    el.done.replaceChildren(...s.done.slice(0, 12).map((c) => { const row = make('div', 'row' + (now - c.at < 2 ? ' fresh' : '')), end = make('span', 'fw end'); end.append(make('span', 'mono', secs(c.latency_ms)), make('span', c.ok || c.error === 'stopped' ? 'dim' : 'amber', c.ok ? (c.cost_usd == null ? 'Cost unknown' : small(c.cost_usd)) : c.error === 'stopped' ? 'Stopped' : ended(c.error).replace(/^./, (x) => x.toUpperCase()))); const mid = make('span', 'fw'), dim = make('span', 'dim cut'); dim.append(styled('i', 'lg ai', markCss(makerOf(c.model))), shortModel(c.model || 'No model')); mid.append(make('b', 'cut', nameOf(c.app)), dim); row.append(make('span', c.ok ? 'sq' : c.error === 'stopped' ? 'sq o' : 'sq w'), styled('i', 'lg', logoCss(c.app, light) + ';width:22px;height:22px'), mid, end); return row; }));
    if (!s.done.length) el.done.append(make('p', 'mid', 'No calls in the last 5 minutes.'));
    /* the last five minutes */
    const good = recent.filter((c) => c.ok), times = good.map((c) => c.latency_ms).sort((a, b) => a - b), cost = recent.reduce((p, c) => p + (c.cost_usd || 0), 0), put = (k, v) => { const e = this.root.querySelector(`[data-live=${k}]`); if (e) e.textContent = v; };
    put('calls', num(recent.length)); put('typical', times.length ? secs(times[times.length >> 1]) : '–'); put('spend', cost ? small(cost) : '$0'); put('failed', num(recent.filter((c) => !c.ok && c.error !== 'stopped').length)); put('fallback', num(recent.filter((c) => c.fallback).length)); put('models', num(new Set(recent.map(seatOf).filter(Boolean)).size));
    const by = new Map(); for (const c of recent) if (c.model) { const k = seatOf(c), x = by.get(k) || { c, n: 0 }; x.n++; by.set(k, x); } const top = [...by.values()].sort((a, b) => b.n - a.n).slice(0, 5), most = top.length ? top[0].n : 1;
    el.models.replaceChildren(...top.map(({ c, n }) => { const d = make('div', 'lbar1'), line = make('div', 'llow'), bar = make('div', 'meter'); line.append(with_(c), make('span', 'mono', num(n))); bar.append(styled('i', '', `width:${(n / most * 100).toFixed(1)}%;background:var(--grad)`)); d.append(line, bar); return d; })); if (!top.length) el.models.append(make('p', 'mid', 'None in the last 5 minutes.'));
  }
}
