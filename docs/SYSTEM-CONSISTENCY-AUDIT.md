# Аудит согласованности системы: модули, база данных, синхронность математики (декабрь 2026)

Проверен `main` на коммите `5effec38`: стыки Grid ↔ Math, Terminan ↔ Grid/Math,
миграции и индексы PostgreSQL, ключи advisory-блокировок, ворота паузы,
источники времени и согласованность свечей у всех читателей одних и тех же данных.

Параллельно работают другие агенты; их области здесь только описаны, не изменены:

- **A**: спецификация стратегии, протокол экспериментов, адаптеры `scientific_simulation_gate`, миграции 59–61;
- **B**: реестр методов Math (`math_research_methods`) и `series_composition`;
- **D**: `lean/`.

Исправленные пункты сопровождаются тестами. Остальные пункты остаются открытыми,
для каждого указана область-владелец.

**Обновление (после аудита):** исправлены S-1…S-6, G-1, G-3, D-2, D-3, T-1, T-2, K-1,
частично M-1 (миграции 62 и 63). G-2 закрыт последующей реализацией адаптеров;
сквозной PostgreSQL-тест `test_series_composition_hypothesis_runs_through_the_protocol_adapter`
проверяет переход гипотезы в эксперимент и запись сделок. D-1 (I) остаётся открытым.

## 1. Сводная таблица находок

Важность: **H** блокирует корректность результатов, **M** даёт расхождение или
деградацию при реальной нагрузке, **L** проявляется в редких условиях, **I** информационный пункт.

