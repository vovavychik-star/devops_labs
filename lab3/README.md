# Лабораторная работа № 3 — Отказоустойчивый кластер PostgreSQL, Read/Write splitting, Replication Lag и мониторинг

## 1. Цель работы

Целью лабораторной работы было перевести хранилище сервиса обработки заказов из одиночного инстанса базы данных (единой точки отказа) в отказоустойчивый кластер PostgreSQL 15 с потоковой репликацией, реализовать разделение запросов на чтение и запись на уровне приложения, экспериментально воспроизвести отставание реплики, отработать сценарий аварийного переключения и настроить сбор метрик с визуализацией в Prometheus и Grafana.

В качестве предметной области использовался сервис заказов доставки (`order-service`): создание заказов направляется на основной узел (Primary), а чтение списка и деталей заказов — на реплику (Replica).

## 2. Архитектура стенда

 Для запуска контейнеров использовал Docker Desktop и Docker Compose.

Все компоненты разворачиваются декларативно из единого `docker-compose.yml` в изолированной bridge-сети `db-net`.

### 2.1. Состав контейнеров

| Контейнер / сервис | Образ / технология | Роль | Порт |
|---|---|---|---|
| `pg-primary` | `postgres:15-alpine` | Основной узел БД (Primary / Master), принимает запись и отдает поток WAL | внутренний `5432`, внешний `5434` |
| `pg-replica` | `postgres:15-alpine` | Горячая реплика (`hot_standby`), инициализируется через `pg_basebackup` | внутренний `5432`, внешний `5435` |
| `order-service` | Python, FastAPI, `psycopg2` | REST API заказов с разделением read/write пулов и экспортом метрик на `/metrics` | `8000` |
| `prometheus` | `prom/prometheus:v2.45.0` | Сбор и хранение временных рядов метрик с интервалом `2s` | `9091:9090` |
| `grafana` | `grafana/grafana:10.0.0` | Визуализация доступности узлов, replication lag и подключений | `3001:3000` |

### 2.2. Схема взаимодействия

```mermaid
flowchart LR
    C[Клиент / Нагрузочный тест] -->|POST /orders| API[order-service / FastAPI]
    C -->|GET /orders| API
    API -->|Write: PRIMARY_HOST| P[(pg-primary)]
    API -->|Read: REPLICA_HOST| R[(pg-replica)]
    P -->|Streaming Replication WAL + replica_slot| R
    API -->|/metrics| PR[Prometheus]
    PR --> GR[Grafana]
```

Смысл архитектуры в том, что операции изменения данных изолированы на Primary, а операции чтения масштабируются за счет Replica. Внутри кластера репликация защищена физическим слотом `replica_slot`: мастер не удаляет старые WAL-сегменты, пока не получит подтверждение, что реплика их вычитала.

## 3. Настройка репликации и запуск инфраструктуры


### 3.1. Конфигурация Primary и Replica

Для автоматической подготовки мастера при первом запуске я написал init-скрипт `config/init-primary.sh`. Он создает пользователя `replicator` с правом `REPLICATION`, регистрирует физический слот `replica_slot` и добавляет разрешение на подключение в `pg_hba.conf`. В параметрах запуска `pg-primary` заданы `wal_level=replica`, `max_wal_senders=10`, `max_replication_slots=10` и `hot_standby=on`.

Для `pg-replica` я настроил автоматическую инициализацию в `command`: если каталог данных пустой, контейнер дожидается готовности мастера (`pg_isready`), снимает базовую копию утилитой `pg_basebackup -R -S replica_slot` (ключ `-R` сам создает `standby.signal` и прописывает `primary_conninfo`) и стартует в режиме чтения.

После запуска (`docker compose up -d`) я проверил состояние репликации SQL-запросами:
- в `pg_stat_replication` на Primary появился `walreceiver` реплики (`172.21.0.3`) в статусе `streaming` и `sync_state = async` с совпадающими `sent_lsn` и `replay_lsn` (`0/30393C8`);
- `pg_is_in_recovery()` на Replica вернул `t`;
- тестовая запись с Primary сразу прочиталась на Replica, а попытка выполнить `INSERT` на реплике ожидаемо завершилась ошибкой `cannot execute INSERT in a read-only transaction`.

