//! Scope-bound primary placement policy for a planned drain and RF2 recovery.

use std::collections::{BTreeMap, BTreeSet};

use hydracache::{ClusterNodeId, PrimaryRebalanceWave, PrimaryTransferTask};
use hydracache_cluster_chitchat::GenerationDeath;

use super::primary::{ObservedCancelOutcome, PrimaryWaveRequest};
use super::rebalance::candidate_ready;
use super::*;
use crate::imap_value_journal::CertifiedCoverage;

const PRIMARY_PROBES: usize = 16;
const SELECTION_WAIT: Duration = Duration::from_secs(6);
const ORPHAN_WINDOW: Duration = Duration::from_secs(30);

#[derive(Debug, Default)]
pub(crate) struct OrphanSourceActivity {
    active_version: AtomicU64,
    state: Mutex<OrphanSourceWatch>,
}

#[derive(Debug, Default)]
struct OrphanSourceWatch {
    version: u64,
    source: Option<(u64, u64)>,
    responses: u64,
}

impl OrphanSourceActivity {
    pub(crate) fn record_ack(&self, raft_id: u64, term: u64) {
        // Bind the reply to the watch active before waiting for its mutex.
        let version = self.active_version.load(Ordering::Acquire);
        if version != 0 {
            self.record_watched_ack(version, raft_id, term);
        }
    }

    fn record_watched_ack(&self, version: u64, raft_id: u64, term: u64) {
        let mut state = self.state.lock().expect("orphan source watch poisoned");
        if version == state.version
            && state
                .source
                .is_some_and(|(source_id, source_term)| source_id == raft_id && term >= source_term)
        {
            state.responses += 1;
        }
    }

    fn watch(&self, raft_id: u64, term: u64) -> u64 {
        let mut state = self.state.lock().expect("orphan source watch poisoned");
        state.version += 1;
        state.source = Some((raft_id, term));
        self.active_version.store(state.version, Ordering::Release);
        state.responses
    }

    fn clear(&self) {
        let mut state = self.state.lock().expect("orphan source watch poisoned");
        state.source = None;
        self.active_version.store(0, Ordering::Release);
    }

    pub(super) fn response_count(&self) -> u64 {
        self.state
            .lock()
            .expect("orphan source watch poisoned")
            .responses
    }

    #[cfg(test)]
    pub(super) fn defer_ack(&self, raft_id: u64, term: u64) -> impl FnOnce() + '_ {
        let version = self.active_version.load(Ordering::Acquire);
        assert_ne!(version, 0, "an orphan source must be watched");
        move || self.record_watched_ack(version, raft_id, term)
    }
}

#[cfg_attr(test, derive(Clone))]
#[derive(Debug, PartialEq, Eq)]
pub(super) struct OrphanHead {
    pub(super) wave: PrimaryRebalanceWave,
    pub(super) placement: PartitionPlacement,
    pub(super) term: u64,
    pub(super) source_admitted: bool,
}

impl OrphanHead {
    pub(super) fn task(&self) -> &PrimaryTransferTask {
        self.wave.head().expect("observed wave has a head")
    }

    pub(super) fn reason(&self) -> &'static str {
        if self.source_admitted {
            "source_dead"
        } else {
            "source_no_longer_admitted"
        }
    }
}

#[derive(Default)]
pub(crate) struct OrphanObservation(Option<OrphanWindow>);

impl OrphanObservation {
    fn clear(&mut self, activity: &OrphanSourceActivity) {
        if self.0.take().is_some() {
            activity.clear();
        }
    }
}

#[cfg(test)]
impl OrphanObservation {
    pub(super) fn window(&self) -> Option<&OrphanWindow> {
        self.0.as_ref()
    }
}

#[cfg_attr(test, derive(Clone))]
pub(super) struct OrphanWindow {
    pub(super) head: OrphanHead,
    pub(super) configuration_index: u64,
    death: Option<GenerationDeath>,
    pub(super) responses: u64,
    first_seen: Instant,
    last_report: Option<Instant>,
}

