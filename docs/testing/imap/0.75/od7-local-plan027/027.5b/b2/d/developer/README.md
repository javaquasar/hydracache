# 027.5b2d · Продолжение установленного прямого PUT

## Реализация

Режим использует существующую регистрацию прямого PUT с синхронными резервами.

- `crates/hydracache-cluster-raft/src/{lib,put_continuity,read_index,read_index_diagnostics}.rs` связывают свежую установку с регистрацией под Raft mutex. Смена полномочий сохраняет право только в `Watching` с доказательством свежего образа. Поколение проверяется при выдаче ReadIndex, снятии ожидающего запроса, потреблении доказательства и предложении. Снимок, исключение владельца и наблюдавшееся изменение собственной партиции отзывают право. До передачи команды Raft фаза меняется на `Proposed`. Для продолжения после выборов разрешено одно предложение.
- `crates/hydracache-server/src/{imap_hc2_route,imap_put_continuation,imap_value_plane}.rs` переиспользуют `retain` и `reinstall`. Пригодность лидера проверяется с паузами 5, 10 и 20 мс в пределах исходного срока. Попытка заново получает ReadIndex, точный predecessor echo от каждого резерва, проверяет локальный pending и собирает новый комплект durable ACK. Установка и flush повторяются только при продвижении эпохи. Новое предложение проверяет исходный срок непосредственно на границе передачи Raft. `Stored` требует точного наблюдавшегося эффекта.
- `crates/hydracache-server/src/{imap_put_continuation_tests,imap_put_route_tests,imap_put_catchup_tests}.rs` проверяют реальные передачи лидерства, новую проверку маршрута, границы ожидания и невозможность обычного предложения после отзыва. Регрессии фаз, старых доказательств и снимка покрыты тестами в `crates/hydracache-cluster-raft/src/put_continuity.rs`.
- `crates/hydracache-server/src/{imap_owner_read_m3,imap_put_path,imap_put_confirmation_trace}.rs` и `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs` связывают контексты с регистрацией, попыткой и поколением, проверяют основание продолжения, происхождение ACK и наблюдение эффекта. Предложения и отказы до передачи Raft проверяются по отдельным свидетельствам. Новые строки сняты с расписаний сервера в `crates/hydracache-server/tests/fixtures/imap_put_installed_rows.jsonl`.
- `crates/hydracache-server/tests/{hc2_daemon_process.rs,support/imap_m3_clean.rs}` в режиме `HYDRACACHE_M3_DRAIN_LEADER=1` используют существующую тестовую команду передачи лидерства и сверяют наблюдение всех трёх участников до seed и до POST. Переключатель подключает только канал управления стенда под `od7-read-trace`. При отсутствии согласованного лидера слота 0 стенд завершает прогон по отдельному сроку ожидания до запуска писателей.
- `docs/adr/0026-imap-put-confirmation-after-epoch-change.md` дополнен условием 027.5b2d.

## Сверка с проектом

Исходная ветка `fcd8cde57` уже включала 027.5b2b (`ff14e6638`) и 027.5b2e. Использованы единый пофазный обработчик, поколение полномочий, наблюдение без лидера, проверка коммита текущего термина и имеющиеся свидетельства точного эффекта из 027.5b2b. Отметка свежей установки ставится по результату `PreparedWrite::Write` под той же блокировкой. Для продолжения PLAN-022 нужна собственная регистрация преемника на сертифицированном предшественнике.

Проект 027.5b2d описывал воспроизведение записи 210 через потерю лидера. Первое расписание прогнано с настоящим `MsgTimeoutNow`, как в случае записи 232. Установленный образ и ACK существовали до смены эпохи, прежний лидер обслуживал ReadIndex новой эпохи, его ответ задержан до передачи лидерства. Исходная реализация дошла до проверки клиентского ответа и вернула неизвестный исход вместо `Stored`.

В 027.5b2b были тесты успешного ответа, если эффект в прежней эпохе стал виден лишь после выборов. Для прямого PUT с зарегистрированной свежей установкой это расписание теперь проверяет неизвестный исход. Три набора старых записей M3 проверяются в их историческом формате.

## Среда и исходный отказ

