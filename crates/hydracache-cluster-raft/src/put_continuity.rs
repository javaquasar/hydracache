use std::collections::{BTreeMap, BTreeSet};
use std::sync::atomic::{AtomicBool, Ordering};

use hydracache::{
    CacheResult, ClusterMember, PartitionId, PartitionPromotion, PartitionReplicaIdentity,
    PartitionReplicaRepair, PrimaryRebalanceCommand, PrimaryRebalanceWave,
};
use raft::{eraftpb::ConfState, ReadOnlyOption};
use tokio::{sync::oneshot, time::Instant};

use super::{
    follows_prefix, one_epoch_later, prefix_envelope, Arc, Authority, ClusterEpoch, NonZeroU64,
    PartitionValuePrefix, RaftFenceRefusal, RaftLogStore, RaftMetadataCommand, RaftMetadataRuntime,
    RaftPartitionSnapshot, RaftReadIndexError, RaftReadIndexProof, RaftReadIndexRequest,
    RaftRuntimeState, RaftValueWriteFence, RaftWireMessage, ReadContext, ReadIndexMode,
};
use crate::primary_rebalance;

#[cfg(feature = "od7-read-trace")]
use super::diagnostics::PutWatchCut;
#[cfg(feature = "od7-read-trace")]
use crate::od7_epoch_trace as trace;
#[cfg(feature = "od7-read-trace")]
use serde::Serialize;
#[cfg(feature = "od7-read-trace")]
use std::sync::{atomic::AtomicU64, Mutex};

type Placement = (PartitionReplicaIdentity, Vec<PartitionReplicaIdentity>);

#[derive(Default)]
pub(crate) struct PutWatches {
    // Applied metadata remains observable with leader == 0.
    authority: Option<Authority>,
    term_leader: u64,
    joint: bool,
    slots: BTreeMap<PartitionId, Slot>,
}

struct Slot {
    token: Arc<()>,
    initial_epoch: ClusterEpoch,
    placement: Placement,
    prior: Option<PartitionValuePrefix>,
    phase: Phase,
    initial_prepare_started: bool,
    wait_initial: bool,
    initial_context: Option<ReadContext>,
    initial_probe_retired: Option<Arc<AtomicBool>>,
    interleaved_initial: bool,
    attempt: u64,
    transitions: u64,
    last_transition_index: u64,
    configuration_transitions: u64,
    proposal_configuration: u64,
    surviving_proposal: bool,
    authority_generation: u64,
    continued: Option<PartitionValuePrefix>,
    fresh_install: Option<FreshInstall>,
    last_submission: Option<PutSubmission>,
    redelivery_interrupt: Option<oneshot::Sender<()>>,
    #[cfg(feature = "od7-read-trace")]
    diagnostic: RaftPutObservation,
    #[cfg(feature = "od7-read-trace")]
    legacy_proposal: bool,
}

#[derive(Clone, Copy)]
struct FreshInstall {
    prefix: PartitionValuePrefix,
    generation: u64,
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct PutSubmission {
    term: u64,
    generation: u64,
    deadline: Instant,
}

/// Permission to request a single fresh Safe ReadIndex for the original certificate.
pub struct RaftPutRedelivery {
    prefix: PartitionValuePrefix,
    prior: Option<PartitionValuePrefix>,
    original_configuration: u64,
    last_submission: PutSubmission,
    authority: Authority,
    attempt: PutAttempt,
    index: u64,
    context: Option<ReadContext>,
    begin_attempted: bool,
    #[cfg(feature = "od7-read-trace")]
    original_context: ReadContext,
    #[cfg(feature = "od7-read-trace")]
    watch: u64,
}

enum Phase {
    Watching,
    Proposed(PartitionValuePrefix),
    ProposalExpired {
        prefix: PartitionValuePrefix,
        invalidated_at: u64,
        invalidated_epoch: ClusterEpoch,
    },
    Applied(PartitionValuePrefix, u64),
    Revoked,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum WatchedSubmission {
    Compatible,
    Observed,
    Direct(Option<tokio::time::Instant>),
}

#[derive(Clone)]
pub(super) struct PutAttempt {
    partition: PartitionId,
    token: Arc<()>,
    number: u64,
    generation: u64,
}

#[derive(Clone)]
pub(super) struct InitialPut {
    partition: PartitionId,
    token: Arc<()>,
    pub(super) epoch_available: bool,
    pub(super) reissued: bool,
    pub(super) cut: Option<InitialPutCut>,
    pub(super) probe_retired: Option<Arc<AtomicBool>>,
    #[cfg(feature = "od7-read-trace")]
    pub(super) watch_id: u64,
}

#[derive(Clone, Copy)]
pub(super) struct InitialPutCut {
    pub(super) authority: Authority,
    pub(super) generation: u64,
    pub(super) index: u64,
    pub(super) deadline: tokio::time::Instant,
    pub(super) reauthorize: bool,
    #[cfg(feature = "od7-read-trace")]
    pub(super) commit_term: u64,
}

impl InitialPutCut {
    fn precedes(self, authority: Authority, generation: u64) -> bool {
        let previous = self.authority;
        authority.epoch >= previous.epoch
            && authority.configuration_index >= previous.configuration_index
            && generation >= self.generation
            && (authority.epoch, authority.configuration_index, generation)
                != (
                    previous.epoch,
                    previous.configuration_index,
                    self.generation,
                )
    }
}

impl PutAttempt {
    fn matches(&self, other: &Self) -> bool {
        self.partition == other.partition
            && Arc::ptr_eq(&self.token, &other.token)
            && self.number == other.number
            && self.generation == other.generation
    }

    fn matches_slot(&self, slot: &Slot) -> bool {
        Arc::ptr_eq(&self.token, &slot.token)
            && self.number == slot.attempt
            && self.generation == slot.authority_generation
    }
}

/// A registration for one live PUT. Dropping it releases its partition slot.
pub struct RaftPutWatch<'a, S: RaftLogStore> {
    runtime: &'a RaftMetadataRuntime<S>,
    partition: PartitionId,
    token: Arc<()>,
    reply_history: Arc<()>,
    submission_attempted: bool,
    redelivery_started: bool,
    wait_initial: bool,
    released: AtomicBool,
    #[cfg(feature = "od7-read-trace")]
    diagnostic: RaftPutObservation,
}

/// Shared observation of one live PUT. It survives removal of the Raft slot.
#[cfg(feature = "od7-read-trace")]
#[derive(Clone)]
pub struct RaftPutObservation(Arc<Mutex<RaftPutDiagnostic>>);

/// Registration, first loss and latest observations made under the Raft lock.
#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Debug, Serialize)]
pub struct RaftPutDiagnostic {
    registration: Registration,
    phase: &'static str,
    effect_index: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    effect_cut: Option<PutWatchCut>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    authority_changes: Vec<AuthorityChange>,
    #[serde(skip_serializing_if = "Option::is_none")]
    fresh_install: Option<FreshInstallTrace>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    proposal_refusals: Vec<Proposal>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    proposals: Vec<Proposal>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    redeliveries: Vec<Redelivery>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    invalidations: Vec<ProposalInvalidation>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    effects: Vec<ProposalEffect>,
    revocation: Option<Revocation>,
    proposal: Option<Proposal>,
    last_epoch_transition: Option<EpochTransition>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    initial_transitions: Vec<InitialTransition>,
    #[serde(skip)]
    candidate_check_refusal: Option<&'static str>,
}

#[cfg(feature = "od7-read-trace")]
impl RaftPutDiagnostic {
    /// Number of authority transitions recorded for this invocation.
    pub fn authority_generation(&self) -> u64 {
        self.authority_changes.len() as u64
    }

    /// Why the last request to construct a confirmation candidate was refused.
    pub fn candidate_refusal(&self) -> Option<&'static str> {
        self.candidate_check_refusal
    }

    /// Time of the first revocation, on the same clock as the PUT deadline.
    pub fn revoked_at(&self) -> Option<tokio::time::Instant> {
        self.revocation.as_ref().map(|revocation| revocation.at)
    }
}

#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Debug, Serialize)]
struct Registration {
    watch: u64,
    partition: u32,
    cut: PutWatchCut,
    prior: Option<PartitionValuePrefix>,
    owner: DiagnosticRole,
    backups: Vec<DiagnosticRole>,
    result: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    initial_joint: Option<bool>,
}

#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Debug, Serialize)]
struct DiagnosticRole {
    node_sha256: String,
    node: u64,
    generation: u64,
}

#[cfg(feature = "od7-read-trace")]
impl From<&PartitionReplicaIdentity> for DiagnosticRole {
    fn from(identity: &PartitionReplicaIdentity) -> Self {
        Self {
            node_sha256: trace::fingerprint(identity.node.as_str().as_bytes()),
            node: hydracache::fnv1a64_bytes(identity.node.as_str().as_bytes()).max(1),
            generation: identity.generation.value(),
        }
    }
}

#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Debug, Serialize)]
struct Revocation {
    reason: &'static str,
    cut: PutWatchCut,
    phase: &'static str,
    #[serde(skip)]
    at: tokio::time::Instant,
}

#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Debug, Serialize)]
struct Proposal {
    prefix: PartitionValuePrefix,
    prior: Option<PartitionValuePrefix>,
    proof_context: ReadContext,
    cut: PutWatchCut,
    entered: bool,
    result: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    generation: Option<u64>,
}

#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Debug, Serialize)]
struct Redelivery {
    original_context: ReadContext,
    prefix: PartitionValuePrefix,
    prior: Option<PartitionValuePrefix>,
    command_id_sha256: String,
    entry_sha256: String,
    watch: u64,
    attempt: u64,
    generation: u64,
    original_configuration: u64,
    previous_term: u64,
    previous_generation: u64,
    proof_context: ReadContext,
    candidate_index: u64,
    proof_index: u64,
    cut: PutWatchCut,
    remaining_ns: u64,
    result: &'static str,
}
#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Debug, Serialize)]
struct FreshInstallTrace {
    prefix: PartitionValuePrefix,
    prior: Option<PartitionValuePrefix>,
    proof_context: ReadContext,
    prepare_started: bool,
    cut: PutWatchCut,
    #[serde(skip_serializing_if = "Option::is_none")]
    generation: Option<u64>,
}

#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Debug, Serialize)]
struct InitialTransition {
    cut: PutWatchCut,
    generation: u64,
    joint: bool,
    reason: &'static str,
}

#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Debug, Serialize)]
struct EpochTransition {
    cut: PutWatchCut,
    previous_epoch: u64,
    entry_term: u64,
    command: &'static str,
    affects_partition: bool,
    previous_phase: &'static str,
    phase: &'static str,
}

#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Debug, Serialize)]
struct ProposalInvalidation {
    prefix: PartitionValuePrefix,
    prior: Option<PartitionValuePrefix>,
    transition: EpochTransition,
}

#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Debug, Serialize)]
struct ProposalEffect {
    before: Option<PartitionValuePrefix>,
    after: PartitionValuePrefix,
    cut: PutWatchCut,
}

#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Debug, Serialize)]
struct AuthorityChange {
    watch: u64,
    partition: u32,
    generation: u64,
    reason: &'static str,
    phase: &'static str,
    previous: Authority,
    cut: PutWatchCut,
    role: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    source: Option<(&'static str, u64, u64)>,
}

#[cfg(feature = "od7-read-trace")]
impl RaftPutObservation {
    fn update(&self, update: impl FnOnce(&mut RaftPutDiagnostic)) {
        update(&mut self.0.lock().expect("PUT observation poisoned"));
    }

    /// Read a copy without reacquiring the Raft lock or looking up the slot.
    pub fn snapshot(&self) -> RaftPutDiagnostic {
        self.0.lock().expect("PUT observation poisoned").clone()
    }

    /// The immutable registration associated with this observer.
    #[doc(hidden)]
    pub fn trace_registration(&self) -> impl Serialize {
        self.0
            .lock()
            .expect("PUT observation poisoned")
            .registration
            .clone()
    }

    fn watch_id(&self) -> u64 {
        self.0
            .lock()
            .expect("PUT observation poisoned")
            .registration
            .watch
    }
}

#[cfg(feature = "od7-read-trace")]
impl Phase {
    fn label(&self) -> &'static str {
        match self {
            Self::Watching => "watching",
            Self::Proposed(_) => "proposed",
            Self::ProposalExpired { .. } => "proposal_expired",
            Self::Applied(_, _) => "applied",
            Self::Revoked => "revoked",
        }
    }
}

/// One attempt to confirm a PUT after an applied epoch or configuration change.
pub struct RaftPutCandidate {
    partition: PartitionId,
    attempt: PutAttempt,
    authority: Authority,
    authority_generation: u64,
    direct: bool,
    #[cfg(feature = "od7-read-trace")]
    election_watch: Option<u64>,
    index: u64,
    effect_index: u64,
    transitions: u64,
    last_transition_index: u64,
    begin_attempted: bool,
    context: Option<ReadContext>,
}

/// A single attempt to continue the same installed PUT after authority changed.
/// Only its own fresh ReadIndex can authorize the caller's storage callback.
pub struct RaftPutContinuation {
    installed: PartitionValuePrefix,
    prior: Option<PartitionValuePrefix>,
    installed_configuration: u64,
    attempt: PutAttempt,
    fresh: bool,
    authority: Authority,
    index: u64,
    begin_attempted: bool,
    context: Option<ReadContext>,
    #[cfg(feature = "od7-read-trace")]
    invalidation: Option<(u64, u64)>,
    #[cfg(feature = "od7-read-trace")]
    last_transition_index: u64,
    #[cfg(feature = "od7-read-trace")]
    trace_authority: Option<(u64, u64, u64, u64)>,
}

/// Why a new attempt on the same live PUT cannot issue a Safe ReadIndex yet.
pub enum RaftPutContinuationRefusal {
    /// The installed image is still watched, but Raft authority is not ready.
    WaitForLeader,
    /// The registration was lost or there is no eligible new cut.
    Rejected,
}

/// Outcome at the proposal boundary for a watched PUT.
#[derive(Debug)]
#[must_use]
pub enum RaftPutProposal {
    /// The proposal was refused before entering the submission path.
    BeforeProposal(RaftFenceRefusal),
    /// Submission was accepted. An applied certificate is checked separately.
    Submitted,
    /// Raft was invoked before this error. The proposal could still apply.
    PossiblySubmitted(hydracache::CacheError),
    /// The runtime or registration cannot authorize continuation.
    Fatal(RaftReadIndexError),
}

/// Result of consuming one candidate and its ReadIndex proof.
#[derive(Debug, PartialEq, Eq)]
pub enum RaftPutCheck {
    /// The proof and local image matched under the Raft apply lock.
    Confirmed,
    /// The applied cut has moved or is behind. A new attempt is required.
    Retry,
    /// The local leader is transferring leadership. A new attempt is required.
    RetryDuringLeaderTransfer,
    /// Continuity or the evidence for this attempt failed.
    Rejected,
}

/// Why a confirmation candidate cannot currently be used.
#[derive(Debug, PartialEq, Eq)]
pub enum RaftPutCandidateRefusal {
    /// The candidate or the local Raft cut is no longer ready.
    Unavailable,
    /// The otherwise ready local leader is transferring leadership.
    LeaderTransfer,
}

/// The metadata needed to decide whether an applied PUT can reply.
pub struct RaftPutReplyCut {
    /// Current term of the applied view.
    pub term: u64,
    /// Applied placement epoch.
    pub epoch: ClusterEpoch,
    /// Known eligible leader, or zero during an election.
    pub leader: u64,
    /// Index of the applied voter configuration.
    pub configuration_index: u64,
    /// Applied metadata watermark.
    pub applied: u64,
    /// Committed metadata watermark.
    pub commit: u64,
    /// Applied certificate of the requested partition.
    pub prefix: Option<PartitionValuePrefix>,
}

impl<S: RaftLogStore> RaftMetadataRuntime<S> {
    /// Check the exact certificate and decide under the same lock as Raft apply.
    /// A required registration must already have observed this exact effect.
    pub fn with_put_reply_cut<T>(
        &self,
        partition: PartitionId,
        required: Option<&RaftPutWatch<'_, S>>,
        decide: impl FnOnce(RaftPutReplyCut) -> T,
    ) -> Option<T> {
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        if let Some(watch) = required {
            if watch.partition != partition {
                return None;
            }
            state.check_put_authority();
            let slot = watch.slot_mut(&mut state.put_watches)?;
            let Phase::Applied(prefix, _) = slot.phase else {
                return None;
            };
            if state.value_prefixes.get(&partition) != Some(&prefix) {
                return None;
            }
        }
        state.put_reply_cut(partition).map(decide)
    }

    /// Capture the route and, if eligible, register a PUT at the same applied cut.
    pub fn watch_put(
        &self,
        p: PartitionId,
        local: &PartitionReplicaIdentity,
        sync_backups: usize,
    ) -> Option<(Arc<RaftPartitionSnapshot>, Option<RaftPutWatch<'_, S>>)> {
        let (snapshot, watch, _) = self.watch_put_with_leader(p, local, sync_backups)?;
        Some((snapshot, watch))
    }

    /// Capture the route, optional PUT watch, and Raft leader (0 if unknown)
    /// together, so a later proof can be compared with the routing authority.
    pub fn watch_put_with_leader(
        &self,
        p: PartitionId,
        local: &PartitionReplicaIdentity,
        sync_backups: usize,
    ) -> Option<(Arc<RaftPartitionSnapshot>, Option<RaftPutWatch<'_, S>>, u64)> {
        self.watch_put_with_leader_if(p, local, sync_backups, |_, _| true)
    }

    /// Check the exact successor's prerequisites in the same cut as registration.
    /// The callback must not reenter Raft.
    pub fn watch_put_with_leader_if(
        &self,
        p: PartitionId,
        local: &PartitionReplicaIdentity,
        sync_backups: usize,
        ready: impl FnOnce(&RaftPartitionSnapshot, u64) -> bool,
    ) -> Option<(Arc<RaftPartitionSnapshot>, Option<RaftPutWatch<'_, S>>, u64)> {
        self.register_put(p, local, sync_backups, false, ready)
    }

    /// Observe the direct PUT from its first local route, including a leader gap.
    pub fn watch_direct_put_route(
        &self,
        p: PartitionId,
        local: &PartitionReplicaIdentity,
        sync_backups: usize,
    ) -> Option<(Arc<RaftPartitionSnapshot>, Option<RaftPutWatch<'_, S>>, u64)> {
        self.register_put(p, local, sync_backups, true, |_, _| true)
    }

    fn register_put(
        &self,
        p: PartitionId,
        local: &PartitionReplicaIdentity,
        sync_backups: usize,
        wait_initial: bool,
        ready: impl FnOnce(&RaftPartitionSnapshot, u64) -> bool,
    ) -> Option<(Arc<RaftPartitionSnapshot>, Option<RaftPutWatch<'_, S>>, u64)> {
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        #[cfg(feature = "od7-read-trace")]
        static NEXT_WATCH: AtomicU64 = AtomicU64::new(1);
        #[cfg(feature = "od7-read-trace")]
        let watch_id = NEXT_WATCH.fetch_add(1, Ordering::Relaxed);
        #[cfg(feature = "od7-read-trace")]
        let registration =
            |state: &RaftRuntimeState<S>, placement: Option<&Placement>, result| Registration {
                watch: watch_id,
                partition: p.value(),
                cut: if wait_initial {
                    PutWatchCut::capture(state, None)
                        .with_leader(state.put_observed_authority().map_or(0, |cut| cut.leader))
                } else {
                    PutWatchCut::capture(state, None)
                },
                prior: state.value_prefixes.get(&p).copied(),
                owner: placement.map_or(local, |roles| &roles.0).into(),
                backups: placement
                    .map(|roles| roles.1.iter().map(Into::into).collect())
                    .unwrap_or_default(),
                result,
                initial_joint: wait_initial.then(|| {
                    !state
                        .raw_node
                        .raft
                        .prs()
                        .conf()
                        .to_conf_state()
                        .voters_outgoing
                        .is_empty()
                }),
            };
        macro_rules! refused {
            ($reason:literal $(, $placement:expr)?) => {{
                #[cfg(feature = "od7-read-trace")]
                trace::put_record("registration", &registration(&state, refused!(@placement $($placement)?), $reason));
                None
            }};
            (@placement $placement:expr) => { Some($placement) };
            (@placement) => { None };
        }
        #[cfg(feature = "od7-read-trace")]
        if state.partition_view_fenced {
            let _: Option<()> = refused!("view_fenced");
        }
        let snapshot = state.cached_partition_snapshot()?;
        if !ready(&snapshot, state.raw_node.raft.leader_id) {
            return None;
        }
        state.check_put_authority();
        let watch = (|| {
            let Some(authority) = state.put_observed_authority().filter(|cut| {
                if wait_initial {
                    state
                        .raw_node
                        .raft
                        .prs()
                        .conf()
                        .voters()
                        .contains(state.raw_node.raft.id)
                } else {
                    cut.leader != 0
                }
            }) else {
                return refused!("no_authority");
            };
            if snapshot.applied_index != snapshot.commit_index {
                return refused!("applied_behind");
            }
            if state.put_watches.slots.contains_key(&p) {
                return refused!("slot_occupied");
            }
            if active_task(snapshot.primary_rebalance.as_ref(), p) {
                return refused!("active_task");
            }
            if !valid_roster(&snapshot.members, snapshot.epoch) {
                return refused!("incompatible_roster");
            }
            let Some(placement) = (wait_initial || sync_backups != 0)
                .then(|| snapshot_placement(&snapshot, p, sync_backups))
                .flatten()
            else {
                return refused!("inadmissible_placement");
            };
            if &placement.0 != local {
                return refused!("not_owner", &placement);
            }
            #[cfg(feature = "od7-read-trace")]
            let diagnostic = {
                let registration = registration(&state, Some(&placement), "registered");
                trace::put_record("registration", &registration);
                RaftPutObservation(Arc::new(Mutex::new(RaftPutDiagnostic {
                    registration,
                    phase: Phase::Watching.label(),
                    effect_index: None,
                    effect_cut: None,
                    authority_changes: Vec::new(),
                    fresh_install: None,
                    proposal_refusals: Vec::new(),
                    proposals: Vec::new(),
                    redeliveries: Vec::new(),
                    invalidations: Vec::new(),
                    effects: Vec::new(),
                    revocation: None,
                    proposal: None,
                    last_epoch_transition: None,
                    initial_transitions: Vec::new(),
                    candidate_check_refusal: None,
                })))
            };
            let token = Arc::new(());
            let first = state.put_watches.slots.is_empty();
            if first {
                state.put_watches.joint = !state
                    .raw_node
                    .raft
                    .prs()
                    .conf()
                    .to_conf_state()
                    .voters_outgoing
                    .is_empty();
            }
            state.put_watches.authority = Some(authority);
            if first || authority.leader != 0 {
                state.put_watches.term_leader = authority.leader;
            }
            state.put_watches.slots.insert(
                p,
                Slot {
                    token: token.clone(),
                    initial_epoch: snapshot.epoch,
                    placement,
                    prior: snapshot.value_prefixes.get(&p).copied(),
                    phase: Phase::Watching,
                    initial_prepare_started: false,
                    wait_initial,
                    initial_context: None,
                    initial_probe_retired: None,
                    interleaved_initial: false,
                    attempt: 0,
                    transitions: 0,
                    last_transition_index: 0,
                    configuration_transitions: 0,
                    proposal_configuration: authority.configuration_index,
                    surviving_proposal: false,
                    authority_generation: 0,
                    continued: None,
                    fresh_install: None,
                    last_submission: None,
                    redelivery_interrupt: None,
                    #[cfg(feature = "od7-read-trace")]
                    diagnostic: diagnostic.clone(),
                    #[cfg(feature = "od7-read-trace")]
                    legacy_proposal: false,
                },
            );
            Some(RaftPutWatch {
                runtime: self,
                partition: p,
                token,
                reply_history: state.put_reply_history.clone(),
                submission_attempted: false,
                redelivery_started: false,
                wait_initial,
                released: AtomicBool::new(false),
                #[cfg(feature = "od7-read-trace")]
                diagnostic,
            })
        })();
        let leader = if wait_initial {
            state.put_observed_authority().map_or(0, |cut| cut.leader)
        } else {
            state.raw_node.raft.leader_id
        };
        Some((snapshot, watch, leader))
    }
}

impl<S: RaftLogStore> RaftPutWatch<'_, S> {
    /// Whether this registration was made by the trusted initial direct route.
    pub fn allows_initial_wait(&self) -> bool {
        self.wait_initial
    }

    /// Decide a direct reply at the applied cut. A changed epoch or voter
    /// configuration requires the registration to have observed this effect.
    /// A continued PUT also requires uninterrupted applied history.
    pub fn with_reply_cut<T>(
        &self,
        prefix: PartitionValuePrefix,
        configuration: u64,
        continued: bool,
        decide: impl FnOnce(RaftPutReplyCut) -> T,
    ) -> Option<T> {
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        let cut = state.put_reply_cut(self.partition)?;
        if cut.prefix != Some(prefix)
            || (continued && !Arc::ptr_eq(&self.reply_history, &state.put_reply_history))
        {
            return None;
        }
        if self.redelivery_started
            || cut.epoch != prefix.epoch
            || cut.configuration_index != configuration
        {
            state.check_put_authority();
            let slot = self.slot_mut(&mut state.put_watches)?;
            if !matches!(slot.phase, Phase::Applied(expected, _) if expected == prefix) {
                return None;
            }
        }
        Some(decide(cut))
    }
}

impl<'a, S: RaftLogStore> RaftPutWatch<'a, S> {
    /// Select a newer authority for the still-proposed image. The receiver
    /// completes when this watch leaves that cut or observes the effect.
    pub fn redelivery(
        &mut self,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
    ) -> Option<(RaftPutRedelivery, oneshot::Receiver<()>)> {
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        let authority = state.read_authority()?;
        let slot = self.slot_mut(&mut state.put_watches)?;
        let last_submission = slot.last_submission?;
        if !self.submission_attempted {
            return None;
        }
        let permit = RaftPutRedelivery {
            prefix,
            prior,
            original_configuration: slot.proposal_configuration,
            last_submission,
            authority,
            attempt: PutAttempt {
                partition: self.partition,
                token: self.token.clone(),
                number: slot.attempt.checked_add(1)?,
                generation: slot.authority_generation,
            },
            context: None,
            index: state.applied_index,
            begin_attempted: false,
            #[cfg(feature = "od7-read-trace")]
            original_context: self.diagnostic.snapshot().proposals.last()?.proof_context,
            #[cfg(feature = "od7-read-trace")]
            watch: self.diagnostic.watch_id(),
        };
        if !permit.eligible(&state) {
            return None;
        }
        let slot = self.slot_mut(&mut state.put_watches)?;
        let (interrupt, interrupted) = oneshot::channel();
        slot.attempt = permit.attempt.number;
        slot.redelivery_interrupt = Some(interrupt);
        self.redelivery_started = true;
        Some((permit, interrupted))
    }

    /// Issue the only Safe ReadIndex that can satisfy this redelivery permit.
    pub fn begin_redelivery(
        &self,
        permit: &mut RaftPutRedelivery,
        observe: bool,
    ) -> Result<(RaftReadIndexRequest<'a, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        if std::mem::replace(&mut permit.begin_attempted, true)
            || !Arc::ptr_eq(&self.token, &permit.attempt.token)
        {
            return Err(RaftReadIndexError::Unavailable);
        }
        #[cfg(not(feature = "od7-read-trace"))]
        let _ = observe;
        self.runtime.issue_read_index_inner(
            ReadIndexMode::RedeliverPut(permit),
            #[cfg(feature = "od7-read-trace")]
            observe,
        )
    }

