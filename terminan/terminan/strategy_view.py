"""«Стратегии на графике»: simulated and paper trades of every source, one shape.

Read-only. The trades come from Grid, which simulated them (or matched them
against stored data in its paper engine); Terminan only puts them into one
shape and adds them up for the window the operator chose. The statistics
here are bookkeeping over trades that already exist (sums, shares, drawdown
of the cumulative result), not market math: no price, level or signal is
computed in Terminan.

Sources (``SOURCES``):

* ``journal:<strategy>``: Grid's strategy journal (``/market/v1/strategy-journal``),
  every entry and exit of ``legacy_grid``, ``volatility_harvest`` and
  ``density_bounce`` over the whole stored history; runs are the variants;
* ``simulation``: Grid's scientific simulation runs (``/paper/v1/strategy-history``),
  returns in basis points without prices; runs are the simulation runs;
* ``paper``: closed round trips of Grid's paper engine (``/paper/v1/stats``).

Sources without per-trade data (compute-job backtests, research experiments,
campaigns, orchestrations) are listed in ``NOT_DRAWABLE`` with the reason, so
the window can say what it cannot show instead of hiding it.

Every answer carries ``honesty``: simulation or paper, ``trading_authorized``
false, the cost model and the window the trades cover.
"""
from __future__ import annotations

import math
import re
import statistics as _st
from datetime import datetime, timezone

from . import data, lab, terminal

SCHEMA = "terminan.strategy-view.v1"
JOURNAL_PAGE = 1000            # Grid's /strategy-journal/trades maximum
MAX_STATS_TRADES = 50_000      # trades added up per answer
MAX_SENT_TRADES = 2000         # trades sent to the browser per answer
MAX_EQUITY_POINTS = 1500
STATS_DEADLINE_SECONDS = 25
STATS_TTL_SECONDS = 60
MAX_MS = 253_402_300_799_999
RUN = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
TP_TARGET_PCT = 1.0            # the operator's rule: a take profit must aim at >= 1 % net of fees

