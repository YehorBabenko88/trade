// «Результаты»: what every tested family of strategies has shown, in plain
// words. Read-only: the verdicts come from Grid's journal (/api/math-view) and
// nothing is decided here, only counted and worded. A best variant is always
// shown with how many were tried, because the best of many looks good by luck.

/** Our groups of the journal's verdicts. `control` rows and rows without a verdict are not strategies under test. */
export const GROUPS = Object.freeze([
  ['proven', 'Прошли все проверки'], ['open', 'Не отличить от везения'], ['lost', 'Теряют деньги'], ['few', 'Мало сделок для вывода']]);
const VERDICT = {'убыточна': 'lost', 'преимущество не доказано': 'open', 'мало данных': 'few', 'контроль': null, null: null};
/** An unknown verdict is never taken for a proof: it counts as undecided, only the exact word proves. */
export const groupOf = verdict => (verdict in VERDICT ? VERDICT[verdict] : verdict === 'прибыльна' ? 'proven' : 'open');

export const FAMILIES = Object.freeze({
  smart_money: ['Смарт-мани и гэпы', 'Искать следы крупных игроков: блоки заявок, разрывы цены, сломы структуры.'],
  known_methods: ['Классические методы', 'Индикаторы, Фибоначчи, фракталы, дельта и открытый интерес из учебников.'],
  more_methods: ['Классические методы, вторая часть', 'Ещё индикаторы, объём, Ренко и каги, Вайкофф, пробои волатильности, режимы рынка, календарь.'],
  price_action: ['Прайс экшн', 'Свечные фигуры и пробои в 20 разных условиях: у уровня, по тренду, после ложного пробоя и так далее.'],
  channel_sweep: ['Пробои канала и возвраты', 'Пробой диапазона закрытых свечей и возврат после ложного пробоя, со сравнением фильтров дельты.'],
  pattern_timeframes: ['Фрактал и внутренний бар', 'Пробой подтверждённого фрактала и пробой материнской свечи против тренда на нескольких таймфреймах.'],
  economy_trading: ['Торговля на экономике', 'Вход, когда меняются доходности, доллар, индекс страха или долларовая ликвидность; отдельно, вместе с новостями и по небольшой модели.'],
  quantum_trading: ['Квантовые формулы и статистика', 'Формулы квантовой механики, электродинамики, химии и статистики, где роль зарядов играет дельта, а барьера — объём. Рынок не атом: это проверка, знает ли такая формула что-нибудь о цене.'],
  knowledge_globe: ['Сфера знаний', 'Вход, когда участки разных областей математики на одном глобусе совпали или их точки встретились.'],
  chaos_trading: ['Случайность, неопределённость и хаос', 'Вход, когда математика говорит, что рынок сейчас ведёт себя не как монета: серии, энтропия, размерность, показатель Ляпунова. Рядом настоящая монета для сравнения.'],
  news_trading: ['Торговля на новостях', 'Вход, когда мир вдруг стал писать о чём-то больше обычного: за ценой, против неё, по тону статей (данные GDELT).'],
  designed_strategies: ['Собранные стратегии', 'Пять стратегий, собранных из того, что держалось до 2024 года почти при любых настройках, и их общее голосование.'],
  conductor: ['Дирижёр: все стратегии сразу', 'В каждый момент брать сигнал той стратегии, которая раньше лучше всего работала в такой же обстановке.'],
  accounts: ['Ведение позиции', 'Не отдельные входы, а вся позиция: тренд с заданным риском, заявки с двух сторон, спот против фьючерса, вслед за другими биржами.'],
  footprint_scalp: ['Кластеры (футпринт)', 'Входить, когда внутри свечи явно сильнее покупатели или продавцы.'],
  flow_scalp: ['Поток заявок за секунды', 'Ловить короткие толчки по стакану и ленте, держать сделку секунды или минуты.'],
  second_scalper: ['Скальпинг: пробой и возврат', 'Войти на пробое уровня или, наоборот, на возврате после резкого рывка.'],
  level_situations: ['Уровни без стопов', 'Каждое касание, пробой и возврат к уровню; сделка ждёт цели сколько угодно.'],
  level_liquidation: ['Уровни до ликвидации', 'То же, но с плечом: убыточную сделку закрывает биржа.'],
  grid_baskets: ['Сетки и усреднение', 'Ставить лестницу заявок и докупать, когда цена идёт против.'],
  neural_walk: ['Нейросети', 'Сеть учится на прошлом и каждые полгода переучивается.'],
  math_hypotheses: ['Гипотезы движка', 'Программа сама придумывает закономерности из математики и проверяет их.'],
  learned_filter: ['Обучение на сделках', 'Модель учится на закрытых сделках исходных журналов с доступными минутами и оценивает новые сигналы в исторических прогонах.'],
  moving_exits: ['Подвижные стоп и тейк-профит', 'Входы других стратегий, но выход двигается вслед за ценой.'],
  winners_losers: ['Отбор по удачным и неудачным сделкам', 'Каждая стратегия ещё раз, но только с входами, похожими на её прибыльные сделки.'],
  hedge_pairs: ['Лонг и шорт одновременно', 'Открыть обе стороны сразу: одна возьмёт прибыль, другую закроет стоп, ликвидация или хедж.'],
  auto_search: ['Автопоиск', 'Программа сама сочетает входы, условия и выходы и проверяет лучшие находки.'],
  tape_patterns: ['Лента: ускорение и рисунки', 'Входить только по ленте: она ускорилась, затихла или сделки сложились в знакомый рисунок.'],
  market_models: ['Цена как жидкость', 'Торговать прогноз модели, в которой цена течёт под давлением покупок и продаж.'],
  phase_sphere: ['Шар, притяжение уровней и число π', 'Смотреть на рынок как на геометрию: взрывы после затишья, тяжёлые уровни, повороты линии цены.'],
  trader_rules: ['Правила чужих трейдеров', 'Повторять входы, похожие на сделки успешных трейдеров.'],
});
export const EARLY = Object.freeze({
  legacy_grid: ['Вход у уровней', 'Первые прогоны по уровням с разными целями.'], volatility_harvest: ['Сбор волатильности', 'Покупка на резком провале, продажа на резком взлёте.'],
  density_bounce: ['Отскок от крупной заявки', 'Вход перед большой заявкой в стакане.'], poc_reversion: ['Возврат к главной цене', 'Ждать, что цена вернётся туда, где торговали больше всего.'],
  book_tape_scalp: ['Стакан и лента', 'Пробой, отскок и возврат к уровню по стакану и ленте.'], strategy_audit: ['Ранний аудит стратегий', 'Тренд, толпа, кластеры и другие идеи.'],
  untouched_levels: ['Непробитые уровни', 'Вход у уровней, до которых цена ещё не дошла.'],
});

