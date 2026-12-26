use std::future::{ready, Future};
use std::pin::pin;
use std::time::Duration;

use hydracache::{
    ClusterCandidate, ClusterControlPlane, ClusterGeneration, ClusterMembershipEvent,
    ClusterNodeId, ClusterReplicationStrategy, PartitionId, PartitionReplicaIdentity,
    PartitionValuePrefix, RaftMetadataCommand, RendezvousClusterOwnership,
};
use hydracache_cluster_raft::{
    InMemoryRaftLogStore, RaftMetadataRuntime, RaftPartitionSnapshot, RaftReadIndexProof,
    RaftRuntimeRole, RaftWireMessage,
};
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter, RuntimeRaftCluster};
use raft::eraftpb::{Entry, MessageType};

const WAIT: Duration = Duration::from_secs(2);
const VOTERS: [u64; 3] = [1, 2, 3];
#[cfg(feature = "od7-read-trace")]
#[path = "support/plan007_leader.rs"]
mod plan007;
#[cfg(feature = "od7-read-trace")]
#[path = "support/plan009_effect.rs"]
mod plan009;
#[cfg(feature = "od7-read-trace")]
#[path = "support/plan010_apply.rs"]
mod plan010;
type Roles = (PartitionReplicaIdentity, PartitionReplicaIdentity);

#[cfg(feature = "od7-read-trace")]
type Probe<'a> = hydracache_cluster_raft::RaftPutReplyProbe<'a, InMemoryRaftLogStore>;
#[cfg(not(feature = "od7-read-trace"))]
type Probe<'a> = std::marker::PhantomData<&'a RaftMetadataRuntime>;

fn roles(view: &RaftPartitionSnapshot, partition: PartitionId) -> Option<Roles> {
    if let Some((owner, backups)) = view.value_assignment(partition) {
        let [backup] = backups.as_slice() else {
            return None;
        };
        let admitted = |role: &PartitionReplicaIdentity| {
            view.members
                .iter()
                .any(|member| member.node_id == role.node && member.generation == role.generation)
        };
        return (admitted(&owner) && admitted(backup)).then(|| (owner, backup.clone()));
    }
    let ranked = RendezvousClusterOwnership.replicas_for_key(
        &format!("partition-{}", partition.value()),
        &view.members,
        2,
    )?;
    let identify = |node| {
        view.members
            .iter()
            .find(|member| member.node_id == node)
            .map(|member| PartitionReplicaIdentity {
                node,
                generation: member.generation,
            })
    };
    Some((
        identify(ranked.primary)?,
        identify(ranked.backups.first()?.clone())?,
    ))
}

async fn setup(
    owner_voter: u64,
) -> (
    RuntimeRaftCluster,
    PartitionValuePrefix,
    Roles,
    ClusterNodeId,
) {
    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(1);
    for member in ["member-1", "member-2", "member-3"] {
        cluster.join_member(1, member).await.unwrap();
    }
    let leader = cluster.node(1);
    let view = leader.partition_snapshot().unwrap();
    let owner = ClusterNodeId::from(format!("member-{owner_voter}"));
    let (partition, assignment) = (0..271)
        .map(PartitionId::new)
        .find_map(|partition| {
            let assignment = roles(&view, partition)?;
            (assignment.0.node == owner).then_some((partition, assignment))
        })
        .unwrap();
    let spare = view
        .members
        .iter()
        .find(|member| member.node_id != assignment.0.node && member.node_id != assignment.1.node)
        .unwrap()
        .node_id
        .clone();
    let first = PartitionValuePrefix {
        partition,
        epoch: view.epoch,
        version: 1,
        previous: [0; 32],
        digest: [1; 32],
    };
    leader.propose_value_prefix(first).unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(1);
    for id in VOTERS {
        let replica = cluster.node(id);
        assert_eq!(replica.voter_ids().unwrap(), VOTERS);
        let view = replica.partition_snapshot().unwrap();
        assert_eq!(view.applied_index, view.commit_index);
        assert_eq!(view.commit_index, leader.snapshot().commit_index);
        assert_eq!(view.value_prefixes[&partition], first);
    }
    (cluster, first, assignment, spare)
}

fn next(first: PartitionValuePrefix) -> PartitionValuePrefix {
    PartitionValuePrefix {
        version: first.version + 1,
        previous: first.digest,
        digest: [2; 32],
        ..first
    }
}

