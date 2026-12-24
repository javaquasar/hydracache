//! OD-7 member-mode latency measurement against three real member daemons.
//!
//! The scenario in `hc2_daemon_process.rs` builds the cluster and the key pools,
//! then calls [`measure`]. Every cell issues real HC/2 requests and records each
//! request's latency. A client error during measurement fails the run: retries
//! would hide latency. Closed and paced cells end the latency sample on the
//! primary reply. The settlement clock also includes restoration and key return.

use std::collections::VecDeque;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use bytes::Bytes;
use hydracache_client_hc2::{BatchOperation, ClientError, Hc2Client, MutationResult};
use serde::Serialize;
use tokio::sync::Mutex;
use tokio::time::Instant;

#[path = "imap_od7_owner_queue.rs"]
pub(super) mod owner_queue_aa;

#[path = "imap_od7_measurement.rs"]
mod measurement;
use measurement::{ns, run_phase, Attempt, Issue, Mode, Phase, Rpc};

#[cfg(target_os = "linux")]
#[path = "imap_od7_ack_receipt.rs"]
mod ack_receipt;

#[cfg(target_os = "linux")]
#[path = "imap_od7_h4.rs"]
pub(super) mod h4;

#[cfg(target_os = "linux")]
#[path = "imap_od7_fixed_owners.rs"]
pub(super) mod fixed_owners;

#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
#[path = "imap_od7_ax42.rs"]
pub(super) mod h4_ax42;

#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
#[path = "imap_od7_ax42_timer.rs"]
mod ax42_timer;

#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
#[path = "imap_od7_i5.rs"]
pub(super) mod i5;

#[cfg(all(
    target_os = "linux",
    feature = "od7-r9",
    not(feature = "od7-read-trace")
))]
#[path = "imap_od7_p1.rs"]
pub(super) mod p1;

#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
#[path = "imap_od7_idle_guard.rs"]
mod idle_guard;

#[path = "imap_od7_background.rs"]
mod background;
#[path = "imap_od7_evidence.rs"]
mod evidence;
#[path = "imap_od7_planned.rs"]
mod planned;
#[cfg(test)]
#[path = "imap_od7_rtt.rs"]
mod rtt_contract;
#[path = "imap_od7_saturation.rs"]
mod saturation_evidence;
#[path = "imap_od7_schedule.rs"]
mod schedule;

pub const FAMILIES: [&str; 4] = ["read", "write", "conditional", "bulk_group"];
pub const ENDPOINTS: [&str; 2] = ["owner", "non_owner"];
pub const PAYLOADS: [usize; 2] = [128, 4096];
/// Closed-loop concurrency levels tried when searching for saturation.
const SATURATION_LEVELS: [usize; 6] = [1, 2, 4, 8, 16, 32];
/// A level must raise throughput by at least this factor to count as progress.
const SATURATION_GAIN: f64 = 1.05;
const MAX_IN_FLIGHT: usize = 1024;
const CAPABILITIES_PATH: &str = "/cluster/management/capabilities";

/// Environment of one OD-7 run, read from `HYDRACACHE_OD7_*` variables.
pub struct Od7Env {
    pub run_dir: PathBuf,
    pub emulated_rtt_us: Option<u64>,
    pub netem_hook: Option<PathBuf>,
    pub samples: usize,
    pub seed: u64,
}

impl Od7Env {
    pub fn from_env() -> Option<Self> {
        let run_dir = PathBuf::from(std::env::var_os("HYDRACACHE_OD7_RUN_DIR")?);
        let emulated_rtt_us = std::env::var("HYDRACACHE_OD7_EMULATED_RTT_US")
            .ok()
            .map(|value| value.parse().expect("HYDRACACHE_OD7_EMULATED_RTT_US"));
        let netem_hook = std::env::var_os("HYDRACACHE_OD7_NETEM_HOOK").map(PathBuf::from);
        assert!(
            emulated_rtt_us.is_none() || netem_hook.is_some(),
            "an emulated RTT needs HYDRACACHE_OD7_NETEM_HOOK"
        );
        let samples = std::env::var("HYDRACACHE_OD7_SAMPLES")
            .map(|value| value.parse().expect("HYDRACACHE_OD7_SAMPLES"))
            .unwrap_or(10_000);
        assert!(samples > 0, "HYDRACACHE_OD7_SAMPLES must be positive");
        let seed = std::env::var("HYDRACACHE_OD7_SEED")
            .map(|value| value.parse().expect("HYDRACACHE_OD7_SEED"))
            .unwrap_or(75_007);
        Some(Self {
            run_dir,
            emulated_rtt_us,
            netem_hook,
            samples,
            seed,
        })
    }
}

/// Keys whose partitions are owned by one member.
pub struct OwnedKeys {
    /// Keys spread over this member's partitions, for point operations.
    pub point: Vec<Bytes>,
    /// Bulk groups: each is 16 keys, two in each of 8 distinct owned partitions.
    pub bulk: Vec<Vec<Bytes>>,
}

/// Cluster inputs for [`measure`]. Index `i` of every vector is member `i`.
pub struct Od7Cluster<'a> {
    pub clients: &'a [Hc2Client],
    pub cluster_addresses: &'a [SocketAddr],
    pub ca_pem: &'a [u8],
    pub node_key_id: &'a str,
    pub node_token: &'a str,
    pub keys: &'a [OwnedKeys],
}

#[derive(Debug, Serialize)]
pub struct RunRecord {
    pub run_version: u32,
    pub fixture_profile: &'static str,
    pub emulated_rtt_us: Option<u64>,
    pub rtt: Option<RttRecord>,
    pub cells: Vec<CellRecord>,
    /// The first failed load point; the run stops there.
    pub failure: Option<FailureRecord>,
}

/// Where a run stopped after a failed request or an unsustainable load point.
#[derive(Debug, Serialize)]
pub struct FailureRecord {
    pub family: &'static str,
    pub endpoint: &'static str,
    pub payload_bytes: u64,
    pub phase: String,
    pub saturation_ops_per_sec: Option<f64>,
    pub saturation_concurrency: Option<usize>,
    pub error: String,
}

