//! Request-scoped safe ReadIndex for the applied metadata state machine.

use std::collections::{BTreeMap, VecDeque};
use std::num::NonZeroU64;
use std::sync::{Arc, OnceLock};

use hydracache::{CacheError, ClusterEpoch, PartitionValuePrefix, PrimaryRebalanceCommand};
use raft::{ReadOnlyOption, ReadState};
use tokio::sync::oneshot;
use tokio::time::{Duration, Instant};

use super::{
    command_id_for, to_cache_error, MessageType, RaftLogStore, RaftMessage, RaftMetadataCommand,
    RaftMetadataCommandEnvelope, RaftMetadataRuntime, RaftPartitionSnapshot, RaftRuntimeState,
    RaftWireMessage, StateRole,
};

const MAX_PENDING_READS: usize = 256;
const FORWARDED_READ_RETENTION: Duration = Duration::from_secs(1);
type ReadContext = [u8; 16];
type InitialPutFenceRefusal<'a, S> = (RaftFenceRefusal, Option<Box<RaftReadIndexRefresh<'a, S>>>);
type InitialPutFenceResult<'a, S, T> =
    Result<(T, RaftValueWriteFence<'a, S>), InitialPutFenceRefusal<'a, S>>;
#[path = "put_continuity.rs"]
pub(super) mod put_continuity;
use put_continuity::{
    InitialPut, InitialPutCut, PutAttempt, RaftPutCandidate, RaftPutContinuation,
    RaftPutRedelivery, RaftPutWatch,
};

#[cfg(feature = "od7-read-trace")]
use super::od7_read_trace as trace;

#[cfg(feature = "od7-read-trace")]
#[path = "read_index_diagnostics.rs"]
pub(super) mod diagnostics;
#[cfg(feature = "od7-read-trace")]
use diagnostics::{ReadIndexCallerOutcome, ReadIndexObservation, ReadIndexRetirementReason};

#[cfg(feature = "od7-read-trace")]
#[path = "put_epoch_probe.rs"]
pub(super) mod put_epoch_probe;
#[cfg(feature = "od7-read-trace")]
#[path = "put_progress.rs"]
pub(super) mod put_progress;

#[derive(Clone, Copy, PartialEq, Eq)]
#[cfg_attr(feature = "od7-read-trace", derive(Debug, serde::Serialize))]
struct Authority {
    term: u64,
    leader: u64,
    epoch: ClusterEpoch,
    configuration_index: u64,
}

fn one_epoch_later(old: Authority, new: Authority) -> bool {
    old.epoch.value().checked_add(1) == Some(new.epoch.value())
        && Authority {
            epoch: new.epoch,
            ..old
        } == new
}

enum ReadIndexMode<'a> {
    Ordinary,
    InitialPut(ClusterEpoch, Option<InitialPut>),
    ObservedInitial {
        initial: InitialPut,
        previous: Option<ReadContext>,
        deadline: Instant,
        waited: bool,
        route: &'a dyn Fn(&RaftPartitionSnapshot) -> bool,
    },
    ConfirmPut(&'a mut RaftPutCandidate),
    ContinuePut(&'a mut RaftPutContinuation),
    RedeliverPut(&'a mut RaftPutRedelivery),
    Refresh {
        expected: Authority,
        old: ReadContext,
        initial: Option<InitialPut>,
    },
}

struct PendingRead {
    authority: Authority,
    index: Option<NonZeroU64>,
    completed: oneshot::Sender<NonZeroU64>,
    refresh: Option<Arc<OnceLock<RefreshCut>>>,
    initial: Option<InitialPut>,
    put_attempt: Option<PutAttempt>,
    #[cfg(feature = "od7-read-trace")]
    observation: Option<ReadIndexObservation>,
    #[cfg(feature = "od7-read-trace")]
    issued_at: Option<std::time::Instant>,
    #[cfg(feature = "od7-read-trace")]
    read_state_at: Option<std::time::Instant>,
}

#[derive(Clone, Copy)]
struct RefreshCut {
    authority: Authority,
    #[cfg(feature = "od7-read-trace")]
    node: u64,
    #[cfg(feature = "od7-read-trace")]
    applied: u64,
    #[cfg(feature = "od7-read-trace")]
    commit: u64,
    #[cfg(feature = "od7-read-trace")]
    fence_refusal: Option<RaftFenceRefusal>,
    #[cfg(feature = "od7-read-trace")]
    fence_leader: Option<u64>,
    #[cfg(feature = "od7-read-trace")]
    initial_generation: Option<u64>,
}

impl RefreshCut {
    fn capture<S: RaftLogStore>(
        state: &RaftRuntimeState<S>,
        authority: Authority,
        fence_refusal: Option<RaftFenceRefusal>,
    ) -> Self {
        #[cfg(not(feature = "od7-read-trace"))]
        let _ = (state, fence_refusal);
        Self {
            authority,
            #[cfg(feature = "od7-read-trace")]
            node: state.raw_node.raft.id,
            #[cfg(feature = "od7-read-trace")]
            applied: state.applied_index,
            #[cfg(feature = "od7-read-trace")]
            commit: state.raw_node.raft.raft_log.committed,
            #[cfg(feature = "od7-read-trace")]
            fence_refusal,
            #[cfg(feature = "od7-read-trace")]
            fence_leader: fence_refusal.map(|_| state.raw_node.raft.leader_id),
            #[cfg(feature = "od7-read-trace")]
            initial_generation: None,
        }
    }

    fn observed_initial<S: RaftLogStore>(
        state: &RaftRuntimeState<S>,
        (authority, generation): (Authority, u64),
        refusal: Option<RaftFenceRefusal>,
    ) -> Self {
        let cut = Self::capture(state, authority, refusal);
        #[cfg(not(feature = "od7-read-trace"))]
        let _ = generation;
        Self {
            #[cfg(feature = "od7-read-trace")]
            initial_generation: Some(generation),
            ..cut
        }
    }
}

#[derive(Default)]
pub(super) struct ReadIndexes {
    pending: BTreeMap<ReadContext, PendingRead>,
    forwarded: BTreeMap<ReadContext, Instant>,
    pub(super) configuration_index: u64,
}

/// Why a safe Raft read could not be issued or used.
#[derive(Debug)]
pub enum RaftReadIndexError {
    /// Leadership, membership, or the applied view cannot authorize the read.
    Unavailable,
    /// The original direct PUT registration is intact but cannot issue yet.
    WaitForPutLeader,
    /// The local runtime or leader has reached the pending-read bound.
    Busy,
    /// Failure to initialize or drive Raft.
    Runtime(CacheError),
}

/// Result of admitting an observed cancellation under the Raft lock.
pub enum RaftPrimaryCancelProposal {
    Submitted,
    Stale,
    Expired,
}

/// One pending invocation. Dropping it releases the local Raft reservation.
pub struct RaftReadIndexRequest<'a, S: RaftLogStore> {
    runtime: &'a RaftMetadataRuntime<S>,
    context: ReadContext,
    authority: Authority,
    completed: oneshot::Receiver<NonZeroU64>,
    refresh: Option<Arc<OnceLock<RefreshCut>>>,
    initial: Option<InitialPut>,
    put_attempt: Option<PutAttempt>,
    #[cfg(feature = "od7-read-trace")]
    observation: Option<ReadIndexObservation>,
}

/// A one-use ReadIndex result from this runtime, after local metadata application.
pub struct RaftReadIndexProof<'a, S: RaftLogStore> {
    runtime: &'a RaftMetadataRuntime<S>,
    authority: Authority,
    index: NonZeroU64,
    context: ReadContext,
    put_attempt: Option<PutAttempt>,
    initial: Option<InitialPut>,
    #[cfg(feature = "od7-read-trace")]
    fence_trace: std::sync::OnceLock<RaftFenceTrace>,
}

/// One diagnostic PUT stops at its first refused check. Capture the term and
/// epoch at that cut, never by querying the runtime after releasing its lock.
#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Default)]
pub struct RaftFenceTrace(Arc<std::sync::OnceLock<FenceFailure>>);

#[cfg(feature = "od7-read-trace")]
struct FenceFailure {
    stamp: (u64, u64),
    reason: RaftFenceRefusal,
}

/// Facts from the same critical section as a refused write check.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
#[cfg_attr(
    feature = "od7-read-trace",
    derive(serde::Serialize, serde::Deserialize),
    serde(deny_unknown_fields)
)]
pub struct RaftFenceRefusal {
    /// The term differs from the original proof.
    pub term_changed: bool,
    /// The placement epoch differs from the original proof.
    pub epoch_changed: bool,
    /// The known leader changed or disappeared.
    pub leader_changed: bool,
    /// The applied configuration differs from the original proof.
    pub configuration_changed: bool,
    /// The local runtime cannot currently authorize a safe read.
    pub ineligible: bool,
    /// Local application is behind the proof watermark.
    pub behind: bool,
    /// Authority passed but the write prerequisites failed.
    pub precondition: bool,
}

