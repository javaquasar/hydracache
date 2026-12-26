//! Repeated Starts and changes between submission and observation.

use super::*;

async fn start_read_only(
    cluster: &mut RuntimeRaftCluster,
    replica: &ValueReplica,
    targets: &[(PartitionId, PartitionMember)],
) -> CacheResult<PrimaryRebalanceWave> {
    let voter = cluster.node(3);
    let (sink, mut incoming) = record_requests();
    let mut op = Box::pin(replica.start_primary_wave(&voter, &sink, targets));
    let started = Instant::now();
    let read = next_packet(op.as_mut(), &mut incoming, 3, MessageType::MsgReadIndex).await;
    cluster.drain_until_idle([read]);
    let reply = tokio::select! {
        biased;
        reply = op.as_mut() => reply,
        packet = incoming.recv() => panic!("unexpected packet on repeat: {packet:?}"),
    };
    assert!(Instant::now() - started < WRITE_WAIT);
    assert!(incoming.try_recv().is_err());
    reply
}

fn assert_wave_state(
    cluster: &RuntimeRaftCluster,
    before: &RaftPartitionSnapshot,
    entries: u64,
    epoch: ClusterEpoch,
    wave: &PrimaryRebalanceWave,
) {
    for voter in 1..=3 {
        let view = cluster.node(voter).partition_snapshot().unwrap();
        assert_eq!(view.applied_index, before.applied_index + entries);
        assert_eq!(view.commit_index, view.applied_index);
        assert_eq!(view.epoch, epoch);
        assert_eq!(view.primary_rebalance.as_ref(), Some(wave));
        assert_eq!(view.value_prefixes, before.value_prefixes);
    }
}

#[tokio::test(start_paused = true)]
async fn plan016_retry_after_lost_start_reply_returns_original_wave() {
    let mut group = Group::new().await;
    let [wanted, _] = prepare_requested(&mut group);
    let Group {
        mut cluster,
        fixture,
        ..
    } = group;
    let voter = cluster.node(2);
    let before = voter.partition_snapshot().unwrap();
    let envelope_count = voter.command_envelopes().len();
    let targets = targets_of(&wanted);
    let (sink, mut incoming) = record_requests();
    let mut original = Box::pin(fixture.owner.start_primary_wave(&voter, &sink, &targets));
    let (packet, envelope) =
        capture_start(original.as_mut(), &mut incoming, &mut cluster, 2, &wanted).await;
    cluster.drain_until_idle([packet]);
    cluster.tick_node(1);
    let applied = [envelope];
    assert_applied_starts(
        &cluster,
        &before,
        envelope_count,
        1,
        &applied,
        Some(&wanted),
    );
    // Drop the request after Start applied and before its waiter observes it.
    drop(original);
    assert_eq!(
        start_read_only(&mut cluster, &fixture.transport.replicas[0], &targets)
            .await
            .unwrap(),
        wanted
    );
    assert_applied_starts(
        &cluster,
        &before,
        envelope_count,
        1,
        &applied,
        Some(&wanted),
    );
}

#[tokio::test(start_paused = true)]
async fn plan016_known_active_start_refuses_different_task_and_backup_count() {
    let mut group = Group::new().await;
    let [wanted, different] = prepare_requested(&mut group);
    let Group {
        mut cluster,
        fixture,
        ..
    } = group;
    let (sink, mut incoming) = record_requests();
    let voter = cluster.node(2);
    let before = voter.partition_snapshot().unwrap();
    let envelope_count = voter.command_envelopes().len();
    let targets = targets_of(&wanted);
    let mut original = Box::pin(fixture.owner.start_primary_wave(&voter, &sink, &targets));
    let (packet, envelope) =
        capture_start(original.as_mut(), &mut incoming, &mut cluster, 2, &wanted).await;
    cluster.drain_until_idle([packet]);
    cluster.tick_node(1);
    assert_eq!(original.await.unwrap(), wanted);

    let two_backups = replica(
        fixture.owner.local.clone(),
        ReplicationConfig {
            replication_factor: 3,
            sync_backups: 2,
            ..fixture.owner.replication
        },
        scope,
    );
    assert_eq!(two_backups.repair_scope(), wanted.scope);
    for (caller, targets) in [
        (fixture.owner.as_ref(), targets_of(&different)),
        (two_backups.as_ref(), targets),
    ] {
        assert_start_refused(
            start_read_only(&mut cluster, caller, &targets).await,
            "another primary wave is active",
        );
    }
    assert_applied_starts(
        &cluster,
        &before,
        envelope_count,
        1,
        &[envelope],
        Some(&wanted),
    );
}

