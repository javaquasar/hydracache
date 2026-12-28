use std::future::{ready, Future};
use std::pin::Pin;

use hydracache::PrimaryRebalanceCommand;
use hydracache_cluster_raft::InMemoryRaftLogStore;
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter, RuntimeRaftCluster};
use tokio::sync::mpsc::{error::TryRecvError, UnboundedReceiver};

use super::route_fixture::{start_wave, Group};
use super::*;
use crate::config::DistributedHc2Config;
use crate::imap_hc2_route::{OwnerCall, OwnerReply, RoutedValueBackend};

const BUDGET: Duration = Duration::from_millis(100);

struct HeldOwnerReply {
    owner: Arc<RoutedValueBackend<InMemoryRaftLogStore>>,
    source: PartitionMember,
    answered: Semaphore,
    release: Semaphore,
    result: Mutex<Option<ClientBackendOutcome>>,
    calls: AtomicU64,
    fault: HeldReplyFault,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum HeldReplyFault {
    None,
    Fingerprint,
    Transport,
}

#[async_trait::async_trait]
impl ReplicaTransport for HeldOwnerReply {
    async fn apply(&self, _: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        panic!("ingress cannot install a forwarded value")
    }

    async fn probe(&self, _: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        panic!("ingress cannot probe replicas for a forwarded write")
    }

