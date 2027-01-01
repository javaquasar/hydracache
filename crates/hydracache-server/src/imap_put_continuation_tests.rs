use super::super::route_tests::{hold_response, hold_round};
use super::transitions::forwarder;
use super::*;
use crate::grid_host::RaftHttpTestPeer;
use axum::http::StatusCode;
#[cfg(feature = "od7-read-trace")]
use hydracache::ClusterControlPlane;
use hydracache::ClusterNodeId;
use hydracache_cluster_raft::InMemoryRaftMessageSink;
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter};
use tokio::sync::{mpsc, oneshot};

fn assert_unknown(outcome: ClientBackendOutcome) {
    let error = outcome.expect_err("the PUT must have an unknown outcome");
    assert_eq!(error.code, ClientErrorCode::BackendUnavailable);
    assert!(!error.retryable);
    assert_eq!(error.message, AMBIGUOUS_DETAIL);
}

#[path = "imap_put_catchup_tests.rs"]
mod catchup;

#[path = "imap_put_forwarded_tests.rs"]
mod forwarded;

fn dispatcher_for_put(
    backend: ValueBackend<hydracache_cluster_raft::InMemoryRaftLogStore>,
    ingress: Option<(Arc<RaftMetadataRuntime>, Arc<ValueReplica>)>,
) -> (
    ClientSurfaceDispatcher,
    Option<Arc<super::transitions::ForwardTo>>,
) {
    let owner = Arc::new(RoutedValueBackend::new(
        Arc::new(backend),
        deadline_profile(),
        1024,
    ));
    let (routed, bridge) = if let Some((raft, source)) = ingress {
        let (routed, bridge) = forwarder(raft, source, owner);
        (routed, Some(bridge))
    } else {
        (owner, None)
    };
    (
        ClientSurfaceDispatcher::from_backend(Default::default(), routed).unwrap(),
        bridge,
    )
}

struct HeldPutProposal {
    other: Arc<dyn RaftMessageSink>,
    peer: Arc<RaftHttpTestPeer>,
    started: mpsc::UnboundedSender<(RaftWireMessage, oneshot::Sender<()>)>,
    rejected: mpsc::UnboundedSender<(StatusCode, serde_json::Value, String)>,
}

#[async_trait::async_trait]
impl RaftMessageSink for HeldPutProposal {
    async fn send(&self, wire: RaftWireMessage) -> CacheResult<()> {
        if wire.to != 1 || wire.decode()?.get_msg_type() != MessageType::MsgPropose {
            return self.other.send(wire).await;
        }
        let (resume, wait) = oneshot::channel();
        self.started.send((wire.clone(), resume)).unwrap();
        wait.await.unwrap();
        let response = self.peer.exchange(wire).await;
        let status = response.status();
        let body = axum::body::to_bytes(response.into_body(), 4096)
            .await
            .unwrap();
        let result = self.peer.send_result(status);
        self.rejected
            .send((
                status,
                serde_json::from_slice(&body).unwrap(),
                result.as_ref().unwrap_err().to_string(),
            ))
            .unwrap();
        result
    }
}

struct HeldRedelivery {
    other: Arc<dyn RaftMessageSink>,
    started: mpsc::UnboundedSender<oneshot::Sender<()>>,
}

tokio::task_local! {
    static HELD_SHUTDOWN_DISPATCH: mpsc::UnboundedSender<oneshot::Sender<()>>;
}

#[async_trait::async_trait]
impl RaftMessageSink for HeldRedelivery {
    async fn send(&self, wire: RaftWireMessage) -> CacheResult<()> {
        if wire.to == 3 && wire.decode()?.get_msg_type() == MessageType::MsgPropose {
            let (resume, wait) = oneshot::channel();
            self.started.send(resume).unwrap();
            wait.await.unwrap();
        }
        self.other.send(wire).await
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_drain_proposal_dropped_after_leave() {
    drain_proposal_dropped(false).await;
}

async fn drain_proposal_dropped(forwarded: bool) {
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        ..
    } = Group::new().await;
    let a = cluster.node(1);
    let b = backend.raft.clone();
    let partition = fixture.partition;
    // The value fixture runs the surviving owner and backup on voters 2 and 3.
    // Voter 1 is the member outside their partition's replica set.
    let before_leave = a.partition_snapshot().unwrap();
    leave_unrelated_member(&mut cluster, &fixture.owner, partition).await;
    let after_leave = a.partition_snapshot().unwrap();
    let epoch = after_leave.epoch;
    assert_eq!(epoch.value(), before_leave.epoch.value() + 1);
    assert_eq!(after_leave.applied_index, before_leave.applied_index + 1);
    assert!(matches!(
        a.snapshot().last_command,
        Some(hydracache::RaftMetadataCommand::NodeLeft { .. })
    ));
    assert_eq!(b.partition_snapshot().unwrap().epoch, epoch);
    assert_eq!(a.voter_ids().unwrap(), [1, 2, 3]);
    let names = [(1, "a"), (2, "b"), (3, "c")]
        .map(|(id, name)| (id, ClusterNodeId::from(name)))
        .into();
    let (peer, mut read_transport) = RaftHttpTestPeer::new(
        1,
        a.clone(),
        names,
        Arc::new(InMemoryRaftMessageSink::default()),
    );
    let peer = Arc::new(peer);
    let (started_send, mut sending) = mpsc::unbounded_channel();
    let (rejected, mut rejection) = mpsc::unbounded_channel();
    backend.raft_transport = Arc::new(HeldPutProposal {
        other: backend.raft_transport.clone(),
        peer: peer.clone(),
        started: started_send,
        rejected,
    });

    let profile = deadline_profile();
    let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
    let ingress = forwarded.then(|| (cluster.node(3), fixture.transport.replicas[0].clone()));
    let (dispatcher, bridge) = dispatcher_for_put(backend, ingress);
    let (mut proposed, release_reply) = fixture.owner.pause_put_reply();
    let started = Instant::now();
    let deadline = started + WRITE_WAIT;
    let attempt = async {
        dispatcher
            .dispatch_verified_request_with_deadline(
                &identity,
                ClientRequestEnvelope::new("plan027-drain-dropped", put(b"uncertified")),
                Some(deadline),
            )
            .await
            .result
    };
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let attempt = put_path::CAPTURE.scope(capture, attempt);
    let mut attempt = std::pin::pin!(attempt);
    let (_, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    cluster.drain_until_idle(replies);
    let prefix = tokio::select! {
        result = attempt.as_mut() => panic!("completed before the proposal checkpoint: {result:?}"),
        prefix = &mut proposed => prefix.unwrap(),
    };
    assert_eq!(prefix.epoch, epoch);
    assert_eq!(prefix.version, 1);
    release_reply.send(()).unwrap();
    let (proposal, deliver) = tokio::select! {
        result = attempt.as_mut() => panic!("completed before sending the proposal: {result:?}"),
        send = sending.recv() => send.unwrap(),
    };
    let message = proposal.decode().unwrap();
    assert_eq!(
        (message.from, message.to, message.get_msg_type()),
        (2, 1, MessageType::MsgPropose)
    );
    let [entry] = message.entries.as_slice() else {
        panic!("expected exactly one PUT certificate proposal");
    };
    assert_eq!(
        entry.get_entry_type(),
        raft::eraftpb::EntryType::EntryNormal
    );
    assert!(!entry.data.is_empty());

    let target = 2;
    let filters = cluster.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .from(1)
            .to(target)
            .message_type(MessageType::MsgTimeoutNow)
            .action(RaftFilterAction::Hold),
    );
    cluster.request_leadership_transfer(1, target).unwrap();
    let [timeout]: [RaftWireMessage; 1] = filters.release_held().try_into().unwrap();
    assert_eq!(
        timeout.decode().unwrap().get_msg_type(),
        MessageType::MsgTimeoutNow
    );
    assert_eq!((timeout.from, timeout.to), (1, target));
    let at_drop = a.snapshot();
    assert_eq!(cluster.leader_id(), Some(1));
    assert_eq!(at_drop.term, after_leave.term);
    deliver.send(()).unwrap();
    let (status, body, sender_error) = tokio::select! {
        result = attempt.as_mut() => panic!("completed before the proposal response: {result:?}"),
        reply = rejection.recv() => reply.unwrap(),
    };
    assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);
    assert_eq!(body["code"], "handler-error");
    assert_eq!(
        body["message"],
        CacheError::Backend("raft metadata runtime failed: raft: proposal dropped".into())
            .to_string()
    );
    assert_eq!(
        sender_error,
        CacheError::Backend("raft peer a rejected message with 500 Internal Server Error".into())
            .to_string()
    );
    assert_eq!(a.snapshot().last_log_index, at_drop.last_log_index);
    assert_eq!(a.snapshot().commit_index, at_drop.commit_index);
    assert_eq!(a.snapshot().applied_index, at_drop.applied_index);

    // The PUT's transport error has no per-message outcome. Send a separate
    // control proposal with and without a ReadIndex in the same peer batch.
    let original_data = entry.data.clone();
    let mut control = message;
    control.entries.clear();
    control.entries.push(raft::eraftpb::Entry::default());
    let control = RaftWireMessage::encode(&control).unwrap();
    let sink: Arc<dyn RaftMessageSink> = peer;
    let single = send_raft_messages_with_diagnostics(&sink, vec![control.clone()], None)
        .await
        .unwrap_err()
        .to_string();
    let (pending_read, reads) = b.begin_read_index().unwrap();
    let [read]: [_; 1] = reads.try_into().unwrap();
    let partial = send_raft_messages_with_diagnostics(&sink, vec![control, read], None)
        .await
        .unwrap_err()
        .to_string();
    let heartbeats = read_transport.try_recv().unwrap();
    assert!(!heartbeats.is_empty());
    assert!(heartbeats.iter().all(|wire| {
        let msg = wire.decode().unwrap();
        msg.get_msg_type() == MessageType::MsgHeartbeat && !msg.context.is_empty()
    }));
    drop(pending_read);
    assert_eq!(single, partial);
    assert_eq!(
        single,
        CacheError::Backend(format!("one or more raft messages failed: {sender_error}"))
            .to_string()
    );

    filters.recover();
    cluster.drain_until_idle([timeout]);
    cluster.tick_node(target);
    assert_eq!(cluster.leader_id(), Some(target));
    cluster.request_leadership_transfer(target, 3).unwrap();
    cluster.tick_node(3);
    assert_eq!(cluster.leader_id(), Some(3));
    assert_eq!(b.leader_id(), Some(3));
    let new_cut = b.partition_snapshot().unwrap();
    assert_eq!(new_cut.term, at_drop.term + 2);
    assert_eq!(new_cut.epoch, epoch);
    assert!(new_cut.applied_index > at_drop.applied_index);
    let (_, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    cluster.drain_until_idle(replies);
    let repeated = next_proposal(attempt.as_mut(), &mut messages).await;
    assert_eq!((repeated.from, repeated.to), (2, 3));
    assert_eq!(repeated.decode().unwrap().entries[0].data, original_data);
    cluster.drain_until_idle([repeated]);
    cluster.tick_node(3);
    assert_eq!(
        drive(&mut cluster, &mut messages, attempt.as_mut()).await,
        Ok(ClientResponse::Stored)
    );
    assert!(Instant::now() < deadline);
    if let Some(bridge) = bridge {
        assert_eq!(bridge.calls.load(Ordering::Relaxed), 1);
    }
    assert_eq!(fixture.owner.owner_applies(), 1);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 1);
    for id in 1..=3 {
        let raft = cluster.node(id);
        assert!(
            raft.take_outbound_messages().is_empty(),
            "unexpected reproposal on voter {id}"
        );
        let cut = raft.partition_snapshot().unwrap();
        assert_eq!(cut.epoch, epoch);
        assert_eq!(cut.applied_index, new_cut.applied_index + 1);
        assert_eq!(cut.value_prefixes[&partition], prefix);
    }
    #[cfg(feature = "od7-read-trace")]
    {
        let path = serde_json::to_value(paths.try_recv().unwrap()).unwrap();
        assert_eq!(path["continuity"]["proposals"].as_array().unwrap().len(), 1);
    }
    eprintln!(
        "NodeLeft applied at epoch {}; owner saw {sender_error}; Stored after transfer to C at {} ms",
        epoch.value(),
        (Instant::now() - started).as_millis()
    );
}

async fn next_proposal(
    operation: Pin<&mut impl Future<Output = ClientBackendOutcome>>,
    messages: &mut mpsc::UnboundedReceiver<RaftWireMessage>,
) -> RaftWireMessage {
    let wire = tokio::select! {
        biased;
        result = operation => panic!("completed before redelivery: {result:?}"),
        wire = messages.recv() => wire.unwrap(),
    };
    assert_eq!(
        wire.decode().unwrap().get_msg_type(),
        MessageType::MsgPropose
    );
    wire
}