#[derive(Debug, Serialize)]
pub struct RttRecord {
    pub transport: &'static str,
    pub member_rtt_qualified: bool,
    pub p99_us: f64,
    pub p50_us: f64,
    pub samples: u64,
    pub under_load_p99_us: f64,
    pub under_load_samples: u64,
    pub conditions: Vec<&'static str>,
}

#[derive(Debug, Serialize)]
pub struct CellRecord {
    pub family: &'static str,
    pub endpoint: &'static str,
    pub load_point: &'static str,
    pub payload_bytes: u64,
    pub samples: u64,
    pub member_p99_us: f64,
    pub saturation_ops_per_sec: f64,
    pub saturation_concurrency: usize,
    pub offered_ops_per_sec: Option<f64>,
}

/// Check the existing capabilities route and RTT hook for diagnostics.
pub async fn rtt_preflight(env: &Od7Env, cluster: &Od7Cluster<'_>) -> Vec<u64> {
    let http = cluster_http(cluster.ca_pem);
    let probe = RttProbe {
        http: &http,
        addresses: cluster.cluster_addresses,
        key_id: cluster.node_key_id,
        token: cluster.node_token,
    };
    probe.warm_up().await;
    let latencies = probe.sample(env.samples).await;
    let p50 = nearest_rank_us(&latencies, 50);
    let result = serde_json::json!({
        "transport": "fixture_to_member_capabilities",
        "request_body_bytes": 0,
        "member_rtt_qualified": false,
        "emulated_rtt_us": env.emulated_rtt_us,
        "samples": env.samples,
        "p50_us": p50,
        "p99_us": nearest_rank_us(&latencies, 99),
        "passes_runner_floor": env.emulated_rtt_us.is_none_or(|rtt| p50 >= rtt as f64 * 0.9),
    });
    std::fs::write(
        env.run_dir.join("rtt-preflight.json"),
        serde_json::to_vec_pretty(&result).unwrap(),
    )
    .unwrap();
    println!("{result}");
    assert_eq!(result["passes_runner_floor"], true);
    latencies
}

/// Measure the first family/endpoint/payload group using the normal runner's
/// load generator. A failed required cell can block a full campaign early.
pub async fn first_read_preflight(
    env: &Od7Env,
    cluster: &Od7Cluster<'_>,
    members: &crate::MemberCluster,
) {
    evidence::write_identity(&env.run_dir);
    let idle = rtt_preflight(env, cluster).await;
    let mut cells = Vec::new();
    measure_group(
        env,
        cluster,
        members,
        &idle,
        &mut cells,
        (FAMILIES[0], ENDPOINTS[0], PAYLOADS[0]),
    )
    .await;
    let read = serde_json::json!({
        "fixture_profile": "fixture_v2",
        "emulated_rtt_us": env.emulated_rtt_us,
        "idle_rtt_p99_us": nearest_rank_us(&idle, 99),
        "cells": cells,
    });
    std::fs::write(
        env.run_dir.join("first-read-preflight.json"),
        serde_json::to_vec_pretty(&read).unwrap(),
    )
    .unwrap();
    println!("{read}");
}

/// Measure RTT and every cell, then write `run.json` into the run directory.
pub async fn measure(
    env: &Od7Env,
    cluster: Od7Cluster<'_>,
    members: &crate::MemberCluster,
) -> RunRecord {
    evidence::write_identity(&env.run_dir);
    let http = cluster_http(cluster.ca_pem);
    let probe = RttProbe {
        http: &http,
        addresses: cluster.cluster_addresses,
        key_id: cluster.node_key_id,
        token: cluster.node_token,
    };
    probe.warm_up().await;
    let idle_samples = probe.diagnostic_sample(env.samples).await.unwrap();
    save_sidecar(env.run_dir.join("h34-idle.json"), &idle_samples);
    let idle: Vec<_> = idle_samples
        .into_iter()
        .map(|sample| sample.elapsed_ns)
        .collect();
    if let Some(emulated) = env.emulated_rtt_us {
        let p50 = nearest_rank_us(&idle, 50);
        assert!(
            p50 >= emulated as f64 * 0.9,
            "emulated RTT {emulated} us was not applied: idle RTT p50 is {p50:.1} us"
        );
    }

    let mut cells = Vec::new();
    let mut write_owner_small_saturation = None;
    for family in FAMILIES {
        for endpoint in ENDPOINTS {
            for payload in PAYLOADS {
                let saturation = measure_group(
                    env,
                    &cluster,
                    members,
                    &idle,
                    &mut cells,
                    (family, endpoint, payload),
                )
                .await;
                if family == "write" && endpoint == "owner" && payload == PAYLOADS[0] {
                    write_owner_small_saturation = Some(saturation);
                }
            }
        }
    }

    // RTT under load: the probe runs while owner writes are paced at util_50.
    let saturation = write_owner_small_saturation.expect("write owner cell was measured");
    // This diagnostic window uses the legacy endpoint RTT control. Member RTT
    // qualification is separately blocked until the 64-byte RPC is agreed.
    let rate = saturation.ops_per_sec * 0.5;
    let window = background::Window {
        warmup_ns: 2_000_000_000,
        duration_ns: 30_000_000_000,
        minimum_warmup: 4,
        minimum_completed: 20,
        rate_tolerance: 0.10,
        max_growth: 4,
    };
    let under_load = observe_background(
        members,
        &probe,
        &env.run_dir,
        env.seed,
        env.samples,
        rate,
        window,
    )
    .await
    .unwrap_or_else(|error| {
        stop_run(
            env,
            &idle,
            &cells,
            FailureRecord {
                family: "write",
                endpoint: "owner",
                payload_bytes: PAYLOADS[0] as u64,
                phase: "rtt_background".into(),
                saturation_ops_per_sec: Some(saturation.ops_per_sec),
                saturation_concurrency: Some(saturation.concurrency),
                error,
            },
        )
    });

    let record = RunRecord {
        run_version: 1,
        fixture_profile: "fixture_v2",
        emulated_rtt_us: env.emulated_rtt_us,
        failure: None,
        rtt: Some(RttRecord {
            transport: "fixture_to_member_capabilities",
            member_rtt_qualified: false,
            p99_us: nearest_rank_us(&idle, 99),
            p50_us: nearest_rank_us(&idle, 50),
            samples: idle.len() as u64,
            under_load_p99_us: nearest_rank_us(&under_load, 99),
            under_load_samples: under_load.len() as u64,
            conditions: vec!["idle", "under_load"],
        }),
        cells,
    };
    std::fs::write(
        env.run_dir.join("run.json"),
        serde_json::to_vec_pretty(&record).unwrap(),
    )
    .unwrap();
    record
}