    async fn call_owner(&self, call: &OwnerCall) -> CacheResult<OwnerReply> {
        self.calls.fetch_add(1, Ordering::Relaxed);
        let call = serde_json::from_slice::<OwnerCall>(&serde_json::to_vec(call).unwrap()).unwrap();
        let reply = self
            .owner
            .receive(self.source.node.as_str(), call.epoch.value(), call)
            .await;
        *self.result.lock().unwrap() = Some(reply.outcome.clone());
        self.answered.add_permits(1);
        self.release.acquire().await.unwrap().forget();
        match self.fault {
            HeldReplyFault::None => Ok(reply),
            HeldReplyFault::Fingerprint => {
                let mut wire = serde_json::to_value(reply).unwrap();
                wire["fingerprint"] = serde_json::to_value([0u8; 32]).unwrap();
                Ok(serde_json::from_value(wire).unwrap())
            }
            HeldReplyFault::Transport => Err(transport_unavailable()),
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan020_forwarded_reply_preserves_ingress_deadline() {
    for changed in [false, true] {
        for offset in [-1, 0, 1] {
            ingress_reply(offset, changed, false, false, HeldReplyFault::None).await;
        }
    }
    ingress_reply(1, false, true, false, HeldReplyFault::None).await;
    ingress_reply(1, false, false, true, HeldReplyFault::None).await;
    for fault in [HeldReplyFault::Fingerprint, HeldReplyFault::Transport] {
        ingress_reply(-1, false, false, false, fault).await;
    }
}

async fn ingress_reply(
    offset: i64,
    changed: bool,
    identified: bool,
    denied: bool,
    fault: HeldReplyFault,
) {
    let fixture = Fixture::new(1).await;
    let raft = fixture.backend.raft.clone();
    let backup = fixture.transport.replicas[0].clone();
    let mut profile = deadline_profile();
    if denied {
        profile.client_cert_sha256 = "b".repeat(64);
    }
    let bridge = Arc::new(HeldOwnerReply {
        owner: Arc::new(RoutedValueBackend::new(
            fixture.backend.clone(),
            profile,
            1024,
        )),
        source: backup.local.clone(),
        answered: Semaphore::new(0),
        release: Semaphore::new(0),
        result: Mutex::new(None),
        calls: AtomicU64::new(0),
        fault,
    });
    let sink = Arc::new(InMemoryRaftMessageSink::default());
    let reader = RaftOwnerReadBackend::new(
        raft.clone(),
        sink.clone(),
        backup.clone(),
        backup.local.clone(),
        D2_PARTITION_COUNT,
        backup.replication,
    );
    let entry = Entry::new(ValueBackend {
        raft,
        raft_transport: sink,
        replica: backup.clone(),
        read: reader,
        value_transport: Some(bridge.clone()),
    });
    let started = Instant::now();
    let deadline = started + WRITE_WAIT;
    let placement = entry.placement(fixture.partition);
    let checkpoint = changed.then(|| fixture.owner.pause_put_reply());
    let mut envelope = ClientRequestEnvelope::new("held-success", put(b"held"));
    if identified {
        envelope = envelope.with_idempotency_key("original");
    }
    let mut attempt =
        std::pin::pin!(entry.dispatch(Origin::Unarmed, &placement, envelope, deadline,));
    if let Some((mut proposed, release)) = checkpoint {
        let installed = tokio::select! {
            result = &mut attempt => panic!("completed before proposal: {result:?}"),
            prefix = &mut proposed => prefix.unwrap(),
        };
        assert_eq!(installed.epoch, placement.epoch);
        fixture
            .backend
            .raft
            .join_member(ClusterCandidate::member("new-member"))
            .await
            .unwrap();
        let new = entry.placement(fixture.partition);
        assert_eq!(
            (new.primary, new.backups),
            (placement.primary.clone(), placement.backups.clone())
        );
        assert!(new.epoch > placement.epoch);
        release.send(()).unwrap();
    }
    tokio::select! {
        result = &mut attempt => panic!("ingress returned before the owner result: {result:?}"),
        permit = bridge.answered.acquire() => permit.unwrap().forget(),
    }
    assert!(Instant::now() < deadline);
    let owner_reply = bridge.result.lock().unwrap().clone().unwrap();
    if denied {
        assert_eq!(
            owner_reply.as_ref().unwrap_err().code,
            ClientErrorCode::Unauthorized
        );
    } else {
        assert_eq!(owner_reply, Ok(ClientResponse::Stored));
    }
    assert_eq!(bridge.calls.load(Ordering::Relaxed), 1);
    let resume_ms = (WRITE_WAIT.as_millis() as u64)
        .checked_add_signed(offset)
        .unwrap();
    let elapsed = Duration::from_millis(resume_ms);
    tokio::time::advance(elapsed).await;
    bridge.release.add_permits(1);
    let reply = attempt.await;
    assert_eq!(Instant::now() - started, elapsed);
    let expected = if fault != HeldReplyFault::None || (!identified && !denied && offset >= 0) {
        Err(ClientErrorEnvelope::new(
            ClientErrorCode::BackendUnavailable,
            false,
            "HC/2 owner outcome unknown",
        ))
    } else {
        owner_reply
    };
    assert_eq!(reply, expected);
    if denied {
        assert_eq!(fixture.version(), 0);
        assert_eq!(fixture.owner.owner_applies(), 0);
        return;
    }
    let prefix = snapshot(&fixture).value_prefixes[&fixture.partition];
    assert_eq!((prefix.epoch, prefix.version), (placement.epoch, 1));
    if !identified {
        let owner_image = fixture.owner.assert_put_history(prefix, &[b"held"]);
        let backup_image = backup.assert_put_history(prefix, &[b"held"]);
        assert_eq!(owner_image, backup_image);
    }
    assert_eq!(
        (fixture.owner.owner_applies(), backup.replica_applies()),
        (1, 1)
    );
    assert_eq!(
        fixture.get().await,
        Ok(ClientResponse::Value {
            value: Some(b"held".to_vec())
        })
    );
    eprintln!("ingress offset_ms={offset} changed={changed} identified={identified} fault={fault:?} P={prefix:?} reply={reply:?}");
}

#[tokio::test(start_paused = true)]
async fn plan008_direct_dispatch_rejects_an_unadmitted_principal_or_tenant_before_read_index() {
    for wrong_tenant in [false, true] {
        let Group {
            fixture,
            backend,
            mut messages,
            ..
        } = Group::new().await;
        let original = journal_images(&fixture);
        let mut entry = Entry::new(backend);
        let placement = entry.placement(fixture.partition);
        let principal = if wrong_tenant {
            entry.identity.client_id()
        } else {
            "other"
        };
        let tenant = if wrong_tenant {
            "other"
        } else {
            entry.identity.tenant()
        };
        entry.identity = ClientIdentity::new(principal, tenant).unwrap();
        let reply = entry
            .dispatch(
                Origin::Unarmed,
                &placement,
                ClientRequestEnvelope::new("denied", put(b"first")),
                Instant::now() + BUDGET,
            )
            .await;
        assert_eq!(reply.unwrap_err().code, ClientErrorCode::Unauthorized);
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
        assert_untouched(&fixture, &original);
    }
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan008_recheck_access_and_raft_authority_before_the_first_install() {
    use crate::imap_hc2_route::ROUTE_PROFILE;
    for fault in [
        "principal_before_refresh",
        "principal_after_refresh",
        "tenant_after_refresh",
        "leader_after_refresh",
    ] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let original = journal_images(&fixture);
        let entry = Entry::new(backend);
        let placement = entry.placement(fixture.partition);
        let deadline = Instant::now() + BUDGET;
        let (replace, profile) = tokio::sync::watch::channel(entry.routed.clone());
        let revoke = || {
            let tenant = fault == "tenant_after_refresh";
            let changed = DistributedHc2Config {
                tenant: if tenant { "other" } else { "tenant" }.into(),
                client_cert_sha256: if tenant { "a" } else { "b" }.repeat(64),
                value_plane: Default::default(),
                chrony: None,
            };
            let replacement = Arc::new(RoutedValueBackend::new(entry.owner.clone(), changed, 1024));
            assert!(replacement
                .authorize(entry.identity.client_id(), entry.identity.tenant())
                .is_err());
            replace.send_replace(replacement);
        };
        let envelope = ClientRequestEnvelope::new("revoke", put(b"first"));
        let mut attempt = std::pin::pin!(ROUTE_PROFILE.scope(
            profile,
            entry.dispatch(Origin::Unarmed, &placement, envelope, deadline)
        ));
        let initial = next_read_index(attempt.as_mut(), &mut messages).await;
        let late = hold_response(&mut cluster, initial);
        start_wave(&mut cluster, &fixture.owner, unrelated);
        tokio::time::advance(BUDGET / 2).await;
        if fault == "principal_before_refresh" {
            revoke();
            cluster.drain_until_idle([late]);
            assert_eq!(attempt.await, Err(crate::imap_owner_read::unavailable()));
        } else {
            let renewed = next_read_index(attempt.as_mut(), &mut messages).await;
            let fresh = hold_response(&mut cluster, renewed);
            assert_ne!(
                late.decode().unwrap().entries,
                fresh.decode().unwrap().entries
            );
            assert_held_lane(&fixture);
            assert_untouched(&fixture, &original);
            let expected = if fault == "leader_after_refresh" {
                let old = entry.owner.raft.snapshot().term;
                cluster.request_leadership_transfer(1, 3).unwrap();
                cluster.tick_node(3);
                assert_eq!(entry.owner.raft.leader_id(), Some(3));
                assert!(entry.owner.raft.snapshot().term > old);
                crate::imap_owner_read::unavailable()
            } else {
                revoke();
                before_apply()
            };
            cluster.drain_until_idle([late, fresh]);
            assert_eq!(attempt.await, Err(expected), "{fault}");
        }
        assert!(Instant::now() < deadline);
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
        assert_untouched(&fixture, &original);
        eprintln!("PLAN008 route fault={fault} installs=0 backup_calls=0 unchanged=true");
    }
}

#[derive(Clone, Copy, Debug)]
enum Origin {
    Unarmed,
    Explicit,
    Forwarded,
}

struct Entry {
    owner: Arc<ValueBackend<InMemoryRaftLogStore>>,
    routed: Arc<RoutedValueBackend<InMemoryRaftLogStore>>,
    dispatcher: ClientSurfaceDispatcher,
    identity: ClientIdentity,
}

impl Entry {
    fn new(owner: ValueBackend<InMemoryRaftLogStore>) -> Self {
        Self::with_profile(owner, deadline_profile())
    }

    fn with_profile(
        owner: ValueBackend<InMemoryRaftLogStore>,
        profile: DistributedHc2Config,
    ) -> Self {
        let owner = Arc::new(owner);
        let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
        let routed = Arc::new(RoutedValueBackend::new(owner.clone(), profile, 1024));
        let dispatcher =
            ClientSurfaceDispatcher::from_backend(Default::default(), routed.clone()).unwrap();
        Self {
            owner,
            routed,
            dispatcher,
            identity,
        }
    }

    async fn dispatch(
        &self,
        origin: Origin,
        placement: &PartitionPlacement,
        envelope: ClientRequestEnvelope,
        deadline: Instant,
    ) -> ClientBackendOutcome {
        let request_id = envelope.request_id.clone();
        match origin {
            Origin::Unarmed => {
                let reply = self
                    .dispatcher
                    .dispatch_verified_request_with_deadline(
                        &self.identity,
                        envelope,
                        Some(deadline),
                    )
                    .await;
                assert_eq!(reply.request_id, request_id);
                reply.result
            }
            Origin::Explicit => self
                .owner
                .write_at_proven(
                    self.identity.tenant(),
                    &envelope,
                    1024,
                    deadline,
                    Some(placement.epoch),
                )
                .await
                .map(|(response, _)| response),
            Origin::Forwarded => {
                let source = &placement.backups[0];
                let call: OwnerCall = serde_json::from_value(serde_json::json!({
                    "version": 1,
                    "target": placement.primary,
                    "epoch": placement.epoch,
                    "source": source,
                    "partition": placement.partition,
                    "principal": self.identity.client_id(),
                    "tenant": self.identity.tenant(),
                    "expires_at_ms": crate::hc2::unix_time_ms() + 2_000,
                    "envelope": envelope,
                }))
                .unwrap();
                self.routed
                    .receive(source.node.as_str(), placement.epoch.value(), call)
                    .await
                    .outcome
            }
        }
    }

    fn placement(&self, partition: PartitionId) -> PartitionPlacement {
        let snapshot = self.owner.raft.partition_snapshot().unwrap();
        self.owner.replica.placement(&snapshot, partition).unwrap()
    }
}

async fn next_read_index(
    attempt: Pin<&mut impl Future<Output = ClientBackendOutcome>>,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
) -> RaftWireMessage {
    let message = tokio::select! {
        biased;
        result = attempt => panic!("completed before the expected ReadIndex request: {result:?}"),
        message = messages.recv() => message.unwrap(),
    };
    assert_eq!(
        message.decode().unwrap().get_msg_type(),
        MessageType::MsgReadIndex
    );
    message
}

fn hold_response(cluster: &mut RuntimeRaftCluster, message: RaftWireMessage) -> RaftWireMessage {
    let context = message.decode().unwrap().entries[0].data.clone();
    cluster.filters().add_filter(
        RaftPacketFilter::new()
            .from(message.to)
            .to(message.from)
            .message_type(MessageType::MsgReadIndexResp)
            .action(RaftFilterAction::Hold),
    );
    cluster.drain_until_idle([message]);
    cluster.filters().recover();
    let [response]: [RaftWireMessage; 1] = cluster.filters().release_held().try_into().unwrap();
    assert_eq!(response.decode().unwrap().entries[0].data, context);
    response
}

type JournalImage = Vec<(Vec<u8>, Vec<u8>)>;

fn journal_images(fixture: &Fixture) -> [JournalImage; 2] {
    [&fixture.owner, &fixture.transport.replicas[0]].map(|r| r.journal.plan007_image())
}

fn assert_untouched(fixture: &Fixture, original: &[JournalImage; 2]) {
    assert_eq!(original[0], original[1]);
    assert_eq!(&journal_images(fixture), original);
    assert_eq!(fixture.owner.owner_applies(), 0);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 0);
    assert!(fixture.transport.last.lock().unwrap().is_none());
    assert_eq!(fixture.version(), 0);
}

fn assert_held_lane(fixture: &Fixture) {
    let lane = fixture.owner.lane(fixture.partition).unwrap();
    assert!(lane.writer.try_acquire().is_err());
}

fn deliver_after_read_index(cluster: &mut RuntimeRaftCluster, message: RaftWireMessage) {
    let wire = message.decode().unwrap();
    assert!(
        wire.get_msg_type() != MessageType::MsgReadIndex
            && (wire.get_msg_type() != MessageType::MsgHeartbeat || wire.context.is_empty()),
        "unexpected ReadIndex after the two PUT attempts: {:?} {}->{}",
        wire.get_msg_type(),
        message.from,
        message.to,
    );
    cluster.drain_until_idle([message]);
}

#[tokio::test(start_paused = true)]
async fn plan007_direct_put_recomputes_before_install_and_uses_only_the_fresh_proof() {
    direct_refresh(false, DirectRefreshCase::RouteProof).await;
}

#[tokio::test(start_paused = true)]
async fn plan019_direct_refresh() {
    direct_refresh(false, DirectRefreshCase::ReadBack).await;
}

#[tokio::test(start_paused = true)]
async fn plan019_direct_refresh_leader() {
    direct_refresh(true, DirectRefreshCase::ReadBack).await;
}

#[tokio::test(start_paused = true)]
async fn plan019_refresh_then_deadline() {
    for leader in [false, true] {
        direct_refresh(leader, DirectRefreshCase::AtDeadline).await;
    }
}

async fn hold_round(
    cluster: &mut RuntimeRaftCluster,
    attempt: Pin<&mut impl Future<Output = ClientBackendOutcome>>,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
    leader: bool,
) -> (Vec<u8>, Vec<RaftWireMessage>) {
    if !leader {
        let request = next_read_index(attempt, messages).await;
        let reply = hold_response(cluster, request);
        return (
            reply.decode().unwrap().entries[0].data.to_vec(),
            vec![reply],
        );
    }
    let mut attempt = attempt;
    let mut heartbeats = Vec::new();
    for _ in 0..2 {
        heartbeats.push(tokio::select! {
            biased;
            result = &mut attempt => panic!("completed before ReadIndex quorum: {result:?}"),
            message = messages.recv() => message.unwrap(),
        });
    }
    let wire = heartbeats[0].decode().unwrap();
    let context = wire.context.to_vec();
    assert_eq!(context.len(), 16);
    for heartbeat in &heartbeats {
        let wire = heartbeat.decode().unwrap();
        assert_eq!(wire.get_msg_type(), MessageType::MsgHeartbeat);
        assert_eq!(wire.context.as_ref(), context);
        assert_eq!(heartbeat.from, 2);
    }
    assert_ne!(heartbeats[0].to, heartbeats[1].to);
    cluster.filters().add_filter(
        RaftPacketFilter::new()
            .to(2)
            .message_type(MessageType::MsgHeartbeatResponse)
            .action(RaftFilterAction::Hold),
    );
    cluster.drain_until_idle(heartbeats);
    cluster.filters().recover();
    let replies = cluster.filters().release_held();
    assert_eq!(replies.len(), 2);
    assert!(replies
        .iter()
        .all(|reply| reply.decode().unwrap().context.as_ref() == context));
    (context, replies)
}

#[tokio::test(start_paused = true)]
async fn plan020_refresh_then_confirmation() {
    for own_cancel in [false, true] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        if own_cancel {
            let seed = ClientRequestEnvelope::new("seed", put(b"seed"));
            let mut initial = std::pin::pin!(backend.write_at_proven(
                "tenant",
                &seed,
                1024,
                Instant::now() + BUDGET,
                None
            ));
            let response = loop {
                tokio::select! {
                    reply = &mut initial => break reply.unwrap(),
                    wire = messages.recv() => cluster.drain_until_idle([wire.unwrap()]),
                }
            };
            assert_eq!(response.0, ClientResponse::Stored);
            cluster.tick_node(1);
            start_wave(&mut cluster, &fixture.owner, fixture.partition);
        }
        let entry = Entry::new(backend);
        let before = entry.placement(fixture.partition);
        let (mut proposed, release) = fixture.owner.pause_put_reply();
        let deadline = Instant::now() + BUDGET;
        let input = ClientRequestEnvelope::new("refresh-confirm", put(b"next"));
        let mut attempt = std::pin::pin!(entry.dispatch(Origin::Unarmed, &before, input, deadline));
        let (initial, late) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        if own_cancel {
            let leader = cluster.node(1);
            leader
                .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                    id: before.epoch,
                    at_epoch: before.epoch,
                })
                .unwrap();
            cluster.drain_until_idle(leader.take_outbound_messages());
            cluster.tick_node(1);
        } else {
            start_wave(&mut cluster, &fixture.owner, unrelated);
        }
        let refreshed = entry.placement(fixture.partition);
        assert_eq!(refreshed.epoch.value(), before.epoch.value() + 1);
        let (renewed, answers) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert_ne!(renewed, initial);
        cluster.drain_until_idle(late);
        assert!(futures_util::poll!(attempt.as_mut()).is_pending());
        cluster.drain_until_idle(answers);
        let prefix = tokio::select! {
            result = &mut attempt => panic!("completed before proposal: {result:?}"),
            prefix = &mut proposed => prefix.unwrap(),
        };
        assert_eq!(prefix.epoch, refreshed.epoch);
        cluster.drain_until_idle(entry.owner.raft.take_outbound_messages());
        cluster.tick_node(1);
        assert_eq!(
            snapshot(&fixture).value_prefixes[&fixture.partition],
            prefix
        );
        if own_cancel {
            start_wave(&mut cluster, &fixture.owner, unrelated);
        } else {
            let leader = cluster.node(1);
            leader
                .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                    id: refreshed.epoch,
                    at_epoch: refreshed.epoch,
                })
                .unwrap();
            cluster.drain_until_idle(leader.take_outbound_messages());
            cluster.tick_node(1);
        }
        let current = entry.placement(fixture.partition);
        assert_eq!(current.epoch.value(), refreshed.epoch.value() + 1);
        release.send(()).unwrap();
        let mut contexts = vec![initial, renewed];
        if own_cancel {
            assert_eq!(attempt.as_mut().await, Err(ambiguous()));
            assert!(messages.try_recv().is_err());
        } else {
            let (confirmation, answers) =
                hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
            assert!(!contexts.contains(&confirmation));
            contexts.push(confirmation);
            cluster.drain_until_idle(answers);
            assert_eq!(attempt.as_mut().await, Ok(ClientResponse::Stored));
        }
        assert!(Instant::now() < deadline);
        let history: &[&[u8]] = if own_cancel {
            &[b"seed", b"next"]
        } else {
            &[b"next"]
        };
        assert_eq!(
            fixture.owner.assert_put_history(prefix, history),
            fixture.transport.replicas[0].assert_put_history(prefix, history)
        );
        assert_eq!(fixture.owner.owner_applies(), prefix.version);
        assert_eq!(
            fixture.transport.replicas[0].replica_applies(),
            prefix.version
        );
        let (ns, key) = parts();
        let get = entry.dispatch(
            Origin::Unarmed,
            &current,
            ClientRequestEnvelope::new("get", ClientRequest::Get { ns, key }),
            deadline,
        );
        let mut get = std::pin::pin!(get);
        let (read, answers) = hold_round(&mut cluster, get.as_mut(), &mut messages, false).await;
        assert!(!contexts.contains(&read));
        cluster.drain_until_idle(answers);
        assert_eq!(
            get.await,
            Ok(ClientResponse::Value {
                value: Some(b"next".to_vec())
            })
        );
        eprintln!(
            "refresh own_cancel={own_cancel} E0={:?} E={:?} F={:?} contexts={contexts:02x?}",
            before.epoch, refreshed.epoch, current.epoch
        );
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum DirectRefreshCase {
    RouteProof,
    ReadBack,
    AtDeadline,
}

