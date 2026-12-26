"""The Russian report of the condition search (aggregates only): ``run_conditions --doc``."""
from __future__ import annotations

import collections
import datetime as dt

from .conditions import PROXY

HEAD = """# Перебор условий входа по всем стратегиям

Сгенерировано `python -m strategy_audit.run_conditions … --doc docs/CONDITION-SEARCH.md`.
Только агрегаты; сделки и признаки остаются на машине, где запускали.

## Что делает

Для каждой стратегии берутся ВСЕ её базовые сделки без фильтров (каждый сигнал — сделка,
исполнение по открытию следующей минуты, реальные комиссии, проскальзывание и фандинг, TP не меньше
1 % net — правила `strategy_audit.engine`) и вектор признаков, известных В МОМЕНТ СИГНАЛА
(`strategy_audit.conditions.Context.at` читает только минуты ДО минуты исполнения):

* объём (z к 7 дням, перцентиль за 7 дней), дельта 1/5/15 мин, CVD 60/240 мин, дивергенция дельты
  с ценой, поглощение (дельта против, цена по сделке), серия минут с перекосом (stacked imbalance);
* число сделок и скорость ленты (сделок в минуту к среднему за сутки, z), средний размер сделки (z),
  доля крупных сделок (нет в минутных агрегатах — «нет данных»);
* OI: изменение за 5/15/60 мин и «OI растёт вместе с движением»; фандинг (платит ли сделка),
  long/short ratio (z за 30 дней, по стороне сделки), базис;
* стакан (если есть `book-minutes`): дисбаланс, уход ликвидности впереди, съеденная/снятая стена,
  стены впереди и позади, спред;
* свечные паттерны закрытого бара (пин-бар, поглощение, внутренний бар, где закрылся бар);
* для уровней: таймфрейм уровня, конфлюэнс со старшими, POC/VA вчерашнего дня, круглое число,
  касания, возраст, расстояние от уровня в ATR; до ближайшего уровня swing 1h / period 1d по ходу;
* расстояние до VWAP дня и 24 ч в σ, перцентиль волатильности за 30 дней, режим (терциль
  волатильности, тренд 7 дней по/против сделки, тренд рынка), расстояние до максимума/минимума
  суток, доходность за 7 дней, сессия, час, день недели, сторона.

Знаковые признаки повёрнуты к сделке: «+» значит «в сторону сделки». Пропуск признака
помечается «нет данных» (или «прокси», если источник не биржа стратегии) и не выполняет ни одно условие.

**Условия** — бины по терцилям и квинтилям, знак, категория. Границы бинов считаются ТОЛЬКО на
обучающей части. **Перебор растёт по шагам**: одиночные условия → пары → тройки (beam search:
в следующий уровень идут лучшие K по обучающей метрике; лимиты глубины и числа условий).
Обучающая метрика — t разности среднего net внутри условия и базы; минимальная поддержка —
N сделок на M разных днях. Тот же перебор вниз ищет, где концентрируются убытки.

## Почему перебор честный

* **Walk-forward.** История до закрытого периода делится на равные куски времени; на каждом шаге
  бины, перебор и выбор делаются по прошлому (сделка обучения должна ЗАКОНЧИТЬСЯ за эмбарго до
  теста — purge + embargo), а выбранное оценивается на следующем куске. В отчёт идёт только это.
* **Закрытый период** (последние 20 % времени или `--holdout-from`) открывается один раз и только
  для финальных победителей; если победителей нет, он не открывается.
* **Множественные проверки.** BH (FDR) по ВСЕМ условиям, оценённым во всех фолдах (непроверенные
  считаются p = 1); DSR с тем же числом попыток; SPA (Hansen) по выбранным — против нуля и против базы.
* **Контроль случайным фильтром:** случайные подмножества тех же тестовых сделок того же размера
  дают нулевое распределение «улучшения».
* **Стабильность** — доля фолдов, в которых обучение выбрало ту же комбинацию.
* «Возможно прибыльная» — только если вне выборки net > 0 после издержек и нижняя граница
  интервала > 0, q ≤ 0.10, стабильность ≥ 0.5, контроль p ≤ 0.05, DSR ≥ 0.95. Лучше базы только
  в выборке — НЕ положительный результат.
* Тесты (`math/tests/backtest/research/test_strategy_audit_conditions.py`): встроенный эффект
  (пробой с высокой дельтой выигрывает) находится вне выборки; на чистом шуме (4 сида) после поправки
  не находится НИЧЕГО; эффект, живущий только в первой половине истории, не выдаётся; признаки не
  меняются при изменении будущего; purge/embargo; бины только по обучению; закрытый период ничего
  не выбирает; возобновление после прерывания.

## Запуск на полной истории (стакан, OI)

```
cd math/scripts
python -m strategy_audit.data export <dir> BTCUSDT          # POSTGRES_DSN, если ещё нет minutes.npz
python -m strategy_audit.books <zip-архив стакана> <dir> 3  # book-minutes/, если ещё нет
python -m strategy_audit.run_book features <dir> 3          # шаблоны стакана (по желанию)
python -m strategy_audit.run_journal export <dir>           # сделки журнала (по желанию)
python -m strategy_audit.run_conditions <dir> --holdout-from 2026-01-01 --min-trades 100 --min-days 30 \\
    --folds 8 --rules <папка запусков rule_replay> --doc ../../docs/CONDITION-SEARCH.md
```

Процесс идёт с nice 10 и ждёт, пока загрузка CPU выше 75 %; прерванный запуск продолжается с
той стратегии, на которой остановился (`<dir>/conditions/<стратегия>.json`). `--only LEVEL_` —
только часть стратегий, `--force` — пересчитать.

"""