| ID | Важн. | Где | Суть | Статус | Владелец |
|---|---|---|---|---|---|
| C-1 | M | `terminan/terminan/math_client.py`, `data.py`, `server.py` | Ответ Math `503 MATH_BUSY` (все тяжёлые слоты заняты) превращался в «Math unavailable», не повторялся и включал предохранитель `guarded` на `BREAKER_SECONDS` = 10 с. В эти 10 секунд все Math-представления Terminan отказывали сразу, хотя Math работал. | **исправлено**: до двух повторов с паузами 0,25 и 0,75 с в пределах дедлайна вызова, затем `MathBusy` → HTTP 503 `{"error":"MATH_BUSY"}` с `Retry-After: 1`; предохранитель на занятость не срабатывает. Тест `terminan/tests/test_math_busy.py`. | Terminan |
| C-2 | L | `grid/grid/compute_history.py` `PREV_CLOSE_SQL` | Цена тихой минуты в начале окна бралась из `UNION ALL` двух таблиц с `ORDER BY ts DESC LIMIT 1` без разрешения равенства. Когда обе таблицы содержат одну и ту же предыдущую минуту, выбранная таблица зависела от плана запроса. Для свечей (`OHLCV_SQL`) действует приоритет `ohlcv_1m`. | **исправлено**: добавлен `pri`, `ORDER BY ts DESC, pri`. Тест `test_leading_quiet_minute_takes_previous_close_with_kline_precedence`. | Grid |
| C-3 | I | весь репозиторий | Реестра ключей `pg_advisory_*lock` не было, поэтому уникальность ключей ничего не гарантировало. | **страж**: `test_every_advisory_lock_call_site_is_registered`, `test_single_key_advisory_locks_are_unique` (раздел 5). | Grid |
| C-4 | I | `grid/grid/series_research.py` | В `test_fleet_pause_control_loops.py` writer композиций проверялся только через `ScientificResearchService`. | **страж**: `test_series_composition_does_no_db_work_while_paused`. | Grid |
| C-5 | I | `paper_engine.Policy`, `paper_trading.SCHEMA`, `math_paper.contracts` | Единицы модели издержек совпадают: комиссия задана долей, проскальзывание — в bps. Совпадение держалось только на комментариях. | **страж**: `test_paper_cost_model_units_match_math_defaults`. | Grid |
| S-1 | M | `grid/grid/market_api.py` `/candles` | Тихие минуты (день с VERIFIED-манифестом) Math получает плоской свечой `quiet:true`, а `/candles` не возвращает для них строку. Если тихая минута открывает бакет, open (а иногда и high/low) у Grid и Math расходятся. | **исправлено**: общий источник минут `grid/grid/minute_source.py`; `/candles` достраивает тихие минуты (`quiet`, `quiet_minutes`) так же, как Math. Тест `test_math_sync_consistency.py` (`KNOWN_DAY1 = {}`) | Grid (market_api) |
| S-2 | M | `compute_history`, `market_api`, `unified_features`, `derived_pipeline`, `/overview` | Приоритет источников различается. `compute_history`: `ohlcv_1m` > `candles_1m`. `/candles`, `history_analysis` и живые признаки читают только `candles_1m`. Прогрев `DerivedPipeline._warm_generator`: `candles_1m` > `ohlcv_1m` (`pri DESC`, обратный порядок). `/overview` читает только `ohlcv_1m`. Если kline и сделочная свеча за одну минуту различаются, Math видит другой high/low, чем график, признаки и уровни. | **исправлено**: один приоритет для всех читателей (`minute_source.minutes_sql`): `candles_1m` GOOD > ARCHIVE подтверждённого дня > kline `ohlcv_1m` > прочие `candles_1m` (DEGRADED). `compute_history`, `/candles`, прогрев уровней и `/overview` (`last`) читают его. Тесты `test_level_warmup_uses_the_same_precedence_as_compute_history`, `test_system_consistency_audit.py` | Grid |
| S-3 | L | `market_api.shape_candles` / Math `roll_up` | Поле `complete` значит разное. Grid: бакет закрыт в данных (есть более поздний бакет). Math: в бакете есть все минуты. При пропущенной минуте Grid отдаёт `complete=true, minutes=4`, Math — `complete=False`, и `iter_candles` такой бакет отбрасывает. | **исправлено**: `/candles` отдаёт `closed` (бакет закрыт в данных) и `full` (все минуты есть = Math `complete`); `complete` оставлен как устаревший синоним `closed`. Тест проверяет `full == complete` Math | Grid + Math |
| S-4 | M | `unified_features.UnifiedFeatureBuilder.build` (живой поток и `history_analysis`) | Тихую минуту подтверждённого дня признаки считают разрывом: скользящее состояние сбрасывается, следующая минута становится `DEGRADED` и `eligible=false`. Math считает ту же минуту покрытой. У неликвидных инструментов окно признаков обнуляется после каждой тихой минуты. | **исправлено для истории**: `history_analysis` вставляет тихие минуты подтверждённого дня (`quiet_trade_row`, GOOD, объём 0), состояние признаков не сбрасывается. Живой поток не меняется: неподтверждённый пропуск остаётся разрывом (подтверждение приходит только с манифестом) | Grid (features) |
| S-5 | M | `compute_history.OHLCV_SQL` | В документ `math.backtest.market-history.v1` попадают строки `candles_1m` любого `quality_status`, включая `DEGRADED` и неподтверждённый `ARCHIVE`, без признака качества. Признаки берут только `GOOD` или подтверждённый архив. Готовность Math (`/math/v1/data/readiness`) может считать покрытыми минуты, которые признаки считают непригодными. | **исправлено**: документ `math.backtest.market-history.v2` с полем `quality` у каждой свечи (GOOD, ARCHIVE_VERIFIED, QUIET, KLINE, DEGRADED). Math принимает v1 и v2, `iter_candles` исключает DEGRADED по умолчанию, readiness считает его покрытым. v1 по запросу (`?schema=v1`, `GRID_MARKET_HISTORY_SCHEMA=v1`). Тесты `math/tests/test_market_history_v2.py`, `test_history_document_v1_on_request` | Grid + Math (контракт) |
| S-6 | L | `compute_history._with_quiet_minutes` | Тихие минуты выводятся только из манифеста VERIFIED/COMPACTED. После удаления `candles_1m` по retention (3650 дней) манифест остаётся, и весь день был бы заполнен плоскими «тихими» свечами. | **исправлено**: день тихий только при подтверждённом манифесте **и** если `candles_1m` дня ещё хранятся (число строк ≥ `derived_candles` манифеста). Тест `test_quiet_minutes_need_the_days_candles_still_stored` | Grid (retention) |
| G-1 | M | `grid/grid/series_research.py` | (1) Конец окна задаётся по стенным часам (`now − 1 мин`), без проверки, что последняя минута уже записана. (2) `compose_price_series` выполняется в `asyncio.to_thread` без ограничения времени, а блокировка `0x53524331` и соединение пула удерживаются всё это время. (3) Первый вызов `psutil.cpu_percent(interval=None)` всегда возвращает 0.0. | **исправлено**: конец окна — последняя записанная минута (`minute_source.LATEST_SQL` ≤ now − 1 мин, иначе `NO_DATA`); композиция в одном рабочем потоке с тайм-аутом `COMPOSE_TIMEOUT_SECONDS`=300 (`TIMEOUT`, пока поток занят — `BUSY`); блокировка и соединение освобождаются на время расчёта, запись повторно берёт блокировку; `cpu_percent(0.2)` в потоке. Тесты в `test_series_research.py` | B / Grid |
| G-2 | H | `scientific_simulation_gate.py` | Гипотезы `series-composition-v1` не имели адаптера исполнения. | **исправлено**: реестр адаптеров `combinatorial-v1`, `series-composition-v1`, `strategy-spec-v1`; протокольные методы используют `research_experiments`. Проверено на PostgreSQL синтетическим ценовым рядом; неизвестный метод остаётся `WAITING_OOS`. | **A** |
| G-3 | M | `grid/grid/paper_trading.py` `positions_of` | `SELECT … FROM paper_fills WHERE symbol=$1 GROUP BY account` выполняется каждые 2 с для каждого символа с рабочими ордерами. Индекса с `symbol` в начале нет: `paper_fills_account_idx` начинается с `account`. `paper_fills` и `paper_audit` защищены триггером только на добавление, поэтому retention для них невозможен; у `paper_orders` retention нет. | **исправлено**: миграция 63 `paper_fills_symbol_idx (symbol, account) INCLUDE (side, qty)` — `positions_of` идёт index-only scan (тест EXPLAIN `test_data_bounds.py`); `prune_terminal_orders` удаляет CANCELLED-ордера без исполнений и без дочерних старше `retention_paper_orders_days`=730, под воротами паузы. Fills и audit остаются только на добавление; FILLED-ордера остаются (FK из fills); `client_id` удалённого ордера по-прежнему защищён строкой audit | Grid + A (нумерация) |
| D-1 | L | миграции 47, 49, 58 | При повторном выполнении SQL вне реестра падают `CREATE FUNCTION`, `CREATE TRIGGER`, `ADD COLUMN` и `CREATE TABLE` без `IF NOT EXISTS`. Это безопасно, пока миграции идут только через `schema_migrations` в транзакции; копировать такие списки в runtime-`ensure_schema` нельзя. | открыто (I) | Grid |
| D-2 | L | `market_features_1m`, `historical_levels`, `level_events`, `poc_lifecycle` | Retention нет. `history_analysis` пишет одну строку признаков на минуту и символ за годы архива. | **исправлено**: `market_features_1m`, `level_events` (кроме строк, на которые ссылается `ml_event_samples`), `poc_lifecycle` (кроме открытых POC) — наборы `retention_v2` с обязательным потребителем `history_analysis` (отметка = `analyzed_through`), по умолчанию 3650 дней, как `candles_1m`; `historical_levels` ограничены числом: неактивные сверх новейших 100 000 на (символ, ТФ), активные не удаляются. Всё под воротами паузы. Миграция 62 — индексы. Тесты `test_data_bounds.py` | Grid (data lifecycle) |
| D-3 | L | `paper_trading.match_symbol` | `pg_advisory_xact_lock(hashtext('grid.paper:'‖symbol))` использует то же пространство одноключевых bigint-ключей, что и константы, поэтому теоретическая коллизия возможна (≈ 12/2³² на символ). Безопаснее двухключевая форма `(класс, hashtext(symbol))`. | **исправлено**: `pg_advisory_xact_lock(PAPER_LOCK_NAMESPACE, hashtext(symbol))`, двухключевое пространство. Тест `test_paper_lock_uses_the_two_key_form_with_a_namespace` | Grid |
| T-1 | L | `terminan/terminan/lab.py` `_prior_tests` | При отказе Grid или 404 на `/research-lab/stats` число предыдущих тестов считается равным 0. Источник помечается `prior_tests_source:"UNAVAILABLE"`, то есть подмена видна, но поправка на множественность занижается. Связано с требованием «учёт всех попыток поиска». | **исправлено**: без `/research-lab/stats` проверка гипотез и fantasize отказывают `409 PRIOR_TESTS_UNAVAILABLE`; оператор может явно задать `prior_tests_override`, он записывается в результат (`prior_tests_source: OPERATOR_OVERRIDE`). Тест `test_lab.py` | **A** (протокол) + Terminan |
| T-2 | I | `terminan/terminan/data.py` `operator_token` | Без `TERMINAN_GRID_OPERATOR_TOKEN` используется токен чтения. Grid отвечает 401 (H1), и пользователь видит недоступность Grid вместо «операторский токен не настроен». Отказ не молчаливый, но сообщение вводит в заблуждение. | **исправлено**: без `TERMINAN_GRID_OPERATOR_TOKEN` операторские действия (бумажные ордера, управление, сохранение в лаборатории) отказывают локально `403 OPERATOR_TOKEN_NOT_CONFIGURED`, токен чтения не отправляется; UI показывает это сообщение. Тесты `test_control.py`, `test_terminal.py`, `test_lab.py` | Terminan |
| M-1 | L | `market_api` `/overview` | `last` и изменение за 24 ч берутся только из `ohlcv_1m`, а REST-дозагрузка не идёт вперёд по времени, поэтому значения могут устаревать. Terminan этот маршрут не вызывает. | **частично**: `last` и закрытие 24 ч берутся из общего источника минут; оборот (`turnover`) по-прежнему только из klines | Grid |
| K-1 | L | `scientific_service.py:77` | Фильтр `micro_agent_signals.event_ts > now() − 7 days` сравнивает биржевое время с часами БД. На исторических или отложенных данных сигналы пропадают. | **исправлено**: горизонт 7 дней отсчитывается от последнего сигнала символа и агента (`max(event_ts) OVER (…)`), не от часов БД. Тест `test_micro_agent_hydration_horizon_follows_the_data_not_the_db_clock` | Grid (science) |

