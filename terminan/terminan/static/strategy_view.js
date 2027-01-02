// «Стратегии на графике»: where a simulated strategy entered and left, on the
// instrument's candles over the whole stored history, with its statistics.
//
// Read-only. Data: /api/strategy-view/{sources,runs,trades,detail,entry-stats,layers},
// /api/candles, /api/footprint-candles (Grid through Terminan). The words of an
// entry's reason are in strategy_reason.js, candle patterns in candle_patterns.js. Candles load lazily while the chart is
// dragged back or forward in time; a click on a trade moves the chart to it.
// Nothing here is a signal or an order. All API text is rendered with
// textContent or drawn on the canvas, never as HTML.
(function () {
  'use strict';
  const $ = id => document.getElementById(id);
  const TF_MS = {'1m': 6e4, '3m': 18e4, '5m': 3e5, '15m': 9e5, '30m': 18e5, '1h': 36e5,
    '2h': 72e5, '4h': 144e5, '6h': 216e5, '12h': 432e5, '1d': 864e5};
  const DAY = 864e5, PAGE = 300, LAYER_WINDOW = 92 * DAY;
  const REASON = {TP: 'тейк-профит', SL: 'стоп-лосс', TIMEOUT: 'по времени', MOMENTUM: 'импульс не пошёл', FADE: 'импульс погас', OTHER: 'другое', OPEN: 'открыта', END: 'не закрыта: оценка по последней цене',
    LIQ: 'ликвидация', TRAIL: 'подвинутый стоп', CUT: 'бар не подтвердил', FLOW: 'поток повернул', CALM: 'лента успокоилась'};
  const EVENT = {REJECTION: 'R', FALSE_BREAK: 'F', ACCEPTED_BREAK: 'B', RETEST_HOLD: 'H', APPROACH: 'a', FIRST_CROSS: 'x'};
  const TF_COLOR = {'1D': '#f2a84b', '1d': '#f2a84b', '4H': '#c38bff', '4h': '#c38bff', '1H': '#75a9f5', '1h': '#75a9f5'};
  const AGENT_COLOR = {oi: '#f2d14b', delta: '#4fd1b5', book_velocity: '#8fd3ff', large_order: '#ff9bd2', volume: '#c0c0c0'};
  const S = {
    symbol: 'BTCUSDT', source: '', run: '', fromMs: null, toMs: null, tf: '1h',
    rows: [], olderDone: false, newerDone: true, loading: false, right: 0, count: 120,
    sel: null, markers: new Map(), selected: null, layers: null, layerKey: '', hits: [],
    sort: {key: 'entry_ms', dir: -1}, drawn: {candles: 0, entries: 0, exits: 0, arrows: 0, tpsl: 0, levels: 0, reactions: 0,
      signals: 0, walls: 0, patterns: 0, clusters: 0, path: 0}, epoch: 0, markerKey: '', sources: null,
    focus: false, runs: [], details: new Map(), clusters: null,
  };
  const R = window.TerminanStrategyReason;
  const smartMoney = window.TerminanSmartMoney?.create();
  const newsEvents = window.TerminanNewsEvents?.create({redraw: () => draw(), fetchJSON: u => getJSON(u)});
  const candlePatterns = window.TerminanCandlePatterns?.create({redraw: () => draw(), fetchJSON: u => getJSON(u)});

  // ------------------------------------------------------------ helpers
  function el(tag, text, cls) {
    const n = document.createElement(tag);
    if (text != null) n.textContent = String(text);
    if (cls) n.className = cls;
    return n;
  }
  const fin = v => typeof v === 'number' && Number.isFinite(v);
  const num = (v, d = 2) => (fin(v) ? v.toFixed(d) : '—');
  const signed = (v, d = 2) => (fin(v) ? (v > 0 ? '+' : '') + v.toFixed(d) : '—');
  const pct = v => (fin(v) ? (100 * v).toFixed(1) + ' %' : '—');
  const utc = ms => (fin(ms) ? new Date(ms).toISOString().slice(0, 16).replace('T', ' ') : '—');
  const day = ms => (fin(ms) ? new Date(ms).toISOString().slice(0, 10) : '…');
  function dur(ms) {
    if (!fin(ms)) return '—';
    const m = Math.round(ms / 6e4);
    if (m < 60) return m + ' мин';
    if (m < 1440) return Math.floor(m / 60) + ' ч ' + (m % 60) + ' мин';
    return Math.floor(m / 1440) + ' д ' + Math.floor((m % 1440) / 60) + ' ч';
  }
  const cls = v => (fin(v) ? (v > 0 ? 'pos' : v < 0 ? 'neg' : '') : '');
  async function getJSON(path, timeout = 30000) {
    const r = await fetch(path, {cache: 'no-store', signal: AbortSignal.timeout(timeout)});
    let body = null;
    try { body = await r.json(); } catch (e) { /* not JSON */ }
    if (!r.ok) throw new Error((body && body.error) || 'HTTP ' + r.status);
    return body;
  }
  const qs = o => new URLSearchParams(Object.entries(o).filter(([, v]) => v !== null && v !== undefined && v !== '')).toString();
  function table(head, rows, opts = {}) {
    const t = el('table', null, 'sv-grid'), h = el('thead'), tr = el('tr');
    head.forEach(c => tr.append(el('th', c)));
    h.append(tr); t.append(h);
    const b = el('tbody');
    rows.forEach(r => { const row = el('tr'); r.forEach((c, i) => row.append(el('td', c, opts.num && opts.num[i] ? 'num' : null))); b.append(row); });
    t.append(b);
    return t;
  }

  // ------------------------------------------------------------ chart geometry
  const tfMs = () => TF_MS[S.tf] || 36e5;
  const N = v => Number(v);
  function indexOfTime(ms) {
    const rows = S.rows;
    if (!rows.length || !fin(ms)) return null;
    let lo = 0, hi = rows.length - 1;
    if (ms < rows[0].t) return (ms - rows[0].t) / tfMs() - 0.5;
    while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (rows[mid].t <= ms) lo = mid; else hi = mid - 1; }
    const frac = Math.min(1, (ms - rows[lo].t) / tfMs());
    return lo + (lo === rows.length - 1 ? (ms - rows[lo].t) / tfMs() : frac) - 0.5;
  }
  function geometry() {
    const c = $('sv-chart'), w = c.clientWidth, h = c.clientHeight;
    const pad = {l: 6, r: 70, t: 18, b: 34};
    const pw = Math.max(10, w - pad.l - pad.r), first = S.right - S.count + 1, dx = pw / S.count;
    const xAt = i => pad.l + (i - first + 0.5) * dx;
    return {c, w, h, pad, pw, first, dx, xAt, xTime: ms => { const i = indexOfTime(ms); return i == null ? null : xAt(i); }};
  }
  function visibleRows(g) {
    const a = Math.max(0, Math.floor(g.first)), b = Math.min(S.rows.length - 1, Math.ceil(S.right));
    return {a, b};
  }
  function viewRange() {
    if (!S.rows.length) return null;
    const g = geometry(), {a, b} = visibleRows(g);
    if (b < a) return null;
    return {start: S.rows[a].t, end: S.rows[b].t + tfMs(), first: g.first, right: S.right};
  }

  // ------------------------------------------------------------ drawing
  function draw() {
    const g = geometry(), c = g.c, dpr = Math.min(window.devicePixelRatio || 1, 2);
    c.width = Math.round(g.w * dpr); c.height = Math.round(g.h * dpr);
    const x = c.getContext('2d');
    x.setTransform(dpr, 0, 0, dpr, 0, 0); x.clearRect(0, 0, g.w, g.h);
    for (const k in S.drawn) S.drawn[k] = 0;
    S.hits = [];
    if (!S.rows.length) { $('sv-chartmsg').textContent = S.loading ? 'Загрузка свечей…' : 'Нет свечей'; drawEquity(); return; }
    const {a, b} = visibleRows(g);
    const view = S.rows.slice(a, b + 1);
    let hi = -Infinity, lo = Infinity;
    for (const r of view) { hi = Math.max(hi, N(r.h)); lo = Math.min(lo, N(r.l)); }
    const t = S.selected && S.markers.get(S.selected);
    if (t) for (const p of [t.take_profit, t.stop_loss, t.entry_price, t.exit_price, t.smc_zone?.low, t.smc_zone?.high, ...(t.shape?.lines || []).filter(l => l.main).flatMap(l => l.points.map(p => p[1]))]) if (fin(p)) { hi = Math.max(hi, p); lo = Math.min(lo, p); }
    if (!Number.isFinite(hi)) { hi = 1; lo = 0; }
    const span = Math.max(hi - lo, Math.abs(hi) * 1e-6, 1e-9); hi += span * 0.06; lo -= span * 0.06;
    const ph = g.h - g.pad.t - g.pad.b, y = p => g.pad.t + (hi - p) / (hi - lo) * ph;
    const tStart = S.rows[a].t, tEnd = S.rows[b].t + tfMs();
    // grid and axes
    x.font = '10px ui-monospace,monospace'; x.fillStyle = '#55677a'; x.strokeStyle = '#132030';
    const step = niceStep((hi - lo) / 6);
    for (let p = Math.ceil(lo / step) * step; p <= hi; p += step) {
      x.beginPath(); x.moveTo(g.pad.l, Math.round(y(p)) + .5); x.lineTo(g.w - g.pad.r, Math.round(y(p)) + .5); x.stroke();
      x.fillText(fmtPrice(p, step), g.w - g.pad.r + 4, y(p) + 3);
    }
    const labelEvery = Math.max(1, Math.ceil(90 / g.dx));
    for (let i = Math.ceil(a / labelEvery) * labelEvery; i <= b; i += labelEvery) {
      const X = g.xAt(i); x.fillText(new Date(S.rows[i].t).toISOString().slice(S.tf === '1d' ? 0 : 5, S.tf === '1d' ? 10 : 16).replace('T', ' '), X - 30, g.h - g.pad.b + 14);
    }
    x.save(); x.beginPath(); x.rect(g.pad.l, 0, g.pw, g.h - g.pad.b); x.clip();
    drawLayersBelow(x, g, y, tStart, tEnd, lo, hi);
    const clusters = $('sv-clusters').checked && drawClusters(x, g, y, a, b, lo, hi);
    // candles
    const body = Math.max(1, g.dx * 0.62);
    view.forEach((r, k) => {
      const i = a + k, X = g.xAt(i), up = N(r.c) >= N(r.o);
      S.drawn.candles++;
      x.strokeStyle = x.fillStyle = up ? '#26b98f' : '#ef5f6f';
      x.beginPath(); x.moveTo(Math.round(X) + .5, y(N(r.h))); x.lineTo(Math.round(X) + .5, y(N(r.l))); x.stroke();
      const top = Math.min(y(N(r.o)), y(N(r.c)));
      const tall = Math.max(1, Math.abs(y(N(r.o)) - y(N(r.c))));
      if (clusters) x.strokeRect(X - g.dx * .46, top, g.dx * .92, tall); else x.fillRect(X - body / 2, top, body, tall);
    });
    if ($('sv-candle-patterns').checked) candlePatterns?.draw(x, {symbol: S.symbol, tf: S.tf, tfMs: tfMs(), rows: S.rows, start: a, end: b + 1, dx: g.dx,
      xAt: g.xAt, y, left: g.pad.l, right: g.w - g.pad.r, top: g.pad.t, bottom: g.h - g.pad.b});
    else candlePatterns?.clear();
    if ($('sv-smart').checked) smartMoney?.draw(x, {symbol: S.symbol, tf: S.tf, tfMs: tfMs(), rows: S.rows, start: a, end: b + 1, dx: g.dx,
      xAt: g.xAt, y, left: g.pad.l, right: g.w - g.pad.r, top: g.pad.t, bottom: g.h - g.pad.b});
    else smartMoney?.clear();
    if ($('sv-news').checked) newsEvents?.draw(x, {tfMs: tfMs(), rows: S.rows, start: a, end: b + 1, dx: g.dx, xAt: g.xAt, y, left: g.pad.l, right: g.w - g.pad.r, top: g.pad.t, bottom: g.h - g.pad.b});
    else newsEvents?.clear();
    drawLayersAbove(x, g, y, tStart, tEnd);
    drawTrades(x, g, y, tStart, tEnd);
    x.restore();
    const range = viewRange();
    $('sv-chartmsg').textContent = `${S.symbol} ${S.tf} · ${utc(range.start)} … ${utc(range.end)} UTC` +
      (S.olderDone ? ' · начало истории' : '') + (S.loading ? ' · загрузка…' : '');
    drawEquity();
  }
  function niceStep(raw) {
    const p = Math.pow(10, Math.floor(Math.log10(Math.max(raw, 1e-12)))), m = raw / p;
    return (m < 1.5 ? 1 : m < 3.5 ? 2 : m < 7.5 ? 5 : 10) * p;
  }
  function fmtPrice(p, step) {
    const d = Math.max(0, Math.min(8, -Math.floor(Math.log10(step)) + 1));
    return p.toFixed(d);
  }
  function priceOf(t, which) {
    const p = which === 'entry' ? t.entry_price : t.exit_price, ms = which === 'entry' ? t.entry_ms : t.exit_ms;
    if (fin(p)) return p;
    const i = Math.round(indexOfTime(ms) + 0.5);  // simulations store no prices: the candle's close
    const r = S.rows[Math.max(0, Math.min(S.rows.length - 1, i))];
    return r ? N(r.c) : null;
  }
  function arrow(x, x0, y0, x1, y1, color) {
    x.strokeStyle = color; x.setLineDash([3, 3]); x.beginPath(); x.moveTo(x0, y0); x.lineTo(x1, y1); x.stroke(); x.setLineDash([]);
    const ang = Math.atan2(y1 - y0, x1 - x0), L = 7;
    x.fillStyle = color; x.beginPath(); x.moveTo(x1, y1);
    x.lineTo(x1 - L * Math.cos(ang - 0.4), y1 - L * Math.sin(ang - 0.4)); x.lineTo(x1 - L * Math.cos(ang + 0.4), y1 - L * Math.sin(ang + 0.4)); x.fill();
  }
  // ------------------------------------------------------------ clusters inside the candles
  // Volume by price of the visible candles, from Grid's footprint: teal bought, red sold, yellow the candle's POC.
  const CLUSTER_TFS = new Set(['1m', '3m', '5m', '15m', '30m', '1h', '2h', '4h']);
  function drawClusters(x, g, y, a, b, lo, hi) {
    const say = m => { $('sv-clustermsg').textContent = m; };
    if (!CLUSTER_TFS.has(S.tf)) { say('Кластеры есть на таймфреймах до 4h'); return false; }
    if (g.dx < 14) { say('Кластеры: приблизьте график'); return false; }
    const from = S.rows[a].t, to = S.rows[b].t + tfMs(), key = [S.symbol, S.tf, from, to].join('|'), C = S.clusters;
    if (!S.replay && (!C || C.key !== key)) loadClusters(key, to, Math.min(200, Math.round((to - from) / tfMs())), hi - lo);
    if (!C || C.tf !== S.tf || C.symbol !== S.symbol) return false;
    say(C.message);
    if (!C.by.size) return false;
    const h = Math.max(1, y(lo) - y(lo + C.step) - .5), half = g.dx * .46;
    for (let i = a; i <= b; i++) {
      const cells = C.by.get(S.rows[i].t); if (!cells) continue;
      const X = g.xAt(i) - half;
      for (const [p, buy, sell] of cells.levels) {
        const k = 2 * half / cells.most, Y = y(p + C.step);
        x.fillStyle = '#26b98f99'; x.fillRect(X, Y, buy * k, h);
        x.fillStyle = '#ef5f6f99'; x.fillRect(X + buy * k, Y, sell * k, h);
        S.drawn.clusters++;
      }
      x.fillStyle = '#f2d14b'; x.fillRect(X, y(cells.poc + C.step / 2) - 1, 2 * half, 2);
    }
    return true;
  }
  async function loadClusters(key, to, limit, range) {
    const symbol = S.symbol, tf = S.tf, old = S.clusters && S.clusters.tf === tf && S.clusters.symbol === symbol ? S.clusters : null;
    S.clusters = {...(old || {by: new Map(), step: 1, message: 'Кластеры: загрузка…', symbol, tf}), key};
    try {
      let step = niceStep(range / 45), v;
      for (let i = 0; i < 4; i++) {
        v = await getJSON('/api/footprint-candles?' + qs({symbol, timeframe: tf, limit, end_ms: to, step: String(Number(step.toPrecision(3)))}));
        if (S.replay || S.clusters?.key !== key) return;
        if (v.state !== 'GRID_REFUSED') break;
        step *= 4;
      }
      if (v.state !== 'OK') throw new Error(v.state);
      const by = new Map();
      for (const c of v.candles) {
        const levels = c.levels.map(l => l.map(Number)); if (!levels.length) continue;
        const top = levels.reduce((m, l) => l[1] + l[2] > m[1] + m[2] ? l : m);
        by.set(c.t, {levels, most: top[1] + top[2], poc: top[0]});
      }
      S.clusters = {key, symbol, tf, by, step: Number(v.cell_step) || step, message: by.size ? 'Кластеры: зелёный — покупки, красный — продажи, жёлтая черта — POC свечи'
        : 'Кластеров здесь нет' + (TF_MS[tf] < 3e5 ? ': минутные хранятся месяц, для старых сделок выберите 5m' : '')};
    } catch (e) { if (!S.replay && S.clusters?.key === key) S.clusters = {key, symbol, tf, by: new Map(), step: 1, message: 'Кластеры недоступны: ' + e.message}; }
    draw();
  }

  /** Text with a dark outline: readable over candles and lines. */
  function label(x, text, X, Y) {
    x.save(); x.strokeStyle = '#080d14'; x.lineWidth = 3; x.lineJoin = 'round'; x.strokeText(text, X, Y); x.restore(); x.fillText(text, X, Y);
  }
  /** Best and worst price of a trade on its way, from the loaded candles; never beyond its own exit orders. */
  function excursion(t) {
    if (S.replay) return null; // OHLC cannot resolve the path after an intrabar entry.
    if (!fin(t.entry_price)) return null;
    const s = t.side === 'LONG' ? 1 : -1, end = t.exit_ms ?? Infinity;
    let best = null, worst = null;
    for (const r of S.rows) {
      if (r.t + tfMs() <= t.entry_ms || r.t > end || (r.t === end && end > t.entry_ms && t.exit_reason === 'TIMEOUT')) continue;
      const up = N(s > 0 ? r.h : r.l), down = N(s > 0 ? r.l : r.h);
      if (!best || (up - best.p) * s > 0) best = {p: up, t: r.t};
      if (!worst || (down - worst.p) * s < 0) worst = {p: down, t: r.t};
    }
    if (!best) return null;
    if (fin(t.take_profit) && (best.p - t.take_profit) * s > 0) best.p = t.take_profit;
    if (fin(t.stop_loss) && (worst.p - t.stop_loss) * s < 0) worst.p = t.stop_loss;
    return {best, worst, bestPct: 100 * s * (best.p / t.entry_price - 1), worstPct: 100 * s * (worst.p / t.entry_price - 1)};
  }
  function drawStory(x, g, y, t, xa, ya, xe) {
    // The level the trade is about, from its candle to the entry.
    if (fin(t.level_price) && fin(t.level_start_ms) && t.level_start_ms < t.entry_ms) {
      const from = Math.max(g.pad.l, g.xTime(t.level_start_ms)), p = R?.parse(S.run), Y = y(t.level_price);
      x.strokeStyle = x.fillStyle = '#b98cff'; x.lineWidth = 1.5; x.beginPath(); x.moveTo(from, Y); x.lineTo(Math.max(xa, from), Y); x.stroke(); x.lineWidth = 1;
      label(x, (p ? R.levelName(p) : 'уровень') + ' ' + t.level_price, Math.max(g.pad.l + 4, Math.min(from + 4, xa - 210)), Y - 5);
      S.drawn.path++;
    }
    const e = excursion(t);
    if (e) for (const [k, v, color, word] of [[e.best, e.bestPct, '#4fd1b5', 'лучшее'], [e.worst, e.worstPct, '#f0883e', 'худшее']]) {
      const X = Math.max(xa, Math.min(xe, g.xTime(k.t) + g.dx / 2)), Y = y(k.p);
      x.fillStyle = color; x.beginPath(); x.arc(X, Y, 2.5, 0, 7); x.fill(); S.drawn.path++;
      if (k.p === t.take_profit || k.p === t.stop_loss) continue;       // the TP or SL line already says it
      label(x, `${word} ${signed(v, 2)} %`, X + 5, Y + (v > 0 === (t.side === 'LONG') ? -7 : 13));
    }
  }
  /** The construction the selected trade was read from: legs, levels, circles; the line that gave the signal is bright. */
  function drawShape(x, g, y, shape) {
    x.save(); x.beginPath(); x.rect(g.pad.l, g.pad.t, g.w - g.pad.l - g.pad.r, g.h - g.pad.t - g.pad.b); x.clip();
    for (const l of shape.lines) {
      x.strokeStyle = x.fillStyle = l.main ? '#d5c6ff' : '#ab8fff80'; x.lineWidth = l.main ? 1.5 : 1;
      x.beginPath(); l.points.forEach(([t, p], k) => x[k ? 'lineTo' : 'moveTo'](g.xTime(t), y(p))); x.stroke();
      const [t, p] = l.points.at(-1);
      if (l.text) x.fillText(l.text, g.xTime(t) + 3, y(p) - 3);
    }
    x.restore();
  }
  function drawTrades(x, g, y, tStart, tEnd) {
    const right = g.w - g.pad.r;
    for (const t of S.markers.values()) {
      if (S.focus && S.selected && t.id !== S.selected) continue;
      const exitMs = t.exit_ms == null ? null : t.exit_ms;
      if (t.entry_ms >= tEnd || (exitMs != null ? exitMs : tEnd) < tStart) continue;
      const xa = g.xTime(t.entry_ms), ya = y(priceOf(t, 'entry'));
      const xb = exitMs == null ? null : g.xTime(exitMs), yb = exitMs == null ? null : y(priceOf(t, 'exit'));
      const win = fin(t.net_pct) ? t.net_pct > 0 : null;
      const color = win == null ? '#8ab4f8' : win ? '#4fd1b5' : '#ef5f6f', sel = t.id === S.selected;
      if (sel) {
        const xe = xb == null ? (S.replay ? Math.min(right,g.xTime(S.replay.cut)) : right) : xb;
        const zone=t.smc_zone;
        if(zone && fin(zone.low) && fin(zone.high) && fin(zone.known_ms)){
          const xz=Math.max(g.pad.l,g.xTime(zone.known_ms)), end=Math.min(right,xe);
          if(end>xz){
            x.fillStyle='#ab8fff26';x.fillRect(xz,y(zone.high),end-xz,Math.max(1,y(zone.low)-y(zone.high)));
            x.fillStyle='#d5c6ff';x.fillText(zone.kind,xz+4,y(zone.high)+10);
          }
        }
        if (t.shape) drawShape(x, g, y, t.shape);
        x.lineWidth = 1.5;
        if (fin(t.take_profit)) { x.strokeStyle = '#4fd1b5'; x.setLineDash([6, 4]); x.beginPath(); x.moveTo(xa, y(t.take_profit)); x.lineTo(xe, y(t.take_profit)); x.stroke(); x.fillStyle = '#4fd1b5'; label(x, 'TP ' + Number(t.take_profit.toFixed(6)), xa + 4, y(t.take_profit) - 3); S.drawn.tpsl++; }
        if (fin(t.stop_loss)) { x.strokeStyle = '#f0883e'; x.setLineDash([6, 4]); x.beginPath(); x.moveTo(xa, y(t.stop_loss)); x.lineTo(xe, y(t.stop_loss)); x.stroke(); x.fillStyle = '#f0883e'; label(x, 'SL ' + Number(t.stop_loss.toFixed(6)), xa + 4, y(t.stop_loss) + 11); S.drawn.tpsl++; }
        x.setLineDash([]); x.lineWidth = 1;
        x.fillStyle = '#ffffff14'; x.fillRect(Math.min(xa, xe), g.pad.t, Math.max(2, Math.abs(xe - xa)), g.h - g.pad.t - g.pad.b);
        drawStory(x, g, y, t, xa, ya, xe);
      }
      if (xb != null) { arrow(x, xa, ya, xb, yb, color + (sel ? '' : 'aa')); S.drawn.arrows++; }
      const s = t.side === 'LONG' ? 1 : -1, r = sel ? 7 : 5;
      x.fillStyle = t.side === 'LONG' ? '#26b98f' : '#ef5f6f';
      x.beginPath(); x.moveTo(xa, ya + (s > 0 ? 3 : -3)); x.lineTo(xa - r, ya + s * (r + 6)); x.lineTo(xa + r, ya + s * (r + 6)); x.closePath(); x.fill();
      if (sel) { x.strokeStyle = '#fff'; x.stroke(); }
      S.drawn.entries++; S.hits.push({x: xa, y: ya + s * 7, id: t.id, kind: 'entry'});
      if (xb != null) {
        x.fillStyle = color; x.fillRect(xb - r / 1.4, yb - r / 1.4, 2 * r / 1.4, 2 * r / 1.4);
        if (sel) { x.strokeStyle = '#fff'; x.strokeRect(xb - r / 1.4, yb - r / 1.4, 2 * r / 1.4, 2 * r / 1.4); }
        const mark = t.exit_reason === 'TIMEOUT' ? 'T' : t.exit_reason === 'OTHER' ? '•' : t.exit_reason;
        x.fillStyle = sel ? color : '#d5e0ea';
        label(x, sel ? `${REASON[t.exit_reason] || mark}: ${signed(t.net_pct, 2)} %${fin(t.net_pnl) ? ' · ' + signed(t.net_pnl, 2) + ' $' : ''}` : mark, Math.min(xb + 8, right - (sel ? 170 : 20)), yb + 3);
        S.drawn.exits++; S.hits.push({x: xb, y: yb, id: t.id, kind: 'exit'});
      }
    }
  }
  function layerOn(name) { const b = document.querySelector(`[data-layer="${name}"]`); return b && b.checked; }
  function drawLayersBelow(x, g, y, tStart, tEnd, lo, hi) {
    const L = S.layers && S.layers.layers;
    if (!L) return;
    const right = g.w - g.pad.r;
    if (layerOn('walls') && L.walls && L.walls.rows) for (const w of L.walls.rows) {
      if (!fin(w.price) || w.price < lo || w.price > hi) continue;
      const end = w.removed_ms || w.last_ms; if (end < tStart || w.first_ms > tEnd) continue;
      const xa = Math.max(g.pad.l, g.xTime(w.first_ms)), xb = Math.min(right, g.xTime(end) + 2);
      x.fillStyle = w.side === 'ask' || w.side === 'sell' ? '#ef5f6f55' : '#26b98f55';
      x.fillRect(xa, y(w.price) - 2, Math.max(2, xb - xa), 4); S.drawn.walls++;
    }
    if (layerOn('levels') && L.levels && L.levels.rows) for (const l of L.levels.rows) {
      if (!fin(l.price) || l.price < lo || l.price > hi) continue;
      const from = l.available_ms || l.source_ms, to = l.first_cross_ms || tEnd;
      if (to < tStart || from > tEnd) continue;
      const xa = Math.max(g.pad.l, g.xTime(from)), xb = Math.min(right, g.xTime(to));
      x.strokeStyle = TF_COLOR[l.timeframe] || '#9aa'; x.lineWidth = 1 + Math.min(3, l.tests || 0) * 0.6; x.setLineDash([5, 4]);
      x.beginPath(); x.moveTo(xa, y(l.price)); x.lineTo(xb, y(l.price)); x.stroke(); x.setLineDash([]); x.lineWidth = 1;
      x.fillStyle = TF_COLOR[l.timeframe] || '#9aa'; x.fillText(`${l.timeframe} ${l.kind} ×${l.tests}`, Math.max(xa, g.pad.l) + 2, y(l.price) - 3);
      S.drawn.levels++;
    }
  }
  function drawLayersAbove(x, g, y, tStart, tEnd) {
    const L = S.layers && S.layers.layers;
    if (!L) return;
    if (layerOn('reactions') && L.reactions && L.reactions.rows) for (const e of L.reactions.rows) {
      if (e.t < tStart || e.t > tEnd || !fin(e.level_price)) continue;
      const X = g.xTime(e.t), Y = y(e.level_price);
      x.fillStyle = TF_COLOR[e.timeframe] || '#ddd'; x.beginPath(); x.moveTo(X, Y - 5); x.lineTo(X + 5, Y); x.lineTo(X, Y + 5); x.lineTo(X - 5, Y); x.fill();
      x.fillStyle = '#fff'; x.fillText(EVENT[e.event_type] || '?', X + 6, Y - 4); S.drawn.reactions++;
      S.hits.push({x: X, y: Y, layer: e, kind: 'reaction'});
    }
    const base = g.h - g.pad.b - 6;
    if (layerOn('signals') && L.signals && L.signals.rows) for (const s of L.signals.rows) {
      if (s.t < tStart || s.t > tEnd) continue;
      const X = g.xTime(s.t), up = s.direction === 'UP';
      x.fillStyle = AGENT_COLOR[s.agent] || '#aaa'; x.beginPath(); x.arc(X, base - (up ? 8 : 0), 2.5, 0, 7); x.fill(); S.drawn.signals++;
      S.hits.push({x: X, y: base - (up ? 8 : 0), layer: s, kind: 'signal'});
    }
    if (layerOn('patterns') && L.patterns && L.patterns.rows) for (const p of L.patterns.rows) {
      if (p.t < tStart || p.t > tEnd) continue;
      const X = g.xTime(p.t);
      x.fillStyle = '#f2d14b'; x.fillText('✶', X - 4, g.pad.t + 2); S.drawn.patterns++;
      S.hits.push({x: X, y: g.pad.t - 2, layer: p, kind: 'pattern'});
    }
  }
  function drawEquity() {
    const c = $('sv-equity'), w = c.clientWidth, h = c.clientHeight, dpr = Math.min(window.devicePixelRatio || 1, 2);
    c.width = Math.round(w * dpr); c.height = Math.round(h * dpr);
    const x = c.getContext('2d'); x.setTransform(dpr, 0, 0, dpr, 0, 0); x.clearRect(0, 0, w, h);
    if (S.replay) {
      x.font = '11px ui-monospace,monospace'; x.fillStyle = '#7d8fa1';
      const closed = [...S.markers.values()].filter(t => t.exit_ms != null && fin(t.net_pnl));
      const count = [...S.markers.values()].filter(t => t.exit_ms != null).length;
      x.fillText(`Повтор · закрыто в загруженном окне: ${count} · `+(count>closed.length ? 'результат USDT не сохранён для части сделок' : `результат ${signed(closed.reduce((v,t)=>v+t.net_pnl,0))} USDT`),12,24);
      x.fillText('Общая статистика доступна после завершения повтора. Итоги будущих сделок скрыты.',12,45);
      return;
    }
    const st = S.sel && S.sel.stats, wh = S.sel && S.sel.whole_history;
    // Without a period the curve is Grid's own over every trade of the variant (strategy-journal/stats).
    const grid = wh && Array.isArray(wh.equity) && wh.equity.length && S.fromMs == null && S.toMs == null;
    let pts = st && st.equity || [];
    if (grid) {
      let peak = 0;
      pts = wh.equity.map(([t, e]) => { peak = Math.max(peak, e); return {t, equity: e, drawdown: peak - e}; });
    }
    x.font = '10px ui-monospace,monospace';
    if (pts.length < 1) { x.fillStyle = '#55677a'; x.fillText('Кривая результата появится после загрузки сделок', 8, 16); return; }
    const t0 = pts[0].t, t1 = pts[pts.length - 1].t, spanT = Math.max(1, t1 - t0);
    const vals = pts.map(p => p.equity).concat(pts.map(p => -p.drawdown)).concat([0]);
    const hi = Math.max(...vals), lo = Math.min(...vals), pad = 8, L = 6, R = 70;
    const X = t => L + (pts.length === 1 ? (w - L - R) / 2 : (t - t0) / spanT * (w - L - R));
    const Y = v => pad + (hi - v) / Math.max(hi - lo, 1e-9) * (h - 2 * pad);
    x.strokeStyle = '#263648'; x.beginPath(); x.moveTo(L, Y(0)); x.lineTo(w - R, Y(0)); x.stroke();
    x.fillStyle = '#ef5f6f44'; x.beginPath(); x.moveTo(X(pts[0].t), Y(0));
    pts.forEach(p => x.lineTo(X(p.t), Y(-p.drawdown))); x.lineTo(X(pts[pts.length - 1].t), Y(0)); x.closePath(); x.fill();
    x.strokeStyle = pts[pts.length - 1].equity >= 0 ? '#4fd1b5' : '#ef5f6f'; x.lineWidth = 1.5; x.beginPath();
    pts.forEach((p, i) => (i ? x.lineTo(X(p.t), Y(p.equity)) : x.moveTo(X(p.t), Y(p.equity)))); x.stroke(); x.lineWidth = 1;
    const t = S.selected && S.markers.get(S.selected);
    if (t && fin(t.exit_ms) && t.exit_ms >= t0 && t.exit_ms <= t1) { x.strokeStyle = '#ffffff88'; x.beginPath(); x.moveTo(X(t.exit_ms), 0); x.lineTo(X(t.exit_ms), h); x.stroke(); }
    x.fillStyle = '#7d8fa1';
    x.fillText(`итог ${signed(pts[pts.length - 1].equity)} ${st.unit}`, w - R + 4, Y(pts[pts.length - 1].equity) + 3);
    x.fillText(`DD −${num(grid && fin(wh.max_drawdown) ? wh.max_drawdown : st.max_drawdown)}`, w - R + 4, h - 6);
    x.fillText(grid ? 'вся история (Grid)' : 'выборка', L + 2, 10);
    x.fillText(day(t0), L + 2, h - 2); x.fillText(day(t1), w - R - 64, h - 2);
  }

  // ------------------------------------------------------------ candles (lazy)
  function cleanRows(rows) {
    return (Array.isArray(rows) ? rows : []).filter(r => r && fin(r.t) && [r.o, r.h, r.l, r.c].every(v => Number.isFinite(N(v))))
      .map(r => ({t: r.t, o: N(r.o), h: N(r.h), l: N(r.l), c: N(r.c), v: N(r.v), delta: N(r.delta)}));
  }
  async function candles(endMs) {
    return cleanRows(await getJSON('/api/candles?' + qs({symbol: S.symbol, timeframe: S.tf, end_ms: endMs, poc:0}), 25000));
  }
  function merge(rows) {
    const map = new Map(S.rows.map(r => [r.t, r]));
    for (const r of rows) map.set(r.t, r);
    S.rows = [...map.values()].sort((a, b) => a.t - b.t);
  }
  async function loadAround(ms) {
    if (S.replay) return;
    const mine = ++S.epoch;
    S.loading = true; draw();
    try {
      const end = ms == null ? null : Math.round(ms + (S.count / 2) * tfMs());
      const rows = await candles(end != null && end < Date.now() ? end : null);
      if (mine !== S.epoch) return;
      S.rows = rows; S.rowsTf = S.tf; S.olderDone = rows.length < PAGE; S.newerDone = end == null || end >= Date.now();
      const i = ms == null ? rows.length - 1 : indexOfTime(ms);
      S.right = ms == null ? rows.length - 1 + 3 : i + S.count / 2;
      clampRight();
    } catch (e) {
      if (mine === S.epoch) { S.rows = []; $('sv-chartmsg').textContent = 'Свечи недоступны: ' + e.message; }
    } finally {
      if (mine === S.epoch) { S.loading = false; draw(); afterMove(); }
    }
  }
  function clampRight() {
    S.right = Math.max(S.count * 0.2, Math.min(S.rows.length - 1 + S.count * 0.8, S.right));
  }
  async function loadOlder() {
    if (S.loading || S.olderDone || !S.rows.length) return;
    const mine = S.epoch; S.loading = true;
    try {
      const rows = (await candles(S.rows[0].t - 1)).filter(r => r.t < S.rows[0].t);
      if (mine !== S.epoch) return;
      if (!rows.length) { S.olderDone = true; return; }
      merge(rows); S.right += rows.length;
      if (rows.length < PAGE - 1) S.olderDone = true;
    } catch (e) { /* stays where it is; the next drag tries again */ } finally { if (mine === S.epoch) { S.loading = false; draw(); } }
  }
  async function loadNewer() {
    if (S.loading || S.newerDone || !S.rows.length) return;
    const mine = S.epoch; S.loading = true;
    try {
      const last = S.rows[S.rows.length - 1].t, end = last + PAGE * tfMs();
      const rows = (await candles(end < Date.now() ? end : null)).filter(r => r.t > last);
      if (mine !== S.epoch) return;
      if (!rows.length || end >= Date.now()) S.newerDone = true;
      merge(rows);
    } catch (e) { /* retried on the next drag */ } finally { if (mine === S.epoch) { S.loading = false; draw(); } }
  }
  let moveTimer = 0;
  function afterMove() {
    if (S.replay) return;
    if (S.right - S.count + 1 < 30) loadOlder();
    if (S.right > S.rows.length - 10) loadNewer();
    clearTimeout(moveTimer);
    moveTimer = setTimeout(() => { loadLayers(); loadMarkers(); }, 250);
  }

  // ------------------------------------------------------------ trades and layers
  function setTrades(list) {
    S.markers = new Map();
    for (const t of list) if (t && typeof t.id === 'string' && fin(t.entry_ms)) S.markers.set(t.id, t);
  }
  async function loadMarkers() {
    if (S.replay) return;
    // Journal selections keep at most 2000 newest trades; older visible ranges are read page by page.
    const r = viewRange(), sel = S.sel;
    if (!r || !sel || !S.source.startsWith('journal:') || !sel.trades.length) return;
    const oldest = Math.min(...sel.trades.map(t => t.entry_ms));
    if (!(sel.sent_truncated || sel.honesty.truncated) || r.start >= oldest) return;
    const key = [S.source, S.run, r.start, r.end].join('|');
    if (key === S.markerKey) return;
    S.markerKey = key;
    try {
      const d = await getJSON('/api/strategy-view/trades?' + qs({symbol: S.symbol, source: S.source, run: S.run, stats: 0,
        start_ms: Math.max(r.start, S.fromMs || 0), end_ms: Math.min(r.end, oldest + 1, S.toMs || Infinity)}));
      if (S.sel !== sel || S.replay) return;
      for (const t of d.trades || []) if (typeof t.id === 'string') S.markers.set(t.id, t);
      draw();
    } catch (e) { S.markerKey = ''; }
  }
  async function loadLayers() {
    if (S.replay) return;
    const wanted = [...document.querySelectorAll('[data-layer]')].filter(b => b.checked).map(b => b.dataset.layer);
    const r = viewRange();
    if (!wanted.length || !r) { S.layerKey = ''; S.layers = null; $('sv-layermsg').textContent = ''; draw(); return; }
    const start = Math.max(r.start, r.end - LAYER_WINDOW), key = [S.symbol, wanted, start, r.end].join('|');
    if (key === S.layerKey) return;
    S.layerKey = key;
    try {
      const d = await getJSON('/api/strategy-view/layers?' + qs({symbol: S.symbol, start_ms: start, end_ms: r.end, layers: wanted.join(',')}));
      if (S.replay || S.layerKey !== key) return;
      S.layers = d;
      const notes = Object.entries(d.layers || {}).map(([k, v]) => {
        const name = {levels: 'уровни', reactions: 'реакции', signals: 'сигналы', walls: 'плотности', patterns: 'паттерны'}[k] || k;
        if (v.error === 'WINDOW_TOO_LONG') return name + ': приблизьте график (окно до 2 суток)';
        if (v.error) return name + ': ' + (v.error === 'TIMEOUT' ? 'база не ответила вовремя' : 'недоступно');
        if (v.missing) return name + ': таблицы нет';
        return name + ' ' + v.rows.length + (v.truncated ? ' (показаны первые)' : '');
      });
      $('sv-layermsg').textContent = 'Слои Grid (только история, не сигналы): ' + notes.join(' · ');
    } catch (e) { S.layers = null; S.layerKey = ''; $('sv-layermsg').textContent = 'Слои недоступны: ' + e.message; }
    draw();
  }

  // ------------------------------------------------------------ panels
  function honesty(d) {
    const h = d.honesty || {}, box = $('sv-honesty');
    $('sv-fixture').hidden = d.test_fixture !== true;
    box.replaceChildren();
    const mode = h.mode === 'PAPER' ? 'PAPER (симулятивные ордера)' : 'СИМУЛЯЦИЯ';
    const add = (label, value, c) => { box.append(el('span', label + ' ')); box.append(el('b', value, c)); box.append(el('span', ' · ')); };
    add('режим', mode);
    add('trading_authorized', String(h.trading_authorized === true ? 'TRUE (ОТКАЗ)' : 'false'), h.trading_authorized === false ? null : 'bad');
    add('издержки', h.cost_model || '—');
    const req = h.requested || {}, cov = h.covered || {};
    add('запрошено', (req.from_ms ? day(req.from_ms) : 'вся история') + ' – ' + (req.to_ms ? day(req.to_ms) : 'сейчас'));
    add('сделки в окне', utc(cov.from_ms) + ' – ' + utc(cov.to_ms) + ' UTC');
    add('источник', h.source_route || '—');
    if (h.truncated) add('УСЕЧЕНО', {MAX_TRADES: 'больше 50 000 сделок: статистика по последним', DEADLINE: 'Grid не успел: статистика по прочитанным',
      SAME_MILLISECOND_PAGE: 'страница из одной миллисекунды'}[h.truncated_reason] || h.truncated_reason, 'bad');
    if (h.note) box.append(el('span', h.note));
  }
  /** The result in one sentence, for a reader who does not know the terms below it. */
  function plain(st) {
    const box = $('sv-plain'); if (!box) return;
    if (!st.trades) { box.textContent = 'За этот период закрытых сделок нет. Выберите другой период или вариант.'; return; }
    const avg = fin(st.avg_pct) ? st.avg_pct : null;
    box.textContent = `Закрытых сделок ${st.trades.toLocaleString('ru-RU')}, прибыльных ${pct(st.win_rate)}. ` + (avg == null ? '' :
      `В среднем ${signed(avg, 3)} % на сделку после комиссий: за этот период стратегия ${avg > 0 ? 'в плюсе, но это ещё не доказательство. Выводы собраны в разделе «Результаты».' : avg < 0 ? 'теряет деньги.' : 'вышла в ноль.'}`);
  }
  function cards(st) {
    plain(st);
    const u = st.unit, box = $('sv-cards'), ex = st.exits || {};
    const share = k => (ex[k] ? pct(ex[k].share) + ' (' + ex[k].trades + ')' : '0');
    const tp = st.tp_check || {};
    const list = [
      ['Сделок (закрыто)', st.trades + (st.open ? ' + ' + st.open + ' откр.' : '')], ['Win rate', pct(st.win_rate)],
      ['Средняя, ' + u, signed(st.avg, 3), cls(st.avg)], ['Медиана, ' + u, signed(st.median, 3), cls(st.median)],
      ['Итог, ' + u, signed(st.total), cls(st.total)], ['Profit factor', st.profit_factor == null ? (st.trades ? 'нет убытков' : '—') : num(st.profit_factor)],
      ['Макс. просадка, ' + u, num(st.max_drawdown)], ['Sharpe (дн., год.)', num(st.sharpe_daily_annualized)],
      ['Sharpe на сделку', num(st.sharpe_per_trade, 3)], ['Средняя, % на сделку', signed(st.avg_pct, 3), cls(st.avg_pct)],
      ['Ср. удержание', dur(st.avg_holding_ms)], ['Медиана удержания', dur(st.median_holding_ms)],
      ['Выход TP', share('TP')], ['Выход SL', share('SL')], ...[['LIQ', 'Ликвидация'], ['TRAIL', 'Подвинутый стоп'], ['CUT', 'Нет подтверждения'], ['FLOW', 'Поток против'], ['CALM', 'Лента успокоилась']].filter(([k]) => ex[k]).map(([k, w]) => [w, share(k)]), ['По времени', share('TIMEOUT')], ['Нет импульса', share('MOMENTUM')], ['Импульс погас', share('FADE')], ['Другое', share('OTHER')],
      ['Комиссии, ' + u, st.fees == null ? '—' : num(st.fees)],
      ['TP < ' + (tp.target_pct || 1) + ' % чистыми', tp.known ? tp.below_target + ' из ' + tp.known : 'нет TP', tp.below_target ? 'warn' : 'pos'],
    ];
    box.replaceChildren(...list.map(([k, v, c]) => { const d = el('div', null, 'sv-card'); d.append(el('span', k), el('b', v, c)); return d; }));
    $('sv-statnote').textContent = 'Итог и просадка — по кривой результата в порядке выходов (пик стартует с 0). Sharpe (дн.) — суммы по дням UTC ' +
      'от первого до последнего выхода, дни без сделок = 0, × √365. Комиссии уже вычтены.';
    const wh = S.sel && S.sel.whole_history;
    if (wh && !wh.error && wh.trades != null) $('sv-statnote').textContent += ` Вся история варианта по данным Grid: ${wh.trades} сделок, ` +
      `прибыльных ${wh.trades ? pct(wh.wins / wh.trades) : '—'}, итог ${signed(wh.net_pnl)} USDT, PF ${num(wh.profit_factor)}, ` +
      `макс. просадка ${num(wh.max_drawdown)} USDT.`;
    else if (wh && wh.error) $('sv-statnote').textContent += ' Итоги всей истории от Grid недоступны.';
    const grp = (rows, key) => table([key, 'Сделок', 'Win', 'Итог, ' + u], rows.map(r => [r.key == null ? 'нет данных' : r.key, r.trades, pct(r.win_rate), signed(r.pnl)]), {num: [false, true, true, true]});
    $('sv-exits').replaceChildren(table(['Выход', 'Сделок', 'Доля'], Object.entries(ex).map(([k, v]) => [REASON[k] || k, v.trades, pct(v.share)]), {num: [false, true, true]}));
    $('sv-months').replaceChildren(grp(st.by_month || [], 'Месяц'));
    $('sv-hours').replaceChildren(grp(st.by_hour || [], 'Час'));
    const reg = st.by_regime || [];
    $('sv-regimes').replaceChildren(grp(reg, 'Режим'),
      ...(reg.length === 1 && reg[0].key == null ? [el('p', 'Источник не передаёт режим рынка (vol_24h / trend_7d) для этих сделок.', 'sv-muted')] : []));
  }
  const COLUMNS = [
    ['Вход UTC', t => utc(t.entry_ms), 'entry_ms'], ['Сторона', t => t.side, 'side'], ['Вход', t => num(t.entry_price, 4), 'entry_price', true],
    ['Выход UTC', t => (t.exit_ms == null ? 'открыта' : utc(t.exit_ms)), 'exit_ms'], ['Выход', t => num(t.exit_price, 4), 'exit_price', true],
    ['Причина', t => REASON[t.exit_reason] || t.exit_reason, 'exit_reason'], ['Кол-во', t => num(t.qty, 6), 'qty', true],
    ['Комиссия', t => num(t.fee, 4), 'fee', true], ['PnL, USDT', t => signed(t.net_pnl, 4), 'net_pnl', true],
    ['PnL, %', t => signed(t.net_pct, 3), 'net_pct', true], ['Удержание', t => dur(t.holding_ms), 'holding_ms', true],
    ['Сигнал входа', t => t.signal || '—', 'signal'],
  ];
  function filtered() {
    const side = $('sv-f-side').value, reason = $('sv-f-reason').value, res = $('sv-f-result').value, text = $('sv-f-text').value.trim().toLowerCase();
    const list = [...S.markers.values()].filter(t => (!side || t.side === side) && (!reason || t.exit_reason === reason) &&
      (!res || (res === 'win' ? t.net_pct > 0 : t.net_pct <= 0)) &&
      (!text || (utc(t.entry_ms) + ' ' + (t.signal || '') + ' ' + (t.exit_detail || '')).toLowerCase().includes(text)));
    const {key, dir} = S.sort;
    return list.sort((a, b) => {
      const x = a[key], y = b[key];
      if (x == null && y == null) return 0; if (x == null) return 1; if (y == null) return -1;
      return (x < y ? -1 : x > y ? 1 : 0) * dir;
    });
  }
  function renderTable() {
    const t = $('sv-table'), head = el('thead'), tr = el('tr');
    COLUMNS.forEach(([name, , key]) => {
      const th = el('th', name); th.dataset.key = key; th.scope = 'col';
      if (S.sort.key === key) th.setAttribute('aria-sort', S.sort.dir > 0 ? 'ascending' : 'descending');
      th.addEventListener('click', () => { S.sort = {key, dir: S.sort.key === key ? -S.sort.dir : -1}; renderTable(); });
      tr.append(th);
    });
    head.append(tr);
    const body = el('tbody'), rows = filtered();
    for (const x of rows.slice(0, 2000)) {
      const r = el('tr'); r.dataset.id = x.id; r.tabIndex = 0;
      if (x.id === S.selected) r.setAttribute('aria-selected', 'true');
      COLUMNS.forEach(([, f, key, isNum]) => {
        const td = el('td', f(x), isNum ? 'num' : null);
        if ((key === 'net_pnl' || key === 'net_pct') && cls(x[key])) td.classList.add(cls(x[key]));
        r.append(td);
      });
      r.addEventListener('click', () => previewTrade(r, x));
      r.addEventListener('keydown', e => { if (e.key === 'Enter') previewTrade(r, x); });
      body.append(r);
    }
    t.replaceChildren(head, body);
    $('sv-f-count').textContent = `показано ${Math.min(rows.length, 2000)} из ${S.markers.size}` +
      (S.sel && S.sel.sent_truncated ? ` (в выборке больше: таблица — последние ${S.sel.trades.length})` : '');
    $('sv-more').hidden = !(S.sel && S.sel.next_end_ms);
  }
  function detailText(t) {
    if (!t) return 'Нажмите на маркер или строку таблицы.';
    const fee = fin(t.fee) ? num(t.fee, 4) + ' USDT' : '—';
    return [
      `${t.side} · выход: ${REASON[t.exit_reason] || t.exit_reason}${t.exit_detail && t.exit_detail !== t.exit_reason ? ' (' + t.exit_detail + ')' : ''}`,
      `Вход   ${utc(t.entry_ms)} UTC @ ${num(t.entry_price, 6)}`,
      `Выход  ${t.exit_ms == null ? 'позиция открыта' : utc(t.exit_ms) + ' UTC @ ' + num(t.exit_price, 6)}`,
      `Удержание ${dur(t.holding_ms)}`,
      `Объём  ${num(t.qty, 6)}${fin(t.notional) ? ' (' + num(t.notional) + ' USDT)' : ''}`,
      `Комиссия ${fee}`,
      `Итог   ${signed(t.net_pnl, 4)} USDT · ${signed(t.net_pct, 3)} %`,
      `TP ${num(t.take_profit, 6)}${fin(t.tp_net_pct) ? ' (цель после комиссий ' + num(t.tp_net_pct, 2) + ' %' + (t.tp_net_pct < 1 ? ' — МЕНЬШЕ 1 %' : '') + ')' : ''} · SL ${num(t.stop_loss, 6)}`,
      `Сигнал ${t.signal || '—'}`,
      t.smc_zone ? `Зона ${t.smc_zone.kind} ${num(t.smc_zone.low,4)}–${num(t.smc_zone.high,4)} · подтверждена ${utc(t.smc_zone.known_ms)} UTC` : null,
      t.regime ? `Режим  ${t.regime}` : null,
    ].filter(Boolean).join('\n');
  }
  function detail(t) { $('sv-trade').textContent = detailText(t); showReason(t, $('sv-reason'), true); }

  // ------------------------------------------------------------ why the trade was entered
  async function reasonOf(t) {
    if (!S.source.startsWith('journal:') || !Number.isSafeInteger(t.level_id) || !R?.parse(S.run)) return null;
    const key = S.source + '|' + t.level_id;
    if (!S.details.has(key)) {
      const d = await getJSON('/api/strategy-view/detail?' + qs({symbol: S.symbol, source: S.source, level_id: t.level_id}));
      if (S.details.size > 500) S.details.clear();
      S.details.set(key, d.detail);
    }
    const zone = R.zone(S.run, S.details.get(key));
    if (zone && !t.smc_zone) { t.smc_zone = zone; draw(); }
    if (!t.shape && (t.shape = R.shape(S.run, S.details.get(key)))) { if (t.id === S.selected) jumpTo(t); else draw(); }
    return R.reason(S.run, S.details.get(key));
  }
  /** Fills ``box``: what happened, the rule with its values, the checks; every other indicator is folded away. */
  async function showReason(t, box, full) {
    if (S.replay) { box.replaceChildren(); return; }
    box.replaceChildren(); box.dataset.trade = t ? t.id : '';
    if (!t) return;
    let r = null, failed = null;
    try { r = await reasonOf(t); } catch (e) { failed = e.message; }
    if (box.dataset.trade !== t.id) return;
    box.append(el('h3', 'Почему вошли'));
    if (!r) {
      box.append(el('p', failed ? 'Причина входа недоступна: ' + failed : t.signal || 'Источник не хранит причину входа.'));
      if (!failed && t.signal) box.append(el('p', 'Значения показателей на момент входа эта стратегия не сохраняла.', 'sv-muted'));
      return;
    }
    box.append(el('p', r.setup), el('p', 'Условие стратегии: ' + r.rule + '.'));
    const list = el('ul');
    for (const c of r.conditions) list.append(el('li', (c.ok == null ? '' : c.ok ? '✓ ' : '✗ ') + c.text, c.ok == null ? '' : c.ok ? 'pos' : 'neg'));
    if (r.conditions.length) box.append(list);
    if (!r.met) box.append(el('p', 'Сохранённые значения не подтверждают условие.', 'neg'));
    const checks = el('p', `Вход проверен по ${r.bySeconds ? 'секундам' : 'минутам'}: ${r.checks} из ${r.checks} проверок пройдены`, 'sv-muted'); checks.title = r.checkNames.join('\n');
    box.append(checks);
    if (!full || !r.others.length) return;                                      // nothing left to unfold
    const more = el('details'); more.append(el('summary', 'Остальные показатели на момент входа'), table(['Показатель', 'Значение'], r.others, {num: [false, true]}));
    box.append(more);
  }

  function tradeFrame(t, bars = 120, from = t.entry_ms) {
    const preferred = Object.hasOwn(TF_MS, t.chart_timeframe) ? t.chart_timeframe : S.tf;
    const duration = (t.exit_ms ?? t.entry_ms) - from;
    return duration <= TF_MS[preferred] * bars * .8 ? preferred :
      Object.keys(TF_MS).find(tf => TF_MS[tf] * bars * .8 >= duration) || '1d';
  }

  async function previewTrade(row, t) {
    if (S.replay) return;
    const existing = $('sv-table').querySelector('.sv-trade-preview');
    const closing = existing?.previousElementSibling === row;
    existing?.remove();
    if (closing) return;
    focusOn(true); select(t.id, true);
    const line = el('tr', null, 'sv-trade-preview'), cell = el('td'), canvas = el('canvas');
    const note = el('p', 'Загрузка свечей…', 'sv-muted');
    canvas.setAttribute('aria-label', 'Участок сделки от входа до выхода');
    cell.colSpan = COLUMNS.length;
    const why = el('div', null, 'sv-reason'), up = el('button', 'К большому графику ↑'); up.type = 'button';
    up.addEventListener('click', () => $('sv-chart').scrollIntoView({block: 'center'}));
    cell.append(note, canvas, why, up); line.append(cell); row.after(line); showReason(t, why, false);
    const tf = tradeFrame(t), step = TF_MS[tf], end = t.exit_ms ?? t.entry_ms;
    try {
      const rows = await getJSON('/api/candles?' + qs({symbol:S.symbol,timeframe:tf,limit:160,end_ms:end+12*step,poc:0}));
      if (!line.isConnected) return;
      const bars = rows.filter(r => r.t + step > t.entry_ms - 12 * step);
      if (!bars.length) { note.textContent = 'Свечи сделки недоступны'; return; }
      note.textContent = `${tf} · ${t.signal || 'Вход'} · ${fin(t.net_pct) ? signed(t.net_pct, 3) + ' % после издержек' : 'результат ещё недоступен'}`;
      const width = Math.max(300, canvas.clientWidth), height = 155;
      canvas.width = width; canvas.height = height;
      const ctx = canvas.getContext('2d'), from = bars[0].t;
      const prices = bars.flatMap(r => [N(r.h), N(r.l)]).concat([t.entry_price, t.exit_price].filter(fin));
      const high = Math.max(...prices), low = Math.min(...prices);
      const x = time => 9 + (width-18)*(time-from)/(bars.at(-1).t+step-from);
      const y = price => 9 + (height-18)*(high-price)/(high-low || 1);
      for (const r of bars) {
        const X=x(r.t+step/2);
        ctx.strokeStyle=ctx.fillStyle=N(r.c)>=N(r.o)?'#26b98f':'#ef5f6f';
        ctx.beginPath(); ctx.moveTo(X,y(N(r.h))); ctx.lineTo(X,y(N(r.l))); ctx.stroke();
        ctx.fillRect(X-2,Math.min(y(N(r.o)),y(N(r.c))),4,Math.max(1,Math.abs(y(N(r.c))-y(N(r.o)))));
      }
      if (fin(t.entry_price) && fin(t.exit_price) && t.exit_ms != null) {
        const color = t.net_pct >= 0 ? '#55d9c0' : '#ff8797';
        ctx.lineWidth=2; arrow(ctx,x(t.entry_ms),y(t.entry_price),x(t.exit_ms),y(t.exit_price),color);
        for (const [time, price] of [[t.entry_ms,t.entry_price], [t.exit_ms,t.exit_price]]) {
          ctx.beginPath(); ctx.arc(x(time),y(price),4,0,Math.PI*2); ctx.fill();
        }
      }
    } catch { if (line.isConnected) note.textContent = 'Свечи сделки недоступны'; }
  }
  function focusOn(on) { S.focus = on; $('sv-all').checked = !on; }
  function select(id, jump) {
    S.selected = id;
    const t = S.markers.get(id);
    detail(t);
    for (const r of $('sv-table').querySelectorAll('tbody tr[data-id]')) r.setAttribute('aria-selected', String(r.dataset.id === id));
    if (t && jump) jumpTo(t); else draw();
  }
  function jumpTo(t) {
    const end = t.exit_ms == null ? t.entry_ms : t.exit_ms;
    const from = Math.min(t.entry_ms, ...(t.shape?.lines || []).map(l => l.points[0][0]));       // the construction is shown whole
    S.tf = tradeFrame(t, S.count, from); $('sv-tf').value = S.tf;
    const mid = (from + end) / 2;
    if (S.rowsTf === S.tf && S.rows.length && mid >= S.rows[0].t && mid <= S.rows[S.rows.length - 1].t + tfMs()) {
      S.right = indexOfTime(mid) + S.count / 2; clampRight(); draw(); afterMove();
    } else loadAround(mid);
  }
  function step(dir) {
    const list = [...S.markers.values()].sort((a, b) => a.entry_ms - b.entry_ms);
    if (!list.length) return;
    const i = list.findIndex(t => t.id === S.selected);
    const next = list[i < 0 ? (dir > 0 ? 0 : list.length - 1) : Math.max(0, Math.min(list.length - 1, i + dir))];
    focusOn(true); select(next.id, true);
  }

  // ------------------------------------------------------------ selection
  function selectedPeriod() {
    const f = $('sv-from').value, t = $('sv-to').value;
    S.fromMs = f ? Date.parse(f + 'T00:00:00Z') : null;
    S.toMs = t ? Date.parse(t + 'T00:00:00Z') + DAY : null;
  }
  async function loadSources() {
    const d = await getJSON('/api/strategy-view/sources');
    S.sources = d;
    const sel = $('sv-source');
    sel.replaceChildren(...d.sources.map(s => { const o = el('option', s.label.replace('Журнал · ', '')); o.value = s.id; return o; }));
    if (S.source && d.sources.some(s => s.id === S.source)) sel.value = S.source;
    S.source = sel.value;
    const audit = $('sv-audit');
    audit.replaceChildren(
      el('p', 'Показываются: журнал стратегий Grid (все входы и выходы на всей истории), научные симуляции Grid, paper-счёт. ' +
        'Слои: уровни старших таймфреймов, реакции у уровней, сигналы микро-агентов, плотности стакана и паттерны — из базы Grid.', 'sv-muted'),
      table(['Источник без отдельных сделок', 'Маршрут', 'Почему не на графике'], d.not_drawable.map(x => [x.source, x.route, x.reason])));
  }
  async function loadRuns() {
    const sel = $('sv-run'), keep = S.run, source = S.source, symbol = S.symbol;
    sel.replaceChildren(el('option', 'загрузка…'));
    try {
      const d = await getJSON('/api/strategy-view/runs?' + qs({symbol: S.symbol, source: S.source}));
      if (source !== S.source || symbol !== S.symbol) return;
      S.historyBounds=d.whole_history || null;
      const runs = d.runs || [];
      S.runs = runs.map(r => ({...r, words: R?.title(r.id) || r.label}));
      $('sv-run-filter').hidden = runs.length < 30; $('sv-run-filter').value = '';
      showRuns(keep);
      if (!runs.length) sel.replaceChildren(el('option', d.configured === false ? 'Grid не настроен' : 'нет вариантов'));
    } catch (e) { if (source === S.source && symbol === S.symbol) { sel.replaceChildren(el('option', 'недоступно: ' + e.message)); S.run = ''; } }
  }
  /** The runs that contain every word of the filter; the chosen one stays when it is among them. */
  function showRuns(keep) {
    const words = $('sv-run-filter').value.toLowerCase().split(/\s+/).filter(Boolean), sel = $('sv-run');
    const list = S.runs.filter(r => { const text = (r.id + ' ' + r.words).toLowerCase(); return words.every(w => text.includes(w)); });
    sel.replaceChildren(...list.map(r => {
      const o = el('option', r.words + (r.trades != null ? ` · ${r.trades} сд.` : '') + (fin(r.net_pnl) ? ` · ${signed(r.net_pnl, 0)} $` : fin(r.net_bps) ? ` · ${signed(r.net_bps, 0)} б.п.` : ''));
      o.value = r.id; o.title = r.id; return o;
    }));
    if (!list.length) sel.replaceChildren(el('option', 'ничего не найдено'));
    if (keep && list.some(r => r.id === keep)) sel.value = keep;
    S.run = list.length ? sel.value : '';
  }
  async function entryStats() {
    const box = $('sv-entry-stats'), run = S.run;
    const known = R?.parse(run);
    const own = known?.research || known?.winners || known?.learned || known?.smart || known?.known || known?.flow || known?.conductor || known?.designed || known?.account || known?.sphere || known?.tape || known?.search;
    $('sv-configs').hidden = !own && !known?.scalp; $('sv-entry').hidden = !known || !!own;
    if (own) return allSettings(known, run);
    if (known?.scalp) allSettings(known, run);
    if ($('sv-entry').hidden) return;
    try {
      const d = await getJSON('/api/strategy-view/entry-stats?' + qs({symbol: S.symbol, source: S.source, run}));
      if (S.run !== run) return;
      const rows = R.statRows(d.rows || []), sure = rows.filter(r => r.sure), kept = sure.filter(r => r.kept);
      const bp = v => (fin(v) ? signed(v / 100, 3) : '—');
      const t = table(['Показатель при входе', 'Значение', 'Сделок', 'Прибыльных', 'Средняя, %', 'Остальные, %', 'Отличие', 'Средняя в 2026, %'],
        rows.slice(0, 60).map(r => [r.name, r.range, r.trades, pct(r.win_rate), bp(r.net_bps), bp(r.rest_bps), r.sure ? 'надёжно' : 'может быть случайным', bp(r.sealed_net_bps)]),
        {num: [false, false, true, true, true, true, false, true]});
      [...t.querySelectorAll('tbody tr')].forEach((tr, i) => { for (const [c, v] of [[4, rows[i].net_bps], [7, rows[i].sealed_net_bps]]) if (cls(v)) tr.children[c].classList.add(cls(v)); });
      box.replaceChildren(el('p', rows.length ? `Все входы этого семейства (${d.family}) без отбора, до 2026 года, после издержек. Диапазонов ${rows.length}, надёжно отличаются ${sure.length}, ` +
        `из них сохранили знак в 2026 году ${kept.length}.` : 'Статистики для этого семейства нет.', 'sv-muted'), ...(rows.length ? [t] : []));
    } catch (e) { box.textContent = 'Статистика входов недоступна: ' + e.message; }
  }
  /** The verdict of a researched strategy and the result of every setting that was tried. */
  async function allSettings(p, run) {
    const box = $('sv-config-rows');
    try {
      const d = await getJSON('/api/strategy-view/configs?' + qs({symbol: S.symbol, source: S.source, name: p.name}));
      if (S.run !== run) return;
      const [head, rows] = R.settingRows(p, d.rows);
      box.replaceChildren(...(d.record ? R.summary(p, d.record).map((s, i) => el('p', s, i ? 'sv-muted' : null)) : []),
        ...(rows.length ? [el('p', `Проверено наборов параметров: ${rows.length}. Лучший по прошлому не обязан быть лучшим дальше.`, 'sv-muted'), table(head, rows, {num: head.map((_, i) => i > 0)})] : []));
    } catch (e) { box.textContent = 'Параметры недоступны: ' + e.message; }
  }
  let selectionEpoch = 0;
  async function loadSelection() {
    const mine=++selectionEpoch;
    selectedPeriod();
    S.symbol = $('sv-symbol').value.trim().toUpperCase() || 'BTCUSDT';
    history.replaceState(null, '', '?' + qs({symbol: S.symbol, source: S.source, run: S.run, from: $('sv-from').value, to: $('sv-to').value}));
    if (!S.run) { $('sv-honesty').textContent = 'Нет варианта для выбранного источника.'; return; }
    $('sv-honesty').textContent = 'Загрузка сделок и статистики…';
    const identity=[S.symbol,S.source,S.run,S.fromMs,S.toMs].join('|');
    try {
      const d = await getJSON('/api/strategy-view/trades?' + qs({symbol: S.symbol, source: S.source, run: S.run, start_ms: S.fromMs, end_ms: S.toMs}), 40000);
      if (mine!==selectionEpoch || S.replay || identity!==[S.symbol,S.source,S.run,S.fromMs,S.toMs].join('|')) return;
      S.sel = d; S.selected = null; S.markerKey = ''; focusOn(false);
      setTrades(d.trades || []);
      honesty(d); cards(d.stats || {}); renderTable(); detail(null);
      patterns(); entryStats();
      const newest = (d.trades || [])[0];
      if (newest) { select(newest.id, true); } else loadAround(S.toMs);
    } catch (e) {
      if (mine!==selectionEpoch || S.replay || identity!==[S.symbol,S.source,S.run,S.fromMs,S.toMs].join('|')) return;
      $('sv-honesty').textContent = 'Сделки недоступны: ' + e.message;
    }
  }
  async function loadMore() {
    const sel = S.sel;
    if (!sel || !sel.next_end_ms) return;
    try {
      const d = await getJSON('/api/strategy-view/trades?' + qs({symbol: S.symbol, source: S.source, run: S.run, stats: 0,
        start_ms: S.fromMs, end_ms: sel.next_end_ms}));
      if (S.sel !== sel) return;
      for (const t of d.trades || []) if (typeof t.id === 'string') S.markers.set(t.id, t);
      sel.next_end_ms = d.next_end_ms;
      renderTable(); draw();
    } catch (e) { $('sv-f-count').textContent = 'Более старые сделки недоступны: ' + e.message; }
  }

  // ------------------------------------------------------------ every source at once
  async function overview() {
    const box = $('sv-overview'), list = (S.sources && S.sources.sources) || [], symbol = S.symbol;
    const rows = [];
    let next = 0;
    const read = async s => {
      try {
        const d = await getJSON('/api/strategy-view/runs?' + qs({symbol, source: s.id}), 40000);
        const runs = d.runs || [], n = runs.reduce((a, r) => a + (fin(r.trades) ? r.trades : 0), 0);
        const best = runs.filter(r => fin(r.net_pnl) || fin(r.net_bps))[0];
        return [s, d.configured === false ? 'Grid не настроен' : d.status || 'OK', runs.length, n,
          best ? best.id + ' ' + (fin(best.net_pnl) ? signed(best.net_pnl) + ' $' : signed(best.net_bps, 1) + ' б.п.') : '—'];
      } catch (e) { return [s, 'недоступно', '—', '—', '—']; }
    };
    // two at a time: the totals of all families must not hold up the chart, the browser keeps only six requests open
    await Promise.all([0, 1].map(async () => { while (next < list.length && symbol === S.symbol) { const i = next++; rows[i] = await read(list[i]); } }));
    if (symbol !== S.symbol) return;
    const t = table(['Источник', 'Режим', 'Состояние', 'Вариантов / прогонов', 'Сделок', 'Лучший вариант'],
      rows.map(([s, st, runs, n, best]) => [s.label.replace('Журнал · ', ''), s.mode === 'PAPER' ? 'paper' : 'симуляция', st, runs, n, best]), {num: [false, false, false, true, true, false]});
    [...t.querySelectorAll('tbody tr')].forEach((tr, i) => {
      const s = rows[i][0];
      tr.dataset.source = s.id; tr.tabIndex = 0; tr.style.cursor = 'pointer';
      if (s.id === S.source) tr.setAttribute('aria-current', 'true');
      const go = async () => { $('sv-source').value = s.id; S.source = s.id; S.run = ''; await loadRuns(); await loadSelection(); };
      tr.addEventListener('click', go); tr.addEventListener('keydown', e => { if (e.key === 'Enter') go(); });
    });
    box.replaceChildren(t, el('p', 'Сигналы микро-агентов, уровни, реакции, плотности и паттерны — слои графика выше. ' +
      'Протокол, кампании и оркестратор — ниже: у них нет отдельных сделок, только метрики и вердикты.', 'sv-muted'));
  }
  async function patterns() {
    const box = $('sv-patterns');
    if (!S.source.startsWith('journal:')) { box.textContent = 'Только для стратегий журнала.'; return; }
    try {
      const d = await getJSON('/api/strategy-journal/patterns?' + qs({symbol: S.symbol, strategy: S.source.split(':')[1]}));
      const r = d.report;
      if (!r) { box.textContent = 'Поиск закономерностей ещё не проводился.'; return; }
      const cond = p => Object.entries(p.conditions || {}).map(([k, v]) => k + ': ' + v).join(', ') || 'без условий';
      box.replaceChildren(el('p', `Проверено условий ${r.tested}, прошли на старой части ${r.discovered}, подтвердились на новой ${r.confirmed}.`),
        table(['Вариант', 'Условия', 'Старая, б.п.', 'Новая, б.п.', 'Сделок (нов.)', 'Вывод'], (r.patterns || []).slice(0, 15).map(p => [
          p.variant, cond(p), num(p.discovery && p.discovery.net_bps, 1), num(p.validation && p.validation.net_bps, 1),
          p.validation && p.validation.trades, p.confirmed ? 'подтверждено' : p.discovered ? 'не подтвердилось' : 'случайность']),
        {num: [false, false, true, true, true, false]}));
    } catch (e) { box.textContent = 'Закономерности недоступны: ' + e.message; }
  }
  async function research() {
    const box = $('sv-research'), parts = [];
    const [orc, res] = await Promise.allSettled([getJSON('/api/research/orchestrations?limit=20'),
      getJSON('/api/research?' + qs({symbol: S.symbol}))]);
    if (orc.status === 'fulfilled') {
      const hyps = (orc.value.orchestrations || []).flatMap(o => (o.hypotheses || []).map(h => ({o, h})));
      const t = table(['Оркестрация', 'Статус', 'Цепочка', 'Вердикт', 'Кампания'], hyps.slice(0, 40).map(({o, h}) =>
        [o.name, o.status, h.chain, h.verdict || h.status, h.campaign_id ? 'отчёт' : '—']));
      [...t.querySelectorAll('tbody tr')].forEach((tr, i) => {
        const id = hyps[i].h.campaign_id;
        if (!id) return;
        tr.style.cursor = 'pointer';
        tr.addEventListener('click', () => report(id));
      });
      parts.push(el('p', 'Кампании и оркестратор: только исторические окна, финальный holdout запечатан.', 'sv-muted'), t);
    } else parts.push(el('p', 'Оркестратор недоступен.', 'sv-muted'));
    if (res.status === 'fulfilled' && Array.isArray(res.value)) {
      parts.push(el('p', 'Результаты бэктестов Math / Grid по инструменту (протокол):', 'sv-muted'),
        table(['Прогон', 'Стратегия', 'Версия', 'Метрики'], res.value.slice(0, 30).map(r => [String(r.run_id).slice(0, 16), r.strategy, r.version,
          Object.entries(r.metrics || {}).filter(([, v]) => fin(v)).slice(0, 5).map(([k, v]) => k + ' ' + num(v, 3)).join(' · ')])));
    } else parts.push(el('p', 'Результаты бэктестов недоступны.', 'sv-muted'));
    box.replaceChildren(...parts);
  }
  async function report(id) {
    const box = $('sv-report');
    box.textContent = 'Загрузка отчёта…';
    try {
      const r = await getJSON('/api/research/campaign-report?' + qs({id}));
      const full = (r.contribution || {}).full || {}, st = r.statistics || {};
      box.textContent = `Кампания ${id.slice(0, 8)} · ${r.status} · вердикт ${r.verdict || '—'}\n` +
        `полная стратегия: net PnL после издержек ${num(full.net_pnl)}, сделок ${full.trades ?? '—'}, Sharpe (год) ${num(full.sharpe_annual_mean)}\n` +
        `DSR ${num(st.dsr_median, 3)} · SPA p ${num(st.spa_p_median, 3)} · holdout: ${r.holdout || 'запечатан'}`;
    } catch (e) { box.textContent = 'Отчёт недоступен: ' + e.message; }
  }

  // ------------------------------------------------------------ interaction
  function bind() {
    const c = $('sv-chart');
    let drag = null;
    c.addEventListener('pointerdown', e => { drag = {x: e.clientX, right: S.right, moved: false}; c.setPointerCapture(e.pointerId); c.style.cursor = 'grabbing'; });
    c.addEventListener('pointermove', e => {
      if (drag) {
        const g = geometry(), dxp = e.clientX - drag.x;
        if (Math.abs(dxp) > 3) drag.moved = true;
        S.right = drag.right - dxp / g.dx; clampRight(); draw(); return;
      }
      hover(e);
    });
    c.addEventListener('pointerup', e => {
      c.style.cursor = 'grab';
      if (drag && !drag.moved) {
        const h = hit(e), t = h?.id ? S.markers.get(h.id) : null;
        $('sv-popup').hidden = !t;
        if (t) { $('sv-tip').hidden = true; $('sv-popup-text').textContent = detailText(t); showReason(t, $('sv-popup-reason'), false); focusOn(true); select(h.id, true); }
      }
      if (drag && drag.moved) afterMove();
      drag = null;
    });
    c.addEventListener('pointerleave', () => { $('sv-tip').hidden = true; });
    c.addEventListener('wheel', e => {
      e.preventDefault();
      const g = geometry(), r = c.getBoundingClientRect(), frac = (e.clientX - r.left - g.pad.l) / g.pw;
      const anchor = g.first + frac * S.count, k = e.deltaY > 0 ? 1.15 : 1 / 1.15;
      S.count = Math.max(20, Math.min(600, Math.round(S.count * k)));
      S.right = anchor + (1 - frac) * S.count; clampRight(); draw(); afterMove();
    }, {passive: false});
    new ResizeObserver(() => requestAnimationFrame(draw)).observe(c);
    $('sv-tf').addEventListener('change', () => {
      if (S.replay) return;
      const r = viewRange(); S.tf = $('sv-tf').value; loadAround(r ? (r.start + r.end) / 2 : null);
    });
    $('sv-latest').addEventListener('click', () => { if (!S.replay) loadAround(null); });
    $('sv-all').addEventListener('change', () => { S.focus = !$('sv-all').checked; draw(); });
    for (const id of ['sv-candle-patterns', 'sv-smart', 'sv-news']) $(id).addEventListener('change', draw);
    $('sv-clusters').addEventListener('change', () => {
      const on = $('sv-clusters').checked; $('sv-clustermsg').textContent = '';
      const width = $('sv-chart').clientWidth;
      if (on && width / S.count < 20) {        // wide enough candles to read the volume inside
        const t = S.selected && S.markers.get(S.selected), mid = t ? indexOfTime(t.entry_ms) : S.right - S.count / 2;
        S.count = Math.max(20, Math.floor(width / 24)); S.right = mid + S.count / 2; clampRight();
      }
      draw(); afterMove();
    });
    $('sv-run-filter').addEventListener('input', () => showRuns(S.run));
    $('sv-popup-close').addEventListener('click', () => { $('sv-popup').hidden = true; });
    document.addEventListener('keydown', e => { if (e.key === 'Escape') $('sv-popup').hidden = true; });
    $('sv-prev').addEventListener('click', () => step(-1));
    $('sv-next').addEventListener('click', () => step(1));
    $('sv-source').addEventListener('change', async () => { S.source = $('sv-source').value; S.run = ''; await loadRuns(); });
    $('sv-run').addEventListener('change', () => { S.run = $('sv-run').value; });
    $('sv-symbol').addEventListener('change', async () => { S.symbol = $('sv-symbol').value.trim().toUpperCase(); await loadRuns(); overview(); research(); });
    $('sv-load').addEventListener('click', loadSelection);
    $('sv-more').addEventListener('click', loadMore);
    for (const b of document.querySelectorAll('.sv-presets button')) b.addEventListener('click', () => {
      const days = Number(b.dataset.days);
      $('sv-from').value = days ? new Date(Date.now() - days * DAY).toISOString().slice(0, 10) : '';
      $('sv-to').value = '';
      for (const o of document.querySelectorAll('.sv-presets button')) o.setAttribute('aria-pressed', String(o === b));
      loadSelection();
    });
    for (const b of document.querySelectorAll('[data-layer]')) b.addEventListener('change', () => { S.layerKey = ''; loadLayers(); });
    for (const id of ['sv-f-side', 'sv-f-reason', 'sv-f-result', 'sv-f-text']) $(id).addEventListener('input', renderTable);
  }
  function hit(e) {
    const r = $('sv-chart').getBoundingClientRect(), px = e.clientX - r.left, py = e.clientY - r.top;
    let best = null, bd = 81;
    for (const h of S.hits) { const d = (h.x - px) ** 2 + (h.y - py) ** 2; if (d < bd) { bd = d; best = h; } }
    return best;
  }
  function hover(e) {
    const h = hit(e), tip = $('sv-tip'), box = $('sv-chart').getBoundingClientRect();
    let text = h ? null : candlePatterns?.hit(e.clientX - box.left, e.clientY - box.top) || smartMoney?.hit(e.clientX - box.left, e.clientY - box.top) || newsEvents?.hit(e.clientX - box.left, e.clientY - box.top);
    if (!h && !text) { tip.hidden = true; return; }
    if (!h) { /* a candle pattern: its lines are ready */ }
    else if (h.id) {
      const t = S.markers.get(h.id);
      text = `${t.side} ${h.kind === 'entry' ? 'вход' : 'выход ' + (REASON[t.exit_reason] || t.exit_reason)}\n` +
        `вход ${utc(t.entry_ms)} @ ${num(t.entry_price, 4)}\nвыход ${t.exit_ms == null ? 'открыта' : utc(t.exit_ms) + ' @ ' + num(t.exit_price, 4)}\n` +
        `итог ${signed(t.net_pnl, 4)} USDT · ${signed(t.net_pct, 3)} % · комиссия ${num(t.fee, 4)}\nудержание ${dur(t.holding_ms)}\n${t.signal || ''}`;
    } else {
      const l = h.layer;
      text = h.kind === 'reaction' ? `${l.event_type} · ${l.timeframe} ${l.kind} @ ${l.level_price}\n${utc(l.t)} · ${l.direction || ''}\n` +
        Object.entries(l.outcome || {}).map(([k, v]) => k + ' ' + num(v, 2)).join(' · ')
        : h.kind === 'signal' ? `микро-агент ${l.agent} · ${l.state}\n${utc(l.t)} · ${l.direction} · score ${num(l.score, 2)}`
        : `паттерн ${l.pattern} · ${l.direction}\n${utc(l.t)} · сила ${num(l.strength, 2)}`;
    }
    tip.textContent = text; tip.hidden = false;
    const r = $('sv-chart').getBoundingClientRect();
    const at = h || {x: e.clientX - r.left, y: e.clientY - r.top};
    tip.style.left = Math.min(r.width - 300, at.x + 12) + 'px'; tip.style.top = Math.max(0, at.y + 12) + 'px';
  }

  async function start() {
    const p = new URLSearchParams(location.search);
    S.symbol = (p.get('symbol') || 'BTCUSDT').toUpperCase(); $('sv-symbol').value = S.symbol;
    S.source = p.get('source') || ''; S.run = p.get('run') || '';
    if (p.get('from')) $('sv-from').value = p.get('from');
    if (p.get('to')) $('sv-to').value = p.get('to');
    S.tf = $('sv-tf').value;
    bind(); draw();
    getJSON('/api/instruments').then(list => {
      if (Array.isArray(list)) $('sv-symbols').replaceChildren(...list.slice(0, 2000).map(s => { const o = el('option'); o.value = s; return o; }));
    }).catch(() => {});
    try { await loadSources(); } catch (e) { $('sv-honesty').textContent = 'Список источников недоступен: ' + e.message; return; }
    await loadRuns();
    if (S.run) {
      await loadSelection();
      overview(); research();                                                    // after the chosen strategy, not before it
      if (p.get('replay') === '1') window.dispatchEvent(new Event('terminan:strategy-ready'));
      const target = p.get('trade');
      if (target) {
        const [ms, tf, type, price, signal] = target.split(':');
        const trade = [...S.markers.values()].find(t => {
          const [a,b,c,d,e] = t.id.split(':');
          return a===ms && b===tf && c===type && Number(d)===Number(price) && (!signal || !e || e===signal);
        });
        if (trade) { focusOn(true); select(trade.id,true); }
      }
    } else { loadAround(null); overview(); research(); }
  }

  let replayBackup = null;
  function replayFrame(frame) {
    if (!replayBackup) {
      replayBackup = Object.fromEntries(['rows','rowsTf','markers','selected','right','count','clusters','layers','focus','tf'].map(k=>[k,S[k]]));
      replayBackup.clusterChecked=$('sv-clusters').checked;
      S.epoch++; clearTimeout(moveTimer); S.loading=false;
      $('sv-popup').hidden=true; $('sv-tip').hidden=true;
      $('sv-table').closest('.sv-bottom').hidden=true;
      $('sv-cards').parentElement.hidden=true;
    }
    S.replay=frame; S.rows=cleanRows(frame.rows); S.rowsTf=S.tf; setTrades(frame.trades);
    S.layers=null; S.focus=false;
    S.count=$('sv-replay-mode').value==='clusters' ? Math.max(20,Math.floor($('sv-chart').clientWidth/26)) : 70;
    S.right=S.rows.length-1+S.count*.15;
    const event=frame.events.at(-1), latest=frame.trades.slice().sort((a,b)=>a.entry_ms-b.entry_ms).at(-1);
    S.selected=event?.trade.id || latest?.id || null;
    S.clusters=frame.frame?.clusters || null;
    draw();
  }
  function endReplay() {
    S.replay=null; S.epoch++;
    if(replayBackup){$('sv-clusters').checked=replayBackup.clusterChecked;delete replayBackup.clusterChecked;Object.assign(S,replayBackup);$('sv-tf').value=S.tf;replayBackup=null;}
    $('sv-table').closest('.sv-bottom').hidden=false;
    $('sv-cards').parentElement.hidden=false;
    renderTable();detail(S.markers.get(S.selected));draw();
    if(!S.rows.length)loadAround(S.markers.get(S.selected)?.entry_ms??null);
  }
  window.StrategyView = {get state() { return S; }, viewRange, select, draw, replayFrame, endReplay};
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
})();
