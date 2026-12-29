use std::time::Duration;

use hydracache::{
    ClusterEpoch, ClusterReplicationStrategy, PartitionId, PartitionReplicaIdentity,
    PartitionValuePrefix, PrimaryRebalanceCommand, PrimaryTransferTask, RaftMetadataCommand,
    RendezvousClusterOwnership,
};
use hydracache_cluster_raft::{
    RaftMetadataCommandEnvelope, RaftPartitionSnapshot, RaftPutProposal,
};
use hydracache_cluster_testkit::RuntimeRaftCluster;
use raft::eraftpb::MessageType;
use tokio::time::timeout;

const P: PartitionId = PartitionId::new(0);
const Q: PartitionId = PartitionId::new(1);
const WAIT: Duration = Duration::from_secs(2);

#[derive(Clone, Copy, PartialEq, Eq)]
enum OldDelivery {
    BeforeEpoch,
    AfterEpoch,
    AfterReplacement,
    AfterRestart,
}

fn roles(view: &RaftPartitionSnapshot, p: PartitionId) -> [PartitionReplicaIdentity; 2] {
    let ranked = RendezvousClusterOwnership
        .replicas_for_key(&format!("partition-{}", p.value()), &view.members, 2)
        .unwrap();
    [ranked.primary, ranked.backups[0].clone()].map(|node| {
        let member = view
            .members
            .iter()
            .find(|member| member.node_id == node)
            .unwrap();
        PartitionReplicaIdentity {
            node,
            generation: member.generation,
        }
    })
}

#[tokio::test]
async fn plan027_expired_prefix_survives_late_real_msg_propose() {
    for delivery in [
        OldDelivery::AfterEpoch,
        OldDelivery::AfterReplacement,
        OldDelivery::AfterRestart,
    ] {
        check_real_proposal_delivery(delivery).await;
    }
}

#[tokio::test]
async fn plan027_tester_proposal_delivered_before_f_keeps_first_effect() {
    check_real_proposal_delivery(OldDelivery::BeforeEpoch).await;
}

