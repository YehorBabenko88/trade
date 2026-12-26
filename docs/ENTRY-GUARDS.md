# Контроль входов стратегий (entry guards)

Задача: убедиться, что код стратегии **действительно входит по своим условиям** — уровень был и был
известен до сигнала, пробой был закрытием, объём/дельта были, заявка исполнена после сигнала и не по
цене сигнала, тейк-профит даёт ≥ 1 % чистыми, стоп за структурой, одна позиция за раз.

## Как устроено

* `math/python/math_backtest/research/entry_guard.py` — независимая проверка. Каждая стратегия
  получает **контракт**: список именованных предусловий. `verify(entries, market, contract)`
  пересчитывает каждое условие **только из рыночных данных** (минуты, buy/sell-объём, OI/фандинг,
  минутные строки стакана), а не из кода стратегии, и даёт для каждой сделки статус:
  * `PASS` — данные показывают, что условие выполнено;
  * `FAIL` — данные показывают, что не выполнено (с примером: время, цена, что ожидалось, что видно);
  * `UNKNOWN_NO_DATA` — нужных данных нет (нет строк стакана, бар неполный, нет разбивки buy/sell…).
    **UNKNOWN никогда не считается PASS** и показывается отдельно.
* Вердикт по стратегии (по заявленным условиям):
  * «найдены нарушения» (`VIOLATIONS`) — хоть одно условие нарушено хоть у одной сделки;
  * «входы соответствуют условиям» (`MATCH`) — нарушений нет и каждое условие проверено
    не менее чем у 50 % сделок;
  * «недостаточно данных для проверки» (`INSUFFICIENT_DATA`) — иначе.
* Условия с пометкой **политика** — правила проекта, а не заявление самой стратегии
  (TP ≥ 1 % чистыми там, где стратегия его не заявляет; заявка не позже минуты после сигнала;
  нет дыры в данных за 20 баров до сигнала). У них отдельный вердикт `policy_verdict`.
* `math/python/math_backtest/research/entry_contracts.py` — контракты всех стратегий, у каждого
  условия ссылка `файл:строки` на код, откуда взято условие.
* `math/scripts/strategy_audit/run_guards.py` — раннер: делает сделки кодом аудита
  (`signals`, `levels`, `engine`, микроагенты, `poc_reversion`, `rule_replay`) ровно как их раннеры,
  проверяет контракты и пишет `entry-guards.json` (для Terminan/Grid) и короткий `entry-guards.md`.
* `math/scripts/strategy_audit/cache_minutes.py` — адаптер: минутные CSV публичного архива сделок
  Bybit → `minutes.npz` в формате `data.load` (OI, premium, ratio, funding = NaN).
* Grid: `GET /research/v1/entry-guards?symbol=BTCUSDT[&details=false]` (read-токен) отдаёт
  последний отчёт из `ENTRY_GUARD_REPORT_DIR/<SYMBOL>/entry-guards.json` (или
  `ENTRY_GUARD_REPORT_DIR/entry-guards.json`, если в нём этот символ). Без БД и миграций; файл
  ≤ 16 МБ, ≤ 500 стратегий, ≤ 5 примеров на условие; `trading_authorized` всегда `false`.

## Как запустить на LS5

```bash
cd math/scripts
# минуты из БД (если ещё нет): POSTGRES_DSN=... python -m strategy_audit.data export D:/audit BTCUSDT
python -m strategy_audit.run_guards all D:/audit --symbol BTCUSDT --out D:/audit/guards/BTCUSDT
# по частям: scalp | levels | micro | poc | rules | book (после `run_book features`)
python -m strategy_audit.run_guards levels D:/audit --out D:/audit/guards/BTCUSDT
# сделки журнала (legacy_grid, density_bounce, book_tape_scalp, volatility_harvest, poc_reversion):
POSTGRES_DSN=... python -m strategy_audit.run_guards journal-export D:/audit/journal.csv BTCUSDT
python -m strategy_audit.run_guards journal D:/audit D:/audit/journal.csv --out D:/audit/guards/BTCUSDT
```

`all` и `journal` дополняют один и тот же отчёт. Сделки по плотностям и сквизам внутри минуты по минутным строкам
не проверить — их сверяет с записанным стаканом, сообщение за сообщением, отдельная выборочная проверка:

```bash
python -m strategy_audit.guard_book <каталог ZIP стакана> D:/audit/journal.csv D:/audit/guard-book.json 12
```

Если в `D:/audit/book-minutes/` есть дни стакана (`strategy_audit.books`), проверки стен
(`wall_present`, `wall_eaten`, `wall_pulled`) получают данные; без них — `UNKNOWN_NO_DATA`.
Чтобы Grid показывал отчёт: `ENTRY_GUARD_REPORT_DIR=D:/audit/guards` в `.env` координатора.

Публичный кэш (как прогнано здесь):

```bash
python -m strategy_audit.cache_minutes <кэш>/bybit/minute1m/BTCUSDT <dir>/BTCUSDT
python -m strategy_audit.run_guards all <dir>/BTCUSDT --symbol BTCUSDT --out <dir>/report/BTCUSDT
```

## Что найдено на кэше Bybit (6 инструментов, 1m)

