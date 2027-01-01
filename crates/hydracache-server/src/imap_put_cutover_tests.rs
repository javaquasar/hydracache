//! Ownership moves and late v1 controls around an unfinished PUT.
//!
//! Voter 2 hosts the original owner `a`, voter 3 hosts its backup `b` and voter 1
//! leads and hosts `c`. Every node decides from its own applied metadata.
use futures_util::FutureExt;
use std::future::Future;
use std::pin::Pin;
use std::sync::{OnceLock, Weak};

use hydracache::{
    ClusterNodeId, ClusterReplicationStrategy, PartitionPromotion, PartitionReplicaRepair,
    PrimaryRebalanceCommand, PrimaryRebalanceWave, PrimaryTransferTask,
};
use hydracache_cluster_raft::InMemoryRaftLogStore;
use hydracache_cluster_testkit::RuntimeRaftCluster;
use hydracache_cluster_transport_axum::{
    ClusterMessageHandler, ClusterOpaqueMessage, ClusterRoute,
};
use tokio::sync::mpsc::UnboundedReceiver;
use tokio::sync::Notify;

use super::route_fixture::Group;
use super::*;
use crate::grid_host::{plan026_raft_handler, raft_node_id, GridDriveDiagnostics};
use crate::imap_hc2_route::OwnerReply;
use crate::imap_owner_read::initial_put_read_index_tests::record_requests;
use crate::imap_value_repair::{RepairReceipt, RepairRequest, ReplicaReady};

type Raft = Arc<RaftMetadataRuntime<InMemoryRaftLogStore>>;
type Route = RoutedValueBackend<InMemoryRaftLogStore>;
type Reply = Pin<Box<dyn Future<Output = ClientBackendOutcome>>>;

/// The value transport of one node. It keeps the exact bytes of forwarded requests.
struct Link {
    source: PartitionMember,
    pair: Arc<PeerTransport>,
    spare: (Raft, Arc<ValueReplica>),
    remote: OnceLock<Weak<Route>>,
    calls: Mutex<Vec<Vec<u8>>>,
    lose_calls: AtomicBool,
    hold_replies: AtomicBool,
    answered: Semaphore,
    release: Semaphore,
}

#[async_trait::async_trait]
impl ReplicaTransport for Link {
    async fn apply(&self, request: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        let (raft, spare) = &self.spare;
        if request.target != spare.local {
            return self.pair.apply(request).await;
        }
        let view = raft.partition_snapshot().unwrap();
        spare.apply_replica(&view, self.source.node.as_str(), request.epoch(), request)
    }

    async fn probe(&self, request: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        let (raft, replica) = if request.target == self.spare.1.local {
            (&self.spare.0, &self.spare.1)
        } else {
            (&self.pair.raft, &self.pair.replicas[0])
        };
        let view = raft.partition_snapshot().unwrap();
        replica.prove_replica(
            &view,
            self.source.node.as_str(),
            request.epoch.value(),
            request,
        )
    }

    async fn repair(&self, request: RepairRequest) -> CacheResult<RepairReceipt> {
        let (raft, spare) = &self.spare;
        let epoch = request.manifest.plan.old_epoch.value();
        spare.receive_repair(raft, self.source.node.as_str(), epoch, request)
    }

    async fn check_candidate(&self, request: ReplicaReady) -> CacheResult<ReplicaReady> {
        assert_eq!(request.candidate, self.spare.1.local);
        Ok(request)
    }

    async fn call_owner(
        &self,
        request: &OwnerCall,
        _deadline: Option<tokio::time::Instant>,
    ) -> Result<OwnerReply, OwnerCallError> {
        let bytes = serde_json::to_vec(request).unwrap();
        self.calls.lock().unwrap().push(bytes.clone());
        if self.lose_calls.load(Ordering::Acquire) {
            return Err(transport_unavailable().into());
        }
        let route = self.remote.get().unwrap().upgrade().unwrap();
        let call: OwnerCall = serde_json::from_slice(&bytes).unwrap();
        let epoch = call.epoch.value();
        let reply = route.receive(self.source.node.as_str(), epoch, call).await;
        if self.hold_replies.load(Ordering::Acquire) {
            self.answered.add_permits(1);
            self.release.acquire().await.unwrap().forget();
        }
        Ok(reply)
    }
}

struct Node {
    raft: Raft,
    replica: Arc<ValueReplica>,
    link: Arc<Link>,
    sink: Arc<dyn RaftMessageSink>,
    routed: Arc<Route>,
    dispatcher: Arc<ClientSurfaceDispatcher>,
    messages: UnboundedReceiver<RaftWireMessage>,
}

impl Node {
    fn new(
        raft: Raft,
        replica: Arc<ValueReplica>,
        pair: Arc<PeerTransport>,
        spare: (Raft, Arc<ValueReplica>),
    ) -> Self {
        let link = Arc::new(Link {
            source: replica.local.clone(),
            pair,
            spare,
            remote: OnceLock::new(),
            calls: Mutex::new(Vec::new()),
            lose_calls: AtomicBool::new(false),
            hold_replies: AtomicBool::new(false),
            answered: Semaphore::new(0),
            release: Semaphore::new(0),
        });
        let (sink, messages) = record_requests();
        let read = RaftOwnerReadBackend::new(
            raft.clone(),
            sink.clone(),
            replica.clone(),
            replica.local.clone(),
            D2_PARTITION_COUNT,
            replica.replication,
        );
        let backend = Arc::new(ValueBackend {
            raft: raft.clone(),
            raft_transport: sink.clone(),
            value_transport: Some(link.clone()),
            replica: replica.clone(),
            read,
        });
        let routed = Arc::new(RoutedValueBackend::new(backend, deadline_profile(), 1024));
        let dispatcher = Arc::new(
            ClientSurfaceDispatcher::from_backend(Default::default(), routed.clone()).unwrap(),
        );
        Self {
            raft,
            replica,
            link,
            sink,
            routed,
            dispatcher,
            messages,
        }
    }

    fn request(&self, request: ClientRequest) -> Reply {
        let dispatcher = self.dispatcher.clone();
        Box::pin(async move {
            let profile = deadline_profile();
            let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
            dispatcher
                .dispatch_verified_request(&identity, ClientRequestEnvelope::new("cut", request))
                .await
                .result
        })
    }

    fn get(&self) -> Reply {
        let (ns, key) = parts();
        self.request(ClientRequest::Get { ns, key })
    }

    /// Deliver a captured call while its own wall-clock expiry still holds.
    fn receive(&self, source: &PartitionMember, bytes: &[u8]) -> Reply {
        let expiry = serde_json::from_slice::<serde_json::Value>(bytes).unwrap()["expires_at_ms"]
            .as_u64()
            .unwrap();
        assert!(
            crate::hc2::unix_time_ms() < expiry,
            "the captured call expired before delivery"
        );
        let call: OwnerCall = serde_json::from_slice(bytes).unwrap();
        let (routed, source) = (self.routed.clone(), source.node.as_str().to_owned());
        Box::pin(async move {
            let epoch = call.epoch.value();
            routed.receive(&source, epoch, call).await.outcome
        })
    }
}

fn found(value: &[u8]) -> ClientBackendOutcome {
    Ok(ClientResponse::Value {
        value: Some(value.to_vec()),
    })
}

/// Check the certified row. A repaired backup has the image but not its older events.
fn assert_image(replica: &ValueReplica, prefix: PartitionValuePrefix, value: &[u8]) -> [u8; 32] {
    let (namespace, key) = parts();
    let (_, key) = replica.scope.route_key("tenant", &namespace, &key).unwrap();
    let partition = prefix.partition;
    let meta = replica.journal.load(partition).unwrap();
    let entry = replica
        .journal
        .read_entry(partition, &key, &meta, Some(prefix))
        .unwrap()
        .unwrap();
    assert_eq!(entry.record.version, prefix.version);
    assert_eq!(entry.value(), Some(value));
    let (digest, rows, _) = replica
        .journal
        .audit_image(prefix, |key| {
            replica.scope.admits_storage_key(key, partition)
        })
        .unwrap();
    assert_eq!(rows, 1);
    digest
}

fn open_at(
    path: &Path,
) -> impl FnMut(PartitionMember, ReplicationConfig) -> Arc<ValueReplica> + '_ {
    move |member, replication| {
        let volume = path.join(member.node.as_str());
        for _ in 0..100 {
            match ValueJournal::open(&volume) {
                Ok(journal) => {
                    return Arc::new(
                        ValueReplica::with_journal(journal, member, scope(), replication).unwrap(),
                    )
                }
                // A dropped sled database releases its file lock in the background.
                Err(error) if error.to_string().contains("could not acquire lock") => {
                    std::thread::sleep(Duration::from_millis(10));
                }
                Err(error) => panic!("open value journal: {error}"),
            }
        }
        panic!("value journal stayed locked");
    }
}

struct Cutover {
    cluster: RuntimeRaftCluster,
    a: Node,
    b: Node,
    c: Arc<ValueReplica>,
    partition: PartitionId,
    unrelated: PartitionId,
    /// Raft messages that `a` sent through its transport.
    sent_by_a: Vec<MessageType>,
    /// Proposals kept off the wire while a caller waits for its decision.
    held: Option<Vec<RaftWireMessage>>,
    dir: tempfile::TempDir,
}

impl Cutover {
    async fn new() -> Self {
        let dir = tempfile::tempdir().unwrap();
        let group = Group::with_replicas(open_at(dir.path())).await;
        let owner = group.fixture.owner.local.clone();
        let mut test = Self::from_group(group, &owner, dir);
        let seed = test.a.request(put(b"seed"));
        assert_eq!(test.run(seed).await, Ok(ClientResponse::Stored));
        test
    }

    /// `a` is the original owner even after the group reopens with moved roles.
    fn from_group(group: Group, a: &PartitionMember, dir: tempfile::TempDir) -> Self {
        let Group {
            cluster,
            fixture,
            unrelated,
            ..
        } = group;
        let mut pair = [fixture.owner.clone(), fixture.transport.replicas[0].clone()];
        if pair[0].local != *a {
            pair.reverse();
        }
        assert_eq!(pair[0].local, *a);
        let members = cluster.node(1).partition_snapshot().unwrap().members;
        let spare = members
            .into_iter()
            .map(|member| PartitionMember {
                node: member.node_id,
                generation: member.generation,
            })
            .find(|member| pair.iter().all(|replica| replica.local.node != member.node))
            .unwrap();
        let spare = open_at(dir.path())(spare, pair[0].replication);
        let node = |own: usize, voters: [u64; 2]| {
            let peers = Fixture::assemble(
                cluster.node(voters[1]),
                pair[own].clone(),
                vec![pair[1 - own].clone()],
                fixture.partition,
                Arc::new(ManualClock::default()),
            );
            Node::new(
                cluster.node(voters[0]),
                pair[own].clone(),
                peers.transport.clone(),
                (cluster.node(1), spare.clone()),
            )
        };
        let (a, b) = (node(0, [2, 3]), node(1, [3, 2]));
        assert!(a.link.remote.set(Arc::downgrade(&b.routed)).is_ok());
        assert!(b.link.remote.set(Arc::downgrade(&a.routed)).is_ok());
        Self {
            a,
            b,
            c: spare,
            partition: fixture.partition,
            unrelated,
            cluster,
            sent_by_a: Vec::new(),
            held: None,
            dir,
        }
    }

    /// Move the applied log of every voter into a snapshot. Later commands form its tail.
    fn compact(&self) -> u64 {
        let applied = self.assert_same_views().applied_index;
        for voter in 1..=3 {
            let index = self.cluster.compact_applied_log_to_snapshot(voter).unwrap();
            assert_eq!(index, applied);
        }
        applied
    }