const fin = v => typeof v === 'number' && Number.isFinite(v);
/** "+0,35 %": the journal counts a trade in hundredths of a per cent, grids in per cent a year. */
export function percent(value, unit = 'net_bps') {
  if (!fin(value)) return 'нет данных';
  const v = unit === 'year_pct' ? value : value / 100, digits = Math.abs(v) >= 10 ? 1 : 2, text = Math.abs(v).toFixed(digits).replace('.', ',');
  return (Number(v.toFixed(digits)) === 0 ? '' : v > 0 ? '+' : '−') + text + ' %';
}
export const count = n => String(n).replace(/\B(?=(\d{3})+(?!\d))/g, '\u00a0');
/** Russian plural: 1 вариант, 2 варианта, 5 вариантов. */
export function plural(n, one, few, many) {
  const a = n % 10, b = n % 100;
  return a === 1 && b !== 11 ? one : a >= 2 && a <= 4 && (b < 12 || b > 14) ? few : many;
}
export function tally(journal) {
  const out = {proven: 0, open: 0, lost: 0, few: 0};
  for (const [verdict, n] of Object.entries(journal.verdicts || {})) { const g = groupOf(verdict); if (g) out[g] += n; }
  return {...out, total: out.proven + out.open + out.lost + out.few};
}
export function conclusion(t) {
  if (!t.total) return 'Выводов пока нет';
  if (t.proven) return `${count(t.proven)} ${plural(t.proven, 'вариант прошёл', 'варианта прошли', 'вариантов прошли')} все проверки`;
  if (t.lost / t.total >= 0.6) return 'Почти все теряют деньги';
  if (t.few / t.total >= 0.6) return 'Сделок пока мало';
  return t.lost > t.open ? 'Чаще теряют деньги' : 'Прибыль не отличить от везения';
}
export function answer(all) {
  if (!all.total) return ['Итогов пока нет', 'Они появятся после первой проверки стратегий.'];
  const tried = `Проверено ${count(all.total)} ${plural(all.total, 'вариант', 'варианта', 'вариантов')} на истории биткоина.`;
  if (all.proven) return [`Все проверки ${plural(all.proven, 'прошёл', 'прошли', 'прошли')} ${count(all.proven)} ${plural(all.proven, 'вариант', 'варианта', 'вариантов')}`,
    tried + ' Настоящих денег это всё равно не касается: Terminan только наблюдает и считает.'];
  return ['Стратегии с доказанной прибылью пока нет', tried + ' Многие выглядят прибыльными на прошлом, но либо это могло получиться случайно, либо в 2026 году прибыль пропала.'];
}
/** What the untouched year says about a variant that looked good before it. */
export function lastYear(strategy, b) {
  if (strategy === 'trader_rules') return ['В 2026 году правила учились', ''];
  if (!fin(b.sealed) || b.sealed_trades === 0) return ['Сделок не было', ''];
  return [percent(b.sealed, b.unit), b.sealed > 0 ? 'good' : 'bad'];
}
/** The common scale of the ranges, always with zero inside. */
export function scaleOf(rows) {
  const v = rows.flatMap(b => [b.low, b.high, b.value]).filter(fin), lo = Math.min(0, ...v), hi = Math.max(0, ...v), pad = (hi - lo || 1) * 0.06;
  return {lo: lo - pad, hi: hi + pad, at: (x, w) => (x - lo + pad) / (hi - lo + 2 * pad) * w};
}
// The run that carries a variant's verdict: the name in the journal ends with its role.
const ROLE = {grid_baskets: '_BEST', math_hypotheses: '_BASE', moving_exits: '', learned_filter: '', winners_losers: '', auto_search: '', market_models: ''};
export const runOf = (strategy, name) => name + (ROLE[strategy] ?? '_WF');
export const tradesLink = (strategy, run) => '/strategies?' + new URLSearchParams({symbol: 'BTCUSDT', source: 'journal:' + strategy, ...(run ? {run} : {})});

