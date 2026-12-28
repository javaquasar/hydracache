# PLAN-026 A и B. Исправления по ревью

Базовый HEAD `3ab620f205b6bc762692851175e16afa58754928`. Исправления внесены в существующую незакоммиченную правку. Сценарии используют действующие команды Raft, форматы и сроки PLAN-026.

## Ответы на замечания

| Замечание | Исправление и проверка |
| --- | --- |
| P1. После последней проверки discovery остаётся зрелое окно | `cancel_observed_primary` возвращает исход. Утрата оснований очищает окно и снимает наблюдение за узлом. Даже идентичный `Dead` после промежуточного `None` начинает новые 30 с. Тест проводит промежуточные тики через Raft и сверяет `last_log_index`. |
| P1. Поступивший ACK ждёт блокировку наблюдателя | `handle` регистрирует ACK атомарно до входа в Raft. При выключенном наблюдении проверка требует одного атомарного чтения. После кворумного ReadIndex от другого голосующего тест удерживает настоящий Raft mutex отдельным proof и пропускает ACK источника через `handle`. Счётчик меняется под удерживаемым mutex, а проверка при допуске предложения запрещает отмену. Новый отсчёт проверен до границы 30 с. |
| P2. Просроченный ReadIndex разрешает предложение | Полномочия, окно, счётчик ответов и deadline проверяются под Raft mutex. Срок и счётчик проверяются непосредственно при допуске уже подготовленной команды. Тест продвигает часы за `WRITE_WAIT` после получения proof и сверяет индекс журнала. Новый свежий proof в том же окне разрешает отмену молчащего источника. |
| P2. Ожидание кворума и неизвестный ответ | Сбой получения proof сохраняет окно при сохранении его оснований. Исход принятого предложения может остаться неизвестным. Тест выпускает удержанный Append после таймаута, подтверждает смену эпохи и продолжает обычное RF2-восстановление по применённому состоянию. |
| P2. Процессная проверка зависит от `result=applied` | Одна эффективная отмена вычисляется из разницы эпох между остановленной волной и восстановительным Start. Снимки обеих переживших копий подтверждают назначение, Promote, ремонт, сертификат и локальное покрытие. В добавленном расписании передача Append с записями удерживается дольше бюджета отправителя, а ReadIndex и heartbeat могут пройти. Момент выпуска определяется по записанному и ещё не применённому индексу. |
| P2. Процессные средства входят в обычную сборку | Feature `plan026-process-test` включает подготовку, `plan026_process_observation`, файловое управление, паузу в `drive_primary_wave_step`, проверку покрытия и процессный тест. Допуск процессных отказов использует существующую loopback-фикстуру. |
| P2. Стоимость прохода без волны | Raft проверяет активную голову перед построением снимка. Наблюдатель ACK использует атомарные поля. |
| Поколение плановой цели сменилось | Сохранённое назначение должно указывать на точного прежнего владельца и допущенный синхронный резерв. `Cancel` сохраняет это назначение и сертификат. Регрессия меняет поколение плановой цели через Raft и восстанавливает владельца с прежнего резерва. При отсутствии сохранённого назначения или допущенного резерва автоотмена по этому основанию ждёт. Это поведение описано в документации 0.75. |
| Перезапуск наблюдателя и медленный живой вывод | После восстановления Raft из журнала новое наблюдение ждёт полный интервал. Медленный вывод сохраняет волну на протяжении трёх интервалов при `Dead` от discovery и ответах источника через настоящий `handle`. Старый term и ACK другого голосующего не подтверждают жизнь источника. |
| Clippy и лишняя обёртка | В проверке резерва используется `std::slice::from_ref`. Ожидание ручной отмены перенесено в единственный вызов. Для сборки без предупреждений платформенные условия уточнены в M3-фикстуре, конструкторе окна OD7-P3 и выборе состава в HC/2-фикстуре. |

## Изменённые файлы

