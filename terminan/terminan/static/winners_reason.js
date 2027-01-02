// Winners laid over losers (math/scripts/strategy_audit/winners_losers.py, winners_losers 1.0) in words: which conditions at the entry
// repeat among the profitable and among the losing trades of a strategy, and what a second run that knows them gives.
// Pure, used by strategy_reason.js and results.js; tests/js/winners_reason.test.mjs checks it.
import * as Research from './research_reason.js';
import {METHODS} from './known_reason.js';
import {MORE} from './more_words.js';
import {TRIGGERS} from './price_words.js';
import {news} from './news_words.js';
import {economy} from './economy_words.js';
import {chaos} from './chaos_words.js';
import {quantum} from './quantum_words.js';
import {SETUPS} from './smart_reason.js';
import {FOOTPRINT, FLOW} from './flow_reason.js';
import {TAPE, WAY} from './tape_reason.js';

export const FROM = {SIT: 'уровни без стопов', GRID: 'сетки', NN: 'нейросеть', MATH: 'гипотеза движка', AUD: 'ранний аудит', LEV: 'вход у уровней', VOL: 'сбор волатильности', DENS: 'отскок от крупной заявки',
  POC: 'возврат к главной цене', TAPE: 'стакан и лента', SCALP: 'скальпинг', SMC: 'смарт-мани', KNOWN: 'классический метод', MORE: 'классический метод', PA: 'прайс экшн', NEWS: 'новости', ECON: 'экономика', CHAOS: 'случайность и хаос', QUANT: 'квантовые формулы', FOOT: 'кластеры', FLOW: 'поток заявок', PRINTS: 'лента'};
const TF = {'1M': '1м', '15M': '15м', '1H': '1ч', '4H': '4ч', '1D': '1д', '1W': '1н'}, SCALP = {BO_BREAK: 'пробой уровня', BO_EATEN: 'пробой разъеденной заявки', RV_TURN: 'возврат после рывка', RV_GRID: 'возврат после рывка, вход частями'};
const UNTOUCHED = /^(UT|UR)_(POC|LVL)_(1M|15M|1H|4H|1D|1W)(?:_(BOUNCE|BREAK))?$/, NAME = new RegExp(`^WL_(?:(${Object.keys(FROM).join('|')})_([A-Z0-9_]+)|(U[TR]_[A-Z0-9_]+))$`);
const num = (v, d) => v.toFixed(d).replace('.', ','), count = v => (v || 0).toLocaleString('ru-RU'), bp = v => Number.isFinite(v) ? (v > 0 ? '+' : v < 0 ? '−' : '') + num(Math.abs(v) / 100, 3) + ' %' : '—';
const share = v => Number.isFinite(v) ? num(v * 100, 1) + ' %' : '—', when = t => new Date(t).toISOString().slice(0, 19).replace('T', ' ').replace(/:00$/, '') + ' UTC';

export function parse(run) {
  if (run === 'WL_ALL') return {winners: 'ALL', name: run};
  const m = NAME.exec(run || '');
  return m ? {winners: m[1] || 'UT', method: m[2] || m[3], name: run} : null;
}
function method(p) {
  const c = p.method;
  if (p.winners === 'UT') {
    const m = UNTOUCHED.exec(c), level = m && (m[2] === 'POC' ? 'POC ' : 'экстремум ') + TF[m[3]];
    return m ? (m[4] === 'BOUNCE' ? 'отскок от непробитого уровня: ' : m[4] ? 'пробой непробитого уровня: ' : 'к непробитому уровню: ') + level : c;
  }
  if (p.winners === 'SIT') { const m = /^([A-Z]+[123]?)_([FT])$/.exec(c), s = m && Research.SITUATIONS[m[1]]; return s?.[2][m[2]] ? `${s[0]}, вход ${s[2][m[2]]}` : c; }
  if (p.winners === 'KNOWN') return METHODS[c]?.[0] || c;
  if (p.winners === 'MORE') return MORE[c]?.[0] || c;
  if (p.winners === 'PA') return TRIGGERS[c]?.[0] || c;
  if (p.winners === 'NEWS') return news(c)?.[0] || c;
  if (p.winners === 'ECON') return economy(c)?.[0] || c;
  if (p.winners === 'CHAOS') return chaos(c)?.[0] || c;
  if (p.winners === 'QUANT') return quantum(c)?.[0] || c;
  if (p.winners === 'SMC') return SETUPS[c.replace(/^(SMC|GAP)_/, '')]?.[0] || c;
  if (p.winners === 'FOOT') return FOOTPRINT[c]?.[0] || c;
  if (p.winners === 'FLOW') return FLOW[c]?.[0] || c;
  if (p.winners === 'PRINTS') { const [setup, way] = c.split('_'); return TAPE[setup] ? `${TAPE[setup][0]}, ${WAY[way] || way}` : c; }
  if (p.winners === 'SCALP') return SCALP[c] || c;
  if (p.winners === 'NN') return Research.MODEL[c] || c;
  if (p.winners === 'GRID') { const m = /^(GRID|DCA)_([A-Z])_([A-Z]+)$/.exec(c); return m ? `${m[1] === 'GRID' ? 'сетка' : 'усреднение'} ${Research.SIDE[m[2]] || m[2]}, ${Research.END[m[3]] || m[3]}` : c; }
  if (p.winners === 'MATH') return c.replace(/^HY_0*(\d+)_0*(\d+)$/, '$1.$2');
  return c;
}
/** The strategy alone, for a table where the page already says what the run is. */
export const strategy = p => p.winners === 'ALL' ? 'все стратегии' : p.winners === 'UT' ? method(p) : `${FROM[p.winners]}: ${method(p)}`;
export const title = p => p.winners === 'ALL' ? 'все стратегии вместе: удачные против неудачных' : `${strategy(p)} · отбор по прошлым сделкам`;

