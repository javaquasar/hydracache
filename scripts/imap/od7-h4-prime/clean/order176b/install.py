"""Install §176b beside a fresh, verified snapshot of the diagnostic source."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import tarfile

SOURCE_SHA = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525"
EVIDENCE_SHA = "0b61f9d21ebaf4eee0213053877e0660ab7c79264544ab1a8023a621f09613a4"
ORDER_SHA = "aeb3a8e64997971b769166658bed127286858fe0f2d1b659784200b36a6fd196"
MATRIX_SHA = "065c39355a369882f8f34203a2773bf9dace4019af8fd68a6a784b89a38d39a9"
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


def copy_new(path, contents):
    with path.open("xb") as stream:
        stream.write(contents)


def patch(path, before, after):
    replace_once(path, before.encode("utf-8"), after.encode("utf-8"))


def install(source, evidence, ordinal, matrix, dest):
    for path, expected in ((source, SOURCE_SHA), (evidence, EVIDENCE_SHA),
                           (ordinal, ORDER_SHA), (matrix, MATRIX_SHA)):
        check_file(path, expected)

    with tarfile.open(source, "r:gz") as src, tarfile.open(evidence, "r:gz") as ev:
        files = file_index(src)
        names = ("evidence/plan.json", "evidence/owners-reference.json")
        for name in names:
            if sum(x.name == name and x.isfile() for x in ev.getmembers()) != 1:
                raise ValueError(f"evidence missing unique regular {name}")
        inputs = {Path(n).name: ev.extractfile(n).read() for n in names}
        dest.mkdir()
        for name, member in files.items():
            path = dest / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with src.extractfile(member) as reader, path.open("xb") as writer:
                shutil.copyfileobj(reader, writer)
            path.chmod(member.mode & 0o777)

    support = dest / SUPPORT
    inputs["order.csv"] = ordinal.read_bytes()
    inputs["matrix.csv"] = matrix.read_bytes()
    fixture_dir = support / "order176b_inputs"
    fixture_dir.mkdir()
    for name, contents in inputs.items():
        copy_new(fixture_dir / name, contents)

    runner = support / "imap_od7_ax42.rs"
    fixed = support / "imap_od7_fixed_owners.rs"
    originals = {p.relative_to(dest).as_posix(): digest(p) for p in (runner, fixed)}
    integrate_runner(runner)
    integrate_registration(fixed)
    harness = dest / TESTS / "hc2_daemon_process.rs"
    originals[harness.relative_to(dest).as_posix()] = digest(harness)
    replace_once(
        harness,
        b'        let daemons = if label == "od7-h4-ax42"\n'
        b'            && has_fixed_owners\n'
        b'            && std::env::var_os("HC_OD7_REPEAT_OBSERVATION").is_some()\n',
        b"        let daemons = if has_fixed_owners\n"
        b'            && (label == "od7-order176b-local"\n'
        b'                || (label == "od7-h4-ax42"\n'
        b'                    && std::env::var_os("HC_OD7_REPEAT_OBSERVATION").is_some()))\n',
    )
    append = b'''
#[cfg(feature = "od7-read-trace")]
pub(super) async fn order176b_observe(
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

    tools = Path(__file__).parent
    rust = support / "imap_od7_order176b.rs"
    copy_new(rust, (tools / "order.rs").read_bytes())
    changed = [runner, fixed, harness, rust, *fixture_dir.iterdir()]
    local_module = support / "imap_od7_order176b_local.rs"
    copy_new(local_module, (tools / "local.rs").read_bytes())
    with rust.open("ab") as stream:
        stream.write(b'\n#[cfg(test)]\n#[path = "imap_od7_order176b_local.rs"]\nmod local;\n')
    changed.append(local_module)

    untouched = {f"{SUPPORT.as_posix()}/{name}.rs": digest(support / f"{name}.rs")
                 for name in ("imap_od7_measurement", "imap_od7_planned", "imap_od7_ax42_timer")}
    lock = {
        "schema_version": 1,
        "diagnostic_only": True,
        "qualification": False,
        "execution_authorized": False,
        "source_sha256": SOURCE_SHA,
        "evidence_sha256": EVIDENCE_SHA,
        "order_csv_sha256": ORDER_SHA,
        "matrix_csv_sha256": MATRIX_SHA,
        "patched_source_before_sha256": originals,
        "unchanged_measured_files_sha256": untouched,
        "test_overlay_sha256": {p.relative_to(dest).as_posix(): digest(p) for p in changed},
    }
    copy_new(dest / "od7-order176b.json",
             (json.dumps(lock, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def integrate_runner(path):
    patch(path, '#[path = "imap_od7_ax42_cpu.rs"]\nmod cpu;',
          '#[path = "imap_od7_order176b.rs"]\npub(super) mod order176b;\n\n'
          '#[path = "imap_od7_ax42_cpu.rs"]\nmod cpu;')
    patch(path, """    cfg.validate_plan(variant)?;
    Ok(cfg.fixed_blocks())
}""", """    order176b::validate_configuration(&cfg, variant)?;
    cfg.validate_plan(variant)?;
    Ok(cfg.fixed_blocks())
}""")
    patch(path, """    stamp: &mut Option<Stamp>,
) -> Result<(), String> {
    let output""", """    stamp: &mut Option<Stamp>,
    selection: Option<&order176b::Position>,
) -> Result<(), String> {
    let output""")
    patch(path, """        let plan = schedule::CellPlan::build(
            placement,
            ("read", "owner", PAYLOAD_BYTES),
            "h4-ax42",
            SEED,
            cfg.operations_per_block,
        )?;
        write_json(&output.join("plan.json"), &plan)?;""", """        let plans = order176b::phase_plans(placement, cfg.operations_per_block, selection)?;
        let plan = &plans.measurement;
        write_json(&output.join("plan.json"), plan)?;
        if let Some(position) = selection {
            order176b::export_runtime(output, position, &plans)?;
        }""")
    patch(path, ".map(|block| (block, &plan))", ".map(|block| (block, plans.choose(block)))")
    patch(path, "planned::preload(&plan, &fixture.clients)", "planned::preload(plan, &fixture.clients)")
    patch(path, """        Some(plan)
    } else {
        None
    };
    let plan_sha256 = plan.as_ref().map(schedule::CellPlan::digest);""", """        Some(plans)
    } else {
        None
    };
    let plan_sha256 = plan.as_ref().map(|plans| plans.measurement.digest());""")
    patch(path, """                    &[(&blocks[index * 2], plan), (&blocks[index * 2 + 1], plan)]).await?;
            }
            let placement_before""", """                    &[(&blocks[index * 2], plan.choose(&blocks[index * 2])),
                      (&blocks[index * 2 + 1], plan.choose(&blocks[index * 2 + 1]))]).await?;
            }
            let placement_before""")
    patch(path, """            let get = || plan.as_ref().zip(fixture.as_ref()).map(|(plan, fixture)| planned::Run::new(plan,&fixture.clients));""",
          """            let clients = fixture.as_ref().map(|fixture| fixture.clients.as_slice());
            let warmup_plan = plan.as_ref().map(|plans| plans.choose(&blocks[index * 2]));
            let measurement_plan = plan.as_ref().map(|plans| plans.choose(&blocks[index * 2 + 1]));""")
    patch(path, """                match runner.phase(Measure {index,arm,sensors:Sensors::Off,count:cfg.warmup_operations,get:get(),
                    measured:false, pacer_cpu:cfg.control.pacer_cpu,plan:plan.as_ref(),fixed_probe:warmup_polls}).await {""",
          """                match runner.phase(Measure::from_plan(index, arm, Sensors::Off, cfg.warmup_operations,
                    false, cfg.control.pacer_cpu, warmup_plan, clients, warmup_polls)).await {""")
    patch(path, """                admission.check(&format!("block-{index:03}-before-issue"), &fixture.cluster,
                    &[(&blocks[index * 2 + 1], plan)]).await?;""",
          """                let checked = admission.check(&format!("block-{index:03}-before-issue"), &fixture.cluster,
                    &[(&blocks[index * 2 + 1], plan.choose(&blocks[index * 2 + 1]))]).await;
                if selection.is_none() {
                    checked?;
                } else if let Err(error) = checked {
                    // Retain the completed warmup and its first failure when admission
                    // rejects measurement. The owner receipt holds the admission error.
                    if issue.is_none() {
                        issue = Some(error);
                    }
                }""")
    patch(path, "if warmup_passed && readiness_at_window.as_ref().is_none_or(ready)",
          "if warmup_passed && issue.is_none() && readiness_at_window.as_ref().is_none_or(ready)")
    patch(path, """                    match runner.phase(Measure {index,arm,sensors,count:cfg.operations_per_block,get:get(),
                        measured:true,pacer_cpu:cfg.control.pacer_cpu,plan:plan.as_ref(),fixed_probe:measurement_polls}).await {""",
          """                    match runner.phase(Measure::from_plan(index, arm, sensors, cfg.operations_per_block,
                        true, cfg.control.pacer_cpu, measurement_plan, clients, measurement_polls)).await {""")
    patch(path, """            let block = json!({
                "schema_version":1,"index":index""", """            let mut block = json!({
                "schema_version":1,"index":index""")
    patch(path, """            write_json(&output.join(format!("block-{index:03}.json")), &block)?;""",
          """            if let Some(position) = selection {
                block["order176b"] = position.binding();
                block["warmup_plan_sha256"] = json!(warmup_plan.map(schedule::CellPlan::digest));
            }
            write_json(&output.join(format!("block-{index:03}.json")), &block)?;""")
    patch(path, """                    &[(&blocks[index * 2], plan), (&blocks[index * 2 + 1], plan)]).await?;
            }
            if !passed""", """                    &[(&blocks[index * 2], plan.choose(&blocks[index * 2])),
                      (&blocks[index * 2 + 1], plan.choose(&blocks[index * 2 + 1]))]).await?;
            }
            if !passed""")
    patch(path, """blocks.iter().map(|block| (block, plan)).collect::<Vec<_>>()""",
          """blocks.iter().map(|block| (block, plan.choose(block))).collect::<Vec<_>>()""")

    patch(path, """    write_json(&output.join("run.json"), &run)?;""",
          """    let mut run = run;
    if let Some(position) = selection {
        run["order176b"] = position.binding();
        run["diagnostic_only"] = json!(true);
        run["qualification"] = json!(false);
    }
    write_json(&output.join("run.json"), &run)?;""")
    patch(path, """    cfg.validate().expect("H4 AX42 preflight");""",
          """    let selection = order176b::validate_configuration(&cfg, Variant::from_env().unwrap())
        .expect("valid §176b position and AX42 configuration");
    // This overlay carries the runnable phase integration for local tests. A
    // separate registration and decision are required before issuing a stand run.
    assert!(selection.is_none(), "§176b stand execution is unissued");
    cfg.validate().expect("H4 AX42 preflight");""")
    patch(path, """        &mut stamp,
    ))""", """        &mut stamp,
        selection.as_ref(),
    ))""")

    patch(path, """impl BlockExecutor<'_> {
    async fn phase""",
          """impl<'a> Measure<'a> {
    fn from_plan(
        index: usize, arm: Arm, sensors: Sensors, count: usize, measured: bool,
        pacer_cpu: Option<usize>, plan: Option<&'a schedule::CellPlan<'a>>,
        clients: Option<&[hydracache_client_hc2::Hc2Client]>, fixed_probe: Option<FixedProbe<'a>>,
    ) -> Self {
        let get = plan.zip(clients).map(|(plan, clients)| planned::Run::new(plan, clients));
        Self {index, arm, sensors, count, get, measured, pacer_cpu, plan, fixed_probe}
    }
}

