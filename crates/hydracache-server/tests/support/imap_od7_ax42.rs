//! Opt-in H4 instrumentation. The external runner owns namespace creation and cleanup.
use std::fs;
use std::panic::AssertUnwindSafe;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use futures_util::FutureExt;
use hydracache_client_hc2::od7_pair;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::time::Instant;

#[path = "imap_od7_ax42_cpu.rs"]
mod cpu;
#[path = "imap_od7_h6_local.rs"]
mod local_h6;
#[path = "imap_od7_ax42_support.rs"]
mod setup;
#[cfg(feature = "od7-r9")]
pub(super) use local_h6::{local_h6_now, LocalH6};

use super::ax42_timer::{monotonic_ns, AbsolutePacer, Clock};
use super::h4::{mutation_counts, noop_operation};
use super::measurement::{
    run_pair_phase, Attempt, Completion, DispatchTrace, Mode, PairObservation,
};
use super::{
    ack_receipt::{Stamp, Variant},
    fixed_owners, planned, schedule,
};
use setup::{
    command, coordinate_placement, resources, space, tcp_rtt, validate_absolute,
    window_thread_resources, write_json, Control, Diagnostic, Netem, Network, Process, ServerTrace,
    MIB,
};

const SEED: u64 = 75007;
const RATE: f64 = 1_745.185_762_579_507;
const PACED_LIMIT: usize = 1024;
const FULL_COUNT: usize = 12_288;
const SHORT_COUNT: usize = 1024;
const PAYLOAD_BYTES: usize = 128;

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Kind {
    Noop,
    OwnerGet,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Stage {
    Calibration,
    Observation,
    Aa,
    Comparison,
    PolicyComparison,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Generator {
    C1,
    Tokio,
    Linux,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Arm {
    generator: Generator,
    marked: bool,
}

impl Arm {
    fn observe_stages(self, measurement: bool) -> bool {
        self.marked && measurement
    }
}

#[test]
fn fixed_owners_preserve_unmarked_arms_and_unmarked_warmups() {
    for marked in [false, true] {
        let arm = Arm {
            generator: Generator::C1,
            marked,
        };
        assert!(!arm.observe_stages(false));
        assert_eq!(arm.observe_stages(true), marked);
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    schema_version: u32,
    quickack_variant: Option<Variant>,
    kind: Kind,
    stage: Stage,
    arm_a: Arm,
    arm_b: Arm,
    order: String,
    operations_per_block: usize,
    warmup_operations: usize,
    evidence_dir: PathBuf,
    private_root: PathBuf,
    network: Network,
    #[serde(default)]
    control: Control,
}

impl Config {
    fn cpu_evidence(&self) -> bool {
        self.schema_version == 2 && self.network.isolated()
    }

    fn fixed_blocks(&self) -> Vec<fixed_owners::Block> {
        self.order
            .chars()
            .enumerate()
            .flat_map(|(index, label)| {
                let arm = if label == 'A' { self.arm_a } else { self.arm_b };
                [
                    ("warmup", self.warmup_operations),
                    ("measurement", self.operations_per_block),
                ]
                .map(|(phase, count)| fixed_owners::Block {
                    name: format!("block-{index:03}-{phase}"),
                    phase: "h4-ax42",
                    count,
                    prefix: phase == "warmup",
                    dispatch: json!({"kind":self.kind,"stage":self.stage,"arm":arm,"label":label,
                        "sdk_request_stages_observed":arm.observe_stages(phase == "measurement"),
                        "mode":if arm.generator == Generator::C1 { "closed" } else { "paced" },
                        "limit":if arm.generator == Generator::C1 { 1 } else { PACED_LIMIT },
                        "rate":(arm.generator != Generator::C1).then_some(RATE),
                        "pacer_cpu":self.control.pacer_cpu,
                        "grid_cpus":self.network.isolated().then_some(["1","2","3"]),
                        "namespace_isolated":self.network.isolated()}),
                })
            })
            .collect()
    }

    fn validate_plan(&self, selected: Variant) -> Result<(), String> {
        match (self.schema_version, self.quickack_variant) {
            (1, None) if selected == Variant::E && self.stage != Stage::PolicyComparison => {}
            (2, Some(variant)) if self.kind == Kind::OwnerGet && variant == selected => {}
            _ => return Err("unregistered or mismatched paired QUICKACK variant".into()),
        }
        let short = self.stage == Stage::Calibration;
        let four_blocks = short || self.kind == Kind::Noop;
        let order_valid = if four_blocks {
            matches!(self.order.as_str(), "ABBA" | "BAAB")
        } else {
            matches!(self.order.as_str(), "ABBABAAB" | "BAABABBA")
        };
        let arms_valid = match self.stage {
            Stage::Calibration => true,
            Stage::Observation => {
                self.kind == Kind::OwnerGet
                    && self.arm_a.generator == self.arm_b.generator
                    && !self.arm_a.marked
                    && self.arm_b.marked
            }
            Stage::Aa => self.arm_a == self.arm_b && !self.arm_a.marked,
            Stage::PolicyComparison => {
                self.kind == Kind::OwnerGet
                    && self.arm_a == self.arm_b
                    && !self.arm_a.marked
                    && matches!(self.arm_a.generator, Generator::C1 | Generator::Linux)
            }
            Stage::Comparison => {
                matches!(
                    (self.arm_a.generator, self.arm_b.generator),
                    (Generator::Linux, Generator::Tokio) | (Generator::Tokio, Generator::Linux)
                ) && !self.arm_a.marked
                    && !self.arm_b.marked
            }
        };
        let expected = if short {
            (SHORT_COUNT, schedule::PARTITIONS)
        } else {
            (FULL_COUNT, SHORT_COUNT)
        };
        if !order_valid
            || !arms_valid
            || (self.operations_per_block, self.warmup_operations) != expected
            || (!self.network.isolated() && !short)
            || (self.kind == Kind::Noop && (self.arm_a.marked || self.arm_b.marked))
            || self
                .control
                .stop_file
                .as_ref()
                .is_some_and(|path| !validate_absolute(path))
            || (self.network.isolated() && self.control.stop_file.is_none())
            || self
                .control
                .pacer_cpu
                .is_some_and(|cpu| cpu != cpu::PACER_CPU)
        {
            return Err("unregistered AX42 block plan or control parameters".into());
        }
        if self.cpu_evidence() {
            let paths = [
                self.control.stop_file.as_deref(),
                self.control.placement_request.as_deref(),
                self.control.placement_ready.as_deref(),
                self.control.placement_post_request.as_deref(),
                self.control.placement_post_ready.as_deref(),
            ];
            let distinct = paths
                .iter()
                .copied()
                .collect::<std::collections::BTreeSet<_>>();
            if paths
                .iter()
                .any(|path| !path.is_some_and(validate_absolute))
                || distinct.len() != paths.len()
                || ([self.arm_a, self.arm_b]
                    .iter()
                    .any(|arm| arm.generator == Generator::Linux)
                    && self.control.pacer_cpu != Some(cpu::PACER_CPU))
            {
                return Err("isolated schema 2 requires both placement handshakes and CPU 4 for the Linux pacer".into());
            }
        }
        Ok(())
    }

    fn validate(&self) -> Result<(), String> {
        self.validate_plan(Variant::from_env()?)?;
        let evidence = self
            .evidence_dir
            .canonicalize()
            .map_err(|e| e.to_string())?;
        let private = self
            .private_root
            .canonicalize()
            .map_err(|e| e.to_string())?;
        if !validate_absolute(&self.evidence_dir)
            || !validate_absolute(&self.private_root)
            || evidence.starts_with(&private)
            || private.starts_with(&evidence)
            || fs::read_dir(&evidence)
                .map_err(|e| e.to_string())?
                .next()
                .is_some()
        {
            return Err(
                "evidence needs an empty absolute directory separate from private storage".into(),
            );
        }
        self.network.validate(&private)
    }
}

#[test]
fn paired_policy_comparison_rejects_arm_drift_and_missing_variant() {
    let arm = Arm {
        generator: Generator::Linux,
        marked: false,
    };
    let mut cfg = Config {
        schema_version: 2,
        quickack_variant: Some(Variant::A),
        kind: Kind::OwnerGet,
        stage: Stage::PolicyComparison,
        arm_a: arm,
        arm_b: arm,
        order: "ABBABAAB".into(),
        operations_per_block: FULL_COUNT,
        warmup_operations: SHORT_COUNT,
        evidence_dir: PathBuf::new(),
        private_root: PathBuf::new(),
        network: Network::PrivateNetns {
            namespace_inode: 2,
            host_namespace_inode: 1,
            netem_hook: PathBuf::new(),
        },
        control: Control {
            stop_file: Some(PathBuf::from("/tmp/od7-local-stop")),
            placement_request: Some(PathBuf::from("/tmp/placement-request")),
            placement_ready: Some(PathBuf::from("/tmp/placement-ready")),
            placement_post_request: Some(PathBuf::from("/tmp/placement-post-request")),
            placement_post_ready: Some(PathBuf::from("/tmp/placement-post-ready")),
            pacer_cpu: Some(cpu::PACER_CPU),
        },
    };
    assert!(cfg.validate_plan(Variant::A).is_ok());
    assert!(cfg.validate_plan(Variant::B).is_err());
    cfg.arm_b.generator = Generator::Tokio;
    assert!(cfg.validate_plan(Variant::A).is_err());
    cfg.arm_b = arm;
    cfg.arm_a.marked = true;
    cfg.arm_b.marked = true;
    assert!(cfg.validate_plan(Variant::A).is_err());
    cfg.arm_a = arm;
    cfg.arm_b = arm;
    cfg.stage = Stage::Aa;
    assert!(cfg.validate_plan(Variant::A).is_ok());
    cfg.quickack_variant = None;
    assert!(cfg.validate_plan(Variant::A).is_err());
    cfg.schema_version = 1;
    assert!(cfg.validate_plan(Variant::E).is_ok());
    assert!(cfg.validate_plan(Variant::A).is_err());
    cfg.stage = Stage::PolicyComparison;
    assert!(cfg.validate_plan(Variant::E).is_err());
}

pub(super) fn fixed_registration(
    path: &Path,
    variant: Variant,
) -> Result<Vec<fixed_owners::Block>, String> {
    if !path.is_absolute() {
        return Err("AX42 registration needs an absolute configuration path".into());
    }
    let raw = fs::read(path).map_err(|error| error.to_string())?;
    let cfg: Config = serde_json::from_slice(&raw).map_err(|error| error.to_string())?;
    if cfg.kind != Kind::OwnerGet {
        return Err("only owner GET uses fixed owners".into());
    }
    cfg.validate_plan(variant)?;
    Ok(cfg.fixed_blocks())
}

#[test]
fn registers_external_full_and_calibration_arms_for_all_policies() {
    let temp = tempfile::tempdir().unwrap();
    let registration = temp.path().join("config.json");
    for (stage, order, count, warmup) in [
        ("policy_comparison", "ABBABAAB", FULL_COUNT, SHORT_COUNT),
        ("calibration", "BAAB", SHORT_COUNT, schedule::PARTITIONS),
    ] {
        let arm = json!({"generator":"linux","marked":false});
        let mut config = json!({
            "schema_version":2,"kind":"owner_get","stage":stage,"arm_a":arm,"arm_b":arm,
            "order":order,"operations_per_block":count,"warmup_operations":warmup,
            "evidence_dir":temp.path().join("evidence"), "private_root":temp.path().join("private"),
            "network":{"kind":"private_netns","namespace_inode":2,"host_namespace_inode":1,
                "netem_hook":temp.path().join("netem")},
            "control":{"pacer_cpu":4,"stop_file":temp.path().join("stop"),
                "placement_request":temp.path().join("before-request"),
                "placement_ready":temp.path().join("before-ready"),
                "placement_post_request":temp.path().join("after-request"),
                "placement_post_ready":temp.path().join("after-ready")}
        });
        for variant in [Variant::A, Variant::B, Variant::C, Variant::D, Variant::E] {
            config["quickack_variant"] = json!(variant);
            fs::write(&registration, serde_json::to_vec(&config).unwrap()).unwrap();
            let blocks = fixed_registration(&registration, variant).unwrap();
            let cfg: Config = serde_json::from_value(config.clone()).unwrap();
            assert!(cfg.cpu_evidence());
            assert_eq!(cfg.fixed_blocks(), blocks);
            assert_eq!(blocks.len(), 2 * order.len());
            for (index, pair) in blocks.chunks_exact(2).enumerate() {
                assert_eq!(pair[0].name, format!("block-{index:03}-warmup"));
                assert_eq!(pair[1].name, format!("block-{index:03}-measurement"));
                assert_eq!((pair[0].prefix, pair[0].count), (true, warmup));
                assert_eq!((pair[1].prefix, pair[1].count), (false, count));
                for block in pair {
                    assert_eq!(block.dispatch["pacer_cpu"], 4);
                    assert_eq!(block.dispatch["grid_cpus"], json!(["1", "2", "3"]));
                    assert_eq!(block.dispatch["sdk_request_stages_observed"], false);
                }
            }
        }
        config["control"]["pacer_cpu"] = Value::Null;
        fs::write(&registration, serde_json::to_vec(&config).unwrap()).unwrap();
        assert!(fixed_registration(&registration, Variant::E).is_err());
        config["control"]["pacer_cpu"] = json!(4);
        config["control"]["placement_ready"] = config["control"]["placement_request"].clone();
        fs::write(&registration, serde_json::to_vec(&config).unwrap()).unwrap();
        assert!(fixed_registration(&registration, Variant::E).is_err());
    }
}

struct StopGuard {
    value: Arc<AtomicBool>,
    worker: Option<tokio::task::JoinHandle<()>>,
}

impl StopGuard {
    fn start(path: Option<PathBuf>) -> Self {
        let value = Arc::new(AtomicBool::new(false));
        let worker = path.map(|path| {
            let value = value.clone();
            tokio::spawn(async move {
                loop {
                    match fs::symlink_metadata(&path) {
                        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
                        _ => {
                            value.store(true, Ordering::Relaxed);
                            break;
                        }
                    }
                    tokio::time::sleep(Duration::from_millis(20)).await;
                }
            })
        });
        Self { value, worker }
    }
}

impl Drop for StopGuard {
    fn drop(&mut self) {
        if let Some(worker) = &self.worker {
            worker.abort();
        }
    }
}

struct Fixture {
    cluster: crate::MemberCluster,
    http: reqwest::Client,
    cluster_http: reqwest::Client,
    clients: Vec<hydracache_client_hc2::Hc2Client>,
}

impl Fixture {
    async fn start(
        root: &Path,
        trace_root: &Path,
        fixed_owners: Option<fixed_owners::Roster>,
        variant: Option<Variant>,
    ) -> Result<Self, String> {
        let pki = crate::pki();
        let fixed = fixed_owners.is_some();
        let cluster = crate::MemberCluster::start_fixture(
            "od7-h4-ax42",
            &pki,
            crate::MemberOptions {
                artifact_root: Some(root.join("members")),
                minimum_owned_partitions: 8,
                ax42_read_trace: Some(trace_root.to_owned()),
                fixed_owners,
                quickack_policy: variant.map(Variant::policy),
                ..Default::default()
            },
        )
        .await;
        if !cluster
            .spec
            .addresses
            .iter()
            .all(|address| address.is_ipv4() && address.ip().is_loopback())
        {
            return Err("fixture member listeners must use IPv4 loopback".into());
        }
        let http = reqwest::Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(2))
            .build()
            .map_err(|e| e.to_string())?;
        let ca =
            reqwest::Certificate::from_pem(pki.ca.as_bytes()).map_err(|_| "invalid fixture CA")?;
        let cluster_http = reqwest::Client::builder()
            .no_proxy()
            .add_root_certificate(ca)
            .pool_max_idle_per_host(1)
            .timeout(Duration::from_secs(2))
            .build()
            .map_err(|_| "invalid fixture HTTPS client")?;
        let clients = if fixed {
            cluster.clients.clone()
        } else {
            let mut clients = Vec::new();
            for (slot, adapter) in cluster.adapters.iter().enumerate() {
                clients.push(
                    crate::connect_w10i_generation(adapter, "w10i", 75001 + slot as u64).await,
                );
            }
            clients
        };
        Ok(Self {
            cluster,
            http,
            cluster_http,
            clients,
        })
    }

    async fn placement(&self) -> Result<schedule::Placement, String> {
        schedule::observe(
            &self.http,
            &self.cluster.spec.addresses[6..9],
            &self.cluster.spec.names,
        )
        .await
    }

    async fn readiness(&self) -> Result<Vec<Value>, String> {
        let mut rows = Vec::new();
        for (slot, &address) in self.cluster.spec.addresses[6..9].iter().enumerate() {
            let requested_ns = monotonic_ns();
            let response = self
                .http
                .get(format!("http://{address}{}", crate::ADMIN_READYZ_PATH))
                .send()
                .await
                .map_err(|_| "readiness transport failed")?;
            let code = response.status().as_u16();
            let body: Value = response
                .json()
                .await
                .map_err(|_| "invalid readiness body")?;
            let ready_received_ns = monotonic_ns();
            let consensus_requested_ns = monotonic_ns();
            let consensus: Value = crate::w10h_admin(self.http.get(format!(
                "http://{address}{}",
                hydracache_server::ADMIN_STATUS_PATH
            )))
            .send()
            .await
            .map_err(|_| "consensus status transport failed")?
            .error_for_status()
            .map_err(|_| "consensus status refused")?
            .json()
            .await
            .map_err(|_| "invalid consensus status")?;
            rows.push(json!({"slot":slot, "requested_mono_ns":requested_ns,
                "received_mono_ns":ready_received_ns, "status":code, "imap":body["imap"],
                "consensus_requested_mono_ns":consensus_requested_ns,"consensus_received_mono_ns":monotonic_ns(),
                "consensus":{"source":consensus["source"],"leader":consensus["leader"],"term":consensus["term"],
                    "epoch":consensus["epoch"],"members":consensus["members"],"member_ids":consensus["member_ids"],
                    "voters":consensus["voters"],"voter_ids":consensus["voter_ids"],"quorum_ok":consensus["quorum_ok"]}
            }));
        }
        Ok(rows)
    }

    async fn capability_probe(&self, condition: &'static str) -> Result<Value, String> {
        let token = super::node_token(&self.cluster.spec.root);
        let probe = super::RttProbe {
            http: &self.cluster_http,
            addresses: &self.cluster.spec.addresses[..3],
            key_id: "w10i-fixture",
            token: &token,
        };
        for id in 0..6 {
            probe.diagnostic_once(id, "warmup").await?;
        }
        let mut rows = Vec::new();
        for id in 0..48 {
            rows.push(probe.diagnostic_once(id, condition).await?);
        }
        Ok(json!(rows))
    }
}

struct BlockExecutor<'a> {
    processes: Vec<Process>,
    stop: StopGuard,
    expected_value_sha256: String,
    diagnostic: Option<&'a Diagnostic>,
    cpu: Option<CpuEvidence<'a>>,
}

struct CpuEvidence<'a> {
    reactors: cpu::Reactors,
    admission: cpu::Boundary,
    output: &'a Path,
    stamp: &'a Stamp,
}

impl CpuEvidence<'_> {
    fn check(&self, sample: &cpu::Boundary, timer_tid: Option<u32>) -> Result<(), String> {
        sample.validate(&self.reactors, timer_tid)?;
        sample.follows(&self.admission, false)
    }
}

