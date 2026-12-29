# PLAN-027.1 · Отчёт developer

Исходный HEAD `293a890981fb0400338c48bc6f58c02d28e7e88e`. Windows `10.0.26200.0`, Rust и Cargo `1.94.0`. Команды выполнялись последовательно с `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_BUILD_JOBS=4`. Поведение PUT и ответы сервера сохранены. Продолжение писателей M3 включается в диагностическом профиле `od7-read-trace`, как и новые свидетельства Raft и сервера.

## Доработка по ревью

| Пункт | Проверка |
|---|---|
| K2, занятый слот | Другой guard удерживает слот до конца PUT. Точный сертификат в новой эпохе, `missing_watch` и отсутствие регистрации проверяются в одной записи `PUT_PATH`. |
| K2, повторно использованный pending | Отменённый вызов оставляет pending. Повторный PUT предлагает тот же сертификат и освобождает свой guard к моменту предложения. После применения точного сертификата и смены эпохи `PUT_PATH` сохраняет регистрацию и причину `reused_pending`. |
| K2, `Start(q) → P` | `PUT_PATH` содержит `epoch_changed_without_exact`, регистрацию в исходной эпохе и отзыв `epoch_before_effect` на индексе `Start(q)`. До исправления в двух тестах отсутствовала регистрация, а тест повторного pending получил `missing_watch`. [Исходный прогон](review-before.log) |
| K1, Route | `read_index/completed` содержит term и эпоху F. Следуют `prepare/route_epoch_refused` и ноль установок. |
| K1, Flush | `local_flush/durable`, затем `local_authority/refused` с признаком смены эпохи. Вызов `ReplicaApply` отсутствует. |
| K1, ACK | Точный ACK сверяется с версией, адресатом и сертификатом отправленного Apply. `proposal/refused` фиксирует смену E до допуска предложения. |
| K1, Configuration | Тот же контроль точного ACK и границы предложения. В срезе отказа прежние term и E, а `configuration_changed` подтверждает смену K. |
| P2, предел писателей | `hit_attempt_limit` фиксируется при записи результата попытки 8192. Тест исчерпывает кооперативный бюджет на последнем ответе и завершает POST в момент уступки исполнения. Контроль завершает POST перед ответом. Без feature отдельный тест проверяет остановку обоих писателей и сохранение результата операции в полёте. |

В `crates/hydracache-server/src/imap_value_plane.rs` ссылка на диагностический объект сохраняется сразу после получения watch, а фильтр помечает исключение повторного образа. Отдельная проверка подтверждает наличие входящей регистрации в `PUT_PATH` при раннем `partition_busy`. Порядок проверок PUT и время освобождения guard сохранены. В `crates/hydracache-server/src/imap_put_path.rs` причина кандидата сериализуется только во внешнем `continuity.candidate_refusal`. В `crates/hydracache-cluster-raft/src/put_continuity.rs` ошибки после входа в отправку имеют исход `possibly_submitted`. Фильтр совместного commit в `crates/hydracache-server/src/imap_put_continuation_tests.rs` использует `.recv(1)`.

В тесте чувствительности менялись только диагностические причины. Для Route использовался `deadline_expired`, для Flush — `image_unverified`, а для отказа предложения менялись местами признаки смены E и K. Четыре проверки упали на свидетельствах, код `101`. [Команда, падения и проверка восстановления файлов](review-k1-sensitivity.log)

Тесты писателей дополнительно проверены на Windows во временной цели `plan027_review_writers_tmp` с теми же `run_writer`, константами и тестами из `crates/hydracache-server/tests/support/imap_m3_clean.rs`. Для сборки временной цели понадобилось включить `hex_digest` из `crates/hydracache-server/tests/hc2_daemon_process.rs`. При старом порядке вычисления лимита тест уступки исполнения упал, три остальных теста с feature прошли. На исправлении прошли четыре теста с feature и один без feature. Временная цель удалена. [Команды и результаты](review-writers-windows.log)

