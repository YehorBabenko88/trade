// «Результаты»: three explanations next to the strategies. Who pays whom when many trade alike (players.py), the price as a flow of a liquid
// (fluid.py) and Monte Carlo over every strategy (monte_carlo.py): records MM_PLAYERS, MM_PHYSICS and MC_ALL of ``market_models 1.0``.
// The sentences are pure (tests/js/market_model.test.mjs); ``show`` writes them on the page with the helpers of results.js.
import {FAMILIES, EARLY, count, percent, plural} from './results.js';

const fin = v => typeof v === 'number' && Number.isFinite(v), num = (v, d = 1) => v.toFixed(d).replace('.', ',').replace('-', '−'), pc = (v, d = 0) => fin(v) ? num(v * 100, d) + ' %' : 'нет данных';
export const KINDS = Object.freeze({TREND: 'По тренду', BREAK: 'Пробой', REVERT: 'Возврат к средней', LEVEL: 'Отскок от уровня', GRID: 'Сетка', TAPE: 'Ускорение ленты', SCALP: 'Скальпинг против рывка', COIN: 'Наугад'});

/** How the loss of the crowd is shared: what the fees took and what other players won. */
export function lost(game) {
  const p = game.per_year_pct_of_crowd_capital, all = -p.crowd, others = Math.max(0, -p.crowd_before_fees);
  return all > 0 ? {fees: (all - others) / all, others: others / all} : {fees: 0, others: 0};
}
/** «Would nobody earn? Would the chart move?» */
export function players(r) {
  const g = r.games, keep = g.pushed.volatility_at_the_end > .001, real = lost(g.real);
  return [
    ['Заработал бы кто-нибудь?', `Сообща нет. Прибыль одного — это убыток другого, поэтому до комиссий сумма по всем игрокам всегда ноль. После комиссий она отрицательная: в плюсе остаются биржа и тот, кто выставляет лимитные заявки остальным. ` +
      `В модели с настоящими размерами рынка ${pc(real.fees)} потерь наших стратегий уходит на комиссии, ${pc(real.others)} забирают другие игроки.`],
    ['Двигался бы график?', `Если торгуют только такие стратегии и никто не начал первым, график стоит: им не на что ответить. ` + (keep ? `После одного дня чужих заявок он уже не останавливается: стратегии отвечают на движения друг друга и сами качают цену, на ${num(g.pushed.volatility_at_the_end * 100)} % в день.` : 'После одного дня чужих заявок он понемногу затихает.')],
    ['Можно ли зарабатывать против них?', `Только если их много и они ошибаются одинаково. Наши семейства стратегий почти не связаны друг с другом: ${pc(r.crowd.cancelled)} их позиций взаимно гасятся, и общая толпа не подсказывает, куда пойдёт цена.`],
  ];
}
/** The crowds from small to large: the database does not keep the order of keys. */
export const bySize = games => Object.values(games).sort((a, b) => a.crowd_share_of_turnover - b.crowd_share_of_turnover);
export function liquid(r) {
  const f = r.forecasts, a = f.FLUID_1m, b = f.FLUID_10m;
  return {text: `Цену можно описать как жидкость: покупки и продажи давят, стакан сопротивляется. Поток заявок объясняет ${pc(r.darcy_r2['10m'].flow)} движений за 10 минут и ${pc(r.darcy_r2['60m'].flow)} за час, но это объяснение задним числом. ` +
      `Вперёд модель видит мало: в среднем ${num(a['2026'].always_bp / 100, 4)} % за минуту и ${num(b['2026'].always_bp / 100, 4)} % за 10 минут в 2026 году, а вход и выход стоят 0,12 %.`,
    rows: [
      ['Сколько цена проходит от заявок', `в степени ${num(r.impact_exponent['10s'], 2)} от их объёма`, 'Вчетверо больший объём сдвигает цену лишь вдвое. Так же ведут себя другие рынки.'],
      ['Возврат после толчка', `${pc(-r.after_the_push['600s'][0], 1)} за 10 минут, ${pc(-r.after_the_push['3600s'][0], 1)} за час`, 'Цена немного откатывается, как волна. Откат много меньше расходов на сделку.'],
      ['Вихри: резкие рывки на малых отрезках', `${num(r.flatness['10s'], 0)} за 10 секунд, ${num(r.flatness['86400s'], 0)} за сутки (у обычного шума 3)`, 'Чем короче отрезок, тем чаще рывки. Так же устроена турбулентность.'],
      ['Энергия идёт от больших движений к малым', `связь ${num(r.cascade.large_then_small, 2)} против ${num(r.cascade.small_then_large, 2)} обратно`, 'После крупного движения мелкие становятся сильнее. Это говорит о силе движений, но не о направлении.'],
    ]};
}
export function dice(r) {
  const luck = r.remarkable ? `Сильнее лучшего везения ${plural(r.remarkable, 'оказалась', 'оказались', 'оказались')} ${count(r.remarkable)}` : 'Сильнее лучшего везения не оказалась ни одна';
  return `Проверено ${count(r.strategies)} ${plural(r.strategies, 'вариант', 'варианта', 'вариантов')}. До 2026 года в плюсе ${count(r.in_profit)}. ${count(r.draws)} раз все результаты перемешаны так, чтобы преимущества не осталось: лучшая из стратегий всё равно выглядит отлично просто потому, что их много. ` +
    `${luck}. Вход лучше случайного момента у ${count(r.entry_better_1pct)}, хуже случайного у ${count(r.entry_worse_1pct)}; просто так получилось бы примерно по ${count(Math.round(r.entry_expected_1pct))}.`;
}