struct Measure<'a> {
    index: usize,
    arm: Arm,
    count: usize,
    get: Option<Arc<planned::Run>>,
    measured: bool,
    pacer_cpu: Option<usize>,
    plan: Option<&'a schedule::CellPlan<'a>>,
    fixed_probe: Option<FixedProbe<'a>>,
}

struct FixedProbe<'a> {
    path: PathBuf,
    adapters: &'a [hydracache_client_hc2::GrpcMtlsAdapter],
    stamp: Stamp,
}

impl BlockExecutor<'_> {
    async fn phase(&self, measure: Measure<'_>) -> Result<(Value, bool, Option<String>), String> {
        let Measure {
            index,
            arm,
            count,
            get,
            measured,
            pacer_cpu,
            plan,
            fixed_probe,
        } = measure;
        let (mode, limit, lead) = if arm.generator == Generator::C1 {
            (Mode::Closed, 1, Duration::ZERO)
        } else {
            (
                Mode::Paced { rate: RATE },
                PACED_LIMIT,
                Duration::from_millis(5),
            )
        };
        let marked = arm.observe_stages(measured);
        // A fixed roster must never enable SDK tracing on a plain arm or warmup.
        // Successors are observed only in preregistered marked measurements.
        let ack = fixed_probe
            .as_ref()
            .map(|probe| super::ack_receipt::Window::start(probe.adapters, probe.stamp.clone()));
        let before = resources(&self.processes, true);
        let mut trace = DispatchTrace::with_capacity(count);
        let mut end_window = Vec::new();
        let mut window_observation = None;
        let name = if measured { "measurement" } else { "warmup" };
        let prepared = if self.cpu.is_some() && arm.generator == Generator::Linux {
            Some(AbsolutePacer::prepare_on(cpu::PACER_CPU))
        } else {
            None
        };
        let (mut timer, tid, prepare_error) = match prepared {
            Some(Ok((timer, tid))) => (Some(timer), Some(tid), None),
            Some(Err(error)) => (None, None, Some(error)),
            None => (None, None, None),
        };
        let cpu_before = self
            .cpu
            .as_ref()
            .map(|cpu| cpu::Boundary::read(&cpu.reactors, tid));
        let cpu_path = self
            .cpu
            .as_ref()
            .map(|cpu| cpu.output.join(format!("cpu-block-{index:03}-{name}.json")));
        if let Some((cpu, sample)) = self.cpu.as_ref().zip(cpu_before.as_ref()) {
            let checked = prepare_error.map_or_else(|| cpu.check(sample, tid), Err);
            if let Err(error) = checked {
                write_json(
                    cpu_path.as_ref().unwrap(),
                    &cpu.stamp.attach(json!({
                        "block_index":index,"phase":name,"generator":arm.generator,
                        "clock":null,"window_end_ns":null,"elapsed_ns":null,
                        "boundaries":{"before":sample,"window_end":null,"after":null},
                        "passed":false,"issue":error
                    })),
                )?;
                return Err(format!("CPU evidence before {name}: {error}"));
            }
        }
        let mut cpu_window = None;
        let mut sample_end = || {
            cpu_window = self
                .cpu
                .as_ref()
                .map(|cpu| cpu::Boundary::read(&cpu.reactors, tid));
            let observed = self.diagnostic.map(|_| monotonic_ns());
            end_window = resources(&self.processes, false);
            if let Some(observed) = observed {
                window_observation = Some((observed, window_thread_resources(&self.processes)));
            }
        };
        let mut stop_reason = None;
        let clock = Clock::capture(lead);
        if let Some(timer) = timer.as_mut() {
            timer.begin(clock, count, RATE)?;
        } else if arm.generator == Generator::Linux {
            timer = Some(
                AbsolutePacer::start_on(clock, count, RATE, pacer_cpu)
                    .map_err(|e| format!("start absolute pacer: {e}"))?,
            );
        }
        let marks = marked.then(|| od7_pair::Guard::start(clock.start.into_std(), count));
        let completion = if get.is_some() {
            Completion::Rpc
        } else {
            Completion::Noop
        };
        let phase = run_pair_phase(
            count,
            mode,
            limit,
            completion,
            PairObservation {
                clock,
                timer: timer.as_mut(),
                stop: &self.stop.value,
                at_window_end: &mut sample_end,
                stop_reason: &mut stop_reason,
            },
            &mut trace,
            |row: Attempt, start: Instant| {
                let get = get.clone();
                async move {
                    let Some(get) = get else {
                        return noop_operation(row, start);
                    };
                    if marked {
                        od7_pair::within(row.id as usize, get.operation(row, start)).await
                    } else {
                        get.operation(row, start).await
                    }
                }
            },
        )
        .await;
        let cpu_after = self
            .cpu
            .as_ref()
            .map(|cpu| cpu::Boundary::read(&cpu.reactors, tid));
        let drain_observed = self.diagnostic.map(|_| monotonic_ns());
        let after = resources(&self.processes, true);
        let timer = timer.map(AbsolutePacer::finish);
        let cpu_issue =
            if let Some(cpu) = self.cpu.as_ref() {
                let cpu_before = cpu_before.as_ref().expect("CPU evidence before phase");
                let cpu_after = cpu_after.as_ref().expect("CPU evidence after phase");
                let checked = cpu_window
                    .as_ref()
                    .ok_or_else(|| "dispatch window close was not sampled".to_owned())
                    .and_then(|window| {
                        cpu.check(window, tid)?;
                        cpu.check(cpu_after, tid)?;
                        window.follows(cpu_before, true)?;
                        cpu_after.follows(window, true)
                    });
                write_json(cpu_path.as_ref().unwrap(), &cpu.stamp.attach(json!({
                "block_index":index,"phase":name,"generator":arm.generator,
                "clock":clock,"window_end_ns":trace.window_end_ns,"elapsed_ns":phase.elapsed_ns,
                "boundaries":{"before":cpu_before,"window_end":cpu_window,"after":cpu_after},
                "passed":checked.is_ok(),"issue":checked.as_ref().err()
            })))?;
                checked
                    .err()
                    .map(|error| format!("CPU evidence in {name}: {error}"))
            } else {
                None
            };
        let captures = marks.map(od7_pair::Guard::finish);
        let ack_issue = ack.zip(fixed_probe.as_ref()).and_then(|(window, probe)| {
            let name = if measured { "measurement" } else { "warmup" };
            let block = format!("block-{index:03}-{name}");
            window
                .finish(
                    &probe.path.with_file_name(format!("quickack-{block}.json")),
                    &block,
                    plan.expect("fixed owner GET plan"),
                    count,
                )
                .err()
        });
        let poll_issue = fixed_probe.as_ref().filter(|_| marked).and_then(|probe| {
            fixed_owners::save_successors(
                &probe.path,
                plan.expect("fixed owner GET plan"),
                &phase,
                captures.as_ref().expect("fixed owner GET poll capture"),
            )
            .err()
        });
        let diagnostic_issue = if let (Some(diagnostic), Some((window_observed, window_threads))) =
            (self.diagnostic, window_observation)
        {
            let name = if measured { "measurement" } else { "warmup" };
            write_json(
                &diagnostic
                    .root
                    .join(format!("window-{index:03}-{name}.json")),
                &json!({"schema_version":1,"block_index":index,"phase":name,"marked":marked,
                    "clock_identity":diagnostic.clock_identity,"clock":clock,
                    "window_end_ns":trace.window_end_ns,"elapsed_ns":phase.elapsed_ns,
                    "window_end_observed_mono_ns":window_observed,
                    "drain_completed_observed_mono_ns":drain_observed,
                    "resources":{"before":before,"window_end":end_window,
                        "window_end_threads":window_threads,"after":after}}),
            )
            .err()
            .map(|error| format!("§156 window sidecar: {error}"))
        } else {
            None
        }
        .or(cpu_issue.clone())
        .or(poll_issue)
        .or(ack_issue);
        let complete = stop_reason.is_none()
            && phase.first_failure_id.is_none()
            && phase.planned == count
            && phase.attempts.len() == count
            && trace.releases.len() == count
            && trace.reaps.len() == count
            && timer
                .as_ref()
                .is_none_or(|value| value.producer_terminal == "completed");
        let routes_good = plan.is_none_or(|plan| {
            phase.samples().is_some()
                && phase.attempts.iter().zip(&plan.slots).all(|(row, slot)| {
                    row.id == slot.id as u64
                        && row.owner_slot == Some(slot.owner)
                        && row.endpoint_slot == Some(slot.owner)
                        && row.mutation_method.is_none()
                        && row.observed_value_sha256.as_deref() == Some(&self.expected_value_sha256)
                })
        });
        let observations_good = captures.as_ref().is_none_or(|capture| capture.repeated_stages == 0
            && phase.attempts.iter().all(|row| {
                let trace = &capture.rows[row.id as usize];
                matches!((trace.invoke_submit_ns, trace.grpc_send_poll_ns, trace.grpc_decoded_response_ns, trace.invoke_done_ns),
                    (Some(submit),Some(poll),Some(decoded),Some(done)) if row.primary.start_ns.is_some_and(|start|start <= submit)
                    && submit <= poll && poll <= decoded && decoded <= done
                    && row.primary.reply_ns.is_some_and(|reply| done <= reply)
                    && Some(trace.generation) == row.endpoint_slot.map(|slot| 75001 + slot as u64))
            }));
        let transport = captures.map(|capture| {
            let rows = capture.rows.iter().enumerate().filter(|(_, row)| row.invoke_submit_ns.is_some())
                .map(|(id, row)| json!({"id":id,"generation":row.generation,"correlation":row.correlation,
                    "invoke_submit_ns":row.invoke_submit_ns,"grpc_request_stream_poll_ns":row.grpc_send_poll_ns,
                    "grpc_decoded_response_ns":row.grpc_decoded_response_ns,"invoke_done_ns":row.invoke_done_ns}))
                .collect::<Vec<_>>();
            json!({"rows":rows,"repeated_stages":capture.repeated_stages,"tcp_wire":null})
        });
        let passed = complete && routes_good && observations_good && cpu_issue.is_none();
        Ok((
            json!({
                "schema_version":1,"phase":phase,"clock":clock,"releases":trace.releases,"reaps":trace.reaps,
                "window_end_ns":trace.window_end_ns,"active_at_window_end":trace.active_at_window_end,
                "timer":timer,"stop_reason":stop_reason,"transport":transport,"passed":passed,
                "resources":{"before":before,"window_end":end_window,"after":after}
            }),
            passed,
            diagnostic_issue,
        ))
    }
}

