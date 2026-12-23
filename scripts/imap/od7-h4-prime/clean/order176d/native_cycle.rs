//! Load a real preregistration before running the shared offline block cycle.

use super::*;

const MODEL: &str = "local_registered_model";
const WRONG_TERM: &str = "stale or changed term, S2 requires term 1";

struct ModelAdmission<'a> {
    native: fixed_owners::Admission,
    placement: &'a schedule::Placement,
}

impl ModelAdmission<'_> {
    fn stamp(&self) -> Stamp {
        self.native.stamp()
    }

    async fn check(
        &mut self,
        label: &str,
        cluster: &Cluster<'_>,
        phases: &[(&fixed_owners::Block, &schedule::CellPlan<'_>)],
    ) -> Result<(), String> {
        let scenario = cluster.scenario;
        let faults = scenario.faults;
        let targeted = |index: Option<usize>, boundary: &str| {
            index.is_some_and(|i| label == format!("block-{i:03}-{boundary}"))
        };
        let wrong_term = targeted(faults.before_issue, "before-issue")
            || targeted(faults.after, "after")
            || (label == "final" && faults.final_check);
        let sequence = scenario.events.borrow().len() as u64 + 1;
        let result =
            self.native
                .model_boundary(label, self.placement, phases, sequence, wrong_term);
        scenario.record("admission", json!({
            "label":label,"passed":result.is_ok(),"issue":result.as_ref().err(),"plans":phases.len()
        }));
        result
    }
}

fn variable(name: &str) -> Result<String, String> {
    std::env::var(name).map_err(|error| format!("{name}: {error}"))
}

fn validate_pin(name: &str) -> Result<String, String> {
    let pin = variable(name)?;
    if pin.len() != 64
        || !pin
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err(format!("{name}: expected lowercase SHA-256"));
    }
    Ok(pin)
}

fn inputs(evidence: &Path) -> Result<(Config, Position, String), String> {
    let native = PathBuf::from(variable("HYDRACACHE_OD7_H4_AX42_CONFIG")?);
    let registered = PathBuf::from(variable("HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG")?);
    if native != registered || !validate_absolute(&native) || !native.is_file() {
        return Err("registration and cycle config paths differ or are not regular".into());
    }
    let raw = fs::read(&native).map_err(|error| error.to_string())?;
    let hash = crate::sha256_hex(&raw);
    if hash != validate_pin("HC_OD7_ORDER176D_CONFIG_SHA256")? {
        return Err("config SHA-256 differs from controller input".into());
    }
    let cfg: Config = serde_json::from_slice(&raw).map_err(|error| error.to_string())?;
    if cfg.evidence_dir != evidence
        || !validate_absolute(&cfg.private_root)
        || cfg.private_root.starts_with(evidence)
        || evidence.starts_with(&cfg.private_root)
    {
        return Err("config evidence directory differs or private path overlaps".into());
    }
    if cfg.control.pacer_cpu != Some(cpu::PACER_CPU) {
        return Err("registered Linux pacer CPU differs".into());
    }
    let position = order176b::validate_configuration(&cfg, Variant::from_env()?)?
        .ok_or("native model requires a matrix position")?;
    Ok((cfg, position, hash))
}