impl ValueReplica {
    pub(super) fn orphan_head(&self, snapshot: &RaftPartitionSnapshot) -> Option<OrphanHead> {
        let wave = snapshot.primary_rebalance.as_ref()?;
        let task = wave.head()?;
        let ops = self.operations.as_ref()?;
        if self.replication.replication_factor != 2
            || self.replication.sync_backups != 1
            || snapshot.applied_index != snapshot.commit_index
            || ops.is_draining()
            || !admitted(snapshot, &self.local)
            || !self.roster_compatible(snapshot)
        {
            return None;
        }
        if wave.scope != self.repair_scope()
            || wave.sync_backups != 1
            || task.recovery
            || task.source == self.local
        {
            return None;
        }
        let source_admitted = admitted(snapshot, &task.source);
        let target_admitted = admitted(snapshot, &task.target);
        // If either planned generation has departed, use the saved assignment.
        // A planned destination is separate from the active backup slot.
        let placement = if source_admitted && target_admitted {
            self.primary_placement(snapshot, task.partition, false)?
        } else {
            let (primary, backups) = snapshot.value_assignment(task.partition)?;
            PartitionPlacement {
                partition: task.partition,
                epoch: snapshot.epoch,
                primary,
                backups,
            }
        };
        let [backup] = placement.backups.as_slice() else {
            return None;
        };
        if placement.primary != task.source || (!target_admitted && !admitted(snapshot, backup)) {
            return None;
        }
        Some(OrphanHead {
            wave: wave.clone(),
            placement,
            term: snapshot.term,
            source_admitted,
        })
    }

