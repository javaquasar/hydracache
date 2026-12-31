# 027.5b3.2 · Пересланный PUT в M3

База `131650844`, ветка `docs/0.75-od7-latency-budget`.

- В `crates/hydracache-server/tests/support/imap_m3_clean.rs` переключатель выбирает адаптер и адрес входа SDK. `save_writer` получает адрес фактического подключения. Поколения 75101 и 75102 определяются слотом писателя.
- В `crates/hydracache-server/src/` файлы `imap_hc2_route.rs`, `hc2.rs`, `hc2_m3_reply.rs`, `imap_put_path.rs` и `imap_owner_read_m3.rs` связывают отправку, принятый вызов, ReadIndex и обратный ответ существующим fingerprint `OwnerCall`. Диагностика компилируется под `od7-read-trace`.
- В `crates/hydracache-server/tests/support/` файлы `imap_m3_read_index_trace.rs` и `imap_m3_forward_trace.rs` проверяют роли, единственность соответствия, локальный порядок и единственный эффект по индексам Raft. `imap_m3.rs` подключает тесты разбора и на Windows. `hc2_daemon_process.rs` включает журнал эффектов в режиме пересылки. Инициализатор `od7_grid189.rs` задаёт значение нового параметра стенда.

В режиме пересылки ноль подтверждённых трасс PUT даёт отказ. В прямом режиме с `od7-read-trace` плохая или недоступная трасса теперь даёт `clean_result.passed=false`. Раньше итоговый тест уже падал, но `clean_result` мог содержать `passed=true`.

## Проверки

Артефакты в `.tmp/plan027-b32/`. Для Cargo использованы `CARGO_NET_OFFLINE=true`, `CARGO_BUILD_JOBS=4`, `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0` и `CARGO_PROFILE_DEV_DEBUG=0`.

На базе команда `cargo +1.94.0 test --locked -p hydracache-server --test hc2_daemon_process --features od7-read-trace imap_m3 -- --test-threads=1` дала 10 успешных и 2 игнорируемых теста. Валидатор трасс в эту сборку Windows ещё не входил.

| Команда | Результат |
|---|---|
| `cargo +1.94.0 check --locked -p hydracache-server --all-targets` | Прошла |
| `cargo +1.94.0 test --locked -p hydracache-server --lib --test hc2_daemon_process plan027_ -- --test-threads=1` | 184 прошли |
| Та же команда с `--features od7-read-trace` до фильтра | 319 прошли, включая 11 новых тестов |
| `cargo +1.94.0 test --locked -p hydracache-server --test hc2_daemon_process --features od7-read-trace read_index_trace::tests -- --test-threads=1 --nocapture` | 132 прошли, включая 10 строк архива 027.5a и 8 расписаний f1A |
| Та же команда с фильтром `plan027_owner_continuation_replays_captured_server_rows` и архивом 027.5b1 | 24 строки прошли |
| `cargo +1.94.0 clippy --locked -p hydracache-server --all-targets --all-features -- -D warnings` | Прошла |
| `cargo +1.94.0 fmt -p hydracache-server` и та же команда с `-- --check` | Прошли |

Архивы передавались через `PLAN027_5A_M3_FIXTURES` и `PLAN027_F1A_M3_FIXTURES`. Фильтр `plan027_b32_accepts_route_refusal_before_install` сначала воспроизвёл ошибку `invalid_put_path_order` на штатном отказе владельца до установки. После исправления отказ распознаётся, а подмена его на успех отклоняется.

Два запуска `python .tmp/plan027-b32/mutations.py`, второй с `--refusal`, обнаружили 16 из 16 намеренных поломок. Каждая сборка дошла до соответствующего падающего теста. После каждого запуска сверены хеши восстановленных исходников.

Попытка `cargo +1.94.0 check --locked --target x86_64-unknown-linux-gnu -p hydracache-server --test hc2_daemon_process --features od7-read-trace` остановилась с `E0463`. В установленном Rust 1.94.0 отсутствует стандартная библиотека Linux. Живой вывод и сборка Linux-ветки стенда остаются для проверки на Linux.

## Независимый прогон

Для синтетических отказов запустить trace-команду с фильтром `plan027_b32_`. Для живой матрицы на Linux выполнить из корня проекта.

```bash
export CARGO_NET_OFFLINE=true CARGO_BUILD_JOBS=4 CARGO_INCREMENTAL=0
export CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0
export HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1 HYDRACACHE_M3_FORWARD_WRITERS=1
mkdir -p .tmp/plan027-b32
batch=$(mktemp -d "$PWD/.tmp/plan027-b32/live.XXXXXX")
for drain_leader in 0 1; do
  for writers in 1 2; do
    HYDRACACHE_M3_WRITERS=$writers HYDRACACHE_M3_DRAIN_LEADER=$drain_leader \
      HYDRACACHE_M3_DIR="$batch/writers-$writers-leader-$drain_leader" \
      cargo +1.94.0 test --locked -p hydracache-server --test hc2_daemon_process \
        --features od7-read-trace imap_m3::imap_m3_drain_diagnostic \
        -- --ignored --exact --test-threads=1 --nocapture || exit 1
  done
done
```