async fn check_real_proposal_delivery(delivery: OldDelivery) {
    let mut cluster = RuntimeRaftCluster::with_voters([1, 2, 3, 4]);
    cluster.campaign(1);
    for member in ["a", "b", "c"] {
        cluster.join_member(1, member).await.unwrap();
    }
    cluster.tick_node(1);
    let leader = cluster.node(1);
    let follower = cluster.node(2);
    leader
        .propose_value_prefix(PartitionValuePrefix {
            partition: Q,
            epoch: leader.partition_snapshot().unwrap().epoch,
            version: 1,
            previous: [0; 32],
            digest: [1; 32],
        })
        .unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(1);
    let before = follower.partition_snapshot().unwrap();
    let [owner, _] = roles(&before, P);
    let mut watch = follower.watch_put(P, &owner, 1).unwrap().1.unwrap();
    let (read, messages) = follower.begin_read_index().unwrap();
    cluster.drain_until_idle(messages);
    let (_, fence) = timeout(WAIT, read.complete())
        .await
        .unwrap()
        .unwrap()
        .with_value_write_fence(|_, _| ())
        .unwrap();
    let old = PartitionValuePrefix {
        partition: P,
        epoch: before.epoch,
        version: 1,
        previous: [0; 32],
        digest: [1; 32],
    };
    let configuration = fence.configuration_index();
    assert!(matches!(
        fence.propose_observed_put(&mut watch, old, None, |_| true),
        RaftPutProposal::Submitted
    ));
    let held = follower.take_outbound_messages();
    assert_eq!(held.len(), 1);
    let envelope = held[0].decode().unwrap();
    assert_eq!((envelope.from, envelope.to), (2, 1));
    assert_eq!(envelope.get_msg_type(), MessageType::MsgPropose);
    let old_command = RaftMetadataCommandEnvelope::decode(&envelope.entries[0].data).unwrap();
    assert_eq!(
        old_command.command,
        RaftMetadataCommand::CommitValuePrefix(old)
    );

    cluster.propose_remove_voter(1, 4).unwrap();
    cluster.tick_node(1);
    let at_k = follower.partition_snapshot().unwrap();
    assert_eq!(at_k.epoch, before.epoch);
    assert_eq!(at_k.applied_index, before.applied_index + 1);
    assert!(watch.intact());
    assert!(watch.continuation(old, None, configuration).is_none());
    let (read, messages) = follower.begin_read_index().unwrap();
    cluster.drain_until_idle(messages);
    let (_, second_fence) = timeout(WAIT, read.complete())
        .await
        .unwrap()
        .unwrap()
        .with_value_write_fence(|_, _| ())
        .unwrap();
    assert!(matches!(
        second_fence.propose_observed_put(&mut watch, old, None, |_| panic!("already submitted")),
        RaftPutProposal::Fatal(_)
    ));
    assert!(follower.take_outbound_messages().is_empty());

    let mut previous_index = at_k.applied_index;
    if delivery == OldDelivery::BeforeEpoch {
        cluster.drain_until_idle(held.clone());
        cluster.tick_node(1);
        let applied = follower.partition_snapshot().unwrap();
        previous_index += 1;
        assert_eq!(applied.applied_index, previous_index);
        assert_eq!(applied.value_prefixes[&P], old);
    }

    let f = ClusterEpoch::new(before.epoch.value() + 1);
    let [source, target] = roles(&before, Q);
    leader
        .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
            id: f,
            scope: [1; 32],
            sync_backups: 1,
            tasks: vec![PrimaryTransferTask {
                partition: Q,
                source,
                target,
                recovery: false,
            }],
        })
        .unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(1);
    let at_f = follower.partition_snapshot().unwrap();
    assert_eq!(at_f.epoch, f);
    assert_eq!(at_f.applied_index, previous_index + 1);
    if delivery == OldDelivery::BeforeEpoch {
        assert_eq!(at_f.value_prefixes[&P], old);
        assert!(follower.command_applied(&old_command.command_id));
        assert!(watch.expired_proposal().is_none());
        assert!(watch.continuation(old, None, configuration).is_none());
        assert_eq!(watch.candidate().unwrap().effect_index(), previous_index);
        return;
    }
    assert_eq!(watch.expired_proposal(), Some((old, f, at_f.applied_index)));
    assert!(watch.candidate().is_none());
    #[cfg(feature = "od7-read-trace")]
    assert_eq!(
        serde_json::to_value(watch.observation().snapshot()).unwrap()["revocation"],
        serde_json::Value::Null
    );

    if delivery == OldDelivery::AfterEpoch {
        cluster.drain_until_idle(held.clone());
        cluster.tick_node(1);
    }
    let late = follower.partition_snapshot().unwrap();
    assert_eq!(
        late.applied_index,
        at_f.applied_index + u64::from(delivery == OldDelivery::AfterEpoch)
    );
    assert_eq!(late.applied_index, late.commit_index);
    assert_eq!(late.epoch, f);
    assert!(!late.value_prefixes.contains_key(&P));
    assert_eq!(
        follower.command_applied(&old_command.command_id),
        delivery == OldDelivery::AfterEpoch
    );
    assert!(watch.candidate().is_none());
    assert!(
        watch.intact(),
        "late no-op must retain the expired proposal"
    );

    let mut permit = watch.continuation(old, None, configuration).unwrap();
    let (read, messages) = watch.begin_continuation(&mut permit, false).unwrap();
    cluster.drain_until_idle(messages);
    let proof = timeout(WAIT, read.complete()).await.unwrap().unwrap();
    let replacement = PartitionValuePrefix {
        epoch: f,
        digest: [2; 32],
        ..old
    };
    let stale_configuration = permit.configuration_index();
    cluster.propose_remove_voter(1, 3).unwrap();
    cluster.tick_node(1);
    let mut voters = follower.voter_ids().unwrap();
    voters.sort_unstable();
    assert_eq!(voters, vec![1, 2]);
    let after_removal = follower.partition_snapshot().unwrap();
    assert_eq!(after_removal.epoch, f);
    assert_eq!(after_removal.applied_index, late.applied_index + 1);
    assert!(watch
        .continue_write(permit, proof, replacement, |_, _| {
            panic!("permit from the previous voter set reached the install callback")
        })
        .is_err());
    assert_eq!(watch.expired_proposal(), Some((old, f, at_f.applied_index)));
    let mut permit = watch.continuation(old, None, configuration).unwrap();
    let replacement_configuration = permit.configuration_index();
    assert!(replacement_configuration > stale_configuration);
    let (read, messages) = watch.begin_continuation(&mut permit, false).unwrap();
    cluster.drain_until_idle(messages);
    let proof = timeout(WAIT, read.complete()).await.unwrap().unwrap();
    let fence = watch
        .continue_write(permit, proof, replacement, |cut, index| {
            assert_eq!(cut.applied_index, after_removal.applied_index);
            assert_eq!(cut.applied_index, index.get());
            assert!(!cut.value_prefixes.contains_key(&P));
            true
        })
        .unwrap();
    assert!(watch.expired_proposal().is_none());
    assert!(watch.continuation(old, None, configuration).is_none());
    assert!(matches!(
        fence.propose_observed_put(&mut watch, replacement, None, |_| true),
        RaftPutProposal::Submitted
    ));
    let pending_replacement = follower.take_outbound_messages();
    assert_eq!(pending_replacement.len(), 1);
    let new_envelope = pending_replacement[0].decode().unwrap();
    let replacement_command =
        RaftMetadataCommandEnvelope::decode(&new_envelope.entries[0].data).unwrap();
    assert_ne!(replacement_command.command_id, old_command.command_id);
    assert!(watch
        .continuation(replacement, None, replacement_configuration)
        .is_none());

    leader
        .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel { id: f, at_epoch: f })
        .unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(1);
    let second_epoch = follower.partition_snapshot().unwrap();
    assert_eq!(second_epoch.epoch, ClusterEpoch::new(f.value() + 1));
    assert_eq!(
        watch.expired_proposal(),
        Some((replacement, second_epoch.epoch, second_epoch.applied_index))
    );
    let mut permit = watch
        .continuation(replacement, None, replacement_configuration)
        .unwrap();
    let (read, messages) = watch.begin_continuation(&mut permit, false).unwrap();
    cluster.drain_until_idle(messages);
    let proof = timeout(WAIT, read.complete()).await.unwrap().unwrap();
    let effective = PartitionValuePrefix {
        epoch: second_epoch.epoch,
        digest: [3; 32],
        ..old
    };
    let fence = watch
        .continue_write(permit, proof, effective, |_, _| true)
        .unwrap();
    assert!(matches!(
        fence.propose_observed_put(&mut watch, effective, None, |_| true),
        RaftPutProposal::Submitted
    ));
    let effective_messages = follower.take_outbound_messages();
    let applied_envelope = effective_messages[0].decode().unwrap();
    let applied_command =
        RaftMetadataCommandEnvelope::decode(&applied_envelope.entries[0].data).unwrap();
    assert_ne!(applied_command.command_id, old_command.command_id);
    assert_ne!(applied_command.command_id, replacement_command.command_id);
    cluster.drain_until_idle(effective_messages);
    cluster.tick_node(1);
    let first_effect = follower.partition_snapshot().unwrap();
    assert_eq!(first_effect.value_prefixes[&P], effective);
    assert_eq!(first_effect.applied_index, second_epoch.applied_index + 1);
    assert!(watch
        .continuation(effective, None, replacement_configuration)
        .is_none());

    assert_eq!(
        follower.command_applied(&old_command.command_id),
        delivery == OldDelivery::AfterEpoch
    );
    if delivery != OldDelivery::AfterRestart {
        cluster.drain_until_idle(held.clone());
        cluster.tick_node(1);
    }
    let end = follower.partition_snapshot().unwrap();
    assert_eq!(
        end.applied_index,
        first_effect.applied_index + u64::from(delivery != OldDelivery::AfterRestart)
    );
    assert_eq!(end.value_prefixes[&P], effective);
    assert!(watch.intact());

    assert_eq!(
        cluster.compact_applied_log_to_snapshot(2).unwrap(),
        end.applied_index
    );
    cluster.drain_until_idle(pending_replacement);
    cluster.tick_node(1);
    let with_tail = follower.partition_snapshot().unwrap();
    assert_eq!(with_tail.applied_index, end.applied_index + 1);
    assert_eq!(with_tail.value_prefixes[&P], effective);
    let f3 = ClusterEpoch::new(with_tail.epoch.value() + 1);
    let [source, target] = roles(&with_tail, Q);
    leader
        .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
            id: f3,
            scope: [1; 32],
            sync_backups: 1,
            tasks: vec![PrimaryTransferTask {
                partition: Q,
                source,
                target,
                recovery: false,
            }],
        })
        .unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(1);
    let with_tail = follower.partition_snapshot().unwrap();
    let candidate = watch
        .candidate()
        .expect("only the effective certificate can be confirmed");
    assert_eq!(candidate.effect_index(), first_effect.applied_index);
    assert_eq!(candidate.transitions(), 3);
    assert_eq!(candidate.last_transition_index(), with_tail.applied_index);
    for node in [1, 2] {
        cluster.restart_node(node).unwrap();
        let reopened = cluster.node(node);
        let recovered = reopened.partition_snapshot().unwrap();
        assert_eq!(recovered.applied_index, with_tail.applied_index);
        assert_eq!(recovered.applied_index, recovered.commit_index);
        assert_eq!(recovered.epoch, with_tail.epoch);
        assert_eq!(recovered.value_prefixes, with_tail.value_prefixes);
        assert_eq!(
            reopened.command_applied(&old_command.command_id),
            delivery != OldDelivery::AfterRestart
        );
        for id in [&replacement_command.command_id, &applied_command.command_id] {
            assert!(reopened.command_applied(id));
        }
    }
    cluster.campaign(1);
    cluster.tick_node(1);
    let reopened = cluster.node(2);
    let mut new_watch = reopened.watch_put(P, &owner, 1).unwrap().1.unwrap();
    assert!(new_watch.expired_proposal().is_none());
    assert!(new_watch
        .continuation(replacement, None, replacement_configuration)
        .is_none());
    let recovered = reopened.partition_snapshot().unwrap();
    cluster.drain_until_idle(held);
    cluster.tick_node(1);
    let replayed = reopened.partition_snapshot().unwrap();
    assert_eq!(replayed.applied_index, recovered.applied_index + 1);
    assert_eq!(replayed.value_prefixes[&P], effective);
    assert!(reopened.command_applied(&old_command.command_id));
    assert!(new_watch.intact());
}

