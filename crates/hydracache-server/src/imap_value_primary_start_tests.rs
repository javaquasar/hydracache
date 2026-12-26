use hydracache::{ClusterGeneration, ClusterMember, ClusterNodeId, ClusterRole};

use super::*;

fn member(name: &str, generation: u64) -> PartitionMember {
    PartitionMember {
        node: ClusterNodeId::new(name),
        generation: ClusterGeneration::new(generation),
    }
}

fn wave() -> PrimaryRebalanceWave {
    PrimaryRebalanceWave {
        id: ClusterEpoch::new(4),
        scope: [42; 32],
        sync_backups: 1,
        tasks: (0..2)
            .map(|partition| PrimaryTransferTask {
                partition: PartitionId::new(partition),
                source: member("source", 1),
                target: member("target", 1),
                recovery: false,
            })
            .collect(),
        completed: 0,
        cancelled: false,
    }
}

fn snapshot(wave: &PrimaryRebalanceWave) -> RaftPartitionSnapshot {
    let task = &wave.tasks[0];
    RaftPartitionSnapshot {
        term: 1,
        epoch: wave.id,
        commit_index: 8,
        applied_index: 8,
        members: [&task.source, &task.target]
            .into_iter()
            .map(|member| ClusterMember {
                node_id: member.node.clone(),
                generation: member.generation,
                role: ClusterRole::Member,
                epoch: wave.id,
                endpoints: Default::default(),
                metadata: Default::default(),
            })
            .collect(),
        value_prefixes: wave
            .tasks
            .iter()
            .map(|task| {
                (
                    task.partition,
                    PartitionValuePrefix {
                        partition: task.partition,
                        epoch: ClusterEpoch::new(3),
                        version: 1,
                        previous: [0; 32],
                        digest: [1; 32],
                    },
                )
            })
            .collect(),
        value_promotions: Default::default(),
        value_repairs: Default::default(),
        primary_rebalance: Some(wave.clone()),
    }
}

fn current_placement(
    snapshot: &RaftPartitionSnapshot,
    wave: &PrimaryRebalanceWave,
    partition: PartitionId,
) -> Option<PartitionPlacement> {
    let (index, task) = wave
        .tasks
        .iter()
        .enumerate()
        .find(|(_, task)| task.partition == partition)?;
    let (primary, backup) = if index < wave.completed {
        (&task.target, &task.source)
    } else {
        (&task.source, &task.target)
    };
    Some(PartitionPlacement {
        partition,
        epoch: snapshot.epoch,
        primary: primary.clone(),
        backups: vec![backup.clone()],
    })
}

fn submitted_result(
    snapshot: &RaftPartitionSnapshot,
    expected: &PrimaryRebalanceWave,
) -> Option<CacheResult<PrimaryRebalanceWave>> {
    submitted_start_result(
        snapshot,
        expected.id,
        expected.scope,
        expected.sync_backups,
        &expected.tasks,
        |partition, _| current_placement(snapshot, snapshot.primary_rebalance.as_ref()?, partition),
    )
}

fn assert_repair_refusal(result: Option<CacheResult<PrimaryRebalanceWave>>, reason: &str) {
    match (result, repair_error(reason)) {
        (Some(Err(CacheError::Backend(actual))), CacheError::Backend(expected)) => {
            assert_eq!(actual, expected);
        }
        (actual, expected) => panic!("expected {expected:?}, got {actual:?}"),
    }
}

fn request(targets: &[(PartitionId, PartitionMember)], recovery: bool) -> PrimaryWaveRequest<'_> {
    PrimaryWaveRequest {
        targets,
        epoch: None,
        recovery,
        #[cfg(feature = "od7-read-trace")]
        origin: "manual_start",
    }
}

#[test]
fn plan016_existing_start_checks_order_scope_profile_target_generation_and_mode() {
    let mut wave = wave();
    let targets: Vec<_> = wave
        .tasks
        .iter()
        .map(|task| (task.partition, task.target.clone()))
        .collect();
    let same = request(&targets[..], false);
    assert!(matches_start_targets(&wave, wave.scope, 1, &same));
    assert!(!matches_start_targets(&wave, [0; 32], 1, &same));
    assert!(!matches_start_targets(&wave, wave.scope, 2, &same));
    assert!(!matches_start_targets(
        &wave,
        wave.scope,
        1,
        &request(&targets[..1], false)
    ));
    assert!(!matches_start_targets(
        &wave,
        wave.scope,
        1,
        &request(&targets, true)
    ));

    let mut other_targets = targets.clone();
    other_targets.swap(0, 1);
    assert!(!matches_start_targets(
        &wave,
        wave.scope,
        1,
        &request(&other_targets, false)
    ));
    let mut restarted_target = targets.clone();
    restarted_target[1].1.generation = ClusterGeneration::new(2);
    assert!(!matches_start_targets(
        &wave,
        wave.scope,
        1,
        &request(&restarted_target, false)
    ));
    wave.cancelled = true;
    assert!(!matches_start_targets(&wave, wave.scope, 1, &same));
}

