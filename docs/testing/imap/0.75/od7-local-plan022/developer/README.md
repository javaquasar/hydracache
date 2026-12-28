# PLAN-022 A–C · локальная проверка

База `42f09e94a`. Rust и Cargo 1.94.0. Сборки последовательно в `target` с `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0` и `CARGO_BUILD_JOBS=4`.

Во время работы HEAD продвинулся до `0995aee43` двумя внешними коммитами документации. Сравнение с `42f09e94a` подтвердило отсутствие изменений исходников, Cargo и входного PLAN-022 между этими коммитами. [Сверка HEAD](final-head.log).

## Красный результат

Обычная сборка и `od7-read-trace` дали по 10 падений и 2 успешных контроля. В каждом из четырёх расписаний §5.1 ресурсы освобождены, обе копии содержат M, предложение P отсутствует, свежий GET показывает прежнее значение, а запись другого ключа той же партиции получает `before_apply()`. Проверены отмена при ожидании ACK и отмена в очереди storage перед предложением, каждая с пустым и непустым R₀. [Обычная сборка](red-default-02.log), [с трассировкой](red-trace.log), [тестовый diff](red-tests.patch), [хеши входов](red-inputs.sha256).

В §7.2 настоящий пакет `MsgPropose(P)` от владельца-follower удержан до установки снимка R₀ реальным `repair_backup`. После доставки P запись Q отдельно вернула `ambiguous()`, а без Q `LiveRepair::finish` вернул `delta cursor is outside the captured chain`. Обе проверки прошли после исправления.

## Изменения

| Путь | Функции и результат |
|---|---|
| `crates/hydracache-server/src/imap_value_plane.rs` | `write_inner` удерживает writer и исходный срок, получает новое доказательство перед собственным решением B и повторяет проверку обновлённого прямого маршрута. `prepare` классифицирует сохранённый образ до решения операции и сохраняет повторы ID и совместимый PUT без TTL. `ready_to_write` ограничивает проверки покрытия исходным сроком. |
| `crates/hydracache-server/src/imap_value_pending.rs` | `prepare_predecessor`, `finish_anonymous_pending` и `finish_before_next_write` проверяют и повторно сбрасывают на диск точную M, требуют точный ACK каждого резерва для нового P, ждут сертификат и требуют покрытия P перед Q. `apply_exact_replica` используется обоими путями записи. `retry_image` ограничивает совместимый анонимный повтор безусловным PUT без TTL. |
| `crates/hydracache-server/src/imap_value_delta.rs` | `capture_delta`, `capture_pending_delta` и `append_delta` сохраняют единственную дельту P. Для старого захвата P и Q попадают в один batch с прежними ограничениями строк и байтов. |
| `crates/hydracache-server/src/imap_value_repair_owner.rs` | `transfer_backup` и `capture_image` сверяют слот, область и состав резервов при начале или возобновлении захвата. Доставка дельт через `LiveRepair::finish` по-прежнему ограничена подтверждённым срезом Raft. |
| `crates/hydracache-server/src/imap_put_confirmation_proof_tests.rs` и `crates/hydracache-server/src/imap_value_pending*_tests.rs` | Подключены расписания отмены, ACK, отказов HC/2 и пакетов, TTL, ID, второго ReadIndex, срока, повторной доставки, восстановления журналов и Raft, ремонта и передачи. |
| `crates/hydracache-server/src/imap_put_probe_tests.rs` и `crates/hydracache-server/src/imap_put_backup_tests.rs` | §9.2 разделён на исходный отказ с инъекцией отказа повторного flush и успешное завершение P перед собственной Q без присвоения старого эффекта. У прямого вызова `prepare` в существующем тестовом приспособлении передаётся новый аргумент срока и состояние первой подготовки. |

[Полный diff исходников](final-source.patch).

## Обычная запись

`plan022_ordinary_write_has_zero_extra_rpcs` сравнил одинаковые сценарии с базой `42f09e94a` в обеих сборках. На базе добавлялись только тестовые счётчики. В каждом сценарии один ReadIndex, одно предложение, одна установка и один успешный flush владельца. Результаты всех счётчиков совпали.

