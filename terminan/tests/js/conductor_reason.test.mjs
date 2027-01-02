import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {POLICIES, parse, setting, settingRows, summary} from '../../terminan/static/conductor_reason.js';
import '../../terminan/static/strategy_reason.js';

const R = globalThis.TerminanStrategyReason;

test('every way to choose has words, and no other', () => {
  const source = readFileSync(new URL('../../../math/scripts/strategy_audit/conductor.py', import.meta.url), 'utf8');
  const contexts = [...source.match(/^CONTEXTS = \{(.+)\}/m)[1].matchAll(/"([A-Z_]+)"/g)].map(m => m[1]);
  assert.deepEqual([...contexts, 'ALL', 'RULES', 'BEST', 'CAREFUL', 'LUCK', 'RANDOM', 'MODEL', 'MODEL_NONEWS', 'MODEL_LUCK'], Object.keys(POLICIES));
  for (const bad of ['COND_toString', 'COND_X', 'PF_HOLD', '']) assert.equal(parse(bad), null);
});

test('a choice is told with its surroundings', () => {
  const d = {signal_ms: 1.7e12, side: -1, source: 'price_action', source_version: '1.0', source_variant: 'PA_4H_PIN_ZONE_WF', slots: 3, surroundings: {NEWS: 'всплеск мировых новостей', PLACE: 'у POC позади', evil: 'x'}, values: {}, checks: ['past_only']};
  const t = R.reason('COND_PLACE', d);
  assert.match(t.setup, /шорт.*Пин-бар, у поддержки · 4ч/); assert.deepEqual(t.others, [['Новости', 'всплеск мировых новостей'], ['Место цены', 'у POC позади'], ['Доля счёта', '1/3']]);
  assert.match(R.reason('COND_RANDOM', d).rule, /случайный/); assert.equal(R.title('COND_BEST'), 'Дирижёр: лучший набор из всех');
});

test('settings and results in words', () => {
  assert.equal(setting('PLACE/90d/k50/z1/5bp/3'), 'по месту цены: уровень, POC, средняя дня: память 90 дней, осторожность 50, запас 1 ошибки, ждём от 0,05 %, до 3 сделок сразу');
  assert.equal(setting('MODEL/0bp/1'), 'обученная модель: ждём от 0,00 %, одна сделка за раз'); assert.equal(setting('x'), 'x');
  const w = {trades: 1200, net_bps: -3.2, net_ci: [-5, -1], win_rate: .51, growth_pct: -40, drawdown_pct: 45};
  const s = summary(parse('COND_ALL'), {verdict: 'убыточна', walk_forward: w, holdout: {}, methods_used: 9}).join(' ');
  assert.match(s, /убыточна.*−0,032 %.*51,0 %.*падение −45,0 %.*сделок нет.*методов: 9/);
  assert.equal(settingRows(null, [{config: 'NONE/30d/k50/z0/0bp/1', trades: 5, net_bps: 1, win_rate: .5, sealed_bps: null}])[1][0][4], '—');
});
