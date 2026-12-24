//! Explicit loopback-only process integration. No release writer.
use super::super::{ax42_timer::monotonic_ns, background, measurement::run_pair_until};
use super::*;
use crate::od7_v3_entry::Workload;
use serde_json::Value;
use std::{fs, path::PathBuf, sync::Arc};
use tokio::time::sleep;

#[path = "imap_od7_local190.rs"]
mod local190;

#[path = "imap_od7_local194.rs"]
mod local194;

fn read(path: impl AsRef<Path>) -> Value {
    serde_json::from_slice(&fs::read(path).unwrap()).unwrap()
}

fn journal_mount(device: u64) -> Result<String, String> {
    let device = format!(
        "{}:{}",
        rustix::fs::major(device),
        rustix::fs::minor(device)
    );
    let mounts = fs::read_to_string("/proc/self/mountinfo").map_err(|error| error.to_string())?;
    let filesystem = mounts.lines().find_map(|line| {
        let (fields, backing) = line.split_once(" - ")?;
        (fields.split_whitespace().nth(2)? == device)
            .then_some(backing)?
            .split_whitespace()
            .next()
    });
    if filesystem != Some("ext4") {
        return Err(format!("V3 journal device {device} is not mounted on ext4"));
    }
    Ok(format!("{device} ext4"))
}

struct Driver<'a> {
    root: &'a Path,
    registration: String,
    seq: usize,
    host: &'a OwnerGet<'a>,
    placement: Placement,
}

