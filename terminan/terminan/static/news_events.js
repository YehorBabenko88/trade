// News on a price chart: when the world suddenly wrote more than usual about something (GDELT 2.0), and what was being
// written where the price turned. Grid keeps the surges (/api/news); this file only names, places and draws them.
// Used by static/terminal.js and static/strategy_view.js; tests/js/news_events.test.mjs.
// DISPLAY ONLY: headlines are texts of strangers, shown as plain text; a surge is not a signal to trade, and news near a
// peak does not prove that it turned the price (docs/NEWS.md tells how often that is so by chance).

export const LINES = Object.freeze({
  CRYPTO: ['крипта', 1], RULES: ['законы о крипте', 1], CRIME: ['взломы и мошенничество', 1], MONEY: ['большие деньги в крипте', 1],
  FALL: ['падение крипты', 1], RISE: ['рост крипты', 1], FED: ['ставки и центробанки', 0], INFLATION: ['инфляция', 0], MARKETS: ['фондовый рынок', 0],
  TRADE: ['пошлины и санкции', 0], WAR: ['война', 0], DISEASE: ['эпидемии', 0], WORLD: ['все новости мира', 0], CONFLICT: ['столкновения держав', 0],
});
const CRYPTO = '#c79bff', WORLD = '#f2b84b', REFRESH_MS = 120000, MAX_CANDLES = 1000, SIDE = 10, LANE = 11;
const at = t => new Date(t).toISOString().slice(0, 16).replace('T', ' ');

/** Candles that stand above (1) or below (-1) the ``SIDE`` candles on either side: known only afterwards. */
export function turns(rows, start, end) {
  const out = new Map();
  for (let i = Math.max(start, SIDE); i < Math.min(end, rows.length - SIDE); i++) {
    let top = true, low = true;
    for (let j = i - SIDE; j <= i + SIDE && (top || low); j++) {
      if (j === i) continue;
      if (+rows[j].h >= +rows[i].h) top = false;
      if (+rows[j].l <= +rows[i].l) low = false;
    }
    if (top !== low) out.set(i, top ? 1 : -1);
  }
  return out;
}

export function lines(events, turn = 0) {
  const out = turn ? [turn > 0 ? 'Вершина: цена после этого пошла вниз' : 'Впадина: цена после этого пошла вверх', '  видно только задним числом; новость рядом не значит, что причина в ней'] : [];
  for (const e of events) {
    out.push(`● ${LINES[e.line][0]}: всплеск ${Number(e.burst).toFixed(1)}, статей за час ${e.articles}`, `  с ${at(e.t)} по ${at(e.until_ms)} UTC`);
    if (e.tone != null && Math.abs(e.tone) >= 2) out.push(e.tone > 0 ? '  тон лучше обычного' : '  тон хуже обычного');
    for (const h of e.headlines) out.push(`  «${h.text}» ${h.outlet}`);
  }
  return out.length ? [...out, 'Источник: The GDELT Project (gdeltproject.org)'] : out;
}

/** Loads and draws. `redraw` is called when news arrived. */
export function create({redraw, fetchJSON, now = () => Date.now()}) {
  const L = {key: '', from: 0, to: 0, by: new Map(), busy: false, error: null, until: 0, hits: [], drawn: 0, peaks: 0};
  async function ensure(tfMs, from, to) {
    const key = String(tfMs), same = L.key === key;
    if (L.busy || same && from >= L.from && to <= L.to && now() < L.until) return;
    const pad = Math.max(0, Math.min((to - from) / 2, (MAX_CANDLES * tfMs - (to - from)) / 2 - tfMs));
    const a = Math.max(0, Math.floor((from - pad) / tfMs) * tfMs), b = Math.min(Math.ceil((to + pad) / tfMs) * tfMs, a + MAX_CANDLES * tfMs);
    L.busy = true;
    if (!same) L.by = new Map();
    try {
      const v = await fetchJSON('/api/news?' + new URLSearchParams({start_ms: a, end_ms: b, bucket_ms: tfMs}));
      if (v.trading_authorized !== false || !Array.isArray(v.events)) throw Error('contract');
      const by = new Map();
      for (const e of v.events) if (Object.hasOwn(LINES, e.line)) by.set(e.candle_ms, [...by.get(e.candle_ms) || [], e]);
      Object.assign(L, {key, from: a, to: b, by, error: v.configured === false ? 'Grid не подключён' : null, until: b > now() - 2 * tfMs ? now() + REFRESH_MS : Infinity});
    } catch (e) { Object.assign(L, {key, from: a, to: b, error: 'новости недоступны: ' + e.message, until: now() + REFRESH_MS}); }
    finally { L.busy = false; redraw(); }
  }
  /** geo: {tfMs, rows, start, end, dx, xAt(i), y(p), left, right, top, bottom} with end exclusive. */
  function draw(g, geo) {
    L.hits = []; L.drawn = L.peaks = 0;
    const {rows, start, end, dx, tfMs} = geo;
    if (end <= start || tfMs > 864e5) return;
    const from = rows[start].t, to = rows[end - 1].t + tfMs;
    if (to - from <= (MAX_CANDLES - 2) * tfMs) ensure(tfMs, from, to);
    if (L.key !== String(tfMs)) return;
    const turned = turns(rows, start, end), Y = geo.bottom - LANE;
    g.save(); g.beginPath(); g.rect(geo.left, geo.top, geo.right - geo.left, geo.bottom - geo.top); g.clip();
    for (let i = start; i < end; i++) {
      const own = L.by.get(rows[i].t) || [], turn = turned.get(i) || 0, near = turn && !own.length && i ? L.by.get(rows[i - 1].t) || [] : own;      // the news may have come a candle earlier
      const X = geo.xAt(i), w = Math.max(8, dx);
      if (own.length) {
        const color = LINES[own[0].line][1] ? CRYPTO : WORLD, r = Math.min(5.5, 1.5 + own[0].burst * .35);
        g.fillStyle = color + 'cc'; g.beginPath(); g.arc(X, Y, r, 0, 7); g.fill();
        L.hits.push({x: X - w / 2, y: Y - 8, w, h: 16, list: own, turn: 0}); L.drawn++;
      }
      if (turn && near.length) {
        const color = LINES[near[0].line][1] ? CRYPTO : WORLD, P = geo.y(+(turn > 0 ? rows[i].h : rows[i].l)) - turn * 7;
        g.strokeStyle = color + '66'; g.lineWidth = 1; g.setLineDash([2, 4]); g.beginPath(); g.moveTo(X, P); g.lineTo(X, Y); g.stroke(); g.setLineDash([]);
        g.strokeStyle = color; g.lineWidth = 1.5; g.beginPath(); g.arc(X, P, 4, 0, 7); g.stroke(); g.lineWidth = 1;
        L.hits.push({x: X - 8, y: P - 8, w: 16, h: 16, list: near, turn}); L.peaks++;
      }
    }
    g.restore();
  }
  function hit(X, Y) { const h = L.hits.findLast(b => X >= b.x && X <= b.x + b.w && Y >= b.y && Y <= b.y + b.h); return h ? lines(h.list, h.turn).join('\n') : null; }
  return {draw, hit, clear() { L.hits = []; L.drawn = L.peaks = 0; }, get error() { return L.error; }, get drawn() { return L.drawn; }, get peaks() { return L.peaks; }, get hits() { return L.hits; }};
}
globalThis.TerminanNewsEvents = {create};
