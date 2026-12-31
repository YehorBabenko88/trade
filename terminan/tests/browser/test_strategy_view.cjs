// Run: node --test tests/browser/test_strategy_view.cjs (needs playwright-core and CHROME_PATH).
// «Стратегии на графике» (/strategies): the entries and exits of a strategy on
// the candles, a click on a trade moves the chart to it, the statistics are
// those Terminan computed. The data is the TEST FIXTURE
// tests/fixtures/strategy_view_fixture.json (three hand-built trades), which the
// page marks as test data. Set STRATEGY_VIEW_SCREENSHOT=<file.png> to save a
// 1440x900 screenshot.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {chromium} = require('playwright-core');
const {ROOT, serveStatic} = require('./terminal_helpers.js');

const DOC = JSON.parse(fs.readFileSync(path.join(__dirname, '../fixtures/strategy_view_fixture.json'), 'utf8'));
const TF = {'1m': 6e4, '5m': 3e5, '15m': 9e5, '1h': 36e5, '4h': 144e5, '1d': 864e5};

function candles(tf, endMs) {
  // The fixture has hourly candles; coarser timeframes are added up here like Grid does.
  const step = TF[tf], out = new Map();
  for (const c of DOC.candles_1h) {
    if (step < TF['1h']) continue;
    const t = Math.floor(c.t / step) * step, o = out.get(t);
    if (!o) out.set(t, {...c, t});
    else Object.assign(o, {h: String(Math.max(+o.h, +c.h)), l: String(Math.min(+o.l, +c.l)), c: c.c});
  }
  const rows = [...out.values()].filter(c => endMs == null || c.t <= endMs);
  return rows.slice(-300);
}

async function openPage(browser, errors, requests) {
  const page = await browser.newPage({viewport: {width: 1440, height: 900}});
  page.on('pageerror', e => errors.push(e.message));
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
  await page.route('http://127.0.0.1:8765/**', async route => {
    const req = route.request(), url = new URL(req.url()), q = url.searchParams;
    requests.push(url.pathname + url.search);
    if (req.method() !== 'GET') return route.fulfill({status: 405, json: {error: 'read only'}});
    if (url.pathname === '/strategies') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(path.join(ROOT, 'strategy_view.html'), 'utf8')});
    if (url.pathname === '/static/strategy_view.css') return route.fulfill({contentType: 'text/css', body: fs.readFileSync(path.join(ROOT, 'static/strategy_view.css'))});
    if (url.pathname.startsWith('/static/')) return serveStatic(route, url);
    if (url.pathname === '/api/instruments') return route.fulfill({json: ['BTCUSDT']});
    if (url.pathname === '/api/strategy-view/sources') return route.fulfill({json: {sources: [{id: 'journal:legacy_grid', kind: 'journal', label: 'Журнал · Уровни (legacy_grid)', mode: 'SIMULATION'},
      {id: 'paper', kind: 'paper', label: 'Paper-счёт (симулятивные ордера)', mode: 'PAPER'}],
      not_drawable: [{source: 'compute jobs', route: '/api/compute/jobs/{id}/result', reason: 'только метрики'}], trading_authorized: false}});
    if (url.pathname === '/api/strategy-view/runs') return route.fulfill({json: {configured: true, runs: [{id: 'FIXTURE_V1', label: 'FIXTURE_V1', trades: 3, net_pnl: 1.17}]}});
    if (url.pathname === '/api/strategy-view/trades') {
      assert.equal(q.get('run'), 'FIXTURE_V1');
      return route.fulfill({json: DOC.response});
    }
    if (url.pathname === '/api/strategy-view/replay') {
      const start=Number(q.get('start_ms')),end=Number(q.get('end_ms')),step=TF[q.get('timeframe')];
      return route.fulfill({json:{schema:'terminan.strategy-replay.v1',symbol:'BTCUSDT',source:'journal:legacy_grid',run:'FIXTURE_V1',
        timeframe:q.get('timeframe'),start_ms:start,end_ms:end,complete:true,trading_authorized:false,
        candles:candles(q.get('timeframe'),end-step).filter(c=>c.t>=start),
        trades:DOC.response.trades.filter(t=>t.entry_ms<end && (t.exit_ms==null || t.exit_ms>=start))}});
    }
    if (url.pathname === '/api/footprint-candles') {
      return route.fulfill({json:{state:'OK',cell_step:q.get('step'),candles:candles(q.get('timeframe'),Number(q.get('end_ms'))-1)
        .map(c=>({t:c.t,levels:[[c.c,'3','1']]}))}});
    }
    if (url.pathname === '/api/strategy-journal/patterns') return route.fulfill({json: {report: {tested: 12, discovered: 2, confirmed: 1, patterns: [
      {variant: 'FIXTURE_V1', conditions: {hour_utc: 'mid'}, discovery: {net_bps: 12.5, trades: 40}, validation: {net_bps: 8.25, trades: 20}, discovered: true, confirmed: true}]}}});
    if (url.pathname === '/api/research/orchestrations') return route.fulfill({json: {configured: true, trading_authorized: false, orchestrations: [
      {name: 'fixture orchestration', status: 'DONE', hypotheses: [{chain: 'ts.ar_forecast', verdict: 'CANDIDATE_FOR_HOLDOUT', campaign_id: '00000000-0000-0000-0000-000000000007'}]}]}});
    if (url.pathname === '/api/research/campaign-report') return route.fulfill({json: {status: 'DONE', verdict: 'CANDIDATE_FOR_HOLDOUT',
      contribution: {full: {net_pnl: 812.5, trades: 300, sharpe_annual_mean: 3.1}}, statistics: {dsr_median: 0.991, spa_p_median: 0.002}, holdout: 'SEALED'}});
    if (url.pathname === '/api/research') return route.fulfill({json: [{run_id: 'run-fixture-1', strategy: 'poc', version: '1', metrics: {sharpe: 1.25}}]});
    if (url.pathname === '/api/strategy-view/layers') return route.fulfill({json: DOC.layers});
    if (url.pathname === '/api/candles') return route.fulfill({json: candles(q.get('timeframe'), q.has('end_ms') ? Number(q.get('end_ms')) : null),
      headers: {'X-Terminan-Data-Status': 'grid.market.v1'}});
    return route.fulfill({status: 404, json: {error: 'not found'}});
  });
  await page.goto('http://127.0.0.1:8765/strategies?symbol=BTCUSDT&source=journal:legacy_grid&run=FIXTURE_V1');
  await page.locator('#sv-table tbody tr').first().waitFor({timeout: 10000});
  await page.waitForFunction(() => window.StrategyView.state.rows.length > 0 && !window.StrategyView.state.loading);
  return page;
}