Для каждого прогона проверить `clean_result.passed=true` и `trace_complete=true` в `timeline.jsonl`. В `m3-read-index.json` нужны `complete=true`, пустой `errors`, положительный `forwarded_puts` и одна связанная цепочка fingerprint на каждую попытку SDK. В логах писателей сверить противоположные слоты входа и исходные поколения подключений.

## Повторный проход 027.5b3.2

Под `od7-read-trace` владелец пишет один признак решения с fingerprint принятого `OwnerCall`. `put_entered` ставится непосредственно перед `execute_forwarded_put`. `route_refused` содержит причину и эпохи вызова, транспорта и локального снимка. Если проверка завершилась до получения снимка, локальная эпоха записывается как `null`.

Проверка связывает отправку, приём, решение, оба ответа пересылки, ответ HC/2 и завершение SDK. Для `put_entered` обязателен `PUT_PATH`. При `route_refused` оба ответа пересылки должны иметь вид `refused`, а HC/2 и SDK должны подтвердить соответствующий код отказа. Записи ReadIndex и `PUT_PATH`, в котором фиксируются установка и ACK, делают такой отказ противоречивым. Эффект Raft на партиции с отказом должен быть связан с известным начальным префиксом или выполнением другого прослеженного PUT.

Отсутствующий, повторный и противоречивый признаки дают `missing_forward_route_decision`, `repeated_forward_route_decision` и `conflicting_forward_route_decision` соответственно.

| Сценарий | `complete` | `run_passed` | Ошибка трассы |
|---|---|---|---|
| `late-refusal` | true | false | — |
| `late-refusal-lost-path` | false | false | `missing_put_path` |
| `early-refusal` | true | false | — |
| `early-refusal-lost-reply` | false | false | `missing_forward_owner_reply` |

В `m3-read-index.json` поле `route_refusals` считает ранние отказы с проверенной цепочкой ответов по причинам. `forwarded_puts` считает проверенные трассы с входом в PUT. `run_passed` для режима пересылки требует полной трассы и успешного применения каждой попытки SDK. `clean_result.passed` также учитывает критерии дренирования, наблюдения и сверки реплик.

Исходный дефект воспроизведён пробой тестировщика. `baseline.log` фиксирует одинаковый `missing_put_path` для полного раннего отказа, раннего отказа с потерянным ответом и позднего отказа с потерянным путём. После пробы восстановлен исходный файл и сверена SHA-256.

Первая команда независимо проверяет все 17 причин, потери строк, дубли, противоречия и реальный вызов владельца при расхождении эпох в обе стороны. Существующие ожидания трёх тестов `plan027_b32_tester_*` сохранены. В их данные добавлен признак входа в PUT.

```text
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib --test hc2_daemon_process plan027_b32_ -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --lib --test hc2_daemon_process plan027_ -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib --test hc2_daemon_process plan027_ -- --test-threads=1
cargo +1.94.0 check --locked -p hydracache-server --all-targets --all-features
cargo +1.94.0 clippy --locked -p hydracache-server --all-targets --all-features -- -D warnings
cargo +1.94.0 fmt -p hydracache-server -- --check
```

Сборки Windows выполнялись последовательно с `CARGO_NET_OFFLINE=true`, `CARGO_BUILD_JOBS=4`, `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0` и `CARGO_PROFILE_DEV_DEBUG=0`.

| Журнал | Результат |
|---|---|
| `focused-final.log` | 2 lib и 18 интеграционных тестов прошли |
| `default.log` | 175 lib и 9 интеграционных тестов прошли |
| `trace-suite.log` | 206 lib и 122 интеграционных теста прошли. Прочитано 10 строк 027.5a и 8 расписаний f1A |
| `archive-b1.log` | Один тест, 19 опубликованных строк b1 |
| `check.log`, `clippy.log`, `fmt.log` | Все три команды завершились с кодом 0 |
| `restored.log` | После восстановления повторно прошли 2 lib и 18 интеграционных тестов |

Первый архивный прогон передал пути к фикстурам относительно корня репозитория, а Cargo запускал тесты из каталога пакета. Журналы этой попытки имеют суффикс `-relative-fixtures.log`. В итоговых прогонах файлы прочитаны по путям, разрешённым перед запуском. В тестовом бинарнике с признаком найдены четыре новых маркера диагностики. В default-бинарнике их нет. Результаты и SHA-256 записаны в `test-binary-markers.json`. Совпадение тел трёх тестов тестировщика подтверждает `preserved.json`.