async fn direct_refresh(leader: bool, case: DirectRefreshCase) {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    if leader {
        cluster.request_leadership_transfer(1, 2).unwrap();
        cluster.tick_node(2);
    }
    assert_eq!(cluster.leader_id(), Some(if leader { 2 } else { 1 }));
    let images = journal_images(&fixture);
    let entry = Entry::new(backend);
    let original = entry.placement(fixture.partition);
    let before = entry.owner.raft.partition_snapshot().unwrap();
    let initial_time = Instant::now();
    let deadline = initial_time + BUDGET;
    let envelope = ClientRequestEnvelope::new("direct-put", put(b"first"));
    let at_deadline = case == DirectRefreshCase::AtDeadline;
    let checkpoint = at_deadline.then(|| fixture.owner.reply_checkpoint.pause());
    let attempt = entry.dispatch(Origin::Unarmed, &original, envelope, deadline);
    #[cfg(feature = "od7-read-trace")]
    let initial_observation = Arc::new(std::sync::OnceLock::new());
    #[cfg(feature = "od7-read-trace")]
    let attempt =
        crate::imap_owner_read::CAPTURE_INITIAL.scope(initial_observation.clone(), attempt);
    let mut attempt = std::pin::pin!(attempt);

    let (first_context, late) =
        hold_round(&mut cluster, attempt.as_mut(), &mut messages, leader).await;
    assert_held_lane(&fixture);
    assert_untouched(&fixture, &images);
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let current = entry.placement(fixture.partition);
    let refreshed = entry.owner.raft.partition_snapshot().unwrap();
    assert_eq!(current.epoch.value(), original.epoch.value() + 1);
    assert_eq!(current.primary, original.primary);
    assert_eq!(current.backups, original.backups);
    assert_eq!(refreshed.term, before.term);
    tokio::time::advance(BUDGET / 2).await;
    let (second_context, fresh) =
        hold_round(&mut cluster, attempt.as_mut(), &mut messages, leader).await;
    assert_ne!(first_context, second_context);
    #[cfg(feature = "od7-read-trace")]
    {
        use hydracache_cluster_raft::{ReadIndexCallerOutcome, ReadIndexRetirementReason};
        let first = initial_observation.get().unwrap().snapshot();
        let retired = first.retired.unwrap();
        assert_eq!(first.context.as_slice(), first_context);
        assert_eq!(first.caller, ReadIndexCallerOutcome::ChannelClosed);
        assert_eq!(retired.reason, ReadIndexRetirementReason::AuthorityChanged);
        assert_eq!(first.issued.epoch, original.epoch);
        assert_eq!(retired.authority.epoch, current.epoch);
        assert_eq!(
            first.issued.configuration_index,
            retired.authority.configuration_index
        );
        assert!(retired.changes.epoch && !retired.changes.eligible);
        eprintln!("PLAN019 first_read={first:?}");
    }
    cluster.drain_until_idle(late);
    tokio::select! {
        biased;
        result = attempt.as_mut() => panic!("old proof produced an outcome: {result:?}"),
        _ = ready(()) => {}
    }
    assert_held_lane(&fixture);
    assert_untouched(&fixture, &images);
    eprintln!(
        "PLAN019 leader={:?} owner_is_leader={leader} term={} epoch={:?}->{:?} roles={:?}/{:?}          first={first_context:02x?} second={second_context:02x?} remaining={:?} installs=0/0",
        cluster.leader_id(), before.term, original.epoch, current.epoch, current.primary, current.backups,
        deadline - Instant::now(),
    );

    cluster.drain_until_idle(fresh);
    if let Some((mut proposed, release)) = checkpoint {
        let prefix = tokio::select! {
            result = attempt.as_mut() => panic!("completed before proposal checkpoint: {result:?}"),
            prefix = &mut proposed => prefix.unwrap(),
        };
        for message in entry.owner.raft.take_outbound_messages() {
            deliver_after_read_index(&mut cluster, message);
        }
        cluster.tick_node(cluster.leader_id().unwrap());
        assert_eq!(
            entry
                .owner
                .raft
                .partition_snapshot()
                .unwrap()
                .value_prefixes[&fixture.partition],
            prefix
        );
        tokio::time::advance(deadline - Instant::now()).await;
        release.send(()).unwrap();
    }
    let response = loop {
        tokio::select! {
            result = attempt.as_mut() => break result,
            Some(message) = messages.recv() => {
                deliver_after_read_index(&mut cluster, message);
            }
        }
    };
    // The quorum can complete the PUT while an append to another voter is queued.
    loop {
        match messages.try_recv() {
            Ok(message) => deliver_after_read_index(&mut cluster, message),
            Err(TryRecvError::Empty) => break,
            Err(error) => panic!("recorded transport: {error}"),
        }
    }
    if at_deadline {
        assert_eq!(response, Err(ambiguous()));
        assert_eq!(Instant::now(), deadline);
    } else {
        assert_eq!(response, Ok(ClientResponse::Stored));
        assert!(Instant::now() < deadline);
    }
    let prefix = durable_attempt(&fixture, None);
    assert_eq!((prefix.epoch, prefix.version), (current.epoch, 1));
    let after = entry.owner.raft.partition_snapshot().unwrap();
    assert_eq!(after.applied_index, after.commit_index);
    assert_eq!(after.commit_index, refreshed.commit_index + 1);
    assert_eq!(after.value_prefixes[&fixture.partition], prefix);
    let backup = snapshot(&fixture);
    assert_eq!(
        backup.value_prefixes.get(&fixture.partition),
        Some(&prefix),
        "backup voter 3 must apply the PUT certificate"
    );
    assert_images(&fixture, prefix, 0);
    assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
    if case == DirectRefreshCase::RouteProof {
        assert_eq!(backup.commit_index, after.commit_index);
        return;
    }

    let owner_image = fixture.owner.assert_put_history(prefix, &[b"first"]);
    assert_eq!(
        owner_image,
        fixture.transport.replicas[0].assert_put_history(prefix, &[b"first"])
    );

    let (ns, key) = parts();
    let envelope = ClientRequestEnvelope::new("refresh-get", ClientRequest::Get { ns, key });
    let get = entry.dispatch(Origin::Unarmed, &current, envelope, Instant::now() + BUDGET);
    tokio::pin!(get);
    let value = loop {
        tokio::select! {
            result = &mut get => break result,
            Some(message) = messages.recv() => cluster.drain_until_idle([message]),
        }
    };
    assert_eq!(
        value,
        Ok(ClientResponse::Value {
            value: Some(b"first".to_vec())
        })
    );
    eprintln!("PLAN019 at_deadline={at_deadline} response={response:?} applied={} commit={}         proposals=1 installs=1/1 event_version=1 GET=1 image={owner_image:02x?}",
        after.applied_index, after.commit_index,
    );
}

