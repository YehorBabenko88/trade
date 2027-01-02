// The conductor (math/scripts/strategy_audit/conductor.py, conductor 1.0) in words: all strategies at once, and at every moment the one whose
// past in the same surroundings was the best. Pure, used by strategy_reason.js; tests/js/conductor_reason.test.mjs compares the names with the Python file.

export const POLICIES = Object.freeze({
  NONE: 'по прошлому метода, без условий', VOL: 'по волатильности', TREND: 'по движению дня', REGIME: 'по режиму рынка', PLACE: 'по месту цены: уровень, POC, средняя дня', REGIME_PLACE: 'по режиму и месту цены',
  FLOW: 'по ленте и дельте', SESSION: 'по времени суток', CROWD: 'по согласию методов', DERIV: 'по фандингу и открытому интересу', NEWS: 'по новостям', NEWS_REGIME: 'по новостям и режиму', ECON: 'по экономическому фону',
  ALL: 'по всем условиям сразу', RULES: 'по написанным заранее правилам', BEST: 'лучший набор из всех', CAREFUL: 'лучший набор, но с правом не торговать',
  LUCK: 'контроль: чужое прошлое вместо своего', RANDOM: 'контроль: случайный выбор', MODEL: 'обученная модель', MODEL_NONEWS: 'обученная модель без новостей', MODEL_LUCK: 'контроль: модель на перемешанных итогах'});
const PLACES = {VOL: 'Волатильность', TREND: 'Движение дня', PLACE: 'Место цены', FLOW: 'Лента', SESSION: 'Время', CROWD: 'Другие методы', DERIV: 'Фьючерсы', NEWS: 'Новости', ECON: 'Экономика'};
const num = (v, d) => v.toFixed(d).replace('.', ','), bp = v => Number.isFinite(v) ? (v > 0 ? '+' : v < 0 ? '−' : '') + num(Math.abs(v) / 100, 3) + ' %' : '—';
const count = v => (v || 0).toLocaleString('ru-RU'), when = t => new Date(t).toISOString().slice(0, 16).replace('T', ' ') + ' UTC', pc = v => Number.isFinite(v) ? (v > 0 ? '+' : v < 0 ? '−' : '') + num(Math.abs(v), 1) + ' %' : '—';

export function parse(run) {
  const k = /^COND_([A-Z_]+)$/.exec(run || '')?.[1];
  return k && Object.hasOwn(POLICIES, k) ? {conductor: k, name: run} : null;
}
export const levelName = () => 'цена входа';
export const title = p => `Дирижёр: ${POLICIES[p.conductor]}`;

/** «PLACE/90d/k50/z1/5bp/3» or «MODEL/5bp/1» in words. */
export function setting(text) {
  const m = /^([A-Z_]+)\/(?:(\d+)d\/k(\d+)\/z(\d)\/)?(\d+)bp\/(\d)$/.exec(text);
  if (!m || !Object.hasOwn(POLICIES, m[1])) return text;
  const past = m[2] ? `память ${m[2]} дней, осторожность ${m[3]}${+m[4] ? `, запас ${m[4]} ошибки` : ''}, ` : '';
  return `${POLICIES[m[1]]}: ${past}ждём от ${num(m[5] / 100, 2)} %, ${+m[6] === 1 ? 'одна сделка за раз' : `до ${m[6]} сделок сразу`}`;
}
const CHECKS = {past_only: 'выбор сделан только по прошлому', closed_before_taught: 'учитывались только уже закрытые сделки'};

export function reason(p, d, name = x => x) {
  return {setup: `${when(d.signal_ms)}: ${d.side > 0 ? 'лонг' : 'шорт'}. Из всех сигналов этой минуты выбран метод ${name(d.source_variant)} (${d.source} ${d.source_version}).`,
    rule: p.conductor === 'RANDOM' ? 'выбор случайный: это сравнение, а не стратегия' : p.conductor.startsWith('MODEL') ? 'модель ждала от него лучшего итога' : 'в похожей обстановке он раньше давал лучший итог',
    conditions: [], met: true, checks: (d.checks || []).length, checkNames: (d.checks || []).map(c => CHECKS[c] || c),
    others: [...Object.entries(d.surroundings || {}).filter(([k]) => Object.hasOwn(PLACES, k)).map(([k, v]) => [PLACES[k], String(v)]), ['Доля счёта', +d.slots === 1 ? 'весь' : `1/${d.slots}`]]};
}

export function summary(p, r) {
  const w = r.walk_forward || {}, h = r.holdout || {}, out = [r.control ? 'Это сравнение, а не стратегия.' : `Вывод: ${r.verdict}.`];
  const of = x => `${bp(x.net_bps)} на сделку, сделок ${count(x.trades)}, прибыльных ${Number.isFinite(x.win_rate) ? num(x.win_rate * 100, 1) + ' %' : '—'}`;
  if (w.trades) out.push(`Июль 2021 – 2025, настройки только по прошлому: ${of(w)} (возможный разброс ${bp(w.net_ci?.[0])} … ${bp(w.net_ci?.[1])}).`, `Счёт за это время: ${pc(w.growth_pct)}, самое глубокое падение ${pc(-Math.abs(w.drawdown_pct))}.`);
  out.push(h.trades ? `2026 год: ${of(h)}; счёт ${pc(h.growth_pct)}.` : '2026 год: сделок нет.');
  if (r.methods_used) out.push(`Использовано методов: ${count(r.methods_used)}.`);
  return out;
}
export const settingRows = (p, rows) => [['Настройка', 'Сделок до 2026', 'Средняя, %', 'Прибыльных', '2026, средняя, %'], [...rows].sort((a, b) => (b.net_bps ?? -1e9) - (a.net_bps ?? -1e9))
  .map(r => [setting(r.config), count(r.trades), bp(r.net_bps), r.win_rate == null ? '—' : num(r.win_rate * 100, 1) + ' %', bp(r.sealed_bps)])];
