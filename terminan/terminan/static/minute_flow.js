// Pure logic of the running cluster beside the tape: a trade appears on the
// tape, flies to its price in the cluster and is counted when it lands.
// static/terminal.js draws it; tests/js/minute_flow.test.mjs checks it.
// DISPLAY ONLY: nothing here places or routes orders.

export const MINUTE = 60000;
// The tape is shown this much behind Grid's clock: trades arrive in portions
// every two seconds, and played out with a delay they run evenly.
export const LAG_MS = 2200;

// How long a trade flies from the tape to the cluster.
export const FLY_MS = 450;

/** The clock of the tape: behind Grid's now, and it never runs backwards (a jump of more than 5 s is a new clock). */
export function showClock(previous, now, lag = LAG_MS) {
  const want = now - lag;
  return previous != null && want < previous && previous - want < 5000 ? previous : want;
}

/** Trades shown for the first time between two clocks, joined by row and side; the largest `most` of them. */
export function newPrints(trades, {from, to, unitFor, most = 14}) {
  const groups = new Map();
  if (from == null || !(to > from)) return [];
  for (const t of trades || []) {
    if (!(t.t > from && t.t <= to)) continue;
    const vol = Number(t.v), side = String(t.side).toLowerCase() === 'sell' ? 'sell' : 'buy', u = unitFor(t.p, side);
    if (!(vol > 0) || !Number.isFinite(u)) continue;
    const g = groups.get(side + u);
    if (g) g.vol += vol; else groups.set(side + u, {u, side, vol});
  }
  return [...groups.values()].sort((a, b) => b.vol - a.vol).slice(0, most);
}

/**
 * The running candle built from the tape while Grid has not sent it yet, or
 * null: nothing is missing, or no trade of it was seen. `tape: true` marks it.
 */
export function candleFromTape(rows, trades, clock, tfMs) {
  const last = rows[rows.length - 1], t = Math.floor(clock / tfMs) * tfMs;
  if (!last || !(last.t + tfMs === t || last.t === t && last.tape)) return null;
  let c = null;
  for (const x of trades) {
    const p = Number(x.p); if (!(x.t >= t && x.t <= clock) || !(p > 0)) continue;
    if (!c) c = {t, o: x.p, h: x.p, l: x.p, c: x.p, v: 0, complete: false, tape: true};
    if (p > Number(c.h)) c.h = x.p;
    if (p < Number(c.l)) c.l = x.p;
    c.c = x.p; c.v += Number(x.v) || 0;
  }
  return c;
}

/** Time left in a candle, in words. */
export function leftText(ms) {
  const s = Math.max(0, Math.ceil(ms / 1000));
  return s < 120 ? s + ' с' : s < 7200 ? Math.ceil(s / 60) + ' мин' : Math.ceil(s / 3600) + ' ч';
}

/** One plain sentence about who was more active. */
export function balanceText(buy, sell) {
  const all = buy + sell;
  if (!(all > 0)) return 'Сделок пока нет';
  const share = Math.round(100 * buy / all);
  if (share >= 45 && share <= 55) return 'Покупают и продают поровну';
  return share > 55 ? `Покупают активнее: ${share} % объёма` : `Продают активнее: ${100 - share} % объёма`;
}

/**
 * The ladder step at which a usual minute takes about half of the visible
 * rows. `ranges` are high minus low of recent minutes, `span` the same for the
 * last few together: after a sharp move they should still be on the screen,
 * but a minute never gets more than three times coarser. The current step stays
 * while it still fits, so the prices do not jump. Null: too little is known.
 */
export function stepForMinute({ranges, span = 0, tick, rows, steps, current = null}) {
  const good = (ranges || []).filter(x => Number.isFinite(x) && x > 0).sort((a, b) => a - b);
  if (good.length < 10 || !(tick > 0) || !(rows > 0) || !steps.length) return null;
  const minute = good[good.length >> 1] / tick / (rows * 0.5);
  const need = Math.max(minute, Math.min(minute * 3, span / tick / (rows * 1.3) || 0));
  if (current != null && steps.includes(current) && current >= need * 0.8 && current <= need * 5) return current;
  const step = steps.find(s => s >= need) ?? steps[steps.length - 1];
  return step > minute * 3 ? steps.filter(s => s >= minute && s <= minute * 3).pop() ?? step : step;
}
