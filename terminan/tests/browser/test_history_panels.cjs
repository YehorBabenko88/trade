const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {chromium} = require('playwright-core');
const {serveStatic, openTab} = require('./terminal_helpers.js');

const strategy=ready=>({strategy_id:'legacy_grid',version:'1.0',ready,requirements:[{dataset:'candles',timeframe:'1m',ready,required:true}]});

test('history readiness, history-analysis progress and daily levels are visible and labelled', async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_PATH});
 try{
  const page=await browser.newPage({viewport:{width:390,height:844}});
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  let history={window:'history',state:'EVALUATED',analyzed_through:Date.UTC(2026,0,5,10,0,30),end_ms:Date.UTC(2026,0,5,10,0),
   frontier_reason:'archive_pending',report:{schema:'math.data.readiness.result.v1',symbol:'BTCUSDT',end_ms:Date.UTC(2026,0,5,10,0),strategies:[strategy(true)]}};
  const levels={BTCUSDT:[{day:'2026-01-04',poc:'100.5',vah:'102',val:'99',v:'1234',stale:false},
                         {day:'2026-01-03',poc:'98',vah:'99.5',val:'97',v:'10',stale:true}],ETHUSDT:[]};
  await page.route('http://127.0.0.1:8765/**',async route=>{
   const url=new URL(route.request().url());if (url.pathname.startsWith('/static/')) return serveStatic(route, url);let json=[];
   const sym=url.searchParams.get('symbol');
   if(url.pathname==='/')return route.fulfill({contentType:'text/html',body:fs.readFileSync(path.join(__dirname,'../../terminan/index.html'),'utf8')});
   if(url.pathname==='/api/instruments')json=['BTCUSDT','ETHUSDT'];
   if(url.pathname==='/api/observations')json={book:null,trades:[],coverage:'UNKNOWN',capture:{}};
   if(url.pathname==='/api/strategy-readiness')json={schema:'math.data.readiness.result.v1',symbol:sym,window:'live',end_ms:Date.UTC(2026,0,6,12,59),
     strategies:[strategy(false)],history:sym==='BTCUSDT'?history:{window:'history',state:'NOT_ANALYZED',analyzed_through:null,frontier_reason:null,report:null}};
   if(url.pathname==='/api/history-analysis')json=[
     {symbol:'BTCUSDT',analyzed_through:Date.UTC(2026,0,5,10,0),minutes:1441,frontier:null,frontier_reason:'archive_pending',updated_at:0},
     {symbol:'ETHUSDT',analyzed_through:Date.UTC(2026,0,6,11,0),minutes:20,frontier:Date.UTC(2026,0,6,12,0),frontier_reason:'recent_minutes',updated_at:0},
     {symbol:'SOLUSDT',analyzed_through:Date.UTC(2026,0,6,11,0),minutes:5,frontier:null,frontier_reason:'live_pipeline',updated_at:0},
     {symbol:'XRPUSDT',analyzed_through:Date.UTC(2026,0,1,0,0),minutes:0,frontier:null,frontier_reason:'archive_discovery_pending',updated_at:0}];
   if(url.pathname==='/api/volume-profile'){assert.equal(url.searchParams.get('days'),'7');json=levels[sym]}
   if(url.pathname==='/api/status')json={};
   if(url.pathname==='/api/logs')json={state:'SOURCE_ADAPTER_NOT_CONNECTED'};
   return route.fulfill({json,headers:{'X-Terminan-Data-Status':'grid.market.v1'}});
  });
  await page.goto('http://127.0.0.1:8765/');
  await openTab(page, 'Исследование');  // these panels live in a bottom tab of the terminal layout
  await page.waitForFunction(()=>document.querySelector('#readiness').textContent.includes('ИСТОРИЯ'));
  const readiness=await page.locator('#readiness').innerText();
  // Live stays not ready; the history hour is a separate, labelled report.
  assert.match(readiness,/^ЖИВОЕ ОКНО · 2026-01-06 12:59 UTC\nlegacy_grid @ 1.0 · НЕДОСТАТОЧНО ДАННЫХ/);
  assert.match(readiness,/ИСТОРИЯ · последний проанализированный час · до 2026-01-05 10:00 UTC · ждёт докачки архива\nlegacy_grid @ 1.0 · ДАННЫЕ ДОСТУПНЫ/);
  await page.waitForFunction(()=>document.querySelector('#historyanalysis table'));
  const analysis=await page.locator('#historyanalysis').innerText();
  for(const text of ['ждёт докачки архива','догнал историю','дальше живой поток','поиск архивов','2026-01-05 10:00 UTC','1441'])
   assert.ok(analysis.includes(text),text);
  await page.waitForFunction(()=>document.querySelector('#dailylevels table'));
  const daily=await page.locator('#dailylevels').innerText();
  assert.match(daily,/2026-01-04\s+100\.5\s+102\s+99\s+1234/);
  assert.match(daily,/2026-01-03.*устарел/);
  await page.getByRole('button',{name:'ETHUSDT',exact:true}).click();
  await page.waitForFunction(()=>document.querySelector('#readiness').textContent.includes('история ещё не проанализирована'));
  await page.waitForFunction(()=>document.querySelector('#dailylevels').textContent.includes('Нет сжатых дней для ETHUSDT'));
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
  assert.deepEqual(errors,[]);
 }finally{await browser.close()}
});
