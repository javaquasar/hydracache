//! Request-local diagnostic for the ReadIndex reservation and its caller.

use std::sync::OnceLock;

use crate::RaftRuntimeRole;

use super::{Arc, ClusterEpoch, NonZeroU64, RaftLogStore, RaftRuntimeState, ReadContext};
use raft::ReadOnlyOption;

#[derive(serde::Serialize)]
pub(super) struct InitialRefresh {
    watch: u64,
    source: &'static str,
    reason: &'static str,
    before: InitialAuthority,
    after: InitialAuthority,
    applied: u64,
    commit: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    generations: Option<[u64; 2]>,
    #[serde(skip_serializing_if = "Option::is_none")]
    fence_leader: Option<u64>,
}

#[derive(serde::Serialize)]
struct InitialAuthority {
    node: u64,
    term: u64,
    leader: Option<u64>,
    epoch: u64,
    configuration_index: u64,
    eligible: bool,
}

impl InitialRefresh {
    pub(super) fn new(
        watch: u64,
        old: super::Authority,
        cut: super::RefreshCut,
        previous_generation: Option<u64>,
    ) -> Self {
        let authority = |a: super::Authority| InitialAuthority {
            node: cut.node,
            term: a.term,
            leader: (a.leader != 0).then_some(a.leader),
            epoch: a.epoch.value(),
            configuration_index: a.configuration_index,
            eligible: a.leader != 0,
        };
        Self {
            watch,
            source: if cut.fence_refusal.is_some() {
                "fence"
            } else {
                "pending"
            },
            reason: if cut.initial_generation.is_some() {
                "observed"
            } else if old.epoch == cut.authority.epoch {
                "configuration"
            } else {
                "epoch"
            },
            before: authority(old),
            after: authority(cut.authority),
            fence_leader: cut.initial_generation.and(cut.fence_leader),
            applied: cut.applied,
            commit: cut.commit,
            generations: previous_generation
                .zip(cut.initial_generation)
                .map(|(old, new)| [old, new]),
        }
    }
}

/// Coordinates sampled while the Raft apply lock is held. During application
/// `index` identifies the entry being processed and `applied` is the watermark
/// already published by the runtime.
#[derive(Clone, Copy, Debug, serde::Serialize)]
pub(in crate::read_index) struct PutWatchCut {
    node: u64,
    term: u64,
    leader: u64,
    epoch: u64,
    configuration_index: u64,
    applied: u64,
    commit: u64,
    index: u64,
}

impl PutWatchCut {
    pub(in crate::read_index) fn with_leader(mut self, leader: u64) -> Self {
        self.leader = leader;
        self
    }

    pub(in crate::read_index) fn capture<S: RaftLogStore>(
        state: &RaftRuntimeState<S>,
        index: Option<u64>,
    ) -> Self {
        let raft = &state.raw_node.raft;
        Self {
            node: raft.id,
            term: raft.term,
            leader: raft.leader_id,
            epoch: state.cluster.epoch().value(),
            configuration_index: state.reads.configuration_index,
            applied: state.applied_index,
            commit: raft.raft_log.committed,
            index: index.unwrap_or(state.applied_index),
        }
    }
}

/// Local Raft and applied metadata fields observed under the apply lock.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ReadIndexAuthority {
    /// Runtime that issued the read.
    pub node: u64,
    /// Current Raft term.
    pub term: u64,
    /// Current leader known to that runtime.
    pub leader: Option<u64>,
    /// Applied placement epoch.
    pub epoch: ClusterEpoch,
    /// Applied configuration watermark.
    pub configuration_index: u64,
    /// Local applied metadata watermark.
    pub applied_index: u64,
    /// Current Raft role.
    pub role: RaftRuntimeRole,
    /// Whether the node is eligible for election.
    pub promotable: bool,
    /// Whether the runtime uses safe ReadIndex.
    pub safe: bool,
    /// Whether the applied placement view is fenced.
    pub fenced: bool,
    /// Whether the runtime's actual ReadIndex authority check accepts this view.
    pub eligible: bool,
}

impl ReadIndexAuthority {
    fn capture<S: RaftLogStore>(state: &RaftRuntimeState<S>) -> Self {
        let raft = &state.raw_node.raft;
        Self {
            node: raft.id,
            term: raft.term,
            leader: NonZeroU64::new(raft.leader_id).map(NonZeroU64::get),
            epoch: state.cluster.epoch(),
            configuration_index: state.reads.configuration_index,
            applied_index: state.applied_index,
            role: raft.state.into(),
            promotable: raft.promotable(),
            safe: raft.read_only.option == ReadOnlyOption::Safe,
            fenced: state.partition_view_fenced,
            eligible: state.read_authority().is_some(),
        }
    }
}

