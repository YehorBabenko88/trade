// Run: node --test tests/browser/test_cluster_curtain.cjs (needs playwright-core and CHROME_PATH).
// The cluster curtain on synthetic data: dragging the line by the ladder opens
// it, columns sit at their candles' x, tied to the chart the curtain rows and
// the ladder rows share y, a new trade grows the last column and moves its
// POC, a closing candle brings a new column, a double click closes it, the
// settings survive a reload, and 60 columns x 80 levels stay within budget.
// CURTAIN_SHOT=<file.png> saves a screenshot (deviceScaleFactor 2);
// CURTAIN_FRAMES=<dir> saves frames of the last candle filling.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {chromium} = require('playwright-core');
const {ROOT, serveStatic} = require('./terminal_helpers.js');

const TICK = 0.0001, MIN = 60000;
const px = u => (u * TICK).toFixed(4);
function rnd(seed) { return () => (seed = (seed * 48271) % 2147483647) / 2147483647; }

// A synthetic market on its own clock: candles of 1m, a stored footprint of
// every closed minute, a live tape and a book around the last price.
function market({candles = 60, levels = 30, startMid = 21450} = {}) {
  // The market's clock stands still between polls unless a test moves it (shift).
  const m = {base: Math.floor(Date.now() / MIN) * MIN + 20000, shift: 0, extra: [], candles, levels};
  m.now = () => m.base + m.shift;
  m.minute = () => Math.floor(m.now() / MIN) * MIN;
  m.mid = t => startMid + Math.round(9 * Math.sin(t / MIN / 7) + 4 * Math.sin(t / MIN / 2.3));
  m.profile = t => {   // levels of one closed minute in ticks: u -> [buy, sell]
    const r = rnd(1 + (t / MIN) % 100000), mid = m.mid(t), half = Math.floor(levels / 2), out = new Map();
    const poc = mid + Math.round((r() - 0.5) * half), up = r() > 0.45;
    for (let u = mid - half; u < mid - half + levels; u++) {
      const base = 800 + 9000 * Math.exp(-((u - poc) ** 2) / (2 * (levels / 6) ** 2)) + r() * 900;
      const lead = up ? 0.62 : 0.38, k = (u > poc && up) || (u < poc && !up) ? 0.18 : 0;
      out.set(u, [Math.round(base * (lead + k)), Math.round(base * (1 - lead - k))]);
    }
    return out;
  };
  m.rows = () => {
    const now = m.minute(), out = [];
    for (let i = 0; i < candles; i++) {
      const t = now - (candles - 1 - i) * MIN, p = m.profile(t), us = [...p.keys()];
      const mid = m.mid(t), prev = m.mid(t - MIN);
      out.push({t, o: px(prev), h: px(Math.max(...us)), l: px(Math.min(...us)), c: px(mid), v: '1000', complete: t < now});
    }
    return out;
  };
  m.trades = () => {
    const now = m.now(), out = [];
    // Trades of the last 50 s on a fixed 1.2 s grid: the ones before this
    // minute are already in the stored footprint and must not count again.
    for (let t = Math.floor((now - 50000) / 1200) * 1200; t <= now; t += 1200) {
      const r = rnd(7 + (t / 1200) % 100000), buy = r() > 0.45, mid = m.mid(Math.floor(t / MIN) * MIN);
      out.push({id: 'tr' + t, t, side: buy ? 'Buy' : 'Sell', p: px(mid + Math.round((r() - 0.5) * 10)), v: String(Math.round(300 + r() * 3000))});
    }
    return [...out, ...m.extra].filter(x => x.t <= now).sort((a, b) => a.t - b.t);
  };
  m.book = () => {
    const mid = m.mid(m.minute()), r = rnd(11), bids = [], asks = [];
    for (let i = 0; i < 50; i++) { bids.push([px(mid - 1 - i), String(Math.round(5000 + r() * 30000))]); asks.push([px(mid + 1 + i), String(Math.round(5000 + r() * 30000))]); }
    asks[6][1] = '640000'; bids[9][1] = '520000';
    return {t: m.now() - 200, bids, asks};
  };
  m.footprint = (q) => {
    const step = Math.round(Number(q.get('step')) / TICK), limit = Number(q.get('limit')), end = q.get('end_ms');
    const covered = m.minute();   // every closed minute is stored; the current one is not yet
    const newest = end ? Math.min(Number(end), covered) - 1 : covered - 1;
    const endB = Math.floor(newest / MIN) * MIN + MIN, startB = endB - limit * MIN, candles = [];
    for (let t = startB; t < endB; t += MIN) {
      if (t >= covered) continue;
      const agg = new Map();
      for (const [u, [b, s]] of m.profile(t)) { const k = Math.floor(u / step) * step, x = agg.get(k) || [0, 0]; x[0] += b; x[1] += s; agg.set(k, x); }
      candles.push({t, levels: [...agg].sort((a, b) => a[0] - b[0]).map(([u, [b, s]]) => [px(u), String(b), String(s)])});
    }
    return {schema: 'terminan.footprint-candles.v1', state: 'OK', symbol: 'XRPUSDT', timeframe: '1m', step: q.get('step'),
      start_ms: startB, end_ms: endB, covered_through_ms: covered, candles, dropped_cells: 0, trading_authorized: false};
  };
  return m;
}