Исправленный красный патч применён к копии исходного HEAD. Проверки Route, Flush, ACK и Configuration подтвердили границы и причины отказов перед проверкой ожидаемого будущего ответа. На исходном HEAD точное совпадение ACK проверяется по данным фикстуры и событию `backup/confirmed`, так как подробный список ACK добавляется в `PUT_PATH` на этапе 027.1. Windows-прогон дал 13 ожидаемых падений и код `101`. Отдельный патч истории проверен на применимость поверх красного. [Красный патч](../red/expected-behavior.patch), [прогон](../red/review-server-red.log), [проверка патчей](../red/review-patch-check.log)

### Итоговые проверки Windows

| Пакет | `plan027_` без feature | `plan027_` с `od7-read-trace` |
|---|---:|---:|
| `hydracache-cluster-raft` | 0 тестов под фильтром | 4 прошли |
| `hydracache-server` | 8 прошли | 15 прошли |

Прошли `fmt -- --check`, `check --locked --all-targets` с feature и без, а также `clippy --locked --all-targets --all-features -- -D warnings` для обоих пакетов. В default-профиле Clippy Server с `--all-targets` и Clippy Raft с `--lib` прошли. Дополнительный Clippy Raft с `--all-targets` остановился на прежних неиспользуемых импортах `ClusterNodeId`, `RaftMetadataCommand` и `HardState` в `crates/hydracache-cluster-raft/tests/persistent_log.rs`. Windows-извлечение тестов писателей проверяет цикл и два расписания предела. Сборку штатного Linux-стенда, живой POST и красную проверку истории оставили для Linux. [Точные команды и результаты](review-windows.log)

`changes.patch` проходит `git apply --check` на исходном HEAD и `git apply --reverse --check` в рабочем дереве. Обновлены [исходные входы](baseline.sha256), [итоговые входы](final-inputs.sha256) и [манифест артефактов](../SHA256SUMS). [Проверка diff и патча](review-scope.log)

Исходная копия для красного прогона осталась в `.tmp/plan027-review-red`. Автоматическая проверка заблокировала её удаление по политике выполнения команд.

## Изменения

| Файл | Изменение |
|---|---|
| `crates/hydracache-cluster-raft/src/put_continuity.rs` | Регистрация и причины отказа, фаза наблюдения, первое необратимое основание отзыва, граница допуска предложения, переход эпохи и причина отсутствия кандидата. Guard сохраняет свидетельство после удаления слота. Добавлены проверки собственного `Start`, поколения резерва, обратного перехода и границы предложения. |
| `crates/hydracache-cluster-raft/src/read_index_diagnostics.rs` | Срез term, leader, E, K, applied, commit и индекса события под блокировкой Raft. |
| `crates/hydracache-cluster-raft/src/lib.rs` | Именованные причины очистки наблюдений на прежних границах применения конфигурации, установки снимка и восстановления. |
| `crates/hydracache-cluster-raft/src/od7_epoch_trace.rs` | При `HYDRACACHE_M3_EPOCH` отдельные строки `HYDRACACHE_M3_PUT_RAFT`. У конфигурации есть старый и новый состав. У применения префикса есть полный `P`, предыдущий и итоговый сертификаты, индекс и term записи. Строка эффекта производится и при отсутствии наблюдения. Действующая строка `HYDRACACHE_M3_EPOCH` сохранена. |
| `crates/hydracache-server/src/imap_put_path.rs`, `crates/hydracache-server/src/imap_value_plane.rs`, `crates/hydracache-server/src/imap_put_confirmation.rs` | Терминальный путь содержит причину отсутствия кандидата, состояние watch с момента получения, SHA-256 образа при наблюдаемом подтверждении, точные ACK и остаток срока. Исходный `proof_context` и отдельные контексты подтверждения сохранены. |
| `crates/hydracache-server/src/imap_put_confirmation_tests.rs`, `crates/hydracache-server/src/imap_put_continuation_tests.rs` | Три runtime, управляемые порядки предложений, реальный отстающий резерв, оба порядка вывода для владельца-leader и владельца-follower. Характеристические проверки текущих отказов имеют имена `plan027_current_*`. Утверждения будущего поведения вынесены в красный патч. |
| `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs` | Чтение новых необязательных полей `PUT_PATH`. Прежние правила валидатора сохранены. |
| `crates/hydracache-server/tests/support/imap_m3_clean.rs` | Диагностический писатель продолжает со свежим `seq` после ошибки до конца POST или прежнего лимита. Первая ошибка остаётся причиной провала прогона. Уже выданные операции и их корреляции сохраняются. Проверяются последовательность, неперекрытие, digest и уникальность наблюдаемых корреляций. Тесты покрывают продолжение записи, сохранение результатов, границу лимита и остановку без feature. |

