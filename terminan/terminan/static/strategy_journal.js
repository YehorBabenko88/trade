// «Журнал сделок стратегий»: every entry and exit of three simulated
// strategies over the whole stored history (Grid /market/v1/strategy-journal).
//
// Shows progress, results per variant and year, the trades of a chosen variant
// (also drawn on the chart), the search for patterns and how price behaved
// after bounces and breaks of levels. Read-only; nothing here is a signal.
// All data is rendered with textContent.
(function () {
  'use strict';
  const REASON = {TP: 'тейк-профит', SL: 'стоп-лосс', TIME: 'вышло время', END: 'сетка закрыта', WALL_GONE: 'плотность исчезла',
    GAP: 'разрыв в записи', GAP_LAST_QUOTE: 'последняя цена перед разрывом', DAY_END: 'конец дня', LIQ: 'ликвидация', TRAIL: 'подвинутый стоп', CUT: 'бар не подтвердил', FLOW: 'поток повернул', CALM: 'лента успокоилась'};
  const STRATEGIES = {
    legacy_grid: ['Уровни', 'Вход от уровней старших таймфреймов.',
      'Симуляция на 100 $ в сделке, комиссия 0,055 % на вход и на выход. Фандинг и проскальзывание не учтены.'],
    volatility_harvest: ['Сбор волатильности', 'GRID — сетка лимитных заявок вокруг цены: S — шаг в долях часовой волатильности, ' +
      'N — заявок в каждую сторону, CALM — только в спокойном рынке. SPIKE — вход против резкого движения за минуту: ' +
      'K — его размер, HALF и FULL — ждём возврата половины или всего движения. Тейк-профит даёт от 1 % чистыми; уровни, где это невозможно, пропущены.',
      'Симуляция на 100 $ в сделке, комиссия 0,02 % за лимитную заявку и 0,055 % за рыночную, проскальзывание рыночных выходов 0,02 %, ' +
      'фандинг 0,01 % за каждое списание.'],
    density_bounce: ['Отскок от плотностей', 'Вход на шаг перед крупной заявкой (от 500 тыс. $) в записанном стакане: R — её доля от остального ' +
      'объёма рядом, %, A — сколько секунд она стоит, TP — чистая цель в б.п. Обычные варианты выходят, когда плотность исчезла; HOLD не выходит. ' +
      'CONTROL — такая же заявка с другой стороны, где плотности нет: если HOLD не лучше CONTROL, плотность ничего не даёт.',
      'Симуляция на 100 $ в сделке, комиссия 0,02 % за лимитную заявку и 0,055 % за рыночную, задержка 100 мс. Место в очереди учтено ' +
      'осторожно: вход засчитан, только когда цена дошла до заявки с другой стороны.'],
    poc_reversion: ['Возврат к POC', 'Цель — неперекрытый POC закрытой минутной свечи из архива сделок. ' +
      'FLOW дополнительно требует подтверждения дельтой предыдущей минуты.',
      'Расчёт по закрытым минутам, комиссии, фандинг и модель проскальзывания учтены. Цель даёт от 1 % чистыми ' +
      'от номинала при исполнении по цене TP. Стоп и выход по времени могут дать убыток.'],
    book_tape_scalp: ['Стакан и лента', 'Пробой, отскок и ретест закрытых уровней 1ч, 4ч и 1д. ' +
      'Вход подтверждают ускорение и дельта сделок, баланс глубины и допустимый спред.',
      'Тейк-профит на следующем уровне с целью от 1 % чистыми после комиссий, проскальзывания и фандинга. ' +
      'Рыночное исполнение моделируется с задержкой и проскальзыванием.'],
    strategy_audit: ['Аудит стратегий', 'Стратегии сквозной проверки (docs/LS5-STRATEGY-AUDIT.md): BASE — постоянные параметры на всей истории, ' +
      'WF — вариант выбран только по прошлому, 2022–2025, 2026 — закрытый период, не участвовавший в выборе.',
      'Симуляция на 100 $ в сделке по минутным свечам: комиссия 0,055 % рыночная и 0,02 % лимитная, проскальзывание 0,02 %, ' +
      'фандинг биржи, TP от 1 % чистыми.']};
  const EVENT = {REJECTION: 'отбой', FALSE_BREAK: 'ложный пробой', ACCEPTED_BREAK: 'пробой', RETEST_HOLD: 'ретест удержан'};
  const FEATURE = {level: 'уровень', direction: 'сторона', hour_utc: 'часы UTC', weekend: 'выходные', vol_24h: 'волатильность 24ч',
    trend_7d: 'тренд 7д', funding_rate: 'фандинг', oi_change_24h: 'изм. OI 24ч', taker_imbalance_1h: 'дельта 1ч',
    premium_index: 'премия', long_short_ratio: 'лонг/шорт', volume_per_minute: 'средний минутный объём',
    trades_per_minute: 'среднее число сделок в минуту', candle_1h: 'закрытая свеча 1ч'};
  const LEVEL = {BUY: 'покупка', SELL: 'продажа', BID: 'на покупку', ASK: 'на продажу'};
  const VALUE = {low: 'низк.', mid: 'средн.', high: 'высок.', yes: 'да', no: 'нет', doji: 'доджи',
    hammer: 'молот', upper_rejection: 'длинная верхняя тень', bullish_engulfing: 'бычье поглощение',
    bearish_engulfing: 'медвежье поглощение'};
  let epoch = 0, chosen = null, strategy = 'legacy_grid', selection = 0;

  const $ = id => document.getElementById(id);
  const symbol = () => (window.TerminanPage && window.TerminanPage.symbol) || 'BTCUSDT';
  function el(tag, text, cls) {
    const n = document.createElement(tag);
    if (text != null) n.textContent = String(text);
    if (cls) n.className = cls;
    return n;
  }
  const num = (v, d = 2) => (typeof v === 'number' && Number.isFinite(v) ? v.toFixed(d) : '—');
  const pct = v => (typeof v === 'number' ? (100 * v).toFixed(1) + '%' : '—');
  const utc = ms => (ms == null ? '—' : new Date(ms).toISOString().slice(0, 16).replace('T', ' '));
  function table(head, rows) {
    const t = el('table'), tr = el('tr');
    head.forEach(h => tr.append(el('th', h)));
    t.append(tr);
    rows.forEach(r => {
      const row = el('tr');
      r.forEach(c => { const td = el('td'); if (c instanceof Node) td.append(c); else td.textContent = c == null ? '—' : String(c); row.append(td); });
      t.append(row);
    });
    return t;
  }
  async function getJSON(path) {
    const r = await fetch(path, {cache: 'no-store', signal: AbortSignal.timeout(25000)});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return r.json();
  }
  const q = extra => '?' + new URLSearchParams({symbol: symbol(), strategy, ...extra});

  function progress(d) {
    if (d.configured === false) return 'Grid не настроен';
    if (d.days) {
      const n = d.days, big = d.densities || {}, left = (n.ready ?? n.total) - n.done - (n.unavailable || 0) - (n.failed || 0);
      const archive = d.book_archive;
      const saved = archive ? ` · сохранено ZIP: ${archive.retained_days}, ${num(archive.retained_bytes / 2**30, 2)} ГиБ` : '';
      const waiting = n.awaiting_inputs ? ` · ждут стакан или ленту: ${n.awaiting_inputs}` : '';
      if (!n.done) return 'Закрытых дней прогона по архиву стаканов пока нет' + waiting + saved;
      return `${d.strategy_id} ${d.strategy_version}: обработано дней ${n.done} из ${n.total} (${n.first} … ${n.last})` +
        (n.unavailable ? ` · нет в архиве биржи: ${n.unavailable}` : '') + (n.failed ? ` · не удалось: ${n.failed}` : '') +
        (left && n.per_hour ? ` · готовых к расчёту осталось ${left}` : '') + waiting +
        (d.strategy_id === 'book_tape_scalp'
          ? ` · событий у уровней ${Number(big.densities).toLocaleString('ru')} · входов ${Number(big.reached).toLocaleString('ru')}`
          : ` · плотностей ${Number(big.densities).toLocaleString('ru')}: цена дошла до ${Number(big.reached).toLocaleString('ru')}, ` +
            `исчезли раньше ${Number(big.pulled).toLocaleString('ru')}`) + saved;
    }
    if (d.status === 'NOT_STARTED') return 'Прогон начнётся, когда минутные свечи скачаются за всю историю';
    if (d.status === 'WAITING_ARCHIVE' && d.first_ms == null) return 'Ждёт первых подтверждённых минут архива сделок';
    const state = d.status === 'CURRENT' ? 'дошёл до границы доступных данных'
      : d.status === 'WAITING_ARCHIVE' ? 'ждёт архив с ' + utc(d.waiting_for_ms)
      : d.status === 'MISSING_MINUTE' ? 'ждёт пропущенную минуту ' + utc(d.waiting_for_ms) : 'идёт';
    return `${d.strategy_id} ${d.strategy_version}: ${utc(d.first_ms)} … ${utc(d.through_ms)} UTC · ` +
      `${Number(d.minutes).toLocaleString('ru')} минут · прогон ${state}`;
  }

  async function showTrades(box, variant) {
    chosen = variant;
    const mine = epoch, selected = ++selection;
    box.textContent = 'Загрузка сделок ' + variant + '…';
    try {
      const range = window.TerminanTerminal && window.TerminanTerminal.range();
      const [last, visible, stats] = await Promise.all([
        getJSON('/api/strategy-journal/trades' + q({variant, limit: 200})),
        range ? getJSON('/api/strategy-journal/trades' + q({variant, limit: 1000, start_ms: range.start, end_ms: range.end})) : null,
        getJSON('/api/strategy-journal/stats' + q({variant})).catch(() => null)]);
      if (mine !== epoch || selected !== selection) return;
      if (visible) window.TerminanTerminal.journal({symbol: symbol(), strategy, variant, trades: visible.trades});
      const replay = el('a', '▷ Воспроизвести эту стратегию на графике ↗');
      replay.href = '/strategies?' + new URLSearchParams({symbol:symbol(),source:'journal:'+strategy,run:variant,replay:'1'});
      replay.target='_blank'; replay.rel='noopener';
      box.replaceChildren(el('h3', variant), replay, ...strategyStats(stats), el('h3', 'Последние входы и выходы'),
        el('p', 'На графике: треугольник — вход, квадрат — выход; зелёный — прибыль, красный — убыток, синий — позиция открыта.' +
          (visible && visible.truncated ? ' Показаны последние 1000 сделок видимого периода.' : ''), 'muted'),
        table(['Вход UTC', 'Сторона', 'Уровень', 'Цена уровня', 'Вход', 'TP', 'SL', 'Выход UTC', 'Выход', 'Причина', 'Итог, б.п.', 'Итог, $'],
          last.trades.map(t => [tradeLink(t, box, variant), t.direction, t.timeframe + ' ' + (LEVEL[t.level_type] || t.level_type), num(t.level_price), num(t.entry_price),
            num(t.take_profit), num(t.stop_loss), t.exit_ts_ms == null ? 'открыта' : utc(t.exit_ts_ms), num(t.exit_price),
            REASON[t.exit_reason] || t.exit_reason, num(t.net_bps, 1), num(t.net_pnl)])));
    } catch (e) {
      if (mine === epoch && selected === selection) box.textContent = 'Сделки недоступны';
    }
  }

  function strategyStats(stats) {
    if (!stats || !stats.trades) return [];
    const output = [table(['Сделок', 'Прибыльных', 'PnL', 'Средняя сделка', 'Комиссии', 'Profit factor', 'Макс. просадка'],
      [[stats.trades, pct(stats.wins / stats.trades), num(stats.net_pnl), num(stats.average_net),
        num(stats.fees), num(stats.profit_factor), num(stats.max_drawdown)]])];
    if (stats.equity.length) {
      const points = [0, ...stats.equity.map(point => point[1])];
      const canvas = el('canvas', null, 'spark');
      canvas.width = 900; canvas.height = 140;
      canvas.setAttribute('aria-label', 'Накопленный чистый PnL закрытых сделок');
      const context = canvas.getContext('2d');
      const low = Math.min(...points), high = Math.max(...points), unit = 120 / (high - low || 1);
      const y = value => 130 - (value - low) * unit;
      context.strokeStyle = '#45617c';
      context.beginPath(); context.moveTo(0, y(0)); context.lineTo(900, y(0)); context.stroke();
      context.strokeStyle = '#4fd1b5';
      context.beginPath();
      points.forEach((value,i) => context.lineTo(900 * i / (points.length - 1), y(value)));
      context.stroke();
      output.push(canvas, el('p', `Чистый PnL · ${num(low)} … ${num(high)} USDT`, 'muted'));
    }
    const reasons = Object.entries(stats.exit_reasons || {});
    if (reasons.length) output.push(table(['Причина выхода', 'Сделок'], reasons.map(([r,n]) => [REASON[r] || r,n])));
    return output;
  }

  let viewportTimer;
  document.addEventListener('terminan:viewport', event => {
    clearTimeout(viewportTimer);
    if (!chosen || !event.detail) return;
    const mine=epoch, selected=selection, variant=chosen, range=event.detail;
    viewportTimer=setTimeout(async () => {
      try {
        const answer=await getJSON('/api/strategy-journal/trades' + q({
          variant,limit:1000,start_ms:range.start,end_ms:range.end}));
        if(mine===epoch && selected===selection) window.TerminanTerminal.journal({symbol:symbol(),strategy,variant,trades:answer.trades});
      } catch {
        if(mine===epoch && selected===selection) window.TerminanTerminal.journal(null);
      }
    },250);
  });

  function tradeLink(trade, box, variant) {
    const button = el('button', utc(trade.entry_ts_ms));
    button.type = 'button';
    button.title = 'Показать вход на графике';
    button.onclick = async () => {
      try {
        const current = selection;
        if (await window.TerminanTerminal.focusTrade(trade.entry_ts_ms) && current === selection) {
          await showTrades(box, variant);
        }
      } catch {
        button.title = 'Свечи для этой сделки недоступны';
      }
    };
    return button;
  }

  function variants(d, tradesBox) {
    const years = [...new Set(d.variants.flatMap(v => v.years.map(y => y.year)))].sort();
    const rows = d.variants.slice().sort((a, b) => (b.net_bps ?? -1e9) - (a.net_bps ?? -1e9)).map(v => {
      const b = el('button', v.variant);
      b.type = 'button'; b.dataset.variant = v.variant;
      b.addEventListener('click', () => showTrades(tradesBox, v.variant));
      const by = new Map(v.years.map(y => [y.year, y]));
      return [b, v.trades, v.open, pct(v.win_rate), num(v.gross_bps, 1), num(v.net_bps, 1), num(v.net_pnl, 0),
        ...years.map(y => num(by.get(y) && by.get(y).net_pnl, 0))];
    });
    return table(['Вариант', 'Сделок', 'Открыто', 'Прибыльных', 'До комиссий, б.п.', 'После, б.п.', 'Итог, $', ...years], rows);
  }

  function patterns(p) {
    const r = p && p.report;
    if (!r) return [el('p', ['density_bounce','book_tape_scalp'].includes(strategy) ? 'Поиск закономерностей начнётся после 28 обработанных дней'
      : 'Поиск закономерностей начнётся, когда прогон дойдёт до текущей минуты', 'muted')];
    const text = p => Object.entries(p.conditions).map(([k, v]) => `${FEATURE[k] || k}: ${VALUE[v] || v}`).join(', ') || 'без условий';
    return [
      el('p', `Проверено условий: ${r.tested}. Прошли на старой части (до ${utc(r.split_time)}): ${r.discovered}. ` +
        `Подтвердились на новой части: ${r.confirmed}.` + (r.confirmed ? '' : ' Устойчивой прибыли после комиссий не найдено.')),
      table(['Вариант', 'Условия', 'Старая часть, б.п.', 't', 'Сделок', 'Новая часть, б.п.', 't', 'Сделок', 'Вывод'],
        r.patterns.slice(0, 25).map(x => [x.variant, text(x), num(x.discovery.net_bps, 1), num(x.discovery.t), x.discovery.trades,
          num(x.validation.net_bps, 1), num(x.validation.t), x.validation.trades,
          x.confirmed ? 'подтверждено' : x.discovered ? 'не подтвердилось' : 'не отличимо от случайности']))];
  }

  function render(root, d, p, l) {
    const trades = el('div', 'Нажмите на вариант, чтобы увидеть входы и выходы.', 'muted');
    trades.id = 'strategy-journal-trades';
    const [, about, costs] = STRATEGIES[strategy];
    root.replaceChildren(el('p', about, 'muted'), el('p', progress(d)));
    if (d.variants && d.variants.length) {
      root.append(el('p', costs, 'muted'),
        variants(d, trades), trades, el('h3', 'Поиск закономерностей'), ...patterns(p));
    }
    if (l && l.rows && l.rows.length) {
      root.append(el('h3', `Поведение цены у уровней через ${l.horizon_minutes} мин`),
        el('p', `Плюс — цена пошла туда, куда указывает событие. Комиссия за вход и выход ${l.round_trip_fee_bps} б.п. не вычтена.`, 'muted'),
        table(['Событие', 'Уровень', 'Случаев', 'В ожидаемую сторону', 'Среднее, б.п.', 't', 'Больше комиссии'],
          l.rows.map(r => [EVENT[r.event_type] || r.event_type, r.timeframe, r.events, pct(r.share_expected), num(r.mean_bps), num(r.t),
            r.covers_fees ? 'да' : 'нет'])));
    }
  }

  function choice(root) {
    let bar = $('strategy-journal-choice');
    if (!bar) {
      bar = el('div', null, 'toolbar');
      bar.id = 'strategy-journal-choice';
      for (const [id, [name]] of Object.entries(STRATEGIES)) {
        const b = el('button', name);
        b.type = 'button'; b.dataset.strategy = id;
        b.addEventListener('click', () => { strategy = id; $('strategy-journal').textContent = 'Загрузка…'; refresh(); });
        bar.append(b);
      }
      root.before(bar);
    }
    for (const b of bar.children) b.setAttribute('aria-pressed', String(b.dataset.strategy === strategy));
  }

  async function refresh() {
    const root = $('strategy-journal');
    if (!root) return;
    choice(root);
    const mine = ++epoch;
    chosen = null;
    if (window.TerminanTerminal && window.TerminanTerminal.journal) window.TerminanTerminal.journal(null);
    const [d, p, l] = await Promise.allSettled(
      ['', '/patterns'].map(x => getJSON('/api/strategy-journal' + x + q({}))).concat(strategy === 'legacy_grid' ? getJSON('/api/level-reactions?' + new URLSearchParams({symbol: symbol()})) : []));
    if (mine !== epoch) return;
    if (d.status === 'rejected') { root.textContent = 'Журнал недоступен'; return; }
    render(root, d.value, p.value, l && l.value);
  }

  document.addEventListener('terminan:tab', e => { if (e.detail === 'tab-strategies') refresh(); });
  window.TradeStrategyJournal = {refresh, render};
})();
