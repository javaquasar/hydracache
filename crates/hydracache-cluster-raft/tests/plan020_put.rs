use std::time::Duration;

use hydracache::{
    ClusterEpoch, ClusterReplicationStrategy, PartitionId, PartitionReplicaIdentity,
    PartitionValuePrefix, PrimaryRebalanceCommand, PrimaryTransferTask, RendezvousClusterOwnership,
};
use hydracache_cluster_raft::{
    RaftPartitionSnapshot, RaftPutCheck, RaftReadIndexError, RaftWireMessage,
};
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter, RuntimeRaftCluster};
use raft::eraftpb::{
    ConfChangeSingle, ConfChangeTransition, ConfChangeType, ConfChangeV2, Entry, EntryType,
    Message, MessageType,
};
use raft::protocompat::PbMessageExt;
use tokio::time::timeout;

const WAIT: Duration = Duration::from_secs(2);
const P: PartitionId = PartitionId::new(0);
const Q: PartitionId = PartitionId::new(1);
const R: PartitionId = PartitionId::new(2);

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

fn first(partition: PartitionId, epoch: ClusterEpoch) -> PartitionValuePrefix {
    PartitionValuePrefix {
        partition,
        epoch,
        version: 1,
        previous: [0; 32],
        digest: [1; 32],
    }
}

fn propose_joint_configuration(cluster: &mut RuntimeRaftCluster, change: ConfChangeV2) {
    let mut entry = Entry {
        data: change.write_to_bytes().unwrap(),
        ..Entry::default()
    };
    entry.set_entry_type(EntryType::EntryConfChangeV2);
    let mut proposal = Message {
        from: 2,
        to: 1,
        entries: vec![entry],
        ..Message::default()
    };
    proposal.set_msg_type(MessageType::MsgPropose);
    let outbound = cluster
        .node(1)
        .step(RaftWireMessage::encode(&proposal).unwrap())
        .unwrap();
    cluster.drain_until_idle(outbound);
    cluster.tick_node(1);
}

fn joint_remove(removed: &[u64]) -> ConfChangeV2 {
    let changes = removed
        .iter()
        .map(|&node_id| {
            let mut remove = ConfChangeSingle {
                node_id,
                ..ConfChangeSingle::default()
            };
            remove.set_change_type(ConfChangeType::RemoveNode);
            remove
        })
        .collect();
    let mut change = ConfChangeV2 {
        changes,
        ..ConfChangeV2::default()
    };
    change.set_transition(ConfChangeTransition::Explicit);
    change
}

#[tokio::test]
async fn plan027_joint_configuration_waits_for_stable_voters() {
    let mut cluster = RuntimeRaftCluster::with_voters([1, 2, 3, 4]);
    cluster.campaign(1);
    for member in ["a", "b", "c"] {
        cluster.join_member(1, member).await.unwrap();
    }
    cluster.tick_node(1);
    let leader = cluster.node(1);
    let before = leader.partition_snapshot().unwrap();
    let [local, _] = roles(&before, P);
    let mut watch = leader.watch_put(P, &local, 1).unwrap().1.unwrap();
    let (read, messages) = leader.begin_read_index().unwrap();
    cluster.drain_until_idle(messages);
    let (_, fence) = timeout(WAIT, read.complete())
        .await
        .unwrap()
        .unwrap()
        .with_value_write_fence(|_, _| ())
        .unwrap();
    let prefix = first(P, before.epoch);
    fence
        .propose_watched(&mut watch, prefix, None, |_| true)
        .unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(1);
    let effect = leader.partition_snapshot().unwrap().applied_index;
    propose_joint_configuration(&mut cluster, joint_remove(&[3, 4]));
    let joint = leader.partition_snapshot().unwrap();
    assert_eq!(joint.applied_index, effect + 1);
    assert_eq!(joint.value_prefixes[&P], prefix);

    // Incoming {1,2}, outgoing {1,2,3,4}. In each round only
    // one side has a majority until the other heartbeat ACKs arrive.
    for peers in [vec![2], vec![3, 4]] {
        let (request, messages) = leader.begin_read_index().unwrap();
        let (early, late): (Vec<_>, Vec<_>) = messages.into_iter().partition(|packet| {
            let message = packet.decode().unwrap();
            assert_eq!(message.get_msg_type(), MessageType::MsgHeartbeat);
            peers.contains(&message.to)
        });
        assert_eq!(early.len(), peers.len());
        cluster.drain_until_idle(early);
        let mut proof = std::pin::pin!(request.complete());
        tokio::select! {
            biased;
            _ = proof.as_mut() => panic!("a single side of joint consensus completed ReadIndex"),
            _ = std::future::ready(()) => {}
        }
        cluster.drain_until_idle(late);
        timeout(WAIT, proof)
            .await
            .unwrap()
            .unwrap()
            .with_snapshot(|_, index| assert_eq!(index.get(), joint.applied_index))
            .unwrap();
    }
    assert!(watch.intact(), "joint entry must retain the observation");
    assert!(
        watch.candidate().is_none(),
        "joint state cannot confirm the PUT"
    );

    propose_joint_configuration(
        &mut cluster,
        ConfChangeV2 {
            context: vec![1],
            ..ConfChangeV2::default()
        },
    );
    let mut candidate = watch.candidate().expect("explicit leave applied");
    assert_eq!(candidate.index(), joint.applied_index + 1);
    assert_eq!(candidate.effect_index(), effect);
    let (read, messages) = watch.begin_confirmation(&mut candidate, false).unwrap();
    cluster.drain_until_idle(messages);
    let proof = timeout(WAIT, read.complete()).await.unwrap().unwrap();
    assert_eq!(
        watch.confirm(candidate, proof, |view, index| {
            assert_eq!(view.applied_index, view.commit_index);
            assert_eq!(index.get(), joint.applied_index + 1);
            true
        }),
        RaftPutCheck::Confirmed
    );
}

