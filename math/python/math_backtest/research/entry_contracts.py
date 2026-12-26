"""What every strategy claims for its entries, as entry-guard contracts.

Each contract was written by reading the strategy's code; ``source`` names the
lines (paths from the repository root). The checks themselves live in
``entry_guard`` and recompute every condition from the market data, never from
the strategy. Where the guard can only test a necessary part of a claim, the
condition's ``claim`` says so. ``policy`` marks the project's rule that a
take-profit nets at least 1 % after costs where the strategy itself does not
claim it.
"""
from __future__ import annotations

from .entry_guard import Condition as C, Contract

SIG = "math/scripts/strategy_audit/signals.py"
ENG = "math/scripts/strategy_audit/engine.py"
LVL = "math/scripts/strategy_audit/levels.py"
RUNL = "math/scripts/strategy_audit/run_levels.py"
SE = "math/python/math_backtest/research/scalp_entries.py"
BOOK = "math/python/math_research_methods/nodes/book.py"
BS = "math/python/math_backtest/research/book_strategies.py"
DB = "math/python/math_backtest/density_bounce.py"
TS = "math/python/math_backtest/tape_scalp.py"
POC = "math/python/math_backtest/poc_reversion.py"
VH = "math/python/math_backtest/volatility_harvest.py"
LG = "math/python/math_backtest/strategies/builtin/legacy_grid.py"
MA = "grid/grid/micro_agents.py"
RT = "math/scripts/strategy_audit/run_templates.py"
RR = "math/python/math_backtest/rule_replay.py"
SMC = "math/python/math_backtest/research/smc_replay.py"

# Costs of the audit engine (engine.Costs) and of the journal strategies.
AUDIT_COSTS = {"taker": .00055, "maker": .0002, "slip_bps": 2.0, "funding_bps_per_8h": 1.0, "min_net": .01}


def _common(tf, *, fill_source=f"{ENG}:5-6", tp_source=f"{ENG}:10-16", overlap_source=f"{ENG}:19-20", costs=AUDIT_COSTS,
            tp_policy=False):
    return (C("signal_known_before_fill", {"tf": tf, "next": True, "max_slip_bps": 0.0}, fill_source,
              "сигнал известен на закрытии бара, заявка исполняется по OPEN следующей минуты, не по цене сигнала"),
            C("tp_net_ge_1pct", dict(costs), tp_source, "тейк-профит даёт ≥ 1 % чистыми после комиссий, проскальзывания и фандинга",
              policy=tp_policy),
            C("no_overlap", {}, overlap_source, "одна позиция за раз на стратегию"))


