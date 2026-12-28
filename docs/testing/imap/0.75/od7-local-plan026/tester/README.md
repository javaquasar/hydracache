# Независимая проверка PLAN-026 A и B

**Вердикт — ПРИНЯТЬ A и B.** Все заказанные Windows-прогоны дали ожидаемый результат. Пределы покрытия пяти расписаний и процессной проверки указаны ниже.

Проверяемая версия — незакоммиченные изменения поверх `3ab620f205b6bc762692851175e16afa58754928`. Требования сверены с [PLAN-026](../../../../../plans/0.75/PLAN-026.md), [описанием правки](../developer-3/README.md) и [третьим ревью](../reviewer-3.md). Входной манифест охватывает 15 изменённых файлов кода и конфигурации. До первого запуска совпали все 15 SHA-256. [Манифест кода](../code.sha256), [сверка до запуска](hashes-before.log)

Среда — Windows, `cargo 1.94.0 (85eff7c80 2026-01-15)`, `rustc 1.94.0 (4a4ef493e 2026-03-02)`, существующий `target`. Для всех запусков заданы `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_BUILD_JOBS=4`. Команды выполнялись последовательно из корня репозитория. До запуска ожидались непустые выборки без `ignored` с кодом 0, по 21 тесту в обеих выборках Server `plan026_` и в каждом повторе, падения тестовых утверждений с кодом 101 для обоих укороченных окон и возврат к 21 успешному тесту после восстановления.

## Критерии приёмки

| Критерий | Статус | Ожидание и результат |
| --- | --- | --- |
| 1. Матрица Server, Raft и Chitchat | **PASS** | Все 19 выборок непустые, все коды 0. Server прошёл 138 тестов в обычной сборке и 140 с `od7-read-trace`, Raft 18 + 2, Chitchat 1. Штатный и trace-прогоны `plan026_` исполнили один набор из 21 теста разными бинарниками. Trace добавил `plan022_old_pending_image_completes_before_the_new_put` и `plan019_deadline_path`. |
| 2. Десять последовательных повторов | **PASS** | 10/10 запусков, 210/210 тестов. Имена тестов и SHA-256 бинарника совпали со штатным прогоном. Каждый запуск выборки занял от 1,35 до 2,90 с по libtest. В этой серии нестабильность не проявилась. |
| 3. Мутации и восстановление | **PASS** | 20 с — 7 ожидаемых падений из 21, 0 с — 17 из 21, оба кода 101. Оба варианта пересобраны, хеши бинарников различаются. Исходник восстановлен побайтно. После пересборки все 21 тест прошли, финальная сверка 15/15 SHA-256. [Сверка при восстановлении](hashes-restored.log), [итоговая сверка](hashes-after.log) |
| 4. Чтение кода по пунктам 1–5 третьего ревью | **PASS** | Все пять пунктов сверены по коду. Полные комбинированные расписания отмечены ниже как **НЕ ПРОВЕРЕНО**. |

Всего 32 запуска, 572 выполнения тестов и 0 `ignored`. В матрице, повторах и после восстановления прошли 530/530. В мутациях выполнены 42 теста, из которых 24 выявили укороченное окно, 18 прошли.

## Команды и первичные результаты

Столбец «Вне фильтра» показывает тесты, исключённые заданной выборкой libtest. «Пропущено» соответствует `ignored` внутри выборки. Отдельные строки тестов сверены с итогами libtest и кодами выхода. Полные команды, наборы тестов и SHA-256 запущенных `.exe` записаны в журналах. [Коды выхода](exits.log), [контрольные суммы артефактов](files.sha256)