impl Driver<'_> {
    async fn observe(&self, label: &str) {
        self.observe_recorded(label).await.unwrap();
    }

    async fn observe_recorded(&self, label: &str) -> Result<(), String> {
        let mut rows = vec![];
        let mut receipt_error = None;
        use std::os::unix::fs::MetadataExt;
        let mut journals = vec![];
        for name in self.host.names {
            let path = self
                .host
                .env
                .run_dir
                .join("private/cluster")
                .join(name)
                .join("imap-hc2");
            let metadata = fs::metadata(&path).unwrap();
            let mount = if self.host.receipts.is_some() {
                journal_mount(metadata.dev())?
            } else {
                let mount = std::process::Command::new("findmnt")
                    .args(["-n", "-o", "MAJ:MIN,FSTYPE", "-T"])
                    .arg(&path)
                    .output()
                    .unwrap();
                assert!(mount.status.success());
                String::from_utf8(mount.stdout).unwrap()
            };
            assert_eq!(mount.split_whitespace().last(), Some("ext4"));
            journals.push(json!({"member":name,"dev":metadata.dev(),"inode":metadata.ino(),"mount":mount.trim()}));
        }
        for (slot, address) in self.host.admin_addresses.iter().enumerate() {
            let ready: Value = self
                .host
                .http
                .get(format!("http://{address}{}", crate::ADMIN_READYZ_PATH))
                .send()
                .await
                .unwrap()
                .error_for_status()
                .unwrap()
                .json()
                .await
                .unwrap();
            let c: Value = crate::w10h_admin(self.host.http.get(format!(
                "http://{address}{}",
                hydracache_server::ADMIN_STATUS_PATH
            )))
            .send()
            .await
            .unwrap()
            .error_for_status()
            .unwrap()
            .json()
            .await
            .unwrap();
            let dashboard: Value = crate::w10h_admin(self.host.http.get(format!(
                "http://{address}{}",
                hydracache_server::MANAGEMENT_DASHBOARD_PATH
            )))
            .send()
            .await
            .unwrap()
            .error_for_status()
            .unwrap()
            .json()
            .await
            .unwrap();
            let consensus = &dashboard["data"]["consensus"];
            let commit = consensus["commit_index"]
                .as_u64()
                .expect("observed commit index");
            let applied = consensus["applied_index"]
                .as_u64()
                .expect("observed applied index");
            assert!(applied <= commit);
            let row = json!({"at_ns":monotonic_ns(),"imap":ready["imap"],"leader":c["leader"],"term":c["term"],"epoch":c["epoch"],"voters":c["voter_ids"],"members":c["member_ids"],"quorum":c["quorum_ok"],"commit":commit,"applied":applied,"dashboard":consensus});
            if let Some(receipts) = self.host.receipts {
                if let Err(error) =
                    receipts.status(label, slot, &self.host.names[slot], &row, self.host.clients)
                {
                    receipt_error.get_or_insert(error);
                }
            }
            rows.push(row);
        }
        let placement = self.host.observe().await.unwrap();
        save_sidecar(
            self.root.join(format!("{label}.json")),
            &json!({"placement":placement,"status":rows,"journals":journals}),
        );
        if let Some(error) = receipt_error {
            return Err(error);
        }
        if self.host.receipts.is_some()
            && rows.iter().any(|row| {
                row["leader"] != self.placement.leader.node_id
                    || row["term"] != self.placement.leader.term
                    || row["epoch"] != self.placement.leader.epoch
                    || row["imap"]["ready"] != true
                    || row["imap"]["epoch"] != self.placement.leader.epoch
            })
        {
            return Err(format!(
                "V3 member authority or readiness changed at {label}"
            ));
        }
        assert_eq!(placement, self.placement);
        assert!(rows.iter().all(|r| r["quorum"] == true));
        Ok(())
    }
    fn issue(&mut self, label: &str, stage: &str, loaded: bool, start: u64) {
        assert!(
            !self.host.stop.load(Ordering::Acquire)
                && !self.root.join("stop").try_exists().unwrap()
                && self
                    .host
                    .receipts
                    .is_none_or(|receipts| receipts.check().is_ok())
        );
        let dir = self.root.join("commands");
        let run = self.seq + 1;
        save_sidecar(
            self.root.join(format!("index-{}.json", self.seq)),
            &json!({"label":label,"published_ns":monotonic_ns()}),
        );
        let tmp = dir.join("pending");
        let mut command = json!({"run":run,"stage":stage,"loaded":loaded,"start_ns":start});
        if self.host.receipts.is_some() {
            command["registration_sha256"] = json!(self.registration);
        }
        save_sidecar(tmp.clone(), &command);
        fs::rename(tmp, dir.join(format!("{}.json", self.seq))).unwrap();
        self.seq += 1;
    }
    async fn collect(&self, count: usize) {
        let n = self.seq - 1;
        let paths: Vec<_> = (0..3)
            .map(|s| self.root.join(format!("results/{n}-{s}.json")))
            .collect();
        let limit = Instant::now() + Duration::from_secs(if count > 12 { 38 } else { 6 });
        while !paths.iter().all(|p| p.exists()) {
            assert!(Instant::now() < limit, "missing receipt {n}");
            sleep(Duration::from_millis(20)).await;
        }
        let mut ids = vec![];
        for (slot, path) in paths.iter().enumerate() {
            let v = read(path);
            assert_eq!(v["registration_sha256"], self.registration);
            assert_eq!(v["slot"], slot);
            let series = &v["series"];
            assert!(
                series["stopped"].is_null(),
                "{} stopped {:?}",
                n,
                series["stopped"]
            );
            for p in series["samples"].as_array().unwrap() {
                assert!(p["issue"].is_null());
                ids.push(p["id"].as_u64().unwrap() as usize);
            }
        }
        ids.sort_unstable();
        assert_eq!(ids, (0..count).collect::<Vec<_>>());
    }
    async fn prepare(&mut self, label: &str, loaded: bool) {
        crate::imap_od7::idle_guard::entering(crate::imap_od7::idle_guard::Path::Warmup);
        for (stage, count) in [("preflight", 6), ("warmup", 12)] {
            self.issue(label, stage, loaded, monotonic_ns() + 200_000_000);
            self.collect(count).await;
        }
    }
    async fn idle(&mut self) {
        self.idle_recorded().await.unwrap();
    }

    async fn idle_recorded(&mut self) -> Result<(), String> {
        eprintln!("idle start {}", monotonic_ns());
        self.observe_recorded("idle-before").await?;
        self.prepare("idle", false).await;
        self.issue("idle", "measurement", false, monotonic_ns() + 200_000_000);
        self.collect(10002).await;
        self.observe_recorded("idle-after").await
    }
    async fn preload(&self, plan: &CellPlan<'_>, output: &Path, digest: &str) {
        crate::imap_od7::idle_guard::entering(crate::imap_od7::idle_guard::Path::DriverPreload);
        let value = planned::payload(plan.seed, plan.payload_bytes, 0);
        let clients = self.host.clients;
        let stop = self.host.stop;
        preload_owner(
            plan.slots
                .iter()
                .map(|s| (s.partitions[0], s.endpoint))
                .collect(),
            output,
            digest,
            stop,
            None,
            |p, i| {
                let key = plan.keys[p][0].clone();
                let value = value.clone();
                async move {
                    super::super::require_mutation(
                        clients[i].put(key.into(), value, None, None).await,
                    )
                    .map_err(|issue| format!("{issue:?}"))
                }
            },
        )
        .await
        .unwrap();
    }
    async fn background(
        &mut self,
        name: &str,
        size: usize,
        mode: Mode,
        limit: usize,
        probe: bool,
        ladder: bool,
    ) -> Phase {
        eprintln!("{name} start {}", monotonic_ns());
        let output = self.root.join(name);
        fs::create_dir(&output).unwrap();
        let write = name.starts_with("write");
        let window = background::Window {
            warmup_ns: 2_000_000_000,
            duration_ns: 30_000_000_000,
            minimum_warmup: 4,
            minimum_completed: 20,
            rate_tolerance: 0.1,
            max_growth: 4,
        };
        let count = match mode {
            Mode::Paced { rate } => window.slots(rate).unwrap(),
            Mode::Closed if ladder => 1024,
            Mode::Closed => 100_000,
        };
        let placement = self.placement.clone();
        let plan = CellPlan::build(
            &placement,
            (if write { "write" } else { "read" }, "owner", size),
            name,
            75007,
            count,
        )
        .unwrap();
        let digest = plan.digest();
        save_sidecar(output.join("plan.json"), &plan);
        self.preload(&plan, &output, &digest).await;
        let clients = self.host.clients;
        let stop = self.host.stop;
        let run = planned::Run::new(&plan, clients);
        let trace = probe && local190::enabled();
        if (trace || name == "c1-off") && !write {
            local190::snapshot(self, &plan, &output.join("state-before.json")).await;
        }
        self.observe(&format!("{name}/before")).await;
        if probe {
            self.prepare(name, true).await;
        }
        let op = |row, start| {
            let run = run.clone();
            async move { run.operation(row, start).await }
        };
        let evidence = if !ladder && matches!(mode, Mode::Closed) {
            let mut dispatch = DispatchTrace::with_capacity(count);
            let mut stop_reason = None;
            let clock = Clock::capture(START_LEAD);
            if probe {
                self.issue(
                    name,
                    "measurement",
                    true,
                    clock.start_mono_ns + window.warmup_ns,
                );
            }
            let ledger = run_pair_until(
                count,
                mode,
                limit,
                Completion::Rpc,
                PairObservation {
                    clock,
                    timer: None,
                    stop,
                    at_window_end: &mut || {},
                    stop_reason: &mut stop_reason,
                },
                &mut dispatch,
                op,
                Some(clock.start + Duration::from_secs(32)),
            )
            .await;
            PhaseEvidence {
                clock,
                timer: None,
                stop_reason,
                ledger,
                dispatch,
            }
        } else {
            let aligned = probe.then(|| Clock::capture(START_LEAD));
            if let Some(clock) = aligned {
                self.issue(
                    name,
                    "measurement",
                    true,
                    clock.start_mono_ns + window.warmup_ns,
                );
            }
            if trace && std::env::var("OD7_LOCAL_SCOPE").as_deref() == Ok("disk190") {
                let when = aligned.unwrap().start + Duration::from_millis(4920);
                let file = self.root.join("inject-monitor");
                tokio::spawn(async move {
                    tokio::time::sleep_until(when).await;
                    fs::File::create_new(file).unwrap();
                });
            }
            run_phase_aligned(
                count,
                mode,
                limit,
                Some(self.host.timer_cpu),
                stop,
                op,
                aligned,
            )
            .await
            .unwrap()
        };
        let profile = Profile {
            run_id: &self.registration,
            seed: 75007,
            payload_bytes: size,
            placement: &self.placement,
        };
        save_phase(&output, profile, &digest, mode, limit, &evidence);
        if trace {
            local190::finish(self, &output, &plan, &evidence, write).await;
            if evidence.stop_reason.is_some() {
                return evidence.ledger;
            }
        } else {
            if probe {
                self.collect(10002).await;
            }
            self.observe(&format!("{name}/after")).await;
        }
        if name == "c1-off" {
            local190::snapshot(self, &plan, &output.join("state-after.json")).await;
            assert_eq!(
                read(output.join("state-before.json"))["keys"],
                read(output.join("state-after.json"))["keys"]
            );
            self.observe("c1-off/after-readback").await;
        }
        assert!(evidence.stop_reason.is_none() && evidence.ledger.first_failure_id.is_none());
        if let Mode::Paced { rate } = mode {
            let accounting = background::account(window, rate, &evidence.ledger);
            save_sidecar(output.join("accounting.json"), &accounting);
            eprintln!("{accounting:?}");
            evidence.check(mode, limit).unwrap();
            assert!(accounting.problems.is_empty(), "background outside control");
        } else if !ladder {
            assert!(
                evidence.ledger.attempts.len() < count
                    && evidence.ledger.elapsed_ns >= 32_000_000_000
            );
        }
        evidence.ledger
    }
    async fn writes(&mut self) {
        let mut best = None;
        for limit in SATURATION_LEVELS {
            let name = format!("write-saturation-{limit}");
            let start = monotonic_ns();
            let phase = self
                .background(&name, 128, Mode::Closed, limit, false, true)
                .await;
            let level = saturation_evidence::level(limit, start, monotonic_ns(), &phase, &mut best);
            save_sidecar(self.root.join(format!("{name}/level.json")), &level);
            if level.decision != Decision::Continue {
                assert!(matches!(
                    level.decision,
                    Decision::BelowGain | Decision::LastLevel
                ));
                break;
            }
        }
        let rate = best.unwrap().ops_per_sec * 0.5;
        self.background(
            "write-on",
            128,
            Mode::Paced { rate },
            MAX_IN_FLIGHT,
            true,
            false,
        )
        .await;
    }
    async fn reads(&mut self, sizes: &[usize]) {
        for &size in sizes {
            let rate = read(self.host.output.join(format!("{size}-saturation.json")))
                ["ops_per_sec"]
                .as_f64()
                .unwrap();
            for (load, fraction) in [("inflight_1", 0.), ("util_50", 0.5), ("util_80", 0.8)] {
                let (mode, limit) = if fraction == 0. {
                    (Mode::Closed, 1)
                } else {
                    (
                        Mode::Paced {
                            rate: rate * fraction,
                        },
                        MAX_IN_FLIGHT,
                    )
                };
                let mut reference = 0.0;
                for probe in [false, true] {
                    let name = format!("read-{size}-{load}-{}", if probe { "on" } else { "off" });
                    let ledger = self
                        .background(&name, size, mode, limit, probe, false)
                        .await;
                    if fraction == 0.0 {
                        let rate = c1_rate(&ledger);
                        if !probe {
                            reference = rate;
                        } else {
                            assert!((rate / reference - 1.0).abs() <= 0.10, "C1 ON/OFF rate");
                        }
                    }
                }
            }
        }
    }
}