def scalp_contracts(tf):
    """The four scalp generators on bars of ``tf`` minutes, as ``strategy_audit.run_scalp`` trades them."""
    common = _common(tf)
    return {
        "SWEEP_RECLAIM": Contract(
            f"SWEEP_RECLAIM/{tf}m", "Снятие ликвидности за подтверждённым свингом и возврат: тень за уровнем, закрытие обратно.",
            (C("sweep_then_reclaim", {"tf": tf, "level_source": "swing"}, f"{SIG}:75-108,111-115; {SE}:60-79",
               "бар сигнала проколол подтверждённый (2 бара с каждой стороны) свинг против сделки и закрылся обратно; "
               "свинг не был закрыт насквозь после подтверждения"),
             C("sl_beyond_structure", {"tf": tf, "structure": "bar_extreme"}, f"{SIG}:114,206-211; {SE}:71-73",
               "стоп за экстремумом бара снятия"),
             *common),
            sources=(f"{SIG}:111-115", f"{SE}:60-80")),
        "BREAKOUT_RETEST_VOLUME": Contract(
            f"BREAKOUT_RETEST_VOLUME/{tf}m", "Пробой свинга закрытием (BOS), затем ретест уровня с объёмом ≥ 1,2× в течение 20 баров.",
            (C("level_present", {"tf": tf, "kind": "swing", "ref": "level", "within_pct": 1e-9,
                                  "which": "any", "max_age": 400}, f"{SIG}:75-108,136-143; {SE}:82-88",
               "уровень — подтверждённый свинг, известный до сигнала (цена уровня совпадает с найденным свингом)"),
             C("breakout_close_beyond", {"tf": tf, "level_source": "swing", "wait": 20}, f"{SIG}:92-94,100-102,136-139; {SE}:87-92",
               "свинг впервые закрыт насквозь не раньше чем за 20 баров до ретеста (тренд BOS/CHOCH не проверяется)"),
             C("retest_touch", {"tf": tf, "level_source": "swing", "wait": 20, "tol": .0015}, f"{SIG}:118-133; {SE}:93-95",
               "бар сигнала коснулся уровня (допуск 0,15 %) и закрылся за ним"),
             C("volume_spike", {"tf": tf, "least": 1.2, "n": 19}, f"{SIG}:63-72,130; {SE}:96-97",
               "объём бара ≥ 1,2× среднего 19 предыдущих"),
             C("sl_beyond_structure", {"tf": tf, "structure": "level"}, f"{SIG}:206-211; {SE}:100",
               "стоп за пробитым уровнем"),
             *common),
            sources=(f"{SIG}:118-143", f"{SE}:82-108")),
        "VOL_EXPANSION_CONTINUATION": Contract(
            f"VOL_EXPANSION_CONTINUATION/{tf}m", "Расширение волатильности: ранг ATR ≥ 0,6, объём ≥ 1,35×, тело ≥ 0,5 ATR — вход по ходу бара.",
            (C("volatility_rank", {"tf": tf, "least": .6, "look": 252}, f"{SIG}:48-60,63-72,146-149; {SE}:119",
               "ATR(20) бара в верхних 40 % последних 252 значений"),
             C("volume_spike", {"tf": tf, "least": 1.35, "n": 19}, f"{SIG}:70-72,149; {SE}:119",
               "объём бара ≥ 1,35× среднего 19 предыдущих"),
             C("body_atr", {"tf": tf, "least": .5}, f"{SIG}:148-151; {SE}:120-122",
               "тело бара ≥ 0,5 ATR и направлено по сделке"),
             C("sl_beyond_structure", {"tf": tf, "structure": "bar_extreme"}, f"{SIG}:151,206-211; {SE}:124-125",
               "стоп за экстремумом бара сигнала"),
             *common),
            sources=(f"{SIG}:146-151", f"{SE}:110-132")),
        "POC_RECLAIM": Contract(
            f"POC_RECLAIM/{tf}m", "Возврат через POC прошлого дня закрытием, дельта бара не против сделки.",
            (C("poc_reclaimed", {"tf": tf, "bin_pct": .001, "tol_pct": 1e-9}, f"{SIG}:155-203; {SE}:138-143",
               "закрытие пересекло в сторону сделки POC объёмного профиля именно прошлого дня (минуты, корзины 0,1 %)",
               name="poc_profile_reclaimed"),
             C("delta_sign", {"tf": tf}, f"{SIG}:201-202; {SE}:145-148",
               "дельта бара по сделке (неизвестная дельта генератором не отклоняется → здесь UNKNOWN)"),
             C("sl_beyond_structure", {"tf": tf, "structure": "poc", "bin_pct": .001}, f"{SIG}:203,206-211; {SE}:153-154",
               "стоп за POC прошлого дня"),
             *common),
            sources=(f"{SIG}:155-203", f"{SE}:134-162")),
    }


LEVEL_FAMILIES = {"swing_5m": (5, 5, "swing"), "swing_15m": (15, 15, "swing"), "swing_1h": (60, 60, "swing"),
                  "swing_4h": (240, 240, "swing"), "swing_1d": (1440, 1440, "swing"), "period_1h": (60, 5, "period"),
                  "period_4h": (240, 15, "period"), "period_1d": (1440, 60, "period"), "period_1w": (10080, 240, "period")}
