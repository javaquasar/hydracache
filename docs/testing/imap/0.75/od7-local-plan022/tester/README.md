# Независимая проверка PLAN-022, этапы A–C

Проверена рабочая версия поверх `0995aee436ab3796b7fe7c07be7941e04bde7e8c`. Все 15 путей из [манифеста Claude](../claude-3/code.sha256) совпали по SHA-256 [до](source-before.csv) и [после](source-after.csv) работы. Принятая в решении №2 база — `148f0eb57`. Красные прогоны и замеры цены разработчика относятся к `42f09e94a`. Хеши `Cargo.lock`, `imap_value_plane.rs`, `imap_value_delta.rs` и `imap_value_repair_owner.rs` красного прогона совпадают с обеими ревизиями с учётом окончания строк. Между ревизиями семь файлов Rust изменены, в том числе `hc2.rs`, `hc2_bulk.rs` и `backend.rs`. Поэтому совпадение проверенных входов подтверждает ценность узких воспроизведений, а обязательная база остаётся неподтверждённой. Воспроизведение расхождения — `git diff --stat 148f0eb57 42f09e94a -- crates Cargo.toml Cargo.lock .cargo`. [Сверка входов](evidence-inputs.log).

## Критерии приёмки

| Критерий | Статус | Ожидание и результат |
|---|---|---|
| K1 · A | FAIL | Требуются оба окна на `148f0eb57`. В каждом из двух журналов на `42f09e94a` все четыре варианта дошли до отказа B на той же партиции, с пустым и непустым R₀. Сверено с точкой проверки в [красном патче](../developer/red-tests.patch). |
| K2 · A | НЕ ПРОВЕРЕНО | ACK, повторный flush и обход через условие подтверждены историческими журналами на `42f09e94a`; два отрицательных контроля прошли в каждом профиле. Доказательства на требуемом `148f0eb57` отсутствуют. |
| K3 · B | PASS | После восстановления транспорта B получила собственный `Stored` в E с Q, следующей за P, во всех четырёх вариантах отмены. Клиентский повтор A отсутствует в расписании. |
| K4 · B | PASS | Сохранённая M повторно сбрасывается, тот же образ отправляется резервам. 0–2 резерва, по шесть видов порчи ACK на каждом из двух слотов. Несовпадение блокирует новое P. Отстающий резерв блокирует Q даже после локального применения P. |
| K5 · B | PASS | После P получен новый контекст ReadIndex при исходном D, решения IfAbsent и CAS приняты над P, P и Q имеют свои события. Отзыв авторизации обновлённого прямого маршрута блокирует B. Точки term и поколения между P и Q покрыты отдельно. |
| K6 · B | PASS | Подтверждены конфликт ID, точный повтор отрицательного решения после переоткрытия, retirement в журнале, Legacy, TTL, удаление и позиции настоящего HC/2 Batch с родительским ID и без него. Все 12 комбинаций flush, образа и потери ACK дали отказ B до установки. |
| K7 · C | НЕ ПРОВЕРЕНО | Единственный переход P, смена порядка и поздняя доставка после Q и рестарта, матрица переоткрытия и исключение второго писателя подтверждены. Отдельное расписание отмены **завершения** на ожидании storage до предложения с последующим успешным новым писателем не найдено. Окно отмены исходной A в этой очереди проверено отдельно. |
| K8 · C | НЕ ПРОВЕРЕНО | Все три порядка захвата, переоткрытие, оба отказа на исторической базе и оба успешных исправления подтверждены. В финале ровно 128 строк или 4 194 304 байта, Q отклоняется атомарно, P сохранён. Совмещённое расписание передачи, замены резерва и повторной смены эпохи отсутствует. [Перенос в PLAN-024 в отчёте developer-2](../developer-2/README.md). |
| K9 · D | PASS в проверенной выборке | `plan020_` и `plan020_put` прошли в двух профилях. Прямой и пересланный маршруты с владельцем-leader и follower не восстанавливают отозванное наблюдение. Матрица D проверена в A–C. |
| K10 · D | PASS для счётчиков, НЕ ПРОВЕРЕНО целиком | Дополнительные RPC, ReadIndex, обращения к журналу, установки, flush и сертификаты в восьми сценариях относительно `42f09e94a` отсутствуют. Освобождение writer/storage и разрешений подтверждено в указанных сценариях отмены. Полный критерий D и сравнение с `148f0eb57` за пределами доказанного. |
| K11 · D | НЕ ПРОВЕРЕНО | 12 сохранённых подмен пойманы. Два контекста наблюдаются в тесте; диагностика B3 и весь список §9.3 остаются открыты. |
| K12 · D | НЕ ПРОВЕРЕНО | Бюджеты дельты проверены в C. Полная проверка форматов, ADR-0024 и резерва 64 МиБ, M3 и внешний замер остаются открыты. |

