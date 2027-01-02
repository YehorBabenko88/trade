// Two families in words: a long and a short at once (math/scripts/strategy_audit/run_pairs.py, hedge_pairs 1.0) and what the automatic
// search found (auto_search.py, auto_search 1.0): an entry, its conditions and an exit.
// Pure, used by strategy_reason.js and results.js; tests/js/search_reason.test.mjs checks it.
import * as Winners from './winners_reason.js';

const num = (v, d) => v.toFixed(d).replace('.', ','), count = v => (v || 0).toLocaleString('ru-RU'), when = t => new Date(t).toISOString().slice(0, 16).replace('T', ' ') + ' UTC';
const bp = v => Number.isFinite(v) ? (v > 0 ? '+' : v < 0 ? '−' : '') + num(Math.abs(v) / 100, 3) + ' %' : '—', share = v => Number.isFinite(v) ? num(v * 100, 1) + ' %' : '—';
const pc = v => String(+(+v).toFixed(3)).replace('.', ',') + ' %', far = v => pc(v * 100);
const ENTRY = {MARKET: 'обе стороны сразу по рынку', STOP: 'стоп-заявки по обе стороны от цены', LIMIT: 'лимитные заявки по обе стороны от цены'};
export const HEDGES = Object.freeze({BOTH: 'без хеджа, каждая сторона до своего выхода', EVEN: 'после прибыли одной стороны другая закрывается в ноль', HALF: 'после прибыли одной стороны другая режется вдвое',
  TRAIL: 'после прибыли одной стороны за другой идёт стоп', REOPEN: 'закрытая с прибылью сторона открывается снова', ADD: 'после стопа одной стороны другая удваивается'});
const WHY = {1: 'взяла прибыль', 2: 'закрыта стопом', 3: 'закрыта по сроку', 4: 'ещё открыта', 5: 'ликвидирована', 6: 'закрыта по правилу хеджа'};
const PAIR = /^HP_(MARKET|STOP|LIMIT)_(SL|LIQ)_(BOTH|EVEN|HALF|TRAIL|REOPEN|ADD)_(BASE|WF)$/, FOUND = /^AS_(\d{3})_(\d{2})$/;

export function parse(run) {
  const p = PAIR.exec(run || '');
  if (p) return {search: 'PAIR', entry: p[1], stop: p[2] === 'SL', hedge: p[3], role: p[4], name: run};
  if (run === 'AS_ALL') return {search: 'ALL', name: run};
  const f = FOUND.exec(run || '');
  return f ? {search: 'FOUND', test: +f[1], place: +f[2], name: run} : null;
}
export const levelName = p => p.search === 'PAIR' ? 'цена входа' : 'цена решения';
export const title = p => p.search === 'ALL' ? 'автопоиск: весь перебор' : p.search === 'FOUND' ? `автопоиск: находка ${p.place} проверки ${p.test}`
  : `лонг и шорт: ${ENTRY[p.entry]} · ${p.stop ? 'со стопом' : 'без стопа, до ликвидации'} · ${HEDGES[p.hedge]} · ${p.role === 'BASE' ? 'заданные параметры' : 'параметры по прошлому'}`;

/** «STOP0.2/tp1/sl0.5/TRAIL» in words. */
export function setting(text) {
  const m = /^(MARKET|STOP|LIMIT)([\d.]*)\/tp([\d.]+)\/(?:sl([\d.]+)|([\d.]+)x)\/([A-Z]+)$/.exec(text || '');
  if (!m) return text;
  return `${ENTRY[m[1]]}${m[2] ? ' на ' + pc(m[2]) : ''}, прибыль ${pc(m[3])}, ${m[4] ? 'стоп ' + pc(m[4]) : `плечо ${m[5]}x без стопа`}, ${HEDGES[m[6]] || m[6]}`;
}
/** The entry of a combination: a strategy of a journal, or simply every four hours. */
export function entry(method) {
  if (method === 'CLOCK') return 'каждые 4 часа, без сигнала';
  if (method.startsWith('POOL_MATH_')) return `редкие формулы движка вместе, раунд ${+method.slice(10)}`;
  if (method.startsWith('POOL_')) return `редкие стратегии вместе: ${Winners.FROM[method.slice(5)] || (method === 'POOL_UT' ? 'непробитые уровни' : method.slice(5))}`;
  const p = Winners.parse('WL_' + method);
  return p ? Winners.strategy(p) : method;
}
const long = m => m % 1440 === 0 ? `${m / 1440} дн` : m % 60 === 0 ? `${m / 60} ч` : `${m} мин`;
export function exit(e) {
  const [kind, a, b, c, d] = e;
  if (kind === 'OWN') return 'как у самой стратегии';
  if (kind === 'FIX') return [a ? 'прибыль ' + far(a) : '', b ? 'стоп ' + far(b) : '', `не дольше ${long(c)}`].filter(Boolean).join(', ');
  if (kind === 'LIQ') return `прибыль ${far(a)}, без стопа, плечо ${b}x до ликвидации`;
  if (kind === 'TRAIL') return `стоп идёт за ценой на ${far(a)}, не дольше ${long(b)}`;
  if (kind === 'PAIR') return `лонг и шорт вместе, прибыль ${far(a)}, ${b ? 'стоп ' + far(b) : `плечо ${c}x без стопа`}, ${HEDGES[d]}`;
  return e.join(' ');
}
const FIFTH = ['нет данных', 'очень низко', 'ниже обычного', 'как обычно', 'выше обычного', 'очень высоко'];
/** [name, piece, words]: parameters have their own names on the page, mathematical words bring theirs. */
export const condition = ([feature, piece, words], features) => typeof words === 'string' ? `${words}: ${FIFTH[piece]}` : Winners.condition({feature, piece}, features);

