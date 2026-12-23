//! Local H4 diagnostics. The dispatcher is shared with the measurement fixture.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::io::{BufWriter, Write};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

use serde::Serialize;
use serde_json::{json, Value};
use tokio::time::Instant;

use super::measurement::{
    ns, paced_offset, run_phase_observed, Attempt, Completion, DispatchTrace, Mode, Phase, WakeKind,
};
use super::{fixed_owners, planned, schedule, MAX_IN_FLIGHT};

const SEED: u64 = 75007;
const NOOP_COUNT: usize = 12_288;
const GET_COUNT: usize = 1024;
const RATE: f64 = 1_745.185_762_579_507;
const RESERVE_BYTES: u64 = 64 * 1024 * 1024;
const ESTIMATED_BYTES_PER_ROW: u64 = 2048;
const METADATA_ALLOWANCE: u64 = 4 * 1024 * 1024;

#[derive(Clone, Copy)]
struct Profile {
    name: &'static str,
    mode: Mode,
    limit: usize,
    rate: Option<f64>,
}

const PROFILES: [Profile; 2] = [
    Profile {
        name: "c1",
        mode: Mode::Closed,
        limit: 1,
        rate: None,
    },
    Profile {
        name: "paced",
        mode: Mode::Paced { rate: RATE },
        limit: MAX_IN_FLIGHT,
        rate: Some(RATE),
    },
];

impl Profile {
    fn config(self, planned: usize) -> Value {
        let mode = if self.rate.is_some() {
            "paced"
        } else {
            "closed"
        };
        json!({"name": self.name, "mode": mode, "planned": planned, "limit": self.limit, "rate": self.rate})
    }
}

pub(super) fn owner_blocks() -> Vec<fixed_owners::Block> {
    PROFILES
        .iter()
        .map(|profile| fixed_owners::Block {
            name: profile.name.into(),
            phase: profile.name,
            count: GET_COUNT,
            prefix: false,
            dispatch: profile.config(GET_COUNT),
        })
        .collect()
}

pub(crate) fn output() -> PathBuf {
    assert_eq!(
        std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref(),
        Ok("1")
    );
    assert_eq!(std::env::var("HYDRACACHE_OD7_H4_LOCAL").as_deref(), Ok("1"));
    let path =
        PathBuf::from(std::env::var_os("HYDRACACHE_OD7_RUN_DIR").expect("H4 evidence directory"));
    assert!(path.is_absolute() && path.is_dir() && path.read_dir().unwrap().next().is_none());
    assert!(
        !matches!(filesystem(&path).as_str(), "tmpfs" | "ramfs"),
        "H4 evidence requires persistent storage"
    );
    path
}

fn filesystem(path: &Path) -> String {
    command_output(
        Command::new("stat")
            .args(["-f", "-c", "%T", "--"])
            .arg(path),
    )
}

fn command_output(command: &mut Command) -> String {
    let output = command.output().unwrap();
    assert!(
        output.status.success(),
        "{command:?} failed: {:?}",
        output.status
    );
    String::from_utf8(output.stdout).unwrap().trim().to_owned()
}

fn required_space(remaining: usize, working_bytes: u64) -> u64 {
    RESERVE_BYTES + METADATA_ALLOWANCE + working_bytes + remaining as u64 * ESTIMATED_BYTES_PER_ROW
}

#[test]
fn fresh_restart_budget_preserves_the_full_free_space_reserve() {
    let journals = 64 * 1024 * 1024;
    assert_eq!(required_space(0, journals), (64 + 4 + 64) * 1024 * 1024);
    assert!(required_space(2 * GET_COUNT, journals) > required_space(0, journals));
}

pub(super) fn space(path: &Path, remaining: usize, working_bytes: u64) -> u64 {
    let available = fs2::available_space(path).unwrap();
    let required = required_space(remaining, working_bytes);
    assert!(
        available >= required,
        "H4 output requires {required} bytes, available {available}"
    );
    available
}

fn save(output: &Path, name: &str, value: &impl Serialize) {
    let file = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(output.join(name))
        .unwrap();
    let mut writer = BufWriter::new(file);
    serde_json::to_writer(&mut writer, value).unwrap();
    writer.flush().unwrap();
}