/** Fills the sections that have a record; each stays hidden without one. */
export async function show({record, el, link, tradesLink, hint, W}) {
  const $ = id => document.getElementById(id), tone = v => !fin(v) || Math.abs(v) < .5 ? '' : v > 0 ? 'good' : 'bad', whole = text => text.replaceAll(' %', '\u00a0%'), cell = (text, cls = 'num') => el('td', cls, text), row = (...cells) => { const tr = el('tr'); tr.append(...cells); return tr; };
  const money = v => cell(percent(v, 'net_bps'), 'num ' + tone(v));
  await Promise.allSettled([
    record('MM_PLAYERS').then(r => {
      if (!r?.games) return;
      $('players-answers').replaceChildren(...players(r).map(([q, a]) => { const d = el('div'); d.append(el('h3', '', q), el('p', '', whole(a))); return d; }));
      const sizes = bySize(r.games.crowd);
      $('players-crowd').replaceChildren(...sizes.map(g => {
        const s = lost(g), box = el('div', 'bar'), td = el('td', 'wide');
        for (const [k, v, name] of [['few', s.fees, 'Комиссии'], ['lost', s.others, 'Другие игроки']]) if (v > .001) { const part = el('span', 'v-' + k); part.style.flex = `${v} 1 0`; hint(part, `${name}: ${pc(v)} потерь`); box.append(part); }
        box.setAttribute('role', 'img'); box.setAttribute('aria-label', `комиссии ${pc(s.fees)}, другие игроки ${pc(s.others)}`); td.append(box);
        return row(cell(pc(g.crowd_share_of_turnover), 'num'), td, cell(pc(s.fees)), cell(pc(s.others)), cell(pc(g.price.daily_volatility, 1)));
      }));
      const [small, middle, large] = [sizes[0], sizes[2], sizes[4]];
      $('players-kinds').replaceChildren(...Object.entries(KINDS).map(([k, name]) => row(cell(name, ''), ...[small, middle, large].map(g => fin(g.kinds[k]?.net_bp_per_trade) ? money(g.kinds[k].net_bp_per_trade) : cell('сделок не было')))));
      $('players-ledger').replaceChildren(...Object.entries(r.ledger).sort((a, b) => b[1].gross_bp - a[1].gross_bp).map(([k, x]) => row(cell((FAMILIES[k] || EARLY[k] || [k])[0], ''), cell(count(x.trades)), money(x.gross_bp), cell(percent(-x.cost_bp, 'net_bps')), money(x.net_bp))));
      $('players').hidden = false;
    }),
    record('MM_PHYSICS').then(r => {
      if (!r?.forecasts) return;
      const x = liquid(r);
      $('liquid-text').textContent = whole(x.text); $('liquid-rows').replaceChildren(...x.rows.map(([a, b, c]) => row(cell(a, 'words'), cell(b, ''), cell(c, 'words')))); $('liquid').hidden = false;
    }),
    record('MC_ALL').then(r => {
      if (!r?.strategies) return;
      $('dice-text').textContent = dice(r);
      $('dice-rows').replaceChildren(...r.best.slice(0, 12).map(x => {
        const name = el('td', 'words'), a = link(tradesLink(x.strategy, x.name), W.title(x.name) || x.name), one = x.account['1'], ten = x.account['10'];
        a.classList.remove('open-link'); name.append(a, el('div', 'muted', (FAMILIES[x.strategy] || EARLY[x.strategy] || [x.strategy])[0]));
        return row(name, cell(count(x.trades)), money(x.net_bps), money(x.sealed_bps), cell(x.remarkable ? 'Сильнее везения' : 'Возможно везение', ''), cell(fin(x.entry_p) ? pc(x.entry_p, 1) : 'нет данных'), cell(one.drawdown_95_pct >= 100 ? 'весь счёт' : num(one.drawdown_95_pct) + ' %'), cell(pc(ten.half_lost)));
      }));
      $('dice').hidden = false;
    }),
  ]);
}
