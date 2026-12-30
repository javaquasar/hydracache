# 027.5b2c · Ожидание лидера до первой установки PUT

База сравнения — `0fa1bbdbb`, ветка `docs/0.75-od7-latency-budget`. Логи Windows и команды собраны в `.tmp/plan027-5b2c/`.

## Изменения

| Файлы | Работа |
|---|---|
| `crates/hydracache-cluster-raft/src/{put_continuity,read_index}.rs` | Исходная регистрация прямого маршрута, наблюдение при логическом лидере `0`, выдача и снятие Q по токену и `(E,K,G)`, проверка `K ≤ iC ≤ iQ ≤ applied == commit` перед callback. G первой установки передаётся b2d. |
| `crates/hydracache-server/src/{imap_hc2_route,imap_owner_read,imap_value_plane}.rs` | Допуск на первом локальном маршруте, повторная авторизация после наблюдаемого изменения, пауза до пригодного лидера, повтор readiness под свежим доказательством и обновление эпохи под fence. Преемник PLAN-022 получает отдельный watch. |
| `crates/hydracache-server/src/{imap_put_confirmation,imap_put_continuation}.rs` | Общий помощник ожидания полномочий с паузами 5, 10 и 20 мс в пределах исходного срока. |
| `crates/hydracache-cluster-raft/src/read_index_diagnostics.rs`, `crates/hydracache-server/src/{imap_owner_read_m3,imap_put_path}.rs` | Привязка Q к токену, G, индексу выдачи и термину commit, история наблюдавшихся переходов и замер ожидания. |
| `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs`, `crates/hydracache-server/tests/fixtures/imap_put_initial_wait_rows.jsonl` | Проверка новой истории, строки из серверных расписаний и сверка термина инвалидирования с первой попыткой продолжения после него. |
| `crates/hydracache-server/src/imap_put_route_tests.rs`, `crates/hydracache-cluster-raft/src/put_continuity.rs` | Красный сценарий 189, отрицательная пара с собственным `Start/Cancel`, последующие расписания и проверки fence. |
| `docs/adr/0026-imap-put-confirmation-after-epoch-change.md`, `docs/plans/0.75/PLAN-027.md`, `docs/plans/V0_75_EXTENDED_IMAP_SURFACE_PLAN.md` | Нормативные условия ожидания и переходов до первого callback. |

## Прогоны

`red-and-baseline-v2.log` фиксирует содержательный отказ до Q₂ в `plan027_initial_leader_transfer_retires_first_read`. Сценарий с `Start/Cancel` и базовый тест стоимости прошли. В первом зелёном прогоне `first-candidate.log` прошли все три проверки.

Целевой серверный прогон `server-focused-trace.log` прошёл 29 тестов. Исходная проверка joint зафиксировала ошибку фикстуры. Пустая команда выхода обрабатывалась как no-op, поэтому стенд теперь передаёт `context`, как в Raft-тестах. Правило ожидания выхода из joint подтверждает отдельный сценарий с истечением D.

Для воспроизведения запустить `python .tmp/plan027-5b2c/checks.py focused`, `python .tmp/plan027-5b2c/checks.py matrix` и `python .tmp/plan027-5b2c/checks.py m3` последовательно. Журнал `checks.jsonl` содержит точные аргументы и код выхода каждого вызова. Скрипт использует `cargo +1.94.0 --locked`, `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_BUILD_JOBS=4` и `--test-threads=1` для тестов.

## Расписания

Счётчики относятся к одному прямому вызову с одним резервом. Для PLAN-022 посев оставляет pending предшественника, а строка считает работу следующего вызова. В pinned-расписании с двумя резервами считаются обе отправки Apply.

| Сценарий | Q / Install / Apply / Propose | Контроль |
|---|---|---|
| Обычный PUT | 1 / 1 / 1 / 1 | `plan027_ordinary_direct_put_cost_is_unchanged` |
| 189 и потеря с возвратом лидера в том же термине | 2 / 1 / 1 / 1 | `plan027_initial_leader_transfer_retires_first_read`, `plan027_initial_leader_gap_waits_on_the_original_deadline` |
| Лидер отсутствует на первом маршруте, затем появляется | 1 / 1 / 1 / 1 | `plan027_initial_leader_gap_waits_on_the_original_deadline` |
| Выборы до выдачи Q и новый термин без commit | 1 / 1 / 1 / 1 | `plan027_route_accepts_observed_term_changes`, `plan027_initial_leader_waits_through_elections_for_current_term_commit` |
| Выборы между доставкой Q и первым fence | 2 / 1 / 1 / 1 | `plan027_tester_initial_authority_rejections`, вариант `Leadership` |
| Выборы во время pinned readiness | 2 / 1 / 2 / 1 | `plan027_initial_election_during_pinned_readiness`, три probe с двумя резервами |
| `NodeLeft`, transfer и joint до Q₂, либо переходы разнесены между Q | 2 / 1 / 1 / 1 и 3 / 1 / 1 / 1 | `plan027_initial_read_observes_membership_and_joint_history` |
| Чужие Start/Cancel и два K до первого Q | 1 / 1 / 1 / 1 | `plan027_initial_read_observes_membership_and_joint_history` |
| Совместный разрыв E/K и два отдельных изменения E | 2 / 1 / 1 / 1 и 3 / 1 / 1 / 1 | `plan027_initial_refresh_accepts_combined_cut`, `plan027_live_watch_replaces_two_retired_initial_proofs` |
| Переход из b2c в retain, подтверждение и переустановку | 3 / 1 / 2 / 1, 3 / 1 / 1 / 1 и 3 / 2 / 2 / 2 | `plan027_initial_leader_transfer_flows_into_installed_put_authority` |
| Предшественник PLAN-022 и преемник после выборов | 3 / 2 / 2 / 2 | `plan027_initial_election_before_plan022_successor`, два разных эффекта |
| Срок без лидера, после снятия Q или без нового кворума | 0, 1 или 2 / 0 / 0 / 0 | `plan027_initial_leader_gap_waits_on_the_original_deadline`, `plan027_tester_deadline_during_fresh_read_has_no_effect` |
| Свой Start/Cancel, изменение R₀, роли, поколения или голоса, restore и Ready | 1 или 2 / 0 / 0 / 0 | Отрицательная пара `plan027_initial_leader_transfer_cannot_restore_revoked_watch`, `plan027_tester_initial_authority_rejections`, `plan007_recomputed_route_requires_the_original_replica_generations` и Raft-тесты первой установки |
| Другой лидер прежнего термина после регистрации второй партиции | 1 / 0 / 0 / 0 | `plan027_initial_leader_gap_other_registration_preserves_term_leader` |
| Отзыв доступа до Q₂ или перед callback, второй вызов при занятом writer | 0, 1 или 2 / 0 / 0 / 0 | `plan008_recheck_access_and_raft_authority_before_the_first_install`, `plan027_initial_leader_gap_waits_on_the_original_deadline` |

