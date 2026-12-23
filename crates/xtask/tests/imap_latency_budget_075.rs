use serde_json::{json, Value};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::Command;
use tempfile::TempDir;
use xtask::imap_latency_budget_075::{closure_admits, evaluate, Report, FILE};

const FAMILIES: [&str; 4] = ["read", "write", "conditional", "bulk_group"];
const ENDPOINTS: [&str; 2] = ["owner", "non_owner"];
const LOAD_POINTS: [&str; 3] = ["inflight_1", "util_50", "util_80"];
const PAYLOADS: [u64; 2] = [128, 4096];

fn root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(Path::parent)
        .unwrap()
        .to_path_buf()
}

fn contract_fixture(mutate: impl FnOnce(&mut Value)) -> TempDir {
    let temp = tempfile::tempdir().unwrap();
    let source = root().join("docs/testing/imap/0.75").join(FILE);
    let mut value: Value = serde_json::from_slice(&fs::read(source).unwrap()).unwrap();
    mutate(&mut value);
    fs::write(
        temp.path().join(FILE),
        serde_json::to_vec_pretty(&value).unwrap(),
    )
    .unwrap();
    temp
}

fn run(emulated_rtt_us: Option<u64>, member_p99_us: f64) -> Value {
    let mut cells = Vec::new();
    for family in FAMILIES {
        for endpoint in ENDPOINTS {
            for load_point in LOAD_POINTS {
                for payload in PAYLOADS {
                    cells.push(json!({
                        "family": family,
                        "endpoint": endpoint,
                        "load_point": load_point,
                        "payload_bytes": payload,
                        "samples": 10_000,
                        "member_p99_us": member_p99_us,
                    }));
                }
            }
        }
    }
    json!({
        "emulated_rtt_us": emulated_rtt_us,
        "rtt": {
            "p99_us": 100.0,
            "samples": 10_000,
            "under_load_p99_us": 150.0,
            "under_load_samples": 10_000,
            "conditions": ["idle", "under_load"],
        },
        "fsync": {"p99_us": 200.0, "samples": 10_000, "payload_bytes": 4096},
        "local_p99_us": 3.0,
        "cells": cells,
    })
}

/// A single-host report whose cells all measure `member_p99_us`.
///
/// With RTT p99 100 us, fsync p99 200 us and local p99 3 us, the smallest
/// budget is read through the owner: 3 + 2 * 100 + 0 + 300 = 503 us.
fn report(member_p99_us: f64) -> Value {
    json!({
        "release": "0.75",
        "report_version": 1,
        "host_layout": "single_host",
        "source_commit": "0123456789abcdef",
        "local_baseline_source": "d1/receipt.json",
        "storage": {"journal": "persistent", "tmpfs": false},
        "runs": [
            run(Some(200), member_p99_us),
            run(Some(500), member_p99_us),
            run(Some(1000), member_p99_us),
        ],
    })
}

fn parse(value: Value) -> Report {
    serde_json::from_value(value).unwrap()
}

fn cell_mut<'a>(
    report: &'a mut Value,
    run: usize,
    family: &str,
    endpoint: &str,
    load_point: &str,
    payload: u64,
) -> &'a mut Value {
    report["runs"][run]["cells"]
        .as_array_mut()
        .unwrap()
        .iter_mut()
        .find(|cell| {
            cell["family"] == family
                && cell["endpoint"] == endpoint
                && cell["load_point"] == load_point
                && cell["payload_bytes"] == payload
        })
        .unwrap()
}

fn evaluate_repo(report: Value) -> Result<xtask::imap_latency_budget_075::Verdict, String> {
    let dir = contract_fixture(|_| {});
    evaluate(dir.path(), &parse(report)).map_err(|error| error.to_string())
}

#[test]
fn every_cell_within_budget_passes_with_the_formula_budget() {
    let verdict = evaluate_repo(report(400.0)).unwrap();
    assert_eq!(verdict.outcome, "passed");
    assert_eq!(verdict.cells.len(), 3 * 48);
    let read_owner = verdict
        .cells
        .iter()
        .find(|cell| cell.family == "read" && cell.endpoint == "owner")
        .unwrap();
    assert_eq!(read_owner.budget_us, 503.0);
    let write_non_owner = verdict
        .cells
        .iter()
        .find(|cell| cell.family == "write" && cell.endpoint == "non_owner")
        .unwrap();
    // 3 + 4 * 100 + 4 * 200 + 500
    assert_eq!(write_non_owner.budget_us, 1703.0);
    assert!(!verdict.write_group_commit_remedy_admitted);
    assert!(verdict.claims_withheld.is_empty());
}