#[tokio::test]
async fn plan027_removed_leader_revokes_owner_and_follower() {
    plan027_remove_and_revoke(1, false).await;
}

#[tokio::test]
async fn plan027_outgoing_only_leader_cannot_confirm() {
    plan027_remove_and_revoke(1, true).await;
}

#[tokio::test]
async fn plan027_removed_owner_cannot_confirm() {
    plan027_remove_and_revoke(2, false).await;
}

async fn plan027_remove_and_revoke(removed: u64, joint: bool) {
    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(1);
    for member in ["a", "b", "c"] {
        cluster.join_member(1, member).await.unwrap();
    }
    cluster.tick_node(1);
    let leader = cluster.node(1);
    let follower = cluster.node(2);
    let before = follower.partition_snapshot().unwrap();
    let [local, _] = roles(&before, P);
    let (_, mut leader_watch) = leader.watch_put(P, &local, 1).unwrap();
    let (_, mut follower_watch) = follower.watch_put(P, &local, 1).unwrap();
    let mut leader_watch = leader_watch.take().unwrap();
    let mut follower_watch = follower_watch.take().unwrap();
    let (read, messages) = follower.begin_read_index().unwrap();
    cluster.drain_until_idle(messages);
    let (_, fence) = timeout(WAIT, read.complete())
        .await
        .unwrap()
        .unwrap()
        .with_value_write_fence(|_, _| ())
        .unwrap();
    let prefix = first(P, before.epoch);
    fence
        .propose_watched(&mut follower_watch, prefix, None, |_| true)
        .unwrap();
    cluster.drain_until_idle(follower.take_outbound_messages());
    cluster.tick_node(1);
    let effect = follower.partition_snapshot().unwrap();
    assert_eq!(effect.value_prefixes[&P], prefix);

    if joint {
        propose_joint_configuration(&mut cluster, joint_remove(&[removed]));
    } else {
        cluster.propose_remove_voter(1, removed).unwrap();
    }
    cluster.tick_node(1);
    let after = follower.partition_snapshot().unwrap();
    assert_eq!((after.term, after.epoch), (effect.term, effect.epoch));
    assert_eq!(after.applied_index, effect.applied_index + 1);
    assert_eq!(after.value_prefixes[&P], prefix);
    assert_eq!(follower.leader_id(), Some(1));
    assert!(!follower.voter_ids().unwrap().contains(&removed));
    assert!(!follower_watch.intact());
    assert!(follower_watch.candidate().is_none());
    if removed == 1 {
        assert!(!leader_watch.intact());
        assert!(leader_watch.candidate().is_none());
    }
}

