// Pure logic of the cluster patterns drawn on the cluster curtain (no DOM, no
// network): names and explanations, markers per candle, price zones of the
// longer timeframes, what a pointer is over, and the tooltip's lines.
// static/cluster_view.js draws it; tests/js/cluster_patterns.test.mjs checks it.
// DISPLAY ONLY: a pattern describes the past, it is not a signal to trade.

export const PATTERNS = Object.freeze({
  stacked_imbalance: ['ИМБ', 'Стек имбалансов', 'три и больше уровней подряд, где одна сторона втрое сильнее другой'],
  absorption: ['ПГЛ', 'Поглощение', 'сильная агрессия на краю бара, а цена закрылась в другой стороне'],
  exhaustion: ['ИСТ', 'Истощение', 'новый экстремум на затухающем объёме'],
  unfinished_auction: ['НЗА', 'Незавершённый аукцион', 'новый экстремум с большим объёмом на краю: цена часто возвращается'],
  delta_divergence: ['ДИВ', 'Дивергенция дельты', 'новый экстремум цены без нового экстремума накопленной дельты'],
  delta_reversal: ['РАЗ', 'Разворот дельты', 'дельта внутри бара ушла в одну сторону, а закрылась в другой'],
  initiative: ['ИНЦ', 'Инициатива', 'очень большая дельта и закрытие у края в её сторону'],
  effort_no_result: ['УБР', 'Усилие без результата', 'большой объём в узком баре: агрессора удержали'],
  poc_migration: ['POC', 'Сдвиг POC', 'уровень максимального объёма три бара подряд идёт в одну сторону'],
  poc_at_extreme: ['КРА', 'POC на краю', 'основной объём у одного края бара, закрытие у другого'],
  trapped: ['ЛОВ', 'Ловушка', 'бар после сильного закрылся за его дальним краем'],
  big_trades: ['КРУ', 'Крупные сделки', 'необычный перевес одиночных сделок от 100 000 $'],
  value_breakout: ['ВЫХ', 'Выход из зоны стоимости', 'закрытие за зоной стоимости прошлого дня с дельтой по движению'],
  value_return: ['ВЗВ', 'Возврат в зону стоимости', 'закрытие обратно внутри зоны стоимости прошлого дня'],
  naked_poc: ['НПК', 'Нетронутый POC', 'первое касание POC одного из прошлых дней'],
});
export const TF_MS = Object.freeze({'5m': 3e5, '15m': 9e5, '1h': 36e5, '4h': 144e5, '1d': 864e5});
export const MAX_ZONES = 14;

const known = e => Object.hasOwn(PATTERNS, e.pattern) && TF_MS[e.tf];

/** Own-timeframe patterns per candle: Map(t -> {up: [...], down: [...]}), strongest names first come first. */
export function markers(events, own) {
  const out = new Map();
  for (const e of events) {
    if (e.tf !== own || !known(e)) continue;
    let m = out.get(e.t);
    if (!m) out.set(e.t, m = {up: [], down: []});
    m[e.direction > 0 ? 'up' : 'down'].push(e);
  }
  return out;
}

/** Zones of the longer timeframes: from the moment the pattern is known, for `bars` of its own bars.
 * A price or, for a stack, its price range. The newest MAX_ZONES that touch the view. */
export function zones(events, own, bars, view) {
  const out = [];
  for (const e of events) {
    if (e.tf === own || !known(e)) continue;
    const from = e.known_ms, to = from + bars * TF_MS[e.tf];
    const f = e.features || {}, lo = Number.isFinite(f.lo) ? f.lo : e.price, hi = Number.isFinite(f.hi) ? f.hi : e.price;
    if (to <= view.from || from >= view.to || hi < view.lo || lo > view.hi) continue;
    out.push({e, from, to, lo, hi, dir: e.direction});
  }
  return out.sort((a, b) => b.from - a.from).slice(0, MAX_ZONES);
}

/** The marker's text for `n` patterns in `px` pixels: codes, else their number, else nothing. */
export function markerText(list, px, charPx = 5.4) {
  const all = list.map(e => PATTERNS[e.pattern][0]);
  const names = all.filter((x, i) => all.indexOf(x) === i);
  const full = names.join(' ');
  if (full.length * charPx + 2 <= px) return full;
  const short = names[0] + (names.length > 1 ? '+' + (names.length - 1) : '');
  if (short.length * charPx + 2 <= px) return short;
  return names.length > 1 && 2 * charPx <= px ? String(names.length) : '';
}

export function hit(boxes, x, y, pad = 3) {
  for (let i = boxes.length - 1; i >= 0; i--) {
    const b = boxes[i];
    if (x >= b.x - pad && x <= b.x + b.w + pad && y >= b.y - pad && y <= b.y + b.h + pad) return b;
  }
  return null;
}

const signed = x => (x > 0 ? '+' : '') + x.toFixed(1);
/** What followed the same pattern before: the longest measured horizon. Null when it was not measured. */
export function past(e, stats) {
  const s = stats.filter(x => x.tf === e.tf && x.pattern === e.pattern && x.direction === e.direction && Number.isFinite(x.mean_bps));
  if (!s.length) return null;
  const x = s.reduce((a, b) => (b.horizon_minutes > a.horizon_minutes ? b : a));
  const h = x.horizon_minutes >= 60 ? x.horizon_minutes / 60 + ' ч' : x.horizon_minutes + ' мин';
  const sure = x.ci_low_bps > 0 || x.ci_high_bps < 0;
  return `раньше: ${signed(x.mean_bps)} б.п. за ${h} в сторону стрелки, ${x.events} случаев` + (sure ? '' : ', от нуля не отличается');
}

export function lines(list, stats, price = x => String(x)) {
  const out = [];
  for (const e of list) {
    const [, name, why] = PATTERNS[e.pattern];
    out.push({head: `${e.direction > 0 ? '▲' : '▼'} ${name} · ${e.tf} · ${price(e.price)}`, dir: e.direction, text: why, past: past(e, stats)});
  }
  return out;
}