    /// Re-enter Raft with the same envelope. The caller holds storage exclusion
    /// and has checked the exact pending image; the callback rechecks route
    /// authorization and placement under the apply lock. On entry into Raft,
    /// transfer the entire outbound queue in its existing order under that lock.
    pub fn submit_redelivery(
        &self,
        permit: RaftPutRedelivery,
        proof: RaftReadIndexProof<'a, S>,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> (RaftPutProposal, Vec<RaftWireMessage>) {
        use RaftPutProposal::{Fatal, PossiblySubmitted, Submitted};
        let refused = || (Fatal(RaftReadIndexError::Unavailable), Vec::new());
        if !std::ptr::eq(self.runtime, proof.runtime)
            || !Arc::ptr_eq(&self.token, &permit.attempt.token)
            || permit.context != Some(proof.context)
            || !proof
                .put_attempt
                .as_ref()
                .is_some_and(|tag| tag.matches(&permit.attempt))
            || permit.authority != proof.authority
            || permit.index > proof.index.get()
        {
            return refused();
        }
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        if state.read_authority() == Some(proof.authority)
            && matches!(
                state.check_confirmation_leader(proof.authority),
                Err(RaftPutCandidateRefusal::LeaderTransfer)
            )
        {
            return (
                RaftPutProposal::BeforeProposal(RaftFenceRefusal {
                    ineligible: true,
                    ..RaftFenceRefusal::default()
                }),
                Vec::new(),
            );
        }
        if !permit.can_begin(&state, proof.authority) || proof.index.get() > state.applied_index {
            return refused();
        }
        let Some(snapshot) = state.cached_partition_snapshot() else {
            return refused();
        };
        if !self
            .slot_mut(&mut state.put_watches)
            .is_some_and(|slot| slot.matches_snapshot(&snapshot, self.partition))
            || !ready(&snapshot)
        {
            return refused();
        }
        let envelope = prefix_envelope(permit.prefix);
        #[cfg(feature = "od7-read-trace")]
        let audit = (
            trace::fingerprint(envelope.command_id.as_bytes()),
            trace::fingerprint(&crate::encode_envelope(&envelope)),
            PutWatchCut::capture(&state, None),
        );
        let mut entered = None;
        let result = state.commit_command_if(envelope, || {
            let now = Instant::now();
            if now >= permit.last_submission.deadline {
                return false;
            }
            entered = Some(now);
            true
        });
        if let Some(_entered) = entered {
            if let Some(slot) = self.slot_mut(&mut state.put_watches) {
                slot.last_submission = Some(PutSubmission {
                    term: permit.authority.term,
                    generation: permit.attempt.generation,
                    ..permit.last_submission
                });
            }
            #[cfg(feature = "od7-read-trace")]
            self.diagnostic.update(|diagnostic| {
                let record = Redelivery {
                    original_context: permit.original_context,
                    prefix: permit.prefix,
                    prior: permit.prior,
                    command_id_sha256: audit.0,
                    entry_sha256: audit.1,
                    watch: permit.watch,
                    attempt: permit.attempt.number,
                    generation: permit.attempt.generation,
                    original_configuration: permit.original_configuration,
                    previous_term: permit.last_submission.term,
                    previous_generation: permit.last_submission.generation,
                    proof_context: proof.context,
                    candidate_index: permit.index,
                    proof_index: proof.index.get(),
                    cut: audit.2,
                    remaining_ns: (permit.last_submission.deadline - _entered)
                        .as_nanos()
                        .min(u64::MAX as u128) as u64,
                    result: if result.is_ok() {
                        "submitted"
                    } else {
                        "possibly_submitted"
                    },
                };
                trace::put_record("redelivery", &record);
                diagnostic.redeliveries.push(record);
            });
        }
        if entered.is_some() {
            let proposal = match result {
                Ok(_) => Submitted,
                Err(error) => PossiblySubmitted(error),
            };
            (proposal, std::mem::take(&mut state.outbound_messages))
        } else {
            match result {
                Err(error) => (Fatal(RaftReadIndexError::Runtime(error)), Vec::new()),
                Ok(_) => refused(),
            }
        }
    }
}

impl RaftPutRedelivery {
    /// Term in which this permit can enter Raft.
    pub fn term(&self) -> u64 {
        self.authority.term
    }

    fn eligible<S: RaftLogStore>(&self, state: &RaftRuntimeState<S>) -> bool {
        let authority = self.authority;
        !state.put_watches.joint
            && state.put_watches.authority == Some(authority)
            && state.check_confirmation_leader(authority).is_ok()
            && authority.epoch == self.prefix.epoch
            && authority.configuration_index >= self.original_configuration
            && authority.configuration_index <= self.index
            && self.index <= state.applied_index
            && authority.term > self.last_submission.term
            && self.attempt.generation > self.last_submission.generation
            && Instant::now() < self.last_submission.deadline
            && self.attempt.partition == self.prefix.partition
            && state.value_prefixes.get(&self.prefix.partition).copied() == self.prior
            && follows_prefix(self.prefix, self.prior)
            && state.put_watches.slots.get(&self.prefix.partition).is_some_and(|slot| {
                Arc::ptr_eq(&self.attempt.token, &slot.token)
                    && matches!(slot.phase, Phase::Proposed(expected) if expected == self.prefix)
                    && slot.observes_submitted(self.prefix)
                    && slot.last_submission == Some(self.last_submission)
                    && slot.proposal_configuration == self.original_configuration
                    && slot.prior == self.prior
            })
    }

    pub(super) fn can_begin<S: RaftLogStore>(
        &self,
        state: &RaftRuntimeState<S>,
        authority: Authority,
    ) -> bool {
        self.authority == authority
            && state.read_authority() == Some(authority)
            && self.eligible(state)
            && state
                .put_watches
                .slots
                .get(&self.prefix.partition)
                .is_some_and(|slot| self.attempt.matches_slot(slot))
    }

    pub(super) fn bind_context(&mut self, context: ReadContext) -> PutAttempt {
        self.context = Some(context);
        self.attempt.clone()
    }

    /// Link the physical delivery to the original logical proposal.
    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_binding(&self) -> (ReadContext, [u64; 3]) {
        (
            self.original_context,
            [self.watch, self.attempt.number, self.attempt.generation],
        )
    }
}

impl<'a, S: RaftLogStore> RaftValueWriteFence<'a, S> {
    /// Make the ordinary proposal, binding an eligible watch before it can apply.
    pub fn propose_watched(
        self,
        watch: &mut RaftPutWatch<'a, S>,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> Result<(), RaftReadIndexError> {
        if watch.submission_attempted {
            return Err(RaftReadIndexError::Unavailable);
        }
        if !std::ptr::eq(self.0.runtime, watch.runtime) {
            watch.revoke();
            // This compatibility path cannot establish continuity on either runtime.
            watch.submission_attempted = true;
            return self.propose(prefix, prior, ready);
        }
        match self.submit_watched(watch, prefix, prior, ready, WatchedSubmission::Compatible) {
            RaftPutProposal::Submitted => Ok(()),
            RaftPutProposal::BeforeProposal(_) => Err(RaftReadIndexError::Unavailable),
            RaftPutProposal::PossiblySubmitted(error) => Err(RaftReadIndexError::Runtime(error)),
            RaftPutProposal::Fatal(error) => Err(error),
        }
    }

    /// Submit only for this registration and report which side of the Raft
    /// submission boundary refused the proposal. The callback must not reenter Raft.
    pub fn propose_observed_put(
        self,
        watch: &mut RaftPutWatch<'a, S>,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> RaftPutProposal {
        self.submit_watched(watch, prefix, prior, ready, WatchedSubmission::Observed)
    }

    /// Submit an eligible direct PUT whose first observed effect can be
    /// confirmed across later elections. The original registration is required.
    pub fn propose_direct_put(
        self,
        watch: &mut RaftPutWatch<'a, S>,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> RaftPutProposal {
        self.submit_watched(watch, prefix, prior, ready, WatchedSubmission::Direct(None))
    }

    /// Submit under the original direct PUT deadline, checked at Raft admission.
    pub fn propose_direct_put_before(
        self,
        watch: &mut RaftPutWatch<'a, S>,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        deadline: tokio::time::Instant,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> RaftPutProposal {
        self.submit_watched(
            watch,
            prefix,
            prior,
            ready,
            WatchedSubmission::Direct(Some(deadline)),
        )
    }

    fn submit_watched(
        &self,
        watch: &mut RaftPutWatch<'a, S>,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
        submission: WatchedSubmission,
    ) -> RaftPutProposal {
        use RaftPutProposal::{BeforeProposal, Fatal, PossiblySubmitted, Submitted};
        let require_watch = submission != WatchedSubmission::Compatible;
        let direct = matches!(submission, WatchedSubmission::Direct(_));
        if watch.submission_attempted
            || (require_watch
                && (!std::ptr::eq(self.0.runtime, watch.runtime)
                    || watch.partition != prefix.partition))
        {
            return Fatal(RaftReadIndexError::Unavailable);
        }
        let mut state = watch
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        if state.partition_view_fenced {
            self.0.refusal(&state, false);
            return Fatal(RaftReadIndexError::Unavailable);
        }
        #[cfg(feature = "od7-read-trace")]
        let proposal_cut = PutWatchCut::capture(&state, None);
        #[cfg(feature = "od7-read-trace")]
        let mut entered = false;
        let fresh = watch
            .slot_mut(&mut state.put_watches)
            .is_some_and(|slot| slot.watching_installed(prefix, prior));
        let generation_changed = direct
            && watch.slot_mut(&mut state.put_watches).is_some_and(|slot| {
                slot.watching_installed(prefix, prior)
                    && slot.authority_generation > self.authority_generation()
            });
        let result = (|| {
            if generation_changed {
                return BeforeProposal(self.0.refusal(&state, false));
            }
            if let Some(reason) = self.0.authority_refusal(&state) {
                return BeforeProposal(reason);
            }
            if direct
                && self.authority_generation() != 0
                && state.check_confirmation_leader(self.0.authority).is_err()
            {
                return BeforeProposal(self.0.refusal(&state, true));
            }
            let continued = self.0.put_attempt.as_ref();
            match watch.slot_mut(&mut state.put_watches) {
                Some(slot) if !matches!(slot.phase, Phase::Watching) => {
                    return Fatal(RaftReadIndexError::Unavailable);
                }
                // A continuation submits only for its own registration and certificate.
                Some(slot) if !slot.allows_put_attempt(continued, prefix) => {
                    return BeforeProposal(self.0.refusal(&state, true));
                }
                None if require_watch || continued.is_some() => {
                    return Fatal(RaftReadIndexError::Unavailable);
                }
                _ => {}
            }
            let snapshot = match self.proposal_snapshot(&mut state, prefix, prior, ready) {
                Ok(snapshot) => snapshot,
                Err(reason) => return BeforeProposal(reason),
            };
            let configuration_index = state.reads.configuration_index;
            let raft = &state.raw_node.raft;
            let voters = raft.prs().conf().voters();
            let surviving_proposal =
                direct && voters.contains(raft.id) && voters.contains(self.0.authority.leader);
            if let Some(slot) = watch.slot_mut(&mut state.put_watches) {
                let eligible = watch.partition == prefix.partition
                    && slot.prior == prior
                    && snapshot.applied_index == snapshot.commit_index
                    && slot.matches_snapshot(&snapshot, prefix.partition);
                if eligible {
                    slot.proposal_configuration = configuration_index;
                    slot.surviving_proposal = surviving_proposal;
                    if !fresh || !surviving_proposal {
                        slot.fresh_install = None;
                    }
                    #[cfg(feature = "od7-read-trace")]
                    {
                        slot.legacy_proposal = !require_watch;
                    }
                    slot.set_phase(Phase::Proposed(prefix));
                } else {
                    if require_watch || slot.continued.is_some() {
                        return BeforeProposal(self.0.refusal(&state, true));
                    }
                    slot.revoke(
                        "proposal_watch_mismatch",
                        #[cfg(feature = "od7-read-trace")]
                        proposal_cut,
                    );
                }
            }
            #[cfg(feature = "od7-read-trace")]
            {
                entered = true;
            }
            let mut called_raft = false;
            // The admission callback runs immediately before raw_node.propose.
            let result = state.commit_command_if(prefix_envelope(prefix), || {
                if matches!(submission, WatchedSubmission::Direct(Some(deadline)) if tokio::time::Instant::now() >= deadline) {
                    return false;
                }
                called_raft = true;
                true
            });
            if let WatchedSubmission::Direct(Some(deadline)) = submission {
                if called_raft && fresh && surviving_proposal {
                    if let Some(slot) = watch.slot_mut(&mut state.put_watches) {
                        slot.last_submission = Some(PutSubmission {
                            term: self.0.authority.term,
                            generation: self.authority_generation(),
                            deadline,
                        });
                    }
                }
            }
            watch.submission_attempted = called_raft || matches!(result, Ok(Some(_)));
            #[cfg(feature = "od7-read-trace")]
            if fresh {
                entered = called_raft;
            }
            match result {
                Ok(Some(_)) => Submitted,
                Ok(None) => Fatal(RaftReadIndexError::Unavailable),
                Err(error) if called_raft => PossiblySubmitted(error),
                Err(error) => Fatal(RaftReadIndexError::Runtime(error)),
            }
        })();
        #[cfg(feature = "od7-read-trace")]
        watch.diagnostic.update(|diagnostic| {
            let proposal = Proposal {
                prefix,
                prior,
                proof_context: self.0.context,
                cut: proposal_cut,
                entered,
                result: match (&result, entered) {
                    (Submitted, _) => "submitted",
                    (Fatal(_), _) if require_watch => "fatal",
                    (_, true) => "possibly_submitted",
                    (_, false) => "before_proposal",
                },
                generation: fresh.then(|| self.authority_generation()),
            };
            trace::put_record("proposal", &(diagnostic.registration.watch, &proposal));
            if fresh && matches!(result, BeforeProposal(_)) {
                diagnostic.proposal_refusals.push(proposal.clone());
            }
            if direct && fresh && entered {
                diagnostic.proposals.push(proposal.clone());
            }
            diagnostic.proposal = Some(proposal);
        });
        let preserve = match &result {
            Submitted => true,
            BeforeProposal(reason) => generation_changed || reason.permits_put_continuation(),
            PossiblySubmitted(_) => {
                !state.partition_view_fenced
                    && watch
                        .slot_mut(&mut state.put_watches)
                        .is_some_and(|slot| slot.observes_submitted(prefix))
            }
            _ => false,
        };
        if !preserve {
            if let Some(slot) = watch.slot_mut(&mut state.put_watches) {
                slot.revoke(
                    "proposal_failed",
                    #[cfg(feature = "od7-read-trace")]
                    proposal_cut,
                );
            }
        }
        result
    }
}

impl<S: RaftLogStore> RaftReadIndexProof<'_, S> {
    /// Recheck the live watch and proof while waiting for pinned backup coverage.
    /// The callback runs under the apply lock and must not reenter Raft.
    pub fn put_readiness_current(
        &self,
        watch: &RaftPutWatch<'_, S>,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> bool {
        if !std::ptr::eq(self.runtime, watch.runtime) || watch.submission_attempted {
            return false;
        }
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        if self.authority_refusal(&state).is_some()
            || state.put_watches.joint
            || !self.initial_ready(&state)
        {
            return false;
        }
        let Some(snapshot) = state.cached_partition_snapshot() else {
            return false;
        };
        snapshot.applied_index == snapshot.commit_index
            && watch.slot_mut(&mut state.put_watches).is_some_and(|slot| {
                matches!(slot.phase, Phase::Watching)
                    && slot.matches_snapshot(&snapshot, watch.partition)
                    && snapshot.value_prefixes.get(&watch.partition).copied() == slot.prior
            })
            && ready(&snapshot)
    }
}

impl<S: RaftLogStore> RaftValueWriteFence<'_, S> {
    /// Authority generation recorded by the initial or continuation proof.
    pub fn authority_generation(&self) -> u64 {
        self.0.put_attempt.as_ref().map_or_else(
            || self.0.initial_cut().map_or(0, |cut| cut.generation),
            |tag| tag.generation,
        )
    }

    /// Only a still-watched image can discard a cut on an observed authority change.
    pub fn installed_authority_changed(
        &self,
        watch: &RaftPutWatch<'_, S>,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
    ) -> bool {
        std::ptr::eq(self.0.runtime, watch.runtime)
            && watch.installed_authority_changed(prefix, prior, self.authority_generation())
    }

    /// Recheck authority and the watched image at the failed replica RPC boundary.
    pub fn check_replica_retry(
        &self,
        watch: &RaftPutWatch<'_, S>,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> Result<(), RaftFenceRefusal> {
        let refused = RaftFenceRefusal {
            precondition: true,
            ..RaftFenceRefusal::default()
        };
        if !std::ptr::eq(self.0.runtime, watch.runtime)
            || watch.submission_attempted
            || prefix.partition != watch.partition
        {
            return Err(refused);
        }
        let mut state = self
            .0
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        if watch.slot_mut(&mut state.put_watches).is_some_and(|slot| {
            slot.watching_installed(prefix, prior)
                && slot.authority_generation > self.authority_generation()
        }) {
            return Err(self.0.refusal(&state, false));
        }
        if let Some(reason) = self.0.authority_refusal(&state) {
            return Err(reason);
        }
        let snapshot = state.cached_partition_snapshot().ok_or(refused)?;
        if state.put_watches.joint
            || snapshot.applied_index != snapshot.commit_index
            || snapshot.value_prefixes.get(&watch.partition).copied() != prior
            || !watch.slot_mut(&mut state.put_watches).is_some_and(|slot| {
                matches!(slot.phase, Phase::Watching)
                    && slot.prior == prior
                    && slot.allows_put_attempt(self.0.put_attempt.as_ref(), prefix)
                    && slot.matches_snapshot(&snapshot, watch.partition)
            })
            || !ready(&snapshot)
        {
            return Err(refused);
        }
        Ok(())
    }
}

impl<'a, S: RaftLogStore> RaftPutWatch<'a, S> {
    /// Check the exact installed registration against the preceding fence generation.
    pub fn installed_authority_changed(
        &self,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        generation: u64,
    ) -> bool {
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        !self.submission_attempted
            && self.slot_mut(&mut state.put_watches).is_some_and(|slot| {
                slot.watching_installed(prefix, prior) && slot.authority_generation > generation
            })
    }
    pub(super) fn record_fresh_install(
        &self,
        state: &mut RaftRuntimeState<S>,
        proof: &RaftReadIndexProof<'_, S>,
        snapshot: &RaftPartitionSnapshot,
        prefix: PartitionValuePrefix,
    ) -> bool {
        if !std::ptr::eq(self.runtime, proof.runtime)
            || self.submission_attempted
            || prefix.partition != self.partition
            || prefix.epoch != proof.authority.epoch
            || proof
                .initial
                .as_ref()
                .is_some_and(|initial| !Arc::ptr_eq(&initial.token, &self.token))
            || state.put_watches.authority != Some(proof.authority)
        {
            return false;
        }
        #[cfg(feature = "od7-read-trace")]
        let cut = PutWatchCut::capture(state, None);
        if let Some(slot) = self.slot_mut(&mut state.put_watches).filter(|slot| {
            matches!(slot.phase, Phase::Watching)
                && slot.attempt == 0
                && slot.fresh_install.is_none()
                && (!slot.placement.1.is_empty() || proof.reauthorizes_initial_route())
                && snapshot.value_prefixes.get(&prefix.partition).copied() == slot.prior
                // Applied placement changes and authority loss revoke this slot
                // before installation. Its token still binds the original roles.
                && follows_prefix(prefix, slot.prior)
        }) {
            slot.initial_prepare_started = true;
            slot.proposal_configuration = proof.authority.configuration_index;
            slot.fresh_install = Some(FreshInstall {
                prefix,
                generation: proof.initial_cut().map_or(0, |cut| cut.generation),
            });
            #[cfg(feature = "od7-read-trace")]
            slot.diagnostic.update(|diagnostic| {
                diagnostic.fresh_install = Some(FreshInstallTrace {
                    prefix,
                    prior: slot.prior,
                    proof_context: proof.context,
                    prepare_started: true,
                    cut,
                    generation: proof.initial_cut().map(|cut| cut.generation),
                });
            });
            return true;
        }
        false
    }

    pub(super) fn release_ordinary_owner_only_initial(&self, state: &mut RaftRuntimeState<S>) {
        if self
            .slot_mut(&mut state.put_watches)
            .is_some_and(|slot| slot.placement.1.is_empty())
        {
            state.put_watches.slots.remove(&self.partition);
            if state.put_watches.slots.is_empty() {
                state.put_watches = PutWatches::default();
            }
            self.released.store(true, Ordering::Release);
        }
    }

    pub(super) fn initial_put(&self, runtime: &RaftMetadataRuntime<S>) -> Option<InitialPut> {
        (std::ptr::eq(self.runtime, runtime) && !self.submission_attempted).then(|| InitialPut {
            partition: self.partition,
            token: self.token.clone(),
            epoch_available: false,
            reissued: false,
            cut: None,
            probe_retired: None,
            #[cfg(feature = "od7-read-trace")]
            watch_id: self.diagnostic.watch_id(),
        })
    }

    pub(super) fn matches_initial(
        &self,
        initial: &InitialPut,
        runtime: &RaftMetadataRuntime<S>,
    ) -> bool {
        std::ptr::eq(self.runtime, runtime)
            && self.partition == initial.partition
            && Arc::ptr_eq(&self.token, &initial.token)
            && !self.submission_attempted
    }

    /// Keep diagnostic evidence for this invocation after its slot is cleared.
    #[cfg(feature = "od7-read-trace")]
    pub fn observation(&self) -> RaftPutObservation {
        self.diagnostic.clone()
    }

    /// Record a caller-side refusal before it requests a confirmation candidate.
    #[cfg(feature = "od7-read-trace")]
    pub fn note_candidate_refusal(&self, reason: &'static str) {
        self.diagnostic
            .update(|diagnostic| diagnostic.candidate_check_refusal = Some(reason));
    }

