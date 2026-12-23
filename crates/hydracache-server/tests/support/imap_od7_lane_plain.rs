use super::*;
use hydracache::{PartitionValuePrefix, RaftMetadataCommand};
use hydracache_client_hc2::{CacheValue, ClientError, MutationResult, RetryAdvice};
use hydracache_cluster_raft::{RaftLogStore, RaftMetadataCommandEnvelope, SledRaftLogStore};
use hydracache_server::{IMapReplicaDigest, ADMIN_STATUS_PATH};
use imap_hc2_campaign::{owner_checkpoint, ReplicaCheckpoint};
use raft::Storage;
use serde::Serialize;
use serde_json::{json, Value};
use std::fs::{self, File};
use std::future::Future;
use std::io::Write;
use tokio::io;
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::oneshot;
use tokio::task::JoinSet;
use tokio::time::{sleep, timeout, Instant};

#[allow(dead_code)]
#[path = "../../../hydracache/tests/support/fault_injector.rs"]
mod fault_injector;
use fault_injector::FaultInjector;

const COPIES: [u8; 2] = [0, 1];
const READER: usize = 2;
const FAULT_SEED: u64 = 75_007;
const BEFORE: &[u8] = b"plain-confirmed";
const AFTER: &[u8] = b"plain-response-lost";

struct Evidence {
    events: File,
    started: Instant,
}

impl Evidence {
    fn record(&mut self, event: &str, data: Value) {
        serde_json::to_writer(
            &mut self.events,
            &json!({"event": event, "elapsed_ns": self.started.elapsed().as_nanos(), "data": data}),
        )
        .unwrap();
        writeln!(self.events).unwrap();
        self.events.flush().unwrap();
    }
}

struct Put {
    key: Bytes,
    id: String,
    value: &'static [u8],
}

impl Put {
    fn begin(&self, evidence: &mut Evidence, series: &str, attempt: u8, value: &[u8]) {
        evidence.record(
            "put_started",
            json!({
                "series": series, "id": self.id, "attempt": attempt,
                "key_sha256": sha256_hex(&self.key), "value_sha256": sha256_hex(value),
            }),
        );
    }

    async fn send(
        &self,
        client: &Hc2Client,
        value: &'static [u8],
    ) -> Result<MutationResult, ClientError> {
        client
            .put(
                self.key.clone(),
                Bytes::from_static(value),
                None,
                Some(RequestOptions {
                    timeout: Duration::from_secs(40),
                    idempotency_key: Bytes::copy_from_slice(self.id.as_bytes()),
                }),
            )
            .await
    }

    fn finish(
        &self,
        evidence: &mut Evidence,
        series: &str,
        attempt: u8,
        reply: &Result<MutationResult, ClientError>,
    ) {
        let outcome = match reply {
            Ok(result) => json!({"applied": result.applied}),
            Err(error) => json!({
                "code": format!("{:?}", error.code()), "retry": format!("{:?}", error.retry_advice()),
            }),
        };
        evidence.record(
            "put_finished",
            json!({
                "series": series, "id": self.id, "attempt": attempt, "sdk": outcome,
            }),
        );
    }
}

struct Series {
    name: &'static str,
    partition: u32,
    confirmed: Put,
    lost: Put,
    after_rows: usize,
}