async fn measure_group(
    env: &Od7Env,
    cluster: &Od7Cluster<'_>,
    members: &crate::MemberCluster,
    idle: &[u64],
    cells: &mut Vec<CellRecord>,
    (family, endpoint, payload): (&'static str, &'static str, usize),
) -> Saturation {
    let failure = |phase: &str, saturation: Option<Saturation>, error: String| FailureRecord {
        family,
        endpoint,
        payload_bytes: payload as u64,
        phase: phase.to_owned(),
        saturation_ops_per_sec: saturation.map(|s| s.ops_per_sec),
        saturation_concurrency: saturation.map(|s| s.concurrency),
        error,
    };
    let http = reqwest::Client::builder()
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap();
    let placement = schedule::observe(&http, &members.spec.addresses[6..9], &members.spec.names)
        .await
        .unwrap_or_else(|error| stop_run(env, idle, cells, failure("placement", None, error)));
    let context = PlannedGroup {
        env,
        cluster,
        members,
        http,
        placement,
        cell: (family, endpoint, payload),
    };
    let mut best: Option<Saturation> = None;
    let search_started = Instant::now();
    for concurrency in SATURATION_LEVELS {
        let label = format!("saturation-{concurrency}");
        let started_ns = ns(search_started.elapsed());
        let phase = context
            .run(
                &label,
                env.samples.max(concurrency * 8),
                Mode::Closed,
                concurrency,
            )
            .await
            .unwrap_or_else(|error| stop_run(env, idle, cells, failure(&label, best, error)));
        let evidence = saturation_evidence::level(
            concurrency,
            started_ns,
            ns(search_started.elapsed()),
            &phase,
            &mut best,
        );
        save_sidecar(
            env.run_dir
                .join(format!("h33-{family}-{endpoint}-{payload}-{label}.json")),
            &evidence,
        );
        use saturation_evidence::Decision;
        match evidence.decision {
            Decision::Continue => {}
            Decision::BelowGain | Decision::LastLevel | Decision::ReadRefused => break,
            Decision::Invalid => stop_run(env, idle, cells, failure(&label, best, phase.error())),
        }
    }
    let saturation = best.expect("the first level succeeds or stops the run");
    for (load_point, mode, limit, rate) in [
        ("inflight_1", Mode::Closed, 1, None),
        (
            "util_50",
            Mode::Paced {
                rate: saturation.ops_per_sec * 0.5,
            },
            MAX_IN_FLIGHT,
            Some(saturation.ops_per_sec * 0.5),
        ),
        (
            "util_80",
            Mode::Paced {
                rate: saturation.ops_per_sec * 0.8,
            },
            MAX_IN_FLIGHT,
            Some(saturation.ops_per_sec * 0.8),
        ),
    ] {
        let phase = context
            .run(load_point, env.samples, mode, limit)
            .await
            .unwrap_or_else(|error| {
                stop_run(
                    env,
                    idle,
                    cells,
                    failure(load_point, Some(saturation), error),
                )
            });
        let Some(latencies) = phase.samples() else {
            stop_run(
                env,
                idle,
                cells,
                failure(load_point, Some(saturation), phase.error()),
            );
        };
        cells.push(cell(
            family, endpoint, payload, load_point, &latencies, saturation, rate,
        ));
    }
    println!(
        "OD-7 measured {family}/{endpoint}/{payload}B saturation={:.0} ops/s at concurrency {}",
        saturation.ops_per_sec, saturation.concurrency
    );
    saturation
}

struct PlannedGroup<'a> {
    env: &'a Od7Env,
    cluster: &'a Od7Cluster<'a>,
    members: &'a crate::MemberCluster,
    http: reqwest::Client,
    placement: schedule::Placement,
    cell: (&'static str, &'static str, usize),
}

impl PlannedGroup<'_> {
    async fn run(
        &self,
        phase: &str,
        count: usize,
        mode: Mode,
        limit: usize,
    ) -> Result<Phase, String> {
        let plan =
            schedule::CellPlan::build(&self.placement, self.cell, phase, self.env.seed, count)?;
        let (family, route, payload) = self.cell;
        let name = format!("h32-{family}-{route}-{payload}-{phase}");
        let base = &self.env.run_dir;
        save_sidecar(base.join(format!("{name}-plan.json")), &plan);
        save_sidecar(
            base.join(format!("{name}-plan-sha256.json")),
            &plan.digest(),
        );
        let preload = planned::preload(&plan, self.cluster.clients)
            .await
            .map_err(|(partition, issue)| format!("preload partition {partition}: {issue:?}"))?;
        let check = || {
            schedule::observe(
                &self.http,
                &self.members.spec.addresses[6..9],
                &self.members.spec.names,
            )
        };
        let before = check().await?;
        save_sidecar(
            base.join(format!("{name}-admission.json")),
            &serde_json::json!({
                "plan_sha256": plan.digest(), "preload_operations": preload, "placement": before,
            }),
        );
        if before != self.placement {
            return Err("placement or authority changed before phase".into());
        }
        let result = planned::execute(&plan, self.cluster.clients, mode, limit).await;
        evidence::save_bound_phase(base, &name, &plan, mode, limit, &result);
        let after = check().await?;
        save_sidecar(base.join(format!("{name}-placement-after.json")), &after);
        if after != before {
            return Err("placement or authority changed during phase".into());
        }
        Ok(result)
    }
}