LEVEL_CONFIRMATIONS = {
    "delta_with": C("delta_sign", {"mode": "minutes", "window": 15, "least": .10}, f"{LVL}:258-262,323-324",
                    "дельта 15 минут до входа ≥ +10 % объёма по сделке"),
    "volume_spike": C("volume_spike", {"mode": "minutes", "window": 15, "least": 3}, f"{LVL}:263,325",
                      "объём 15 минут до входа ≥ 3× темпа суток"),
}


def level_contract(strategy, family, confirmations=()):
    """LEVEL_BREAKOUT / LEVEL_FALSE_BREAKOUT / LEVEL_RETEST of ``run_levels`` and LEVEL_BOUNCE of ``run_conditions``
    on one family of levels."""
    own, watch, kind = LEVEL_FAMILIES[family]
    present = C("level_present", {"tf": own, "kind": kind, "ref": "level", "within_pct": 1e-9, "max_age": 2000,
                                  "which": "any"}, f"{LVL}:6,48-60,180-195",
                f"уровень — {'подтверждённый свинг' if kind == 'swing' else 'максимум/минимум завершённого периода'} "
                f"{own}m, известный до сигнала")
    if strategy == "LEVEL_BREAKOUT":
        event = (C("breakout_close_beyond", {"tf": watch, "at_signal": True}, f"{LVL}:8-9,77-109",
                   "бар сигнала — первое закрытие за уровнем (предыдущее закрытие по эту сторону)"),
                 C("sl_beyond_structure", {"tf": watch, "structure": "level"}, f"{RUNL}:33-39", "стоп за уровнем"))
    elif strategy == "LEVEL_FALSE_BREAKOUT":
        event = (C("sweep_then_reclaim", {"tf": watch, "level_source": "trade", "window": 4}, f"{LVL}:11-12,110-123,137-140",
                   "уровень проколот на баре сигнала или за 3 бара до него, бар сигнала закрылся обратно"),
                 C("sl_beyond_structure", {"tf": watch, "structure": "level"}, f"{RUNL}:33-39",
                   "стоп за уровнем и экстремумом прокола"))
    elif strategy == "LEVEL_RETEST":
        event = (C("breakout_close_beyond", {"tf": watch, "level_source": "trade", "wait": 4 + 50}, f"{LVL}:15-16,124-135",
                   "раньше было закрытие за уровнем (удержанный пробой)"),
                 C("retest_touch", {"tf": watch, "level_source": "trade", "tol_atr": .1}, f"{LVL}:15-16,127-132",
                   "бар сигнала вернулся к уровню на 0,1 ATR и закрылся за ним"),
                 C("sl_beyond_structure", {"tf": watch, "structure": "level"}, f"{RUNL}:33-39", "стоп за уровнем"))
    elif strategy == "LEVEL_BOUNCE":
        event = (C("touch_without_pierce", {"tf": watch, "near_atr": .1}, f"{LVL}:14-15,133-140",
                   "бар сигнала подошёл к уровню на 0,1 ATR и не проколол его"),
                 C("sl_beyond_structure", {"tf": watch, "structure": "level"}, f"{RUNL}:33-39", "стоп за уровнем"))
    else:
        raise ValueError(strategy)
    extra = tuple(LEVEL_CONFIRMATIONS[c] for c in confirmations)
    name = f"{strategy}/{family}/{'+'.join(confirmations) or 'none'}"
    return Contract(name, f"{strategy} на уровнях {family} (бары наблюдения {watch}m)",
                    (present, *event, *extra, *_common(watch)),
                    sources=(f"{RUNL}:24-30,130-153", f"{LVL}:1-25"))


