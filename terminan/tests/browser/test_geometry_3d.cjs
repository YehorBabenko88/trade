// Run: node --test tests/browser/test_geometry_3d.cjs (needs playwright-core and CHROME_PATH).
// The 3D research view: three.js loads only when opened, a WebGL canvas
// renders (or the text fallback appears without WebGL), modes and the
// window slider work, closing disposes the viewer, and nothing logs an error.
// GEO_SCREENSHOT_DIR=<dir> saves a screenshot of every mode.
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
  const vertices = [], triangles = [];
  for (let a = 0; a <= 12; a++) for (let b = 0; b <= 12; b++) {
    const u = a / 12 * Math.PI, v = b / 12 * 2 * Math.PI;
    vertices.push([1.2 * Math.sin(u) * Math.cos(v), 1.0 * Math.sin(u) * Math.sin(v), 0.5 * Math.cos(u)]);
  }
  for (let a = 0; a < 12; a++) for (let b = 0; b < 12; b++) {
    const k = a * 13 + b;
    triangles.push([k, k + 13, k + 1], [k + 13, k + 14, k + 1]);
  }
  const T = 24, P = 16, volume = [], delta = [];
  for (let i = 0; i < T; i++) {
    volume.push([]); delta.push([]);
    for (let j = 0; j < P; j++) {
      const v = Math.exp(-((j - 8 - 3 * Math.sin(i / 5)) ** 2) / 8) * (2 + Math.sin(i));
      volume[i].push(v); delta[i].push(v * Math.sin(i / 3 + j / 4));
    }
  }
  const pathPts = Array.from({length: 120}, (_, i) => [i / 119, 0.5 + 0.4 * Math.sin(i / 14) * Math.exp(-i / 200)]);
  return {
    schema: 'terminan.geometry.v1', symbol: 'BTCUSDT', source: 'MATH_ANALYZE', label: 'RESEARCH_DIAGNOSTIC',
    decision_use: 'FORBIDDEN', available: [endMs - 600000, endMs - 300000, endMs],
    result: {
      schema: 'math.geometry.result.v1', label: 'RESEARCH_DIAGNOSTIC', decision_use: 'FORBIDDEN',
      execution_authority: false, trading_authorized: false, readiness_input: false,
      status: 'OK', symbol: 'BTCUSDT', end_ms: endMs,
      window: {start_ms: endMs - 119 * 60000, end_ms: endMs, minutes: 120, points: 120, filled_minutes: 0},
      embedding: {tau: 9, tau_method: 'ACF_BELOW_1_OVER_E', dimension: 3, fnn_fractions: [0.8, 0.2, 0.05],
        points, times},
      algebraic: {curve2d: {degree: 2, sampson_rms: 0.08, numerical_rank: 6, singular_values: [1, 1, 1, 1, 1, 1]},
        surface3d: {degree: 2, sampson_rms: 0.1, mesh: {vertices, triangles, truncated: false}}},
      ssa: {embedding_window: 48, rank_gap: 2, rank_energy: {energy_90: 3, energy_99: 12},
        recurrence: {insample_residual_rel: 0.2, holdout_residual_rel: 0.5}},
      shapes: {path: pathPts, swings: [{index: 10, kind: 'high', x: 0.08, y: 0.86}, {index: 50, kind: 'low', x: 0.42, y: 0.2}],
        hull: {vertices: [[0, 0.5], [0.4, 0.15], [1, 0.45], [0.1, 0.9]]},
        swing_hull: null, circle: {centre: [0.5, 0.5], radius: 0.35, residual_rel: 0.1, arc_degrees: 200},
        ellipse_polyline: Array.from({length: 65}, (_, k) => [0.5 + 0.4 * Math.cos(k / 64 * 2 * Math.PI), 0.5 + 0.2 * Math.sin(k / 64 * 2 * Math.PI)]),
        conic: {type: 'ELLIPSE'}, support: {slope: 0.1, intercept: 0.2, r2: 0.7}, resistance: {slope: -0.2, intercept: 0.9, r2: 0.6},
        pencil: {lines: [{from: [0.08, 0.86], to: [0.6, 0.7], slope: -0.3, touches: 2}]}},
      topology: {landmarks: 40, h1_count: 3, h1_max_persistence_rel: 0.4},
      volume_surface: {time_bins: T, price_bins: P, has_delta: true, volume, delta},
    },
  };
}