Данные: BTCUSDT 2025-11-01…2026-11-30 (241 день с пропусками, в т.ч. дыра 2025-11-05…2026-04-07),
ETH/SOL/XRP/DOGE/BNB 2026-04-08…2026-11-30 (237 дней). Агрегированные сделки: OHLC, buy/sell,
число сделок, POC минуты. Стакана, OI и фандинга нет: проверки стен — `UNKNOWN`, фандинг в
движке не платится (цель всё равно планирует 1 bp за расчёт). Всего проверено ≈ 457 тыс. входов. Уровневые стратегии — на 5 символах: у BNB `levels.Levels` падает (находка 5).

| Стратегия (все ТФ/семейства, 6 символов) | Входов | Заявленные условия | Политика |
|---|---:|---|---|
| SWEEP_RECLAIM 5m/15m/1h/4h | 16 536 | 0 нарушений, все 24 прогона «соответствуют» | заявка через сутки после сигнала: 1; дыра в 20 барах до сигнала: 992 |
| BREAKOUT_RETEST_VOLUME | 9 302 | 0 нарушений (уровень, пробой закрытием, ретест, объём ≥ 1,2×, стоп) | дыра до сигнала: 437 |
| VOL_EXPANSION_CONTINUATION | 13 439 | 0 нарушений (ранг ATR, объём ≥ 1,35×, тело ≥ 0,5 ATR) | дыра до сигнала: 570 |
| POC_RECLAIM | 9 110 | **6 нарушений**: POC «прошлого дня» взят у дня, которого нет в данных | **71 %** входов не пересекают POC объёмного профиля прошлого дня; дыра: 790 |
| LEVEL_BREAKOUT (9 семейств × 3 фильтра) | 123 510 | **level_present 216** (все — `period_1w`), **первое закрытие за уровнем 16** | дыра: 2 056 |
| LEVEL_FALSE_BREAKOUT | 82 676 | **level_present 199** (все — `period_1w`) | дыра: 1 884 |
| LEVEL_RETEST | 44 116 | **level_present 53** (все — `period_1w`) | дыра: 570 |
| микроагенты DELTA/VOLUME/MICRO (15m, 1h) | 8 216 | 0 нарушений (робастный z ≥ 3 по направлению) | TP ≥ 1 % нет ни у одного входа (удержание 1 бар, без цели): 100 % |
| poc_reversion 2.0 ALL/FLOW (настоящий код стратегии) | 147 729 | 0 нарушений (цель — нетронутый POC минуты, вход по OPEN + 3 bp, TP ≥ 1 %, FLOW-дельта) | — ; у BNB 60 % `UNKNOWN` (пропуски минут между уровнем и входом) |
| rule_replay: правило по умолчанию (недельный уровень + дельта 5м) | 1 997 | 0 нарушений (when пересчитан на минуте сигнала) | — |
| rule_replay: Smart Money по умолчанию | 94 | 0 нарушений (первый ретест зоны, стоп за зоной, TP ≥ пола) | — |

Что из этого следовало и как исправлено (каждое исправление закрыто тестом, который падает на прежнем коде):

1. **Недели начинались в четверг.** `data.resample` теперь делит время на недели с понедельника 00:00 UTC;
   уровни `period_1w` — экстремумы календарных недель.
2. **POC «прошлого» дня после дыры.** `signals.previous_day` берёт профиль только дня `t // DAY - 1` и только
   если этот день сохранён целиком; иначе сделки нет.
3. **POC_RECLAIM торговал POC_PROXY.** `signals.day_profiles` строит объёмный профиль дня по минутам (корзины
   0,1 %), стратегия входит и ставит стоп по нему. Условие `poc_profile_reclaimed` теперь заявленное, а не политика.
   Тот же профиль используют конфлюэнс уровней и каталог признаков.
4. **Пробой во время прогрева ATR.** Уровень, закрытый насквозь до появления ATR(20), считается пробитым и
   событий больше не даёт.
5. **Падение на семействе без событий.** Пустая таблица событий обрабатывается, `Levels(m)` строится.
6. **Сигнал исполнялся после дыры.** `engine.simulate(…, history=…)` отбрасывает сигнал, если следующей минуты
   нет или в 20 барах до него есть дыра; все раннеры аудита передают это требование.
7. **Шаблоны и микроагенты без цели** помечены как статистика событий (`kind = event_statistics`), а не стратегии:
   у них нет тейк-профита, сравнивать их со стратегиями нельзя.
8. **Два запуска затирали отчёт друг друга.** `all` и `journal` пишут в один `entry-guards.json`; теперь каждый
   запуск заменяет только свои части отчёта, если минуты те же.
9. **Пять шаблонов стакана не проверялись вовсе**: контракты были, запуска не было. Добавлена часть `book`.
10. **`legacy_grid`: уровень неполного периода.** История начинается посреди часа, дня и месяца, а их остаток
    считался завершённым периодом. Такой период больше не даёт уровней. Старые записи журнала не переписаны.
11. **`volatility_harvest`, сетка: цена, которой не было.** После тейка заявка ставилась заново и там, где рынок уже
    ушёл за её цену, и «исполнялась» по ней. Теперь заявка ждёт, пока рынок вернётся. Старые записи не переписаны.
12. **Ложные нарушения `poc_reversion` в журнале.** Стратегия входит по первой сделке минуты (архив сделок), а
    проверка брала открытие биржевой свечи, то есть закрытие прошлой минуты. `journal-export` теперь сохраняет рядом и минуты
    архива (`tape.npz`); без них такая цена — `UNKNOWN`.
13. **Проверка журнала не заканчивалась** на миллионах сделок: для каждой копировались все минуты истории.

<!-- ls5 -->
### Вся история BTCUSDT на ПК LS5 (март 2020 — декабрь 2026, стакан с 18.01.2023)

