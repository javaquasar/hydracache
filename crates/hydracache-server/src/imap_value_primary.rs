//! Primary movements sequenced by the head of a committed Raft wave.

use hydracache::{PrimaryRebalanceCommand, PrimaryRebalanceWave, PrimaryTransferTask};
#[cfg(feature = "od7-read-trace")]
use hydracache_cluster_raft::od7_epoch_trace::with_origin;
use hydracache_cluster_raft::{RaftPrimaryCancelProposal, RaftReadIndexError};

use super::primary_policy::{OrphanSourceActivity, OrphanWindow};
use super::repair_owner::acquire_writer;
use super::*;
use crate::imap_value_repair::{BackupTransfer, FINAL_CUT_WAIT};

#[cfg(test)]
#[path = "imap_value_primary_start_tests.rs"]
mod start_tests;

#[cfg(test)]
tokio::task_local! {
    pub(super) static PAUSE_ORPHAN_AFTER_PROOF: (
        std::sync::Arc<tokio::sync::Notify>,
        std::sync::Arc<tokio::sync::Notify>,
    );
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum ObservedCancelOutcome {
    EvidenceLost,
    NoReadIndex,
    ProofExpired,
    Applied,
    Unknown,
}

impl ObservedCancelOutcome {
    fn diagnostic(self) -> &'static str {
        match self {
            Self::EvidenceLost => "stale",
            Self::NoReadIndex => "no_read_index",
            Self::ProofExpired => "proof_expired",
            Self::Applied => "applied",
            Self::Unknown => "unknown",
        }
    }
}

enum StartDecision {
    Existing(PrimaryRebalanceWave),
    Submit {
        id: ClusterEpoch,
        tasks: Vec<PrimaryTransferTask>,
    },
}

pub(super) struct PrimaryWaveRequest<'a> {
    pub targets: &'a [(PartitionId, PartitionMember)],
    pub epoch: Option<ClusterEpoch>,
    pub recovery: bool,
    #[cfg(feature = "od7-read-trace")]
    pub origin: &'static str,
}

