//! Competing primary Starts at the same applied epoch.
use super::*;
use hydracache::{PrimaryRebalanceWave, RaftMetadataCommand};
use hydracache_cluster_raft::RaftMetadataCommandEnvelope;

#[path = "imap_put_start_apply_tests.rs"]
mod apply;
#[path = "imap_put_handoff_cut_tests.rs"]
mod cut;
#[path = "imap_put_promotion_apply_tests.rs"]
mod promotion;
#[path = "imap_put_start_repeat_tests.rs"]
mod repeat;
#[path = "imap_put_start_restart_tests.rs"]
mod restart;
#[path = "imap_put_start_send_tests.rs"]
mod send;

async fn next_packet<F: Future>(
    attempt: Pin<&mut F>,
    incoming: &mut UnboundedReceiver<RaftWireMessage>,
    voter: u64,
    kind: MessageType,
) -> RaftWireMessage {
    let packet = tokio::select! {
        biased;
        _ = attempt => panic!("Start on voter {voter} completed before {kind:?}"),
        packet = incoming.recv() => packet.expect("Start sink alive"),
    };
    assert_eq!((packet.from, packet.to), (voter, 1));
    assert_eq!(packet.decode().unwrap().get_msg_type(), kind);
    packet
}

fn assert_applied_starts(
    cluster: &RuntimeRaftCluster,
    before: &RaftPartitionSnapshot,
    envelope_count: usize,
    entries: u64,
    applied: &[RaftMetadataCommandEnvelope],
    active: Option<&PrimaryRebalanceWave>,
) {
    for voter in 1..=3 {
        let raft = cluster.node(voter);
        let view = raft.partition_snapshot().unwrap();
        assert_eq!(view.applied_index, before.applied_index + entries);
        assert_eq!(view.commit_index, view.applied_index);
        assert_eq!(view.epoch, active.map_or(before.epoch, |wave| wave.id));
        assert_eq!(view.primary_rebalance.as_ref(), active);
        assert_eq!(view.value_prefixes, before.value_prefixes);
        assert_eq!(&raft.command_envelopes()[envelope_count..], applied);
    }
}

fn prepare_requested(group: &mut Group) -> [PrimaryRebalanceWave; 2] {
    let Group {
        cluster,
        fixture,
        unrelated,
        ..
    } = group;
    let replicas = [&fixture.owner, &fixture.transport.replicas[0]];
    let leader = cluster.node(1);
    let initial = leader.partition_snapshot().unwrap();

    let first = replicas[0].placement(&initial, *unrelated).unwrap();
    let second = (0..D2_PARTITION_COUNT.get())
        .filter(|&part| PartitionId::new(part) != *unrelated)
        .filter_map(|part| replicas[1].placement(&initial, PartitionId::new(part)))
        .find(|placement| placement.backups[0] != first.backups[0])
        .expect("second partition with a different synchronous backup");
    assert_ne!(first.partition, second.partition);
    let layouts = [first, second];
    assert!(!initial.value_prefixes.contains_key(&layouts[1].partition));
    leader
        .propose_value_prefix(PartitionValuePrefix {
            partition: layouts[1].partition,
            epoch: initial.epoch,
            version: 1,
            previous: [0; 32],
            digest: [8; 32],
        })
        .unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(1);

    let before = leader.partition_snapshot().unwrap();
    assert_eq!(before.epoch, ClusterEpoch::new(3));
    let id = ClusterEpoch::new(before.epoch.value() + 1);
    let tasks = layouts.map(|placement| {
        assert_eq!(before.value_prefixes[&placement.partition].version, 1);
        assert!(admitted(&before, &placement.primary));
        assert!(admitted(&before, &placement.backups[0]));
        PrimaryTransferTask {
            partition: placement.partition,
            source: placement.primary,
            target: placement.backups[0].clone(),
            recovery: false,
        }
    });
    std::array::from_fn(|index| PrimaryRebalanceWave {
        id,
        scope: replicas[index].repair_scope(),
        sync_backups: replicas[index].replication.sync_backups,
        tasks: vec![tasks[index].clone()],
        completed: 0,
        cancelled: false,
    })
}