JOURNAL_COSTS = {
    "legacy_grid": "100 $ в сделке; комиссия 0,055 % на вход и на выход (taker); фандинг и проскальзывание не учтены",
    "volatility_harvest": "100 $ в сделке; комиссия 0,02 % за лимитную и 0,055 % за рыночную заявку; "
                          "проскальзывание рыночных выходов 0,02 %, фандинг 0,01 % за списание; TP от 1 % чистыми",
    "density_bounce": "100 $ в сделке; комиссия 0,02 % лимитная / 0,055 % рыночная; задержка 100 мс; "
                      "очередь учтена осторожно",
    "poc_reversion": "100 $ в сделке; комиссии, фандинг и модель проскальзывания учтены; цель TP от 1 % чистыми при исполнении по TP",
    "book_tape_scalp": "100 $ в сделке; TP на следующем уровне с целью от 1 % чистыми; рыночное исполнение с задержкой "
                       "и проскальзыванием",
    "strategy_audit": "100 $ в сделке; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; "
                      "TP от 1 % чистыми; исполнение по открытию следующей минуты",
    "untouched_levels": "100 $ в сделке; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; "
                        "TP от 1 % чистыми; исполнение по открытию следующей минуты; каждый вход проверен отдельно",
    "second_scalper": "до 100 $ в сделке; посекундная история стакана и ленты, вход по реальным ценам bid/ask через 0,2 с после сигнала; "
                      "комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,005 %, фандинг биржи; лимитная заявка исполняется, "
                      "только когда цена прошла сквозь неё; цели по правилам стратегии, без порога 1 %; каждая сделка проверена отдельно",
    "level_situations": "100 $ в сделке, каждый сигнал — своя сделка, позиций может быть много сразу; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; "
                        "позиция, не закрытая к концу данных, оценена по последней цене; доля прибыльных без стопа ничего не доказывает: смотрите худший минус",
    "grid_baskets": "все заявки вместе — 100 $; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; лимитная заявка исполняется, только когда цена прошла сквозь неё; "
                    "открытые позиции в конце данных оценены по последней цене",
    "neural_walk": "100 $ в сделке; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; каждые полгода сеть учится только на прошлом; "
                   "исполнение по открытию следующей минуты",
    "known_methods": "100 $ в сделке, одна позиция за раз; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; "
                     "исполнение по открытию следующей минуты; параметры на каждые полгода выбраны только по прошлому",
    "more_methods": "100 $ в сделке, одна позиция за раз; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; "
                    "исполнение по открытию следующей минуты; параметры на каждые полгода выбраны только по прошлому",
    "price_action": "100 $ в сделке, одна позиция за раз; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; "
                    "исполнение по открытию следующей минуты; параметры на каждые полгода выбраны только по прошлому",
    "news_trading": "100 $ в сделке, одна позиция за раз; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; "
                    "новость учтена через 5 минут после времени её файла GDELT, исполнение по открытию следующей минуты; параметры на каждые полгода выбраны только по прошлому",
    "economy_trading": "100 $ в сделке, одна позиция за раз; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; "
                       "показатель учтён только после времени его публикации (Казначейство США, ФРБ Нью-Йорка, ЕЦБ, Cboe), исполнение по открытию следующей минуты; параметры на каждые полгода выбраны только по прошлому",
    "chaos_trading": "100 $ в сделке, одна позиция за раз; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; "
                     "числа считаются по 96 закрытым свечам, исполнение по открытию следующей минуты; параметры на каждые полгода выбраны только по прошлому",
    "quantum_trading": "100 $ в сделке, одна позиция за раз; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; "
                     "числа считаются по 96 закрытым свечам, исполнение по открытию следующей минуты; параметры на каждые полгода выбраны только по прошлому",
    "designed_strategies": "100 $ в сделке, одна позиция за раз; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; "
                     "решение на закрытии свечи 4 часа, исполнение по открытию следующей минуты; настройка выбрана по данным до 2024 года",
    "conductor": "100 $ в сделке; входы, выходы и издержки те же, что у выбранной стратегии; учитываются только сделки, которые к этому моменту уже закрыты; "
                 "настройки на каждые полгода выбраны только по прошлому",
    "accounts": "позиция меняется одинаковыми шагами по 100 $, одна строка — один шаг от открытия до закрытия; в конце полугодия позиция закрывается; "
                "комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; заявка исполняется, только когда цена прошла сквозь неё; параметры на каждые полгода выбраны только по прошлому",
    "footprint_scalp": "100 $ в сделке, одна позиция за раз; стоп и тейк-профит ставит программа при входе и сама двигает по правилу; внутри минуты стоп проверяется первым; комиссия 0,055 % рыночная / 0,02 % лимитная, "
                       "проскальзывание 0,02 %, фандинг биржи; параметры на каждые полгода выбраны только по прошлому",
    "flow_scalp": "100 $ в сделке, одна позиция за раз; посекундная история стакана и ленты, вход по реальным ценам через 0,2 с после сигнала; стоп и тейк-профит ставит и двигает программа; "
                  "комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,005 %, фандинг биржи; параметры на каждые полгода выбраны только по прошлому",
    "level_liquidation": "100 $ — размер позиции, залог равен 100 $ / плечо; стопа нет, позицию закрывает цель или ликвидация (тогда потерян весь залог); каждый сигнал — своя сделка; комиссия 0,055 % рыночная / 0,02 % лимитная, "
                         "проскальзывание 0,02 %, фандинг биржи; ликвидация проверена по последней цене, биржа смотрит на маркировочную",
    "smart_money": "100 $ в сделке, одна позиция за раз; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; стоп за зоной, тейк-профит выставлен при входе; "
                   "исполнение по открытию следующей минуты; гэпы CME посчитаны по ценам бессрочного контракта",
    "math_hypotheses": "100 $ в сделке, одна позиция за раз; комиссия 0,055 %, проскальзывание 0,02 %, фандинг биржи; гипотезу придумал движок на 2020–2023 годах, проверка один раз на 2024–2025; "
                       "исполнение по открытию следующей минуты",
    "trader_rules": "100 $ в сделке, одна позиция за раз; правила выучены на входах других трейдеров 2026 года (OKX и Hyperliquid), поэтому честная проверка — 2020–2025, а 2026 — месяцы, на которых правила учились; "
                    "комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; исполнение по открытию следующей минуты",
    "winners_losers": "100 $ в сделке, каждый сигнал — своя сделка; входы взяты у остальных стратегий, оставлены те, что похожи на их прибыльные сделки прошлого; условия каждые полгода найдены только по прошлому, 2026 год закрыт; "
                      "сделка без стопа оценена не позже чем через 30 дней; расходы как у исходной стратегии; на графике не больше 1000 сделок стратегии, в итогах — все",
    "hedge_pairs": "100 $ на каждую сторону; каждые 4 часа одновременно лонг и шорт, пара живёт не дольше 90 дней; без стопа позицию закрывает цель или ликвидация (тогда потерян весь залог, 100 $ / плечо); "
                   "внутри минуты стоп проверяется первым; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; в итоге прогона считаются отдельные позиции, результат пары — их сумма; параметры на каждые полгода выбраны только по прошлому",
    "auto_search": "100 $ в сделке, каждый сигнал — своя сделка; сочетание входа, условий и выхода программа нашла сама на входах до 2024 года и один раз проверила на 2024–2025; 2026 год только показан; "
                   "комиссия 0,055 % и проскальзывание 0,02 % на обе стороны, фандинг биржи; на графике не больше 1000 сделок, в итогах — все",
    "tape_patterns": "100 $ в сделке, одна позиция за раз; вход только по ленте: ускорение или рисунок сделок, цена исполнения взята из стакана через 0,2 с после сигнала; стоп и тейк-профит выставлены при входе; "
                     "комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,005 %, фандинг биржи; параметры на каждые полгода выбраны только по прошлому",
    "market_models": "100 $ в сделке, одна позиция за раз; вход, когда прогноз модели «цена как жидкость» больше издержек в указанное число раз, выход по окончании срока прогноза, стопа нет; лучшие цены стакана; "
                     "на вход и выход вместе 0,12 % расходов; модель каждые полгода учится только на прошлом",
    "phase_sphere": "100 $ в сделке, одна позиция за раз; вход по открытию минуты после сигнала, стоп и тейк-профит от 1 % чистыми выставлены при входе; "
                    "комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 %, фандинг биржи; параметры на каждый месяц выбраны только по прошлому",
    "moving_exits": "100 $ в сделке, каждый сигнал — своя сделка; входы взяты у остальных стратегий, заменён только выход: стоп и тейк-профит двигаются сами, сдвиг действует со следующей минуты (у скальпинга — секунды); "
                    "внутри минуты стоп проверяется первым; комиссия 0,055 % рыночная / 0,02 % лимитная, проскальзывание 0,02 % (скальпинг 0,005 %), фандинг биржи; на графике не больше 5000 сделок варианта, в итогах — все",
    "channel_sweep": "Пробой или возврат в диапазон закрытых свечей. Вход на открытии следующей минуты, стоп по ATR, цель от 1 % чистыми; варианты с дельтой требуют подтверждённые объёмы ленты.",
    "pattern_timeframes": "Пробой подтверждённого фрактала и пробой материнской свечи внутреннего бара против тренда. Базовые правила, настройки прежних часовых прогонов и пошаговый отбор проверяются отдельно.",
    "learned_filter": "100 $ в сделке; модель каждые полгода учится на пригодных закрытых сделках исходных журналов и пропускает только входы, от которых ждёт прибыль после издержек; "
                      "2026 год в обучении не участвовал; на графике не больше 5000 сделок варианта, в итогах — все",
}
SOURCES = (
    {"id": "journal:legacy_grid", "kind": "journal", "label": "Журнал · Уровни (legacy_grid)", "mode": "SIMULATION"},
    {"id": "journal:volatility_harvest", "kind": "journal", "label": "Журнал · Сбор волатильности", "mode": "SIMULATION"},
    {"id": "journal:density_bounce", "kind": "journal", "label": "Журнал · Отскок от плотностей", "mode": "SIMULATION"},
    {"id": "journal:poc_reversion", "kind": "journal", "label": "Журнал · Возврат к POC", "mode": "SIMULATION"},
    {"id": "journal:book_tape_scalp", "kind": "journal", "label": "Журнал · Стакан и лента", "mode": "SIMULATION"},
    {"id": "journal:strategy_audit", "kind": "journal", "label": "Журнал · Аудит стратегий", "mode": "SIMULATION"},
    {"id": "journal:untouched_levels", "kind": "journal", "label": "Журнал · Неперебитые POC и уровни", "mode": "SIMULATION"},
    {"id": "journal:second_scalper", "kind": "journal", "label": "Журнал · Скальпинг: пробой и возврат", "mode": "SIMULATION"},
    {"id": "journal:level_situations", "kind": "journal", "label": "Журнал · Уровни: все ситуации, без стопов", "mode": "SIMULATION"},
    {"id": "journal:grid_baskets", "kind": "journal", "label": "Журнал · Сетки и усреднение", "mode": "SIMULATION"},
    {"id": "journal:neural_walk", "kind": "journal", "label": "Журнал · Нейросети", "mode": "SIMULATION"},
    {"id": "journal:math_hypotheses", "kind": "journal", "label": "Журнал · Гипотезы матдвижка", "mode": "SIMULATION"},
    {"id": "journal:smart_money", "kind": "journal", "label": "Журнал · Смарт-мани и гэпы", "mode": "SIMULATION"},
    {"id": "journal:known_methods", "kind": "journal", "label": "Журнал · Дельта, OI, Фибоначчи, фракталы, индикаторы", "mode": "SIMULATION"},
    {"id": "journal:more_methods", "kind": "journal", "label": "Журнал · Ещё индикаторы, Ренко, Вайкофф, режимы, календарь", "mode": "SIMULATION"},
    {"id": "journal:price_action", "kind": "journal", "label": "Журнал · Прайс экшн: 25 фигур в 20 условиях", "mode": "SIMULATION"},
    {"id": "journal:channel_sweep", "kind": "journal", "label": "Журнал · Пробои канала и возвраты", "mode": "SIMULATION"},
    {"id": "journal:pattern_timeframes", "kind": "journal", "label": "Журнал · Фрактал и внутренний бар по таймфреймам", "mode": "SIMULATION"},
    {"id": "journal:economy_trading", "kind": "journal", "label": "Журнал · Торговля на экономике (ставки, доллар, VIX)", "mode": "SIMULATION"},
    {"id": "journal:chaos_trading", "kind": "journal", "label": "Журнал · Случайность, неопределённость и хаос", "mode": "SIMULATION"},
    {"id": "journal:quantum_trading", "kind": "journal", "label": "Журнал · Квантовые формулы и статистика", "mode": "SIMULATION"},
    {"id": "journal:news_trading", "kind": "journal", "label": "Журнал · Торговля на новостях (GDELT)", "mode": "SIMULATION"},
    {"id": "journal:designed_strategies", "kind": "journal", "label": "Журнал · Собранные стратегии", "mode": "SIMULATION"},
    {"id": "journal:conductor", "kind": "journal", "label": "Журнал · Дирижёр: все стратегии сразу", "mode": "SIMULATION"},
    {"id": "journal:accounts", "kind": "journal", "label": "Журнал · Ведение позиции: тренд, заявки с двух сторон, другие биржи", "mode": "SIMULATION"},
    {"id": "journal:footprint_scalp", "kind": "journal", "label": "Журнал · Футпринт: кластеры, дисбаланс, поглощение", "mode": "SIMULATION"},
    {"id": "journal:flow_scalp", "kind": "journal", "label": "Журнал · Поток ордеров и волатильность (секунды)", "mode": "SIMULATION"},
    {"id": "journal:level_liquidation", "kind": "journal", "label": "Журнал · Уровни без стопа, с ликвидацией", "mode": "SIMULATION"},
    {"id": "journal:trader_rules", "kind": "journal", "label": "Журнал · Правила из сделок других трейдеров", "mode": "SIMULATION"},
    {"id": "journal:winners_losers", "kind": "journal", "label": "Журнал · Удачные сделки против неудачных", "mode": "SIMULATION"},
    {"id": "journal:hedge_pairs", "kind": "journal", "label": "Журнал · Лонг и шорт одновременно", "mode": "SIMULATION"},
    {"id": "journal:auto_search", "kind": "journal", "label": "Журнал · Автопоиск условий", "mode": "SIMULATION"},
    {"id": "journal:tape_patterns", "kind": "journal", "label": "Журнал · Лента: ускорение и рисунки", "mode": "SIMULATION"},
    {"id": "journal:market_models", "kind": "journal", "label": "Журнал · Цена как жидкость", "mode": "SIMULATION"},
    {"id": "journal:phase_sphere", "kind": "journal", "label": "Журнал · Шар, притяжение уровней и число π", "mode": "SIMULATION"},
    {"id": "journal:moving_exits", "kind": "journal", "label": "Журнал · Подвижные стоп и тейк-профит", "mode": "SIMULATION"},
    {"id": "journal:learned_filter", "kind": "journal", "label": "Журнал · Обучение на всех сделках", "mode": "SIMULATION"},
    {"id": "simulation", "kind": "simulation", "label": "Научные симуляции (scientific simulation)", "mode": "SIMULATION"},
    {"id": "rules", "kind": "rules", "label": "Пользовательские прогоны", "mode": "SIMULATION"},
    {"id": "paper", "kind": "paper", "label": "Paper-счёт (симулятивные ордера)", "mode": "PAPER"},
)
NOT_DRAWABLE = (
    {"source": "compute jobs (math.backtest.result.v1)", "route": "/api/compute/jobs/{id}/result",
     "reason": "Math отдаёт только число сделок и метрики, без входов и выходов"},
    {"source": "research experiments / campaigns", "route": "Grid /research/v1/experiments, /campaigns",
     "reason": "только метрики по окнам; holdout запечатан"},
    {"source": "research orchestrator", "route": "/api/research/orchestrations, /api/research/campaign-report",
     "reason": "вклад слоёв и вердикты, без отдельных сделок"},
    {"source": "strategy runner / executor / comparison", "route": "Grid /strategy/plugins (admin), /strategy/jobs",
     "reason": "результаты не публикуются read-токеном"},
)
REASONS = {"END": "END", "MOMENTUM": "MOMENTUM", "FADE": "FADE", "TP": "TP", "SL": "SL", "TIME": "TIMEOUT", "DAY_END": "TIMEOUT", "TIMEOUT": "TIMEOUT",
           "LIQ": "LIQ", "TRAIL": "TRAIL", "CUT": "CUT", "FLOW": "FLOW", "CALM": "CALM"}


