//! Offline-tested opt-in local C1 fixture. No independent launcher.
use super::super::super::{
    ack_receipt::{Stamp, Variant, Window},
    h4_ax42::{local_h6_now, LocalH6},
};
use super::*;
use crate::od7_grid189::{h6_connections, validate_h6_connections};
use futures_util::FutureExt;
use hydracache_client_hc2::od7_pair;
use std::{
    collections::{BTreeMap, HashSet},
    panic::AssertUnwindSafe,
};

#[path = "imap_od7_local198.rs"]
mod cpu198;
use cpu198::loaded200;

const COUNT: usize = 100_000;
const LABEL: &str = "c1-off";

fn hash(path: impl AsRef<Path>) -> String {
    crate::hex_digest(&crate::od7_grid189::hash_file(path.as_ref()))
}

fn files(path: &Path) -> BTreeMap<String, String> {
    fs::read_dir(path)
        .unwrap()
        .map(|e| {
            let entry = e.unwrap();
            assert!(
                entry.file_type().unwrap().is_file(),
                "unexpected non-file in diagnostic output"
            );
            (entry.file_name().into_string().unwrap(), hash(entry.path()))
        })
        .collect()
}

fn order(position: &str) -> (usize, &'static [bool]) {
    match position {
        "aa" => (2, &[false; 8]),
        "c1" => (2, &[false, true]),
        "d1" => (0, &[false, true]),
        "d2" => (0, &[true, false]),
        "c2" => (2, &[true, false]),
        _ => panic!("invalid local H6 position"),
    }
}

fn within_budget(first: u64, second: u64) -> bool {
    first > 0 && second > 0 && 100 * u128::from(first.abs_diff(second)) <= 5 * u128::from(first)
}

fn aa_passed(blocks: &[Value]) -> bool {
    blocks.len() == 8
        && blocks
            .iter()
            .enumerate()
            .all(|(i, b)| b["marked"] == false && b["index"] == i + 1)
        && blocks.chunks_exact(2).all(|pair| {
            matches!((pair[0]["p99_ns"].as_u64(),pair[1]["p99_ns"].as_u64()),
        (Some(a),Some(b)) if within_budget(a,b))
        })
}

fn authorization(position: &str, fixture: &str, server: &str) -> Option<String> {
    if position == "aa" {
        return None;
    }
    let path = PathBuf::from(std::env::var_os("OD7_194_AA_FILE").expect("prior OFF/OFF evidence"));
    let pin = std::env::var("OD7_194_AA_SHA256").expect("prior OFF/OFF series hash");
    let bytes = fs::read(path).unwrap();
    assert_eq!(crate::sha256_hex(&bytes), pin);
    let series: Value = serde_json::from_slice(&bytes).unwrap();
    assert!(
        series["schema_version"] == 1
            && series["release_eligible"] == false
            && series["position"] == "aa"
            && series["fixture_sha256"] == fixture
            && series["build_sha256"] == server
            && series.get("cpu198_index_sha256").is_none()
            && series["aa_passed"] == true
            && aa_passed(series["blocks"].as_array().unwrap()),
        "OFF/OFF gate not passed"
    );
    Some(pin)
}

fn transport(capture: &od7_pair::Capture, issued: usize) -> Value {
    // Keep out-of-prefix evidence, even on failure. Never silently trim marked slots.
    let rows:Vec<_>=capture.rows.iter().enumerate().filter(|(id,r)|*id<issued || r.generation!=0
        || r.correlation!=0 || r.invoke_submit_ns.is_some() || r.grpc_send_poll_ns.is_some()
        || r.grpc_decoded_response_ns.is_some() || r.invoke_done_ns.is_some()).map(|(id,r)|
            json!({"id":id,"generation":r.generation,"correlation":r.correlation,
            "invoke_submit_ns":r.invoke_submit_ns,"grpc_request_stream_poll_ns":r.grpc_send_poll_ns,
            "grpc_decoded_response_ns":r.grpc_decoded_response_ns,"invoke_done_ns":r.invoke_done_ns})).collect();
    json!({"rows":rows,"repeated_stages":capture.repeated_stages,"tcp_wire":null})
}