def micro_contract(token, tf):
    """A token of the bar micro agents as ``run_templates`` trades it (one-bar hold, no target, a 90 % stop)."""
    agents = 2 if token.startswith("MICRO") else 1
    field = {"DELTA": ("delta_ratio",), "VOLUME": ("volume",), "MICRO": ("delta_ratio", "volume")}[token.split("_")[0]]
    return Contract(
        f"micro:{token}/{tf}m", "Микроагенты: робастный z (медиана/MAD последних 600 баров) ≥ 3; MICRO_* — два агента сразу. Статистика событий, не стратегия.",
        (C("robust_z", {"tf": tf, "fields": field, "agents": agents, "z": 3.0, "window": 600, "warm": 30},
           f"{MA}:19-49,63-67,92-110; {RT}:135-153",
           "возбуждение агента |z| ≥ 3 с направлением сделки (рефрактерность не проверяется — проверяется необходимое условие)"),
         C("signal_known_before_fill", {"tf": tf, "next": True, "max_slip_bps": 0.0}, f"{RT}:127-131; {ENG}:5-6",
           "вход по OPEN минуты после закрытия бара"),
         C("tp_net_ge_1pct", dict(AUDIT_COSTS), f"{RT}:127-131", "у статистики событий нет тейк-профита: удержание один бар",
           policy=True),
         C("no_overlap", {}, f"{ENG}:19-20", "одна позиция за раз")),
        sources=(f"{MA}:19-110", f"{RT}:127-153"))


POC_REVERSION = Contract(
    "poc_reversion 2.0", "Возврат к POC закрытой минуты: цель — ближайший нетронутый POC, дающий ≥ 1 % чистыми.",
    (C("signal_known_before_fill", {"next": True, "max_slip_bps": 2.0}, f"{POC}:132-138,62",
       "решение по закрытию прошлой минуты, вход по OPEN этой минуты + 2 bp"),
     C("poc_level_untouched", {"life_minutes": 7 * 1440}, f"{POC}:14,20-51,133,144-145",
       "цель — POC минуты, сформированной до входа, моложе 7 дней, к которому цена не возвращалась (и не перепрыгивала гэпом)"),
     C("tp_net_ge_1pct", {"taker": .00055, "maker": .0002, "slip_bps": 2.0, "funding_bps_per_8h": 1.0, "min_net": .01,
                          "hold_minutes": 30}, f"{POC}:45-51", "цель не ближе target_price (≥ 1 % чистыми)"),
     C("no_overlap", {}, f"{POC}:134-138", "одна позиция на вариант")),
    sources=(f"{POC}:57-75", f"{POC}:96-146"))

POC_REVERSION_FLOW = C("delta_sign", {"mode": "minutes", "window": 1, "least": .15}, f"{POC}:60-61,146",
                       "FLOW: дельта прошлой минуты / объём ≥ 0,15 по сделке")


# Variants of one journal strategy with other conditions: {strategy: (start of the variant's name, part, conditions it does not claim)}
JOURNAL_PARTS = {
    "volatility_harvest": (("GRID_", "GRID", ("limit_away",)), ("SPIKE_", "SPIKE", ())),
    # CONTROL_* puts the same order on the side WITHOUT a density, on purpose
    "density_bounce": (("CONTROL_", "CONTROL", ("wall_present",)), ("", "WALL", ())),
}