    fn slot_mut<'w>(&self, watches: &'w mut PutWatches) -> Option<&'w mut Slot> {
        watches.slots.get_mut(&self.partition).filter(|slot| {
            Arc::ptr_eq(&slot.token, &self.token) && !matches!(slot.phase, Phase::Revoked)
        })
    }

    fn revoke(&self) {
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        #[cfg(feature = "od7-read-trace")]
        let cut = PutWatchCut::capture(&state, None);
        if let Some(slot) = self.slot_mut(&mut state.put_watches) {
            slot.revoke(
                "different_runtime",
                #[cfg(feature = "od7-read-trace")]
                cut,
            );
        }
    }

    /// Whether this registration can still establish continuity.
    pub fn intact(&self) -> bool {
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        self.slot_mut(&mut state.put_watches).is_some()
    }

    /// Check that the coverage RPCs still belong to this unconsumed permit.
    pub fn continuation_current(
        &self,
        permit: &RaftPutContinuation,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> bool {
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        self.partition == permit.installed.partition
            && Arc::ptr_eq(&self.token, &permit.attempt.token)
            && permit.can_begin(&state, permit.authority)
            && state.cached_partition_snapshot().is_some_and(|snapshot| {
                snapshot.applied_index == snapshot.commit_index && ready(&snapshot)
            })
    }

    /// The old certificate, invalidating epoch and first index that excluded it.
    pub fn expired_proposal(&self) -> Option<(PartitionValuePrefix, ClusterEpoch, u64)> {
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        match self.slot_mut(&mut state.put_watches)?.phase {
            Phase::ProposalExpired {
                prefix,
                invalidated_at,
                invalidated_epoch,
            } => Some((prefix, invalidated_epoch, invalidated_at)),
            _ => None,
        }
    }

    /// Select a continuation cut for the installed certificate and its exact predecessor.
    /// A later selection supersedes any earlier unconsumed permit for this watch.
    pub fn continuation(
        &mut self,
        installed: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        installed_configuration: u64,
    ) -> Option<RaftPutContinuation> {
        self.continuation_status(installed, prior, installed_configuration)
            .ok()
    }

    /// Inspect the installed watch before deciding to wait, issue, or stop.
    pub fn continuation_status(
        &mut self,
        installed: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        installed_configuration: u64,
    ) -> Result<RaftPutContinuation, RaftPutContinuationRefusal> {
        use RaftPutContinuationRefusal::{Rejected, WaitForLeader};
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        let authority = state.read_authority();
        #[cfg(feature = "od7-read-trace")]
        let committed_term = state
            .raw_node
            .raft
            .raft_log
            .term(state.raw_node.raft.raft_log.committed)
            .ok();
        let joint = state.put_watches.joint;
        let snapshot = state.cached_partition_snapshot();
        let ready = authority.zip(snapshot).filter(|(authority, snapshot)| {
            !joint
                && snapshot.applied_index == snapshot.commit_index
                && snapshot.applied_index >= authority.configuration_index
        });
        let leader_ready =
            authority.is_some_and(|authority| state.check_confirmation_leader(authority).is_ok());
        let Some(slot) = self.slot_mut(&mut state.put_watches) else {
            return Err(Rejected);
        };
        let fresh = (!self.submission_attempted && slot.watching_installed(installed, prior))
            || (self.submission_attempted
                && matches!(slot.phase, Phase::ProposalExpired { prefix, .. } if prefix == installed)
                && slot.observes_submitted(installed)
                && slot.prior == prior
                && slot.proposal_configuration == installed_configuration);
        if self.partition != installed.partition || matches!(slot.phase, Phase::Revoked) {
            return Err(Rejected);
        }
        let Some((authority, snapshot)) = ready.filter(|_| !fresh || leader_ready) else {
            return Err(if fresh { WaitForLeader } else { Rejected });
        };
        let Some(attempt) = slot.attempt.checked_add(1) else {
            return Err(Rejected);
        };
        let permit = RaftPutContinuation {
            installed,
            prior,
            installed_configuration,
            attempt: PutAttempt {
                partition: self.partition,
                token: self.token.clone(),
                number: attempt,
                generation: slot.authority_generation,
            },
            fresh,
            authority,
            index: snapshot.applied_index,
            begin_attempted: false,
            context: None,
            #[cfg(feature = "od7-read-trace")]
            invalidation: match slot.phase {
                Phase::ProposalExpired {
                    invalidated_at,
                    invalidated_epoch,
                    ..
                } => Some((invalidated_epoch.value(), invalidated_at)),
                _ => None,
            },
            #[cfg(feature = "od7-read-trace")]
            last_transition_index: slot.last_transition_index,
            #[cfg(feature = "od7-read-trace")]
            trace_authority: fresh.then(|| {
                (
                    slot.diagnostic.watch_id(),
                    authority.term,
                    authority.leader,
                    committed_term.unwrap_or_default(),
                )
            }),
        };
        if !slot.allows_continuation(&snapshot, &permit) {
            return Err(Rejected);
        }
        slot.attempt = attempt;
        Ok(permit)
    }

    /// An interrupted RPC can be retried only when this registration observed a new cut.
    pub fn continuation_cut_changed(&self, permit: &RaftPutContinuation) -> bool {
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        let current = state.put_watches.authority;
        self.slot_mut(&mut state.put_watches).is_some_and(|slot| {
            Arc::ptr_eq(&permit.attempt.token, &slot.token)
                && permit.attempt.number == slot.attempt
                && matches!(slot.phase, Phase::Watching | Phase::ProposalExpired { .. })
                && (current != Some(permit.authority)
                    || permit.attempt.generation < slot.authority_generation)
        })
    }

    /// Issue the only Safe ReadIndex that can satisfy this continuation permit.
    pub fn begin_continuation(
        &self,
        permit: &mut RaftPutContinuation,
        observe: bool,
    ) -> Result<(RaftReadIndexRequest<'a, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        if std::mem::replace(&mut permit.begin_attempted, true)
            || self.partition != permit.installed.partition
            || !Arc::ptr_eq(&self.token, &permit.attempt.token)
        {
            return Err(RaftReadIndexError::Unavailable);
        }
        #[cfg(not(feature = "od7-read-trace"))]
        let _ = observe;
        self.runtime.issue_read_index_inner(
            ReadIndexMode::ContinuePut(permit),
            #[cfg(feature = "od7-read-trace")]
            observe,
        )
    }

    /// Consume the permit and its fresh proof under the Raft apply lock.
    /// The caller holds its storage lane and checks the pending image, copy
    /// readiness, scope, and original deadline inside `install`. At the same
    /// epoch it must keep the original image, otherwise it may install `next`.
    /// The callback must not reenter Raft. Return false to decline continuation.
    pub fn continue_write(
        &mut self,
        permit: RaftPutContinuation,
        proof: RaftReadIndexProof<'a, S>,
        next: PartitionValuePrefix,
        install: impl FnOnce(&RaftPartitionSnapshot, NonZeroU64) -> bool,
    ) -> Result<RaftValueWriteFence<'a, S>, RaftReadIndexError> {
        let refused = RaftReadIndexError::Unavailable;
        if !std::ptr::eq(self.runtime, proof.runtime)
            || self.partition != permit.installed.partition
            || self.partition != next.partition
            || !Arc::ptr_eq(&self.token, &permit.attempt.token)
            || permit.context != Some(proof.context)
            || !proof
                .put_attempt
                .as_ref()
                .is_some_and(|tag| tag.matches(&permit.attempt))
            || proof.authority != permit.authority
            || permit.authority.configuration_index > permit.index
            || permit.index > proof.index.get()
            || next.epoch != permit.authority.epoch
            || !follows_prefix(next, permit.prior)
            || (next.epoch == permit.installed.epoch && next != permit.installed)
        {
            return Err(refused);
        }
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        if !permit.can_begin(&state, proof.authority) {
            return Err(refused);
        }
        let snapshot = state
            .cached_partition_snapshot()
            .ok_or(RaftReadIndexError::Unavailable)?;
        if snapshot.applied_index != snapshot.commit_index
            || proof.index.get() > snapshot.applied_index
        {
            return Err(refused);
        }
        let slot = self
            .slot_mut(&mut state.put_watches)
            .ok_or(RaftReadIndexError::Unavailable)?;
        if !slot.allows_continuation(&snapshot, &permit) || !install(&snapshot, proof.index) {
            return Err(refused);
        }
        slot.continued = Some(next);
        if permit.fresh {
            slot.fresh_install = Some(FreshInstall {
                prefix: next,
                generation: permit.attempt.generation,
            });
        }
        slot.proposal_configuration = proof.authority.configuration_index;
        slot.set_phase(Phase::Watching);
        self.submission_attempted = false;
        Ok(RaftValueWriteFence(proof))
    }

    /// Check the exact attempt again after a step that released the Raft lock.
    ///
    /// A refusal identifies a local leadership transfer at the same cut.
    pub fn check_candidate(
        &self,
        candidate: &RaftPutCandidate,
    ) -> Result<(), RaftPutCandidateRefusal> {
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        if !Arc::ptr_eq(&self.token, &candidate.attempt.token) {
            return Err(RaftPutCandidateRefusal::Unavailable);
        }
        let authority = state
            .read_authority()
            .ok_or(RaftPutCandidateRefusal::Unavailable)?;
        candidate.check_begin(&state, authority)
    }

    /// Issue a new candidate and retire every previous attempt for this watch.
    pub fn candidate(&mut self) -> Option<RaftPutCandidate> {
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        macro_rules! refused {
            ($reason:literal) => {{
                #[cfg(feature = "od7-read-trace")]
                self.note_candidate_refusal($reason);
                return None;
            }};
        }
        let Some(authority) = state.read_authority() else {
            refused!("no_authority")
        };
        let Some(snapshot) = state.cached_partition_snapshot() else {
            refused!("view_fenced")
        };
        if state.put_watches.joint {
            refused!("joint_configuration");
        }
        #[cfg(feature = "od7-read-trace")]
        let cut = PutWatchCut::capture(&state, None);
        let Some(slot) = self.slot_mut(&mut state.put_watches) else {
            refused!("revoked")
        };
        let Phase::Applied(prefix, effect_index) = slot.phase else {
            refused!("phase_not_applied");
        };
        if snapshot.applied_index != snapshot.commit_index
            || snapshot.applied_index < effect_index
            || snapshot.applied_index < authority.configuration_index
        {
            refused!("applied_behind");
        }
        if snapshot.epoch < prefix.epoch
            || (snapshot.epoch == prefix.epoch
                && (slot.configuration_transitions == 0
                    || authority.configuration_index <= slot.proposal_configuration))
        {
            refused!("epoch_not_advanced");
        }
        let authority_generation = slot.authority_generation;
        let direct = slot.surviving_proposal;
        if direct && state.check_confirmation_leader(authority).is_err() {
            refused!("leader_not_ready");
        }
        let slot = self
            .slot_mut(&mut state.put_watches)
            .expect("checked PUT slot");
        if !slot.matches_effect(&snapshot, prefix) {
            slot.revoke(
                "candidate_effect_mismatch",
                #[cfg(feature = "od7-read-trace")]
                cut,
            );
            refused!("effect_mismatch");
        }
        let Some(attempt) = slot.attempt.checked_add(1) else {
            slot.revoke(
                "attempt_counter_exhausted",
                #[cfg(feature = "od7-read-trace")]
                cut,
            );
            refused!("attempt_counter_exhausted");
        };
        #[cfg(feature = "od7-read-trace")]
        self.diagnostic
            .update(|diagnostic| diagnostic.candidate_check_refusal = None);
        slot.attempt = attempt;
        Some(RaftPutCandidate {
            partition: self.partition,
            attempt: PutAttempt {
                partition: self.partition,
                token: self.token.clone(),
                number: slot.attempt,
                generation: authority_generation,
            },
            authority,
            authority_generation,
            direct,
            #[cfg(feature = "od7-read-trace")]
            election_watch: direct.then(|| slot.diagnostic.watch_id()),
            index: snapshot.applied_index,
            effect_index,
            transitions: slot.transitions,
            last_transition_index: slot.last_transition_index,
            begin_attempted: false,
            context: None,
        })
    }

    /// Issue the Safe ReadIndex for this attempt after the caller's replica checks.
    /// The candidate can be used to begin confirmation only once, even on error.
    pub fn begin_confirmation(
        &self,
        candidate: &mut RaftPutCandidate,
        observe: bool,
    ) -> Result<(RaftReadIndexRequest<'a, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        if std::mem::replace(&mut candidate.begin_attempted, true)
            || self.partition != candidate.partition
            || !Arc::ptr_eq(&self.token, &candidate.attempt.token)
        {
            return Err(RaftReadIndexError::Unavailable);
        }
        #[cfg(not(feature = "od7-read-trace"))]
        let _ = observe;
        self.runtime.issue_read_index_inner(
            ReadIndexMode::ConfirmPut(candidate),
            #[cfg(feature = "od7-read-trace")]
            observe,
        )
    }

    /// Consume both pieces of evidence. The final callback must not reenter Raft.
    pub fn confirm(
        &mut self,
        candidate: RaftPutCandidate,
        proof: RaftReadIndexProof<'a, S>,
        validate: impl FnOnce(&RaftPartitionSnapshot, NonZeroU64) -> bool,
    ) -> RaftPutCheck {
        use RaftPutCheck::{Confirmed, Rejected, Retry};
        if !std::ptr::eq(self.runtime, proof.runtime)
            || self.partition != candidate.partition
            || !Arc::ptr_eq(&self.token, &candidate.attempt.token)
            || candidate.context != Some(proof.context)
            || !proof
                .put_attempt
                .as_ref()
                .is_some_and(|tag| tag.matches(&candidate.attempt))
            || proof.authority != candidate.authority
            || candidate.effect_index > candidate.index
            || candidate.authority.configuration_index > candidate.index
            || candidate.index > proof.index.get()
        {
            return Rejected;
        }

        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        state.check_put_authority();
        let authority = state.read_authority();
        let leader_status = if candidate.direct {
            authority
                .ok_or(RaftPutCandidateRefusal::Unavailable)
                .and_then(|authority| state.check_confirmation_leader(authority))
                .map(|_| ())
        } else {
            Ok(())
        };
        let Some(snapshot) = state.cached_partition_snapshot() else {
            return Rejected;
        };
        let joint = state.put_watches.joint;
        let Some(slot) = self.slot_mut(&mut state.put_watches) else {
            return Rejected;
        };
        let Phase::Applied(prefix, index) = slot.phase else {
            return Rejected;
        };
        if slot.attempt != candidate.attempt.number
            || index != candidate.effect_index
            || !slot.matches_effect(&snapshot, prefix)
        {
            return Rejected;
        }
        if authority != Some(candidate.authority)
            || slot.authority_generation != candidate.authority_generation
            || joint
            || snapshot.applied_index != snapshot.commit_index
            || proof.index.get() > snapshot.applied_index
        {
            return Retry;
        }
        match leader_status {
            Err(RaftPutCandidateRefusal::LeaderTransfer) => {
                return RaftPutCheck::RetryDuringLeaderTransfer
            }
            Err(RaftPutCandidateRefusal::Unavailable) => return Retry,
            Ok(()) => {}
        }
        slot.phase = Phase::Revoked;
        #[cfg(feature = "od7-read-trace")]
        slot.diagnostic
            .update(|diagnostic| diagnostic.phase = "consumed");
        if validate(&snapshot, proof.index) {
            Confirmed
        } else {
            Rejected
        }
    }
}

impl<S: RaftLogStore> Drop for RaftPutWatch<'_, S> {
    fn drop(&mut self) {
        if self.released.load(Ordering::Acquire) {
            return;
        }
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        let watches = &mut state.put_watches;
        if watches
            .slots
            .get(&self.partition)
            .is_some_and(|slot| Arc::ptr_eq(&slot.token, &self.token))
        {
            watches.slots.remove(&self.partition);
            if watches.slots.is_empty() {
                watches.authority = None;
                watches.term_leader = 0;
            }
        }
    }
}

impl RaftPutCandidate {
    /// Epoch the replica checks must prove.
    pub fn epoch(&self) -> ClusterEpoch {
        self.authority.epoch
    }

    /// Whether this attempt follows a change of term or loss of the known leader.
    pub fn reacquired_leader(&self) -> bool {
        self.authority_generation != 0
    }

    /// Applied configuration of this candidate and its required ReadIndex.
    #[cfg(feature = "od7-read-trace")]
    pub fn configuration_index(&self) -> u64 {
        self.authority.configuration_index
    }

    /// Registration and authority coordinates for election-aware M3 attempts.
    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_authority(&self) -> Option<(u64, u64, u64, u64)> {
        Some((
            self.election_watch?,
            self.authority_generation,
            self.authority.term,
            self.authority.leader,
        ))
    }

    /// Applied index of the candidate cut.
    pub fn index(&self) -> u64 {
        self.index
    }

    /// Index of the first actual application of the watched prefix.
    pub fn effect_index(&self) -> u64 {
        self.effect_index
    }

    /// Number of placement epoch transitions since registration.
    pub fn transitions(&self) -> u64 {
        self.transitions
    }

    /// Index of the last transition since registration.
    pub fn last_transition_index(&self) -> u64 {
        self.last_transition_index
    }

    pub(super) fn can_begin<S: RaftLogStore>(
        &self,
        state: &RaftRuntimeState<S>,
        authority: Authority,
    ) -> bool {
        self.check_begin(state, authority).is_ok()
    }

    fn check_begin<S: RaftLogStore>(
        &self,
        state: &RaftRuntimeState<S>,
        authority: Authority,
    ) -> Result<(), RaftPutCandidateRefusal> {
        let current = self.authority == authority
            && !state.put_watches.joint
            && state.put_watches.authority == Some(authority)
            && state
                .put_watches
                .slots
                .get(&self.partition)
                .is_some_and(|slot| {
                    Arc::ptr_eq(&self.attempt.token, &slot.token)
                        && self.attempt.number == slot.attempt
                        && self.authority_generation == slot.authority_generation
                        && matches!(slot.phase, Phase::Applied(_, _))
                });
        if !current {
            return Err(RaftPutCandidateRefusal::Unavailable);
        }
        if self.direct {
            state.check_confirmation_leader(authority)?;
        }
        Ok(())
    }

    pub(super) fn bind_context(&mut self, context: ReadContext) -> PutAttempt {
        self.context = Some(context);
        self.attempt.clone()
    }
}

impl RaftPutContinuation {
    #[cfg(feature = "od7-read-trace")]
    pub(super) fn trace_read_binding(&self) -> Option<[u64; 3]> {
        self.trace_authority
            .map(|(watch, _, _, _)| [watch, self.attempt.number, self.attempt.generation])
    }

    /// Registration and current leader commit term sampled at permit selection.
    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_installed_authority(&self) -> Option<(u64, u64, u64, u64)> {
        self.trace_authority
    }
    /// The generation this attempt must match through proposal.
    pub fn authority_generation(&self) -> u64 {
        self.attempt.generation
    }

    /// Epoch at the selected cut, which the candidate certificate must use.
    pub fn epoch(&self) -> ClusterEpoch {
        self.authority.epoch
    }

    /// Applied configuration at the selected cut.
    pub fn configuration_index(&self) -> u64 {
        self.authority.configuration_index
    }

    /// Applied index selected before issuing the continuation's ReadIndex.
    pub fn index(&self) -> u64 {
        self.index
    }

    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn trace_transition(&self) -> (Option<(u64, u64)>, u64) {
        (self.invalidation, self.last_transition_index)
    }

    pub(super) fn can_begin<S: RaftLogStore>(
        &self,
        state: &RaftRuntimeState<S>,
        authority: Authority,
    ) -> bool {
        self.authority == authority
            && state.read_authority() == Some(authority)
            && (!self.fresh || state.check_confirmation_leader(authority).is_ok())
            && !state.put_watches.joint
            && state.put_watches.authority == Some(authority)
            && state
                .put_watches
                .slots
                .get(&self.installed.partition)
                .is_some_and(|slot| {
                    self.attempt.matches_slot(slot)
                        && matches!(slot.phase, Phase::Watching | Phase::ProposalExpired { .. })
                })
    }

    pub(super) fn bind_context(&mut self, context: ReadContext) -> PutAttempt {
        self.context = Some(context);
        self.attempt.clone()
    }
}

impl Slot {
    fn retire_initial_probes(&self) {
        if let Some(retired) = &self.initial_probe_retired {
            retired.store(true, Ordering::Release);
        }
    }
    #[cfg(feature = "od7-read-trace")]
    fn trace_initial_transition(&self, cut: PutWatchCut, joint: bool, reason: &'static str) {
        if self.waiting_initial() {
            self.diagnostic.update(|diagnostic| {
                diagnostic.initial_transitions.push(InitialTransition {
                    cut,
                    generation: self.authority_generation,
                    joint,
                    reason,
                });
            });
        }
    }
    fn waiting_initial(&self) -> bool {
        self.wait_initial
            && matches!(self.phase, Phase::Watching)
            && !self.initial_prepare_started
            && self.fresh_install.is_none()
            && self.continued.is_none()
            && self.attempt == 0
    }

    fn observes_submitted(&self, prefix: PartitionValuePrefix) -> bool {
        self.surviving_proposal
            && self
                .fresh_install
                .is_some_and(|image| image.prefix == prefix)
    }

    fn watching_installed(
        &self,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
    ) -> bool {
        matches!(self.phase, Phase::Watching)
            && self.prior == prior
            && self
                .fresh_install
                .is_some_and(|installed| installed.prefix == prefix)
    }

    fn allows_put_attempt(
        &self,
        attempt: Option<&PutAttempt>,
        prefix: PartitionValuePrefix,
    ) -> bool {
        match (attempt, self.continued) {
            (None, None) => true,
            (Some(tag), Some(installed)) => installed == prefix && tag.matches_slot(self),
            _ => false,
        }
    }

    fn set_phase(&mut self, phase: Phase) {
        self.redelivery_interrupt.take();
        #[cfg(feature = "od7-read-trace")]
        self.diagnostic.update(|diagnostic| {
            diagnostic.phase = phase.label();
            if let Phase::Applied(_, index) = phase {
                diagnostic.effect_index = Some(index);
            }
        });
        self.phase = phase;
    }

    fn revoke(
        &mut self,
        reason: &'static str,
        #[cfg(feature = "od7-read-trace")] cut: PutWatchCut,
    ) {
        self.redelivery_interrupt.take();
        self.retire_initial_probes();
        #[cfg(not(feature = "od7-read-trace"))]
        let _ = reason;
        #[cfg(feature = "od7-read-trace")]
        self.record_loss(reason, cut, Phase::Revoked.label());
        self.phase = Phase::Revoked;
    }

    #[cfg(feature = "od7-read-trace")]
    fn record_loss(&self, reason: &'static str, cut: PutWatchCut, phase: &'static str) {
        self.diagnostic.update(|diagnostic| {
            if diagnostic.revocation.is_none() && !matches!(self.phase, Phase::Revoked) {
                let revocation = Revocation {
                    reason,
                    cut,
                    phase: self.phase.label(),
                    at: tokio::time::Instant::now(),
                };
                trace::put_record("revocation", &(diagnostic.registration.watch, &revocation));
                diagnostic.revocation = Some(revocation);
            }
            diagnostic.phase = phase;
        });
    }

    fn matches_snapshot(&self, snapshot: &RaftPartitionSnapshot, p: PartitionId) -> bool {
        self.initial_epoch.value().checked_add(self.transitions) == Some(snapshot.epoch.value())
            && !active_task(snapshot.primary_rebalance.as_ref(), p)
            && valid_roster(&snapshot.members, snapshot.epoch)
            && snapshot_placement(snapshot, p, self.placement.1.len()).as_ref()
                == Some(&self.placement)
    }

    fn matches_effect(
        &self,
        snapshot: &RaftPartitionSnapshot,
        prefix: PartitionValuePrefix,
    ) -> bool {
        snapshot.value_prefixes.get(&prefix.partition) == Some(&prefix)
            && self.matches_snapshot(snapshot, prefix.partition)
    }

    fn allows_continuation(
        &self,
        snapshot: &RaftPartitionSnapshot,
        permit: &RaftPutContinuation,
    ) -> bool {
        let installed = permit.installed;
        let configuration = permit.authority.configuration_index;
        if self.prior != permit.prior
            || snapshot.value_prefixes.get(&installed.partition).copied() != self.prior
            || !follows_prefix(installed, self.prior)
            || !self.matches_snapshot(snapshot, installed.partition)
            || installed.epoch < self.initial_epoch
            || installed.epoch > snapshot.epoch
            || permit.installed_configuration < self.proposal_configuration
            || permit.installed_configuration > configuration
            || self.fresh_install.is_some_and(|image| {
                image.prefix != installed
                    || permit.installed_configuration != self.proposal_configuration
            })
        {
            return false;
        }
        match self.phase {
            Phase::Watching => {
                self.continued.is_none_or(|allowed| installed == allowed)
                    && (installed.epoch < snapshot.epoch
                        || permit.installed_configuration < configuration
                        || (permit.fresh
                            && self.fresh_install.is_some_and(|installed| {
                                installed.generation < permit.attempt.generation
                            })))
            }
            Phase::ProposalExpired {
                prefix,
                invalidated_at,
                invalidated_epoch,
            } => {
                (permit.fresh || self.authority_generation == 0)
                    && installed == prefix
                    && prefix.epoch < invalidated_epoch
                    && invalidated_epoch <= snapshot.epoch
                    && invalidated_at <= permit.index
            }
            Phase::Proposed(_) | Phase::Applied(_, _) | Phase::Revoked => false,
        }
    }
}

impl Drop for Slot {
    fn drop(&mut self) {
        self.retire_initial_probes();
    }
}

fn active_task(wave: Option<&PrimaryRebalanceWave>, p: PartitionId) -> bool {
    wave.is_some_and(|wave| {
        !wave.cancelled
            && wave
                .tasks
                .iter()
                .skip(wave.completed)
                .any(|task| task.partition == p)
    })
}

fn valid_roster(members: &[ClusterMember], epoch: ClusterEpoch) -> bool {
    let mut nodes = BTreeSet::new();
    members
        .iter()
        .all(|member| member.is_member() && member.epoch <= epoch && nodes.insert(&member.node_id))
}

fn snapshot_placement(
    snapshot: &RaftPartitionSnapshot,
    p: PartitionId,
    backups: usize,
) -> Option<Placement> {
    admitted_placement(
        p,
        backups,
        &snapshot.members,
        snapshot.value_promotions.get(&p),
        snapshot.value_repairs.get(&p),
    )
}

fn admitted_placement(
    p: PartitionId,
    backups: usize,
    members: &[ClusterMember],
    promotion: Option<&PartitionPromotion>,
    repair: Option<&PartitionReplicaRepair>,
) -> Option<Placement> {
    #[cfg(test)]
    tests::PLACEMENT_CALLS.with(|calls| calls.set(calls.get() + 1));
    if members.len() <= backups {
        return None;
    }
    let placement = primary_rebalance::write_placement(p, backups, members, promotion, repair)?;
    let mut nodes = BTreeSet::new();
    std::iter::once(&placement.0)
        .chain(&placement.1)
        .all(|id| {
            nodes.insert(&id.node)
                && members
                    .iter()
                    .any(|member| member.node_id == id.node && member.generation == id.generation)
        })
        .then_some(placement)
}

pub(crate) struct PutBefore {
    epoch: ClusterEpoch,
    prefix: Option<PartitionValuePrefix>,
}

impl<S: RaftLogStore> RaftRuntimeState<S> {
    fn put_reply_cut(&self, partition: PartitionId) -> Option<RaftPutReplyCut> {
        let raft = &self.raw_node.raft;
        (!self.partition_view_fenced).then(|| RaftPutReplyCut {
            term: raft.term,
            epoch: self.cluster.epoch(),
            leader: self
                .put_observed_authority()
                .map_or(0, |authority| authority.leader),
            configuration_index: self.reads.configuration_index,
            applied: self.applied_index,
            commit: raft.raft_log.committed,
            prefix: self.value_prefixes.get(&partition).copied(),
        })
    }

    pub(crate) fn reset_put_history(&mut self, reason: &'static str, index: Option<u64>) {
        self.put_reply_history = Arc::new(());
        self.clear_put_watches(reason, index);
    }

    #[cfg(feature = "od7-read-trace")]
    pub(super) fn put_attempt_generation(&self, attempt: &PutAttempt) -> Option<u64> {
        self.put_watches
            .slots
            .get(&attempt.partition)
            .filter(|slot| {
                Arc::ptr_eq(&attempt.token, &slot.token) && !matches!(slot.phase, Phase::Revoked)
            })
            .map(|slot| slot.authority_generation)
    }

    pub(super) fn put_attempt_current(&self, attempt: &PutAttempt) -> bool {
        self.put_watches
            .slots
            .get(&attempt.partition)
            .is_some_and(|slot| attempt.matches_slot(slot) && !matches!(slot.phase, Phase::Revoked))
    }

    pub(super) fn initial_put_prepare_started(&self, initial: &InitialPut) -> bool {
        self.put_watches
            .slots
            .get(&initial.partition)
            .is_some_and(|slot| {
                Arc::ptr_eq(&slot.token, &initial.token) && slot.initial_prepare_started
            })
    }

    fn initial_slot(&self, initial: &InitialPut, authority: Authority) -> Option<&Slot> {
        let slot = self.put_watches.slots.get(&initial.partition)?;
        // The per-entry observer revokes on any change to placement, roster,
        // task or predecessor. Verify the observed cut, including skipped epochs.
        (self.put_watches.authority == Some(authority)
            && Arc::ptr_eq(&slot.token, &initial.token)
            && slot.waiting_initial()
            && slot.initial_epoch.value().checked_add(slot.transitions)
                == Some(authority.epoch.value())
            && (authority.configuration_index == slot.proposal_configuration
                || (authority.configuration_index > slot.proposal_configuration
                    && slot.configuration_transitions != 0))
            && self.value_prefixes.get(&initial.partition).copied() == slot.prior
            && self
                .raw_node
                .raft
                .prs()
                .conf()
                .voters()
                .contains(self.raw_node.raft.id))
        .then_some(slot)
    }

    pub(super) fn initial_status(
        &mut self,
        initial: &InitialPut,
        previous: Option<ReadContext>,
        deadline: tokio::time::Instant,
        waited: bool,
        check_route: &dyn Fn(&RaftPartitionSnapshot) -> bool,
    ) -> Result<Option<InitialPutCut>, RaftReadIndexError> {
        use RaftReadIndexError::{Unavailable, WaitForPutLeader};
        self.check_put_authority();
        let authority = self.put_observed_authority().ok_or(Unavailable)?;
        if tokio::time::Instant::now() >= deadline {
            return Err(Unavailable);
        }
        if previous.is_none()
            && !waited
            && self
                .put_watches
                .slots
                .get(&initial.partition)
                .is_some_and(|slot| {
                    Arc::ptr_eq(&slot.token, &initial.token)
                        && slot.interleaved_initial
                        && slot.initial_epoch == authority.epoch
                        && slot.proposal_configuration == authority.configuration_index
                        && authority.leader != 0
                })
        {
            return Ok(None);
        }
        let slot = self.initial_slot(initial, authority).ok_or(Unavailable)?;
        if slot.initial_context != previous
            || initial.cut.is_some_and(|cut| {
                cut.deadline != deadline || !cut.precedes(authority, slot.authority_generation)
            })
        {
            return Err(Unavailable);
        }
        let generation = slot.authority_generation;
        let reauthorize = waited
            || generation != 0
            || slot.transitions != 0
            || slot.configuration_transitions != 0;
        if self.applied_index != self.raw_node.raft.raft_log.committed {
            return Err(Unavailable);
        }
        if self.put_watches.joint {
            return Err(WaitForPutLeader);
        }
        let _commit_term = self
            .check_confirmation_leader(authority)
            .map_err(|_| WaitForPutLeader)?;
        if self.read_authority() != Some(authority)
            || self.applied_index < authority.configuration_index
        {
            return Err(Unavailable);
        }
        if reauthorize {
            let snapshot = self.cached_partition_snapshot().ok_or(Unavailable)?;
            if !check_route(&snapshot) {
                return Err(Unavailable);
            }
        }
        Ok(Some(InitialPutCut {
            authority,
            generation,
            index: self.applied_index,
            deadline,
            reauthorize,
            #[cfg(feature = "od7-read-trace")]
            commit_term: _commit_term,
        }))
    }

    pub(super) fn bind_initial_context(&mut self, initial: &mut InitialPut, context: ReadContext) {
        let slot = self
            .put_watches
            .slots
            .get_mut(&initial.partition)
            .expect("admitted initial PUT");
        slot.retire_initial_probes();
        slot.initial_context = Some(context);
        initial.probe_retired =
            (!slot.placement.1.is_empty()).then(|| Arc::new(AtomicBool::new(false)));
        slot.initial_probe_retired = initial.probe_retired.clone();
    }

    pub(super) fn initial_context_current(
        &self,
        initial: &InitialPut,
        context: ReadContext,
    ) -> bool {
        let Some(cut) = initial.cut else { return true };
        self.initial_slot(initial, cut.authority)
            .is_some_and(|slot| {
                slot.initial_context == Some(context) && slot.authority_generation == cut.generation
            })
    }

    #[cfg(feature = "od7-read-trace")]
    pub(super) fn initial_generation(&self, initial: &InitialPut) -> Option<u64> {
        initial.cut?;
        self.initial_slot(initial, self.put_observed_authority()?)
            .map(|slot| slot.authority_generation)
    }

    pub(super) fn initial_replacement(
        &self,
        initial: &InitialPut,
        context: ReadContext,
    ) -> Option<(Authority, u64)> {
        let cut = initial.cut?;
        let authority = self.put_observed_authority()?;
        let slot = self.initial_slot(initial, authority)?;
        (slot.initial_context == Some(context)
            && cut.precedes(authority, slot.authority_generation))
        .then_some((authority, slot.authority_generation))
    }

