import {createReplay} from './strategy_replay.js';

const $=id=>document.getElementById(id), utc=ms=>new Date(ms).toISOString().slice(0,16).replace('T',' ');
const TF={'1m':60000,'3m':180000,'5m':300000,'15m':900000,'30m':1800000,'1h':3600000,
  '2h':7200000,'4h':14400000,'6h':21600000,'12h':43200000,'1d':86400000};
const clusterTF=new Set(['1m','3m','5m','15m','30m','1h','2h','4h']);
let selection=null, whyGeneration=0, whyController=null, lastStory='', seekTimer=null;
async function json(url,signal){const response=await fetch(url,{cache:'no-store',signal:AbortSignal.any([signal,AbortSignal.timeout(30000)])});
  if(!response.ok)throw new Error('HTTP '+response.status);return response.json();}
const query=o=>new URLSearchParams(o).toString();
const replay=createReplay({load:async q=>{
  const identity=selection;
  const frame=await json('/api/strategy-view/replay?'+query({...identity,start_ms:q.start_ms,end_ms:q.end_ms}),q.signal);
  if(frame.complete!==true)return frame;
  if(frame.schema!=='terminan.strategy-replay.v1' || frame.run!==identity.run || frame.source!==identity.source || frame.symbol!==identity.symbol || frame.timeframe!==identity.timeframe || frame.trading_authorized!==false || frame.start_ms!==q.start_ms || frame.end_ms!==q.end_ms)
    throw new Error('Источник вернул другое окно или стратегию');
  if($('sv-replay-mode').value==='clusters'){
    if(!clusterTF.has(identity.timeframe))throw new Error('Кластеры доступны на таймфреймах до 4h');
    const prices=frame.candles.flatMap(c=>[Number(c.h),Number(c.l)]).filter(Number.isFinite);
    const span=prices.length ? Math.max(...prices)-Math.min(...prices) : 1;
    const raw=Math.max(span/45,prices.length ? Math.abs(prices[0])*1e-6 : 1,1e-8);
    let step=10**Math.floor(Math.log10(raw));while(step<raw)step*=2;
    let fp;
    for(let i=0;i<4;i++){
      fp=await json('/api/footprint-candles?'+query({symbol:identity.symbol,timeframe:identity.timeframe,limit:128,
        end_ms:q.end_ms,step:step.toFixed(8)}),q.signal);
      if(fp.state!=='GRID_REFUSED')break;step*=4;
    }
    if(fp.state!=='OK')throw new Error('Кластеры недоступны: '+fp.state);
    const by=new Map();
    for(const c of fp.candles||[]){const levels=c.levels.map(l=>l.map(Number));if(!levels.length)continue;
      const top=levels.reduce((a,b)=>a[1]+a[2]>=b[1]+b[2]?a:b);by.set(c.t,{levels,most:top[1]+top[2],poc:top[0]});}
    frame.clusters={symbol:identity.symbol,tf:identity.timeframe,by,step:Number(fp.cell_step)||step,
      message:by.size?'Кластеры синхронны закрытым свечам · покупки / продажи / POC'+(fp.dropped_cells?' · повреждённых ячеек пропущено: '+fp.dropped_cells:''):'Кластеров в этом окне нет: показаны свечи, профиль не восстановлен'};
  }
  return frame;
},render:s=>{
  if(!s.active)return;
  window.StrategyView?.replayFrame(s);
  $('sv-replay').hidden=false;
  $('sv-replay-play').textContent=s.playing?'Ⅱ Пауза':'▶ Пуск';
  $('sv-replay-play').disabled=s.busy || s.cut>=s.end;
  for(const id of ['sv-replay-first','sv-replay-back','sv-replay-step','sv-replay-event'])$(id).disabled=s.busy;
  $('sv-replay-range').value=String(Math.round(10000*(s.cut-s.start)/(s.end-s.start)));
  $('sv-replay-range').setAttribute('aria-valuetext',utc(s.cut)+' UTC');
  if(document.activeElement!==$('sv-replay-date'))$('sv-replay-date').value=new Date(s.cut).toISOString().slice(0,16);
  const gap=s.rows.length && s.cut-s.rows.at(-1).t>2*s.step;
  $('sv-replay-status').textContent=s.error?'Остановлено: '+s.error+' · повторите Пуск или переход.':
    `${s.busy?'Буферизация…':s.cut>=s.end?'История завершена':s.playing?'Воспроизведение':'Пауза'} · ${utc(s.cut)} UTC · ${utc(s.start)} → ${utc(s.end)}`+(gap?' · пропуск свечей в источнике':'')+
    (s.trades.some(t=>t.entry_price==null)?' · ≈ маркеры без цены исполнения привязаны к закрытию свечи':'');
  if(s.rows.some(r=>r.full===false || r.complete===false))$('sv-replay-status').textContent+=' · Есть неполные свечи источника';
  $('sv-replay-status').className=s.error?'neg':'';
  const events=(s.frame?.trades||[]).flatMap(t=>[
    {t:t.entry_ms,text:`${utc(t.entry_ms)} · вход ${t.side} · ${t.entry_price??'цена не сохранена'}`},
    ...(t.exit_ms!=null?[{t:t.exit_ms,text:`${utc(t.exit_ms)} · выход ${t.exit_reason} · ${t.net_pnl??'—'} USDT`}]:[])])
    .filter(e=>e.t<=s.cut && e.t>=s.frame.start_ms).sort((a,b)=>a.t-b.t).slice(-24);
  let log=$('sv-replay-events');if(!log){log=document.createElement('details');log.id='sv-replay-events';$('sv-replay').append(log);}
  const summary=document.createElement('summary');summary.textContent=`События загруженного окна: ${events.length} (последние 24)`;
  const entries=document.createElement('ol');for(const e of events){const li=document.createElement('li');li.textContent=e.text;entries.append(li);}log.replaceChildren(summary,entries);
  const event=s.events.at(-1), trade=event ? s.trades.find(t=>t.id===event.trade.id) : s.trades.slice().sort((a,b)=>a.entry_ms-b.entry_ms).at(-1);
  const key=trade ? [trade.id,trade.exit_ms,event?.kind].join('|') : '';
  if(key!==lastStory){lastStory=key;showStory(trade,event);}
}});

