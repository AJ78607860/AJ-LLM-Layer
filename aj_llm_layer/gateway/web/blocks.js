/* The Ledgers Lab blocks: short chains of small squares that run along the page's grid behind everything, never over or
   through a panel or any words, and a few
   small copies of the ten by ten block of squares they come from, as in Quadrahelm's sign-in. Kept faint and slow, and still for anyone who asked for less motion. */
'use strict';
const STEP = 22, SQUARE = 11, TAIL = 13;
const BLUES = { dark: [[123, 147, 255], [76, 110, 245], [168, 184, 255]], light: [[76, 110, 245], [58, 90, 224], [112, 72, 232]] };

class Blocks {
  constructor() { this.cv = null; this.raf = 0; this.chains = []; this.busy = []; this.faint = []; this.light = false; }
  attach(cv, light) {
    this.stop(); this.cv = cv; this.light = light; if (!cv || !cv.getContext) return;
    const still = matchMedia('(prefers-reduced-motion: reduce)'), g = cv.getContext('2d'); let last = 0, seen = 0;
    const size = () => { const w = cv.clientWidth, h = cv.clientHeight; if (!w || !h) return; if (cv.width !== w || cv.height !== h) { cv.width = w; cv.height = h; } this.people(w, h); this.look(); this.draw(g); };
    this.ro = new ResizeObserver(size); this.ro.observe(cv); size();
    const loop = (n) => { this.raf = requestAnimationFrame(loop); if (document.hidden || still.matches || n - last < 40) return; if (n - seen > 2000) { seen = n; this.look(); } const dt = Math.min(.1, (n - last) / 1000); last = n; for (const c of this.chains) this.move(c, dt); this.draw(g); };
    this.raf = requestAnimationFrame(loop);
  }
  stop() { cancelAnimationFrame(this.raf); if (this.ro) this.ro.disconnect(); this.ro = null; }
  /* where the page has something to read, so nothing is drawn there; and the circle, where they are only faint */
  look() {
    const o = this.cv.getBoundingClientRect(), at = (e) => { const r = e.getBoundingClientRect(); return [r.left - o.left, r.top - o.top, r.width, r.height]; }, all = (q) => [...document.querySelectorAll(q)].map(at).filter((r) => r[2] && r[3]);
    this.busy = all('.panel, .top > *, .dock, .foot, .key, .tabs, .stats, .pcard, .L > .h1, .L > p, .stage .C > p, .stage .C > div:not(.orb):not(.cards)'); this.faint = all('.orb, .arena');
  }
  /* more room, more chains; the ones already running carry on */
  people(w, h) {
    this.w = Math.ceil(w / STEP); this.h = Math.ceil(h / STEP);
    const want = Math.max(3, Math.min(18, Math.round(w * h / 170000))); this.chains.length = Math.min(this.chains.length, want);
    while (this.chains.length < want) { const c = { hue: this.chains.length % 3, block: this.chains.length % 4 === 1, speed: this.chains.length % 4 === 1 ? 1.2 : 3 + Math.random() * 3.5, part: Math.random(), dir: Math.floor(Math.random() * 4), left: 0, cells: [[2 * Math.floor(Math.random() * this.w / 2), 2 * Math.floor(Math.random() * this.h / 2)]] }; this.chains.push(c); for (let i = 0; i < TAIL * 2; i++) this.step(c); }
  }
  move(c, dt) { c.part += dt * c.speed; while (c.part >= 1) { c.part -= 1; this.step(c); } }
  step(c) {
    const [x, y] = c.cells[0];
    /* turns only where two grid lines cross, and runs off one edge to come back on the other */
    if (x % 2 === 0 && y % 2 === 0 && --c.left <= 0) { c.dir = (c.dir + (Math.random() < .5 ? 1 : 3)) % 4; c.left = 2 + Math.floor(Math.random() * 6); }
    const nx = x + [1, 0, -1, 0][c.dir], ny = y + [0, 1, 0, -1][c.dir], out = nx < -TAIL || ny < -TAIL || nx > this.w + TAIL || ny > this.h + TAIL;
    if (out) { c.cells = [[nx < -TAIL ? 2 * Math.ceil(this.w / 2) : nx > this.w + TAIL ? 0 : 2 * Math.round(nx / 2), ny < -TAIL ? 2 * Math.ceil(this.h / 2) : ny > this.h + TAIL ? 0 : 2 * Math.round(ny / 2)]]; return; }
    c.cells.unshift([nx, ny]); c.cells.length = Math.min(c.cells.length, TAIL + 1);
  }
  draw(g) {
    g.clearRect(0, 0, this.cv.width, this.cv.height);
    for (const c of this.chains) { const col = BLUES[this.light ? 'light' : 'dark'][c.hue].join(',');
      if (c.block && c.cells.length > 1) { const [x, y] = c.cells[0], [px, py] = c.cells[1], X = (px + (x - px) * c.part) * STEP, Y = (py + (y - py) * c.part) * STEP, halo = g.createRadialGradient(X, Y, 0, X, Y, 90);
        halo.addColorStop(0, `rgba(${col},${this.light ? .16 : .3})`); halo.addColorStop(1, `rgba(${col},0)`); g.fillStyle = halo; g.fillRect(X - 90, Y - 90, 180, 180);
        g.fillStyle = `rgba(${col},${this.light ? .4 : .6})`; for (let i = 0; i < 10; i++) for (let j = 0; j < 10; j++) g.fillRect(X - 25 + i * 5, Y - 25 + j * 5, 3.2, 3.2); continue; }
      for (let i = 0; i < c.cells.length - 1; i++) { const [x, y] = c.cells[i], [px, py] = c.cells[i + 1], at = (a, b) => (b + (a - b) * c.part) * STEP, f = 1 - i / TAIL, s = SQUARE * (.55 + .45 * f), X = at(x, px), Y = at(y, py);
        if (!i) { g.fillStyle = `rgba(${col},${this.light ? .10 : .16})`; g.fillRect(X - s * 1.2, Y - s * 1.2, s * 2.4, s * 2.4); }
        g.fillStyle = `rgba(${col},${(this.light ? .42 : .62) * f * f})`; g.fillRect(X - s / 2, Y - s / 2, s, s); } }
    g.globalCompositeOperation = 'destination-out'; g.fillStyle = 'rgba(0,0,0,.35)'; for (const r of this.faint) g.fillRect(...r); g.globalCompositeOperation = 'source-over';
    for (const [x, y, w, h] of this.busy) g.clearRect(x - 3, y - 3, w + 6, h + 6);
  }
}