`plan027_initial_fence_and_callback_boundary` проверяет `D−1 нс`, `D`, `D+1 нс` и запрет второй одновременной выдачи. `plan027_tester_cancel_reissued_proofs_releases_capacity` проверяет освобождение всех 256 контекстов.

## Пропуски

19 сокетных тестов исключены по `.tmp/plan027-5b2d-round2/socket-skips.txt`. Linux и живой вывод выполняет владелец задачи.

## Раунд 2

Работа продолжена поверх незакоммиченного результата первого раунда на `0fa1bbdbb`. Входные хэши всех перечисленных в исходном манифесте файлов `crates/` совпали. `PLAN-027.md` и этот отчёт уже отличались от входного манифеста. Их рабочее содержимое сохранено, исходный отчёт дополнен этим разделом.

| Пункт ревью | Изменение и проверка |
|---|---|
| 1. Преемник PLAN-022 | В `crates/hydracache-server/src/imap_value_plane.rs` колбэк маршрута наблюдаемого преемника использует срез действующего fence. Для прежнего маршрута без наблюдения сохраняет проверку лидера. В `imap_put_route_tests.rs` первый Apply версии 2 отклоняется, затем проверяются точный `ReplicaPrefix` для prior и повтор Apply. Отдельный сценарий меняет E чужой задачей между ACK и предложением. Оба сценария проверяют `Stored` и два сертифицированных эффекта версий 1 и 2. |
| 2. Чужие PUT до первого Q | В `crates/hydracache-cluster-raft/src/put_continuity.rs` повторный чужой эффект сохраняет разрешение закончить обычный PUT после отзыва регистрации. Серверный тест завершает две чужие записи, ожидает версию 3 и проверяет отсутствие признака b2c в трассе. |
| 3. Поколение отказа предложения | В `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs` отказ исходного предложения сверяется с поколением Q, которым был авторизован первый fence. Реальная строка `InitialTransferThenRetain` содержит поколение 2, тест подменяет его нулём. |
| 4. Ожидание до установки | M3 сверяет переходы с исходной регистрацией до проверки истории установленного образа. Проверки включают `InitialRetiredLeaderDeadline` и `InitialTwoWaitsDeadline`. Во втором сценарии после одного Q происходят два переноса лидерства, новый Q до D отсутствует, установка, Apply и предложение отсутствуют. |
| 5. Повтор readiness | M3 проверяет readiness на успешном пути после снятого fence с пробами. `InitialCombined` и `InitialCombinedTwoBackups` сняты с реальных серверных расписаний. Проверки удаляют последнюю пробу для каждого числа резервов и обе пробы для двух резервов. |
| 6. Полномочия и ожидания | В `read_index.rs` и `read_index_diagnostics.rs` Raft фиксирует фактического лидера при отказе fence. M3 сверяет `leader_changed`, `ineligible` и начальные `authority_changes` с `initial_transitions`, включая обе границы каждого перехода. `imap_owner_read.rs` и `imap_put_path.rs` записывают паузы отдельно, с контекстом снятого Q, началом, назначенным сроком пробуждения и фактическим пробуждением. M3 проверяет паузы 5/10/20 мс и сброс после нового Q. Допустимое пробуждение после D ограничено временем зафиксированного отказа по сроку. |

До исправлений `round2-red-server-rerun.log` зафиксировал 3 содержательных падения при 1 успешном контроле. Оба сценария преемника вернули неизвестный исход, а вызов после двух чужих PUT отказал до Q. `round2-red-m3.log` зафиксировал 4 содержательных падения. Старый валидатор отверг реальный Retain и оба отказа до установки, принял отсутствие readiness для одного резерва и три подмены полей полномочий. В первом серверном прогоне после исправлений тест восстановления дошёл до `Stored`, но общий счётчик включал ещё одну пробу. Проверка уточнена и требует точного ответа `ReplicaPrefix` между отказом и повтором Apply. Итоговый целевой серверный прогон прошёл 33 из 33 тестов.

9 строк итоговой `crates/hydracache-server/tests/fixtures/imap_put_initial_wait_rows.jsonl` извлечены из `round2-server-focused-trace.log`. Хэши лога и фикстуры записаны в `round2-fixture-source.txt`. В `InitialTwoWaitsDeadline` до Q и после него назначены отдельные паузы по 5 мс. Последнее пробуждение и отказ по сроку зарегистрированы в `D + 450 000 нс`.

