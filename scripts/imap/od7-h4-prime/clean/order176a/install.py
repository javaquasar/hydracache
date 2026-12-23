"""Install §176a beside a fresh, verified snapshot of the diagnostic source."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import tarfile

SOURCE_SHA = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
EVIDENCE_SHA = "0b61f9d21ebaf4eee0213053877e0660ab7c79264544ab1a8023a621f09613a4"
ORDER_SHA = "aeb3a8e64997971b769166658bed127286858fe0f2d1b659784200b36a6fd196"
TESTS = Path("crates/hydracache-server/tests")
SUPPORT = TESTS / "support"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_file(path, expected):
    if digest(path) != expected:
        raise ValueError(f"{path.name}: SHA-256 differs from pinned input")


def replace_once(path, old, new):
    contents = path.read_bytes()
    if contents.count(old) != 1:
        raise ValueError(f"{path.name}: test overlay lost its source anchor")
    path.write_bytes(contents.replace(old, new))


def file_index(archive):
    index = {}
    canonical = set()
    for member in archive.getmembers():
        name = member.name
        path = PurePosixPath(name)
        if (
            not member.isfile()
            or path.is_absolute()
            or path.as_posix() != name
            or ".." in path.parts
            or not path.parts
            or any("\\" in part or ":" in part for part in path.parts)
            or name.casefold() in canonical
        ):
            raise ValueError("archive contains an unsafe or duplicate member")
        canonical.add(name.casefold())
        index[name] = member
    return index


def install(source, evidence, ordinal, dest):
    for path, expected in ((source, SOURCE_SHA), (evidence, EVIDENCE_SHA), (ordinal, ORDER_SHA)):
        check_file(path, expected)
    with tarfile.open(source, "r:gz") as src, tarfile.open(evidence, "r:gz") as ev:
        files = file_index(src)
        # Evidence is pinned in full. Read only the two inputs needed by the tests.
        names = ("evidence/plan.json", "evidence/owners-reference.json")
        for name in names:
            if sum(x.name == name and x.isfile() for x in ev.getmembers()) != 1:
                raise ValueError(f"evidence missing unique regular {name}")
        data = {Path(n).name: ev.extractfile(n).read() for n in names}
        dest.mkdir()
        for name, member in files.items():
            path = dest / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with src.extractfile(member) as reader, path.open("xb") as writer:
                shutil.copyfileobj(reader, writer)
            path.chmod(member.mode & 0o777)
    support = dest / SUPPORT
    fixture_dir = support / "order176a_inputs"
    fixture_dir.mkdir()
    for name, value in data.items():
        with (fixture_dir / name).open("xb") as stream:
            stream.write(value)
    with (fixture_dir / "order.csv").open("xb") as stream:
        stream.write(ordinal.read_bytes())


    harness = dest / TESTS / "hc2_daemon_process.rs"
    original = {harness.relative_to(dest).as_posix(): digest(harness)}
    for filename in (
        "imap_od7.rs", "imap_od7_fixed_owners.rs", "imap_od7_measurement.rs",
        "imap_od7_planned.rs",
    ):
        original[(SUPPORT / filename).as_posix()] = digest(support / filename)
    replace_once(
        support / "imap_od7.rs",
        b'#[path = "imap_od7_schedule.rs"]\nmod schedule;\n',
        b'#[path = "imap_od7_schedule.rs"]\nmod schedule;\n'
        b'#[cfg(all(test, target_os = "linux"))]\n#[path = "imap_od7_order176a.rs"]\nmod order176a;\n',
    )
    fixed = support / "imap_od7_fixed_owners.rs"
    replace_once(fixed, b"struct Plan {\n", b"pub(super) struct Plan {\n")
    replace_once(fixed, b"fn plan_contract(\n", b"pub(super) fn plan_contract(\n")
    replace_once(
        harness,
        b'        let daemons = if label == "od7-h4-ax42"\n'
        b'            && has_fixed_owners\n'
        b'            && std::env::var_os("HC_OD7_REPEAT_OBSERVATION").is_some()\n',
        b"        let daemons = if has_fixed_owners\n"
        b'            && (label == "od7-order176a-local"\n'
        b'                || (label == "od7-h4-ax42"\n'
        b'                    && std::env::var_os("HC_OD7_REPEAT_OBSERVATION").is_some()))\n',
    )
    append = b'''
#[cfg(feature = "od7-read-trace")]
pub(super) async fn order176a_observe(
    http: &reqwest::Client,
    roster: &Roster,
    archived: &Value,
    pinned: &schedule::Placement,
) -> Result<Value, String> {
    let observed = observation::observe(http, roster).await?;
    let reference = &archived["reference"];
    let owners: Vec<Pair> = serde_json::from_value(reference["owners"].clone())
        .map_err(|error| error.to_string())?;
    let map_sha256 = map_digest(roster, observed.leader_slot, &observed.owners);
    let same_pairs = owners.len() == PARTITIONS && observed.owners == owners;
    let same_placement = &observed.placement == pinned;
    let same_digest = reference["map_sha256"] == map_sha256;
    let leader_two_term_one = observed.leader_slot == 2 && observed.placement.leader.term == 1;
    Ok(json!({
        "observation": observed,
        "map_sha256": map_sha256,
        "same_pairs": same_pairs,
        "same_placement": same_placement,
        "same_digest": same_digest,
        "leader_two_term_one": leader_two_term_one,
        "passed": same_pairs && same_placement && same_digest && leader_two_term_one,
    }))
}
'''
    with fixed.open("ab") as stream:
        stream.write(append)
    measurement = support / "imap_od7_measurement.rs"
    replace_once(
        measurement,
        b"    pub(super) observed_value_sha256: Option<String>,\n",
        b"    pub(super) observed_value_sha256: Option<String>,\n"
        b'    #[serde(skip_serializing_if = "Option::is_none")]\n'
        b"    pub(super) read_key_sha256: Option<String>,\n",
    )
    replace_once(
        measurement,
        b"            observed_value_sha256: None,\n",
        b"            observed_value_sha256: None,\n            read_key_sha256: None,\n",
    )
    planned = support / "imap_od7_planned.rs"
    replace_once(
        planned,
        b"    pub(super) fn new(plan: &CellPlan<'_>, clients: &[Hc2Client]) -> Arc<Self> {\n"
        b"        Arc::new(Self {\n",
        b"    pub(super) fn new(plan: &CellPlan<'_>, clients: &[Hc2Client]) -> Arc<Self> {\n"
        b"        Self::with_read_key_evidence(plan, clients, false)\n    }\n\n"
        b'    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]\n'
        b"    pub(super) fn new_for_order_smoke(plan: &CellPlan<'_>, clients: &[Hc2Client]) -> Arc<Self> {\n"
        b"        Self::with_read_key_evidence(plan, clients, true)\n    }\n\n"
        b"    fn with_read_key_evidence(\n"
        b"        plan: &CellPlan<'_>, clients: &[Hc2Client], record_read_key: bool,\n"
        b"    ) -> Arc<Self> {\n"
        b"        Arc::new(Self {\n            record_read_key,\n",
    )
    replace_once(
        planned,
        b"pub(super) struct Run {\n",
        b"pub(super) struct Run {\n    record_read_key: bool,\n",
    )
    replace_once(
        planned,
        b"            Operation::Get => {\n                row.primary.start_ns",
        b"            Operation::Get => {\n"
        b"                if self.record_read_key {\n"
        b"                    row.read_key_sha256 = Some(crate::sha256_hex(&key));\n                }\n"
        b"                row.primary.start_ns",
    )
    rust = support / "imap_od7_order176a.rs"
    with rust.open("xb") as stream:
        stream.write(Path(__file__).with_name("order.rs").read_bytes())

    outputs = [harness, rust, support / "imap_od7.rs", fixed, measurement, planned, *fixture_dir.iterdir()]
    lock = {
        "schema_version": 1,
        "diagnostic_only": True,
        "qualification": False,
        "source_sha256": SOURCE_SHA,
        "evidence_sha256": EVIDENCE_SHA,
        "order_csv_sha256": ORDER_SHA,
        "patched_source_before_sha256": original,
        "test_overlay_sha256": {
            p.relative_to(dest).as_posix(): digest(p) for p in outputs
        },
    }
    with (dest / "od7-order176a.json").open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(lock, stream, indent=2, sort_keys=True)
        stream.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "evidence", "ordinal", "dest"):
        parser.add_argument(name, type=Path)
    try:
        args = parser.parse_args()
        install(args.source, args.evidence, args.ordinal, args.dest)
    except (OSError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"§176a installation failed: {error}\n")


if __name__ == "__main__":
    main()
