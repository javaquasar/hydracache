//! Owner-local bounded reconciliation of synchronous replica assignments.

use std::collections::{BTreeMap, BTreeSet};

use hydracache::{ClusterGeneration, ClusterNodeId};
use serde::{Deserialize, Serialize};

use super::*;
use crate::imap_value_repair::ReplicaRepairOutcome;

const MAX_TRANSFERS: usize = 4;
const MAX_PROBES: usize = 16;
const PASS_WAIT: Duration = Duration::from_secs(45);
const PROBE_WAIT: Duration = Duration::from_millis(600);
const WATCH_PROBES: usize = 8;

#[derive(Default)]
pub(crate) struct RebalanceHealth {
    pub failed: BTreeSet<ClusterNodeId>,
    pub suspect: BTreeSet<ClusterNodeId>,
}

const FAILED_AFTER: u8 = 2;
const CANDIDATE_REFUSED: &str = "W10f replica repair: candidate scope, owner or membership changed";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum CandidateMissReason {
    Timeout,
    Transport,
    InvalidReply,
    RefusedUnknown,
    Draining,
    ApplyLag,
    EpochBehind,
    EpochAhead,
    RequestEpoch,
    IdentityOrGeneration,
    Scope,
    Membership,
}

impl CandidateMissReason {
    pub(crate) const ALL: [Self; 12] = [
        Self::Timeout,
        Self::Transport,
        Self::InvalidReply,
        Self::RefusedUnknown,
        Self::Draining,
        Self::ApplyLag,
        Self::EpochBehind,
        Self::EpochAhead,
        Self::RequestEpoch,
        Self::IdentityOrGeneration,
        Self::Scope,
        Self::Membership,
    ];

