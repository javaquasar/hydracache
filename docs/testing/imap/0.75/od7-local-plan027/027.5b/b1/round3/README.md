# 027.5b1 · третий проход

## Изменения

- `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs` применяет проверки срока, точных ACK, предложения и эффекта к успеху после ожидания в readiness. Состав резервов исходного среза проходит ту же проверку узлов и поколений, что продолжения и подтверждения.
- Для обычного `Stored` после догона M3 принимает отзыв в той же эпохе без продолжения и подтверждения, если `proposal.cut.applied < effect_index <= revocation.cut.applied` и наблюдение было в фазе `applied` в момент отзыва. При совпадении двух отметок времени порядок доказывают индексы Raft. Проверка образа с отметкой позже отзыва остаётся основанием для отказа.
- `crates/hydracache-server/src/imap_put_catchup_tests.rs` использует существующую тестовую точку удержания ответа. Тест ждёт точный ACK версии 2, вручную доводит P до применения, передаёт лидерство в той же эпохе и получает `Stored`. Для проверки достаточно существующих полей трассы.
- В `crates/hydracache-server/tests/fixtures/imap_put_catchup_rows.jsonl` добавлены три исходные строки. `CatchupPinned` и `CatchupSecondSlot` побайтно совпадают со строками из захвата второго прохода (в архиве), `CatchupApplyThenTransfer` — со строкой нового серверного теста (в архиве). В новой строке `term` меняется с 1 на 2 при эпохе 4, индексы предложения, эффекта и отзыва равны 6, 7 и 7.
- В `docs/adr/0026-imap-put-confirmation-after-epoch-change.md` добавлено одно предложение о порядке отзыва для обычного `Stored`.

## Красный и зелёный прогоны

| Проверка | До исправлений M3 | После исправлений |
|---|---|---|
| P1, `CatchupPinned` | Исходная строка и все четыре порчи приняты | Исходная строка принята. Нулевой срок, иной digest, иной proof_context и индекс эффекта, равный applied предложения, отклонены |
| P2, `CatchupSecondSlot` через `validate_server` | Приняты все три согласованные подмены ролей | Два разных резерва приняты. Повтор узла, резерв с узлом владельца и нулевое поколение возвращают `invalid_replication_cut` |
| P2, отзыв после P | M3 отклонил реальную строку с `invalid_replica_apply_retry`. При разнесённых отметках времени строка отклонялась с `invalid_continuation_effect` | Обе строки приняты. Отзыв до эффекта, отсутствующий индекс эффекта, эффект с индексом предложения и проверка образа после отзыва отклонены. Для обоих путей продолжения отзыв после эффекта по-прежнему отклоняется |

Красный прогон (в архиве) завершился кодом 101 с тремя ожидаемыми падениями и 41 успешным тестом. Более ранний прогон настройки тестов (в архиве) выявил ошибку построения порчи P2. Исправление теста проверено повторно до правки валидатора.

| Прогон | Результат | Лог |
|---|---|---|
| Серверный сценарий смены term | 1 прошёл, ответ `Stored` | Серверная трасса (в архиве) |
| Серверный модуль догона с трассировкой | 28 прошли | С трассировкой (в архиве) |
| Серверный модуль догона без трассировки | 24 прошли | Без трассировки (в архиве) |
| M3, архив 027.5a | 44 прошли, 10 строк архива | 027.5a (в архиве) |
| M3, архив первого прохода 027.5b1 | 44 прошли, 19 строк архива | 027.5b1 (в архиве) |
| M3, встроенные регрессии | 44 прошли, 8 строк в JSONL встроенных регрессий, 0 строк внешнего архива | Встроенные строки (в архиве) |

Два начальных прогона M3 с обычной компиляцией Windows нашли 0 тестов из-за платформенного условия модуля `clean`. Они исключены из результатов проверки архивов. Попытка с целевыми фильтрами (в архиве), попытка со всем модулем (в архиве).

## Команды и независимая проверка

Сборки Windows шли последовательно в существующем `target`. Ниже фактически выполненные команды из корня проекта.

```powershell
$env:CARGO_INCREMENTAL = '0'
$env:CARGO_PROFILE_TEST_DEBUG = '0'
$env:CARGO_PROFILE_DEV_DEBUG = '0'
$env:CARGO_BUILD_JOBS = '4'

cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib plan027_catchup_stored_after_effect_and_term_change -- --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- 'continuation::catchup::' --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --lib -- 'continuation::catchup::' --test-threads=1

cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- read_index_trace::tests --nocapture --test-threads=1

rustfmt +1.94.0 --edition 2021 --config skip_children=true --check crates/hydracache-server/src/imap_put_catchup_tests.rs crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs
git -c core.safecrlf=false diff --check -- crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs docs/adr/0026-imap-put-confirmation-after-epoch-change.md
```

Для проверки M3 следует дважды выполнить команду `hc2_daemon_process`, передав в `PLAN027_5A_M3_FIXTURES` по очереди следующие пути относительно `crates/hydracache-server`.

- `../../docs/testing/imap/0.75/od7-local-plan027/027.5a/developer/m3-server-fixtures.jsonl`
- `../../docs/testing/imap/0.75/od7-local-plan027/027.5b/b1/developer/m3-captured.jsonl`

В начале прогона сверить путь и число строк. У встроенных регрессий свой лог с путём и числом строк. Для независимой сверки сценария смены term повторить серверный тест и сравнить порядок событий и индексы в строке `PLAN027_5A_M3` с JSONL. Контекст ReadIndex при повторе создаётся заново.

На Windows использованы временные условия компиляции из функции `windows_m3` в `../developer/checks.py`. Байты `imap_m3.rs` и `imap_m3_clean.rs` восстановлены с обновлением времени изменения. Форматирование и `git diff --check` прошли. Хеши восстановленных файлов (в архиве).

Полный набор тестов, Clippy, Linux и живой многопроцессный прогон оставлены пользователю. Проверка смены term выполнена в тестовом кластере с управляемым временем. Коммитов и внешних запусков не было.