#[tokio::test(start_paused = true)]
async fn plan027_proposed_leave_then_transfer_retires_read() {
    proposed_leadership_transfer(ProposedSchedule::RetireRead).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_proposed_leave_reinstall_then_transfer_retains() {
    proposed_leadership_transfer(ProposedSchedule::Reinstalled).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_proposed_transfer_then_leave_reinstalls() {
    proposed_leadership_transfer(ProposedSchedule::TransferFirst).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_proposed_leave_then_transfer_before_read_reinstalls() {
    proposed_leadership_transfer(ProposedSchedule::BeforeRead).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_proposed_schedule_matrix() {
    use ProposedSchedule::*;
    for schedule in [
        TwoTransfers,
        RetainThenExpire,
        TwiceExpired,
        TwoBackups,
        RedeliverOldFirst,
        RedeliverNewFirst,
        RedeliverTogether,
        EffectWhileReading,
        EffectWhileStorage,
        LoseBoth,
        NoCommit,
        NoQuorum,
        BadSecondAck,
    ] {
        proposed_leadership_transfer(schedule).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_redelivery_retries_lost_read_index() {
    proposed_leadership_transfer(ProposedSchedule::LoseFirstRead).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_redelivery_dispatch_survives_put_completion() {
    proposed_leadership_transfer(ProposedSchedule::EffectWhileDispatching).await;
}

#[test]
fn plan027_redelivery_does_not_delay_runtime_shutdown() {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_time()
        .start_paused(true)
        .build()
        .unwrap();
    let (held, mut resume) = mpsc::unbounded_channel();
    runtime.block_on(HELD_SHUTDOWN_DISPATCH.scope(
        held,
        proposed_leadership_transfer(ProposedSchedule::EffectWhileDispatching),
    ));
    let resume = resume
        .try_recv()
        .expect("transport is still blocked at shutdown");
    assert!(!resume.is_closed());
    let started = std::time::Instant::now();
    runtime.shutdown_timeout(Duration::from_secs(1));
    assert!(started.elapsed() < Duration::from_secs(1));
    assert!(resume.is_closed(), "runtime dropped the blocked peer send");
}

#[tokio::test(start_paused = true)]
async fn plan027_redelivery_adapts_to_quorum_latency() {
    for (delay, lose_first) in [(70, false), (150, false), (150, true)] {
        proposed_leadership_transfer(ProposedSchedule::SlowRead {
            delay,
            lose_first,
            transfer: false,
        })
        .await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_redelivery_resets_read_window_in_new_term() {
    proposed_leadership_transfer(ProposedSchedule::SlowRead {
        delay: 70,
        lose_first: false,
        transfer: true,
    })
    .await;
}

#[tokio::test(start_paused = true)]
async fn plan027_redelivery_linearizes_pending_successor() {
    proposed_leadership_transfer(ProposedSchedule::SuccessorBeforeEffect).await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_redelivery_prioritizes_interruption_over_ready_storage() {
    proposed_leadership_transfer(ProposedSchedule::StorageAndInterruptReady).await;
}

#[cfg(feature = "od7-read-trace")]
tokio::task_local! {
    static CANCEL_PREPARING_REDELIVERY: ();
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_6c_capture_redelivery_cancelled_before_late_apply() {
    eprintln!("PLAN027_6C_BEGIN CancelledRedelivery");
    CANCEL_PREPARING_REDELIVERY
        .scope(
            (),
            proposed_leadership_transfer(ProposedSchedule::EffectWhileStorage),
        )
        .await;
    eprintln!("PLAN027_6C_END CancelledRedelivery");
}

#[tokio::test(start_paused = true)]
async fn plan027_redelivery_then_foreign_epoch_reinstalls() {
    for lost in [false, true] {
        proposed_leadership_transfer(ProposedSchedule::RedeliveryThenReinstall { lost }).await;
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ProposedSchedule {
    RetireRead,
    Reinstalled,
    TransferFirst,
    BeforeRead,
    TwoTransfers,
    RetainThenExpire,
    TwiceExpired,
    TwoBackups,
    RedeliverOldFirst,
    RedeliverNewFirst,
    RedeliverTogether,
    EffectWhileReading,
    EffectWhileStorage,
    StorageAndInterruptReady,
    EffectWhileDispatching,
    LoseBoth,
    LoseFirstRead,
    SlowRead {
        delay: u64,
        lose_first: bool,
        transfer: bool,
    },
    SuccessorBeforeEffect,
    RedeliveryThenReinstall {
        lost: bool,
    },
    NoCommit,
    NoQuorum,
    BadSecondAck,
}

async fn proposed_leadership_transfer(schedule: ProposedSchedule) {
    proposed_leadership_transfer_via(schedule, false).await;
}

async fn proposed_leadership_transfer_via(schedule: ProposedSchedule, forwarded: bool) {
    use pending::journal_cost::{Cost, COST};
    use std::cell::Cell;
    use ProposedSchedule::*;

    let voters = [1, 2, 3];
    #[cfg(feature = "od7-read-trace")]
    let voters = if CANCEL_PREPARING_REDELIVERY.try_with(|_| ()).is_ok() {
        super::super::route_fixture::m3_voters()
    } else {
        voters
    };
    let backups = 1 + usize::from(matches!(schedule, TwoBackups | BadSecondAck));
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = Group::with_voters(voters, backups, |member, replication| {
        replica(member, replication, scope)
    })
    .await;
    let (dispatch, mut dispatched) = mpsc::unbounded_channel();
    if schedule == EffectWhileDispatching {
        backend.raft_transport = Arc::new(HeldRedelivery {
            other: backend.raft_transport.clone(),
            started: dispatch,
        });
    }
    #[cfg(feature = "od7-read-trace")]
    let cancelled_seed = if CANCEL_PREPARING_REDELIVERY.try_with(|_| ()).is_ok() {
        let seed = ClientRequestEnvelope::new("seed", put(b"seed"));
        let seed =
            backend.write_at_proven("tenant", &seed, 1024, Instant::now() + WRITE_WAIT, None);
        assert!(drive(&mut cluster, &mut messages, std::pin::pin!(seed))
            .await
            .is_ok());
        cluster.tick_node(voters[0]);
        Some(backend.raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition])
    } else {
        None
    };
    let raft = backend.raft.clone();
    let profile = deadline_profile();
    let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
    let ingress = forwarded.then(|| (cluster.node(3), fixture.transport.replicas[0].clone()));
    let (dispatcher, bridge) = dispatcher_for_put(backend, ingress);
    let (mut proposed, release) = fixture.owner.pause_put_reply();
    fixture
        .transport
        .hold_ack
        .store(schedule == RetainThenExpire, Ordering::Release);
    let ingress_deadline = Instant::now() + WRITE_WAIT;
    let attempt = dispatcher.dispatch_verified_request_with_deadline(
        &identity,
        ClientRequestEnvelope::new("proposed-leave-then-transfer", put(b"new")),
        Some(ingress_deadline),
    );
    #[cfg(feature = "od7-read-trace")]
    let attempt = async {
        if cancelled_seed.is_some() {
            crate::hc2::capture_m3_put(1, attempt, Clone::clone).await
        } else {
            attempt.await
        }
    };
    let owner_deadline = Arc::new(std::sync::OnceLock::new());
    let attempt = CAPTURE_PUT_DEADLINE.scope(owner_deadline.clone(), attempt);
    let write_cost = Cell::new(Cost::default());
    let attempt = COST.scope(Cell::new(Cost::default()), async {
        let response = attempt.await.result;
        write_cost.set(COST.with(Cell::get));
        if let Some(bridge) = &bridge {
            assert_eq!(bridge.calls.load(Ordering::Relaxed), 1);
            assert_eq!(write_cost.get().decisions, 1);
        }
        response
    });
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let attempt = put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, attempt),
    );
    #[cfg(feature = "od7-read-trace")]
    let mut attempt = Box::pin(attempt);
    #[cfg(not(feature = "od7-read-trace"))]
    let mut attempt = std::pin::pin!(attempt);
    let (initial, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    cluster.drain_until_idle(replies);
    if schedule == RetainThenExpire {
        tokio::select! {
            result = attempt.as_mut() => panic!("completed before initial ACK: {result:?}"),
            permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
        }
        cluster.request_leadership_transfer(1, 3).unwrap();
        cluster.tick_node(3);
        fixture.transport.hold_ack.store(false, Ordering::Release);
        fixture.transport.release.add_permits(1);
        let (_, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        cluster.drain_until_idle(replies);
    }
    let old = tokio::select! {
        result = attempt.as_mut() => panic!("completed before submission: {result:?}"),
        prefix = &mut proposed => prefix.unwrap(),
    };
    let deadline = *owner_deadline.get().expect("owner budget was captured");
    if forwarded {
        assert!(deadline <= ingress_deadline);
    } else {
        assert_eq!(deadline, ingress_deadline);
    }
    let mut late = raft.take_outbound_messages();
    assert!(!late.is_empty());
    let transfer = |cluster: &mut RuntimeRaftCluster| {
        cluster
            .request_leadership_transfer(voters[0], voters[2])
            .unwrap();
        cluster.tick_node(voters[2]);
        assert_eq!(cluster.leader_id(), Some(voters[2]));
    };
    let redelivery = matches!(
        schedule,
        RedeliverOldFirst
            | RedeliverNewFirst
            | RedeliverTogether
            | EffectWhileReading
            | EffectWhileStorage
            | StorageAndInterruptReady
            | EffectWhileDispatching
            | LoseBoth
            | LoseFirstRead
            | SlowRead { .. }
            | SuccessorBeforeEffect
            | RedeliveryThenReinstall { .. }
    );
    if redelivery || matches!(schedule, TransferFirst | TwoBackups) {
        transfer(&mut cluster);
    }
    if backups == 2 {
        start_wave(&mut cluster, &fixture.owner, unrelated);
    } else if !redelivery {
        leave_unrelated_member(&mut cluster, &fixture.owner, fixture.partition).await;
    }
    assert_eq!(
        raft.partition_snapshot().unwrap().epoch.value(),
        old.epoch.value() + u64::from(!redelivery)
    );
    if schedule == BeforeRead {
        transfer(&mut cluster);
    }
    if schedule == NoCommit {
        cluster.filters().add_filter(
            RaftPacketFilter::new()
                .to(3)
                .message_type(MessageType::MsgAppendResponse)
                .action(RaftFilterAction::Hold),
        );
        transfer(&mut cluster);
    }
    let hold_backup = matches!(
        schedule,
        Reinstalled | BeforeRead | TransferFirst | BadSecondAck
    );
    fixture
        .transport
        .hold_ack
        .store(hold_backup, Ordering::Release);
    release.send(()).unwrap();
    if redelivery {
        let [original]: [RaftWireMessage; 1] = late.try_into().unwrap();
        let mut old_message = original.decode().unwrap();
        assert_eq!(old_message.get_msg_type(), MessageType::MsgPropose);
        old_message.to = voters[2];
        let original = RaftWireMessage::encode(&old_message).unwrap();
        if let SlowRead {
            delay,
            lose_first,
            transfer,
        } = schedule
        {
            let mut replies = std::collections::VecDeque::new();
            let mut requests = 0;
            let repeated = loop {
                let ready_at = replies.front().map_or(deadline, |&(when, _)| when);
                tokio::select! {
                    biased;
                    result = attempt.as_mut() => panic!("no redelivery at {delay} ms: {result:?}"),
                    wire = messages.recv() => {
                        let wire = wire.unwrap();
                        match wire.decode().unwrap().get_msg_type() {
                            MessageType::MsgPropose => break wire,
                            MessageType::MsgReadIndex => {
                                requests += 1;
                                if transfer && requests == 2 {
                                    assert_eq!(wire.to, 3);
                                    cluster.request_leadership_transfer(3, 1).unwrap();
                                    cluster.tick_node(1);
                                    assert_eq!(cluster.leader_id(), Some(1));
                                    continue;
                                }
                                if transfer && requests > 2 {
                                    assert_eq!(wire.to, 1);
                                }
                                let reply = hold_response(&mut cluster, wire);
                                if !(lose_first && requests == 1) {
                                    replies.push_back((Instant::now() + Duration::from_millis(delay), reply));
                                }
                            }
                            kind => panic!("unexpected message {kind:?}"),
                        }
                    }
                    _ = tokio::time::sleep_until(ready_at), if !replies.is_empty() => {
                        cluster.drain_until_idle([replies.pop_front().unwrap().1]);
                    }
                }
            };
            let expected = match (transfer, delay) {
                (true, _) => 4,
                (false, 70) => 2,
                (false, _) => 3,
            };
            assert_eq!(
                requests, expected,
                "the window must restart in a newer term and grow only after timeouts"
            );
            assert_eq!(repeated.decode().unwrap().entries, old_message.entries);
            let leader = repeated.to;
            cluster.drain_until_idle([repeated]);
            cluster.tick_node(leader);
            assert_eq!(attempt.as_mut().await, Ok(ClientResponse::Stored));
            assert!(Instant::now() < deadline);
            assert_eq!(fixture.owner.owner_applies(), 1);
            for id in 1..=3 {
                let voter = cluster.node(id);
                assert_eq!(
                    voter
                        .command_envelopes()
                        .iter()
                        .filter(|row| {
                            row.command == hydracache::RaftMetadataCommand::CommitValuePrefix(old)
                        })
                        .count(),
                    1,
                );
            }
            assert!(
                messages.try_recv().is_err(),
                "only one repeat may be dispatched"
            );
            return;
        }
        let (mut fresh, mut replies) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert_ne!(fresh, initial);
        if let RedeliveryThenReinstall { lost } = schedule {
            let mut delayed = vec![original];
            if !lost {
                cluster.drain_until_idle(replies);
                let repeated = next_proposal(attempt.as_mut(), &mut messages).await;
                assert_eq!(repeated.decode().unwrap().entries, old_message.entries);
                delayed.push(repeated);
            }
            leave_unrelated_member(&mut cluster, &fixture.owner, old.partition).await;
            assert_eq!(
                drive(&mut cluster, &mut messages, attempt.as_mut()).await,
                Ok(ClientResponse::Stored),
            );
            let current = raft.partition_snapshot().unwrap().value_prefixes[&old.partition];
            assert!(current.epoch > old.epoch);
            assert_eq!(current.version, old.version);
            if forwarded {
                cluster.drain_until_idle(delayed);
                cluster.tick_node(3);
                for id in 1..=3 {
                    let cut = cluster.node(id).partition_snapshot().unwrap();
                    assert_eq!(cut.value_prefixes[&old.partition], current);
                }
                let expected = &[b"new".as_slice()];
                assert_eq!(
                    fixture.owner.assert_put_history(current, expected),
                    fixture.transport.replicas[0].assert_put_history(current, expected)
                );
            }
            assert_single_prefix_proposal(&cluster, current);
            assert_eq!(fixture.owner.owner_applies(), 2);
            #[cfg(feature = "od7-read-trace")]
            {
                let path = serde_json::to_value(paths.try_recv().unwrap()).unwrap();
                let reads: Vec<_> = std::iter::from_fn(|| reads.try_recv().ok()).collect();
                assert_eq!(path["continuations"].as_array().unwrap().len(), 1);
                eprintln!(
                    "PLAN027_REDELIVERY_M3 {}",
                    serde_json::json!({"case":format!("{schedule:?}"), "path":path, "reads":reads})
                );
            }
            return;
        }
        if schedule == LoseFirstRead {
            let first = fresh;
            let issued = Instant::now();
            drop(replies);
            (fresh, replies) =
                hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
            assert_ne!(fresh, first, "replacement ReadIndex has a fresh context");
            assert!(
                Instant::now() >= issued + Duration::from_millis(10),
                "replacement ReadIndex is rate limited"
            );
            assert_eq!(cluster.leader_id(), Some(3));
        }
        let mut storage =
            matches!(schedule, EffectWhileStorage | StorageAndInterruptReady).then(|| {
                fixture
                    .owner
                    .lane(old.partition)
                    .unwrap()
                    .storage
                    .try_lock()
                    .unwrap()
            });
        let resume_dispatch = if schedule == EffectWhileDispatching {
            cluster.drain_until_idle(replies);
            let resume = tokio::select! {
                result = attempt.as_mut() => panic!("completed before outbound dispatch: {result:?}"),
                held = dispatched.recv() => held.unwrap(),
            };
            cluster.drain_until_idle([original]);
            Some(resume)
        } else if matches!(
            schedule,
            EffectWhileReading | EffectWhileStorage | StorageAndInterruptReady
        ) {
            if storage.is_some() {
                cluster.drain_until_idle(replies);
                assert!(futures_util::poll!(attempt.as_mut()).is_pending());
            }
            #[cfg(feature = "od7-read-trace")]
            if CANCEL_PREPARING_REDELIVERY.try_with(|_| ()).is_ok() {
                assert!(storage.is_some());
                assert_eq!(
                    raft.partition_snapshot()
                        .unwrap()
                        .value_prefixes
                        .get(&old.partition),
                    cancelled_seed.as_ref()
                );
                drop(attempt);
                let path = serde_json::to_value(paths.try_recv().unwrap()).unwrap();
                let reads: Vec<_> = std::iter::from_fn(|| reads.try_recv().ok()).collect();
                let events = path["events"].as_array().unwrap();
                assert!(events
                    .iter()
                    .any(|row| row["stage"] == "redelivery" && row["outcome"] == "started"));
                assert_eq!(events.last().unwrap()["outcome"], "cancelled");
                assert!(path["continuity"]["effect_index"].is_null());
                assert_eq!(path["continuity"]["installations"][0]["flush"], "durable");
                drop(storage.take());
                cluster.drain_until_idle([original]);
                cluster.tick_node(voters[2]);
                let applied = raft.partition_snapshot().unwrap().value_prefixes[&old.partition];
                assert_eq!(applied, old);
                eprintln!(
                    "PLAN027_6C_M3 {}",
                    serde_json::json!({
                        "case":"CancelledRedelivery", "path":path, "reads":reads, "applied":applied
                    })
                );
                return;
            }
            if schedule == StorageAndInterruptReady {
                tokio::time::advance(deadline - Instant::now() - Duration::from_millis(1)).await;
            }
            cluster.drain_until_idle([original]);
            if schedule == StorageAndInterruptReady {
                drop(storage.take());
            }
            None
        } else {
            cluster.drain_until_idle(replies);
            let repeated = next_proposal(attempt.as_mut(), &mut messages).await;
            let mut repeated_message = repeated.decode().unwrap();
            assert_eq!(old_message.entries, repeated_message.entries);
            match schedule {
                RedeliverOldFirst => cluster.drain_until_idle([original, repeated]),
                LoseFirstRead => cluster.drain_until_idle([repeated]),
                RedeliverNewFirst => cluster.drain_until_idle([repeated, original]),
                RedeliverTogether => {
                    repeated_message
                        .entries
                        .extend_from_slice(&old_message.entries);
                    cluster.drain_until_idle([RaftWireMessage::encode(&repeated_message).unwrap()]);
                }
                LoseBoth | SuccessorBeforeEffect => {
                    let result = tokio::select! {
                        biased;
                        wire = messages.recv() => panic!("extra traffic in the same term: {wire:?}"),
                        result = attempt.as_mut() => result,
                    };
                    assert_unknown(result);
                    assert_eq!(Instant::now(), deadline);
                    assert!(!raft
                        .partition_snapshot()
                        .unwrap()
                        .value_prefixes
                        .contains_key(&old.partition));
                    if schedule == SuccessorBeforeEffect {
                        let successor = dispatcher.dispatch_verified_request_with_deadline(
                            &identity,
                            ClientRequestEnvelope::new("same-bytes-pending-put", put(b"new")),
                            Some(Instant::now() + WRITE_WAIT),
                        );
                        let mut successor = std::pin::pin!(async { successor.await.result });
                        let (_, replies) =
                            hold_round(&mut cluster, successor.as_mut(), &mut messages, false)
                                .await;
                        cluster.drain_until_idle(replies);
                        let held = next_proposal(successor.as_mut(), &mut messages).await;
                        assert_eq!(held.decode().unwrap().entries, old_message.entries);
                        cluster.drain_until_idle([repeated]);
                        cluster.tick_node(3);
                        assert_eq!(successor.await, Ok(ClientResponse::Stored));
                    } else {
                        cluster.drain_until_idle([original, repeated]);
                    }
                }
                _ => unreachable!(),
            }
            None
        };
        cluster.tick_node(3);
        if !matches!(schedule, LoseBoth | SuccessorBeforeEffect) {
            let result = tokio::select! {
                biased;
                wire = messages.recv() => panic!("traffic after the effect: {wire:?}"),
                result = attempt.as_mut() => result,
            };
            assert_eq!(result, Ok(ClientResponse::Stored));
            assert!(Instant::now() < deadline);
        }
        if let Some(resume) = resume_dispatch {
            if let Ok(held) = HELD_SHUTDOWN_DISPATCH.try_with(Clone::clone) {
                held.send(resume).unwrap();
                return;
            }
            resume
                .send(())
                .expect("outbound owned independently of the PUT");
            let repeated = messages.recv().await.unwrap();
            assert_eq!(repeated.decode().unwrap().entries, old_message.entries);
            cluster.drain_until_idle([repeated]);
            cluster.tick_node(3);
        }
        drop(storage);
        if schedule != SuccessorBeforeEffect {
            assert_eq!(fixture.owner.owner_applies(), 1);
            assert_eq!(fixture.transport.replicas[0].replica_applies(), 1);
            assert_eq!(
                fixture.transport.acks.lock().unwrap().len(),
                1,
                "one replica Apply"
            );
        }
        assert_eq!(write_cost.get().decisions, 1, "one write decision");
        assert_eq!(write_cost.get().installs, 1, "one installed image");
        for id in 1..=3 {
            let voter = cluster.node(id);
            assert_eq!(
                voter.partition_snapshot().unwrap().value_prefixes[&old.partition],
                old
            );
            assert_eq!(
                voter
                    .command_envelopes()
                    .iter()
                    .filter(|envelope| {
                        envelope.command == hydracache::RaftMetadataCommand::CommitValuePrefix(old)
                    })
                    .count(),
                1,
                "voter {id} applied the certificate more than once"
            );
        }
        let cursor = EventCursor {
            partition: old.partition,
            after: 0,
        };
        let owner = fixture.owner.local_member().clone();
        let event_poll = EventPoll {
            event_schema: EVENT_SCHEMA,
            scope: fixture.owner.repair_scope(),
            epoch: old.epoch,
            source: owner.clone(),
            target: owner,
            cursors: vec![cursor],
            key_prefix: Vec::new(),
            include_value: true,
        };
        let progress = fixture
            .owner
            .event_progress(cursor, old, &event_poll, 2)
            .unwrap()
            .unwrap();
        assert!(!progress.gap);
        assert_eq!(progress.through, 1);
        assert_eq!(progress.events.len(), 1);
        assert_eq!(progress.events[0].value.as_deref(), Some(b"new".as_slice()));
        assert!(fixture
            .owner
            .event_progress(
                EventCursor {
                    after: progress.through,
                    ..cursor
                },
                old,
                &event_poll,
                2
            )
            .unwrap()
            .is_none());
        #[cfg(feature = "od7-read-trace")]
        {
            let path = serde_json::to_value(paths.try_recv().unwrap()).unwrap();
            let continuity = &path["continuity"];
            assert_eq!(continuity["proposals"].as_array().unwrap().len(), 1);
            assert_eq!(
                continuity["redeliveries"].as_array().map_or(0, Vec::len),
                usize::from(!matches!(
                    schedule,
                    EffectWhileReading | EffectWhileStorage | StorageAndInterruptReady
                ))
            );
            if schedule == StorageAndInterruptReady {
                assert!(
                    path["events"].as_array().unwrap().iter().any(|row| {
                        row["stage"] == "redelivery" && row["outcome"] == "cut_changed"
                    }),
                    "interruption must win over the ready storage guard: {}",
                    path["events"]
                );
            }
            let reads: Vec<_> = std::iter::from_fn(|| reads.try_recv().ok()).collect();
            if schedule == EffectWhileReading {
                assert!(reads.iter().any(|row| row["outcome"] == "cancelled"));
            }
            if !matches!(schedule, SuccessorBeforeEffect | StorageAndInterruptReady) {
                eprintln!(
                    "PLAN027_REDELIVERY_M3 {}",
                    serde_json::json!({"case":format!("{schedule:?}"), "path":path, "reads":reads})
                );
            }
        }
        if schedule == LoseBoth {
            let successor = async {
                dispatcher
                    .dispatch_verified_request_with_deadline(
                        &identity,
                        ClientRequestEnvelope::new("same-bytes-new-put", put(b"new")),
                        Some(Instant::now() + WRITE_WAIT),
                    )
                    .await
                    .result
            };
            assert_eq!(
                drive(&mut cluster, &mut messages, std::pin::pin!(successor)).await,
                Ok(ClientResponse::Stored),
            );
            let new = raft.partition_snapshot().unwrap().value_prefixes[&old.partition];
            assert_eq!(
                new.version,
                old.version + 1,
                "the new call needs its own effect"
            );
            assert_eq!(new.previous, old.digest);
            assert_ne!(new.digest, old.digest);
        }
        return;
    }
    let mut late_before = Some(late.clone());
    if matches!(schedule, RetireRead | Reinstalled | TwoTransfers) {
        let (retired, replies) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert_ne!(retired, initial);
        if schedule == Reinstalled {
            cluster.drain_until_idle(replies);
            drive(&mut cluster, &mut messages, std::pin::pin!(async {
                tokio::select! {
                    reply = attempt.as_mut() => panic!("completed before replacement ACK: {reply:?}"),
                    permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
                }
            })).await;
            assert_eq!(fixture.owner.owner_applies(), 2);
            transfer(&mut cluster);
            cluster.drain_until_idle(late_before.take().unwrap());
            assert!(!raft
                .partition_snapshot()
                .unwrap()
                .value_prefixes
                .contains_key(&fixture.partition));
            fixture.transport.hold_ack.store(false, Ordering::Release);
            fixture.transport.release.add_permits(1);
        } else {
            transfer(&mut cluster);
            cluster.drain_until_idle(replies);
            if schedule == TwoTransfers {
                let (_, replies) =
                    hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
                cluster.request_leadership_transfer(3, 1).unwrap();
                cluster.tick_node(1);
                cluster.drain_until_idle(replies);
            }
        }
    }
    if schedule != NoCommit {
        let (fresh, replies) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert_ne!(fresh, initial);
        if schedule != NoQuorum {
            cluster.drain_until_idle(replies);
        }
    }
    if matches!(schedule, NoCommit | NoQuorum | BadSecondAck) {
        if schedule == BadSecondAck {
            tokio::select! {
                result = attempt.as_mut() => panic!("completed before the first replacement ACK: {result:?}"),
                permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
            }
            fixture.transport.corrupt_ack.store(true, Ordering::Release);
            fixture.transport.hold_ack.store(false, Ordering::Release);
            fixture.transport.release.add_permits(1);
        }
        tokio::select! {
            biased;
            message = messages.recv() => panic!("unexpected proposal or proof: {:?}", message.unwrap().decode().unwrap().get_msg_type()),
            result = attempt.as_mut() => assert_unknown(result),
        }
        if schedule != BadSecondAck {
            assert_eq!(Instant::now(), deadline);
        }
        assert_eq!(
            fixture.owner.owner_applies(),
            1 + u64::from(schedule == BadSecondAck)
        );
        for backup in &fixture.transport.replicas {
            assert_eq!(
                backup.replica_applies(),
                1 + u64::from(schedule == BadSecondAck)
            );
        }
        assert!(!raft
            .partition_snapshot()
            .unwrap()
            .value_prefixes
            .contains_key(&fixture.partition));
        #[cfg(feature = "od7-read-trace")]
        {
            let path = serde_json::to_value(paths.try_recv().unwrap()).unwrap();
            assert_eq!(path["continuity"]["proposals"].as_array().unwrap().len(), 1);
            let count = std::iter::from_fn(|| reads.try_recv().ok())
                .filter(|row| row["stage"] == "issued")
                .count();
            assert_eq!(
                count,
                1 + usize::from(matches!(schedule, NoQuorum | BadSecondAck))
            );
        }
        return;
    }
    if matches!(schedule, BeforeRead | TransferFirst) {
        tokio::select! {
            result = attempt.as_mut() => panic!("completed before replacement ACK: {result:?}"),
            permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
        }
        cluster.drain_until_idle(late_before.take().unwrap());
        assert!(!raft
            .partition_snapshot()
            .unwrap()
            .value_prefixes
            .contains_key(&fixture.partition));
        fixture.transport.hold_ack.store(false, Ordering::Release);
        fixture.transport.release.add_permits(1);
    }
    if schedule == TwiceExpired {
        let (mut second, release_second) = fixture.owner.pause_put_reply();
        let second = tokio::select! {
            result = attempt.as_mut() => panic!("completed before second submission: {result:?}"),
            prefix = &mut second => prefix.unwrap(),
        };
        assert_ne!(second, old);
        late.extend(raft.take_outbound_messages());
        start_wave(&mut cluster, &fixture.owner, unrelated);
        release_second.send(()).unwrap();
        let (_, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        cluster.drain_until_idle(replies);
    }
    assert_eq!(
        drive(&mut cluster, &mut messages, attempt.as_mut()).await,
        Ok(ClientResponse::Stored)
    );
    let snapshot = raft.partition_snapshot().unwrap();
    let current = snapshot.value_prefixes[&fixture.partition];
    assert_ne!(current, old);
    assert_eq!(current.epoch, snapshot.epoch);
    cluster.drain_until_idle(late_before.into_iter().flatten().chain(late));
    assert_eq!(
        raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition],
        current
    );
    assert_eq!(
        fixture.owner.owner_applies(),
        2 + u64::from(schedule == TwiceExpired)
    );
    let image = fixture.owner.assert_put_history(current, &[b"new"]);
    for backup in &fixture.transport.replicas {
        assert_eq!(
            backup.replica_applies(),
            2 + u64::from(matches!(
                schedule,
                Reinstalled | RetainThenExpire | TwiceExpired
            ))
        );
        assert_eq!(backup.assert_put_history(current, &[b"new"]), image);
    }
    assert_single_prefix_proposal(&cluster, current);
    #[cfg(feature = "od7-read-trace")]
    {
        let rows: Vec<_> = std::iter::from_fn(|| reads.try_recv().ok()).collect();
        let path = serde_json::to_value(paths.try_recv().unwrap()).unwrap();
        let installs = path["continuity"]["installations"].as_array().unwrap();
        assert_eq!(
            installs.len(),
            2 + usize::from(schedule == TwiceExpired),
            "continuation installation count"
        );
        for (index, install) in installs.iter().enumerate() {
            assert_eq!(install["number"], index + 1);
            assert_eq!(
                install["kind"],
                if index == 0 { "write" } else { "continuation" }
            );
            assert_eq!(install["flush"], "durable");
            assert_eq!(
                install["image"]["value_sha256"],
                serde_json::json!(crate::imap_value_repair::bytes_digest(b"new"))
            );
            assert_eq!(install["image"]["prefix"]["version"], old.version);
            assert_eq!(
                install["image"]["prefix"]["previous"],
                serde_json::json!(old.previous)
            );
        }
        assert_eq!(
            path["continuity"]["proposals"].as_array().unwrap().len(),
            2 + usize::from(schedule == TwiceExpired)
        );
        assert_eq!(
            rows.iter().filter(|row| row["stage"] == "issued").count(),
            2 + match schedule {
                TwoTransfers => 2,
                RetireRead | Reinstalled | RetainThenExpire | TwiceExpired => 1,
                _ => 0,
            }
        );
        eprintln!(
            "PLAN027_INSTALLED_M3 {}",
            serde_json::json!({"case":match schedule {
                RetireRead => "ProposedLeaveThenTransfer",
                Reinstalled => "ProposedLeaveReinstallThenTransfer",
                TransferFirst => "ProposedTransferThenLeave",
                BeforeRead => "ProposedLeaveTransferBeforeRead",
                TwoTransfers => "ProposedLeaveTwoTransfers",
                RetainThenExpire => "RetainedProposalExpires",
                TwiceExpired => "TwoExpiredProposals",
                TwoBackups => "ProposedTransferTwoBackups",
                RedeliverOldFirst | RedeliverNewFirst | RedeliverTogether | EffectWhileReading
                | EffectWhileStorage | StorageAndInterruptReady | EffectWhileDispatching
                | LoseBoth | LoseFirstRead
                | SlowRead { .. } | SuccessorBeforeEffect | RedeliveryThenReinstall { .. }
                | NoCommit | NoQuorum | BadSecondAck => unreachable!(),
            }, "path":path, "reads":rows})
        );
    }
    if schedule == RetireRead {
        let (ns, key) = parts();
        let read = dispatcher.dispatch_verified_request_with_deadline(
            &identity,
            ClientRequestEnvelope::new("after-stale-envelope", ClientRequest::Get { ns, key }),
            Some(Instant::now() + WRITE_WAIT),
        );
        assert_eq!(
            drive(&mut cluster, &mut messages, std::pin::pin!(read))
                .await
                .result,
            Ok(ClientResponse::Value {
                value: Some(b"new".to_vec())
            })
        );
        let next = dispatcher.dispatch_verified_request_with_deadline(
            &identity,
            ClientRequestEnvelope::new("next-after-stale-envelope", put(b"next")),
            Some(Instant::now() + WRITE_WAIT),
        );
        assert_eq!(
            drive(&mut cluster, &mut messages, std::pin::pin!(next))
                .await
                .result,
            Ok(ClientResponse::Stored)
        );
        let prefix = raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition];
        assert_eq!(prefix.previous, current.digest);
        assert_eq!(
            fixture.owner.assert_put_history(prefix, &[b"new", b"next"]),
            fixture.transport.replicas[0].assert_put_history(prefix, &[b"new", b"next"])
        );
    }
}

async fn leave_unrelated_member(
    cluster: &mut RuntimeRaftCluster,
    owner: &ValueReplica,
    partition: PartitionId,
) {
    use hydracache::ClusterControlPlane;

    let leader_id = cluster.leader_id().unwrap();
    let leader = cluster.node(leader_id);
    let before = leader.partition_snapshot().unwrap();
    let placement = owner.placement(&before, partition).unwrap();
    let leaving = before
        .members
        .iter()
        .find(|member| {
            member.node_id != placement.primary.node
                && placement
                    .backups
                    .iter()
                    .all(|backup| backup.node != member.node_id)
        })
        .unwrap();
    let mut leave = std::pin::pin!(leader.leave(&leaving.node_id, leaving.generation));
    assert!(futures_util::poll!(leave.as_mut()).is_pending());
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(leader_id);
    leave.await.unwrap();
    assert_eq!(cluster.leader_id(), Some(leader_id));
}

#[tokio::test(start_paused = true)]
async fn plan027_installed_leave_then_leadership_transfer() {
    installed_leadership_transfer(InstalledSchedule::InterruptedRead).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_installed_transfer_retains_with_both_backups() {
    installed_leadership_transfer(InstalledSchedule::BothBackups).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_installed_transfer_waits_for_current_term_until_original_deadline() {
    installed_leadership_transfer(InstalledSchedule::Uncommitted).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_installed_transfer_before_reinstall_read() {
    installed_leadership_transfer(InstalledSchedule::BeforeRead).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_installed_transfer_after_reinstall_ack_retains_new_image() {
    installed_leadership_transfer(InstalledSchedule::AfterReinstall).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_installed_second_transfer_retires_the_first_leaders_read() {
    installed_leadership_transfer(InstalledSchedule::TwoTransfers).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_installed_new_read_without_quorum_keeps_original_deadline() {
    installed_leadership_transfer(InstalledSchedule::NoQuorum).await;
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum InstalledSchedule {
    InterruptedRead,
    BeforeRead,
    AfterReinstall,
    BothBackups,
    TwoTransfers,
    NoQuorum,
    Uncommitted,
}

async fn installed_leadership_transfer(schedule: InstalledSchedule) {
    installed_leadership_transfer_via(schedule, false).await;
}

async fn installed_leadership_transfer_via(schedule: InstalledSchedule, forwarded: bool) {
    use InstalledSchedule::*;

    let leave = matches!(schedule, InterruptedRead | BeforeRead | AfterReinstall);
    let backups = 1 + usize::from(schedule == BothBackups);
    let hold_commit = schedule == Uncommitted;
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::with_backup_count(backups, |member, replication| {
        replica(member, replication, scope)
    })
    .await;
    assert_eq!(cluster.leader_id(), Some(1));
    let before = backend.raft.partition_snapshot().unwrap();
    fixture.transport.hold_ack.store(true, Ordering::Release);
    let profile = deadline_profile();
    let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
    let raft = backend.raft.clone();
    let ingress = forwarded.then(|| (cluster.node(3), fixture.transport.replicas[0].clone()));
    let (dispatcher, bridge) = dispatcher_for_put(backend, ingress);
    let deadline = Instant::now() + WRITE_WAIT;
    let op = dispatcher.dispatch_verified_request_with_deadline(
        &identity,
        ClientRequestEnvelope::new("leave-then-transfer", put(b"new")),
        Some(deadline),
    );
    let owner_deadline = Arc::new(std::sync::OnceLock::new());
    let op = CAPTURE_PUT_DEADLINE.scope(owner_deadline.clone(), op);
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (capture_read, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let op = put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_read, op),
    );
    use pending::journal_cost::{Cost, COST};
    let op = COST.scope(std::cell::Cell::new(Cost::default()), async {
        let reply = op.await.result;
        (reply, COST.with(std::cell::Cell::get))
    });
    let mut op = std::pin::pin!(op);
    for slot in 0..backups {
        if slot != 0 {
            fixture.transport.release.add_permits(1);
        }
        drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("completed before original ACK {slot}: {reply:?}"),
                    permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
                }
            }),
        )
        .await;
    }
    assert_eq!(fixture.owner.owner_applies(), 1);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 1);
    if leave {
        use hydracache::ClusterControlPlane;
        let placement = fixture.owner.placement(&before, fixture.partition).unwrap();
        let leaving = before
            .members
            .iter()
            .find(|member| {
                member.node_id != placement.primary.node
                    && placement
                        .backups
                        .iter()
                        .all(|backup| backup.node != member.node_id)
            })
            .unwrap();
        // The fixture uses sequential voter IDs and assigns voter 1 to the
        // remaining member outside the writer's owner/backup pair.
        let leader = cluster.node(1);
        let mut leave = std::pin::pin!(leader.leave(&leaving.node_id, leaving.generation));
        assert!(futures_util::poll!(leave.as_mut()).is_pending());
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(1);
        leave.await.unwrap();
        assert_eq!(cluster.leader_id(), Some(1));
    }
    let left = raft.partition_snapshot().unwrap();
    assert_eq!(left.epoch.value(), before.epoch.value() + u64::from(leave));
    assert_eq!(left.term, before.term);
    fixture.transport.hold_ack.store(false, Ordering::Release);
    let late =
        if matches!(schedule, InterruptedRead | AfterReinstall) {
            fixture.transport.release.add_permits(1);
            let interrupted = tokio::select! {
                reply = &mut op => panic!("completed before the new epoch ReadIndex: {reply:?}"),
                packet = messages.recv() => packet.unwrap(),
            };
            assert_eq!(
                interrupted.decode().unwrap().get_msg_type(),
                MessageType::MsgReadIndex
            );
            if schedule == InterruptedRead {
                cluster.filters().add_filter(
                    RaftPacketFilter::new()
                        .from(1)
                        .to(2)
                        .message_type(MessageType::MsgReadIndexResp)
                        .action(RaftFilterAction::Hold),
                );
                cluster.drain_until_idle([interrupted]);
                let [late]: [_; 1] = cluster.filters().release_held().try_into().unwrap();
                cluster.filters().recover();
                Some(late)
            } else {
                fixture.transport.hold_ack.store(true, Ordering::Release);
                cluster.drain_until_idle([interrupted]);
                drive(&mut cluster, &mut messages, std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("completed before replacement ACK: {reply:?}"),
                    permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
                }
            })).await;
                fixture.transport.hold_ack.store(false, Ordering::Release);
                None
            }
        } else {
            None
        };
    if hold_commit {
        cluster.filters().add_filter(
            RaftPacketFilter::new()
                .to(2)
                .message_type(MessageType::MsgAppendResponse)
                .action(RaftFilterAction::Hold),
        );
    }
    let transfer = cluster.node(1).transfer_leadership(2).unwrap();
    assert!(transfer.iter().any(|message| {
        let message = message.decode().unwrap();
        message.to == 2 && message.get_msg_type() == MessageType::MsgTimeoutNow
    }));
    cluster.drain_until_idle(transfer);
    cluster.tick_node(2);
    assert_eq!(cluster.leader_id(), Some(2));
    assert!(raft.partition_snapshot().unwrap().term > left.term);
    cluster.drain_until_idle(late);
    if schedule != InterruptedRead {
        fixture.transport.release.add_permits(1);
    }
    assert_eq!(
        fixture.owner.owner_applies(),
        1 + u64::from(schedule == AfterReinstall)
    );
    assert!(!raft
        .partition_snapshot()
        .unwrap()
        .value_prefixes
        .contains_key(&fixture.partition));

    if hold_commit {
        for delay in [0, 5, 10, 20] {
            tokio::time::advance(Duration::from_millis(delay)).await;
            assert!(futures_util::poll!(op.as_mut()).is_pending());
            assert!(
                messages.try_recv().is_err(),
                "ReadIndex before current-term commit"
            );
            assert_eq!(fixture.transport.probe_calls.load(Ordering::Relaxed), 0);
        }
        let (reply, cost) = drive(&mut cluster, &mut messages, op.as_mut()).await;
        assert_eq!(reply, Err(ambiguous()));
        assert_eq!((cost.decisions, cost.installs), (1, 1));
        let captured = *owner_deadline.get().expect("owner budget was captured");
        if forwarded {
            assert!(captured <= deadline);
        } else {
            assert_eq!(captured, deadline);
        }
        assert_eq!(Instant::now(), captured);
        assert!(!raft
            .partition_snapshot()
            .unwrap()
            .value_prefixes
            .contains_key(&fixture.partition));
        #[cfg(feature = "od7-read-trace")]
        assert_eq!(
            std::iter::from_fn(|| reads.try_recv().ok())
                .filter(|row| row["stage"] == "issued")
                .count(),
            1
        );
        return;
    }
    if matches!(schedule, TwoTransfers | NoQuorum) {
        let first = tokio::select! {
            result = &mut op => panic!("completed before the new leader's ReadIndex: {result:?}"),
            packet = messages.recv() => packet.unwrap(),
        };
        assert_eq!(
            first.decode().unwrap().get_msg_type(),
            MessageType::MsgHeartbeat
        );
        if schedule == NoQuorum {
            let (reply, cost) = op.await;
            assert_eq!(reply, Err(ambiguous()));
            assert_eq!((cost.decisions, cost.installs), (1, 1));
            assert_eq!(Instant::now(), deadline);
            assert!(!raft
                .partition_snapshot()
                .unwrap()
                .value_prefixes
                .contains_key(&fixture.partition));
            return;
        }
        cluster.request_leadership_transfer(2, 3).unwrap();
        cluster.tick_node(3);
        assert_eq!(cluster.leader_id(), Some(3));
        cluster.drain_until_idle([first]);
    }
    let (reply, cost) = drive(&mut cluster, &mut messages, op.as_mut()).await;
    assert_eq!(reply, Ok(ClientResponse::Stored));
    if let Some(bridge) = bridge {
        assert_eq!(bridge.calls.load(Ordering::Relaxed), 1);
        assert!(Instant::now() < deadline);
    }
    let installs = 1 + usize::from(leave);
    assert_eq!((cost.decisions, cost.installs), (1, installs));
    let prefix = raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition];
    assert_eq!(prefix.epoch, left.epoch);
    assert_eq!(fixture.owner.owner_applies(), installs as u64);
    let acks = fixture.transport.acks.lock().unwrap();
    let copies = 2 + usize::from(schedule == AfterReinstall);
    assert_eq!(acks.len(), copies * backups);
    let image = fixture.owner.assert_put_history(prefix, &[b"new"]);
    for (slot, backup) in fixture.transport.replicas.iter().enumerate() {
        assert_eq!(backup.replica_applies(), copies as u64);
        assert_eq!(acks[slot].prefix.epoch, before.epoch);
        for ack in acks[slot + backups..].iter().step_by(backups) {
            assert_eq!(ack.prefix, prefix);
            assert_eq!(ack.replica, backup.local);
        }
        assert_eq!(backup.assert_put_history(prefix, &[b"new"]), image);
    }
    assert_single_prefix_proposal(&cluster, prefix);
    for voter in 1..=3 {
        assert_eq!(cluster.node(voter).command_envelopes().iter().filter(|entry| {
            matches!(entry.command, hydracache::RaftMetadataCommand::CommitValuePrefix(value)
                if value.partition == fixture.partition)
        }).count(), 1);
    }
    #[cfg(feature = "od7-read-trace")]
    {
        let path = paths.try_recv().unwrap();
        let rows: Vec<_> = std::iter::from_fn(|| reads.try_recv().ok()).collect();
        assert_eq!(
            rows.iter().filter(|row| row["stage"] == "issued").count(),
            2 + usize::from(matches!(
                schedule,
                InterruptedRead | AfterReinstall | TwoTransfers
            ))
        );
        eprintln!(
            "PLAN027_INSTALLED_M3 {}",
            serde_json::json!({"case": match schedule {
                InterruptedRead => "InstalledLeaveThenTransfer",
                BeforeRead => "InstalledTransferBeforeRead",
                AfterReinstall => "InstalledTransferAfterReinstall",
                BothBackups => "InstalledRetainBothBackups",
                TwoTransfers => "InstalledTwoTransfers",
                NoQuorum | Uncommitted => unreachable!(),
            }, "path":path, "reads": rows})
        );
    }
}

#[derive(Clone, Copy, Debug)]
enum Cut {
    Flush,
    Ack,
    Configuration,
    BackupBehind,
    BackupBehindAfterFlush,
}

#[cfg(feature = "od7-read-trace")]
fn event<'a>(path: &'a put_path::Path, stage: &str, outcome: &str) -> &'a put_path::Event {
    path.events
        .iter()
        .find(|event| event.stage == stage && event.outcome == outcome)
        .unwrap_or_else(|| panic!("missing {stage}/{outcome} in {:?}", path.events))
}

async fn before_proposal(cut: Cut) -> Result<AppliedOutcome, ClientErrorEnvelope> {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let before = backend.raft.partition_snapshot().unwrap();
    let ahead = matches!(cut, Cut::BackupBehind | Cut::BackupBehindAfterFlush);
    if ahead {
        cluster.filters().add_filter(
            RaftPacketFilter::new()
                .recv(3)
                .action(RaftFilterAction::Hold),
        );
    }
    if matches!(cut, Cut::BackupBehind) {
        start_wave_on_quorum(&mut cluster, &fixture.owner, unrelated, 3);
    }
    if matches!(cut, Cut::Flush | Cut::BackupBehindAfterFlush) {
        // The journal runs its flush hook synchronously. Drive the real Raft
        // cluster there with the same already-open runtimes.
        let leader = cluster.node(1);
        let follower = cluster.node(2);
        let backup = cluster.node(3);
        let owner = fixture.owner.clone();
        fixture.owner.journal.before_next_flush(move || {
            let view = leader.partition_snapshot().unwrap();
            let roles = owner.placement(&view, unrelated).unwrap();
            let epoch = ClusterEpoch::new(view.epoch.value() + 1);
            let command = hydracache::PrimaryRebalanceCommand::Start {
                id: epoch,
                scope: [4; 32],
                sync_backups: 1,
                tasks: vec![hydracache::PrimaryTransferTask {
                    partition: unrelated,
                    source: roles.primary,
                    target: roles.backups[0].clone(),
                    recovery: false,
                }],
            };
            leader.propose_primary_rebalance(command).unwrap();
            let mut queue = std::collections::VecDeque::from(leader.take_outbound_messages());
            while let Some(packet) = queue.pop_front() {
                let target = match packet.decode().unwrap().to {
                    1 => &leader,
                    2 => &follower,
                    3 if !ahead => &backup,
                    3 => continue,
                    id => panic!("unexpected voter {id}"),
                };
                queue.extend(target.step(packet).unwrap());
            }
            assert_eq!(follower.partition_snapshot().unwrap().epoch, epoch);
            Ok(())
        });
    }
    let hold_ack = matches!(cut, Cut::Ack | Cut::Configuration);
    fixture
        .transport
        .hold_ack
        .store(hold_ack, Ordering::Release);
    let input = ClientRequestEnvelope::new("plan027", put(b"new"));
    let deadline = Instant::now() + WRITE_WAIT;
    let (route, watch) = backend.watch_put_route(fixture.partition).unwrap();
    let op = backend.write_at_direct_route(
        "tenant",
        &input,
        1024,
        deadline,
        CheckedPutRoute {
            epoch: route.epoch,
            watch,
        },
        |snapshot, leader| {
            (leader == Some(1) && snapshot.term == route.term).then_some(snapshot.epoch)
        },
    );
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (capture_read, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let op = put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_read, op),
    );
    use pending::journal_cost::{Cost, COST};
    let op = COST.scope(std::cell::Cell::new(Cost::default()), async {
        let result = op.await;
        (result, COST.with(std::cell::Cell::get))
    });
    let mut op = std::pin::pin!(op);
    if hold_ack {
        drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("before backup ACK: {reply:?}"),
                    permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
                }
            }),
        )
        .await;
        if matches!(cut, Cut::Ack) {
            start_wave(&mut cluster, &fixture.owner, unrelated);
        } else {
            cluster.propose_remove_voter(1, 3).unwrap();
            cluster.tick_node(1);
            assert_eq!(
                backend.raft.partition_snapshot().unwrap().epoch,
                before.epoch
            );
        }
        fixture.transport.hold_ack.store(false, Ordering::Release);
        fixture.transport.release.add_permits(1);
    }
    let (reply, cost) = drive(&mut cluster, &mut messages, op.as_mut()).await;
    let owner = backend.raft.partition_snapshot().unwrap();
    let (journal_reads, installs) = match cut {
        Cut::Flush => (5, 2),
        Cut::Ack => (6, 2),
        Cut::Configuration => (5, 1),
        Cut::BackupBehind => (3, 1),
        Cut::BackupBehindAfterFlush => (2, 1),
    };
    eprintln!(
        "{cut:?} owner journal reads={} installs={} decisions={}",
        cost.reads, cost.installs, cost.decisions
    );
    assert_eq!(
        cost,
        Cost {
            reads: journal_reads,
            installs,
            decisions: 1
        }
    );
    let backup = cluster.node(3).partition_snapshot().unwrap();
    assert_eq!(Instant::now() >= deadline, ahead);
    eprintln!("{cut:?} before={:?} owner={:?}/{}/{} backup={:?}/{}/{} owner_applies={} backup_applies={} ACK={:?} reply={reply:?}", before.epoch, owner.epoch, owner.applied_index, owner.commit_index, backup.epoch, backup.applied_index, backup.commit_index, fixture.owner.owner_applies(), fixture.transport.replicas[0].replica_applies(), fixture.transport.acks.lock().unwrap());
    #[cfg(feature = "od7-read-trace")]
    {
        let path = paths.try_recv().unwrap();
        let rows: Vec<_> = std::iter::from_fn(|| reads.try_recv().ok()).collect();
        eprintln!(
            "PLAN027_5A_M3 {}",
            serde_json::json!({"case":format!("{cut:?}"), "path":path, "reads": rows})
        );

        if matches!(cut, Cut::Flush | Cut::BackupBehindAfterFlush) {
            event(&path, "local_flush", "durable");
            let refusal = event(&path, "local_authority", "refused");
            assert_eq!(refusal.epoch, Some(before.epoch.value() + 1));
            assert!(path.fence_refusal.unwrap().epoch_changed);
        }
        if hold_ack {
            let refusal = event(&path, "proposal", "refused");
            assert_eq!(refusal.term, Some(before.term));
            let fence = path.fence_refusal.unwrap();
            assert_eq!(fence.epoch_changed, matches!(cut, Cut::Ack));
            assert_eq!(
                fence.configuration_changed,
                matches!(cut, Cut::Configuration)
            );
            assert!(!fence.precondition);
        }
        if !matches!(cut, Cut::BackupBehind) {
            let [attempt] = path.continuations.as_slice() else {
                panic!("expected one continuation: {:?}", path.continuations);
            };
            assert_eq!(attempt.epoch, owner.epoch.value());
            assert_eq!(attempt.image, 1);
            assert_eq!(attempt.previous_acks.len(), usize::from(hold_ack));
            assert_ne!(attempt.context, path.proof_context);
            if ahead {
                assert!(attempt.probes.len() > 1);
                assert!(attempt.probes.iter().all(|probe| probe.slot == 0));
                assert!(attempt.prepared.is_none());
                event(&path, "continuation", "coverage_refused");
            } else {
                assert_eq!(attempt.probes.len(), 1);
                assert!(attempt.local_image_exact);
                assert_eq!(attempt.durable, !matches!(cut, Cut::Configuration));
                assert_eq!(path.replica_acks.len(), 1);
                assert_eq!(
                    path.replica_acks[0].prefix,
                    attempt.prepared.as_ref().unwrap().prefix
                );
            }
        }
    }
    if !ahead && reply.is_ok() {
        let final_prefix = owner.value_prefixes[&fixture.partition];
        assert_eq!(
            reply,
            Ok((ClientResponse::Stored, Some(final_prefix.into())))
        );
        assert_eq!(final_prefix.version, 1);
        assert_eq!(final_prefix.epoch, owner.epoch);
        let voters = if matches!(cut, Cut::Configuration) {
            2
        } else {
            3
        };
        for voter in 1..=voters {
            assert_eq!(
                cluster
                    .node(voter)
                    .command_envelopes()
                    .iter()
                    .filter(|entry| {
                        entry.command
                            == hydracache::RaftMetadataCommand::CommitValuePrefix(final_prefix)
                    })
                    .count(),
                1
            );
        }
        let installs = if matches!(cut, Cut::Configuration) {
            1
        } else {
            2
        };
        assert_eq!(fixture.owner.owner_applies(), installs);
        let acks = fixture.transport.acks.lock().unwrap();
        assert_eq!(acks.len(), 1 + usize::from(hold_ack));
        assert_eq!(acks.last().unwrap().prefix, final_prefix);
        if hold_ack {
            assert_eq!(
                acks[0].prefix == final_prefix,
                matches!(cut, Cut::Configuration)
            );
        }
    }
    if ahead {
        assert_eq!(owner.epoch.value(), backup.epoch.value() + 1);
        assert_eq!(fixture.transport.replicas[0].replica_applies(), 0);
        let last = fixture.transport.last.lock().unwrap();
        if matches!(cut, Cut::BackupBehind) {
            assert_eq!(last.as_ref().unwrap().epoch(), owner.epoch.value());
        } else {
            assert!(
                last.is_none(),
                "the stale local fence must precede ReplicaApply"
            );
        }
    }
    reply
}

fn start_wave_on_quorum(
    cluster: &mut RuntimeRaftCluster,
    owner: &ValueReplica,
    unrelated: PartitionId,
    behind: u64,
) {
    let epoch = super::super::route_fixture::propose_wave(cluster, owner, unrelated);
    cluster.tick_node(cluster.leader_id().unwrap());
    for node in (1..=3).filter(|node| *node != behind) {
        assert_eq!(
            cluster.node(node).partition_snapshot().unwrap().epoch,
            epoch
        );
    }
    assert_ne!(
        cluster.node(behind).partition_snapshot().unwrap().epoch,
        epoch
    );
}

#[tokio::test(start_paused = true)]
async fn plan027_epoch_after_local_flush() {
    assert_eq!(
        before_proposal(Cut::Flush).await.unwrap().0,
        ClientResponse::Stored
    );
}

#[tokio::test(start_paused = true)]
async fn plan027_epoch_after_exact_ack() {
    assert_eq!(
        before_proposal(Cut::Ack).await.unwrap().0,
        ClientResponse::Stored
    );
}

#[tokio::test(start_paused = true)]
async fn plan027_configuration_before_first_proposal() {
    assert_eq!(
        before_proposal(Cut::Configuration).await.unwrap().0,
        ClientResponse::Stored
    );
}

#[tokio::test(start_paused = true)]
async fn plan027_current_backup_one_epoch_behind_before_apply() {
    assert_eq!(before_proposal(Cut::BackupBehind).await, Err(ambiguous()));
}

#[tokio::test(start_paused = true)]
async fn plan027_current_backup_one_epoch_behind_at_local_fence() {
    assert_eq!(
        before_proposal(Cut::BackupBehindAfterFlush).await,
        Err(ambiguous())
    );
}

#[tokio::test(start_paused = true)]
async fn plan027_current_route_advanced_before_initial_issue() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let before = backend.raft.partition_snapshot().unwrap();
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let after = backend.raft.partition_snapshot().unwrap();
    assert_eq!(after.term, before.term);
    assert_eq!(after.epoch.value(), before.epoch.value() + 1);
    let input = ClientRequestEnvelope::new("route-advanced", put(b"new"));
    let deadline = Instant::now() + WRITE_WAIT;
    let op = backend.write_at_proven("tenant", &input, 1024, deadline, Some(before.epoch));
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let op = put_path::CAPTURE.scope(capture, op);
    let reply = drive(&mut cluster, &mut messages, std::pin::pin!(op)).await;
    assert!(Instant::now() < deadline);
    assert_eq!(fixture.owner.owner_applies(), 0);
    #[cfg(feature = "od7-read-trace")]
    {
        let path = paths.try_recv().unwrap();
        let completed = event(&path, "read_index", "completed");
        assert_eq!(
            (completed.term, completed.epoch),
            (Some(after.term), Some(after.epoch.value()))
        );
        assert!(path.proof_context.is_some());
        event(&path, "prepare", "route_epoch_refused");
        assert!(!path
            .events
            .iter()
            .any(|event| event.stage == "local_install"));
    }
    assert_eq!(reply, Err(before_apply()));
}

