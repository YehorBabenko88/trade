"""Public BTC trades of other people: lead traders of OKX and accounts of Hyperliquid (read only, no key, nothing about us is sent).

    python -m strategy_audit.traders collect <directory> [minutes]   (traders/positions.json; goes on where it stopped)

OKX publishes the closed positions of its lead traders (entry and exit time and price, side, leverage), about three months back. Hyperliquid
is a public ledger: the fills of any account, the newest ten thousand of each. A POSITION goes from flat to flat; one that was open
before the first fill known is left out.

WHO is asked, written before any trade was looked at. OKX: every lead trader of futures that the ranking shows. Hyperliquid: of the accounts
of its ranking that hold at least 10,000 USD and traded 1 to 300 million USD in all, 300 of the tenth that earned most and 300 of all
others, drawn by a hash of the address. Today's ranking knows who won: "winners trade so" may only be said about what they do, never about what
it earns; for that there are the others and the days after ``first_seen``.
Accounts that fill two thousand orders in under three days are machines quoting both sides: noted, not followed.

Names are not kept: a trader is a letter and a short hash.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HL, BOARD = "https://api.hyperliquid.xyz/info", "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
OKX = "https://www.okx.com/api/v5/copytrading/"
AGENT = {"User-Agent": "market-data-reader/1.0", "Content-Type": "application/json"}
EACH, HOLDS, TRADED = 300, 10_000, (1e6, 3e8)
WEIGHT_PER_MINUTE = 800                                    # of the 1200 Hyperliquid allows an address
PAGE, PAGES, MACHINE_MS = 2000, 6, 3 * 86_400_000
READER = 2                                                 # 2: fills of one millisecond in their true order; older readings are read again
AGAIN = 7 * 86400                                          # an account is asked again after a week
FIELDS = ("side", "enter_ms", "leave_ms", "entry", "exit", "size", "adds", "maker", "net_bps", "leverage")


def ask(url, body=None, tries=4):
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=AGENT, data=json.dumps(body).encode() if body else None), timeout=60) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or k == tries - 1:
                raise
            time.sleep(20 * (k + 1))
        except (urllib.error.URLError, TimeoutError):
            if k == tries - 1:
                raise
            time.sleep(10)


def tag(kind, name):
    return kind + hashlib.sha256(name.encode()).hexdigest()[:10]


# ------------------------------------------------------------------ from fills to positions

def chain(fills):
    """(fill, whether it goes on where the one before it ended). Many fills share a millisecond and their numbers are not in order: inside one
    millisecond the next is the one that starts at the position the last one left."""
    start = lambda f: float(f["startPosition"])                                  # noqa: E731
    end = lambda f: start(f) + float(f["sz"]) * (1 if f["side"] == "B" else -1)  # noqa: E731
    at, near, together = None, 1e-6, {}
    for f in fills:
        together.setdefault(f["time"], []).append(f)
    for ms in sorted(together):
        left = sorted(together[ms], key=lambda f: f["tid"])
        while left:
            k = next((k for k, f in enumerate(left) if at is not None and abs(start(f) - at) < near), None)
            goes_on = k is not None
            if k is None:                                                        # something is missing: begin with one that follows no other
                k = next((k for k, f in enumerate(left) if all(g is f or abs(end(g) - start(f)) >= near for g in left)), 0)
            f = left.pop(k)
            at = end(f)
            yield f, goes_on


def positions(fills, coin="BTC"):
    """Closed positions of one account, flat to flat, from its fills. ``net_bps`` of all that was bought (sold) into it, fees included.
    A position with a missing fill is left out: what came in must have gone out."""
    out, now = [], None
    for f, goes_on in chain(f for f in fills if f["coin"] == coin):
        now = now if goes_on else None
        signed = float(f["sz"]) * (1 if f["side"] == "B" else -1)
        before, px, left = float(f["startPosition"]), float(f["px"]), signed
        fee_each = float(f["fee"]) / abs(signed)
        while abs(left) > 1e-9:
            if abs(before) < 1e-9:
                now = {"side": 1 if left > 0 else -1, "enter_ms": f["time"], "in": 0.0, "in_usd": 0.0, "out_usd": 0.0, "fee": 0.0, "adds": 0, "maker": 0.0, "last": None, "orders": 0}
            same = before * left >= 0
            part = left if same else max(-abs(before), min(abs(before), left))
            if now is not None:
                now["fee"] += fee_each * abs(part)
                if same:
                    now["in"] += abs(part)
                    now["in_usd"] += abs(part) * px
                    now["maker"] += 0 if f["crossed"] else abs(part)
                    if f["oid"] != now["last"]:
                        now["orders"] += 1
                        now["last"] = f["oid"]
                else:
                    now["out_usd"] += abs(part) * px
            before, left = before + part, left - part
            if abs(before) < 1e-9 and now is not None and now["in"] > 0:
                entry, leave = now["in_usd"] / now["in"], now["out_usd"] / now["in"]
                out.append([now["side"], now["enter_ms"], f["time"], entry, leave, now["in_usd"], now["orders"] - 1, round(now["maker"] / now["in"], 3),
                            round((now["side"] * (leave / entry - 1) - now["fee"] / now["in_usd"]) * 1e4, 2), None])
                now = None
    return out


def lead_position(p):
    """A closed position as OKX publishes it; None while a part of it is still open or a number is missing."""
    if not all(p.get(k) for k in ("openTime", "closeTime", "openAvgPx", "closeAvgPx", "lever", "margin", "pnlRatio")) or float(p["closeAvgPx"]) <= 0 or float(p["lever"]) <= 0:
        return None
    side = {"long": 1, "short": -1}.get(p["posSide"]) or (1 if float(p["subPos"]) > 0 else -1)
    entry, leave, lever = float(p["openAvgPx"]), float(p["closeAvgPx"]), float(p["lever"])
    return [side, int(p["openTime"]), int(p["closeTime"]), entry, leave, round(float(p["margin"]) * lever, 2), 0, None, round(float(p["pnlRatio"]) / lever * 1e4, 2), lever]


# ------------------------------------------------------------------ who

def lead_traders(get=ask, sleep=time.sleep):
    names = {}
    for sort in ("overview", "pnl", "aum", "win_ratio", "pnl_ratio", "current_copy_trader_pnl"):
        page, pages = 1, 1
        while page <= pages:
            d = (get(f"{OKX}public-lead-traders?instType=SWAP&limit=20&sortType={sort}&page={page}").get("data") or [{}])[0]
            pages = int(d.get("totalPage") or 1)
            for r in d.get("ranks") or []:
                names[r["uniqueCode"]] = {"pnl": float(r["pnl"]), "group": "lead"}
            page += 1
            sleep(.5)
    return names


def accounts(rows):
    """The accounts asked, from the ranking; the same ranking gives the same accounts."""
    able = []
    for r in rows:
        all_ = dict(r["windowPerformances"])["allTime"]
        if float(r["accountValue"]) >= HOLDS and TRADED[0] <= float(all_["vlm"]) <= TRADED[1]:
            able.append((float(all_["pnl"]), r["ethAddress"]))
    able.sort(reverse=True)
    cut, draw = len(able) // 10, lambda part: sorted(part, key=lambda x: hashlib.sha256(x[1].encode()).hexdigest())[:EACH]          # noqa: E731
    return {a: {"pnl": p, "group": g} for g, part in (("top", able[:cut]), ("other", able[cut:])) for p, a in draw(part)}


# ------------------------------------------------------------------ store

def file_of(directory):
    return Path(directory) / "traders" / "positions.json"


def load(directory):
    f = file_of(directory)
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {"traders": {}}


def store(directory, state):
    f = file_of(directory)
    f.parent.mkdir(exist_ok=True)
    part = f.with_suffix(".part")
    part.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    os.replace(part, f)


def merge(old, new):
    """Positions known before and those read now, each once."""
    return sorted({(p[0], p[1], p[2]): p for p in [*old, *new]}.values(), key=lambda p: p[1])


def note(state, key, about, found, now, **more):
    t = state["traders"].setdefault(key, {"first_seen": now, "positions": []})
    t.update(about, asked=now, **more)
    t["positions"] = merge(t["positions"], found)


def okx(directory, state, until, get=ask, sleep=time.sleep, log=print):
    now = int(time.time())
    if now - state.get("okx_ms", 0) / 1000 < 86400:
        return
    who = lead_traders(get, sleep)
    for code, about in who.items():
        if time.time() > until:
            return
        found, after = [], ""
        for _ in range(20):
            rows = get(f"{OKX}public-subpositions-history?instType=SWAP&uniqueCode={code}&limit=100{after}").get("data") or []
            found += [q for q in (lead_position(p) for p in rows if p["instId"] == "BTC-USDT-SWAP") if q]
            sleep(.5)
            if len(rows) < 100:
                break
            after = f"&after={rows[-1]['subPosId']}"
        note(state, tag("O", code), about, found, now)
    state["okx_ms"] = now * 1000
    store(directory, state)
    log("okx:", len(who), "lead traders,", sum(len(t["positions"]) for k, t in state["traders"].items() if k[0] == "O"), "BTC positions", flush=True)


def hyperliquid(directory, state, until, get=ask, sleep=time.sleep, log=print):
    addresses = file_of(directory).with_name("accounts.json")                    # asked accounts stay the same, whoever wins later
    if not addresses.exists():
        addresses.parent.mkdir(exist_ok=True)
        addresses.write_text(json.dumps(accounts(get(BOARD)["leaderboardRows"])), encoding="utf-8")
    done = 0
    who = json.loads(addresses.read_text(encoding="utf-8"))
    for address, about in sorted(who.items(), key=lambda x: tag("H", x[0])):      # both groups in turn, so that an unfinished collection is a fair sample
        key, now = tag("H", address), int(time.time())
        t = state["traders"].get(key, {})
        if t and t.get("reader") != READER and not t.get("machine"):
            t.update(positions=[], asked=0, through=0, reader=READER)            # ``first_seen`` stays
        if now - t.get("asked", 0) < AGAIN or t.get("machine"):
            continue
        if now > until:
            break
        start, fills, machine = t.get("through", 0), [], False
        for _ in range(PAGES):
            rows = get(HL, {"type": "userFillsByTime", "user": address, "startTime": start, "aggregateByTime": True})
            fills += rows
            sleep((20 + len(rows) / 20) / WEIGHT_PER_MINUTE * 60)
            if len(rows) < PAGE:
                break
            if rows[-1]["time"] - rows[0]["time"] < MACHINE_MS:
                machine = True
                break
            start = rows[-1]["time"]
        fills = list({(f["tid"], f["oid"]): f for f in fills}.values())
        found = [] if machine else positions(fills)
        # the next reading begins where a position still open began, so that it is read as a whole
        note(state, key, about, found, now, reader=READER, machine=machine, through=max([p[2] for p in found], default=t.get("through", 0)))
        done += 1
        if done % 20 == 0:
            store(directory, state)
            log("hyperliquid:", done, "accounts asked", flush=True)
    store(directory, state)
    log("hyperliquid:", done, "accounts asked now,", sum(len(t["positions"]) for k, t in state["traders"].items() if k[0] == "H"), "BTC positions in all", flush=True)


def collect(directory, minutes=300):
    state, until = load(directory), time.time() + float(minutes) * 60
    for read in (okx, hyperliquid):
        try:
            read(directory, state, until)
        finally:
            store(directory, state)
    return state


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] != "collect":
        raise SystemExit(__doc__)
    collect(*sys.argv[2:])
