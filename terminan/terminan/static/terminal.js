// Terminan simulation terminal: chart with overlays, DOM ladder, order ticket,
// simulated orders and statistics. SIMULATION ONLY: every order goes to
// Terminan's /api/paper/* routes, which forward to Grid's paper engine; Grid
// fills them on STORED market data. There is no exchange path anywhere here.
// Everything is polled REST with backoff; there is no streaming socket.
import * as D from './dom_ladder.js';
import * as M from './minute_flow.js';
import {createCurtain} from './cluster_view.js';
import {create as createCandlePatterns} from './candle_patterns.js';
import {create as createSmartMoney} from './smart_money.js';
import {create as createNews} from './news_events.js';
const P = window.TerminanPage;
const $ = id => document.getElementById(id);
const GRID = 'grid.market.v1';
const OVERVIEW_MS = 3000, STATS_MS = 15000, MAX_BACKOFF_MS = 60000;
const REASONS = {
  INVALID_CLIENT_ID: 'неверный идентификатор запроса', INVALID_SYMBOL: 'неверный инструмент', INVALID_SIDE: 'неверная сторона',
  INVALID_TYPE: 'неверный тип ордера', INVALID_QTY: 'неверное количество', INVALID_PRICE: 'неверная цена',
  INVALID_TP: 'неверный TP', INVALID_SL: 'неверный SL', PRICE_REQUIRED: 'нужна цена', PRICE_NOT_ALLOWED: 'у рыночного ордера нет цены',
  TP_WRONG_SIDE: 'TP должен быть по ту сторону цены входа, где прибыль', SL_WRONG_SIDE: 'SL должен быть по ту сторону цены входа, где убыток',
  TP_MIN_NET_AFTER_FEES: 'TP должен давать не меньше 1 % от номинала после обеих комиссий',
  TP_SL_CROSSED: 'TP и SL перепутаны', TP_SL_ON_EXIT_ORDER: 'TP/SL ставятся на ордер входа', NO_POSITION: 'нет позиции для TP/SL/закрытия',
  UNKNOWN_SYMBOL: 'инструмента нет в Grid', UNKNOWN_ACCOUNT: 'нет счёта симуляции', CLIENT_ID_REUSED: 'повтор идентификатора запроса',
  ORDER_NOT_FOUND: 'ордер не найден', ORDER_NOT_WORKING: 'ордер уже не активен', NOTHING_TO_CHANGE: 'нечего менять',
  UNKNOWN_FIELD: 'лишнее поле', INVALID_REQUEST: 'неверный запрос', INVALID_ROLE: 'неверная роль ордера',
  GRID_OPERATOR_TOKEN_REQUIRED: 'Terminan не имеет операторского токена Grid (TERMINAN_GRID_OPERATOR_TOKEN): только просмотр',
  OPERATOR_TOKEN_NOT_CONFIGURED: 'Операторский токен Grid не настроен (TERMINAN_GRID_OPERATOR_TOKEN): только просмотр',
  GRID_NOT_CONFIGURED: 'Grid не настроен (TERMINAN_GRID_URL)', GRID_UNAVAILABLE: 'Grid недоступен',
  PAPER_PROVENANCE_REFUSED: 'запрос отклонён (происхождение)', GRID_REFUSED_REQUEST: 'Grid отклонил запрос',
};
const DATA_STATES = {OK: 'данные есть', WAITING_DATA: 'ждёт первых данных', STALE: 'ДАННЫЕ УСТАРЕЛИ · ждёт',
  GAP: 'РАЗРЫВ ДАННЫХ · окно пропущено', UNKNOWN: 'непрерывность неизвестна · не исполняется'};
const ROLE = {entry: 'вход', tp: 'TP', sl: 'SL', close: 'закрытие'};
const CANCEL = {USER: 'отменён', OCO: 'OCO', POSITION_FLAT: 'позиция закрыта', DATA_GAP: 'разрыв данных',
  REDUCE_ONLY_NO_POSITION: 'нет позиции'};

const S = {
  symbol: P ? P.symbol : 'BTCUSDT', tf: '1m', rows: [], liveRows: [], historical: false,
  olderDone: false, loadingOlder: false,
  offset: 0, count: 120, autoCount: true, book: null, bookAge: null, last: null, overview: null, overviewOk: 0, overviewErr: null,
  failures: 0, mode: 'entry', drag: null, hover: null, strategies: null, stats: null, statsSymbol: null,
  chartBox: null, lines: [],
};

const num = v => (v == null || v === '' ? NaN : Number(v));
const fmt = (v, d) => { const n = num(v); if (!Number.isFinite(n)) return '—'; return d == null ? String(v) : n.toFixed(d); };
const utc = ms => (Number.isFinite(ms) ? new Date(ms).toISOString().slice(0, 19).replace('T', ' ') : '—');
const hhmm = ms => new Date(ms).toISOString().slice(11, 16);
const pnlClass = v => (num(v) > 0 ? 'ok' : num(v) < 0 ? 'bad' : '');
const reasonText = code => REASONS[code] || code || 'ошибка';
function decimals(text) { const s = String(text ?? ''); const i = s.indexOf('.'); return i < 0 ? 0 : Math.min(10, s.length - i - 1); }

async function getJSON(path, timeoutMs = 15000) {
  const r = await fetch(path, {cache: 'no-store', signal: AbortSignal.timeout(timeoutMs)});
  let v = null; try { v = await r.json(); } catch (e) { throw Error('неверный ответ'); }
  if (!r.ok) throw Error(reasonText(v && v.error));
  return v;
}
async function postJSON(path, body) {
  const r = await fetch(path, {method: 'POST', cache: 'no-store', signal: AbortSignal.timeout(15000),
    headers: {'Content-Type': 'application/json', 'X-Terminan-Paper': '1'}, body: JSON.stringify(body)});
  let v = null; try { v = await r.json(); } catch (e) { throw Error('неверный ответ'); }
  if (!r.ok) throw Error(reasonText(v && v.error));
  return v;
}
const CLICK_HINT = 'Нажмите объём в стакане: на зелёной строке поставим покупку, на красной продажу. Всё это симуляция.';
const clientId = () => 'term-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);

function message(text, cls = 'muted') { const m = $('ticket-msg'); if (m) { m.textContent = text; m.className = 'wide ' + cls; } }

// ------------------------------------------------------------ order actions
async function send(path, body, okText) {
  message('Отправка (симуляция)…');
  let result;
  try { result = await postJSON(path, body); }
  catch (e) {
    // A lost answer (network, timeout) is retried once with the same client_id:
    // Grid applies each request once. A refusal is final.
    const lost = e && (e.name === 'TypeError' || e.name === 'TimeoutError' || e.name === 'AbortError');
    if (!lost) { message('Не отправлено: ' + e.message, 'bad'); return null; }
    try { result = await postJSON(path, body); } catch (e2) { message('Не отправлено: ' + e2.message, 'bad'); return null; }
  }
  if (!result || result.accepted !== true) { message('Отклонено: ' + reasonText(result && result.reason), 'bad'); return null; }
  message(okText(result.order || {}) + (result.idempotent ? ' (повтор)' : ''), 'ok');
  pollOverview(true);
  return result;
}
const orderText = o => (o.side === 'buy' ? 'BUY ' : 'SELL ') + (o.type || '').toUpperCase() + ' ' + (o.qty ?? '') + (o.price ? ' @ ' + o.price : '');
function qty() { const v = $('qty').value.trim(); if (!/^[0-9]{1,15}(\.[0-9]{1,12})?$/.test(v) || !(Number(v) > 0)) { message('Неверное количество', 'bad'); return null; } return v; }
function bracket() {
  const out = {};
  for (const [k, id] of [['tp', 'ticket-tp'], ['sl', 'ticket-sl']]) {
    const v = $(id).value.trim();
    if (v) { if (!/^[0-9]{1,15}(\.[0-9]{1,12})?$/.test(v)) { message('Неверная цена ' + k.toUpperCase(), 'bad'); return null; } out[k] = v; }
  }
  return out;
}
function placeEntry(side, type, price) {
  const q = qty(), b = bracket(); if (q == null || b == null) return;
  const body = {client_id: clientId(), symbol: S.symbol, side, type, qty: q, ...b};
  if (price != null) body.price = String(price);
  return send('/api/paper/orders', body, o => 'Принят ' + orderText(o) + ' · #' + o.id + ' · СИМУЛЯЦИЯ');
}
function working() { return (S.overview?.orders || []).filter(o => o.status === 'WORKING' && o.symbol === S.symbol); }
function position() { const p = S.overview?.position; return p && num(p.qty) !== 0 ? p : null; }
function setExit(role, price) {
  const pos = position();
  if (!pos) { message('Нет позиции: TP/SL ставятся на открытую позицию', 'bad'); return; }
  const existing = working().find(o => o.role === role);
  if (existing) return modify(existing, 'price', price);
  const side = num(pos.qty) > 0 ? 'sell' : 'buy';
  return send('/api/paper/orders', {client_id: clientId(), symbol: S.symbol, side, type: role === 'tp' ? 'limit' : 'stop',
    qty: String(Math.abs(num(pos.qty))), price: String(price), role},
  o => (role === 'tp' ? 'TP' : 'SL') + ' ' + o.price + ' · #' + o.id);
}
function modify(order, field, price) {
  return send('/api/paper/orders/' + order.id + '/modify', {client_id: clientId(), [field]: String(price)},
    o => 'Изменён #' + o.id + ': ' + (field === 'price' ? 'цена ' + o.price : field.toUpperCase() + ' ' + o[field]));
}
function cancelOrder(order) {
  return send('/api/paper/orders/' + order.id + '/cancel', {client_id: clientId()}, o => 'Отменён #' + o.id);
}
function ladderClick(side, price) {
  if (S.mode === 'tp' || S.mode === 'sl') return setExit(S.mode, price);
  return placeEntry(side, $('click-type').value === 'stop' ? 'stop' : 'limit', price);
}

// ------------------------------------------------------------ DOM ladder
// A continuous scalper ladder (CScalp style): price grows upwards, asks sit
// above the spread and bids below, densities are framed, the trade tape runs
// as circles on a time axis to the left. Rows and tape circles are recycled
// DOM nodes updated in place; renders are coalesced to animation frames.
// The pure logic lives in static/dom_ladder.js.
const CALM = matchMedia('(prefers-reduced-motion: reduce)');
const ROW_H = 18, DOM_KEY = 'terminan.dom.v1.', MAX_DOTS = 400, FLASH_MS = 1500, TAPE_FRAME_MS = 200;
function loadDomSettings(symbol) {
  let v = null;
  try { v = JSON.parse(localStorage.getItem(DOM_KEY + symbol) || 'null'); } catch (e) { v = null; }
  return D.sanitizeSettings(v);
}
function saveDomSettings() { try { localStorage.setItem(DOM_KEY + S.symbol, JSON.stringify(S.dom.settings)); } catch (e) { /* storage off */ } }
S.dom = {settings: loadDomSettings(S.symbol), auto: true, topPrice: null, tick: null, tape: new D.TapeBuffer(),
  serverOffset: 0, clock: null, flown: 0, prev: null, flashes: new Map(), raf: 0, dirty: false, lastRender: -1e9, tapeAt: 0, height: 0, tapeWidth: 0,
  model: null, view: null, stats: {renders: 0, total: 0, max: 0, last: 0}};

