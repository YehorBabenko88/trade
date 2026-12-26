"""Tables of docs/LS5-STRATEGY-AUDIT.md from the audit's result files.

    python -m strategy_audit.report <directory> <markdown file>

Replaces what stands between ``<!-- name -->`` and ``<!-- /name -->``; the text
around the tables is written by hand. Only aggregates leave the directory.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path


def number(x, digits=1):
    return "—" if x is None or x != x else f"{x:+.{digits}f}".replace("-", "−").replace(".", ",")


def span(ci):
    return "—" if not ci or ci[0] is None or ci[0] != ci[0] else f"[{number(ci[0])}; {number(ci[1])}]"


def whole(n):
    return f"{n:,}".replace(",", " ") if n is not None else "—"


def share(x):
    return "—" if x is None else f"{100 * x:.0f} %"


def table(head, rows):
    return "\n".join(["| " + " | ".join(head) + " |", "|" + "---|" * len(head)] + ["| " + " | ".join(map(str, r)) + " |" for r in rows])


def as_built(w):
    """Verdict of the fixed parameters alone."""
    lo, hi = w.get("net_ci") or (None, None)
    if w.get("trades", 0) < 100 or lo is None:
        return "мало данных"
    return "убыточна" if hi < 0 else "в плюсе без поправки на перебор" if lo > 0 else "не доказано"


def verdicts(records):
    rows = []
    for r in records:
        w, f, h = r["whole_history"], r.get("walk_forward") or {}, r.get("holdout") or {}
        rows.append((f"`{r['strategy']}`", whole(w.get("trades")), number(w.get("gross_bps")), number(w.get("net_bps")), span(w.get("net_ci")), as_built(w),
                     number((r.get("random_control") or {}).get("net_bps")),
                     f"{whole(f['trades'])}: {number(f.get('net_bps'))} {span(f.get('net_ci'))}" if f.get("trades") else "—",
                     f"{whole(h['trades'])}: {number(h.get('net_bps'))}" if h.get("trades") else "—", r["verdict"]))
    return table(("Стратегия", "Сделок", "До издержек", "После", "95 %", "Основной вариант", "Случайные входы", "Выбор по прошлому, 2022–2025", "2026", "Итог"), rows)


def exits(records):
    rows = []
    for r in records:
        w = r["whole_history"]
        e = w.get("exits") or {}
        rows.append((f"`{r['strategy']}`", share(e.get("TP")), share(e.get("SL")), share(e.get("TIMEOUT")), number(w.get("tp_min_net_pct"), 2),
                     whole(int(w["hold_minutes_median"])) if w.get("hold_minutes_median") is not None else "—",
                     ", ".join(r["exit_reasons"]) if r.get("exit_reasons") else "—"))
    return table(("Стратегия", "TP", "SL", "По времени и прочее", "Худший TP, % чистыми", "Минут в сделке (медиана)", "Причины во всех вариантах"), rows)


def split(records, key, columns):
    rows = [(f"`{r['strategy']}`", *(number((r["whole_history"].get(key, {}).get(c) or {}).get("net_bps")) for c in columns)) for r in records]
    return table(("Стратегия", *columns), rows)


def hold(records):
    """Buying and holding over the two test periods; every strategy with a walk-forward from the first one has the same."""
    r = max((r for r in records if (r.get("walk_forward") or {}).get("buy_and_hold") and (r.get("holdout") or {}).get("buy_and_hold")),
            key=lambda r: len(r["walk_forward"]["folds"]), default=None)
    if r is None:
        return "—"
    f = r["walk_forward"]
    return table(("Период", "Цена, %", "Уплаченный funding, %", "Итог после издержек, %"),
                 [(name, *(number(100 * b[k]) for k in ("price_return", "funding", "net_return")))
                  for name, b in ((f"с {f['folds'][0]['from']} до 2026", f["buy_and_hold"]), ("2026", r["holdout"]["buy_and_hold"]))])


def level_table(rows, event):
    rows = [r for r in rows if r["event"] == event and not r["with"]]
    return table(("Уровень", "Событий", "До издержек", "После", "95 %", "+1 % раньше стопа", "Случайный вход", "Закрепился", "MFE / MAE, %", "Минут до +1 %"),
                 [(f"`{r['level']}`", whole(r["events"]), number(r["gross_bps"]), number(r["net_bps"]), span(r["net_ci"]), share(r["plus1_before_stop"]),
                   share(r["random_plus1"]), share(r.get("held")), f"{r['mfe_pct'][1]:.2f} / {r['mae_pct'][1]:.2f}".replace("-", "−").replace(".", ","),
                   whole(r["minutes_to_plus1"][1]) if r["minutes_to_plus1"] else "—") for r in rows])


def best_levels(rows, n=15):
    top = sorted((r for r in rows if r["with"]), key=lambda r: -r["net_ci"][0])[:n]
    return table(("Уровень", "Событие", "Подтверждение", "Событий", "До издержек", "После", "95 %", "+1 % раньше стопа", "q (FDR)", "2026 после издержек"),
                 [(f"`{r['level']}`", r["event"], f"`{r['with']}`", whole(r["events"]), number(r["gross_bps"]), number(r["net_bps"]), span(r["net_ci"]),
                   share(r["plus1_before_stop"]), f"{r['q_net_above_0']:.2f}".replace(".", ","),
                   f"{number(r['sealed']['net_bps'])} ({r['sealed']['events']})" if r.get("sealed") else "—") for r in top])


def confirmations(rows):
    """Median change of the +1 % share by each single confirmation over all levels, per event."""
    base = {(r["level"], r["event"]): r for r in rows if not r["with"]}
    found = {}
    for r in rows:
        if r["with"] and "+" not in r["with"] and (r["level"], r["event"]) in base:
            b = base[r["level"], r["event"]]
            found.setdefault(r["with"], {}).setdefault(r["event"], []).append(
                (r["plus1_before_stop"] - b["plus1_before_stop"], r["gross_bps"] - b["gross_bps"], r["q_plus1_differs"] <= .05))
    kinds = ("BREAK", "FALSE", "BOUNCE", "RETEST")

    def cell(x):
        if not x:
            return "—"
        middle = sorted(v[0] for v in x)[len(x) // 2]
        return f"{number(100 * middle)} п.п. ({sum(v[2] for v in x)}/{len(x)})"
    return table(("Подтверждение", *kinds), [(f"`{k}`", *(cell(v.get(e)) for e in kinds)) for k, v in sorted(found.items())])


def features(cat, n=30):
    rows = [r for r in cat["features"] if r.get("q_ic", 1) <= .05][:n]
    return table(("Признак", "ТФ", "IC", "t", "Лет с тем же знаком", "IC 2026", "Взаимная информация, мбит", "Разрыв лучшей и худшей групп, б.п."),
                 [(f"`{r['feature']}`", r["timeframe"], number(r["ic"], 3), number(r["ic_t"]), share(r["same_sign_years"]), number(r.get("sealed_ic"), 3),
                   number(r["mi_mbits"]), number(r.get("best_bin_gap_bps"))) for r in rows])


def bins(cat, n=20):
    rows = sorted((b for b in cat["bins"] if b["q_mean"] <= .05), key=lambda b: -abs(b["mean_bps"] - b["all_bps"]))[:n]
    return table(("Признак", "ТФ", "Группа", "Баров", "Доходность бара, б.п.", "95 %", "Все бары", "+1 % лонг / все", "+1 % шорт / все", "2026"),
                 [(f"`{b['feature']}`", b["timeframe"], b["bin"], whole(b["n"]), number(b["mean_bps"]), span(b["mean_ci"]), number(b["all_bps"]),
                   *(f"{share(b[f'plus1_{s}'][0])} / {share(b[f'all_plus1_{s}'])}" for s in ("long", "short")), number(b.get("sealed_mean_bps"))) for b in rows])


def main(directory, document):
    def read(name):
        f = Path(directory) / name
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else []
    groups = {"journal": read("audit-journal.json"), "scalp": read("audit-scalp.json"), "book": read("audit-book.json"),
              "templates": read("audit-templates.json"), "levels": read("audit-levels.json"), "new": read("audit-new.json"), "lag": read("audit-new-lag60.json")}
    out = {f"verdicts-{k}": verdicts(v) for k, v in groups.items() if v}
    every = [r for k in ("journal", "scalp", "book", "levels", "new") for r in groups[k]]
    out["hold"] = hold(every)
    out["exits"] = exits(every)
    out["years"] = split(every, "years", [str(y) for y in range(2020, 2027)])
    out["regimes"] = split(every, "regimes", ["vol_low", "vol_mid", "vol_high", "trend_down", "flat", "trend_up"])
    events, cat = read("level-events.json"), read("catalogue.json")
    if events:
        out.update({f"level-{k.lower()}": level_table(events, k) for k in ("BREAK", "FALSE", "BOUNCE", "RETEST")},
                   **{"level-best": best_levels(events), "level-confirmations": confirmations(events)})
    if cat:
        out.update(features=features(cat), bins=bins(cat))
    path = Path(document)
    text = path.read_text(encoding="utf-8")
    for name, body in out.items():
        text, n = re.subn(rf"(<!-- {name} -->\n).*?(<!-- /{name} -->)", lambda k: k[1] + body + "\n" + k[2], text, flags=re.S)
        print(name, "written" if n else "NOT IN THE DOCUMENT")
    path.write_text(text, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
