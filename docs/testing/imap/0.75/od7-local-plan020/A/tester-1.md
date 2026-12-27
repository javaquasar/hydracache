# PLAN-020, шаг A1: отчёт tester

**ЭТАП НЕ ПРОШЁЛ.** Функциональный критерий K1 выполнен. Проверка форматирования завершилась с кодом `1`.

Проверил HEAD `a6ee08982` с незакоммиченным исправлением A1. SHA-256 диффа `crates` и нового тестового файла совпал с `00-diff.sha256` до и после прогонов.

| Проверка | Результат | Лог |
|---|---|---|
| Расхождение до правки и его причина | **PASS.** Во всех четырёх вариантах один ID занял два подтверждённых индекса. При восстановлении `MemberUpsert` возвращал `x:g1`, а `NodeLeft` удалял `x:g2`. В обоих случаях терялись префикс P и волна Start. В HEAD материализация выполнялась до проверки ID. | [Разбор исходного лога](tester/04-baseline-audit.log) |
| Чувствительность регрессии | **PASS.** Тот же тест до правки зафиксировал 16 расхождений при повторном открытии и завершился с кодом `101`. Проведена сверка сохранённого прогона и его входных файлов. | [Прогон до правки](developer/02-baseline.log) |
| Оба `plan020_`, обычная сборка | **PASS.** Первый прогон и 10 повторов, 22 из 22 тестов. | [Пересчёт](tester/06-default-recount.log) |
| Оба `plan020_`, `od7-read-trace` | **PASS.** Первый прогон и 10 повторов, 22 из 22 тестов. | [Пересчёт](tester/08-trace-recount.log) |
| Состояние после восстановления | **PASS.** Совпали 352 сравнения из журнала, 352 из `HCMETA01` с хвостом, 176 из экспорта и 88 для `commit > applied` через Ready до выборов. Экспорт с дубликатом ID отклонялся. Команды с новым ID применялись один раз. | [Сводка по первичным строкам](tester/09-final-recount.log) |
| Raft с `sled-log-store` | **PASS.** `proposal_idempotency` 3/3, `durable_recovery_corpus` 4/4, `snapshot_apply` 4/4. | [Лог Cargo](tester/raft-sled.log) |
| Форматирование | **FAIL.** `rustfmt` требует переносов в вызове `applied_command_ids.insert`. | [Лог проверки](tester/fmt.log) |

Итого после правки **55 запусков тестов, 55 успешных, 0 пропущенных из запрошенных**. Сборки шли последовательно в существующем `target`. Префиксы в A1 синтетические и проверяют состояние Raft. Исходники и тесты оставлены без правок. A2 и A3 вне проверки.

Команды тестов:

```powershell
cargo +1.94.0 test --locked --offline -p hydracache-server --lib -- plan020_ --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --lib --features od7-read-trace -- plan020_ --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features sled-log-store --test proposal_idempotency --test durable_recovery_corpus --test snapshot_apply -- --test-threads=1
```

**Воспроизведение дефекта.** Выполнить `cargo +1.94.0 fmt -p hydracache-server -p hydracache-cluster-raft -- --check`. Ожидается код `0`, фактически код `1` и один блок отличий. [lib.rs](../../../../../../crates/hydracache-cluster-raft/src/lib.rs:1805)
