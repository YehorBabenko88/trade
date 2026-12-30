// Smart money and gap strategies in words. Pure, used by strategy_reason.js; the rules are those of
// math/scripts/strategy_audit/run_smart.py (smart_money 1.0, frozen); tests/js/smart_reason.test.mjs checks the names.
const TF = {'5M': '5м', '15M': '15м', '1H': '1ч', '4H': '4ч', CME: 'CME'};
// [name, why the trade is entered, the zone's word]
export const SETUPS = Object.freeze({
  OB: ['ордер-блок', 'первый возврат цены в ордер-блок, по направлению слома структуры', 'OB'],
  OBFVG: ['ордер-блок с гэпом', 'первый возврат в ордер-блок; импульс от него оставил гэп', 'OB'],
  OBSWEEP: ['ордер-блок после снятия стопов', 'первый возврат в ордер-блок; перед ним сняли стопы с другой стороны', 'OB'],
  OBHTF: ['ордер-блок по старшему тренду', 'первый возврат в ордер-блок, по тренду старших свечей и в выгодной половине их диапазона', 'OB'],
  FULL: ['ордер-блок: все условия', 'первый возврат в ордер-блок: есть гэп, сняты стопы, тренд старших свечей по сделке', 'OB'],
  BREAKER: ['пробитый ордер-блок', 'ордер-блок закрыли насквозь; первый возврат к нему с другой стороны', 'BREAKER'],
  FVG: ['возврат в гэп', 'первый возврат в гэп (имбаланс), по его направлению', 'FVG'],
  FVGHTF: ['возврат в гэп по старшему тренду', 'первый возврат в гэп, по тренду старших свечей и в выгодной половине их диапазона', 'FVG'],
  IFVG: ['перевёрнутый гэп', 'гэп закрыли насквозь; первый возврат к нему с другой стороны', 'IFVG'],
  SWEEP: ['снятие стопов', 'тень прошла вершину, закрытие вернулось: вход против прокола', 'вершина'],
  SWEEPEQ: ['снятие равных вершин', 'тень прошла группу равных вершин, закрытие вернулось: вход против прокола', 'вершина'],
  CHOCH: ['смена характера', 'закрытие за последней вершиной против прежнего направления (CHoCH)', 'вершина'],
  BOS: ['слом структуры', 'закрытие за последней вершиной по направлению движения (BOS)', 'вершина'],
  FILL: ['на закрытие гэпа', 'появился гэп: вход в сторону его закрытия', 'ГЭП'], GO: ['от гэпа', 'появился гэп: вход по его направлению', 'ГЭП'],
});
const NAME = /^(SMC|GAP)_(5M|15M|1H|4H|CME)_([A-Z]+)_(BASE|WF)$/;
const num = (v, d) => v.toFixed(d).replace('.', ','), bp = v => Number.isFinite(v) ? (v > 0 ? '+' : '') + num(v / 100, 3) + ' %' : '—', count = v => (v || 0).toLocaleString('ru-RU');
const price = v => v.toLocaleString('ru-RU', {maximumFractionDigits: 1}), when = t => new Date(t).toISOString().slice(0, 16).replace('T', ' ') + ' UTC';

export function parse(run) {
  const m = NAME.exec(run || ''), gap = m && (m[3] === 'FILL' || m[3] === 'GO');
  return m && Object.hasOwn(SETUPS, m[3]) && gap === (m[1] === 'GAP') && (m[2] !== 'CME' || gap) ? {smart: m[1], name: run.slice(0, -m[4].length - 1), tf: m[2], setup: m[3], role: m[4]} : null;
}
export const levelName = p => p.tf === 'CME' ? 'гэп выходных CME' : `${SETUPS[p.setup][2]} ${TF[p.tf]}`;
export const title = p => `${p.tf === 'CME' ? `гэп выходных CME: ${p.setup === 'FILL' ? 'на закрытие' : 'по направлению'}` : `${SETUPS[p.setup][0]} · ${TF[p.tf]}`} · ${p.role === 'BASE' ? 'заданные параметры' : 'параметры по прошлому'}`;
const GOAL = {'2r': 'цель 2 стопа', '3r': 'цель 3 стопа', pool: 'цель у стопов за противоположной вершиной', half: 'цель: половина гэпа', full: 'цель: весь гэп'};
export const setting = text => { const [a, b] = String(text).split('/'); return GOAL[b] ? `${a === 'confirm' ? 'вход после подтверждающей свечи' : 'вход сразу'}, ${GOAL[b]}` : text; };
const CHECKS = {known_before_fill: 'сигнал известен до входа', fill_is_next_open: 'вход по открытию следующей минуты', zone_untouched_before: 'цена в зону раньше не возвращалась', exit_matches_prices: 'выход совпал с ценами минут', result_adds_up: 'результат сходится'};

export function reason(p, d) {
  const [lo, hi] = d.zone, long = d.side > 0 ? 'лонг' : 'шорт', where = lo === hi ? `цена ${price(lo)}` : `зона ${price(lo)}–${price(hi)}`;
  const what = p.tf === 'CME' ? `Чикаго открылся после выходных с гэпом от цены пятницы; вход ${p.setup === 'FILL' ? 'на закрытие гэпа' : 'по направлению гэпа'}` : SETUPS[p.setup][1];
  return {setup: `${what[0].toUpperCase() + what.slice(1)}. ${where[0].toUpperCase() + where.slice(1)}, ${long}. Возникла ${when(d.born_ms)}, известна с ${when(d.known_ms)}.`,
    rule: `${d.confirmed ? 'вход после свечи, закрывшейся в сторону сделки' : 'вход сразу'}; стоп за зоной, тейк-профит выставлен при входе`,
    conditions: [], met: true, checks: (d.checks || []).length, checkNames: (d.checks || []).map(c => CHECKS[c] || c), others: []};
}
/** The zone the selected trade is drawn with. */
export const zone = (p, d) => d?.zone ? {kind: levelName(p), low: d.zone[0], high: d.zone[1], known_ms: d.born_ms} : null;

export function summary(p, r) {
  const out = [`Вывод: ${r.verdict}.`], b = r.default || r.whole_history || {}, w = r.walk_forward || {}, h = r.holdout || {}, g = r.closing;
  const of = x => `${bp(x.net_bps)} на сделку, сделок ${count(x.trades)}`;
  if (b.trades) out.push(`Заданные параметры, до 2026: ${of(b)}.`);
  if (w.trades) out.push(`Параметры по прошлому: ${bp(w.net_bps)} на сделку (возможный разброс ${bp(w.net_ci?.[0])} … ${bp(w.net_ci?.[1])}), сделок ${count(w.trades)}.`);
  out.push(h.trades ? `2026 год: ${of(h)}.` : '2026 год: сделок нет.');
  if (g) out.push(`Закрываются ли гэпы: ${num(g.closed * 100, 1)} % закрылись за время сделки; на такое же расстояние в другую сторону цена доходила в ${num(g.other_side * 100, 1)} % случаев. Гэпов ${count(g.gaps)}, средний размер ${num(g.size_bps / 100, 2)} %.`);
  return out;
}
export function settingRows(p, rows) {
  return [['Параметры', 'Сделок до 2026', 'Средняя, %', 'Прибыльных', '2026, средняя, %'], [...rows].sort((a, b) => (b.net_bps ?? -1e9) - (a.net_bps ?? -1e9))
    .map(r => [setting(r.config), count(r.trades), bp(r.net_bps), r.win_rate == null ? '—' : num(r.win_rate * 100, 1) + ' %', bp(r.sealed_bps)])];
}
