// Run: node --test tests/browser/test_strategy_reports.cjs (needs playwright-core and CHROME_PATH).
// «Стратегии на истории»: the read-only orchestrator view lists orchestrations
// with their estimate and hypotheses, and a campaign report shows the
// contribution of each math layer, baselines, DSR / SPA and the reviews.
// Hostile strings from the API are rendered as text, never as HTML.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {chromium} = require('playwright-core');
const {ROOT, serveStatic, openTab} = require('./terminal_helpers.js');

const CID = '00000000-0000-0000-0000-000000000007';
const ORCH = {configured: true, trading_authorized: false, orchestrations: [{
  orchestration_id: 'a'.repeat(64), name: 'pilot <img src=x onerror=alert(1)>', engine: 'plain',
  status: 'AWAITING_DECISIONS', waiting: 'AWAITING_OPERATOR_DECISIONS', paused: false,
  estimate: {evaluations: 2160, core_hours: {low: 1.2, high: 18}, wall_hours: {low: 0.3, high: 4.5}, cores: 4,
    cpu_seconds_per_evaluation: {basis: 'ASSUMED_NO_MEASUREMENT'}},
  hypotheses: [
    {node: 'time_series', source: 'llm', chain: 'ts.ar_forecast', status: 'REVIEWED', verdict: 'CANDIDATE_FOR_HOLDOUT',
      campaign_id: CID, lean: null},
    {node: 'volatility', source: 'node', chain: 'vol.ewma > ts.ar_forecast', status: 'REJECTED', verdict: null,
      campaign_id: null, lean: 'UNAVAILABLE'}]}]};
const REPORT = {schema: 'grid.research.campaign.report.v1', campaign_id: CID, status: 'DONE', verdict: 'CANDIDATE_FOR_HOLDOUT',
  hypothesis: {chain_label: 'ts.ar_forecast', name: 'orc.llm.x'},
  contribution: {full: {net_pnl: 812.5, trades: 300, sharpe_annual_mean: 3.1, groups: 2},
    layers: [{variant: 'replace:ts.ar_forecast->momentum', kind: 'simple_baseline_substitute',
      risk_matched_contribution_annual_mean: 0.4211, positive_groups: 2, groups: 2, by_regime: {calm: 0.3, trend: 0.5}}],
    baselines: [{baseline: 'buy_and_hold_vol', risk_matched_excess_annual_mean: 0.6, positive_groups: 2, groups: 2}]},
  statistics: {dsr_median: 0.991, spa_p_median: 0.002, lineage_attempts: 5},
  reviews: {statistical: {passed: true, reasons: []}, execution: {passed: true, reasons: [], flags: ['RELIES_ON_BOUNDED_SPREAD_ASSUMPTION']}},
  holdout: 'SEALED (campaign folds never reveal the final holdout)', trading_authorized: false};

test('orchestrator campaigns and the layer-contribution report are shown read-only', async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_PATH});
  const errors = [], posts = [];
  try {
    const page = await browser.newPage({viewport: {width: 1400, height: 1000}});
    page.on('pageerror', e => errors.push(e.message));
    page.on('dialog', d => { errors.push('dialog ' + d.message()); d.dismiss(); });
    await page.route('http://127.0.0.1:8765/**', async route => {
      const req = route.request(), url = new URL(req.url());
      if (req.method() !== 'GET') posts.push(url.pathname);
      if (url.pathname === '/') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8')});
      if (url.pathname.startsWith('/static/')) return serveStatic(route, url);
      if (url.pathname === '/api/research/orchestrations') return route.fulfill({json: ORCH});
      if (url.pathname === '/api/research/campaign-report') {
        assert.equal(url.searchParams.get('id'), CID);
        return route.fulfill({json: REPORT});
      }
      if (url.pathname === '/api/paper/strategies') return route.fulfill({json: {schema: 'grid.paper.v1', simulation: true, runs: []}});
      if (url.pathname === '/api/status') return route.fulfill({json: {}});
      if (url.pathname === '/api/logs') return route.fulfill({json: {state: 'SOURCE_ADAPTER_NOT_CONNECTED'}});
      return route.fulfill({json: []});
    });
    await page.goto('http://127.0.0.1:8765/');
    await openTab(page, 'Стратегии на истории');
    const root = page.locator('#orchestrator-reports');
    await root.locator('table').waitFor({timeout: 5000});
    const text = await root.innerText();
    assert.match(text, /pilot <img src=x onerror=alert\(1\)>/);
    assert.equal(await root.locator('img').count(), 0);
    assert.match(text, /Оценок 2160/);
    assert.match(text, /ждёт решений оператора/);
    assert.match(text, /кандидат на holdout/);
    assert.equal(await root.getByRole('button', {name: 'Отчёт'}).count(), 1);
    await root.getByRole('button', {name: 'Отчёт'}).click();
    await root.locator('.orc-report table').first().waitFor({timeout: 5000});
    const rep = await root.locator('.orc-report').innerText();
    assert.match(rep, /replace:ts\.ar_forecast->momentum/);
    assert.match(rep, /замена простым momentum/);
    assert.match(rep, /0\.4211/);
    assert.match(rep, /calm: 0\.3000/);
    assert.match(rep, /buy_and_hold_vol/);
    assert.match(rep, /DSR \(медиана\) 0\.991/);
    assert.match(rep, /RELIES_ON_BOUNDED_SPREAD_ASSUMPTION/);
    assert.match(rep, /SEALED/);
    assert.deepEqual(posts, []);
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
});
