// The tape (math/scripts/strategy_audit/run_tape.py, tape_patterns 1.0) and the price as a liquid (fluid.py, market_models.py,
// market_models 1.0) in words: why a trade was entered and how it was led.
// Pure, used by strategy_reason.js and winners_reason.js; tests/js/tape_reason.test.mjs compares the names with the Python files.

const SHAPE = k => [`рисунок ленты № ${k}`, `две минуты до входа похожи на рисунок ленты № ${k}: такие рисунки программа нашла сама на первой половине 2023 года, не глядя, куда потом пошла цена`];
/** set-up: [name, what the tape did (the buying side is described)]. */
export const TAPE = Object.freeze({
  ACC3: ['ускорение ленты ×3', 'сделки пошли втрое чаще обычного и каждые 5 секунд ещё быстрее, не меньше 65 % объёма куплено по рынку'],
  ACC6: ['ускорение ленты ×6', 'сделки пошли в 6 раз чаще обычного и каждые 5 секунд ещё быстрее, не меньше 65 % объёма куплено по рынку'],
  ACC12: ['ускорение ленты ×12', 'сделки пошли в 12 раз чаще обычного и каждые 5 секунд ещё быстрее, не меньше 65 % объёма куплено по рынку'],
  ACCV: ['ускорение объёма ×6', 'объём в секунду вырос в 6 раз и каждые 5 секунд растёт дальше, не меньше 65 % куплено по рынку'],
  ACCMIN: ['ускорение по минутам', 'лента втрое быстрее обычного, и каждая минута в полтора раза быстрее прошлой, не меньше 60 % объёма куплено'],
  WAKE: ['пробуждение ленты', 'пять минут почти тишины, затем сразу втрое больше сделок, и в основном покупки'],
  BRAKE: ['ускорение выдохлось', 'лента была в десять раз быстрее обычного, цена быстро упала, затем поток сделок иссяк, а нового минимума нет'],
  PRINT: ['самая крупная сделка часа', 'прошла покупка в 50 и больше раз крупнее средней сделки'],
  PRINTS: ['серия крупных сделок', 'за минуту четыре секунды с крупными покупками и ни одной крупной продажи'],
  HIDDEN: ['скрытый покупатель', 'минуту сильно продавали по рынку, а цена почти не упала: кто-то всё выкупал'],
  DIVERGE: ['лента против цены', 'новый минимум 15 минут, а в ленте больше покупок'],
  FLIP: ['лента перевернулась', 'полминуты почти одни продажи, затем 10 секунд почти одни покупки при ускорении'],
  STAIR: ['лесенка', 'три отрезка по 20 секунд: каждый раз больше сделок, больше покупок и выше цена'],
  SWEEP: ['прострел за секунду', 'за одну секунду цена прошла обычный ход минуты на объёме в десять раз больше обычного'],
  SIZE: ['сделки стали крупнее', 'средняя сделка за полминуты вчетверо больше обычной, не меньше 70 % объёма куплено'],
  ROBOT: ['робот', 'не меньше чем в 27 из последних 30 секунд куплено больше, чем продано'],
  ...Object.fromEntries(Array.from({length: 12}, (_, k) => [`SHAPE${String(k + 1).padStart(2, '0')}`, SHAPE(k + 1)])),
});
export const WAY = Object.freeze({WITH: 'вместе с лентой', AGAINST: 'против ленты'});
export const FILTER = Object.freeze({ALL: 'все сигналы', HOT: 'волатильность выше обычной', BOOK: 'стакан на стороне сделки', TREND: 'по движению последних суток'});
export const MANAGE = Object.freeze({hold: 'стоп и цель не двигаются', trail: 'стоп идёт за ценой', even: 'стоп в безубыток после хода в один стоп', calm: 'выход, когда лента успокоилась',
  half: 'половина на расстоянии стопа, остаток с подвижным стопом', limit: 'вход лимитной заявкой по лучшей цене'});
const STOP = {3: 'близкий стоп (3 обычных хода минуты)', 8: 'средний стоп (8 обычных ходов минуты)', 20: 'дальний стоп (20 обычных ходов минуты)'};
const ROLE = {BASE: 'заданные параметры', WF: 'параметры по прошлому'}, MODEL = {BURGERS: 'жидкость сама по себе (уравнение Бюргерса)', FLUID: 'жидкость под давлением покупок и продаж'};
const AHEAD = {'1M': '1 минуту', '10M': '10 минут', '60M': '1 час'}, TIMES = {1: 'больше расходов', 2: 'вдвое больше расходов', 3: 'втрое больше расходов'};
const TP = /^TP_([A-Z]+\d*)_(WITH|AGAINST)_(ALL|HOT|BOOK|TREND)_(BASE|WF)$/, MM = /^MM_(BURGERS|FLUID)_(1M|10M|60M)_([123])X$/;
const MODELS = {MM_PHYSICS: 'модель рынка: цена как жидкость', MM_PLAYERS: 'модель рынка: кто кому платит', MC_ALL: 'Монте-Карло по всем стратегиям'};

const num = (v, d) => v.toFixed(d).replace('.', ','), bp = v => Number.isFinite(v) ? (v > 0 ? '+' : v < 0 ? '−' : '') + num(Math.abs(v) / 100, 3) + ' %' : 'нет данных', count = v => (v || 0).toLocaleString('ru-RU');
const share = v => Number.isFinite(v) ? num(v * 100, 1) + ' %' : 'нет данных', price = v => v.toLocaleString('ru-RU', {maximumFractionDigits: 1}), when = t => new Date(t).toISOString().slice(0, 19).replace('T', ' ') + ' UTC', big = s => s[0].toUpperCase() + s.slice(1);

