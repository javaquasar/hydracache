# OD-7 H3.1 local replay

These are synthetic clock and error controls for [§145](../od7-read-refusal-analysis.md#145-h31-unified-operation-clocks-and-failure-evidence). The fixture uses the Rust SDK with a scripted peer and paused Tokio time. It does not start member daemons or apply netem.

## Reproduce the source

Start with a fresh source export at `885302834d581280b0369402110bcd20e64b230f` and a separate Cargo target. Keep the two patches and the kit outside the source export during the replay. Use LF files. On Windows the linked worktree may require running `git archive` with Windows Git before extracting into Ubuntu. Use cached dependencies and Rust 1.94.0.

Run the following inside the fresh export under Ubuntu WSL with `H31_KIT` set to the absolute path of this directory and `H31_EXPORT` to an absolute empty directory. The first test must reach the assertion and exit 101 with fourth samples of 20 ms and 3 ms, as recorded in [the control log](red.log). A compilation failure is an invalid control.

```bash
set -euo pipefail
unset HYDRACACHE_RUN_DAEMON_PROCESS_E2E HYDRACACHE_OD7_RUN_DIR
unset HYDRACACHE_OD7_NETEM_HOOK HYDRACACHE_OD7_EMULATED_RTT_US
unset HYDRACACHE_OD7_LOCAL_AUDIT_DIR HYDRACACHE_OD7_OWNER_AA_TRIAL
export CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0
( cd "$H31_KIT" && sha256sum -c SHA256SUMS )
git -c core.autocrlf=false apply --no-index "$H31_KIT/pre-h31.patch"
cargo +1.94.0 test --offline --locked --jobs 4 -p hydracache-server \
  --test hc2_daemon_process h3_1_same_reply_boundary_in_closed_and_paced -- --nocapture
```

In the same isolated source, apply [the H3.1 delta](h31.patch) after checking the intentional failure.

```bash
git -c core.autocrlf=false apply --no-index "$H31_KIT/h31.patch"
HYDRACACHE_OD7_LOCAL_AUDIT_DIR="$H31_EXPORT" cargo +1.94.0 test --offline --locked \
  --jobs 4 -p hydracache-server --test hc2_daemon_process imap_od7:: -- --nocapture
cargo +1.94.0 test --offline --locked --jobs 4 -p xtask --lib imap_od7_run_075::tests
cargo +1.94.0 test --offline --locked --jobs 4 -p xtask \
  --test imap_latency_budget_075 --test imap_contract_075
for package in hydracache-server xtask; do
  cargo +1.94.0 check --offline --locked --jobs 4 -p "$package" --all-targets
  cargo +1.94.0 clippy --offline --locked --jobs 4 -p "$package" --all-targets --all-features -- -D warnings
done
```

[Input hashes before](red-inputs.sha256) and [after](green-inputs.sha256) identify the actual test files. Treat CRLF as LF when comparing archive sources across Windows and WSL. Both overlays were checked by applying them to isolated source files and comparing their output byte for byte with LF line endings. The focused server test ran 26 cases. Intentional panics in the preload, incomplete receipt and worker failure controls are expected. The xtask run covered 3 runner, 43 contract and 10 budget cases.

## Recompute the saved controls

The [closed](h31-closed.json) and [paced](h31-paced.json) records contain four IDs and five SDK calls each. [The failed restore](h31-restore-failure.json) retains the successful primary reply and a failed restoring PUT at slot 3. [The separate partial-run control](partial.json) retains a completed cell and the failed phase.

All times are integer nanoseconds from the start of the corresponding phase. A phase attempts IDs from zero in order. A slot reached without a permit has a release timestamp and represents denied admission. Slots after the last row were never released. A worker lost after admission retains the admitted slot and the observable pre-worker timestamps. Omitted events have null timestamps. The primary and restoring RPC share a parent ID, with each start, reply and outcome recorded separately.

Run the independent [reader](../../../../../scripts/imap/od7_verify_h31.py) and [its controls](../../../../../scripts/imap/test_od7_verify_h31.py) from the worktree root. The full local evidence copy also includes the 80,000 historical-shape schedule rows, 10,000 synthetic GET timing rows, package gates and the per-file manifests. The sibling evidence directory uses the label `local-section-145-h31-20261215`.

```bash
python3 -B scripts/imap/od7_verify_h31.py docs/testing/imap/0.75/od7-local-145
python3 -B -m unittest discover -s scripts/imap -p test_od7_verify_h31.py
```

The expected result is [replay.json](replay.json). H3.1 checks timing and failure accounting. Partition coverage, the actual member-to-member RTT payload and production load measurement remain qualification work.