#[tokio::test]
async fn plan020_first_effect_and_joint_commit() {
    for (owner_voter, put_first) in [(1, true), (2, true), (1, false), (2, false)] {
        let mut cluster = RuntimeRaftCluster::three_node();
        cluster.campaign(1);
        for node in ["a", "b", "c"] {
            cluster.join_member(1, node).await.unwrap();
        }
        let leader = cluster.node(1);
        let owner = cluster.node(owner_voter);
        let epoch = leader.partition_snapshot().unwrap().epoch;
        leader.propose_value_prefix(first(Q, epoch)).unwrap();
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(1);

        let before = owner.partition_snapshot().unwrap();
        assert_eq!(before.applied_index, before.commit_index);
        let [local, _] = roles(&before, P);
        let (route, watch) = owner.watch_put(P, &local, 1).unwrap();
        assert_eq!(*route, before);
        let mut watch = watch.unwrap();
        let (read, messages) = owner.begin_read_index().unwrap();
        cluster.drain_until_idle(messages);
        let (_, fence) = timeout(WAIT, read.complete())
            .await
            .unwrap()
            .unwrap()
            .with_value_write_fence(|_, _| ())
            .unwrap();

        let filters = cluster.filters();
        filters.add_filter(
            RaftPacketFilter::new()
                .from(1)
                .to(3)
                .action(RaftFilterAction::Drop),
        );
        filters.add_filter(
            RaftPacketFilter::new()
                .from(2)
                .to(1)
                .message_type(MessageType::MsgAppendResponse)
                .action(RaftFilterAction::Hold),
        );
        let p = first(P, epoch);
        let f = ClusterEpoch::new(epoch.value() + 1);
        let [source, target] = roles(&before, Q);
        let start = || {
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
                .unwrap()
        };
        if put_first {
            fence
                .propose_watched(&mut watch, p, None, |_| true)
                .unwrap();
            cluster.drain_until_idle(owner.take_outbound_messages());
            start();
            cluster.drain_until_idle(leader.take_outbound_messages());
        } else {
            start();
            cluster.drain_until_idle(leader.take_outbound_messages());
            fence
                .propose_watched(&mut watch, p, None, |_| true)
                .unwrap();
            cluster.drain_until_idle(owner.take_outbound_messages());
        }
        assert!(watch.intact());
        assert!(watch.candidate().is_none());
        let last = before.applied_index + 2;
        assert_eq!(leader.snapshot().commit_index, before.commit_index);
        assert_eq!(owner.snapshot().applied_index, before.applied_index);
        let ack = filters
            .release_held()
            .into_iter()
            .find(|wire| {
                let message = wire.decode().unwrap();
                !message.reject && message.index == last
            })
            .expect("one acknowledgement covers both entries");
        filters.recover();
        cluster.drain_until_idle([ack]);
        cluster.tick_node(1);
        let joint = owner.partition_snapshot().unwrap();
        assert_eq!(
            (joint.commit_index, joint.applied_index, joint.epoch),
            (last, last, f)
        );
        assert_eq!(joint.term, before.term);
        if !put_first {
            assert!(watch.candidate().is_none());
            assert!(!joint.value_prefixes.contains_key(&P));
            assert_eq!(watch.expired_proposal(), Some((p, f, last - 1)));
            continue;
        }
        assert_eq!(joint.value_prefixes[&P], p);
        let mut candidate = watch.candidate().unwrap();
        assert_eq!(candidate.epoch(), f);
        assert_eq!(candidate.index(), last);
        assert_eq!(candidate.effect_index(), last - 1);
        assert_eq!(candidate.transitions(), 1);
        assert_eq!(candidate.last_transition_index(), last);

        let (pending, _) = watch.begin_confirmation(&mut candidate, false).unwrap();
        drop(pending);
        assert!(matches!(
            watch.begin_confirmation(&mut candidate, true),
            Err(RaftReadIndexError::Unavailable)
        ));
        let mut pending = Vec::new();
        if owner_voter == 1 {
            // Withhold the quorum messages so all ReadIndex requests stay pending.
            for _ in 0..256 {
                let (read, _) = leader.begin_read_index().unwrap();
                pending.push(read);
            }
            let mut busy = watch.candidate().unwrap();
            assert!(matches!(
                watch.begin_confirmation(&mut busy, false),
                Err(RaftReadIndexError::Busy)
            ));
            drop(pending.pop().unwrap());
            assert!(matches!(
                watch.begin_confirmation(&mut busy, false),
                Err(RaftReadIndexError::Unavailable)
            ));
        }
        let mut candidate = watch.candidate().unwrap();
        let (read, messages) = watch.begin_confirmation(&mut candidate, true).unwrap();
        drop(pending);
        cluster.drain_until_idle(messages);
        let proof = timeout(WAIT, read.complete()).await.unwrap().unwrap();
        leader
            .propose_value_prefix(PartitionValuePrefix {
                partition: Q,
                epoch: f,
                version: 2,
                previous: [1; 32],
                digest: [2; 32],
            })
            .unwrap();
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(1);
        assert_eq!(
            watch.confirm(candidate, proof, |view, index| {
                assert_eq!(index.get(), last);
                assert_eq!(view.applied_index, last + 1);
                assert_eq!(view.value_prefixes[&P], p);
                true
            }),
            RaftPutCheck::Confirmed
        );
        drop(watch);
        assert!(owner.watch_put(P, &local, 1).unwrap().1.is_some());
    }
}

