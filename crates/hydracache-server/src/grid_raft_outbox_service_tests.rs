use super::drain_handoff_tests::DrainCluster;
use super::raft_outbox_recovery_tests::{append, controlled, drive, next, outbox, yield_ready};
use super::raft_outbox_tests::{prefix_digest, prepare_snapshot, propose_prefix};
use super::*;
use hydracache::ClusterControlPlane;
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter};
use raft::eraftpb::{EntryType, MessageType};
use tokio::sync::oneshot;

/// A configuration change does not keep the voter order.
fn voter_set(raft: &NetworkedRaftRuntime) -> BTreeSet<u64> {
    raft.voter_ids().unwrap().into_iter().collect()
}

fn delayed_http(
    grid: &mut GridDriveHandles,
    rules: Vec<TestRaftOutboundFaultRule>,
) -> (tempfile::TempDir, TestRaftOutboundFaultController) {
    let temp = tempfile::tempdir().unwrap();
    let fault_path = temp.path().join("snapshot-delay.json");
    fs::write(
        &fault_path,
        serde_json::to_vec(&TestRaftOutboundFaultDocument {
            schema_version: TEST_RAFT_OUTBOUND_FAULT_SCHEMA_VERSION,
            generation: 1,
            rules,
        })
        .unwrap(),
    )
    .unwrap();
    let mut sink = HttpRaftMessageSink::new(
        grid.local_node_id.clone(),
        grid.local_raft_node_id,
        grid.raft_peers.clone(),
        ClusterRouteAuth::missing_provider().acknowledge_insecure_trust_boundary(true),
        &ServerConfig::default(),
    )
    .unwrap()
    .with_snapshot_feedback(grid.raft.clone(), grid.diagnostics.clone());
    let faults = TestRaftOutboundFaultController::new(fault_path, &grid.local_node_id).unwrap();
    sink.test_outbound_faults = Some(faults.clone());
    grid.network_sink = Some(Arc::new(sink));
    (temp, faults)
}

#[tokio::test(start_paused = true)]
async fn e2_12_snapshot_reservation_precedes_spawn_and_each_attempt_has_an_outcome() {
    let mut group = DrainCluster::new().await;
    let snapshot = prepare_snapshot(&mut group);
    let (mut grid, _) = group.grid(group.a);
    grid.draining.store(false, Ordering::SeqCst);
    let (_temp, faults) = delayed_http(
        &mut grid,
        vec![TestRaftOutboundFaultRule {
            from: group.names[&group.a].to_string(),
            to: group.names[&group.b].to_string(),
            action: TestRaftOutboundFaultAction::SnapshotDelay { millis: 1000 },
        }],
    );
    let mut sends = outbox(&grid);
    sends.submit(vec![snapshot.clone(), snapshot.clone()]);
    let reserved = grid.diagnostics.snapshot();
    assert_eq!(
        (
            reserved.snapshot_send_attempts,
            reserved.snapshot_sends_in_flight
        ),
        (1, 1)
    );
    sends.shutdown().await;
    let cancelled = grid.diagnostics.snapshot();
    assert_eq!(
        (
            cancelled.snapshot_sends_in_flight,
            cancelled.snapshot_send_failures
        ),
        (0, 1)
    );
    assert_eq!(cancelled.snapshot_sender_tasks_current, 0);

    let mut sends = outbox(&grid);
    sends.reconcile_peers(&[group.a, group.c], &grid.raft_peers);
    sends.submit(vec![snapshot.clone()]);
    let declined = grid.diagnostics.snapshot();
    assert_eq!(
        (
            declined.snapshot_send_attempts,
            declined.snapshot_send_failures
        ),
        (2, 2)
    );
    assert_eq!(declined.snapshot_sends_in_flight, 0);

    sends.reconcile_peers(&[group.a, group.b, group.c], &grid.raft_peers);
    sends.submit(vec![snapshot.clone()]);
    yield_ready().await;
    assert!(
        !faults.logged_hits.lock().unwrap().is_empty(),
        "snapshot entered the HTTP transport"
    );
    assert_eq!(grid.diagnostics.snapshot().snapshot_sends_in_flight, 1);
    sends.shutdown().await;
    assert_eq!(grid.diagnostics.snapshot().snapshot_send_failures, 3);

    let mut sends = outbox(&grid);
    sends.submit(vec![snapshot]);
    group.raft.campaign(group.c);
    group.raft.tick_node(group.c);
    assert_eq!(grid.raft.leader_id(), Some(group.c));
    sends.wait_idle().await;
    let outcome = grid.diagnostics.snapshot();
    assert_eq!(outcome.snapshot_send_attempts, 4);
    assert_eq!(outcome.snapshot_send_failures, 4);
    assert_eq!(outcome.snapshot_send_successes, 0);
    assert_eq!(outcome.snapshot_sends_in_flight, 0);
    eprintln!(
        "snapshot reservations={} successes={} failures={} in_flight={}",
        outcome.snapshot_send_attempts,
        outcome.snapshot_send_successes,
        outcome.snapshot_send_failures,
        outcome.snapshot_sends_in_flight
    );
    assert!(outcome.last_error.unwrap().contains("lost authority"));
}

#[tokio::test(start_paused = true)]
async fn e2_13_own_voter_removal_retries_lost_ack_and_cancel_then_observes_success() {
    let mut group = DrainCluster::new().await;
    group
        .raft
        .request_leadership_transfer(group.a, group.b)
        .unwrap();
    group.raft.tick_node(group.b);
    let (mut grid, _) = group.grid(group.a);
    let (send, mut calls) = mpsc::unbounded_channel();
    grid.message_sink = Arc::new(super::raft_outbox_recovery_tests::Controlled(send));
    let mut sends = outbox(&grid);
    sends.retry_local_removal(&grid).unwrap();
    let first = next(&mut calls).await;
    assert!(grid.drain_remove_proposed.load(Ordering::SeqCst));
    assert_eq!(
        first.wire.decode().unwrap().get_msg_type(),
        MessageType::MsgPropose
    );
    sends.retry_local_removal(&grid).unwrap();
    yield_ready().await;
    assert!(
        calls.try_recv().is_err(),
        "a second own-voter removal started before the first acknowledged"
    );
    first
        .finish
        .send(Err(CacheError::Backend("fixture lost HTTP ACK".into())))
        .unwrap();
    sends.wait_idle().await;
    assert!(!grid.drain_remove_proposed.load(Ordering::SeqCst));

    sends.reconcile_peers(&[group.a, group.b, group.c], &grid.raft_peers);
    sends.retry_local_removal(&grid).unwrap();
    let cancelled = next(&mut calls).await;
    sends.shutdown().await;
    assert!(cancelled.finish.is_closed());
    assert!(!grid.drain_remove_proposed.load(Ordering::SeqCst));

    let mut sends = outbox(&grid);
    sends.retry_local_removal(&grid).unwrap();
    let success = next(&mut calls).await;
    assert!(grid.raft.voter_ids().unwrap().contains(&group.a));
    group.raft.drain_until_idle([success.wire]);
    group.raft.tick_node(group.b);
    assert!(!group
        .raft
        .node(group.b)
        .voter_ids()
        .unwrap()
        .contains(&group.a));
    success.finish.send(Ok(())).unwrap();
    sends.wait_idle().await;
    assert!(grid.drain_remove_proposed.load(Ordering::SeqCst));
}