function storyBox(){let box=$('sv-replay-story');if(!box){box=document.createElement('aside');box.id='sv-replay-story';box.className='sv-replay-story';box.setAttribute('aria-label','Объяснение сделки');$('sv-chartwrap').append(box);}return box;}
async function showStory(trade,event){
  whyController?.abort();
  const mine=++whyGeneration,box=storyBox();box.replaceChildren();
  const title=document.createElement('strong');
  title.textContent=trade ? `${event?.kind==='exit'?'■ Выход':'▲ Вход'} · ${trade.side} · ${utc(event?.t??trade.entry_ms)} UTC`:'Ожидание первой сделки';box.append(title);
  const signal=document.createElement('p');signal.textContent=trade?.signal||'Здесь появятся сохранённые причины входа.';box.append(signal);
  if(!trade)return;
  if(trade.exit_ms!=null){const result=document.createElement('p');result.className=trade.net_pnl>0?'pos':'neg';result.textContent=`${trade.exit_detail||trade.exit_reason} · ${trade.net_pnl??'—'} USDT · ${trade.net_pct??'—'} % после издержек`;box.append(result);}
  if(!selection.source.startsWith('journal:') || !Number.isSafeInteger(trade.level_id))return;
  const controller=new AbortController();
  whyController=controller;
  try{
    const d=await json('/api/strategy-view/detail?'+query({symbol:selection.symbol,source:selection.source,level_id:trade.level_id}),controller.signal);
    if(mine!==whyGeneration || !replay.state.active)return;
    const reason=window.TerminanStrategyReason?.reason(selection.run,d.detail);
    if(!reason)return;
    const rule=document.createElement('p');rule.textContent=reason.setup+' · '+reason.rule;box.append(rule);
    const list=document.createElement('ul');for(const condition of reason.conditions||[]){const li=document.createElement('li');li.textContent=(condition.ok==null?'':condition.ok?'✓ ':'✗ ')+condition.text;list.append(li);}box.append(list);
  }catch{if(mine===whyGeneration && replay.state.active){const note=document.createElement('p');note.textContent='Подробные значения причины недоступны; показан сохранённый сигнал.';box.append(note);}}
}

