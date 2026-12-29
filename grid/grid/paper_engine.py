"""Simulated (paper) order matching against STORED market data. Pure, no I/O.

This module never talks to an exchange: it imports no network client, holds no
keys and produces no outbound request. It turns stored public trades and stored
order-book snapshots into fills of simulated orders placed in Terminan.

Fill rules (documented for the operator in docs/TERMINAL.md):

* Causality. An order is active only for stored trades whose *exchange* time is
  strictly after the order's ``placed_ms`` (a TP/SL child: strictly after the
  parent's fill). Fill timestamps are the exchange time of the trade that
  filled the order; no later data is ever used to price an earlier fill.
* Market: fills on the first eligible trade at that trade's price plus the
  impact of walking the stored book (latest snapshot at or before the trade,
  at most ``BOOK_MAX_AGE_MS`` old) for the order quantity. Without a usable
  book the price moves ``fallback_slippage_bps`` against the order (the
  same adverse arithmetic as Math's ``adverse_execution_price``). Taker fee.
* Limit, resting (not marketable at placement): queue-position pessimistic.
  A buy fills at its limit price only when a trade prints strictly *below* it
  (``through``), or when the volume traded exactly *at* the price since
  placement reaches the visible queue ahead of the order at placement plus
  the order quantity (``touch_volume``). Without a book at placement the queue
  is unknown and only a trade through the price fills. Maker fee. Sells
  mirror this.
* Limit, marketable at placement (crosses the stored best quote): a taker
  that fills on the first eligible trade at or better than the limit, at that
  trade's price. Taker fee.
* Stop (stop-market): triggers on the first eligible trade at or through the
  trigger and fills at the worse of the trigger and that trade's price (a gap
  through the stop is paid in full). Taker fee.
* TP / SL: after an entry with ``tp``/``sl`` fills, a reduce-only limit (TP)
  and a reduce-only stop (SL) for the filled quantity are created as one OCO
  pair; when one fills the other is cancelled. A flat position cancels all
  working reduce-only orders of the symbol.
* Orders fill whole (no partial fills). Simulated orders do not consume the
  stored liquidity of one another.
* Fee = price x quantity x rate (Math ``paper_entry_fee``), maker or taker
  rate from the account.

Missing data is handled by the caller (``paper_trading``): a window without
proven capture continuity is never passed here.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from fractions import Fraction

D = Decimal
BOOK_MAX_AGE_MS = 15_000
SESSIONS = (("asia", 0, 8), ("europe", 8, 16), ("us", 16, 24))


def dec(value):
    """Finite Decimal from str/int/Decimal; ValueError otherwise."""
    if value is None or isinstance(value, bool) or isinstance(value, float):
        raise ValueError("decimal required")
    try:
        out = D(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("decimal required") from None
    if not out.is_finite():
        raise ValueError("finite decimal required")
    return out


def text(value):
    """Canonical decimal text for JSON (no exponent for ordinary prices)."""
    if value is None:
        return None
    value = D(value)
    if value == 0:
        return "0"
    out = format(value.normalize(), "f")
    return out


@dataclass
class Policy:
    maker_fee_rate: Decimal = D("0.0002")
    taker_fee_rate: Decimal = D("0.0006")      # = Math PAPER_POLICY_DEFAULTS fee_rate
    fallback_slippage_bps: Decimal = D("2")    # = Math PAPER_POLICY_DEFAULTS slippage_bps
    # Simulated take-profits must clear this net return after both fees.
    # None only for pure order-mechanics models (the Lean OCO reference).
    min_net_tp_fraction: Decimal | None = D("0.01")


@dataclass
class Trade:
    t: int
    id: str
    p: Decimal
    v: Decimal


@dataclass
class Book:
    t: int
    bids: list   # [(price, qty)] best first
    asks: list


@dataclass
class Result:
    fills: list = field(default_factory=list)       # dicts
    children: list = field(default_factory=list)    # new order dicts (id None, key 'tmp')
    cancels: list = field(default_factory=list)     # (order_ref, reason)
    touched: dict = field(default_factory=dict)     # order_ref -> touch_volume


def parse_book(t, bids, asks):
    def side(rows, reverse):
        out = []
        for row in rows or []:
            try:
                p, q = dec(row[0]), dec(row[1])
            except (ValueError, TypeError, IndexError, KeyError):
                continue
            if p > 0 and q > 0:
                out.append((p, q))
        return sorted(out, key=lambda r: r[0], reverse=reverse)
    return Book(int(t), side(bids, True), side(asks, False))


def book_at(books, t):
    """Latest snapshot at or before ``t`` and at most BOOK_MAX_AGE_MS old."""
    best = None
    for b in books:
        if b.t <= t and (best is None or b.t > best.t):
            best = b
    if best is None or t - best.t > BOOK_MAX_AGE_MS:
        return None
    return best


def queue_ahead(book, side, price):
    """Visible quantity at ``price`` on the order's own side, 0 if the level is
    empty, None without a book (queue unknown -> only through-fills)."""
    if book is None:
        return None
    rows = book.bids if side == "buy" else book.asks
    return sum((q for p, q in rows if p == price), D(0))


def marketable(book, side, price):
    if book is None:
        return False
    if side == "buy":
        return bool(book.asks) and book.asks[0][0] <= price
    return bool(book.bids) and book.bids[0][0] >= price


def market_price(trade_price, side, qty, book, policy):
    """(price, basis) of a market fill on ``trade_price``."""
    if book is not None:
        levels = book.asks if side == "buy" else book.bids
        if levels:
            best = levels[0][0]
            left, cost, last = qty, D(0), best
            for p, q in levels:
                take = min(left, q)
                cost += take * p
                left -= take
                last = p
                if left <= 0:
                    break
            basis = "book_depth"
            if left > 0:
                cost += left * last   # beyond stored depth: priced at the last level
                basis = "book_depth_exhausted"
            vwap = cost / qty
            impact = (vwap - best) if side == "buy" else (best - vwap)
            impact = max(impact, D(0))
            return (trade_price + impact if side == "buy" else trade_price - impact), basis
    fraction = policy.fallback_slippage_bps / D(10000)
    factor = D(1) + fraction if side == "buy" else D(1) - fraction
    return trade_price * factor, "fallback_bps"


def _signed(side, qty):
    return qty if side == "buy" else -qty


def profitable_tp(side, entry, target, policy):
    """The one minimum-net formula (math_backtest.research.exit_policy, via
    scalp_costs). ``entry`` is the FILL price, so entry spread/slippage
    (book walk or ``fallback_slippage_bps``) is already in it; a TP is a
    limit that fills at its price or better, so no exit slippage is due. The
    fee rate is the larger of maker/taker on both fills (the liquidity of a
    future fill is unknown). Paper positions pay no funding."""
    from math_backtest.scalp_costs import meets_net_target

    if policy.min_net_tp_fraction is None:
        return True
    rate = max(policy.maker_fee_rate, policy.taker_fee_rate)
    return meets_net_target(entry, target, 1 if side == "buy" else -1, rate, rate, policy.min_net_tp_fraction)


def match(orders, trades, books, policy, positions, *, averages=None):
    """Run working ``orders`` of ONE symbol over time-ordered stored ``trades``.

    ``orders``: dicts with keys id, account, side, type, qty, price, tp, sl,
    reduce_only, role, parent_id, placed_ms, queue_ahead, touch_volume,
    marketable (Decimals for amounts). Mutated in place: ``status`` and fill
    fields. ``positions``: {account: signed qty} for this symbol, mutated.
    Returns a :class:`Result`; children carry ``ref`` keys ('c1', ...) and
    ``parent_ref`` pointing to their parent's id or ref.
    """
    out = Result()
    live = [o for o in orders if o.get("status", "WORKING") == "WORKING"]
    counter = [0]

    def ref(o):
        return o["id"] if o.get("id") is not None else o["ref"]

    def cancel(o, reason):
        o["status"] = "CANCELLED"
        o["cancel_reason"] = reason
        out.cancels.append((ref(o), reason))

    for trade in sorted(trades, key=lambda x: (x.t, x.id)):
        book = None
        for o in list(live):
            if o.get("status") != "WORKING" or trade.t <= o["placed_ms"]:
                continue
            side, typ, price = o["side"], o["type"], o.get("price")
            fill = None
            if typ == "market":
                book = book if book is not None else book_at(books, trade.t)
                fill = market_price(trade.p, side, o["qty"], book, policy) + ("taker",)
            elif typ == "limit" and o.get("marketable"):
                if (side == "buy" and trade.p <= price) or (side == "sell" and trade.p >= price):
                    fill = (trade.p, "marketable_limit", "taker")
            elif typ == "limit":
                through = trade.p < price if side == "buy" else trade.p > price
                if through:
                    fill = (price, "through", "maker")
                elif trade.p == price:
                    o["touch_volume"] = o.get("touch_volume", D(0)) + trade.v
                    out.touched[ref(o)] = o["touch_volume"]
                    ahead = o.get("queue_ahead")
                    if ahead is not None and o["touch_volume"] >= ahead + o["qty"]:
                        fill = (price, "touch_volume", "maker")
            elif typ == "stop":
                hit = trade.p >= price if side == "buy" else trade.p <= price
                if hit:
                    worst = max(price, trade.p) if side == "buy" else min(price, trade.p)
                    fill = (worst, "stop_gap" if worst != price else "stop", "taker")
            if fill is None:
                continue
            fill_price, basis, liquidity = fill
            account = o["account"]
            position = positions.get(account, D(0))
            qty = o["qty"]
            if o.get("reduce_only"):
                closing = (position > 0 and side == "sell") or (position < 0 and side == "buy")
                if not closing:
                    cancel(o, "REDUCE_ONLY_NO_POSITION")
                    live.remove(o)
                    continue
                qty = min(qty, abs(position))
            if typ == "stop":
                # Triggering converts the stop to a market order. Price the
                # actual closing quantity against depth, or the same adverse
                # fallback as other market fills, after applying reduce-only.
                book = book if book is not None else book_at(books, trade.t)
                fill_price, _ = market_price(fill_price, side, qty, book, policy)
            rate = policy.maker_fee_rate if liquidity == "maker" else policy.taker_fee_rate
            role = o.get("role", "entry")
            attached = o.get("tp")
            if role == "entry" and attached is not None and not profitable_tp(side, fill_price, attached, policy):
                cancel(o, "TP_MIN_NET_AFTER_FEES")
                live.remove(o)
                continue
            stop = o.get("sl")
            if role == "entry" and stop is not None and (stop >= fill_price if side == "buy" else stop <= fill_price):
                cancel(o, "SL_WRONG_SIDE")
                live.remove(o)
                continue
            average = averages.get(account) if averages is not None else None
            if role == "tp" and averages is not None and (average is None or not profitable_tp(
                    "buy" if position > 0 else "sell", average, fill_price, policy)):
                cancel(o, "TP_MIN_NET_AFTER_FEES")
                live.remove(o)
                continue
            fee = fill_price * qty * rate
            o["status"] = "FILLED"
            o["filled_ms"] = trade.t
            o["fill_price"] = fill_price
            o["filled_qty"] = qty
            positions[account] = position + _signed(side, qty)
            if averages is not None:
                updated = positions[account]
                if updated == 0:
                    averages.pop(account, None)
                elif position * updated <= 0:
                    averages[account] = fill_price
                elif average is not None and abs(updated) > abs(position):
                    averages[account] = (average * abs(position) + fill_price * qty) / abs(updated)
            out.fills.append({"order": ref(o), "account": account, "side": side, "qty": qty,
                              "price": fill_price, "fee": fee, "liquidity": liquidity,
                              "role": o.get("role", "entry"), "exchange_ts_ms": trade.t,
                              "trade_id": trade.id, "basis": basis})
            live.remove(o)
            if o.get("role") in ("tp", "sl") and o.get("parent_ref", o.get("parent_id")) is not None:
                parent = o.get("parent_ref", o.get("parent_id"))
                for sibling in list(live):
                    if (sibling.get("role") in ("tp", "sl") and sibling is not o and
                            sibling.get("parent_ref", sibling.get("parent_id")) == parent):
                        cancel(sibling, "OCO")
                        live.remove(sibling)
            if positions[account] == 0:
                for other in list(live):
                    if other["account"] == account and other.get("reduce_only"):
                        cancel(other, "POSITION_FLAT")
                        live.remove(other)
            if o.get("role", "entry") == "entry" and not o.get("reduce_only"):
                exit_side = "sell" if side == "buy" else "buy"
                fill_book = book_at(books, trade.t)
                for role, level, typ2 in (("tp", o.get("tp"), "limit"), ("sl", o.get("sl"), "stop")):
                    if level is None:
                        continue
                    counter[0] += 1
                    child = {"id": None, "ref": f"c{counter[0]}", "account": account, "side": exit_side,
                             "type": typ2, "qty": qty, "price": level, "tp": None, "sl": None,
                             "reduce_only": True, "role": role, "parent_ref": ref(o),
                             "placed_ms": trade.t, "status": "WORKING", "touch_volume": D(0),
                             "queue_ahead": queue_ahead(fill_book, exit_side, level) if typ2 == "limit" else None,
                             "marketable": marketable(fill_book, exit_side, level) if typ2 == "limit" else False}
                    out.children.append(child)
                    live.append(child)
    return out


# ---------------------------------------------------------------- statistics

def session_of(ms):
    hour = (int(ms) // 3_600_000) % 24
    return next(name for name, lo, hi in SESSIONS if lo <= hour < hi)


def _exact(value):
    """A Fraction as Decimal: exact when it terminates, else 28 significant digits.

    Accounting runs in exact rationals (cost basis = sum of qty x price, fee
    shares, realized PnL); this is the only rounding, at the output boundary.
    """
    value = Fraction(value)
    if value.denominator == 1:
        return D(value.numerator)
    return D(value.numerator) / D(value.denominator)


def round_trips(fills):
    """Closed trades (flat -> position -> flat) per symbol from time-ordered fills.

    Each fill: symbol, side, qty, price, fee, exchange_ts_ms, order_id, role.
    Returns (trips, open_positions).

    Average cost is kept as the exact total cost of the open quantity (sum of
    qty x price, a ``Fraction``); the average price is divided out only for
    display. Buy 1@10, buy 2@11, sell 3@12 realizes exactly 4 (Lean vector
    ``average_cost_divides_by_three``), not 3.99..9 as 28-digit Decimal
    division of a running average gave.
    """
    trips, state = [], {}
    for f in sorted(fills, key=lambda x: (x["exchange_ts_ms"], x.get("id") or 0)):
        sym = f["symbol"]
        q = dec(f["qty"]); p = dec(f["price"]); fee = Fraction(dec(f["fee"]))
        signed = _signed(f["side"], q)
        s = state.get(sym)
        while q > 0:
            if s is None or s["qty"] == 0:
                s = state[sym] = {"qty": D(0), "cost": Fraction(0), "avg": Fraction(0), "entry_ts": f["exchange_ts_ms"],
                                  "side": "long" if signed > 0 else "short", "max_qty": D(0),
                                  "gross": Fraction(0), "fees": Fraction(0), "exit_cost": D(0),
                                  "exit_qty": D(0), "entries": [], "exits": []}
            same = (s["qty"] >= 0 and signed > 0) or (s["qty"] <= 0 and signed < 0)
            if same:
                s["cost"] += Fraction(p) * Fraction(q)
                s["qty"] += _signed(f["side"], q)
                # Average entry price (exact); reductions do not change it.
                s["avg"] = s["cost"] / Fraction(abs(s["qty"]))
                s["max_qty"] = max(s["max_qty"], abs(s["qty"]))
                s["fees"] += fee
                s["entries"].append({"t": f["exchange_ts_ms"], "price": text(p), "qty": text(q),
                                     "order_id": f.get("order_id")})
                q = D(0)
            else:
                closed = min(q, abs(s["qty"]))
                direction = 1 if s["qty"] > 0 else -1
                # Cost of the closed part at the average price, in exact rationals.
                removed = s["cost"] * Fraction(closed) / Fraction(abs(s["qty"]))
                s["gross"] += (Fraction(p) * Fraction(closed) - removed) * direction
                s["cost"] -= removed
                share = fee * Fraction(closed) / Fraction(q)
                s["fees"] += share
                fee -= share
                s["exit_cost"] += p * closed
                s["exit_qty"] += closed
                s["exits"].append({"t": f["exchange_ts_ms"], "price": text(p), "qty": text(closed),
                                   "order_id": f.get("order_id"), "role": f.get("role")})
                s["qty"] += closed * (1 if direction < 0 else -1)
                q -= closed
                if s["qty"] == 0:
                    net = s["gross"] - s["fees"]
                    trips.append({"symbol": sym, "side": s["side"], "qty": text(s["max_qty"]),
                                  "entry_ts_ms": s["entry_ts"],
                                  "entry_price": text(_exact(s["avg"])),
                                  "exit_ts_ms": f["exchange_ts_ms"],
                                  "exit_price": text(s["exit_cost"] / s["exit_qty"]),
                                  "gross_pnl": text(_exact(s["gross"])), "fees": text(_exact(s["fees"])),
                                  "net_pnl": text(_exact(net)), "session": session_of(s["entry_ts"]),
                                  "exit_role": f.get("role"), "entries": s["entries"], "exits": s["exits"]})
                    s = None
                    state[sym] = None
    open_positions = {sym: {"qty": text(s["qty"]), "avg_price": text(_exact(s["avg"])),
                            "side": s["side"], "entry_ts_ms": s["entry_ts"],
                            "realized_gross": text(_exact(s["gross"])), "fees": text(_exact(s["fees"]))}
                      for sym, s in state.items() if s is not None and s["qty"] != 0}
    return trips, open_positions


def _group(trips, key):
    out = {}
    for t in trips:
        g = out.setdefault(t[key], {"trades": 0, "wins": 0, "net_pnl": D(0)})
        g["trades"] += 1
        g["wins"] += dec(t["net_pnl"]) > 0
        g["net_pnl"] += dec(t["net_pnl"])
    return {k: {"trades": v["trades"], "wins": v["wins"],
                "win_rate": v["wins"] / v["trades"], "net_pnl": text(v["net_pnl"])}
            for k, v in sorted(out.items())}


def statistics(fills, starting_balance):
    """Equity curve, closed trades and summary metrics of an account."""
    start = dec(starting_balance)
    trips, open_positions = round_trips(fills)
    # The curve steps at each closed trade by its net PnL (entry and exit fees
    # included); fees of a still open position appear once it is closed.
    equity, peak, max_dd, max_dd_pct = start, start, D(0), D(0)
    points = [{"t": None, "equity": text(start)}]
    for t in sorted(trips, key=lambda x: x["exit_ts_ms"]):
        equity += dec(t["net_pnl"])
        peak = max(peak, equity)
        dd = peak - equity
        if dd > max_dd:
            max_dd = dd
            max_dd_pct = dd / peak if peak > 0 else D(0)
        points.append({"t": t["exit_ts_ms"], "equity": text(equity)})
    wins = [dec(t["net_pnl"]) for t in trips if dec(t["net_pnl"]) > 0]
    losses = [dec(t["net_pnl"]) for t in trips if dec(t["net_pnl"]) <= 0]
    gross_win, gross_loss = sum(wins, D(0)), -sum(losses, D(0))
    net = sum((dec(t["net_pnl"]) for t in trips), D(0))
    fees = sum((dec(f["fee"]) for f in fills), D(0))
    n = len(trips)
    return {
        "starting_balance": text(start), "equity": text(start + net),
        "summary": {
            "trades": n, "wins": len(wins), "losses": len(losses),
            "win_rate": (len(wins) / n) if n else None,
            "profit_factor": (float(gross_win / gross_loss) if gross_loss > 0 else None),
            "net_pnl": text(net), "gross_profit": text(gross_win), "gross_loss": text(gross_loss),
            "fees": text(fees),
            "avg_win": text(gross_win / len(wins)) if wins else None,
            "avg_loss": text(-gross_loss / len(losses)) if losses else None,
            "expectancy": text(net / n) if n else None,
            "max_drawdown": text(max_dd), "max_drawdown_pct": float(max_dd_pct),
            "fills": len(fills),
        },
        "equity_curve": points,
        "trades": trips,
        "open_positions": open_positions,
        "per_symbol": _group(trips, "symbol"),
        "per_session": _group(trips, "session"),
    }