    pub(crate) fn label(self) -> &'static str {
        match self {
            Self::Timeout => "timeout",
            Self::Transport => "transport",
            Self::InvalidReply => "invalid_reply",
            Self::RefusedUnknown => "refused_unknown",
            Self::Draining => "draining",
            Self::ApplyLag => "apply_lag",
            Self::EpochBehind => "epoch_behind",
            Self::EpochAhead => "epoch_ahead",
            Self::RequestEpoch => "request_epoch",
            Self::IdentityOrGeneration => "identity_or_generation",
            Self::Scope => "scope",
            Self::Membership => "membership",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct ProbeCut {
    term: u64,
    epoch: u64,
    applied: u64,
    commit: u64,
}

impl From<&RaftPartitionSnapshot> for ProbeCut {
    fn from(snapshot: &RaftPartitionSnapshot) -> Self {
        Self {
            term: snapshot.term,
            epoch: snapshot.epoch.value(),
            applied: snapshot.applied_index,
            commit: snapshot.commit_index,
        }
    }
}

impl fmt::Display for ProbeCut {
    fn fmt(&self, out: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            out,
            "{} {} {} {}",
            self.term, self.epoch, self.applied, self.commit
        )
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct CandidateMiss {
    reason: CandidateMissReason,
    recipient: Option<ProbeCut>,
}

impl From<CandidateMissReason> for CandidateMiss {
    fn from(reason: CandidateMissReason) -> Self {
        Self {
            reason,
            recipient: None,
        }
    }
}

impl CandidateMiss {
    pub(crate) fn refusal(
        reason: CandidateMissReason,
        snapshot: Option<&RaftPartitionSnapshot>,
    ) -> CacheError {
        let detail = match snapshot {
            Some(snapshot) => format!(
                "{CANDIDATE_REFUSED}: {} {}",
                reason.label(),
                ProbeCut::from(snapshot)
            ),
            None => format!("{CANDIDATE_REFUSED}: {}", reason.label()),
        };
        CacheError::Backend(detail)
    }

    pub(crate) fn from_error(error: CacheError) -> Self {
        match error {
            CacheError::Backend(message) if message.starts_with(CANDIDATE_REFUSED) => {
                Self::from_refusal_detail(&message)
            }
            CacheError::Decode(_) => CandidateMissReason::InvalidReply.into(),
            _ => CandidateMissReason::Transport.into(),
        }
    }

    pub(crate) fn from_http_refusal(message: &str) -> Self {
        if message == "cache backend error: draining member cannot receive a repair" {
            return CandidateMissReason::Draining.into();
        }
        message
            .strip_prefix("cache backend error: ")
            .filter(|detail| detail.starts_with(CANDIDATE_REFUSED))
            .map_or_else(
                || CandidateMissReason::RefusedUnknown.into(),
                Self::from_refusal_detail,
            )
    }

    fn from_refusal_detail(detail: &str) -> Self {
        if detail == CANDIDATE_REFUSED {
            return CandidateMissReason::RefusedUnknown.into();
        }
        let parse = || {
            let mut fields = detail
                .strip_prefix(CANDIDATE_REFUSED)?
                .strip_prefix(": ")?
                .split_ascii_whitespace();
            let label = fields.next()?;
            let reason = CandidateMissReason::ALL.into_iter().find(|reason| {
                !matches!(
                    reason,
                    CandidateMissReason::Timeout
                        | CandidateMissReason::Transport
                        | CandidateMissReason::InvalidReply
                        | CandidateMissReason::RefusedUnknown
                ) && reason.label() == label
            })?;
            let Some(term) = fields.next() else {
                return Some(reason.into());
            };
            let recipient = ProbeCut {
                term: term.parse().ok()?,
                epoch: fields.next()?.parse().ok()?,
                applied: fields.next()?.parse().ok()?,
                commit: fields.next()?.parse().ok()?,
            };
            fields.next().is_none().then_some(Self {
                reason,
                recipient: Some(recipient),
            })
        };
        parse().unwrap_or_else(|| CandidateMissReason::InvalidReply.into())
    }
}

struct ProbeMissStreak {
    generation: ClusterGeneration,
    count: u8,
    last: CandidateMiss,
    observer: ProbeCut,
}

#[derive(Default)]
pub(crate) struct BackupObservations {
    misses: BTreeMap<ClusterNodeId, ProbeMissStreak>,
    next: usize,
}

impl BackupObservations {
    fn record(
        &mut self,
        replica: &PartitionMember,
        result: Result<(), CandidateMiss>,
        observer: ProbeCut,
    ) -> Option<&ProbeMissStreak> {
        let Err(last) = result else {
            self.misses.remove(&replica.node);
            return None;
        };
        let streak = self
            .misses
            .entry(replica.node.clone())
            .or_insert(ProbeMissStreak {
                generation: replica.generation,
                count: 0,
                last,
                observer,
            });
        if streak.generation != replica.generation {
            streak.generation = replica.generation;
            streak.count = 0;
        }
        let newly_failed = streak.count == FAILED_AFTER - 1;
        streak.count = (streak.count + 1).min(FAILED_AFTER);
        streak.last = last;
        streak.observer = observer;
        newly_failed.then_some(streak)
    }
}

/// Progress from one bounded pass over the local owner's certified partitions.
#[derive(Debug, Default, Serialize, Deserialize)]
pub struct ReplicaRebalanceReport {
    pub committed: Vec<ReplicaRepairOutcome>,
    pub deferred: Vec<PartitionId>,
}

pub(crate) struct RebalanceRequest<'a> {
    pub partitions: &'a [PartitionId],
    pub drained: &'a BTreeSet<ClusterNodeId>,
    pub health: &'a RebalanceHealth,
}

impl RebalanceRequest<'_> {
    fn blocked(&self, node: &ClusterNodeId) -> bool {
        self.drained.contains(node) || self.health.failed.contains(node)
    }
}

impl ValueReplica {
    pub(crate) async fn observe_backups<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        transport: &dyn ReplicaTransport,
        samples: &mut BackupObservations,
        health: &mut RebalanceHealth,
    ) {
        let Some(snapshot) = raft.partition_snapshot() else {
            return;
        };
        if snapshot
            .primary_rebalance
            .as_ref()
            .is_some_and(|wave| wave.head().is_some())
        {
            *samples = BackupObservations::default();
            return;
        }
        let Ok(topology) =
            PartitionTopology::from_snapshot(snapshot, D2_PARTITION_COUNT, self.replication)
        else {
            return;
        };
        let snapshot = topology.snapshot();
        let peers: BTreeMap<_, _> = snapshot
            .value_prefixes
            .keys()
            .filter_map(|partition| topology.placement(*partition).ok())
            .filter(|placement| placement.primary == self.local)
            .flat_map(|placement| placement.backups)
            .filter(|backup| admitted(snapshot, backup))
            .map(|backup| (backup.node.clone(), backup))
            .collect();
        self.observe_replica_endpoints(snapshot, transport, samples, health, peers)
            .await;
    }

