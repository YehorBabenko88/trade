"""Tables (Markdown) and pictures of the ``run_sphere`` results.

    python -m strategy_audit.sphere_report <results dir> <tables.md> [<pictures dir>]

Pictures need matplotlib (optional); the tables do not.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


def _load(d, part):
    f = Path(d) / f"sphere-{part}.json"
    return json.loads(f.read_text(encoding="utf-8"))["result"] if f.exists() else None


def _n(x, nd=2):
    return "—" if x is None else (f"{x:.{nd}f}" if isinstance(x, (int, float)) else str(x))


def _ci(c, nd=2):
    if not c or c[0] is None or c[1] is None:
        return "—"
    return f"[{c[0]:.{nd}f}; {c[1]:.{nd}f}]"


def tables(d):
    out = []
    h = _load(d, "hypotheses")
    if h:
        out.append("| Гипотеза | Семейство | Вариантов | Вне выборки: сделок | Чистыми, бп | 95 % | DSR | MDE, бп | SPA p | PBO | Случайные входы, бп | Отложенный: сделок, бп | Итог |")
        out.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
        for r in h:
            w, ho = r.get("walk_forward") or {}, r.get("holdout") or {}
            if r.get("refused"):
                out.append(f"| `{r['id']}` | {r['family']} | — | — | — | — | — | — | — | — | — | — | {r['verdict']}: {', '.join(r['refused'])} |")
                continue
            out.append(f"| `{r['id']}` | {r['family']} | {r.get('variants')} | {w.get('trades', 0)} | {_n(w.get('net_bps'), 1)} | {_ci(w.get('net_ci'), 1)} | "
                       f"{_n(w.get('dsr'), 3)} | {_n(w.get('mde_bps'), 1)} | {_n(r.get('spa_p'), 3)} | {_n(r.get('pbo'), 2)} | "
                       f"{_n(w.get('random_control_net_bps'), 1)} | {ho.get('trades', 0)}, {_n(ho.get('net_bps'), 1)} | {r['verdict']} |")
        out.append("")
    f = _load(d, "forecast")
    if f:
        out.append("| Сдвиг / K | Событий | MSE ноль | наивный | P-зеркало | **M-зеркало** | аналоги | аналоги+M | DM: M против наивного (p) | DM: M против нуля (p) | DM: аналоги+M против аналогов (p) | Знак: M / наивный |")
        out.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
        for k, v in f["horizons"].items():
            mse, dm, sh = v["mse"], v["diebold_mariano"], v["sign_hit"]
            out.append(f"| {k} | {v['events']} | {_n(mse['zero'])} | {_n(mse['naive'])} | {_n(mse['p_mirror'])} | {_n(mse['m_mirror'])} | {_n(mse['an_plain'])} | "
                       f"{_n(mse['an_aug'])} | {_n(dm['m_mirror_vs_naive']['dm'])} ({_n(dm['m_mirror_vs_naive']['p'], 3)}) | "
                       f"{_n(dm['m_mirror_vs_zero']['dm'])} ({_n(dm['m_mirror_vs_zero']['p'], 3)}) | {_n(dm['an_aug_vs_an_plain']['dm'])} ({_n(dm['an_aug_vs_an_plain']['p'], 3)}) | "
                       f"{_n(sh['m_mirror'], 3)} / {_n(sh['naive'], 3)} |")
        out.append("")
        out.append("| Символ | Взрывов | вверх | вниз | n_eff (240 мин) |")
        out.append("|---|---|---|---|---|")
        for s, e in f["events"].items():
            out.append(f"| {s} | {e['explosions']} | {e['up']} | {e['down']} | {e['n_eff_240']} |")
        out.append("")
    s = _load(d, "symmetry")
    if s:
        out.append("| Символ | Статистика | Симметрия | Эффект | 95 % | p | q (BY) | Атаки | Итог |")
        out.append("|---|---|---|---|---|---|---|---|---|")
        for r in s:
            if r["q_by"] < .05 or r["kind"] != "moment":
                att = "; ".join(f"{k}: {'да' if v.get('passed') else ('—' if v.get('passed') is None else 'нет')}" for k, v in (r.get("attacks") or {}).items())
                out.append(f"| {r['symbol']} | `{r['key']}` | {r['symmetry']} | {_n(r['effect'], 4)} | {_ci(r['ci'], 4)} | {_n(r['p'], 4)} | {_n(r['q_by'], 3)} | {att or '—'} | {r['verdict']} |")
        out.append("")
    rv = _load(d, "reverse")
    if rv:
        labels = ["вперёд", "T (время назад, знак тот же)", "M (график назад)"]
        out.append("| Стратегия | " + " | ".join(f"{x}: сделок, бп, 95 %" for x in labels) + " |")
        out.append("|---|---|---|---|")
        for name, by in rv.items():
            cells = [f"{by[l]['trades']}, {_n(by[l]['net_bps'], 1)}, {_ci(by[l]['net_ci'], 1)}" if l in by else "—" for l in labels]
            out.append(f"| `{name}` | " + " | ".join(cells) + " |")
        out.append("")
    p = _load(d, "pi")
    if p:
        sig = [r for r in p if r["q_by"] < .05]
        out.append(f"Проверок π: {len(p)}; значимых после BY: {len(sig)}; из них устойчивых: {sum(r['verdict'].startswith('устойчив') for r in sig)}.")
        out.append("")
        out.append("| Символ | ℓ | N | Нуль | Статистика | Данные | Нуль | Разность | 95 % | q (BY) | Итог |")
        out.append("|---|---|---|---|---|---|---|---|---|---|---|")
        for r in sorted(sig, key=lambda r: r["q_by"])[:40]:
            out.append(f"| {r['symbol']} | {r['length']} | {r['N']} | {r['null']} | {r['stat']} | {_n(r['real'], 4)} | {_n(r['null_mean'], 4)} | {_n(r['diff'], 4)} | {_ci(r['ci'], 4)} | {_n(r['q_by'], 4)} | {r['verdict']} |")
        out.append("")
    return "\n".join(out)


def pictures(d, folder):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return []
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    made = []
    f = _load(d, "forecast")
    if f:
        for key in [k for k in f if k.startswith("picture_gap")]:
            pic = f[key]
            fig, axes = plt.subplots(1, 2, figsize=(12, 4.5), sharey=True)
            for ax, (a, b, title) in zip(axes, (("after_up", "m_of_before_down", "после взрыва вверх и M(до взрыва вниз)"),
                                                ("after_down", "m_of_before_up", "после взрыва вниз и M(до взрыва вверх)"))):
                for name, color in ((a, "#1f77b4"), (b, "#d62728")):
                    v = pic[name]
                    if not v["n"]:
                        continue
                    h = list(range(1, len(v["mean"]) + 1))
                    ax.plot(h, v["mean"], color=color, label=f"{name} (n={v['n']})")
                    ax.fill_between(h, v["lo"], v["hi"], color=color, alpha=.2)
                ax.axhline(0, color="#888", lw=.8)
                ax.set_title(title)
                ax.set_xlabel("минут после взрыва")
                ax.legend(fontsize=8)
            axes[0].set_ylabel("путь, в минутных σ")
            fig.suptitle(f"Зеркало M: средний путь и 95 % ({key.replace('picture_', '')})")
            fig.tight_layout()
            out = folder / f"mirror_paths_{key.replace('picture_', '')}.png"
            fig.savefig(out, dpi=110)
            plt.close(fig)
            made.append(str(out))
    g = _load(d, "gravity")
    if g:
        for K, rec in g.items():
            fig, axes = plt.subplots(1, 2, figsize=(12, 4.5))
            for ax, (kname, r) in zip(axes, [(k, v) for k, v in rec.items() if isinstance(v, dict) and "bins" in v]):
                for t3, color in ((0, "#9ecae1"), (1, "#4292c6"), (2, "#08306b")):
                    b = [x for x in r["bins"] if x["mass_tercile"] == t3]
                    if not b:
                        continue
                    xs = [x["mean_r"] for x in b]
                    ax.errorbar(xs, [x["excess"] for x in b], yerr=[[x["excess"] - (x["excess_ci"][0] or x["excess"]) for x in b],
                                                                       [(x["excess_ci"][1] or x["excess"]) - x["excess"] for x in b]],
                                fmt="o-", color=color, label=f"терциль массы {t3}")
                ax.axhline(0, color="#888", lw=.8)
                ax.set_title(f"{kname}, K={K[1:]}: P(касание) − P(плацебо)")
                ax.set_xlabel("r̃ (σ√K)")
                ax.legend(fontsize=8)
            fig.tight_layout()
            out = folder / f"gravity_{K}.png"
            fig.savefig(out, dpi=110)
            plt.close(fig)
            made.append(str(out))
    return made


def main(argv):
    d, md = argv[0], argv[1]
    Path(md).write_text(tables(d), encoding="utf-8")
    if len(argv) > 2:
        print("\n".join(pictures(d, argv[2])))


if __name__ == "__main__":
    main(sys.argv[1:])