#[tokio::test(start_paused = true)]
async fn plan019_refresh_cancel() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let images = journal_images(&fixture);
    let entry = Entry::new(backend);
    let original = entry.placement(fixture.partition);
    let deadline = Instant::now() + BUDGET;
    let envelope = ClientRequestEnvelope::new("cancel-put", put(b"first"));
    let mut attempt = Box::pin(entry.dispatch(Origin::Unarmed, &original, envelope, deadline));
    let (_, late) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let (_, fresh) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    assert_held_lane(&fixture);
    drop(attempt);
    cluster.drain_until_idle(late.into_iter().chain(fresh));
    assert!(fixture
        .owner
        .lane(fixture.partition)
        .unwrap()
        .writer
        .try_acquire()
        .is_ok());
    assert_eq!(fixture.owner.writes.available_permits(), MAX_WRITES);
    let reserved: Vec<_> = (0..256)
        .map(|_| entry.owner.raft.begin_read_index().unwrap().0)
        .collect();
    drop(reserved);
    assert_untouched(&fixture, &images);
    assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
}

#[tokio::test(start_paused = true)]
async fn plan007_original_route_is_preserved_when_unarmed_explicit_forwarded_or_scoped() {
    for (origin, scoped) in [
        (Origin::Explicit, false),
        (Origin::Forwarded, false),
        (Origin::Unarmed, true),
    ] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let images = journal_images(&fixture);
        let entry = Entry::new(backend);
        let placement = entry.placement(fixture.partition);
        let mut envelope = ClientRequestEnvelope::new("fenced-put", put(b"first"));
        if scoped {
            envelope = envelope.with_idempotency_key(scoped_id(placement.epoch));
        }
        let deadline = Instant::now() + BUDGET;
        let mut attempt = std::pin::pin!(entry.dispatch(origin, &placement, envelope, deadline));
        let initial = next_read_index(attempt.as_mut(), &mut messages).await;
        let late = hold_response(&mut cluster, initial);
        assert_untouched(&fixture, &images);
        start_wave(&mut cluster, &fixture.owner, unrelated);
        cluster.drain_until_idle([late]);
        let error = attempt.await.unwrap_err();
        assert_eq!(error, crate::imap_owner_read::unavailable(), "{origin:?}");
        assert!(Instant::now() < deadline);
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
        assert_untouched(&fixture, &images);
    }
}