export function parse(run) {
  if (Object.hasOwn(MODELS, run || '')) return {tape: 'MODEL', name: run};
  let m = TP.exec(run || '');
  if (m) return Object.hasOwn(TAPE, m[1]) ? {tape: 'TP', setup: m[1], way: m[2], filter: m[3], role: m[4], name: run} : null;
  m = MM.exec(run || '');
  return m ? {tape: 'MM', model: m[1], ahead: m[2], times: +m[3], name: run} : null;
}
export const levelName = p => p.tape === 'TP' ? TAPE[p.setup][0] : 'цена входа';
export const title = p => p.tape === 'MODEL' ? MODELS[p.name] : p.tape === 'MM' ? `${MODEL[p.model]} · прогноз на ${AHEAD[p.ahead]} ${TIMES[p.times]}`
  : `${TAPE[p.setup][0]} · ${WAY[p.way]} · ${FILTER[p.filter]} · ${ROLE[p.role]}`;

/** «s8/2r/hold» in words. */
export function setting(text) {
  if (text === 'before') return 'до 2026 года';
  if (text === 'sealed') return '2026 год';
  const m = /^s(\d+)\/(\d)r\/(\w+)$/.exec(text || '');
  return m && STOP[m[1]] && MANAGE[m[3]] ? `${STOP[m[1]]}, ${m[3] === 'half' ? '' : `цель ${m[2]} ${m[2] === '1' ? 'стоп' : 'стопа'}, `}${MANAGE[m[3]]}` : text;
}
const CHECKS = {signal_before_fill: 'сигнал известен до входа', known_before_fill: 'сигнал известен до входа', fill_price: 'цена входа была на рынке', exit_matches_prices: 'выход совпал с ценами', result_adds_up: 'результат сходится',
  past_only: 'использовано только прошлое', real_quotes: 'вход и выход по лучшим ценам стакана'};

export function reason(p, d) {
  const seen = {checks: (d.checks || []).length, checkNames: (d.checks || []).map(c => CHECKS[c] || c), conditions: [], met: true}, side = d.side > 0 ? 'Лонг' : 'Шорт';
  if (p.tape === 'MM') return {...seen, setup: `${side}, ${when(d.signal_ms)}. Модель ждала движения ${bp(d.forecast_bp)} за ${AHEAD[p.ahead]}.`, rule: `прогноз ${TIMES[p.times]} на вход и выход; сделка закрывается, когда срок прогноза вышел`, others: []};
  const v = d.values || {}, bought = d.tape_side > 0;
  return {...seen, setup: `${big(TAPE[p.setup][1])}${bought ? '' : ' (здесь зеркально: вместо покупок продажи)'}. ${side} ${WAY[p.way]}, сигнал ${when(d.signal_ms)}.`,
    rule: big(setting(d.setting)) + (Number.isFinite(d.last_stop) ? `; последний стоп ${price(d.last_stop)}` : ''),
    others: [['Скорость ленты к обычной', '×' + num(v.speed ?? 0, 1)], ['Объём к обычному', '×' + num(v.volume ?? 0, 1)], ['Доля потока в сторону ленты', share(v.share)], ['Размер сделки к обычному', '×' + num(v.size ?? 0, 1)],
      ['Волатильность часа к неделе', '×' + num(v.hot ?? 0, 2)], ['Перевес стакана', share(v.book)], ['Обычный ход минуты', bp(v.range_bp).replace('+', '')]]};
}

export function summary(p, r) {
  if (p.tape === 'MODEL') return ['Это модель рынка, а не стратегия. Объяснение и числа на странице «Результаты».'];
  const out = [`Вывод: ${r.verdict || 'слишком мало сделок'}.`], b = r.whole_history || {}, w = r.walk_forward || {}, h = r.holdout || {}, of = x => `${bp(x.net_bps)} на сделку, сделок ${count(x.trades)}, прибыльных ${share(x.win_rate)}`;
  const range = x => Number.isFinite(x.net_ci?.[0]) ? ` (возможный разброс ${bp(x.net_ci[0])} … ${bp(x.net_ci[1])})` : '';
  if (p.tape === 'MM') out.push(w.trades ? `До 2026 года: ${of(w)}${range(w)}; без расходов ${bp(w.gross_bps)}.` : 'До 2026 года таких прогнозов не было.');
  else {
    if (b.trades) out.push(`Заданные параметры, вся история: ${of(b)}; без расходов ${bp(b.gross_bps)}.`);
    if (r.controls?.random?.net_bps != null) out.push(`Случайные входы того же дня с теми же стопом и целью: ${bp(r.controls.random.net_bps)}.`);
    const after = r.after_signal?.['300'];
    if (after) out.push(`Сама цена через 5 минут после сигнала: ${bp(after[0])} в сторону ленты.`);
    out.push(w.trades ? `Параметры по прошлому: ${of(w)}${range(w)}.` : 'Для выбора параметров по прошлому сделок слишком мало.');
  }
  out.push(h.trades ? `2026 год: ${of(h)}.` : '2026 год: сделок нет.');
  return out;
}
export function settingRows(p, rows) {
  if (p.tape === 'MM') return [['Период', 'Сделок', 'Средняя, %', 'Без расходов, %', 'Прибыльных'], rows.map(r => [setting(r.config), count(r.trades), bp(r.net_bps), bp(r.gross_bps), share(r.win_rate)])];
  return [['Параметры', 'Сделок до 2026', 'Средняя, %', 'Прибыльных', '2026, средняя, %'], [...rows].sort((a, b) => (b.net_bps ?? -1e9) - (a.net_bps ?? -1e9)).map(r => [setting(r.config), count(r.trades), bp(r.net_bps), share(r.win_rate), bp(r.sealed_bps)])];
}
