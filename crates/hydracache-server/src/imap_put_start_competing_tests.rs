//! Competing manual Starts at the same applied epoch.
use super::*;
use hydracache::{PrimaryRebalanceWave, RaftMetadataCommand};
use hydracache_cluster_raft::RaftMetadataCommandEnvelope;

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
    applied: &[RaftMetadataCommandEnvelope],
    active: Option<&PrimaryRebalanceWave>,
) {
    for voter in 1..=3 {
        let raft = cluster.node(voter);
        let view = raft.partition_snapshot().unwrap();
        assert_eq!(
            view.applied_index,
            before.applied_index + applied.len() as u64
        );
        assert_eq!(view.commit_index, view.applied_index);
        assert_eq!(view.epoch, active.map_or(before.epoch, |wave| wave.id));
        assert_eq!(view.primary_rebalance.as_ref(), active);
        assert_eq!(view.value_prefixes, before.value_prefixes);
        assert_eq!(&raft.command_envelopes()[envelope_count..], applied);
    }
}

async fn run_starts(order: &[usize]) {
    let Group {
        mut cluster,
        fixture,
        unrelated,
        ..
    } = Group::new().await;
    let replicas = [&fixture.owner, &fixture.transport.replicas[0]];
    let voters = [2, 3];
    let raft = voters.map(|voter| cluster.node(voter));
    let leader = cluster.node(1);
    let initial = leader.partition_snapshot().unwrap();

    let first = replicas[0].placement(&initial, unrelated).unwrap();
    let second = (0..D2_PARTITION_COUNT.get())
        .filter(|&part| PartitionId::new(part) != unrelated)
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
    let envelope_count = leader.command_envelopes().len();
    assert_applied_starts(&cluster, &before, envelope_count, &[], None);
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
    let targets = tasks
        .each_ref()
        .map(|task| [(task.partition, task.target.clone())]);
    let requested = std::array::from_fn::<_, 2, _>(|index| PrimaryRebalanceWave {
        id,
        scope: replicas[index].repair_scope(),
        sync_backups: replicas[index].replication.sync_backups,
        tasks: vec![tasks[index].clone()],
        completed: 0,
        cancelled: false,
    });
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
    for index in 0..2 {
        if !order.contains(&index) {
            continue;
        }
        let read = next_packet(
            attempts[index].as_mut(),
            &mut incoming[index],
            voters[index],
            MessageType::MsgReadIndex,
        )
        .await;
        cluster.drain_until_idle([read]);
        let proposal = next_packet(
            attempts[index].as_mut(),
            &mut incoming[index],
            voters[index],
            MessageType::MsgPropose,
        )
        .await;
        let decoded = proposal.decode().unwrap();
        assert_eq!(decoded.entries.len(), 1);
        let envelope =
            RaftMetadataCommandEnvelope::decode(decoded.entries[0].data.as_ref()).unwrap();
        let wanted = &requested[index];
        assert_eq!(
            envelope.command,
            RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Start {
                id: wanted.id,
                scope: wanted.scope,
                sync_backups: wanted.sync_backups,
                tasks: wanted.tasks.clone(),
            })
        );
        assert_applied_starts(&cluster, &before, envelope_count, &[], None);
        held[index] = Some((proposal, envelope));
    }

    if let [Some((_, a)), Some((_, b))] = &held {
        assert_ne!(a.command_id, b.command_id);
    }
    let winner = order[0];
    let mut applied = Vec::new();
    for &index in order {
        let (packet, envelope) = held[index].take().unwrap();
        cluster.drain_until_idle([packet]);
        cluster.tick_node(1);
        applied.push(envelope);
        assert_applied_starts(
            &cluster,
            &before,
            envelope_count,
            &applied,
            Some(&requested[winner]),
        );
    }

    for &index in order {
        let reply = attempts[index]
            .as_mut()
            .await
            .expect("Start returned success");
        assert_eq!(reply, requested[winner]);
        if index != winner {
            // Current behavior, a false acknowledgement of a different Start.
            assert_ne!(reply, requested[index]);
        }
        assert!(incoming[index].try_recv().is_err());
        eprintln!(
            "PLAN015 Start delivery={order:?} caller={} submitted={:?} reply={:?} matches_request={}",
            voters[index],
            requested[index],
            reply,
            reply == requested[index],
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan015_each_manual_start_applies_when_alone() {
    run_starts(&[0]).await;
    run_starts(&[1]).await;
}

#[tokio::test(start_paused = true)]
async fn plan015_competing_manual_starts_acknowledge_first_when_a_arrives_first() {
    run_starts(&[0, 1]).await;
}

#[tokio::test(start_paused = true)]
async fn plan015_competing_manual_starts_acknowledge_first_when_b_arrives_first() {
    run_starts(&[1, 0]).await;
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