#[tokio::test(start_paused = true)]
async fn e2_14_timeout_now_bypasses_occupied_fifo_and_is_not_replayed() {
    let group = DrainCluster::new().await;
    let (grid, mut sends, mut calls) = controlled(&group);
    let term = grid.raft.snapshot().term;
    sends.submit(vec![append(group.a, group.b, term, 10, 0)]);
    let occupied = next(&mut calls).await;
    sends.submit(grid.raft.transfer_leadership(group.b).unwrap());
    let lost = next(&mut calls).await;
    assert_eq!(lost.wire.to, group.b);
    assert_eq!(
        lost.wire.decode().unwrap().get_msg_type(),
        MessageType::MsgTimeoutNow
    );
    lost.finish
        .send(Err(CacheError::Backend("fixture lost TimeoutNow".into())))
        .unwrap();
    yield_ready().await;
    assert!(grid.raft.transfer_leadership(group.b).unwrap().is_empty());
    // Let the existing election window close. Tick output never includes a
    // retransmission of TimeoutNow, and no retry is queued beside the old RPC.
    for _ in 0..10 {
        let tick = grid.raft.tick().unwrap();
        assert!(tick
            .iter()
            .all(|message| message.decode().unwrap().get_msg_type() != MessageType::MsgTimeoutNow));
    }
    assert!(calls.try_recv().is_err());
    sends.submit(grid.raft.transfer_leadership(group.b).unwrap());
    let fresh = next(&mut calls).await;
    assert_eq!(
        fresh.wire.decode().unwrap().get_msg_type(),
        MessageType::MsgTimeoutNow
    );
    fresh.finish.send(Ok(())).unwrap();
    occupied.finish.send(Ok(())).unwrap();
    sends.wait_idle().await;
    assert!(calls.try_recv().is_err());
}

#[tokio::test(start_paused = true)]
async fn e2_15_late_reply_and_routine_heartbeat_cannot_complete_new_read() {
    let group = DrainCluster::new().await;
    let (grid, mut sends, mut calls) = controlled(&group);
    let follower = group.raft.node(group.b);
    let voter = group.raft.node(group.c);
    let heartbeat_to_c = |messages: Vec<RaftWireMessage>| {
        messages
            .into_iter()
            .find(|message| {
                message.to == group.c
                    && message.decode().unwrap().get_msg_type() == MessageType::MsgHeartbeat
            })
            .unwrap()
    };
    let ordinary = heartbeat_to_c(grid.raft.tick().unwrap());
    assert!(ordinary.decode().unwrap().context.is_empty());
    let (first, request) = follower.begin_read_index().unwrap();
    let first_heartbeat =
        heartbeat_to_c(grid.raft.step(request.into_iter().next().unwrap()).unwrap());
    let (second, request) = follower.begin_read_index().unwrap();
    let second_heartbeat =
        heartbeat_to_c(grid.raft.step(request.into_iter().next().unwrap()).unwrap());
    assert_ne!(
        first_heartbeat.decode().unwrap().context,
        second_heartbeat.decode().unwrap().context
    );
    drop(first);
    let schedule = vec![first_heartbeat, ordinary, second_heartbeat];
    sends.submit(schedule.clone());
    let mut complete = std::pin::pin!(second.complete());
    for (index, expected) in schedule.into_iter().enumerate() {
        let actual = next(&mut calls).await;
        assert_eq!(actual.wire, expected);
        let mut replies = Vec::new();
        for ack in voter.step(actual.wire).unwrap() {
            replies.extend(grid.raft.step(ack).unwrap().into_iter().filter(|wire| {
                wire.to == group.b
                    && wire.decode().unwrap().get_msg_type() == MessageType::MsgReadIndexResp
            }));
        }
        assert_eq!(replies.len(), usize::from(index != 1));
        for reply in replies {
            assert!(follower.step(reply).unwrap().is_empty());
        }
        actual.finish.send(Ok(())).unwrap();
        if index < 2 {
            assert!(futures_util::poll!(complete.as_mut()).is_pending());
        }
    }
    assert!(complete.await.is_ok());
    sends.wait_idle().await;
}

#[tokio::test]
async fn e2_17_shutdown_workers_share_the_existing_wall_clock_budget() {
    let (shutdown, _closed) = watch::channel(false);
    let (_hold_drive, drive_rx) = std::sync::mpsc::channel();
    let (_hold_reads, reads_rx) = std::sync::mpsc::channel();
    let drive = GridDriveWorker {
        task: tokio::spawn(std::future::pending()),
        drained: drive_rx,
    };
    let reads = ReadTransportWorker {
        task: tokio::spawn(std::future::pending()),
        drained: reads_rx,
    };
    tokio::task::spawn_blocking(move || {
        let diagnostics = GridDriveDiagnostics::default();
        let start = Instant::now();
        finish_grid_workers(&shutdown, &drive, &reads, &diagnostics);
        assert_eq!(diagnostics.snapshot().send_failures, 2);
        let elapsed = start.elapsed();
        assert!(
            elapsed < GRID_RUNTIME_SHUTDOWN_TIMEOUT + Duration::from_millis(500),
            "worker timeouts added together: {elapsed:?}"
        );
    })
    .await
    .unwrap();
}

