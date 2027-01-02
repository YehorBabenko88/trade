// Strategies that lead a whole position (math/scripts/strategy_audit/accounts.py, accounts 1.0) in words: why a step was opened and how it ended.
// Pure, used by strategy_reason.js and results.js; tests/js/accounts_reason.test.mjs compares the names with the Python file.

/** strategy: [name, why, how it ends]. */
export const ACCOUNTS = Object.freeze({
  TREND_LS: ['тренд с заданным риском', 'раз в сутки позиция встаёт по знаку движений за несколько сроков; чем бурнее рынок, тем она меньше', 'шаг закрыт, когда нужная позиция стала меньше'],
  TREND_LONG: ['тренд с заданным риском, только лонг', 'раз в сутки: пока движения за несколько сроков растут, держим лонг; чем бурнее рынок, тем он меньше', 'шаг закрыт, когда нужная позиция стала меньше'],
  DONCHIAN: ['каналы Дончиана вместе, только лонг', 'раз в сутки: чем больше каналов пробито вверх, тем больше лонг', 'шаг закрыт, когда каналы выключились или рынок стал бурнее'],
  MAKER: ['заявки с двух сторон', 'заявки стоят ниже и выше цены; эту цена прошла насквозь', 'закрыт встречной заявкой или по рынку через сутки'],
  LEAD_BINANCE: ['вслед за фьючерсом Binance', 'фьючерс Binance за минуты ушёл дальше, чем Bybit: вход вслед за ним', 'закрыт по времени'],
  LEAD_SPOT: ['вслед за спотом Binance', 'спот Binance за минуты ушёл дальше, чем Bybit: вход вслед за ним', 'закрыт по времени'],
  LEAD_COINBASE: ['вслед за Coinbase', 'Coinbase за минуты ушла дальше, чем Bybit: вход вслед за ней', 'закрыт по времени'],
  PREMIUM: ['премия Coinbase', 'цена на Coinbase необычно отличается от Binance: вход по ней', 'закрыт по времени'],
  FUNDING_SNIPE: ['вход под выплату фандинга', 'ожидается крупная выплата: вход на сторону, которая её получит', 'закрыт вскоре после выплаты'],
  CARRY: ['спот против фьючерса', 'куплен спот и продан фьючерс: цена не важна, доход даёт фандинг', 'пара закрыта, когда выплаты упали'],
  HOLD: ['купил и держи', 'для сравнения: куплено один раз', 'не закрывается'],
  DCA: ['покупка каждую неделю', 'для сравнения: одинаковая сумма каждую неделю', 'не закрывается'],
  DCA_DIP: ['покупка каждую неделю на спаде', 'для сравнения: покупка, только когда цена ниже средней за 200 дней', 'не закрывается'],
  REBALANCE: ['половина счёта в биткоине', 'для сравнения: доля возвращается к половине, когда ушла на 5 %', 'не закрывается'],
});
const NAME = /^PF_([A-Z_]+?)(?:_(BASE|WF))?$/, ROLE = {BASE: 'заданные параметры', WF: 'параметры по прошлому'};
const num = (v, d) => v.toFixed(d).replace('.', ','), bp = v => Number.isFinite(v) ? (v > 0 ? '+' : v < 0 ? '−' : '') + num(Math.abs(v) / 100, 3) + ' %' : '—';
const count = v => (v || 0).toLocaleString('ru-RU'), when = t => new Date(t).toISOString().slice(0, 16).replace('T', ' ') + ' UTC', big = s => s[0].toUpperCase() + s.slice(1);

export function parse(run) {
  const m = NAME.exec(run || '');
  return m && Object.hasOwn(ACCOUNTS, m[1]) ? {account: m[1], role: m[2] || null, name: run} : null;
}
export const levelName = () => 'цена входа';
export const title = p => ACCOUNTS[p.account][0] + (p.role ? ` · ${ROLE[p.role]}` : '');

/** Settings of one strategy in words. */
export function setting(p, text) {
  const [a, b, c] = String(text).split('/');
  if (p.account.startsWith('TREND')) return `сроки ${a.replaceAll('+', ', ')} дней, риск ${num(b * 100, 0)} % в год`;
  if (p.account === 'DONCHIAN') return `каналы ${a === 'all' ? 'от 5 до 360' : a.replace('-', '–')} дней, риск ${num(b * 100, 0)} % в год`;
  if (p.account === 'MAKER') return `расстояние ${a} обычных минут, до ${b} шагов, ${+c ? 'заявки сдвигаются против позиции' : 'без сдвига'}`;
  if (p.account.startsWith('LEAD')) return `движение за ${a} мин, сильнее обычного в ${b} раз, держать ${c} мин`;
  if (p.account === 'PREMIUM') return `${a === 'with' ? 'по премии' : 'против премии'}, от ${b} отклонений, держать ${c} ч`;
  if (p.account === 'FUNDING_SNIPE') return `выплата от ${num(a / 100, 2)} %, вход за ${b} мин, выход через ${c} мин`;
  if (p.account === 'CARRY') return `средняя выплата за ${a} раз выше ${num(b / 100, 3)} %`;
  return text;
}
const CHECKS = {signal_before_fill: 'сигнал известен до входа', fill_is_next_open: 'вход по цене минуты', result_adds_up: 'результат сходится'};

export function reason(p, d) {
  const [, why, end] = ACCOUNTS[p.account];
  return {setup: `${big(why)}. ${d.side > 0 ? 'Лонг' : 'Шорт'}, шаг на 100 $, вход ${when(d.signal_ms)}.`, rule: `${big(end)}; в конце каждого полугодия позиция закрывается`, conditions: [], met: true,
    checks: (d.checks || []).length, checkNames: (d.checks || []).map(c => CHECKS[c] || c), others: []};
}

export function summary(p, r) {
  if (r.put_in) return ['Это не стратегия, а сравнение.', `За ${num(r.years, 1)} года вложено ${num(r.put_in * 100, 0)} $, в конце ${num(r.end * 100, 0)} $.`, `Самое глубокое падение счёта: ${num(r.deepest_fall_pct, 0)} %.`];
  const b = r.whole_history || {}, w = r.walk_forward || {}, h = r.holdout || {}, of = x => `${bp(x.net_bps)} на шаг, шагов ${count(x.trades)}`;
  const out = [`Вывод: ${r.verdict}.`];
  if (b.trades) out.push(`Заданные параметры, вся история: ${of(b)}.`);
  out.push(w.trades ? `Параметры по прошлому: ${bp(w.net_bps)} на шаг (возможный разброс ${bp(w.net_ci?.[0])} … ${bp(w.net_ci?.[1])}), шагов ${count(w.trades)}.` : 'Для выбора параметров по прошлому сделок слишком мало.');
  out.push(h.trades ? `2026 год: ${of(h)}.` : '2026 год: сделок нет.');
  if (p.account === 'CARRY') out.push('Сделки на график не выведены: вторая половина пары куплена на споте другой биржи.');
  return out;
}
export const settingRows = (p, rows) => [['Параметры', 'Шагов до 2026', 'Средняя, %', 'Прибыльных', '2026, средняя, %'], [...rows].sort((a, b) => (b.net_bps ?? -1e9) - (a.net_bps ?? -1e9))
  .map(r => [setting(p, r.config), count(r.trades), bp(r.net_bps), r.win_rate == null ? '—' : num(r.win_rate * 100, 1) + ' %', bp(r.sealed_bps)])];
