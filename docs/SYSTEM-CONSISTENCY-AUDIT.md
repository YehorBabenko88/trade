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
| S-1 | M | `grid/grid/market_api.py` `/candles` | Тихие минуты (день с VERIFIED-манифестом) Math получает плоской свечой `quiet:true`, а `/candles` не возвращает для них строку. Если тихая минута открывает бакет, open (а иногда и high/low) у Grid и Math расходятся. | открыто; расхождение закреплено в `test_math_sync_consistency.py::KNOWN_DAY1` | Grid (market_api) |
| S-2 | M | `compute_history`, `market_api`, `unified_features`, `derived_pipeline`, `/overview` | Приоритет источников различается. `compute_history`: `ohlcv_1m` > `candles_1m`. `/candles`, `history_analysis` и живые признаки читают только `candles_1m`. Прогрев `DerivedPipeline._warm_generator`: `candles_1m` > `ohlcv_1m` (`pri DESC`, обратный порядок). `/overview` читает только `ohlcv_1m`. Если kline и сделочная свеча за одну минуту различаются, Math видит другой high/low, чем график, признаки и уровни. | открыто; закреплено тестами (`KNOWN_DAY1`, `test_level_warmup_precedence_is_the_reverse_of_compute_history`) | Grid |
| S-3 | L | `market_api.shape_candles` / Math `roll_up` | Поле `complete` значит разное. Grid: бакет закрыт в данных (есть более поздний бакет). Math: в бакете есть все минуты. При пропущенной минуте Grid отдаёт `complete=true, minutes=4`, Math — `complete=False`, и `iter_candles` такой бакет отбрасывает. | открыто (документация или переименование) | Grid + Math |
| S-4 | M | `unified_features.UnifiedFeatureBuilder.build` (живой поток и `history_analysis`) | Тихую минуту подтверждённого дня признаки считают разрывом: скользящее состояние сбрасывается, следующая минута становится `DEGRADED` и `eligible=false`. Math считает ту же минуту покрытой. У неликвидных инструментов окно признаков обнуляется после каждой тихой минуты. | открыто; закреплено тестом | Grid (features) |
| S-5 | M | `compute_history.OHLCV_SQL` | В документ `math.backtest.market-history.v1` попадают строки `candles_1m` любого `quality_status`, включая `DEGRADED` и неподтверждённый `ARCHIVE`, без признака качества. Признаки берут только `GOOD` или подтверждённый архив. Готовность Math (`/math/v1/data/readiness`) может считать покрытыми минуты, которые признаки считают непригодными. | открыто (нужен признак качества в документе v2) | Grid + Math (контракт) |
| S-6 | L | `compute_history._with_quiet_minutes` | Тихие минуты выводятся только из манифеста VERIFIED/COMPACTED. После удаления `candles_1m` по retention (3650 дней) манифест остаётся, и весь день был бы заполнен плоскими «тихими» свечами. | открыто | Grid (retention) |
| G-1 | M | `grid/grid/series_research.py` | (1) Конец окна задаётся по стенным часам (`now − 1 мин`), без проверки, что последняя минута уже записана. (2) `compose_price_series` выполняется в `asyncio.to_thread` без ограничения времени, а блокировка `0x53524331` и соединение пула удерживаются всё это время. (3) Первый вызов `psutil.cpu_percent(interval=None)` всегда возвращает 0.0. | открыто | B / Grid |
| G-2 | H | `scientific_simulation_gate.py` | Гипотезы `series-composition-v1` не имеют адаптера исполнения: matcher есть только для `combinatorial-v1`. Пункт уже известен владельцу. | открыто | **A** |
| G-3 | M | `grid/grid/paper_trading.py` `positions_of` | `SELECT … FROM paper_fills WHERE symbol=$1 GROUP BY account` выполняется каждые 2 с для каждого символа с рабочими ордерами. Индекса с `symbol` в начале нет: `paper_fills_account_idx` начинается с `account`. `paper_fills` и `paper_audit` защищены триггером только на добавление, поэтому retention для них невозможен; у `paper_orders` retention нет. | открыто: нужна миграция ≥ 62, номер согласовать с A | Grid + A (нумерация) |
| D-1 | L | миграции 47, 49, 58 | При повторном выполнении SQL вне реестра падают `CREATE FUNCTION`, `CREATE TRIGGER`, `ADD COLUMN` и `CREATE TABLE` без `IF NOT EXISTS`. Это безопасно, пока миграции идут только через `schema_migrations` в транзакции; копировать такие списки в runtime-`ensure_schema` нельзя. | открыто (I) | Grid |
| D-2 | L | `market_features_1m`, `historical_levels`, `level_events`, `poc_lifecycle` | Retention нет. `history_analysis` пишет одну строку признаков на минуту и символ за годы архива. | открыто | Grid (data lifecycle) |
| D-3 | L | `paper_trading.match_symbol` | `pg_advisory_xact_lock(hashtext('grid.paper:'‖symbol))` использует то же пространство одноключевых bigint-ключей, что и константы, поэтому теоретическая коллизия возможна (≈ 12/2³² на символ). Безопаснее двухключевая форма `(класс, hashtext(symbol))`. | открыто (I) | Grid |
| T-1 | L | `terminan/terminan/lab.py` `_prior_tests` | При отказе Grid или 404 на `/research-lab/stats` число предыдущих тестов считается равным 0. Источник помечается `prior_tests_source:"UNAVAILABLE"`, то есть подмена видна, но поправка на множественность занижается. Связано с требованием «учёт всех попыток поиска». | открыто | **A** (протокол) + Terminan |
| T-2 | I | `terminan/terminan/data.py` `operator_token` | Без `TERMINAN_GRID_OPERATOR_TOKEN` используется токен чтения. Grid отвечает 401 (H1), и пользователь видит недоступность Grid вместо «операторский токен не настроен». Отказ не молчаливый, но сообщение вводит в заблуждение. | открыто (I) | Terminan |
| M-1 | L | `market_api` `/overview` | `last` и изменение за 24 ч берутся только из `ohlcv_1m`, а REST-дозагрузка не идёт вперёд по времени, поэтому значения могут устаревать. Terminan этот маршрут не вызывает. | открыто | Grid |
| K-1 | L | `scientific_service.py:77` | Фильтр `micro_agent_signals.event_ts > now() − 7 days` сравнивает биржевое время с часами БД. На исторических или отложенных данных сигналы пропадают. | открыто | Grid (science) |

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
| `paper_orders`, `paper_fills`, `paper_audit`, `paper_cursor` | нет; fills и audit только на добавление (G-3) | `PaperMatcher.run` → `market_work_allowed` на каждом проходе; операторские POST без ворот паузы (действие человека) | `hashtext('grid.paper:'‖symbol)` xact (D-3) |
| `research_lab_items` | на символ и вид + глобальный `MAX_ITEMS`, удаляется в той же транзакции | только операторский POST | — |
| `scientific_composition_runs` | 64 на символ + 4096 всего (по 256 за проход) | `SeriesResearch.run_once` → `background_work_allowed` + `runtime_policy` + `ScientificResearchService` | `0x53524331` session |
| `history_analysis_state` | одна строка на символ | `HistoryAnalysis.run_once` → `market_work_allowed` на каждый символ | `0x48414E31` session |
| `market_features_1m`, `historical_levels`, `poc_lifecycle` (из history_analysis) | **нет** (D-2) | то же | то же |

