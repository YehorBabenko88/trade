import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {METHODS, parse, reason, setting, shape, settingRows, summary} from '../../terminan/static/known_reason.js';
import {MORE} from '../../terminan/static/more_words.js';
import {TRIGGERS, CONTEXTS} from '../../terminan/static/price_words.js';
import {NEWS_LINES, NEWS_RULES} from '../../terminan/static/news_words.js';
import {CHAOS} from '../../terminan/static/chaos_words.js';
import {KINDLESS, SIDED} from '../../terminan/static/quantum_words.js';
import {ECONOMY_LINES, ECONOMY_OWN, ECONOMY_RULES, ECONOMY_TOLD} from '../../terminan/static/economy_words.js';
import {LINES as CHART_LINES} from '../../terminan/static/news_events.js';
import '../../terminan/static/strategy_reason.js';

const R = globalThis.TerminanStrategyReason, T = 1.7e12, H = 36e5;

test('every method of the audit has words, and no other', () => {
  const read = f => readFileSync(new URL(`../../../math/scripts/strategy_audit/${f}.py`, import.meta.url), 'utf8');
  const source = read('known') + read('known_classic'), names = new Set();
  for (const m of source.matchAll(/@method\("([A-Z0-9_]+)", family="([A-Z]+)"\)/g)) names.add(`${m[2]}_${m[1]}`);
  for (const m of source.matchAll(/METHODS\["([A-Z0-9_]+)"\]/g)) names.add(m[1]);
  for (const m of source.matchAll(/"(FIB_[A-Z0-9_]+)": /g)) names.add(m[1]);
  for (const n of ['GARTLEY', 'BAT', 'BUTTERFLY', 'CRAB']) names.add('HARMONIC_' + n);
  assert.deepEqual([...names].sort(), Object.keys(METHODS).sort());
});

test('the second suite has words, and no other', () => {
  const source = readFileSync(new URL('../../../math/scripts/strategy_audit/more_methods.py', import.meta.url), 'utf8');
  const names = [...source.matchAll(/^@method\("([A-Z0-9_]+)"\)|^METHODS\["([A-Z0-9_]+)"\]/gm)].map(m => m[1] || m[2]);
  assert.equal(names.length, 65);
  assert.deepEqual(names.sort(), Object.keys(MORE).sort());
  assert.equal(R.title('MORE_4H_CHART_KAGI_WF'), 'Каги · 4ч · параметры по прошлому');
  assert.equal(parse('MORE_4H_FIB_618_WF'), null);
  assert.match(R.reason('MORE_1H_OSC_KST_BASE', {signal_ms: T, side: -1, points: [], entry: 'now', values: {}}).setup, /KST.*Шорт/);
});

test('price action has words for every trigger and context, and no other', () => {
  const source = readFileSync(new URL('../../../math/scripts/strategy_audit/price_action.py', import.meta.url), 'utf8');
  const names = kind => [...source.matchAll(new RegExp(`^@${kind}\\("([A-Z0-9]+)"`, 'gm'))].map(m => m[1]);
  assert.deepEqual(names('trigger'), Object.keys(TRIGGERS)); assert.deepEqual(names('context'), Object.keys(CONTEXTS));
  assert.equal(R.title('PA_4H_PIN_ZONE_WF'), 'Пин-бар, у поддержки · 4ч · параметры по прошлому');
  assert.equal(R.title('PA_4H_PIN_ANY_BASE'), 'Пин-бар · 4ч · заданные параметры');
  for (const bad of ['PA_4H_PIN_WF', 'PA_4H_PIN_NOTHING_WF', 'PA_4H_PIN_ZONE_X_WF', 'PA_4H_toString_ZONE_WF', 'KNOWN_4H_PIN_ZONE_WF']) assert.equal(parse(bad), null);
  const d = {signal_ms: T + 30 * H, side: -1, points: [[T + 29 * H, 110], [T, 109]], entry: 'now', values: {}};
  assert.match(R.reason('PA_1H_PIN_ZONE_WF', d).setup, /Нижняя тень.*ни разу не пробит.*Шорт, свечи 1ч/);
  const lines = R.shape('PA_1H_PIN_ZONE_WF', d).lines;
  assert.deepEqual(lines.map(l => l.text), ['край фигуры', 'уровень']); assert.deepEqual(lines[1].points, [[T, 109], [d.signal_ms, 109]]);
});

