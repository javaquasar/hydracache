**PLAN-020 B2 · developer · остановлено по ограничению песочницы.**  
База `24832bc80ec61ccd5fe9f4a931d9872f5c2464f1`. SHA-256 манифеста файлов `901ca4b106eed39d9e464cf6bd2e794d5601f1ee03caf4e7a80e766aadb154e0`.

В `imap_value_plane.rs`, `imap_put_confirmation.rs`, `imap_owner_read.rs` и `imap_hc2_route.rs` реализованы подтверждение исходного PUT после смены эпохи и независимый срок входного узла. Из ожиданий этапа A изменены только согласованные `StartOther` и `Cancel` при `put_first=true`. [Патч](developer/resumed/B2.patch)

**K8–K11 — ДА по функциональным проверкам.** Исходные два теста дали 0/2/0, exit 101. После правки оба прошли, exit 0. Итоговые выборки дали 63/0/0 в обычной сборке, 58/0/0 с `od7-read-trace` и 101/0/0 в трассовых регрессиях, включая все девять тестов §6. `fmt --check`, оба `check --all-targets` и `git diff --check` завершились с exit 0. [Команды и коды](developer/resumed/exits.log)

| Строка §5.5 | Тесты, префикс `plan020_` опущен | Выполнено |
|---|---|---|
| Чужие переходы по одному | `disjoint_transitions_confirm_exact_put`, `disjoint_transitions_confirm_exact_put_on_both_routes` | Да |
| Цепочка чужих переходов | `multiple_disjoint_transitions` | Да |
| Совместное применение одним ACK | `joint_commit_preserves_effect_order` | Да |
| Собственный переход и ABA | `own_transition_or_aba_refuses`, `capture_without_replace_preserves_confirmation` | Да |
| Захват образа и Replace | `capture_without_replace_preserves_confirmation` | Да |
| Повторная смена эпохи | `revalidate_after_second_epoch_change`, `confirmation_rechecks_applied_cut` | Да |
| Повтор только доказательств | `retry_proofs_only`, `revalidate_after_second_epoch_change` | Да |
| ACK, echo, кворум и точный образ | `exact_images_and_echo_required`, `exact_images_and_echo_required_on_both_slots`, `confirmation_requires_every_original_ack`, `confirmation_rejects_replaced_pending_and_leader`, `confirmation_rechecks_applied_cut` | Да |
| Срок владельца и отмена | `final_deadline_and_cancellation` | Да |
| Срок входа и refresh | `forwarded_reply_preserves_ingress_deadline`, `refresh_then_confirmation` | Да |
| Исторический ответ | `historical_reply_after_fresh_proof` | Да |
| Восстановление журналов и снимка с хвостом | `reopen_after_confirmed_put` | Да |
| Исключения и стоимость | `exclusions_and_ordinary_cost`, `plan019_excluded_batch_put` | Да по поведению и счётчикам. Сопоставимый замер реального времени до правки не выполнен |
| Writer, handoff и финал ремонта | `writer_blocks_handoff_until_decision`, `final_deadline_and_cancellation` | Да |

**Стоп-условие.** `cargo +1.94.0 clippy --locked --offline -p hydracache-cluster-raft --all-targets --all-features -- -D warnings` завершился с exit 101. Песочница запретила Cargo распаковать `fail v0.5.1` в пользовательский кэш. Уже начатый Clippy сервера прерван, его Cargo-код недоступен. **Временные порчи исходников и итоговый обычный `--lib` не выполнены. B2 не закрыт.** [Лог блокера](developer/resumed/clippy-raft-final.log)

Для tester сохранены красный патч, итоговый набор файлов, SHA-256 и порядок независимой проверки. [Отчёт и воспроизведение](developer/resumed/STOP.md)
