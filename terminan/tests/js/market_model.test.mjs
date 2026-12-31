import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {KINDS, bySize, dice, liquid, lost, players} from '../../terminan/static/market_model.js';

const game = (crowd, before, end = .05) => ({per_year_pct_of_crowd_capital: {crowd, crowd_before_fees: before}, volatility_at_the_end: end});
test('the loss of the crowd is split into fees and other players', () => {
  const s = lost(game(-600, -150)); assert.equal(s.others, .25); assert.equal(s.fees, .75);
  assert.deepEqual(lost(game(-400, 20)), {fees: 1, others: 0}); assert.deepEqual(lost(game(5, 20)), {fees: 0, others: 0});
});
test('the answers follow the numbers', () => {
  const r = {games: {pushed: game(-1, -1, .054), real: game(-600, -150)}, crowd: {cancelled: .74}}, [earn, move, against] = players(r).map(x => x[1]);
  assert.match(earn, /всегда ноль.*75 % потерь.*комиссии, 25 % забирают/); assert.match(move, /график стоит.*сами качают цену, на 5,4 % в день/); assert.match(against, /74 % их позиций/);
  assert.match(players({...r, games: {...r.games, pushed: game(-1, -1, 0)}})[1][1], /затихает/);
});
test('crowds are ordered by their size, not by the order of the database', () => assert.deepEqual(bySize({'1.0': {crowd_share_of_turnover: .96}, '0.05': {crowd_share_of_turnover: .5}, '0.001': {crowd_share_of_turnover: .02}}).map(x => x.crowd_share_of_turnover), [.02, .5, .96]));
test('the kinds are those of the model', () => assert.deepEqual(Object.keys(KINDS), /^KINDS = \(([^)]*)\)/m.exec(readFileSync(new URL('../../../math/scripts/strategy_audit/players.py', import.meta.url), 'utf8'))[1].match(/\w+/g)));
test('the liquid explains the past and hardly sees ahead', () => {
  const x = liquid({darcy_r2: {'10m': {flow: .541}, '60m': {flow: .623}}, impact_exponent: {'10s': .503}, after_the_push: {'600s': [-.0655, -6], '3600s': [-.0943, -5]}, flatness: {'10s': 201.3, '86400s': 6.8}, cascade: {large_then_small: .452, small_then_large: .379},
    forecasts: {FLUID_1m: {2026: {always_bp: .156}}, FLUID_10m: {2026: {always_bp: .349}}}});
  assert.match(x.text, /54 % движений за 10 минут и 62 % за час.*0,0016 % за минуту и 0,0035 % за 10 минут.*0,12 %/); assert.doesNotMatch(JSON.stringify(x), /undefined|NaN/); assert.match(x.rows[1][1], /6,5 % за 10 минут|6,6 % за 10 минут/);
});
test('Monte Carlo promises nothing', () => {
  const r = {strategies: 2700, in_profit: 800, draws: 2000, remarkable: 0, entry_better_1pct: 40, entry_worse_1pct: 90, entry_expected_1pct: 27.2};
  assert.match(dice(r), /не оказалась ни одна.*случайного момента у 40, хуже случайного у 90.*по 27/); assert.match(dice({...r, remarkable: 3}), /оказались 3/);
});