    /// Return true if a cancellation was attempted. The next normal tick
    /// must obtain its own applied view before starting ordinary recovery.
    pub(crate) async fn try_cancel_orphan_primary<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        sink: &Arc<dyn RaftMessageSink>,
        activity: &OrphanSourceActivity,
        observation: &mut OrphanObservation,
        observe_death: impl Fn(&PartitionMember) -> Option<GenerationDeath>,
        is_draining: impl Fn() -> bool,
    ) -> bool {
        let eligible = || {
            if is_draining() {
                return None;
            }
            let (snapshot, configuration_index) = raft.leader_active_primary_wave_snapshot()?;
            let head = self.orphan_head(&snapshot)?;
            let death = if head.source_admitted {
                Some(observe_death(&head.task().source)?)
            } else {
                None
            };
            Some((head, configuration_index, death))
        };
        let Some((head, configuration_index, death)) = eligible() else {
            observation.clear(activity);
            return false;
        };
        let prior = observation.0.as_ref().filter(|window| {
            window.head == head
                && window.configuration_index == configuration_index
                && window.death == death
        });
        let responses = match prior {
            Some(window) if !head.source_admitted => window.responses,
            Some(_) => activity.response_count(),
            None => activity.watch(
                crate::grid_host::raft_node_id(&head.task().source.node),
                head.term,
            ),
        };
        let now = Instant::now();
        if prior.is_none_or(|window| window.responses != responses) {
            observation.0 = Some(OrphanWindow {
                head,
                configuration_index,
                death,
                responses,
                first_seen: now,
                last_report: None,
            });
        }
        let window = observation
            .0
            .as_mut()
            .expect("eligible head is being observed");
        if window.head.source_admitted && now.duration_since(window.first_seen) < ORPHAN_WINDOW {
            return false;
        }
        let report = window
            .last_report
            .is_none_or(|last| now.duration_since(last) >= ORPHAN_WINDOW);
        if report {
            window.last_report = Some(now);
        }
        let outcome = self
            .cancel_observed_primary(raft, sink, window, activity, report, || {
                !is_draining()
                    && (!window.head.source_admitted
                        || observe_death(&window.head.task().source) == window.death)
            })
            .await;
        if matches!(
            outcome,
            ObservedCancelOutcome::EvidenceLost | ObservedCancelOutcome::Applied
        ) {
            observation.clear(activity);
        }
        true
    }

    pub(crate) async fn plan_primary_drain<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        sink: &Arc<dyn RaftMessageSink>,
        transport: &dyn ReplicaTransport,
        request: RebalanceRequest<'_>,
    ) -> CacheResult<Option<PrimaryRebalanceWave>> {
        let snapshot = raft
            .partition_snapshot()
            .ok_or_else(|| repair_error("no primary placement view"))?;
        if active_wave(&snapshot) {
            return Err(repair_error("another primary wave is active"));
        }
        let topology =
            PartitionTopology::from_snapshot(snapshot, D2_PARTITION_COUNT, self.replication)
                .map_err(|_| repair_error("primary placement view is incoherent"))?;
        let snapshot = topology.snapshot();
        let placements = certified_placements(&topology);
        let mut counts = primary_counts(placements.values());
        let relevant: BTreeSet<_> = request.partitions.iter().copied().collect();
        let mut checked = BTreeMap::new();
        let mut targets = Vec::new();
        let mut probes = PRIMARY_PROBES;
        let deadline = Instant::now() + SELECTION_WAIT;

        for (partition, placement) in &placements {
            if targets.len() == PrimaryRebalanceWave::MAX_TASKS || Instant::now() >= deadline {
                break;
            }
            if !request.drained.contains(&placement.primary.node)
                || (!relevant.is_empty() && !relevant.contains(partition))
                || request.health.failed.contains(&placement.primary.node)
            {
                continue;
            }
            for candidate in ranked_primaries(snapshot, placement, &counts, &request) {
                let ready = match checked.get(&candidate.node) {
                    // This attachment already proves the local scope and profile.
                    None if candidate == self.local => true,
                    None if candidate.node == self.local.node => false,
                    Some(ready) => *ready,
                    None if probes == 0 => false,
                    None => {
                        let probe = self.candidate_probe(candidate.clone(), snapshot.epoch);
                        let ready = candidate_ready(transport, &probe, &mut probes, deadline).await;
                        checked.insert(candidate.node.clone(), ready);
                        ready
                    }
                };
                if ready {
                    *counts
                        .get_mut(&placement.primary.node)
                        .expect("certified owner counted") -= 1;
                    *counts.entry(candidate.node.clone()).or_default() += 1;
                    targets.push((*partition, candidate));
                    break;
                }
            }
        }
        if targets.is_empty() {
            return Ok(None);
        }
        self.submit_primary_wave(
            raft,
            sink,
            PrimaryWaveRequest {
                targets: &targets,
                epoch: Some(snapshot.epoch),
                recovery: false,
                #[cfg(feature = "od7-read-trace")]
                origin: "drain_start",
            },
        )
        .await
        .map(Some)
    }

    pub(crate) fn supports_primary_failover(&self) -> bool {
        self.replication.sync_backups == 1
    }

    /// The sole synchronous backup can initiate RF2 recovery only after it
    /// observes owner failure and proves the exact certified local prefix.
    pub(crate) async fn recover_failed_primaries<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        sink: &Arc<dyn RaftMessageSink>,
        transport: &dyn ReplicaTransport,
        samples: &mut BackupObservations,
        mut health: RebalanceHealth,
    ) -> CacheResult<()> {
        let Some(snapshot) = raft.partition_snapshot() else {
            return Ok(());
        };
        if !self.supports_primary_failover()
            || active_wave(&snapshot)
            || !self.roster_compatible(&snapshot)
            || self
                .operations
                .as_ref()
                .is_some_and(|ops| ops.is_draining())
        {
            *samples = BackupObservations::default();
            return Ok(());
        }
        let Ok(topology) =
            PartitionTopology::from_snapshot(snapshot, D2_PARTITION_COUNT, self.replication)
        else {
            return Ok(());
        };
        let snapshot = topology.snapshot();
        if !admitted(snapshot, &self.local) {
            return Ok(());
        }
        let proposals: Vec<_> = snapshot
            .value_prefixes
            .iter()
            .filter_map(|(partition, required)| {
                let placement = topology
                    .placement(*partition)
                    .ok()
                    .or_else(|| self.primary_placement(snapshot, *partition, true))?;
                (placement.primary.node != self.local.node
                    && placement.backups == [self.local.clone()])
                .then_some((placement, *required))
            })
            .collect();
        let owners = proposals
            .iter()
            .map(|(placement, _)| &placement.primary)
            .filter(|owner| admitted(snapshot, owner))
            .map(|owner| (owner.node.clone(), owner.clone()))
            .collect();
        self.observe_replica_endpoints(snapshot.epoch, transport, samples, &mut health, owners)
            .await;
        let mut targets = Vec::new();
        let mut damaged = None;
        for (placement, required) in proposals {
            if targets.len() == PrimaryRebalanceWave::MAX_TASKS {
                break;
            }
            if admitted(snapshot, &placement.primary)
                && !health.failed.contains(&placement.primary.node)
            {
                continue;
            }
            let Some(lane) = self.lane(placement.partition) else {
                continue;
            };
            let Ok(_guard) = lane.storage.try_lock() else {
                continue;
            };
            // A damaged partition stays with its failed owner. It must not
            // hold back the partitions whose own journal proves the prefix.
            // A failed store read ends the pass before any promotion.
            match self
                .journal
                .certified_coverage(placement.partition, required)?
            {
                CertifiedCoverage::Covered => {
                    targets.push((placement.partition, self.local.clone()));
                }
                CertifiedCoverage::Behind => {}
                CertifiedCoverage::Damaged(error) => _ = damaged.get_or_insert(error),
            }
        }
        if !targets.is_empty() {
            self.submit_primary_wave(
                raft,
                sink,
                PrimaryWaveRequest {
                    targets: &targets,
                    epoch: Some(snapshot.epoch),
                    recovery: true,
                    #[cfg(feature = "od7-read-trace")]
                    origin: "recovery_start",
                },
            )
            .await?;
        }
        damaged.map_or(Ok(()), Err)
    }
}