function orderTags() {
  // [{price, side:'b'|'s', cls, label, order, field}]
  const tags = [];
  for (const o of working()) {
    const role = o.role || 'entry';
    if (o.price != null) tags.push({price: o.price, side: o.side === 'buy' ? 'b' : 's', cls: role === 'tp' ? 'tp' : role === 'sl' ? 'sl' : (o.side === 'buy' ? 'b' : 's'),
      label: (role === 'entry' ? (o.type === 'stop' ? 'STP ' : 'LMT ') : role.toUpperCase() + ' ') + o.qty, order: o, field: 'price'});
    if (role === 'entry') for (const f of ['tp', 'sl']) if (o[f] != null)
      tags.push({price: o[f], side: o.side === 'buy' ? 's' : 'b', cls: f, label: f.toUpperCase() + '·' + o.id, order: o, field: f});
  }
  return tags;
}
function ensureLadder() {
  const box = $('bookrows'); if (!box) return null;
  const L = S.dom.view;
  // The page clears #bookrows on errors and instrument switches: rebuild then.
  if (L && L.box === box && L.body.parentNode === box) return L;
  box.replaceChildren();
  const body = document.createElement('div'); body.className = 'ladder-body';
  const tape = document.createElement('div'); tape.className = 'ladder-tape'; tape.setAttribute('aria-hidden', 'true');
  const banner = document.createElement('div'); banner.className = 'ladder-stale'; banner.hidden = true; banner.setAttribute('role', 'status');
  box.append(body, tape, banner);
  S.dom.view = {box, body, tape, banner, rows: [], dots: []};
  return S.dom.view;
}
function makeRow() {
  const el = document.createElement('div'); el.className = 'ladder-row'; el.setAttribute('role', 'row');
  const span = (cls, side) => { const c = document.createElement('span'); c.className = cls; if (side) c.dataset.side = side; el.append(c); return c; };
  const mineB = span('mine-slot mine-b', 'buy'), vol = span('bid', 'buy');
  const bar = document.createElement('i'), txt = document.createElement('b'), dens = document.createElement('em');
  vol.append(bar, txt, dens);
  const px = span('px'), mineS = span('mine-slot mine-s', 'sell');
  return {el, mineB, vol, bar, txt, dens, px, mineS, s: {}};
}
// Write a DOM property only when its value changed.
function put(r, key, value, apply) { if (r.s[key] !== value) { r.s[key] = value; apply(value); } }
function visibleRows() {
  const h = S.dom.height || $('bookrows')?.clientHeight || 0;
  return h > 0 ? Math.max(4, Math.min(600, Math.ceil(h / ROW_H))) : 30;  // a partly visible last row is filled too
}
function ladderModel(book) {
  const st = S.dom.settings;
  const nb = D.normalizeBook(book);
  if (!nb.bids.length && !nb.asks.length) return null;
  const grid = D.makeGrid(nb, S.dom.tick, st.agg);
  const agg = D.aggregate(nb, grid);
  const stale = nb.crossed || (S.bookAge != null && S.bookAge > D.STALE_MS);
  const count = visibleRows(), step = grid.agg;
  // The ladder is anchored at its top price: a resize adds or removes rows at
  // the bottom and never shifts the prices under the mouse.
  const half = Math.floor((count - 1) / 2) * step, target = D.centerTarget(agg, step);
  let top = S.dom.topPrice == null ? null : D.unitOf(S.dom.topPrice, grid, 'round');
  const center = top == null ? null : top - half;
  const wanted = S.dom.auto ? D.autoCenter(center, target, count, step) : (center ?? target);
  if (wanted !== center && wanted != null) top = wanted + half;
  if (top != null) S.dom.topPrice = grid.anchor + top * grid.tick;
  const units = top == null ? [] : D.ladderUnits(top - half, count, grid);
  const index = new Map(units.map((u, i) => [u, i]));
  const levels = [];
  for (const u of units) { const x = agg.asks.get(u) || agg.bids.get(u); if (x) levels.push({u, qty: x.qty, quote: x.quote}); }
  const dens = D.findDensities(levels, {mult: st.densityMult, minQuote: st.densityMinQuote, logic: st.densityLogic});
  // Bars scale to the largest ordinary level; a density simply fills its cell.
  const plain = levels.filter(l => !dens.has(l.u)).map(l => l.qty);
  const maxQty = Math.max(1e-12, ...(plain.length ? plain : levels.map(l => l.qty)));
  const tags = new Map();
  for (const t of orderTags()) {
    const u = D.unitOf(t.price, grid, 'round');
    if (!index.has(u)) continue;
    if (!tags.has(u)) tags.set(u, {});
    tags.get(u)[t.side] = t;
  }
  const pos = position();
  const lastU = S.last != null ? D.unitOf(S.last, grid, 'round') : null;
  return {nb, grid, agg, stale, crossed: nb.crossed, units, index, dens, maxQty, tags, lastU,
    posU: pos ? D.unitOf(pos.avg_price, grid, 'round') : null};
}
function tagNode(t) {
  const tag = document.createElement('span'); tag.className = 'mine ' + t.cls; tag.textContent = t.label; tag.draggable = false;
  tag.title = 'Симуляция · #' + t.order.id + ' · перетащите, чтобы изменить цену; правый клик — отменить';
  tag.dataset.order = t.order.id; tag.dataset.field = t.field;
  return tag;
}
function updateRow(r, u, v, now) {
  const {bestBidU: bb, bestAskU: ba} = v.agg;
  const price = D.priceOf(u, v.grid);
  put(r, 'price', price, p => { r.el.dataset.price = p; r.px.textContent = p; });
  const zone = ba != null && u >= ba ? 'ask-zone' : bb != null && u <= bb ? 'bid-zone' : 'spread-zone';
  const side = zone === 'ask-zone' ? 'sell' : zone === 'bid-zone' ? 'buy'
    : bb == null ? 'buy' : ba == null ? 'sell' : u > (ba + bb) / 2 ? 'sell' : 'buy';
  const flash = S.dom.flashes.get(price);
  const dens = v.dens.get(u);
  const cls = 'ladder-row ' + zone + (u === ba ? ' best-ask' : '') + (u === bb ? ' best-bid' : '') + (u === v.lastU ? ' last' : '')
    + (u === v.posU ? ' pos' : '') + (dens ? ' density' : '') + (flash && flash.until > now ? ' flash-' + flash.kind : '') + (v.stale ? ' stale' : '');
  put(r, 'cls', cls, c => { r.el.className = c; });
  put(r, 'side', side, s => { r.el.dataset.side = s; r.vol.className = s === 'buy' ? 'bid' : 'ask'; r.vol.dataset.side = s; });
  const level = zone === 'ask-zone' ? v.agg.asks.get(u) : zone === 'bid-zone' ? v.agg.bids.get(u) : null;
  put(r, 'qty', level ? level.qty : 0, q => { r.txt.textContent = q ? D.formatVolume(q) : ''; r.vol.title = q ? String(+q.toPrecision(12)) + (level ? ' · ' + D.formatVolume(level.quote) + ' в котировке' : '') : ''; });
  put(r, 'bar', level ? Math.max(2, Math.min(100, Math.round(100 * level.qty / v.maxQty))) : 0, w => { r.bar.style.width = w + '%'; });
  put(r, 'dens', dens ? '×' + (dens.ratio != null ? Math.round(dens.ratio) : '') : '', t => { r.dens.textContent = t; });
  const tags = v.tags.get(u) || {};
  for (const [key, slot] of [['b', r.mineB], ['s', r.mineS]]) {
    const t = tags[key];
    put(r, 'tag' + key, t ? [t.order.id, t.field, t.label, t.cls].join('|') : '', sig => { slot.replaceChildren(...(sig ? [tagNode(t)] : [])); });
  }
}
// The running cluster is under the curtain, beside the tape: its clock and totals in words.
function renderMinute(clock) {
  const text = (id, t) => { const e = $(id); if (e && e.textContent !== t) e.textContent = t; };
  const c = CURTAIN?.running(), tfMs = timeframeMs(S.tf), head = $('minute-head'), sum = $('minute-sum'), lane = !!(c && S.chartBox?.lane);
  if (head && head.hidden === lane) head.hidden = !lane;
  if (!c) { if (sum && sum.dataset.sig !== '') { sum.dataset.sig = ''; sum.replaceChildren(); } return; }
  text('minute-time', hhmm(c.t)); text('minute-left', 'ещё ' + M.leftText(c.t + tfMs - clock));
  const bar = $('minute-bar'); if (bar) bar.style.transform = 'scaleX(' + Math.max(0, Math.min(1, (clock - c.t) / tfMs)).toFixed(3) + ')';
  const buy = (c.vol + c.delta) / 2, sell = (c.vol - c.delta) / 2;
  const sig = [D.formatVolume(sell), D.formatVolume(buy), M.balanceText(buy, sell), c.partial].join('|');
  if (sum && sum.dataset.sig !== sig) {
    sum.dataset.sig = sig;
    const part = (name, v2) => { const s = document.createElement('span'), b = document.createElement('b'); b.textContent = v2; s.append(name + ' ', b); return s; };
    const tail = document.createElement('span'); tail.textContent = M.balanceText(buy, sell) + (c.partial ? '. Свеча показана не с начала' : '');
    sum.replaceChildren(part('Продали', D.formatVolume(sell)), part('Купили', D.formatVolume(buy)), tail);
  }
}
// New trades fly from the tape to their price in the running cluster; the cluster counts them when they land.
function flyTrades(v, from, to) {
  const x = document.hidden || CALM.matches ? null : CURTAIN?.landing(); if (x == null) return;
  const list = M.newPrints(S.dom.tape.toArray(), {from, to, unitFor: (p, side) => D.unitOf(p, v.grid, side === 'sell' ? 'floor' : 'ceil')});
  if (!list.length) return;
  const {tape, chart} = rects(), most = list[0].vol;
  for (const p of list) {
    const i = v.index.get(p.u); if (i == null) continue;
    const y = tape.top + i * ROW_H + ROW_H / 2; if (y < chart.top || y > chart.bottom - 57) continue;   // under the chart's frame or footer
    const size = Math.round(6 + 8 * Math.sqrt(p.vol / most)), e = document.createElement('span');
    e.className = 'fly ' + p.side; e.style.cssText = `left:${tape.right - size}px;top:${y - size / 2}px;width:${size}px;height:${size}px`;
    document.body.append(e);
    const way = chart.left + x - tape.right + size;
    const move = e.animate([{transform: 'none', opacity: 1}, {transform: `translateX(${way}px)`, opacity: 1, offset: .9}, {transform: `translateX(${way}px) scale(2,.6)`, opacity: 0}], {duration: M.FLY_MS, easing: 'cubic-bezier(.45,0,.6,1)', fill: 'forwards'});
    move.onfinish = move.oncancel = () => e.remove(); S.dom.flown++;
  }
}
function renderTape(v) {
  const L = S.dom.view; if (!L) return;
  S.dom.tapeAt = performance.now();
  const before = S.dom.clock, clock = S.dom.clock = M.showClock(before, Date.now() + S.dom.serverOffset);
  // A new candle starts with its first trade: Grid sends it later, and then its own one takes the place.
  const running = S.historical || (P && P.symbol !== S.symbol) ? null : M.candleFromTape(S.rows, S.dom.tape.toArray(), clock, timeframeMs(S.tf));
  if (running) {
    const last = S.rows[S.rows.length - 1], fresh = last.t !== running.t;
    if (fresh || last.c !== running.c || last.h !== running.h || last.l !== running.l) { S.rows = [...(fresh ? S.rows : S.rows.slice(0, -1)), running]; redraw(); }
  }
  if (v && v.units.length && before != null && clock - before < 3000) flyTrades(v, before, clock);
  if (S.chartBox?.lane) CURTAIN.afterChart();   // trades that have landed since the last frame
  renderMinute(clock);
  let circles = [];
  if (v && v.units.length && S.dom.tape.length) {
    const st = S.dom.settings, spanMs = st.tapeSeconds * 1000;
    const width = S.dom.tapeWidth || (S.dom.tapeWidth = L.tape.clientWidth);
    if (width > 0) circles = D.tapeCircles(S.dom.tape.toArray().filter(t => t.t <= clock), {nowMs: clock, spanMs, width,
      bucketMs: D.tapeBucketMs(spanMs, width, 20), minVolume: st.tapeMin, minR: 6, maxR: 16,
      unitFor: (p, side) => D.unitOf(p, v.grid, side === 'sell' ? 'floor' : 'ceil'),
      yOf: u => { const i = v.index.get(u); return i == null ? null : i * ROW_H + ROW_H / 2; }}).slice(-MAX_DOTS)
      .sort((a, b) => b.vol - a.vol);  // small circles are drawn last, on top of big ones
  }
  while (L.dots.length < circles.length) {
    const el = document.createElement('span'); el.className = 'tape-dot'; L.tape.append(el);
    L.dots.push({el, s: {}});
  }
  for (let i = 0; i < L.dots.length; i++) {
    const d = L.dots[i], c = circles[i];
    put(d, 'hidden', !c, h => { d.el.hidden = h; });
    if (!c) continue;
    put(d, 'side', c.side, s => { d.el.className = 'tape-dot ' + s; });
    // The label is written only when it fits in the circle; the tooltip always has the volume.
    put(d, 'label', 2 * c.r >= c.label.length * 5.2 + 3 ? c.label : '', t => { d.el.textContent = t; });
    put(d, 'title', c.side + c.vol + c.n, () => { d.el.title = (c.side === 'sell' ? 'Продажи ' : 'Покупки ') + c.vol + (c.n > 1 ? ' · сделок: ' + c.n : ''); });
    const size = Math.round(c.r * 2);
    put(d, 'size', size, s => { d.el.style.width = d.el.style.height = s + 'px'; d.el.style.fontSize = (s >= 26 ? 9 : 8) + 'px'; });
    put(d, 'pos', Math.round(c.x - c.r) + ',' + Math.round(c.y - c.r), p => { const [x, y] = p.split(','); d.el.style.transform = `translate(${x}px,${y}px)`; });
  }
  S.dom.circles = circles.length;
}
function changeText() {
  const rows = S.liveRows.length ? S.liveRows : S.rows;
  const last = num(S.last ?? rows[rows.length - 1]?.c);
  if (!rows.length || !Number.isFinite(last)) return '';
  const end = rows[rows.length - 1].t, day = rows.find(r => r.t >= end - 86400000) || rows[0];
  const open = num(day.o); if (!(open > 0)) return '';
  const pct = (last / open - 1) * 100;
  const label = day.t <= end - 86400000 + timeframeMs(S.tf) ? 'за 24 ч' : 'с ' + hhmm(day.t) + ' UTC';
  return (pct > 0 ? '+' : '') + pct.toFixed(2).replace('.', ',') + '% ' + label;
}
function renderLadderFoot() {
  const pos = position();
  const set = (id, text, cls) => { const e = $(id); if (e && e.textContent !== text) e.textContent = text; if (e && cls != null && e.className !== cls) e.className = cls; };
  set('ladder-last', S.last != null ? String(S.last) : '—');
  set('ladder-posqty', pos ? 'поз. ' + D.formatVolume(Math.abs(num(pos.qty))) + (num(pos.qty) > 0 ? ' L' : ' S') : 'поз. —');
  const ch = changeText();
  for (const id of ['ladder-change', 'day-change']) set(id, ch, ch.startsWith('+') ? 'ok' : ch.startsWith('-') ? 'bad' : 'muted');
}
function renderLadderNow() {
  const L = ensureLadder(); if (!L) return;
  const t0 = performance.now();
  S.dom.lastRender = t0;
  for (const [k, f] of S.dom.flashes) if (f.until <= t0) S.dom.flashes.delete(k);
  const v = S.book ? ladderModel(S.book) : null;
  S.dom.model = v;
  const units = v ? v.units : [];
  while (L.rows.length < units.length) { const r = makeRow(); L.rows.push(r); L.body.append(r.el); }
  for (let i = 0; i < L.rows.length; i++) {
    const r = L.rows[i];
    put(r, 'hidden', i >= units.length, h => { r.el.hidden = h; });
    if (i < units.length) updateRow(r, units[i], v, t0);
    else put(r, 'price', '', () => { r.el.removeAttribute('data-price'); });
  }
  const banner = v && v.stale ? (v.crossed ? 'СТАКАН ПЕРЕСЕЧЁН · не используется' : 'СТАКАН УСТАРЕЛ · ' + (S.bookAge / 1000).toFixed(0) + ' с') : '';
  if (L.banner.textContent !== banner) L.banner.textContent = banner;
  L.banner.hidden = !banner;
  L.body.classList.toggle('stale', !!(v && v.stale));
  renderTape(v);
  renderLadderFoot();
  curtainLadderChanged();
  const ms = performance.now() - t0, st = S.dom.stats;
  st.renders++; st.total += ms; st.max = Math.max(st.max, ms); st.last = ms;
}
function ladderFrame() {
  S.dom.raf = 0;
  if (S.drag && S.drag.kind === 'ladder') { S.dom.raf = requestAnimationFrame(ladderFrame); return; }
  const now = performance.now();
  if (S.dom.dirty || [...S.dom.flashes.values()].some(f => f.until <= now)) { S.dom.dirty = false; renderLadderNow(); }
  else if (now - S.dom.tapeAt >= TAPE_FRAME_MS) renderTape(S.dom.model);
  keepTicking();
}
// While circles drift or densities flash the ladder keeps a frame loop; it stops when idle.
function keepTicking() {
  if (!S.dom.raf && S.book && (S.dom.tape.length || S.dom.flashes.size)) S.dom.raf = requestAnimationFrame(ladderFrame);
}
// At most one render per frame: render now when the last one is a frame old, else on the next frame.
function renderLadder() {
  S.dom.dirty = true;
  if (S.dom.raf) return;
  if (performance.now() - S.dom.lastRender >= 16 && !(S.drag && S.drag.kind === 'ladder')) { S.dom.dirty = false; renderLadderNow(); keepTicking(); }
  else S.dom.raf = requestAnimationFrame(ladderFrame);
}
// Densities of the previous live book that vanished: eaten (traded) or pulled (cancelled).
function trackDensities(book) {
  const nb = book ? D.normalizeBook(book) : null;
  if (!nb || nb.crossed || nb.t == null || (S.bookAge != null && S.bookAge > D.STALE_MS)) { S.dom.prev = null; return; }
  const st = S.dom.settings, grid = D.makeGrid(nb, S.dom.tick, st.agg), agg = D.aggregate(nb, grid);
  const key = S.symbol + '|' + grid.tick + '|' + grid.anchor + '|' + grid.agg, prev = S.dom.prev;
  if (prev && prev.key === key && agg.t > prev.agg.t) {
    const dens = D.bookDensities(prev.agg, {mult: st.densityMult, minQuote: st.densityMinQuote, logic: st.densityLogic});
    const until = performance.now() + FLASH_MS;
    for (const x of D.classifyRemovals(prev.agg, agg, dens, S.dom.tape.toArray(), grid))
      S.dom.flashes.set(D.priceOf(x.u, grid), {kind: x.kind, side: x.side, until});
  }
  S.dom.prev = {key, agg};
}
function setAuto(on) {
  S.dom.auto = on;
  if (on) S.dom.topPrice = null;
  $('ladder-center')?.setAttribute('aria-pressed', String(on));
}
// The step follows a usual minute, so that its column fits the rows, until the user picks one.
function autoStep() {
  const st = S.dom.settings;
  if (!st.autoStep || S.tf !== '1m') return;
  const lane = Boolean(CURTAIN?.wide()), shown = lane ? Math.min(visibleRows(), $('chart').clientHeight / ROW_H * .7) : visibleRows();
  const rows = S.liveRows.slice(-31, -1), near = rows.slice(-8);
  const span = near.length ? Math.max(...near.map(r => num(r.h))) - Math.min(...near.map(r => num(r.l))) : 0;
  const common = curtainAggs().filter(s => s % (CURTAIN?.step() || 1) === 0);   // one price stands on one row in the clusters too
  const step = M.stepForMinute({span: lane ? span : 0, ranges: rows.map(r => num(r.h) - num(r.l)), tick: num(S.dom.tick), rows: shown, steps: lane && common.length ? common : curtainAggs(), current: S.dom.stepped ? st.agg : null});
  if (step == null) return;
  S.dom.stepped = true;
  if (step !== st.agg) setAgg(step, true);
}
function setAgg(agg, auto = false) {
  if (!auto) S.dom.settings.autoStep = false;
  if (S.dom.settings.agg === agg) { if (!auto) saveDomSettings(); return; }
  S.dom.settings.agg = agg; if (S.dom.auto) S.dom.topPrice = null; S.dom.prev = null; S.dom.flashes.clear(); saveDomSettings(); domSettingsUI(); renderLadder();
}
function chooseLot(lot) {
  const q = $('qty'); if (q) q.value = lot;
  S.dom.settings.lot = lot; saveDomSettings(); markLot();
}
function markLot() {
  const q = $('qty')?.value.trim().replace(',', '.');
  for (const b of document.querySelectorAll('#ladder-lots button')) b.setAttribute('aria-pressed', String(b.dataset.lot === q));
}
function domSettingsUI() {
  const st = S.dom.settings;
  const lots = $('ladder-lots');
  if (lots) {
    const want = st.lots.join(' ');
    if (lots.dataset.lots !== want) {
      lots.dataset.lots = want;
      lots.replaceChildren(...st.lots.map(lot => {
        const b = document.createElement('button'); b.type = 'button'; b.dataset.lot = lot; b.textContent = D.formatLot(lot);
        b.title = 'Лот ' + lot + ' для кликов по стакану (симуляция)'; return b;
      }));
    }
    markLot();
  }
  for (const b of document.querySelectorAll('#ladder-scale button')) {
    b.setAttribute('aria-pressed', String(Number(b.dataset.agg) === st.agg));
    const text = num(S.dom.tick) > 0 ? D.plain(num(S.dom.tick) * Number(b.dataset.agg)).replace('.', ',') : '×' + b.dataset.agg;
    if (b.textContent !== text) b.textContent = text;
  }
  const val = (id, v) => { const e = $(id); if (e && document.activeElement !== e) e.value = v; };
  val('dom-mult', st.densityMult); val('dom-minquote', st.densityMinQuote); val('dom-logic', st.densityLogic);
  val('dom-tapemin', st.tapeMin); val('dom-tapesec', st.tapeSeconds); val('dom-lots', st.lots.map(D.formatLot).join(' '));
  $('ladder-center')?.setAttribute('aria-pressed', String(S.dom.auto));
}
const spaced = text => { const [a, b] = String(text).split('.'); return a.replace(/\B(?=(\d{3})+(?!\d))/g, '\u00a0') + (b ? ',' + b : ''); };
function showPrice(before) {
  const lp = $('last-price'); if (!lp) return;
  const text = S.last != null ? spaced(S.last) : '—'; if (lp.textContent === text) return;
  lp.textContent = text; lp.className = ''; void lp.offsetWidth;
  if (Number.isFinite(before)) lp.className = num(S.last) > before ? 'up' : 'down';
}
// One plain answer to «are these prices of this moment?».
function liveChip(d, age) {
  const chip = $('live-chip'); if (!chip) return;
  const late = !d || age == null ? 'Нет связи со сбором данных' : age > D.STALE_MS ? 'Данные отстали на ' + Math.round(age / 1000) + ' с' : d.coverage === 'GAP' ? 'В ленте был разрыв' : '';
  chip.dataset.state = late ? 'late' : 'live'; const text = late || 'Данные идут'; if (chip.textContent !== text) chip.textContent = text;
}
function domSymbolChanged() {
  S.dom.settings = loadDomSettings(S.symbol);
  S.dom.tape.clear(); S.dom.prev = null; S.dom.flashes.clear(); S.dom.tick = null; S.dom.serverOffset = 0;
  S.dom.clock = null; S.dom.stepped = false;
  setAuto(true); domSettingsUI();
  if (S.dom.settings.lot) { const q = $('qty'); if (q) q.value = S.dom.settings.lot; markLot(); }
}
function ladderEvents() {
  const box = $('bookrows'); if (!box) return;
  box.addEventListener('pointerdown', e => {
    const tag = e.target.closest('.mine'); if (!tag) return;
    const order = working().find(o => String(o.id) === tag.dataset.order); if (!order) return;
    e.preventDefault(); S.drag = {kind: 'ladder', order, field: tag.dataset.field, from: tag.closest('.ladder-row')?.dataset.price};
    tag.setPointerCapture?.(e.pointerId); tag.style.cursor = 'grabbing';
  });
  box.addEventListener('pointerup', e => {
    if (!S.drag || S.drag.kind !== 'ladder') return;
    const d = S.drag; S.drag = null;
    const target = document.elementFromPoint(e.clientX, e.clientY)?.closest('.ladder-row');
    if (target && target.dataset.price && target.dataset.price !== d.from) modify(d.order, d.field, target.dataset.price);
    renderLadder();
  });
  box.addEventListener('click', e => {
    if (e.target.closest('.mine')) return;
    const row = e.target.closest('.ladder-row'); if (!row || !row.dataset.price) return;
    const side = e.target.closest('[data-side]')?.dataset.side; if (!side) return;
    // Shift-click: a simulated market order on that side (entry mode only).
    if (e.shiftKey && S.mode === 'entry') return placeEntry(side, 'market');
    ladderClick(side, row.dataset.price);
  });
  box.addEventListener('contextmenu', e => {
    const tag = e.target.closest('.mine'); if (!tag) return;
    e.preventDefault();
    const order = working().find(o => String(o.id) === tag.dataset.order); if (!order) return;
    if (tag.dataset.field === 'price') cancelOrder(order);
    else send('/api/paper/orders/' + order.id + '/modify', {client_id: clientId(), [tag.dataset.field]: null}, o => 'Снят ' + tag.dataset.field.toUpperCase() + ' у #' + o.id);
  });
  // Wheel scrolls the prices; the ladder then stays put until auto-centre is back on.
  box.addEventListener('wheel', e => {
    const v = S.dom.model; if (!v) return;
    e.preventDefault();
    const rows = Math.sign(e.deltaY) * Math.max(1, Math.round(Math.abs(e.deltaY) / 50));
    if (!rows) return;
    const top = S.dom.topPrice ?? (v.grid.anchor + v.units[0] * v.grid.tick);
    setAuto(false);
    S.dom.topPrice = top - rows * v.grid.agg * v.grid.tick;
    renderLadder();
  }, {passive: false});
  // Sizes are cached; the tape width is measured again on the next render after a resize.
  new ResizeObserver(entries => {
    for (const en of entries) { S.dom.height = en.contentRect.height; S.dom.tapeWidth = 0; }
    renderLadder();
  }).observe(box);
  $('ladder-center')?.addEventListener('click', () => { setAuto(true); renderLadder(); });
  for (const b of document.querySelectorAll('#ladder-scale button')) b.addEventListener('click', () => setAgg(Number(b.dataset.agg)));
  $('ladder-lots')?.addEventListener('click', e => { const b = e.target.closest('button[data-lot]'); if (b) chooseLot(b.dataset.lot); });
  $('qty')?.addEventListener('input', markLot);
  const numeric = (id, key, lo, hi) => $(id)?.addEventListener('change', () => {
    const v = Number(String($(id).value).replace(',', '.'));
    if (Number.isFinite(v) && v >= lo && v <= hi) { S.dom.settings[key] = v; saveDomSettings(); renderLadder(); }
    domSettingsUI();
  });
  numeric('dom-mult', 'densityMult', 0, 1000); numeric('dom-minquote', 'densityMinQuote', 0, 1e12);
  numeric('dom-tapemin', 'tapeMin', 0, 1e12); numeric('dom-tapesec', 'tapeSeconds', 10, 600);
  $('dom-logic')?.addEventListener('change', () => { S.dom.settings.densityLogic = $('dom-logic').value === 'and' ? 'and' : 'or'; saveDomSettings(); renderLadder(); });
  $('dom-lots')?.addEventListener('change', () => {
    const lots = D.parseLots($('dom-lots').value);
    if (lots.length) { S.dom.settings.lots = lots; if (!lots.includes(S.dom.settings.lot)) S.dom.settings.lot = null; saveDomSettings(); }
    domSettingsUI();
  });
  // Hotkeys outside text fields: Space = auto-centre, + / - = coarser / finer step.
  document.addEventListener('keydown', e => {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const t = e.target;
    if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
    if (e.code === 'Space') { e.preventDefault(); setAuto(true); renderLadder(); }
    else if (e.key === '+' || e.key === '=') { e.preventDefault(); setAgg(D.stepAgg(S.dom.settings.agg, 1, curtainAggs())); }
    else if (e.key === '-' || e.key === '_') { e.preventDefault(); setAgg(D.stepAgg(S.dom.settings.agg, -1, curtainAggs())); }
  });
  domSettingsUI();
  if (S.dom.settings.lot) { const q = $('qty'); if (q) q.value = S.dom.settings.lot; markLot(); }
}