fn targets_of(wave: &PrimaryRebalanceWave) -> Vec<(PartitionId, PartitionMember)> {
    wave.tasks
        .iter()
        .map(|task| (task.partition, task.target.clone()))
        .collect()
}

fn assert_start_refused<T: Debug>(result: CacheResult<T>, reason: &str) {
    let error = result.expect_err("Start must refuse this request");
    let CacheError::Backend(message) = error else {
        panic!("expected a primary wave refusal, got {error:?}");
    };
    assert_eq!(message, format!("W10f replica repair: {reason}"));
}

async fn capture_start<F: Future>(
    mut attempt: Pin<&mut F>,
    incoming: &mut UnboundedReceiver<RaftWireMessage>,
    cluster: &mut RuntimeRaftCluster,
    voter: u64,
    wanted: &PrimaryRebalanceWave,
) -> (RaftWireMessage, RaftMetadataCommandEnvelope) {
    let read = next_packet(attempt.as_mut(), incoming, voter, MessageType::MsgReadIndex).await;
    cluster.drain_until_idle([read]);
    let proposal = next_packet(attempt, incoming, voter, MessageType::MsgPropose).await;
    let decoded = proposal.decode().unwrap();
    assert_eq!(decoded.entries.len(), 1);
    let envelope = RaftMetadataCommandEnvelope::decode(decoded.entries[0].data.as_ref()).unwrap();
    assert_eq!(
        envelope.command,
        RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Start {
            id: wanted.id,
            scope: wanted.scope,
            sync_backups: wanted.sync_backups,
            tasks: wanted.tasks.clone(),
        })
    );
    (proposal, envelope)
}

async fn run_starts(order: &[usize], identical: bool) {
    let mut group = Group::new().await;
    let mut requested = prepare_requested(&mut group);
    if identical {
        requested[1] = requested[0].clone();
    }
    let Group {
        mut cluster,
        fixture,
        ..
    } = group;
    let replicas = [&fixture.owner, &fixture.transport.replicas[0]];
    let voters = [2, 3];
    let raft = voters.map(|voter| cluster.node(voter));
    let leader = cluster.node(1);
    let before = leader.partition_snapshot().unwrap();
    let envelope_count = leader.command_envelopes().len();
    assert_applied_starts(&cluster, &before, envelope_count, 0, &[], None);
    let targets = requested.each_ref().map(targets_of);
    assert_eq!(requested[0].scope, requested[1].scope);
    assert_eq!(
        [requested[0].sync_backups, requested[1].sync_backups],
        [1, 1]
    );
    let ((sink_a, incoming_a), (sink_b, incoming_b)) = (record_requests(), record_requests());
    let sinks = [sink_a, sink_b];
    let mut incoming = [incoming_a, incoming_b];
    let mut attempts = std::array::from_fn::<_, 2, _>(|index| {
        Box::pin(replicas[index].start_primary_wave(&raft[index], &sinks[index], &targets[index]))
    });
    let mut held = [None, None];

    // Issue the same reads in both cases. Vary only the delivery order of Starts.
    for (index, attempt) in attempts.iter_mut().enumerate() {
        if order.contains(&index) {
            held[index] = Some(
                capture_start(
                    attempt.as_mut(),
                    &mut incoming[index],
                    &mut cluster,
                    voters[index],
                    &requested[index],
                )
                .await,
            );
            assert_applied_starts(&cluster, &before, envelope_count, 0, &[], None);
        }
    }

    if let [Some((_, a)), Some((_, b))] = &held {
        assert_eq!(a.command_id == b.command_id, identical);
    }
    let winner = order[0];
    let mut applied = Vec::new();
    for (offset, &index) in order.iter().enumerate() {
        let (packet, envelope) = held[index].take().unwrap();
        cluster.drain_until_idle([packet]);
        cluster.tick_node(1);
        if !identical || index == winner {
            applied.push(envelope);
        }
        assert_applied_starts(
            &cluster,
            &before,
            envelope_count,
            offset as u64 + 1,
            &applied,
            Some(&requested[winner]),
        );
    }

    for &index in order {
        let issued = Instant::now();
        let reply = attempts[index].as_mut().await;
        if index == winner || identical {
            assert_eq!(reply.expect("own Start succeeded"), requested[index]);
        } else {
            assert_start_refused(reply, "primary wave conflicts with the requested tasks");
        }
        assert!(Instant::now() - issued < WRITE_WAIT);
        assert!(incoming[index].try_recv().is_err());
    }
}

