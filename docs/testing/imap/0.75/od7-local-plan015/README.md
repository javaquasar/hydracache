# PLAN-015 local replay

[Plan](../../../../plans/0.75/PLAN-015.md) · [Results](../od7-read-refusal-analysis.md#plan015-evidence) · [Two owners](../../../../../crates/hydracache-server/src/imap_put_start_race_tests.rs) · [Admission](../../../../../crates/hydracache-server/src/imap_put_start_pause_tests.rs) · [Competing starts](../../../../../crates/hydracache-server/src/imap_put_start_competing_tests.rs)

The evidence set `od7-m3-plan015-075-20261226-01` contains the baseline at `0e18cf4969ea6e1f40b61696823893b642258d83`, measurements and reviewed changes. Check the SHA-256 manifests before extraction. The baseline source tar hashes to `d8de650208062a1c12d89ef105423fc799e7cbc11fb8eadcb42319dbe70a810c`. The 79-file measurements ZIP hashes to `f78a628e23d5c5624f9c433477c0dcc12539cb42aa967c49bd6a2b9c7ff53a0a`.

Use Linux, Rust 1.94.0 and the locked offline dependencies. From the repository root with the five reviewed test files, or a fresh extraction of the source tar with a05 overlaid, run

```sh
export CARGO_INCREMENTAL=0 CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_BUILD_JOBS=6
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib plan015_ -- --nocapture --test-threads=1
```

The feature enables test modules. No production cluster or credentials are needed. Read extended.log for the 23 observation lines and repeat05.log for ten additional repetitions with three test threads. The 11 passing tests **characterize existing behavior**, including two cases returning the winning task to the wrong caller. A correct fix should replace those expectations with the strict check below.

## Compare the same strict assertions on two implementations

In two **separate disposable extractions**, start with baseline plus a05. Copy only `guard5/crates/hydracache-server/src/imap_put_start_competing_tests.rs` to its corresponding source path in each extraction. Check before5.sha256 in the first. In the second also overlay `guard5/crates/hydracache-server/src/imap_value_primary.rs`, then check after5.sha256. The equivalent candidate.patch is provided for inspection. Do not apply it on top of the overlay. Run the same command above in both copies. Keep failures.

| Source | Expected observation |
|---|---|
| Baseline with strict assertions | red.log, exit 101, 9 passed, two losing callers incorrectly received Ok |
| Isolated candidate with identical assertions | green.log, exit 0, 11 passed, winners and singletons succeed, both losers receive a conflict |
| Both | Removal at index 6 followed by Start at 7. Matching a task does not fence an old submission |

## Audit trail

- commands.json, status.txt, recount.json and each snapshot manifest identify sources and commands. The first compilation failed on ambiguous byte conversion. a02 was an exploratory inversion of owner roles. guard is its isolated pilot. The baseline implementation was restored before a03.
- a03 corrected the roles and extended the refusal cases. format03 found module order differences. a04 fixed formatting and placed the acknowledged leader PUT immediately before the follower prefix. Its trace run covered 298 tests. The ordinary suite, Raft integrations, read barriers, clean M3 harness and reconnect checks used this tree.
- a05 added the post-submit configuration and synthetic missing-image controls. trace05 covered 300 tests. Strict runs used the separate guard5 experiment described above. No guard overlay belongs to the reviewed production sources.
- Tokio's virtual time governs the admission tests. The packet expiry control explicitly changes the wall-clock expiry of a separate copy. No inference about wall-time cost, persistent recovery, mixed builds or process-level M3 follows.