    /// Drop every runtime and value replica, then rebuild them from their stores.
    fn restart(self) -> Self {
        let Self {
            mut cluster,
            a,
            b,
            c,
            partition,
            unrelated,
            dir,
            ..
        } = self;
        let owner = a.replica.local.clone();
        drop((a, b, c));
        let before = cluster.node(1).partition_snapshot().unwrap();
        for id in 1..=3 {
            let live = cluster.node(id).partition_snapshot().unwrap();
            cluster.restart_node(id).unwrap();
            // Replay alone restores the metadata, before any election or message.
            let replayed = cluster.node(id).partition_snapshot().unwrap();
            assert_eq!(replayed.epoch, live.epoch);
            assert_eq!(replayed.members, live.members);
            assert_eq!(replayed.value_prefixes, live.value_prefixes);
            assert_eq!(replayed.value_promotions, live.value_promotions);
            assert_eq!(replayed.value_repairs, live.value_repairs);
            assert_eq!(replayed.primary_rebalance, live.primary_rebalance);
        }
        cluster.campaign(1);
        cluster.tick_node(1);
        assert!(cluster.node(1).partition_snapshot().unwrap().term > before.term);
        let group = Group::attach(cluster, partition, unrelated, open_at(dir.path()));
        Self::from_group(group, &owner, dir)
    }

    fn apply(&mut self, packets: impl IntoIterator<Item = RaftWireMessage>) {
        self.cluster.drain_until_idle(packets);
        self.cluster.tick_node(1);
    }

    /// Poll the operation and deliver what both owners send meanwhile.
    async fn run<T>(&mut self, operation: impl Future<Output = T>) -> T {
        tokio::pin!(operation);
        loop {
            let message = tokio::select! {
                biased;
                result = &mut operation => return result,
                Some(message) = self.a.messages.recv() => {
                    self.sent_by_a.push(message.decode().unwrap().get_msg_type());
                    message
                }
                Some(message) = self.b.messages.recv() => message,
            };
            let proposal = message.decode().unwrap().get_msg_type() == MessageType::MsgPropose;
            if let Some(held) = self.held.as_mut().filter(|_| proposal) {
                held.push(message);
                continue;
            }
            self.apply([message]);
        }
    }

    fn view(&self, voter: u64) -> RaftPartitionSnapshot {
        self.cluster.node(voter).partition_snapshot().unwrap()
    }

    fn certificate(&self, voter: u64) -> PartitionValuePrefix {
        self.view(voter).value_prefixes[&self.partition]
    }

    fn assert_same_views(&self) -> RaftPartitionSnapshot {
        let view = self.view(1);
        assert_eq!(view.applied_index, view.commit_index);
        for voter in [2, 3] {
            assert_eq!(self.view(voter), view);
        }
        view
    }

    /// Stop a PUT on `a` after both durable copies, with its proposal still unsent.
    async fn hold_put(&mut self, value: &[u8]) -> HeldPut {
        let reply = self.a.request(put(value));
        self.hold_reply(reply).await
    }

    async fn hold_reply(&mut self, mut reply: Reply) -> HeldPut {
        let prior = self.certificate(1);
        let installs = (
            self.a.replica.owner_applies(),
            self.b.replica.replica_applies(),
        );
        let (mut proposed, release) = self.a.replica.reply_checkpoint.pause();
        let prefix = self
            .run(async {
                tokio::select! {
                    early = &mut reply => panic!("the PUT finished early: {early:?}"),
                    prefix = &mut proposed => prefix.unwrap(),
                }
            })
            .await;
        assert_eq!(
            (prefix.version, prefix.previous),
            (prior.version + 1, prior.digest)
        );
        assert_eq!(
            (
                self.a.replica.owner_applies(),
                self.b.replica.replica_applies()
            ),
            (installs.0 + 1, installs.1 + 1)
        );
        let [packet]: [_; 1] = self.a.raft.take_outbound_messages().try_into().unwrap();
        assert_eq!(
            packet.decode().unwrap().get_msg_type(),
            MessageType::MsgPropose
        );
        assert_eq!(self.certificate(1), prior);
        HeldPut {
            prior,
            prefix,
            packet,
            reply,
            release,
        }
    }

    /// Returns the join packet, so that a test can deliver it again.
    async fn join(&mut self, node: &ClusterNodeId, generation: u64) -> RaftWireMessage {
        let raft = self.cluster.node(3);
        let candidate =
            ClusterCandidate::member(node.as_str()).generation(ClusterGeneration::new(generation));
        let join = raft.join_member(candidate);
        tokio::pin!(join);
        assert!(futures_util::poll!(join.as_mut()).is_pending());
        let [packet]: [_; 1] = raft.take_outbound_messages().try_into().unwrap();
        self.apply([packet.clone()]);
        join.await.unwrap();
        packet
    }

    async fn leave(&mut self, node: &ClusterNodeId) {
        let raft = self.cluster.node(3);
        let leave = raft.leave(node, ClusterGeneration::new(1));
        tokio::pin!(leave);
        assert!(futures_util::poll!(leave.as_mut()).is_pending());
        self.apply(raft.take_outbound_messages());
        leave.await.unwrap();
    }

    async fn promote_b(&mut self) -> PartitionPromotion {
        let (raft, sink, replica) = (
            self.b.raft.clone(),
            self.b.sink.clone(),
            self.b.replica.clone(),
        );
        let (partition, backup) = (self.partition, self.a.replica.local.clone());
        self.run(async move { replica.promote(&raft, &sink, partition, vec![backup]).await })
            .await
            .unwrap()
    }

    async fn recover_to_b(&mut self) {
        let (raft, sink, replica, link) = (
            self.b.raft.clone(),
            self.b.sink.clone(),
            self.b.replica.clone(),
            self.b.link.clone(),
        );
        let targets = [(self.partition, replica.local.clone())];
        self.run(async move {
            let request = primary::PrimaryWaveRequest {
                targets: &targets,
                epoch: None,
                recovery: true,
                #[cfg(feature = "od7-read-trace")]
                origin: "plan020",
            };
            replica
                .submit_primary_wave(&raft, &sink, request)
                .await
                .unwrap();
            replica
                .drive_primary_wave(&raft, &sink, link.as_ref())
                .await
                .unwrap();
        })
        .await;
        let wave = self.view(1).primary_rebalance.unwrap();
        assert!(wave.tasks[0].recovery);
        assert_eq!((wave.completed, wave.cancelled), (1, false));
    }

    /// Encode a command as a proposal from voter 3 without delivering it.
    fn packet(&self, command: impl FnOnce(&Raft) -> CacheResult<()>) -> RaftWireMessage {
        let raft = self.cluster.node(3);
        command(&raft).unwrap();
        let [packet]: [_; 1] = raft.take_outbound_messages().try_into().unwrap();
        packet
    }

    /// Open a wave with the scope that the server uses for its own controls.
    fn open_wave(&mut self, partition: PartitionId, target: Option<PartitionMember>) {
        let view = self.view(1);
        let roles = self.a.replica.placement(&view, partition).unwrap();
        let command = PrimaryRebalanceCommand::Start {
            id: ClusterEpoch::new(view.epoch.value() + 1),
            scope: self.a.replica.repair_scope(),
            sync_backups: 1,
            tasks: vec![PrimaryTransferTask {
                partition,
                source: roles.primary,
                target: target.unwrap_or_else(|| roles.backups[0].clone()),
                recovery: false,
            }],
        };
        let packet = self.packet(|raft| raft.propose_primary_rebalance(command));
        self.apply([packet]);
        assert_eq!(self.view(1).epoch.value(), view.epoch.value() + 1);
    }

    fn plan026_two_task_wave(&mut self, seed_second: bool) -> PrimaryRebalanceWave {
        let view = self.view(1);
        let tasks = [self.partition, self.unrelated].map(|partition| {
            let roles = self.a.replica.placement(&view, partition).unwrap();
            let target = if seed_second && partition == self.unrelated {
                let spare = view
                    .members
                    .iter()
                    .find(|m| m.node_id != roles.primary.node && m.node_id != roles.backups[0].node)
                    .unwrap();
                PartitionMember {
                    node: spare.node_id.clone(),
                    generation: spare.generation,
                }
            } else {
                roles.backups[0].clone()
            };
            PrimaryTransferTask {
                partition,
                source: roles.primary,
                target,
                recovery: false,
            }
        });
        let id = ClusterEpoch::new(view.epoch.value() + 1);
        let scope = self.a.replica.repair_scope();
        let packet = self.packet(|raft| {
            raft.propose_primary_rebalance(PrimaryRebalanceCommand::Start {
                id,
                scope,
                sync_backups: 1,
                tasks: tasks.to_vec(),
            })
        });
        self.apply([packet]);
        let wave = self.view(1).primary_rebalance.unwrap();
        assert_eq!(wave.id, id);
        wave
    }

    async fn plan026_recover_on(&mut self, backup_is_a: bool, failed: ClusterNodeId) {
        let backup = if backup_is_a { &self.a } else { &self.b };
        let (raft, sink, replica, link) = (
            backup.raft.clone(),
            backup.sink.clone(),
            backup.replica.clone(),
            backup.link.clone(),
        );
        self.run(async move {
            replica
                .recover_failed_primaries(
                    &raft,
                    &sink,
                    link.as_ref(),
                    &mut BackupObservations::default(),
                    RebalanceHealth {
                        failed: [failed].into(),
                        ..Default::default()
                    },
                )
                .await?;
            replica
                .drive_primary_wave(&raft, &sink, link.as_ref())
                .await
        })
        .await
        .unwrap();
    }

    fn plan026_observer(&self, wave: &PrimaryRebalanceWave) -> ValueReplica {
        let view = self.view(1);
        let source = &wave.head().unwrap().source;
        let local = view
            .members
            .iter()
            .find(|member| member.node_id != source.node || member.generation != source.generation)
            .map(|member| PartitionMember {
                node: member.node_id.clone(),
                generation: member.generation,
            })
            .unwrap();
        self.plan026_observer_on(&view, local)
    }

    fn plan026_observer_on(
        &self,
        view: &RaftPartitionSnapshot,
        local: PartitionMember,
    ) -> ValueReplica {
        let members = view
            .members
            .iter()
            .map(|member| PartitionMember {
                node: member.node_id.clone(),
                generation: member.generation,
            })
            .collect();
        let ops = Arc::new(IMapOps::new(Default::default()));
        ops.record_compatible(view, members);
        ValueReplica::with_journal(
            ValueJournal::temporary(),
            local,
            scope(),
            self.a.replica.replication,
        )
        .unwrap()
        .with_operations(Some(ops))
    }

    /// Capture an owner call from `b` to `a`. The client sees an unknown outcome.
    async fn capture_call(&mut self, value: &[u8]) -> Vec<u8> {
        self.b.link.lose_calls.store(true, Ordering::Release);
        let request = self.b.request(put(value));
        assert!(self.run(request).await.is_err());
        self.b.link.lose_calls.store(false, Ordering::Release);
        self.b.link.calls.lock().unwrap().pop().unwrap()
    }

    fn assert_history(&self, prefix: PartitionValuePrefix, values: &[&[u8]]) {
        assert_eq!(
            self.a.replica.assert_put_history(prefix, values),
            self.b.replica.assert_put_history(prefix, values)
        );
    }
}