| Что проверено | Входов | Нарушения заявленных условий | Чего не хватило |
|---|---:|---|---|
| Скальп-генераторы, 4 правила × 4 ТФ | 79 000 | нет | дельта у `POC_RECLAIM`: 1 812 |
| Уровни: пробой, ложный пробой, ретест, отскок, 108 прогонов | 568 214 | нет | дельта: 6 243; объём: 18 |
| Шаблоны по стакану, 5 шаблонов | 112 774 | нет | отдельные уровни вне набора свингов |
| Микроагенты | 12 125 | нет (тейка нет: это статистика событий) | — |
| Правила `rule_replay` | 5 629 | нет | — |
| `poc_reversion` 2.0, журнал | 231 392 | нет | — |
| `density_bounce` 2.0, журнал | 974 352 | нет | стена не подтверждена минутными данными: 294 225 |
| `book_tape_scalp` 2.0, журнал | 3 074 | нет | нет дельты: 1 573 |
| `legacy_grid` 1.0, журнал | 2 184 786 | **65**: уровень неполного часа (30), месяца (20) или года (15) в начале истории (находка 10) | 68 |
| `volatility_harvest` 2.0, журнал | 481 011 | **97**: заявка исполнена по цене, которой не было (находка 11) | 22 |

Оставшиеся 65 и 97 — старые записи журнала, сделанные до исправления; код исправлен, записи не переписаны.

`density_bounce` и `book_tape_scalp` дополнительно проверены по каждому сообщению стакана (`guard_book`) на 12 днях:
6 920 и 51 сделка, нарушений нет. У 1 742 сделок плотность впереди стояла дальше записанных уровней стакана, это условие для них не проверено. Три дня из 12 выбраны потому, что там много сделок, которые минутные данные подтвердить не могли.
<!-- /ls5 -->

Ограничения проверок (что проверяется только как необходимое условие):
* BREAKOUT_RETEST_VOLUME: тренд BOS/CHOCH не проверяется, только «свинг закрыт насквозь ≤ 20 баров
  назад»; SWEEP_RECLAIM: проверяется «любой не закрытый насквозь свинг», генератор берёт последний.
* Микроагенты: рефрактерность не моделируется (|z| ≥ 3 — необходимое условие).
* `rule_replay`: поля стакана (`book_imbalance`, `book_spread`) — `UNKNOWN`.
* Условия, проверенные по более грубым данным, чем видела стратегия (плотность внутри минуты, уровень вне набора
  свингов), могут быть только подтверждены: несовпадение — `UNKNOWN`, а не нарушение.
* Тесты (`math/tests/backtest/research/test_entry_guard.py`) требуют numpy; в окружении тестов
  math без numpy они пропускаются (как и существующие тесты `strategy_audit`).

## Контракты стратегий

Контракты скальп-генераторов приведены для 15m (для других ТФ — те же условия с другим `tf`),
уровневых стратегий — для семейства `swing_1h` (для остальных меняются ТФ уровня и бара наблюдения),
микроагентов — для 1h. Ко всем прогонам раннер добавляет политики `fill_not_stale` и (для баровых
стратегий) `no_hole_before_signal`.

#### SWEEP_RECLAIM/15m

Снятие ликвидности за подтверждённым свингом и возврат: тень за уровнем, закрытие обратно.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `sweep_then_reclaim` | `sweep_then_reclaim` | бар сигнала проколол подтверждённый (2 бара с каждой стороны) свинг против сделки и закрылся обратно; свинг не был закрыт насквозь после подтверждения | `math/scripts/strategy_audit/signals.py:75-108,111-115; math/python/math_backtest/research/scalp_entries.py:60-79` |
| `sl_beyond_structure` | `sl_beyond_structure` | стоп за экстремумом бара снятия | `math/scripts/strategy_audit/signals.py:114,206-211; math/python/math_backtest/research/scalp_entries.py:71-73` |
| `signal_known_before_fill` | `signal_known_before_fill` | сигнал известен на закрытии бара, заявка исполняется по OPEN следующей минуты, не по цене сигнала | `math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | тейк-профит даёт ≥ 1 % чистыми после комиссий, проскальзывания и фандинга | `math/scripts/strategy_audit/engine.py:10-16` |
| `no_overlap` | `no_overlap` | одна позиция за раз на стратегию | `math/scripts/strategy_audit/engine.py:19-20` |

#### BREAKOUT_RETEST_VOLUME/15m

Пробой свинга закрытием (BOS), затем ретест уровня с объёмом ≥ 1,2× в течение 20 баров.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `level_present` | `level_present` | уровень — подтверждённый свинг, известный до сигнала (цена уровня совпадает с найденным свингом) | `math/scripts/strategy_audit/signals.py:75-108,136-143; math/python/math_backtest/research/scalp_entries.py:82-88` |
| `breakout_close_beyond` | `breakout_close_beyond` | свинг впервые закрыт насквозь не раньше чем за 20 баров до ретеста (тренд BOS/CHOCH не проверяется) | `math/scripts/strategy_audit/signals.py:92-94,100-102,136-139; math/python/math_backtest/research/scalp_entries.py:87-92` |
| `retest_touch` | `retest_touch` | бар сигнала коснулся уровня (допуск 0,15 %) и закрылся за ним | `math/scripts/strategy_audit/signals.py:118-133; math/python/math_backtest/research/scalp_entries.py:93-95` |
| `volume_spike` | `volume_spike` | объём бара ≥ 1,2× среднего 19 предыдущих | `math/scripts/strategy_audit/signals.py:63-72,130; math/python/math_backtest/research/scalp_entries.py:96-97` |
| `sl_beyond_structure` | `sl_beyond_structure` | стоп за пробитым уровнем | `math/scripts/strategy_audit/signals.py:206-211; math/python/math_backtest/research/scalp_entries.py:100` |
| `signal_known_before_fill` | `signal_known_before_fill` | сигнал известен на закрытии бара, заявка исполняется по OPEN следующей минуты, не по цене сигнала | `math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | тейк-профит даёт ≥ 1 % чистыми после комиссий, проскальзывания и фандинга | `math/scripts/strategy_audit/engine.py:10-16` |
| `no_overlap` | `no_overlap` | одна позиция за раз на стратегию | `math/scripts/strategy_audit/engine.py:19-20` |