pub(super) async fn planned_bulk_smoke(members: &crate::MemberCluster, output: &Path) {
    let http = reqwest::Client::builder()
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap();
    let observe = || schedule::observe(&http, &members.spec.addresses[6..9], &members.spec.names);
    let placement = observe().await.unwrap();
    for route in ENDPOINTS {
        let plan = schedule::CellPlan::build(
            &placement,
            ("bulk_group", route, 128),
            "loopback",
            75_007,
            1,
        )
        .unwrap();
        let result = planned::execute(&plan, &members.clients, Mode::Closed, 1).await;
        save_sidecar(output.join(format!("bulk-{route}-plan.json")), &plan);
        save_sidecar(output.join(format!("bulk-{route}-phase.json")), &result);
        assert!(result.samples().is_some(), "{result:?}");
        planned::verify_bulk_readback(&plan, &members.clients).await;
    }
    // Exercise two uses of a partition through the actual wire.
    for family in ["read", "write", "conditional"] {
        let plan =
            schedule::CellPlan::build(&placement, (family, "owner", 128), "loopback", 75_007, 272)
                .unwrap();
        assert_eq!(
            planned::preload(&plan, &members.clients).await.unwrap(),
            271
        );
        let result = planned::execute(&plan, &members.clients, Mode::Closed, 1).await;
        save_sidecar(output.join(format!("{family}-plan.json")), &plan);
        save_sidecar(output.join(format!("{family}-phase.json")), &result);
        assert!(result.samples().is_some(), "{}", result.error());
    }
    assert_eq!(placement, observe().await.unwrap());
    save_sidecar(
        output.join("loopback-verdict.json"),
        &serde_json::json!({"passed": true, "planned_bulk_calls": 2, "readback_keys": 32, "point_calls": 816}),
    );
}

async fn observe_background(
    members: &crate::MemberCluster,
    probe: &RttProbe<'_>,
    output: &Path,
    seed: u64,
    samples: usize,
    rate: f64,
    window: background::Window,
) -> Result<Vec<u64>, String> {
    let http = reqwest::Client::builder()
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap();
    let observe = || schedule::observe(&http, &members.spec.addresses[6..9], &members.spec.names);
    let placement = observe().await?;
    let slots = window.slots(rate)?;
    let plan = schedule::CellPlan::build(
        &placement,
        ("write", "owner", 128),
        "rtt-background",
        seed,
        slots,
    )?;
    save_sidecar(output.join("h33-background-plan.json"), &plan);
    save_sidecar(
        output.join("h33-background-plan-sha256.json"),
        &plan.digest(),
    );
    let preload = planned::preload(&plan, &members.clients)
        .await
        .map_err(|(partition, issue)| format!("preload partition {partition}: {issue:?}"))?;
    let admitted = observe().await?;
    save_sidecar(
        output.join("h33-background-admission.json"),
        &serde_json::json!({
            "preload_operations": preload, "placement": admitted,
            "window": window, "target_ops_per_sec": rate,
            "probe": "fixture_to_member_capabilities", "member_rtt_qualified": false,
        }),
    );
    if admitted != placement {
        return Err("background placement changed before window".into());
    }
    let run = planned::Run::new(&plan, &members.clients);
    let evidence = background::run(
        window,
        rate,
        MAX_IN_FLIGHT,
        |row, start| {
            let run = run.clone();
            async move { run.operation(row, start).await }
        },
        || probe.diagnostic_paced_sample(samples, Duration::from_nanos(window.duration_ns * 4 / 5)),
    )
    .await?;
    save_sidecar(output.join("h33-background-window.json"), &evidence);
    let after = observe().await?;
    save_sidecar(output.join("h33-background-placement-after.json"), &after);
    if placement != after {
        return Err("background placement changed during window".into());
    }
    if !evidence.accounting.problems.is_empty() {
        return Err(format!(
            "invalid background window: {:?}",
            evidence.accounting.problems
        ));
    }
    if let Err(error) = &evidence.probe.result {
        return Err(error.clone());
    }
    evidence.prove_overlap()?;
    Ok(evidence
        .probe
        .result?
        .into_iter()
        .map(|sample| sample.elapsed_ns)
        .collect())
}

pub(super) async fn background_smoke(
    members: &crate::MemberCluster,
    ca: &[u8],
    output: &Path,
    duration_secs: u64,
) {
    let token = node_token(&members.spec.root);
    let http = cluster_http(ca);
    let probe = RttProbe {
        http: &http,
        addresses: &members.spec.addresses[..3],
        key_id: "w10i-fixture",
        token: &token,
    };
    let idle = probe.diagnostic_sample(60).await.unwrap();
    save_sidecar(output.join("h33-diagnostic-idle.json"), &idle);
    let window = background::Window {
        warmup_ns: 2_000_000_000,
        duration_ns: ns(Duration::from_secs(duration_secs)),
        minimum_warmup: 10,
        minimum_completed: 20,
        rate_tolerance: 0.10,
        max_growth: 3,
    };
    let sample = observe_background(members, &probe, output, 75_007, 60, 25.0, window)
        .await
        .unwrap();
    assert_eq!(sample.len(), 60);
    save_sidecar(
        output.join("h33-loopback-verdict.json"),
        &serde_json::json!({
            "passed": true, "member_rtt_qualified": false, "target_ops_per_sec": 25,
        }),
    );
}

fn save_sidecar(path: PathBuf, evidence: &impl Serialize) {
    use std::io::Write;
    let mut out = std::io::BufWriter::new(std::fs::File::create_new(path).unwrap());
    serde_json::to_writer(&mut out, evidence).unwrap();
    out.flush().unwrap();
}

#[cfg(test)]
async fn init_workload(
    env: &Od7Env,
    cluster: &Od7Cluster<'_>,
    idle: &[u64],
    cells: &[CellRecord],
    (family, endpoint, payload): (&'static str, &'static str, usize),
) -> Workload {
    match Workload::new(family, endpoint, payload, cluster, env.seed).await {
        Ok(workload) => workload,
        Err(failure) => {
            save_sidecar(env.run_dir.join("h31-preload-failure.json"), &failure);
            stop_run(
                env,
                idle,
                cells,
                FailureRecord {
                    family,
                    endpoint,
                    payload_bytes: payload as u64,
                    phase: "preload".into(),
                    saturation_ops_per_sec: None,
                    saturation_concurrency: None,
                    error: format!("{failure:?}"),
                },
            );
        }
    }
}