fn seal(output: &Path) {
    let mut files = BTreeMap::new();
    for item in output.read_dir().unwrap() {
        let item = item.unwrap();
        assert!(item.file_type().unwrap().is_file());
        files.insert(
            item.file_name().into_string().unwrap(),
            crate::sha256_hex(&fs::read(item.path()).unwrap()),
        );
    }
    save(
        output,
        "manifest.json",
        &json!({"schema_version": 1, "files": files}),
    );
}

#[derive(Serialize)]
struct Process {
    role: &'static str,
    pid: u32,
    slot: Option<usize>,
}

fn generator() -> Process {
    Process {
        role: "generator",
        pid: std::process::id(),
        slot: None,
    }
}

type ProcResult<T> = Result<T, String>;

fn proc_read(path: impl AsRef<Path>) -> ProcResult<String> {
    fs::read_to_string(path).map_err(|error| error.kind().to_string())
}

#[derive(Serialize)]
struct Usage {
    user_ticks: u64,
    system_ticks: u64,
    start_ticks: u64,
    threads: BTreeMap<u32, ProcResult<Switches>>,
}

#[derive(Serialize)]
struct Switches {
    voluntary: u64,
    involuntary: u64,
}

fn switches(path: &Path) -> ProcResult<Switches> {
    let raw = proc_read(path)?;
    let value = |name| -> ProcResult<u64> {
        raw.lines()
            .find_map(|line| line.strip_prefix(name))
            .and_then(|field| field.trim().parse().ok())
            .ok_or_else(|| format!("missing {name}"))
    };
    Ok(Switches {
        voluntary: value("voluntary_ctxt_switches:")?,
        involuntary: value("nonvoluntary_ctxt_switches:")?,
    })
}

fn process_usage(pid: u32) -> ProcResult<Usage> {
    let base = PathBuf::from("/proc").join(pid.to_string());
    let raw = proc_read(base.join("stat"))?;
    let (_, stat) = raw.rsplit_once(") ").ok_or("missing comm field end")?;
    let fields = stat.split_whitespace().collect::<Vec<_>>();
    // Field 3 (state) starts the suffix. Leave CPU times in native ticks.
    let value = |index: usize| -> ProcResult<u64> {
        fields
            .get(index)
            .and_then(|field| field.parse().ok())
            .ok_or_else(|| format!("missing stat field {}", index + 3))
    };
    let mut threads = BTreeMap::new();
    for task in fs::read_dir(base.join("task")).map_err(|error| error.kind().to_string())? {
        let task = task.map_err(|error| error.kind().to_string())?;
        let name = task.file_name();
        let tid: u32 = name
            .to_string_lossy()
            .parse()
            .map_err(|_| "non-numeric TID")?;
        threads.insert(tid, switches(&task.path().join("status")));
    }
    Ok(Usage {
        user_ticks: value(11)?,
        system_ticks: value(12)?,
        start_ticks: value(19)?,
        threads,
    })
}

fn resource_snapshot(processes: &[Process]) -> Vec<Value> {
    processes
        .iter()
        .map(|process| {
            json!({"pid": process.pid, "role": process.role, "slot": process.slot,
            "usage": process_usage(process.pid)})
        })
        .collect()
}

fn run_metadata(
    output: &Path,
    kind: &str,
    planned: usize,
    processes: &[Process],
    members: Option<Value>,
    stamp: Option<super::ack_receipt::Stamp>,
) {
    let ticks: u64 = command_output(Command::new("getconf").arg("CLK_TCK"))
        .parse()
        .unwrap();
    let run = json!({
        "schema_version": 1, "kind": kind, "seed": SEED,
        "clock": "tokio_instant_relative_ns", "wire_observation": null,
        "cpu_clock_ticks_per_sec": ticks,
        "cpu_scope": "process snapshots outside the issuance and drain loop",
        "cpu_split_at_window_end": null,
        "context_switches": "per live TID; missing threads or changed roster are explicit",
        "processes": processes, "members": members,
        "filesystem": filesystem(output), "space_reserve_bytes": RESERVE_BYTES,
        "qualification": false, "phases": PROFILES.map(|profile| profile.config(planned)),
    });
    let run = if let Some(stamp) = stamp {
        stamp.attach(run)
    } else {
        run
    };
    save(output, "run.json", &run);
}