## 2. Стыки Grid ↔ Math

Grid не вызывает Math по HTTP. Он импортирует модули Math в своём процессе или
запускает дочерний процесс Math. HTTP-клиент Math есть только у Terminan.

| Вызов Grid | Код Math | Транспорт | Ограничение времени | Ошибки |
|---|---|---|---|---|
| `series_research.SeriesResearch.run_once` | `market_compute_api.compose_price_series` | в процессе, `asyncio.to_thread` | **нет** (G-1) | исключение → `state:'ERROR'` в `ScientificResearchService`, журнал |
| `market_api.shape_candles` | `market_profile_math.volume_profile_poc` | в процессе | границы запроса (`MAX_POC_MINUTES`) | 500 FastAPI |
| `footprint_compaction` | `market_math.volume_profile_value_area` | в процессе | `DAY_TIMEOUT` на SQL | откат дня |
| `compute_jobs` (`math.backtest.v1`) | `python -m <MATH_ENTRY> run-job` | дочерний процесс | `math_job_timeout_seconds`, лимит RAM, аренда | типизированные отказы, отмена при потере аренды |
| `/ml/jobs/{id}/math/history/{symbol}` | документ `compute_history` | HTTP Grid → узел | — | `HistoryError.code` → 4xx |

Контракт документа истории (`math.backtest.market-history.v1`): время в
**миллисекундах** UTC; `open_time` — **открытие** минуты; окно `[start_ms, end_ms]`
включительное; `NUMERIC` передаётся **десятичной строкой**, Math разбирает её в float;
тихая минута: `{"open"=…="close", "volume":"0", "quiet":true}` без turnover.
Проверка Math `INVALID_QUIET` требует плоскую свечу с нулевым объёмом, а Grid
строит именно такую. Комиссии в контрактах — доли (`0.0006`), проскальзывание — bps (`2`).

