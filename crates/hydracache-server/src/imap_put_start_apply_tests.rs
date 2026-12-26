//! Compare a held forwarded Start against a fresh Start after the same authority change.

use super::*;
use hydracache::PartitionReplicaRepair;
use hydracache_cluster_raft::RaftCommandStatus;
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter};
use raft::eraftpb::EntryType;

const CALLER: u64 = 2;
const INITIAL_LEADER: u64 = 1;
const ALL_VOTERS: &[u64] = &[1, 2, 3];
const RETAINED_VOTERS: &[u64] = &[1, 2];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Change {
    Voters,
    Term,
    SourceGeneration,
    TargetGeneration,
    BackupRepair,
}

async fn packet<F: Future>(
    op: Pin<&mut F>,
    incoming: &mut UnboundedReceiver<RaftWireMessage>,
    leader: u64,
    kind: MessageType,
) -> RaftWireMessage {
    let packet = tokio::select! {
        biased;
        _ = op => panic!("Start completed before {kind:?}"),
        packet = incoming.recv() => packet.expect("Start sink alive"),
    };
    assert_eq!((packet.from, packet.to), (CALLER, leader));
    assert_eq!(packet.decode().unwrap().get_msg_type(), kind);
    packet
}

async fn capture_proposal<F: Future>(
    op: Pin<&mut F>,
    incoming: &mut UnboundedReceiver<RaftWireMessage>,
    leader: u64,
    wave: &PrimaryRebalanceWave,
) -> (RaftWireMessage, RaftMetadataCommandEnvelope) {
    let packet = packet(op, incoming, leader, MessageType::MsgPropose).await;
    let decoded = packet.decode().unwrap();
    assert_eq!(decoded.term, 0);
    let [entry] = decoded.entries.as_slice() else {
        panic!("expected one forwarded Start");
    };
    let envelope = RaftMetadataCommandEnvelope::decode(&entry.data).unwrap();
    assert_eq!(entry.data.as_slice(), envelope.encode().as_slice());
    assert_eq!(
        envelope.command,
        RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Start {
            id: wave.id,
            scope: wave.scope,
            sync_backups: wave.sync_backups,
            tasks: wave.tasks.clone(),
        })
    );
    (packet, envelope)
}

fn assert_replicated_start(
    delivered: &[RaftWireMessage],
    leader: u64,
    followers: impl Iterator<Item = u64>,
    index: u64,
    term: u64,
    envelope: &RaftMetadataCommandEnvelope,
) {
    for follower in followers {
        assert!(
            delivered
                .iter()
                .filter(|wire| (wire.from, wire.to) == (leader, follower))
                .map(|wire| wire.decode().unwrap())
                .filter(|msg| msg.get_msg_type() == MessageType::MsgAppend)
                .flat_map(|msg| msg.entries)
                .any(|entry| entry.index == index
                    && entry.term == term
                    && entry.data.as_slice() == envelope.encode().as_slice()),
            "missing Start on {leader}->{follower} at index {index}, term {term}"
        );
    }
}

fn assert_applied(
    cluster: &RuntimeRaftCluster,
    voters: &[u64],
    expected: &RaftPartitionSnapshot,
    envelopes: &[RaftMetadataCommandEnvelope],
) {
    for &id in voters {
        let node = cluster.node(id);
        let mut actual = node.voter_ids().unwrap();
        actual.sort_unstable();
        assert_eq!(actual, voters);
        assert_eq!(node.snapshot().last_log_index, expected.applied_index);
        assert_eq!(node.partition_snapshot().unwrap(), *expected);
        assert_eq!(node.command_envelopes(), envelopes);
    }
}

async fn replace_generation(cluster: &mut RuntimeRaftCluster, prior: &PartitionMember) {
    let leader = cluster.node(INITIAL_LEADER);
    let next = ClusterGeneration::new(prior.generation.value() + 1);
    let join = leader.join_member(ClusterCandidate::member(prior.node.clone()).generation(next));
    tokio::pin!(join);
    tokio::select! {
        biased;
        result = &mut join => assert_eq!(result.unwrap().generation, next),
        _ = tokio::task::yield_now() => {
            cluster.drain_until_idle(leader.take_outbound_messages());
            assert_eq!(join.await.unwrap().generation, next);
        }
    }
    cluster.tick_node(INITIAL_LEADER);
    let cut = leader.partition_snapshot().unwrap();
    assert!(!admitted(&cut, prior));
    assert!(admitted(
        &cut,
        &PartitionMember {
            node: prior.node.clone(),
            generation: next,
        }
    ));
}