impl RaftFenceRefusal {
    /// This refusal can be reconsidered with a fresh watched PUT proof.
    pub fn permits_put_continuation(&self) -> bool {
        (self.epoch_changed || self.configuration_changed)
            && !self.term_changed
            && !self.leader_changed
            && !self.ineligible
            && !self.behind
            && !self.precondition
    }
}

#[cfg(feature = "od7-read-trace")]
impl RaftFenceTrace {
    /// Only a stamp. A leader, configuration or eligibility change can also
    /// invalidate the proof without changing either of these fields.
    pub fn last_refusal(&self) -> Option<(u64, u64)> {
        self.0.get().map(|record| record.stamp)
    }

    /// The first refused check of the tracked invocation, if any.
    pub fn refusal(&self) -> Option<RaftFenceRefusal> {
        self.0.get().map(|record| record.reason)
    }
}

/// Local authority for an owner write across a durability wait. It retains
/// the same term, leader, configuration, epoch and applied proof watermark.
pub struct RaftValueWriteFence<'a, S: RaftLogStore>(RaftReadIndexProof<'a, S>);

impl<S: RaftLogStore> RaftMetadataRuntime<S> {
    /// Sample the applied view and whether the PUT proposal's configuration has changed.
    pub fn put_reply_snapshot(
        &self,
        proposal_configuration: u64,
    ) -> Option<(RaftPartitionSnapshot, bool)> {
        let state = self.raft.lock().expect("raft metadata state poisoned");
        Some((
            state.partition_snapshot()?,
            state.reads.configuration_index != proposal_configuration,
        ))
    }

    /// Capture an active wave's applied view and voter configuration log index
    /// together on the leader. Skip snapshot materialization with no active head.
    /// The index also fences a configuration change away and back.
    pub fn leader_active_primary_wave_snapshot(&self) -> Option<(Arc<RaftPartitionSnapshot>, u64)> {
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        if state.raw_node.raft.state != StateRole::Leader
            || state
                .primary_rebalance
                .as_ref()
                .and_then(|wave| wave.head())
                .is_none()
        {
            return None;
        }
        let authority = state.read_authority()?;
        Some((
            state.cached_partition_snapshot()?,
            authority.configuration_index,
        ))
    }