struct HeldPut {
    prior: PartitionValuePrefix,
    prefix: PartitionValuePrefix,
    packet: RaftWireMessage,
    reply: Reply,
    release: oneshot::Sender<()>,
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum Transfer {
    Standalone,
    Recovery,
    RecoveryAfterLeave,
}

/// Certify a PUT, move the partition while `a` is cut off, then let `a` reply.
/// Returns with `a` still isolated, plus a call that `b` sent it before the move.
async fn historical_reply(
    transfer: Transfer,
    compact: bool,
) -> (Cutover, PartitionValuePrefix, Vec<u8>) {
    let mut test = Cutover::new().await;
    if transfer == Transfer::RecoveryAfterLeave {
        // Pin the pair, so that the departure cannot recompute the placement.
        test.promote_b().await;
        let (raft, sink, replica) = (
            test.a.raft.clone(),
            test.a.sink.clone(),
            test.a.replica.clone(),
        );
        let (partition, backup) = (test.partition, test.b.replica.local.clone());
        test.run(async move { replica.promote(&raft, &sink, partition, vec![backup]).await })
            .await
            .unwrap();
    }
    let boundary = if compact { test.compact() } else { 0 };
    let call = test.capture_call(b"late").await;
    let HeldPut {
        prefix,
        packet,
        reply,
        release,
        ..
    } = test.hold_put(b"two").await;
    test.apply([packet]);
    let certified = test.assert_same_views();
    assert!(certified.applied_index > boundary);
    assert_eq!(certified.value_prefixes[&test.partition], prefix);
    assert_eq!(certified.epoch, prefix.epoch);

    test.cluster.filters().isolate(2, [1, 3]);
    match transfer {
        Transfer::Standalone => {
            assert_eq!(test.promote_b().await.required, Some(prefix));
        }
        Transfer::Recovery => test.recover_to_b().await,
        Transfer::RecoveryAfterLeave => {
            let node = test.a.replica.local.node.clone();
            test.leave(&node).await;
            test.recover_to_b().await;
        }
    }
    for voter in [1, 3] {
        let view = test.view(voter);
        let promotion = &view.value_promotions[&test.partition];
        assert_eq!(promotion.new_owner, test.b.replica.local);
        assert_eq!(
            promotion.backups,
            std::slice::from_ref(&test.a.replica.local)
        );
        assert_eq!(promotion.required, Some(prefix));
        assert_eq!(view.value_prefixes[&test.partition], prefix);
        assert!(view.epoch > prefix.epoch);
    }
    assert_eq!(test.view(2), certified);

    let read = test.b.get();
    assert_eq!(test.run(read).await, found(b"two"), "{transfer:?}");
    release.send(()).unwrap();
    assert_eq!(
        test.run(reply).await,
        Ok(ClientResponse::Stored),
        "{transfer:?}"
    );
    assert_eq!(test.view(2), certified);
    test.assert_history(prefix, &[b"seed", b"two"]);
    (test, prefix, call)
}

async fn finish_historical_reply(transfer: Transfer) {
    for compact in [false, true] {
        let (mut test, prefix, _) = historical_reply(transfer, compact).await;
        if transfer == Transfer::RecoveryAfterLeave {
            // The only synchronous backup is gone, so the new owner cannot acknowledge.
            let write = test.b.request(put(b"unprotected"));
            assert_eq!(test.run(write).await, Err(before_apply()));
            assert_eq!(test.certificate(1), prefix);
        }
        test.cluster.filters().recover();
        test.cluster.tick_node(1);
        let live = test.assert_same_views();
        let mut test = test.restart();
        let restored = test.assert_same_views();
        assert_eq!(restored.epoch, live.epoch);
        assert_eq!(restored.members, live.members);
        assert_eq!(restored.value_promotions, live.value_promotions);
        assert_eq!(test.certificate(1), prefix);
        let read = test.b.get();
        assert_eq!(test.run(read).await, found(b"two"));
        test.assert_history(prefix, &[b"seed", b"two"]);
    }
}

#[tokio::test(start_paused = true)]
async fn plan020_historical_reply_after_fresh_proof() {
    for owner_sees_promotion in [false, true] {
        let mut test = Cutover::new().await;
        let HeldPut {
            prefix,
            packet,
            mut reply,
            release,
            ..
        } = test.hold_put(b"two").await;
        test.apply([packet]);
        test.open_wave(test.unrelated, None);
        let wave = test.view(1).primary_rebalance.unwrap();
        let cancel = test.packet(|raft| {
            raft.propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                id: wave.id,
                at_epoch: wave.id,
            })
        });
        test.apply([cancel]);
        let confirmed = test.assert_same_views();
        assert_eq!(confirmed.epoch.value(), prefix.epoch.value() + 2);
        release.send(()).unwrap();
        let proof = tokio::select! {
            result = &mut reply => panic!("reply before fresh proof: {result:?}"),
            message = test.a.messages.recv() => message.unwrap(),
        };
        let read = proof.decode().unwrap();
        assert_eq!(read.get_msg_type(), MessageType::MsgReadIndex);
        assert_eq!(read.entries[0].data.len(), 16);
        test.apply([proof]);
        let owner = test.a.replica.clone();
        let backup = test.b.replica.local.clone();
        let lane = owner.lane(prefix.partition).unwrap();
        let storage = lane.storage.try_lock().unwrap();
        let mut cx = std::task::Context::from_waker(std::task::Waker::noop());
        assert!(reply.as_mut().poll(&mut cx).is_pending());
        assert!(lane.storage.queued.notified().now_or_never().is_some());
        if !owner_sees_promotion {
            test.cluster.filters().isolate(2, [1, 3]);
        }
        let handoff = test.packet(|raft| {
            raft.propose_value_promotion(PartitionPromotion {
                partition: prefix.partition,
                old_epoch: confirmed.epoch,
                new_epoch: ClusterEpoch::new(confirmed.epoch.value() + 1),
                old_owner: owner.local.clone(),
                new_owner: backup,
                backups: vec![owner.local.clone()],
                required: Some(prefix),
                wave: None,
            })
        });
        test.apply([handoff]);
        drop(storage);
        for voter in [1, 3] {
            assert_eq!(
                test.view(voter).value_promotions[&prefix.partition].required,
                Some(prefix)
            );
        }
        assert_eq!(
            test.view(2)
                .value_promotions
                .contains_key(&prefix.partition),
            owner_sees_promotion,
        );
        let expected = if owner_sees_promotion {
            Err(ambiguous())
        } else {
            Ok(ClientResponse::Stored)
        };
        assert_eq!(test.run(reply).await, expected);
        test.assert_history(prefix, &[b"seed", b"two"]);
        let read = test.b.get();
        assert_eq!(test.run(read).await, found(b"two"));
        eprintln!("historical owner_applied_transfer={owner_sees_promotion} P={prefix:?} proof_epoch={:?}", confirmed.epoch);
    }
}

#[tokio::test(start_paused = true)]
async fn plan020_old_owner_reports_previously_certified_put() {
    finish_historical_reply(Transfer::Standalone).await;
}

#[tokio::test(start_paused = true)]
async fn plan020_old_owner_after_recovery_promotion() {
    for transfer in [Transfer::Recovery, Transfer::RecoveryAfterLeave] {
        finish_historical_reply(transfer).await;
    }
}

/// `b` forwards the PUT, becomes the owner, and commits the next value before the
/// old owner's answer to the forwarded PUT reaches its client.
#[tokio::test(start_paused = true)]
async fn plan020_historical_reply_arrives_after_the_next_put() {
    let mut test = Cutover::new().await;
    let link = test.b.link.clone();
    link.hold_replies.store(true, Ordering::Release);
    let forwarded = test.b.request(put(b"two"));
    let HeldPut {
        prefix,
        packet,
        mut reply,
        release,
        ..
    } = test.hold_reply(forwarded).await;
    test.apply([packet]);
    test.cluster.filters().isolate(2, [1, 3]);
    test.promote_b().await;
    release.send(()).unwrap();
    test.run(async {
        tokio::select! {
            early = &mut reply => panic!("the held answer reached the client: {early:?}"),
            answered = link.answered.acquire() => answered.unwrap().forget(),
        }
    })
    .await;
    // The old owner decided before it could see its replacement.
    assert_eq!(test.view(2).epoch, prefix.epoch);
    test.cluster.filters().recover();
    test.cluster.tick_node(1);

    let write = test.b.request(put(b"three"));
    assert_eq!(test.run(write).await, Ok(ClientResponse::Stored));
    let read = test.b.get();
    assert_eq!(test.run(read).await, found(b"three"));
    let next = test.certificate(1);
    assert_eq!((next.version, next.previous), (3, prefix.digest));
    link.release.add_permits(1);
    assert_eq!(test.run(reply).await, Ok(ClientResponse::Stored));
    assert_eq!(test.certificate(1), next);
    test.assert_history(next, &[b"seed", b"two", b"three"]);
}

#[tokio::test(start_paused = true)]
async fn plan020_old_owner_cannot_certify_after_cutover() {
    for (certified, seen) in [(false, true), (true, true), (false, false), (true, false)] {
        let mut test = Cutover::new().await;
        let started = Instant::now();
        let HeldPut {
            prior,
            prefix,
            packet,
            reply,
            release,
        } = test.hold_put(b"two").await;
        let mut late = Some(packet);
        if certified {
            test.apply(late.take());
        }
        let expected = if certified { prefix } else { prior };
        test.cluster.filters().isolate(2, [1, 3]);
        assert_eq!(test.promote_b().await.required, Some(expected));
        if seen {
            test.cluster.filters().recover();
            test.apply(late.take());
            assert!(test.view(2).epoch > prefix.epoch);
        } else {
            tokio::time::advance(WRITE_WAIT).await;
            assert_eq!(test.view(2).epoch, prefix.epoch);
        }
        release.send(()).unwrap();
        assert_eq!(
            test.run(reply).await,
            Err(ambiguous()),
            "certified={certified} seen={seen}"
        );
        // With a visible move the refusal comes before the deadline.
        assert_eq!(started.elapsed() < WRITE_WAIT, seen);
        test.cluster.filters().recover();
        test.apply(late);
        test.assert_same_views();
        assert_eq!(test.certificate(1), expected);
        let value: &[u8] = if certified { b"two" } else { b"seed" };
        let read = test.b.get();
        assert_eq!(test.run(read).await, found(value));

        // The new owner continues from the certified image, not from the stale one.
        let write = test.b.request(put(b"next"));
        assert_eq!(test.run(write).await, Ok(ClientResponse::Stored));
        let next = test.certificate(1);
        assert_eq!(next.previous, expected.digest);
        let history: &[&[u8]] = if certified {
            &[b"seed", b"two", b"next"]
        } else {
            &[b"seed", b"next"]
        };
        test.assert_history(next, history);
    }
}

