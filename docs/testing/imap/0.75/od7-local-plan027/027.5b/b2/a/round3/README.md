# 027.5b2a · третий круг

База рабочей ветки — f90741f67. Проверки выполнены локально и последовательно с Cargo 1.94.0 и обычным каталогом сборки.

## Изменения

- В `crates/hydracache-server/src/imap_owner_read.rs` и `crates/hydracache-server/src/imap_put_confirmation_trace.rs` записывается признак истечения срока в ReadIndex после предшественника. M3 учитывает завершение этого ReadIndex и принимает правильный код HC/2 даже при клиентском `local_timeout`. Признак нужен и для случая, когда Raft вернул доказательство на границе срока, а сервер уже отказал по времени.
- В `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs` единая проверка успеха связывает исходное предложение, зарегистрированный эффект и подтверждение. Она проверяет последовательность от первоначального разрешения до эффекта и допускает продвижение applied и commit между срезами. Обычная успешная запись может иметь только данные репликации и ACK без зарегистрированного предложения. Контроль с двумя писателями покрывает этот формат, включая ACK версии 1.
- В `crates/hydracache-server/src/imap_value_plane.rs` и `crates/hydracache-server/src/imap_put_path.rs` используется тот же снимок времени, который проверяет строгий срок. Для подтверждённого успеха остаток переносится из решения под блокировкой Raft. В тесте завершение трассы задержано до исходного срока, сервер принял запись за 95 мс до срока. Подмена остатка в момент этого решения на ноль приводит к отказу M3.
- В `crates/hydracache-server/src/imap_put_route_tests.rs` добавлены расписания таймаута, позднего завершения трассы и смены лидера. Проверка 256 свободных слотов теперь предшествует доставке запоздалого ответа. Есть отдельные контроли E+2 без смены K, при смене K во время ReadIndex и при смене K перед fence. Проверка связи сертификата с prior использует `prefix_follows`. Проверка эффекта и итогового ACK вызывается один раз для каждого успеха, которому нужны эти свидетельства.
- В `crates/hydracache-server/tests/fixtures/imap_put_initial_refresh_rows.jsonl` добавлены три строки, записанные серверными тестами. `InitialThenConfirmation` получена из `plan020_refresh_then_confirmation` при `own_cancel=false`. `InitialThenPredecessorDeadline` фиксирует реальный `DeadlineExceeded`. `InitialLateTraceCompletion` фиксирует решение до срока при завершении трассы после него. Шесть предыдущих строк сохранены.

## Исходный M3 и результат исправления

| Свидетельство | Исходный M3 | Исправленный M3 |
|---|---|---|
| Настоящий `DeadlineExceeded` в ReadIndex после предшественника | `invalid_hc2_reply` при `sdk_error` и `local_timeout` | Обе строки проходят |
| Подмена ответа на `Unavailable` | Строка при `local_timeout` проходит | `invalid_hc2_reply` при обоих исходах SDK |
| Индекс эффекта исходного предложения заменён на 0 | Проходит при `applied` и `local_timeout` | `invalid_continuation_effect` при обоих исходах |
| Контекст исходного предложения заменён нулями | Проходит при `applied` и `local_timeout` | `invalid_continuation_effect` при обоих исходах |
| Индекс ReadIndex после предшественника и `proof_index` снижены с 8 до 6 при K=7 | Проходит | `invalid_predecessor_read` |
| Срез регистрации преемника поднят с 8 до 10 при предложении на 8 и эффекте на 9 | Проходит | `invalid_continuation_effect` |
| Своевременное решение, завершение трассы при D | `invalid_continuation_ack_or_deadline` | Проходит. Подмена остатка в момент решения на 0 отвергается |

Исходные результаты записаны в `m3-before.log` с исходным валидатором и новыми тестами. При подмене HC/2 старый валидатор также отвергал комбинацию с SDK-кодом `DeadlineExceeded` как `hc2_sdk_outcome_mismatch`. В итоговой проверке при `sdk_error` подменены согласованно оба кода, и отказ происходит на проверке HC/2. Контроль продвижения чужой партиции сохраняет регистрацию на 8, переносит предложение на 9 и эффект на 10. Итог M3 (в архиве)