/** The run that knows the winners and losers of the past, for all strategies: one sentence. */
export function contrast(r) {
  const n = r.better?.TOP || 0, of = r.judged || 0, [, after] = r.plus_sealed || [];
  const head = `Разобрано ${count(r.trades)} ${plural(r.trades, 'сделка', 'сделки', 'сделок')} в ${count(r.strategies)} ${plural(r.strategies, 'стратегии', 'стратегиях', 'стратегиях')}: ${count(r.winners)} удачных и ${count(r.losers)} неудачных. ` +
    `По отдельному условию входа они совпадают примерно на ${Math.round((r.same_share || 0) * 100)} %.`;
  return `${head} Отбор по этим условиям надёжно улучшил ${count(n)} из ${count(of)}, модель, которая сочетает условия, — ${count(r.better?.TREE)}, а отбор по случайным условиям — ${count(r.better?.LUCK)}. ` +
    (r.proven ? `Все проверки на прибыль ${plural(r.proven, 'прошла', 'прошли', 'прошли')} ${count(r.proven)}.` : `Но «лучше» здесь значит «меньше теряет»: доказанно прибыльной не стала ни одна.` + (after ? ` После отбора в плюсе в 2026 году ${count(after)}, но это не отличить от везения.` : ''));
}
export const SIDES = Object.freeze({high: 'высоко', low: 'низко', middle: 'как обычно'});
/** What repeats in the most strategies on one side and seldom on the other. */
export const repeated = (r, kind, most = 6) => (r.common_patterns || []).filter(p => p[kind] > p[kind === 'good' ? 'bad' : 'good']).sort((a, b) => b[kind] - a[kind]).slice(0, most);

