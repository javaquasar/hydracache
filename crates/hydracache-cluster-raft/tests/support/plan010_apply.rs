use super::*;
use hydracache::{ClusterEpoch, PrimaryRebalanceCommand, PrimaryTransferTask};
use hydracache_cluster_raft::{RaftPutEffectApplyObservation, RaftPutStartApplyObservation};

#[tokio::test(start_paused = true)]
async fn plan010_same_apply_call_records_put_in_the_original_epoch() {
    check_apply_order(1, RaftRuntimeRole::Leader, true).await;
    check_apply_order(2, RaftRuntimeRole::Follower, true).await;
}

#[tokio::test(start_paused = true)]
async fn plan010_separate_apply_calls_allow_a_read_in_the_original_epoch() {
    check_apply_order(1, RaftRuntimeRole::Leader, false).await;
    check_apply_order(2, RaftRuntimeRole::Follower, false).await;
}

async fn check_apply_order(voter: u64, role: RaftRuntimeRole, same_call: bool) {
    let (mut cluster, first, assignment, _) = setup(voter).await;
    let owner = cluster.node(voter);
    let leader = cluster.node(1);
    let other = PartitionId::new((first.partition.value() + 1) % 271);
    leader
        .propose_value_prefix(PartitionValuePrefix {
            partition: other,
            ..first
        })
        .unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(1);

    let original = owner.snapshot();
    assert_eq!(original.role, role);
    assert_eq!(original.applied_index, original.commit_index);
    let put_index = original.applied_index + 1;
    let start_index = put_index + 1;
    let new_epoch = ClusterEpoch::new(first.epoch.value() + 1);
    let (source, target) = roles(&leader.partition_snapshot().unwrap(), other).unwrap();
    let start = PrimaryRebalanceCommand::Start {
        id: new_epoch,
        scope: [10; 32],
        sync_backups: 1,
        tasks: vec![PrimaryTransferTask {
            partition: other,
            source,
            target,
            recovery: false,
        }],
    };

    let prefix = next(first);
    let ((), fence) = proof(&mut cluster, &owner)
        .await
        .with_value_write_fence(|_, _| ())
        .unwrap();
    let probe = fence
        .propose_for_effect_probe(prefix, Some(first), false, |view| {
            roles(view, prefix.partition).as_ref() == Some(&assignment)
        })
        .unwrap();
    let old_epoch_observation = RaftPutEffectApplyObservation {
        term: original.term,
        epoch: first.epoch,
        index: put_index,
        batch_first_index: put_index,
        start: None,
    };
    assert_eq!(probe.effect_apply_observation(), None, "{role:?}");

    let filters = cluster.filters();
    if same_call {
        filters.add_filter(
            RaftPacketFilter::new()
                .to(1)
                .message_type(MessageType::MsgAppendResponse)
                .action(RaftFilterAction::Hold),
        );
    }
    cluster.drain_until_idle(owner.take_outbound_messages());
    if !same_call {
        cluster.tick_node(1);
        assert_eq!(
            probe.effect_apply_observation(),
            Some(old_epoch_observation)
        );
        proof(&mut cluster, &owner)
            .await
            .with_snapshot(|view, read_index| {
                assert_eq!(view.epoch, first.epoch);
                assert_eq!(read_index.get(), put_index);
                assert_eq!(view.value_prefixes[&prefix.partition], prefix);
            })
            .unwrap();
    }

    leader.propose_primary_rebalance(start).unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    if same_call {
        assert_eq!(leader.snapshot().last_log_index, start_index);
        assert_eq!(leader.snapshot().commit_index, original.commit_index);
        let view = owner.partition_snapshot().unwrap();
        assert_eq!(view.epoch, first.epoch);
        assert_eq!(view.applied_index, original.applied_index);
        assert_eq!(view.value_prefixes[&prefix.partition], first);
        assert_eq!(probe.effect_apply_observation(), None);

        // Give the leader a quorum for both entries at once. Follower 2 also
        // has both entries before it receives the leader's commit advance.
        let ack = filters
            .release_held()
            .into_iter()
            .find(|message| {
                let ack = message.decode().unwrap();
                ack.from == 2 && !ack.reject && ack.index == start_index
            })
            .expect("follower 2 acknowledged both entries while commit was held");
        filters.recover();
        cluster.drain_until_idle([ack]);
    }
    cluster.tick_node(1);

    assert_eq!(owner.snapshot().role, role);
    let view = owner.partition_snapshot().unwrap();
    assert_eq!(view.epoch, new_epoch);
    assert_eq!(view.applied_index, start_index);
    assert_eq!(view.commit_index, start_index);
    assert_eq!(view.value_prefixes[&prefix.partition], prefix);
    assert_eq!(
        view.primary_rebalance.as_ref().unwrap().tasks[0].partition,
        other
    );
    assert_eq!(
        probe.effect_apply_observation(),
        Some(RaftPutEffectApplyObservation {
            start: Some(RaftPutStartApplyObservation {
                epoch: new_epoch,
                index: start_index,
                batch_first_index: if same_call { put_index } else { start_index },
            }),
            ..old_epoch_observation
        }),
        "{role:?}, same apply call: {same_call}"
    );
    eprintln!("PLAN010 apply role={role:?} joint={same_call} observed={:?} final_commit={} final_applied={}",probe.effect_apply_observation().unwrap(),view.commit_index,view.applied_index);
    assert_eq!(
        probe.matching_effect(proof(&mut cluster, &owner).await, |view| {
            roles(view, prefix.partition).as_ref() == Some(&assignment)
        }),
        Some(put_index)
    );
}
