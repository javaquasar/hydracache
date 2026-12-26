# PLAN-011 local reproduction · 26 December 2026

[Plan](../../../../plans/0.75/PLAN-011.md) · [Decision](../od7-read-refusal-analysis.md#plan011-evidence) · [Earlier characterization](../od7-local-plan010/README.md)

## Provenance

Use a fresh checkout containing the PLAN-011 code changes, Linux, Rust 1.94.0 and the locked dependencies. The preserved baseline is `ae1f92bc9f36f04bc51e27b29e9b3587f1eb35dc`. Its source archive SHA-256 is `97df748694c5e1326fae49d0a1c12ea35ba8a0e50e4a804523eddada7c0fe0d6`. The 13 files of the final overlay `a11` are byte-identical to `a08` used for process diagnostics. Only the process copy additionally used the [PLAN-004 observer](../od7-local-plan004/observer.patch). No refusal overlay was applied.

The private evidence set `od7-m3-plan011-075-20261226-0323` contains the baseline and `checks.zip` with 216 entries, SHA-256 `98a4890b22b24439dbbd343490965c5707b1b29375a571f23074df92bf544633`. It includes source overlays, hash lists, intermediate failures, logs, commands, process manifests, selected raw stage and ReadIndex lines, writer attempts, timelines, SDK fields and an offline reader. It excludes process data volumes and private key material. Compare the archived `live.json` with the output of `python3 recount-live.py` in a disposable extracted copy. The reader validates the per-run manifests, correlates raw records, verifies deterministic value hashes and compares each active writer's two checkpoint digests.

## Checks without the observer patch

```bash
export CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0 CARGO_BUILD_JOBS=4
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib  plan011_ -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib  plan010_ -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --lib put_progress_ -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib imap_owner_read::initial_put_read_index_tests:: -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --test read_index_075 -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --test plan006_put -- --nocapture --test-threads=1
cargo +1.94.0 test --offline --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib
cargo +1.94.0 test --locked --offline -p hydracache-server --lib
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --test plan006_put --test read_index_075
cargo +1.94.0 test --locked --offline -p hydracache-server --test imap_read_barrier_075
cargo +1.94.0 test --locked --offline -p hydracache-client-hc2 --test reconnect_repair
cargo +1.94.0 test --offline --locked -p hydracache-server --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1
```

The focused checks passed 3, 4, 6, 8, 17, 18 and 5 tests respectively. The three PLAN-011 tests passed in ten further three-thread runs. The diagnostic and ordinary server library runs passed 277 and 239, respectively, with five ignored in each. The two ordinary Raft targets passed 5 and 11. Read barriers passed 4, SDK repair 5 and the ordinary M3 writer stop test 1. Filters overlap. Do not sum the counts. The diagnostic server and Raft Clippy checks with warnings denied and the file-scoped formatter passed. See `commands.json` and `status.txt`. A partial intermediate server overlay missed its new import. An early broad Raft lint encountered unused imports in persistent_log without the storage features. A server lint caught an unnecessary lifetime, subsequently removed. The final Raft lint includes sled-log-store and test-failpoints. All these logs are preserved.

HC/2 log field `applied` denotes a positive response. Verify installation separately. The live process fixture cannot enable the task-local strict or notification policy. The tests use a direct replica proof and an injected absent image. They do not measure transport cost, failure after a remote echo, restart or delivery to a client.

## Short process reproduction

Use a separate fresh Linux source copy. Normalize the two files touched by the patch and the patch itself to LF. Check the twelve fixed loopback ports from imap_m3_clean.rs, three fresh member directories, independent data and build capacity and the 64 MiB reserve. The recorded preflight additionally required more than 3,072 MiB for local data and for the host copy and more than 128 MiB on the already populated build volume. Recheck after each attempt. Keep the environment exports above and remove stale M3 overrides from the launch environment.

```bash
patch --batch --fuzz=0 -p1 < docs/testing/imap/0.75/od7-local-plan004/observer.patch
cargo +1.94.0 test --offline --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1
export HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1
export HYDRACACHE_M3_IMAGE_SHA256=9715eb677ce1ef40453f61b6357056c6e157bbbdc40fcb1caf464ebe0c621efd HYDRACACHE_M3_IMAGE_BYTES=296056
# Select one fresh absolute evidence directory and a single writer count per invocation.
: "${HYDRACACHE_M3_DIR:?set a fresh directory}" "${HYDRACACHE_M3_WRITERS:?set 0 then 1 then 2}"
cargo +1.94.0 test --offline --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::imap_m3_drain_diagnostic --exact --ignored --nocapture
```

The recorded runs invoked the test executable directly after the focused tests. Recheck both binary hashes and the input image before the next separate invocation. Final daemon SHA-256 `f89685cfc1aeccd24164bde43dd7f69a43bbb921b13bf8e7a503adbf2721dc10`, harness `c26a0e6926ee2d24216d4fb905d7516dfa8f3664e3af50a33c6a1d8f66b96043`. Preserve the first failure and all in-flight calls. Stop on mismatched binaries, input, lost acknowledged data, unresolved process ownership or inadequate reserve. Verify the manifest and stop issuing within each failed attempt. Never replay a refused mutation.

| Directory | Direct test exit | Evidence |
| --- | --- | --- |
| w0 | 0 | Preliminary zero-writer control, a07 |
| z08 | 0 | Final zero-writer control, a08 |
| one08 | 101 | 9 acknowledgements and one refusal, prior value observed |
| two08 | 101 | 2 refusals, both values observed. 417 matching reads of those values, 4 read timeouts |

A complete ReadIndex join and identical replica hashes do not turn either failed attempt into a clean departure. Missing owner identity, unobserved runtime failure or incomplete stage evidence block attribution. Use [the validator](../../../../../crates/hydracache-server/tests/support/imap_m3_read_index_trace.rs) to distinguish decoded errors, successful responses and local timeouts. Neither old logs nor elapsed time alone establish the refusal branch.
