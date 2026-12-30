// Footprint (FP_), second-level order flow and volatility (FL_), and the level situations with liquidation (LQ_) in words and lines.
// Pure, used by strategy_reason.js; the rules are those of math/scripts/strategy_audit/footprint.py, run_footprint.py, run_flow.py and
// run_liquidation.py (1.0); tests/js/flow_reason.test.mjs compares the names with the Python files.
import * as Research from './research_reason.js';

const BARS = {'5M': '5м', '15M': '15м', '1H': '1ч', VOL: 'бары равного объёма', RANGE: 'бары равного диапазона'};
/** set-up: [name, why the trade is entered (long side), what the zone on the chart is]. */
export const FOOTPRINT = Object.freeze({
  ABSORB: ['поглощение в кластере', 'внизу бара крупные рыночные продажи, длинный нижний хвост, закрытие выше самого большого кластера', 'POC'],
  STACK3: ['стопка дисбалансов ×3', 'три и больше уровней подряд, где покупки втрое больше продаж уровнем ниже; лимитная заявка ждала первого возврата к зоне', 'дисбаланс'],
  STACK4: ['стопка дисбалансов ×4', 'три и больше уровней подряд, где покупки вчетверо больше продаж уровнем ниже; лимитная заявка ждала первого возврата к зоне', 'дисбаланс'],
  EXHAUST: ['истощение', 'новый минимум на пустеющих кластерах, продажи слабее прежних, и закрытие вернулось за пробитый минимум', 'ложный пробой'],
  DIVERGE: ['дельта против свечи', 'бар закрылся ниже, а покупали больше, чем продавали', 'POC'],
  UNFIN: ['незавершённый аукцион', 'на вершине остались и покупки, и продажи; вход обратно к ней', 'незакрытая вершина'],
  TRAPPED: ['запертые продавцы', 'крупные продажи внизу бара, а следующий бар закрылся выше его тела', 'заперты'],
  POCSIDE: ['контроль по POC', 'самый большой кластер внизу бара, закрытие высоко, покупок больше', 'POC'],
});
const CONTEXT = {ANY: 'где угодно', LEVEL: 'у уровня', OFF: 'вдали от уровней', BUSY: 'у уровня при повышенном объёме'};
export const FLOW = Object.freeze({
  ABSORB: ['поглощение у уровня', 'у уровня активно продавали, цена перестала падать, и поток повернул в покупки'],
  DENSITY: ['отбой от плотности', 'у уровня не меньше 20 секунд стояла крупная заявка на покупку, и пошли покупки'],
  CONTINUE: ['пробой с продолжением', 'цена прошла уровень на ускоряющихся покупках при узком спреде'],
  EXHAUST: ['истощение движения', 'новый минимум часа при вдвое меньших продажах, крупная продажа не сдвинула цену, цена вернулась за прежний минимум'],
  IMPULSE: ['импульс из тишины', 'цена вышла из очень узкого диапазона 15 минут на всплеске покупок'],
  TAIL: ['возврат после прострела', 'за минуту цена резко упала и начала возвращаться на покупках'],
  SESSION: ['первый импульс сессии', 'в первые полчаса сессии цена вышла из диапазона предыдущих 30 минут на покупках'],
});
const FILTER = {ALL: 'все сигналы', HOT: 'волатильность выше обычной', CHEAP: 'цель не меньше трёх издержек', PAUSE: 'пауза после трёх стопов подряд', BOOK: 'стакан на стороне сделки'};
const NEAR = {day: 'экстремум дня', prev_high: 'максимум вчера', prev_low: 'минимум вчера', value_high: 'верх области стоимости вчера', value_low: 'низ области стоимости вчера', prev_poc: 'POC вчера', vwap: 'VWAP дня',
  DAY: 'экстремум дня', PREV_DAY: 'экстремум вчера', RANGE: 'граница тихих 4 часов', ROUND: 'круглая тысяча'};
const GOAL = {'1r': 'цель 1 стоп', '2r': 'цель 2 стопа', '3r': 'цель 3 стопа', next: 'цель на следующем уровне', own: 'цель на следующем уровне'};
const MANAGE = {hold: 'ничего не двигается', even: 'стоп в безубыток после хода в один стоп', trail: 'стоп идёт за ценой после хода в один стоп', check: 'выход, если следующий бар не подтвердил', all: 'проверка следующего бара, безубыток и подвижный стоп',
  half: 'половина на расстоянии стопа, остаток с подвижным стопом', flow: 'выход, когда поток повернул против сделки'};
