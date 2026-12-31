// Names and entries of the researched strategies in words: level situations without stops (LS_), grids (GRID_),
// averaging baskets (DCA_), neural networks (NN_) and the engine's hypotheses (HY_). Pure, used by strategy_reason.js. The rules are those of
// math/scripts/strategy_audit/run_situations.py, run_grids.py, run_neural.py and run_hypotheses.py (1.0, frozen);
// tests/js/research_reason.test.mjs compares the names.

const SOURCES = {LVL_4H: 'экстремум 4ч', LVL_1D: 'экстремум 1д', LVL_1W: 'экстремум 1н', LVL_1H: 'экстремум 1ч', POC_1H: 'POC 1ч', POC_4H: 'POC 4ч', POC_1D: 'POC 1д',
  SWING_1H: 'разворотная вершина 1ч', SWING_4H: 'разворотная вершина 4ч', SWING_1D: 'разворотная вершина 1д', ROUND: 'круглая цена', BOX: 'граница тихих суток', VALUE: 'граница стоимости вчера'};
// [name, what happened, {F: trade away from the level, T: through it}]
export const SITUATIONS = Object.freeze({
  AWAY: ['уход от уровня', 'цена ушла на 2 % от нетронутого уровня', {T: 'обратно к уровню'}],
  NEAR: ['подход', 'цена закрылась в 0,2 % перед уровнем, ещё не коснувшись его', {F: 'на отскок до касания', T: 'на пробой до касания'}],
  MISS: ['недоход', 'цена подошла к уровню, не коснулась его и отошла на 0,4 %', {F: 'на отскок'}],
  TOUCH1: ['первое касание', 'первое касание уровня', {F: 'на отскок', T: 'на пробой'}], TOUCH2: ['второе касание', 'второе касание уровня', {F: 'на отскок', T: 'на пробой'}],
  TOUCH3: ['третье касание', 'третье касание уровня', {F: 'на отскок', T: 'на пробой'}],
  LIMIT: ['лимитка на уровне', 'сработала лимитная заявка, стоявшая на уровне', {F: 'на отскок'}], DEEP: ['лимитка за уровнем', 'сработала лимитная заявка в 0,3 % за уровнем', {F: 'на возврат после прокола'}],
  REBOUND: ['отскок', 'после касания цена закрылась в 0,3 % от уровня, почти не проколов его', {F: 'по отскоку'}],
  SWEEP: ['прокол и возврат', 'цена проколола уровень глубже 0,1 % и вернулась на 0,3 %', {F: 'по возврату'}],
  STALL: ['стояние у уровня', 'час после касания цена ни отошла, ни пробила уровень', {F: 'на отскок', T: 'на пробой'}],
  BREAK: ['пробой', 'цена закрылась в 0,2 % за уровнем', {T: 'по пробою', F: 'против пробоя'}], RUN: ['уход за уровень', 'цена закрылась в 0,6 % за уровнем', {T: 'по движению', F: 'против движения'}],
  FAILED: ['ложный пробой', 'после закрытия за уровнем цена вернулась на 0,3 % обратно', {F: 'по возврату'}], RETEST: ['ретест', 'после пробоя цена вернулась к уровню', {T: 'по пробою'}],
  RETESTOK: ['удачный ретест', 'после ретеста цена снова ушла за уровень на 0,3 %', {T: 'по пробою'}], RETESTBAD: ['неудачный ретест', 'после ретеста цена закрылась на прежней стороне уровня', {F: 'против пробоя'}],
});
export const SIDE = {L: 'лонг', S: 'шорт', N: 'лонг и шорт сразу', M: 'по недельному тренду', C: 'против хода за сутки'};
export const END = {WAIT: 'без стопа, ждёт возврата', STOP: 'стоп за последней заявкой', SHIFT: 'сдвигается за ценой', HOLD: 'без стопа, ждёт возврата'};
const START = {ALL: 'всегда', CALM: 'не в бурный рынок', TREND: 'не против тренда', FLAT: 'без тренда', LEVEL: 'у неперебитого уровня'};
export const MODEL = {LINEAR: 'линейная модель (точка отсчёта)', MLP: 'сеть по показателям', CNN: 'сеть по свечам, ленте и стакану', MIX: 'сеть по всем данным', SELF: 'самообучающаяся сеть',
  POLICY: 'сеть, учившаяся на своей прибыли', SHUFFLED: 'контроль: учили на перемешанных ответах', META: 'сеть отбирает сигналы уровней', METASELF: 'самообучающаяся сеть отбирает сигналы уровней'};
