//! Test-only §179 export. Validate the real scheduler on an archived placement.
//! No fixture dispatch, sockets, daemons or live measurements.
use super::*;
use fixed_owners::Roster;
use schedule::Placement;

#[derive(Deserialize)]
struct Archived {
    members: Vec<schedule::Member>,
    leader: crate::imap_od7_read_refusal::Leader,
    primary: Vec<usize>,
}

fn configuration(stage: Stage, policy: Variant, order: &str) -> Config {
    let short = stage == Stage::Calibration;
    let arm = Arm { generator: Generator::C1, marked: false };
    let unused = |label: &str| PathBuf::from("/unused-179").join(label);
    Config {
        schema_version: 2,
        quickack_variant: Some(policy),
        observation_sensors: Some(Sensors::Off),
        kind: Kind::OwnerGet,
        stage,
        arm_a: arm,
        arm_b: arm,
        order: order.to_owned(),
        operations_per_block: if short { SHORT_COUNT } else { REPEAT_C1_COUNT },
        warmup_operations: if short { schedule::PARTITIONS } else { SHORT_COUNT },
        evidence_dir: unused("evidence"),
        private_root: unused("private"),
        network: Network::PrivateNetns {
            namespace_inode: 2,
            host_namespace_inode: 1,
            netem_hook: PathBuf::new(),
        },
        control: Control {
            stop_file: Some(unused("stop")),
            placement_request: Some(unused("request")),
            placement_ready: Some(unused("ready")),
            placement_post_request: Some(unused("post-request")),
            placement_post_ready: Some(unused("post-ready")),
            pacer_cpu: Some(cpu::PACER_CPU),
        },
    }
}

fn draft_blocks(cfg: &Config, size: usize) -> Result<Vec<fixed_owners::Block>, String> {
    let policy = cfg.quickack_variant.ok_or("no variant")?;
    cfg.validate_plan(policy)?;
    if size != 4096 || !matches!(policy, Variant::B | Variant::E)
        || cfg.observation_sensors != Some(Sensors::Off)
        || cfg.arm_a.generator != Generator::C1 || cfg.arm_b != cfg.arm_a
        || !cfg.network.isolated() || cfg.control.pacer_cpu != Some(cpu::PACER_CPU)
        || !matches!(cfg.stage, Stage::Calibration | Stage::Aa | Stage::PolicyComparison)
        || (cfg.stage == Stage::Calibration && cfg.order != "ABBA")
    {
        return Err("unregistered C1 draft".into());
    }
    let mut blocks = cfg.fixed_blocks();
    for block in &mut blocks {
        block.dispatch["payload_bytes"] = json!(size);
    }
    Ok(blocks)
}

#[test]
#[ignore = "local export only"]
fn local179_c1() {
    let output = PathBuf::from(std::env::var_os("OD7_EXPORT_179").unwrap());
    assert!(output.is_absolute() && output.is_dir());
    let src: Value = serde_json::from_slice(include_bytes!("c1_inputs.json")).unwrap();
    let raw: Archived = serde_json::from_value(src["placement"].clone()).unwrap();
    let roster: Roster = serde_json::from_value(src["roster"].clone()).unwrap();
    let pinned = Placement { members:raw.members, leader:raw.leader, primary:raw.primary };
    let mut phases = 0;
    for (stage, cycle, order, choices, name) in [
        (Stage::Calibration, 1, "ABBA", "BE", "cal"),
        (Stage::Aa, 1, "ABBABAAB", "BE", "aa"),
        (Stage::Aa, 2, "BAABABBA", "EB", "aa"),
        (Stage::Aa, 3, "BAABABBA", "EB", "aa"),
        (Stage::Aa, 4, "ABBABAAB", "BE", "aa"),
        (Stage::PolicyComparison, 1, "ABBABAAB", "BE", "pair"),
        (Stage::PolicyComparison, 2, "BAABABBA", "EB", "pair"),
    ] {
        for label in choices.chars() {
            let policy = if label == 'B' { Variant::B } else { Variant::E };
            let cfg = configuration(stage, policy, order);
            let id = format!("draft179-c1-4096-{name}-{cycle}-{label}");
            let blocks = draft_blocks(&cfg, 4096).unwrap();
            let warm = blocks[0].build(&pinned).unwrap();
            let full = blocks[1].build(&pinned).unwrap();
            assert_eq!(warm.payload_bytes, 4096);
            assert_eq!(full.payload_bytes, 4096);
            assert_eq!(warm.keys, full.keys);
            assert_eq!(warm.slots, full.slots[..warm.slots.len()]);
            let mut rows = vec![];
            for block in &blocks {
                let plan = if block.prefix { &warm } else { &full };
                let record = fixed_owners::plan_contract(block, &roster, plan).unwrap();
                assert_eq!(record, fixed_owners::plan_contract(block, &roster, &full).unwrap());
                rows.push(json!({"block":block,"contract":record}));
                phases += 1;
            }
            write_json(&output.join(format!("{id}.json")), &json!({
                "position":id, "policy":policy,"payload_bytes":4096,
                "value_sha256":crate::sha256_hex(&planned::payload(75007,4096,0)),
                "contracts":rows, "qualification":false, "execution_authorized":false,
                "warmup":warm.digest(), "measurement":full.digest()
            })).unwrap();
        }
    }
    assert_eq!(phases,208);
}

#[test]
fn local179_reject() {
    let mut cfg = configuration(Stage::Aa, Variant::B, "ABBABAAB");
    assert!(draft_blocks(&cfg,128).is_err());
    assert!(draft_blocks(&cfg,4095).is_err());
    cfg.operations_per_block = 12288;
    assert!(draft_blocks(&cfg,4096).is_err());
    cfg.operations_per_block = 16384;
    cfg.observation_sensors = None;
    assert!(draft_blocks(&cfg,4096).is_err());
    cfg.observation_sensors = Some(Sensors::Off);
    cfg.arm_b.marked = true;
    assert!(draft_blocks(&cfg,4096).is_err());
    cfg.arm_b = cfg.arm_a;
    cfg.quickack_variant = Some(Variant::D);
    assert!(draft_blocks(&cfg,4096).is_err());
    assert!(draft_blocks(&configuration(Stage::Calibration,Variant::E,"BAAB"),4096).is_err());
}