    /// Issue a fresh safe ReadIndex and return messages to deliver through the
    /// normal Raft transport. The caller must bound the lifetime of the request.
    pub fn begin_read_index(
        &self,
    ) -> Result<(RaftReadIndexRequest<'_, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        self.issue_read_index_inner(
            ReadIndexMode::Ordinary,
            #[cfg(feature = "od7-read-trace")]
            false,
        )
    }

    /// Issue the initial read for a direct PUT routed at the given epoch.
    /// Only a pending read issued at that epoch can yield a refresh permit.
    pub fn begin_initial_put_read_index(
        &self,
        epoch: ClusterEpoch,
    ) -> Result<(RaftReadIndexRequest<'_, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        self.issue_read_index_inner(
            ReadIndexMode::InitialPut(epoch, None),
            #[cfg(feature = "od7-read-trace")]
            false,
        )
    }

    /// Issue the initial PUT read with a request-local diagnostic.
    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn begin_initial_put_read_index_observed(
        &self,
        epoch: ClusterEpoch,
    ) -> Result<(RaftReadIndexRequest<'_, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        self.issue_read_index_inner(ReadIndexMode::InitialPut(epoch, None), true)
    }

    /// Begin the pre-prepare proof for a direct PUT with a live registration.
    pub fn begin_watched_initial_put_read_index(
        &self,
        epoch: ClusterEpoch,
        watch: &put_continuity::RaftPutWatch<'_, S>,
        #[cfg(feature = "od7-read-trace")] observe: bool,
    ) -> Result<(RaftReadIndexRequest<'_, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        let initial = watch
            .initial_put(self)
            .ok_or(RaftReadIndexError::Unavailable)?;
        self.issue_read_index_inner(
            ReadIndexMode::InitialPut(epoch, Some(initial)),
            #[cfg(feature = "od7-read-trace")]
            observe,
        )
    }

    /// Issue the initial proof for an eligible direct route, or report a leader wait.
    /// Reauthorization runs under the apply lock and must not reenter Raft.
    pub fn begin_observed_initial_put(
        &self,
        watch: &RaftPutWatch<'_, S>,
        deadline: Instant,
        waited: bool,
        route: &dyn Fn(&RaftPartitionSnapshot) -> bool,
        #[cfg(feature = "od7-read-trace")] observe: bool,
    ) -> Result<(RaftReadIndexRequest<'_, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        let initial = watch
            .initial_put(self)
            .ok_or(RaftReadIndexError::Unavailable)?;
        self.issue_read_index_inner(
            ReadIndexMode::ObservedInitial {
                initial,
                previous: None,
                deadline,
                waited,
                route,
            },
            #[cfg(feature = "od7-read-trace")]
            observe,
        )
    }

    /// Issue a read and attach a request-local diagnostic before Raft can finish it.
    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn begin_read_index_observed(
        &self,
    ) -> Result<(RaftReadIndexRequest<'_, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        self.issue_read_index_inner(ReadIndexMode::Ordinary, true)
    }

    fn issue_read_index_inner(
        &self,
        mode: ReadIndexMode<'_>,
        #[cfg(feature = "od7-read-trace")] observe: bool,
    ) -> Result<(RaftReadIndexRequest<'_, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        let mut context = ReadContext::default();
        getrandom::fill(&mut context)
            .map_err(|error| RaftReadIndexError::Runtime(CacheError::Backend(error.to_string())))?;
        #[cfg(feature = "od7-read-trace")]
        let lock_started = trace::start();
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        #[cfg(feature = "od7-read-trace")]
        let lock_ns = trace::elapsed_ns(lock_started);
        let mut observed_initial = if let ReadIndexMode::ObservedInitial {
            initial,
            previous,
            deadline,
            waited,
            route,
        } = &mode
        {
            if *previous == Some(context) {
                return Err(RaftReadIndexError::Unavailable);
            }
            state
                .initial_status(initial, *previous, *deadline, *waited, *route)?
                .map(|cut| {
                    let mut initial = initial.clone();
                    initial.cut = Some(cut);
                    initial.reissued = previous.is_some();
                    initial
                })
        } else {
            None
        };
        let authority = state
            .read_authority()
            .ok_or(RaftReadIndexError::Unavailable)?;
        mode.check(authority, context)?;
        match &mode {
            ReadIndexMode::ConfirmPut(candidate) if !candidate.can_begin(&state, authority) => {
                return Err(RaftReadIndexError::Unavailable);
            }
            ReadIndexMode::ContinuePut(permit) if !permit.can_begin(&state, authority) => {
                return Err(RaftReadIndexError::Unavailable);
            }
            ReadIndexMode::RedeliverPut(permit) if !permit.can_begin(&state, authority) => {
                return Err(RaftReadIndexError::Unavailable);
            }
            ReadIndexMode::InitialPut(_, Some(initial))
                if state.initial_put_prepare_started(initial) =>
            {
                return Err(RaftReadIndexError::Unavailable);
            }
            ReadIndexMode::Refresh {
                initial: Some(initial),
                ..
            } if !state.allows_initial_put(initial, authority, None) => {
                return Err(RaftReadIndexError::Unavailable);
            }
            _ => {}
        }
        if state.reads.pending.len() >= MAX_PENDING_READS
            || state.raw_node.raft.read_only.pending_read_count() >= MAX_PENDING_READS
            || state.reads.pending.contains_key(&context)
            || state
                .raw_node
                .raft
                .read_only
                .pending_read_index
                .contains_key(context.as_slice())
        {
            return Err(RaftReadIndexError::Busy);
        }
        if observed_initial
            .as_ref()
            .and_then(|initial| initial.cut)
            .is_some_and(|cut| Instant::now() >= cut.deadline)
        {
            return Err(RaftReadIndexError::Unavailable);
        }

        let (initial, allow_refresh) = match &mode {
            ReadIndexMode::InitialPut(epoch, initial) => {
                let mut initial = initial.clone();
                if let Some(initial) = &mut initial {
                    initial.epoch_available = *epoch == authority.epoch;
                }
                let allow = initial.is_some() || *epoch == authority.epoch;
                (initial, allow)
            }
            ReadIndexMode::Refresh { initial, .. } => (initial.clone(), initial.is_some()),
            ReadIndexMode::ObservedInitial { .. } => {
                if let Some(initial) = &mut observed_initial {
                    state.bind_initial_context(initial, context);
                }
                let allow = observed_initial.is_some();
                (observed_initial, allow)
            }
            _ => (None, false),
        };
        let refresh = allow_refresh.then(|| Arc::new(OnceLock::new()));
        #[cfg(feature = "od7-read-trace")]
        let installed_put = match &mode {
            ReadIndexMode::ContinuePut(permit) => permit.trace_read_binding(),
            ReadIndexMode::RedeliverPut(permit) => Some(permit.trace_binding().1),
            _ => None,
        };
        let put_attempt = match mode {
            ReadIndexMode::ConfirmPut(candidate) => Some(candidate.bind_context(context)),
            ReadIndexMode::ContinuePut(permit) => Some(permit.bind_context(context)),
            ReadIndexMode::RedeliverPut(permit) => Some(permit.bind_context(context)),
            _ => None,
        };
        let (sender, completed) = oneshot::channel();
        #[cfg(feature = "od7-read-trace")]
        let observation = observe.then(|| {
            ReadIndexObservation::issued(context, &state, installed_put, initial.as_ref())
        });
        state.reads.pending.insert(
            context,
            PendingRead {
                authority,
                index: None,
                completed: sender,
                refresh: refresh.clone(),
                initial: initial.clone(),
                put_attempt: put_attempt.clone(),
                #[cfg(feature = "od7-read-trace")]
                observation: observation.clone(),
                #[cfg(feature = "od7-read-trace")]
                issued_at: trace::start(),
                #[cfg(feature = "od7-read-trace")]
                read_state_at: None,
            },
        );
        #[cfg(feature = "od7-read-trace")]
        let is_leader = state.raw_node.raft.state == StateRole::Leader;
        #[cfg(feature = "od7-read-trace")]
        trace::h6::event(
            "raft_read_begin",
            context,
            format_args!(
                "{}\t{}\t{}\t{}",
                state.raw_node.raft.id,
                authority.leader,
                authority.term,
                authority.epoch.value(),
            ),
        );
        state.raw_node.read_index(context.to_vec());
        state.check_put_authority();
        #[cfg(feature = "od7-read-trace")]
        let ready_started = trace::start();
        #[cfg(feature = "od7-read-trace")]
        let (flush_before, flush_ns_before) = trace::flush_totals();
        let outbound = state.drain_ready().map_err(|error| {
            state.cancel_read_index(
                &context,
                #[cfg(feature = "od7-read-trace")]
                ReadIndexRetirementReason::CallerDropped,
            );
            RaftReadIndexError::Runtime(error)
        })?;
        #[cfg(feature = "od7-read-trace")]
        {
            let ready_ns = trace::elapsed_ns(ready_started);
            let (flushes, flush_ns) = trace::flush_totals();
            drop(state);
            trace::record(
                "begin",
                Some(context),
                format_args!(
                    "{is_leader}\t{lock_ns}\t{ready_ns}\t{}\t{}\t{}",
                    flushes - flush_before,
                    flush_ns - flush_ns_before,
                    outbound.len()
                ),
            );
        }
        Ok((
            RaftReadIndexRequest {
                runtime: self,
                context,
                authority,
                completed,
                refresh,
                initial,
                put_attempt,
                #[cfg(feature = "od7-read-trace")]
                observation,
            },
            outbound,
        ))
    }
}

impl ReadIndexMode<'_> {
    fn check(&self, authority: Authority, context: ReadContext) -> Result<(), RaftReadIndexError> {
        if let Self::Refresh { expected, old, .. } = self {
            if authority != *expected || *old == context {
                return Err(RaftReadIndexError::Unavailable);
            }
        }
        Ok(())
    }
}

/// A single-use permit for a different context, never a proof of authority.
pub struct RaftReadIndexRefresh<'a, S: RaftLogStore> {
    runtime: &'a RaftMetadataRuntime<S>,
    previous: Authority,
    cut: RefreshCut,
    old: ReadContext,
    initial: Option<InitialPut>,
}

impl<'a, S: RaftLogStore> RaftReadIndexRefresh<'a, S> {
    /// Whether this token records retirement for a continuously observed direct PUT.
    pub fn observed_initial(&self) -> bool {
        self.initial
            .as_ref()
            .is_some_and(|initial| initial.cut.is_some())
    }

    /// Use the retirement witness to request admission at the current observed cut.
    pub fn begin_observed_initial(
        &self,
        deadline: Instant,
        waited: bool,
        route: &dyn Fn(&RaftPartitionSnapshot) -> bool,
        #[cfg(feature = "od7-read-trace")] observe: bool,
    ) -> Result<(RaftReadIndexRequest<'a, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        let initial = self
            .initial
            .as_ref()
            .filter(|initial| initial.cut.is_some())
            .ok_or(RaftReadIndexError::Unavailable)?;
        self.runtime.issue_read_index_inner(
            ReadIndexMode::ObservedInitial {
                initial: initial.clone(),
                previous: Some(self.old),
                deadline,
                waited,
                route,
            },
            #[cfg(feature = "od7-read-trace")]
            observe,
        )
    }