/// Differences between issuance and retirement. Multiple fields can change together.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ReadIndexAuthorityChanges {
    /// An initially known leader is now unknown.
    pub leader_lost: bool,
    /// A different leader is known at retirement.
    pub leader_changed: bool,
    /// The term changed.
    pub term: bool,
    /// The configuration watermark changed.
    pub configuration_index: bool,
    /// The placement epoch changed.
    pub epoch: bool,
    /// The local authority check changed eligibility.
    pub eligible: bool,
}

impl ReadIndexAuthorityChanges {
    fn between(issued: ReadIndexAuthority, retired: ReadIndexAuthority) -> Self {
        Self {
            leader_lost: issued.leader.is_some() && retired.leader.is_none(),
            leader_changed: matches!((issued.leader, retired.leader), (Some(old), Some(new)) if old != new),
            term: issued.term != retired.term,
            configuration_index: issued.configuration_index != retired.configuration_index,
            epoch: issued.epoch != retired.epoch,
            eligible: issued.eligible != retired.eligible,
        }
    }
}

/// Reason the local reservation left the pending map.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ReadIndexRetirementReason {
    /// The original authority no longer authorizes the read.
    AuthorityChanged,
    /// A quorum index has been applied locally.
    Applied {
        /// The oneshot sender accepted the index.
        delivered: bool,
    },
    /// Dropping the request removed its still-pending reservation.
    CallerDropped,
}

/// State at reservation removal.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ReadIndexRetirement {
    /// Authority fields at removal, even when authority is unavailable.
    pub authority: ReadIndexAuthority,
    /// Field differences from issuance.
    pub changes: ReadIndexAuthorityChanges,
    /// The first quorum index seen by this requester, if one arrived.
    pub read_state_index: Option<NonZeroU64>,
    /// The path that removed the reservation.
    pub reason: ReadIndexRetirementReason,
    /// Generation of the same installed watch at retirement, if it is still live.
    pub put_generation: Option<u64>,
}

/// Result seen by the caller of this exact ReadIndex.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ReadIndexCallerOutcome {
    /// The caller has yet to complete or drop the request.
    Pending,
    /// The caller received the proof.
    Completed,
    /// The caller observed the closed completion channel.
    ChannelClosed,
    /// The caller dropped the request or waiting future.
    Dropped,
    /// The caller confirmed its timeout after the wait dropped.
    TimedOut,
}

/// Bounded observation joining an issued context with its retirement and caller.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ReadIndexDiagnostic {
    /// Random 16-byte context carried by Raft messages for this invocation.
    pub context: ReadContext,
    /// Authority when the invocation was issued.
    pub issued: ReadIndexAuthority,
    /// Watch, attempt number and authority generation of an installed PUT read.
    pub installed_put: Option<[u64; 3]>,
    /// Direct-route watch, authority generation, applied issue index and commit term.
    pub initial_put: Option<[u64; 4]>,
    /// Reservation retirement, when it has happened.
    pub retired: Option<ReadIndexRetirement>,
    /// Caller disposition.
    pub caller: ReadIndexCallerOutcome,
}

struct Observation {
    context: ReadContext,
    issued: ReadIndexAuthority,
    installed_put: Option<[u64; 3]>,
    initial_put: Option<[u64; 4]>,
    retired: OnceLock<ReadIndexRetirement>,
    caller: OnceLock<ReadIndexCallerOutcome>,
    caller_timeout: OnceLock<()>,
}

/// Owned handle to one observed request. The runtime keeps no finished history.
#[derive(Clone)]
pub struct ReadIndexObservation(Arc<Observation>);

impl ReadIndexObservation {
    pub(super) fn issued<S: RaftLogStore>(
        context: ReadContext,
        state: &RaftRuntimeState<S>,
        installed_put: Option<[u64; 3]>,
        initial: Option<&super::InitialPut>,
    ) -> Self {
        Self(Arc::new(Observation {
            context,
            issued: ReadIndexAuthority::capture(state),
            installed_put,
            initial_put: initial.and_then(|initial| {
                let cut = initial.cut?;
                Some([initial.watch_id, cut.generation, cut.index, cut.commit_term])
            }),
            retired: OnceLock::new(),
            caller: OnceLock::new(),
            caller_timeout: OnceLock::new(),
        }))
    }

