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
  let selection = null;
  const status = text => { $('rule-status').textContent = text; };
  async function api(path, body) {
    const response = await fetch('/api/lab/'+path,body?{method:'POST',headers:{'Content-Type':'application/json','X-Terminan-Lab':'1'},body:JSON.stringify(body)}:{cache:'no-store'});
    const result = await response.json();
    if (!response.ok || result.error) throw new Error(result.error === 'GRID_REFUSED' && result.status === 409 ? 'Очередь заполнена' : result.error || `HTTP ${response.status}`);
    return result;
  }
  function invalidate() { approved=null; submit.disabled=true; $('rule-check').hidden=true; }
  function setExample(text) { instructions.value=text; invalidate(); status(''); }
  function smcDiagnostics(run){
    const r=run.result, diag=r.smc, details=document.createElement('details');
    const heading=document.createElement('summary'); heading.textContent='События структуры и причины пропусков'; details.append(heading);
    const table=document.createElement('table');
    const columns=[['BOS','BOS'],['CHoCH','CHoCH'],['order_block','Ордер-блок'],['FVG','FVG'],['sweep','Снятие ликвидности']];
    const header=table.createTHead().insertRow();
    for(const text of ['Таймфрейм',...columns.map(([,label])=>label)]){
      const th=document.createElement('th');th.scope='col';th.textContent=text;header.append(th);
    }
    const body=table.createTBody();
    for(const [role,tf] of [['Вход',run.rule.smc.entry],['Подтверждение',run.rule.smc.confirm],['Контекст',run.rule.smc.context]]){
      const row=body.insertRow(), counts=diag.events[tf]||{};
      row.insertCell().textContent=`${role} · ${tf}`;
      for(const [key] of columns)row.insertCell().textContent=number(counts[key]||0);
    }
    details.append(table);
    const skipped=document.createElement('p');
    skipped.textContent=[['Зоны взяты в работу',diag.armed],['Первые касания',diag.first_retests],
      ['Ретест без подтверждения',diag.rejected_retest],['Нет старшей зоны',diag.no_higher_zone],
      ['Дельта отсутствует',diag.delta_missing],['Дельта против входа',diag.delta_rejected],
      ['Стоп за пределами риска',r.skipped?.STRUCTURAL_STOP_OUT_OF_RANGE],
      ['Нет подходящего тейка',r.skipped?.NO_ELIGIBLE_LIQUIDITY_TARGET],['Уже была позиция',r.skipped?.POSITION_ALREADY_OPEN]]
      .filter(([,n])=>n).map(([label,n])=>`${label}: ${number(n)}`).join(' · ');
    details.append(skipped);return details;
  }
  instructions.addEventListener('input',invalidate);
  $('rule-example').onclick = () => setExample(example);
  $('rule-series').onclick = () => setExample(series);
  const frames=['1m','3m','5m','15m','30m','1h','2h','4h','6h','12h','1d','1w'];
  for(const [id,initial] of [['smc-entry','5m'],['smc-confirm','1h'],['smc-context','4h']]){
    $(id).replaceChildren(...frames.map(tf=>new Option(tf,tf,tf===initial,tf===initial)));
  }
  function riskFields(){
    const structural=selection?.smc && $('smc-risk').value==='liquidity';
    $('rule-tp-box').hidden=!!structural;
    $('smc-rr').closest('label').hidden=!structural;
    $('smc-risk-note').hidden=!structural;
  }
  $('smc-risk').onchange=riskFields;
  function selectStudy(detail) {
    selection=detail;
    const level=selection.level, ma=selection.technical;
    const box=$('strategy-builder'), entries=$('rule-entry');
    const choices=level ? [['toward','Вход к уровню при приближении'],['away','Вход от уровня при приближении'],
      ['break-up','Пробой вверх по закрытию'],['break-down','Пробой вниз по закрытию']] :
      [['sma_cross','Оба пересечения'],['long','Пересечение вверх · лонг'],['short','Пересечение вниз · шорт'],
       ['above','Быстрая выше медленной · лонг'],['below','Быстрая ниже медленной · шорт']];
    entries.replaceChildren(...choices.map(([value,label])=>new Option(label,value)));
    $('rule-builder-title').textContent=selection.smc?'Smart Money · подтверждение на двух старших таймфреймах':
      level?`Уровень ${level.price} · ${level.timeframe} · известен с ${date(level.confirmed_ms)} UTC`:`SMA ${ma.fast}/${ma.slow} · ${ma.timeframe}`;
    $('smc-parameters').hidden=!selection.smc;
    $('rule-entry-box').hidden=!!selection.smc;
    $('rule-regime-box').hidden=!!selection.smc;
    $('rule-distance-box').hidden=!level;
    riskFields();
    box.hidden=false;
    $('tab-strategies').click(); box.scrollIntoView({block:'nearest'});
  }
  document.addEventListener('terminan:study', event => selectStudy(event.detail));
  $('rule-smc').onclick=()=>selectStudy({symbol:symbol(),smc:true});
  $('rule-entry').addEventListener('change',()=>{
    $('rule-distance-box').hidden=!selection?.level || $('rule-entry').value.startsWith('break-');
  });
  $('rule-apply-selection').onclick=()=>{
    if(!selection || selection.symbol!==symbol()){status('Выберите элемент для текущего инструмента');return;}
    const chosen=$('rule-entry').value, checks=[...$('strategy-builder').querySelectorAll('input')].filter(n=>!n.closest('[hidden]'));
    if(checks.some(n=>n.value===''||!n.checkValidity())){status('Проверьте числовые параметры сделки');return;}
    const rule={kind:'strategy', side:chosen, take_profit_pct:+$('rule-tp').value, stop_loss_pct:+$('rule-sl').value,
      max_holding_minutes:+$('rule-hold').value,notional:+$('rule-notional').value};
    if(selection.smc){
      const {take_profit_pct,stop_loss_pct,max_holding_minutes,notional}=rule;
      const risk=$('smc-risk').value;
      setExample(JSON.stringify({kind:'smc',take_profit_pct:risk==='fixed'?take_profit_pct:1.3,stop_loss_pct,max_holding_minutes,notional,
        smc:{entry:$('smc-entry').value,confirm:$('smc-confirm').value,context:$('smc-context').value,setup:$('smc-setup').value,
          risk,delta:$('smc-delta').checked,min_rr:risk==='liquidity'?+$('smc-rr').value:1.3}},null,2));
      $('rule-preview').focus(); return;
    }
    const clauses=[];
    if(selection.level){
      rule.level={price:Number(selection.level.price),available_ms:selection.level.confirmed_ms};
      if(chosen.startsWith('break-')){
        rule.side=chosen==='break-up'?'long':'short';
        clauses.push([chosen==='break-up'?'level_cross_up':'level_cross_down','==',1]);
      }else clauses.push(['level_distance_pct','<=',+$('rule-distance').value],['level_approach','==',1]);
    }else{
      rule.technical=selection.technical;
      const up=['sma_cross_up','==',1], down=['sma_cross_down','==',1];
      if(chosen==='above'||chosen==='below'){
        rule.side=chosen==='above'?'long':'short';
        clauses.push(['sma_fast',chosen==='above'?'>':'<','sma_slow']);
      }else clauses.push(chosen==='sma_cross'?{any:[up,down]}:chosen==='long'?up:down);
    }
    const regime=$('rule-regime').value;
    if(regime!=='all')clauses.push(['day_range_pct',regime==='wide'?'>=':'<',8]);
    rule.when=clauses.length===1?clauses[0]:{all:clauses};
    setExample(JSON.stringify(rule,null,2));
    $('rule-preview').focus();
  };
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
    if ($('panel-strategies').hidden) return;
    const selected=symbol(), box=$('rule-results');
    if ($('rule-symbol').textContent!==selected) {
      invalidate();
      if(selection?.symbol!==selected){selection=null;$('strategy-builder').hidden=true;}
    }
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
          details=`${date(r.first_ms)} — ${date(r.through_ms)} UTC · минут ${number(r.bars)} · пропуски ${number(r.missing_minutes)}`;
          if(r.smc)details+=` · баров входа ${number(r.smc.entry_bars)} · согласованный контекст ${number(r.smc.aligned_bars)} · сигналов ${number(r.smc.signals||0)} · без подходящей цели ${number(r.skipped?.NO_ELIGIBLE_LIQUIDITY_TARGET||0)}`;
          else details+=` · данные для правила ${number(r.source_ready_minutes)}`;
          if(r.series) details+=` · наблюдений ${number(r.series.samples)} · среднее ${number(r.series.mean)} · σ ${number(r.series.std)} · min ${number(r.series.min)} · max ${number(r.series.max)}`;
          else {
            details+=` · сделок ${number(r.trades)} · чистый PnL ${number(r.net_pnl)} USDT · комиссий ${number(r.fees)} · фандинг ${number(r.funding)} · просадка ${number(r.max_drawdown)} · отклонено по TP ${number(r.skipped?.TP_BELOW_MIN_NET||0)}`;
            if(r.by_range)details+=` · после широкого дня (≥ ${r.high_range_pct}%): ${number(r.by_range.wide.trades)} сделок, ${number(r.by_range.wide.net_pnl)} USDT · после обычного дня: ${number(r.by_range.other.trades)} сделок, ${number(r.by_range.other.net_pnl)} USDT`;
          }
        }
        const study=run.rule.technical, level=run.rule.level;
        const smc=run.rule.smc;
        const title=smc?`SMC ${smc.entry} / ${smc.confirm} / ${smc.context} · ${smc.setup} · `:study?`SMA ${study.fast}/${study.slow} ${study.timeframe} · `:level?`Уровень ${level.price} · `:'';
        node.textContent=`${title}${when} UTC · ${run.run_id.slice(0,8)} · ${ {queued:'В очереди',running:'Считается',done:'Готово',failed:'Ошибка'}[run.status] } · ${details}`;
        if (r?.trades){
          const link=document.createElement('a'); link.href='/strategies?'+new URLSearchParams({source:'rules',symbol:selected,run:run.run_id});
          link.textContent='Открыть сделки на графике'; node.append(' · ',link);
        }
        const reuse=document.createElement('button'); reuse.type='button'; reuse.textContent='Вернуть правила в редактор';
        reuse.onclick=()=>setExample(run.instructions); node.append(' ',reuse); box.append(node);
        if(r?.smc)box.append(smcDiagnostics(run));
      }
    } catch(e){if(selected===symbol())box.textContent=e.message;}
  }
  setExample(example);
  document.addEventListener('terminan:tab', e => { if(e.detail==='tab-strategies') refresh(); });
  document.addEventListener('terminan:symbol', refresh);
  setInterval(refresh,5000);
})();