![Статус потоковой репликации и проверка read-only на реплике](assets/01_replication_status.png)

## 4. Подключение сервиса с разделением чтения и записи (Read/Write splitting)

Для проверки работы кластера на уровне приложения я написал сервис `order-service` на FastAPI (`app/main.py`). В конфигурацию через переменные окружения передаются два адреса: `PRIMARY_HOST` (`pg-primary`) и `REPLICA_HOST` (`pg-replica`).

Логика маршрутизации запросов в коде разделена так:
- `POST /orders` открывает соединение к `PRIMARY_HOST`, записывает новый заказ и возвращает созданную запись сразу с мастера (чтобы клиент сразу получил свой `id` независимо от задержки репликации);
- `GET /orders` и `GET /orders/{order_id}` открывают соединение к `REPLICA_HOST` и читают данные с реплики.

Чтобы в ответах API было сразу видно, какой именно узел обслужил запрос, я добавил в JSON-ответ поля `source_node`, `db_ip` (`inet_server_addr()`) и `is_replica` (`pg_is_in_recovery()`).

### Эксперимент 1. Проверка разделения трафика

Я отправил `POST /orders` для создания заказа и следом выполнил `GET /orders`:
- запись ушла на узел `172.21.0.2/32` (`"source_node": "PRIMARY"`, `"is_replica": false`);
- чтение списка заказов выполнилось с узла `172.21.0.3/32` (`"source_node": "REPLICA"`, `"is_replica": true`).

![Создание заказа на Primary (POST /orders)](assets/02_rw_splitting_1.png)

![Чтение заказов с Replica (GET /orders)](assets/02_rw_splitting_2.png)

## 5. Проведенные эксперименты: нагрузка, Replication Lag и Failover

### Эксперимент 2. Базовое нагрузочное тестирование (Baseline)

Чтобы проверить кластер под конкурентной нагрузкой, я написал многопоточный скрипт `app/load_test.py`. В 10 потоков он выполняет 200 циклов: создает заказ на Primary (`POST /orders`) и без паузы запрашивает его по `id` с Replica (`GET /orders/{id}`), проверяя эффект *read-after-write*.

В штатном режиме стенд обработал 200 циклов за 0.66 с (302.2 req/s):
- **Immediate Read Hit (OK):** `200` из `200`;
- **Stale Read (404 на реплике):** `0`;
- **Средняя задержка записи (Primary):** `18.91 ms`;
- **Средняя задержка чтения (Replica):** `13.49 ms`;
- отставание `pg_wal_lsn_diff(sent_lsn, replay_lsn)` составило `0` байт.

Внутри локальной сети Docker на быстром SSD реплика успевает накатывать WAL-сегменты практически без задержки, при этом чтение с реплики оказалось заметно быстрее записи на мастер.

![Результаты базового нагрузочного теста без искусственного лага](assets/03a_baseline_load.png)

### Эксперимент 3. Искусственный Replication Lag и Stale Reads

В реальной эксплуатации реплика может отставать из-за сетевых задержек между дата-центрами, высокой нагрузки на диск или тяжелых аналитических запросов. Чтобы воспроизвести это поведение, я задал задержку применения WAL на реплике в 2 секунды:

```bash
docker exec -it pg-replica psql -U app_user -d delivery_db -c "ALTER SYSTEM SET recovery_min_apply_delay = '2s';" -c "SELECT pg_reload_conf();"
```