impl ValueReplica {
    pub(crate) async fn start_primary_wave<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        sink: &Arc<dyn RaftMessageSink>,
        targets: &[(PartitionId, PartitionMember)],
    ) -> CacheResult<PrimaryRebalanceWave> {
        self.submit_primary_wave(
            raft,
            sink,
            PrimaryWaveRequest {
                targets,
                epoch: None,
                recovery: false,
                #[cfg(feature = "od7-read-trace")]
                origin: "manual_start",
            },
        )
        .await
    }

    pub(super) async fn submit_primary_wave<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        sink: &Arc<dyn RaftMessageSink>,
        request: PrimaryWaveRequest<'_>,
    ) -> CacheResult<PrimaryRebalanceWave> {
        let targets = request.targets;
        if targets.is_empty()
            || targets.len() > PrimaryRebalanceWave::MAX_TASKS
            || !(1..=2).contains(&self.replication.sync_backups)
        {
            return Err(repair_error("primary wave size is outside its bounds"));
        }
        let scope = self.repair_scope();
        let sync_backups = self.replication.sync_backups;
        let deadline = Instant::now() + WRITE_WAIT;
        let proof = request_read_index(raft, sink, deadline)
            .await
            .map_err(|_| repair_error("no authority to start the primary wave"))?;
        let operation = proof
            .with_snapshot(|snapshot, _| {
                if !self.roster_compatible(&snapshot) {
                    return Err(repair_error("primary wave value generation mismatch"));
                }
                if request.epoch.is_some_and(|epoch| epoch != snapshot.epoch) {
                    return Err(repair_error("primary selection epoch changed"));
                }
                if let Some(wave) = snapshot.primary_rebalance.as_ref() {
                    if matches_start_targets(wave, scope, sync_backups, &request)
                        && current_start_placements(&snapshot, wave, |partition, recovery| {
                            self.primary_placement(&snapshot, partition, recovery)
                        })
                    {
                        return Ok(StartDecision::Existing(wave.clone()));
                    }
                    if wave.head().is_some() {
                        return Err(repair_error("another primary wave is active"));
                    }
                }
                let mut seen = std::collections::BTreeSet::new();
                let tasks = targets
                    .iter()
                    .map(|(partition, target)| {
                        let placement = self
                            .primary_placement(&snapshot, *partition, request.recovery)
                            .ok_or_else(|| repair_error("primary wave has no applied placement"))?;
                        if !seen.insert(*partition)
                            || !snapshot.value_prefixes.contains_key(partition)
                            || placement.primary.node == target.node
                            || !admitted(&snapshot, target)
                            || (request.recovery
                                && (sync_backups != 1 || !placement.backups.contains(target)))
                        {
                            return Err(repair_error(
                                "primary wave target is invalid or duplicated",
                            ));
                        }
                        Ok(PrimaryTransferTask {
                            partition: *partition,
                            source: placement.primary,
                            target: target.clone(),
                            recovery: request.recovery,
                        })
                    })
                    .collect::<CacheResult<Vec<_>>>()?;
                Ok(StartDecision::Submit {
                    id: next_epoch(snapshot.epoch)?,
                    tasks,
                })
            })
            .map_err(|_| repair_error("primary wave proof was fenced"))??;
        let (id, tasks) = match operation {
            StartDecision::Submit { id, tasks } => (id, tasks),
            StartDecision::Existing(existing) => return Ok(existing),
        };
        let command = PrimaryRebalanceCommand::Start {
            id,
            scope,
            sync_backups,
            tasks: tasks.clone(),
        };
        let propose = || raft.propose_primary_rebalance(command);
        #[cfg(feature = "od7-read-trace")]
        let propose = || with_origin(request.origin, propose);
        propose()?;
        // A leader can commit a Start before the HTTP send returns. Keep
        // observing the local decision while the original batch is sent.
        let sends = send_wave_batch(raft, sink, deadline);
        wait_for_wave(raft, deadline, sends, |snapshot| {
            submitted_start_result(
                &snapshot,
                id,
                scope,
                sync_backups,
                &tasks,
                |partition, recovery| self.primary_placement(&snapshot, partition, recovery),
            )
        })
        .await
    }

    pub(crate) async fn cancel_primary_wave<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        sink: &Arc<dyn RaftMessageSink>,
        id: ClusterEpoch,
    ) -> CacheResult<PrimaryRebalanceWave> {
        let deadline = Instant::now() + WRITE_WAIT;
        let proof = request_read_index(raft, sink, deadline)
            .await
            .map_err(|_| repair_error("no authority to cancel the primary wave"))?;
        let (wave, epoch) = proof
            .with_snapshot(|snapshot, _| {
                snapshot
                    .primary_rebalance
                    .as_ref()
                    .filter(|wave| wave.id == id && wave.scope == self.repair_scope())
                    .map(|wave| (wave.clone(), snapshot.epoch))
                    .ok_or_else(|| repair_error("primary wave is unknown to this scope"))
            })
            .map_err(|_| repair_error("primary wave proof was fenced"))??;
        if wave.head().is_none() {
            return Ok(wave);
        }
        let command = PrimaryRebalanceCommand::Cancel {
            id,
            at_epoch: epoch,
        };
        let propose = || raft.propose_primary_rebalance(command);
        #[cfg(feature = "od7-read-trace")]
        let propose = || with_origin("manual_cancel", propose);
        propose()?;
        let _ = timeout_at(
            deadline,
            send_raft_messages_with_diagnostics(sink, raft.take_outbound_messages(), None),
        )
        .await
        .map_err(|_| repair_error("primary wave decision timed out"))?;
        wait_for_wave(raft, deadline, tokio::task::JoinSet::new(), |snapshot| {
            snapshot
                .primary_rebalance
                .filter(|wave| wave.id == id && wave.head().is_none())
                .map(Ok)
        })
        .await
    }

    pub(super) async fn cancel_observed_primary<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        sink: &Arc<dyn RaftMessageSink>,
        observed: &OrphanWindow,
        activity: &OrphanSourceActivity,
        report: bool,
        still_eligible: impl Fn() -> bool,
    ) -> ObservedCancelOutcome {
        let expected = &observed.head;
        let task = expected.task();
        let log = |result: &str| {
            if !report && result != "applied" {
                return;
            }
            eprintln!(
                "HC_PRIMARY_AUTO_CANCEL result={result} reason={} wave={} partition={} source_generation={} completed={} epoch={} term={}",
                expected.reason(), expected.wave.id.value(), task.partition.value(),
                task.source.generation.value(), expected.wave.completed,
                expected.placement.epoch.value(), expected.term,
            );
        };
        let finish = |outcome: ObservedCancelOutcome| {
            log(outcome.diagnostic());
            outcome
        };
        let matches = |snapshot: &RaftPartitionSnapshot| {
            self.orphan_head(snapshot).as_ref() == Some(expected) && still_eligible()
        };
        let source_allows_cancel =
            || !expected.source_admitted || activity.response_count() == observed.responses;
        let deadline = Instant::now() + WRITE_WAIT;
        let Ok(proof) = request_read_index(raft, sink, deadline).await else {
            let unchanged = raft.leader_active_primary_wave_snapshot().is_some_and(
                |(snapshot, configuration_index)| {
                    configuration_index == observed.configuration_index
                        && matches(&snapshot)
                        && source_allows_cancel()
                },
            );
            return finish(if unchanged {
                ObservedCancelOutcome::NoReadIndex
            } else {
                ObservedCancelOutcome::EvidenceLost
            });
        };
        #[cfg(test)]
        if let Ok((reached, release)) = PAUSE_ORPHAN_AFTER_PROOF.try_with(Clone::clone) {
            reached.notify_one();
            release.notified().await;
        }
        let propose = || {
            proof.cancel_primary_wave_if(
                expected.wave.id,
                observed.configuration_index,
                deadline,
                matches,
                source_allows_cancel,
            )
        };
        #[cfg(feature = "od7-read-trace")]
        let propose = || with_origin("auto_cancel", propose);
        match propose() {
            Ok(RaftPrimaryCancelProposal::Submitted) => log("proposed"),
            Ok(RaftPrimaryCancelProposal::Stale) | Err(RaftReadIndexError::Unavailable) => {
                return finish(ObservedCancelOutcome::EvidenceLost);
            }
            Ok(RaftPrimaryCancelProposal::Expired) => {
                return finish(ObservedCancelOutcome::ProofExpired);
            }
            Err(_) => return finish(ObservedCancelOutcome::Unknown),
        }
        let classify = |snapshot: RaftPartitionSnapshot| {
            if snapshot.applied_index != snapshot.commit_index {
                return None;
            }
            let mut cancelled = expected.wave.clone();
            cancelled.cancelled = true;
            if snapshot.primary_rebalance.as_ref() == Some(&cancelled) {
                return Some(Ok(cancelled));
            }
            let current = snapshot.primary_rebalance.as_ref()?;
            // A successor wave can already have replaced the terminal record.
            // Only a terminal record for this wave proves that Cancel applied.
            (current.id == expected.wave.id
                && (snapshot.epoch != expected.placement.epoch || current != &expected.wave))
                .then(|| Err(repair_error("observed primary wave changed")))
        };
        let result = wait_for_wave(
            raft,
            deadline,
            send_wave_batch(raft, sink, deadline),
            classify,
        )
        .await;
        // A send may time out even after the decision is applied locally.
        let applied = raft.partition_snapshot().and_then(classify);
        finish(match (result, applied) {
            (Ok(_), _) | (_, Some(Ok(_))) => ObservedCancelOutcome::Applied,
            (_, Some(Err(_))) => ObservedCancelOutcome::EvidenceLost,
            _ => ObservedCancelOutcome::Unknown,
        })
    }

    pub(crate) async fn drive_primary_wave<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        sink: &Arc<dyn RaftMessageSink>,
        transport: &dyn ReplicaTransport,
    ) -> CacheResult<()> {
        self.drive_primary_wave_step(
            raft,
            sink,
            transport,
            #[cfg(feature = "plan026-process-test")]
            true,
        )
        .await
    }

    pub(crate) async fn drive_primary_wave_step<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        sink: &Arc<dyn RaftMessageSink>,
        transport: &dyn ReplicaTransport,
        #[cfg(feature = "plan026-process-test")] allow_handoff: bool,
    ) -> CacheResult<()> {
        let Some(snapshot) = raft.partition_snapshot() else {
            return Ok(());
        };
        if snapshot.applied_index != snapshot.commit_index {
            return Ok(());
        }
        let Some(wave) = snapshot.primary_rebalance.as_ref().filter(|wave| {
            wave.scope == self.repair_scope() && wave.sync_backups == self.replication.sync_backups
        }) else {
            return Ok(());
        };
        let Some(task) = wave.head().filter(|task| {
            if task.recovery {
                task.target == self.local
            } else {
                task.source == self.local
            }
        }) else {
            return Ok(());
        };
        let Some(placement) = self.primary_placement(&snapshot, task.partition, task.recovery)
        else {
            return Ok(());
        };
        if placement.primary != task.source || !admitted(&snapshot, &task.target) {
            return Ok(());
        }
        if !placement.backups.contains(&task.target) {
            if task.recovery {
                return Err(repair_error(
                    "recovery requires an existing synchronous backup",
                ));
            }
            let probe = self.candidate_probe(task.target.clone(), snapshot.epoch);
            if timeout_at(
                Instant::now() + Duration::from_millis(600),
                transport.check_candidate(probe.clone()),
            )
            .await
            .ok()
            .and_then(Result::ok)
                != Some(probe)
            {
                return Err(repair_error("primary destination is unavailable"));
            }
            let replaced =
                placement.backups.last().cloned().ok_or_else(|| {
                    repair_error("primary movement requires a synchronous backup")
                })?;
            self.transfer_backup(
                raft,
                sink,
                transport,
                BackupTransfer {
                    partition: task.partition,
                    replaced,
                    target: task.target.clone(),
                    wave: Some(wave.id),
                },
            )
            .await?;
        }
        #[cfg(feature = "plan026-process-test")]
        if !allow_handoff {
            return Ok(());
        }
        self.handoff_primary(raft, sink, transport, wave.id, task)
            .await?;
        if let Some(operations) = &self.operations {
            operations.counters.handoffs.fetch_add(1, Ordering::Relaxed);
        }
        Ok(())
    }

    pub(super) fn primary_placement(
        &self,
        snapshot: &RaftPartitionSnapshot,
        partition: PartitionId,
        recovery: bool,
    ) -> Option<PartitionPlacement> {
        if recovery && snapshot.applied_index == snapshot.commit_index {
            if let Some((primary, backups)) = snapshot.value_assignment(partition) {
                if backups.len() == self.replication.sync_backups {
                    return Some(PartitionPlacement {
                        partition,
                        epoch: snapshot.epoch,
                        primary,
                        backups,
                    });
                }
            }
        }
        self.placement(snapshot, partition)
    }

    async fn handoff_primary<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        sink: &Arc<dyn RaftMessageSink>,
        transport: &dyn ReplicaTransport,
        wave: ClusterEpoch,
        task: &PrimaryTransferTask,
    ) -> CacheResult<()> {
        let lane = self
            .lane(task.partition)
            .ok_or_else(|| repair_error("unknown primary partition"))?;
        let _writer = acquire_writer(lane, Instant::now() + WRITE_WAIT).await?;
        let deadline = Instant::now() + FINAL_CUT_WAIT;
        let proof = request_read_index(raft, sink, deadline)
            .await
            .map_err(|_| repair_error("source has no authority for primary handoff"))?;
        let plan = {
            let _storage = lane
                .storage
                .try_lock()
                .map_err(|_| repair_error("primary lane busy"))?;
            proof
                .with_snapshot(|snapshot, _| {
                    if !current_task(&snapshot, wave, task) {
                        return Err(repair_error("primary wave head changed"));
                    }
                    let mut placement = self
                        .primary_placement(&snapshot, task.partition, task.recovery)
                        .filter(|placement| placement.primary == task.source)
                        .ok_or_else(|| repair_error("primary ownership changed"))?;
                    let slot = placement
                        .backups
                        .iter_mut()
                        .find(|member| **member == task.target)
                        .ok_or_else(|| repair_error("primary destination has not been seeded"))?;
                    *slot = task.source.clone();
                    if !placement.backups.iter().all(|backup| {
                        admitted(&snapshot, backup) || (task.recovery && backup == &task.source)
                    }) || !admitted(&snapshot, &task.target)
                    {
                        return Err(repair_error("primary handoff generation changed"));
                    }
                    let required = snapshot.value_prefixes.get(&task.partition).copied();
                    if required.is_none() || !self.journal.load(task.partition)?.covers(required) {
                        return Err(repair_error(
                            "handoff executor does not hold the final certified prefix",
                        ));
                    }
                    Ok(PartitionPromotion {
                        partition: task.partition,
                        old_epoch: snapshot.epoch,
                        new_epoch: next_epoch(snapshot.epoch)?,
                        old_owner: task.source.clone(),
                        new_owner: task.target.clone(),
                        backups: placement.backups,
                        required,
                        wave: Some(wave),
                    })
                })
                .map_err(|_| repair_error("primary handoff proof was fenced"))??
        };
        timeout_at(deadline, async {
            let probe = ReplicaPrefix {
                target: task.target.clone(),
                epoch: plan.old_epoch,
                partition: task.partition,
                required: plan.required,
                wave: Some(wave),
            };
            if !task.recovery && transport.probe(probe.clone()).await? != probe {
                return Err(repair_error(
                    "primary destination did not prove the final prefix",
                ));
            }
            if raft.with_applied_partition_snapshot(|snapshot| {
                snapshot.epoch == plan.old_epoch
                    && current_task(&snapshot, wave, task)
                    && snapshot.value_prefixes.get(&task.partition).copied() == plan.required
            }) != Some(true)
            {
                return Err(repair_error(
                    "primary handoff changed after the prefix proof",
                ));
            }
            let propose = || raft.propose_value_promotion(plan.clone());
            #[cfg(feature = "od7-read-trace")]
            let propose = || with_origin("wave_promote", propose);
            propose()?;
            let _ = send_raft_messages_with_diagnostics(sink, raft.take_outbound_messages(), None)
                .await;
            loop {
                let snapshot = raft
                    .partition_snapshot()
                    .ok_or_else(|| repair_error("primary handoff view lost"))?;
                if snapshot.value_promotions.get(&task.partition) == Some(&plan) {
                    return Ok(());
                }
                if snapshot.epoch != plan.old_epoch || !current_task(&snapshot, wave, task) {
                    return Err(repair_error("primary handoff was fenced"));
                }
                sleep(Duration::from_millis(5)).await;
            }
        })
        .await
        .map_err(|_| repair_error("final primary handoff timed out"))?
    }
}