### Матрица Windows

`python .tmp/plan027-5b2c/checks.py focused matrix m3` запускает проверки последовательно. `checks.jsonl` содержит точные аргументы Cargo и коды выхода, `round2-*.log` содержит вывод.

| Набор | Прошло | Падения | Игнорировано | Отфильтровано |
|---|---:|---:|---:|---:|
| Целевые серверные тесты, `od7-read-trace` | 33 | 0 | 0 | 607 |
| Raft, базовый профиль | 283 | 0 | 4 | 0 |
| Raft, `od7-read-trace` | 329 | 0 | 4 | 0 |
| Server, базовый профиль | 509 | 0 | 5 | 19 |
| Server, `od7-read-trace` | 616 | 0 | 5 | 19 |
| Raft, `plan027` с `od7-read-trace,test-failpoints,sled-log-store` | 69 | 0 | 0 | 314 |
| M3, текущий набор | 91 | 0 | 0 | 99 |
| M3, архив 027.5a | 91 | 0 | 0 | 99 |
| M3, архив 027.5b1 | 91 | 0 | 0 | 99 |

Архивы загрузили соответственно 10 и 24 строки. `cargo fmt --check`, clippy с `--all-targets` для Raft и Server в обоих профилях и отдельный clippy адаптированного M3 на Windows завершились с кодом 0. В первом полном запуске все три набора M3 приняли пять новых проверок, но один прежний тест подменял индекс конфигурации нулём по адресу второго перехода E, где индекс уже был нулевым. Тест теперь меняет фактический переход K и проверяет, что подмена меняет исходное значение. Вторая полная последовательность завершилась с кодом 0.

### Порчи

`python .tmp/plan027-5b2c/mutations.py` прошёл с кодом 0. Все 22 порчи дали ожидаемое падение теста, контрольные запуски с выключенной порчей прошли. Точные имена тестов и коды выхода находятся в `product-mutations.jsonl`, вывод каждого запуска в `mutation-*.log`.

| Пункт ревью | Новые порчи, обнаруженные тестами |
|---|---|
| 1 | `successor_apply_route_leader`, `successor_epoch_route_leader` возвращают привязку колбэка к лидеру исходной регистрации. |
| 2 | `second_interleaving` сбрасывает признак обычного пути при втором чужом эффекте. |
| 3 | `initial_proposal_generation` подставляет ноль вместо поколения исходного fence. |
| 4 | `pre_install_requires_image` требует установленный образ на пути отказа до установки. |
| 5 | `missing_repeated_readiness` пропускает отсутствие свежих проб. |
| 6 | `initial_authority_change_reason`, `fence_leader_changed`, `fence_ineligible` пропускают подмену поля. `wait_without_reset` продолжает прежнюю паузу после Q, `ignore_wake_overrun` пропускает время пробуждения за границей указанного в трассе отказа. |

После порч совпали SHA-256 всех 18 файлов исходников и фикстуры из `round2-pre-variants.sha256`, четырёх временно изменённых файлов из `mutations-restored.sha256` и двух файлов Windows-адаптера из `m3-restored.sha256`.

### Стоимость обычного PUT

`python .tmp/plan027-5b2c/cost.py` завершился с кодом 0. Прогон сравнил 10 сценариев на `0fa1bbdbb` и итоговом коде в обоих профилях. Все счётчики совпали. В каждом сценарии был один Q, одна установка, одна запись сертификата в коммите и один flush владельца. Зафиксировано 0 вычислений `rendezvous_score` в окне операции. Счётчики Raft и storage охватывают все узлы на стенде.

| Резервы | Закреплённое назначение | Apply / Probe | Чтения журнала | Вычисления сертификата | Захваты Raft, владелец follower / leader | `storage.try_lock` | Flush всего |
|---:|---|---:|---:|---:|---:|---:|---:|
| 0 | Нет | 0 / 0 | 3 | 1 | 35 / 39 | 1 | 1 |
| 1 | Нет | 1 / 0 | 3 | 2 | 39 / 43 | 2 | 2 |
| 1 | Да | 1 / 1 | 4 | 2 | 40 / 44 | 4 | 2 |
| 2 | Нет | 2 / 0 | 3 | 3 | 41 / 45 | 3 | 3 |
| 2 | Да | 2 / 2 | 4 | 3 | 43 / 47 | 6 | 3 |

Полные значения записаны в `cost-comparison.json`. После прогона совпали SHA-256 всех 37 файлов из `cost-restored.sha256`, повторно совпали хэши из `round2-pre-variants.sha256`, `mutations-restored.sha256` и `m3-restored.sha256`.

### Независимая проверка и пропуски

Для независимой проверки на Windows последовательно запустить `python .tmp/plan027-5b2c/checks.py focused matrix m3`, `python .tmp/plan027-5b2c/mutations.py` и `python .tmp/plan027-5b2c/cost.py`. Затем сверить SHA-256 файлов из `.tmp/plan027-5b2c/final-source.sha256`. Для повторного снятия строк можно использовать команду из `round2-capture.log` с серверным тестовым бинарником из текущего целевого прогона.

19 сокетных тестов исключены прежним списком, штатно игнорируемые тесты отмечены в матрице. Linux, живой вывод узла и измерения задержки обычного PUT в этом прогоне не проверялись.

## Раунд 3

Рабочий HEAD `0fa1bbdbb`. Входные SHA-256 исходников и фикстуры совпали с манифестом раунда 2. Снятие строк и проверки выполнялись поверх этих изменений.