// ------------------------------------------------------------ chart
function visible() {
  const n = S.rows.length, count = Math.max(10, Math.min(Math.round(S.count), Math.max(10, n)));
  const end = Math.max(Math.min(n, count), n - Math.round(S.offset)); const start = Math.max(0, end - count);
  return {start, end, count};
}
function timeframeMs(tf) {
  const scale = {m: 60000, h: 3600000, d: 86400000};
  return Number(tf.slice(0, -1)) * scale[tf.slice(-1)] || 60000;
}
function candleIndex(t) {
  const rows = S.rows; if (!rows.length) return -1;
  let lo = 0, hi = rows.length - 1;
  if (t < rows[0].t) return -1;
  while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (rows[mid].t <= t) lo = mid; else hi = mid - 1; }
  return t < rows[lo].t + timeframeMs(S.tf) ? lo : -1;
}
function chartSma() {
  const fast=Number($('sma-fast')?.value), slow=Number($('sma-slow')?.value);
  return Number.isInteger(fast) && Number.isInteger(slow) && 2<=fast && fast<slow && slow<=500 ? {timeframe:S.tf,fast,slow} : null;
}

function drawAverages(ctx, box, rows, settings) {
  const step = timeframeMs(S.tf);
  for (const [period,color] of [[settings.fast,'#55d9c0'],[settings.slow,'#e6b16b']]) {
    let total=0, count=0, previous=null, down=false;
    ctx.beginPath(); ctx.strokeStyle=color; ctx.lineWidth=1.5;
    for(let i=Math.max(0,box.start-period+1);i<box.end;i++) {
      const current=rows[i], close=num(current.c);
      if ((previous!==null && current.t!==previous+step) || current.complete===false || !Number.isFinite(close)) {
        total=0; count=0; down=false;
      }
      previous=current.t;
      if(current.complete===false || !Number.isFinite(close))continue;
      total+=close; count++;
      if(count>period)total-=num(rows[i-period].c);
      if(count<period || i<box.start)continue;
      const x=box.xAt(i),y=box.y(total/period);
      if(down)ctx.lineTo(x,y);else ctx.moveTo(x,y);
      down=true;
      if(y>=0&&y<box.ph)S.smaHits.push({x,y,settings});
    }
    ctx.stroke(); ctx.lineWidth=1;
  }
}