async fn joint_commit(
    put_first: bool,
    transitions: usize,
    fault: catchup::Fault,
) -> Result<AppliedOutcome, ClientErrorEnvelope> {
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let seed = ClientRequestEnvelope::new("seed", put(b"seed"));
    let seed = backend.write_at_proven("tenant", &seed, 1024, Instant::now() + WRITE_WAIT, None);
    drive(&mut cluster, &mut messages, std::pin::pin!(seed))
        .await
        .unwrap();
    cluster.tick_node(1);
    let before = backend.raft.partition_snapshot().unwrap();
    assert_eq!(before.applied_index, before.commit_index);
    let prior = before.value_prefixes[&fixture.partition];
    if fault != catchup::Fault::None {
        backend.value_transport = Some(Arc::new(catchup::Calls::new(
            fixture.transport.clone(),
            0,
            ClusterEpoch::new(before.epoch.value() + transitions as u64),
            fault,
        )));
    }
    let (checkpoint, release) = fixture.owner.pause_put_reply();
    let input = ClientRequestEnvelope::new("joint", put(b"new"));
    let deadline = Instant::now() + WRITE_WAIT;
    let op = backend.write_at_proven("tenant", &input, 1024, deadline, None);
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let op = put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, op),
    );
    let mut op = std::pin::pin!(op);
    let prefix = drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = &mut op => panic!("completed before proposal: {reply:?}"),
                prefix = checkpoint => prefix.unwrap(),
            }
        }),
    )
    .await;
    let outbound = backend.raft.take_outbound_messages();
    assert_eq!(outbound.len(), 1);
    let proposal = outbound[0].decode().unwrap();
    assert_eq!(proposal.get_msg_type(), MessageType::MsgPropose);
    assert_eq!((proposal.from, proposal.to), (2, 1));
    let filters = cluster.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .recv(1)
            .message_type(MessageType::MsgAppendResponse)
            .action(RaftFilterAction::Hold),
    );
    let start = |cluster: &mut RuntimeRaftCluster| {
        super::super::route_fixture::propose_wave(cluster, &fixture.owner, unrelated)
    };
    let first_epoch = if put_first {
        cluster.drain_until_idle(outbound);
        start(&mut cluster)
    } else {
        let epoch = start(&mut cluster);
        cluster.drain_until_idle(outbound);
        epoch
    };
    assert_eq!(
        cluster.node(1).partition_snapshot().unwrap().applied_index,
        before.applied_index
    );
    let end = before.applied_index + 2;
    let covering = filters
        .release_held()
        .into_iter()
        .find(|packet| {
            let wire = packet.decode().unwrap();
            wire.from == 2 && !wire.reject && wire.index == end
        })
        .expect("one ACK covers both P and Start");
    filters.recover();
    cluster.drain_until_idle([covering]);
    cluster.tick_node(1);
    let expected = if put_first { prefix } else { prior };
    for node in 1..=3 {
        let cut = cluster.node(node).partition_snapshot().unwrap();
        assert_eq!(
            (cut.applied_index, cut.commit_index, cut.epoch),
            (end, end, first_epoch)
        );
        assert_eq!(cut.value_prefixes[&prefix.partition], expected);
    }
    let applied = fixture.transport.last.lock().unwrap().clone().unwrap();
    assert_eq!(applied.mutation.certificate(), prefix);
    assert_eq!(
        fixture
            .transport
            .acks
            .lock()
            .unwrap()
            .last()
            .unwrap()
            .prefix,
        prefix
    );
    let history: &[&[u8]] = if put_first {
        &[b"seed", b"new"]
    } else {
        &[b"seed"]
    };
    for copy in [&fixture.owner, &fixture.transport.replicas[0]] {
        assert_eq!(
            copy.assert_put_history(expected, history),
            fixture.owner.assert_put_history(expected, history)
        );
        if !put_first {
            assert!(copy.journal.has_pending(&applied.mutation).unwrap());
        }
    }
    let leader = cluster.node(1);
    for i in 1..transitions {
        if i % 2 == 1 {
            let view = leader.partition_snapshot().unwrap();
            leader
                .propose_primary_rebalance(hydracache::PrimaryRebalanceCommand::Cancel {
                    id: view.primary_rebalance.unwrap().id,
                    at_epoch: view.epoch,
                })
                .unwrap();
            cluster.drain_until_idle(leader.take_outbound_messages());
        } else {
            start(&mut cluster);
        }
        cluster.tick_node(1);
    }
    let cut = backend.raft.partition_snapshot().unwrap();
    assert_eq!(cut.epoch.value(), prefix.epoch.value() + transitions as u64);
    assert_eq!(cut.value_prefixes[&prefix.partition], expected);
    release.send(()).unwrap();
    let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
    assert!(Instant::now() < deadline);
    assert_single_prefix_proposal(&cluster, prefix);
    if let Ok((ClientResponse::Stored, Some(version))) = &reply {
        let final_prefix =
            backend.raft.partition_snapshot().unwrap().value_prefixes[&prefix.partition];
        assert_eq!(*version, final_prefix.into());
        assert_eq!(final_prefix.version, prefix.version);
        assert_eq!(
            final_prefix.epoch,
            if put_first { prefix.epoch } else { cut.epoch }
        );
        assert_single_prefix_proposal(&cluster, final_prefix);
        let last = fixture.transport.last.lock().unwrap().clone().unwrap();
        let mut original = applied.mutation.clone();
        original.record.epoch = final_prefix.epoch;
        assert_eq!(last.mutation, original);
        assert_eq!(last.mutation.certificate(), final_prefix);
        assert_eq!(fixture.owner.owner_applies(), if put_first { 2 } else { 3 });
        let acks = fixture.transport.acks.lock().unwrap();
        assert_eq!(
            acks.iter().map(|ack| ack.prefix).collect::<Vec<_>>(),
            if put_first {
                vec![prior, prefix]
            } else if fault == catchup::Fault::Reply {
                vec![prior, prefix, final_prefix, final_prefix]
            } else {
                vec![prior, prefix, final_prefix]
            }
        );
        drop(acks);
        for copy in [&fixture.owner, &fixture.transport.replicas[0]] {
            copy.assert_put_history(final_prefix, &[b"seed", b"new"]);
        }
    }
    #[cfg(feature = "od7-read-trace")]
    {
        let path = paths.try_recv().unwrap();
        let rows: Vec<_> = std::iter::from_fn(|| reads.try_recv().ok()).collect();
        let case = if put_first {
            "FirstApplied"
        } else {
            "StartBefore"
        };
        if !put_first {
            event(&path, "certificate", "epoch_changed_without_exact");
            let [attempt] = path.continuations.as_slice() else {
                panic!("expected one attempt at the latest epoch");
            };
            assert_eq!(attempt.invalidated, Some((first_epoch.value(), end - 1)));
            assert_eq!(attempt.epoch, cut.epoch.value());
            assert!(attempt.durable);
        }
        eprintln!(
            "PLAN027_5A_M3 {}",
            serde_json::json!({"case":case,"path":path,"reads":rows})
        );
    }
    eprintln!("put_first={put_first} term={} leader=1 indices={}..={end} after={}/{} prior={prior:?} P={prefix:?} certified={expected:?} wave={:?} remaining={:?} reply={reply:?}", cut.term, end - 1, cut.applied_index, cut.commit_index, cut.primary_rebalance.as_ref().map(|wave| wave.id), deadline - Instant::now());
    reply
}

