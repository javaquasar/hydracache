"""Install the local §176c execution tests into a fresh pinned §176b source tree."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

BASE_TOOLS = {
    "install.py": "f62c6f1ced9029ebb133ea025ead386e1cdcd4a6f44f026ac1797402a97297c9",
    "order.rs": "2614e39aa8b6421367f04467665e690cbb45034731ece5a4903a1af0d6e469bc",
    "local.rs": "d3cd469fffa6126c10e659ddee382d8883ef304c6c5d10ab2a4a0777cdd59156",
}
BASE_MANIFEST = "a407d834797a71efb1cefe63936dc22bbd0a4d14a46825eaf01c3ca74cb24745"
SUPPORT = Path("crates/hydracache-server/tests/support")
PHASE = (
    b"    async fn phase(&self, measure: Measure",
    b"fn ready(value: &Result<Vec<Value>, String>",
)
PHASE_SHA = "ca135428f4e32a6a44af1301c7569e9e67133fa55396fc9ec9333ca7477b898c"
EXECUTE = (
    b"    let expected_value_sha256 = crate::sha256_hex(&planned::payload(SEED, PAYLOAD_BYTES, 0));\n",
    b"pub(crate) async fn run() {",
)
EXECUTE_SHA = "9563126e2774da32fa56296fb317800ec94015e133bc39a94d6051dc1a595172"

FRAGMENTS = {
    "imap_od7_176c_run_receipt.rs": (
        b"    let members = fixture.as_ref().map(|fixture| (0..3).map(|slot| json!({\n",
        b"    let ports = fixture.as_ref().map(|fixture| {\n",
    ),
    "imap_od7_176c_stages.rs": (
        b"    let stages = AssertUnwindSafe(async {\n",
        b"\n}\n\nfn seal(output: &Path) -> Result<(), String> {",
    ),
    "imap_od7_176c_verdict.rs": (
        b"    let attempted_blocks = fs::read_dir(&cfg.evidence_dir)\n",
        b'    result.expect("H4 AX42 pair did not complete");\n',
    ),
}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def need(condition, message):
    if not condition:
        raise ValueError(message)


def write_new(path, raw):
    with path.open("xb") as stream:
        stream.write(raw)


def region(source, starts, ends):
    need(source.count(starts) == source.count(ends) == 1, "source region anchors differ")
    low, high = source.index(starts), source.index(ends)
    need(low < high, "source region anchors reversed")
    return source[low:high]


def refactor(source):
    phase = region(source, *PHASE)
    wide = region(source, *EXECUTE)
    need(digest(phase) == PHASE_SHA, "frozen BlockExecutor::phase differs")
    need(digest(wide) == EXECUTE_SHA, "pinned execute region differs")
    segments = {}
    changed = source
    for name, boundaries in FRAGMENTS.items():
        old = region(source, *boundaries)
        need(changed.count(old) == 1, f"source fragment overlaps or repeats: {name}")
        # A Rust include needs a single expression. Retain the old bytes inside a block.
        payload = b"{\n" + old + b"\n}\n"
        call = b'    include!("' + name.encode("ascii") + b'")'
        if name != "imap_od7_176c_stages.rs":
            call += b";\n"
        changed = changed.replace(old, call, 1)
        segments[name] = (old, payload, call)
    restored = changed
    for old, payload, call in segments.values():
        need(restored.count(call) == 1 and payload[2:-3] == old, "include cannot be reversed")
        restored = restored.replace(call, payload[2:-3])
    need(restored == source, "reverse expansion differs from §176b")
    need(region(changed, *PHASE) == phase, "rewritten BlockExecutor::phase")
    need(changed.count('assert!(selection.is_none(), "§176b stand execution is unissued");'.encode('utf-8')) == 1,
         "stand gate changed")
    return changed, segments


def install(source, evidence, ordinal, matrix, dest):
    here = Path(__file__).resolve().parent
    base = here.parent / "order176b"
    for name, sha in BASE_TOOLS.items():
        need(digest((base / name).read_bytes()) == sha, f"wrong §176b input {name}")
    need(not dest.exists() and not dest.is_symlink(), "new destination required")
    subprocess.run([sys.executable, "-B", str(base / "install.py"), str(source), str(evidence),
                    str(ordinal), str(matrix), str(dest)], check=True)
    base_manifest = (dest / "od7-order176b.json").read_bytes()
    need(digest(base_manifest) == BASE_MANIFEST, "pinned §176b installation differs")
    base_receipt = json.loads(base_manifest)
    predecessor = base_receipt["test_overlay_sha256"]
    for path, sha in predecessor.items():
        need(digest((dest / path).read_bytes()) == sha, f"bad §176b file {path}")
    runner = dest / SUPPORT / "imap_od7_ax42.rs"
    old = runner.read_bytes()
    changed, segments = refactor(old)
    runner.write_bytes(changed)
    for name, (_, payload, _) in segments.items():
        write_new(dest / SUPPORT / name, payload)
    order = dest / SUPPORT / "imap_od7_order176b.rs"
    with order.open("ab") as stream:
        stream.write(b'\n#[cfg(test)]\n#[path = "imap_od7_order176c_cycle.rs"]\nmod cycle;\n')
    write_new(dest / SUPPORT / "imap_od7_order176c_cycle.rs", (here / "cycle.rs").read_bytes())
    overlay_paths = set(predecessor) | {
        (SUPPORT / name).as_posix()
        for name in (*segments, "imap_od7_order176c_cycle.rs")
    }
    receipt = {
        "schema_version": 1,
        "diagnostic_only": True,
        "qualification": False,
        "execution_authorized": False,
        "scope": "local deterministic block transitions",
        "source_sha256": base_receipt["source_sha256"],
        "base_manifest_sha256": BASE_MANIFEST,
        "base_tool_sha256": BASE_TOOLS,
        "base_overlay_sha256": predecessor,
        "test_overlay_sha256": {name: digest((dest / name).read_bytes())
                                for name in sorted(overlay_paths)},
        "unchanged_measured_files_sha256": base_receipt["unchanged_measured_files_sha256"],
        "runner_base_sha256": digest(old),
        "runner_reverse_expanded_sha256": digest(old),
        "runner_sha256": digest(changed),
        "phase": {"sha256": PHASE_SHA, "bytes": len(region(old, *PHASE))},
        "execute": {
            "previous_sha256": EXECUTE_SHA,
            "restored_sha256": EXECUTE_SHA,
            "previous_bytes": len(region(old, *EXECUTE)),
            "restored_bytes": len(region(old, *EXECUTE)),
            "sha256": digest(region(changed, *EXECUTE)),
            "bytes": len(region(changed, *EXECUTE)),
        },
        "fragments": {
            file: {"original_sha256": digest(raw), "original_bytes": len(raw),
                   "installed_sha256": digest(payload), "installed_bytes": len(payload),
                   "call": call.decode("ascii")}
            for file, (raw, payload, call) in segments.items()
        },
    }
    write_new(dest / "od7-order176c.json",
              (json.dumps(receipt, sort_keys=True, indent=2) + "\n").encode("ascii"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "evidence", "ordinal", "matrix", "dest"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    install(args.source, args.evidence, args.ordinal, args.matrix, args.dest)

