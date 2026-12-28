# OD-7 local replay for §§141–143

This kit describes a deterministic safety and workload audit. It has no latency acceptance status. See the [experiment report](../od7-read-refusal-analysis.md#141-local-contention-replay-h1) and the [hypothesis plan](../od7-hypothesis-verification-plan.md).

## Inputs and evidence

Base: `885302834d581280b0369402110bcd20e64b230f` on the OD-7 branch. The version in the workspace manifest at that base is 0.74.1. The overlays identify the candidate precisely. No overlay is a release binary. The original source tree and its index are not required to be clean for the export below.

| Overlay | Independently applied to the base | Expected outcome |
| --- | --- | --- |
| [legacy.patch](legacy.patch) | H1 hooks and local observer of Raft lock contention | P1 and P3 immediate read refusal. P2 commits while a reader holds storage. Three tests. |
| [split.patch](split.patch) | §137 split candidate and H1 characterization | P1 also reached with a fresh proof. P2 refused after both durable copies. P3 reproduced. Three tests. |
| [bounded.patch](bounded.patch) | §137 plus R1 and its tests | GET and the final unconditional PUT proposal wait within their original deadline. Fourteen contention tests. |
| [audit.patch](audit.patch) | H3 including the pre-existing queue fixture required by this test module | Sixteen filtered tests. All SDK peers are scripted or in process. |

The first three are alternatives. Never stack them. Only the audit overlay is additive. Inspect [checks.json](checks.json) for the recorded commands, exits, expected panic controls and local reruns. [replay.json](replay.json) is a second calculation from the four H3 exports whose exact digests are in [H3-SHA256SUMS](H3-SHA256SUMS). [SHA256SUMS](SHA256SUMS) covers the portable kit. The preserved workspace bundle is named `local-section-141-143-20261215` in the sibling evidence directory. It contains per-stage METHOD files, the four exports, replay code, results and an independently verifiable copy of the kit. No credentials or generated certificates are needed.

## Recreate an isolated source overlay

Use Ubuntu WSL with the cached dependencies, a native build toolchain and Cargo 1.94.0. Run in the OD-7 repository with Git able to read the base object. A local Git archive may require the Windows Git client for a linked Windows worktree. Keep the patch paths absolute. Select a single mode and use a new directory and target for each invocation. The original controls were isolated after an invalid shared-target attempt.

```bash
set -euo pipefail
mode=bounded
base=885302834d581280b0369402110bcd20e64b230f
kit="$PWD/docs/testing/imap/0.75/od7-local-141"
( cd "$kit" && sha256sum -c SHA256SUMS )
root=$(mktemp -d)
mkdir "$root/src" "$root/out"
git -c core.autocrlf=false archive "$base" -- Cargo.toml Cargo.lock README.md .cargo crates vendor tests tools fuzz scripts benches Dockerfile deploy .github docs/testing/schemas docs/testing/imap/0.75 | tar -xf - -C "$root/src"
export CARGO_TARGET_DIR="$root/target" CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0
cd "$root/src"
git -c core.autocrlf=false apply --no-index --whitespace=nowarn "$kit/$mode.patch"
cargo +1.94.0 test --offline --locked -p hydracache-server --lib imap_value_plane::tests::contention -- --nocapture --test-threads=1
```

For H2 and H3 continue only with `mode=bounded`. These local test names do not select the daemon campaign. Leave the unrelated runner and netem environment unset. The export directory must be absolute and empty. Files are created exclusively.

```bash
git -c core.autocrlf=false apply --no-index --whitespace=nowarn "$kit/audit.patch"
HYDRACACHE_OD7_LOCAL_AUDIT_DIR="$root/out" cargo +1.94.0 test --offline --locked -p hydracache-server --test hc2_daemon_process imap_od7:: -- --nocapture
cargo +1.94.0 test --offline --locked -p hydracache-server --lib --all-features imap_value_plane::tests::contention
cargo +1.94.0 test --offline --locked -p hydracache-server --lib
cargo +1.94.0 test --offline --locked -p hydracache-server --test imap_read_barrier_075
cargo +1.94.0 test --offline --locked -p hydracache-cluster-raft --test read_index_075
for package in hydracache-server hydracache-cluster-raft; do
  cargo +1.94.0 check --offline --locked -p "$package" --all-targets
  cargo +1.94.0 clippy --offline --locked -p "$package" --all-targets --all-features -- -D warnings
done
```

The test harness prints intentional panics for poisoned storage, pool exhaustion and partial-run termination with `--nocapture`. Require zero exit status and the correct nonzero test counts. The historical tests are expected to reproduce the failures rather than silently pass with a different build.

## Replay the exported files without Cargo

Use Python 3.10+ and [the offline reader](../../../../../scripts/imap/od7_replay_local.py) with [its negative controls](../../../../../scripts/imap/test_od7_replay_local.py). In the preserved copy both files are in the tools directory. Run against the saved H3 directory or a new export. No network is used.

```bash
reader="$kit/../../../../../scripts/imap"
( cd "$root/out" && sha256sum -c "$kit/H3-SHA256SUMS" )
python3 -B "$reader/od7_replay_local.py" "$root/out" > "$root/recomputed.json"
diff -u "$kit/replay.json" "$root/recomputed.json"
python3 -B -m unittest discover -s "$reader" -p test_od7_replay_local.py
```

Use the raw hash check to identify this exact export. If a repeat differs, preserve both before comparing. The four-file schema, negative controls and constraints are described in [METHOD.md](METHOD.md). The normal workload still records aggregates. Do not mix synthetic values into an OD-7 release receipt.
