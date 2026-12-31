// Run: node --test tests/browser/test_dom_ladder.cjs (needs playwright-core and CHROME_PATH).
// The scalper DOM ladder on synthetic data: asks above bids with the right
// colours, the instrument tick, densities, tape circles, x4 aggregation, a
// click with the selected lot (simulation), Shift+click market, wheel scroll
// that does not jump, auto-centre (button and Space), eaten/pulled flashes,
// settings per symbol, and 300 rows at 10 updates per second.
// DOM_LADDER_SHOT=<file.png> saves a screenshot of the ladder (deviceScaleFactor 2).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {chromium} = require('playwright-core');
const {ROOT, serveStatic} = require('./terminal_helpers.js');

const TICK = 0.0001, MID = 21450;           // prices in ticks: 2.1450
const px = u => (u * TICK).toFixed(4);
// A deterministic XRP-like book: 50 levels a side, ~5K-40K each, two densities.
function syntheticBook(t, {shift = 0, levelsPerSide = 50, dropDensities = false} = {}) {
  let seed = 11; const rnd = () => (seed = (seed * 48271) % 2147483647) / 2147483647;
  const bids = [], asks = [];
  for (let i = 0; i < levelsPerSide; i++) {
    const vb = Math.round(5000 + rnd() * 35000), va = Math.round(5000 + rnd() * 35000);
    bids.push([px(MID - 1 - i + shift), String(vb)]);
    asks.push([px(MID + 1 + i + shift), String(va)]);
  }
  if (!dropDensities) {
    asks[8][1] = '612000';    // 2.1459: ask density
    bids[6][1] = '455000';    // 2.1443: bid density
  } else {
    asks.splice(8, 1); bids.splice(6, 1);
  }
  // Scrambled input order: the ladder must sort it itself.
  return {t, bids: [...bids.slice(25), ...bids.slice(0, 25)].reverse(), asks: [...asks.slice(10), ...asks.slice(0, 10)]};
}
function syntheticTrades(now) {
  const out = [];
  let seed = 5; const rnd = () => (seed = (seed * 48271) % 2147483647) / 2147483647;
  for (let i = 0; i < 46; i++) {
    const buy = rnd() > 0.45, ago = 2000 + Math.floor(rnd() * 52000);
    const level = buy ? MID + 1 + Math.floor(rnd() * 3) : MID - 1 - Math.floor(rnd() * 3);
    out.push({id: 'tr' + i, t: now - ago, side: buy ? 'Buy' : 'Sell', p: px(level), v: String(Math.round(300 + rnd() * 6000))});
  }
  out.push({id: 'big-buy', t: now - 1500, side: 'Buy', p: px(MID + 5), v: '36000'});
  out.push({id: 'mid-sell', t: now - 20000, side: 'Sell', p: px(MID - 6), v: '15000'});
  out.push({id: 'last', t: now - 400, side: 'Sell', p: px(MID - 1), v: '3600'});
  return out.sort((a, b) => a.t - b.t);
}

async function setup(page, state) {
  state.posts = [];
  // The step chosen by hand: the automatic one has its own test in tests/js/minute_flow.test.mjs.
  await page.addInitScript(() => { const k = 'terminan.dom.v1.XRPUSDT'; if (!localStorage.getItem(k)) localStorage.setItem(k, JSON.stringify({agg: 1, autoStep: false})); });
  await page.route('http://127.0.0.1:8765/**', async route => {
    const req = route.request(), url = new URL(req.url());
    if (url.pathname.startsWith('/static/')) return serveStatic(route, url);
    if (url.pathname === '/') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8')});
    if (url.pathname === '/api/instruments') return route.fulfill({headers: {'X-Terminan-Data-Status': 'grid.market.v1'}, json: ['XRPUSDT']});
    if (url.pathname === '/api/observations') {
      const now = Date.now(), o = state.observation(now);
      return route.fulfill({json: {state: 'OBSERVED', symbol: 'XRPUSDT', book: o.book, trades: o.trades, book_age_ms: 300,
        trades_age_ms: o.trades.length ? now - o.trades[o.trades.length - 1].t : null, coverage: 'CONTINUOUS',
        capture: {covered_until_ms: now}, depth: 200, tick_size: '0.0001', execution_authority: false}});
    }
    if (url.pathname === '/api/paper/overview')
      return route.fulfill({json: {schema: 'grid.paper.v1', simulation: true, configured: true, symbol: 'XRPUSDT', orders: state.orders || [],
        fills: [], matching: {through_ms: Date.now(), state: 'OK', reason: null}, position: null, trades: []}});
    if (url.pathname === '/api/paper/orders' && req.method() === 'POST') {
      const body = JSON.parse(req.postData());
      state.posts.push(body);
      const order = {id: state.posts.length, symbol: body.symbol, side: body.side, type: body.type, qty: body.qty, price: body.price ?? null,
        role: 'entry', status: 'WORKING', simulation: true};
      return route.fulfill({json: {schema: 'grid.paper.v1', simulation: true, accepted: true, idempotent: false, order}});
    }
    if (url.pathname === '/api/candles') {
      const now = Math.floor(Date.now() / 60000) * 60000;
      return route.fulfill({headers: {'X-Terminan-Data-Status': 'grid.market.v1'},
        json: Array.from({length: 120}, (_, i) => ({t: now - (119 - i) * 60000, o: '2.1300', h: '2.1500', l: '2.1290', c: '2.1450', v: '1000', complete: i < 119}))});
    }
    if (url.pathname === '/api/status') return route.fulfill({json: {}});
    if (url.pathname === '/api/logs') return route.fulfill({json: {state: 'SOURCE_ADAPTER_NOT_CONNECTED'}});
    return route.fulfill({headers: {'X-Terminan-Data-Status': 'grid.market.v1'}, json: []});
  });
}