#### VOL_EXPANSION_CONTINUATION/15m

Расширение волатильности: ранг ATR ≥ 0,6, объём ≥ 1,35×, тело ≥ 0,5 ATR — вход по ходу бара.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `volatility_rank` | `volatility_rank` | ATR(20) бара в верхних 40 % последних 252 значений | `math/scripts/strategy_audit/signals.py:48-60,63-72,146-149; math/python/math_backtest/research/scalp_entries.py:119` |
| `volume_spike` | `volume_spike` | объём бара ≥ 1,35× среднего 19 предыдущих | `math/scripts/strategy_audit/signals.py:70-72,149; math/python/math_backtest/research/scalp_entries.py:119` |
| `body_atr` | `body_atr` | тело бара ≥ 0,5 ATR и направлено по сделке | `math/scripts/strategy_audit/signals.py:148-151; math/python/math_backtest/research/scalp_entries.py:120-122` |
| `sl_beyond_structure` | `sl_beyond_structure` | стоп за экстремумом бара сигнала | `math/scripts/strategy_audit/signals.py:151,206-211; math/python/math_backtest/research/scalp_entries.py:124-125` |
| `signal_known_before_fill` | `signal_known_before_fill` | сигнал известен на закрытии бара, заявка исполняется по OPEN следующей минуты, не по цене сигнала | `math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | тейк-профит даёт ≥ 1 % чистыми после комиссий, проскальзывания и фандинга | `math/scripts/strategy_audit/engine.py:10-16` |
| `no_overlap` | `no_overlap` | одна позиция за раз на стратегию | `math/scripts/strategy_audit/engine.py:19-20` |

#### POC_RECLAIM/15m

Возврат через POC прошлого дня закрытием, дельта бара не против сделки.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `poc_profile_reclaimed` | `poc_reclaimed` | закрытие пересекло в сторону сделки POC объёмного профиля именно прошлого дня (минуты, корзины 0,1 %) | `math/scripts/strategy_audit/signals.py:155-203; math/python/math_backtest/research/scalp_entries.py:138-143` |
| `delta_sign` | `delta_sign` | дельта бара по сделке (неизвестная дельта генератором не отклоняется → здесь UNKNOWN) | `math/scripts/strategy_audit/signals.py:201-202; math/python/math_backtest/research/scalp_entries.py:145-148` |
| `sl_beyond_structure` | `sl_beyond_structure` | стоп за POC прошлого дня | `math/scripts/strategy_audit/signals.py:203,206-211; math/python/math_backtest/research/scalp_entries.py:153-154` |
| `signal_known_before_fill` | `signal_known_before_fill` | сигнал известен на закрытии бара, заявка исполняется по OPEN следующей минуты, не по цене сигнала | `math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | тейк-профит даёт ≥ 1 % чистыми после комиссий, проскальзывания и фандинга | `math/scripts/strategy_audit/engine.py:10-16` |
| `no_overlap` | `no_overlap` | одна позиция за раз на стратегию | `math/scripts/strategy_audit/engine.py:19-20` |

#### LEVEL_BREAKOUT/swing_1h/none

LEVEL_BREAKOUT на уровнях swing_1h (бары наблюдения 60m)

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `level_present` | `level_present` | уровень — подтверждённый свинг 60m, известный до сигнала | `math/scripts/strategy_audit/levels.py:6,48-60,180-195` |
| `breakout_close_beyond` | `breakout_close_beyond` | бар сигнала — первое закрытие за уровнем (предыдущее закрытие по эту сторону) | `math/scripts/strategy_audit/levels.py:8-9,77-109` |
| `sl_beyond_structure` | `sl_beyond_structure` | стоп за уровнем | `math/scripts/strategy_audit/run_levels.py:33-39` |
| `signal_known_before_fill` | `signal_known_before_fill` | сигнал известен на закрытии бара, заявка исполняется по OPEN следующей минуты, не по цене сигнала | `math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | тейк-профит даёт ≥ 1 % чистыми после комиссий, проскальзывания и фандинга | `math/scripts/strategy_audit/engine.py:10-16` |
| `no_overlap` | `no_overlap` | одна позиция за раз на стратегию | `math/scripts/strategy_audit/engine.py:19-20` |

#### LEVEL_FALSE_BREAKOUT/swing_1h/none

LEVEL_FALSE_BREAKOUT на уровнях swing_1h (бары наблюдения 60m)

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `level_present` | `level_present` | уровень — подтверждённый свинг 60m, известный до сигнала | `math/scripts/strategy_audit/levels.py:6,48-60,180-195` |
| `sweep_then_reclaim` | `sweep_then_reclaim` | уровень проколот на баре сигнала или за 3 бара до него, бар сигнала закрылся обратно | `math/scripts/strategy_audit/levels.py:11-12,110-123,137-140` |
| `sl_beyond_structure` | `sl_beyond_structure` | стоп за уровнем и экстремумом прокола | `math/scripts/strategy_audit/run_levels.py:33-39` |
| `signal_known_before_fill` | `signal_known_before_fill` | сигнал известен на закрытии бара, заявка исполняется по OPEN следующей минуты, не по цене сигнала | `math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | тейк-профит даёт ≥ 1 % чистыми после комиссий, проскальзывания и фандинга | `math/scripts/strategy_audit/engine.py:10-16` |
| `no_overlap` | `no_overlap` | одна позиция за раз на стратегию | `math/scripts/strategy_audit/engine.py:19-20` |

