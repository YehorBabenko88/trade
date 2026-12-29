// Why a scalping trade was entered, in words. Pure, used by strategy_reason.js.
// The rules are those of math/scripts/strategy_audit/run_scalper.py and scalper_report.py
// (version 1.0, frozen); tests/js/scalper_reason.test.mjs compares them.

const n = (d = 0, unit = '') => v => v.toFixed(d).replace('.', ',') + unit;
const plus = (d, unit = '') => v => (v > 0 ? '+' : '') + n(d, unit)(v);
const share = v => Math.round(v * 100) + ' %';
const LEVELS = ['экстремум дня', 'экстремум вчера', 'граница консолидации', 'круглая цена'];

/** «По сделке»: plus means in the direction of the trade. */
export const FEATURES = Object.freeze({
  level_type: ['Уровень', v => LEVELS[v] ?? '—'], touches: ['Подходов к уровню за сутки', n()], low_slope_bp: ['Поджатие: наклон минимумов, б.п. за 5 мин', plus(1)],
  pullback_bp: ['Самый глубокий откат за 15 мин', n(0, ' б.п.')], wall_ratio: ['Заявка на уровне к обычной', v => '×' + n(1)(v)], eaten: ['Заявка уменьшилась на', share],
  eaten_by_tape: ['Куплено рынком к исчезнувшему объёму', v => '×' + n(1)(v)], burst: ['Всплеск ленты за 5 с по сделке', v => '×' + n(1)(v)],
  imbalance_5s: ['Перевес ленты 5 с, по сделке', plus(2)], imbalance_60s: ['Перевес ленты 60 с, по сделке', plus(2)], book_3bp: ['Перевес стакана ±3 б.п., по сделке', plus(2)],
  big_trade: ['Крупнейшая сделка 5 с, BTC по сделке', plus(2)], spread_bp: ['Спред', n(2, ' б.п.')], spike_pct: ['Размер выноса', n(2, ' %')],
  spike_seconds: ['Окно выноса', n(0, ' с')], regained: ['Уже отыграно', share], climax: ['Объём минуты к обычному', v => '×' + n(1)(v)],
  absorb: ['Поглощение: давление без движения цены', v => '×' + n(1)(v)], wall_near: ['Крупнейшая заявка за спиной к обычной', v => '×' + n(1)(v)],
  vwap_dist_pct: ['От VWAP суток, по сделке', plus(2, ' %')], ema_dist_pct: ['От EMA 1ч, по сделке', plus(2, ' %')], sigma_1h_bp: ['Волатильность минуты за 1 ч', n(1, ' б.п.')],
  range_24h_pct: ['Диапазон суток', n(1, ' %')], return_1h_pct: ['Ход за 1 ч, по сделке', plus(2, ' %')], return_24h_pct: ['Ход за сутки, по сделке', plus(2, ' %')],
  oi_10m_pct: ['Открытый интерес за 10 мин', plus(2, ' %')], oi_1h_pct: ['Открытый интерес за 1 ч', plus(2, ' %')], basis_bp: ['Базис, по сделке', plus(2, ' б.п.')],
  long_short: ['Лонги к шортам', n(2)], hour: ['Час UTC', n()],
});
const TOUCH = [['touches', '>=', 2]], SQUEEZE = [['low_slope_bp', '>', 0], ['pullback_bp', '<=', 30]], TAPE = [['burst', '>=', 3], ['imbalance_5s', '>=', .6]],
  WALL = [['wall_ratio', '>=', 3], ['eaten', '>=', .5], ['eaten_by_tape', '>=', .5]];
