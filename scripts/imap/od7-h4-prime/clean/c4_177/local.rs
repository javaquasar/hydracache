//! First block of one selected row, strictly local. No registration or remote controller.
use super::*;
use fixed_owners::Roster;

fn evidence_path(name: &str) -> PathBuf {
    let path = PathBuf::from(
        std::env::var_os(name).expect("required absolute diagnostic output directory"),
    );
    assert!(path.is_absolute() && path.is_dir());
    assert_eq!(
        path.read_dir().unwrap().count(),
        0,
        "fresh empty evidence directory required"
    );
    path
}

struct MemberLogs<'a> {
    root: &'a Path,
    output: &'a Path,
}

impl Drop for MemberLogs<'_> {
    fn drop(&mut self) {
        for slot in 0..3 {
            let name = format!("member-{slot}.log");
            let path = self.root.join(&name);
            if path.is_file() {
                let result = (|| {
                    let mut input = std::fs::File::open(path)?;
                    let mut output = std::fs::File::create_new(self.output.join(name))?;
                    std::io::copy(&mut input, &mut output)
                })();
                if let Err(error) = result {
                    eprintln!("unable to preserve local member {slot} log: {error}");
                }
            }
        }
    }
}

async fn map_boundary(
    output: &Path,
    http: &reqwest::Client,
    roster: &Roster,
    archived: &Value,
    pinned: &Placement,
    label: String,
) -> bool {
    let check = fixed_owners::c4_observe(http, roster, archived, pinned).await;
    fixed_owners::save(&output.join(format!("owners-{label}.json")), &check).unwrap();
    check.as_ref().is_ok_and(|value| value["passed"] == true)
}

use schedule::Placement;

const MAP_SHA: &str = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77";
const INPUT: &[u8] = include_bytes!("c4_177.json");

#[derive(Deserialize)]
struct ArchivedPlacement {
    members: Vec<schedule::Member>,
    leader: crate::imap_od7_read_refusal::Leader,
    primary: Vec<usize>,
}

fn inputs() -> (Value, Placement, Roster) {
    let source: Value = serde_json::from_slice(INPUT).unwrap();
    let placement: ArchivedPlacement = serde_json::from_value(source["placement"].clone()).unwrap();
    let roster: Roster = serde_json::from_value(source["reference"]["roster"].clone()).unwrap();
    assert_eq!(source["reference"]["map_sha256"], MAP_SHA);
    assert_eq!(source["reference"]["leader_slot"], 2);
    assert_eq!(placement.leader.term, 1);
    assert!(roster.addresses().iter().all(|a| a.ip().is_loopback()));
    (
        source,
        Placement {
            members: placement.members,
            leader: placement.leader,
            primary: placement.primary,
        },
        roster,
    )
}