const candlePatterns = createCandlePatterns({redraw: () => redraw(), fetchJSON: u => P.api(u)});
const smartMoney = createSmartMoney();
const newsEvents = createNews({redraw: () => redraw(), fetchJSON: u => P.api(u)});
for (const [id, PATTERNS_KEY] of [['show-candle-patterns', 'terminan.candlePatterns'], ['show-smart-money', 'terminan.smartMoney'], ['show-news', 'terminan.news']]) {
  const box = $(id);
  if (box) {
    try { box.checked = localStorage.getItem(PATTERNS_KEY) === '1'; } catch { /* storage off: starts unchecked */ }
    box.addEventListener('change', () => { try { localStorage.setItem(PATTERNS_KEY, box.checked ? '1' : '0'); } catch { /* not kept */ } redraw(); });
  }
}
function drawChart() {
  const c = $('chart'); if (!c) return;
  const dpr = Math.min(devicePixelRatio || 1, 2), w = c.clientWidth, h = c.clientHeight;
  if (!w || !h) return;
  c.width = Math.round(w * dpr); c.height = Math.round(h * dpr);
  const x = c.getContext('2d'); x.setTransform(dpr, 0, 0, dpr, 0, 0); x.clearRect(0, 0, w, h);
  x.font = '11px "JetBrains Mono",Consolas,monospace'; x.textBaseline = 'middle';
  S.lines = []; S.tradeHits = []; S.levelHits=[]; S.smaHits=[];
  S.drawn = {candles: 0, fills: 0, trips: 0, orders: 0, backtest: 0, journal: 0, levels: 0, wideDays:0};
  const latest = $('chart-latest'); if (latest) latest.hidden = !S.historical && Math.round(S.offset) === 0;
  const rows = S.rows; if (!rows.length) { x.fillStyle = '#55677a'; x.fillText('Нет свечей', 12, 20); S.chartBox = null; return; }
  // Can the ladder's rows show the candles in view? Counted as if they could, so that the answer does not depend on itself.
  if (CURTAIN) {
    const end = visible().end, count = !S.autoCount ? S.count : CURTAIN.wide() ? Math.max(12, Math.round((w - 70) / 34)) : 120;
    const seen = rows.slice(Math.max(0, end - count), end);
    if (seen.length) CURTAIN.fit(h - 18, {hi: Math.max(...seen.map(r => num(r.h))), lo: Math.min(...seen.map(r => num(r.l)))});
  }
  // With the clusters open the running candle has a lane of its own beside the tape;
  // prices are then read from the ladder, which shares the rows, so the axis steps aside.
  const open = CURTAIN?.lane() || 0, wide = !S.historical && Math.round(S.offset) === 0 ? open : 0;
  if (open !== S.dom.laneWas) { S.dom.laneWas = open; setTimeout(autoStep, 0); }   // the rows are now shared: a step that suits the clusters too
  // Clusters need wide columns: fewer candles, also where the ladder stands below the chart.
  if (S.autoCount) S.count = open || CURTAIN?.wide() ? Math.max(12, Math.round((w - (open || 70)) / 34) + (open ? 1 : 0)) : 120;
  const {start, end} = visible(), view = rows.slice(start, end), lane = view.length > 1 ? wide : 0;
  const axisW = lane ? 0 : 70, timeH = 18, pw = w - axisW, ph = h - timeH, dx = lane ? (pw - lane) / (view.length - 1) : pw / Math.max(1, view.length);
  let hi = -Infinity, lo = Infinity;
  for (const r of view) { hi = Math.max(hi, num(r.h)); lo = Math.min(lo, num(r.l)); }
  if (!Number.isFinite(hi)) { hi = 1; lo = 0; }
  const span0 = Math.max(hi - lo, Math.abs(hi) * 1e-4, 1e-9);
  const extra = [...working().flatMap(o => [o.price, o.tp, o.sl]), position()?.avg_price, S.last].map(num)
    .filter(v => Number.isFinite(v) && v > lo - span0 * 0.5 && v < hi + span0 * 0.5);
  for (const v of extra) { hi = Math.max(hi, v); lo = Math.min(lo, v); }
  const pad = Math.max(hi - lo, span0) * 0.06; hi += pad; lo -= pad;
  // Ladder tied to the chart (cluster curtain): the ladder's rows set the price scale.
  const tied = CURTAIN && CURTAIN.priceFrame(ph); if (tied) { hi = tied.hi; lo = tied.lo; }
  const y = p => 6 + (hi - p) / (hi - lo) * (ph - 12), py = Y => hi - (Y - 6) / (ph - 12) * (hi - lo);
  const xAt = i => lane && i === end - 1 ? pw - lane / 2 : (i - start + 0.5) * dx;
  S.chartBox = {pw, ph, start, end, dx, lane, tied: !!tied, y, py, xAt, hi, lo, rowCount: rows.length, lastTime: rows.at(-1)?.t};
  const dp = Math.max(0, ...view.slice(-20).map(r => decimals(r.c)));
  if(S.tf==='1d' && $('show-wide-days')?.checked){
    x.fillStyle='#be86eb22';
    view.forEach((r,i)=>{
      if(r.complete===true && num(r.o)>0 && (num(r.h)-num(r.l))/num(r.o)>=.08){
        x.fillRect(i*dx,0,dx,ph); S.drawn.wideDays++;
      }
    });
  }
  // grid + price axis
  x.strokeStyle = '#122030'; x.lineWidth = 1; x.fillStyle = '#5f7286';
  const steps = 6;
  for (let i = 0; i <= steps; i++) {
    const p = lo + (hi - lo) * i / steps, Y = Math.round(y(p)) + .5;
    x.beginPath(); x.moveTo(0, Y); x.lineTo(pw, Y); x.stroke(); x.fillText(p.toFixed(dp), pw + 6, Y);
  }
  const every = Math.max(1, Math.round(90 / dx)), tfDay = S.tf === '1d';
  for (let i = start; i < end; i += every) {
    const X = Math.round(xAt(i)) + .5; x.beginPath(); x.moveTo(X, 0); x.lineTo(X, ph); x.stroke();
    const d = new Date(rows[i].t); x.fillText(tfDay ? d.toISOString().slice(5, 10) : (rows[i].t % 864e5 === 0 ? d.toISOString().slice(5, 10) : hhmm(rows[i].t)), Math.max(2, Math.min(pw - 36, X - 16)), ph + 9);
  }
  // levels
  if ($('showlevels')?.checked) for (const l of (P?.levels || [])) {
    const p = num(l.price); if (!(p >= lo && p <= hi)) continue;
    const first = Number.isFinite(l.confirmed_ms) ? view.findIndex(r=>r.t+timeframeMs(S.tf)>l.confirmed_ms) : 0;
    if(first<0)continue;
    const at = first*dx, Y=y(p);
    const picked=S.studyLevel?.confirmed_ms===l.confirmed_ms&&S.studyLevel?.price===l.price;
    x.strokeStyle = picked ? '#55d9c0' : l.side === 'high' ? '#f0b66e' : '#75a9f5';
    x.setLineDash(picked ? [] : [5,4]); x.beginPath(); x.moveTo(at,Y); x.lineTo(pw,Y); x.stroke(); x.setLineDash([]);
    S.drawn.levels++; x.fillStyle = x.strokeStyle; x.fillText(l.timeframe + ' ' + l.side + ' ' + l.price, at+5, Math.max(10,Y-7));
    if(Number.isFinite(l.confirmed_ms))S.levelHits.push({Y,at,level:l});
  }
  // candles + POC
  const body = Math.max(1, dx * .62);
  x.save(); x.beginPath(); x.rect(0, 0, pw, ph); x.clip();
  view.forEach((r, k) => {
    const i = start + k, X = xAt(i), up = num(r.c) >= num(r.o); S.drawn.candles++;
    x.strokeStyle = x.fillStyle = up ? '#26b98f' : '#ef5f6f';
    x.beginPath(); x.moveTo(Math.round(X) + .5, y(num(r.h))); x.lineTo(Math.round(X) + .5, y(num(r.l))); x.stroke();
    const top = Math.min(y(num(r.o)), y(num(r.c)));
    x.fillRect(X - body / 2, top, body, Math.max(1, Math.abs(y(num(r.o)) - y(num(r.c)))));
    if ($('showpoc')?.checked && r.poc != null && Number.isFinite(num(r.poc))) { x.fillStyle = '#f2d14b'; x.fillRect(X - Math.max(1, dx * .45), y(num(r.poc)) - 1, Math.max(2, dx * .9), 2); }
  });
  x.restore();
  if ($('show-candle-patterns')?.checked) candlePatterns.draw(x, {symbol: S.symbol, tf: S.tf, tfMs: timeframeMs(S.tf), rows, start, end, dx, xAt, y, left: 0, right: pw, top: 0, bottom: ph});
  else candlePatterns.clear();
  if ($('show-smart-money')?.checked) smartMoney.draw(x, {symbol: S.symbol, tf: S.tf, tfMs: timeframeMs(S.tf), rows, start, end, dx, xAt, y, left: 0, right: pw, top: 0, bottom: ph});
  else smartMoney.clear();
  if ($('show-news')?.checked) newsEvents.draw(x, {tfMs: timeframeMs(S.tf), rows, start, end, dx, xAt, y, left: 0, right: pw, top: 0, bottom: ph});
  else newsEvents.clear();
  const sma = $('show-sma')?.checked && chartSma();
  if(sma){x.save();x.beginPath();x.rect(0,0,pw,ph);x.clip();drawAverages(x,S.chartBox,rows,sma);x.restore();}
  // backtest trades (research simulation, toggle)
  if ($('showbacktest')?.checked && S.strategies?.runs?.length) {
    for (const run of S.strategies.runs.filter(r => r._show !== false).slice(0, 3)) for (const t of run.trades || []) {
      const a = candleIndex(t.entry_ts_ms), b = candleIndex(t.exit_ts_ms);
      if (a < start || a >= end) continue;
      S.drawn.backtest++;
      const pa = num(rows[a].c), pb = b >= 0 ? num(rows[b].c) : pa, good = t.net_return_bps > 0;
      x.strokeStyle = good ? '#4fd1b588' : '#ef5f6f88'; x.setLineDash([2, 3]); x.beginPath(); x.moveTo(xAt(a), y(pa)); x.lineTo(xAt(Math.min(b, end - 1)), y(pb)); x.stroke(); x.setLineDash([]);
      x.fillStyle = good ? '#4fd1b5' : '#ef5f6f'; x.save(); x.translate(xAt(a), y(pa)); x.rotate(Math.PI / 4); x.fillRect(-3, -3, 6, 6); x.restore();
    }
  }
  // entries and exits of the variant chosen in the strategy journal
  if ($('showbacktest')?.checked && S.journal && S.journal.symbol === S.symbol && rows.length) {
    const X = t => { const i = candleIndex(t); return i < start || i >= end ? null : xAt(i); };
    for (const t of S.journal.trades) {
      const a = X(t.entry_ts_ms), b = t.exit_ts_ms == null ? null : X(t.exit_ts_ms);
      if (a == null && b == null) continue;
      S.drawn.journal++;
      const color = t.net_pnl == null ? '#8ab4f8' : t.net_pnl > 0 ? '#4fd1b5' : '#ef5f6f', s = t.direction === 'LONG' ? -1 : 1;
      const selected = journalKey(t) === S.selectedTrade;
      if (a != null && b != null) {
        x.strokeStyle = selected ? color : color + '99'; x.lineWidth = selected ? 3 : 1;
        x.setLineDash(selected ? [] : [2,3]); x.beginPath(); x.moveTo(a,y(t.entry_price)); x.lineTo(b,y(t.exit_price)); x.stroke();
        x.setLineDash([]); x.lineWidth=1;
      }
      x.fillStyle = color;
      if (a != null) { const Y = y(t.entry_price); x.beginPath(); x.moveTo(a, Y + 5 * s); x.lineTo(a - 4, Y - 3 * s); x.lineTo(a + 4, Y - 3 * s); x.fill(); S.tradeHits.push({x:a,y:Y,trade:t}); }
      if (b != null) { const Y=y(t.exit_price); x.fillRect(b - 3, Y - 3, 6, 6); S.tradeHits.push({x:b,y:Y,trade:t}); }
    }
  }
  // simulated round trips and fills
  if ($('showtrades')?.checked && S.overview) {
    for (const t of S.overview.trades || []) {
      if (t.symbol !== S.symbol) continue;
      const a = candleIndex(t.entry_ts_ms), b = candleIndex(t.exit_ts_ms); if (b < start || a >= end) continue;
      const good = num(t.net_pnl) > 0, A = Math.max(a, start - 1), B = Math.min(b, end); S.drawn.trips++;
      x.strokeStyle = good ? '#4fd1b5' : '#ef5f6f'; x.setLineDash([4, 3]); x.beginPath(); x.moveTo(xAt(A), y(num(t.entry_price))); x.lineTo(xAt(B), y(num(t.exit_price))); x.stroke(); x.setLineDash([]);
      if (b >= start && b < end) { x.fillStyle = good ? '#4fd1b5' : '#ef5f6f'; const lbl = (good ? '+' : '') + fmt(t.net_pnl, 2); x.fillText(lbl, Math.min(pw - x.measureText(lbl).width - 2, xAt(b) + 6), y(num(t.exit_price)) - 9); }
    }
    for (const f of S.overview.fills || []) {
      if (f.symbol !== S.symbol) continue;
      const i = candleIndex(f.exchange_ts_ms); if (i < start || i >= end) continue;
      const X = xAt(i), Y = y(num(f.price)), buy = f.side === 'buy'; S.drawn.fills++;
      x.fillStyle = buy ? '#26e0a8' : '#ff6b7d'; x.strokeStyle = '#05080d';
      x.beginPath(); if (buy) { x.moveTo(X, Y); x.lineTo(X - 6, Y + 9); x.lineTo(X + 6, Y + 9); } else { x.moveTo(X, Y); x.lineTo(X - 6, Y - 9); x.lineTo(X + 6, Y - 9); }
      x.closePath(); x.fill(); x.stroke();
    }
  }
  // horizontal lines: position, working orders (draggable), last price
  const hline = (p, color, label, dash, drag) => {
    const Y = y(num(p)); if (!(Y >= 0 && Y <= ph)) return;
    x.strokeStyle = color; x.setLineDash(dash || []); x.beginPath(); x.moveTo(0, Math.round(Y) + .5); x.lineTo(pw, Math.round(Y) + .5); x.stroke(); x.setLineDash([]);
    const tw = x.measureText(label).width + 8; x.fillStyle = color; x.fillRect(pw - tw - 4, Y - 8, tw, 16); x.fillRect(pw, Y - 8, axisW, 16);
    x.fillStyle = '#05080d'; x.fillText(label, pw - tw, Y); x.fillText(fmt(p, dp), pw + 4, Y);
    if (drag) { S.lines.push({Y, ...drag}); S.drawn.orders++; }
  };
  const pos = position();
  if (pos) hline(pos.avg_price, '#d5e0ea', 'ПОЗ ' + (num(pos.qty) > 0 ? '+' : '') + pos.qty + unrealizedText(pos), [6, 3]);
  for (const o of working()) {
    const role = o.role || 'entry';
    const color = role === 'tp' ? '#4fd1b5' : role === 'sl' ? '#f0883e' : (o.side === 'buy' ? '#26b98f' : '#ef5f6f');
    if (o.price != null) hline(o.price, color, (role === 'entry' ? (o.side === 'buy' ? 'BUY ' : 'SELL ') + (o.type === 'stop' ? 'STP ' : 'LMT ') : role.toUpperCase() + ' ') + o.qty + (o.data_state && o.data_state !== 'OK' ? ' ⏸' : ''), o.type === 'stop' ? [3, 3] : [], {order: o, field: 'price'});
    if (role === 'entry') for (const f of ['tp', 'sl']) if (o[f] != null) hline(o[f], f === 'tp' ? '#4fd1b5' : '#f0883e', f.toUpperCase() + ' #' + o.id, [2, 4], {order: o, field: f});
  }
  if (S.drag?.kind === 'chart' && S.drag.price != null) hline(S.drag.price, '#8fd3ff', fmt(S.drag.price, dp), [1, 2]);
  if (S.last != null) { const Y = y(num(S.last)); if (Y >= 0 && Y <= ph) { x.fillStyle = '#8fd3ff'; x.fillRect(pw, Y - 8, axisW, 16); x.fillStyle = '#05080d'; x.fillText(fmt(S.last, dp), pw + 4, Y); } }
  // crosshair
  if (S.hover && !S.drag) {
    const {X, Y} = S.hover; x.strokeStyle = '#3a5068'; x.setLineDash([3, 3]);
    x.beginPath(); x.moveTo(X + .5, 0); x.lineTo(X + .5, ph); x.moveTo(0, Y + .5); x.lineTo(pw, Y + .5); x.stroke(); x.setLineDash([]);
    x.fillStyle = '#263648'; x.fillRect(pw, Y - 8, axisW, 16); x.fillStyle = '#d5e0ea'; x.fillText(py(Y).toFixed(dp), pw + 4, Y);
  }
  if (start === 0 && !S.olderDone) { x.fillStyle = '#55677a'; x.fillText(S.loadingOlder ? '⟵ загрузка истории…' : '⟵ потяните вправо: старее', 6, ph - 10); }
}
function unrealizedText(pos) {
  const last = num(S.last ?? pos.mark), q = num(pos.qty), avg = num(pos.avg_price);
  if (!Number.isFinite(last) || !Number.isFinite(q)) return '';
  const u = (last - avg) * q; return ' · ' + (u >= 0 ? '+' : '') + u.toFixed(2);
}
let drawQueued = false, previousViewport;
function redraw() {
  if (drawQueued) return;
  drawQueued = true;
  requestAnimationFrame(() => {
    drawQueued = false;
    try {
      drawChart();
      CURTAIN?.afterChart();
      const range = window.TerminanTerminal?.range();
      const key = range ? `${S.symbol}:${range.start}:${range.end}` : null;
      if (previousViewport !== key) {
        previousViewport = key;
        document.dispatchEvent(new CustomEvent('terminan:viewport', {detail:range}));
      }
    } catch (e) { console.error(e); }
  });
}