Сборки выполнялись последовательно в существующем `target`. Для тестов и clippy заданы `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_BUILD_JOBS=4`. Первый красный прогон выполнен следующей командой.

```powershell
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan027_installed_leave_then_leadership_transfer --nocapture --test-threads=1
```

Результат `0 passed, 1 failed`. Тест дошёл до сравнения клиентского ответа после `MsgTimeoutNow` и получил `mutation applied locally, acknowledgement unknown`. При итоговой проверке этого расписания первый сертификат отсутствует в журнале предложений, а следующий предложен и применён один раз.

## Статические проверки

Для каждого из пакетов `hydracache-cluster-raft` и `hydracache-server` выполнены `cargo +1.94.0 clippy --locked -p <пакет> --all-targets -- -D warnings` и тот же вызов с `--features od7-read-trace`. Все четыре завершились с кодом 0. `cargo +1.94.0 fmt -p hydracache-cluster-raft -p hydracache-server -- --check` и `git diff --check -- crates docs/adr` прошли.

## Тесты после восстановления исходников

```powershell
cargo +1.94.0 test --locked -p hydracache-cluster-raft --lib --tests -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-cluster-raft --features od7-read-trace --lib --tests -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --lib -- --test-threads=1 @socketSkips
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- --test-threads=1 @socketSkips
```

`@socketSkips` разворачивается в 19 пар `--skip <имя>` из записи `server-final-default` в `.tmp/plan027-5b2d/checks.jsonl`.

| Набор | Прошли | Игнорируются | Исключены по фильтру | Падения |
|---|---:|---:|---:|---:|
| Raft `--lib --tests` | 274 | 4 | 0 | 0 |
| Raft `--lib --tests` с трассой | 319 | 4 | 0 | 0 |
| Сервер `--lib` | 487 | 5 | 19 | 0 |
| Сервер `--lib` с трассой | 594 | 5 | 19 | 0 |

В профильном запуске `plan027_installed_` вместе с `plan027_catchup_rechecks_term_prior_and_route_after_probe` прошли 12 тестов. SHA-256 проверенных исходников записаны в `.tmp/plan027-5b2d/final-source.sha256`.

## Разбор M3

Команда `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- --test-threads=1 read_index_trace::tests` прошла на каждом из трёх входов. Встроенный набор, архив 027.5a и объединённый архив 027.5b1 дали по 76 прошедших тестов. Каждый прогон включал восемь новых трасс и отрицательные проверки их доказательств. Windows-адаптер также прошёл `cargo +1.94.0 clippy --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- -D warnings`. SHA-256 обоих входных файлов адаптера совпали после восстановления.

## Ограничения прогона Windows

В широких серверных прогонах 18 сокетных тестов в каждом профиле завершились ошибкой. Для mTLS/HC2 наблюдались `10013`, отказы подключения и тайм-аут TLS. `redis_tcp::tests::accepted_redis_socket_disables_nagle_before_serving` в первом прогоне остался ждать `accept`; остановлен только процесс этого прогона. Повторный запуск `--lib` выполнялся с отдельными `--skip` для этих 19 тестов. Подробные аргументы и вывод сохранены в `.tmp/plan027-5b2d/`.

Живой вывод и Linux оставлены для отдельного запуска владельцем. Их результат не входит в локальную приёмку. На обычном прямом маршруте добавлена локальная проверка поколения перед обращением к резерву. Тест стоимости сохранил прежний набор ReadIndex, Apply, проверок журнала и установок. Влияние дополнительной проверки на задержку живого прогона остаётся открытым.

## Порчи по разделу 7

Каждая порча внесена отдельно. Все 12 команд `cargo +1.94.0 test --locked -p <пакет> --lib -- <фильтр> --test-threads=1` завершились падением указанного теста с кодом 101 после успешной сборки. Для серверных порч использован `--features od7-read-trace`. После каждого прогона восстановлены исходные байты, а после серии повторно проверены все три файла. В таблице приведены применённые фильтры без модульного префикса.