def journal_contracts():
    """Strategies of the trade journal (their trades come from Grid's ``strategy_journal_trades``)."""
    limit = C("signal_known_before_fill", {"next": False, "fill": "limit"}, "", "лимитная заявка исполнена в диапазоне минуты входа")
    out = {
        "legacy_grid": Contract(
            "legacy_grid 1.0", "Уровни HIGH/LOW завершённых периодов; вход лимитом на 0,5 % до уровня, TP 1,5 %, SL 1 %.",
            (C("level_present", {"kind": "claimed_period", "ref": "level", "within_pct": 1e-9}, f"{LG}:77-88; {LG}:112-125",
               "уровень — максимум (HIGH) или минимум (LOW) периода своего таймфрейма, завершённого до входа"),
             C(limit.check, limit.params, f"{LG}:165-186", "вход по триггеру внутри минуты или по OPEN, если открылась за ним"),
             C("tp_net_ge_1pct", {"taker": .00055, "maker": .00055, "slip_bps": 2.0, "funding_bps_per_8h": 1.0, "min_net": .01},
               f"{LG}:5-10,123-124", "TP 1,5 % от входа минус taker ×2 (стратегия сама 1 % не заявляет)", policy=True),
             C("no_overlap", {}, f"{LG}:113,126", "одна позиция на уровень (группа — уровень)")),
            sources=(f"{LG}:1-40", f"{LG}:112-190"), data="journal"),
        "density_bounce": Contract(
            "density_bounce 2.0", "Плотность ≥ 500 тыс. USD в 5 bp от лучшей цены, стоит ≥ 5/60 с; лимит на тик перед ней.",
            (C("wall_present", {"which": "back", "min_usd": 500_000.0, "within_pct": .0005, "ref": "level", "approximate": True},
               f"{DB}:51-52,201-234", "стена на стороне входа ≥ 500 тыс. USD у уровня входа (строка стакана минутой раньше — приближение)"),
             C(limit.check, {**limit.params, "approximate": True}, f"{DB}:237-246",
               "лимит исполнен, когда противоположная лучшая цена стакана дошла до него (минута видит только сделки; точно — guard_book)"),
             C("sl_beyond_structure", {"structure": "level"}, f"{DB}:229-231", "стоп в 5 bp за плотностью"),
             C("tp_net_ge_1pct", {"taker": .0002, "maker": .0002, "slip_bps": 0.0, "funding_bps_per_8h": 0.0, "min_net": .01},
               f"{DB}:17-18,232-233", "TP100/150/200 bp чистыми после двух maker-комиссий"),
             C("no_overlap", {}, f"{DB}:214-215", "одна заявка на вариант (strict)")),
            sources=(f"{DB}:1-30", f"{DB}:201-235"), data="book"),
        "book_tape_scalp": Contract(
            "book_tape_scalp 2.0", "Пробой/отскок/ретест структурного уровня, лента ≥ 20 % дисбаланса, стакан ≥ 10 % в ту же сторону.",
            (C("level_present", {"kind": "claimed_period", "ref": "level", "within_pct": 1e-9}, f"{TS}:158-162",
               "уровень известен до сигнала (доступен с level_start)"),
             C("delta_sign", {"mode": "minutes", "window": 1, "least": .2, "approximate": True}, f"{TS}:82-87,201",
               "дельта минуты до входа ≥ 20 % по сделке (стратегия смотрит 5 с ленты: минута может подтвердить, но не опровергнуть)"),
             C("wall_present", {"which": "back", "min_usd": 0.0, "approximate": True}, f"{TS}:203-210", "стакан ≥ 10 % в сторону сделки (нужны строки стакана)"),
             C("signal_known_before_fill", {"next": False, "fill": "limit", "max_slip_bps": 7.0}, f"{TS}:134-141",
               "вход через 100 мс по лучшей цене + 2 bp (внутри минуты; 5 bp — допустимый спред)"),
             C("tp_net_ge_1pct", {"taker": .00055, "maker": .0002, "slip_bps": 2.0, "funding_bps_per_8h": 1.0, "min_net": .01,
                                  "hold_minutes": 30}, f"{TS}:31-34,212-214", "цель — уровень, дающий ≥ 1 % чистыми"),
             C("sl_beyond_structure", {"structure": "level"}, f"{TS}:148", "стоп за уровнем; стратегия ставит его на 0,5 % от входа",
               policy=True),
             C("no_overlap", {}, f"{TS}:201", "одна позиция на вариант")),
            sources=(f"{TS}:152-216",), data="book",
            notes="Стоп стратегии — фиксированные 0,5 % от входа; место за структурой она не заявляет."),
        "volatility_harvest": Contract(
            "volatility_harvest 2.0", "SPIKE: лимит на k·σ от прошлого закрытия, цель — возврат половины/всего хода; GRID: сетка вокруг якоря.",
            (C(limit.check, limit.params, f"{VH}:207-216", "лимит исполнен внутри минуты"),
             C("limit_away", {"min_pct": .002}, f"{VH}:37,203-209", "SPIKE: лимит ≥ 2·MIN_STEP = 0,2 % от прошлого закрытия"),
             C("tp_net_ge_1pct", {"taker": .0002, "maker": .0002, "slip_bps": 2.0, "funding_bps_per_8h": 1.0, "min_net": .01,
                                  "hold_minutes": 60}, f"{VH}:87-90,110-122,214", "цель не ближе least_target (≥ 1 % чистыми)"),
             C("no_overlap", {}, f"{VH}:208", "одна позиция на сторону (SPIKE) или на линию сетки (GRID)")),
            sources=(f"{VH}:1-25", f"{VH}:93-217"), data="journal",
            notes="limit_away относится только к SPIKE_* (см. JOURNAL_PARTS)."),
        "poc_reversion": POC_REVERSION,
    }
    return out