async function loadOlder() {
  if (S.loadingOlder || S.olderDone || !S.rows.length) return;
  S.loadingOlder = true; redraw();
  const symbol = S.symbol, tf = S.tf, first = S.rows[0].t;
  try {
    const rows = await P.api('/api/candles?symbol=' + encodeURIComponent(symbol) + '&timeframe=' + encodeURIComponent(tf) + '&end_ms=' + (first - 1), GRID);
    if (symbol !== S.symbol || tf !== S.tf || S.rows[0]?.t !== first) return;
    const older = rows.filter(r => Number.isFinite(r.t) && r.t < first);
    if (!older.length) S.olderDone = true;
    else { S.rows = [...older, ...S.rows]; S.offset += 0; }
  } catch (e) { $('chart-tip').textContent = 'История недоступна: ' + e.message; }
  finally { S.loadingOlder = false; redraw(); }
}
const journalKey = t => [t.entry_ts_ms,t.timeframe,t.level_type,t.level_price].join(':');

function chartEvents() {
  const c = $('chart'); if (!c) return;
  new ResizeObserver(() => redraw()).observe(c);
  c.addEventListener('wheel', e => {
    e.preventDefault();
    // Tied ladder: the wheel over the price axis zooms prices, i.e. the ladder step.
    if (S.chartBox?.tied && e.clientX - c.getBoundingClientRect().left >= S.chartBox.pw - S.chartBox.lane) { tieZoom(e.deltaY > 0 ? 1 : -1); return; }
    S.autoCount = false; S.count = Math.max(15, Math.min(2000, S.count * (e.deltaY > 0 ? 1.15 : 1 / 1.15)));
    if (visible().start === 0) loadOlder(); redraw();
  }, {passive: false});
  const local = e => { const r = c.getBoundingClientRect(); return {X: e.clientX - r.left, Y: e.clientY - r.top}; };
  const selectButton=$('chart-level-mode'), studyMessage=$('chart-study-message');
  function chooseMode(active) {
    S.pickingStudy=active;
    selectButton?.setAttribute('aria-pressed',String(active));
    if(studyMessage)studyMessage.textContent=active?'Нажмите на линию уровня или SMA':'';
  }
  function openBuilder(detail) {
    chooseMode(false);
    document.dispatchEvent(new CustomEvent('terminan:study',{detail:{symbol:S.symbol,...detail}}));
  }
  selectButton?.addEventListener('click',()=>{
    chooseMode(!S.pickingStudy);
    if(S.pickingStudy){const m=selectButton.closest('.menu'); if(m)m.open=false;}   // the menu would lie over the level to be clicked
  });
  $('show-wide-days')?.addEventListener('change',()=>{
    if($('show-wide-days').checked && $('tf').value!=='1d'){
      $('tf').value='1d'; $('tf').dispatchEvent(new Event('change'));
    }else redraw();
  });
  $('tf')?.addEventListener('change',()=>{if($('tf').value!=='1d' && $('show-wide-days'))$('show-wide-days').checked=false;});
  $('chart-ma-test')?.addEventListener('click',()=>{
    const settings=chartSma();
    if(!settings){studyMessage.textContent='Укажите 2 ≤ быстрая < медленная ≤ 500';return;}
    $('show-sma').checked=true; redraw(); openBuilder({technical:settings});
  });
  for(const id of ['show-sma','sma-fast','sma-slow'])$(id)?.addEventListener('change',()=>{
    const settings=chartSma();
    if(studyMessage)studyMessage.textContent=settings?'':'Укажите 2 ≤ быстрая < медленная ≤ 500';
    redraw();
    if($('show-sma')?.checked && settings && !S.historical && settings.slow+120>S.rows.length)P?.loadChart?.(true);
  });
  c.addEventListener('pointerdown', e => {
    const {X, Y} = local(e), box = S.chartBox; if (!box) return;
    if(S.pickingStudy){
      if(X<box.pw && Y<box.ph){
        const levels=S.levelHits.filter(h=>X>=h.at&&Math.abs(Y-h.Y)<8).sort((a,b)=>Math.abs(a.Y-Y)-Math.abs(b.Y-Y));
        const moving=S.smaHits.find(h=>Math.hypot(X-h.x,Y-h.y)<8);
        if(levels[0]){S.studyLevel=levels[0].level;openBuilder({level:S.studyLevel});redraw();return;}
        if(moving){openBuilder({technical:moving.settings});return;}
      }
      studyMessage.textContent='Линия не выбрана. Нажмите ближе к уровню или SMA';return;
    }
    const hit = (S.tradeHits || []).map(h => ({...h,distance:Math.hypot(X-h.x,Y-h.y)})).filter(h=>h.distance<10)
      .sort((a,b)=>a.distance-b.distance)[0];
    if (hit && $('chart-trade-popup')) {
      const t=hit.trade;
      S.selectedTrade=journalKey(t);
      const returnPct=t.net_bps ?? (t.notional && t.net_pnl != null ? t.net_pnl/t.notional*1e4 : null);
      $('chart-trade-text').textContent=[`${t.direction} · ${t.timeframe} ${t.level_type} ${t.level_price}`,
        `Вход ${utc(t.entry_ts_ms)} @ ${t.entry_price}`,`Выход ${t.exit_ts_ms ? utc(t.exit_ts_ms)+' @ '+t.exit_price : 'открыта'}`,
        `Причина выхода ${t.exit_reason || '—'}`,`Итог ${t.net_pnl ?? '—'} USDT · ${returnPct == null ? '—' : (returnPct/100).toFixed(3)} %`].join('\n');
      const params=new URLSearchParams({symbol:S.symbol,source:'journal:'+(t.strategy_id || S.journal.strategy || 'legacy_grid'),
        run:S.journal.variant,trade:S.selectedTrade,from:new Date(t.entry_ts_ms-864e5).toISOString().slice(0,10),
        to:new Date((t.exit_ts_ms ?? t.entry_ts_ms)+864e5).toISOString().slice(0,10)});
      $('chart-trade-link').href='/strategies?'+params;
      $('chart-trade-popup').hidden=false;
      redraw(); return;
    }
    const line = X < box.pw && S.lines.find(l => Math.abs(l.Y - Y) <= 5);
    S.drag = line ? {kind: 'chart', order: line.order, field: line.field, price: null} : {kind: 'pan', x0: X, offset0: S.offset};
    c.setPointerCapture(e.pointerId);
  });
  c.addEventListener('pointermove', e => {
    const {X, Y} = local(e), box = S.chartBox; S.hover = {X, Y};
    if (box && !S.drag) {
      const i = box.lane && X >= box.pw - box.lane ? box.end - 1 : box.start + Math.floor(X / box.dx), r = S.rows[i];
      c.style.cursor = X < box.pw && S.lines.some(l => Math.abs(l.Y - Y) <= 5) ? 'ns-resize' : 'crosshair';
      $('chart-tip').textContent = r ? utc(r.t).slice(0, 16) + '  O ' + r.o + '  H ' + r.h + '  L ' + r.l + '  C ' + r.c + (r.v != null ? '  V ' + D.plain(r.v) : '') + (r.poc != null ? '  POC ' + D.plain(r.poc) : '') : '';
      const found = X < box.pw && (candlePatterns.hit(X, Y) || smartMoney.hit(X, Y) || newsEvents.hit(X, Y)); c.title = found || '';
    }
    if (S.drag?.kind === 'pan' && box) {
      S.offset = Math.max(0, Math.min(Math.max(0, S.rows.length - 10), S.drag.offset0 + (X - S.drag.x0) / box.dx));
      if (visible().start === 0) loadOlder();
    } else if (S.drag?.kind === 'chart' && box) {
      const dp = Math.max(0, decimals(S.rows[S.rows.length - 1]?.c));
      S.drag.price = box.py(Y).toFixed(dp);
    }
    redraw();
  });
  const end = () => {
    const d = S.drag; S.drag = null;
    if (d?.kind === 'chart' && d.price != null) modify(d.order, d.field, d.price);
    redraw();
  };
  c.addEventListener('pointerup', end); c.addEventListener('pointercancel', () => { S.drag = null; redraw(); });
  c.addEventListener('pointerleave', () => { S.hover = null; redraw(); });
  function showLatest() {
    if (S.historical) {
      S.rows = S.liveRows;
      S.historical = false;
      S.olderDone = false;
    }
    S.offset = 0;
    redraw();
  }
  c.addEventListener('dblclick', () => { S.autoCount = true; showLatest(); });
  $('chart-latest')?.addEventListener('click', showLatest);
  $('chart-trade-close')?.addEventListener('click', () => { $('chart-trade-popup').hidden=true; S.selectedTrade=null; redraw(); });
  for (const id of ['showpoc', 'showtrades', 'showlevels']) $(id)?.addEventListener('change', redraw);
  $('showbacktest')?.addEventListener('change', () => { if ($('showbacktest').checked && !S.strategies) loadStrategies(); redraw(); });
}