- `crates/hydracache-cluster-raft/src/read_index.rs` и `crates/hydracache-cluster-raft/src/lib.rs` содержат допуск отмены перед передачей команды в Raft и раннюю проверку активной головы.
- `crates/hydracache-server/src/imap_primary_policy.rs`, `crates/hydracache-server/src/imap_value_primary.rs` и `crates/hydracache-server/src/grid_host.rs` содержат правила наблюдения, жизненный цикл окна, регистрацию ACK и процессные средства под feature.
- `crates/hydracache-server/Cargo.toml`, `crates/hydracache-server/src/imap_value_plane.rs` и `crates/hydracache-server/tests/support/imap_replicated_read_process.rs` включают feature, локальное свидетельство покрытия и проверку применённого состояния в процессной фикстуре.
- `crates/hydracache-server/src/imap_put_cutover_tests.rs` и `crates/hydracache-server/src/imap_partition_damage_tests.rs` содержат регрессии по отмене и восстановлению.
- `crates/hydracache-server/tests/support/imap_m3.rs`, `crates/hydracache-server/tests/hc2_daemon_process.rs` и `crates/hydracache-server/src/hc2_p3.rs` устраняют предупреждения Windows.
- `docs/testing/imap/0.75/README.md` описывает условия восстановления после смены поколения плановой цели.

## Выполненные проверки

Все сборки запускались последовательно в обычном `target`. Версии и переменные среды записаны в [environment.log](environment.log). В каждом журнале приведены точная команда Cargo, её код выхода и вывод Cargo.

| Выборка | Обычная сборка | `od7-read-trace` |
| --- | --- | --- |
| Server `plan026_` | 17, выход 0, [журнал после восстановления исходников](default-server-plan026-restored.log) | 17, выход 0, [журнал](trace-server-plan026.log) |
| Server `plan024_` | 9, выход 0, [журнал](default-server-plan024.log) | 9, выход 0, [журнал](trace-server-plan024.log) |
| Server `plan020_` | 33, выход 0, [журнал](default-server-plan020.log) | 33, выход 0, [журнал](trace-server-plan020.log) |
| Server `plan019_` | 10, выход 0, [журнал](default-server-plan019.log) | 11, выход 0, [журнал](trace-server-plan019.log) |
| Raft `plan020_`, unit | 18, выход 0, [журнал](default-raft-plan020.log) | 18, выход 0, [журнал](trace-raft-plan020.log) |
| Raft `plan019_`, unit | 3, выход 0, [журнал](default-raft-plan019.log) | 4, выход 0, [журнал](trace-raft-plan019.log) |
| Raft `plan020_`, цель `plan020_put` | 2, выход 0, [журнал](default-raft-integration-plan020.log) | 2, выход 0, [журнал](trace-raft-integration-plan020.log) |
| Chitchat `plan026_` | 1, выход 0, [журнал](default-chitchat-plan026.log) | У пакета отсутствует эта feature |
| Server `plan019_`, цель `hc2_daemon_process` | Проверяется в конфигурации с трассировкой | 0, выход 0. Анализатор процесса закрыт условиями Linux. [Журнал](trace-server-integration-plan019.log) |

Для `hydracache-server`, `hydracache-cluster-chitchat` и `hydracache-cluster-raft` в одной команде `cargo +1.94.0 check --locked --all-targets` прошли обычная конфигурация, `--features plan026-process-test` и `--all-features`. У всех трёх выход 0, предупреждений 0, выполнено 0 тестов. [Обычная сборка](default-check-verified.log), [процессная feature](process-check-verified.log), [все features](all-features-check-verified.log).

Для тех же пакетов `cargo +1.94.0 clippy --locked --all-targets --all-features -- -D warnings` завершился с кодом 0. Предупреждений 0, выполнено 0 тестов. [Журнал](all-features-clippy-verified.log).

Linux-модуль процессной фикстуры включён через `--cfg` в интеграционной цели `imap_replicated_read_075` и проверен компилятором под Windows. В каждой конфигурации выход 0, выполнено 0 тестов. [Обычная сборка](linux-fixture-typecheck-default.log), [процессная feature](linux-fixture-typecheck-process.log).