async fn proof<'a>(
    cluster: &mut RuntimeRaftCluster,
    requester: &'a RaftMetadataRuntime,
) -> RaftReadIndexProof<'a, InMemoryRaftLogStore> {
    let (pending, messages) = requester.begin_read_index().unwrap();
    cluster.drain_until_idle(messages);
    tokio::time::timeout(WAIT, pending.complete())
        .await
        .unwrap()
        .unwrap()
}

// The server fixture supplies the durable value witnesses. This fixture
// drives the proposal fence, network, Raft log and apply.
async fn propose<'a>(
    cluster: &mut RuntimeRaftCluster,
    owner: &'a RaftMetadataRuntime,
    prior: PartitionValuePrefix,
    prefix: PartitionValuePrefix,
    assignment: &Roles,
) -> (Vec<RaftWireMessage>, Probe<'a>) {
    let ready = |view: &RaftPartitionSnapshot| {
        view.applied_index == view.commit_index
            && roles(view, prefix.partition).as_ref() == Some(assignment)
    };
    let ((), fence) = proof(cluster, owner)
        .await
        .with_value_write_fence(|view, _| assert!(ready(&view)))
        .unwrap();
    #[cfg(feature = "od7-read-trace")]
    let probe = fence
        .propose_for_put_probe(prefix, Some(prior), ready)
        .unwrap();
    #[cfg(not(feature = "od7-read-trace"))]
    let probe = {
        fence.propose(prefix, Some(prior), ready).unwrap();
        std::marker::PhantomData
    };
    (owner.take_outbound_messages(), probe)
}

fn carries_prefix(entry: &Entry, prefix: PartitionValuePrefix) -> bool {
    std::str::from_utf8(entry.data.as_ref())
        .ok()
        .and_then(|entry| entry.split_once("|w10c-prefix|"))
        .and_then(|(_, data)| serde_json::from_str::<PartitionValuePrefix>(data).ok())
        == Some(prefix)
}

async fn replicate<T>(
    cluster: &mut RuntimeRaftCluster,
    leader: &RaftMetadataRuntime,
    command: impl Future<Output = T>,
) -> T {
    let mut command = pin!(command);
    tokio::select! {
        biased;
        _ = command.as_mut() => panic!("membership completed before the proposal reached a quorum"),
        _ = ready(()) => {},
    }
    cluster.drain_until_idle(leader.take_outbound_messages());
    tokio::time::timeout(WAIT, command).await.unwrap()
}

async fn leave(cluster: &mut RuntimeRaftCluster, leader_id: u64, member: &ClusterNodeId) {
    let leader = cluster.node(leader_id);
    let before = leader.partition_snapshot().unwrap();
    let generation = before
        .members
        .iter()
        .find(|candidate| candidate.node_id == *member)
        .unwrap()
        .generation;
    let event = replicate(cluster, &leader, leader.leave(member, generation))
        .await
        .unwrap()
        .unwrap();
    let after = leader.partition_snapshot().unwrap();
    assert_eq!(after.epoch.value(), before.epoch.value() + 1);
    assert_eq!(after.applied_index, before.applied_index + 1);
    assert!(
        matches!(event, ClusterMembershipEvent::NodeLeft { node_id, epoch, .. }
        if node_id == *member && epoch == after.epoch)
    );
}

fn applied_count(node: &RaftMetadataRuntime, prefix: PartitionValuePrefix) -> usize {
    node.export_snapshot()
        .commands
        .iter()
        .filter(|command| command.command == RaftMetadataCommand::CommitValuePrefix(prefix))
        .count()
}