## 3. Terminan → Grid/Math: маршруты и права токенов

Токен чтения — `TERMINAN_GRID_TOKEN` (Grid `GRID_READ_TOKEN`), операторский —
`TERMINAN_GRID_OPERATOR_TOKEN` (Grid `GRID_OPERATOR_TOKEN`). `read_auth` принимает
токены read, operator и admin; `operator_auth` — operator и admin.

| Terminan | Grid/Math | Токен | Проверка Grid | Итог |
|---|---|---|---|---|
| `/api/instruments`, `/api/candles`, `/api/grid/footprint`, `/api/research`, `/api/volume-profile`, `/api/observations`, `/api/paper-input`, `/api/history-analysis`, `/api/series-research` | `GET /market/v1/{instruments,candles,footprint,research,volume-profile,observations,paper-input,history-analysis,series-research}` | read | `read_auth` | ✔ |
| `/api/strategy-readiness` | `GET /market/v1/history` → `POST /math/v1/data/readiness` | read / math | `read_auth` / `x-math-token` | ✔ |
| `/api/geometry` | `POST /math/v1/geometry/results`, затем `GET /market/v1/history` → `POST /math/v1/geometry/analyze` | read / math | — | ✔ |
| `/api/grid/health` | `GET /health` | read | без авторизации | ✔ |
| `/api/grid/status`, `/api/cluster`, `/api/grid/lifecycle`, `/api/grid/update/status`, `/api/runtime-policy` | `GET /status`, `/cluster/summary`, `/lifecycle`, `/control/update/status`, `/control/runtime-policy` | read | `read_auth` | ✔ |
| `/api/compute/jobs…` (просмотр) | `GET /compute/jobs`, `/compute/jobs/{id}`, `/compute/jobs/{id}/result` | read | `read_auth` | ✔ |
| `/api/control/…` | `POST /nodes/{id}/commands`, `/fleet/{pause,resume}`, `/compute/jobs`, `/compute/jobs/{id}/cancel`, `/control/runtime-policy` | operator | `operator_auth` | ✔ |
| `/api/paper/overview`, `/api/paper/stats`, `/api/paper/strategies` | `GET /paper/v1/{orders,fills,stats,matching,strategy-history}` | read | `read_auth` | ✔ |
| `/api/paper/orders…`, `/api/paper/close` | `POST /paper/v1/orders`, `/orders/{id}/modify`, `/orders/{id}/cancel`, `/positions/close` | operator | `operator_auth` | ✔ |
| `/api/lab/items`, `/api/lab/status`, `_prior_tests` | `GET /research-lab/items`, `/research-lab/stats` | read | `read_auth` | ✔ (T-1) |
| `/api/lab/save`, `/api/lab/delete` | `POST /research-lab/items`, `/research-lab/items/delete` | operator | `operator_auth` | ✔ |
| `/api/lab/{compose,hypothesis-test,fantasize,validate-reply,ask-claude}` | `POST /math/v1/geometry/{compose,hypothesis/test,fantasize,hypothesis/validate,lab/brief}` | math | `x-math-token` | ✔ |
| `/api/paper/replay` | `POST /math/v1/paper/replay`, `/math/v1/paper/session` | math | `x-math-token` | ✔ |

Отсутствующий маршрут нигде не подменяется молча. `grid_get` на любой ответ, кроме 200,
поднимает `GridUnavailable` (→ 503). `grid_call` на 400/404/409/422 поднимает
`GridRefused`, а системные представления превращают его в 404. Math отвечает 404
`UNKNOWN_ROUTE` → `MathUnavailable` (→ 503). Ответы проверяются по `schema`/`api`
(`GRID_DOCUMENT_SCHEMAS`). Единственная подмена значением по умолчанию — `_prior_tests`
(T-1), и она помечена. Тайм-ауты ограничены: Grid 5 с на запрос, Math 15 с
(лаборатория 60 с), общие дедлайны представлений — `READINESS` 15 с, `GEOMETRY` 20 с,
`LAB` 90 с. Тело ответа ограничено (`MAX_RESPONSE_BYTES`), общий бюджет — `http_budget.exchange`.

**MATH_BUSY.** До исправления C-1 Terminan не терял эту ошибку, но сообщал о ней
неверно: «Math unavailable» вместе с предохранителем. Теперь она повторяется
с паузой и показывается как `MATH_BUSY`.

## 4. База данных

### 4.1 Миграции 1..58

