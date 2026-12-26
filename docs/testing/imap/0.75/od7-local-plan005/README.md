# PLAN-005 · Local M3 evidence

[Decision and observations](../od7-read-refusal-analysis.md#plan005-evidence) · [Plan](../../../../plans/0.75/PLAN-005.md) · [Per-slot totals](cases.csv)

## Controlled tests

Use Rust 1.94.0 with the locked dependencies in a Linux checkout containing the PLAN-005 tests. No observation patch is needed. The PUT pause exists only under `cfg(test)`. The single-voter tests check two actual value journals. The separate Raft test uses three voters and a held response. Neither setup simulates all failure orderings of the other.

```bash
cargo +1.94.0 test --locked --offline -p hydracache-cluster-raft --test read_index_075
cargo +1.94.0 test --locked --offline -p hydracache-server --lib plan005_put_
cargo +1.94.0 test --locked --offline -p hydracache-server --test imap_read_barrier_075
cargo +1.94.0 test --locked --offline -p hydracache-server --lib
cargo +1.94.0 test --locked --offline -p hydracache-client-hc2 --test reconnect_repair exhaustion_and_unsafe_mutation_fail_loud_without_hidden_replay
```

## Process experiment

Use an isolated LF copy of `836cf7cfa90ead7df949bfc0abe7698a005dba86` and supply [decision.patch](decision.patch) from this directory by absolute path in `patch5`. Apply only these two overlays, in order. The [004 observer](../od7-local-plan004/observer.patch) supplies transfer observations. The new overlay links the local proof and certificate checks to the workload payload. It logs no payload bytes. Tracing affects timing.

```bash
set -eu
patch --batch -p1 < docs/testing/imap/0.75/od7-local-plan004/observer.patch
patch --batch -p1 < "$patch5"
export CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0 CARGO_BUILD_JOBS=4
cargo +1.94.0 test --locked --offline -p hydracache-server --test hc2_daemon_process --no-run
```

Follow the [004 process instructions](../od7-local-plan004/README.md) with exclusive ports, independent directories, no hold and sufficient free space on the shared volume. Check binaries against the registration. Use r0, r1a, r2a, r1b, r2b with 0, 1, 2, 1, 2 writers. For all four writer runs pin the r0 image before POST to 296056 bytes and SHA-256 `9715eb677ce1ef40453f61b6357056c6e157bbbdc40fcb1caf464ebe0c621efd`. Stop new issuance on the first failure. Retain the completed attempt, both journals, ledger and successful and failed polls. After process exit include the three `processes/member-{0,1,2}.log` hashes in the exported SHA256SUMS. Check the deadline, shutdown, binary identity, disk floor and replica agreement before any independent run. A mismatch against the last client ACK still fails the clean check even when both copies match the attempted write.

## Offline replay

Extract the measurements ZIP to an isolated directory and set `raw` to that directory. Run from the checkout containing the reader. Both commands below must succeed to verify the evidence in this archive. Review each cause and the unproven count separately from integrity.

```bash
d=docs/testing/imap/0.75/od7-local-plan005
python3 -B "$d/reconcile.py" --self-test
python3 -B "$d/reconcile.py" "$raw/r0" "$raw/r1a" "$raw/r2a" "$raw/r1b" "$raw/r2b"
```

Replay the original clean gate as well. Each triplet in this archive returns 1. The control is shared. In [cases.csv](cases.csv), each row represents a participating slot or a control seed. Response times repeat within a case. Reads and errors count later SDK polls per ingress. The applied index refers to the decision snapshot. Compare payload hashes only within the same case, partition and owner slot. Payloads intentionally repeat across runs.

```bash
daemon=$(awk 'NR==1 {print $1}' "$raw/bin.sha256")
runner=$(awk 'NR==2 {print $1}' "$raw/bin.sha256")
for tag in a b; do
  rc=0
  python3 -B "$d/../od7-local-plan004/verify.py" --zero "$raw/r0" --one "$raw/r1$tag" --two "$raw/r2$tag" --daemon-sha256 "$daemon" --runner-sha256 "$runner" || rc=$?
  test "$rc" = 1 || exit 1
done
```

## Preserved evidence

Archive identifier `od7-m3-plan005-075-20261226-0119`. The measurements ZIP contains 151 files, including all five attempts, initial and corrected test snapshots, the failed lint check, final checks, independent recounts and negative controls. Run the archived `recount.py` in a disposable extracted copy to regenerate `recount.csv` from the saved reconciliation and compare it with `cases.csv`. The final Rust hashes are in `tests03.sha256`. The process binaries were built separately from the baseline with the two overlays. The cold archive covers 15 member directories and excludes generated credentials. The following three files were read back and verified on NAS.

| File | SHA-256 |
|---|---|
| baseline/base.tar | `ceb0ef6ddc22614b99b1367de699409d386369d1754d688529d533fc6ccb4671` |
| measurements/measurements.zip | `54e86658729cd5bcec83aa782e3fec775a81d6d35754a30b19735ec38202d34b` |
| measurements/cold-volumes.tar.gz | `69d5b4325d812d8af60e27a0c08a293e719a3a4ef0a6c7f014220cbd8fab4221` |
