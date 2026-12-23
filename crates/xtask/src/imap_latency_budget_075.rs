//! OD-7 member-mode latency budget for release 0.75.
//!
//! The contract in `docs/testing/imap/0.75/latency-budget.json` is
//! preregistered: its coefficients are accepted before any measurement is
//! evaluated against them. [`validate_dir`] checks the contract as part of
//! `imap-contract-check`; [`evaluate`] checks a measurement report against it
//! for `imap-latency-budget-evaluate`.

use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::error::Error;
use std::fs;
use std::path::{Path, PathBuf};

pub const FILE: &str = "latency-budget.json";
const RELEASE: &str = "0.75";
const TERMS: [&str; 4] = ["local_p99", "rtt_p99", "fsync_p99", "c_us"];
const FAMILIES: [&str; 4] = ["read", "write", "conditional", "bulk_group"];
const ENDPOINTS: [&str; 2] = ["owner", "non_owner"];
const LOAD_POINTS: [&str; 3] = ["inflight_1", "util_50", "util_80"];
const PAYLOADS: [u64; 2] = [128, 4096];
const RTT_CONDITIONS: [&str; 2] = ["idle", "under_load"];
const EMULATED_RTT_US: [u64; 3] = [200, 500, 1000];
const GATES: [&str; 2] = ["skeleton_checkpoint", "w11_internal_cells"];
const MIN_SAMPLES: u64 = 10_000;
const MAX_CONSTANT_US: u64 = 10_000;
const REPORT_VERSION: u32 = 1;

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct LatencyBudget {
    release: String,
    contract_version: u32,
    status: String,
    decision: String,
    disposition: String,
    accepted_by: String,
    accepted_on: String,
    closure: String,
    formula: String,
    terms: Vec<String>,
    topology: Topology,
    storage_profile: StorageProfile,
    workload: Workload,
    local_baseline: LocalBaseline,
    rtt_method: RttMethod,
    fsync_method: FsyncMethod,
    families: Vec<Family>,
    remedies: Vec<Remedy>,
    evaluation: Evaluation,
    measurements: Measurements,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Topology {
    members: u32,
    replication_factor: u32,
    write_quorum: u32,
    routing: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct StorageProfile {
    journal: String,
    tmpfs_admitted: bool,
    flush: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Workload {
    payload_bytes: Vec<u64>,
    key_distribution: String,
    partitions: u32,
    seed: u64,
    load_points: Vec<LoadPoint>,
    saturation_source: String,
    bulk_shape: BulkShape,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct LoadPoint {
    id: String,
    kind: String,
    value: u64,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct BulkShape {
    items: u32,
    max_partitions: u32,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct LocalBaseline {
    source: String,
    statistic: String,
    same_host: bool,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct RttMethod {
    transport: String,
    payload_bytes: u64,
    min_samples: u64,
    conditions: Vec<String>,
    statistic: String,
    single_host_emulation: Emulation,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Emulation {
    tool: String,
    rtt_us: Vec<u64>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct FsyncMethod {
    probe: String,
    payload_bytes: u64,
    min_samples: u64,
    statistic: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Family {
    id: String,
    operations: Vec<String>,
    k: f64,
    n_owner: u32,
    n_non_owner: u32,
    f: u32,
    c_us: u64,
    reference_ceiling_us: u64,
    hop_basis: String,
    c_basis: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Remedy {
    family: String,
    load_points: Vec<String>,
    attribution: String,
    admitted_fix: String,
    forbidden: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Evaluation {
    gates: Vec<String>,
    every_cell: bool,
    on_miss: String,
    ceiling_policy: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Measurements {
    single_host: Measurement,
    multi_host: Measurement,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Measurement {
    state: String,
    receipt: String,
    receipt_sha256: String,
}

fn load_contract(dir: &Path) -> Result<LatencyBudget, Box<dyn Error>> {
    let path = dir.join(FILE);
    let bytes =
        fs::read(&path).map_err(|error| format!("cannot read {}: {error}", path.display()))?;
    Ok(serde_json::from_slice(&bytes)
        .map_err(|error| format!("invalid {}: {error}", path.display()))?)
}

/// Load and validate the OD-7 contract in `dir`, appending every problem found.
pub fn validate_dir(dir: &Path, problems: &mut Vec<String>) -> Result<(), Box<dyn Error>> {
    validate(&load_contract(dir)?, problems);
    Ok(())
}

fn validate(budget: &LatencyBudget, problems: &mut Vec<String>) {
    if budget.release != RELEASE {
        problems.push(format!("{FILE} release must be {RELEASE}"));
    }
    if budget.contract_version != 1 {
        problems.push(format!("{FILE} contract_version must be 1"));
    }
    if budget.status != "provisional" {
        problems.push(format!(
            "{FILE} status must be provisional while W0 is open"
        ));
    }
    if budget.decision != "OD-7" {
        problems.push(format!("{FILE} decision must be OD-7"));
    }
    validate_disposition(budget, problems);
    require_text("latency budget formula", &budget.formula, problems);
    if budget.terms != TERMS {
        problems.push(format!(
            "latency budget terms must be exactly {TERMS:?}; fsync and the constant are part of the budget"
        ));
    }
    validate_topology(&budget.topology, problems);
    validate_storage(&budget.storage_profile, problems);
    validate_workload(&budget.workload, problems);
    validate_methods(budget, problems);
    validate_families(&budget.families, problems);
    validate_remedies(&budget.remedies, problems);
    validate_evaluation(&budget.evaluation, problems);
    validate_measurements(budget, problems);
}

fn validate_disposition(budget: &LatencyBudget, problems: &mut Vec<String>) {
    match budget.disposition.as_str() {
        "proposed" => {
            if !budget.accepted_by.is_empty() || !budget.accepted_on.is_empty() {
                problems.push(
                    "latency budget is proposed but names an acceptance; set disposition=accepted"
                        .into(),
                );
            }
        }
        "accepted" => {
            require_text("latency budget accepted_by", &budget.accepted_by, problems);
            if !is_iso_date(&budget.accepted_on) {
                problems.push("latency budget accepted_on must be a YYYY-MM-DD date".into());
            }
        }
        other => problems.push(format!(
            "latency budget disposition {other} must be proposed or accepted"
        )),
    }
}

fn validate_topology(topology: &Topology, problems: &mut Vec<String>) {
    if topology.members != 3 || topology.replication_factor != 2 || topology.write_quorum != 2 {
        problems.push(
            "latency budget topology must be the frozen three-member RF=2 write-quorum-2 profile"
                .into(),
        );
    }
    if topology.routing != "server_side_proxy" {
        problems.push("latency budget routing must be server_side_proxy".into());
    }
}

fn validate_storage(storage: &StorageProfile, problems: &mut Vec<String>) {
    if storage.journal != "persistent" {
        problems.push("latency budget journal must be persistent".into());
    }
    if storage.tmpfs_admitted {
        problems
            .push("latency budget cannot admit tmpfs; the fsync term would measure memory".into());
    }
    require_text("latency budget flush policy", &storage.flush, problems);
}

fn validate_workload(workload: &Workload, problems: &mut Vec<String>) {
    if workload.payload_bytes != PAYLOADS {
        problems.push(format!(
            "latency budget payloads must be exactly {PAYLOADS:?} bytes"
        ));
    }
    if workload.key_distribution != "uniform_partitions" || workload.partitions != 271 {
        problems.push("latency budget keys must be uniform over the frozen 271 partitions".into());
    }
    if workload.seed == 0 {
        problems.push("latency budget workload seed must be fixed and non-zero".into());
    }
    let points = workload
        .load_points
        .iter()
        .map(|point| (point.id.as_str(), (point.kind.as_str(), point.value)))
        .collect::<BTreeMap<_, _>>();
    let expected = [
        ("inflight_1", ("concurrency", 1)),
        ("util_50", ("saturation_percent", 50)),
        ("util_80", ("saturation_percent", 80)),
    ];
    if points.len() != workload.load_points.len()
        || points != expected.into_iter().collect::<BTreeMap<_, _>>()
    {
        problems.push(
            "latency budget load points must be exactly inflight_1, util_50 and util_80".into(),
        );
    }
    require_text(
        "latency budget saturation source",
        &workload.saturation_source,
        problems,
    );
    if workload.bulk_shape.items != 16 || workload.bulk_shape.max_partitions != 8 {
        problems
            .push("latency budget bulk shape must be 16 items over at most 8 partitions".into());
    }
}

fn validate_methods(budget: &LatencyBudget, problems: &mut Vec<String>) {
    let baseline = &budget.local_baseline;
    require_text("latency budget local baseline", &baseline.source, problems);
    if baseline.statistic != "p99" || !baseline.same_host {
        problems.push("latency budget local baseline must be a same-host p99".into());
    }

    let rtt = &budget.rtt_method;
    require_text("latency budget RTT transport", &rtt.transport, problems);
    if rtt.payload_bytes == 0 {
        problems.push("latency budget RTT payload must be non-zero".into());
    }
    if rtt.min_samples < MIN_SAMPLES {
        problems.push(format!(
            "latency budget RTT needs at least {MIN_SAMPLES} samples"
        ));
    }
    let conditions = rtt
        .conditions
        .iter()
        .map(String::as_str)
        .collect::<BTreeSet<_>>();
    for condition in RTT_CONDITIONS {
        if !conditions.contains(condition) {
            problems.push(format!(
                "latency budget RTT is missing condition {condition}"
            ));
        }
    }
    if rtt.statistic != "p99" {
        problems.push("latency budget RTT statistic must be p99".into());
    }
    if rtt.single_host_emulation.tool != "tc_netem"
        || rtt.single_host_emulation.rtt_us != EMULATED_RTT_US
    {
        problems.push(format!(
            "latency budget single-host emulation must be tc_netem at {EMULATED_RTT_US:?} us"
        ));
    }

    let fsync = &budget.fsync_method;
    require_text("latency budget fsync probe", &fsync.probe, problems);
    if fsync.payload_bytes == 0 || fsync.min_samples < MIN_SAMPLES || fsync.statistic != "p99" {
        problems.push(format!(
            "latency budget fsync method needs a non-zero payload, at least {MIN_SAMPLES} samples and p99"
        ));
    }
}

fn validate_families(families: &[Family], problems: &mut Vec<String>) {
    let mut ids = BTreeSet::new();
    for family in families {
        let id = family.id.as_str();
        if !ids.insert(id) {
            problems.push(format!("duplicate latency budget family {id}"));
        }
        if !FAMILIES.contains(&id) {
            problems.push(format!("unknown latency budget family {id}"));
        }
        if family.operations.is_empty() {
            problems.push(format!("latency budget family {id} names no operations"));
        }
        if family.k != 1.0 {
            problems.push(format!(
                "latency budget family {id} must use k = 1; local p99 is a floor, not a tuned multiplier"
            ));
        }
        if family.n_owner == 0 {
            problems.push(format!(
                "latency budget family {id} needs at least one round trip; member mode always crosses the network"
            ));
        }
        if family.n_non_owner != family.n_owner + 1 {
            problems.push(format!(
                "latency budget family {id} must budget exactly one forwarded hop for a non-owner endpoint"
            ));
        }
        if id == "read" && family.f != 0 {
            problems.push("latency budget read family must not budget a flush".into());
        }
        if id != "read" && family.f != 4 {
            problems.push(format!(
                "latency budget family {id} must budget the four sequential flushes of a certified write"
            ));
        }
        if family.c_us == 0 || family.c_us > MAX_CONSTANT_US {
            problems.push(format!(
                "latency budget family {id} constant must be within 1..={MAX_CONSTANT_US} us"
            ));
        }
        if family.reference_ceiling_us == 0 {
            problems.push(format!(
                "latency budget family {id} needs a reference ceiling"
            ));
        }
        require_text(
            &format!("latency budget family {id} hop basis"),
            &family.hop_basis,
            problems,
        );
        require_text(
            &format!("latency budget family {id} constant basis"),
            &family.c_basis,
            problems,
        );
    }
    for required in FAMILIES {
        if !ids.contains(required) {
            problems.push(format!("latency budget missing required family {required}"));
        }
    }
}

fn validate_remedies(remedies: &[Remedy], problems: &mut Vec<String>) {
    let write = remedies.iter().find(|remedy| remedy.family == "write");
    let Some(remedy) = write else {
        problems.push("latency budget must preregister the write group-commit remedy".into());
        return;
    };
    if remedy.load_points != ["util_50", "util_80"] {
        problems.push(
            "latency budget write remedy applies only to the util_50 and util_80 load points"
                .into(),
        );
    }
    require_text(
        "latency budget remedy attribution",
        &remedy.attribution,
        problems,
    );
    require_text("latency budget remedy fix", &remedy.admitted_fix, problems);
    if remedy.forbidden != "relaxing any coefficient" {
        problems.push("latency budget remedy must forbid relaxing any coefficient".into());
    }
}

fn validate_evaluation(evaluation: &Evaluation, problems: &mut Vec<String>) {
    let gates = evaluation
        .gates
        .iter()
        .map(String::as_str)
        .collect::<BTreeSet<_>>();
    for gate in GATES {
        if !gates.contains(gate) {
            problems.push(format!("latency budget is not bound to gate {gate}"));
        }
    }
    if !evaluation.every_cell {
        problems.push("latency budget must be evaluated in every cell".into());
    }
    require_text("latency budget on_miss", &evaluation.on_miss, problems);
    if evaluation.ceiling_policy != "claim_withheld" {
        problems.push(
            "latency budget reference ceilings withhold claims; they are not release gates".into(),
        );
    }
}

fn validate_measurements(budget: &LatencyBudget, problems: &mut Vec<String>) {
    let single = &budget.measurements.single_host;
    let multi = &budget.measurements.multi_host;
    for (label, measurement) in [("single_host", single), ("multi_host", multi)] {
        match measurement.state.as_str() {
            "not_run" => {
                if !measurement.receipt.is_empty() || !measurement.receipt_sha256.is_empty() {
                    problems.push(format!(
                        "latency budget {label} measurement not_run must not name a receipt"
                    ));
                }
            }
            "passed" | "missed_revision_recorded" => {
                if budget.disposition != "accepted" {
                    problems.push(
                        "latency budget measurement requires an accepted budget; coefficients are preregistered before evaluation"
                            .into(),
                    );
                }
                require_text(
                    &format!("latency budget {label} receipt"),
                    &measurement.receipt,
                    problems,
                );
                if !is_sha256(&measurement.receipt_sha256) {
                    problems.push(format!(
                        "latency budget {label} receipt_sha256 must be 64 lowercase hex"
                    ));
                }
            }
            other => problems.push(format!(
                "latency budget {label} measurement state {other} must be not_run, passed or missed_revision_recorded"
            )),
        }
    }
    let closed = |measurement: &Measurement| measurement.state == "passed";
    match budget.closure.as_str() {
        "open" => {}
        "accepted_single_host" => {
            if !closed(single) {
                problems.push(
                    "latency budget closure accepted_single_host requires a passed single_host measurement"
                        .into(),
                );
            }
        }
        "accepted_multi_host" => {
            if !closed(single) || !closed(multi) {
                problems.push(
                    "latency budget closure accepted_multi_host requires passed single_host and multi_host measurements"
                        .into(),
                );
            }
        }
        other => problems.push(format!(
            "latency budget closure {other} must be open, accepted_single_host or accepted_multi_host"
        )),
    }
}

/// Whether the recorded OD-7 closure admits `gate`.
///
/// The skeleton checkpoint needs at least the single-host stage. W11 internal
/// cells and the release need the multi-host stage.
pub fn closure_admits(dir: &Path, gate: &str) -> Result<bool, Box<dyn Error>> {
    let budget = load_contract(dir)?;
    Ok(match gate {
        "skeleton_checkpoint" => {
            matches!(
                budget.closure.as_str(),
                "accepted_single_host" | "accepted_multi_host"
            )
        }
        "w11_internal_cells" | "release" => budget.closure == "accepted_multi_host",
        other => return Err(format!("unknown OD-7 gate {other}").into()),
    })
}

/// A measurement report produced by an OD-7 run.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Report {
    pub release: String,
    pub report_version: u32,
    pub host_layout: String,
    pub source_commit: String,
    pub local_baseline_source: String,
    pub storage: ReportStorage,
    pub runs: Vec<ReportRun>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReportStorage {
    pub journal: String,
    pub tmpfs: bool,
    #[serde(default)]
    pub fs_type: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReportRun {
    pub emulated_rtt_us: Option<u64>,
    pub rtt: ReportRtt,
    pub fsync: ReportFsync,
    pub local_p99_us: f64,
    pub cells: Vec<ReportCell>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReportRtt {
    /// Idle RTT p99; this is the budget input.
    pub p99_us: f64,
    #[serde(default)]
    pub p50_us: Option<f64>,
    pub samples: u64,
    /// RTT p99 while owner writes run at util_50; reported, not a budget input.
    pub under_load_p99_us: f64,
    pub under_load_samples: u64,
    pub conditions: Vec<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReportFsync {
    pub p99_us: f64,
    pub samples: u64,
    pub payload_bytes: u64,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReportCell {
    pub family: String,
    pub endpoint: String,
    pub load_point: String,
    pub payload_bytes: u64,
    pub samples: u64,
    pub member_p99_us: f64,
    #[serde(default)]
    pub raft_wait_p99_us: Option<f64>,
    #[serde(default)]
    pub saturation_ops_per_sec: Option<f64>,
    #[serde(default)]
    pub saturation_concurrency: Option<u64>,
    #[serde(default)]
    pub offered_ops_per_sec: Option<f64>,
}

/// Verdict for one report.
#[derive(Debug, Serialize, PartialEq)]
pub struct Verdict {
    pub host_layout: String,
    pub source_commit: String,
    pub outcome: String,
    pub cells: Vec<CellVerdict>,
    pub write_group_commit_remedy_admitted: bool,
    pub claims_withheld: Vec<String>,
}

#[derive(Debug, Serialize, PartialEq)]
pub struct CellVerdict {
    pub emulated_rtt_us: Option<u64>,
    pub family: String,
    pub endpoint: String,
    pub load_point: String,
    pub payload_bytes: u64,
    pub budget_us: f64,
    pub member_p99_us: f64,
    pub passed: bool,
    pub within_reference_ceiling: bool,
}

/// Evaluate `report` against the contract in `dir`.
///
/// Returns `Err` when the contract or report is invalid, including a report
/// evaluated against a budget that is not accepted. A valid report always
/// produces a verdict; `outcome` is `passed` only when every cell passes.
pub fn evaluate(dir: &Path, report: &Report) -> Result<Verdict, Box<dyn Error>> {
    let budget = load_contract(dir)?;
    let mut problems = Vec::new();
    validate(&budget, &mut problems);
    if budget.disposition != "accepted" {
        problems
            .push("latency budget must be accepted before a report is evaluated against it".into());
    }
    validate_report(&budget, report, &mut problems);
    if !problems.is_empty() {
        return Err(problems.join("\n").into());
    }

    let families = budget
        .families
        .iter()
        .map(|family| (family.id.as_str(), family))
        .collect::<BTreeMap<_, _>>();
    let mut cells = Vec::new();
    let mut claims_withheld = BTreeSet::new();
    for run in &report.runs {
        for cell in &run.cells {
            let family = families[cell.family.as_str()];
            let hops = if cell.endpoint == "owner" {
                family.n_owner
            } else {
                family.n_non_owner
            };
            let budget_us = family.k * run.local_p99_us
                + f64::from(hops) * run.rtt.p99_us
                + f64::from(family.f) * run.fsync.p99_us
                + family.c_us as f64;
            let within_reference_ceiling = cell.member_p99_us <= family.reference_ceiling_us as f64;
            if !within_reference_ceiling {
                claims_withheld.insert(cell.family.clone());
            }
            cells.push(CellVerdict {
                emulated_rtt_us: run.emulated_rtt_us,
                family: cell.family.clone(),
                endpoint: cell.endpoint.clone(),
                load_point: cell.load_point.clone(),
                payload_bytes: cell.payload_bytes,
                budget_us,
                member_p99_us: cell.member_p99_us,
                passed: cell.member_p99_us <= budget_us,
                within_reference_ceiling,
            });
        }
    }
    let all_passed = cells.iter().all(|cell| cell.passed);
    Ok(Verdict {
        host_layout: report.host_layout.clone(),
        source_commit: report.source_commit.clone(),
        outcome: if all_passed { "passed" } else { "missed" }.into(),
        write_group_commit_remedy_admitted: !all_passed && remedy_admitted(report, &cells),
        cells,
        claims_withheld: claims_withheld.into_iter().collect(),
    })
}

/// The preregistered write remedy applies only when every miss is a write cell
/// at util_50 or util_80 and Raft proposal wait accounts for at least half of
/// that cell's p99.
fn remedy_admitted(report: &Report, verdicts: &[CellVerdict]) -> bool {
    let measured = report.runs.iter().flat_map(|run| {
        run.cells
            .iter()
            .map(move |cell| (run.emulated_rtt_us, cell))
    });
    verdicts
        .iter()
        .zip(measured)
        .filter(|(verdict, _)| !verdict.passed)
        .all(|(verdict, (_, cell))| {
            verdict.family == "write"
                && matches!(verdict.load_point.as_str(), "util_50" | "util_80")
                && cell
                    .raft_wait_p99_us
                    .is_some_and(|wait| wait * 2.0 >= cell.member_p99_us)
        })
}

fn validate_report(budget: &LatencyBudget, report: &Report, problems: &mut Vec<String>) {
    if report.release != RELEASE {
        problems.push(format!("OD-7 report release must be {RELEASE}"));
    }
    if report.report_version != REPORT_VERSION {
        problems.push(format!("OD-7 report_version must be {REPORT_VERSION}"));
    }
    require_text("OD-7 report source_commit", &report.source_commit, problems);
    require_text(
        "OD-7 report local_baseline_source",
        &report.local_baseline_source,
        problems,
    );
    if report.storage.journal != "persistent" || report.storage.tmpfs {
        problems.push("OD-7 report must use a persistent journal and no tmpfs".into());
    }
    let emulated = report
        .runs
        .iter()
        .map(|run| run.emulated_rtt_us)
        .collect::<Vec<_>>();
    match report.host_layout.as_str() {
        "single_host" => {
            let mut values = emulated.iter().copied().collect::<Option<Vec<_>>>();
            if let Some(values) = values.as_mut() {
                values.sort_unstable();
            }
            if values.as_deref() != Some(&budget.rtt_method.single_host_emulation.rtt_us[..]) {
                problems.push(format!(
                    "OD-7 single_host report needs exactly one run per emulated RTT {EMULATED_RTT_US:?} us"
                ));
            }
        }
        "multi_host" => {
            if emulated != [None] {
                problems.push(
                    "OD-7 multi_host report needs exactly one run without emulated RTT".into(),
                );
            }
        }
        other => problems.push(format!(
            "OD-7 report host_layout {other} must be single_host or multi_host"
        )),
    }
    for run in &report.runs {
        let label = match run.emulated_rtt_us {
            Some(rtt) => format!("run at emulated RTT {rtt} us"),
            None => "multi-host run".to_string(),
        };
        validate_run(budget, run, &label, problems);
    }
}

fn validate_run(budget: &LatencyBudget, run: &ReportRun, label: &str, problems: &mut Vec<String>) {
    let positive = |value: f64| value.is_finite() && value > 0.0;
    if !positive(run.rtt.p99_us) || run.rtt.samples < budget.rtt_method.min_samples {
        problems.push(format!(
            "OD-7 {label} needs a positive RTT p99 from at least {} samples",
            budget.rtt_method.min_samples
        ));
    }
    let conditions = run
        .rtt
        .conditions
        .iter()
        .map(String::as_str)
        .collect::<BTreeSet<_>>();
    if !positive(run.rtt.under_load_p99_us)
        || run.rtt.under_load_samples < budget.rtt_method.min_samples
    {
        problems.push(format!(
            "OD-7 {label} needs a positive under-load RTT p99 from at least {} samples",
            budget.rtt_method.min_samples
        ));
    }
    if RTT_CONDITIONS
        .iter()
        .any(|condition| !conditions.contains(condition))
    {
        problems.push(format!("OD-7 {label} RTT must cover idle and under_load"));
    }
    if !positive(run.fsync.p99_us)
        || run.fsync.samples < budget.fsync_method.min_samples
        || run.fsync.payload_bytes != budget.fsync_method.payload_bytes
    {
        problems.push(format!(
            "OD-7 {label} needs a positive fsync p99 from at least {} samples of {} bytes",
            budget.fsync_method.min_samples, budget.fsync_method.payload_bytes
        ));
    }
    if !positive(run.local_p99_us) {
        problems.push(format!("OD-7 {label} needs a positive local p99"));
    }
    let mut seen = BTreeSet::new();
    for cell in &run.cells {
        let key = (
            cell.family.as_str(),
            cell.endpoint.as_str(),
            cell.load_point.as_str(),
            cell.payload_bytes,
        );
        if !FAMILIES.contains(&key.0)
            || !ENDPOINTS.contains(&key.1)
            || !LOAD_POINTS.contains(&key.2)
            || !PAYLOADS.contains(&key.3)
        {
            problems.push(format!("OD-7 {label} has an unknown cell {key:?}"));
            continue;
        }
        if !seen.insert(key) {
            problems.push(format!("OD-7 {label} repeats cell {key:?}"));
        }
        if !positive(cell.member_p99_us) || cell.samples < MIN_SAMPLES {
            problems.push(format!(
                "OD-7 {label} cell {key:?} needs a positive p99 from at least {MIN_SAMPLES} samples"
            ));
        }
    }
    for family in FAMILIES {
        for endpoint in ENDPOINTS {
            for load_point in LOAD_POINTS {
                for payload in PAYLOADS {
                    if !seen.contains(&(family, endpoint, load_point, payload)) {
                        problems.push(format!(
                            "OD-7 {label} is missing cell ({family}, {endpoint}, {load_point}, {payload})"
                        ));
                    }
                }
            }
        }
    }
}

/// `cargo xtask imap-latency-budget-evaluate --release 0.75 --historical --report <file> [--output <file>]`
pub fn run_evaluate(args: Vec<String>) -> Result<(), Box<dyn Error>> {
    let mut release = None;
    let mut report_path = None;
    let mut output = None;
    let mut historical = false;
    let mut iter = args.into_iter();
    while let Some(arg) = iter.next() {
        match arg.as_str() {
            "--release" => release = iter.next(),
            "--report" => report_path = iter.next().map(PathBuf::from),
            "--output" => output = iter.next().map(PathBuf::from),
            "--historical" if !historical => historical = true,
            other => return Err(format!("unknown argument {other}").into()),
        }
    }
    if release.as_deref() != Some(RELEASE) {
        return Err(format!("imap-latency-budget-evaluate requires --release {RELEASE}").into());
    }
    if !historical {
        return Err("a standalone report is historical evidence only; use --historical for arithmetic replay or imap-od7-run for evidence admission".into());
    }
    let report_path = report_path.ok_or("imap-latency-budget-evaluate requires --report")?;
    let bytes = fs::read(&report_path)
        .map_err(|error| format!("cannot read {}: {error}", report_path.display()))?;
    let report: Report = serde_json::from_slice(&bytes)
        .map_err(|error| format!("invalid {}: {error}", report_path.display()))?;
    let root = crate::doc_check::find_repo_root()?;
    let verdict = evaluate(&crate::imap_contract::contract_dir(&root), &report)?;
    let json = serde_json::to_string_pretty(&verdict)?;
    match output {
        Some(path) => fs::write(&path, format!("{json}\n"))
            .map_err(|error| format!("cannot write {}: {error}", path.display()))?,
        None => println!("{json}"),
    }
    if verdict.outcome != "passed" {
        return Err(format!(
            "OD-7 latency budget missed in {} of {} cells",
            verdict.cells.iter().filter(|cell| !cell.passed).count(),
            verdict.cells.len()
        )
        .into());
    }
    Ok(())
}

fn require_text(label: &str, value: &str, problems: &mut Vec<String>) {
    if value.trim().is_empty() {
        problems.push(format!("{label} must not be empty"));
    }
}

fn is_sha256(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn is_iso_date(value: &str) -> bool {
    let bytes = value.as_bytes();
    bytes.len() == 10
        && bytes[4] == b'-'
        && bytes[7] == b'-'
        && bytes
            .iter()
            .enumerate()
            .all(|(index, byte)| index == 4 || index == 7 || byte.is_ascii_digit())
}