/// Write the cells measured so far and the failure to `run.json`, then fail.
fn stop_run(env: &Od7Env, idle: &[u64], cells: &[CellRecord], failure: FailureRecord) -> ! {
    let message = format!(
        "OD-7 {}/{}/{}B {} stopped: {}",
        failure.family, failure.endpoint, failure.payload_bytes, failure.phase, failure.error
    );
    let record = serde_json::json!({
        "run_version": 1,
        "fixture_profile": "fixture_v2",
        "emulated_rtt_us": env.emulated_rtt_us,
        "rtt": null,
        "idle_rtt_us": {
            "p50": nearest_rank_us(idle, 50),
            "p99": nearest_rank_us(idle, 99),
            "samples": idle.len(),
        },
        "cells": cells,
        "failure": failure,
    });
    std::fs::write(
        env.run_dir.join("run.json"),
        serde_json::to_vec_pretty(&record).unwrap(),
    )
    .unwrap();
    panic!("{message}");
}

/// Emulated RTT on the cluster ports, cleared when dropped, including on panic.
pub struct Netem {
    hook: PathBuf,
}

impl Netem {
    /// Apply the hook when the run has an emulated RTT; otherwise do nothing.
    pub fn apply(env: &Od7Env, ports: &[u16]) -> Option<Self> {
        let (Some(hook), Some(rtt)) = (&env.netem_hook, env.emulated_rtt_us) else {
            return None;
        };
        let ports = ports
            .iter()
            .map(u16::to_string)
            .collect::<Vec<_>>()
            .join(",");
        // Both directions are delayed, so each direction gets half the RTT.
        let delay = (rtt / 2).max(1).to_string();
        let status = std::process::Command::new(hook)
            .args(["apply", &delay, &ports])
            .status()
            .expect("netem hook could not start");
        assert!(
            status.success(),
            "netem hook {} failed: {status}",
            hook.display()
        );
        Some(Self { hook: hook.clone() })
    }
}

impl Drop for Netem {
    fn drop(&mut self) {
        let status = std::process::Command::new(&self.hook).arg("clear").status();
        if !matches!(status, Ok(status) if status.success()) {
            eprintln!(
                "OD-7 netem hook {} did not clear: {status:?}",
                self.hook.display()
            );
        }
    }
}

fn cell(
    family: &'static str,
    endpoint: &'static str,
    payload: usize,
    load_point: &'static str,
    latencies: &[u64],
    saturation: Saturation,
    offered: Option<f64>,
) -> CellRecord {
    CellRecord {
        family,
        endpoint,
        load_point,
        payload_bytes: payload as u64,
        samples: latencies.len() as u64,
        member_p99_us: nearest_rank_us(latencies, 99),
        saturation_ops_per_sec: saturation.ops_per_sec,
        saturation_concurrency: saturation.concurrency,
        offered_ops_per_sec: offered,
    }
}

/// Nearest-rank percentile in microseconds of nanosecond samples.
pub fn nearest_rank_us(latencies_ns: &[u64], percent: usize) -> f64 {
    let mut sorted = latencies_ns.to_vec();
    sorted.sort_unstable();
    let rank = (percent * sorted.len()).div_ceil(100).max(1);
    sorted[rank - 1] as f64 / 1_000.0
}

fn cluster_http(ca_pem: &[u8]) -> reqwest::Client {
    reqwest::Client::builder()
        .add_root_certificate(reqwest::Certificate::from_pem(ca_pem).unwrap())
        .pool_max_idle_per_host(1)
        .timeout(Duration::from_secs(2))
        .build()
        .unwrap()
}

struct RttProbe<'a> {
    http: &'a reqwest::Client,
    addresses: &'a [SocketAddr],
    key_id: &'a str,
    token: &'a str,
}

#[derive(Serialize)]
struct DiagnosticRttSample {
    condition: &'static str,
    id: usize,
    endpoint: usize,
    request_bytes: usize,
    response_bytes: usize,
    elapsed_ns: u64,
}

impl RttProbe<'_> {
    fn request(&self, address: SocketAddr) -> reqwest::RequestBuilder {
        self.http
            .get(format!("https://{address}{CAPABILITIES_PATH}"))
            .header("x-hydracache-node-key-id", self.key_id)
            .header("x-hydracache-node-token", self.token)
    }

    async fn diagnostic_once(
        &self,
        index: usize,
        condition: &'static str,
    ) -> Result<DiagnosticRttSample, String> {
        let endpoint = index % self.addresses.len();
        let address = self.addresses[endpoint];
        let started = Instant::now();
        let failed = |stage| format!("capabilities sample {index} endpoint {endpoint}: {stage}");
        let response = self
            .request(address)
            .send()
            .await
            .map_err(|_| failed("request"))?
            .error_for_status()
            .map_err(|_| failed("refused"))?;
        let response_bytes = response
            .bytes()
            .await
            .map_err(|_| failed("response body"))?
            .len();
        Ok(DiagnosticRttSample {
            condition,
            id: index,
            endpoint,
            request_bytes: 0,
            response_bytes,
            elapsed_ns: ns(started.elapsed()),
        })
    }

    async fn diagnostic_sample(&self, samples: usize) -> Result<Vec<DiagnosticRttSample>, String> {
        let mut latencies = Vec::with_capacity(samples);
        for index in 0..samples {
            latencies.push(self.diagnostic_once(index, "idle").await?);
        }
        Ok(latencies)
    }

    async fn diagnostic_paced_sample(
        &self,
        samples: usize,
        span: Duration,
    ) -> Result<Vec<DiagnosticRttSample>, String> {
        if samples < 2 {
            return Err("paced probe needs at least two samples".into());
        }
        let start = Instant::now();
        let mut rows = Vec::with_capacity(samples);
        for id in 0..samples {
            let scheduled = start + span.mul_f64(id as f64 / (samples - 1) as f64);
            if scheduled > Instant::now() {
                tokio::time::sleep_until(scheduled).await;
            }
            rows.push(self.diagnostic_once(id, "under_load").await?);
        }
        Ok(rows)
    }

    async fn warm_up(&self) {
        for index in 0..self.addresses.len() * 32 {
            self.diagnostic_once(index, "warmup").await.unwrap();
        }
    }

    async fn sample(&self, samples: usize) -> Vec<u64> {
        self.diagnostic_sample(samples)
            .await
            .unwrap()
            .into_iter()
            .map(|sample| sample.elapsed_ns)
            .collect()
    }
}

