// «Матаппарат»: what the engine of hypotheses is made of and has found, what the model learned, and the verdicts of
// every researched strategy. Reads /api/math-view (Grid's records, nothing is computed here but the layout).
// The functions above ``start`` are pure; tests/js/math_view.test.mjs checks them. DISPLAY ONLY.
import './strategy_reason.js';

const GOOD = '#199e70', BAD = '#ef5f6f', CONTROL = '#9085e9', IDLE = '#55677a';
const fin = Number.isFinite, num = (v, d = 1) => v.toFixed(d).replace('.', ','), count = v => (v || 0).toLocaleString('ru-RU');
export const bp = v => fin(v) ? (v > 0 ? '+' : '') + num(v / 100, 2) + ' %' : '—';
const pc = v => fin(v) ? (v > 0 ? '+' : '') + num(v, 1) + ' %' : '—';
export const chance = p => p == null ? '—' : p < 1e-4 ? '< 0,01 %' : num(p * 100, p < .01 ? 3 : 1) + ' %';
const FAMILY = {level_situations: 'Ситуации у уровней', grid_baskets: 'Сетки и усреднение', neural_walk: 'Нейросети', math_hypotheses: 'Гипотезы матдвижка', moving_exits: 'Подвижные стоп и цель',
  learned_filter: 'Обучение на сделках', channel_sweep: 'Пробои канала и возвраты', pattern_timeframes: 'Фрактал и внутренний бар', second_scalper: 'Скальпинг', smart_money: 'Смарт-мани и гэпы', known_methods: 'Известные методы: дельта, OI, Фибоначчи, индикаторы',
  more_methods: 'Известные методы, вторая часть', price_action: 'Прайс экшн', news_trading: 'Торговля на новостях', economy_trading: 'Торговля на экономике', chaos_trading: 'Случайность, неопределённость и хаос', quantum_trading: 'Квантовые формулы и статистика', conductor: 'Дирижёр: все стратегии сразу', designed_strategies: 'Собранные стратегии', accounts: 'Ведение позиции',
  footprint_scalp: 'Футпринт', flow_scalp: 'Поток ордеров и волатильность', level_liquidation: 'Уровни без стопа, с ликвидацией', trader_rules: 'Правила из сделок других трейдеров', winners_losers: 'Удачные сделки против неудачных', hedge_pairs: 'Лонг и шорт одновременно', auto_search: 'Автопоиск условий', tape_patterns: 'Лента: ускорение и рисунки', market_models: 'Цена как жидкость', phase_sphere: 'Шар, притяжение уровней и число π'};
const ROLE = {second_scalper: ['_WF', '_BASE'], grid_baskets: ['_BEST'], math_hypotheses: ['_BASE'], moving_exits: [''], learned_filter: [''], winners_losers: [''], auto_search: [''], market_models: [''], conductor: ['']};
/** Where a paper can be read: works known only to zbMATH Open or RePEc are marked in their id. */
export const paperLink = id => String(id).startsWith('zb:') ? 'https://zbmath.org/' + encodeURIComponent(id.slice(3)) : String(id).startsWith('RePEc:') ? 'https://d.repec.org/n?u=' + encodeURIComponent(id) : 'https://arxiv.org/abs/' + encodeURI(id);
export const familyName = id => FAMILY[id] || id;
/** The chart page of a strategy, with the run that its verdict speaks about. */
export const link = (symbol, strategy, name) => '/strategies?' + new URLSearchParams({symbol, source: 'journal:' + strategy, run: name + (ROLE[strategy] || ['_WF'])[0]});

