"""Install the new order176e entry into a fresh pinned §176d test snapshot."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

BASE = {
    "install.py": "ef1d1c5da0da492c63733253bb2b4503584090139ec64a4a37ea01032d8c2e03",
    "native_cycle.rs": "af33881dfd7671a2bac414403170e7b120160cda3d2493dcd38687fadae30e13",
    "owner_model.rs": "e6c2bc0a0f6dfd1e44ddf805f465748def5bee9974b305d6b587fda38ec252ec",
    "observation_model.rs": "5434319524068e4ffae4bfdf1ef372a57e55178889799b66845addb53e515e09",
}
PARENT = "97a623d2cbbf8b25b3e332430f8141a0f0db451929c745594f1ed58e5e224868"
SUPPORT = Path("crates/hydracache-server/tests/support")
PHASE = (b"    async fn phase(&self, measure: Measure", b"fn ready(value: &Result<Vec<Value>, String>")
EXECUTE = (
    b"    let expected_value_sha256 = crate::sha256_hex(&planned::payload(SEED, PAYLOAD_BYTES, 0));\n",
    b"pub(crate) async fn run() {",
)
LEAF_FILES = (
    ("adapter.rs", "imap_od7_176e_adapter.rs"),
    ("admission.rs", "imap_od7_176e_admission.rs"),
)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def need(ok, message):
    if not ok:
        raise ValueError(message)


def patch(raw, old, new):
    need(raw.count(old) == 1, f"source anchor differs: {old[:80]!r}")
    return raw.replace(old, new)


def region(source, anchors):
    first, end = anchors
    need(source.count(first) == source.count(end) == 1, "source region differs")
    left, right = source.index(first), source.index(end)
    need(left < right, "source region order differs")
    return source[left:right]


def runner(source):
    raw = patch(source, b'use repeat_sensors::Sensors;\n',
                b'use repeat_sensors::Sensors;\n\n#[path = "imap_od7_176e_adapter.rs"]\nmod order176e;\n')
    raw = patch(raw, b"    selection: Option<&order176b::Position>,\n) -> Result<(), String> {",
                b"    selection: Option<&order176b::Position>,\n"
                b"    prepared: Option<order176e::Prepared>,\n) -> Result<(), String> {")
    raw = patch(raw, b"    let (blocks, mut fixed) = load_fixed_admission(cfg, stamp)?;\n",
                b"""    let (blocks, mut fixed, pinned_plans) = if let Some(bound) = prepared {
        *stamp = Some(bound.admission.stamp());
        (bound.blocks, Some(bound.admission), Some(bound.plans))
    } else {
        let (blocks, fixed) = load_fixed_admission(cfg, stamp)?;
        (blocks, fixed, None)
    };
""")
    raw = patch(raw, b'        let plans = order176b::phase_plans(placement, cfg.operations_per_block, selection)?;\n',
                b"""        let plans = order176b::phase_plans(placement, cfg.operations_per_block, selection)?;
        if let Some(expected) = &pinned_plans {
            if &plans.receipts() != expected {
                return Err("runtime S2 placement or full phase plans differ from registration".into());
            }
        }