## Независимые запуски

Cargo и Rust 1.94.0, Windows, обычная папка `target`, последовательные сборки, `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_BUILD_JOBS=4`. Во время прогонов свободное место на C держалось выше 15 ГиБ. Перед стартом ожидались 58 обычных и 59 trace-тестов PLAN-022, ненулевое число в каждой регрессии и ноль падений. Для регрессий выбраны оба профиля. Дополнительная выборка проверила прежний маршрут, начальный ReadIndex и §9.2.

| Выборка | Обычная | `od7-read-trace` |
|---|---:|---:|
| `plan022_` | 58 / 58 / 58 | 59 / 59 / 59 |
| `plan019_` | 10 | 11 |
| `plan020_` | 33 | 33 |
| `plan005_` | 6 | 6 |
| `live_delta_receipt` | 1 | 1 |
| `imap_value_journal::tests::` | 7 | 7 |
| `hydracache-cluster-raft --test plan020_put` | 2 | 2 |
| Начальный ReadIndex, маршруты и старые тесты §9.2 | 21 | 27 |

20 подтверждённых команд, 518 успешных исполнений, 138 уникальных полных имён тестов, 0 падений и 0 `ignored`. Только trace содержит `plan022_old_pending_image_completes_before_the_new_put`. Для обоих проходов журнала первый сбор вывода сорвался из-за двоеточий в имени файла Windows. Повтор с безопасным именем дал по семь подтверждённых тестов. Две попытки без результата исключены из подсчёта. Вложенные процессы теста аварийного переоткрытия также исключены из счётчика тестов. [Команды и exit](exits.log) · [Независимая сверка числа и состава](test-counts.log).

Из корня репозитория основной прогон воспроизводится командой `cargo +1.94.0 test --locked -p hydracache-server --lib -- plan022_ --nocapture --test-threads=1`. Для trace добавить `--features od7-read-trace` перед разделителем. Для каждой регрессии сервера заменить `plan022_` фильтром из таблицы. Команда Raft — `cargo +1.94.0 test --locked -p hydracache-cluster-raft --test plan020_put -- --nocapture --test-threads=1`.

Пять сценариев mTLS пропущены локально по поручению. В сохранённых Linux-журналах Claude все пять имён имеют `ok` в обоих профилях. Пять `ignored` в каждом полном Linux-прогоне относятся к диагностике стоимости и метаданных. [Обычный Linux](../claude-3/lin-server.log) · [Trace Linux](../claude-3/lin-server-trace.log).

## Красные журналы

| Случаи и место проверки | Фактическое падение |
|---|---|
| §5.1, четыре `plan022_cancelled_anonymous_put_does_not_block_other_key_*`, строка 256 | B отвечает `before_apply()`, ожидался `Stored` v2 или v3. До сравнения уже прошли проверки ключей, назначения, M, ресурсов и отсутствия P. Журналы показывают p=167, E=3, оба окна и оба R₀. |
| §5.2, `plan022_lost_or_mismatched_ack_unblocks_after_recovery`, строка 438 | Для `Undelivered`, `Lost` и `Mismatch` записан отказ восстановленной B. Первое целевое падение разворачивает ответ B для `Undelivered`; остальные два ответа записаны до него. |
| §5.2, `plan022_failed_flush_requires_fresh_durability`, строка 471 | После двух инъекций на восстановленном транспорте B возвращает `before_apply()` вместо успеха; `unwrap` относится к ответу B. |
| §5.2, `plan022_identical_anonymous_condition_has_one_winner` и `plan022_negative_condition_observes_completed_predecessor`, строки 317 и 349 | У B получено `stored=true` вместо `false`; CAS видит `None` и версию 0 вместо `CasApplied` v2. |
| §7.2, `plan022_late_capture_accepts_q_after_delayed_follower_proposal` и `plan022_late_capture_repair_seals_p_without_q`, строки 142 и 162 | После установки снимка R₀ и доставки настоящего follower `MsgPropose(P)` с индексом применения 6 вызов Q возвращает `ambiguous()`; отдельный ремонт без Q возвращает `delta cursor is outside the captured chain`. |
| Исправления developer-2, строки 83 и 77 | Два нарушения D в ответе B и шесть ошибочных Legacy-ответов вместо `Conflict`. |
| Исправления developer-3, строка 257 | Legacy PUT и delete возвращают старый успех при D вместо `before_apply()`. |

