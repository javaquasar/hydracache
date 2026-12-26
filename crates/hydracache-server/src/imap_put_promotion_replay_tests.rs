//! File-backed replay of a V1 promotion that advances an active wave.

use super::*;
use hydracache_cluster_raft::RaftCommandStatus;
use raft::eraftpb::{Entry, EntryType};
use std::fs;

fn copy_closed_store(source: &Path, target: &Path) {
    fs::create_dir(target).unwrap();
    for entry in fs::read_dir(source).unwrap() {
        let entry = entry.unwrap();
        let target_path = target.join(entry.file_name());
        let kind = entry.file_type().unwrap();
        if kind.is_dir() {
            copy_closed_store(&entry.path(), &target_path);
        } else {
            assert!(kind.is_file());
            fs::copy(entry.path(), target_path).unwrap();
        }
    }
}

fn check_duplicate(
    raft: &RaftMetadataRuntime<impl RaftLogStore>,
    plan: &PartitionPromotion,
    envelope: &RaftMetadataCommandEnvelope,
) {
    let before = raft.partition_snapshot().unwrap();
    let history = raft.command_envelopes();
    let last_log_index = raft.snapshot().last_log_index;
    raft.propose_value_promotion(plan.clone()).unwrap();
    let after = raft.snapshot();
    let result = after.last_result.unwrap();
    assert_eq!(result.status, RaftCommandStatus::Duplicate);
    assert_eq!(result.command_id, envelope.command_id);
    assert_eq!(result.applied_index, before.applied_index);
    assert_eq!(after.last_log_index, last_log_index);
    assert_eq!(raft.partition_snapshot().unwrap(), before);
    assert_eq!(raft.command_envelopes(), history);
    assert!(raft.take_outbound_messages().is_empty());
}

