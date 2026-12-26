//! Cut the same Start before proof consumption, in flight, or after apply.
use super::*;
use crate::imap_value_plane::primary::PrimaryWaveRequest;

async fn packet<F: Future>(
    op: Pin<&mut F>,
    rx: &mut UnboundedReceiver<RaftWireMessage>,
    kind: MessageType,
) -> RaftWireMessage {
    let msg = tokio::select! {
        biased;
        _ = op => panic!("Start completed before {kind:?}"),
        packet = rx.recv() => packet.unwrap(),
    };
    assert_eq!((msg.from, msg.to), (2, 1));
    assert_eq!(msg.decode().unwrap().get_msg_type(), kind);
    msg
}

async fn rejoin_at_next_generation(cluster: &mut RuntimeRaftCluster, who: &PartitionMember) {
    let leader = cluster.node(1);
    let next = ClusterGeneration::new(who.generation.value() + 1);
    let join = leader.join_member(ClusterCandidate::member(who.node.clone()).generation(next));
    tokio::pin!(join);
    tokio::select! {
        result=&mut join=>assert_eq!(result.unwrap().generation,next),
        _=tokio::task::yield_now()=>{
            cluster.drain_until_idle(leader.take_outbound_messages());
            assert_eq!(join.await.unwrap().generation,next);
        }
    }
    cluster.tick_node(1);
    for id in 1..=3 {
        let cut = cluster.node(id).partition_snapshot().unwrap();
        assert!(!admitted(&cut, who));
        assert!(cut
            .members
            .iter()
            .any(|m| m.node_id == who.node && m.generation == next));
    }
}

#[tokio::test(start_paused = true)]
async fn plan016_completed_read_index_is_rechecked_before_start_submission() {
    for change in ["term", "configuration", "generation"] {
        let Group {
            mut cluster,
            fixture,
            unrelated,
            ..
        } = Group::new().await;
        let voter = cluster.node(2);
        let before = voter.partition_snapshot().unwrap();
        let placement = fixture.owner.placement(&before, unrelated).unwrap();
        let target = placement.backups[0].clone();
        let targets = [(unrelated, target.clone())];
        let (sink, mut rx) = record_requests();
        let mut op = Box::pin(fixture.owner.start_primary_wave(&voter, &sink, &targets));
        let read = packet(op.as_mut(), &mut rx, MessageType::MsgReadIndex).await;
        cluster.drain_until_idle([read]);
        match change {
            "term" => {
                cluster.request_leadership_transfer(1, 3).unwrap();
                cluster.tick_node(3);
                assert_eq!(voter.leader_id(), Some(3));
                assert!(voter.snapshot().term > before.term);
            }
            "configuration" => {
                let messages = cluster.node(1).propose_remove_voter(3).unwrap();
                cluster.drain_until_idle(messages);
                cluster.tick_node(1);
                assert!(!voter.voter_ids().unwrap().contains(&3));
                assert_eq!(voter.snapshot().term, before.term);
                assert_eq!(voter.partition_snapshot().unwrap().epoch, before.epoch);
            }
            _ => rejoin_at_next_generation(&mut cluster, &target).await,
        }
        let last = voter.snapshot().last_log_index;
        let refusal = op.await.unwrap_err();
        assert!(
            refusal
                .to_string()
                .contains("primary wave proof was fenced"),
            "{refusal}"
        );
        assert!(rx.try_recv().is_err());
        assert_eq!(voter.snapshot().last_log_index, last);
        assert!(voter
            .partition_snapshot()
            .unwrap()
            .primary_rebalance
            .is_none());
        eprintln!("PLAN016 before_submit change={change} submitted=0");
    }
}

