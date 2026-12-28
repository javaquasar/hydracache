# §151 ordinary-binary recovery control

The developer and independent Linux runs each used three local daemons and two series. The first series used two unique keys in one partition. The second overwrote one key in a different partition. Each series covered a successful point PUT, a point PUT whose response was withheld from the SDK, a restart on the same volumes, and replay using the original ID. [§5.4 control](../od7-h3-fixture-and-h2-process-plan.md#local-process-runs)

| Bundle | Unique keys | Reused key | Owner at the authority cuts before and after restart | Recovery test |
| --- | ---: | ---: | --- | ---: |
| Developer | Partition 149 | Partition 153 | Raft follower for both series | 6.05 s |
| Independent | Partition 210 | Partition 268 | Raft leader for both series | 6.43 s |

Each bundle contains the primary events and the process verdict. [Developer events](developer/plain-events.jsonl), [developer verdict](developer/plain-verdict.json), [independent events](independent/plain-events.jsonl), [independent verdict](independent/plain-verdict.json)

The owner IDs in the replica checkpoints and the leader IDs in the authority events resolve the role discrepancy in the independent report. These results cover the two recorded configurations. They establish the withheld response at the SDK boundary, the certified state on both replicas, and the absence of a second effect on replay. Server-send timing, diagnostic flush and replica-ACK boundaries, and p99 remain unmeasured by this control. H2 and OD-7 remain open.

## Replay the retained evidence offline

Use Python 3.9 or later and run these commands from this directory. The checker uses only the standard library and reads the JSON files without modifying them.

```text
python -B reconcile_v2.py developer
python -B reconcile_v2.py independent
```

Each replay verifies 66 events, 11 first-attempt GET results, two one-way faults with seed `75007`, eight pairs of replica observations, and six Raft journal reads. It recovers the same four committed and applied commands from all three members, at term 1 and indices 8–11. The two certified versions in each partition survive restart and replay. Each replay also rejects eight copied-history mutations, for 16 negative controls in total. The controls cover a missing confirmed PUT, an extra Raft command, an unexplained GET value, a reversed fault direction, a missing GET start, a missing GET pair, a retry, and a first GET refusal.

Verify the [SHA-256 manifest](SHA256SUMS) with `sha256sum --check SHA256SUMS` from this directory. On Windows, use PowerShell.

```powershell
Get-Content -LiteralPath 'SHA256SUMS' | ForEach-Object {
    $expected, $relative = $_ -split '  ', 2
    $actual = (Get-FileHash -LiteralPath $relative -Algorithm SHA256).Hash
    if ($actual -ne $expected) { throw "SHA-256 mismatch for $relative" }
}
```

[Build identities](build-identities.txt) records the source and executable hashes from the two runs. The independent Cargo fingerprints confirmed that the server, integration test and HC/2 SDK were built without OD-7 tracing. The fixture volumes and temporary mTLS material were removed after the tests.

## Reproduce the Linux checks

Start from the repository root with the dependencies cached for offline use and Rust `1.94.0` available through rustup. Set `OD7_PERSISTENT_ROOT` to an existing absolute directory on persistent local storage.

```bash
set -euo pipefail
: "${OD7_PERSISTENT_ROOT:?set an absolute directory on persistent storage}"
case "$OD7_PERSISTENT_ROOT" in /*) ;; *) exit 2 ;; esac
test -d "$OD7_PERSISTENT_ROOT"
run=$(mktemp -d "$OD7_PERSISTENT_ROOT/od7-plain.XXXXXXXX")
mkdir "$run/evidence"
export CARGO_TARGET_DIR="$run/cargo-target"
export CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0

cargo +1.94.0 test --offline --locked --no-default-features \
  -p hydracache-server --test hc2_daemon_process -- --exact \
  imap_od7_lane_plain::od7_lane_plain_reports_the_first_get_refusal --nocapture --test-threads=1

HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1 HYDRACACHE_OD7_LANE_PLAIN=1 \
HYDRACACHE_OD7_RUN_DIR="$run/evidence" \
  cargo +1.94.0 test --offline --locked --no-default-features \
    -p hydracache-server --test hc2_daemon_process -- --ignored --exact \
    imap_od7_lane_plain::od7_lane_plain_recovery --nocapture --test-threads=1

python3 -B docs/testing/imap/0.75/od7-local-151/reconcile_v2.py "$run/evidence"
```

Require exactly one executed test and exit status 0 for each Cargo command. The first regression simulates `Unavailable` with `ReconnectIdempotent` and checks that the first GET failure is recorded after one invocation of the GET callback. The process test requires both opt-ins and an existing empty absolute evidence directory. Independent runs that omitted the scenario opt-in or used a nonempty directory exited with status 101 before writing evidence.