impl Series {
    fn new(cluster: &MemberCluster, epoch: u64, repeated: bool, exclude: Option<u32>) -> Self {
        let name = if repeated {
            "reused_key"
        } else {
            "unique_keys"
        };
        let first = cluster.pick_key(
            COPIES[0].into(),
            Some(COPIES[1].into()),
            |i| format!("od7-plain/{name}/first/{i}").into_bytes(),
            |partition| Some(partition.value()) != exclude,
        );
        let partition = fixture_imap_scope()
            .locate(first.to_vec())
            .unwrap()
            .0
            .value();
        let second = if repeated {
            first.clone()
        } else {
            cluster.pick_key(
                COPIES[0].into(),
                Some(COPIES[1].into()),
                |i| format!("od7-plain/{name}/second/{i}").into_bytes(),
                |candidate| candidate.value() == partition,
            )
        };
        Self {
            name,
            partition,
            confirmed: Put {
                key: first,
                id: format!("w10e:{epoch}:od7-plain-{name}-confirmed"),
                value: BEFORE,
            },
            lost: Put {
                key: second,
                id: format!("w10e:{epoch}:od7-plain-{name}-lost"),
                value: AFTER,
            },
            after_rows: if repeated { 1 } else { 2 },
        }
    }

    async fn read<F>(
        &self,
        mut read: impl FnMut(Bytes) -> F,
        evidence: &mut Evidence,
        phase: &str,
        overwrote: bool,
    ) -> Result<(), &'static str>
    where
        F: Future<Output = Result<Option<CacheValue>, ClientError>>,
    {
        let mut puts = vec![&self.confirmed];
        if overwrote {
            if self.confirmed.key == self.lost.key {
                puts.clear();
            }
            puts.push(&self.lost);
        }
        for put in puts {
            let mut row = json!({
                "series": self.name, "phase": phase, "id": put.id, "attempt": 1,
                "member_slot": READER, "key_sha256": sha256_hex(&put.key),
                "value_sha256": sha256_hex(put.value),
            });
            evidence.record("get_started", row.clone());
            let (confirmed, outcome) = match read(put.key.clone()).await {
                Ok(Some(value)) if value.value == put.value && value.expires_at.is_none() => {
                    (true, json!({"kind": "confirmed"}))
                }
                Ok(Some(value)) => (
                    false,
                    json!({
                        "kind": "unexpected_value_or_expiry", "value_sha256": sha256_hex(&value.value),
                        "has_expiry": value.expires_at.is_some(),
                    }),
                ),
                Ok(None) => (false, json!({"kind": "missing"})),
                Err(error) => (
                    false,
                    json!({
                        "kind": "refused", "code": format!("{:?}", error.code()),
                        "retry": format!("{:?}", error.retry_advice()),
                    }),
                ),
            };
            row["sdk"] = outcome;
            if !confirmed {
                evidence.record("get_failed", row);
                return Err("first GET failed to confirm the expected value");
            }
            evidence.record("get_confirmed", row);
        }
        Ok(())
    }
}