async function openTerminan(launchArgs) {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH, args: launchArgs});
  const page = await browser.newPage({viewport: {width: 1400, height: 1000}});
  const errors = [], vendor = [], geometry = [];
  page.on('pageerror', e => errors.push(e.message));
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
  await page.route('http://127.0.0.1:8765/**', async route => {
    const url = new URL(route.request().url());
    if (url.pathname === '/') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8')});
    if (url.pathname.startsWith('/static/')) {
      if (url.pathname.startsWith('/static/vendor/')) vendor.push(url.pathname);
      const file = path.join(ROOT, url.pathname);
      assert.ok(file.startsWith(path.join(ROOT, 'static')));
      return route.fulfill({contentType: 'text/javascript', body: fs.readFileSync(file)});
    }
    if (url.pathname === '/api/geometry') {
      geometry.push(url.searchParams.get('end_ms'));
      const end = url.searchParams.get('end_ms');
      return route.fulfill({json: geometryView(end ? Number(end) : END)});
    }
    let json = [];
    if (url.pathname === '/api/instruments') json = ['BTCUSDT'];
    if (url.pathname === '/api/observations') json = {book: null, trades: [], coverage: 'UNKNOWN', capture: {}};
    if (url.pathname === '/api/status') json = {};
    if (url.pathname === '/api/logs') json = {state: 'SOURCE_ADAPTER_NOT_CONNECTED'};
    if (url.pathname === '/api/strategy-readiness') json = {strategies: []};
    return route.fulfill({json, headers: GRID});
  });
  await page.goto('http://127.0.0.1:8765/');
  await openTab(page, 'Исследование');  // these panels live in a bottom tab of the terminal layout
  await page.waitForFunction(() => document.querySelector('#readiness').textContent !== 'Проверка...');
  return {browser, page, errors, vendor, geometry};
}

async function shot(page, name) {
  const dir = process.env.GEO_SCREENSHOT_DIR;
  if (!dir) return;
  fs.mkdirSync(dir, {recursive: true});
  await page.waitForTimeout(250);
  await page.locator('#geo-view').screenshot({path: path.join(dir, name + '.png')});
}

test('3D view loads three.js lazily, renders every mode and disposes cleanly', async () => {
  const {browser, page, errors, vendor, geometry} = await openTerminan(['--enable-unsafe-swiftshader', '--use-angle=swiftshader']);
  try {
    assert.deepEqual(vendor, [], 'three.js must not load with the page');
    assert.equal(await page.locator('#geo-view').isHidden(), true);
    await page.getByRole('button', {name: 'Открыть 3D'}).click();
    await page.waitForFunction(() => document.querySelector('#geo-view').dataset.renderer);
    await page.waitForFunction(() => document.querySelector('#geo-summary').textContent.includes('ИССЛЕДОВАНИЕ'));
    const renderer = await page.locator('#geo-view').getAttribute('data-renderer');
    assert.ok(vendor.includes('/static/vendor/three/three.module.js'));
    assert.ok(vendor.includes('/static/vendor/three/OrbitControls.js'));
    const summary = await page.locator('#geo-summary').innerText();
    assert.match(summary, /не влияет на торговлю, симуляцию и готовность/);
    assert.match(summary, /τ = 9 мин/);
    if (renderer === 'webgl') {
      const size = await page.locator('#geo-view canvas').evaluate(c => [c.width, c.height, c.clientWidth]);
      assert.ok(size[0] > 100 && size[1] > 100, String(size));
      assert.ok(size[0] <= size[2] * 2 + 1, 'devicePixelRatio is capped at 2');
      await shot(page, 'trajectory');
      for (const mode of ['volume', 'shapes', 'trajectory']) {
        await page.selectOption('#geo-mode', mode);
        await shot(page, mode + '-mode');
      }
      // Orbit interaction re-renders without errors.
      const box = await page.locator('#geo-view canvas').boundingBox();
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.down();
      await page.mouse.move(box.x + box.width / 2 + 120, box.y + box.height / 2 + 30, {steps: 8});
      await page.mouse.up();
      await page.mouse.wheel(0, -200);
      await shot(page, 'orbit');
    } else {
      assert.match(await page.locator('#geo-view').innerText(), /WebGL недоступен/);
    }
    // The window slider reads an earlier (precomputed) window.
    await page.locator('#geo-window').evaluate(s => { s.value = '0'; s.dispatchEvent(new Event('change')); });
    await page.waitForFunction(() => document.querySelector('#geo-when').textContent.startsWith('11:50'));
    assert.equal(geometry.at(-1), String(END - 600000));
    // Close (dispose) and reopen.
    await page.getByRole('button', {name: 'Закрыть 3D'}).click();
    assert.equal(await page.locator('#geo-view canvas').count(), 0);
    await page.getByRole('button', {name: 'Открыть 3D'}).click();
    await page.waitForFunction(() => document.querySelector('#geo-summary').textContent.includes('ИССЛЕДОВАНИЕ'));
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});

test('without WebGL the 3D view shows the text fallback', async () => {
  const {browser, page, errors} = await openTerminan(['--disable-webgl', '--disable-webgl2', '--disable-3d-apis']);
  try {
    await page.getByRole('button', {name: 'Открыть 3D'}).click();
    await page.waitForFunction(() => document.querySelector('#geo-view').dataset.renderer === 'fallback');
    assert.match(await page.locator('#geo-view').innerText(), /WebGL недоступен/);
    await page.waitForFunction(() => document.querySelector('#geo-summary').textContent.includes('SSA'));
    await page.selectOption('#geo-mode', 'volume');
    assert.equal(await page.locator('#geo-view canvas').count(), 0);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
});
