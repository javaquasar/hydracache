//! Exercise the same block transitions as execute, with deterministic local inputs.
//! The included code is extracted and checked by install.py.

use std::cell::RefCell;

use super::*;

const SCOPE: &str = "local_scripted_transitions";
const WARMUP_FAILURE: &str = "local control: warmup returned a failed phase";
const ISSUE_FAILURE: &str = "local control: before-issue admission rejected";
const MEASURE_FAILURE: &str = "local control: measurement returned a failed phase";
const AFTER_FAILURE: &str = "local control: after-block admission rejected";
const FINAL_FAILURE: &str = "local control: final admission rejected";
const CLEANUP_FAILURE: &str = "local control: cleanup failed";

#[derive(Clone, Copy, Default)]
struct Faults {
    warmup: Option<usize>,
    before_issue: Option<usize>,
    measurement: Option<usize>,
    after: Option<usize>,
    final_check: bool,
    cleanup: bool,
}

struct Scenario {
    output: PathBuf,
    faults: Faults,
    events: RefCell<Vec<Value>>,
}

impl Scenario {
    fn record(&self, event: &str, data: Value) {
        let mut events = self.events.borrow_mut();
        let sequence = events.len();
        events.push(json!({"event":event,"sequence":sequence,"data":data}));
    }
}

struct FakeProcess(u32);

impl FakeProcess {
    fn id(&self) -> u32 {
        self.0
    }
}

struct FakeSpec {
    names: [String; 3],
}

struct Cluster<'a> {
    scenario: &'a Scenario,
    daemons: [(FakeProcess, ()); 3],
    spec: FakeSpec,
    adapters: [(); 3],
}

struct Fixture<'a> {
    cluster: Cluster<'a>,
    placement: &'a schedule::Placement,
    http: (),
    clients: [(); 3],
}

impl Fixture<'_> {
    async fn placement(&self) -> Result<schedule::Placement, String> {
        self.cluster.scenario.record("placement", Value::Null);
        Ok(self.placement.clone())
    }

    async fn readiness(&self) -> Result<Vec<Value>, String> {
        self.cluster.scenario.record("readiness", Value::Null);
        let epoch = self.placement.leader.epoch;
        let witness = json!({
            "status":200,"scope":SCOPE,"imap":{"reason":"ready","epoch":epoch},
            "consensus":{"quorum_ok":true,"members":3,"voters":3,"voter_ids":[0,1,2],"epoch":epoch}
        });
        Ok(vec![witness; 3])
    }
}

struct Admission<'a> {
    roster: &'a fixed_owners::Roster,
}

impl Admission<'_> {
    fn stamp(&self) -> Stamp {
        Stamp {
            quickack_variant: Variant::E,
            reference_sha256: "scripted-local-input".into(),
            map_sha256: MAP_SHA.into(),
        }
    }

    async fn check(
        &mut self,
        label: &str,
        cluster: &Cluster<'_>,
        phases: &[(&fixed_owners::Block, &schedule::CellPlan<'_>)],
    ) -> Result<(), String> {
        let state = cluster.scenario;
        let faults = state.faults;
        let denied = |target: Option<usize>, boundary: &str| {
            target.is_some_and(|i| label == format!("block-{i:03}-{boundary}"))
        };
        let reason = if denied(faults.before_issue, "before-issue") {
            Some(ISSUE_FAILURE)
        } else if denied(faults.after, "after") {
            Some(AFTER_FAILURE)
        } else if label == "final" && faults.final_check {
            Some(FINAL_FAILURE)
        } else {
            None
        };
        let checks = phases
            .iter()
            .map(|(block, plan)| {
                let contract = fixed_owners::plan_contract(block, self.roster, plan)?;
                Ok::<_, String>(
                    json!({"block":block,"plan_sha256":plan.digest(),"contract":contract}),
                )
            })
            .collect::<Result<Vec<_>, _>>()?;
        state.record(
            "admission",
            json!({
                "label":label,"passed":reason.is_none(),"issue":reason,"plans":checks.len()
            }),
        );
        let record = json!({
            "scope":SCOPE,"label":label,"phases":checks,"passed":reason.is_none(),"issue":reason
        });
        write_json(&state.output.join(format!("owners-{label}.json")), &record)?;
        reason.map_or(Ok(()), |error| Err(error.into()))
    }
}

struct FixedProbe<'a> {
    path: PathBuf,
    adapters: &'a [()],
    stamp: Stamp,
}