- Номера 1..58 уникальны и идут по возрастанию без пропусков: 45 и 47 стоят на своих
  местах. `apply_migrations` проверяет реестр, совпадение имён и выполняет миграции
  под `pg_advisory_lock(0x42594347)`, каждую в своей транзакции.
- Двойной прогон на пустой БД (`Database.ensure_schema` + `apply_migrations` дважды)
  оставил схему, индексы и `schema_migrations` идентичными (58 версий).
- При повторном выполнении SQL каждой миграции вне реестра падают только 47
  (функция и триггер), 49 (столбцы и таблицы telegram) и 58 (триггеры `paper_*`), см. D-1.
  Остальные миграции идемпотентны сами по себе.
- `Database.ensure_schema` создаёт `market_events`, `candles_1m`, `footprint_1m`,
  `orderbook_snapshots` и `derivatives_metrics` раньше миграций. Конфликтов с миграциями
  нет: 53-я заменяет уникальность `market_events` на ту же `md5`-идентичность, которую
  создаёт `ensure_schema`. Runtime-схемы модулей (`history_analysis.SCHEMA`,
  `series_research.SCHEMA`) повторяют миграции 52 и 56 и идемпотентны.

### 4.2 Индексы горячих запросов новых модулей

| Запрос | Индекс | Статус |
|---|---|---|
| `paper_orders WHERE symbol AND status='WORKING' ORDER BY id` | `paper_orders_working_idx (symbol,id) WHERE WORKING` | ✔ |
| `paper_orders WHERE account AND client_id` | `paper_orders_account_client_id_key` | ✔ |
| `paper_orders WHERE account [AND symbol] ORDER BY id DESC` | `paper_orders_account_idx` | ✔ |
| `paper_fills WHERE account [AND symbol] ORDER BY exchange_ts_ms` | `paper_fills_account_idx` | ✔ |
| `paper_fills WHERE symbol GROUP BY account` (каждые 2 с) | — | **нет** (G-3) |
| `paper_audit WHERE account AND client_id` | `paper_audit_request_idx` | ✔ |
| `research_lab_items WHERE symbol [AND kind] ORDER BY created_at DESC` | `research_lab_items_symbol_kind_idx` | ✔ |
| `scientific_composition_runs WHERE symbol ORDER BY as_of_ms DESC` | `composition_symbol_time_idx` | ✔ |
| `history_analysis` `CANDLES_SQL` / `WARMUP_SQL` | `candles_1m_pkey`, `archive_compaction_manifests_pkey` | ✔ |
| `history_analysis.frontier`: первая живая минута | `candles_1m_live_idx` (54) | ✔ |
| `history_analysis.frontier`: ожидающие архивы | `trade_archive_backfill_pkey (symbol,archive_date)` | ✔ |
| `compute_history` `QUIET_DAYS_SQL` / `PREV_CLOSE_SQL` | PK `archive_compaction_manifests`, `ohlcv_1m`, `candles_1m` | ✔ |
| `paper_trading` `STRATEGY_RUNS_SQL` (EXISTS по `run_id`, `symbol`) | `scientific_simulation_trades_pkey (run_id,ordinal)` + фильтр | ✔ (приемлемо при ограниченном числе прогонов) |

Полный список индексов после двух прогонов — 141 индекс в схеме `public`
(получен скриптом аудита; в репозиторий не добавлялся).

### 4.3 Новые таблицы: границы, ворота паузы, блокировки

| Таблица | Граница хранения | Писатель и ворота | Блокировка |
|---|---|---|---|
| `paper_orders`, `paper_fills`, `paper_audit`, `paper_cursor` | CANCELLED без исполнений старше 730 дней удаляются (`prune_terminal_orders`, ворота паузы); fills и audit только на добавление (G-3) | `PaperMatcher.run` → `market_work_allowed` на каждом проходе; операторские POST без ворот паузы (действие человека) | `(PAPER_LOCK_NAMESPACE, hashtext(symbol))` xact (D-3) |
| `research_lab_items` | на символ и вид + глобальный `MAX_ITEMS`, удаляется в той же транзакции | только операторский POST | — |
| `scientific_composition_runs` | 64 на символ + 4096 всего (по 256 за проход) | `SeriesResearch.run_once` → `background_work_allowed` + `runtime_policy` + `ScientificResearchService` | `0x53524331` session |
| `history_analysis_state` | одна строка на символ | `HistoryAnalysis.run_once` → `market_work_allowed` на каждый символ | `0x48414E31` session |
| `pattern_events`, `pattern_job_state` | без очистки (паттерны всей истории, PK без дублей, `ON CONFLICT DO NOTHING`); одна строка состояния на задачу и символ | `DerivedPipeline.on_candle` (живой поток и `history_analysis`, в транзакции курсора); `PatternJob.run_once` → `background_work_allowed` на каждый символ | `0x50415431` session (PatternJob) |
| `orderbook_archive_days` | одна строка на стратегию, символ и день; итог дня и его сделки — одна транзакция, запись только владельца попытки | `orderbook_archive.run_lane` → `market_work_allowed` перед каждым днём | `FOR UPDATE SKIP LOCKED` |
| `strategy_journal_state`, `strategy_journal_trades`, `strategy_journal_reports` | одна строка состояния на стратегию и символ; сделки и состояние — одна транзакция | `StrategyJournal.run_once` → `market_work_allowed` на каждый символ | `0x534A4E31` session |
| `market_features_1m`, `level_events`, `poc_lifecycle` (из history_analysis и живого потока) | `retention_v2`, 3650 дней, за отметкой `history_analysis` (D-2) | то же; retention под `market_work_allowed` | то же |
| `historical_levels` | неактивные сверх 100 000 новейших на (символ, ТФ) (D-2) | retention под `market_work_allowed` | — |