#[tokio::test(start_paused = true)]
async fn plan020_isolated_former_owner_rejects_new_operations() {
    let (mut test, prefix, call) = historical_reply(Transfer::Standalone, false).await;
    let source = test.b.replica.local.clone();
    let installs = test.a.replica.owner_applies();
    test.sent_by_a.clear();
    for operation in [
        test.a.receive(&source, &call),
        test.a.get(),
        test.a.request(put(b"new")),
    ] {
        let sent = test.sent_by_a.len();
        assert!(test.run(operation).await.is_err());
        // The refusal came from the missing quorum, not from an earlier check.
        assert!(test.sent_by_a.len() > sent);
    }
    assert!(test
        .sent_by_a
        .iter()
        .all(|kind| *kind == MessageType::MsgReadIndex));
    assert!(test.a.raft.take_outbound_messages().is_empty());

    test.cluster.filters().recover();
    test.cluster.tick_node(1);
    let sent = test.sent_by_a.len();
    let late = test.a.receive(&source, &call);
    assert!(test.run(late).await.is_err());
    assert_eq!(test.sent_by_a.len(), sent);
    assert_eq!(test.a.replica.owner_applies(), installs);
    assert_eq!(test.certificate(1), prefix);

    let write = test.b.request(put(b"three"));
    assert_eq!(test.run(write).await, Ok(ClientResponse::Stored));
    let read = test.b.get();
    assert_eq!(test.run(read).await, found(b"three"));
    test.assert_history(test.certificate(1), &[b"seed", b"two", b"three"]);
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum Late {
    StartOwn,
    StartOther,
    Cancel,
    Promote,
    PromoteInWave,
    Replace,
    ReplaceInWave,
}

impl Late {
    const ALL: [Self; 7] = [
        Self::StartOwn,
        Self::StartOther,
        Self::Cancel,
        Self::Promote,
        Self::PromoteInWave,
        Self::Replace,
        Self::ReplaceInWave,
    ];

    fn moves_partition(self) -> bool {
        !matches!(self, Self::StartOwn | Self::StartOther | Self::Cancel)
    }
}

impl Cutover {
    /// Open the wave that the control needs, so that the PUT runs in its epoch.
    fn prepare(&mut self, kind: Late) {
        match kind {
            Late::Cancel => self.open_wave(self.unrelated, None),
            Late::PromoteInWave => self.open_wave(self.partition, None),
            Late::ReplaceInWave => self.open_wave(self.partition, Some(self.c.local.clone())),
            _ => {}
        }
    }

    /// Run the server operation that issues this control.
    async fn issue(&mut self, kind: Late) -> CacheResult<()> {
        let node = if kind == Late::Promote {
            &self.b
        } else {
            &self.a
        };
        let (raft, sink, replica, link) = (
            node.raft.clone(),
            node.sink.clone(),
            node.replica.clone(),
            node.link.clone(),
        );
        let partition = if kind == Late::StartOther {
            self.unrelated
        } else {
            self.partition
        };
        let view = self.view(1);
        let roles = replica.placement(&view, partition).unwrap();
        let (primary, backup) = (roles.primary, roles.backups[0].clone());
        let spare = self.c.local.clone();
        self.run(async move {
            match kind {
                Late::StartOwn | Late::StartOther => replica
                    .start_primary_wave(&raft, &sink, &[(partition, backup)])
                    .await
                    .map(drop),
                Late::Cancel => replica
                    .cancel_primary_wave(&raft, &sink, view.primary_rebalance.unwrap().id)
                    .await
                    .map(drop),
                Late::Promote => replica
                    .promote(&raft, &sink, partition, vec![primary])
                    .await
                    .map(drop),
                Late::Replace => replica
                    .repair_backup(&raft, &sink, link.as_ref(), partition, backup, spare)
                    .await
                    .map(drop),
                Late::PromoteInWave | Late::ReplaceInWave => {
                    replica
                        .drive_primary_wave(&raft, &sink, link.as_ref())
                        .await
                }
            }
        })
        .await
    }

    /// Issue the control, lose its proposal on the wire and let the caller time out.
    /// The timeout also frees the writer, so that a PUT can start afterwards.
    async fn delay(&mut self, kind: Late) -> RaftWireMessage {
        let before = self.assert_same_views();
        self.held = Some(Vec::new());
        let error = self.issue(kind).await.unwrap_err().to_string();
        let lost = match kind {
            Late::StartOwn | Late::StartOther | Late::Cancel => "primary wave decision timed out",
            Late::Promote => "promotion has no confirmed result",
            Late::PromoteInWave => "final primary handoff timed out",
            Late::Replace | Late::ReplaceInWave => "final replica cut timed out",
        };
        assert!(error.contains(lost), "{kind:?}: {error}");
        let [packet]: [_; 1] = self.held.take().unwrap().try_into().unwrap();
        assert_eq!(self.assert_same_views(), before);
        packet
    }

    /// Check both partitions against the placement that the command must leave.
    fn check_roles(&self, kind: Late, moved: bool, context: &str) {
        let (a, b) = (&self.a.replica.local, &self.b.replica.local);
        let (owner, backup) = match kind {
            Late::Promote | Late::PromoteInWave if moved => (b, a),
            Late::Replace | Late::ReplaceInWave if moved => (a, &self.c.local),
            _ => (a, b),
        };
        let view = self.view(1);
        let place = |partition| {
            let roles = self.a.replica.placement(&view, partition).unwrap();
            (roles.primary, roles.backups)
        };
        assert_eq!(
            place(self.partition),
            (owner.clone(), vec![backup.clone()]),
            "{context}"
        );
        // No command here touches the other partition, so its rank order stays.
        let natural = hydracache::RendezvousClusterOwnership
            .replicas_for_key(
                &format!("partition-{}", self.unrelated.value()),
                &view.members,
                2,
            )
            .unwrap();
        let (owner, backups) = place(self.unrelated);
        assert_eq!(owner.node, natural.primary, "{context}");
        assert_eq!(backups.len(), 1);
        assert_eq!(backups[0].node, natural.backups[0], "{context}");
    }

    /// Build the wave that an effective command must leave, without reading its result.
    fn expected_wave(
        &self,
        kind: Late,
        before: &RaftPartitionSnapshot,
    ) -> Option<PrimaryRebalanceWave> {
        let partition = match kind {
            Late::StartOwn => self.partition,
            Late::StartOther => self.unrelated,
            _ => {
                return before
                    .primary_rebalance
                    .clone()
                    .map(|wave| PrimaryRebalanceWave {
                        cancelled: kind == Late::Cancel,
                        completed: usize::from(kind == Late::PromoteInWave),
                        ..wave
                    })
            }
        };
        let roles = self.a.replica.placement(before, partition).unwrap();
        Some(PrimaryRebalanceWave {
            id: ClusterEpoch::new(before.epoch.value() + 1),
            scope: self.a.replica.repair_scope(),
            sync_backups: 1,
            tasks: vec![PrimaryTransferTask {
                partition,
                source: roles.primary,
                target: roles.backups[0].clone(),
                recovery: false,
            }],
            completed: 0,
            cancelled: false,
        })
    }
}

async fn late_control(kind: Late, put_first: bool) {
    let mut test = Cutover::new().await;
    test.prepare(kind);
    let before = test.assert_same_views();
    let control = test.delay(kind).await;
    let HeldPut {
        prior,
        prefix,
        packet,
        reply,
        release,
    } = test.hold_put(b"two").await;
    let context = format!("{kind:?} put_first={put_first}");
    // A transfer is bound to the certificate that its proposer saw.
    let effective = !(put_first && kind.moves_partition());
    let certificate = if put_first { prefix } else { prior };
    let wave = test.expected_wave(kind, &before);
    let packets = if put_first {
        [packet, control]
    } else {
        [control, packet]
    };
    for (step, packet) in packets.into_iter().enumerate() {
        test.apply([packet]);
        let view = test.assert_same_views();
        let context = format!("{context} step={step}");
        let moved = effective && (step == 1 || !put_first);
        assert_eq!(view.applied_index, before.applied_index + step as u64 + 1);
        assert_eq!(
            view.epoch.value(),
            before.epoch.value() + u64::from(moved),
            "{context}"
        );
        assert_eq!(test.certificate(1), certificate, "{context}");
        test.check_roles(kind, moved, &context);
        let expected = if moved {
            &wave
        } else {
            &before.primary_rebalance
        };
        assert_eq!(&view.primary_rebalance, expected, "{context}");
    }

    release.send(()).unwrap();
    let continued = !put_first && matches!(kind, Late::StartOther | Late::Cancel);
    let expected = if continued
        || (put_first && (!effective || matches!(kind, Late::StartOther | Late::Cancel)))
    {
        Ok(ClientResponse::Stored)
    } else {
        Err(ambiguous())
    };
    assert_eq!(test.run(reply).await, expected, "{context}");
    if continued {
        let certified = test.certificate(1);
        assert_eq!(
            (certified.version, certified.previous),
            (prefix.version, prefix.previous)
        );
        assert_eq!(certified.epoch, test.view(1).epoch);
    }
    let moved_to_b = matches!(kind, Late::Promote | Late::PromoteInWave) && effective;
    let read = if moved_to_b {
        test.b.get()
    } else {
        test.a.get()
    };
    let value: &[u8] = if put_first || continued {
        b"two"
    } else {
        b"seed"
    };
    assert_eq!(test.run(read).await, found(value), "{context}");
    if effective && matches!(kind, Late::Replace | Late::ReplaceInWave) {
        // The new backup already holds the image that the command certified.
        assert_image(&test.c, prior, b"seed");
    }
}

#[tokio::test(start_paused = true)]
async fn plan020_delayed_controls_against_put() {
    for kind in Late::ALL {
        for put_first in [true, false] {
            late_control(kind, put_first).await;
        }
    }
}

/// A transfer issued after the reply carries the new certificate to its recipient.
#[tokio::test(start_paused = true)]
async fn plan020_transfer_after_put_moves_its_certificate() {
    for kind in Late::ALL.into_iter().filter(|kind| kind.moves_partition()) {
        let mut test = Cutover::new().await;
        test.prepare(kind);
        let write = test.a.request(put(b"two"));
        assert_eq!(test.run(write).await, Ok(ClientResponse::Stored));
        let prefix = test.certificate(1);
        let epoch = test.view(1).epoch;
        test.issue(kind).await.unwrap();
        let context = format!("{kind:?}");
        assert!(test.assert_same_views().epoch > epoch, "{context}");
        assert_eq!(test.certificate(1), prefix, "{context}");
        if kind == Late::ReplaceInWave {
            // The same drive seeds the target and then hands the partition to it.
            let roles = test
                .a
                .replica
                .placement(&test.view(1), test.partition)
                .unwrap();
            assert_eq!(roles.primary, test.c.local);
        } else {
            test.check_roles(kind, true, &context);
        }
        let recipient = if matches!(kind, Late::Replace | Late::ReplaceInWave) {
            &test.c
        } else {
            &test.b.replica
        };
        assert_eq!(
            assert_image(recipient, prefix, b"two"),
            assert_image(&test.a.replica, prefix, b"two"),
            "{context}"
        );
    }
}

/// What moves the epoch before the packet arrives.
#[derive(Clone, Copy, Debug, PartialEq)]
enum Stale {
    No,
    Cancelled,
    Generation,
}

/// How a late packet of the abandoned PUT and the controls of an old wave arrive.
#[derive(Clone, Copy, Debug)]
struct Restart {
    /// Snapshot before the second wave, so that its commands form the tail.
    compact: bool,
    owner_call: bool,
    stale: Stale,
    /// Voter 2 leaves the configuration and returns, without a new epoch.
    voter_cycle: bool,
    controls_first: bool,
    /// Both waves target the spare node, so that their commands are seeds.
    seed: bool,
}

impl Cutover {
    /// The transfer that the head of a wave allows, bound to `epoch` and `required`.
    fn wave_transfer(
        &self,
        wave: &PrimaryRebalanceWave,
        id: ClusterEpoch,
        epoch: ClusterEpoch,
        required: PartitionValuePrefix,
    ) -> RaftWireMessage {
        let task = wave.tasks[0].clone();
        let (partition, wave) = (task.partition, Some(id));
        let new_epoch = ClusterEpoch::new(epoch.value() + 1);
        let backup = self.b.replica.local.clone();
        self.packet(|raft| {
            if task.target == backup {
                raft.propose_value_promotion(PartitionPromotion {
                    partition,
                    old_epoch: epoch,
                    new_epoch,
                    old_owner: task.source.clone(),
                    new_owner: backup,
                    backups: vec![task.source],
                    required: Some(required),
                    wave,
                })
            } else {
                raft.propose_value_repair(PartitionReplicaRepair {
                    partition,
                    old_epoch: epoch,
                    new_epoch,
                    owner: task.source,
                    replaced: backup.clone(),
                    target: task.target,
                    required: Some(required),
                    snapshot_digest: [5; 32],
                    prior_backups: Some(vec![backup]),
                    wave,
                })
            }
        })
    }

    /// Commands of the wave `old` that never reached the leader, plus its repeated cancel.
    /// Some keep their own epoch. The others use the current one, so only the wave
    /// identity can stop them.
    fn old_wave_controls(
        &self,
        old: &PrimaryRebalanceWave,
        cancel: RaftWireMessage,
        prior: PartitionValuePrefix,
    ) -> Vec<RaftWireMessage> {
        let current = self.view(1).epoch;
        vec![
            cancel,
            self.packet(|raft| {
                raft.propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                    id: old.id,
                    at_epoch: current,
                })
            }),
            self.wave_transfer(old, old.id, old.id, prior),
            self.wave_transfer(old, old.id, current, prior),
        ]
    }

    /// Voter 2 leaves the configuration and returns. The epoch must not notice.
    fn cycle_voter(&mut self) {
        let epoch = self.view(1).epoch;
        self.cluster.propose_remove_voter(1, 2).unwrap();
        self.cluster.tick_node(1);
        assert_eq!(self.cluster.node(1).voter_ids().unwrap(), [1, 3]);
        self.cluster.propose_add_voter(1, 2).unwrap();
        self.cluster.tick_node(1);
        self.cluster.tick_node(1);
        assert_eq!(self.cluster.node(2).voter_ids().unwrap(), [1, 2, 3]);
        assert_eq!(self.assert_same_views().epoch, epoch);
    }

    /// Every late control reaches the log and none of them changes the placement.
    fn refuse(&mut self, packets: Vec<RaftWireMessage>) {
        let before = self.assert_same_views();
        let count = packets.len() as u64;
        self.apply(packets);
        let after = self.assert_same_views();
        assert_eq!(after.applied_index, before.applied_index + count);
        assert_eq!(after.epoch, before.epoch);
        assert_eq!(after.primary_rebalance, before.primary_rebalance);
        assert_eq!(after.value_prefixes, before.value_prefixes);
        assert!(after.value_promotions.is_empty() && after.value_repairs.is_empty());
    }
}

