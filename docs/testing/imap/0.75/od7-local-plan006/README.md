# PLAN-006 · Local evidence and replay

[Decision](../od7-read-refusal-analysis.md#plan006-evidence) · [Plan](../../../../plans/0.75/PLAN-006.md) · [Next checks](../od7-h3-fixture-and-h2-process-plan.md#plan006-method)

## Inputs

Use a fresh LF checkout containing PLAN-006 or extract the baseline and overlay the nine files below `a06/` from the checks archive. Their hashes are in `a06.sha256`. The archive contains test sources and output, without Cargo targets. The original source is `7913869b92e40f441ff865a570f7935fc4a44ba5`. The runs used Ubuntu under WSL and locked offline Rust 1.94.0 dependencies. A separate local target copied the preceding build cache. Neither deployment configuration nor network contracts changed.

## Focused reproduction

```bash
export CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0 CARGO_BUILD_JOBS=4
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --test plan006_put -- --nocapture
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib plan006_ -- --nocapture
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib imap_owner_read::initial_put_read_index_tests:: -- --nocapture
```

The expected counts are 8, 2 and 8. The architecture tests use three in-memory Raft voters. The server test adds separate temporary value journals. The checks run on virtual time. They generate no external workload. The diagnostic feature exposes the Raft witnesses. Only test code on the server uses them. The real PUT still returns an ambiguous result in all three post-install branches. The pre-install helper is separate from the live one-shot path.

## Reading the evidence

| Log | Result and boundary |
|---|---|
| p06 | 8 passed. Includes a discarded proposal with a matching earlier command, compacted history, two epoch transitions and departure of a pinned backup. |
| int06 | 2 passed. A disjoint wave produced index 6. The same partition and an isolated owner produced no match. A fresh proof with the stale route left both journals unchanged. |
| ri06 | 8 passed. The replacement uses the same deadline and a different context. No third request is allowed. |
| trace06 | 248 passed, five opt-in diagnostics ignored. Includes all ten focused server tests above. |
| normal06 | Five new controls and 11 existing ReadIndex tests passed without the diagnostic feature. |
| server06, barrier06, sdk06 | 237 passed with five ignored, four barrier tests and one unsafe-retry SDK test passed. |
| fmt06, lint06 | Formatting passed. Clippy passed with warnings denied for the diagnostic Raft test and server library and tests. |

`commands.json` contains every final invocation. `status.txt` preserves previous attempts as well. The first deadline case (`refresh02`) advanced the virtual clock to within one millisecond of expiry before completing the topology change. It ended before the expected second request. The replacement controls the order of the change and timer, checks the pending state before the original expiry and bounds timer rounding. The first integrated test (`int04`) used a different fixture's default member generations against generation 1 in the three-voter group. The pre-apply rejection was correct. The final fixture derives both roles from the actual group and checks the images of both journals. Earlier passing subsets use different snapshots.

In `int06.log` concurrent output inserted a newline immediately after the first `PLAN006 disjoint=`. Recounting joined only that split field, leaving the raw file intact. Read `recount.json` alongside the primary logs. Its case tuples are disjoint wave, lost quorum, applied index, observed match and virtual microseconds remaining. Server library totals overlap the focused checks. No p99 or live success rate can be inferred.

## Preserved files

Archive identifier `od7-m3-plan006-075-20261226-0138`. The following files were verified by reading them back from NAS. The checks ZIP contains 76 files. A separate review package preserves the two commits and the exact reviewed files.

| File | SHA-256 |
|---|---|
| baseline/source.tar | `e4fb6490365c4c6bdb86c8f98243488944b95bbc44f44942a53e1d32abba7fff` |
| measurements/checks.zip | `4e4b07848b52da6d45a74ed9b8e748ababbcec3b48d83eb36e236718b6e20aae` |