Все фоновые циклы `start_services` проходят через ворота: это закреплено в
`test_fleet_pause_control_loops.py` (`PaperMatcher`, `HistoryAnalysis`, retention,
compaction, упаковка `market_event_blocks`, maintenance, ML, science). `SeriesResearch` теперь проверяется отдельно (C-4).

### 4.4 Ключи advisory-блокировок

| Ключ | Форма | Где |
|---|---|---|
| `0x42594347` | session | `migrations.apply_migrations` |
| `0x48414E31` | session try | `history_analysis.LOCK_KEY` |
| `0x50415431` | session try | `pattern_events.LOCK_KEY` |
| `0x534A4E31` | session try | `strategy_journal.LOCK_KEY` |
| `0x53524331` | session try | `series_research.LOCK` |
| `0x52554C31` | session try | `research_rules.LOCK` (очередь прогонов правил) |
| `0x52554C32` | xact | `research_rules.SUBMIT_LOCK` (подача прогона) |
| `0x46504331` | session try | `footprint_compaction.LOCK_KEY` |
| `0x46504432` | xact | `retention_v2.FOOTPRINT_DELETE_LOCK` |
| `0x4D45424B` | session try | `market_event_blocks.LOCK_KEY` (упаковка `market_events` в блоки, обрезка по бюджету) |
| `0x5447494E` | xact | `telegram_idempotency.ADMISSION_LOCK_KEY` |
| `0x54474E48` | xact | `telegram_health_notifications.LOCK_KEY` |
| `734106028` | xact | `ml_dispatcher.DISPATCH_LOCK_KEY` |
| `734106029` | xact | `fleet_control` |
| `73531003` | xact | `update_protocol` |
| `0x41524D00 + слот` (слот < `archive_materialize_slots`=4) | session try | `archive_worker.SLOT_LOCK_BASE` |
| `0x4d44415441575231` | session try | `market_data.capture_store` / `cli` |
| `792315608` | session try | `uni/unified_system/standby_failover` |
| `(PAPER_LOCK_NAMESPACE=0x50415052, hashtext(symbol))` | xact, два ключа | `paper_trading.match_symbol` |
| `(hashtext('grid-footprint:'‖symbol), ordinal дня)` | xact, два ключа | `footprint_lock.lock_day` |
| `hashtextextended(resource_key,0)` | xact try | Math `postgres_state_store` |
| `hashtext('grid.research.lineage:'‖lineage)` | xact, один ключ | `research_experiments` (одна линия спецификации) |
| `hashtext('grid.research.campaign.submit')` | xact, один ключ | `research_campaigns` (подача кампаний) |
| `hashtext('grid.research.campaign:'‖campaign_id)` | xact, один ключ | `research_campaigns.create_campaign` со стабильным id (оркестратор) |

Константные ключи уникальны и не попадают в диапазон архивных слотов. Тест
требует регистрировать каждое новое место вызова, иначе новая блокировка
может незаметно совпасть с уже существующей.

### 4.5 Водяные знаки потребителей

`consumer_watermarks` обновляются только монотонно (`GREATEST`).
`unified_features` (обязательный потребитель `market_events`), `DerivedPipeline`
(`CONSUMERS`) и `footprint_compaction` двигают свои отметки после записи результата.
Воспроизведение истории (`ReplayFeatures.persist`, `ReplayDerived._set_watermarks`)
их **не** двигает, и это верно: отметки описывают живой поток. `safe_cutoff` не уходит
дальше самого медленного обязательного потребителя. Противоречий не найдено.
`history_analysis` — обязательный потребитель `market_features_1m`, `level_events`,
`poc_lifecycle` (D-2): на каждой контрольной точке отметка = `analyzed_through`.
`market_event_blocks` (`event_block_pack`) — обязательный потребитель
`market_events`: отметка = конец последнего упакованного окна, двигается в той же
транзакции, что пишет блок; запоздавшие строки держит `KEEP_SQL` до прохода
по `ingest_ts` (docs/DATA-PIPELINE.md, «живой стакан в сжатых блоках»).

## 5. Синхронность математического аппарата

### 5.1 Источники минут

Все читатели берут минуты из одного места — `grid/grid/minute_source.py`
(подробно в `docs/DATA-PIPELINE.md`, «Правило источника минут»). Приоритет:

1. `candles_1m` с `quality_status = GOOD` → `GOOD`;
2. `candles_1m` ARCHIVE дня с манифестом VERIFIED/COMPACTED → `ARCHIVE_VERIFIED`;
3. kline `ohlcv_1m` → `KLINE`;
4. любая другая строка `candles_1m` → `DEGRADED`;
5. строки нет, день тихий (манифест подтверждён и `candles_1m` дня хранятся) → `QUIET`;
6. иначе минута пропущена.

