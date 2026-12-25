# PLAN-004 · M3 local reproduction

[Report V4.7g](../od7-read-refusal-analysis.md#plan004-evidence) · [Plan](../../../../plans/0.75/PLAN-004.md) · [Nine departures](series.csv) · [Nine active writer streams](writers.csv)

## Inputs

Use a fresh Linux copy of `8aeae9eb2` and the locked, offline Rust 1.94.0 dependencies. Source overlays apply only to this copy. [observer.patch](observer.patch) counts canonical image bytes during the preflight audit and records each acknowledged chunk on all senders. [refusals.patch](refusals.patch) reports authority and write refusal branches. No clock comparison across daemons is valid. In a checkout with CRLF, convert the five source files and the patches to LF first. Use GNU patch. The archived and published versions have different blank context representation. Both published overlays regenerated all five tested source hashes.

```bash
set -eu
d=docs/testing/imap/0.75/od7-local-plan004
patch --batch -p1 < "$d/observer.patch"
patch --batch -p1 < "$d/refusals.patch"
export CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_INCREMENTAL=0 CARGO_BUILD_JOBS=4
cargo +1.94.0 test --offline --locked -p hydracache-server --test hc2_daemon_process --no-run
cargo +1.94.0 test --offline --locked -p hydracache-server --test hc2_daemon_process -- imap_m3::clean::first_writer_error_stops_both_after_inflight --exact
```

Record hashes of the daemon and the executable reported by Cargo independently. Require three fresh local member directories, exclusive fixture ports and the disk floor on all volumes. The test creates its own evidence directory. Keep only the parent pre-created. For a single invocation set `HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1`, `HYDRACACHE_M3_DIR` to an unused absolute directory on the test data volume and `HYDRACACHE_M3_WRITERS` to zero, one or two. Use the same binary for all three. Clear any old M3 environment variables first. For the second and third invocation set `HYDRACACHE_M3_IMAGE_SHA256` and `HYDRACACHE_M3_IMAGE_BYTES` from the first accepted zero-writer timeline under `clean_fixture.data.copy.image_sha256` and `encoded_image_bytes`. These pins are checked before POST. The harness stops issuance at the first observed writer error. Keep failures even when the HTTP response is successful.

```bash
cargo +1.94.0 test --offline --locked -p hydracache-server --test hc2_daemon_process -- imap_m3::imap_m3_drain_diagnostic --exact --ignored --nocapture
```

For the independent cursor control unset the writer and image variables and set `HYDRACACHE_M3_HOLD=6700`, `HYDRACACHE_M3_CLEAR_ON_RELEASE=1` with another fresh directory. Confirm a hit before release, resumption at 1 and successful audit. For the stock checks use an unpatched copy. The writer stop regression and `drain_ranking_accounts_for_primary_load_health_and_exact_backup_generation` both passed there. Clippy with `--test hc2_daemon_process -- -D warnings` and the Rust formatter passed.

## Offline evidence

The owner archive is `od7-m3-plan004-075-20261226-0000`. The following three files were read back and checked on NAS. The 14 attempt directories include failed setup, route selection controls and the independent release controls. No generated private keys or cluster tokens are required for replay.

| File | SHA-256 |
|---|---|
| baseline/base.tar | `6bfac527689854f0902f44e57f8b73d757b9e96aeef56043567d2e2c8e95874e` |
| measurements/measurements.zip | `239799a1fc01046892e633df41933f3b6407355165450707207116d7667f6e29` |
| measurements/cold-volumes.tar.gz | `70305a5a86b107cd8647d8156031354a2cb57706d38ed4af7bcb2849b3c279e2` |

The immutable ZIP has 273 files. The base is `d83451c81`. Series c used source03 plus observer03.patch. Series d used source04 plus observer03.patch and the ZIP root refusals.patch. Series e used source05 plus observer03.patch and refusals05.patch. Use the matching bin03, bin04 or bin05 SHA-256 file. The two early overlay rejects were due to CRLF. The first compilation failed on digest formatting. Keep the failed log and the later verified binary receipts separate.

Extract the ZIP to an isolated directory and set `raw` to that directory. The following example replays e.

```bash
daemon=$(awk 'NR==1 {print $1}' "$raw/bin05.sha256")
runner=$(awk 'NR==2 {print $1}' "$raw/bin05.sha256")
python3 -B "$d/verify.py" --self-test
python3 -B "$d/verify.py" --zero "$raw/w0e" --one "$raw/w1e" --two "$raw/w2e" --daemon-sha256 "$daemon" --runner-sha256 "$runner"
```

The second command is expected to return **1**. The clean criterion failed. Required checks gave 41 pass and 5 fail for c, 40 and 6 for d, 41 and 5 for e. K5 is reported separately as unknown in every arm. The synthetic checks passed 12/12. The two corruption probes on each of w1c and w1e rejected an altered early PUT hash and a missing second activation despite recomputed manifests. Run `--probe-corruption` with a fresh output directory alongside the single `--one` input and both binary hashes to repeat them.

Run the included `recount.py` in a disposable extracted copy to regenerate both CSVs. It checks final GET hashes against the deterministic sequence and the actual version on both copies. In writers.csv, `prior` means the previous acknowledged value was observed, `visible` means the PUT returning an error was observed and `ack` means all calls of that writer were acknowledged. A dash means no such marker. The reported poll gap is between successive observations of snapshot events on the driver, including the interval between senders. It is not a continuous CPU trace. The fixture retains the shutdown and replica outcomes even when an SDK error causes the final assertion to fail.
