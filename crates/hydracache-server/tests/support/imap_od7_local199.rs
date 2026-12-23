//! Dedicated local readiness probe. No data-plane driver, key plan or A/A writer.
use super::super::{
    h6_connections, monitor, schedule, validate_h6_connections, wait_placement, LocalH6,
};
use super::*;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc,
};

fn config(path: &Path, pin: &str, fixture: &str, server: &str) -> Config {
    let bytes = fs::read(path).unwrap();
    assert_eq!(crate::sha256_hex(&bytes), pin);
    let r: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(r["scope"], "idle199");
    assert_eq!(r["fixture_sha256"], fixture);
    assert_eq!(r["server_sha256"], server);
    assert_eq!(r["plan_sha256"], PLAN);
    assert_eq!(server, SERVER);
    assert_eq!(r["repeats"], 8);
    assert_eq!(r["timeout_ms"], 5000);
    assert_eq!(r["idle_ms"], 1000);
    assert_eq!(r["lead_ms"], 20);
    assert_eq!(r["issued"], 0);
    assert_eq!(r["release_eligible"], false);
    assert_eq!(r["boot_sha256"], hash("/proc/sys/kernel/random/boot_id"));
    let helper = PathBuf::from(r["helper"].as_str().unwrap());
    assert!(helper.is_absolute() && helper.ends_with("local199/idle199.py"));
    assert_eq!(r["helper_sha256"], hash(&helper));
    let dir = helper.parent().unwrap().parent().unwrap();
    for rel in [
        "local198/observer198.py",
        "local197/edges197.py",
        "local197/anchors197.py",
        "local197/snapshot197.py",
    ] {
        assert_eq!(r["sources"][rel], hash(dir.join(rel)));
    }
    let limits = json!({"max_sweep_ns":1_000_000_000u64,"max_extra_ns":2_000_000_000u64});
    assert_eq!(r["limits"], limits);
    Config {
        helper,
        limits,
        timeout: Duration::from_secs(5),
    }
}

async fn check_role(http: &reqwest::Client, cluster: &crate::MemberCluster, grid: &Value) -> Value {
    let p = schedule::observe(http, &cluster.spec.addresses[6..9], &cluster.spec.names)
        .await
        .unwrap();
    assert_eq!(p.leader.node_id, grid["members"][2]["node_id"]);
    assert_eq!(p.leader.term, 1);
    assert_eq!(grid["epoch"], p.leader.epoch);
    assert_eq!(p.primary.len(), 271);
    assert!(p
        .primary
        .iter()
        .enumerate()
        .all(|(i, owner)| grid["owners"][i]["primary"] == *owner));
    for a in &cluster.adapters {
        assert_eq!(a.quickack_metrics().value, Default::default());
    }
    json!({"leader":2,"term":1,"epoch":p.leader.epoch,"map_sha256":MAP,
           "value_triggers":[0,0,0],"observed_ns":local_h6_now()})
}

fn sockets_time(rows: &Value, last: bool) -> u64 {
    let samples = rows
        .as_array()
        .unwrap()
        .iter()
        .map(|r| r["sampled_mono_ns"].as_u64().unwrap());
    if last { samples.max() } else { samples.min() }.unwrap()
}