Каждый первоначальный красный профиль дал 2/10/0, developer-2 дал 2/8/0, developer-3 дал 0/2/0. Всего 30 проверенных целевых падений и шесть успешных исторических контролей; все четыре команды с exit 101. Падения относятся к клиентским ответам или цепочке дельты. Промежуточные компиляции и настройка приспособлений в этот счёт не входят. Для исторического повторения использовать [красный патч](../developer/red-tests.patch) с фильтром `plan022_` и отдельно фиксировать точную базу. [Обычный красный](../developer/red-default-02.log) · [Trace красный](../developer/red-trace.log) · [Developer-2](../developer-2/03-red.log) · [Developer-3](../developer-3/01-red.log).

## Чувствительность

Все 12 сохранённых одиночных подмен запустили по одному целевому тесту, дали 0/1/0 и exit 101. В восьми журналах первой серии падение на явном сравнении, в двух — на `unwrap` целевого результата Q или `LiveRepair::finish`. В двух дополнительных журналах сработали утверждения о сохранённых байтах и истории отправки соответственно. Новые подмены локально не выполнялись.

| Подмена и целевой тест | Нарушение |
|---|---|
| [flush](../developer/sensitivity-flush.log) · `plan022_failed_flush_requires_fresh_durability` | `ambiguous()` вместо `before_apply()`. |
| [Поля ACK](../developer/sensitivity-ack-fields.log) · `plan022_completion_requires_every_exact_ack` | Ложный `Stored` вместо отказа. |
| [Один ACK](../developer/sensitivity-one-ack.log) · тот же тест ACK | Три Apply вместо четырёх. |
| [Условие](../developer/sensitivity-condition.log) · `plan022_identical_anonymous_condition_has_one_winner` | Второй IfAbsent получил `stored=true`. |
| [Авторизация](../developer/sensitivity-renewed-authorization.log) · `plan022_refreshed_route_is_rechecked_after_predecessor` | `Stored` после отзыва. |
| [Срок](../developer/sensitivity-deadline.log) · `plan022_original_deadline_covers_both_writes` | Второе доказательство продлило ожидание на 5 мс. |
| [Захват M](../developer/sensitivity-release-repair-with-gap.log) · `plan022_late_capture_repair_seals_p_without_q` | `finish` дошёл до разрыва. |
| [Пропуск P в batch](../developer/sensitivity-atomic-backfill.log) · `plan022_reopened_old_capture_recovers_certified_pending` | Ответ Q после переоткрытия — `ambiguous()`. |
| [outcome_only](../developer/sensitivity-decision-only.log) · `plan022_negative_id_decision_survives_materialization` | GET потерял `first`. |
| [Лишний Probe](../developer/sensitivity-ordinary-probe.log) · `plan022_ordinary_write_has_zero_extra_rpcs` | Один Probe вместо нуля. |
| [Двойной учёт](../developer-2/10-double-capture-bytes.log) · `plan022_capture_before_and_after_install_has_one_delta` | 1076 вместо 538 байт при одной физической дельте. |
| [Отправка до сертификации](../developer-2/11-send-uncertified-delta.log) · `plan022_repair_does_not_send_uncertified_m` | История отправки содержит `Delta(M)` до P. |

К §9.3 не найдены отдельные журналы подмен `Busy`/вытеснения M по сроку, пересчёта TTL, переиспользования первого ReadIndex для B, пропуска E/поколения/порядка резервов, повторного наблюдения или переноса guard, смены `>= D` на `> D`, подмены доказательства B доказательством A в трассе. Это пробелы чувствительности по вариантам, независимо от положительных функциональных тестов. [Извлечение точек падения и итогов](log-audit.log).

## Цена обычной записи

Извлечены строки `ordinary backup_count=` из двух сырых базовых журналов, двух итогов developer, двух итогов developer-2 и шести собственных журналов. В каждом сопоставлении совпали все восемь строк соответствующего профиля. Во всех строках ReadIndex=1, proposals=1, installs=1, owner_flushes=1. Чтения относятся к API журнала владельца, сертификаты учитывают владельца и резервы.

| Состояние | Резервы | Apply | Probe | Чтения | Сертификаты обычная / trace |
|---|---|---|---|---:|---|
| Пустой журнал | 0 / 1 / 2 | 0 / 1 / 2 | 0 | 3 | 2 / 3 / 4 · 5 / 6 / 7 |
| Подтверждённый pending | 0 / 1 / 2 | 0 / 1 / 2 | 0 | 3 | 5 / 7 / 9 · 8 / 10 / 12 |
| Закреплённое назначение | 1 / 2 | 1 / 2 | 1 / 2 | 4 | 8 / 11 · 11 / 14 |