/** Places of the fields on a circle, the most connected apart from each other as little as the given order allows. */
export function layout(fields, size = 760, margin = 200) {
  const r = size / 2 - margin, places = new Map();
  fields.forEach((f, i) => { const a = 2 * Math.PI * i / fields.length - Math.PI / 2; places.set(f.id, {x: size / 2 + r * Math.cos(a), y: size / 2 + r * Math.sin(a), a}); });
  return places;
}
export const short = (name, most = 30) => name.length <= most ? name : name.slice(0, most - 1).trimEnd() + '…';
/** Lines of the map: tested pairs (the most tested first), then the pairs only papers join. */
export function edges(links, most = 90) {
  const tested = links.filter(l => l.tested > 0), only = links.filter(l => !l.tested).sort((a, b) => b.papers - a.papers).slice(0, Math.max(0, most - tested.length));
  return [...only.map(l => ({...l, color: IDLE, width: Math.min(3, .6 + Math.log2(1 + l.papers) / 2), dash: '2 4'})),
    ...tested.slice(0, most).map(l => ({...l, color: l.best_t > 0 ? GOOD : BAD, width: Math.min(5, .8 + l.tested * .5), dash: null}))];
}
const EXAM = {works: 'не даёт годного числа', steady: 'меняется от малого шума', sense: 'не отличает ни один известный закон от случайности', new: 'повторяет то, что уже есть', passed: 'приняты экзаменом'};
const NEED = {FIX: 'сбой', DATA: 'данные', IDEA: 'идея', CODE: 'код', WAIT: 'время'};
/** What the engine asks for, in the order in which it was sorted. */
export const wishes = list => (list || []).map(n => [NEED[n.kind] || n.kind, n.text, n.why, n.who, new Date(n.first_ms).toLocaleDateString('ru-RU')]);
const LOOKS = {DATA: 'данные', TRADES: 'сделки', STATISTICS: 'статистика', LINKS: 'связи'};
/** What the observer saw: failed checks first, and one line about all of them. */
export function looks(o) {
  const all = o?.checks || [], bad = all.filter(c => !c.ok).length;
  return {rows: [...all].sort((a, b) => a.ok - b.ok).map(c => [LOOKS[c.group] || c.group, c.text, c.counted, c.bad, c.ok ? 'в порядке' : 'не сходится', c.why || '']),
    line: all.length ? `Проверено ${new Date(o.made_ms).toLocaleString('ru-RU')}: проверок ${all.length}, не сходится ${bad}.` : 'Наблюдатель ещё не работал.'};
}
/** Rows of the translators the engine has put together by itself, and one line about its exams. */
export function translators(a) {
  const x = a?.exams || {}, all = Object.values(x).reduce((s, v) => s + v, 0);
  return {rows: (a?.made || []).map(m => [m.field, m.words, m.says, m.tested, new Date(m.made_ms).toLocaleDateString('ru-RU')]),
    line: all ? `Экзаменов: ${count(all)}. ` + Object.keys(EXAM).filter(k => x[k]).map(k => `${EXAM[k]} — ${count(x[k])}`).join('; ') + '.' : 'Экзаменов ещё не было.'};
}
/** Hypotheses nearest to their own round's confirmation threshold. */
const thresholdRatio = r => r.p == null || !(r.needed_p > 0) ? Infinity : r.p / r.needed_p;
export const nearest = (best, most = 10) => [...best].sort((a, b) => thresholdRatio(a) - thresholdRatio(b)).slice(0, most);
export function verdicts(journals) {
  const words = ['прибыльна', 'преимущество не доказано', 'убыточна', 'мало данных'];
  return journals.map(j => ({...j, title: familyName(j.strategy), proven: j.verdicts[words[0]] || 0,   // a run without a verdict is not a proof
    counts: [words[1], words[2], words[3]].map(w => j.verdicts[w] || 0)}));
}
export function cards(d) {
  const e = d.engine, v = verdicts(d.journals), sum = k => v.reduce((s, j) => s + j[k], 0), out = [];
  if (e) {
    const tested = e.rounds.reduce((s, r) => s + r.tested, 0), confirmed = e.rounds.reduce((s, r) => s + r.confirmed, 0);
    out.push(['Областей математики', String(e.fields.length)], ['Раундов поиска', String(e.rounds.length)], ['Формул перебрано', count(e.rounds.reduce((s, r) => s + r.tried, 0))],
      ['Гипотез проверено', count(tested)], ['Гипотез подтверждено', count(confirmed)], ['Статей прочитано', count(e.knowledge.papers)], ['Из них в zbMATH', count(e.knowledge.reviewed)], ['По экономике (RePEc)', count(e.knowledge.economics)]);
  }
  out.push(['Стратегий с выводом', count(sum('total'))], ['Доказанных стратегий', count(sum('proven'))]);
  return out;
}