| Исходное состояние | Резервы | Apply | Probe | Чтения журнала владельца | `Mutation::certificate` обычная / trace |
|---|---:|---:|---:|---:|---:|
| Пустой журнал | 0 / 1 / 2 | 0 / 1 / 2 | 0 | 3 | 2 / 3 / 4 · 5 / 6 / 7 |
| Подтверждённый pending | 0 / 1 / 2 | 0 / 1 / 2 | 0 | 3 | 5 / 7 / 9 · 8 / 10 / 12 |
| Закреплённое назначение | 1 / 2 | 1 / 2 | 1 / 2 | 4 | 8 / 11 · 11 / 14 |

Чтения посчитаны на границе API журнала владельца, вызовы `Mutation::certificate` включают владельца и резервы. Запись после заранее подготовленной M с 0–2 резервами заняла 10 мс виртуального времени, около 1,7–3,4 мс по настенным часам на этом стенде. Суммарно 0/2/4 Apply и 0/1/2 Probe. Достаточность 2 с на реальном окружении остаётся проверить. [Замер на базе](baseline-cost-default.log), [замер на базе с трассировкой](baseline-cost-trace.log), [входные счётчики](baseline-counter-hooks.patch), [итог](final-default.log), [итог с трассировкой](final-trace.log).

## Чувствительность

Каждая подмена запускалась отдельно. Все 10 дали `exit=101` на assertion целевого теста с результатом 0/1/0. Исходник после каждого запуска восстановлен побайтно.

| Подмена | Обнаруженное нарушение |
|---|---|
| [Пропуск повторного flush](sensitivity-flush.log) | Ошибка дошла до установки B и стала `ambiguous()`. |
| [Сравнение ACK только по wire version](sensitivity-ack-fields.log) | B ошибочно получила `Stored` после несовпадающего ACK. |
| [Достаточен один ACK](sensitivity-one-ack.log) | При двух резервах отсутствует один из ожидаемых Apply. |
| [Повтор результата одинакового условия](sensitivity-condition.log) | Второй `IfAbsent` получил `stored=true`. |
| [Пропуск повторной авторизации обновлённого маршрута](sensitivity-renewed-authorization.log) | B получила `Stored` после отзыва авторизации. |
| [Продление второго ReadIndex](sensitivity-deadline.log) | Таймаут вышел за пределы D на 5 мс. |
| [Пропуск захвата M при старте ремонта](sensitivity-release-repair-with-gap.log) | Ремонт без Q дошёл до разрыва цепочки. |
| [Пропуск P в старом захвате при установке Q](sensitivity-atomic-backfill.log) | После переоткрытия захвата Q вернула `ambiguous()`. |
| [Удаление outcome_only](sensitivity-decision-only.log) | GET потерял значение после отрицательного CAS с ID. |
| [Лишний Probe обычного PUT](sensitivity-ordinary-probe.log) | Счётчик Probe вырос с 0 до 1. |

## Ограничения и независимая проверка

Пять тестов `imap_lane_contention` в широкой выборке падают при подключении gRPC mTLS. На `42f09e94a` воспроизведены те же пять отказов до сценариев записи. Обе проверки `--all-targets` успешны с предупреждением в Windows-ветке существующего `tests/support/imap_m3.rs`. За рамками прогона остались Clippy со всеми features, этап D и K11, Linux M3 и живой вывод. Проверки пакетных ответов прошли на слое вызова владельца HC/2 с ID элемента и без него. Сквозной вывод родительского ID из сетевого BatchRequest остаётся за пределами этого прогона.

В проверке отзыва разрешения PLAN-019 сохранённый образ для обновлённой эпохи задаётся тестом через журнал. Настоящий второй писатель не может установить его в этот момент, поскольку B уже удерживает writer. Сам отзыв проверяется между P и собственным решением B.

1. На подготовленной базе `42f09e94a` применить `red-tests.patch` и повторить оба красных прогона. Для §5.1 сверить четыре падения именно на ответе B. Для §7.2 сверить оба отказа после доставки настоящего `MsgPropose(P)`.
2. На итоговых исходниках повторить команды `final-default` и `final-trace`. Для C дополнительно сверить один логический эффект P при двух доставках, восстановление Raft из журнала и снимка с хвостом, а также `Seal` и хеш образа получателя.
3. Сравнить строки `ordinary backup_count=` между базой и итогом для каждого feature-профиля. Из корня репозитория проверить `files.sha256`. Патчи чувствительности лежат рядом с одноимёнными журналами.

## Выполненные команды

Числа даны в порядке passed / failed / ignored. Промежуточные компиляции и исправления тестовых приспособлений сохранены в исходных журналах.

