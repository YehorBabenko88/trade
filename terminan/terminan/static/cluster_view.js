// The cluster curtain of the terminal: drag the line between the chart and
// the ladder to the left and a footprint (cluster) chart opens over the
// candles, one column per candle at the candle's own x. The ladder can be tied
// to the chart's price scale, so a price sits on the same row in the clusters,
// the tape and the ladder. The current candle fills live from the tape.
// Pure logic: static/cluster_curtain.js. Wiring: static/terminal.js.
// DISPLAY ONLY: no orders are placed from here.
import * as C from './cluster_curtain.js';
import * as P from './cluster_patterns.js';

const KEY = 'terminan.curtain.v2.';
const FOOT_ROW = 13, FOOT_ROWS = 3, EDGE = 22, OPEN_MS = 220, FLASH_MS = 750, TWEEN_MS = 280, APPEAR_MS = 340;
// The lane of the running candle beside the tape, and the time a finished one takes to move to its place.
const LANE = 112, LANE_FIRST = 40, CLOSE_MS = 700;
const CALM = matchMedia('(prefers-reduced-motion: reduce)');
const PATTERN_REFRESH_MS = 30000, PATTERN_PAD = 150;
const REFRESH_MS = 5000, CHART_KICK_MS = 4000, MIN_OPEN_PX = 24, MAX_BUMPS = 4;
const FONT = '"JetBrains Mono","Cascadia Mono",Consolas,ui-monospace,monospace';
const POC = '#f2d14b', LINE = 'rgba(79,209,181,.85)';
// Cell colours are blended over the background here and quantised to a small
// palette of ready strings: opaque fills, no parsing per cell.
const BG = [8, 13, 20], VA_BG = [15, 24, 33], PALETTE = new Map();
const solid = (c, inVA) => {
  const a = Math.round(Math.max(0, Math.min(1, c[3])) * 40), key = ((c[0] * 256 + c[1]) * 256 + c[2]) * 82 + a * 2 + (inVA ? 1 : 0);
  let s = PALETTE.get(key);
  if (!s) {
    const base = inVA ? VA_BG : BG, k = a / 40;
    s = `rgb(${Math.round(base[0] + (c[0] - base[0]) * k)},${Math.round(base[1] + (c[1] - base[1]) * k)},${Math.round(base[2] + (c[2] - base[2]) * k)})`;
    PALETTE.set(key, s);
  }
  return s;
};
const hhmm = ms => new Date(ms).toISOString().slice(11, 16);
const decimalsOf = text => { const s = String(text); const i = s.indexOf('.'); return i < 0 ? 0 : Math.min(12, s.length - i - 1); };

function load(symbol) {
  try { return C.sanitizeCurtain(JSON.parse(localStorage.getItem(KEY + symbol) || 'null')); }
  catch (e) { return C.sanitizeCurtain(null); }
}

/**
 * host: {chart: canvas, wrap: element, tools: element|null, state(), redrawChart(),
 *        loadChart(), ladderFrame(), ladderAgg(), setLadderAgg(n)}
 * state() -> {symbol, tf, tfMs, rows, box, tick, tickText, tape, serverNow, historical, walls}
 */