const MODEL = ['модель по всем показателям, обученная на прошлом, ждала прибыль', []], ALL = ['без дополнительных условий', []];
const at = i => [['touches', '>=', 2], ['level_type', '==', i]];
export const RULES = Object.freeze({
  BO: {ALL, TOUCH: ['не меньше двух подходов к уровню', TOUCH], SQUEEZE: ['поджатие к уровню', [...TOUCH, ...SQUEEZE]], TAPE: ['всплеск ленты', [...TOUCH, ...TAPE]],
    WALL: ['заявку на уровне разъели', [...TOUCH, ...WALL]], FULL: ['всё вместе: подходы, поджатие, разъеденная заявка, всплеск ленты', [...TOUCH, ...SQUEEZE, ...TAPE, ...WALL]],
    DAY: ['экстремум дня', at(0)], PREV_DAY: ['экстремум вчерашнего дня', at(1)], RANGE: ['граница консолидации', at(2)], ROUND: ['круглая цена', at(3)], MODEL},
  RV: {ALL, FLAT: ['боковик за сутки', [['return_24h_pct', '>=', -1.5], ['return_24h_pct', '<=', 1.5]]], CLIMAX: ['кульминация объёма', [['climax', '>=', 5]]],
    ABSORB: ['давление поглощают', [['absorb', '>=', 2]]], WALL: ['крупная заявка за спиной', [['wall_near', '>=', 3]]], FAR: ['далеко от VWAP', [['vwap_dist_pct', '<=', -1]]],
    LIQ: ['ликвидации: открытый интерес упал', [['oi_10m_pct', '<=', -.3]]],
    FULL: ['всё вместе: кульминация, далеко от VWAP и поглощение или крупная заявка', [['climax', '>=', 5], ['vwap_dist_pct', '<=', -1], ['absorb', '>=', 2], ['wall_near', '>=', 3]]], MODEL},
});
const CHECKS = {signal_known: 'сигнал известен до входа', book_known: 'стакан известен всё время сделки', entry_price: 'цена входа совпала с котировкой', setup_true: 'уровень или вынос действительно был',
  stop_side: 'стоп с нужной стороны', no_earlier_stop: 'стоп не был задет раньше', exit_price: 'цена выхода достигнута', result: 'результат сходится'};
const NAME = /^(BO)_(BREAK|EATEN)_([A-Z_]+)_(BASE|WF)$|^(RV)_(TURN|GRID)_([A-Z_]+)_(BASE|WF)$/;

export function parse(run) {
  const m = NAME.exec(run || '');
  if (!m) return null;
  const [kind, trigger, rule, role] = m[1] ? m.slice(1, 5) : m.slice(5, 9);
  return Object.hasOwn(RULES[kind], rule) ? {scalp: true, name: run.slice(0, -role.length - 1), kind, trigger, rule, role} : null;
}
export const levelName = p => p.kind === 'BO' ? 'уровень' : 'начало выноса';
const WHAT = {BREAK: 'пробой уровня', EATEN: 'вход на разъедании заявки у уровня', TURN: 'возврат после выноса, вход на развороте', GRID: 'возврат после выноса, сетка из 3 лимитных заявок'};
export const title = p => `${WHAT[p.trigger]} · ${RULES[p.kind][p.rule][0]} · ${p.role === 'BASE' ? 'заданные параметры' : 'параметры по прошлому'}`;

const holds = (v, op, b) => op === '>=' ? v >= b : op === '<=' ? v <= b : op === '>' ? v > b : v === b;
const price = v => v.toLocaleString('ru-RU', {maximumFractionDigits: 1});