| № | Порча | Упавший тест |
|---|---|---|
| 1 | Сохранить `Proposed` и `ProposalExpired` при выборах | `plan027_election_gap_revokes_proposed_expired_and_unprepared_watches` |
| 2 | Перенести `Proposed` после вызова Raft | `plan027_installed_synchronous_effect_is_observed_during_proposal` |
| 3 | Сохранить любой `Watching` | `plan027_election_gap_revokes_proposed_expired_and_unprepared_watches` |
| 4 | Пропустить проверку G при выдаче ReadIndex и проверке permit | `plan027_installed_stale_generation_cannot_issue_or_use_read_index` |
| 5 | Допустить новый permit при прежних E, K и G | `plan027_installed_original_fence_cannot_propose_after_same_term_gap` |
| 6 | Выдать ReadIndex до коммита текущего термина | `plan027_installed_transfer_waits_for_current_term_until_original_deadline` |
| 7 | Пропустить второй резерв после продолжения | `plan027_installed_transfer_retains_with_both_backups` |
| 8 | Пропустить сравнение с текущим точным R₀ | `plan027_continuation_rejects_replaced_absent_prior` |
| 9 | Пропустить наблюдение записей при `leader=0` | `plan027_election_gap_observes_partition_aba` |
| 10 | Разрешить обычное предложение после отзыва | `plan027_installed_revoked_watch_cannot_fall_back_to_ordinary_proposal` |
| 11 | Повторить локальную установку при прежней эпохе | `plan027_installed_transfer_retains_with_both_backups` |
| 12 | Продлить абсолютный срок на 1 мс | `plan027_installed_transfer_waits_for_current_term_until_original_deadline` |

SHA-256 совпали до порч и после восстановления.

```text
2241b7b5d63898286ae1b968d53a4465a2085ed9a4e8ef4ac46ee80dd22958b2  crates/hydracache-cluster-raft/src/put_continuity.rs
4b0175b97fe1678c76fadb57066537c636caa286715cd21ba1485e050077c2d5  crates/hydracache-server/src/imap_put_continuation.rs
d13cfd35f5b7408049efdb9ae36e2abfd636b0da5edebcdf8a2439642b86cabe  crates/hydracache-server/src/imap_value_plane.rs
```

Таблица полных хэшей каждой порчи сохранена в `.tmp/plan027-5b2d/mutations.jsonl`. Порчи строк M3 выполняет `plan027_m3_rejects_missing_or_mixed_installed_put_evidence` над копиями JSON. Проверяются, среди прочего, удаление первого отказа, подмена G, watch, term и контекста, приписанная снятому ReadIndex установка, перемещённый ACK, отсутствующий коммит текущего термина, ложный scope или допуск и второе предложение.

## Независимая проверка

Для воспроизведения расписаний на Windows достаточно `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan027_installed_ --nocapture --test-threads=1`. В `plan027_installed_leave_then_leadership_transfer` ожидаются три выданных ReadIndex, две установки с flush, два вызова Apply, одно предложение и применение. У обоих журналов должен читаться один и тот же новый образ. Набор также проверяет `retain` с двумя резервами, выборы до ReadIndex переустановки, переход после ACK переустановки, две последовательные передачи, потерю кворума и ожидание коммита текущего термина до исходного срока.

Проверка M3 на Windows использует адаптер из `027.5b/b2/b/round8/checks.py`. Для этого шага адаптер сохраняет текущие байты `tests/support/imap_m3.rs` и `tests/support/imap_m3_clean.rs`, поскольку второй файл входит в изменение. Он разрешает собрать парсер на Windows и восстанавливает оба файла с проверкой SHA-256. Три входа для `read_index_trace::tests` — текущие встроенные строки, `027.5a/developer/m3-server-fixtures.jsonl`, объединённые `027.5b/b1/developer/m3-captured.jsonl` и `027.5b/b1/round2/server-rows.jsonl`. Путь в `PLAN027_5A_M3_FIXTURES` задаётся относительно `crates/hydracache-server`. В новом JSONL числовой ID владельца из in-process Raft сопоставлен с ID владельца в ролях трассы. Оригинальные контексты, индексы, сроки, предложения и ответы сохранены.

