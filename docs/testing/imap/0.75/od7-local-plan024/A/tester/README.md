# ??????????? ???????? PLAN-024 A1 ? A2

**??????? ? ???????.** ??? ?????? PLAN-024 ??????. ??????? ???????? A2 ??? ????? ?????? ?????? ??????? ?? ???????? ?????: ????? ?????? 16 ????? ?????????? ????????? ?? ???????? ?? `Start`. ????????? ???????? ???????? ??? ???? ??????? ??? ??????? ?? ????? ? ???????????. ???????? ?????????? A1 ????? ????????? ?????? Raft-???????? ??? ????? ????????.

## ??????????? ?????? ? ???????

- ????? `docs/0.75-od7-latency-budget`, HEAD `2dc73b64065506f3acf64aeaf06c2a8a128d32b5` ? ??????????????? ??????? ?? ????? ??????. ?? ? ????? ??????? ??? ????? SHA-256 ?? [A/code.sha256](../code.sha256), HEAD, ???????? ? `Cargo.lock`. ????????????? ? [code-before.sha256](code-before.sha256), [code-after.sha256](code-after.sha256) ? [exits.log](exits.log).
- Windows, Cargo `1.94.0 (85eff7c80 2026-01-15)`, rustc `1.94.0 (4a4ef493e 2026-03-02)`. ??????????????? ??????????? ??????? ??? `hydracache-server --lib` ? `--locked` ? `--test-threads=1`. ??? ???? ???????? ?????? `CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`, `CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_BUILD_JOBS=4`.
- ?????? ???????????? ???????????? `target`. ????????? ????? ?? Windows ??? ??????????? ??????? ????????? 25 ???. WSL ???????? ?????? ?????? ?????????????, ??????????? Linux-???????? ? ???? ???????? ???.
- ??? ?????? ??????? ????????? ?????? ??????? ?????????, ??????? ?? ????????? ????????? ? ???? ???????. ??? PLAN-024 ????????? ??? ?????? ??????. ?????? ????????? ?????? ?? ??????? Cargo, ????????? ??????? ?????? ? ???????? ????????? libtest. ??? ?????? ??????? ????????????? `hydracache-server`. ???????????? ?????????? ????????????? ??????? ?? ?????? Cargo ? `target/debug/.fingerprint`.

- `default`, features `[]`, `target/debug/deps/hydracache_server-93468c5a418663c6.exe`, SHA-256 `cc8e82b35c373c10a2087f7a4af069762a1cf02cfacbde05a6774176d8486815`.
- `trace`, features `["od7-read-trace"]`, `target/debug/deps/hydracache_server-0f2a5a6646e7655a.exe`, SHA-256 `f927e86207919258837788ef9c39c0810cd904593c4d0f78b41e68715ba266d5`.

## ??????? ? ??????????

??? 16 ?????? ??????????? ? ????? 0. ? 14 ???????? ???????? ????????? 236 ?????? ? ?????? ???? ?????? (117 ? 119), ??? ??????. ? ?????? ?????? ????????? ??? 9 ?????? PLAN-024. libtest ?? ??????? ?? ???????????? ??????. ??? ??????? `replica_snapshot` ????? ? ?????? ??? **NOT_RUN**. ????? ??????????????? ????????? ? ?????????? ???????.

