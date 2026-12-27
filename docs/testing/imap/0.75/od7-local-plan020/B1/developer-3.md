# PLAN-020, этап B1: отчёт девелопера, добавленные тесты

Изменения B1 только в тестовом модуле [put_continuity.rs](../../../../../../crates/hydracache-cluster-raft/src/put_continuity.rs). [Патч](developer-3/tests.patch) и [SHA256SUMS](developer-3/SHA256SUMS) сохранены и сверены.

| Пункт | Тест | Временная порча, которая должна его уронить |
|---|---|---|
| 1 | `plan020_unexplained_epoch_changes_clear_watches` | Разрешить в `observe_put_entry` любой шаг эпохи при прежних полномочиях. Проверяются скачок на два и откат на два. |
| 2 | `plan020_same_term_leader_change_clears_watches` и `plan020_configuration_index_change_clears_watches` | По отдельности исключить `leader` и `configuration_index` из сравнения в `check_put_authority`. |
| 3 | `plan020_incoming_snapshot_same_term_revokes_watch` | Убрать оба явных сброса для входящего снимка и обновление `configuration_index` на этом пути, которое тоже очищает реестр. |
| 4 | `plan020_rejected_entries_keep_applied_put` | Перезаписывать `effect_index` индексом отклонённого `CommitValuePrefix` для уже применённого P. |
| 5 | `plan020_promotion_of_other_partition_preserves_watch` | Отзывать все слоты при любом принятом `PromoteValuePartition`. |
| 6 | Сценарий недостижим через штатный API | Вступление нового поколения отзывает слот со старым резервом. При закреплённом назначении повторный допуск закрыт до Replace. При естественном назначении допуск возможен с новым поколением, но Replace старого поколения отклоняется. |
| 7 | `plan020_confirmation_timeout_releases_watch_and_read` | Пропустить удаление слота в `Drop` регистрации или отмену ожидающего ReadIndex в `Drop` запроса. |

`cargo +1.94.0 fmt -p hydracache-cluster-raft`, `git diff --check` и `git apply --reverse --check` завершились успешно. Сборку, тесты, Clippy и мутации не запускал. Для независимой проверки tester может прогнать `--lib put_continuity::tests::plan020_` в обычной сборке и с `od7-read-trace`, затем повторить целевые тесты с указанными мутациями.