fn check_reserve(dir: &Path, out: &mut impl std::io::Write) -> std::io::Result<()> {
    let df = std::process::Command::new("df")
        .args(["-B1", "--output=avail"])
        .arg(dir)
        .output()?;
    let free = String::from_utf8_lossy(&df.stdout)
        .lines()
        .last()
        .unwrap_or("")
        .trim()
        .parse::<u64>()
        .unwrap_or(0);
    writeln!(out, "{},{free}", monotonic_ns())?;
    if !df.status.success() || free < 64 * 1024 * 1024 {
        return Err(std::io::Error::other("reserve unavailable or below 64 MiB"));
    }
    Ok(())
}

fn monitor(dir: PathBuf, signal: Arc<AtomicBool>, diagnostic: Option<PathBuf>) {
    let mut second = diagnostic.map(|path| {
        let mut log = fs::File::create_new(dir.join("reserve-diag.csv")).unwrap();
        check_reserve(&path, &mut log).expect("initial free space for H6");
        (path, log)
    });
    let mut out = fs::File::create_new(dir.join("reserve.csv")).unwrap();
    check_reserve(&dir, &mut out).expect("initial free space");
    assert!(!dir.join("stop").try_exists().unwrap());
    let trace = local190::enabled();
    let inject = trace && std::env::var("OD7_LOCAL_SCOPE").as_deref() == Ok("disk190");
    std::thread::spawn(move || {
        let marker = dir.join("stop");
        loop {
            for _ in 0..100 {
                if inject && dir.join("inject-monitor").is_file() {
                    let mut full = &mut [0u8; 0][..];
                    let simulated = check_reserve(&dir, &mut out).is_ok()
                        && matches!(check_reserve(&dir,&mut full),Err(ref e) if e.kind()==std::io::ErrorKind::WriteZero);
                    local190::record_stop(&dir, &signal, true, simulated);
                    return;
                }
                let present = marker.try_exists();
                if !matches!(present, Ok(false)) {
                    if trace {
                        local190::record_stop(&dir, &signal, present.is_err(), false);
                    } else {
                        signal.store(true, Ordering::Release);
                    }
                    return;
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            if let Err(failure) = check_reserve(&dir, &mut out).and_then(|_| {
                if let Some((path, log)) = &mut second {
                    check_reserve(path, log)?;
                }
                Ok(())
            }) {
                if trace {
                    local190::record_stop(&dir, &signal, true, false);
                } else {
                    signal.store(true, Ordering::Release);
                    let _ = fs::File::create_new(&marker);
                }
                eprintln!("disk monitor stopped issuance: {failure}");
                return;
            }
        }
    });
}

async fn wait_placement(root: &Path) {
    // The observer inspects and optionally pins the live grid threads before warmup.
    fs::write(root.join("controller.pid"), std::process::id().to_string()).unwrap();
    let until = tokio::time::Instant::now() + Duration::from_secs(10);
    while !root.join("placed").exists() {
        assert!(
            tokio::time::Instant::now() < until,
            "missing placement receipt"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

fn covers_close(last_done: Option<u64>, end: u64) -> bool {
    last_done.is_some_and(|t| t >= end)
}

#[test]
fn local189_late_reap_does_not_cover_missing_completion() {
    assert!(!covers_close(None, 32));
    assert!(!covers_close(Some(31), 32));
    assert!(covers_close(Some(32), 32));
}

fn c1_rate(ledger: &Phase) -> f64 {
    let completed = |start: u64, end: u64| {
        ledger
            .attempts
            .iter()
            .filter(|r| r.done_ns.is_some_and(|t| t >= start && t < end) && r.sample().is_some())
            .count()
    };
    let warmup = 2_000_000_000;
    let end = 32_000_000_000;
    assert!(
        ledger.first_failure_id.is_none()
            && ledger.peak_active == 1
            && ledger.elapsed_ns >= end
            && covers_close(ledger.attempts.last().and_then(|row| row.done_ns), end)
    );
    assert!(
        ledger.attempts.len() < 100_000
            && completed(0, warmup) >= 4
            && completed(warmup, end) >= 20
    );
    assert!(ledger
        .attempts
        .iter()
        .all(|row| row.sample().is_some() && row.permit_ns.is_some_and(|p| p < end)));
    completed(warmup, end) as f64 / 30.
}

#[test]
fn local189_monitor_rejects_missing_volume_and_failed_receipt() {
    let mut sink = Vec::new();
    assert!(check_reserve(Path::new("/proc/self/not-a-volume"), &mut sink).is_err());
    let mut full = &mut [0u8; 0][..];
    assert!(check_reserve(Path::new("/"), &mut full).is_err());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
#[ignore = "local OD7 experiment with three isolated members"]
async fn local189_processes() {
    assert!(std::env::var_os("OD7_199_MODE").is_none());
    let root = PathBuf::from(std::env::var_os("OD7_LOCAL_189_ROOT").unwrap());
    assert!(root.is_absolute());
    for name in ["commands", "results", "i5-native"] {
        fs::create_dir(root.join(name)).unwrap();
    }
    let stop = Arc::new(AtomicBool::new(false));
    if std::env::var_os("OD7_198_CONFIG").is_some()
        || std::env::var_os("OD7_198_CONFIG_SHA256").is_some()
    {
        assert_eq!(std::env::var("OD7_194_POSITION").as_deref(), Ok("aa"));
    }
    if std::env::var_os("OD7_194_POSITION").is_some() {
        assert!(
            local190::enabled() && std::env::var("OD7_LOCAL_SCOPE").as_deref() == Ok("role191")
        );
        local194::execute(&root, stop).await;
        return;
    }
    monitor(root.clone(), stop.clone(), None);
    let pki = crate::pki();
    let members = crate::od7_grid189::start(&root, &pki).await;
    let env = Od7Env {
        run_dir: root.clone(),
        emulated_rtt_us: Some(200),
        netem_hook: None,
        samples: 10000,
        seed: 75007,
    };
    let output = root.join("i5-native");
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
    let registration = read(root.join("results/ready-0.json"))["registration_sha256"]
        .as_str()
        .unwrap()
        .to_string();
    let placement = host.observe().await.unwrap();
    let mut driver = Driver {
        root: &root,
        registration,
        seq: 0,
        host: &host,
        placement,
    };
    let scope = std::env::var("OD7_LOCAL_SCOPE").unwrap();
    if local190::enabled() {
        match scope.as_str() {
            "role191" => {
                let grid = read(root.join("grid.json"));
                let slot = grid["leader_slot"].as_u64().unwrap() as usize;
                let leader = &driver.placement.leader;
                assert_eq!(grid["members"][slot]["node_id"], leader.node_id);
                assert_eq!(leader.term, 1);
                assert_eq!(grid["epoch"], leader.epoch);
                assert!(driver
                    .placement
                    .primary
                    .iter()
                    .enumerate()
                    .all(|(p, owner)| {
                        grid["owners"][p]["primary"].as_u64() == Some(*owner as u64)
                    }));
                wait_placement(&root).await;
                let phase = driver
                    .background("c1-off", 128, Mode::Closed, 1, false, false)
                    .await;
                save_sidecar(
                    root.join("rate.json"),
                    &json!({"actual_ops_per_sec":c1_rate(&phase)}),
                );
                driver.observe("final").await;
            }
            "aa190" => {
                // A fixed phase label gives all eight controls identical keys and schedule.
                // Keep one registration, placement and set of connections throughout.
                for pair in 1..=4 {
                    for arm in ["a", "b"] {
                        let arm_root = root.join(format!("pair-{pair}-{arm}"));
                        fs::create_dir(&arm_root).unwrap();
                        let mut child = Driver {
                            root: &arm_root,
                            registration: driver.registration.clone(),
                            seq: 0,
                            host: &host,
                            placement: driver.placement.clone(),
                        };
                        let phase = child
                            .background("c1-off", 128, Mode::Closed, 1, false, false)
                            .await;
                        let rate = c1_rate(&phase);
                        save_sidecar(
                            arm_root.join("rate.json"),
                            &json!({"actual_ops_per_sec":rate}),
                        );
                    }
                }
                driver.observe("final").await;
            }
            "write190" => driver.writes().await,
            "hold190" | "disk190" | "baseline190" => {
                driver
                    .background(
                        "control",
                        128,
                        Mode::Paced { rate: 300.0 },
                        MAX_IN_FLIGHT,
                        true,
                        false,
                    )
                    .await;
            }
            _ => panic!("invalid isolated trace control"),
        }
        return;
    }
    assert!(matches!(
        scope.as_str(),
        "all" | "large" | "canonical" | "reads" | "native" | "idle" | "stop"
    ));
    if scope == "stop" {
        driver.prepare("interrupt", false).await;
        driver.issue(
            "interrupt",
            "measurement",
            false,
            monotonic_ns() + 200_000_000,
        );
        sleep(Duration::from_secs(4)).await;
        fs::File::create_new(root.join("stop")).unwrap();
        sleep(Duration::from_secs(1)).await;
        for slot in 0..3 {
            let v = read(root.join(format!("results/2-{slot}.json")));
            assert!(
                v["series"]["stopped"].is_string()
                    && !v["series"]["samples"].as_array().unwrap().is_empty()
            );
        }
        return;
    }
    if scope != "native" {
        driver.idle().await;
    }
    if scope == "idle" {
        return;
    }
    if scope == "all" || scope == "canonical" {
        driver.writes().await;
        if scope == "canonical" {
            return;
        }
    }
    eprintln!("native I5 start {}", monotonic_ns());
    driver.observe("native-before").await;
    let sizes: &[usize] = if scope == "large" { &[4096] } else { &PAYLOADS };
    host.measure_sizes(&driver.registration, sizes)
        .await
        .unwrap();
    driver.observe("native-after").await;
    if scope == "all" || scope == "reads" || scope == "large" {
        driver.reads(sizes).await;
    }
    assert!(!stop.load(Ordering::Acquire));
    driver.observe("final").await;
}

/// Measurement body for od7_member_read_preflight on a *borrowed* V3 fixture.
/// The supervisor owns authorization, netem, affinity, reserve monitoring, raw
/// export and the final V2 decision. Returning here never authorizes teardown.
/// No live entry point until independent ownership of the children is in place.
#[allow(dead_code)]
pub(crate) async fn rv7_first_read(
    env: &Od7Env,
    members: &crate::od7_grid189::ExternalMembers,
    stop: &AtomicBool,
    timer_cpu: usize,
    workload: Workload,
) -> Result<(), String> {
    let root = env.run_dir.as_path();
    if env.samples != 10_000
        || env.seed != 75007
        || env.emulated_rtt_us != Some(200)
        || stop.load(Ordering::Acquire)
        || root.join("stop").try_exists().map_err(|e| e.to_string())?
    {
        return Err("V3 scope or stop".into());
    }
    let grid = read(root.join("grid.json"));
    let registration = grid["registration_sha256"]
        .as_str()
        .ok_or("missing registration")?;
    let run_id = grid["registration_id"]
        .as_str()
        .ok_or("missing V3 run ID")?;
    #[cfg(feature = "od7-p3")]
    if let Workload::Fixed {
        run_id: expected_run_id,
        member_binary_sha256,
        ..
    } = &workload
    {
        if run_id != expected_run_id || grid["build_sha256"] != *member_binary_sha256 {
            return Err("V3 comparison does not match the live member registration".into());
        }
    }
    if grid["leader_slot"] != 2
        || grid["term"] != 1
        || grid["quorum_ok"] != true
        || grid["map_sha256"] != "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"
        || grid["owners"].as_array().map(Vec::len) != Some(271)
        || registration.len() != 64
        || !registration.bytes().all(|c| c.is_ascii_hexdigit())
    {
        return Err("V3 S2/R11 registration".into());
    }
    for slot in 0..3 {
        let ready = read(root.join(format!("results/ready-{slot}.json")));
        if ready["registration_sha256"] != registration
            || ready["slot"] != slot
            || ready != grid["members"][slot]["s2_listener"]
            || grid["members"][slot]["pid"] != members.member_pids[slot]
            || grid["members"][slot]["node_id"] != members.names[slot]
        {
            return Err("V3 R9 identity".into());
        }
    }
    for path in ["commands", "i5-native"] {
        if fs::read_dir(root.join(path))
            .map_err(|e| e.to_string())?
            .next()
            .is_some()
        {
            return Err("V3 requires empty commands and native output".into());
        }
    }
    let receipts = Receipts::connect(
        &root.join("private/v2.sock"),
        run_id,
        registration,
        members.member_pids,
        &members.clients,
    )
    .map_err(|error| format!("V2 receipt registration: {error}"))?;
    let output = root.join("i5-native");
    let host = OwnerGet {
        env,
        clients: &members.clients,
        admin_addresses: &members.admin_addresses,
        names: &members.names,
        receipts: Some(&receipts),
        http: reqwest::Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(3))
            .build()
            .map_err(|e| e.to_string())?,
        output: &output,
        stop,
        timer_cpu,
    };
    let placement = host.observe().await?;
    if placement.leader.term != 1
        || grid["epoch"] != placement.leader.epoch
        || grid["members"][2]["node_id"] != placement.leader.node_id
        || !placement
            .primary
            .iter()
            .enumerate()
            .all(|(p, slot)| grid["owners"][p]["primary"] == *slot)
    {
        return Err("V3 placement mismatch".into());
    }
    let mut driver = Driver {
        root,
        registration: registration.to_owned(),
        seq: 0,
        host: &host,
        placement,
    };
    driver.idle_recorded().await?;
    if stop.load(Ordering::Acquire) || root.join("stop").try_exists().map_err(|e| e.to_string())? {
        return Err("V3 stopped after idle".into());
    }
    driver.observe_recorded("native-before").await?;
    let result = match workload {
        Workload::V3 => {
            host.measure_at_placement(registration, &[128], &driver.placement)
                .await
        }
        #[cfg(feature = "od7-p3")]
        Workload::Fixed { paced_samples, .. } => {
            host.measure_v3_fixed(registration, &driver.placement, paced_samples)
                .await
        }
    };
    let after = driver.observe_recorded("native-after").await;
    result?;
    after?;
    if stop.load(Ordering::Acquire) || root.join("stop").try_exists().map_err(|e| e.to_string())? {
        return Err("V3 stopped during reads".into());
    }
    receipts.finish(&members.clients)
}
