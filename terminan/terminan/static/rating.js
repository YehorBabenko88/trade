// «Счёт 1 000 USDT»: what an account became under every setting of every strategy (math/scripts/strategy_audit/every_rating.py, the record RATING).
// The numbers are counted there; here they are put into words. Used by results.js; tests/js/rating.test.mjs checks it.
import {FAMILIES, EARLY, count, plural, runOf, tradesLink} from './results.js';
import {setting as known} from './known_reason.js';
import {parse as designed, setting as ofDesigned} from './designed_reason.js';

const setting = (config, name) => designed(name) ? ofDesigned(config) : known(config);

const fin = v => typeof v === 'number' && Number.isFinite(v);
export const money = v => fin(v) ? (Math.round(v) < 0 ? '−' : '') + count(Math.round(Math.abs(v))) : 'нет данных';
export const gain = v => fin(v) ? (Math.round(v) > 0 ? '+' : '') + money(v) : 'нет данных';
export const share = (part, whole) => { const v = whole ? 100 * part / whole : 0; return (v > 0 && v < 1 ? v.toFixed(v < .1 ? 2 : 1).replace('.', ',') : String(Math.round(v))) + ' %'; };
export const family = id => (FAMILIES[id] || EARLY[id] || [id])[0];
/** The name without the role: a row of this table is one setting, and the setting stands under the name. */
export const plainName = t => t.replace(/ · (заданные параметры|параметры по прошлому)$/, '');
const FRAME = {m: 'мин', h: 'ч', d: 'д', w: 'нед', mo: 'мес', s: 'с'};
export function frame(tf) {
  const m = /^(\d+)(mo|[mhdws])$/.exec(tf || '');
  return m ? `${m[1]} ${FRAME[m[2]]}` : tf === 'range' ? 'по ходу цены' : tf === 'vol' ? 'по объёму' : 'без таймфрейма';
}

/** The whole table in three sentences. */
export function told(r) {
  const t = r.total;
  return `Каждой настройке дали свой счёт: ${money(r.rules.deposit)} USDT, ${money(r.rules.margin)} USDT на сделку, плечо ${r.rules.leverage}. Всего ${count(t.settings)} ${plural(t.settings, 'счёт', 'счёта', 'счетов')} и ${count(t.trades)} ${plural(t.trades, 'сделка', 'сделки', 'сделок')}. ` +
    `В плюсе закончили ${count(t.in_profit)} (${share(t.in_profit, t.settings)}), разорились ${count(t.ruined)} (${share(t.ruined, t.settings)}). ` +
    `Ликвидаций ${count(t.liquidations)}, они были на ${count(t.with_liquidation)} ${plural(t.with_liquidation, 'счёте', 'счетах', 'счетах')}.`;
}
/** Would it have helped to choose the best setting on the past? */
export function chosen(r) {
  const c = r.choice, l = r.luck;
  if (!c) return '';
  const a = c.chosen_with_profit_before || c.chosen, better = a.median_2026 > c.all.median_2026;
  return `Если в конце 2025 года в каждой стратегии взять настройку с лучшей прошлой прибылью, в 2026 году в плюсе окажутся ${count(a.in_profit_2026)} из ${count(a.accounts)} (${share(a.in_profit_2026, a.accounts)}), обычный итог года ${gain(a.median_2026)} USDT. ` +
    `У всех настроек подряд это ${share(c.all.in_profit_2026, c.all.accounts)} и ${gain(c.all.median_2026)} USDT${better ? '' : ', то есть выбор по прошлому не помог'}.` +
    (l?.coin ? ` Для сравнения, из ${count(l.coin.settings)} счетов, где вход решала монета, в плюсе ${share(l.coin.in_profit, l.coin.settings)}, лучший дошёл до ${money(l.coin.best_balance)} USDT.` : '');
}
export const VIEWS = Object.freeze({
  steady: ['Выдержали отбор', r => r.steady, r => r.steady.length ? `Прибыль и до 2026 года, и в 2026 году, не меньше ${r.rules.least_trades} сделок, просадка до ${r.rules.deepest_fall_pct} %, в плюсе хотя бы половина соседних настроек. Прошли ${count(r.steady_settings)} из ${count(r.total.settings)}, показана одна настройка на стратегию. 2026 год участвовал в отборе, поэтому это кандидаты для наблюдения, а не доказанная прибыль.`
    : 'Ни одна настройка не прошла отбор.'],
  safe: ['Без единой ликвидации', r => r.safe?.leaders || [], r => `Из ${count(r.total.settings)} счетов ликвидаций не было на ${count(r.safe.never)}, но в плюсе из них закончили ${count(r.safe.never_in_profit)}, а ${count(r.safe.never_ruined)} всё равно разорились на обычных убытках. Ликвидации нет, когда стоп ближе 9,5 %. Здесь те, кто заработал и до 2026 года, и в 2026 году, по одной настройке на стратегию.`],
  leaders: ['Самые большие счета', r => r.leaders, () => 'Лучшая настройка каждой стратегии. Лучший из многих тысяч всегда выглядит хорошо, поэтому смотрите на 2026 год и на соседей: если в плюсе только одна настройка из шестидесяти, это везение.'],
  walked: ['Параметры выбраны по прошлому', r => r.walked?.leaders || [], r => r.walked ? `Здесь настройку каждые полгода выбирали только по прошлым сделкам, как в жизни. В плюсе ${count(r.walked.in_profit)} из ${count(r.walked.settings)}, разорились ${count(r.walked.ruined)}.` : ''],
  burnt: ['Больше всего ликвидаций', r => r.most_liquidated, () => 'Ликвидация наступает, когда цена проходит против сделки 9,5 %: теряется вся маржа, 100 USDT.'],
});