#### LEVEL_RETEST/swing_1h/none

LEVEL_RETEST на уровнях swing_1h (бары наблюдения 60m)

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `level_present` | `level_present` | уровень — подтверждённый свинг 60m, известный до сигнала | `math/scripts/strategy_audit/levels.py:6,48-60,180-195` |
| `breakout_close_beyond` | `breakout_close_beyond` | раньше было закрытие за уровнем (удержанный пробой) | `math/scripts/strategy_audit/levels.py:15-16,124-135` |
| `retest_touch` | `retest_touch` | бар сигнала вернулся к уровню на 0,1 ATR и закрылся за ним | `math/scripts/strategy_audit/levels.py:15-16,127-132` |
| `sl_beyond_structure` | `sl_beyond_structure` | стоп за уровнем | `math/scripts/strategy_audit/run_levels.py:33-39` |
| `signal_known_before_fill` | `signal_known_before_fill` | сигнал известен на закрытии бара, заявка исполняется по OPEN следующей минуты, не по цене сигнала | `math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | тейк-профит даёт ≥ 1 % чистыми после комиссий, проскальзывания и фандинга | `math/scripts/strategy_audit/engine.py:10-16` |
| `no_overlap` | `no_overlap` | одна позиция за раз на стратегию | `math/scripts/strategy_audit/engine.py:19-20` |

#### LEVEL_BOUNCE/swing_1h/none

LEVEL_BOUNCE на уровнях swing_1h (бары наблюдения 60m)

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `level_present` | `level_present` | уровень — подтверждённый свинг 60m, известный до сигнала | `math/scripts/strategy_audit/levels.py:6,48-60,180-195` |
| `touch_without_pierce` | `touch_without_pierce` | бар сигнала подошёл к уровню на 0,1 ATR и не проколол его | `math/scripts/strategy_audit/levels.py:14-15,133-140` |
| `sl_beyond_structure` | `sl_beyond_structure` | стоп за уровнем | `math/scripts/strategy_audit/run_levels.py:33-39` |
| `signal_known_before_fill` | `signal_known_before_fill` | сигнал известен на закрытии бара, заявка исполняется по OPEN следующей минуты, не по цене сигнала | `math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | тейк-профит даёт ≥ 1 % чистыми после комиссий, проскальзывания и фандинга | `math/scripts/strategy_audit/engine.py:10-16` |
| `no_overlap` | `no_overlap` | одна позиция за раз на стратегию | `math/scripts/strategy_audit/engine.py:19-20` |

#### micro:MICRO_UP/60m

Микроагенты: робастный z (медиана/MAD последних 600 баров) ≥ 3; MICRO_* — два агента сразу. Статистика событий, не стратегия.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `robust_z` | `robust_z` | возбуждение агента \|z\| ≥ 3 с направлением сделки (рефрактерность не проверяется — проверяется необходимое условие) | `grid/grid/micro_agents.py:19-49,63-67,92-110; math/scripts/strategy_audit/run_templates.py:135-153` |
| `signal_known_before_fill` | `signal_known_before_fill` | вход по OPEN минуты после закрытия бара | `math/scripts/strategy_audit/run_templates.py:127-131; math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` (политика) | `tp_net_ge_1pct` | у статистики событий нет тейк-профита: удержание один бар | `math/scripts/strategy_audit/run_templates.py:127-131` |
| `no_overlap` | `no_overlap` | одна позиция за раз | `math/scripts/strategy_audit/engine.py:19-20` |

#### micro:MICRO_DOWN/60m

Микроагенты: робастный z (медиана/MAD последних 600 баров) ≥ 3; MICRO_* — два агента сразу. Статистика событий, не стратегия.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `robust_z` | `robust_z` | возбуждение агента \|z\| ≥ 3 с направлением сделки (рефрактерность не проверяется — проверяется необходимое условие) | `grid/grid/micro_agents.py:19-49,63-67,92-110; math/scripts/strategy_audit/run_templates.py:135-153` |
| `signal_known_before_fill` | `signal_known_before_fill` | вход по OPEN минуты после закрытия бара | `math/scripts/strategy_audit/run_templates.py:127-131; math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` (политика) | `tp_net_ge_1pct` | у статистики событий нет тейк-профита: удержание один бар | `math/scripts/strategy_audit/run_templates.py:127-131` |
| `no_overlap` | `no_overlap` | одна позиция за раз | `math/scripts/strategy_audit/engine.py:19-20` |

#### micro:DELTA_UP/60m

