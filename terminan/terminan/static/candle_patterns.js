// Candle patterns on a price chart: markers of the chart's own candles and
// boxes around the candles of the next longer timeframes. Grid finds them
// (/api/candle-patterns); this file only names, places and draws them. Used by
// static/terminal.js and static/strategy_view.js; tests/js/candle_patterns.test.mjs.
// DISPLAY ONLY: a pattern describes closed candles, it is not a signal to trade.

export const PATTERNS = Object.freeze({
  pin_bar: ['ПИН', 'Пин-бар', 'длинная тень: цену не пустили дальше'],
  engulfing: ['ПОГ', 'Поглощение', 'тело свечи перекрыло тело предыдущей, противоположной'],
  outside_bar: ['ВНЕ', 'Внешний бар', 'свеча обновила и максимум, и минимум предыдущей'],
  inside_bar: ['ВНТ', 'Внутренний бар', 'свеча целиком внутри предыдущей: сжатие, направления нет'],
  range_expansion: ['ИМП', 'Импульс', 'размах не меньше двух обычных и закрытие у края'],
  three_bar_reversal: ['3СВ', 'Разворот из трёх свечей', 'экстремум в средней свече, третья закрылась за краем первой'],
});
const TF_NAME = {'1m': '1м', '3m': '3м', '5m': '5м', '15m': '15м', '30m': '30м', '1h': '1ч', '2h': '2ч', '4h': '4ч', '6h': '6ч', '12h': '12ч', '1d': '1д'};
const UP = '#5be3ab', DOWN = '#ff8299', FLAT = '#8ea2b7', MAX_BOXES = 24, REFRESH_MS = 20000, MAX_CANDLES = 980;
export const tfName = tf => TF_NAME[tf] || tf;

/** Own-timeframe patterns per candle: Map(t -> {up, down, flat}). */
export function markers(events, own) {
  const out = new Map();
  for (const e of events) {
    if (e.tf !== own || !Object.hasOwn(PATTERNS, e.pattern)) continue;
    let m = out.get(e.t);
    if (!m) out.set(e.t, m = {up: [], down: [], flat: []});
    m[e.direction > 0 ? 'up' : e.direction < 0 ? 'down' : 'flat'].push(e);
  }
  return out;
}

/** Boxes of the longer timeframes in the view, one per candle, the newest MAX_BOXES. Inside bars are left out. */
export function boxes(events, own, view) {
  const by = new Map();
  for (const e of events) {
    if (e.tf === own || !e.direction || !Object.hasOwn(PATTERNS, e.pattern) || e.known_ms <= view.from || e.from_ms >= view.to) continue;
    const key = e.tf + '|' + e.t, b = by.get(key);
    if (!b) by.set(key, {tf: e.tf, from: e.from_ms, to: e.known_ms, hi: e.high, lo: e.low, list: [e]});
    else { b.from = Math.min(b.from, e.from_ms); b.hi = Math.max(b.hi, e.high); b.lo = Math.min(b.lo, e.low); b.list.push(e); }
  }
  return [...by.values()].sort((a, b) => b.to - a.to).slice(0, MAX_BOXES);
}

export function codes(list) { return [...new Set(list.map(e => PATTERNS[e.pattern][0]))].join(' '); }

export function lines(list) {
  const at = t => new Date(t).toISOString().slice(0, 16).replace('T', ' ');
  return list.flatMap(e => {
    const [, name, why] = PATTERNS[e.pattern];
    return [`${e.direction > 0 ? '▲' : e.direction < 0 ? '▼' : '•'} ${name} · ${tfName(e.tf)}`, `  ${why}`, `  известен с ${at(e.known_ms)} UTC`];
  });
}