fn scenario(case: &str, position: &Position) -> Result<(Faults, Option<&'static str>), String> {
    let (wanted, faults, result) = match case {
        "before-issue-late" => (
            "comparison-1-cap4",
            Faults {
                before_issue: Some(2),
                ..Default::default()
            },
            "diagnostic stopped after incomplete block 2",
        ),
        "warmup-and-before-issue" => (
            "aa-2-original",
            Faults {
                warmup: Some(1),
                before_issue: Some(1),
                cleanup: true,
                ..Default::default()
            },
            "diagnostic stopped after incomplete block 1",
        ),
        "measurement-failure" => (
            "comparison-2-original",
            Faults {
                measurement: Some(1),
                ..Default::default()
            },
            "diagnostic stopped after incomplete block 1",
        ),
        "after-block-failure" => (
            "comparison-2-cap4",
            Faults {
                after: Some(2),
                ..Default::default()
            },
            WRONG_TERM,
        ),
        "final-failure" => (
            "calibration-1-cap4",
            Faults {
                final_check: true,
                ..Default::default()
            },
            WRONG_TERM,
        ),
        "cleanup-failure" => (
            "calibration-1-original",
            Faults {
                cleanup: true,
                ..Default::default()
            },
            CLEANUP_FAILURE,
        ),
        _ if case == position.position => return Ok((Faults::default(), None)),
        _ => return Err("case is neither the selected position nor a known control".into()),
    };
    if position.position != wanted {
        return Err("control belongs to another position".into());
    }
    Ok((faults, Some(result)))
}

fn fields(mut row: Value, config_sha256: &str) -> Value {
    row["scope"] = json!(MODEL);
    row["synthetic"] = json!(true);
    row["diagnostic_only"] = json!(true);
    row["execution_authorized"] = json!(false);
    row["qualification"] = json!(false);
    row["config_sha256"] = json!(config_sha256);
    row
}

fn receipt(row: Value, stamp: &Stamp, config_sha256: &str) -> Value {
    let row = fields(row, config_sha256);
    if row.get("reference_sha256").is_none() {
        return stamp.attach(row);
    }
    assert_eq!(row["reference_sha256"], stamp.reference_sha256);
    assert_eq!(row["map_sha256"], stamp.map_sha256);
    assert_eq!(row["quickack_variant"], json!(stamp.quickack_variant));
    row
}

#[allow(clippy::too_many_arguments)]
async fn exercise_native(
    scenario: &Scenario,
    cfg: &Config,
    placement: &schedule::Placement,
    position: &Position,
    native: fixed_owners::Admission,
    blocks: Vec<fixed_owners::Block>,
    receipt_stamp: &Stamp,
    config_sha256: &str,
) -> Result<(), String> {
    let output = &scenario.output;
    let scratch = output;
    let roster = native.roster();
    let fixture = Some(Fixture {
        cluster: Cluster {
            scenario,
            daemons: std::array::from_fn(|i| (FakeProcess(1000 + i as u32), ())),
            spec: FakeSpec {
                names: roster.identities,
            },
            adapters: [(); 3],
        },
        placement,
        http: (),
        clients: [(); 3],
    });
    let runner = ScriptedRunner(scenario);
    let base_placement = placement;
    let placement = Some(base_placement.clone());
    let selection = Some(position);
    let plan = Some(phase_plans(
        base_placement,
        cfg.operations_per_block,
        selection,
    )?);
    let plans = plan.as_ref().unwrap();
    let all = blocks
        .iter()
        .map(|b| (b, plans.choose(b)))
        .collect::<Vec<_>>();
    let plan_sha256 = Some(plans.measurement.digest());
    let mut fixed = Some(ModelAdmission {
        native,
        placement: base_placement,
    });
    let admitted = fixed.as_ref().unwrap().native.validate_local_model(&all)?;
    fixed
        .as_mut()
        .unwrap()
        .check("before-preload", &fixture.as_ref().unwrap().cluster, &all)
        .await?;
    write_json(
        &output.join("native-admission.json"),
        &receipt(admitted, receipt_stamp, config_sha256),
    )?;
    fixed_owners::save(&output.join("plan.json"), &plans.measurement)?;
    export_runtime(output, position, plans)?;
    let mut server_trace: Option<Trace> = None;
    let netem = Some(Cleanup(scenario));
    let grid_admission = vec![0, 1, 2];
    let stamp = Some(receipt_stamp.clone());
    let processes: Vec<Process> = Vec::new();
    let decorate_cycle_receipt = |row| receipt(row, receipt_stamp, config_sha256);
    include!("imap_od7_176c_run_receipt.rs");
    include!("imap_od7_176c_stages.rs")
}

