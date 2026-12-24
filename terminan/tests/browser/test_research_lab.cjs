// Run: node --test tests/browser/test_research_lab.cjs (needs playwright-core and CHROME_PATH).
// Research lab: Shift + drag in the 3D view selects points of the current
// mode, the selection panel summarises them, "send to tray" puts a
// math.geometry.region.v1 region into the lab tray, and lab actions post the
// region to /api/lab/* with the lab header. LAB_SCREENSHOT_DIR=<dir> saves
// screenshots.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {chromium} = require('playwright-core');
const {openTab} = require('./terminal_helpers.js');

const ROOT = path.join(__dirname, '../../terminan');
const GRID = {'X-Terminan-Data-Status': 'grid.market.v1'};
const END = Date.UTC(2026, 0, 6, 12, 0);

function geometryView(endMs) {
  const n = 160, points = [], times = [];
  for (let i = 0; i < n; i++) {
    const t = i / 9;
    points.push([Math.cos(t) * (1 + 0.2 * Math.sin(t / 3)), Math.sin(t) * 0.9, 0.4 * Math.sin(2 * t)]);
    times.push(endMs - (n - 1 - i) * 60000);
  }
  const T = 24, P = 16, volume = [], delta = [];
  for (let i = 0; i < T; i++) {
    volume.push([]); delta.push([]);
    for (let j = 0; j < P; j++) {
      const v = Math.exp(-((j - 8 - 3 * Math.sin(i / 5)) ** 2) / 8) * (2 + Math.sin(i));
      volume[i].push(v); delta[i].push(v * Math.sin(i / 3 + j / 4));
    }
  }
  const pathPts = Array.from({length: 120}, (_, i) => [i / 119, 0.5 + 0.4 * Math.sin(i / 14)]);
  return {
    schema: 'terminan.geometry.v1', symbol: 'BTCUSDT', source: 'MATH_ANALYZE', label: 'RESEARCH_DIAGNOSTIC',
    decision_use: 'FORBIDDEN', available: [endMs],
    result: {
      schema: 'math.geometry.result.v1', label: 'RESEARCH_DIAGNOSTIC', decision_use: 'FORBIDDEN',
      execution_authority: false, trading_authorized: false, readiness_input: false,
      status: 'OK', symbol: 'BTCUSDT', end_ms: endMs, params: {window: 120}, input_sha256: 'a'.repeat(64),
      window: {start_ms: endMs - 119 * 60000, end_ms: endMs, minutes: 120, points: 120, filled_minutes: 0},
      series: {kind: 'log_close'},
      embedding: {tau: 9, tau_method: 'ACF_BELOW_1_OVER_E', dimension: 3, fnn_fractions: [0.8, 0.2, 0.05], points, times},
      algebraic: {curve2d: null, surface3d: null},
      ssa: {embedding_window: 48, rank_gap: 2, rank_energy: {energy_90: 3, energy_99: 12}, recurrence: {}},
      shapes: {path: pathPts, price_low: 95000, price_span: 2000, swings: [], hull: null, swing_hull: null,
        circle: null, ellipse_polyline: null, conic: null, support: null, resistance: null, pencil: {lines: []}},
      topology: {landmarks: 40, h1_count: 3, h1_max_persistence_rel: 0.4},
      volume_surface: {time_bins: T, price_bins: P, has_delta: true, volume, delta, bin_minutes: 5,
        start_ms: endMs - 119 * 60000, price_low: 95000, price_high: 97000},
    },
  };
}

const SIMILAR = {
  schema: 'math.geometry.compose.result.v1', label: 'RESEARCH_DIAGNOSTIC', decision_use: 'FORBIDDEN', qualified: false,
  trading_authorized: false, results: [{op: 'similar', region: 0, symbol: 'BTCUSDT', timeframe: '1m', as_of_ms: END + 60000,
    status: 'OK', query_bars: 40, horizon_bars: 4, candidates: 800,
    matches: [{start_ms: END - 9e6, end_ms: END - 8e6, distance: 0.31, forward_return_bps: 12.5}],
    forward: {count: 1, mean: 12.5, median: 12.5, share_positive: 1}, baseline: {count: 800, mean: 0.4, share_positive: 0.51}}],
};