async fn late_after_restart(case: Restart) {
    let mut test = Cutover::new().await;
    let prior = test.certificate(1);
    let target = case.seed.then(|| test.c.local.clone());
    test.open_wave(test.partition, target.clone());
    let old = test.view(1).primary_rebalance.unwrap();
    let cancel = test.packet(|raft| {
        raft.propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
            id: old.id,
            at_epoch: old.id,
        })
    });
    test.apply([cancel.clone()]);
    assert!(test.view(1).primary_rebalance.unwrap().cancelled);
    let boundary = if case.compact { test.compact() } else { 0 };
    test.open_wave(test.partition, target);
    let wave = test.view(1).primary_rebalance.unwrap();
    assert_ne!(wave.id, old.id);
    assert_eq!(wave.tasks, old.tasks);

    let (packet, call) = if case.owner_call {
        (None, Some(test.capture_call(b"two").await))
    } else {
        let HeldPut { packet, reply, .. } = test.hold_put(b"two").await;
        drop(reply);
        (Some(packet), None)
    };
    match case.stale {
        Stale::No => {}
        Stale::Cancelled => {
            let stop = PrimaryRebalanceCommand::Cancel {
                id: wave.id,
                at_epoch: wave.id,
            };
            let packet = test.packet(|raft| raft.propose_primary_rebalance(stop));
            test.apply([packet]);
        }
        Stale::Generation => {
            let node = test.c.local.node.clone();
            test.join(&node, 2).await;
        }
    }
    let current = case.stale == Stale::No;
    assert_eq!(test.view(1).epoch == wave.id, current);
    if case.voter_cycle {
        test.cycle_voter();
    }
    let mut controls = Some(test.old_wave_controls(&old, cancel, prior));
    let live = test.assert_same_views();
    assert!(live.applied_index > boundary);
    let mut test = test.restart();
    let restored = test.assert_same_views();
    assert_eq!(restored.epoch, live.epoch);
    assert_eq!(restored.primary_rebalance, live.primary_rebalance);
    assert_eq!(restored.value_prefixes, live.value_prefixes);

    if case.controls_first {
        test.refuse(controls.take().unwrap());
    }
    if let Some(packet) = packet {
        let index = test.view(1).applied_index;
        test.apply([packet]);
        assert_eq!(test.assert_same_views().applied_index, index + 1);
    }
    if let Some(call) = call {
        let source = test.b.replica.local.clone();
        let reply = test.a.receive(&source, &call);
        assert_eq!(test.run(reply).await.is_ok(), current, "{case:?}");
    }
    let prefix = test.certificate(1);
    assert_eq!(prefix.version, prior.version + u64::from(current));
    if let Some(controls) = controls {
        test.refuse(controls);
    }
    assert_eq!(test.certificate(1), prefix);

    // Two commands that differ only in the wave identity, encoded in the term that ends
    // here. The live wave must still accept its own.
    let transfers = [old.id, wave.id].map(|id| test.wave_transfer(&wave, id, wave.id, prefix));
    let mut test = test.restart();
    assert_eq!(test.certificate(1), prefix);
    let read = test.a.get();
    let value: &[u8] = if current { b"two" } else { b"seed" };
    assert_eq!(test.run(read).await, found(value), "{case:?}");
    if !current {
        assert_eq!(
            assert_image(&test.a.replica, prior, b"seed"),
            assert_image(&test.b.replica, prior, b"seed")
        );
        return;
    }
    test.assert_history(prefix, &[b"seed", b"two"]);
    let [stale, valid] = transfers;
    test.refuse(vec![stale]);
    test.apply([valid]);
    let moved = test.assert_same_views();
    assert_eq!(moved.epoch.value(), wave.id.value() + 1, "{case:?}");
    assert_eq!(test.certificate(1), prefix);
    let kind = if case.seed {
        Late::ReplaceInWave
    } else {
        Late::PromoteInWave
    };
    test.check_roles(kind, true, &format!("{case:?}"));
}