const HOURS = ['', 'ночь и утро Азии (0–8 UTC)', 'утро Европы (8–13 UTC)', 'день США (13–21 UTC)', 'поздний вечер (21–24 UTC)'];
const PIECES = {hour: HOURS, weekday: ['', 'будни', 'выходные'], volatility_rank: ['', 'спокойный рынок', 'обычный рынок', 'бурный рынок'], wall_front: ['', 'плотности нет', 'плотность есть'], wall_back: ['', 'плотности нет', 'плотность есть']};
const FIFTH = ['', 'очень низко', 'ниже обычного', 'как обычно', 'выше обычного', 'очень высоко'];
/** «Дельта 15 мин, по сделке: от +20,0 %». Without bounds: in which fifth of the past the value was. */
export function condition(p, features) {
  const [name, text] = features[p.feature] || [p.feature, v => num(v, 2)], own = PIECES[p.feature];
  if (own) return own === HOURS || p.feature === 'weekday' || p.feature === 'volatility_rank' ? own[p.piece] : `${name}: ${own[p.piece].replace('плотности ', '').replace('плотность ', '')}`;
  if (p.lo == null && p.hi == null) return `${name}: ${FIFTH[p.piece]}`;
  return `${name}: ` + (p.lo == null ? 'меньше ' + text(p.hi) : p.hi == null ? 'от ' + text(p.lo) : `${text(p.lo)} … ${text(p.hi)}`);
}
export function reason(p, d, features) {
  const long = d.side > 0 ? 'лонг' : 'шорт';
  return {setup: `${when(d.signal_ms)}: ${long}. Вход стратегии ${d.source} ${d.source_version}, вариант ${d.source_variant}.`,
    rule: d.because.length ? 'вход похож на прибыльные сделки прошлого больше, чем на убыточные; ниже самые весомые условия, не больше трёх' : 'в прошлом сделки ничем не отличались, поэтому вход взят без отбора',
    checks: (d.checks || []).length, checkNames: ['использовано только прошлое', 'условия найдены на сделках, закрытых за неделю до периода'].slice(0, (d.checks || []).length), met: true,
    conditions: d.because.map(([feature, piece, sign]) => ({ok: sign ? sign > 0 : null, text: condition({feature, piece}, features) + (sign < 0 ? ' — довод против' : '')})), others: []};
}
const RULE = {ALL: 'все сделки, без отбора', TOP: 'лучшая треть по условиям (основной отбор)', NO_BAD: 'без сделок с плохими условиями', TREE: 'лучшая треть по модели, которая сочетает условия', LUCK: 'контроль: условия, найденные на случайности'};
export const setting = c => RULE[c] || c;
export function summary(p, r, features = {}) {
  if (p.winners === 'ALL') return [`Разобрано стратегий: ${count(r.strategies)}, сделок: ${count(r.trades)}.`];
  const out = [`Вывод: ${r.verdict}.`], a = r.before, b = r.whole_history || {}, c = r.covered || {}, x = r.rules?.TOP;
  out.push(`Сделки с ${c.first} по ${c.last}. До 2026 года прибыльных ${count(r.winners)}, убыточных ${count(r.losers)}.`);
  if (!x) { out.push('Сделок мало: сравнивать прибыльные с убыточными рано.'); return out; }
  out.push(`По отдельному условию входа прибыльные и убыточные сделки совпадают в среднем на ${share(r.same_share)}.`);
  const list = (kind, word) => { const q = (r.patterns || []).filter(z => z.kind === kind).slice(0, 4); if (q.length) out.push(`${word}: ` + q.map(z => `${condition(z, features)} (${share(z.of_winners)} прибыльных, ${share(z.of_losers)} убыточных)`).join('; ') + '.'); };
  list('good', 'Чаще у прибыльных'); list('bad', 'Чаще у убыточных');
  if (!r.patterns?.length) out.push('Условий, которые отличали бы прибыльные сделки от убыточных устойчиво, не нашлось.');
  out.push(`Новый прогон до 2026: было ${bp(a.net_bps)} на сделку (прибыльных ${share(a.win_rate)}, сделок ${count(a.trades)}), стало ${bp(b.net_bps)} (${share(b.win_rate)}, ${count(b.trades)}). ` +
    (x.better ? 'Улучшение надёжное и сохранилось в 2026 году.' : 'Улучшение не доказано.'));
  const s = r.sealed_before || {}, h = r.holdout || {};
  out.push(h.trades ? `2026 год: было ${bp(s.net_bps)}, стало ${bp(h.net_bps)}, сделок ${count(h.trades)}.` : '2026 год: сделок нет.');
  return out;
}
export function settingRows(p, rows) {
  const order = Object.keys(RULE);
  return [['Какие сделки взяты', 'Сделок до 2026', 'Средняя, %', 'Прибыльных', 'Сумма, %', 'Наибольшая просадка, %', 'Лучше на, %', '2026, средняя, %'], [...rows].sort((a, b) => order.indexOf(a.config) - order.indexOf(b.config))
    .map(r => [setting(r.config), count(r.trades), bp(r.net_bps), share(r.win_rate), r.total_pct == null ? '—' : num(r.total_pct, 0), r.fall_pct == null ? '—' : num(r.fall_pct, 0), r.better_by_bps == null ? '—' : bp(r.better_by_bps) + (r.better ? ' ✓' : ''), bp(r.sealed_bps)])];
}