/// State and request mix for one family/endpoint/payload combination.
#[derive(Clone)]
struct Workload {
    family: &'static str,
    targets: Arc<Vec<Target>>,
    payload: Bytes,
    pool: Arc<Mutex<VecDeque<PoolEntry>>>,
}

/// A key held by at most one in-flight mutation, with its current value.
struct PoolEntry {
    owner: usize,
    key: Bytes,
    value: Option<Bytes>,
}

/// One owning member with the client that the endpoint selects for it.
struct Target {
    client: Hc2Client,
    point: Vec<Bytes>,
    bulk: Vec<Vec<Bytes>>,
}

#[derive(Debug, Serialize)]
struct PreloadFailure {
    id: Option<usize>,
    owner_slot: Option<usize>,
    issue: Issue,
}

impl Workload {
    async fn new(
        family: &'static str,
        endpoint: &'static str,
        payload: usize,
        cluster: &Od7Cluster<'_>,
        seed: u64,
    ) -> Result<Self, PreloadFailure> {
        let members = cluster.clients.len();
        if members == 0
            || members != cluster.keys.len()
            || cluster.keys.iter().any(|keys| {
                if family == "bulk_group" {
                    keys.bulk.is_empty() || keys.bulk.iter().any(Vec::is_empty)
                } else {
                    keys.point.is_empty()
                }
            })
        {
            return Err(PreloadFailure {
                id: None,
                owner_slot: None,
                issue: Issue::InvalidInput,
            });
        }
        let targets = (0..members)
            .map(|owner| Target {
                client: cluster.clients[if endpoint == "owner" {
                    owner
                } else {
                    (owner + 1) % members
                }]
                .clone(),
                point: cluster.keys[owner].point.clone(),
                bulk: cluster.keys[owner].bulk.clone(),
            })
            .collect::<Vec<_>>();
        let mut value = vec![0_u8; payload];
        value[..8].copy_from_slice(&seed.to_be_bytes());
        let payload = Bytes::from(value);
        // Every point key starts present with a known value, so each measured
        // mutation changes state and none is a no-op. The pool interleaves owners.
        let mut pool = VecDeque::new();
        if family != "bulk_group" {
            // Members can own different numbers of partitions; preload every key.
            let most = targets
                .iter()
                .map(|target| target.point.len())
                .max()
                .unwrap();
            for index in 0..most {
                for (owner, target) in targets.iter().enumerate() {
                    let Some(key) = target.point.get(index).cloned() else {
                        continue;
                    };
                    require_mutation(
                        target
                            .client
                            .put(key.clone(), payload.clone(), None, None)
                            .await,
                    )
                    .map_err(|issue| PreloadFailure {
                        id: Some(pool.len()),
                        owner_slot: Some(owner),
                        issue,
                    })?;
                    pool.push_back(PoolEntry {
                        owner,
                        key,
                        value: Some(payload.clone()),
                    });
                }
            }
        }
        Ok(Self {
            family,
            targets: Arc::new(targets),
            payload,
            pool: Arc::new(Mutex::new(pool)),
        })
    }

    async fn operation(&self, mut row: Attempt, start: Instant) -> Attempt {
        row.worker_start_ns = Some(ns(start.elapsed()));
        let result = self.invoke(&mut row, start).await;
        if let Err(issue) = result {
            if row.primary.start_ns.is_some() {
                row.primary.issue = Some(issue);
            } else {
                row.issue = Some(issue);
            }
        }
        row.done_ns = Some(ns(start.elapsed()));
        row
    }

    async fn invoke(&self, row: &mut Attempt, start: Instant) -> Result<(), Issue> {
        let (owner, round) = owner_round(row.id, self.targets.len());
        let target = &self.targets[owner];
        match self.family {
            "read" => {
                let key = pick(&target.point, round);
                row.owner_slot = Some(owner);
                row.key_ready_ns = Some(ns(start.elapsed()));
                row.primary.start_ns = Some(ns(start.elapsed()));
                let result = target.client.get(key, None).await;
                row.primary.reply_ns = Some(ns(start.elapsed()));
                let value = result.map_err(|error| Issue::sdk(error, false))?;
                let value = value.ok_or(Issue::MissingValue)?;
                if value.value != self.payload {
                    return Err(Issue::WrongValue);
                }
            }
            "write" | "conditional" => self.mutate(row, start).await?,
            "bulk_group" => {
                let operations = pick(&target.bulk, round)
                    .into_iter()
                    .map(|key| BatchOperation::Put {
                        key,
                        value: self.payload.clone(),
                        ttl: None,
                    })
                    .collect();
                row.owner_slot = Some(owner);
                row.key_ready_ns = Some(ns(start.elapsed()));
                row.primary.start_ns = Some(ns(start.elapsed()));
                let result = target.client.batch(operations, None).await;
                row.primary.reply_ns = Some(ns(start.elapsed()));
                let items = result.map_err(|error| Issue::sdk(error, true))?;
                if !items
                    .iter()
                    .all(|item| item.mutation.is_some_and(|m| m.applied))
                {
                    return Err(Issue::NotApplied);
                }
            }
            _ => return Err(Issue::InvalidInput),
        }
        Ok(())
    }

