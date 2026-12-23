//! Pure native checks for the real-SDK C1 plan, and phase admission helpers.
use super::*;

pub(super) fn clean_env<'a>(keys: impl IntoIterator<Item = &'a str>) -> Result<(), String> {
    let bad = keys.into_iter().any(|key| {
        key.starts_with("HYDRACACHE_OD7_LOCAL_TRACE")
            || key.starts_with("HC_OD7_LOCAL_STARTUP")
            || key.starts_with("HC_OD7_S2_")
            || matches!(key, "HYDRACACHE_OD7_HC2_CLIENT_TRACE"
                | "HYDRACACHE_OD7_H4_PRIME_OBSERVER_DIR" | "OD7_156_DIR"
                | "HYDRACACHE_OD7_READ_TRACE" | "HYDRACACHE_OD7_AX42_TRACE_CONTROL")
    });
    if bad { Err("clean C1 cannot use diagnostic overrides".into()) } else { Ok(()) }
}

pub(super) fn between<T: PartialEq, E>(
    before: &Option<Result<T, E>>,
    through: &Option<Result<T, E>>,
    stable: bool,
    ready: bool,
    reserved: bool,
) -> Result<(), String> {
    if !stable || !ready {
        return Err("clean C1 placement or readiness changed between phases".into());
    }
    if !before.as_ref().zip(through.as_ref())
        .is_some_and(|(a, b)| a.as_ref().ok().zip(b.as_ref().ok()).is_some_and(|(a, b)| a == b))
    {
        return Err("clean C1 mutation counters changed between phases".into());
    }
    if !reserved {
        return Err("clean C1 protected reserve is unavailable".into());
    }
    Ok(())
}

pub(super) fn require_space(root: &Path) -> bool {
    space(root, 64 * MIB).is_ok()
}

pub(super) fn require_running(path: &Path, observed: &AtomicBool) -> Result<(), String> {
    let active = match fs::symlink_metadata(path) {
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => false,
        _ => true,
    };
    if active || observed.load(Ordering::Acquire) {
        observed.store(true, Ordering::Release);
        return Err("clean C1 stop requested at phase boundary".into());
    }
    Ok(())
}

fn fixture() -> (schedule::Placement, fixed_owners::Roster) {
    #[derive(Deserialize)]
    struct Capture {
        members: Vec<schedule::Member>,
        leader: crate::imap_od7_read_refusal::Leader,
        primary: Vec<usize>,
    }
    let source: Value = serde_json::from_slice(include_bytes!("c1_inputs.json")).unwrap();
    let raw: Capture = serde_json::from_value(source["placement"].clone()).unwrap();
    let placement = schedule::Placement { members: raw.members, leader: raw.leader, primary: raw.primary };
    (placement, serde_json::from_value(source["roster"].clone()).unwrap())
}

fn config(stage: Stage, variant: Variant, order: &str, size: Option<usize>) -> Config {
    let short = stage == Stage::Calibration;
    let arm = json!({"generator":"c1","marked":false});
    serde_json::from_value(json!({
        "schema_version":2, "quickack_variant":variant, "payload_bytes":size,
        "observation_sensors":"off","kind":"owner_get","stage":stage,"arm_a":arm,"arm_b":arm,
        "order":order,"operations_per_block":if short { SHORT_COUNT } else { REPEAT_C1_COUNT },
        "warmup_operations":if short { schedule::PARTITIONS } else { SHORT_COUNT },
        "evidence_dir":"/od7-check/evidence","private_root":"/od7-check/private",
        "network":{"kind":"private_netns","namespace_inode":2,"host_namespace_inode":1,"netem_hook":"/od7-check/netem"},
        "control":{"pacer_cpu":cpu::PACER_CPU,"stop_file":"/od7-check/stop",
                   "placement_request":"/od7-check/before","placement_ready":"/od7-check/before-ready",
                   "placement_post_request":"/od7-check/after","placement_post_ready":"/od7-check/after-ready"}
    })).unwrap()
}

