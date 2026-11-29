//! OD-7 member-mode latency measurement against three real member daemons.
//!
//! The scenario in `hc2_daemon_process.rs` builds the cluster and the key pools,
//! then calls [`measure`]. Every cell issues real HC/2 requests and records each
//! request's latency. A client error during measurement fails the run: retries
//! would hide latency. Paced load points measure from the scheduled send time,
//! so a backlog shows up as latency instead of being omitted.

use std::collections::VecDeque;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use bytes::Bytes;
use hydracache_client_hc2::{BatchOperation, ClientError, Hc2Client};
use serde::Serialize;
use tokio::sync::Mutex;
use tokio::time::Instant;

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

/// Check the exact transport and RTT hook before a qualification workload.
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
        "emulated_rtt_us": env.emulated_rtt_us,
        "samples": env.samples,
        "p50_us": p50,
        "p99_us": nearest_rank_us(&latencies, 99),
        "passes_runner_floor": env.emulated_rtt_us.is_none_or(|rtt| p50 >= rtt as f64 * 0.9),
    });
    std::fs::write(
        env.run_dir.join("rtt-preflight.json"),
        serde_json::to_vec_pretty(&result).unwrap(),
    ).unwrap();
    println!("{result}");
    assert_eq!(result["passes_runner_floor"], true);
    latencies
}

/// Measure the first family/endpoint/payload group using the normal runner's
/// load generator. A failed required cell can block a full campaign early.
pub async fn first_read_preflight(env: &Od7Env, cluster: &Od7Cluster<'_>) {
    let idle = rtt_preflight(env, cluster).await;
    let mut cells = Vec::new();
    measure_group(
        env,
        cluster,
        &idle,
        &mut cells,
        (FAMILIES[0], ENDPOINTS[0], PAYLOADS[0]),
    )
    .await;
    let read = serde_json::json!({
        "emulated_rtt_us": env.emulated_rtt_us,
        "idle_rtt_p99_us": nearest_rank_us(&idle, 99),
        "cells": cells,
    });
    std::fs::write(
        env.run_dir.join("first-read-preflight.json"),
        serde_json::to_vec_pretty(&read).unwrap(),
    ).unwrap();
    println!("{read}");
}