fn valid_sdk(payload: &Value, ledger: &Phase, grid: &Value) -> bool {
    let Some(rows) = payload["rows"].as_array() else {
        return false;
    };
    let mut seen = HashSet::new();
    rows.len() == ledger.attempts.len()
        && payload["repeated_stages"] == 0
        && rows
            .iter()
            .zip(&ledger.attempts)
            .enumerate()
            .all(|(id, (r, a))| {
                let (Some(slot), Some(g), Some(c)) = (
                    a.endpoint_slot,
                    r["generation"].as_u64(),
                    r["correlation"].as_u64(),
                ) else {
                    return false;
                };
                let times = [
                    a.primary.start_ns,
                    r["invoke_submit_ns"].as_u64(),
                    r["grpc_request_stream_poll_ns"].as_u64(),
                    r["grpc_decoded_response_ns"].as_u64(),
                    r["invoke_done_ns"].as_u64(),
                    a.primary.reply_ns,
                ];
                a.id == id as u64
                    && r["id"] == id
                    && slot < 3
                    && a.owner_slot == Some(slot)
                    && g > 0
                    && grid["members"][slot]["connection_generation"] == g
                    && seen.insert((slot, g, c))
                    && times.iter().all(Option::is_some)
                    && times.is_sorted()
            })
}

fn stable_index(snapshot: &Value) -> u64 {
    let rows = snapshot["status"].as_array().unwrap();
    assert_eq!(rows.len(), 3);
    let index = rows[0]["commit"].as_u64().unwrap();
    assert!(rows.iter().all(|r| r["commit"] == index
        && r["applied"] == index
        && r["quorum"] == true
        && r["term"] == 1
        && r["leader"] == snapshot["placement"]["leader"]["node_id"]));
    index
}

struct Session<'a> {
    trace: &'a mut LocalH6,
    members: &'a crate::MemberCluster,
    grid: Value,
    position: &'a str,
    pids: [u32; 3],
    previous: Option<u64>,
    cpu: Option<cpu198::Observer>,
    diagnostic: &'a Path,
}