    pub(super) async fn observe_replica_endpoints(
        &self,
        snapshot: &RaftPartitionSnapshot,
        transport: &dyn ReplicaTransport,
        samples: &mut BackupObservations,
        health: &mut RebalanceHealth,
        peers: BTreeMap<ClusterNodeId, PartitionMember>,
    ) {
        samples.misses.retain(|id, streak| {
            peers
                .get(id)
                .is_some_and(|peer| peer.generation == streak.generation)
        });
        let peers: Vec<_> = peers.into_values().collect();
        let count = peers.len();
        if count == 0 {
            return;
        }
        let start = samples.next % count;
        for offset in 0..count.min(WATCH_PROBES) {
            let peer = &peers[(start + offset) % count];
            if !health.failed.contains(&peer.node) {
                let probe = self.candidate_probe(peer.clone(), snapshot.epoch);
                let deadline = Instant::now() + PROBE_WAIT;
                let result = match timeout_at(
                    deadline,
                    transport.observe_candidate(probe.clone(), deadline),
                )
                .await
                {
                    Ok(Ok(reply)) if reply == probe => Ok(()),
                    Ok(Ok(_)) => Err(CandidateMissReason::InvalidReply.into()),
                    Ok(Err(miss)) => Err(miss),
                    Err(_) => Err(CandidateMissReason::Timeout.into()),
                };
                if let (Err(miss), Some(ops)) = (&result, &self.operations) {
                    ops.counters.candidate_misses[miss.reason as usize]
                        .fetch_add(1, Ordering::Relaxed);
                }
                if let Some(streak) = samples.record(peer, result, snapshot.into()) {
                    eprintln!(
                        "HYDRACACHE_IMAP_REPLICA_FAILED observer={} recipient={} generation={} reason={} misses={} observer_cut={:?} recipient_cut={:?}",
                        self.local.node, peer.node, peer.generation.value(), streak.last.reason.label(),
                        streak.count, streak.observer, streak.last.recipient,
                    );
                }
            }
        }
        samples.next = (start + count.min(WATCH_PROBES)) % count;
        health.failed.extend(
            samples
                .misses
                .iter()
                .filter(|(_, streak)| streak.count >= FAILED_AFTER)
                .map(|(node, _)| node.clone()),
        );
    }

    pub(super) fn candidate_probe(
        &self,
        candidate: PartitionMember,
        epoch: ClusterEpoch,
    ) -> ReplicaReady {
        ReplicaReady {
            candidate,
            owner: self.local.clone(),
            epoch,
            scope: self.repair_scope(),
            sync_backups: self.replication.sync_backups,
            wire_generation: None,
        }
    }

    pub(crate) fn check_candidate(
        &self,
        snapshot: &RaftPartitionSnapshot,
        sender: &str,
        epoch: u64,
        request: ReplicaReady,
    ) -> CacheResult<ReplicaReady> {
        use CandidateMissReason::*;

        let ineligible_generation = request.wire_generation.is_some_and(|version| {
            self.operations.is_none() || version != crate::imap_ops::VALUE_WIRE_GENERATION
        });
        let draining = request.wire_generation.is_none()
            && self
                .operations
                .as_ref()
                .is_some_and(|ops| ops.is_draining());
        // Who asks and who answers do not depend on the applied state, so a lag
        // must not hide them. Member generations do, so they follow the epoch.
        let wrong_identity = request.candidate != self.local
            || request.owner.node == self.local.node
            || request.owner.node.as_str() != sender;
        let reason = if ineligible_generation || wrong_identity {
            IdentityOrGeneration
        } else if draining {
            Draining
        } else if snapshot.applied_index != snapshot.commit_index {
            ApplyLag
        } else if snapshot.epoch < request.epoch {
            EpochBehind
        } else if snapshot.epoch > request.epoch {
            EpochAhead
        } else if epoch != request.epoch.value() {
            RequestEpoch
        } else if [&request.owner, &self.local].into_iter().any(|identity| {
            snapshot.members.iter().any(|member| {
                member.node_id == identity.node && member.generation != identity.generation
            }) && !admitted(snapshot, identity)
        }) {
            IdentityOrGeneration
        } else if request.scope != self.repair_scope()
            || request.sync_backups != self.replication.sync_backups
        {
            Scope
        } else if !admitted(snapshot, &request.owner) || !admitted(snapshot, &self.local) {
            Membership
        } else {
            return Ok(request);
        };
        Err(CandidateMiss::refusal(reason, Some(snapshot)))
    }