fn matches_start_targets(
    wave: &PrimaryRebalanceWave,
    scope: [u8; 32],
    sync_backups: usize,
    request: &PrimaryWaveRequest<'_>,
) -> bool {
    !wave.cancelled
        && wave.scope == scope
        && wave.sync_backups == sync_backups
        && wave.tasks.len() == request.targets.len()
        && wave
            .tasks
            .iter()
            .zip(request.targets)
            .all(|(task, (partition, target))| {
                task.partition == *partition
                    && task.target == *target
                    && task.recovery == request.recovery
            })
}

fn current_start_placements(
    snapshot: &RaftPartitionSnapshot,
    wave: &PrimaryRebalanceWave,
    mut placement: impl FnMut(PartitionId, bool) -> Option<PartitionPlacement>,
) -> bool {
    wave.completed <= wave.tasks.len()
        && wave.tasks.iter().enumerate().all(|(index, task)| {
            let completed = index < wave.completed;
            let recovery = !completed && task.recovery;
            let Some(current) = placement(task.partition, recovery) else {
                return false;
            };
            if completed {
                // While a wave is ongoing, its completed tasks are still witnessed by
                // their promotions. A finished wave can outlive those records.
                return current.primary == task.target
                    && (wave.completed == wave.tasks.len()
                        || snapshot.value_promotions.get(&task.partition).is_some_and(
                            |promotion| {
                                promotion.wave == Some(wave.id)
                                    && promotion.old_owner == task.source
                                    && promotion.new_owner == task.target
                            },
                        ));
            }
            current.primary == task.source
                && snapshot.value_prefixes.contains_key(&task.partition)
                && admitted(snapshot, &task.target)
                && (!recovery || current.backups.contains(&task.target))
        })
}

