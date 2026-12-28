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
use tokio::sync::mpsc::UnboundedReceiver;

use super::route_fixture::Group;
use super::*;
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

    async fn call_owner(&self, request: &OwnerCall) -> CacheResult<OwnerReply> {
        let bytes = serde_json::to_vec(request).unwrap();
        self.calls.lock().unwrap().push(bytes.clone());
        if self.lose_calls.load(Ordering::Acquire) {
            return Err(transport_unavailable());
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
    let expected = if put_first && (!effective || matches!(kind, Late::StartOther | Late::Cancel)) {
        Ok(ClientResponse::Stored)
    } else {
        Err(ambiguous())
    };
    assert_eq!(test.run(reply).await, expected, "{context}");
    let moved_to_b = matches!(kind, Late::Promote | Late::PromoteInWave) && effective;
    let read = if moved_to_b {
        test.b.get()
    } else {
        test.a.get()
    };
    let value: &[u8] = if put_first { b"two" } else { b"seed" };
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