export function createCurtain(host) {
  const cv = document.createElement('canvas');
  cv.id = 'curtain'; cv.setAttribute('aria-hidden', 'true');
  const split = document.createElement('div');
  split.id = 'curtain-split'; split.className = 'curtain-split'; split.tabIndex = 0;
  split.setAttribute('role', 'separator'); split.setAttribute('aria-orientation', 'vertical');
  split.setAttribute('aria-label', 'Шторка кластеров: перетащите влево, двойной клик — открыть или закрыть');
  split.title = 'Шторка кластеров: тяните влево · двойной клик — открыть/закрыть';
  split.innerHTML = '<i></i>';
  const tip = document.createElement('div');
  tip.id = 'curtain-tip'; tip.setAttribute('role', 'tooltip'); tip.hidden = true;
  tip.style.cssText = 'position:absolute;z-index:30;max-width:340px;padding:7px 9px;pointer-events:none;background:#0d1620;'
    + 'border:1px solid rgba(143,211,255,.35);border-radius:6px;font:12px/1.4 system-ui,sans-serif;color:#d7e3ee';
  host.wrap.append(cv, split, tip);
  const ctx = cv.getContext('2d');
  const stat = document.createElement('canvas'), sctx = stat.getContext('2d');

  const V = {
    symbol: null, settings: C.sanitizeCurtain(null), width: 0, anim: null, drag: null, raf: 0, pw: 0,
    staticKey: '', data: null, live: null, appear: new Map(), knownLast: null, chartKick: 0, tapeFrom: null,
    marks: null, boxes: [], frame: null, closed: null, closing: null, layout: {w: 0, h: 0, dpr: 1, left: 0, top: 0},
    stats: {frames: 0, total: 0, max: 0, times: [], steady: [], rebuild: [], staticRenders: 0, staticTotal: 0, staticMax: 0, fetches: 0},
  };

  // ------------------------------------------------------------ settings
  function save() { try { localStorage.setItem(KEY + V.symbol, JSON.stringify(V.settings)); } catch (e) { /* storage off */ } }
  function symbolChanged(symbol) {
    if (symbol === V.symbol) return;
    V.closed = V.closing = null; V.symbol = symbol; V.settings = load(symbol); V.data = null; V.live = null; V.marks = null; V.boxes = []; tip.hidden = true; V.appear.clear(); V.knownLast = null;
    V.tapeFrom = null; V.staticKey = ''; V.anim = null; V.width = -1;   // the width is set on the next layout
    toolsUI(); schedule();
  }
  function setOpen(open, animate = true) {
    V.settings.open = open; save(); toolsUI(); if (V.settings.tie) host.redrawChart();
    const to = open ? targetWidth() : 0;
    if (animate) V.anim = {from: Math.max(0, V.width), to, t0: performance.now(), dur: OPEN_MS};
    else { V.anim = null; V.width = to; }
    schedule();
  }
  const targetWidth = () => Math.round(Math.max(MIN_OPEN_PX, V.settings.frac * V.pw));

  // ------------------------------------------------------------ toolbar
  function toolsUI() {
    const t = host.tools; if (!t) return;
    if (!t.dataset.built) {
      t.dataset.built = '1';
      t.innerHTML = '<button type="button" id="curtain-toggle" aria-pressed="false" title="Сделки внутри каждой свечи, разложенные по ценам. Ширину меняет вертикальная линия на графике">Кластеры</button>'
        + '<span role="group" class="segments" aria-label="Что показывать в кластерах" id="curtain-modes">'
        + '<button type="button" data-mode="volume" title="Сколько всего прошло на каждой цене">Объём</button><button type="button" data-mode="delta" title="Покупки минус продажи">Дельта</button>'
        + '<button type="button" data-mode="bidask">Продажи и покупки</button><button type="button" data-mode="imbalance" title="Цены, где одна сторона намного сильнее другой">Перевес</button></span>'
        + '<details class="menu" id="curtain-more"><summary>Настройки кластеров</summary><div class="menu-body">'
        + '<label><input type="checkbox" id="curtain-walls"><span>Крупные заявки стакана<small>Линиями поперёк кластеров</small></span></label>'
        + '<label><input type="checkbox" id="curtain-patterns"><span>Паттерны<small>▲ в пользу роста, ▼ в пользу падения. Наведите курсор на метку. Это описание прошлого, а не сигнал к сделке</small></span></label>'
        + '<label><input type="checkbox" id="curtain-zones"><span>Паттерны двух старших таймфреймов<small>Зонами цены, с момента, когда они стали известны</small></span></label>'
        + '<label>Самый мелкий шаг цены <select id="curtain-step" aria-label="Шаг кластеров в тиках">'
        + [1, 2, 4, 5, 10, 20, 25, 50, 100, 200, 500, 1000].map(n => `<option value="${n}">×${n}</option>`).join('') + '</select></label>'
        + '<button type="button" id="curtain-tie" aria-pressed="false" title="Одна цена стоит на одной строке в кластерах, ленте и стакане">Одна шкала со стаканом</button>'
        + '</div></details><span id="curtain-info" class="muted" role="status"></span>';
      t.querySelector('#curtain-toggle').addEventListener('click', () => setOpen(!V.settings.open));
      t.querySelector('#curtain-modes').addEventListener('click', e => {
        const b = e.target.closest('button[data-mode]'); if (!b) return;
        V.settings.mode = b.dataset.mode; save(); toolsUI(); V.staticKey = ''; schedule();
      });
      t.querySelector('#curtain-step').addEventListener('change', e => {
        const n = Number(e.target.value); if (C.NICE.includes(n)) { V.settings.minMult = n; save(); V.staticKey = ''; schedule(); }
      });
      t.querySelector('#curtain-tie').addEventListener('click', () => setTie(!V.settings.tie));
      t.querySelector('#curtain-walls').addEventListener('change', e => { V.settings.walls = e.target.checked; save(); schedule(); });
      for (const k of ['patterns', 'zones']) t.querySelector('#curtain-' + k).addEventListener('change', e => { V.settings[k] = e.target.checked; tip.hidden = true; save(); schedule(); });
    }
    const s = V.settings;
    t.querySelector('#curtain-toggle').setAttribute('aria-pressed', String(s.open));
    for (const b of t.querySelectorAll('#curtain-modes button')) b.setAttribute('aria-pressed', String(b.dataset.mode === s.mode));
    t.querySelector('#curtain-step').value = String(s.minMult);
    t.querySelector('#curtain-tie').setAttribute('aria-pressed', String(s.tie));
    t.querySelector('#curtain-walls').checked = s.walls;
    t.querySelector('#curtain-patterns').checked = s.patterns; t.querySelector('#curtain-zones').checked = s.zones;
  }
  const tying = () => V.settings.tie && V.holds !== false;   // wished, and the ladder can show the candles in view
  function setTie(on) { V.settings.tie = on; save(); toolsUI(); V.staticKey = ''; host.redrawChart(); schedule(); }

  // ------------------------------------------------------------ splitter
  const localX = e => e.clientX - cv.getBoundingClientRect().left;
  split.addEventListener('pointerdown', e => {
    e.preventDefault(); split.setPointerCapture?.(e.pointerId);
    V.drag = {x0: e.clientX, w0: Math.max(0, V.width), moved: false}; V.anim = null;
    split.classList.add('dragging');
  });
  split.addEventListener('pointermove', e => {
    if (!V.drag || !V.pw) return;
    const x = Math.min(V.pw, Math.max(0, localX(e)));
    if (Math.abs(e.clientX - V.drag.x0) > 2) V.drag.moved = true;
    if (!V.drag.moved) return;
    V.width = Math.max(0, V.pw - x); schedule();
  });
  const endDrag = () => {
    if (!V.drag) return;
    const moved = V.drag.moved; V.drag = null; split.classList.remove('dragging');
    if (!moved) return;
    if (V.width < MIN_OPEN_PX) { V.settings.open = false; V.anim = {from: V.width, to: 0, t0: performance.now(), dur: OPEN_MS}; }
    else { V.settings.open = true; V.settings.frac = Math.min(1, Math.max(0.05, V.width / V.pw)); }
    save(); toolsUI(); if (V.settings.tie) host.redrawChart(); schedule();
  };
  split.addEventListener('pointerup', endDrag); split.addEventListener('pointercancel', endDrag);
  split.addEventListener('dblclick', e => { e.preventDefault(); setOpen(!V.settings.open); });
  split.addEventListener('keydown', e => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setOpen(!V.settings.open); return; }
    const d = e.key === 'ArrowLeft' ? 24 : e.key === 'ArrowRight' ? -24 : 0; if (!d || !V.pw) return;
    e.preventDefault(); V.anim = null;
    V.width = Math.max(0, Math.min(V.pw, Math.max(0, V.width) + d));
    V.settings.open = V.width >= MIN_OPEN_PX; if (V.settings.open) V.settings.frac = V.width / V.pw;
    save(); toolsUI(); schedule();
  });

  // ------------------------------------------------------------ data
  function tickOf(st) {
    if (st.tick > 0) return {tick: st.tick, text: st.tickText || String(st.tick)};
    // Without the instrument tick: the finest decimal of the candles.
    let dp = 0;
    for (const r of st.rows.slice(-50)) for (const k of ['o', 'h', 'l', 'c']) dp = Math.max(dp, decimalsOf(r[k]));
    return {tick: 10 ** -dp, text: dp ? (10 ** -dp).toFixed(dp) : '1'};
  }
  function dataFor(st) {
    const {tick, text} = tickOf(st);
    const base = st.symbol + '|' + st.tf + '|' + text;
    if (!V.data || V.data.base !== base) {
      const fm = C.fetchMult(st.rows.slice(-200), tick);
      V.data = {base, tick, tickText: text, dp: decimalsOf(text), fm, bumps: 0, cols: new Map(), fetched: new Set(), covered: null,
        version: 0, busy: false, refreshAt: 0, failures: 0, error: null};
      V.live = null; V.staticKey = '';
    }
    return V.data;
  }
  async function fetchWindow(st, d, endT, limit) {
    d.busy = true; V.stats.fetches++;
    const q = new URLSearchParams({symbol: st.symbol, timeframe: st.tf, limit: String(limit),
      step: (d.tick * d.fm).toFixed(d.dp)});
    if (endT != null) q.set('end_ms', String(endT));
    const base = d.base;
    try {
      const r = await fetch('/api/footprint-candles?' + q, {cache: 'no-store', signal: AbortSignal.timeout(15000)});
      const v = await r.json();
      if (V.data !== d || d.base !== base) return;
      if (!r.ok) throw Error(v && v.error || 'HTTP ' + r.status);
      if (v.state === 'GRID_REFUSED') {
        // Too many levels for this step: a coarser one (bounded number of tries).
        if (d.bumps < MAX_BUMPS) { d.bumps++; d.fm = C.niceAtLeast(d.fm * 4); d.cols.clear(); d.fetched.clear(); d.version++; }
        d.error = 'Grid отказал (шаг ×' + d.fm + ')'; return;
      }
      if (v.state !== 'OK') { d.error = v.state === 'NOT_CONFIGURED' ? 'Grid не настроен' : v.state; d.failures++; return; }
      if (v.trading_authorized !== false) throw Error('contract');
      const tfMs = st.tfMs;
      // Archived candles have coarser levels: the whole view takes their step and asks again.
      const cell = Math.round(Number(v.cell_step) / d.tick);
      if (cell > d.fm && d.bumps < MAX_BUMPS) { d.bumps++; d.fm = cell; d.cols.clear(); d.fetched.clear(); d.version++; d.refreshAt = 0; return; }
      if (Number.isFinite(v.start_ms) && Number.isFinite(v.end_ms)) for (let t = v.start_ms; t < v.end_ms; t += tfMs) d.fetched.add(t);
      if (endT != null) for (let t = endT - limit * tfMs; t < endT; t += tfMs) d.fetched.add(t);
      let changed = false;
      for (const c of v.candles) {
        const levels = C.levelsFromCells(c.levels, d.tick);
        const sig = [...levels].map(([u, x]) => u + ':' + x.buy + ':' + x.sell).join(',');
        const prev = d.cols.get(c.t);
        if (!prev || prev.sig !== sig) { d.cols.set(c.t, {levels, sig}); changed = true; }
      }
      if (endT == null && Number.isFinite(v.covered_through_ms) && v.covered_through_ms !== d.covered) { d.covered = v.covered_through_ms; changed = true; }
      if (changed) d.version++;
      d.error = null; d.failures = 0;
    } catch (e) {
      if (V.data === d) { d.failures++; d.error = 'кластеры недоступны: ' + e.message; }
    } finally {
      d.busy = false;
      if (V.data === d) schedule();
    }
  }
  // Ask for what the visible columns lack, and refresh the newest two candles.
  function ensureData(st, d, geo) {
    if (d.busy || !st.symbol || !st.rows.length || d.failures > 3 && performance.now() < d.refreshAt) return;
    const now = performance.now();
    if (!st.historical && now >= d.refreshAt) {
      d.refreshAt = now + REFRESH_MS * (d.failures ? 2 ** Math.min(d.failures, 4) : 1);
      return void fetchWindow(st, d, null, 2);
    }
    const missing = [];
    for (let i = geo.box.start; i < geo.box.end; i++) {
      const r = st.rows[i]; if (!r || d.fetched.has(r.t)) continue;
      if (geo.box.xAt(i) + geo.box.dx / 2 < geo.reachX) continue;
      missing.push(r.t);
    }
    if (!missing.length) return;
    const hi = Math.max(...missing), lo = Math.max(Math.min(...missing), hi - 199 * st.tfMs);
    fetchWindow(st, d, hi + st.tfMs, Math.round((hi - lo) / st.tfMs) + 1);
  }

  // ------------------------------------------------------------ patterns
  async function ensurePatterns(st, geo) {
    const M = V.marks, now = performance.now(), rows = st.rows, {start, end} = geo.box;
    const from = rows[start]?.t, to = rows[end - 1]?.t + st.tfMs;
    if (!(to > from)) return;
    const same = M && M.symbol === st.symbol && M.tf === st.tf;
    if (same && (M.busy || now < M.retryAt || (from >= M.from && to <= M.to && now < M.freshTill))) return;
    const m = V.marks = {symbol: st.symbol, tf: st.tf, from: rows[Math.max(0, start - PATTERN_PAD)].t,
      to: rows[Math.min(rows.length, end + PATTERN_PAD) - 1].t + st.tfMs, busy: true, retryAt: 0, freshTill: 0,
      events: same ? M.events : [], stats: same ? M.stats : [], own: same ? M.own : null, zoneBars: same ? M.zoneBars : 0,
      by: same ? M.by : new Map(), error: null, failures: same ? M.failures : 0};
    try {
      const q = new URLSearchParams({symbol: st.symbol, timeframe: st.tf, start_ms: String(m.from), end_ms: String(m.to)});
      const r = await fetch('/api/cluster-patterns?' + q, {cache: 'no-store', signal: AbortSignal.timeout(15000)});
      const v = await r.json();
      if (!r.ok || v.state !== 'OK' || v.trading_authorized !== false) throw Error(v.error || v.state || 'HTTP ' + r.status);
      m.events = v.events; m.stats = v.stats; m.own = v.own; m.zoneBars = v.zone_bars; m.by = P.markers(v.events, v.own);
      m.failures = 0; m.freshTill = performance.now() + PATTERN_REFRESH_MS;
    } catch (e) { m.failures++; m.error = 'паттерны недоступны: ' + e.message; m.retryAt = performance.now() + 5000 * 2 ** Math.min(m.failures, 4); }
    finally { m.busy = false; if (V.marks === m) schedule(); }
  }
  const UP = '#5be3ab', DOWN = '#ff8299';
  function drawPatterns(g, st, geo) {
    V.boxes = [];
    const M = V.marks, {box, footTop, xL} = geo; if (!M || M.symbol !== st.symbol || M.tf !== st.tf) return;
    const rows = st.rows, dp = geo.d.dp;
    g.save(); g.beginPath(); g.rect(xL, 0, box.pw - xL, footTop); g.clip(); g.textBaseline = 'middle';
    if (V.settings.zones) {
      const t0 = rows[box.start].t, x = t => box.xAt(box.start) - box.dx / 2 + (t - t0) / st.tfMs * box.dx;
      const seen = new Set();
      for (const z of P.zones(M.events, M.own, M.zoneBars, {from: t0, to: rows[box.end - 1].t + st.tfMs, lo: box.lo, hi: box.hi})) {
        const a = Math.max(xL, x(z.from)), b = Math.min(box.pw, x(z.to)); if (b - a < 2) continue;
        const top = box.y(z.hi), h = Math.max(2, box.y(z.lo) - top), rgb = z.dir > 0 ? '91,227,171' : '255,130,153';
        g.fillStyle = `rgba(${rgb},${h > 2 ? .10 : .6})`; g.fillRect(a, top - (h > 2 ? 0 : 1), b - a, h);
        g.strokeStyle = `rgba(${rgb},.45)`; g.lineWidth = 1; if (h > 2) g.strokeRect(a + .5, top + .5, b - a - 1, h - 1);
        V.boxes.push({x: a, y: top - 3, w: b - a, h: h + 6, list: [z.e]});
        const slot = Math.round(top / 11) + '|' + Math.round(b / 90);       // one label per place
        if (seen.has(slot)) continue; seen.add(slot);
        g.font = '9px ' + FONT; g.textAlign = 'right'; g.fillStyle = `rgba(${rgb},.95)`;
        g.fillText(`${z.dir > 0 ? '▲' : '▼'}${z.e.tf} ${P.PATTERNS[z.e.pattern][0]}`, b - 3, top + h / 2 - (h < 12 ? 7 : 0));
      }
    }
    // The running cluster stays clean: its candle has no finished patterns yet.
    if (V.settings.patterns) for (let i = box.start; i < box.end - (box.lane ? 1 : 0); i++) {
      const m = M.by.get(rows[i].t), X = box.xAt(i); if (!m || X + box.dx / 2 < xL) continue;
      for (const [list, up] of [[m.up, true], [m.down, false]]) {
        if (!list.length) continue;
        const edge = box.y(Number(up ? rows[i].l : rows[i].h)), s = Math.max(3, Math.min(6, box.dx * .22)), k = up ? 1 : -1;
        const y = Math.max(s + 2, Math.min(footTop - s - 2, edge + k * 5));
        g.fillStyle = up ? UP : DOWN; g.strokeStyle = '#080d14'; g.lineWidth = 2;
        g.beginPath(); g.moveTo(X, y); g.lineTo(X - s, y + k * s * 1.4); g.lineTo(X + s, y + k * s * 1.4); g.closePath(); g.stroke(); g.fill();
        const text = P.markerText(list, box.dx - 2), ty = y + k * (s * 1.4 + 7);
        if (text) { g.font = '9px ' + FONT; g.textAlign = 'center'; g.lineWidth = 3; g.strokeText(text, X, ty); g.fillText(text, X, ty); }
        // The price each pattern is about, as a short tick on the column.
        for (const e of list) { const py = Math.round(box.y(e.price)); g.fillRect(X - box.dx / 2 + 1, py, Math.max(3, box.dx * .16), 1.5); }
        const h = s * 1.4 + (text ? 14 : 2);
        V.boxes.push({x: X - Math.max(s, box.dx / 2 - 1), y: up ? y : y - h, w: 2 * Math.max(s, box.dx / 2 - 1), h, list});
      }
    }
    g.restore();
    V.priceText = p => Number(p).toFixed(dp);
  }
  host.chart.addEventListener('pointermove', e => {
    const r = cv.getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top;
    const b = V.width > 0.5 && !V.drag ? P.hit(V.boxes, x, y) : null;
    if (!b) { tip.hidden = true; return; }
    if (tip.box !== b) {
      tip.box = b; tip.replaceChildren();
      for (const l of P.lines(b.list, V.marks ? V.marks.stats : [], V.priceText)) {
        const head = document.createElement('b'), body = document.createElement('div');
        head.textContent = l.head; head.style.color = l.dir > 0 ? UP : DOWN;
        body.textContent = l.text + (l.past ? ' · ' + l.past : ''); body.style.marginBottom = '4px'; tip.append(head, body);
      }
    }
    tip.hidden = false;
    const left = parseFloat(cv.style.left || '0'), top = parseFloat(cv.style.top || '0');
    tip.style.left = left + Math.max(0, Math.min(x + 14, V.layout.w - tip.offsetWidth - 4)) + 'px';
    tip.style.top = top + Math.max(0, y + 16 + tip.offsetHeight > V.layout.h ? y - tip.offsetHeight - 12 : y + 16) + 'px';
  });
  host.chart.addEventListener('pointerleave', () => { tip.hidden = true; });

  // ------------------------------------------------------------ live candle
  function updateLive(st, d, geo, now) {
    if (st.historical || !st.rows.length) { V.live = null; return; }
    const tfMs = st.tfMs, current = Math.floor(st.serverNow / tfMs) * tfMs, lane = geo.box.lane > 0;
    const last = st.rows[st.rows.length - 1];
    // In the lane the last candle stays until the chart has the next one, so the place is never empty.
    const t = lane && last.t + tfMs === current ? last.t : current;
    // A trade of a candle the chart does not have yet: reload the chart (throttled).
    if ((last.t < current || last.tape) && st.newest >= current && now - V.chartKick > (last.tape ? 3 : 1) * CHART_KICK_MS) { V.chartKick = now; host.loadChart(); }
    const idx = last.t === t ? st.rows.length - 1 : -1;
    if (idx < 0) { V.live = null; return; }
    const stored = d.cols.get(t)?.levels || new Map();
    const covered = d.covered;
    const sig = t + '|' + d.version + '|' + geo.mult + '|' + st.tape.length + '|' + (st.tape[st.tape.length - 1]?.t ?? 0);
    const L = V.live && V.live.t === t ? V.live : null;
    if (L && L.sig === sig) { L.idx = idx; return; }
    if (lane && V.live && V.live.t === t - tfMs && V.live.stats.levels.length) {
      V.closed = {t: V.live.t, stats: V.live.stats, mult: V.live.mult};
      V.closing = CALM.matches ? null : {t: V.live.t, t0: now, shift: V.startT != null && st.rows[geo.box.start]?.t > V.startT};
    }
    const merged = C.mergeLive(stored, {coveredThrough: covered, start: t, end: t + tfMs, trades: st.tape, tick: d.tick});
    const display = C.aggregateLevels(merged.levels, geo.mult);
    const stats = C.columnStats(display, geo.mult);
    const next = {t, idx, sig, mult: geo.mult, display, stats, added: merged.added,
      tweens: L && L.mult === geo.mult ? L.tweens : new Map(), flashes: L && L.mult === geo.mult ? L.flashes : new Map(),
      poc: L ? L.poc : null,
      partial: V.tapeFrom != null && V.tapeFrom > Math.max(t, covered ?? -Infinity) + 1000};
    if (L && L.mult === geo.mult) {
      for (const ch of C.diffLevels(L.display, display)) {
        if (ch.to <= ch.from) continue;
        const cur = C.tweenAt(L.tweens.get(ch.u), now) ?? ch.from;
        next.tweens.set(ch.u, {from: cur, to: ch.to, t0: now, dur: TWEEN_MS});
        next.flashes.set(ch.u, now);
      }
    } else if (!L) {
      if (V.knownLast != null && t > V.knownLast && !lane) V.appear.set(t, now);   // a new candle: its column slides in
    }
    if (stats.poc != null) {
      const old = next.poc;
      if (!old) next.poc = {from: stats.poc, to: stats.poc, t0: now, dur: TWEEN_MS};
      else if (old.to !== stats.poc) next.poc = {from: C.tweenAt(old, now), to: stats.poc, t0: now, dur: TWEEN_MS};
    }
    V.knownLast = Math.max(V.knownLast ?? t, t);
    V.live = next;
  }

  // ------------------------------------------------------------ geometry
  function geometry(st, d) {
    const box = st.box;
    if (!box) return null;
    const pxPerPrice = (box.ph - 12) / (box.hi - box.lo);
    const frame = tying() ? host.ladderFrame() : null;
    const ladderAgg = frame ? frame.agg : 1;
    const base = C.lcm(d.fm, ladderAgg);
    // At most about a third of a typical candle per level, so a column keeps a few levels.
    const spans = st.rows.slice(box.start, box.end).map(r => (Number(r.h) - Number(r.l)) / d.tick).filter(Number.isFinite).sort((a, b) => a - b);
    const typical = spans.length ? spans[spans.length >> 1] : 0;
    const dm = C.displayMult({base, minMult: V.settings.minMult, tick: d.tick, pxPerPrice, maxMult: Math.max(base, typical / 3)});
    const footTop = box.ph - FOOT_ROWS * FOOT_ROW;
    const xL = box.pw - Math.max(0, Math.min(box.pw, V.width));
    const reach = box.pw - Math.max(V.width, V.anim ? V.anim.to : 0, V.settings.open ? targetWidth() : 0);
    return {box, pxPerPrice, mult: dm.mult, text: dm.text && box.dx >= 24, canText: dm.text, levelPx: dm.px, rowTicks: frame ? ladderAgg : 1,
      footTop, xL, reachX: reach, tie: !!frame, frame};
  }

  // ------------------------------------------------------------ drawing
  function drawColumn(g, i, st, geo, row, opt) {
    const {box, footTop} = geo;
    const rect = opt.rect || C.columnRect(i, box), lane = opt.lane === true;
    if (rect.left > box.pw || rect.left + rect.width < 0 || !st.levels.length) return null;
    let left = rect.left, width = rect.width;
    if (opt.appear != null) { const k = C.easeOutCubic(opt.appear); left += width * (1 - k); width *= k; g.globalAlpha = 0.35 + 0.65 * k; }
    const band = u => C.levelBand(u, geo.mult, geo.d.tick, box.y, geo.rowTicks);
    // Value area: a subtle band and a thin bar on the left edge.
    let colTop = Infinity, colBottom = -Infinity;
    if (st.vaLo != null && !opt.onlyText) {
      const a = band(st.vaHi), b = band(st.vaLo);
      g.fillStyle = 'rgba(143,211,255,.055)'; g.fillRect(left, a.top, width, b.bottom - a.top);
      g.fillStyle = 'rgba(143,211,255,.5)'; g.fillRect(left, a.top, 1.5, b.bottom - a.top);
    }
    const text = opt.text !== false && geo.canText && width >= 24, fontPx = lane ? 11 : geo.levelPx >= 16 ? 10 : 9, charPx = fontPx * 0.6;
    if (text) g.font = fontPx + 'px ' + FONT;
    const cells = opt.cells;
    for (const l of st.levels) {
      const b = band(l.u);
      colTop = Math.min(colTop, b.top); colBottom = Math.max(colBottom, b.bottom);
      if (!opt.all && (b.bottom < 0 || b.top > footTop)) continue;
      const vol = opt.vol ? opt.vol(l) : l.vol;
      const shown = vol === l.vol ? l : {...l, vol, delta: l.delta * (l.vol ? vol / l.vol : 1), buy: l.buy * (l.vol ? vol / l.vol : 1), sell: l.sell * (l.vol ? vol / l.vol : 1)};
      const h = Math.max(1, b.bottom - b.top - (geo.levelPx >= 4 ? 1 : 0));
      if (opt.onlyText) {
        if (text && h >= C.MIN_TEXT_PX - 1) {
          const s = C.fits(C.cellText(shown, geo.settings.mode), width, charPx);
          if (s) { const color = st.maxVol > 0 && l.vol / st.maxVol > 0.45 ? '#f4fbff' : '#b8c7d6'; if (g.fillStyle !== color) g.fillStyle = color; g.fillText(s, left + width / 2, b.top + h / 2 + 0.5); }
        }
        continue;
      }
      const inVA = st.vaLo != null && l.u >= st.vaLo && l.u <= st.vaHi;
      if (lane && geo.settings.mode === 'volume') {
        // The running cluster fills up: sold and bought grow from the left, on one scale.
        const k = st.maxVol > 0 ? (width - 2) / st.maxVol : 0;
        g.fillStyle = solid([...C.RED, .72], inVA); g.fillRect(left + 1, b.top, shown.sell * k, h);
        g.fillStyle = solid([...C.GREEN, .72], inVA); g.fillRect(left + 1 + shown.sell * k, b.top, shown.buy * k, h);
      } else if (geo.settings.mode === 'bidask') {
        const kb = st.maxSide > 0 ? shown.buy / st.maxSide : 0, ks = st.maxSide > 0 ? shown.sell / st.maxSide : 0;
        g.fillStyle = solid([...C.RED, 0.06 + 0.6 * ks], inVA); g.fillRect(left, b.top, width / 2, h);
        g.fillStyle = solid([...C.GREEN, 0.06 + 0.6 * kb], inVA); g.fillRect(left + width / 2, b.top, width - width / 2, h);
      } else {
        const c = C.cellColor(shown, st, geo.settings.mode);
        g.fillStyle = solid(c, inVA); g.fillRect(left, b.top, width, h);
      }
      if (opt.flash) {
        const f = opt.flash(l.u);
        if (f > 0) { g.fillStyle = `rgba(255,255,255,${(0.42 * f).toFixed(3)})`; g.fillRect(left, b.top, lane && geo.settings.mode === 'volume' && st.maxVol > 0 ? 1 + (width - 2) * vol / st.maxVol : width, h); }
      }
      if (text && h >= C.MIN_TEXT_PX - 1) {
        const s = C.fits(C.cellText(shown, geo.settings.mode), width, charPx);
        if (s) {
          const strong = lane || st.maxVol > 0 && l.vol / st.maxVol > 0.45;
          const color = strong ? '#f4fbff' : '#b8c7d6';
          if (g.fillStyle !== color) g.fillStyle = color;
          g.fillText(s, left + width / 2, b.top + h / 2 + 0.5);
        }
      }
      if (cells) cells.push({u: l.u, top: b.top, bottom: b.bottom, mid: b.mid, vol});
    }
    if (opt.onlyText) return null;
    // Stacked imbalances: bright bars, buys on the right edge, sells on the left.
    for (const run of st.imbalance.runs) {
      const a = band(run.to), b = band(run.from);
      g.fillStyle = run.side === 'buy' ? 'rgba(80,240,170,.95)' : 'rgba(255,105,130,.95)';
      g.fillRect(run.side === 'buy' ? left + width - 3 : left, a.top, 3, b.bottom - a.top);
    }
    // POC: a framed level (animated on the live column).
    let pocY = null;
    if (st.poc != null) {
      const u = opt.pocU != null ? opt.pocU : st.poc;
      const b = C.levelBand(u, geo.mult, geo.d.tick, box.y, geo.rowTicks);
      pocY = b.mid;
      g.strokeStyle = POC; g.lineWidth = 1.5;
      g.strokeRect(left + 0.75, b.top + 0.75, Math.max(1, width - 1.5), Math.max(1, b.bottom - b.top - 1.5));
    }
    // A thin frame in the colour of the candle's direction.
    if (row && Number.isFinite(colTop)) {
      const up = Number(row.c) >= Number(row.o);
      g.strokeStyle = up ? 'rgba(38,185,143,.7)' : 'rgba(239,95,111,.7)'; g.lineWidth = 1;
      g.strokeRect(Math.round(left) + 0.5, Math.max(-1, colTop) + 0.5, Math.max(1, Math.round(width) - 1), Math.min(footTop, colBottom) - Math.max(-1, colTop) - 1);
    }
    g.globalAlpha = 1;
    return {x: rect.center, y: pocY};
  }
  function drawFooter(g, i, st, geo, row, partial) {
    const {box, footTop} = geo, rect = C.columnRect(i, box);
    if (rect.left > box.pw || rect.left + rect.width < 0) return;
    const w = rect.width, cx = rect.center, small = w < 30, charPx = 5.4;
    const d = st.delta;
    g.fillStyle = d > 0 ? 'rgba(47,196,136,.32)' : d < 0 ? 'rgba(224,82,106,.32)' : 'rgba(120,140,160,.15)';
    g.fillRect(rect.left, footTop + FOOT_ROW + 1, w, FOOT_ROW - 2);
    if (small) return;
    g.font = '9px ' + FONT;
    const v = C.fits(C.formatVolume(st.vol) + (partial ? '≈' : ''), w, charPx);
    g.fillStyle = '#aebccb'; if (v) g.fillText(v, cx, footTop + FOOT_ROW / 2 + 0.5);
    const dt = C.fits((d > 0 ? '+' : '') + C.formatVolume(d), w, charPx);
    g.fillStyle = d > 0 ? '#8ff0c8' : d < 0 ? '#ff9fac' : '#aebccb'; if (dt) g.fillText(dt, cx, footTop + FOOT_ROW * 1.5 + 0.5);
    const tt = C.fits(hhmm(row.t), w, charPx);
    g.fillStyle = '#6f8396'; if (tt) g.fillText(tt, cx, footTop + FOOT_ROW * 2.5 + 0.5);
  }
  function footerBase(g, geo) {
    const {box, footTop} = geo;
    g.fillStyle = '#0a1119'; g.fillRect(0, footTop, box.pw, box.ph - footTop);
    g.fillStyle = '#1d2a38'; g.fillRect(0, footTop, box.pw, 1);
  }
  const statsCache = new Map();
  function statsFor(d, t, mult) {
    const key = t + '|' + mult + '|' + d.version;
    let s = statsCache.get(key);
    if (!s) {
      const col = d.cols.get(t), c = V.closed;
      // Until Grid has stored the finished candle, it stays as the lane has counted it.
      if (c && c.t === t && c.mult === mult && !(d.covered >= t + host.state().tfMs && col)) return c.stats;
      if (!col) return null;
      if (statsCache.size > 600) statsCache.clear();
      s = C.columnStats(C.aggregateLevels(col.levels, mult), mult);
      statsCache.set(key, s);
    }
    return s;
  }
  // Closed columns, the POC trail between them and their footer: drawn once
  // per view into an offscreen canvas and copied on every frame.
  function renderStatic(st, geo, liveIdx) {
    const t0 = performance.now();
    const {w, h, dpr} = V.layout, {box} = geo;
    if (stat.width !== cv.width || stat.height !== cv.height) { stat.width = cv.width; stat.height = cv.height; }
    const g = sctx;
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.fillStyle = '#080d14'; g.fillRect(0, 0, box.pw, box.ph);   // opaque: no clear needed
    g.textAlign = 'center'; g.textBaseline = 'middle';
    g.save(); g.beginPath(); g.rect(0, 0, box.pw, geo.footTop); g.clip();
    const trail = [];
    for (let i = box.start; i < box.end; i++) {
      if (i === liveIdx || st.rows[i].t === V.closing?.t) { trail.push(null); continue; }
      const row = st.rows[i], s = statsFor(geo.d, row.t, geo.mult);
      if (!s || !s.levels.length) { trail.push(null); continue; }
      trail.push(drawColumn(g, i, s, geo, row, {text: false}));
    }
    drawTrail(g, trail);
    g.restore();
    footerBase(g, geo);
    for (let i = box.start; i < box.end; i++) {
      if (i === liveIdx || st.rows[i].t === V.closing?.t) continue;
      const row = st.rows[i], s = statsFor(geo.d, row.t, geo.mult);
      if (s) drawFooter(g, i, s, geo, row, false);
    }
    // Cell texts follow over the next frames, newest columns first, within a
    // time budget per frame: no frame stalls on thousands of labels.
    V.textQueue = [];
    if (geo.text) for (let i = box.end - 1; i >= box.start; i--) if (i !== liveIdx && st.rows[i].t !== V.closing?.t) V.textQueue.push(i);
    V.trailTail = trail.length ? trail[trail.length - (liveIdx >= box.start && liveIdx < box.end ? 2 : 1)] : null;
    const ms = performance.now() - t0, S = V.stats;
    S.staticRenders++; S.staticTotal += ms; S.staticMax = Math.max(S.staticMax, ms); S.staticLast = ms;
  }
  function drainText(st, geo, budgetMs) {
    const t0 = performance.now(), {dpr} = V.layout, g = sctx, {box} = geo;
    g.setTransform(dpr, 0, 0, dpr, 0, 0); g.textAlign = 'center'; g.textBaseline = 'middle';
    g.save(); g.beginPath(); g.rect(0, 0, box.pw, geo.footTop); g.clip();
    let n = 0;
    while (V.textQueue.length && (n === 0 || performance.now() - t0 < budgetMs)) {
      const i = V.textQueue.shift(), row = st.rows[i], s = row && statsFor(geo.d, row.t, geo.mult);
      if (s && s.levels.length) drawColumn(g, i, s, geo, row, {onlyText: true});
      n++;
    }
    g.restore();
    const ms = performance.now() - t0; V.stats.textMs = (V.stats.textMs || 0) + ms;
  }
  function drawTrail(g, pts) {
    g.strokeStyle = 'rgba(242,209,75,.85)'; g.lineWidth = 2.5; g.lineJoin = 'round'; g.lineCap = 'round';
    g.beginPath(); let down = false;
    for (const p of pts) {
      if (!p || p.y == null) { down = false; continue; }
      if (down) g.lineTo(p.x, p.y); else g.moveTo(p.x, p.y);
      down = true;
    }
    g.stroke();
  }
  function drawWalls(g, st, geo) {
    if (!V.settings.walls || !st.walls) return;
    g.font = '9px ' + FONT; g.textAlign = 'right';
    for (const wl of st.walls) {
      const y = geo.box.y(wl.price); if (!(y >= 0 && y <= geo.footTop)) continue;
      g.strokeStyle = wl.side === 'asks' ? 'rgba(255,159,172,.75)' : 'rgba(143,240,200,.75)';
      g.setLineDash([6, 3]); g.lineWidth = 1.5; g.beginPath(); g.moveTo(geo.xL, Math.round(y) + 0.5); g.lineTo(geo.box.pw, Math.round(y) + 0.5); g.stroke();
      g.setLineDash([]);
      g.fillStyle = '#ffd24a'; g.fillText('▮ ' + C.formatVolume(wl.qty) + (wl.ratio ? ' ×' + Math.round(wl.ratio) : ''), geo.box.pw - 4, y - 6);
    }
    g.textAlign = 'center';
  }

  function layout() {
    const chart = host.chart;
    const w = chart.clientWidth, h = chart.clientHeight, dpr = Math.min(devicePixelRatio || 1, 2);
    const L = V.layout;
    if (L.w !== w || L.h !== h || L.dpr !== dpr) {
      L.w = w; L.h = h; L.dpr = dpr;
      cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr);
      cv.style.left = chart.offsetLeft + chart.clientLeft + 'px'; cv.style.top = chart.offsetTop + chart.clientTop + 'px';
      cv.style.width = w + 'px'; cv.style.height = h + 'px';
      V.staticKey = '';
    }
  }

  function frame() {
    V.raf = 0;
    const t0 = performance.now();
    layout();
    const st = host.state(), box = st.box, {w, h, dpr} = V.layout;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, w, h);
    if (st.symbol !== V.symbol) symbolChanged(st.symbol);
    V.pw = box ? box.pw : 0;
    if (V.width < 0) V.width = V.settings.open && V.pw ? targetWidth() : 0;
    if (V.anim) {
      const k = (t0 - V.anim.t0) / V.anim.dur;
      V.width = V.anim.from + (V.anim.to - V.anim.from) * C.easeOutCubic(k);
      if (k >= 1) { V.width = V.anim.to; V.anim = null; }
    }
    // Open and at rest: the width follows the chart's width (stored as a fraction).
    if (V.settings.open && !V.drag && !V.anim && V.pw) V.width = targetWidth();
    else if (!V.settings.open && !V.drag && !V.anim) V.width = 0;
    placeSplit(box);
    V.frame = null;
    if (!box || !st.rows.length) return finish(t0, false);
    // Chart rows can be replaced by an HTTP response before its coalesced
    // canvas paint. Never place the new live column on the previous geometry.
    if (box.rowCount != null && (box.rowCount !== st.rows.length || box.lastTime !== st.rows.at(-1)?.t)) {
      V.live = null;
      return finish(t0, true);
    }
    const d = dataFor(st);
    if (d.fm !== V.toldStep) { V.toldStep = d.fm; setTimeout(() => host.stepKnown?.(), 0); }
    const geo = geometry(st, d); geo.d = d; geo.settings = V.settings;
    if (V.width > 0.5 || V.settings.open) ensureData(st, d, geo);
    if (V.width > 0.5 && (V.settings.patterns || V.settings.zones)) ensurePatterns(st, geo);
    updateLive(st, d, geo, t0);
    V.startT = st.rows[box.start]?.t;
    if (V.closing && (!box.lane || t0 - V.closing.t0 >= CLOSE_MS)) V.closing = null;
    if (V.width <= 0.5) { info(st, d, geo); return finish(t0, !!V.anim); }
    const L = V.live, liveIdx = L ? L.idx : -1;
    const key = [box.start, box.end, box.dx.toFixed(3), box.hi, box.lo, box.pw, box.ph, geo.mult, geo.rowTicks, geo.text,
      V.settings.mode, d.version, d.base, d.fm, liveIdx, w, h, dpr, box.lane, V.closing?.t].join('|');
    if (key !== V.staticKey) { renderStatic(st, geo, liveIdx); V.staticKey = key; V.rebuilt = true; }
    else if (V.textQueue && V.textQueue.length) drainText(st, geo, 3);
    let busy = !!V.anim || !!V.drag || !!(V.textQueue && V.textQueue.length) || !!V.closing;
    const gone = V.closing, moved = gone ? C.easeOutCubic((t0 - gone.t0) / CLOSE_MS) : 1;
    const slide = gone && gone.shift ? Math.round(box.dx * (1 - moved) * dpr) : 0;   // the older columns make room
    ctx.save(); ctx.beginPath(); ctx.rect(geo.xL, 0, box.pw - geo.xL, box.ph); ctx.clip();
    // Only the part under the curtain is copied.
    const sx = Math.max(0, Math.floor(geo.xL * dpr)), sw = Math.max(1, Math.ceil(box.pw * dpr) - sx), sh = Math.ceil(box.ph * dpr);
    ctx.setTransform(1, 0, 0, 1, 0, 0); ctx.drawImage(stat, sx, 0, sw, sh, sx + slide, 0, sw, sh); ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
    const cells = [];
    let livePoint = null;
    // The finished candle leaves the lane for its place among the others.
    const goneIdx = gone ? st.rows.findIndex(r => r.t === gone.t) : -1;
    if (goneIdx >= 0 && V.closed.mult === geo.mult) {
      const a = C.columnRect(liveIdx, box), b = C.columnRect(goneIdx, box), mix = (p, q) => p + (q - p) * moved;
      ctx.save(); ctx.beginPath(); ctx.rect(0, 0, box.pw, geo.footTop); ctx.clip();
      drawColumn(ctx, goneIdx, V.closed.stats, geo, st.rows[goneIdx], {rect: {left: mix(a.left, b.left), width: mix(a.width, b.width), center: mix(a.center, b.center)}});
      ctx.restore();
    }
    if (L && liveIdx >= box.start && liveIdx < box.end) {
      const ap = V.appear.get(L.t), appear = ap != null ? (t0 - ap) / APPEAR_MS : null;
      if (appear != null && appear >= 1) V.appear.delete(L.t);
      const vol = l => { const tw = L.tweens.get(l.u); if (!tw) return l.vol; const v = C.tweenAt(tw, t0); if (t0 - tw.t0 >= tw.dur) L.tweens.delete(l.u); else busy = true; return v; };
      const flash = u => { const f = L.flashes.get(u); if (f == null) return 0; const k = 1 - (t0 - f) / FLASH_MS; if (k <= 0) { L.flashes.delete(u); return 0; } busy = true; return k; };
      let pocU = null;
      if (L.poc) { const k = (t0 - L.poc.t0) / L.poc.dur; if (k < 1) { busy = true; pocU = C.tweenAt(L.poc, t0); } }
      ctx.save(); ctx.beginPath(); ctx.rect(0, 0, box.pw, geo.footTop); ctx.clip();
      const r = C.columnRect(liveIdx, box);
      if (!gone) { ctx.fillStyle = '#080d14'; ctx.fillRect(r.left - 1, 0, r.width + 2, geo.footTop); }
      livePoint = drawColumn(ctx, liveIdx, L.stats, geo, st.rows[liveIdx], {vol, flash, pocU, cells, lane: box.lane > 0,
        appear: appear != null && appear < 1 ? Math.max(0, appear) : null});
      if (appear != null && appear < 1) busy = true;
      // Live glow: the current candle is still filling.
      ctx.strokeStyle = box.lane ? 'rgba(255,194,77,.7)' : 'rgba(143,211,255,.35)'; ctx.lineWidth = 1; ctx.setLineDash(box.lane ? [] : [2, 3]);
      ctx.strokeRect(r.left - 0.5, 0.5, r.width + 1, geo.footTop - 1); ctx.setLineDash([]);
      if (!gone && V.trailTail && livePoint && livePoint.y != null) drawTrail(ctx, [V.trailTail, livePoint]);
      ctx.restore();
      ctx.fillStyle = '#0a1119'; ctx.fillRect(r.left - 1, geo.footTop + 1, r.width + 2, box.ph - geo.footTop - 1);
      drawFooter(ctx, liveIdx, L.stats, geo, st.rows[liveIdx], L.partial);
    } else if (!L) {
      // No live column: the last visible stored column gives the alignment cells.
      const i = box.end - 1, s = st.rows[i] && statsFor(d, st.rows[i].t, geo.mult);
      if (s) for (const l of s.levels) { const b = C.levelBand(l.u, geo.mult, d.tick, box.y, geo.rowTicks); cells.push({u: l.u, top: b.top, bottom: b.bottom, mid: b.mid, vol: l.vol}); }
    }
    drawWalls(ctx, st, geo);
    drawPatterns(ctx, st, geo);
    ctx.restore();
    // The edge of the curtain: a soft shadow over the candles and a bright line.
    if (geo.xL > 0) {
      const gr = ctx.createLinearGradient(geo.xL - EDGE, 0, geo.xL, 0);
      gr.addColorStop(0, 'rgba(4,7,11,0)'); gr.addColorStop(1, 'rgba(4,7,11,.72)');
      ctx.fillStyle = gr; ctx.fillRect(geo.xL - EDGE, 0, EDGE, box.ph);
    }
    ctx.fillStyle = LINE; ctx.fillRect(Math.round(geo.xL), 0, 1, box.ph);
    const chartRect = host.chart.getBoundingClientRect(), oy = chartRect.top + host.chart.clientTop;
    V.frame = {geo, liveIdx, cells: cells.map(c => ({price: (c.u * d.tick).toFixed(d.dp), y: oy + c.mid, top: oy + c.top, bottom: oy + c.bottom, vol: c.vol})),
      livePoc: L && L.stats.poc != null ? (L.stats.poc * d.tick).toFixed(d.dp) : null};
    info(st, d, geo);
    finish(t0, busy);
  }
  // Frame times: a frame that redrew the closed columns (view change) and a
  // steady frame (live column, animations, copied closed columns) are kept apart.
  function finish(t0, busy) {
    const ms = performance.now() - t0, S = V.stats;
    S.frames++; S.total += ms; S.max = Math.max(S.max, ms); S.times.push(ms); if (S.times.length > 600) S.times.shift();
    (V.rebuilt ? S.rebuild : S.steady).push(ms);
    if (S.rebuild.length > 600) S.rebuild.shift();
    if (S.steady.length > 600) S.steady.shift();
    V.rebuilt = false;
    if (busy) schedule();
  }
  function info(st, d, geo) {
    const el = host.tools && host.tools.querySelector('#curtain-info'); if (!el) return;
    const text = d.error ? d.error : V.marks?.error && V.width > 0.5 ? V.marks.error : !V.settings.open && V.width <= 0.5 ? ''
      : 'шаг ' + (geo.mult * d.tick).toFixed(d.dp) + (geo.text ? '' : ' · только цвет') + (geo.tie ? ' · стакан привязан' : '')
        + (d.covered ? ' · футпринт до ' + hhmm(d.covered) + ' UTC + лента' : '');
    if (el.textContent !== text) el.textContent = text;
  }
  function placeSplit(box) {
    const L = V.layout;
    const x = box && V.width > 0.5 ? box.pw - Math.min(V.width, box.pw) : L.w;   // closed: at the chart's right edge, next to the ladder
    const left = Math.round(parseFloat(cv.style.left || '0') + x - 6) + 'px';
    if (split.style.left !== left) split.style.left = left;
    split.style.top = cv.style.top; split.style.height = L.h + 'px';
    split.classList.toggle('open', V.width > 0.5);
  }
  function schedule() { if (!V.raf) V.raf = requestAnimationFrame(frame); }

  function summary(list) {
    const v = [...list].sort((a, b) => a - b);
    return {n: v.length, mean: v.length ? v.reduce((a, x) => a + x, 0) / v.length : 0, p95: v.length ? v[Math.floor(v.length * 0.95)] : 0, max: v.length ? v[v.length - 1] : 0};
  }

  // ------------------------------------------------------------ public
  return {
    // The chart's price range that puts prices on the ladder's rows, or null (not tied / no ladder).
    // Hours and days do not fit the ladder's rows: such candles keep their own scale instead of leaving the screen.
    // Beside open clusters half of the candles in view is enough, since there the common rows matter more.
    fit(ph, candles) {
      const f = V.settings.tie ? host.ladderFrame() : null; if (!f) return;
      const scale = C.ladderScale({topPrice: f.topPrice, rowStep: f.rowStep, rowH: f.rowH, offsetY: f.offset});
      V.holds = C.frameHolds(C.chartRangeFor(scale, ph), candles, V.holds, V.settings.open ? 0.6 : 0.9);
    },
    priceFrame(ph) {
      if (!tying()) return null;
      const f = host.ladderFrame(); if (!f) return null;
      const scale = C.ladderScale({topPrice: f.topPrice, rowStep: f.rowStep, rowH: f.rowH, offsetY: f.offset});
      return C.chartRangeFor(scale, ph);
    },
    tied: () => V.settings.tie,
    // Width kept for the running candle beside the tape: the curtain is open and its rows are the ladder's rows.
    lane: () => (V.settings.open && tying() && host.ladderFrame() ? LANE : 0),
    // Step in ticks at which Grid gives the clusters: the ladder's step should be a multiple of it.
    step: () => V.data?.fm || 1,
    wide: () => V.settings.open && V.settings.tie,
    // Where a trade lands in the lane (x on the chart), or null when no running cluster is shown.
    landing() {
      const box = host.state().box; if (!box?.lane || !V.live || V.width < box.lane) return null;
      return box.pw - box.lane + LANE_FIRST;
    },
    running: () => (V.live && V.width > 0.5 ? {t: V.live.t, vol: V.live.stats.vol, delta: V.live.stats.delta, partial: V.live.partial} : null),
    setTie,
    afterChart() { schedule(); },
    onTape(serverNow) { if (V.tapeFrom == null && Number.isFinite(serverNow)) V.tapeFrom = serverNow - 60000; schedule(); },
    onLadder() { if (V.settings.walls) schedule(); },
    symbolChanged,
    setOpen,
    debug() {
      const F = V.frame, S = V.stats, times = [...S.times].sort((a, b) => a - b);
      const d = V.data, L = V.live;
      return {open: V.settings.open, width: V.width, settings: {...V.settings}, xL: F ? F.geo.xL : null,
        mult: F ? F.geo.mult : null, text: F ? F.geo.text : null, tie: F ? F.geo.tie : false, lane: F ? F.geo.box.lane || 0 : 0, closing: V.closing ? V.closing.t : null, fetchMult: d ? d.fm : null,
        covered: d ? d.covered : null, columns: d ? d.cols.size : 0, cells: F ? F.cells : [], livePoc: F ? F.livePoc : null,
        live: L ? {t: L.t, vol: L.stats.vol, delta: L.stats.delta, levels: L.stats.levels.length, added: L.added, partial: L.partial} : null,
        liveX: F && F.liveIdx >= 0 ? F.geo.box.xAt(F.liveIdx) : null,
        columnXs: F ? Array.from({length: F.geo.box.end - F.geo.box.start}, (_, k) => ({t: host.state().rows[F.geo.box.start + k]?.t, x: F.geo.box.xAt(F.geo.box.start + k)})) : [],
        patterns: V.marks ? {events: V.marks.events.length, own: V.marks.own, error: V.marks.error, boxes: V.boxes.map(b => ({x: b.x, y: b.y, w: b.w, h: b.h, n: b.list.length, tf: b.list[0].tf}))} : null,
        frames: S.frames, frameMsMean: S.frames ? S.total / S.frames : 0, frameMsMax: S.max,
        frameMsP95: times.length ? times[Math.floor(times.length * 0.95)] : 0,
        steady: summary(S.steady), rebuild: summary(S.rebuild),
        staticRenders: S.staticRenders, staticMsMean: S.staticRenders ? S.staticTotal / S.staticRenders : 0, staticMsMax: S.staticMax,
        fetches: S.fetches, error: d ? d.error : null};
    },
    resetStats() { Object.assign(V.stats, {frames: 0, total: 0, max: 0, times: [], steady: [], rebuild: [], staticRenders: 0, staticTotal: 0, staticMax: 0}); },
  };
}