Для живого прогона нужен Linux. Установить `HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1`, `HYDRACACHE_M3_DRAIN_LEADER=1`, `HYDRACACHE_M3_WRITERS=1` или `2`, `HYDRACACHE_M3_AUDIT=1` и новый абсолютный `HYDRACACHE_M3_DIR`. Запустить `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3_drain_diagnostic --nocapture --test-threads=1`. В `timeline.jsonl` сверить `drain_leader_before_seed` и `drain_leader_before_post`, затем искать в строках владельца снятый контекст, продолжение в новом поколении и точное применение. Для контрольного прогона используется новый каталог и обычный режим M3 без переключателя лидера.

## Раунд 2

Реализованы уточнения 6 и 8 и решение 9. При неизменных E и K точный применённый сертификат даёт `Stored` до исходного срока, в том числе если выборы прошли между предложением и эффектом. Проверка полного сертификата, E, K и срока выполняется под Raft mutex. При изменении E или K ответ использует подтверждение через действующую регистрацию.

- `crates/hydracache-cluster-raft/src/put_continuity.rs` сохраняет свежее `Proposed` и `ProposalExpired` при допустимой смене полномочий. Поколение G отзывает прежние permit и Q. `Proposed` допускает только наблюдение. После первого постороннего применённого перехода эпохи новый permit разрешает переустановку, если сохранились точные образ и предшественник. Пригодный `PossiblySubmitted` использует тот же переход. Тест с настоящим `ProposalDropped` проверяет переустановку, тест ошибки Ready проверяет fence. `crates/hydracache-cluster-raft/tests/plan027_put_continuation.rs` дополнен выборами между инвалидированием и поздней доставкой.
- `crates/hydracache-server/src/imap_value_plane.rs` проверяет установленную регистрацию один раз в точке перехода к резервам. Отзыв остаётся отказом. На обычном прямом пути проверка G перед вызовом каждого резерва сохраняется и стоит одного захвата Raft mutex на резерв. Она замечает перемену полномочий между асинхронными ACK. Сертификат уже вычислен в `prepare` для версии ответа. Этот же результат используется для регистрации, предложения и диагностики, так что регистрация не добавляет хэширования под мьютексом. Проверки стоимости сохраняют точные счётчики ReadIndex, Apply, probe, чтений журнала, решений, установок и flush. Счётчик вызовов вычисления сертификата уменьшен.
- `crates/hydracache-server/src/{imap_put_continuation_tests,imap_put_route_tests,imap_value_pending_recovery_tests}.rs` проверяют two3/93, три обычных ответа после выборов, ответ через подтверждение после изменения E, отзыв `1→3→1` между установкой и проверкой, переустановку с последующим retain, два снятых Q, истечение нескольких предложений и два резерва. Проверяются точные результаты, журналы владельца и резервов и счётчики вызова. Граница подачи в Raft и граница ответа проверяются при D−1 нс, D и D+1 нс.
- `crates/hydracache-server/src/imap_put_path.rs` и `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs` связывают историю предложений с контекстом, G, образом, инвалидированием и эффектом. Набор `tests/fixtures/imap_put_proposed_rows.jsonl` снят с серверных расписаний. Сверка регистрации PLAN-022 использует Q преемника, а последующее подтверждение использует полномочия фактически применённого предложения. Полная сверка журналов всех узлов относится к 027.6.
- Нормативный текст приведён в соответствие в ADR-0026 и `docs/plans/V0_75_EXTENDED_IMAP_SURFACE_PLAN.md`.

Первый красный запуск `plan027_proposed_leave_then_transfer_retires_read` воспроизвёл two3/93. После применённого `NodeLeft`, удержанного Q и выборов вызов завершился с неизвестным исходом вместо нового Q. Второй красный серверный прогон дал 9 ожидаемых падений, включая три варианта обычного ответа и зафиксированный исходящий `MsgPropose` при отзыве между двумя проверками. После исправления все девять прошли. В двух красных тестах M3 исходный парсер возвращал `Ok` для исходного Q после смены G и для использованного образа без flush. Логи сохранены в `.tmp/plan027-5b2d-round2/`.


### Команды и независимая проверка

Рабочий каталог — корень репозитория. Все Cargo-прогоны последовательные, с `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0` и `CARGO_BUILD_JOBS=4`. Для тестов установлен `--test-threads=1`.

