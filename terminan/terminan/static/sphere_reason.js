// The phase sphere, levels as "black holes" and pi (math/scripts/strategy_audit/sphere_hypotheses.py, sphere_journal.py; phase_sphere 1.0)
// in words: why a trade was entered and how it was led.
// Pure, used by strategy_reason.js; tests/js/sphere_reason.test.mjs compares the names with the Python files.

/** hypothesis: [name, why it is entered]. */
export const IDEAS = Object.freeze({
  SPHERE_B1: ['взрыв после затишья', 'рынок долго был сжат, затем резко ожил, и все его показатели пошли в одну сторону; вход в сторону этого движения'],
  SPHERE_B2: ['зеркало времени', 'после взрыва ждём путь, который раньше вёл к взрывам в другую сторону, прочитанный задом наперёд; вход, если он обещает не меньше 1 % чистыми'],
  SPHERE_B3: ['против взрыва без направления', 'рынок резко ожил после затишья, но его показатели смотрят в разные стороны; вход против движения'],
  GRAVITY_G1: ['притяжение к уровню', 'рядом уровень, где прошло много объёма или стоит много вероятных ликвидаций; вход к нему'],
  GRAVITY_G2: ['бегство от уровня', 'цена быстро уходит от уровня с большим объёмом; вход в сторону ухода'],
  GRAVITY_G3: ['каскад ликвидаций', 'цена пересекла место, где вероятно стоят ликвидации; вход в ту же сторону'],
  GRAVITY_ACCRETION: ['рост заявок у уровня', 'перед касанием уровня заявок рядом с ценой стало больше обычного; вход от уровня'],
  GRAVITY_EVAPORATION: ['снятая или съеденная заявка', 'с одной стороны стакана разом исчезли крупные заявки; вход в эту сторону'],
  GRAVITY_LIQUIDATIONS: ['каскад по настоящим ликвидациям', 'нужна история ликвидаций Bybit'],
  GRAVITY_BITFINEX: ['каскад закрытий на Bitfinex', 'на бирже Bitfinex разом закрыли силой много позиций; вход в сторону этих закрытий'],
  PI_1: ['полуоборот на π', 'линия, составленная из последних свечей, повернулась на пол-оборота (π); вход против движения этих свечей'],
  PI_2: ['прямой путь', 'последние свечи шли почти по прямой, прямее обычного; вход по их движению'],
});
const ROLE = {BASE: 'заданные параметры', WF: 'параметры по прошлому'}, NAME = /^((?:SPHERE|GRAVITY|PI)_[A-Z0-9]+)(?:_(BASE|WF))?$/;
const LACK = {NO_BOOK_HISTORY: 'нет истории стакана', NO_LIQUIDATION_HISTORY: 'нет истории ликвидаций', NO_DERIVATIVES_HISTORY: 'нет истории открытого интереса', NO_TRADE_HISTORY: 'нет истории сделок'};
const CHECKS = {signal_before_fill: 'сигнал известен до входа', fill_is_next_open: 'вход по открытию следующей минуты', exit_matches_prices: 'выход совпал с ценами минут', target_nets_1pct: 'цель от 1 % чистыми'};

const fin = Number.isFinite, num = (v, d) => v.toFixed(d).replace('.', ','), count = v => (v || 0).toLocaleString('ru-RU');
const bp = v => fin(v) ? (v > 0 ? '+' : v < 0 ? '−' : '') + num(Math.abs(v) / 100, 3) + ' %' : 'нет данных', share = v => fin(v) ? num(v * 100, 1) + ' %' : 'нет данных';
const price = v => v.toLocaleString('ru-RU', {maximumFractionDigits: 1}), when = t => new Date(t).toISOString().slice(0, 16).replace('T', ' ') + ' UTC', big = s => s[0].toUpperCase() + s.slice(1);
const time = m => m % 1440 === 0 ? (m === 1440 ? 'сутки' : m / 1440 + ' сут') : m / 60 + ' ч';

export function parse(run) {
  const m = NAME.exec(run || '');
  return m && Object.hasOwn(IDEAS, m[1]) ? {sphere: m[1], role: m[2] || null, name: run} : null;
}
export const levelName = p => p.sphere.startsWith('GRAVITY') ? 'уровень' : 'цена входа';
export const title = p => IDEAS[p.sphere][0] + (p.role ? ` · ${ROLE[p.role]}` : '');

