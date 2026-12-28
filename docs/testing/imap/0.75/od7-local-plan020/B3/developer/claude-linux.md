# PLAN-020 B3 · передача Claude

База B3 — `456aa812fee166613dcba0cd29c17a7faa753118`. Запуски последовательные и локальные.
Брать исходники из итогового diff B3. Сверить SHA-256 перед первым зелёным запуском.
Для красного прогона нужен чистый Linux checkout этой базы, для проверок B3 — дерево с
изменениями B3 и отдельный Linux target. На Windows модуль процессного теста исключён в
`crates/hydracache-server/tests/support/imap_m3.rs`. Живой M3 в рамках B3 не запускать.

## Красный прогон старого валидатора

В Linux checkout базы скопировать [патч теста](01-old-validator-test.patch) в
`docs/testing/imap/0.75/od7-local-plan020/B3/developer/`. Из корня этого checkout:

```bash
set -e
evidence=docs/testing/imap/0.75/od7-local-plan020/B3
export CARGO_INCREMENTAL=0 CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_BUILD_JOBS=4
export CARGO_TARGET_DIR=target/plan020-b3-linux
unset HYDRACACHE_RUN_DAEMON_PROCESS_E2E
git rev-parse HEAD
git apply --check "$evidence/developer/01-old-validator-test.patch"
git apply "$evidence/developer/01-old-validator-test.patch"
mkdir -p "$evidence/claude"
rc=0
cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean::read_index_trace::tests::plan020_baseline_confirmation_chain --exact --nocapture --test-threads=1 > "$evidence/claude/01-red.log" 2>&1 || rc=$?
printf 'exit=%s\n' "$rc" >> "$evidence/claude/01-red.log"
test "$rc" -eq 101
grep -F 'Err("invalid_put_path_order")' "$evidence/claude/01-red.log"
```

Ожидается один упавший тест, `exit=101`, `Err("invalid_put_path_order")` на переходе от
`epoch_changed_exact@6` к `confirmed_after_epoch_change@7`. Проверить причину в логе.
Ошибка сборки, пустая выборка или ошибка среды не являются красным доказательством.

## Проверки дерева B3

В дереве B3 из корня:

```bash
set -e
evidence=docs/testing/imap/0.75/od7-local-plan020/B3
export CARGO_INCREMENTAL=0 CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_BUILD_JOBS=4
export CARGO_TARGET_DIR=target/plan020-b3-linux
unset HYDRACACHE_RUN_DAEMON_PROCESS_E2E
git rev-parse HEAD
sha256sum -c "$evidence/files.sha256"
rustc +1.94.0 -Vv
cargo +1.94.0 -V
mkdir -p "$evidence/claude"

run_b3() {
  log=$1
  shift
  printf '%s\n' "$*" > "$evidence/claude/$log"
  command_exit=0
  "$@" >> "$evidence/claude/$log" 2>&1 || command_exit=$?
  printf 'exit=%s\n' "$command_exit" >> "$evidence/claude/$log"
  return "$command_exit"
}

run_b3 02-green.log cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean::read_index_trace::tests::plan020_trace_accepts_confirmation_after_refresh --exact --nocapture --test-threads=1
run_b3 03-mixed.log cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean::read_index_trace::tests::plan020_trace_rejects_mixed_proofs --exact --nocapture --test-threads=1
run_b3 04-missing-late.log cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean::read_index_trace::tests::plan020_trace_rejects_missing_or_late_evidence --exact --nocapture --test-threads=1
run_b3 05-validator.log cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1
run_b3 06-server-traces.log cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- plan020_confirmation_trace_records_attempts --nocapture --test-threads=1
run_b3 07-clippy.log cargo +1.94.0 clippy --locked -p hydracache-cluster-raft -p hydracache-server --all-targets -- -D warnings
run_b3 08-clippy-all.log cargo +1.94.0 clippy --locked -p hydracache-cluster-raft -p hydracache-server --all-targets --all-features -- -D warnings
run_b3 09-raft.log cargo +1.94.0 test --locked -p hydracache-cluster-raft -- --test-threads=1
run_b3 10-raft-trace.log cargo +1.94.0 test --locked -p hydracache-cluster-raft --features od7-read-trace -- --test-threads=1
run_b3 11-server.log cargo +1.94.0 test --locked -p hydracache-server --lib -- --test-threads=1
run_b3 12-server-trace.log cargo +1.94.0 test --locked -p hydracache-server --features od7-read-trace --lib -- --test-threads=1
run_b3 13-barrier-topology.log cargo +1.94.0 test --locked -p hydracache-server --test imap_read_barrier_075 --test imap_partition_topology_075 -- --test-threads=1
run_b3 14-sdk-reconnect.log cargo +1.94.0 test --locked -p hydracache-client-hc2 --test reconnect_repair -- --test-threads=1
```

## Входы и независимая сверка

- [server-traces.jsonl](server-traces.jsonl) содержит шесть записей из управляемых серверных
  тестов. Для каждой есть реальные строки ReadIndex и итоговый путь владельца. Тестовый
  Raft использует номера 1–3, а в ролях трасса сохраняет хеш логического ID. Логи HC/2
  и SDK для этих вызовов отсутствуют, поскольку тест входит через backend.
- `confirmation_rows` в
  `crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs` создаёт полный вход
  reconciliation, включая два writer slot с совпадающим correlation, отдельное поколение
  каждого клиента, HC/2 mutation/OK/Never и отметку получения SDK. Прямой refresh идёт
  из эпохи 4 в 5, первая попытка в 7 отбрасывается, вторая в 8 подтверждает P@5. Предел
  по времени проверяется в наносекундах. Этот же тест проверяет отказ до выдачи контекста
  и вариант с двумя резервами отдельно от clean.
- [corrupted-traces.jsonl](corrupted-traces.jsonl) содержит по одной порче на копию
  серверного примера. В тестах reconciliation с теми же классами порч ожидаются
  `complete=false` и конкретная причина. При сравнении проверить, что неправильный
  резерв, старый echo, прежний term с другим лидером, лишний ReadIndex или позднее решение
  не проходят из-за совпадения остальных полей.
- Для независимой проверки tester может менять по одному полю в `confirmation_rows`,
  переставить, убрать и повторить по одной строке, затем подменить контекст между двумя
  writer slot. Сверить отчёт `complete`, HC/2, SDK, Never и отсутствие SDK receipt при
  локальном таймауте. Повторить один и два резерва. Затем сопоставить результаты с
  указанными хешами и отдельно записать, что M3, OD-7, W10i и I5 открыты.