const $ = id => document.getElementById(id), el = (tag, text, cls) => { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; };
const svg = (tag, at = {}, text) => { const n = document.createElementNS('http://www.w3.org/2000/svg', tag); for (const [k, v] of Object.entries(at)) if (v != null) n.setAttribute(k, v); if (text != null) n.textContent = text; return n; };
const sign = v => v > 0 ? 'pos' : v < 0 ? 'neg' : '';
function table(head, rows) {
  const t = el('table', null, 'sv-grid'), h = el('tr'); head.forEach(x => h.append(el('th', x))); const th = el('thead'); th.append(h);
  const body = el('tbody');
  for (const r of rows) { const tr = el('tr'); for (const c of r) { const td = el('td', null, c?.cls || ''); if (c?.href) { const a = el('a', c.text); a.href = c.href; a.target = '_blank'; a.rel = 'noopener'; if (c.title) a.title = c.title; td.append(a); } else td.textContent = c?.text ?? c ?? '—'; tr.append(td); } body.append(tr); }
  t.append(th, body); return t;
}
const n = (text, v) => ({text, cls: 'num ' + (v === undefined ? '' : sign(v))});
function tip(node, text) {
  const show = e => { const b = $('mv-tip'), r = node.getBoundingClientRect(); b.textContent = text; b.hidden = false; const x = e.clientX ?? r.right, y = e.clientY ?? r.top;
    b.style.left = Math.max(4, Math.min(innerWidth - b.offsetWidth - 8, x + 14)) + 'px'; b.style.top = Math.max(4, Math.min(innerHeight - b.offsetHeight - 8, y + 14)) + 'px'; };
  for (const k of ['mousemove', 'focus']) node.addEventListener(k, show);
  for (const k of ['mouseleave', 'blur']) node.addEventListener(k, () => { $('mv-tip').hidden = true; });
}