Все восемь намеренных поломок дали падение целевого теста с кодом 101. Проверены инверсия направления эпохи, потеря признака входа, пропуск дубля и противоречия, подмена диагностики потерянного ответа, допуск ReadIndex после отказа, непривязанный эффект Raft и допуск успешного прогона при отказе. После каждой сборки исходник восстановлен, SHA-256 всех изменявшихся при порче файлов совпали с исходными. Имена тестов и хеши записаны в `mutations.json`, вывод каждого теста сохранён в отдельном журнале.

Живой межпроцессный прогон, сборка Linux-ветки стенда и замеры стоимости PUT остаются для проверки на Linux. Реальный вызов владельца в этом проходе проверен на локальной Raft-фикстуре.

## Третий проход 027.5b3.2 после review1

| Файл | Изменение |
|---|---|
| `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs` | Эффекты на партициях писателей привязаны к начальному посеву или к отдельным трассам PUT. Правило действует для прямых и пересланных писателей. Для каждого индекса Raft в прогоне сверяются хеш и терм записи, в том числе у неэффективных повторов. В подтверждении учитывается терм именно применённой записи. Обычная проверка ACK сверяет узлы из идентификаторов стенда с парой размещения писателя. |
| `crates/hydracache-server/tests/support/imap_m3_forward_trace.rs` | `admission_refused` связывается с принятым вызовом по fingerprint и проверяется вместе с обоими ответами пересылки, HC/2 и завершением SDK. Дубли, несовместимые решения и исполнение после отказа отклоняются. |
| `crates/hydracache-server/tests/hc2_daemon_process.rs`, `crates/hydracache-server/tests/support/imap_m3_clean.rs`, `crates/hydracache-server/tests/support/od7_grid189.rs` | Чистый стенд с `od7-read-trace` включает сбор Raft-строк для прямых писателей и для пересылки. Явное значение `HYDRACACHE_M3_EPOCH` сохраняет приоритет. |
| `crates/hydracache-server/src/imap_hc2_route.rs` | Закрытый и исчерпанный семафор дают отдельные причины отказа. Входной узел проверяет срок после сверки fingerprint, до вывода `ingress_reply`. |
| `crates/hydracache-server/src/imap_value_plane.rs`, `crates/hydracache-server/src/imap_put_path.rs` | Ошибка подготовки входа фиксируется как отказ допуска. Признак `put_entered` пишется при создании `Trace`, для которой гарантирован выпуск `PUT_PATH` при завершении или отмене. |
| `crates/hydracache-server/src/hc2_m3_reply.rs`, `crates/hydracache-server/src/imap_put_route_tests.rs` | Реальный вызов владельца проверяется с закрытым и исчерпанным семафором и превышением размера значения. В тесте входного узла диагностический вывод задержан на 3 мс по остановленным часам Tokio. Проверены ответы за 1 мс до срока, ровно в срок и на 1 мс позже. |

Архив f1A содержит физическую повторную отправку из исходного термина 1 в терм 2. Например, у `RedeliverOldFirst` и `RedeliverNewFirst` эффект и срез подтверждения относятся к термину 2. b2c также допускает новый ReadIndex и продолжение в новом термине. Срез подтверждения читается под той же блокировкой Raft, что и применённый префикс, поэтому терм применённой записи не может превышать терм этого среза. Одинаковые наблюдения одной записи на разных репликах и повтор хеша на другом индексе допустимы.

Для писателя 1 ожидается резерв из слота 2, для писателя 2 — из слота 1. Проверены согласованные подмены ролей, ожидаемого и полученного ответа и итогового ACK на посторонний узел и узел из слота 0. В положительной проверке после ухода лидера генератор строк Raft берёт терм из архивного среза. Прежняя константа 3 противоречила термину 1 этого среза.

При полном отказе допуска ожидаются `complete=true` и `run_passed=false`. После `put_entered` потеря `PUT_PATH` даёт `complete=false` с `missing_put_path`. Коды HC/2 и SDK, поля транспортных сообщений и правила default-сборки сохранены. Тела трёх `plan027_b32_tester_*` сверены по SHA-256 со снимком предыдущего прохода.

### Проверки третьего прохода

Журналы находятся в `.tmp/plan027-b32/fix2/`. В `red-tests.log` шесть интеграционных регрессий падают на исходном валидаторе. В `red-lib.log` две серверные регрессии воспроизводят ложное `put_entered` при закрытом допуске и потерю успешного ответа, пришедшего до срока.

