# PLAN-010 local checks · 26 December 2026

[Plan](../../../../plans/0.75/PLAN-010.md) · [Decision](../od7-read-refusal-analysis.md#plan010-evidence) · [Previous checks](../od7-local-plan009/README.md)

These are local characterization tests. The successful assertions include observations of a late positive response. They do not signify acceptance of that behavior. The owner deadline, M3 and release qualification remain open.

## Inputs and replay

Use Git baseline `fecc2115158541afeba8a1314f6d911a74305a1a` and the 16 paths in the checks archive's `a10/` overlay, or the reviewed code commit. The original source archive contains Windows line endings. Its Cargo.lock matches the Git blob after CRLF normalization. Verify `a10.sha256` on the byte-exact overlay before building. Rust 1.94.0 on Linux used four build jobs, debug information disabled in dev and test, incremental builds disabled and locked offline dependencies. Cargo reused a build directory from an earlier plan. The isolated candidate and the reviewed paths were verified separately. Use an empty target directory for an independent replay.

```sh
cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib  plan010_ -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --test plan006_put -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --test read_index_075 -- --nocapture --test-threads=1
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --lib plan010_read -- --nocapture --test-threads=1
for trial in {1..10}; do cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib  plan010_ -- --test-threads=3 || exit 1;done
```

The `commands.json` keys are log names without extensions. `status.txt` records exit codes. The snapshots a01 through a06 are partial overlays in order. The final a10 overlay is complete. It supersedes earlier results. Check actual test names and counts rather than exit status alone. No controller, process cluster or external workload is needed for these fixtures.

| Final log | Successful checks | Notes |
|---|---:|---|
| int10 | 4 | Twelve poll histories, four local HC/2 dispatch cases, four initial ReadIndex outcomes and one GET-before-PUT sequence |
| p10 | 18 | Two new tests with four role and batch observations |
| read10 | 17 | Six new integration tests |
| unit10 | 1 | Isolated and combined authority fields |
| ctl10, ri10 | 5, 8 | PLAN-009 server and earlier initial ReadIndex controls |
| trace10, server10 | 274, 239 | Five optional file-backed diagnostics ignored in each |
| normal10 | 5, 11 | Default PUT and ReadIndex integration |
| barrier10, repair10 | 4, 5 | Server read barrier and SDK reconnect |
| repeat10 | 10 × 4 | Same four focused tests, three test threads |
| fmt10, lint10 | Passed | Touched files and affected diagnostic Clippy targets with warnings denied |

The first four commands ran 40 tests, including 13 specific to PLAN-010. Full suites and repeated runs overlap those tests. Do not add them as independent cases.

## Falsification checks

- Inspect the two indices within each apply observation. Joined histories show batch-first indices 7 and 7. Separate histories show 7 and 8. Both end at 8. A single final prefix cannot distinguish the two histories.
- For each role compare PollThenStart, StartThenPoll and JointCommit. GET reads v2 in all three. Only the first gives a positive PUT response. ExpireWaiting delivers the proposal after timeout. ResumeLate deliberately stalls the writer beyond the internal deadline. DropReply uses a disconnected local result channel.
- Compare ready and pending at exactly 2,000 ms. The latter must return Unavailable without a mutation result. In the log, applied=false marks the absence of a positive response. Independent GET and the installation counts establish v2 in both cases. This fixture uses one voter, real file-backed value journals and the local HC/2 dispatcher. It does not exercise a live SDK connection.
- Join by the issued context, never by event proximity. Each observed PUT held its initial message while a separate GET finished. The two authority cancellations closed the channel. The other two cases distinguished timeout from explicit drop. In all four, the two original journal images remained unchanged. Context bytes vary on replay.

## Preserved set

Set `od7-m3-plan010-075-20261226-0305`. The baseline contains the verified source archive and initial status. An earlier incomplete archive from a failed sandboxed export was excluded from every build. Its size, hash and failure are retained in `preparation.json`. The checks ZIP includes all test logs, source overlays, verification files, invocation list and recount. The review package holds the reviewed paths, commit hashes, file hashes and Git delta bundle.

| Object | SHA-256 |
|---|---|
| baseline/source.tar | `f9922abf9ca32086c867883559182fd2479b9b83c7e6a88d99b79840913d2304` |
| measurements/checks.zip | `f9d7cb421a5a2dfd445e5048a3a564dd22771037ded598fc829f862999c272be` |
| Cargo.lock as extracted | `1578ae751cd4d3b1db974c897d166f4e69321c6554f7fe9ba6f8060bc4a0b1bf` |