fn commit_backup_repair(
    cluster: &mut RuntimeRaftCluster,
    before: &RaftPartitionSnapshot,
    task: &PrimaryTransferTask,
) -> PartitionReplicaRepair {
    let spare = before
        .members
        .iter()
        .find(|member| member.node_id != task.source.node && member.node_id != task.target.node)
        .expect("third value member");
    let repair = PartitionReplicaRepair {
        partition: task.partition,
        old_epoch: before.epoch,
        new_epoch: ClusterEpoch::new(before.epoch.value() + 1),
        owner: task.source.clone(),
        replaced: task.target.clone(),
        target: PartitionMember {
            node: spare.node_id.clone(),
            generation: spare.generation,
        },
        required: Some(before.value_prefixes[&task.partition]),
        snapshot_digest: [9; 32],
        prior_backups: Some(vec![task.target.clone()]),
        wave: None,
    };
    // Apply the repair decision at the metadata boundary. The fixture has a
    // certified prefix but does not stage a transferred value image.
    let leader = cluster.node(INITIAL_LEADER);
    leader.propose_value_repair(repair.clone()).unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(INITIAL_LEADER);
    repair
}

async fn run_apply_case(change: Change, held: bool) -> RaftMetadataCommandEnvelope {
    let Group {
        mut cluster,
        fixture,
        unrelated,
        ..
    } = Group::new().await;
    let caller = cluster.node(CALLER);
    let replica = &fixture.owner;
    let before = caller.partition_snapshot().unwrap();
    let before_log = caller.command_envelopes();
    let original_placement = replica.placement(&before, unrelated).unwrap();
    let original_task = PrimaryTransferTask {
        partition: unrelated,
        source: original_placement.primary,
        target: original_placement.backups[0].clone(),
        recovery: false,
    };
    let original_wave = PrimaryRebalanceWave {
        id: ClusterEpoch::new(before.epoch.value() + 1),
        scope: replica.repair_scope(),
        sync_backups: replica.replication.sync_backups,
        tasks: vec![original_task.clone()],
        completed: 0,
        cancelled: false,
    };
    assert_eq!((before.applied_index, before.commit_index), (5, 5));
    assert_eq!(before.value_prefixes[&unrelated].version, 1);
    assert!(before.primary_rebalance.is_none());
    assert_applied(&cluster, ALL_VOTERS, &before, &before_log);
    let original_targets = targets_of(&original_wave);
    let (sink, mut incoming) = record_requests();
    let mut original = Box::pin(replica.start_primary_wave(&caller, &sink, &original_targets));
    let old_proposal = if held {
        let read = packet(
            original.as_mut(),
            &mut incoming,
            INITIAL_LEADER,
            MessageType::MsgReadIndex,
        )
        .await;
        cluster.drain_until_idle([read]);
        let captured = capture_proposal(
            original.as_mut(),
            &mut incoming,
            INITIAL_LEADER,
            &original_wave,
        )
        .await;
        assert_applied(&cluster, ALL_VOTERS, &before, &before_log);
        Some(captured)
    } else {
        None
    };

    let changed_traffic = cluster.delivered().len();
    let mut voters = ALL_VOTERS;
    let mut leader = INITIAL_LEADER;
    let mut repair = None;
    match change {
        Change::Voters => {
            cluster.propose_remove_voter(leader, 3).unwrap();
            voters = RETAINED_VOTERS;
            cluster.tick_node(leader);
            assert!(cluster.delivered()[changed_traffic..]
                .iter()
                .filter(|wire| (wire.from, wire.to) == (leader, CALLER))
                .map(|wire| wire.decode().unwrap())
                .filter(|msg| msg.get_msg_type() == MessageType::MsgAppend)
                .flat_map(|msg| msg.entries)
                .any(|entry| entry.index == 6
                    && entry.term == before.term
                    && matches!(
                        entry.get_entry_type(),
                        EntryType::EntryConfChange | EntryType::EntryConfChangeV2
                    )));
        }
        Change::Term => {
            cluster.request_leadership_transfer(leader, 3).unwrap();
            leader = 3;
            cluster.tick_node(leader);
            assert_eq!(cluster.leader_id(), Some(leader));
            assert_eq!(caller.leader_id(), Some(leader));
        }
        Change::SourceGeneration => replace_generation(&mut cluster, &original_task.source).await,
        Change::TargetGeneration => replace_generation(&mut cluster, &original_task.target).await,
        Change::BackupRepair => {
            repair = Some(commit_backup_repair(&mut cluster, &before, &original_task));
        }
    }
    let cut = caller.partition_snapshot().unwrap();
    let mut cut_log = caller.command_envelopes();
    assert_applied(&cluster, voters, &cut, &cut_log);
    assert_eq!((cut.commit_index, cut.applied_index), (6, 6));
    assert_eq!(cut.term, before.term + u64::from(change == Change::Term));
    let consumes_epoch = matches!(
        change,
        Change::SourceGeneration | Change::TargetGeneration | Change::BackupRepair
    );
    assert_eq!(
        cut.epoch.value(),
        before.epoch.value() + u64::from(consumes_epoch)
    );
    assert_eq!(cut.value_prefixes, before.value_prefixes);
    assert_eq!(cut.value_promotions, before.value_promotions);
    assert!(cut.primary_rebalance.is_none());
    assert_eq!(&cut_log[..before_log.len()], before_log.as_slice());
    assert_eq!(
        cut_log.len(),
        before_log.len() + usize::from(consumes_epoch)
    );
    if let Some(repair) = &repair {
        assert_eq!(cut.value_repairs[&unrelated], *repair);
        assert_eq!(
            cut_log.last().unwrap().command,
            RaftMetadataCommand::ReplaceValueReplica(repair.clone())
        );
    } else {
        assert_eq!(cut.value_repairs, before.value_repairs);
    }

    let cut_placement = replica.placement(&cut, unrelated).unwrap();
    assert_eq!(cut_placement.primary.node, original_task.source.node);
    assert_eq!(
        cut_placement.primary.generation.value(),
        original_task.source.generation.value() + u64::from(change == Change::SourceGeneration)
    );
    if let Some(repair) = &repair {
        assert_eq!(
            cut_placement.backups.as_slice(),
            std::slice::from_ref(&repair.target)
        );
    } else {
        assert_eq!(cut_placement.backups[0].node, original_task.target.node);
        assert_eq!(
            cut_placement.backups[0].generation.value(),
            original_task.target.generation.value() + u64::from(change == Change::TargetGeneration)
        );
    }

    if !held && change == Change::TargetGeneration {
        // A fresh proof with the old target refuses before emitting MsgPropose.
        let read = packet(
            original.as_mut(),
            &mut incoming,
            leader,
            MessageType::MsgReadIndex,
        )
        .await;
        cluster.drain_until_idle([read]);
        let reply = tokio::select! {
            biased;
            reply = original.as_mut() => reply,
            msg = incoming.recv() => panic!("old target caused a fresh proposal: {msg:?}"),
        };
        assert_start_refused(reply, "primary wave target is invalid or duplicated");
        assert_applied(&cluster, voters, &cut, &cut_log);
        eprintln!(
            "PLAN017 change={change:?} proposal=fresh-old-target append=none active=false reply=invalid_target index={}",
            cut.applied_index
        );
    }

    let mut fresh_wave = original_wave.clone();
    if !held {
        fresh_wave.id = ClusterEpoch::new(cut.epoch.value() + 1);
        fresh_wave.tasks[0].source = cut_placement.primary.clone();
        if change == Change::TargetGeneration {
            fresh_wave.tasks[0].target = cut_placement.backups[0].clone();
        }
    }
    let fresh_targets = targets_of(&fresh_wave);
    let (fresh_sink, mut fresh_incoming) = record_requests();
    let mut fresh = Box::pin(replica.start_primary_wave(&caller, &fresh_sink, &fresh_targets));
    let (proposal, envelope) = if let Some(held) = old_proposal {
        held
    } else {
        let read = packet(
            fresh.as_mut(),
            &mut fresh_incoming,
            leader,
            MessageType::MsgReadIndex,
        )
        .await;
        cluster.drain_until_idle([read]);
        capture_proposal(fresh.as_mut(), &mut fresh_incoming, leader, &fresh_wave).await
    };
    assert_applied(&cluster, voters, &cut, &cut_log);
    assert!(caller.command_results().iter().any(|result| {
        result.command_id == envelope.command_id
            && result.status == RaftCommandStatus::Forwarded
            && result.applied_index
                == if held {
                    before.applied_index
                } else {
                    cut.applied_index
                }
    }));

    let proposal_traffic = cluster.delivered().len();
    let index = cut.applied_index + 1;
    let filters = cluster.filters();
    if change == Change::Voters {
        filters.add_filter(
            RaftPacketFilter::new()
                .from(CALLER)
                .to(leader)
                .message_type(MessageType::MsgAppendResponse)
                .action(RaftFilterAction::Hold),
        );
    }
    cluster.drain_until_idle([proposal]);
    if change == Change::Voters {
        // The remaining voter stores the entry before it can commit.
        for id in [leader, CALLER] {
            let node = cluster.node(id);
            assert_eq!(node.snapshot().last_log_index, index);
            assert_eq!(node.partition_snapshot().unwrap(), cut);
            assert_eq!(node.command_envelopes(), cut_log);
        }
        let acknowledgements = filters.release_held();
        let ack = acknowledgements
            .into_iter()
            .find(|wire| {
                let msg = wire.decode().unwrap();
                !msg.reject && msg.index == index && msg.term == cut.term
            })
            .expect("remaining voter's Start acknowledgement");
        assert_eq!((ack.from, ack.to), (CALLER, leader));
        filters.recover();
        cluster.drain_until_idle([ack]);
    }
    cluster.tick_node(leader);
    let delivered = &cluster.delivered()[proposal_traffic..];
    if held && change == Change::Term {
        assert!(delivered.iter().any(|wire| {
            let msg = wire.decode().unwrap();
            // raft-rs preserves the original sender while forwarding.
            (wire.from, wire.to) == (CALLER, leader)
                && msg.get_msg_type() == MessageType::MsgPropose
                && msg.term == 0
                && msg.entries.len() == 1
                && RaftMetadataCommandEnvelope::decode(&msg.entries[0].data).unwrap() == envelope
        }));
    }
    assert_replicated_start(
        delivered,
        leader,
        voters.iter().copied().filter(|&voter| voter != leader),
        index,
        cut.term,
        &envelope,
    );

    let mut expected = cut.clone();
    expected.applied_index = index;
    expected.commit_index = index;
    let activated = !held || !consumes_epoch;
    if activated {
        expected.epoch = fresh_wave.id;
        expected.primary_rebalance = Some(fresh_wave.clone());
    }
    cut_log.push(envelope.clone());
    assert_applied(&cluster, voters, &expected, &cut_log);
    for &id in voters {
        let node = cluster.node(id);
        assert!(node.command_applied(&envelope.command_id));
        let applied = node.partition_snapshot().unwrap();
        let placement = replica.placement(&applied, unrelated).unwrap();
        assert_eq!(placement.primary, cut_placement.primary);
        assert_eq!(placement.backups, cut_placement.backups);
        assert_eq!(
            applied
                .primary_rebalance
                .as_ref()
                .and_then(|wave| wave.head()),
            activated.then_some(&fresh_wave.tasks[0])
        );
    }
    let observed = Instant::now();
    let reply = if held { original.await } else { fresh.await };
    let reply = if activated {
        assert_eq!(reply.unwrap(), fresh_wave);
        "exact"
    } else {
        assert_start_refused(reply, "primary wave start epoch was superseded");
        "superseded"
    };
    assert!(observed.elapsed() < Duration::from_millis(50));
    assert!(incoming.try_recv().is_err());
    assert!(fresh_incoming.try_recv().is_err());
    eprintln!(
        "PLAN017 change={change:?} held={held} voters={voters:?} leader={leader} term={}->{} epoch={}->{}->{} change_index={} start_index={index} active={activated} owner={:?} prefix_version={} reply={reply}",
        before.term,
        cut.term,
        before.epoch.value(),
        cut.epoch.value(),
        expected.epoch.value(),
        cut.applied_index,
        cut_placement.primary,
        expected.value_prefixes[&unrelated].version,
    );
    envelope
}

