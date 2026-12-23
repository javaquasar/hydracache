"""Assemble the local C4 test harness in a fresh directory, from sealed S2 inputs."""
from pathlib import Path
import argparse
import hashlib
import importlib.util
import json
import shutil
import tarfile

HERE = Path(__file__).resolve().parent
TESTS = Path("crates/hydracache-server/tests")
SUPPORT = TESTS / "support"
SOURCE = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
PRIOR = "0b61f9d21ebaf4eee0213053877e0660ab7c79264544ab1a8023a621f09613a4"
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"


def sha(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def checked(path, expected):
    if sha(path) != expected:
        raise ValueError(f"{path.name}: wrong SHA-256")


def helper(path, expected):
    checked(path, expected)
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def configure(c4, tree):
    overlay = c4.FixtureOverlay(tree)
    c4.owner_registration(overlay)
    c4.owner_get(overlay)
    c4.dispatch(overlay)
    overlay.edit("imap_od7_fixed_owners", "struct Plan {\n", "pub(super) struct Plan {\n")
    overlay.edit("imap_od7_fixed_owners", "fn plan_contract(\n", "pub(super) fn plan_contract(\n")

    def change(old, new):
        overlay.edit("imap_od7_ax42", old, new)

    change("    C1,\n    Tokio,", "    C1,\n    C4,\n    Tokio,")
    change("    quickack_variant: Option<Variant>,\n    observation_sensors:",
           "    quickack_variant: Option<Variant>,\n    payload_bytes: Option<usize>,\n    observation_sensors:")
    change("        quickack_variant: Some(Variant::A),", "        quickack_variant: Some(Variant::A),\n        payload_bytes: None,")
    change("impl Config {\n", """impl Config {
    fn c4(&self) -> bool {
        self.arm_a.generator == Generator::C4 || self.arm_b.generator == Generator::C4
    }

""")
    change("                        if let Some(sensors) = self.observation_sensors {", """                        if self.c4() {
                            dispatch["mode"] = json!("closed");
                            dispatch["limit"] = json!(4);
                            dispatch["rate"] = Value::Null;
                            dispatch["payload_bytes"] = json!(self.payload_bytes);
                            dispatch["load_source"] = json!("closed_replenishment");
                        }
                        if let Some(sensors) = self.observation_sensors {""")
    for start in ("|| !", "&& "):
        name = start + "matches!(self.arm_a.generator, Generator::C1 | Generator::Linux)"
        change(name, name[:-1] + " | Generator::C4)")
    change("        let short = self.stage == Stage::Calibration;", """        if self.c4() {
            if !self.network.isolated() || self.schema_version != 2
                || !matches!(selected, Variant::B | Variant::E)
                || !matches!(self.payload_bytes, Some(128 | 4096))
                || self.arm_a != self.arm_b || self.arm_a.marked
                || self.observation_sensors != Some(Sensors::Off)
                || self.control.pacer_cpu != Some(cpu::PACER_CPU)
                || !matches!(self.stage, Stage::Calibration | Stage::PolicyComparison)
                || (self.stage == Stage::Calibration && self.order != "ABBA") {
                return Err("unregistered C4 combination".into());
            }
        } else if self.payload_bytes.is_some() {
            return Err("explicit payload requires C4".into());
        }
        let short = self.stage == Stage::Calibration;""")
    change("        let (mode, limit, lead) = if arm.generator == Generator::C1 {",
           """        let replenish_closed = arm.generator == Generator::C4;
        let (mode, limit, lead) = if replenish_closed {
            (Mode::Closed, 4, Duration::ZERO)
        } else if arm.generator == Generator::C1 {""")
    change("                clock,\n                timer: timer.as_mut(),",
           "                clock,\n                replenish_closed,\n                timer: timer.as_mut(),")
    change("        let routes_good = plan.is_none_or(|plan| {",
           """        let complete = complete && (!replenish_closed || trace.continuously_refilled(&phase, 4));
        let routes_good = plan.is_none_or(|plan| {""")
    change("                        && row.mutation_method.is_none()",
           """                        && row.mutation_method.is_none()
                        && (!replenish_closed || row.observed_value_bytes == Some(plan.payload_bytes))""")
    # Only the test below can exercise C4. No entry via the deployment path.
    change('    cfg.validate().expect("H4 AX42 preflight");',
           '    assert!(!cfg.c4(), "C4 is local only");\n    cfg.validate().expect("H4 AX42 preflight");')
    change('#[path = "imap_od7_ax42_cpu.rs"]', '#[path = "c4_177.rs"]\nmod c4_local;\n\n#[path = "imap_od7_ax42_cpu.rs"]')
    return overlay


def install(source, evidence, output):
    checked(source, SOURCE)
    checked(evidence, PRIOR)
    c4 = helper(HERE.parents[1] / "c4/fixture_install.py",
                "fda860b496982e819e398fe14c59214c25eb1b4ed3f239e54663a41bb42c38fb")
    old = helper(HERE.parent / "order176b/install.py",
                 "f62c6f1ced9029ebb133ea025ead386e1cdcd4a6f44f026ac1797402a97297c9")
    tree = output.resolve()
    with tarfile.open(source, "r:gz") as src, tarfile.open(evidence, "r:gz") as ev:
        files = old.file_index(src)
        plan = json.load(ev.extractfile("evidence/plan.json"))
        ref = json.load(ev.extractfile("evidence/owners-reference.json"))["reference"]
        if ref["map_sha256"] != MAP or ref["leader_slot"] != 2 or len(ref["owners"]) != 271:
            raise ValueError("unexpected historical placement")
        tree.mkdir()
        for name, member in files.items():
            path = tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with src.extractfile(member) as reader, path.open("xb") as writer:
                shutil.copyfileobj(reader, writer)
            path.chmod(member.mode & 0o777)
    overlay = configure(c4, tree)
    for name, text in overlay.outputs.items():
        (tree / name).write_bytes(text.encode())
    harness = tree / TESTS / "hc2_daemon_process.rs"
    old.patch(harness, '''        let daemons = if label == "od7-h4-ax42"
            && has_fixed_owners
            && std::env::var_os("HC_OD7_REPEAT_OBSERVATION").is_some()''',
              '''        let daemons = if has_fixed_owners
            && (label == "od7-c4-177-local" || (label == "od7-h4-ax42"
                && std::env::var_os("HC_OD7_REPEAT_OBSERVATION").is_some()))''')
    fixed = tree / SUPPORT / "imap_od7_fixed_owners.rs"
    with fixed.open("ab") as f:
        f.write((HERE / "observe.rs").read_bytes())
    test = tree / SUPPORT / "c4_177.rs"
    old.copy_new(test, (HERE / "local.rs").read_bytes())
    data = tree / SUPPORT / "c4_177.json"
    old.copy_new(data, json.dumps(dict(placement=plan["placement"], reference={k: ref[k] for k in
                  ("roster", "owners", "map_sha256", "leader_slot")}), sort_keys=True).encode())
    changed = {tree / n for n in overlay.outputs} | {harness, test, data}
    if not all(p.is_relative_to(tree / TESTS) for p in changed):
        raise ValueError("change outside tests")
    receipt = dict(source=SOURCE, reference=PRIOR, map_sha256=MAP, qualification=False,
                   local_only=True, authorized_stand_positions=0,
                   test_files={p.relative_to(tree).as_posix(): sha(p) for p in sorted(changed)})
    old.copy_new(tree / "c4-177.json", (json.dumps(receipt, sort_keys=True, indent=2) + "\n").encode())
    return receipt


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "evidence", "output"):
        cli.add_argument(name, type=Path)
    print(json.dumps(install(**vars(cli.parse_args())), indent=2))