const FP = /^FP_(5M|15M|1H|VOL|RANGE)_([A-Z0-9]+)_(ANY|LEVEL|OFF|BUSY)_(BASE|WF)$/, FL = /^FL_([A-Z]+)_(ALL|HOT|CHEAP|PAUSE|BOOK)_(BASE|WF)$/;

const num = (v, d) => v.toFixed(d).replace('.', ','), bp = v => Number.isFinite(v) ? (v > 0 ? '+' : '') + num(v / 100, 3) + ' %' : '—', count = v => (v || 0).toLocaleString('ru-RU');
const price = v => v.toLocaleString('ru-RU', {maximumFractionDigits: 1}), when = (t, sec) => new Date(t).toISOString().slice(0, sec ? 19 : 16).replace('T', ' ') + ' UTC';
const share = v => Number.isFinite(v) ? num(v * 100, 1) + ' %' : '—', big = s => s[0].toUpperCase() + s.slice(1);

export function parse(run) {
  let m = FP.exec(run || '');
  if (m) return Object.hasOwn(FOOTPRINT, m[2]) ? {flow: 'FP', name: run.slice(0, -m[4].length - 1), tf: m[1], setup: m[2], context: m[3], role: m[4]} : null;
  m = FL.exec(run || '');
  if (m) return Object.hasOwn(FLOW, m[1]) ? {flow: 'FL', name: run.slice(0, -m[3].length - 1), setup: m[1], filter: m[2], role: m[3]} : null;
  if (!/^LQ_/.test(run || '')) return null;
  const level = Research.parse('LS_' + run.slice(3));
  return level && {flow: 'LQ', name: run.slice(0, -level.role.length - 1), level, role: level.role};
}
export const levelName = p => p.flow === 'LQ' ? Research.levelName(p.level) : p.flow === 'FP' ? FOOTPRINT[p.setup][2] : FLOW[p.setup][0];
const ROLE = {BASE: 'заданные параметры', WF: 'параметры по прошлому'};
export function title(p) {
  if (p.flow === 'LQ') return Research.title(p.level).replace(/ · [^·]*$/, '') + ` · ${p.role === 'BASE' ? 'без стопа, плечо 10, цель 1 %' : 'без стопа, плечо и цель по прошлому'}`;
  return p.flow === 'FP' ? `${FOOTPRINT[p.setup][0]} · ${BARS[p.tf]} · ${CONTEXT[p.context]} · ${ROLE[p.role]}` : `${FLOW[p.setup][0]} · ${FILTER[p.filter]} · ${ROLE[p.role]}`;
}
/** «2r/trail» or «tp1.15/10x/open» in words. */
export function setting(text) {
  const [a, b, c] = String(text).split('/');
  if (c != null) return `${a === 'tpNEXT' ? 'цель на следующем уровне' : 'цель ' + a.slice(2).replace('.', ',') + ' %'}, плечо ${b.slice(0, -1)}, ${c === 'open' ? 'без срока' : 'до ' + c.slice(0, -1) + ' дн'}`;
  return MANAGE[b] ? `${b === 'half' ? '' : (GOAL[a] || a) + '; '}${MANAGE[b]}` : text;
}
const CHECKS = {signal_before_fill: 'сигнал известен до входа', known_before_fill: 'сигнал известен до входа', fill_price: 'цена входа была на рынке', exit_matches_prices: 'выход совпал с ценами',
  margin_is_the_most_lost: 'потеряно не больше залога', result_adds_up: 'результат сходится'};