function stop(){clearTimeout(seekTimer);whyGeneration++;whyController?.abort();lastStory='';replay.close();selection=null;$('sv-replay').hidden=true;$('sv-replay-story')?.remove();
  if(window.StrategyView?.state.replay)window.StrategyView.endReplay();
  for(const id of ['sv-all','sv-clusters','sv-candle-patterns','sv-smart','sv-prev','sv-next','sv-latest'])$(id).disabled=false;
  document.querySelectorAll('[data-layer]').forEach(n=>n.disabled=false);
  document.querySelector('.sv-main').classList.remove('sv-replaying');
}
async function open(target=null){
  const S=window.StrategyView?.state;if(!S)return;
  const old=replay.state.active ? {start:replay.state.start,end:replay.state.end} : null;
  const run=S.runs.find(r=>r.id===S.run), covered=S.sel?.honesty?.covered||{};
  // Earliest variant entry is from Grid's full-history index, not its newest 2000 rows.
  const first=S.fromMs??S.historyBounds?.first_ms??run?.first_ms??covered.from_ms;
  const last=S.toMs??Math.max(run?.last_ms||0,covered.to_ms||0,(S.historyBounds?.through_ms??-60000)+60000-1);
  const step=TF[$('sv-tf').value];
  if(!S.run || !Number.isFinite(first) || !last || S.sel?.run!==S.run || S.sel?.source!==S.source || S.sel?.symbol!==S.symbol){$('sv-honesty').textContent='Сначала нажмите «Показать» для выбранного варианта с доступной историей.';return;}
  if(S.fromMs==null && S.historyBounds?.first_ms==null && run?.first_ms==null && (S.sel.sent_truncated || S.sel.honesty?.truncated)){$('sv-honesty').textContent='Начало полной истории неизвестно: выберите дату начала периода.';return;}
  if(!old){$('sv-replay-mode').value=$('sv-clusters').checked?'clusters':'candles';}
  selection={symbol:S.symbol,source:S.source,run:S.run,timeframe:$('sv-tf').value};
  const opened=selection;
  S.tf=selection.timeframe;
  $('sv-replay-title').textContent=`ПОВТОР · ${S.symbol} · ${run?.words||S.run}`;
  document.querySelector('.sv-main').classList.add('sv-replaying');
  $('sv-clusters').checked=$('sv-replay-mode').value==='clusters';
  for(const id of ['sv-all','sv-clusters','sv-candle-patterns','sv-smart','sv-prev','sv-next','sv-latest'])$(id).disabled=true;
  document.querySelectorAll('[data-layer]').forEach(n=>n.disabled=true);
  lastStory='';
  await replay.open({start:Math.floor((old?.start??first)/step)*step,end:Math.ceil((old?.end??S.toMs??last+1)/step)*step,step});
  if(selection!==opened || !replay.state.active)return;
  if(target!=null)await replay.seek(target);
  $('sv-replay').scrollIntoView({block:'nearest'});
}

function bind(){
  $('sv-replay-open').addEventListener('click',()=>open());
  $('sv-replay-close').addEventListener('click',stop);
  $('sv-replay-play').addEventListener('click',()=>replay.state.playing?replay.pause():replay.play());
  $('sv-replay-first').addEventListener('click',()=>{replay.pause();replay.seek(replay.state.start);});
  $('sv-replay-back').addEventListener('click',()=>replay.step(-1));
  $('sv-replay-step').addEventListener('click',()=>replay.step(1));
  $('sv-replay-speed').addEventListener('change',()=>replay.speed(Number($('sv-replay-speed').value)));
  $('sv-replay-range').addEventListener('input',()=>{replay.pause();clearTimeout(seekTimer);const v=Number($('sv-replay-range').value);seekTimer=setTimeout(()=>replay.seek(replay.state.start+(replay.state.end-replay.state.start)*v/10000),100);});
  $('sv-replay-seek').addEventListener('click',()=>{const v=Date.parse($('sv-replay-date').value+'Z');if(Number.isFinite(v)){replay.pause();replay.seek(v);}});
  $('sv-replay-mode').addEventListener('change',()=>open(replay.state.cut));
  $('sv-tf').addEventListener('change',()=>{if(replay.state.active)open(replay.state.cut);});
  $('sv-replay-event').addEventListener('click',async()=>{replay.pause();const s=replay.state;
    // Scan bounded frames, yielding to cancellation at every HTTP request.
    const identity=selection;
    let position=s.cut;
    for(let i=0;i<200 && replay.state.active && selection===identity;i++){
      const next=(s.frame?.trades||[]).flatMap(t=>[t.entry_ms,t.exit_ms]).filter(t=>Number.isFinite(t)&&t>position).sort((a,b)=>a-b)[0];
      if(next!=null){await replay.seek(Math.ceil(next/s.step)*s.step);return;}
      position=Math.min(s.end,(s.frame?.end_ms??position)+s.step);
      await replay.seek(position);
      const crossed=replay.state.events[0];
      if(crossed){await replay.seek(Math.ceil(crossed.t/s.step)*s.step);return;}
      if(replay.state.error || position>=s.end)return;
    }
    if(replay.state.active && selection===identity)$('sv-replay-status').textContent+=' · За один поиск просмотрено 200 окон. Продолжите поиск или выберите дату.';
  });
  for(const id of ['sv-symbol','sv-source','sv-run','sv-from','sv-to','sv-run-filter'])$(id).addEventListener('change',()=>{if(replay.state.active)stop();},{capture:true});
  $('sv-load').addEventListener('click',()=>{if(replay.state.active)stop();},{capture:true});
  document.querySelectorAll('.sv-presets button').forEach(n=>n.addEventListener('click',()=>{if(replay.state.active)stop();},{capture:true}));
  document.addEventListener('visibilitychange',()=>{if(document.hidden)replay.pause();});
  window.addEventListener('pagehide',stop);
  window.addEventListener('terminan:strategy-ready',()=>open());
  window.StrategyPlayback={replay,open,stop};
}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',bind);else bind();