## Красные проверки до ревью

Два Windows-прогона выполнены до подключения диагностики. В первом было 9 падений. Две проверки резерва остановились внутри фикстуры, потому что `.to(3)` без выбранного узла перехватил все сообщения. В повторе фильтр ограничен получателем 3. Все 12 проверок выполнили своё расписание и упали на проверяемом исходе. Обе команды завершились с кодом `101`. Команда `cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan027_ --nocapture --test-threads=1`. [Первый прогон](../red/server-red.log), [повтор](../red/server-red-controlled.log), [патч](../red/expected-behavior.patch), [проверка применимости патчей](../red/patch-check.log).

| Тест из плана | Фактическая причина падения или пропуск |
|---|---|
| `plan027_trace_distinguishes_missing_watch_and_revocation` | В обеих трассах отсутствует `continuity.candidate_refusal`. Первое сравнение получает `null` вместо `missing_watch`. |
| `plan027_trace_records_configuration_revocation_before_candidate` | `confirmations` пуст. Поле `continuity.revocation.reason` отсутствует, получено `null` вместо `configuration_changed`. |
| `plan027_start_before_prefix_reinstalls_once` | `P → Start(q)` вернул `Stored`. При `Start(q) → P` один реальный ACK покрыл записи 7–8, на трёх runtime остался `R₀`, на обеих копиях остался pending M, клиент получил `ambiguous`. Нового предложения не было. |
| `plan027_epoch_after_local_flush` | В flush-hook применён `Start(q)`. Владелец сохранил один локальный образ, у резерва нет ни установки, ни ACK. Проверка полномочий после flush вернула `ambiguous`. |
| `plan027_epoch_after_exact_ack` | Резерв подготовил точный ACK в E. Тест применил E+1 перед освобождением ACK. Владелец получил точный ACK, а fence предложения отклонил запись с `ambiguous`. |
| `plan027_configuration_before_first_proposal` | Точный ACK сохранился. Applied и commit продвинулись на конфигурационной записи при E=3, после чего предложение было отклонено с `ambiguous`. |
| `plan027_five_disjoint_transitions` | `P → Start(q)` выдержал пять переходов и вернул `Stored`. При `Start(q) → P` префикс не стал действительным, после пяти переходов остался `R₀` и получен `ambiguous`. |
| `plan027_route_advanced_before_initial_issue` | Маршрут передан с E=3. Первый ReadIndex и prepare работают в F=4. Prepare возвращает `before_apply`, счётчик локальных установок равен 0. Охвачен прямой вызов `write_at_proven`. |
| `plan027_exact_leave_then_remove_voter` | При обоих положениях владельца term=2, точный P применён на индексе 7, `NodeLeft` и ConfChange довели cut до 9. У ответа `ambiguous` пустой `confirmations`. |
| `plan027_exact_remove_voter_then_leave` | При обоих положениях владельца ConfChange применён при прежней эпохе, `NodeLeft` продвинул E до 4, точный P остался на месте. Ответ `ambiguous`, `confirmations` пуст. |
| `plan027_backup_one_epoch_behind_before_apply` | Владелец в E=4, `applied/commit=6/6`. Резервный runtime в E=3, `applied/commit=5/5`. Вызов `ReplicaApply` для M@4 состоялся, установка на резерве и ACK отсутствуют, владелец вернул `ambiguous`. |
| `plan027_backup_one_epoch_behind_before_reinstall` | Владелец продвинулся до E=4 во время flush, резерв остался в E=3. Исходный fence прервал запись до `ReplicaApply`. Отдельное расписание ожидания готовности внутри будущей переустановки на этом этапе недостижимо. |
| `plan027_writers_continue_after_unknown` | Linux. Тест сохранён в красном патче, результат запуска неизвестен. |
| `plan027_writers_keep_first_error_and_inflight_at_post_completion` | Linux. Второй тест вместо `first_writer_error_stops_both_after_inflight`, сохранён в красном патче. Результат запуска неизвестен. |
| `plan027_history_accepts_applied_unknown` | Linux. Отдельный красный патч выделяет фактический выбор ожидаемой версии и значения из `audit_after` и подаёт синтетический случай с уже применённой неизвестной записью. Применимость проверена. Запуск и проверка физической истории остаются открыты. [Патч](../red/history-applied-unknown.patch) |