/** What the automatic search has compared, against the same search on shuffled results: one paragraph. */
export function searched(r) {
  const kind = r.bars ? ' при таком же выходе' : '';
  const head = `Программа сравнила ${count(r.tried)} ${plural(r.tried, 'сочетание', 'сочетания', 'сочетаний')}: ${count(r.methods)} ${plural(r.methods, 'вход', 'входа', 'входов')}, ${count(r.conditions)} ${plural(r.conditions, 'условие', 'условия', 'условий')} и ${count(r.exits)} ${plural(r.exits, 'выход', 'выхода', 'выходов')}. Второй раз одно и то же она не считает.`;
  const luck = !fin(r.best) ? '' : r.best > (r.luck || 0) ? ` Лучшая находка сильнее того, что даёт случайность${kind} (${num(r.best)} против ${num(r.luck || 0)}).` : ` Лучшая находка не сильнее того, что даёт случайность${kind} (${num(r.best)} против ${num(r.luck || 0)}).`;
  const end = !r.tested ? ' До проверки на 2024–2025 годах не дошло ни одно сочетание.' : ` На 2024–2025 годах ${plural(r.tested, 'проверено', 'проверены', 'проверено')} ${count(r.tested)}, ${plural(r.confirmed, 'подтвердилось', 'подтвердились', 'подтвердилось')} ${count(r.confirmed)}.`;
  return head + luck + end + (r.left ? ` Сейчас идёт новый перебор, осталось входов: ${count(r.left)}.` : '');
}
const num = v => v.toFixed(1).replace('.', ',');
/** What was new in a look: «новых входов 3, условий 12». */
export const novelty = n => [['methods', 'входов'], ['conditions', 'условий'], ['exits', 'выходов']].filter(([k]) => n?.[k]).map(([k, word]) => `${word}: ${count(n[k])}`).join(', ') || 'ничего';

