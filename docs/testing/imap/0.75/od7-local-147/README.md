# OD-7 H3.3 background and RTT method replay

This kit accompanies [§147](../od7-read-refusal-analysis.md#147-h33-observed-background-load-and-rtt-admission). The loopback check runs real owner writes on three local members and probes the existing authenticated capabilities route. The separate 64-byte request and reply check uses a scripted transport.

## Reproduce the local checks

Use Ubuntu WSL, cached dependencies and Rust 1.94.0. Export `885302834d581280b0369402110bcd20e64b230f` into a fresh source directory. Apply the overlays in the [H3.1 kit](../od7-local-145/README.md), then the [H3.2 update](../od7-local-146/README.md), followed by [the H3.3 patch](h33.patch). Use LF files and a separate Cargo target. Keep the kit outside the source export during replay. Set `H33_KIT`, `H33_SCENARIO` and `H33_LOOPBACK` to absolute paths. Use empty output directories for the latter two.

```bash
set -euo pipefail
unset HYDRACACHE_RUN_DAEMON_PROCESS_E2E HYDRACACHE_OD7_RUN_DIR
unset HYDRACACHE_OD7_NETEM_HOOK HYDRACACHE_OD7_EMULATED_RTT_US
unset HYDRACACHE_OD7_LOCAL_AUDIT_DIR HYDRACACHE_OD7_OWNER_AA_TRIAL HYDRACACHE_OD7_H32_EXPORT_DIR
export CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0
( cd "$H33_KIT" && sha256sum -c SHA256SUMS )
git -c core.autocrlf=false apply --no-index "$H33_KIT/h33.patch"
HYDRACACHE_OD7_H33_EXPORT_DIR="$H33_SCENARIO" cargo +1.94.0 test --offline --locked \
  --jobs 4 -p hydracache-server --test hc2_daemon_process imap_od7:: -- --nocapture
HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1 HYDRACACHE_OD7_H33_LOOPBACK_DIR="$H33_LOOPBACK" \
  cargo +1.94.0 test --offline --locked --jobs 4 -p hydracache-server --test hc2_daemon_process \
  -- --ignored --exact od7_h33_loopback_measured_background --nocapture
cargo +1.94.0 check --offline --locked --jobs 4 -p hydracache-server --all-targets
cargo +1.94.0 clippy --offline --locked --jobs 4 -p hydracache-server \
  --all-targets --all-features -- -D warnings
```

Expect 39 fixture tests and one explicitly enabled loopback test. A controlled worker panic is part of the test suite. The loopback test creates and removes its own temporary member directories. The fixed smoke target of 25 writes/s was selected for low-load methodology testing. It is not a measured saturation percentage.

## Read the evidence

Run the [independent reader](../../../../../scripts/imap/od7_verify_h33.py) with the full evidence copy labelled `local-section-147-h33-20261215` or with fresh outputs. The saved copy contains `scenario-rtt.json`, `loopback/`, the tool and a SHA-256 manifest. The compact [replay](replay.json) holds the independent aggregate. The reader checks the registered plan hash, placement, schedule and time ordering, in-flight arithmetic, observed completions and byte counts.

```bash
python3 -B scripts/imap/od7_verify_h33.py "$H33_SCENARIO/scenario-rtt.json" "$H33_LOOPBACK"
python3 -B -m unittest discover -s scripts/imap -p test_od7_verify_h33.py
```

The background window is half-open `[warmup_ns, warmup_ns + duration_ns)` on the same monotonic clock as issue and completion. A row is in flight at a boundary if it was admitted before that boundary and had no terminal completion before it. Completions after the window do not count toward achieved rate. The saved probe has its own start and end, with admitted and completed writes recomputed for that exact span. The diagnostic rule requires the probe to cover at least half the registered window, at least one successful write in the span, and a completed rate within 10% of target in both the span and the full window. This is a local method check, independent of the ±5% A/A rule. Full fixture defaults use 2 s warmup, a 30 s window and half the measured same-run write/owner/128 B saturation. Those defaults require release-owner agreement before qualification.

The recorded capabilities response has a 0-byte request and 34-byte reply over authenticated cluster HTTPS from the fixture process. The 64-byte scripted records exercise identity and full-body validation for six ordered directions in each state, with 1,667 samples per direction. A real inter-member exchange still needs an agreed RPC and payload interpretation. This kit contains no accepted member RTT or OD-7 latency verdict.
