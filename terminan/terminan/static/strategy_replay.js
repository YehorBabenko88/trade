// Bounded, read-only replay clock. No strategy calculations and no invented ticks.
export function projectTrade(t, cut) {
  if (t.entry_ms > cut) return null;
  const out = {...t};
  // The journal stores final order levels, not the history of moved orders.
  // Do not pretend these levels were in force at entry.
  delete out.shape; delete out.smc_zone;
  out.take_profit = out.stop_loss = null;
  if (t.exit_ms == null || t.exit_ms > cut) {
    for (const k of ['exit_ms','exit_price','net_pnl','net_pct','fee','gross_pnl','holding_ms','exit_detail','tp_net_pct']) out[k]=null;
    out.exit_reason='OPEN';
  }
  return out;
}

export function eventsBetween(trades, from, to) {
  return trades.flatMap(trade => [['entry',trade.entry_ms],['exit',trade.exit_ms]]
    .filter(([,t]) => Number.isFinite(t) && t>from && t<=to)
    .map(([kind,t]) => ({kind,t,trade})))
    .sort((a,b) => a.t-b.t || (a.kind===b.kind ? a.trade.id.localeCompare(b.trade.id) : a.kind==='exit' ? -1 : 1));
}

export function createReplay({load,render,schedule=(f,ms)=>setTimeout(f,ms),cancel=id=>clearTimeout(id)}) {
  const s={active:false,playing:false,busy:false,error:'',cut:0,start:0,end:0,step:0,speed:2,rows:[],trades:[],events:[],frame:null};
  let generation=0, controller=null, timer=null;
  const emit=()=>render({...s});
  function pause() {s.playing=false; if(timer!==null)cancel(timer);timer=null;emit();}
  function close() {generation++;controller?.abort();s.active=false;pause();Object.assign(s,{busy:false,error:'',rows:[],trades:[],events:[],frame:null});emit();}
  async function seek(value) {
    if(!s.active)return;
    const mine=++generation, previous=s.cut;
    controller?.abort();controller=new AbortController();
    const signal=controller.signal;
    const target=Math.max(s.start,Math.min(s.end,s.start+Math.round((value-s.start)/s.step)*s.step));
    s.busy=true;s.error='';emit();
    try {
      let frame=s.frame;
      if(!frame || target<frame.start_ms || target>frame.end_ms || target===frame.end_ms && target<s.end) {
        let bars=128;
        while(true) {
          const before=Math.floor((bars-1)/2)*s.step;
          const start=Math.max(s.start,Math.min(target-before,s.end-bars*s.step));
          const end=Math.min(s.end,start+bars*s.step);
          frame=await load({start_ms:start,end_ms:end,signal});
          if(mine!==generation || !s.active)return;
          if(frame.complete===true)break;
          if(bars===1)throw new Error('В одной свече слишком много сделок для полного показа. Выберите меньший таймфрейм.');
          bars=Math.max(1,Math.floor(bars/2));
        }
      }
      if(mine!==generation || !s.active)return;
      s.frame=frame;s.cut=target;
      s.rows=(frame.candles||[]).filter(r=>r.t+s.step<=target);
      s.trades=(frame.trades||[]).map(t=>projectTrade(t,target)).filter(Boolean);
      s.events=eventsBetween(frame.trades||[],target<previous ? target-s.step : previous,target);
      if(target>=s.end)s.playing=false;
    }catch(e){if(mine===generation && s.active){s.error=e.message;s.playing=false;}}
    finally{if(mine===generation && s.active){s.busy=false;emit();}}
  }
  async function tick(){timer=null;if(!s.playing || s.busy)return;await seek(s.cut+s.step);if(s.playing)timer=schedule(tick,1000/s.speed);}
  function play(){if(!s.active || s.busy || s.cut>=s.end)return;s.error='';s.playing=true;emit();if(timer===null)timer=schedule(tick,1000/s.speed);}
  return {get state(){return s;},close,pause,play,seek,
    async open({start,end,step}){close();if(![start,end,step].every(Number.isFinite)||start<0||end<=start||step<=0)throw new Error('Нет границ истории стратегии');
      Object.assign(s,{active:true,start,end,step,cut:start});await seek(start);},
    async step(dir){pause();await seek(s.cut+Math.sign(dir)*s.step);},
    speed(v){if(Number.isFinite(v)&&v>=.25&&v<=32){s.speed=v;if(s.playing){pause();play();}}},
  };
}
if(typeof window!=='undefined')window.TerminanStrategyReplay={createReplay,projectTrade,eventsBetween};