#[tokio::test(start_paused = true)]
async fn plan015_each_manual_start_applies_when_alone() {
    run_starts(&[0], false).await;
    run_starts(&[1], false).await;
}

#[tokio::test(start_paused = true)]
async fn plan016_competing_manual_starts_refuse_b_when_a_arrives_first() {
    run_starts(&[0, 1], false).await;
}

#[tokio::test(start_paused = true)]
async fn plan016_competing_manual_starts_refuse_a_when_b_arrives_first() {
    run_starts(&[1, 0], false).await;
}

#[tokio::test(start_paused = true)]
async fn plan016_identical_concurrent_starts_acknowledge_one_wave() {
    run_starts(&[0, 1], true).await;
    run_starts(&[1, 0], true).await;
}

// Shift the configuration *after* the submitter consumed its ReadIndex proof.
// This is a limitation of a proposed pause, not a second placement epoch.
#[tokio::test(start_paused = true)]
async fn plan015_already_forwarded_start_can_cross_voter_removal() {
    let Group {
        mut cluster,
        fixture,
        unrelated,
        ..
    } = Group::new().await;
    let leader = cluster.node(1);
    let voter = cluster.node(2);
    let initial = voter.partition_snapshot().unwrap();
    let roles = fixture.owner.placement(&initial, unrelated).unwrap();
    let targets = [(unrelated, roles.backups[0].clone())];
    let (sink, mut incoming) = record_requests();
    let mut op = Box::pin(fixture.owner.start_primary_wave(&voter, &sink, &targets));
    let read = next_packet(op.as_mut(), &mut incoming, 2, MessageType::MsgReadIndex).await;
    cluster.drain_until_idle([read]);
    let packet = next_packet(op.as_mut(), &mut incoming, 2, MessageType::MsgPropose).await;
    let envelope =
        RaftMetadataCommandEnvelope::decode(&packet.decode().unwrap().entries[0].data).unwrap();
    let RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Start {
        id,
        scope,
        sync_backups,
        tasks,
    }) = envelope.command
    else {
        panic!("Start required")
    };
    assert_eq!(id.value(), initial.epoch.value() + 1);
    assert_eq!(tasks.len(), 1);
    assert_eq!(tasks[0].partition, unrelated);
    assert_eq!(tasks[0].target, targets[0].1);
    assert!(leader.voter_ids().unwrap().contains(&3));
    cluster.drain_until_idle(leader.propose_remove_voter(3).unwrap());
    cluster.tick_node(1);
    for node in [&leader, &voter] {
        let cut = node.partition_snapshot().unwrap();
        assert_eq!((cut.term, cut.epoch), (initial.term, initial.epoch));
        assert_eq!(cut.applied_index, initial.applied_index + 1);
        assert!(cut.primary_rebalance.is_none());
        assert!(!node.voter_ids().unwrap().contains(&3));
    }
    cluster.drain_until_idle([packet]);
    cluster.tick_node(1);
    let wave = op.await.unwrap();
    assert_eq!(
        wave,
        PrimaryRebalanceWave {
            id,
            scope,
            sync_backups,
            tasks,
            completed: 0,
            cancelled: false
        }
    );
    for node in [&leader, &voter] {
        let cut = node.partition_snapshot().unwrap();
        assert_eq!(cut.applied_index, initial.applied_index + 2);
        assert_eq!(cut.commit_index, cut.applied_index);
        assert_eq!((cut.term, cut.epoch), (initial.term, id));
        assert_eq!(cut.primary_rebalance.as_ref(), Some(&wave));
    }
    eprintln!(
        "PLAN015 changed_after_submit remove_index={} applied_start={} accepted=true",
        initial.applied_index + 1,
        initial.applied_index + 2
    );
}