Команды выполнялись на Windows одной сборкой за раз. Для Cargo заданы `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_BUILD_JOBS=4` и `CARGO_NET_OFFLINE=true`.

| Команда | Результат | Журнал |
|---|---|---|
| `cargo +1.94.0 test --locked -p hydracache-server --lib --test hc2_daemon_process plan027_ -- --test-threads=1 --nocapture` | 176 lib и 9 интеграционных тестов прошли | `default.log` |
| Та же команда с `--features od7-read-trace`, `PLAN027_5A_M3_FIXTURES`, `PLAN027_F1A_M3_FIXTURES` и `PLAN027_F1A_REINSTALL_FIXTURES` | 208 lib и 129 интеграционных тестов прошли. Прочитаны 10 строк 027.5a и 8 расписаний f1A | `trace-suite.log` |
| `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process plan027_owner_continuation_replays_captured_server_rows -- --test-threads=1 --nocapture` с b1 в `PLAN027_5A_M3_FIXTURES` | 1 тест, прочитаны 19 опубликованных строк b1 | `archive-b1.log` |
| `python .tmp/plan027-b32/fix2/run.py compare` | Все 126 решений совпали с HEAD и предыдущей рабочей версией. Приняты 42 исходные записи, отклонены 84 изменённые, включая совпадение кодов отказа | `direct-archives.log`, `direct-archive-comparison.json` |
| `cargo +1.94.0 check --locked -p hydracache-server --all-targets --all-features` | Код выхода 0 | `check.log` |
| `cargo +1.94.0 clippy --locked -p hydracache-server --all-targets --all-features -- -D warnings` | Код выхода 0 | `clippy.log` |
| `cargo +1.94.0 fmt -p hydracache-server -- --check` | Код выхода 0 | `fmt.log` |
| `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib --test hc2_daemon_process plan027_b32_ -- --test-threads=1 --nocapture` | После восстановления прошли 4 lib и 25 интеграционных тестов | `focused-final.log` |

`python .tmp/plan027-b32/fix2/run.py mutate` обнаружил восемь намеренных поломок. Каждая сборка дошла до одного ожидаемого падения теста и вернула 101. Проверены пропуск непривязанного эффекта, игнорирование расхождения хеша и терма по отдельности, допустимость будущего терма, ACK уходящего узла, ошибочная обработка причины допуска, принятие исполнения после отказа допуска и проверка срока после записи диагностики. В `mutations.json` записаны целевые тесты и SHA-256 исходных и восстановленных файлов. Для поломок и архивного сравнения использовалось побайтное восстановление из памяти, временных копий исходников на диске нет.

Для независимой проверки из корня проекта доступны следующие команды.

```powershell
python .tmp/plan027-b32/fix2/run.py focused
python .tmp/plan027-b32/fix2/run.py gates
python .tmp/plan027-b32/fix2/run.py compare
python .tmp/plan027-b32/fix2/run.py mutate
python .tmp/plan027-b32/fix2/run.py focused
python .tmp/plan027-b32/fix2/run.py preserved
```

`gates` задаёт пути архивов 027.5a и f1A и отдельно повторяет b1. `compare` использует общие входы и таблицу решений из прошлого прогона тестировщика. Живой Linux-стенд, включая запуск с одним и двумя пересланными писателями и уходом лидера, и стоимость трассировки остаются непроверенными. `rustup target list --installed --toolchain 1.94.0` показал единственную цель `x86_64-pc-windows-msvc`. Проверка срока выполнена локально на управляемых часах.

## Четвёртый проход 027.5b3.2 после review2

| Файл в `crates/hydracache-server` | Изменение |
|---|---|
| `tests/support/imap_m3_read_index_trace.rs` | Один начальный посев в прогоне может иметь один эффективный индекс. Совпадающие записи реплик и последующие самостоятельные PUT принимаются. Для каждого `(run, index)` сверяются терм записи и хеш из всех применений EPOCH и эффектов PUT_RAFT. Для повторных наблюдений одной записи на одной реплике сверяются `result` в EPOCH и поля `proposal`, `before`, `after`, `result` в PUT_RAFT. |
| `src/imap_hc2_route.rs` | Строка `ingress_reply` под `od7-read-trace` содержит уже вычисленный `reply_expired`. Момент проверки срока и формирование ответа HC/2 сохранены. |
| `tests/support/imap_m3_forward_trace.rs`, `tests/support/imap_m3_read_index_trace.rs` | Два ответа `stored` с `reply_expired=true` подтверждают законный неизвестный исход входного узла, если PUT владельца прошёл, HC/2 возвращает `Unavailable` с `Never` и SDK подтверждает этот отказ. При отсутствующем или ложном признаке такой отказ отклоняется. Прежние строки успешного ответа без поля принимаются. |
| `src/imap_put_route_tests.rs` | Проверка на управляемых часах сверяет фактические ответы владельца и входного узла, а также записанный `reply_expired` при задержке диагностического вывода на 3 мс. |