    pub(crate) async fn rebalance_backups<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        raft_transport: &Arc<dyn RaftMessageSink>,
        transport: &dyn ReplicaTransport,
        request: RebalanceRequest<'_>,
    ) -> CacheResult<ReplicaRebalanceReport> {
        let _pass = self
            .rebalance_pass
            .try_acquire()
            .map_err(|_| repair_error("rebalance already running"))?;
        let deadline = Instant::now() + PASS_WAIT;
        let snapshot = raft
            .partition_snapshot()
            .ok_or_else(|| repair_error("no applied placement"))?;
        if snapshot
            .primary_rebalance
            .as_ref()
            .is_some_and(|wave| wave.head().is_some())
        {
            return Err(repair_error("primary rebalance owns the transfer slot"));
        }
        let initial =
            PartitionTopology::from_snapshot(snapshot, D2_PARTITION_COUNT, self.replication)
                .map_err(|_| repair_error("no coherent placement for rebalance"))?;
        let todo: BTreeSet<_> = if request.partitions.is_empty() {
            initial.snapshot().value_prefixes.keys().copied().collect()
        } else {
            request.partitions.iter().copied().collect()
        };
        let mut pending: Vec<_> = todo
            .into_iter()
            .filter(|partition| {
                let snapshot = initial.snapshot();
                snapshot.value_prefixes.contains_key(partition)
                    && initial.placement(*partition).is_ok_and(|placement| {
                        placement.primary == self.local
                            && victim(snapshot, &placement, &request).is_some()
                    })
            })
            .collect();
        if let Some(capture) = self.journal.captured_transfer()? {
            if let Some(index) = pending
                .iter()
                .position(|partition| *partition == capture.manifest.plan.partition)
            {
                pending[..=index].rotate_right(1);
            }
        }

        let mut report = ReplicaRebalanceReport::default();
        let mut probes = MAX_PROBES;
        let mut attempts = 0;
        let mut pending = pending.into_iter();
        while let Some(partition) = pending.next() {
            if probes == 0 || attempts == MAX_TRANSFERS || Instant::now() >= deadline {
                report.deferred.push(partition);
                report.deferred.extend(pending);
                break;
            }
            let Some(snapshot) = raft.partition_snapshot() else {
                report.deferred.push(partition);
                continue;
            };
            let Ok(topology) =
                PartitionTopology::from_snapshot(snapshot, D2_PARTITION_COUNT, self.replication)
            else {
                report.deferred.push(partition);
                continue;
            };
            let Ok(placement) = topology.placement(partition) else {
                report.deferred.push(partition);
                continue;
            };
            if placement.primary != self.local {
                report.deferred.push(partition);
                continue;
            }
            let Some(replaced) = victim(topology.snapshot(), &placement, &request) else {
                continue;
            };
            let mut target = None;
            for candidate in candidates(&topology, &placement, &replaced, &request) {
                if probes == 0 || Instant::now() >= deadline {
                    break;
                }
                let probe = self.candidate_probe(candidate, placement.epoch);
                if candidate_ready(transport, &probe, &mut probes, deadline).await {
                    target = Some(probe.candidate);
                    break;
                }
            }
            let Some(target) = target else {
                report.deferred.push(partition);
                continue;
            };
            attempts += 1;
            let outcome = timeout_at(
                deadline,
                self.repair_backup(raft, raft_transport, transport, partition, replaced, target),
            )
            .await;
            match outcome {
                Ok(Ok(repair)) => report.committed.push(repair),
                _ => {
                    report.deferred.push(partition);
                    // Resume a started capture before opening another one on
                    // this owner. A later pass refreshes reachability hints.
                    if self
                        .journal
                        .captured_transfer()?
                        .is_some_and(|capture| capture.manifest.plan.partition == partition)
                    {
                        report.deferred.extend(pending);
                        break;
                    }
                }
            }
        }
        Ok(report)
    }
}

