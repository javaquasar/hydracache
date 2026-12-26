# PLAN-017 · Authority and late delivery

26 December 2026 · [Plan](../../../../plans/0.75/PLAN-017.md) · [Decision](../od7-read-refusal-analysis.md#plan017-evidence)

Evidence set `od7-m3-plan017-075-20261226-01`, parent `d25a50aea12318cec864a2c545ea84a5cd828e64`. Verify each directory against its SHA256SUMS.

- baseline holds the original status and source.tar with SHA-256 `92913cc433d8267a6013ad5dfc669cccb68813509f0e3fcc6ac3bfcc6149f59d`. The initial failed Git LFS archive is excluded. Its digest and retry are recorded in archive-retry.txt.
- measurements holds checks.zip with SHA-256 `e9c1f00c5cf45fbd64e3e7fbbc23b8f1464029ceb365c86be2638b1147269534`. Its 79 entries include the six source overlays with manifests, tool versions, commands.json, status.txt, raw test logs and recount.json.
- review holds the reviewed files, expected hashes, commit identities and an incremental Git bundle requiring the parent revision.

Use Rust 1.94.0 on local Linux with a locked offline dependency cache. Define `b` as a clean evidence directory with the source archive, extracted overlays and manifests, `r` as a fresh run directory to create. Use the environment and initial commands in commands.json. Keep outputs in a separate directory for each reproduction. From the extracted candidate root, copy the contents of the desired overlay onto the parent and run `sha256sum -c "$b/s06.sha256"` for the final overlay. Use the corresponding manifest for an earlier stage. Each overlay includes all six test files.

| Stage | Expected outcome |
| --- | --- |
| basecmd | Parent controls PLAN-015 and PLAN-016 pass 9 and 20 |
| s01 | 7 of 9 pass. Both late PUT cases fail at preparation before the compatibility roster is installed |
| s02 | Roster preparation moved before the seed PUT. Four type inference errors in byte comparisons stop compilation |
| s03 | Explicit byte slices. All 9 pass |
| s04 | Export order and reverse repair controls bring the set to 11. Formatting passes. Clippy flags three unnecessary clones |
| raftcmd | Unchanged Raft tests on s04. Golden vectors, snapshot membership, Sled and snapshot application pass 3, 5, 1 and 4. One regeneration test ignored. PUT and ReadIndex pass 18 and 17 |
| s05 | Active snapshot and Cancel tail. 12 pass, then ten rounds of 12. Formatting and Clippy pass |
| s06 and reg | 13 pass, then ten rounds of 13. Includes offline initiating voter. Use full.log for individual observations. The reg group includes both server modes, read barriers and the clean M3 harness |

For a focused reproduction use `cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib plan017_ -- --nocapture --test-threads=1`. The test prefix requires the trace feature. The ordinary suite is a separate regression control.

The file-backed tests use disposable directories. Logs retain verified positions and outcomes, not copies of those temporary databases. The late PUT test keeps the original wall-clock expiry. A slow reopen past expiry invalidates that case. The printed `client_ack=0` labels an abandoned caller, not an observed network counter. A late live OwnerCall returns Stored internally. A passing test that characterizes stale activation is evidence of current semantics, not an approval to use it as an ingress fence.