```powershell
cargo +1.94.0 test --locked -p hydracache-cluster-raft --lib --tests -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-cluster-raft --features od7-read-trace --lib --tests -- --test-threads=1
cargo +1.94.0 test --locked -p hydracache-cluster-raft --features od7-read-trace,test-failpoints,sled-log-store --lib --tests -- plan027 --test-threads=1
$socketSkips = foreach ($name in (Get-Content .tmp/plan027-5b2d-round2/socket-skips.txt)) { '--skip'; $name }
cargo +1.94.0 test --locked -p hydracache-server --lib -- --test-threads=1 @socketSkips
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- --test-threads=1 @socketSkips
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- --test-threads=1 read_index_trace::tests
cargo +1.94.0 fmt -p hydracache-cluster-raft -p hydracache-server -- --check
```

Команда M3 выполнена для встроенного набора, архива 027.5a и совмещённого архива 027.5b1 через `python .tmp/plan027-5b2d-round2/replay.py`. Адаптер временно включает компиляцию парсера на Windows и сверяет SHA-256 исходных файлов при восстановлении. Для каждого пакета выполнен `cargo +1.94.0 clippy --locked -p <пакет> --all-targets -- -D warnings` без флага и с `--features od7-read-trace`. Парсер также проверен отдельным `clippy --test hc2_daemon_process` с адаптером. Фактические аргументы и коды возврата записаны в `.tmp/plan027-5b2d-round2/checks.jsonl`.

Для быстрого воспроизведения tester может запустить сервер с трассой, `--lib -- plan027_proposed_ plan027_term_only_before_effect plan027_successor_election_ --nocapture --test-threads=1`. В `ProposedLeaveThenTransfer` ожидаются 3 выданных Q, 2 установки с flush, 2 Apply, 2 предложения и один эффект. В `ProposedLeaveReinstallThenTransfer` меняется только число Apply — 3. Оба варианта поздней доставки P и повтор envelope проверяются на сертификате владельца и истории обоих журналов.

### Исключения Windows

В обоих серверных профилях исключены 19 тестов, для которых первый раунд зафиксировал ошибки сокетов или ожидание `accept`. Файл `.tmp/plan027-5b2d-round2/socket-skips.txt` содержит полные имена для запуска вне песочницы.

- `grid_host::tests::sink_verifies_peer_against_configured_ca`
- `hc2::p3::tests::cancel_one_position_repeatedly_preserves_the_other`
- `hc2::p3::tests::default_member_stays_serial_without_test_window`
- `hc2::p3::tests::delayed_first_get_distinct_proofs_and_ordered_values_on_one_rpc`
- `hc2::p3::tests::drain_preserves_admitted_get_and_denies_deferred_put`
- `hc2::p3::tests::held_pair_rechecks_term_and_epoch_before_reply`
- `hc2::p3::tests::pair_drains_in_order_and_rejects_the_buffered_mutation`
- `hc2::p3::tests::same_key_same_partition_and_put_cannot_overtake`
- `hc2::p3::tests::serial_control_waits_for_a_before_dispatching_b_on_one_rpc`
- `hc2::p3::tests::setup_put_2_can_report_unavailable_after_backup_apply`
- `hc2::p3::tests::sliding_four_gets_then_put`
- `hc2::p3::tests::sliding_three_gets_then_put`
- `hc2::tests::real_socket_requires_mtls_dispatches_pushes_and_drains_to_zero`
- `imap_value_plane::tests::contention::p1_flush_blocks_another_key_only_within_its_partition`
- `imap_value_plane::tests::contention::p1_held_flush_expires_queued_sdk_get_without_lookup`
- `imap_value_plane::tests::contention::p1_split_flush_and_independent_get`
- `imap_value_plane::tests::contention::p2_split_reader_between_durable_ack_and_proposal`
- `imap_value_plane::tests::contention::p3_split_independent_proven_readers`
- `redis_tcp::tests::accepted_redis_socket_disables_nagle_before_serving`


### Зелёные прогоны