В `red-trace.log` пять новых проверок падают на исходном валидаторе. Исходный `forward_reply_mismatch` при `stored` и отказе HC/2 также зафиксирован в `tester3/additional.log`. В `red-lib.log` штатный ответ на входе приходит без требуемого поля. `red-put-raft-result.log` воспроизводит ложное `complete=true`, когда одна реплика показывает тот же индекс как `effective` и `duplicate`. Все прогоны регрессий дошли до тела теста и вернули 101. Проверки раннего и позднего отказов из предыдущего прохода входят в `plan027_b32_`.

| Отступ от срока входного узла | `reply_expired` | Исход входного узла | `complete` | `run_passed` |
|---|---|---|---|---|
| −1 мс | false | `Stored` | true | true |
| 0 мс | true | `Unavailable` | true | false |
| +1 мс | true | `Unavailable` | true | false |

Таблица сверена двумя тестами. Серверный тест исполняет PUT и возвращает ответ через управляемую точку доставки. Интеграционный тест подаёт три соответствующие цепочки в `owner_records` и `reconcile`, включая путь PUT, Raft, оба ответа пересылки, HC/2 и завершение SDK. Для двух поздних ответов проверено отсутствие признака, для всех трёх проверена его инверсия.

### Проверки четвёртого прохода

Журналы находятся в `.tmp/plan027-b32/fix3/`. Сборки на Windows шли последовательно с `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_BUILD_JOBS=4` и `CARGO_NET_OFFLINE=true`.

Для независимой проверки из корня проекта доступны команды.

```powershell
python .tmp/plan027-b32/fix3/run.py focused compare gates
python .tmp/plan027-b32/fix3/run.py mutate focused preserved
```

`compare` повторяет 126 решений по сохранённой таблице HEAD и предыдущей рабочей версии. Дополнительная проверка f1A строит строки обоих источников из архивного случая `RedeliverOldFirst`. Пара с термами 1 и 2 на индексах 7 и 8 проходит, та же пара на индексе 7 отклоняется. Первый запуск временной пробы остановился на BOM в тексте тестировщика. После чтения с `utf-8-sig` обе проверки исполнились. Первый журнал сохранён как `direct-archives-bom.log`.

| Команда | Результат | Журнал |
|---|---|---|
| `cargo +1.94.0 test --locked -p hydracache-server --lib --test hc2_daemon_process plan027_ -- --test-threads=1 --nocapture` | 176 lib и 9 интеграционных тестов прошли | `default.log` |
| Та же команда с `--features od7-read-trace` и архивами 027.5a и f1A | 208 lib и 135 интеграционных тестов прошли. Прочитано 10 строк 027.5a и 8 расписаний f1A | `trace-suite.log` |
| Trace-команда с `--test hc2_daemon_process plan027_owner_continuation_replays_captured_server_rows -- --test-threads=1 --nocapture` и b1 в `PLAN027_5A_M3_FIXTURES` | 1 тест прошёл, прочитано 19 опубликованных строк b1 | `archive-b1.log` |
| `python .tmp/plan027-b32/fix3/run.py compare` | 126 совпадений, включая коды отказов. Приняты 42 оригинала, отклонены 84 изменённых входа. Проба физической повторной доставки f1A прошла | `direct-archives.log`, `direct-archive-comparison.json` |
| `cargo +1.94.0 check --locked -p hydracache-server --all-targets --all-features` | Код выхода 0 | `check.log` |
| `cargo +1.94.0 clippy --locked -p hydracache-server --all-targets --all-features -- -D warnings` | Код выхода 0 | `clippy.log` |
| `cargo +1.94.0 fmt -p hydracache-server -- --check` | Код выхода 0 | `fmt.log` |
| Trace-команда с `--lib --test hc2_daemon_process plan027_b32_ -- --test-threads=1` | 4 lib и 31 интеграционный тест прошли | `focused-final.log` |

Семь разных намеренных поломок обнаружены целевыми тестами с кодом 101. Проверены пропуск второго посева, исключение из сверки EPOCH и PUT_RAFT по отдельности, пропуск противоречивых `result` в EPOCH и PUT_RAFT, принятие позднего ответа без признака и подмена признака на входе. Четыре из этих поломок проверены на итоговой версии. `mutations.json`, `put-raft-result-mutation.json` и `mutations-final.json` содержат SHA-256 до каждой серии и после каждого восстановления. Последний `focused-final.log` получен после восстановления. В `preserved.json` сверены исходники из контрольного снимка тестировщика, `Cargo.lock` и три исходных теста `plan027_b32_tester_*`.