    pub(super) fn retire<S: RaftLogStore>(
        &self,
        state: &RaftRuntimeState<S>,
        read_state_index: Option<NonZeroU64>,
        reason: ReadIndexRetirementReason,
        put_attempt: Option<&super::PutAttempt>,
        initial: Option<&super::InitialPut>,
    ) {
        let authority = ReadIndexAuthority::capture(state);
        let _ = self.0.retired.set(ReadIndexRetirement {
            authority,
            changes: ReadIndexAuthorityChanges::between(self.0.issued, authority),
            read_state_index,
            reason,
            put_generation: initial
                .and_then(|initial| state.initial_generation(initial))
                .or_else(|| {
                    self.0.installed_put.and_then(|_| {
                        put_attempt.and_then(|attempt| state.put_attempt_generation(attempt))
                    })
                }),
        });
    }

    pub(super) fn finish_caller(&self, outcome: ReadIndexCallerOutcome) {
        let _ = self.0.caller.set(outcome);
    }

    /// Record the reason supplied by the caller after its timeout returns.
    /// An ordinary drop and a timeout both drop the waiting future in Raft.
    pub fn mark_caller_timeout(&self) {
        if self.0.caller.get() == Some(&ReadIndexCallerOutcome::Dropped) {
            let _ = self.0.caller_timeout.set(());
        }
    }

    /// Read the bounded observation without locking the Raft runtime.
    pub fn snapshot(&self) -> ReadIndexDiagnostic {
        use ReadIndexCallerOutcome::{Dropped, Pending, TimedOut};
        let retired = self.0.retired.get().copied();
        // A send can wake the caller before Raft publishes the removal record.
        let caller = match (retired, self.0.caller.get().copied()) {
            (Some(_), Some(Dropped)) if self.0.caller_timeout.get().is_some() => TimedOut,
            (Some(_), Some(outcome)) => outcome,
            _ => Pending,
        };
        ReadIndexDiagnostic {
            context: self.0.context,
            issued: self.0.issued,
            installed_put: self.0.installed_put,
            initial_put: self.0.initial_put,
            retired,
            caller,
        }
    }
}

#[cfg(test)]
mod plan010_read {
    use super::*;

    #[test]
    fn individual_and_simultaneous_authority_changes_are_recognized_from_the_same_snapshots() {
        let issued = ReadIndexAuthority {
            node: 1,
            term: 7,
            leader: Some(1),
            epoch: ClusterEpoch::new(8),
            configuration_index: 2,
            applied_index: 9,
            role: RaftRuntimeRole::Leader,
            promotable: true,
            safe: true,
            fenced: false,
            eligible: true,
        };
        let empty = ReadIndexAuthorityChanges::default();
        for (retired, expected) in [
            (
                ReadIndexAuthority {
                    applied_index: 10,
                    ..issued
                },
                empty,
            ),
            (
                ReadIndexAuthority {
                    leader: None,
                    role: RaftRuntimeRole::Follower,
                    eligible: false,
                    ..issued
                },
                ReadIndexAuthorityChanges {
                    leader_lost: true,
                    eligible: true,
                    ..empty
                },
            ),
            (
                ReadIndexAuthority {
                    leader: Some(2),
                    role: RaftRuntimeRole::Follower,
                    ..issued
                },
                ReadIndexAuthorityChanges {
                    leader_changed: true,
                    ..empty
                },
            ),
            (
                ReadIndexAuthority { term: 8, ..issued },
                ReadIndexAuthorityChanges {
                    term: true,
                    ..empty
                },
            ),
            (
                ReadIndexAuthority {
                    configuration_index: 9,
                    ..issued
                },
                ReadIndexAuthorityChanges {
                    configuration_index: true,
                    ..empty
                },
            ),
            (
                ReadIndexAuthority {
                    epoch: ClusterEpoch::new(9),
                    ..issued
                },
                ReadIndexAuthorityChanges {
                    epoch: true,
                    ..empty
                },
            ),
            (
                ReadIndexAuthority {
                    fenced: true,
                    eligible: false,
                    ..issued
                },
                ReadIndexAuthorityChanges {
                    eligible: true,
                    ..empty
                },
            ),
            (
                ReadIndexAuthority {
                    leader: Some(3),
                    term: 8,
                    configuration_index: 9,
                    epoch: ClusterEpoch::new(9),
                    fenced: true,
                    eligible: false,
                    role: RaftRuntimeRole::Follower,
                    ..issued
                },
                ReadIndexAuthorityChanges {
                    leader_lost: false,
                    leader_changed: true,
                    term: true,
                    configuration_index: true,
                    epoch: true,
                    eligible: true,
                },
            ),
        ] {
            assert_eq!(
                ReadIndexAuthorityChanges::between(issued, retired),
                expected
            );
        }
    }
}