// Each ordinal selects an entire *planned* position. One local S2 triple stays alive throughout the position.
fn rows() -> Vec<(String, Config)> {
    let mut out = Vec::new();
    for (stage, cycle, order, pairs) in [
        (
            Stage::Calibration,
            1,
            "ABBA",
            [
                (128, Variant::B),
                (128, Variant::E),
                (4096, Variant::E),
                (4096, Variant::B),
            ],
        ),
        (
            Stage::PolicyComparison,
            1,
            "ABBABAAB",
            [
                (128, Variant::B),
                (128, Variant::E),
                (4096, Variant::E),
                (4096, Variant::B),
            ],
        ),
        (
            Stage::PolicyComparison,
            2,
            "BAABABBA",
            [
                (4096, Variant::B),
                (4096, Variant::E),
                (128, Variant::E),
                (128, Variant::B),
            ],
        ),
    ] {
        for (size, policy) in pairs {
            let short = stage == Stage::Calibration;
            let name = format!(
                "{}-c4-{}-{size}-{cycle}",
                if short { "cal" } else { "full" },
                if policy == Variant::B { "b" } else { "e" }
            );
            let arm = Arm {
                generator: Generator::C4,
                marked: false,
            };
            let cfg = Config {
                schema_version: 2,
                quickack_variant: Some(policy),
                observation_sensors: Some(Sensors::Off),
                kind: Kind::OwnerGet,
                stage,
                arm_a: arm,
                arm_b: arm,
                order: order.into(),
                operations_per_block: if short { SHORT_COUNT } else { FULL_COUNT },
                warmup_operations: if short {
                    schedule::PARTITIONS
                } else {
                    SHORT_COUNT
                },
                payload_bytes: Some(size),
                evidence_dir: PathBuf::from("/tmp/c4-177-evidence"),
                private_root: PathBuf::from("/tmp/c4-177-private"),
                network: Network::PrivateNetns {
                    namespace_inode: 2,
                    host_namespace_inode: 1,
                    netem_hook: PathBuf::new(),
                },
                control: Control {
                    stop_file: Some("/tmp/c4-177-stop".into()),
                    placement_request: Some("/tmp/c4-177-request".into()),
                    placement_ready: Some("/tmp/c4-177-ready".into()),
                    placement_post_request: Some("/tmp/c4-177-post-request".into()),
                    placement_post_ready: Some("/tmp/c4-177-post-ready".into()),
                    pacer_cpu: Some(cpu::PACER_CPU),
                },
            };
            cfg.validate_plan(policy).unwrap();
            out.push((name, cfg));
        }
    }
    out
}

#[test]
fn c4_177_negative() {
    for (_, mut cfg) in rows() {
        let v = cfg.quickack_variant.unwrap();
        let size = cfg.payload_bytes;
        for bad in [None, Some(127), Some(4095)] {
            cfg.payload_bytes = bad;
            assert!(cfg.validate_plan(v).is_err());
        }
        cfg.payload_bytes = size;
        cfg.arm_b.marked = true;
        assert!(cfg.validate_plan(v).is_err());
        cfg.arm_b = cfg.arm_a;
        cfg.arm_b.generator = Generator::C1;
        assert!(cfg.validate_plan(v).is_err());
        cfg.arm_b = cfg.arm_a;
        cfg.observation_sensors = None;
        assert!(cfg.validate_plan(v).is_err());
        cfg.observation_sensors = Some(Sensors::Off);
        cfg.quickack_variant = Some(Variant::A);
        assert!(cfg.validate_plan(Variant::A).is_err());
        cfg.quickack_variant = Some(v);
        cfg.control.pacer_cpu = Some(5);
        assert!(cfg.validate_plan(v).is_err());
    }
}