#[test]
fn one_missed_cell_misses_the_budget_without_a_remedy() {
    let mut value = report(400.0);
    cell_mut(&mut value, 1, "read", "owner", "inflight_1", 128)["member_p99_us"] = json!(504.0);
    let verdict = evaluate_repo(value).unwrap();
    assert_eq!(verdict.outcome, "missed");
    assert_eq!(verdict.cells.iter().filter(|cell| !cell.passed).count(), 1);
    assert!(!verdict.write_group_commit_remedy_admitted);
}

#[test]
fn write_miss_under_load_with_raft_wait_admits_group_commit() {
    let mut value = report(400.0);
    let cell = cell_mut(&mut value, 0, "write", "owner", "util_80", 4096);
    cell["member_p99_us"] = json!(2000.0);
    cell["raft_wait_p99_us"] = json!(1000.0);
    let verdict = evaluate_repo(value).unwrap();
    assert_eq!(verdict.outcome, "missed");
    assert!(verdict.write_group_commit_remedy_admitted);
}

#[test]
fn group_commit_is_not_admitted_without_attribution_or_at_inflight_1() {
    let mut without_wait = report(400.0);
    cell_mut(&mut without_wait, 0, "write", "owner", "util_50", 128)["member_p99_us"] =
        json!(2000.0);
    assert!(
        !evaluate_repo(without_wait)
            .unwrap()
            .write_group_commit_remedy_admitted
    );

    let mut small_wait = report(400.0);
    let cell = cell_mut(&mut small_wait, 0, "write", "owner", "util_50", 128);
    cell["member_p99_us"] = json!(2000.0);
    cell["raft_wait_p99_us"] = json!(999.0);
    assert!(
        !evaluate_repo(small_wait)
            .unwrap()
            .write_group_commit_remedy_admitted
    );

    let mut unloaded = report(400.0);
    let cell = cell_mut(&mut unloaded, 0, "write", "owner", "inflight_1", 128);
    cell["member_p99_us"] = json!(2000.0);
    cell["raft_wait_p99_us"] = json!(2000.0);
    assert!(
        !evaluate_repo(unloaded)
            .unwrap()
            .write_group_commit_remedy_admitted
    );
}

#[test]
fn a_cell_over_its_reference_ceiling_withholds_the_claim_but_can_pass() {
    let mut value = report(400.0);
    for run in 0..3 {
        value["runs"][run]["rtt"]["p99_us"] = json!(1000.0);
    }
    cell_mut(&mut value, 2, "read", "non_owner", "util_50", 4096)["member_p99_us"] = json!(2500.0);
    let verdict = evaluate_repo(value).unwrap();
    assert_eq!(verdict.outcome, "passed");
    assert_eq!(verdict.claims_withheld, vec!["read".to_string()]);
}

#[test]
fn incomplete_or_dishonest_reports_are_rejected() {
    let mut missing = report(400.0);
    missing["runs"][0]["cells"].as_array_mut().unwrap().pop();
    assert!(evaluate_repo(missing)
        .unwrap_err()
        .contains("is missing cell"));

    let mut tmpfs = report(400.0);
    tmpfs["storage"]["tmpfs"] = json!(true);
    assert!(evaluate_repo(tmpfs).unwrap_err().contains("no tmpfs"));

    let mut two_runs = report(400.0);
    two_runs["runs"].as_array_mut().unwrap().pop();
    assert!(evaluate_repo(two_runs)
        .unwrap_err()
        .contains("one run per emulated RTT"));

    let mut no_load_rtt = report(400.0);
    no_load_rtt["runs"][1]["rtt"]["under_load_samples"] = json!(5);
    assert!(evaluate_repo(no_load_rtt)
        .unwrap_err()
        .contains("under-load RTT p99"));

    let mut no_baseline = report(400.0);
    no_baseline["local_baseline_source"] = json!(" ");
    assert!(evaluate_repo(no_baseline)
        .unwrap_err()
        .contains("local_baseline_source must not be empty"));

    let mut unverified = report(400.0);
    unverified["storage"]["journal"] = json!("unverified");
    assert!(evaluate_repo(unverified)
        .unwrap_err()
        .contains("persistent journal"));

    let mut few_samples = report(400.0);
    cell_mut(&mut few_samples, 0, "read", "owner", "inflight_1", 128)["samples"] = json!(10);
    assert!(evaluate_repo(few_samples)
        .unwrap_err()
        .contains("at least 10000 samples"));

    let mut emulated_multi = report(400.0);
    emulated_multi["host_layout"] = json!("multi_host");
    assert!(evaluate_repo(emulated_multi)
        .unwrap_err()
        .contains("exactly one run without emulated RTT"));
}