pub(super) fn noop_operation(mut row: Attempt, start: Instant) -> Attempt {
    // This function is called from the worker future, not the dispatcher.
    row.worker_start_ns = Some(ns(start.elapsed()));
    row.done_ns = Some(ns(start.elapsed()));
    row
}

fn complete_schedule(phase: &Phase, trace: &DispatchTrace, profile: Profile) -> bool {
    phase.first_failure_id.is_none()
        && phase.attempts.len() == phase.planned
        && trace.releases.len() == phase.planned
        && trace.reaps.len() == phase.planned
        && phase.peak_active <= profile.limit
        && phase.elapsed_ns >= trace.window_end_ns
        && phase.attempts.iter().zip(&trace.releases).enumerate().all(|(i, (row, release))| {
            let chain = row.id == i as u64 && release.id == row.id
                && row.scheduled_ns <= row.released_ns && row.released_ns <= trace.window_end_ns
                && matches!((row.permit_ns, row.worker_start_ns, row.done_ns), (Some(permit), Some(worker), Some(done))
                    if row.released_ns <= permit && permit <= worker && worker <= done && done <= phase.elapsed_ns);
            let wake = match (profile.mode, &release.wake_kind, release.wake_ns) {
                (Mode::Closed, WakeKind::Closed, None) => row.scheduled_ns <= release.decision_ns
                    && (i == 0 || phase.attempts[i - 1].done_ns == Some(row.scheduled_ns)),
                (Mode::Paced { .. }, WakeKind::Slept, Some(wake)) => release.decision_ns < row.scheduled_ns
                    && row.scheduled_ns <= wake && wake <= row.released_ns,
                (Mode::Paced { .. }, WakeKind::AlreadyDue, None) => row.scheduled_ns <= release.decision_ns,
                _ => false,
            };
            chain && wake && release.decision_ns <= row.released_ns
                && profile.rate.is_none_or(|rate| row.scheduled_ns == ns(paced_offset(rate, row.id)))
        })
}

fn save_phase(
    output: &Path,
    kind: &str,
    profile: Profile,
    phase: &Phase,
    trace: &DispatchTrace,
    [before, after]: [Vec<Value>; 2],
    passed: bool,
) {
    save(
        output,
        &format!("{}.json", profile.name),
        &json!({
            "schema_version": 1, "kind": kind, "name": profile.name, "schedule": profile.config(phase.planned),
            "phase": phase, "releases": trace.releases, "reaps": trace.reaps,
            "window_end_ns": trace.window_end_ns, "active_at_window_end": trace.active_at_window_end,
            "resources": {"before": before, "after": after}, "passed": passed,
        }),
    );
}

pub(crate) async fn noop(output: &Path) {
    let processes = [generator()];
    run_metadata(output, "noop", NOOP_COUNT, &processes, None, None);
    let mut results = Vec::new();
    for (index, profile) in PROFILES.into_iter().enumerate() {
        space(output, (PROFILES.len() - index) * NOOP_COUNT, 0);
        let mut trace = DispatchTrace::with_capacity(NOOP_COUNT);
        let before = resource_snapshot(&processes);
        let phase = run_phase_observed(
            NOOP_COUNT,
            profile.mode,
            profile.limit,
            Instant::now(),
            Completion::Noop,
            &mut trace,
            |row, start| async move { noop_operation(row, start) },
        )
        .await;
        let after = resource_snapshot(&processes);
        let mut passed = complete_schedule(&phase, &trace, profile) && phase.samples().is_none();
        if profile.rate.is_some() {
            let references: Vec<_> = [2500, 7500]
                .into_iter()
                .filter_map(|id| {
                    phase
                        .attempts
                        .get(id)
                        .map(|row| json!({"id": row.id, "scheduled_ns": row.scheduled_ns}))
                })
                .collect();
            save(output, "paced-reference.json", &references);
            passed &= phase
                .attempts
                .get(2500)
                .is_some_and(|row| row.scheduled_ns == 1_432_512_259);
        }
        save_phase(
            output,
            "noop",
            profile,
            &phase,
            &trace,
            [before, after],
            passed,
        );
        results.push(json!({"name": profile.name, "passed": passed, "attempts": phase.attempts.len(), "first_failure_id": phase.first_failure_id}));
    }
    let passed = results.iter().all(|result| result["passed"] == true);
    save(
        output,
        "verdict.json",
        &json!({"schema_version": 1, "kind": "noop", "passed": passed, "phases": results}),
    );
    seal(output);
    assert!(
        passed,
        "H4 empty operation failed; inspect the retained phase evidence"
    );
}

