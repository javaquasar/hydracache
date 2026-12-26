use super::*;
use hydracache::{ClusterEpoch, PrimaryRebalanceCommand, PrimaryTransferTask};

fn submit(cluster: &mut RuntimeRaftCluster, prefix: PartitionValuePrefix) {
    let leader = cluster.node(1);
    leader.propose_value_prefix(prefix).unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(1);
}

fn other_partition(cluster: &mut RuntimeRaftCluster, first: PartitionValuePrefix) -> PartitionId {
    let partition = PartitionId::new((first.partition.value() + 1) % 271);
    submit(cluster, PartitionValuePrefix { partition, ..first });
    partition
}

fn start(cluster: &mut RuntimeRaftCluster, partition: PartitionId) -> ClusterEpoch {
    let leader = cluster.node(1);
    let view = leader.partition_snapshot().unwrap();
    let (source, target) = roles(&view, partition).unwrap();
    let id = ClusterEpoch::new(view.epoch.value() + 1);
    leader
        .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
            id,
            scope: [9; 32],
            sync_backups: 1,
            tasks: vec![PrimaryTransferTask {
                partition,
                source,
                target,
                recovery: false,
            }],
        })
        .unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(1);
    for voter in VOTERS {
        let view = cluster.node(voter).partition_snapshot().unwrap();
        assert_eq!(view.epoch, id);
        assert_eq!(view.primary_rebalance.as_ref().unwrap().id, id);
    }
    id
}

async fn observe<'a>(
    cluster: &mut RuntimeRaftCluster,
    owner: &'a RaftMetadataRuntime,
    first: PartitionValuePrefix,
    assignment: &Roles,
) -> Probe<'a> {
    let ((), fence) = proof(cluster, owner)
        .await
        .with_value_write_fence(|_, _| ())
        .unwrap();
    fence
        .propose_for_effect_probe(next(first), Some(first), false, |view| {
            roles(view, first.partition).as_ref() == Some(assignment)
        })
        .unwrap()
}