pub(super) async fn candidate_ready(
    transport: &dyn ReplicaTransport,
    probe: &ReplicaReady,
    probes: &mut usize,
    deadline: Instant,
) -> bool {
    for attempt in 0..2 {
        if *probes == 0 || Instant::now() >= deadline {
            break;
        }
        if attempt > 0 {
            sleep(Duration::from_millis(30)).await;
        }
        *probes -= 1;
        let limit = deadline.min(Instant::now() + PROBE_WAIT);
        if timeout_at(limit, transport.check_candidate(probe.clone()))
            .await
            .is_ok_and(|reply| reply.is_ok_and(|reply| reply == *probe))
        {
            return true;
        }
    }
    false
}

fn victim(
    snapshot: &RaftPartitionSnapshot,
    placement: &PartitionPlacement,
    request: &RebalanceRequest<'_>,
) -> Option<PartitionMember> {
    placement
        .backups
        .iter()
        .find(|backup| request.blocked(&backup.node) || !admitted(snapshot, backup))
        .cloned()
}

fn candidates(
    topology: &PartitionTopology,
    placement: &PartitionPlacement,
    replaced: &PartitionMember,
    request: &RebalanceRequest<'_>,
) -> Vec<PartitionMember> {
    let snapshot = topology.snapshot();
    let mut load = BTreeMap::new();
    for partition in snapshot.value_prefixes.keys() {
        if let Ok(effective) = topology.placement(*partition) {
            for backup in effective.backups {
                *load.entry(backup.node).or_insert(0usize) += 1;
            }
        }
    }
    let mut ranked: Vec<_> = snapshot
        .members
        .iter()
        .filter_map(|member| {
            let candidate = PartitionMember {
                node: member.node_id.clone(),
                generation: member.generation,
            };
            (candidate != *replaced
                && candidate.node != placement.primary.node
                && !request.blocked(&candidate.node)
                && !request.health.suspect.contains(&candidate.node)
                && !placement
                    .backups
                    .iter()
                    .any(|backup| backup != replaced && backup.node == candidate.node))
            .then_some(candidate)
        })
        .collect();
    ranked.sort_by(|left, right| {
        load.get(&left.node)
            .copied()
            .unwrap_or_default()
            .cmp(&load.get(&right.node).copied().unwrap_or_default())
            .then_with(|| left.node.cmp(&right.node))
    });
    ranked
}

#[cfg(test)]
mod tests {
    use super::*;
    use hydracache::{ClusterMember, ClusterRole};
    use std::num::NonZeroU64;

    fn member(name: &str, generation: u64) -> PartitionMember {
        PartitionMember {
            node: ClusterNodeId::new(name),
            generation: ClusterGeneration::new(generation),
        }
    }

    fn fixture() -> (RaftPartitionSnapshot, ReplicationConfig) {
        let epoch = ClusterEpoch::new(9);
        let owner = member("owner", 1);
        let slot = PartitionId::new(3);
        let other = PartitionId::new(4);
        let promotion = |partition, backups| PartitionPromotion {
            partition,
            old_epoch: ClusterEpoch::new(8),
            new_epoch: epoch,
            old_owner: member("retired", 1),
            new_owner: owner.clone(),
            backups,
            required: None,
            wave: None,
        };
        let members = [
            ("owner", 1),
            ("retired", 2),
            ("assigned", 1),
            ("failed", 1),
            ("suspect", 1),
            ("loaded", 1),
            ("spare", 1),
        ]
        .into_iter()
        .map(|(name, generation)| ClusterMember {
            node_id: ClusterNodeId::new(name),
            generation: ClusterGeneration::new(generation),
            role: ClusterRole::Member,
            epoch,
            endpoints: Default::default(),
            metadata: Default::default(),
        })
        .collect();
        let snapshot = RaftPartitionSnapshot {
            term: 1,
            epoch,
            commit_index: 9,
            applied_index: 9,
            members,
            value_prefixes: [slot, other]
                .into_iter()
                .map(|partition| {
                    (
                        partition,
                        PartitionValuePrefix {
                            partition,
                            epoch,
                            version: 1,
                            previous: [0; 32],
                            digest: [1; 32],
                        },
                    )
                })
                .collect(),
            value_promotions: BTreeMap::from([
                (
                    slot,
                    promotion(slot, vec![member("retired", 1), member("assigned", 1)]),
                ),
                (
                    other,
                    promotion(other, vec![member("loaded", 1), member("assigned", 1)]),
                ),
            ]),
            value_repairs: BTreeMap::new(),
            primary_rebalance: None,
        };
        let profile = ReplicationConfig {
            replication_factor: 3,
            sync_backups: 2,
            ..ReplicationConfig::local_first()
        };
        (snapshot, profile)
    }