### Красный прогон и исправления

Серверные тесты сняли `InitialFenceLeaderDeadline`, `InitialElectionQuorumDeadline`, `InitialReusedPending` и отказ конкурента в `round3-red-capture.log`. В M3 команда `python .tmp/plan027-5b2c/checks.py m3-red` завершилась с кодом 101. Девять тестов упали по причинам из таблицы, два существующих теста с тем же префиксом прошли. Вывод сохранён в `round3-red-m3.log`.

| Пункт ревью | Что воспроизвёл старый M3 | Что проверяет итоговый M3 |
|---|---|---|
| 1. Отказ fence без Q₂ | Отклонил `InitialFenceLeaderDeadline` с `invalid_observed_initial_read`. | Сверяет выпущенный при отказе `initial_fences[].refresh` с Q₁, поколениями, историей, событиями fence и исходным D. Принимает отсутствие Q₂ и пробуждение в D + 450 000 нс. Отклоняет подмены контекста, причины, флага смены лидера и отсутствие свидетельства. |
| 2. Первый Q с G>0 без кворума | Отклонил `InitialElectionQuorumDeadline` с `invalid_installed_authority_history`. | Использует один признак наблюдаемого пути по полю `observed_initial` или привязке `initial_put` выданного Q. Принимает отказ до установки без образа. |
| 3. Первоначальные полномочия | Принял подмены `role`, `source`, `after.eligible` и `put_generation` снятого pending. | Сверяет роль и источник перехода с полномочиями, пригодность логического среза и поколение снятого pending с позицией снятия в истории. В `InitialRound3StableFenceRemoved` принимает логическое отсутствие лидера при сыром ID 1. |
| 4. Пауза после Q | Принял две паузы, приписанные успешно использованному Q в `InitialAbsentLeaderRestored`. | Для каждой паузы с `after_context` требует подтверждённое снятие именно этого Q. Принимает обе паузы в `InitialTwoWaitsDeadline`. |
| 5. Повторный pending | Отклонил обычный `Stored` в `InitialReusedPending` с `missing_continuation_effect`. | Принимает обычный сертификат при `candidate_refusal=reused_pending` с прежним набором проверок ACK и срока. Запрещает наблюдаемый сертификат с поколением и специальные пути успеха. Серверные строки с переавторизацией сохраняют `pending_reuse_refused`. |
| 6. Конкурент занятой партиции | Воспроизвёл `missing_put_path` при искусственном одновременном вызове в одной партиции. | Проверка сохраняет это отклонение и принимает конкурента с известным лидером, который выпустил `owner/partition_busy`. |

В живой clean M3 два писателя закреплены за разными партициями, а POST копирует третью. Это проверяет `preregister` в `imap_m3_clean.rs`. Каждый писатель подключает один `Hc2Client` и вызывает PUT последовательно в `run_writer`. Даже при локальном таймауте следующий PUT остаётся за предыдущим в том же потоке. `serve_connection` завершает серверный dispatch перед обработкой следующего кадра, а параллельный P3 допускает только GET. Поэтому именно отказ одновременному конкуренту занятой партиции без лидера не возникает в расписании живой clean M3. Выпуск этого отказа сохранён. Локальная трасса проверяет границу валидатора, живой запуск остаётся за координатором.

### Точки выхода прямого PUT

Имена `Stable`, `Joint`, `Election` и `Restored` в фикстуре после `InitialRound3` обозначают соответственно G=0 без паузы до Q₁, G=0 с паузой в joint configuration, G=2 после выборов без паузы и G=1 после паузы с восстановлением лидера. В строках без Q₁ поколение относится к последнему срезу регистрации. После снятия Q₁ паузы учитываются отдельно от пауз до него.