test('Shift + drag selects 3D points and the lab tray shows the region', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH,
    args: ['--enable-unsafe-swiftshader', '--use-angle=swiftshader']});
  const page = await browser.newPage({viewport: {width: 1400, height: 1000}});
  const errors = [], posts = [];
  page.on('pageerror', e => errors.push(e.message));
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
  await page.route('http://127.0.0.1:8765/**', async route => {
    const req = route.request(), url = new URL(req.url());
    if (url.pathname === '/') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8')});
    if (url.pathname.startsWith('/static/')) {
      const file = path.join(ROOT, url.pathname);
      assert.ok(file.startsWith(path.join(ROOT, 'static')));
      return route.fulfill({contentType: 'text/javascript', body: fs.readFileSync(file)});
    }
    if (url.pathname === '/api/geometry') return route.fulfill({json: geometryView(END)});
    if (url.pathname.startsWith('/api/lab/') && req.method() === 'POST') {
      posts.push({path: url.pathname, header: req.headers()['x-terminan-lab'], body: req.postDataJSON()});
      if (url.pathname === '/api/lab/compose') return route.fulfill({json: SIMILAR});
      if (url.pathname === '/api/lab/ask-claude') return route.fulfill({json: {mode: 'PROMPT_ONLY', model: 'claude-opus-5-6',
        prompt_markdown: '# Research request\nregion 0 …', reply_schema: {type: 'object'}}});
      return route.fulfill({status: 404, json: {error: 'UNKNOWN_LAB_ACTION'}});
    }
    let json = [];
    if (url.pathname === '/api/instruments') json = ['BTCUSDT'];
    if (url.pathname === '/api/observations') json = {book: null, trades: [], coverage: 'UNKNOWN', capture: {}};
    if (url.pathname === '/api/status') json = {};
    if (url.pathname === '/api/logs') json = {state: 'SOURCE_ADAPTER_NOT_CONNECTED'};
    if (url.pathname === '/api/strategy-readiness') json = {strategies: []};
    return route.fulfill({json, headers: GRID});
  });
  const dir = process.env.LAB_SCREENSHOT_DIR;
  const shot = async (name, locator) => {
    if (!dir) return;
    fs.mkdirSync(dir, {recursive: true});
    await page.waitForTimeout(250);
    await (locator || page.locator('#geo-view')).screenshot({path: path.join(dir, name + '.png')});
  };
  try {
    await page.goto('http://127.0.0.1:8765/');
    await page.waitForFunction(() => window.TradeLab && document.querySelector('#lab-root .trade-lab'));
    assert.equal(await page.locator('.lab-tray li[data-region]').count(), 0);
    await openTab(page, 'Исследование');  // the lab and 3D live in a bottom tab of the terminal layout
    await page.getByRole('button', {name: 'Открыть 3D'}).click();
    await page.waitForFunction(() => document.querySelector('#geo-summary').textContent.includes('ИССЛЕДОВАНИЕ'));
    const renderer = await page.locator('#geo-view').getAttribute('data-renderer');
    assert.equal(renderer, 'webgl', 'this test needs WebGL (swiftshader)');
    await page.locator('#geo-view').scrollIntoViewIfNeeded();
    let box = await page.locator('#geo-view').boundingBox();
    const camera = () => page.evaluate(() => geo.viewer.camera.position.toArray().map(v => v.toFixed(4)).join());
    const cameraBefore = await camera();
    await page.keyboard.down('Shift');
    await page.mouse.move(box.x + box.width * 0.2, box.y + box.height * 0.15);
    await page.mouse.down();
    await page.mouse.move(box.x + box.width * 0.55, box.y + box.height * 0.85, {steps: 10});
    await page.mouse.up();
    await page.keyboard.up('Shift');
    const panel = page.locator('.geo-select-panel');
    assert.equal(await camera(), cameraBefore, 'Shift + drag must not orbit');
    await panel.waitFor({state: 'visible'});
    const text = await panel.innerText();
    assert.match(text, /ВЫДЕЛЕНИЕ · траектория Такенса/);
    const count = Number(/точек: (\d+)/.exec(text)[1]);
    assert.ok(count > 5 && count < 160, text);
    assert.match(text, /цена: 9\d[\d.]+ – 9\d[\d.]+/);
    await shot('selection-trajectory');
    await panel.getByRole('button', {name: 'В лоток лаборатории'}).click();
    const item = page.locator('.lab-tray li[data-region]');
    await item.waitFor();
    assert.match(await item.innerText(), /BTCUSDT trajectory/);
    assert.match(await item.innerText(), new RegExp(count + ' точ.'));
    const stored = await page.evaluate(() => JSON.parse(localStorage.getItem('tradeLab.regions.v1')));
    assert.equal(stored.length, 1);
    assert.equal(stored[0].schema, 'math.geometry.region.v1');
    assert.equal(stored[0].window_end_ms, END);
    assert.equal(stored[0].points.length, stored[0].point_times.length);
    assert.ok(stored[0].open_times.every((t, i, a) => t <= END && (i === 0 || a[i - 1] < t)));
    assert.equal(window_api_regions(await page.evaluate(() => window.TradeLab.regions())), 1);
    // A lab action posts the region with the lab header and shows the result.
    await page.getByRole('button', {name: 'Похожие в истории'}).click();
    await page.waitForFunction(() => document.querySelector('.lab-out').textContent.includes('после похожих'));
    assert.equal(posts[0].path, '/api/lab/compose');
    assert.equal(posts[0].header, '1');
    assert.equal(posts[0].body.ops[0].op, 'similar');
    assert.equal(posts[0].body.regions[0].id, stored[0].id);
    assert.ok(!('_selected' in posts[0].body.regions[0]));
    await shot('lab-similar', page.locator('#lab-root'));
    // Claude without a key: the prompt comes back for copying.
    await page.getByRole('button', {name: 'Спросить Claude'}).click();
    await page.waitForFunction(() => document.querySelector('.lab-out').textContent.includes('ANTHROPIC_API_KEY'));
    // Volume mode selection also works (surface vertices with prices).
    await page.selectOption('#geo-mode', 'volume');
    await page.locator('#geo-view').scrollIntoViewIfNeeded();
    box = await page.locator('#geo-view').boundingBox();
    await page.keyboard.down('Shift');
    await page.mouse.move(box.x + box.width * 0.15, box.y + box.height * 0.15);
    await page.mouse.down();
    await page.mouse.move(box.x + box.width * 0.85, box.y + box.height * 0.85, {steps: 6});
    await page.mouse.up();
    await page.keyboard.up('Shift');
    await panel.waitFor({state: 'visible'});
    assert.match(await panel.innerText(), /объём/);
    await shot('selection-volume');
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

function window_api_regions(list) { return Array.isArray(list) ? list.length : -1; }