| ??????? | ??? ?????? | ??????? | ?????? | ????? | ???????????? | ????????????? | ?????? | ?????? |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |
| `cargo +1.94.0 test --locked -p hydracache-server --lib plan024_ -- --test-threads=1` | 0 | 9 | 9 | 0 | 0 | 367 | PASS | [default-plan024_.log](default-plan024_.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib plan022_ -- --test-threads=1` | 0 | 58 | 58 | 0 | 0 | 318 | PASS | [default-plan022_.log](default-plan022_.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib plan020_ -- --test-threads=1` | 0 | 33 | 33 | 0 | 0 | 343 | PASS | [default-plan020_.log](default-plan020_.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib plan019_ -- --test-threads=1` | 0 | 10 | 10 | 0 | 0 | 366 | PASS | [default-plan019_.log](default-plan019_.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib partition_recovery -- --test-threads=1` | 0 | 1 | 1 | 0 | 0 | 375 | PASS | [default-partition_recovery.log](default-partition_recovery.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib primary_policy -- --test-threads=1` | 0 | 1 | 1 | 0 | 0 | 375 | PASS | [default-primary_policy.log](default-primary_policy.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib imap_ops -- --test-threads=1` | 0 | 5 | 5 | 0 | 0 | 371 | PASS | [default-imap_ops.log](default-imap_ops.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib replica_snapshot -- --test-threads=1` | 0 | 0 | 0 | 0 | 0 | 376 | NOT_RUN | [default-replica_snapshot.log](default-replica_snapshot.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace plan024_ -- --test-threads=1` | 0 | 9 | 9 | 0 | 0 | 452 | PASS | [trace-plan024_.log](trace-plan024_.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace plan022_ -- --test-threads=1` | 0 | 59 | 59 | 0 | 0 | 402 | PASS | [trace-plan022_.log](trace-plan022_.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace plan020_ -- --test-threads=1` | 0 | 33 | 33 | 0 | 0 | 428 | PASS | [trace-plan020_.log](trace-plan020_.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace plan019_ -- --test-threads=1` | 0 | 11 | 11 | 0 | 0 | 450 | PASS | [trace-plan019_.log](trace-plan019_.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace partition_recovery -- --test-threads=1` | 0 | 1 | 1 | 0 | 0 | 460 | PASS | [trace-partition_recovery.log](trace-partition_recovery.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace primary_policy -- --test-threads=1` | 0 | 1 | 1 | 0 | 0 | 460 | PASS | [trace-primary_policy.log](trace-primary_policy.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace imap_ops -- --test-threads=1` | 0 | 5 | 5 | 0 | 0 | 456 | PASS | [trace-imap_ops.log](trace-imap_ops.log) |
| `cargo +1.94.0 test --locked -p hydracache-server --lib --features od7-read-trace replica_snapshot -- --test-threads=1` | 0 | 0 | 0 | 0 | 0 | 461 | NOT_RUN | [trace-replica_snapshot.log](trace-replica_snapshot.log) |

## Критерии A1 и A2

Номера строк относятся к шести файлам из [манифеста A](../code.sha256). Для каждого сценария с PASS результат подтверждён запуском в обеих конфигурациях.

| Критерий | Результат | Ожидание и наблюдение |
| --- | --- | --- |
| A1. Readiness при нечитаемом состоянии переноса | PASS | Ожидались `ready=false` и `StoreRecoveryIncomplete`. Тест получает их для четырёх вариантов повреждённой записи, до и после переоткрытия Sled. Контроль получает `Ready` без переноса и `TransferIncomplete` при читаемом активном переносе. |
| A1. Клиентские PUT и GET | PASS | Через `ClientSurfaceDispatcher` и `ValueBackend` GET отдаёт сертифицированное `v` до и после отказа PUT. Тест сравнивает журнал и сертификат. После восстановления записи переноса тот же PUT с тем же ID возвращает `Stored` до `finish_capture`, GET возвращает `w`. |
| A1. Проход восстановления копий | PASS | При повреждённой записи `rebalance_backups` возвращает ошибку, эпоха сохраняется. Тест вызывает проход непосредственно. |
| A1. Сверка готовности Raft в исходном расписании §5.1 | НЕ ПРОВЕРЕНО | `Survivor::evidence` передаёт `Some((epoch, true))` вместо сравнения `applied_index` и `commit_index`. В тесте начальное состояние одной Raft-ноды с тремя записями участников, а сравнение индексов явно отсутствует. |
| A2. P перед Q и Q перед P, повторные проходы | PASS | При повреждении P и отказе владельца Q получает новую роль, P сохраняет старого владельца, строка P становится `CatchingUp`. После завершения Q ещё два прохода возвращают ошибку без смены эпохи. |
| A2. Лимит 16, локальное повреждение | PASS | При 3 повреждённых и 17 исправных кандидатах тест получает волны из 16 и 1 исправных целей. При повреждении всех трёх кандидатов эпоха и отсутствие волны сохраняются. |
| A2. Ошибка чтения среди просмотренных кандидатов | PASS | В обеих перестановках двух партиций инъекция в `read_meta_bytes` останавливает проход до `Start`, хотя соседние метаданные читаются. После снятия инъекции оба кандидата переходят в новую роль. |
| A2. Ошибка чтения после заполнения волны | FAIL | В заявленном общем отказе чтения проход должен завершиться до `Start`. Статически установлено, что кандидат после 16 покрытых целей уже не проверяется. Проход может открыть волну из 16 и вернуть `Ok`. Сценарий ниже. |
| A2. Маркер незавершённой установки после переоткрытия | PASS | Сохранённый `INSTALLING` распознаётся декодером. Тест закрывает и переоткрывает тот же каталог, затем поднимает Q и сохраняет владельца P. |
| A2. Уже начатая волна | PASS | Повреждение головы после `Start` и недоступность источника планового вывода удерживают волну до явного `Cancel` в Raft. В варианте с повреждением проверяется также переход ошибки на вторую задачу после завершения первой. После отмены исправные партиции восстанавливаются. |
| Перезапуск | PASS | Для A1, порядков A2 и маркера `INSTALLING` закрывается объект реплики и снова открывается тот же каталог через `ValueReplica::open` и `ValueJournal::open`. Raft остаётся в памяти, перезапуск процесса относится к непроверенному. |

Новые расписания находятся в [imap_partition_damage_tests.rs](../../../../../../../crates/hydracache-server/src/imap_partition_damage_tests.rs#L253). Общий путь клиентских запросов виден в [Fixture](../../../../../../../crates/hydracache-server/src/imap_value_plane_tests.rs#L416).

## Изменение поведения и проблемы с расписанием

- На исправном узле с согласованным состоянием, читаемым журналом и доступными копиями readiness остаётся `Ready`. Для уже движущихся партиций или пониженной готовности теперь тоже выполняется чтение и декодирование `repair-source`. Ранее оно было после проверок числа копий, отставания и `moving`, поэтому часть проходов обходилась без чтения. При ошибке записи переноса `StoreRecoveryIncomplete` получает приоритет над этими причинами. Ошибка `peek` также выводит локальную строку с сертификатом в `CatchingUp` перед проверкой недоступности копий и движения. Влияние дополнительного чтения на задержку не измерялось. [imap_value_plane.rs](../../../../../../../crates/hydracache-server/src/imap_value_plane.rs#L400)
- При живом владельце выбор кандидатов завершает обработку партиции до чтения журнала. На исправном резерве во время отказа владельца `certified_coverage` использует те же чтение, декодирование и `covers`, что и старый `load().covers()`. Отсутствующие метаданные и отставший префикс исключают кандидата. Если порча локальна для другой партиции, теперь исправная цель может попасть в `Start`, а проход вернёт ошибку после успешной подачи волны. Ошибка прохода при автоматическом вызове отбрасывается, текущие клиенты не получают её напрямую. Изменения штатных путей GET/PUT, форматов, команд Raft и интервалов в diff отсутствуют. [imap_primary_policy.rs](../../../../../../../crates/hydracache-server/src/imap_primary_policy.rs#L151), [imap_value_journal.rs](../../../../../../../crates/hydracache-server/src/imap_value_journal.rs#L645), [grid_host.rs](../../../../../../../crates/hydracache-server/src/grid_host.rs#L3449)
- **Воспроизведение границы по коду.** В расписании `plan024_a2_failed_store_read_promotes_nothing` использовать 17 подходящих партиций с общим отказавшим владельцем и покрытым префиксом на резерве. Инъекцию чтения назначить 17-й по возрастанию ID, первые 16 читаются. Ожидание для критерия «отказ чтения прекращает проход до Start» — ошибка и отсутствие волны. Фактический путь — `break` в начале 17-й итерации, затем `submit_primary_wave` для первых 16. Перенос инъекции на 16-ю позицию приводит к `Err` до `Start`. Текущее расписание с двумя партициями проверяет только этот второй класс. Вывод статический. Успех `Start` сам по себе не подтверждает клиентский PUT или повышение партиции без последующих проверок волны. [imap_primary_policy.rs](../../../../../../../crates/hydracache-server/src/imap_primary_policy.rs#L154)
- В сценарии гибели источника планового вывода представление об отказе уже задано при первом проходе после программного `Start`. Динамический переход от отвечающего источника к отказавшему между тиками не проверялся. Оба расписания с активной волной проверяют ручную отмену через API. Автоматический прогресс без отмены здесь не предусмотрен, это ограничение описано в A/README и отнесено к PLAN-026. [imap_partition_damage_tests.rs](../../../../../../../crates/hydracache-server/src/imap_partition_damage_tests.rs#L467)

## Что осталось непроверенным

- Повтор красных сборок со старыми файлами. По исходным журналам A проверены фактические сводки 3/9, 5/9 и 1/9 падений. Эти запуски не входят в независимые итоги. Подмена исходников для сверки не проводилась. [Старая readiness](../claude-3/red-old-readiness.log), [старое восстановление](../claude-3/red-old-recovery.log), [ранняя правка](../claude-3/red-first-version.log)
- Физический сбой диска, отдельный отказ чтения самого `repair-source` на уровне Sled, падение процесса, настоящий перезапуск хоста с Raft и процессные испытания. Инъекция отказа чтения синтетическая. Повреждение записей и переоткрытие используют реальный локальный Sled, участники и транспорт тестовые.
- `publication_unconfirmed` и смена поколения публикации проходят через `Err` в `read_meta_bytes`, который прерывает выбор просмотренных кандидатов. Отдельное расписание для параллельной установки и для публикации после набора 16 целей отсутствует. Тест постоянного `INSTALLING` покрывает другую ветку, ошибку декодирования одного маркера после переоткрытия. [imap_value_journal.rs](../../../../../../../crates/hydracache-server/src/imap_value_journal.rs#L674), [imap_value_view.rs](../../../../../../../crates/hydracache-server/src/imap_value_view.rs#L246)
- Клиентские запросы к повреждённой партиции и к повышенной соседней партиции в самих расписаниях A2. A2 проверяет назначение владельца и состояние строки, A1 проверяет исходы клиента. Критерии A3 и замер задержек вне поручения.

## ????? ????????????

[exits.log](exits.log) ???????? ???? ? ???????? ???? 16 ??????. [files.sha256](files.sha256) ???????? ???? ??????, ??????? ??????, ???????? ????????? ???????, ??????? ????? ? ???????? ???????. ????????? ????????? ?????? ?????????????? ?????????? ?? ?????? ? ???? ??????.
