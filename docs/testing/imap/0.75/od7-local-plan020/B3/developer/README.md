# PLAN-020 · B3 · developer

База `456aa812fee166613dcba0cd29c17a7faa753118` в ветке `docs/0.75-od7-latency-budget`.
SHA-256 набора `b19b9f6bcea35449288872e098e5e1df7acf088f1e5dcf889b60cc45004dde36`.
[Манифест из 26 файлов](../files.sha256) · [diff B3](B3.patch) · [diff с базы плана](since-plan020-base.patch)

| Критерий | Вердикт |
|---|---|
| K12 | Серверная трасса и офлайн-сверка прошли на Windows. Официальный процессный валидатор и сверка HC/2 и SDK на Linux ожидаются. [Сервер](03c-server-new-traces.log) · [Офлайн](35-final-validator-smoke.log) · [Команды Claude](claude-linux.md) |
| K13 | Выполнено. ADR-0026, W10c/e/i, строка ошибок, отсрочка v2 и нулевой предел M3 сверены с планом и решением владельца. Основание пометки COMPAT о повторе журнала — воспроизведение этапа A. [Сверка](39-artifacts.log) |
| K14 | Локальные проверки пройдены. Полные проверки на Linux и независимые tester и reviewer ожидаются. [Выборки и коды](windows-checks.md) |

## Изменения

- `crates/hydracache-server/src/imap_put_path.rs:99` и новый
  `crates/hydracache-server/src/imap_put_confirmation_trace.rs` хранят попытки с полным P,
  prior, ACK, echo по слотам, ReadIndex и конечным срезом. Успех добавляет
  `certificate/confirmed_after_epoch_change`. Идентификаторы ролей записываются
  в числовом виде, как в наблюдении Raft.
- `crates/hydracache-server/src/imap_put_confirmation.rs:59` снимает время строгого
  решения под Raft apply lock. `crates/hydracache-cluster-raft/src/read_index.rs:527`
  предоставляет диагностические координаты proof, которые Raft сверяет под этим lock.
  `crates/hydracache-server/src/imap_value_pending.rs:96` отдаёт трассе фактический
  типизированный ACK. Входы прямого и пересланного PUT проходят через
  `crates/hydracache-server/src/imap_value_plane.rs:1475`.
- `crates/hydracache-server/src/imap_owner_read.rs:645` и
  `crates/hydracache-server/src/imap_owner_read_m3.rs:38` добавляют
  `confirmation_of` и номер попытки только для ReadIndex подтверждения.
  `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs:1157` связывает
  доказательства с начальным барьером, слотом и партицией писателя, событиями владельца,
  ответом HC/2 и получением SDK. Clean допускает один резерв. Общая грамматика покрыта
  тестом с двумя слотами.
- `crates/hydracache-server/src/imap_put_path_tests.rs:57` и фикстура в
  `crates/hydracache-server/src/imap_put_confirmation_proof_tests.rs` записывают шесть
  серверных сценариев. `imap_put_confirmation_tests.rs` и `imap_value_epoch_reply_tests.rs`
  открывают доступ к фикстуре только из серверных тестов.
- [ADR-0026](../../../../../../adr/0026-imap-put-confirmation-after-epoch-change.md)
  и `docs/adr/README.md` фиксируют принятое архитектурное решение. Нормативные
  изменения выпуска внесены в `docs/plans/V0_75_EXTENDED_IMAP_SURFACE_PLAN.md`,
  статус 020 и предел M3 — в `docs/plans/V0_75_RELEASE_READINESS.md`. В
  `docs/COMPAT.md` добавлены две пометки, об отсрочке v2 и риске повторного
  открытия v1-журнала старым бинарником.