#[tokio::test(start_paused = true)]
async fn e2_16_direct_read_index_overtakes_queued_append_with_one_applied_effect() {
    let mut group = DrainCluster::new().await;
    let (grid, mut sends, mut calls) = controlled(&group);
    let follower = group.raft.node(group.b);
    let before = grid.raft.snapshot();
    propose_prefix(&grid.raft, 1);
    let mut original = grid.raft.take_outbound_messages();
    let pos = original.iter().position(|wire| wire.to == group.b).unwrap();
    let old_append = original.remove(pos);
    assert_eq!(
        old_append.decode().unwrap().get_msg_type(),
        MessageType::MsgAppend
    );
    sends.submit(vec![
        append(group.a, group.b, before.term, 10, 0),
        old_append.clone(),
    ]);
    let held = next(&mut calls).await;
    assert!(calls.try_recv().is_err());
    // Commit through C and withhold the resulting replication to B. The queued
    // Append is still the first delivery to B of this write.
    for wire in original {
        for ack in group.raft.node(group.c).step(wire).unwrap() {
            let _ = grid.raft.step(ack).unwrap();
        }
    }
    let index = before.applied_index + 1;
    assert_eq!(grid.raft.snapshot().applied_index, index);
    assert_eq!(follower.snapshot().last_log_index, before.last_log_index);
    // Raft may resend the write after a reject. Drop every other Append to B, so
    // that the queued one stays the first delivery.
    let filters = group.raft.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .to(group.b)
            .message_type(MessageType::MsgAppend)
            .action(RaftFilterAction::Drop),
    );
    let (pending, direct) = follower.begin_read_index().unwrap();
    group.raft.drain_until_idle(direct);
    let mut complete = std::pin::pin!(pending.complete());
    assert_eq!(follower.snapshot().applied_index, before.applied_index);
    assert!(futures_util::poll!(complete.as_mut()).is_pending());
    held.finish.send(Ok(())).unwrap();
    let delayed = next(&mut calls).await;
    assert_eq!(delayed.wire, old_append);
    filters.recover();
    group.raft.drain_until_idle([delayed.wire]);
    delayed.finish.send(Ok(())).unwrap();
    sends.wait_idle().await;
    group.raft.tick_node(group.a);
    let proof = tokio::time::timeout(GRID_DRIVE_INTERVAL, complete.as_mut())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(
        proof
            .with_snapshot(|snapshot, proven| {
                let prefix = &snapshot.value_prefixes[&hydracache::PartitionId::new(0)];
                (
                    snapshot.applied_index,
                    proven.get(),
                    prefix.version,
                    prefix.digest,
                )
            })
            .unwrap(),
        (index, index, 1, prefix_digest(1))
    );
    let after = follower.snapshot();
    assert_eq!(after.applied_index, before.applied_index + 1);
    assert_eq!(after.commands_committed, before.commands_committed + 1);
    assert_eq!(after.last_log_index, grid.raft.snapshot().last_log_index);
    assert_eq!(
        group.stores[&group.a].retained_entries().unwrap(),
        group.stores[&group.b].retained_entries().unwrap()
    );
}

#[tokio::test(start_paused = true)]
async fn e2_16_queued_append_of_an_old_term_neither_proves_a_read_nor_repeats_the_effect() {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    let (grid, mut sends, mut calls) = controlled(&group);
    let follower = group.raft.node(b);
    let before = grid.raft.snapshot();
    propose_prefix(&grid.raft, 1);
    let mut original = grid.raft.take_outbound_messages();
    let pos = original.iter().position(|wire| wire.to == b).unwrap();
    let old_append = original.remove(pos);
    sends.submit(vec![old_append.clone()]);
    let held = next(&mut calls).await;
    for wire in original {
        for ack in group.raft.node(c).step(wire).unwrap() {
            let _ = grid.raft.step(ack).unwrap();
        }
    }
    let index = before.applied_index + 1;
    assert_eq!(grid.raft.snapshot().applied_index, index);
    let filters = group.raft.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .to(b)
            .message_type(MessageType::MsgAppend)
            .action(RaftFilterAction::Drop),
    );
    let (pending, direct) = follower.begin_read_index().unwrap();
    group.raft.drain_until_idle(direct);
    let mut old_read = std::pin::pin!(pending.complete());
    assert!(futures_util::poll!(old_read.as_mut()).is_pending());

    group.raft.campaign(c);
    assert_eq!(group.raft.node(c).leader_id(), Some(c));
    assert!(follower.snapshot().term > before.term);
    // The queued Append reaches B only now, in the new term.
    assert_eq!(held.wire, old_append);
    let _ = follower.step(held.wire).unwrap();
    held.finish.send(Ok(())).unwrap();
    sends.wait_idle().await;
    assert_eq!(follower.snapshot().last_log_index, before.last_log_index);
    assert_eq!(follower.snapshot().applied_index, before.applied_index);
    let stale = tokio::time::timeout(Duration::from_secs(5), old_read.as_mut()).await;
    assert!(
        matches!(stale, Ok(Err(_))),
        "the read of the old term was not refused"
    );

    filters.recover();
    group.raft.tick_node(c);
    let (pending, direct) = follower.begin_read_index().unwrap();
    group.raft.drain_until_idle(direct);
    let proof = tokio::time::timeout(GRID_DRIVE_INTERVAL, pending.complete())
        .await
        .unwrap()
        .unwrap();
    let prefix = proof
        .with_snapshot(|snapshot, _| {
            let prefix = &snapshot.value_prefixes[&hydracache::PartitionId::new(0)];
            (prefix.version, prefix.digest)
        })
        .unwrap();
    assert_eq!(prefix, (1, prefix_digest(1)));
    assert_eq!(
        follower.snapshot().commands_committed,
        before.commands_committed + 1
    );
    assert_eq!(
        group.stores[&a].retained_entries().unwrap(),
        group.stores[&b].retained_entries().unwrap()
    );
}

#[tokio::test(start_paused = true)]
async fn e2_17_shutdown_cancels_multiple_full_queues_and_drains_existing_read_reservation() {
    let mut group = DrainCluster::new().await;
    let snapshot = prepare_snapshot(&mut group);
    let (mut grid, _) = group.grid(group.a);
    let (remove, mut calls) = mpsc::unbounded_channel();
    grid.message_sink = Arc::new(super::raft_outbox_recovery_tests::Controlled(remove));
    let (_temp, faults) = delayed_http(
        &mut grid,
        [group.b, group.c]
            .into_iter()
            .map(|id| TestRaftOutboundFaultRule {
                from: group.names[&group.a].to_string(),
                to: group.names[&id].to_string(),
                action: TestRaftOutboundFaultAction::Delay { millis: 1000 },
            })
            .collect(),
    );
    let mut sends = outbox(&grid);
    let term = grid.raft.snapshot().term;
    for peer in [group.b, group.c] {
        sends.submit(
            (1..=32)
                .map(|index| append(group.a, peer, term, index, 0))
                .collect(),
        );
    }
    sends.submit(vec![snapshot]);
    yield_ready().await;
    assert_eq!(faults.logged_hits.lock().unwrap().len(), 2);
    assert_eq!(grid.diagnostics.snapshot().snapshot_sends_in_flight, 1);
    group
        .raft
        .request_leadership_transfer(group.a, group.c)
        .unwrap();
    group.raft.tick_node(group.c);
    assert_eq!(grid.raft.leader_id(), Some(group.c));
    sends.retry_local_removal(&grid).unwrap();
    let removal = next(&mut calls).await;
    assert_eq!(
        removal.wire.decode().unwrap().get_msg_type(),
        MessageType::MsgPropose
    );
    assert!(grid.drain_remove_proposed.load(Ordering::SeqCst));
    let (stop, closed) = watch::channel(false);
    let reads = Arc::new(hydracache_cluster_raft::InMemoryRaftMessageSink::default());
    let (sender, read_worker) =
        spawn_read_transport_worker(reads.clone(), grid.diagnostics.clone(), closed);
    let reserved = sender.reserve().await.unwrap();
    stop.send(true).unwrap();
    sends.shutdown().await;
    assert!(removal.finish.is_closed());
    assert!(!grid.drain_remove_proposed.load(Ordering::SeqCst));
    let delivery = grid.diagnostics.snapshot();
    assert_eq!(delivery.snapshot_sends_in_flight, 0);
    assert_eq!(
        (
            delivery.snapshot_send_attempts,
            delivery.snapshot_send_failures
        ),
        (1, 1)
    );
    assert!(calls.try_recv().is_err());
    assert!(sender.is_closed());
    reserved.send(vec![append(group.a, group.b, term, 1, 0)]);
    read_worker.task.await.unwrap();
    assert_eq!(reads.messages().len(), 1);
    eprintln!("outbox shutdown: {:?}", grid.diagnostics.outbox);
}

