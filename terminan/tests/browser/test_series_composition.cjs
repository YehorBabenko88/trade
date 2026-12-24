const assert=require('node:assert/strict');
const {test}=require('node:test');
const {chromium}=require('playwright-core');
const {serveStatic, openTab} = require('./terminal_helpers.js');
const fs=require('node:fs');const path=require('node:path');
test('stored autonomous composition exposes OOS and source lineage',async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH});
 try{
  const page=await browser.newPage({viewport:{width:390,height:844}});const errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  await page.route('http://127.0.0.1:8765/**',async route=>{
   const url=new URL(route.request().url());if (url.pathname.startsWith('/static/')) return serveStatic(route, url);let json=[];
   if(url.pathname==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync(path.join(__dirname,'../../terminan/index.html'),'utf8')});
   if(url.pathname==='/api/instruments')json=['BTCUSDT'];
   if(url.pathname==='/api/status')json={};
   if(url.pathname==='/api/logs')json={events:[]};
   if(url.pathname==='/api/series-research')json={state:'READY',result:{source_sha256:'a'.repeat(64),as_of_ms:600000,
    trial_count:18,correction:'BONFERRONI_OVER_PLANNED_EXPERIMENTS',runs:[{symbol:'BTCUSDT',timeframe:'1m',
    selected_method:'curvature_cycle',status:'NO_PREDICTIVE_EVIDENCE',corrected_p_value:1,graph:[],
    forecast:{return_bps:.5,target_end_ms:660000}}]}};
   return route.fulfill({json,headers:{'X-Terminan-Data-Status':'grid.market.v1'}});
  });
  await page.goto('http://127.0.0.1:8765/');
  await openTab(page, 'Исследование');  // these panels live in a bottom tab of the terminal layout
  await page.waitForFunction(()=>document.querySelector('#compositionruns').textContent.includes('curvature_cycle'));
  assert.match(await page.locator('#compositionstatus').innerText(),/BONFERRONI/);
  assert.match(await page.locator('#compositionruns').innerText(),/NO_PREDICTIVE_EVIDENCE/);
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  assert.deepEqual(errors,[]);
 }finally{await browser.close()}
});