fn active_wave(snapshot: &RaftPartitionSnapshot) -> bool {
    snapshot
        .primary_rebalance
        .as_ref()
        .is_some_and(|wave| wave.head().is_some())
}

fn certified_placements(topology: &PartitionTopology) -> BTreeMap<PartitionId, PartitionPlacement> {
    topology
        .snapshot()
        .value_prefixes
        .keys()
        .filter_map(|partition| {
            topology
                .placement(*partition)
                .ok()
                .map(|placement| (*partition, placement))
        })
        .collect()
}

fn primary_counts<'a>(
    placements: impl Iterator<Item = &'a PartitionPlacement>,
) -> BTreeMap<ClusterNodeId, usize> {
    let mut counts = BTreeMap::new();
    for placement in placements {
        *counts.entry(placement.primary.node.clone()).or_default() += 1;
    }
    counts
}

fn ranked_primaries(
    snapshot: &RaftPartitionSnapshot,
    placement: &PartitionPlacement,
    counts: &BTreeMap<ClusterNodeId, usize>,
    request: &RebalanceRequest<'_>,
) -> Vec<PartitionMember> {
    let mut candidates: Vec<_> = snapshot
        .members
        .iter()
        .filter(|member| {
            member.node_id != placement.primary.node
                && !request.drained.contains(&member.node_id)
                && !request.health.failed.contains(&member.node_id)
                && !request.health.suspect.contains(&member.node_id)
        })
        .map(|member| PartitionMember {
            node: member.node_id.clone(),
            generation: member.generation,
        })
        .collect();
    candidates.sort_by(|left, right| {
        let rank = |candidate: &PartitionMember| {
            (
                counts.get(&candidate.node).copied().unwrap_or_default(),
                !placement.backups.contains(candidate),
            )
        };
        rank(left)
            .cmp(&rank(right))
            .then_with(|| left.node.cmp(&right.node))
    });
    candidates
}

#[cfg(test)]
mod tests {
    use hydracache::{ClusterGeneration, ClusterMember, ClusterRole};

    use super::*;

    #[test]
    fn drain_ranking_accounts_for_primary_load_health_and_exact_backup_generation() {
        let epoch = ClusterEpoch::new(9);
        let member = |name, generation| PartitionMember {
            node: ClusterNodeId::new(name),
            generation: ClusterGeneration::new(generation),
        };
        let snapshot = RaftPartitionSnapshot {
            term: 1,
            epoch,
            commit_index: 9,
            applied_index: 9,
            members: [
                ("source", 1),
                ("drained", 1),
                ("failed", 1),
                ("suspect", 1),
                ("live-backup", 1),
                ("a-restarted", 2),
                ("b-spare", 1),
            ]
            .into_iter()
            .map(|(name, generation)| {
                let identity = member(name, generation);
                ClusterMember {
                    node_id: identity.node,
                    generation: identity.generation,
                    role: ClusterRole::Member,
                    epoch,
                    endpoints: Default::default(),
                    metadata: Default::default(),
                }
            })
            .collect(),
            value_prefixes: BTreeMap::new(),
            value_promotions: BTreeMap::new(),
            value_repairs: BTreeMap::new(),
            primary_rebalance: None,
        };
        let current = PartitionPlacement {
            partition: PartitionId::new(0),
            epoch,
            primary: member("source", 1),
            backups: vec![member("live-backup", 1), member("a-restarted", 1)],
        };
        let request = RebalanceRequest {
            partitions: &[],
            drained: &BTreeSet::from([member("drained", 1).node]),
            health: &RebalanceHealth {
                failed: BTreeSet::from([member("failed", 1).node]),
                suspect: BTreeSet::from([member("suspect", 1).node]),
            },
        };
        let mut counts = primary_counts([&current, &current].into_iter());
        assert_eq!(counts[&current.primary.node], 2);
        assert_eq!(
            ranked_primaries(&snapshot, &current, &counts, &request),
            [
                member("live-backup", 1),
                member("a-restarted", 2),
                member("b-spare", 1)
            ],
        );
        counts.insert(member("live-backup", 1).node, 1);
        assert_eq!(
            ranked_primaries(&snapshot, &current, &counts, &request),
            [
                member("a-restarted", 2),
                member("b-spare", 1),
                member("live-backup", 1)
            ],
        );
    }
}