async fn readmit_peer(group: &mut DrainCluster, id: u64, generation: u64, endpoint: &str) {
    let leader = group.raft.node(group.a);
    let candidate = ClusterCandidate::member(group.names[&id].clone())
        .generation(ClusterGeneration::new(generation))
        .endpoints(ClusterEndpoints {
            control: Some(endpoint.into()),
            ..Default::default()
        });
    let mut join = std::pin::pin!(leader.join_member(candidate));
    assert!(futures_util::poll!(join.as_mut()).is_pending());
    group.raft.drain_until_idle(leader.take_outbound_messages());
    group.raft.tick_node(group.a);
    assert_eq!(
        join.await.unwrap().generation,
        ClusterGeneration::new(generation)
    );
}

#[tokio::test(start_paused = true)]
async fn e2_18_removed_and_reappearing_id_does_not_inherit_the_old_workers() {
    let mut group = DrainCluster::new().await;
    let (grid, mut sends, mut calls) = controlled(&group);
    let term = grid.raft.snapshot().term;
    let endpoint = "http://127.0.0.1:49152";
    let b = group.b;
    let refresh = || {
        refresh_raft_peers(
            &grid.raft_peers,
            &grid.local_node_id,
            grid.local_endpoint.clone(),
            &grid.raft.members(),
            grid.local_generation,
            &[],
        );
    };
    readmit_peer(&mut group, b, 2, endpoint).await;
    refresh();
    let voters = grid.raft.voter_ids().unwrap();
    sends.reconcile_peers(&voters, &grid.raft_peers);
    sends.submit(vec![
        append(group.a, group.b, term, 1, 1_500_000),
        append(group.a, group.b, term, 2, 1_500_000),
    ]);
    let old = next(&mut calls).await;
    let old_peer = grid.raft_peers.read().unwrap()[&group.b].endpoint.clone();
    {
        let mut leave = std::pin::pin!(grid
            .raft
            .leave(&group.names[&group.b], ClusterGeneration::new(2)));
        assert!(futures_util::poll!(leave.as_mut()).is_pending());
        group
            .raft
            .drain_until_idle(grid.raft.take_outbound_messages());
        group.raft.tick_node(group.a);
        assert!(leave.await.unwrap().is_some());
    }
    readmit_peer(&mut group, b, 3, endpoint).await;
    refresh();
    assert_eq!(grid.raft_peers.read().unwrap()[&group.b].endpoint, old_peer);
    assert_eq!(grid.raft.voter_ids().unwrap(), voters);

    sends.reconcile_peers(&voters, &grid.raft_peers);
    sends.submit(vec![append(group.a, group.b, term, 99, 1_500_000)]);
    yield_ready().await;
    assert!(
        old.finish.is_closed(),
        "old generation RPC survived readmission"
    );
    assert!(
        calls.try_recv().is_err(),
        "stale queue or a second sender escaped"
    );
    sends.reconcile_peers(&voters, &grid.raft_peers);
    sends.submit(vec![append(group.a, group.b, term, 3, 1_500_000)]);
    let returned = next(&mut calls).await;
    assert_eq!(returned.wire.decode().unwrap().entries[0].index, 3);
    grid.raft_peers
        .write()
        .unwrap()
        .get_mut(&group.b)
        .unwrap()
        .endpoint = "127.0.0.1:49153".into();
    sends.reconcile_peers(&voters, &grid.raft_peers);
    yield_ready().await;
    assert!(returned.finish.is_closed());
    sends.reconcile_peers(&voters, &grid.raft_peers);
    sends.submit(vec![append(group.a, group.b, term, 4, 1_500_000)]);
    let new = next(&mut calls).await;
    assert_eq!(new.wire.decode().unwrap().entries[0].index, 4);
    new.finish.send(Ok(())).unwrap();
    sends.wait_idle().await;
    assert!(calls.try_recv().is_err());
}

struct HandlerGate {
    from: u64,
    to: u64,
    index: u64,
    kind: MessageType,
    entered: oneshot::Sender<()>,
    release: oneshot::Receiver<()>,
}

impl HandlerGate {
    fn matches(&self, message: &raft::eraftpb::Message) -> bool {
        message.from == self.from
            && message.to == self.to
            && message.get_msg_type() == self.kind
            && match self.kind {
                MessageType::MsgAppend => message
                    .entries
                    .iter()
                    .any(|entry| entry.index == self.index),
                MessageType::MsgAppendResponse => !message.reject && message.index == self.index,
                _ => false,
            }
    }
}

struct HandlerNetwork {
    handlers: OnceLock<BTreeMap<u64, RaftClusterMessageHandler>>,
    names: BTreeMap<u64, ClusterNodeId>,
    isolated: AtomicU64,
    gates: Mutex<Vec<HandlerGate>>,
    processed: Mutex<Vec<(u64, u64, MessageType, u64)>>,
    /// Receiver, previous entry and commit of every empty Append.
    empty_appends: Mutex<Vec<(u64, u64, u64)>>,
}

struct HandlerLink(std::sync::Weak<HandlerNetwork>);

