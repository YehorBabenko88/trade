// Run: node --test tests/browser/test_terminal.cjs (needs playwright-core and CHROME_PATH).
// The simulation terminal against a mocked Terminan/Grid: a click on the DOM
// ladder places a simulated limit order, TP/SL are set and dragged on the
// ladder and on the chart, fills and round trips are drawn on the chart, the
// statistics tab renders, the instrument switch reloads everything, and the
// chart pages back through history. TERM_SCREENSHOT_DIR=<dir> saves screenshots.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {chromium} = require('playwright-core');
const {ROOT, serveStatic, openTab} = require('./terminal_helpers.js');

const GRID = {'X-Terminan-Data-Status': 'grid.market.v1'};
const MIN = 60000;
const NOW = Math.floor(Date.now() / MIN) * MIN;

function candles(symbol, endMs, n) {
  const base = symbol === 'BTCUSDT' ? 100 : 200;
  return Array.from({length: n}, (_, i) => {
    const t = endMs - (n - 1 - i) * MIN, k = t / MIN;
    const o = base + 2 * Math.sin(k / 9), c = base + 2 * Math.sin((k + 1) / 9);
    return {t, o: o.toFixed(1), h: (Math.max(o, c) + 0.4).toFixed(1), l: (Math.min(o, c) - 0.4).toFixed(1), c: c.toFixed(1),
      v: '10', poc: ((o + c) / 2).toFixed(1), minutes: 1, complete: i < n - 1};
  });
}

function mockGrid() {
  const g = {orders: [], fills: [], posts: [], nextId: 1, candleRequests: [], overviewSymbols: [], statsRequests: 0};
  g.order = (body) => ({id: g.nextId++, account: 'default', client_id: body.client_id, symbol: body.symbol, side: body.side,
    type: body.type, qty: body.qty, price: body.price ?? null, tp: body.tp ?? null, sl: body.sl ?? null,
    role: body.role || 'entry', reduce_only: !!body.role, status: 'WORKING', data_state: 'OK', data_reason: null,
    placed_ms: NOW, parent_id: null, simulation: true});
  g.fill = (order, price, t) => {
    order.status = 'FILLED'; order.fill_price = price; order.filled_ms = t; order.filled_qty = order.qty;
    g.fills.unshift({id: g.fills.length + 1, order_id: order.id, account: 'default', symbol: order.symbol, side: order.side,
      qty: order.qty, price, fee: '0.0002', liquidity: 'maker', role: order.role, exchange_ts_ms: t, trade_id: 'x', basis: 'through'});
  };
  g.position = symbol => {
    let q = 0, cost = 0;
    for (const f of [...g.fills].reverse()) if (f.symbol === symbol) { const s = f.side === 'buy' ? 1 : -1; if (q === 0 || Math.sign(q) === s) cost += Number(f.price) * Number(f.qty); q += s * Number(f.qty); if (q === 0) cost = 0; }
    return q ? {qty: String(+q.toFixed(8)), avg_price: String(+(cost / Math.abs(q)).toFixed(4)), side: q > 0 ? 'long' : 'short', entry_ts_ms: NOW - 30 * MIN, fees: '0.0002'} : null;
  };
  g.trades = [{symbol: 'BTCUSDT', side: 'long', qty: '1', entry_ts_ms: NOW - 50 * MIN, entry_price: '99.2', exit_ts_ms: NOW - 40 * MIN,
    exit_price: '101', gross_pnl: '1.8', fees: '0.04', net_pnl: '1.76', session: 'europe', exit_role: 'tp'},
  {symbol: 'BTCUSDT', side: 'short', qty: '1', entry_ts_ms: NOW - 35 * MIN, entry_price: '101.5', exit_ts_ms: NOW - 32 * MIN,
    exit_price: '102.1', gross_pnl: '-0.6', fees: '0.04', net_pnl: '-0.64', session: 'europe', exit_role: 'sl'}];
  return g;
}

