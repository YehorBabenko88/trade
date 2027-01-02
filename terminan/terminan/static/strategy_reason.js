// Why a simulated trade was entered, in words: the variant's name and the values
// Grid stored with the signal -> short lines. Pure (no DOM, no network);
// static/strategy_view.js shows it; tests/js/strategy_reason.test.mjs checks it.
// The rules are those of math/scripts/strategy_audit/run_untouched.py (version 1.0, frozen);
// the scalping strategies are in scalper_reason.js, situations, grids and networks in research_reason.js.
import * as Scalper from './scalper_reason.js';
import * as Research from './research_reason.js';
import * as Learned from './learned_reason.js';
import * as Smart from './smart_reason.js';
import * as Known from './known_reason.js';
import * as Flow from './flow_reason.js';
import * as Winners from './winners_reason.js';
import * as Search from './search_reason.js';
import * as Sphere from './sphere_reason.js';
import * as Tape from './tape_reason.js';
import * as Accounts from './accounts_reason.js';
import * as Conductor from './conductor_reason.js';
import * as Designed from './designed_reason.js';

const pct = (v, d = 1) => (v > 0 ? '+' : '') + (v * 100).toFixed(d).replace('.', ',') + ' %';
const x = v => '×' + v.toFixed(2).replace('.', ',');
const n = d => v => v.toFixed(d).replace('.', ',');
const signed = v => (v > 0 ? '+' : '') + v;
const REGIME = ['спокойный', 'обычный', 'бурный'];