class Refused(ValueError):
    """Bad request parameters (400)."""


def sources():
    return {"schema": SCHEMA, "sources": [dict(s) for s in SOURCES], "not_drawable": [dict(s) for s in NOT_DRAWABLE],
            "layers": ["levels", "reactions", "signals", "walls", "patterns"], "trading_authorized": False}


def _source(source):
    for s in SOURCES:
        if s["id"] == source:
            return s
    raise Refused("unknown source")


def _finite(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


# ------------------------------------------------------------------ normalize

def _tp_net_pct(entry, tp, fee_pct):
    if entry is None or tp is None or entry <= 0 or fee_pct is None:
        return None
    return 100 * abs(tp - entry) / entry - fee_pct


def journal_trade(t):
    """One Grid strategy-journal trade (``trade_view``) in the common shape."""
    entry, exit_ = _finite(t.get("entry_price")), _finite(t.get("exit_price"))
    net, bps, fees = _finite(t.get("net_pnl")), _finite(t.get("net_bps")), _finite(t.get("fees"))
    notional = _finite(t.get("notional"))
    if notional is None and net and bps:
        notional = 1e4 * net / bps
    exit_ms = t.get("exit_ts_ms")
    raw = t.get("exit_reason")
    side = "LONG" if str(t.get("direction", "")).upper() in ("LONG", "BUY") else "SHORT"
    fee_pct = 100 * fees / notional if fees is not None and notional else None
    out = {
        # the signal's own number last: a long and a short of one minute and price are two trades
        "id": ":".join(str(t.get(k)) for k in ("entry_ts_ms", "timeframe", "level_type", "level_price", "level_id") if k != "level_id" or type(t.get(k)) is int),
        "side": side, "entry_ms": t.get("entry_ts_ms"), "entry_price": entry, "exit_ms": exit_ms, "exit_price": exit_,
        "notional": notional, "qty": notional / entry if notional and entry else None,
        "fee": fees, "gross_pnl": _finite(t.get("gross_pnl")), "net_pnl": net,
        "net_pct": None if bps is None else bps / 100,
        "exit_reason": "OPEN" if exit_ms is None else REASONS.get(raw, "OTHER"), "exit_detail": raw,
        "take_profit": _finite(t.get("take_profit")), "stop_loss": _finite(t.get("stop_loss")),
        "signal": "%s %s · уровень %s" % (t.get("timeframe") or "", t.get("level_type") or "", t.get("level_price")),
        "holding_ms": None if exit_ms is None else exit_ms - t["entry_ts_ms"],
        "tp_net_pct": _tp_net_pct(entry, _finite(t.get("take_profit")), fee_pct),
        "vol_24h": _finite(t.get("vol_24h")), "trend_7d": _finite(t.get("trend_7d")),
        "level_id": t.get("level_id") if type(t.get("level_id")) is int else None,
        "level_price": _finite(t.get("level_price")),
        "level_start_ms": t.get("level_start_ms") if type(t.get("level_start_ms")) is int else None,
    }
    if t.get('chart_timeframe'):
        out['chart_timeframe'] = t['chart_timeframe']
    return out


def simulation_trades(run):
    """Trades of one scientific simulation run: returns in bps, no prices."""
    side = "LONG" if run.get("direction") == "long" else "SHORT"
    out = []
    for i, t in enumerate(run.get("trades") or []):
        bps = _finite(t.get("net_return_bps"))
        entry_ms, exit_ms = t.get("entry_ts_ms"), t.get("exit_ts_ms")
        if type(entry_ms) is not int or type(exit_ms) is not int or bps is None:
            continue
        out.append({"id": "%s:%d" % (run.get("run_id"), i), "side": side, "entry_ms": entry_ms, "entry_price": None,
                    "exit_ms": exit_ms, "exit_price": None, "notional": None, "qty": None, "fee": None,
                    "gross_pnl": None, "net_pnl": None, "net_pct": bps / 100, "exit_reason": "TIMEOUT",
                    "exit_detail": "HORIZON", "take_profit": None, "stop_loss": None,
                    "signal": "%s · %s · выборка %s" % (run.get("method"), run.get("pattern"), t.get("split")),
                    "holding_ms": exit_ms - entry_ms, "tp_net_pct": None, "vol_24h": None, "trend_7d": None})
    return out


def paper_trade(t):
    """One closed round trip of Grid's paper engine (``paper_engine.round_trips``)."""
    entry, exit_ = _finite(t.get("entry_price")), _finite(t.get("exit_price"))
    qty, net, fee = _finite(t.get("qty")), _finite(t.get("net_pnl")), _finite(t.get("fees"))
    notional = qty * entry if qty and entry else None
    role = t.get("exit_role")
    return {"id": "%s:%s" % (t.get("entry_ts_ms"), t.get("exit_ts_ms")),
            "side": "LONG" if t.get("side") == "long" else "SHORT", "entry_ms": t.get("entry_ts_ms"),
            "entry_price": entry, "exit_ms": t.get("exit_ts_ms"), "exit_price": exit_, "notional": notional,
            "qty": qty, "fee": fee, "gross_pnl": _finite(t.get("gross_pnl")), "net_pnl": net,
            "net_pct": 100 * net / notional if net is not None and notional else None,
            "exit_reason": {"tp": "TP", "sl": "SL"}.get(role, "OTHER"), "exit_detail": role or "MANUAL",
            "take_profit": None, "stop_loss": None, "signal": "ордер оператора (paper)",
            "holding_ms": (t["exit_ts_ms"] - t["entry_ts_ms"]) if type(t.get("exit_ts_ms")) is int
            and type(t.get("entry_ts_ms")) is int else None,
            "tp_net_pct": None, "vol_24h": None, "trend_7d": None}


def assign_regimes(trades):
    """Volatility tercile and trend sign when the source gives ``vol_24h``/``trend_7d``.

    Terciles are of the selection itself, so a label means "low / mid / high
    for this strategy and window". Without the fields the regime stays None.
    """
    vols = sorted(t["vol_24h"] for t in trades if t.get("vol_24h") is not None)
    cut = (vols[len(vols) // 3], vols[(2 * len(vols)) // 3]) if len(vols) >= 3 else None
    for t in trades:
        declared = t.get('regime')
        if declared in ('wide','other','unknown'):
            t['regime'] = {'wide':'Широкий предыдущий день','other':'Обычный предыдущий день','unknown':'Нет полного предыдущего дня'}[declared]
            continue
        parts = []
        if cut and t.get("vol_24h") is not None:
            parts.append("vol:" + ("low" if t["vol_24h"] < cut[0] else "high" if t["vol_24h"] >= cut[1] else "mid"))
        if t.get("trend_7d") is not None:
            parts.append("trend:" + ("up" if t["trend_7d"] > 0 else "down"))
        t["regime"] = "/".join(parts) or None
    return trades


# ------------------------------------------------------------------ statistics

def _utc(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def _group(closed, key, unit_value):
    out = {}
    for t in closed:
        out.setdefault(key(t), []).append(t)
    rows = []
    for k in sorted(out, key=lambda x: (x is None, x)):
        g = out[k]
        values = [unit_value(t) for t in g]
        rows.append({"key": k, "trades": len(g), "win_rate": sum(v > 0 for v in values) / len(g),
                     "pnl": math.fsum(values)})
    return rows


def _downsample(points, limit=MAX_EQUITY_POINTS):
    if len(points) <= limit:
        return points
    deepest = max(range(len(points)), key=lambda i: points[i]["drawdown"])
    step = len(points) / (limit - 2)
    keep = {int(i * step) for i in range(limit - 2)} | {0, len(points) - 1, deepest}
    return [points[i] for i in sorted(keep)]


def statistics(trades):
    """Totals of the closed trades of one selection.

    ``unit`` is USDT when every closed trade has a net PnL in USDT, else
    percent of the notional (scientific simulations give only bps); all PnL
    figures below are in that unit. Definitions:

    * win rate: share of closed trades with PnL > 0;
    * profit factor: sum of gains / |sum of losses|, None without losses;
    * equity: cumulative PnL in the order of exits, starting at 0; max
      drawdown: largest fall of the equity from its running peak (peak starts at 0);
    * Sharpe (daily, annualized): PnL summed per UTC day of exit over every
      calendar day from the first to the last exit (days without exits are 0),
      mean / sample standard deviation * sqrt(365); None for < 2 days or no spread;
    * Sharpe per trade: mean / sample std of the net % per trade, not annualized.
    """
    closed = sorted((t for t in trades if t.get("exit_ms") is not None and t.get("net_pct") is not None),
                    key=lambda t: (t["exit_ms"], t["entry_ms"]))
    open_ = sum(1 for t in trades if t.get("exit_ms") is None)
    usdt = bool(closed) and all(t.get("net_pnl") is not None for t in closed)
    unit = "USDT" if usdt else "%"

    def value(t):
        return t["net_pnl"] if usdt else t["net_pct"]

    n = len(closed)
    base = {"unit": unit, "trades": n, "open": open_}
    if not n:
        return {**base, "win_rate": None, "avg": None, "median": None, "total": 0.0, "profit_factor": None,
                "max_drawdown": 0.0, "sharpe_daily_annualized": None, "sharpe_per_trade": None,
                "avg_pct": None, "median_pct": None, "avg_holding_ms": None, "median_holding_ms": None,
                "fees": None, "exits": {}, "by_month": [], "by_hour": [], "by_regime": [], "equity": [],
                "tp_check": {"known": 0, "below_target": 0, "target_pct": TP_TARGET_PCT, "min_tp_net_pct": None}}
    values = [value(t) for t in closed]
    pcts = [t["net_pct"] for t in closed]
    gains = math.fsum(v for v in values if v > 0)
    losses = math.fsum(v for v in values if v < 0)
    equity, peak, max_dd, points = 0.0, 0.0, 0.0, []
    for t, v in zip(closed, values):
        equity += v
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
        points.append({"t": t["exit_ms"], "equity": equity, "drawdown": peak - equity})
    daily = {}
    for t, v in zip(closed, values):
        day = t["exit_ms"] // 86_400_000
        daily[day] = daily.get(day, 0.0) + v
    first, last = min(daily), max(daily)
    series = [daily.get(d, 0.0) for d in range(first, last + 1)]
    sharpe = None
    if len(series) >= 2:
        sd = _st.stdev(series)
        sharpe = _st.fmean(series) / sd * math.sqrt(365) if sd > 0 else None
    per_trade = None
    if n >= 2 and _st.stdev(pcts) > 0:
        per_trade = _st.fmean(pcts) / _st.stdev(pcts)
    holds = [t["holding_ms"] for t in closed if t.get("holding_ms") is not None]
    exits = {}
    for t in closed:
        exits[t["exit_reason"]] = exits.get(t["exit_reason"], 0) + 1
    tps = [t["tp_net_pct"] for t in trades if t.get("tp_net_pct") is not None]
    fees = [t["fee"] for t in closed if t.get("fee") is not None]
    return {
        **base, "win_rate": sum(v > 0 for v in values) / n, "avg": _st.fmean(values), "median": _st.median(values),
        "total": math.fsum(values), "profit_factor": gains / -losses if losses < 0 else None,
        "gross_gains": gains, "gross_losses": losses, "max_drawdown": max_dd,
        "sharpe_daily_annualized": sharpe, "sharpe_per_trade": per_trade,
        "avg_pct": _st.fmean(pcts), "median_pct": _st.median(pcts),
        "avg_holding_ms": _st.fmean(holds) if holds else None, "median_holding_ms": _st.median(holds) if holds else None,
        "fees": math.fsum(fees) if len(fees) == n else None,
        "exits": {k: {"trades": c, "share": c / n} for k, c in sorted(exits.items())},
        "by_month": _group(closed, lambda t: _utc(t["entry_ms"]).strftime("%Y-%m"), value),
        "by_hour": _group(closed, lambda t: _utc(t["entry_ms"]).hour, value),
        "by_regime": _group(closed, lambda t: t.get("regime"), value),
        "equity": _downsample(points),
        "tp_check": {"known": len(tps), "below_target": sum(x < TP_TARGET_PCT for x in tps),
                     "target_pct": TP_TARGET_PCT, "min_tp_net_pct": min(tps) if tps else None},
    }


# ------------------------------------------------------------------ reading

def _window(start_ms, end_ms):
    start_ms = 0 if start_ms is None else start_ms
    end_ms = MAX_MS if end_ms is None else end_ms
    if not 0 <= start_ms < end_ms <= MAX_MS:
        raise Refused("invalid window")
    return start_ms, end_ms


def _journal_pages(symbol, strategy, variant, start_ms, end_ms, budget, *, overlap=False):
    """Trades entered in [start_ms, end_ms), newest first, page by page back in time.

    Grid answers newest first, at most ``JOURNAL_PAGE`` per call; the next page
    ends one millisecond after the oldest entry of the last one, and duplicates
    of that millisecond are dropped by id. Stops at ``budget`` trades, at the
    start of the window, or when the overall deadline runs out (``truncated``).
    """
    seen, out, hi, reason = set(), [], end_ms, None
    try:
        while len(out) < budget:
            page = data.strategy_journal(symbol, "trades", strategy=strategy, variant=variant, start_ms=start_ms,
                                         end_ms=hi, limit=JOURNAL_PAGE, **({"overlap": "true"} if overlap else {}))
            if page.get("simulation") is not True or page.get("trading_authorized") is not False:
                raise data.GridUnavailable("journal page without simulation flags")
            rows = page.get("trades")
            if type(rows) is not list:
                raise data.GridUnavailable("journal page without trades")
            fresh = 0
            for row in rows:
                if type(row) is not dict or type(row.get("entry_ts_ms")) is not int:
                    continue
                t = journal_trade(row)
                if t["id"] not in seen:
                    seen.add(t["id"])
                    out.append(t)
                    fresh += 1
            if not page.get("truncated"):
                break
            oldest = min(r["entry_ts_ms"] for r in rows if type(r) is dict and type(r.get("entry_ts_ms")) is int)
            if oldest + 1 >= hi or not fresh:
                reason = "SAME_MILLISECOND_PAGE"
                break
            hi = oldest + 1
        else:
            reason = "MAX_TRADES"
    except data.DeadlineExceeded:
        if not out:
            raise
        reason = "DEADLINE"
    if len(out) > budget:
        reason = reason or "MAX_TRADES"
    return out[:budget], reason


def _honesty(source, start_ms, end_ms, trades, reason, extra=None):
    entries = [t["entry_ms"] for t in trades if type(t.get("entry_ms")) is int]
    exits = [t["exit_ms"] for t in trades if type(t.get("exit_ms")) is int]
    if source["kind"] == "journal":
        cost = JOURNAL_COSTS[source["id"].split(":", 1)[1]]
        route = "grid:/market/v1/strategy-journal/trades"
    elif source["kind"] == "simulation":
        cost = ("комиссия 1,1 б.п., спред, проскальзывание 0,8 б.п., задержка и фандинг по модели "
                "grid.scientific_simulation; цены входа и выхода не хранятся")
        route = "grid:/paper/v1/strategy-history"
    elif source["kind"] == "rules":
        cost = "Минутная симуляция: комиссия, 3 б.п. на рыночном исполнении, модель фандинга"
        route = "grid:/research-rules/trades"
    else:
        cost = "paper engine Grid: maker 0,02 %, taker 0,06 % (по умолчанию Math); исполнение по сохранённым сделкам"
        route = "grid:/paper/v1/stats"
    return {"mode": source["mode"], "simulation": True, "trading_authorized": False, "execution_authority": False,
            "cost_model": cost, "source_route": route,
            "requested": {"from_ms": start_ms if start_ms > 0 else None, "to_ms": end_ms if end_ms < MAX_MS else None},
            "covered": {"from_ms": min(entries) if entries else None, "to_ms": max(exits + entries) if entries else None},
            "truncated": reason is not None, "truncated_reason": reason, **(extra or {})}


def whole_history(symbol, strategy, variant):
    """Grid's own totals of a journal variant over its whole history (``/strategy-journal/stats``):
    every trade, not only the ones Terminan reads; the equity curve is bucketed by Grid."""
    try:
        d = data.strategy_journal(symbol, "stats", strategy=strategy, variant=variant)
    except data.GridRefused:
        return {"error": "REFUSED"}
    except data.GridUnavailable:
        return {"error": "UNAVAILABLE"}
    if d.get("trading_authorized") is not False:
        return {"error": "UNAVAILABLE"}
    equity = [[p[0], _finite(p[1])] for p in d.get("equity") or []
              if type(p) is list and len(p) == 2 and type(p[0]) is int and _finite(p[1]) is not None]
    trades = d.get("trades") if type(d.get("trades")) is int else None
    return {"trades": trades, "wins": d.get("wins") if type(d.get("wins")) is int else None,
            "net_pnl": _finite(d.get("net_pnl")), "fees": _finite(d.get("fees")), "average_net": _finite(d.get("average_net")),
            "profit_factor": _finite(d.get("profit_factor")), "max_drawdown": _finite(d.get("max_drawdown")),
            "exit_reasons": {str(k)[:20]: v for k, v in (d.get("exit_reasons") or {}).items() if type(v) is int},
            "equity": equity, "source_route": "grid:/market/v1/strategy-journal/stats"}


def _selection(symbol, source, run, start_ms, end_ms):
    """(trades, truncation reason, extra honesty) of one source and run in the window."""
    if source["kind"] == "journal":
        if not run:
            raise Refused("variant required")
        strategy = source["id"].split(":", 1)[1]
        trades, reason = _journal_pages(symbol, strategy, run, start_ms, end_ms, MAX_STATS_TRADES)
        return trades, reason, {}
    if source["kind"] == "simulation":
        body = terminal.strategy_history(symbol)
        runs = [r for r in body.get("runs") or [] if type(r) is dict and str(r.get("run_id")) == run]
        if not runs:
            raise Refused("unknown run")
        trades = [t for t in simulation_trades(runs[0]) if start_ms <= t["entry_ms"] < end_ms]
        limited = body.get("truncated") is True or sum(len(r.get("trades") or []) for r in body.get("runs") or [] if type(r) is dict) >= 5000
        return trades, "SOURCE_HISTORY_LIMIT" if limited else None, {"note": "Grid отдаёт не больше 5000 сделок на 20 последних прогонов"}
    if source["kind"] == "rules":
        rows = []
        hi = end_ms
        while len(rows) < MAX_STATS_TRADES:
            try:
                page = data.grid_call('GET','/research-rules/trades',symbol=symbol,run_id=run,start_ms=start_ms,end_ms=hi)
            except data.DeadlineExceeded:
                if not rows:
                    raise
                return rows, 'DEADLINE', {}
            for trade in page['trades']:
                reason = trade['exit_reason']
                rows.append({**trade,'exit_reason':REASONS.get(reason,'OTHER'),'exit_detail':reason,
                             'holding_ms':trade['exit_ms']-trade['entry_ms']})
            if not page['truncated']:
                return rows, None, {}
            hi = rows[-1]['entry_ms']
            if hi <= start_ms:
                return rows, 'MAX_TRADES', {}
        return rows, 'MAX_TRADES', {}
    body = terminal.statistics(symbol)
    trips = body.get("trades") or []
    trades = [paper_trade(t) for t in trips if type(t) is dict and type(t.get("entry_ts_ms")) is int]
    return [t for t in trades if start_ms <= t["entry_ms"] < end_ms], None, {}


def trades(symbol, source, run="", start_ms=None, end_ms=None, with_stats=True):
    """Trades of one source/run entered in [start_ms, end_ms) with their statistics.

    With ``with_stats`` the whole window is added up (at most
    ``MAX_STATS_TRADES`` trades) and the newest ``MAX_SENT_TRADES`` are sent;
    without it only one page of trades is read (for chart markers of the
    visible range), and ``next_end_ms`` pages further back in time.
    """
    data.validate(symbol)
    src = _source(source)
    if run and not RUN.fullmatch(run):
        raise Refused("invalid run")
    start_ms, end_ms = _window(start_ms, end_ms)
    base = {"schema": SCHEMA, "symbol": symbol, "source": source, "run": run, "test_fixture": False}
    if data.grid_endpoint() is None:
        return {**base, "configured": False, "trades": [], "stats": statistics([]),
                "honesty": _honesty(src, start_ms, end_ms, [], None)}

    def compute():
        with data.guarded(STATS_DEADLINE_SECONDS):
            if with_stats:
                rows, reason, extra = _selection(symbol, src, run, start_ms, end_ms)
            elif src["kind"] == "journal":
                rows, reason = _journal_pages(symbol, source.split(":", 1)[1], run, start_ms, end_ms, MAX_SENT_TRADES)
                extra = {}
            else:
                rows, reason, extra = _selection(symbol, src, run, start_ms, end_ms)
        rows = assign_regimes(sorted(rows, key=lambda t: t["entry_ms"], reverse=True))
        sent = rows[:MAX_SENT_TRADES]
        out = {**base, "configured": True, "trades": sent,
               "sent_truncated": len(rows) > len(sent),
               "next_end_ms": sent[-1]["entry_ms"] + 1 if sent and (len(rows) > len(sent) or reason) else None,
               "honesty": _honesty(src, start_ms, end_ms, rows, reason, extra)}
        if with_stats:
            out["stats"] = statistics(rows)
            if src["kind"] == "journal":
                out["whole_history"] = whole_history(symbol, source.split(":", 1)[1], run)
        return out

    return data.cached("strategy-view", STATS_TTL_SECONDS, compute, symbol, source, run, start_ms, end_ms, with_stats)


REPLAY_TF = {"1m": 60000, "3m": 180000, "5m": 300000, "15m": 900000, "30m": 1800000,
             "1h": 3600000, "2h": 7200000, "4h": 14400000, "6h": 21600000,
             "12h": 43200000, "1d": 86400000}


def replay(symbol, source, run, timeframe, start_ms, end_ms):
    """One complete bounded replay window, including positions open before it.

    Final trade records are projected at the browser clock. This is a historical
    visualisation, not a simulator or tick reconstruction. Refuse partial frames.
    """
    data.validate(symbol)
    src = _source(source)
    step = REPLAY_TF.get(timeframe)
    if not run or not RUN.fullmatch(run) or step is None:
        raise Refused("replay requires one run and a supported timeframe")
    start_ms, end_ms = _window(start_ms, end_ms)
    if end_ms-start_ms > 128*step or start_ms % step or end_ms % step:
        raise Refused("replay window must be aligned and at most 128 candles")
    if data.grid_endpoint() is None:
        raise data.GridUnavailable("Grid not configured")
    with data.guarded(STATS_DEADLINE_SECONDS):
        if src["kind"] == "journal":
            rows, reason = _journal_pages(symbol, source.split(":",1)[1], run, start_ms, end_ms,
                                          MAX_SENT_TRADES, overlap=True)
        else:
            # These existing sources have bounded per-run histories. Include
            # earlier entries so seek can restore positions still open here.
            rows, reason, _ = _selection(symbol, src, run, 0, end_ms)
            rows = [t for t in rows if t.get("exit_ms") is None or t["exit_ms"] >= start_ms]
        if len(rows) > MAX_SENT_TRADES:
            reason = "MAX_TRADES"
        bars = data.candles(symbol, timeframe, limit=129, poc=False, end_ms=end_ms-step)
    return {"schema":"terminan.strategy-replay.v1", "symbol":symbol, "source":source,"run":run,
            "timeframe":timeframe,"start_ms":start_ms,"end_ms":end_ms,
            "complete":reason is None,"reason":reason,"trading_authorized":False,
            "candles":[r for r in bars if type(r.get("t")) is int and start_ms <= r["t"] < end_ms] if reason is None else [],
            "trades":rows if reason is None else []}


def runs(symbol, source):
    """The runs the operator can pick for one source: journal variants with their
    whole-history totals, simulation runs, or the single paper account."""
    data.validate(symbol)
    src = _source(source)
    base = {"schema": SCHEMA, "symbol": symbol, "source": source, "trading_authorized": False}
    if data.grid_endpoint() is None:
        return {**base, "configured": False, "runs": []}
    if src["kind"] == "journal":
        d = data.strategy_journal(symbol, strategy=source.split(":", 1)[1])
        rows = [{"id": v.get("variant"), "label": v.get("variant"), "trades": v.get("trades"), "open": v.get("open"),
                 "win_rate": v.get("win_rate"), "net_pnl": v.get("net_pnl"), "net_bps": v.get("net_bps"),
                 "first_ms": v.get("first_entry_ms"), "last_ms": v.get("last_entry_ms")}
                for v in d.get("variants") or [] if type(v) is dict and isinstance(v.get("variant"), str)]
        rows.sort(key=lambda r: -(r["net_pnl"] if isinstance(r["net_pnl"], (int, float)) else -1e18))
        return {**base, "configured": True, "status": d.get("status"), "runs": rows,
                "whole_history": {"first_ms": d.get("first_ms"), "through_ms": d.get("through_ms")}}
    if src["kind"] == "simulation":
        body = terminal.strategy_history(symbol)
        rows = []
        for r in body.get("runs") or []:
            if type(r) is not dict:
                continue
            ts = [t.get("entry_ts_ms") for t in r.get("trades") or [] if type(t.get("entry_ts_ms")) is int]
            stats = r.get("stats") or {}
            rows.append({"id": str(r.get("run_id")), "label": "%s · %s · %s" % (r.get("method"), r.get("pattern"),
                                                                                r.get("direction")),
                         "trades": stats.get("trades"), "win_rate": stats.get("win_rate"),
                         "net_bps": stats.get("sum_net_bps"), "status": r.get("status"),
                         "first_ms": min(ts) if ts else None, "last_ms": max(ts) if ts else None})
        return {**base, "configured": True, "runs": rows}
    if src['kind'] == 'rules':
        try:
            rows = lab.rule_runs(symbol).get('runs', [])
        except data.GridRefused as exc:
            if exc.status != 404:
                raise
            rows = []
        return {**base,'configured':True,'runs':[
            {'id':r['run_id'],'label':r['created_at'][:16].replace('T',' ')+' UTC · '+r['run_id'][:8],
             'trades':r['result']['trades'],'net_pnl':r['result']['net_pnl']}
            for r in rows if r['status']=='done' and r['rule']['kind'] in ('strategy','smc')]}
    return {**base, "configured": True, "runs": [{"id": "default", "label": "paper-счёт default"}]}


def detail(symbol, source, level_id):
    """Why one journal trade was entered: rule values and checks stored with its signal, or null."""
    data.validate(symbol)
    if _source(source)["kind"] != "journal" or type(level_id) is not int or not 0 <= level_id < 2**53:
        raise ValueError("invalid trade")
    base = {"schema": SCHEMA, "symbol": symbol, "source": source, "level_id": level_id, "trading_authorized": False}
    if data.grid_endpoint() is None:
        return {**base, "configured": False, "detail": None}
    found = data.strategy_journal(symbol, "detail", strategy=source.split(":", 1)[1], level_id=level_id).get("detail")
    return {**base, "configured": True, "detail": found if type(found) is dict else None}


FAMILY = re.compile(r"^(UT_(?:POC|LVL)_[0-9A-Z]+|UR_(?:POC|LVL)_[0-9A-Z]+_(?:BOUNCE|BREAK)|BO_(?:BREAK|EATEN)|RV_(?:TURN|GRID))_")


def entry_stats(symbol, source, run):
    """Results of the entries of the run's family by the value of each indicator at the entry (counted by Grid's audit)."""
    data.validate(symbol)
    if _source(source)["kind"] != "journal":
        raise ValueError("invalid source")
    family = FAMILY.match(run or "")
    base = {"schema": SCHEMA, "symbol": symbol, "source": source, "family": family and family[1], "rows": [], "trading_authorized": False}
    if family is None or data.grid_endpoint() is None:
        return base
    rows = data.strategy_journal(symbol, "entry-stats", strategy=source.split(":", 1)[1], family=family[1]).get("rows")
    return {**base, "rows": [r for r in rows or [] if type(r) is dict and isinstance(r.get("feature"), str)]}


def configs(symbol, source, name):
    """The record of one researched strategy and every setting of it that was tried."""
    data.validate(symbol)
    if _source(source)["kind"] != "journal" or not re.fullmatch(r"[A-Z0-9_]{1,40}", name or ""):
        raise Refused("invalid strategy")
    base = {"schema": SCHEMA, "symbol": symbol, "source": source, "name": name, "record": None, "rows": [], "trading_authorized": False}
    if data.grid_endpoint() is None:
        return base
    found = data.strategy_journal(symbol, "configs", strategy=source.split(":", 1)[1], name=name)
    record = found.get("record")
    return {**base, "record": record if type(record) is dict else None,
            "rows": [r for r in found.get("rows") or [] if type(r) is dict and isinstance(r.get("config"), str)]}


def globe(symbol, layer=None):
    """Fields of mathematics as layers on one sphere, counted by the math side (``globe``)."""
    data.validate(symbol)
    found = data.globe(symbol, layer)
    if found.get("trading_authorized") is not False:
        raise data.GridUnavailable("globe without trading_authorized=false")
    record = found.get("record")
    return {"schema": SCHEMA, "symbol": symbol, "record": record if type(record) is dict else None, "trading_authorized": False, "execution_authority": False}


def rating(symbol):
    """What an account of 1,000 USDT became under every setting that was tried: one record, counted by the math side."""
    data.validate(symbol)
    base = {"schema": SCHEMA, "symbol": symbol, "record": None, "trading_authorized": False, "execution_authority": False}
    found = data.account_rating(symbol)
    if found.get("trading_authorized") is not False:
        raise data.GridUnavailable("rating without trading_authorized=false")
    record = found.get("record")
    return {**base, "record": record if type(record) is dict else None}


def designed(symbol):
    """The strategies built from what had worked before 2024, and their portfolio: one record, counted by the math side."""
    data.validate(symbol)
    found = data.designed(symbol)
    if found.get("trading_authorized") is not False:
        raise data.GridUnavailable("designed without trading_authorized=false")
    record = found.get("record")
    return {"schema": SCHEMA, "symbol": symbol, "record": record if type(record) is dict else None, "trading_authorized": False, "execution_authority": False}


def engine(symbol):
    """The page «Матаппарат»: the engine's own map, its hypotheses, the learning model, the verdicts of all strategies."""
    data.validate(symbol)
    base = {"schema": SCHEMA, "symbol": symbol, "trading_authorized": False, "execution_authority": False, "configured": data.grid_endpoint() is not None,
            "engine": None, "journals": [], "models": [], "learning": [], "lesson": None}
    if not base["configured"]:
        return base
    found = data.strategy_journal(symbol, "records")
    if found.get("trading_authorized") is not False:
        raise data.GridUnavailable("records without trading_authorized=false")
    record = lambda strategy, name: data.strategy_journal(symbol, "configs", strategy=strategy, name=name).get("record")    # noqa: E731
    return {**base, "engine": record("math_hypotheses", "ENGINE"), "journals": found.get("journals") or [], "models": found.get("models") or [],
            "lesson": record("learned_filter", "TAUGHT"),
            "learning": [r for r in (record("learned_filter", n) for n in ("PORTFOLIO_ONE", "PORTFOLIO_ONE_MOVING")) if type(r) is dict]}


LAYER_NAMES = ("levels", "reactions", "signals", "walls", "patterns")


def layers(symbol, start_ms, end_ms, names):
    """Chart layers of one window from Grid (``/market/v1/chart-layers``)."""
    data.validate(symbol)
    if start_ms is None or end_ms is None:
        raise Refused("start_ms and end_ms required")
    start_ms, end_ms = _window(start_ms, end_ms)
    wanted = [x for x in (names or "").split(",") if x]
    if any(x not in LAYER_NAMES for x in wanted) or len(wanted) > len(LAYER_NAMES):
        raise Refused("unknown layer")
    if data.grid_endpoint() is None:
        return {"schema": "grid.chart-layers.v1", "configured": False, "layers": {}, "trading_authorized": False}
    body = data.grid_get("chart-layers", symbol=symbol, start_ms=start_ms, end_ms=end_ms,
                         layers=",".join(dict.fromkeys(wanted)), limit=1000)
    if body.get("trading_authorized") is not False:
        raise data.GridUnavailable("chart layers without trading_authorized=false")
    return body