""")
    raw = patch(raw, b"    run_mode(false).await\n", b"    run_mode(false, false).await\n")
    raw = patch(raw, b"    run_mode(true).await\n", b"    run_mode(true, false).await\n")
    raw = patch(raw, b"async fn run_mode(local: bool) {\n", b"async fn run_mode(local: bool, issued_route: bool) {\n")
    raw = patch(
        raw,
        b'    let cfg: Config =\n        serde_json::from_slice(&fs::read(path).unwrap()).expect("valid H4 AX42 configuration");',
        b'    let raw_config = fs::read(&path).unwrap();\n'
        b'    let cfg: Config = serde_json::from_slice(&raw_config).expect("valid H4 AX42 configuration");',
    )
    raw = patch(
        raw, '    assert!(selection.is_none(), "§176b stand execution is unissued");\n'.encode(),
        b"""    let order176e = if issued_route {
        assert!(!local, "the issued order route requires an isolated S2 run");
        let position = selection.as_ref().expect("the issued order route needs a matrix position");
        Some(order176e::verify_issue(&cfg, &path, &raw_config, position)
            .expect("order176e issued-route authorization"))
    } else {
""" + '        assert!(selection.is_none(), "§176b stand execution is unissued");\n'.encode()
        + b"        None\n    };\n",
    )
    raw = patch(raw, b'    cfg.validate().expect("H4 AX42 preflight");\n',
                b"""    cfg.validate().expect("H4 AX42 preflight");
    let prepared = order176e.map(|permit| order176e::prepare_issued(&cfg, permit)
        .expect("order176e bound registration before S2"));
""")
    raw = patch(raw, b"        selection.as_ref(),\n    ))", b"        selection.as_ref(),\n        prepared,\n    ))")
    need(region(raw, PHASE) == region(source, PHASE), "measurement path changed")
    return raw


def plans_module(raw):
    for name in (b"archived_placement", b"archived_roster"):
        raw = patch(raw, b"fn " + name + b"(", b"pub(super) fn " + name + b"(")
    return raw + b"""
pub(super) fn pinned_positions() -> Result<Vec<Position>, String> {
    parse_matrix(MATRIX)
}
"""


def common_owner_checks(raw):
    left = b"        let expected_members: [String; 3] = match std::env::var_os(MEMBER_CPUS) {"
    right = b'        Ok(self.stamp().attach(json!({\n'
    checks = region(raw, (left, right))
    return patch(raw, checks, b"        self.check_bound_plans(phases)?;\n") + b"""
impl Admission {
    pub(super) fn check_bound_plans(
        &self,
        phases: &[(&Block, &schedule::CellPlan<'_>)],
    ) -> Result<(), String> {
""" + checks + b"""        Ok(())
    }
}
"""


def install(source, evidence, ordinal, matrix, dest):
    here = Path(__file__).resolve().parent
    old = here.parent / "order176d"
    for name, checksum in BASE.items():
        need(sha((old / name).read_bytes()) == checksum, f"wrong preceding input {name}")
    need(not dest.exists() and not dest.is_symlink(), "new destination required")
    subprocess.run(
        [sys.executable, "-B", str(old / "install.py"), str(source), str(evidence), str(ordinal),
         str(matrix), str(dest)], check=True,
    )
    previous = (dest / "od7-order176d.json").read_bytes()
    need(sha(previous) == PARENT, "wrong preceding install")
    baseline = json.loads(previous)
    for name, checksum in baseline["test_overlay_sha256"].items():
        need(sha((dest / name).read_bytes()) == checksum, f"preceding file differs: {name}")
    support = dest / SUPPORT
    native = "imap_od7_ax42.rs"
    old_runner = (support / native).read_bytes()
    new_runner = runner(old_runner)
    owners = "imap_od7_fixed_owners.rs"
    order = "imap_od7_order176b.rs"
    local = "imap_od7_176d_owner_model.rs"
    changed = {
        native: new_runner,
        owners: (support / owners).read_bytes() + b'\n#[cfg(feature = "od7-read-trace")]\ninclude!("imap_od7_176e_admission.rs");\n',
        order: plans_module((support / order).read_bytes()),
        local: common_owner_checks((support / local).read_bytes()),
    }
    for name, raw in changed.items():
        (support / name).write_bytes(raw)
    for template, name in LEAF_FILES:
        raw = (here / template).read_bytes()
        with (support / name).open("xb") as file:
            file.write(raw)
        changed[name] = raw
    modified = {(SUPPORT / name).as_posix(): sha(raw) for name, raw in changed.items()}
    content = baseline["test_overlay_sha256"] | modified
    matrix_sha = sha(matrix.read_bytes())
    recipe = {"source_sha256": baseline["source_sha256"], "parent_manifest_sha256": PARENT,
              "matrix_sha256": matrix_sha, "install_sha256": sha(Path(__file__).read_bytes()),
              "files": content}
    overlay = sha(json.dumps(recipe, sort_keys=True, separators=(",", ":")).encode("ascii"))
    header = ''.join(f'const {key}: &str = "{value}";\n' for key, value in (
        ("SOURCE", baseline["source_sha256"]), ("MATRIX", matrix_sha), ("OVERLAY", overlay)))
    header_name = "imap_od7_176e_build_id.rs"
    with (support / header_name).open("xb") as file:
        file.write(header.encode("ascii"))
    modified[(SUPPORT / header_name).as_posix()] = sha(header.encode("ascii"))
    report = {
        "schema_version": 1, "scope": "order176e-s2-diagnostic",
        "diagnostic_only": True, "execution_authorized": False, "qualification": False,
        "parent_manifest_sha256": PARENT, "source_sha256": baseline["source_sha256"],
        "matrix_sha256": matrix_sha, "overlay_sha256": overlay, "overlay_recipe": recipe,
        "test_overlay_sha256": content | modified, "changed_from_176d_sha256": modified,
        "phase": baseline["phase"],
        "execute": {"previous_sha256": baseline["execute"]["sha256"],
                    "sha256": sha(region(new_runner, EXECUTE)),
                    "bytes": len(region(new_runner, EXECUTE))},
        "unchanged_measured_files_sha256": baseline["unchanged_measured_files_sha256"],
    }
    with (dest / "od7-order176e.json").open("x", encoding="ascii", newline="\n") as file:
        json.dump(report, file, sort_keys=True, indent=2)
        file.write("\n")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "evidence", "ordinal", "matrix", "dest"):
        cli.add_argument(name, type=Path)
    install(**vars(cli.parse_args()))