fn ready(value: &Result<Vec<Value>, String>) -> bool {
    value.as_ref().is_ok_and(|rows| {
        rows.len() == 3
            && rows.iter().all(|row| {
                row["status"] == 200
                    && row["imap"]["reason"] == "ready"
                    && row["consensus"]["quorum_ok"] == true
                    && row["consensus"]["members"] == 3
                    && row["consensus"]["voters"] == 3
                    && row["consensus"]["voter_ids"]
                        .as_array()
                        .is_some_and(|ids| ids.len() == 3)
                    && row["consensus"] == rows[0]["consensus"]
                    && row["imap"]["epoch"] == row["consensus"]["epoch"]
            })
    })
}

fn correlate_server(phase: &Value, marks: &Value) -> bool {
    use std::collections::{BTreeMap, BTreeSet};

    let Some(rows) = marks["rows"].as_array() else {
        return false;
    };
    let mut contexts = BTreeMap::new();
    let mut dispatches = BTreeSet::new();
    let mut proofs = BTreeSet::new();
    let mut reads = BTreeSet::new();
    for row in rows {
        let Some(slot) = row["slot"].as_u64() else {
            return false;
        };
        let Some(context) = row["context"].as_str() else {
            return false;
        };
        let fields = &row["fields"];
        let invocation = || {
            fields[0]
                .as_str()
                .and_then(|gen| gen.parse::<u64>().ok())
                .zip(fields[1].as_str().and_then(|corr| corr.parse::<u64>().ok()))
                .map(|(gen, corr)| (slot, gen, corr))
        };
        match row["event"].as_str() {
            Some("hc2_dispatch") => {
                if let Some(request) = invocation() {
                    dispatches.insert(request);
                }
            }
            Some("h2_get_read_index_context") => {
                if let Some((request, context)) = invocation().zip(fields[2].as_str()) {
                    if contexts.insert(request, context).is_some() {
                        return false;
                    }
                }
            }
            Some("index_done") => {
                proofs.insert((slot, context));
            }
            Some("owner_read") if fields[0] == "true" => {
                reads.insert((slot, context));
            }
            _ => {}
        }
    }
    let Some(transport) = phase["transport"]["rows"].as_array() else {
        return false;
    };
    !transport.is_empty()
        && transport.iter().all(|row| {
            row["generation"]
                .as_u64()
                .zip(row["correlation"].as_u64())
                .is_some_and(|(generation, correlation)| {
                    let Some(slot) = generation.checked_sub(75001).filter(|slot| *slot < 3) else {
                        return false;
                    };
                    let request = (slot, generation, correlation);
                    dispatches.contains(&request)
                        && contexts.get(&request).is_some_and(|context| {
                            proofs.contains(&(slot, *context)) && reads.contains(&(slot, *context))
                        })
                })
        })
}