На синтетическом пути после брошенной M с 0–2 резервами во всех шести прогонах прошло 10 мс виртуального времени, Apply 0/2/4, Probe 0/1/2. Настенное время 2,28–7,51 мс на этом стенде. Сравнение аллокаций и достаточность двух секунд в рабочем окружении не проверялись. [Базовая обычная](../developer/baseline-cost-default.log) · [Базовая trace](../developer/baseline-cost-trace.log) · [Сопоставление](log-audit.log) · [Настенные замеры](test-counts.log).

## Покрытие расписаний

В таблице приведены имена функций или суффиксы тестов PLAN-022. Полные имена и исполненные ветви есть в журналах [обычной сборки](plan022-default-1.log) и [с трассировкой](plan022-trace-1.log).

| Пункт плана | Тесты и фактическое покрытие |
|---|---|
| §5.1 · отмена на ACK, R₀ пустой / непустой | `plan022_cancelled_anonymous_put_does_not_block_other_key_ack` и `_ack_seeded`. |
| §5.1 · отмена перед предложением в очереди storage, R₀ пустой / непустой | `plan022_cancelled_anonymous_put_does_not_block_other_key_proposal_storage` и `_proposal_storage_seeded`. |
| §5.2 · потеря/порча ACK, flush, одинаковое условие, CAS над P | `plan022_lost_or_mismatched_ack_unblocks_after_recovery`, `plan022_failed_flush_requires_fresh_durability`, `plan022_identical_anonymous_condition_has_one_winner`, `plan022_negative_condition_observes_completed_predecessor`. |
| §5.2 · другая партиция, точный безусловный повтор, защищённый ID отрицательного решения | `plan022_other_partition_and_identical_put_are_controls`, `plan022_identified_negative_pending_requires_its_identity`. |
| §6.1–6.2 · точный M и Legacy | `plan022_legacy_pending_keeps_wire_version`; `plan022_legacy_unconditional_replays`; по одному Legacy-тесту для CAS с M и без M, IfAbsent, IfPresent, RemoveIf и CompareInvalidate. Поздний Legacy replay на PUT и delete проверяют два `plan022_legacy_*_replay_after_predecessor_deadline`. |
| §6.3 · 0–2 резерва, все поля ACK, повторный flush | `plan022_completion_requires_every_exact_ack`, `plan022_failed_flush_requires_fresh_durability`, `plan022_deadline_on_predecessor_flush`. |
| §6.4 · покрытие P, второй ReadIndex, раздельные эффекты A и B | `plan022_successor_waits_for_every_backup_to_apply_p`, `plan022_original_deadline_covers_both_writes`, `plan022_refreshed_route_is_rechecked_after_predecessor`, `plan022_negative_id_decision_survives_materialization`. |
| §6.4 · TTL, Persist, Extend, Some(0), удаление и билеты | `plan022_ttl_delete_and_expiry_keep_original_decision`. Retirement и ограниченные ID-слоты подтверждены тестами `m2_retirement_requires_the_new_certificate_and_matches_materialization`, `m2_marker_bound_is_terminal_for_opaque_ids_and_scoped_markers_can_be_reclaimed`. |
| §6.4, решение №4 · клиентская классификация | `plan022_surfaces_refuse_b_when_predecessor_cannot_finish`; `plan022_point_wire_refuses_when_p_proposal_is_refused`, `plan022_batch_wire_positions_after_real_proposal_refusal`; три `plan022_wire_refuses_*`. В сети пакета диспетчеризируется реальный BatchRequest, транспорт в приспособлении. Успехи и частичная ошибка в исходных позициях дополнительно проверены `plan022_batch_keeps_item_identity_and_order`. |
| §7.1 · два MsgPropose, один индекс эффекта, второй пакет до/после Q и после рестарта | `plan022_late_proposals_have_one_effect`, `plan022_both_sent_proposals_change_prefix_at_one_index`. Оба порядка дали физические P на 6/7 или 6/8, эффект P на 6, Q на 8 или 7. |
| §7.1 · поздний ACK/Apply и отстающий резерв | `plan022_late_ack_cannot_authorize_successor` проверяет отстающий R₀ при уже сохранённой Q и отклонение позднего Apply по актуальному срезу. `plan022_completion_requires_every_exact_ack` отдельно проверяет поколение ACK, `plan022_generation_after_ack_and_epoch_after_send_fence_p` — смену поколения после ACK. Допустимая точная повторная установка на R₀ покрыта обычным завершением M. Отдельный поздний пакет только при применённом P без Q и при смене поколения получателя не выделен. |
| §7.1 · рестарт, отмена и два писателя | `plan022_reopen_preserves_pending_and_certified_history`, `plan022_restart_each_copy_at_durable_boundaries`, `plan022_two_writers_finish_one_predecessor`, `plan022_cancelled_helper_can_resume` после предложения и на втором ReadIndex, `plan022_cancel_during_predecessor_flush`, `plan022_deadline_on_predecessor_ack`, `plan022_deadline_and_cancellation_during_coverage`. Конфликт хранения после ACK покрыт отказом `ProposalStorage` в `plan022_surfaces_refuse_b_when_predecessor_cannot_finish`; внутренний путь использует `try_lock`. Отдельного теста продолжения следующим писателем после этого отказа нет. |
| §7.2.1–2 · захват до установки M и после отмены | `plan022_capture_before_and_after_install_has_one_delta`. `plan022_repair_does_not_send_uncertified_m` проверяет Seal(R₀) без дельт. |
| §7.2.3 · настоящий задержанный P, Q и finish без Q, старый захват | `plan022_late_capture_accepts_q_after_delayed_follower_proposal`, `plan022_late_capture_repair_seals_p_without_q`, `plan022_reopened_old_capture_recovers_certified_pending`, `plan022_capture_budget_admits_p_only_and_discards_partial_batch`. Проверены порядок дельт, Seal и digest образа. |
| §7.3 · эпоха до/после P, term/лидер, поколение | `plan022_epoch_or_generation_change_fences_completion`, `plan022_generation_after_ack_and_epoch_after_send_fence_p`, `plan022_refreshed_route_is_rechecked_after_predecessor`. Конфигурационные ограничения исходного ReadIndex также проходят в `initial_put_read_index_tests::leader_and_voter_changes_do_not_authorize_another_read_index`. Отдельная смена состава голосующих посреди завершения M не выделена. |
| §7.3 · передача до/после P, старый владелец, смены | `plan022_handoff_never_loses_certified_predecessor` покрывает передачу и запоздалый оригинальный пакет. Серия с заменой резерва и ещё одной сменой эпохи и запуск пары старого и нового бинарников перенесены в PLAN-024. |
| §8.1 · прямой / пересланный, leader / follower | `plan022_completion_cannot_rearm_put_watch`; регрессии `plan020_final_deadline_and_cancellation`, `plan020_exclusions_and_ordinary_cost`, `plan020_forwarded_reply_preserves_ingress_deadline`, `plan020_refresh_then_confirmation`. |
| §8.2 · D−1, D, D+1 | `plan022_deadline_on_predecessor_flush`, `plan022_deadline_on_predecessor_ack`, `plan022_deadline_waiting_for_p_to_apply`, `plan022_deadline_and_cancellation_during_coverage`, `plan022_original_deadline_covers_both_writes`, `plan022_red_successor_deadline_after_read`, `plan022_red_successor_deadline_after_certificate` и два Legacy replay. |
| §8.2 · обычная цена | `plan022_ordinary_write_has_zero_extra_rpcs`. Синтетическая запись после M замерена в `plan022_completion_requires_every_exact_ack`. |
| §8.3 · M3 и производственная трасса | НЕ ПРОВЕРЕНО. Тестовые контексты сохранены. Диагностический валидатор и сценарий M3 относятся к последующим проверкам по решениям Claude. |
| §9.2 · старый отказ и новый успех | `plan009_old_pending_image_never_counts_as_a_fresh_effect` и `plan022_old_pending_image_completes_before_the_new_put` прошли в trace. Три `plan007_identical_put_*` и `plan008_reused_pending_image_never_gets_a_reply_witness` тоже исполнились там. [Расширенная выборка](regression-trace-route-and-original.log). |

По трём отчётам разработчика подтверждены выводы о местах красных падений, 12 подменах, равенстве счётчиков и зелёных тестах исправлений, включая Legacy Replay при D и матрицу клиентских ошибок. Манифесты developer-2 и developer-3 совпали по 21 и 12 записям. У первого developer совпали 78 записей, включая проверенные журналы и патчи. Семь исторических записей исходников отличаются от нынешних файлов после исправлений. [Хеши входов](evidence-inputs.log).

Для повторной приёмки нужны свидетельства красного сценария на базе `148f0eb57` и решение координатора по оставшемуся покрытию K7–K8. Зелёная проверка текущей реализации завершена.

ВЕРНУТЬ