const state = page => page.evaluate(() => {
  const S = window.StrategyView.state, r = window.StrategyView.viewRange();
  return {selected: S.selected, tf: S.tf, drawn: {...S.drawn}, start: r && r.start, end: r && r.end, rows: S.rows.length};
});

test('one strategy replays sequentially, rewinds, changes speed and synchronises clusters', async () => {
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH}), errors=[],requests=[];
  try{
    const page=await openPage(browser,errors,requests);
    await page.click('#sv-replay-open');
    await page.waitForFunction(()=>window.StrategyPlayback?.replay.state.active && !window.StrategyPlayback.replay.state.busy);
    assert.equal(await page.locator('#sv-replay').isVisible(),true);
    assert.equal(await page.locator('.sv-bottom').isVisible(),false);
    const first=Math.min(...DOC.response.trades.map(t=>t.entry_ms)),step=TF['1h'];
    let s=await page.evaluate(()=>({cut:StrategyPlayback.replay.state.cut,entries:StrategyView.state.drawn.entries,exits:StrategyView.state.drawn.exits}));
    assert.equal(s.cut,first);assert.equal(s.exits,0);
    await page.click('#sv-replay-step');
    await page.waitForFunction(t=>StrategyPlayback.replay.state.cut===t,first+step);
    const trade=DOC.response.trades.find(t=>t.entry_ms===first);
    await page.evaluate(t=>StrategyPlayback.replay.seek(t),trade.exit_ms-step);
    assert.equal(await page.evaluate(()=>StrategyView.state.drawn.exits),0);
    assert.doesNotMatch(await page.locator('#sv-replay-story').innerText(),/после издержек/);
    await page.evaluate(t=>StrategyPlayback.replay.seek(t),trade.exit_ms);
    assert.equal(await page.evaluate(()=>StrategyView.state.drawn.exits),1);
    assert.match(await page.locator('#sv-replay-story').innerText(),/после издержек/);
    await page.click('#sv-replay-first');
    await page.waitForFunction(t=>StrategyPlayback.replay.state.cut===t,first);
    assert.equal(await page.evaluate(()=>StrategyView.state.drawn.exits),0);
    await page.selectOption('#sv-replay-speed','8');
    await page.click('#sv-replay-play');
    await page.waitForFunction(t=>StrategyPlayback.replay.state.cut>t,first);
    await page.click('#sv-replay-play');
    assert.equal(await page.evaluate(()=>StrategyPlayback.replay.state.playing),false);
    const cut=await page.evaluate(()=>StrategyPlayback.replay.state.cut);
    await page.selectOption('#sv-replay-mode','clusters');
    await page.waitForFunction(t=>!StrategyPlayback.replay.state.busy && StrategyPlayback.replay.state.cut===t && StrategyView.state.clusters?.by.size>0,cut);
    assert.equal(await page.evaluate(()=>StrategyView.state.clusters.tf),'1h');
    assert.ok(await page.evaluate(()=>StrategyView.state.drawn.clusters)>0);
    if(process.env.STRATEGY_REPLAY_SCREENSHOT){await page.evaluate(t=>StrategyPlayback.replay.seek(t),first+32*step);await page.screenshot({path:process.env.STRATEGY_REPLAY_SCREENSHOT});}
    await page.click('#sv-replay-close');
    assert.equal(await page.locator('.sv-bottom').isVisible(),true);
    assert.equal(await page.evaluate(()=>StrategyView.state.replay),null);
    assert.deepEqual(errors,[]);
    assert.ok(requests.filter(u=>u.includes('/api/strategy-view/replay?')).every(u=>new URL('http://x'+u).searchParams.get('run')==='FIXTURE_V1'));
  }finally{await browser.close();}
});