CACHE = """Этот прогон — кэш минут Bybit:

```
python -m strategy_audit.bybit_cache <кэш> <mkt> BTCUSDT ETHUSDT SOLUSDT BNBUSDT DOGEUSDT XRPUSDT
python -m strategy_audit.run_conditions <mkt>/BTCUSDT <mkt>/ETHUSDT <mkt>/SOLUSDT <mkt>/BNBUSDT <mkt>/DOGEUSDT \
    <mkt>/XRPUSDT --out <out>/conditions --doc docs/CONDITION-SEARCH.md
```

"""
CACHE_LIMITS = """* Кэш Bybit (этот прогон) — около 8 месяцев 2026 г.; стакана и доли крупных сделок нет, OI и
  long/short — Binance (прокси, известны через 5 мин после метки), фандинг — Binance (прокси),
  базиса нет.
* Короткая история → мало фолдов и широкие интервалы: «не найдено» здесь значит «не доказано на
  этих данных», а не «невозможно».
"""
STORE_LIMITS = """* Стакан есть только с начала его архива; у более ранних сделок признаки стакана пусты и ни одно условие
  по стакану для них не выполняется. Доли крупных сделок в минутных агрегатах нет.
* OI, long/short и базис записаны раз в 5 минут и берутся последними известными к моменту сигнала.
* Один инструмент: перенос на другие не проверялся.
"""
LIMITS = """* Сделки берутся все (`overlap=True`): одновременные сделки одной стратегии и разных символов
  зависимы; интервалы и p-значения считаются по дням (кластеры), но это не устраняет зависимость
  полностью. Если символов несколько, они объединены: эффект одного размывается остальными.
* Признаки выбраны заранее; бины — терцили/квинтили; пороги внутри бинов не подбираются.
* Паттерны из `pattern_events` базы не используются (их нет офлайн); вместо них — свечные паттерны
  закрытого бара, поглощение и серии перекоса по минутам.
* Режимный профиль — описание периода разработки, без поправки на множественность.
* «Признаки победителей» (AUC) говорят о ВЕРОЯТНОСТИ выигрыша, а не о среднем net: при высокой
  волатильности цель +1 % достигается чаще, но и стоп дальше/дороже, поэтому высокий AUC не делает
  условие прибыльным — прибыльность проверяет только перебор вне выборки.
"""