#[tokio::test(start_paused = true)]
async fn exact_prefix_applies_after_quorum_and_survives_an_unrelated_departure() {
    let (mut cluster, first, assignment, spare) = setup(2).await;
    let prefix = next(first);
    let leader = cluster.node(1);
    let owner = cluster.node(2);
    let before = owner.partition_snapshot().unwrap();
    let appended = before.applied_index + 1;
    let (messages, _probe) = propose(&mut cluster, &owner, first, prefix, &assignment).await;
    assert_eq!(
        leader.log_compaction_observation().unwrap().last_log_index,
        before.applied_index
    );
    assert_eq!(leader.snapshot().commit_index, before.commit_index);
    assert_eq!(leader.snapshot().applied_index, before.applied_index);
    assert_eq!(applied_count(&leader, prefix), 0);

    let filters = cluster.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .from(1)
            .to(3)
            .message_type(MessageType::MsgAppend)
            .action(RaftFilterAction::Hold),
    );
    filters.add_filter(
        RaftPacketFilter::new()
            .from(2)
            .to(1)
            .message_type(MessageType::MsgAppendResponse)
            .action(RaftFilterAction::Hold),
    );
    cluster.drain_until_idle(messages);
    assert_eq!(
        leader.log_compaction_observation().unwrap().last_log_index,
        appended
    );
    assert_eq!(
        owner.log_compaction_observation().unwrap().last_log_index,
        appended
    );
    for id in VOTERS {
        let view = cluster.node(id).partition_snapshot().unwrap();
        assert_eq!(view.commit_index, before.commit_index);
        assert_eq!(view.applied_index, before.applied_index);
        assert_eq!(view.value_prefixes[&prefix.partition], first);
    }
    let acknowledgements = filters.release_held();
    let ack = acknowledgements
        .iter()
        .find(|wire| {
            let message = wire.decode().unwrap();
            message.get_msg_type() == MessageType::MsgAppendResponse
                && !message.reject
                && message.from == 2
                && message.to == 1
                && message.index == appended
                && message.term == before.term
        })
        .unwrap()
        .clone();
    assert!(cluster.delivered().iter().any(|wire| {
        let message = wire.decode().unwrap();
        message.from == 1
            && message.to == 2
            && message.get_msg_type() == MessageType::MsgAppend
            && message.entries.iter().any(|entry| {
                entry.index == appended
                    && entry.term == before.term
                    && carries_prefix(entry, prefix)
            })
    }));

    filters.recover();
    filters.add_filter(
        RaftPacketFilter::new()
            .from(1)
            .to(3)
            .action(RaftFilterAction::Drop),
    );
    filters.add_filter(
        RaftPacketFilter::new()
            .from(1)
            .to(2)
            .message_type(MessageType::MsgAppend)
            .action(RaftFilterAction::Hold),
    );
    cluster.drain_until_idle([ack]);
    let committed = leader.partition_snapshot().unwrap();
    assert_eq!(
        (committed.commit_index, committed.applied_index),
        (appended, appended)
    );
    assert_eq!(committed.value_prefixes[&prefix.partition], prefix);
    assert_eq!(committed.epoch, prefix.epoch);
    assert_eq!(applied_count(&leader, prefix), 1);
    let waiting_owner = owner.partition_snapshot().unwrap();
    assert_eq!(waiting_owner.applied_index, before.applied_index);
    assert_eq!(waiting_owner.value_prefixes[&prefix.partition], first);
    assert_eq!(
        cluster.node(3).snapshot().applied_index,
        before.applied_index
    );

    let commits = filters.release_held();
    assert!(commits
        .iter()
        .any(|wire| wire.decode().unwrap().commit == appended));
    filters.recover();
    filters.add_filter(
        RaftPacketFilter::new()
            .from(1)
            .to(3)
            .action(RaftFilterAction::Drop),
    );
    cluster.drain_until_idle(commits);
    let applied = owner.partition_snapshot().unwrap();
    assert_eq!(
        (applied.commit_index, applied.applied_index),
        (appended, appended)
    );
    assert_eq!(applied.value_prefixes[&prefix.partition], prefix);

    leave(&mut cluster, 1, &spare).await;
    filters.recover();
    cluster.drain_until_idle(acknowledgements.into_iter().filter(|wire| wire.to == 3));
    cluster.tick_node(1);
    let after = leader.partition_snapshot().unwrap();
    assert_eq!(after.applied_index, appended + 1);
    for id in VOTERS {
        let node = cluster.node(id);
        let view = node.partition_snapshot().unwrap();
        assert_eq!(node.leader_id(), Some(1));
        assert_eq!(node.voter_ids().unwrap(), VOTERS);
        assert_eq!(view.term, before.term);
        assert_eq!(view.epoch, after.epoch);
        assert_eq!(view.applied_index, after.applied_index);
        assert_eq!(view.commit_index, view.applied_index);
        assert_eq!(view.value_prefixes[&prefix.partition], prefix);
        assert_eq!(roles(&view, prefix.partition), Some(assignment.clone()));
        assert_eq!(applied_count(&node, prefix), 1);
    }

    #[cfg(feature = "od7-read-trace")]
    assert_eq!(
        _probe.matching_entry(proof(&mut cluster, &owner).await, |view| {
            roles(view, prefix.partition).as_ref() == Some(&assignment)
        }),
        Some(appended),
    );
}