| Точка | G=0 и G>0, с паузами и без | Что выпускает сервер | Проверка M3 |
|---|---|---|---|
| До регистрации | Поколение и паузы отсутствуют. Конкуренты с известным лидером и в разрыве лидерства. | `InitialRound3BusyWithLeader` содержит `owner/entered → owner/partition_busy → decision/before_apply`, массив чтений пуст. У `InitialLeaderGapContender` поля `reads=[]`, `path=null`. | `plan027_m3_round3_replays_refusals_before_first_q` |
| Ожидание до Q₁ | `JointBeforeQ` и `RestoredBeforeQ`. Пауза обязательна для этой точки. Дополнительно `InitialAbsentLeaderDeadline` с G=0 без известного лидера. | Регистрация, при наличии переходов её история, `initial_authority_waits[].after_context=null`, `initial_wait_deadline_overrun_ns`, `read_index/deadline_expired`, пустой массив чтений. | `plan027_m3_round3_replays_first_q_exits`, `plan027_m3_round2_waits_before_install_through_elections` и `plan027_m3_round3_waits_require_retired_context` для положительного возобновления |
| Q₁ выдан без кворума | `Quorum` во всех четырёх вариантах. | `entered`, `issued.initial_put` с G, `finished/timeout`, решение по D, паузы только в `Joint` и `Restored`. `replication` отсутствует. | `plan027_m3_round3_first_quorum_deadline`, `plan027_m3_round3_replays_first_q_exits` |
| Q₁ снят до завершения | `PendingRetired` и `PendingWait` во всех четырёх вариантах. | `finished/unavailable` с `retired_authority`, а при сохранённой регистрации также `put_generation`. Событие `read_index/refused` при потере регистрации или `deadline_expired` после паузы. | `plan027_m3_round3_replays_first_q_exits`, `plan027_m3_round3_terminal_pending_generation` |
| Q₁ завершён и снят на fence | `FenceRefresh` во всех четырёх вариантах с немедленным Q₂ после fence. `InitialFenceRevoked` заканчивается отказом следующей попытки до выдачи Q₂. | `finished/completed`, `initial_fences` с отказом, снимком разрешения и пробами, следующий `entered.initial_refresh` при доступности следующей попытки. | `plan027_m3_round3_replays_first_q_exits`, `plan027_m3_round3_replays_prepare_and_fence_refusals` |
| Ожидание после снятия | `PendingWait` и `FenceWait` во всех четырёх вариантах. Пауза после снятия обязательна. `InitialTwoWaitsDeadline` содержит ожидания до и после Q₁. | `after_context` указывает снятый Q₁, при отказе fence сохранён `initial_fences[].refresh`, `woke_remaining_ns` может быть отрицательным. Финальный отказ по D содержит фактический перерасход. | `plan027_m3_round3_replays_first_q_exits`, `plan027_m3_round3_terminal_initial_fence`, `plan027_m3_round3_replays_fence_after_removing_the_leader` |
| Readiness | `Readiness` во всех четырёх вариантах. Успешная readiness есть также в `Prepare` и `Install`. | `readiness/started → checked`, пробы при доступном хранилище, `prepare/promotion_unready` при отсутствии готового среза. | `plan027_m3_round3_replays_first_q_exits`, `plan027_m3_round2_requires_fresh_readiness_for_each_replica` |
| Prepare | `Prepare` во всех четырёх вариантах. `InitialReusedPending` при G=0 без паузы, `ReuseRefused` в остальных вариантах. `Predecessor` и `PredecessorDeadline` во всех четырёх. Отдельно `JointPredecessorUnready` и `InitialThenPredecessorCoverageRefused`. | `prepare/storage_busy`, `prepare/pending_reuse_refused` или обычный сертификат повторного pending с `generation=null`. Для предшественника отдельный `predecessor_read` и `prepare/predecessor_finished` либо `predecessor_failed`. | `plan027_m3_round3_replays_first_q_exits`, `plan027_m3_round3_reused_pending_is_ordinary`, `plan027_m3_round3_reused_pending_cannot_claim_a_watched_certificate`, `plan027_m3_round3_replays_prepare_and_fence_refusals` |
| Установка | `Install` во всех четырёх вариантах. Установку после замены Q также проверяет `FenceRefresh`. | `local_install/pending`, `local_flush/durable`, `replication`, `continuity.fresh_install`, Apply и ACK, предложение и `certificate_cut` с фактическим поколением. | `plan027_m3_round3_replays_first_q_exits`, `plan027_m3_round2_retains_the_original_fence_generation` |

### Фикстура и проверки Windows

Все 68 строк `crates/hydracache-server/tests/fixtures/imap_put_initial_wait_rows.jsonl` совпадают побайтно с JSON после маркера `PLAN027_INITIAL_M3` в `round3-server-focused-trace.log`. Фикстуру снял итоговый код через `PLAN027_CAPTURE_FINAL=1` при запуске `python .tmp/plan027-5b2c/checks.py focused matrix m3`. Хэши и имена строк сохранены в `round3-final-fixture-source.txt`, точные аргументы Cargo и коды выхода в `round3-checks.jsonl`.

| Набор | Прошло | Падения | Игнорировано | Отфильтровано |
|---|---:|---:|---:|---:|
| Целевые серверные тесты, `od7-read-trace` | 36 | 0 | 0 | 607 |
| Raft, базовый профиль | 283 | 0 | 4 | 0 |
| Raft, `od7-read-trace` | 329 | 0 | 4 | 0 |
| Server, базовый профиль | 509 | 0 | 5 | 19 |
| Server, `od7-read-trace` | 619 | 0 | 5 | 19 |
| Raft, `plan027` с `od7-read-trace,test-failpoints,sled-log-store` | 69 | 0 | 0 | 314 |
| M3, текущий набор | 104 | 0 | 0 | 99 |
| M3, архив 027.5a | 104 | 0 | 0 | 99 |
| M3, архив 027.5b1 | 104 | 0 | 0 | 99 |

Первый контрольный запуск исходного `checks.py focused` перезаписал `round2-server-focused-trace.log`. Копия прежнего лога с исходным SHA-256 в рабочей папке не найдена. Девять исходных строк сохранены в `round3-round2-fixture.jsonl`, их файл совпадает по SHA-256 со входным манифестом. Последующие команды используют имена логов раунда 3.

### Порчи и восстановление

`python .tmp/plan027-5b2c/mutations.py` завершился с кодом 0. Все 33 порчи, включая 22 прежние, дали ожидаемое падение одного регрессионного теста. Все 27 контрольных тестов прошли. Точные имена, коды и результаты находятся в `round3-product-mutations.jsonl`, отдельные результаты в `round3-mutation-*.log`.

| Проверка | Новые порчи |
|---|---|
| Отказ fence без Q₂ | `ignore_terminal_fence`, `terminal_fence_context`, `terminal_fence_reason` |
| Признак наблюдаемого первого Q | `issued_marker_ignored` |
| История полномочий и снятие pending | `initial_role`, `initial_source`, `initial_eligible`, `terminal_pending_generation` |
| Связь паузы со снятым Q | `pause_on_unretired_q` |
| Повторный pending | `ordinary_reuse_requires_effect`, `special_reuse_certificate` |

После порч совпали SHA-256 18 файлов исходников и фикстуры, четырёх временно изменённых файлов и двух файлов адаптера Windows. Результат сверки записан в `round3-post-mutations-verification.txt`.