def _fmt(x):
    return "—" if x is None else f"{x:g}" if isinstance(x, (int, float)) else str(x)


def _ci(c):
    return "—" if not c else f"[{_fmt(c[0])}; {_fmt(c[1])}]"


def render(records, markets=(), cfg=None):
    cached = any(PROXY in mk.sources.values() for mk in markets)
    out = [HEAD + (CACHE if cached else "")]
    if markets:
        out.append("## Данные этого прогона\n")
        for mk in markets:
            t = mk.m["t"]
            a, b = (dt.datetime.fromtimestamp(int(x) / 1000, dt.timezone.utc).date() for x in (t[0], t[-1]))
            out.append(f"* {mk.name}: {len(t)} минут, {a} — {b}; источники: " +
                       (", ".join(f"{k} — {v}" for k, v in sorted(mk.sources.items())) or "все — биржа стратегии"))
        out.append("")
    marks = {}
    for r in records.values():
        for k, v in (r.get("features") or {}).items():
            if v["mark"] != "есть":
                marks.setdefault(v["mark"], set()).add(k)
    for mark, names in sorted(marks.items()):
        out.append(f"Признаки «{mark}»: " + ", ".join(sorted(names)) + ".\n")
    if cfg is not None:
        out.append(f"Параметры: фолдов {cfg.folds}, эмбарго {cfg.embargo_ms // 86_400_000} дн., поддержка ≥ {cfg.min_trades} сделок "
                   f"на ≥ {cfg.min_days} днях, beam {cfg.beam}, глубина {cfg.depth}, q ≤ {cfg.q}, стабильность ≥ {cfg.stable}, "
                   f"DSR ≥ {cfg.dsr}, контроль {cfg.runs} случайных фильтров.\n")
    recs = sorted(records.values(), key=lambda r: r["strategy"])
    out.append("## Сводка\n")
    out.append("| стратегия | сделок всего | база вне выборки: сделок, net бп [95 %] | проверено условий | вердикт | лучшая комбинация вне выборки |")
    out.append("|---|---:|---|---:|---|---|")
    for r in recs:
        b = r.get("base_oos") or {}
        best = _best(r)
        cell = "—" if not best else f"{best['key']}: {best['trades']} сд., {best['net_bps']} бп, q={best['q']:.2g}, стаб. {best['stability']}"
        out.append(f"| {r['strategy']} | {r.get('trades', 0)} | {b.get('trades', 0)}: {_fmt(b.get('net_bps'))} {_ci(b.get('net_ci'))} | "
                   f"{r.get('conditions_tested', 0)} | {r.get('verdict')} | {cell} |")
    out.append("")
    out += _across(recs)
    out.append("## По стратегиям\n")
    for r in recs:
        out.append(f"### {r['strategy']}\n")
        out.append("Резюме (г):\n")
        out += [f"* {s}" for s in r.get("summary", [])]
        out.append("\nПодробно:\n")
        if r.get("checks"):
            out.append("* Контроль входа: " + ", ".join(f"{k} = {_fmt(v)}" for k, v in r["checks"].items()))
        if r.get("symbols"):
            out.append("* Символы: " + ", ".join(f"{k} {v}" for k, v in r["symbols"].items()))
        wf = r.get("walk_forward_positive")
        if wf and wf.get("trades"):
            out.append(f"* Процедура целиком (в каждом фолде — первая выбранная комбинация): {wf['trades']} сделок, "
                       f"net {wf['net_bps']} бп {_ci(wf.get('net_ci'))}, lift {wf.get('lift_bps')} бп.")
        neg = [x for x in r.get("negative", []) if x["passes"]][:5]
        if neg:
            out.append("* (а) Убытки концентрируются (исключать): " + "; ".join(
                f"`{x['key']}` — {x['trades']} сд., net {x['net_bps']} бп, lift {x['lift_bps']}, стаб. {x['stability']}" for x in neg))
        else:
            weak = [x for x in r.get("negative", []) if x["trades"] >= 10][:2]
            out.append("* (а) Устойчивых условий убытка после поправки нет" + (
                "; сильнейшие кандидаты: " + "; ".join(f"`{x['key']}` lift {x.get('lift_bps')} бп, q={x['q']:.2g}" for x in weak) if weak else "") + ".")
        pos = [x for x in r.get("positive", []) if x["passes"]][:5]
        if pos:
            ho = r.get("holdout") or {}
            out.append("* (б) Возможно прибыльно: " + "; ".join(
                f"`{x['key']}` — вне выборки {x['trades']} сд., net {x['net_bps']} бп {_ci(x['net_ci'])}, q={x['q']:.2g}, "
                f"стаб. {x['stability']}, DSR {x['dsr']}; закрытый период {ho.get(x['key'], {}).get('trades', 0)} сд., "
                f"net {ho.get(x['key'], {}).get('net_bps')} бп" for x in pos))
        else:
            out.append("* (б) Прибыльной комбинации не найдено (см. сводку: лучшая и почему не проходит).")
        out += _regimes(r)
        prof = [p for p in r.get("profile", []) if p.get("q", 1) <= .1 and p.get("same_sign_halves")][:5]
        if prof:
            out.append("* Признаки победителей против проигравших (dev, AUC, q ≤ 0.1, знак совпал в обеих половинах): " + ", ".join(
                f"{p['feature']} AUC {p['auc']} (медиана {p['median_winners']} против {p['median_losers']})" for p in prof))
        out.append("")
    out.append("## Ограничения\n\n" + (CACHE_LIMITS if cached else STORE_LIMITS) + LIMITS)
    return "\n".join(out) + "\n"


