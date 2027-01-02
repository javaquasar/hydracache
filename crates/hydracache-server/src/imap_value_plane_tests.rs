use std::num::NonZeroU64;
use std::sync::atomic::AtomicBool;

use hydracache::{ClusterCandidate, ClusterControlPlane, TimeObservation};
use hydracache_client_protocol::{
    CasExpectation, ClientRequestEnvelope, CompareValueExpireMode, ConditionalPutCondition,
    LockConsistency,
};
use hydracache_client_transport_axum::{ClientIdentity, ClientSurfaceDispatcher};
use hydracache_cluster_raft::{InMemoryRaftMessageSink, RaftWireMessage};
use raft::prelude::{Message as RaftMessage, MessageType};

use super::*;

const PLAN026_DEAD: hydracache_cluster_chitchat::GenerationDeath =
    hydracache_cluster_chitchat::GenerationDeath {
        heartbeat: 50,
        newest_generation: 1,
        newest_heartbeat: 50,
    };

#[path = "imap_lane_contention_tests.rs"]
pub(super) mod contention;
#[path = "imap_value_epoch_reply_tests.rs"]
pub(super) mod epoch_reply;
#[cfg(feature = "od7-read-trace")]
#[path = "imap_put_path_tests.rs"]
mod put_path_tests;
#[allow(dead_code)]
#[path = "../../hydracache/tests/support/fault_injector.rs"]
mod repair_faults;
#[path = "imap_value_flush_tests.rs"]
mod value_flush;

fn scope() -> ReplicaReadScope {
    ReplicaReadScope::new(
        "tenant".into(),
        Namespace::new("orders").unwrap(),
        NonZeroU64::new(1).unwrap(),
        |key| {
            let [part] = key.segments() else { return None };
            Some(part.as_bytes().to_vec())
        },
    )
}

fn replica(
    local: PartitionMember,
    replication: ReplicationConfig,
    make_scope: fn() -> ReplicaReadScope,
) -> Arc<ValueReplica> {
    Arc::new(
        ValueReplica::with_journal(ValueJournal::temporary(), local, make_scope(), replication)
            .unwrap(),
    )
}

struct PeerTransport {
    raft: Arc<RaftMetadataRuntime>,
    source: PartitionMember,
    replicas: Vec<Arc<ValueReplica>>,
    replica_rafts: Vec<Arc<RaftMetadataRuntime>>,
    corrupt_ack: AtomicBool,
    undecodable_ack: AtomicBool,
    hold: AtomicBool,
    hold_ack: AtomicBool,
    entered: Semaphore,
    release: Semaphore,
    last: Mutex<Option<ReplicaApply>>,
    acks: Mutex<Vec<ReplicaApplyAck>>,
    apply_calls: AtomicU64,
    probe_calls: AtomicU64,
}

impl PeerTransport {
    fn receiver(
        &self,
        target: &PartitionMember,
    ) -> CacheResult<(&ValueReplica, &RaftMetadataRuntime)> {
        self.replicas
            .iter()
            .zip(&self.replica_rafts)
            .find(|(replica, _)| replica.local == *target)
            .map(|(replica, raft)| (replica.as_ref(), raft.as_ref()))
            .ok_or_else(replica_rejected)
    }

    fn prove_from(&self, source: &str, message: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        let (peer, raft) = self.receiver(&message.target)?;
        let snapshot = raft.partition_snapshot().ok_or_else(replica_rejected)?;
        peer.prove_replica(&snapshot, source, message.epoch.value(), message)
    }
}

#[async_trait::async_trait]
impl ReplicaTransport for PeerTransport {
    async fn apply(&self, message: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        self.apply_calls.fetch_add(1, Ordering::Relaxed);
        if self.hold.load(Ordering::Acquire) {
            self.entered.add_permits(1);
            self.release.acquire().await.unwrap().forget();
        }
        let source = message.mutation.owner.node.clone();
        *self.last.lock().unwrap() = Some(message.clone());
        let (peer, raft) = self.receiver(&message.target)?;
        let mut ack = peer.apply_replica(
            &raft.partition_snapshot().unwrap(),
            source.as_str(),
            message.epoch(),
            message,
        )?;
        if self.corrupt_ack.load(Ordering::Acquire) {
            ack.replica.generation = hydracache::ClusterGeneration::new(99);
        }
        if self.hold_ack.load(Ordering::Acquire) {
            self.entered.add_permits(1);
            self.release.acquire().await.unwrap().forget();
        }
        if self.undecodable_ack.swap(false, Ordering::AcqRel) {
            return Err(CacheError::Decode("typed replica ACK missing".into()));
        }
        self.acks.lock().unwrap().push(ack.clone());
        Ok(ack)
    }

    async fn probe(&self, message: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        self.probe_calls.fetch_add(1, Ordering::Relaxed);
        self.prove_from(self.source.node.as_str(), message)
    }
}

struct Fixture {
    dispatcher: Arc<ClientSurfaceDispatcher>,
    transport: Arc<PeerTransport>,
    owner: Arc<ValueReplica>,
    partition: PartitionId,
    backend: Arc<ValueBackend<hydracache_cluster_raft::InMemoryRaftLogStore>>,
    clock: Arc<ManualClock>,
}

#[test]
fn a_scoped_id_cannot_start_an_operation_in_a_different_epoch() {
    let epoch = ClusterEpoch::new(4);
    assert!(new_identity(None, epoch, true));
    assert!(new_identity(Some("opaque"), epoch, false));
    assert!(!new_identity(Some("opaque"), epoch, true));
    assert!(new_identity(Some("w10e:4:nonce"), epoch, true));
    for id in [
        "w10e:3:nonce",
        "w10e:5:nonce",
        "w10e:4:",
        "w10e:4",
        "w10e:invalid:nonce",
    ] {
        assert!(!new_identity(Some(id), epoch, true));
    }
}

#[tokio::test]
async fn forwarded_hc2_write_requires_exact_epoch_generation_principal_and_partition() {
    use crate::config::DistributedHc2Config;
    use crate::imap_hc2_route::{OwnerCall, RoutedValueBackend};
    use serde_json::json;

    let fixture = Fixture::new(1).await;
    let profile = DistributedHc2Config {
        tenant: "tenant".into(),
        client_cert_sha256: "a".repeat(64),
        value_plane: Default::default(),
        chrony: None,
    };
    let principal = profile.principal();
    let backend = RoutedValueBackend::new(fixture.backend.clone(), profile, 1024);
    let snapshot = fixture.backend.raft.partition_snapshot().unwrap();
    let peer = fixture.transport.replicas[0].local.clone();
    let (ns, key) = parts();
    let envelope = ClientRequestEnvelope::new(
        "forward",
        ClientRequest::Put {
            ns,
            key,
            value: b"forwarded".to_vec(),
            ttl_ms: None,
            dimensions: Vec::new(),
        },
    );
    let original = json!({
        "version": 1, "epoch": snapshot.epoch, "target": fixture.owner.local,
        "source": peer, "partition": fixture.partition, "principal": principal,
        "tenant": "tenant", "expires_at_ms": crate::hc2::unix_time_ms() + 2_000, "envelope": envelope
    });
    for (field, invalid) in [
        (
            "epoch",
            json!(ClusterEpoch::new(snapshot.epoch.value() - 1)),
        ),
        (
            "partition",
            json!(PartitionId::new(fixture.partition.value() + 1)),
        ),
        ("source", json!({"node": peer.node, "generation": 999})),
        ("target", json!(peer)),
        ("principal", json!("foreign")),
        ("tenant", json!("foreign")),
        ("expires_at_ms", json!(0)),
        ("version", json!(2)),
    ] {
        let mut bad = original.clone();
        bad[field] = invalid;
        let call: OwnerCall = serde_json::from_value(bad).unwrap();
        assert!(
            backend
                .receive(peer.node.as_str(), snapshot.epoch.value(), call)
                .await
                .outcome
                .is_err(),
            "{field}"
        );
    }
    let call = serde_json::from_value(original.clone()).unwrap();
    assert!(backend
        .receive("unadmitted", snapshot.epoch.value(), call)
        .await
        .outcome
        .is_err());
    assert_eq!(fixture.owner.owner_applies(), 0);
    let call = serde_json::from_value(original).unwrap();
    assert_eq!(
        backend
            .receive(peer.node.as_str(), snapshot.epoch.value(), call)
            .await
            .outcome
            .unwrap(),
        ClientResponse::Stored
    );
    assert_eq!(fixture.version(), 1);
}