    async fn mutate(&self, row: &mut Attempt, start: Instant) -> Result<(), Issue> {
        let mut entry = self
            .pool
            .lock()
            .await
            .pop_front()
            .ok_or(Issue::PoolExhausted)?;
        let client = &self.targets[entry.owner].client;
        row.owner_slot = Some(entry.owner);
        row.key_ready_ns = Some(ns(start.elapsed()));
        // A failed or cancelled mutation leaves the key out of the pool.
        if self.family == "conditional" {
            let current = entry.value.take().ok_or(Issue::MissingValue)?;
            let mut next = current.to_vec();
            next[8..16].copy_from_slice(&row.id.to_be_bytes());
            let next = Bytes::from(next);
            let removes = row.id % 4 == 3;
            row.primary.start_ns = Some(ns(start.elapsed()));
            let response = if removes {
                client
                    .remove_if_value(entry.key.clone(), current, None)
                    .await
            } else {
                client
                    .compare_and_set(entry.key.clone(), current, next.clone(), None, None)
                    .await
            };
            row.primary.reply_ns = Some(ns(start.elapsed()));
            require_mutation(response)?;
            if removes {
                let restore = row.restore.insert(Rpc::default());
                restore.start_ns = Some(ns(start.elapsed()));
                let response = client
                    .put(entry.key.clone(), next.clone(), None, None)
                    .await;
                restore.reply_ns = Some(ns(start.elapsed()));
                if let Err(issue) = require_mutation(response) {
                    restore.issue = Some(issue);
                    return Ok(());
                }
            }
            entry.value = Some(next);
        } else {
            row.primary.start_ns = Some(ns(start.elapsed()));
            let response = if entry.value.is_some() {
                client.delete(entry.key.clone(), None).await
            } else {
                client
                    .put(entry.key.clone(), self.payload.clone(), None, None)
                    .await
            };
            row.primary.reply_ns = Some(ns(start.elapsed()));
            require_mutation(response)?;
            entry.value = entry.value.is_none().then(|| self.payload.clone());
        }
        self.pool.lock().await.push_back(entry);
        row.key_return_ns = Some(ns(start.elapsed()));
        Ok(())
    }

    async fn phase(&self, samples: usize, mode: Mode, limit: usize) -> Phase {
        run_phase(samples, mode, limit, |row, start| {
            let workload = self.clone();
            async move { workload.operation(row, start).await }
        })
        .await
    }

    /// Keep a lower measured level after an observed peer read refusal.
    /// Mutations with uncertain application and generator errors stop the run.
    async fn saturation(
        &self,
        samples: usize,
        mut observe: impl FnMut(usize, &Phase),
    ) -> Result<Saturation, String> {
        let mut best: Option<Saturation> = None;
        for concurrency in SATURATION_LEVELS {
            let total = samples.max(concurrency * 8);
            let phase = self.phase(total, Mode::Closed, concurrency).await;
            observe(concurrency, &phase);
            if phase.first_failure_id.is_some() {
                if phase
                    .attempts
                    .iter()
                    .filter_map(Attempt::failure)
                    .all(Issue::read_refusal)
                {
                    if let Some(best) = best {
                        return Ok(best);
                    }
                }
                return Err(phase.error());
            }
            if phase.elapsed_ns == 0 {
                return Err("saturation level had zero elapsed time".into());
            }
            let ops_per_sec = (total as f64) / (phase.elapsed_ns as f64 / 1e9);
            if best.is_some_and(|best| ops_per_sec < best.ops_per_sec * SATURATION_GAIN) {
                break;
            }
            best = Some(Saturation {
                ops_per_sec,
                concurrency,
            });
        }
        Ok(best.expect("the first level either succeeds or returns its error"))
    }

    #[cfg(test)]
    fn paced_until_stopped(&self, rate: f64) -> Background {
        let (stop, mut stopped) = tokio::sync::oneshot::channel();
        let workload = self.clone();
        let handle = tokio::spawn(async move {
            let mut ticker = tokio::time::interval(Duration::from_secs_f64(1.0 / rate));
            let start = Instant::now();
            let mut sequence = 0;
            let mut tasks = tokio::task::JoinSet::new();
            let mut failure = None;
            loop {
                tokio::select! {
                    biased;
                    _ = &mut stopped => break,
                    Some(result) = tasks.join_next() => {
                        failure = background_error(result);
                        if failure.is_some() {
                            break;
                        }
                    }
                    scheduled = ticker.tick() => {
                        if tasks.len() == MAX_IN_FLIGHT {
                            failure = Some(format!("background in-flight limit at slot {sequence}"));
                            break;
                        }
                        let workload = workload.clone();
                        let mut row = Attempt::released(sequence, ns(scheduled.saturating_duration_since(start)), ns(start.elapsed()));
                        row.permit_ns = Some(ns(start.elapsed()));
                        tasks.spawn(async move { workload.operation(row, start).await });
                        sequence += 1;
                    }
                }
            }
            while let Some(result) = tasks.join_next().await {
                failure = failure.or(background_error(result));
            }
            failure.map_or(Ok(()), Err)
        });
        Background { stop, handle }
    }
}

#[cfg(test)]
fn background_error(result: Result<Attempt, tokio::task::JoinError>) -> Option<String> {
    match result {
        Ok(row) => row
            .failure()
            .map(|issue| format!("background slot {}: {issue:?}", row.id)),
        Err(error) => Some(format!("background worker failed: {error}")),
    }
}

fn require_mutation(result: Result<MutationResult, ClientError>) -> Result<(), Issue> {
    let result = result.map_err(|error| Issue::sdk(error, true))?;
    if result.applied {
        Ok(())
    } else {
        Err(Issue::NotApplied)
    }
}

/// Saturation found by the closed-loop search.
#[derive(Clone, Copy)]
struct Saturation {
    ops_per_sec: f64,
    concurrency: usize,
}

#[cfg(test)]
struct Background {
    stop: tokio::sync::oneshot::Sender<()>,
    handle: tokio::task::JoinHandle<Result<(), String>>,
}

#[cfg(test)]
impl Background {
    async fn stop(self) -> Result<(), String> {
        let _ = self.stop.send(());
        self.handle.await.map_err(|error| error.to_string())?
    }
}

/// The item for `round`, cycling through `items`.
fn pick<T: Clone>(items: &[T], round: u64) -> T {
    items[(round % items.len() as u64) as usize].clone()
}