const signed = v => fin(v) ? (v > 0 ? '+' : v < 0 ? '−' : '') + Math.abs(v).toFixed(1).replace('.', ',') : 'нет данных';
/** Entering only when the conditions are no worse than those of the winning trades (math/scripts/strategy_audit/winners_gate.py): did it help? */
export function gateTold(g) {
  const a = g.total.REAL, b = g.total.LUCK, more = a.methods_that_can > b.methods_that_can * 1.5 && a.methods_that_can - b.methods_that_can > 3 * Math.sqrt(Math.max(b.methods_that_can, 1));
  return `Для ${count(a.settings)} ${plural(a.settings, 'настройки', 'настроек', 'настроек')} нашли, при каких условиях сделки до 2024 года были удачными, и входили только при условиях не хуже: до ${g.rules.rounds} кругов отбора, ${g.conditions} условий на каждый вход. ` +
    `Параметры и число кругов выбраны по 2024–2025 годам. Выйти в плюс во всех трёх периодах, включая 2026 год, смогли ${count(a.methods_that_can)} из ${count(a.methods)} стратегий. ` +
    `Когда те же результаты перемешали по времени и условия ничего не значили, таких оказалось ${count(b.methods_that_can)}: ${more ? 'меньше, значит в условиях есть польза' : 'примерно столько же даёт везение'}.`;
}
export const gateRounds = g => g.rounds.REAL.map((x, k) => ({round: k, choice: x.choice, sealed: x.sealed, luck: g.rounds.LUCK[k]}));
function gate(g, {el, row, cell, link, W}) {
  const $ = id => document.getElementById(id);
  $('gate-text').textContent = gateTold(g);
  $('gate-rounds').replaceChildren(...gateRounds(g).map(x => row(cell(x.round ? String(x.round) : 'без отбора', ''), cell(signed(x.choice.mean_bp)), cell(signed(x.luck.choice.mean_bp)), cell(signed(x.sealed.mean_bp)), cell(signed(x.luck.sealed.mean_bp)),
    cell(share(x.sealed.in_profit, x.sealed.settings)), cell(share(x.luck.sealed.in_profit, x.luck.sealed.settings)))));
  const a = g.again;
  if (a?.rows.length) {
    $('gate-again').textContent = `${count(a.methods)} лучших стратегий прошли историю заново уже с отбором на входе. В 2026 году в плюсе ${count(a.in_profit_2026)} из ${count(a.seen_2026)}, обычный итог ${signed(a.median_2026_bp)} б.п. на сделку.`;
    $('gate-rows').replaceChildren(...a.rows.slice(0, 15).map(r => {
      const name = el('td', 'words'), title = W?.title(r.name), q = link(tradesLink(r.strategy, title ? r.name : undefined), title ? plainName(title) : r.name); q.classList.remove('open-link'); q.title = r.name;
      name.append(q, el('div', 'muted', `${family(r.strategy)}, ${setting(r.config, r.name)}; кругов отбора: ${r.turn}`));
      return row(name, cell(frame(r.timeframe), ''), cell(money(r.account.balance)), cell(count(r.account.trades)), cell(count(r.account.liquidations)), cell(share(r.account.drawdown_pct, 100)), cell(gain(r.account.before_2026)), cell(gain(r.account.in_2026)));
    }));
    $('gate-walk').hidden = false;
  }
  $('gate').hidden = false;
}

