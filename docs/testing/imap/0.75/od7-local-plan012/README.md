# PLAN-012 · Reproducing the PUT path during member departure

26 December 2026 · [Plan](../../../../plans/0.75/PLAN-012.md) · [Decision](../od7-read-refusal-analysis.md#plan012-evidence) · [Previous checks](../od7-local-plan011/README.md)

## Inputs

Use Linux with Rust 1.94.0, locked offline dependencies and the code commit accompanying this report. Base revision `cd54591697072b3746daad52334f30871defba3d`. The archived source tar SHA-256 is `37528a749b5135ce3bface67e1e223e8e23be8b90b085f82d25dfa9d1a903f4b`. The base checks ran before applying the source changes. The test-only notification and strict time policy from PLAN-011 stay off in process runs.

## Local checks

```bash
export CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0 CARGO_BUILD_JOBS=4
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --lib plan012_ -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib  plan012_ -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib  plan011_ -- --nocapture --test-threads=1
cargo +1.94.0 test --offline --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib imap_owner_read::initial_put_read_index_tests:: -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --lib put_progress_ -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --test read_index_075 -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --test plan006_put -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib
cargo +1.94.0 test --locked --offline -p hydracache-server --lib
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --test plan006_put --test read_index_075
cargo +1.94.0 test --locked --offline -p hydracache-server --test imap_read_barrier_075
cargo +1.94.0 test --locked --offline -p hydracache-client-hc2 --test reconnect_repair
cargo +1.94.0 test --offline --locked -p hydracache-server --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1
cargo +1.94.0 clippy --locked --offline -p hydracache-cluster-raft --lib --tests --features od7-read-trace,sled-log-store,test-failpoints -- -D warnings && cargo +1.94.0 clippy --locked --offline -p hydracache-server --lib --tests --features od7-read-trace -- -D warnings
```

## Local processes

Use a second isolated copy. Only this copy needs the [passive image observer](../od7-local-plan004/observer.patch). Normalize the two files named by the patch and the patch itself to LF. Preserve the environment above, remove inherited M3 overrides and run the test executable built by the following command.

```bash
patch --batch --fuzz=0 -p1 < docs/testing/imap/0.75/od7-local-plan004/observer.patch
cargo +1.94.0 test --offline --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1
export HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1
export HYDRACACHE_M3_IMAGE_SHA256=9715eb677ce1ef40453f61b6357056c6e157bbbdc40fcb1caf464ebe0c621efd HYDRACACHE_M3_IMAGE_BYTES=296056
: "${HYDRACACHE_M3_DIR:?select a fresh absolute evidence directory}"
: "${HYDRACACHE_M3_WRITERS:?set the count for a single group}"
"${M3_TEST_EXE:?use the test executable reported by Cargo}" imap_m3::imap_m3_drain_diagnostic --exact --ignored --nocapture
```

Check the fixed local ports and space before and after each group. The recorded checks required more than 3,072 MiB for each of the host and guest data locations and 128 MiB on the populated build volume. Preserve the 64 MiB reserve. Pin the harness and daemon hashes from the accepted zero-writer group. Verify the input hash and size before the administrative request. Use separate fresh processes and data for every writer count. Stop issuance at the first observed writer error and account for in-flight calls. Preserve failed attempts. Never replay a refused mutation. Confirm process exit, the manifests, checkpoint pairs and observed values before starting the next group.

## What to verify

Join the actual SDK submission to the expected owner by generation and correlation. Within that process check ReadIndex events, the ordered PUT path and the dispatch result. Compare the SDK ledger and decoded response separately. Compare the two certified image hashes, versions and reads with the SHA-256 of each candidate value, including any last call without acknowledgement. Recalculate from extracted files with the included reader. The private evidence includes filtered diagnostic lines and manifests. It does not contain process volumes or keys.


## Results

The source manifests for the 13 changed Rust files in process snapshot `a07` and final checks `a12` both hash to `2fe79abdbe8ce0e8670de45d2527910f6580d8c9221fe4af83562c12cd5843c4`. The process-only observer manifest hashes to `8d294985669e786a7a6eefd89e53ab8ff5c0dae740cb9fd959879c3812cad839`. These are manifest hashes. The executable identities from the control and four writer groups were identical.

| Executable | SHA-256 |
|---|---|
| Server | `6afc0b3c03945f3875c4cba412ab12c70f054c2e8a286a5cbb7b4ac6e2de89b7` |
| Harness | `4c68bebfe5ab8285ef42ca6e7b63ff91e71f596f213e44d240960dca1e71dd48` |

The server library passed 282 tests with tracing and 239 without, with five ignored in each. The new server subset passed five tests on each of ten additional runs with three test threads. The Raft diagnostics passed three fence cases, six progress cases and the integration suites of 17 and 18. Without tracing the integration suites passed 11 and 5. The initial ReadIndex subset passed eight, the previous paired controls three and four, the M3 subset eleven with tracing and one without. Read barrier passed four and reconnect repair five. These sets overlap. Clippy passed for the recorded configurations. Formatting was checked on the changed files.

The earlier `sv03` and `lint03` failed on an outdated test call. `sv04` caught an incomplete intermediate overlay without the test module. `lint05` rejected a manual async wrapper. Keep those failures alongside the corrected builds. The process control exited 0 and all four writer runs exited 101. See the [outcome table](../od7-read-refusal-analysis.md#plan012-evidence). These failures remain part of the result.

From the extracted evidence directory, use a writable copy for the reader, which regenerates `live.json`.

```bash
python3 -B recount-live.py z12 z12=0 oneA=1 twoA=2 twoB=2 oneB=1
```

All 36 manifest entries matched. The independent recount matched 45 ReadIndex, owner and dispatch records, and 40 checkpoint digests against the corresponding member audit records. Line numbers refer to the unfiltered source logs. Match the filtered records by member, generation, correlation, type, order and payload. The archive retains hashes of binaries, not executable files. The process evidence establishes no restart guarantee.

Private set `od7-m3-plan012-075-20261226-0347`, `measurements/checks.zip`, 228 entries. SHA-256 `1a746c3d407c65ef785621d7e6abd1983fe6a0f623288f2193f7f4f58832d9e8`. The archive contains the commands, overlays, intermediate checks, five attempts, reader and recounts.
