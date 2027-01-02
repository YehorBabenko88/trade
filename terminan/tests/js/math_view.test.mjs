import test from 'node:test';
import assert from 'node:assert/strict';
import {layout, edges, nearest, verdicts, cards, translators, looks, wishes, short, link, chance, bp, paperLink} from '../../terminan/static/math_view.js';

const engine = {fields: [{id: 'A', name: 'а'}, {id: 'B', name: 'б'}, {id: 'C', name: 'в'}], links: [{a: 'A', b: 'B', tested: 2, papers: 1, best_t: -1}, {a: 'A', b: 'C', tested: 1, papers: 0, best_t: 2}, {a: 'B', b: 'C', tested: 0, papers: 9, best_t: null}],
  rounds: [{tried: 16000, tested: 10, confirmed: 0}, {tried: 16000, tested: 10, confirmed: 1}], knowledge: {papers: 5}};
test('fields stand apart and links keep what was tested', () => {
  const p = [...layout(engine.fields).values()];
  assert.ok(p.every((a, i) => p.every((b, j) => i === j || Math.hypot(a.x - b.x, a.y - b.y) > 50)));
  const e = edges(engine.links);
  assert.deepEqual(e.map(x => [x.a + x.b, x.color]), [['BC', '#55677a'], ['AB', '#ef5f6f'], ['AC', '#199e70']]);
  assert.equal(edges(engine.links, 2).length, 2);
});
test('verdicts are added up without inventing a proof', () => {
  const j = [{strategy: 'smart_money', total: 4, unit: 'net_bps', best: [], verdicts: {'убыточна': 2, 'преимущество не доказано': 1, 'мало данных': 1}}, {strategy: 'learned_filter', total: 2, best: [], verdicts: {'контроль': 1, 'преимущество доказано': 1}}];
  assert.deepEqual(verdicts(j).map(x => x.proven), [0, 1]);
  const c = Object.fromEntries(cards({engine, journals: j}));
  assert.equal(c['Гипотез подтверждено'], '1'); assert.equal(c['Доказанных стратегий'], '1'); assert.equal(c['Стратегий с выводом'], '6');
  assert.equal(cards({engine: null, journals: []}).length, 2);
});
test('long names are cut on the map only', () => { assert.equal(short('теория игр'), 'теория игр'); assert.equal(short('а'.repeat(40)).length, 30); });
test('the observer shows what fails first', () => {
  const x = looks({made_ms: 0, checks: [{group: 'DATA', text: 'а', counted: 5, bad: 0, ok: true, why: ''}, {group: 'TRADES', text: 'б', counted: 9, bad: 2, ok: false, why: 'в'}]});
  assert.deepEqual(x.rows, [['сделки', 'б', 9, 2, 'не сходится', 'в'], ['данные', 'а', 5, 0, 'в порядке', '']]); assert.match(x.line, /проверок 2, не сходится 1/); assert.equal(looks(undefined).rows.length, 0);
});
test('wishes keep their order', () => { assert.deepEqual(wishes([{kind: 'DATA', text: 'т', why: 'п', who: 'к', first_ms: 0}])[0].slice(0, 4), ['данные', 'т', 'п', 'к']); assert.deepEqual(wishes(undefined), []); });
test('translators tell what they are and how many failed the exam', () => {
  const t = translators({exams: {sense: 1200, passed: 30}, made: [{field: 'теория игр', words: 'цена и дельта → цена игры', says: 'выше, когда ровный рост', tested: 2, made_ms: 0}]});
  assert.deepEqual(t.rows[0].slice(0, 4), ['теория игр', 'цена и дельта → цена игры', 'выше, когда ровный рост', 2]);
  assert.match(t.line, /^Экзаменов: 1.230\. не отличает ни один известный закон от случайности — 1.200; приняты экзаменом — 30\.$/);
  assert.deepEqual(translators(undefined), {rows: [], line: 'Экзаменов ещё не было.'});
});
test('links lead to the run of the verdict', () => {
  assert.match(link('BTCUSDT', 'math_hypotheses', 'HY_001_01'), /run=HY_001_01_BASE$/);
  assert.match(link('BTCUSDT', 'smart_money', 'SMC_1H_BOS'), /source=journal%3Asmart_money&run=SMC_1H_BOS_WF$/);
  assert.match(link('BTCUSDT', 'learned_filter', 'PORTFOLIO_ONE'), /run=PORTFOLIO_ONE$/);
  assert.deepEqual(nearest([{p: .003, needed_p: .0025}, {p: .001, needed_p: .0001}, {p: null}]).map(x => x.p), [.003, .001, null]);
  assert.equal(chance(.00005), '< 0,01 %'); assert.equal(bp(-12), '-0,12 %');
});

test('a paper opens where it can be read', () => {
  assert.equal(paperLink('zb:7388305'), 'https://zbmath.org/7388305');
  assert.equal(paperLink('2003.01027'), 'https://arxiv.org/abs/2003.01027');
  assert.equal(paperLink('math.AG/0601001'), 'https://arxiv.org/abs/math.AG/0601001');
});
