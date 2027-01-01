# 027.6d · Пересылка и попытки M3

В сборке с `od7-read-trace` входной узел записывает `send_stopped` с fingerprint отправки, поколением, корреляцией и номером. Guard пишет `transport_unknown` при уничтожении незавершённого вызова транспорта. Код различает отмену будущего и возвращённую транспортную ошибку, чтобы сверить ответ HC/2 отдельно от решения владельца.

В `plan027-6-v1` валидатор различает точный отказ до передачи и неизвестный исход после возможной передачи. При наличии приёма проверяется самостоятельная история владельца. Потеря ACK после применения сохраняет эффект как `own_proposal` и исход клиента как `Unavailable`. Для продолжения пересылки нужен принятый `NotStarted`. В захватах ожидаемое размещение взято из снимков Raft; нижняя граница эффекта привязана к приёму исполняющей отправки или к локальному допуску.

## Изменения

- `crates/hydracache-server/src/imap_hc2_route.rs` пишет терминальные строки отправки и отмены ожидания маршрута под `od7-read-trace`.
- `crates/hydracache-server/tests/support/imap_m3_forward_trace.rs` проверяет завершение обеих отправок, связь с HC/2 и разрешение второго маршрута.
- `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs` использует результат `validate_server` для проверок контекстов, исходного срока, причины отсутствия кандидата и ACK каждой установки. Сверка отдельных попыток по K использует специализированный валидатор. Порядок предложений проверяется по строкам Raft на владельце.
- `crates/hydracache-server/tests/support/imap_m3_put_history.rs` использует список резервов в проверке образа и размещения. `imap_m3_put_history_tests.rs` повторно разбирает фактические журналы и меняет отдельные строки для отрицательных проверок.
- `crates/hydracache-server/src/imap_put_forwarded_tests.rs` захватывает серверные расписания с независимым снимком размещения. `imap_put_confirmation_tests.rs` проверяет однократное предложение на фактических участниках теста.

## Выходы и ожидания

| Место | Последняя строка | Решение валидатора | Тест |
|---|---|---|---|
| Первая проверка `send_owner_once`, транспорт отсутствует или срок истёк | `send_refused/no_transport` или `send_refused/expired` до `sent` | Точный `Unavailable` или `DeadlineExceeded`. Приём владельцем исключён | `NoOwnerTransport`, `DeadlineBeforeFirstSend` |
| Последняя проверка drain или срока после `sent` | `send_stopped/draining_before_send` или `deadline_before_send` | Точный отказ, приём и эффект этой отправки исключены | `DrainBeforeSecond`; срок на этой проверке сверён по коду |
| Транспорт вернул `DeadlineBeforeSend` | `send_stopped/deadline_before_send` | Точный `DeadlineExceeded` | `FirstDeadline`, `SecondDeadline` |
| Таймаут транспорта, ошибка или потеря ACK | `send_stopped/transport_unknown` | `Unavailable`; приём, исполнение и эффект сверяются по журналу владельца | `SecondLost`, `LostRefusal`, `LostStored` |
| Отброшено будущее во время вызова транспорта | `send_stopped/transport_unknown`, `dropped=true` | Отмена HC/2; решение владельца проверяется отдельно | Десять `M-*-forwarded-Cancel*`, `CancelOwnerWait` |
| Владелец вернул обычный ответ или отказ | `ingress_reply` | Проверяется точный ответ HC/2. Поздний Stored даёт неизвестный исход | `RouteRefused`, `DrainAfterTransfer`, `IngressRefused` |
| Владелец вернул второй `NotStarted` | `ingress_reply/not_started` | Окончательный отказ. Повтор завершён | `SecondNotStarted` |
| Вызов владельца ждёт догоняющего представления | `owner_wait_cancelled`, `route_refused`, `admission_refused` либо последующий `put_entered` | Допуск сверяется с ролями. Входной узел должен входить в набор резервов владельца | `CancelOwnerWait`, `SecondCallWaitsThenReauthorizes` с двумя резервами |
| Вход после первого точного `NotStarted` ждёт обновления маршрута | `refresh_cancelled` или `refresh_stopped` | Допуск и следующая отправка отсутствуют | `CancelRefresh`, `plan027_b33c_*` |
| После обновления маршрута, до второго `sent` или локального допуска | `refresh_dispatch_refused` после `route_refreshed` | Точный отказ. Допуск и передача отсутствуют | `DrainBeforeDispatch` |
| Локальное продолжение или результат второй отправки | `local_put_entered`, `local_admission_refused` либо терминал второй отправки | Максимум одно исполнение; повтор после второй отправки не допускается | `Local`, `Remote`, `SameOwner`, `plan027_b33c_*` |