struct Measure<'a> {
    index: usize,
    arm: Arm,
    sensors: Sensors,
    count: usize,
    measured: bool,
    pacer_cpu: Option<usize>,
    plan: Option<&'a schedule::CellPlan<'a>>,
    clients: Option<&'a [()]>,
    fixed_probe: Option<FixedProbe<'a>>,
}

impl<'a> Measure<'a> {
    #[allow(clippy::too_many_arguments)]
    fn from_plan(
        index: usize,
        arm: Arm,
        sensors: Sensors,
        count: usize,
        measured: bool,
        pacer_cpu: Option<usize>,
        plan: Option<&'a schedule::CellPlan<'a>>,
        clients: Option<&'a [()]>,
        fixed_probe: Option<FixedProbe<'a>>,
    ) -> Self {
        Self {
            index,
            arm,
            sensors,
            count,
            measured,
            pacer_cpu,
            plan,
            clients,
            fixed_probe,
        }
    }
}

struct ScriptedRunner<'a>(&'a Scenario);

impl ScriptedRunner<'_> {
    async fn phase(&self, measure: Measure<'_>) -> Result<(Value, bool, Option<String>), String> {
        let Measure {
            index,
            arm,
            sensors,
            count,
            measured,
            pacer_cpu,
            plan,
            clients,
            fixed_probe,
        } = measure;
        let plan = plan.ok_or("local cycle needs the real plan")?;
        assert_eq!(clients.unwrap().len(), 3);
        assert!(plan.slots.len() >= count);
        let name = if measured { "measurement" } else { "warmup" };
        let faults = self.0.faults;
        let reason = if measured && faults.measurement == Some(index) {
            Some(MEASURE_FAILURE)
        } else if !measured && faults.warmup == Some(index) {
            Some(WARMUP_FAILURE)
        } else {
            None
        };
        let evidence = json!({
            "scope":SCOPE,"synthetic":true,"index":index,"phase":name,"passed":reason.is_none(),
            "issue":reason,"declared_count":count,"plan_slot_count":plan.slots.len(),
            "plan_sha256":plan.digest(),"generator":arm.generator,"sensors":sensors.name(),
            "pacer_cpu":pacer_cpu,
        });
        self.0.record(name, evidence.clone());
        if let Some(probe) = fixed_probe {
            assert_eq!(probe.adapters.len(), 3);
            write_json(&probe.path, &probe.stamp.attach(evidence.clone()))?;
        }
        Ok((evidence, reason.is_none(), reason.map(str::to_owned)))
    }
}

struct Trace;

impl Trace {
    async fn gate(&mut self, enable: bool) -> Result<(), String> {
        assert!(!enable, "scripted OFF/OFF may never enable a trace");
        Ok(())
    }

    fn collect(&mut self) -> Value {
        panic!("scripted OFF/OFF may never collect a trace")
    }

    fn off_receipt(&self) -> Result<Value, String> {
        Ok(json!({"scope":SCOPE,"enabled":false}))
    }
}

struct Cleanup<'a>(&'a Scenario);

impl Cleanup<'_> {
    fn finish(self, output: &Path) -> Result<(), String> {
        let failed = self.0.faults.cleanup;
        self.0.record("cleanup", json!({"passed":!failed}));
        write_json(
            &output.join("cleanup-local.json"),
            &json!({"scope":SCOPE,"passed":!failed,"issue":failed.then_some(CLEANUP_FAILURE)}),
        )?;
        if failed {
            Err(CLEANUP_FAILURE.into())
        } else {
            Ok(())
        }
    }
}

