//! OD-7 member-mode latency budget contract for release 0.75.
//!
//! The budget is preregistered: coefficients are written and accepted before any
//! skeleton measurement is evaluated against them. A measured result therefore
//! cannot be recorded against a budget that is still only proposed.

use serde::Deserialize;
use std::collections::BTreeSet;
use std::error::Error;
use std::fs;
use std::path::Path;

pub const FILE: &str = "latency-budget.json";
const RELEASE: &str = "0.75";
const TERMS: [&str; 4] = ["local_p99", "rtt_p99", "fsync_p99", "c_us"];
const FAMILIES: [&str; 4] = ["read", "write", "conditional", "bulk_group"];
const ENDPOINTS: [&str; 2] = ["owner", "non_owner"];
const RTT_CONDITIONS: [&str; 2] = ["idle", "under_load"];
const GATES: [&str; 2] = ["skeleton_checkpoint", "w11_internal_cells"];
const MIN_SAMPLES: u64 = 10_000;
const MAX_CONSTANT_US: u64 = 10_000;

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
    formula: String,
    terms: Vec<String>,
    topology: Topology,
    storage_profile: StorageProfile,
    local_baseline: LocalBaseline,
    rtt_method: RttMethod,
    fsync_method: FsyncMethod,
    families: Vec<Family>,
    evaluation: Evaluation,
    measurement: Measurement,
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
    single_host_scope: String,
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
    endpoints: Vec<String>,
    k: f64,
    n: u32,
    f: u32,
    c_us: u64,
    hop_basis: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Evaluation {
    gates: Vec<String>,
    on_miss: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Measurement {
    state: String,
    receipt: String,
    receipt_sha256: String,
}

/// Load and validate the OD-7 budget in `dir`, appending every problem found.
pub fn validate_dir(dir: &Path, problems: &mut Vec<String>) -> Result<(), Box<dyn Error>> {
    let path = dir.join(FILE);
    let bytes =
        fs::read(&path).map_err(|error| format!("cannot read {}: {error}", path.display()))?;
    let budget: LatencyBudget = serde_json::from_slice(&bytes)
        .map_err(|error| format!("invalid {}: {error}", path.display()))?;
    validate(&budget, problems);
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
    validate_methods(budget, problems);
    validate_families(&budget.families, problems);
    validate_evaluation(&budget.evaluation, problems);
    validate_measurement(budget, problems);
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
    if rtt.single_host_scope != "diagnostic_only" {
        problems.push(
            "latency budget must mark single-host RTT as diagnostic_only; loopback cannot qualify the network term"
                .into(),
        );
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
        let endpoints = family
            .endpoints
            .iter()
            .map(String::as_str)
            .collect::<BTreeSet<_>>();
        for endpoint in ENDPOINTS {
            if !endpoints.contains(endpoint) {
                problems.push(format!(
                    "latency budget family {id} is missing endpoint {endpoint}"
                ));
            }
        }
        if !family.k.is_finite() || family.k < 1.0 {
            problems.push(format!("latency budget family {id} needs a finite k >= 1"));
        }
        if family.n == 0 {
            problems.push(format!(
                "latency budget family {id} needs at least one round trip; member mode always crosses the network"
            ));
        }
        if id == "read" && family.f != 0 {
            problems.push("latency budget read family must not budget a flush".into());
        }
        if id != "read" && family.f == 0 {
            problems.push(format!(
                "latency budget family {id} mutates and must budget its flushes"
            ));
        }
        if family.c_us == 0 || family.c_us > MAX_CONSTANT_US {
            problems.push(format!(
                "latency budget family {id} constant must be within 1..={MAX_CONSTANT_US} us"
            ));
        }
        require_text(
            &format!("latency budget family {id} hop basis"),
            &family.hop_basis,
            problems,
        );
    }
    for required in FAMILIES {
        if !ids.contains(required) {
            problems.push(format!("latency budget missing required family {required}"));
        }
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
    require_text("latency budget on_miss", &evaluation.on_miss, problems);
}

fn validate_measurement(budget: &LatencyBudget, problems: &mut Vec<String>) {
    let measurement = &budget.measurement;
    match measurement.state.as_str() {
        "not_run" => {
            if !measurement.receipt.is_empty() || !measurement.receipt_sha256.is_empty() {
                problems.push("latency budget measurement not_run must not name a receipt".into());
            }
        }
        "passed" | "missed_revision_recorded" => {
            if budget.disposition != "accepted" {
                problems.push(
                    "latency budget measurement requires an accepted budget; coefficients are preregistered before evaluation"
                        .into(),
                );
            }
            require_text("latency budget receipt", &measurement.receipt, problems);
            if !is_sha256(&measurement.receipt_sha256) {
                problems.push("latency budget receipt_sha256 must be 64 lowercase hex".into());
            }
        }
        other => problems.push(format!(
            "latency budget measurement state {other} must be not_run, passed or missed_revision_recorded"
        )),
    }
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