    /// The epoch recorded when the previous request or initial fence was refused.
    pub fn epoch(&self) -> ClusterEpoch {
        self.cut.authority.epoch
    }

    /// Leader recorded at the cut that permits a new request.
    pub fn leader_id(&self) -> u64 {
        self.cut.authority.leader
    }

    /// Whether this permit spends the shared route update.
    pub fn changes_epoch(&self) -> bool {
        self.previous.epoch != self.cut.authority.epoch
    }

    /// The context bound to the permit, for tracing the linked attempts.
    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_previous_context(&self) -> ReadContext {
        self.old
    }

    /// Evidence of a registration-bound permission to replace a proof.
    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_initial_refresh(&self) -> Option<impl serde::Serialize> {
        let initial = self.initial.as_ref()?;
        Some(diagnostics::InitialRefresh::new(
            initial.watch_id,
            self.previous,
            self.cut,
            initial.cut.map(|cut| cut.generation),
        ))
    }

    /// The classified fence failure and authority from the permit's apply cut.
    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_fence_refusal(&self) -> Option<(RaftFenceRefusal, (u64, u64))> {
        Some((
            self.cut.fence_refusal?,
            (self.cut.authority.term, self.cut.authority.epoch.value()),
        ))
    }

    /// Consume the permit and issue a read at its recorded authority.
    pub fn begin(
        self,
    ) -> Result<(RaftReadIndexRequest<'a, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        self.begin_inner(
            #[cfg(feature = "od7-read-trace")]
            false,
        )
    }

    /// Consume the permit and issue a read with a request-local diagnostic.
    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn begin_observed(
        self,
    ) -> Result<(RaftReadIndexRequest<'a, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        self.begin_inner(true)
    }

    fn begin_inner(
        self,
        #[cfg(feature = "od7-read-trace")] observe: bool,
    ) -> Result<(RaftReadIndexRequest<'a, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        if self.observed_initial() {
            return Err(RaftReadIndexError::Unavailable);
        }
        let mut initial = self.initial;
        if let Some(initial) = &mut initial {
            initial.reissued = true;
        }
        self.runtime.issue_read_index_inner(
            ReadIndexMode::Refresh {
                expected: self.cut.authority,
                old: self.old,
                initial,
            },
            #[cfg(feature = "od7-read-trace")]
            observe,
        )
    }
}

impl<'a, S: RaftLogStore> RaftReadIndexRequest<'a, S> {
    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_context(&self) -> ReadContext {
        self.context
    }

    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_observation(&self) -> Option<ReadIndexObservation> {
        self.observation.clone()
    }

    /// Complete the initial read or return its recorded permit.
    /// Every other failure leaves the caller without a permit.
    pub async fn complete_initial_put(
        mut self,
    ) -> Result<RaftReadIndexProof<'a, S>, Option<RaftReadIndexRefresh<'a, S>>> {
        let slot = self.refresh.take();
        let runtime = self.runtime;
        let old = self.context;
        let previous = self.authority;
        let initial = self.initial.clone();
        self.complete().await.map_err(|_| {
            slot.and_then(|slot| slot.get().copied())
                .map(|cut| RaftReadIndexRefresh {
                    runtime,
                    previous,
                    cut,
                    old,
                    initial,
                })
        })
    }

    /// Wait for the safe quorum result and its local applied metadata prefix.
    pub async fn complete(mut self) -> Result<RaftReadIndexProof<'a, S>, RaftReadIndexError> {
        #[cfg(feature = "od7-read-trace")]
        trace::h6::event("proof_wait_start", self.context, format_args!(""));
        let index = (&mut self.completed).await;
        #[cfg(feature = "od7-read-trace")]
        trace::h6::event(
            "proof_wait_resumed",
            self.context,
            format_args!("{}", index.is_ok()),
        );
        #[cfg(feature = "od7-read-trace")]
        if let Some(observation) = &self.observation {
            observation.finish_caller(if index.is_ok() {
                ReadIndexCallerOutcome::Completed
            } else {
                ReadIndexCallerOutcome::ChannelClosed
            });
        }
        let index = index.map_err(|_| RaftReadIndexError::Unavailable)?;
        Ok(RaftReadIndexProof {
            runtime: self.runtime,
            authority: self.authority,
            index,
            context: self.context,
            put_attempt: self.put_attempt.take(),
            initial: self.initial.take(),
            #[cfg(feature = "od7-read-trace")]
            fence_trace: std::sync::OnceLock::new(),
        })
    }
}

impl<S: RaftLogStore> Drop for RaftReadIndexRequest<'_, S> {
    fn drop(&mut self) {
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.cancel_read_index(
            &self.context,
            #[cfg(feature = "od7-read-trace")]
            ReadIndexRetirementReason::CallerDropped,
        );
        #[cfg(feature = "od7-read-trace")]
        if let Some(observation) = &self.observation {
            observation.finish_caller(ReadIndexCallerOutcome::Dropped);
        }
    }
}

impl<'a, S: RaftLogStore> RaftReadIndexProof<'a, S> {
    fn initial_cut(&self) -> Option<InitialPutCut> {
        self.initial.as_ref()?.cut
    }

    /// A newly admitted initial proof needs the trusted route checked again at the fence.
    pub fn reauthorizes_initial_route(&self) -> bool {
        self.initial_cut().is_some_and(|cut| cut.reauthorize)
    }

    /// Whether the proof belongs to the initial direct-route registration.
    pub fn is_observed_initial(&self) -> bool {
        self.initial_cut().is_some()
    }

    /// Term of the quorum proof, revalidated while consuming it.
    pub fn term(&self) -> u64 {
        self.authority.term
    }

    /// Obtain the applied view for readiness only while this initial proof is current.
    pub fn initial_readiness_snapshot(&self) -> Option<Arc<RaftPartitionSnapshot>> {
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        if self.initial_cut().is_some()
            && (self.authority_refusal(&state).is_some() || !self.initial_ready(&state))
        {
            return None;
        }
        state.cached_partition_snapshot()
    }

    pub(super) fn initial_ready(&self, state: &RaftRuntimeState<S>) -> bool {
        self.initial.as_ref().is_none_or(|initial| {
            state.initial_proof_current(initial, self.context, self.index.get())
        })
    }

    /// Skip a readiness probe if an applied transition retired this initial proof.
    /// The caller still consumes the proof under the Raft lock at installation.
    pub fn initial_readiness_retired(&self) -> bool {
        self.initial
            .as_ref()
            .and_then(|initial| initial.probe_retired.as_ref())
            .is_some_and(|retired| retired.load(std::sync::atomic::Ordering::Acquire))
    }

    /// Applied placement epoch established by this proof.
    pub fn epoch(&self) -> ClusterEpoch {
        self.authority.epoch
    }

    /// Leader in the proof's authority, revalidated by the write fence.
    pub fn leader_id(&self) -> u64 {
        self.authority.leader
    }

    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_context(&self) -> ReadContext {
        self.context
    }

    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_authority(&self) -> (u64, u64) {
        (self.authority.term, self.authority.epoch.value())
    }

