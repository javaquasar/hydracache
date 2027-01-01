# 027.6c · Исправления после ревью 2 и 3

- `tests/support/imap_m3_read_index_trace.rs` принимает `prepare/started → decision/cancelled` в `plan027-6-v1` после сертификации A. Требуются полная запись `continuity.predecessor` и согласованный `predecessor_read`. Прежний случай `unknown` требует отсутствия повторного чтения. Удаление свидетеля, смена исхода и порча префикса дают `unexplained_put_decision`.
- `tests/support/imap_m3_put_history.rs` сверяет `local_flush/failed` с последней установкой типа `write`. В захвате `FlushChain` B сначала завершает A, затем падает на своём flush. C завершает B и записывает своё значение. На владельце эффекты A, B и C стоят на индексах Raft 7, 8 и 9, строки журнала 30, 44 и 53. Удаление свидетельства C оставляет эффект B несопоставленным.
- `src/imap_value_pending_deadline_tests.rs` добавляет захваты трёх in-process узлов под `od7-read-trace`. `tests/support/imap_m3_put_history_tests.rs` проверяет серверные вызовы, историю Raft и принадлежность эффектов штатными функциями. В проверке компенсации сохранён весь разобранный вызов B из `Flush`, включая успешное выполнение и ответ. C в `Foreign` записал тот же ключ, те же байты и версию 3 в эпохе 4. Сертификат B относится к эпохе 3. Сверка `successful_puts` с точными сертификатами в `history::validate` первой возвращает `history_success_without_effect` с префиксом и строкой B. Отдельный вызов `assign_effects` на тех же разобранных вызовах и эффектах даёт тот же отказ. Контроль подтверждает, что эффект C принадлежит C.

## После ревью 3

Автоматический фильтр OpenAI остановил разработчика в начале этой правки. Её закончил Claude.

- Пересланный B, который завершил A и закончился до повторного чтения, получает тот же разбор, что и прямой: эффект A связывается по полной записи `continuity.predecessor`. Если повторное чтение уже было, работает прежняя проверка пересылки.
- Отмена из `prepare/started` разрешена только до `predecessor_finished`. Дальше до собственной установки сервер не ждёт.
- Порча журнала в тестах раньше могла не затронуть строку, а проверка «строка изменилась» этого не видела из-за переводов строк Windows. Исправлено.

- Запись о завершении предшественника принимается только с её итогом: `predecessor_failed`, `predecessor_finished` или отмена в месте, где сервер ждёт (ревью 4, `plan027_6c_review4_rejects_impossible_completion_results`).

`plan027_6c_review3_predecessor_matrix` проверяет 52 настоящих захвата: A долговечна или её `flush` отказал, B прямой или пересланный, 13 концов B.

| Конец B | Эффекты | Прямой | Пересланный |
|---|---:|---|---|
| Отмена или срок во время ACK | 0 | принят | срок принят, отмена до 027.6d |
| Отмена или срок после предложения, A применена позже | 1 | принят | срок принят, отмена до 027.6d |
| Отмена или срок после предложения, A не применена | 0 | принят | срок принят, отмена до 027.6d |
| Отмена или срок повторного чтения | 1 | принят | срок принят, отмена до 027.6d |
| Отмена, срок или отказ проверки покрытия | 1 | принят | срок и отказ приняты, отмена до 027.6d |
| Отказ `flush` самого B | 1 | принят | принят |
| Успех | 2 | принят | принят |

Без записи о завершении каждый случай с эффектом отвергается. Отмена пересланного B сейчас даёт `missing_forward_owner_reply`, то есть неполную историю. Запись, которая объясняет такую отмену, добавляет 027.6d.

Недостижимо: применение A после повторного чтения и позже, поскольку сервер читает заново только после сертификата A. Отказ повторного чтения из-за смены лидера отдельно не захвачен, его решение `before_apply` совпадает с отказом покрытия.

## Выходы B до собственной установки

В столбце «Последнее событие» указана запись PUT перед `decision`. После `prepare/predecessor_finished` повторный проход до собственной установки синхронный.

