# Покрытие обязательных регрессий IMap 0.75

<a id="minimum-named-regression-cases"></a>

Сверены 47 обязательств из [общего плана](../../../plans/V0_75_EXTENDED_IMAP_SURFACE_PLAN.md#L2621). [Исходный аудит](od7-read-refusal-analysis.md#release-review-evidence) на базе 1dd3aeed5 связал 54 локально пройденные функции с 41 строкой. [V4.7b](od7-read-refusal-analysis.md#repair-evidence) добавил два прямых теста в уже представленных строках. Здесь сохранена история исполнения по разным версиям, без зачёта на едином кандидате.

Действующий [test-registry.json](test-registry.json) имеет статус `provisional`. Его префиксы привязывают ID из контрактных файлов к путям и сигнатурам. [Проверка реестра](../../../../crates/xtask/src/imap_contract.rs#L873) проверяет эти привязки и наличие сигнатур. Из 47 имён плана четыре найдены дословно среди функций проверок Rust и Java. Две новые функции ещё не зарегистрированы. Из прежних функций реестр указывает `isolated_old_owner_cannot_serve_reads` через префикс `imap075::isolated_owner::read_barrier`. Для `bounded_authority_model_explores_without_invariant_failure` отдельной записи нет. Ни один ID плана дословно не начинается с префикса реестра. Указанные в таблицах префиксы относятся к смежным контрактным проверкам.

**Покрыт** означает, что исходник содержит прямые утверждения на нужном уровне. **Частично** означает, что проверена лишь часть условия либо уровень фикстуры ниже требуемого. **Пробел** означает, что проверка определяющего действия не найдена. Уровни — модель с управляемым состоянием, компонент с рабочим кодом в одном процессе, процессная проверка с дочерним процессом теста или серверными процессами. Для краткости ссылки ведут к началу функций, где видны настройки и утверждения. Столбец «Локально» показывает число ссылок на выполненные тесты из числа ссылок в строке. Знаменатель может включать проверку конфигурации, код допуска и процессные сценарии.

### Локальный бэкенд, ключи и маршрутизация

| Точный ID из плана | Покрытие и фактическая проверка | Граница покрытия | Локально |
| --- | --- | --- | ---: |
| `local_backend_preserves_v074_protocol_outcomes` | Частично. Компонент. [boxed_production_backend_passes_the_unchanged_conformance_contract][d1] прогоняет общий контракт через production dispatcher. [Характеризация диспетчера][d1-characterization] проверяет пустые байты и границы tenant/namespace, TTL и отклонение будущей версии. | Нет попарной сверки ответов и wire bytes поставленной 0.74 и текущей сборки на одном наборе запросов. | 2/2 |
| `member_hc2_cannot_construct_node_local_backend` | Покрыт. Компонент. [member_hc2_has_no_node_local_fallback][member-backend] требует `InvalidDistributedHc2` для member с включённым HC/2 и отсутствующим distributed профилем. Далее проверяются корректный профиль и ошибки неподходящих профилей. | Проверка конфигурации и отказа до сборки графа бэкенда. | 1/1 |
| `canonical_key_hash_matches_rust_java_vectors` | Покрыт. Компонентные golden-тесты [Rust][partition-rust] и [Java][partition-java] сверяют общую фикстуру FNV и unsigned partition, в том числе бинарные ключи и отличающиеся границы полей. | Речь о зафиксированных reference-векторах. Префиксы `HC-IMAP-075-KEY-RUST-` и `HC-IMAP-075-KEY-JAVA-` реестра указывают на отдельные тесты кодека, функции сверки partition расположены рядом. | 2/2 |
| `topology_epoch_never_regresses` | Частично. Компонент. [placement_retains_epoch_and_generation_across_owner_restart][topology] проверяет рост epoch при смене generation и неизменность старого снимка. [old_term_traffic_after_handoff_cannot_regress_committed_metadata][old-term] проверяет старый Raft-трафик после смены лидера. | Нет проверки подстановки запоздалого discovery/control снимка после установки новой authority в клиентском маршруте. | 2/2 |
| `non_owner_proxies_exactly_once_to_owner` | Частично. [non_owner_proxies_once_and_ack_requires_equal_backup_state][proxy-model] проверяет хоп и реплику в модели. [actual_service_routes_proxy_and_replicates_owner_decisions_once][proxy-component] проверяет решение владельца в loopback-компоненте. [distributed_hc2_routes_public_requests_and_recovers_after_owner_kill][kill] проходит через публичные HC/2 endpoints и сверяет версии сертифицированных копий. | По исходникам не найдено параметризованной проверки точного числа хопов и применений для каждого endpoint. Компонент связан с `imap075::service_cluster::`. | 2/3 |
| `stale_owner_rejects_before_store_mutation` | Покрыт. Компонент сервера. [forwarded_hc2_write_requires_exact_epoch_generation_principal_and_partition][forwarded] подаёт старый epoch и неверный target, проверяет 0 owner applies до корректного запроса и его версию 1 после допуска. [W10e][w10e] дополнительно проверяет неизменность числа применений у изолированного прежнего владельца. | Компонент вызывает приём forwarded-команды напрямую. Процессный сценарий W10e включает отдельный режим запуска. | 1/2 |
| `second_proxy_hop_fails_as_topology_loop` | Частично. Модель. [proxy_loops_and_unbounded_shapes_fail_closed][second-hop] подаёт запрос не-владельцу с уже использованным хопом и требует `ProxyHopLimit { limit: 1, actual: 1 }`. | Нет отдельного серверного теста, который подаёт уже переадресованный запрос на устаревший маршрут и проверяет отказ до повторной пересылки. | 1/1 |

### Применение, восстановление и подтверждение реплики

| Точный ID из плана | Покрытие и фактическая проверка | Граница покрытия | Локально |
| --- | --- | --- | ---: |
| `record_watermark_and_dedup_apply_atomically` | Частично. [installed_owner_batch_survives_crash_only_as_pending_until_certified][crash-batch] завершает дочерний тестовый процесс после install, с flush и без него, затем сверяет старое значение, pending и новое сертифицированное значение. [cancelled_post_ack_put_reopens_pending_on_both_disks_and_replays_once][reopen-dedup] переоткрывает журналы обеих ролей, сверяет точный префикс и 0 повторных применений после replay. | Тест аварийного выхода использует `identity: None`. Нужен единый crash-сценарий с проверкой записи, watermark и durable dedup-исхода. | 2/2 |
| `partition_version_recovers_past_tombstone_high_water` | Покрыт. [Два перезапуска][high-water] восстанавливают оба журнала. После удаления версии 2 старый PUT не воскрешает ключ, новая запись получает 3. Повтор удаления не меняет 3. | Один процесс и один голосующий Raft. Смежные проверки [владельца][live-write] и [устаревшей записи][store-tombstone]. | 2/3 |
| `same_version_different_checksum_is_corruption` | Частично. Компонент журнала. [historical_record_is_checked_after_next_apply][history-checksum] повреждает checksum существующей строки и требует ошибку чтения. [root_mismatch_blocks_install_even_when_chunk_checksum_passes][snapshot-root] проверяет несоответствие полного снимка. | Проверить приём второй валидно закодированной записи с той же версией и отличающимся содержимым, явную ошибку corruption и неизменность состояния. | 2/2 |
| `response_waits_for_required_backup_ack` | Покрыт. Компонент сервера. [blocked_replica_holds_response_and_cancel_releases_the_owner_lane][blocked-ack] держит transport перед apply и проверяет незавершённый запрос и префикс 0. [live_write_requires_backup_and_recovery_never_reads_uncertified_value][live-write] в трёх процессах проверяет отказ SET при сбое доставки на backup и сохранение последнего certified prefix. | Модельное покрытие переходов есть в `imap075::mutation::`. Таймауты процесса зависят от режима E2E. | 1/2 |
| `transport_receipt_is_not_replica_apply_ack` | Частично. [bad_replica_ack_cannot_certify_a_flushed_record][bad-ack] подменяет подтверждение transport-компонента и проверяет отказ сертификации. [forged_replica_or_ack_never_becomes_a_proved_client_success][forged-ack] отдельно проверяет ошибочные сообщения и отсутствие `backup_proved`. | Нет прямой проверки payload/transport receipt без replica apply с явным наблюдением обеих стадий. Смежный префикс `imap075::member_envelope::`. | 2/2 |
| `duplicate_ack_does_not_satisfy_two_replicas` | Покрыт. Компонент ACK tracker. [duplicate_wrong_generation_and_false_claims_fail_loud][duplicate-ack] после первого ACK отклоняет дубликат и старую generation, а `finish` возвращает `NotSatisfied`. [Положительный контроль][unique-ack] требует две различные пары node/generation. | Tracker реализован в testkit. | 2/2 |
| `ack_tracker_releases_after_timeout_cancel_and_success` | Покрыт. Компонент ACK tracker. [timeout_cancel_and_success_release_all_ownership][ack-cleanup] сверяет нулевое число записей и retained bytes после timeout и cancel. [Успешный finish][unique-ack] сверяет те же инварианты. | Покрываются три терминальных пути двумя тестами одного tracker. | 2/2 |
| `owner_visibility_does_not_invent_backup_acknowledgement` | Покрыт. Компонент сервера. [p2_split_reader_between_durable_ack_and_proposal][split-reader] наблюдает записанные копии и префикс 0, задерживает публикацию, проверяет незавершённый PUT и отсутствие значения в GET. После публикации PUT подтверждается и GET читает значение. [Повтор после переоткрытия][reopen-dedup] подтверждает, что повторный ACK backup сам не меняет префикс. | Состояния разделены контролируемыми барьерами и проверяются на локальных сессиях, без кластера отдельных демонов. | 2/2 |

### Failover и TTL

| Точный ID из плана | Покрытие и фактическая проверка | Граница покрытия | Локально |
| --- | --- | --- | ---: |
| `same_identity_after_response_loss_returns_original_outcome` | Покрыт. [W10e][w10e] оставляет ответ HC/1 непрочитанным, дожидается подтверждённой версии 2, затем получает от нового владельца `CasApplied { new_version: 2 }` по той же identity. [od7_lane_plain_recovery][plain-recovery] теряет ответ публичного HC/2, перезапускает три демона и сверяет подтверждённый образ, успешные повторы и неизменный Raft журнал. [Модель][model-replay] дополнительно проверяет отсутствие дублирующих событий. | Два разных процессных сценария. Для HC/2 plain recovery нужен opt-in с отдельным каталогом. | 1/3 |
| `different_digest_under_same_identity_is_terminal` | Покрыт. [W10e][w10e] после promotion подаёт изменённую CAS-команду с identity сертифицированной версии и проверяет `Conflict`. [После рестарта HC/2][plain-recovery] изменённые байты дают `Conflict` и `RetryAdvice::Never`. [Компонент сервера][reopen-dedup] проверяет конфликт и для незавершённого решения после reopen. | Смежная проверка компонента реестра `imap075::invocation_receipt::`. | 1/3 |
| `acknowledged_write_survives_owner_kill` | Покрыт. [distributed_hc2_routes_public_requests_and_recovers_after_owner_kill][kill] подтверждает PUT и выигравший CAS, убивает PID владельца, читает победившие байты, сверяет прежний и продвинутый сертифицированные образы и повторяет CAS. | Один заданный сценарий трёх HC/2 процессов с sync backup. | 0/1 |
| `isolated_old_owner_cannot_acknowledge` | Покрыт. [W10e][w10e] изолирует работающий процесс владельца, требует отказ его записи и неизменность счётчика owner applies. [Одноимённый с read-кейсом тест модели][isolated-model] также проверяет `NodeIsolated` для PUT. | Изоляция сетевого обмена реализована транспортной инъекцией. | 1/2 |
| `isolated_old_owner_cannot_serve_reads` | Покрыт. [Точное имя в модели][isolated-model]. Прямой и forwarded read дают `NodeIsolated`, барьер старого epoch — `StaleEpoch`. После heal stale-node отказ сохраняется, после catch-up чтение через него возвращает новую версию. | Модель testkit. Это единственная дословно совпадающая функция, зарегистрированная как `imap075::isolated_owner::read_barrier`. | 1/1 |
| `isolated_old_owner_cannot_serve_reads_real_process` | Частично. [isolated_and_restarted_owner_needs_fresh_read_authority_and_replica_prefix][isolated-process] запускает три дочерних процесса и ожидает `RAFT_OUTBOUND_FAULT_HIT`. Тот же PID отвечает deadline/unavailable при нулевом приросте backing lookups. После перезапуска устаревший и отставший префиксы отклоняются. [W10e][w10e] повторяет проверку после promotion с рабочим durable journal. | Сетевые соединения и процессы реальные, транспортный разрыв внедряется в Raft. Дочерние процессы запускают [MemberReadHost из тестового бинарника][replica-child]. Нужен изолированный на межузловом канале работающий владелец, запущенный поставляемым бинарником. | 0/3 |
| `promotion_requires_committed_epoch_and_applied_watermark` | Покрыт. [promotion_refuses_a_designated_backup_without_the_exact_prefix][promotion] проверяет отказ backup без exact prefix, неизменный epoch и пустой набор promotion. [W10e][w10e] проверяет отказ spare и неверной generation, затем promotion с более новым epoch и требуемой версией 2. | Проверены компонент и заданный процессный сценарий. | 1/2 |
| `rejoining_old_owner_is_catchup_only` | Покрыт. [D2][isolated-process] проверяет новую generation, отказ после перезапуска с прежним префиксом, затем отказ на watermark 7 при требуемом 8, и обслуживаемость после прогресса до 8. [W10e][w10e] проверяет отказ старого владельца после применения fence и при новом PID. | Часть D2 про watermark использует управляемые replica receipts. W10e подтверждает операционный fence на durable journal. | 0/2 |
| `expiry_deadline_is_not_recomputed_on_backup` | Покрыт. Компонент сервера. [ttl_is_computed_once_and_expires_only_after_the_lower_bound][ttl] читает из журнала backup исходную границу `112` при отсутствии наблюдения времени у backup. После достижения нижней границы на owner появляется версия 2. | Время подаётся управляемыми часами. | 1/1 |
| `expiry_emits_one_replicated_tombstone_and_event` | Частично. [Модель expiry][expiry-model] отвергает решение с backup, проверяет tombstone версии 2, повторный expiry без результата и суммарно два mutation events для PUT и expiry. [Серверный TTL][ttl-process] проверяет переход префикса 1 → 2 и GET nil. | У реальных процессов нет проверки одного именно expiry-event из публичной подписки вместе с подсчётом tombstone и исходом повторного expiry. | 1/2 |
| `offline_backup_cannot_resurrect_deleted_or_expired_value` | Частично. [Модель expiry][expiry-model] сопоставляет оставшуюся stale копию до repair и отсутствие значения после него. [Серверный TTL][ttl-process] проверяет отсутствие значения после восстановления связи, перезапуска владельца и отката его часов. [Тест старого store][store-tombstone] отклоняет stale merge после reopen. | Нет одной процессной матрицы delete и expiry с возвращением именно отставшего backup, repair и его последующей promotion. | 2/3 |

### Дисковый формат, перенос, bulk и подписки

| Точный ID из плана | Покрытие и фактическая проверка | Граница покрытия | Локально |
| --- | --- | --- | ---: |
| `v1_record_migrates_to_v2_idempotently` | Покрыт. [Повторная миграция HCDV][migration] того же ключа и tombstone, фиксированные байты V1 и V2, повторное открытие и новая запись в V2. | Явный перенос исходных бессрочных значений. [Контроль TTL][legacy-row] относится к отдельному журналу W10d. | 2/2 |
| `future_record_version_refuses_startup` | Частично. [legacy_rows_are_eternal_and_future_or_modified_deadlines_fail_closed][legacy-row] требует ошибку на чтении строки формата 3 даже с согласованным digest. [durable_value_store_unknown_future_format_refuses_to_open][future-store] проверяет отказ открытия старого типа durable store. | Нет отдельного сценария, где демон с текущим IMap value journal открывается на копии с будущей версией записи и отказывается становиться ready. | 2/2 |
| `transfer_resumes_from_last_verified_chunk` | Покрыт. [reopened_journal_resumes_verified_chunks_and_installs_only_certified_data][resume-journal] переоткрывает журнал получателя и проверяет продолжение. [w10f_resumes_snapshot_and_restores_writes_with_old_owner_stopped][resume-process] наблюдает потерю chunk 1, проверяет `resumed_from = 1` и повтор ремонта с 0 новых чанков. | Компонентный и процессный сценарии. В реестре `imap075::online_transfer::` ведёт к отдельному сценарию snapshot + live delta в testkit. | 1/2 |
| `target_never_serves_before_cutover_commit` | Покрыт. [Компонентный transfer][transfer] прямо проверяет запрет выдачи до cutover. [Сценарий W10f][resume-process] требует `UNAVAILABLE` от target при неполном repair и доступность чтения после promotion на сертифицированном префиксе. | Процессная часть покрывает сценарий перевода repaired replica во владельца. | 1/2 |
| `source_is_fenced_after_cutover_commit` | Покрыт. [w10f_primary_wave_moves_two_owners_and_fences_a_cancelled_copy_under_load][wave] проверяет commit смены владельцев, монотонность epoch и отказ старому маршруту для GET/SET. [Transfer-компонент][transfer] проверяет исключающие друг друга разрешения serve до и после commit. | Для процессов проверена заданная волна переноса. | 1/2 |
| `rebalance_preserves_digest_ttl_tombstone_and_dedup` | Частично. [promotion_and_rebalance_preserve_actual_values_receipts_ttl_and_fences][rebalance-component] проверяет значения, сохранённый результат, TTL 7, retirement fence и отсутствие expired value. [Перенос live delta][rebalance-expired] проверяет expired value и retained decision. [W10f][resume-process] сверяет certified digest, префикс и replay. | Не найден один процессный cutover, сверяющий digest, TTL, tombstone и dedup в одной истории. Компонентная привязка `imap075::replica_transfer::`. | 2/3 |
| `bulk_partial_receipt_is_stable_across_owner_change` | Частично. [w10g_distributed_bulk_and_cluster_listeners_recover_under_load][w10g] проверяет точный replay подтверждённых receipts до kill, а после kill — частичные статусы и восстановленную исходную версию уже применённого элемента. [owner_change_retries_only_pending_items_and_preserves_successes][bulk-component] повторно допускает только pending items в компоненте. | Процессный сценарий не сравнивает после одного и того же owner change полный набор уже подтверждённых mutation receipts и число применений целых завершённых групп. | 1/2 |
| `listener_on_a_observes_owner_b_and_c` | Покрыт. [W10g][w10g] открывает одну подписку и получает извещения для ключей трёх владельцев, сверяет значения, последовательность watermark и key-only фильтр. | Проверено для публичной HC/2 подписки с настройками фикстуры. | 0/1 |
| `listener_emits_gap_before_uncertain_post_migration_event` | Покрыт. [W10g][w10g] требует `GapReason::TopologyChanged` после kill и до следующего mutation event. [promotion_and_rebalance_emit_gap_before_new_owner_continuation][listener-gap] проверяет эту границу в testkit при promotion и rebalance. | Для процесса проверен переход после потери owner, для планового переноса есть компонентный `imap075::cluster_subscription::`. | 1/2 |
| `slow_listener_never_blocks_replica_ack` | Покрыт. [slow_subscription_overflow_is_explicit_and_does_not_delay_backup_ack][listener-slow] не читает медленную подписку, проверяет backup proof на трёх разделах и `QueueOverflow`. [W10g][w10g] проверяет, что при медленной подписке foreground writes продолжают подтверждаться. | Проверяется завершение подтверждений под давлением подписки. Численный предел задержки ACK тестом не задан. | 1/2 |

### Управление кластером, границы и итоговый gate

| Точный ID из плана | Покрытие и фактическая проверка | Граница покрытия | Локально |
| --- | --- | --- | ---: |
| `drain_moves_primaries_before_voter_removal` | Покрыт. [Успешный W10h drain][drain] проверяет exit и чтение после переноса primary/backup под нагрузкой. [Отрицательный W10h drain][drain-fail] держит spare отключённым, проверяет `evacuated = 0`, `membership_left = 0`, сохранение узла в roster и успешный повтор после возврата spare. | Порядок проверен через запрет выхода до эвакуации и успешный повтор. `imap075::runtime_health::` относится к отдельному компонентному drain. | 0/2 |
| `mixed_generation_owner_is_rejected_before_v2_apply` | Частично. [w10h_refuses_mixed_value_generation_before_owner_dispatch][mixed] меняет профиль третьего процесса, наблюдает `wire_generation_incompatible`, отказ PUT и неизменное значение после возврата совместимой generation. [Сценарий с B74][mixed-b74] использует опубликованный старый бинарник при наличии. | Нужен прямой запуск назначения несовместимого узла именно primary и проверка его нулевого V2 apply. Основной W10h проверяет блокировку в смешанном кластере. | 0/2 |
| `all_enabled_surfaces_share_value_ttl_version_and_event` | Частично. [every_surface_projects_into_one_value_and_accounting_owner][surface] проверяет общий объект проекций в testkit. [Демон HC/1↔HC/2][both-protocols] сверяет байты в обоих направлениях, в том числе чтение HC/2 generation 5. | Нет одной проверки активных endpoint RESP, HC/1, HC/2 Rust и HC/2 Java с общей сверкой value, TTL, версии, accounting и события после смены владельца. Реестр `imap075::surface::` привязан к проекциям. | 1/2 |
| `null_and_canonical_key_vectors_match_rust_java_reference` | Частично. [Rust golden][key-rust] сверяет общую фикстуру binary frame, [Java golden][key-java] сверяет ASCII/empty и отдельный бинарный вектор. [Java null/absent/empty][null-java] проверяет раздельные исходы, [Rust semantic corpus][empty-rust] сохраняет ключ нулевой длины и байты значения. | Для null/absent/empty нет найденной общей Rust/Java golden-матрицы с теми же входами и исходами. Смежные префиксы `HC-IMAP-075-KEY-*`. | 4/4 |
| `forged_forwarded_tenant_and_false_backup_ack_are_rejected` | Покрыт. [Аутентификация tenant][tenant-security] и [точность ACK][ack-security] проверяют два отрицательных случая в testkit. [Forwarded HC/2][forwarded] отклоняет чужой tenant и principal при 0 owner applies, [server false ACK][bad-ack] проверяет отсутствие сертификации. | Проверки компонентов. `HC-IMAP-075-SEC-` в реестре указывает на проверку bounds коллекций, отдельный `imap075::member_envelope::` указывает на проверку поддельного ACK. | 4/4 |
| `trust_rotation_preserves_authorized_and_rejects_expired_member` | Частично. [trust_rotation_has_a_finite_overlap_window][trust-window] проверяет границы времени. [member_credentials_rotate_atomically_and_old_secrets_cannot_claim_a_new_epoch][trust-runtime] принимает текущую учётную запись в overlap, отвергает старую после срока и продолжает принимать актуальную. | Компонент testkit. Публичный процессный сценарий с ротацией доверия активных узлов и проверкой сохранения прав не найден. | 2/2 |
| `hot_partition_does_not_starve_cold_tenant_or_safety_lane` | Покрыт на уровне admission. [isolated_lanes_and_held_hot_partition_do_not_starve_cold_work][fairness] держит занятым hot partition и допускает другой tenant, safety и repair. [Реестр testkit][fairness-runtime] проверяет прогресс cold tenant во время hot bulk и задержанного repair и освобождение кредитов. | Компонентная привязка `imap075::partition_admission::`. Пределы измеряются ёмкостями/допуском, без wall clock SLO. | 2/2 |
| `namespace_reuse_cannot_observe_old_generation` | Покрыт на уровне реестра namespace. [clustered_delete_reclaims_actual_replicas_and_fences_old_generation][namespace] проверяет отказ старого handle при удалении, очистку до 0 владельцев ресурсов и отсутствие записи в generation 2. [old_namespace_generation_never_crosses_recreate][namespace-model] проверяет fence в модели lifecycle. | Component harness. `imap075::namespace_revocation::` проверяет другую обязанность — адресный отзыв политики. | 2/2 |
| `full_cluster_restart_matches_profile_rpo_rto_contract` | Частично. [durable_acknowledgements_survive_all_admitted_restart_classes][durable] сравнивает watermark в `DurableRecoveryModel` с `WholeClusterRestart`. [od7_lane_plain_recovery][plain-recovery] останавливает все три процесса, перезапускает их с прежним хранилищем и сверяет сертифицированные образы, GET и replay. | Нет защищённого gate с замером RPO и RTO по матрице RAM/durable и порогами каждого профиля. `imap075::rpo_rto::` указывает на модель. | 1/2 |
| `bounded_authority_model_explores_without_invariant_failure` | Покрыт. [Точная функция][bounded-model] задаёт `max_depth = 8`, `max_states = 20_000` и требует `passed()`, более 100 состояний, достаточное число переходов и достигнутую глубину 8. [Canary][model-canary] проверяет обнаружение ложного ACK и раннего promotion. | Модель. В реестре нет отдельной привязки к этой функции. Сценарий включён в список suite для `imap-distributed-correctness`. | 2/2 |
| `three_member_history_is_linearizable_and_digest_equal` | Частично. [Локальный xtask][correctness] запускает testkit, Java и [обход историй][history-campaign]; [seeded_actual_cluster_chaos_checks_histories_bulk_ttl_repair_and_replays_exactly][history-test] работает с компонентным ServiceClusterHarness. [Проверка процессных квитанций][process-receipt] сверяет сравнимые certified images, lineages и порядок ledger. | Нет найденного общего gate, который на одной истории трёх реальных членов доказывает и линеаризуемость наблюдений, и равенство требуемых digest у владельца и реплики. `imap-distributed-correctness` явно сообщает `local provisional proofs; production disabled`. | 1/4 |

### Условия активации процессных сценариев

- HC/2 E2E в `hc2_daemon_process` для kill, W10g и W10h возвращается до запуска fixture, если `HYDRACACHE_RUN_DAEMON_PROCESS_E2E` отличается от `1`. Для сравнения с опубликованным B74 нужен `HYDRACACHE_W10H_B74_DAEMON` с путём к Linux-бинарнику, SHA-256 которого проверяет сам тест. Соседний тест сосуществования HC/1 и HC/2 сам запускает daemon без условия E2E. [Вход HC/2 E2E][kill] · [W10h с B74][mixed-b74] · [Проверка сосуществования][both-protocols]
- D2 и W10c–f подключены к `imap_replicated_read_075` модулем `processes` только на Linux. Они используют тот же E2E-флаг и запускают дочерние экземпляры тестового бинарника. Контроль сбоя выполняется по журналу транспорта. [Подключение модуля][process-cfg] · [Дочерний тест][replica-child] · [D2][isolated-process]
- HC/2 plain recovery компилируется на Linux без `od7-read-trace`, помечен `#[ignore]` и дополнительно требует `HYDRACACHE_OD7_LANE_PLAIN=1` и пустой абсолютный `HYDRACACHE_OD7_RUN_DIR`. Ожидаемые артефакты определены тестом как `plain-events.jsonl` и `plain-verdict.json`. [Подключение plain recovery][plain-cfg] · [Тело теста][plain-recovery]
- `imap-distributed-correctness` и проверки исходников реестра не обеспечивают активацию этих процессных сценариев. Отчёт локального gate и вывод тестового harness без подтверждения входа в процессное тело не подтверждают запуск E2E. [Локальный gate][correctness] · [Проверка реестра](../../../../crates/xtask/src/imap_contract.rs#L873)

### Итог и недостающие кейсы

У 28 требований найдены прямые проверки, у 19 частичные. Строк без соответствующих тестов больше нет. В шести строках остались только процессные проверки вне текущих локальных запусков. Зачёта всех 47 на едином кандидате нет.

Обе прежние недостающие проверки пройдены локально. Для миграции требуется функция Cargo `durable-value-store`. Тест версии раздела переоткрывает дисковый журнал реплики и хранилище Raft в одном процессе.

Оставшиеся частичные соответствия перечислены с конкретными условиями в таблицах. Для итогового релизного gate требуется связать один процессный журнал операций с доказательством линеаризуемости и сверкой сертифицированных образов. При закрытии частичных кейсов важно указывать исходный ID плана, активированный тест, конфигурацию и артефакт запуска.

[d1]: ../../../../crates/hydracache-client-transport-axum/tests/client_surface_conformance.rs#L880
[d1-characterization]: ../../../../crates/hydracache-server/tests/imap_dispatch_characterization_075.rs#L79
[member-backend]: ../../../../crates/hydracache-server/tests/hc2_daemon_process.rs#L223
[partition-rust]: ../../../../crates/hydracache-cluster-testkit/tests/canonical_key_075.rs#L213
[partition-java]: ../../../../tests/java-imap-benchmark/src/test/java/io/hydracache/imap/semantic/ReferenceCanonicalKeyCodecTest.java#L81
[key-rust]: ../../../../crates/hydracache-cluster-testkit/tests/canonical_key_075.rs#L168
[key-java]: ../../../../tests/java-imap-benchmark/src/test/java/io/hydracache/imap/semantic/ReferenceCanonicalKeyCodecTest.java#L21
[topology]: ../../../../crates/hydracache-server/tests/imap_partition_topology_075.rs#L35
[old-term]: ../../../../crates/hydracache-cluster-raft/tests/leadership_handoff.rs#L81
[proxy-model]: ../../../../crates/hydracache-cluster-testkit/tests/distributed_value_plane_075.rs#L42
[proxy-component]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_service_cluster_075.rs#L157
[kill]: ../../../../crates/hydracache-server/tests/hc2_daemon_process.rs#L320
[forwarded]: ../../../../crates/hydracache-server/src/imap_value_plane_tests.rs#L133
[w10e]: ../../../../crates/hydracache-server/tests/support/imap_replicated_read_process.rs#L1613
[second-hop]: ../../../../crates/hydracache-cluster-testkit/tests/distributed_value_plane_075.rs#L630
[crash-batch]: ../../../../crates/hydracache-server/src/imap_value_journal.rs#L1380
[reopen-dedup]: ../../../../crates/hydracache-server/src/imap_lane_contention_tests.rs#L904
[live-write]: ../../../../crates/hydracache-server/tests/support/imap_replicated_read_process.rs#L1843
[store-tombstone]: ../../../../crates/hydracache/tests/durable_replicated_values.rs#L131
[history-checksum]: ../../../../crates/hydracache-server/src/imap_value_journal.rs#L1319
[snapshot-root]: ../../../../crates/hydracache-server/src/imap_value_snapshot.rs#L1343
[blocked-ack]: ../../../../crates/hydracache-server/src/imap_value_plane_tests.rs#L812
[bad-ack]: ../../../../crates/hydracache-server/src/imap_value_plane_tests.rs#L630
[forged-ack]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_cluster_runtime_075.rs#L261
[duplicate-ack]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_ack_075.rs#L73
[unique-ack]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_ack_075.rs#L50
[ack-cleanup]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_ack_075.rs#L98
[split-reader]: ../../../../crates/hydracache-server/src/imap_lane_contention_tests.rs#L288
[model-replay]: ../../../../crates/hydracache-cluster-testkit/tests/distributed_value_plane_075.rs#L529
[isolated-model]: ../../../../crates/hydracache-cluster-testkit/tests/distributed_value_plane_075.rs#L238
[isolated-process]: ../../../../crates/hydracache-server/tests/support/imap_replicated_read_process.rs#L1764
[replica-child]: ../../../../crates/hydracache-server/tests/support/imap_replicated_read_process.rs#L164
[process-cfg]: ../../../../crates/hydracache-server/tests/imap_replicated_read_075.rs#L248
[plain-cfg]: ../../../../crates/hydracache-server/tests/hc2_daemon_process.rs#L44
[plain-recovery]: ../../../../crates/hydracache-server/tests/support/imap_od7_lane_plain.rs#L708
[promotion]: ../../../../crates/hydracache-server/src/imap_value_plane_tests.rs#L213
[ttl]: ../../../../crates/hydracache-server/src/imap_value_plane_tests.rs#L871
[expiry-model]: ../../../../crates/hydracache-cluster-testkit/tests/distributed_value_plane_075.rs#L149
[ttl-process]: ../../../../crates/hydracache-server/tests/support/imap_replicated_read_process.rs#L1926
[legacy-row]: ../../../../crates/hydracache-server/src/imap_value_journal.rs#L1465
[future-store]: ../../../../crates/hydracache/tests/durable_value_store.rs#L52
[resume-journal]: ../../../../crates/hydracache-server/src/imap_value_snapshot.rs#L1199
[resume-process]: ../../../../crates/hydracache-server/tests/support/imap_replicated_read_process.rs#L1339
[transfer]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_transfer_075.rs#L42
[wave]: ../../../../crates/hydracache-server/tests/support/imap_replicated_read_process.rs#L948
[rebalance-component]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_service_cluster_075.rs#L347
[rebalance-expired]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_online_transfer_075.rs#L727
[w10g]: ../../../../crates/hydracache-server/tests/hc2_daemon_process.rs#L1178
[bulk-component]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_bulk_075.rs#L54
[listener-gap]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_cluster_subscriptions_075.rs#L100
[listener-slow]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_cluster_subscriptions_075.rs#L151
[drain]: ../../../../crates/hydracache-server/tests/hc2_daemon_process.rs#L1758
[drain-fail]: ../../../../crates/hydracache-server/tests/hc2_daemon_process.rs#L1959
[mixed]: ../../../../crates/hydracache-server/tests/hc2_daemon_process.rs#L2077
[mixed-b74]: ../../../../crates/hydracache-server/tests/hc2_daemon_process.rs#L2131
[surface]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_surface_075.rs#L33
[both-protocols]: ../../../../crates/hydracache-server/tests/hc2_daemon_process.rs#L3202
[null-java]: ../../../../tests/java-imap-benchmark/src/test/java/io/hydracache/imap/semantic/IMapSemanticCompatibilityTest.java#L54
[empty-rust]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_extended_075.rs#L8
[tenant-security]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_security_075.rs#L30
[ack-security]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_security_075.rs#L62
[trust-window]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_security_075.rs#L105
[trust-runtime]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_cluster_runtime_075.rs#L970
[fairness]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_cluster_admission_075.rs#L209
[fairness-runtime]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_cluster_runtime_075.rs#L460
[namespace]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_cluster_runtime_075.rs#L663
[namespace-model]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_admission_075.rs#L113
[durable]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_durable_075.rs#L6
[bounded-model]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_model_075.rs#L389
[model-canary]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_model_075.rs#L404
[correctness]: ../../../../crates/xtask/src/imap_distributed_correctness.rs#L7
[history-campaign]: ../../../../crates/xtask/src/imap_cluster_campaign_075.rs#L56
[history-test]: ../../../../crates/hydracache-cluster-testkit/tests/value_plane_cluster_chaos_075.rs#L88
[process-receipt]: ../../../../crates/xtask/src/imap_distributed_run_075.rs#L439
[high-water]: ../../../../crates/hydracache-server/src/imap_partition_recovery_tests.rs#L19
[migration]: ../../../../crates/hydracache/tests/replicated_value_record_compat.rs#L44
