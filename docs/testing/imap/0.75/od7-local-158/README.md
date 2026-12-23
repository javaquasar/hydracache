# OD-7 §158 · Local SDK and fixed-owner checks

16 December 2026 · [Decision and limits](../od7-read-refusal-analysis.md#od7-i1-i3-local) · [Results and digests](verification.json) · [Independent replay and raw receipts](../../../../../../od7-diagnostics-preserved/local-section-158-i1-i3-20261216/local-158.zip)

## What this checks

The release owner approved R7(a) and the fixed-map option of R11. Run the SDK on Linux with individual and combined triggers and a disabled control. Use the existing non-Linux transport on Windows. The [adapter](../../../../../crates/hydracache-client-hc2/src/grpc.rs) exposes counts through `quickack_metrics()`. A successful socket option means that the kernel accepted the call. Packet timing, latency improvement, generator qualification and an OD-7 pass require separate evidence.

The [fixture](../../../../../crates/hydracache-server/tests/support/imap_od7_fixed_owners.rs) registers the deterministic roster and block plans offline. It binds the actual daemon, harness and CPU masks. It checks all three member views, both physical roles for each partition, authority and observation freshness. A successful local smoke requires 271 preloads per profile outside the read window and 1,024 successful owner GETs in each of C1 and paced. The local smoke records SDK request stages. Plain paired measurements and warmups leave the stage collector off.

## Replay the preserved data without running a server

Use Python 3.11 or newer. Compare the ZIP SHA-256 with [verification.json](verification.json) before extracting into a new private directory. From the extracted root run the following commands. The first command checks every archive entry against the internal manifest. Source and receipt paths inside this archive are local to the recorded run.

```bash
sha256sum -c SHA256SUMS
python3 -B tester-01/replay_i3.py --self-test
python3 -B tester-01/audit_i3_02.py linux
python3 -B tester-01/audit_sdk_final.py linux
python3 -B tester-01/replay_i3.py --reference linux/i3-03/reference.json \
  --restarts linux/i3-03/restarts --h4 linux/i3-03/smoke \
  --registration-log linux/i3-register-03.log --restart-log linux/i3-restarts-03.log \
  --smoke-log linux/i3-smoke-03.log --fixture-log linux/i3-fixture-03.log \
  --negative linux/i3-03/negative --negative-log linux/i3-negative-03.log \
  --binary-verification-log linux/verify-binaries-03.log
```

The diagnostic reader for `i3-02` succeeds only when it reproduces the recorded failure. The strict reader must reject that smoke. It reads a later, more specific schema for complete SDK stages in `i3-03`. Per-ID replay derives the H3.2 keys independently, hashes the endpoint order and reconstructs successors by actual stream poll time within an endpoint and generation. Preserve signed differences and all three terminals. An out-of-order neighbor under pacing is an observation. Equal poll times or an incomplete stage chain fail the observed profile.

Executable hashes are checked against the registration and process logs. The archived replay does not contain executable files. With the original binaries still available, pass `--daemon` and `--harness` for direct hashing. A rebuild gets its own registration. Do not copy a registration across builds.

## Repeat the local checks

Use a fresh non-memory filesystem directory for evidence, disposable journals on the same filesystem, the locked workspace and Rust 1.94.0. Use a separate target directory per source variant. Keep the 64 MiB free reserve plus working space. The Windows compatibility checks use `cargo xtask client-plane-compat-check --manifest-only` and `cargo xtask compat-check --manifest-only`. These commands validate retained inputs. The Linux SDK tests separately exercise current and retained processes.

1. Build the interop peer separately with `cargo build --offline --locked -p hydracache-client-plane-spike --bin hc2_java_interop_server`. Build the current daemon independently. Joint package selection enabled two rustls providers in the test peer and it exited just after readiness. Keep its failure log. Verify the generation-5 archive and executable against the [retained manifest](../../../hc2-compat/v0.68-preview.1.json) before using it.
2. Set `HC2_RUST_INTEROP_SERVER`, `HC2_RUST_PRODUCTION_DAEMON` and `HC2_RUST_RETAINED_PRODUCTION_DAEMON` to the corresponding absolute executable paths. Run `cargo test --locked --offline -p hydracache-client-hc2 -- --nocapture --test-threads=1` and repeat with `--features od7-stream-trace` before the separator. Reject any runtime `SKIP`. Check the SDK with Rust 1.88.0 and lint all SDK targets and the traced process fixture with warnings denied.
3. For the process checks below set `E` to a fresh absolute evidence directory and `CARGO_TARGET_DIR` to a dedicated absolute build directory. Use an isolated user and network namespace with only loopback for each process test. Keep the reference file unchanged, stop on a failed command and retain the output. Verify exactly one test executed for each ignored test name.

```bash
set -euo pipefail
export HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1 HYDRACACHE_OD7_FIXED_OWNERS=1
export HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE="$E/reference.json"
cargo test --release --locked --offline -p hydracache-server --features od7-read-trace \
  --test hc2_daemon_process od7_fixed_owners_register -- --ignored --exact --nocapture \
  --test-threads=1 2>&1 | tee "$E/register.log"
harness=$(sed -n 's/.*Running .*[(]\(.*hc2_daemon_process-[0-9a-f]*\)[)].*/\1/p' "$E/register.log")
export harness
test -x "$harness"
"$harness" 'imap_od7::' --test-threads=1
for mode in restarts smoke
do
  export HYDRACACHE_OD7_RUN_DIR="$E/$mode"
  mkdir "$HYDRACACHE_OD7_RUN_DIR"
  test_name=od7_fixed_owners_restarts
  if test "$mode" = smoke
  then
    export HYDRACACHE_OD7_H4_LOCAL=1
    test_name=od7_h4_owner_get_smoke
  fi
  (
    sha256sum "$harness" "$CARGO_TARGET_DIR/release/hydracache-server" "$E/reference.json"
    echo outer-ns
    readlink /proc/self/ns/net
    unshare -Urn -- bash -ec 'ip link set lo up
      echo inner-ns
      readlink /proc/self/ns/net
      ip -br link
      exec "$harness" --ignored --exact "$1" --nocapture --test-threads=1' bash "$test_name"
  ) 2>&1 | tee "$E/$mode.log"
done
```

For the new output, use `--reference "$E/reference.json" --restarts "$E/restarts" --h4 "$E/smoke" --registration-log "$E/register.log" --restart-log "$E/restarts.log"` with the strict reader. Do not interpret historical error strings as proof that a poll was missing. Check the operation, its primary error, the SDK stages and the counter receipts separately.

## Failure controls and retained copies

Keep the original registration. On separate copies change the harness digest or increment only the paced terminal ID of the first physical slot. The first control must reject the build before a second launch. The second must reject the plan at the stable boundary before the first preload. Also require the occupied-port control and all ten role, authority, freshness and schedule mutations. In the combined policy the Value delta on each adapter must match planned GETs. Both counter snapshots must be settled. Any failed or unbound call blocks admission. Standalone control counts can be zero. Skipped mixed and split reads are reported separately.

Before building, 443 files from earlier local evidence were copied to secondary storage and verified by reading every destination. Only byte-identical expanded copies were removed. The local originals remain archived. To redo the full §157 analysis, use `expanded-duplicates.json` in the evidence ZIP. Each row gives the original relative path, SHA-256, byte count and covering archive. Restore the matching entries to a fresh tree and verify both byte counts and hashes. The retained §157 summary remains independently readable.