#[tokio::test]
async fn promotion_refuses_a_designated_backup_without_the_exact_prefix() {
    let fixture = Fixture::new(1).await;
    let raft = &fixture.backend.raft;
    let epoch = raft.partition_snapshot().unwrap().epoch;
    let first = PartitionValuePrefix {
        partition: fixture.partition,
        epoch,
        version: 1,
        previous: [0; 32],
        digest: [1; 32],
    };
    raft.propose_value_prefix(first).unwrap();
    let designated = &fixture.transport.replicas[0];
    assert!(designated
        .promote(
            raft,
            &fixture.backend.raft_transport,
            fixture.partition,
            vec![fixture.owner.local.clone()]
        )
        .await
        .is_err());
    let snapshot = raft.partition_snapshot().unwrap();
    assert_eq!(snapshot.epoch, epoch);
    assert_eq!(snapshot.value_prefixes[&fixture.partition], first);
    assert!(snapshot.value_promotions.is_empty());
}

#[derive(Default)]
struct ManualClock(Mutex<Option<TimeObservation>>);

impl ClusterTimeAuthority for ManualClock {
    fn observe(&self) -> Option<TimeObservation> {
        *self.0.lock().unwrap()
    }
}

#[test]
fn observation_rejects_unadmitted_error_and_unrepresentable_bounds() {
    assert_eq!(
        TimeObservation {
            now_ms: 100,
            uncertainty_ms: 2
        }
        .bounds(2),
        Some((98, 102))
    );
    for now_ms in [0, u64::MAX] {
        assert_eq!(
            TimeObservation {
                now_ms,
                uncertainty_ms: 2
            }
            .bounds(2),
            None
        );
    }
    assert_eq!(
        TimeObservation {
            now_ms: 100,
            uncertainty_ms: 3
        }
        .bounds(2),
        None
    );
}

#[path = "imap_partition_damage_tests.rs"]
mod partition_damage;
#[path = "imap_partition_recovery_tests.rs"]
mod partition_recovery;

impl Fixture {
    async fn new(backups: usize) -> Self {
        Self::with_scope(backups, scope).await
    }

    async fn with_scope(backups: usize, make_scope: fn() -> ReplicaReadScope) -> Self {
        let raft = Arc::new(RaftMetadataRuntime::single_node("w10c", 1).unwrap());
        for node in ["a", "b", "c"] {
            raft.join_member(ClusterCandidate::member(node))
                .await
                .unwrap();
        }
        let replication = ReplicationConfig {
            replication_factor: backups + 1,
            sync_backups: backups,
            ..ReplicationConfig::local_first()
        };
        let partition = make_scope().locate(b"key".to_vec()).unwrap().0;
        let placement = PartitionTopology::from_snapshot(
            raft.partition_snapshot().unwrap(),
            D2_PARTITION_COUNT,
            replication,
        )
        .unwrap()
        .placement(partition)
        .unwrap();
        let clock = Arc::new(ManualClock::default());
        let owner = Arc::new(
            ValueReplica::with_journal(
                ValueJournal::temporary(),
                placement.primary.clone(),
                make_scope(),
                replication,
            )
            .unwrap()
            .with_clock(Some(ReplicaClock {
                authority: clock.clone(),
                maximum_uncertainty_ms: 10,
            })),
        );
        let replicas = placement
            .backups
            .into_iter()
            .map(|member| replica(member, replication, make_scope))
            .collect();
        Self::assemble(raft, owner, replicas, partition, clock)
    }

    fn assemble(
        raft: Arc<RaftMetadataRuntime>,
        owner: Arc<ValueReplica>,
        replicas: Vec<Arc<ValueReplica>>,
        partition: PartitionId,
        clock: Arc<ManualClock>,
    ) -> Self {
        let replicas = replicas
            .into_iter()
            .map(|replica| (replica, raft.clone()))
            .collect();
        Self::assemble_with_replica_rafts(raft, owner, replicas, partition, clock)
    }

    fn assemble_with_replica_rafts(
        raft: Arc<RaftMetadataRuntime>,
        owner: Arc<ValueReplica>,
        replicas: Vec<(Arc<ValueReplica>, Arc<RaftMetadataRuntime>)>,
        partition: PartitionId,
        clock: Arc<ManualClock>,
    ) -> Self {
        let (replicas, replica_rafts) = replicas.into_iter().unzip();
        let transport = Arc::new(PeerTransport {
            raft: raft.clone(),
            source: owner.local.clone(),
            replicas,
            replica_rafts,
            corrupt_ack: AtomicBool::new(false),
            undecodable_ack: AtomicBool::new(false),
            hold: AtomicBool::new(false),
            hold_ack: AtomicBool::new(false),
            entered: Semaphore::new(0),
            release: Semaphore::new(0),
            last: Mutex::new(None),
            acks: Mutex::new(Vec::new()),
            apply_calls: AtomicU64::new(0),
            probe_calls: AtomicU64::new(0),
        });
        let raft_transport = Arc::new(InMemoryRaftMessageSink::default());
        let read = RaftOwnerReadBackend::new(
            raft.clone(),
            raft_transport.clone(),
            owner.clone(),
            owner.local.clone(),
            D2_PARTITION_COUNT,
            owner.replication,
        );
        let backend = Arc::new(ValueBackend {
            raft,
            raft_transport,
            value_transport: Some(transport.clone()),
            replica: owner.clone(),
            read,
        });
        Self {
            dispatcher: Arc::new(
                ClientSurfaceDispatcher::from_backend(Default::default(), backend.clone()).unwrap(),
            ),
            transport,
            owner,
            partition,
            backend,
            clock,
        }
    }

    fn version(&self) -> u64 {
        self.transport
            .raft
            .partition_snapshot()
            .unwrap()
            .value_prefixes
            .get(&self.partition)
            .map_or(0, |prefix| prefix.version)
    }

    async fn put(&self, value: &[u8], id: &str) -> ClientBackendOutcome {
        let (ns, key) = parts();
        self.dispatcher
            .dispatch_verified_request(
                &identity(),
                ClientRequestEnvelope::new(
                    "put",
                    ClientRequest::Put {
                        ns,
                        key,
                        value: value.to_vec(),
                        ttl_ms: None,
                        dimensions: Vec::new(),
                    },
                )
                .with_idempotency_key(id),
            )
            .await
            .result
    }

    async fn get(&self) -> ClientBackendOutcome {
        let (ns, key) = parts();
        self.dispatcher
            .dispatch_verified_request(
                &identity(),
                ClientRequestEnvelope::new("get", ClientRequest::Get { ns, key }),
            )
            .await
            .result
    }

    async fn command(&self, request: ClientRequest, id: Option<&str>) -> ClientBackendOutcome {
        let mut envelope = ClientRequestEnvelope::new("w10d", request);
        envelope.idempotency_key = id.map(str::to_owned);
        self.dispatcher
            .dispatch_verified_request(&identity(), envelope)
            .await
            .result
    }