#[async_trait::async_trait]
impl RaftMessageSink for HandlerLink {
    async fn send(&self, wire: RaftWireMessage) -> CacheResult<()> {
        let network = self.0.upgrade().expect("handler router alive");
        let isolated = network.isolated.load(Ordering::SeqCst);
        if wire.from == isolated || wire.to == isolated {
            return Err(CacheError::Backend(
                "fixture isolated the old leader".into(),
            ));
        }
        let message = wire.decode()?;
        if message.get_msg_type() == MessageType::MsgAppend && message.entries.is_empty() {
            network
                .empty_appends
                .lock()
                .unwrap()
                .push((message.to, message.index, message.commit));
        }
        let hold = {
            let mut gates = network.gates.lock().unwrap();
            let found = gates.iter().position(|gate| gate.matches(&message));
            found.map(|at| gates.remove(at))
        };
        if let Some(hold) = hold {
            hold.entered.send(()).unwrap();
            hold.release.await.unwrap();
        }
        let kind = message.get_msg_type();
        let opaque = ClusterOpaqueMessage::new(
            network.names[&wire.from].as_str(),
            network.names[&wire.to].as_str(),
            wire.term,
            wire.payload,
        );
        network
            .processed
            .lock()
            .unwrap()
            .push((wire.from, wire.to, kind, wire.term));
        network.handlers.get().unwrap()[&wire.to]
            .handle(ClusterRoute::RaftAppend, opaque)
            .await?;
        Ok(())
    }
}

type HandlerFixture = (
    Arc<HandlerNetwork>,
    BTreeMap<u64, GridDriveHandles>,
    Vec<mpsc::Receiver<Vec<RaftWireMessage>>>,
);

fn handler_network(group: &DrainCluster, voters: &[u64]) -> HandlerFixture {
    let network = Arc::new(HandlerNetwork {
        handlers: OnceLock::new(),
        names: group.names.clone(),
        isolated: AtomicU64::new(0),
        gates: Mutex::new(Vec::new()),
        processed: Mutex::new(Vec::new()),
        empty_appends: Mutex::new(Vec::new()),
    });
    let sink = Arc::new(HandlerLink(Arc::downgrade(&network)));
    let mut grids = BTreeMap::new();
    let mut receivers = Vec::new();
    let handlers = voters
        .iter()
        .copied()
        .map(|id| {
            let (mut grid, _) = group.grid(id);
            grid.draining.store(false, Ordering::SeqCst);
            let (handler, diagnostics, reads) = test_raft_handler(
                group.names[&id].clone(),
                id,
                grid.raft.clone(),
                grid.raft_peers.clone(),
                sink.clone(),
            );
            grid.diagnostics = diagnostics;
            grid.message_sink = sink.clone();
            grids.insert(id, grid);
            receivers.push(reads);
            (id, handler)
        })
        .collect();
    assert!(network.handlers.set(handlers).is_ok());
    (network, grids, receivers)
}

#[tokio::test(start_paused = true)]
async fn e2_19_bidirectional_handler_chain_progresses_then_isolation_elects_a_real_leader() {
    let group = DrainCluster::new().await;
    let (network, grids, _receivers) = handler_network(&group, &[group.a, group.b, group.c]);
    let a = &grids[&group.a];
    let b = &grids[&group.b];
    let c = &grids[&group.c];
    let mut a_box = outbox(a);
    let mut b_box = outbox(b);
    let mut c_box = outbox(c);
    let original = a.raft.snapshot();
    propose_prefix(&a.raft, 1);
    tokio::time::timeout(GRID_DRIVE_INTERVAL, drive(a, &mut a_box))
        .await
        .unwrap();
    drive(a, &mut a_box).await;
    assert_eq!(a.raft.snapshot().applied_index, original.applied_index + 1);
    {
        let received = network.processed.lock().unwrap();
        let append = received
            .iter()
            .position(|e| e.0 == group.a && e.1 == group.b && e.2 == MessageType::MsgAppend)
            .unwrap();
        let ack = received
            .iter()
            .position(|e| e.0 == group.b && e.1 == group.a && e.2 == MessageType::MsgAppendResponse)
            .unwrap();
        assert!(append < ack);
        assert!(received[ack + 1..]
            .iter()
            .any(|e| e.0 == group.a && e.2 == MessageType::MsgAppend));
    }
    let last = *a.diagnostics.last_raft_inbound.lock().unwrap();
    assert_eq!(last.unwrap().1, original.term);
    network.isolated.store(group.a, Ordering::SeqCst);
    for _ in 0..32 {
        tokio::time::advance(GRID_DRIVE_INTERVAL).await;
        drive(a, &mut a_box).await;
        drive(b, &mut b_box).await;
        drive(c, &mut c_box).await;
        if b.raft.leader_id().is_some_and(|id| id != group.a)
            && b.raft.leader_id() == c.raft.leader_id()
        {
            break;
        }
    }
    assert_eq!(*a.diagnostics.last_raft_inbound.lock().unwrap(), last);
    assert_eq!(b.raft.leader_id(), c.raft.leader_id());
    assert!(b.raft.leader_id().is_some_and(|id| id != group.a));
    assert!(b.raft.snapshot().term > original.term);
    let processed = network.processed.lock().unwrap();
    assert!(processed
        .iter()
        .any(|e| e.2 == MessageType::MsgRequestPreVote && e.0 != group.a));
    assert!(processed
        .iter()
        .any(|e| e.2 == MessageType::MsgRequestVote && e.3 > original.term));
}

struct ControlledCancellation {
    entered: Mutex<Option<oneshot::Sender<()>>>,
    dropping: Mutex<Option<oneshot::Sender<()>>>,
    release: Mutex<Option<std::sync::mpsc::Receiver<()>>>,
}

struct CancellationGuard {
    dropping: Option<oneshot::Sender<()>>,
    release: std::sync::mpsc::Receiver<()>,
}

impl Drop for CancellationGuard {
    fn drop(&mut self) {
        let _ = self.dropping.take().unwrap().send(());
        let _ = self.release.recv_timeout(Duration::from_secs(3));
    }
}