`python .tmp/plan027-5b2c/checks.py lint` в первом запуске прошёл fmt и clippy `--all-targets` для Raft и Server в обоих профилях. Отдельный clippy M3 на Windows завершился с кодом 101 по `nonminimal_bool`. Эквивалентная запись условия через `is_none_or` стала единственной правкой после прогона порч. Обратная подстановка этого условия воспроизводит все 18 хэшей из `round3-pre-mutations.sha256`. После правки повторно прошли все три набора M3 по 104 теста, проверка 33 мест внесения порч, fmt и все пять запусков clippy с `-D warnings`. Итоговые коды выхода в `round3-lint-regression-checks.jsonl`.

### Независимая проверка и пропуски

Сначала tester может сверить `.tmp/plan027-5b2c/final-source.sha256`. Затем из корня рабочей копии выполнить команды последовательно. `focused matrix m3` по умолчанию воспроизводит сохранённую фикстуру. Переменная `PLAN027_CAPTURE_FINAL=1` включает новое снятие строк из вывода `focused` и обновляет фикстуру.

```powershell
python .tmp/plan027-5b2c/checks.py focused matrix m3
python .tmp/plan027-5b2c/mutations.py
python .tmp/plan027-5b2c/checks.py lint
```

Для повторной проверки provenance уже сохранённой фикстуры можно сравнить её JSONL со строками после маркера `PLAN027_INITIAL_M3` в `.tmp/plan027-5b2c/round3-server-focused-trace.log`. Красный прогон имеет отдельные `round3-red-capture.log` и `round3-red-m3.log`. Целевой серверный прогон перед красным M3 запускал `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- --test-threads=1 --nocapture plan027_initial_round3_ plan027_initial_leader_gap_waits_on_the_original_deadline`.

Из Windows-матрицы исключены 19 сокетных тестов по прежнему списку `.tmp/plan027-5b2d-round2/socket-skips.txt`. Linux и живой вывод проверяет координатор. `cost.py` пропущен, поскольку итоговые изменения серверного кода ограничены `od7-read-trace`, а остальные изменения относятся к тестам, валидатору M3 и отчёту.
## Раунд 4

База `0fa1bbdbb`. На входе совпали 22 SHA-256 из манифеста. В `round4-red-m3.log` исходный валидатор отклонил строку выборов до Q₁ и строку отказа преемника, принял удалённый `refresh` и принял подмену источника на `tick`. Результат красного прогона — 4 падения и 4 успешных теста. Дополнительный красный серверный прогон в `round4-red-predecessor.log` подтвердил `prepare/started` при истечении D во время подготовки самого предшественника.

M3 распознаёт доверенную регистрацию по полю `continuity.registration.initial_joint`, которое Raft выставляет при регистрации с разрешением на наблюдаемый первый ReadIndex. В матрице четыре варианта BeforeQ, включая стабильный и выборный без паузы. У них два события чтения, ни одного `issued`, пустые установка и предложение. У выборного варианта G>0. Трасса с `local_install/pending` продолжает требовать свидетельство об установленном образе даже при подмене признака. Современный fence требует `refresh`, а удаление лидера требует источник `["configuration",0,0]`.

### Сверка выходов подготовки и преемника

В таблице `prepare_terminal_pairs` означает тест `plan027_m3_round4_prepare_terminal_pairs`, `first_q_exits` — `plan027_m3_round3_replays_first_q_exits`. Остальные имена указаны целиком. Сверены `prepare`, обе ветви вызова `with_initial_put_install` / `with_value_write_fence`, `prepare_predecessor`, `finish_before_next_write` и повторная подготовка после доказанного эффекта.

| Последнее событие → решение | M3 и проверка |
|---|---|
| `read_index/refused`, `read_index/deadline_expired` → `before_apply` | Принимаются. `first_q_exits`, `plan027_m3_round4_replays_no_pause_before_first_q`. |
| `prepare/gate_refused`, `prepare/storage_busy` → `before_apply` | Принимаются. `prepare_terminal_pairs`, для занятого storage также `first_q_exits`. |
| `authority/refused` → `before_apply` | Принимается со свидетельством отказа fence. `prepare_terminal_pairs`, `plan012_checks_fence_refusal_causes_and_requires_an_observed_authority`, четыре строки `FenceDeadline` в `first_q_exits` при D до вызова prepare. Разрешение на повторный Q продолжает путь через `read_index/started`. |
| `prepare/refreshed_route_refused`, `prepare/predecessor_route_refused`, `prepare/predecessor_uncertified`, `prepare/deadline_expired` → `before_apply` | Принимаются после проверки маршрута, сертификата предшественника или срока в callback. `prepare_terminal_pairs`, для отказа обновлённого маршрута также `plan019_refreshed_route_refusal_requires_two_attempts`. |
| `prepare/roster_refused`, `prepare/route_epoch_refused`, `prepare/placement_missing`, `prepare/owner_refused`, `prepare/journal_unavailable`, `prepare/prior_unverified` → `before_apply` | Принимаются. `prepare_terminal_pairs`. Это тест пар валидатора без отдельного серверного расписания для каждой причины. |
| `prepare/pending_reuse_refused`, `prepare/promotion_unready`, `prepare/prior_read_failed`, `prepare/version_exhausted`, `prepare/clock_refused`, `prepare/record_refused` → `before_apply` | Принимаются. `prepare_terminal_pairs`, для pending и readiness также `first_q_exits`. Чтение текущего значения и отказ часов относятся к операциям вне анонимного PUT M3. |
| `prepare/predecessor_failed` → `before_apply` | Принимается при отказе проверки или установки старого pending, его flush, ReplicaApply и предложения, проверок D во время завершения, ReadIndex и проверки покрытия. `prepare_terminal_pairs`, `first_q_exits`, `plan027_m3_round4_replays_predecessor_prepare_refusal` на D и D+1 нс. Новый диагностический исход также покрывает отказ при появлении другого pending в повторной подготовке. |
| `prepare/started`, `local_install/started` → `before_apply` | Принимаются при нуле `decision_remaining_ns`, завершённом предшественнике с доказательством и отсутствии установки преемника. `plan027_m3_round4_replays_successor_deadline` принимает реальные строки на D и D+1 нс, отклоняет 1 нс остатка, отсутствие доказательства и добавленный образ, предложение или replication. Серверный тест проверяет сохранность двух журналов и единственный эффект предшественника. |
| `local_install/busy` → `before_apply`, `local_install/failed` → `ambiguous`, `local_install/snapshot_capacity` → `refused` | Принимаются. `prepare_terminal_pairs`, для ошибки установки и квоты также `plan012_accepts_only_the_evidence_through_each_explicit_refusal`. |
| `prepare/identity_epoch_refused` → `refused` | Допустимая пара в `prepare_terminal_pairs`. Установка с `conflict`, `identity_capacity`, `identity_retired` и дедупликационный `replayed` зависят от идентификатора операции. `ExpireDue`, условные ответы, ошибки идентичности и их проверки D находятся вне анонимного PUT, для которого включается трасса M3. |
| `prepare/watch_lost` → `ambiguous` | Отклоняется. Это защитная ветвь после успешной установки, если запись наблюдения об образе нарушила инвариант fence. Для наблюдаемого первого Q проверка слота и запись свежего образа идут под одним lock. Для преемника второй proof обычный и условие этого выхода ложно. Достижимую строку M3 для этой ветви аудит не нашёл. |