async function setup(page, m, state = {}) {
  state.footprints = 0;
  // The step chosen by hand: the automatic one has its own test in tests/js/minute_flow.test.mjs.
  await page.addInitScript(() => { const k = 'terminan.dom.v1.XRPUSDT'; if (!localStorage.getItem(k)) localStorage.setItem(k, JSON.stringify({agg: 1, autoStep: false}));
    // These tests open and tie the curtain themselves.
    const c = 'terminan.curtain.v2.XRPUSDT'; if (!localStorage.getItem(c)) localStorage.setItem(c, JSON.stringify({open: false, tie: false, zones: true})); });
  await page.route('http://127.0.0.1:8765/**', async route => {
    const req = route.request(), url = new URL(req.url());
    if (url.pathname.startsWith('/static/')) return serveStatic(route, url);
    if (url.pathname === '/') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8')});
    if (url.pathname === '/api/instruments') return route.fulfill({headers: {'X-Terminan-Data-Status': 'grid.market.v1'}, json: ['XRPUSDT']});
    if (url.pathname === '/api/observations') {
      const trades = m.trades(), now = m.now();
      return route.fulfill({json: {state: 'OBSERVED', symbol: 'XRPUSDT', book: m.book(), trades, book_age_ms: 200,
        trades_age_ms: trades.length ? now - trades[trades.length - 1].t : null, coverage: 'CONTINUOUS',
        capture: {covered_until_ms: now}, depth: 200, tick_size: '0.0001', execution_authority: false}});
    }
    if (url.pathname === '/api/footprint-candles') { state.footprints++; return route.fulfill({json: m.footprint(url.searchParams)}); }
    if (url.pathname === '/api/cluster-patterns') return route.fulfill({json: state.patterns ? state.patterns(url.searchParams, m) : {state: 'NOT_CONFIGURED', trading_authorized: false}});
    if (url.pathname === '/api/paper/overview')
      return route.fulfill({json: {schema: 'grid.paper.v1', simulation: true, configured: true, symbol: 'XRPUSDT', orders: [],
        fills: [], matching: {through_ms: Date.now(), state: 'OK', reason: null}, position: null, trades: []}});
    if (url.pathname === '/api/candles') return route.fulfill({headers: {'X-Terminan-Data-Status': 'grid.market.v1'}, json: m.rows()});
    if (url.pathname === '/api/status') return route.fulfill({json: {}});
    if (url.pathname === '/api/logs') return route.fulfill({json: {state: 'SOURCE_ADAPTER_NOT_CONNECTED'}});
    return route.fulfill({headers: {'X-Terminan-Data-Status': 'grid.market.v1'}, json: []});
  });
}

