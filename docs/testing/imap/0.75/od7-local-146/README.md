# OD-7 H3.2 schedule and receipt replay

This kit accompanies [§146](../od7-read-refusal-analysis.md#146-h32-partition-schedules-and-bulk-receipts). It records a local diagnostic fixture. The matrix contains synthetic plans. A separate three-process loopback check exercised the Rust SDK, partition observations and real HC/2 replies.

## Reproduce the source and local checks

Start with a fresh source export at `885302834d581280b0369402110bcd20e64b230f` in Ubuntu WSL with the cached dependencies. Apply `pre-h31.patch` and then `h31.patch` from the [H3.1 kit](../od7-local-145/README.md). Apply the [H3.2 patch](h32.patch) on top. The patch was applied in isolation and the five resulting files matched the saved LF-normalized sources byte for byte. [Input hashes](inputs.sha256)

Set `H32_KIT` to an absolute path to this kit. Use a fresh target and two empty output directories on local storage. Do not copy fixture credentials or daemon working directories into the evidence. The loopback smoke test creates and removes its own temporary member directories.

```bash
set -euo pipefail
unset HYDRACACHE_RUN_DAEMON_PROCESS_E2E HYDRACACHE_OD7_RUN_DIR
unset HYDRACACHE_OD7_NETEM_HOOK HYDRACACHE_OD7_EMULATED_RTT_US
unset HYDRACACHE_OD7_LOCAL_AUDIT_DIR HYDRACACHE_OD7_OWNER_AA_TRIAL
export CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0
( cd "$H32_KIT" && sha256sum -c SHA256SUMS )
git -c core.autocrlf=false apply --no-index "$H32_KIT/h32.patch"
HYDRACACHE_OD7_H32_EXPORT_DIR="$H32_PLANS" cargo +1.94.0 test --offline --locked \
  --jobs 4 -p hydracache-server --test hc2_daemon_process imap_od7:: -- --nocapture
HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1 HYDRACACHE_OD7_H32_LOOPBACK_DIR="$H32_LOOPBACK" \
  cargo +1.94.0 test --offline --locked --jobs 4 -p hydracache-server --test hc2_daemon_process \
  -- --ignored --exact od7_h32_loopback_plan_and_bulk_receipts --nocapture
cargo +1.94.0 check --offline --locked --jobs 4 -p hydracache-server --all-targets
cargo +1.94.0 clippy --offline --locked --jobs 4 -p hydracache-server \
  --all-targets --all-features -- -D warnings
```

The expected focused test counts are 31 and 1. The loopback verdict requires 816 primary point operations, 68 restoring PUTs, two successful bulk calls, 32 applied receipts and 32 verified readbacks. Counts and receipt validity are the assertions. Timing varies by machine.

## Recompute the evidence

Use the [independent reader](../../../../../scripts/imap/od7_verify_h32.py) with the full evidence copy labelled `local-section-146-h32-20261215` or with fresh outputs. The saved copy contains `plans/`, `loopback/`, the tool and a SHA-256 manifest. The compact [replay](replay.json) contains the summary of all 16 schedules. The reader verifies routes, operation ordering, key uniqueness, predecessor IDs, partition quotas and receipt sequences. The Rust suite independently checks the discovered keys with the project's canonical partitioner.

```bash
python3 -B scripts/imap/od7_verify_h32.py "$H32_PLANS" "$H32_LOOPBACK"
python3 -B -m unittest discover -s scripts/imap -p test_od7_verify_h32.py
```

The plan digest is SHA-256 of compact JSON. Slot IDs are positional within a plan. The key map is indexed by partition. Each bulk slot maps item positions 1–16 to two keys per listed partition. A predecessor ID means the same partition must settle before that slot enters the SDK. The two applied versions within one partition must increase. A separately recorded topology epoch of zero means the endpoint had no fully applied metadata snapshot at reply time. The mutation's applied epoch and version are still required.

The local check covers fixed-size workload phases. The RTT background generator retains its H3.1 behavior until H3.3. The fixture marker prevents this evidence from entering a release report.
