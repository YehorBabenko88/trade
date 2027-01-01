import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {IDEAS, setting} from '../../terminan/static/sphere_reason.js';
import {runOf} from '../../terminan/static/results.js';
import '../../terminan/static/strategy_reason.js';

const R = globalThis.TerminanStrategyReason, file = f => readFileSync(new URL(`../../../math/scripts/strategy_audit/${f}`, import.meta.url), 'utf8');

test('every hypothesis and every setting of its grid has words', () => {
  assert.deepEqual(Object.keys(IDEAS).sort(), [...file('sphere_hypotheses.py').matchAll(/\{"id": "(\w+)"/g)].map(m => m[1]).sort());
  for (const id of Object.keys(IDEAS)) for (const run of [id, id + '_BASE', id + '_WF']) assert.ok(R.title(run), run);
  const H = JSON.parse(file('sphere_grid_full.json')).hypotheses, each = (id, key, say) => H[id].grid[key].forEach(x => assert.doesNotMatch(setting(say(x)), /undefined|NaN|\/|^[a-zA-Z]/, say(x)));
  each('SPHERE_B1', 'q_lo', x => `qlo${x}`); each('SPHERE_B1', 'q_hi', x => `qhi${x}`); each('SPHERE_B1', 'kappa_min', x => `k${x}`); each('SPHERE_B1', 'hold_min', x => `${x}m`);
  each('GRAVITY_G1', 'kind', x => x); each('GRAVITY_G1', 'r_band', ([a, b]) => `r${a}-${b}`); each('GRAVITY_G2', 'v', x => `v${x}`); each('GRAVITY_G3', 'branching', x => x);
  each('PI_1', 'N', x => `N${x}`); each('PI_1', 'length', x => x);
  for (const bad of ['SPHERE_B9_WF', 'PI_1_2026', 'PI_', 'SPHERE_B1_BEST']) assert.equal(R.parse(bad), null, bad);
  assert.equal(runOf('phase_sphere', 'PI_1'), 'PI_1_WF');
});
test('a trade says what was seen before it', () => {
  const r = R.reason('PI_1_WF', {signal_ms: 1.7e12, side: -1, setting: 'N60/unit/240m', level: null, values: {candles: 60, turn: -1.02, sinuosity: 1}, checks: ['fill_is_next_open']});
  assert.match(r.setup, /пол-оборота.*Шорт, вход 2023-11-14 22:13 UTC/); assert.equal(r.rule, '60 минутных свечей, все свечи равны, держать до 4 ч');
  assert.deepEqual(r.others, [['Свечей в линии', '60'], ['Поворот линии', '1,02 π'], ['Путь длиннее прямой', '×2,7']]); assert.deepEqual(r.checkNames, ['вход по открытию следующей минуты']);
  assert.deepEqual(R.reason('GRAVITY_G3_WF', {signal_ms: 1.7e12, side: 1, setting: 'any/1440m', level: 50000.26, values: {}}).others.length, 1);
});
test('records: a verdict, and what is missing', () => {
  const x = {trades: 9, net_bps: -12, gross_bps: 1, win_rate: .3, net_ci: [-20, -4]}, p = R.parse('SPHERE_B1');
  assert.match(R.summary(p, {verdict: 'убыточна', whole_history: x, walk_forward: x, random_bps: -11, holdout: {trades: 0}}).join(' '), /убыточна.*2022–2025: −0,120 %.*−0,200 % … −0,040 %.*Случайные входы.*−0,110 %.*сделок нет/);
  assert.match(R.summary(R.parse('GRAVITY_ACCRETION'), {refused: ['NO_BOOK_HISTORY']}).join(' '), /Не проверялась: нет истории стакана/);
  const [head, [row]] = R.settingRows(p, [{config: 'qlo0.1/qhi0.995/k10/240m', trades: 1, net_bps: 1}]); assert.equal(head.length, row.length);
});