fn submitted_start_result(
    snapshot: &RaftPartitionSnapshot,
    id: ClusterEpoch,
    scope: [u8; 32],
    sync_backups: usize,
    tasks: &[PrimaryTransferTask],
    placement: impl FnMut(PartitionId, bool) -> Option<PartitionPlacement>,
) -> Option<CacheResult<PrimaryRebalanceWave>> {
    let Some(wave) = snapshot
        .primary_rebalance
        .as_ref()
        .filter(|wave| wave.id == id)
    else {
        // A Start can only apply as the immediate successor of the applied epoch.
        return (snapshot.epoch >= id)
            .then(|| Err(repair_error("primary wave start epoch was superseded")));
    };
    if wave.scope != scope || wave.sync_backups != sync_backups || wave.tasks.as_slice() != tasks {
        return Some(Err(repair_error(
            "primary wave conflicts with the requested tasks",
        )));
    }
    if wave.cancelled {
        return Some(Err(repair_error("primary wave was cancelled")));
    }
    if snapshot.applied_index != snapshot.commit_index {
        return None;
    }
    Some(if current_start_placements(snapshot, wave, placement) {
        Ok(wave.clone())
    } else {
        Err(repair_error("primary wave placement changed"))
    })
}

fn current_task(
    snapshot: &RaftPartitionSnapshot,
    id: ClusterEpoch,
    expected: &PrimaryTransferTask,
) -> bool {
    snapshot
        .primary_rebalance
        .as_ref()
        .is_some_and(|wave| wave.id == id && wave.head() == Some(expected))
}