#[tokio::test]
async fn od7_lane_plain_reports_the_first_get_refusal() {
    let scratch = tempfile::tempdir().unwrap();
    let path = scratch.path().join("reads.jsonl");
    let mut evidence = Evidence {
        events: File::create_new(&path).unwrap(),
        started: Instant::now(),
    };
    let make_put = |id: &str| Put {
        id: id.into(),
        key: Bytes::from_static(b"get-refusal"),
        value: BEFORE,
    };
    let series = Series {
        name: "get_refusal",
        partition: 0,
        confirmed: make_put("confirmed"),
        lost: make_put("lost"),
        after_rows: 1,
    };
    let mut attempts = 0;
    let result = series
        .read(
            |_| {
                attempts += 1;
                std::future::ready(if attempts == 1 {
                    Err(ClientError::new(
                        ErrorCode::Unavailable,
                        RetryAdvice::ReconnectIdempotent,
                        "fixture refusal",
                    ))
                } else {
                    Ok(Some(CacheValue {
                        value: Bytes::from_static(BEFORE),
                        expires_at: None,
                    }))
                })
            },
            &mut evidence,
            "regression",
            false,
        )
        .await;
    assert!(result.is_err());
    assert_eq!(attempts, 1);
    let events = fs::read_to_string(path).unwrap();
    let rows: Vec<Value> = events
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    let [start, failure] = rows.as_slice() else {
        panic!("expected one GET and its refusal: {rows:?}")
    };
    assert_eq!(start["event"], "get_started");
    assert_eq!(start["data"]["attempt"], 1);
    assert_eq!(failure["event"], "get_failed");
    assert_eq!(failure["data"]["attempt"], 1);
    assert_eq!(
        failure["data"]["sdk"],
        json!({
            "kind": "refused", "code": "Unavailable", "retry": "ReconnectIdempotent",
        })
    );
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
struct RelayDelivery {
    client_to_daemon: bool,
    daemon_to_client: bool,
}

impl RelayDelivery {
    fn observe(injector: &FaultInjector, daemon: &ClusterNodeId, client: &ClusterNodeId) -> Self {
        Self {
            client_to_daemon: injector.can_deliver(client, daemon),
            daemon_to_client: injector.can_deliver(daemon, client),
        }
    }
}

struct ResponseRelay {
    address: SocketAddr,
    arm: oneshot::Sender<()>,
    partitioned: oneshot::Receiver<RelayDelivery>,
    initial: RelayDelivery,
    tasks: JoinSet<()>,
}

// Let the real SDK complete its mTLS and HC/2 handshake, then discard bytes
// in just the response direction for this one connection.
async fn response_relay(
    server: SocketAddr,
    daemon: ClusterNodeId,
    client_id: ClusterNodeId,
) -> ResponseRelay {
    assert!(server.ip().is_loopback());
    let mut injector = FaultInjector::new(FAULT_SEED);
    let initial = RelayDelivery::observe(&injector, &daemon, &client_id);
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let (arm, armed) = oneshot::channel();
    let (blocked, partitioned) = oneshot::channel();
    let mut tasks = JoinSet::new();
    tasks.spawn(async move {
        let (client, peer) = listener.accept().await.unwrap();
        assert!(peer.ip().is_loopback());
        drop(listener);
        let upstream = TcpStream::connect(server).await.unwrap();
        let (mut client_rx, mut client_tx) = client.into_split();
        let (mut upstream_rx, mut upstream_tx) = upstream.into_split();
        let forward = async {
            io::copy(&mut client_rx, &mut upstream_tx).await.unwrap();
        };
        tokio::pin!(forward);
        tokio::select! {
            result = armed => result.unwrap(),
            result = io::copy(&mut upstream_rx, &mut client_tx) => {
                result.unwrap();
                return;
            }
            () = &mut forward => return,
        }
        injector.partition(daemon.clone(), client_id.clone(), false);
        let delivery = RelayDelivery::observe(&injector, &daemon, &client_id);
        blocked.send(delivery).unwrap();
        if !delivery.client_to_daemon {
            return;
        }
        let respond = async {
            if delivery.daemon_to_client {
                io::copy(&mut upstream_rx, &mut client_tx).await.unwrap();
            } else {
                io::copy(&mut upstream_rx, &mut io::sink()).await.unwrap();
            }
        };
        tokio::select! {
            () = forward => {},
            () = respond => {},
        }
    });
    ResponseRelay {
        address,
        arm,
        partitioned,
        initial,
        tasks,
    }
}

#[derive(Debug, PartialEq, Eq, Serialize)]
struct Authority {
    leader: String,
    term: u64,
    epoch: u64,
    voters: Vec<u64>,
}

async fn authority(http: &reqwest::Client, cluster: &MemberCluster) -> Authority {
    timeout(Duration::from_secs(30), async {
        loop {
            let mut rows = Vec::new();
            for &address in &cluster.spec.addresses[6..9] {
                let status = wait_management_json(http, address, ADMIN_STATUS_PATH, |body| {
                    body["quorum_ok"] == true
                        && body["voters"] == 3
                        && body["members"] == 3
                        && body["leader"].is_string()
                })
                .await;
                let voters: Vec<u64> = serde_json::from_value(status["voter_ids"].clone()).unwrap();
                assert_eq!(voters.len(), 3);
                assert!(voters.windows(2).all(|pair| pair[0] < pair[1]));
                let leader = status["leader"].as_str().unwrap().to_owned();
                assert!(cluster.spec.names.contains(&leader));
                rows.push(Authority {
                    leader,
                    voters,
                    term: status["term"].as_u64().unwrap(),
                    epoch: status["epoch"].as_u64().unwrap(),
                });
            }
            if rows.windows(2).all(|pair| pair[0] == pair[1]) {
                return rows.remove(0);
            }
            sleep(Duration::from_millis(50)).await;
        }
    })
    .await
    .expect("three daemons did not agree on the Raft authority")
}

async fn settled_checkpoint(
    http: &reqwest::Client,
    cluster: &MemberCluster,
    series: &Series,
    version: u64,
    epoch: u64,
) -> ReplicaCheckpoint {
    owner_checkpoint(
        http,
        &cluster.spec,
        COPIES,
        series.partition,
        version,
        epoch,
    )
    .await
}

fn record_checkpoint(
    evidence: &mut Evidence,
    series: &Series,
    phase: &str,
    put: &Put,
    checkpoint: &ReplicaCheckpoint,
    expected_rows: usize,
    expected_outcomes: usize,
) -> PartitionValuePrefix {
    let copies = serde_json::to_value(checkpoint).unwrap();
    let [owner, backup]: [IMapReplicaDigest; 2] =
        serde_json::from_value(copies["digests"].clone()).unwrap();
    assert!(owner.primary && !backup.primary);
    assert_ne!(owner.member.node, backup.member.node);
    assert_eq!(
        (owner.rows, owner.retained_outcomes),
        (expected_rows, expected_outcomes)
    );
    assert_eq!(
        (backup.rows, backup.retained_outcomes),
        (expected_rows, expected_outcomes)
    );
    evidence.record(
        "replica_checkpoint",
        json!({
            "series": series.name, "phase": phase, "id": put.id, "copies": copies,
        }),
    );
    owner.prefix
}

async fn confirm_and_lose(
    http: &reqwest::Client,
    cluster: &MemberCluster,
    pki: &TestPki,
    evidence: &mut Evidence,
    series: &Series,
    epoch: u64,
) -> (ReplicaCheckpoint, [PartitionValuePrefix; 2]) {
    let owner = usize::from(COPIES[0]);
    series
        .confirmed
        .begin(evidence, series.name, 1, series.confirmed.value);
    let confirmed = series
        .confirmed
        .send(&cluster.clients[owner], series.confirmed.value)
        .await;
    series
        .confirmed
        .finish(evidence, series.name, 1, &confirmed);
    assert!(confirmed.unwrap().applied);
    let first = settled_checkpoint(http, cluster, series, 1, epoch).await;
    let first_prefix = record_checkpoint(
        evidence,
        series,
        "after_confirmed_put",
        &series.confirmed,
        &first,
        1,
        1,
    );
    series
        .read(
            |key| cluster.clients[READER].get(key, None),
            evidence,
            "after_confirmed_put",
            false,
        )
        .await
        .expect("independent GET after the confirmed PUT");

    let daemon_id = ClusterNodeId::from(cluster.spec.names[owner].clone());
    let client_id = ClusterNodeId::from(format!("od7-plain-loss-{}", series.name));
    let ResponseRelay {
        address,
        arm,
        partitioned,
        initial,
        mut tasks,
    } = response_relay(
        cluster.spec.addresses[9 + owner],
        daemon_id.clone(),
        client_id.clone(),
    )
    .await;
    assert_eq!(
        initial,
        RelayDelivery {
            client_to_daemon: true,
            daemon_to_client: true
        }
    );
    let mut link = json!({
        "series": series.name, "id": series.lost.id, "seed": FAULT_SEED,
        "daemon": daemon_id, "client": client_id, "step": 1,
        "action": "initial_connectivity", "delivery": initial,
    });
    evidence.record("response_path_configured", link.clone());
    let adapter = GrpcMtlsAdapter::new(
        GrpcMtlsConfig::new(
            format!("https://{address}"),
            "localhost",
            pki.ca.as_bytes(),
            pki.client_cert.as_bytes(),
            pki.client_key.as_bytes(),
        )
        .unwrap(),
    );
    let mut config = ClientConfig::new(client_id.as_str(), "w10i");
    config.connection_generation = 75_100 + u64::from(series.partition);
    config.capabilities = vec![Capability::Data];
    let client = Hc2Client::connect(&adapter, config).await.unwrap();
    arm.send(()).unwrap();
    let partitioned = timeout(Duration::from_secs(5), partitioned)
        .await
        .unwrap()
        .unwrap();
    assert_eq!(
        partitioned,
        RelayDelivery {
            client_to_daemon: true,
            daemon_to_client: false
        }
    );
    link["step"] = json!(2);
    link["action"] = json!("partition");
    link["from"] = json!(daemon_id);
    link["to"] = json!(client_id);
    link["symmetric"] = json!(false);
    link["delivery"] = json!(partitioned);
    evidence.record("response_path_blocked", link.clone());

    series
        .lost
        .begin(evidence, series.name, 1, series.lost.value);
    let request = series.lost.send(&client, series.lost.value);
    tokio::pin!(request);
    let before_restart = tokio::select! {
        result = &mut request => {
            series.lost.finish(evidence, series.name, 1, &result);
            panic!("the original PUT finished before the response path was disconnected: {result:?}");
        }
        checkpoint = settled_checkpoint(http, cluster, series, 2, epoch) => checkpoint,
    };
    let lost_prefix = record_checkpoint(
        evidence,
        series,
        "before_disconnect",
        &series.lost,
        &before_restart,
        series.after_rows,
        2,
    );
    assert_eq!(lost_prefix.previous, first_prefix.digest);
    timeout(Duration::from_secs(5), tasks.shutdown())
        .await
        .unwrap();
    evidence.record(
        "response_path_disconnected",
        json!({
            "series": series.name, "id": series.lost.id, "seed": FAULT_SEED,
            "daemon": daemon_id, "client": client_id, "step": 3, "action": "disconnect",
        }),
    );
    let result = timeout(Duration::from_secs(5), request).await.unwrap();
    series.lost.finish(evidence, series.name, 1, &result);
    let error = result.unwrap_err();
    assert_eq!(error.code(), ErrorCode::Unavailable);
    assert_eq!(error.retry_advice(), RetryAdvice::ReconnectIdempotent);
    assert_eq!(client.metrics().submitted, 1);
    client.close();
    series
        .read(
            |key| cluster.clients[READER].get(key, None),
            evidence,
            "before_restart",
            true,
        )
        .await
        .expect("independent GET before restart");
    (before_restart, [first_prefix, lost_prefix])
}

async fn stop_after_catch_up(http: &reqwest::Client, cluster: &mut MemberCluster) {
    let target = wait_management_json(
        http,
        cluster.spec.addresses[6],
        ADMIN_RAFT_COMPACTION_PATH,
        |body| {
            body["applied_index"]
                .as_u64()
                .is_some_and(|index| index > 0)
        },
    )
    .await["applied_index"]
        .as_u64()
        .unwrap();
    for &admin in &cluster.spec.addresses[7..9] {
        wait_management_json(http, admin, ADMIN_RAFT_COMPACTION_PATH, |body| {
            body["applied_index"]
                .as_u64()
                .is_some_and(|index| index >= target)
        })
        .await;
    }
    for client in cluster.clients.drain(..) {
        client.close();
    }
    for child in &mut cluster.daemons {
        assert!(child.0.try_wait().unwrap().is_none());
        child.0.kill().unwrap();
    }
    for child in &mut cluster.daemons {
        child.0.wait().unwrap();
    }
}

#[derive(Debug, PartialEq, Eq, Serialize)]
struct ValueCommand {
    term: u64,
    index: u64,
    id: String,
    prefix: PartitionValuePrefix,
    sha256: String,
}

fn read_raft(
    cluster: &MemberCluster,
    evidence: &mut Evidence,
    phase: &str,
    expected: &[PartitionValuePrefix],
) -> Vec<ValueCommand> {
    let root = &cluster.spec.root;
    let scratch = tempfile::tempdir_in(root).unwrap();
    let mut reference = None;
    for (slot, member) in cluster.spec.names.iter().enumerate() {
        let path = scratch.path().join(member);
        copy_member_fixture(&root.join(member).join("raft-log"), &path);
        let log = SledRaftLogStore::open(&path).unwrap();
        let committed = log.initial_state().unwrap().hard_state.commit;
        let applied = log.applied_index().unwrap();
        let commands: Vec<ValueCommand> = log
            .retained_entries()
            .unwrap()
            .into_iter()
            .filter_map(|entry| {
                let envelope = RaftMetadataCommandEnvelope::decode(&entry.data).ok()?;
                let RaftMetadataCommand::CommitValuePrefix(prefix) = envelope.command else {
                    return None;
                };
                Some(ValueCommand {
                    term: entry.term,
                    index: entry.index,
                    id: envelope.command_id,
                    prefix,
                    sha256: sha256_hex(&entry.data),
                })
            })
            .collect();
        evidence.record(
            "raft_journal",
            json!({
                "phase": phase, "member_slot": slot, "committed": committed, "applied": applied,
                "commands": commands,
            }),
        );
        assert!(commands
            .iter()
            .all(|command| command.index <= applied && command.index <= committed));
        assert_eq!(
            commands
                .iter()
                .map(|command| command.prefix)
                .collect::<Vec<_>>(),
            expected
        );
        if let Some(first) = &reference {
            assert_eq!(first, &commands);
        } else {
            reference = Some(commands);
        }
    }
    reference.unwrap()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "explicit local three-process OD-7 fixture without od7-read-trace"]
async fn od7_lane_plain_recovery() {
    assert!(w10h_enabled(), "set HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1");
    assert_eq!(
        std::env::var("HYDRACACHE_OD7_LANE_PLAIN").as_deref(),
        Ok("1")
    );
    let output =
        PathBuf::from(std::env::var_os("HYDRACACHE_OD7_RUN_DIR").expect("local evidence path"));
    assert!(
        output.is_absolute() && output.is_dir(),
        "provide a fresh absolute evidence directory"
    );
    assert!(
        fs::read_dir(&output).unwrap().next().is_none(),
        "evidence directory must be empty"
    );
    let _guard = async_daemon_process_guard().await;
    let mut evidence = Evidence {
        events: File::create_new(output.join("plain-events.jsonl")).unwrap(),
        started: Instant::now(),
    };
    let scratch = tempfile::Builder::new()
        .prefix("od7-plain-cluster-")
        .tempdir_in(output.canonicalize().unwrap().parent().unwrap())
        .unwrap();
    let pki = pki();
    let mut cluster = MemberCluster::start_fixture(
        "od7-lane-plain",
        &pki,
        MemberOptions {
            artifact_root: Some(scratch.path().join("members")),
            ..Default::default()
        },
    )
    .await;
    let http = reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(3))
        .build()
        .unwrap();
    let before = authority(&http, &cluster).await;
    evidence.record("cluster_started", json!({
        "authority": before, "pids": cluster.daemons.iter().map(|child| child.0.id()).collect::<Vec<_>>(),
    }));

    let unique = Series::new(&cluster, before.epoch, false, None);
    let reused = Series::new(&cluster, before.epoch, true, Some(unique.partition));
    let series = [unique, reused];
    let mut cuts = Vec::new();
    let mut expected = Vec::new();
    for series in &series {
        let (cut, prefixes) =
            confirm_and_lose(&http, &cluster, &pki, &mut evidence, series, before.epoch).await;
        cuts.push((series, cut));
        expected.extend(prefixes);
    }
    stop_after_catch_up(&http, &mut cluster).await;
    evidence.record(
        "cluster_stopped",
        json!({"phase": "before_restart", "processes": 3}),
    );
    let commands = read_raft(&cluster, &mut evidence, "before_restart", &expected);

    cluster.daemons = (0..3).map(|slot| cluster.spec.spawn(slot)).collect();
    for (slot, adapter) in cluster.adapters.iter().enumerate() {
        wait_imap_readiness(&http, cluster.spec.addresses[6 + slot], "ready").await;
        cluster
            .clients
            .push(connect_w10i_generation(adapter, "w10i", 75_200).await);
    }
    let after = authority(&http, &cluster).await;
    assert_eq!(before.voters, after.voters);
    assert!(after.term > before.term);
    evidence.record("cluster_restarted", json!({
        "authority": after, "pids": cluster.daemons.iter().map(|child| child.0.id()).collect::<Vec<_>>(),
    }));

    for (series, before_restart) in &cuts {
        let recovered = settled_checkpoint(&http, &cluster, series, 2, after.epoch).await;
        before_restart.assert_same_image(&recovered);
        record_checkpoint(
            &mut evidence,
            series,
            "after_restart_before_replay",
            &series.lost,
            &recovered,
            series.after_rows,
            2,
        );
        series
            .read(
                |key| cluster.clients[READER].get(key, None),
                &mut evidence,
                "after_restart_before_replay",
                true,
            )
            .await
            .expect("independent GET after restart and before any replay");
    }
    for (series, before_restart) in cuts {
        let owner = &cluster.clients[usize::from(COPIES[0])];
        for attempt in 2..=3 {
            series
                .lost
                .begin(&mut evidence, series.name, attempt, series.lost.value);
            let replay = series.lost.send(owner, series.lost.value).await;
            series
                .lost
                .finish(&mut evidence, series.name, attempt, &replay);
            assert!(replay.unwrap().applied);
        }
        let different = b"different bytes under the original ID";
        series.lost.begin(&mut evidence, series.name, 4, different);
        let conflict = series.lost.send(owner, different).await;
        series.lost.finish(&mut evidence, series.name, 4, &conflict);
        let error = conflict.unwrap_err();
        assert_eq!(
            (error.code(), error.retry_advice()),
            (ErrorCode::Conflict, RetryAdvice::Never)
        );

        let replayed = settled_checkpoint(&http, &cluster, series, 2, after.epoch).await;
        before_restart.assert_same_image(&replayed);
        record_checkpoint(
            &mut evidence,
            series,
            "after_replay",
            &series.lost,
            &replayed,
            series.after_rows,
            2,
        );
        series
            .read(
                |key| cluster.clients[READER].get(key, None),
                &mut evidence,
                "after_replay",
                true,
            )
            .await
            .expect("independent GET after replay");
    }
    stop_after_catch_up(&http, &mut cluster).await;
    evidence.record(
        "cluster_stopped",
        json!({"phase": "after_replay", "processes": 3}),
    );
    assert_eq!(
        read_raft(&cluster, &mut evidence, "after_replay", &expected),
        commands
    );
    drop(cluster);
    scratch.close().unwrap();

    serde_json::to_writer_pretty(
        File::create_new(output.join("plain-verdict.json")).unwrap(),
        &json!({
            "schema_version": 1, "od7_read_trace": false, "status": "passed", "member_count": 3,
            "response_loss": "client_downlink", "series": ["unique_keys", "reused_key"],
            "response_fault_seed": FAULT_SEED,
            "confirmed_puts": 2, "lost_responses": 2, "exact_replays": 4, "conflicting_replays": 2,
            "raft_value_commands": commands,
        }),
    )
    .unwrap();
}