const PART = [
  [/^qlo([\d.]+)$/, m => `затишье: тише, чем ${num((1 - m[1]) * 100, 0)} % последних 30 дней`],
  [/^qhi([\d.]+)$/, m => `взрыв сильнее ${num(m[1] * 100, 1)} % минут`],
  [/^k(\d+)$/, m => `согласованность от ${m[1]}`],
  [/^(HVN|LIQ)$/, m => m[1] === 'HVN' ? 'уровень объёма' : 'вероятные ликвидации'],
  [/^r(\d+)-(\d+)$/, m => `расстояние ${m[1]}–${m[2]} обычных хода`],
  [/^v([\d.]+)$/, m => `скорость от ${num(+m[1], 1)} обычных ходов`],
  [/^(any|high)$/, m => m[1] === 'any' ? 'любой каскад' : 'только когда всплески порождают новые'],
  [/^d(\d+)$/, m => `рост заявок против ${m[1]} прошлых минут`],
  [/^(pulled|eaten)$/, m => m[1] === 'pulled' ? 'заявки сняли' : 'заявки съели'],
  [/^f([\d.]+)$/, m => `закрытий больше, чем в ${num(m[1] * 100, 1)} % минут`],
  [/^N(\d+)$/, m => `${m[1]} минутных свечей`],
  [/^(unit|body)$/, m => m[1] === 'unit' ? 'все свечи равны' : 'длина по телу свечи'],
  [/^(\d+)m$/, m => `держать до ${time(+m[1])}`],
];
/** «qlo0.1/qhi0.995/k10/240m» in words. */
export const setting = text => (text || '').split('/').map(x => { for (const [re, say] of PART) { const m = re.exec(x); if (m) return say(m); } return x; }).join(', ');

export function reason(p, d) {
  const v = d.values || {}, others = [];
  if (fin(d.level)) others.push(['Уровень', price(d.level)]);
  if (fin(v.u)) others.push(['Минута необычнее', num(v.u * 100, 2) + ' % минут за 30 дней']);
  if (fin(v.kappa)) others.push(['Согласованность показателей', num(v.kappa, 1)]);
  if (fin(v.candles)) others.push(['Свечей в линии', String(v.candles)]);
  if (fin(v.turn)) others.push(['Поворот линии', num(Math.abs(v.turn), 2) + ' π']);
  if (fin(v.sinuosity)) others.push(['Путь длиннее прямой', '×' + num(Math.exp(v.sinuosity), 1)]);
  return {checks: (d.checks || []).length, checkNames: (d.checks || []).map(c => CHECKS[c] || c), conditions: [], met: true,
    setup: `${big(IDEAS[p.sphere][1])}. ${d.side > 0 ? 'Лонг' : 'Шорт'}, вход ${when(d.signal_ms)}.`, rule: big(setting(d.setting)), others};
}

export function summary(p, r) {
  if (r.refused) return [`Не проверялась: ${r.refused.map(x => LACK[x] || x).join(', ')}.`];
  const b = r.whole_history || {}, w = r.walk_forward || {}, h = r.holdout || {}, of = x => `${bp(x.net_bps)} на сделку, сделок ${count(x.trades)}, прибыльных ${share(x.win_rate)}`;
  const out = [`Вывод: ${r.verdict || 'слишком мало сделок'}.`];
  if (b.trades) out.push(`Заданные параметры, до 2026 года: ${of(b)}.`);
  out.push(w.trades ? `Параметры по прошлому, 2022–2025: ${of(w)}${fin(w.net_ci?.[0]) ? ` (возможный разброс ${bp(w.net_ci[0])} … ${bp(w.net_ci[1])})` : ''}; без расходов ${bp(w.gross_bps)}.` : 'Для выбора параметров по прошлому сделок слишком мало.');
  if (fin(r.random_bps)) out.push(`Случайные входы с теми же стопом и целью: ${bp(r.random_bps)}.`);
  out.push(h.trades ? `2026 год: ${of(h)}.` : '2026 год: сделок нет.');
  return out;
}
export const settingRows = (p, rows) => [['Параметры', 'Сделок до 2026', 'Средняя, %', 'Без расходов, %', 'Прибыльных'],
  [...rows].sort((a, b) => (b.net_bps ?? -1e9) - (a.net_bps ?? -1e9)).map(r => [setting(r.config), count(r.trades), bp(r.net_bps), bp(r.gross_bps), share(r.win_rate)])];