#[async_trait::async_trait]
impl RaftMessageSink for ControlledCancellation {
    async fn send(&self, wire: RaftWireMessage) -> CacheResult<()> {
        assert_eq!(
            wire.decode().unwrap().get_msg_type(),
            MessageType::MsgPropose
        );
        let _guard = CancellationGuard {
            dropping: self.dropping.lock().unwrap().take(),
            release: self.release.lock().unwrap().take().unwrap(),
        };
        self.entered
            .lock()
            .unwrap()
            .take()
            .unwrap()
            .send(())
            .unwrap();
        std::future::pending().await
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
async fn tester_e2_shutdown_waits_for_nested_removal_rpc() {
    // The cluster setup relies on a single-threaded schedule.
    let mut group = std::thread::spawn(|| {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(DrainCluster::new())
    })
    .join()
    .unwrap();
    group
        .raft
        .request_leadership_transfer(group.a, group.b)
        .unwrap();
    group.raft.tick_node(group.b);
    let (mut grid, _) = group.grid(group.a);
    assert_eq!(grid.raft.leader_id(), Some(group.b));
    let (entered_tx, entered) = oneshot::channel();
    let (dropping_tx, dropping) = oneshot::channel();
    let (release, release_rx) = std::sync::mpsc::channel();
    grid.message_sink = Arc::new(ControlledCancellation {
        entered: Mutex::new(Some(entered_tx)),
        dropping: Mutex::new(Some(dropping_tx)),
        release: Mutex::new(Some(release_rx)),
    });
    let mut outbox = GridRaftOutbox::new(&grid);
    outbox.reconcile_peers(&grid.raft.voter_ids().unwrap(), &grid.raft_peers);
    outbox.retry_local_removal(&grid).unwrap();
    tokio::time::timeout(Duration::from_secs(1), entered)
        .await
        .unwrap()
        .unwrap();
    let mut closing = tokio::spawn(outbox.shutdown());
    tokio::time::timeout(Duration::from_secs(1), dropping)
        .await
        .unwrap()
        .unwrap();
    let early = tokio::time::timeout(Duration::from_millis(150), &mut closing).await;
    let _ = release.send(());
    if early.is_err() {
        tokio::time::timeout(Duration::from_secs(1), closing)
            .await
            .unwrap()
            .unwrap();
    }
    assert!(
        early.is_err(),
        "outbox reported shutdown while the removal RPC task was still alive"
    );
}

async fn leave_member(group: &mut DrainCluster, id: u64) {
    let leader = group.raft.node(group.a);
    let mut leave = std::pin::pin!(leader.leave(&group.names[&id], ClusterGeneration::new(1)));
    assert!(futures_util::poll!(leave.as_mut()).is_pending());
    group.raft.drain_until_idle(leader.take_outbound_messages());
    group.raft.tick_node(group.a);
    assert!(leave.await.unwrap().is_some());
}

async fn held_voter_removal(count: usize, hold_kind: MessageType) {
    let mut group = DrainCluster::with_voters(count).await;
    let (a, b, c) = (group.a, group.b, group.c);
    let original = &[a, b, c][..count];
    let remaining: Vec<_> = original.iter().copied().filter(|&id| id != b).collect();
    let (network, grids, _receivers) = handler_network(&group, original);
    let leader = &grids[&a];
    let departing = &grids[&b];
    let mut outbox = outbox(leader);
    leave_member(&mut group, b).await;
    assert!(!departing
        .raft
        .members()
        .iter()
        .any(|m| m.node_id == group.names[&b]));
    let before = leader.raft.snapshot();
    let index = before.last_log_index + 1;
    let (entered_tx, entered) = oneshot::channel();
    let (release, release_rx) = oneshot::channel();
    let (from, to) = if hold_kind == MessageType::MsgAppend {
        (a, b)
    } else {
        (b, a)
    };
    network.gates.lock().unwrap().push(HandlerGate {
        from,
        to,
        index,
        kind: hold_kind,
        entered: entered_tx,
        release: release_rx,
    });
    drive_grid_once(leader, &[], &mut outbox).unwrap();
    tokio::time::timeout(GRID_DRIVE_INTERVAL, entered)
        .await
        .unwrap()
        .unwrap();
    for _ in 0..5 {
        tokio::time::advance(GRID_DRIVE_INTERVAL).await;
        drive_grid_once(leader, &[], &mut outbox).unwrap();
        yield_ready().await;
    }
    let held = leader.raft.snapshot();
    eprintln!(
        "held {count}->{} {hold_kind:?} leader={held:?} departing={:?}",
        count - 1,
        departing.raft.snapshot()
    );
    assert_eq!(
        held.last_log_index, index,
        "one configuration proposal across held ticks"
    );
    assert_eq!(departing.raft.voter_ids().unwrap(), original);
    assert!(departing.raft.snapshot().applied_index < index);
    assert!(
        !network
            .empty_appends
            .lock()
            .unwrap()
            .contains(&(b, index, index)),
        "an unacknowledged removal was announced to a slow peer"
    );
    assert_eq!(
        departing.raft.snapshot().last_log_index >= index,
        hold_kind == MessageType::MsgAppendResponse
    );
    assert_eq!(held.commit_index >= index, count == 3);
    assert_eq!(held.applied_index >= index, count == 3);
    assert_eq!(
        local_voter_drain_ready(original, b, false, remaining.len()),
        count == 3
    );
    release
        .send(())
        .expect("accepted Append must survive voter removal");
    outbox.wait_idle().await;
    drive(leader, &mut outbox).await;
    assert_eq!(
        voter_set(&leader.raft),
        BTreeSet::from_iter(remaining.iter().copied())
    );
    let committed = leader.raft.snapshot();
    assert_eq!(
        (
            committed.last_log_index,
            committed.commit_index,
            committed.applied_index
        ),
        (index, index, index)
    );
    let follower = departing.raft.snapshot();
    eprintln!(
        "released {count}->{} {hold_kind:?} voters={:?} commit={} applied={} last={}",
        count - 1,
        departing.raft.voter_ids().unwrap(),
        follower.commit_index,
        follower.applied_index,
        follower.last_log_index
    );
    assert_eq!(
        follower.last_log_index, index,
        "accepted removal entry reached departing voter"
    );
    let voters = departing.raft.voter_ids().unwrap();
    assert!(local_voter_drain_ready(&voters, b, false, remaining.len()));
    if count == 2 {
        assert_eq!(
            voter_set(&departing.raft),
            BTreeSet::from_iter(remaining.iter().copied())
        );
        assert_eq!(
            (follower.commit_index, follower.applied_index),
            (index, index)
        );
        for _ in 0..32 {
            assert!(
                departing.raft.tick().unwrap().is_empty(),
                "removed voter started an election"
            );
        }
        assert_eq!(departing.raft.snapshot().term, before.term);
    } else {
        // A+C can commit before B acknowledges the entry. B then keeps the old
        // voters and can still stop using the reachable old quorum.
        assert_eq!(voters, original);
        assert!(follower.commit_index < index && follower.applied_index < index);
        assert!(!local_voter_drain_ready(&voters, b, false, 1));
    }
    outbox.shutdown().await;
    assert_eq!(leader.diagnostics.outbox.active_workers(), 0);
}

#[tokio::test(start_paused = true)]
async fn e2_r2_two_to_one_held_removal_append() {
    held_voter_removal(2, MessageType::MsgAppend).await;
}

#[tokio::test(start_paused = true)]
async fn e2_r2_two_to_one_held_removal_response() {
    held_voter_removal(2, MessageType::MsgAppendResponse).await;
}

#[tokio::test(start_paused = true)]
async fn e2_r2_three_to_two_held_removal_append() {
    held_voter_removal(3, MessageType::MsgAppend).await;
}

#[tokio::test(start_paused = true)]
async fn e2_r2_three_to_two_held_removal_response() {
    held_voter_removal(3, MessageType::MsgAppendResponse).await;
}

#[tokio::test(start_paused = true)]
async fn e2_r2_retiring_queue_drains_fifo_and_keeps_its_sender_slot() {
    let group = DrainCluster::new().await;
    let (grid, mut outbox, mut calls) = controlled(&group);
    let term = grid.raft.snapshot().term;
    let msg = |to, index| append(group.a, to, term, index, 0);
    outbox.submit(vec![msg(group.b, 1), msg(group.b, 2)]);
    let first = next(&mut calls).await;
    outbox.reconcile_peers(&[group.a, group.c], &grid.raft_peers);
    outbox.submit(vec![msg(group.b, 3), msg(group.c, 4)]);
    yield_ready().await;
    assert!(
        !first.finish.is_closed(),
        "voter removal cancelled accepted work"
    );
    assert!(calls.try_recv().is_err(), "retiring sender lost its slot");
    assert_eq!(first.wire, msg(group.b, 1));
    first.finish.send(Ok(())).unwrap();
    let second = next(&mut calls).await;
    assert_eq!(second.wire, msg(group.b, 2));
    second.finish.send(Ok(())).unwrap();
    outbox.wait_idle().await;
    yield_ready().await;
    outbox.reconcile_peers(&[group.a, group.c], &grid.raft_peers);
    outbox.submit(vec![msg(group.c, 5)]);
    let current = next(&mut calls).await;
    assert_eq!(current.wire, msg(group.c, 5));
    current.finish.send(Ok(())).unwrap();
    outbox.shutdown().await;
    assert_eq!(grid.diagnostics.outbox.active_workers(), 0);
}

#[tokio::test(start_paused = true)]
async fn e2_r2_retiring_queue_has_one_deadline_for_all_accepted_rpcs() {
    let group = DrainCluster::new().await;
    let (grid, mut outbox, mut calls) = controlled(&group);
    let term = grid.raft.snapshot().term;
    outbox.submit(
        (1..=3)
            .map(|i| append(group.a, group.b, term, i, 0))
            .collect(),
    );
    let first = next(&mut calls).await;
    let roster = [group.a, group.c];
    outbox.reconcile_peers(&roster, &grid.raft_peers);
    tokio::time::advance(RAFT_HTTP_REQUEST_TIMEOUT / 2).await;
    assert!(
        !first.finish.is_closed(),
        "removed sender never entered bounded drain"
    );
    first.finish.send(Ok(())).unwrap();
    let second = next(&mut calls).await;
    outbox.reconcile_peers(&roster, &grid.raft_peers);
    tokio::time::advance(RAFT_HTTP_REQUEST_TIMEOUT / 2).await;
    yield_ready().await;
    assert!(
        second.finish.is_closed(),
        "drain deadline restarted for the second RPC"
    );
    assert!(calls.try_recv().is_err());
    assert_eq!(grid.diagnostics.outbox.active_workers(), 0);
}

#[tokio::test(start_paused = true)]
async fn e2_r2_membership_proposal_can_retry_after_new_term() {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    let (network, grids, _receivers) = handler_network(&group, &[a, b, c]);
    let leader = &grids[&a];
    let mut outbox = outbox(leader);
    leave_member(&mut group, b).await;
    let before = leader.raft.snapshot();
    let index = before.last_log_index + 1;
    let (entered_tx, entered) = oneshot::channel();
    let (release, release_rx) = oneshot::channel();
    network.gates.lock().unwrap().push(HandlerGate {
        from: a,
        to: b,
        index,
        kind: MessageType::MsgAppend,
        entered: entered_tx,
        release: release_rx,
    });
    network.isolated.store(c, Ordering::SeqCst);
    drive_grid_once(leader, &[], &mut outbox).unwrap();
    tokio::time::timeout(GRID_DRIVE_INTERVAL, entered)
        .await
        .unwrap()
        .unwrap();
    for _ in 0..5 {
        tokio::time::advance(GRID_DRIVE_INTERVAL).await;
        drive_grid_once(leader, &[], &mut outbox).unwrap();
        yield_ready().await;
    }
    let held = leader.raft.snapshot();
    assert_eq!(
        held.last_log_index, index,
        "one change while both acknowledgments are unavailable"
    );
    assert_eq!(held.applied_index, before.applied_index);
    assert_eq!(held.commit_index, before.commit_index);

    group.raft.campaign(c);
    assert_eq!(group.raft.leader_id(), Some(c));
    assert!(leader.raft.snapshot().term > before.term);
    assert_eq!(leader.raft.snapshot().role, RaftRuntimeRole::Follower);
    drive_grid_once(leader, &[], &mut outbox).unwrap();
    release.send(()).unwrap();
    outbox.wait_idle().await;
    group.raft.request_leadership_transfer(c, a).unwrap();
    group.raft.tick_node(a);
    let reelected = leader.raft.snapshot();
    assert_eq!(leader.raft.leader_id(), Some(a));
    assert!(reelected.term > held.term);
    assert_eq!(leader.raft.voter_ids().unwrap(), [a, b, c]);
    assert!(!leader
        .raft
        .members()
        .iter()
        .any(|m| m.node_id == group.names[&b]));

    network.isolated.store(0, Ordering::SeqCst);
    drive(leader, &mut outbox).await;
    assert_eq!(voter_set(&leader.raft), BTreeSet::from([a, c]));
    let finished = leader.raft.snapshot();
    assert_eq!(finished.last_log_index, reelected.last_log_index + 1);
    assert_eq!(finished.applied_index, finished.last_log_index);
    let entries = group.stores[&a].retained_entries().unwrap();
    assert!(entries
        .iter()
        .any(|e| e.index == index && e.term > before.term));
    assert_eq!(
        entries
            .iter()
            .filter(|e| e.get_entry_type() == EntryType::EntryConfChange)
            .count(),
        1
    );
}

#[tokio::test(start_paused = true)]
async fn e2_r2_readmitted_voter_waits_for_its_retiring_queue_to_finish() {
    let group = DrainCluster::new().await;
    let (grid, mut outbox, mut calls) = controlled(&group);
    let term = grid.raft.snapshot().term;
    let msg = |index| append(group.a, group.b, term, index, 0);
    let voters = grid.raft.voter_ids().unwrap();
    outbox.submit(vec![msg(1)]);
    let first = next(&mut calls).await;
    outbox.reconcile_peers(&[group.a, group.c], &grid.raft_peers);
    outbox.reconcile_peers(&voters, &grid.raft_peers);
    let discarded = || {
        grid.diagnostics
            .outbox
            .discarded_on_peer_change
            .load(Ordering::Relaxed)
    };
    let before = discarded();
    outbox.submit(vec![msg(2)]);
    assert_eq!(
        discarded(),
        before + 1,
        "the refused message was not counted"
    );
    first.finish.send(Ok(())).unwrap();
    outbox.wait_idle().await;
    yield_ready().await;
    assert!(
        calls.try_recv().is_err(),
        "a retiring queue accepted new work"
    );
    outbox.reconcile_peers(&voters, &grid.raft_peers);
    outbox.submit(vec![msg(3)]);
    let current = next(&mut calls).await;
    assert_eq!(current.wire, msg(3));
    current.finish.send(Ok(())).unwrap();
    outbox.shutdown().await;
}

#[derive(Clone, Copy, PartialEq)]
enum Later {
    MembershipPass,
    ClientWrite,
}

/// B asks for its own removal, the leader appends another entry before B's
/// acknowledgment arrives, and that entry reaches B last.
async fn forwarded_removal_with_a_later_entry(later: Later) {
    let mut group = DrainCluster::with_voters(2).await;
    let (a, b) = (group.a, group.b);
    let (network, grids, _receivers) = handler_network(&group, &[a, b]);
    let leader = &grids[&a];
    let departing = &grids[&b];
    let mut outbox = outbox(leader);
    leave_member(&mut group, b).await;
    let before = leader.raft.snapshot();
    let index = before.last_log_index + 1;
    let gate = |from, to, index, kind| {
        let (entered_tx, entered) = oneshot::channel();
        let (release, release_rx) = oneshot::channel();
        network.gates.lock().unwrap().push(HandlerGate {
            from,
            to,
            index,
            kind,
            entered: entered_tx,
            release: release_rx,
        });
        (entered, release)
    };
    let (acked, release_ack) = gate(b, a, index, MessageType::MsgAppendResponse);
    let (mut sent, release_later) = gate(a, b, index + 1, MessageType::MsgAppend);

    let sink = leader.message_sink.clone();
    let proposal = departing.raft.request_remove_voter(b).unwrap();
    assert_eq!(proposal.len(), 1);
    let forwarded = tokio::spawn(async move {
        for wire in proposal {
            let _ = sink.send(wire).await;
        }
    });
    tokio::time::timeout(GRID_DRIVE_INTERVAL, acked)
        .await
        .unwrap()
        .unwrap();
    assert_eq!(leader.raft.snapshot().last_log_index, index);
    assert_eq!(leader.raft.snapshot().commit_index, before.commit_index);
    if later == Later::ClientWrite {
        // No tick here: a heartbeat round trip would make B reject an empty
        // Append early enough for the leader to step back to the removal.
        propose_prefix(&leader.raft, 1);
        outbox.reconcile_peers(&[a, b], &leader.raft_peers);
        outbox.submit(leader.raft.take_outbound_messages());
        yield_ready().await;
    } else {
        for _ in 0..3 {
            drive_grid_once(leader, &[], &mut outbox).unwrap();
            yield_ready().await;
            tokio::time::advance(GRID_DRIVE_INTERVAL).await;
        }
    }
    let extra = u64::from(later == Later::ClientWrite);
    assert_eq!(
        leader.raft.snapshot().last_log_index,
        index + extra,
        "the membership pass repeated a forwarded voter change"
    );
    assert_eq!(sent.try_recv().is_ok(), later == Later::ClientWrite);

    release_ack.send(()).unwrap();
    forwarded.await.unwrap();
    yield_ready().await;
    assert_eq!(voter_set(&leader.raft), BTreeSet::from([a]));
    assert_eq!(
        voter_set(&departing.raft),
        BTreeSet::from([a]),
        "the departing voter never learned that its removal committed"
    );
    assert_eq!(departing.raft.snapshot().applied_index, index);
    let mut commits = network.empty_appends.lock().unwrap().clone();
    commits.retain(|&(to, _, commit)| to == b && commit >= index);
    assert_eq!(
        commits,
        [(b, index, index)],
        "the departing voter must get one commit, not a second wait"
    );
    assert!(local_voter_drain_ready(
        &departing.raft.voter_ids().unwrap(),
        b,
        false,
        1
    ));
    let _ = release_later.send(());
    outbox.wait_idle().await;
    let term = departing.raft.snapshot().term;
    for _ in 0..32 {
        assert!(departing.raft.tick().unwrap().is_empty());
    }
    assert_eq!(departing.raft.snapshot().term, term);
    outbox.shutdown().await;
}

#[tokio::test(start_paused = true)]
async fn e2_r2_forwarded_removal_is_not_repeated_by_the_membership_pass() {
    forwarded_removal_with_a_later_entry(Later::MembershipPass).await;
}

#[tokio::test(start_paused = true)]
async fn e2_r2_departing_voter_learns_its_removal_behind_a_queued_client_write() {
    forwarded_removal_with_a_later_entry(Later::ClientWrite).await;
}

#[tokio::test(start_paused = true)]
async fn e2_r2_lost_removal_commit_does_not_make_the_departing_voter_grow_the_log() {
    let mut group = DrainCluster::with_voters(2).await;
    let (a, b) = (group.a, group.b);
    let (network, mut grids, _receivers) = handler_network(&group, &[a, b]);
    leave_member(&mut group, b).await;
    let mut departing = grids.remove(&b).unwrap();
    let leader = &grids[&a];
    let index = leader.raft.snapshot().last_log_index + 1;
    let (entered_tx, entered) = oneshot::channel();
    let (release, release_rx) = oneshot::channel();
    network.gates.lock().unwrap().push(HandlerGate {
        from: b,
        to: a,
        index,
        kind: MessageType::MsgAppendResponse,
        entered: entered_tx,
        release: release_rx,
    });
    departing.draining = Arc::new(AtomicBool::new(true));
    let mut outbox = outbox(&departing);
    outbox.retry_local_removal(&departing).unwrap();
    tokio::time::timeout(GRID_DRIVE_INTERVAL, entered)
        .await
        .unwrap()
        .unwrap();
    // The acknowledgment arrives, every answer to B is lost.
    network.isolated.store(b, Ordering::SeqCst);
    release.send(()).unwrap();
    outbox.wait_idle().await;
    network.isolated.store(0, Ordering::SeqCst);
    assert_eq!(voter_set(&leader.raft), BTreeSet::from([a]));
    assert_eq!(voter_set(&departing.raft), BTreeSet::from([a, b]));

    for _ in 0..30 {
        outbox.reconcile_peers(&departing.raft.voter_ids().unwrap(), &departing.raft_peers);
        outbox.retry_local_removal(&departing).unwrap();
        outbox.wait_idle().await;
        yield_ready().await;
    }
    let grown = leader.raft.snapshot().last_log_index - index;
    assert!(grown <= 1, "repeated removals added {grown} entries");
    outbox.shutdown().await;
}