export async function show({el, link, W, record}) {
  const r = await record(), $ = id => document.getElementById(id);
  if (!r?.total) return;
  const tone = v => !fin(v) || Math.round(v) === 0 ? '' : v > 0 ? 'good' : 'bad', cell = (text, cls = 'num') => el('td', cls, text);
  const row = (...cells) => { const tr = el('tr'); tr.append(...cells); return tr; };
  $('rating-text').textContent = told(r); $('rating-choice').textContent = chosen(r);
  const line = x => {
    const journal = x.name.endsWith(' (journal)'), run = journal ? x.name.slice(0, -10) : runOf(x.strategy, x.name), title = W?.title(run), name = el('td', 'words');
    const a = link(tradesLink(x.strategy, title ? run : undefined), title ? (journal ? title : plainName(title)) : x.name); a.classList.remove('open-link'); a.title = x.name; name.append(a);
    name.append(el('div', 'muted', family(x.strategy) + (x.config === 'journal' ? '' : ', ' + setting(x.config, x.name))));
    const end = cell(money(x.balance), 'num ' + tone(x.balance - r.rules.deposit)); if (x.ruined) end.append(el('div', 'muted', 'разорён ' + x.ruined.split('-').reverse().join('.')));
    return row(name, cell(frame(x.timeframe), ''), end, cell(count(x.trades)), cell(count(x.liquidations)), cell(share(x.drawdown_pct, 100)), cell(gain(x.before_2026), 'num ' + tone(x.before_2026)), cell(x.trades_2026 ? gain(x.in_2026) : 'сделок не было', 'num ' + (x.trades_2026 ? tone(x.in_2026) : '')),
      cell(x.settings > 1 ? `${count(x.settings_in_profit)} из ${count(x.settings)}` : 'одна'));
  };
  let view = r.steady.length ? 'steady' : 'leaders', all = false;
  const more = $('rating-more'), draw = () => {
    const [, rows, note] = VIEWS[view], found = rows(r);
    $('rating-note').textContent = note(r); $('rating-rows').replaceChildren(...found.slice(0, all ? undefined : 15).map(line)); $('rating-table').hidden = !found.length;
    more.hidden = found.length <= 15; more.textContent = all ? 'Показать коротко' : `Показать все ${count(found.length)}`;
    for (const b of $('rating-views').children) b.setAttribute('aria-pressed', String(b.dataset.view === view));
  };
  $('rating-views').replaceChildren(...Object.entries(VIEWS).filter(([, [, rows]]) => rows(r).length).map(([k, [name]]) => { const b = el('button', '', name); b.type = 'button'; b.dataset.view = k; b.onclick = () => { view = k; all = false; draw(); }; return b; }));
  more.onclick = () => { all = !all; draw(); };
  draw();
  const group = (rows, name) => rows.map(x => row(cell(name(x), 'words'), cell(count(x.settings)), cell(count(x.trades)), cell(share(x.in_profit, x.settings)), cell(share(x.ruined, x.settings)), cell(count(x.liquidations)), cell(money(x.median_balance), 'num ' + tone(x.median_balance - r.rules.deposit)), cell(money(x.best_balance), 'num ' + tone(x.best_balance - r.rules.deposit))));
  const order = ['1s', '1m', '3m', '5m', '15m', '30m', '1h', '2h', '4h', '6h', '12h', '1d', '1w', '1mo'], at = x => { const k = order.indexOf(x.timeframe); return k < 0 ? 99 : k; };
  $('rating-families').replaceChildren(...group([...r.families].sort((a, b) => b.in_profit / b.settings - a.in_profit / a.settings), x => family(x.strategy)));
  $('rating-frames').replaceChildren(...group([...r.timeframes].sort((a, b) => at(a) - at(b)), x => frame(x.timeframe)));
  if (r.gate) gate(r.gate, {el, row, cell, link, W});
  $('rating').hidden = false;
}