export function reason(p, d, features) {
  const side = d.side > 0 ? 'лонг' : 'шорт';
  if (p.search === 'PAIR') return {setup: `${when(d.signal_ms)}: лонг и шорт одновременно, это ${side}${d.leg > 2 ? ', открыт позже' : ''}. ${setting(d.setting)}.`, rule: 'сигнала нет, пара открывается каждые 4 часа' + (WHY[d.why] ? `; эта сторона ${WHY[d.why]}` : ''), met: true,
    checks: (d.checks || []).length, checkNames: (d.checks || []).map(c => CHECKS[c] || c), conditions: [], others: []};
  return {setup: `${when(d.signal_ms)}: ${d.exit[0] === 'PAIR' ? 'лонг и шорт вместе' : side}. Вход: ${entry(d.method)}.`, rule: `выход: ${exit(d.exit)}`, met: true, checks: (d.checks || []).length,
    checkNames: ['использовано только прошлое', 'условия найдены на сделках до 2024 года'].slice(0, (d.checks || []).length),
    conditions: d.because.map(([feature, piece, , words]) => ({ok: null, text: condition([feature, piece, words], features)})), others: []};
}
const CHECKS = {fill_price: 'цена входа есть в минуте', exit_price: 'цена выхода есть в минуте', no_earlier_exit: 'раньше выхода не было', margin_is_the_most_lost: 'потеря не больше залога', result_adds_up: 'результат сходится'};
const PART = {search: '2020–2023, здесь искали', check: '2024–2025, одна проверка', sealed: '2026, только показано', fresh: 'после находки, новые сделки'};
export function summary(p, r, features = {}) {
  if (p.search === 'ALL') return [`Сравнено сочетаний: ${count(r.tried)}. Проверено: ${count(r.tested)}, подтвердилось: ${count(r.confirmed)}.`];
  const out = [`Вывод: ${r.verdict}.`], w = r.walk_forward || {}, h = r.holdout || {};
  if (p.search === 'FOUND') {
    out.push(`Вход: ${entry(r.method)}. Выход: ${exit(r.exit)}.`, r.conditions.length ? 'Условия: ' + r.conditions.map(c => condition([c[0], c[1], c[3]], features)).join('; ') + '.' : 'Условий нет.');
    out.push(`Проверка 2024–2025: ${bp(w.net_bps)} на сделку, сделок ${count(w.trades)}. ` + (r.confirmed ? 'Порог пройден.' : 'Порог не пройден: это могла быть случайность.'));
    out.push(h.trades ? `2026 год: ${bp(h.net_bps)}, сделок ${count(h.trades)}.` : '2026 год: сделок нет.');
    out.push(r.fresh?.trades ? `Новые сделки после находки: ${count(r.fresh.trades)}, ${bp(r.fresh.net_bps)}.` : 'Новых сделок после находки пока нет.');
    return out;
  }
  const d = r.default || {};
  if (d.trades) out.push(`Заданные параметры (${setting(d.setting)}) до 2026: ${bp(d.net_bps)} на пару, пар ${count(d.trades)}, прибыльных ${share(d.win_rate)}.`);
  if (w.trades) out.push(`Параметры, выбранные каждые полгода по прошлому: ${bp(w.net_bps)} на пару, пар ${count(w.trades)}, прибыльных ${share(w.win_rate)}.`);
  out.push(h.trades ? `2026 год: ${bp(h.net_bps)}, пар ${count(h.trades)} (${setting(h.setting)}).` : '2026 год: пар нет.');
  return out;
}
export function settingRows(p, rows) {
  if (p?.search !== 'PAIR') return [['Период', 'Сделок', 'Средняя, %', 'Прибыльных'], rows.map(r => [PART[r.config] || r.config, count(r.trades), bp(r.net_bps), share(r.win_rate)])];
  return [['Параметры', 'Пар до 2026', 'Средняя на пару, %', 'Без расходов, %', 'Прибыльных', 'Худшая пара, %', 'Обе в минус', '2026, средняя, %'], [...rows].sort((a, b) => (b.net_bps ?? -1e9) - (a.net_bps ?? -1e9))
    .map(r => [setting(r.config), count(r.trades), bp(r.net_bps), bp(r.gross_bps), share(r.win_rate), bp(r.worst_bps), share(r.both_lost), bp(r.sealed_bps)])];
}