test('names, settings and reasons', () => {
  assert.equal(parse('KNOWN_1H_NOTHING_WF'), null);
  assert.equal(R.title('KNOWN_1H_FIB_618_WF'), 'Фибоначчи 0,618 · 1ч · параметры по прошлому');
  assert.equal(setting('pullback/atr/flip'), 'вход на откате в половину ATR, стоп 2 ATR, выход по обратному сигналу');
  const d = {signal_ms: T + 40 * H, side: 1, points: [[T, 100], [T + 10 * H, 110], [T + 20 * H, 103.82]], entry: 'now', values: {}, checks: ['result_adds_up']};
  const r = R.reason('KNOWN_1H_FIB_618_WF', d);
  assert.match(r.setup, /0,618.*Лонг, свечи 1ч.*100 .* → 110/); assert.deepEqual(r.checkNames, ['результат сходится']);
  assert.equal(R.zone('KNOWN_1H_FIB_618_WF', d), null);
  assert.equal(R.shape('SMC_1H_OB_WF', d), null);
  const text = summary(parse('KNOWN_1D_TREND_PSAR_WF'), {verdict: 'мало данных', whole_history: {trades: 31, net_bps: -5}}).join(' ');
  assert.match(text, /слишком мало.*2026 год: сделок нет/);
  assert.equal(settingRows(null, [{config: 'now/own/2r', trades: 3, net_bps: 1, win_rate: null}])[1][0][3], '—');
});

test('levels, circles, fan and figures are drawn where the rules put them', () => {
  const d = {signal_ms: T + 30 * H, points: [[T, 100], [T + 10 * H, 110]]}, main = run => R.shape(run, d).lines.filter(l => l.main).at(-1);
  assert.ok(Math.abs(main('KNOWN_1H_FIB_618_WF').points[0][1] - 103.82) < 1e-9);
  const arc = main('KNOWN_1H_FIB_CIRCLE_618_WF');
  assert.equal(arc.text, '0,618');
  for (const [t, y] of arc.points) assert.ok(Math.abs(Math.hypot((t - T - 10 * H) / (10 * H), (110 - y) / 10) - .618) < 1e-9);
  const fan = main('KNOWN_1H_FIB_FAN_382_WF').points;
  assert.ok(Math.abs(fan[0][1] + (fan[1][1] - fan[0][1]) / 3 - 106.18) < 1e-9);                      // under the end of the leg the ray is at 0.382
  const ext = R.shape('KNOWN_1H_FIB_EXT_1618_WF', {...d, points: [...d.points, [T + 15 * H, 105]]}).lines.at(-1);
  assert.ok(ext.main && Math.abs(ext.points[0][1] - 121.18) < 1e-9);
  assert.equal(R.shape('KNOWN_1H_DAY_ASIA_WF', {...d, points: [[T, 110], [T, 100]]}).lines.length, 2);
  assert.equal(R.shape('KNOWN_1H_FRACTAL_BREAK_WF', {...d, points: [[T, 110]]}).lines[0].points[1][0], d.signal_ms);
  assert.equal(R.shape('KNOWN_1H_TREND_MACD_WF', {...d, points: []}), null);
});