    pub(super) fn initial_proof_current(
        &self,
        initial: &InitialPut,
        context: ReadContext,
        index: u64,
    ) -> bool {
        let Some(cut) = initial.cut else { return true };
        self.initial_context_current(initial, context)
            && cut.authority.configuration_index <= cut.index
            && cut.index <= index
            && index <= self.applied_index
            && tokio::time::Instant::now() < cut.deadline
            && !self.put_watches.joint
            // The same term, generation and applied admission index still hold.
            // A commit in that term cannot move backwards at this cut.
            && self.applied_index == self.raw_node.raft.raft_log.committed
            && self.raw_node.raft.prs().conf().voters().contains(cut.authority.leader)
            && self.raw_node.raft.lead_transferee.is_none()
    }

    pub(super) fn start_initial_put_prepare(&mut self, initial: &InitialPut) {
        if let Some(slot) = self.put_watches.slots.get_mut(&initial.partition) {
            if Arc::ptr_eq(&slot.token, &initial.token) {
                slot.initial_prepare_started = true;
                slot.retire_initial_probes();
            }
        }
    }

    pub(super) fn allows_initial_put_refresh(
        &self,
        initial: &InitialPut,
        old: Authority,
        new: Authority,
    ) -> bool {
        let Some(slot) = self.put_watches.slots.get(&initial.partition) else {
            return false;
        };
        let registered = slot.initial_epoch;
        // The previous authority must still be the registration epoch. A
        // replacement proof already in the next epoch cannot spend it again.
        let epoch = initial.epoch_available && old.epoch == registered && one_epoch_later(old, new);
        let configuration = (old.epoch == registered
            || registered.value().checked_add(1) == Some(old.epoch.value()))
            && new.configuration_index > old.configuration_index
            && Authority {
                configuration_index: new.configuration_index,
                ..old
            } == new;
        (epoch || configuration) && self.allows_initial_put(initial, new, None)
    }

    pub(super) fn allows_initial_put(
        &self,
        initial: &InitialPut,
        authority: Authority,
        proof_index: Option<u64>,
    ) -> bool {
        let raft = &self.raw_node.raft;
        if self.put_watches.authority != Some(authority)
            || self.put_watches.joint
            || self.applied_index != raft.raft_log.committed
            || proof_index.is_some_and(|index| {
                index < authority.configuration_index || index > self.applied_index
            })
        {
            return false;
        }
        // The configuration observer keeps this token only across saved applied
        // configurations that continuously include both voting endpoints.
        let Some(slot) = self.put_watches.slots.get(&initial.partition) else {
            return false;
        };
        if !Arc::ptr_eq(&slot.token, &initial.token)
            || !matches!(slot.phase, Phase::Watching)
            || slot.initial_prepare_started
            || slot.continued.is_some()
            || slot.attempt != 0
            || (authority.configuration_index > slot.proposal_configuration
                && slot.configuration_transitions == 0)
            || self.value_prefixes.get(&initial.partition).copied() != slot.prior
        {
            return false;
        }
        let conf = raft.prs().conf().to_conf_state();
        conf.voters.contains(&raft.id)
            && conf.voters.contains(&authority.leader)
            && self
                .partition_snapshot()
                .is_some_and(|snapshot| slot.matches_snapshot(&snapshot, initial.partition))
    }

    pub(crate) fn apply_configuration(
        &mut self,
        index: u64,
        apply: impl FnOnce(&mut Self) -> raft::Result<ConfState>,
    ) -> CacheResult<()> {
        self.check_put_authority();
        let before = self
            .put_watches
            .authority
            .map(|authority| (authority, self.raw_node.raft.prs().conf().clone()));
        self.retire_configuration_read_queue();
        let conf = apply(self).map_err(crate::to_cache_error)?;
        #[cfg(feature = "test-failpoints")]
        fail::fail_point!("canary_raft_skip_save_conf_state", |_| {
            self.reads.configuration_index = index;
            self.clear_put_watches("configuration_changed", Some(index));
            Ok(())
        });
        #[cfg(feature = "test-failpoints")]
        fail::fail_point!("raft_before_save_conf_state", |_| {
            Err(hydracache::CacheError::Backend(
                "injected crash before raft conf state save".to_owned(),
            ))
        });
        self.raw_node
            .raft
            .raft_log
            .store
            .save_conf_state(&conf)
            .map_err(crate::to_cache_error)?;
        self.reads.configuration_index = index;
        if let Some((old, before)) = before {
            self.observe_put_configuration(old, &before.to_conf_state(), &conf, index);
        }
        Ok(())
    }

    fn observe_put_configuration(
        &mut self,
        old: Authority,
        before: &ConfState,
        after: &ConfState,
        index: u64,
    ) {
        let leader_removed = old.leader != 0 && !after.voters.contains(&old.leader);
        let new = Authority {
            configuration_index: index,
            leader: if leader_removed { 0 } else { old.leader },
            ..old
        };
        let local = self.raw_node.raft.id;
        self.put_watches.joint = !after.voters_outgoing.is_empty();
        let observed = self.put_observed_authority().map(|mut observed| {
            // This entry can readmit a leader that the previous voters did not include.
            // The authority check below decides whether that leader may follow.
            if old.leader == 0 {
                observed.leader = 0;
            }
            observed
        });
        if index <= old.configuration_index
            || observed != Some(new)
            || !before.voters.contains(&local)
            || !after.voters.contains(&local)
            || (old.leader != 0 && !before.voters.contains(&old.leader))
        {
            self.clear_put_watches("configuration_changed", Some(index));
            return;
        }
        self.put_watches.authority = Some(new);
        #[cfg(feature = "od7-read-trace")]
        let configuration_cut = PutWatchCut::capture(self, Some(index)).with_leader(new.leader);
        for slot in self.put_watches.slots.values_mut() {
            // The new authority fences every earlier attempt without changing its effect.
            slot.redelivery_interrupt.take();
            slot.configuration_transitions += 1;
            slot.retire_initial_probes();
            #[cfg(feature = "od7-read-trace")]
            if !leader_removed {
                slot.trace_initial_transition(
                    configuration_cut,
                    self.put_watches.joint,
                    "configuration",
                );
            }
        }
        if leader_removed {
            self.observe_put_authority_loss(
                old,
                new,
                "leader_removed",
                #[cfg(feature = "od7-read-trace")]
                Some(("configuration", 0, 0)),
            );
        }
        // Later entries of this batch compare against the readmitted leader.
        self.check_put_authority_inner(
            #[cfg(feature = "od7-read-trace")]
            Some(("configuration", 0, 0)),
        );
    }

    pub(crate) fn clear_put_watches(&mut self, reason: &'static str, index: Option<u64>) {
        #[cfg(not(feature = "od7-read-trace"))]
        let _ = (reason, index);
        #[cfg(feature = "od7-read-trace")]
        if !self.put_watches.slots.is_empty() {
            let cut = PutWatchCut::capture(self, index);
            for slot in self.put_watches.slots.values_mut() {
                if !matches!(slot.phase, Phase::Revoked) {
                    slot.revoke(reason, cut);
                }
            }
        }
        self.put_watches = PutWatches::default();
    }

    pub(crate) fn check_put_authority(&mut self) {
        self.check_put_authority_inner(
            #[cfg(feature = "od7-read-trace")]
            None,
        );
    }

    pub(crate) fn check_put_authority_inner(
        &mut self,
        #[cfg(feature = "od7-read-trace")] source: Option<(&'static str, u64, u64)>,
    ) {
        if self.put_watches.slots.is_empty() {
            return;
        }
        let current = self.put_observed_authority();
        if current == self.put_watches.authority {
            return;
        }
        let raft = &self.raw_node.raft;
        let Some(old) = self.put_watches.authority else {
            self.clear_put_watches("authority_changed", None);
            return;
        };
        let reason = if old.term != raft.term {
            "term_changed"
        } else if old.leader != 0 && current.is_some_and(|new| new.leader == 0) {
            "leader_lost"
        } else if old.leader == 0 && current.is_some_and(|new| new.leader != 0) {
            "leader_restored"
        } else if old.leader != raft.leader_id {
            "leader_changed"
        } else if old.configuration_index != self.reads.configuration_index {
            "configuration_changed"
        } else {
            "authority_changed"
        };
        let Some(new) = current.filter(|new| {
            new.epoch == old.epoch
                && new.configuration_index == old.configuration_index
                && (new.term > old.term
                    || (new.term == old.term
                        && (new.leader == 0
                            || self.put_watches.term_leader == 0
                            || new.leader == self.put_watches.term_leader)))
        }) else {
            self.clear_put_watches(reason, None);
            return;
        };
        let voters = raft.prs().conf().voters();
        if !voters.contains(raft.id) || (new.leader != 0 && !voters.contains(new.leader)) {
            self.clear_put_watches(reason, None);
            return;
        }
        self.observe_put_authority_loss(
            old,
            new,
            reason,
            #[cfg(feature = "od7-read-trace")]
            source,
        );
    }

    fn observe_put_authority_loss(
        &mut self,
        old: Authority,
        new: Authority,
        reason: &'static str,
        #[cfg(feature = "od7-read-trace")] source: Option<(&'static str, u64, u64)>,
    ) {
        self.put_watches.authority = Some(new);
        if new.term > old.term || new.leader != 0 {
            self.put_watches.term_leader = new.leader;
        }
        let configuration_changed = old.configuration_index != new.configuration_index;
        let revoked_reason = if configuration_changed {
            "configuration_changed"
        } else {
            reason
        };
        #[cfg(feature = "od7-read-trace")]
        let revoked_cut = PutWatchCut::capture(
            self,
            configuration_changed.then_some(new.configuration_index),
        );
        #[cfg(feature = "od7-read-trace")]
        let cut = PutWatchCut::capture(self, None).with_leader(new.leader);
        #[cfg(feature = "od7-read-trace")]
        let role = match self.raw_node.raft.state {
            super::StateRole::Follower => "follower",
            super::StateRole::PreCandidate => "pre_candidate",
            super::StateRole::Candidate => "candidate",
            super::StateRole::Leader => "leader",
        };
        #[cfg(feature = "od7-read-trace")]
        let joint = self.put_watches.joint;
        self.put_watches.slots.retain(|_, slot| {
            slot.redelivery_interrupt.take();
            slot.retire_initial_probes();
            let survives = match slot.phase {
                Phase::Watching => slot.fresh_install.is_some() || slot.waiting_initial(),
                Phase::Proposed(prefix) | Phase::ProposalExpired { prefix, .. } => {
                    slot.observes_submitted(prefix)
                }
                Phase::Applied(..) => slot.surviving_proposal,
                Phase::Revoked => false,
            };
            if survives {
                if let Some(generation) = slot.authority_generation.checked_add(1) {
                    slot.authority_generation = generation;
                    #[cfg(feature = "od7-read-trace")]
                    slot.trace_initial_transition(cut, joint, reason);
                    #[cfg(feature = "od7-read-trace")]
                    slot.diagnostic.update(|diagnostic| {
                        let change = AuthorityChange {
                            watch: diagnostic.registration.watch,
                            partition: diagnostic.registration.partition,
                            generation,
                            reason,
                            phase: slot.phase.label(),
                            previous: old,
                            cut,
                            role,
                            source,
                        };
                        trace::put_record("authority_change", &change);
                        diagnostic.authority_changes.push(change);
                    });
                    return true;
                }
            }
            if !matches!(slot.phase, Phase::Revoked) {
                slot.revoke(
                    revoked_reason,
                    #[cfg(feature = "od7-read-trace")]
                    revoked_cut,
                );
            }
            false
        });
        if self.put_watches.slots.is_empty() {
            self.put_watches = PutWatches::default();
        }
    }

    fn put_observed_authority(&self) -> Option<Authority> {
        let raft = &self.raw_node.raft;
        if raft.leader_id != 0 {
            return self.read_authority().map(|mut authority| {
                // A follower can still report the leader whose removal it just applied.
                let conf = raft.prs().conf();
                if !conf.voters().contains(authority.leader)
                    || (self.put_watches.joint
                        && !conf.to_conf_state().voters.contains(&authority.leader))
                {
                    authority.leader = 0;
                }
                authority
            });
        }
        if self.partition_view_fenced || raft.read_only.option != ReadOnlyOption::Safe {
            return None;
        }
        Some(Authority {
            term: raft.term,
            leader: 0,
            epoch: self.cluster.epoch(),
            configuration_index: self.reads.configuration_index,
        })
    }

    fn check_confirmation_leader(
        &self,
        authority: Authority,
    ) -> Result<u64, RaftPutCandidateRefusal> {
        let raft = &self.raw_node.raft;
        let voters = raft.prs().conf().voters();
        if !voters.contains(raft.id)
            || !voters.contains(authority.leader)
            || self.applied_index != raft.raft_log.committed
        {
            return Err(RaftPutCandidateRefusal::Unavailable);
        }
        let term = raft
            .raft_log
            .term(raft.raft_log.committed)
            .ok()
            .filter(|&term| term == authority.term)
            .ok_or(RaftPutCandidateRefusal::Unavailable)?;
        if raft.lead_transferee.is_some() {
            return Err(RaftPutCandidateRefusal::LeaderTransfer);
        }
        Ok(term)
    }

    pub(crate) fn before_put_entry(&self, command: &RaftMetadataCommand) -> Option<PutBefore> {
        (!self.put_watches.slots.is_empty()).then(|| PutBefore {
            epoch: self.cluster.epoch(),
            prefix: match command {
                RaftMetadataCommand::CommitValuePrefix(prefix)
                    if self.put_watches.slots.contains_key(&prefix.partition) =>
                {
                    self.value_prefixes.get(&prefix.partition).copied()
                }
                _ => None,
            },
        })
    }

