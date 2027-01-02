// The designed strategies (math/scripts/strategy_audit/designed.py, designed_strategies 1.0) in words: five baskets, the team and the portfolio.
// Pure; used by strategy_reason.js, rating.js and results.js; tests/js/designed_reason.test.mjs compares the names with the Python file.

export const BASKETS = Object.freeze({
  TREND: ['Тренд', 'Пять медленных мер тренда: ход за прошлые недели, наклон цены, канал за 20 дней, индикаторы Коппока и KST.'],
  BURST: ['Пробой размаха', 'Цена вышла за обычный размах дня, дельта идёт сериями, появились свечи без теней.'],
  RATES: ['Ставки и экономика', 'Пробой цены, с которым согласны доходности облигаций США и экономические данные.'],
  CANDLES: ['Свечи по большому тренду', 'Пять свечных фигур, только когда они совпадают со старшим трендом.'],
  CROWD: ['Толпа во фьючерсах', 'Против толпы, когда фандинг и премия фьючерса на крайних значениях.'],
  TEAM: ['Команда из пяти', 'Вход, когда все пять голосований вместе склоняются в одну сторону.'],
  PORTFOLIO: ['Портфель из пяти', 'Пять стратегий торгуют одновременно на одном счёте.']});
const FILTER = {both: 'лонг и шорт', trend: 'только по тренду 100 дней', long: 'только лонг'};
const EXIT = {flip: 'выход по обратному голосу', zero: 'выход, когда голос угас', trail: 'подвижный стоп 4 ATR', '3r': 'цель в три стопа'};
const num = (v, d) => v.toFixed(d).replace('.', ','), fin = v => typeof v === 'number' && Number.isFinite(v);
const bp = v => fin(v) ? (v > 0 ? '+' : v < 0 ? '−' : '') + num(Math.abs(v) / 100, 2) + ' %' : '—', count = v => (v || 0).toLocaleString('ru-RU');

export function parse(run) {
  const m = /^DESIGN_4H_([A-Z]+)(?:_(WF))?$/.exec(run || '');
  return m && Object.hasOwn(BASKETS, m[1]) ? {designed: m[1], name: run} : null;
}
export const levelName = () => 'цена решения';
export const title = p => `Собранная: ${BASKETS[p.designed][0]} · 4ч`;

/** «0.2/5d/3atr/trend/trail» in words. */
export function setting(text) {
  if (text === 'chosen') return 'выбранные настройки пяти стратегий';
  if (text === 'capped') return 'то же, стоп не дальше 8 %';
  const m = /^([\d.]+)\/(\d+)d\/(\d)atr\/(both|trend|long)\/(flip|zero|trail|3r)$/.exec(text || '');
  return m ? `перевес голосов от ${Math.round(100 * m[1])} %, сигнал живёт ${m[2]} дн, стоп ${m[3]} ATR, ${FILTER[m[4]]}, ${EXIT[m[5]]}` : text;
}
const CHECKS = {fill_is_next_open: 'вход по открытию следующей минуты', exit_matches_prices: 'выход совпал с ценами минут', result_adds_up: 'результат сходится'};
export function reason(p, d) {
  return {setup: `${new Date(d.signal_ms).toISOString().slice(0, 16).replace('T', ' ')} UTC: ${d.side > 0 ? 'лонг' : 'шорт'}. ${BASKETS[p.designed][1]}`, rule: setting(d.setting), conditions: [], met: true,
    checks: (d.checks || []).length, checkNames: (d.checks || []).map(c => CHECKS[c] || c), others: [['Перевес голосов', `${Math.round(100 * Math.abs(d.values.vote))} %`]]};
}
const SPANS = [['taught', 'до 2024 (здесь выбирали)'], ['check', '2024–2025 (проверка)'], ['in_2026', '2026 год']];
export function summary(p, r) {
  const d = r.design, out = [`Вывод: ${r.verdict}.`];
  if (!d) return out;
  out.push(`Настройка: ${setting(d.chosen)}.`, ...SPANS.map(([k, name]) => [d.periods[k], name]).map(([x, name]) => `${name}: ${x.trades ? `${bp(x.net_bps)} на сделку, сделок ${count(x.trades)}` : 'сделок нет'}.`));
  if (d.luck) out.push(chance(d.luck));
  return out;
}
export const chance = l => `Везение дало бы на проверке не меньше в ${Math.round(100 * l.p)} случаях из 100.`;
export const settingRows = (p, rows) => [['Настройка', 'Сделок до 2026', 'Средняя, %', 'Прибыльных', '2026, средняя, %'], [...rows].sort((a, b) => (b.net_bps ?? -1e9) - (a.net_bps ?? -1e9))
  .map(r => [setting(r.config), count(r.trades), bp(r.net_bps), fin(r.win_rate) ? num(100 * r.win_rate, 1) + ' %' : '—', bp(r.sealed_bps)])];

/** Rows of the page: each strategy and the two portfolios. */
export const rows = r => [...r.strategies.map(x => ({key: x.key, name: BASKETS[x.key][0], idea: BASKETS[x.key][1], setting: setting(x.design.chosen), ...x.design})),
  {key: 'PORTFOLIO', name: BASKETS.PORTFOLIO[0], idea: BASKETS.PORTFOLIO[1], setting: setting('chosen'), ...r.portfolio, luck: r.luck.PORTFOLIO},
  {key: null, name: 'Портфель без ликвидаций', idea: 'Те же сделки, но стоп не дальше 8 %: позиция закрывается раньше, чем биржа её ликвидирует.', setting: setting('capped'), ...r.portfolio_capped}];
export function told(r) {
  const p = r.portfolio_capped, a = p.account, money = v => count(Math.round(v)), q = r.luck.PORTFOLIO;
  return `Настройки выбраны только по данным до 2024 года. Портфель со стопом до 8 % довёл 1 000 USDT до ${money(a.balance)} USDT, ликвидаций ${count(a.liquidations)}, самая глубокая просадка ${num(a.drawdown_pct, 0)} %. ` +
    `Но до 2024 года заработано ${money(p.periods.taught.sum_usdt)} USDT, а за 2024–2026 годы ${money(p.periods.check.sum_usdt + p.periods.in_2026.sum_usdt)}. ` +
    (q ? `Портфель без ограничения стопа на проверке не лучше сдвинутых наугад сигналов в ${Math.round(100 * q.p)} случаях из 100${q.p > .05 ? ', поэтому преимущество не доказано' : ''}.` : '');
}