#[tokio::test]
async fn plan020_overlapping_watches_keep_their_own_proofs() {
    for owner_voter in [1, 2] {
        let mut cluster = RuntimeRaftCluster::three_node();
        cluster.campaign(1);
        for node in ["a", "b", "c"] {
            cluster.join_member(1, node).await.unwrap();
        }
        let leader = cluster.node(1);
        let owner = cluster.node(owner_voter);
        let epoch = leader.partition_snapshot().unwrap().epoch;
        leader.propose_value_prefix(first(Q, epoch)).unwrap();
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(1);
        let before = owner.partition_snapshot().unwrap();
        let register = |p| {
            let [local, _] = roles(&before, p);
            owner.watch_put(p, &local, 1).unwrap().1.unwrap()
        };
        let mut watches = [register(P), register(R)];
        for (watch, p) in watches.iter_mut().zip([P, R]) {
            let (read, messages) = owner.begin_read_index().unwrap();
            cluster.drain_until_idle(messages);
            let (_, fence) = timeout(WAIT, read.complete())
                .await
                .unwrap()
                .unwrap()
                .with_value_write_fence(|_, _| ())
                .unwrap();
            fence
                .propose_watched(watch, first(p, epoch), None, |_| true)
                .unwrap();
            cluster.drain_until_idle(owner.take_outbound_messages());
            cluster.tick_node(1);
        }
        let [source, target] = roles(&before, Q);
        leader
            .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
                id: ClusterEpoch::new(epoch.value() + 1),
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

        let [mut p, mut r] = watches;
        let mut stale = p.candidate().unwrap();
        let (read, messages) = p.begin_confirmation(&mut stale, false).unwrap();
        cluster.drain_until_idle(messages);
        let stale_proof = timeout(WAIT, read.complete()).await.unwrap().unwrap();
        let mut p_candidate = p.candidate().unwrap();
        let mut r_candidate = r.candidate().unwrap();
        let (p_read, messages) = p.begin_confirmation(&mut p_candidate, false).unwrap();
        cluster.drain_until_idle(messages);
        let (r_read, messages) = r.begin_confirmation(&mut r_candidate, false).unwrap();
        cluster.drain_until_idle(messages);
        let p_proof = timeout(WAIT, p_read.complete()).await.unwrap().unwrap();
        let r_proof = timeout(WAIT, r_read.complete()).await.unwrap().unwrap();
        assert_eq!(p_candidate.index(), r_candidate.index());
        assert_eq!(p_candidate.index(), stale.index());
        for (watch, candidate, proof) in [
            (&mut p, p_candidate, r_proof),
            (&mut r, r_candidate, p_proof),
        ] {
            assert_eq!(
                watch.confirm(candidate, proof, |_, _| true),
                RaftPutCheck::Rejected
            );
        }
        let mut current = p.candidate().unwrap();
        let (read, messages) = p.begin_confirmation(&mut current, false).unwrap();
        cluster.drain_until_idle(messages);
        let proof = timeout(WAIT, read.complete()).await.unwrap().unwrap();
        assert_eq!(
            p.confirm(current, stale_proof, |_, _| true),
            RaftPutCheck::Rejected
        );
        drop(proof);

        drop(p);
        let mut current = r.candidate().unwrap();
        let (read, messages) = r.begin_confirmation(&mut current, false).unwrap();
        cluster.drain_until_idle(messages);
        let proof = timeout(WAIT, read.complete()).await.unwrap().unwrap();
        assert_eq!(
            r.confirm(current, proof, |view, _| view.value_prefixes[&R]
                == first(R, epoch)),
            RaftPutCheck::Confirmed
        );
    }
}