| Набор | Прошли | Игнорируются | Исключены по фильтру | Падения |
|---|---:|---:|---:|---:|
| Raft без трассы | 276 | 4 | 0 | 0 |
| Raft с `od7-read-trace` | 321 | 4 | 0 | 0 |
| Raft `plan027` с failpoints и sled | 61 | 0 | 314 | 0 |
| Сервер без трассы | 494 | 5 | 19 | 0 |
| Сервер с `od7-read-trace` | 601 | 5 | 19 | 0 |
| M3 на каждом из трёх входов | 81 | 0 | 99 | 0 |

Sled-прогон включает открытие полного журнала и снимка с хвостом и повтор старого сообщения после открытия. M3 принял 13 новых серверных расписаний и исторические входы 027.5a и 027.5b1. В Windows-прогонах не измерялась задержка живого вывода. Проверки с Linux и живым выводом оставлены владельцу.


### Порчи

`python .tmp/plan027-5b2d-round2/mutations.py` последовательно повторил все 12 порч первого раунда и восемь проверок решения 9. Каждая сборка дошла до теста, получила ожидаемое падение и вернула 101. После каждой порчи SHA-256 восстановленного файла совпал с исходным. Логи `corruption-01.log`–`corruption-20.log`, команды и три SHA-256 для каждой порчи находятся в `.tmp/plan027-5b2d-round2/`. Для порч 17–19 Windows-адаптер M3 также проверил восстановление обоих своих файлов.

| № | Порча раунда 2 |
|---|---|
| 13 | Отозвать свежие предложения при выборах. Падают три обычных ответа после позднего эффекта. |
| 14 | Прекратить наблюдение пригодного `PossiblySubmitted`. Падает тест переустановки после `ProposalDropped`. |
| 15 | Не дать переустановленному образу права пережить выборы перед его предложением. Падает расписание с retain после переустановки. |
| 16 | Ограничить продолжение истёкшего предложения поколением 0. Падает расписание с retain перед первым предложением и последующей инвалидацией. |
| 17 | Принять первый контекст при изменении G без продолжения. Падает отрицательная проверка `LeaderGapBeforeProposal`. |
| 18 | Пропустить проверку flush более ранней переустановки. Падает проверка последующего retain. |
| 19 | Сверить регистрацию PLAN-022 с полномочиями финального предложения. Падает положительная серверная строка с выборами преемника. |
| 20 | Отозвать `ProposalExpired` после выборов. Падает two3/93. |

M3 отдельно отвергает подмену поколения регистрации преемника, повторное предложение того же P, второй действительный эффект и отсутствие свидетельства инвалидации или эффекта. Эти порчи изменяют копии JSON в памяти.


### Проверки после восстановления

Повторный `cargo +1.94.0 test --locked -p hydracache-cluster-raft --test plan027_put_continuation -- --test-threads=1` дал 4/4. Тот же вызов с `--features od7-read-trace,test-failpoints,sled-log-store` дал 5/5. В этих запусках в обоих вариантах хвоста исходное предложение физически попало в журнал старого лидера. В варианте с заменой хвоста новый Q видит прежний R₀. Поздний оригинал ещё способен подействовать в прежней E, а регистрация не даёт разрешения переустановить его. Проверка снимка покрывает три фазы перед доставкой P, после инвалидирования и после собственного Start/Cancel. Для последнего варианта в фикстуре посеян сертификат, чтобы Start действительно применился и создал первый отзыв.

`plan027_proposed_leave_then_transfer_retires_read` повторён в обоих серверных профилях. После повторной доставки P проверены GET нового значения, следующий PUT, связь его сертификата с digest P′, оба журнала и оба события. Проверки joint/leave-joint, удаления владельца и смены лидера в одном term входят в существующие наборы Raft.

Итоговые SHA-256 исходников в `.tmp/plan027-5b2d-round2/final-source.sha256`. Diff отслеживаемых файлов рабочего дерева от `fcd8cde57`, включая первый раунд, сохранён в `.tmp/plan027-5b2d-round2/worktree.patch`. Новые серверные строки доступны отдельным JSONL в `crates/hydracache-server/tests/fixtures/`. После последних тестовых правок повторные clippy в обоих профилях и fmt прошли.

## Раунд 3