async fn replay_promotion(
    compact: bool,
) -> (RaftPartitionSnapshot, Vec<RaftMetadataCommandEnvelope>) {
    let mut group = SledVoters::new().await;
    let replication = ReplicationConfig {
        replication_factor: 2,
        sync_backups: 1,
        ..ReplicationConfig::local_first()
    };
    let leader = &group.nodes[0];
    let initial = leader.partition_snapshot().unwrap();
    let topology =
        PartitionTopology::from_snapshot(initial.clone(), D2_PARTITION_COUNT, replication).unwrap();
    let tasks = [0, 1].map(|index| {
        let partition = PartitionId::new(index);
        let placement = topology.placement(partition).unwrap();
        let prefix = PartitionValuePrefix {
            partition,
            epoch: initial.epoch,
            version: 1,
            previous: [0; 32],
            digest: [u8::try_from(index).unwrap() + 7; 32],
        };
        leader.propose_value_prefix(prefix).unwrap();
        group.apply(leader.take_outbound_messages());
        assert_eq!(
            leader
                .partition_snapshot()
                .unwrap()
                .value_prefixes
                .get(&partition),
            Some(&prefix)
        );
        PrimaryTransferTask {
            partition,
            source: placement.primary,
            target: placement.backups[0].clone(),
            recovery: false,
        }
    });
    let (seeded, _) = group.read_current_cut();
    let [first, second] = &tasks;
    let owner = replica(first.source.clone(), replication, scope);
    let wave = PrimaryRebalanceWave {
        id: ClusterEpoch::new(initial.epoch.value() + 1),
        scope: owner.repair_scope(),
        sync_backups: 1,
        tasks: tasks.to_vec(),
        completed: 0,
        cancelled: false,
    };
    let targets = targets_of(&wave);
    let (sink, mut incoming) = record_requests();
    let mut start = Box::pin(owner.start_primary_wave(&group.nodes[1], &sink, &targets));
    let read = next_packet(start.as_mut(), &mut incoming, 2, MessageType::MsgReadIndex).await;
    group.drain([read]);
    let start_packet = next_packet(start.as_mut(), &mut incoming, 2, MessageType::MsgPropose).await;
    group.apply([start_packet]);
    assert_eq!(start.await.unwrap(), wave);

    let (started, started_history) = group.read_current_cut();
    assert_no_placement_change(leader, &seeded, wave.id, 1, Some(&wave));
    assert_eq!(started.value_assignment(first.partition), None);
    assert_eq!(started.value_assignment(second.partition), None);
    let promotion = PartitionPromotion {
        partition: first.partition,
        old_epoch: wave.id,
        new_epoch: ClusterEpoch::new(wave.id.value() + 1),
        old_owner: first.source.clone(),
        new_owner: first.target.clone(),
        backups: vec![first.source.clone()],
        required: Some(started.value_prefixes[&first.partition]),
        wave: Some(wave.id),
    };
    // Keep the head, generations, replica set and certificate valid. Only the
    // proposal's expected epoch and its successor are stale.
    let stale = PartitionPromotion {
        old_epoch: initial.epoch,
        new_epoch: wave.id,
        ..promotion.clone()
    };
    leader.propose_value_promotion(stale.clone()).unwrap();
    group.apply(leader.take_outbound_messages());
    let (active, active_history) = group.read_current_cut();
    assert_eq!(
        active,
        RaftPartitionSnapshot {
            applied_index: started.applied_index + 1,
            commit_index: started.commit_index + 1,
            ..started
        }
    );
    assert_eq!(
        &active_history[..started_history.len()],
        started_history.as_slice()
    );
    assert_eq!(active_history.len(), started_history.len() + 1);
    let stale_envelope = active_history.last().unwrap();
    assert_eq!(
        stale_envelope.command,
        RaftMetadataCommand::PromoteValuePartition(stale.clone())
    );

    if compact {
        group.snapshot_index = active.applied_index;
        for node in &group.nodes {
            assert_eq!(
                node.compact_applied_log_to_snapshot().unwrap(),
                group.snapshot_index
            );
        }
    }
    let voter_path = group.directory.path().join("2");
    let isolated = tempfile::tempdir().unwrap();
    let copy_path = isolated.path().join("voter-2");
    drop(group.nodes.remove(1));
    copy_closed_store(&voter_path, &copy_path);
    let store = SledVoters::reopen_store(&voter_path);
    group.nodes.insert(
        1,
        DurableRaft::with_storage(SledVoters::config(2), store).unwrap(),
    );
    assert_eq!(
        group.read_current_cut(),
        (active.clone(), active_history.clone())
    );

    let leader = &group.nodes[0];
    leader.propose_value_promotion(promotion.clone()).unwrap();
    group.apply(leader.take_outbound_messages());
    let (promoted, history) = group.read_current_cut();
    let progressed = PrimaryRebalanceWave {
        completed: 1,
        ..wave
    };
    assert_eq!(progressed.head(), Some(second));
    let mut expected = RaftPartitionSnapshot {
        epoch: promotion.new_epoch,
        applied_index: active.applied_index + 1,
        commit_index: active.commit_index + 1,
        primary_rebalance: Some(progressed),
        ..active.clone()
    };
    expected
        .value_promotions
        .insert(first.partition, promotion.clone());
    assert_eq!(promoted, expected);
    let topology =
        PartitionTopology::from_snapshot(promoted.clone(), D2_PARTITION_COUNT, replication)
            .unwrap();
    let moved = topology.placement(first.partition).unwrap();
    assert_eq!(moved.primary, first.target);
    assert_eq!(moved.backups, vec![first.source.clone()]);
    let untouched = topology.placement(second.partition).unwrap();
    assert_eq!(untouched.primary, second.source);
    assert_eq!(untouched.backups, vec![second.target.clone()]);
    assert_eq!(
        promoted.value_prefixes.get(&first.partition).copied(),
        promotion.required
    );
    assert_eq!(history.len(), active_history.len() + 1);
    assert_eq!(&history[..active_history.len()], active_history.as_slice());
    let applied = history.last().unwrap();
    assert_eq!(
        applied.command,
        RaftMetadataCommand::PromoteValuePartition(promotion.clone())
    );
    assert_ne!(applied.command_id, stale_envelope.command_id);

    let mut persisted = Vec::new();
    assert_eq!(
        group.reopen_followers_inspecting(|_, store| {
            let entry = store.retained_entries().unwrap().pop().unwrap();
            assert_eq!(entry.index, promoted.applied_index);
            assert_eq!(entry.term, promoted.term);
            assert_eq!(entry.get_entry_type(), EntryType::EntryNormal);
            let heading = format!("v1|{}|w10e-promote|", applied.command_id);
            assert!(entry.data.starts_with(heading.as_bytes()));
            assert_eq!(
                RaftMetadataCommandEnvelope::decode(&entry.data).unwrap(),
                *applied
            );
            persisted.push(entry);
        }),
        promoted
    );
    let [entry, other]: [Entry; 2] = persisted.try_into().unwrap();
    assert_eq!(entry, other);

    let store = SledVoters::reopen_store(&copy_path);
    assert_eq!(
        store.snapshot(0, 2).unwrap().get_metadata().index,
        group.snapshot_index
    );
    let before_commit = store.initial_state().unwrap();
    assert_eq!(before_commit.hard_state.commit, active.commit_index);
    assert_eq!(store.applied_index().unwrap(), active.applied_index);
    assert_eq!(store.last_index().unwrap(), active.applied_index);
    store.append(std::slice::from_ref(&entry)).unwrap();
    drop(store);

    // The identical persisted entry has no effect until durable commit reaches it.
    let store = SledVoters::reopen_store(&copy_path);
    assert_eq!(
        store.initial_state().unwrap().hard_state,
        before_commit.hard_state
    );
    let uncommitted = DurableRaft::with_storage(SledVoters::config(2), store).unwrap();
    assert_eq!(uncommitted.snapshot().last_log_index, entry.index);
    assert_eq!(uncommitted.partition_snapshot().unwrap(), active);
    assert_eq!(uncommitted.command_envelopes(), active_history);
    drop(uncommitted);

    // Stage a precise durable commit/apply boundary on the closed follower's copy.
    let store = SledVoters::reopen_store(&copy_path);
    store.set_commit(entry.index).unwrap();
    drop(store);
    let store = SledVoters::reopen_store(&copy_path);
    let mut expected_hard_state = before_commit.hard_state;
    expected_hard_state.commit = entry.index;
    let staged = store.initial_state().unwrap();
    assert_eq!(staged.hard_state, expected_hard_state);
    assert_eq!(staged.conf_state, before_commit.conf_state);
    assert_eq!(store.applied_index().unwrap(), active.applied_index);
    assert_eq!(entry.index, active.applied_index + 1);
    assert_eq!(store.retained_entries().unwrap().last(), Some(&entry));

    let recovered = DurableRaft::with_storage(SledVoters::config(2), store).unwrap();
    assert_eq!(recovered.partition_snapshot().unwrap(), promoted);
    assert_eq!(recovered.command_envelopes(), history);
    for runtime in [&group.nodes[1], &group.nodes[2], &recovered] {
        check_duplicate(runtime, &promotion, applied);
        check_duplicate(runtime, &stale, stale_envelope);
    }
    drop(recovered);
    let store = SledVoters::reopen_store(&copy_path);
    assert_eq!(store.applied_index().unwrap(), entry.index);
    assert_eq!(store.last_index().unwrap(), entry.index);
    let reopened = DurableRaft::with_storage(SledVoters::config(2), store).unwrap();
    assert_eq!(reopened.partition_snapshot().unwrap(), promoted);
    assert_eq!(reopened.command_envelopes(), history);

    let exported = group.nodes[0].export_snapshot();
    assert_eq!(exported.applied_index, promoted.applied_index);
    assert_eq!(exported.commands, history);
    let imported = RaftMetadataRuntime::from_snapshot(exported.clone()).unwrap();
    assert_eq!(imported.export_snapshot(), exported);
    let imported_view = imported.partition_snapshot().unwrap();
    // The exported command history carries applied metadata. A single-node
    // importer has its own Raft term and commit progress.
    assert_eq!(
        imported_view,
        RaftPartitionSnapshot {
            term: imported.snapshot().term,
            commit_index: imported.snapshot().commit_index,
            ..promoted.clone()
        }
    );
    check_duplicate(&imported, &promotion, applied);
    check_duplicate(&imported, &stale, stale_envelope);

    eprintln!(
        "PLAN018 promotion_replay form={} snapshot_index={} stale_index={} \
         staged_applied={} staged_commit={} recovered_applied={} wave={} completed=1 next={} \
         prefix_version={} stale_effect=false duplicate_new_entry=false export_equal=true",
        if compact { "HCMETA01+tail" } else { "journal" },
        group.snapshot_index,
        active.applied_index,
        active.applied_index,
        entry.index,
        reopened.snapshot().applied_index,
        promotion.wave.unwrap().value(),
        second.partition.value(),
        promotion.required.unwrap().version
    );
    (promoted, history)
}

#[tokio::test(start_paused = true)]
async fn plan018_v1_promotion_replays_from_journal_snapshot_tail_and_export() {
    let journal = replay_promotion(false).await;
    let snapshot_tail = replay_promotion(true).await;
    assert_eq!(journal, snapshot_tail);
}