fn owner_round(sequence: u64, owners: usize) -> (usize, u64) {
    (
        (sequence % owners as u64) as usize,
        sequence / owners as u64,
    )
}

#[cfg(test)]
#[path = "imap_od7_audit.rs"]
mod audit;

/// Read the fixture's cluster token file.
pub fn node_token(root: &Path) -> String {
    std::fs::read_to_string(root.join("cluster-token")).unwrap()
}

#[cfg(test)]
mod tests {
    use super::*;
    use hydracache_client_hc2::{ErrorCode, RetryAdvice};

    async fn synthetic_reply(mut row: Attempt, start: Instant, service: Duration) -> Attempt {
        row.worker_start_ns = Some(ns(start.elapsed()));
        row.primary.start_ns = Some(ns(start.elapsed()));
        tokio::time::sleep(service).await;
        row.primary.reply_ns = Some(ns(start.elapsed()));
        row.done_ns = row.primary.reply_ns;
        row
    }

    #[tokio::test(start_paused = true)]
    async fn paced_limit_records_overload_and_drains_issued_requests() {
        let phase = run_phase(3, Mode::Paced { rate: 10.0 }, 1, |row, start| {
            synthetic_reply(row, start, Duration::from_secs(1))
        })
        .await;
        assert_eq!(phase.planned, 3);
        assert_eq!(phase.first_failure_id, Some(1));
        assert_eq!(phase.attempts.len(), 2);
        assert!(phase.attempts[0].sample().is_some());
        assert_eq!(phase.attempts[1].released_ns, 100_000_000);
        assert!(phase.attempts[1].permit_ns.is_none());
        assert!(matches!(
            phase.attempts[1].failure(),
            Some(Issue::InFlightLimit { limit: 1 })
        ));
        assert!(phase.samples().is_none());
    }

    #[tokio::test(start_paused = true)]
    async fn paced_preserves_service_refusal_with_or_without_overload() {
        let operation = |row, start| async move {
            let mut row = synthetic_reply(row, start, Duration::from_secs(1)).await;
            row.primary.issue = Some(Issue::sdk(
                ClientError::new(
                    ErrorCode::DeadlineExceeded,
                    RetryAdvice::Never,
                    "peer rejected HC/2 operation",
                ),
                false,
            ));
            row
        };
        let single = run_phase(1, Mode::Paced { rate: 10.0 }, 1, operation).await;
        let overloaded = run_phase(3, Mode::Paced { rate: 10.0 }, 1, operation).await;
        assert_eq!(single.first_failure_id, Some(0));
        assert_eq!(overloaded.first_failure_id, Some(1));
        assert!(overloaded.error().contains("InFlightLimit"));
        for phase in [single, overloaded] {
            assert!(phase.attempts[0].failure().unwrap().read_refusal());
            assert!(phase.samples().is_none());
        }
    }

    #[tokio::test(start_paused = true)]
    async fn observed_refusal_stops_later_slots_but_drains_active_slots() {
        let phase = run_phase(5, Mode::Paced { rate: 10.0 }, 2, |row, start| async move {
            let id = row.id;
            let mut row = synthetic_reply(
                row,
                start,
                Duration::from_millis(if id == 0 { 180 } else { 350 }),
            )
            .await;
            if id == 0 {
                row.primary.issue = Some(Issue::sdk(
                    ClientError::new(
                        ErrorCode::Unavailable,
                        RetryAdvice::Never,
                        "peer rejected HC/2 operation",
                    ),
                    false,
                ));
            }
            row
        })
        .await;
        assert_eq!(phase.first_failure_id, Some(0));
        assert_eq!(phase.attempts.len(), 2);
        assert!(phase.attempts[1].sample().is_some());
        assert!(phase.elapsed_ns >= 450_000_000);
    }

    #[tokio::test(start_paused = true)]
    async fn h3_1_late_release_is_charged_to_its_original_slot() {
        let phase = run_phase(3, Mode::Paced { rate: 100.0 }, 3, |row, start| async move {
            let mut row = row;
            row.worker_start_ns = Some(ns(start.elapsed()));
            row.primary.start_ns = Some(ns(start.elapsed()));
            tokio::time::advance(Duration::from_millis(3)).await;
            row.primary.reply_ns = Some(ns(start.elapsed()));
            row.done_ns = row.primary.reply_ns;
            row
        });
        tokio::pin!(phase);
        assert!(futures_util::poll!(&mut phase).is_pending());
        tokio::task::yield_now().await;
        tokio::time::advance(Duration::from_millis(14)).await;
        let result = phase.await;
        assert_eq!(result.attempts[1].scheduled_ns, 10_000_000);
        assert_eq!(result.attempts[1].released_ns, 17_000_000);
        assert_eq!(result.attempts[1].sample(), Some(10_000_000));
        assert_eq!(result.attempts[2].scheduled_ns, 20_000_000);
    }

    #[tokio::test(start_paused = true)]
    async fn h3_1_worker_panic_retains_slot_and_fails_phase() {
        let phase = run_phase(3, Mode::Closed, 1, |row, start| async move {
            assert_eq!(row.id, 0);
            panic_in_worker().await;
            synthetic_reply(row, start, Duration::from_millis(1)).await
        })
        .await;
        assert_eq!(phase.first_failure_id, Some(0));
        assert_eq!(phase.attempts.len(), 1);
        assert!(phase.attempts[0].permit_ns.is_some());
        assert!(matches!(
            phase.attempts[0].failure(),
            Some(Issue::WorkerLost { cancelled: false })
        ));
        assert!(phase.samples().is_none());

        async fn panic_in_worker() {
            panic!("deliberate fixture worker failure");
        }
    }

    #[test]
    fn h3_1_transport_error_does_not_assert_mutation_application() {
        let issue = Issue::sdk(
            ClientError::new(
                ErrorCode::Unavailable,
                RetryAdvice::ReconnectIdempotent,
                "test connection lost",
            ),
            true,
        );
        assert!(matches!(
            issue,
            Issue::Sdk {
                peer_refused: false,
                connection_lost: true,
                mutation_outcome_unproven: true,
                ..
            }
        ));
        assert!(!issue.read_refusal());
    }
}