async fn coordinate_placement(
    cluster: &Cluster<'_>,
    _request: Option<&Path>,
    _ready: Option<&Path>,
    _required: bool,
    notes: &Path,
) -> Result<(Value, Vec<usize>), String> {
    let ids = vec![0, 1, 2];
    let witness = json!({"scope":SCOPE,"slots":ids,"simulated":true});
    cluster.scenario.record("after-placement", witness.clone());
    write_json(notes, &witness)?;
    Ok((witness, ids))
}

async fn mutation_counts(_http: &(), cluster: &Cluster<'_>) -> Result<[u64; 3], String> {
    cluster.scenario.record("write-counters", Value::Null);
    Ok([0; 3])
}

fn space(_path: &Path, minimum: u64) -> Result<u64, String> {
    let bytes = 1024 * MIB;
    if minimum > bytes {
        return Err("scripted capacity below the requested reservation".into());
    }
    Ok(bytes)
}

fn command(name: &str, args: &[&str]) -> Result<String, String> {
    assert_eq!((name, args), ("getconf", &["CLK_TCK"][..]));
    Ok("100\n".into())
}

async fn exercise(
    scenario: &Scenario,
    cfg: &Config,
    base_placement: &schedule::Placement,
    roster: &fixed_owners::Roster,
    selection: Option<&Position>,
) -> Result<(), String> {
    let fixture = Some(Fixture {
        cluster: Cluster {
            scenario,
            daemons: std::array::from_fn(|i| (FakeProcess(1000 + i as u32), ())),
            spec: FakeSpec {
                names: std::array::from_fn(|i| format!("scripted-slot-{i}")),
            },
            adapters: [(); 3],
        },
        placement: base_placement,
        http: (),
        clients: [(); 3],
    });
    let runner = ScriptedRunner(scenario);
    let output = &scenario.output;
    let scratch = output;
    let blocks = cfg.fixed_blocks();
    let placement = Some(base_placement.clone());
    let mut fixed = Some(Admission { roster });
    let plan = Some(phase_plans(
        placement.as_ref().unwrap(),
        cfg.operations_per_block,
        selection,
    )?);
    let plan_sha256 = plan.as_ref().map(|plan| plan.measurement.digest());
    let mut server_trace: Option<Trace> = Some(Trace);
    let netem = Some(Cleanup(scenario));
    let grid_admission = vec![0, 1, 2];
    let stamp = fixed.as_ref().map(Admission::stamp);
    let processes: Vec<Process> = Vec::new();
    include!("imap_od7_176c_run_receipt.rs");
    include!("imap_od7_176c_stages.rs")
}

async fn run_case(
    directory: PathBuf,
    label: &str,
    position: &Position,
    legacy: bool,
    faults: Faults,
    expected_error: Option<&str>,
) -> Value {
    fs::create_dir(&directory).unwrap();
    let scenario = Scenario {
        output: directory,
        faults,
        events: RefCell::default(),
    };
    let mut cfg = tests::config(position);
    cfg.evidence_dir.clone_from(&scenario.output);
    position.validate(&cfg, Variant::E).unwrap();
    let selection = (!legacy).then_some(position);
    let placement = archived_placement().unwrap();
    let roster = archived_roster().unwrap();
    position.check_roster(&roster, MAP_SHA).unwrap();
    let plans = phase_plans(&placement, cfg.operations_per_block, selection).unwrap();
    write_json(
        &cfg.evidence_dir.join("scope.json"),
        &json!({"scope":SCOPE,"diagnostic_only":true,"qualification":false,
          "execution_authorized":false,"actual_io":false,"case":label,"position":position.position,
          "legacy":legacy,"warmup_plan_sha256":plans.choose(&cfg.fixed_blocks()[0]).digest(),
          "measurement_plan_sha256":plans.measurement.digest()}),
    )
    .unwrap();

    let result = exercise(&scenario, &cfg, &placement, &roster, selection).await;
    write_json(
        &cfg.evidence_dir.join("events.json"),
        &*scenario.events.borrow(),
    )
    .unwrap();
    let stamp = Some(Admission { roster: &roster }.stamp());
    include!("imap_od7_176c_verdict.rs");
    let error = result.as_ref().err().map(String::as_str);
    assert_eq!(error, expected_error, "{label}");
    let attempted_blocks = fs::read_dir(&cfg.evidence_dir)
        .unwrap()
        .filter_map(Result::ok)
        .filter(|file| file.file_name().to_string_lossy().starts_with("block-"))
        .count();
    json!({"case":label,"position":position.position,"legacy":legacy,
        "blocks":attempted_blocks,"error":error,"passed":result.is_ok()})
}