Точная причина исторического вызова `two1` не установлена. Сырой архив с корреляцией писателя 2 `seq=144`, первоначального доказательства, индекса 332 и терминального ответа недоступен в рабочем дереве. [Историческая сводка](../../../od7-local-m3-20261228/README.md)

В контролируемой трассе владелец 2 теряет watch в фазе `applied` под term 2. При порядке `NodeLeft → ConfChange` отзыв записан на индексе 9 в E=4, при обратном порядке на индексе 8 в E=3. Это относится как к владельцу-follower с лидером 3, так и к владельцу-leader 2. Следующая строка для того же владельца показывает применение конфигурации с новым K, равным индексу отзыва. Среди строк применения в этом файле 96 эффективных и 6 недействительных. Случай физически повторённой команды проверяется отдельным Raft-тестом. [Управляемая трасса Windows](windows-controlled-trace.log)

## Проверки Windows до ревью

Исходный HEAD, версии инструментов и проверка применимости `observer.patch` сохранены в журнале. SHA-256 `Cargo.lock`, `latency-budget.json` и `observer.patch` совпали до и после. `changes.patch` включает новый модуль тестов. Обратная проверка применения прошла. [Исходное окружение](baseline.log), [входные SHA-256](baseline.sha256), [итоговые SHA-256](final-inputs.sha256), [патч](changes.patch), [границы diff](scope.log)

| Команда или профиль | Результат |
|---|---|
| Raft `test --lib`, G1 без feature | 24 passed, код `0`. [Команда и журнал](raft-default.log) |
| Raft `test --lib`, G1 с `od7-read-trace` | 38 passed, код `0`. [Команда и журнал](raft-trace-verified.log) |
| Raft `--test plan020_put --test read_index_075 --test plan006_put`, оба профиля | 18 passed без feature, 37 passed с feature. Оба кода `0`. [Без feature](raft-integration-default.log), [с feature](raft-integration-trace.log) |
| Server `test --lib`, G3 без feature | 122 passed, код `0`. [Команда и журнал](server-default-verified.log) |
| Server `test --lib`, G3 с `od7-read-trace` | 131 passed, код `0`. [Команда и журнал](server-trace-verified.log) |
| Server `test --lib`, G3 с `od7-read-trace`, PLAN-005–013 и PLAN-015–018 | 101 passed, код `0`. [Команда и журнал](server-trace-regression.log) |
| Server `plan027_` из собранного Windows test binary с `HYDRACACHE_M3_EPOCH=plan027-windows` | 13 passed, код `0`. [Команда и журнал](windows-controlled-trace.log) |
| G6 `cargo +1.94.0 fmt -p hydracache-cluster-raft -p hydracache-server -- --check` | Код `0`. [Журнал](fmt-check.log) |
| G6 `check --locked --all-targets`, оба пакета | Оба кода `0`. [Без feature](check-default.log), [с feature](check-trace.log) |
| G6 `clippy --locked --all-targets --all-features -- -D warnings`, по одному пакету | Оба кода `0`. [Raft](clippy-raft.log), [Server](clippy-server.log) |
| `git diff --check HEAD` по области G6 и отдельно для нового файла | Замечаний нет. [Журнал](scope.log) |