impl Session<'_> {
    async fn block(&mut self, driver: &Driver<'_>, index: usize, marked: bool) -> Value {
        crate::imap_od7::idle_guard::entering(crate::imap_od7::idle_guard::Path::Block);
        let series = self.position == loaded200::SERIES;
        let calibrating = self.position == loaded200::POSITION;
        if series {
            assert!(!marked && (1..=8).contains(&index) && self.cpu.is_some());
            assert_eq!(self.previous.is_none(), index == 1);
        } else if calibrating {
            loaded200::check_block(index, marked, self.cpu.is_some() && self.previous.is_none())
                .unwrap();
        }
        let out = driver.root.join(LABEL);
        fs::create_dir(&out).unwrap();
        let host = driver.host;
        assert!(!host.stop.load(Ordering::Acquire));
        self.trace.before_preload(self.pids).await.unwrap();
        let plan = CellPlan::build(
            &driver.placement,
            ("read", "owner", 128),
            LABEL,
            75007,
            COUNT,
        )
        .unwrap();
        let digest = plan.digest();
        save_sidecar(out.join("plan.json"), &plan);
        driver.preload(&plan, &out, &digest).await;
        if calibrating || series {
            let check = h6_connections(self.members).unwrap();
            let base = driver.root.parent().unwrap();
            let cpu = self.cpu.as_mut().unwrap();
            if series {
                save_sidecar(driver.root.join("prepared-connections.json"), &check);
                validate_h6_connections(
                    &read(base.join("cpu201-initial-connections.json")),
                    &check,
                )
                .unwrap();
                cpu.prepared201(index).expect("prepared before state GET");
            } else {
                save_sidecar(base.join("cpu200-prepared-connections.json"), &check);
                validate_h6_connections(
                    &read(base.join("cpu200-initial-connections.json")),
                    &check,
                )
                .unwrap();
                cpu.prepared200().expect("after preload, before state GET");
            }
            assert!(!host.stop.load(Ordering::Acquire));
        }
        local190::snapshot_checked(
            driver,
            &plan,
            &out.join("state-before.json"),
            series.then_some(host.stop),
        )
        .await;
        driver.observe("c1-off/before").await;
        let before = stable_index(&read(out.join("before.json")));
        if let Some(last) = self.previous {
            assert_eq!(before, last + 271, "unexpected inter-block write");
        }
        let connections = h6_connections(self.members).unwrap();
        save_sidecar(out.join("connections-before.json"), &connections);
        if series {
            validate_h6_connections(
                &read(driver.root.join("prepared-connections.json")),
                &connections,
            )
            .unwrap();
        }
        let stamp = Stamp {
            quickack_variant: Variant::E,
            reference_sha256: driver.registration.clone(),
            map_sha256: self.grid["map_sha256"].as_str().unwrap().to_owned(),
        };
        let run = planned::Run::new(&plan, host.clients);
        let mut dispatch = DispatchTrace::with_capacity(COUNT);
        let mut stop_reason = None;
        let mut observed = None;
        self.trace.begin(index, marked, self.pids).await.unwrap();
        let ack = Window::start(&self.members.adapters, stamp);
        if let Some(cpu) = self.cpu.as_mut() {
            cpu.before(index, &digest)
                .expect("CPU snapshot before issuance");
            if host.stop.load(Ordering::Acquire) {
                cpu.complete(index, Err(std::io::Error::other("stop before issuance")))
                    .unwrap();
            }
        }
        let clock = Clock::capture(START_LEAD);
        if calibrating || series {
            self.cpu
                .as_ref()
                .unwrap()
                .check_start200(clock.bridge_before_ns, clock.start_mono_ns)
                .expect("before GET fence");
        }
        let guard = marked.then(|| od7_pair::Guard::start(clock.start.into_std(), COUNT));
        let ledger = run_pair_until(
            COUNT,
            Mode::Closed,
            1,
            Completion::Rpc,
            PairObservation {
                clock,
                timer: None,
                stop: host.stop,
                at_window_end: &mut || {
                    observed = Some(local_h6_now());
                },
                stop_reason: &mut stop_reason,
            },
            &mut dispatch,
            |row: Attempt, start| {
                let run = run.clone();
                async move {
                    if marked {
                        od7_pair::within(row.id as usize, run.operation(row, start)).await
                    } else {
                        run.operation(row, start).await
                    }
                }
            },
            Some(clock.start + Duration::from_secs(32)),
        )
        .await;
        let drain = local_h6_now();
        // Keep this fallible result until the original phase ledger is safe on disk.
        let post = self.cpu.as_mut().map(|cpu| {
            cpu.after(index)?;
            if calibrating || series {
                cpu.check_end200(drain)?;
            }
            Ok(())
        });
        let capture = guard.map(od7_pair::Guard::finish);
        let marks = self
            .trace
            .finish(
                index,
                clock,
                dispatch.window_end_ns,
                ledger.elapsed_ns,
                observed.unwrap_or(0),
                drain,
            )
            .await;
        let evidence = PhaseEvidence {
            clock,
            timer: None,
            stop_reason,
            ledger,
            dispatch,
        };
        let profile = Profile {
            run_id: &driver.registration,
            seed: 75007,
            payload_bytes: 128,
            placement: &driver.placement,
        };
        cpu198::save_and_check(
            || save_phase(&out, profile, &digest, Mode::Closed, 1, &evidence),
            self.cpu.as_mut(),
            index,
            post,
            marks.is_ok() && evidence.stop_reason.is_none(),
        )
        .expect("CPU snapshot after drain");
        let ledger = &evidence.ledger;
        let n = ledger.attempts.len();
        let ack_result = ack.finish(&out.join("quickack.json"), LABEL, &plan, n);
        let sdk = capture
            .as_ref()
            .map(|c| transport(c, n))
            .unwrap_or(Value::Null);
        save_sidecar(out.join("transport.json"), &sdk);
        let marks = marks.unwrap();
        save_sidecar(out.join("marks.json"), &marks);
        ack_result.unwrap();
        let after = h6_connections(self.members).unwrap();
        save_sidecar(out.join("connections-after.json"), &after);
        validate_h6_connections(&connections, &after).unwrap();
        assert!(!host.stop.load(Ordering::Acquire) && evidence.stop_reason.is_none());
        assert!(
            !marked || valid_sdk(&sdk, ledger, &self.grid),
            "invalid SDK coverage"
        );
        if let Some(cpu) = self.cpu.as_mut() {
            let finalized = (|| -> std::io::Result<()> {
                let gate: Value = serde_json::from_slice(&fs::read(
                    self.diagnostic
                        .join(format!("h4-gate-{:03}.json", 2 * index)),
                )?)?;
                let count = |lo, hi| {
                    ledger
                        .attempts
                        .iter()
                        .filter(|a| a.done_ns.is_some_and(|ns| lo <= ns && ns < hi))
                        .count()
                };
                cpu.flush(index, json!({
                    "connected_ns": connections.as_array().unwrap().iter().filter_map(|v| v["sampled_mono_ns"].as_u64()).max(),
                    "bridge_ns":clock.bridge_before_ns,"start_ns":clock.start_mono_ns,
                    "drain_ns":drain,"gate_ns":gate["request_started_mono_ns"],
                    "after_ns":after.as_array().unwrap().iter().filter_map(|v| v["sampled_mono_ns"].as_u64()).min(),
                    "issued":n,"warm":count(0,2_000_000_000),"scored":count(2_000_000_000,32_000_000_000),
                    "drained":count(32_000_000_000,u64::MAX)
                }))
            })();
            cpu.complete(index, finalized)
                .expect("CPU boundary validation");
        }
        let rate = c1_rate(ledger);
        let mut samples: Vec<_> = ledger
            .attempts
            .iter()
            .filter(|a| matches!(a.done_ns, Some(2_000_000_000..32_000_000_000)))
            .map(|a| a.sample().unwrap())
            .collect();
        samples.sort_unstable();
        let p99 = samples[(samples.len() * 99).div_ceil(100) - 1];
        driver.observe("c1-off/after").await;
        local190::snapshot_checked(
            driver,
            &plan,
            &out.join("state-after.json"),
            series.then_some(host.stop),
        )
        .await;
        assert_eq!(
            read(out.join("state-before.json"))["keys"],
            read(out.join("state-after.json"))["keys"]
        );
        driver.observe("c1-off/after-readback").await;
        for name in ["after.json", "after-readback.json"] {
            assert_eq!(
                stable_index(&read(out.join(name))),
                before,
                "index changed during read"
            );
        }
        self.previous = Some(before);
        let receipt = out.join("h6-block.json");
        save_sidecar(
            receipt.clone(),
            &json!({"schema_version":1,"index":index,"position":self.position,
            "marked":marked,"arm":if marked {"B"} else {"A"},"run_id":driver.registration,"plan_sha256":digest,
            "issued":n,"server_marks":marks,"transport":sdk,"connections_before":connections,
            "connections_after":after,"quickack":read(out.join("quickack.json")),"p99_ns":p99,
            "files":files(&out),"actual_ops_per_sec":rate,"release_eligible":false}),
        );
        json!({"index":index,"marked":marked,"sha256":hash(receipt),"p99_ns":p99})
    }
}

