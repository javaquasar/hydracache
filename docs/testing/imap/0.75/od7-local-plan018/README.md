# PLAN-018 · replay and transfer evidence

26 December 2026 · [Plan](../../../../plans/0.75/PLAN-018.md) · [Results](../od7-read-refusal-analysis.md#plan018-evidence) · [Contract](../../../../COMPAT.md#od7-start-v2)

## Reproduction

Use an isolated copy of base `15478e9012bdad52108f8f1c1d817391d7b6010e` and overlay the five files listed in `s04.sha256` from `s04` in checks.zip. Equivalently use the reviewed test commit. Use a fresh target directory, Rust 1.94.0 and the locked offline cache. Set CARGO_INCREMENTAL, CARGO_PROFILE_TEST_DEBUG and CARGO_PROFILE_DEV_DEBUG to 0 and CARGO_BUILD_JOBS to 6. Run from the repository root using Bash for brace expansion. For the base with the five-file overlay, also copy receipt_examples.py from checks.zip to docs/testing/imap/0.75/od7-local-plan018/test_authority_contract.py, creating the parent directory if necessary. The reviewed documentation commit already includes this file. The 150 second limit assumes compiled dependencies. On a cold cache first compile the same test target with `--no-run` and no short deadline.

```bash
timeout 150s cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib plan018_ -- --nocapture --test-threads=1
for round in {1..10}; do timeout 90s cargo +1.94.0 test --locked --offline -p hydracache-server --features od7-read-trace --lib plan018_ -- --test-threads=3 || exit 1; done
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features sled-log-store --test golden_vectors --test snapshot_apply --test raft_snapshot_membership --test sled_log_store
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --features od7-read-trace --test read_index_075 --test plan006_put
python -B docs/testing/imap/0.75/od7-local-plan018/test_authority_contract.py -v
```

## Audit trail

Archive set `od7-m3-plan018-075-20261226-01`. Baseline source.tar SHA-256 `5758dabd4ddac413ae08748c57f8bbd4ded2b6b38e6f2d233394a30fbf04e7f8`. Measurements checks.zip SHA-256 `1942c3e53a19b41e3df3fab85c0382000ccb0d67313375f0e4e59f144bce192a`. Both files were read back and checked. The 58 entries in checks.zip include commands.json, environment, actual logs, statuses, snapshots s01 through s04, their transfer checks and recount.json. Use the per-stage commands and their matching source overlays. The first control17 timed out after 150 seconds compiling dependencies before tests ran. control17retry passed 13 with a 360 second limit on the same baseline. control16 passed 20.

| Logs | Verified scope |
| --- | --- |
| first, second, third, matrix | 4, 7, 10, 10 tests as the local cases evolved. Only matrix is the final single-thread run. |
| matrix, repeat | 36 PLAN018 lines including 16 paired observations. Ten further three-thread rounds of ten passed. |
| guard15, guard16, guard17 | 9, 20, 13 passed. These overlap trace. |
| trace, plain | 341 and 244 passed, five ignored in each. |
| raft, compat | 18 PUT and 17 ReadIndex tests. 13 v1 compatibility and recovery tests passed, one generator ignored. |
| barrier, m3 | 4 read barriers and 11 clean harness checks. No full M3 departure run. |
| fmt03, fmt04, lint03, lint04, lintPlain | Targeted rustfmt and server Clippy with warnings denied passed. |
| examples, examplesFinal, examplesReceipt | 8, 9 and 10 tests of the evolving proposal. Use [the final model](test_authority_contract.py) for the receipt checks. |

For the 16 rows starting with `promotion change=`, require nine exact replies, three fenced replies, three fresh attempts without proposal and one timeout. Inspect the resulting owner and prefix separately from the reply. The cut cases include a late success after timeout. Compare the retained and overwritten branches at indices 7 and 8. Require two promotion_replay rows with applied 8 before recovery, commit 9, recovered applied 9, one completed task, no additional entry and equal exported metadata. These controlled local tests do not establish deployment behavior, the outcome of every ingress PUT, or durable recovery of two value copies. The examples exercise a proposed policy only.