const AHEAD = {'1H': 'прогноз на 1 ч', '4H': 'прогноз на 4 ч', '24H': 'прогноз на сутки', SL: 'стоп 1 %, цель 2 %', FREE: 'без стопа, до 7 дней'};
const LS = /^LS_([A-Z]+(?:_1H|_4H|_1D|_1W)?)_([A-Z]+[123]?)_([FT])_(BASE|WF)$/, GRID = /^(GRID|DCA)_([LSNMC])_([A-Z]+)_([A-Z]+)_(BASE|BEST)$/,
  NN = /^NN_([A-Z]+)_(1H|4H|24H|SL|FREE)_(BASE|WF)$/, HY = /^HY_(\d{3,})_(\d\d)_BASE$/;

export function parse(run) {
  let m = LS.exec(run || '');
  if (m) return Object.hasOwn(SOURCES, m[1]) && SITUATIONS[m[2]]?.[2][m[3]] ? {research: 'LS', name: run.slice(0, -m[4].length - 1), source: m[1], situation: m[2], way: m[3], role: m[4]} : null;
  m = GRID.exec(run || '');
  if (m) return END[m[3]] && START[m[4]] ? {research: m[1], name: run.slice(0, -m[5].length - 1), side: m[2], end: m[3], start: m[4], role: m[5]} : null;
  m = HY.exec(run || '');
  if (m) return {research: 'HY', name: run.slice(0, -5), round: +m[1], place: +m[2], role: 'BASE'};
  m = NN.exec(run || '');
  return m && MODEL[m[1]] ? {research: 'NN', name: run.slice(0, -m[3].length - 1), model: m[1], ahead: m[2], role: m[3]} : null;
}
export const levelName = p => p.research === 'LS' ? SOURCES[p.source] : p.research === 'NN' || p.research === 'HY' ? 'цена решения' : 'начало сетки';
const ROLE = {BASE: 'заданные параметры', WF: 'параметры по прошлому', BEST: 'лучшие параметры до 2026'};
export function title(p) {
  if (p.research === 'HY') return `гипотеза ${p.round}.${p.place} · раунд ${p.round}, место ${p.place} в поиске`;
  const tail = ` · ${p.research === 'LS' && p.role === 'BASE' ? 'без стопа, цель 1 %' : ROLE[p.role]}`;
  if (p.research === 'LS') return `${SOURCES[p.source]}: ${SITUATIONS[p.situation][0]}, вход ${SITUATIONS[p.situation][2][p.way]}${tail}`;
  if (p.research === 'NN') return `${MODEL[p.model]} · ${p.model === 'POLICY' ? 'решение каждые 4 ч' : AHEAD[p.ahead]}${tail}`;
  return `${p.research === 'GRID' ? 'сетка' : 'усреднение'} ${SIDE[p.side]} · ${END[p.end]} · старт ${START[p.start]}${tail}`;
}

const price = v => v.toLocaleString('ru-RU', {maximumFractionDigits: 1}), when = t => new Date(t).toISOString().slice(0, 16).replace('T', ' ') + ' UTC';
const num = (v, d) => v.toFixed(d).replace('.', ',');
const CHECKS = {known_before_fill: 'сигнал известен до входа', fill_price: 'цена входа была на рынке', level_not_changed: 'уровень не менялся', exit_matches_prices: 'выход совпал с ценами минут',
  result_adds_up: 'результат сходится', order_reached: 'цена прошла сквозь заявку', exit_reached: 'цена выхода достигнута', account_adds_up: 'сумма сделок равна счёту',
  past_only: 'использовано только прошлое', fill_is_next_open: 'вход по открытию следующей минуты'};