/// Measure RTT and every cell, then write `run.json` into the run directory.
pub async fn measure(env: &Od7Env, cluster: Od7Cluster<'_>) -> RunRecord {
    let http = cluster_http(cluster.ca_pem);
    let probe = RttProbe {
        http: &http,
        addresses: cluster.cluster_addresses,
        key_id: cluster.node_key_id,
        token: cluster.node_token,
    };
    probe.warm_up().await;
    let idle = probe.sample(env.samples).await;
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
                let saturation =
                    measure_group(env, &cluster, &idle, &mut cells, (family, endpoint, payload))
                        .await;
                if family == "write" && endpoint == "owner" && payload == PAYLOADS[0] {
                    write_owner_small_saturation = Some(saturation);
                }
            }
        }
    }

    // RTT under load: the probe runs while owner writes are paced at util_50.
    let saturation = write_owner_small_saturation.expect("write owner cell was measured");
    let workload = Workload::new("write", "owner", PAYLOADS[0], &cluster, env.seed).await;
    let background = workload.paced_until_stopped(saturation.ops_per_sec * 0.5);
    let under_load = probe.sample(env.samples).await;
    background.stop().await;

    let record = RunRecord {
        run_version: 1,
        emulated_rtt_us: env.emulated_rtt_us,
        failure: None,
        rtt: Some(RttRecord {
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
    idle: &[u64],
    cells: &mut Vec<CellRecord>,
    (family, endpoint, payload): (&'static str, &'static str, usize),
) -> Saturation {
    let workload = Workload::new(family, endpoint, payload, cluster, env.seed).await;
    let failure = |phase: &str, saturation: Option<Saturation>, error: String| {
        FailureRecord {
            family,
            endpoint,
            payload_bytes: payload as u64,
            phase: phase.to_owned(),
            saturation_ops_per_sec: saturation.map(|s| s.ops_per_sec),
            saturation_concurrency: saturation.map(|s| s.concurrency),
            error,
        }
    };
    let saturation = match workload.saturation(env.samples).await {
        Ok(saturation) => saturation,
        Err(error) => stop_run(
            env,
            idle,
            cells,
            failure("saturation", None, error.to_string()),
        ),
    };
    let inflight = match workload.closed_loop(env.samples).await {
        Ok(latencies) => latencies,
        Err(error) => stop_run(
            env,
            idle,
            cells,
            failure("inflight_1", Some(saturation), error.to_string()),
        ),
    };
    cells.push(cell(
        family,
        endpoint,
        payload,
        "inflight_1",
        &inflight,
        saturation,
        None,
    ));
    for (load_point, percent) in [("util_50", 50.0), ("util_80", 80.0)] {
        let rate = saturation.ops_per_sec * percent / 100.0;
        let paced = match workload.paced(env.samples, rate).await {
            Ok(latencies) => latencies,
            Err(error) => stop_run(
                env,
                idle,
                cells,
                failure(load_point, Some(saturation), error),
            ),
        };
        cells.push(cell(
            family,
            endpoint,
            payload,
            load_point,
            &paced,
            saturation,
            Some(rate),
        ));
    }
    println!(
        "OD-7 measured {family}/{endpoint}/{payload}B saturation={:.0} ops/s at concurrency {}",
        saturation.ops_per_sec, saturation.concurrency
    );
    saturation
}

/// Write the cells measured so far and the failure to `run.json`, then fail.
fn stop_run(env: &Od7Env, idle: &[u64], cells: &[CellRecord], failure: FailureRecord) -> ! {
    let message = format!(
        "OD-7 {}/{}/{}B {} stopped: {}",
        failure.family, failure.endpoint, failure.payload_bytes, failure.phase, failure.error
    );
    let record = serde_json::json!({
        "run_version": 1,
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
        .build()
        .unwrap()
}

struct RttProbe<'a> {
    http: &'a reqwest::Client,
    addresses: &'a [SocketAddr],
    key_id: &'a str,
    token: &'a str,
}

impl RttProbe<'_> {
    async fn once(&self, index: usize) -> u64 {
        let address = self.addresses[index % self.addresses.len()];
        let started = Instant::now();
        let response = self
            .http
            .get(format!("https://{address}{CAPABILITIES_PATH}"))
            .header("x-hydracache-node-key-id", self.key_id)
            .header("x-hydracache-node-token", self.token)
            .send()
            .await
            .expect("cluster RTT probe request");
        assert!(
            response.status().is_success(),
            "cluster RTT probe was refused by {address}: {}",
            response.status()
        );
        response.bytes().await.expect("cluster RTT probe body");
        started.elapsed().as_nanos() as u64
    }

    async fn warm_up(&self) {
        for index in 0..self.addresses.len() * 32 {
            self.once(index).await;
        }
    }

    async fn sample(&self, samples: usize) -> Vec<u64> {
        let mut latencies = Vec::with_capacity(samples);
        for index in 0..samples {
            latencies.push(self.once(index).await);
        }
        latencies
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

impl Workload {
    async fn new(
        family: &'static str,
        endpoint: &'static str,
        payload: usize,
        cluster: &Od7Cluster<'_>,
        seed: u64,
    ) -> Self {
        let members = cluster.clients.len();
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
                    let applied = target
                        .client
                        .put(key.clone(), payload.clone(), None, None)
                        .await
                        .expect("OD-7 preload put");
                    assert!(applied.applied, "OD-7 preload put was not applied");
                    pool.push_back(PoolEntry {
                        owner,
                        key,
                        value: Some(payload.clone()),
                    });
                }
            }
        }
        Self {
            family,
            targets: Arc::new(targets),
            payload,
            pool: Arc::new(Mutex::new(pool)),
        }
    }

    async fn take(&self) -> PoolEntry {
        self.pool
            .lock()
            .await
            .pop_front()
            .expect("OD-7 key pool is exhausted; the load point has too many requests in flight")
    }

    async fn give_back(&self, entry: PoolEntry) {
        self.pool.lock().await.push_back(entry);
    }

    /// Run operation `sequence` and return its latency in nanoseconds.
    ///
    /// A client error is returned, not retried. A mutation that fails leaves its
    /// key out of the pool, because its outcome is unknown.
    async fn operation(&self, sequence: u64) -> Result<u64, ClientError> {
        let target = &self.targets[(sequence % self.targets.len() as u64) as usize];
        let round = sequence / self.targets.len() as u64;
        match self.family {
            "read" => {
                let key = pick(&target.point, round);
                let started = Instant::now();
                let value = target.client.get(key, None).await?;
                let elapsed = started.elapsed();
                assert!(value.is_some(), "OD-7 read found no preloaded value");
                Ok(elapsed.as_nanos() as u64)
            }
            "write" => {
                // A present key is deleted and an absent key is put, so put and
                // delete alternate per key and every write changes state.
                let mut entry = self.take().await;
                let client = &self.targets[entry.owner].client;
                let started = Instant::now();
                let result = if entry.value.is_some() {
                    client.delete(entry.key.clone(), None).await
                } else {
                    client
                        .put(entry.key.clone(), self.payload.clone(), None, None)
                        .await
                }?;
                let elapsed = started.elapsed();
                assert!(result.applied, "OD-7 write was not applied");
                entry.value = match entry.value {
                    Some(_) => None,
                    None => Some(self.payload.clone()),
                };
                self.give_back(entry).await;
                Ok(elapsed.as_nanos() as u64)
            }
            "conditional" => self.conditional_operation(sequence).await,
            "bulk_group" => {
                let group = pick(&target.bulk, round);
                let operations = group
                    .into_iter()
                    .map(|key| BatchOperation::Put {
                        key,
                        value: self.payload.clone(),
                        ttl: None,
                    })
                    .collect();
                let started = Instant::now();
                let items = target.client.batch(operations, None).await?;
                let elapsed = started.elapsed();
                assert!(
                    items
                        .iter()
                        .all(|item| item.mutation.is_some_and(|m| m.applied)),
                    "OD-7 batch item was not applied"
                );
                Ok(elapsed.as_nanos() as u64)
            }
            other => panic!("unknown OD-7 family {other}"),
        }
    }

    /// Compare-and-set, with every fourth operation a remove-if-value.
    ///
    /// Each in-flight operation takes a distinct key, so no measured request
    /// loses a race. After a removal an unmeasured put restores the key; that
    /// put adds load beyond the labelled rate, never less.
    async fn conditional_operation(&self, sequence: u64) -> Result<u64, ClientError> {
        let PoolEntry { owner, key, value } = self.take().await;
        let current = value.expect("OD-7 conditional keys always hold a value");
        let client = &self.targets[owner].client;
        let mut next = current.to_vec();
        next[8..16].copy_from_slice(&sequence.to_be_bytes());
        let next = Bytes::from(next);
        let started = Instant::now();
        let elapsed;
        if sequence % 4 == 3 {
            let removed = client.remove_if_value(key.clone(), current, None).await?;
            elapsed = started.elapsed();
            assert!(
                removed.applied,
                "OD-7 remove_if_value lost its expected value"
            );
            let restored = client.put(key.clone(), next.clone(), None, None).await?;
            assert!(restored.applied, "OD-7 restoring put was not applied");
        } else {
            let swapped = client
                .compare_and_set(key.clone(), current, next.clone(), None, None)
                .await?;
            elapsed = started.elapsed();
            assert!(
                swapped.applied,
                "OD-7 compare_and_set lost its expected value"
            );
        }
        self.give_back(PoolEntry {
            owner,
            key,
            value: Some(next),
        })
        .await;
        Ok(elapsed.as_nanos() as u64)
    }

    /// Closed loop with one request in flight.
    async fn closed_loop(&self, samples: usize) -> Result<Vec<u64>, ClientError> {
        let mut latencies = Vec::with_capacity(samples);
        for sequence in 0..samples as u64 {
            latencies.push(self.operation(sequence).await?);
        }
        Ok(latencies)
    }

    /// Saturation: the best throughput of a closed loop with no refused request.
    ///
    /// Concurrency doubles from 1 to 32. The search stops at the first level that
    /// has a client error or raises throughput by less than 5%, and returns the
    /// best error-free level. A refusal at concurrency 1 fails the run.
    async fn saturation(&self, samples: usize) -> Result<Saturation, ClientError> {
        let mut best: Option<Saturation> = None;
        for concurrency in SATURATION_LEVELS {
            let total = samples.max(concurrency * 8) as u64;
            let ops_per_sec = match self.closed_level(concurrency, total).await {
                Ok(ops_per_sec) => ops_per_sec,
                Err(error) if best.is_none() => return Err(error),
                Err(_) => break,
            };
            let gained = best
                .as_ref()
                .is_none_or(|best| ops_per_sec >= best.ops_per_sec * SATURATION_GAIN);
            if !gained {
                break;
            }
            best = Some(Saturation {
                ops_per_sec,
                concurrency,
            });
        }
        Ok(best.expect("the first level either succeeds or returns its error"))
    }

    /// Throughput of `total` requests over `concurrency` closed-loop workers.
    async fn closed_level(&self, concurrency: usize, total: u64) -> Result<f64, ClientError> {
        let next = Arc::new(std::sync::atomic::AtomicU64::new(0));
        let started = Instant::now();
        let workers = (0..concurrency)
            .map(|_| {
                let workload = self.clone();
                let next = next.clone();
                tokio::spawn(async move {
                    loop {
                        let sequence = next.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
                        if sequence >= total {
                            return Ok(());
                        }
                        workload.operation(sequence).await?;
                    }
                })
            })
            .collect::<Vec<_>>();
        let mut outcome = Ok(());
        for worker in workers {
            if let Err(error) = worker.await.unwrap() {
                outcome = Err(error);
            }
        }
        outcome.map(|()| total as f64 / started.elapsed().as_secs_f64())
    }

    /// Open loop at `rate` operations per second; latency counts from the scheduled time.
    async fn paced(&self, samples: usize, rate: f64) -> Result<Vec<u64>, String> {
        paced_requests(samples, rate, MAX_IN_FLIGHT, |sequence| {
            let workload = self.clone();
            async move { workload.operation(sequence).await }
        })
        .await
    }

    fn paced_until_stopped(&self, rate: f64) -> Background {
        let stop = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let workload = self.clone();
        let flag = stop.clone();
        let handle = tokio::spawn(async move {
            let interval = Duration::from_secs_f64(1.0 / rate);
            let mut ticker = tokio::time::interval(interval);
            let mut sequence = 0;
            let mut tasks = tokio::task::JoinSet::new();
            while !flag.load(std::sync::atomic::Ordering::Relaxed) {
                ticker.tick().await;
                let workload = workload.clone();
                tasks.spawn(async move {
                    if let Err(error) = workload.operation(sequence).await {
                        panic!("OD-7 background write failed: {error}");
                    }
                });
                sequence += 1;
            }
            while let Some(result) = tasks.join_next().await {
                result.unwrap();
            }
        });
        Background { stop, handle }
    }
}

async fn paced_requests<F, Fut>(
    samples: usize,
    rate: f64,
    in_flight_limit: usize,
    operation: F,
) -> Result<Vec<u64>, String>
where
    F: Fn(u64) -> Fut,
    Fut: std::future::Future<Output = Result<u64, ClientError>> + Send + 'static,
{
    assert!(rate > 0.0, "OD-7 paced rate must be positive");
    let interval = Duration::from_secs_f64(1.0 / rate);
    let in_flight = Arc::new(tokio::sync::Semaphore::new(in_flight_limit));
    let started = Instant::now();
    let mut tasks = Vec::with_capacity(samples);
    let mut limit_hit = None;
    for sequence in 0..samples as u64 {
        let scheduled = started + interval * sequence as u32;
        tokio::time::sleep_until(scheduled).await;
        let Ok(permit) = in_flight.clone().try_acquire_owned() else {
            limit_hit = Some(sequence);
            break;
        };
        let operation = operation(sequence);
        tasks.push(tokio::spawn(async move {
            let _permit = permit;
            operation.await?;
            Ok::<u64, ClientError>(scheduled.elapsed().as_nanos() as u64)
        }));
    }

    let mut latencies = Vec::with_capacity(samples);
    let mut refused = None;
    for task in tasks {
        match task.await.unwrap() {
            Ok(latency) => latencies.push(latency),
            Err(error) => refused = refused.or(Some(error)),
        }
    }
    if let Some(sequence) = limit_hit {
        let mut error = format!(
            "load generator reached its in-flight limit {in_flight_limit} after issuing \
             {sequence}/{samples} requests ({} completed successfully)",
            latencies.len()
        );
        if let Some(refusal) = refused {
            error.push_str(&format!("; first request error: {refusal}"));
        }
        return Err(error);
    }
    refused.map_or(Ok(latencies), |error| Err(error.to_string()))
}

/// Saturation found by the closed-loop search.
#[derive(Clone, Copy)]
struct Saturation {
    ops_per_sec: f64,
    concurrency: usize,
}

struct Background {
    stop: Arc<std::sync::atomic::AtomicBool>,
    handle: tokio::task::JoinHandle<()>,
}

impl Background {
    async fn stop(self) {
        self.stop.store(true, std::sync::atomic::Ordering::Relaxed);
        self.handle.await.unwrap();
    }
}

/// The item for `round`, cycling through `items`.
fn pick<T: Clone>(items: &[T], round: u64) -> T {
    items[(round % items.len() as u64) as usize].clone()
}

/// Read the fixture's cluster token file.
pub fn node_token(root: &Path) -> String {
    std::fs::read_to_string(root.join("cluster-token")).unwrap()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test(start_paused = true)]
    async fn paced_limit_records_overload_and_drains_issued_requests() {
        let calls = std::cell::Cell::new(0);
        let error = paced_requests(3, 10.0, 1, |sequence| {
            calls.set(calls.get() + 1);
            assert_eq!(sequence, 0);
            async {
                tokio::time::sleep(Duration::from_secs(1)).await;
                Ok(0)
            }
        })
        .await
        .unwrap_err();
        assert_eq!(calls.get(), 1);
        assert_eq!(
            error,
            "load generator reached its in-flight limit 1 after issuing 1/3 requests (1 completed successfully)"
        );
    }

    #[tokio::test(start_paused = true)]
    async fn paced_success_reports_every_scheduled_sample() {
        let latencies = paced_requests(3, 10.0, 1, |_| async { Ok(0) })
            .await
            .unwrap();
        assert_eq!(latencies.len(), 3);
    }

    #[tokio::test(start_paused = true)]
    async fn paced_preserves_service_refusal_with_or_without_overload() {
        use hydracache_client_hc2::{ErrorCode, RetryAdvice};

        let operation = |_| async {
            tokio::time::sleep(Duration::from_secs(1)).await;
            Err(ClientError::new(
                ErrorCode::DeadlineExceeded,
                RetryAdvice::SameConnection,
                "owner read deadline expired",
            ))
        };
        let refusal = "HC/2 DeadlineExceeded: owner read deadline expired";
        assert_eq!(
            paced_requests(1, 10.0, 1, operation).await.unwrap_err(),
            refusal
        );
        assert_eq!(
            paced_requests(2, 10.0, 1, operation).await.unwrap_err(),
            format!(
                "load generator reached its in-flight limit 1 after issuing 1/2 requests \
                 (0 completed successfully); first request error: {refusal}"
            )
        );
    }
}