fn reject(output: &Path, stage: &str, issue: &str, config_sha256: &str) -> ! {
    write_json(
        &output.join("input-rejection.json"),
        &fields(
            json!({
                "passed":false,"stage":stage,"error":issue,"attempted_blocks":0
            }),
            config_sha256,
        ),
    )
    .unwrap();
    seal(output).unwrap();
    panic!("native cycle rejected at {stage}: {issue}");
}

#[tokio::test]
#[ignore = "explicit offline §176d registered transition model"]
async fn od7_order176d_native_cycle() {
    let output = PathBuf::from(variable("HC_OD7_ORDER176D_OUTPUT").unwrap());
    assert!(
        validate_absolute(&output)
            && output.is_dir()
            && !output.is_symlink()
            && output.read_dir().unwrap().next().is_none()
    );
    assert_eq!(
        std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref(),
        Ok("1")
    );
    let case = variable("HC_OD7_ORDER176D_CASE").unwrap();
    let requested = variable(POSITION_ENV).unwrap_or_default();
    let expected_cfg = variable("HC_OD7_ORDER176D_CONFIG_SHA256").unwrap_or_default();
    write_json(&output.join("scope.json"), &fields(json!({
        "schema_version":1,"case":case,"position":requested,
        "actual_io":false,"dispatch_scope":"planned_only","native_readiness":false,
        "cpu_scope":{"harness":"observed","members":"registered","grid":"registered"},
        "reference_scope":"native_admission","network":"model","grid_verified":false,"netem":false
    }),&expected_cfg)).unwrap();

    let (cfg, position, hash) =
        inputs(&output).unwrap_or_else(|e| reject(&output, "config", &e, &expected_cfg));
    let (faults, expected_error) =
        scenario(&case, &position).unwrap_or_else(|e| reject(&output, "case", &e, &hash));
    let expected_ref = validate_pin("HC_OD7_ORDER176D_REFERENCE_SHA256")
        .unwrap_or_else(|e| reject(&output, "reference_pin", &e, &hash));
    let mut stamp = None;
    let (blocks, native) = load_fixed_admission(&cfg, &mut stamp)
        .unwrap_or_else(|e| reject(&output, "native_admission", &e, &hash));
    let native = native.expect("schema 2 requires native admission");
    let receipt_stamp = stamp.expect("accepted native reference stamp");
    if receipt_stamp.reference_sha256 != expected_ref {
        reject(
            &output,
            "reference_pin",
            "native reference SHA-256 differs from controller input",
            &hash,
        );
    }
    let placement = archived_placement().unwrap();
    position
        .check_roster(&native.roster(), &receipt_stamp.map_sha256)
        .unwrap_or_else(|e| reject(&output, "native_roster", &e, &hash));
    let scenario = Scenario {
        scope: MODEL,
        output,
        faults,
        events: RefCell::default(),
    };
    let result = exercise_native(
        &scenario,
        &cfg,
        &placement,
        &position,
        native,
        blocks,
        &receipt_stamp,
        &hash,
    )
    .await;
    if !cfg.evidence_dir.join("run.json").is_file() {
        let reason = result
            .as_ref()
            .err()
            .map(String::as_str)
            .unwrap_or("missing run receipt");
        reject(&cfg.evidence_dir, "registered_inputs", reason, &hash);
    }
    write_json(
        &cfg.evidence_dir.join("events.json"),
        &*scenario.events.borrow(),
    )
    .unwrap();
    let stamp = Some(receipt_stamp.clone());
    let decorate_cycle_receipt = |row| receipt(row, &receipt_stamp, &hash);
    include!("imap_od7_176c_verdict.rs");
    assert_eq!(
        result.as_ref().err().map(String::as_str),
        expected_error,
        "{case}"
    );
}