## Порчи A, B и C

**A. Резерв отстаёт при входе в ожидание готовности.** `plan027_epoch_at_readiness_entry_reissues_before_waiting_for_backup` закрепляет назначение владельца и резерва в Raft. После доставки исходного доказательства тест удерживает вход в `ready_to_write`, применяет чужой Start у владельца и удерживает Raft Append резерва. Исправный вызов запрашивает новое доказательство до обращения к отставшему резерву. После доставки Append и нового доказательства он выполняет одну проверку резерва и одну запись. При удалении раннего условия тест получает `DeadlineExceeded` до ожидаемого запроса. Для активного запроса к резерву тестовый транспорт сохраняет ожидание ответа до срока. Прогон порчи (в архиве)

**B. Расходование `epoch_available` при выдаче разрешения.** В `crates/hydracache-cluster-raft/src/read_index.rs` удалено присваивание `initial.epoch_available &= !changed_epoch`. Разрешение с изменением эпохи выдаётся только из эпохи регистрации E. `ReadIndexMode::check` привязывает выдачу нового запроса к новой authority, поэтому после перехода в E+1 его `old.epoch` уже отличается от `slot.initial_epoch`. Повторы по K сохраняют эпоху и оставляют это ограничение в силе.

Само поле хранит независимое исходное условие. Публичный `begin_watched_initial_put_read_index` принимает эпоху маршрута отдельно от watch. Новый тест в `crates/hydracache-cluster-raft/src/put_continuity.rs` регистрирует watch в E, передаёт эпоху маршрута E−1, получает доказательство в E и продвигает чужую партицию до E+1. Без проверки поля Raft выдаёт разрешение, хотя исходный маршрут был в E−1. Прогон порчи (в архиве)

| Защита C | Независимый отказ или отдельный тест |
|---|---|
| `renewed` при смене эпохи | Для запроса с watch вторую смену исключает `old.epoch == slot.initial_epoch` в `allows_initial_put_refresh`. Для старого пути после `ReadIndexMode::Refresh` без watch `allow_refresh` выключен. Обновление маршрута под доказательством в `prepare` уже находится за границей первоначального callback. |
| `prior` в `allows_initial_put` | `observe_put_entry` отзывает watch с `different_effect` при изменении собственного префикса в фазе `Watching`. Затем независимая проверка фазы `Watching` отказывает. Ветка штатного применения ожидаемого эффекта также меняет фазу. |
| Состав голосующих в `allows_initial_put` | `observe_put_configuration` очищает прежние watch, когда один из концов выходит из голосующих. Новый watch на уже пониженном learner может пережить чужой Start. `plan027_initial_refresh_rejects_a_watch_registered_on_a_learner` показывает, что в этом случае проверка состава нужна для отказа до выдачи разрешения. Прогон порчи (в архиве) |
| `placement` в `allows_initial_put` | При регистрации проверяются роли, roster и отсутствие своей активной задачи. `observe_put_entry` отзывает watch при Start для своей партиции, её promotion или repair и при изменении сохранённых ролей вследствие membership. Для несовместимого roster обнуляются все watch. После этого проверки authority, token или фазы прекращают повтор. |
| Лидер в `check(&view, Some(leader))` | Повторная авторизация в `prepare` останавливает установку, но происходит после отправки ReadIndex. `plan027_route_refresh_refuses_newly_learned_leader_before_second_read` выбирает маршрут до того, как владелец узнаёт лидера в том же term. С порчей сервер отправляет лишний ReadIndex до последующего отказа. Прогон порчи (в архиве) |

Все четыре целевые порчи A, B и C компилировались, провалили профильные тесты и восстановлены побайтно. Защиты C сохранены.

