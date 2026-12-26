# PLAN-009 local evidence · 26 December 2026

[Plan](../../../../plans/0.75/PLAN-009.md) · [Decision and scope](../od7-read-refusal-analysis.md#plan009-evidence) · [Previous controls](../od7-local-plan008/README.md)

The purpose is to detect the first change of a certified value prefix inside a PUT invocation. No production success path, retry, log format or traffic profile changed. All results are local correctness checks. Timings from this setup do not estimate release latency.

## Reproduce

Use the reviewed tree or unpack the baseline and overlay the eight paths in `a09/` from the checks archive. Verify `a09.sha256` from the resulting root. Use Linux with Rust 1.94.0, locked offline dependencies and a separate build directory for each source tree. The original run used four build jobs, disabled incremental compilation and set test and dev debug information to zero. The primary tests use deterministic Raft delivery and paused Tokio time. Reopening journals uses real local files.

```sh
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --test plan006_put -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib  plan009_ -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib imap_owner_read::initial_put_read_index_tests:: -- --nocapture --test-threads=1
for trial in {1..10}; do cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib  imap_value_plane::tests::epoch_reply::probe:: -- --test-threads=3 || exit 1;done
```

Check test names, counts, stdout and exit codes. The focused run is a subset of the full suite. Do not sum those counts.

| Check | Result |
|---|---|
| Baseline PLAN-008, then PLAN-008 and PLAN-007 on the final overlay | 8, 8 and 9 passed |
| Raft diagnostic integration | 16 passed including six PLAN-009 cases |
| Server PLAN-009 | Five passed including two separate file-backed histories |
| Initial PUT ReadIndex | Eight passed |
| Diagnostic and default server libraries | 270 and 239 passed respectively, five opt-in diagnostics ignored in each |
| Default Raft PUT and ReadIndex, read barrier and SDK reconnect | 5 and 11 passed in Raft, 4 barrier and 5 reconnect tests passed |
| Three test threads | Ten runs of 16 probe tests passed each |
| Changed files and affected lint targets | rustfmt and diagnostic Clippy with warnings denied passed |

## Evidence checks

- `commands.json` indexes commands by log stem. `status.txt` records the baseline, candidate and isolated mutation checks. `preview.txt` records the preview using an earlier workspace copy. This preview shared a target directory with the control. Its server command selected **zero** tests with 270 filtered out. Exclude it. Early Clippy rejected a cloned one-element slice. The corrected copy passed both subsequent checks.
- `a01` ran four new server tests. `a02` added the deliberate owner discontinuity and corrected the lint finding. The final `a09` manifest equals `a02`. The candidate was built from the baseline archive and overlays. Commit data is checked against the tested sources. No per-invocation binary digest was captured.
- `int09.log` has 38 role/fault rows, 19 per role. One per role matches the expected index. All rows retain the ambiguous reply. Independent reads before delivery are required only for the forwarding owner. A separate injected rollback matches the earlier proposal alone. Both recovery rows report five distinct read contexts, two reopened stores and both offline copy directions. The in-memory Raft group stayed live.
- `negative.diff` disables the observer's internal first-change guards. The duplicate test still passes because the runtime filters duplicate command IDs before that hook. This is an ineffective mutation for this test. The second mutation in `adjacent.diff` substitutes the index immediately before Start. The duplicate test failed with 8 instead of 7. Both experiments ran only in the isolated candidate. `restored.sha256` and `restored2.sha256` agree with the reviewed file. All 16 Raft tests passed again in `p10.log`.
- `historical.json` records the SHA-256 values of 14 w1e files compared with the [PLAN-004 archive](../od7-local-plan004/README.md), the writer error and the completion site. The data lack a shared invocation identifier. `recount.json` keeps test counts and extracted server observations.

## Archive inventory

Set `od7-m3-plan009-075-20261226-0240`. The baseline is Git `dfc2e93ac9c31f492c64a4a8fe0f402456b903d8` with LF source content. The checks ZIP includes intermediate source overlays, failed and empty preview runs, verification output, both mutations and the final logs. The separate review package contains the two-commit delta bundle, file hashes, commit list and reviewed files. No raw archives are committed.

| Object | SHA-256 |
|---|---|
| baseline/source.tar | `fb3d954400224cc0f1533d250c429bfbf4f194b2149b6041ea1edd4df258313b` |
| measurements/checks.zip | `f5139dc1119c1f149a2f1d3079bd83d709a0e7ddc1f41840e2f4ebe84ca8c721` |
| Cargo.lock in the LF baseline | `47462d564202a1b8c30a4b6c12ee8523c5494609867b09b48a7bdd67900acd9c` |
