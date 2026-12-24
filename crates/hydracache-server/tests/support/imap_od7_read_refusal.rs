use super::*;
use serde::{Deserialize, Serialize};
use std::io::{BufWriter, Write};
use std::sync::Arc;
use tokio::{task::JoinSet, time::Instant};

#[path = "od7_observation_window.rs"]
mod observation_window;
use observation_window::ObservationWindow;

const LEVELS: [usize; 4] = [1, 2, 4, 8];
const SEED: u64 = 75_007;

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "snake_case")]
enum OwnerScope {
    Rotating,
    Leader,
    Follower,
}

impl OwnerScope {
    fn from_env() -> Self {
        match std::env::var("HYDRACACHE_OD7_REFUSAL_OWNER").as_deref() {
            Err(std::env::VarError::NotPresent) | Ok("rotating") => Self::Rotating,
            Ok("leader") => Self::Leader,
            Ok("follower") => Self::Follower,
            other => panic!("unsupported OD-7 refusal owner scope {other:?}"),
        }
    }

    fn owners(self, leader: usize, count: usize) -> Vec<usize> {
        match self {
            Self::Rotating => (0..count).collect(),
            Self::Leader => vec![leader],
            Self::Follower => vec![(leader + 1) % count],
        }
    }
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
pub(super) struct Leader {
    pub(super) node_id: String,
    pub(super) term: u64,
    pub(super) epoch: u64,
}

#[derive(Deserialize)]
struct Overview {
    leader: Option<Leader>,
}

#[derive(Debug, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum Outcome {
    Confirmed,
    Missing,
    WrongValue,
    Refused { code: String, detail: &'static str },
}

#[derive(Serialize)]
struct Sample {
    sequence: usize,
    owner: usize,
    owner_is_raft_leader: Option<bool>,
    started_ns: u64,
    finished_ns: u64,
    outcome: Outcome,
}

#[derive(Serialize)]
struct Cell {
    #[serde(skip_serializing_if = "Option::is_none")]
    observation_window: Option<ObservationWindow>,
    payload_bytes: usize,
    concurrency: usize,
    started_unix_ns: u64,
    elapsed_ns: u64,
    leaders_before: Vec<Option<Leader>>,
    leaders_after: Vec<Option<Leader>>,
    samples: Vec<Sample>,
}

#[derive(Serialize)]
struct Run {
    format_version: u32,
    seed: u64,
    members: Vec<String>,
    owner_scope: OwnerScope,
    cells: Vec<Cell>,
}

pub(super) async fn run(dir: &Path) {
    let _guard = async_daemon_process_guard().await;
    std::fs::create_dir(dir).expect("OD-7 refusal run requires a fresh directory");
    let output = std::fs::File::create_new(dir.join("reads.json")).unwrap();
    let samples = std::env::var("HYDRACACHE_OD7_REFUSAL_SAMPLES")
        .map(|samples| samples.parse::<usize>().unwrap())
        .unwrap_or(400);
    assert!(samples >= LEVELS[LEVELS.len() - 1]);
    let window_guard = std::env::var_os("HYDRACACHE_OD7_WINDOW_GUARD").map(|guard| {
        guard
            .to_str()
            .expect("UTF-8 window guard")
            .parse::<usize>()
            .expect("integer window guard")
    });
    let scope = OwnerScope::from_env();
    let cluster = MemberCluster::start_fixture(
        "od7-read-refusal",
        &pki(),
        MemberOptions {
            artifact_root: Some(dir.join("cluster")),
            minimum_owned_partitions: 8,
            ..Default::default()
        },
    )
    .await;
    let keys = Arc::new(od7_owned_keys(&cluster, SEED));
    let http = reqwest::Client::new();
    let mut cells = Vec::new();
    for payload_bytes in imap_od7::PAYLOADS {
        let payload = Bytes::from(vec![0x5a; payload_bytes]);
        for (client, pool) in cluster.clients.iter().zip(keys.iter()) {
            for key in &pool.point {
                assert!(
                    client
                        .put(key.clone(), payload.clone(), None, None)
                        .await
                        .expect("OD-7 refusal preload")
                        .applied
                );
            }
        }
        for concurrency in LEVELS {
            let before = leaders(&http, &cluster).await;
            let leader = agreed_leader(&before).expect("pre-cell Raft leader must be known");
            let leader_slot = cluster
                .spec
                .names
                .iter()
                .position(|name| *name == leader.node_id)
                .expect("Raft leader must be a fixture member");
            let owners = Arc::new(scope.owners(leader_slot, keys.len()));
            let mut clients = Vec::with_capacity(keys.len());
            for adapter in &cluster.adapters {
                clients.push(connect_w10i(adapter, "w10i").await);
            }
            let clients = Arc::new(clients);
            let started_unix_ns = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos() as u64;
            let started = Instant::now();
            let mut workers = JoinSet::new();
            for worker in 0..concurrency {
                let (keys, clients, owners, payload) = (
                    keys.clone(),
                    clients.clone(),
                    owners.clone(),
                    payload.clone(),
                );
                workers.spawn(async move {
                    let mut rows = Vec::new();
                    for sequence in (worker..samples).step_by(concurrency) {
                        let owner = owners[sequence % owners.len()];
                        let pool = &keys[owner].point;
                        let key = pool[(sequence / owners.len()) % pool.len()].clone();
                        let started_ns = started.elapsed().as_nanos() as u64;
                        let result = clients[owner].get(key, None).await;
                        let finished_ns = started.elapsed().as_nanos() as u64;
                        let outcome = match result {
                            Ok(Some(value)) if value.value == payload => Outcome::Confirmed,
                            Ok(Some(_)) => Outcome::WrongValue,
                            Ok(None) => Outcome::Missing,
                            Err(error) => Outcome::Refused {
                                code: format!("{:?}", error.code()),
                                detail: error.safe_detail(),
                            },
                        };
                        rows.push(Sample {
                            sequence,
                            owner,
                            owner_is_raft_leader: None,
                            started_ns,
                            finished_ns,
                            outcome,
                        });
                    }
                    rows
                });
            }
            let mut rows = Vec::with_capacity(samples);
            while let Some(result) = workers.join_next().await {
                rows.extend(result.unwrap());
            }
            let elapsed_ns = started.elapsed().as_nanos() as u64;
            let after = leaders(&http, &cluster).await;
            let stable_leader = agreed_leader(&after) == Some(leader);
            rows.sort_unstable_by_key(|sample| sample.sequence);
            assert_eq!(rows.len(), samples);
            for (sequence, row) in rows.iter_mut().enumerate() {
                assert_eq!(row.sequence, sequence);
                if stable_leader {
                    row.owner_is_raft_leader = Some(row.owner == leader_slot);
                }
            }
            let refused = rows
                .iter()
                .filter(|row| matches!(row.outcome, Outcome::Refused { .. }))
                .count();
            println!(
                "OD-7 refusal probe bytes={payload_bytes} concurrency={concurrency} requests={samples} refusals={refused}"
            );
            cells.push(Cell {
                observation_window: window_guard.map(|guard| {
                    ObservationWindow::measure(
                        guard,
                        concurrency,
                        rows.iter()
                            .map(|s| (s.sequence, s.started_ns, s.finished_ns)),
                    )
                }),
                payload_bytes,
                concurrency,
                started_unix_ns,
                elapsed_ns,
                leaders_before: before,
                leaders_after: after,
                samples: rows,
            });
        }
    }
    let run = Run {
        format_version: 2,
        seed: SEED,
        members: cluster.spec.names.clone(),
        owner_scope: scope,
        cells,
    };
    let mut output = BufWriter::new(output);
    serde_json::to_writer(&mut output, &run).unwrap();
    output.flush().unwrap();
    assert!(run
        .cells
        .iter()
        .flat_map(|cell| &cell.samples)
        .all(|row| !matches!(row.outcome, Outcome::Missing | Outcome::WrongValue)));
}

pub(super) async fn leaders(
    http: &reqwest::Client,
    cluster: &MemberCluster,
) -> Vec<Option<Leader>> {
    let mut leaders = Vec::new();
    for address in &cluster.spec.addresses[6..9] {
        let status: Overview = http
            .get(format!("http://{address}{ADMIN_CLUSTER_OVERVIEW_PATH}"))
            .send()
            .await
            .unwrap()
            .error_for_status()
            .unwrap()
            .json()
            .await
            .unwrap();
        leaders.push(status.leader);
    }
    leaders
}

pub(super) fn agreed_leader(observations: &[Option<Leader>]) -> Option<&Leader> {
    let leader = observations.first()?.as_ref()?;
    observations
        .iter()
        .all(|observation| observation.as_ref() == Some(leader))
        .then_some(leader)
}

#[test]
fn compares_member_roles_only_with_agreed_raft_authority() {
    let elected = Leader {
        node_id: "leader".into(),
        term: 4,
        epoch: 3,
    };
    let next_term = Leader {
        term: 5,
        ..elected.clone()
    };
    assert_eq!(
        agreed_leader(&[Some(elected.clone()), Some(elected.clone())]),
        Some(&elected)
    );
    assert_eq!(
        agreed_leader(&[Some(elected.clone()), Some(next_term)]),
        None
    );
    assert_eq!(agreed_leader(&[None, Some(elected)]), None);
    assert_eq!(OwnerScope::Rotating.owners(2, 3), [0, 1, 2]);
    assert_eq!(OwnerScope::Leader.owners(2, 3), [2]);
    assert_eq!(OwnerScope::Follower.owners(2, 3), [0]);
}

// The fixed 1500 GET/s reference comes from the prior follower C4 trial.
const PACED_RATES: [u32; 2] = [750, 1200];
const PACED_CAP: usize = 8;

#[derive(Serialize)]
struct PacedSample {
    interval_ns: u64,
    generation: u64,
    scheduled_ns: u64,
    woke_ns: u64,
    admitted_ns: u64,
    finished_ns: u64,
    outcome: Outcome,
}

#[derive(Serialize)]
struct PacedCell {
    repeat: usize,
    nominal_rate: u32,
    streams: usize,
    owner: usize,
    leader: Leader,
    samples: Vec<PacedSample>,
}

fn paced_slot(sequence: usize, streams: usize) -> usize {
    sequence % streams
}

pub(super) async fn run_paced(dir: &Path) {
    let _guard = async_daemon_process_guard().await;
    std::fs::create_dir(dir).expect("paced run requires a fresh directory");
    let samples = std::env::var("HYDRACACHE_OD7_STREAM_SAMPLES")
        .map(|n| n.parse::<usize>().unwrap())
        .unwrap_or(2000);
    assert!(samples >= PACED_CAP);
    let cluster = MemberCluster::start_fixture(
        "od7-hc2-paced",
        &pki(),
        MemberOptions {
            artifact_root: Some(dir.join("cluster")),
            minimum_owned_partitions: 8,
            ..Default::default()
        },
    )
    .await;
    let pool = od7_owned_keys(&cluster, SEED);
    let http = reqwest::Client::new();
    let leader = agreed_leader(&leaders(&http, &cluster).await)
        .unwrap()
        .clone();
    let leader_slot = cluster
        .spec
        .names
        .iter()
        .position(|name| *name == leader.node_id)
        .unwrap();
    let owner = (leader_slot + 1) % pool.len();
    let keys = Arc::new(pool[owner].point.clone());
    let value = Bytes::from_static(&[0x5a; 128]);
    for key in keys.iter() {
        assert!(
            cluster.clients[owner]
                .put(key.clone(), value.clone(), None, None)
                .await
                .unwrap()
                .applied
        );
    }
    let mut cells = Vec::new();
    let mut generation = 1_u64 << 32;
    for (repeat, order) in [[1, 4], [4, 1]].into_iter().enumerate() {
        for nominal_rate in PACED_RATES {
            let interval = Duration::from_secs_f64(1.0 / f64::from(nominal_rate));
            for streams in order {
                let mut clients = Vec::new();
                for _ in 0..streams {
                    generation += 1;
                    clients.push((
                        generation,
                        connect_w10i_generation(&cluster.adapters[owner], "w10i", generation).await,
                    ));
                }
                assert_eq!(
                    agreed_leader(&leaders(&http, &cluster).await),
                    Some(&leader)
                );
                let admitted = Arc::new(tokio::sync::Semaphore::new(PACED_CAP));
                let origin = Instant::now() + Duration::from_millis(10);
                let mut workers = JoinSet::new();
                for sequence in 0..samples {
                    let scheduled = origin + interval * u32::try_from(sequence).unwrap();
                    tokio::time::sleep_until(scheduled).await;
                    let woke = Instant::now();
                    let permit = Arc::clone(&admitted).acquire_owned().await.unwrap();
                    let admitted_at = Instant::now();
                    let (stream_generation, client) =
                        clients[paced_slot(sequence, streams)].clone();
                    let key = keys[sequence % keys.len()].clone();
                    let value = value.clone();
                    workers.spawn(async move {
                        let _permit = permit;
                        let outcome = match client.get(key, None).await {
                            Ok(Some(found)) if found.value == value => Outcome::Confirmed,
                            Ok(Some(_)) => Outcome::WrongValue,
                            Ok(None) => Outcome::Missing,
                            Err(error) => Outcome::Refused {
                                code: format!("{:?}", error.code()),
                                detail: error.safe_detail(),
                            },
                        };
                        PacedSample {
                            interval_ns: interval.as_nanos() as u64,
                            generation: stream_generation,
                            scheduled_ns: (scheduled - origin).as_nanos() as u64,
                            woke_ns: (woke - origin).as_nanos() as u64,
                            admitted_ns: (admitted_at - origin).as_nanos() as u64,
                            finished_ns: origin.elapsed().as_nanos() as u64,
                            outcome,
                        }
                    });
                }
                let mut rows = Vec::with_capacity(samples);
                while let Some(result) = workers.join_next().await {
                    rows.push(result.unwrap());
                }
                assert_eq!(rows.len(), samples);
                rows.sort_unstable_by_key(|sample| sample.scheduled_ns);
                assert_eq!(
                    agreed_leader(&leaders(&http, &cluster).await),
                    Some(&leader)
                );
                println!("OD-7 paced repeat={repeat} rate={nominal_rate} streams={streams} samples={samples}");
                cells.push(PacedCell {
                    repeat,
                    nominal_rate,
                    streams,
                    owner,
                    leader: leader.clone(),
                    samples: rows,
                });
            }
        }
    }
    let output = std::fs::File::create_new(dir.join("paced.json")).unwrap();
    let mut writer = BufWriter::new(output);
    serde_json::to_writer(&mut writer, &cells).unwrap();
    writer.flush().unwrap();
    assert!(cells
        .iter()
        .flat_map(|cell| &cell.samples)
        .all(|sample| matches!(sample.outcome, Outcome::Confirmed | Outcome::Refused { .. })));
}

#[test]
fn paced_schedule_balances_the_same_slots_across_streams() {
    assert_eq!(
        (0..8).map(|n| paced_slot(n, 1)).collect::<Vec<_>>(),
        vec![0; 8]
    );
    assert_eq!(
        (0..8).map(|n| paced_slot(n, 4)).collect::<Vec<_>>(),
        [0, 1, 2, 3, 0, 1, 2, 3]
    );
}