#[tokio::test(start_paused = true)]
async fn plan027_start_before_prefix_reinstalls_once() {
    assert!(joint_commit(true, 1, catchup::Fault::None).await.is_ok());
    assert_eq!(
        joint_commit(false, 1, catchup::Fault::None)
            .await
            .unwrap()
            .0,
        ClientResponse::Stored
    );
}

#[tokio::test(start_paused = true)]
async fn plan027_five_disjoint_transitions() {
    assert!(joint_commit(true, 5, catchup::Fault::None).await.is_ok());
    assert_eq!(
        joint_commit(false, 5, catchup::Fault::None)
            .await
            .unwrap()
            .0,
        ClientResponse::Stored
    );
}

#[tokio::test(start_paused = true)]
async fn plan027_apply_fails_after_exact_coverage() {
    for fault in [
        catchup::Fault::Request,
        catchup::Fault::Reply,
        catchup::Fault::Storage,
    ] {
        let reply = joint_commit(false, 1, fault).await;
        assert!(
            matches!(reply, Ok((ClientResponse::Stored, Some(_)))),
            "{fault:?}: {reply:?}"
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_catchup_rejects_bad_ack_after_reinstall() {
    for fault in [catchup::Fault::Decode, catchup::Fault::Ack] {
        assert_eq!(joint_commit(false, 1, fault).await, Err(ambiguous()));
    }
}

#[cfg(feature = "od7-read-trace")]
async fn exact_leave(
    order: Option<bool>,
    owner_leads: bool,
    block_watch: bool,
    remove_leader: bool,
    expire: bool,
) -> (Result<AppliedOutcome, ClientErrorEnvelope>, put_path::Path) {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    let leader = if owner_leads { 2 } else { 3 };
    cluster.request_leadership_transfer(1, leader).unwrap();
    cluster.tick_node(leader);
    assert_eq!(cluster.leader_id(), Some(leader));
    let blocked = block_watch.then(|| {
        backend
            .watch_put_route(fixture.partition)
            .unwrap()
            .1
            .unwrap()
    });
    let before = backend.raft.partition_snapshot().unwrap();
    assert_eq!(before.applied_index, before.commit_index);
    let (checkpoint, release) = fixture.owner.pause_put_reply();
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    let (read_capture, mut reads) = tokio::sync::mpsc::unbounded_channel();
    let request = ClientRequestEnvelope::new("plan027-c", put(b"exact"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut op = std::pin::pin!(put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(
            read_capture,
            backend.write_at_proven("tenant", &request, 1024, deadline, None),
        ),
    ));
    let prefix = drive(&mut cluster, &mut messages, std::pin::pin!(async { tokio::select! { result = &mut op => panic!("completed before proposal: {result:?}"), prefix = checkpoint => prefix.unwrap(), } })).await;
    cluster.drain_until_idle(backend.raft.take_outbound_messages());
    cluster.tick_node(leader);
    let exact = backend.raft.partition_snapshot().unwrap();
    assert_eq!(exact.value_prefixes[&prefix.partition], prefix);
    assert_eq!(exact.applied_index, before.applied_index + 1);
    let placement = fixture.owner.placement(&exact, prefix.partition).unwrap();
    let outside = ClusterNodeId::from("a");
    assert_ne!(placement.primary.node, outside);
    assert_ne!(placement.backups[0].node, outside);
    if order != Some(true) {
        cluster.propose_remove_voter(leader, 1).unwrap();
        cluster.tick_node(leader);
        assert_eq!(
            backend.raft.partition_snapshot().unwrap().epoch,
            exact.epoch
        );
    }
    if order.is_some() {
        let runtime = cluster.node(leader);
        let generation = exact
            .members
            .iter()
            .find(|member| member.node_id == outside)
            .unwrap()
            .generation;
        let mut leave = std::pin::pin!(runtime.leave(&outside, generation));
        assert!(futures_util::poll!(leave.as_mut()).is_pending());
        cluster.drain_until_idle(runtime.take_outbound_messages());
        assert!(leave.await.unwrap().is_some());
        cluster.tick_node(leader);
    }
    if order == Some(true) {
        cluster.propose_remove_voter(leader, 1).unwrap();
        cluster.tick_node(leader);
    }
    let after = backend.raft.partition_snapshot().unwrap();
    assert_eq!(after.term, before.term);
    let mut voters = backend.raft.voter_ids().unwrap();
    voters.sort_unstable();
    assert_eq!(voters, vec![2, 3]);
    assert_eq!(cluster.leader_id(), Some(leader));
    assert_eq!(
        after.epoch.value(),
        before.epoch.value() + u64::from(order.is_some())
    );
    assert_eq!(
        after.applied_index,
        exact.applied_index + 1 + u64::from(order.is_some())
    );
    assert_eq!(after.applied_index, after.commit_index);
    assert_eq!(after.value_prefixes[&prefix.partition], prefix);
    let current = fixture.owner.placement(&after, prefix.partition).unwrap();
    assert_eq!(
        (current.primary, current.backups),
        (placement.primary, placement.backups)
    );
    if remove_leader {
        cluster.propose_remove_voter(leader, leader).unwrap();
        cluster.tick_node(leader);
        assert!(!backend.raft.voter_ids().unwrap().contains(&leader));
    }
    assert!(Instant::now() < deadline);
    if expire {
        tokio::time::advance(deadline - Instant::now()).await;
    }
    release.send(()).unwrap();
    let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
    let path = paths.try_recv().unwrap();
    if let [attempt] = path.confirmations.as_slice() {
        let issued = std::iter::from_fn(|| reads.try_recv().ok())
            .filter(|row| row["stage"] == "issued")
            .collect::<Vec<_>>();
        let [initial, confirmation] = issued.as_slice() else {
            panic!("expected the initial and confirmation reads: {issued:?}");
        };
        assert_eq!(initial["context"].as_str(), path.proof_context.as_deref());
        assert_eq!(confirmation["context"].as_str(), attempt.context.as_deref());
        assert_eq!(
            confirmation["authority"]["configuration_index"].as_u64(),
            attempt.configuration_index
        );
    }
    eprintln!("leave_first={order:?} owner_leads={owner_leads} block_watch={block_watch} term={} leader={leader} P={prefix:?} exact={} after={} reply={reply:?} path={}", after.term, exact.applied_index, after.applied_index, serde_json::to_string(&path).unwrap());
    drop(blocked);
    (reply, path)
}

#[cfg(feature = "od7-read-trace")]
async fn assert_confirmed_in_new_configuration(order: Option<bool>) {
    for owner_leads in [false, true] {
        let (reply, path) = exact_leave(order, owner_leads, false, false, false).await;
        let [attempt] = path.confirmations.as_slice() else {
            panic!("expected a fresh confirmation in the new configuration, reply={reply:?}");
        };
        let decision = attempt.decision.as_ref().expect("confirmation decision");
        assert_eq!(Some(decision.term), path.start_term);
        assert_eq!(decision.leader, if owner_leads { 2 } else { 3 });
        assert_eq!(
            attempt.epoch,
            attempt.install_epoch + u64::from(order.is_some())
        );
        assert_eq!(
            decision.configuration_index,
            attempt.effect_index + if order == Some(true) { 2 } else { 1 }
        );
        assert_eq!(
            attempt.configuration_index,
            Some(decision.configuration_index)
        );
        assert!(attempt.candidate_index >= decision.configuration_index);
        assert!(attempt.proof_index.unwrap() >= attempt.candidate_index);
        assert_eq!(decision.applied, decision.commit);
        assert!(decision.applied >= attempt.proof_index.unwrap());
        assert!(decision.remaining_ns > 0);
        assert_ne!(
            attempt.context.as_deref().expect("confirmation context"),
            path.proof_context.as_deref().expect("initial context")
        );
        assert_eq!(attempt.probes.len(), 1);
        assert!(matches!(
            attempt.probes[0].response,
            Some(super::super::super::confirmation_trace::ProbeResponse::Echo { .. })
        ));
        assert_eq!(
            attempt.outcome,
            super::super::super::confirmation_trace::Outcome::Confirmed
        );
        assert_eq!(reply.unwrap().0, ClientResponse::Stored);
    }
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_exact_leave_then_remove_voter() {
    assert_confirmed_in_new_configuration(Some(true)).await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_exact_remove_voter_then_leave() {
    assert_confirmed_in_new_configuration(Some(false)).await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_configuration_only_requires_new_confirmation() {
    assert_confirmed_in_new_configuration(None).await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_configuration_only_keeps_ordinary_reply_without_watch() {
    let (reply, path) = exact_leave(None, false, true, false, false).await;
    assert_eq!(reply.unwrap().0, ClientResponse::Stored);
    assert!(path.confirmations.is_empty());
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_trace_distinguishes_missing_watch_and_revocation() {
    let (missing_reply, missing) = exact_leave(Some(true), false, true, false, false).await;
    let (revoked_reply, revoked) = exact_leave(Some(true), false, false, true, false).await;
    assert_eq!(missing_reply, Err(ambiguous()));
    assert_eq!(revoked_reply, Err(ambiguous()));
    event(&missing, "certificate", "epoch_changed_exact");
    let missing = serde_json::to_value(missing).unwrap();
    assert_eq!(missing["continuity"]["candidate_refusal"], "missing_watch");
    assert!(missing["continuity"]["registration"].is_null());
    let revoked = serde_json::to_value(revoked).unwrap();
    assert_eq!(revoked["continuity"]["candidate_refusal"], "revoked");
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_trace_keeps_routed_watch_on_early_refusal() {
    let Group {
        fixture, backend, ..
    } = Group::new().await;
    let partition = fixture.partition;
    let (route, watch) = backend.watch_put_route(partition).unwrap();
    assert!(watch.is_some());
    let _writer = fixture
        .owner
        .lane(partition)
        .unwrap()
        .writer
        .try_acquire()
        .unwrap();
    let request = ClientRequestEnvelope::new("busy", put(b"new"));
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    let result = put_path::CAPTURE
        .scope(
            capture,
            backend.write_at_forwarded_put(
                "tenant",
                &request,
                1024,
                Instant::now() + WRITE_WAIT,
                CheckedPutRoute {
                    epoch: route.epoch,
                    watch,
                },
                |view, _| Some(view.epoch),
            ),
        )
        .await;
    assert_eq!(result, Err(before_apply()));
    let path = paths.try_recv().unwrap();
    event(&path, "owner", "partition_busy");
    let path = serde_json::to_value(path).unwrap();
    assert_eq!(
        path["continuity"]["registration"]["cut"]["epoch"],
        route.epoch.value()
    );
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_trace_records_reused_pending_exclusion() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let request = ClientRequestEnvelope::new("reuse", put(b"same"));
    let deadline = Instant::now() + WRITE_WAIT;
    let invoke = || backend.write_at_proven("tenant", &request, 1024, deadline, None);
    let (checkpoint, release) = fixture.owner.pause_put_reply();
    let mut first = Box::pin(invoke());
    let prefix = drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                result = &mut first => panic!("completed before first proposal: {result:?}"),
                prefix = checkpoint => prefix.unwrap(),
            }
        }),
    )
    .await;
    drop(first);
    drop(release);
    let unsent = backend.raft.take_outbound_messages();
    assert_eq!(unsent.len(), 1);
    assert_eq!(
        unsent[0].decode().unwrap().get_msg_type(),
        MessageType::MsgPropose
    );
    assert!(!backend
        .raft
        .partition_snapshot()
        .unwrap()
        .value_prefixes
        .contains_key(&prefix.partition));

    let (checkpoint, release) = fixture.owner.pause_put_reply();
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    let mut retry = std::pin::pin!(put_path::CAPTURE.scope(capture, invoke()));
    let retried = drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                result = &mut retry => panic!("completed before retry proposal: {result:?}"),
                prefix = checkpoint => prefix.unwrap(),
            }
        }),
    )
    .await;
    assert_eq!(retried, prefix);
    assert!(
        backend
            .watch_put_route(prefix.partition)
            .unwrap()
            .1
            .is_some(),
        "the retry must have released its guard by the proposal"
    );
    cluster.drain_until_idle(backend.raft.take_outbound_messages());
    cluster.tick_node(1);
    start_wave(&mut cluster, &fixture.owner, unrelated);
    assert_eq!(
        backend.raft.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
        prefix
    );
    release.send(()).unwrap();
    assert_eq!(
        drive(&mut cluster, &mut messages, retry.as_mut()).await,
        Err(ambiguous())
    );
    let path = paths.try_recv().unwrap();
    event(&path, "certificate", "epoch_changed_exact");
    assert!(path.confirmations.is_empty());
    let path = serde_json::to_value(path).unwrap();
    assert_eq!(path["continuity"]["candidate_refusal"], "reused_pending");
    assert_eq!(
        path["continuity"]["registration"]["cut"]["epoch"],
        prefix.epoch.value()
    );
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_trace_records_configuration_revocation_before_candidate() {
    let (_, path) = exact_leave(Some(false), false, false, true, false).await;
    assert!(path.confirmations.is_empty());
    assert_eq!(
        serde_json::to_value(path).unwrap()["continuity"]["revocation"]["reason"],
        "configuration_changed"
    );
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_trace_distinguishes_deadline_from_revocation() {
    let (reply, path) = exact_leave(Some(true), false, false, false, true).await;
    assert_eq!(reply, Err(ambiguous()));
    assert!(path.confirmations.is_empty());
    let path = serde_json::to_value(path).unwrap();
    assert_eq!(path["decision_remaining_ns"], 0);
    assert_eq!(path["continuity"]["candidate_refusal"], "deadline_expired");
    assert!(path["continuity"]["revocation"].is_null());
}

#[tokio::test(start_paused = true)]
async fn plan027_watch_after_completing_predecessor() {
    watch_after_completing_predecessor(false).await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_recovery_uses_proof_after_completing_predecessor() {
    watch_after_completing_predecessor(true).await;
}

async fn watch_after_completing_predecessor(refuse_successor: bool) {
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let (checkpoint, release) = fixture.owner.pause_put_reply();
    let deadline = Instant::now() + WRITE_WAIT;
    let first = ClientRequestEnvelope::new("first", put(b"first"));
    let mut op = Box::pin(backend.write_at_proven("tenant", &first, 1024, deadline, None));
    let prior = drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = &mut op => panic!("completed before first proposal: {reply:?}"),
                prefix = checkpoint => prefix.unwrap(),
            }
        }),
    )
    .await;
    drop(op);
    drop(release);
    assert_eq!(backend.raft.take_outbound_messages().len(), 1);
    if refuse_successor {
        let epoch = backend.raft.partition_snapshot().unwrap().epoch;
        backend.value_transport = Some(Arc::new(catchup::Calls::new(
            fixture.transport.clone(),
            0,
            epoch,
            catchup::Fault::SuccessorRequest,
        )));
    }
    let second = ClientRequestEnvelope::new("second", put(b"second"));
    let (checkpoint, release) = fixture.owner.pause_put_reply();
    let op = backend.write_at_proven("tenant", &second, 1024, deadline, None);
    #[cfg(feature = "od7-read-trace")]
    let (capture_path, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (capture_read, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let op = put_path::CAPTURE.scope(
        capture_path,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_read, op),
    );
    let mut op = Box::pin(op);
    let prefix = drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = &mut op => panic!("completed before second proposal: {reply:?}"),
                prefix = checkpoint => prefix.unwrap(),
            }
        }),
    )
    .await;
    assert_eq!(prefix.previous, prior.digest);
    assert_eq!(
        backend.raft.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
        prior
    );
    cluster.drain_until_idle(backend.raft.take_outbound_messages());
    cluster.tick_node(1);
    if !refuse_successor {
        start_wave(&mut cluster, &fixture.owner, unrelated);
    }
    release.send(()).unwrap();
    let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
    assert_eq!(reply, Ok((ClientResponse::Stored, Some(prefix.into()))));
    #[cfg(feature = "od7-read-trace")]
    {
        let path = paths.try_recv().unwrap();
        let recorded = serde_json::to_value(&path).unwrap();
        assert_eq!(
            recorded["continuity"]["registration"]["prior"],
            serde_json::to_value(prior).unwrap()
        );
        assert_eq!(
            recorded["predecessor_read"]["prefix"],
            serde_json::to_value(prior).unwrap()
        );
        let case = if refuse_successor {
            let successor_context = path
                .predecessor_read
                .as_ref()
                .unwrap()
                .context
                .as_deref()
                .unwrap();
            assert_ne!(path.proof_context.as_deref(), Some(successor_context));
            let [failed, repeated] = path.replica_applies.as_slice() else {
                panic!("expected a refusal followed by an exact retry of the successor");
            };
            let recovery = failed.recovery.as_ref().unwrap();
            assert_eq!(recovery.context, successor_context);
            assert_eq!(recovery.probes.len(), 1);
            assert_eq!(failed.expected, repeated.expected);
            assert_eq!(repeated.response.as_ref(), Some(&repeated.expected));
            "PredecessorApplyRetried"
        } else {
            "Predecessor"
        };
        let rows: Vec<_> = std::iter::from_fn(|| reads.try_recv().ok()).collect();
        eprintln!(
            "PLAN027_5A_M3 {}",
            serde_json::json!({"case":case,"path":path,"reads":rows})
        );
    }
    assert_single_prefix_proposal(&cluster, prefix);
    assert_eq!(fixture.owner.owner_applies(), 3); // original, predecessor completion, second PUT
    fixture
        .owner
        .assert_put_history(prefix, &[b"first", b"second"]);
}