export function reason(p, d) {
  const [rule, tests] = RULES[p.kind][p.rule], v = d.values, long = d.side > 0;
  const clock = new Date(d.signal_ms).toISOString().slice(11, 19) + ' UTC';
  const show = f => v[f] == null ? 'нет данных' : FEATURES[f][1](v[f]);
  const setup = p.trigger === 'BREAK' ? `${clock}: цена впервые закрепилась ${long ? 'выше' : 'ниже'} уровня ${price(d.level)} (${show('level_type')}). Вход по рынку в сторону пробоя.`
    : p.trigger === 'EATEN' ? `${clock}: у уровня ${price(d.level)} (${show('level_type')}) заявка ${show('wall_ratio')} от обычной уменьшилась на ${show('eaten')}. Вход по рынку до пробоя.`
      : `${clock}: цена ${long ? 'упала' : 'выросла'} на ${show('spike_pct')} за ${d.spike_window_s} с, с ${price(d.level)} до ${price(d.extreme)}. ` +
        (p.trigger === 'TURN' ? `10 с без нового экстремума, отыграно ${show('regained')}: вход по рынку обратно.` : 'Три лимитные заявки навстречу движению.');
  const conditions = tests.map(([f, op, b]) => ({ok: v[f] != null && holds(v[f], op, b),
    text: `${FEATURES[f][0]}: ${show(f)} (нужно ${{'>=': 'от ', '<=': 'до ', '>': 'больше ', '==': ''}[op]}${FEATURES[f][1](b)})`}));
  const either = p.kind === 'RV' && p.rule === 'FULL';
  const met = either ? conditions[0].ok && conditions[1].ok && (conditions[2].ok || conditions[3].ok) : conditions.every(c => c.ok);
  const used = new Set(tests.map(t => t[0]));
  return {setup, rule, met, conditions, bySeconds: true, checks: (d.checks || []).length, checkNames: (d.checks || []).map(c => CHECKS[c] || c),
    others: Object.keys(FEATURES).filter(f => !used.has(f) && v[f] != null).map(f => [FEATURES[f][0], show(f)])};
}

const pc = (v, d = 3) => Number.isFinite(v) ? plus(d, ' %')(v) : '—', bp = v => pc(Number.isFinite(v) ? v / 100 : NaN);
const EXIT = {half: 'цели 0,5 % и 1 % половинами', 'tp0.5': 'цель 0,5 %', 'tp1.5': 'цель 1,5 %', fade: 'цели 0,5 % и 1 % или угасание импульса'};
/** «sl8/m10/fade» or «1%in300s/tp50/sl25/15m» in words. */
export function setting(text) {
  let m = /^sl(\d+)\/m(\d+)\/(.+)$/.exec(text);
  if (m && EXIT[m[3]]) return `стоп ${m[1]} б.п. за уровнем, ${m[2] === '0' ? 'без выхода по импульсу' : `выход без движения за ${m[2]} с`}, ${EXIT[m[3]]}`;
  m = /^([\d.]+)%in(\d+)s\/tp(\d+)\/sl(\d+)\/(\d+)m$/.exec(text);
  return m ? `вынос ${m[1].replace('.', ',')} % за ${m[2] / 60} мин, цель ${m[3]} % выноса, стоп ${m[4]} % выноса за экстремумом, до ${m[5]} мин` : String(text);
}
/** The record of the strategy in a few sentences. */
export function summary(p, r) {
  const b = r.whole_history || {}, w = r.walk_forward || {}, h = r.holdout || {}, c = r.controls?.random;
  const out = [`Вывод: ${r.verdict}.`, `Заданные параметры (${setting(r.default)}), вся история: сделок ${b.trades}, прибыльных ${share(b.win_rate)}. До издержек ${bp(b.gross_bps)} на сделку, после ${bp(b.net_bps)}.` +
    (c ? ` Такая же сделка в случайную секунду того же дня до издержек: ${bp(c.gross_bps)}.` : '')];
  if (w.trades) out.push(`Параметры по прошлому, 2024–2025: ${bp(w.net_bps)} на сделку (возможный разброс ${bp(w.net_ci?.[0])} … ${bp(w.net_ci?.[1])}), сделок ${w.trades}.`);
  if (h.trades) out.push(`2026 год: ${bp(h.net_bps)} на сделку, сделок ${h.trades}.`);
  return out;
}
/** [headers, rows] of all settings tried, the best before 2026 first. */
export const settingRows = (p, rows) => [['Параметры', 'Сделок до 2026', 'Средняя, %', 'Прибыльных', '2026, сделок', '2026, средняя, %'],
  [...rows].sort((a, b) => (b.net_bps ?? -1e9) - (a.net_bps ?? -1e9)).map(r => [setting(r.config), String(r.trades), bp(r.net_bps), r.win_rate == null ? '—' : share(r.win_rate), String(r.sealed_trades), bp(r.sealed_bps)])];
