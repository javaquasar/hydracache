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
    let check = fixed_owners::order176b_observe(http, roster, archived, pinned).await;
    fixed_owners::save(&output.join(format!("owners-{label}.json")), &check).unwrap();
    check.as_ref().is_ok_and(|value| value["passed"] == true)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "explicit local three-process §176b functional check only"]
async fn od7_order176b_loopback() {
    let output = evidence_path("HC_OD7_ORDER176B_LOOPBACK");
    assert_eq!(
        std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref(),
        Ok("1")
    );
    let position = Position::from_env()
        .unwrap()
        .expect("explicit local position");
    let cfg = tests::config(&position);
    position.validate(&cfg, Variant::E).unwrap();
    let blocks = cfg.fixed_blocks();
    let pinned = archived_placement().unwrap();
    let archived: Value = serde_json::from_slice(REFERENCE).unwrap();
    let roster = archived_roster().unwrap();
    position.check_roster(&roster, MAP_SHA).unwrap();
    assert!(roster.addresses().iter().all(|a| a.ip().is_loopback()));
    let plans = phase_plans(&pinned, position.measured, Some(&position)).unwrap();
    export_runtime(&output, &position, &plans).unwrap();
    write_json(&output.join("plan.json"), &plans.measurement).unwrap();
    let reference = json!({"binding":position.binding(),"plans":plans.receipts(),"map_sha256":MAP_SHA,
        "diagnostic_only":true, "qualification":false,"local_loopback":true,
        "dispatch_scope":"planned_only","grid_verified":false,"network":"loopback","netem":false,
        "block_index":0,"rate":RATE,"limit":PACED_LIMIT,"pacer_cpu":cpu::PACER_CPU});
    let reference_sha = crate::sha256_hex(&serde_json::to_vec(&reference).unwrap());
    write_json(&output.join("local.json"), &reference).unwrap();
    let _guard = crate::async_daemon_process_guard().await;
    let scratch = tempfile::Builder::new()
        .prefix("od7-order176b-private-")
        .tempdir_in(output.parent().unwrap())
        .unwrap();
    space(scratch.path(), 64 * MIB + 4 * MIB).unwrap();
    space(
        &output,
        ((position.warmup + position.measured) as u64) * 4096 + 8 * MIB,
    )
    .unwrap();
    let root = scratch.path().join("cluster");
    let _logs = MemberLogs {
        root: &root,
        output: &output,
    };
    crate::od7_s2::begin(&output).expect("fresh private S2 startup directory");
    let cluster = crate::MemberCluster::start_fixture(
        "od7-order176b-local",
        &crate::pki(),
        crate::MemberOptions {
            artifact_root: Some(root.clone()),
            minimum_owned_partitions: 8,
            fixed_owners: Some(roster.clone()),
            quickack_policy: Some(Variant::E.policy()),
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
        .all(|a| a.quickack_policy() == Variant::E.policy()));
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
    let preload = planned::preload(&plans.measurement, &cluster.clients).await;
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
        expected_value_sha256: crate::sha256_hex(&planned::payload(SEED, PAYLOAD_BYTES, 0)),
        diagnostic: None,
        cpu: None,
    };
    let arm = if cfg.order.starts_with('A') {
        cfg.arm_a
    } else {
        cfg.arm_b
    };
    let contracts = || {
        blocks[..2]
            .iter()
            .map(|block| {
                json!({"block":block,
        "contract":fixed_owners::plan_contract(block,&roster,plans.choose(block)).unwrap()})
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
            path: output.join(format!("owners-block-000-{name}-poll-successors.json")),
            adapters: &cluster.adapters,
            stamp: Stamp {
                quickack_variant: Variant::E,
                reference_sha256: reference_sha.clone(),
                map_sha256: MAP_SHA.into(),
            },
        };
        let count = if n == 0 {
            position.warmup
        } else {
            position.measured
        };
        let phase = runner
            .phase(Measure::from_plan(
                0,
                arm,
                Sensors::Off,
                count,
                n == 1,
                Some(cpu::PACER_CPU),
                Some(plans.choose(&blocks[n])),
                Some(&cluster.clients),
                Some(probe),
            ))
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
    passed = passed && stable && before == after && final_s2.as_ref().is_ok_and(|v| v == &initial);
    write_json(
        &output.join("result.json"),
        &json!({"passed":passed,"diagnostic_only":true,"qualification":false,
       "local_reference_sha256":reference_sha,"position":position.position,"index":0}),
    )
    .unwrap();
    assert!(passed, "see retained local phase and startup evidence");
}