impl BlockExecutor<'_> {
    async fn phase""")


def integrate_registration(path):
    patch(path, "struct Plan {\n", "pub(super) struct Plan {\n")
    patch(path, "fn plan_contract(\n", "pub(super) fn plan_contract(\n")
    patch(path, """    cpu: Cpu,
}

fn require_variant""",
          """    cpu: Cpu,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    order176b: Option<Value>,
}

fn require_variant""")
    patch(path, """    let plans = blocks
        .iter()
        .map(|block| {
            Ok((
                block.name.clone(),
                plan_contract(block, &roster, &block.build(&placement)?)?,
            ))
        })""", """    #[cfg(feature = "od7-read-trace")]
    let selection = super::h4_ax42::order176b::Position::from_env()?;
    #[cfg(feature = "od7-read-trace")]
    let ordered = selection.as_ref().map(|position| {
        if std::env::var_os(AX42).is_none() {
            return Err("§176b registration needs its private configuration".into());
        }
        position.check_roster(&roster, &map_digest(&roster, leader_slot, &owners))?;
        let operations = blocks.iter().find(|block| !block.prefix).ok_or("missing measurement")?.count;
        super::h4_ax42::order176b::phase_plans(&placement, operations, Some(position))
    }).transpose()?;
    #[cfg(feature = "od7-read-trace")]
    let order176b = selection.as_ref().map(|position| position.binding());
    #[cfg(not(feature = "od7-read-trace"))]
    let order176b = None;
    let plans = blocks
        .iter()
        .map(|block| {
            #[cfg(feature = "od7-read-trace")]
            if let Some(plans) = &ordered {
                return Ok((block.name.clone(), plan_contract(block, &roster, plans.choose(block))?));
            }
            Ok((
                block.name.clone(),
                plan_contract(block, &roster, &block.build(&placement)?)?,
            ))
        })""")
    patch(path, """            build: build()?.0,
            cpu: Cpu {""", """            build: build()?.0,
            order176b,
            cpu: Cpu {""")
    patch(path, """        require_variant(&reference, Variant::from_env()?)?;
        if reference.schema_version""",
          """        require_variant(&reference, Variant::from_env()?)?;
        #[cfg(feature = "od7-read-trace")]
        let binding = super::h4_ax42::order176b::Position::from_env()?
            .as_ref().map(|position| position.binding());
        #[cfg(not(feature = "od7-read-trace"))]
        let binding = None;
        if reference.order176b != binding {
            return Err("fixed owner reference belongs to a different §176b position or scope".into());
        }
        if reference.schema_version""")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "evidence", "ordinal", "matrix", "dest"):
        parser.add_argument(name, type=Path)
    try:
        args = parser.parse_args()
        install(args.source, args.evidence, args.ordinal, args.matrix, args.dest)
    except (OSError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"§176b installation failed: {error}\n")


if __name__ == "__main__":
    main()