#[tokio::test(start_paused = true)]
async fn plan007_renewal_refuses_a_second_epoch_change_and_obeys_the_original_deadline() {
    for second_transition in [true, false] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let images = journal_images(&fixture);
        let entry = Entry::new(backend);
        let placement = entry.placement(fixture.partition);
        let deadline = Instant::now() + BUDGET;
        let envelope = ClientRequestEnvelope::new("bounded-put", put(b"first"));
        let mut attempt =
            std::pin::pin!(entry.dispatch(Origin::Unarmed, &placement, envelope, deadline));
        let initial = next_read_index(attempt.as_mut(), &mut messages).await;
        let _late = hold_response(&mut cluster, initial);
        start_wave(&mut cluster, &fixture.owner, unrelated);
        tokio::time::advance(BUDGET / 2).await;
        let renewed = next_read_index(attempt.as_mut(), &mut messages).await;
        let fresh = hold_response(&mut cluster, renewed);
        assert_held_lane(&fixture);
        assert_untouched(&fixture, &images);
        if second_transition {
            let current = entry.placement(fixture.partition).epoch;
            let leader = cluster.node(1);
            leader
                .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                    id: current,
                    at_epoch: current,
                })
                .unwrap();
            cluster.drain_until_idle(leader.take_outbound_messages());
            cluster.tick_node(1);
            assert_eq!(
                entry.placement(fixture.partition).epoch.value(),
                current.value() + 1
            );
            cluster.drain_until_idle([fresh]);
            assert_eq!(attempt.await, Err(crate::imap_owner_read::unavailable()));
            assert!(Instant::now() < deadline);
        } else {
            tokio::time::advance(BUDGET / 2).await;
            cluster.drain_until_idle([fresh]);
            assert_eq!(
                attempt.await.unwrap_err().code,
                ClientErrorCode::DeadlineExceeded
            );
            assert_eq!(Instant::now(), deadline);
        }
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
        assert_untouched(&fixture, &images);
    }
}