#[test]
fn a_multi_host_report_needs_one_unemulated_run() {
    let value = json!({
        "release": "0.75",
        "report_version": 1,
        "host_layout": "multi_host",
        "source_commit": "0123456789abcdef",
        "local_baseline_source": "d1/receipt.json",
        "storage": {"journal": "persistent", "tmpfs": false},
        "runs": [run(None, 400.0)],
    });
    assert_eq!(evaluate_repo(value).unwrap().outcome, "passed");
}

#[test]
fn a_report_cannot_be_evaluated_against_a_proposed_budget() {
    let dir = contract_fixture(|value| {
        value["disposition"] = json!("proposed");
        value["accepted_by"] = json!("");
        value["accepted_on"] = json!("");
    });
    let error = evaluate(dir.path(), &parse(report(400.0)))
        .unwrap_err()
        .to_string();
    assert!(error.contains("must be accepted before a report is evaluated"));
}

#[test]
fn closure_admits_gates_in_stages() {
    let open = contract_fixture(|_| {});
    assert!(!closure_admits(open.path(), "skeleton_checkpoint").unwrap());
    assert!(!closure_admits(open.path(), "w11_internal_cells").unwrap());

    let passed = json!({"state": "passed", "receipt": "r.json", "receipt_sha256": "b".repeat(64)});
    let single = contract_fixture(|value| {
        value["closure"] = json!("accepted_single_host");
        value["measurements"]["single_host"] = passed.clone();
    });
    assert!(closure_admits(single.path(), "skeleton_checkpoint").unwrap());
    assert!(!closure_admits(single.path(), "release").unwrap());

    let multi = contract_fixture(|value| {
        value["closure"] = json!("accepted_multi_host");
        value["measurements"]["single_host"] = passed.clone();
        value["measurements"]["multi_host"] = passed.clone();
    });
    assert!(closure_admits(multi.path(), "w11_internal_cells").unwrap());
    assert!(closure_admits(multi.path(), "release").unwrap());
    assert!(closure_admits(multi.path(), "unknown").is_err());
}

#[test]
fn command_exit_status_follows_the_verdict() {
    let temp = tempfile::tempdir().unwrap();
    let passed = temp.path().join("passed.json");
    fs::write(&passed, serde_json::to_vec(&report(400.0)).unwrap()).unwrap();
    let output = temp.path().join("verdict.json");
    let rejected = Command::new(env!("CARGO_BIN_EXE_xtask"))
        .current_dir(root())
        .args([
            "imap-latency-budget-evaluate",
            "--release",
            "0.75",
            "--report",
        ])
        .arg(&passed)
        .arg("--output")
        .arg(&output)
        .output()
        .unwrap();
    assert!(!rejected.status.success());
    assert!(String::from_utf8_lossy(&rejected.stderr).contains("historical evidence only"));
    assert!(!output.exists());
    let status = Command::new(env!("CARGO_BIN_EXE_xtask"))
        .current_dir(root())
        .args([
            "imap-latency-budget-evaluate",
            "--release",
            "0.75",
            "--historical",
            "--report",
        ])
        .arg(&passed)
        .arg("--output")
        .arg(&output)
        .status()
        .unwrap();
    assert!(status.success());
    let verdict: Value = serde_json::from_slice(&fs::read(&output).unwrap()).unwrap();
    assert_eq!(verdict["outcome"], "passed");

    let missed = temp.path().join("missed.json");
    fs::write(&missed, serde_json::to_vec(&report(5000.0)).unwrap()).unwrap();
    let status = Command::new(env!("CARGO_BIN_EXE_xtask"))
        .current_dir(root())
        .args([
            "imap-latency-budget-evaluate",
            "--release",
            "0.75",
            "--historical",
            "--report",
        ])
        .arg(&missed)
        .status()
        .unwrap();
    assert!(!status.success());
}