#[tokio::test(start_paused = true)]
async fn plan027_configuration_after_submit_waits_for_exact_prefix() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    cluster.request_leadership_transfer(1, 3).unwrap();
    cluster.tick_node(3);
    assert_eq!(cluster.leader_id(), Some(3));
    let (checkpoint, release) = fixture.owner.pause_put_reply();
    let input = ClientRequestEnvelope::new("same-epoch", put(b"new"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut op = Box::pin(backend.write_at_proven("tenant", &input, 1024, deadline, None));
    let prefix = drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = &mut op => panic!("completed before proposal: {reply:?}"),
                prefix = checkpoint => prefix.unwrap(),
            }
        }),
    )
    .await;
    let proposal = backend.raft.take_outbound_messages();
    assert_eq!(proposal.len(), 1);
    assert_eq!(
        proposal[0].decode().unwrap().get_msg_type(),
        MessageType::MsgPropose
    );
    cluster.propose_remove_voter(3, 1).unwrap();
    cluster.tick_node(3);
    assert_eq!(
        backend.raft.partition_snapshot().unwrap().epoch,
        prefix.epoch
    );
    release.send(()).unwrap();
    tokio::select! {
        reply = &mut op => panic!("completed before application of P: {reply:?}"),
        packet = messages.recv() => panic!("extra request before application of P: {packet:?}"),
        () = tokio::time::sleep(Duration::from_millis(20)) => {},
    }
    assert_eq!(fixture.owner.owner_applies(), 1);
    assert_eq!(fixture.transport.acks.lock().unwrap().len(), 1);
    cluster.drain_until_idle(proposal);
    cluster.tick_node(3);
    assert_eq!(
        drive(&mut cluster, &mut messages, op.as_mut()).await,
        Ok((ClientResponse::Stored, Some(prefix.into())))
    );
    assert_eq!(fixture.owner.owner_applies(), 1);
    assert_eq!(fixture.transport.acks.lock().unwrap().len(), 1);
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum ReplacementFault {
    None,
    LastAck,
    Flush,
}

