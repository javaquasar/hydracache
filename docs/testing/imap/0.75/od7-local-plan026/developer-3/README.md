# PLAN-026 A/B. Доработка по второму ревью

Базовый HEAD `3ab620f205b6bc762692851175e16afa58754928`. Доработка внесена в существующую незакоммиченную правку. [Второе ревью](../reviewer-2.md)

## Изменения

- `crates/hydracache-server/src/imap_primary_policy.rs` связывает входящий ответ с версией наблюдения. При выключенном наблюдении обработчик делает одно атомарное чтение. Версия, узел, term и счётчик сверяются под отдельным mutex. Блокировка охватывает только состояние наблюдения.
- `crates/hydracache-server/src/imap_value_primary.rs` учитывает ответы в допуске `Cancel` и при отказе ReadIndex только для точного поколения источника, которое остаётся допущенным. Для исключённого поколения ответ также сохраняет текущее окно между тиками. Допуск команды по-прежнему проверяет назначение, состав, эпоху, term и свежий ReadIndex.
- `crates/hydracache-cluster-raft/src/read_index.rs` документирует точку решения у последней проверки счётчика под Raft mutex. Ответ после этой точки считается поступившим после решения. Применённый `Cancel` сохраняет подтверждённые данные. Срок ReadIndex проверяется после чтения счётчика и включает ожидание его mutex.
- `crates/hydracache-server/src/imap_put_cutover_tests.rs` проверяет допуск нового поколения через Raft, первый ответ через настоящий `handle`, одну эффективную отмену и последующее повышение сохранённого резерва с прежним сертификатом. Отдельная проверка доставляет обычный heartbeat ACK во время ReadIndex без кворума и сверяет сохранение окна после таймаута. Регрессии запоздалого обработчика меняют наблюдаемый узел либо term и проверяют отмену на границе нового 30-секундного окна.
- `crates/hydracache-server/tests/support/imap_replicated_read_process.rs` проверяет нижнюю границу 28 с, то есть 30 с с допуском на один тик 2 с. Фикстура фиксирует начало остановки источника как более раннюю отметку и проверяет время при наблюдении применённой смены эпохи. В сценарии с удержанным Append граница проверяется уже при появлении предложения в журнале, до искусственной задержки.

## Воспроизведение и мутация

На исходном коде `plan026_new_source_generation_ack_allows_cancel_and_recovery` завершился с кодом 101. Raft применил замену поколения и сохранил назначение. Ответ нового поколения через `handle` привёл к `stale`, исходная волна осталась активной. [Исходная регрессия](red-source-generation.log)

После исправления обе проверки нового поколения прошли. При мутации из общего предиката допуска убрано условие `!expected.source_admitted`. Обе проверки завершились с кодом 101. Свежий ReadIndex оставил волну активной, а при таймауте окно очистилось. После мутации исходник восстановлен побайтно и сверен по SHA-256. Итоговый прогон обычной сборки выполнен после восстановления. [Обе ветки ReadIndex](generation-both-paths.log), [мутация](mutation-source-generation.log), [восстановление исходника](mutation-restoration.log), [прогон после восстановления](default-server-plan026.log)

## Выполненные команды

Среда соответствует предыдущему этапу. Использовались Windows, Rust и Cargo 1.94.0, обычный `target`, `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0` и `CARGO_BUILD_JOBS=4`. Журналы содержат фактические команды и их коды выхода. [Среда](environment.log)

| Выборка | Результат | Журнал команды |
| --- | --- | --- |
| Server `plan026_`, обычная сборка | 21 прошёл | [cargo test](default-server-plan026.log) |
| Server `plan026_`, `od7-read-trace` | 21 прошёл | [cargo test](trace-server-plan026.log) |
| Server `plan024_`, обычная сборка | 9 прошли | [cargo test](default-server-plan024.log) |
| Server `plan020_`, обычная сборка | 33 прошли | [cargo test](default-server-plan020.log) |
| Server `plan019_`, обычная сборка | 10 прошли | [cargo test](default-server-plan019.log) |
| Chitchat `plan026_`, обычная сборка | 1 прошёл | [cargo test](default-chitchat-plan026.log) |
| Raft `plan020_`, обычная сборка, `--lib` | 18 прошли | [cargo test](default-raft-plan020.log) |
| Raft `plan019_`, обычная сборка, `--lib` | 3 прошли | [cargo test](default-raft-plan019.log) |
| Raft `plan020_`, обычная сборка, `--test plan020_put` | 2 прошли | [cargo test](default-raft-integration-plan020.log) |
| Server, Chitchat и Raft, `--all-targets --all-features -- -D warnings` | Код 0 | [cargo clippy](all-features-clippy.log) |
| Server, Chitchat и Raft | Код 0 у трёх пакетов | [cargo fmt Server](fmt-check-hydracache-server.log), [Chitchat](fmt-check-hydracache-cluster-chitchat.log), [Raft](fmt-check-hydracache-cluster-raft.log) |
| Linux-модуль `imap_replicated_read_075` под Windows, обычная сборка и `plan026-process-test` | Код 0 в обеих конфигурациях | [cargo rustc, обычная](linux-fixture-typecheck-default.log), [с процессной feature](linux-fixture-typecheck-process.log) |
| Diff пяти исходников | Код 0 | [git diff --check](diff-check.log) |

Первый прогон Server `plan026_` после правки прошёл 20 тестов. Затем добавлена проверка таймаута ReadIndex, которая вошла в итоговую матрицу. [Первый прогон](default-server-plan026-first.log)

## Независимая проверка и границы

1. Из корня репозитория запустить `sha256sum -c docs/testing/imap/0.75/od7-local-plan026/developer-3/files.sha256`. [Контрольные суммы](files.sha256)
2. Повторить команды из таблицы. Фильтр `plan026_new_source_generation_ack_` отдельно проверяет обе ветки ReadIndex. Фильтр `plan026_late_ack_does_not_extend_window` проверяет смену узла и term.
3. Для мутации временно убрать `!expected.source_admitted ||` из `source_allows_cancel`, повторить фильтр `plan026_new_source_generation_ack_` и сверить два ожидаемых падения. Восстановить исходные байты, сверить SHA-256 и повторить обычный прогон `plan026_`.

Процессный сценарий проверен компилятором. Фактическое время применения отмены предстоит подтвердить запуском процессов под Linux. Нижняя граница в фикстуре измеряется от остановки и включает время обнаружения `Dead` и публикацию статуса.