Микроагенты: робастный z (медиана/MAD последних 600 баров) ≥ 3; MICRO_* — два агента сразу. Статистика событий, не стратегия.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `robust_z` | `robust_z` | возбуждение агента \|z\| ≥ 3 с направлением сделки (рефрактерность не проверяется — проверяется необходимое условие) | `grid/grid/micro_agents.py:19-49,63-67,92-110; math/scripts/strategy_audit/run_templates.py:135-153` |
| `signal_known_before_fill` | `signal_known_before_fill` | вход по OPEN минуты после закрытия бара | `math/scripts/strategy_audit/run_templates.py:127-131; math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` (политика) | `tp_net_ge_1pct` | у статистики событий нет тейк-профита: удержание один бар | `math/scripts/strategy_audit/run_templates.py:127-131` |
| `no_overlap` | `no_overlap` | одна позиция за раз | `math/scripts/strategy_audit/engine.py:19-20` |

#### micro:DELTA_DOWN/60m

Микроагенты: робастный z (медиана/MAD последних 600 баров) ≥ 3; MICRO_* — два агента сразу. Статистика событий, не стратегия.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `robust_z` | `robust_z` | возбуждение агента \|z\| ≥ 3 с направлением сделки (рефрактерность не проверяется — проверяется необходимое условие) | `grid/grid/micro_agents.py:19-49,63-67,92-110; math/scripts/strategy_audit/run_templates.py:135-153` |
| `signal_known_before_fill` | `signal_known_before_fill` | вход по OPEN минуты после закрытия бара | `math/scripts/strategy_audit/run_templates.py:127-131; math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` (политика) | `tp_net_ge_1pct` | у статистики событий нет тейк-профита: удержание один бар | `math/scripts/strategy_audit/run_templates.py:127-131` |
| `no_overlap` | `no_overlap` | одна позиция за раз | `math/scripts/strategy_audit/engine.py:19-20` |

#### micro:VOLUME_UP/60m

Микроагенты: робастный z (медиана/MAD последних 600 баров) ≥ 3; MICRO_* — два агента сразу. Статистика событий, не стратегия.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `robust_z` | `robust_z` | возбуждение агента \|z\| ≥ 3 с направлением сделки (рефрактерность не проверяется — проверяется необходимое условие) | `grid/grid/micro_agents.py:19-49,63-67,92-110; math/scripts/strategy_audit/run_templates.py:135-153` |
| `signal_known_before_fill` | `signal_known_before_fill` | вход по OPEN минуты после закрытия бара | `math/scripts/strategy_audit/run_templates.py:127-131; math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` (политика) | `tp_net_ge_1pct` | у статистики событий нет тейк-профита: удержание один бар | `math/scripts/strategy_audit/run_templates.py:127-131` |
| `no_overlap` | `no_overlap` | одна позиция за раз | `math/scripts/strategy_audit/engine.py:19-20` |

#### micro:VOLUME_DOWN/60m

Микроагенты: робастный z (медиана/MAD последних 600 баров) ≥ 3; MICRO_* — два агента сразу. Статистика событий, не стратегия.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `robust_z` | `robust_z` | возбуждение агента \|z\| ≥ 3 с направлением сделки (рефрактерность не проверяется — проверяется необходимое условие) | `grid/grid/micro_agents.py:19-49,63-67,92-110; math/scripts/strategy_audit/run_templates.py:135-153` |
| `signal_known_before_fill` | `signal_known_before_fill` | вход по OPEN минуты после закрытия бара | `math/scripts/strategy_audit/run_templates.py:127-131; math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` (политика) | `tp_net_ge_1pct` | у статистики событий нет тейк-профита: удержание один бар | `math/scripts/strategy_audit/run_templates.py:127-131` |
| `no_overlap` | `no_overlap` | одна позиция за раз | `math/scripts/strategy_audit/engine.py:19-20` |

#### legacy_grid 1.0

Уровни HIGH/LOW завершённых периодов; вход лимитом на 0,5 % до уровня, TP 1,5 %, SL 1 %. Данные: journal.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `level_present` | `level_present` | уровень — максимум (HIGH) или минимум (LOW) периода своего таймфрейма, завершённого до входа | `math/python/math_backtest/strategies/builtin/legacy_grid.py:77-88; math/python/math_backtest/strategies/builtin/legacy_grid.py:112-125` |
| `signal_known_before_fill` | `signal_known_before_fill` | вход по триггеру внутри минуты или по OPEN, если открылась за ним | `math/python/math_backtest/strategies/builtin/legacy_grid.py:165-186` |
| `tp_net_ge_1pct` (политика) | `tp_net_ge_1pct` | TP 1,5 % от входа минус taker ×2 (стратегия сама 1 % не заявляет) | `math/python/math_backtest/strategies/builtin/legacy_grid.py:5-10,123-124` |
| `no_overlap` | `no_overlap` | одна позиция на уровень (группа — уровень) | `math/python/math_backtest/strategies/builtin/legacy_grid.py:113,126` |

#### density_bounce 2.0

Плотность ≥ 500 тыс. USD в 5 bp от лучшей цены, стоит ≥ 5/60 с; лимит на тик перед ней. Данные: book.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `wall_present` | `wall_present` | стена на стороне входа ≥ 500 тыс. USD у уровня входа (строка стакана минутой раньше — приближение) | `math/python/math_backtest/density_bounce.py:51-52,201-234` |
| `signal_known_before_fill` | `signal_known_before_fill` | лимит исполнен, когда противоположная лучшая цена стакана дошла до него (минута видит только сделки; точно — guard_book) | `math/python/math_backtest/density_bounce.py:237-246` |
| `sl_beyond_structure` | `sl_beyond_structure` | стоп в 5 bp за плотностью | `math/python/math_backtest/density_bounce.py:229-231` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | TP100/150/200 bp чистыми после двух maker-комиссий | `math/python/math_backtest/density_bounce.py:17-18,232-233` |
| `no_overlap` | `no_overlap` | одна заявка на вариант (strict) | `math/python/math_backtest/density_bounce.py:214-215` |

