"""Install the offline §176d test over the verified §176c overlay."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

BASE = {
    "install.py": "468ceffcfc10d471400e7c0a5b02b8673dfbca34c27f4c092b93c1c2f92fba1d",
    "cycle.rs": "0dd7a8379c95bf1a3cb919876570baa663de0c99b3f6f64014c7a3daf4b2a0bf",
}
PARENT_MANIFEST = "4a5503d26de21e3883f8a5faf82dc402b45233682969b66ae43568cc0d3b2822"
SUPPORT = Path("crates/hydracache-server/tests/support")
ADMISSION = b"""    let output = &cfg.evidence_dir;
    let blocks = cfg.fixed_blocks();
    let mut fixed = if cfg.kind == Kind::OwnerGet {
        fixed_owners::Admission::from_env(output, &blocks)?
    } else {
        None
    };
    if cfg.schema_version == 2 && fixed.is_none() {
        return Err("paired QUICKACK comparisons require a fixed owner registration".into());
    }
    *stamp = fixed.as_ref().map(fixed_owners::Admission::stamp);
"""
PHASE = (b"    async fn phase(&self, measure: Measure", b"fn ready(value: &Result<Vec<Value>, String>")
EXECUTE = (
    b"    let expected_value_sha256 = crate::sha256_hex(&planned::payload(SEED, PAYLOAD_BYTES, 0));\n",
    b"pub(crate) async fn run() {",
)
STAND_GUARD = 'assert!(selection.is_none(), "§176b stand execution is unissued");'.encode()


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def need(ok, message):
    if not ok:
        raise ValueError(message)


def replace_once(raw, old, new):
    need(raw.count(old) == 1, f"source anchor differs: {old[:80]!r}")
    return raw.replace(old, new)


def region(source, anchors):
    first, end = anchors
    need(source.count(first) == source.count(end) == 1, "source region differs")
    left, right = source.index(first), source.index(end)
    need(left < right, "source region order differs")
    return source[left:right]


def native_entry(old):
    need(old.count(STAND_GUARD) == 1, "stand gate differs")
    prefix = b"""fn load_fixed_admission(
    cfg: &Config,
    stamp: &mut Option<Stamp>,
) -> Result<(Vec<fixed_owners::Block>, Option<fixed_owners::Admission>), String> {
"""
    body = replace_once(ADMISSION, b"    let mut fixed", b"    let fixed")
    helper = prefix + body + b"    Ok((blocks, fixed))\n}\n\n"
    changed = replace_once(old, ADMISSION, b"""    let output = &cfg.evidence_dir;
    let (blocks, mut fixed) = load_fixed_admission(cfg, stamp)?;
""")
    changed = replace_once(
        changed, b"async fn execute(\n",
        b"""fn decorate_cycle_receipt(receipt: Value) -> Value {
    receipt
}

""" + helper + b"async fn execute(\n",
    )
    need(changed.count(STAND_GUARD) == 1, "stand gate changed")
    need(region(old, PHASE) == region(changed, PHASE), "measurement path changed")
    return changed, helper


def install(source, evidence, ordinal, matrix, dest):
    here = Path(__file__).resolve().parent
    old = here.parent / "order176c"
    for name, checksum in BASE.items():
        need(digest((old / name).read_bytes()) == checksum, f"wrong preceding input {name}")
    need(not dest.exists() and not dest.is_symlink(), "new destination required")
    subprocess.run(
        [sys.executable, "-B", str(old / "install.py"), str(source), str(evidence), str(ordinal),
         str(matrix), str(dest)],
        check=True,
    )
    previous = (dest / "od7-order176c.json").read_bytes()
    need(digest(previous) == PARENT_MANIFEST, "wrong preceding install")
    baseline = json.loads(previous)
    for name, checksum in baseline["test_overlay_sha256"].items():
        need(digest((dest / name).read_bytes()) == checksum, f"preceding file differs: {name}")
    support = dest / SUPPORT
    changed = {}
    runner = "imap_od7_ax42.rs"
    original_runner = (support / runner).read_bytes()
    changed[runner], entry = native_entry(original_runner)
    for name, old_write, wrapped in (
        ("imap_od7_176c_run_receipt.rs", b'write_json(&output.join("run.json"), &run)?;',
         b'write_json(&output.join("run.json"), &decorate_cycle_receipt(run))?;'),
        ("imap_od7_176c_stages.rs", b'write_json(&output.join(format!("block-{index:03}.json")), &block)?;',
         b'write_json(&output.join(format!("block-{index:03}.json")), &decorate_cycle_receipt(block))?;'),
        ("imap_od7_176c_verdict.rs", b'write_json(&cfg.evidence_dir.join("verdict.json"), &verdict).unwrap();',
         b'write_json(&cfg.evidence_dir.join("verdict.json"), &decorate_cycle_receipt(verdict)).unwrap();'),
    ):
        changed[name] = replace_once((support / name).read_bytes(), old_write, wrapped)
    cycle = "imap_od7_order176c_cycle.rs"
    fixture = (support / cycle).read_bytes()
    fixture = replace_once(fixture, b"struct Scenario {\n", b"struct Scenario {\n    scope: &'static str,\n")
    fixture = replace_once(fixture, b"        output: directory,", b"        scope: SCOPE,\n        output: directory,")
    changes = (
        (b'"status":200,"scope":SCOPE', b'"status":200,"scope":self.cluster.scenario.scope'),
        (b'"scope":SCOPE,"synthetic":true,"index":index', b'"scope":self.0.scope,"synthetic":true,"index":index'),
        (b'"scope":SCOPE,"passed":!failed', b'"scope":self.0.scope,"passed":!failed'),
        (b'"scope":SCOPE,"slots":ids', b'"scope":cluster.scenario.scope,"slots":ids'),
    )
    for before, after in changes:
        fixture = replace_once(fixture, before, after)
    changed[cycle] = fixture + b'\n#[path = "imap_od7_176d_native_cycle.rs"]\nmod native;\n'
    for name, suffix in (
        ("imap_od7_fixed_owners.rs",
         b'\n#[cfg(feature = "od7-read-trace")]\ninclude!("imap_od7_176d_owner_model.rs");\n'),
        ("imap_od7_fixed_owners_observation.rs",
         b'\n#[cfg(feature = "od7-read-trace")]\ninclude!("imap_od7_176d_observation_model.rs");\n'),
    ):
        changed[name] = (support / name).read_bytes() + suffix
    for name, raw in changed.items():
        (support / name).write_bytes(raw)
    added = {}
    for model, name in (
        ("native_cycle.rs", "imap_od7_176d_native_cycle.rs"),
        ("owner_model.rs", "imap_od7_176d_owner_model.rs"),
        ("observation_model.rs", "imap_od7_176d_observation_model.rs"),
    ):
        raw = (here / model).read_bytes()
        with (support / name).open("xb") as file:
            file.write(raw)
        added[name] = raw
    modified = {(SUPPORT / name).as_posix(): digest(raw) for name, raw in (changed | added).items()}
    report = {
        "schema_version": 1,
        "diagnostic_only": True, "execution_authorized": False, "qualification": False,
        "parent_manifest_sha256": PARENT_MANIFEST,
        "source_sha256": baseline["source_sha256"],
        "test_overlay_sha256": baseline["test_overlay_sha256"] | modified,
        "changed_from_176c_sha256": modified,
        "base_tool_sha256": BASE,
        "phase": baseline["phase"],
        "execute": {
            "previous_sha256": baseline["execute"]["sha256"],
            "sha256": digest(region(changed[runner], EXECUTE)),
            "bytes": len(region(changed[runner], EXECUTE)),
        },
        "admission": {"previous_bytes": len(ADMISSION), "previous_sha256": digest(ADMISSION),
                      "helper_sha256": digest(entry), "helper_bytes": len(entry)},
        "unchanged_measured_files_sha256": baseline["unchanged_measured_files_sha256"],
    }
    with (dest / "od7-order176d.json").open("x", encoding="ascii", newline="\n") as file:
        json.dump(report, file, sort_keys=True, indent=2)
        file.write("\n")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "evidence", "ordinal", "matrix", "dest"):
        cli.add_argument(name, type=Path)
    install(**vars(cli.parse_args()))