pub(super) async fn execute(root: &Path, stop: Arc<AtomicBool>) {
    assert!(std::env::var_os("OD7_200_MODE").is_none());
    assert!(std::env::var_os("OD7_201_MODE").is_none());
    run_fixture(root, stop, None).await;
}

async fn run_fixture(root: &Path, stop: Arc<AtomicBool>, mode: Option<&str>) {
    let series_mode = mode == Some(loaded200::SERIES);
    let calibrating = mode == Some(loaded200::POSITION);
    let position = if let Some(name) = mode {
        name.to_string()
    } else {
        std::env::var("OD7_194_POSITION").unwrap()
    };
    let (leader, marks) = if series_mode {
        (2, &[false; 8][..])
    } else if calibrating {
        (2, &[false][..])
    } else {
        order(&position)
    };
    let fixture = hash(std::env::current_exe().unwrap());
    let server = hash(env!("CARGO_BIN_EXE_hydracache-server"));
    let (cpu_config, prior) = if mode.is_some() {
        (
            Some(loaded200::config(root, &fixture, &server, &position)),
            None,
        )
    } else {
        (
            cpu198::Config::registered(&position, &fixture, &server),
            authorization(&position, &fixture, &server),
        )
    };
    let diagnostic =
        PathBuf::from(std::env::var_os("OD7_156_DIR").expect("missing local H6 directory"));
    let controls = root.join("traces");
    fs::create_dir(&controls).unwrap();
    let output = root.join("i5-native");
    let mut trace = LocalH6::create(&controls, &output, &root.join("private")).unwrap();
    monitor(root.to_owned(), stop.clone(), Some(diagnostic.clone()));
    let pki = crate::pki();
    let members = crate::od7_grid189::start_h6(root, &pki, &controls).await;
    let env = Od7Env {
        run_dir: root.to_owned(),
        emulated_rtt_us: Some(200),
        netem_hook: None,
        samples: 10000,
        seed: 75007,
    };
    let host = OwnerGet {
        env: &env,
        clients: &members.clients,
        admin_addresses: &members.spec.addresses[6..9],
        names: &members.spec.names,
        receipts: None,
        http: reqwest::Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(3))
            .build()
            .unwrap(),
        output: &output,
        stop: &stop,
        timer_cpu: 7,
    };
    let grid = read(root.join("grid.json"));
    let registration = grid["registration_sha256"].as_str().unwrap().to_string();
    let result = AssertUnwindSafe(async {
        assert_eq!(grid["build_sha256"], server);
        assert!(grid["leader_slot"] == leader && grid["term"] == 1 && grid["quorum_ok"] == true);
        let placement = host.observe().await.unwrap();
        assert_eq!(grid["members"][leader]["node_id"], placement.leader.node_id);
        assert_eq!(placement.leader.term, 1);
        assert_eq!(grid["epoch"], placement.leader.epoch);
        assert!(placement
            .primary
            .iter()
            .enumerate()
            .all(|(p, owner)| grid["owners"][p]["primary"] == *owner));
        let pids = std::array::from_fn(|i| members.daemons[i].0.id());
        let mut session = Session {
            members: &members,
            trace: &mut trace,
            grid,
            position: &position,
            pids,
            previous: None,
            cpu: None,
            diagnostic: &diagnostic,
        };
        wait_placement(root).await;
        if mode.is_some() {
            save_sidecar(
                root.join(format!("{position}-initial-connections.json")),
                &h6_connections(&members).unwrap(),
            );
        }
        if let Some(config) = cpu_config {
            session.cpu = Some(
                cpu198::Observer::for_position(root, config, &session.grid, &fixture, &position)
                    .expect("CPU observer preflight"),
            );
        }
        let mut blocks = Vec::new();
        for (i, &marked) in marks.iter().enumerate() {
            let index = i + 1;
            let block = root.join(format!("block-{index:03}"));
            fs::create_dir(&block).unwrap();
            let driver = Driver {
                root: &block,
                registration: registration.clone(),
                host: &host,
                seq: 0,
                placement: placement.clone(),
            };
            let receipt = session.block(&driver, index, marked).await;
            save_sidecar(block.join("result.json"), &receipt);
            blocks.push(receipt);
        }
        assert!(!stop.load(Ordering::Acquire));
        let cpu_index = session.cpu.as_ref().map(|cpu| {
            if series_mode {
                cpu.seal201().expect("eight-block CPU export")
            } else if calibrating {
                cpu.seal200().expect("single-block CPU export")
            } else {
                (cpu.seal().expect("CPU export"), 0)
            }
        });
        (blocks, cpu_index)
    })
    .catch_unwind()
    .await;
    if result.is_err() {
        let abort = trace.abort().await;
        save_sidecar(
            root.join("h6-failure.json"),
            &json!({"position":position,"run_id":registration,
            "abort_issue":abort.err(),"release_eligible":false}),
        );
    }
    drop(members);
    let sealed = trace.seal(result.is_ok());
    let (blocks, cpu_index) = result.unwrap_or_else(|e| std::panic::resume_unwind(e));
    sealed.unwrap();
    let base: BTreeMap<_, _> = [
        "grid.json",
        "role.json",
        "connect-194.jsonl",
        "results/ready-0.json",
        "results/ready-1.json",
        "results/ready-2.json",
    ]
    .into_iter()
    .map(|name| (name, hash(root.join(name))))
    .collect();
    let passed = (position == "aa").then(|| aa_passed(&blocks));
    trace.reserve().unwrap();
    assert!(!stop.load(Ordering::Acquire));
    let mut series = json!({"schema_version":1,"position":position,"run_id":registration,
        "aa_passed":passed,"aa_series_sha256":prior,"fixture_sha256":fixture,"build_sha256":server,
        "diag_files":files(&diagnostic),"base_files":base,"blocks":blocks,"release_eligible":false});
    if series_mode {
        let (pin, pid) = cpu_index.expect("missing CPU series index");
        series["cpu201_index_sha256"] = json!(pin);
        series["helper_pid"] = json!(pid);
        series["input_sha256"] = json!(std::env::var("OD7_201_PIN").unwrap());
        series["initial_connections_sha256"] =
            json!(hash(root.join("cpu201-initial-connections.json")));
        series["prepared_connections_sha256"] = json!((1..=8)
            .map(|i| hash(root.join(format!("block-{i:03}/prepared-connections.json"))))
            .collect::<Vec<_>>());
        series["diagnostic_pairs_passed"] = json!(aa_passed(&blocks));
        save_sidecar(root.join("series201.json"), &series);
        return;
    }
    if calibrating {
        let (pin, pid) = cpu_index.expect("missing CPU calibration index");
        series["cpu200_index_sha256"] = json!(pin);
        series["helper_pid"] = json!(pid);
        series["input_sha256"] = json!(std::env::var("OD7_200_PIN").unwrap());
        series["initial_connections_sha256"] =
            json!(hash(root.join("cpu200-initial-connections.json")));
        series["prepared_connections_sha256"] =
            json!(hash(root.join("cpu200-prepared-connections.json")));
        save_sidecar(root.join("calibration200.json"), &series);
        return;
    }
    if let Some((pin, _)) = cpu_index {
        series["cpu198_index_sha256"] = json!(pin);
    }
    save_sidecar(root.join("h6-series.json"), &series);
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn local194_order_and_four_pair_boundary() {
        assert_eq!(order("aa"), (2, [false; 8].as_slice()));
        for (position, leader, marks) in [
            ("c1", 2, [false, true]),
            ("d1", 0, [false, true]),
            ("d2", 0, [true, false]),
            ("c2", 2, [true, false]),
        ] {
            assert_eq!(order(position), (leader, marks.as_slice()));
        }
        assert!(within_budget(1000, 950) && within_budget(1000, 1050));
        assert!(!within_budget(1000, 949) && !within_budget(1000, 1051));
        assert!(!within_budget(0, 0) && within_budget(u64::MAX, u64::MAX));
        let mut blocks: Vec<_> = (1..=8)
            .map(|i| json!({"index":i,"p99_ns":if i%2==1{1000}else{1050},"marked":false}))
            .collect();
        assert!(aa_passed(&blocks));
        assert!(!aa_passed(&blocks[..6]));
        blocks[7]["p99_ns"] = json!(1051);
        assert!(!aa_passed(&blocks));
        blocks[7]["p99_ns"] = json!(1049);
        blocks[0]["marked"] = json!(true);
        assert!(!aa_passed(&blocks));
    }

    #[test]
    fn local194_inactive_tail_keeps_orphan_event() {
        let mut capture = od7_pair::Capture {
            rows: vec![Default::default(); 4],
            repeated_stages: 0,
        };
        assert_eq!(transport(&capture, 1)["rows"].as_array().unwrap().len(), 1);
        capture.rows[3].invoke_done_ns = Some(42);
        assert_eq!(transport(&capture, 1)["rows"][1]["id"], 3);
    }

    #[test]
    #[should_panic]
    fn local194_rejects_unapplied_index() {
        let row = json!({"commit":71,"applied":70,"quorum":true,"term":1,"leader":"first"});
        stable_index(&json!({"status":[row,row,row],"placement":{"leader":{"node_id":"first"}}}));
    }
}