fn output(label: &str, value: &Value) {
    let dir = PathBuf::from(std::env::var_os("OD7_C1_PLAN_EXPORT_182").unwrap());
    assert!(dir.is_absolute() && dir.is_dir());
    write_json(&dir.join(label), value).unwrap();
}

#[test]
#[ignore = "read only local C1 plan export"]
fn local182_plan() {
    let (placement, roster) = fixture();
    let mut phases = Vec::new();
    let mut proposals = Vec::new();
    let mut requests = [0, 0];
    for (stage, cycle, order, choices, stage_name) in [
        (Stage::Calibration,1,"ABBA","BE","cal"),
        (Stage::Aa,1,"ABBABAAB","BE","aa"),
        (Stage::Aa,2,"BAABABBA","EB","aa"),
        (Stage::Aa,3,"BAABABBA","EB","aa"),
        (Stage::Aa,4,"ABBABAAB","BE","aa"),
        (Stage::PolicyComparison,1,"ABBABAAB","BE","pair"),
        (Stage::PolicyComparison,2,"BAABABBA","EB","pair"),
    ] {
        for policy in choices.chars() {
            let variant = if policy == 'B' { Variant::B } else { Variant::E };
            let cfg = config(stage, variant, order, Some(4096));
            cfg.validate_plan(variant).unwrap();
            let blocks = cfg.fixed_blocks();
            assert_eq!(blocks.len(), if stage == Stage::Calibration { 8 } else { 16 });
            let position = format!("draft179-c1-4096-{stage_name}-{cycle}-{policy}");
            proposals.push(json!({"position":position,"policy":policy,"order":order,"phase_count":blocks.len()}));
            for block in &blocks {
                let plan = block.build(&placement).unwrap();
                let full = schedule::CellPlan::build(
                    &placement, ("read", "owner", cfg.payload_bytes()), "h4-ax42", SEED, cfg.operations_per_block
                ).unwrap();
                let contract = fixed_owners::plan_contract(block, &roster, &plan).unwrap();
                let runtime = fixed_owners::plan_contract(block, &roster, &full).unwrap();
                assert_eq!(serde_json::to_value(&contract).unwrap(), serde_json::to_value(runtime).unwrap());
                assert_eq!(plan.payload_bytes, 4096);
                assert_eq!(block.dispatch["mode"],"closed");
                assert_eq!(block.dispatch["limit"],1);
                assert!(block.dispatch["rate"].is_null());
                assert_eq!(block.dispatch["sdk_request_stages_observed"], false);
                assert_eq!(block.dispatch["server_request_events_observed"], false);
                assert_eq!(block.dispatch["label"].as_str().unwrap().len(),1);
                let value = planned::payload(plan.seed, plan.payload_bytes, 0);
                assert_eq!(value.len(),4096);
                requests[usize::from(!block.prefix)] += block.count;
                phases.push(json!({"position":position,"part":block.name,"count":block.count,
                    "label":block.dispatch["label"], "plan":plan.digest(),"contract":contract,
                    "value_sha256":crate::sha256_hex(&value),"payload_bytes":value.len()}));
            }
        }
    }
    assert_eq!((proposals.len(), phases.len(), requests), (14,208,[100472,1581056]));
    output("plans.json", &json!({"proposals":proposals, "phases":phases, "blocks":104,
        "planned":requests,"issued":0,"transport":"native SDK","admitted":false}));
}

#[test]
#[ignore = "read only local C1 defaults check"]
fn local182_legacy128() {
    let (placement, roster) = fixture();
    let cfg = config(Stage::Calibration, Variant::B, "ABBA", None);
    cfg.validate_plan(Variant::B).unwrap();
    let blocks = cfg.fixed_blocks();
    let plan = blocks[0].build(&placement).unwrap();
    let value = planned::payload(plan.seed, plan.payload_bytes, 0);
    assert_eq!(plan.payload_bytes,128);
    assert!(blocks[0].dispatch.get("payload_bytes").is_none());
    output("legacy128.json",&json!({"size":128,"rows":plan.slots.len(),
        "native_plan_sha256":plan.digest(),"value_sha256":crate::sha256_hex(&value),
        "contract":fixed_owners::plan_contract(&blocks[0],&roster,&plan).unwrap(),"issued_gets":0}));
}