def book_template_contracts(tf=5, liquidity="wall"):
    """The five templates of ``research.book_strategies`` (signals of ``nodes/book.py``). Their level set is wider
    than the guard's swings, so a level the guard does not find is unknown, not a violation."""
    band = liquidity == "band"
    near = lambda atr, src, claim: C("level_present", {"tf": tf, "kind": "swing", "ref": "entry", "within_atr": atr,  # noqa: E731
                                                       "which": "any", "approximate": True}, src, claim)
    common = _common(tf, tp_source=f"{BS}:8-13,42-53,84", tp_policy=False)
    behind_wall = C("sl_beyond_structure", {"structure": "wall"}, f"{BOOK}:165-177; {BS}:86-94", "стоп за стеной")
    lost = lambda which, src, claim: C("band_change", {"tf": tf, "which": which, "most": .5}, src, claim)  # noqa: E731
    make = lambda name, text, *conds: Contract(f"book.{name}/{tf}m/{liquidity}", text, (*conds, *common), data="book")  # noqa: E731
    out = {
        "breakout_eaten": make(
            "breakout_eaten", "Пробой уровня закрытием после того, как агрессоры съели встречную ликвидность.",
            near(1.5, f"{BOOK}:213-217", "уровень в 1 ATR от прошлого закрытия"),
            C("delta_sign", {"tf": tf}, f"{BOOK}:218-219", "покупки > продаж для лонга"),
            lost("front", f"{BOOK}:220-225", "встречный объём в 20 bp упал ≥ чем вдвое за бар") if band else
            C("wall_eaten", {"tf": tf, "drop": .5}, f"{BOOK}:226-231", "встречная стена потеряла ≥ 50 % и цена до неё дошла")),
        "false_breakout": make(
            "false_breakout", "Возврат за уровень после того, как ликвидность, нёсшую пробой, сняли.",
            near(1.5, f"{BOOK}:247-255", "уровень в 1 ATR"),
            lost("front", f"{BOOK}:256-262", "объём, нёсший пробой, упал ≥ чем вдвое за бар") if band else
            C("wall_pulled", {"tf": tf, "drop": .5}, f"{BOOK}:263-264", "стена потеряла ≥ 50 % без касания ценой")),
        "absorption": make(
            "absorption", "Крупная дельта агрессора в стоящую ликвидность при неизменной цене.",
            C("absorbed_delta", {"tf": tf}, f"{BOOK}:267-283", "дельта против сделки ≥ 2× средней за 20 баров, тело ≤ 0,3 ATR"),
            *((C("band_change", {"tf": tf, "which": "back", "least": .8}, f"{BOOK}:284-289", "объём на стороне сделки держится (≥ 80 %)"),) if band else
              (C("wall_present", {"which": "back", "min_left": .8}, f"{BOOK}:290-298", "стена держится (≥ 80 % осталось)"), behind_wall))),
        "level_imbalance_filter": make(
            "level_imbalance_filter", "Касание уровня, отфильтрованное дисбалансом стакана у уровня.",
            near(.5, f"{BOOK}:149-162; {BS}:95-104", "закрытие в 0,5 ATR от уровня"),
            C("book_imbalance", {"band": 20}, f"{BOOK}:149-162; math/scripts/strategy_audit/run_book.py:130-138",
              "стакан в 20 bp наклонён в сторону сделки")),
    }
    if not band:
        out["density_bounce_level"] = make(
            "density_bounce_level", "Стена на уровне (конфлюэнция), ретест зоны и закрытие за ней.",
            C("wall_present", {"which": "back", "min_left": .5}, f"{BOOK}:180-191", "стена на стороне сделки, осталось ≥ 50 %"),
            near(1.5, f"{BOOK}:192-194", "уровень в 0,5 ATR от стены"), behind_wall)
    return out