    pub(crate) fn observe_put_entry(
        &mut self,
        before: Option<PutBefore>,
        command: &RaftMetadataCommand,
        membership_changed: bool,
        index: u64,
        #[cfg(feature = "od7-read-trace")] entry_term: u64,
    ) {
        use RaftMetadataCommand::*;
        let Some(before) = before else {
            return;
        };
        let epoch = self.cluster.epoch();
        let transitioned = before.epoch != epoch;
        #[cfg(feature = "od7-read-trace")]
        let cut = PutWatchCut::capture(self, Some(index));
        match command {
            CommitValuePrefix(prefix) => {
                #[cfg(feature = "od7-read-trace")]
                let effect_cut =
                    cut.with_leader(self.put_observed_authority().map_or(0, |a| a.leader));
                if let Some(slot) = self.put_watches.slots.get_mut(&prefix.partition) {
                    let after = self.value_prefixes.get(&prefix.partition).copied();
                    if after != before.prefix {
                        #[cfg(feature = "od7-read-trace")]
                        if let Some(after) = after {
                            slot.diagnostic.update(|diagnostic| {
                                if (matches!(slot.phase, Phase::Proposed(p) if p == after)
                                    && slot.observes_submitted(after))
                                    || diagnostic
                                        .proposals
                                        .iter()
                                        .any(|proposal| proposal.prefix == after)
                                {
                                    diagnostic.effects.push(ProposalEffect {
                                        before: before.prefix,
                                        after,
                                        cut: effect_cut,
                                    });
                                }
                            });
                        }
                        match slot.phase {
                            Phase::Proposed(expected)
                                if before.prefix == slot.prior && after == Some(expected) =>
                            {
                                slot.set_phase(Phase::Applied(expected, index));
                                #[cfg(feature = "od7-read-trace")]
                                if slot.surviving_proposal {
                                    slot.diagnostic.update(|diagnostic| {
                                        diagnostic.effect_cut = Some(effect_cut);
                                    });
                                }
                            }
                            _ => {
                                // The writer can be acquired after another ordinary PUT
                                // has completed on the original route. This never renews
                                // the registration or grants a replacement proof.
                                slot.interleaved_initial |= slot.waiting_initial()
                                    && slot.initial_context.is_none()
                                    && slot.authority_generation == 0
                                    && slot.transitions == 0
                                    && slot.configuration_transitions == 0;
                                slot.revoke(
                                    "different_effect",
                                    #[cfg(feature = "od7-read-trace")]
                                    cut,
                                );
                            }
                        }
                    }
                }
                self.check_put_authority();
                return;
            }
            ClientUpsert { .. } | CommitTopology { .. } => {
                self.check_put_authority();
                return;
            }
            MemberUpsert { .. } | NodeLeft { .. } if transitioned != membership_changed => {
                self.clear_put_watches("membership_epoch_mismatch", Some(index));
                return;
            }
            MemberUpsert { .. }
            | NodeLeft { .. }
            | PromoteValuePartition(_)
            | ReplaceValueReplica(_)
            | PrimaryRebalance(_) => {}
        }
        if !transitioned {
            return;
        }
        let (Some(old), Some(new)) = (self.put_watches.authority, self.put_observed_authority())
        else {
            self.clear_put_watches("authority_lost_on_epoch", Some(index));
            return;
        };
        if old.epoch != before.epoch || !one_epoch_later(old, new) {
            self.clear_put_watches("epoch_authority_discontinuity", Some(index));
            return;
        }
        self.put_watches.authority = Some(new);

        let members = membership_changed.then(|| self.cluster.members());
        if members
            .as_ref()
            .is_some_and(|members| !valid_roster(members, epoch))
        {
            self.clear_put_watches("incompatible_roster", Some(index));
            return;
        }
        for (&p, slot) in &mut self.put_watches.slots {
            if matches!(slot.phase, Phase::Revoked) {
                continue;
            }
            let affected = match command {
                PrimaryRebalance(PrimaryRebalanceCommand::Start { tasks, .. }) => {
                    tasks.iter().any(|task| task.partition == p)
                }
                PromoteValuePartition(plan) => plan.partition == p,
                ReplaceValueReplica(repair) => repair.partition == p,
                MemberUpsert { .. } | NodeLeft { .. } => members.as_ref().is_some_and(|members| {
                    admitted_placement(
                        p,
                        slot.placement.1.len(),
                        members,
                        self.value_promotions.get(&p),
                        self.value_repairs.get(&p),
                    )
                    .as_ref()
                        != Some(&slot.placement)
                }),
                PrimaryRebalance(PrimaryRebalanceCommand::Cancel { .. })
                | CommitValuePrefix(_)
                | ClientUpsert { .. }
                | CommitTopology { .. } => false,
            };
            // An unapplied proposal cannot install at its old epoch after this entry.
            #[cfg(feature = "od7-read-trace")]
            let previous_phase = slot.phase.label();
            if affected {
                #[cfg(feature = "od7-read-trace")]
                let reason = match command {
                    PrimaryRebalance(PrimaryRebalanceCommand::Start { .. }) => "own_task_started",
                    MemberUpsert {
                        node_id,
                        generation,
                        ..
                    } if slot.placement.1.iter().any(|backup| {
                        &backup.node == node_id && backup.generation != *generation
                    }) =>
                    {
                        "backup_generation_changed"
                    }
                    MemberUpsert {
                        node_id,
                        generation,
                        ..
                    } if &slot.placement.0.node == node_id
                        && slot.placement.0.generation != *generation =>
                    {
                        "owner_generation_changed"
                    }
                    MemberUpsert { .. } => "member_placement_changed",
                    NodeLeft { .. } => "member_left_placement_changed",
                    PromoteValuePartition(_) => "primary_promoted",
                    ReplaceValueReplica(_) => "backup_replaced",
                    _ => "placement_changed",
                };
                #[cfg(not(feature = "od7-read-trace"))]
                let reason = "placement_changed";
                slot.revoke(
                    reason,
                    #[cfg(feature = "od7-read-trace")]
                    cut,
                );
            } else {
                slot.transitions += 1;
                slot.retire_initial_probes();
                slot.last_transition_index = index;
                if let Phase::Proposed(prefix) = slot.phase {
                    let expired = Phase::ProposalExpired {
                        prefix,
                        invalidated_at: index,
                        invalidated_epoch: epoch,
                    };
                    #[cfg(feature = "od7-read-trace")]
                    if slot.legacy_proposal {
                        // The legacy caller still ends when its proposed effect is lost.
                        slot.record_loss("epoch_before_effect", cut, expired.label());
                    }
                    slot.set_phase(expired);
                }
            }
            #[cfg(feature = "od7-read-trace")]
            {
                slot.trace_initial_transition(
                    cut.with_leader(new.leader),
                    self.put_watches.joint,
                    "epoch",
                );
                slot.diagnostic.update(|diagnostic| {
                    let transition = EpochTransition {
                        cut,
                        previous_epoch: before.epoch.value(),
                        entry_term,
                        command: trace::kind(command),
                        affects_partition: affected,
                        previous_phase,
                        phase: slot.phase.label(),
                    };
                    if let Phase::ProposalExpired {
                        prefix,
                        invalidated_at,
                        ..
                    } = slot.phase
                    {
                        if invalidated_at == index && slot.observes_submitted(prefix) {
                            diagnostic.invalidations.push(ProposalInvalidation {
                                prefix,
                                prior: slot.prior,
                                transition: transition.clone(),
                            });
                        }
                    }
                    trace::put_record(
                        "epoch_transition",
                        &(diagnostic.registration.watch, &transition),
                    );
                    diagnostic.last_epoch_transition = Some(transition);
                });
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use std::{cell::Cell, future::poll_fn, task::Poll};

    use hydracache::{
        ClusterCandidate, ClusterControlPlane, ClusterGeneration, ClusterNodeId, ClusterRole,
        InMemoryCluster, PrimaryTransferTask,
    };
    use raft::eraftpb::{ConfChangeSingle, ConfChangeTransition};
    use tokio::time::{timeout, Duration};

    use super::*;
    use crate::{
        command_id_for, encode_envelope, ConfChange, ConfChangeType, ConfChangeV2, Entry,
        EntryType, InMemoryRaftLogStore, MessageType, PbMessageExt, RaftMessage,
        RaftMetadataCommandEnvelope, Snapshot,
    };

    const P: PartitionId = PartitionId::new(0);
    const Q: PartitionId = PartitionId::new(1);
    const R: PartitionId = PartitionId::new(2);
    type Watch<'a> = RaftPutWatch<'a, InMemoryRaftLogStore>;

    thread_local! {
        pub(super) static PLACEMENT_CALLS: Cell<u64> = const { Cell::new(0) };
    }

    async fn single(names: &[&str]) -> Box<RaftMetadataRuntime> {
        let runtime = Box::new(RaftMetadataRuntime::single_node("plan020", 1).unwrap());
        for name in names {
            join(&runtime, name, 1).await;
        }
        runtime
    }

    fn follow_peer(runtime: &RaftMetadataRuntime) {
        runtime.propose_add_voter(2).unwrap();
        let mut state = runtime.raft.lock().unwrap();
        let term = state.raw_node.raft.term;
        state.raw_node.raft.become_follower(term, 2);
    }

    async fn join(runtime: &RaftMetadataRuntime, node: &str, generation: u64) {
        runtime
            .join_member(
                ClusterCandidate::member(node).generation(ClusterGeneration::new(generation)),
            )
            .await
            .unwrap();
    }

    fn snapshot(runtime: &RaftMetadataRuntime) -> RaftPartitionSnapshot {
        runtime.partition_snapshot().unwrap()
    }

    fn receive_empty_snapshot(runtime: &RaftMetadataRuntime, term: u64, index: u64) {
        let mut received = Snapshot::default();
        received.mut_metadata().index = index;
        received.mut_metadata().term = term;
        received.mut_metadata().mut_conf_state().voters = vec![1, 2];
        let mut message = RaftMessage {
            from: 2,
            to: 1,
            term,
            ..RaftMessage::default()
        };
        message.set_msg_type(MessageType::MsgSnapshot);
        message.set_snapshot(received);
        runtime
            .step(RaftWireMessage::encode(&message).unwrap())
            .unwrap();
    }

    fn identity(member: &ClusterMember) -> PartitionReplicaIdentity {
        PartitionReplicaIdentity {
            node: member.node_id.clone(),
            generation: member.generation,
        }
    }

    fn placement(runtime: &RaftMetadataRuntime, p: PartitionId, backups: usize) -> Placement {
        snapshot_placement(&snapshot(runtime), p, backups).unwrap()
    }

    fn watch(runtime: &RaftMetadataRuntime, p: PartitionId, backups: usize) -> Watch<'_> {
        let owner = placement(runtime, p, backups).0;
        runtime.watch_put(p, &owner, backups).unwrap().1.unwrap()
    }

    fn next_epoch(epoch: ClusterEpoch) -> ClusterEpoch {
        ClusterEpoch::new(epoch.value() + 1)
    }

    fn prefix(runtime: &RaftMetadataRuntime, p: PartitionId) -> PartitionValuePrefix {
        let view = snapshot(runtime);
        let prior = view.value_prefixes.get(&p);
        let version = prior.map_or(1, |prefix| prefix.version + 1);
        let mut digest = [0; 32];
        digest[..8].copy_from_slice(&version.to_le_bytes());
        PartitionValuePrefix {
            partition: p,
            epoch: view.epoch,
            version,
            previous: prior.map_or([0; 32], |prefix| prefix.digest),
            digest,
        }
    }

    fn command_data(command: RaftMetadataCommand) -> Vec<u8> {
        encode_envelope(&RaftMetadataCommandEnvelope {
            command_id: command_id_for(&command),
            command,
        })
    }

    fn invalid_prefixes(expected: PartitionValuePrefix) -> [PartitionValuePrefix; 4] {
        [
            PartitionValuePrefix {
                epoch: ClusterEpoch::new(0),
                digest: [2; 32],
                ..expected
            },
            PartitionValuePrefix {
                partition: PartitionId::new(271),
                digest: [3; 32],
                ..expected
            },
            PartitionValuePrefix {
                version: expected.version + 1,
                digest: [4; 32],
                ..expected
            },
            PartitionValuePrefix {
                previous: [1; 32],
                digest: [5; 32],
                ..expected
            },
        ]
    }

    async fn ordinary(
        runtime: &RaftMetadataRuntime,
    ) -> RaftReadIndexProof<'_, InMemoryRaftLogStore> {
        let (request, outbound) = runtime.begin_read_index().unwrap();
        assert!(outbound.is_empty());
        request.complete().await.unwrap()
    }

    async fn propose(watch: &mut Watch<'_>) -> (PartitionValuePrefix, u64) {
        let runtime = watch.runtime;
        let value = prefix(runtime, watch.partition);
        let prior = snapshot(runtime)
            .value_prefixes
            .get(&value.partition)
            .copied();
        let (_, fence) = ordinary(runtime)
            .await
            .with_value_write_fence(|_, _| ())
            .unwrap();
        fence
            .propose_watched(watch, value, prior, |_| true)
            .unwrap();
        let view = snapshot(runtime);
        assert_eq!(view.value_prefixes.get(&value.partition), Some(&value));
        (value, view.applied_index)
    }

    fn task(runtime: &RaftMetadataRuntime, p: PartitionId) -> PrimaryTransferTask {
        let (source, backups) = placement(runtime, p, 1);
        PrimaryTransferTask {
            partition: p,
            source,
            target: backups[0].clone(),
            recovery: false,
        }
    }

    fn start(runtime: &RaftMetadataRuntime, tasks: Vec<PrimaryTransferTask>) -> ClusterEpoch {
        let id = next_epoch(snapshot(runtime).epoch);
        runtime
            .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
                id,
                scope: [1; 32],
                sync_backups: 1,
                tasks,
            })
            .unwrap();
        assert_eq!(snapshot(runtime).epoch, id);
        id
    }

    fn cancel(runtime: &RaftMetadataRuntime, id: ClusterEpoch) {
        let at_epoch = snapshot(runtime).epoch;
        runtime
            .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel { id, at_epoch })
            .unwrap();
        assert_eq!(snapshot(runtime).epoch, next_epoch(at_epoch));
    }

    #[cfg(feature = "od7-read-trace")]
    #[tokio::test]
    async fn plan027_first_revocation_survives_aba_clear_and_drop() {
        let runtime = single(&["a", "b", "c"]).await;
        let roles = placement(&runtime, P, 1);
        let mut watched = watch(&runtime, P, 1);
        let observation = watched.observation();
        let (_, effect_index) = propose(&mut watched).await;
        let wave = start(&runtime, vec![task(&runtime, P)]);
        cancel(&runtime, wave);
        assert_eq!(placement(&runtime, P, 1), roles);
        assert!(watched.candidate().is_none());
        assert!(!watched.intact());
        runtime
            .raft
            .lock()
            .unwrap()
            .clear_put_watches("test_cleanup", None);
        drop(watched);
        let record = observation.snapshot();
        let revocation = record.revocation.unwrap();
        assert_eq!(revocation.reason, "own_task_started");
        assert_eq!(revocation.phase, "applied");
        assert_eq!(
            serde_json::to_value(revocation.cut).unwrap()["index"],
            effect_index + 1
        );
        assert_eq!(record.phase, "revoked");
        let transition = record.last_epoch_transition.unwrap();
        assert_eq!(transition.command, "start");
        assert!(transition.affects_partition);
    }

    #[cfg(feature = "od7-read-trace")]
    #[tokio::test]
    async fn plan027_backup_generation_revokes_watch() {
        let runtime = single(&["a", "b", "c"]).await;
        let roles = placement(&runtime, P, 1);
        let watched = watch(&runtime, P, 1);
        let observation = watched.observation();
        let backup = &roles.1[0];
        join(
            &runtime,
            backup.node.as_str(),
            backup.generation.value() + 1,
        )
        .await;
        assert!(!watched.intact());
        let revocation = observation.snapshot().revocation.unwrap();
        assert_eq!(revocation.reason, "backup_generation_changed");
        assert_eq!(revocation.phase, "watching");
    }

    #[cfg(feature = "od7-read-trace")]
    #[tokio::test]
    async fn plan027_proposal_boundary_distinguishes_refusal_and_runtime_failure() {
        for entered in [false, true] {
            let runtime = single(&["a", "b", "c"]).await;
            let mut watched = watch(&runtime, P, 1);
            let observation = watched.observation();
            let prefix = prefix(&runtime, P);
            let (_, fence) = ordinary(&runtime)
                .await
                .with_value_write_fence(|_, _| ())
                .unwrap();
            runtime.raft.lock().unwrap().fail_next_proposal = entered;
            let reply = fence.propose_watched(&mut watched, prefix, None, |_| entered);
            assert!(reply.is_err());
            assert!(!snapshot(&runtime).value_prefixes.contains_key(&P));
            let proposal = observation.snapshot().proposal.unwrap();
            assert_eq!(proposal.prefix, prefix);
            assert_eq!(proposal.entered, entered);
            assert_eq!(
                proposal.result,
                if entered {
                    "possibly_submitted"
                } else {
                    "before_proposal"
                }
            );
        }
    }

    fn repair(
        runtime: &RaftMetadataRuntime,
        p: PartitionId,
        backups: usize,
        replaced: PartitionReplicaIdentity,
        target: PartitionReplicaIdentity,
        wave: Option<ClusterEpoch>,
    ) {
        let view = snapshot(runtime);
        let (owner, before) = view
            .value_assignment(p)
            .unwrap_or_else(|| placement(runtime, p, backups));
        runtime
            .propose_value_repair(PartitionReplicaRepair {
                partition: p,
                old_epoch: view.epoch,
                new_epoch: next_epoch(view.epoch),
                owner,
                replaced,
                target,
                required: view.value_prefixes.get(&p).copied(),
                snapshot_digest: [2; 32],
                prior_backups: (!view.value_promotions.contains_key(&p)).then_some(before),
                wave,
            })
            .unwrap();
        assert_eq!(snapshot(runtime).epoch, next_epoch(view.epoch));
    }

    fn promote(
        runtime: &RaftMetadataRuntime,
        p: PartitionId,
        backups: usize,
        target: PartitionReplicaIdentity,
        rotate: bool,
        wave: Option<ClusterEpoch>,
    ) {
        let view = snapshot(runtime);
        let (owner, mut backups) = placement(runtime, p, backups);
        *backups
            .iter_mut()
            .find(|replica| **replica == target)
            .unwrap() = owner.clone();
        if rotate {
            backups.reverse();
        }
        runtime
            .propose_value_promotion(PartitionPromotion {
                partition: p,
                old_epoch: view.epoch,
                new_epoch: next_epoch(view.epoch),
                old_owner: owner,
                new_owner: target,
                backups,
                required: view.value_prefixes.get(&p).copied(),
                wave,
            })
            .unwrap();
        assert_eq!(snapshot(runtime).epoch, next_epoch(view.epoch));
    }

    #[tokio::test]
    async fn plan020_noop_commands_preserve_continuity() {
        let runtime = single(&["a", "b", "c"]).await;
        let mut watched = watch(&runtime, P, 1);
        let expected = prefix(&runtime, P);
        let epoch = expected.epoch;
        for invalid in invalid_prefixes(expected) {
            runtime.propose_value_prefix(invalid).unwrap();
            assert!(watched.intact());
            assert!(watched.candidate().is_none());
            assert!(!snapshot(&runtime)
                .value_prefixes
                .contains_key(&invalid.partition));
        }
        let q = prefix(&runtime, Q);
        runtime.propose_value_prefix(q).unwrap();
        let duplicate = command_data(RaftMetadataCommand::CommitValuePrefix(q));
        for data in [Vec::new(), duplicate] {
            runtime
                .raft
                .lock()
                .unwrap()
                .raw_node
                .propose(Vec::new(), data)
                .unwrap();
            runtime.drain_ready().unwrap();
        }
        runtime
            .join_client(ClusterCandidate::client("reader"))
            .await
            .unwrap();
        runtime
            .leave(&"reader".into(), ClusterGeneration::new(0))
            .await
            .unwrap();
        for cmd in [
            RaftMetadataCommand::MemberUpsert {
                node_id: "a".into(),
                generation: ClusterGeneration::new(0),
                epoch,
            },
            RaftMetadataCommand::NodeLeft {
                node_id: "absent".into(),
                role: ClusterRole::Member,
                epoch,
            },
            RaftMetadataCommand::CommitTopology {
                epoch,
                members: vec!["a".into(), "b".into(), "c".into()],
            },
        ] {
            runtime.commit_command(command_id_for(&cmd), cmd).unwrap();
        }
        runtime
            .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
                id: next_epoch(epoch),
                scope: [1; 32],
                sync_backups: 1,
                tasks: vec![task(&runtime, P)],
            })
            .unwrap();
        assert_eq!(snapshot(&runtime).epoch, epoch);
        assert!(watched.intact());
        let (value, effect_index) = propose(&mut watched).await;
        assert_eq!(value, expected);
        start(&runtime, vec![task(&runtime, Q)]);
        assert_eq!(watched.candidate().unwrap().effect_index(), effect_index);
        let successor = prefix(&runtime, P);
        runtime.propose_value_prefix(successor).unwrap();
        assert!(!watched.intact());
        drop(watched);

        let mut before_binding = watch(&runtime, P, 1);
        runtime.propose_value_prefix(prefix(&runtime, P)).unwrap();
        assert!(!before_binding.intact());
        assert!(before_binding.candidate().is_none());
    }

    fn assert_applied_noop(
        watched: &mut Watch<'_>,
        before: &RaftPartitionSnapshot,
        effect_index: u64,
    ) {
        let after = snapshot(watched.runtime);
        assert_eq!(after.applied_index, before.applied_index + 1);
        assert_eq!(after.epoch, before.epoch);
        assert_eq!(after.value_prefixes, before.value_prefixes);
        assert_eq!(after.primary_rebalance, before.primary_rebalance);
        assert!(watched.intact());
        let candidate = watched.candidate().unwrap();
        assert_eq!(candidate.effect_index(), effect_index);
        assert_eq!(candidate.index(), after.applied_index);
    }

    #[tokio::test]
    async fn plan020_rejected_entries_keep_applied_put() {
        let runtime = single(&["a", "b"]).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        let mut watched = watch(&runtime, P, 1);
        let (value, effect_index) = propose(&mut watched).await;
        let wave = start(&runtime, vec![task(&runtime, Q)]);
        assert_eq!(watched.candidate().unwrap().effect_index(), effect_index);

        for invalid in invalid_prefixes(prefix(&runtime, P)) {
            let before = snapshot(&runtime);
            runtime.propose_value_prefix(invalid).unwrap();
            assert_applied_noop(&mut watched, &before, effect_index);
        }
        let before = snapshot(&runtime);
        runtime
            .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                id: wave,
                at_epoch: next_epoch(before.epoch),
            })
            .unwrap();
        assert_applied_noop(&mut watched, &before, effect_index);

        // A replayed ID must suppress even a payload that could otherwise advance P.
        let duplicate = encode_envelope(&RaftMetadataCommandEnvelope {
            command_id: command_id_for(&RaftMetadataCommand::CommitValuePrefix(value)),
            command: RaftMetadataCommand::CommitValuePrefix(prefix(&runtime, P)),
        });
        for data in [duplicate, Vec::new()] {
            let before = snapshot(&runtime);
            runtime
                .raft
                .lock()
                .unwrap()
                .raw_node
                .propose(Vec::new(), data)
                .unwrap();
            runtime.drain_ready().unwrap();
            assert_applied_noop(&mut watched, &before, effect_index);
        }
        drop(watched);

        {
            let mut state = runtime.raft.lock().unwrap();
            state.value_prefixes.get_mut(&P).unwrap().version = u64::MAX - 1;
            state.cached_partition_snapshot = None;
        }
        let mut watched = watch(&runtime, P, 1);
        let (value, effect_index) = propose(&mut watched).await;
        assert_eq!(value.version, u64::MAX);
        cancel(&runtime, wave);
        let before = snapshot(&runtime);
        runtime
            .propose_value_prefix(PartitionValuePrefix {
                partition: P,
                epoch: before.epoch,
                version: 0,
                previous: value.digest,
                digest: [6; 32],
            })
            .unwrap();
        assert_applied_noop(&mut watched, &before, effect_index);
    }

    #[tokio::test]
    async fn plan020_promotion_of_other_partition_preserves_watch() {
        let runtime = single(&["a", "b"]).await;
        let mut watched = watch(&runtime, P, 1);
        let (_, effect_index) = propose(&mut watched).await;
        let target = task(&runtime, Q).target;

        promote(&runtime, Q, 1, target.clone(), false, None);

        let after = snapshot(&runtime);
        assert_eq!(after.value_promotions[&Q].new_owner, target);
        assert!(watched.intact());
        let candidate = watched.candidate().unwrap();
        assert_eq!(candidate.effect_index(), effect_index);
        assert_eq!(candidate.transitions(), 1);
        assert_eq!(candidate.last_transition_index(), after.applied_index);
    }

    #[tokio::test]
    async fn plan020_wave_promotion_of_other_partition_preserves_watch() {
        let runtime = single(&["a", "b"]).await;
        let mut watched = watch(&runtime, P, 1);
        let (_, effect_index) = propose(&mut watched).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        let task = task(&runtime, Q);
        let target = task.target.clone();
        let wave = start(&runtime, vec![task]);

        promote(&runtime, Q, 1, target.clone(), false, Some(wave));

        let after = snapshot(&runtime);
        assert_eq!(after.value_promotions[&Q].new_owner, target);
        assert!(watched.intact());
        let candidate = watched.candidate().unwrap();
        assert_eq!(candidate.effect_index(), effect_index);
        assert_eq!(candidate.transitions(), 2);
        assert_eq!(candidate.last_transition_index(), after.applied_index);
    }

    #[tokio::test]
    async fn plan020_empty_configuration_entries_preserve_watch() {
        let runtime = single(&["a", "b"]).await;
        let watched = watch(&runtime, P, 1);
        for kind in [EntryType::EntryConfChange, EntryType::EntryConfChangeV2] {
            let (index, applied) = {
                let mut state = runtime.raft.lock().unwrap();
                let index = state.applied_index + 1;
                let mut entry = Entry {
                    index,
                    term: state.raw_node.raft.term,
                    ..Entry::default()
                };
                entry.set_entry_type(kind);
                let log = &mut state.raw_node.raft.raft_log;
                log.append(std::slice::from_ref(&entry));
                log.commit_to(index);
                state.apply_committed_entries(vec![entry]).unwrap();
                (index, state.applied_index)
            };
            assert_eq!(applied, index);
            assert!(watched.intact(), "{kind:?}");
        }
    }

    fn plan027_apply_conf(runtime: &RaftMetadataRuntime, change: ConfChangeV2) -> u64 {
        runtime
            .raft
            .lock()
            .unwrap()
            .raw_node
            .propose_conf_change(vec![], change)
            .unwrap();
        runtime.drain_ready().unwrap();
        snapshot(runtime).applied_index
    }

    fn plan027_set_learner(runtime: &RaftMetadataRuntime, kind: ConfChangeType) -> u64 {
        let mut change = ConfChangeSingle {
            node_id: 2,
            ..ConfChangeSingle::default()
        };
        change.set_change_type(kind);
        plan027_apply_conf(
            runtime,
            ConfChangeV2 {
                changes: vec![change],
                ..ConfChangeV2::default()
            },
        )
    }

    #[tokio::test]
    async fn plan027_configuration_round_trip_never_reuses_proof() {
        let runtime = single(&["a", "b", "c"]).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        let mut watched = watch(&runtime, P, 1);
        let (prefix, effect) = propose(&mut watched).await;
        start(&runtime, vec![task(&runtime, Q)]);
        let mut old = watched.candidate().unwrap();
        let proof = confirmation(&watched, &mut old).await;
        let context = proof.context;
        let mut unissued = watched.candidate().unwrap();
        let before = runtime
            .raft
            .lock()
            .unwrap()
            .raw_node
            .raft
            .prs()
            .conf()
            .to_conf_state();
        let add = plan027_set_learner(&runtime, ConfChangeType::AddLearnerNode);
        let remove = plan027_set_learner(&runtime, ConfChangeType::RemoveNode);
        let after = runtime
            .raft
            .lock()
            .unwrap()
            .raw_node
            .raft
            .prs()
            .conf()
            .to_conf_state();
        assert_eq!(before, after);
        assert_eq!((add, remove), (old.index() + 1, old.index() + 2));
        assert_eq!(snapshot(&runtime).value_prefixes[&P], prefix);
        assert!(
            watched.intact(),
            "a verified configuration round trip revoked the watch"
        );
        assert!(matches!(
            watched.begin_confirmation(&mut unissued, false),
            Err(RaftReadIndexError::Unavailable)
        ));
        assert_ne!(
            watched.confirm(old, proof, |_, _| panic!("old proof reached the callback")),
            RaftPutCheck::Confirmed
        );

        // Here the configuration alone separates the latest proof from the cut.
        let mut latest = watched.candidate().unwrap();
        let proof = confirmation(&watched, &mut latest).await;
        plan027_set_learner(&runtime, ConfChangeType::AddLearnerNode);
        assert_eq!(
            watched.confirm(latest, proof, |_, _| panic!(
                "old proof reached the callback"
            )),
            RaftPutCheck::Retry
        );
        let remove = plan027_set_learner(&runtime, ConfChangeType::RemoveNode);

        let mut fresh = watched.candidate().unwrap();
        assert_eq!(fresh.transitions(), 1);
        assert_eq!(fresh.effect_index(), effect);
        assert_eq!(fresh.index(), remove);
        let proof = confirmation(&watched, &mut fresh).await;
        assert_ne!(proof.context, context);
        assert_eq!(proof.authority.configuration_index, remove);
        assert_eq!(
            watched.confirm(fresh, proof, |view, index| {
                assert_eq!(view.applied_index, view.commit_index);
                assert_eq!(index.get(), remove);
                true
            }),
            RaftPutCheck::Confirmed
        );
    }

    /// A drained node and the leader may both ask to remove the same voter.
    #[tokio::test]
    async fn plan027_repeated_voter_removal_keeps_the_watch() {
        let runtime = single(&["a", "b", "c"]).await;
        let mut watched = watch(&runtime, P, 1);
        let (_, effect) = propose(&mut watched).await;
        plan027_set_learner(&runtime, ConfChangeType::AddLearnerNode);
        plan027_set_learner(&runtime, ConfChangeType::RemoveNode);
        let mut old = watched.candidate().unwrap();
        let proof = confirmation(&watched, &mut old).await;

        let repeated = plan027_set_learner(&runtime, ConfChangeType::RemoveNode);
        assert!(watched.intact(), "an unchanged voter set revoked the watch");
        assert_eq!(
            watched.confirm(old, proof, |_, _| panic!("old proof reached the callback")),
            RaftPutCheck::Retry
        );
        let mut fresh = watched.candidate().unwrap();
        assert_eq!((fresh.index(), fresh.effect_index()), (repeated, effect));
        let proof = confirmation(&watched, &mut fresh).await;
        assert_eq!(proof.authority.configuration_index, repeated);
        assert_eq!(
            watched.confirm(fresh, proof, |_, _| true),
            RaftPutCheck::Confirmed
        );
    }

    #[tokio::test]
    async fn plan027_empty_v2_leave_is_not_a_stable_cut_until_applied() {
        use raft::Storage;

        let runtime = single(&["a", "b"]).await;
        let mut watched = watch(&runtime, P, 1);
        let (_, effect) = propose(&mut watched).await;
        let mut add = ConfChangeSingle {
            node_id: 2,
            ..ConfChangeSingle::default()
        };
        add.set_change_type(ConfChangeType::AddNode);
        let mut change = ConfChangeV2 {
            changes: vec![add],
            ..ConfChangeV2::default()
        };
        change.set_transition(ConfChangeTransition::Implicit);
        let joint_index = plan027_apply_conf(&runtime, change);
        let term = snapshot(&runtime).term;
        // Acknowledge only through the generated leave. A later blank entry,
        // if generated while the tracker is still joint, cannot commit here.
        let mut ack = RaftMessage {
            from: 2,
            to: 1,
            term,
            index: joint_index + 1,
            ..RaftMessage::default()
        };
        ack.set_msg_type(MessageType::MsgAppendResponse);
        runtime
            .step(RaftWireMessage::encode(&ack).unwrap())
            .unwrap();
        let state = runtime.raft.lock().unwrap();
        let store = &state.raw_node.raft.raft_log.store;
        let conf = state.raw_node.raft.prs().conf().to_conf_state();
        let entries = store.retained_entries().unwrap();
        let joint = entries
            .iter()
            .find(|entry| entry.index == joint_index)
            .unwrap();
        let leave = entries
            .iter()
            .find(|entry| entry.index == joint_index + 1)
            .unwrap();
        assert_eq!(joint.index, effect + 1);
        assert!(!joint.data.is_empty());
        assert_eq!(leave.index, joint.index + 1);
        assert_eq!(leave.get_entry_type(), EntryType::EntryConfChangeV2);
        assert!(leave.data.is_empty());
        assert_eq!(state.applied_index, leave.index);
        assert_eq!(store.initial_state().unwrap().conf_state, conf);
        assert_eq!(
            conf.voters_outgoing,
            vec![1],
            "the existing runtime skips the empty exit"
        );
        assert!(conf.auto_leave);
        eprintln!(
            "effect={effect} joint={} empty_leave={} applied={} durable={conf:?}",
            joint.index, leave.index, state.applied_index
        );
        drop(state);
        assert!(
            watched.candidate().is_none(),
            "a skipped leave cannot authorize a confirmation"
        );
    }

    #[tokio::test]
    async fn plan027_same_ready_configuration_and_prefix_are_ordered() {
        for prefix_first in [true, false] {
            let runtime = single(&["a", "b"]).await;
            let mut watched = watch(&runtime, P, 1);
            let value = prefix(&runtime, P);
            let effect = {
                let mut state = runtime.raft.lock().unwrap();
                watched.slot_mut(&mut state.put_watches).unwrap().phase = Phase::Proposed(value);
                let index = state.applied_index + 1;
                let term = state.raw_node.raft.term;
                let effect = index + u64::from(!prefix_first);
                let prefix = Entry {
                    index: effect,
                    term,
                    data: command_data(RaftMetadataCommand::CommitValuePrefix(value)),
                    ..Entry::default()
                };
                let mut change = ConfChange {
                    node_id: 2,
                    ..ConfChange::default()
                };
                change.set_change_type(ConfChangeType::AddLearnerNode);
                let mut configuration = Entry {
                    index: index + u64::from(prefix_first),
                    term,
                    data: change.write_to_bytes().unwrap(),
                    ..Entry::default()
                };
                configuration.set_entry_type(EntryType::EntryConfChange);
                let entries = if prefix_first {
                    vec![prefix, configuration]
                } else {
                    vec![configuration, prefix]
                };
                let log = &mut state.raw_node.raft.raft_log;
                log.append(&entries);
                log.commit_to(index + 1);
                state.apply_committed_entries(entries).unwrap();
                assert_eq!(
                    state.raw_node.raft.prs().conf().to_conf_state().learners,
                    vec![2]
                );
                effect
            };
            assert_eq!(snapshot(&runtime).value_prefixes[&P], value);
            let candidate = watched
                .candidate()
                .expect("the same Ready must preserve the exact proposal");
            assert_eq!(candidate.effect_index(), effect);
            assert_eq!(candidate.epoch(), value.epoch);
            assert_eq!(candidate.transitions(), 0);
        }
    }

    #[cfg(feature = "test-failpoints")]
    #[tokio::test]
    async fn plan027_configuration_save_failure_revokes_all_watches() {
        let _scenario = fail::FailScenario::setup();
        let runtime = single(&["a", "b", "c"]).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        let mut applied = watch(&runtime, P, 1);
        let watching = watch(&runtime, R, 1);
        let (_, effect) = propose(&mut applied).await;
        start(&runtime, vec![task(&runtime, Q)]);
        let mut candidate = applied.candidate().unwrap();
        let proof = confirmation(&applied, &mut candidate).await;
        let mut add = ConfChange {
            node_id: 2,
            ..ConfChange::default()
        };
        add.set_change_type(ConfChangeType::AddLearnerNode);
        runtime
            .raft
            .lock()
            .unwrap()
            .raw_node
            .propose_conf_change(vec![], add)
            .unwrap();
        fail::cfg("raft_before_save_conf_state", "return").unwrap();
        let failure = runtime.drain_ready().unwrap_err();
        fail::remove("raft_before_save_conf_state");
        assert!(failure.to_string().contains("before raft conf state save"));
        assert!(runtime.snapshot().commit_index > effect);
        assert!(runtime.partition_snapshot().is_none());
        assert!(!applied.intact());
        assert!(!watching.intact());
        assert_eq!(
            applied.confirm(candidate, proof, |_, _| panic!(
                "fenced proof reached callback"
            )),
            RaftPutCheck::Rejected
        );
        eprintln!(
            "effect={effect} committed={} failure={failure}",
            runtime.snapshot().commit_index
        );
    }

    #[tokio::test]
    async fn plan020_membership_preserves_or_breaks_placement() {
        for backups in 1..=2 {
            let runtime = single(&["a", "b", "c", "d"]).await;
            let ordered = placement(&runtime, P, backups);
            let spare = snapshot(&runtime)
                .members
                .iter()
                .map(identity)
                .find(|id| *id != ordered.0 && !ordered.1.contains(id))
                .unwrap();
            let mut watched = watch(&runtime, P, backups);
            propose(&mut watched).await;
            let leave = RaftMetadataCommand::NodeLeft {
                node_id: spare.node.clone(),
                role: ClusterRole::Client,
                epoch: next_epoch(snapshot(&runtime).epoch),
            };
            runtime
                .commit_command(command_id_for(&leave), leave)
                .unwrap();
            assert_eq!(placement(&runtime, P, backups), ordered);
            assert!(watched.candidate().is_some());
            join(&runtime, spare.node.as_str(), 2).await;
            assert_eq!(placement(&runtime, P, backups), ordered);
            assert_eq!(watched.candidate().unwrap().transitions(), 2);
            join(&runtime, spare.node.as_str(), 3).await;
            assert!(watched.intact());
            join(&runtime, ordered.0.node.as_str(), 2).await;
            assert!(!watched.intact());
            drop(watched);

            let (owner, before) = placement(&runtime, P, backups);
            let spare = PartitionReplicaIdentity {
                generation: ClusterGeneration::new(3),
                ..spare
            };
            repair(&runtime, P, backups, before[0].clone(), spare.clone(), None);
            let mut expected = before;
            expected[0] = spare.clone();
            assert_eq!(
                snapshot(&runtime).value_assignment(P),
                Some((owner.clone(), expected.clone()))
            );
            let pinned = watch(&runtime, P, backups);
            runtime.leave(&spare.node, spare.generation).await.unwrap();
            assert_eq!(
                snapshot(&runtime).value_assignment(P),
                Some((owner.clone(), expected))
            );
            assert!(!pinned.intact());
            drop(pinned);
            assert!(runtime.watch_put(P, &owner, backups).unwrap().1.is_none());
            join(&runtime, spare.node.as_str(), 4).await;
            let renewed = PartitionReplicaIdentity {
                generation: ClusterGeneration::new(4),
                ..spare.clone()
            };
            repair(&runtime, P, backups, spare.clone(), renewed.clone(), None);
            promote(&runtime, P, backups, renewed, false, None);
            let (owner, reserves) = placement(&runtime, P, backups);
            let pinned = watch(&runtime, P, backups);
            join(
                &runtime,
                reserves[0].node.as_str(),
                reserves[0].generation.value() + 1,
            )
            .await;
            assert!(!pinned.intact());
            drop(pinned);
            assert!(runtime.watch_put(P, &owner, backups).unwrap().1.is_none());
        }
    }

    #[tokio::test]
    async fn plan020_assignment_aba_never_restores_continuity() {
        let runtime = single(&["a", "b", "c", "d"]).await;
        let (owner, backups) = placement(&runtime, P, 2);
        let mut watched = watch(&runtime, P, 2);
        let (value, _) = propose(&mut watched).await;
        promote(&runtime, P, 2, backups[0].clone(), true, None);
        promote(&runtime, P, 2, owner.clone(), true, None);
        assert_eq!(placement(&runtime, P, 2), (owner.clone(), backups.clone()));
        assert_eq!(snapshot(&runtime).value_prefixes[&P], value);
        assert!(watched.candidate().is_none());
        assert!(!watched.intact());
        drop(watched);

        let spare = snapshot(&runtime)
            .members
            .iter()
            .map(identity)
            .find(|id| *id != owner && !backups.contains(id))
            .unwrap();
        let mut watched = watch(&runtime, P, 2);
        let (value, _) = propose(&mut watched).await;
        repair(&runtime, P, 2, backups[1].clone(), spare.clone(), None);
        repair(&runtime, P, 2, spare, backups[1].clone(), None);
        assert_eq!(placement(&runtime, P, 2), (owner, backups));
        assert_eq!(snapshot(&runtime).value_prefixes[&P], value);
        assert!(watched.candidate().is_none());
        assert!(!watched.intact());

        let runtime = single(&["a", "c", "d"]).await;
        let mut watched = watch(&runtime, P, 2);
        let (value, _) = propose(&mut watched).await;
        let initial = placement(&runtime, P, 2);
        join(&runtime, "b", 1).await;
        let (owner, backups) = placement(&runtime, P, 2);
        assert_eq!(owner, initial.0);
        assert_eq!(backups[0].node.as_str(), "b");
        assert_eq!(backups[1], initial.1[0]);
        runtime
            .leave(&ClusterNodeId::from("b"), ClusterGeneration::new(1))
            .await
            .unwrap();
        assert_eq!(placement(&runtime, P, 2), initial);
        assert_eq!(snapshot(&runtime).value_prefixes[&P], value);
        assert!(watched.candidate().is_none());
        assert!(!watched.intact());
    }

    #[tokio::test]
    async fn plan020_active_suffix_and_cancel() {
        let runtime = single(&["a", "b", "c"]).await;
        let mut watched = watch(&runtime, P, 1);
        let (value, _) = propose(&mut watched).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        runtime.propose_value_prefix(prefix(&runtime, R)).unwrap();
        let mut recovery = task(&runtime, R);
        recovery.recovery = true;
        let last = watch(&runtime, R, 1);
        let owner = placement(&runtime, P, 1).0;
        let wave = start(
            &runtime,
            vec![task(&runtime, Q), task(&runtime, P), recovery],
        );
        assert_eq!(snapshot(&runtime).primary_rebalance.unwrap().completed, 0);
        cancel(&runtime, wave);
        assert_eq!(snapshot(&runtime).value_prefixes[&P], value);
        assert_eq!(placement(&runtime, P, 1).0, owner);
        assert!(
            !watched.intact(),
            "accepted Start of a non-head task followed by Cancel"
        );
        assert!(watched.candidate().is_none());
        assert!(!last.intact());
        drop(watched);
        drop(last);

        let wave = start(&runtime, vec![task(&runtime, Q), task(&runtime, P)]);
        assert!(runtime.watch_put(P, &owner, 1).unwrap().1.is_none());
        cancel(&runtime, wave);

        let head = task(&runtime, P);
        let wave = start(&runtime, vec![head.clone(), task(&runtime, Q)]);
        assert!(runtime.watch_put(P, &owner, 1).unwrap().1.is_none());
        promote(&runtime, P, 1, head.target.clone(), false, Some(wave));
        assert_eq!(
            snapshot(&runtime)
                .primary_rebalance
                .unwrap()
                .head()
                .unwrap()
                .partition,
            Q
        );
        let finished = runtime.watch_put(P, &head.target, 1).unwrap().1.unwrap();
        cancel(&runtime, wave);
        assert!(finished.intact());
        drop(finished);

        let mut head = task(&runtime, P);
        head.recovery = true;
        let wave = start(&runtime, vec![head.clone()]);
        runtime
            .leave(&head.source.node, head.source.generation)
            .await
            .unwrap();
        let current = snapshot(&runtime);
        runtime
            .propose_value_promotion(PartitionPromotion {
                partition: P,
                old_epoch: current.epoch,
                new_epoch: next_epoch(current.epoch),
                old_owner: head.source.clone(),
                new_owner: head.target.clone(),
                backups: vec![head.source],
                required: current.value_prefixes.get(&P).copied(),
                wave: Some(wave),
            })
            .unwrap();
        assert_eq!(snapshot(&runtime).epoch, next_epoch(current.epoch));
        assert!(runtime.watch_put(P, &head.target, 1).unwrap().1.is_none());
    }

    #[tokio::test]
    async fn plan020_unexplained_epoch_changes_clear_watches() {
        let runtime = single(&["a", "b"]).await;
        let epoch = snapshot(&runtime).epoch;
        let command = RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Cancel {
            id: epoch,
            at_epoch: epoch,
        });
        for rollback in [false, true] {
            let watched = watch(&runtime, P, 1);
            let mut state = runtime.raft.lock().unwrap();
            let old = state.read_authority().unwrap();
            let before = state.before_put_entry(&command);
            let epoch = if rollback {
                let earlier = InMemoryCluster::new(state.cluster.name());
                for node in ["a", "b"] {
                    earlier
                        .join_member(
                            ClusterCandidate::member(node).generation(ClusterGeneration::new(1)),
                        )
                        .unwrap();
                }
                state.cluster.replace_membership_from(earlier).unwrap();
                ClusterEpoch::new(old.epoch.value() - 2)
            } else {
                let intermediate = next_epoch(old.epoch);
                let epoch = next_epoch(intermediate);
                assert!(state.cluster.apply_partition_epoch(old.epoch, intermediate));
                assert!(state.cluster.apply_partition_epoch(intermediate, epoch));
                epoch
            };
            assert!(state.read_authority() == Some(Authority { epoch, ..old }));
            let index = state.applied_index + 1;
            state.observe_put_entry(
                before,
                &command,
                false,
                index,
                #[cfg(feature = "od7-read-trace")]
                old.term,
            );
            assert!(state.put_watches.slots.is_empty(), "rollback={rollback}");
            state.cached_partition_snapshot = None;
            drop(state);
            drop(watched);
        }
    }

    #[tokio::test]
    async fn plan020_same_term_leader_change_clears_watches() {
        let runtime = single(&["a", "b"]).await;
        runtime.propose_add_voter(2).unwrap();
        let _watched = watch(&runtime, P, 1);
        let mut state = runtime.raft.lock().unwrap();
        let old = state.read_authority().unwrap();
        assert_eq!(old.leader, 1);
        state.raw_node.raft.become_follower(old.term, 2);
        assert!(state.read_authority() == Some(Authority { leader: 2, ..old }));
        state.check_put_authority();
        assert!(state.put_watches.slots.is_empty());
    }

    #[tokio::test]
    async fn plan020_configuration_index_change_clears_watches() {
        let runtime = single(&["a", "b"]).await;
        let _watched = watch(&runtime, P, 1);
        let mut state = runtime.raft.lock().unwrap();
        let old = state.read_authority().unwrap();
        let configuration_index = old.configuration_index + 1;
        state.reads.configuration_index = configuration_index;
        assert!(
            state.read_authority()
                == Some(Authority {
                    configuration_index,
                    ..old
                })
        );
        state.check_put_authority();
        assert!(state.put_watches.slots.is_empty());
    }

    #[tokio::test]
    async fn plan020_authority_and_snapshot_fences() {
        let runtime = single(&["a", "b"]).await;
        let watched = watch(&runtime, P, 1);
        runtime.snapshot_size_observation().unwrap();
        assert!(watched.intact());
        runtime.compact_applied_log_to_snapshot().unwrap();
        runtime.report_snapshot_delivery(2, false).unwrap();
        runtime.report_snapshot_delivery_deferred(2, true);
        assert!(watched.intact());
        let export = runtime.export_snapshot();
        assert!(watched.intact());
        runtime.restore_export(export).unwrap();
        assert!(!watched.intact());
        let watched = watch(&runtime, P, 1);
        runtime
            .raft
            .lock()
            .unwrap()
            .install_metadata_snapshot(&Snapshot::default())
            .unwrap();
        assert!(!watched.intact());

        let watched = watch(&runtime, P, 1);
        {
            let mut state = runtime.raft.lock().unwrap();
            let term = state.raw_node.raft.term;
            state.raw_node.raft.become_follower(term, 0);
            state.check_put_authority();
            state.raw_node.raft.become_follower(term, 1);
            state.check_put_authority();
        }
        assert!(!watched.intact());
        let watched = watch(&runtime, P, 1);
        runtime.campaign().unwrap();
        assert!(!watched.intact());

        let watched = watch(&runtime, P, 1);
        {
            let mut state = runtime.raft.lock().unwrap();
            state.raw_node.raft.read_only.option = raft::ReadOnlyOption::LeaseBased;
            state.check_put_authority();
            state.raw_node.raft.read_only.option = raft::ReadOnlyOption::Safe;
        }
        assert!(!watched.intact());

        let mut add = ConfChange {
            node_id: 2,
            ..ConfChange::default()
        };
        add.set_change_type(ConfChangeType::AddLearnerNode);
        let mut remove = ConfChangeSingle {
            node_id: 2,
            ..ConfChangeSingle::default()
        };
        remove.set_change_type(ConfChangeType::RemoveNode);
        let mut change = ConfChangeV2 {
            changes: vec![remove],
            ..ConfChangeV2::default()
        };
        change.set_transition(ConfChangeTransition::Explicit);
        let leave = ConfChangeV2 {
            context: vec![1],
            ..ConfChangeV2::default()
        };
        for (kind, data, joint) in [
            (
                EntryType::EntryConfChange,
                add.write_to_bytes().unwrap(),
                false,
            ),
            (
                EntryType::EntryConfChangeV2,
                change.write_to_bytes().unwrap(),
                true,
            ),
            (
                EntryType::EntryConfChangeV2,
                leave.write_to_bytes().unwrap(),
                false,
            ),
        ] {
            let watched = watch(&runtime, P, 1);
            assert!(watched.intact());
            let is_joint = {
                let mut state = runtime.raft.lock().unwrap();
                let index = state.applied_index + 1;
                let term = state.raw_node.raft.term;
                let mut entry = Entry {
                    index,
                    term,
                    data,
                    ..Entry::default()
                };
                entry.set_entry_type(kind);
                let log = &mut state.raw_node.raft.raft_log;
                log.append(std::slice::from_ref(&entry));
                log.commit_to(index);
                state.apply_committed_entries(vec![entry]).unwrap();
                let conf = state.raw_node.raft.prs().conf().to_conf_state();
                !conf.voters_outgoing.is_empty()
            };
            assert_eq!(is_joint, joint);
            assert!(watched.intact(), "{kind:?}, resulting joint state {joint}");
        }
        assert_eq!(runtime.voter_ids().unwrap(), vec![1]);

        let runtime = single(&["a", "b"]).await;
        let watched = watch(&runtime, P, 1);
        let before = runtime.snapshot();
        receive_empty_snapshot(&runtime, before.term + 1, before.commit_index + 1);
        assert_eq!(runtime.voter_ids().unwrap(), vec![1, 2]);
        assert!(!watched.intact());

        let runtime = single(&["a", "b"]).await;
        let watched = watch(&runtime, P, 1);
        runtime
            .raft
            .lock()
            .unwrap()
            .raw_node
            .propose(Vec::new(), vec![0xff])
            .unwrap();
        assert!(runtime.drain_ready().is_err());
        assert!(!watched.intact());
        assert!(runtime
            .watch_put(P, &identity(&runtime.members()[0]), 1)
            .is_none());
    }

    #[tokio::test]
    async fn plan020_incoming_snapshot_same_term_revokes_watch() {
        let runtime = single(&["a", "b"]).await;
        follow_peer(&runtime);
        let _watched = watch(&runtime, P, 1);
        let old = runtime.raft.lock().unwrap().read_authority().unwrap();
        assert_eq!(old.leader, 2);
        let index = runtime.snapshot().last_log_index + 1;
        receive_empty_snapshot(&runtime, old.term, index);
        assert_eq!(runtime.snapshot().commit_index, index);
        assert_eq!(runtime.voter_ids().unwrap(), vec![1, 2]);
        let state = runtime.raft.lock().unwrap();
        let current = state.read_authority().unwrap();
        assert_eq!((current.term, current.leader), (old.term, old.leader));
        assert!(state.put_watches.slots.is_empty());
    }

    #[tokio::test]
    async fn plan020_concurrent_put_watches() {
        let runtime = single(&["a", "b", "c"]).await;
        let (p_owner, _) = placement(&runtime, P, 1);
        let mut p = watch(&runtime, P, 1);
        let (p_value, p_index) = propose(&mut p).await;
        assert_eq!(p_value.epoch.value(), 3);
        assert!(runtime.watch_put(P, &p_owner, 1).unwrap().1.is_none());
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        let (q_owner, q_backups) = placement(&runtime, Q, 1);
        let spare = snapshot(&runtime)
            .members
            .iter()
            .map(identity)
            .find(|id| *id != q_owner && !q_backups.contains(id))
            .unwrap();
        let q = PrimaryTransferTask {
            partition: Q,
            source: q_owner,
            target: spare.clone(),
            recovery: false,
        };
        let wave = start(&runtime, vec![q]);
        let mut r = watch(&runtime, R, 1);
        let (r_value, r_index) = propose(&mut r).await;
        assert_eq!(r_value.epoch.value(), 4);
        repair(&runtime, Q, 1, q_backups[0].clone(), spare, Some(wave));
        let view = snapshot(&runtime);
        for (watch, transitions, effect_index) in [(&mut p, 2, p_index), (&mut r, 1, r_index)] {
            let candidate = watch.candidate().unwrap();
            assert_eq!(candidate.epoch().value(), 5);
            assert_eq!(candidate.transitions(), transitions);
            assert_eq!(candidate.effect_index(), effect_index);
            assert_eq!(candidate.last_transition_index(), view.applied_index);
        }

        let mut cancelled = Box::pin(async move {
            let _watch = p;
            std::future::pending::<()>().await;
        });
        poll_fn(|cx| {
            assert!(std::future::Future::poll(cancelled.as_mut(), cx).is_pending());
            Poll::Ready(())
        })
        .await;
        drop(cancelled);
        assert!(r.intact());
        assert_eq!(runtime.raft.lock().unwrap().put_watches.slots.len(), 1);

        let old = watch(&runtime, P, 1);
        runtime.restore_export(runtime.export_snapshot()).unwrap();
        assert!(!old.intact());
        let new = watch(&runtime, P, 1);
        drop(old);
        assert!(new.intact(), "late Drop removed the replacement token");
        drop(new);
        drop(r);
        assert!(runtime.raft.lock().unwrap().put_watches.slots.is_empty());
    }

    #[tokio::test]
    async fn plan020_first_effect_from_previous_term() {
        let runtime = single(&["a", "b", "c"]).await;
        {
            let mut state = runtime.raft.lock().unwrap();
            let term = state.raw_node.raft.term;
            state.raw_node.raft.become_follower(term, 0);
        }
        runtime.campaign().unwrap();
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        let mut watched = watch(&runtime, P, 1);
        let p = prefix(&runtime, P);
        let f = next_epoch(p.epoch);
        let control = RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Start {
            id: f,
            scope: [1; 32],
            sync_backups: 1,
            tasks: vec![task(&runtime, Q)],
        });
        let p_index = {
            // Replay a previously appended entry under the current authority.
            let mut state = runtime.raft.lock().unwrap();
            watched.slot_mut(&mut state.put_watches).unwrap().phase = Phase::Proposed(p);
            let index = state.applied_index + 1;
            let term = state.raw_node.raft.term;
            for (index, term, command) in [
                (index, term - 1, RaftMetadataCommand::CommitValuePrefix(p)),
                (index + 1, term, control),
            ] {
                state.raw_node.raft.raft_log.committed = index;
                state
                    .apply_committed_entries(vec![Entry {
                        index,
                        term,
                        data: command_data(command),
                        ..Entry::default()
                    }])
                    .unwrap();
            }
            index
        };
        let candidate = watched.candidate().unwrap();
        assert_eq!(candidate.epoch(), f);
        assert_eq!(candidate.effect_index(), p_index);
        assert_eq!(candidate.last_transition_index(), p_index + 1);
    }

    #[tokio::test]
    async fn plan027_epoch_refusal_before_submit_preserves_watch() {
        let runtime = single(&["a", "b", "c"]).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        let mut watched = watch(&runtime, P, 1);
        let value = prefix(&runtime, P);
        let (_, fence) = ordinary(&runtime)
            .await
            .with_value_write_fence(|_, _| ())
            .unwrap();
        start(&runtime, vec![task(&runtime, Q)]);
        assert!(watched.intact());
        assert!(matches!(
            fence.propose_watched(&mut watched, value, None, |_| panic!("stale fence")),
            Err(RaftReadIndexError::Unavailable)
        ));
        assert!(watched.intact(), "epoch refusal happened before submission");
    }

    #[tokio::test]
    async fn plan027_configuration_refusal_before_submit_preserves_watch() {
        let runtime = single(&["a", "b"]).await;
        let mut watched = watch(&runtime, P, 1);
        let value = prefix(&runtime, P);
        let (_, fence) = ordinary(&runtime)
            .await
            .with_value_write_fence(|_, _| ())
            .unwrap();
        plan027_set_learner(&runtime, ConfChangeType::AddLearnerNode);
        assert!(watched.intact());
        assert!(matches!(
            fence.propose_watched(&mut watched, value, None, |_| panic!("stale fence")),
            Err(RaftReadIndexError::Unavailable)
        ));
        assert!(
            watched.intact(),
            "configuration refusal happened before submission"
        );
    }

    async fn watched_initial_proof<'a>(
        runtime: &'a RaftMetadataRuntime,
        watched: &Watch<'a>,
    ) -> RaftReadIndexProof<'a, crate::InMemoryRaftLogStore> {
        let epoch = snapshot(runtime).epoch;
        runtime
            .begin_watched_initial_put_read_index(
                epoch,
                watched,
                #[cfg(feature = "od7-read-trace")]
                false,
            )
            .unwrap()
            .0
            .complete()
            .await
            .unwrap()
    }

    async fn observed_effect(watched: &mut Watch<'_>) -> PartitionValuePrefix {
        let value = prefix(watched.runtime, watched.partition);
        let Ok(((), fence)) = watched_initial_proof(watched.runtime, watched)
            .await
            .with_initial_put_fence(|_, _| ())
        else {
            panic!("initial fence refused");
        };
        assert!(matches!(
            fence.propose_direct_put(watched, value, None, |_| true),
            RaftPutProposal::Submitted
        ));
        assert_eq!(
            snapshot(watched.runtime).value_prefixes[&value.partition],
            value
        );
        value
    }

    async fn fresh_install<'a>(
        watched: &Watch<'a>,
    ) -> (
        PartitionValuePrefix,
        RaftValueWriteFence<'a, InMemoryRaftLogStore>,
    ) {
        let value = prefix(watched.runtime, watched.partition);
        let Ok((((), true), fence)) = watched_initial_proof(watched.runtime, watched)
            .await
            .with_initial_put_install(Some(watched), |_, _| (), |_| Some(value))
        else {
            panic!("the prepare callback did not register a fresh installation");
        };
        (value, fence)
    }

    #[tokio::test]
    async fn plan027_fresh_install_reuses_continuous_placement() {
        for backups in [1, 2] {
            let runtime = continuation_fixture().await;
            let watch = watch(&runtime, P, backups);
            let value = prefix(&runtime, P);
            let proof = watched_initial_proof(&runtime, &watch).await;
            PLACEMENT_CALLS.with(|calls| calls.set(0));
            let Ok((((), true), _)) =
                proof.with_initial_put_install(Some(&watch), |_, _| (), |_| Some(value))
            else {
                panic!("the prepare callback did not register a fresh installation");
            };
            assert_eq!(PLACEMENT_CALLS.with(Cell::get), 0, "{backups} backups");
        }
    }

    #[tokio::test]
    async fn plan027_fresh_possibly_submitted_can_expire_and_reinstall() {
        let runtime = continuation_fixture().await;
        let mut watched = watch(&runtime, P, 1);
        let (old, fence) = fresh_install(&watched).await;
        let configuration = fence.configuration_index();
        // The leader admits the request to RawNode, which drops it during transfer.
        runtime.raft.lock().unwrap().raw_node.raft.lead_transferee = Some(2);
        assert!(matches!(
            fence.propose_direct_put(&mut watched, old, None, |_| true),
            RaftPutProposal::PossiblySubmitted(_)
        ));
        runtime.raft.lock().unwrap().raw_node.raft.lead_transferee = None;
        assert!(watched.intact());
        assert!(watched.continuation(old, None, configuration).is_none());
        start(&runtime, vec![task(&runtime, Q)]);
        let expired = watched.expired_proposal().unwrap();
        same_term_gap(&runtime);
        runtime.campaign().unwrap();
        assert_eq!(watched.expired_proposal(), Some(expired));
        let mut permit = watched.continuation(old, None, configuration).unwrap();
        assert!(permit.authority_generation() > 0);
        let proof = continuation_proof(&watched, &mut permit).await;
        let next = prefix(&runtime, P);
        assert_ne!(old, next);
        let fence = watched
            .continue_write(permit, proof, next, |_, _| true)
            .unwrap();
        assert!(matches!(
            fence.propose_direct_put(&mut watched, next, None, |_| true),
            RaftPutProposal::Submitted
        ));
        assert_eq!(snapshot(&runtime).value_prefixes[&P], next);
        runtime.propose_value_prefix(old).unwrap();
        assert_eq!(snapshot(&runtime).value_prefixes[&P], next);
    }

    #[tokio::test(start_paused = true)]
    async fn plan027_fresh_replacement_checks_deadline_at_raft_submission() {
        use tokio::time::Instant;

        for offset in [-1, 0, 1] {
            let runtime = continuation_fixture().await;
            let mut watched = watch(&runtime, P, 1);
            let (old, fence) = fresh_install(&watched).await;
            start(&runtime, vec![task(&runtime, Q)]);
            let mut permit = watched
                .continuation(old, None, fence.configuration_index())
                .unwrap();
            let proof = continuation_proof(&watched, &mut permit).await;
            let next = prefix(&runtime, P);
            let fence = watched
                .continue_write(permit, proof, next, |_, _| true)
                .unwrap();
            let now = Instant::now();
            let tick = Duration::from_nanos(1);
            let deadline = match offset {
                -1 => now + tick,
                0 => now,
                _ => now - tick,
            };
            let result =
                fence.propose_direct_put_before(&mut watched, next, None, deadline, |_| true);
            assert_eq!(matches!(result, RaftPutProposal::Submitted), offset < 0);
            assert_eq!(
                snapshot(&runtime).value_prefixes.get(&P).copied(),
                (offset < 0).then_some(next)
            );
            assert_eq!(watched.submission_attempted, offset < 0);
        }
    }

    fn same_term_gap(runtime: &RaftMetadataRuntime) {
        let mut state = runtime.raft.lock().unwrap();
        let term = state.raw_node.raft.term;
        state.raw_node.raft.become_follower(term, 0);
        state.check_put_authority();
        state.raw_node.raft.become_follower(term, 1);
        state.check_put_authority();
    }

    #[tokio::test]
    async fn plan027_installed_stale_generation_cannot_issue_or_use_read_index() {
        let runtime = continuation_fixture().await;
        let mut watched = watch(&runtime, P, 1);
        let (installed, fence) = fresh_install(&watched).await;
        let original_configuration = fence.configuration_index();
        start(&runtime, vec![task(&runtime, Q)]);
        let mut permit = watched
            .continuation(installed, None, original_configuration)
            .unwrap();
        let proof = continuation_proof(&watched, &mut permit).await;
        // Isolate generation invalidation from supersession by another attempt.
        let mut unissued = RaftPutContinuation {
            attempt: permit.attempt.clone(),
            begin_attempted: false,
            context: None,
            ..permit
        };
        same_term_gap(&runtime);
        assert!(watched.intact());
        assert!(watched.begin_continuation(&mut unissued, false).is_err());
        let next = prefix(&runtime, P);
        assert_continuation_blocked(
            &mut watched,
            permit,
            proof,
            next,
            "stale installed generation",
        );
        assert!(watched
            .continuation(installed, None, original_configuration)
            .is_some());
    }

    #[tokio::test]
    async fn plan027_installed_original_fence_cannot_propose_after_same_term_gap() {
        let runtime = single(&["a", "b"]).await;
        let mut watched = watch(&runtime, P, 1);
        let (installed, fence) = fresh_install(&watched).await;
        assert!(watched
            .continuation(installed, None, fence.configuration_index())
            .is_none());
        same_term_gap(&runtime);
        assert!(matches!(
            fence.propose_direct_put(&mut watched, installed, None, |_| panic!(
                "reused the original proof and ACKs"
            )),
            RaftPutProposal::BeforeProposal(_)
        ));
        assert!(watched.intact());
        assert!(!snapshot(&runtime).value_prefixes.contains_key(&P));
    }

    #[tokio::test]
    async fn plan027_installed_snapshot_restore_cannot_recover_the_watch() {
        let runtime = single(&["a", "b"]).await;
        let mut watched = watch(&runtime, P, 1);
        let (installed, fence) = fresh_install(&watched).await;
        let view = snapshot(&runtime);
        receive_empty_snapshot(&runtime, view.term + 1, view.applied_index + 1);
        assert!(!watched.intact());
        assert!(watched
            .continuation(installed, None, fence.configuration_index())
            .is_none());
    }

    #[tokio::test]
    async fn plan027_initial_install_preserves_the_generation_that_authorized_it() {
        let runtime = single(&["a", "b"]).await;
        let (owner, _) = snapshot_placement(&snapshot(&runtime), P, 1).unwrap();
        let (_, watched, _) = runtime.watch_direct_put_route(P, &owner, 1).unwrap();
        let mut watched = watched.unwrap();
        same_term_gap(&runtime);
        runtime.campaign().unwrap();
        let deadline = tokio::time::Instant::now() + Duration::from_secs(2);
        let (read, _) = runtime
            .begin_observed_initial_put(
                &watched,
                deadline,
                false,
                &|_| true,
                #[cfg(feature = "od7-read-trace")]
                false,
            )
            .unwrap();
        let proof = read.complete_initial_put().await.ok().unwrap();
        let installed = prefix(&runtime, P);
        let Ok((((), true), fence)) =
            proof.with_initial_put_install(Some(&watched), |_, _| (), |_| Some(installed))
        else {
            panic!("the first installation did not retain its observation")
        };
        assert!(fence.authority_generation() > 0);
        assert!(watched
            .continuation(installed, None, fence.configuration_index())
            .is_none());
    }

    #[tokio::test]
    async fn plan027_initial_restore_refuses_delivered_proof_and_original_watch() {
        let runtime = single(&["a", "b"]).await;
        let view = snapshot(&runtime);
        let (owner, _) = snapshot_placement(&view, P, 1).unwrap();
        let (_, watched, _) = runtime.watch_direct_put_route(P, &owner, 1).unwrap();
        let watched = watched.unwrap();
        let deadline = tokio::time::Instant::now() + Duration::from_secs(2);
        let (read, _) = runtime
            .begin_observed_initial_put(
                &watched,
                deadline,
                false,
                &|_| true,
                #[cfg(feature = "od7-read-trace")]
                false,
            )
            .unwrap();
        let proof = read.complete_initial_put().await.ok().unwrap();
        assert!(!proof.initial_readiness_retired());
        runtime.restore_export(runtime.export_snapshot()).unwrap();
        assert!(proof.initial_readiness_retired());
        let Err((_, permit)) = proof.with_initial_put_install(
            Some(&watched),
            |_, _| panic!("initial proof outlived runtime history"),
            |_| None,
        ) else {
            panic!("restore authorized the original proof")
        };
        assert!(permit.is_none());
        assert!(matches!(
            runtime.begin_observed_initial_put(
                &watched,
                deadline,
                false,
                &|_| true,
                #[cfg(feature = "od7-read-trace")]
                false,
            ),
            Err(RaftReadIndexError::Unavailable)
        ));
        assert!(!snapshot(&runtime).value_prefixes.contains_key(&P));
    }

    #[tokio::test(start_paused = true)]
    async fn plan027_initial_fence_and_callback_boundary() {
        for offset in 0..=2 {
            let runtime = single(&["a", "b"]).await;
            let (owner, _) = snapshot_placement(&snapshot(&runtime), P, 1).unwrap();
            let (_, watched, _) = runtime.watch_direct_put_route(P, &owner, 1).unwrap();
            let watched = watched.unwrap();
            let deadline = tokio::time::Instant::now() + Duration::from_millis(10);
            let issue = || {
                runtime.begin_observed_initial_put(
                    &watched,
                    deadline,
                    false,
                    &|_| true,
                    #[cfg(feature = "od7-read-trace")]
                    false,
                )
            };
            let (read, _) = issue().unwrap();
            assert!(matches!(issue(), Err(RaftReadIndexError::Unavailable)));
            let proof = read.complete_initial_put().await.ok().unwrap();
            tokio::time::advance(Duration::from_nanos(9_999_999 + offset)).await;
            let called = Cell::new(false);
            let result =
                proof.with_initial_put_install(Some(&watched), |_, _| called.set(true), |_| None);
            assert_eq!(result.is_ok(), offset == 0);
            assert_eq!(called.get(), offset == 0);
            assert!(matches!(issue(), Err(RaftReadIndexError::Unavailable)));
        }
    }

    #[cfg(feature = "od7-read-trace")]
    #[tokio::test]
    async fn plan027_initial_ready_error_revokes_before_callback() {
        let runtime = single(&["a", "b"]).await;
        let (owner, _) = snapshot_placement(&snapshot(&runtime), P, 1).unwrap();
        let (_, watched, _) = runtime.watch_direct_put_route(P, &owner, 1).unwrap();
        let watched = watched.unwrap();
        let deadline = tokio::time::Instant::now() + Duration::from_secs(2);
        let (request, _) = runtime
            .begin_observed_initial_put(&watched, deadline, false, &|_| true, false)
            .unwrap();
        let proof = request.complete_initial_put().await.ok().unwrap();
        let store = runtime
            .raft
            .lock()
            .unwrap()
            .raw_node
            .raft
            .raft_log
            .store
            .clone();
        store.fail_next_mark_applied();
        assert!(runtime.propose_value_prefix(prefix(&runtime, Q)).is_err());
        assert!(runtime.partition_snapshot().is_none());
        assert!(proof.initial_readiness_retired());
        let Err((_, None)) = proof.with_initial_put_install(
            Some(&watched),
            |_, _| panic!("a fenced Ready authorized installation"),
            |_| None,
        ) else {
            panic!("a fenced Ready authorized a replacement")
        };
    }

    #[tokio::test]
    async fn plan027_installed_synchronous_effect_is_observed_during_proposal() {
        let runtime = single(&["a", "b"]).await;
        let mut watched = watch(&runtime, P, 1);
        let (installed, fence) = fresh_install(&watched).await;
        assert!(matches!(
            fence.propose_direct_put(&mut watched, installed, None, |_| true),
            RaftPutProposal::Submitted
        ));
        assert_eq!(
            runtime.with_put_reply_cut(P, Some(&watched), |cut| cut.prefix),
            Some(Some(installed))
        );
    }

    #[tokio::test]
    async fn plan027_exact_reply_respects_metadata_replacement_and_ready_fence() {
        let runtime = continuation_fixture().await;
        let mut watched = watch(&runtime, P, 1);
        let (prefix, fence) = fresh_install(&watched).await;
        let configuration = fence.configuration_index();
        assert!(matches!(
            fence.propose_direct_put(&mut watched, prefix, None, |_| true),
            RaftPutProposal::Submitted
        ));
        assert_eq!(
            watched.with_reply_cut(prefix, configuration, true, |_| ()),
            Some(())
        );
        runtime.restore_export(runtime.export_snapshot()).unwrap();
        assert!(!watched.intact());
        assert_eq!(
            watched.with_reply_cut(prefix, configuration, false, |_| ()),
            Some(())
        );
        assert_eq!(
            watched.with_reply_cut(prefix, configuration, true, |_| ()),
            None
        );
        assert_eq!(
            watched.with_reply_cut(prefix, configuration + 1, false, |_| ()),
            None
        );

        runtime.raft.lock().unwrap().fence_partition_view();
        assert_eq!(
            watched.with_reply_cut(prefix, configuration, false, |_| ()),
            None
        );
    }

    #[tokio::test]
    async fn plan027_election_gap_observes_partition_aba() {
        let runtime = single(&["a", "b", "c"]).await;
        let mut watched = watch(&runtime, P, 1);
        let effect = observed_effect(&mut watched).await;
        let own_task = task(&runtime, P);
        let start = next_epoch(effect.epoch);
        {
            let mut state = runtime.raft.lock().unwrap();
            let term = state.raw_node.raft.term;
            state.raw_node.raft.become_follower(term, 0);
            state.check_put_authority();
        }
        assert!(
            watched.intact(),
            "the observed effect must enter the election gap"
        );
        let revoked_in_gap = {
            let mut state = runtime.raft.lock().unwrap();
            let term = state.raw_node.raft.term;
            let index = state.applied_index + 1;
            state.raw_node.raft.raft_log.committed = index + 1;
            state
                .apply_committed_entries(vec![
                    Entry {
                        index,
                        term,
                        data: command_data(RaftMetadataCommand::PrimaryRebalance(
                            PrimaryRebalanceCommand::Start {
                                id: start,
                                scope: [1; 32],
                                sync_backups: 1,
                                tasks: vec![own_task],
                            },
                        )),
                        ..Entry::default()
                    },
                    Entry {
                        index: index + 1,
                        term,
                        data: command_data(RaftMetadataCommand::PrimaryRebalance(
                            PrimaryRebalanceCommand::Cancel {
                                id: start,
                                at_epoch: start,
                            },
                        )),
                        ..Entry::default()
                    },
                ])
                .unwrap();
            assert_eq!(state.raw_node.raft.leader_id, 0);
            let revoked = matches!(
                state.put_watches.slots.get(&P).map(|slot| &slot.phase),
                Some(Phase::Revoked)
            );
            state.raw_node.raft.become_follower(term, 1);
            state.check_put_authority();
            revoked
        };
        assert!(
            revoked_in_gap,
            "the own transfer must revoke during the gap"
        );
        let view = snapshot(&runtime);
        assert!(!active_task(view.primary_rebalance.as_ref(), P));
        assert_eq!(view.epoch, next_epoch(start));
        assert_eq!(view.value_prefixes[&P], effect);
        assert!(!watched.intact());
    }

    #[tokio::test]
    async fn plan027_old_confirmation_proof_after_same_term_leader_gap() {
        let runtime = single(&["a", "b", "c"]).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        let mut watched = watch(&runtime, P, 1);
        observed_effect(&mut watched).await;
        start(&runtime, vec![task(&runtime, Q)]);
        let mut candidate = watched.candidate().unwrap();
        let proof = confirmation(&watched, &mut candidate).await;
        {
            let mut state = runtime.raft.lock().unwrap();
            let term = state.raw_node.raft.term;
            state.raw_node.raft.become_follower(term, 0);
            state.check_put_authority();
            state.raw_node.raft.become_follower(term, 1);
            state.check_put_authority();
        }
        assert!(watched.intact());
        assert!(watched.check_candidate(&candidate).is_err());
        assert_eq!(
            watched.confirm(candidate, proof, |_, _| true),
            RaftPutCheck::Retry,
            "proof crossed an election gap",
        );
    }

    #[tokio::test]
    async fn plan027_confirmation_waits_during_local_leader_transfer() {
        let runtime = single(&["a", "b", "c"]).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        let mut watched = watch(&runtime, P, 1);
        observed_effect(&mut watched).await;
        start(&runtime, vec![task(&runtime, Q)]);
        {
            let mut state = runtime.raft.lock().unwrap();
            let term = state.raw_node.raft.term;
            state.raw_node.raft.become_follower(term, 0);
            state.check_put_authority();
        }
        runtime.campaign().unwrap();
        {
            let mut state = runtime.raft.lock().unwrap();
            assert!(state.raw_node.raft.commit_to_current_term());
            state.raw_node.raft.lead_transferee = Some(2);
        }
        assert!(watched.intact());
        assert!(watched.candidate().is_none(), "transfer in progress");
        runtime.raft.lock().unwrap().raw_node.raft.lead_transferee = None;
        let mut candidate = watched.candidate().expect("eligible after transfer abort");
        let proof = confirmation(&watched, &mut candidate).await;
        assert_eq!(
            watched.confirm(candidate, proof, |_, _| true),
            RaftPutCheck::Confirmed
        );
    }

    #[tokio::test]
    async fn plan027_election_gap_revokes_proposed_expired_and_unprepared_watches() {
        let runtime = single(&["a", "b", "c"]).await;
        let mut applied = watch(&runtime, P, 1);
        let proposed = watch(&runtime, Q, 1);
        let watching = watch(&runtime, R, 1);
        let expired_partition = PartitionId::new(R.value() + 1);
        let expired = watch(&runtime, expired_partition, 1);
        observed_effect(&mut applied).await;
        let proposal = prefix(&runtime, Q);
        let expired_prefix = prefix(&runtime, expired_partition);
        assert!(watched_initial_proof(&runtime, &watching)
            .await
            .with_initial_put_fence(|_, _| ())
            .is_ok());
        {
            let mut state = runtime.raft.lock().unwrap();
            let applied_index = state.applied_index;
            let slot = expired.slot_mut(&mut state.put_watches).unwrap();
            slot.surviving_proposal = true;
            slot.phase = Phase::ProposalExpired {
                prefix: expired_prefix,
                invalidated_at: applied_index,
                invalidated_epoch: next_epoch(expired_prefix.epoch),
            };
            let slot = proposed.slot_mut(&mut state.put_watches).unwrap();
            slot.surviving_proposal = true;
            slot.phase = Phase::Proposed(proposal);
            let term = state.raw_node.raft.term;
            state.raw_node.raft.become_follower(term, 0);
            state.check_put_authority();
        }
        assert!(applied.intact());
        assert!(!proposed.intact());
        assert!(!watching.intact());
        assert!(!expired.intact());
        let owner = placement(&runtime, Q, 1).0;
        assert!(runtime.watch_put(Q, &owner, 1).unwrap().1.is_none());
        assert!(applied.intact());
        assert!(applied.candidate().is_none());
        runtime.campaign().unwrap();
        assert!(applied.intact());
        assert!(
            applied.candidate().is_none(),
            "election alone must not issue a candidate"
        );
    }

    #[tokio::test]
    async fn plan027_rejects_different_leader_in_the_same_term_after_gap() {
        let runtime = single(&["a", "b", "c"]).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        let mut watched = watch(&runtime, P, 1);
        observed_effect(&mut watched).await;
        start(&runtime, vec![task(&runtime, Q)]);
        runtime.propose_add_voter(2).unwrap();
        assert!(watched.candidate().is_some());
        {
            let mut state = runtime.raft.lock().unwrap();
            let term = state.raw_node.raft.term;
            state.raw_node.raft.become_follower(term, 0);
            state.check_put_authority();
            state.raw_node.raft.become_follower(term, 2);
            state.check_put_authority();
        }
        assert!(!watched.intact());
        assert!(watched.candidate().is_none());
    }

    fn leave_joint() -> ConfChangeV2 {
        // An entry without data is skipped as the no-op of a new leader.
        ConfChangeV2 {
            context: b"leave".to_vec(),
            ..ConfChangeV2::default()
        }
    }

    #[tokio::test]
    async fn plan027_returning_leader_keeps_applied_watch_through_configuration() {
        for joint in [false, true] {
            for (term_step, leader) in [(0, 2), (1, 2), (1, 3), (0, 3)] {
                let runtime = single(&["a", "b", "c"]).await;
                runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
                let mut watched = watch(&runtime, P, 1);
                let effect = observed_effect(&mut watched).await;
                for voter in [2, 3] {
                    runtime.propose_add_voter(voter).unwrap();
                    let mut state = runtime.raft.lock().unwrap();
                    let last = state.raw_node.raft.raft_log.last_index();
                    let entries = state
                        .raw_node
                        .raft
                        .raft_log
                        .slice(
                            state.applied_index + 1,
                            last + 1,
                            None,
                            raft::GetEntriesContext::empty(false),
                        )
                        .unwrap();
                    state.raw_node.raft.raft_log.commit_to(last);
                    state.apply_committed_entries(entries).unwrap();
                }
                let change = |kind, joint: bool| {
                    let mut single = ConfChangeSingle {
                        node_id: 2,
                        ..ConfChangeSingle::default()
                    };
                    single.set_change_type(kind);
                    let mut change = ConfChangeV2 {
                        changes: vec![single],
                        ..ConfChangeV2::default()
                    };
                    if joint {
                        change.set_transition(ConfChangeTransition::Explicit);
                    }
                    change
                };
                let apply = |change: ConfChangeV2| {
                    let mut state = runtime.raft.lock().unwrap();
                    let mut entry = Entry {
                        index: state.applied_index + 1,
                        term: state.raw_node.raft.term,
                        data: change.write_to_bytes().unwrap(),
                        ..Entry::default()
                    };
                    entry.set_entry_type(EntryType::EntryConfChangeV2);
                    let log = &mut state.raw_node.raft.raft_log;
                    log.append(std::slice::from_ref(&entry));
                    log.commit_to(entry.index);
                    state.apply_committed_entries(vec![entry]).unwrap();
                };
                let follow = |step, leader| {
                    let mut state = runtime.raft.lock().unwrap();
                    let term = state.raw_node.raft.term + step;
                    state.raw_node.raft.become_follower(term, leader);
                    state.check_put_authority();
                };
                let first = watched.candidate().expect("leader before the changes");
                follow(1, 2);
                assert!(watched.intact());
                apply(change(ConfChangeType::RemoveNode, joint));
                if joint {
                    apply(leave_joint());
                }
                assert!(watched.intact(), "leader left with K1");
                // The Append from the next leader arrives before K2 is applied here.
                follow(term_step, leader);
                let same_term_rival = term_step == 0 && leader == 3;
                assert_eq!(watched.intact(), !same_term_rival);
                apply(change(ConfChangeType::AddNode, joint));
                if joint {
                    apply(leave_joint());
                }
                assert_eq!(
                    watched.intact(),
                    !same_term_rival,
                    "joint={joint} term_step={term_step} leader={leader}"
                );
                assert!(watched.check_candidate(&first).is_err());
                assert_eq!(
                    watched.candidate().is_some(),
                    !same_term_rival,
                    "K2 was committed in the current term"
                );
                assert_eq!(snapshot(&runtime).value_prefixes[&P], effect);
            }
        }
    }

    #[tokio::test]
    async fn plan027_returning_leader_keeps_applied_watch_through_one_batch() {
        for joint in [false, true] {
            let runtime = single(&["a", "b", "c"]).await;
            runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
            let mut watched = watch(&runtime, P, 1);
            let effect = observed_effect(&mut watched).await;
            runtime.propose_add_voter(2).unwrap();
            let first = watched.candidate().expect("leader before the changes");
            let unrelated = task(&runtime, Q);
            let change = |kind| {
                let mut single = ConfChangeSingle {
                    node_id: 2,
                    ..ConfChangeSingle::default()
                };
                single.set_change_type(kind);
                let mut change = ConfChangeV2 {
                    changes: vec![single],
                    ..ConfChangeV2::default()
                };
                if joint {
                    change.set_transition(ConfChangeTransition::Explicit);
                }
                change
            };
            let changes = |kind| {
                let mut changes = vec![change(kind)];
                if joint {
                    changes.push(leave_joint());
                }
                changes
            };
            let mut state = runtime.raft.lock().unwrap();
            let mut apply = |step, changes: Vec<ConfChangeV2>, commands: Vec<_>| {
                let term = state.raw_node.raft.term + step;
                state.raw_node.raft.become_follower(term, 2);
                state.check_put_authority();
                let configurations = changes.into_iter().map(|change| {
                    let mut entry = Entry {
                        data: change.write_to_bytes().unwrap(),
                        ..Entry::default()
                    };
                    entry.set_entry_type(EntryType::EntryConfChangeV2);
                    entry
                });
                let commands = commands.into_iter().map(|command| Entry {
                    data: command_data(command),
                    ..Entry::default()
                });
                let mut entries: Vec<_> = configurations.chain(commands).collect();
                let last = state.applied_index;
                for (index, entry) in entries.iter_mut().enumerate() {
                    entry.term = term;
                    entry.index = last + 1 + index as u64;
                }
                let log = &mut state.raw_node.raft.raft_log;
                log.append(&entries);
                log.commit_to(last + entries.len() as u64);
                state.apply_committed_entries(entries).unwrap();
            };
            apply(1, changes(ConfChangeType::RemoveNode), vec![]);
            apply(
                1,
                changes(ConfChangeType::AddNode),
                vec![RaftMetadataCommand::PrimaryRebalance(
                    PrimaryRebalanceCommand::Start {
                        id: next_epoch(effect.epoch),
                        scope: [1; 32],
                        sync_backups: 1,
                        tasks: vec![unrelated],
                    },
                )],
            );
            drop(state);
            assert!(watched.intact(), "joint={joint}");
            assert!(watched.check_candidate(&first).is_err());
            assert!(watched.candidate().is_some());
            let current = snapshot(&runtime);
            assert_eq!(current.epoch, next_epoch(effect.epoch));
            assert_eq!(current.value_prefixes[&P], effect);
        }
    }

    #[tokio::test]
    async fn plan027_joint_removal_preserves_only_a_continuous_voter() {
        for removed in [1, 2] {
            let runtime = single(&["a", "b", "c"]).await;
            runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
            let mut watched = watch(&runtime, P, 1);
            let effect = observed_effect(&mut watched).await;
            let own_task = task(&runtime, P);
            runtime.propose_add_voter(2).unwrap();
            let mut remove = ConfChangeSingle {
                node_id: removed,
                ..ConfChangeSingle::default()
            };
            remove.set_change_type(ConfChangeType::RemoveNode);
            let mut joint = ConfChangeV2 {
                changes: vec![remove],
                ..ConfChangeV2::default()
            };
            joint.set_transition(ConfChangeTransition::Explicit);
            for change in [joint, leave_joint()] {
                {
                    let mut state = runtime.raft.lock().unwrap();
                    let term = state.raw_node.raft.term;
                    if state.raw_node.raft.leader_id == 1 {
                        state.raw_node.raft.become_follower(term + 1, 2);
                        state.check_put_authority();
                    }
                    let mut entry = Entry {
                        index: state.applied_index + 1,
                        term: state.raw_node.raft.term,
                        data: change.write_to_bytes().unwrap(),
                        ..Entry::default()
                    };
                    entry.set_entry_type(EntryType::EntryConfChangeV2);
                    let log = &mut state.raw_node.raft.raft_log;
                    log.append(std::slice::from_ref(&entry));
                    log.commit_to(entry.index);
                    state.apply_committed_entries(vec![entry]).unwrap();
                    assert_eq!(state.raw_node.raft.leader_id, 2);
                }
                assert_eq!(watched.intact(), removed == 2);
                assert!(watched.candidate().is_none());
            }
            if removed == 2 {
                let at_epoch = next_epoch(effect.epoch);
                let mut state = runtime.raft.lock().unwrap();
                let term = state.raw_node.raft.term;
                let index = state.applied_index;
                let entries = [
                    Entry {
                        index: index + 1,
                        term,
                        data: command_data(RaftMetadataCommand::PrimaryRebalance(
                            PrimaryRebalanceCommand::Start {
                                id: at_epoch,
                                scope: [1; 32],
                                sync_backups: 1,
                                tasks: vec![own_task],
                            },
                        )),
                        ..Entry::default()
                    },
                    Entry {
                        index: index + 2,
                        term,
                        data: command_data(RaftMetadataCommand::PrimaryRebalance(
                            PrimaryRebalanceCommand::Cancel {
                                id: at_epoch,
                                at_epoch,
                            },
                        )),
                        ..Entry::default()
                    },
                ];
                let log = &mut state.raw_node.raft.raft_log;
                log.append(&entries);
                log.commit_to(index + 2);
                state.apply_committed_entries(entries.to_vec()).unwrap();
                drop(state);
                assert!(!watched.intact());
                assert_eq!(snapshot(&runtime).value_prefixes[&P], effect);
            }
        }
    }

    #[tokio::test]
    async fn plan027_initial_refresh_requires_the_explicit_route_epoch() {
        let runtime = single(&["a", "b", "c"]).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        let registered = snapshot(&runtime).epoch;
        let watched = watch(&runtime, P, 1);
        // The public watched-read entry point accepts a routed epoch
        // separately from the registration. The two need not agree.
        let proof = runtime
            .begin_watched_initial_put_read_index(
                ClusterEpoch::new(registered.value() - 1),
                &watched,
                #[cfg(feature = "od7-read-trace")]
                false,
            )
            .unwrap()
            .0
            .complete()
            .await
            .unwrap();
        assert_eq!(proof.epoch(), registered);
        start(&runtime, vec![task(&runtime, Q)]);
        assert!(watched.intact());
        assert!(matches!(
            proof.with_initial_put_fence(|_, _| panic!("stale fence installed")),
            Err((_, None))
        ));
    }

    #[tokio::test]
    async fn plan027_initial_refresh_rejects_a_watch_registered_on_a_learner() {
        let runtime = single(&["a", "b", "c"]).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        follow_peer(&runtime);
        let append_committed = |entry_type, data: Vec<u8>| {
            let before = snapshot(&runtime);
            let mut entry = Entry {
                term: before.term,
                index: before.applied_index + 1,
                data,
                ..Entry::default()
            };
            entry.set_entry_type(entry_type);
            let mut append = RaftMessage {
                from: 2,
                to: 1,
                term: before.term,
                log_term: before.term,
                index: before.applied_index,
                commit: entry.index,
                entries: vec![entry],
                ..RaftMessage::default()
            };
            append.set_msg_type(MessageType::MsgAppend);
            runtime
                .step(RaftWireMessage::encode(&append).unwrap())
                .unwrap();
            assert_eq!(snapshot(&runtime).applied_index, before.applied_index + 1);
        };
        let mut demote = ConfChange {
            node_id: 1,
            ..ConfChange::default()
        };
        demote.set_change_type(ConfChangeType::AddLearnerNode);
        append_committed(EntryType::EntryConfChange, demote.write_to_bytes().unwrap());
        assert_eq!(runtime.voter_ids().unwrap(), vec![2]);

        let watched = watch(&runtime, P, 1);
        let epoch = next_epoch(snapshot(&runtime).epoch);
        let (request, messages) = runtime
            .begin_watched_initial_put_read_index(
                snapshot(&runtime).epoch,
                &watched,
                #[cfg(feature = "od7-read-trace")]
                false,
            )
            .unwrap();
        assert_eq!(messages.len(), 1);
        append_committed(
            EntryType::EntryNormal,
            command_data(RaftMetadataCommand::PrimaryRebalance(
                PrimaryRebalanceCommand::Start {
                    id: epoch,
                    scope: [1; 32],
                    sync_backups: 1,
                    tasks: vec![task(&runtime, Q)],
                },
            )),
        );
        assert_eq!(snapshot(&runtime).epoch, epoch);
        assert!(watched.intact(), "registration was made after demotion");
        assert!(matches!(request.complete_initial_put().await, Err(None)));
    }

    #[tokio::test]
    async fn plan027_initial_refresh_refuses_stale_and_replaced_registration() {
        for replace in [false, true] {
            let runtime = single(&["a", "b"]).await;
            let watched = watch(&runtime, P, 1);
            let proof = watched_initial_proof(&runtime, &watched).await;
            plan027_set_learner(&runtime, ConfChangeType::AddLearnerNode);
            let permit = match proof.with_initial_put_fence(|_, _| panic!("stale fence installed"))
            {
                Err((_, Some(permit))) => permit,
                _ => panic!("missing configuration permit"),
            };
            if replace {
                drop(watched);
                let replacement = watch(&runtime, P, 1);
                assert!(matches!(
                    permit.begin(),
                    Err(RaftReadIndexError::Unavailable)
                ));
                assert!(replacement.intact());
            } else {
                plan027_set_learner(&runtime, ConfChangeType::RemoveNode);
                assert!(matches!(
                    permit.begin(),
                    Err(RaftReadIndexError::Unavailable)
                ));
                assert!(watched.intact());
            }
            assert!(!snapshot(&runtime).value_prefixes.contains_key(&P));
        }
    }

    #[tokio::test]
    async fn plan027_initial_refresh_refuses_unobserved_configuration() {
        let runtime = single(&["a", "b"]).await;
        let watched = watch(&runtime, P, 1);
        let proof = watched_initial_proof(&runtime, &watched).await;
        {
            let mut state = runtime.raft.lock().unwrap();
            state.reads.configuration_index = state.applied_index;
        }
        assert!(matches!(
            proof.with_initial_put_fence(|_, _| panic!("unobserved configuration installed")),
            Err((_, None))
        ));
        assert!(!snapshot(&runtime).value_prefixes.contains_key(&P));
    }

    #[tokio::test]
    async fn plan027_initial_refresh_spends_epoch_only_once() {
        let runtime = single(&["a", "b", "c"]).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        let watched = watch(&runtime, P, 1);
        let proof = watched_initial_proof(&runtime, &watched).await;
        let wave = start(&runtime, vec![task(&runtime, Q)]);
        let permit = match proof.with_initial_put_fence(|_, _| panic!("stale fence installed")) {
            Err((_, Some(permit))) => permit,
            _ => panic!("missing epoch permit"),
        };
        assert!(permit.changes_epoch());
        let renewed = permit.begin().unwrap().0.complete().await.unwrap();
        cancel(&runtime, wave);
        assert!(matches!(
            renewed.with_initial_put_fence(|_, _| panic!("stale fence installed")),
            Err((_, None))
        ));
        assert!(watched.intact());
        assert!(!snapshot(&runtime).value_prefixes.contains_key(&P));
    }

    #[tokio::test]
    async fn plan027_initial_refresh_stops_after_callback() {
        let runtime = single(&["a", "b"]).await;
        let watched = watch(&runtime, P, 1);
        let first = watched_initial_proof(&runtime, &watched).await;
        let same_registration = watched_initial_proof(&runtime, &watched).await;
        assert!(first.with_initial_put_fence(|_, _| ()).is_ok());
        plan027_set_learner(&runtime, ConfChangeType::AddLearnerNode);
        assert!(matches!(
            same_registration.with_initial_put_fence(|_, _| panic!("second callback")),
            Err((_, None))
        ));
        assert!(watched.intact());
    }

    #[tokio::test]
    async fn plan027_configuration_only_continues_before_submission() {
        let runtime = single(&["a", "b"]).await;
        let value = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 1);
        let (_, fence) = ordinary(&runtime)
            .await
            .with_value_write_fence(|_, _| ())
            .unwrap();
        let old_configuration = fence.configuration_index();
        assert!(watched
            .continuation(value, None, old_configuration)
            .is_none());
        let configuration = plan027_set_learner(&runtime, ConfChangeType::AddLearnerNode);
        let RaftPutProposal::BeforeProposal(reason) =
            fence.propose_observed_put(&mut watched, value, None, |_| panic!("stale fence"))
        else {
            panic!("configuration change must fail before submission")
        };
        assert_eq!(
            reason,
            RaftFenceRefusal {
                configuration_changed: true,
                ..Default::default()
            }
        );
        let mut permit = watched
            .continuation(value, None, old_configuration)
            .unwrap();
        assert_eq!(permit.configuration_index(), configuration);
        assert_eq!(permit.epoch(), value.epoch);
        let proof = continuation_proof(&watched, &mut permit).await;
        let fence = watched
            .continue_write(permit, proof, value, |cut, index| {
                assert_eq!(cut.epoch, value.epoch);
                assert_eq!(cut.applied_index, index.get());
                true
            })
            .unwrap();
        assert!(watched.continuation(value, None, configuration).is_none());
        assert!(matches!(
            fence.propose_observed_put(&mut watched, value, None, |_| true),
            RaftPutProposal::Submitted
        ));
        assert_eq!(snapshot(&runtime).value_prefixes[&P], value);
    }

    async fn continuation_proof<'a>(
        watched: &Watch<'a>,
        permit: &mut RaftPutContinuation,
    ) -> RaftReadIndexProof<'a, InMemoryRaftLogStore> {
        let (read, outbound) = watched.begin_continuation(permit, false).unwrap();
        assert!(outbound.is_empty());
        read.complete().await.unwrap()
    }

    async fn continuation_fixture() -> Box<RaftMetadataRuntime> {
        let runtime = single(&["a", "b", "c", "d"]).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        runtime
    }

    fn assert_continuation_blocked<'a>(
        watched: &mut Watch<'a>,
        permit: RaftPutContinuation,
        proof: RaftReadIndexProof<'a, InMemoryRaftLogStore>,
        next: PartitionValuePrefix,
        reason: &str,
    ) {
        let mut called = false;
        let outcome = watched.continue_write(permit, proof, next, |_, _| {
            called = true;
            true
        });
        assert!(!called && outcome.is_err(), "{reason}");
    }

    #[tokio::test]
    async fn plan027_continuation_rejects_applied_commit_gap() {
        let runtime = continuation_fixture().await;
        let value = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 1);
        start(&runtime, vec![task(&runtime, Q)]);
        let mut permit = watched.continuation(value, None, 0).unwrap();
        let proof = continuation_proof(&watched, &mut permit).await;
        let next = prefix(&runtime, P);
        {
            let mut state = runtime.raft.lock().unwrap();
            assert_eq!(state.applied_index, proof.index.get());
            state.raw_node.raft.raft_log.committed += 1;
        }
        assert!(watched.continuation(value, None, 0).is_none());
        assert_continuation_blocked(&mut watched, permit, proof, next, "apply is behind commit");
    }

    #[tokio::test]
    async fn plan027_continuation_rejects_full_prior_substitution() {
        let runtime = continuation_fixture().await;
        let prior = prefix(&runtime, P);
        runtime.propose_value_prefix(prior).unwrap();
        let value = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 1);
        start(&runtime, vec![task(&runtime, Q)]);
        let mut permit = watched.continuation(value, Some(prior), 0).unwrap();
        let proof = continuation_proof(&watched, &mut permit).await;
        let next = prefix(&runtime, P);
        {
            let mut state = runtime.raft.lock().unwrap();
            let substitute = PartitionValuePrefix {
                previous: [9; 32],
                ..prior
            };
            assert_eq!(
                (prior.version, prior.digest),
                (substitute.version, substitute.digest)
            );
            state.value_prefixes.insert(P, substitute);
            state.cached_partition_snapshot = None;
        }
        assert_continuation_blocked(
            &mut watched,
            permit,
            proof,
            next,
            "predecessor was replaced",
        );
    }

    #[tokio::test]
    async fn plan027_continuation_rejects_replaced_absent_prior() {
        let runtime = continuation_fixture().await;
        let value = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 1);
        start(&runtime, vec![task(&runtime, Q)]);
        let mut permit = watched.continuation(value, None, 0).unwrap();
        let proof = continuation_proof(&watched, &mut permit).await;
        let next = prefix(&runtime, P);
        {
            let mut state = runtime.raft.lock().unwrap();
            state.value_prefixes.insert(P, next);
            state.cached_partition_snapshot = None;
        }
        assert_continuation_blocked(&mut watched, permit, proof, next, "expected no predecessor");
    }

    #[tokio::test]
    async fn plan027_continuation_is_consumed_once() {
        let runtime = single(&["a", "b"]).await;
        let value = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 1);
        plan027_set_learner(&runtime, ConfChangeType::AddLearnerNode);
        let mut permit = watched.continuation(value, None, 0).unwrap();
        let proof = continuation_proof(&watched, &mut permit).await;
        // Model a replay inside Raft even though both public inputs are move-only.
        let duplicate_permit = RaftPutContinuation {
            attempt: permit.attempt.clone(),
            ..permit
        };
        let duplicate_proof = RaftReadIndexProof {
            runtime: proof.runtime,
            authority: proof.authority,
            index: proof.index,
            context: proof.context,
            put_attempt: proof.put_attempt.clone(),
            initial: None,
            #[cfg(feature = "od7-read-trace")]
            fence_trace: Default::default(),
        };
        watched
            .continue_write(permit, proof, value, |_, _| true)
            .unwrap();
        assert_continuation_blocked(
            &mut watched,
            duplicate_permit,
            duplicate_proof,
            value,
            "permission already consumed",
        );
    }

    #[tokio::test]
    async fn plan027_continuation_rejects_previous_attempt_proof() {
        let runtime = continuation_fixture().await;
        let value = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 1);
        start(&runtime, vec![task(&runtime, Q)]);
        let next = prefix(&runtime, P);
        for substitution in ["previous", "context", "attempt", "token", "untagged"] {
            let mut first = watched.continuation(value, None, 0).unwrap();
            let first_proof = continuation_proof(&watched, &mut first).await;
            let mut second = watched.continuation(value, None, 0).unwrap();
            let mut proof = continuation_proof(&watched, &mut second).await;
            match substitution {
                "previous" => proof = first_proof,
                "context" => proof.context[0] ^= 1,
                "attempt" => proof.put_attempt.as_mut().unwrap().number -= 1,
                "token" => proof.put_attempt.as_mut().unwrap().token = Arc::new(()),
                "untagged" => proof = ordinary(&runtime).await,
                _ => unreachable!(),
            }
            assert!(watched
                .continue_write(second, proof, next, |_, _| panic!("{substitution}"))
                .is_err());
        }
        let mut earlier = watched.continuation(value, None, 0).unwrap();
        let earlier_proof = continuation_proof(&watched, &mut earlier).await;
        let mut permit = watched.continuation(value, None, 0).unwrap();
        assert!(watched
            .continue_write(earlier, earlier_proof, next, |_, _| panic!(
                "superseded permit"
            ))
            .is_err());
        let proof = continuation_proof(&watched, &mut permit).await;
        assert!(watched.begin_continuation(&mut permit, false).is_err());
        watched
            .continue_write(permit, proof, next, |_, _| true)
            .unwrap();
        assert!(watched.continuation(value, None, 0).is_none());
    }

    #[tokio::test]
    async fn plan027_rearm_rejects_another_runtime_token_or_partition() {
        let runtime = continuation_fixture().await;
        let another = continuation_fixture().await;
        let old = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 1);
        let mut other_partition = watch(&runtime, R, 1);
        let mut other_runtime = watch(&another, P, 1);
        start(&runtime, vec![task(&runtime, Q)]);
        let next = prefix(&runtime, P);
        let mut permit = watched.continuation(old, None, 0).unwrap();
        let real_proof = continuation_proof(&watched, &mut permit).await;
        assert!(other_partition
            .continue_write(permit, real_proof, next, |_, _| panic!("wrong partition"))
            .is_err());
        let mut permit = watched.continuation(old, None, 0).unwrap();
        let mut foreign = continuation_proof(&watched, &mut permit).await;
        foreign.runtime = &another;
        assert!(watched
            .continue_write(permit, foreign, next, |_, _| panic!("wrong runtime"))
            .is_err());
        let mut permit = watched.continuation(old, None, 0).unwrap();
        let proof = continuation_proof(&watched, &mut permit).await;
        assert!(other_runtime
            .continue_write(permit, proof, next, |_, _| panic!("wrong token"))
            .is_err());
    }

    #[tokio::test]
    async fn plan027_rearm_rejects_own_transfer_and_assignment_aba() {
        let runtime = continuation_fixture().await;
        let (owner, backups) = placement(&runtime, P, 2);
        let value = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 2);
        let q = start(&runtime, vec![task(&runtime, Q)]);
        let mut permit = watched.continuation(value, None, 0).unwrap();
        let proof = continuation_proof(&watched, &mut permit).await;
        cancel(&runtime, q);
        promote(&runtime, P, 2, backups[0].clone(), true, None);
        promote(&runtime, P, 2, owner.clone(), true, None);
        assert_eq!(placement(&runtime, P, 2), (owner, backups));
        assert!(!watched.intact());
        assert!(watched
            .continue_write(permit, proof, prefix(&runtime, P), |_, _| panic!("ABA"))
            .is_err());
    }

    #[tokio::test]
    async fn plan027_own_transfer_revokes_before_rearm() {
        let runtime = continuation_fixture().await;
        let prior = prefix(&runtime, P);
        runtime.propose_value_prefix(prior).unwrap();
        let value = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 1);
        let q = start(&runtime, vec![task(&runtime, Q)]);
        cancel(&runtime, q);
        let p = start(&runtime, vec![task(&runtime, P)]);
        assert!(!watched.intact());
        cancel(&runtime, p);
        assert!(watched.continuation(value, Some(prior), 0).is_none());
    }

    #[tokio::test]
    async fn plan027_foreign_and_applied_prefixes_cannot_rearm() {
        for submitted in [false, true] {
            let runtime = continuation_fixture().await;
            let value = prefix(&runtime, P);
            let mut watched = watch(&runtime, P, 1);
            if submitted {
                propose(&mut watched).await;
            } else {
                runtime.propose_value_prefix(value).unwrap();
            }
            start(&runtime, vec![task(&runtime, Q)]);
            assert_eq!(watched.intact(), submitted);
            assert!(watched.continuation(value, None, 0).is_none());
            assert_eq!(watched.candidate().is_some(), submitted);
        }
    }

    #[cfg(feature = "od7-read-trace")]
    #[tokio::test]
    async fn plan027_failed_ready_after_submit_cannot_become_before_proposal() {
        let runtime = continuation_fixture().await;
        let mut watched = watch(&runtime, P, 1);
        let (value, fence) = fresh_install(&watched).await;
        let store = runtime
            .raft
            .lock()
            .unwrap()
            .raw_node
            .raft
            .raft_log
            .store
            .clone();
        store.fail_next_mark_applied();
        assert!(matches!(
            fence.propose_direct_put(&mut watched, value, None, |_| true),
            RaftPutProposal::PossiblySubmitted(_)
        ));
        assert!(runtime.partition_snapshot().is_none());
        assert!(!watched.intact());
        assert!(watched.continuation(value, None, 0).is_none());
        drop(watched);
        assert!(runtime.raft.lock().unwrap().put_watches.slots.is_empty());
    }

    #[tokio::test]
    async fn plan027_cancelled_continuation_releases_registration() {
        let runtime = continuation_fixture().await;
        let old = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 1);
        start(&runtime, vec![task(&runtime, Q)]);
        let mut permit = watched.continuation(old, None, 0).unwrap();
        let (request, _) = watched.begin_continuation(&mut permit, false).unwrap();
        drop(request);
        drop(watched);
        let mut replacement = watch(&runtime, P, 1);
        assert!(replacement.begin_continuation(&mut permit, false).is_err());
        assert!(replacement.continuation(old, None, 0).is_none());
        let state = runtime.raft.lock().unwrap();
        assert!(state.reads.pending.is_empty());
    }

    #[tokio::test]
    async fn plan027_tester_binds_install_and_submission_to_exact_proof() {
        let runtime = continuation_fixture().await;
        let other_runtime = continuation_fixture().await;
        let prior = prefix(&runtime, P);
        runtime.propose_value_prefix(prior).unwrap();
        let old = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 1);
        start(&runtime, vec![task(&runtime, Q)]);
        let next = prefix(&runtime, P);

        for field in [
            "prior", "runtime", "token", "context", "attempt", "index", "gap",
        ] {
            let mut permit = watched.continuation(old, Some(prior), 0).unwrap();
            let mut proof = continuation_proof(&watched, &mut permit).await;
            match field {
                "prior" => permit.prior.as_mut().unwrap().previous[0] ^= 1,
                "runtime" => proof.runtime = &other_runtime,
                "token" => proof.put_attempt.as_mut().unwrap().token = Arc::new(()),
                "context" => proof.context[0] ^= 1,
                "attempt" => proof.put_attempt.as_mut().unwrap().number += 1,
                "index" => proof.index = NonZeroU64::new(permit.index - 1).unwrap(),
                "gap" => {
                    runtime
                        .raft
                        .lock()
                        .unwrap()
                        .raw_node
                        .raft
                        .raft_log
                        .committed += 1
                }
                _ => unreachable!(),
            }
            assert_continuation_blocked(&mut watched, permit, proof, next, field);
            if field == "gap" {
                runtime
                    .raft
                    .lock()
                    .unwrap()
                    .raw_node
                    .raft
                    .raft_log
                    .committed -= 1;
            }
        }

        let mut permit = watched.continuation(old, Some(prior), 0).unwrap();
        let proof = continuation_proof(&watched, &mut permit).await;
        let replay_permit = RaftPutContinuation {
            attempt: permit.attempt.clone(),
            ..permit
        };
        let replay_proof = RaftReadIndexProof {
            put_attempt: proof.put_attempt.clone(),
            initial: None,
            #[cfg(feature = "od7-read-trace")]
            fence_trace: Default::default(),
            ..proof
        };
        let fence = watched
            .continue_write(permit, proof, next, |cut, _| {
                assert_eq!(cut.value_prefixes[&P], prior);
                assert!(runtime.raft.try_lock().is_err());
                true
            })
            .unwrap();
        assert_continuation_blocked(&mut watched, replay_permit, replay_proof, next, "replay");
        assert_eq!(snapshot(&runtime).value_prefixes[&P], prior);
        assert!(matches!(
            fence.propose_observed_put(&mut watched, next, Some(prior), |_| true),
            RaftPutProposal::Submitted
        ));
        assert_eq!(snapshot(&runtime).value_prefixes[&P], next);
    }

    #[tokio::test]
    async fn plan027_continuation_submits_only_the_permitted_certificate() {
        let runtime = continuation_fixture().await;
        let old = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 1);
        start(&runtime, vec![task(&runtime, Q)]);
        let next = prefix(&runtime, P);
        let mut permit = watched.continuation(old, None, 0).unwrap();
        let proof = continuation_proof(&watched, &mut permit).await;
        let fence = watched
            .continue_write(permit, proof, next, |_, _| true)
            .unwrap();
        let mut other = next;
        other.digest[0] ^= 1;
        let before = snapshot(&runtime).applied_index;
        assert!(matches!(
            fence.propose_observed_put(&mut watched, other, None, |_| true),
            RaftPutProposal::BeforeProposal(reason) if reason.precondition
        ));
        assert_eq!(snapshot(&runtime).applied_index, before);
        assert!(!watched.intact());
    }

    #[tokio::test]
    async fn plan027_continuation_proof_cannot_skip_its_install() {
        let runtime = continuation_fixture().await;
        let value = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 1);
        let first = plan027_set_learner(&runtime, ConfChangeType::AddLearnerNode);
        let mut permit = watched.continuation(value, None, 0).unwrap();
        let proof = continuation_proof(&watched, &mut permit).await;
        let unsent = watched
            .continue_write(permit, proof, value, |_, _| true)
            .unwrap();
        let before = plan027_set_learner(&runtime, ConfChangeType::RemoveNode);
        assert!(matches!(
            unsent.propose_observed_put(&mut watched, value, None, |_| panic!("stale fence")),
            RaftPutProposal::BeforeProposal(_)
        ));

        // The slot still permits this certificate from the previous attempt.
        let mut permit = watched.continuation(value, None, first).unwrap();
        let proof = continuation_proof(&watched, &mut permit).await;
        let refused = proof.with_value_write_fence(|_, _| ()).is_err();
        assert!(refused, "a continuation skipped its own install");
        assert_eq!(snapshot(&runtime).applied_index, before);

        let mut permit = watched.continuation(value, None, first).unwrap();
        let proof = continuation_proof(&watched, &mut permit).await;
        let fence = watched
            .continue_write(permit, proof, value, |_, _| true)
            .unwrap();
        assert!(matches!(
            fence.propose_observed_put(&mut watched, value, None, |_| true),
            RaftPutProposal::Submitted
        ));
        assert_eq!(snapshot(&runtime).value_prefixes[&P], value);
    }

    #[tokio::test]
    async fn plan027_continuation_fence_belongs_to_its_registration() {
        for entry in ["observed", "watched", "plain", "revoked"] {
            let runtime = continuation_fixture().await;
            let old = prefix(&runtime, P);
            let mut first = watch(&runtime, P, 1);
            start(&runtime, vec![task(&runtime, Q)]);
            let next = prefix(&runtime, P);
            let mut permit = first.continuation(old, None, 0).unwrap();
            let proof = continuation_proof(&first, &mut permit).await;
            let fence = first
                .continue_write(permit, proof, next, |_, _| true)
                .unwrap();
            assert!(fence
                .check_replica_retry(&first, next, None, |_| true)
                .is_ok());
            {
                let mut state = runtime.raft.lock().unwrap();
                first.slot_mut(&mut state.put_watches).unwrap().attempt += 1;
            }
            assert!(fence
                .check_replica_retry(&first, next, None, |_| true)
                .is_err());
            drop(first);
            let mut second = watch(&runtime, P, 1);
            assert!(fence
                .check_replica_retry(&second, next, None, |_| true)
                .is_err());
            {
                let mut state = runtime.raft.lock().unwrap();
                let slot = second.slot_mut(&mut state.put_watches).unwrap();
                slot.continued = Some(next);
                slot.attempt = fence.0.put_attempt.as_ref().unwrap().number;
            }
            assert!(fence
                .check_replica_retry(&second, next, None, |_| true)
                .is_err());
            if entry == "revoked" {
                second.revoke();
            }
            let before = snapshot(&runtime).applied_index;
            let refused = match entry {
                "observed" => matches!(
                    fence.propose_observed_put(&mut second, next, None, |_| true),
                    RaftPutProposal::BeforeProposal(_)
                ),
                "plain" => fence.propose(next, None, |_| true).is_err(),
                _ => fence
                    .propose_watched(&mut second, next, None, |_| true)
                    .is_err(),
            };
            assert!(refused, "{entry}: a foreign continuation was submitted");
            assert_eq!(snapshot(&runtime).applied_index, before, "{entry}");
        }
    }

    #[tokio::test]
    async fn plan027_replica_retry_rejects_a_replaced_predecessor() {
        let runtime = continuation_fixture().await;
        let prior = prefix(&runtime, P);
        runtime.propose_value_prefix(prior).unwrap();
        let next = prefix(&runtime, P);
        let watched = watch(&runtime, P, 1);
        let (_, fence) = ordinary(&runtime)
            .await
            .with_value_write_fence(|_, _| ())
            .unwrap();
        assert!(fence
            .check_replica_retry(&watched, next, Some(prior), |_| true)
            .is_ok());
        {
            let mut state = runtime.raft.lock().unwrap();
            state.value_prefixes.insert(
                P,
                PartitionValuePrefix {
                    previous: [9; 32],
                    ..prior
                },
            );
            state.cached_partition_snapshot = None;
        }
        assert!(fence
            .check_replica_retry(&watched, next, Some(prior), |_| true)
            .is_err());
    }

    #[tokio::test]
    async fn plan027_tester_cancelled_permit_cannot_install_in_replacement_watch() {
        let runtime = continuation_fixture().await;
        let old = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 1);
        start(&runtime, vec![task(&runtime, Q)]);
        let mut permit = watched.continuation(old, None, 0).unwrap();
        let proof = continuation_proof(&watched, &mut permit).await;
        let next = prefix(&runtime, P);
        drop(watched);
        let mut replacement = watch(&runtime, P, 1);
        assert_continuation_blocked(
            &mut replacement,
            permit,
            proof,
            next,
            "cancelled registration",
        );
        assert!(replacement.intact());
        assert!(replacement.continuation(old, None, 0).is_none());
    }

    #[cfg(feature = "od7-read-trace")]
    #[tokio::test]
    async fn plan027_tester_ready_error_fences_after_log_append() {
        let runtime = continuation_fixture().await;
        let value = prefix(&runtime, P);
        let mut watched = watch(&runtime, P, 1);
        let before = snapshot(&runtime);
        let (_, fence) = ordinary(&runtime)
            .await
            .with_value_write_fence(|_, _| ())
            .unwrap();
        let store = runtime
            .raft
            .lock()
            .unwrap()
            .raw_node
            .raft
            .raft_log
            .store
            .clone();
        store.fail_next_mark_applied();
        assert!(matches!(
            fence.propose_observed_put(&mut watched, value, None, |_| true),
            RaftPutProposal::PossiblySubmitted(_)
        ));
        let command = command_data(RaftMetadataCommand::CommitValuePrefix(value));
        assert!(store
            .all_entries()
            .iter()
            .any(|entry| { entry.index == before.applied_index + 1 && entry.data == command }));
        assert!(runtime.partition_snapshot().is_none());
        assert!(watched.candidate().is_none());
        assert!(watched.continuation(value, None, 0).is_none());
    }

    #[tokio::test]
    async fn plan020_release_on_early_exit() {
        let runtime = single(&["a", "b"]).await;
        let mut watched = watch(&runtime, P, 1);
        let p = prefix(&runtime, P);
        let (_, fence) = ordinary(&runtime)
            .await
            .with_value_write_fence(|_, _| ())
            .unwrap();
        runtime.raft.lock().unwrap().fail_next_proposal = true;
        assert!(matches!(
            fence.propose_watched(&mut watched, p, None, |_| true),
            Err(RaftReadIndexError::Runtime(_))
        ));
        assert!(!watched.intact());
        drop(watched);
        let mut watched = watch(&runtime, P, 1);
        let (_, fence) = ordinary(&runtime)
            .await
            .with_value_write_fence(|_, _| ())
            .unwrap();
        assert!(matches!(
            fence.propose_watched(&mut watched, p, None, |_| false),
            Err(RaftReadIndexError::Unavailable)
        ));
        drop(watched);
        assert!(runtime.raft.lock().unwrap().put_watches.slots.is_empty());
        follow_peer(&runtime);
        let watched = watch(&runtime, P, 1);
        let (request, messages) = runtime.begin_read_index().unwrap();
        assert!(!messages.is_empty());
        let mut waiting = Box::pin(async move {
            let _watch = watched;
            request.complete().await
        });
        poll_fn(|cx| {
            assert!(std::future::Future::poll(waiting.as_mut(), cx).is_pending());
            Poll::Ready(())
        })
        .await;
        assert_eq!(runtime.raft.lock().unwrap().reads.pending.len(), 1);
        drop(waiting);
        let state = runtime.raft.lock().unwrap();
        assert!(state.put_watches.slots.is_empty());
        assert!(state.reads.pending.is_empty());
        assert!(state.raw_node.raft.read_only.pending_read_index.is_empty());
    }

    #[tokio::test(start_paused = true)]
    async fn plan020_confirmation_timeout_releases_watch_and_read() {
        let runtime = single(&["a", "b"]).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        follow_peer(&runtime);
        let mut watched = watch(&runtime, P, 1);
        let p = prefix(&runtime, P);
        let before = snapshot(&runtime);
        let index = before.applied_index + 1;
        let term = before.term;
        let control = RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Start {
            id: next_epoch(before.epoch),
            scope: [1; 32],
            sync_backups: 1,
            tasks: vec![task(&runtime, Q)],
        });
        {
            let mut state = runtime.raft.lock().unwrap();
            // Model a forwarded proposal bound before the leader's append arrives.
            watched.slot_mut(&mut state.put_watches).unwrap().phase = Phase::Proposed(p);
        }
        let mut message = RaftMessage {
            from: 2,
            to: 1,
            term,
            log_term: term,
            index: before.applied_index,
            commit: index + 1,
            entries: vec![
                Entry {
                    term,
                    index,
                    data: command_data(RaftMetadataCommand::CommitValuePrefix(p)),
                    ..Entry::default()
                },
                Entry {
                    term,
                    index: index + 1,
                    data: command_data(control),
                    ..Entry::default()
                },
            ],
            ..RaftMessage::default()
        };
        message.set_msg_type(MessageType::MsgAppend);
        runtime
            .step(RaftWireMessage::encode(&message).unwrap())
            .unwrap();
        let mut candidate = watched.candidate().unwrap();
        let (request, messages) = watched.begin_confirmation(&mut candidate, false).unwrap();
        assert!(!messages.is_empty());
        assert!(watched.intact());
        let context = candidate.context.unwrap();
        assert!(runtime
            .raft
            .lock()
            .unwrap()
            .reads
            .pending
            .contains_key(&context));

        let result = timeout(Duration::from_millis(1), async move {
            let _watched = watched;
            request.complete().await
        })
        .await;
        assert!(result.is_err());
        let state = runtime.raft.lock().unwrap();
        assert!(state.put_watches.slots.is_empty());
        assert!(state.reads.pending.is_empty());
    }

    async fn confirmation<'a>(
        watch: &Watch<'a>,
        candidate: &mut RaftPutCandidate,
    ) -> RaftReadIndexProof<'a, InMemoryRaftLogStore> {
        let (request, messages) = watch.begin_confirmation(candidate, true).unwrap();
        assert!(messages.is_empty());
        assert!(matches!(
            watch.begin_confirmation(candidate, false),
            Err(RaftReadIndexError::Unavailable)
        ));
        request.complete().await.unwrap()
    }

    #[tokio::test]
    async fn plan020_proof_is_bound_to_attempt() {
        let other = single(&["a", "b", "c"]).await;
        let runtime = single(&["a", "b", "c"]).await;
        let mut watched = watch(&runtime, P, 1);
        let (value, _) = propose(&mut watched).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        start(&runtime, vec![task(&runtime, Q)]);
        let reject = |_: &RaftPartitionSnapshot, _| panic!("invalid proof reached callback");
        let mut first = watched.candidate().unwrap();
        let first_proof = confirmation(&watched, &mut first).await;
        let mut second = watched.candidate().unwrap();
        assert_eq!(first.index(), second.index());
        assert!(matches!(
            watched.begin_confirmation(&mut first, true),
            Err(RaftReadIndexError::Unavailable)
        ));
        assert_eq!(
            watched.confirm(first, first_proof, reject),
            RaftPutCheck::Rejected
        );
        let mut ordinary_proof = ordinary(&runtime).await;
        let _correct = confirmation(&watched, &mut second).await;
        ordinary_proof.context = second.context.unwrap();
        assert_eq!(
            watched.confirm(second, ordinary_proof, reject),
            RaftPutCheck::Rejected
        );

        let mut previous = watched.candidate().unwrap();
        let mut previous_proof = confirmation(&watched, &mut previous).await;
        let mut current = watched.candidate().unwrap();
        let current_proof = confirmation(&watched, &mut current).await;
        assert_eq!(previous_proof.index, current_proof.index);
        previous_proof.context = current_proof.context;
        assert_eq!(
            watched.confirm(current, previous_proof, reject),
            RaftPutCheck::Rejected
        );

        let mut foreign_watch = watch(&other, P, 1);
        propose(&mut foreign_watch).await;
        other.propose_value_prefix(prefix(&other, Q)).unwrap();
        start(&other, vec![task(&other, Q)]);
        let mut a = watched.candidate().unwrap();
        let mut b = foreign_watch.candidate().unwrap();
        assert!(matches!(
            watched.begin_confirmation(&mut b, false),
            Err(RaftReadIndexError::Unavailable)
        ));
        assert!(matches!(
            foreign_watch.begin_confirmation(&mut b, false),
            Err(RaftReadIndexError::Unavailable)
        ));
        let mut b = foreign_watch.candidate().unwrap();
        let foreign = confirmation(&foreign_watch, &mut b).await;
        let _correct = confirmation(&watched, &mut a).await;
        assert_eq!(watched.confirm(a, foreign, reject), RaftPutCheck::Rejected);

        let mut wrong_context = watched.candidate().unwrap();
        let mut proof = confirmation(&watched, &mut wrong_context).await;
        proof.context[0] ^= 1;
        assert_eq!(
            watched.confirm(wrong_context, proof, reject),
            RaftPutCheck::Rejected
        );
        let mut wrong_index = watched.candidate().unwrap();
        let proof = confirmation(&watched, &mut wrong_index).await;
        wrong_index.index = proof.index.get() + 1;
        assert_eq!(
            watched.confirm(wrong_index, proof, reject),
            RaftPutCheck::Rejected
        );

        let mut behind = watched.candidate().unwrap();
        let proof = confirmation(&watched, &mut behind).await;
        runtime.raft.lock().unwrap().applied_index -= 1;
        assert_eq!(watched.confirm(behind, proof, reject), RaftPutCheck::Retry);
        runtime.raft.lock().unwrap().applied_index += 1;

        let mut candidate = watched.candidate().unwrap();
        let proof = confirmation(&watched, &mut candidate).await;
        runtime.propose_value_prefix(prefix(&runtime, Q)).unwrap();
        assert_eq!(
            watched.confirm(candidate, proof, |view, index| {
                assert!(index.get() < view.applied_index);
                assert_eq!(view.value_prefixes[&P], value);
                true
            }),
            RaftPutCheck::Confirmed
        );
        assert!(watched.candidate().is_none());
        drop(watched);

        let wave = snapshot(&runtime).primary_rebalance.unwrap().id;
        cancel(&runtime, wave);
        let mut watched = watch(&runtime, P, 1);
        propose(&mut watched).await;
        let wave = start(&runtime, vec![task(&runtime, Q)]);
        let mut candidate = watched.candidate().unwrap();
        let proof = confirmation(&watched, &mut candidate).await;
        cancel(&runtime, wave);
        assert_eq!(
            watched.confirm(candidate, proof, reject),
            RaftPutCheck::Retry
        );
        let mut candidate = watched.candidate().unwrap();
        let proof = confirmation(&watched, &mut candidate).await;
        assert_eq!(
            watched.confirm(candidate, proof, |_, _| false),
            RaftPutCheck::Rejected
        );
        assert!(!watched.intact());
    }
}