/** indicator: [name, value -> text]. «По сделке» = plus means in the direction of the trade. */
export const FEATURES = Object.freeze({
  delta_5m: ['Дельта 5 мин, по сделке', pct], delta_15m: ['Дельта 15 мин, по сделке', pct], delta_60m: ['Дельта 1 ч, по сделке', pct],
  delta_240m: ['Дельта 4 ч, по сделке', pct], delta_1440m: ['Дельта суток, по сделке', pct],
  volume_x: ['Объём 15 мин к обычному', x], trade_size_x: ['Размер сделок к обычному', x], move_15m: ['Движение 15 мин, по сделке', v => pct(v, 2)],
  run: ['Минут подряд с перевесом, по сделке', signed],
  imbalance: ['Перевес стакана, по сделке', pct], front_left: ['Осталось объёма на пути', x], back_left: ['Осталось объёма позади', x],
  eaten_front: ['Съедено на пути', x], pulled_front: ['Снято на пути', x], eaten_back: ['Съедено позади', x], pulled_back: ['Снято позади', x],
  refill: ['Пополнение (айсберг) на пути', x], wall_front: ['Плотность на пути', v => v ? 'есть' : 'нет'], wall_back: ['Плотность позади', v => v ? 'есть' : 'нет'],
  age_h: ['Возраст уровня', v => v >= 48 ? n(1)(v / 24) + ' дн' : n(1)(v) + ' ч'], density: ['Неперебитых минутных POC рядом (±0,1 %)', n(0)],
  volume_of_target_x: ['Объём свечи уровня к обычному', x], distance: ['Расстояние до уровня', v => n(2)(v * 100) + ' %'],
  ret_1h: ['Ход за 1 ч, по сделке', v => pct(v, 2)], ret_4h: ['Ход за 4 ч, по сделке', v => pct(v, 2)], ret_1d: ['Ход за сутки, по сделке', v => pct(v, 2)],
  ret_7d: ['Ход за 7 дней, по сделке', pct], volatility_1d: ['Волатильность суток', v => n(2)(v * 100) + ' %'], vwap_day: ['От VWAP дня, σ по сделке', n(2)],
  oi_1h: ['Открытый интерес за 1 ч', v => pct(v, 2)], oi_1d: ['Открытый интерес за сутки', v => pct(v, 2)],
  funding: ['Фандинг против сделки', v => pct(v, 4)], basis: ['Базис, по сделке', v => pct(v, 3)], lsr: ['Лонги к шортам', n(2)],
  hour: ['Час UTC', n(0)], weekday: ['День недели', v => ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'][v] ?? '—'],
  clusters_1h: ['Кластерные паттерны за 1 ч, по сделке', signed], clusters_4h: ['Кластерные паттерны за 4 ч, по сделке', signed],
  candles_1h: ['Свечные паттерны 1ч, по сделке', signed], candles_4h: ['Свечные паттерны 4ч, по сделке', signed],
  volatility_rank: ['Режим волатильности', v => REGIME[v] ?? '—'],
  speed_x: ['Скорость ленты 15 мин к обычной', x], speed_1m_x: ['Скорость ленты за минуту к обычной', x],
  ...Object.fromEntries([['LVL_4H', 'экстремума 4ч'], ['LVL_1D', 'экстремума 1д'], ['LVL_1W', 'экстремума 1н'], ['POC_4H', 'POC 4ч'], ['POC_1D', 'POC 1д']].flatMap(([k, name]) =>
    [['front', 'впереди'], ['back', 'позади']].map(([way, word]) => [`${k}_${way}`, [`До нетронутого ${name} ${word}, в ходах за сутки`, n(2)]]))),
});

/** filter: [text, [[indicator, '>=' | '<=' | '>' | '==', bound], ...]]. */
export const RULES = Object.freeze({
  ALL: ['без дополнительных условий', []],
  DELTA_WITH: ['рыночные покупки/продажи 15 мин идут по сделке', [['delta_15m', '>=', .1]]],
  DELTA_AGAINST: ['рыночный поток 15 мин идёт против сделки', [['delta_15m', '<=', -.1]]],
  CVD_WITH: ['часовая дельта по сделке', [['delta_60m', '>=', .05]]], CVD_AGAINST: ['часовая дельта против сделки', [['delta_60m', '<=', -.05]]],
  VOLUME_SPIKE: ['всплеск объёма', [['volume_x', '>=', 3]]], VOLUME_LOW: ['низкий объём', [['volume_x', '<=', 1]]],
  BIG_TRADES: ['сделки крупнее обычных', [['trade_size_x', '>=', 1.5]]],
  ABSORPTION: ['поглощение: поток против сделки, а цена не идёт за ним', [['delta_15m', '<=', -.1], ['move_15m', '>=', 0]]],
  TURNED: ['цена и дельта уже повернули к сделке', [['move_15m', '>', 0], ['delta_5m', '>', 0]]],
  BOOK_WITH: ['стакан на стороне сделки', [['imbalance', '>=', .2]]], BOOK_AGAINST: ['стакан против сделки', [['imbalance', '<=', -.2]]],
  WALL_EATEN: ['заявки на пути съедают', [['eaten_front', '>=', .5]]], WALL_PULLED: ['заявки на пути снимают', [['pulled_front', '>=', .5]]],
  THIN_PATH: ['путь опустел', [['front_left', '<=', .6]]], WALL_BEHIND: ['плотность позади сделки', [['wall_back', '>=', 1]]],
  CLUSTERS_WITH: ['кластерные паттерны по сделке', [['clusters_4h', '>=', 2]]], CLUSTERS_AGAINST: ['кластерные паттерны против сделки', [['clusters_4h', '<=', -2]]],
  CANDLES_1H: ['свечной паттерн 1ч по сделке', [['candles_1h', '>=', 1]]], CANDLES_4H: ['свечной паттерн 4ч по сделке', [['candles_4h', '>=', 1]]],
  TREND_WITH: ['недельный тренд по сделке', [['ret_7d', '>=', .02]]], TREND_AGAINST: ['недельный тренд против сделки', [['ret_7d', '<=', -.02]]],
  OLD: ['уровень старше 3 дней', [['age_h', '>=', 72]]], YOUNG: ['уровень моложе 6 часов', [['age_h', '<=', 6]]],
  DENSE: ['рядом скопились неперебитые POC', [['density', '>=', 4]]], FAT: ['уровень набран большим объёмом', [['volume_of_target_x', '>=', 3]]],
  OI_UP: ['открытый интерес растёт', [['oi_1d', '>=', .02]]], OI_DOWN: ['открытый интерес падает', [['oi_1d', '<=', -.02]]],
  FUNDING_PAYS: ['фандинг платят сделке', [['funding', '<=', -.00005]]], VWAP_FAR: ['цена далеко от VWAP дня', [['vwap_day', '<=', -2]]],
  CALM: ['спокойный рынок', [['volatility_rank', '==', 0]]], HOT: ['бурный рынок', [['volatility_rank', '==', 2]]],
  THREE_AGREE: ['согласны не меньше трёх из пяти: дельта, стакан, кластеры, свечи, тренд',
    [['delta_15m', '>=', .1], ['imbalance', '>=', .2], ['clusters_4h', '>=', 2], ['candles_1h', '>=', 1], ['ret_7d', '>=', .02]], 3],
  MODEL: ['модель по всем показателям, обученная на прошлом, ждала прибыль', []],
});
const CHECKS = Object.freeze({
  signal_before_fill: 'сигнал известен до входа', fill_is_next_open: 'вход по открытию следующей минуты', target_untouched: 'уровень действительно не тронут',
  far_enough: 'цена отошла достаточно', right_side: 'направление верное', target_nets_1pct: 'цель от 1 % чистыми', stop_on_loss_side: 'стоп с нужной стороны',
  exit_matches_prices: 'выход совпал с ценами минут', result_adds_up: 'результат сходится',
});
const TF = {'1M': '1м', '15M': '15м', '1H': '1ч', '4H': '4ч', '1D': '1д', '1W': '1н'};
const NAME = /^(UT|UR)_(POC|LVL)_(1M|15M|1H|4H|1D|1W)_(?:(BOUNCE|BREAK)_)?([A-Z0-9_]+)_(BASE|WF)$/;

/** Parts of a variant's name, or null when it is not one of these strategies. */
export function parse(run) {
  const other = Designed.parse(run) || Conductor.parse(run) || Accounts.parse(run) || Sphere.parse(run) || Tape.parse(run) || Search.parse(run) || Winners.parse(run) || Learned.parse(run) || Smart.parse(run) || Known.parse(run) || Flow.parse(run) || Scalper.parse(run) || Research.parse(run);
  if (other) return other;
  const m = NAME.exec(run || '');
  if (!m || !Object.hasOwn(RULES, m[5]) || (m[1] === 'UR') !== !!m[4]) return null;
  return {mode: m[1] === 'UT' ? 'TOWARD' : m[4], kind: m[2], tf: m[3], rule: m[5], role: m[6]};
}
export const levelName = p => p.designed ? Designed.levelName(p) : p.conductor ? Conductor.levelName(p) : p.account ? Accounts.levelName(p) : p.sphere ? Sphere.levelName(p) : p.tape ? Tape.levelName(p) : p.search ? Search.levelName(p) : p.learned || p.winners ? 'цена решения' : p.smart ? Smart.levelName(p) : p.known ? Known.levelName(p) : p.flow ? Flow.levelName(p) : p.research ? Research.levelName(p) : p.scalp ? Scalper.levelName(p) : 'неперебитый ' + targetName(p);
const targetName = p => (p.kind === 'POC' ? 'POC ' : 'экстремум ') + TF[p.tf];

/** The variant in words, for the list of runs. */
export function title(run) {
  const p = parse(run);
  if (!p) return null;
  if (p.designed) return Designed.title(p);
  if (p.conductor) return Conductor.title(p);
  if (p.account) return Accounts.title(p);
  if (p.sphere) return Sphere.title(p);
  if (p.tape) return Tape.title(p);
  if (p.search) return Search.title(p);
  if (p.winners) return Winners.title(p);
  if (p.learned) return Learned.title(p);
  if (p.smart) return Smart.title(p);
  if (p.known) return Known.title(p);
  if (p.flow) return Flow.title(p);
  if (p.scalp) return Scalper.title(p);
  if (p.research) return Research.title(p);
  const what = p.mode === 'TOWARD' ? 'к неперебитому ' + targetName(p) : p.mode === 'BOUNCE' ? 'отскок от ' + targetName(p) : 'пробой ' + targetName(p);
  return `${what} · ${RULES[p.rule][0]} · ${p.role === 'BASE' ? 'заданные параметры' : 'параметры по прошлому'}`;
}

const holds = (v, op, b) => op === '>=' ? v >= b : op === '<=' ? v <= b : op === '>' ? v > b : v === b;
const price = v => v.toLocaleString('ru-RU', {maximumFractionDigits: 1});
const when = t => new Date(t).toISOString().slice(0, 16).replace('T', ' ');

/** {setup, conditions: [{ok, text}], checks, checkNames, others: [[name, value]]} of one entry. */
export function reason(run, d) {
  const p = parse(run);
  if (!p || !d || !d.values) return null;
  if (p.designed) return Designed.reason(p, d);
  if (p.conductor) return Conductor.reason(p, d, v => title(v) || v);
  if (p.search) return Search.reason(p, d, FEATURES);
  if (p.winners) return Winners.reason(p, d, FEATURES);
  if (p.learned) return Learned.reason(p, d, FEATURES);
  if (p.smart) return Smart.reason(p, d);
  if (p.known) return Known.reason(p, d);
  if (p.account) return Accounts.reason(p, d);
  if (p.sphere) return Sphere.reason(p, d);
  if (p.tape) return Tape.reason(p, d);
  if (p.flow) return Flow.reason(p, d);
  if (p.scalp) return Scalper.reason(p, d);
  if (p.research) return {...Research.reason(p, d), others: Object.keys(FEATURES).filter(f => d.values[f] != null).map(f => [FEATURES[f][0], FEATURES[f][1](d.values[f])])};
  const [text, tests, need] = RULES[p.rule], v = d.values, away = Math.abs(d.signal_price / d.target - 1) * 100;
  const born = `${targetName(p)} ${price(d.target)} (свеча ${when(d.target_born_ms)})`;
  const setup = p.mode === 'TOWARD'
    ? `Цена ушла на ${away.toFixed(2).replace('.', ',')} % (нужно от ${String(d.needed_away_pct).replace('.', ',')} %) от неперебитого ${born}. Вход обратно к нему.`
    : `Первое касание ${born}, не тронутого ${FEATURES.age_h[1](v.age_h)} (нужно от ${d.needed_age_days} дн). Вход на ${p.mode === 'BOUNCE' ? 'отскок' : 'пробой'}.`;
  const show = f => v[f] == null ? 'нет данных' : FEATURES[f][1](v[f]);
  const conditions = tests.map(([f, op, b]) => ({ok: v[f] != null && holds(v[f], op, b),
    text: `${FEATURES[f][0]}: ${show(f)} (нужно ${{'>=': 'от', '<=': 'до', '>': 'больше', '==': ''}[op]} ${FEATURES[f][1](b)})`.replace('нужно  ', 'нужно ')}));
  const passed = conditions.filter(c => c.ok).length;
  const used = new Set(tests.map(t => t[0]));
  return {setup, rule: text, met: need ? passed >= need : passed === conditions.length, conditions,
    checks: (d.checks || []).length, checkNames: (d.checks || []).map(c => CHECKS[c] || c),
    others: Object.keys(FEATURES).filter(f => !used.has(f) && v[f] != null).map(f => [FEATURES[f][0], show(f)])};
}

const named = f => FEATURES[f] || Scalper.FEATURES[f];
/** Rows of the entry statistics: the ranges that differ from the rest, the surest first. */
export function statRows(rows) {
  const range = r => {
    const f = named(r.feature), t = z => f ? f[1](z) : String(z);
    return r.lo == null && r.hi == null ? 'все' : r.lo == null ? 'до ' + t(r.hi) : r.hi == null ? 'от ' + t(r.lo) : t(r.lo) + ' … ' + t(r.hi);
  };
  return rows.filter(r => Number.isFinite(r.net_bps)).map(r => ({...r, name: named(r.feature)?.[0] || r.feature, range: range(r), sure: r.q <= .05,
    kept: Number.isFinite(r.sealed_net_bps) && Number.isFinite(r.rest_bps) ? Math.sign(r.sealed_net_bps) === Math.sign(r.net_bps) : null}))
    .sort((a, b) => a.q - b.q || b.net_bps - a.net_bps);
}
const module = p => p.designed ? Designed : p.conductor ? Conductor : p.account ? Accounts : p.sphere ? Sphere : p.tape ? Tape : p.search ? Search : p.winners ? Winners : p.learned ? Learned : p.smart ? Smart : p.known ? Known : p.flow ? Flow : p.scalp ? Scalper : Research;
/** The price zone of an entry (order block, gap), for the chart; null when the trade has none. */
export const zone = (run, d) => { const p = parse(run); return p?.smart ? Smart.zone(p, d) : p?.flow ? Flow.zone(p, d) : null; };
/** The lines an entry was read from (Fibonacci, figures, fractals); null when the trade has none. */
export const shape = (run, d) => { const p = parse(run); return p?.known ? Known.shape(p, d) : p?.flow ? Flow.shape(p, d) : null; };
globalThis.TerminanStrategyReason = {indicator: f => FEATURES[f]?.[0] || f, entry: Search.entry, exit: Search.exit, condition: c => Search.condition(c, FEATURES), strategy: run => { const p = Winners.parse(run); return p ? Winners.strategy(p) : run; }, zone, shape, parse, title, reason, statRows, levelName,
  summary: (p, r) => module(p).summary(p, r, FEATURES), settingRows: (p, rows) => module(p).settingRows(p, rows)};