Временные пробы и поломки восстанавливались побайтно из памяти. Проверки выполнены на Windows. Живой Linux-стенд, сборка Linux-ветки стенда и замеры стоимости трассировки остаются за пределами этого прогона.

## Пятый проход 027.5b3.2 по review3

| Файл в `crates/hydracache-server` | Изменение |
|---|---|
| `tests/support/imap_m3_read_index_trace.rs` | Строки применения EPOCH и эффекта PUT_RAFT сохраняют слот участника и номер строки исходного файла. `node` сверяется с Raft ID этого слота из `node-identity.json`. `run` сверяется с настройкой запуска. Для чтения без ожидаемой метки действует одна метка на процесс, общая для EPOCH и PUT_RAFT. Применение сертификата пересланного PUT на владельце проверяется по строке приёма в том же файле. |
| `tests/support/imap_m3_forward_trace.rs` | Связанный по fingerprint вызов предоставляет слот и строку приёма владельцем для проверки порядка. |
| `tests/support/imap_m3_read_index_trace.rs` | Один эффективный вход Raft связывается максимум с одним успешным вызовом `(generation, correlation)`. Совпадающие наблюдения разных реплик и неэффективная физическая повторная доставка в рамках вызова допустимы. |
| `tests/support/imap_m3_clean.rs`, `tests/hc2_daemon_process.rs` | Стенд выбирает `run` до запуска трёх процессов и передаёт одну метку процессам и валидатору. Явное `HYDRACACHE_M3_EPOCH` сохраняет приоритет. Метка по умолчанию включает режим, PID и время запуска. Выбранная метка записывается в `timeline.jsonl` событием `raft_trace_run`. |

В `red.log` все четыре новые регрессии дошли до тела теста и упали с кодом 101. Исходный валидатор выдавал `complete=true` для чужого узла, чужого прогона, применения до приёма и общего эффекта двух успешных вызовов. Положительные проверки покрывают наблюдение эффекта на реплике с меньшим номером строки и физическую повторную доставку f1A на другом индексе.

### Проверки пятого прохода

Журналы находятся в `.tmp/plan027-b32/fix4/`. Сборки на Windows выполнялись последовательно с `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_BUILD_JOBS=4` и `CARGO_NET_OFFLINE=true`.

| Команда | Результат | Журнал |
|---|---|---|
| `cargo +1.94.0 test --locked -p hydracache-server --lib --test hc2_daemon_process plan027_ -- --test-threads=1 --nocapture` | 176 lib и 9 интеграционных тестов прошли | `default.log` |
| Та же команда с `--features od7-read-trace` и архивами 027.5a и f1A | 208 lib и 139 интеграционных тестов прошли. Прочитано 10 строк 027.5a и 8 расписаний f1A | `trace-suite.log` |
| Trace-команда с `--test hc2_daemon_process plan027_owner_continuation_replays_captured_server_rows -- --test-threads=1 --nocapture` и b1 в `PLAN027_5A_M3_FIXTURES` | 1 тест прошёл, прочитано 19 опубликованных строк b1 | `archive-b1.log` |
| `python -B .tmp/plan027-b32/fix4/run.py compare` | Совпали все 126 решений 027.5a, b1 и f1A, включая коды отказов. Приняты 42 оригинала, отклонены 84 изменённых входа. Проба повторной доставки f1A прошла | `direct-archives.log`, `direct-archive-comparison.json` |
| `cargo +1.94.0 check --locked -p hydracache-server --all-targets --all-features` | Код выхода 0 | `check.log` |
| `cargo +1.94.0 clippy --locked -p hydracache-server --all-targets --all-features -- -D warnings` | Код выхода 0 | `clippy.log` |
| `cargo +1.94.0 fmt -p hydracache-server -- --check` | Код выхода 0 | `fmt.log` |
| Trace-команда с `--lib --test hc2_daemon_process plan027_b32_ -- --test-threads=1` | После восстановления прошли 4 lib и 35 интеграционных тестов | `focused-final.log` |

Четыре намеренные поломки дали по одному падению соответствующей регрессии с кодом 101. Проверены пропуск сверки узла, пропуск ожидаемого прогона, пропуск локального порядка и повторное присвоение эффекта вызовам одного писателя. После каждой поломки исходник восстановлен побайтно. `mutations.json` содержит исходные, изменённые и восстановленные SHA-256. `preserved.json` подтверждает SHA-256 серверного кода, `Cargo.lock` и тел трёх исходных тестов `plan027_b32_tester_*` относительно четвёртого прохода.

Для независимой проверки из корня проекта доступны команды.

```powershell
python -B .tmp/plan027-b32/fix4/run.py gates compare
python -B .tmp/plan027-b32/fix4/run.py mutate focused preserved
```