    fn time(&self, now_ms: u64, uncertainty_ms: u64) {
        *self.clock.0.lock().unwrap() = Some(TimeObservation {
            now_ms,
            uncertainty_ms,
        });
    }

    async fn pending_ttl(&self) {
        let (ns, key) = parts();
        assert_eq!(
            self.command(
                ClientRequest::Put {
                    ns,
                    key,
                    value: b"ttl".to_vec(),
                    ttl_ms: Some(10),
                    dimensions: Vec::new(),
                },
                None
            )
            .await
            .unwrap(),
            ClientResponse::Stored
        );
    }
}

fn identity() -> ClientIdentity {
    ClientIdentity::new("client", "tenant").unwrap()
}

fn parts() -> (Namespace, StructuredKey) {
    (
        Namespace::new("orders").unwrap(),
        StructuredKey::new(vec!["key".into()]).unwrap(),
    )
}

#[tokio::test]
async fn zero_one_two_backup_profiles_commit_and_replay_one_version() {
    for backups in 0..=2 {
        let fixture = Fixture::new(backups).await;
        assert_eq!(
            fixture.put(b"v", "same").await.unwrap(),
            ClientResponse::Stored
        );
        assert_eq!(
            fixture.put(b"v", "same").await.unwrap(),
            ClientResponse::Stored
        );
        assert_eq!(
            fixture.put(b"different", "same").await.unwrap_err().code,
            ClientErrorCode::Conflict
        );
        assert_eq!(fixture.version(), 1);
        assert_eq!(
            fixture.get().await.unwrap(),
            ClientResponse::Value {
                value: Some(b"v".to_vec())
            }
        );
        for peer in &fixture.transport.replicas {
            assert_eq!(peer.replica_applies(), 1);
        }
    }
}

#[tokio::test]
async fn m2_retired_identity_survives_journal_reopen() {
    let seed = Fixture::new(1).await;
    let directory = tempfile::tempdir().unwrap();
    let open = || {
        let owner = ValueReplica::open(
            directory.path(),
            seed.owner.local.clone(),
            scope(),
            seed.owner.replication,
        )
        .unwrap();
        Fixture::assemble(
            seed.transport.raft.clone(),
            Arc::new(owner),
            seed.transport.replicas.clone(),
            seed.partition,
            seed.clock.clone(),
        )
    };
    let fixture = open();
    let (ns, key) = parts();
    let first = ClientRequest::ConditionalPut {
        ns: ns.clone(),
        key: key.clone(),
        value: b"first".to_vec(),
        ttl_ms: None,
        condition: ConditionalPutCondition::IfAbsent,
    };
    assert_eq!(
        fixture.command(first.clone(), Some("id-0")).await.unwrap(),
        ClientResponse::ConditionalStored { stored: true }
    );
    for id in 1..128 {
        assert_eq!(
            fixture.put(b"latest", &format!("id-{id}")).await.unwrap(),
            ClientResponse::Stored
        );
    }
    // The full window continues to replay its oldest decision before a
    // new outcome is certified.
    assert_eq!(
        fixture.command(first.clone(), Some("id-0")).await.unwrap(),
        ClientResponse::ConditionalStored { stored: true }
    );
    assert_eq!(fixture.version(), 128);
    assert_eq!(
        fixture.put(b"latest", "id-128").await.unwrap(),
        ClientResponse::Stored
    );
    assert_idempotency_retirement(&fixture, &first, 129, b"latest").await;

    let anonymous = ClientRequest::Put {
        ns,
        key,
        value: b"anonymous".to_vec(),
        ttl_ms: None,
        dimensions: Vec::new(),
    };
    assert_eq!(
        fixture.command(anonymous, None).await.unwrap(),
        ClientResponse::Stored
    );
    assert_eq!(fixture.version(), 130);
    drop(fixture);

    let fixture = open();
    assert_idempotency_retirement(&fixture, &first, 130, b"anonymous").await;
}

async fn assert_idempotency_retirement(
    fixture: &Fixture,
    first: &ClientRequest,
    version: u64,
    value: &[u8],
) {
    let snapshot = fixture.transport.raft.partition_snapshot().unwrap();
    let prefix = snapshot.value_prefixes[&fixture.partition];
    assert_eq!(prefix.version, version);
    let journal = &fixture.owner.journal;
    let image = journal
        .audit_image(prefix, |key| {
            fixture
                .owner
                .scope
                .admits_storage_key(key, fixture.partition)
        })
        .unwrap();
    let (_, rows, retained) = image;
    assert_eq!((rows, retained), (1, 128));
    let backup = &fixture.transport.replicas[0];
    let peer = backup.journal.load(fixture.partition).unwrap();
    assert!(peer.identity_retired(Some(prefix), "id-0"));
    assert!(peer.retained(Some(prefix), "id-128").is_some());
    assert_eq!(
        backup
            .journal
            .audit_image(prefix, |key| backup
                .scope
                .admits_storage_key(key, fixture.partition))
            .unwrap(),
        image
    );

    let applies = fixture.owner.owner_applies();
    for _ in 0..2 {
        assert_eq!(
            fixture.command(first.clone(), Some("id-0")).await,
            Err(dedup_expired())
        );
    }
    assert_eq!(fixture.put(b"conflict", "id-0").await, Err(dedup_expired()));
    assert_eq!(
        fixture.put(b"latest", "id-128").await.unwrap(),
        ClientResponse::Stored
    );
    assert_eq!(
        fixture.put(b"conflict", "id-127").await,
        Err(ClientErrorEnvelope::new(
            ClientErrorCode::Conflict,
            false,
            "mutation identity conflict",
        ))
    );
    let latest = fixture.transport.raft.partition_snapshot().unwrap();
    assert_eq!(latest.value_prefixes[&fixture.partition], prefix);
    assert_eq!(fixture.owner.owner_applies(), applies);
    assert_eq!(
        fixture.get().await.unwrap(),
        ClientResponse::Value {
            value: Some(value.to_vec())
        }
    );
}

#[tokio::test]
async fn bad_replica_ack_cannot_certify_a_flushed_record() {
    let fixture = Fixture::new(1).await;
    fixture.transport.corrupt_ack.store(true, Ordering::Release);
    let error = fixture.put(b"pending", "write").await.unwrap_err();
    assert_eq!(error.code, ClientErrorCode::BackendUnavailable);
    assert_eq!(fixture.version(), 0);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 1);
    assert_eq!(
        fixture.get().await.unwrap(),
        ClientResponse::Value { value: None }
    );
    fixture
        .transport
        .corrupt_ack
        .store(false, Ordering::Release);
    assert_eq!(
        fixture.put(b"pending", "write").await.unwrap(),
        ClientResponse::Stored
    );
    assert_eq!(fixture.version(), 1);
}

fn advance_term(raft: &RaftMetadataRuntime) {
    let before = raft.partition_snapshot().unwrap();
    let mut heartbeat = RaftMessage {
        from: 2,
        to: 1,
        term: before.term + 1,
        commit: before.commit_index,
        ..RaftMessage::default()
    };
    heartbeat.set_msg_type(MessageType::MsgHeartbeat);
    raft.step(RaftWireMessage::encode(&heartbeat).unwrap())
        .unwrap();
    let after = raft.partition_snapshot().unwrap();
    assert_eq!(after.term, before.term + 1);
    assert_eq!(after.epoch, before.epoch);
}