| Запуск и журнал | Команда | Код | Выполнено | Прошло | Упало | Пропущено | Вне фильтра | Критерий |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| [server-default-plan026](server-default-plan026.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan026_ -- --test-threads=1` | 0 | 21 | 21 | 0 | 0 | 376 | PASS |
| [server-default-plan024](server-default-plan024.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan024_ -- --test-threads=1` | 0 | 9 | 9 | 0 | 0 | 388 | PASS |
| [server-default-plan022](server-default-plan022.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan022_ -- --test-threads=1` | 0 | 58 | 58 | 0 | 0 | 339 | PASS |
| [server-default-plan020](server-default-plan020.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan020_ -- --test-threads=1` | 0 | 33 | 33 | 0 | 0 | 364 | PASS |
| [server-default-plan019](server-default-plan019.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan019_ -- --test-threads=1` | 0 | 10 | 10 | 0 | 0 | 387 | PASS |
| [server-default-partition_recovery](server-default-partition_recovery.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib partition_recovery -- --test-threads=1` | 0 | 1 | 1 | 0 | 0 | 396 | PASS |
| [server-default-primary_policy](server-default-primary_policy.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib primary_policy -- --test-threads=1` | 0 | 1 | 1 | 0 | 0 | 396 | PASS |
| [server-default-imap_ops](server-default-imap_ops.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib imap_ops -- --test-threads=1` | 0 | 5 | 5 | 0 | 0 | 392 | PASS |
| [server-trace-plan026](server-trace-plan026.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace plan026_ -- --test-threads=1` | 0 | 21 | 21 | 0 | 0 | 461 | PASS |
| [server-trace-plan024](server-trace-plan024.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace plan024_ -- --test-threads=1` | 0 | 9 | 9 | 0 | 0 | 473 | PASS |
| [server-trace-plan022](server-trace-plan022.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace plan022_ -- --test-threads=1` | 0 | 59 | 59 | 0 | 0 | 423 | PASS |
| [server-trace-plan020](server-trace-plan020.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace plan020_ -- --test-threads=1` | 0 | 33 | 33 | 0 | 0 | 449 | PASS |
| [server-trace-plan019](server-trace-plan019.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace plan019_ -- --test-threads=1` | 0 | 11 | 11 | 0 | 0 | 471 | PASS |
| [server-trace-partition_recovery](server-trace-partition_recovery.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace partition_recovery -- --test-threads=1` | 0 | 1 | 1 | 0 | 0 | 481 | PASS |
| [server-trace-primary_policy](server-trace-primary_policy.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace primary_policy -- --test-threads=1` | 0 | 1 | 1 | 0 | 0 | 481 | PASS |
| [server-trace-imap_ops](server-trace-imap_ops.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace imap_ops -- --test-threads=1` | 0 | 5 | 5 | 0 | 0 | 477 | PASS |
| [raft-lib-plan020](raft-lib-plan020.log) | `cargo +1.94.0 test --locked -p hydracache-cluster-raft --lib plan020_ -- --test-threads=1` | 0 | 18 | 18 | 0 | 0 | 56 | PASS |
| [raft-integration-plan020](raft-integration-plan020.log) | `cargo +1.94.0 test --locked -p hydracache-cluster-raft --test plan020_put plan020_ -- --test-threads=1` | 0 | 2 | 2 | 0 | 0 | 0 | PASS |
| [chitchat-lib-plan026](chitchat-lib-plan026.log) | `cargo +1.94.0 test --locked -p hydracache-cluster-chitchat --lib plan026_ -- --test-threads=1` | 0 | 1 | 1 | 0 | 0 | 11 | PASS |
| [repeat-01](repeat-01.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan026_ -- --test-threads=1` | 0 | 21 | 21 | 0 | 0 | 376 | PASS |
| [repeat-02](repeat-02.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan026_ -- --test-threads=1` | 0 | 21 | 21 | 0 | 0 | 376 | PASS |
| [repeat-03](repeat-03.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan026_ -- --test-threads=1` | 0 | 21 | 21 | 0 | 0 | 376 | PASS |
| [repeat-04](repeat-04.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan026_ -- --test-threads=1` | 0 | 21 | 21 | 0 | 0 | 376 | PASS |
| [repeat-05](repeat-05.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan026_ -- --test-threads=1` | 0 | 21 | 21 | 0 | 0 | 376 | PASS |
| [repeat-06](repeat-06.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan026_ -- --test-threads=1` | 0 | 21 | 21 | 0 | 0 | 376 | PASS |
| [repeat-07](repeat-07.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan026_ -- --test-threads=1` | 0 | 21 | 21 | 0 | 0 | 376 | PASS |
| [repeat-08](repeat-08.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan026_ -- --test-threads=1` | 0 | 21 | 21 | 0 | 0 | 376 | PASS |
| [repeat-09](repeat-09.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan026_ -- --test-threads=1` | 0 | 21 | 21 | 0 | 0 | 376 | PASS |
| [repeat-10](repeat-10.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan026_ -- --test-threads=1` | 0 | 21 | 21 | 0 | 0 | 376 | PASS |
| [mutation-20](mutation-20.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan026_ -- --test-threads=1` | 101 | 21 | 14 | 7 | 0 | 376 | PASS |
| [mutation-0](mutation-0.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan026_ -- --test-threads=1` | 101 | 21 | 4 | 17 | 0 | 376 | PASS |
| [restored-plan026](restored-plan026.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib plan026_ -- --test-threads=1` | 0 | 21 | 21 | 0 | 0 | 376 | PASS |

После восстановления Cargo заново скомпилировал Server. Хеш пересобранного `.exe` отличается от первоначального. Проверяемая версия подтверждена хешами исходников и параметрами сборки. Обе сборки исполнили один набор из 21 теста. [Начальный прогон](server-default-plan026.log), [прогон после восстановления](restored-plan026.log)

## Воспроизведение отрицательных прогонов

Сохранить байты `crates/hydracache-server/src/imap_primary_policy.rs`, заменить `Duration::from_secs(30)` в объявлении `ORPHAN_WINDOW` на `Duration::from_secs(20)` или `Duration::from_secs(0)` и выполнить указанную в таблице команду Server `plan026_`. Для короткой проверки использовать фильтр `plan026_dead_source_before_seed_recovers`. С обоими значениями он падает на `imap_partition_damage_tests.rs:695`: к тику на 29,999 с волна уже отменена. С окном 0 с `plan026_late_ack_does_not_extend_window_for_new_source` также падает на первом тике (`imap_put_cutover_tests.rs:2153`). С окном 20 с тот же тест падает на тике через 29 с нового наблюдения (`imap_put_cutover_tests.rs:2179`). После прогона восстановить сохранённые байты, сверить `code.sha256` и повторить штатную выборку. [Исходные байты](imap_primary_policy.rs.original), [хеши временных вариантов](mutation-inputs.log)

## Расписания из пункта 4 ревью

| № | Сверка кода | Что проверяют существующие тесты | Полное расписание |
| --- | --- | --- | --- |
| 1 | **PASS.** `imap_primary_policy.rs:151,208–220` определяет, допущено ли точное поколение, и сохраняет старый счётчик между тиками для исключённого источника. `imap_value_primary.rs:256–288` применяет это исключение и после таймаута, и при допуске `Cancel`. | `imap_put_cutover_tests.rs:1943–2117` в двух отдельных фикстурах применяет замену поколения через Raft и первым доставляет ACK нового поколения через `handle`. В одной подтверждается таймаут без изменения окна и журнала. Во второй подтверждаются один `Cancel`, смена эпохи и повышение сохранённой копии с прежним сертификатом. | **НЕ ПРОВЕРЕНО.** Ветка таймаута завершается сразу после проверок. Несколько последовательных попыток с восстановлением кворума и повышением в одной фикстуре отсутствуют. `plan026_no_quorum_and_lost_cancel_reply` покрывает последовательную работу с кворумом для другого случая. |
| 2 | **PASS.** `imap_primary_policy.rs:31–55,208–220` выдаёт отдельную версию каждому новому наблюдению. Если тики обработали обе смены `A → B → A` при прежнем term, ACK, захвативший версию первого A, отбрасывается по версии под mutex. | `imap_put_cutover_tests.rs:2121–2195` откладывает ACK с помощью `defer_ack` и проверяет окно при одной смене источника либо term. Ветка смены term включает ACK с повышенным term. | **НЕ ПРОВЕРЕНО.** Нет возврата к A при прежнем term с доставкой отложенного ACK после второй смены. Смена источника отдельно могла бы отсеять такой ACK по идентификатору. |
| 3 | **PASS.** `imap_primary_policy.rs:39–62,106–109,204–231` очищает наблюдаемый источник, затем заново назначает версию и устанавливает `first_seen`. ACK старой версии отбрасывается как между `clear()` и `watch()`, так и после `watch()` того же источника с прежним term. | `imap_put_cutover_tests.rs:1640–1710,2690–2733` проверяет исчезновение `Dead` и запуск нового окна. Тесты `defer_ack` отдельно проверяют смену версии. | **НЕ ПРОВЕРЕНО.** Нет теста, который задерживает ACK через `clear()`, заново наблюдает тот же источник с прежним term и проверяет 30-секундную границу после доставки ACK. |
| 4 | **PASS.** В `read_index.rs:576–614` чтение счётчика под mutex наблюдения предшествует сверке deadline, поэтому задержка захвата входит в бюджет. В `grid_host.rs:4708–4745` обработчик завершает запись ACK до входа в Raft. В `imap_primary_policy.rs:39–68` под mutex наблюдения нет `await` или обращения к Raft. | `imap_put_cutover_tests.rs:1890–1929,2199–2305` проверяет регистрацию ACK при удерживаемом Raft mutex и отдельно просроченный готовый ReadIndex, задержанный перед предложением. В обоих случаях журнал сохраняется. | **НЕ ПРОВЕРЕНО.** Нет удержания именно mutex наблюдения до истечения deadline готового ReadIndex. Тест с паузой перед предложением пропустил бы перестановку проверки deadline перед чтением счётчика. |
| 5 | **PASS.** `imap_primary_policy.rs:213–237` начинает новое окно при изменении счётчика. `imap_value_primary.rs:259–274` при таймауте считает изменившийся счётчик действующего источника потерей свидетельства, а `imap_primary_policy.rs:252–257` очищает наблюдение. | `imap_put_cutover_tests.rs:2199–2305` доставляет ACK действующего источника после готового ReadIndex и проверяет отсутствие записи, запрет через 29,999 с нового окна и отмену на 30 с. `plan026_slow_live_drain_is_not_cancelled` повторяет ACK действующего источника перед тиками. Тест таймаута с ACK использует уже другое поколение. | **НЕ ПРОВЕРЕНО.** Нет доставки ACK действующего источника ровно на 29,999 с старого окна и отдельного таймаута ReadIndex с ACK того же допущенного источника. |

## Пределы проверки и замечания к расписанию

- Для процессной фикстуры замечание P3 воспроизводится расчётом. Если остановка началась в `t=0`, `Dead` впервые наблюдалось в `t=10`, а ошибочный `Cancel` предложен после 20 с окна, в `t=30` проверка от остановки уже проходит порог 28 с. Опрос статуса может обнаружить предложение или применение ещё позже. При удержанном Append отсчёт заканчивается при обнаружении записи до искусственной задержки, но момент первого `Dead` по-прежнему отсутствует. `crates/hydracache-server/tests/support/imap_replicated_read_process.rs:1060–1075,1095–1099,1123–1128`.
- Проверка регистрации ACK под удерживаемым Raft mutex использует отдельный поток и 2 с реального времени на планирование. Это потенциальный источник ложного падения под сильной нагрузкой. Проверки границ окна в Server используют остановленные часы Tokio и управляемую доставку сообщений in-process. Chitchat использует реальный детектор и часы с `ChannelTransport` в одном процессе. Эти проверки не дают замеров задержки восстановления в развёртывании.
- **НЕ ПРОВЕРЕНО.** Linux-сценарии и Linux-мутации из пунктов 6–7 третьего ревью отнесены к проверке Claude. Мутации исходного плана для других предикатов также находятся за пределами поручения. Сохранённые результаты разработчика использованы для сверки ожиданий по версии и выборкам.

Для сверки артефактов из корня репозитория использовать `sha256sum -c docs/testing/imap/0.75/od7-local-plan026/tester/files.sha256`.
