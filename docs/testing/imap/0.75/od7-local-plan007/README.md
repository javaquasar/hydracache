# PLAN-007 · Local evidence and replay

[Decision](../od7-read-refusal-analysis.md#plan007-evidence) · [Plan](../../../../plans/0.75/PLAN-007.md) · [Next checks](../od7-h3-fixture-and-h2-process-plan.md#plan007-method)

## Reproduction

Use a fresh checkout with the reviewed changes or extract the clean baseline `491cb5e7655bbda95cb35b0d211a2244c9902970` and overlay the ten paths under `a08/` in the checks archive. For the latter, verify `a08.sha256` from the source root before building. The saved source bytes may include CRLF. Each recorded snapshot was copied into the isolated source tree and checked before its commands. The separate build directory reused the preceding Cargo cache under Ubuntu WSL. Use installed Rust 1.94.0 with the locked dependencies available offline.

```bash
export CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0 CARGO_BUILD_JOBS=4
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --test plan006_put -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib plan007_ -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib imap_owner_read::initial_put_read_index_tests:: -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --test plan006_put --test read_index_075
cargo +1.94.0 test --locked --offline -p hydracache-server --test imap_read_barrier_075
cargo +1.94.0 test --locked --offline -p hydracache-server --lib
cargo +1.94.0 test --locked --offline -p hydracache-client-hc2 --test reconnect_repair exhaustion_and_unsafe_mutation_fail_loud_without_hidden_replay
```

See `commands.json` for the recorded commands for a07 and a08, including strict Clippy and scoped rustfmt. Run identifiers differ from the plan number. Only the test module `imap_put_probe_tests.rs` changed between these two copies. It is compiled only for tests with `od7-read-trace`. The final copy removed an unnecessary clone in a role assertion and added the pending-image refusal after leadership transfer.

| Log | Result and scope |
|---|---|
| control | Two PLAN-006 server controls passed on the base |
| p07 | 10 Raft tests with tracing, including the leader append controls |
| normal07 | 5 default proposal tests and 11 ReadIndex tests |
| int08 / ri08 | 9 PLAN-007 server tests and 8 initial ReadIndex tests |
| trace08 / server07 | 257 passed with tracing and 237 by default, 5 ignored in each |
| barrier07 / sdk07 | 4 read barrier tests and one selected SDK no-hidden-replay regression |
| fmt08 / lint08 | 10 files formatted, diagnostic Raft test and server library/tests passed Clippy with warnings denied |

The subsets overlap. The earlier red logs are retained. The first Raft build had an ambiguous byte comparison (p01). The first integrated compile held a mutable fixture borrow through future destruction (int03). The a07 lint rejected a clone in the role check. All three diagnostics were addressed. The earlier 256-test trace run predates the new leader refusal. Use `status.txt` for every exit code and `recount.json` alongside the primary logs. No crash, deployment, recovery campaign or throughput claim follows from these local orderings.

## Preserved files

Archive identifier `od7-m3-plan007-075-20261226-0205`. The measurements ZIP contains 99 files, including intermediate snapshots and failed logs. Both archives were read back from NAS and checked by SHA-256. The review package is separate from the measurements.

| File | SHA-256 |
|---|---|
| baseline/source.tar | `b15b450880734c2004c99ab88ea92c286bb1fafe4bbf485097dcf1c87e17eae5` |
| measurements/checks.zip | `5ed98fe0a1a691a53f13aaedacd279e7345cf32511ad0abbb614849cc1ee2248` |