#[tokio::test(start_paused = true)]
async fn old_leader_suffix_cannot_certify_the_original_after_majority_elects_a_successor() {
    let (mut cluster, first, assignment, spare) = setup(1).await;
    let prefix = next(first);
    let old_leader = cluster.node(1);
    let before = old_leader.partition_snapshot().unwrap();
    let (messages, _probe) = propose(&mut cluster, &old_leader, first, prefix, &assignment).await;
    let filters = cluster.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .from(1)
            .message_type(MessageType::MsgAppend)
            .action(RaftFilterAction::Hold),
    );
    cluster.drain_until_idle(messages);
    let old_appends = filters.release_held();
    assert_eq!(old_appends.len(), 2);
    assert!(old_appends
        .iter()
        .all(|wire| wire.decode().unwrap().entries.iter().any(|entry| {
            entry.index == before.applied_index + 1
                && entry.term == before.term
                && carries_prefix(entry, prefix)
        })));
    assert_eq!(
        old_leader
            .log_compaction_observation()
            .unwrap()
            .last_log_index,
        before.applied_index + 1
    );
    for id in VOTERS {
        let node = cluster.node(id);
        assert_eq!(node.snapshot().commit_index, before.commit_index);
        assert_eq!(node.snapshot().applied_index, before.applied_index);
        assert_eq!(applied_count(&node, prefix), 0);
    }

    filters.isolate(1, VOTERS);
    cluster.campaign(2);
    let successor = cluster.node(2);
    assert_eq!(successor.snapshot().role, RaftRuntimeRole::Leader);
    assert!(successor.snapshot().term > before.term);
    leave(&mut cluster, 2, &spare).await;
    filters.recover();
    cluster.drain_until_idle(old_appends);
    cluster.tick_node(2);
    let after = successor.partition_snapshot().unwrap();
    for id in VOTERS {
        let node = cluster.node(id);
        let view = node.partition_snapshot().unwrap();
        assert_eq!(node.leader_id(), Some(2));
        assert_eq!(node.voter_ids().unwrap(), VOTERS);
        assert_eq!(
            (view.term, view.epoch, view.applied_index),
            (after.term, after.epoch, after.applied_index)
        );
        assert_eq!(view.value_prefixes[&prefix.partition], first);
        assert_eq!(roles(&view, prefix.partition), Some(assignment.clone()));
        assert_eq!(applied_count(&node, prefix), 0);
    }

    #[cfg(feature = "od7-read-trace")]
    assert_eq!(
        _probe.matching_entry(proof(&mut cluster, &old_leader).await, |_| true),
        None
    );
}

#[tokio::test(start_paused = true)]
async fn a_delayed_forwarded_proposal_is_logged_but_cannot_materialize_in_the_next_epoch() {
    let (mut cluster, first, assignment, spare) = setup(2).await;
    let prefix = next(first);
    let leader = cluster.node(1);
    let owner = cluster.node(2);
    let before = owner.partition_snapshot().unwrap();
    let (messages, _probe) = propose(&mut cluster, &owner, first, prefix, &assignment).await;
    let filters = cluster.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .from(2)
            .to(1)
            .message_type(MessageType::MsgPropose)
            .action(RaftFilterAction::Hold),
    );
    cluster.drain_until_idle(messages);
    let proposals = filters.release_held();
    assert_eq!(proposals.len(), 1);
    assert!(proposals[0]
        .decode()
        .unwrap()
        .entries
        .iter()
        .any(|entry| carries_prefix(entry, prefix)));
    for id in VOTERS {
        let node = cluster.node(id);
        assert_eq!(
            node.log_compaction_observation().unwrap().last_log_index,
            before.applied_index
        );
        assert_eq!(applied_count(&node, prefix), 0);
    }

    leave(&mut cluster, 1, &spare).await;
    let after = leader.partition_snapshot().unwrap();
    filters.recover();
    cluster.drain_until_idle(proposals);
    cluster.tick_node(1);
    for id in VOTERS {
        let node = cluster.node(id);
        let view = node.partition_snapshot().unwrap();
        assert_eq!(node.leader_id(), Some(1));
        assert_eq!(node.voter_ids().unwrap(), VOTERS);
        assert_eq!(view.term, before.term);
        assert_eq!(view.epoch, after.epoch);
        assert_eq!(view.applied_index, after.applied_index + 1);
        assert_eq!(view.commit_index, view.applied_index);
        assert_eq!(applied_count(&node, prefix), 1);
        assert_eq!(view.value_prefixes[&prefix.partition], first);
        assert_eq!(roles(&view, prefix.partition), Some(assignment.clone()));
    }

    #[cfg(feature = "od7-read-trace")]
    assert_eq!(
        _probe.matching_entry(proof(&mut cluster, &owner).await, |_| true),
        None
    );
}

