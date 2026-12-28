PLAN-020 B2, первый круг доработки завершён. Оба варианта сборки выполнили одни и те же 17 тестов, все прошли. Обе временные мутации вызвали ожидаемые падения. SHA-256 всех четырёх продуктовых файлов совпали с исходными, все 22 записи обновлённого манифеста проверены. [Манифест](files.sha256) · [Сверка SHA-256](developer/rework-1/after-sha256.log)

### Изменения

- Проверены два обязательных резерва. Искажение поколения, `version` или `prefix` в ACK любого из них даёт отказ клиенту и ноль предложений в Raft. Два точных ACK дают `Stored` и одно предложение P. Проверка исходных ACK выполняется в `imap_value_plane.rs` перед предложением. [Тест ACK](../../../../../../crates/hydracache-server/src/imap_put_confirmation_revalidate_tests.rs#L433) · [Проверка ACK в продукте](../../../../../../crates/hydracache-server/src/imap_value_plane.rs#L1873)
- Подсчёт предложений P использует `command_results()` всех трёх узлов и учитывает `Duplicate`. Он добавлен к проверкам повторов доказательств, смены эпохи, отмены и стоимости PUT. [Счётчик](../../../../../../crates/hydracache-server/src/imap_put_confirmation_tests.rs#L31) · [Повторы](../../../../../../crates/hydracache-server/src/imap_put_confirmation_proof_tests.rs#L216) · [Смена эпохи](../../../../../../crates/hydracache-server/src/imap_put_confirmation_transition_tests.rs#L904) · [Стоимость](../../../../../../crates/hydracache-server/src/imap_put_confirmation_cost_tests.rs#L262)
- В проверке срока заменён `get(&p).is_none()` на `!contains_key(&p)`. [Тест срока](../../../../../../crates/hydracache-server/src/imap_put_confirmation_deadline_tests.rs#L187)

### Проверки

| Команда или эксперимент | Exit | Прошло / упало / пропущено |
|---|---:|---:|
| `cargo +1.94.0 test --locked -p hydracache-server --lib -- epoch_reply::put_confirmation:: --nocapture --test-threads=1` | 0 | 17 / 0 / 0 |
| Та же выборка с `--features od7-read-trace` | 0 | 17 / 0 / 0 |
| Проверка только первого ACK. При неверном поколении второго ACK получены `Stored` и одно предложение P. | 101 | 0 / 1 / 0 |
| Лишний `propose_value_prefix(P)` при повторе. Получены два результата, `Forwarded` и `Duplicate`. | 101 | 0 / 1 / 0 |
| `cargo +1.94.0 fmt -p hydracache-server -- --check` | 0 | |
| `cargo +1.94.0 check -p hydracache-server --all-targets --locked` | 0 | |
| `git diff --check` | 0 | |

Первый фильтр `imap_put_confirmation` выбрал ноль тестов. Для итоговых прогонов использовано фактическое имя модуля `epoch_reply::put_confirmation::`. `cargo check` выдал предупреждение о недостижимом `return` в `tests/support/imap_m3.rs:433` на Windows. Строгий Clippy с `--all-features` остаётся за Claude на Linux. [Точные команды и коды выхода](developer/rework-1/exits.log)

Для независимой проверки tester может повторить обе зелёные выборки, затем применить каждую мутацию отдельно и запустить соответствующий тест с `--exact` из журнала команд. После каждого запуска нужно восстановить файл и сверить его SHA-256 с исходным манифестом. [Мутация ACK](developer/rework-1/mutation-first-ack-only.patch) · [Мутация повтора](developer/rework-1/mutation-repeat-proposal.patch) · [Исходный манифест](developer/rework-1/before-files.sha256)