async fn execute(
    cfg: &Config,
    scratch: &Path,
    trace_root: Option<&Path>,
    diagnostic: Option<&Diagnostic>,
    stamp: &mut Option<Stamp>,
) -> Result<(), String> {
    let output = &cfg.evidence_dir;
    let blocks = cfg.fixed_blocks();
    let mut fixed = if cfg.kind == Kind::OwnerGet {
        fixed_owners::Admission::from_env(output, &blocks)?
    } else {
        None
    };
    if cfg.schema_version == 2 && fixed.is_none() {
        return Err("paired QUICKACK comparisons require a fixed owner registration".into());
    }
    *stamp = fixed.as_ref().map(fixed_owners::Admission::stamp);
    let mut processes = vec![Process {
        pid: std::process::id(),
        role: "generator",
        slot: None,
    }];
    let mut server_trace = trace_root
        .map(|root| ServerTrace::create(root, diagnostic))
        .transpose()?;
    let fixture = if let Some(trace_root) = trace_root {
        Some(
            Fixture::start(
                scratch,
                trace_root,
                fixed.as_ref().map(fixed_owners::Admission::roster),
                fixed.as_ref().map(fixed_owners::Admission::variant),
            )
            .await?,
        )
    } else {
        None
    };
    let (placement, grid_admission) = if let Some(fixture) = &fixture {
        for slot in 0..3 {
            processes.push(Process {
                pid: fixture.cluster.daemons[slot].0.id(),
                role: "member",
                slot: Some(slot),
            });
        }
        let (receipt, grid_admission) = coordinate_placement(
            &fixture.cluster,
            cfg.control.placement_request.as_deref(),
            cfg.control.placement_ready.as_deref(),
            cfg.network.isolated(),
            &output.join("placement-threads-admission.json"),
        )
        .await?;
        write_json(&output.join("placement-admission.json"), &receipt)?;
        let placement = if let Some(admission) = &mut fixed {
            if cfg.network.isolated() {
                let identities = grid_admission
                    .iter()
                    .map(|grid| grid.fixed_identity())
                    .collect::<Vec<_>>()
                    .try_into()
                    .map_err(|_| "expected three grid thread identities")?;
                admission.bind_grid(identities);
            }
            admission.check("initial", &fixture.cluster, &[]).await?;
            tokio::time::sleep(Duration::from_millis(500)).await;
            admission.check("stable", &fixture.cluster, &[]).await?
        } else {
            fixture.placement().await?
        };
        (Some(placement), grid_admission)
    } else {
        (None, Vec::new())
    };
    let expected_value_sha256 = crate::sha256_hex(&planned::payload(SEED, PAYLOAD_BYTES, 0));
    let members = fixture.as_ref().map(|fixture| (0..3).map(|slot| json!({
        "slot":slot,"pid":fixture.cluster.daemons[slot].0.id(),"node_id":fixture.cluster.spec.names[slot],
        "connection_generation":75001 + slot,"loopback":true,
        "listeners":{"member_slot":slot,"native_client_slot":3+slot,"admin_slot":6+slot,"hc2_slot":9+slot}
    })).collect::<Vec<_>>());
    let run = json!({
        "schema_version":1,"kind":cfg.kind,"stage":cfg.stage,"arm_a":cfg.arm_a,"arm_b":cfg.arm_b,
        "order":cfg.order,"operations_per_block":cfg.operations_per_block,"warmup_operations":cfg.warmup_operations,
        "seed":SEED,"partitions":schedule::PARTITIONS,"payload_bytes":PAYLOAD_BYTES,"rate":RATE,
        "paced_in_flight_limit":PACED_LIMIT,"processes":processes,"members":members,"replication_factor":fixture.as_ref().map(|_|2),
        "network_kind":if cfg.network.isolated() {"private_netns"} else {"local_loopback"},
        "clk_tck":command("getconf",&["CLK_TCK"])?.trim().parse::<u64>().map_err(|e|e.to_string())?,
        "readiness_probes":"before and after each block outside measured windows",
        "cpu_method":"proc per process, bracketed stat window boundary; TID context switches at outer boundaries",
        "tcp_wire":null
    });
    let run = if let Some(stamp) = stamp.as_ref() {
        stamp.attach(run)
    } else {
        run
    };
    write_json(&output.join("run.json"), &run)?;
    let ports = fixture.as_ref().map(|fixture| {
        fixture.cluster.spec.addresses[..3]
            .iter()
            .map(std::net::SocketAddr::port)
            .collect::<Vec<_>>()
    });
    let mut netem = None;
    let plan = if let (Some(fixture), Some(placement), Some(ports)) = (&fixture, &placement, &ports)
    {
        let plan = schedule::CellPlan::build(
            placement,
            ("read", "owner", PAYLOAD_BYTES),
            "h4-ax42",
            SEED,
            cfg.operations_per_block,
        )?;
        write_json(&output.join("plan.json"), &plan)?;
        if let Some(admission) = &mut fixed {
            let registered = blocks
                .iter()
                .map(|block| (block, &plan))
                .collect::<Vec<_>>();
            admission
                .check("before-preload", &fixture.cluster, &registered)
                .await?;
        }
        let preload_start = monotonic_ns();
        let preload = planned::preload(&plan, &fixture.clients).await;
        write_json(
            &output.join("preload.json"),
            &json!({"operations":preload.as_ref().ok(),
            "issue":preload.as_ref().err(),"plan_sha256":plan.digest(),"outside_window":true,
            "started_mono_ns":preload_start,"finished_mono_ns":monotonic_ns(),
            "value_sha256":expected_value_sha256}),
        )?;
        if !matches!(preload, Ok(count) if count == schedule::PARTITIONS) {
            return Err("one-time owner preload did not settle on all partitions".into());
        }
        let baseline = fixture.capability_probe("baseline").await;
        let members = ports
            .iter()
            .enumerate()
            .map(|(slot, &port)| (fixture.cluster.daemons[slot].0.id(), port))
            .collect::<Vec<_>>();
        let baseline_tcp = cfg
            .network
            .isolated()
            .then(|| tcp_rtt(&members))
            .transpose()?;
        netem = Some(Netem::apply(&cfg.network, ports, output, scratch)?);
        let active = fixture.capability_probe("active").await;
        write_json(
            &output.join("rtt-probe.json"),
            &json!({
                "kind":"fixture_to_member_https_capabilities","request_body_bytes":0,
                "member_to_member":false,"configured_one_way_us":cfg.network.isolated().then_some(100),
                "baseline":baseline,"active":active
            }),
        )?;
        if baseline.is_err() || active.is_err() {
            return Err("member capabilities RTT probe failed".into());
        }
        if let Some(baseline) = baseline_tcp {
            let active = tcp_rtt(&members)?;
            write_json(
                &output.join("tcp-rtt.json"),
                &json!({"baseline":baseline,"active":active}),
            )?;
            if baseline["rows"].as_array().is_none_or(Vec::is_empty)
                || active["rows"].as_array().is_none_or(Vec::is_empty)
            {
                return Err("real reciprocal member TCP RTT was unavailable".into());
            }
        }
        Some(plan)
    } else {
        None
    };
    let plan_sha256 = plan.as_ref().map(schedule::CellPlan::digest);
    let cpu = if cfg.cpu_evidence() {
        let reactors: cpu::Reactors = grid_admission
            .iter()
            .map(|grid| grid.fixed_identity())
            .collect::<Vec<_>>()
            .try_into()
            .map_err(|_| "CPU evidence needs three attested reactor TIDs")?;
        let admission = cpu::Boundary::read(&reactors, None);
        let checked = admission.validate(&reactors, None);
        let stamp = stamp
            .as_ref()
            .ok_or("CPU evidence needs a fixed owner registration")?;
        write_json(
            &output.join("cpu-admission.json"),
            &stamp.attach(json!({
                "boundary":admission,"passed":checked.is_ok(),"issue":checked.as_ref().err()
            })),
        )?;
        checked?;
        Some(CpuEvidence {
            reactors,
            admission,
            output,
            stamp,
        })
    } else {
        None
    };
    let runner = BlockExecutor {
        processes,
        stop: StopGuard::start(cfg.control.stop_file.clone()),
        expected_value_sha256,
        diagnostic,
        cpu,
    };
    let stages = AssertUnwindSafe(async {
        for (index, label) in cfg.order.chars().enumerate() {
            let arm = if label == 'A' { cfg.arm_a } else { cfg.arm_b };
            let remaining = (cfg.order.len() - index) * (cfg.operations_per_block + cfg.warmup_operations);
            let free_root_bytes = space(scratch, 64 * MIB + u64::from(fixture.is_some()) * 4 * MIB)?;
            let free_evidence_bytes = space(output, (remaining as u64) * 4096 + 8 * MIB)?;
            if let (Some(admission), Some(fixture), Some(plan)) = (&mut fixed, &fixture, &plan) {
                admission.check(&format!("block-{index:03}-before"), &fixture.cluster,
                    &[(&blocks[index * 2], plan), (&blocks[index * 2 + 1], plan)]).await?;
            }
            let placement_before = match &fixture { Some(fixture) => Some(fixture.placement().await), None => None };
            let writes_before = match &fixture { Some(fixture) => Some(mutation_counts(&fixture.http,&fixture.cluster).await), None => None };
            let readiness_before = match &fixture { Some(fixture) => Some(fixture.readiness().await), None => None };
            let placement_good = placement_before.as_ref().is_none_or(|current| current.as_ref().ok() == placement.as_ref());
            let readiness_good = readiness_before.as_ref().is_none_or(ready);
            let metrics_good = writes_before.as_ref().is_none_or(Result::is_ok);
            let get = || plan.as_ref().zip(fixture.as_ref()).map(|(plan, fixture)| planned::Run::new(plan,&fixture.clients));
            let poll_path = |phase: &str| fixed.as_ref().map(|admission| FixedProbe {
                path: output.join(format!("owners-block-{index:03}-{phase}-poll-successors.json")),
                adapters: fixture.as_ref().expect("fixed owner GET fixture").cluster.adapters.as_slice(),
                stamp: admission.stamp(),
            });
            let warmup_polls = poll_path("warmup");
            let measurement_polls = poll_path("measurement");
            let mut issue = None;
            let (warmup, warmup_passed) = if placement_good && readiness_good && metrics_good {
                match runner.phase(Measure {index,arm,count:cfg.warmup_operations,get:get(),
                    measured:false, pacer_cpu:cfg.control.pacer_cpu,plan:plan.as_ref(),fixed_probe:warmup_polls}).await {
                    Ok((phase,passed,diagnostic_issue)) => {
                        issue = diagnostic_issue;
                        (Some(phase),passed && issue.is_none())
                    }
                    Err(error) => { issue = Some(error); (None,false) }
                }
            } else { (None,false) };
            if let (Some(admission), Some(fixture), Some(plan)) = (&mut fixed, &fixture, &plan) {
                admission.check(&format!("block-{index:03}-before-issue"), &fixture.cluster,
                    &[(&blocks[index * 2 + 1], plan)]).await?;
            }
            let readiness_at_window = match &fixture { Some(fixture) => Some(fixture.readiness().await), None => None };
            let (measurement, phase_passed, server_marks) = if warmup_passed && readiness_at_window.as_ref().is_none_or(ready) {
                let mut gated = true;
                if arm.marked {
                    if let Err(error) = server_trace.as_mut().expect("marked owner GET").gate(true).await {
                        issue = Some(error);
                        gated = false;
                    }
                }
                let (phase, passed) = if gated {
                    match runner.phase(Measure {index,arm,count:cfg.operations_per_block,get:get(),
                        measured:true,pacer_cpu:cfg.control.pacer_cpu,plan:plan.as_ref(),fixed_probe:measurement_polls}).await {
                        Ok((phase,passed,diagnostic_issue)) => {
                            issue = diagnostic_issue;
                            (Some(phase),passed)
                        }
                        Err(error) => { issue = Some(error); (None,false) }
                    }
                } else { (None,false) };
                let marks = if arm.marked {
                    let trace = server_trace.as_mut().expect("marked owner GET");
                    if let Err(error) = trace.gate(false).await { issue = Some(error); }
                    Some(trace.collect())
                } else { None };
                let matched = marks.as_ref().is_none_or(|marks| marks["errors"].as_array().is_some_and(Vec::is_empty)
                    && phase.as_ref().is_some_and(|phase| correlate_server(phase,marks)));
                (phase,passed && matched && issue.is_none(),marks)
            } else { (None,false,None) };
            let server_off = if arm.marked { None } else if let Some(trace) = &mut server_trace {
                Some(match trace.gate(false).await {
                    Ok(()) => trace.off_receipt(),
                    Err(error) => Err(error),
                })
            } else { None };
            let writes_after = match &fixture { Some(fixture) => Some(mutation_counts(&fixture.http,&fixture.cluster).await), None => None };
            let readiness_after = match &fixture { Some(fixture) => Some(fixture.readiness().await), None => None };
            let placement_after = match &fixture { Some(fixture) => Some(fixture.placement().await), None => None };
            let no_write_effects = writes_before.as_ref().zip(writes_after.as_ref())
                .is_none_or(|(before,after)| before.as_ref().ok().is_some_and(|before|Some(before)==after.as_ref().ok()));
            let stable = placement_good && placement_after.as_ref().is_none_or(|after|after.as_ref().ok()==placement.as_ref());
            let passed = phase_passed && stable && no_write_effects && readiness_after.as_ref().is_none_or(ready)
                && server_off.as_ref().is_none_or(Result::is_ok);
            let block = json!({
                "schema_version":1,"index":index,"arm":label,"generator":arm.generator,"marked":arm.marked,
                "plan_sha256":plan_sha256,"warmup_count":cfg.warmup_operations,"passed":passed,"issue":issue,
                "measurement":measurement,"warmup":warmup,"placement":{"before":placement_before,"after":placement_after},
                "readiness":{"before":readiness_before,"at_window":readiness_at_window,"after":readiness_after},
                "server_off":server_off,
                "write_counters":{"before":writes_before,"after":writes_after},"server_marks":server_marks,
                "placement_stable":stable,"write_counters_unchanged":no_write_effects,
                "free_root_bytes":free_root_bytes,"free_evidence_bytes":free_evidence_bytes
            });
            write_json(&output.join(format!("block-{index:03}.json")), &block)?;
            if let (Some(admission), Some(fixture), Some(plan)) = (&mut fixed, &fixture, &plan) {
                admission.check(&format!("block-{index:03}-after"), &fixture.cluster,
                    &[(&blocks[index * 2], plan), (&blocks[index * 2 + 1], plan)]).await?;
            }
            if !passed {
                return Err(format!("diagnostic stopped after incomplete block {index}"));
            }
        }
        Ok(())
    }).catch_unwind().await.unwrap_or(Err("fixture panicked while a block was active".into()));
    if stages.is_err() {
        // Flush the still-live members before their process guards are dropped.
        if let Some(trace) = &mut server_trace {
            let _ = trace.gate(false).await;
        }
    }
    let after_placement = if let Some(fixture) = &fixture {
        coordinate_placement(
            &fixture.cluster,
            cfg.control.placement_post_request.as_deref(),
            cfg.control.placement_post_ready.as_deref(),
            cfg.network.isolated(),
            &output.join("placement-threads-after.json"),
        )
        .await
        .and_then(|(receipt, grid_after)| {
            if grid_after != grid_admission {
                return Err("self-attested grid thread identity changed during measurement".into());
            }
            write_json(&output.join("placement-after.json"), &receipt)
        })
    } else {
        Ok(())
    };
    let fixed_final =
        if let (Some(admission), Some(fixture), Some(plan)) = (&mut fixed, &fixture, &plan) {
            let registered = blocks.iter().map(|block| (block, plan)).collect::<Vec<_>>();
            admission
                .check("final", &fixture.cluster, &registered)
                .await
                .map(|_| ())
        } else {
            Ok(())
        };
    let cleanup = netem.map(|netem| netem.finish(output)).unwrap_or(Ok(()));
    stages.and(after_placement).and(fixed_final).and(cleanup)
}