export function reason(p, d) {
  const seen = {checks: (d.checks || []).length, checkNames: (d.checks || []).map(c => CHECKS[c] || c), conditions: [], met: true}, long = d.side > 0, side = long ? 'лонг' : 'шорт (правило зеркально)';
  if (p.flow === 'LQ') return {...Research.reason(p.level, d), ...seen, rule: 'стопа нет; позицию закрывает цель или ликвидация, когда залог потерян (линия SL — цена ликвидации)', others: []};
  const v = d.values || {}, moved = Number.isFinite(d.last_stop) ? `последний стоп ${price(d.last_stop)}` : '', near = d.level_type || (typeof d.level === 'string' ? d.level : null);
  if (p.flow === 'FP') {
    const [lo, hi] = d.zone;
    return {...seen, setup: `${big(FOOTPRINT[p.setup][1])}. ${big(side)}, бар ${when(d.bar_ms)}, сигнал ${when(d.signal_ms)}. Зона ${price(lo)}–${price(hi)}, POC ${price(d.poc)}${near ? `, рядом ${NEAR[near] || near}` : ', уровня рядом нет'}.`,
      rule: `${big(setting(d.setting))}; ${moved}`, others: [['Дельта бара, BTC', num(v.delta ?? 0, 1)], ['Объём бара, BTC', num(v.volume ?? 0, 1)]]};
  }
  const others = [['Скорость ленты к обычной', '×' + num(v.rate_x ?? 0, 1)], ['Доля потока в сторону сделки', share(v.bought)], ['Волатильность часа к неделе', '×' + num(v.hot ?? 0, 2)], ['Перевес стакана', share(v.book)]];
  if (v.wall_x > 0) others.push(['Заявка к обычной', '×' + num(v.wall_x, 1)]);
  return {...seen, setup: `${big(FLOW[p.setup][1])}. ${big(side)}, сигнал ${when(d.signal_ms, true)}${near ? `, ${NEAR[near] || near} ${price(d.level)}` : ''}.`, rule: `${big(setting(d.setting))}; ${moved}`, others};
}

/** The cluster zone of a footprint trade, from its bar on. */
export const zone = (p, d) => p.flow === 'FP' && d?.zone ? {kind: `${FOOTPRINT[p.setup][2]}${BARS[p.tf].length < 4 ? ' ' + BARS[p.tf] : ''}`, low: d.zone[0], high: d.zone[1], known_ms: d.bar_ms} : null;
/** POC of the bar, or the level and the extreme of a flow signal. */
export function shape(p, d) {
  if (p.flow === 'LQ' || !(d?.signal_ms > 0)) return null;
  const lines = [], line = (from, y, text, main) => { if (Number.isFinite(y) && y > 0) lines.push({points: [[from, y], [d.signal_ms, y]], text, main}); };
  if (p.flow === 'FP') { if (FOOTPRINT[p.setup][2] !== 'POC') line(d.bar_ms, d.poc, 'POC', false); }
  else {
    const from = d.signal_ms - (p.setup === 'SESSION' ? 36e5 : p.setup === 'IMPULSE' ? 9e5 : p.setup === 'EXHAUST' ? 36e5 : 3e5);
    line(from, d.level, NEAR[d.level_type] || 'уровень', true);
    line(from, d.low, p.setup === 'IMPULSE' || p.setup === 'SESSION' ? 'середина' : p.setup === 'EXHAUST' || p.setup === 'TAIL' ? 'экстремум' : 'за ним стоп', false);
  }
  return lines.length ? {name: levelName(p), lines} : null;
}

export function summary(p, r) {
  const out = [`Вывод: ${r.verdict || 'слишком мало сделок'}.`], b = r.whole_history || r.default || {}, w = r.walk_forward || {}, h = r.holdout || {}, luck = r.random_control || r.controls?.random;
  const of = x => `${bp(x.net_bps)} на сделку, сделок ${count(x.trades)}${p.flow === 'LQ' ? `, ликвидировано ${share(x.stop_rate)}` : ''}`;
  if (b.trades) out.push(`Заданные параметры, вся история: ${of(b)}; до издержек ${bp(b.gross_bps)}.`);
  if (luck?.net_bps != null) out.push(`Случайные входы с теми же стопом и целью: ${bp(luck.net_bps)}.`);
  if (b.usual_bps != null) out.push(`Вход в любой другой момент того же месяца: ${bp(b.usual_bps)}.`);
  out.push(w.trades ? `Параметры по прошлому: ${of(w)} (возможный разброс ${bp(w.net_ci?.[0])} … ${bp(w.net_ci?.[1])}).` : 'Для выбора параметров по прошлому сделок слишком мало.');
  out.push(h.trades ? `2026 год: ${of(h)}.` : '2026 год: сделок нет.');
  return out;
}
export function settingRows(p, rows) {
  return [['Параметры', 'Сделок до 2026', 'Средняя, %', 'Прибыльных', '2026, средняя, %'], [...rows].sort((a, b) => (b.net_bps ?? -1e9) - (a.net_bps ?? -1e9))
    .map(r => [setting(r.config), count(r.trades), bp(r.net_bps), r.win_rate == null ? '—' : num(r.win_rate * 100, 1) + ' %', bp(r.sealed_bps)])];
}