    #[test]
    fn ranking_excludes_invalid_candidates_and_prefers_fewer_certified_backups() {
        let (snapshot, profile) = fixture();
        let topology =
            PartitionTopology::from_snapshot(snapshot, D2_PARTITION_COUNT, profile).unwrap();
        let placement = topology.placement(PartitionId::new(3)).unwrap();
        let health = RebalanceHealth {
            failed: BTreeSet::from([ClusterNodeId::new("failed")]),
            suspect: BTreeSet::from([ClusterNodeId::new("suspect")]),
        };
        let request = RebalanceRequest {
            partitions: &[],
            drained: &BTreeSet::new(),
            health: &health,
        };
        let replaced = victim(topology.snapshot(), &placement, &request).unwrap();
        assert_eq!(replaced, member("retired", 1));
        assert_eq!(
            candidates(&topology, &placement, &replaced, &request),
            vec![
                member("spare", 1),
                member("loaded", 1),
                member("retired", 2)
            ]
        );
        let healthy = topology.placement(PartitionId::new(4)).unwrap();
        assert!(victim(topology.snapshot(), &healthy, &request).is_none());
        let request = RebalanceRequest {
            drained: &BTreeSet::from([ClusterNodeId::new("retired"), ClusterNodeId::new("loaded")]),
            ..request
        };
        assert_eq!(
            victim(topology.snapshot(), &healthy, &request),
            Some(member("loaded", 1))
        );
        assert_eq!(
            candidates(&topology, &placement, &replaced, &request),
            vec![member("spare", 1)]
        );
    }

    fn probe_replica(name: &str, profile: ReplicationConfig) -> ValueReplica {
        let mut replica = ValueReplica::with_journal(
            ValueJournal::temporary(),
            member(name, 1),
            ReplicaReadScope::new(
                "test".into(),
                Namespace::new("test").unwrap(),
                NonZeroU64::MIN,
                |_| None,
            ),
            profile,
        )
        .unwrap();
        replica.operations = Some(Arc::new(IMapOps::new(Default::default())));
        replica
    }