Пункты 1, 2, 4, 6 и 7 относятся к 027.6. Живой Linux-стенд, компиляция Linux-ветки стенда и стоимость трассировки остаются непроверенными. При явном `HYDRACACHE_M3_EPOCH` метку для разных прогонов задаёт вызывающая сторона.

## Шестой проход 027.5b3.2 по широкому прогону Claude

В `tests/support/imap_m3_read_index_trace.rs` сверка ролей с размещением стенда для прямого PUT выполняется после прежних проверок трассы. До исправления `validate_writer_replica_roles` первой видела два резерва в подтверждении с одним ожидаемым резервом и возвращала `invalid_confirmation_roles`. Теперь в этом случае `validate_backup_count` возвращает `invalid_backup_count`. Исходное ожидание `plan020_trace_accepts_confirmation_after_refresh` сохранено. Сверка размещения по-прежнему обязательна при наличии идентификаторов стенда. Для пересылки она выполняется на прежнем месте.

В `tests/support/imap_m3_forward_trace.rs` добавлены тесты, которые вызывают `ForwardHop::validate` и `validate_path` напрямую. Так каждый пример проверяет нужный код ошибки без влияния предыдущих стадий разбора. Ответ входного узла от другого участника и приём значения с другим хешем имеют отдельные регрессии.

### Условия и тесты

К каждому имени в таблице добавляется префикс `plan027_b32_fix5_`. Имена в последнем столбце соответствуют файлам `mutation-<имя>.log`.

| Условие | Тест | Намеренная поломка |
|---|---|---|
| Присутствуют отправка, приём, решение маршрута, ответ владельца и ответ входа | `requires_one_of_each_hop_stage` | `send-missing`, `receive-missing`, `decision-missing`, `owner-reply-missing`, `ingress-reply-missing` |
| Отправка, приём и оба ответа встречаются по одному разу | `requires_one_of_each_hop_stage` | `hop-duplicate` |
| Решение не повторяется и не конфликтует с решением другого вида | `requires_one_of_each_hop_stage` | `decision-duplicate`, `decision-conflict` |
| Поколение отправки равно поколению писателя | `checks_each_hop_role_and_identity` | `writer-generation` |
| Поколение и корреляция в ответе входа совпадают с отправкой | `checks_each_hop_role_and_identity` | `returned-generation`, `returned-correlation` |
| Отправка записана входным участником | `checks_each_hop_role_and_identity` | `sent-member` |
| Ответ входа записан входным участником | `rejects_ingress_reply_from_another_member` | `returned-member` |
| Приём, решение маршрута и ответ владельца записаны участником-писателем | `checks_each_hop_role_and_identity` | `received-member`, `decision-member`, `owner-reply-member` |
| Хеш принятого владельцем значения совпадает с отправленным | `rejects_received_value_with_another_hash` | `received-value` |
| Хеш отправленного значения совпадает с хешем вызова SDK | `checks_sent_value_against_the_attempt` | `sdk-value` |
| Раздел SDK совпадает с разделом отправки, раздел приёма совпадает с разделом отправки | `checks_each_route_field` | `sdk-partition`, `received-partition` |
| Эпоха отправки ненулевая, эпоха приёма совпадает с ней | `checks_each_route_field` | `zero-epoch`, `received-epoch` |
| На входе отправка предшествует ответу входа, а ответ входа предшествует ответу HC/2 | `checks_each_hop_order_boundary` | `send-before-ingress-reply`, `ingress-before-hc2-reply` |
| У владельца приём предшествует решению, а решение предшествует ответу владельца | `checks_each_hop_order_boundary` | `receive-before-decision`, `decision-before-owner-reply` |
| Для `put_entered` эпохи вызова и локального снимка совпадают с отправкой | `checks_each_route_decision_guard` | `put-call-epoch`, `put-local-epoch` |
| Для `admission_refused` совпадает эпоха вызова и причина относится к допуску | `checks_each_route_decision_guard` | `admission-call-epoch`, `admission-reason` |
| Для `route_refused` совпадает эпоха вызова, причина относится к маршруту и соотношение эпох допустимо для причины | `checks_each_route_decision_guard` | `route-call-epoch`, `route-reason`, `route-epoch-relation` |
| Проверка строк исполнения внутри hop применяется только после `put_entered` | `checks_refusal_dispositions` | `put-only-order` |
| Строки `PUT_PATH` сравниваются в журнале владельца и лежат строго между решением и его ответом | `checks_execution_order_on_the_owner` | `path-order-member`, `path-after-decision`, `path-before-owner-reply` |
| Первичные и повторно доставленные чтения владельца следуют за решением. Строки других участников исключены из сравнения | `checks_execution_order_on_the_owner` | `owner-read-order-member`, `owner-read-after-decision`, `owner-reads-in-order-check`, `redelivery-reads-in-order-check` |
| Виды ответа входа и владельца совпадают, а после отказа оба возвращают `refused` | `checks_reply_kinds_expiry_and_applied` | `hop-replies-agree`, `refusal-reply-kind` |
| Признак истечения срока и поля ответа HC/2 образуют допустимую комбинацию с видом ответа владельца | `checks_reply_kinds_expiry_and_applied` | `reply-expired-marker`, `reply-tuple`, `reply-tuple-stored`, `reply-tuple-expired` |
| Допустима комбинация отказа без истечения срока, с пустым ответом HC/2 и без признака применения | `checks_refusal_dispositions` | `reply-tuple-refused` |
| В пересланном `PUT_PATH` отсутствуют эпоха прямого маршрута, обновление, контекст начального чтения, начальная регистрация и признак наблюдаемого начала | `checks_each_forwarded_put_path_field` | `path-direct-route`, `path-refresh`, `path-initial-context`, `path-initial-registration`, `path-observed-initial` |
| При наличии репликации её эпоха совпадает с эпохой пересылки | `checks_each_forwarded_put_path_field` | `path-replication-epoch` |