#[cfg(feature = "sled-log-store")]
#[tokio::test]
async fn plan027_sled_restores_full_log_and_snapshot_tail_without_live_permission() {
    use std::time::{SystemTime, UNIX_EPOCH};

    use hydracache::{ClusterCandidate, ClusterControlPlane, ClusterGeneration};
    use hydracache_cluster_raft::{
        RaftMetadataRuntime, RaftMetadataRuntimeConfig, RaftWireMessage,
    };
    use raft::eraftpb::{Entry, Message};

    for compact in [false, true] {
        let unique = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let path = std::env::temp_dir().join(format!(
            "hydracache-plan027-{}-{unique}",
            std::process::id()
        ));
        let config = RaftMetadataRuntimeConfig::multi_voter("plan027-reopen", 1, [1]);
        let runtime = RaftMetadataRuntime::sled_with_config(config.clone(), &path).unwrap();
        runtime.campaign().unwrap();
        for node in ["a", "b", "c"] {
            runtime
                .join_member(ClusterCandidate::member(node).generation(ClusterGeneration::new(1)))
                .await
                .unwrap();
        }
        let before = runtime.partition_snapshot().unwrap();
        let prior = PartitionValuePrefix {
            partition: P,
            epoch: before.epoch,
            version: 1,
            previous: [0; 32],
            digest: [1; 32],
        };
        runtime.propose_value_prefix(prior).unwrap();
        runtime
            .propose_value_prefix(PartitionValuePrefix {
                partition: Q,
                ..prior
            })
            .unwrap();
        let old = PartitionValuePrefix {
            version: 2,
            previous: prior.digest,
            digest: [2; 32],
            ..prior
        };
        let f = ClusterEpoch::new(before.epoch.value() + 1);
        let [source, target] = roles(&before, Q);
        runtime
            .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
                id: f,
                scope: [1; 32],
                sync_backups: 1,
                tasks: vec![PrimaryTransferTask {
                    partition: Q,
                    source,
                    target,
                    recovery: false,
                }],
            })
            .unwrap();
        let at_f = runtime.partition_snapshot().unwrap();
        assert_eq!(at_f.epoch, f);
        assert_eq!(at_f.value_prefixes[&P], prior);
        if compact {
            assert_eq!(
                runtime.compact_applied_log_to_snapshot().unwrap(),
                at_f.applied_index
            );
        }
        let mut message = Message {
            from: 2,
            to: 1,
            entries: vec![Entry {
                data: RaftMetadataCommandEnvelope {
                    command_id: "old-proposal".to_owned(),
                    command: RaftMetadataCommand::CommitValuePrefix(old),
                }
                .encode(),
                ..Entry::default()
            }],
            ..Message::default()
        };
        message.set_msg_type(MessageType::MsgPropose);
        let wire = RaftWireMessage::encode(&message).unwrap();
        runtime.step(wire.clone()).unwrap();
        let next = PartitionValuePrefix {
            epoch: f,
            digest: [3; 32],
            ..old
        };
        message.entries[0].data = RaftMetadataCommandEnvelope {
            command_id: "effective-proposal".to_owned(),
            command: RaftMetadataCommand::CommitValuePrefix(next),
        }
        .encode();
        runtime
            .step(RaftWireMessage::encode(&message).unwrap())
            .unwrap();
        let live = runtime.partition_snapshot().unwrap();
        assert_eq!(live.applied_index, at_f.applied_index + 2);
        assert_eq!(live.value_prefixes[&P], next);
        assert!(runtime.command_applied("old-proposal"));
        assert!(runtime.command_applied("effective-proposal"));
        drop(runtime);

        let reopened = RaftMetadataRuntime::sled_with_config(config, &path).unwrap();
        let recovered = reopened.partition_snapshot().unwrap();
        assert_eq!(recovered, live);
        assert!(reopened.command_applied("old-proposal"));
        assert!(reopened.command_applied("effective-proposal"));
        reopened.campaign().unwrap();
        let [owner, _] = roles(&live, P);
        let mut watch = reopened.watch_put(P, &owner, 1).unwrap().1.unwrap();
        assert!(watch.expired_proposal().is_none());
        assert!(watch.continuation(old, Some(prior), 0).is_none());
        let before_replay = reopened.snapshot();
        reopened.step(wire).unwrap();
        assert_eq!(
            reopened.snapshot().applied_index,
            before_replay.applied_index + 1
        );
        assert_eq!(
            reopened.snapshot().commands_committed,
            before_replay.commands_committed
        );
        assert_eq!(
            reopened.partition_snapshot().unwrap().value_prefixes[&P],
            next
        );
        drop(watch);
        drop(reopened);
        std::fs::remove_dir_all(path).unwrap();
    }
}
