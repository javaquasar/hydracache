# OD-7 H3.4 independent fixture replay

This kit accompanies [§148](../od7-read-refusal-analysis.md#148-h34-independent-evidence-replay-and-report-admission). The fixture emits a plan, SHA-256, placement and preload evidence, a plan-bound ledger for every phase and a separate run aggregate. The checker recomputes the sample counts and ranks and binds the result to the original run ID, source, settings, manifest and aggregate.

## Reproduce the local checks

Use Ubuntu WSL, cached dependencies, Python 3 and Rust 1.94.0. Export `885302834d581280b0369402110bcd20e64b230f` into a fresh source directory. Apply the [H3.1](../od7-local-145/README.md), [H3.2](../od7-local-146/README.md) and [H3.3](../od7-local-147/README.md) overlays in order. Apply [h34.patch](h34.patch) on top. The overlay contains the independent reader and its tests. The inputs were compared with LF normalization. Use a separate Cargo target. Set `H34_KIT`, `H34_SYNTHETIC` and `H34_LOOPBACK` to absolute paths. Start with two empty evidence directories.

```bash
set -euo pipefail
unset HYDRACACHE_RUN_DAEMON_PROCESS_E2E HYDRACACHE_OD7_RUN_DIR
unset HYDRACACHE_OD7_NETEM_HOOK HYDRACACHE_OD7_EMULATED_RTT_US
unset HYDRACACHE_OD7_LOCAL_AUDIT_DIR HYDRACACHE_OD7_OWNER_AA_TRIAL
unset HYDRACACHE_OD7_H32_EXPORT_DIR HYDRACACHE_OD7_H33_EXPORT_DIR
export CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0
( cd "$H34_KIT" && sha256sum -c SHA256SUMS )
git -c core.autocrlf=false apply --no-index "$H34_KIT/h34.patch"
cargo +1.94.0 test --offline --locked --jobs 4 -p hydracache-server \
  --test hc2_daemon_process imap_od7:: -- --nocapture
HYDRACACHE_OD7_H34_EXPORT_DIR="$H34_SYNTHETIC" cargo +1.94.0 test --offline --locked \
  --jobs 4 -p hydracache-server --test hc2_daemon_process -- --ignored --exact \
  imap_od7::audit::h34_export_four_families_for_independent_replay --nocapture
cargo +1.94.0 test --offline --locked --jobs 4 -p xtask --lib imap_od7_run_075::tests
HYDRACACHE_OD7_H34_RUNNER_INPUT="$H34_SYNTHETIC" cargo +1.94.0 test --offline --locked \
  --jobs 4 -p xtask --lib -- --ignored --exact \
  imap_od7_run_075::tests::h34_runner_executes_replay_and_blocks_sealed_diagnostic_evidence --nocapture
HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1 HYDRACACHE_OD7_H33_LOOPBACK_DIR="$H34_LOOPBACK" \
  cargo +1.94.0 test --offline --locked --jobs 4 -p hydracache-server \
  --test hc2_daemon_process -- --ignored --exact od7_h33_loopback_measured_background
cargo +1.94.0 test --offline --locked --jobs 4 -p xtask \
  --test imap_latency_budget_075 --test imap_contract_075
for package in hydracache-server xtask; do
  cargo +1.94.0 check --offline --locked --jobs 4 -p "$package" --all-targets
  cargo +1.94.0 clippy --offline --locked --jobs 4 -p "$package" \
    --all-targets --all-features -- -D warnings
done
```

The explicit fixture export has 10,000 scripted SDK GET responses and 272 primary operations per remaining family. The bulk control constructs SDK outcome records within the test fixture. It complements the actual HC/2 bulk checks in H3.2. The loopback background test verifies that actual capability probes carry the condition field outside the phase's numeric summary.

## Seal, replay and preserve

The [checker](../../../../../scripts/imap/od7_verify_fixture.py) writes a manifest only to a new file. Save the returned digest elsewhere. Replay takes that expected digest and emits a new output outside the inputs. A known missing artifact or altered field makes replay exit nonzero. The freshly sealed synthetic fixture returns `publishable=false` even with matching arithmetic.

```bash
manifest=$(python3 -I -B scripts/imap/od7_verify_fixture.py "$H34_SYNTHETIC" --seal)
python3 -I -B scripts/imap/od7_verify_fixture.py "$H34_SYNTHETIC" \
  --manifest-sha256 "$manifest" --output "$H34_REPLAY"
HYDRACACHE_OD7_H34_TEST_INPUT="$H34_SYNTHETIC" \
HYDRACACHE_OD7_H34_BACKGROUND="$H34_LOOPBACK/h33-background-window.json" \
  python3 -B -m unittest discover -s scripts/imap -p test_od7_verify_fixture.py
```

The original [replay](replay.json) and [manifest digest](manifest-digest.txt) refer to the preserved `synthetic/` directory in `local-section-148-h34-20261215`. Every new export has its own identity and digests. Compare per-cell counters and ranks rather than exact replay bytes across fresh exports. The full copy also contains the loopback artifacts, checker and companion scripts. The export registers synthetic or diagnostic evidence. The arithmetic-only historical evaluator uses the explicit `--historical` flag. The present diagnostic RTT implementation cannot publish an OD-7 qualification receipt.