#[tokio::test(start_paused = true)]
async fn plan027_reinstall_requires_all_original_backups_and_flush() {
    for backups in 1..=2 {
        for fault in [
            ReplacementFault::None,
            ReplacementFault::LastAck,
            ReplacementFault::Flush,
        ] {
            let Group {
                mut cluster,
                fixture,
                backend,
                mut messages,
                unrelated,
            } = Group::with_backup_count(backups, |who, config| replica(who, config, scope)).await;
            fixture.transport.hold_ack.store(true, Ordering::Release);
            let input = ClientRequestEnvelope::new("all-backups", put(b"new"));
            let deadline = Instant::now() + WRITE_WAIT;
            let mut op = Box::pin(backend.write_at_proven("tenant", &input, 1024, deadline, None));
            async fn wait_for_ack(
                op: impl std::future::Future<Output = Result<AppliedOutcome, ClientErrorEnvelope>>,
                transport: &PeerTransport,
            ) {
                tokio::select! {
                    reply = op => panic!("completed before ACK checkpoint: {reply:?}"),
                    permit = transport.entered.acquire() => permit.unwrap().forget(),
                }
            }
            for slot in 0..backups {
                // Both copies already installed before we change the epoch at the last ACK.
                drive(
                    &mut cluster,
                    &mut messages,
                    std::pin::pin!(wait_for_ack(op.as_mut(), &fixture.transport)),
                )
                .await;
                if slot + 1 < backups {
                    fixture.transport.release.add_permits(1);
                }
            }
            let old = fixture
                .transport
                .last
                .lock()
                .unwrap()
                .clone()
                .unwrap()
                .mutation;
            start_wave(&mut cluster, &fixture.owner, unrelated);
            if fault == ReplacementFault::Flush {
                fixture.owner.journal.before_next_flush(|| {
                    Err(CacheError::Backend("replacement flush fault".into()))
                });
                fixture.transport.hold_ack.store(false, Ordering::Release);
            } else if fault == ReplacementFault::LastAck && backups == 1 {
                fixture.transport.corrupt_ack.store(true, Ordering::Release);
            }
            fixture.transport.release.add_permits(1);
            if fault != ReplacementFault::Flush {
                for slot in 0..backups {
                    drive(
                        &mut cluster,
                        &mut messages,
                        std::pin::pin!(wait_for_ack(op.as_mut(), &fixture.transport)),
                    )
                    .await;
                    assert!(fixture
                        .owner
                        .lane(fixture.partition)
                        .unwrap()
                        .writer
                        .try_acquire()
                        .is_err());
                    assert!(backend.raft.take_outbound_messages().is_empty());
                    if fault == ReplacementFault::LastAck && slot + 2 == backups {
                        fixture.transport.corrupt_ack.store(true, Ordering::Release);
                    }
                    fixture.transport.release.add_permits(1);
                }
            }
            let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
            let current = backend.raft.partition_snapshot().unwrap();
            let acks = fixture.transport.acks.lock().unwrap();
            assert_eq!(
                acks.len(),
                backups
                    * if fault == ReplacementFault::Flush {
                        1
                    } else {
                        2
                    }
            );
            assert_eq!(
                fixture.owner.owner_applies(),
                if fault == ReplacementFault::Flush {
                    1
                } else {
                    2
                }
            );
            if fault == ReplacementFault::None {
                let certificate = current.value_prefixes[&fixture.partition];
                assert_eq!(
                    reply,
                    Ok((ClientResponse::Stored, Some(certificate.into())))
                );
                let mut next = old.clone();
                next.record.epoch = current.epoch;
                assert_eq!(certificate, next.certificate());
                for (ack, backup) in acks[backups..].iter().zip(&next.backups) {
                    assert_eq!((&ack.replica, ack.prefix), (backup, certificate));
                }
                assert_single_prefix_proposal(&cluster, certificate);
            } else {
                assert_eq!(reply, Err(ambiguous()), "{fault:?}, {backups} backups");
                assert!(!current.value_prefixes.contains_key(&fixture.partition));
            }
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_reinstall_keeps_the_original_decision_deadline() {
    for offset in [-1, 0, 1] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let (checkpoint, release) = fixture.owner.pause_put_reply();
        fixture.transport.hold_ack.store(true, Ordering::Release);
        let budget = Duration::from_millis(100);
        let deadline = Instant::now() + budget;
        let input = ClientRequestEnvelope::new("reinstall-deadline", put(b"new"));
        let mut op = Box::pin(backend.write_at_proven("tenant", &input, 1024, deadline, None));
        drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("completed before old ACK: {reply:?}"),
                    permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
                }
            }),
        )
        .await;
        start_wave(&mut cluster, &fixture.owner, unrelated);
        fixture.transport.hold_ack.store(false, Ordering::Release);
        fixture.transport.release.add_permits(1);
        let prefix = drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("completed before replacement proposal: {reply:?}"),
                    prefix = checkpoint => prefix.unwrap(),
                }
            }),
        )
        .await;
        cluster.drain_until_idle(backend.raft.take_outbound_messages());
        cluster.tick_node(1);
        assert_eq!(
            backend.raft.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
            prefix
        );
        let decision_at =
            (deadline - Duration::from_nanos(1)) + Duration::from_nanos((offset + 1) as u64);
        tokio::time::advance(decision_at - Instant::now()).await;
        release.send(()).unwrap();
        assert_eq!(
            op.await,
            if offset < 0 {
                Ok((ClientResponse::Stored, Some(prefix.into())))
            } else {
                Err(ambiguous())
            },
            "D{offset:+}ns"
        );
        assert_single_prefix_proposal(&cluster, prefix);
        assert!(fixture
            .owner
            .lane(prefix.partition)
            .unwrap()
            .writer
            .try_acquire()
            .is_ok());
    }
}

