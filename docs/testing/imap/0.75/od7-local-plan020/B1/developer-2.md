# PLAN-020, этап B1: отчёт девелопера, вторая версия

Исправил все шесть замечаний B1.

1. `begin_confirmation` расходует кандидата при первом вызове, включая `Busy`. В [plan020_put.rs](../../../../../../crates/hydracache-cluster-raft/tests/plan020_put.rs:162) тест занимает 256 запросов, освобождает один слот, проверяет отказ старому кандидату и подтверждение с новым. **Мутация:** запретить повтор только при `context.is_some()`.
2. В `plan020_active_suffix_and_cancel` свободная `p` во второй позиции волны отклоняется до `Cancel`.
3. В `plan020_noop_commands_preserve_continuity` в `previous` подставляется текущий digest. **Мутация:** заменить `checked_add` на `wrapping_add` при применении `CommitValuePrefix`.
4. В `plan020_authority_and_snapshot_fences` перед каждой конфигурационной записью создаётся живая регистрация. Отзыв проверяется сразу после применения, включая вход в joint и выход. **Мутация:** пропустить `clear_put_watches()` для любой из трёх записей. Для проверки только выхода пропустить его при `change.leave_joint()`.
5. В `plan020_proof_is_bound_to_attempt` новый кандидат получает старый proof того же runtime с совпадающим контекстом. **Мутация:** убрать сравнение номеров из `PutAttempt::matches`.
6. В [put_continuity.rs](../../../../../../crates/hydracache-cluster-raft/src/put_continuity.rs:1154) оба `MutexGuard` ограничены блоками, два лишних `.into()` убраны.

`cargo +1.94.0 fmt -p hydracache-cluster-raft` завершился с кодом 0. `git apply --reverse --check` и сверка SHA-256 прошли. Сборку, тесты, Clippy и мутации оставил Claude.

[Diff поверх исходной реализации B1](developer-2/fixes.patch) · [SHA256SUMS](developer-2/SHA256SUMS)