def _best(r):
    from .conditions import best_candidate
    return best_candidate(r)


def _regimes(r):
    out = []
    names = {"regime_vol": "волатильность", "regime_trend_with": "тренд 7 дн.", "session": "сессия", "funding_paid": "фандинг", "side": "сторона"}
    for k, label in names.items():
        x = (r.get("regimes") or {}).get(k)
        if x:
            out.append(f"* (в) {label}: " + ", ".join(f"{a} {v.get('net_bps')} бп/{v.get('trades')} (win {v.get('win_rate')})" for a, v in x.items()))
    return out


def _across(recs):
    """Which features recur among the stable loss conditions and the regimes, over all strategies."""
    neg, pos = collections.Counter(), collections.Counter()
    for r in recs:
        for x in r.get("negative", []):
            if x["passes"]:
                for k in x["key"].split(" & "):
                    neg[k] += 1
        for x in r.get("positive", []):
            if x["passes"]:
                for k in x["key"].split(" & "):
                    pos[k] += 1
    out = ["## Общее по всем стратегиям\n"]
    found = sum(1 for r in recs if any(x["passes"] for x in r.get("positive", [])))
    out.append(f"* Стратегий с возможно прибыльной комбинацией: {found} из {len(recs)}.")
    out.append("* Условия убытка, повторяющиеся в разных стратегиях: " + (
        ", ".join(f"`{k}` ({v})" for k, v in neg.most_common(12)) if neg else "нет") + ".")
    if pos:
        out.append("* Условия в прибыльных комбинациях: " + ", ".join(f"`{k}` ({v})" for k, v in pos.most_common(12)) + ".")
    vol = collections.defaultdict(lambda: [0, 0.0])
    for r in recs:
        for a, v in ((r.get("regimes") or {}).get("regime_vol") or {}).items():
            if v.get("trades"):
                vol[a][0] += v["trades"]
                vol[a][1] += v["trades"] * (v["net_bps"] or 0)
    if vol:
        out.append("* Режим волатильности, все стратегии вместе (dev, среднее net на сделку): " + ", ".join(
            f"{a} {s / n:.1f} бп/{n}" for a, (n, s) in vol.items() if n))
    out.append("")
    return out
