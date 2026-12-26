(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const instructions = $('rule-instructions'), submit = $('rule-submit');
  const example = 'Подход к недельному уровню 1%\nТейк-профит 1,3%\nСтоп-лосс 3%\nДельта 5м растёт\nОдна позиция';
  const series = JSON.stringify({kind:'series',field:'close',operation:'log_return'},null,2);
  const symbol = () => window.TerminanPage.symbol;
  const date = ms => ms == null ? '—' : new Date(ms).toISOString().slice(0,16).replace('T',' ');
  const number = n => Number.isFinite(n) ? new Intl.NumberFormat('ru-RU',{maximumFractionDigits:5}).format(n) : '—';
  let approved = null;
  const status = text => { $('rule-status').textContent = text; };
  async function api(path, body) {
    const response = await fetch('/api/lab/'+path,body?{method:'POST',headers:{'Content-Type':'application/json','X-Terminan-Lab':'1'},body:JSON.stringify(body)}:{cache:'no-store'});
    const result = await response.json();
    if (!response.ok || result.error) throw new Error(result.error === 'GRID_REFUSED' && result.status === 409 ? 'Очередь заполнена' : result.error || `HTTP ${response.status}`);
    return result;
  }
  function invalidate() { approved=null; submit.disabled=true; $('rule-check').hidden=true; }
  function setExample(text) { instructions.value=text; invalidate(); status(''); }
  instructions.addEventListener('input',invalidate);
  $('rule-example').onclick = () => setExample(example);
  $('rule-series').onclick = () => setExample(series);
  $('rule-preview').onclick = async () => {
    invalidate();
    const body = {symbol:symbol(),instructions:instructions.value};
    status('Проверка…');
    try {
      const p=await api('rule-preview',body);
      if (body.instructions!==instructions.value || body.symbol!==symbol()) return;
      $('rule-check').textContent=JSON.stringify(p.rule,null,2);
      $('rule-check').hidden=false; approved=body; submit.disabled=false;
      status('Правила готовы к запуску. Проверьте параметры выше.');
    } catch (e) { status(e.message); }
  };
  submit.onclick=async()=>{
    const body=approved;
    if (!body||body.symbol!==symbol()||body.instructions!==instructions.value) return;
    invalidate(); status('Постановка в очередь…');
    try { await api('rule-submit',body); status('Прогон поставлен в очередь. Результат появится здесь.'); await refresh(); }
    catch(e){status(e.message);}
  };
  async function refresh(){
    if ($('panel-rule-runs').hidden) return;
    const selected=symbol(), box=$('rule-results');
    if ($('rule-symbol').textContent!==selected) invalidate();
    $('rule-symbol').textContent=selected;
    try {
      const {runs}=await api('rule-runs?'+new URLSearchParams({symbol:selected}));
      if (selected!==symbol()) return;
      box.replaceChildren();
      if (!runs.length) { box.textContent='Сохранённых прогонов пока нет'; return; }
      for (const run of runs){
        const node=document.createElement('p'), r=run.result;
        const when=run.created_at.slice(0,16).replace('T',' ');
        let details=run.error||'';
        if(r){
          details=`${date(r.first_ms)} — ${date(r.through_ms)} UTC · минут ${number(r.bars)} · данные для правила ${number(r.source_ready_minutes)} · пропуски ${number(r.missing_minutes)}`;
          if(r.series) details+=` · наблюдений ${number(r.series.samples)} · среднее ${number(r.series.mean)} · σ ${number(r.series.std)} · min ${number(r.series.min)} · max ${number(r.series.max)}`;
          else details+=` · сделок ${number(r.trades)} · чистый PnL ${number(r.net_pnl)} USDT · комиссий ${number(r.fees)} · фандинг ${number(r.funding)} · просадка ${number(r.max_drawdown)} · отклонено по TP ${number(r.skipped?.TP_BELOW_MIN_NET||0)}`;
        }
        node.textContent=`${when} UTC · ${run.run_id.slice(0,8)} · ${ {queued:'В очереди',running:'Считается',done:'Готово',failed:'Ошибка'}[run.status] } · ${details}`;
        if (r?.trades){
          const link=document.createElement('a'); link.href='/strategies?'+new URLSearchParams({source:'rules',symbol:selected,run:run.run_id});
          link.textContent='Открыть сделки на графике'; node.append(' · ',link);
        }
        const reuse=document.createElement('button'); reuse.type='button'; reuse.textContent='Вернуть правила в редактор';
        reuse.onclick=()=>setExample(run.instructions); node.append(' ',reuse); box.append(node);
      }
    } catch(e){if(selected===symbol())box.textContent=e.message;}
  }
  setExample(example);
  document.addEventListener('terminan:tab', e => { if(e.detail==='tab-rule-runs') refresh(); });
  document.addEventListener('terminan:symbol', refresh);
  setInterval(refresh,5000);
})();