#[tokio::test(start_paused = true)]
async fn plan016_pending_generation_must_match_at_reply_and_repeat() {
    for target_changed in [false, true] {
        for applied in [false, true] {
            let Group {
                mut cluster,
                fixture,
                unrelated,
                ..
            } = Group::new().await;
            let voter = cluster.node(2);
            let before = voter.partition_snapshot().unwrap();
            let placement = fixture.owner.placement(&before, unrelated).unwrap();
            let targets = [(unrelated, placement.backups[0].clone())];
            let changed = if target_changed {
                &targets[0].1
            } else {
                &placement.primary
            };
            let (sink, mut rx) = record_requests();
            let mut op = Box::pin(fixture.owner.start_primary_wave(&voter, &sink, &targets));
            let read = packet(op.as_mut(), &mut rx, MessageType::MsgReadIndex).await;
            cluster.drain_until_idle([read]);
            let mut held = Some(packet(op.as_mut(), &mut rx, MessageType::MsgPropose).await);
            if applied {
                cluster.drain_until_idle(held.take());
                cluster.tick_node(1);
                assert_eq!(
                    voter
                        .partition_snapshot()
                        .unwrap()
                        .primary_rebalance
                        .unwrap()
                        .id
                        .value(),
                    before.epoch.value() + 1
                );
            }
            rejoin_at_next_generation(&mut cluster, changed).await;
            if let Some(msg) = held {
                cluster.drain_until_idle([msg]);
                cluster.tick_node(1);
            }
            let start = Instant::now();
            let reply = op.await.unwrap_err();
            assert!(
                start.elapsed() < Duration::from_millis(50),
                "waited for timeout: {reply}"
            );
            let cut = voter.partition_snapshot().unwrap();
            assert_eq!(cut.applied_index, before.applied_index + 2);
            assert_eq!(cut.value_prefixes, before.value_prefixes);
            assert_eq!(cut.primary_rebalance.is_some(), applied);
            for id in 1..=3 {
                let view = cluster.node(id).partition_snapshot().unwrap();
                assert_eq!(view.primary_rebalance, cut.primary_rebalance);
                assert_eq!(view.commit_index, cut.applied_index);
                assert_eq!(view.applied_index, cut.applied_index);
            }
            if applied {
                let mut retry = Box::pin(fixture.owner.start_primary_wave(&voter, &sink, &targets));
                let read = packet(retry.as_mut(), &mut rx, MessageType::MsgReadIndex).await;
                cluster.drain_until_idle([read]);
                assert!(retry.await.is_err());
                assert_eq!(voter.snapshot().last_log_index, cut.applied_index);
            }
            assert!(rx.try_recv().is_err());
            eprintln!("PLAN016 generation target={target_changed} applied={applied} refusal={reply} wait_us={}",start.elapsed().as_micros());
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan016_recovery_is_a_distinct_intent_and_epoch_bound() {
    for recovery in [true, false] {
        let Group {
            mut cluster,
            fixture,
            unrelated,
            ..
        } = Group::new().await;
        let voter = cluster.node(2);
        let before = voter.partition_snapshot().unwrap();
        let placement = fixture.owner.placement(&before, unrelated).unwrap();
        let targets = [(unrelated, placement.backups[0].clone())];
        let (sink, mut rx) = record_requests();
        let send = |mode, epoch| {
            fixture.owner.submit_primary_wave(
                &voter,
                &sink,
                PrimaryWaveRequest {
                    targets: &targets,
                    epoch: Some(epoch),
                    recovery: mode,
                    origin: if mode {
                        "recovery_start"
                    } else {
                        "drain_start"
                    },
                },
            )
        };
        let mut first = Box::pin(send(recovery, before.epoch));
        let read = packet(first.as_mut(), &mut rx, MessageType::MsgReadIndex).await;
        cluster.drain_until_idle([read]);
        let proposal = packet(first.as_mut(), &mut rx, MessageType::MsgPropose).await;
        cluster.drain_until_idle([proposal]);
        cluster.tick_node(1);
        let wave = first.await.unwrap();
        assert_eq!(wave.tasks[0].recovery, recovery);
        assert_eq!(wave.tasks[0].source, placement.primary);
        assert_eq!(wave.tasks[0].target, targets[0].1);
        for (mode, epoch, ok) in [
            (recovery, before.epoch, false),
            (!recovery, wave.id, false),
            (recovery, wave.id, true),
        ] {
            let mut retry = Box::pin(send(mode, epoch));
            let read = packet(retry.as_mut(), &mut rx, MessageType::MsgReadIndex).await;
            cluster.drain_until_idle([read]);
            let reply = retry.await;
            if ok {
                assert_eq!(reply.unwrap(), wave)
            } else {
                assert!(reply.is_err())
            }
            assert!(rx.try_recv().is_err());
            assert_eq!(voter.snapshot().last_log_index, before.applied_index + 1);
        }
        eprintln!("PLAN016 recovery={recovery} stale=false opposite=false same=true");
    }
}

#[tokio::test(start_paused = true)]
async fn plan016_leadership_change_after_apply_preserves_the_exact_result() {
    let Group {
        mut cluster,
        fixture,
        unrelated,
        ..
    } = Group::new().await;
    let voter = cluster.node(2);
    let initial = voter.partition_snapshot().unwrap();
    let roles = fixture.owner.placement(&initial, unrelated).unwrap();
    let targets = [(unrelated, roles.backups[0].clone())];
    let (sink, mut rx) = record_requests();
    let mut op = Box::pin(fixture.owner.start_primary_wave(&voter, &sink, &targets));
    let read = packet(op.as_mut(), &mut rx, MessageType::MsgReadIndex).await;
    cluster.drain_until_idle([read]);
    let msg = packet(op.as_mut(), &mut rx, MessageType::MsgPropose).await;
    cluster.drain_until_idle([msg]);
    cluster.tick_node(1);
    let wave = voter
        .partition_snapshot()
        .unwrap()
        .primary_rebalance
        .unwrap();
    assert_eq!(wave.id.value(), initial.epoch.value() + 1);
    assert_eq!(
        wave.tasks,
        vec![PrimaryTransferTask {
            partition: unrelated,
            source: roles.primary,
            target: targets[0].1.clone(),
            recovery: false
        }]
    );
    cluster.request_leadership_transfer(1, 3).unwrap();
    cluster.tick_node(3);
    assert_eq!(voter.leader_id(), Some(3));
    let cut = voter.partition_snapshot().unwrap();
    assert!(cut.term > initial.term);
    assert_eq!(cut.epoch, wave.id);
    assert_eq!(op.await.unwrap(), wave);
    assert!(rx.try_recv().is_err());
    for id in 1..=3 {
        let view = cluster.node(id).partition_snapshot().unwrap();
        assert_eq!(view.primary_rebalance.as_ref(), Some(&wave));
        assert_eq!(view.value_prefixes, initial.value_prefixes);
        assert_eq!(view.applied_index, cut.applied_index);
    }
    eprintln!(
        "PLAN016 after_apply term={}->{} wave={} returned_exact=true",
        initial.term,
        cut.term,
        wave.id.value()
    );
}