#[tokio::test]
async fn owner_flush_allows_raft_progress_but_rejects_a_changed_term_before_replication() {
    let fixture = Fixture::new(1).await;
    assert_eq!(
        fixture.put(b"certified", "prior").await.unwrap(),
        ClientResponse::Stored
    );
    let old_prefix = fixture
        .transport
        .raft
        .partition_snapshot()
        .unwrap()
        .value_prefixes[&fixture.partition];
    let raft = fixture.transport.raft.clone();
    let partition = fixture.partition;
    let (observed, progress) = std::sync::mpsc::channel();
    fixture.owner.journal.before_next_flush(move || {
        std::thread::spawn(move || {
            advance_term(&raft);
            assert_eq!(
                raft.partition_snapshot()
                    .unwrap()
                    .value_prefixes
                    .get(&partition),
                Some(&old_prefix)
            );
            observed.send(()).unwrap();
        });
        progress
            .recv_timeout(Duration::from_secs(2))
            .expect("Raft must progress while owner flush is paused");
        Ok(())
    });

    assert_eq!(fixture.put(b"pending", "second").await, Err(ambiguous()));
    assert_eq!(fixture.version(), 1);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 1);
    fixture.transport.raft.campaign().unwrap();
    assert_eq!(
        fixture.get().await.unwrap(),
        ClientResponse::Value {
            value: Some(b"certified".to_vec())
        }
    );
    assert_eq!(
        fixture.put(b"different", "second").await,
        Err(identity_conflict())
    );
    assert_eq!(
        fixture.put(b"pending", "second").await.unwrap(),
        ClientResponse::Stored
    );
    assert_eq!(fixture.version(), 2);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 2);
}

#[tokio::test]
async fn owner_flush_rechecks_the_epoch_before_sending_to_backup() {
    let fixture = Fixture::new(1).await;
    let raft = fixture.transport.raft.clone();
    let runtime = tokio::runtime::Handle::current();
    let before = raft.partition_snapshot().unwrap().epoch;
    let (observed, progress) = std::sync::mpsc::channel();
    fixture.owner.journal.before_next_flush(move || {
        std::thread::spawn(move || {
            runtime
                .block_on(raft.join_member(ClusterCandidate::member("new-member")))
                .unwrap();
            assert_ne!(raft.partition_snapshot().unwrap().epoch, before);
            observed.send(()).unwrap();
        });
        progress
            .recv_timeout(Duration::from_secs(2))
            .expect("the epoch transition must complete before flush");
        Ok(())
    });
    assert_eq!(fixture.put(b"pending", "first").await, Err(ambiguous()));
    assert_eq!(fixture.version(), 0);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 0);
}

#[tokio::test]
async fn exact_durable_backup_ack_cannot_certify_after_a_term_change() {
    let fixture = Fixture::new(1).await;
    let raft = fixture.transport.raft.clone();
    fixture.transport.replicas[0]
        .journal
        .before_next_flush(move || {
            advance_term(&raft);
            Ok(())
        });

    assert_eq!(fixture.put(b"pending", "write").await, Err(ambiguous()));
    assert_eq!(fixture.owner.owner_applies.load(Ordering::Relaxed), 1);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 1);
    assert_eq!(fixture.version(), 0);
    fixture.transport.raft.campaign().unwrap();
    assert_eq!(
        fixture.get().await.unwrap(),
        ClientResponse::Value { value: None }
    );
    assert_eq!(
        fixture.put(b"pending", "write").await.unwrap(),
        ClientResponse::Stored
    );
    assert_eq!(fixture.version(), 1);
}

#[tokio::test]
async fn failed_owner_flush_keeps_certified_value_and_requires_durable_retry() {
    let fixture = Fixture::new(1).await;
    assert_eq!(
        fixture.put(b"certified", "prior").await.unwrap(),
        ClientResponse::Stored
    );
    fixture
        .owner
        .journal
        .before_next_flush(|| Err(CacheError::Backend("injected journal flush error".into())));

    assert_eq!(fixture.put(b"pending", "second").await, Err(ambiguous()));
    assert_eq!(fixture.version(), 1);
    assert_eq!(fixture.owner.owner_applies.load(Ordering::Relaxed), 1);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 1);
    assert_eq!(
        fixture.get().await.unwrap(),
        ClientResponse::Value {
            value: Some(b"certified".to_vec())
        }
    );
    assert_eq!(
        fixture.put(b"different", "second").await,
        Err(identity_conflict())
    );
    assert_eq!(
        fixture.put(b"pending", "second").await.unwrap(),
        ClientResponse::Stored
    );
    assert_eq!(fixture.version(), 2);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 2);
}

#[tokio::test]
async fn blocked_replica_holds_response_and_cancel_releases_the_owner_lane() {
    let fixture = Arc::new(Fixture::new(1).await);
    fixture.transport.hold.store(true, Ordering::Release);
    let write = tokio::spawn({
        let fixture = fixture.clone();
        async move { fixture.put(b"pending", "write").await }
    });
    tokio::time::timeout(Duration::from_secs(1), fixture.transport.entered.acquire())
        .await
        .unwrap()
        .unwrap()
        .forget();
    assert!(!write.is_finished());
    assert_eq!(fixture.version(), 0);
    assert_eq!(
        fixture.put(b"other", "other").await.unwrap_err().code,
        ClientErrorCode::BackendUnavailable
    );
    write.abort();
    assert!(write.await.unwrap_err().is_cancelled());
    fixture.transport.hold.store(false, Ordering::Release);
    assert_eq!(
        fixture.put(b"pending", "write").await.unwrap(),
        ClientResponse::Stored
    );
    assert_eq!(fixture.owner.store_lookups(), 0);
    assert_eq!(fixture.version(), 1);
}

#[tokio::test]
async fn raft_certificate_without_the_durable_image_refuses_get_before_key_lookup() {
    let fixture = Fixture::new(1).await;
    let raft = &fixture.transport.raft;
    let epoch = raft.partition_snapshot().unwrap().epoch;
    raft.propose_value_prefix(PartitionValuePrefix {
        partition: fixture.partition,
        epoch,
        version: 1,
        previous: [0; 32],
        digest: [7; 32],
    })
    .unwrap();
    assert_eq!(
        fixture.get().await.unwrap_err().code,
        ClientErrorCode::BackendUnavailable
    );
    assert_eq!(fixture.owner.store_lookups(), 0);
}

#[test]
fn journal_rejects_another_scope_or_generation() {
    let journal = ValueJournal::temporary();
    journal.bind_scope("tenant", "orders", 1).unwrap();
    journal.bind_scope("tenant", "orders", 1).unwrap();
    assert!(journal.bind_scope("other", "orders", 1).is_err());
    assert!(journal.bind_scope("tenant", "orders", 2).is_err());
}

