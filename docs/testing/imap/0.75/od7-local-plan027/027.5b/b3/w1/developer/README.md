# 027.5b3 W1 · отчёт разработчика

## Изменения

- M3 проверяет обе расстановки владельца и резерва у писателей и ranking после завершённого вывода. Чтения SDK идут по сертифицированным слотам. У неактивного писателя и ranking сверяются исходные prefix и SHA-256 образа. Активный писатель проверяется по версии, числу строк и outcomes, а также последнему подтверждённому значению.
- В `post_drain_verified` добавлены `initial_slots` и `role_changed`. При отсутствии сертифицированной пары смена неизвестна. `clean_result.role_changes` считает подтверждённые смены расстановки по всем проверяемым партициям, в том числе запланированный перенос copy. Списки кандидатов при прерванном выводе сохранены.
- Наблюдатель различает таймаут, ошибку транспорта, неверный ответ и причину отказа. `hydracache_imap_candidate_probe_misses_total` использует только фиксированную метку `reason`. При достижении двух промахов появляется одна строка `HYDRACACHE_IMAP_REPLICA_FAILED` за серию с известными `term`, `epoch`, `applied` и `commit` обеих сторон. Код, статус и схема HTTP-отказа прежние. Причина и срез передаются в существующем `message`. Наблюдатель читает до 1 КиБ тела отказа. Срок 600 мс и порог два промаха сохранены.

## Проверки

Rust 1.94.0, `CARGO_NET_OFFLINE=true`, `CARGO_BUILD_JOBS=4` и `CARGO_INCREMENTAL=0`. Тесты запускались с `--test-threads=1`.

| Фильтр | default | od7-read-trace |
| --- | ---: | ---: |
| `plan027_` | 244 | 280 |
| `plan016_` | 5 | 20 |
| `plan020_` | 53 | 54 |
| `missed_health_checks` | 1 | 1 |

В таблице указано число прошедших тестов. Во всех строках 0 ошибок и 0 игнорированных тестов. В `plan027_` входят 8 проверок M3 и 5 проверок диагностики W1. Отдельная проверка Prometheus прошла (1 тест).

В командах проверки `FILTER` принимал четыре значения из таблицы.

```text
cargo +1.94.0 check --locked -p hydracache-server --all-targets
cargo +1.94.0 test --locked -p hydracache-server -p hydracache-cluster-raft FILTER -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server -p hydracache-cluster-raft --features hydracache-server/od7-read-trace FILTER -- --test-threads=1
cargo +1.94.0 clippy --locked -p hydracache-server --all-targets --all-features -- -D warnings
cargo +1.94.0 fmt -p hydracache-server
cargo +1.94.0 fmt -p hydracache-server -p hydracache-observability -- --check
cargo +1.94.0 test --locked -p hydracache-observability --test exporter -- --test-threads=1
```

`cargo check`, Clippy с `-D warnings` и форматирование прошли. Тесты экспортера прошли (8 тестов). Первый Clippy выявил крупный вариант перечисления в тестовой заглушке. Срез в этом варианте хранится в `Box`, повторный Clippy прошёл.

Все 25 намеренных поломок пойманы. Каждая запускалась по отдельности после успешного контрольного запуска того же теста. Проверки поймали прежний поиск пары в одном порядке, нарушения сертификации и сравнения образов, подмены причин, потерю среза и счётчика, ранний переход в `failed` и повторное событие. После проверки исходники восстановлены с совпадающими SHA-256.

Для мутаций использована отдельная сборка тестов с временными переключателями.

```text
cargo +1.94.0 test --locked -p hydracache-server -p hydracache-cluster-raft --lib --test hc2_daemon_process --no-run --message-format=json
```

Проверка типов M3 дополнительно прошла в обоих профилях. Для неё временно включён модуль сценария в Windows и добавлено поле-заглушка для Linux-конфигурации владельцев. Проверка выявила пропущенный импорт, который исправлен. Временная конфигурация удалена, исходники стенда восстановлены.

```text
cargo +1.94.0 check --locked -p hydracache-server --test hc2_daemon_process
cargo +1.94.0 check --locked -p hydracache-server --test hc2_daemon_process --features od7-read-trace
```

На восстановленных исходниках повторно прошли все 13 тестов W1 в каждом профиле. В каждом прогоне тест отставшей эпохи дал одну запись `epoch_behind` с двумя промахами, а тест таймаута дал одну запись `timeout`. Финальные Clippy и форматирование прошли.

```text
cargo +1.94.0 test --locked -p hydracache-server -p hydracache-cluster-raft --lib --test hc2_daemon_process plan027_w1_ -- --test-threads=1 --nocapture
cargo +1.94.0 test --locked -p hydracache-server -p hydracache-cluster-raft --lib --test hc2_daemon_process --features hydracache-server/od7-read-trace plan027_w1_ -- --test-threads=1 --nocapture
```

## Независимая проверка

Запустить те же фильтры с указанными настройками в обоих профилях. Фильтр `plan027_w1_` выделяет сценарии W1. С `--nocapture` тест отставшей эпохи показывает единственную строку перехода с `reason=epoch_behind` и `misses=2`. В отдельном тесте таймаута видна причина `timeout` и отсутствующий срез получателя. В сценарии M3 сверить `slots` с `sdk_reads[].ingress_slot` и пересчитать `role_changes` по `post_drain_verified`.

Детерминированные тесты доказывают, что отвечающий получатель с эпохой на один шаг позади может получить `failed` по действующему правилу. Причина промахов из W0, фактическое чтение SDK после той смены владельца и совместный запуск двух версий этим результатом не установлены. Живой Linux-сценарий M3 на этом этапе не запускался.