| Читатель | Источник | Качество | Тихая минута | Пропуск |
|---|---|---|---|---|
| Grid `/market/v1/candles` | `minute_source` | `quality` бакета = худшее из минут | плоская свеча, `quiet`/`quiet_minutes` | строки нет; `closed`, `full=false` |
| `compute_history` → Math (документ v2) | `minute_source` | `quality` у каждой свечи; DEGRADED не идёт в сигналы | плоская свеча `quiet:true`, `QUIET` | строки нет; Math `complete=False` |
| `UnifiedFeatureBuilder` (живой поток) | `candles_1m` | `GOOD` | разрыв (подтверждения ещё нет) | разрыв, сброс |
| `history_analysis` | `candles_1m` + манифесты + тихие минуты | `ARCHIVE` → `GOOD` только в подтверждённый день | минута `GOOD`, объём 0, без сброса | разрыв, сброс |
| `DerivedPipeline` прогрев уровней | `minute_source` | — | — (ведущие тихие минуты не добавляются) | — |
| `/market/v1/overview` | `last` из `minute_source`; оборот из `ohlcv_1m` | — | — | — |

Время везде выравнивается одинаково: минута и бакет обозначаются **открытием**,
бакеты привязаны к эпохе (`date_bin(…, 1970-01-01)` = `open_time // step * step`),
UTC. Уровни 1H имеют `source_ts` = начало периода и `available_ts` = конец, поэтому
не заглядывают вперёд. `as_of_ms` в `series_research` равен концу последней закрытой
минуты (исключительно). Окно `/history` включительное и заканчивается последней
закрытой минутой.

### 5.2 Тест `grid/tests/test_math_sync_consistency.py`

Набор: символ SYNCUSDT, минуты 00:00–02:59 двух архивных дней. День 1 подтверждён:
минуты 01:07 (внутри бакетов) и 01:15 (открывает бакеты 5m и 15m) тихие, остаток
дня после 02:59 тоже тихий. День 2 не подтверждён: минута 01:07 пропущена. Для
минуты 02:10 обоих дней есть kline с завышенным high.

Сравниваются три читателя: Grid `/market/v1/candles`, документ `compute_history` →
Math `load_market_history` → `roll_up`, и `history_analysis` (`range_pct`,
`return_1m` каждой минуты и уровни 1H HIGH/LOW завершённых часов).

| ТФ | Grid `/candles` ↔ Math `roll_up` |
|---|---|
| 1m, 5m, 15m, 1h | **полное совпадение** OHLCV и объёма, включая тихие и пропущенные минуты; `full` Grid = `complete` Math; качество совпадает |
| 02:10 день 1 | побеждает подтверждённая сделочная свеча (у всех читателей) |
| 02:10 день 2 | побеждает kline (сделочная свеча DEGRADED) |

`KNOWN_DAY1 = {}`. `history_analysis` совпадает с обоими; тихие минуты дня 1 не
сбрасывают признаки, уровни 1H есть для всех 24 часов дня 1. Отдельные тесты:
прогрев уровней с тем же приоритетом, S-6 (удалённые `candles_1m` → не тихо),
документ v1 по запросу. Тест задаёт точное множество расхождений (пустое).

### 5.3 Остаточные ограничения

- Прогрев уровней не добавляет ведущих тихих минут.
- Признаки `history_analysis` берутся из сделочной свечи даже там, где побеждает kline
  (такая минута всё равно непригодна).
- Оборот в `/overview` только из klines (M-1).
- Свёрнутый бакет Math с тихими минутами имеет `quiet=False` (качество — худшее из минут).
- Живой `UnifiedFeatureBuilder` по-прежнему считает тихую минуту разрывом, пока день
  не подтверждён манифестом; историческая перепроверка это исправляет.

## 6. Источники времени

| Место | Часы | Решение | Оценка |
|---|---|---|---|
| `series_research.run_once` | стенные + данные | конец окна = последняя записанная минута ≤ now − 1 мин | ✔ (G-1) |
| `market_api.history_end` | стенные | граница `/history` (последняя закрытая минута) | допустимо: недостающая минута видна как пропуск в readiness |
| `market_api` `/observations`, `/paper-input` | стенные | окно «последние N секунд» | допустимо (представление) |
| `paper_trading.run_once` (`now_ms`) | стенные | `end = now − SETTLE_MS`, ожидание `MAX_STALE_WAIT_MS` | допустимо: исполнение по биржевому времени сделок, покрытие проверяется `capture_coverage` |
| `history_analysis.frontier` | стенные | `now − 1 ч` как граница «устоявшейся» истории | допустимо |
| `scientific_service` (`micro_agent_signals`) | биржевые | 7 дней от последнего сигнала символа/агента | ✔ (K-1) |
| `scientific_simulation_gate` | часы БД | истечение RUNNING через 24 ч | инфраструктура, не данные |
| `UnifiedFeatureBuilder`, `HistoricalLevelGenerator`, `PocLifecycleTracker`, Math `roll_up` | биржевые (`ts`/`open_time`) | все признаки и уровни | ✔ |

## 6a. Доступ к базе: блокировки, затирание, непрерывность (аудит E)

Исправлено (каждое — с тестом, который падает на старом коде):

