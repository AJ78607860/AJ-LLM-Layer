/* The centre of the dashboard, from the approved boards: one glass lobe per platform round a beating blue core, inside
   a glowing ring split by who spent what today. Drawn on a canvas; `Orb` only needs the numbers. */
'use strict';
const VW = 656, VH = 640, TOP = 30, CX = 328, CY = 350;   /* the window on the drawing */
const MOST_LOBES = 9;                                    /* past this the lobes stop being readable; the lists show everyone */
const RING = { dark: ['#8878FF', '#5B93FF', '#B07CFF', '#FF70D2', '#2FE6B4', '#38E1FF', '#7FA8FF', '#DD66FF', '#1FB6C9'], light: ['#5040D8', '#2F5FE0', '#7A3FE0', '#C2268F', '#0B7F5C', '#0B7A96', '#4A78B8', '#9A2CC9', '#0A6470'] };
const hexRgb = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16));
const seeded = (seed) => () => { seed |= 0; seed = (seed + 0x6d2b79f5) | 0; let t = Math.imul(seed ^ (seed >>> 15), 1 | seed); t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };

class Orb {
  /* logo(id, light) and mark(model) return a loaded picture or null; pick(id) opens a platform */
  constructor({ logo, mark, pick }) { this.logo = logo; this.mark = mark; this.pick = pick; this.cv = this.lc = null; this.raf = 0; this.vis = true; this.t0 = null; this.apps = []; this.now = 0; this.view = 'platforms'; this.open = ''; this.light = false; this.fresh = {}; this.seen = null; }
  /* apps: [{ id, name, calls, hot, sub, home, runs: [hours] }] */
  set({ apps, now, view, open, light }) {
    /* a platform that has called since the last refresh lights up */
    if (this.seen) for (const a of apps) if (a.calls > (this.seen[a.id] || 0)) this.fresh[a.id] = performance.now();
    this.seen = Object.fromEntries(apps.map((a) => [a.id, a.calls]));
    /* seats go by name, so a platform keeps its place when the figures change */
    const top = apps.length > MOST_LOBES ? [...apps].sort((a, b) => b.hot - a.hot || b.calls - a.calls).slice(0, MOST_LOBES) : [...apps];
    if (open && !top.some((a) => a.id === open)) { const one = apps.find((a) => a.id === open); if (one) top[top.length - 1] = one; }
    this.apps = top.sort((a, b) => a.name.localeCompare(b.name) || (a.id < b.id ? -1 : 1)); Object.assign(this, { now, view, open, light });
  }
  attach(cv, lc) { this.stop(); this.cv = cv; this.lc = lc; if (cv) this.start(); }
  stop() { if (this.raf) cancelAnimationFrame(this.raf); this.raf = 0; if (this.io) this.io.disconnect(); if (this.ro) this.ro.disconnect(); if (this.off) this.off(); this.io = this.ro = this.off = null; }
  start() {
    const cv = this.cv; if (!cv || !cv.getContext) return;
    const self = this, APPS = this.apps, NOW_H = this.now, ctx = cv.getContext('2d'), mq = window.matchMedia('(prefers-reduced-motion: reduce)'), dpr = Math.min(2, window.devicePixelRatio || 1);
    const mk = () => document.createElement('canvas'), glow = mk(), gx = glow.getContext('2d');
    let W = 0, H2 = 0, S = 1, small = false;
    const size = () => { W = Math.round(cv.clientWidth * dpr); H2 = Math.round(W * VH / VW); S = W / VW; small = cv.clientWidth < 420;
      if (W && (cv.width !== W || cv.height !== H2)) { cv.width = W; cv.height = H2; glow.width = Math.ceil(W / 2); glow.height = Math.ceil(H2 / 2); } };
    const most = Math.max(1, ...APPS.map((a) => a.calls)), crowd = Math.min(1, 6 / Math.max(1, APPS.length)), CURVES = 56, PTS = 44;
    const lobes = APPS.map((app, i) => {
      const r = seeded(101 + i * 7), curves = [];
      for (let k = 0; k < CURVES; k++) {
        let ax = [r() - .5, r() - .5, r() - .5], n = Math.hypot(...ax); ax = ax.map((v) => v / n);
        const tmp = Math.abs(ax[0]) < .9 ? [1, 0, 0] : [0, 1, 0];
        let bx = [ax[1] * tmp[2] - ax[2] * tmp[1], ax[2] * tmp[0] - ax[0] * tmp[2], ax[0] * tmp[1] - ax[1] * tmp[0]];
        n = Math.hypot(...bx); bx = bx.map((v) => v / n);
        curves.push({ b: bx, c: [ax[1] * bx[2] - ax[2] * bx[1], ax[2] * bx[0] - ax[0] * bx[2], ax[0] * bx[1] - ax[1] * bx[0]], ph: r() * 6.28, sp: .2 + r() * .5 });
      }
      const sparks = Array.from({ length: 5 }, () => ({ a: r() * 6.28, b: r() * 6.28, rr: .2 + r() * .5, sp: .3 + r() * .6 }));
      return { i, app, rgb: hexRgb(app.tint), curves, sparks, ang: -Math.PI / 2 + 2 * Math.PI * i / APPS.length, spin: .12 + r() * .1, seed: r() * 10, k: app.calls ? .8 + .32 * Math.sqrt(app.calls / most) : .7, sx: 0, sy: 0, sr: 0 };
    });
    /* the ring's colours go to the biggest spender first, violet then blue, so it looks the same whoever spends. One that
       fills most of the ring runs from violet through blue and back.
       No slice is drawn under 1/22 of the ring; the big ones give up the room */
    const spent = lobes.filter((L) => L.app.share > 0).sort((p, q) => q.app.share - p.app.share), wide = spent.map((L) => Math.max(.045, L.app.share)), full1 = wide.reduce((p, q) => p + q, 0), gapA = spent.length > 1 ? .05 : 0;
    let from = -Math.PI / 2; const arcs = spent.map((L, j) => { const a0 = from + gapA; from += wide[j] / full1 * 6.2832; return { i: L.i, rgb: hexRgb((self.light ? RING.light : RING.dark)[j % 9]), a0, a1: from - gapA }; });
    const noise = (x, y, z, t) => Math.sin(1.7 * x + 1.1 * t) * Math.sin(1.9 * y - .9 * t + 1.3) * Math.sin(1.3 * z + .7 * t + .4) + .5 * Math.sin(2.9 * x + 2.3 * y + 1.3 * t) + .35 * Math.sin(3.7 * z - 2.1 * x + 1.7 * t);
    const heart = (t) => { const p = (((t % 2.4) + 2.4) % 2.4) / 2.4, k = [[0, 1], [.12, 1.18], [.24, 1], [.32, 1.1], [.4, 1], [1, 1]]; for (let i = 1; i < k.length; i++) if (p <= k[i][0]) { const a = k[i - 1], b = k[i]; return a[1] + (b[1] - a[1]) * (p - a[0]) / (b[0] - a[0]); } return 1; };
    const ease = (x) => x < 0 ? 0 : x > 1 ? 1 : 1 - Math.pow(1 - x, 3), mix = (a, b, f) => a.map((v, j) => Math.round(v + (b[j] - v) * f));
    const spark = (days, x, y, w, h, rgb) => { const top = Math.max(...days, 1e-9), at = (v, j) => [x + w * j / Math.max(1, days.length - 1), y + h - h * v / top]; ctx.beginPath(); days.forEach((v, j) => { const p = at(v, j); j ? ctx.lineTo(...p) : ctx.moveTo(...p); });
      ctx.strokeStyle = 'rgb(' + rgb.join(',') + ')'; ctx.lineWidth = 1.6; ctx.lineJoin = 'round'; ctx.stroke(); ctx.lineTo(x + w, y + h); ctx.lineTo(x, y + h); ctx.fillStyle = 'rgba(' + rgb.join(',') + ',.18)'; ctx.fill(); };
    let hover = -1, lctx = null, ends = {};
    const draw = (t) => {
      if (!W) size(); if (!W) return;
      const light = self.light, view = self.view, full = view === 'platforms' || view === 'platform';
      const sel = view === 'platform' ? APPS.findIndex((a) => a.id === self.open) : hover;
      const WARM = light ? [180, 83, 9] : [255, 196, 120], BUCKETS = light ? [.1, .2, .36, .66] : [.09, .2, .38, .75];
      const ink = light ? '#11142A' : '#E9ECF6', ink3 = light ? '#5A6180' : '#8E97B5';
      const base = () => ctx.setTransform(S, 0, 0, S, 0, -TOP * S);
      ctx.setTransform(1, 0, 0, 1, 0, 0); ctx.clearRect(0, 0, W, H2); base();
      /* on a big screen the drawing grows but its words stay near the size of the panels' */
      const word = Math.min(1, 1.15 * VW * dpr / W), pulse = (heart(t) - 1) / .18, split = ease((t - 1.4) / 1.8);
      const lit = (L) => { const f = self.fresh[L.app.id]; return f ? Math.max(0, 1 - (performance.now() - f) / 2600) : 0; };
      /* the ring: each platform's share of today's spend. The smallest slices are widened so they can be seen; the figures beside them are the true ones */
      const R = 284, open = ease(t - 2.2);
      const well = ctx.createRadialGradient(CX, CY, R * .45, CX, CY, R); well.addColorStop(0, 'rgba(76,110,245,0)'); well.addColorStop(1, light ? 'rgba(76,110,245,.10)' : 'rgba(76,110,245,.20)');
      ctx.save(); ctx.globalAlpha = open; ctx.fillStyle = well; ctx.beginPath(); ctx.arc(CX, CY, R, 0, 6.2832); ctx.fill(); ctx.lineCap = 'round';
      const two = light ? ['80,64,216', '47,95,224'] : ['136,120,255', '91,147,255'];
      const sweep = (a0, a1, alpha) => { const c = ctx.createConicGradient(a0, CX, CY), end = (a1 - a0) / 6.2832; [0, 1, 0].forEach((k, j) => c.addColorStop(end * j / 2, 'rgba(' + two[k] + ',' + alpha + ')')); return c; };
      const band = (r, w, a0, a1, rgb, alpha, big) => { ctx.strokeStyle = big ? sweep(a0, Math.max(a1, a0 + .01), alpha) : 'rgba(' + rgb.join(',') + ',' + alpha + ')'; ctx.lineWidth = w; ctx.beginPath(); ctx.arc(CX, CY, r, a0, a1); ctx.stroke(); };
      if (!arcs.length) band(R, 5, 0, 6.2832, [123, 147, 255], .25);
      for (const s of arcs) {
        const on = sel === s.i, off = sel >= 0 && !on, f = lit(lobes[s.i]), k = off ? .3 : 1, a0 = s.a0, a1 = s.a0 + (s.a1 - s.a0) * open, len = a1 - a0, big = s.a1 - s.a0 > 3.6, hi = mix(s.rgb, [255, 255, 255], light ? .1 : .55);
        band(R, 30, a0, a1, s.rgb, (light ? .07 : .10) * k * (1 + f), big); band(R, 17, a0, a1, s.rgb, (light ? .14 : .20) * k * (1 + f), big); band(R, on ? 10 : 7 + 4 * f, a0, a1, s.rgb, .95 * k, big); band(R, 1.6, a0, a1, hi, .85 * k);
        /* light running round each slice */
        const head = a0 + ((t * .11 + s.i * .21) % 1) * len; for (let q = 0; q < 9; q++) { const e = head - q * .022; if (e - .022 > a0 && e < a1) { ctx.lineCap = 'butt'; band(R, 7, e - .022, e, [255, 255, 255], (light ? .5 : .75) * (1 - q / 9) * k); ctx.lineCap = 'round'; } }
      }
      /* fine marks inside the ring, with a slow wave through them */
      for (let q = 0; q < 144; q++) { const a = q / 144 * 6.2832 - Math.PI / 2, s = arcs.find((x) => a >= x.a0 && a <= x.a1), wave = .5 + .5 * Math.sin(q * .26 - t * 1.3), l = 5 + 9 * wave * wave, r1 = R - 20;
        ctx.strokeStyle = 'rgba(' + (s ? s.rgb : [123, 147, 255]).join(',') + ',' + (light ? .25 : .2) * (1 + 1.6 * wave) * (sel >= 0 && !(s && s.i === sel) ? .35 : 1) + ')'; ctx.lineWidth = 1.5; ctx.beginPath(); ctx.moveTo(CX + Math.cos(a) * r1, CY + Math.sin(a) * r1); ctx.lineTo(CX + Math.cos(a) * (r1 - l), CY + Math.sin(a) * (r1 - l)); ctx.stroke(); }
      ctx.restore();
      /* the flower: turns slowly and sways, so near lobes are larger and brighter */
      const turn = t * .035, yaw = .32 * Math.sin(t * .17), D = (130 + 45 * (1 - crowd)) * split, R0 = (90 * (.1 + .9 * crowd) + 62 * (1 - split)) * (1 + .045 * pulse);
      for (const L of lobes) { const a = L.ang + turn, wob = 4 * Math.sin(t * .8 + L.i), x = Math.cos(a) * (D + wob), y = Math.sin(a) * (D + wob), z = x * Math.sin(yaw), f = 700 / (700 - z);
        L.sx = CX + x * Math.cos(yaw) * f; L.sy = CY + y * f; L.sr = R0 * f * (1 + (L.k - 1) * split); L.z = z; }
      const order = [...lobes].sort((p, q) => p.z - q.z);
      ctx.globalCompositeOperation = light ? 'source-over' : 'lighter';
      for (const L of order) {
        const hot = L.app.hot, warm = hot ? .8 * (.8 + .2 * Math.sin(t * 2 + L.i)) : 0, col = mix(L.rgb, WARM, warm), cx = L.sx, cy = L.sy, Rr = L.sr, amp = .07 + .03 * pulse;
        let k = (.42 + .1 * split) * (.82 + .18 * L.z / 128) * (L.app.calls ? 1 : .55); if (sel >= 0) k *= sel === L.i ? 1.9 : .45;
        const g = ctx.createRadialGradient(cx - Rr * .2, cy - Rr * .25, 0, cx, cy, Rr * 1.05);
        g.addColorStop(0, 'rgba(' + mix(col, [255, 255, 255], .5).join(',') + ',' + (light ? .12 : .32) * k + ')'); g.addColorStop(.75, 'rgba(' + col.join(',') + ',' + (light ? .06 : .14) * k + ')'); g.addColorStop(1, 'rgba(' + col.join(',') + ',0)');
        ctx.fillStyle = g; ctx.beginPath(); ctx.arc(cx, cy, Rr * 1.05, 0, 6.2832); ctx.fill();
        const paths = BUCKETS.map(() => new Path2D()), rot = t * L.spin + L.seed, cr = Math.cos(rot), sr = Math.sin(rot);
        for (const cu of L.curves) { let px = 0, py = 0;
          for (let q = 0; q <= PTS; q++) { const a = q / PTS * 6.2832 + cu.ph + t * cu.sp * .3, ca = Math.cos(a), sa = Math.sin(a), x0 = cu.b[0] * ca + cu.c[0] * sa, y = cu.b[1] * ca + cu.c[1] * sa, z0 = cu.b[2] * ca + cu.c[2] * sa, x = x0 * cr + z0 * sr, z = z0 * cr - x0 * sr;
            const d = (1 + amp * noise(x * 1.6 + L.seed, y * 1.6, z * 1.6, t * 1.2)) * (1 + z * .08), nx = cx + x * Rr * d, ny = cy + y * Rr * d, rim = 1 - Math.abs(z);
            if (q) { const p = paths[Math.min(3, Math.floor((.25 + .75 * rim * rim) * (z > -.2 ? 1 : .55) * 4))]; p.moveTo(px, py); p.lineTo(nx, ny); } px = nx; py = ny; } }
        ctx.lineWidth = light ? .9 : .85; paths.forEach((p, j) => { ctx.strokeStyle = 'rgba(' + col.join(',') + ',' + BUCKETS[j] * k + ')'; ctx.stroke(p); });
        ctx.strokeStyle = 'rgba(' + mix(col, [255, 255, 255], light ? 0 : .6).join(',') + ',' + (light ? .6 : .9) * Math.min(1, k * 1.6) + ')'; ctx.lineWidth = light ? 1.4 : 1.8; ctx.beginPath();
        for (let q = 0; q <= 64; q++) { const a = q / 64 * 6.2832, x = Math.cos(a), y = Math.sin(a), d = 1 + amp * noise(x * 1.6 + L.seed, y * 1.6, 0, t * 1.2); q ? ctx.lineTo(cx + x * Rr * d, cy + y * Rr * d) : ctx.moveTo(cx + x * Rr * d, cy + y * Rr * d); }
        ctx.stroke();
        const f = lit(L); if (f > 0) { ctx.strokeStyle = 'rgba(' + col.join(',') + ',' + f + ')'; ctx.lineWidth = 3 * f; ctx.beginPath(); ctx.arc(cx, cy, Rr * (1 + .5 * (1 - f)), 0, 6.2832); ctx.stroke(); }
        if (L.app.calls) for (const s of L.sparks) { const a = s.a + t * s.sp, rr = Rr * s.rr; ctx.fillStyle = 'rgba(' + mix(col, [255, 255, 255], light ? 0 : .5).join(',') + ',' + (light ? .7 : .85) * Math.min(1, k * 1.8) + ')'; ctx.fillRect(cx + Math.cos(a) * rr - 1.5, cy + Math.sin(a + s.b) * rr * .8 - 1.5, 3, 3); }
      }
      ctx.globalCompositeOperation = 'source-over';
      if (!light) { gx.setTransform(1, 0, 0, 1, 0, 0); gx.clearRect(0, 0, glow.width, glow.height); gx.drawImage(cv, 0, 0, glow.width, glow.height);
        ctx.setTransform(1, 0, 0, 1, 0, 0); ctx.save(); ctx.globalCompositeOperation = 'lighter'; ctx.filter = 'blur(' + 10 * S + 'px)'; ctx.drawImage(glow, 0, 0, W, H2); ctx.filter = 'blur(' + 3 * S + 'px)'; ctx.globalAlpha = .8; ctx.drawImage(glow, 0, 0, W, H2); ctx.restore(); base(); }
      /* the blue core, beating */
      const cr0 = (small ? 84 : 70) * (1 + .1 * pulse) * ease((t - .1) / .8), halo = ctx.createRadialGradient(CX, CY, cr0 * .6, CX, CY, cr0 * (1.7 + .35 * pulse));
      halo.addColorStop(0, 'rgba(76,110,245,' + (light ? .4 : .6) + ')'); halo.addColorStop(1, 'rgba(76,110,245,0)'); ctx.fillStyle = halo; ctx.beginPath(); ctx.arc(CX, CY, cr0 * 2.1, 0, 6.2832); ctx.fill();
      const body = ctx.createRadialGradient(CX - cr0 * .35, CY - cr0 * .45, cr0 * .05, CX, CY, cr0); body.addColorStop(0, '#6F8BFF'); body.addColorStop(.55, '#3F5FEA'); body.addColorStop(1, '#2A3FB8');
      ctx.fillStyle = body; ctx.beginPath(); ctx.arc(CX, CY, cr0, 0, 6.2832); ctx.fill(); ctx.save(); ctx.clip();
      for (const [sp, al] of [[.5, .34], [-.32, .22]]) { const c = ctx.createConicGradient(t * sp, CX, CY); c.addColorStop(0, 'rgba(255,255,255,0)'); c.addColorStop(.16, 'rgba(190,215,255,' + al + ')'); c.addColorStop(.34, 'rgba(255,255,255,0)'); c.addColorStop(.62, 'rgba(120,235,255,' + al * .8 + ')'); c.addColorStop(.8, 'rgba(255,255,255,0)'); ctx.fillStyle = c; ctx.fillRect(CX - cr0, CY - cr0, cr0 * 2, cr0 * 2); }
      ctx.restore(); ctx.strokeStyle = 'rgba(205,218,255,.9)'; ctx.lineWidth = 1.6; ctx.beginPath(); ctx.arc(CX, CY, cr0, 0, 6.2832); ctx.stroke();
      ctx.strokeStyle = 'rgba(123,147,255,.55)'; ctx.lineWidth = 2; for (const [sp, r1] of [[.4, 12], [-.28, 19]]) for (const q of [0, 2.1, 4.2]) { ctx.beginPath(); ctx.arc(CX, CY, cr0 + r1, t * sp + q, t * sp + q + 1.1); ctx.stroke(); }
      /* the opening: one orb with the name, then it splits */
      const say = (txt, a0, a1) => { const al = Math.min(ease((t - a0) / .4), 1 - ease((t - a1 + .4) / .4)); if (al <= 0) return; ctx.save(); ctx.globalAlpha = al; ctx.fillStyle = ink; ctx.textAlign = 'center'; ctx.font = '600 28px "Space Grotesk", Inter, sans-serif'; ctx.fillText(txt, CX, CY + 215); ctx.restore(); };
      if (full) { say('Ledgers Lab LLM', .2, 1.6); say(APPS.length + (APPS.length === 1 ? ' platform' : ' platforms'), 1.6, 3.4); }
      if (full && open > .9 && !small) for (const s of arcs) { const a = (s.a0 + s.a1) / 2, x = CX + Math.cos(a) * (R + 26), y = CY + Math.sin(a) * (R + 25), app = APPS[s.i], z = 15 * word;
        ctx.save(); ctx.globalAlpha = sel >= 0 && sel !== s.i ? .35 : 1; ctx.font = '600 ' + 14 * word + 'px "JetBrains Mono", monospace'; ctx.textBaseline = 'middle'; ctx.textAlign = 'center'; ctx.fillStyle = light ? 'rgb(' + s.rgb.join(',') + ')' : 'rgb(' + mix(s.rgb, [255, 255, 255], .35).join(',') + ')'; ctx.fillText(app.pct, x, y); ctx.restore(); }
      /* the tags on the lobes' outer edges: laid out first, so that two never cover each other */
      if (full && split > .6) {
        const packed = crowd < 1, roomy = cv.clientWidth >= 480, longest = roomy ? 18 : 13, fs = small ? (packed ? 20 : 25) : packed ? 15 : 17, f1 = '600 ' + fs + 'px Inter, system-ui, sans-serif', f2 = '500 13.5px "JetBrains Mono", monospace', q = fs * .55, lz = fs * 1.3;
        const boxes = lobes.map((L) => { const dx = L.sx - CX, dy = L.sy - CY, dl = Math.hypot(dx, dy) || 1, sub = small || (packed && !(roomy && L.app.calls)) ? '' : L.app.sub, name = packed && L.app.name.length > longest ? L.app.name.slice(0, longest - 1).trim() + '…' : L.app.name, line = roomy && L.app.calls > 0 && L.app.days.length > 1;
          ctx.font = f1; const w1 = ctx.measureText(name).width; ctx.font = f2; const w2 = sub ? ctx.measureText(sub).width : 0, w = Math.max(w1 + lz + q + 17, w2) + 24, h = (sub ? 50 : fs * 1.75) + (line ? 17 : 0);
          return { L, sub, name, line, w1, w, h, x: L.sx + dx / dl * L.sr * .7, y: L.sy + dy / dl * L.sr * .7 }; });
        for (let n = 0; n < 6; n++) for (let i = 0; i < boxes.length; i++) for (let j = i + 1; j < boxes.length; j++) { const p = boxes[i], o = boxes[j], ox = (p.w + o.w) / 2 * word + 6 - Math.abs(p.x - o.x), oy = (p.h + o.h) / 2 * word + 6 - Math.abs(p.y - o.y); if (ox > 0 && oy > 0) { const m = (p.y < o.y ? -1 : 1) * oy / 2; p.y += m; o.y -= m; } }
        for (const { L, sub, name, line, w1, w, h, x, y } of [...boxes].sort((p, o) => p.L.z - o.L.z)) {
          const hot = L.app.hot, edge = Math.min(VW - 2 - w * word / 2, Math.max(2 + w * word / 2, x)), bx = edge - w / 2, by = y - h / 2, y1 = by + (sub || line ? 18 : h / 2);
          ctx.save(); ctx.translate(edge, y); ctx.scale(word, word); ctx.translate(-edge, -y); ctx.globalAlpha = (sel < 0 || sel === L.i ? 1 : .35) * ease((split - .6) / .4); ctx.textBaseline = 'middle'; ctx.textAlign = 'left';
          ctx.fillStyle = light ? 'rgba(255,255,255,.94)' : 'rgba(8,11,28,.86)'; ctx.strokeStyle = hot ? (light ? 'rgba(178,112,10,.75)' : 'rgba(255,196,107,.75)') : 'rgba(' + L.rgb.join(',') + ',' + (L.app.calls ? .7 : .35) + ')'; ctx.lineWidth = small ? 1.8 : 1.2; ctx.beginPath(); ctx.roundRect(bx, by, w, h, 10); ctx.fill(); ctx.stroke();
          const pic = self.logo(L.app.id, light), lx = bx + 11, ly = y1 - lz / 2;
          if (pic) { ctx.save(); if (pic.bare) ctx.drawImage(pic, lx - lz * .14, ly - lz * .14, lz * 1.28, lz * 1.28); else { ctx.beginPath(); ctx.roundRect(lx, ly, lz, lz, lz * .24); ctx.clip(); ctx.drawImage(pic, lx, ly, lz, lz); ctx.strokeStyle = light ? 'rgba(60,72,140,.4)' : 'rgba(160,176,240,.45)'; ctx.lineWidth = 1.5; ctx.stroke(); } ctx.restore(); }
          else { ctx.save(); ctx.strokeStyle = ink3; ctx.lineWidth = small ? 1.8 : 1.2; ctx.setLineDash([3, 3]); ctx.beginPath(); ctx.roundRect(lx + 1, ly + 1, lz - 2, lz - 2, lz * .24); ctx.stroke(); ctx.restore(); }
          ctx.fillStyle = ink; ctx.font = f1; ctx.fillText(name, lx + lz + 8, y1 + .5);
          const qx = lx + lz + 8 + w1 + 9 + q / 2; ctx.beginPath(); ctx.arc(qx, y1, q / 2, 0, 7); if (L.app.calls) { ctx.fillStyle = hot ? (light ? '#D98A12' : '#FFC46B') : light ? '#137A4C' : '#3ECF8E'; ctx.fill(); } else { ctx.strokeStyle = ink3; ctx.stroke(); }
          if (sub) { ctx.fillStyle = hot ? (light ? '#8A5200' : '#FFC46B') : light ? '#3A4060' : '#C3CCE8'; ctx.font = f2; ctx.fillText(sub, bx + 12, by + 38); }
          if (line) spark(L.app.days, bx + 12, by + h - 20, w - 24, 12, L.rgb);
          ctx.restore();
        }
      }
      /* resting on a platform swaps the core for its figures */
      const peek = view === 'platforms' && sel >= 0 && !small; cv.parentElement.classList.toggle('peek', peek);
      if (peek) { const a = APPS[sel], w = 288, h = 128 + 20 * a.top.length, x = CX - w / 2, y = CY - h / 2, rgb = lobes[sel].rgb;
        ctx.save(); ctx.translate(CX, CY); ctx.scale(word, word); ctx.translate(-CX, -CY); ctx.fillStyle = light ? 'rgba(255,255,255,.97)' : 'rgba(9,13,34,.95)'; ctx.strokeStyle = a.tint; ctx.lineWidth = 1.5; ctx.shadowColor = a.tint; ctx.shadowBlur = 24 * S; ctx.beginPath(); ctx.roundRect(x, y, w, h, 14); ctx.fill(); ctx.shadowBlur = 0; ctx.stroke();
        ctx.textBaseline = 'middle'; const put = (s, px, py, font, c, right) => { ctx.font = font; ctx.fillStyle = c; ctx.textAlign = right ? 'right' : 'left'; ctx.fillText(s, px, py); }, L16 = x + 16, R16 = x + w - 16;
        put(a.name, L16, y + 22, '600 16px Inter, system-ui, sans-serif', ink); put(a.rule, L16, y + 42, '500 12.5px Inter, system-ui, sans-serif', light ? a.tint : 'rgb(' + mix(rgb, [255, 255, 255], .3).join(',') + ')'); put(a.sub, L16, y + 64, '500 13px "JetBrains Mono", monospace', ink); put(a.month, R16, y + 22, '500 12.5px Inter, system-ui, sans-serif', ink3, true);
        spark(a.days, L16, y + 78, w - 32, 24, rgb); a.top.forEach(([m, c], j) => { const pic = self.mark(m), y0 = y + 122 + 20 * j; if (pic) { ctx.fillStyle = '#fff'; ctx.beginPath(); ctx.roundRect(L16, y0 - 8, 16, 16, 4); ctx.fill(); ctx.drawImage(pic, L16 + 2, y0 - 6, 12, 12); } put(m.length > 23 ? m.slice(0, 22) + '…' : m, L16 + (pic ? 23 : 0), y + 122 + 20 * j, '500 12.5px "JetBrains Mono", monospace', ink); put(c, R16, y + 122 + 20 * j, '500 12.5px "JetBrains Mono", monospace', ink, true); });
        ctx.restore(); }
      wires(t, full && split > .95, sel, light, view);
    };
    /* the lines out to the panels, on a sheet behind them */
    const place = () => { const lc = self.lc; ends = {}; if (!lc || !lc.clientWidth) return; const o = lc.getBoundingClientRect(), z = o.width / lc.clientWidth || 1, c = cv.getBoundingClientRect();
      ends.orb = [(c.left - o.left) / z, (c.top - o.top) / z, c.width / z / VW];
      lc.parentElement.querySelectorAll('[data-a]').forEach((el) => { const b = el.getBoundingClientRect(); if (!b.width) return; const left = b.left < c.left; ends[el.dataset.a] = [((left ? b.right : b.left) - o.left) / z, (b.top + b.height / 2 - o.top) / z]; });
      const w = Math.round(lc.clientWidth * dpr), h = Math.round(lc.clientHeight * dpr); if (lc.width !== w || lc.height !== h) { lc.width = w; lc.height = h; } lctx = lc.getContext('2d'); };
    const wires = (t, show, sel, light, view) => {
      if (!self.lc || !lctx || !ends.orb) return; lctx.setTransform(1, 0, 0, 1, 0, 0); lctx.clearRect(0, 0, self.lc.width, self.lc.height); if (!show) return; lctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      for (const L of lobes) { const on = sel === L.i; if (view === 'platform' && !on) continue; const e = ends[view === 'platform' ? (L.sx > CX ? 'out' : 'spend') : L.app.home] || (view === 'platforms' && ends.figures); if (!e) continue;
        const [px, py] = e, lx = ends.orb[0] + (L.sx + (px > ends.orb[0] + CX * ends.orb[2] ? 1 : -1) * L.sr * .96) * ends.orb[2], ly = ends.orb[1] + (L.sy - TOP) * ends.orb[2], mx = (px + lx) / 2, hot = L.app.hot, col = hot ? (light ? '178,112,10' : '255,196,107') : L.rgb.join(',');
        lctx.strokeStyle = 'rgba(' + col + ',' + (on ? .9 : sel >= 0 ? .06 : hot ? .4 : .18) + ')'; lctx.lineWidth = on ? 2 : 1; lctx.beginPath(); lctx.moveTo(px, py); lctx.bezierCurveTo(mx, py, mx, ly, lx, ly); lctx.stroke();
        if (hot || on) { const u = (t * .3 + L.i * .37) % 1, v = 1 - u, x = v * v * v * px + 3 * v * u * mx + u * u * u * lx, y = v * v * (v + 3 * u) * py + u * u * (u + 3 * v) * ly; lctx.fillStyle = 'rgba(' + col + ',.95)'; lctx.shadowColor = 'rgb(' + col + ')'; lctx.shadowBlur = 10; lctx.beginPath(); lctx.arc(x, y, 3.2, 0, 6.2832); lctx.fill(); lctx.shadowBlur = 0; } }
    };
    const hit = (e) => { const b = cv.getBoundingClientRect(), x = (e.clientX - b.left) * VW / b.width, y = (e.clientY - b.top) * VH / b.height + TOP; let best = -1, bd = 1e9; for (const L of lobes) { const d = Math.hypot(x - L.sx, y - L.sy); if (d < L.sr * 1.15 && d < bd) { bd = d; best = L.i; } } return best; };
    const move = (e) => { hover = hit(e); cv.style.cursor = hover >= 0 ? 'pointer' : 'default'; }, leave = () => { hover = -1; }, click = (e) => { const i = hit(e); if (i >= 0) self.pick(APPS[i].id); };
    cv.addEventListener('mousemove', move); cv.addEventListener('mouseleave', leave); cv.addEventListener('click', click);
    self.off = () => { cv.removeEventListener('mousemove', move); cv.removeEventListener('mouseleave', leave); cv.removeEventListener('click', click); };
    /* the opening plays once; opening a platform or changing section carries on from there */
    if (self.t0 === null) self.t0 = performance.now() - (self.view === 'platforms' ? 0 : 5000);
    const now = () => mq.matches ? 6 : (performance.now() - self.t0) / 1000;
    let last = 0, gap = 33, frames = 0;
    const loop = (n) => { self.raf = requestAnimationFrame(loop); if (!self.vis || n - last < (mq.matches ? 400 : gap)) return; last = n; if (frames++ % 30 === 0) place(); const a = performance.now(); draw(now()); if (performance.now() - a > 14) gap = Math.min(90, gap + 6); };
    self.ro = new ResizeObserver(() => { size(); place(); draw(now()); }); self.ro.observe(cv);
    self.io = new IntersectionObserver((es) => { self.vis = es.some((e) => e.isIntersecting); }); self.io.observe(cv);
    size(); place(); draw(now()); self.raf = requestAnimationFrame(loop);
  }
}