#[test]
#[ignore = "read only local C1 admission refusals"]
fn local182_refusals() {
    let good = || config(Stage::Aa, Variant::B, "ABBABAAB", Some(4096));
    let mut cfg = good();
    cfg.arm_a.marked = true;
    assert!(cfg.validate_plan(Variant::B).is_err());
    let mut cfg = good();
    cfg.arm_a.generator = Generator::Linux;
    cfg.arm_b.generator = Generator::Linux;
    assert!(cfg.validate_plan(Variant::B).is_err());
    let mut cfg = good();
    cfg.payload_bytes = Some(128);
    assert!(cfg.validate_plan(Variant::B).is_err());
    assert!(good().validate_plan(Variant::E).is_err());
    assert!(config(Stage::Calibration, Variant::B, "BAAB", Some(4096)).validate_plan(Variant::B).is_err());
    let mut cfg = good();
    cfg.observation_sensors = None;
    assert!(cfg.validate_plan(Variant::B).is_err());
    let mut cfg = good();
    cfg.network = Network::LocalLoopback;
    assert!(cfg.validate_plan(Variant::B).is_err());
    let mut cfg = good();
    cfg.control.stop_file = None;
    assert!(cfg.validate_plan(Variant::B).is_err());
    for key in ["HYDRACACHE_OD7_LOCAL_TRACE_BUFFER","HYDRACACHE_OD7_LOCAL_TRACE_FUTURE",
                "HYDRACACHE_OD7_HC2_CLIENT_TRACE","HYDRACACHE_OD7_H4_PRIME_OBSERVER_DIR",
                "HYDRACACHE_OD7_READ_TRACE", "HYDRACACHE_OD7_AX42_TRACE_CONTROL", "OD7_156_DIR"] {
        assert!(clean_env([key]).is_err());
    }
    assert!(clean_env(["HC_OD7_REPEAT_OBSERVATION"]).is_ok());
    // Distinct failure paths in the same function used between actual phases.
    let a = Some(Ok::<_, String>(vec![0u64;3]));
    let b = Some(Ok(vec![0,1,0]));
    assert!(between(&a,&a,true,true,true).is_ok());
    assert!(between(&a,&b,true,true,true).unwrap_err().contains("counters"));
    assert!(between(&a,&a,false,true,true).unwrap_err().contains("placement"));
    assert!(between(&a,&a,true,true,false).unwrap_err().contains("reserve"));
    let scratch = tempfile::tempdir().unwrap();
    let stop = scratch.path().join("stop");
    let stale_poller = AtomicBool::new(false);
    assert!(require_running(&stop,&stale_poller).is_ok());
    fs::write(&stop, []).unwrap();
    assert!(!stale_poller.load(Ordering::Acquire));
    assert!(require_running(&stop,&stale_poller).is_err());
    assert!(stale_poller.load(Ordering::Acquire));
    fs::remove_file(&stop).unwrap();
    assert!(require_running(&stop,&stale_poller).is_err());
    output("refusals.json",&json!({"rejected":["marked","linux","explicit_128","policy","cal_order",
        "sensor_absent","loopback","stop_absent","instrumentation","counter","placement","reserve","stop_before_phase"],
        "issued_gets":0}));
}

#[test]
#[ignore = "read only local C1 executable provenance"]
fn local182_bundle() {
    let exe = std::env::current_exe().unwrap().canonicalize().unwrap();
    let candidate = crate::c1_bundle::sibling(&exe).unwrap();
    assert_eq!(candidate, exe.with_file_name("daemon"));
    let missing = tempfile::tempdir().unwrap();
    assert!(crate::c1_bundle::sibling(&missing.path().join("harness")).is_err());
    crate::c1_bundle::bind().unwrap();
    assert_eq!(crate::c1_bundle::daemon(), candidate);
    output("bundle.json", &json!({"daemon_sha256":crate::sha256_hex(&fs::read(candidate).unwrap()),
        "relative_path":"daemon","checked_without_child":true,"issued_gets":0}));
}