#[tokio::test(start_paused = true)]
async fn plan009_reports_first_materialized_effect_on_each_owner_role() {
    for voter in [1, 2] {
        let (mut cluster, first, assignment, _) = setup(voter).await;
        let other = other_partition(&mut cluster, first);
        let owner = cluster.node(voter);
        let prefix = next(first);
        let before = owner.snapshot().applied_index;
        let probe = observe(&mut cluster, &owner, first, &assignment).await;
        let messages = owner.take_outbound_messages();
        assert!(messages.iter().any(|message| message
            .decode()
            .unwrap()
            .entries
            .iter()
            .any(|entry| carries_prefix(entry, prefix))));
        assert_eq!(owner.snapshot().applied_index, before);
        assert_eq!(
            owner.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
            first
        );
        assert_eq!(
            cluster
                .node(1)
                .log_compaction_observation()
                .unwrap()
                .last_log_index,
            before + u64::from(voter == 1)
        );
        cluster.drain_until_idle(messages);
        cluster.tick_node(1);
        for id in VOTERS {
            let view = cluster.node(id).partition_snapshot().unwrap();
            assert_eq!(view.applied_index, before + 1);
            assert_eq!(view.value_prefixes[&prefix.partition], prefix);
        }
        start(&mut cluster, other);
        // The active observation remains meaningful after local log compaction.
        assert_eq!(owner.compact_applied_log_to_snapshot().unwrap(), before + 2);
        assert_eq!(
            probe.matching_effect(proof(&mut cluster, &owner).await, |view| {
                roles(view, prefix.partition).as_ref() == Some(&assignment)
            }),
            Some(before + 1)
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan009_earlier_identical_forwarding_proves_effect_without_attributing_the_call() {
    let (mut cluster, first, assignment, _) = setup(2).await;
    let other = other_partition(&mut cluster, first);
    let owner = cluster.node(2);
    let prefix = next(first);
    let (earlier, _) = propose(&mut cluster, &owner, first, prefix, &assignment).await;
    let before = owner.snapshot().applied_index;
    let probe = observe(&mut cluster, &owner, first, &assignment).await;
    let unsent = owner.take_outbound_messages();
    for batch in [&earlier, &unsent] {
        assert!(batch.iter().any(|message| message
            .decode()
            .unwrap()
            .entries
            .iter()
            .any(|entry| carries_prefix(entry, prefix))));
    }
    drop(unsent);
    cluster.drain_until_idle(earlier);
    cluster.tick_node(1);
    start(&mut cluster, other);
    assert_eq!(applied_count(&owner, prefix), 1);
    assert_eq!(
        probe.matching_effect(proof(&mut cluster, &owner).await, |view| {
            roles(view, prefix.partition).as_ref() == Some(&assignment)
        }),
        Some(before + 1)
    );

    let ((), fence) = proof(&mut cluster, &owner)
        .await
        .with_value_write_fence(|_, _| ())
        .unwrap();
    assert!(matches!(
        fence.propose_for_effect_probe(prefix, Some(first), false, |_| true),
        Err(hydracache_cluster_raft::RaftReadIndexError::Unavailable)
    ));
}

#[tokio::test(start_paused = true)]
async fn plan009_duplicate_log_entry_keeps_the_first_materializing_index() {
    let (mut cluster, first, assignment, _) = setup(2).await;
    let other = other_partition(&mut cluster, first);
    let owner = cluster.node(2);
    let leader = cluster.node(1);
    let prefix = next(first);
    let (earlier, _) = propose(&mut cluster, &owner, first, prefix, &assignment).await;
    let probe = observe(&mut cluster, &owner, first, &assignment).await;
    let later = owner.take_outbound_messages();
    let before = owner.snapshot().applied_index;
    let filters = cluster.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .to(1)
            .message_type(MessageType::MsgAppendResponse)
            .action(RaftFilterAction::Hold),
    );
    cluster.drain_until_idle(earlier);
    cluster.drain_until_idle(later);
    assert_eq!(leader.snapshot().commit_index, before);
    assert_eq!(
        leader.log_compaction_observation().unwrap().last_log_index,
        before + 2
    );
    let acknowledgements = filters.release_held();
    filters.recover();
    cluster.drain_until_idle(acknowledgements);
    cluster.tick_node(1);
    assert_eq!(owner.snapshot().applied_index, before + 2);
    assert_eq!(applied_count(&owner, prefix), 1);
    start(&mut cluster, other);
    assert_eq!(
        probe.matching_effect(proof(&mut cluster, &owner).await, |view| {
            roles(view, prefix.partition).as_ref() == Some(&assignment)
        }),
        Some(before + 1)
    );
}

#[tokio::test(start_paused = true)]
async fn plan009_rejects_logged_commands_without_the_exact_first_change() {
    for stale in [false, true] {
        let (mut cluster, first, assignment, _) = setup(2).await;
        let other = other_partition(&mut cluster, first);
        let owner = cluster.node(2);
        let prefix = next(first);
        let probe = observe(&mut cluster, &owner, first, &assignment).await;
        let delayed = owner.take_outbound_messages();
        let expected = if stale {
            start(&mut cluster, other);
            first
        } else {
            let conflict = PartitionValuePrefix {
                digest: [3; 32],
                ..prefix
            };
            submit(&mut cluster, conflict);
            conflict
        };
        cluster.drain_until_idle(delayed);
        cluster.tick_node(1);
        assert_eq!(applied_count(&owner, prefix), 1);
        assert_eq!(
            owner.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
            expected
        );
        if !stale {
            start(&mut cluster, other);
        }
        assert_eq!(
            probe.matching_effect(proof(&mut cluster, &owner).await, |_| panic!(
                "no exact effect"
            )),
            None
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan009_requires_one_disjoint_start_and_current_authority_and_prefix() {
    for case in [
        "no-start",
        "leave",
        "overlap",
        "extra",
        "leadership",
        "newer",
        "validator",
    ] {
        let (mut cluster, first, assignment, spare) = setup(2).await;
        let other = other_partition(&mut cluster, first);
        let owner = cluster.node(2);
        let prefix = next(first);
        let probe = observe(&mut cluster, &owner, first, &assignment).await;
        cluster.drain_until_idle(owner.take_outbound_messages());
        cluster.tick_node(1);
        assert_eq!(
            owner.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
            prefix
        );
        match case {
            "no-start" => {}
            "leave" => leave(&mut cluster, 1, &spare).await,
            "overlap" => {
                start(&mut cluster, first.partition);
            }
            _ => {
                let epoch = start(&mut cluster, other);
                match case {
                    "extra" => leave(&mut cluster, 1, &spare).await,
                    "leadership" => {
                        cluster.request_leadership_transfer(1, 2).unwrap();
                        cluster.tick_node(2);
                        assert_eq!(owner.leader_id(), Some(2));
                    }
                    "newer" => submit(
                        &mut cluster,
                        PartitionValuePrefix {
                            epoch,
                            digest: [4; 32],
                            ..next(prefix)
                        },
                    ),
                    "validator" => {}
                    _ => unreachable!(),
                }
            }
        }
        cluster.tick_node(owner.leader_id().unwrap());
        let mut validated = false;
        assert_eq!(
            probe.matching_effect(proof(&mut cluster, &owner).await, |_| {
                validated = true;
                false
            }),
            None,
            "{case}"
        );
        assert_eq!(validated, case == "validator", "{case}");
    }
}

#[tokio::test(start_paused = true)]
async fn plan009_rejects_reuse_and_already_applied_id_and_releases_observation() {
    let (mut cluster, first, assignment, _) = setup(2).await;
    let owner = cluster.node(2);
    let prefix = next(first);
    for (candidate, reused) in [
        (prefix, true),
        (
            PartitionValuePrefix {
                digest: first.digest,
                ..prefix
            },
            false,
        ),
    ] {
        let ((), fence) = proof(&mut cluster, &owner)
            .await
            .with_value_write_fence(|_, _| ())
            .unwrap();
        assert!(fence
            .propose_for_effect_probe(candidate, Some(first), reused, |_| true)
            .is_err());
        assert!(owner.take_outbound_messages().is_empty());
    }
    for _ in 0..2 {
        let ((), fence) = proof(&mut cluster, &owner)
            .await
            .with_value_write_fence(|_, _| ())
            .unwrap();
        assert!(fence
            .propose_for_effect_probe(prefix, Some(first), false, |_| false)
            .is_err());
        assert!(owner.take_outbound_messages().is_empty());
        drop(observe(&mut cluster, &owner, first, &assignment).await);
        assert!(!owner.take_outbound_messages().is_empty());
    }
}