#[tokio::test]
#[ignore = "explicit offline §176c execution test"]
async fn od7_order176c_full_cycle() {
    let root = PathBuf::from(
        std::env::var_os("HC_OD7_ORDER176C_OUTPUT").expect("explicit fresh output directory"),
    );
    assert!(validate_absolute(&root) && root.is_dir() && root.read_dir().unwrap().next().is_none());
    let matrix = root.join("matrix");
    let controls = root.join("controls");
    fs::create_dir(&matrix).unwrap();
    fs::create_dir(&controls).unwrap();
    let positions = parse_matrix(MATRIX).unwrap();
    let mut rows = Vec::new();
    for position in &positions {
        rows.push(
            run_case(
                matrix.join(position.position),
                position.position,
                position,
                false,
                Faults::default(),
                None,
            )
            .await,
        );
    }
    let blocks: u64 = rows.iter().map(|row| row["blocks"].as_u64().unwrap()).sum();
    assert_eq!((rows.len(), blocks), (14, 104));
    let mut checks = Vec::new();
    for (name, id, legacy, faults, error, count) in [
        (
            "before-issue-late",
            "comparison-1-cap4",
            false,
            Faults {
                before_issue: Some(2),
                ..Default::default()
            },
            Some("diagnostic stopped after incomplete block 2"),
            3,
        ),
        (
            "warmup-and-before-issue",
            "aa-2-original",
            false,
            Faults {
                warmup: Some(1),
                before_issue: Some(1),
                cleanup: true,
                ..Default::default()
            },
            Some("diagnostic stopped after incomplete block 1"),
            2,
        ),
        (
            "measurement-failure",
            "comparison-2-original",
            false,
            Faults {
                measurement: Some(1),
                ..Default::default()
            },
            Some("diagnostic stopped after incomplete block 1"),
            2,
        ),
        (
            "after-block-failure",
            "comparison-2-cap4",
            false,
            Faults {
                after: Some(2),
                ..Default::default()
            },
            Some(AFTER_FAILURE),
            3,
        ),
        (
            "final-failure",
            "calibration-1-cap4",
            false,
            Faults {
                final_check: true,
                ..Default::default()
            },
            Some(FINAL_FAILURE),
            4,
        ),
        (
            "cleanup-failure",
            "calibration-1-original",
            false,
            Faults {
                cleanup: true,
                ..Default::default()
            },
            Some(CLEANUP_FAILURE),
            4,
        ),
        (
            "legacy-complete",
            "calibration-1-original",
            true,
            Faults::default(),
            None,
            4,
        ),
        (
            "legacy-before-issue",
            "calibration-1-original",
            true,
            Faults {
                before_issue: Some(1),
                ..Default::default()
            },
            Some(ISSUE_FAILURE),
            1,
        ),
    ] {
        let position = select(id).unwrap();
        let row = run_case(controls.join(name), name, &position, legacy, faults, error).await;
        assert_eq!(row["blocks"], count, "{name}");
        checks.push(row);
    }
    write_json(
        &root.join("summary.json"),
        &json!({"schema_version":1,"scope":SCOPE,"diagnostic_only":true,"qualification":false,
            "execution_authorized":false,"matrix_positions":14,"complete_blocks":104,
            "matrix":rows,"controls":checks}),
    )
    .unwrap();
}
