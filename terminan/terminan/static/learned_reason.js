// Words for the rules learned from other traders (math/scripts/strategy_audit/trader_rules.py) and for two families made from the trades of all other strategies: moving stop and take-profit
// (math/scripts/strategy_audit/run_moving.py) and the model that learns from every trade (run_learning.py).
// Pure, used by strategy_reason.js; tests/js/learned_reason.test.mjs checks it.
const FROM = {SIT: 'ситуации у уровней', UT: 'неперебитые уровни', GRID: 'сетки и усреднение', NN: 'нейросети', MATH: 'гипотезы матдвижка', AUD: 'аудит стратегий', LEV: 'уровни (legacy_grid)',
  VOL: 'сбор волатильности', DENS: 'отскок от плотностей', POC: 'возврат к POC', TAPE: 'стакан и лента', SCALP: 'скальпинг', SMC: 'смарт-мани и гэпы', KNOWN: 'известные методы', MORE: 'известные методы, вторая часть', PA: 'прайс экшн', NEWS: 'новости', FOOT: 'футпринт', FLOW: 'поток ордеров и волатильность', PRINTS: 'лента: ускорение и рисунки'};
export const MODES = Object.freeze({FIXED: 'неподвижные стоп и цель', TRAIL: 'стоп идёт за ценой, цели нет', TIGHT: 'стоп подтягивается вдвое ближе после первой прибыли',
  LADDER: 'стоп и цель вместе сдвигаются за ценой', MELT: 'стоп идёт за ценой, цель со временем приближается'});
const NAME = new RegExp(`^(${Object.keys(FROM).join('|')})(\\d)_([A-Z0-9_]+)$`), PORTFOLIO = /^PORTFOLIO_(EVERY|ONE)(_MOVING)?$/;
const num = (v, d) => v.toFixed(d).replace('.', ','), pc = (v, d = 2) => Number.isFinite(v) ? (v > 0 ? '+' : '') + num(v, d) + ' %' : '—', bp = v => pc(Number.isFinite(v) ? v / 100 : NaN, 3);
const count = v => (v || 0).toLocaleString('ru-RU'), when = t => new Date(t).toISOString().slice(0, 19).replace('T', ' ').replace(/:00$/, '') + ' UTC';

export const WHOM = Object.freeze({ALL: 'все трейдеры', LEAD: 'ведущие трейдеры OKX', EARN: 'трейдеры с доказанной прибылью', SCALP: 'трейдеры, что держат меньше часа', DAY: 'внутридневные трейдеры', SWING: 'трейдеры, что держат дольше суток'});
const MODEL = {TREE: 'правило из трёх вопросов', BOOST: 'модель по всем показателям'}, TRADERS = new RegExp(`^(TR_(${Object.keys(WHOM).join('|')})_(TREE|BOOST))_(BASE|WF)$`);
const LEAVE = {median: 'цель и стоп как у них в среднем', wide: 'их дальние цель и стоп', time: 'выход через их обычное время', patient: 'их цель, без стопа, до недели'};
export function parse(run) {
  const t = TRADERS.exec(run || '');
  if (t) return {learned: 'PEOPLE', name: t[1], whom: t[2], model: t[3], role: t[4]};
  let m = PORTFOLIO.exec(run || '');
  if (m) return {learned: 'MODEL', name: run, every: m[1] === 'EVERY', moving: !!m[2]};
  m = NAME.exec(run || '');
  if (!m) return null;
  const rest = /^LEARNED(_MOVING)?$/.exec(m[3]);
  if (rest) return {learned: 'MODEL', name: run, from: m[1], version: m[2], moving: !!rest[1]};
  return {learned: 'MOVE', name: run, from: m[1], version: m[2], variant: m[3].replace(/_WF$/, '')};
}
export function title(p) {
  const exits = p.moving ? ' · с подвижными стопом и целью' : '';
  if (p.learned === 'PEOPLE') return `${WHOM[p.whom]} · ${MODEL[p.model]} · ${p.role === 'BASE' ? 'заданные параметры' : 'параметры по прошлому'}`;
  if (p.learned === 'MOVE') return `${FROM[p.from]} ${p.version}: ${p.variant} · подвижные стоп и цель`;
  return (p.from ? `${FROM[p.from]} ${p.version}: входы, отобранные моделью` : p.every ? 'все стратегии вместе: лучшее предложение каждой минуты' : 'все стратегии вместе: одна сделка за раз') + exits;
}
/** «LADDER/2atr», «forecast>5bp» in words. */
export function setting(text) {
  const own = /^(\d+)%\/(\w+)$/.exec(text);
  if (own && LEAVE[own[2]]) return `${own[1]} % самых похожих моментов, ${LEAVE[own[2]]}`;
  const f = /^forecast>(\d+)bp$/.exec(text);
  if (f) return +f[1] ? `прогноз выше ${bp(+f[1]).replace('+', '')}` : 'прогноз выше нуля';
  const m = /^(\w+)\/([\d.]+)(atr|bp)$/.exec(text);
  return m && MODES[m[1]] ? `${MODES[m[1]]}, расстояние ${m[3] === 'atr' ? `${m[2]} × часовой размах` : pc(m[2] / 100).replace('+', '')}` : text;
}
const CHECKS = {learned_after_history: 'правило выучено на сделках после этой истории', fill_is_next_open: 'вход по открытию следующей минуты', exit_matches_prices: 'выход совпал с ценами минут', entry_in_its_minute: 'цена входа была на рынке', same_exit: 'второй расчёт дал тот же выход', exit_price_traded: 'цена выхода была на рынке', result_adds_up: 'результат сходится',
  past_only: 'использовано только прошлое', closed_before_taught: 'модель училась на сделках, закрытых за неделю до периода'};
