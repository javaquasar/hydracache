# PLAN-008 · Local evidence and replay

[Decision](../od7-read-refusal-analysis.md#plan008-evidence) · [Plan](../../../../plans/0.75/PLAN-008.md) · [Next checks](../od7-h3-fixture-and-h2-process-plan.md#plan008-method)

## Inputs

Use a fresh checkout with the reviewed tests or extract the LF baseline `efecc2418df9825378db246100b74c0a8777e1e1` and overlay the eight paths in `a08/` from the measurements ZIP. Verify the latter against `a08.sha256` before compiling. The two offline reader files are [prepare.py](prepare.py) and [votes.rs](votes.rs), preserved as `prepare02.py` and `votes02.rs` in the ZIP. Existing Cargo artifacts were reused under Ubuntu WSL with the Rust 1.94.0 toolchain. The Cargo.lock hash is the LF hash of the tracked file. No dependency change was needed.

## Archive reconstruction

Use the [PLAN-005 measurements](../od7-local-plan005/README.md) directory containing the original measurements ZIP and cold-volumes tarball as `input`. Use a new directory for the disposable stores, as opening sled may write to them. Never open the original volumes. Run in an isolated checkout with the evidence files available and the locked dependencies already cached.

```bash
set -eu
d=docs/testing/imap/0.75/od7-local-plan008
export CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0 CARGO_BUILD_JOBS=4
export PLAN008_COLD="$(mktemp -d)/cold"
python3 -B "$d/prepare.py" "$input" "$PLAN008_COLD"
test ! -e crates/hydracache-cluster-raft/tests/plan008_votes.rs
cp "$d/votes.rs" crates/hydracache-cluster-raft/tests/plan008_votes.rs
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features sled-log-store --test plan008_votes -- --nocapture
```

This is a fixed historical check. It requires the two pinned hashes, the five refusal records and the slot 1 vote in term 1 on every copy. The initial votes-only read is in `votes.log`. Use `cold02.log` and `votes02.log` for the final reconstruction. The reader matches predecessor, digest, version, epoch and wave placement through each refusal index on every voter. The leader flag compares the owner with the elected slot. It does not sample a live role. The counter named other skips unrelated partitions' prefix entries. It cannot prove adjacency.

## Local tests

```bash
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib  plan008_ -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib plan007_ -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib imap_owner_read::initial_put_read_index_tests:: -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --test plan006_put -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-client-hc2 --test reconnect_repair
cargo +1.94.0 test --locked --offline -p hydracache-client-hc2 --lib -- --nocapture --test-threads=1
```

See `commands.json` for the full suite including Clippy, rustfmt and the repeated module. `status.txt` records all exit codes and `recount.json` retains the decoded totals and observations. Results overlap.

| Logs | Result |
|---|---|
| control | 9 PLAN-007 server tests passed on the base |
| int08 / ctl08 / ri08 | 8 PLAN-008, 9 PLAN-007 and 8 initial ReadIndex tests passed |
| trace08 / server08 | 265 and 239 passed, respectively, with 5 ignored in each |
| repeat08 | 10 consecutive passes of 11 proposal tests on three test threads |
| p08 / barrier08 | 10 Raft and 4 read barrier tests passed |
| sdk08 / repair08 | 19 SDK unit tests and 5 reconnect integration tests passed |
| fmt08 / lint08 | Formatting passed on the eight overlay files. Server and SDK Clippy passed with warnings denied |

The first integrated attempt reached commit 8 before the expected pre-quorum observation at 7. A late initial heartbeat could also flush the proposal. The fixture now collects the initial heartbeats to both peers before returning quorum evidence to the write. The pre-quorum assertion was retained. The earlier Clippy failures flagged an unnecessary conversion before expect. The ZIP retains the failed attempts.

Two isolated fault controls used a06, byte-identical to a08. To repeat, apply only the changed line from one stored diff in a separate disposable copy. In `owner-off.diff` omit the observer's local pending check and run the test selected by `plan008_leader_rechecks`. In `backup-off.diff` disable just the backup journal coverage guard and run `plan008_leader_rejects_missing`. Use the same feature and test arguments as int08. Both must fail at the intended assertion. The observed false positives were index 8 after pending replacement and an echo from the empty image. The source checksums were verified after restoration. Neither fault edit is part of the checkout.

## Preserved files

Archive identifier `od7-m3-plan008-075-20261226-0222`. The measurements ZIP contains 91 files. Both files below were verified by reading them back from NAS. These two files exclude the separate review package and Git bundle.

| File | SHA-256 |
|---|---|
| baseline/source.tar | `4b6f1a9d448fd3a6f8d6f0b84d1303fc841c6c963dadce761fcf1b80383a2c1b` |
| measurements/checks.zip | `0e3109220bd67f9be4678d372fdb7b68ff2c13456ff7b3dcaed24c669bdfbc5c` |