test('direct animation link starts one run, HTTP failures pause and closing discards delayed frames', async () => {
  const browser=await chromium.launch({executablePath:process.env.CHROME_PATH}),errors=[],requests=[];
  try{
    const page=await openPage(browser,errors,requests);
    await page.goto(page.url()+'&replay=1');
    await page.waitForFunction(()=>window.StrategyPlayback?.replay.state.active && !StrategyPlayback.replay.state.busy);
    assert.equal(await page.evaluate(()=>StrategyPlayback.replay.state.playing),false);
    await page.route('**/api/strategy-view/replay?**',r=>r.fulfill({status:503,json:{error:'unavailable'}}));
    await page.evaluate(()=>StrategyPlayback.replay.seek(StrategyPlayback.replay.state.end));
    assert.match(await page.locator('#sv-replay-status').innerText(),/HTTP 503/);
    assert.equal(await page.evaluate(()=>StrategyPlayback.replay.state.playing),false);
    await page.route('**/api/strategy-view/replay?**',async r=>{await new Promise(resolve=>setTimeout(resolve,300));try{await r.fulfill({json:{complete:true}});}catch{/* an aborted request */}});
    await page.evaluate(()=>{StrategyPlayback.replay.seek(StrategyPlayback.replay.state.end);StrategyPlayback.stop();});
    await page.waitForTimeout(500);
    assert.equal(await page.locator('#sv-replay').isVisible(),false);
    assert.equal(await page.evaluate(()=>StrategyView.state.replay),null);
    assert.deepEqual(errors.filter(e=>e!=='Failed to load resource: the server responded with a status of 503 (Service Unavailable)'),[]);
  }finally{await browser.close();}
});