Все фоновые циклы `start_services` проходят через ворота: это закреплено в
`test_fleet_pause_control_loops.py` (`PaperMatcher`, `HistoryAnalysis`, retention,
compaction, maintenance, ML, science). `SeriesResearch` теперь проверяется отдельно (C-4).

### 4.4 Ключи advisory-блокировок

| Ключ | Форма | Где |
|---|---|---|
| `0x42594347` | session | `migrations.apply_migrations` |
| `0x48414E31` | session try | `history_analysis.LOCK_KEY` |
| `0x53524331` | session try | `series_research.LOCK` |
| `0x46504331` | session try | `footprint_compaction.LOCK_KEY` |
| `0x46504432` | xact | `retention_v2.FOOTPRINT_DELETE_LOCK` |
| `0x5447494E` | xact | `telegram_idempotency.ADMISSION_LOCK_KEY` |
| `0x54474E48` | xact | `telegram_health_notifications.LOCK_KEY` |
| `734106028` | xact | `ml_dispatcher.DISPATCH_LOCK_KEY` |
| `734106029` | xact | `fleet_control` |
| `73531003` | xact | `update_protocol` |
| `0x41524D00 + слот` (слот < `archive_materialize_slots`=4) | session try | `archive_worker.SLOT_LOCK_BASE` |
| `0x4d44415441575231` | session try | `market_data.capture_store` / `cli` |
| `792315608` | session try | `uni/unified_system/standby_failover` |
| `hashtext('grid.paper:'‖symbol)` | xact, один ключ | `paper_trading.match_symbol` |
| `(hashtext('grid-footprint:'‖symbol), ordinal дня)` | xact, два ключа | `footprint_lock.lock_day` |
| `hashtextextended(resource_key,0)` | xact try | Math `postgres_state_store` |
| `hashtext('grid.research.lineage:'‖lineage)` | xact, один ключ | `research_experiments` (одна линия спецификации) |
| `hashtext('grid.research.campaign.submit')` | xact, один ключ | `research_campaigns` (подача кампаний) |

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