#[tokio::test]
async fn ttl_is_computed_once_and_expires_only_after_the_lower_bound() {
    let fixture = Fixture::new(1).await;
    fixture.time(100, 2);
    fixture.pending_ttl().await;
    let late_value = fixture.transport.last.lock().unwrap().clone().unwrap();
    let snapshot = fixture.transport.raft.partition_snapshot().unwrap();
    let cert = snapshot.value_prefixes[&fixture.partition];
    let peer = &fixture.transport.replicas[0];
    let (_, key) = scope().locate(b"key".to_vec()).unwrap();
    let meta = peer.journal.load(fixture.partition).unwrap();
    let record = peer
        .journal
        .read_entry(fixture.partition, &key, &meta, Some(cert))
        .unwrap()
        .unwrap();
    assert_eq!(record.expires_not_before_ms, Some(112));
    assert!(peer.time().is_none());
    let (ns, key) = parts();
    assert!(matches!(
        fixture
            .command(ClientRequest::GetTtl { ns, key }, None)
            .await
            .unwrap(),
        ClientResponse::Ttl {
            state: TtlState::ExpiresIn { ttl_ms: 10 }
        }
    ));

    fixture.time(110, 11);
    assert_eq!(
        fixture.get().await.unwrap_err().code,
        ClientErrorCode::BackendUnavailable
    );
    fixture.backend.expire_batch(&mut None).await;
    assert_eq!(fixture.version(), 1);
    fixture.time(111, 2);
    assert_eq!(
        fixture.get().await.unwrap_err().code,
        ClientErrorCode::BackendUnavailable
    );
    fixture.backend.expire_batch(&mut None).await;
    assert_eq!(fixture.version(), 1);
    fixture.time(114, 2);
    assert_eq!(
        fixture.get().await.unwrap_err().code,
        ClientErrorCode::BackendUnavailable
    );
    fixture.backend.expire_batch(&mut None).await;
    assert_eq!(fixture.version(), 2);
    fixture.time(90, 0);
    assert_eq!(
        fixture.get().await.unwrap(),
        ClientResponse::Value { value: None }
    );
    assert_eq!(peer.replica_applies(), 2);
    let snapshot = fixture.transport.raft.partition_snapshot().unwrap();
    let source = late_value.mutation.owner.node.clone();
    assert!(peer
        .apply_replica(&snapshot, source.as_str(), late_value.epoch(), late_value)
        .is_err());
    assert_eq!(peer.replica_applies(), 2);
}

#[tokio::test]
async fn conditional_ttl_extension_preserves_the_previous_deadline_and_refuses_mismatch() {
    let fixture = Fixture::new(1).await;
    fixture.time(100, 2);
    fixture.pending_ttl().await;
    let (ns, key) = parts();
    let extend = |value: &[u8]| ClientRequest::CompareValueAndExpire {
        ns: ns.clone(),
        key: key.clone(),
        expected_value: value.to_vec(),
        ttl_ms: 5,
        mode: CompareValueExpireMode::AddToRemaining,
    };
    assert_eq!(
        fixture.command(extend(b"wrong"), None).await.unwrap(),
        ClientResponse::CompareValueApplied { applied: false }
    );
    assert_eq!(fixture.version(), 1);
    assert_eq!(
        fixture.command(extend(b"ttl"), None).await.unwrap(),
        ClientResponse::CompareValueApplied { applied: true }
    );
    let ttl = |ns, key| ClientRequest::GetTtl { ns, key };
    assert_eq!(
        fixture
            .command(ttl(ns.clone(), key.clone()), None)
            .await
            .unwrap(),
        ClientResponse::Ttl {
            state: TtlState::ExpiresIn { ttl_ms: 15 }
        }
    );
    assert_eq!(
        fixture
            .command(
                ClientRequest::Expire {
                    ns: ns.clone(),
                    key: key.clone(),
                    ttl_ms: 0
                },
                None
            )
            .await
            .unwrap(),
        ClientResponse::Expiry { applied: true }
    );
    assert_eq!(
        fixture.command(ttl(ns, key), None).await.unwrap(),
        ClientResponse::Ttl {
            state: TtlState::Missing
        }
    );
}

#[tokio::test]
async fn stale_deadline_ticket_cannot_remove_a_persisted_replacement() {
    let fixture = Fixture::new(1).await;
    fixture.time(100, 2);
    fixture.pending_ttl().await;
    fixture.time(103, 2);
    let (ns, key) = parts();
    assert_eq!(
        fixture
            .command(ClientRequest::Persist { ns, key }, None)
            .await
            .unwrap(),
        ClientResponse::Expiry { applied: true }
    );
    fixture.time(150, 2);
    fixture.backend.expire_batch(&mut None).await;
    assert_eq!(fixture.version(), 2);
    assert_eq!(
        fixture.get().await.unwrap(),
        ClientResponse::Value {
            value: Some(b"ttl".to_vec())
        }
    );
}

#[tokio::test]
async fn owner_serializes_if_absent_and_replays_mismatch_without_a_second_decision() {
    let fixture = Fixture::new(1).await;
    let (ns, key) = parts();
    let nx = ClientRequest::ConditionalPut {
        ns: ns.clone(),
        key: key.clone(),
        value: b"first".to_vec(),
        ttl_ms: None,
        condition: ConditionalPutCondition::IfAbsent,
    };
    let (a, b) = tokio::join!(
        fixture.command(nx.clone(), None),
        fixture.command(nx.clone(), None)
    );
    assert_eq!(
        [a, b]
            .into_iter()
            .filter(|res| matches!(res, Ok(ClientResponse::ConditionalStored { stored: true })))
            .count(),
        1
    );
    assert_eq!(fixture.version(), 1);
    assert_eq!(
        fixture.command(nx, None).await.unwrap(),
        ClientResponse::ConditionalStored { stored: false }
    );
    let cas = ClientRequest::CompareAndSet {
        ns: ns.clone(),
        key: key.clone(),
        expected: CasExpectation::Exact(b"later".to_vec()),
        new_value: b"ghost".to_vec(),
        level: LockConsistency::Quorum,
    };
    let mismatch = ClientResponse::CasMismatch {
        current: Some(b"first".to_vec()),
    };
    assert_eq!(
        fixture.command(cas.clone(), Some("cas")).await.unwrap(),
        mismatch
    );
    assert_eq!(
        fixture.get().await.unwrap(),
        ClientResponse::Value {
            value: Some(b"first".to_vec())
        }
    );
    fixture.put(b"later", "overwrite").await.unwrap();
    assert_eq!(fixture.command(cas, Some("cas")).await.unwrap(), mismatch);
    assert_eq!(fixture.version(), 3);
    let replace = ClientRequest::CompareAndSet {
        ns: ns.clone(),
        key: key.clone(),
        expected: CasExpectation::Present,
        new_value: b"replacement".to_vec(),
        level: LockConsistency::Quorum,
    };
    assert_eq!(
        fixture.command(replace, None).await.unwrap(),
        ClientResponse::CasApplied { new_version: 4 }
    );
    assert!(matches!(
        fixture
            .command(
                ClientRequest::RemoveIfValue {
                    ns: ns.clone(),
                    key: key.clone(),
                    expected: b"later".to_vec(),
                    level: LockConsistency::Quorum
                },
                None
            )
            .await
            .unwrap(),
        ClientResponse::CasMismatch { .. }
    ));
    assert_eq!(
        fixture
            .command(
                ClientRequest::RemoveIfValue {
                    ns,
                    key,
                    expected: b"replacement".to_vec(),
                    level: LockConsistency::Quorum
                },
                None
            )
            .await
            .unwrap(),
        ClientResponse::CasApplied { new_version: 5 }
    );
    assert_eq!(
        fixture.get().await.unwrap(),
        ClientResponse::Value { value: None }
    );
}