#### book_tape_scalp 2.0

Пробой/отскок/ретест структурного уровня, лента ≥ 20 % дисбаланса, стакан ≥ 10 % в ту же сторону. Стоп стратегии — фиксированные 0,5 % от входа; место за структурой она не заявляет. Данные: book.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `level_present` | `level_present` | уровень известен до сигнала (доступен с level_start) | `math/python/math_backtest/tape_scalp.py:158-162` |
| `delta_sign` | `delta_sign` | дельта минуты до входа ≥ 20 % по сделке (стратегия смотрит 5 с ленты: минута может подтвердить, но не опровергнуть) | `math/python/math_backtest/tape_scalp.py:82-87,201` |
| `wall_present` | `wall_present` | стакан ≥ 10 % в сторону сделки (нужны строки стакана) | `math/python/math_backtest/tape_scalp.py:203-210` |
| `signal_known_before_fill` | `signal_known_before_fill` | вход через 100 мс по лучшей цене + 2 bp (внутри минуты; 5 bp — допустимый спред) | `math/python/math_backtest/tape_scalp.py:134-141` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | цель — уровень, дающий ≥ 1 % чистыми | `math/python/math_backtest/tape_scalp.py:31-34,212-214` |
| `sl_beyond_structure` (политика) | `sl_beyond_structure` | стоп за уровнем; стратегия ставит его на 0,5 % от входа | `math/python/math_backtest/tape_scalp.py:148` |
| `no_overlap` | `no_overlap` | одна позиция на вариант | `math/python/math_backtest/tape_scalp.py:201` |

#### volatility_harvest 2.0

SPIKE: лимит на k·σ от прошлого закрытия, цель — возврат половины/всего хода; GRID: сетка вокруг якоря. limit_away относится только к SPIKE_* (см. JOURNAL_PARTS). Данные: journal.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `signal_known_before_fill` | `signal_known_before_fill` | лимит исполнен внутри минуты | `math/python/math_backtest/volatility_harvest.py:207-216` |
| `limit_away` | `limit_away` | SPIKE: лимит ≥ 2·MIN_STEP = 0,2 % от прошлого закрытия | `math/python/math_backtest/volatility_harvest.py:37,203-209` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | цель не ближе least_target (≥ 1 % чистыми) | `math/python/math_backtest/volatility_harvest.py:87-90,110-122,214` |
| `no_overlap` | `no_overlap` | одна позиция на сторону (SPIKE) или на линию сетки (GRID) | `math/python/math_backtest/volatility_harvest.py:208` |

#### poc_reversion 2.0

Возврат к POC закрытой минуты: цель — ближайший нетронутый POC, дающий ≥ 1 % чистыми.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `signal_known_before_fill` | `signal_known_before_fill` | решение по закрытию прошлой минуты, вход по OPEN этой минуты + 2 bp | `math/python/math_backtest/poc_reversion.py:132-138,62` |
| `poc_level_untouched` | `poc_level_untouched` | цель — POC минуты, сформированной до входа, моложе 7 дней, к которому цена не возвращалась (и не перепрыгивала гэпом) | `math/python/math_backtest/poc_reversion.py:14,20-51,133,144-145` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | цель не ближе target_price (≥ 1 % чистыми) | `math/python/math_backtest/poc_reversion.py:45-51` |
| `no_overlap` | `no_overlap` | одна позиция на вариант | `math/python/math_backtest/poc_reversion.py:134-138` |

#### book.breakout_eaten/5m/wall

Пробой уровня закрытием после того, как агрессоры съели встречную ликвидность. Данные: book.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `level_present` | `level_present` | уровень в 1 ATR от прошлого закрытия | `math/python/math_research_methods/nodes/book.py:213-217` |
| `delta_sign` | `delta_sign` | покупки > продаж для лонга | `math/python/math_research_methods/nodes/book.py:218-219` |
| `wall_eaten` | `wall_eaten` | встречная стена потеряла ≥ 50 % и цена до неё дошла | `math/python/math_research_methods/nodes/book.py:226-231` |
| `signal_known_before_fill` | `signal_known_before_fill` | сигнал известен на закрытии бара, заявка исполняется по OPEN следующей минуты, не по цене сигнала | `math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | тейк-профит даёт ≥ 1 % чистыми после комиссий, проскальзывания и фандинга | `math/python/math_backtest/research/book_strategies.py:8-13,42-53,84` |
| `no_overlap` | `no_overlap` | одна позиция за раз на стратегию | `math/scripts/strategy_audit/engine.py:19-20` |

#### book.false_breakout/5m/wall

Возврат за уровень после того, как ликвидность, нёсшую пробой, сняли. Данные: book.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `level_present` | `level_present` | уровень в 1 ATR | `math/python/math_research_methods/nodes/book.py:247-255` |
| `wall_pulled` | `wall_pulled` | стена потеряла ≥ 50 % без касания ценой | `math/python/math_research_methods/nodes/book.py:263-264` |
| `signal_known_before_fill` | `signal_known_before_fill` | сигнал известен на закрытии бара, заявка исполняется по OPEN следующей минуты, не по цене сигнала | `math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | тейк-профит даёт ≥ 1 % чистыми после комиссий, проскальзывания и фандинга | `math/python/math_backtest/research/book_strategies.py:8-13,42-53,84` |
| `no_overlap` | `no_overlap` | одна позиция за раз на стратегию | `math/scripts/strategy_audit/engine.py:19-20` |