#[tokio::test(start_paused = true)]
async fn a_same_version_conflict_and_a_newer_prefix_do_not_prove_the_original() {
    let (mut cluster, first, assignment, spare) = setup(2).await;
    let original = next(first);
    let owner = cluster.node(2);
    let (delayed, _probe) = propose(&mut cluster, &owner, first, original, &assignment).await;
    let leader = cluster.node(1);
    let competing = PartitionValuePrefix {
        digest: [3; 32],
        ..original
    };
    leader.propose_value_prefix(competing).unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.drain_until_idle(delayed);
    assert_eq!(applied_count(&leader, original), 1);
    assert_eq!(
        leader.partition_snapshot().unwrap().value_prefixes[&original.partition],
        competing
    );

    let newer = PartitionValuePrefix {
        digest: [4; 32],
        ..next(competing)
    };
    leader.propose_value_prefix(newer).unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    leave(&mut cluster, 1, &spare).await;
    assert_eq!(
        owner.partition_snapshot().unwrap().epoch.value(),
        original.epoch.value() + 1
    );
    cluster.tick_node(1);
    for id in VOTERS {
        let node = cluster.node(id);
        assert_eq!(applied_count(&node, original), 1);
        assert_eq!(
            node.partition_snapshot().unwrap().value_prefixes[&original.partition],
            newer
        );
    }

    #[cfg(feature = "od7-read-trace")]
    assert_eq!(
        _probe.matching_entry(proof(&mut cluster, &owner).await, |_| true),
        None
    );
}