### Проверки шестого прохода

Журналы находятся в `.tmp/plan027-b32/fix5/`. Команды выполнялись на Windows последовательно с `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_BUILD_JOBS=4` и `CARGO_NET_OFFLINE=true`.

| Команда | Результат | Журнал |
|---|---|---|
| `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process plan020_trace_ -- --test-threads=1` до правки | 11 прошли, 1 упал. Получен `invalid_confirmation_roles` вместо `invalid_backup_count` | `direct-before.log` |
| Та же команда после правки | 12 прошли, включая исходный тест с ожидаемым `invalid_backup_count` | `direct-after.log` |
| `python -B .tmp/plan027-b32/fix5/run.py compare` | Повторена архивная сверка 027.5a, b1 и f1A. Все 126 решений совпали с таблицей HEAD, включая коды отказов. Приняты 42 оригинала, отклонены 84 изменённых входа. Проба повторной доставки f1A прошла | `direct-archives.log`, `direct-archive-comparison.json` |
| `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process plan027_b32_fix5_ -- --test-threads=1` | 12 новых тестов прошли | `focused.log` |
| `python -B .tmp/plan027-b32/fix5/run.py mutate` | Все 54 поломки дали код 101 и падение ровно одного целевого теста на утверждении. После каждой поломки SHA-256 обоих файлов совпали со снимком до серии | `mutations.json`, `mutation-*.log` |
| `python -B .tmp/plan027-b32/fix5/run.py preserved` | SHA-256 подтверждает сохранность серверных исходников и `Cargo.lock` относительно начала прохода | `preserved.json` |
| `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- --test-threads=1` | Итоговый прогон без фильтра. 266 прошли, 1 упал, 7 штатно проигнорированы. Первый прогон дал тот же отказ при 264 прошедших тестах | `full.log`, `full-first.log` |
| `cargo +1.94.0 clippy --locked -p hydracache-server --all-targets --all-features -- -D warnings` | Код выхода 0 | `clippy.log` |
| `cargo +1.94.0 fmt -p hydracache-server -- --check` | Код выхода 0 | `fmt.log` |
| Команда полного прогона с фильтром `real_daemon_shares_hc1_hc2_dispatch_and_exits_on_drain` | Изолированно воспроизведён тот же отказ первого HC/1-запроса, Windows `PermissionDenied` 10013 | `coexistence.log` |

Тест сосуществования HC/1 и HC/2 получает сигнал готовности демона и падает при установлении TCP-соединения. Минимальная проба `python -B -` со стандартным `socket` открыла слушающий сокет и получила тот же код 10013 при локальном подключении без запуска сервера. Результат сохранён в `loopback-probe.log`. Полный прогон остаётся красным в этой среде. Для подтверждения сквозного теста нужен Windows-запуск с разрешённым локальным TCP. Семь сценариев со штатным `ignore` и проверки Linux в этом проходе не запускались.

Для независимой проверки из корня проекта доступны команды.

```powershell
python -B .tmp/plan027-b32/fix5/run.py compare
python -B .tmp/plan027-b32/fix5/run.py mutate
python -B .tmp/plan027-b32/fix5/run.py gates
```

`compare` повторяет прямые трассы и архивную сверку. `mutate` проверяет исходный набор и по одной вносит поломки из таблицы, восстанавливая и сверяя SHA-256 после каждой. `gates` выполняет полный прогон без фильтра, Clippy и проверку формата. Архивные входы для полного прогона перечислены в начале `full.log`.
