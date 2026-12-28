//! Reproduce the two orders around the first evacuation Start in PLAN-014.
use super::*;
use crate::imap_owner_read::CAPTURE_INITIAL;
use hydracache_cluster_raft::{
    RaftFenceRefusal, RaftRuntimeRole, ReadIndexCallerOutcome, ReadIndexObservation,
    ReadIndexRetirementReason,
};
use hydracache_cluster_testkit::{RaftFilterAction, RaftFilterSet, RaftPacketFilter};
use tokio::sync::mpsc;

const LEADER: u64 = 2;
const FOLLOWER: u64 = 3;
const BUDGET: Duration = Duration::from_millis(100);
const LEADER_SEED: &[u8] = b"leader seed";
const LEADER_ACKED: &[u8] = b"leader acknowledged";
const LEADER_NEXT: &[u8] = b"leader next";
const FOLLOWER_SEED: &[u8] = b"follower seed";
const FOLLOWER_NEXT: &[u8] = b"follower next";

type PutReply = Result<AppliedOutcome, ClientErrorEnvelope>;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Order {
    // The leader issues its ReadIndex after it appends Start.
    A,
    // At the follower PUT's index the leader issues and obtains a proof,
    // then gets the replica acknowledgement before Start applies.
    B,
}

#[tokio::test(start_paused = true)]
async fn plan015_appended_start_retires_leaders_read_index() {
    for publish_early in [true, false] {
        check_start_race(Order::A, publish_early).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan015_applied_start_fences_leader_after_backup_ack() {
    for publish_early in [true, false] {
        check_start_race(Order::B, publish_early).await;
    }
}

async fn check_start_race(order: Order, publish_early: bool) {
    let mut group = Group::new().await;
    let leader_base = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("leader-seed", put(LEADER_SEED)),
    )
    .await;
    group
        .cluster
        .request_leadership_transfer(1, LEADER)
        .unwrap();
    group.cluster.tick_node(LEADER);
    assert_eq!(group.cluster.leader_id(), Some(LEADER));
    let mut peer = peer(&group);
    assert!(Arc::ptr_eq(
        &group.fixture.owner,
        &peer.fixture.transport.replicas[0]
    ));
    assert!(Arc::ptr_eq(
        &peer.fixture.owner,
        &group.fixture.transport.replicas[0]
    ));

    let follower_seed = seed_follower(&mut group.cluster, &mut peer, leader_base.epoch).await;
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    let seed_index = backend.raft.partition_snapshot().unwrap().applied_index;
    let leader_request = ClientRequestEnvelope::new("leader-acked", put(LEADER_ACKED));
    let leader_seed = backend.write_at_proven(
        "tenant",
        &leader_request,
        MAX_VALUE_BYTES,
        Instant::now() + BUDGET,
        Some(leader_base.epoch),
    );
    tokio::pin!(leader_seed);
    recovery::drive_read_index(leader_seed.as_mut(), &mut cluster, &mut messages, true).await;
    let leader_seed = finish_leader(leader_seed, &backend, &fixture, &mut cluster).await;
    assert_eq!((leader_seed.version, follower_seed.version), (2, 1));
    assert_prefix_on_voters(
        &cluster,
        fixture.partition,
        seed_index + 1,
        Some(leader_seed),
    );

    let before = backend.raft.partition_snapshot().unwrap();
    assert_eq!(before.epoch, ClusterEpoch::new(3));
    let next_epoch = ClusterEpoch::new(4);
    // The shared fixture has its own bootstrap log, so measure positions relative to it.
    let prefix_index = before.applied_index + 1;
    let deadline = Instant::now() + BUDGET;

    let (mut proposed, resume) = peer.fixture.owner.pause_put_reply();
    let follower_request = follower_put("follower-next", &peer.key, FOLLOWER_NEXT);
    let (follower_capture, mut follower_paths) = mpsc::unbounded_channel();
    let follower = put_path::CAPTURE.scope(
        follower_capture,
        peer.backend.write_at_proven(
            "tenant",
            &follower_request,
            MAX_VALUE_BYTES,
            deadline,
            Some(before.epoch),
        ),
    );
    tokio::pin!(follower);
    let request = wire(
        follower.as_mut(),
        &mut peer.messages,
        FOLLOWER,
        LEADER,
        MessageType::MsgReadIndex,
    )
    .await;
    cluster.drain_until_idle([request]);
    let follower_prefix = tokio::select! {
        result = &mut follower => panic!("follower finished before proposal checkpoint: {result:?}"),
        prefix = &mut proposed => prefix.unwrap(),
    };
    assert_eq!(
        (follower_prefix.version, follower_prefix.previous),
        (2, follower_seed.digest)
    );
    let mutation = last_mutation(&peer.fixture);
    assert_eq!(mutation.certificate(), follower_prefix);
    assert_pending(&peer.fixture, &mutation);
    let forwarded = peer.backend.raft.take_outbound_messages();
    let [proposal] = forwarded.as_slice() else {
        panic!("expected one forwarded proposal: {forwarded:?}")
    };
    assert_eq!((proposal.from, proposal.to), (FOLLOWER, LEADER));
    assert_eq!(
        proposal.decode().unwrap().get_msg_type(),
        MessageType::MsgPropose
    );
    assert_prefix_on_voters(
        &cluster,
        peer.fixture.partition,
        prefix_index - 1,
        Some(follower_seed),
    );
    cluster.drain_until_idle(forwarded);
    cluster.tick_node(LEADER);
    assert_prefix_on_voters(
        &cluster,
        peer.fixture.partition,
        prefix_index,
        Some(follower_prefix),
    );
    assert_prefix_on_voters(&cluster, fixture.partition, prefix_index, Some(leader_seed));

    let filters = cluster.filters();
    let start_already_appended = order == Order::A && publish_early;
    if start_already_appended {
        filters.add_filter(
            RaftPacketFilter::new()
                .recv(LEADER)
                .message_type(MessageType::MsgHeartbeatResponse)
                .action(RaftFilterAction::Hold),
        );
        append_start(&mut cluster, &filters, &fixture, unrelated, next_epoch);
    }
    if order == Order::B {
        fixture.transport.hold_ack.store(true, Ordering::Release);
    }

    let leader_request = ClientRequestEnvelope::new("leader-next", put(LEADER_NEXT));
    let observed_read = Arc::new(std::sync::OnceLock::new());
    let (leader_capture, mut leader_paths) = mpsc::unbounded_channel();
    let leader = CAPTURE_INITIAL.scope(
        observed_read.clone(),
        put_path::CAPTURE.scope(
            leader_capture,
            backend.write_at_proven(
                "tenant",
                &leader_request,
                MAX_VALUE_BYTES,
                deadline,
                Some(before.epoch),
            ),
        ),
    );
    tokio::pin!(leader);
    let heartbeats = [
        leader_heartbeat(leader.as_mut(), &mut messages).await,
        leader_heartbeat(leader.as_mut(), &mut messages).await,
    ];
    let read = observed_read.get().unwrap();
    let issued = read.snapshot();
    assert_eq!(issued.caller, ReadIndexCallerOutcome::Pending);
    assert_eq!(
        (issued.issued.node, issued.issued.role),
        (LEADER, RaftRuntimeRole::Leader)
    );
    assert_eq!(
        (issued.issued.epoch, issued.issued.applied_index),
        (before.epoch, prefix_index)
    );
    let mut targets = heartbeats.each_ref().map(|message| message.to);
    targets.sort_unstable();
    assert_eq!(targets, [1, FOLLOWER]);
    for heartbeat in &heartbeats {
        assert_eq!(read_context(heartbeat, true), issued.context);
    }
    assert_eq!(
        backend
            .raft
            .log_compaction_observation()
            .unwrap()
            .last_log_index,
        prefix_index + u64::from(start_already_appended),
    );

    if order == Order::B && publish_early {
        append_start(&mut cluster, &filters, &fixture, unrelated, next_epoch);
    }
    assert_prefix_on_voters(&cluster, fixture.partition, prefix_index, Some(leader_seed));
    cluster.drain_until_idle(heartbeats);

    let pending = if order == Order::B {
        tokio::select! {
            result = &mut leader => panic!("leader finished before backup acknowledgement: {result:?}"),
            entered = fixture.transport.entered.acquire() => entered.unwrap().forget(),
        }
        assert_delivered(read, prefix_index);
        let pending = last_mutation(&fixture);
        assert_eq!(
            (
                pending.certificate().version,
                pending.certificate().previous
            ),
            (3, leader_seed.digest)
        );
        assert_pending(&fixture, &pending);
        // Consume the ACK while parked at proposal storage acquisition.
        // Release the test-held lane before applying the Raft entry.
        let storage = fixture
            .owner
            .lane(fixture.partition)
            .unwrap()
            .storage
            .try_lock()
            .unwrap();
        fixture.transport.release.add_permits(1);
        tokio::select! {
            biased;
            result = &mut leader => panic!("leader finished at backup acknowledgement: {result:?}"),
            () = std::future::ready(()) => {},
        }
        assert_eq!(fixture.transport.release.available_permits(), 0);
        assert_eq!(
            backend.raft.partition_snapshot().unwrap().epoch,
            before.epoch
        );
        assert_eq!(
            backend
                .raft
                .log_compaction_observation()
                .unwrap()
                .last_log_index,
            prefix_index + u64::from(publish_early)
        );
        drop(storage);
        Some(pending)
    } else {
        None
    };

    let mut late_quorum = Vec::new();
    if publish_early {
        let held = filters.release_held();
        filters.recover();
        let ack = held
            .iter()
            .find(|wire| {
                let message = wire.decode().unwrap();
                message.get_msg_type() == MessageType::MsgAppendResponse
                    && !message.reject
                    && message.index == prefix_index + 1
            })
            .expect("Start replication acknowledged");
        if order == Order::A {
            late_quorum = held
                .iter()
                .filter(|wire| {
                    let message = wire.decode().unwrap();
                    message.get_msg_type() == MessageType::MsgHeartbeatResponse
                        && message.context.as_slice() == issued.context.as_slice()
                })
                .cloned()
                .collect();
            assert_eq!(late_quorum.len(), 2);
            assert!(read.snapshot().retired.is_none());
        }
        cluster.drain_until_idle([ack.clone()]);
        cluster.tick_node(LEADER);
        assert_eq!(backend.raft.partition_snapshot().unwrap().epoch, next_epoch);
    }

    resume.send(()).unwrap();
    if publish_early {
        let proof = wire(
            follower.as_mut(),
            &mut peer.messages,
            FOLLOWER,
            LEADER,
            MessageType::MsgReadIndex,
        )
        .await;
        cluster.drain_until_idle([proof]);
    }
    let reply = follower.await;
    let leader_prefix = if publish_early {
        assert_eq!(
            reply,
            Ok((ClientResponse::Stored, Some(follower_prefix.into())))
        );
        assert_eq!(
            leader.as_mut().await,
            Err(match order {
                Order::A => unavailable(),
                Order::B => ambiguous(),
            })
        );
        leader_seed
    } else {
        assert_eq!(
            reply,
            Ok((ClientResponse::Stored, Some(follower_prefix.into())))
        );
        let prefix = finish_leader(leader, &backend, &fixture, &mut cluster).await;
        assert_eq!((prefix.version, prefix.previous), (3, leader_seed.digest));
        assert_delivered(read, prefix_index);
        assert_prefix_on_voters(&cluster, fixture.partition, prefix_index + 1, Some(prefix));
        assert_eq!(
            backend.raft.partition_snapshot().unwrap().epoch,
            before.epoch
        );
        start_wave(&mut cluster, &fixture.owner, unrelated);
        prefix
    };

    if order == Order::A && publish_early {
        let diagnostic = read.snapshot();
        assert_eq!(diagnostic.caller, ReadIndexCallerOutcome::ChannelClosed);
        let retired = diagnostic.retired.unwrap();
        assert_eq!(retired.reason, ReadIndexRetirementReason::AuthorityChanged);
        assert!(retired.changes.epoch);
        assert_eq!(retired.read_state_index, None);
        assert_eq!(retired.authority.epoch, next_epoch);
        cluster.drain_until_idle(late_quorum);
        assert_eq!(read.snapshot(), diagnostic);
    }
    if let Some(pending) = pending.filter(|_| publish_early) {
        assert_pending(&fixture, &pending);
    }
    assert!(Instant::now() < deadline);
    let (certificate, decision, epoch) = if publish_early {
        ("epoch_changed_exact", "success", next_epoch)
    } else {
        ("observed", "success", before.epoch)
    };
    let path = assert_path(
        &mut follower_paths,
        &[("certificate", certificate), ("decision", decision)],
    );
    let event = path
        .events
        .iter()
        .find(|event| (event.stage, event.outcome) == ("certificate", certificate))
        .unwrap();
    assert_eq!(
        (event.term, event.epoch),
        (Some(before.term), Some(epoch.value()))
    );
    let path = match (order, publish_early) {
        (Order::A, true) => assert_path(
            &mut leader_paths,
            &[("read_index", "refused"), ("decision", "before_apply")],
        ),
        (Order::B, true) => assert_path(
            &mut leader_paths,
            &[
                ("read_index", "completed"),
                ("backup", "confirmed"),
                ("proposal", "refused"),
                ("decision", "ambiguous"),
            ],
        ),
        (_, false) => assert_path(
            &mut leader_paths,
            &[
                ("backup", "confirmed"),
                ("proposal", "admitted"),
                ("certificate", "observed"),
                ("decision", "success"),
            ],
        ),
    };
    assert_eq!(
        path.fence_refusal,
        (order == Order::B && publish_early).then_some(RaftFenceRefusal {
            epoch_changed: true,
            ..Default::default()
        },)
    );
    assert_eq!(messages.try_recv(), Err(mpsc::error::TryRecvError::Empty));
    assert_eq!(
        peer.messages.try_recv(),
        Err(mpsc::error::TryRecvError::Empty)
    );

    let start_index = prefix_index + 1 + u64::from(!publish_early);
    assert_prefix_on_voters(
        &cluster,
        peer.fixture.partition,
        start_index,
        Some(follower_prefix),
    );
    assert_prefix_on_voters(
        &cluster,
        fixture.partition,
        start_index,
        Some(leader_prefix),
    );
    for id in cluster.node_ids() {
        let view = cluster.node(id).partition_snapshot().unwrap();
        assert_eq!((view.epoch, view.term), (next_epoch, before.term));
        assert_eq!(
            view.primary_rebalance.unwrap().head().unwrap().partition,
            unrelated
        );
    }
    assert_eq!(install_counts(&peer.fixture), (2, 2));
    let leader_installs = if order == Order::A && publish_early {
        2
    } else {
        3
    };
    assert_eq!(install_counts(&fixture), (leader_installs, leader_installs));
    assert_history(
        &peer.fixture,
        follower_prefix,
        &[FOLLOWER_SEED, FOLLOWER_NEXT],
    );
    let leader_history: &[&[u8]] = if publish_early {
        &[LEADER_SEED, LEADER_ACKED]
    } else {
        &[LEADER_SEED, LEADER_ACKED, LEADER_NEXT]
    };
    assert_history(&fixture, leader_prefix, leader_history);
    backup::read_visible(
        &backend,
        &mut cluster,
        &mut messages,
        leader_prefix,
        leader_history.last().unwrap(),
    )
    .await;
    let get = ClientRequest::Get {
        ns: parts().0,
        key: peer.key,
    };
    let read = peer.backend.read.read_at_proven(
        "tenant",
        &get,
        Instant::now() + Duration::from_millis(500),
        Some(next_epoch),
    );
    tokio::pin!(read);
    let packet = wire(
        read.as_mut(),
        &mut peer.messages,
        FOLLOWER,
        LEADER,
        MessageType::MsgReadIndex,
    )
    .await;
    cluster.drain_until_idle([packet]);
    assert_eq!(
        read.await,
        Ok((
            ClientResponse::Value {
                value: Some(FOLLOWER_NEXT.to_vec())
            },
            follower_prefix.into()
        ))
    );
    eprintln!(
        "PLAN015 order={order:?} publish_early={publish_early} follower_prefix_index={prefix_index} start_index={start_index} versions_leader_follower={},{} leader_installs={leader_installs}",
        leader_prefix.version, follower_prefix.version,
    );
}

fn append_start(
    cluster: &mut RuntimeRaftCluster,
    filters: &RaftFilterSet,
    fixture: &Fixture,
    partition: PartitionId,
    expected_epoch: ClusterEpoch,
) {
    filters.add_filter(
        RaftPacketFilter::new()
            .recv(LEADER)
            .message_type(MessageType::MsgAppendResponse)
            .action(RaftFilterAction::Hold),
    );
    assert_eq!(
        propose_wave(cluster, &fixture.owner, partition),
        expected_epoch
    );
}

async fn leader_heartbeat<F: Future>(
    mut operation: Pin<&mut F>,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
) -> RaftWireMessage {
    tokio::select! {
        _ = &mut operation => panic!("leader finished before starting ReadIndex"),
        wire = messages.recv() => wire.unwrap(),
    }
}

async fn wire<F: Future>(
    mut operation: Pin<&mut F>,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
    from: u64,
    to: u64,
    kind: MessageType,
) -> RaftWireMessage {
    let packet = tokio::select! {
        _ = &mut operation => panic!("early completion before {kind:?}"),
        packet = messages.recv() => packet.unwrap(),
    };
    assert_eq!((packet.from, packet.to), (from, to));
    assert_eq!(packet.decode().unwrap().get_msg_type(), kind);
    packet
}

fn follower_put(correlation: &str, key: &StructuredKey, value: &[u8]) -> ClientRequestEnvelope {
    ClientRequestEnvelope::new(
        correlation,
        ClientRequest::Put {
            ns: parts().0,
            key: key.clone(),
            value: value.to_vec(),
            ttl_ms: None,
            dimensions: Vec::new(),
        },
    )
}

async fn seed_follower(
    cluster: &mut RuntimeRaftCluster,
    peer: &mut Peer,
    epoch: ClusterEpoch,
) -> PartitionValuePrefix {
    let request = follower_put("follower-seed", &peer.key, FOLLOWER_SEED);
    let seed = peer.backend.write_at_proven(
        "tenant",
        &request,
        MAX_VALUE_BYTES,
        Instant::now() + BUDGET,
        Some(epoch),
    );
    tokio::pin!(seed);
    for kind in [MessageType::MsgReadIndex, MessageType::MsgPropose] {
        let packet = wire(seed.as_mut(), &mut peer.messages, FOLLOWER, LEADER, kind).await;
        cluster.drain_until_idle([packet]);
    }
    cluster.tick_node(LEADER);
    let prefix = last_mutation(&peer.fixture).certificate();
    assert_eq!(
        seed.await,
        Ok((ClientResponse::Stored, Some(prefix.into())))
    );
    prefix
}

async fn finish_leader<F: Future<Output = PutReply>>(
    mut operation: Pin<&mut F>,
    backend: &ValueBackend<InMemoryRaftLogStore>,
    fixture: &Fixture,
    cluster: &mut RuntimeRaftCluster,
) -> PartitionValuePrefix {
    let (mut proposed, resume) = fixture.owner.pause_put_reply();
    let prefix = tokio::select! {
        result = &mut operation => panic!("leader finished before proposal checkpoint: {result:?}"),
        prefix = &mut proposed => prefix.unwrap(),
    };
    let mutation = last_mutation(fixture);
    assert_eq!(mutation.certificate(), prefix);
    assert_pending(fixture, &mutation);
    cluster.drain_until_idle(backend.raft.take_outbound_messages());
    cluster.tick_node(LEADER);
    resume.send(()).unwrap();
    assert_eq!(
        operation.await,
        Ok((ClientResponse::Stored, Some(prefix.into())))
    );
    prefix
}

fn assert_pending(fixture: &Fixture, mutation: &Mutation) {
    for replica in [&fixture.owner, &fixture.transport.replicas[0]] {
        assert!(replica.journal.has_pending(mutation).unwrap());
    }
}

fn assert_delivered(read: &ReadIndexObservation, index: u64) {
    let observation = read.snapshot();
    assert_eq!(observation.caller, ReadIndexCallerOutcome::Completed);
    let retired = observation.retired.unwrap();
    assert_eq!(
        retired.reason,
        ReadIndexRetirementReason::Applied { delivered: true }
    );
    assert_eq!(
        retired.read_state_index.map(|index| index.get()),
        Some(index)
    );
}

fn assert_path(
    paths: &mut UnboundedReceiver<put_path::Path>,
    expected: &[(&str, &str)],
) -> put_path::Path {
    let path = paths.try_recv().expect("one completed PUT path");
    assert!(paths.try_recv().is_err());
    let mut events = path.events.iter();
    for &step in expected {
        assert!(
            events.any(|event| (event.stage, event.outcome) == step),
            "missing ordered stage {step:?}: {path:?}"
        );
    }
    assert!(path.events.last().unwrap().remaining_us > 0);
    path
}

fn assert_history(fixture: &Fixture, prefix: PartitionValuePrefix, values: &[&[u8]]) {
    assert_eq!(
        fixture.owner.assert_put_history(prefix, values),
        fixture.transport.replicas[0].assert_put_history(prefix, values),
    );
}