#[tokio::test(start_paused = true)]
async fn plan020_late_controls_after_cancel_and_restart() {
    for bits in 0u32..16 {
        for stale in [Stale::No, Stale::Cancelled, Stale::Generation] {
            late_after_restart(Restart {
                compact: bits & 1 != 0,
                owner_call: bits & 2 != 0,
                controls_first: bits & 4 != 0,
                seed: bits & 8 != 0,
                voter_cycle: bits.count_ones() % 2 == 1,
                stale,
            })
            .await;
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan026_head_changes_during_read_index() {
    let mut test = Cutover::new().await;
    let wave = test.plan026_two_task_wave(false);
    let observer = test.plan026_observer(&wave);
    let raft = test.cluster.node(1);
    let (sink, mut messages) = record_requests();
    let activity = OrphanSourceActivity::default();
    let mut window = OrphanObservation::default();
    assert!(
        !observer
            .try_cancel_orphan_primary(
                &raft,
                &sink,
                &activity,
                &mut window,
                |_| Some(PLAN026_DEAD),
                || false
            )
            .await
    );
    let stale = window.window().unwrap().clone();
    tokio::time::advance(Duration::from_secs(30)).await;
    {
        let mut attempt = std::pin::pin!(observer.try_cancel_orphan_primary(
            &raft,
            &sink,
            &activity,
            &mut window,
            |_| Some(PLAN026_DEAD),
            || false
        ));
        let heartbeat = tokio::select! {
            message = messages.recv() => message.unwrap(),
            _ = &mut attempt => panic!("cancellation completed without a fresh ReadIndex"),
        };
        assert_eq!(
            heartbeat.decode().unwrap().get_msg_type(),
            MessageType::MsgHeartbeat
        );
        let promote = test.wave_transfer(&wave, wave.id, wave.id, test.certificate(1));
        test.apply([promote]);
        let advanced = test.view(1);
        let head = advanced.primary_rebalance.as_ref().unwrap();
        assert_eq!(
            (head.id, head.completed, head.cancelled),
            (wave.id, 1, false)
        );
        assert_eq!(head.head(), wave.tasks.get(1));
        test.apply([heartbeat]);
        loop {
            tokio::select! {
                result = &mut attempt => { assert!(result); break; },
                message = messages.recv() => test.apply([message.unwrap()]),
            }
        }
        // Proposing a stale Cancel would still consume a Raft log entry.
        assert_eq!(test.assert_same_views(), advanced);
        assert_eq!(raft.snapshot().last_log_index, advanced.applied_index);
    }

    assert!(window.window().is_none());

    // Also let ReadIndex succeed in the newer epoch while cancellation still
    // carries the old observation. The unchanged wave id is insufficient.
    let advanced = test.view(1);
    let mut guarded = std::pin::pin!(observer.cancel_observed_primary(
        &raft,
        &sink,
        &stale,
        &activity,
        true,
        || true,
    ));
    loop {
        tokio::select! {
            result = &mut guarded => {
                assert_eq!(result, primary::ObservedCancelOutcome::EvidenceLost);
                break;
            }
            message = messages.recv() => test.apply([message.unwrap()]),
        }
    }
    assert_eq!(test.assert_same_views(), advanced);
    assert_eq!(
        raft.snapshot().last_log_index,
        advanced.applied_index,
        "the stale observation must not append a Cancel even with a fresh ReadIndex"
    );
}

#[tokio::test(start_paused = true)]
async fn plan026_discovery_none_at_proposal_restarts_window() {
    let mut test = Cutover::new().await;
    test.open_wave(test.partition, None);
    let before = test.view(1);
    let observer = test.plan026_observer(before.primary_rebalance.as_ref().unwrap());
    let raft = test.cluster.node(1);
    let (sink, mut messages) = record_requests();
    let activity = OrphanSourceActivity::default();
    let mut window = OrphanObservation::default();
    let dead = std::cell::Cell::new(true);
    let mut pass = async || {
        observer
            .try_cancel_orphan_primary(
                &raft,
                &sink,
                &activity,
                &mut window,
                |_| dead.get().then_some(PLAN026_DEAD),
                || false,
            )
            .await
    };
    assert!(!pass().await);
    tokio::time::advance(Duration::from_secs(30)).await;
    {
        let mut attempt = std::pin::pin!(pass());
        let heartbeat = tokio::select! {
            message = messages.recv() => message.unwrap(),
            _ = &mut attempt => panic!("cancellation completed without a fresh ReadIndex"),
        };
        assert_eq!(
            heartbeat.decode().unwrap().get_msg_type(),
            MessageType::MsgHeartbeat
        );
        dead.set(false);
        test.apply([heartbeat]);
        loop {
            tokio::select! {
                result = &mut attempt => { assert!(result); break; },
                message = messages.recv() => test.apply([message.unwrap()]),
            }
        }
    }
    assert_eq!(raft.snapshot().last_log_index, before.applied_index);
    dead.set(true);
    for elapsed in [2, 29] {
        tokio::time::advance(Duration::from_secs(elapsed)).await;
        let mut attempt = std::pin::pin!(pass());
        let attempted = loop {
            tokio::select! {
                result = &mut attempt => break result,
                message = messages.recv() => test.apply([message.unwrap()]),
            }
        };
        assert_eq!(raft.snapshot().last_log_index, before.applied_index);
        assert!(
            !attempted,
            "the prior Dead sample must not authorize a retry"
        );
    }
    tokio::time::advance(Duration::from_secs(1)).await;
    let mut attempt = std::pin::pin!(pass());
    loop {
        tokio::select! {
            result = &mut attempt => { assert!(result); break; },
            message = messages.recv() => test.apply([message.unwrap()]),
        }
    }
    assert!(test.view(1).primary_rebalance.unwrap().cancelled);
    assert_eq!(raft.snapshot().last_log_index, before.applied_index + 1);
}

struct Plan026InboundFixture {
    cluster: RuntimeRaftCluster,
    raft: Raft,
    handler: Box<dyn ClusterMessageHandler>,
    diagnostics: Arc<GridDriveDiagnostics>,
    _read_transport: tokio::sync::mpsc::Receiver<Vec<RaftWireMessage>>,
    observer: ValueReplica,
    source: PartitionMember,
    other: ClusterNodeId,
    wave: PrimaryRebalanceWave,
}

impl Plan026InboundFixture {
    async fn new() -> Self {
        let [leader, source, other] =
            ["plan026-leader", "plan026-source", "plan026-other"].map(ClusterNodeId::from);
        let leader_id = raft_node_id(&leader);
        let mut cluster =
            RuntimeRaftCluster::with_voters([&leader, &source, &other].map(raft_node_id));
        cluster.campaign(leader_id);
        cluster.tick_node(leader_id);
        for id in [&leader, &source, &other] {
            cluster.join_member(leader_id, id.as_str()).await.unwrap();
        }
        let raft = cluster.node(leader_id);
        let view = raft.partition_snapshot().unwrap();
        let replication = ReplicationConfig {
            replication_factor: 2,
            sync_backups: 1,
            ..ReplicationConfig::local_first()
        };
        let topology =
            PartitionTopology::from_snapshot(view.clone(), D2_PARTITION_COUNT, replication)
                .unwrap();
        let local = PartitionMember {
            node: leader.clone(),
            generation: ClusterGeneration::new(1),
        };
        let (placement, key) = (0..10_000)
            .find_map(|index| {
                let (partition, key) = scope()
                    .locate(format!("plan026-{index}").into_bytes())
                    .unwrap();
                let placement = topology.placement(partition).unwrap();
                (placement.primary == local && placement.backups[0].node == source)
                    .then_some((placement, key))
            })
            .unwrap();
        let ops = Arc::new(IMapOps::new(Default::default()));
        ops.record_compatible(
            &view,
            view.members
                .iter()
                .map(|member| PartitionMember {
                    node: member.node_id.clone(),
                    generation: member.generation,
                })
                .collect(),
        );
        let observer = ValueReplica::with_journal(
            ValueJournal::temporary(),
            local.clone(),
            scope(),
            replication,
        )
        .unwrap()
        .with_operations(Some(ops));
        let mutation = Mutation {
            owner: placement.primary.clone(),
            backups: placement.backups.clone(),
            previous: [0; 32],
            key,
            identity: None,
            record: next_record(
                placement.partition,
                view.epoch,
                None,
                Some(b"seed".to_vec()),
            )
            .unwrap(),
            expires_not_before_ms: None,
            decision: None,
            outcome_only: false,
        };
        let prefix = mutation.certificate();
        let InstallResult::Pending(pending) =
            observer.journal.install(None, mutation, false).unwrap()
        else {
            panic!("first backup image was not installed");
        };
        pending.flush().unwrap();
        raft.propose_value_prefix(prefix).unwrap();
        cluster.drain_until_idle(raft.take_outbound_messages());
        let source_member = placement.backups[0].clone();
        let promoted_epoch = ClusterEpoch::new(view.epoch.value() + 1);
        raft.propose_value_promotion(PartitionPromotion {
            partition: placement.partition,
            old_epoch: view.epoch,
            new_epoch: promoted_epoch,
            old_owner: local.clone(),
            new_owner: source_member.clone(),
            backups: vec![local],
            required: Some(prefix),
            wave: None,
        })
        .unwrap();
        cluster.drain_until_idle(raft.take_outbound_messages());
        let id = ClusterEpoch::new(promoted_epoch.value() + 1);
        raft.propose_primary_rebalance(PrimaryRebalanceCommand::Start {
            id,
            scope: observer.repair_scope(),
            sync_backups: 1,
            tasks: vec![PrimaryTransferTask {
                partition: placement.partition,
                source: source_member.clone(),
                target: PartitionMember {
                    node: other.clone(),
                    generation: ClusterGeneration::new(1),
                },
                recovery: false,
            }],
        })
        .unwrap();
        cluster.drain_until_idle(raft.take_outbound_messages());
        cluster.tick_node(leader_id);
        let wave = raft
            .partition_snapshot()
            .unwrap()
            .primary_rebalance
            .unwrap();
        assert_eq!(wave.id, id);
        let (handler, diagnostics, read_transport) = plan026_raft_handler(
            leader,
            raft.clone(),
            [source, other.clone()],
            Arc::new(hydracache_cluster_raft::InMemoryRaftMessageSink::default()),
        );
        Self {
            cluster,
            raft,
            handler: Box::new(handler),
            diagnostics,
            _read_transport: read_transport,
            observer,
            source: source_member,
            other,
            wave,
        }
    }

    async fn deliver_ack(&self, heartbeat: RaftWireMessage, peer: &ClusterNodeId, stale: bool) {
        let [ack]: [_; 1] = self
            .cluster
            .node(raft_node_id(peer))
            .step(heartbeat)
            .unwrap()
            .try_into()
            .unwrap();
        let mut message = ack.decode().unwrap();
        assert_eq!(message.get_msg_type(), MessageType::MsgHeartbeatResponse);
        if stale {
            message.term -= 1;
        }
        let ack = RaftWireMessage::encode(&message).unwrap();
        self.handler
            .handle(
                ClusterRoute::RaftAppend,
                ClusterOpaqueMessage::new(
                    peer.as_str(),
                    self.observer.local.node.as_str(),
                    ack.term,
                    ack.payload,
                ),
            )
            .await
            .unwrap();
    }

    async fn deliver_ack_during_raft_lock(&self, heartbeat: RaftWireMessage) -> bool {
        let (pending, messages) = self.raft.begin_read_index().unwrap();
        let other_id = raft_node_id(&self.other);
        let heartbeat_to_other = messages.into_iter().find(|msg| msg.to == other_id).unwrap();
        let [reply]: [_; 1] = self
            .cluster
            .node(other_id)
            .step(heartbeat_to_other)
            .unwrap()
            .try_into()
            .unwrap();
        assert!(self.raft.step(reply).unwrap().is_empty());
        let lock_proof = pending.complete().await.unwrap();

        let runtime = tokio::runtime::Handle::current();
        let fixture = self;
        let activity = &fixture.diagnostics.orphan_source;
        let before = activity.response_count();
        std::thread::scope(|scope| {
            let mut inbound = None;
            let response_recorded = lock_proof
                .with_snapshot(|_, _| {
                    inbound = Some(scope.spawn(move || {
                        runtime.block_on(fixture.deliver_ack(
                            heartbeat,
                            &fixture.source.node,
                            false,
                        ));
                    }));
                    // Give a blocked handler a bounded wait before releasing the real Raft mutex.
                    let until = std::time::Instant::now() + Duration::from_secs(2);
                    while activity.response_count() == before && std::time::Instant::now() < until {
                        std::thread::sleep(Duration::from_millis(1));
                    }
                    activity.response_count() != before
                })
                .unwrap();
            inbound.unwrap().join().unwrap();
            response_recorded
        })
    }

    async fn deliver_new_ack(&self, peer: &ClusterNodeId, stale: bool) {
        let (_pending, messages) = self.raft.begin_read_index().unwrap();
        let heartbeat = messages
            .into_iter()
            .find(|msg| msg.to == raft_node_id(peer))
            .unwrap();
        self.deliver_ack(heartbeat, peer, stale).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan026_new_source_generation_ack_allows_cancel_and_recovery() {
    plan026_new_source_generation_ack(true).await;
}

#[tokio::test(start_paused = true)]
async fn plan026_new_source_generation_ack_keeps_window_after_read_index_timeout() {
    plan026_new_source_generation_ack(false).await;
}

async fn plan026_new_source_generation_ack(complete_read_index: bool) {
    let mut test = Plan026InboundFixture::new().await;
    let partition = test.wave.head().unwrap().partition;
    let saved = (test.source.clone(), vec![test.observer.local.clone()]);
    assert_eq!(
        test.raft
            .partition_snapshot()
            .unwrap()
            .value_assignment(partition),
        Some(saved.clone())
    );
    let replacement = PartitionMember {
        node: test.source.node.clone(),
        generation: ClusterGeneration::new(test.source.generation.value() + 1),
    };
    let source_id = raft_node_id(&replacement.node);
    let source = test.cluster.node(source_id);
    let join = source.join_member(
        ClusterCandidate::member(replacement.node.as_str()).generation(replacement.generation),
    );
    tokio::pin!(join);
    assert!(futures_util::poll!(join.as_mut()).is_pending());
    test.cluster
        .drain_until_idle(source.take_outbound_messages());
    join.await.unwrap();
    test.cluster
        .tick_node(raft_node_id(&test.observer.local.node));

    let before = test.raft.partition_snapshot().unwrap();
    assert!(!admitted(&before, &test.source));
    assert!(admitted(
        &source.partition_snapshot().unwrap(),
        &replacement
    ));
    assert!(admitted(&before, &replacement));
    assert_eq!(before.value_assignment(partition), Some(saved.clone()));
    assert_eq!(before.primary_rebalance.as_ref(), Some(&test.wave));
    test.observer
        .operations
        .as_ref()
        .unwrap()
        .record_compatible(
            &before,
            before
                .members
                .iter()
                .map(|member| PartitionMember {
                    node: member.node_id.clone(),
                    generation: member.generation,
                })
                .collect(),
        );

    let (sink, mut messages) = record_requests();
    let log_index = test.raft.snapshot().last_log_index;
    let activity = &test.diagnostics.orphan_source;
    let responses = activity.response_count();
    let mut window = OrphanObservation::default();
    {
        let mut attempt = std::pin::pin!(test.observer.try_cancel_orphan_primary(
            &test.raft,
            &sink,
            activity,
            &mut window,
            |_| panic!("the previous generation is no longer admitted"),
            || false,
        ));
        // Hold the other voter's heartbeat until the replacement has answered the ReadIndex.
        let mut other = None;
        loop {
            tokio::select! {
                result = &mut attempt => panic!("Cancel finished before the replacement's ACK: {result}"),
                message = messages.recv() => {
                    let message = message.unwrap();
                    assert_eq!(message.decode().unwrap().get_msg_type(), MessageType::MsgHeartbeat);
                    if message.to == source_id {
                        let message = if complete_read_index {
                            message
                        } else {
                            // Deliver a regular heartbeat ACK while the ReadIndex still lacks quorum.
                            let mut heartbeat = message.decode().unwrap();
                            assert!(!heartbeat.get_context().is_empty());
                            heartbeat.context.clear();
                            RaftWireMessage::encode(&heartbeat).unwrap()
                        };
                        test.deliver_ack(message, &replacement.node, false).await;
                        break;
                    }
                    assert_eq!(message.to, raft_node_id(&test.other));
                    other = Some(message);
                }
            }
        }
        assert_eq!(activity.response_count(), responses + 1);
        if complete_read_index {
            if let Some(other) = other {
                test.cluster.drain_until_idle([other]);
            }
            loop {
                tokio::select! {
                    result = &mut attempt => { assert!(result); break; }
                    message = messages.recv() => test.cluster.drain_until_idle([message.unwrap()]),
                }
            }
        } else {
            tokio::time::advance(WRITE_WAIT + Duration::from_millis(1)).await;
            assert!(attempt.await);
        }
    }
    if !complete_read_index {
        assert!(
            window.window().is_some(),
            "the replacement's ACK reset the window"
        );
        assert_eq!(test.raft.partition_snapshot().unwrap(), before);
        assert_eq!(test.raft.snapshot().last_log_index, log_index);
        return;
    }
    let cancelled = test.raft.partition_snapshot().unwrap();
    let mut expected = test.wave.clone();
    expected.cancelled = true;
    assert_eq!(cancelled.primary_rebalance, Some(expected));
    assert_eq!(test.raft.snapshot().last_log_index, log_index + 1);
    assert_eq!(cancelled.epoch.value(), before.epoch.value() + 1);
    assert_eq!(cancelled.value_assignment(partition), Some(saved.clone()));
    assert_eq!(cancelled.value_prefixes, before.value_prefixes);

    let observer = Arc::new(test.observer);
    let fixture = Fixture::assemble(
        test.raft.clone(),
        observer.clone(),
        Vec::new(),
        partition,
        Arc::new(ManualClock::default()),
    );
    let mut recovery = std::pin::pin!(async {
        observer
            .recover_failed_primaries(
                &test.raft,
                &sink,
                fixture.transport.as_ref(),
                &mut BackupObservations::default(),
                RebalanceHealth::default(),
            )
            .await
            .unwrap();
        observer
            .drive_primary_wave(&test.raft, &sink, fixture.transport.as_ref())
            .await
            .unwrap();
    });
    loop {
        tokio::select! {
            () = &mut recovery => break,
            message = messages.recv() => test.cluster.drain_until_idle([message.unwrap()]),
        }
    }
    let restored = test.raft.partition_snapshot().unwrap();
    let promotion = &restored.value_promotions[&partition];
    assert_eq!(promotion.old_epoch.value(), before.epoch.value() + 2);
    assert_eq!(promotion.required, Some(before.value_prefixes[&partition]));
    assert_eq!(
        restored.value_assignment(partition),
        Some((observer.local.clone(), vec![saved.0])),
    );
    assert_eq!(restored.value_prefixes, before.value_prefixes);
}

#[tokio::test(start_paused = true)]
async fn plan026_late_ack_does_not_extend_window_for_new_source() {
    plan026_late_ack_after_watch_change(true).await;
}

#[tokio::test(start_paused = true)]
async fn plan026_late_ack_does_not_extend_window_in_new_term() {
    plan026_late_ack_after_watch_change(false).await;
}

async fn plan026_late_ack_after_watch_change(change_source: bool) {
    let mut test = Cutover::new().await;
    test.open_wave(test.partition, None);
    let before = test.view(1);
    let wave = before.primary_rebalance.as_ref().unwrap();
    let source = &wave.head().unwrap().source;
    let observer = test.plan026_observer_on(&before, test.c.local.clone());
    let raft = test.cluster.node(1);
    let (sink, mut messages) = record_requests();
    let activity = OrphanSourceActivity::default();
    let mut window = OrphanObservation::default();
    let mut tick = async || {
        observer
            .try_cancel_orphan_primary(
                &raft,
                &sink,
                &activity,
                &mut window,
                |_| Some(PLAN026_DEAD),
                || false,
            )
            .await
    };
    assert!(!tick().await);
    let late = activity.defer_ack(raft_node_id(&source.node), before.term);
    // A reply bearing a newer term can also have started under the old watch.
    let late_newer_term = activity.defer_ack(raft_node_id(&source.node), before.term + 2);
    tokio::time::advance(Duration::from_secs(1)).await;
    if change_source {
        let promote = test.wave_transfer(wave, wave.id, before.epoch, test.certificate(1));
        test.apply([promote]);
        test.open_wave(test.partition, None);
    } else {
        test.apply(raft.transfer_leadership(2).unwrap());
        assert_eq!(raft.leader_id(), Some(2));
        test.apply(test.cluster.node(2).transfer_leadership(1).unwrap());
        assert_eq!(raft.leader_id(), Some(1));
    }
    let current = test.view(1);
    let new_wave = current.primary_rebalance.as_ref().unwrap();
    assert_eq!(new_wave.head().unwrap().source != *source, change_source);
    assert_eq!(current.term != before.term, !change_source);
    if !change_source {
        assert_eq!(current.term, before.term + 2);
    }
    assert!(!tick().await);
    tokio::time::advance(Duration::from_secs(29)).await;
    late();
    late_newer_term();
    assert!(!tick().await);
    assert!(messages.try_recv().is_err());
    tokio::time::advance(Duration::from_secs(1)).await;
    let mut attempt = std::pin::pin!(tick());
    loop {
        tokio::select! {
            result = &mut attempt => {
                assert!(result, "the delayed ACK extended the new window");
                break;
            }
            message = messages.recv() => test.apply([message.unwrap()]),
        }
    }
    let mut cancelled = new_wave.clone();
    cancelled.cancelled = true;
    assert_eq!(test.view(1).primary_rebalance, Some(cancelled));
    assert_eq!(raft.snapshot().last_log_index, current.applied_index + 1);
}

#[tokio::test(start_paused = true)]
async fn plan026_source_ack_in_handle_after_read_index_restarts_window() {
    plan026_check_after_proof(false).await;
}

#[tokio::test(start_paused = true)]
async fn plan026_expired_read_index_does_not_append_cancel() {
    plan026_check_after_proof(true).await;
}

async fn plan026_check_after_proof(expire: bool) {
    let mut test = Plan026InboundFixture::new().await;
    let (sink, mut messages) = record_requests();
    let mut window = OrphanObservation::default();
    let before = test.raft.snapshot().last_log_index;
    let reached = Arc::new(Notify::new());
    let release = Arc::new(Notify::new());
    let mut ack_recorded_under_lock = false;
    let mut pass = async || {
        test.observer
            .try_cancel_orphan_primary(
                &test.raft,
                &sink,
                &test.diagnostics.orphan_source,
                &mut window,
                |_| Some(PLAN026_DEAD),
                || false,
            )
            .await
    };
    assert!(!pass().await);
    tokio::time::advance(Duration::from_secs(30)).await;
    {
        let mut attempt =
            std::pin::pin!(primary::PAUSE_ORPHAN_AFTER_PROOF
                .scope((reached.clone(), release.clone()), pass(),));
        let [first, second]: [RaftWireMessage; 2] = {
            let mut heartbeats = Vec::new();
            for _ in 0..2 {
                tokio::select! {
                    message = messages.recv() => heartbeats.push(message.unwrap()),
                    _ = &mut attempt => panic!("ReadIndex completed without a quorum heartbeat"),
                }
            }
            heartbeats.try_into().unwrap()
        };
        let (source, other) = if first.to == raft_node_id(&test.source.node) {
            (first, second)
        } else {
            (second, first)
        };
        assert_eq!(source.to, raft_node_id(&test.source.node));
        assert_eq!(other.to, raft_node_id(&test.other));
        test.cluster.drain_until_idle([other]);
        tokio::select! {
            _ = reached.notified() => {}
            _ = &mut attempt => panic!("Cancel was not paused between proof and proposal"),
        }
        if expire {
            tokio::time::advance(WRITE_WAIT + Duration::from_millis(1)).await;
        } else {
            ack_recorded_under_lock = test.deliver_ack_during_raft_lock(source).await;
        }
        release.notify_one();
        loop {
            tokio::select! {
                result = &mut attempt => { assert!(result); break; },
                message = messages.recv() => test.cluster.drain_until_idle([message.unwrap()]),
            }
        }
    }
    assert_eq!(
        test.raft.snapshot().last_log_index,
        before,
        "Cancel was appended"
    );
    assert_eq!(
        test.raft.partition_snapshot().unwrap().primary_rebalance,
        Some(test.wave.clone())
    );
    if !expire {
        assert!(
            ack_recorded_under_lock,
            "handle could not register while Raft was locked"
        );
        assert!(!pass().await);
        tokio::time::advance(Duration::from_secs(30) - Duration::from_millis(1)).await;
        assert!(!pass().await);
        assert_eq!(test.raft.snapshot().last_log_index, before);
        tokio::time::advance(Duration::from_millis(1)).await;
    }
    // A fresh proof can still cancel a silent source.
    let mut attempt = std::pin::pin!(pass());
    loop {
        tokio::select! {
            result = &mut attempt => { assert!(result); break; },
            message = messages.recv() => test.cluster.drain_until_idle([message.unwrap()]),
        }
    }
    assert_eq!(test.raft.snapshot().last_log_index, before + 1);
    assert!(
        test.raft
            .partition_snapshot()
            .unwrap()
            .primary_rebalance
            .unwrap()
            .cancelled
    );
}

#[tokio::test(start_paused = true)]
async fn plan026_slow_live_drain_is_not_cancelled() {
    let mut test = Plan026InboundFixture::new().await;
    let snapshot = test.raft.partition_snapshot().unwrap();
    let owner_ops = Arc::new(IMapOps::new(Default::default()));
    let owner = ValueReplica::with_journal(
        ValueJournal::temporary(),
        test.source.clone(),
        scope(),
        test.observer.replication,
    )
    .unwrap()
    .with_operations(Some(owner_ops.clone()));
    owner_ops.begin_drain();
    let (sink, mut messages) = record_requests();
    let mut window = OrphanObservation::default();
    let log_index = test.raft.snapshot().last_log_index;
    let mut tick = async || {
        test.observer
            .try_cancel_orphan_primary(
                &test.raft,
                &sink,
                &test.diagnostics.orphan_source,
                &mut window,
                |_| Some(PLAN026_DEAD),
                || false,
            )
            .await
    };
    assert!(!tick().await);
    for _ in 0..3 {
        tokio::time::advance(Duration::from_secs(30)).await;
        let probe = test
            .observer
            .candidate_probe(owner.local.clone(), snapshot.epoch);
        assert!(owner
            .check_candidate(
                &snapshot,
                test.observer.local.node.as_str(),
                snapshot.epoch.value(),
                probe,
            )
            .is_err());
        test.deliver_new_ack(&test.source.node, false).await;
        assert!(!tick().await);
        assert_eq!(test.raft.snapshot().last_log_index, log_index);
        assert_eq!(
            test.raft
                .partition_snapshot()
                .unwrap()
                .primary_rebalance
                .as_ref(),
            Some(&test.wave)
        );
    }
    tokio::time::advance(Duration::from_secs(30)).await;
    test.deliver_new_ack(&test.source.node, true).await;
    test.deliver_new_ack(&test.other, false).await;
    let mut attempt = std::pin::pin!(tick());
    loop {
        tokio::select! {
            result = &mut attempt => { assert!(result); break; },
            message = messages.recv() => test.cluster.drain_until_idle([message.unwrap()]),
        }
    }
    assert_eq!(test.raft.snapshot().last_log_index, log_index + 1);
    assert!(
        test.raft
            .partition_snapshot()
            .unwrap()
            .primary_rebalance
            .unwrap()
            .cancelled
    );
}

#[tokio::test(start_paused = true)]
async fn plan026_cancel_and_promote_both_orders() {
    for promote_first in [true, false] {
        let mut test = Cutover::new().await;
        let wave = test.plan026_two_task_wave(false);
        let certificate = test.certificate(1);
        let promote = test.wave_transfer(&wave, wave.id, wave.id, certificate);
        let cancel = test.packet(|raft| {
            raft.propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                id: wave.id,
                at_epoch: wave.id,
            })
        });
        test.apply(if promote_first {
            [promote, cancel]
        } else {
            [cancel, promote]
        });
        let view = test.assert_same_views();
        let result = view.primary_rebalance.unwrap();
        assert_eq!(result.completed, usize::from(promote_first));
        assert_eq!(
            result.cancelled, !promote_first,
            "only a Cancel in the current epoch may close the wave"
        );
        assert_eq!(view.epoch.value(), wave.id.value() + 1);
        assert_eq!(
            view.value_promotions.contains_key(&test.partition),
            promote_first
        );
        assert_eq!(view.value_prefixes[&test.partition], certificate);
    }
}

#[tokio::test(start_paused = true)]
async fn plan026_late_promote_after_cancel_and_restart() {
    for compact in [false, true] {
        let mut test = Cutover::new().await;
        test.open_wave(test.partition, None);
        let wave = test.view(1).primary_rebalance.unwrap();
        let prior = test.certificate(1);
        let late = test.wave_transfer(&wave, wave.id, wave.id, prior);
        let observer = test.plan026_observer(&wave);
        let (sink, mut messages) = record_requests();
        let raft = test.cluster.node(1);
        let activity = OrphanSourceActivity::default();
        let mut window = OrphanObservation::default();
        assert!(
            !observer
                .try_cancel_orphan_primary(
                    &raft,
                    &sink,
                    &activity,
                    &mut window,
                    |_| Some(PLAN026_DEAD),
                    || false
                )
                .await
        );
        tokio::time::advance(Duration::from_secs(30)).await;
        {
            let mut attempt = std::pin::pin!(observer.try_cancel_orphan_primary(
                &raft,
                &sink,
                &activity,
                &mut window,
                |_| Some(PLAN026_DEAD),
                || false
            ));
            loop {
                tokio::select! {
                    result = &mut attempt => { assert!(result); break; },
                    message = messages.recv() => test.apply([message.unwrap()]),
                }
            }
        }
        let cancelled = test.assert_same_views();
        assert!(cancelled.primary_rebalance.as_ref().unwrap().cancelled);
        if compact {
            test.compact();
        }
        // The departed sender can retry an old Promote after the group restarts.
        drop(raft);
        let mut test = test.restart();
        assert_eq!(test.view(1).primary_rebalance, cancelled.primary_rebalance);
        test.open_wave(test.partition, None);
        let new = test.view(1).primary_rebalance.unwrap();
        let cancel = test.packet(|raft| {
            raft.propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                id: wave.id,
                at_epoch: new.id,
            })
        });
        let retimed = test.wave_transfer(&wave, wave.id, new.id, prior);
        test.refuse(vec![late, retimed, cancel]);
        assert_eq!(test.certificate(1), prior);
    }
}

#[tokio::test(start_paused = true)]
async fn plan026_no_quorum_and_lost_cancel_reply() {
    let mut test = Cutover::new().await;
    test.open_wave(test.partition, None);
    let before = test.view(1);
    let observer = test.plan026_observer(before.primary_rebalance.as_ref().unwrap());
    let raft = test.cluster.node(1);
    let (sink, mut messages) = record_requests();
    let activity = OrphanSourceActivity::default();
    let mut window = OrphanObservation::default();
    let mut pass = async || {
        observer
            .try_cancel_orphan_primary(
                &raft,
                &sink,
                &activity,
                &mut window,
                |_| Some(PLAN026_DEAD),
                || false,
            )
            .await
    };
    assert!(!pass().await);
    tokio::time::advance(Duration::from_secs(30)).await;
    assert!(pass().await);
    assert_eq!(test.view(1), before);
    assert!(raft.snapshot().last_log_index <= before.applied_index);
    while messages.try_recv().is_ok() {}

    tokio::time::advance(Duration::from_secs(2)).await;
    let mut pending = Vec::new();
    {
        let mut attempt = std::pin::pin!(pass());
        loop {
            tokio::select! {
                result = &mut attempt => { assert!(result); break; },
                message = messages.recv() => {
                    let message = message.unwrap();
                    if message.decode().unwrap().get_msg_type() == MessageType::MsgAppend {
                        pending.push(message);
                    } else if raft.snapshot().last_log_index == before.applied_index {
                        test.apply([message]);
                    }
                },
            }
        }
    }
    assert!(!pending.is_empty(), "the leader never submitted Cancel");
    assert_eq!(test.view(1), before);
    assert_eq!(raft.snapshot().last_log_index, before.applied_index + 1);
    assert!(
        window.window().is_some(),
        "an unknown proposal outcome preserves the window"
    );
    test.apply(pending);
    let cancelled = test.assert_same_views();
    assert!(cancelled.primary_rebalance.as_ref().unwrap().cancelled);
    assert_eq!(cancelled.epoch.value(), before.epoch.value() + 1);

    let failed = test.a.replica.local.node.clone();
    test.plan026_recover_on(false, failed).await;
    let restored = test.assert_same_views();
    let promotion = &restored.value_promotions[&test.partition];
    assert_eq!(promotion.old_epoch.value(), cancelled.epoch.value() + 1);
    assert_eq!(promotion.new_owner, test.b.replica.local);
    assert_eq!(
        promotion.required,
        Some(before.value_prefixes[&test.partition])
    );
    assert_eq!(restored.value_prefixes, before.value_prefixes);
    assert_image(&test.b.replica, test.certificate(1), b"seed");
}

#[tokio::test(start_paused = true)]
async fn plan026_restarted_observer_starts_a_new_window() {
    let mut test = Cutover::new().await;
    test.open_wave(test.partition, None);
    let wave = test.view(1).primary_rebalance.unwrap();
    let (sink, mut messages) = record_requests();
    {
        let raft = test.cluster.node(1);
        let observer = test.plan026_observer(&wave);
        let activity = OrphanSourceActivity::default();
        let mut window = OrphanObservation::default();
        assert!(
            !observer
                .try_cancel_orphan_primary(
                    &raft,
                    &sink,
                    &activity,
                    &mut window,
                    |_| Some(PLAN026_DEAD),
                    || false,
                )
                .await
        );
        tokio::time::advance(Duration::from_secs(29)).await;
        assert!(window.window().is_some());
    }

    let mut test = test.restart();
    let raft = test.cluster.node(1);
    let observer = test.plan026_observer(&wave);
    let activity = OrphanSourceActivity::default();
    let mut window = OrphanObservation::default();
    let before = raft.snapshot().last_log_index;
    let mut tick = async || {
        observer
            .try_cancel_orphan_primary(
                &raft,
                &sink,
                &activity,
                &mut window,
                |_| Some(PLAN026_DEAD),
                || false,
            )
            .await
    };
    assert!(!tick().await);
    tokio::time::advance(Duration::from_secs(1)).await;
    assert!(!tick().await);
    tokio::time::advance(Duration::from_secs(29) - Duration::from_millis(1)).await;
    assert!(!tick().await);
    assert_eq!(raft.snapshot().last_log_index, before);
    assert_eq!(test.view(1).primary_rebalance, Some(wave));
    tokio::time::advance(Duration::from_millis(1)).await;
    let mut attempt = std::pin::pin!(tick());
    loop {
        tokio::select! {
            result = &mut attempt => { assert!(result); break; },
            message = messages.recv() => test.apply([message.unwrap()]),
        }
    }
    assert_eq!(raft.snapshot().last_log_index, before + 1);
    assert!(test.view(1).primary_rebalance.unwrap().cancelled);
}

#[tokio::test(start_paused = true)]
async fn plan026_target_generation_changes_but_saved_backup_recovers() {
    let mut test = Cutover::new().await;
    test.promote_b().await;
    let target = test.c.local.clone();
    test.open_wave(test.partition, Some(target.clone()));
    let wave = test.view(1).primary_rebalance.unwrap();
    let task = wave.head().unwrap();
    assert_eq!(task.target, target);
    let saved = (
        test.b.replica.local.clone(),
        vec![test.a.replica.local.clone()],
    );
    assert_eq!(
        test.view(1).value_assignment(test.partition),
        Some(saved.clone())
    );
    test.join(&target.node, target.generation.value() + 1).await;

    let before = test.assert_same_views();
    assert!(!admitted(&before, &task.target));
    assert!(admitted(&before, &saved.1[0]));
    let observer = test.plan026_observer(&wave);
    let raft = test.cluster.node(1);
    let (sink, mut messages) = record_requests();
    let activity = OrphanSourceActivity::default();
    let mut window = OrphanObservation::default();
    let mut tick = async || {
        observer
            .try_cancel_orphan_primary(
                &raft,
                &sink,
                &activity,
                &mut window,
                |source| (source == &task.source).then_some(PLAN026_DEAD),
                || false,
            )
            .await
    };
    assert!(!tick().await);
    tokio::time::advance(Duration::from_secs(30)).await;
    {
        let mut attempt = std::pin::pin!(tick());
        loop {
            tokio::select! {
                result = &mut attempt => { assert!(result); break; },
                message = messages.recv() => test.apply([message.unwrap()]),
            }
        }
    }
    let cancelled = test.assert_same_views();
    assert!(cancelled.primary_rebalance.as_ref().unwrap().cancelled);
    assert_eq!(
        cancelled.value_assignment(test.partition),
        Some(saved.clone())
    );
    assert_eq!(cancelled.value_prefixes, before.value_prefixes);

    test.plan026_recover_on(true, task.source.node.clone())
        .await;
    let restored = test.assert_same_views();
    assert_eq!(
        restored.value_assignment(test.partition),
        Some((saved.1[0].clone(), vec![saved.0])),
    );
    assert_eq!(restored.value_prefixes, before.value_prefixes);
    assert_image(&test.a.replica, test.certificate(1), b"seed");
}

#[tokio::test(start_paused = true)]
async fn plan026_return_and_leader_change_reset_observation() {
    let mut test = Cutover::new().await;
    test.open_wave(test.partition, None);
    let wave = test.view(1).primary_rebalance.unwrap();
    let observer = test.plan026_observer(&wave);
    let raft = test.cluster.node(1);
    let (sink, mut messages) = record_requests();
    let activity = OrphanSourceActivity::default();
    let mut window = OrphanObservation::default();
    let dead = std::cell::Cell::new(true);
    let mut pass = async || {
        observer
            .try_cancel_orphan_primary(
                &raft,
                &sink,
                &activity,
                &mut window,
                |_| dead.get().then_some(PLAN026_DEAD),
                || false,
            )
            .await
    };
    assert!(!pass().await);
    tokio::time::advance(Duration::from_secs(29)).await;
    dead.set(false);
    assert!(!pass().await);
    dead.set(true);
    assert!(!pass().await);
    tokio::time::advance(Duration::from_secs(1)).await;
    assert!(!pass().await);
    test.cycle_voter();
    tokio::time::advance(Duration::from_secs(29)).await;
    assert!(!pass().await);
    let term = test.view(1).term;
    test.apply(raft.transfer_leadership(2).unwrap());
    assert_eq!(raft.leader_id(), Some(2));
    let follower_messages = test.cluster.node(2).transfer_leadership(1).unwrap();
    test.apply(follower_messages);
    assert_eq!(raft.leader_id(), Some(1));
    assert!(test.view(1).term > term);
    tokio::time::advance(Duration::from_secs(30)).await;
    assert!(!pass().await);
    assert_eq!(test.view(1).primary_rebalance, Some(wave));
    assert!(messages.try_recv().is_err());
}

#[tokio::test(start_paused = true)]
async fn plan026_cancel_preserves_completed_and_seed() {
    for remove_source in [false, true] {
        let mut test = Cutover::new().await;
        let wave = test.plan026_two_task_wave(true);
        let promote = test.wave_transfer(&wave, wave.id, wave.id, test.certificate(1));
        test.apply([promote]);
        let view = test.view(1);
        let head = view.primary_rebalance.as_ref().unwrap().head().unwrap();
        let backups = test
            .a
            .replica
            .placement(&view, head.partition)
            .unwrap()
            .backups;
        let seed = PartitionReplicaRepair {
            partition: head.partition,
            old_epoch: view.epoch,
            new_epoch: ClusterEpoch::new(view.epoch.value() + 1),
            owner: head.source.clone(),
            replaced: backups[0].clone(),
            target: head.target.clone(),
            required: Some(view.value_prefixes[&head.partition]),
            snapshot_digest: [5; 32],
            prior_backups: Some(backups),
            wave: Some(wave.id),
        };
        let packet = test.packet(|raft| raft.propose_value_repair(seed.clone()));
        test.apply([packet]);
        assert_eq!(test.view(1).value_repairs.get(&head.partition), Some(&seed));
        if remove_source {
            test.leave(&head.source.node).await;
        }
        let before = test.view(1);
        let observer = test.plan026_observer(before.primary_rebalance.as_ref().unwrap());
        let (sink, mut messages) = record_requests();
        let raft = test.cluster.node(1);
        let activity = OrphanSourceActivity::default();
        let mut window = OrphanObservation::default();
        let mut pass = async || {
            observer
                .try_cancel_orphan_primary(
                    &raft,
                    &sink,
                    &activity,
                    &mut window,
                    |_| (!remove_source).then_some(PLAN026_DEAD),
                    || false,
                )
                .await
        };
        if !remove_source {
            assert!(!pass().await);
            tokio::time::advance(Duration::from_secs(30)).await;
        }
        let mut attempt = std::pin::pin!(pass());
        loop {
            tokio::select! {
                result = &mut attempt => { assert!(result); break; },
                message = messages.recv() => test.apply([message.unwrap()]),
            }
        }
        let applied = test.assert_same_views();
        let result = applied.primary_rebalance.unwrap();
        assert_eq!(
            (result.id, result.completed, result.cancelled),
            (wave.id, 1, true)
        );
        assert_eq!(applied.epoch.value(), before.epoch.value() + 1);
        assert_eq!(applied.value_promotions, before.value_promotions);
        assert_eq!(applied.value_repairs, before.value_repairs);
        assert_eq!(applied.value_prefixes, before.value_prefixes);
    }
}

/// A valid transfer and a PUT are encoded first. Then a voter leaves and returns, and in
/// half of the cases every node restarts into a new term. Both orders stay in force.
#[tokio::test(start_paused = true)]
async fn plan020_valid_transfer_survives_voter_change() {
    for bits in 0..8 {
        let (seed, put_first, restart) = (bits & 1 != 0, bits & 2 != 0, bits & 4 != 0);
        let context = format!("seed={seed} put_first={put_first} restart={restart}");
        let mut test = Cutover::new().await;
        let target = seed.then(|| test.c.local.clone());
        test.open_wave(test.partition, target);
        let wave = test.view(1).primary_rebalance.unwrap();
        let HeldPut {
            prior,
            prefix,
            packet,
            reply,
            ..
        } = test.hold_put(b"two").await;
        drop(reply);
        let certificate = if put_first { prefix } else { prior };
        let transfer = test.wave_transfer(&wave, wave.id, wave.id, certificate);
        test.cycle_voter();
        if restart {
            test = test.restart();
        }
        let before = test.assert_same_views();
        assert_eq!(before.epoch, wave.id, "{context}");
        assert_eq!(test.certificate(1), prior, "{context}");

        let kind = if seed {
            Late::ReplaceInWave
        } else {
            Late::PromoteInWave
        };
        let packets = if put_first {
            [packet, transfer]
        } else {
            [transfer, packet]
        };
        for (step, packet) in packets.into_iter().enumerate() {
            test.apply([packet]);
            let view = test.assert_same_views();
            let moved = step == 1 || !put_first;
            let context = format!("{context} step={step}");
            assert_eq!(view.applied_index, before.applied_index + step as u64 + 1);
            assert_eq!(
                view.epoch.value(),
                wave.id.value() + u64::from(moved),
                "{context}"
            );
            assert_eq!(test.certificate(1), certificate, "{context}");
            test.check_roles(kind, moved, &context);
        }
    }
}

/// A repeated membership command precedes a real acknowledged PUT, then all stores
/// reopen. Before the replay fix the certificate of that PUT was dropped.
#[tokio::test(start_paused = true)]
async fn plan020_restart_after_repeated_join_keeps_acknowledged_put() {
    let mut kept = Vec::new();
    for compact in [false, true] {
        let mut test = Cutover::new().await;
        let x = ClusterNodeId::new("x");
        let packet = test.join(&x, 1).await;
        if compact {
            // The first copy lives in the snapshot, the repeated one in its tail.
            test.compact();
        }
        test.leave(&x).await;
        test.apply([packet]);
        assert!(test.view(1).members.iter().all(|m| m.node_id != x));

        let write = test.a.request(put(b"two"));
        assert_eq!(test.run(write).await, Ok(ClientResponse::Stored));
        let live = test.assert_same_views();
        let mut test = test.restart();
        let restored = test.assert_same_views();
        let read = test.a.get();
        let value = test.run(read).await;
        eprintln!(
            "PLAN020 restart compact={compact} live=(epoch={} version={}) restored=(epoch={} version={} members={}) get={value:?}",
            live.epoch.value(),
            live.value_prefixes[&test.partition].version,
            restored.epoch.value(),
            restored.value_prefixes[&test.partition].version,
            restored.members.len(),
        );
        let certified = live.value_prefixes[&test.partition];
        kept.push(
            value == found(b"two")
                && restored.members == live.members
                && restored.value_prefixes == live.value_prefixes,
        );
        if kept[usize::from(compact)] {
            test.assert_history(certified, &[b"seed", b"two"]);
        }
    }
    assert_eq!(kept, [true, true]);
}
