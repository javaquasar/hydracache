# 027.5b1 · Второй проход ревью

## Обязательные замечания

| Замечание | Красная проверка | Правка | Результат |
| --- | --- | --- | --- |
| P1. Срок и эффект успеха без A/B | `plan027_m3_catchup_success_requires_a_timely_certified_effect` показал, что M3 принимает нулевой остаток срока | Успех после догона требует точных ACK, положительного остатка срока, предложения под активным ReadIndex и зарегистрированного эффекта. A/B использует ту же сверку предложения | Реальная строка `CatchupApply` принята. Раздельно отклонены нулевой срок, неверный digest, неверный контекст и недействительный индекс эффекта |
| P2. Короткий список резервов | `plan027_m3_short_replica_roster_is_a_diagnostic` вызвал panic в `coverage_slots` | Readiness сверяет длину состава, поиск слота возвращает диагностическую ошибку | `validate_server` возвращает `invalid_replication_cut` в случаях 0 из 1, 0 из 2 и 1 из 2 |
| P2. Поздний отзыв наблюдения | `plan027_m3_allows_wait_started_before_term_revocation` отклонил реальную строку `DuringProbe::NewTerm` с `invalid_replica_recovery_basis` | Трасса связывает выбор основания с моментом отзыва через остаток исходного срока. M3 сверяет отправку probe и подтверждение образа с отзывом | M3 принимает ожидание, начатое до смены term, и последующий `ambiguous`. Добавленный в строку повтор Apply отклоняется с `invalid_replica_apply_retry` |
| P2. Прежний ReadIndex после завершения предшественника | В `plan027_recovery_uses_proof_after_completing_predecessor` трасса отказа Apply содержала C₀ вместо C₁ | Запись восстановления берёт контекст прямо из fence. M3 сверяет его с подтверждённым ReadIndex преемника | `PredecessorApplyRefused` получена тем же расписанием, что `plan027_watch_after_completing_predecessor`, с отказом Apply второго PUT. M3 принимает C₁ и отклоняет подмену на C₀ с `invalid_replica_recovery_authority` |

Исходные падения записаны в red-m3-tests.log (в архиве) и red-server.log (в архиве). Пять выбранных строк текущего серверного прогона сохранены в server-rows.jsonl (в архиве). M3 принял 23 строки текущего серверного прогона, 10 строк архива 027.5a и 19 строк архива первого прохода 027.5b1. В каждом из трёх прогонов прошло 40 тестов, включая прежние отрицательные проверки. Текущие строки (в архиве), архив 027.5a (в архиве), архив 027.5b1 (в архиве).

## P3

- `crates/hydracache-cluster-raft/src/put_continuity.rs` применяет одинаковую проверку тега для `check_replica_retry` и `submit_watched`. Тест проверяет действующий fence, подмену номера попытки и повторную регистрацию с тем же номером и сертификатом.
- `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs` сопоставляет результат каждого probe с соответствующим событием покрытия. На реальной строке `CatchupReinstallTwo` проверена перестановка `coverage_exact` и `coverage_refused` с сохранением их количества.
- В `CatchupRepeatedApply` один слот выполняет три Apply одного сертификата. Первый отказ вызван физическим отставанием, второй потерей ответа после применения. Трасса содержит единственное эхо F−1, два свежих точных probe F и две паузы по 5 мс. Сценарий требует одну установку владельца, одно предложение и `Stored`. Строка сервера (в архиве).

## Изменённые файлы

- `crates/hydracache-cluster-raft/src/put_continuity.rs` и `crates/hydracache-cluster-raft/src/read_index.rs` — проверка тега и диагностические данные отзыва и fence.
- `crates/hydracache-server/src/imap_put_path.rs`, `crates/hydracache-server/src/imap_put_confirmation_trace.rs` и `crates/hydracache-server/src/imap_value_plane.rs` — запись активного контекста и времени наблюдения, тестовая инъекция отказа предусловия fence.
- `crates/hydracache-server/src/imap_put_catchup_tests.rs` и `crates/hydracache-server/src/imap_put_continuation_tests.rs` — расписания, счётчики вызовов и захват строк.
- `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs` — валидация и регрессии разбора трасс.

Целевой серверный прогон с захватом трасс прошёл 81 тест, включая `plan020_exclusions_and_ordinary_cost` и `plan022_ordinary_write_has_zero_extra_rpcs`. Прежние счётчики успешного обычного PUT подтвердили один ReadIndex, одно предложение, три чтения журнала и по одному Apply на обязательный резерв. После восстановления исходников от порч прошли 67 тестов без трассировки и 81 с трассировкой. Захват трасс (в архиве), итог без трассировки (в архиве), итог с трассировкой (в архиве).

## Семь порч

Каждое изменение из `../tester/sensitivity.py` применялось отдельно. Во всех семи случаях тест дошёл до проверяемого утверждения и завершился с кодом 101. После каждого прогона восстановлены исходные байты и обновлено время изменения. Хеши восстановленных файлов сверены после последней порчи.