#[tokio::test(start_paused = true)]
async fn plan007_recomputed_route_requires_the_original_replica_generations() {
    for primary in [true, false] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            ..
        } = Group::new().await;
        let images = journal_images(&fixture);
        let entry = Entry::new(backend);
        let original = entry.placement(fixture.partition);
        let changed = if primary {
            &original.primary
        } else {
            &original.backups[0]
        };
        let deadline = Instant::now() + BUDGET;
        let envelope = ClientRequestEnvelope::new("generation-put", put(b"first"));
        let mut attempt =
            std::pin::pin!(entry.dispatch(Origin::Unarmed, &original, envelope, deadline));
        let initial = next_read_index(attempt.as_mut(), &mut messages).await;
        let late = hold_response(&mut cluster, initial);

        let leader = cluster.node(1);
        let next = ClusterGeneration::new(changed.generation.value() + 1);
        let mut join = std::pin::pin!(
            leader.join_member(ClusterCandidate::member(changed.node.clone()).generation(next))
        );
        tokio::select! {
            biased;
            result = join.as_mut() => panic!("generation changed without the Raft quorum: {result:?}"),
            _ = ready(()) => {}
        }
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(1);
        assert_eq!(join.await.unwrap().generation, next);
        let after = entry.placement(fixture.partition);
        assert_eq!(after.epoch.value(), original.epoch.value() + 1);
        let after_role = if primary {
            &after.primary
        } else {
            &after.backups[0]
        };
        assert_eq!(after_role.node, changed.node);
        assert_eq!(after_role.generation, next);
        cluster.drain_until_idle([late]);

        assert_eq!(attempt.await, Err(crate::imap_owner_read::unavailable()));
        assert!(Instant::now() < deadline);
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
        assert_untouched(&fixture, &images);
    }
}

