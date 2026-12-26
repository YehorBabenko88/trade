const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {chromium} = require('playwright-core');
const {serveStatic, openTab} = require('./terminal_helpers.js');

test('persisted depth, tape, completeness and offline snapshot are visible', async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH});
 try{
  const page=await browser.newPage({viewport:{width:390,height:844}});
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  let stale=false;let tape={coverage:'CONTINUOUS',capture:{reason:null,covered_until_ms:Date.UTC(2026,0,1,12,30,5)}};
  let holdBtc=false;
  await page.route('http://127.0.0.1:8765/**',async route=>{
   const url=new URL(route.request().url());if (url.pathname.startsWith('/static/')) return serveStatic(route, url);let json=[];
   if(url.pathname==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync(path.join(__dirname,'../../terminan/index.html'),'utf8')});
   if(url.pathname==='/api/instruments')json=['BTCUSDT','ETHUSDT'];
   if(url.pathname==='/api/observations'){
    const btc=url.searchParams.get('symbol')==='BTCUSDT';
    if(btc&&holdBtc)return;
    json={book:{t:Date.now()-(stale&&btc?60000:0),bids:[[btc?'99':'199','2']],asks:[['201','3']]},trades:[{t:Date.now(),side:'Buy',p:'100',v:'1'}],truncated:true,...tape};
   }
   if(url.pathname==='/api/strategy-readiness')json={strategies:[{strategy_id:'legacy_grid',version:'1.0',ready:false,requirements:[{dataset:'candles',timeframe:'1m',ready:false,required:true}]}]};
   if(url.pathname==='/api/paper-input')json={coverage:'UNKNOWN',truncated:true,request:{schema:'terminan.paper.replay.v1',events:[]}};
   if(url.pathname==='/api/status')json={};
   if(url.pathname==='/api/logs')json={state:'SOURCE_ADAPTER_NOT_CONNECTED'};
   return route.fulfill({json,headers:{'X-Terminan-Data-Status':'grid.market.v1'}});
  });
  await page.goto('http://127.0.0.1:8765/');
  await openTab(page, 'Исследование');  // these panels live in a bottom tab of the terminal layout
  await page.waitForFunction(()=>document.querySelector('#bookrows').textContent.includes('99'));
  await page.locator('#bookrows .tape-dot.buy').filter({hasText:'1'}).waitFor();
  await page.locator('#tapepane summary').click();
  assert.match(await page.locator('#taperows').innerText(),/Buy 1 @ 100/);
  await page.waitForFunction(()=>document.querySelector('#readiness').textContent.includes('НЕДОСТАТОЧНО'));
  await page.waitForFunction(()=>document.querySelector('#tapestatus').textContent.includes('непрерывна'));
  assert.match(await page.locator('#tapestatus').innerText(),/до 12:30:05 · новые симулятивные позиции разрешены/);
  tape={coverage:'GAP',capture:{reason:'missing_batches',covered_until_ms:null}};
  await page.evaluate(()=>refreshObservations());
  await page.waitForFunction(()=>document.querySelector('#tapestatus').textContent.includes('РАЗРЫВ'));
  assert.match(await page.locator('#tapestatus').innerText(),/потеряны партии сделок.*заблокированы/);
  await page.locator('#paperload').click();
  await page.waitForFunction(()=>document.querySelector('#paperinput').value.includes('terminan.paper.replay.v1'));
  assert.match(await page.locator('#paperresult').innerText(),/непрерывность неизвестна/);
  stale=true;await page.evaluate(()=>refreshObservations());
  // A stale book is not silently mixed with live data: greyed out, every row marked stale, a banner says УСТАРЕЛ.
  await page.locator('#bookrows .ladder-stale').filter({hasText:'СТАКАН УСТАРЕЛ'}).waitFor();
  assert.ok(await page.locator('#bookrows .ladder-body.stale').count()===1);
  assert.equal(await page.locator('#bookrows .ladder-row:not([hidden]):not(.stale)').count(),0);
  assert.match(await page.locator('#bookstatus').innerText(),/УСТАРЕЛ/);
  holdBtc=true;
  const pending=page.waitForRequest(r=>r.url().includes('/api/observations?symbol=BTCUSDT'));
  await page.evaluate(()=>{void refreshObservations()});
  await pending;
  await page.getByRole('button',{name:'ETHUSDT',exact:true}).click();
  await page.waitForFunction(()=>document.querySelector('#bookrows').textContent.includes('199'),null,{timeout:2500});
  await page.locator('#tf').selectOption('30m');
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  assert.deepEqual(errors,[]);
 }finally{await browser.close()}
});