/** {setup, rule, checks, checkNames, values} of one entry; the caller adds the indicators. */
export function reason(p, d) {
  const checks = {checks: (d.checks || []).length, checkNames: (d.checks || []).map(c => CHECKS[c] || c), met: true, conditions: []}, long = d.side > 0 ? 'лонг' : 'шорт';
  if (p.research === 'LS') {
    const [, what, ways] = SITUATIONS[p.situation];
    return {setup: `${when(d.signal_ms)}: ${what}. Уровень ${price(d.level)} — ${SOURCES[p.source]}, свеча ${when(d.born_ms)}. Вход ${ways[p.way]}, ${long}.`,
      rule: 'каждый такой сигнал — отдельная сделка, даже если прежние ещё открыты', ...checks};
  }
  if (p.research === 'HY') return {setup: `${when(d.signal_ms)}: необычно ${d.value >= d.bound ? 'высоко' : 'низко'} (${num(d.value, 2)}, граница ${num(d.bound, 2)}): ${d.words}. ${long[0].toUpperCase() + long.slice(1)} на ${d.hours} ч.`,
    rule: 'место каждой величины среди её значений за 180 дней: −1 самое низкое, 1 самое высокое. ' + Object.entries(d.parts || {}).map(([k, v]) => `${k} = ${v == null ? '—' : num(v, 2)}`).join('; '), ...checks};
  if (p.research === 'NN') {
    const about = d.situation ? ` Сигнал: ${SOURCES[d.source]}, ${SITUATIONS[d.situation][0]}.` : '';
    return {setup: `${when(d.signal_ms)}: ${MODEL[p.model]} ${p.model === 'POLICY' ? `выбрала позицию ${num(d.forecast, 2)} (от −1 до 1)` : `ждала ${num(d.forecast * 100, 2)} %`}, ${long}.${about}`,
      rule: p.model === 'POLICY' ? 'позиция не меньше порога' : 'ожидаемый ход больше издержек', ...checks};
  }
  return {setup: `${when(d.signal_ms)}: сработала заявка ${d.order} из ${d.orders} (${num(d.share * 100, 1)} % полного объёма), ${long}. Сетка начата от ${price(d.anchor)}.`,
    rule: `${END[p.end]}; старт ${START[p.start]}; параметры ${setting(d.setting)}`, ...checks};
}

const PART = {s: v => 'шаг ' + (v === 'V' ? 'по волатильности' : v + ' %'), n: v => v + ' заявок', x: v => 'объём ×' + v, d: v => 'расстояние ×' + v, tp: v => v === 'NEXT' ? 'цель: следующий уровень' : 'цель ' + v + ' %',
  nosl: () => 'без стопа', sl: v => 'стоп ' + v + ' %', open: () => 'без срока', e: v => 'порог ' + v + ' б.п.', p: v => 'позиция от ' + v};
const STOPS = {time: 'без стопа и цели, выход по времени (проверялся именно он)', sl1: 'стоп 1 %', 'tp1/sl1': 'цель 1 %, стоп 1 %', 'tp2/sl1': 'цель 2 %, стоп 1 %', 'tp1/nosl': 'цель 1 %, без стопа'};
/** «tp1.15/nosl/7d» in words. */
export const setting = text => String(text).split('/').map(x => {
  if (/^\d+d$/.test(x)) return 'до ' + x.slice(0, -1) + ' дн';
  const m = /^(nosl|open|tp|sl|[snxdep])(.*)$/.exec(x);
  return m ? PART[m[1]](m[2].replace('.', ',')) : x;
}).join(', ');