## 5. Синхронность математического аппарата

### 5.1 Источники минут

| Читатель | Таблицы и приоритет | Фильтр качества | Тихая минута | Пропуск |
|---|---|---|---|---|
| Grid `/market/v1/candles` | только `candles_1m` | нет | строки нет | строки нет; `minutes` < N, `complete` = «закрыт» |
| `compute_history` → Math (`/history`, readiness, geometry, compute jobs, series_research) | `ohlcv_1m` > `candles_1m` | нет (S-5) | плоская свеча `quiet:true` (только дни VERIFIED/COMPACTED) | строки нет; Math `complete=False` |
| `UnifiedFeatureBuilder` (живой поток) | `candles_1m` | `GOOD` | разрыв, сброс состояния (S-4) | разрыв, сброс |
| `history_analysis` | `candles_1m` + манифесты | `ARCHIVE` → `GOOD`, только если день подтверждён | разрыв, сброс (S-4) | разрыв, сброс |
| `DerivedPipeline` прогрев уровней | `candles_1m` > `ohlcv_1m` (S-2) | нет | — | — |
| `/market/v1/overview` | только `ohlcv_1m` (M-1) | нет | — | — |

Время везде выравнивается одинаково: минута и бакет обозначаются **открытием**,
бакеты привязаны к эпохе (`date_bin(…, 1970-01-01)` = `open_time // step * step`),
UTC. Уровни 1H имеют `source_ts` = начало периода и `available_ts` = конец, поэтому
не заглядывают вперёд. `as_of_ms` в `series_research` равен концу последней закрытой
минуты (исключительно). Окно `/history` включительное и заканчивается последней
закрытой минутой.

### 5.2 Тест `grid/tests/test_math_sync_consistency.py`

Набор: символ SYNCUSDT, минуты 00:00–02:59 двух архивных дней. День 1 подтверждён:
минуты 01:07 (внутри бакетов) и 01:15 (открывает бакеты 5m и 15m) тихие. День 2 не
подтверждён: минута 01:07 пропущена. Для минуты 02:10 дня 1 есть kline с завышенным high.

Сравнивались три читателя:

1. Grid `/market/v1/candles` (вызов обработчика маршрута);
2. документ `compute_history` → Math `load_market_history` → `roll_up`;
3. `history_analysis`: `range_pct` и `return_1m` каждой минуты, а также уровни 1H HIGH/LOW завершённых часов.

Результат (2 теста, оба проходят):

| ТФ | Совпадение Grid `/candles` ↔ Math `roll_up` | Расхождения (закреплены) |
|---|---|---|
| 1m | все минуты, кроме перечисленных | 01:07, 01:15 есть только у Math (S-1); 02:10 high (S-2) |
| 5m | все бакеты, кроме перечисленных | 01:15 open/high (S-1); 02:10 high (S-2) |
| 15m | все бакеты, кроме перечисленных | 01:15 open/high (S-1); 02:00 high (S-2) |
| 1h | все часы, кроме перечисленного | 02:00 high (S-2) |
| день 2 (пропуск) | **полное совпадение** OHLCV на всех ТФ | `complete`: Grid `true`, Math `false` (S-3) |

`history_analysis` совпадает с Grid `/candles` по всем минутам (`range_pct`,
`return_1m`) и всем завершённым часам (1H HIGH/LOW): оба читают `candles_1m`.
С Math он расходится только в часе 02:00 дня 1 (S-2). Минута после тихой
помечена `DEGRADED` (S-4). Неподтверждённый день остаётся непригодным (`ARCHIVE`).

Тест задаёт точное множество расхождений. Если расхождение исправят или появится
новое, тест упадёт, и тогда нужно обновить и его, и этот документ.

### 5.3 Рекомендация

Одна SQL-функция или представление `market_minutes_1m(symbol, from, to)` с документированным
приоритетом, флагом `quiet` и полем качества, общая для `/candles`, `compute_history`,
прогрева уровней и `/overview`. Вместе с правилом «тихая минута подтверждённого дня не
является разрывом» для `UnifiedFeatureBuilder` это закрывает S-1, S-2, S-4 и S-5.
Это изменение публичного API графика и контракта документа истории (v2), поэтому
оно оставлено открытым.

## 6. Источники времени

| Место | Часы | Решение | Оценка |
|---|---|---|---|
| `series_research.run_once` | стенные | конец окна композиции | G-1: нет проверки, что минута записана |
| `market_api.history_end` | стенные | граница `/history` (последняя закрытая минута) | допустимо: недостающая минута видна как пропуск в readiness |
| `market_api` `/observations`, `/paper-input` | стенные | окно «последние N секунд» | допустимо (представление) |
| `paper_trading.run_once` (`now_ms`) | стенные | `end = now − SETTLE_MS`, ожидание `MAX_STALE_WAIT_MS` | допустимо: исполнение по биржевому времени сделок, покрытие проверяется `capture_coverage` |
| `history_analysis.frontier` | стенные | `now − 1 ч` как граница «устоявшейся» истории | допустимо |
| `scientific_service` (`micro_agent_signals`) | часы БД | `event_ts > now() − 7 days` | K-1 |
| `scientific_simulation_gate` | часы БД | истечение RUNNING через 24 ч | инфраструктура, не данные |
| `UnifiedFeatureBuilder`, `HistoricalLevelGenerator`, `PocLifecycleTracker`, Math `roll_up` | биржевые (`ts`/`open_time`) | все признаки и уровни | ✔ |

## 7. Проверки

- Grid целиком (`grun.sh`, Postgres `/tmp:55432`): **2138 passed, 34 skipped, 0 failed**.
- Math: **1427 passed, 31 skipped**.
- Terminan (`unittest discover`, с настоящим Math-сервисом): **229 тестов, OK**.
- Браузерные тесты Terminan: **24/24**.
- Интеграционные (`tests/integration`): **3 passed**.
- Двойной прогон миграций на пустой БД: схема идентична, 58 версий, 141 индекс.