До исправления тест `plan026_discovery_none_at_proposal_restarts_window` упал на повторной попытке после возвращения прежнего `Dead`. Выход 101, 0 прошло, 1 упал. [Исходная регрессия](red-discovery.log).

Первый полный прогон PLAN-026 после правки обнаружил закрытый приёмник очереди ReadIndex в тестовой фикстуре. Приёмник оставлен живым на время теста. Предварительные проверки со всеми features отдельно зафиксировали предупреждение конструктора OD7-P3 и замечание Clippy к константной ветке HC/2 под Windows. [Первый прогон](default-server-plan026-first.log), [предупреждение OD7-P3](all-features-check.log), [Clippy до правки HC/2](all-features-clippy-final.log).

Для трёх пакетов выполнены `cargo +1.94.0 fmt -p <пакет>` и итоговый `cargo +1.94.0 fmt -p <пакет> -- --check`. Все завершились с кодом 0. Проверка `git diff --check` по исходникам этапа и документации 0.75 также завершилась с кодом 0. [Форматирование Chitchat](fmt-hydracache-cluster-chitchat.log), [форматирование Raft](fmt-hydracache-cluster-raft.log), [форматирование Server](fmt-server-after-clippy.log), [проверка Chitchat](fmt-check-hydracache-cluster-chitchat.log), [проверка Raft](fmt-check-hydracache-cluster-raft.log), [проверка Server](fmt-check-hydracache-server.log), [проверка diff](diff-check.log).

## Мутации

| Временная правка | Падение ожидаемой проверки |
| --- | --- |
| В `crates/hydracache-cluster-raft/src/primary_rebalance.rs` применить `Cancel` от текущей эпохи состояния вместо эпохи команды | `plan026_cancel_and_promote_both_orders` зафиксировал отмену оставшейся головы командой из эпохи до `Promote`. [Журнал](mutation-epoch.log) |
| В `crates/hydracache-server/src/imap_primary_policy.rs` добавить партицию с `CertifiedCoverage::Damaged` в список целей восстановления | `plan026_recovery_requires_each_certified_prefix` обнаружил повреждённую копию в применённой восстановительной волне. [Журнал](mutation-uncertified-copy.log) |
| В `crates/hydracache-server/src/grid_host.rs` убрать вызов `record_orphan_source_response` из `RaftClusterMessageHandler::handle` | `plan026_source_ack_in_handle_after_read_index_restarts_window` обнаружил рост `last_log_index` с 6 до 7 после ACK. [Журнал](mutation-missing-handle-ack.log) |

Каждая мутация скомпилировалась и завершилась с кодом 101, 0 тестов прошло, 1 упал на соответствующем утверждении. Для каждой восстановлены исходные байты, равенство проверено непосредственно и по SHA-256. После восстановления обычная сборка повторно прошла все 17 тестов PLAN-026. [Сверка восстановления](mutation-restoration.log), [повторный прогон](default-server-plan026-restored.log), [контрольные суммы](files.sha256).

## Независимая проверка и границы

Из корня репозитория Tester может сверить `sha256sum -c docs/testing/imap/0.75/od7-local-plan026/developer-2/files.sha256`, повторить команды из таблицы и по отдельности повторить три мутации с побайтовой сверкой после каждой. Для проверки гонки с ACK запускать точный фильтр `plan026_source_ack_in_handle_after_read_index_restarts_window`. Он проверяет наличие регистрации во время удержания Raft mutex и индекс журнала после отпускания.

Запуск сценариев с настоящими процессами Linux оставлен независимому этапу C. Для него нужна процессная feature и локальная среда со штатной loopback-фикстурой.

```bash
HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1 cargo +1.94.0 test --locked \
  -p hydracache-server --features plan026-process-test,hydracache/durable-value-store \
  --test imap_replicated_read_075 -- \
  --exact processes::plan026_dead_drain_source_recovers_without_operator --nocapture --test-threads=1
```

Фактическое время восстановления и стоимость на рабочей нагрузке остаются предметом измерений. Длительная потеря gossip и ответов Raft может выглядеть как остановка источника. При холодном старте отмена зависит от доступного доказательства гибели или сохранённого назначения для исключённого поколения.