| Порча | Регрессионный тест | Фактический сигнал |
| --- | --- | --- |
| `refusal_unclassified_after_wait` | `plan027_catchup_rechecks_term_prior_and_route_after_probe` | После смены term появился вход в продолжение. Лог (в архиве) |
| `refusal_unclassified_at_fence` | `plan027_nontransition_fence_refusal_never_enters_continuation` | После тестового отказа предусловия начального fence появился вход в продолжение. Лог (в архиве) |
| `readiness_not_rechecked_after_wait` | `plan027_readiness_rechecks_route_after_wait` | При отзыве маршрута во время удерживаемого точного ответа PUT вернул `Stored` вместо `before_apply`. Лог (в архиве) |
| `readiness_retries_damaged_reply` | `plan027_readiness_does_not_retry_damaged_probe` | После повреждённого ответа отправлены дополнительные probe readiness. Лог (в архиве) |
| `coverage_ignores_new_cut` | `plan027_coverage_stops_probing_the_old_cut` | После перехода F→F+1 повторно запрошено покрытие прежнего среза. Лог (в архиве) |
| `coverage_retries_damaged_reply` | `plan027_coverage_does_not_retry_damaged_probe` | После повреждённого ответа отправлены дополнительные probe покрытия. Лог (в архиве) |
| `retry_ignores_prior` | `plan027_replica_retry_rejects_a_replaced_predecessor` | Raft разрешил повтор после подмены полного предшественника при совпадающих версии и digest. Лог (в архиве) |

## Команды и независимая проверка

Все сборки запускались последовательно в существующем `target`. Ниже те же фильтры для целевого прогона и проверки стоимости.

```powershell
$env:CARGO_INCREMENTAL = '0'
$env:CARGO_PROFILE_TEST_DEBUG = '0'
$env:CARGO_PROFILE_DEV_DEBUG = '0'
$env:CARGO_BUILD_JOBS = '4'
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan027_ plan020_exclusions_and_ordinary_cost plan022_ordinary_write_has_zero_extra_rpcs --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --lib -- plan027_ plan020_exclusions_and_ordinary_cost plan022_ordinary_write_has_zero_extra_rpcs --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan027_ plan020_exclusions_and_ordinary_cost plan022_ordinary_write_has_zero_extra_rpcs --test-threads=1
```

Для красного серверного прогона использованы фильтры `plan027_recovery_uses_proof_after_completing_predecessor` и `plan027_catchup_rechecks_term_prior_and_route_after_probe` в той же команде.

После восстановления исходников Raft прошёл 23 модульных и 23 интеграционных теста. Модульные тесты (в архиве), интеграционные тесты (в архиве).

```powershell
cargo +1.94.0 test --locked -p hydracache-cluster-raft --lib -- plan027_ --test-threads=1
cargo +1.94.0 test --locked -p hydracache-cluster-raft --test plan027_put_continuation --test plan020_put --test read_index_075 -- --test-threads=1
```

Для независимой проверки порч взять точные замены из `../tester/sensitivity.py` и запустить команды из соответствующих логов таблицы. Для последней порчи нужен тест `--lib` пакета `hydracache-cluster-raft`. Тест подменяет предшественника в снимке и передаёт принимающий callback, чтобы наблюдать собственную проверку Raft. Восстановление файла и обновление времени изменения выполняются после каждой порчи.

Для захвата строк взять JSON после `PLAN027_5A_M3 ` из серверного прогона. Для повторной проверки M3 передать полную выборку через `PLAN027_5A_M3_FIXTURES`. Путь к JSONL задаётся относительно `crates/hydracache-server`. Для архивов используются `027.5a/developer/m3-server-fixtures.jsonl` и `027.5b/b1/developer/m3-captured.jsonl` внутри `docs/testing/imap/0.75/od7-local-plan027`. Пять встроенных регрессий работают без переменной окружения и берут реальные строки из `server-rows.jsonl`.

```powershell
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- read_index_trace::tests --test-threads=1
```

На Windows этот прогон использовал временные условия компиляции чистого парсера из `../developer/checks.py`, функция `windows_m3`. Байты `imap_m3.rs` и `imap_m3_clean.rs` восстановлены с обновлением времени изменения. В первой версии отрицательного теста позднего отзыва дописанный успешный ACK стал последним событием перед `ambiguous` и вызвал отказ по форме трассы. Тест теперь дописывает запрещённый Apply с отказом и проверяет временную границу валидации. Промежуточный лог (в архиве).

Форматирование проверено через `rustfmt +1.94.0 --edition 2021 --config skip_children=true --check` по восьми изменённым файлам Rust. Проверка пробельных ошибок выполнена через `git -c core.safecrlf=false diff --check -- crates`.

## Пропуски

Полный прогон пакетов, clippy, Linux и живой вывод оставлены на отдельную проверку. Порядок событий и стоимость PUT проверены на локальном стенде тестов с управляемыми часами и в воспроизведении JSONL. Поведение реального вывода узла по этим данным остаётся непроверенным.