#[tokio::test(start_paused = true)]
async fn plan017_forwarded_start_uses_the_retained_voters() {
    let held = run_apply_case(Change::Voters, true).await;
    let fresh = run_apply_case(Change::Voters, false).await;
    assert_eq!(held, fresh);
}

#[tokio::test(start_paused = true)]
async fn plan017_forwarded_start_can_commit_under_a_new_term() {
    let held = run_apply_case(Change::Term, true).await;
    let fresh = run_apply_case(Change::Term, false).await;
    assert_eq!(held, fresh);
}

#[tokio::test(start_paused = true)]
async fn plan017_replacement_generation_fences_a_forwarded_start_at_apply() {
    for change in [Change::SourceGeneration, Change::TargetGeneration] {
        let held = run_apply_case(change, true).await;
        let fresh = run_apply_case(change, false).await;
        assert_ne!(held.command_id, fresh.command_id);
    }
}

#[tokio::test(start_paused = true)]
async fn plan017_concurrent_backup_repair_consumes_a_forwarded_start_epoch() {
    let held = run_apply_case(Change::BackupRepair, true).await;
    let fresh = run_apply_case(Change::BackupRepair, false).await;
    assert_ne!(held.command_id, fresh.command_id);
}

#[tokio::test(start_paused = true)]
async fn plan017_export_loses_order_of_configuration_and_start() {
    // Same command, two different valid positions relative to a configuration change.
    let mut exports = Vec::new();
    for config_first in [false, true] {
        let Group {
            mut cluster,
            fixture,
            unrelated,
            ..
        } = Group::new().await;
        let leader = cluster.node(1);
        let before = leader.partition_snapshot().unwrap();
        for remove in [config_first, !config_first] {
            if remove {
                cluster.propose_remove_voter(1, 3).unwrap();
            } else {
                propose_wave(&mut cluster, &fixture.owner, unrelated);
            }
            cluster.tick_node(1);
            let cut = leader.partition_snapshot().unwrap();
            assert_eq!(cut.applied_index, cut.commit_index);
            assert_eq!(cut, cluster.node(2).partition_snapshot().unwrap());
            if remove == config_first {
                assert_eq!(cut.applied_index, before.applied_index + 1);
                assert_eq!(cut.primary_rebalance.is_none(), config_first);
                assert_eq!(leader.voter_ids().unwrap().contains(&3), !config_first);
            }
        }
        let cut = leader.partition_snapshot().unwrap();
        assert_eq!(cut.applied_index, before.applied_index + 2);
        assert!(cut.primary_rebalance.as_ref().unwrap().head().is_some());
        assert!(!leader.voter_ids().unwrap().contains(&3));
        let export = leader.export_snapshot();
        let recovered = RaftMetadataRuntime::from_snapshot(export.clone()).unwrap();
        assert_eq!(recovered.export_snapshot(), export);
        let view = recovered.partition_snapshot().unwrap();
        assert_eq!(view.primary_rebalance, cut.primary_rebalance);
        assert_eq!(view.value_prefixes, before.value_prefixes);
        exports.push(export);
    }
    assert_eq!(exports[0], exports[1]);
    eprintln!(
        "PLAN017 export_equal=true applied={} orders=start-conf,conf-start",
        exports[0].applied_index
    );
}

#[tokio::test(start_paused = true)]
async fn plan017_start_blocks_independent_repair_even_with_current_epoch() {
    let Group {
        mut cluster,
        fixture,
        unrelated,
        ..
    } = Group::new().await;
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let leader = cluster.node(1);
    let before = leader.partition_snapshot().unwrap();
    let task = before.primary_rebalance.as_ref().unwrap().head().unwrap();
    let repair = commit_backup_repair(&mut cluster, &before, task);
    assert_eq!(repair.old_epoch, before.epoch);
    let mut expected = before;
    expected.applied_index += 1;
    expected.commit_index += 1;
    let history = leader.command_envelopes();
    assert_eq!(
        history.last().unwrap().command,
        RaftMetadataCommand::ReplaceValueReplica(repair)
    );
    assert_applied(&cluster, ALL_VOTERS, &expected, &history);
    eprintln!(
        "PLAN017 start_first=true independent_repair_index={} changed=false",
        expected.applied_index
    );
}