fn seal(output: &Path) -> Result<(), String> {
    use std::collections::BTreeMap;
    let mut files = BTreeMap::new();
    for file in fs::read_dir(output).map_err(|e| e.to_string())? {
        let file = file.map_err(|e| e.to_string())?;
        let name = file
            .file_name()
            .to_str()
            .ok_or("non-UTF8 evidence filename")?
            .to_owned();
        if !file.file_type().map_err(|e| e.to_string())?.is_file() || !name.ends_with(".json") {
            return Err("unexpected file in raw evidence directory".into());
        }
        let bytes = fs::read(file.path()).map_err(|e| e.to_string())?;
        files.insert(name, crate::sha256_hex(&bytes));
    }
    write_json(
        &output.join("manifest.json"),
        &json!({"schema_version":1,"files":files}),
    )
}

pub(crate) async fn run() {
    assert_eq!(
        std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref(),
        Ok("1")
    );
    let path = PathBuf::from(
        std::env::var_os("HYDRACACHE_OD7_H4_AX42_CONFIG").expect("explicit private H4 pair config"),
    );
    assert!(validate_absolute(&path));
    let cfg: Config =
        serde_json::from_slice(&fs::read(path).unwrap()).expect("valid H4 AX42 configuration");
    cfg.validate().expect("H4 AX42 preflight");
    let diagnostic = Diagnostic::from_env(&cfg.evidence_dir, &cfg.private_root)
        .expect("§156 diagnostics directory");
    space(&cfg.private_root, 64 * MIB).expect("persistent space reserve");
    let scratch = tempfile::Builder::new()
        .prefix("od7-h4-ax42-")
        .tempdir_in(&cfg.private_root)
        .expect("fresh private fixture directory");
    assert!(std::env::var_os("HYDRACACHE_OD7_HC2_CLIENT_TRACE").is_none());
    let trace_root = (cfg.kind == Kind::OwnerGet).then(|| {
        tempfile::Builder::new()
            .prefix("od7-h4-private-marks-")
            .tempdir_in(cfg.evidence_dir.parent().unwrap())
            .expect("fresh private marker directory")
    });
    let mut stamp = None;
    let result = AssertUnwindSafe(execute(
        &cfg,
        scratch.path(),
        trace_root.as_ref().map(tempfile::TempDir::path),
        diagnostic.as_ref(),
        &mut stamp,
    ))
    .catch_unwind()
    .await
    .unwrap_or(Err("fixture panicked; see private diagnostic log".into()));
    let trace_path = trace_root
        .as_ref()
        .map(|directory| directory.path().to_owned());
    let export = match (diagnostic.as_ref(), trace_path.as_deref()) {
        (Some(diagnostic), Some(trace_path)) => {
            diagnostic.retain_native_markers(trace_path, result.is_ok())
        }
        _ => Ok(()),
    };
    let result = if let (Err(fixture), Err(export)) = (&result, &export) {
        Err(format!("{fixture}; raw marker export: {export}"))
    } else {
        result.and(export)
    };
    if cfg.network.isolated() {
        // The namespace coordinator owns archival and cleanup of its private roots.
        // The public manifest describes only evidence written to evidence_dir.
        let _ = scratch.keep();
        if let Some(trace_root) = trace_root {
            let _ = trace_root.keep();
        }
    }
    if result.is_err() {
        if let Some(trace_path) = trace_path {
            write_json(
                &cfg.evidence_dir.join("retained-server-marks.json"),
                &ServerTrace::attach(&trace_path).collect(),
            )
            .unwrap();
        }
    }
    let attempted_blocks = fs::read_dir(&cfg.evidence_dir)
        .unwrap()
        .filter_map(Result::ok)
        .filter(|entry| {
            entry
                .file_name()
                .to_str()
                .is_some_and(|name| name.starts_with("block-"))
        })
        .count();
    let verdict = json!({
        "schema_version":1,"kind":cfg.kind,"stage":cfg.stage,"planned_blocks":cfg.order.len(),
        "attempted_blocks":attempted_blocks,"passed":result.is_ok(),"error":result.as_ref().err(),
        "private_roots_retained":cfg.network.isolated()
    });
    let verdict = if let Some(stamp) = stamp {
        stamp.attach(verdict)
    } else if let Some(variant) = cfg.quickack_variant {
        let mut verdict = verdict;
        verdict["schema_version"] = json!(2);
        verdict["quickack_variant"] = json!(variant);
        verdict["reference_sha256"] = Value::Null;
        verdict["map_sha256"] = Value::Null;
        verdict
    } else {
        verdict
    };
    write_json(&cfg.evidence_dir.join("verdict.json"), &verdict).unwrap();
    seal(&cfg.evidence_dir).unwrap();
    result.expect("H4 AX42 pair did not complete");
}