test('strategy trades are drawn on the candles, a row moves the chart, the statistics match', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  const errors = [], requests = [];
  try {
    const page = await openPage(browser, errors, requests);
    const trades = DOC.response.trades, st = DOC.response.stats;

    // honesty and the fixture mark
    assert.equal(await page.locator('#sv-fixture').isVisible(), true);
    const honesty = await page.locator('#sv-honesty').innerText();
    assert.match(honesty, /СИМУЛЯЦИЯ/);
    assert.match(honesty, /trading_authorized false/);
    assert.match(honesty, /0,055 %/);
    assert.match(honesty, /2025-01-06 10:00 – 2025-02-03 18:00 UTC/);

    // the newest trade is selected and on screen with its TP and SL lines
    let s = await state(page);
    assert.equal(s.selected, trades[0].id);
    assert.ok(s.start <= trades[0].entry_ms && trades[0].exit_ms <= s.end, JSON.stringify(s));
    assert.equal(s.drawn.tpsl, 2);
    assert.equal(s.drawn.levels, 0);                                                 // other levels only on request
    await page.click('#sv-layers summary');
    await page.check('[data-layer=levels]');
    await page.waitForFunction(() => window.StrategyView.state.drawn.levels >= 1);  // layers load after the chart settles

    // all three trades on a daily chart: three entries, three exits, three arrows
    await page.selectOption('#sv-tf', '1d');
    await page.waitForFunction(() => window.StrategyView.state.rowsTf === '1d' && !window.StrategyView.state.loading);
    s = await state(page);
    assert.deepEqual([s.drawn.entries, s.drawn.exits, s.drawn.arrows], [3, 3, 3]);

    // a click on the stop-loss trade moves the chart to it
    await page.selectOption('#sv-tf', '1h');
    await page.waitForFunction(() => window.StrategyView.state.rowsTf === '1h' && !window.StrategyView.state.loading);
    const sl = trades.find(t => t.exit_reason === 'SL');
    await page.locator(`#sv-table tbody tr[data-id="${sl.id}"]`).click();
    await page.waitForFunction(id => window.StrategyView.state.selected === id && !window.StrategyView.state.loading, sl.id);
    s = await state(page);
    assert.ok(s.start <= sl.entry_ms && sl.exit_ms <= s.end, JSON.stringify(s));
    assert.equal(await page.locator(`#sv-table tbody tr[data-id="${sl.id}"]`).getAttribute('aria-selected'), 'true');
    const detail = await page.locator('#sv-trade').innerText();
    assert.match(detail, /SHORT · выход: стоп-лосс/);
    assert.match(detail, /-1\.1100 USDT · -1\.110 %/);
    assert.match(detail, /МЕНЬШЕ 1 %/);
    await page.locator('.sv-trade-preview').getByText(/после издержек/).waitFor();
    const marker = await page.evaluate(id => window.StrategyView.state.hits.find(h => h.id===id && h.kind==='entry'),sl.id);
    await page.locator('#sv-chart').click({position:{x:marker.x,y:marker.y}});
    await page.locator('#sv-popup').waitFor();
    assert.match(await page.locator('#sv-popup-text').innerText(),/SHORT · выход: стоп-лосс/);
    await page.locator('#sv-popup-close').click();
    assert.equal(await page.locator('#sv-popup').isVisible(),false);

    // the statistics cards are the Python numbers
    const cards = Object.fromEntries(await page.locator('#sv-cards .sv-card').evaluateAll(
      ns => ns.map(n => [n.querySelector('span').textContent, n.querySelector('b').textContent])));
    assert.equal(cards['Итог, USDT'], '+' + st.total.toFixed(2));
    assert.equal(cards['Profit factor'], st.profit_factor.toFixed(2));
    assert.equal(cards['Макс. просадка, USDT'], st.max_drawdown.toFixed(2));
    assert.equal(cards['Win rate'], (100 * st.win_rate).toFixed(1) + ' %');
    assert.equal(cards['Sharpe (дн., год.)'], st.sharpe_daily_annualized.toFixed(2));
    assert.equal(cards['Средняя, USDT'], '+' + st.avg.toFixed(3));
    assert.equal(cards['Медиана, USDT'], '+' + st.median.toFixed(3));
    assert.equal(cards['Выход SL'], '33.3 % (1)');
    assert.equal(cards['TP < 1 % чистыми'], '2 из 3');
    assert.deepEqual([st.total, st.max_drawdown].map(v => v.toFixed(2)), ['1.17', '1.11']);  // by hand: +1.89 -1.11 +0.39
    assert.match(await page.locator('#sv-months').innerText(), /2025-01\s+2\s+50\.0 %\s+\+0\.78/);

    // sorting and filtering of the table
    await page.locator('#sv-table th', {hasText: 'PnL, USDT'}).click();
    assert.equal(await page.locator('#sv-table tbody tr').first().getAttribute('data-id'), trades.find(t => t.exit_reason === 'TP').id);
    await page.locator('#sv-table th', {hasText: 'PnL, USDT'}).click();
    assert.equal(await page.locator('#sv-table tbody tr').first().getAttribute('data-id'), sl.id);
    await page.selectOption('#sv-f-reason', 'SL');
    assert.equal(await page.locator('#sv-table tbody tr').count(), 1);
    await page.selectOption('#sv-f-reason', '');
    assert.equal(await page.locator('#sv-table tbody tr').count(), 3);

    // every source in one table, the journal patterns and the research protocol
    await page.locator('#sv-overview tbody tr').nth(1).waitFor();
    const overview = await page.locator('#sv-overview').innerText();
    assert.match(overview, /Уровни \(legacy_grid\)[\s\S]*FIXTURE_V1 \+1\.17 \$/);
    assert.match(overview, /Paper-счёт/);
    assert.match(await page.locator('#sv-patterns').innerText(), /подтвердились на новой 1[\s\S]*hour_utc: mid[\s\S]*подтверждено/);
    await page.locator('#sv-research tbody tr', {hasText: 'ts.ar_forecast'}).click();
    await page.locator('#sv-report', {hasText: 'DSR 0.991'}).waitFor();
    assert.match(await page.locator('#sv-research').innerText(), /run-fixture-1[\s\S]*sharpe 1\.250/);
    assert.match(await page.locator('#sv-statnote').innerText(), /Вся история варианта по данным Grid: 3 сделок/);

    if (process.env.STRATEGY_VIEW_SCREENSHOT) {
      await page.locator(`#sv-table tbody tr[data-id="${trades[0].id}"]`).click();
      await page.waitForFunction(() => !window.StrategyView.state.loading);
      await page.evaluate(() => window.scrollTo(0, 0));
      await page.waitForTimeout(400);
      await page.screenshot({path: process.env.STRATEGY_VIEW_SCREENSHOT});
    }
    assert.ok(requests.every(r => !r.startsWith('/api/paper/orders') && !r.startsWith('/api/control')));
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

test('the terminal has a tab that opens the window for the selected instrument', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  const errors = [];
  try {
    const page = await browser.newPage({viewport: {width: 1400, height: 1000}});
    page.on('pageerror', e => errors.push(e.message));
    await page.route('http://127.0.0.1:8765/**', async route => {
      const url = new URL(route.request().url());
      if (url.pathname === '/') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8')});
      if (url.pathname.startsWith('/static/')) return serveStatic(route, url);
      if (url.pathname === '/api/status') return route.fulfill({json: {}});
      if (url.pathname === '/api/logs') return route.fulfill({json: {state: 'SOURCE_ADAPTER_NOT_CONNECTED'}});
      return route.fulfill({json: []});
    });
    await page.goto('http://127.0.0.1:8765/');
    await page.getByRole('tab', {name: 'Проверить свою идею', exact: true}).click();
    const link = page.locator('#chart-strategies-link');
    assert.equal(await link.isVisible(), true);
    assert.equal(await link.getAttribute('href'), '/strategies?symbol=BTCUSDT');
    assert.equal(await page.locator('header a[href="/strategies"]').count(), 1);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

test('a click on a trade shows why it was entered, its path and result; clusters and candle patterns on request', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  const errors = [], requests = [], RUN = 'UT_POC_1H_DELTA_WITH_BASE';
  const trades = DOC.response.trades.map((t, i) => ({...t, level_id: 100 + i}));
  try {
    const page = await openPage(browser, errors, requests);
    const json = (path, f) => page.route(u => u.pathname === path, r => r.fulfill({json: f(new URL(r.request().url()).searchParams)}));
    await json('/api/strategy-view/sources', () => ({sources: [{id: 'journal:untouched_levels', kind: 'journal', label: 'Неперебитые', mode: 'SIMULATION'}], not_drawable: [], trading_authorized: false}));
    await json('/api/strategy-view/runs', () => ({configured: true, runs: [{id: RUN, label: RUN, trades: 3, net_pnl: 1.17},
      ...Array.from({length: 40}, (_, i) => ({id: 'V' + i, label: 'V' + i, trades: 1, net_pnl: 0}))]}));
    await json('/api/strategy-view/trades', () => ({...DOC.response, trades}));
    await json('/api/strategy-view/detail', q => ({level_id: Number(q.get('level_id')), trading_authorized: false, detail: {mode: 'TOWARD', family: 'POC_1H', target: 101, target_born_ms: trades[0].level_start_ms,
      signal_ms: trades[0].entry_ms, signal_price: 99, needed_away_pct: 1.5, needed_age_days: null, values: {delta_15m: .14, age_h: 80, imbalance: -.25}, checks: ['signal_before_fill', 'target_untouched']}}));
    await json('/api/strategy-view/entry-stats', () => ({family: 'UT_POC_1H', rows: [{feature: 'delta_15m', bucket: 4, lo: .1, hi: null, trades: 500, win_rate: .5, net_bps: 12, rest_bps: -20, q: .01, sealed_net_bps: -3}]}));
    await json('/api/candle-patterns', q => ({state: 'OK', trading_authorized: false, own: '1h', longer: ['4h', '1d'], events: [
      {tf: '1h', t: trades[0].entry_ms, from_ms: trades[0].entry_ms, known_ms: trades[0].entry_ms + 36e5, pattern: 'pin_bar', direction: 1, price: 100, strength: 1, high: 101, low: 99}]}));
    await json('/api/footprint-candles', q => ({state: 'OK', trading_authorized: false, cell_step: '0.1', candles: [{t: trades[0].entry_ms, levels: [['99.9', '3', '1'], ['100', '5', '6']]}]}));
    await page.goto(`http://127.0.0.1:8765/strategies?symbol=BTCUSDT&source=journal:untouched_levels&run=${RUN}`);
    await page.locator('#sv-table tbody tr').first().waitFor();
    await page.waitForFunction(() => window.StrategyView.state.rows.length > 0 && !window.StrategyView.state.loading);

    // the runs are named in words and can be searched
    assert.match(await page.locator('#sv-run option:checked').innerText(), /к неперебитому POC 1ч · .* · 3 сд\./);
    await page.fill('#sv-run-filter', 'poc 1ч покупки'); assert.equal(await page.locator('#sv-run option').count(), 1);
    await page.fill('#sv-run-filter', 'v3'); assert.equal(await page.locator('#sv-run option').count(), 11);
    await page.fill('#sv-run-filter', ''); await page.selectOption('#sv-run', RUN);

    // a click leaves only this trade on the chart, with the reason beside it and in the row
    assert.equal(await page.isChecked('#sv-all'), true);
    await page.locator(`#sv-table tbody tr[data-id="${trades[0].id}"]`).click();
    await page.waitForFunction(() => !window.StrategyView.state.loading && window.StrategyView.state.drawn.entries === 1);
    assert.equal(await page.isChecked('#sv-all'), false);
    await page.locator('#sv-reason li').waitFor();
    const why = await page.locator('#sv-reason').innerText();
    assert.match(why, /Цена ушла на 1,98 % \(нужно от 1,5 %\) от неперебитого POC 1ч 101/);
    assert.match(why, /✓ Дельта 15 мин, по сделке: \+14,0 % \(нужно от \+10,0 %\)/);
    assert.match(why, /2 из 2 проверок/);
    assert.match(await page.locator('.sv-trade-preview .sv-reason').innerText(), /Почему вошли/);
    assert.ok(await page.evaluate(() => window.StrategyView.state.drawn.path) >= 2);   // best and worst price on the way
    assert.match(await page.locator('#sv-entry-stats').innerText(), /надёжно отличаются 1, из них сохранили знак в 2026 году 0[\s\S]*от \+10,0 %/);

    assert.equal(requests.some(r => r.startsWith('/api/footprint-candles') || r.startsWith('/api/candle-patterns')), false);
    await page.click('#sv-layers summary');
    await page.check('#sv-clusters');
    await page.waitForFunction(() => window.StrategyView.state.drawn.clusters === 2);
    await Promise.all([page.waitForResponse(r => r.url().includes('/api/candle-patterns')), page.check('#sv-candle-patterns')]);
    if (process.env.STRATEGY_REASON_SCREENSHOT) { await page.waitForTimeout(300); await page.evaluate(() => scrollTo(0, 0)); await page.screenshot({path: process.env.STRATEGY_REASON_SCREENSHOT}); }
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('a researched strategy shows its verdict and every setting tried; a trade without a stop is explained', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  const errors = [], requests = [], RUN = 'LS_LVL_1D_SWEEP_F_BASE';
  const trades = DOC.response.trades.map((t, i) => ({...t, level_id: 100 + i, stop_loss: null, exit_reason: i ? t.exit_reason : 'END'}));
  try {
    const page = await openPage(browser, errors, requests);
    const json = (path, f) => page.route(u => u.pathname === path, r => r.fulfill({json: f(new URL(r.request().url()).searchParams)}));
    await json('/api/strategy-view/sources', () => ({sources: [{id: 'journal:level_situations', kind: 'journal', label: 'Уровни', mode: 'SIMULATION'}], not_drawable: [], trading_authorized: false}));
    await json('/api/strategy-view/runs', () => ({configured: true, runs: [{id: RUN, label: RUN, trades: 3, net_pnl: 1.17}]}));
    await json('/api/strategy-view/trades', () => ({...DOC.response, trades}));
    await json('/api/strategy-view/detail', () => ({trading_authorized: false, detail: {level: 101, born_ms: trades[0].entry_ms - 864e5, signal_ms: trades[0].entry_ms, signal_price: 99, side: 1,
      values: {delta_15m: .14}, checks: ['fill_price', 'result_adds_up']}}));
    let asked = null;
    await json('/api/strategy-view/configs', q => { asked = q.get('name'); return {record: {verdict: 'преимущество не доказано', default: {win_rate: .975, net_bps: 104, worst_pct: -1824, most_open: 77, still_open: 60, edge_bps: 5, edge_ci: [-9, 20]}},
      rows: [{config: 'tp1.15/nosl/open', trades: 900, net_bps: 104, win_rate: .975, worst_pct: -1824, sealed_bps: -30}, {config: 'tp1.15/sl1/1d', trades: 900, net_bps: -13, win_rate: .46, worst_pct: -1, sealed_bps: -14}]}; });
    await page.goto(`http://127.0.0.1:8765/strategies?symbol=BTCUSDT&source=journal:level_situations&run=${RUN}`);
    await page.locator('#sv-config-rows tbody tr').first().waitFor();
    assert.equal(asked, 'LS_LVL_1D_SWEEP_F');
    const text = await page.locator('#sv-config-rows').innerText();
    assert.match(text, /преимущество не доказано[\s\S]*97,5 %[\s\S]*-1824 %[\s\S]*цель 1,15 %, без стопа, без срока/);
    assert.equal(await page.isVisible('#sv-entry'), false);
    assert.match(await page.locator('#sv-run option:checked').innerText(), /экстремум 1д: прокол и возврат, вход по возврату · без стопа, цель 1 %/);
    await page.locator(`#sv-table tbody tr[data-id="${trades[0].id}"]`).click();
    await page.waitForFunction(() => /2 из 2 проверок/.test(document.querySelector('#sv-reason').innerText));
    assert.match(await page.locator('#sv-reason').innerText(), /проколола уровень[\s\S]*отдельная сделка/);
    assert.match(await page.locator('#sv-trade').innerText(), /не закрыта: оценка по последней цене/);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('the chart of a figure shows the figure whole, not the trade alone', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  const errors = [], requests = [], RUN = 'KNOWN_1H_HARMONIC_GARTLEY_WF', H = 36e5;
  const trades = DOC.response.trades.map((t, i) => ({...t, level_id: 100 + i}));
  try {
    const page = await openPage(browser, errors, requests), t = trades[0], from = t.entry_ms - 40 * H;
    const json = (path, f) => page.route(u => u.pathname === path, r => r.fulfill({json: f(new URL(r.request().url()).searchParams)}));
    await json('/api/strategy-view/sources', () => ({sources: [{id: 'journal:known_methods', kind: 'journal', label: 'Методы', mode: 'SIMULATION'}], not_drawable: [], trading_authorized: false}));
    await json('/api/strategy-view/runs', () => ({configured: true, runs: [{id: RUN, label: RUN, trades: 3, net_pnl: 1.17}]}));
    await json('/api/strategy-view/trades', () => ({...DOC.response, trades}));
    await json('/api/strategy-view/configs', () => ({record: {verdict: 'мало данных'}, rows: [{config: 'now/own/2r', trades: 9, net_bps: 1, win_rate: .5}]}));
    await json('/api/strategy-view/detail', () => ({trading_authorized: false, detail: {signal_ms: t.entry_ms, side: 1, entry: 'now', values: {}, checks: ['result_adds_up'],
      points: [[from, 95], [from + 10 * H, 105], [from + 20 * H, 99], [from + 30 * H, 103], [t.entry_ms - H, 97]]}}));
    await page.goto(`http://127.0.0.1:8765/strategies?symbol=BTCUSDT&source=journal:known_methods&run=${RUN}`);
    await page.locator(`#sv-table tbody tr[data-id="${t.id}"]`).click();
    await page.waitForFunction(() => /1 из 1 проверок/.test(document.querySelector('#sv-reason').innerText));
    const seen = await page.evaluate(() => { const S = window.StrategyView.state, step = {'1m': 6e4, '5m': 3e5, '15m': 9e5, '1h': 36e5, '4h': 144e5, '1d': 864e5}; return {lines: S.markers.get(S.selected).shape.lines.length, span: step[S.tf] * S.count}; });
    assert.equal(seen.lines, 1);
    assert.ok(seen.span >= 40 * H, JSON.stringify(seen));
    assert.match(await page.locator('#sv-reason').innerText(), /точки D/);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('every researched journal shows its verdict and settings', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH}), errors = [], requests = [];
  try {
    for (const [source, run, config] of [['footprint_scalp', 'FP_1H_STACK3_BUSY_BASE', '2r/hold'], ['flow_scalp', 'FL_IMPULSE_ALL_WF', '3r/hold'], ['level_liquidation', 'LQ_BOX_AWAY_T_BASE', 'tp1.15/10x/open']]) {
      const page = await openPage(browser, errors, requests);
      const json = (path, value) => page.route(u => u.pathname === path, r => r.fulfill({json: value}));
      await json('/api/strategy-view/sources', {sources: [{id: 'journal:' + source, kind: 'journal', label: source, mode: 'SIMULATION'}], not_drawable: [], trading_authorized: false});
      await json('/api/strategy-view/runs', {configured: true, runs: [{id: run, label: run, trades: 3, net_pnl: -1}]});
      await json('/api/strategy-view/trades', DOC.response);
      await json('/api/strategy-view/configs', {record: {verdict: 'убыточна'}, rows: [{config, trades: 9, net_bps: -10, win_rate: .5}]});
      await page.goto(`http://127.0.0.1:8765/strategies?symbol=BTCUSDT&source=journal:${source}&run=${run}`);
      await page.locator('#sv-config-rows tbody tr').first().waitFor();
      assert.match(await page.locator('#sv-config-rows').innerText(), /убыточна/i);
      await page.close();
    }
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('the chosen strategy is loaded before the totals of the families, and those two at a time', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  try {
    const page = await openPage(browser, [], []), asked = [], ids = Array.from({length: 9}, (_, i) => 'journal:f' + i);
    let open = 0, most = 0, chosen = false;
    await page.route(u => u.pathname === '/api/strategy-view/sources', r => r.fulfill({json: {sources: ids.map(id => ({id, kind: 'journal', label: id, mode: 'SIMULATION'})), not_drawable: [], trading_authorized: false}}));
    await page.route(u => u.pathname === '/api/strategy-view/runs', async r => {
      if (chosen) { most = Math.max(most, ++open); asked.push(new URL(r.request().url()).searchParams.get('source')); await new Promise(f => setTimeout(f, 60)); open--; }
      await r.fulfill({json: {configured: true, runs: [{id: 'FIXTURE_V1', label: 'FIXTURE_V1', trades: 3, net_pnl: 1.17}]}});
    });
    await page.route(u => u.pathname === '/api/strategy-view/trades', async r => {
      await new Promise(f => setTimeout(f, 300));
      assert.equal(asked.length, 0, 'the totals wait for the trades');
      chosen = true; await r.fulfill({json: DOC.response});
    });
    await page.goto('http://127.0.0.1:8765/strategies?symbol=BTCUSDT&source=journal:f3&run=FIXTURE_V1');
    await page.waitForFunction(() => document.querySelectorAll('#sv-overview tbody tr').length === 9);
    assert.deepEqual([...asked].sort(), ids); assert.ok(most <= 2, String(most));
  } finally { await browser.close(); }
});
