import test from 'node:test';
import assert from 'node:assert/strict';
import {projectTrade, eventsBetween, createReplay} from '../../terminan/static/strategy_replay.js';

const trade = {id:'a', entry_ms:120, exit_ms:350, entry_price:10, exit_price:12, side:'LONG',
  net_pnl:2, net_pct:20, fee:.1, gross_pnl:2.1, holding_ms:230, exit_reason:'TP',
  take_profit:12, stop_loss:9, shape:{lines:[]}, signal:'known signal'};

test('projection reveals entries, exits and results only at their actual times', () => {
  assert.equal(projectTrade(trade,119),null);
  const open = projectTrade(trade,120);
  for (const k of ['exit_ms','exit_price','net_pnl','net_pct','fee','gross_pnl','holding_ms','take_profit','stop_loss']) assert.equal(open[k],null,k);
  assert.equal(open.exit_reason,'OPEN');
  assert.equal(open.signal,'known signal');
  assert.equal(open.shape,undefined);
  assert.equal(projectTrade(trade,350).net_pnl,2);
  assert.equal(trade.exit_reason,'TP'); // immutable source
});

test('simultaneous events have stable ordering, and no future event leaks', () => {
  const b = {...trade,id:'b',entry_ms:350,exit_ms:400};
  assert.deepEqual(eventsBetween([b,trade],119,350).map(e=>[e.t,e.kind,e.trade.id]),
    [[120,'entry','a'],[350,'exit','a'],[350,'entry','b']]);
});

test('steps show closed bars, preserve gaps, rewind without future trades and stop at end', async () => {
  const calls=[], snapshots=[];
  const r=createReplay({load:async q=>{calls.push(q);return {complete:true,start_ms:q.start_ms,end_ms:q.end_ms,
    candles:[{t:0},{t:100},{t:300}],trades:[trade]};},render:s=>snapshots.push(s)});
  await r.open({start:0,end:500,step:100});
  assert.equal(r.state.cut,0);
  assert.equal(r.state.rows.length,0);
  await r.step(1);
  assert.deepEqual(r.state.rows.map(x=>x.t),[0]);
  await r.seek(300);
  assert.deepEqual(r.state.rows.map(x=>x.t),[0,100]);
  assert.equal(r.state.trades[0].exit_ms,null);
  await r.seek(400);
  assert.equal(r.state.trades[0].exit_ms,350);
  await r.seek(100);
  assert.equal(r.state.trades.length,0);
  await r.seek(500);r.play();
  assert.equal(r.state.playing,false);
  assert.ok(calls.length>=1 && snapshots.length>=5);
  r.close();
});

test('old responses are discarded after another seek or close', async () => {
  let release;
  const r=createReplay({load:q=>new Promise(resolve=>{release=()=>resolve({complete:true,...q,candles:[],trades:[trade]});}),render:()=>{}});
  const pending=r.open({start:0,end:1000,step:100});
  r.close();release();await pending;
  assert.equal(r.state.active,false);
  assert.equal(r.state.trades.length,0);
});

test('truncated frames shrink and are never played as a complete history', async () => {
  const widths=[];
  const r=createReplay({load:async q=>{widths.push(q.end_ms-q.start_ms);return {complete:false};},render:()=>{}});
  await r.open({start:0,end:50000,step:100});
  assert.match(r.state.error,/слишком много сделок/);
  assert.equal(r.state.playing,false);
  assert.ok(widths.length>1 && widths.at(-1)===100);
  r.close();
});

test('a later seek wins even if the earlier HTTP response arrives last', async () => {
  const pending=[];
  const r=createReplay({load:q=>new Promise(resolve=>pending.push(()=>resolve({complete:true,...q,candles:[],trades:[trade]}))),render:()=>{}});
  const first=r.open({start:0,end:50000,step:100});
  const second=r.seek(40000);
  pending[1]();await second;pending[0]();await first;
  assert.equal(r.state.cut,40000);
  r.close();
});

test('one playback timer respects speed, pauses on HTTP failure and can retry', async () => {
  const scheduled=[],cancelled=[];
  let fail=false;
  const r=createReplay({load:async q=>{if(fail)throw new Error('HTTP 503');return {complete:true,...q,candles:[],trades:[]};},
    render:()=>{},schedule:(fn,delay)=>{scheduled.push({fn,delay});return scheduled.length;},cancel:id=>cancelled.push(id)});
  await r.open({start:0,end:50000,step:100});r.speed(8);r.play();r.play();
  assert.equal(scheduled.length,1);assert.equal(scheduled[0].delay,125);
  await scheduled[0].fn();assert.equal(r.state.cut,100);
  r.pause();assert.ok(cancelled.length);
  fail=true;await r.seek(40000);
  assert.equal(r.state.playing,false);assert.equal(r.state.error,'HTTP 503');
  fail=false;await r.seek(40000);assert.equal(r.state.cut,40000);assert.equal(r.state.error,'');r.close();
});