pub(crate) async fn owner_get(output: &Path) {
    let daemon_space = 64 * 1024 * 1024;
    space(output, PROFILES.len() * GET_COUNT, daemon_space);
    let blocks = owner_blocks();
    let mut fixed =
        fixed_owners::Admission::from_env(output, &blocks).expect("fixed owner reference");
    assert!(
        fixed.is_none() || cfg!(feature = "od7-read-trace"),
        "fixed owner GET requires actual HC/2 poll capture (od7-read-trace)"
    );
    // Keep persistent state and PKI on the same filesystem in a separate
    // temporary fixture. Only the diagnostic records go into output.
    let scratch = tempfile::Builder::new()
        .prefix("od7-h4-private-")
        .tempdir_in(output.parent().unwrap())
        .unwrap();
    let cluster = crate::MemberCluster::start_fixture(
        "od7-h4-get",
        &crate::pki(),
        crate::MemberOptions {
            artifact_root: Some(scratch.path().join("cluster")),
            minimum_owned_partitions: 8,
            fixed_owners: fixed.as_ref().map(fixed_owners::Admission::roster),
            quickack_policy: fixed.as_ref().map(|admission| admission.variant().policy()),
            ..Default::default()
        },
    )
    .await;
    assert!(cluster
        .spec
        .addresses
        .iter()
        .all(|address| address.ip().is_loopback()));
    assert_eq!(
        cluster
            .spec
            .addresses
            .iter()
            .copied()
            .collect::<BTreeSet<_>>()
            .len(),
        cluster.spec.addresses.len()
    );
    let mut processes = vec![generator()];
    let members: Vec<_> = (0..3)
        .map(|slot| {
            let pid = cluster.daemons[slot].0.id();
            processes.push(Process {
                role: "member",
                pid,
                slot: Some(slot),
            });
            json!({"slot": slot, "pid": pid, "node_id": cluster.spec.names[slot],
            "listeners": {"cluster_slot": slot, "admin_slot": 6 + slot, "hc2_slot": 9 + slot},
            "loopback_verified": true, "listeners_distinct_verified": true})
        })
        .collect();
    run_metadata(
        output,
        "owner_get",
        GET_COUNT,
        &processes,
        Some(json!(members)),
        fixed.as_ref().map(fixed_owners::Admission::stamp),
    );
    let http = reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap();
    let observe = || schedule::observe(&http, &cluster.spec.addresses[6..9], &cluster.spec.names);
    let mut results = Vec::new();
    let result = async {
        let placement = if let Some(admission) = &mut fixed {
            let initial = admission.check("initial", &cluster, &[]).await?;
            // Check every profile before even the first preload can issue a PUT.
            let plans = blocks
                .iter()
                .map(|block| block.build(&initial))
                .collect::<Result<Vec<_>, _>>()?;
            let checked = blocks.iter().zip(&plans).collect::<Vec<_>>();
            tokio::time::sleep(Duration::from_millis(500)).await;
            admission.check("stable", &cluster, &checked).await?
        } else {
            observe().await?
        };
        let expected = crate::sha256_hex(&planned::payload(SEED, 128, 0));
        for (index, profile) in PROFILES.into_iter().enumerate() {
            space(output, (PROFILES.len() - index) * GET_COUNT, 0);
            let plan = schedule::CellPlan::build(
                &placement,
                ("read", "owner", 128),
                profile.name,
                SEED,
                GET_COUNT,
            )?;
            assert_eq!(
                plan.slots
                    .iter()
                    .map(|slot| slot.partitions[0])
                    .collect::<BTreeSet<_>>()
                    .len(),
                271
            );
            assert!(plan
                .slots
                .iter()
                .all(|slot| slot.operation == schedule::Operation::Get
                    && slot.owner == slot.endpoint
                    && slot.partitions.len() == 1));
            let plan_sha256 = plan.digest();
            save(output, &format!("{}-plan.json", profile.name), &plan);
            let fixed_plan = [(&blocks[index], &plan)];
            if let Some(admission) = &mut fixed {
                admission
                    .check(
                        &format!("{}-before-preload", profile.name),
                        &cluster,
                        &fixed_plan,
                    )
                    .await?;
            }
            let preload = planned::preload(&plan, &cluster.clients).await;
            let name = format!("{}-preload.json", profile.name);
            let preload = match preload {
                Ok(count) => count,
                Err((partition, issue)) => {
                    save(
                        output,
                        &name,
                        &json!({"error_partition": partition, "issue": issue,
                        "plan_sha256": plan_sha256, "outside_window": true}),
                    );
                    return Err(format!("preload failed in partition {partition}"));
                }
            };
            save(
                output,
                &name,
                &json!({"operations": preload, "outside_window": true, "plan_sha256": plan_sha256}),
            );
            assert_eq!(preload, 271);
            let before = if let Some(admission) = &mut fixed {
                admission
                    .check(
                        &format!("{}-before-issue", profile.name),
                        &cluster,
                        &fixed_plan,
                    )
                    .await
            } else {
                observe().await
            };
            let write_counts = mutation_counts(&http, &cluster).await;
            save(
                output,
                &format!("{}-admission.json", profile.name),
                &json!({
                    "placement": before, "write_counters": write_counts, "plan_sha256": plan_sha256,
                    "preload_operations": preload, "expected_value_sha256": expected,
                }),
            );
            if before.as_ref().ok() != Some(&placement) {
                return Err("placement or authority changed before GET phase".into());
            }
            let mut trace = DispatchTrace::with_capacity(GET_COUNT);
            let ack = fixed.as_ref().map(|admission| {
                super::ack_receipt::Window::start(&cluster.adapters, admission.stamp())
            });
            let resources_before = resource_snapshot(&processes);
            #[cfg(feature = "od7-read-trace")]
            let (phase, capture) = if fixed.is_some() {
                let (phase, capture) = fixed_owners::execute_h4(
                    &plan,
                    &cluster.clients,
                    profile.mode,
                    profile.limit,
                    &mut trace,
                )
                .await;
                (phase, Some(capture))
            } else {
                (
                    planned::execute_observed(
                        &plan,
                        &cluster.clients,
                        profile.mode,
                        profile.limit,
                        &mut trace,
                    )
                    .await,
                    None,
                )
            };
            #[cfg(not(feature = "od7-read-trace"))]
            let (phase, polls) = (
                planned::execute_observed(
                    &plan,
                    &cluster.clients,
                    profile.mode,
                    profile.limit,
                    &mut trace,
                )
                .await,
                Ok::<(), String>(()),
            );
            let resources_after = resource_snapshot(&processes);
            let ack = ack.map_or(Ok(()), |window| {
                window.finish(
                    &output.join(format!("quickack-{}.json", profile.name)),
                    profile.name,
                    &plan,
                    GET_COUNT,
                )
            });
            #[cfg(feature = "od7-read-trace")]
            let polls = capture.as_ref().map_or(Ok(()), |capture| {
                fixed_owners::save_successors(
                    &output.join(format!("owners-{}-poll-successors.json", profile.name)),
                    &plan,
                    &phase,
                    capture,
                )
            });
            let read_complete = complete_schedule(&phase, &trace, profile)
                && phase.samples().is_some()
                && phase.attempts.iter().zip(&plan.slots).all(|(row, slot)| {
                    row.owner_slot == Some(slot.owner)
                        && row.endpoint_slot == Some(slot.endpoint)
                        && row.observed_value_sha256.as_deref() == Some(expected.as_str())
                        && row.mutation_method.is_none()
                        && row.mutation_key_sha256.is_none()
                        && row.restore.is_none()
                        && row.batch_items.is_none()
                        && row.key_return_ns.is_none()
                });
            save_phase(
                output,
                "owner_get",
                profile,
                &phase,
                &trace,
                [resources_before, resources_after],
                read_complete,
            );
            let write_after = mutation_counts(&http, &cluster).await;
            let after = if let Some(admission) = &mut fixed {
                admission
                    .check(&format!("{}-after", profile.name), &cluster, &fixed_plan)
                    .await
            } else {
                observe().await
            };
            let stable = before
                .as_ref()
                .ok()
                .zip(after.as_ref().ok())
                .is_some_and(|(before, after)| before == after);
            let no_writes = write_counts
                .as_ref()
                .ok()
                .zip(write_after.as_ref().ok())
                .is_some_and(|(before, after)| before == after);
            save(
                output,
                &format!("{}-placement-after.json", profile.name),
                &json!({
                    "placement": after, "write_counters": write_after, "placement_stable": stable,
                    "write_counters_unchanged": no_writes, "plan_sha256": plan_sha256,
                }),
            );
            let passed = read_complete && stable && no_writes && polls.is_ok() && ack.is_ok();
            results.push(
                json!({"name": profile.name, "passed": passed, "attempts": phase.attempts.len(),
                "first_failure_id": phase.first_failure_id, "placement_stable": stable,
                "write_counters_unchanged": no_writes, "plan_sha256": plan_sha256,
                "poll_error": polls.as_ref().err(), "quickack_error": ack.as_ref().err()}),
            );
            if !passed {
                // Incomplete stream stages and Value counts may be consequences
                // of a failed RPC. Preserve them without hiding the first failure.
                if phase.first_failure_id.is_some() {
                    return Err(format!(
                        "owner GET {} failed: {}",
                        profile.name,
                        phase.error()
                    ));
                }
                polls?;
                ack?;
                if fixed.is_some() {
                    after?;
                }
                return Err(format!(
                    "owner GET {} failed: {}",
                    profile.name,
                    phase.error()
                ));
            }
        }
        if let Some(admission) = &mut fixed {
            let plans = blocks
                .iter()
                .map(|block| block.build(&placement))
                .collect::<Result<Vec<_>, _>>()?;
            let checked = blocks.iter().zip(&plans).collect::<Vec<_>>();
            admission.check("final", &cluster, &checked).await?;
        }
        Ok::<(), String>(())
    }
    .await;
    let verdict = json!({"schema_version": 1, "kind": "owner_get", "passed": result.is_ok(),
        "sdk_request_stages_observed": fixed.is_some() && !results.is_empty(),
        "phases": results, "error": result.as_ref().err()});
    let verdict = if let Some(admission) = &fixed {
        admission.stamp().attach(verdict)
    } else {
        verdict
    };
    save(output, "verdict.json", &verdict);
    seal(output);
    result.unwrap();
}