const curtain = page => page.evaluate(() => window.TerminanTerminal.curtain());
async function waitFor(page, check, label, tries = 100) {
  let d;
  for (let i = 0; i < tries; i++) { d = await curtain(page); if (d && check(d)) return d; await page.waitForTimeout(100); }
  assert.fail('curtain never reached: ' + label + ' ' + JSON.stringify(d && {...d, cells: d.cells.length, columnXs: d.columnXs.length}));
}
const menu = page => page.evaluate(() => { document.querySelector('#curtain-more').open = true; });
async function dragSplit(page, dx) {
  const box = await page.locator('#curtain-split').boundingBox();
  const x = box.x + box.width / 2, y = box.y + box.height / 2;
  await page.mouse.move(x, y); await page.mouse.down();
  await page.mouse.move(x + dx, y, {steps: 10}); await page.mouse.up();
}

test('cluster patterns: markers at their candles, zones from the moment known, tooltip, switches, archived step', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  try {
    const page = await (await browser.newContext({viewport: {width: 1700, height: 1150}, deviceScaleFactor: 2})).newPage();
    const errors = []; page.on('pageerror', e => errors.push(e.message));
    const m = market(), state = {asked: []};
    const plain = m.footprint;
    m.footprint = q => {      // archived candles exist on a step of ten ticks only
      const step = Math.max(10, Math.round(Number(q.get('step')) / TICK)), p = new URLSearchParams(q); p.set('step', px(step));
      return {...plain(p), step: q.get('step'), cell_step: px(step)};
    };
    state.patterns = (q, mk) => {
      state.asked.push(Object.fromEntries(q));
      const last = mk.minute(), rows = mk.rows(), at = k => rows[rows.length - 1 - k];
      const e = (tf, t, w, pattern, direction, price, features = {}) => ({tf, t, known_ms: t + w * MIN, pattern, direction, price, strength: 2, features});
      return {schema: 'terminan.cluster-patterns.v1', state: 'OK', symbol: 'XRPUSDT', timeframe: '1m', own: '5m', longer: ['15m'], zone_bars: 12,
        stats: [{tf: '5m', pattern: 'absorption', direction: 1, horizon_minutes: 60, events: 321, mean_bps: 0.4, ci_low_bps: -1, ci_high_bps: 2}],
        events: [e('5m', at(5).t, 5, 'absorption', 1, Number(at(5).l)), e('5m', at(5).t, 5, 'trapped', 1, Number(at(5).l)),
          e('5m', at(9).t, 5, 'exhaustion', -1, Number(at(9).h)),
          e('15m', last - 35 * MIN, 15, 'stacked_imbalance', 1, mk.mid(last) * TICK, {lo: (mk.mid(last) - 6) * TICK, hi: (mk.mid(last) - 2) * TICK})],
        dropped: 0, truncated: false, trading_authorized: false};
    };
    await setup(page, m, state);
    await page.goto('http://127.0.0.1:8765/');
    await page.waitForFunction(() => window.TerminanTerminal?.ladder().rows > 20 && window.TerminanTerminal.debug().rows >= 60);
    const chartW = await page.locator('#chart').evaluate(c => c.clientWidth);
    await dragSplit(page, -Math.round(chartW * 0.8));
    let d = await waitFor(page, x => x.columns > 20 && x.patterns?.boxes.length === 3, 'patterns drawn');
    assert.equal(d.fetchMult, 10, 'the view takes the step of the archive');
    assert.equal(d.mult % 10, 0);
    assert.ok(Number(state.asked[0].end_ms) > Number(state.asked[0].start_ms));
    const rows = await page.evaluate(() => window.TerminanPage.rows.map(r => r.t));
    const xOf = t => d.columnXs.find(c => c.t === t).x;
    const two = d.patterns.boxes.find(b => b.n === 2), zone = d.patterns.boxes.find(b => b.tf === '15m');
    assert.ok(Math.abs(two.x + two.w / 2 - xOf(rows[rows.length - 6])) < 1, 'the marker is at its candle');
    const known = xOf(m.minute() - 20 * MIN), dx = xOf(rows[1]) - xOf(rows[0]);
    assert.ok(Math.abs(zone.x - (known - dx / 2)) < 1, 'the zone starts when the pattern is known');
    const c = await page.locator('#curtain').boundingBox();
    await page.mouse.move(c.x + two.x + two.w / 2, c.y + two.y + two.h / 2);
    const tip = page.locator('#curtain-tip');
    await tip.waitFor({state: 'visible'});
    assert.match(await tip.innerText(), /Поглощение[\s\S]*321 случаев, от нуля не отличается[\s\S]*Ловушка/);
    if (process.env.PATTERN_SHOT) await page.screenshot({path: process.env.PATTERN_SHOT});
    await menu(page);
    await page.uncheck('#curtain-patterns');
    d = await waitFor(page, x => x.patterns.boxes.length === 1, 'only the zone is left');
    await page.uncheck('#curtain-zones');
    d = await waitFor(page, x => x.patterns.boxes.length === 0, 'nothing drawn');
    assert.equal(d.settings.patterns, false);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('cluster curtain: open, align, tie, live filling, new candle, close, persistence', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  try {
    const context = await browser.newContext({viewport: {width: 1700, height: 1150}, deviceScaleFactor: 2});
    const page = await context.newPage();
    const errors = []; page.on('pageerror', e => errors.push(e.message));
    const m = market(), state = {};
    await setup(page, m, state);
    await page.goto('http://127.0.0.1:8765/');
    await page.waitForFunction(() => window.TerminanTerminal?.ladder().rows > 20 && window.TerminanTerminal.debug().rows >= 60);
    let d = await waitFor(page, x => x.frames > 0, 'first frame');
    assert.equal(d.open, false); assert.ok(d.width <= 0.5);
    assert.equal(state.footprints, 0, 'a closed curtain reads nothing');

    // Dragging the line next to the ladder to the left opens the curtain.
    const chartW = await page.locator('#chart').evaluate(c => c.clientWidth);
    await dragSplit(page, -Math.round(chartW * 0.5));
    d = await waitFor(page, x => x.open && x.columns > 20 && x.cells.length > 5, 'opened with data');
    assert.ok(d.width > chartW * 0.35, 'width follows the drag: ' + d.width);
    assert.ok(state.footprints > 0);

    // Columns sit exactly at their candles' x (the chart's own formula).
    const pw = chartW - 70, dx = pw / 60;
    const rows = await page.evaluate(() => window.TerminanPage.rows.map(r => r.t));
    assert.equal(d.columnXs.length, 60);
    d.columnXs.forEach((c, k) => { assert.equal(c.t, rows[k]); assert.ok(Math.abs(c.x - (k + 0.5) * dx) < 1e-6, 'column ' + k); });
    assert.ok(Math.abs(d.liveX - 59.5 * dx) < 1e-6, 'the live column is the last candle');

    // Live candle: only trades of the current minute (the earlier ones are in the stored footprint), each once.
    const minute = m.minute();
    const expectVol = () => m.trades().filter(t => t.t >= minute).reduce((a, t) => a + Number(t.v), 0);
    d = await waitFor(page, x => x.live && Math.abs(x.live.vol - expectVol()) < 1e-6, 'live volume = trades of this minute');

    // Tie the ladder to the chart: a curtain row and the ladder row of the same price share y (±1 px).
    await menu(page);
    await page.click('#curtain-tie');
    d = await waitFor(page, x => x.tie && x.cells.length > 5, 'tied');
    await page.waitForTimeout(400);
    d = await curtain(page);
    const ladderRows = await page.locator('#bookrows .ladder-row:not([hidden])').evaluateAll(es => es.map(e => {
      const r = e.getBoundingClientRect(); return {price: e.dataset.price, y: r.top + r.height / 2}; }));
    const byPrice = new Map(ladderRows.map(r => [r.price, r.y]));
    const matched = d.cells.filter(c => byPrice.has(c.price));
    assert.ok(matched.length >= 5, 'cells on ladder rows: ' + matched.length);
    for (const c of matched) assert.ok(Math.abs(c.y - byPrice.get(c.price)) <= 1, `price ${c.price}: curtain ${c.y} vs ladder ${byPrice.get(c.price)}`);
    assert.ok(d.cells.every(c => Math.abs(c.bottom - c.top - 18) < 0.01), 'one level = one ladder row');
    // Price zoom on the chart's price axis changes the ladder step, and the rows stay aligned.
    const cb = await page.locator('#chart').boundingBox();
    await page.mouse.move(cb.x + cb.width - 30, cb.y + cb.height / 2);
    await page.mouse.wheel(0, 120);
    await page.waitForFunction(() => window.TerminanTerminal.ladder().agg === 2);
    await page.waitForTimeout(300);
    d = await curtain(page);
    const rows2 = new Map((await page.locator('#bookrows .ladder-row:not([hidden])').evaluateAll(es => es.map(e => {
      const r = e.getBoundingClientRect(); return [e.dataset.price, r.top + r.height / 2]; }))));
    const matched2 = d.cells.filter(c => rows2.has(c.price));
    assert.ok(matched2.length >= 3 && d.mult % 2 === 0, 'x2 cells: ' + matched2.length + ' mult ' + d.mult);
    for (const c of matched2) assert.ok(Math.abs(c.y - rows2.get(c.price)) <= 1, `x2 price ${c.price}`);
    await page.mouse.wheel(0, -120);
    await page.waitForFunction(() => window.TerminanTerminal.ladder().agg === 1);

    // Zoom the chart in (wheel over the candles): wide columns carry their numbers.
    await page.mouse.move(cb.x + cb.width * 0.3, cb.y + cb.height / 2);
    for (let k = 0; k < 12; k++) { await page.mouse.wheel(0, -100); await page.waitForTimeout(30); }
    d = await waitFor(page, x => x.text === true && x.columnXs.length < 30, 'zoomed in: text in the cells');
    await menu(page);
    await page.check('#curtain-walls');
    if (process.env.CURTAIN_SHOT) {
      await page.waitForTimeout(500);
      await page.locator('main.term').screenshot({path: process.env.CURTAIN_SHOT, clip: undefined});
    }

    // A new trade grows the last column and moves its POC there.
    await page.waitForTimeout(2600);   // the tape runs a little behind: let the last trades land
    const before = (await curtain(page)).live;
    const bigPrice = px(m.mid(minute) + 3);
    m.extra.push({id: 'big-1', t: m.now() - 4000, side: 'Buy', p: bigPrice, v: '480000'});
    const frames = process.env.CURTAIN_FRAMES;
    if (frames) fs.mkdirSync(frames, {recursive: true});
    d = await waitFor(page, x => x.live && x.live.vol >= before.vol + 480000 - 1e-6, 'big trade counted');
    if (frames) {
      const clip = await page.locator('#chartwrap').boundingBox();
      for (const [k, wait] of [[0, 0], [1, 90], [2, 160], [3, 600]]) {
        if (wait) await page.waitForTimeout(wait);
        await page.screenshot({path: path.join(frames, `fill-${k}.png`), clip: {x: clip.x + clip.width * 0.55, y: clip.y, width: clip.width * 0.45, height: clip.height}});
      }
    }
    assert.ok(d.live.vol - before.vol < 480000 + 9900, 'counted exactly once');
    d = await waitFor(page, x => x.livePoc === bigPrice, 'POC moved to the big trade');
    await page.waitForTimeout(2500);   // two more polls with the same trade: still once
    d = await curtain(page);
    assert.ok(d.live.vol - before.vol < 480000 + 9900, 'still once after more polls');

    // The candle closes: a new column appears at the right edge.
    const oldT = d.live.t;
    m.shift += (m.minute() + MIN + 6000) - m.now();
    m.extra.push({id: 'next-1', t: m.minute() + 500, side: 'Sell', p: px(m.mid(m.minute())), v: '7000'});
    d = await waitFor(page, x => x.live && x.live.t === oldT + MIN && x.live.vol >= 7000, 'new live column', 150);
    // It starts from the tape; the chart's own answer brings the same candle.
    await page.waitForFunction(t => window.TerminanPage.rows.at(-1).t === t, oldT + MIN);
    assert.ok(Math.abs(d.liveX - d.columnXs[d.columnXs.length - 1].x) < 1e-6, 'the new column is the last candle');
    assert.ok(d.live.vol >= 7000);

    // Mode, then a double click closes the curtain.
    await page.click('#curtain-modes button[data-mode="delta"]');
    await page.locator('#curtain-split').dblclick();
    d = await waitFor(page, x => !x.open && x.width <= 0.5, 'closed');

    // Settings survive a reload.
    await page.reload();
    await page.waitForFunction(() => window.TerminanTerminal?.ladder().rows > 20);
    d = await waitFor(page, x => x.frames > 0, 'after reload');
    assert.deepEqual([d.open, d.settings.tie, d.settings.mode], [false, true, 'delta']);
    assert.equal(await page.locator('#curtain-tie').getAttribute('aria-pressed'), 'true');
    await page.locator('#curtain-split').dblclick();
    d = await waitFor(page, x => x.open && x.width > chartW * 0.35, 'reopened to the saved width');
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

test('cluster curtain: 60 columns x 80 levels within the frame budget', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  try {
    const context = await browser.newContext({viewport: {width: 3000, height: 2000}, deviceScaleFactor: 1});
    const page = await context.newPage();
    const errors = []; page.on('pageerror', e => errors.push(e.message));
    await page.addInitScript(() => localStorage.setItem('terminan.curtain.v2.XRPUSDT', JSON.stringify({open: true, tie: false, frac: 1, mode: 'volume'})));
    const m = market({levels: 80});
    await setup(page, m);
    await page.goto('http://127.0.0.1:8765/');
    let d = await waitFor(page, x => x.open && x.columns >= 59 && x.text && x.live && x.live.vol > 0, 'all columns with text, live trades', 150);
    assert.equal(d.columnXs.length, 60);
    const levels = (await curtain(page)).cells.length;
    const fmt = x => `n ${x.n} mean ${x.mean.toFixed(2)} p95 ${x.p95.toFixed(2)} max ${x.max.toFixed(2)} ms`;
    // View changes: every closed column is drawn again (modes never drawn before, then back).
    await page.evaluate(() => window.TerminanTerminal.curtainResetStats());
    for (const mode of ['delta', 'bidask', 'imbalance', 'volume', 'delta', 'volume']) {
      await page.click(`#curtain-modes button[data-mode="${mode}"]`);
      await page.waitForTimeout(250);
    }
    const r = await curtain(page);
    // Steady state: trades stream in, the live column grows and flashes, walls are drawn.
    await menu(page);
    await page.check('#curtain-walls');
    await page.waitForTimeout(300);
    await page.evaluate(() => window.TerminanTerminal.curtainResetStats());
    for (let k = 0; k < 30; k++) {
      m.extra.push({id: 'p' + k, t: m.now() - 50 + k, side: k % 2 ? 'Buy' : 'Sell', p: px(m.mid(m.minute()) + (k % 7) - 3), v: String(1000 + k * 10)});
      await page.waitForTimeout(150);
    }
    await page.waitForTimeout(600);
    d = await curtain(page);
    console.log(`curtain 60x80 (${levels} live levels, ${d.columnXs.length} columns, text ${d.text}): `
      + `steady frames ${fmt(d.steady)}; rebuild frames ${fmt(r.rebuild)}`);
    assert.ok(r.rebuild.n >= 6, 'each mode switch redraws the closed columns');
    assert.ok(d.steady.n >= 20, 'live frames: ' + d.steady.n);
    assert.ok(d.steady.p95 <= 8, 'steady p95 ' + d.steady.p95);
    assert.ok(r.rebuild.max <= 30, 'rebuild frame ' + r.rebuild.max);
    assert.ok(d.live.vol > 0);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

test('the running cluster stands beside the tape: trades fly into it, a finished minute moves to its place', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  try {
    const page = await browser.newPage({viewport: {width: 1700, height: 1150}});
    const errors = []; page.on('pageerror', e => errors.push(e.message));
    await page.addInitScript(() => localStorage.setItem('terminan.curtain.v2.XRPUSDT', '{}'));   // as on the first visit
    const m = market();
    await setup(page, m);
    await page.goto('http://127.0.0.1:8765/');
    let d = await waitFor(page, x => x.lane > 0 && x.live && x.live.vol > 0 && x.columns > 5, 'the lane is filling');
    const gap = await page.evaluate(() => document.querySelector('.ladder-tape').getBoundingClientRect().left - document.querySelector('#chart').getBoundingClientRect().right);
    assert.ok(gap >= -1 && gap <= 2, 'the cluster touches the tape: ' + gap);
    assert.match(await page.locator('#minute-head').innerText(), /^\d\d:\d\d\s*ещё \d+ с$/);
    // The market's clock stands still: move it, so that new trades reach the tape while the page is watching.
    for (let i = 0; i < 10 && !await page.evaluate(() => window.TerminanTerminal.ladder().flown > 0); i++) { m.shift += 1300; await page.waitForTimeout(700); }
    assert.ok(await page.evaluate(() => window.TerminanTerminal.ladder().flown > 0), 'new trades fly into the cluster');

    // A trade is counted once, on the row where the tape and the book show its price.
    await page.waitForTimeout(2600);
    const before = (await curtain(page)).live.vol, minute = m.minute(), price = px(m.mid(minute) + 2);
    m.extra.push({id: 'big', t: m.now() - 1000, side: 'Buy', p: price, v: '900000'});
    m.shift += 4000;
    d = await waitFor(page, x => x.livePoc === price && x.live.vol - before >= 900000, 'the trade has landed');     // the row may have been the busiest before it
    assert.ok(d.live.vol - before >= 900000 && d.live.vol - before < 900000 + 5 * 3300, 'counted once: ' + (d.live.vol - before));
    const row = await page.locator(`#bookrows .ladder-row[data-price="${price}"]`).boundingBox(), cell = d.cells.find(c => c.price === price);
    assert.ok(Math.abs(row.y + row.height / 2 - cell.y) <= 1, 'one price, one row');
    await page.locator('#minute-sum').filter({hasText: 'Покупают активнее'}).waitFor({timeout: 5000});   // the words follow the cluster on the next frame

    // The minute ends: its cluster leaves the lane, the next one starts from the tape.
    // Watched on every frame: the movement is shorter than a slow computer needs to ask from outside.
    const moving = page.waitForFunction(t => window.TerminanTerminal.curtain()?.closing === t, minute, {polling: 'raf', timeout: 15000});
    m.shift += m.minute() + MIN + 6000 - m.now();
    await moving;
    d = await waitFor(page, x => !x.closing && x.live && x.live.t === minute + MIN && x.live.vol > 0, 'the next minute is filling');
    assert.ok(d.columnXs.at(-2).t === minute && d.columnXs.at(-2).x < d.liveX, 'the finished cluster is the nearest one');
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