Сразу после этого я повторно запустил `python3 app/load_test.py` (200 циклов, **353.1 req/s**) и снял показания из `pg_stat_replication`:
- все **200 из 200** немедленных запросов `GET /orders/{id}` вернули **`404 Not Found`** (Stale Read) — заказы уже закоммитились на Primary, но реплика еще не применила их из WAL;
- в `pg_stat_replication` зафиксировался реальный разрыв между `sent_lsn` (`0/30A64A0`) и `replay_lsn` (`0/309B4C0`): **`lag_bytes = 45024`** (~44 КБ), а `replay_lag` вырос до `00:00:00.512526` и далее до 2 секунд.

После сброса `recovery_min_apply_delay` реплика догнала мастер, и все записи стали доступны для чтения.

![Проявление Stale Reads и рост lag_bytes при задержке применения WAL](assets/03_replication_lag.png)

### Эксперимент 4. Аварийный отказ Primary и ручной Failover

Для проверки поведения системы при падении мастера я остановил контейнер `pg-primary`:

```bash
docker stop pg-primary
```

Система повела себя в соответствии с компромиссами теоремы CAP:
- попытка записать новый заказ (`POST /orders`) завершилась ошибкой (`Write to primary failed`), так как единственная оставшаяся нода работала в режиме read-only;
- чтение заказов (`GET /orders`) с `pg-replica` продолжило работать без перебоев (`total_orders: 401`), все ранее созданные заказы сохранились.

![Отказ записи при остановке Primary и продолжение чтения с Replica](assets/04_stoppg.png)

Далее я провел ручной **failover**:
1. Повысил реплику до нового мастера командой `SELECT pg_promote();` на `pg-replica`. Проверка `SELECT pg_is_in_recovery();` сменилась с `t` на `f` — узел вышел из режима восстановления и перешел на новую временную шкалу (`timeline 2`).
2. Переключил `PRIMARY_HOST` в `order-service` на `pg-replica` и перезапустил сервис (`docker compose up -d --no-deps order-service`).
3. Повторный `POST /orders` успешно записал новый заказ `"After Failover"` уже на узел `172.21.0.3/32` с `"is_replica": false`.

![Повышение реплики через pg_promote и восстановление записи](assets/04_failover_promote.png)

## 6. Мониторинг кластера в Prometheus и Grafana

После завершения теста с failover я вернул стенд в штатную топологию `Primary -> Replica` (`docker compose down -v && docker compose up -d --build`) и подключил стек наблюдаемости: **Prometheus** (`prom/prometheus:v2.45.0`) и **Grafana** (`grafana/grafana:10.0.0`) с автоматическим подключением источника данных через `config/grafana-datasource.yml`.

В `order-service` на эндпоинт `/metrics` добавлен сбор ключевых метрик кластера PostgreSQL при каждом опросе Prometheus:
- `pg_node_up{role, host}` — доступность Primary и Replica (`1` — узел доступен, `0` — недоступен);
- `pg_replication_lag_bytes` и `pg_replication_lag_seconds` — отставание реплики по LSN и времени применения WAL из `pg_stat_replication`;
- `pg_active_connections{role, host}` — количество активных подключений к базе данных.

В Grafana (`http://localhost:3001`) я собрал дашборд с панелями доступности узлов, отставания репликации и активных сессий.

![Выбор источника данных Prometheus в Grafana](assets/05_dashboard_up.png)

![Дашборд мониторинга кластера PostgreSQL в Grafana](assets/05_grafana_monitoring.png)

## 7. Возникшие трудности и их решения

В ходе выполнения работы я столкнулся с несколькими практическими проблемами окружения и конфигурации:

