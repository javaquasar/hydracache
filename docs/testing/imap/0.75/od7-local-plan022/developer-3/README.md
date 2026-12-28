# PLAN-022. Исправления по третьему ревью

Проверки выполнены локально в Windows на Rust 1.94.0. Сборки запускались последовательно в обычном `target` с `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0` и `CARGO_BUILD_JOBS=4`. Тесты шли с `--test-threads=1`. Замеры свободного места на C: сохранены в журналах.

## Результаты по замечаниям

| Пункт | Изменение и проверка | Красный прогон | Зелёный прогон |
|---|---|---|---|
| 1. Legacy `Replay` после чужой M | `imap_value_plane.rs` проверяет D перед возвратом `InstallResult::Replay` при `completed`. `imap_value_pending.rs` содержит тестовую точку `ReplaySuccessor`. `plan022_legacy_put_replay_after_predecessor_deadline` и `plan022_legacy_delete_replay_after_predecessor_deadline` доводят часы до D−1, D и D+1 после `install`. Журналы обеих копий доказывают отсутствие Q во всех шести случаях. | Оба теста упали. PUT вернул `Stored`, удаление вернуло `Invalidated` во всех трёх точках. [Журнал](01-red.log) | Оба теста прошли в обеих сборках. На D−1 сохраняется ответ без версии, на D и D+1 возвращается `before_apply()`. |
| 2. Повторный сброс и отмена | `plan022_deadline_on_predecessor_flush` в `imap_value_pending_deadline_tests.rs` использует `before_next_flush`. `plan022_cancel_during_predecessor_flush` вызывает `abort()` из этого же синхронного участка. | Отдельный красный прогон для добавленного покрытия не выполнялся. | Два теста прошли в обеих сборках. На D−1 отправлены Apply и P, на D и D+1 нет ни Apply, ни предложения. После отмены можно снова получить глобальное разрешение, разрешение писателя и блокировку хранилища. Следующий писатель завершил сохранённую M и подтвердил собственную запись на следующей версии. |
| 3. Ответ HC/2 | Три теста `plan022_wire_refuses_*` в `hc2_plan022_tests.rs` проверяют ошибку повторного сброса, образ M с неверным поколением резерва и потерю ACK после записи на резерве. Каждый прогоняет точечный запрос и Batch с ID и без ID через `dispatch_invocation_async`. | Отдельный красный прогон для добавленного покрытия не выполнялся. | Три теста, 12 сценариев в каждой сборке. Все получили `StableErrorUnavailable`. Точечный ответ даёт `Never` без результата. Пакетный элемент имеет `NotApplied`, `SameConnection`, пустые `applied_epoch` и `applied_version`. Проверены сохранённая M и отсутствие подтверждённого префикса. |
| 4. Полнота утверждений | `plan022_batch_wire_positions_after_real_proposal_refusal` проверяет длины `receipts` и `items` при повторе. В `imap_value_pending_legacy_tests.rs` шесть тестов конфликта и контроль совместимого повтора проверяют журналы обеих копий на отсутствие неподтверждённой Q. | Отдельный красный прогон для усиленных утверждений не выполнялся. | Восемь существующих тестов с усиленными утверждениями прошли в каждой сборке. |

Сверка с хешами третьего ревью показывает изменения в пяти разрешённых исходниках. Удаление только правки ветки `Replay` из содержимого в памяти возвращает `imap_value_plane.rs` к байтам из ревью. [Сверка исходников](reviewed-source-comparison.log)

## Команды и результаты

| Журнал | Команда | Результат |
|---|---|---|
| [01](01-red.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib -- replay_after_predecessor_deadline --nocapture --test-threads=1` | 0 прошли, 2 упали по ожидаемой причине, выход 101. |
| [02](02-default.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib -- plan022_ --nocapture --test-threads=1` | Выход 101 до запуска тестов из-за пересекающихся заимствований в новом тесте отмены. Исправлено перед прогоном 03. |
| [03](03-default.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib -- plan022_ --nocapture --test-threads=1` | 58 прошли, выход 0. |
| [04](04-trace.log) | `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan022_ --nocapture --test-threads=1` | 59 прошли, выход 0. |
| [05](05-clippy-lib.log) | `cargo +1.94.0 clippy --locked -p hydracache-server --lib -- -D warnings` | Выход 0. |
| [06](06-fmt.log) | `cargo +1.94.0 fmt --all -- --check` | Выход 1. Windows вернула ошибку 206 при запуске форматирования всего workspace одной командой. |
| [07](07-fmt-server.log) | `cargo +1.94.0 fmt -p hydracache-server -- --check` | Выход 0. |
| [08](08-diff-check.log) | `git --no-optional-locks diff --check -- crates/hydracache-server/src` | Выход 0, Git сообщил о будущей конвертации LF в CRLF. |
| [09](09-fmt-workspace-by-package.log) | `cargo +1.94.0 metadata --locked --no-deps --format-version 1`, затем `cargo +1.94.0 fmt -p … -- --check` группами по шесть пакетов | Все 36 пакетов прошли, шесть выходов 0. |

Для форматирования правок выполнен `rustfmt +1.94.0 --edition 2021 --config skip_children=true` с пятью изменёнными файлами. [Среда](environment.log)

## Независимая проверка

Tester может выставить параметры из [журнала среды](environment.log), повторить команды 03–05 и 07 из корня проекта и сопоставить результаты с таблицей. Для точечного прогона вместо `plan022_` подойдут фильтры `replay_after_predecessor_deadline`, `predecessor_flush` и `plan022_wire_refuses_`. Записи `Legacy ... D...`, `predecessor flush D...` и `wire ... batch=... identified=...` показывают отдельные строки матриц. [Контрольные суммы журналов](files.sha256)

Полный набор тестов workspace и внешние прогоны не выполнялись. Дополнительные комбинации рестарта резерва и измерение аллокаций `Box<InstalledWrite>` остались за рамками этапа. `Box` сохранён по решению Claude.