#[test]
#[ignore = "explicit C4 contract export only"]
fn c4_177_contracts() {
    let output = evidence_path("HC_C4_EXPORT");
    let (_, pinned, roster) = inputs();
    for (id, cfg) in rows() {
        let blocks = cfg.fixed_blocks();
        let warm = blocks[0].build(&pinned).unwrap();
        let full = blocks[1].build(&pinned).unwrap();
        assert_eq!(warm.slots, full.slots[..warm.slots.len()]);
        assert_eq!(warm.keys, full.keys);
        let mut contracts = Vec::new();
        for b in &blocks {
            let plan = if b.prefix { &warm } else { &full };
            let contract = fixed_owners::plan_contract(b, &roster, plan).unwrap();
            // The common measurement plan must also yield the identical warmup prefix.
            let prefix = fixed_owners::plan_contract(b, &roster, &full).unwrap();
            assert_eq!(contract, prefix);
            contracts.push(json!({"block":b, "contract":contract}));
        }
        write_json(
            &output.join(format!("{id}.json")),
            &json!({
                "position":id, "policy":cfg.quickack_variant,"payload_bytes":cfg.payload_bytes,
                "map_sha256":MAP_SHA,"contracts":contracts,"qualification":false,
                "local_plan_only":true,"stand_authorized":false,
                "warmup":warm.digest(), "measurement":full.digest()
            }),
        )
        .unwrap();
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "explicit S2 loopback only"]
async fn c4_177_loopback() {
    let output = evidence_path("HC_C4_LOOPBACK");
    assert_eq!(
        std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref(),
        Ok("1")
    );
    let name = std::env::var("HC_C4_POSITION").unwrap();
    let (_, cfg) = rows()
        .into_iter()
        .find(|r| r.0 == name)
        .expect("unknown C4 position");
    let policy = cfg.quickack_variant.unwrap();
    let size = cfg.payload_bytes.unwrap();
    let blocks = cfg.fixed_blocks();
    let (archived, pinned, roster) = inputs();
    let plans = [
        blocks[0].build(&pinned).unwrap(),
        blocks[1].build(&pinned).unwrap(),
    ];
    assert_eq!(plans[0].slots, plans[1].slots[..plans[0].slots.len()]);
    assert_eq!(plans[0].keys, plans[1].keys);
    let _guard = crate::async_daemon_process_guard().await;
    let scratch = tempfile::Builder::new()
        .prefix("od7-c4-177-private-")
        .tempdir_in(output.parent().unwrap())
        .unwrap();
    space(scratch.path(), 64 * MIB + 4 * MIB).unwrap();
    space(
        &output,
        (blocks.iter().map(|b| b.count).sum::<usize>() as u64) * 4096 + 64 * MIB,
    )
    .unwrap();
    let root = scratch.path().join("cluster");
    let _logs = MemberLogs {
        root: &root,
        output: &output,
    };
    crate::od7_s2::begin(&output).expect("fresh private S2 startup directory");
    let cluster = crate::MemberCluster::start_fixture(
        "od7-c4-177-local",
        &crate::pki(),
        crate::MemberOptions {
            artifact_root: Some(root.clone()),
            minimum_owned_partitions: 8,
            fixed_owners: Some(roster.clone()),
            quickack_policy: Some(policy.policy()),
            ..Default::default()
        },
    )
    .await;
    assert_eq!(cluster.spec.addresses, roster.addresses());
    assert_eq!(cluster.spec.names, roster.identities);
    assert_eq!(cluster.adapters.len(), 3);
    assert!(cluster
        .adapters
        .iter()
        .all(|a| a.quickack_policy() == policy.policy()));
    let s2 = crate::od7_s2::verified(&cluster.daemons);
    write_json(&output.join("s2-admission.json"), &s2).unwrap();
    let initial = s2.unwrap();
    let http = reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap();
    let check = |label: &str| {
        map_boundary(
            &output,
            &http,
            &roster,
            &archived,
            &pinned,
            label.to_owned(),
        )
    };
    assert!(check("initial").await);
    tokio::time::sleep(Duration::from_millis(500)).await;
    assert!(check("preload").await);
    let preload = planned::preload(&plans[1], &cluster.clients).await;
    write_json(&output.join("preload.json"), &preload).unwrap();
    assert_eq!(preload.unwrap(), 271);
    let mut processes = vec![Process {
        pid: std::process::id(),
        role: "generator",
        slot: None,
    }];
    for slot in 0..3 {
        processes.push(Process {
            pid: cluster.daemons[slot].0.id(),
            role: "member",
            slot: Some(slot),
        });
    }
    let runner = BlockExecutor {
        processes,
        stop: StopGuard::start(None),
        expected_value_sha256: crate::sha256_hex(&planned::payload(SEED, size, 0)),
        diagnostic: None,
        cpu: None,
    };
    for (index, label) in cfg.order.chars().enumerate() {
        let output_root = &output;
        let output = output_root.join(format!("block-{index:03}"));
        std::fs::create_dir(&output).unwrap();
        // Copies of the single startup observations, not fresh per-block admissions.
        for file in [
            "s2-admission.json",
            "preload.json",
            "owners-initial.json",
            "owners-preload.json",
        ] {
            std::fs::copy(output_root.join(file), output.join(file)).unwrap();
        }
        let check = |label: &str| {
            map_boundary(
                &output,
                &http,
                &roster,
                &archived,
                &pinned,
                label.to_owned(),
            )
        };
        write_json(&output.join("warmup-plan.json"), &plans[0]).unwrap();
        write_json(&output.join("plan.json"), &plans[1]).unwrap();
        let hz = command("getconf", &["CLK_TCK"])
            .unwrap()
            .trim()
            .parse::<u64>()
            .unwrap();
        let reference = json!({"position":name, "policy":policy, "payload_bytes":size,
        "map_sha256":MAP_SHA, "roster":roster,"clk_tck":hz,"stage":cfg.stage, "order":cfg.order,
        "warmup":plans[0].digest(),"measurement":plans[1].digest(),
        "diagnostic_only":true,"qualification":false,"local_loopback":true,
        "dispatch_scope":"planned_only","grid_verified":false,"network":"loopback","netem":false,
        "block_index":index,"rate":null,"limit":4,"pacer_cpu":cpu::PACER_CPU});
        let reference_sha = crate::sha256_hex(&serde_json::to_vec(&reference).unwrap());
        write_json(&output.join("local.json"), &reference).unwrap();

        let arm = if label == 'A' { cfg.arm_a } else { cfg.arm_b };
        let contracts = || {
            blocks[index * 2..index * 2 + 2]
                .iter()
                .enumerate()
                .map(|(i, block)| {
                    json!({"block":block,
        "contract":fixed_owners::plan_contract(block,&roster,&plans[i]).unwrap()})
                })
                .collect::<Vec<_>>()
        };
        let before = contracts();
        write_json(&output.join("contracts-before.json"), &before).unwrap();
        let mut passed = check("before").await;
        for (n, name) in ["warmup", "measurement"].iter().enumerate() {
            if !passed {
                break;
            }
            if n == 1 && !check("before-issue").await {
                passed = false;
                break;
            }
            let probe = FixedProbe {
                path: output.join(format!(
                    "owners-block-{index:03}-{name}-poll-successors.json"
                )),
                adapters: &cluster.adapters,
                stamp: Stamp {
                    quickack_variant: policy,
                    reference_sha256: reference_sha.clone(),
                    map_sha256: MAP_SHA.into(),
                },
            };

            let count = blocks[2 * index + n].count;
            let get = planned::Run::with_value_lengths(&plans[n], &cluster.clients, true);
            let phase = runner
                .phase(Measure {
                    index,
                    arm,
                    sensors: Sensors::Off,
                    count,
                    measured: n == 1,
                    pacer_cpu: Some(cpu::PACER_CPU),
                    plan: Some(&plans[n]),
                    get: Some(get),
                    fixed_probe: Some(probe),
                })
                .await;
            let (data, ok, issue) = phase.unwrap_or_else(|e| (Value::Null, false, Some(e)));
            write_json(&output.join(format!("{name}.json")), &data).unwrap();
            write_json(&output.join(format!("{name}-issue.json")), &issue).unwrap();
            passed = ok && issue.is_none();
        }
        let after = contracts();
        write_json(&output.join("contracts-after.json"), &after).unwrap();
        let stable = check("after").await;
        let final_s2 = crate::od7_s2::verified(&cluster.daemons);
        write_json(&output.join("s2-final.json"), &final_s2).unwrap();
        passed =
            passed && stable && before == after && final_s2.as_ref().is_ok_and(|v| v == &initial);
        write_json(
            &output.join("result.json"),
            &json!({"passed":passed,"diagnostic_only":true,"qualification":false,
       "local_reference_sha256":reference_sha,"position":name,"index":index}),
        )
        .unwrap();
        assert!(passed, "see retained local phase and startup evidence");
    }
    write_json(
        &output.join("closed.json"),
        &json!({"position":name,"blocks":cfg.order.len(),
        "order":cfg.order,"passed":true,"network":"loopback","qualification":false,
        "clock_ticks":command("getconf",&["CLK_TCK"]).unwrap().trim().parse::<u64>().unwrap()}),
    )
    .unwrap();
}