## Локальные команды и результаты

`CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_BUILD_JOBS=4`. У Cargo использован `--locked` для сборок и проверок зависимостей. У тестовых процессов использован `--test-threads=1`. Прогоны `--lib` ограничены именованными фильтрами.

| Команда | Результат |
|---|---|
| `cargo +1.94.0 test --locked -p hydracache-server --no-default-features --lib -- plan019_ plan020_ plan022_ plan027_ --test-threads=1` | 183 passed. Журнал (в архиве) |
| `cargo +1.94.0 test --locked -p hydracache-server --no-default-features --features od7-read-trace --lib -- plan019_ plan020_ plan022_ plan027_ --nocapture --test-threads=1` | 203 passed. Три строки захвата совпадают с добавленными строками JSONL. Журнал (в архиве) |
| `cargo +1.94.0 test --locked -p hydracache-cluster-raft --no-default-features --lib -- plan027_ --nocapture --test-threads=1` | 29 passed. Журнал (в архиве) |
| `cargo +1.94.0 test --locked -p hydracache-cluster-raft --no-default-features --features od7-read-trace --lib -- plan027_ --test-threads=1` | 35 passed. Журнал (в архиве) |
| `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- read_index_trace::tests --nocapture --test-threads=1` | По 53 passed для текущих строк (в архиве), архива 027.5a из 10 строк (в архиве) и архива 027.5b1 из 24 строк (в архиве) |
| `cargo +1.94.0 clippy --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- -D warnings` | Пройдено с адаптером M3. Журнал (в архиве) |
| `cargo +1.94.0 clippy --locked -p hydracache-server -p hydracache-cluster-raft --no-default-features --all-targets -- -D warnings` | Пройдено. Журнал (в архиве) |
| Та же команда Clippy с `--features od7-read-trace` перед `-- -D warnings` | Пройдено. Журнал (в архиве) |
| `cargo +1.94.0 fmt -p hydracache-server -p hydracache-cluster-raft -- --check` | Пройдено. Журнал (в архиве) |
| `git diff --check` | Пройдено |

Для исходного M3 использовалась та же команда Cargo, что и для итогового, с фильтром `plan027_m3_round3_`. Обе исходные регрессии упали ожидаемо. Перед тестами применялось форматирование двух пакетов через `cargo +1.94.0 fmt -p hydracache-server -p hydracache-cluster-raft`. Для доказательства A, B и C в приложенных журналах приведены команды запуска одного теста и результат подмены. Все запуски Cargo выполнялись по одному.

## Независимая проверка

1. Повторить две серверные команды из таблицы и проверить `plan027_initial_refresh_*`, `plan020_refresh_then_confirmation` и независимые `plan027_tester_*`. К серверной команде с трассой можно добавить `--nocapture` и сравнить строки `PLAN027_INITIAL_M3` с тремя новыми строками фикстуры. Случайные идентификаторы контекстов зависят от прогона.
2. Запустить M3 с фильтром `plan027_m3_round3_` для новых регрессий или `read_index_trace::tests` для всей проверки трасс. Для архивного повтора `PLAN027_5A_M3_FIXTURES` указывает путь относительно `crates/hydracache-server`. Источники архива 027.5a находятся в `027.5a/developer/m3-server-fixtures.jsonl`, для 027.5b1 объединены `027.5b/b1/developer/m3-captured.jsonl` и `027.5b/b1/round2/server-rows.jsonl` относительно плана OD7.
3. На Windows для M3 использован существующий `windows_replay_adapter` из `027.5b/b2/a/developer/checks.py`. Он временно открывает парсер для тестовой сборки. После прогонов исходники адаптера сверены побайтно. Команды для повторной порчи указаны в журнале каждой порчи вместе с хэшем восстановленного файла.

Полный прогон, Linux и живой многопользовательский вывод остаются за пользователем. Локальный тест с двумя писателями проверяет формат диагностических данных. Для оценки частоты задержек потребуется живой прогон.