#[tokio::test(start_paused = true)]
async fn plan019_route_requires_the_original_placement_scope_and_partition() {
    let Group {
        mut cluster,
        fixture,
        backend,
        unrelated,
        ..
    } = Group::new().await;
    let replication = ReplicationConfig {
        replication_factor: 3,
        sync_backups: 2,
        ..fixture.owner.replication
    };
    let make_entry = |operations| {
        let local = fixture.owner.local.clone();
        let replica = Arc::new(
            ValueReplica::with_journal(
                ValueJournal::temporary(),
                local.clone(),
                scope(),
                replication,
            )
            .unwrap()
            .with_operations(operations),
        );
        let read = RaftOwnerReadBackend::new(
            backend.raft.clone(),
            backend.raft_transport.clone(),
            replica.clone(),
            local,
            D2_PARTITION_COUNT,
            replication,
        );
        Entry::new(ValueBackend {
            raft: backend.raft.clone(),
            raft_transport: backend.raft_transport.clone(),
            value_transport: None,
            replica,
            read,
        })
    };
    let entry = make_entry(None);
    let original = entry.placement(fixture.partition);
    let term = entry.owner.raft.snapshot().term;
    let scope = entry.routed.event_scope();
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let snapshot = entry.owner.raft.partition_snapshot().unwrap();
    let mut payload = serde_json::json!({
        "version": 1, "epoch": original.epoch,
        "target": original.primary, "source": original.primary,
        "partition": original.partition, "principal": entry.identity.client_id(),
        "tenant": entry.identity.tenant(), "expires_at_ms": u64::MAX,
        "envelope": ClientRequestEnvelope::new("route-check", put(b"first")),
    });
    let matched = |body: &serde_json::Value, backups: &[PartitionMember], expected_scope| {
        let call = serde_json::from_value(body.clone()).unwrap();
        entry
            .routed
            .direct_put_refresh_epoch(&call, backups, term, expected_scope, &snapshot)
    };
    assert_eq!(
        matched(&payload, &original.backups, scope),
        Some(snapshot.epoch)
    );
    assert_eq!(matched(&payload, &original.backups, [0; 32]), None);
    assert_eq!(
        matched(&payload, std::slice::from_ref(&original.primary), scope),
        None,
    );
    assert_eq!(original.backups.len(), 2);
    let mut reversed = original.backups.clone();
    reversed.reverse();
    assert_eq!(matched(&payload, &reversed, scope), None);
    let incompatible = make_entry(Some(Arc::new(crate::imap_ops::IMapOps::new(
        Default::default(),
    ))));
    let call = serde_json::from_value(payload.clone()).unwrap();
    assert_eq!(
        incompatible.routed.direct_put_refresh_epoch(
            &call,
            &original.backups,
            term,
            scope,
            &snapshot
        ),
        None,
    );
    payload["target"] = serde_json::json!(original.backups[0]);
    assert_eq!(matched(&payload, &original.backups, scope), None);
    payload["target"] = serde_json::json!(original.primary);
    payload["partition"] = serde_json::json!(unrelated);
    assert_eq!(matched(&payload, &original.backups, scope), None);
}