// ------------------------------------------------------------ overview polling
let overviewTimer = null, overviewBusy = false;
function statusLine() {
  const out = $('sim-status'); if (!out) return;
  const m = S.overview?.matching, age = S.overviewOk ? Date.now() - S.overviewOk : null;
  const stale = age == null || age > 3 * OVERVIEW_MS + 2000 || (m && m.state !== 'OK');
  let text = 'Симуляция: ';
  if (S.overviewErr && !S.overview) text += S.overviewErr;
  else if (!S.overview) text += 'нет данных';
  else {
    text += 'обновлено ' + new Date(S.overviewOk).toTimeString().slice(0, 8);
    if (m) text += ' · сопоставлено до ' + utc(m.through_ms).slice(11, 19) + ' UTC · ' + (DATA_STATES[m.state] || m.state) + (m.reason ? ' (' + m.reason + ')' : '');
    if (S.overviewErr) text += ' · ' + S.overviewErr + ' · повтор с задержкой';
  }
  out.textContent = text; out.dataset.stale = String(!!stale);
}
async function pollOverview(now) {
  if (now) { clearTimeout(overviewTimer); overviewTimer = null; }
  if (overviewBusy) return; overviewBusy = true;
  const symbol = S.symbol;
  try {
    const v = await getJSON('/api/paper/overview?symbol=' + encodeURIComponent(symbol), 8000);
    if (symbol !== S.symbol) return;
    if (!v || typeof v !== 'object' || !Array.isArray(v.orders)) throw Error('Grid не отдал данные симуляции');
    S.overview = v; S.overviewOk = Date.now(); S.overviewErr = v.configured === false ? 'Grid не настроен' : null; S.failures = 0;
    renderOrders(); renderPosition(); renderLadder(); redraw();
  } catch (e) {
    if (symbol === S.symbol) { S.failures++; S.overviewErr = e.message; }
  } finally {
    overviewBusy = false; statusLine();
    const wait = Math.min(MAX_BACKOFF_MS, OVERVIEW_MS * 2 ** Math.min(S.failures, 5));
    clearTimeout(overviewTimer); overviewTimer = setTimeout(() => { if (!document.hidden) pollOverview(); else overviewTimer = setTimeout(pollOverview, wait); }, wait);
  }
}
function renderPosition() {
  const box = $('position'); if (!box) return;
  const pos = position();
  if (!pos) { box.textContent = 'Открытой позиции ' + S.symbol + ' нет'; box.className = 'wide'; return; }
  const u = unrealizedText(pos);
  box.textContent = (num(pos.qty) > 0 ? 'Куплено (LONG) ' : 'Продано (SHORT) ') + pos.qty + ' @ ' + pos.avg_price + ', с ' + utc(pos.entry_ts_ms).slice(5, 16) + ' UTC\nСейчас: ' + (u.replace(' · ', '') || '—') + ' $, комиссии ' + fmt(pos.fees, 4);
  box.className = 'wide ' + pnlClass(u.replace(/[^0-9.+-]/g, ''));
  box.style.whiteSpace = 'pre-wrap';
}
function table(cols, rows, empty) {
  if (!rows.length) { const p = document.createElement('p'); p.className = 'muted'; p.textContent = empty; return p; }
  const t = document.createElement('table'); t.className = 'grid'; const head = document.createElement('tr');
  for (const [name, , cls] of cols) { const th = document.createElement('th'); th.textContent = name; if (cls) th.className = cls; head.append(th); }
  t.append(head);
  for (const r of rows) {
    const tr = document.createElement('tr');
    for (const [, get, cls] of cols) { const td = document.createElement('td'); const v = get(r); if (v instanceof Node) td.append(v); else td.textContent = v == null ? '—' : String(v); if (cls) td.className = typeof cls === 'function' ? cls(r) : cls; tr.append(td); }
    t.append(tr);
  }
  return t;
}
function renderOrders() {
  const v = S.overview; if (!v) return;
  const work = working(), done = (v.orders || []).filter(o => o.status !== 'WORKING').slice(0, 100);
  $('orders-working')?.replaceChildren(table([
    ['#', o => o.id], ['Сторона', o => o.side.toUpperCase()], ['Тип', o => o.type + (o.role !== 'entry' ? ' · ' + ROLE[o.role] : '')],
    ['Кол-во', o => o.qty, 'num'], ['Цена', o => o.price ?? 'рынок', 'num'], ['TP', o => o.tp, 'num'], ['SL', o => o.sl, 'num'],
    ['Данные', o => (DATA_STATES[o.data_state] || o.data_state) + (o.data_reason ? ' · ' + o.data_reason : ''), o => o.data_state === 'OK' ? 'ok' : 'warn'],
    ['Выставлен', o => utc(o.placed_ms).slice(11)],
    ['', o => { const b = document.createElement('button'); b.type = 'button'; b.textContent = '×'; b.title = 'Отменить ордер #' + o.id; b.setAttribute('aria-label', 'Отменить ордер ' + o.id); b.onclick = () => cancelOrder(o); return b; }],
  ], work, 'Нет рабочих ордеров по ' + S.symbol));
  $('orders-history')?.replaceChildren(table([
    ['#', o => o.id], ['Сторона', o => o.side.toUpperCase()], ['Тип', o => o.type + ' · ' + (ROLE[o.role] || o.role)], ['Кол-во', o => o.filled_qty ?? o.qty, 'num'],
    ['Цена', o => o.price ?? 'рынок', 'num'], ['Статус', o => o.status === 'FILLED' ? 'исполнен ' + utc(o.filled_ms).slice(11) + ' @ ' + o.fill_price : (CANCEL[o.cancel_reason] || o.cancel_reason || o.status)],
  ], done, 'История пуста'));
  $('orders-fills')?.replaceChildren(table([
    ['Время (биржа, UTC)', f => utc(f.exchange_ts_ms)], ['Ордер', f => '#' + f.order_id + ' ' + (ROLE[f.role] || f.role)], ['Сторона', f => f.side.toUpperCase(), f => f.side === 'buy' ? 'ok' : 'bad'],
    ['Кол-во', f => f.qty, 'num'], ['Цена', f => f.price, 'num'], ['Комиссия', f => f.fee, 'num'], ['Ликвидность', f => f.liquidity], ['Правило', f => f.basis],
  ], (v.fills || []).slice(0, 200), 'Исполнений нет'));
  $('orders-trades')?.replaceChildren(tradesTable((v.trades || []).slice().reverse(), 'Закрытых сделок нет'));
}
function tradesTable(trips, empty) {
  return table([
    ['Инстр.', t => t.symbol], ['Сторона', t => t.side === 'long' ? 'LONG' : 'SHORT', t => t.side === 'long' ? 'ok' : 'bad'], ['Кол-во', t => t.qty, 'num'],
    ['Вход (UTC)', t => utc(t.entry_ts_ms)], ['Цена входа', t => t.entry_price, 'num'], ['Выход (UTC)', t => utc(t.exit_ts_ms)], ['Цена выхода', t => t.exit_price, 'num'],
    ['Выход по', t => ROLE[t.exit_role] || t.exit_role || '—'], ['Комиссии', t => fmt(t.fees, 4), 'num'], ['Net PnL', t => fmt(t.net_pnl, 4), t => 'num ' + pnlClass(t.net_pnl)],
  ], trips, empty);
}