#### book.absorption/5m/wall

Крупная дельта агрессора в стоящую ликвидность при неизменной цене. Данные: book.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `absorbed_delta` | `absorbed_delta` | дельта против сделки ≥ 2× средней за 20 баров, тело ≤ 0,3 ATR | `math/python/math_research_methods/nodes/book.py:267-283` |
| `wall_present` | `wall_present` | стена держится (≥ 80 % осталось) | `math/python/math_research_methods/nodes/book.py:290-298` |
| `sl_beyond_structure` | `sl_beyond_structure` | стоп за стеной | `math/python/math_research_methods/nodes/book.py:165-177; math/python/math_backtest/research/book_strategies.py:86-94` |
| `signal_known_before_fill` | `signal_known_before_fill` | сигнал известен на закрытии бара, заявка исполняется по OPEN следующей минуты, не по цене сигнала | `math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | тейк-профит даёт ≥ 1 % чистыми после комиссий, проскальзывания и фандинга | `math/python/math_backtest/research/book_strategies.py:8-13,42-53,84` |
| `no_overlap` | `no_overlap` | одна позиция за раз на стратегию | `math/scripts/strategy_audit/engine.py:19-20` |

#### book.level_imbalance_filter/5m/wall

Касание уровня, отфильтрованное дисбалансом стакана у уровня. Данные: book.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `level_present` | `level_present` | закрытие в 0,5 ATR от уровня | `math/python/math_research_methods/nodes/book.py:149-162; math/python/math_backtest/research/book_strategies.py:95-104` |
| `book_imbalance` | `book_imbalance` | стакан в 20 bp наклонён в сторону сделки | `math/python/math_research_methods/nodes/book.py:149-162; math/scripts/strategy_audit/run_book.py:130-138` |
| `signal_known_before_fill` | `signal_known_before_fill` | сигнал известен на закрытии бара, заявка исполняется по OPEN следующей минуты, не по цене сигнала | `math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | тейк-профит даёт ≥ 1 % чистыми после комиссий, проскальзывания и фандинга | `math/python/math_backtest/research/book_strategies.py:8-13,42-53,84` |
| `no_overlap` | `no_overlap` | одна позиция за раз на стратегию | `math/scripts/strategy_audit/engine.py:19-20` |

#### book.density_bounce_level/5m/wall

Стена на уровне (конфлюэнция), ретест зоны и закрытие за ней. Данные: book.

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `wall_present` | `wall_present` | стена на стороне сделки, осталось ≥ 50 % | `math/python/math_research_methods/nodes/book.py:180-191` |
| `level_present` | `level_present` | уровень в 0,5 ATR от стены | `math/python/math_research_methods/nodes/book.py:192-194` |
| `sl_beyond_structure` | `sl_beyond_structure` | стоп за стеной | `math/python/math_research_methods/nodes/book.py:165-177; math/python/math_backtest/research/book_strategies.py:86-94` |
| `signal_known_before_fill` | `signal_known_before_fill` | сигнал известен на закрытии бара, заявка исполняется по OPEN следующей минуты, не по цене сигнала | `math/scripts/strategy_audit/engine.py:5-6` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | тейк-профит даёт ≥ 1 % чистыми после комиссий, проскальзывания и фандинга | `math/python/math_backtest/research/book_strategies.py:8-13,42-53,84` |
| `no_overlap` | `no_overlap` | одна позиция за раз на стратегию | `math/scripts/strategy_audit/engine.py:19-20` |

#### rule:<имя>

Правило rule_replay

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `field_rule` | `field_rule` | условие when правила выполняется на минуте сигнала (поля стакана и SMA — UNKNOWN) | `math/python/math_backtest/rule_replay.py:161-167,383-393` |
| `signal_known_before_fill` | `signal_known_before_fill` | вход по OPEN следующей минуты + 3 bp | `math/python/math_backtest/rule_replay.py:311-313,393` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | TP не ближе min_take_profit_price | `math/python/math_backtest/rule_replay.py:313-325` |
| `no_overlap` | `no_overlap` | одна позиция | `math/python/math_backtest/rule_replay.py:311,383` |

#### rule:smc

Правило rule_replay

| Условие | Проверка | Что заявлено | Источник |
|---|---|---|---|
| `zone_retest` | `zone_retest` | первый ретест зоны, закрытие за серединой по сделке | `math/python/math_backtest/research/smc_replay.py:86-90,205-212` |
| `sl_beyond_structure` | `sl_beyond_structure` | стоп за границей блока/свипа (уровень = граница зоны) | `math/python/math_backtest/research/smc_replay.py:229-233` |
| `signal_known_before_fill` | `signal_known_before_fill` | вход по OPEN следующей минуты + 3 bp | `math/python/math_backtest/rule_replay.py:311-313,393` |
| `tp_net_ge_1pct` | `tp_net_ge_1pct` | TP не ближе min_take_profit_price | `math/python/math_backtest/rule_replay.py:313-325` |
| `no_overlap` | `no_overlap` | одна позиция | `math/python/math_backtest/rule_replay.py:311,383` |