| Проблема | Где | Исправление | Тест |
|---|---|---|---|
| Брошенный claim поиска архивов (`status='running'`) не возвращался в очередь; старый владелец перезаписывал итог нового | `archive_discovery_service.claim_discovery`, `scan_symbol` | stale-возврат через 30 мин; итоговый UPDATE ограничен `last_scan_at` claim-а, потеря claim откатывает вставки скана | `test_claim_recovery_and_fencing.py` |
| REST-дозагрузка klines/деривативов: курсор и итог писались без проверки владельца; долгий forward-fill терял claim по stale | `market_backfill`, `derivatives_backfill` | fencing `status='running' AND attempts=claim`, продление `updated_at` по страницам, `BackfillClaimLost` | `test_claim_recovery_and_fencing.py` |
| Math holdout-раскрытия выполнялся внутри транзакции с xact-lock линии | `research_experiments.reveal_holdout` | Math вне транзакции, повторная проверка входов и попыток под блокировкой, до 3 пересчётов | `test_research_experiments_postgres.py` (2 новых) |
| N+1: 6 запросов на снимок реплики при каждом heartbeat | `control_replica_builder.build_replica` | один запрос `= ANY($1)` | `test_replica_heartbeat_queries.py` |
| `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` при каждом старте ставит ACCESS EXCLUSIVE в очередь на горячих таблицах; все SELECT встают за ним | `footprint_compaction`, `history_analysis`, `instrument_lifecycle` | `db.add_missing_columns`: ALTER только если колонки нет в `pg_attribute` | `test_startup_ddl_lock_queue.py` |
| Повторно доставленная живая минута (ретрай WAL, replay после рестарта, передача сборщика) считалась разрывом: сброс скользящего состояния и перезапись признаков минуты как DEGRADED | `storage._save_direct_locked`, `unified_features` | минута не новее последней поданной не идёт в признаки, уровни и POC; каноническая свеча сохраняется | `test_minute_redelivery.py` |

Найдено, не исправлено (файлы вне зоны или проектное решение):

- **Очередь скальп-повторов (M, мультиПК).** `orderbook_archive.run_lane` после
  `LocalArchiveMissing` сразу берёт следующий день без паузы. ПК без локального ZIP
  в цикле захватывает всю очередь `book_tape` и ставит каждому дню `retry_at=+600 с`
  с возвратом попытки; ПК, у которого файлы есть, почти не получает работы.
  Нужно: claim только дней, чей ZIP есть у этого узла (колонка узла в
  `orderbook_archive_files`), или пауза после серии `LocalArchiveMissing`.
- **Публикация ZIP внутри транзакции (L).** `orderbook_archive.process` и
  `book_tape_archive.process` делают `store.publish` (hard link) до
  `store_trades` и вставки квитанции. Ошибка после публикации (сбой `store_trades`,
  несовпадение квитанции, обрыв на COMMIT) откатывает БД, но файл остаётся. Повтор на
  том же ПК «усыновляет» файл без квитанции (корректно, если байты те же). Если день
  затем уходит в `failed`/`unavailable`, файл остаётся без квитанции навсегда: он не
  виден мониторингу и не учитывается в покрытии. Если байты другие (архив
  перевыложен), каждая попытка падает на сравнении с квитанцией. Нужно: `publish`
  возвращает признак «создан», при откате транзакции удалять созданный файл.
- **Нет продления claim дня стакана (L).** `STALE_MINUTES=90` при скачивании до 20 мин
  и Math до 60 мин; без heartbeat медленный ПК теряет день, и работа повторяется.
  Fencing по `claim_generation` защищает от перезаписи.
- **`retention_v2` BOOK_COVERAGE (M, рост).** Подзапрос — два поиска по PK на строку
  снимка, это дёшево. Но удерживаемые снимки (дни без архива, с `gaps>0`, до
  2023-01-18) никогда не удаляются и при каждом батче просматриваются заново:
  на синтетике 1,3 млн старых снимков одного символа дают 1,3 с последовательного
  чтения на батч с нулём удалённых строк, и время растёт линейно с историей.
- `strategy_jobs`: воркер не запущен, `finish_job` без fencing; `historical_experiment`
  не подключён; `scientific_simulation_gate` RUNNING держится 24 ч после падения;
  `archive_worker._heartbeat` игнорирует потерю claim; `BoundedWriteQueue` без
  dead-letter (ядовитая запись блокирует WAL); пулы без `idle_in_transaction_session_timeout`.

## 7. Проверки

После исправлений (на `origin/main` 4e7e6ada + исправления):

- Grid целиком: **2285 passed, 34 skipped, 0 failed**.
- Math: **1680 passed, 41 skipped**.
- Terminan: **231 тест, OK**; браузерные **24/24**; интеграционные **3 passed**.

Исходный аудит:

- Grid целиком (`grun.sh`, Postgres `/tmp:55432`): **2138 passed, 34 skipped, 0 failed**.
- Math: **1427 passed, 31 skipped**.
- Terminan (`unittest discover`, с настоящим Math-сервисом): **229 тестов, OK**.
- Браузерные тесты Terminan: **24/24**.
- Интеграционные (`tests/integration`): **3 passed**.
- Двойной прогон миграций на пустой БД: схема идентична, 58 версий, 141 индекс.