#[tokio::test(start_paused = true)]
async fn plan019_route_excluded_mutations_use_one_attempt() {
    for case in ["cas", "ttl", "bulk"] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let images = journal_images(&fixture);
        let mut profile = deadline_profile();
        if case == "ttl" {
            profile.chrony = Some(crate::config::IMapChronyConfig {
                chronyc: Default::default(),
                references: Vec::new(),
                sample_interval_ms: 10,
                policy: crate::imap_chrony::ChronyPolicy {
                    maximum_uncertainty_ms: 1,
                    maximum_snapshot_age_ms: 1,
                    maximum_reference_age_ms: 1,
                    maximum_acquisition_ms: 1,
                    maximum_drift_ppm: 1,
                },
            });
        }
        let entry = Entry::with_profile(backend, profile);
        let placement = entry.placement(fixture.partition);
        let deadline = Instant::now() + BUDGET;
        let (ns, key) = parts();
        let request = match case {
            "cas" => ClientRequest::CompareAndSet {
                ns,
                key,
                expected: CasExpectation::Exact(b"first".to_vec()),
                new_value: b"first".to_vec(),
                level: LockConsistency::Quorum,
            },
            "ttl" => ClientRequest::Put {
                ns,
                key,
                value: b"first".to_vec(),
                ttl_ms: Some(50),
                dimensions: Vec::new(),
            },
            _ => put(b"first"),
        };
        let envelope = ClientRequestEnvelope::new("excluded-put", request);
        let mut attempt = std::pin::pin!(async {
            if case == "bulk" {
                let (batches, unassigned) = entry
                    .routed
                    .group_batch(
                        entry.identity.client_id(),
                        entry.identity.tenant(),
                        u64::MAX,
                        vec![envelope],
                    )
                    .unwrap();
                assert!(unassigned.is_empty());
                let [batch]: [_; 1] = batches.try_into().unwrap();
                let [result]: [_; 1] = entry.routed.call_batch(&batch).await.try_into().unwrap();
                assert!(result.applied.is_none());
                result.outcome
            } else {
                entry
                    .dispatch(Origin::Unarmed, &placement, envelope, deadline)
                    .await
            }
        });
        let (_, late) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        start_wave(&mut cluster, &fixture.owner, unrelated);
        cluster.drain_until_idle(late);
        assert_eq!(
            attempt.await,
            Err(crate::imap_owner_read::unavailable()),
            "{case}"
        );
        assert_untouched(&fixture, &images);
        assert!(Instant::now() < deadline);
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
    }
}