fn next_epoch(epoch: ClusterEpoch) -> CacheResult<ClusterEpoch> {
    epoch
        .value()
        .checked_add(1)
        .map(ClusterEpoch::new)
        .ok_or_else(|| repair_error("epoch exhausted"))
}

fn send_wave_batch<S: RaftLogStore>(
    raft: &RaftMetadataRuntime<S>,
    sink: &Arc<dyn RaftMessageSink>,
    deadline: Instant,
) -> tokio::task::JoinSet<()> {
    let messages = raft.take_outbound_messages();
    let mut sends = tokio::task::JoinSet::new();
    if !messages.is_empty() {
        let sink = Arc::clone(sink);
        sends.spawn(async move {
            let _ = timeout_at(
                deadline,
                send_raft_messages_with_diagnostics(&sink, messages, None),
            )
            .await;
        });
    }
    sends
}

async fn wait_for_wave<S: RaftLogStore>(
    raft: &RaftMetadataRuntime<S>,
    deadline: Instant,
    mut sends: tokio::task::JoinSet<()>,
    decide: impl Fn(RaftPartitionSnapshot) -> Option<CacheResult<PrimaryRebalanceWave>>,
) -> CacheResult<PrimaryRebalanceWave> {
    timeout_at(deadline, async {
        loop {
            if Instant::now() >= deadline {
                return Err(repair_error("primary wave decision timed out"));
            }
            if let Some(result) = raft.partition_snapshot().and_then(&decide) {
                // Publication is terminal. Do not truncate unrelated Raft
                // traffic in the same batch. Its original deadline still
                // applies. Cancellation before a decision drops the set.
                sends.detach_all();
                return result;
            }
            tokio::select! {
                _ = sends.join_next(), if !sends.is_empty() => {},
                _ = sleep(Duration::from_millis(5)) => {},
            }
        }
    })
    .await
    .map_err(|_| repair_error("primary wave decision timed out"))?
}
