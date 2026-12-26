# PLAN-013 · Reproducing ordered publication tests

26 December 2026 · [Plan](../../../../plans/0.75/PLAN-013.md) · [Decision](../od7-read-refusal-analysis.md#plan013-evidence) · [Previous process series](../od7-local-plan012/README.md)

## Inputs

Linux, Rust 1.94.0, locked offline dependencies. Base `b8eda8ea915ae7c2f489e402881ce117cdb0f9d6`, workspace package hydracache-server 0.74.1 on the 0.75 release branch. Source tar SHA-256 `74d09b1e091974654719e0ff71bd5711bd27bf3276c739fd6a6be6dc2d5904df`. The first export failed at filter startup. Only the complete second export was used. Run the four controls on the base, then apply the five Rust files from the companion test commit or the private a03 snapshot. Its SHA-256 manifest hashes to `e2ed6a22cbc173574300154a80414849b46c56157e402530ac0402e1c57b28c9`. Check the **source contents** against the manifest, taking care to preserve LF. No test requires a live daemon cluster, process observer patch or remote environment.

## Commands

From the repository root in an isolated copy with a populated Cargo cache, use the same environment for both revisions.

```bash
export CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0 CARGO_BUILD_JOBS=4
# Base
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib  plan012_ -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib imap_owner_read::initial_put_read_index_tests:: -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib  plan011_ -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib  plan010_ -- --nocapture --test-threads=1
# After adding the five test files or changes
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib  plan013_ -- --nocapture --test-threads=1
cargo +1.94.0 clippy --locked --offline -p hydracache-server --lib --tests --features od7-read-trace -- -D warnings
rustfmt +1.94.0 --edition 2021 --config skip_children=true --check crates/hydracache-server/src/imap_put_probe_tests.rs crates/hydracache-server/src/imap_put_admission_tests.rs crates/hydracache-server/src/imap_put_poll_tests.rs crates/hydracache-server/src/imap_put_drain_order_tests.rs crates/hydracache-server/src/imap_put_two_owners_tests.rs
for trial in {1..10}; do cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib  plan013_ -- --test-threads=3 || exit 1;done
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib
cargo +1.94.0 test --locked --offline -p hydracache-server --lib
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --test read_index_075 -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --test plan006_put -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-server --test imap_read_barrier_075
cargo +1.94.0 test --offline --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-client-hc2 --test reconnect_repair
cargo +1.94.0 clippy --locked --offline -p hydracache-server --lib --tests -- -D warnings
```

## Interpretation

- [Publication order](../../../../../crates/hydracache-server/src/imap_put_drain_order_tests.rs) has 20 rows and 8 interruptions. The ordinary owner path runs at each cut. The fixture controls the publication, using Start for a different partition. Check the exact branch, certified version, installations including the seed, indices on all voters, epoch and remaining scripted budget. Cases with different roles start at different indices.
- [Two owners](../../../../../crates/hydracache-server/src/imap_put_two_owners_tests.rs) has four schedules on two reverse placements. The early applied case ends at versions 1 and 1 even though B returned an error. Read the assertions and the schedule together.
- [Admission](../../../../../crates/hydracache-server/src/imap_put_admission_tests.rs) has four logged examples. The cancellation, expiry and simultaneous grant check is assertion-only. The lock represents a single cooperating ingress. Dropping the owner future after forwarding releases its permit before the held packet reaches the leader.
- The seven tests passed ten additional times with three threads. The server library passed 289 with tracing and 239 without, with five ignored in each. Traced Raft ReadIndex and PUT suites passed 17 and 18, the read barrier 4, M3 validation 11 and reconnect repair 5. Both server Clippy runs and formatting on the five files passed. Counts overlap.

## Evidence

Private set `od7-m3-plan013-075-20261226-0412`. The baseline contains the original source and status. The measurements archive `checks.zip` contains 47 files, SHA-256 `1279ca790e9092ac10a131022277f8353488848d86c504eed4947b20d2e42a44`. It includes the three intermediate and final overlays (a01 through a03), commands, results, reader and manifests. From an extracted copy run `python3 -B recount.py` with assertions enabled. It checks all 36 final observation lines, the two unguarded late controls and eight guarded observations. Confirm the individual test summaries in the logs as well. The samples are deterministic schedules, unsuitable for calculating throughput, p99, failure rates or a release pass.