1. **Таймауты при скачивании образов с Docker Hub (`TLS handshake timeout`):** при первом запуске `docker compose up -d` загрузка `postgres:16-alpine` оборвалась по таймауту. Я проверил локальный кэш образов (`docker images`) и перевел `docker-compose.yml` на уже имеющийся локально `postgres:15-alpine`, а также на локальные образы `prom/prometheus:v2.45.0` и `grafana/grafana:10.0.0`.
2. **Конфликт стандартного порта `5432` на хосте macOS:** при запуске кластера возникла ошибка `bind: address already in use`, так как порт `5432` на моем Mac уже был занят другим запущенным контейнером PostgreSQL. Внутри Docker-сети `db-net` я оставил стандартный порт `5432`, а проброс наружу переназначил на свободные порты `5434:5432` (`pg-primary`) и `5435:5432` (`pg-replica`), а Grafana вынес на `3001:3000`.
3. **Запрет выполнения `ALTER SYSTEM` внутри транзакции:** при попытке выполнить две команды через точку с запятой в одном параметре `psql -c "ALTER SYSTEM ...; SELECT pg_reload_conf();"` PostgreSQL выдал `ERROR: ALTER SYSTEM cannot run inside a transaction block`. Проблема решилась передачей команд через отдельные флаги `-c`.
4. **Зависимости сервисов при ручном Failover:** после остановки `pg-primary` обычный перезапуск `order-service` пытался заново поднять мастер из-за жесткой связи `depends_on`. При переключении `PRIMARY_HOST` на повышенную реплику я убрал зависимость от упавшего узла и использовал флаг `--no-deps`, чтобы не допустить появления двух активных мастеров одновременно (**Split-Brain**).
5. **Ошибка парсинга YAML при provisioning в Grafana:** при копировании конфига в `config/grafana-datasource.yml` попала лишняя первая строка с командой терминала, из-за чего контейнер Grafana падал на старте с `yaml: unmarshal errors`. После очистки файла и перезапуска контейнера источник данных Prometheus подключился автоматически.

Конечно не все ошибки я запомнил, поэтому просил описать иишку какие error запросы мне возвращало чтобы решить проблему
## 8. Полезные команды управления и диагностики

```bash
# Запуск всего стенда со сборкой приложения
docker compose up -d --build

# Проверка статуса репликации и отставания на Primary
docker exec -it pg-primary psql -U app_user -d delivery_db -c "SELECT client_addr, application_name, state, sync_state, sent_lsn, replay_lsn, pg_wal_lsn_diff(sent_lsn, replay_lsn) AS lag_bytes FROM pg_stat_replication;"

# Проверка режима recovery на Replica (t — реплика, f — мастер)
docker exec -it pg-replica psql -U app_user -d delivery_db -c "SELECT pg_is_in_recovery();"

# Запуск нагрузочного теста Read/Write splitting
python3 app/load_test.py

# Повышение реплики до Primary при аварии мастера
docker exec -it pg-replica psql -U app_user -d delivery_db -c "SELECT pg_promote();"

# Остановка стенда с очисткой volumes
docker compose down -v
```

## 9. Итоговые выводы

В ходе этой лабораторной работы я на практике разобрался, более менее понял как устроена потоковая репликация в PostgreSQL под капотом: от настройки `wal_level = replica`, слотов репликации и снятия базового бэкапа через `pg_basebackup` до переключения временных шкал при `pg_promote()`.

Главный вывод для меня заключается в том, что асинхронная репликация — это всегда такой компромисс. Она отлично разгружает мастер на чтении и не тормозит запись, но при малейшей задержке применения WAL пользователь сразу сталкивается с *stale reads* — ситуацией, когда только что созданный заказ еще не виден на реплике.

Еще с давних пор я научился на горьком опыте профукивания важных файлов, и понял про важность бэкапов и их шардирование и правило 321.

## 10. Материалы проекта

- `docker-compose.yml` — описание кластера PostgreSQL (`pg-primary`, `pg-replica`), сервиса `order-service`, Prometheus и Grafana.
- `config/init-primary.sh` — скрипт создания пользователя репликации и слота `replica_slot`.
- `config/prometheus.yml` и `config/grafana-datasource.yml` — конфигурация сбора метрик и автоподключения источника данных.
- `app/main.py` и `app/load_test.py` — сервис заказов с Read/Write splitting, экспортером метрик и генератором нагрузки.
- `assets/` — скриншоты этапов работы, графиков и результатов экспериментов.

![](assets/06_deepseek_meme.jpeg)