    #[test]
    fn plan027_w1_candidate_refusals_report_the_exact_reason() {
        use CandidateMissReason::*;

        let (mut snapshot, profile) = fixture();
        let receiver = probe_replica("spare", profile);
        let owner = probe_replica("owner", profile);
        let probe = owner.candidate_probe(receiver.local.clone(), snapshot.epoch);
        let epoch = snapshot.epoch.value();
        assert_eq!(
            receiver
                .check_candidate(&snapshot, "owner", epoch, probe.clone())
                .unwrap(),
            probe,
        );
        let refusal = |snapshot: &RaftPartitionSnapshot, sender, envelope_epoch, request| {
            let error = receiver
                .check_candidate(snapshot, sender, envelope_epoch, request)
                .unwrap_err();
            let miss = CandidateMiss::from_error(error);
            assert_eq!(miss.recipient, Some(snapshot.into()));
            miss.reason
        };
        for (request, expected) in [
            (
                ReplicaReady {
                    candidate: member("spare", 2),
                    ..probe.clone()
                },
                IdentityOrGeneration,
            ),
            (
                ReplicaReady {
                    owner: member("owner", 2),
                    ..probe.clone()
                },
                IdentityOrGeneration,
            ),
            (
                ReplicaReady {
                    wire_generation: Some(u16::MAX),
                    ..probe.clone()
                },
                IdentityOrGeneration,
            ),
            (
                ReplicaReady {
                    epoch: ClusterEpoch::new(epoch - 1),
                    ..probe.clone()
                },
                EpochAhead,
            ),
            (
                ReplicaReady {
                    scope: [0; 32],
                    ..probe.clone()
                },
                Scope,
            ),
            (
                ReplicaReady {
                    sync_backups: 1,
                    ..probe.clone()
                },
                Scope,
            ),
        ] {
            assert_eq!(
                refusal(&snapshot, "owner", request.epoch.value(), request),
                expected
            );
        }
        assert_eq!(
            refusal(&snapshot, "owner", epoch - 1, probe.clone()),
            RequestEpoch
        );
        assert_eq!(
            refusal(&snapshot, "another", epoch, probe.clone()),
            IdentityOrGeneration
        );

        snapshot.applied_index -= 1;
        assert_eq!(refusal(&snapshot, "owner", epoch, probe.clone()), ApplyLag);
        assert_eq!(
            refusal(&snapshot, "another", epoch, probe.clone()),
            IdentityOrGeneration,
            "a lag hid a wrong sender"
        );
        snapshot.applied_index += 1;

        let stale_recipient = ReplicaReady {
            candidate: member("spare", 2),
            epoch: ClusterEpoch::new(epoch + 1),
            ..probe.clone()
        };
        assert_eq!(
            refusal(&snapshot, "owner", epoch + 1, stale_recipient),
            IdentityOrGeneration,
            "an epoch hid a wrong recipient generation"
        );
        let stale_owner = ReplicaReady {
            owner: member("owner", 2),
            scope: [0; 32],
            ..probe.clone()
        };
        assert_eq!(
            refusal(&snapshot, "owner", epoch, stale_owner),
            IdentityOrGeneration,
            "a scope hid a wrong owner generation"
        );

        snapshot
            .members
            .retain(|member| member.node_id != owner.local.node);
        assert_eq!(
            refusal(&snapshot, "owner", epoch, probe.clone()),
            Membership
        );
        snapshot.members = fixture().0.members;

        receiver.operations.as_ref().unwrap().begin_drain();
        assert_eq!(refusal(&snapshot, "owner", epoch, probe.clone()), Draining);
        let versioned = ReplicaReady {
            wire_generation: Some(crate::imap_ops::VALUE_WIRE_GENERATION),
            ..probe
        };
        assert_eq!(
            receiver
                .check_candidate(&snapshot, "owner", epoch, versioned.clone())
                .unwrap(),
            versioned
        );
    }

    enum ProbeEndpoint {
        Reply {
            replica: Box<ValueReplica>,
            snapshot: Box<RaftPartitionSnapshot>,
            responses: AtomicU64,
        },
        Timeout,
        TransportError,
        WrongReply,
    }

    #[async_trait::async_trait]
    impl ReplicaTransport for ProbeEndpoint {
        async fn apply(&self, _: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
            unreachable!()
        }

        async fn probe(&self, _: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
            unreachable!()
        }

        async fn check_candidate(&self, request: ReplicaReady) -> CacheResult<ReplicaReady> {
            match self {
                Self::Reply {
                    replica,
                    snapshot,
                    responses,
                } => {
                    responses.fetch_add(1, Ordering::Relaxed);
                    let sender = request.owner.node.clone();
                    replica.check_candidate(
                        snapshot,
                        sender.as_str(),
                        request.epoch.value(),
                        request,
                    )
                }
                Self::Timeout => std::future::pending().await,
                Self::TransportError => Err(repair_error("unreachable")),
                Self::WrongReply => Ok(ReplicaReady {
                    epoch: ClusterEpoch::new(1),
                    ..request
                }),
            }
        }
    }