fn apply_handoff(cluster: &mut RuntimeRaftCluster, wave: &PrimaryRebalanceWave) -> ClusterEpoch {
    let leader = cluster.node(1);
    let view = leader.partition_snapshot().unwrap();
    let task = wave.head().unwrap();
    let epoch = ClusterEpoch::new(view.epoch.value() + 1);
    let promotion = PartitionPromotion {
        partition: task.partition,
        old_epoch: view.epoch,
        new_epoch: epoch,
        old_owner: task.source.clone(),
        new_owner: task.target.clone(),
        backups: vec![task.source.clone()],
        required: Some(view.value_prefixes[&task.partition]),
        wave: Some(wave.id),
    };
    // Apply the control-plane result of a handoff without staging replica images.
    leader.propose_value_promotion(promotion.clone()).unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(1);
    for voter in 1..=3 {
        let view = cluster.node(voter).partition_snapshot().unwrap();
        assert_eq!(view.value_promotions[&task.partition], promotion);
    }
    epoch
}

#[tokio::test(start_paused = true)]
async fn plan016_original_and_repeated_start_observe_progress_and_completion() {
    let mut group = Group::new().await;
    let [mut wave, second] = prepare_requested(&mut group);
    wave.tasks.extend(second.tasks);
    let Group {
        mut cluster,
        fixture,
        ..
    } = group;
    let voter = cluster.node(2);
    let before = voter.partition_snapshot().unwrap();
    let targets = targets_of(&wave);
    let (sink, mut incoming) = record_requests();
    let mut original = Box::pin(fixture.owner.start_primary_wave(&voter, &sink, &targets));
    let (packet, _) = capture_start(original.as_mut(), &mut incoming, &mut cluster, 2, &wave).await;
    cluster.drain_until_idle([packet]);
    cluster.tick_node(1);
    assert_wave_state(&cluster, &before, 1, wave.id, &wave);

    let progressed_epoch = apply_handoff(&mut cluster, &wave);
    wave.completed = 1;
    assert_wave_state(&cluster, &before, 2, progressed_epoch, &wave);
    assert_eq!(original.await.unwrap(), wave);
    assert_eq!(
        start_read_only(&mut cluster, &fixture.owner, &targets)
            .await
            .unwrap(),
        wave
    );
    let reversed = [targets[1].clone(), targets[0].clone()];
    assert_start_refused(
        start_read_only(&mut cluster, &fixture.owner, &reversed).await,
        "another primary wave is active",
    );
    assert_wave_state(&cluster, &before, 2, progressed_epoch, &wave);

    let completed_epoch = apply_handoff(&mut cluster, &wave);
    wave.completed = 2;
    assert!(wave.head().is_none());
    assert_eq!(
        start_read_only(&mut cluster, &fixture.owner, &targets)
            .await
            .unwrap(),
        wave
    );
    assert_wave_state(&cluster, &before, 3, completed_epoch, &wave);
}

async fn cancel_start(observe_first: bool) {
    let mut group = Group::new().await;
    let [wave, _] = prepare_requested(&mut group);
    let Group {
        mut cluster,
        fixture,
        ..
    } = group;
    let caller = cluster.node(2);
    let canceller = cluster.node(3);
    let before = caller.partition_snapshot().unwrap();
    let targets = targets_of(&wave);
    let (sink, mut incoming) = record_requests();
    let mut original = Box::pin(fixture.owner.start_primary_wave(&caller, &sink, &targets));
    let (packet, _) = capture_start(original.as_mut(), &mut incoming, &mut cluster, 2, &wave).await;
    cluster.drain_until_idle([packet]);
    cluster.tick_node(1);
    assert_wave_state(&cluster, &before, 1, wave.id, &wave);
    if observe_first {
        assert_eq!(original.as_mut().await.unwrap(), wave);
    }

    let (cancel_sink, mut cancel_messages) = record_requests();
    let mut cancel = Box::pin(
        fixture
            .owner
            .cancel_primary_wave(&canceller, &cancel_sink, wave.id),
    );
    let read = next_packet(
        cancel.as_mut(),
        &mut cancel_messages,
        3,
        MessageType::MsgReadIndex,
    )
    .await;
    cluster.drain_until_idle([read]);
    let packet = next_packet(
        cancel.as_mut(),
        &mut cancel_messages,
        3,
        MessageType::MsgPropose,
    )
    .await;
    let decoded = packet.decode().unwrap();
    assert_eq!(decoded.entries.len(), 1);
    let envelope = RaftMetadataCommandEnvelope::decode(decoded.entries[0].data.as_ref()).unwrap();
    assert_eq!(
        envelope.command,
        RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Cancel {
            id: wave.id,
            at_epoch: wave.id,
        })
    );
    cluster.drain_until_idle([packet]);
    cluster.tick_node(1);
    let cancelled_epoch = ClusterEpoch::new(wave.id.value() + 1);
    let cancelled = PrimaryRebalanceWave {
        cancelled: true,
        ..wave.clone()
    };
    assert_eq!(cancel.await.unwrap(), cancelled);
    assert_wave_state(&cluster, &before, 2, cancelled_epoch, &cancelled);
    if !observe_first {
        assert_start_refused(original.await, "primary wave was cancelled");
    }

    let restarted = PrimaryRebalanceWave {
        id: ClusterEpoch::new(cancelled_epoch.value() + 1),
        ..wave
    };
    let mut retry = Box::pin(fixture.owner.start_primary_wave(&caller, &sink, &targets));
    let (packet, _) =
        capture_start(retry.as_mut(), &mut incoming, &mut cluster, 2, &restarted).await;
    cluster.drain_until_idle([packet]);
    cluster.tick_node(1);
    assert_eq!(retry.await.unwrap(), restarted);
    assert_wave_state(&cluster, &before, 3, restarted.id, &restarted);
}