fn cancel_wave(cluster: &mut RuntimeRaftCluster) -> ClusterEpoch {
    let leader = cluster.leader_id().unwrap();
    let runtime = cluster.node(leader);
    let view = runtime.partition_snapshot().unwrap();
    runtime
        .propose_primary_rebalance(hydracache::PrimaryRebalanceCommand::Cancel {
            id: view.primary_rebalance.unwrap().id,
            at_epoch: view.epoch,
        })
        .unwrap();
    cluster.drain_until_idle(runtime.take_outbound_messages());
    cluster.tick_node(leader);
    runtime.partition_snapshot().unwrap().epoch
}

#[tokio::test(start_paused = true)]
async fn plan027_continuation_read_index_refused_by_another_epoch() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    fixture.transport.hold_ack.store(true, Ordering::Release);
    let input = ClientRequestEnvelope::new("two-barriers", put(b"new"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut op = Box::pin(backend.write_at_proven("tenant", &input, 1024, deadline, None));
    drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = &mut op => panic!("completed before initial ACK: {reply:?}"),
                permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
            }
        }),
    )
    .await;
    start_wave(&mut cluster, &fixture.owner, unrelated);
    fixture.transport.hold_ack.store(false, Ordering::Release);
    fixture.transport.release.add_permits(1);
    let first = tokio::select! {
        result = &mut op => panic!("completed before continuation proof: {result:?}"),
        packet = messages.recv() => packet.unwrap(),
    };
    let epoch = cancel_wave(&mut cluster);
    cluster.drain_until_idle([first.clone()]);
    let second = tokio::select! {
        result = &mut op => panic!("completed without a fresh continuation proof: {result:?}"),
        packet = messages.recv() => packet.unwrap(),
    };
    let first = first.decode().unwrap();
    let second_read = second.decode().unwrap();
    assert_eq!(first.get_msg_type(), MessageType::MsgReadIndex);
    assert_eq!(second_read.get_msg_type(), MessageType::MsgReadIndex);
    assert_ne!(first.entries[0].data, second_read.entries[0].data);
    assert_eq!(fixture.owner.owner_applies(), 1);
    cluster.drain_until_idle([second]);
    let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
    let certified = backend.raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition];
    assert_eq!(reply, Ok((ClientResponse::Stored, Some(certified.into()))));
    assert_eq!(certified.epoch, epoch);
    assert_eq!(fixture.owner.owner_applies(), 2);
    assert_single_prefix_proposal(&cluster, certified);
}

#[tokio::test(start_paused = true)]
async fn plan027_reinstalls_after_each_new_epoch() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    fixture.transport.hold_ack.store(true, Ordering::Release);
    let input = ClientRequestEnvelope::new("repeat-replacement", put(b"new"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut op = Box::pin(backend.write_at_proven("tenant", &input, 1024, deadline, None));
    let mut previous: Option<Mutation> = None;
    for attempt in 0..3 {
        drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("completed before ACK {attempt}: {reply:?}"),
                    permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
                }
            }),
        )
        .await;
        let current = fixture
            .transport
            .last
            .lock()
            .unwrap()
            .clone()
            .unwrap()
            .mutation;
        if let Some(mut old) = previous.take() {
            assert_eq!(old.record.epoch.value() + 1, current.record.epoch.value());
            old.record.epoch = current.record.epoch;
            assert_eq!(old, current);
        }
        assert_eq!(fixture.owner.owner_applies(), attempt + 1);
        assert!(backend.raft.take_outbound_messages().is_empty());
        match attempt {
            0 => start_wave(&mut cluster, &fixture.owner, unrelated),
            1 => {
                cancel_wave(&mut cluster);
            }
            _ => {}
        }
        previous = Some(current);
        fixture.transport.release.add_permits(1);
    }
    let final_prefix = previous.unwrap().certificate();
    assert_eq!(
        drive(&mut cluster, &mut messages, op.as_mut()).await,
        Ok((ClientResponse::Stored, Some(final_prefix.into())))
    );
    fixture.owner.assert_put_history(final_prefix, &[b"new"]);
    assert_single_prefix_proposal(&cluster, final_prefix);
}