// ------------------------------------------------------------ the page
function start() {
  const $ = id => document.getElementById(id);
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const link = (href, text) => { const a = el('a', 'open-link', text); a.href = href; return a; };
  async function getJSON(path, timeout) {
    const r = await fetch(path, {cache: 'no-store', signal: AbortSignal.timeout(timeout)}), v = await r.json();
    if (!r.ok || v.trading_authorized !== false) throw Error(v.error || 'HTTP ' + r.status);
    return v;
  }
  /** After a restart Grid needs up to a minute to read its large journals: ask again instead of giving up. */
  async function patient(path, waiting) {
    for (let i = 0; ; i++) {
      try { return await getJSON(path, 40000); }
      catch (e) { if (i >= 4) throw e; waiting?.(); await new Promise(ok => setTimeout(ok, 4000 * (i + 1))); }
    }
  }
  const tip = $('tip');
  function hint(node, text) {
    node.addEventListener('pointermove', e => { tip.textContent = text; tip.hidden = false; tip.style.left = Math.min(innerWidth - tip.offsetWidth - 8, e.clientX + 14) + 'px'; tip.style.top = Math.min(innerHeight - tip.offsetHeight - 8, e.clientY + 16) + 'px'; });
    node.addEventListener('pointerleave', () => { tip.hidden = true; });
  }
  function bar(t) {
    const box = el('div', 'bar'); box.setAttribute('role', 'img');
    box.setAttribute('aria-label', GROUPS.map(([k, name]) => `${name}: ${t[k]}`).join(', '));
    for (const [k, name] of GROUPS) if (t[k]) { const s = el('span', 'v-' + k); s.style.flex = `${t[k]} 1 0`; hint(s, `${name}: ${count(t[k])} из ${count(t.total)}`); box.append(s); }
    return box;
  }
  function range(b, scale, unit) {
    const NS = 'http://www.w3.org/2000/svg', W = 230, svg = document.createElementNS(NS, 'svg'), x = v => scale.at(v, W);
    const add = (tag, attrs) => { const e = document.createElementNS(NS, tag); for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v); svg.append(e); };
    svg.setAttribute('viewBox', `0 0 ${W} 22`); svg.setAttribute('role', 'img');
    const text = `В среднем ${percent(b.value, unit)}\nВероятно от ${percent(b.low, unit)} до ${percent(b.high, unit)}`; svg.setAttribute('aria-label', text);
    add('line', {x1: x(0), x2: x(0), y1: 0, y2: 22, stroke: '#9babc2', 'stroke-width': 1});
    add('line', {x1: x(b.low), x2: x(b.high), y1: 11, y2: 11, stroke: '#7db4ff', 'stroke-width': 2, 'stroke-linecap': 'round'});
    add('circle', {cx: x(b.value), cy: 11, r: 5, fill: '#7db4ff', stroke: '#0c121d', 'stroke-width': 2});
    hint(svg, text); return svg;
  }
  function inside(j, scale) {
    const box = el('div', 'inside'), unit = j.unit, per = unit === 'year_pct' ? 'в год' : 'на сделку';
    if (!j.best.length) { box.append(el('p', 'muted', 'Ни у одного варианта пока нет достаточно сделок.'), link(tradesLink(j.strategy), 'Посмотреть сделки на графике')); return box; }
    box.append(el('p', 'muted', `Лучшие ${j.best.length} из ${count(j.total)}. У лучшего из многих прибыль всегда завышена, поэтому смотрите, что стало в 2026 году.`));
    const t = el('table'), head = el('tr');
    for (const [h, cls] of [['Вариант'], ['Сделок до 2026', 'num'], [`Прибыль ${per} до 2026`, 'num'], ['Вероятный разброс, черта отмечает ноль'], ['В 2026 году', 'num'], ['']]) head.append(el('th', cls, h));
    t.append(head);
    for (const b of j.best) {
      const tr = el('tr'), words = el('td', 'words', b.words || window.TerminanStrategyReason?.title(runOf(j.strategy, b.name)) || b.name), plot = el('td'), [year, cls] = lastYear(j.strategy, {...b, unit}), go = el('td');
      words.title = b.name; plot.append(range(b, scale, unit)); go.append(link(tradesLink(j.strategy, runOf(j.strategy, b.name)), 'Сделки на графике'));
      tr.append(words, el('td', 'num', b.trades == null ? 'нет данных' : count(b.trades)), el('td', 'num', percent(b.value, unit)), plot, el('td', 'num ' + cls, year), go); t.append(tr);
    }
    box.append(t); return box;
  }
  function families(journals) {
    const list = journals.map(j => ({...j, best: j.best || [], t: tally(j)})).sort((a, b) => b.t.proven - a.t.proven || a.t.lost / (a.t.total || 1) - b.t.lost / (b.t.total || 1));
    const scale = scaleOf(list.filter(j => j.unit !== 'year_pct').flatMap(j => j.best));
    $('family-list').replaceChildren(...list.map(j => {
      const [name, idea] = FAMILIES[j.strategy] || EARLY[j.strategy] || [j.strategy, ''];
      const d = el('details', 'family'), s = el('summary'), left = el('div'), right = el('div', 'result');
      d.dataset.group = j.t.proven || j.t.lost / (j.t.total || 1) < 0.6 ? 'open' : 'lost'; d.dataset.strategy = j.strategy;
      left.append(el('h3', '', name), el('p', 'idea', idea)); right.append(el('span', '', `${conclusion(j.t)}, ${count(j.t.total)} ${plural(j.t.total, 'вариант', 'варианта', 'вариантов')}`), bar(j.t));
      s.append(left, right); d.append(s);
      d.addEventListener('toggle', () => { if (d.open && !d.querySelector('.inside')) d.append(inside(j, j.unit === 'year_pct' ? scaleOf(j.best) : scale)); });
      return d;
    }));
  }
  function total(journals) {
    const all = {proven: 0, open: 0, lost: 0, few: 0, total: 0};
    for (const j of journals) { const t = tally(j); for (const k of Object.keys(all)) all[k] += t[k]; }
    const [head, note] = answer(all); $('answer-text').textContent = head; $('answer-note').textContent = note;
    const b = bar(all); b.id = 'answer-bar'; $('answer-bar').replaceWith(b); b.hidden = !all.total;
    $('answer-key').replaceChildren(...GROUPS.map(([k, name]) => { const li = el('li'); li.append(el('i', 'v-' + k), el('b', '', count(all[k])), ' ' + name.toLowerCase()); return li; }));
  }
  async function winners() {
    const r = (await patient('/api/strategy-view/configs?' + new URLSearchParams({symbol: 'BTCUSDT', source: 'journal:winners_losers', name: 'WL_ALL'}))).record;
    if (!r?.judged) return;
    const W = window.TerminanStrategyReason, body = $('contrast-rows'), more = $('contrast-more');
    $('contrast-text').textContent = contrast(r);
    for (const kind of ['good', 'bad']) $('contrast-' + kind).replaceChildren(...repeated(r, kind).map(p => {
      const li = el('li', '', `${W.indicator(p.feature)}: ${SIDES[p.side]}`); li.append(el('span', 'muted', ` в ${count(p[kind])} ${plural(p[kind], 'стратегии', 'стратегиях', 'стратегиях')}`)); return li; }));
    const tone = v => !fin(v) ? '' : v > 0 ? 'good' : 'bad', cell = v => el('td', 'num ' + tone(v), percent(v));
    const show = all => {
      const rows = all ? r.rows : r.rows.filter(x => x.better).slice(0, 12).concat(r.rows.filter(x => !x.better).slice(0, 8));
      body.replaceChildren(...rows.map(x => {
        const tr = el('tr'), name = el('td', 'words'), a = link(tradesLink('winners_losers', x.name), W.strategy(x.name)); a.classList.remove('open-link'); name.append(a);
        tr.append(name, el('td', 'num', `${count(x.winners)} и ${count(x.losers)}`), el('td', 'num', fin(x.same) ? Math.round(x.same * 100) + ' %' : 'нет данных'), cell(x.net), cell(x.kept_net), cell(x.sealed), cell(x.sealed_kept),
          el('td', '', x.better ? (x.kept_net > 0 ? 'Да, прибыль не доказана' : 'Да, но всё ещё убыток') : 'Не доказано'));
        return tr;
      }));
      more.hidden = r.rows.length <= 20; more.textContent = all ? 'Показать коротко' : `Показать все ${count(r.rows.length)}`; more.onclick = () => show(!all);
    };
    show(false); $('contrast').hidden = false;
  }
  async function search() {
    const r = (await patient('/api/strategy-view/configs?' + new URLSearchParams({symbol: 'BTCUSDT', source: 'journal:auto_search', name: 'AS_ALL'}))).record;
    if (!r?.tried) return;
    const W = window.TerminanStrategyReason, tone = v => !fin(v) ? '' : v > 0 ? 'good' : 'bad', cell = v => el('td', 'num ' + tone(v), percent(v)), day = t => new Date(t).toLocaleDateString('ru-RU');
    $('search-text').textContent = searched(r);
    $('search-looks').replaceChildren(...[...r.campaigns].reverse().map(c => { const tr = el('tr');
      tr.append(el('td', '', day(c.made_ms)), el('td', 'words', novelty(c.new)), el('td', 'num', count(c.tried)), el('td', 'num', c.finished ? count(c.tested) : 'идёт'), el('td', 'num', c.finished ? count(c.confirmed) : 'идёт')); return tr; }));
    const words = x => [W.entry(x.method), x.conditions.length ? 'если ' + x.conditions.map(W.condition).join('; ') : 'без условий', 'выход: ' + W.exit(x.exit)];
    const tests = [...(r.tests || [])].reverse(), rows = tests.length ? tests : r.nearest.slice(0, 8);
    $('search-kind').textContent = tests.length ? 'Проверенные находки' : 'Ближе всего к порогу, проверки ещё не заслужили';
    $('search-rows').replaceChildren(...rows.map(x => {
      const tr = el('tr'), name = el('td', 'words'), [what, when, out] = words(x);
      if (x.name) { const a = link(tradesLink('auto_search', x.name), what); a.classList.remove('open-link'); name.append(a); } else name.append(what);
      name.append(el('div', 'muted', when), el('div', 'muted', out));
      tr.append(name, el('td', 'num', fin(x.t) ? num(x.t) : ''), el('td', 'num', x.check ? count(x.check.trades) : 'не проверялась'), x.check ? cell(x.check.net_bps) : el('td'), x.sealed ? cell(x.sealed.net_bps) : el('td'), el('td', '', x.name ? (x.confirmed ? 'Подтвердилась' : 'Не подтвердилась') : ''));
      return tr; }));
    $('search').hidden = false;
  }
  async function models() {
    const {show} = await import('./market_model.js');
    await show({el, link, tradesLink, hint, W: window.TerminanStrategyReason, record: async name => (await patient('/api/strategy-view/configs?' + new URLSearchParams({symbol: 'BTCUSDT', source: 'journal:market_models', name}))).record});
  }
  async function accounts() {
    const {show} = await import('./rating.js');
    await show({el, link, W: window.TerminanStrategyReason, record: async () => (await patient('/api/rating?symbol=BTCUSDT')).record});
  }
  async function designed() {
    const r = (await patient('/api/designed?symbol=BTCUSDT')).record;
    if (!r?.portfolio) return;
    const [{rows, told}, {money, gain, share}] = await Promise.all([import('./designed_reason.js'), import('./rating.js')]);
    const sum = x => el('td', 'num ' + (x.sum_usdt > 0 ? 'good' : x.sum_usdt < 0 ? 'bad' : ''), x.trades ? gain(x.sum_usdt) : 'сделок не было');
    $('designed-text').textContent = told(r);
    $('designed-rows').replaceChildren(...rows(r).map(x => {
      const tr = el('tr'), name = el('td', 'words'), a = x.account;
      name.append(el('strong', '', x.name), el('div', 'muted', x.idea), el('div', 'muted', x.setting[0].toUpperCase() + x.setting.slice(1) + '.'));
      tr.append(name, el('td', 'num', money(a.balance)), el('td', 'num', count(a.trades)), el('td', 'num', count(a.liquidations)), el('td', 'num', share(a.drawdown_pct, 100)),
        sum(x.periods.taught), sum(x.periods.check), sum(x.periods.in_2026), el('td', 'num', x.luck ? `${Math.round(100 * x.luck.p)} из 100` : '—'));
      return tr;
    }));
    $('designed').hidden = false;
  }
  async function early(known) {
    for (const [id, [name, idea]] of Object.entries(EARLY)) {
      if (known.has(id)) continue;
      const row = el('div', 'early'), left = el('div'), said = el('span', 'muted', 'считаем…');
      left.append(el('h3', '', name), el('p', 'idea', idea)); row.append(left, said, link(tradesLink(id), 'Сделки на графике')); $('early-list').append(row);
      try {
        const runs = (await patient('/api/strategy-view/runs?' + new URLSearchParams({symbol: 'BTCUSDT', source: 'journal:' + id}))).runs || [], plus = runs.filter(r => r.net_pnl > 0).length;
        said.textContent = runs.length ? `В плюсе ${count(plus)} из ${count(runs.length)}` : 'Сделок пока нет';
      } catch { said.textContent = 'Не ответила база, обновите страницу'; }
    }
  }
  for (const b of document.querySelectorAll('[data-show]')) b.addEventListener('click', () => {
    for (const o of document.querySelectorAll('[data-show]')) o.setAttribute('aria-pressed', String(o === b));
    for (const d of document.querySelectorAll('.family')) d.hidden = b.dataset.show !== 'all' && d.dataset.group !== b.dataset.show;
  });
  (async () => {
    try {
      const d = await patient('/api/math-view?symbol=BTCUSDT', () => { $('answer-note').textContent = 'База ещё просыпается после запуска, подождите до минуты.'; });
      const journals = d.journals || [];
      total(journals); families(journals); if (!journals.length) $('family-list').replaceChildren(el('p', 'wait', 'Проверенных семейств пока нет.'));
      accounts().catch(() => { /* hidden until the rating is there */ });
      designed().catch(() => { /* hidden until they are stored */ });
      search().catch(() => { /* hidden until the first look is over */ });
      models().catch(() => { /* each of the three sections appears with its record */ });
      winners().catch(() => { /* the section stays hidden until the comparison is there */ });
      await early(new Set(journals.map(j => j.strategy)));
    } catch (e) {
      $('answer-text').textContent = 'Итоги сейчас не загрузились';
      $('answer-note').textContent = 'База не ответила (' + e.message + '). Обновите страницу через минуту или посмотрите раздел «Система».';
      $('family-list').replaceChildren();
    }
  })();
}
if (typeof document !== 'undefined') start();