// Exercise the recipient entry point with live metadata, not just the journal
// cursor. One Raft voter models three data members. A owns P and Q, C has
// their certified backups, and B is an inactive replacement target.
#[tokio::test]
async fn m11_reassigned_partition_stays_fenced_while_recipient_repairs_another() {
    use crate::imap_value_repair::{bytes_digest, RepairManifest, RepairStep, CHUNK_BYTES};
    use hydracache::PartitionReplicaRepair;

    let f = Fixture::new(1).await;
    let raft = &f.transport.raft;
    let a = &f.owner;
    let c = &f.transport.replicas[0];
    let initial = raft.partition_snapshot().unwrap();
    let b = initial
        .members
        .iter()
        .find(|m| m.node_id != a.local.node && m.node_id != c.local.node)
        .unwrap();
    let spare = PartitionMember {
        node: b.node_id.clone(),
        generation: b.generation,
    };
    let dir = tempfile::tempdir().unwrap();
    let reopen_as = |member: &PartitionMember| {
        ValueReplica::with_journal(
            ValueJournal::open(dir.path()).unwrap(),
            member.clone(),
            scope(),
            a.replication,
        )
        .unwrap()
    };
    let reopen = || reopen_as(&spare);
    let p = f.partition;
    let (key, q) = (0..4096)
        .find_map(|i| {
            let key = format!("other-{i}");
            let part = scope().locate(key.as_bytes().to_vec()).unwrap().0;
            let place = a.placement(&initial, part)?;
            (part != p && place.primary == a.local && place.backups == [c.local.clone()])
                .then_some((key, part))
        })
        .unwrap();
    f.put(b"first", "p").await.unwrap();
    f.command(
        ClientRequest::Put {
            ns: parts().0,
            key: StructuredKey::new(vec![key]).unwrap(),
            value: b"second".to_vec(),
            ttl_ms: None,
            dimensions: Vec::new(),
        },
        Some("q"),
    )
    .await
    .unwrap();

    let capture = |source: &ValueReplica, partition, target: &PartitionMember| {
        let s = raft.partition_snapshot().unwrap();
        let place = source.placement(&s, partition).unwrap();
        assert_eq!(place.primary, source.local);
        let required = s.value_prefixes.get(&partition).copied();
        let image = source.journal.export_image(partition, required).unwrap();
        let manifest = RepairManifest {
            plan: PartitionReplicaRepair {
                partition,
                old_epoch: s.epoch,
                new_epoch: ClusterEpoch::new(s.epoch.value() + 1),
                owner: source.local.clone(),
                replaced: place.backups[0].clone(),
                target: target.clone(),
                required,
                snapshot_digest: bytes_digest(&image),
                prior_backups: (!s.value_promotions.contains_key(&partition))
                    .then_some(place.backups),
                wave: None,
            },
            scope: source.repair_scope(),
            image_len: image.len(),
        };
        (manifest, image)
    };
    let send = |target: &ValueReplica, manifest: &RepairManifest, step| {
        target.receive_repair(
            raft,
            manifest.plan.owner.node.as_str(),
            manifest.plan.old_epoch.value(),
            RepairRequest {
                manifest: manifest.clone(),
                step,
            },
        )
    };
    let stage = |target: &ValueReplica, manifest: &RepairManifest, image: &[u8]| {
        assert_eq!(send(target, manifest, RepairStep::Status).unwrap().next, 0);
        for (i, data) in image.chunks(CHUNK_BYTES).enumerate() {
            let ack = send(
                target,
                manifest,
                RepairStep::Chunk {
                    index: i as u32,
                    digest: bytes_digest(data),
                    bytes: data.to_vec(),
                },
            )
            .unwrap();
            assert_eq!(ack.next, i as u32 + 1);
        }
    };
    let (old_p, bytes) = capture(a, p, &spare);
    assert!(old_p.plan.required.is_some());
    {
        let target = reopen();
        stage(&target, &old_p, &bytes);
        target
            .journal
            .before_next_flush(|| Err(repair_error("interrupted P")));
        assert!(send(&target, &old_p, RepairStep::Install)
            .unwrap_err()
            .to_string()
            .contains("interrupted P"));
        assert!(target.journal.load(p).is_err());
    }
    c.promote(raft, &f.backend.raft_transport, p, vec![a.local.clone()])
        .await
        .unwrap();
    // Negative controls only. Reopen the interrupted journal under each
    // active role for P. A valid transfer of an unrelated empty partition
    // cannot displace the cursor while this node is still responsible for P.
    let current = raft.partition_snapshot().unwrap();
    let placed = c.placement(&current, p).unwrap();
    assert_eq!(placed.primary, c.local);
    assert_eq!(placed.backups.as_slice(), std::slice::from_ref(&a.local));
    for local in [&c.local, &a.local] {
        let other = (0..D2_PARTITION_COUNT.get())
            .map(PartitionId::new)
            .find(|part| {
                let place = a.placement(&current, *part).unwrap();
                place.primary != *local && !place.backups.contains(local)
            })
            .unwrap();
        let owner = a.placement(&current, other).unwrap().primary;
        let source = replica(owner, a.replication, scope);
        let (manifest, _) = capture(&source, other, local);
        assert!(manifest.plan.required.is_none());
        let target = reopen_as(local);
        assert!(send(&target, &manifest, RepairStep::Status)
            .unwrap_err()
            .to_string()
            .contains("interrupted snapshot install"));
        assert!(target.journal.load(p).is_err());
        let cursor = target
            .journal
            .receive_admitted_image(
                RepairRequest {
                    manifest: old_p.clone(),
                    step: RepairStep::Status,
                },
                |_| true,
                |_| false,
            )
            .unwrap();
        assert_eq!(cursor.next, old_p.chunks());
        assert!(!cursor.installed);
    }
    let (new_q, q_bytes) = capture(a, q, &spare);
    assert!(new_q.plan.required.is_some());
    assert!(new_q.plan.old_epoch > old_p.plan.old_epoch);
    {
        let target = reopen();
        assert!(target.journal.load(p).is_err());
        assert!(send(&target, &old_p, RepairStep::Install).is_err());
        let mut wrong = new_q.clone();
        wrong.scope[0] ^= 1;
        assert!(send(&target, &wrong, RepairStep::Status).is_err());
        stage(&target, &new_q, &q_bytes);
        assert!(
            send(&target, &new_q, RepairStep::Install)
                .unwrap()
                .installed
        );
        assert!(target.journal.load(p).is_err());
        assert!(send(&target, &old_p, RepairStep::Status).is_err());
    }
    let target = reopen();
    assert!(target.journal.load(p).is_err());
    let (new_p, p_bytes) = capture(c, p, &spare);
    assert_eq!(p_bytes, bytes);
    stage(&target, &new_p, &p_bytes);
    assert!(
        send(&target, &new_p, RepairStep::Install)
            .unwrap()
            .installed
    );
    drop(target);
    let restored = reopen();
    for (manifest, expected) in [(new_p, p_bytes), (new_q, q_bytes)] {
        let plan = manifest.plan;
        assert_eq!(
            restored
                .journal
                .export_image(plan.partition, plan.required)
                .unwrap(),
            expected
        );
    }
}

// Pause on the first key of the validation pass. A fresh ReadIndex and a
// promotion must both make progress before the receiver can start publication.
#[tokio::test]
async fn m12_validation_allows_read_index_but_cannot_publish_across_promotion() {
    promotion_during_install(InstallPause::Validation).await;
}

#[tokio::test]
async fn m12_row_install_allows_read_index_but_cannot_publish_across_promotion() {
    promotion_during_install(InstallPause::Rows).await;
}

