use std::time::Duration;

use hydracache::{
    ClusterEpoch, ClusterReplicationStrategy, PartitionId, PartitionReplicaIdentity,
    PartitionValuePrefix, PrimaryRebalanceCommand, PrimaryTransferTask, RendezvousClusterOwnership,
};
use hydracache_cluster_raft::{RaftPartitionSnapshot, RaftPutCheck, RaftReadIndexError};
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter, RuntimeRaftCluster};
use raft::eraftpb::MessageType;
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
            assert!(!watch.intact());
            assert!(watch.candidate().is_none());
            assert!(!joint.value_prefixes.contains_key(&P));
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