def rule_contract(rule, name="rule"):
    """A ``rule_replay`` rule: its own ``when`` evaluated again, the next-minute fill and the TP floor."""
    if rule.get("kind") == "smc":
        tf = int(SMC_FRAMES[rule["smc"].get("entry", "5m")])
        conds = (C("zone_retest", {"tf": tf}, f"{SMC}:86-90,205-212", "первый ретест зоны, закрытие за серединой по сделке"),
                 C("sl_beyond_structure", {"structure": "level"}, f"{SMC}:229-233",
                   "стоп за границей блока/свипа (уровень = граница зоны)"))
    else:
        tech = rule.get("technical")
        tech = tech and {"minutes": SMC_FRAMES[tech["timeframe"]], "fast": tech["fast"], "slow": tech["slow"]}
        conds = (C("field_rule", {"when": rule["when"], "level": rule.get("level"), "technical": tech}, f"{RR}:161-167,383-393",
                   "условие when правила выполняется на минуте сигнала (поля стакана — UNKNOWN)"),)
    floor = {"taker": .00055, "maker": .0002, "slip_bps": 0.0, "funding_bps_per_8h": 1.0, "min_net": .01,
             "hold_minutes": rule.get("max_holding_minutes", 1440)}
    return Contract(f"rule:{name}", "Правило rule_replay", (
        *conds,
        C("signal_known_before_fill", {"next": True, "max_slip_bps": 3.0}, f"{RR}:311-313,393", "вход по OPEN следующей минуты + 3 bp"),
        C("tp_net_ge_1pct", floor, f"{RR}:313-325", "TP не ближе min_take_profit_price"),
        C("no_overlap", {}, f"{RR}:311,383", "одна позиция")), sources=(f"{RR}:258-405",))


SMC_FRAMES = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240, "6h": 360, "12h": 720,
              "1d": 1440, "1w": 10080}


def all_contracts():
    """Every contract under a stable name (scalp at 15 m, levels on 1 h swings, micro at 1 h, books at 5 m)."""
    out = {}
    for name, c in scalp_contracts(15).items():
        out[name] = c
    for s in ("LEVEL_BREAKOUT", "LEVEL_FALSE_BREAKOUT", "LEVEL_RETEST", "LEVEL_BOUNCE"):
        out[s] = level_contract(s, "swing_1h")
    for token in ("MICRO_UP", "MICRO_DOWN", "DELTA_UP", "DELTA_DOWN", "VOLUME_UP", "VOLUME_DOWN"):
        out[f"micro:{token}"] = micro_contract(token, 60)
    out.update(journal_contracts())
    for name, c in book_template_contracts().items():
        out[f"book.{name}"] = c
    return out