#[tokio::test]
async fn m12_durable_install_cannot_acknowledge_a_promotion_in_the_final_flush() {
    promotion_during_install(InstallPause::Publication).await;
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum InstallPause {
    Validation,
    Rows,
    Publication,
}

async fn promotion_during_install(when: InstallPause) {
    use crate::imap_value_repair::{bytes_digest, RepairManifest, RepairStep, CHUNK_BYTES};
    use hydracache::PartitionReplicaRepair;

    let f = Fixture::new(1).await;
    f.put(b"source", "m12").await.unwrap();
    let raft = &f.transport.raft;
    let s = raft.partition_snapshot().unwrap();
    let owner = &f.owner.local;
    let backup = &f.transport.replicas[0].local;
    let spare = s
        .members
        .iter()
        .find(|m| m.node_id != owner.node && m.node_id != backup.node)
        .unwrap();
    let target = replica(
        PartitionMember {
            node: spare.node_id.clone(),
            generation: spare.generation,
        },
        f.owner.replication,
        scope,
    );
    let p = f.partition;
    let required = Some(s.value_prefixes[&p]);
    let bytes = f.owner.journal.export_image(p, required).unwrap();
    let manifest = RepairManifest {
        plan: PartitionReplicaRepair {
            partition: p,
            old_epoch: s.epoch,
            new_epoch: ClusterEpoch::new(s.epoch.value() + 1),
            owner: owner.clone(),
            replaced: backup.clone(),
            target: target.local.clone(),
            required,
            snapshot_digest: bytes_digest(&bytes),
            prior_backups: Some(vec![backup.clone()]),
            wave: None,
        },
        scope: target.repair_scope(),
        image_len: bytes.len(),
    };
    let send = |step| {
        target.receive_repair(
            raft,
            owner.node.as_str(),
            s.epoch.value(),
            RepairRequest {
                manifest: manifest.clone(),
                step,
            },
        )
    };
    send(RepairStep::Status).unwrap();
    for (i, data) in bytes.chunks(CHUNK_BYTES).enumerate() {
        send(RepairStep::Chunk {
            index: i as u32,
            bytes: data.to_vec(),
            digest: bytes_digest(data),
        })
        .unwrap();
    }
    let before = target.journal.export_image(p, None).unwrap();
    {
        let _held = target.lane(p).unwrap().storage.try_lock().unwrap();
        assert!(send(RepairStep::Install)
            .unwrap_err()
            .to_string()
            .contains("recipient lane busy"));
    }
    let (entered, waiting) = tokio::sync::oneshot::channel();
    let (resume, paused) = std::sync::mpsc::channel();
    let worker = {
        let target = target.clone();
        let raft = raft.clone();
        let manifest = manifest.clone();
        tokio::task::spawn_blocking(move || {
            let plan = manifest.plan.clone();
            let mut gate = Some(move || {
                entered.send(()).unwrap();
                paused.recv_timeout(Duration::from_secs(10)).unwrap();
            });
            if when != InstallPause::Validation {
                let pause = gate.take().unwrap();
                let pause_with_result = move || {
                    pause();
                    Ok(())
                };
                if when == InstallPause::Rows {
                    target.journal.before_next_flush(pause_with_result);
                } else {
                    target
                        .journal
                        .before_snapshot_publication_flush(pause_with_result);
                }
            }
            target.receive_repair_at_cut(
                &raft,
                plan.owner.node.as_str(),
                plan.old_epoch.value(),
                RepairRequest {
                    manifest,
                    step: RepairStep::Install,
                },
                || {
                    if let Some(pause) = gate {
                        pause();
                    }
                },
            )
        })
    };
    waiting.await.unwrap();
    if when != InstallPause::Validation {
        assert!(target.journal.load(p).is_err());
        let expected_phase = if when == InstallPause::Rows {
            crate::imap_ops::InstallPhase::WritingRows
        } else {
            crate::imap_ops::InstallPhase::SyncingPublication
        };
        assert!(matches!(
            target.journal.install_observation(),
            crate::imap_ops::InstallObservation::Observed { fenced_count: 1, active: Some(progress), .. }
                if progress.phase == expected_phase
        ));
    }
    assert!(send(RepairStep::Status)
        .unwrap_err()
        .to_string()
        .contains("recipient busy"));
    let (read, messages) = raft.begin_read_index().unwrap();
    assert!(messages.is_empty());
    read.complete()
        .await
        .unwrap()
        .with_snapshot(|snap, idx| assert!(snap.applied_index >= idx.get()))
        .unwrap();
    raft.propose_value_promotion(PartitionPromotion {
        partition: p,
        old_epoch: s.epoch,
        new_epoch: manifest.plan.new_epoch,
        old_owner: owner.clone(),
        new_owner: backup.clone(),
        backups: vec![owner.clone()],
        required,
        wave: None,
    })
    .unwrap();
    let promoted = raft.partition_snapshot().unwrap();
    assert_eq!(promoted.value_promotions[&p].new_owner, *backup);
    resume.send(()).unwrap();
    assert!(worker
        .await
        .unwrap()
        .unwrap_err()
        .to_string()
        .contains("no matching applied cut"));
    match when {
        InstallPause::Validation => {
            assert_eq!(target.journal.export_image(p, None).unwrap(), before);
            assert!(target.journal.export_image(p, required).is_err());
        }
        InstallPause::Rows => {
            assert!(target.journal.load(p).is_err());
            assert!(matches!(
                target.journal.install_observation(),
                crate::imap_ops::InstallObservation::Observed {
                    fenced_count: 1,
                    active: None,
                    ..
                }
            ));
        }
        InstallPause::Publication => {
            assert_eq!(target.journal.export_image(p, required).unwrap(), bytes);
        }
    }
    assert!(send(RepairStep::Status).is_err());
    // The failed authority check must keep the staged or durable receipt intact.
    let receipt = target
        .journal
        .receive_admitted_image(
            RepairRequest {
                manifest: manifest.clone(),
                step: RepairStep::Status,
            },
            |_| true,
            |_| false,
        )
        .unwrap();
    assert_eq!(receipt.installed, when == InstallPause::Publication);
    assert_eq!(receipt.next, manifest.chunks());

    if when == InstallPause::Rows {
        let new_owner = &f.transport.replicas[0];
        let image = new_owner.journal.export_image(p, required).unwrap();
        assert_eq!(image, bytes);
        let next = RepairManifest {
            plan: PartitionReplicaRepair {
                partition: p,
                old_epoch: promoted.epoch,
                new_epoch: ClusterEpoch::new(promoted.epoch.value() + 1),
                owner: new_owner.local.clone(),
                replaced: owner.clone(),
                target: target.local.clone(),
                required,
                snapshot_digest: bytes_digest(&image),
                prior_backups: None,
                wave: None,
            },
            scope: target.repair_scope(),
            image_len: image.len(),
        };
        let send = |step| {
            target.receive_repair(
                raft,
                next.plan.owner.node.as_str(),
                next.plan.old_epoch.value(),
                RepairRequest {
                    manifest: next.clone(),
                    step,
                },
            )
        };
        assert_eq!(send(RepairStep::Status).unwrap().next, 0);
        for (index, data) in image.chunks(CHUNK_BYTES).enumerate() {
            send(RepairStep::Chunk {
                index: index as u32,
                digest: bytes_digest(data),
                bytes: data.to_vec(),
            })
            .unwrap();
        }
        assert!(target.journal.load(p).is_err());
        assert!(send(RepairStep::Install).unwrap().installed);
        assert_eq!(target.journal.export_image(p, required).unwrap(), image);
        assert!(matches!(
            target.journal.install_observation(),
            crate::imap_ops::InstallObservation::Observed {
                fenced_count: 0,
                active: None,
                ..
            }
        ));
    }
}

#[derive(Clone, Copy)]
enum RepairFault {
    None,
    LoseRequest,
    FailFlush,
    LoseReply,
}

struct FaultedRepair {
    raft: Arc<RaftMetadataRuntime>,
    target: Arc<Mutex<Option<ValueReplica>>>,
    network: Mutex<repair_faults::FaultInjector>,
    fault_choices: Vec<hydracache::ClusterNodeId>,
    healed: AtomicBool,
    fired: Arc<[std::sync::atomic::AtomicUsize; 3]>,
}

impl FaultedRepair {
    fn fault(&self, plan: &hydracache::PartitionReplicaRepair) -> RepairFault {
        use repair_faults::Fault;

        if self.healed.load(Ordering::Acquire) {
            return RepairFault::None;
        }
        let mut network = self.network.lock().unwrap();
        if !network.can_deliver(&plan.owner.node, &plan.target.node) {
            return RepairFault::LoseRequest;
        }
        match network.next_fault(&self.fault_choices).unwrap() {
            Fault::Partition { from, .. } => match from.as_str() {
                "drop_request" => RepairFault::LoseRequest,
                "fail_flush" => RepairFault::FailFlush,
                "drop_reply" => RepairFault::LoseReply,
                _ => RepairFault::None,
            },
            _ => unreachable!("the seeded harness generates a partition"),
        }
    }
}

#[async_trait::async_trait]
impl ReplicaTransport for FaultedRepair {
    async fn apply(&self, _: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        Err(replica_rejected())
    }

    async fn probe(&self, _: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        Err(replica_rejected())
    }

    async fn repair(&self, request: RepairRequest) -> CacheResult<RepairReceipt> {
        use crate::imap_value_repair::repair_error;

        let plan = request.manifest.plan.clone();
        let fault = self.fault(&plan);
        if matches!(fault, RepairFault::LoseRequest) {
            self.fired[0].fetch_add(1, Ordering::Relaxed);
            return Err(repair_error("injected lost repair request"));
        }
        let target = self.target.clone();
        let raft = self.raft.clone();
        let fired = self.fired.clone();
        tokio::task::spawn_blocking(move || {
            let target = target.lock().unwrap();
            let target = target.as_ref().expect("target running");
            if matches!(fault, RepairFault::FailFlush) {
                let counter = fired.clone();
                target.journal.before_next_flush(move || {
                    counter[1].fetch_add(1, Ordering::Relaxed);
                    Err(repair_error("injected repair journal flush failure"))
                });
            }
            let receipt = target.receive_repair(
                &raft,
                plan.owner.node.as_str(),
                plan.old_epoch.value(),
                request,
            );
            target.journal.forget_flush_hook();
            let receipt = receipt?;
            if matches!(fault, RepairFault::LoseReply) {
                fired[2].fetch_add(1, Ordering::Relaxed);
                return Err(repair_error("injected lost repair reply"));
            }
            Ok(receipt)
        })
        .await
        .expect("repair recipient worker")
    }
}

#[tokio::test]
async fn replacement_converges_after_lost_messages_disk_errors_and_restarts() {
    use std::sync::atomic::AtomicUsize;

    let fired: Arc<[AtomicUsize; 3]> = Arc::new(std::array::from_fn(|_| AtomicUsize::new(0)));
    let mut healed_seeds = 0;
    let mut restarts = 0;
    for seed in 1..=24u64 {
        let initial_faults = fired.each_ref().map(|count| count.load(Ordering::Relaxed));
        let initial_restarts = restarts;
        let fixture = Fixture::new(1).await;
        fixture.put(b"first", "convergence-start").await.unwrap();
        let raft = &fixture.transport.raft;
        let partition = fixture.partition;
        let replaced = fixture.transport.replicas[0].local.clone();
        let spare = raft
            .partition_snapshot()
            .unwrap()
            .members
            .into_iter()
            .find(|member| {
                member.node_id != fixture.owner.local.node && member.node_id != replaced.node
            })
            .map(|member| PartitionMember {
                node: member.node_id,
                generation: member.generation,
            })
            .unwrap();
        let directory = tempfile::tempdir().unwrap();
        let open = || {
            let started = Instant::now();
            let journal = loop {
                match ValueJournal::open(directory.path()) {
                    Ok(journal) => break journal,
                    Err(error)
                        if error.to_string().contains("could not acquire lock on")
                            && error.to_string().contains("WouldBlock")
                            && started.elapsed() < Duration::from_secs(2) =>
                    {
                        std::thread::sleep(Duration::from_millis(5));
                    }
                    Err(error) => panic!("seed {seed}: reopen target: {error}"),
                }
            };
            ValueReplica::with_journal(journal, spare.clone(), scope(), fixture.owner.replication)
                .unwrap()
        };
        let mut network = repair_faults::FaultInjector::new(seed);
        if seed % 6 == 0 {
            network.partition(fixture.owner.local.node.clone(), spare.node.clone(), false);
        }
        let transport = FaultedRepair {
            raft: raft.clone(),
            target: Arc::new(Mutex::new(Some(open()))),
            network: Mutex::new(network),
            fault_choices: [
                "drop_request",
                "fail_flush",
                "drop_reply",
                "deliver_a",
                "deliver_b",
                "deliver_c",
                "deliver_d",
            ]
            .into_iter()
            .map(Into::into)
            .collect(),
            healed: AtomicBool::new(false),
            fired: fired.clone(),
        };
        let mut complete = None;
        let mut errors = Vec::new();
        for attempt in 1..=14 {
            if attempt == 13 {
                transport.healed.store(true, Ordering::Release);
                healed_seeds += 1;
            }
            let result = tokio::time::timeout(
                Duration::from_secs(10),
                fixture.owner.repair_backup(
                    raft,
                    &fixture.backend.raft_transport,
                    &transport,
                    partition,
                    replaced.clone(),
                    spare.clone(),
                ),
            )
            .await
            .unwrap_or_else(|_| panic!("seed {seed} attempt {attempt}: timed out"));
            match result {
                Ok(_) => {
                    complete = Some(attempt);
                    break;
                }
                Err(error) => errors.push((attempt, error.to_string())),
            }
            let snapshot = raft.partition_snapshot().unwrap();
            assert_eq!(
                fixture
                    .owner
                    .placement(&snapshot, partition)
                    .unwrap()
                    .backups,
                vec![replaced.clone()]
            );
            fixture
                .put(
                    format!("value-{attempt}").as_bytes(),
                    &format!("id-{attempt}"),
                )
                .await
                .unwrap();
            if attempt % 3 == 0 {
                let mut target = transport.target.lock().unwrap();
                drop(target.take());
                *target = Some(open());
                restarts += 1;
            }
        }
        let attempt = complete.unwrap_or_else(|| {
            panic!("seed {seed}: no convergence by attempt 14, failures {errors:?}")
        });
        let snapshot = raft.partition_snapshot().unwrap();
        assert_eq!(
            fixture
                .owner
                .placement(&snapshot, partition)
                .unwrap()
                .backups,
            vec![spare.clone()]
        );
        assert!(fixture.owner.journal.captured_transfer().unwrap().is_none());
        let required = snapshot.value_prefixes.get(&partition).copied();
        let owner_image = fixture
            .owner
            .journal
            .export_image(partition, required)
            .unwrap();
        let mut target = transport.target.lock().unwrap();
        assert_eq!(
            target
                .as_ref()
                .unwrap()
                .journal
                .export_image(partition, required)
                .unwrap(),
            owner_image
        );
        drop(target.take());
        assert_eq!(
            open().journal.export_image(partition, required).unwrap(),
            owner_image
        );
        let seed_faults = fired.each_ref().map(|count| count.load(Ordering::Relaxed));
        eprintln!(
            "repair convergence seed={seed} converged_at={attempt} lost_request={} flush_failure={} lost_reply={} target_reopens={} failures={errors:?}",
            seed_faults[0] - initial_faults[0],
            seed_faults[1] - initial_faults[1],
            seed_faults[2] - initial_faults[2],
            restarts - initial_restarts + 1,
        );
    }
    let fired = fired.each_ref().map(|count| count.load(Ordering::Relaxed));
    eprintln!("repair faults fired: lost_request={} flush_failure={} lost_reply={} target_reopens={} healed_seeds={}", fired[0], fired[1], fired[2], restarts, healed_seeds);
    assert!(fired.into_iter().all(|count| count > 0));
    assert!(restarts > 0);
    assert!((1..24).contains(&healed_seeds));
}