    /// Proof index and authority that PUT confirmation matches under the apply lock.
    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_confirmation(&self) -> (u64, u64, u64) {
        (
            self.index.get(),
            self.authority.leader,
            self.authority.configuration_index,
        )
    }

    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_fence_checks(&self) -> RaftFenceTrace {
        self.fence_trace
            .get_or_init(RaftFenceTrace::default)
            .clone()
    }

    fn refusal(&self, state: &RaftRuntimeState<S>, precondition: bool) -> RaftFenceRefusal {
        let raft = &state.raw_node.raft;
        let epoch = state.cluster.epoch();
        let reason = RaftFenceRefusal {
            term_changed: raft.term != self.authority.term,
            epoch_changed: epoch != self.authority.epoch,
            leader_changed: raft.leader_id != self.authority.leader,
            configuration_changed: state.reads.configuration_index
                != self.authority.configuration_index,
            ineligible: state.read_authority().is_none(),
            behind: state.applied_index < self.index.get(),
            precondition,
        };
        #[cfg(feature = "od7-read-trace")]
        if let Some(trace) = self.fence_trace.get() {
            let _ = trace.0.set(FenceFailure {
                stamp: (raft.term, epoch.value()),
                reason,
            });
        }
        reason
    }

    /// Check the authority again and consume the proof under the Raft apply lock.
    /// The caller holds the value lane and supplies a short synchronous callback
    /// that does not reenter this runtime.
    pub fn with_snapshot<T>(
        self,
        action: impl FnOnce(Arc<RaftPartitionSnapshot>, NonZeroU64) -> T,
    ) -> Result<T, RaftReadIndexError> {
        self.inspect_snapshot(action)
    }

    /// Submit the existing wave cancellation while the proof, leadership,
    /// configuration and caller's expected head still agree under the apply
    /// lock. The callbacks are synchronous and must not reenter Raft.
    /// The deadline and response counter are checked at proposal admission.
    pub fn cancel_primary_wave_if(
        self,
        id: ClusterEpoch,
        configuration_index: u64,
        deadline: Instant,
        matches: impl FnOnce(&RaftPartitionSnapshot) -> bool,
        source_allows_cancel: impl FnOnce() -> bool,
    ) -> Result<RaftPrimaryCancelProposal, RaftReadIndexError> {
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        self.check_authority(&state)?;
        if state.raw_node.raft.state != StateRole::Leader
            || self.authority.configuration_index != configuration_index
        {
            return Ok(RaftPrimaryCancelProposal::Stale);
        }
        let snapshot = state
            .cached_partition_snapshot()
            .ok_or(RaftReadIndexError::Unavailable)?;
        if snapshot.applied_index != snapshot.commit_index || !matches(&snapshot) {
            return Ok(RaftPrimaryCancelProposal::Stale);
        }
        let command = RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Cancel {
            id,
            at_epoch: snapshot.epoch,
        });
        let envelope = RaftMetadataCommandEnvelope {
            command_id: command_id_for(&command),
            command,
        };
        let mut refusal = RaftPrimaryCancelProposal::Stale;
        let result = state
            .commit_command_if(envelope, || {
                // This check decides under the Raft mutex. A later ACK follows the decision;
                // an applied Cancel preserves certified data.
                if !source_allows_cancel() {
                    return false;
                }
                let expired = Instant::now() >= deadline;
                if expired {
                    refusal = RaftPrimaryCancelProposal::Expired;
                }
                !expired
            })
            .map_err(RaftReadIndexError::Runtime)?;
        Ok(if result.is_some() {
            RaftPrimaryCancelProposal::Submitted
        } else {
            refusal
        })
    }

    /// Validate and install an owner write under the apply lock, then hand the
    /// caller a fence for checking authority after the local durability wait.
    pub fn with_value_write_fence<T>(
        self,
        install: impl FnOnce(Arc<RaftPartitionSnapshot>, NonZeroU64) -> T,
    ) -> Result<(T, RaftValueWriteFence<'a, S>), RaftReadIndexError> {
        // A proof issued for a watched PUT must go through that watch.
        if self.put_attempt.is_some() || self.initial.is_some() {
            return Err(RaftReadIndexError::Unavailable);
        }
        let result = self.inspect_snapshot(install)?;
        Ok((result, RaftValueWriteFence(self)))
    }

    /// The initial PUT fence can return a permit only before running the callback.
    /// The refusal and permit are captured under the same apply lock.
    pub fn with_initial_put_fence<T>(
        self,
        install: impl FnOnce(Arc<RaftPartitionSnapshot>, NonZeroU64) -> T,
    ) -> InitialPutFenceResult<'a, S, T> {
        self.with_initial_put_install(None, install, |_| None)
            .map(|((result, _), fence)| (result, fence))
    }

    /// Record a direct PUT's fresh installed certificate under the same lock as its callback.
    /// The caller must complete its journal flush before using the installed watch.
    pub fn with_initial_put_install<T>(
        self,
        watch: Option<&RaftPutWatch<'_, S>>,
        install: impl FnOnce(Arc<RaftPartitionSnapshot>, NonZeroU64) -> T,
        fresh_certificate: impl FnOnce(&T) -> Option<PartitionValuePrefix>,
    ) -> InitialPutFenceResult<'a, S, (T, bool)> {
        if self.put_attempt.is_some()
            || self.initial.as_ref().is_some_and(|initial| {
                initial.cut.is_some()
                    && watch.is_none_or(|watch| !watch.matches_initial(initial, self.runtime))
            })
        {
            return Err((
                RaftFenceRefusal {
                    precondition: true,
                    ..RaftFenceRefusal::default()
                },
                None,
            ));
        }
        let result = self.inspect_snapshot_inner(
            |state, snapshot, index| {
                let result = install(snapshot.clone(), index);
                let watching_install = watch.is_some_and(|watch| {
                    fresh_certificate(&result).is_some_and(|prefix| {
                        watch.record_fresh_install(state, &self, &snapshot, prefix)
                    })
                });
                if self.initial_cut().is_some_and(|cut| !cut.reauthorize) {
                    if let Some(watch) = watch {
                        watch.release_ordinary_owner_only_initial(state);
                    }
                }
                (result, watching_install)
            },
            self.initial.as_ref(),
            |state, refusal| {
                let refresh = self
                    .initial
                    .as_ref()
                    .filter(|_| !refusal.behind && !refusal.precondition)
                    .and_then(|initial| {
                        if initial.cut.is_some() {
                            let cut = state.initial_replacement(initial, self.context)?;
                            return Some(Box::new(RaftReadIndexRefresh {
                                runtime: self.runtime,
                                previous: self.authority,
                                cut: RefreshCut::observed_initial(state, cut, Some(refusal)),
                                old: self.context,
                                initial: Some(initial.clone()),
                            }));
                        }
                        let expected = state.read_authority()?;
                        state
                            .allows_initial_put_refresh(initial, self.authority, expected)
                            .then(|| {
                                Box::new(RaftReadIndexRefresh {
                                    runtime: self.runtime,
                                    previous: self.authority,
                                    cut: RefreshCut::capture(state, expected, Some(refusal)),
                                    old: self.context,
                                    initial: Some(initial.clone()),
                                })
                            })
                    });
                (refusal, refresh)
            },
        )?;
        Ok((result, RaftValueWriteFence(self)))
    }

    fn check_authority(&self, state: &RaftRuntimeState<S>) -> Result<(), RaftReadIndexError> {
        if self.authority_refusal(state).is_some() {
            return Err(RaftReadIndexError::Unavailable);
        }
        Ok(())
    }

    fn authority_refusal(&self, state: &RaftRuntimeState<S>) -> Option<RaftFenceRefusal> {
        (state.read_authority() != Some(self.authority) || state.applied_index < self.index.get())
            .then(|| self.refusal(state, false))
    }

    fn inspect_snapshot<T>(
        &self,
        action: impl FnOnce(Arc<RaftPartitionSnapshot>, NonZeroU64) -> T,
    ) -> Result<T, RaftReadIndexError> {
        self.inspect_snapshot_classified(action)
            .map_err(|_| RaftReadIndexError::Unavailable)
    }

    fn inspect_snapshot_classified<T>(
        &self,
        action: impl FnOnce(Arc<RaftPartitionSnapshot>, NonZeroU64) -> T,
    ) -> Result<T, RaftFenceRefusal> {
        self.inspect_snapshot_inner(
            |_, snapshot, index| action(snapshot, index),
            None,
            |_, refusal| refusal,
        )
    }

    fn inspect_snapshot_inner<T, E>(
        &self,
        action: impl FnOnce(&mut RaftRuntimeState<S>, Arc<RaftPartitionSnapshot>, NonZeroU64) -> T,
        initial: Option<&InitialPut>,
        on_refusal: impl FnOnce(&mut RaftRuntimeState<S>, RaftFenceRefusal) -> E,
    ) -> Result<T, E> {
        #[cfg(feature = "od7-read-trace")]
        let lock_started = trace::start();
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        #[cfg(feature = "od7-read-trace")]
        let lock_ns = trace::elapsed_ns(lock_started);
        if let Some(reason) = self.authority_refusal(&state) {
            return Err(on_refusal(&mut state, reason));
        }
        #[cfg(feature = "od7-read-trace")]
        let snapshot_started = trace::start();
        let Some(snapshot) = state.cached_partition_snapshot() else {
            let refusal = self.refusal(&state, false);
            return Err(on_refusal(&mut state, refusal));
        };
        if let Some(initial) = initial {
            let ready = if initial.cut.is_some() {
                if state.initial_replacement(initial, self.context).is_some() {
                    let refusal = self.refusal(&state, false);
                    return Err(on_refusal(&mut state, refusal));
                }
                self.initial_ready(&state)
            } else if initial.reissued {
                state.allows_initial_put(initial, self.authority, Some(self.index.get()))
            } else {
                !state.initial_put_prepare_started(initial)
            };
            if !ready {
                let refusal = self.refusal(&state, true);
                return Err(on_refusal(&mut state, refusal));
            }
            state.start_initial_put_prepare(initial);
        }
        #[cfg(feature = "od7-read-trace")]
        let snapshot_ns = trace::elapsed_ns(snapshot_started);
        let result = action(&mut state, snapshot, self.index);
        #[cfg(feature = "od7-read-trace")]
        {
            drop(state);
            trace::record(
                "apply_lock",
                Some(self.context),
                format_args!("{lock_ns}\t{snapshot_ns}"),
            );
        }
        Ok(result)
    }
}

