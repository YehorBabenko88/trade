// Requires playwright-core and CHROME_PATH pointing to an installed Chromium.
// Run from the repository root with node --test tests/browser/test_grid_source.cjs.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const { chromium } = require('playwright-core');
const {serveStatic, openTab} = require('./terminal_helpers.js');

test('the terminal shows Grid data, candle POC and fails closed on unmarked data', async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH });
  try {
    const page = await browser.newPage();
    const pageErrors = [];
    page.on('pageerror', error => pageErrors.push(error.message));
    const html = fs.readFileSync(path.join(__dirname, '../../terminan/index.html'), 'utf8');
    const base = { producer: 'bybit-cluster-grid', api: 'grid.market.v1', live_l2: false,
                   execution_authority: false };
    let reply = { ...base, connection: 'NOT_CONFIGURED', instruments: 0 };
    let release;
    let marked = true;
    let pauseCandle = null;
    await page.route('http://127.0.0.1:8765/**', async route => {
      const url = new URL(route.request().url());
      if (url.pathname.startsWith('/static/')) return serveStatic(route, url);
      if (url.pathname === '/') {
        await route.fulfill({ contentType: 'text/html', body: html });
      } else if (url.pathname === '/api/grid/source') {
        if (reply instanceof Promise) await reply;
        if (reply === null) await route.abort();
        else await route.fulfill({ json: reply });
      } else if (url.pathname === '/api/instruments' || url.pathname === '/api/candles') {
        const headers = marked ? { 'X-Terminan-Data-Status': 'grid.market.v1' } : {};
        const candle = { t: 0, o: '100', h: '110', l: '90', c: '105', poc: '101', complete: true };
        if (url.pathname === '/api/candles' && url.searchParams.get('timeframe') === '1m' && pauseCandle) {
          await pauseCandle;
        }
        const rows = url.pathname === '/api/instruments' ? ['BTCUSDT'] :
          url.searchParams.get('timeframe') === '5m'
            ? [candle, { ...candle, t: 300000, complete: false }] : [candle];
        await route.fulfill({ headers, json: rows });
      } else if (url.pathname === '/api/levels') {
        await route.fulfill({ json: [{ timeframe: '1h', side: 'high', price: 108, origin_ms: 0, confirmed_ms: 3600000 }] });
      } else {
        await route.fulfill({ json: url.pathname === '/api/status' ? {} : [] });
      }
    });
    const goto = () => page.goto('http://127.0.0.1:8765/');
    const waitForState = state => page.locator(`#grid-quality[data-state="${state}"]`).waitFor({
      timeout: 4000,
    });
    await goto();
  await openTab(page, 'Источник данных');  // these panels live in a bottom tab of the terminal layout
    await waitForState('unavailable');
    assert.match(await page.locator('#grid-quality').innerText(), /TERMINAN_GRID_URL/);
    await page.locator('#chartmsg').filter({ hasText: 'grid.market.v1' }).waitFor({ timeout: 4000 });
    assert.match(await page.locator('#chartmsg').innerText(), /POC/);
    assert.match(await page.locator('#levels').innerText(), /1 активных уровней/);
    // The candle's POC is drawn as a yellow mark on the canvas.
    const yellow = await page.evaluate(() => {
      const c = document.getElementById('chart');
      const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
      for (let i = 0; i < d.length; i += 4) if (d[i] === 0xf2 && d[i + 1] === 0xd1 && d[i + 2] === 0x4b) return true;
      return false;
    });
    assert.equal(yellow, true);
    marked = false;
    await page.locator('#refresh').click();
    await page.locator('#error').filter({ hasText: 'Происхождение данных не указано' }).waitFor({ timeout: 4000 });
    marked = true;
    let resumeCandle;
    pauseCandle = new Promise(resolve => { resumeCandle = resolve; });
    const oldCandle = event => new URL(event.url()).searchParams.get('timeframe') === '1m';
    const oldest = page.waitForRequest(oldCandle, { timeout: 4000 });
    await page.locator('#refresh').click();
    await oldest;
    // The superseded 1m request may be cancelled by the page (AbortController)
    // as soon as 5m is selected, or still answer later; either way it must not
    // replace the current chart.
    let staleDone;
    const staleSettled = new Promise(resolve => { staleDone = resolve; });
    const onStale = event => { if (oldCandle(event.request ? event.request() : event)) staleDone(); };
    page.on('response', onStale);
    page.on('requestfailed', onStale);
    await page.locator('#tf').selectOption('5m');
    const currentChart = page.locator('#chartmsg').filter({ hasText: '2 свечей' });
    await currentChart.waitFor({ timeout: 4000 });
    assert.match(await page.locator('#chartmsg').innerText(), /не закрыта/);
    resumeCandle();
    pauseCandle = null;
    await Promise.race([staleSettled, new Promise((_, reject) =>
      setTimeout(() => reject(new Error('stale 1m request neither answered nor cancelled')), 4000))]);
    page.off('response', onStale);
    page.off('requestfailed', onStale);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.equal(await currentChart.count(), 1);

    const button = page.getByRole('button', { name: 'Проверить Grid' });
    reply = { ...base, connection: 'CONNECTED', instruments: 7 };
    await button.focus();
    await page.keyboard.press('Enter');
    await waitForState('connected');
    assert.match(await page.locator('#grid-quality').innerText(), /7 инструментов/);

    reply = new Promise(resolve => { release = resolve; });
    await button.click();
    await waitForState('checking');
    assert.equal(await button.isDisabled(), true);
    reply = { ...base, connection: 'UNAVAILABLE', instruments: 0 };
    release();
    await waitForState('unavailable');

    reply = null;
    await button.click();
    await waitForState('unavailable');
    assert.equal(await button.isEnabled(), true);
    assert.deepEqual(pageErrors, []);
  } finally {
    await browser.close();
  }
});