### Прогоны и независимая проверка

Команды ниже выполнены по очереди из корня проекта. Tester может повторить их с сохранённой фикстурой. Для нового захвата установите `PLAN027_CAPTURE_FINAL=1` перед `focused`. Точные аргументы Cargo и коды в `.tmp/plan027-5b2c/round4-checks.jsonl`, команды красных прогонов в первых строках `round4-red-capture-raw.log`, `round4-red-m3.log` и `round4-red-predecessor.log`.

```powershell
$env:PLAN027_CHECK_ROUND = 'round4'
python .tmp/plan027-5b2c/checks.py focused
python .tmp/plan027-5b2c/checks.py m3
python .tmp/plan027-5b2c/checks.py server-trace
python .tmp/plan027-5b2c/mutations.py --round4
python .tmp/plan027-5b2c/checks.py lint
```

| Проверка | Результат |
|---|---|
| `focused` с захватом | 37 прошли. Все 80 строк фикстуры побайтно совпали с JSON из `round4-server-focused-trace.log`. Список и SHA-256 в `round4-final-fixture-source.txt`. |
| M3, текущий, 027.5a и 027.5b1 | По 111 прошли. Первый прогон архивов падал на слишком узком ожидании кода отказа в новом тесте подмены признака. После исправления теста повторены все три набора. Исходные логи сохранены как `round4-first-m3-*.log`. |
| Server с `od7-read-trace` | 620 прошли, 5 игнорируемых, 19 исключены по прежнему `socket-skips.txt`. |
| Порчи | 26 из 26 дали ожидаемое падение. Это 7 новых и 19 прежних порч валидатора. Все 20 контрольных тестов прошли. Список режимов и тестов в `round4-product-mutations.jsonl`. После восстановления совпали 29 из 29 SHA-256, включая фикстуру и файлы Windows-адаптера. |
| `lint` | fmt и все 5 запусков clippy с `-D warnings` прошли. |

Для проверки содержимого после порч сверить `.tmp/plan027-5b2c/round4-pre-mutations.sha256` и `round4-post-mutations-verification.txt`. Для проверки итогового состояния использовать обновлённый `.tmp/plan027-5b2c/final-source.sha256`. Матрица Raft и набор тестов базового Server оставлены координатору. Проверка M3 на Windows воспроизводит строки фикстур через существующий адаптер. Живой Linux-прогон и исключённые сокетные сценарии за пределами этого раунда.

## Раунд 5

База `0fa1bbdbb`. На входе совпали 27 SHA-256. В `round5-red-m3.log` исходный валидатор отклонил обе строки `backup/failed → deadline/expired` с `invalid_put_path_order` и обе строки отказа fence перед D с `invalid_fence_refusal`. Он принял подмену digest предшественника. Красный прогон дал 3 падения и 1 успешную проверку.

Теперь переход после `backup/failed` требует записи восстановления для последнего Apply и нулевого остатка в наносекундах. Существующая проверка репликации связывает Apply с событием и слотом резерва. При завершении через `deadline/expired` проверка причины fence использует предыдущее событие. Для отказа преемника PLAN-022 до репликации исходная регистрация в `initial_registration` позволяет распознать новую регистрацию. Её `prior` сверяется со всем префиксом из `predecessor_read`. Тест портит digest с обеих сторон и удаляет `prior`. При отказе до новой регистрации в трассе остаётся `prior` исходной регистрации. Использованы существующие поля трассы.