const ladder = page => page.evaluate(() => window.TerminanTerminal.ladder());
async function waitLadder(page, check, label) {
  for (let i = 0; i < 80; i++) { const d = await ladder(page); if (check(d)) return d; await page.waitForTimeout(100); }
  assert.fail('ladder never reached: ' + label + ' ' + JSON.stringify(await ladder(page)));
}
const rowsOf = page => page.locator('#bookrows .ladder-row:not([hidden])').evaluateAll(rows => rows.map(r => ({
  price: r.dataset.price, cls: r.className, vol: r.querySelector('.bid b,.ask b').textContent,
  bg: getComputedStyle(r.querySelector('.px')).backgroundColor, em: r.querySelector('em').textContent})));

test('DOM ladder: layout, colours, tick, densities, tape, aggregation, clicks, centring, flashes', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  try {
    const context = await browser.newContext({viewport: {width: 1500, height: 1250}, deviceScaleFactor: 2});
    const page = await context.newPage();
    const errors = []; page.on('pageerror', e => errors.push(e.message));
    const state = {observation: now => ({book: syntheticBook(now - 300), trades: syntheticTrades(now)})};
    await setup(page, state);
    await page.goto('http://127.0.0.1:8765/');
    let d = await waitLadder(page, x => x.symbol === 'XRPUSDT' && x.rows > 20 && x.circles > 5, 'first render');

    // Tick from the instrument, not guessed; spread and best prices.
    assert.equal(d.tickKnown, true);
    assert.equal(d.tick, 0.0001);
    assert.deepEqual([d.bestBid, d.bestAsk], ['2.1449', '2.1451']);
    const rows = await rowsOf(page);
    const prices = rows.map(r => Number(r.price));
    assert.deepEqual(prices, [...prices].sort((a, b) => b - a), 'rising prices at the top');
    for (let i = 1; i < prices.length; i++) assert.equal(Math.round((prices[i - 1] - prices[i]) / TICK), 1, 'one continuous step');
    const lastAsk = rows.map(r => r.cls.includes('ask-zone')).lastIndexOf(true), firstBid = rows.findIndex(r => r.cls.includes('bid-zone'));
    assert.ok(lastAsk >= 0 && firstBid > lastAsk, 'all asks above all bids');
    const spread = rows.find(r => r.price === '2.1450');
    assert.match(spread.cls, /spread-zone/);
    const bestAsk = rows.find(r => r.price === '2.1451'), bestBid = rows.find(r => r.price === '2.1449');
    assert.match(bestAsk.cls, /best-ask/); assert.match(bestBid.cls, /best-bid/);
    assert.equal(bestAsk.bg, 'rgb(176, 38, 62)'); assert.equal(bestBid.bg, 'rgb(23, 136, 90)');
    assert.equal(rows.find(r => r.price === '2.1455').bg, 'rgb(51, 19, 28)', 'asks on dark red');
    assert.equal(rows.find(r => r.price === '2.1445').bg, 'rgb(14, 44, 34)', 'bids on dark green');
    // Volumes abbreviated with a comma.
    for (const r of rows.filter(r => r.vol)) assert.match(r.vol, /^\d+(,\d)?K?$|^\d+(,\d)?M$/);

    // Densities: framed, labelled with the multiple of the median.
    assert.deepEqual(d.densities.sort(), ['2.1443', '2.1459']);
    const dAsk = rows.find(r => r.price === '2.1459');
    assert.match(dAsk.cls, /density/); assert.equal(dAsk.vol, '612K'); assert.match(dAsk.em, /^×\d+$/);
    assert.match(await page.locator('#bookrows .ladder-row[data-price="2.1459"] .ask').evaluate(e => getComputedStyle(e).boxShadow), /255, 210, 74/);

    // Tape: green buys, red sells, size by volume, on the time axis (newest on the right).
    // The tape runs a little behind the book: wait until the newest trades have been played out.
    await page.waitForFunction(() => [...document.querySelectorAll('.tape-dot:not([hidden])')].some(e => e.textContent === '36K'));
    const dots = await page.locator('#bookrows .tape-dot:not([hidden])').evaluateAll(es => es.map(e => {
      const r = e.getBoundingClientRect(); return {cls: e.className, text: e.textContent, w: r.width, x: r.left, bg: getComputedStyle(e).backgroundColor};
    }));
    const big = dots.find(x => x.text === '36K'), sell = dots.find(x => x.text === '15K');
    assert.ok(big && sell, JSON.stringify(dots.map(x => x.text)));
    assert.match(big.cls, /buy/); assert.match(sell.cls, /sell/);
    assert.match(big.bg, /^rgba\(29, 156, 109/); assert.match(sell.bg, /^rgba\(194, 58, 85/);
    assert.ok(big.w > sell.w, 'bigger volume, bigger circle');
    assert.ok(big.x > sell.x, 'newer trade further right');
    assert.ok(Math.min(...dots.map(x => x.w)) < big.w);
    // A label that does not fit its circle is left out (the tooltip keeps the volume).
    assert.ok(dots.some(x => x.text === '') && dots.every(x => x.text === '' || x.w >= x.text.length * 5.2 + 3));
    // Minimum tape volume filter (settings), then back.
    await page.locator('#ladder-settings summary').click();
    await page.locator('#dom-tapemin').fill('10000'); await page.locator('#dom-tapemin').dispatchEvent('change');
    const allCircles = d.circles;
    await waitLadder(page, x => x.settings.tapeMin === 10000 && x.circles >= 2 && x.circles < allCircles, 'tape filter');
    for (const title of await page.locator('#bookrows .tape-dot:not([hidden])').evaluateAll(es => es.map(e => e.title)))
      assert.ok(Number(title.split(' ')[1]) >= 10000, 'filtered tape keeps only >= 10K: ' + title);
    await page.locator('#dom-tapemin').fill('0'); await page.locator('#dom-tapemin').dispatchEvent('change');
    await page.locator('#ladder-settings summary').click();

    if (process.env.DOM_LADDER_SHOT) await page.locator('#dompane').screenshot({path: process.env.DOM_LADDER_SHOT});

    // x4: buckets of 4 ticks, volumes summed, asks rounded up, bids down; the spread is not crossed.
    await page.locator('#ladder-scale button[data-agg="4"]').click();
    d = await waitLadder(page, x => x.agg === 4, 'x4');
    const book = syntheticBook(0);
    const sum = (side, mode) => { const m = new Map(); for (const [p, q] of book[side]) { const u = Math.round(Number(p) / TICK), b = (mode === 'ceil' ? Math.ceil(u / 4) : Math.floor(u / 4)) * 4; m.set(px(b), (m.get(px(b)) || 0) + Number(q)); } return m; };
    const askSum = sum('asks', 'ceil'), bidSum = sum('bids', 'floor');
    assert.deepEqual([d.bestBid, d.bestAsk], ['2.1448', '2.1452']);
    const agg = await rowsOf(page);
    for (const r of agg) {
      assert.equal(Math.round(Number(r.price) / TICK) % 4, 0, r.price);
      const want = askSum.get(r.price) ?? bidSum.get(r.price);
      if (want != null && r.vol) assert.equal(r.vol, (want / 1000).toFixed(1).replace(/\.0$/, '').replace('.', ',') + 'K', r.price);
    }
    assert.equal(await page.locator('#ladder-scale button[data-agg="4"]').getAttribute('aria-pressed'), 'true');
    // Hotkeys change the step; settings persist per symbol.
    await page.locator('body').click({position: {x: 5, y: 5}});
    await page.keyboard.press('-');
    await waitLadder(page, x => x.agg === 2, 'minus');
    await page.keyboard.press('-');
    await waitLadder(page, x => x.agg === 1, 'minus again');
    assert.equal(JSON.parse(await page.evaluate(() => localStorage.getItem('terminan.dom.v1.XRPUSDT'))).agg, 1);

    // Lot buttons set the size of a simulated limit order placed by a click.
    await page.locator('#ladder-lots button[data-lot="0.5"]').click();
    assert.equal(await page.locator('#qty').inputValue(), '0.5');
    assert.equal(await page.locator('#ladder-lots button[data-lot="0.5"]').getAttribute('aria-pressed'), 'true');
    await page.locator('#bookrows .ladder-row[data-price="2.1446"] .bid').click();
    await page.locator('#ticket-msg').filter({hasText: 'СИМУЛЯЦИЯ'}).waitFor({timeout: 4000});
    assert.deepEqual({...state.posts[0], client_id: undefined}, {client_id: undefined, symbol: 'XRPUSDT', side: 'buy', type: 'limit', qty: '0.5', price: '2.1446'});
    // A click on the ask side sells; Shift+click is a simulated market order.
    await page.locator('#bookrows .ladder-row[data-price="2.1453"] .px').click();
    for (let i = 0; i < 40 && state.posts.length < 2; i++) await page.waitForTimeout(50);
    assert.deepEqual([state.posts[1].side, state.posts[1].type, state.posts[1].price], ['sell', 'limit', '2.1453']);
    await page.locator('#bookrows .ladder-row[data-price="2.1453"] .ask').click({modifiers: ['Shift']});
    for (let i = 0; i < 40 && state.posts.length < 3; i++) await page.waitForTimeout(50);
    assert.deepEqual([state.posts[2].side, state.posts[2].type, 'price' in state.posts[2], state.posts[2].qty], ['sell', 'market', false, '0.5']);
    // Settings are per symbol and survive a reload.
    assert.equal(JSON.parse(await page.evaluate(() => localStorage.getItem('terminan.dom.v1.XRPUSDT'))).lot, '0.5');

    // A resize of the ladder (the ticket message wraps, a panel opens) adds or removes rows
    // at the bottom; the prices under the mouse do not shift.
    const sized = await ladder(page);
    for (const dh of [-37, -18, 19]) {
      await page.evaluate(dh => { const b = document.getElementById('bookrows'), h = b.clientHeight; b.style.flex = 'none'; b.style.height = (h + dh) + 'px'; }, dh);
      const now = await waitLadder(page, x => x.rows !== sized.rows || dh === 19, 'resized ' + dh);
      assert.equal(now.top, sized.top, 'top price kept after a resize of ' + dh + ' px: ' + JSON.stringify([sized.rows, now.rows, sized.bestBid, now.bestBid]));
    }
    await page.evaluate(() => { const b = document.getElementById('bookrows'); b.style.flex = ''; b.style.height = ''; });
    await waitLadder(page, x => x.rows === sized.rows, 'size restored');

    // Wheel scroll: the ladder moves and then stays put while the market moves.
    const before = await ladder(page);
    await page.locator('#bookrows').hover();
    await page.mouse.wheel(0, -300);
    d = await waitLadder(page, x => !x.auto && Number(x.top) > Number(before.top), 'wheel up');
    assert.equal(await page.locator('#ladder-center').getAttribute('aria-pressed'), 'false');
    const scrolled = d.top;
    state.observation = now => ({book: syntheticBook(now - 300, {shift: 30}), trades: syntheticTrades(now)});
    await page.evaluate(() => refreshObservations());
    d = await waitLadder(page, x => x.bestBid === '2.1479', 'market moved');
    assert.equal(d.top, scrolled, 'no jump while scrolled');
    // Space: auto-centre on the spread again.
    await page.locator('body').click({position: {x: 5, y: 5}});
    await page.keyboard.press('Space');
    d = await waitLadder(page, x => x.auto && x.top !== scrolled, 'auto-centre');
    const centred = await rowsOf(page);
    const ia = centred.findIndex(r => r.price === '2.1481'), ib = centred.findIndex(r => r.price === '2.1479');
    assert.ok(Math.abs((ia + ib) / 2 - centred.length / 2) <= 2, `spread in the middle: ${ia}/${ib} of ${centred.length}`);
    // The button does the same.
    await page.locator('#bookrows').hover();
    await page.mouse.wheel(0, 500);
    await waitLadder(page, x => !x.auto, 'wheel down');
    await page.locator('#ladder-center').click();
    await waitLadder(page, x => x.auto, 'button');

    // Densities that vanish: the ask one eaten by buys at its price, the bid one pulled.
    await waitLadder(page, x => x.flashes.length === 0, 'the flashes of the market move end');
    const t1 = Date.now();
    state.observation = now => ({book: syntheticBook(t1 + 1000, {shift: 30, dropDensities: true}),
      trades: [...syntheticTrades(now), {id: 'eat', t: t1 + 500, side: 'Buy', p: px(MID + 9 + 30), v: '610000'}]});
    await page.evaluate(() => refreshObservations());
    d = await waitLadder(page, x => x.flashes.length >= 2, 'flashes');
    const kinds = Object.fromEntries(d.flashes.map(f => [f.price, f.kind]));
    assert.deepEqual(kinds, {'2.1489': 'eaten', '2.1473': 'pulled'});
    await page.locator('#bookrows .ladder-row.flash-eaten[data-price="2.1489"]').waitFor({timeout: 2000});
    await page.locator('#bookrows .ladder-row.flash-pulled[data-price="2.1473"]').waitFor({timeout: 2000});
    await waitLadder(page, x => x.flashes.length === 0, 'flashes end');

    // After a reload the symbol's settings come back.
    await page.reload();
    await waitLadder(page, x => x.symbol === 'XRPUSDT' && x.rows > 0, 'reload');
    assert.equal(await page.locator('#qty').inputValue(), '0.5');
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

test('DOM ladder: 300 rows at 10 updates per second keep frames short', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  try {
    const page = await browser.newPage({viewport: {width: 1500, height: 1000}});
    const errors = []; page.on('pageerror', e => errors.push(e.message));
    const state = {observation: now => ({book: syntheticBook(now - 300, {levelsPerSide: 150}), trades: syntheticTrades(now)})};
    await setup(page, state);
    await page.goto('http://127.0.0.1:8765/');
    await waitLadder(page, x => x.symbol === 'XRPUSDT' && x.rows > 10, 'first render');
    // A tall ladder: 310 rows.
    await page.evaluate(() => { const b = document.getElementById('bookrows'); b.style.flex = 'none'; b.style.height = 310 * 18 + 'px'; b.style.maxHeight = 'none'; });
    await waitLadder(page, x => x.rows >= 300, '300 rows');
    const result = await page.evaluate(async () => {
      const T = window.TerminanTerminal, before = T.ladder();
      const frames = [];
      let last = performance.now(), running = true;
      const tick = ts => { frames.push(ts - last); last = ts; if (running) requestAnimationFrame(tick); };
      requestAnimationFrame(tick);
      let seed = 3; const rnd = () => (seed = (seed * 48271) % 2147483647) / 2147483647;
      const mid = 21450, px = u => (u * 0.0001).toFixed(4);
      for (let k = 0; k < 30; k++) {        // 3 s at 10 updates per second
        const now = Date.now(), bids = [], asks = [];
        for (let i = 0; i < 150; i++) { bids.push([px(mid - 1 - i), String(Math.round(1000 + rnd() * 40000))]); asks.push([px(mid + 1 + i), String(Math.round(1000 + rnd() * 40000))]); }
        const trades = Array.from({length: 20}, (_, i) => ({id: 'p' + k + '-' + i, t: now - i * 50, side: rnd() > 0.5 ? 'Buy' : 'Sell', p: px(mid + (rnd() > 0.5 ? 1 : -1)), v: String(Math.round(100 + rnd() * 9000))}));
        T.observations('XRPUSDT', {trades, tick_size: '0.0001', trades_age_ms: 0}, {t: now, bids, asks}, 200);
        await new Promise(r => setTimeout(r, 100));
      }
      running = false;
      const after = T.ladder();
      frames.sort((a, b) => a - b);
      return {renders: after.renders - before.renders, mean: after.renderMsMean, max: after.renderMsMax, rows: after.rows,
        frames: frames.length, p95: frames[Math.floor(frames.length * 0.95)], worst: frames[frames.length - 1]};
    });
    console.log('DOM ladder performance', JSON.stringify(result));
    assert.ok(result.rows >= 300);
    assert.ok(result.renders >= 25, 'every update rendered (coalesced at most once per frame)');
    assert.ok(result.frames >= 60, 'the page kept producing frames');
    assert.ok(result.mean < 16, 'mean render under one 60 fps frame: ' + result.mean);
    assert.ok(result.p95 < 50, 'frame interval p95 under 50 ms: ' + result.p95);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});