| Место | Последнее событие | Решение валидатора | Проверка |
|---|---|---|---|
| `finish_anonymous_pending` до предложения. Проверки полномочий, образа и блокировки, транспорт и ACK | `prepare/started` при отмене, `prepare/predecessor_failed` при отказе или исчерпании срока | `cancelled` с `unknown` и полной записью без `predecessor_read`. `before_apply` при отказе | `CancelAck`, `CancelAckLate`, `plan022_deadline_on_predecessor_ack`, `plan022_surfaces_refuse_b_when_predecessor_cannot_finish` |
| Допуск предложения A, отправка и ожидание применения. Отказ Raft, смена полномочий или срок. Срок сразу после сертификации A | `prepare/started` при отмене во время ожидания, `prepare/predecessor_failed` при возврате ошибки | `cancelled` с `unknown`. `before_apply` сохраняет отдельно доказанную возможность позднего эффекта A | `Deadline`, `plan022_deadline_waiting_for_p_to_apply`, `plan022_epoch_or_generation_change_fences_completion`. Проверка срока сразу после сертификации сверена по коду |
| До записи о завершении: `prepare_predecessor`, повторный `flush` A, `check_installed` | `prepare/predecessor_failed` | `before_apply` без `continuity.predecessor`. Собственного предложения ещё нет | `plan022_failed_flush_requires_fresh_durability`, остальное сверено по коду |
| `request_predecessor_read_index`. Отмена, отказ или срок повторного чтения | `prepare/started` при отмене, `prepare/predecessor_failed` при ошибке | `cancelled` с `certified` и согласованной попыткой 0. `before_apply` с `DeadlineExceeded` при таймауте чтения | `CancelRead`, `ReadDeadline` |
| `check_applied`, `check_pending_backup_coverage` и `ready_to_write` при продвижении. Проверки сертификата, доступности хранилища и ответов резервов | `prepare/started` при отмене во время запроса покрытия, `prepare/predecessor_failed` при ошибке | `cancelled` с `certified` и завершённым повторным чтением. `before_apply` с `Unavailable` при отказе или сроке проверки покрытия | `CancelCoverage`, `CoverageDeadline`, `CoverageRefused`, `plan022_deadline_and_cancellation_during_coverage`, `plan027_initial_refresh_predecessor_coverage_refused_after_proof`. Ветвь `ready_to_write` после A сверена по коду |
| Повторная регистрация watch, захват storage, проверка fence, маршрута, срока и сертификата A во втором проходе | `prepare/predecessor_route_refused`, `refreshed_route_refused`, `predecessor_uncertified`, `storage_busy`, `forwarded_route_refused`, `deadline_expired` либо `authority/refused` | `before_apply` по действующим проверкам события, маршрута и полномочий | `plan022_refreshed_route_is_rechecked_after_predecessor`, `plan027_forwarded_updated_route_after_predecessor`, `plan027_m3_round4_prepare_terminal_pairs`. Отдельные выходы сверены по коду |
| `prepare` в режиме `Successor`. Состав, эпоха, размещение, владелец, журнал, покрытие prior, новое pending, вычисление записи и срок | Именованный отказ `prepare/*` либо `prepare/started` при проверке срока перед решением | `before_apply`. Для терминального `started` нужны нулевой остаток срока, повторное доказательство и `predecessor_finished` | `plan022_original_deadline_covers_both_writes`, `plan022_red_successor_deadline_after_read`, `plan027_m3_round4_prepare_terminal_pairs` |
| Граница `journal.install`. Срок до вызова, ошибка записи, занятость, лимит снимков | `local_install/started`, `failed`, `busy`, `snapshot_capacity` | `before_apply` при сроке или занятости, `ambiguous` при ошибке записи, `refused` при лимите | `plan022_red_successor_deadline_after_certificate`, `plan027_m3_round4_prepare_terminal_pairs` |

Анонимный PUT M3 выполняется без TTL и идентификатора. Для остальных входов `prepare/clock_refused` даёт `before_apply`, а `prepare/identity_epoch_refused` даёт `refused`. Досрочные выходы идемпотентности и expiry из `prepare/started`, а также `local_install/conflict`, `identity_capacity`, `identity_retired` и `replayed` остаются за пределами грамматики M3. Серверные проверки включают `plan022_legacy_delete_replay_after_predecessor_deadline` и `plan022_identified_negative_pending_requires_its_identity`.

## Проверки после ревью 3

`.tmp/plan027-6c/d5/`: `check.py capture replay` даёт 14 из 14. До правки валидатора падали матрица (`red-matrix2.txt`) и отмена после `predecessor_finished`.

## Проверки и независимый повтор

Журналы и драйвер в `.tmp/plan027-6c/d4/`. До правки две отмены дали `unexplained_put_decision`, а отказ flush B дал `unclaimed_effect_on_writer_partition` на индексе 8. Журнал `red-review2.log` содержит все три отказа. Материалы ревью 1 сохранены в `.tmp/plan027-6c/d3/`.

| Команда | Результат |
|---|---|
| `python -B .tmp/plan027-6c/d4/check.py capture replay` | Захваты сервера и 11 регрессий прошли. При разнесении stderr по участникам пересчитан только `EPOCH.seq`. |
| `python -B .tmp/plan027-6c/d4/check.py matrix` | `cargo +1.94.0 test --locked -p hydracache-server` в обычной сборке и с `od7-read-trace`. `imap_m3::` дал 21 и 279 тестов, адресные серверные проверки 298 и 336, весь бессетевой `--lib` 673 и 796. Исключено по 24 сокетных теста. `clippy --all-targets -- -D warnings` прошёл с `--all-features` и без, `fmt --check` прошёл. |
| `python -B .tmp/plan027-6c/d4/check.py evidence ownership_mutation` | Совпали все 126 архивных решений, включая 84 отказа. Обе проверки кода под Linux `cfg` в изолированной копии Windows прошли. В варианте с трассировкой остался прежний `dead_code` для `ReplicaCheckpoint::prefix`. Отключение правила принадлежности дало ожидаемый провал теста компенсации. Исходник в копии восстановлен, SHA-256 совпал. |
| `cargo +1.94.0 fmt -p hydracache-server` и `git diff --check` | Форматирование выполнено, `git diff --check` прошёл. |

Tester может повторить `capture replay`, `matrix`, `evidence ownership_mutation` и `sanitize`. В `capture-sha256.json` зафиксированы входы, в `archive-comparison.json` решения архива. WSL, сокетные проверки и живой M3 остаются за Claude.

## Архив

Комплект `od7-p276c-20270101-01`, SHA-256 файла `SHA256SUMS`: `8330177457b9fe339fb02b7c623243b2f9e9e25aa261c32fe851fa00cc0808a9`.