1. `crates/hydracache-server/src/imap_value_plane.rs` и `crates/hydracache-cluster-raft/src/{lib,put_continuity}.rs` проверяют точный сертификат, E, K и исходный срок под одним мьютексом. После смены лидера 1→3→1 в одном термине P и P′ в прежних E/K дают `Stored` без нового Q. Подтверждение после изменения E/K требует живой регистрации. Ready с `partition_view_fenced` даёт отказ. В `fcd8cde57` первый PUT мог принять точный сертификат в прежних E/K после замены снимком или восстановления. Для P сохранено это поведение, для P′ разрыв применённой истории по-прежнему даёт отказ.
2. `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs` связывает каждую фазу `authority_changes` с предложением, инвалидированием, переустановкой или эффектом. Проверяет, что термин инвалидирования не превосходит термин следующей установки.
3. `crates/hydracache-cluster-raft/src/put_continuity.rs` записывает логического лидера `0` и в срезе эффекта, и в истории эффектов при применённом удалении лидера. `crates/hydracache-server/src/imap_put_route_tests.rs` воспроизводит удаление перед эффектом и успешное подтверждение. M3 сверяет захваченные записи для одного и двух писателей через `crates/hydracache-server/tests/fixtures/imap_put_proposed_rows.jsonl`.
4. `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs` сверяет digest каждого предложенного образа с `value_sha256` соответствующего `writer_slot/seq`. Подмена digest другого писателя отклоняется и при согласованной подмене всех образов.
5. `crates/hydracache-cluster-raft/src/put_continuity.rs` убирает повторный расчёт размещения в `record_fresh_install`. Тест проверяет ноль расчётов на установке при одном и двух резервах.

Проверки на Cargo 1.94.0 выполнены последовательно с `--locked`, `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_BUILD_JOBS=4` и `--test-threads=1` для тестов. Raft прошёл 280 тестов без трассы, 325 с `od7-read-trace` и 65 в наборе `plan027` с failpoints и sled. Сервер прошёл 496 и 603 теста в двух профилях. M3 прошёл по 84 теста на встроенном наборе, архиве 027.5a и совмещённом архиве 027.5b1. `clippy --all-targets -- -D warnings` прошёл в обоих профилях Raft и сервера, отдельный clippy для M3 с Windows-адаптером и `fmt --check` также прошли. После исправления точки регистрации причины `revoked` повторены оба серверных профиля и все три набора M3.

Для независимого повтора из корня проекта доступны `python .tmp/plan027-5b2d-round3/run.py matrix` и `python .tmp/plan027-5b2d-round3/run.py m3`. Полные вызовы Cargo и коды возврата записаны в `.tmp/plan027-5b2d-round3/checks.jsonl`. Использован список 19 сетевых исключений Windows из раунда 2. Живой вывод лидера на Linux и межузловая сверка журналов 027.6 остались за рамками локального прогона.

До исправлений падали `red-1.log`, `red-2-4.log`, `red-3-retry.log` и `red-5-placement.log`. Повтор `python .tmp/plan027-5b2d-round3/mutations.py` вернул исходное требование живой регистрации, допустил ложный `proposal_expired`, вернул сырой ID лидера, пропустил сверку digest и вернул лишний расчёт соответственно. Все пять сборок дошли до ожидаемого падения теста с кодом 101. SHA-256 восстановленных файлов совпали в каждом случае. Сверены также SHA-256 файлов Windows-адаптера M3. Доказательства в `mutation-*.log`, `mutations.jsonl`, `m3-restored.sha256` и `final-source.sha256` в каталоге раунда 3.

Сравнение размещения выполнено командами `python .tmp/plan027-5b2d-round3/placement.py prepare` и `python .tmp/plan027-5b2d-round3/placement.py compare`. Временные счётчики в копиях исходников измерили настоящий прямой маршрут `plan027_ordinary_direct_put_cost_is_unchanged`. Во всех десяти вариантах каждого профиля результаты совпали с `fcd8cde57`. При одном и двух резервах в Raft по два вызова расчёта, а на сервере пять и шесть соответственно для обычного назначения, шесть и восемь для закреплённого. Подробности в `.tmp/plan027-5b2d-round3/placement.json`. После восстановления исходников также прошли проверка SHA-256 и повторный `cargo +1.94.0 fmt -p hydracache-cluster-raft -p hydracache-server -- --check`.