// ------------------------------------------------------------ statistics tab
let statsTimer = null;
function statsScope() { return document.querySelector('input[name=stats-scope]:checked')?.value === 'symbol' ? S.symbol : null; }
async function loadStats() {
  clearTimeout(statsTimer);
  const scope = statsScope();
  try {
    const v = await getJSON('/api/paper/stats' + (scope ? '?symbol=' + encodeURIComponent(scope) : ''));
    if (!v || typeof v !== 'object' || !v.summary) throw Error(v?.configured === false ? 'Grid не настроен' : 'нет данных симуляции');
    S.stats = v; renderStats(); $('stats-upd').textContent = 'обновлено ' + new Date().toTimeString().slice(0, 8) + ' · СИМУЛЯЦИЯ';
    $('stats-upd').className = 'muted';
  } catch (e) { $('stats-upd').textContent = 'Статистика недоступна: ' + e.message; $('stats-upd').className = 'warn'; }
  if (!$('panel-stats').hidden) statsTimer = setTimeout(loadStats, STATS_MS);
}
function renderStats() {
  const v = S.stats, s = v.summary, pct = x => (x == null ? '—' : (100 * x).toFixed(1) + '%');
  const cards = [['Сделок', s.trades], ['Win rate', pct(s.win_rate)], ['Profit factor', s.profit_factor == null ? '—' : s.profit_factor.toFixed(2)],
    ['Net PnL', fmt(s.net_pnl, 2)], ['Комиссии', fmt(s.fees, 2)], ['Макс. просадка', fmt(s.max_drawdown, 2) + ' · ' + pct(s.max_drawdown_pct)],
    ['Ожидание / сделку', fmt(s.expectancy, 3)], ['Капитал', fmt(v.equity, 2)], ['Стартовый', fmt(v.starting_balance, 0)],
    ['Средн. выигрыш', fmt(s.avg_win, 3)], ['Средн. проигрыш', fmt(s.avg_loss, 3)], ['Комиссия taker', v.fee_model?.taker_fee_rate ?? '—']];
  $('stats-cards').replaceChildren(...cards.map(([k, val]) => { const d = document.createElement('div'); d.className = 'card'; const a = document.createElement('span'); a.textContent = k; const b = document.createElement('b'); b.textContent = String(val); if (k === 'Net PnL') b.className = pnlClass(s.net_pnl); d.append(a, b); return d; }));
  const group = (obj, label) => table([[label, r => r[0]], ['Сделок', r => r[1].trades, 'num'], ['Win rate', r => pct(r[1].win_rate), 'num'], ['Net PnL', r => fmt(r[1].net_pnl, 4), r => 'num ' + pnlClass(r[1].net_pnl)]],
    Object.entries(obj || {}), 'Нет закрытых сделок');
  $('stats-symbols').replaceChildren(group(v.per_symbol, 'Инструмент'));
  $('stats-sessions').replaceChildren(group(Object.fromEntries(Object.entries(v.per_session || {}).map(([k, x]) => [{asia: 'Азия 00–08', europe: 'Европа 08–16', us: 'США 16–24'}[k] || k, x])), 'Сессия'));
  $('stats-trades').replaceChildren(tradesTable((v.trades || []).slice().reverse().slice(0, 500), 'Закрытых сделок нет'));
  drawEquity();
}
function drawEquity() {
  const c = $('equity'), v = S.stats; if (!c || !v) return;
  const dpr = Math.min(devicePixelRatio || 1, 2), w = c.clientWidth, h = c.clientHeight; if (!w || !h) return;
  c.width = w * dpr; c.height = h * dpr; const x = c.getContext('2d'); x.setTransform(dpr, 0, 0, dpr, 0, 0); x.clearRect(0, 0, w, h);
  x.font = '11px "JetBrains Mono",Consolas,monospace'; x.textBaseline = 'middle';
  const pts = (v.equity_curve || []).map(p => num(p.equity)).filter(Number.isFinite);
  if (pts.length < 2) { x.fillStyle = '#55677a'; x.fillText('Кривая появится после первой закрытой сделки', 10, h / 2); return; }
  const hi = Math.max(...pts), lo = Math.min(...pts), span = Math.max(hi - lo, 1e-9), L = 64, R = w - 8;
  const X = i => L + (R - L) * i / (pts.length - 1), Y = e => 8 + (hi - e) / span * (h - 16);
  x.fillStyle = '#5f7286'; [hi, (hi + lo) / 2, lo].forEach(e => { x.fillText(e.toFixed(2), 4, Y(e)); x.strokeStyle = '#122030'; x.beginPath(); x.moveTo(L, Y(e)); x.lineTo(R, Y(e)); x.stroke(); });
  // Drawdown: the area between the running peak and the curve.
  const peaks = []; pts.reduce((m, e, i) => (peaks[i] = Math.max(m, e)), -Infinity);
  x.fillStyle = '#ef5f6f2e'; x.beginPath(); pts.forEach((e, i) => (i ? x.lineTo(X(i), Y(peaks[i])) : x.moveTo(X(i), Y(peaks[i]))));
  for (let i = pts.length - 1; i >= 0; i--) x.lineTo(X(i), Y(pts[i])); x.closePath(); x.fill();
  x.strokeStyle = pts[pts.length - 1] >= pts[0] ? '#4fd1b5' : '#ef5f6f'; x.lineWidth = 2; x.beginPath();
  pts.forEach((e, i) => (i ? x.lineTo(X(i), Y(e)) : x.moveTo(X(i), Y(e)))); x.stroke(); x.lineWidth = 1;
}

// ------------------------------------------------------------ strategies tab
async function loadStrategies() {
  const symbol = S.symbol, box = $('strategy-runs');
  try {
    const v = await getJSON('/api/paper/strategies?symbol=' + encodeURIComponent(symbol), 20000);
    if (symbol !== S.symbol) return;
    if (!v || typeof v !== 'object' || !Array.isArray(v.runs)) throw Error('нет данных');
    S.strategies = v; v.runs.forEach((r, i) => { r._show = i === 0; });
    renderStrategies(); redraw();
  } catch (e) { if (symbol === S.symbol && box) box.textContent = 'Стратегии недоступны: ' + e.message; }
}
function renderStrategies() {
  const v = S.strategies, pct = x => (x == null ? '—' : (100 * x).toFixed(1) + '%'), bps = x => (x == null ? '—' : Number(x).toFixed(2));
  $('strategy-runs').replaceChildren(table([
    ['На графике', r => { const b = document.createElement('input'); b.type = 'checkbox'; b.checked = r._show; b.setAttribute('aria-label', 'Показать сделки ' + r.method); b.onchange = () => { r._show = b.checked; if (b.checked) $('showbacktest').checked = true; redraw(); }; return b; }],
    ['Метод / паттерн', r => r.method + ' · ' + r.pattern], ['Напр.', r => r.direction], ['Горизонт', r => Math.round(r.horizon_ms / 60000) + ' мин', 'num'],
    ['Статус', r => r.status], ['Сделок', r => r.stats.trades, 'num'], ['Win rate', r => pct(r.stats.win_rate), 'num'],
    ['Средн. bps', r => bps(r.stats.mean_net_bps), r => 'num ' + pnlClass(r.stats.mean_net_bps)], ['Σ bps', r => bps(r.stats.sum_net_bps), 'num'],
    ['PF', r => (r.stats.profit_factor == null ? '—' : r.stats.profit_factor.toFixed(2)), 'num'], ['Макс. DD bps', r => bps(r.stats.max_drawdown_bps), 'num'],
    ['По выборкам', r => Object.entries(r.stats.per_split || {}).map(([k, s]) => k + ': ' + s.trades + ' · ' + bps(s.mean_net_bps)).join('; ')],
    ['Срез данных', r => utc(r.dataset_cutoff_ms).slice(0, 16)],
  ], v.runs, 'Нет сохранённых исследовательских симуляций по ' + S.symbol));
}