function drawMap(e) {
  const size = 760, places = layout(e.fields, size), box = svg('svg', {viewBox: `0 0 ${size} ${size}`, role: 'img', 'aria-label': 'Области математики и связи между ними'}), drawn = [], name = Object.fromEntries(e.fields.map(f => [f.id, f.name]));
  for (const l of edges(e.links)) {
    const a = places.get(l.a), b = places.get(l.b); if (!a || !b) continue;
    const m = size / 2, line = svg('path', {d: `M${a.x} ${a.y}Q${(a.x + b.x + m) / 3} ${(a.y + b.y + m) / 3} ${b.x} ${b.y}`, fill: 'none', stroke: l.color, 'stroke-width': l.width, 'stroke-dasharray': l.dash, 'stroke-opacity': .6});
    tip(line, `${name[l.a]} + ${name[l.b]}\nпроверено гипотез: ${l.tested}, статей: ${l.papers}` + (l.tested ? `\nлучшая в проверке: t ${num(l.best_t)}` : ''));
    box.append(line); drawn.push([l, line]);
  }
  for (const f of e.fields) {
    const p = places.get(f.id), g = svg('g', {class: 'mv-node', tabindex: 0}), right = Math.cos(p.a) > -.01, r = 5 + Math.min(9, Math.sqrt(f.tested) * 1.5);
    g.append(svg('circle', {cx: p.x, cy: p.y, r, fill: f.tested ? '#3987e5' : '#132030', stroke: f.tested ? '#0d141d' : '#55677a', 'stroke-width': 2}));
    const turn = p.a * 180 / Math.PI + (right ? 0 : 180);                      // names go outwards, so many fields do not cover each other
    g.append(svg('text', {x: right ? r + 5 : -r - 5, y: 4, transform: `translate(${p.x} ${p.y}) rotate(${turn})`, 'text-anchor': right ? 'start' : 'end'}, short(f.name)));
    const only = on => drawn.forEach(([l, line]) => line.setAttribute('stroke-opacity', !on ? .6 : l.a === f.id || l.b === f.id ? 1 : .05));
    for (const k of ['mouseenter', 'focus']) g.addEventListener(k, () => only(true));
    for (const k of ['mouseleave', 'blur']) g.addEventListener(k, () => only(false));
    tip(g, `${f.name}${f.made ? '\nпереводчик собран движком' : ''}\nвеличин: ${f.words}\nв проверенных гипотезах: ${f.tested}\nупоминается в статьях: ${f.papers}`); box.append(g);
  }
  $('mv-map').replaceChildren(box);
}
function drawRounds(rounds) {
  const w = 460, h = 210, L = 28, R = 62, T = 12, B = 24, top = Math.ceil(Math.max(...rounds.flatMap(r => [r.best_t, r.control_best_t]), 1)), x = i => L + (rounds.length > 1 ? i / (rounds.length - 1) : .5) * (w - L - R), y = v => T + (1 - v / top) * (h - T - B);
  const box = svg('svg', {viewBox: `0 0 ${w} ${h}`, role: 'img', 'aria-label': 'Сила лучшей находки по раундам'});
  for (let v = 0; v <= top; v += Math.ceil(top / 4)) box.append(svg('line', {x1: L, x2: w - R, y1: y(v), y2: y(v), stroke: '#1d2a38'}), svg('text', {x: L - 6, y: y(v) + 3, 'text-anchor': 'end', class: 'dim'}, v));
  for (const [key, color, word] of [['best_t', GOOD, 'поиск'], ['control_best_t', CONTROL, 'контроль']]) {
    box.append(svg('path', {d: rounds.map((r, i) => `${i ? 'L' : 'M'}${x(i)} ${y(r[key])}`).join(''), fill: 'none', stroke: color, 'stroke-width': 2, 'stroke-linejoin': 'round'}));
    rounds.forEach((r, i) => box.append(svg('circle', {cx: x(i), cy: y(r[key]), r: 4, fill: color, stroke: '#0d141d', 'stroke-width': 2})));
    box.append(svg('text', {x: w - R + 8, y: y(rounds.at(-1)[key]) + 4}, word));
  }
  const every = Math.ceil(rounds.length / 12), step = (w - L - R) / Math.max(1, rounds.length - 1);
  rounds.forEach((r, i) => {
    if (i % every === 0) box.append(svg('text', {x: x(i), y: h - 8, 'text-anchor': 'middle', class: 'dim'}, r.round));
    const hit = svg('rect', {x: x(i) - step / 2, y: T, width: step, height: h - T - B, fill: 'transparent'});
    tip(hit, `Раунд ${r.round}\nпоиск: ${num(r.best_t, 2)}, контроль: ${num(r.control_best_t, 2)}\nформул: ${count(r.tried)}, проверено: ${r.tested}, подтверждено: ${r.confirmed}\nлучшая вероятность случайности: ${chance(r.best_p)}, нужно ниже ${chance(r.needed_p)}`); box.append(hit);
  });
  $('mv-rounds').replaceChildren(box);
  const more = el('details'); more.append(el('summary', 'Таблица раундов'), table(['Раунд', 'Поиск', 'Контроль', 'Проверено', 'Подтверждено', 'Лучшая случайность', 'Нужно ниже'],
    rounds.map(r => [r.round, n(num(r.best_t, 2)), n(num(r.control_best_t, 2)), n(String(r.tested)), n(String(r.confirmed)), n(chance(r.best_p)), n(chance(r.needed_p))])));
  $('mv-round-table').replaceChildren(more);
}
function render(d) {
  const e = d.engine;
  $('mv-status').textContent = !d.configured ? 'Grid не настроен.' : !e ? 'Движок ещё не сохранил свою карту: она появится после его ближайшего раунда.'
    : `Карта обновлена ${new Date(e.made_ms).toLocaleString('ru-RU')}. Данные рынка по ${new Date(e.minutes_until).toISOString().slice(0, 16).replace('T', ' ')} UTC.` + (e.knowledge.updated_ms ? ` Статьи прочитаны ${new Date(e.knowledge.updated_ms).toLocaleString('ru-RU')}.` : ' Статьи ещё не читались.');
  $('mv-cards').replaceChildren(...cards(d).map(([k, v]) => { const c = el('div', null, 'sv-card'); c.append(el('span', k), el('b', v)); return c; }));
  if (e) {
    drawMap(e); if (e.rounds.length) drawRounds(e.rounds);
    $('mv-best').replaceChildren(table(['Гипотеза', 'Что проверялось', 'Сделок', 'Проверка', 'Случайность', 'Нужно ниже', '2026 год', 'Видно с других углов', 'Вывод'], nearest(e.nearest || []).map(r => [{text: r.name, href: link(d.symbol, 'math_hypotheses', r.name)},
      {text: r.words, cls: 'words'}, n(count(r.trades)), n(bp(r.net_bps), r.net_bps), n(chance(r.p)), n(chance(r.needed_p)), n(bp(r.sealed_bps), r.sealed_bps), n(r.views ? `${r.views_keep} из ${r.views}` : '—'), r.verdict])));
    $('mv-needs').replaceChildren(table(['Что нужно', 'Нужда', 'Почему', 'Кто просит', 'С какого дня'], wishes(e.needs).map(([kind, text, why, who, day]) => [kind, {text, cls: 'words'}, {text: why, cls: 'words'}, who, day])));
    const seen = looks(e.observer); $('mv-look').textContent = seen.line;
    $('mv-observer').replaceChildren(table(['Что', 'Проверка', 'Просмотрено', 'Не сходится', 'Итог', 'Подробности'], seen.rows.map(([kind, text, all, bad, end, why]) => [kind, {text, cls: 'words'}, n(count(all)), n(count(bad)), end, {text: why, cls: 'words'}])));
    const list = (papers, day) => (papers.length ? papers.slice(0, 25).map(p => { const li = el('li'), a = el('a', p.title); a.href = paperLink(p.id); a.target = '_blank'; a.rel = 'noopener noreferrer';
      li.append(a, el('div', `${day(p.date)} · ${p.fields.join(' + ')}`, 'sv-muted')); return li; }) : [el('li', 'Пока нет.', 'sv-muted')]);
    $('mv-papers').replaceChildren(...list(e.knowledge.recent, d => d)); $('mv-shelf').replaceChildren(...list(e.knowledge.shelf || [], d => d.slice(0, 4)));
    $('mv-economics').replaceChildren(...list((e.knowledge.reports || []).map(p => ({...p, title: p.title + (p.authors?.length ? ' — ' + p.authors.join(', ') : '')})), d => d.slice(0, 7)));
    $('mv-wanted').replaceChildren(table(['Область', 'Новых статей', 'Из них о рынках', 'Работ о рынках в zbMATH', 'Собрано величин'], e.knowledge.wanted.map(w => [w.field, n(count(w.papers)), n(count(w.with_markets)), n(w.ever == null ? '—' : count(w.ever)), n(w.made ? count(w.made) : 'пока нет')])));
    const made = translators(e.adapters);
    $('mv-exams').textContent = made.line;
    $('mv-made').replaceChildren(table(['Область', 'Как история переводится', 'Что показывает величина', 'В проверенных гипотезах', 'Собран'], made.rows.map(([field, words, says, tested, day]) => [field, {text: words, cls: 'words'}, {text: says, cls: 'words'}, n(count(tested)), day])));
  }
  const box = $('mv-learning'); box.replaceChildren();
  const lesson = d.lesson;
  if (lesson?.made_ms) {
    const fold = lesson.taught?.REAL?.folds?.at(-1);
    box.append(el('p', 'Последнее обучение: ' + new Date(lesson.made_ms).toLocaleString('ru-RU') + '. Доступно модели ' + count(lesson.trades) + ' сделок из ' + count(lesson.strategies) + ' журналов.'
      + (fold ? ' В последнем окне обучено на ' + count(fold.taught_on) + ' сделках.' : ''), 'sv-muted'));
    if (lesson.coverage?.length) box.append(table(['Источник', 'Выгружено', 'Доступно модели', 'Сделка не завершена', 'Правило открыто позже', 'Нет данных для примера'], lesson.coverage.map(r => [
      familyName(r.strategy) + ' ' + r.version, n(count(r.exported)), n(count(r.eligible)), n(count(r.unfinished)), n(count(r.selected_later)), n(count(r.without_matched_history_or_result)),
    ])));
  }
  if (d.learning.length) box.append(table(['Исторический портфель по прогнозу', 'Сделок до 2026', 'Средняя', 'Возможный разброс', 'Сделок в 2026', '2026 год', 'Вывод'], d.learning.map(r => { const w = r.walk_forward || {}, h = r.holdout || {};
    return [{text: globalThis.TerminanStrategyReason.title(r.strategy) || r.strategy, href: link(d.symbol, 'learned_filter', r.strategy)}, n(count(w.trades)), n(bp(w.net_bps), w.net_bps), n(`${bp(w.net_ci?.[0])} … ${bp(w.net_ci?.[1])}`), n(count(h.trades)), n(bp(h.net_bps), h.net_bps), r.verdict]; })));
  if (d.models.length) box.append(el('p', 'Модели, обученные в Grid. Связь прогноза с результатом на периодах, которых модель не видела: 0 — нет связи, 1 — полная.', 'sv-muted'), table(['Обучена', 'Примеров', 'Связь по периодам', 'Средняя', 'Состояние'], d.models.map(m => { const c = m.correlations.filter(fin), mean = c.reduce((s, v) => s + v, 0) / c.length;
    return [new Date(m.created_ms).toLocaleString('ru-RU'), n(count(m.samples)), n(c.map(v => num(v, 2)).join(' · ') || '—'), n(c.length ? num(mean, 3) : '—', mean), m.status === 'CANDIDATE' ? 'кандидат, к сделкам не допущена' : m.status]; })));
  if (!box.children.length) box.append(el('p', 'Обученных моделей нет.', 'sv-muted'));
  const R = globalThis.TerminanStrategyReason, title = (j, x) => x.words || R.title(x.name + (ROLE[j.strategy] || ['_WF'])[0]) || x.name;
  $('mv-verdicts').replaceChildren(table(['Семейство', 'Лучшие стратегии', 'Сделок', 'Результат', 'Возможный разброс', '2026 год', 'Вывод'], verdicts(d.journals).flatMap(j => { const f = j.unit === 'year_pct' ? v => pc(v) + ' в год' : bp;
    return [[j.title, {text: `всего ${j.total}: доказано ${j.proven}, не доказано ${j.counts[0]}, убыточны ${j.counts[1]}, мало данных ${j.counts[2]}`, cls: 'words'}, '', '', '', '', ''],
      ...j.best.map(x => ['', {text: title(j, x), title: x.name, href: link(d.symbol, j.strategy, x.name), cls: 'words'}, n(x.trades == null ? '—' : count(x.trades)), n(f(x.value), x.value), n(`${f(x.low)} … ${f(x.high)}`), n(f(x.sealed), x.sealed), x.verdict])]; })));
}
async function start() {
  const symbol = (new URLSearchParams(location.search).get('symbol') || 'BTCUSDT').toUpperCase();
  try {
    const r = await fetch('/api/math-view?' + new URLSearchParams({symbol})), d = await r.json();
    if (!r.ok || d.trading_authorized !== false) throw Error(d.error || 'неверный ответ');
    render(d); globalThis.MathView = {state: d};
  } catch (e) { $('mv-status').textContent = 'Данные недоступны: ' + e.message; }
}
if (globalThis.document) start();