test('the economy has words for every method, and no other', () => {
  const read = f => readFileSync(new URL('../../../math/scripts/strategy_audit/' + f, import.meta.url), 'utf8'), source = read('economy_methods.py');
  const names = (text, at) => [...text.match(at)[1].matchAll(/"([A-Z0-9]+)"/g)].map(m => m[1]);
  assert.deepEqual([...names(read('economy.py'), /^GOOD = \{(.*)\}/m), 'MACRO'], Object.keys(ECONOMY_LINES));
  assert.deepEqual(names(source, /^RULES = \((.*)\)/m).flatMap(r => [r, r + 'FADE']), Object.keys(ECONOMY_RULES));
  assert.deepEqual(names(source, /^TOLD, FELT = \((.*?)\)/m), Object.keys(ECONOMY_TOLD));
  assert.deepEqual(names(source, /^for _k in \((.*)\):/m).flatMap(k => ['MATH_' + k, `MATH_${k}_FADE`]), Object.keys(ECONOMY_OWN).filter(k => k.startsWith('MATH')));
  assert.equal(R.title('ECON_4H_FEAR_SHOCK_WF'), 'Индекс страха VIX: по резкому изменению · 4ч · параметры по прошлому');
  assert.equal(R.title('ECON_1D_FED_RATE2_WITH_BASE'), 'Новости о ставках и центробанках и доходность США на 2 года · 1д · заданные параметры');
  assert.equal(R.title('ECON_1H_FOMC_DRIFT_WF'), 'Лонг перед решением ФРС · 1ч · параметры по прошлому'); assert.equal(R.title('WL_ECON_MATH_FAIR'), 'экономика: Биткоин против экономики: возврат · отбор по прошлым сделкам');
  for (const bad of ['ECON_1H_RATE2_WF', 'ECON_1H_toString_SHOCK_WF', 'ECON_1H_RATE2_valueOf_WF', 'ECON_1H_FED_RATE2_SHOCK_WF']) assert.equal(parse(bad), null);
});
test('the news have words for every line and rule, and no other', () => {
  const source = readFileSync(new URL('../../../math/scripts/strategy_audit/news_methods.py', import.meta.url), 'utf8');
  const rules = [...source.match(/^RULES = \((.+)\)/m)[1].matchAll(/"([A-Z]+)"/g)].map(m => m[1]);
  assert.deepEqual(rules, Object.keys(NEWS_RULES)); assert.deepEqual(Object.keys(NEWS_LINES), Object.keys(CHART_LINES));
  assert.equal(R.title('NEWS_1H_WAR_FADE_WF'), 'Новости о войне: вход против цены · 1ч · параметры по прошлому');
  assert.equal(R.title('NEWS_1D_HEADLINES_WITH_BASE'), 'Заголовки о крипте · 1д · заданные параметры'); assert.equal(R.title('WL_NEWS_FED_PEAK'), 'новости: Новости о ставках и центробанках: разворот на пике новостей · отбор по прошлым сделкам');
  for (const bad of ['NEWS_1H_WAR_WF', 'NEWS_1H_toString_FADE_WF', 'NEWS_1H_WAR_valueOf_WF', 'KNOWN_1H_WAR_FADE_WF']) assert.equal(parse(bad), null);
});
test('quantum formulas have words for every number, and no other', () => {
  const source = readFileSync(new URL('../../../math/scripts/strategy_audit/quantum.py', import.meta.url), 'utf8');
  const take = re => [...source.match(re)[1].matchAll(/"([a-z]+)"/g)].map(m => m[1].toUpperCase()).sort();
  const all = take(/^FIELDS = (\{[\s\S]+?\})$/m), sided = take(/^SIGNED = \(([\s\S]+?)\)$/m);
  assert.deepEqual(sided, Object.keys(SIDED).sort()); assert.deepEqual(all, [...Object.keys(SIDED), ...Object.keys(KINDLESS)].sort());
  assert.equal(R.title('QUANT_5M_TUNNEL_WF'), 'Туннелирование · 5м · параметры по прошлому');
  assert.equal(R.title('QUANT_1H_GAP_LOW_FADE_BASE'), 'Щель Хюккеля: мало, наоборот · 1ч · заданные параметры');
  assert.equal(R.title('WL_QUANT_CONDENSATE_HIGH'), 'квантовые формулы: Конденсат: много · отбор по прошлым сделкам');
  for (const bad of ['QUANT_1H_GAP_WF', 'QUANT_1H_toString_HIGH_WF', 'QUANT_1H_TUNNEL_HIGH_WF']) assert.equal(parse(bad), null);
});
test('chance and chaos have words for every rule, and no other', () => {
  const source = readFileSync(new URL('../../../math/scripts/strategy_audit/chaos_methods.py', import.meta.url), 'utf8');
  const rules = [...source.match(/^RULES = \(([\s\S]+?)\)/m)[1].matchAll(/"([A-Z_]+)"/g)].map(m => m[1]);
  assert.deepEqual([...rules].sort(), Object.keys(CHAOS).sort());
  assert.equal(R.title('CHAOS_5M_COIN_WF'), 'Монета · 5м · параметры по прошлому');
  assert.equal(R.title('CHAOS_1H_RUNS_CLUSTER_FADE_BASE'), 'Движения идут сериями, наоборот · 1ч · заданные параметры');
  assert.equal(R.title('WL_CHAOS_BUBBLE'), 'случайность и хаос: Лог-периодический пузырь · отбор по прошлым сделкам');
  for (const bad of ['CHAOS_1H_toString_WF', 'CHAOS_1H_COIN_FADE_FADE_WF', 'CHAOS_2H_COIN_WF']) assert.equal(parse(bad), null);
});