impl<S: RaftLogStore> RaftValueWriteFence<'_, S> {
    /// Term in which this fence can admit a proposal.
    pub fn term(&self) -> u64 {
        self.0.authority.term
    }

    /// Leader that issued the proof carried by this fence.
    pub fn leader_id(&self) -> u64 {
        self.0.leader_id()
    }

    /// Configuration in which this fence can admit a proposal.
    pub fn configuration_index(&self) -> u64 {
        self.0.authority.configuration_index
    }

    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_context(&self) -> ReadContext {
        self.0.trace_context()
    }

    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_fence_checks(&self) -> RaftFenceTrace {
        self.0.trace_fence_checks()
    }

    /// Revalidate the exact write against the current applied view before
    /// issuing replica requests. The callback must not reenter Raft.
    pub fn check(
        &self,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> Result<(), RaftReadIndexError> {
        if self.0.inspect_snapshot(|snapshot, _| ready(&snapshot))? {
            Ok(())
        } else {
            Err(RaftReadIndexError::Unavailable)
        }
    }

    /// Revalidate an observed PUT and distinguish a stale proof from a failed prerequisite.
    pub fn check_for_put(
        &self,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> Result<(), RaftFenceRefusal> {
        if self
            .0
            .inspect_snapshot_classified(|snapshot, _| ready(&snapshot))?
        {
            Ok(())
        } else {
            Err(RaftFenceRefusal {
                precondition: true,
                ..RaftFenceRefusal::default()
            })
        }
    }

    /// Check the write again and propose its durable prefix in the same lock.
    /// The caller already validated the local image and every backup ACK.
    pub fn propose(
        self,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> Result<(), RaftReadIndexError> {
        let mut state = self
            .0
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        self.propose_locked(&mut state, prefix, prior, ready)
    }

    fn propose_locked(
        &self,
        state: &mut RaftRuntimeState<S>,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> Result<(), RaftReadIndexError> {
        // A continuation is bound to its watch and has its own entry point.
        if self.0.put_attempt.is_some() {
            return Err(RaftReadIndexError::Unavailable);
        }
        self.0.check_authority(state)?;
        self.proposal_snapshot(state, prefix, prior, ready)
            .map_err(|_| RaftReadIndexError::Unavailable)?;
        state
            .commit_command(prefix_envelope(prefix))
            .map(|_| ())
            .map_err(RaftReadIndexError::Runtime)
    }

    fn proposal_snapshot(
        &self,
        state: &mut RaftRuntimeState<S>,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> Result<Arc<RaftPartitionSnapshot>, RaftFenceRefusal> {
        let snapshot = state
            .cached_partition_snapshot()
            .ok_or_else(|| self.0.refusal(state, false))?;
        if prefix.epoch != snapshot.epoch
            || snapshot.value_prefixes.get(&prefix.partition).copied() != prior
            || !follows_prefix(prefix, prior)
            || !ready(&snapshot)
        {
            return Err(self.0.refusal(state, true));
        }
        Ok(snapshot)
    }
}

pub(super) fn follows_prefix(
    prefix: PartitionValuePrefix,
    prior: Option<PartitionValuePrefix>,
) -> bool {
    prior.map_or(0, |p| p.version).checked_add(1) == Some(prefix.version)
        && prior.map_or([0; 32], |p| p.digest) == prefix.previous
}

fn prefix_envelope(prefix: PartitionValuePrefix) -> RaftMetadataCommandEnvelope {
    let command = RaftMetadataCommand::CommitValuePrefix(prefix);
    RaftMetadataCommandEnvelope {
        command_id: command_id_for(&command),
        command,
    }
}

impl<S: RaftLogStore> RaftRuntimeState<S> {
    pub(super) fn cached_partition_snapshot(&mut self) -> Option<Arc<RaftPartitionSnapshot>> {
        if self.partition_view_fenced {
            return None;
        }

        // Term and commit can advance in Raft before there is an applied entry.
        // Applying entries and installing snapshots invalidate the materialized data.
        let raft = &self.raw_node.raft;
        let epoch = self.cluster.epoch();
        let commit_index = raft.hard_state().commit;
        if let Some(snapshot) = self.cached_partition_snapshot.as_ref().filter(|snapshot| {
            snapshot.term == raft.term
                && snapshot.commit_index == commit_index
                && snapshot.applied_index == self.applied_index
                && snapshot.epoch == epoch
        }) {
            return Some(Arc::clone(snapshot));
        }

        let snapshot = self.partition_snapshot().map(Arc::new)?;
        self.cached_partition_snapshot = Some(Arc::clone(&snapshot));
        Some(snapshot)
    }

    pub(super) fn partition_snapshot(&self) -> Option<RaftPartitionSnapshot> {
        (!self.partition_view_fenced).then(|| RaftPartitionSnapshot {
            term: self.raw_node.raft.term,
            epoch: self.cluster.epoch(),
            commit_index: self.raw_node.raft.hard_state().commit,
            applied_index: self.applied_index,
            members: self.cluster.members(),
            value_prefixes: self.value_prefixes.clone(),
            value_promotions: self.value_promotions.clone(),
            value_repairs: self.value_repairs.clone(),
            primary_rebalance: self.primary_rebalance.clone(),
        })
    }

    fn read_authority(&self) -> Option<Authority> {
        let raft = &self.raw_node.raft;
        if self.partition_view_fenced
            || raft.leader_id == 0
            || raft.read_only.option != ReadOnlyOption::Safe
            || (raft.state == StateRole::Leader && !raft.promotable())
            || !matches!(raft.state, StateRole::Leader | StateRole::Follower)
        {
            return None;
        }
        Some(Authority {
            term: raft.term,
            leader: raft.leader_id,
            epoch: self.cluster.epoch(),
            configuration_index: self.reads.configuration_index,
        })
    }

    pub(super) fn step_with_read_index_validation(
        &mut self,
        message: RaftMessage,
    ) -> hydracache::CacheResult<bool> {
        let kind = message.get_msg_type();
        if !matches!(
            kind,
            MessageType::MsgReadIndex | MessageType::MsgReadIndexResp
        ) {
            #[cfg(feature = "od7-read-trace")]
            let ack = trace::h6::AckStep::begin(&message, &self.raw_node.raft);
            let queue = self.isolate_forwarded_ack(&message);
            let stepped = self.raw_node.step(message);
            if let Some(queue) = queue {
                self.restore_read_queue(queue);
            }
            stepped.map_err(to_cache_error)?;
            #[cfg(feature = "od7-read-trace")]
            if let Some(ack) = ack {
                ack.finished(&self.raw_node.raft);
            }
            return Ok(true);
        }
        let [entry] = message.entries.as_slice() else {
            return Ok(false);
        };
        let Ok(context) = <ReadContext>::try_from(&entry.data[..]) else {
            return Ok(false);
        };
        let Some(authority) = self.read_authority() else {
            return Ok(false);
        };
        self.expire_forwarded_read_indexes();
        let raft = &self.raw_node.raft;
        let accepted = match kind {
            MessageType::MsgReadIndex => {
                raft.state == StateRole::Leader
                    && message.from != raft.id
                    && raft.prs().get(message.from).is_some()
                    && message.term == 0
                    && raft.read_only.pending_read_count() < MAX_PENDING_READS
                    && !raft
                        .read_only
                        .pending_read_index
                        .contains_key(context.as_slice())
            }
            MessageType::MsgReadIndexResp => {
                raft.state == StateRole::Follower
                    && message.from == authority.leader
                    && message.term == authority.term
                    && message.index > 0
                    && self.reads.pending.get(&context).is_some_and(|pending| {
                        pending.authority == authority && pending.index.is_none()
                    })
            }
            _ => unreachable!("non-read message handled above"),
        };
        if accepted {
            #[cfg(feature = "od7-read-trace")]
            if let Some(stamp) = trace::h6::now() {
                let observed = trace::Message::read(&message).expect("validated ReadIndex shape");
                trace::h6::message_event(stamp, "raft_read_step", observed, authority.term);
            }
            self.raw_node.step(message).map_err(to_cache_error)?;
            if kind == MessageType::MsgReadIndex
                && self
                    .raw_node
                    .raft
                    .read_only
                    .pending_read_index
                    .contains_key(context.as_slice())
            {
                self.reads
                    .forwarded
                    .insert(context, Instant::now() + FORWARDED_READ_RETENTION);
            }
        }
        Ok(accepted)
    }

    pub(super) fn expire_forwarded_read_indexes(&mut self) {
        if self.reads.forwarded.is_empty() {
            return;
        }
        let now = Instant::now();
        let reads = &mut self.raw_node.raft.read_only;
        self.reads.forwarded.retain(|context, deadline| {
            if *deadline <= now
                && reads
                    .pending_read_index
                    .remove(context.as_slice())
                    .is_some()
            {
                reads.read_index_queue.retain(|queued| queued != context);
                return false;
            }
            reads.pending_read_index.contains_key(context.as_slice())
        });
    }

    /// An acknowledgement of a forwarded read must release that read alone.
    ///
    /// The request may be a repeat that arrived after a newer read, so an old
    /// acknowledgement could prove nothing for the entries before it. A local
    /// context is registered once and still releases the queue up to itself.
    /// The returned queue must be restored right after the step: its order also
    /// decides which reads a later quorum for a local context may release.
    fn isolate_forwarded_ack(&mut self, message: &RaftMessage) -> Option<VecDeque<Vec<u8>>> {
        if message.get_msg_type() != MessageType::MsgHeartbeatResponse
            || !<&ReadContext>::try_from(message.context.as_slice())
                .is_ok_and(|context| self.reads.forwarded.contains_key(context))
        {
            return None;
        }
        let reads = &mut self.raw_node.raft.read_only;
        let context = message.context.to_vec();
        reads
            .pending_read_index
            .contains_key(&context)
            .then(|| std::mem::replace(&mut reads.read_index_queue, VecDeque::from([context])))
    }

    fn restore_read_queue(&mut self, mut queue: VecDeque<Vec<u8>>) {
        // Raft drops every pending read when the step ends its leadership.
        let reads = &mut self.raw_node.raft.read_only;
        queue.retain(|context| reads.pending_read_index.contains_key(context));
        reads.read_index_queue = queue;
    }

    pub(super) fn retire_configuration_read_queue(&mut self) {
        // RawNode can use the new quorum to advance its old queue during apply.
        // Already-formed responses retain their original context and index.
        let pending = &self.reads.pending;
        let forwarded = std::mem::take(&mut self.reads.forwarded);
        let queue = &mut self.raw_node.raft.read_only;
        queue.pending_read_index.retain(|context, _| {
            <&ReadContext>::try_from(context.as_slice()).is_ok_and(|context| {
                !pending.contains_key(context) && !forwarded.contains_key(context)
            })
        });
        queue
            .read_index_queue
            .retain(|context| queue.pending_read_index.contains_key(context));
        // finish_read_indexes still retires local reservations as AuthorityChanged.
    }

    pub(super) fn record_read_states(&mut self, states: Vec<ReadState>) {
        for state in states {
            if let (Ok(context), Some(index)) = (
                <&ReadContext>::try_from(state.request_ctx.as_slice()),
                NonZeroU64::new(state.index),
            ) {
                if let Some(pending) = self.reads.pending.get_mut(context) {
                    #[cfg(feature = "od7-read-trace")]
                    if pending.index.is_none() {
                        pending.read_state_at = trace::start();
                        trace::record(
                            "read_state",
                            Some(*context),
                            format_args!("{}\t{index}", trace::elapsed_ns(pending.issued_at)),
                        );
                    }
                    pending.index.get_or_insert(index);
                }
            }
        }
    }

    pub(super) fn finish_read_indexes(&mut self) {
        if self.reads.pending.is_empty() {
            return;
        }
        let authority = self.read_authority();
        let applied = self.applied_index;
        let finished: Vec<_> = self
            .reads
            .pending
            .iter()
            .filter_map(|(context, pending)| {
                if authority != Some(pending.authority)
                    || pending
                        .initial
                        .as_ref()
                        .is_some_and(|initial| !self.initial_context_current(initial, *context))
                    || pending
                        .put_attempt
                        .as_ref()
                        .is_some_and(|attempt| !self.put_attempt_current(attempt))
                {
                    if let Some((slot, initial)) = pending
                        .refresh
                        .as_ref()
                        .zip(pending.initial.as_ref())
                        .filter(|(_, initial)| initial.cut.is_some())
                    {
                        if pending.index.is_none_or(|index| index.get() <= applied) {
                            if let Some(cut) = self.initial_replacement(initial, *context) {
                                let _ = slot.set(RefreshCut::observed_initial(self, cut, None));
                            }
                        }
                    } else if let (Some(slot), Some(new)) = (&pending.refresh, authority) {
                        let allowed = pending.initial.as_ref().map_or_else(
                            || one_epoch_later(pending.authority, new),
                            |initial| {
                                pending.index.is_none_or(|index| index.get() <= applied)
                                    && self.allows_initial_put_refresh(
                                        initial,
                                        pending.authority,
                                        new,
                                    )
                            },
                        );
                        if allowed {
                            let _ = slot.set(RefreshCut::capture(self, new, None));
                        }
                    }
                    return Some((*context, None));
                }
                pending
                    .index
                    .filter(|index| index.get() <= applied)
                    .map(|index| (*context, Some(index)))
            })
            .collect();
        for (context, index) in finished {
            if let Some(index) = index {
                if let Some(pending) = self.reads.pending.remove(&context) {
                    #[cfg(feature = "od7-read-trace")]
                    trace::record(
                        "applied",
                        Some(context),
                        format_args!("{}\t{index}", trace::elapsed_ns(pending.read_state_at)),
                    );
                    #[cfg(feature = "od7-read-trace")]
                    let release = trace::h6::now();
                    let delivered = pending.completed.send(index);
                    #[cfg(feature = "od7-read-trace")]
                    if let Some(observation) = pending.observation {
                        observation.retire(
                            self,
                            Some(index),
                            ReadIndexRetirementReason::Applied {
                                delivered: delivered.is_ok(),
                            },
                            pending.put_attempt.as_ref(),
                            pending.initial.as_ref(),
                        );
                    }
                    #[cfg(feature = "od7-read-trace")]
                    if let Some(stamp) = release {
                        trace::h6::event_at(
                            stamp,
                            "proof_release",
                            context,
                            format_args!(
                                "{}\t{index}\t{applied}\t{}",
                                pending.authority.term,
                                delivered.is_ok(),
                            ),
                        );
                    }
                    let _ = delivered;
                }
            } else {
                self.cancel_read_index(
                    &context,
                    #[cfg(feature = "od7-read-trace")]
                    ReadIndexRetirementReason::AuthorityChanged,
                );
            }
        }
    }

    fn cancel_read_index(
        &mut self,
        context: &ReadContext,
        #[cfg(feature = "od7-read-trace")] reason: ReadIndexRetirementReason,
    ) {
        let _removed = self.reads.pending.remove(context);
        #[cfg(feature = "od7-read-trace")]
        if let Some(pending) = &_removed {
            if let Some(observation) = &pending.observation {
                observation.retire(
                    self,
                    pending.index,
                    reason,
                    pending.put_attempt.as_ref(),
                    pending.initial.as_ref(),
                );
            }
            trace::record("cancel", Some(*context), format_args!(""));
        }
        let reads = &mut self.raw_node.raft.read_only;
        if reads
            .pending_read_index
            .remove(context.as_slice())
            .is_some()
        {
            reads.read_index_queue.retain(|queued| queued != context);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(feature = "od7-read-trace")]
    #[test]
    fn plan019_begin_read_index_cleans_up_after_ready_storage_failure() {
        let runtime = RaftMetadataRuntime::single_node("plan019", 1).unwrap();
        {
            let state = runtime.raft.lock().unwrap();
            assert!(state.read_authority().is_some());
            assert!(!state.raw_node.has_ready());
            state.raw_node.raft.raft_log.store.fail_next_mark_applied();
        }

        // The single voter's ReadIndex produces a Ready with its local read state.
        assert!(matches!(
            runtime.begin_read_index(),
            Err(RaftReadIndexError::Runtime(error))
                if error.to_string().contains("forced mark_applied failure")
        ));

        let state = runtime.raft.lock().unwrap();
        assert!(state.reads.pending.is_empty());
        assert!(state.raw_node.raft.read_only.pending_read_index.is_empty());
        assert!(state.raw_node.raft.read_only.read_index_queue.is_empty());
        assert!(state.read_authority().is_none());
    }

    fn original() -> Authority {
        Authority {
            term: 3,
            leader: 1,
            epoch: ClusterEpoch::new(4),
            configuration_index: 7,
        }
    }

    #[test]
    fn plan019_authority_requires_exactly_one_epoch_change() {
        let old = original();
        let next = Authority {
            epoch: ClusterEpoch::new(5),
            ..old
        };
        assert!(one_epoch_later(old, next));
        for other in [
            old,
            Authority {
                epoch: ClusterEpoch::new(6),
                ..old
            },
            Authority { term: 4, ..next },
            Authority { leader: 2, ..next },
            Authority {
                configuration_index: 8,
                ..next
            },
        ] {
            assert!(!one_epoch_later(old, other));
        }
        let max = Authority {
            epoch: ClusterEpoch::new(u64::MAX),
            ..old
        };
        assert!(!one_epoch_later(
            max,
            Authority {
                epoch: ClusterEpoch::new(0),
                ..old
            }
        ));
    }

    #[test]
    fn plan019_authority_rejects_reuse_of_context_or_stale_permit() {
        let expected = Authority {
            epoch: ClusterEpoch::new(5),
            ..original()
        };
        let old = [1; 16];
        let mode = ReadIndexMode::Refresh {
            expected,
            old,
            initial: None,
        };
        assert!(mode.check(expected, [2; 16]).is_ok());
        assert!(matches!(
            mode.check(expected, old),
            Err(RaftReadIndexError::Unavailable)
        ));
        assert!(matches!(
            mode.check(original(), [2; 16]),
            Err(RaftReadIndexError::Unavailable)
        ));
    }

    #[tokio::test]
    async fn plan019_authority_closed_channel_without_witness_cannot_refresh() {
        let runtime = RaftMetadataRuntime::single_node("plan019", 1).unwrap();
        let authority = runtime.raft.lock().unwrap().read_authority().unwrap();
        let (sender, completed) = oneshot::channel();
        let request = RaftReadIndexRequest {
            runtime: &runtime,
            context: [1; 16],
            authority,
            completed,
            refresh: Some(Arc::new(OnceLock::new())),
            initial: None,
            put_attempt: None,
            #[cfg(feature = "od7-read-trace")]
            observation: None,
        };
        drop(sender);
        assert!(matches!(request.complete_initial_put().await, Err(None)));
    }
}