    #[tokio::test]
    async fn plan027_w1_live_candidate_one_epoch_behind_fails_on_second_refusal() {
        let (mut observer, profile) = fixture();
        observer.term = 2;
        let owner = probe_replica("owner", profile);
        let replica = probe_replica("spare", profile);
        let peer = replica.local.clone();
        let mut recipient = fixture().0;
        recipient.epoch = ClusterEpoch::new(observer.epoch.value() - 1);
        recipient.applied_index -= 1;
        recipient.commit_index -= 1;
        let recipient_cut = ProbeCut::from(&recipient);
        let endpoint = ProbeEndpoint::Reply {
            replica: Box::new(replica),
            snapshot: Box::new(recipient),
            responses: AtomicU64::new(0),
        };
        let mut samples = BackupObservations::default();
        for count in 1..=2 {
            // The caller reconstructs health from discovery on every pass.
            let mut health = RebalanceHealth::default();
            owner
                .observe_replica_endpoints(
                    &observer,
                    &endpoint,
                    &mut samples,
                    &mut health,
                    BTreeMap::from([(peer.node.clone(), peer.clone())]),
                )
                .await;
            assert_eq!(health.failed.contains(&peer.node), count == 2);
            let streak = &samples.misses[&peer.node];
            assert_eq!(streak.count, count);
            assert_eq!(streak.last.reason, CandidateMissReason::EpochBehind);
            assert_eq!(streak.observer, ProbeCut::from(&observer));
            assert_eq!(streak.last.recipient, Some(recipient_cut));
        }
        let ProbeEndpoint::Reply { responses, .. } = &endpoint else {
            unreachable!()
        };
        assert_eq!(responses.load(Ordering::Relaxed), 2);
        let counters = &owner.operations.as_ref().unwrap().counters.candidate_misses;
        assert_eq!(
            counters[CandidateMissReason::EpochBehind as usize].load(Ordering::Relaxed),
            2
        );
        assert_eq!(
            counters
                .iter()
                .map(|count| count.load(Ordering::Relaxed))
                .sum::<u64>(),
            2
        );
    }

    #[tokio::test(start_paused = true)]
    async fn plan027_w1_candidate_timeout_is_a_distinct_miss() {
        let (snapshot, profile) = fixture();
        let owner = probe_replica("owner", profile);
        let peer = member("spare", 1);
        let mut samples = BackupObservations::default();
        let mut health = RebalanceHealth::default();
        let start = Instant::now();
        for count in 1..=2 {
            owner
                .observe_replica_endpoints(
                    &snapshot,
                    &ProbeEndpoint::Timeout,
                    &mut samples,
                    &mut health,
                    BTreeMap::from([(peer.node.clone(), peer.clone())]),
                )
                .await;
            let streak = &samples.misses[&peer.node];
            assert_eq!(streak.count, count);
            assert_eq!(streak.last, CandidateMissReason::Timeout.into());
            assert_eq!(health.failed.contains(&peer.node), count == 2);
        }
        assert!(start.elapsed() >= 2 * PROBE_WAIT);
    }

    #[tokio::test]
    async fn plan027_w1_transport_failure_and_wrong_reply_are_distinct_misses() {
        let (snapshot, profile) = fixture();
        let owner = probe_replica("owner", profile);
        let peer = member("spare", 1);
        let mut samples = BackupObservations::default();
        let mut health = RebalanceHealth::default();
        for (endpoint, reason) in [
            (
                ProbeEndpoint::TransportError,
                CandidateMissReason::Transport,
            ),
            (ProbeEndpoint::WrongReply, CandidateMissReason::InvalidReply),
        ] {
            owner
                .observe_replica_endpoints(
                    &snapshot,
                    &endpoint,
                    &mut samples,
                    &mut health,
                    BTreeMap::from([(peer.node.clone(), peer.clone())]),
                )
                .await;
            assert_eq!(samples.misses[&peer.node].last, reason.into());
        }
        assert!(health.failed.contains(&peer.node));
    }

    #[test]
    fn missed_health_checks_accumulate_only_for_the_same_incarnation() {
        let mut checks = BackupObservations::default();
        let old = member("backup", 1);
        let restarted = member("backup", 2);
        let observer = ProbeCut::from(&fixture().0);
        let miss = Err(CandidateMissReason::Timeout.into());
        assert!(checks.record(&old, miss, observer).is_none());
        assert_eq!(checks.misses[&old.node].count, 1);
        assert!(checks.record(&old, miss, observer).is_some());
        assert!(checks.record(&old, miss, observer).is_none());
        assert_eq!(checks.misses[&old.node].count, 2);
        assert!(checks.record(&restarted, miss, observer).is_none());
        assert_eq!(checks.misses[&old.node].generation, restarted.generation);
        assert_eq!(checks.misses[&old.node].count, 1);
        checks.record(&restarted, Ok(()), observer);
        assert!(checks.misses.is_empty());
    }
}