#[tokio::test(start_paused = true)]
async fn the_exact_applied_prefix_does_not_establish_role_continuity() {
    let (mut cluster, first, assignment, _) = setup(1).await;
    let prefix = next(first);
    let leader = cluster.node(1);
    let (messages, _probe) = propose(&mut cluster, &leader, first, prefix, &assignment).await;
    cluster.drain_until_idle(messages);
    assert_eq!(
        leader.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
        prefix
    );

    let rejoined = replicate(
        &mut cluster,
        &leader,
        leader.join_member(
            ClusterCandidate::member(assignment.0.node.clone())
                .generation(ClusterGeneration::new(2)),
        ),
    )
    .await
    .unwrap();
    assert_ne!(rejoined.generation, assignment.0.generation);
    let view = leader.partition_snapshot().unwrap();
    let changed = roles(&view, prefix.partition).unwrap();
    assert_eq!(changed.0.node, assignment.0.node);
    assert_eq!(changed.0.generation, rejoined.generation);
    assert_eq!(changed.1, assignment.1);
    assert_eq!(view.value_prefixes[&prefix.partition], prefix);

    cluster.tick_node(1);
    for id in VOTERS {
        let node = cluster.node(id);
        let view = node.partition_snapshot().unwrap();
        assert_ne!(roles(&view, prefix.partition), Some(assignment.clone()));
        assert_eq!(view.value_prefixes[&prefix.partition], prefix);
        assert_eq!(applied_count(&node, prefix), 1);
    }

    #[cfg(feature = "od7-read-trace")]
    assert_eq!(
        _probe.matching_entry(proof(&mut cluster, &leader).await, |_| true),
        None
    );
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn pinned_backup_departure_requires_generation_aware_validation() {
    let (mut cluster, first, assignment, _) = setup(1).await;
    let leader = cluster.node(1);
    let (owner_role, backup_role) = (assignment.1, assignment.0);
    let epoch = hydracache::ClusterEpoch::new(first.epoch.value() + 1);
    leader
        .propose_value_promotion(hydracache::PartitionPromotion {
            partition: first.partition,
            old_epoch: first.epoch,
            new_epoch: epoch,
            old_owner: backup_role.clone(),
            new_owner: owner_role.clone(),
            backups: vec![backup_role.clone()],
            required: Some(first),
            wave: None,
        })
        .unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(1);
    let owner_id = VOTERS
        .into_iter()
        .find(|id| owner_role.node == ClusterNodeId::from(format!("member-{id}")))
        .unwrap();
    let owner = cluster.node(owner_id);
    let prefix = PartitionValuePrefix {
        epoch,
        ..next(first)
    };
    let roles_before = (owner_role.clone(), backup_role.clone());
    let (messages, probe) = propose(&mut cluster, &owner, first, prefix, &roles_before).await;
    cluster.drain_until_idle(messages);
    assert_eq!(
        owner.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
        prefix
    );

    leave(&mut cluster, 1, &backup_role.node).await;
    cluster.tick_node(1);
    let mut validated = false;
    assert_eq!(
        probe.matching_entry(proof(&mut cluster, &owner).await, |view| {
            validated = true;
            assert_eq!(
                view.value_assignment(prefix.partition),
                Some((owner_role, vec![backup_role]))
            );
            roles(view, prefix.partition).as_ref() == Some(&roles_before)
        }),
        None
    );
    assert!(
        validated,
        "the pinned backup admission check must reject the otherwise valid suffix"
    );
}

// Negative control for the interpretation of a matching entry. Another
// invocation can have exactly the same command payload. A log-only witness
// by itself cannot identify which forwarding attempt reached the leader.
#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn identical_earlier_proposal_is_indistinguishable_in_the_log() {
    let (mut cluster, first, assignment, spare) = setup(2).await;
    let owner = cluster.node(2);
    let prefix = next(first);
    let (earlier, _) = propose(&mut cluster, &owner, first, prefix, &assignment).await;
    let (unsent, probe) = propose(&mut cluster, &owner, first, prefix, &assignment).await;
    for batch in [&earlier, &unsent] {
        assert!(batch.iter().any(|message| message
            .decode()
            .unwrap()
            .entries
            .iter()
            .any(|entry| carries_prefix(entry, prefix))));
    }
    let previous = owner.partition_snapshot().unwrap().applied_index;
    drop(unsent);
    cluster.drain_until_idle(earlier);
    cluster.tick_node(1);
    leave(&mut cluster, 1, &spare).await;
    assert_eq!(applied_count(&owner, prefix), 1);
    assert_eq!(
        probe.matching_entry(proof(&mut cluster, &owner).await, |view| roles(
            view,
            prefix.partition
        )
        .as_ref()
            == Some(&assignment)),
        Some(previous + 1)
    );
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn compacted_history_or_two_transitions_cannot_support_a_match() {
    for compact in [true, false] {
        let (mut cluster, first, assignment, spare) = setup(2).await;
        let owner = cluster.node(2);
        let prefix = next(first);
        let (messages, probe) = propose(&mut cluster, &owner, first, prefix, &assignment).await;
        cluster.drain_until_idle(messages);
        cluster.tick_node(1);
        leave(&mut cluster, 1, &spare).await;
        if compact {
            let at = owner.partition_snapshot().unwrap().applied_index;
            assert_eq!(owner.compact_applied_log_to_snapshot().unwrap(), at);
        } else {
            let leader = cluster.node(1);
            replicate(
                &mut cluster,
                &leader,
                leader.join_member(
                    ClusterCandidate::member(spare).generation(ClusterGeneration::new(2)),
                ),
            )
            .await
            .unwrap();
            cluster.tick_node(1);
        }
        let view = owner.partition_snapshot().unwrap();
        assert_eq!(
            view.epoch.value(),
            first.epoch.value() + if compact { 1 } else { 2 }
        );
        assert_eq!(view.value_prefixes[&prefix.partition], prefix);
        assert_eq!(roles(&view, prefix.partition).as_ref(), Some(&assignment));
        assert_eq!(
            probe.matching_entry(proof(&mut cluster, &owner).await, |_| true),
            None
        );
    }
}