## После ревью 1

Четыре регрессии воспроизведены до исправлений в `r2/red-review1.log`. Расписание `SecondCallWaitsThenReauthorizes` проверяется с двумя резервами из снимка Raft. В проверке SDK точный результат сверяется с HC/2, а `local_timeout` допустим при отсутствии декодированного ответа. Отмена проверяется по строке HC/2 и серверному терминалу. Новые квитанции сохраняют факт декодирования ответа для повторной сверки.

`replay_full_history` проверяет терминал каждого вызова с корреляцией тем же валидатором, что и живой отчёт M3. Тесты удаляют и дублируют терминалы. Для обычных ответов и `LostStored` используются реальные захваты чистой схемы с одним резервом. Для сценариев без исполнения строки маршрута из серверных захватов привязаны к идентичности чистой схемы. `LostStored` сохраняет эффект `own_proposal`. Повтор строки `proposal` также отвергается.

В `DeadlineBeforeFirstSend` приостановленные часы переводятся непосредственно перед первой проверкой `send_owner_once`. Тест проверяет точный код, диагностическую причину и отсутствие отправки. Отсутствие транспорта проверяется отдельным серверным захватом.

Журналы второго прогона находятся в `.tmp/plan027-6d/r2/`. Для независимой проверки tester может повторить команды ниже.

| Команда | Проверки |
|---|---|
| `python -B .tmp/plan027-6d/r2/check.py capture_refresh capture_full capture green` | Новые бессетевые захваты и 11 регрессионных тестов. Матрица SDK покрывает 14 расписаний. Матрица полного replay изменяет по одному терминалу в 15 расписаниях. |
| `python -B .tmp/plan027-6d/r2/check.py replay replay_d` | 14 проверок предыдущего этапа и 11 проверок текущего. Повторный разбор сверяет SHA-256 исходных строк до и после тестов. |
| `python -B .tmp/plan027-6d/r2/check.py matrix_r2` | В обычной сборке и сборке с трассировкой прошли соответственно 21/282 теста `imap_m3::`, 298/340 адресных серверных тестов и 673/800 тестов `--lib` без сети. Команды Clippy с `-D warnings`, `fmt --check` и списки исключений сохранены в журналах. |
| `python -B .tmp/plan027-6d/r2/check.py recheck_r2 replay_d` | Повтор обеих сборок `imap_m3::`, Clippy, `fmt --check` и регрессий после исправления замечания Clippy в тесте. |
| `python -B .tmp/plan027-6d/r2/check.py evidence` | 126 совпадений с архивным эталоном. Linux-ветки скомпилировались в изолированной копии Windows в двух конфигурациях. В журнале `wiring-trace.log` есть прежнее предупреждение о неиспользуемом `ReplicaCheckpoint::prefix`. |
| `cargo +1.94.0 fmt -p hydracache-server` и `git diff --check` | Форматирование исходников и проверка пробелов. |

В каждой сборке `--lib` исключены 24 сетевых теста. Пять локальных диагностик пропущены по `#[ignore]`. Сетевые тесты, WSL и живой M3 оставлены Claude. В матрице SDK используются серверные строки HC/2 и моделируемые клиентские исходы.

| Файлы | Правка после ревью |
|---|---|
| `src/imap_hc2_route.rs`, `src/imap_put_forwarded_tests.rs` | Терминал до `sent` и серверные расписания для обоих отказов, ожидания с двумя резервами и чистой схемы. |
| `tests/support/imap_m3_forward_trace.rs`, `tests/support/imap_m3_read_index_trace.rs` | Привязка терминала к попытке, роли после ожидания, общая сверка с HC/2, проверка повтора предложения. |
| `tests/support/imap_m3_clean.rs`, `tests/support/imap_m3_put_history.rs` | Сохранение свидетельства SDK и проверка завершений при повторном разборе истории. |
| `tests/support/imap_m3_history_tests.rs`, `tests/support/imap_m3_put_history_tests.rs` | Сквозная проверка разбора остановленной истории, матрица SDK и изменение терминалов по одной строке. |