const OWN = {strategy: 'какая стратегия', side: 'направление', take_profit_bp: 'расстояние до цели', stop_bp: 'расстояние до стопа'};
const MATH = {RIEMANN: 'риманова геометрия', FISHER: 'геометрия Фишера', ROUGH: 'сигнатуры путей', ALGEBRA: 'алгебраические кривые', TOPOLOGY: 'топология', OPERATOR: 'оператор Купмана',
  INFORMATION: 'теория информации', TRANSPORT: 'оптимальный транспорт', MATRIX: 'спектр матриц', FRACTAL: 'фракталы', CURVE: 'геометрия кривой', SPHERE: 'углы на сфере', HAWKES: 'самовозбуждение',
  TAILS: 'хвосты распределения', SPECTRUM: 'гармоники', ZEROS: 'нули пути', ZETA: 'следы и дзета-функция переходов', GRAPH: 'графы видимости', RECUR: 'рекуррентность', WAVE: 'вейвлеты', COPULA: 'копулы', CHANGE: 'точка перелома', DIFFUSION: 'диффузия',
  TROPICAL: 'тропическая алгебра', FLUID: 'течение жидкости', TURNPI: 'поворот π', TORTUOSITY: 'извилистость',
  FIBONACCI: 'числа Фибоначчи', GOLDEN: 'золотое сечение', DIMENSION: 'размерность графика', TAKENS: 'вложение Такенса',
  GLOBE: 'сфера знаний', NEWS: 'новости', ECON: 'экономика', CHANCE: 'случайность', UNCERTAIN: 'неопределённость', CHAOS: 'теория хаоса', QMECH: 'квантовая механика', QED: 'квантовая электродинамика', QCHEM: 'квантовая химия', QSTAT: 'квантовая статистика', STATS: 'статистические тесты', PLACES: 'другие биржи', FORCED: 'ликвидации', CROWD: 'крупные игроки и толпа', LADDER: 'футпринт', BSDE: 'обратные стохастические уравнения', CAUSAL: 'каузальный вывод', COMPLEXITY: 'сложность', CONCENTRATION: 'концентрация',
  CRITICAL: 'критические явления', GAME: 'теория игр', KERNEL: 'ядра', LIE: 'группы Ли', MALLIAVIN: 'исчисление Маллявэна', MEANFIELD: 'игры среднего поля', METRIC: 'метрическая геометрия', NETWORK: 'нейронные сети', PADIC: 'p-адический анализ', QUANTUM: 'квантовая вероятность',
  REINFORCE: 'обучение с подкреплением', RESERVOIR: 'резервуарные вычисления', SERIES: 'временные ряды', SHEAF: 'пучки и категории', SOLITON: 'солитоны', SPDE: 'стохастические уравнения в частных производных', STOPPING: 'оптимальная остановка', SYMPLECTIC: 'симплектическая геометрия', TENSOR: 'тензоры', LYAPUNOV: 'конечновременное расхождение', SHANNON: 'энтропия Шеннона'};