async function setup(page, g) {
  await page.route('http://127.0.0.1:8765/**', async route => {
    const req = route.request(), url = new URL(req.url()), sym = url.searchParams.get('symbol');
    if (url.pathname.startsWith('/static/')) return serveStatic(route, url);
    if (url.pathname === '/') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8')});
    if (url.pathname === '/api/instruments') return route.fulfill({headers: GRID, json: ['BTCUSDT', 'ETHUSDT']});
    if (url.pathname === '/api/levels') return route.fulfill({json:[{timeframe:'1h',side:'high',price:sym==='BTCUSDT'?100:200,confirmed_ms:NOW-70*MIN}]});
    if (url.pathname === '/api/lab/rule-runs') return route.fulfill({json:{runs:[]}});
    if (url.pathname === '/api/candles') {
      g.candleRequests.push(Object.fromEntries(url.searchParams));
      if(url.searchParams.get('timeframe')==='1d'){
        const day=86400000,t=Math.floor(NOW/day)*day;
        return route.fulfill({headers:GRID,json:[{t:t-day,o:100,h:110,l:99,c:102,complete:true},
          {t,o:102,h:115,l:92,c:104,complete:false}]});
      }
      const end = url.searchParams.get('end_ms');
      const endMs = end ? Math.floor(Number(end) / MIN) * MIN : NOW;
      return route.fulfill({headers: GRID, json: end && endMs < NOW - 600 * MIN ? [] : candles(sym, endMs, 300)});
    }
    if (url.pathname === '/api/observations') {
      const b = sym === 'BTCUSDT' ? 100 : 200;
      return route.fulfill({json: {book: {t: Date.now(), bids: [[String(b - 0.5), '4'], [String(b - 1), '7'], [String(b - 1.5), '2']],
        asks: [[String(b + 0.5), '3'], [String(b + 1), '5'], [String(b + 1.5), '9']]}, book_age_ms: 400, trades_age_ms: 900,
        trades: [{t: Date.now(), side: 'Buy', p: String(b), v: '1'}], coverage: 'CONTINUOUS', capture: {covered_until_ms: Date.now()}}});
    }
    if (url.pathname === '/api/history-analysis')
      return route.fulfill({json: [{symbol: 'BTCUSDT', analyzed_through: NOW, minutes: 4320, frontier: null, frontier_reason: 'live_pipeline'}]});
    if (url.pathname === '/api/paper/overview') {
      g.overviewSymbols.push(sym);
      return route.fulfill({json: {schema: 'grid.paper.v1', simulation: true, configured: true, symbol: sym,
        orders: g.orders.filter(o => o.symbol === sym), fills: g.fills.filter(f => f.symbol === sym),
        matching: {through_ms: Date.now() - 5000, state: 'OK', reason: null},
        position: g.position(sym), trades: g.trades.filter(t => t.symbol === sym)}});
    }
    if (url.pathname === '/api/paper/stats') {
      g.statsRequests++;
      return route.fulfill({json: {schema: 'grid.paper.v1', simulation: true, starting_balance: '10000', equity: '10001.12',
        summary: {trades: 2, wins: 1, losses: 1, win_rate: 0.5, profit_factor: 2.75, net_pnl: '1.12', gross_profit: '1.76',
          gross_loss: '0.64', fees: '0.08', avg_win: '1.76', avg_loss: '-0.64', expectancy: '0.56', max_drawdown: '0.64', max_drawdown_pct: 0.0000639, fills: 4},
        equity_curve: [{t: null, equity: '10000'}, {t: NOW - 40 * MIN, equity: '10001.76'}, {t: NOW - 32 * MIN, equity: '10001.12'}],
        trades: g.trades, open_positions: {}, per_symbol: {BTCUSDT: {trades: 2, wins: 1, win_rate: 0.5, net_pnl: '1.12'}},
        per_session: {europe: {trades: 2, wins: 1, win_rate: 0.5, net_pnl: '1.12'}}, fee_model: {taker_fee_rate: '0.0006'}}});
    }
    if (url.pathname === '/api/paper/strategies')
      return route.fulfill({json: {schema: 'grid.paper.v1', simulation: true, symbol: sym, runs: [{run_id: 'r1', method: 'markov', pattern: 'p1',
        direction: 'long', horizon_ms: 5 * MIN, status: 'COMPLETED', dataset_cutoff_ms: NOW, metrics: {},
        stats: {trades: 2, win_rate: 0.5, mean_net_bps: 1.5, sum_net_bps: 3, profit_factor: 2, max_drawdown_bps: 1, per_split: {oos: {trades: 2, mean_net_bps: 1.5, win_rate: 0.5}}},
        trades: [{entry_ts_ms: NOW - 80 * MIN, exit_ts_ms: NOW - 75 * MIN, split: 'oos', net_return_bps: 4, equity_after: 1},
          {entry_ts_ms: NOW - 60 * MIN, exit_ts_ms: NOW - 55 * MIN, split: 'oos', net_return_bps: -1, equity_after: 1}]}]}});
    if (url.pathname.startsWith('/api/paper/') && req.method() === 'POST') {
      const body = JSON.parse(req.postData());
      g.posts.push({path: url.pathname, body, headers: req.headers()});
      let order;
      if (url.pathname === '/api/paper/orders') { order = g.order(body); g.orders.unshift(order); }
      else {
        const id = Number(url.pathname.split('/')[4]); order = g.orders.find(o => o.id === id);
        if (url.pathname.endsWith('/cancel')) order.status = 'CANCELLED';
        else for (const k of ['price', 'tp', 'sl', 'qty']) if (k in body) order[k] = body[k];
      }
      return route.fulfill({json: {schema: 'grid.paper.v1', simulation: true, accepted: true, idempotent: false, order}});
    }
    if (url.pathname === '/api/status') return route.fulfill({json: {}});
    if (url.pathname === '/api/logs') return route.fulfill({json: {state: 'SOURCE_ADAPTER_NOT_CONNECTED'}});
    return route.fulfill({headers: GRID, json: []});
  });
}