#[derive(Eq, PartialEq, Serialize)]
pub(super) struct MutationCounter {
    ack_count: u64,
    ack_failed: u64,
}

pub(super) async fn mutation_counts(
    http: &reqwest::Client,
    cluster: &crate::MemberCluster,
) -> Result<Vec<MutationCounter>, String> {
    let mut counters = Vec::with_capacity(3);
    for &address in &cluster.spec.addresses[6..9] {
        let response = http
            .get(format!("http://{address}{}", crate::ADMIN_METRICS_PATH))
            .send()
            .await
            .and_then(reqwest::Response::error_for_status)
            .map_err(|_| "write counter request failed")?;
        let metrics = response
            .text()
            .await
            .map_err(|_| "write counter response failed")?;
        let metric = |name| -> Result<u64, String> {
            metrics
                .lines()
                .find_map(|line| {
                    let (metric, value) = line.split_once(' ')?;
                    (metric == name).then_some(value)
                })
                .and_then(|value| value.parse().ok())
                .ok_or_else(|| format!("missing write counter {name}"))
        };
        counters.push(MutationCounter {
            ack_count: metric("hydracache_imap_replica_ack_seconds_count")?,
            ack_failed: metric("hydracache_imap_replica_ack_failed_total")?,
        });
    }
    Ok(counters)
}