export function inputName(name, features = {}) {
  if (OWN[name]) return OWN[name];
  if (features[name]) return features[name][0];
  const [space, output] = name.split('.');
  return output && MATH[space.split('_')[0]] ? `${MATH[space.split('_')[0]]} (${output})` : name;
}
export function reason(p, d, features) {
  if (p.learned === 'PEOPLE') return {setup: `${when(d.signal_ms)}: ${d.side > 0 ? 'лонг' : 'шорт'}. Рынок похож на моменты, когда входили ${WHOM[p.whom]}.`, rule: `${MODEL[p.model]}; сходство ${pc(d.score * 100, 0).replace('+', '')}`,
    checks: (d.checks || []).length, checkNames: (d.checks || []).map(c => CHECKS[c] || c), met: true, conditions: [], others: Object.entries(d.values || {}).filter(([, v]) => v != null).map(([k, v]) => [inputName(k, features), features?.[k] ? features[k][1](v) : num(v, 2)])};
  const long = d.side > 0 ? 'лонг' : 'шорт', from = `Вход стратегии ${d.source} ${d.source_version}, вариант ${d.source_variant}`;
  const checks = {checks: (d.checks || []).length, checkNames: (d.checks || []).map(c => CHECKS[c] || c), met: true, conditions: []};
  if (p.learned === 'MOVE') return {setup: `${when(d.signal_ms)}: ${long}. ${from}.`,
    rule: `${MODES[d.mode]}; расстояние ${pc(d.distance_bps / 100).replace('+', '')}; сдвигов за сделку: ${d.moves}`, ...checks, others: []};
  const value = (k, v) => v == null ? 'нет данных' : k === 'strategy' ? d.source : k === 'side' ? long : /_bp$/.test(k) ? pc(v / 100).replace('+', '') : features?.[k] ? features[k][1](v) : num(v, 2);
  return {setup: `${when(d.signal_ms)}: ${long}. ${from}. Модель ждала ${pc(d.forecast_bps / 100, 3)} после издержек.`,
    rule: 'вход берётся, когда прогноз выше нуля; ниже — что сильнее всего повлияло на прогноз', ...checks, others: Object.entries(d.because || {}).map(([k, v]) => [inputName(k, features), value(k, v)])};
}
export function summary(p, r) {
  const out = [`Вывод: ${r.verdict}.`], w = r.walk_forward || {}, h = r.holdout || {};
  const range = x => `${bp(x.net_bps)} на сделку (возможный разброс ${bp(x.net_ci?.[0])} … ${bp(x.net_ci?.[1])}), сделок ${count(x.trades)}`;
  if (p.learned === 'PEOPLE') {
    const l = r.learned || {}, q = r.random_control || {};
    out.push(`Выучено на ${count(l.entries)} входах 2026 года, трейдеров: ${count(l.traders)}. Входы незнакомых трейдеров правило узнаёт с точностью AUC ${Number.isFinite(l.auc_strangers) ? num(l.auc_strangers, 2) : '—'} (0,5 — случайность).`);
    if (l.rule) out.push('Правило: ' + l.rule.map(([f, op, v]) => `${f} ${op} ${v}`).join(' и ') + '.');
    if (w.trades) out.push(`Незнакомая история до 2026: ${range(w)}. Случайные входы: ${bp(q.net_bps)}.`);
    if (h.trades) out.push(`Месяцы, на которых правило училось (не проверка): ${range(h)}.`);
    return out;
  }
  if (p.learned === 'MOVE') {
    const b = r.whole_history || {};
    if (b.trades) out.push(`Стоп и цель сдвигаются вместе (${setting(r.default)}), вся история: ${range(b)}.` + (Number.isFinite(b.original_net_bps) ? ` Со своим выходом стратегии: ${bp(b.original_net_bps)}.` : ''));
    if (w.trades) out.push(`Вид выхода по прошлому, до 2026: ${range(w)}. Против таких же неподвижных стопа и цели: ${bp(w.better_than_fixed_bps?.[0])} (${bp(w.better_than_fixed_bps?.[1])} … ${bp(w.better_than_fixed_bps?.[2])}).`);
  } else {
    const a = r.without_model || {};
    if (w.trades) out.push(`Отобрано моделью до 2026: ${range(w)}. Без отбора: ${bp(a.net_bps)}, сделок ${count(a.trades)}.`);
    if (h.trades) out.push(`2026 год без отбора: ${bp(a.sealed_bps)}, сделок ${count(a.sealed_trades)}.`);
  }
  out.push(h.trades ? `2026 год: ${range(h)}.` : '2026 год: сделок нет.');
  return out;
}
export function settingRows(p, rows) {
  return [['Параметры', 'Сделок до 2026', 'Средняя, %', 'Прибыльных', 'Сделок в 2026', '2026, средняя, %'], [...rows].sort((a, b) => (b.net_bps ?? -1e9) - (a.net_bps ?? -1e9)).map(r => [setting(r.config),
    count(r.trades), bp(r.net_bps), r.win_rate == null ? '—' : num(r.win_rate * 100, 1) + ' %', count(r.sealed_trades), bp(r.sealed_bps)])];
}