| ?????? | ??????? | Exit | Passed / failed / ignored |
|---|---|---:|---|
| [red-default-02](red-default-02.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib -- plan022_ --nocapture --test-threads=1` | 101 | 2/10/0 |
| [red-trace](red-trace.log) | `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan022_ --nocapture --test-threads=1` | 101 | 2/10/0 |
| [final-default](final-default.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib -- plan022_ --nocapture --test-threads=1` | 0 | 32/0/0 |
| [final-trace](final-trace.log) | `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan022_ --nocapture --test-threads=1` | 0 | 33/0/0 |
| [final-value-plane-journal](final-value-plane-journal.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib -- imap_value_plane::tests:: imap_value_journal::tests:: --test-threads=1` | 101 | 127/5/0 |
| [trace-005-013](trace-005-013.log) | `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan005_ plan006_ plan007_ plan008_ plan009_ plan010_ plan011_ plan012_ plan013_ --test-threads=1` | 0 | 49/0/0 |
| [trace-015-022](trace-015-022.log) | `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan015_ plan016_ plan017_ plan018_ plan019_ plan020_ plan022_ --test-threads=1` | 0 | 128/0/0 |
| [default-019-022](default-019-022.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib -- plan019_ plan020_ plan022_ initial_put_read_index_tests:: --test-threads=1` | 0 | 82/0/0 |
| [live-repair-batch](live-repair-batch.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib -- live_delta_receipt a_full_delta_budget replacement_converges installed_owner_batch_survives owner_serializes_if_absent --test-threads=1` | 0 | 5/0/0 |
| [raft-lib](raft-lib.log) | `cargo +1.94.0 test --locked -p hydracache-cluster-raft --lib -- plan020_ plan019_ read_index_ --test-threads=1` | 0 | 24/0/0 |
| [raft-integration-trace](raft-integration-trace.log) | `cargo +1.94.0 test --locked -p hydracache-cluster-raft --features od7-read-trace --test plan020_put --test read_index_075 -- --test-threads=1` | 0 | 2/0/0 + 17/0/0 |
| [b2-default](b2-default.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib -- plan020_ plan019_ plan005_ initial_put_read_index_tests:: route_tests:: forwarded_hc2_write_requires --nocapture --test-threads=1` | 0 | 63/0/0 |
| [b2-trace](b2-trace.log) | `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan020_ plan019_ initial_put_read_index_tests:: route_tests:: --nocapture --test-threads=1` | 0 | 58/0/0 |
| [b2-historical](b2-historical.log) | `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan005_ plan006_ plan007_ plan008_ plan009_ plan010_ plan011_ plan012_ plan013_ plan015_ plan016_ plan017_ plan018_ --test-threads=1` | 0 | 101/0/0 |
| [final-fmt](final-fmt.log) | `cargo +1.94.0 fmt -p hydracache-server -- --check` | 0 | ? |
| [final-check-default](final-check-default.log) | `cargo +1.94.0 check --locked -p hydracache-server --all-targets` | 0 | ? |
| [final-check-trace](final-check-trace.log) | `cargo +1.94.0 check --locked -p hydracache-server --all-targets --features od7-read-trace` | 0 | ? |
| [git-diff-check](git-diff-check.log) | `git diff --check HEAD -- crates docs` | 0 | ? |
| [git-diff-stat](git-diff-stat.log) | `git diff --stat HEAD -- crates docs` | 0 | ? |
| [git-status](git-status.log) | `git --no-optional-locks status --short --branch` | 0 | ? |
| [baseline-cost-default](baseline-cost-default.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib -- plan022_ordinary_write_has_zero_extra_rpcs --nocapture --test-threads=1` | 0 | 1/0/0 |
| [baseline-cost-trace](baseline-cost-trace.log) | `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan022_ordinary_write_has_zero_extra_rpcs --nocapture --test-threads=1` | 0 | 1/0/0 |
| [baseline-mtls](baseline-mtls.log) | `cargo +1.94.0 test --locked -p hydracache-server --lib -- p1_flush_blocks_another_key_only_within_its_partition p1_held_flush_expires_queued_sdk_get_without_lookup p1_split_flush_and_independent_get p2_split_reader_between_durable_ack_and_proposal p3_split_independent_proven_readers --test-threads=1` | 101 | 0/5/0 |