/** Loads and draws. `redraw` is called when new patterns arrived. */
export function create({redraw, fetchJSON, now = () => Date.now()}) {
  const L = {key: '', from: 0, to: 0, events: [], own: null, by: new Map(), busy: false, error: null, until: 0, hits: [], drawn: 0};
  async function ensure(symbol, tf, tfMs, from, to) {
    const key = symbol + '|' + tf, same = L.key === key;
    if (L.busy || same && from >= L.from && to <= L.to && now() < L.until) return;
    const pad = Math.max(0, Math.min((to - from) / 2, (MAX_CANDLES * tfMs - (to - from)) / 2));
    const a = Math.max(0, Math.floor((from - pad) / tfMs) * tfMs), b = Math.min(Math.ceil((to + pad) / tfMs) * tfMs, a + MAX_CANDLES * tfMs);
    L.busy = true;
    if (!same) Object.assign(L, {events: [], by: new Map()});
    try {
      const v = await fetchJSON('/api/candle-patterns?' + new URLSearchParams({symbol, timeframe: tf, start_ms: a, end_ms: b}));
      if (v.state !== 'OK' || v.trading_authorized !== false) throw Error(v.state || 'contract');
      Object.assign(L, {key, from: a, to: b, events: v.events, own: v.own, by: markers(v.events, v.own), error: null,
        until: b > now() - 2 * tfMs ? now() + REFRESH_MS : Infinity});
    } catch (e) { Object.assign(L, {key, from: a, to: b, error: 'свечные паттерны недоступны: ' + e.message, until: now() + REFRESH_MS}); }
    finally { L.busy = false; redraw(); }
  }
  /** geo: {symbol, tf, tfMs, rows, start, end, dx, xAt(i), y(p), left, right, top, bottom} with end exclusive. */
  function draw(g, geo) {
    L.hits = []; L.drawn = 0;
    const {rows, start, end, dx, y} = geo;
    if (end <= start) return;
    const from = rows[start].t, to = rows[end - 1].t + geo.tfMs;
    if (to - from <= MAX_CANDLES * geo.tfMs) ensure(geo.symbol, geo.tf, geo.tfMs, from, to);
    if (L.key !== geo.symbol + '|' + geo.tf) return;
    g.save(); g.beginPath(); g.rect(geo.left, geo.top, geo.right - geo.left, geo.bottom - geo.top); g.clip(); g.textBaseline = 'middle';
    const x0 = geo.xAt(start) - dx / 2, xt = t => x0 + (t - from) / geo.tfMs * dx;
    for (const b of boxes(L.events, L.own, {from, to})) {
      const X = xt(b.from), w = Math.max(3, xt(b.to) - X), Y = y(b.hi), h = Math.max(3, y(b.lo) - Y), sum = b.list.reduce((s, e) => s + e.direction, 0);
      const color = sum > 0 ? UP : sum < 0 ? DOWN : FLAT;
      g.strokeStyle = color + '99'; g.lineWidth = 1; g.setLineDash([4, 3]); g.strokeRect(X + .5, Y - 1.5, w, h + 3); g.setLineDash([]);
      g.font = '10px "JetBrains Mono",Consolas,monospace'; g.textAlign = 'left'; g.fillStyle = color;
      g.fillText(tfName(b.tf) + ' ' + codes(b.list), Math.max(geo.left + 2, X + 2), Math.max(geo.top + 7, Y - 9));
      L.hits.push({x: X, y: Y - 16, w, h: 18, list: b.list}); L.drawn++;
    }
    for (let i = start; i < end; i++) {
      const m = L.by.get(rows[i].t); if (!m) continue;
      const X = geo.xAt(i), s = Math.max(2.5, Math.min(5, dx * .3));
      for (const [list, color, k] of [[m.up, UP, 1], [m.down, DOWN, -1], [m.flat, FLAT, 1]]) {
        if (!list.length || list === m.flat && (dx < 6 || m.up.length)) continue;
        const Y = y(Number(k > 0 ? rows[i].l : rows[i].h)) + k * 5;
        g.fillStyle = color; g.beginPath();
        if (list === m.flat) g.arc(X, Y + 1, 1.8, 0, 7);
        else { g.moveTo(X, Y); g.lineTo(X - s, Y + k * s * 1.5); g.lineTo(X + s, Y + k * s * 1.5); g.closePath(); }
        g.fill();
        const text = codes(list);
        if (list !== m.flat && text.length * 5.6 + 2 <= dx) { g.font = '9px Consolas,monospace'; g.textAlign = 'center'; g.fillText(text, X, Y + k * (s * 1.5 + 7)); }
        L.hits.push({x: X - Math.max(4, dx / 2), y: k > 0 ? Y - 2 : Y - s * 1.5 - 2, w: Math.max(8, dx), h: s * 1.5 + 4, list}); L.drawn++;
      }
    }
    g.restore();
  }
  function hit(X, Y) { const h = L.hits.findLast(b => X >= b.x && X <= b.x + b.w && Y >= b.y && Y <= b.y + b.h); return h ? lines(h.list).join('\n') : null; }
  return {draw, hit, clear() { L.hits = []; L.drawn = 0; }, get error() { return L.error; }, get drawn() { return L.drawn; }, get hits() { return L.hits; }};
}
globalThis.TerminanCandlePatterns = {create, lines, tfName};