#[test]
fn plan016_submitted_start_checks_all_immutable_fields_at_the_same_id() {
    let expected = wave();
    let mut view = snapshot(&expected);
    let mutations: [fn(&mut PrimaryRebalanceWave); 8] = [
        |wave| wave.scope = [0; 32],
        |wave| wave.sync_backups = 2,
        |wave| wave.tasks.swap(0, 1),
        |wave| {
            wave.tasks.pop();
        },
        |wave| wave.tasks[1].partition = PartitionId::new(3),
        |wave| wave.tasks[1].source.generation = ClusterGeneration::new(2),
        |wave| wave.tasks[1].target.generation = ClusterGeneration::new(2),
        |wave| wave.tasks[1].recovery = true,
    ];

    assert_eq!(
        submitted_result(&view, &expected).unwrap().unwrap(),
        expected
    );
    for mutate in mutations {
        let mut changed = expected.clone();
        mutate(&mut changed);
        view.primary_rebalance = Some(changed);
        assert_repair_refusal(
            submitted_result(&view, &expected),
            "primary wave conflicts with the requested tasks",
        );
    }
}

#[test]
fn plan016_submitted_start_distinguishes_cancellation_and_supersession_from_waiting() {
    let expected = wave();
    let mut view = snapshot(&expected);
    view.commit_index += 1;
    assert!(submitted_result(&view, &expected).is_none());
    view.applied_index = view.commit_index;

    let mut cancelled = expected.clone();
    cancelled.cancelled = true;
    view.primary_rebalance = Some(cancelled.clone());
    assert_repair_refusal(
        submitted_result(&view, &expected),
        "primary wave was cancelled",
    );
    cancelled.tasks[0].target = member("other-target", 1);
    view.primary_rebalance = Some(cancelled);
    assert_repair_refusal(
        submitted_result(&view, &expected),
        "primary wave conflicts with the requested tasks",
    );

    view.primary_rebalance = None;
    assert_repair_refusal(
        submitted_result(&view, &expected),
        "primary wave start epoch was superseded",
    );
    view.epoch = ClusterEpoch::new(3);
    assert!(submitted_result(&view, &expected).is_none());

    let mut replacement = expected.clone();
    replacement.id = ClusterEpoch::new(5);
    view.epoch = replacement.id;
    view.primary_rebalance = Some(replacement);
    assert_repair_refusal(
        submitted_result(&view, &expected),
        "primary wave start epoch was superseded",
    );
}

#[test]
fn plan016_progress_checks_the_promoted_prefix_and_the_pending_suffix() {
    let expected = wave();
    let mut applied = expected.clone();
    applied.completed = 1;
    let mut view = snapshot(&applied);
    view.epoch = ClusterEpoch::new(5);
    let done = &applied.tasks[0];
    let pending = &applied.tasks[1];
    let promotion = PartitionPromotion {
        partition: done.partition,
        old_epoch: applied.id,
        new_epoch: view.epoch,
        old_owner: done.source.clone(),
        new_owner: done.target.clone(),
        backups: vec![done.source.clone()],
        required: view.value_prefixes.get(&done.partition).copied(),
        wave: Some(applied.id),
    };

    assert_repair_refusal(
        submitted_result(&view, &expected),
        "primary wave placement changed",
    );
    view.value_promotions.insert(done.partition, promotion);
    assert_eq!(
        submitted_result(&view, &expected).unwrap().unwrap(),
        applied
    );

    assert!(!current_start_placements(
        &view,
        &applied,
        |partition, _| {
            let mut current = current_placement(&view, &applied, partition)?;
            if partition == pending.partition {
                current.primary.generation = ClusterGeneration::new(2);
            }
            Some(current)
        }
    ));
    view.members[1].generation = ClusterGeneration::new(2);
    assert_repair_refusal(
        submitted_result(&view, &expected),
        "primary wave placement changed",
    );
    view.members[1].generation = ClusterGeneration::new(1);

    applied.completed = applied.tasks.len();
    view.epoch = ClusterEpoch::new(6);
    view.value_promotions.clear();
    view.primary_rebalance = Some(applied.clone());
    assert_eq!(
        submitted_result(&view, &expected).unwrap().unwrap(),
        applied
    );
    assert!(!current_start_placements(
        &view,
        &applied,
        |partition, _| {
            let mut current = current_placement(&view, &applied, partition)?;
            current.primary.generation = ClusterGeneration::new(2);
            Some(current)
        }
    ));
}

#[test]
fn plan016_recovery_can_match_a_pinned_unavailable_source_and_exact_backup() {
    let mut wave = wave();
    for task in &mut wave.tasks {
        task.recovery = true;
    }
    let mut view = snapshot(&wave);
    view.members.remove(0);
    assert!(current_start_placements(
        &view,
        &wave,
        |partition, recovery| {
            assert!(recovery);
            current_placement(&view, &wave, partition)
        }
    ));
    assert!(!current_start_placements(
        &view,
        &wave,
        |partition, recovery| {
            assert!(recovery);
            let mut current = current_placement(&view, &wave, partition)?;
            current.backups[0].generation = ClusterGeneration::new(2);
            Some(current)
        }
    ));
}