// ------------------------------------------------------------ cluster curtain
// The footprint curtain between the chart and the ladder lives in
// static/cluster_view.js; these are its views of the terminal's state.
let CURTAIN = null;
function curtainState() {
  const v = S.dom.model, all = S.dom.tape.toArray(), now = Date.now() + S.dom.serverOffset;
  // Beside the tape a trade counts when it has landed, elsewhere at once.
  const landed = S.chartBox?.lane ? (S.dom.clock ?? now - M.LAG_MS) - (CALM.matches ? 0 : M.FLY_MS) : Infinity;
  return {symbol: S.symbol, tf: S.tf, tfMs: timeframeMs(S.tf), rows: S.rows, box: S.chartBox, newest: all[all.length - 1]?.t ?? 0,
    tick: num(S.dom.tick) > 0 ? num(S.dom.tick) : 0, tickText: S.dom.tick, tape: landed === Infinity ? all : all.filter(t => t.t <= landed),
    serverNow: now, historical: S.historical,
    walls: v ? [...v.dens].map(([u, x]) => {
      const side = v.agg.asks.has(u) ? 'asks' : 'bids';
      return {price: v.grid.anchor + u * v.grid.tick, side, qty: v.agg[side].get(u)?.qty || 0, ratio: x.ratio};
    }) : []};
}
// The ladder's rows on the page: the reference of the shared price scale when tied.
// Where the chart, the tape and the ladder are. Reading this after a write forces a layout of the
// whole page, so it is kept until something is resized or scrolled (and a second at most).
function measure() {
  const chart = $('chart'), book = $('bookrows'), tape = S.dom.view?.tape; if (!chart || !book) return null;
  const c = chart.getBoundingClientRect(), b = book.getBoundingClientRect();
  return S.dom.rects = {at: performance.now(), chart: c, tape: tape ? tape.getBoundingClientRect() : b, bookTop: b.top + book.clientTop, chartTop: c.top + chart.clientTop, chartH: chart.clientHeight};
}
const rects = () => (S.dom.rects && performance.now() - S.dom.rects.at < 1000 ? S.dom.rects : measure());
function ladderRowsFrame() {
  const v = S.dom.model, box = $('bookrows');
  if (!v || !v.units.length || !box || !v.grid.known) return null;
  const r = rects(), offset = r.bookTop - r.chartTop;
  if (Math.abs(offset) > 400) return null;   // the ladder is below the chart (narrow screen): no common rows
  return {topPrice: v.grid.anchor + v.units[0] * v.grid.tick, rowStep: v.grid.agg * v.grid.tick, rowH: ROW_H,
    offset, agg: v.grid.agg};
}
const curtainAggs = () => (CURTAIN?.tied() ? D.WIDE_AGGS : D.AGGS);
// Price zoom of the tied chart: the ladder step, keeping the middle row's price.
function tieZoom(dir) {
  const v = S.dom.model, next = D.stepAgg(S.dom.settings.agg, dir, D.WIDE_AGGS);
  if (!v || next === S.dom.settings.agg) return;
  if (!S.dom.auto && v.units.length) {
    const half = Math.floor((v.units.length - 1) / 2), mid = v.grid.anchor + v.units[half] * v.grid.tick;
    S.dom.topPrice = mid + half * next * v.grid.tick;
  }
  setAgg(next);
}
function curtainLadderChanged() {
  if (!CURTAIN) return;
  CURTAIN.onLadder();
  if (!CURTAIN.tied()) return;
  const f = ladderRowsFrame(), sig = f ? [f.topPrice, f.rowStep, Math.round(f.offset)].join('|') : '';
  if (sig !== S.tieSig) { S.tieSig = sig; redraw(); }
}
function initCurtain() {
  const chart = $('chart'), wrap = $('chartwrap');
  if (!chart || !wrap) return;
  const forget = () => { S.dom.rects = null; }, sizes = new ResizeObserver(forget);
  for (const e of [chart, $('bookrows')]) if (e) sizes.observe(e);
  addEventListener('scroll', forget, {capture: true, passive: true}); addEventListener('resize', forget);
  CURTAIN = createCurtain({chart, wrap, tools: $('curtain-tools'), state: curtainState, ladderFrame: ladderRowsFrame, stepKnown: autoStep,
    redrawChart: () => { S.tieSig = null; redraw(); renderLadder(); }, loadChart: () => P?.loadChart?.(true)});
}

// ------------------------------------------------------------ public hooks for the page script
window.TerminanTerminal = {
  candles(rows, tf) {
    if (!Array.isArray(rows)) return;
    const clean = rows.filter(r => r && Number.isFinite(r.t));
    S.liveRows = clean; if (tf === '1m' && S.tf === '1m') autoStep();
    if (S.historical && tf === S.tf && (!P || P.symbol === S.symbol)) return;
    S.historical = false;
    if (tf !== S.tf || !S.rows.length || (P && P.symbol !== S.symbol)) { S.tf = tf; S.rows = clean; S.olderDone = false; S.offset = 0; if (P) S.symbol = P.symbol; }
    else {
      const map = new Map(S.rows.map(r => [r.t, r])); for (const r of clean) map.set(r.t, r);
      S.rows = [...map.values()].sort((a, b) => a.t - b.t);
    }
    redraw();
  },
  observations(symbol, d, book, age) {
    if (symbol !== S.symbol) return;
    S.book = book; S.bookAge = age;
    const trades = d && Array.isArray(d.trades) ? d.trades : [];
    S.tape = trades;
    // The instrument tick comes from Grid's instrument list; without it the ladder guesses from the book.
    const tick = num(d?.tick_size), known = S.dom.tick; S.dom.tick = tick > 0 ? String(d.tick_size) : null;
    if (S.dom.tick !== known) { domSettingsUI(); autoStep(); }
    // Grid's clock: the tape's time axis ends at Grid's "now", not the browser's.
    if (trades.length && Number.isInteger(d.trades_age_ms)) S.dom.serverOffset = trades[trades.length - 1].t + d.trades_age_ms - Date.now();
    else if (book && Number.isInteger(d?.book_age_ms)) S.dom.serverOffset = book.t + d.book_age_ms - Date.now();
    S.dom.tape.add(trades.filter(x => x && Number.isFinite(x.t) && Number.isFinite(num(x.p)) && num(x.v) > 0));
    S.dom.tape.prune(Date.now() + S.dom.serverOffset - D.TAPE_KEEP_MS);
    if (d) CURTAIN?.onTape(Date.now() + S.dom.serverOffset);
    const before = num(S.last);
    if (trades.length) S.last = trades[trades.length - 1].p;
    trackDensities(book);
    showPrice(before); liveChip(d, age);
    renderLadder(); renderPosition(); redraw();
  },
  symbolChanged(symbol) {
    if (symbol === S.symbol) return;
    S.symbol = symbol; S.rows = []; S.liveRows = []; S.historical = false; S.book = null; S.tape = [];
    S.last = null; S.overview = null; S.strategies = null; S.offset = 0; S.olderDone = false;
    S.selectedTrade=null; if ($('chart-trade-popup')) $('chart-trade-popup').hidden=true;
    S.studyLevel=null;
    domSymbolChanged();
    renderLadder(); renderPosition(); redraw(); pollOverview(true);
    if (!$('panel-strategies').hidden || $('showbacktest').checked) loadStrategies();
    if (!$('panel-stats').hidden) loadStats();
  },
  // Trades of the strategy journal to draw (static/strategy_journal.js), or null.
  journal(value) { S.journal = value; if (value && $('showbacktest')) $('showbacktest').checked = true; redraw(); },
  range() {
    const {start, end} = visible();
    return end > start ? {start: S.rows[start].t, end: S.rows[end - 1].t + timeframeMs(S.tf)} : null;
  },
  async focusTrade(ts) {
    const symbol = S.symbol, tf = S.tf;
    const query = new URLSearchParams({symbol, timeframe: tf, end_ms: ts + 30 * timeframeMs(tf)});
    const rows = await P.api('/api/candles?' + query, GRID);
    if (symbol !== S.symbol || tf !== S.tf || !rows.length) return false;
    const historical = rows.filter(r => r && Number.isFinite(r.t));
    const expected = Math.floor(ts / timeframeMs(tf)) * timeframeMs(tf);
    const i = historical.findIndex(r => r.t === expected);
    if (i < 0) return false;
    S.rows = historical;
    S.historical = true;
    S.olderDone = false;
    S.offset = Math.max(0, S.rows.length - i - Math.floor(S.count / 2));
    redraw();
    $('chart').scrollIntoView({block: 'nearest'});
    return true;
  },
  // Read-only snapshot for tests and diagnostics: what the chart drew and where.
  debug() {
    const r = $('chart').getBoundingClientRect();
    return {symbol: S.symbol, rows: S.rows.length, first: S.rows[0]?.t ?? null, drawn: {...S.drawn}, offset: S.offset,
      smartMoney: smartMoney.drawn, news: {drawn: newsEvents.drawn, peaks: newsEvents.peaks, error: newsEvents.error}, studies:{sma:S.smaHits?.length||0,levels:S.levelHits||[]}, candlePatterns: {drawn: candlePatterns.drawn, hits: candlePatterns.hits.map(h => ({x: h.x, y: h.y, w: h.w, h: h.h})), error: candlePatterns.error},
      lines: S.lines.map(l => ({id: l.order.id, field: l.field, x: r.left + 20, y: r.top + l.Y})), mode: S.mode};
  },
  // Read-only snapshot of the cluster curtain for tests and diagnostics.
  curtain() { return CURTAIN ? CURTAIN.debug() : null; },
  curtainResetStats() { CURTAIN?.resetStats(); },
  // Read-only snapshot of the DOM ladder for tests and diagnostics.
  ladder() {
    const v = S.dom.model, st = S.dom.stats, price = u => D.priceOf(u, v.grid);
    return {symbol: S.symbol, rows: v ? v.units.length : 0, top: v && v.units.length ? price(v.units[0]) : null,
      bottom: v && v.units.length ? price(v.units[v.units.length - 1]) : null, auto: S.dom.auto, agg: v ? v.grid.agg : S.dom.settings.agg,
      tick: v ? v.grid.tick : null, tickKnown: v ? v.grid.known : null, stale: !!v?.stale,
      bestBid: v && v.agg.bestBidU != null ? price(v.agg.bestBidU) : null, bestAsk: v && v.agg.bestAskU != null ? price(v.agg.bestAskU) : null,
      densities: v ? [...v.dens.keys()].map(price) : [], circles: S.dom.circles || 0, tape: S.dom.tape.length,
      flown: S.dom.flown,
      flashes: [...S.dom.flashes].map(([p, f]) => ({price: p, kind: f.kind})), settings: {...S.dom.settings},
      renders: st.renders, renderMsMean: st.renders ? st.total / st.renders : 0, renderMsMax: st.max};
  },
};

// ------------------------------------------------------------ wiring
for (const b of document.querySelectorAll('.modes button')) b.addEventListener('click', () => {
  S.mode = b.dataset.mode; for (const o of document.querySelectorAll('.modes button')) o.setAttribute('aria-pressed', String(o === b));
  message(S.mode === 'entry' ? CLICK_HINT : 'Нажмите цену в стакане: там поставим ' + (S.mode === 'tp' ? 'тейк-профит' : 'стоп-лосс') + ' для открытой позиции');
});
$('buy-market')?.addEventListener('click', () => placeEntry('buy', 'market'));
$('sell-market')?.addEventListener('click', () => placeEntry('sell', 'market'));
$('close-position')?.addEventListener('click', () => {
  if (!position()) { message('Нет позиции', 'bad'); return; }
  send('/api/paper/close', {client_id: clientId(), symbol: S.symbol}, o => 'Закрытие ' + orderText(o) + ' · #' + o.id);
});
for (const r of document.querySelectorAll('input[name=stats-scope]')) r.addEventListener('change', loadStats);
document.addEventListener('terminan:tab', e => {
  if (e.detail === 'tab-stats') loadStats();
  if (e.detail === 'tab-strategies') loadStrategies();
});
new ResizeObserver(() => drawEquity()).observe($('equity'));
document.addEventListener('visibilitychange', () => { if (!document.hidden) pollOverview(true); });
// Candle lengths as buttons; the select behind them keeps the value for the rest of the page.
const tfButtons = [...($('tf')?.options || [])].map(o => {
  const b = document.createElement('button'); b.type = 'button'; b.dataset.tf = o.value;
  b.textContent = o.value.replace('m', ' мин').replace('h', ' ч').replace('d', ' день');
  b.addEventListener('click', () => { if ($('tf').value !== o.value) { $('tf').value = o.value; $('tf').dispatchEvent(new Event('change')); } });
  return b;
});
const markTf = () => { for (const b of tfButtons) b.setAttribute('aria-pressed', String(b.dataset.tf === $('tf').value)); };
$('tf-buttons')?.append(...tfButtons); $('tf')?.addEventListener('change', markTf); markTf();
initCurtain(); ladderEvents(); chartEvents();
if (P) { S.tf = P.tf || S.tf; if (P.rows?.length) window.TerminanTerminal.candles(P.rows, P.tf); }
message(CLICK_HINT);
pollOverview(true);