#[tokio::test(start_paused = true)]
async fn plan027_epoch_between_backup_slots_reinstalls_same_write() {
    use pending::journal_cost::{Cost, COST};

    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::with_backup_count(2, |who, config| replica(who, config, scope)).await;
    fixture.transport.hold_ack.store(true, Ordering::Release);
    let input = ClientRequestEnvelope::new("plan027-between-slots", put(b"between-slots"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut op = Box::pin(COST.scope(std::cell::Cell::new(Cost::default()), async {
        let reply = backend
            .write_at_proven("tenant", &input, 1024, deadline, None)
            .await;
        (reply, COST.with(std::cell::Cell::get))
    }));
    drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = &mut op => panic!("completed before first durable ACK: {reply:?}"),
                permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
            }
        }),
    )
    .await;
    let original = fixture.transport.last.lock().unwrap().clone().unwrap();
    let replicas = &fixture.transport.replicas;
    assert_eq!(original.target, original.mutation.backups[0]);
    assert_eq!(fixture.owner.owner_applies(), 1);
    assert_eq!(replicas[0].replica_applies(), 1);
    assert_eq!(replicas[1].replica_applies(), 0);

    start_wave(&mut cluster, &fixture.owner, unrelated);
    let epoch = backend.raft.partition_snapshot().unwrap().epoch;
    assert!(epoch > original.mutation.record.epoch);
    for raft in &fixture.transport.replica_rafts {
        assert_eq!(raft.partition_snapshot().unwrap().epoch, epoch);
    }
    fixture.transport.hold_ack.store(false, Ordering::Release);
    fixture.transport.release.add_permits(1);
    let (reply, cost) = drive(&mut cluster, &mut messages, op.as_mut()).await;
    let mut replacement = original.mutation;
    replacement.record.epoch = epoch;
    let expected = replacement.certificate();
    let acks = fixture.transport.acks.lock().unwrap().clone();
    let applies: Vec<_> = replicas
        .iter()
        .map(|replica| replica.replica_applies())
        .collect();
    let current = backend.raft.partition_snapshot().unwrap();
    eprintln!(
        "epoch={epoch:?} reply={reply:?} cost={cost:?} durable_applies={applies:?} acks={acks:?} certified={:?}",
        current.value_prefixes.get(&fixture.partition)
    );
    assert_eq!(reply, Ok((ClientResponse::Stored, Some(expected.into()))));
    assert_eq!((cost.decisions, cost.installs), (1, 2));
    assert_eq!(expected.version, 1);
    assert_eq!(fixture.owner.owner_applies(), 2);
    assert_eq!(applies, [2, 1]);
    assert_eq!(acks.len(), 3);
    for (ack, backup) in acks[1..].iter().zip(&replacement.backups) {
        assert_eq!((&ack.replica, ack.prefix), (backup, expected));
    }
    let history = fixture
        .owner
        .assert_put_history(expected, &[b"between-slots"]);
    for replica in replicas {
        assert_eq!(
            replica.assert_put_history(expected, &[b"between-slots"]),
            history
        );
    }
    assert_single_prefix_proposal(&cluster, expected);
}

async fn wait_for_durable_ack<F: std::future::Future>(
    cluster: &mut RuntimeRaftCluster,
    messages: &mut tokio::sync::mpsc::UnboundedReceiver<RaftWireMessage>,
    transport: &PeerTransport,
    op: std::pin::Pin<&mut F>,
) where
    F::Output: std::fmt::Debug,
{
    drive(
        cluster,
        messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = op => panic!("completed before durable ACK: {reply:?}"),
                permit = transport.entered.acquire() => permit.unwrap().forget(),
            }
        }),
    )
    .await;
}

#[tokio::test(start_paused = true)]
async fn plan027_cancelled_replacement_frees_the_partition_and_recovers() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let lane = fixture.owner.lane(fixture.partition).unwrap();
    fixture.transport.hold_ack.store(true, Ordering::Release);
    let first = ClientRequestEnvelope::new("plan027-cancel", put(b"cancelled"));
    let next = ClientRequestEnvelope::new("plan027-queued", put(b"queued"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut op = Box::pin(backend.write_at_proven("tenant", &first, 1024, deadline, None));
    wait_for_durable_ack(&mut cluster, &mut messages, &fixture.transport, op.as_mut()).await;
    start_wave(&mut cluster, &fixture.owner, unrelated);
    fixture.transport.release.add_permits(1);
    wait_for_durable_ack(&mut cluster, &mut messages, &fixture.transport, op.as_mut()).await;
    let replacement = fixture.transport.last.lock().unwrap().clone().unwrap();
    let predecessor = replacement.mutation.certificate();
    let backup = &fixture.transport.replicas[0];
    for replica in [&fixture.owner, backup] {
        assert!(replica.journal.has_pending(&replacement.mutation).unwrap());
    }
    // The held partition refuses another write before it applies.
    assert_eq!(
        backend
            .write_at_proven("tenant", &next, 1024, deadline, None)
            .await,
        Err(before_apply())
    );
    assert!(lane.writer.try_acquire().is_err());
    assert!(lane.storage.try_lock().is_ok());
    assert!(messages.try_recv().is_err());
    drop(op);
    fixture.transport.hold_ack.store(false, Ordering::Release);
    assert!(lane.writer.try_acquire().is_ok());
    assert!(lane.storage.try_lock().is_ok());
    let mut next = Box::pin(backend.write_at_proven("tenant", &next, 1024, deadline, None));
    let reply = drive(&mut cluster, &mut messages, next.as_mut()).await;
    let certified = backend.raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition];
    assert_eq!(reply, Ok((ClientResponse::Stored, Some(certified.into()))));
    assert_eq!(certified.epoch, predecessor.epoch);
    assert_eq!(certified.previous, predecessor.digest);
    assert_eq!(certified.version, predecessor.version + 1);
    let history = fixture
        .owner
        .assert_put_history(certified, &[b"cancelled", b"queued"]);
    assert_eq!(
        backup.assert_put_history(certified, &[b"cancelled", b"queued"]),
        history
    );
    assert_single_prefix_proposal(&cluster, predecessor);
    assert_single_prefix_proposal(&cluster, certified);
    assert_eq!(fixture.owner.writes.available_permits(), MAX_WRITES);
}

#[tokio::test(start_paused = true)]
async fn plan027_authorization_revoked_during_a_ack_collection() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    fixture.transport.hold_ack.store(true, Ordering::Release);
    let input = ClientRequestEnvelope::new("plan027-revoke", put(b"restricted"));
    let authorized = AtomicBool::new(true);
    let deadline = Instant::now() + WRITE_WAIT;
    let (route, watch) = backend.watch_put_route(fixture.partition).unwrap();
    let mut op = Box::pin(backend.write_at_direct_route(
        "tenant",
        &input,
        1024,
        deadline,
        CheckedPutRoute {
            epoch: route.epoch,
            watch,
        },
        |snapshot, _| authorized.load(Ordering::Acquire).then_some(snapshot.epoch),
    ));
    wait_for_durable_ack(&mut cluster, &mut messages, &fixture.transport, op.as_mut()).await;
    start_wave(&mut cluster, &fixture.owner, unrelated);
    fixture.transport.release.add_permits(1);
    wait_for_durable_ack(&mut cluster, &mut messages, &fixture.transport, op.as_mut()).await;
    authorized.store(false, Ordering::Release);
    fixture.transport.release.add_permits(1);
    assert_eq!(
        drive(&mut cluster, &mut messages, op.as_mut()).await,
        Err(ambiguous())
    );
    assert_eq!(fixture.owner.owner_applies(), 2);
    assert_eq!(fixture.transport.acks.lock().unwrap().len(), 2);
    assert!(backend.raft.take_outbound_messages().is_empty());
    assert!(!backend
        .raft
        .partition_snapshot()
        .unwrap()
        .value_prefixes
        .contains_key(&fixture.partition));
}

#[tokio::test(start_paused = true)]
async fn plan027_revoked_access_or_wrong_ack_prevents_the_replacement() {
    #[derive(Clone, Copy, Debug, PartialEq)]
    enum Fault {
        Revoked,
        WrongGeneration,
        Undecodable,
        UndecodableAcrossConfiguration,
    }
    for fault in [
        Fault::Revoked,
        Fault::WrongGeneration,
        Fault::Undecodable,
        Fault::UndecodableAcrossConfiguration,
    ] {
        let undecodable = matches!(
            fault,
            Fault::Undecodable | Fault::UndecodableAcrossConfiguration
        );
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        fixture.transport.hold_ack.store(true, Ordering::Release);
        fixture
            .transport
            .corrupt_ack
            .store(fault == Fault::WrongGeneration, Ordering::Release);
        fixture
            .transport
            .undecodable_ack
            .store(undecodable, Ordering::Release);
        let input = ClientRequestEnvelope::new("plan027-no-replacement", put(b"restricted"));
        let authorized = AtomicBool::new(true);
        let deadline = Instant::now() + WRITE_WAIT;
        let (route, watch) = backend.watch_put_route(fixture.partition).unwrap();
        let mut op = Box::pin(backend.write_at_direct_route(
            "tenant",
            &input,
            1024,
            deadline,
            CheckedPutRoute {
                epoch: route.epoch,
                watch,
            },
            |snapshot, _| authorized.load(Ordering::Acquire).then_some(snapshot.epoch),
        ));
        wait_for_durable_ack(&mut cluster, &mut messages, &fixture.transport, op.as_mut()).await;
        if fault == Fault::UndecodableAcrossConfiguration {
            cluster.propose_remove_voter(1, 3).unwrap();
            cluster.tick_node(1);
        } else {
            start_wave(&mut cluster, &fixture.owner, unrelated);
        }
        authorized.store(fault != Fault::Revoked, Ordering::Release);
        fixture.transport.hold_ack.store(false, Ordering::Release);
        fixture.transport.release.add_permits(1);
        assert_eq!(
            drive(&mut cluster, &mut messages, op.as_mut()).await,
            Err(ambiguous()),
            "{fault:?}"
        );
        assert_eq!(fixture.owner.owner_applies(), 1, "{fault:?}");
        assert_eq!(fixture.transport.replicas[0].replica_applies(), 1);
        assert!(!backend
            .raft
            .partition_snapshot()
            .unwrap()
            .value_prefixes
            .contains_key(&fixture.partition));
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_epoch_after_ack_while_waiting_for_proposal_storage() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    fixture.transport.hold_ack.store(true, Ordering::Release);
    let input = ClientRequestEnvelope::new("plan027-proposal-storage", put(b"queued"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut op = Box::pin(backend.write_at_proven("tenant", &input, 1024, deadline, None));
    wait_for_durable_ack(&mut cluster, &mut messages, &fixture.transport, op.as_mut()).await;
    let lane = fixture.owner.lane(fixture.partition).unwrap();
    let storage = lane.storage.try_lock().unwrap();
    let first = fixture.transport.last.lock().unwrap().clone().unwrap();
    fixture.transport.hold_ack.store(false, Ordering::Release);
    fixture.transport.release.add_permits(1);
    assert!(
        std::future::poll_fn(|cx| std::task::Poll::Ready(op.as_mut().poll(cx)))
            .await
            .is_pending()
    );
    assert_eq!(fixture.transport.acks.lock().unwrap().len(), 1);
    assert!(backend.raft.take_outbound_messages().is_empty());
    start_wave(&mut cluster, &fixture.owner, unrelated);
    drop(storage);

    let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
    let current = backend.raft.partition_snapshot().unwrap();
    let mut replacement = first.mutation;
    replacement.record.epoch = current.epoch;
    let expected = replacement.certificate();
    assert_eq!(reply, Ok((ClientResponse::Stored, Some(expected.into()))));
    assert_eq!(current.value_prefixes[&fixture.partition], expected);
    assert_eq!(fixture.owner.owner_applies(), 2);
    let backup = &fixture.transport.replicas[0];
    assert_eq!(backup.replica_applies(), 2);
    assert_eq!(
        backup.assert_put_history(expected, &[b"queued"]),
        fixture.owner.assert_put_history(expected, &[b"queued"])
    );
    assert_single_prefix_proposal(&cluster, expected);
}

#[tokio::test(start_paused = true)]
async fn plan027_epoch_and_configuration_change_before_or_after_submission() {
    for submitted in [false, true] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        cluster.request_leadership_transfer(1, 3).unwrap();
        cluster.tick_node(3);
        assert_eq!(cluster.leader_id(), Some(3));
        let pause = submitted.then(|| fixture.owner.pause_put_reply());
        fixture
            .transport
            .hold_ack
            .store(!submitted, Ordering::Release);
        let input = ClientRequestEnvelope::new("plan027-epoch-and-voters", put(b"both"));
        let deadline = Instant::now() + WRITE_WAIT;
        let mut op = Box::pin(backend.write_at_proven("tenant", &input, 1024, deadline, None));
        let old_packet = if let Some((checkpoint, release)) = pause {
            let prefix = drive(
                &mut cluster,
                &mut messages,
                std::pin::pin!(async {
                    tokio::select! {
                        reply = &mut op => panic!("completed before first submission: {reply:?}"),
                        prefix = checkpoint => prefix.unwrap(),
                    }
                }),
            )
            .await;
            let mut outbound = backend.raft.take_outbound_messages();
            assert_eq!(outbound.len(), 1);
            assert_eq!(
                outbound[0].decode().unwrap().get_msg_type(),
                MessageType::MsgPropose
            );
            Some((prefix, outbound.pop().unwrap(), release))
        } else {
            wait_for_durable_ack(&mut cluster, &mut messages, &fixture.transport, op.as_mut())
                .await;
            None
        };
        let original = fixture.transport.last.lock().unwrap().clone().unwrap();
        let old = original.mutation.certificate();
        if let Some((prefix, ..)) = &old_packet {
            assert_eq!(*prefix, old);
        }
        cluster.propose_remove_voter(3, 1).unwrap();
        cluster.tick_node(3);
        let epoch =
            super::super::route_fixture::propose_wave(&mut cluster, &fixture.owner, unrelated);
        cluster.tick_node(3);
        assert!(epoch > old.epoch);
        for node in [2, 3] {
            let snapshot = cluster.node(node).partition_snapshot().unwrap();
            assert_eq!(snapshot.epoch, epoch);
            assert!(!snapshot.value_prefixes.contains_key(&fixture.partition));
        }
        if let Some((_, packet, release)) = old_packet {
            cluster.drain_until_idle([packet]);
            cluster.tick_node(3);
            release.send(()).unwrap();
        } else {
            fixture.transport.hold_ack.store(false, Ordering::Release);
            fixture.transport.release.add_permits(1);
        }
        let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
        let mut next = original.mutation;
        next.record.epoch = epoch;
        let expected = next.certificate();
        assert_eq!(
            reply,
            Ok((ClientResponse::Stored, Some(expected.into()))),
            "submitted={submitted}"
        );
        assert_eq!(fixture.owner.owner_applies(), 2);
        assert_eq!(fixture.transport.acks.lock().unwrap().len(), 2);
        assert_eq!(
            fixture.owner.assert_put_history(expected, &[b"both"]),
            fixture.transport.replicas[0].assert_put_history(expected, &[b"both"])
        );
        for node in [2, 3] {
            let raft = cluster.node(node);
            assert_eq!(
                raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition],
                expected
            );
            assert_eq!(
                raft.command_envelopes()
                    .iter()
                    .filter(|entry| entry.command
                        == hydracache::RaftMetadataCommand::CommitValuePrefix(expected))
                    .count(),
                1
            );
        }
    }
}
