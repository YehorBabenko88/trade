import test from 'node:test';
import assert from 'node:assert/strict';
import {answer, conclusion, groupOf, lastYear, percent, plural, runOf, scaleOf, tally, tradesLink} from '../../terminan/static/results.js';

const j = verdicts => tally({verdicts});

test('only the exact word is a proof; controls and rows without a verdict are not counted', () => {
  assert.equal(groupOf('прибыльна'), 'proven');
  assert.equal(groupOf('что-то новое'), 'open');
  assert.deepEqual(j({'убыточна': 3, 'преимущество не доказано': 2, 'мало данных': 1, 'контроль': 9, null: 4}), {proven: 0, open: 2, lost: 3, few: 1, total: 6});
});
test('a family is concluded in plain words', () => {
  assert.equal(conclusion(j({'убыточна': 8, 'мало данных': 2})), 'Почти все теряют деньги');
  assert.equal(conclusion(j({'убыточна': 2, 'преимущество не доказано': 8})), 'Прибыль не отличить от везения');
  assert.equal(conclusion(j({'мало данных': 8, 'убыточна': 1})), 'Сделок пока мало');
  assert.equal(conclusion(j({'прибыльна': 1, 'убыточна': 9})), '1 вариант прошёл все проверки');
  assert.equal(conclusion(j({})), 'Выводов пока нет');
});
test('the answer never promises profit without a proof', () => {
  assert.match(answer(j({'преимущество не доказано': 5}))[0], /доказанной прибылью пока нет/);
  assert.match(answer(j({'прибыльна': 2, 'убыточна': 5}))[0], /^Все проверки прошли 2 варианта/);
  assert.equal(answer(j({}))[0], 'Итогов пока нет');
});
test('numbers and Russian plurals', () => {
  assert.deepEqual([percent(35), percent(-1234), percent(4.7, 'year_pct'), percent(null), percent(0.1)], ['+0,35 %', '−12,3 %', '+4,70 %', 'нет данных', '0,00 %']);
  assert.deepEqual([1, 2, 5, 11, 12, 21, 113].map(n => plural(n, 'a', 'b', 'c')), ['a', 'b', 'c', 'c', 'c', 'a', 'c']);
});
test('2026 is not a check for the rules that learned on it', () => {
  assert.deepEqual(lastYear('trader_rules', {sealed: 50, sealed_trades: 9}), ['В 2026 году правила учились', '']);
  assert.deepEqual(lastYear('smart_money', {sealed: -10, sealed_trades: 9, unit: 'net_bps'}), ['−0,10 %', 'bad']);
  assert.deepEqual(lastYear('neural_walk', {sealed: null, sealed_trades: 0}), ['Сделок не было', '']);
});
test('the scale holds zero and the links lead to the judged run', () => {
  const s = scaleOf([{low: 5, high: 20, value: 10}]);
  assert.ok(s.at(0, 100) > 0 && s.at(20, 100) < 100 && s.at(0, 100) < s.at(5, 100));
  assert.deepEqual([runOf('smart_money', 'A'), runOf('moving_exits', 'A'), runOf('grid_baskets', 'A')], ['A_WF', 'A', 'A_BEST']);
  assert.match(tradesLink('smart_money', 'A_WF'), /source=journal%3Asmart_money&run=A_WF/);
});