Ссылки проверены по текущей ветке с учётом `09b05bfba`, `0f819a4b0` и `5927344d9`.
Восстановление с дедупликацией находится в `crates/hydracache-cluster-raft/src/lib.rs:1805`.
PLAN-022 снимает watch при завершении чужой оборванной записи в ветке
`PreparedWrite::Finish` в `crates/hydracache-server/src/imap_value_plane.rs:1799`.
Проверки повреждённой партиции PLAN-024 и отмены волны PLAN-026 остаются в
`crates/hydracache-server/src/imap_primary_policy.rs:413` и
`crates/hydracache-server/src/imap_value_primary.rs:184`.

## Исходное падение и результат

До правки предикат базового валидатора принял `waiting → epoch_changed_exact`
и отклонил `epoch_changed_exact → confirmed_after_epoch_change`. Отдельный
прогон исходного модуля с тем же тестом затем подтвердил
`Err("invalid_put_path_order")`, с компиляцией `exit=0` и тестом
`exit=101`, 0/1/0. Linux-репродукция подготовлена отдельным патчем.
[Предикат до правки](01-old-transition.log) · [Старый модуль](25-windows-validator-red.log)
· [Патч красного теста](01-old-validator-test.patch)

После правки новый серверный тест прошёл шесть сценариев. Офлайн-валидатор
прошёл 19 тестов, принял шесть серверных трасс и отклонил 18 независимых порч
с проверкой `complete=false` и причины. Серверные входы дополнены контрольными
записями HC/2 и SDK в офлайн-обёртке. Для согласования тестовых номеров Raft с
хешами ролей обёртка переводит только номера из фикстуры. Во время сверки было
исправлено ожидание версии ACK. У свежей мутации с сохранённым решением
`ReplicaApply` использует версию 2, что не связано со статусом команд
StartV2, PromoteV2 и CancelV2.
[Серверные примеры](server-traces.jsonl) · [Порчи](corrupted-traces.jsonl)
· [Итоговый офлайн-прогон](35-final-validator-smoke.log)

## Команды и пропуски

Использован Rust 1.94.0 для Windows MSVC и один Cargo target. Установлены
`CARGO_INCREMENTAL=0`, `CARGO_PROFILE_TEST_DEBUG=0`,
`CARGO_PROFILE_DEV_DEBUG=0`, `CARGO_BUILD_JOBS=4`.
Команды, `exit` и passed/failed/ignored приведены в таблице и журналах.
Повторены выборки A–B2, две сборки, строгий Clippy Windows обоих пакетов,
проверка форматирования и дополнительные тесты PLAN-022/024/026.
[Платформа](toolchain.log) · [Команды и результаты](windows-checks.md)

Первый запуск нового серверного теста выявил несовпадение тестового значения
с используемой фикстурой. После исправления значения тот же тест прошёл.
Начальные запуски офлайн-обёртки также выявили ошибки поиска библиотеки,
ожидания версии ACK и обработки порядка строк. Сохранены исходные попытки.
[Первый серверный прогон](03b-server-new-traces.log)
· [Сверка до исправлений](26-windows-validator-smoke.log)

Linux-процессный валидатор, полные и сетевые проверки из раздела 9 и независимое
ревью остаются обязательными для B3. Офлайн-обёртка компилирует логику
сопоставления с адаптерами типов окружения. Она не исполняет процессный стенд.
Живой M3, квалификационные прогоны, изменения режима писателей и проверка
целостности всей истории лежат за пределами B3. M3, OD-7, W10i и I5 открыты.
Предел M3 — ноль неизвестных исходов для одного и двух писателей, каждый
продолжает работу до конца вывода.

## Независимая проверка tester

Сверить `files.sha256`, затем запустить красный тест на Linux checkout базы
и зелёную выборку на diff B3. Для каждой отрицательной проверки менять ровно
одно поле или событие и проверять код причины. Сопоставить слоты, эпохи, ACK,
echo, контексты, индексы и остаток срока с ответом HC/2 и строками SDK. Отдельно
проверить локальный таймаут без получения ответа и повтор контекста между
слотами. Повторить выборки A–B2 из таблицы.
[Входы и команды](claude-linux.md)