const debug = page => page.evaluate(() => window.TerminanTerminal.debug());
async function waitDebug(page, check, label) {
  for (let i = 0; i < 80; i++) { const d = await debug(page); if (check(d)) return d; await page.waitForTimeout(100); }
  assert.fail('chart never reached: ' + label + ' ' + JSON.stringify(await debug(page)));
}

test('ladder click, TP/SL drag, chart markers, statistics, instrument switch and history scroll', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  const shots = process.env.TERM_SCREENSHOT_DIR;
  try {
    const page = await browser.newPage({viewport: {width: 1680, height: 1000}});
    const errors = []; page.on('pageerror', e => errors.push(e.message));
    // The plain candle chart with its two hours; the clusters have their own tests.
    await page.addInitScript(() => localStorage.setItem('terminan.curtain.v2.BTCUSDT', JSON.stringify({open: false})));
    const g = mockGrid();
    await setup(page, g);
    await page.goto('http://127.0.0.1:8765/');
    assert.equal(await page.locator('.sim').innerText(), 'Симуляция');
    // The ladder renders the stored book with the instrument's prices.
    const bid = page.locator('#bookrows .ladder-row[data-price="99.5"] .bid');
    await bid.waitFor({timeout: 5000});
    await page.locator('#sim-status').filter({hasText: 'сопоставлено до'}).waitFor({timeout: 5000});
    await page.locator('#symbols button[data-symbol="BTCUSDT"] .badge').filter({hasText: '3д'}).waitFor({timeout: 5000});

    // 1. Click on BID at 99.5 = simulated BUY LIMIT 99.5 with the ticket quantity.
    await page.locator('#qty').fill('2');
    await bid.click();
    await page.locator('#ticket-msg').filter({hasText: 'СИМУЛЯЦИЯ'}).waitFor({timeout: 4000});
    const place = g.posts[0];
    assert.equal(place.path, '/api/paper/orders');
    assert.deepEqual({...place.body, client_id: undefined}, {client_id: undefined, symbol: 'BTCUSDT', side: 'buy', type: 'limit', qty: '2', price: '99.5'});
    assert.match(place.body.client_id, /^term-[a-z0-9-]{8,}$/);
    assert.equal(place.headers['x-terminan-paper'], '1');
    await page.locator('#bookrows .ladder-row[data-price="99.5"] .mine.b').filter({hasText: 'LMT 2'}).waitFor({timeout: 4000});
    await page.locator('#orders-working').filter({hasText: '99.5'}).waitFor({timeout: 4000});

    // 2. The order fills (Grid side); a position appears. TP via ladder click in TP mode.
    g.fill(g.orders[0], '99.5', NOW - 30 * MIN);
    await page.locator('#position').filter({hasText: '(LONG) 2 @ 99.5'}).waitFor({timeout: 6000});
    await page.getByRole('button', {name: 'Тейк-профит', exact: true}).click();
    await page.locator('#bookrows .ladder-row[data-price="101.0"] .ask').click();
    await page.locator('#bookrows .mine.tp').waitFor({timeout: 5000});
    const tpPost = g.posts[1].body;
    assert.deepEqual([tpPost.side, tpPost.type, tpPost.qty, tpPost.price, tpPost.role], ["sell", "limit", "2", "101.0", "tp"]);
    // SL in SL mode on the bid side.
    await page.getByRole('button', {name: 'Стоп-лосс', exact: true}).click();
    await page.locator('#bookrows .ladder-row[data-price="98.5"] .bid').click();
    await page.locator('#bookrows .mine.sl').waitFor({timeout: 5000});
    assert.deepEqual([g.posts[2].body.type, g.posts[2].body.role, g.posts[2].body.price], ['stop', 'sl', '98.5']);
    const tpId = g.orders.find(o => o.role === 'tp').id, slId = g.orders.find(o => o.role === 'sl').id;

    // 3. Drag the TP tag on the ladder from 101 to 101.5 -> modify price.
    const tag = page.locator('#bookrows .mine.tp');
    const target = page.locator('#bookrows .ladder-row[data-price="101.5"] .px');
    const a = await tag.boundingBox(), b = await target.boundingBox();
    await page.mouse.move(a.x + a.width / 2, a.y + a.height / 2); await page.mouse.down();
    await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2, {steps: 5}); await page.mouse.up();
    await page.locator('#bookrows .ladder-row[data-price="101.5"] .mine.tp').waitFor({timeout: 5000});
    const modify = g.posts.find(p => p.path === `/api/paper/orders/${tpId}/modify`);
    assert.equal(modify.body.price, '101.5');

    // 4. Chart: fills and round trips are drawn; drag the SL line on the chart.
    let d = await waitDebug(page, x => x.drawn && x.drawn.fills >= 1 && x.drawn.trips >= 2 && x.lines.length >= 2, 'markers');
    assert.ok(d.drawn.candles > 50);
    const sl = d.lines.find(l => l.id === slId);
    await page.mouse.move(sl.x + 200, sl.y); await page.mouse.down();
    await page.mouse.move(sl.x + 200, sl.y + 25, {steps: 4}); await page.mouse.up();
    for (let i = 0; i < 40 && !g.posts.some(p => p.path === `/api/paper/orders/${slId}/modify`); i++) await page.waitForTimeout(100);
    const slMove = g.posts.find(p => p.path === `/api/paper/orders/${slId}/modify`);
    assert.ok(slMove && Number(slMove.body.price) < 98.5, JSON.stringify(slMove));
    // Backtest trades are a toggle.
    await page.locator('#show-menu summary').click();
    await page.locator('#showbacktest').check();
    d = await waitDebug(page, x => x.drawn.backtest >= 2, 'backtest markers');
    if (shots) { fs.mkdirSync(shots, {recursive: true}); await page.screenshot({path: path.join(shots, 'terminal-chart-dom.png')}); }
    if (shots) await page.locator('#dompane').screenshot({path: path.join(shots, 'terminal-dom-ladder-tp-sl.png')});

    // 5. History scroll: dragging the chart to the right pages back with end_ms.
    const box = await page.locator('#chart').boundingBox();
    await page.mouse.move(box.x + box.width * 0.2, box.y + 30); await page.mouse.down();
    await page.mouse.move(box.x + box.width * 0.95, box.y + 30, {steps: 10}); await page.mouse.up();
    for (let i = 0; i < 24; i++) { await page.mouse.wheel(0, 600); await page.waitForTimeout(40); }   // clusters open with a close view: zoom out to the oldest candle
    d = await waitDebug(page, x => x.rows > 310, 'older candles');
    const older = g.candleRequests.find(r => r.end_ms);
    assert.ok(older && Number(older.end_ms) < NOW - 200 * MIN, JSON.stringify(older));
    assert.ok(d.first < NOW - 299 * MIN);

    // 6. Statistics tab.
    await openTab(page, 'Мой результат');
    await page.locator('#stats-cards').filter({hasText: '50.0%'}).waitFor({timeout: 5000});
    const cards = await page.locator('#stats-cards').innerText();
    assert.match(cards, /Profit factor\s+2\.75/i);
    assert.match(cards, /Net PnL\s+1\.12/i);
    assert.match(await page.locator('#stats-trades').innerText(), /LONG[\s\S]*99\.2[\s\S]*101/);
    assert.match(await page.locator('#stats-sessions').innerText(), /Европа 08–16/);
    assert.ok(await page.locator('#equity').evaluate(c => c.width > 0));
    if (shots) await page.screenshot({path: path.join(shots, 'terminal-statistics.png')});
    await openTab(page, 'Проверить свою идею');
    await page.locator('#strategy-runs').filter({hasText: 'markov · p1'}).waitFor({timeout: 5000});
    await openTab(page, 'Мои заявки и сделки');
    await page.locator('#orders-fills').filter({hasText: 'through'}).waitFor({timeout: 5000});
    if (shots) await page.screenshot({path: path.join(shots, 'terminal-orders.png')});

    // 7. Cancel from the working-orders table.
    await page.getByRole('button', {name: 'Отменить ордер ' + tpId}).click();
    for (let i = 0; i < 40 && !g.posts.some(p => p.path.endsWith(`/${tpId}/cancel`)); i++) await page.waitForTimeout(100);
    assert.ok(g.posts.some(p => p.path.endsWith(`/${tpId}/cancel`)));

    // 8. Instrument switch: everything follows the new symbol.
    await page.getByRole('button', {name: 'ETHUSDT', exact: true}).click();
    await page.locator('#selected').filter({hasText: 'ETHUSDT'}).waitFor({timeout: 4000});
    await page.locator('#bookrows .ladder-row[data-price="199.5"]').waitFor({timeout: 5000});
    await page.locator('#position').filter({hasText: 'Открытой позиции ETHUSDT нет'}).waitFor({timeout: 5000});
    assert.ok(g.overviewSymbols.includes('ETHUSDT'));
    await waitDebug(page, x => x.symbol === 'ETHUSDT' && x.rows >= 300 && x.drawn.fills === 0, 'ETH chart');
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

test('read-only Terminan: an order refused for the missing operator token is explained', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  try {
    const page = await browser.newPage({viewport: {width: 390, height: 844}});
    const errors = []; page.on('pageerror', e => errors.push(e.message));
    const g = mockGrid();
    await setup(page, g);
    await page.route('http://127.0.0.1:8765/api/paper/orders', route =>
      route.fulfill({status: 403, json: {error: 'GRID_OPERATOR_TOKEN_REQUIRED'}}));
    await page.goto('http://127.0.0.1:8765/');
    await page.locator('#buy-market').click();
    await page.locator('#ticket-msg').filter({hasText: 'TERMINAN_GRID_OPERATOR_TOKEN'}).waitFor({timeout: 5000});
    // Mobile width: the terminal stacks without horizontal scrolling.
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    if (process.env.TERM_SCREENSHOT_DIR) await page.screenshot({path: path.join(process.env.TERM_SCREENSHOT_DIR, 'terminal-mobile-390.png'), fullPage: false});
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

test('chart level and SMA launch the same configurable replay panel', async () => {
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH});
  try {
    const page=await browser.newPage({viewport:{width:1440,height:1000}});
    await setup(page,mockGrid());
    await page.goto('http://127.0.0.1:8765/');
    // The panels above and below settle for a moment and move the chart: wait until the line stands still.
    await page.waitForFunction(()=>{const y=window.TerminanTerminal?.debug().studies.levels[0]?.Y,s=window.__still||(window.__still={});
      if(y!==s.y)Object.assign(s,{y,at:performance.now()}); return y!=null&&performance.now()-s.at>500;});
    const level=await page.evaluate(()=>window.TerminanTerminal.debug().studies.levels[0]);
    await page.locator('#study-menu summary').click();
    await page.locator('#chart-level-mode').click();
    assert.equal(await page.evaluate(()=>document.querySelector('#study-menu').open),false,'the menu does not lie over the chart');
    await page.locator('#chart').click({position:{x:level.at+25,y:level.Y}});
    await page.locator('#rule-builder-title').filter({hasText:'Уровень 100'}).waitFor();
    await page.locator('#rule-entry').selectOption('break-up');
    await page.locator('#rule-tp').fill('2.25');
    await page.locator('#rule-apply-selection').click();
    let rule=JSON.parse(await page.locator('#rule-instructions').inputValue());
    assert.equal(rule.level.available_ms,NOW-70*MIN);
    assert.equal(rule.take_profit_pct,2.25);
    assert.deepEqual(rule.when,['level_cross_up','==',1]);
    await page.locator('#study-menu summary').click();
    await page.locator('#chart-ma-test').click();
    await page.waitForFunction(()=>window.TerminanTerminal.debug().studies.sma>0);
    await page.locator('#rule-builder-title').filter({hasText:'SMA 20/50'}).waitFor();
    await page.locator('#rule-apply-selection').click();
    rule=JSON.parse(await page.locator('#rule-instructions').inputValue());
    assert.deepEqual(rule.technical,{timeframe:'1m',fast:20,slow:50});
    assert.equal(await page.getByRole('tab').count(),5);
    await page.locator('#show-menu summary').click();
    await page.locator('#show-wide-days').check();
    await page.waitForFunction(()=>window.TerminanTerminal.debug().drawn.wideDays===1);
    assert.equal(await page.locator('#tf').inputValue(),'1d');
    await page.locator('#rule-smc').click();
    await page.locator('#smc-entry').selectOption('15m');
    await page.locator('#smc-delta').check();
    await page.locator('#rule-apply-selection').click();
    rule=JSON.parse(await page.locator('#rule-instructions').inputValue());
    assert.equal(rule.kind,'smc');
    assert.deepEqual(rule.smc,{entry:'15m',confirm:'1h',context:'4h',setup:'sweep_fvg',risk:'liquidity',delta:true,min_rr:1.3});
  } finally {await browser.close();}
});