В промежуточном Raft-прогоне тест ошибочно использовал тот же digest. Дедупликация по `command_id` остановила второе предложение до записи в Raft, поэтому тест увидел две строки эффекта вместо трёх. Для недействительного предложения задан другой digest. В промежуточной сборке Server сопоставлялись `ReplicaApply::epoch()` типа `u64` и `snapshot.epoch` типа `ClusterEpoch`. Сравнение исправлено на числовую эпоху. [Промежуточный Raft](raft-trace-final.log), [промежуточный Server с feature](server-trace-final.log), [промежуточный Server без feature](server-default.log)

Одним прогоном проверены три точечные подмены. Отключение сохранения причины при очистке ConfChange дало `null` вместо `configuration_changed`. Подмена истечения срока дала `missing_watch` вместо `deadline_expired`. Подмена результата применения дала `effective` вместо `ineffective`. Три ожидаемых падения, код `101`, SHA-256 трёх файлов после восстановления совпали с исходными для данной проверки. Профильные тесты выше запущены на восстановленных входах. [Чувствительность](sensitivity.log), [восстановление](sensitivity-restoration.log)

## Linux и независимая проверка

Команды выполняются последовательно из корня выделенной копии. Windows не собирает цели `imap_m3::clean` и её валидатор. Для проверки итогового diff выполнить блок ниже.

```bash
export CARGO_INCREMENTAL=0 CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_BUILD_JOBS=4
cargo +1.94.0 test --locked -p hydracache-server --test hc2_daemon_process -- plan027_writers_ --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- plan027_writers_ --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1
cargo +1.94.0 clippy --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- -D warnings
```

Для красного прогона применить оба патча по порядку к чистой копии исходного HEAD. Пути ниже предполагают, что каталог доказательств скопирован в неё. Использовать те же переменные окружения.

```bash
git apply docs/testing/imap/0.75/od7-local-plan027/027.1/red/expected-behavior.patch
git apply docs/testing/imap/0.75/od7-local-plan027/027.1/red/history-applied-unknown.patch
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- plan027_writers_ plan027_history_accepts_applied_unknown --nocapture --test-threads=1
```

Для независимой сверки tester может сначала применить красный патч к исходному HEAD и повторить Windows-команду из журнала. На итоговых входах запустить `plan027_` для обеих библиотек с feature и без неё. В `plan027_current_joint_commit_orders` сверить, что `MsgPropose` отправлен от 2 к 1 и один ACK покрывает записи 7–8. В двух `plan027_current_exact_*` сверить `revocation.cut.index` с индексом строки конфигурации под `HYDRACACHE_M3_EPOCH=plan027-tester`. Для `ReplicaApply` независимо сверить поколение слота, фактическую эпоху backup runtime и отсутствие ACK. На стенде сверить физические индексы сертификатов с SDK по `connection_generation`, `correlation` и контексту ReadIndex.

## Границы проверки

- Для полной матрицы §8.2 ещё нужны отдельные связи ReadIndex продолжений A/B, диагностическое назначение PLAN-022 и сквозное связывание ключа и значения с каждым эффектом после отмены. Текущие строки эффекта уже независимы от watch, а digest образа в `PUT_PATH` доступен при входе в подтверждение.
- Живые серии M3, Linux-сборка и Linux-тесты не запускались. Историческая точная причина `two1` и новая серия с реальным HTTP POST остаются открыты.