| Последнее событие → решение | Сверка пути после установки |
|---|---|
| `local_install/pending → local_flush/gate_refused` или `local_flush/failed → ambiguous` | Отказ барьера перед flush или ошибка flush. Внешний таймер стартует после локальной проверки. |
| `local_authority/image_unverified` или `local_authority/refused → ambiguous` | Немедленный отказ проверки образа или полномочий. Путь ожидания лидера после `local_authority/refused` может завершиться через `deadline/expired → ambiguous`. Реальная строка `InitialRound5LocalFenceLeaderGap`. |
| `local_authority/accepted`, `backup/started` или `backup/confirmed → deadline/expired → ambiguous` | Проверка D перед Apply, внешний таймер на незавершённом Apply или на барьере после ACK. `backup/transport_missing`, `backup/mismatch` и `backup/gate_refused` завершаются сразу с `ambiguous`. |
| `backup/failed → ambiguous` или `backup/failed → deadline/expired → ambiguous` | Восстановление может отказать сразу или ждать ответа резерва. После смены полномочий продолжение может ждать лидера. При успешном восстановлении следующая попытка пишет `backup/started`, если D ещё не наступил. Строки `InitialRound5BackupLeaderGap` и `InitialRound5BackupRecovered` воспроизводят ожидание лидера и D между успешным восстановлением и повтором Apply. |
| `continuation/permit_refused`, `cut_unchanged`, `read_index_refused`, `snapshot_unavailable`, `route_refused`, `coverage_refused`, `storage_unavailable`, `image_unverified`, `install_failed`, `flush_failed` или `fenced → ambiguous` | Отказы в получении нового среза, перед переустановкой или после неё. При `WaitForLeader` нового события нет. При истечении D во время ожидания, запроса ReadIndex, проверки покрытия или захвата storage путь может завершиться через `deadline/expired`. `cut_changed` и `cut_refused` повторяют попытку, если время осталось. `ready` возвращает управление к резервам и их проверке D. |
| `proposal/subscription_refused`, `storage_unavailable`, `deadline_expired`, `image_unverified`, `refused`, `runtime_unknown` или `gate_refused → ambiguous` | Немедленные отказы при подготовке предложения и после него. Внешний таймер может завершить `proposal/started`, `admitted` или `runtime_unknown` через `deadline/expired`. Отказ полномочий при предложении также может перейти к ожиданию лидера и D. Реальная строка `InitialRound5ProposalFenceLeaderGap`. |
| `certificate/snapshot_unavailable`, `epoch_changed_without_exact`, `progress_closed`, `gate_refused`, `validation_refused` или `deadline_expired → ambiguous` | Прямые отказы при ожидании эффекта. При незавершённом ожидании, включая `term_changed` и `epoch_changed_without_exact` с повторной попыткой, внешний таймер пишет `deadline/expired`. `certificate/observed` завершает обычный успешный ответ при решении до D. |
| `certificate/epoch_changed_exact` или `configuration_changed_exact → ambiguous` | `confirm_after_authority_change` может вернуть отказ при ожидании кандидата, проверке полномочий, Probe, ReadIndex или локального образа. Сервер оставляет событие исходного сертификата или дописывает `deadline/expired` при внешнем таймауте. Подтверждение пишет `confirmed_after_epoch_change`, `confirmed_after_configuration_change` или `confirmed_after_authority_change` и завершает PUT успешно. |

Таблица сверена по коду. Четыре пограничных расписания в ней воспроизведены серверными тестами. Профиль без резервов пропускает цикл ReplicaApply, поэтому может перейти из `local_authority/accepted` или `continuation/ready` сразу в `proposal/started`. Этот профиль находится вне живой трёхузловой M3.

### Прогоны и независимая проверка

Серверные строки для красного прогона сняты командой `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- --test-threads=1 --nocapture plan027_initial_round5_`. Затем выполнены `python .tmp/plan027-5b2c/round5_fixture.py red` и `python .tmp/plan027-5b2c/checks.py m3-red` с `PLAN027_CHECK_ROUND=round5`. Вывод снятия в `round5-red-capture-all.log`.

Итоговые команды ниже выполнены по очереди из корня проекта. Tester может повторить их с сохранённой фикстурой и сверить `final-source.sha256`. Для нового захвата установите `PLAN027_CAPTURE_FINAL=1` перед `focused`, как в этом прогоне.

```powershell
$env:PLAN027_CHECK_ROUND = 'round5'
python .tmp/plan027-5b2c/checks.py focused
python .tmp/plan027-5b2c/checks.py m3
python .tmp/plan027-5b2c/checks.py server-trace
python .tmp/plan027-5b2c/mutations.py --round5
python .tmp/plan027-5b2c/checks.py lint
```

| Проверка | Результат |
|---|---|
| `focused` с захватом | 39 прошли. Все 84 строки фикстуры побайтно совпали с JSON из `round5-server-focused-trace.log`. SHA-256 и список строк в `round5-final-fixture-source.txt`. |
| M3 на текущем наборе, 027.5a и 027.5b1 | По 115 прошли. В двух архивных прогонах загружены соответственно 10 и 24 строки. |
| `server-trace` | 622 прошли, 5 игнорируемых, 19 сокетных исключены по прежнему `.tmp/plan027-5b2d-round2/socket-skips.txt`. |
| Порчи валидатора | 28 из 28 дали ожидаемое падение. Это 3 новые и 25 прежних порч. Прошёл 21 контрольный тест. После восстановления совпали 30 из 30 SHA-256, включая фикстуру и два файла Windows-адаптера. |
| `lint` | `fmt --check` и все 5 запусков clippy с `-D warnings` прошли. |

Аргументы Cargo и коды в `round5-checks.jsonl`, результаты порч в `round5-product-mutations.jsonl`, сверка восстановления в `round5-post-mutations-verification.txt`. Логи находятся в `.tmp/plan027-5b2c/`. M3 выполнена как воспроизведение на Windows. Живой Linux-прогон и отдельная матрица базового профиля за пределами этого раунда.