const chance = v => v == null ? '—' : v < 1e-4 ? 'меньше 0,01 %' : num(v * 100, v < .01 ? 3 : 1) + ' %';
const pc = (v, d = 2) => Number.isFinite(v) ? (v > 0 ? '+' : '') + num(v, d) + ' %' : '—', bp = v => pc(Number.isFinite(v) ? v / 100 : NaN, 3);
/** The record of the strategy in a few sentences. */
export function summary(p, r) {
  const out = [`Вывод: ${r.verdict}.`];
  const w = r.walk_forward || {}, h = r.holdout || {}, b = r.default || r.whole_history || {};
  if (p.research === 'HY') {
    const how = r.rule, e = r.engine || {}, s = r.search || {}, f = r.fresh || {};
    const side = how.way > 0 ? ['лонг', 'шорт'] : ['шорт', 'лонг'], when = [];
    if (how.shape !== 'LOW') when.push(`необычно высоко (выше ${num(how.high, 2)}) — ${side[0]}`);
    if (how.shape !== 'HIGH') when.push(`необычно низко (ниже ${num(how.low, 2)}) — ${side[1]}`);
    out.push(`Гипотеза: ${r.words}.`, `Правило: ${when.join('; ')}; выход через ${how.hold / 60} ч. Области: ${(r.fields || []).join(', ')}.`,
      `Поиск, 2020–2023 (по нему выбрана): ${bp(s.net_bps)} на сделку, сделок ${s.trades}.`,
      `Проверка, 2024–2025 (движок её не видел): ${bp(w.net_bps)} на сделку, сделок ${w.trades}; любой момент тех же сторон дал бы ${bp(w.usual_bps)}. Вероятность такого случайно: ${chance(w.p)}, для подтверждения нужно меньше ${chance(w.needed_p)}.`,
      `2026 год: ${bp(h.net_bps)} на сделку, сделок ${h.trades || 0}.` + (f.trades ? ` После создания гипотезы: ${bp(f.net_bps)}, сделок ${f.trades}.` : ''),
      `Движок: раундов ${e.rounds}, формул ${(e.tried || 0).toLocaleString('ru-RU')}, проверено гипотез ${e.tested}, подтверждено ${e.confirmed}. Сила лучшей в поиске ${num(e.best_t, 1)}; на перемешанных ответах, где закона нет, ${num(e.control_best_t, 1)}.`);
    return out;
  }
  if (p.research === 'GRID' || p.research === 'DCA') {
    out.push(`До 2026 с заданными параметрами: ${pc(b.year_pct)} в год от полного объёма, просадка ${num(b.drawdown_pct, 1)} %.`,
      `Параметры по прошлому: ${pc(w.year_pct)} в год (возможный разброс ${pc(w.year_ci?.[0])} … ${pc(w.year_ci?.[1])}), просадка ${num(w.drawdown_pct, 1)} %; сверх простого удержания ${pc(w.alpha_pct)}.`,
      `2026 год: ${pc(h.year_pct)} в год, просадка ${num(h.drawdown_pct, 1)} %.`);
    return out;
  }
  if (p.research === 'LS') out.push(`Без стопа и срока, цель 1 %: прибыльных ${pc(b.win_rate * 100, 1).replace('+', '')}, средняя ${bp(b.net_bps)}, но худший минус ${pc(b.worst_pct, 0)}, одновременно открыто до ${b.most_open}, не закрылись ${b.still_open}.`,
    `Против случайного входа в тот же месяц: ${bp(b.edge_bps)} (возможный разброс ${bp(b.edge_ci?.[0])} … ${bp(b.edge_ci?.[1])}).`);
  if (w.trades) out.push(`Параметры по прошлому: ${bp(w.valued_bps ?? w.net_bps)} на сделку (возможный разброс ${bp(w.net_ci?.[0])} … ${bp(w.net_ci?.[1])}), сделок ${w.trades}.`);
  if (h.trades) out.push(`2026 год: ${bp(h.net_bps)} на сделку, сделок ${h.trades}.`);
  return out;
}
/** [headers, rows] of all settings tried, the best before 2026 first. */
export function settingRows(p, rows) {
  if (p.research === 'GRID' || p.research === 'DCA') return [['Параметры', 'До 2026, % в год', 'Просадка, %', 'Шарп', '2026, % в год', 'Просадка 2026, %'],
    [...rows].sort((a, b) => b.sharpe - a.sharpe).map(r => [setting(r.config), pc(r.year_pct), num(r.drawdown_pct, 1), num(r.sharpe, 2), pc(r.sealed_pct), num(r.sealed_drawdown_pct, 1)])];
  return [['Параметры', 'Сделок до 2026', 'Средняя, %', 'Прибыльных', 'Худший минус', '2026, средняя, %'],
    [...rows].sort((a, b) => (b.net_bps ?? -1e9) - (a.net_bps ?? -1e9)).map(r => [p.research === 'HY' ? STOPS[r.config] || r.config : setting(r.config), String(r.trades), bp(r.net_bps), r.win_rate == null ? '—' : num(r.win_rate * 100, 1) + ' %', pc(r.worst_pct, 1), bp(r.sealed_bps)])];
}