#[tokio::test(start_paused = true)]
async fn plan016_start_refuses_cancelled_wave_before_observing_it() {
    cancel_start(false).await;
}

#[tokio::test(start_paused = true)]
async fn plan016_retry_after_observed_cancellation_starts_new_wave() {
    cancel_start(true).await;
}

#[tokio::test(start_paused = true)]
async fn plan016_automatic_drain_and_manual_start_acknowledge_only_own_wave() {
    for drain_first in [false, true] {
        let mut group = Group::new().await;
        let [drain_wave, manual_wave] = prepare_requested(&mut group);
        let Group {
            mut cluster,
            fixture,
            ..
        } = group;
        let leader = cluster.node(1);
        let before = leader.partition_snapshot().unwrap();
        let envelope_count = leader.command_envelopes().len();
        let target = &drain_wave.tasks[0].target;
        let destination = replica(target.clone(), fixture.owner.replication, scope);
        let drained = before
            .members
            .iter()
            .filter(|member| member.node_id != target.node)
            .map(|member| member.node_id.clone())
            .collect();
        let partitions = [drain_wave.tasks[0].partition];
        let health = RebalanceHealth::default();
        let drain_caller = cluster.node(2);
        let manual_caller = cluster.node(3);
        let ((drain_sink, mut drain_messages), (manual_sink, mut manual_messages)) =
            (record_requests(), record_requests());
        let mut drain = Box::pin(destination.plan_primary_drain(
            &drain_caller,
            &drain_sink,
            fixture.transport.as_ref(),
            RebalanceRequest {
                partitions: &partitions,
                drained: &drained,
                health: &health,
            },
        ));
        let manual_targets = targets_of(&manual_wave);
        let mut manual = Box::pin(fixture.owner.start_primary_wave(
            &manual_caller,
            &manual_sink,
            &manual_targets,
        ));
        let started = Instant::now();
        let drain_proposal = capture_start(
            drain.as_mut(),
            &mut drain_messages,
            &mut cluster,
            2,
            &drain_wave,
        )
        .await;
        let manual_proposal = capture_start(
            manual.as_mut(),
            &mut manual_messages,
            &mut cluster,
            3,
            &manual_wave,
        )
        .await;
        assert_applied_starts(&cluster, &before, envelope_count, 0, &[], None);

        let (ordered, winner) = if drain_first {
            ([drain_proposal, manual_proposal], &drain_wave)
        } else {
            ([manual_proposal, drain_proposal], &manual_wave)
        };
        let mut applied = Vec::new();
        for (packet, envelope) in ordered {
            cluster.drain_until_idle([packet]);
            cluster.tick_node(1);
            applied.push(envelope);
            assert_applied_starts(
                &cluster,
                &before,
                envelope_count,
                applied.len() as u64,
                &applied,
                Some(winner),
            );
        }
        let drain_result = drain.await;
        let manual_result = manual.await;
        if drain_first {
            assert_eq!(drain_result.unwrap(), Some(drain_wave));
            assert_start_refused(
                manual_result,
                "primary wave conflicts with the requested tasks",
            );
        } else {
            assert_eq!(manual_result.unwrap(), manual_wave);
            assert_start_refused(
                drain_result,
                "primary wave conflicts with the requested tasks",
            );
        }
        assert!(Instant::now() - started < WRITE_WAIT);
        assert!(drain_messages.try_recv().is_err());
        assert!(manual_messages.try_recv().is_err());
    }
}