## После ревью 2

Правку сделал Claude.

- Срок мог закончиться при расчёте бюджета первой пересылки, до `send_owner_once`. Теперь и этот отказ пишет `send_refused/expired`. Захват `DeadlineBeforeOwnerCall` оставляет на бюджет полмиллисекунды.
- Таймеры стенда и SDK одинаковы, по 4 с. Первым может сработать любой, а ответ может прийти после них. Все четыре сочетания означают для клиента неизвестный исход и принимаются. Решение сервера по-прежнему сверяется с HC/2, эффект с журналом Raft.

Если входной узел отказал до выбора маршрута, строки пересылки нет и история остаётся неполной. Такой вывод не пройдёт и так: запись получила отказ.

Повтор: `python -B .tmp/plan027-6d/r3/check.py capture_refresh capture_full capture green replay replay_d`, 11 и 14 проверок.

## Проверки

До правки `plan027_6c_review3_predecessor_matrix` воспроизвёл десять отказов `missing_forward_owner_reply` на захватах 027.6c. Журналы находятся в `.tmp/plan027-6d/`.

| Команда | Результат |
|---|---|
| `python -B .tmp/plan027-6d/check.py capture_refresh replay_d replay` и `python -B .tmp/plan027-6d/check.py capture replay replay_d` | Результаты в `capture-*.log`, `replay.log` и `replay-d.log`. |
| `python -B .tmp/plan027-6d/check.py matrix`, `default_server confirm_m3` и `replay_d confirm_m3` | Две сборки `imap_m3::`, адресных и бессетевых `--lib`, обе проверки Clippy и форматирование. |
| `python -B .tmp/plan027-6d/check.py evidence` | 126 совпадений, в том числе 84 точные причины отказа. Участки Linux `cfg` проверены в изолированной копии Windows. |
| `cargo +1.94.0 fmt -p hydracache-server` и `git diff --check` | Форматирование выполнено. |

Tester может повторить команды из таблицы и проверить точные причины порчи в `plan027_6d_*`. Имена пропущенных сетевых тестов есть в `socket-tests-default.txt` и `socket-tests-trace.txt`. Сетевые тесты, WSL и живой M3 выполняет Claude.

<details>
<summary>24 сетевых теста для Claude</summary>

- `accepted_redis_socket_disables_nagle_before_serving`
- `cancel_one_position_repeatedly_preserves_the_other`
- `default_member_stays_serial_without_test_window`
- `delayed_first_get_distinct_proofs_and_ordered_values_on_one_rpc`
- `drain_preserves_admitted_get_and_denies_deferred_put`
- `held_pair_rechecks_term_and_epoch_before_reply`
- `http_raft_sink_times_out_when_peer_accepts_without_reply`
- `p1_flush_blocks_another_key_only_within_its_partition`
- `p1_held_flush_expires_queued_sdk_get_without_lookup`
- `p1_split_flush_and_independent_get`
- `p2_split_reader_between_durable_ack_and_proposal`
- `p3_split_independent_proven_readers`
- `pair_drains_in_order_and_rejects_the_buffered_mutation`
- `plan027_b33c_transport_disconnect_before_owner_receive`
- `plan027_b33c_transport_real_owner_redirect_and_lost_reply`
- `plan027_b33c_transport_refuses_redirects`
- `real_socket_requires_mtls_dispatches_pushes_and_drains_to_zero`
- `same_key_same_partition_and_put_cannot_overtake`
- `serial_control_waits_for_a_before_dispatching_b_on_one_rpc`
- `setup_put_2_can_report_unavailable_after_backup_apply`
- `sink_verifies_peer_against_configured_ca`
- `sliding_four_gets_then_put`
- `sliding_three_gets_then_put`
- `snapshot_http_timeout_reports_failure_and_releases_inflight_feedback`

</details>

## Архив

Комплект `od7-p276d-20270101-01`, SHA-256 файла `SHA256SUMS`: `8f7d4845877a75d1c7bddaf3fd612e02a3f9b2c27e5838fdbf3cad693ad216ea`.