fn ensure_running(stop: &AtomicBool, root: &Path) {
    assert!(!stop.load(Ordering::Acquire) && !root.join("stop").try_exists().unwrap());
    for name in ["commands", "i5-native"] {
        assert_eq!(fs::read_dir(root.join(name)).unwrap().count(), 0);
    }
    assert!(!root.join("h6-series.json").exists());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
#[ignore = "explicit local idle CPU probe with three members and no IMap calls"]
async fn local199_processes() {
    assert_eq!(std::env::var("OD7_199_MODE").as_deref(), Ok("idle199"));
    for key in [
        "OD7_LOCAL_189_ROOT",
        "OD7_194_POSITION",
        "OD7_194_AA_FILE",
        "OD7_194_AA_SHA256",
        "OD7_198_CONFIG",
        "OD7_198_CONFIG_SHA256",
    ] {
        assert!(std::env::var_os(key).is_none());
    }
    let root = PathBuf::from(std::env::var_os("OD7_199_ROOT").unwrap());
    assert!(root.is_absolute() && root.starts_with("/var/tmp/od7-local-199"));
    let diag = PathBuf::from(std::env::var_os("OD7_156_DIR").unwrap());
    let fixture = hash(std::env::current_exe().unwrap());
    let server = hash(env!("CARGO_BIN_EXE_hydracache-server"));
    let registration = std::env::var("OD7_199_PIN").unwrap();
    let config = config(
        &root.join("idle-registration.json"),
        &registration,
        &fixture,
        &server,
    );
    let stop = Arc::new(AtomicBool::new(false));
    for name in ["commands", "results", "i5-native", "traces"] {
        fs::create_dir(root.join(name)).unwrap();
    }
    let controls = root.join("traces");
    let _trace =
        LocalH6::create(&controls, &root.join("i5-native"), &root.join("private")).unwrap();
    monitor(root.clone(), stop.clone(), Some(diag));
    let pki = crate::pki();
    let members = crate::od7_grid189::start_h6(&root, &pki, &controls).await;
    let grid = read(root.join("grid.json"));
    assert!(
        grid["build_sha256"] == server
            && grid["leader_slot"] == 2
            && grid["term"] == 1
            && grid["quorum_ok"] == true
            && grid["map_sha256"] == MAP
    );
    let http = reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(3))
        .build()
        .unwrap();
    let _ = crate::imap_od7::idle_guard::counts();
    let initial = check_role(&http, &members, &grid).await;
    wait_placement(&root).await;
    ensure_running(&stop, &root);
    let first = h6_connections(&members).unwrap();
    let mut cpu = Observer::live(&root, config, &grid, &fixture).unwrap();
    let mut blocks = Vec::new();
    for i in 1..=8 {
        ensure_running(&stop, &root);
        let role_before = check_role(&http, &members, &grid).await;
        let before = h6_connections(&members).unwrap();
        validate_h6_connections(&first, &before).unwrap();
        cpu.before(i, PLAN).unwrap();
        let bridge = local_h6_now();
        let start = bridge + 20_000_000;
        tokio::time::sleep(Duration::from_millis(1020)).await;
        let drain = local_h6_now();
        let post = cpu.after(i);
        let gate = local_h6_now();
        if let Err(e) = post {
            cpu.complete(i, Err(e)).unwrap();
        }
        let after = h6_connections(&members).unwrap();
        validate_h6_connections(&before, &after).unwrap();
        let role_after = check_role(&http, &members, &grid).await;
        ensure_running(&stop, &root);
        let ctx = json!({"scope":"idle199","issued":0,"connected_ns":sockets_time(&before,true),
             "bridge_ns":bridge,"start_ns":start,"drain_ns":drain,"gate_ns":gate,
             "after_ns":sockets_time(&after,false)});
        let row = json!({"index":i,"connections_before":before,"connections_after":after,
                        "role_before":role_before,"role_after":role_after});
        persist(&cpu.root.join(format!("{i:03}/sockets.json")), &row).unwrap();
        let result = cpu.flush(i, ctx);
        cpu.complete(i, result).unwrap();
        blocks.push(row);
    }
    assert!(cpu.index.len() == 9 && cpu.events.is_empty());
    let index = cpu.index.clone();
    let shutdown = local_h6_now();
    cpu.stream.shutdown(std::net::Shutdown::Write).unwrap();
    let until = Instant::now() + Duration::from_millis(500);
    loop {
        if let Some(code) = cpu.child.try_wait().unwrap() {
            assert!(code.success());
            break;
        }
        assert!(Instant::now() < until, "observer exit timeout");
        std::thread::sleep(Duration::from_millis(1));
    }
    drop(cpu);
    let finished = local_h6_now();
    ensure_running(&stop, &root);
    let pin = persist(&root.join("cpu-198/idle-index.json"), &json!(index)).unwrap();
    persist(&root.join("idle199.json"),&json!({"schema_version":1,"scope":"idle199",
       "fixture_sha256":fixture,"server_sha256":server,"idle_index_sha256":pin,
       "registration_sha256":grid["registration_sha256"],"input_sha256":registration,
       "helper_stop_started_ns":shutdown,"helper_stop_finished_ns":finished,"helper_stop_ns":finished-shutdown,
       "guards":crate::imap_od7::idle_guard::counts(),
       "issued":0,"warmup":0,"preload":0,"release_eligible":false,"initial":initial,"blocks":blocks})).unwrap();
    drop(members);
}
