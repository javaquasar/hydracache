# PLAN-014 local M3 epoch attribution

[Plan](../../../../plans/0.75/PLAN-014.md) · [Results](../od7-read-refusal-analysis.md#plan014-evidence) · [Reader](epochs.py) · [Negative cases](test_epochs.py)

The baseline is `9fefb4acc9185c99988799fb9e1b89a89b1f5bda`. The evidence set `od7-m3-plan014-075-20261226-0426` contains a baseline source export (SHA-256 `f44ec58d738aa955a1cdb3a8df424ae500c0d431a2bd74ce5f8248d753a105bc`), measurements and reviewed changes. Check each manifest before extraction. No private material or live volume is needed for offline review.

## Offline replay

Use Python 3 from this directory. Set `ROOT` to the extracted contents of the measurements archive.

```sh
python3 -B -m unittest -v test_epochs
python3 -B epochs.py "$ROOT/z14"
python3 -B epochs.py "$ROOT/pairA"
python3 -B epochs.py "$ROOT/pairB"
```

Check each run's SHA256SUMS and the corresponding RUN.plus.sha256 from inside that run directory. Compare parsed output to RUN.analysis.json. Expect 23 tests and exit codes 0, 1, 1 respectively for the three reads. All three cover eight changes. The two failures identify multiple forwarded submits at startup on indices 2 and 5 respectively. Keep the nonzero codes. Inspect the final five transitions individually. A complete observed history can contain ambiguous origins. Never infer the submit attempt from nearest wall time.

Use timeline.jsonl and writer-*.jsonl to check the administrative result, SDK outcomes and both checkpoint digests. Join PUT path and response records by member, connection generation and correlation. Compare the failed value hash with the digests and raw SDK read results, including unsuccessful reads. The fixture's verified flag uses the last acknowledged value. Inspect live.json, boundaries.json and RUN.independent.json for the separate recalculations. The preliminary unique-origin assumption failed and its original check is retained.

## Local reproduction with new groups

1. Use isolated Linux directories and Rust 1.94.0 with the locked offline dependencies. Restore the baseline, overlay a05 and verify a05.sha256. The measured process build used the same files at a04 and the [passive observer](../od7-local-plan004/observer.patch). For that separate build overlay a04-observer on a04 and check a04.process.sha256. Do not apply the patch a second time. commands.json records the setup and process template. status.txt includes unsuccessful builds.
2. Run `cargo +1.94.0 test --offline --locked -p hydracache-server --features od7-read-trace --test hc2_daemon_process -- imap_m3::clean:: --nocapture --test-threads=1` on the process tree. Use the resulting test executable and sibling debug daemon. In the archived runs their SHA-256 values were `a6a637c9492b1c0532c16b8eaaafe08f7037f2ac524f3860e0acbffb698cac2b` and `0a760018ef9852175356e2a59a3e753b8a6556c0a78afe813a6ee94248487f27` respectively. Record new hashes before a new series.
3. Follow the template's free-space and port checks. Clear inherited M3 overrides. Set HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1, HYDRACACHE_M3_DIR to a fresh absolute directory, HYDRACACHE_M3_IMAGE_BYTES=296056 and HYDRACACHE_M3_IMAGE_SHA256=9715eb677ce1ef40453f61b6357056c6e157bbbdc40fcb1caf464ebe0c621efd. Set HYDRACACHE_M3_EPOCH to the alphanumeric run label and HYDRACACHE_M3_WRITERS to the count. Use z14 with 0, then pairA and pairB with 2 each after accepting the control. Retain the output and exit code of `imap_m3::imap_m3_drain_diagnostic --exact --ignored --nocapture`. The two observed failures exited 101. Do not require the same race to recur.
4. Verify process exit and released ports. Only then run `imap_m3::epoch_store::plan014_epoch_store --exact --ignored --nocapture` with the same executable and environment. The [store reader](../../../../../crates/hydracache-server/tests/support/imap_m3_epoch_store.rs) opens fresh copies of the stopped logs. Preserve epoch-store.json. Extract all lines beginning with HYDRACACHE_M3_ from each processes/member-N.log in original order into member-N.log.diagnostic.log. Hash the extracts and store export separately. Keep every failure.

[Epoch markers](../../../../../crates/hydracache-cluster-raft/src/od7_epoch_trace.rs) use a process-local clock. The apply stamp precedes materialisation. The outcome records the observed epoch afterwards. An unchanged epoch alone says nothing about command success. Index assignment does not prove which bytes persisted. Compare type, term and digest with the retained record. Replaced uncommitted suffixes have only trace evidence. This replay requires an uncompacted history. Synchronous diagnostics can change scheduling. Do not treat these times as a performance baseline.
