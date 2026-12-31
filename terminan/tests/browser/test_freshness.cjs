// Run: node --test tests/browser/test_freshness.cjs (needs playwright-core and CHROME_PATH).
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {chromium} = require('playwright-core');
const {serveStatic, openTab} = require('./terminal_helpers.js');

const read = name => fs.readFileSync(path.join(__dirname, '../../terminan', name), 'utf8');
const GRID = {'X-Terminan-Data-Status': 'grid.market.v1'};

test('stale data is labelled, Grid clock ages are used and startup retries a down Grid', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  try {
    const page = await browser.newPage();
    const errors = []; page.on('pageerror', e => errors.push(e.message));
    const calls = {};
    let gridDown = true;
    const old = Date.UTC(2026, 0, 2, 9, 41);
    await page.route('http://127.0.0.1:8765/**', async route => {
      const url = new URL(route.request().url());
      if (url.pathname.startsWith('/static/')) return serveStatic(route, url);
      calls[url.pathname] = (calls[url.pathname] || 0) + 1;
      if (url.pathname === '/') return route.fulfill({contentType: 'text/html', body: read('index.html')});
      if (url.pathname === '/api/instruments') {
        if (gridDown) return route.fulfill({status: 503, json: {error: 'Grid unavailable'}});
        return route.fulfill({headers: GRID, json: ['BTCUSDT']});
      }
      if (url.pathname === '/api/candles') {
        const fresh = url.searchParams.get('timeframe') === '5m';
        const t = fresh ? Math.floor(Date.now() / 300000) * 300000 : old;
        return route.fulfill({headers: GRID, json: [{t, o: '1', h: '2', l: '1', c: '2', complete: !fresh}]});
      }
      if (url.pathname === '/api/grid/footprint')
        return route.fulfill({json: [{price: '10', buy: '1', sell: '0', delta: '1', t: old}]});
      if (url.pathname === '/api/observations')
        // book.t is an hour old by the browser clock, but Grid measured 0.5 s.
        return route.fulfill({json: {book: {t: Date.now() - 3600000, bids: [['99', '1']], asks: [['101', '1']]},
          book_age_ms: 500, trades_age_ms: 2500, dropped_levels: 2, dropped_trades: 3,
          trades: [{t: Date.now(), side: 'Buy', p: '100', v: '1'}], coverage: 'UNKNOWN', capture: {}}});
      if (url.pathname === '/api/paper/replay') return route.fulfill({json: {ok: true}});
      if (url.pathname === '/api/logs') return route.fulfill({json: {state: 'SOURCE_ADAPTER_NOT_CONNECTED'}});
      return route.fulfill({json: url.pathname === '/api/status' ? {} : []});
    });
    await page.goto('http://127.0.0.1:8765/');
    await openTab(page, 'Лаборатория');  // these panels live in a bottom tab of the terminal layout
    // Grid down at load: the page still refreshes and retries the instruments.
    await page.locator('#source').filter({hasText: 'повтор через 2 с'}).waitFor({timeout: 4000});
    await page.locator('#footprint').filter({hasText: 'Buy 1'}).waitFor({timeout: 4000});
    gridDown = false;
    await page.locator('#source').filter({hasText: 'Список инструментов Grid'}).waitFor({state: 'attached', timeout: 6000});
    assert.ok(calls['/api/instruments'] >= 2);
    // With a single instrument there is nothing to choose: the list steps aside, an error of the source is shown above.
    assert.equal(await page.locator('#instruments').isVisible(), false);
    await page.locator('#symbols button[data-symbol="BTCUSDT"]').waitFor({state: 'attached', timeout: 4000});

    await page.locator('#chartasof').filter({hasText: 'УСТАРЕЛО'}).waitFor({timeout: 4000});
    assert.match(await page.locator('#chartasof').innerText(), /по состоянию на 2026-01-02 09:42 UTC/);
    assert.equal(await page.locator('#chartasof').getAttribute('data-stale'), 'true');
    assert.match(await page.locator('#footprintasof').innerText(), /по состоянию на 2026-01-02 09:42 UTC · УСТАРЕЛО/);
    assert.match(await page.locator('#footprint-upd').innerText(), /^обновлено \d\d:\d\d:\d\d$/);
    await page.locator('#levels-upd').waitFor({timeout: 4000});

    // Levels do not depend on the chart timeframe.
    const levelCalls = calls['/api/levels'];
    await page.locator('#tf').selectOption('5m');
    await page.locator('#chartasof[data-stale="false"]').waitFor({timeout: 4000});
    assert.doesNotMatch(await page.locator('#chartasof').innerText(), /УСТАРЕЛО/);
    assert.equal(calls['/api/levels'], levelCalls);

    await page.locator('#bookstatus').filter({hasText: 'наблюдение'}).waitFor({timeout: 4000});
    assert.match(await page.locator('#bookstatus').innerText(), /0\.5 с назад · наблюдение · отброшено некорректных уровней: 2/);
    assert.match(await page.locator('#bookrows').innerText(), /99/);
    assert.match(await page.locator('#tapestatus').innerText(), /последняя сделка 2\.5 с назад · отброшено некорректных исполнений: 3/);

    // The offline replay result starts on its own line, without a literal \n.
    await page.locator('#paperinput').fill('{"schema":"terminan.paper.replay.v1"}');
    await page.locator('#paperrun').click();
    await page.locator('#paperresult').filter({hasText: '"ok"'}).waitFor({timeout: 4000});
    const result = await page.locator('#paperresult').textContent();
    assert.ok(result.startsWith('OFFLINE / UNATTESTED · без торговых ордеров\n{'), result);
    assert.ok(!result.includes('\\n'));
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

test('api() gives up after its timeout and the light panels refresh on their own', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  try {
    const page = await browser.newPage();
    const errors = []; page.on('pageerror', e => errors.push(e.message));
    let research = 0;
    await page.route('http://127.0.0.1:8765/**', async route => {
      const url = new URL(route.request().url());
      if (url.pathname.startsWith('/static/')) return serveStatic(route, url);
      if (url.pathname === '/') return route.fulfill({contentType: 'text/html', body: read('index.html')});
      if (url.pathname === '/api/hang') return; // never answered
      if (url.pathname === '/api/research') research++;
      return route.fulfill({headers: GRID, json: url.pathname === '/api/instruments' ? ['BTCUSDT'] : []});
    });
    await page.clock.install();
    await page.goto('http://127.0.0.1:8765/');
  await openTab(page, 'Проверить свою идею');  // these panels live in a bottom tab of the terminal layout
    await page.locator('#research').filter({hasText: 'Нет результатов'}).waitFor({timeout: 4000});
    const message = page.evaluate(() => api('/api/hang', null, undefined, 1000).then(() => 'answered', e => e.message));
    await page.clock.runFor(1500);
    assert.equal(await message, 'Нет ответа за 1 с');
    const before = research;
    await page.clock.runFor(46000);
    for (let i = 0; i < 40 && research <= before; i++) await new Promise(r => setTimeout(r, 100));
    assert.ok(research > before, 'research re-read without a click');
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});

test('a failed monitor refresh leaves no previous fleet state on screen', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  try {
    const page = await browser.newPage();
    const errors = []; page.on('pageerror', e => errors.push(e.message));
    let down = false;
    await page.route('http://127.0.0.1:8765/**', async route => {
      const url = new URL(route.request().url());
      if (url.pathname.startsWith('/static/')) return serveStatic(route, url);
      if (url.pathname === '/monitor') return route.fulfill({contentType: 'text/html', body: read('monitor.html')});
      if (url.pathname === '/api/status') return route.fulfill({json: {control_enabled: true, control_actions: ['pause']}});
      if (url.pathname === '/api/monitor') {
        if (down) return route.fulfill({status: 503, json: {error: 'Grid unavailable'}});
        return route.fulfill({json: {runtime_state: 'PAUSED', online: 1, total: 1, source: 'grid', nodes: [],
          totals: {cpu_count: 8, cpu_pct: 5, instrument_count: 3}, database_sizes: {state: 'OK', database_bytes: 2048},
          queues: {compute_jobs: {queued: 4},
            orderbook_progress: [{symbol: 'BTCUSDT', planned: 10, saved: 4, running: 1,
              unavailable: 2, failed: 1, zip_bytes: 3 * 2 ** 30}],
            trade_archive_progress: [{symbol: 'BTCUSDT', planned: 20, saved: 15, running: 1, retry: 1, failed: 0}]}}});
      }
      return route.fulfill({json: {state: 'UNAVAILABLE'}});
    });
    await page.goto('http://127.0.0.1:8765/monitor');
    await page.locator('#fleetstate').filter({hasText: 'На паузе'}).waitFor({timeout: 4000});
    assert.equal(await page.locator('#fleetpause').isDisabled(), true);
    assert.equal(await page.locator('#fleetresume').isEnabled(), true);
    assert.equal(await page.locator('#cdb').innerText(), '2.0 KiB');
    assert.equal(await page.locator('#cbookzip').innerText(), '3.0 GiB');
    assert.match(await page.getByRole('progressbar', {name: 'ZIP стакана, BTCUSDT'}).getAttribute('aria-valuetext'), /40\s*%/);
    assert.match(await page.getByRole('progressbar', {name: 'Архивные дни сделок, BTCUSDT'}).getAttribute('aria-valuetext'), /75\s*%/);
    assert.match(await page.locator('#queues').innerText(), /Осталось 4.*в работе 1.*с ошибкой 1.*нет у биржи 2/);
    assert.match(await page.locator('#queues').innerText(), /queued: 4/);
    down = true;
    await page.locator('#reload').click();
    await page.locator('#error').filter({hasText: 'Мониторинг недоступен'}).waitFor({timeout: 4000});
    assert.equal(await page.locator('#fleetstate').innerText(), 'нет данных');
    for (const id of ['#cdb', '#cbookzip', '#ccores', '#cinstr']) assert.equal(await page.locator(id).innerText(), 'нет данных');
    assert.equal(await page.getByRole('progressbar').count(), 0);
    assert.doesNotMatch(await page.locator('#queues').innerText(), /queued/);
    assert.equal(await page.locator('#capacity').innerText(), '');
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});
