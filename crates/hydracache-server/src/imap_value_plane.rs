//! Synchronous value replication and the Raft-certified GET prefix.

use std::fmt;
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use hydracache::{
    CacheError, CacheResult, ClusterEpoch, ClusterTimeAuthority, PartitionId, PartitionPromotion,
    PartitionValuePrefix, ReplicatedSlot, ReplicationConfig,
};
use hydracache_client_protocol::{
    ClientErrorCode, ClientErrorEnvelope, ClientRequest, ClientRequestEnvelope, ClientResponse,
    Namespace, StructuredKey, TtlState,
};
use hydracache_client_transport_axum::{
    ClientBackendFuture, ClientBackendOutcome, ClientDataBackend, VerifiedClientRequest,
};
use hydracache_cluster_raft::{
    RaftLogStore, RaftMessageSink, RaftMetadataRuntime, RaftPartitionSnapshot, RaftPutProposal,
    RaftPutWatch, RaftReadIndexProof,
};
use serde::{Deserialize, Serialize};
use tokio::sync::{watch, Semaphore};
use tokio::time::{sleep, timeout_at, Instant};

use crate::grid_host::send_raft_messages_with_diagnostics;
use crate::imap_hc2_route::{
    transport_unavailable, OwnerBatchCall, OwnerBatchReply, OwnerCall, OwnerReply,
};
use crate::imap_ops::IMapOps;
#[cfg(feature = "od7-read-trace")]
use crate::imap_owner_read::request_owner_put_read_index;
use crate::imap_owner_read::{
    request_put_redelivery, request_read_index, unavailable, OwnerReadLane, OwnerReadProgress,
    OwnerReadRoute, OwnerReadValues, RaftOwnerReadBackend,
};
use crate::imap_read_barrier::ReadInvocation;
use crate::imap_replicated_read::{ReplicaReadScope, D2_PARTITION_COUNT};
use crate::imap_topology::{PartitionMember, PartitionPlacement, PartitionTopology};
use crate::imap_value_decision::{Bounds, Change, WriteOp};
use crate::imap_value_journal::{
    hash, issued_identity_epoch, next_record, ApplyResult, CachedDecision, InstallResult,
    JournalView, Mutation, PendingFlush, StoredEntry, ValueJournal,
};
use crate::imap_value_repair::{repair_error, RepairReceipt, RepairRequest, ReplicaReady};
use crate::value_plane_subscription::{
    CertifiedEvent, EventCursor, EventPage, EventPoll, EventProgress, ListenerView, EVENT_SCHEMA,
    MAX_EVENT_PAGE, MAX_PREFIX_BYTES,
};

#[path = "imap_value_audit.rs"]
pub(crate) mod audit;
#[cfg(feature = "od7-read-trace")]
#[path = "imap_put_confirmation_trace.rs"]
pub(crate) mod confirmation_trace;
#[cfg(feature = "od7-read-trace")]
#[path = "imap_od7_lane_extension.rs"]
pub(crate) mod od7_lane_extension;
#[path = "imap_value_pending.rs"]
mod pending;
#[path = "imap_value_primary.rs"]
mod primary;
#[path = "imap_primary_policy.rs"]
mod primary_policy;
#[path = "imap_put_confirmation.rs"]
mod put_confirmation;
#[cfg(feature = "od7-read-trace")]
#[path = "imap_put_path.rs"]
mod put_path;
#[path = "imap_value_rebalance.rs"]
mod rebalance;
#[path = "imap_value_repair_owner.rs"]
mod repair_owner;
#[path = "imap_storage_lane.rs"]
mod storage_lane;
#[cfg(test)]
pub(crate) use pending::journal_cost::decision as count_write_decision;
#[cfg(test)]
pub(crate) use pending::test_point::REFUSE_FIRST_PROPOSAL;
use pending::{apply_exact_replica, ExactAck, PreparedWrite};
pub(crate) use primary_policy::{OrphanObservation, OrphanSourceActivity};
pub use rebalance::ReplicaRebalanceReport;
pub(crate) use rebalance::{
    BackupObservations, CandidateMiss, CandidateMissReason, RebalanceHealth, RebalanceRequest,
};

pub(crate) const MAX_VALUE_BYTES: usize = 128 * 1024;
const MAX_KEY_HEX_BYTES: usize = 64 * 1024;
const MAX_ID_BYTES: usize = 128;
const MAX_WRITES: usize = 32;
const WRITE_WAIT: Duration = Duration::from_secs(2);
const PUT_REDELIVERY_INTERVAL: Duration = Duration::from_millis(10);
const PUT_REDELIVERY_INITIAL_READ_WAIT: Duration = Duration::from_millis(50);

#[cfg(test)]
tokio::task_local! {
    pub(crate) static CAPTURE_PUT_DEADLINE: Arc<std::sync::OnceLock<Instant>>;
}
#[cfg(all(test, feature = "od7-read-trace"))]
tokio::task_local! {
    static REFUSE_INSTALLED_PUT_FOR_TEST: ();
}
const EXPIRY_TICK: Duration = Duration::from_millis(75);
pub(crate) const IDEMPOTENCY_CAPACITY_DETAIL: &str = "idempotency_capacity_exhausted";
pub(crate) const DEDUP_EXPIRED_DETAIL: &str = "outcome_unknown_dedup_expired";
const OUTSIDE_IDENTITY_EPOCH: &str = "W10e outcome_unknown";
const AMBIGUOUS_DETAIL: &str = "mutation applied locally, acknowledgement unknown";
pub(crate) const SNAPSHOT_CAPACITY_DETAIL: &str = "snapshot_capacity_exhausted";

#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum WriteReplyDeadline {
    StrictForAnonymousPut,
    Existing,
}

pub(crate) struct PutRouteWatch<'a, S: RaftLogStore> {
    guard: RaftPutWatch<'a, S>,
    partition: PartitionId,
    scope: [u8; 32],
    #[cfg(feature = "od7-read-trace")]
    epoch: ClusterEpoch,
}

pub(crate) struct CheckedPutRoute<'a, S: RaftLogStore> {
    pub(crate) epoch: ClusterEpoch,
    pub(crate) watch: Option<PutRouteWatch<'a, S>>,
}

enum PutRoute<'a, S: RaftLogStore> {
    Unobserved,
    Observed(Option<PutRouteWatch<'a, S>>),
    Forwarded {
        watch: Option<PutRouteWatch<'a, S>>,
        check: RefreshRoute<'a>,
    },
}

#[cfg(test)]
tokio::task_local! {
    static PUT_ROUTE_TEST_GATE: (Arc<tokio::sync::Notify>, Arc<tokio::sync::Notify>, bool);
    static PUT_INSTALL_TEST_GATE: Box<dyn Fn() + Send>;
    static SKIP_INSTALL_REGISTRATION_FOR_TEST: ();
    static LEGACY_FORWARDED_WATCH: ();
    static PUT_READINESS_TEST_GATE: std::cell::RefCell<Option<(
        tokio::sync::oneshot::Sender<()>,
        tokio::sync::oneshot::Receiver<()>,
    )>>;
}

#[cfg(test)]
async fn pause_put_route(before_fence: bool) {
    let gate = PUT_ROUTE_TEST_GATE.try_with(|(reached, resume, pause_at_fence)| {
        (!before_fence || *pause_at_fence).then(|| (reached.clone(), resume.clone()))
    });
    if let Ok(Some((reached, resume))) = gate {
        reached.notify_one();
        resume.notified().await;
    }
}

macro_rules! put_path {
    ($trace:ident, $stage:literal, $outcome:expr) => {
        put_path!($trace, $stage, $outcome, None)
    };
    ($trace:ident, $stage:literal, $outcome:expr, $authority:expr) => {
        #[cfg(feature = "od7-read-trace")]
        if let Some(trace) = $trace.as_deref_mut() {
            trace.record($stage, $outcome, $authority);
        }
    };
}

#[path = "imap_put_continuation.rs"]
mod put_continuation;

/// An explicitly supplied bounded clock. A host without an admitted provider
/// leaves time-dependent operations unavailable.
pub struct ReplicaClock {
    pub authority: Arc<dyn ClusterTimeAuthority>,
    pub maximum_uncertainty_ms: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub(crate) struct ReplicaApply {
    version: u16,
    pub target: PartitionMember,
    mutation: Mutation,
}

impl ReplicaApply {
    pub(crate) fn epoch(&self) -> u64 {
        self.mutation.record.epoch.value()
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct ReplicaApplyAck {
    version: u16,
    replica: PartitionMember,
    prefix: PartitionValuePrefix,
}

impl ReplicaApplyAck {
    pub(crate) fn applied_version(&self) -> u64 {
        self.prefix.version
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct ReplicaPrefix {
    pub target: PartitionMember,
    pub epoch: ClusterEpoch,
    pub partition: PartitionId,
    required: Option<PartitionValuePrefix>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub wave: Option<ClusterEpoch>,
}

#[derive(Deserialize)]
#[serde(untagged)]
pub(crate) enum ReplicaMessage {
    OwnerBatch(OwnerBatchCall),
    Events(EventPoll),
    Owner(OwnerCall),
    Apply(ReplicaApply),
    Prefix(ReplicaPrefix),
    Repair(RepairRequest),
    Ready(ReplicaReady),
}

#[derive(Debug, thiserror::Error)]
pub(crate) enum OwnerCallError {
    #[error("owner HTTP deadline expired before send")]
    DeadlineBeforeSend,
    #[error(transparent)]
    Transport(#[from] CacheError),
}

#[async_trait::async_trait]
pub(crate) trait ReplicaTransport: Send + Sync {
    async fn apply(&self, request: ReplicaApply) -> CacheResult<ReplicaApplyAck>;
    async fn probe(&self, request: ReplicaPrefix) -> CacheResult<ReplicaPrefix>;
    async fn repair(&self, _request: RepairRequest) -> CacheResult<RepairReceipt> {
        Err(repair_error("snapshot transport unavailable"))
    }
    async fn check_candidate(&self, _request: ReplicaReady) -> CacheResult<ReplicaReady> {
        Err(repair_error("candidate transport unavailable"))
    }

    /// Like `check_candidate`, but names the reason of a miss.
    /// The caller stops waiting at `deadline`.
    async fn observe_candidate(
        &self,
        request: ReplicaReady,
        _deadline: Instant,
    ) -> Result<ReplicaReady, CandidateMiss> {
        self.check_candidate(request)
            .await
            .map_err(CandidateMiss::from_error)
    }

    /// One call may enter the owner receive handler at most once.
    /// A transport failure can leave the outcome unknown.
    /// The send deadline applies to a single anonymous point PUT.
    /// `DeadlineBeforeSend` proves that this call never reached HTTP send.
    async fn call_owner(
        &self,
        _request: &OwnerCall,
        _deadline: Option<tokio::time::Instant>,
    ) -> Result<OwnerReply, OwnerCallError> {
        Err(transport_unavailable().into())
    }

    async fn call_owner_batch(&self, _request: &OwnerBatchCall) -> CacheResult<OwnerBatchReply> {
        Err(transport_unavailable())
    }

    async fn poll_events(&self, _request: &EventPoll) -> CacheResult<EventPage> {
        Err(transport_unavailable())
    }
}

struct Lane {
    storage: storage_lane::Storage,
    writer: Semaphore,
}

/// Per-member durable replica service for one explicitly configured scope.
#[doc(hidden)]
pub struct ValueReplica {
    local: PartitionMember,
    scope: ReplicaReadScope,
    replication: ReplicationConfig,
    journal: ValueJournal,
    lanes: Vec<Lane>,
    audit: Arc<Semaphore>,
    writes: Semaphore,
    repair_sender: Semaphore,
    repair_receiver: Mutex<()>,
    rebalance_pass: Semaphore,
    pub(crate) rebalance_started: AtomicBool,
    pub(crate) primary_failover_started: AtomicBool,
    lookups: AtomicU64,
    #[cfg(test)]
    read_hooks: tests::contention::ReadHooks,
    #[cfg(test)]
    reply_checkpoint: tests::epoch_reply::ReplyCheckpoint,
    applies: AtomicU64,
    owner_applies: AtomicU64,
    clock: Option<ReplicaClock>,
    pub(crate) operations: Option<Arc<IMapOps>>,
}

impl ValueReplica {
    pub(crate) fn open(
        path: &Path,
        local: PartitionMember,
        scope: ReplicaReadScope,
        replication: ReplicationConfig,
    ) -> CacheResult<Self> {
        Self::with_journal(ValueJournal::open(path)?, local, scope, replication)
    }

    fn with_journal(
        journal: ValueJournal,
        local: PartitionMember,
        scope: ReplicaReadScope,
        replication: ReplicationConfig,
    ) -> CacheResult<Self> {
        replication
            .validate()
            .map_err(|error| CacheError::Backend(error.to_string()))?;
        if replication.sync_backups > 2
            || replication.replication_factor != replication.sync_backups + 1
        {
            return Err(CacheError::Backend(
                "W10c requires all configured backups to be synchronous".into(),
            ));
        }
        let (tenant, namespace, generation) = scope.identity();
        journal.bind_scope(tenant, namespace.as_str(), generation.get())?;
        Ok(Self {
            local,
            scope,
            replication,
            journal,
            lanes: (0..D2_PARTITION_COUNT.get())
                .map(|_| Lane {
                    storage: storage_lane::Storage::default(),
                    writer: Semaphore::new(1),
                })
                .collect(),
            audit: Arc::new(Semaphore::new(1)),
            writes: Semaphore::new(MAX_WRITES),
            repair_sender: Semaphore::new(1),
            repair_receiver: Mutex::new(()),
            rebalance_pass: Semaphore::new(1),
            rebalance_started: AtomicBool::new(false),
            primary_failover_started: AtomicBool::new(false),
            lookups: AtomicU64::new(0),
            #[cfg(test)]
            read_hooks: Default::default(),
            #[cfg(test)]
            reply_checkpoint: Default::default(),
            applies: AtomicU64::new(0),
            owner_applies: AtomicU64::new(0),
            clock: None,
            operations: None,
        })
    }

    pub(crate) fn with_clock(mut self, clock: Option<ReplicaClock>) -> Self {
        self.clock = clock;
        self
    }

    pub(crate) fn with_operations(mut self, operations: Option<Arc<IMapOps>>) -> Self {
        self.operations = operations;
        self
    }

    pub(crate) fn roster_compatible(&self, snapshot: &RaftPartitionSnapshot) -> bool {
        self.operations.as_ref().is_none_or(|operations| {
            snapshot.members.len() <= crate::imap_ops::MAX_VALUE_MEMBERS
                && operations.compatible_members(snapshot, &self.local).len()
                    == snapshot.members.len()
        })
    }

    pub(crate) fn operational_observation(
        &self,
        snapshot: RaftPartitionSnapshot,
        reachable: &std::collections::BTreeSet<hydracache::ClusterNodeId>,
    ) -> crate::imap_ops::HealthObservation {
        use crate::imap_ops::{
            HealthObservation, IMapReadinessReason as Reason, PartitionHealth, PartitionState,
        };

        let epoch = snapshot.epoch.value();
        let installs = self.journal.install_observation();
        let fallback = |reason| {
            let mut view = HealthObservation::unavailable(reason, epoch);
            view.installs = installs.clone();
            view
        };
        if snapshot.applied_index != snapshot.commit_index {
            return fallback(Reason::EpochStale);
        }
        let compatible = self
            .operations
            .as_ref()
            .map_or_else(Default::default, |ops| {
                ops.compatible_members(&snapshot, &self.local)
            });
        let reachable = compatible
            .intersection(reachable)
            .collect::<std::collections::BTreeSet<_>>();
        if compatible.len() != snapshot.members.len()
            || compatible.len() > crate::imap_ops::MAX_VALUE_MEMBERS
        {
            let mut view = fallback(Reason::WireGenerationIncompatible);
            view.compatible_members = compatible.len();
            view.reachable_members = reachable.len();
            return view;
        }
        if !admitted(&snapshot, &self.local) {
            return fallback(Reason::TopologyUnavailable);
        }
        let Ok(topology) =
            PartitionTopology::from_snapshot(snapshot, D2_PARTITION_COUNT, self.replication)
        else {
            return fallback(Reason::TopologyUnavailable);
        };
        let snapshot = topology.snapshot();
        let moving: std::collections::BTreeSet<_> = snapshot
            .primary_rebalance
            .as_ref()
            .filter(|wave| wave.head().is_some())
            .into_iter()
            .flat_map(|wave| {
                wave.tasks
                    .iter()
                    .skip(wave.completed)
                    .map(|task| task.partition)
            })
            .collect();
        let mut observation = HealthObservation {
            epoch,
            reason: Reason::Ready,
            rows: Vec::with_capacity(D2_PARTITION_COUNT.get() as usize),
            compatible_members: compatible.len(),
            reachable_members: reachable.len(),
            retained_decisions: 0,
            repairs: snapshot.value_repairs.len(),
            promotions: snapshot.value_promotions.len(),
            installs,
        };
        let mut catching_up = false;
        let mut under_replicated = false;
        let mut store_error = false;
        for index in 0..D2_PARTITION_COUNT.get() {
            let partition = PartitionId::new(index);
            let prefix = snapshot.value_prefixes.get(&partition).copied();
            let placement = topology.placement(partition).ok();
            let local_primary = placement
                .as_ref()
                .is_some_and(|place| place.primary == self.local);
            let local_backup = placement
                .as_ref()
                .is_some_and(|place| place.backups.contains(&self.local));
            let mut behind = false;
            if prefix.is_some() && (local_primary || local_backup) {
                match self.journal.peek(partition) {
                    Ok(journal) => {
                        let (covered, retained) = journal.coverage_and_retained_count(prefix);
                        behind = !covered;
                        observation.retained_decisions += retained;
                    }
                    Err(_) => {
                        store_error = true;
                        behind = true;
                    }
                }
            }
            let healthy_replicas = placement.as_ref().is_some_and(|place| {
                std::iter::once(&place.primary)
                    .chain(&place.backups)
                    .all(|replica| admitted(snapshot, replica) && reachable.contains(&replica.node))
            });
            let state = if prefix.is_none() {
                PartitionState::Empty
            } else if behind {
                catching_up = true;
                PartitionState::CatchingUp
            } else if !healthy_replicas {
                under_replicated = true;
                PartitionState::UnderReplicated
            } else if moving.contains(&partition) {
                PartitionState::Moving
            } else {
                PartitionState::Healthy
            };
            observation.rows.push(PartitionHealth {
                id: index,
                state,
                local_primary,
                local_backup,
                certified_version: prefix.map_or(0, |prefix| prefix.version),
            });
        }
        let floor = self
            .operations
            .as_ref()
            .map_or(self.replication.replication_factor, |ops| {
                ops.config.minimum_ready_members
            });
        // An unreadable transfer record cannot be reported as "no transfer".
        let captured = self.journal.captured_transfer().map(|it| it.is_some());
        observation.reason = if store_error || captured.is_err() {
            Reason::StoreRecoveryIncomplete
        } else if observation.reachable_members < floor || under_replicated {
            Reason::RequiredBackupUnavailable
        } else if catching_up {
            Reason::PartitionCatchingUp
        } else if !moving.is_empty() || captured.unwrap_or(true) {
            Reason::TransferIncomplete
        } else if self.clock.is_some() && self.time().is_none() {
            Reason::ClockUncertaintyExceeded
        } else {
            Reason::Ready
        };
        observation
    }

    fn time(&self) -> Option<Bounds> {
        let clock = self.clock.as_ref()?;
        clock
            .authority
            .observe()?
            .bounds(clock.maximum_uncertainty_ms)
    }

    pub fn store_lookups(&self) -> u64 {
        self.lookups.load(Ordering::Relaxed)
    }

    pub fn replica_applies(&self) -> u64 {
        self.applies.load(Ordering::Relaxed)
    }

    pub fn owner_applies(&self) -> u64 {
        self.owner_applies.load(Ordering::Relaxed)
    }

    fn lane(&self, partition: PartitionId) -> Option<&Lane> {
        self.lanes.get(partition.value() as usize)
    }

    pub(crate) fn placement(
        &self,
        snapshot: &RaftPartitionSnapshot,
        partition: PartitionId,
    ) -> Option<PartitionPlacement> {
        PartitionTopology::from_snapshot(snapshot.clone(), D2_PARTITION_COUNT, self.replication)
            .and_then(|topology| topology.placement(partition))
            .ok()
    }

    pub(crate) fn local_member(&self) -> &PartitionMember {
        &self.local
    }

    #[cfg(feature = "plan026-process-test")]
    pub(crate) fn covers_local_prefix(&self, prefix: PartitionValuePrefix) -> bool {
        self.journal
            .certified_coverage(prefix.partition, prefix)
            .is_ok_and(|coverage| {
                matches!(
                    coverage,
                    crate::imap_value_journal::CertifiedCoverage::Covered
                )
            })
    }

    fn event_progress(
        &self,
        cursor: EventCursor,
        required: PartitionValuePrefix,
        request: &EventPoll,
        budget: u64,
    ) -> CacheResult<Option<EventProgress>> {
        let partition = cursor.partition;
        let Some(lane) = self.lane(partition) else {
            return Ok(None);
        };
        let Ok(_guard) = lane.storage.try_lock() else {
            return Ok(None);
        };
        let through = required.version.min(cursor.after.saturating_add(budget));
        if through <= cursor.after || !self.journal.view(partition)?.covers(Some(required)) {
            return Ok(None);
        }
        let mut events = Vec::new();
        for version in cursor.after + 1..=through {
            match self
                .journal
                .certified_event(partition, version, required, request.include_value)
            {
                Err(_) | Ok(None) => {
                    return Ok(Some(EventProgress {
                        partition,
                        through: required.version,
                        gap: true,
                        events: Vec::new(),
                    }))
                }
                Ok(Some(None)) => {}
                Ok(Some(Some(event))) => {
                    let key = self
                        .scope
                        .decode_storage_key(&event.key, partition)
                        .ok_or_else(|| repair_error("certified event is outside its scope"))?;
                    if key.starts_with(&request.key_prefix) {
                        events.push(CertifiedEvent {
                            version,
                            key,
                            value: event.value,
                            removed: event.removed,
                        });
                    }
                }
            }
        }
        Ok(Some(EventProgress {
            partition,
            through,
            gap: false,
            events,
        }))
    }

    pub(crate) fn route_partition(
        &self,
        tenant: &str,
        ns: &Namespace,
        key: &StructuredKey,
    ) -> Option<PartitionId> {
        self.scope
            .route_key(tenant, ns, key)
            .map(|(route, _)| route.partition)
    }

    pub(crate) fn apply_replica(
        &self,
        snapshot: &RaftPartitionSnapshot,
        source: &str,
        epoch: u64,
        request: ReplicaApply,
    ) -> CacheResult<ReplicaApplyAck> {
        let _admission = self
            .operations
            .as_ref()
            .map(|ops| ops.enter(true))
            .transpose()
            .map_err(|_| replica_rejected())?;
        if !self.roster_compatible(snapshot) {
            return Err(replica_rejected());
        }
        let mutation = request.mutation;
        let record = &mutation.record;
        let required = snapshot.value_prefixes.get(&record.partition).copied();
        let expected_version = required.map_or(0, |prefix| prefix.version).checked_add(1);
        let Some(placement) = self.placement(snapshot, record.partition) else {
            return Err(replica_rejected());
        };
        if request.version != mutation.wire_version()
            || request.target != self.local
            || source != mutation.owner.node.as_str()
            || epoch != record.epoch.value()
            || record.epoch != snapshot.epoch
            || placement.primary != mutation.owner
            || placement.backups != mutation.backups
            || !placement.backups.contains(&self.local)
            || !admitted(snapshot, &self.local)
            || expected_version != Some(record.version)
            || mutation.previous != required.map_or([0; 32], |prefix| prefix.digest)
            || !self.admits_mutation(&mutation)
        {
            return Err(replica_rejected());
        }
        let lane = self.lane(record.partition).ok_or_else(replica_rejected)?;
        let _guard = lane.storage.try_lock().map_err(|_| replica_rejected())?;
        let prefix = mutation.certificate();
        #[cfg(feature = "od7-read-trace")]
        let receipt = crate::imap_od7_lane_probe::root().and_then(|_| {
            Some((
                mutation.identity.clone()?,
                mutation.decision.as_ref()?.request,
            ))
        });
        if self.journal.apply(required, mutation, false)? != ApplyResult::Flushed {
            return Err(replica_rejected());
        }
        #[cfg(feature = "od7-read-trace")]
        crate::imap_od7_lane_probe::prefix("h2_backup_durable", prefix, false);
        #[cfg(feature = "od7-read-trace")]
        if let Some((identity, fingerprint)) = receipt {
            hydracache_cluster_raft::od7_read_trace::record(
                "h2_backup_receipt",
                None,
                format_args!(
                    "{}\t{}\t{}\t{:02x?}\t{identity}\t{fingerprint:02x?}",
                    prefix.partition.value(),
                    prefix.epoch.value(),
                    prefix.version,
                    prefix.digest,
                ),
            );
        }
        if let Some(operations) = &self.operations {
            operations.backup_acknowledged(prefix);
        }
        self.applies.fetch_add(1, Ordering::Relaxed);
        Ok(ReplicaApplyAck {
            version: request.version,
            replica: self.local.clone(),
            prefix,
        })
    }

    fn admits_mutation(&self, mutation: &Mutation) -> bool {
        admits_mutation_record(mutation)
            && self
                .scope
                .admits_storage_key(&mutation.key, mutation.record.partition)
    }
}

pub(crate) fn admits_mutation_record(mutation: &Mutation) -> bool {
    let record = &mutation.record;
    let slot_version = match &record.state {
        ReplicatedSlot::Value { version, value } if value.len() <= MAX_VALUE_BYTES => *version,
        ReplicatedSlot::Tombstone {
            version,
            gc_eligible_after: None,
        } => *version,
        _ => return false,
    };
    slot_version == record.version
        && (!record.is_tombstone() || mutation.expires_not_before_ms.is_none())
        && (!mutation.outcome_only
            || (record.is_tombstone()
                && mutation.identity.is_some()
                && mutation.decision.is_some()))
        && mutation.key.len() <= MAX_KEY_HEX_BYTES
        && mutation
            .identity
            .as_ref()
            .is_none_or(|id| !id.is_empty() && id.len() <= MAX_ID_BYTES)
}

impl ValueReplica {
    pub(crate) fn prove_replica(
        &self,
        snapshot: &RaftPartitionSnapshot,
        source: &str,
        epoch: u64,
        request: ReplicaPrefix,
    ) -> CacheResult<ReplicaPrefix> {
        let placement = self
            .placement(snapshot, request.partition)
            .ok_or_else(replica_rejected)?;
        if request.target != self.local
            || placement.primary.node.as_str() != source
            || !placement.backups.contains(&self.local)
            || !admitted(snapshot, &self.local)
            || request.epoch != snapshot.epoch
            || request.epoch.value() != epoch
            || snapshot.value_prefixes.get(&request.partition).copied() != request.required
            || request.wave.is_some_and(|id| {
                snapshot.primary_rebalance.as_ref().is_none_or(|wave| {
                    wave.id != id
                        || wave.scope != self.repair_scope()
                        || wave.head().is_none_or(|head| {
                            head.partition != request.partition
                                || head.target != self.local
                                || head.source != placement.primary
                        })
                })
            })
        {
            return Err(replica_rejected());
        }
        let lane = self.lane(request.partition).ok_or_else(replica_rejected)?;
        let _guard = lane.storage.try_lock().map_err(|_| replica_rejected())?;
        if !self
            .journal
            .view(request.partition)?
            .covers(request.required)
        {
            return Err(replica_rejected());
        }
        Ok(request)
    }

    pub(crate) async fn promote<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        transport: &Arc<dyn RaftMessageSink>,
        partition: PartitionId,
        backups: Vec<PartitionMember>,
    ) -> CacheResult<PartitionPromotion> {
        let lane = self.lane(partition).ok_or_else(promotion_refused)?;
        let _writer = lane.writer.try_acquire().map_err(|_| promotion_refused())?;
        let deadline = Instant::now() + WRITE_WAIT;
        let proof = request_read_index(raft, transport, deadline)
            .await
            .map_err(|_| promotion_refused())?;
        let plan = {
            let _guard = lane.storage.try_lock().map_err(|_| promotion_refused())?;
            proof
                .with_snapshot(|snapshot, _| {
                    if snapshot
                        .primary_rebalance
                        .as_ref()
                        .is_some_and(|wave| wave.head().is_some())
                    {
                        return Err(promotion_refused());
                    }
                    let required = snapshot.value_prefixes.get(&partition).copied();
                    if !self.journal.peek(partition)?.covers(required) {
                        return Err(promotion_refused());
                    }
                    if !admitted(&snapshot, &self.local) {
                        return Err(promotion_refused());
                    }
                    let (old_owner, old_backups) =
                        if let Some(active) = snapshot.value_promotions.get(&partition) {
                            if active.new_owner == self.local && active.backups == backups {
                                return Ok((active.clone(), true));
                            }
                            (active.new_owner.clone(), active.backups.clone())
                        } else {
                            let placement = self
                                .placement(&snapshot, partition)
                                .ok_or_else(promotion_refused)?;
                            (placement.primary, placement.backups)
                        };
                    let mut nodes = std::collections::BTreeSet::from([&self.local.node]);
                    if !old_backups.contains(&self.local)
                        || backups.len() != self.replication.sync_backups
                        || backups.iter().any(|backup| {
                            !nodes.insert(&backup.node) || !admitted(&snapshot, backup)
                        })
                    {
                        return Err(promotion_refused());
                    }
                    let next = snapshot
                        .epoch
                        .value()
                        .checked_add(1)
                        .ok_or_else(promotion_refused)?;
                    Ok((
                        PartitionPromotion {
                            partition,
                            old_epoch: snapshot.epoch,
                            new_epoch: ClusterEpoch::new(next),
                            old_owner,
                            new_owner: self.local.clone(),
                            backups,
                            required,
                            wave: None,
                        },
                        false,
                    ))
                })
                .map_err(|_| promotion_refused())??
        };
        let (plan, already_active) = plan;
        if already_active {
            return Ok(plan);
        }
        let propose = || raft.propose_value_promotion(plan.clone());
        #[cfg(feature = "od7-read-trace")]
        let propose =
            || hydracache_cluster_raft::od7_epoch_trace::with_origin("manual_promote", propose);
        propose()?;
        timeout_at(deadline, async {
            let _ =
                send_raft_messages_with_diagnostics(transport, raft.take_outbound_messages(), None)
                    .await;
            loop {
                let snapshot = raft.partition_snapshot().ok_or_else(promotion_unknown)?;
                if snapshot.value_promotions.get(&partition) == Some(&plan) {
                    return Ok(plan);
                }
                if snapshot.epoch != plan.old_epoch {
                    return Err(promotion_unknown());
                }
                sleep(Duration::from_millis(5)).await;
            }
        })
        .await
        .map_err(|_| promotion_unknown())?
    }
}

fn admitted(snapshot: &RaftPartitionSnapshot, identity: &PartitionMember) -> bool {
    snapshot
        .members
        .iter()
        .any(|member| member.node_id == identity.node && member.generation == identity.generation)
}

fn promotion_refused() -> CacheError {
    CacheError::Backend("W10e promotion refused before proposal".into())
}

fn promotion_unknown() -> CacheError {
    CacheError::Backend("W10e promotion has no confirmed result".into())
}

fn replica_rejected() -> CacheError {
    CacheError::Backend("W10c replica apply refused".into())
}

pub struct JournalReadLane<'a> {
    replica: &'a ValueReplica,
    _guard: storage_lane::Guard<'a>,
    #[cfg(feature = "od7-read-trace")]
    deadline: Option<Instant>,
    invocation: OwnerReadRoute,
    scope: (&'a str, &'a Namespace),
    proof: Option<(OwnerReadProgress, JournalView, Option<PartitionValuePrefix>)>,
}

impl OwnerReadLane for JournalReadLane<'_> {
    fn progress(&self) -> OwnerReadProgress {
        self.proof
            .as_ref()
            .expect("W10c lane requires a Raft proof")
            .0
    }

    fn prove_prefix(
        &mut self,
        snapshot: &RaftPartitionSnapshot,
    ) -> Result<OwnerReadProgress, ClientErrorEnvelope> {
        if !self.replica.roster_compatible(snapshot) {
            return Err(unavailable());
        }
        let required = snapshot
            .value_prefixes
            .get(&self.invocation.partition)
            .copied();
        let meta = self
            .replica
            .journal
            .view(self.invocation.partition)
            .map_err(|_| unavailable())?;
        #[cfg(feature = "od7-read-trace")]
        let (meta, stale) = od7_lane_extension::sample_for_read(
            self.invocation.partition,
            snapshot,
            required,
            meta,
        );
        if !meta.covers(required) {
            #[cfg(feature = "od7-read-trace")]
            if let Some((stale, required)) = stale {
                let (remaining_ns, sample_mono_ns) = self
                    .deadline
                    .map_or((0, 0), crate::imap_od7_lane_probe::deadline_sample);
                crate::hc2::od7_invocation_stage(
                    "h2_extension_journal_prefix_refused",
                    format_args!(
                        "{}\t{}\t{}\t{}\t{}\t{remaining_ns}\t{}\t{:02x?}\t{:02x?}\t{sample_mono_ns}",
                        self.invocation.partition.value(),
                        snapshot.term,
                        snapshot.epoch.value(),
                        stale.version,
                        required.version,
                        self.replica.store_lookups(),
                        stale.digest,
                        required.digest,
                    ),
                );
            }
            return Err(unavailable());
        }
        let version = required.map_or(0, |prefix| prefix.version);
        let progress = OwnerReadProgress {
            namespace_generation: self.invocation.namespace_generation,
            epoch: snapshot.epoch,
            applied_prefix: version,
            required_prefix: version,
        };
        self.proof = Some((progress, meta, required));
        Ok(progress)
    }

    fn lookup(&self, key: &StructuredKey) -> ClientBackendOutcome {
        let (live, _) = self.read_live(key)?;
        Ok(ClientResponse::Value {
            value: live
                .as_ref()
                .and_then(StoredEntry::value)
                .map(<[u8]>::to_vec),
        })
    }

    fn lookup_ttl(&self, key: &StructuredKey) -> ClientBackendOutcome {
        let (live, remaining) = self.read_live(key)?;
        Ok(ClientResponse::Ttl {
            state: match (live, remaining) {
                (None, _) => TtlState::Missing,
                (Some(_), Some(ttl_ms)) => TtlState::ExpiresIn { ttl_ms },
                (Some(_), None) => TtlState::Persistent,
            },
        })
    }
}

impl JournalReadLane<'_> {
    fn read_live(
        &self,
        key: &StructuredKey,
    ) -> Result<(Option<StoredEntry>, Option<u64>), ClientErrorEnvelope> {
        let (_, storage_key) = self
            .replica
            .scope
            .route_key(self.scope.0, self.scope.1, key)
            .ok_or_else(unavailable)?;
        let (_, meta, required) = self.proof.as_ref().ok_or_else(unavailable)?;
        self.replica.lookups.fetch_add(1, Ordering::Relaxed);
        let entry = self
            .replica
            .journal
            .read_entry(self.invocation.partition, &storage_key, meta, *required)
            .map_err(|_| unavailable())?
            .filter(|entry| entry.value().is_some());
        let remaining = match entry.as_ref().and_then(|entry| entry.expires_not_before_ms) {
            Some(deadline) => {
                let (_, upper) = self.replica.time().ok_or_else(unavailable)?;
                // A timed read cannot expose a possibly expired record or
                // report absence before the fenced tombstone commits.
                Some(
                    deadline
                        .checked_sub(upper)
                        .filter(|remaining| *remaining > 0)
                        .ok_or_else(unavailable)?,
                )
            }
            None => None,
        };
        Ok((entry, remaining))
    }
}

impl ValueReplica {
    fn read_storage(&self, invocation: &ReadInvocation<'_>) -> Option<&storage_lane::Storage> {
        let (tenant, namespace, generation) = self.scope.identity();
        if tenant != invocation.tenant
            || namespace.as_str() != invocation.namespace
            || generation != invocation.namespace_generation
        {
            return None;
        }
        #[cfg(test)]
        self.read_hooks.before();
        Some(&self.lane(invocation.partition)?.storage)
    }

    fn journal_lane<'a>(
        &'a self,
        invocation: &ReadInvocation<'_>,
        guard: storage_lane::Guard<'a>,
    ) -> JournalReadLane<'a> {
        #[cfg(test)]
        self.read_hooks.after();
        let (tenant, namespace, _) = self.scope.identity();
        JournalReadLane {
            replica: self,
            _guard: guard,
            #[cfg(feature = "od7-read-trace")]
            deadline: None,
            invocation: OwnerReadRoute {
                namespace_generation: invocation.namespace_generation,
                partition: invocation.partition,
            },
            scope: (tenant, namespace),
            proof: None,
        }
    }
}

impl OwnerReadValues for Arc<ValueReplica> {
    type Lane<'a> = JournalReadLane<'a>;

    fn route(
        &self,
        tenant: &str,
        namespace: &Namespace,
        key: &StructuredKey,
    ) -> Option<OwnerReadRoute> {
        self.scope
            .route_key(tenant, namespace, key)
            .map(|(route, _)| route)
    }

    fn try_lock_lane(&self, invocation: &ReadInvocation<'_>) -> Option<Self::Lane<'_>> {
        let lock = self.read_storage(invocation)?.try_lock();
        #[cfg(feature = "od7-read-trace")]
        od7_lane_extension::observe_ttl_lock(invocation.partition, lock.is_ok());
        let guard = lock.ok()?;
        Some(self.journal_lane(invocation, guard))
    }

    async fn acquire_lane<'a>(
        &'a self,
        invocation: &ReadInvocation<'_>,
        deadline: Instant,
    ) -> Option<Self::Lane<'a>> {
        let guard = self
            .read_storage(invocation)?
            .acquire(deadline)
            .await
            .ok()?;
        #[cfg(feature = "od7-read-trace")]
        crate::imap_od7_lane_probe::barrier("h2_read_acquired")
            .await
            .ok()?;
        let lane = self.journal_lane(invocation, guard);
        #[cfg(feature = "od7-read-trace")]
        let lane = {
            let mut lane = lane;
            lane.deadline = Some(deadline);
            lane
        };
        Some(lane)
    }
}

pub(crate) struct ValueBackend<S: RaftLogStore> {
    pub(crate) raft: Arc<RaftMetadataRuntime<S>>,
    pub(crate) raft_transport: Arc<dyn RaftMessageSink>,
    pub(crate) value_transport: Option<Arc<dyn ReplicaTransport>>,
    pub(crate) replica: Arc<ValueReplica>,
    pub(crate) read: RaftOwnerReadBackend<S, Arc<ValueReplica>>,
}

impl<S: RaftLogStore> fmt::Debug for ValueBackend<S> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("ValueBackend")
            .field("local", &self.replica.local)
            .finish_non_exhaustive()
    }
}

impl<S: RaftLogStore + 'static> ClientDataBackend for ValueBackend<S> {
    fn execute<'a>(&'a self, request: VerifiedClientRequest<'a>) -> ClientBackendFuture<'a> {
        if matches!(
            request.envelope().request,
            ClientRequest::Get { .. } | ClientRequest::GetTtl { .. }
        ) {
            self.read.execute(request)
        } else {
            Box::pin(self.write(request))
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct AppliedVersion {
    pub epoch: ClusterEpoch,
    pub version: u64,
}

impl From<PartitionValuePrefix> for AppliedVersion {
    fn from(prefix: PartitionValuePrefix) -> Self {
        Self {
            epoch: prefix.epoch,
            version: prefix.version,
        }
    }
}

pub(crate) type AppliedOutcome = (ClientResponse, Option<AppliedVersion>);

type RefreshRoute<'a> =
    &'a (dyn Fn(&RaftPartitionSnapshot, Option<u64>) -> Option<ClusterEpoch> + Send + Sync);

struct WriteInput<'a> {
    partition: PartitionId,
    key: String,
    identity: Option<String>,
    fingerprint: [u8; 32],
    operation: WriteOp<'a>,
    routed_epoch: Option<ClusterEpoch>,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum PrepareStage {
    Initial,
    ReauthorizedInitial,
    Successor,
}

#[derive(PartialEq, Eq)]
struct PromotionWriteCut {
    epoch: ClusterEpoch,
    prefix: Option<PartitionValuePrefix>,
    backups: Vec<PartitionMember>,
}

struct InstalledWrite<'a> {
    mutation: Mutation,
    prefix: PartitionValuePrefix,
    prior: Option<PartitionValuePrefix>,
    cut: Option<PromotionWriteCut>,
    pending: PendingFlush<'a>,
    reused_pending: bool,
}

impl PromotionWriteCut {
    fn from_snapshot(snapshot: &RaftPartitionSnapshot, partition: PartitionId) -> Option<Self> {
        let (_, backups) = snapshot.value_assignment(partition)?;
        Some(Self {
            epoch: snapshot.epoch,
            prefix: snapshot.value_prefixes.get(&partition).copied(),
            backups,
        })
    }
}

fn new_identity(identity: Option<&str>, epoch: ClusterEpoch, promotion_started: bool) -> bool {
    match identity {
        None => true,
        Some(identity) if identity.starts_with("w10e:") => {
            issued_identity_epoch(identity) == Some(epoch.value())
        }
        Some(_) => !promotion_started,
    }
}

impl<S: RaftLogStore> ValueBackend<S> {
    async fn authenticated_replica_view(
        &self,
        deadline: Instant,
    ) -> Option<(
        RaftPartitionSnapshot,
        std::collections::BTreeSet<hydracache::ClusterNodeId>,
    )> {
        let control = self.replica.operations.as_ref()?;
        let transport = self.value_transport.as_ref()?;
        let deadline = deadline.min(Instant::now() + Duration::from_millis(650));
        let proof = request_read_index(&self.raft, &self.raft_transport, deadline)
            .await
            .ok()?;
        let snapshot = proof.with_snapshot(|snapshot, _| snapshot).ok()?;
        if !admitted(&snapshot, &self.replica.local) {
            return None;
        }
        let mut reachable = std::collections::BTreeSet::from([self.replica.local.node.clone()]);
        if snapshot.members.len() <= crate::imap_ops::MAX_VALUE_MEMBERS {
            let peers: Vec<_> = snapshot
                .members
                .iter()
                .filter(|member| member.node_id != self.replica.local.node)
                .map(|member| {
                    self.replica.candidate_probe(
                        PartitionMember {
                            node: member.node_id.clone(),
                            generation: member.generation,
                        },
                        snapshot.epoch,
                    )
                })
                .collect();
            let to_prove: Vec<_> = peers
                .iter()
                .filter(|probe| !control.proves_member(&probe.candidate))
                .cloned()
                .map(|mut probe| {
                    probe.wire_generation = Some(crate::imap_ops::VALUE_WIRE_GENERATION);
                    probe
                })
                .collect();
            control.record_compatible(
                &snapshot,
                probe_operational_members(transport, to_prove, deadline).await,
            );
            if self.replica.roster_compatible(&snapshot) {
                reachable.extend(
                    probe_operational_members(transport, peers, deadline)
                        .await
                        .into_iter()
                        .map(|member| member.node),
                );
            }
        }
        self.raft
            .with_applied_partition_snapshot(|current| {
                (current.epoch == snapshot.epoch && current.term == snapshot.term)
                    .then_some((current, reachable))
            })
            .flatten()
    }

    pub(crate) async fn observe_operational_health(
        &self,
    ) -> Option<crate::imap_ops::HealthObservation> {
        let (snapshot, reachable) = self
            .authenticated_replica_view(Instant::now() + Duration::from_millis(650))
            .await?;
        Some(self.replica.operational_observation(snapshot, &reachable))
    }

    pub(crate) async fn evacuate(&self, timeout: Duration) -> bool {
        let Some(ops) = &self.replica.operations else {
            return true;
        };
        let Some(transport) = self.value_transport.as_deref() else {
            return false;
        };
        let _observation = ops.observe_evacuation();
        let started = Instant::now();
        let deadline = started + timeout;
        let local = &self.replica.local;
        let drained = std::collections::BTreeSet::from([local.node.clone()]);
        timeout_at(deadline, async {
            let mut report_after = Instant::now();
            loop {
                let inflight = ops.inflight();
                let view = if inflight == 0 {
                    self.authenticated_replica_view(deadline).await
                } else {
                    None
                };
                if Instant::now() >= report_after {
                    let wave = view
                        .as_ref()
                        .and_then(|(snapshot, _)| snapshot.primary_rebalance.as_ref());
                    eprintln!(
                        "HYDRACACHE_IMAP_EVACUATION elapsed_ms={} inflight={inflight} epoch={:?} reachable={:?} wave={:?} completed={:?} tasks={:?} head_partition={:?}",
                        started.elapsed().as_millis(),
                        view.as_ref().map(|(snapshot, _)| snapshot.epoch.value()),
                        view.as_ref().map(|(_, reachable)| reachable.len()),
                        wave.map(|wave| wave.id.value()),
                        wave.map(|wave| wave.completed),
                        wave.map(|wave| wave.tasks.len()),
                        wave.and_then(|wave| wave.head()).map(|task| task.partition.value()),
                    );
                    report_after = Instant::now() + Duration::from_secs(5);
                }
                if let Some((snapshot, reachable)) = view.filter(|(_, reachable)| {
                    reachable.len().saturating_sub(1) >= ops.config.minimum_ready_members
                }) {
                    let (owned, clear) = self.replica.departure_progress(&snapshot, &reachable);
                    // A remote owner can still certify a write after our backup permit
                    // was released. Wait for that certificate or its epoch fence before
                    // trusting a view that had no certified value for the partition.
                    if clear && ops.backup_acks_settled(&snapshot) {
                        return true;
                    }
                    if !owned.is_empty() {
                        let health = RebalanceHealth {
                            failed: snapshot
                                .members
                                .iter()
                                .filter(|member| !reachable.contains(&member.node_id))
                                .map(|member| member.node_id.clone())
                                .collect(),
                            suspect: Default::default(),
                        };
                        let proposal = self
                            .replica
                            .plan_primary_drain(
                                &self.raft,
                                &self.raft_transport,
                                transport,
                                RebalanceRequest {
                                    partitions: &owned,
                                    drained: &drained,
                                    health: &health,
                                },
                            );
                        #[cfg(feature = "od7-read-trace")]
                        let proposal = hydracache_cluster_raft::od7_epoch_trace::in_path("evacuation", proposal);
                        let _ = proposal.await;
                    }
                }
                sleep(Duration::from_millis(100)).await;
            }
        })
        .await
        .unwrap_or(false)
    }
    pub(crate) fn event_scope(&self) -> [u8; 32] {
        self.replica.repair_scope()
    }

    pub(crate) fn listener_view(&self) -> Option<ListenerView> {
        let snapshot = self.raft.partition_snapshot()?;
        let topology = PartitionTopology::from_snapshot(
            snapshot,
            D2_PARTITION_COUNT,
            self.replica.replication,
        )
        .ok()?;
        let snapshot = topology.snapshot();
        Some(ListenerView {
            epoch: snapshot.epoch,
            partitions: snapshot
                .value_prefixes
                .iter()
                .map(|(&partition, prefix)| {
                    let owner = topology
                        .placement(partition)
                        .ok()
                        .map(|placement| placement.primary);
                    (partition, (owner, prefix.version))
                })
                .collect(),
        })
    }

    pub(crate) async fn event_page(
        &self,
        peer: &str,
        epoch: u64,
        request: &EventPoll,
    ) -> CacheResult<EventPage> {
        let reject = || repair_error("event poll scope, placement or authority changed");
        if request.event_schema != EVENT_SCHEMA
            || request.epoch.value() != epoch
            || request.source.node.as_str() != peer
            || &request.target != self.replica.local_member()
            || request.scope != self.replica.repair_scope()
            || request.cursors.is_empty()
            || request.cursors.len() > MAX_EVENT_PAGE
            || request.key_prefix.len() > MAX_PREFIX_BYTES
        {
            return Err(reject());
        }
        let proof = request_read_index(
            &self.raft,
            &self.raft_transport,
            Instant::now() + Duration::from_millis(500),
        )
        .await
        .map_err(|_| reject())?;
        let snapshot = proof
            .with_snapshot(|snapshot, _| snapshot)
            .map_err(|_| reject())?;
        if snapshot.epoch != request.epoch || !admitted(&snapshot, &request.source) {
            return Err(reject());
        }
        let topology = PartitionTopology::from_snapshot(
            snapshot,
            D2_PARTITION_COUNT,
            self.replica.replication,
        )
        .map_err(|_| reject())?;
        let mut seen = std::collections::BTreeSet::new();
        let mut progress = Vec::new();
        let budget = (MAX_EVENT_PAGE / request.cursors.len()) as u64;
        for cursor in &request.cursors {
            if !seen.insert(cursor.partition)
                || !topology
                    .placement(cursor.partition)
                    .is_ok_and(|placement| placement.primary == request.target)
            {
                return Err(reject());
            }
            if let Some(required) = topology
                .snapshot()
                .value_prefixes
                .get(&cursor.partition)
                .copied()
            {
                if let Some(page) = self
                    .replica
                    .event_progress(*cursor, required, request, budget)?
                {
                    progress.push(page);
                }
            }
        }
        Ok(EventPage {
            fingerprint: hash(request),
            progress,
        })
    }

    async fn write(&self, request: VerifiedClientRequest<'_>) -> ClientBackendOutcome {
        let envelope = request.envelope();
        let now = Instant::now();
        let relative = envelope
            .deadline_ms
            .map(Duration::from_millis)
            .unwrap_or(WRITE_WAIT);
        let deadline = request
            .transport_deadline()
            .unwrap_or(now + relative.min(WRITE_WAIT));
        self.write_at_proven(
            request.identity().tenant(),
            envelope,
            request.limits().max_value_bytes,
            deadline,
            None,
        )
        .await
        .map(|(response, _)| response)
    }

    pub(crate) async fn write_at_proven(
        &self,
        tenant: &str,
        envelope: &ClientRequestEnvelope,
        max_value_bytes: usize,
        deadline: Instant,
        routed_epoch: Option<ClusterEpoch>,
    ) -> Result<AppliedOutcome, ClientErrorEnvelope> {
        self.write_at_proven_with_reply_deadline(
            tenant,
            envelope,
            max_value_bytes,
            deadline,
            routed_epoch,
            WriteReplyDeadline::StrictForAnonymousPut,
        )
        .await
    }

    pub(crate) async fn write_at_proven_with_reply_deadline(
        &self,
        tenant: &str,
        envelope: &ClientRequestEnvelope,
        max_value_bytes: usize,
        deadline: Instant,
        routed_epoch: Option<ClusterEpoch>,
        reply_deadline: WriteReplyDeadline,
    ) -> Result<AppliedOutcome, ClientErrorEnvelope> {
        let (input, deadline) =
            self.write_input(tenant, envelope, max_value_bytes, routed_epoch, deadline)?;
        self.write_to(input, deadline, reply_deadline, None, PutRoute::Unobserved)
            .await
    }

    pub(crate) fn watch_put_route(
        &self,
        partition: PartitionId,
    ) -> Option<(Arc<RaftPartitionSnapshot>, Option<PutRouteWatch<'_, S>>)> {
        let (snapshot, watch, _) = self.watch_put_route_if(partition, |_, _| true)?;
        Some((snapshot, watch))
    }

    /// Capture the route and start observing its initial authority under the same Raft lock.
    pub(crate) fn watch_initial_put_route(
        &self,
        partition: PartitionId,
    ) -> Option<(
        Arc<RaftPartitionSnapshot>,
        Option<PutRouteWatch<'_, S>>,
        u64,
    )> {
        let (snapshot, guard, leader) = self.raft.watch_direct_put_route(
            partition,
            &self.replica.local,
            self.replica.replication.sync_backups,
        )?;
        let watch = self.route_watch(partition, &snapshot, guard);
        Some((snapshot, watch, leader))
    }

    pub(crate) fn watch_forwarded_put_route(
        &self,
        partition: PartitionId,
    ) -> Option<(Arc<RaftPartitionSnapshot>, Option<PutRouteWatch<'_, S>>)> {
        #[cfg(test)]
        if LEGACY_FORWARDED_WATCH.try_with(|_| ()).is_ok() {
            return self.watch_put_route(partition);
        }
        if !self.has_sync_backups() {
            return self.watch_put_route(partition);
        }
        let (snapshot, watch, _) = self.watch_initial_put_route(partition)?;
        Some((snapshot, watch))
    }

    pub(crate) fn has_sync_backups(&self) -> bool {
        self.replica.replication.sync_backups != 0
    }

    pub(crate) fn owner_only(&self) -> bool {
        self.replica.replication.replication_factor == 1
    }

    fn watch_put_route_if(
        &self,
        partition: PartitionId,
        ready: impl FnOnce(&RaftPartitionSnapshot, u64) -> bool,
    ) -> Option<(
        Arc<RaftPartitionSnapshot>,
        Option<PutRouteWatch<'_, S>>,
        u64,
    )> {
        let (snapshot, guard, leader) = self.raft.watch_put_with_leader_if(
            partition,
            &self.replica.local,
            self.replica.replication.sync_backups,
            ready,
        )?;
        let watch = self.route_watch(partition, &snapshot, guard);
        Some((snapshot, watch, leader))
    }

    fn route_watch<'a>(
        &self,
        partition: PartitionId,
        #[cfg_attr(not(feature = "od7-read-trace"), allow(unused_variables))]
        snapshot: &RaftPartitionSnapshot,
        guard: Option<hydracache_cluster_raft::RaftPutWatch<'a, S>>,
    ) -> Option<PutRouteWatch<'a, S>> {
        guard.map(|guard| PutRouteWatch {
            guard,
            partition,
            scope: self.event_scope(),
            #[cfg(feature = "od7-read-trace")]
            epoch: snapshot.epoch,
        })
    }

    pub(crate) async fn write_at_forwarded_put<'a>(
        &'a self,
        tenant: &str,
        envelope: &'a ClientRequestEnvelope,
        max_value_bytes: usize,
        deadline: Instant,
        route: CheckedPutRoute<'a, S>,
        check: impl Fn(&RaftPartitionSnapshot, Option<u64>) -> Option<ClusterEpoch> + Send + Sync,
    ) -> Result<AppliedOutcome, ClientErrorEnvelope> {
        let input = self.write_input(
            tenant,
            envelope,
            max_value_bytes,
            Some(route.epoch),
            deadline,
        );
        #[cfg(feature = "od7-read-trace")]
        let input = input.inspect_err(|error| {
            let reason = if error.code == ClientErrorCode::TooLarge {
                "write_input_too_large"
            } else {
                "write_input_invalid"
            };
            crate::hc2::m3_reply::record_admission_refusal(route.epoch, reason);
        });
        let (input, deadline) = input?;
        if input.identity.is_some() || !matches!(input.operation, WriteOp::Put(_, None)) {
            #[cfg(feature = "od7-read-trace")]
            crate::hc2::m3_reply::record_admission_refusal(route.epoch, "write_input_invalid");
            return Err(before_apply());
        }
        self.write_to(
            input,
            deadline,
            WriteReplyDeadline::StrictForAnonymousPut,
            None,
            PutRoute::Forwarded {
                watch: route.watch,
                check: &check,
            },
        )
        .await
    }

    pub(crate) async fn write_at_direct_route<'a>(
        &'a self,
        tenant: &str,
        envelope: &'a ClientRequestEnvelope,
        max_value_bytes: usize,
        deadline: Instant,
        route: CheckedPutRoute<'a, S>,
        refresh: impl Fn(&RaftPartitionSnapshot, Option<u64>) -> Option<ClusterEpoch> + Send + Sync,
    ) -> Result<AppliedOutcome, ClientErrorEnvelope> {
        let (input, deadline) = self.write_input(
            tenant,
            envelope,
            max_value_bytes,
            Some(route.epoch),
            deadline,
        )?;
        if input.identity.is_some() || !matches!(input.operation, WriteOp::Put(_, None)) {
            return Err(before_apply());
        }
        self.write_to(
            input,
            deadline,
            WriteReplyDeadline::StrictForAnonymousPut,
            Some(&refresh),
            PutRoute::Observed(route.watch),
        )
        .await
    }

    fn write_input<'a>(
        &self,
        tenant: &str,
        envelope: &'a ClientRequestEnvelope,
        max_value_bytes: usize,
        routed_epoch: Option<ClusterEpoch>,
        deadline: Instant,
    ) -> Result<(WriteInput<'a>, Instant), ClientErrorEnvelope> {
        let (ns, key, operation) = WriteOp::request(&envelope.request)
            .ok_or_else(|| write_error(false, "unsupported W10d mutation or consistency"))?;
        let (route, key) = self
            .replica
            .scope
            .route_key(tenant, ns, key)
            .ok_or_else(|| write_error(false, "value scope unavailable"))?;
        if key.len() > MAX_KEY_HEX_BYTES
            || !operation.fits(MAX_VALUE_BYTES.min(max_value_bytes))
            || envelope
                .idempotency_key
                .as_ref()
                .is_some_and(|id| id.is_empty() || id.len() > MAX_ID_BYTES)
        {
            return Err(ClientErrorEnvelope::new(
                ClientErrorCode::TooLarge,
                false,
                "mutation exceeds W10d limits",
            ));
        }
        let deadline = deadline.min(Instant::now() + WRITE_WAIT);
        Ok((
            WriteInput {
                partition: route.partition,
                key,
                identity: envelope.idempotency_key.clone(),
                fingerprint: hash(&envelope.request),
                operation,
                routed_epoch,
            },
            deadline,
        ))
    }

    #[cfg(not(feature = "od7-read-trace"))]
    fn write_to<'a>(
        &'a self,
        input: WriteInput<'a>,
        deadline: Instant,
        reply_deadline: WriteReplyDeadline,
        refresh: Option<RefreshRoute<'a>>,
        route: PutRoute<'a, S>,
    ) -> impl std::future::Future<Output = Result<AppliedOutcome, ClientErrorEnvelope>> + 'a {
        self.write_inner(input, deadline, reply_deadline, refresh, route)
    }

    #[cfg(feature = "od7-read-trace")]
    async fn write_to<'a>(
        &'a self,
        input: WriteInput<'a>,
        deadline: Instant,
        reply_deadline: WriteReplyDeadline,
        refresh: Option<RefreshRoute<'a>>,
        route: PutRoute<'a, S>,
    ) -> Result<AppliedOutcome, ClientErrorEnvelope> {
        let mut trace =
            if input.identity.is_none() && matches!(input.operation, WriteOp::Put(_, None)) {
                put_path::Trace::start(deadline, input.routed_epoch)
            } else {
                None
            };
        let result = self
            .write_inner(
                input,
                deadline,
                reply_deadline,
                refresh,
                route,
                trace.as_mut(),
            )
            .await;
        if let Some(trace) = &mut trace {
            #[cfg(test)]
            if put_path::DELAY_COMPLETION
                .try_with(|delay| *delay)
                .unwrap_or(false)
            {
                tokio::time::sleep_until(deadline).await;
            }
            trace.finish(&result);
        }
        result
    }

    async fn write_inner<'a>(
        &'a self,
        input: WriteInput<'a>,
        deadline: Instant,
        reply_deadline: WriteReplyDeadline,
        refresh: Option<RefreshRoute<'a>>,
        route: PutRoute<'a, S>,
        #[cfg(feature = "od7-read-trace")] mut trace: Option<&mut put_path::Trace>,
    ) -> Result<AppliedOutcome, ClientErrorEnvelope> {
        put_path!(trace, "owner", "entered");
        #[cfg(feature = "od7-read-trace")]
        if let (
            Some(trace),
            PutRoute::Observed(Some(watch))
            | PutRoute::Forwarded {
                watch: Some(watch), ..
            },
        ) = (trace.as_deref_mut(), &route)
        {
            trace.track_watch(watch.guard.observation());
        }
        let forwarded_check = match &route {
            PutRoute::Forwarded { check, .. } => Some(*check),
            _ => None,
        };
        #[cfg(feature = "od7-read-trace")]
        crate::imap_od7_lane_probe::deadline("h2_write_effective_deadline", deadline);
        #[cfg(test)]
        pause_put_route(false).await;
        let _write = self.replica.writes.try_acquire().map_err(|_| {
            put_path!(trace, "owner", "write_busy");
            before_apply()
        })?;
        let lane = self.replica.lane(input.partition).ok_or_else(|| {
            put_path!(trace, "owner", "partition_missing");
            before_apply()
        })?;
        let _partition = lane.writer.try_acquire().map_err(|_| {
            put_path!(trace, "owner", "partition_busy");
            before_apply()
        })?;
        put_path!(trace, "read_index", "started");
        let anonymous_put =
            input.identity.is_none() && matches!(input.operation, WriteOp::Put(_, None));
        let strict_reply =
            anonymous_put && reply_deadline == WriteReplyDeadline::StrictForAnonymousPut;
        #[cfg(all(test, feature = "od7-read-trace"))]
        let observe_reply = tests::epoch_reply::probe::armed() && anonymous_put;
        // An internal call bound only to a supplied epoch cannot reauthorize that route.
        let direct = refresh.is_some()
            || (input.routed_epoch.is_none() && matches!(route, PutRoute::Unobserved));
        let mut watch = match route {
            PutRoute::Observed(watch) | PutRoute::Forwarded { watch, .. } if strict_reply => watch,
            PutRoute::Unobserved if strict_reply => {
                let watch = self
                    .watch_put_route(input.partition)
                    .and_then(|(_, watch)| watch);
                #[cfg(feature = "od7-read-trace")]
                if let (Some(trace), Some(watch)) = (trace.as_deref_mut(), &watch) {
                    trace.track_watch(watch.guard.observation());
                }
                watch
            }
            _ => None,
        };
        #[cfg(all(test, feature = "od7-read-trace"))]
        if observe_reply {
            watch = None;
        }
        let forwarded_initial = forwarded_check.is_some()
            && watch
                .as_ref()
                .is_some_and(|watch| watch.guard.allows_initial_wait());
        let initial_check = if forwarded_initial {
            forwarded_check
        } else {
            refresh
        };
        // Both the retry loop and fence re-entry draw from the invocation's budgets.
        let mut initial_issues = forwarded_initial.then_some(8);
        let mut readiness_retries = forwarded_initial.then_some([2; 2]);
        let wait_for_proposal = matches!(input.operation, WriteOp::Put(..));
        #[cfg(feature = "od7-read-trace")]
        if let (Some(trace), Some(_)) = (trace.as_deref_mut(), refresh) {
            trace.direct_route(input.routed_epoch.ok_or_else(before_apply)?.value());
        }
        let mut input = Some(input);
        let mut renewed = false;
        let mut initial_refresh = None;
        let mut after_predecessor: Option<(RaftReadIndexProof<'_, S>, _)> = None;
        let mut completed: Option<Box<pending::Predecessor>> = None;
        let mut observed_predecessor_route = false;
        let mut recheck_route = false;
        let mut initial_reauthorized = false;
        #[cfg(feature = "od7-read-trace")]
        let mut fence_checks;
        let (
            mut prefix,
            mut mutation,
            prior,
            mut cut,
            mut outcome,
            fence,
            reused_pending,
            mut authority,
            watching_install,
        ) = loop {
            let (proof, ready) = if let Some(next) = after_predecessor.take() {
                #[cfg(feature = "od7-read-trace")]
                {
                    fence_checks = trace.as_deref_mut().map(|trace| {
                        let checks = next.0.trace_fence_checks();
                        trace.track_fence(checks.clone());
                        checks
                    });
                }
                next
            } else {
                let current_input = input.as_mut().expect("unprepared PUT input");
                #[cfg(feature = "od7-read-trace")]
                let mut authority_waits = Vec::new();
                let result = if let Some(check) = initial_check {
                    let epoch = current_input.routed_epoch.ok_or_else(before_apply)?;
                    crate::imap_owner_read::request_initial_put_read_index(
                        &self.raft,
                        &self.raft_transport,
                        deadline,
                        initial_refresh.take().map_or_else(
                            || {
                                let guard = watch.as_ref().map(|watch| &watch.guard);
                                if let Some(guard) =
                                    guard.filter(|guard| guard.allows_initial_wait())
                                {
                                    crate::imap_owner_read::InitialPutRead::Observed(guard)
                                } else {
                                    crate::imap_owner_read::InitialPutRead::First(epoch, guard)
                                }
                            },
                            crate::imap_owner_read::InitialPutRead::Refresh,
                        ),
                        initial_issues.as_mut(),
                        |expected, leader, epoch_changed| {
                            if forwarded_initial {
                                return false;
                            }
                            let Some(view) = self.raft.partition_snapshot() else {
                                return false;
                            };
                            if view.epoch != expected
                                || check(&view, Some(leader)) != Some(expected)
                            {
                                return false;
                            }
                            if epoch_changed {
                                if renewed {
                                    return false;
                                }
                                renewed = true;
                                current_input.routed_epoch = Some(expected);
                            }
                            initial_reauthorized = true;
                            true
                        },
                        |view| check(view, None) == Some(view.epoch),
                        #[cfg(feature = "od7-read-trace")]
                        (
                            |permit: &hydracache_cluster_raft::RaftReadIndexRefresh<'_, S>| {
                                if let Some(trace) = trace.as_deref_mut() {
                                    trace.read_index_refreshed(permit);
                                }
                            },
                            &mut authority_waits,
                        ),
                    )
                    .await
                } else {
                    #[cfg(feature = "od7-read-trace")]
                    if anonymous_put {
                        request_owner_put_read_index(&self.raft, &self.raft_transport, deadline)
                            .await
                    } else {
                        request_read_index(&self.raft, &self.raft_transport, deadline).await
                    }
                    #[cfg(not(feature = "od7-read-trace"))]
                    request_read_index(&self.raft, &self.raft_transport, deadline).await
                };
                #[cfg(feature = "od7-read-trace")]
                if !authority_waits.is_empty() {
                    if let Some(trace) = trace.as_deref_mut() {
                        trace.initial_authority_waits(authority_waits);
                    }
                }
                #[cfg(feature = "od7-read-trace")]
                let result = result.inspect_err(|error| {
                    put_path!(
                        trace,
                        "read_index",
                        if initial_check.is_some()
                            && error.code == ClientErrorCode::DeadlineExceeded
                        {
                            "deadline_expired"
                        } else {
                            "refused"
                        }
                    );
                });
                let proof = result?;
                #[cfg(feature = "od7-read-trace")]
                {
                    fence_checks = trace.as_deref_mut().map(|trace| {
                        if proof.is_observed_initial() {
                            trace.observed_initial_context(proof.trace_context());
                        }
                        trace.read_index_completed(proof.trace_authority(), proof.trace_context());
                        let checks = proof.trace_fence_checks();
                        trace.track_fence(checks.clone());
                        checks
                    });
                }
                put_path!(trace, "readiness", "started");
                let ready = self
                    .ready_to_write(
                        lane,
                        current_input,
                        watch
                            .as_ref()
                            .filter(|_| {
                                strict_reply
                                    && (direct
                                        || (forwarded_initial && proof.is_observed_initial()))
                            })
                            .map(|watch| (&proof, watch, initial_check)),
                        readiness_retries.as_mut(),
                        deadline,
                        #[cfg(feature = "od7-read-trace")]
                        trace.as_deref_mut(),
                    )
                    .await;
                put_path!(trace, "readiness", "checked");
                #[cfg(test)]
                pause_put_route(true).await;
                #[cfg(feature = "od7-read-trace")]
                crate::imap_od7_lane_probe::barrier("h2_before_install")
                    .await
                    .map_err(|_| {
                        put_path!(trace, "prepare", "gate_refused");
                        before_apply()
                    })?;
                #[cfg(test)]
                let _ = CAPTURE_PUT_DEADLINE.try_with(|seen| {
                    assert!(strict_reply);
                    assert_eq!(*seen.get_or_init(|| deadline), deadline);
                });
                (proof, ready)
            };
            let _guard = lane.storage.try_lock().map_err(|_| {
                put_path!(trace, "prepare", "storage_busy");
                before_apply()
            })?;
            let leader = proof.leader_id();
            let term = proof.term();
            let observed_initial = proof.is_observed_initial();
            let reauthorize_initial = proof.reauthorizes_initial_route();
            let install = |snapshot: Arc<RaftPartitionSnapshot>, _| {
                let mut input = input.take().expect("fresh PUT input");
                put_path!(
                    trace,
                    "authority",
                    "accepted",
                    Some(put_path::stamp(&snapshot))
                );
                // PLAN-019 and a route update under the first proof share one allowance.
                let can_update_route = refresh.is_some()
                    && !observed_initial
                    && !renewed
                    && completed.is_none()
                    && input.routed_epoch.is_some_and(|epoch| {
                        epoch.value().checked_add(1) == Some(snapshot.epoch.value())
                    });
                let direct_reauthorization = refresh.is_some() && reauthorize_initial;
                let checked_route =
                    if direct_reauthorization || (completed.is_some() && recheck_route) {
                        refresh.and_then(|check| check(&snapshot, None))
                    } else {
                        (renewed || recheck_route || initial_reauthorized || can_update_route)
                            .then(|| refresh.and_then(|check| check(&snapshot, Some(leader))))
                            .flatten()
                    };
                // Forwarded PUTs revalidate the accepted epoch with forwarded_check,
                // including after finishing a predecessor without rearming the watch.
                if (refresh.is_some()
                    && (renewed || recheck_route)
                    && checked_route != input.routed_epoch)
                    || (initial_reauthorized && checked_route != Some(snapshot.epoch))
                    || (direct_reauthorization && checked_route != Some(snapshot.epoch))
                {
                    put_path!(
                        trace,
                        "prepare",
                        if renewed || initial_reauthorized {
                            "refreshed_route_refused"
                        } else {
                            "predecessor_route_refused"
                        }
                    );
                    return Err(before_apply());
                }
                let forwarded_reauthorization = forwarded_initial
                    && observed_initial
                    && reauthorize_initial
                    && completed.is_none();
                if forwarded_check.is_some_and(|check| {
                    check(&snapshot, None) != Some(snapshot.epoch)
                        || (input.routed_epoch != Some(snapshot.epoch)
                            && !forwarded_reauthorization)
                }) {
                    put_path!(trace, "prepare", "forwarded_route_refused");
                    return Err(before_apply());
                }
                let update_route = can_update_route && checked_route == Some(snapshot.epoch);
                if Instant::now() >= deadline {
                    put_path!(trace, "prepare", "deadline_expired");
                    return Err(before_apply());
                }
                if update_route
                    || ((direct_reauthorization || forwarded_reauthorization)
                        && input.routed_epoch != Some(snapshot.epoch))
                {
                    input.routed_epoch = Some(snapshot.epoch);
                    renewed = true;
                    put_path!(
                        trace,
                        "route",
                        "updated_under_proof",
                        Some(put_path::stamp(&snapshot))
                    );
                }
                if completed
                    .as_ref()
                    .is_some_and(|predecessor| !predecessor.certified(self, &snapshot, deadline))
                {
                    put_path!(trace, "prepare", "predecessor_uncertified");
                    return Err(before_apply());
                }
                self.prepare(
                    input,
                    &snapshot,
                    ready,
                    deadline,
                    if completed.is_some() {
                        PrepareStage::Successor
                    } else if reauthorize_initial {
                        PrepareStage::ReauthorizedInitial
                    } else {
                        PrepareStage::Initial
                    },
                    #[cfg(feature = "od7-read-trace")]
                    trace.as_deref_mut(),
                )
            };
            let installed_watch = watch
                .as_ref()
                .filter(|_| refresh.is_some() || forwarded_check.is_some());
            let prepared = if completed.is_none() || installed_watch.is_some() {
                proof
                    .with_initial_put_install(
                        installed_watch.map(|watch| &watch.guard),
                        install,
                        |prepared| {
                            #[cfg(test)]
                            if SKIP_INSTALL_REGISTRATION_FOR_TEST.try_with(|_| ()).is_ok() {
                                return None;
                            }
                            match prepared {
                                Ok(PreparedWrite::Write(installed, _))
                                    if !installed.reused_pending =>
                                {
                                    Some(installed.prefix)
                                }
                                _ => None,
                            }
                        },
                    )
                    .map_err(|(_, permit)| permit)
            } else {
                proof
                    .with_value_write_fence(install)
                    .map(|(result, fence)| ((result, false), fence))
                    .map_err(|_| None)
            };
            let ((prepared, watching_install), fence) = match prepared {
                Ok(result) => result,
                Err(permit) => {
                    #[cfg(feature = "od7-read-trace")]
                    let retry_cut = permit
                        .as_ref()
                        .and_then(|permit| permit.trace_fence_refusal());
                    put_path!(
                        trace,
                        "authority",
                        "refused",
                        retry_cut.map(|(_, stamp)| stamp).or_else(|| {
                            fence_checks
                                .as_ref()
                                .and_then(|checks| checks.last_refusal())
                        })
                    );
                    if let Some(permit) = permit {
                        #[cfg(feature = "od7-read-trace")]
                        if let Some(trace) = trace.as_deref_mut() {
                            trace.discard_initial_proof(
                                retry_cut.expect("refused initial fence").0,
                                &permit,
                            );
                        }
                        initial_refresh = Some(permit);
                        drop(_guard);
                        put_path!(trace, "read_index", "started");
                        continue;
                    }
                    return Err(before_apply());
                }
            };
            let (installed, outcome) = match prepared? {
                PreparedWrite::Answer(outcome) => {
                    put_path!(trace, "local_install", "no_install");
                    return Ok(outcome);
                }
                PreparedWrite::Write(installed, outcome) => (installed, outcome),
                PreparedWrite::Finish {
                    predecessor,
                    pending,
                    next,
                } => {
                    let rewatch =
                        direct && watch.as_ref().is_some_and(|watch| watch.guard.intact());
                    #[cfg(feature = "od7-read-trace")]
                    if let Some(trace) = trace.as_deref_mut() {
                        predecessor.trace_installation(trace);
                    }
                    pending.flush().map_err(|_| {
                        #[cfg(feature = "od7-read-trace")]
                        if let Some(trace) = trace.as_deref_mut() {
                            trace.installation_flush("failed");
                        }
                        put_path!(trace, "prepare", "predecessor_failed");
                        before_apply()
                    })?;
                    #[cfg(feature = "od7-read-trace")]
                    if let Some(trace) = trace.as_deref_mut() {
                        trace.installation_flush("durable");
                    }
                    self.replica.owner_applies.fetch_add(1, Ordering::Relaxed);
                    self.check_installed(&predecessor.mutation).map_err(|_| {
                        put_path!(trace, "prepare", "predecessor_failed");
                        before_apply()
                    })?;
                    drop(_guard);
                    // The successor must start a watch at its own certified prior.
                    watch = None;
                    let (proof, ready) = Box::pin(self.finish_before_next_write(
                        lane,
                        &predecessor,
                        fence,
                        &next,
                        deadline,
                        #[cfg(feature = "od7-read-trace")]
                        trace.as_deref_mut(),
                    ))
                    .await
                    .inspect_err(|_| {
                        put_path!(trace, "prepare", "predecessor_failed");
                    })?;
                    put_path!(trace, "prepare", "predecessor_finished");
                    if rewatch {
                        recheck_route = refresh.is_some();
                        let mut route_refused = false;
                        let (_, successor, _) = self
                            .watch_put_route_if(next.partition, |snapshot, current_leader| {
                                route_refused = refresh.is_some_and(|check| {
                                    check(snapshot, (!observed_initial).then_some(current_leader))
                                        != next.routed_epoch
                                });
                                !route_refused
                                    && snapshot.term == term
                                    && leader == current_leader
                                    && proof.leader_id() == current_leader
                                    && predecessor.certified(self, snapshot, deadline)
                            })
                            .ok_or_else(|| {
                                put_path!(
                                    trace,
                                    "prepare",
                                    if route_refused && renewed {
                                        "refreshed_route_refused"
                                    } else if route_refused {
                                        "predecessor_route_refused"
                                    } else {
                                        "predecessor_uncertified"
                                    }
                                );
                                before_apply()
                            })?;
                        watch = successor;
                        #[cfg(feature = "od7-read-trace")]
                        if let (Some(trace), Some(watch)) = (trace.as_deref_mut(), &watch) {
                            trace.track_watch(watch.guard.observation());
                        }
                    }
                    input = Some(next);
                    after_predecessor = Some((proof, ready));
                    completed = Some(predecessor);
                    observed_predecessor_route = observed_initial;
                    continue;
                }
            };
            #[cfg(feature = "od7-read-trace")]
            if let Some(trace) = trace.as_deref_mut() {
                trace.installed(
                    "write",
                    &installed.mutation,
                    installed.prefix,
                    installed.prior,
                );
            }
            if (reauthorize_initial || (observed_initial && !installed.mutation.backups.is_empty()))
                && !installed.reused_pending
                && !watching_install
            {
                put_path!(trace, "prepare", "watch_lost");
                return Err(ambiguous());
            }
            let InstalledWrite {
                mutation,
                prefix,
                prior,
                cut,
                pending,
                reused_pending,
            } = *installed;
            // The partition lane still protects the pending image. Raft can
            // process metadata and ReadIndex while this thread waits for disk.
            #[cfg(feature = "od7-read-trace")]
            {
                crate::imap_od7_lane_probe::prefix("h2_owner_pending", prefix, true);
                crate::imap_od7_lane_probe::barrier("h2_before_flush")
                    .await
                    .map_err(|_| {
                        put_path!(trace, "local_flush", "gate_refused");
                        ambiguous()
                    })?;
                crate::imap_od7_lane_probe::prefix("h2_owner_flush_start", prefix, true);
            }
            put_path!(trace, "local_flush", "started");
            pending.flush().map_err(|_| {
                #[cfg(feature = "od7-read-trace")]
                if let Some(trace) = trace.as_deref_mut() {
                    trace.installation_flush("failed");
                }
                put_path!(trace, "local_flush", "failed");
                ambiguous()
            })?;
            #[cfg(feature = "od7-read-trace")]
            if let Some(trace) = trace.as_deref_mut() {
                trace.installation_flush("durable");
            }
            put_path!(trace, "local_flush", "durable");
            #[cfg(feature = "od7-read-trace")]
            crate::imap_od7_lane_probe::prefix("h2_owner_durable", prefix, true);
            self.replica.owner_applies.fetch_add(1, Ordering::Relaxed);
            self.check_installed(&mutation).inspect_err(|_| {
                put_path!(trace, "local_authority", "image_unverified");
            })?;
            #[cfg(feature = "od7-read-trace")]
            let mut observed = None;
            let authority = fence.check_for_put(|snapshot| {
                #[cfg(feature = "od7-read-trace")]
                if trace.is_some() {
                    observed = Some(put_path::stamp(snapshot));
                }
                #[cfg(all(test, feature = "od7-read-trace"))]
                if REFUSE_INSTALLED_PUT_FOR_TEST.try_with(|_| ()).is_ok() {
                    return false;
                }
                forwarded_check.is_none_or(|check| check(snapshot, None) == Some(prefix.epoch))
                    && self.allows_installed(snapshot, &mutation, prior, cut.as_ref(), deadline)
            });
            put_path!(
                trace,
                "local_authority",
                if authority.is_ok() {
                    "accepted"
                } else {
                    "refused"
                },
                observed.or_else(|| fence_checks
                    .as_ref()
                    .and_then(|checks| checks.last_refusal()))
            );
            #[cfg(feature = "od7-read-trace")]
            if authority.is_err() {
                crate::imap_od7_lane_probe::deadline("h2_prepare_fenced", deadline);
            }
            break (
                prefix,
                mutation,
                prior,
                cut,
                outcome,
                fence,
                reused_pending,
                authority,
                watching_install,
            );
        };
        // The successor starts its own generation under the Raft fence. Its
        // generation zero can already belong to a different leader than the route.
        let refresh_at_fence =
            |snapshot: &RaftPartitionSnapshot, _| refresh.and_then(|check| check(snapshot, None));
        let refresh = refresh.map(|check| {
            if observed_predecessor_route {
                &refresh_at_fence as RefreshRoute<'_>
            } else {
                check
            }
        });
        let resumed = completed.is_some();
        drop(completed);
        watch = watch.filter(|watch| {
            #[cfg(feature = "od7-read-trace")]
            if reused_pending {
                if let Some(trace) = trace.as_deref_mut() {
                    trace.refuse_candidate("reused_pending");
                }
            }
            !reused_pending
                && watch.partition == prefix.partition
                && mutation.owner == self.replica.local
                && (!mutation.backups.is_empty() || watching_install)
                && watch.scope == self.event_scope()
        });
        #[cfg(test)]
        let _ = PUT_INSTALL_TEST_GATE.try_with(|revoke| revoke());
        if (watching_install || direct) && watch.as_ref().is_none_or(|watch| !watch.guard.intact())
        {
            #[cfg(feature = "od7-read-trace")]
            if let Some(trace) = trace
                .as_deref_mut()
                .filter(|_| watching_install || watch.is_some())
            {
                trace.refuse_candidate("revoked");
            }
            if watching_install {
                put_path!(trace, "continuation", "permit_refused");
                return Err(ambiguous());
            }
            // Legacy callers may use the original fence.
            watch = None;
        }
        // The forwarded route can only use the watch of its own fresh installation.
        let forwarded_installed = forwarded_check.is_some() && watching_install && watch.is_some();
        let continuation_allowed = (direct && watch.is_some()) || forwarded_installed;
        let observed_install =
            (refresh.is_some() && direct && watch.is_some()) || forwarded_installed;
        let installed_check = refresh.or(forwarded_check);
        let wire_version = mutation.wire_version();
        #[cfg(feature = "od7-read-trace")]
        let stage = move |name| {
            crate::hc2::od7_invocation_stage(
                name,
                format_args!("{}\t{}", prefix.partition.value(), prefix.version),
            )
        };
        #[cfg(feature = "od7-read-trace")]
        stage("value_local_flushed");
        let result = timeout_at(deadline, async {
            let mut configuration = fence.configuration_index();
            #[cfg(feature = "od7-read-trace")]
            if let Some(trace) = trace.as_deref_mut() {
                trace.replication(&mutation, prefix, prior, configuration);
            }
            let mut initial_fence = Some(fence);
            'attempt: loop {
                let continued = initial_fence.is_none();
                let fence = if let Some(fence) = initial_fence.take() {
                    fence
                } else {
                    let watch = watch.as_mut().ok_or_else(ambiguous)?;
                    let (next_fence, next_cut, replacement) =
                        Box::pin(self.continue_installed_put(
                            lane,
                            watch,
                            put_continuation::ContinuationImage {
                                mutation: &mutation,
                                prefix,
                                prior,
                                configuration,
                            },
                            installed_check,
                            deadline,
                            #[cfg(feature = "od7-read-trace")]
                            trace.as_deref_mut(),
                        ))
                        .await?;

                    #[cfg(feature = "od7-read-trace")]
                    if trace.is_some() {
                        fence_checks = Some(next_fence.trace_fence_checks());
                    }
                    cut = next_cut;
                    if let Some((replacement, certificate)) = replacement {
                        mutation = replacement;
                        prefix = certificate;
                        outcome.1 = Some(prefix.into());
                    }
                    authority = next_fence.check_for_put(|snapshot| {
                        forwarded_check
                            .is_none_or(|check| check(snapshot, None) == Some(prefix.epoch))
                            && self.allows_installed(
                                snapshot,
                                &mutation,
                                prior,
                                cut.as_ref(),
                                deadline,
                            )
                    });
                    put_path!(
                        trace,
                        "continuation",
                        if authority.is_ok() { "ready" } else { "fenced" }
                    );
                    next_fence
                };
                let proposal_configuration = fence.configuration_index();
                let mut submission_term = fence.term();
                let mut redelivery_retry = None;
                configuration = proposal_configuration;
                let retry_installed = |watch: &Option<PutRouteWatch<'_, S>>| {
                    observed_install
                        && watch.as_ref().is_some_and(|watch| {
                            fence.installed_authority_changed(&watch.guard, prefix, prior)
                        })
                };
                if let Err(reason) = authority {
                    if continuation_allowed
                        && (reason.permits_put_continuation()
                            || (!reason.precondition && !reason.behind && retry_installed(&watch)))
                    {
                        continue 'attempt;
                    }
                    return Err(ambiguous());
                }
                for (slot, target) in mutation.backups.iter().enumerate() {
                    if retry_installed(&watch) {
                        put_path!(trace, "continuation", "authority_changed");
                        continue 'attempt;
                    }
                    #[cfg(not(feature = "od7-read-trace"))]
                    let _ = slot;
                    loop {
                        if (resumed || continuation_allowed) && Instant::now() >= deadline {
                            put_path!(trace, "deadline", "expired");
                            return Err(ambiguous());
                        }
                        let transport = self.value_transport.as_ref().ok_or_else(|| {
                            put_path!(trace, "backup", "transport_missing");
                            ambiguous()
                        })?;
                        let observation = self
                            .replica
                            .operations
                            .as_ref()
                            .map(|ops| ops.replica_ack());
                        #[cfg(feature = "od7-read-trace")]
                        stage("value_backup_apply");
                        put_path!(trace, "backup", "started");
                        let ack = apply_exact_replica(
                            transport.as_ref(),
                            target,
                            &mutation,
                            prefix,
                            wire_version,
                            #[cfg(feature = "od7-read-trace")]
                            trace.as_deref_mut().map(|trace| {
                                trace.replica_apply(slot, target, prefix, wire_version)
                            }),
                        )
                        .await;
                        let confirmed = matches!(ack, ExactAck::Confirmed);
                        put_path!(
                            trace,
                            "backup",
                            match ack {
                                ExactAck::Confirmed => "confirmed",
                                ExactAck::Failed => "failed",
                                ExactAck::Mismatch | ExactAck::Decode => "mismatch",
                            }
                        );
                        #[cfg(feature = "od7-read-trace")]
                        if let Some(trace) = trace.as_deref_mut() {
                            trace.replica_apply_result(&ack);
                        }
                        if let Some(observation) = observation {
                            observation.confirmed(confirmed);
                        }
                        #[cfg(feature = "od7-read-trace")]
                        stage(if confirmed {
                            "value_backup_confirmed"
                        } else {
                            "value_backup_ambiguous"
                        });
                        if confirmed {
                            break;
                        }
                        let Some(watch) = watch.as_ref().filter(|_| continuation_allowed) else {
                            return Err(ambiguous());
                        };
                        if !matches!(ack, ExactAck::Failed) {
                            return Err(ambiguous());
                        }
                        let expected = ReplicaPrefix {
                            target: target.clone(),
                            epoch: prefix.epoch,
                            partition: prefix.partition,
                            required: prior,
                            wave: None,
                        };
                        let ready = |snapshot: &RaftPartitionSnapshot| {
                            watch.scope == self.event_scope()
                                && installed_check.is_none_or(|check| {
                                    let leader = (fence.authority_generation() == 0)
                                        .then_some(fence.leader_id());
                                    check(snapshot, leader) == Some(prefix.epoch)
                                })
                                && self.allows_installed(
                                    snapshot,
                                    &mutation,
                                    prior,
                                    cut.as_ref(),
                                    deadline,
                                )
                        };
                        #[cfg(feature = "od7-read-trace")]
                        if let Some(trace) = trace.as_deref_mut() {
                            trace.start_recovery(proposal_configuration, fence.trace_context());
                        }
                        let recovery = self
                            .wait_failed_backup(
                                lane,
                                &mutation,
                                expected,
                                || fence.check_replica_retry(&watch.guard, prefix, prior, ready),
                                deadline,
                                #[cfg(feature = "od7-read-trace")]
                                trace.as_deref_mut(),
                            )
                            .await;
                        if let Err(reason) = recovery {
                            if reason.permits_put_continuation()
                                || (!reason.precondition
                                    && !reason.behind
                                    && observed_install
                                    && fence.installed_authority_changed(
                                        &watch.guard,
                                        prefix,
                                        prior,
                                    ))
                            {
                                continue 'attempt;
                            }
                            return Err(ambiguous());
                        }
                    }
                    #[cfg(feature = "od7-read-trace")]
                    {
                        crate::imap_od7_lane_probe::prefix("h2_exact_ack", prefix, true);
                        crate::imap_od7_lane_probe::deadline("h2_ack_remaining", deadline);
                        let mut cancellation = crate::imap_od7_lane_probe::Cancellation::track(
                            "h2_post_ack_cancelled",
                            deadline,
                        );
                        let released = crate::imap_od7_lane_probe::barrier("h2_after_ack").await;
                        cancellation.complete();
                        released.map_err(|_| {
                            put_path!(trace, "backup", "gate_refused");
                            ambiguous()
                        })?;
                    }
                }
                put_path!(trace, "proposal", "started");
                #[cfg(feature = "od7-read-trace")]
                stage("value_prefix_proposal");
                #[cfg(feature = "od7-read-trace")]
                crate::imap_od7_lane_probe::deadline("h2_proposal_remaining", deadline);
                #[cfg(all(test, feature = "od7-read-trace"))]
                let mut probe = None;
                #[cfg(all(test, feature = "od7-read-trace"))]
                use tests::epoch_reply::probe::polling;
                #[cfg(all(test, feature = "od7-read-trace"))]
                let mut progress = polling::mode()
                    .map(|signal| {
                        assert!(strict_reply);
                        fence
                            .subscribe_put_progress()
                            .map(|p| (signal, p))
                            .map_err(|_| {
                                put_path!(trace, "proposal", "subscription_refused");
                                ambiguous()
                            })
                    })
                    .transpose()?;
                {
                    // Both copies may already be durable. Cancellation/expiry
                    // here cannot be reported as a pre-apply retryable error.
                    let _guard = if wait_for_proposal {
                        lane.storage.acquire(deadline).await
                    } else {
                        lane.storage.try_lock()
                    }
                    .map_err(|_| {
                        put_path!(trace, "proposal", "storage_unavailable");
                        ambiguous()
                    })?;
                    #[cfg(feature = "od7-read-trace")]
                    crate::imap_od7_lane_probe::deadline("h2_proposal_lane_remaining", deadline);
                    if Instant::now() >= deadline {
                        put_path!(trace, "proposal", "deadline_expired");
                        return Err(ambiguous());
                    }
                    self.check_installed(&mutation).inspect_err(|_| {
                        put_path!(trace, "proposal", "image_unverified");
                    })?;
                    #[cfg(feature = "od7-read-trace")]
                    let mut observed = None;
                    #[cfg(feature = "od7-read-trace")]
                    let trace_active = trace.is_some();
                    let generation = fence.authority_generation();
                    let leader = (generation == 0).then_some(fence.leader_id());
                    let ready = |snapshot: &RaftPartitionSnapshot| {
                        #[cfg(feature = "od7-read-trace")]
                        if trace_active {
                            observed = Some(put_path::stamp(snapshot));
                        }
                        (!(continued || forwarded_check.is_some())
                            || installed_check
                                .is_none_or(|check| check(snapshot, leader) == Some(prefix.epoch)))
                            && self.allows_installed(
                                snapshot,
                                &mutation,
                                prior,
                                cut.as_ref(),
                                deadline,
                            )
                    };
                    let mut retry = false;
                    let mut observe_uncertain = false;
                    #[cfg(feature = "od7-read-trace")]
                    let mut possibly_submitted = false;
                    let admission = if let Some(watch) =
                        watch.as_mut().filter(|_| continuation_allowed)
                    {
                        use hydracache_cluster_raft::RaftReadIndexError;
                        let proposal = if observed_install {
                            fence.propose_direct_put_before(
                                &mut watch.guard,
                                prefix,
                                prior,
                                deadline,
                                ready,
                            )
                        } else {
                            fence.propose_observed_put(&mut watch.guard, prefix, prior, ready)
                        };
                        match proposal {
                            RaftPutProposal::Submitted => Ok(()),
                            RaftPutProposal::BeforeProposal(reason) => {
                                retry = reason.permits_put_continuation()
                                    || (!reason.precondition
                                        && !reason.behind
                                        && observed_install
                                        && watch.guard.installed_authority_changed(
                                            prefix, prior, generation,
                                        ));
                                Err(RaftReadIndexError::Unavailable)
                            }
                            RaftPutProposal::PossiblySubmitted(error) => {
                                observe_uncertain = observed_install && watch.guard.intact();
                                #[cfg(feature = "od7-read-trace")]
                                {
                                    possibly_submitted = true;
                                }
                                Err(RaftReadIndexError::Runtime(error))
                            }
                            RaftPutProposal::Fatal(error) => Err(error),
                        }
                    } else {
                        #[cfg(all(test, feature = "od7-read-trace"))]
                        let admission = if let Some(reused) =
                            tests::epoch_reply::probe::leader_reuse()
                                .filter(|_| observe_reply && mutation.backups.len() == 1)
                        {
                            if tests::epoch_reply::probe::effect_armed() {
                                fence
                                    .propose_for_effect_probe(prefix, prior, reused, ready)
                                    .map(|p| probe = Some(p))
                            } else {
                                fence
                                    .propose_for_leader_probe(prefix, prior, reused, ready)
                                    .map(|p| {
                                        tests::epoch_reply::probe::appended(
                                            p.leader_append_index().expect("leader append"),
                                        );
                                        probe = Some(p);
                                    })
                            }
                        } else if observe_reply && prior.is_none() && mutation.backups.len() == 1 {
                            fence
                                .propose_for_put_probe(prefix, prior, ready)
                                .map(|p| probe = Some(p))
                        } else if let Some(watch) = &mut watch {
                            fence.propose_watched(&mut watch.guard, prefix, prior, ready)
                        } else {
                            fence.propose(prefix, prior, ready)
                        };
                        #[cfg(not(all(test, feature = "od7-read-trace")))]
                        let admission = match &mut watch {
                            Some(watch) => {
                                fence.propose_watched(&mut watch.guard, prefix, prior, ready)
                            }
                            None => fence.propose(prefix, prior, ready),
                        };
                        admission
                    };
                    put_path!(
                        trace,
                        "proposal",
                        match &admission {
                            Ok(()) => "admitted",
                            Err(hydracache_cluster_raft::RaftReadIndexError::Runtime(_)) =>
                                "runtime_unknown",
                            Err(_) => "refused",
                        },
                        observed.or_else(|| fence_checks
                            .as_ref()
                            .and_then(|checks| checks.last_refusal()))
                    );
                    #[cfg(feature = "od7-read-trace")]
                    if admission.is_err() {
                        crate::imap_od7_lane_probe::deadline("h2_proposal_fenced", deadline);
                    }
                    if retry {
                        continue 'attempt;
                    }
                    #[cfg(feature = "od7-read-trace")]
                    if let Some(trace) = trace.as_deref_mut() {
                        if watching_install && (admission.is_ok() || possibly_submitted) {
                            trace.proposed_image(&mutation, prefix);
                        } else if continued && admission.is_ok() {
                            trace.track_image(&mutation, prefix);
                        }
                    }
                    if !observe_uncertain {
                        admission.map_err(|_| ambiguous())?;
                    }
                    #[cfg(feature = "od7-read-trace")]
                    if !observe_uncertain {
                        crate::imap_od7_lane_probe::prefix("h2_proposal_admitted", prefix, true);
                    }
                }
                #[cfg(test)]
                self.replica.reply_checkpoint.after_proposal(prefix).await;
                #[cfg(feature = "od7-read-trace")]
                crate::imap_od7_lane_probe::barrier("h2_after_proposal")
                    .await
                    .map_err(|_| {
                        put_path!(trace, "proposal", "gate_refused");
                        ambiguous()
                    })?;
                let outbound = self.raft.take_outbound_messages();
                let _ =
                    send_raft_messages_with_diagnostics(&self.raft_transport, outbound, None).await;
                put_path!(trace, "certificate", "waiting");
                loop {
                    let reply_snapshot = if strict_reply {
                        self.raft.put_reply_snapshot(proposal_configuration)
                    } else {
                        self.raft
                            .partition_snapshot()
                            .map(|snapshot| (snapshot, false))
                    };
                    let (snapshot, configuration_changed) = reply_snapshot.ok_or_else(|| {
                        put_path!(trace, "certificate", "snapshot_unavailable");
                        ambiguous()
                    })?;
                    #[cfg(all(test, feature = "od7-read-trace"))]
                    tests::epoch_reply::probe::polling::sample(&snapshot, prefix);
                    let exact = snapshot.value_prefixes.get(&prefix.partition) == Some(&prefix);
                    let has_watch = watch.is_some();
                    let ordinary = |epoch, configuration_changed| {
                        epoch == prefix.epoch && !(configuration_changed && has_watch)
                    };
                    if exact && ordinary(snapshot.epoch, configuration_changed) {
                        #[cfg(feature = "od7-read-trace")]
                        {
                            stage("value_prefix_certified");
                            crate::imap_od7_lane_probe::prefix(
                                "h2_certificate_found",
                                prefix,
                                true,
                            );
                            crate::imap_od7_lane_probe::barrier("h2_before_reply")
                                .await
                                .map_err(|_| {
                                    put_path!(trace, "certificate", "gate_refused");
                                    ambiguous()
                                })?;
                        }
                        #[cfg(all(test, feature = "od7-read-trace"))]
                        if let Some((_, monitor)) = &mut progress {
                            polling::validate(self, monitor, &mutation, deadline).inspect_err(
                                |_| {
                                    put_path!(trace, "certificate", "validation_refused");
                                },
                            )?;
                        }
                    }
                    let (_term, epoch, configuration_changed, strict_decision) =
                        if strict_reply && exact {
                            let decide = |cut: hydracache_cluster_raft::RaftPutReplyCut| {
                                let changed = cut.configuration_index != proposal_configuration;
                                let ordinary = ordinary(cut.epoch, changed);
                                if cut.prefix != Some(prefix) {
                                    return None;
                                }
                                #[cfg(feature = "od7-read-trace")]
                                if let Some(trace) = trace.as_deref_mut() {
                                    trace.observe_reply_term((cut.term, cut.epoch.value()));
                                }
                                let now = Instant::now();
                                #[cfg(feature = "od7-read-trace")]
                                if let Some(trace) = trace.as_deref_mut() {
                                    trace.exact_certificate(
                                        &cut,
                                        prefix,
                                        has_watch,
                                        ordinary.then_some(now),
                                    );
                                }
                                Some((
                                    cut.term,
                                    cut.epoch,
                                    changed,
                                    ordinary.then_some(now < deadline),
                                ))
                            };
                            if continued || watching_install {
                                watch.as_ref().ok_or_else(ambiguous)?.guard.with_reply_cut(
                                    prefix,
                                    proposal_configuration,
                                    continued,
                                    decide,
                                )
                            } else {
                                self.raft.with_put_reply_cut(prefix.partition, None, decide)
                            }
                            .flatten()
                            .ok_or_else(|| {
                                put_path!(trace, "certificate", "validation_refused");
                                ambiguous()
                            })?
                        } else {
                            #[cfg(feature = "od7-read-trace")]
                            if let Some(trace) = trace.as_deref_mut() {
                                trace.observe_reply_term(put_path::stamp(&snapshot));
                            }
                            (snapshot.term, snapshot.epoch, configuration_changed, None)
                        };
                    #[cfg(feature = "od7-read-trace")]
                    let certificate_stamp = (_term, epoch.value());
                    // Without a watch the write keeps its ordinary reply in the same epoch.
                    if epoch != prefix.epoch || (configuration_changed && exact && has_watch) {
                        put_path!(
                            trace,
                            "certificate",
                            if epoch == prefix.epoch {
                                "configuration_changed_exact"
                            } else if exact {
                                "epoch_changed_exact"
                            } else {
                                "epoch_changed_without_exact"
                            },
                            Some(certificate_stamp)
                        );
                        #[cfg(all(test, feature = "od7-read-trace"))]
                        if let Some(probe) = probe {
                            tests::epoch_reply::probe::observe(self, probe, &mutation, deadline)
                                .await;
                        }
                        if !exact
                            && continuation_allowed
                            && watch
                                .as_ref()
                                .and_then(|watch| watch.guard.expired_proposal())
                                .is_some_and(|(expired, _, _)| expired == prefix)
                        {
                            continue 'attempt;
                        }
                        #[cfg(feature = "od7-read-trace")]
                        if let Some(trace) = trace.as_deref_mut() {
                            if epoch < prefix.epoch || !exact {
                                trace.refuse_candidate("effect_mismatch");
                            } else if watch.is_none() {
                                trace.refuse_candidate("missing_watch");
                            }
                        }
                        let watch = watch.as_mut().ok_or_else(ambiguous)?;
                        if epoch < prefix.epoch || !exact {
                            return Err(ambiguous());
                        }
                        self.confirm_after_authority_change(
                            lane,
                            &mutation,
                            prefix,
                            (watch, installed_check, forwarded_check.is_some()),
                            deadline,
                            #[cfg(feature = "od7-read-trace")]
                            trace.as_deref_mut().map(|trace| (trace, prior)),
                        )
                        .await?;
                        #[cfg(feature = "od7-read-trace")]
                        if let Some(trace) = trace.as_deref_mut() {
                            trace.confirmation_succeeded();
                        }
                        return Ok(outcome);
                    }
                    if exact {
                        if !strict_reply {
                            put_path!(trace, "certificate", "observed", Some(certificate_stamp));
                        }
                        if strict_decision == Some(false) {
                            put_path!(trace, "certificate", "deadline_expired");
                            return Err(ambiguous());
                        }
                        #[cfg(all(test, feature = "od7-read-trace"))]
                        if let Some(watch) = watch.as_ref().filter(|_| strict_reply) {
                            let resume =
                                put_path::AFTER_STRICT_DECISION.try_with(|(reached, resume)| {
                                    reached.send(watch.guard.observation()).unwrap();
                                    resume.clone()
                                });
                            if let Ok(resume) = resume {
                                resume.notified().await;
                            }
                        }
                        return Ok(outcome);
                    }
                    if watching_install && snapshot.term > submission_term {
                        if let Some((watch, check)) = watch.as_mut().zip(installed_check) {
                            let now = Instant::now();
                            let candidate = redelivery_retry
                                .is_none_or(|(term, retry, _)| {
                                    snapshot.term != term || now >= retry
                                })
                                .then(|| watch.guard.redelivery(prefix, prior))
                                .flatten();
                            if let Some((mut permit, mut interrupted)) = candidate {
                                let term = permit.term();
                                let window = redelivery_retry
                                    .filter(|(previous, _, _)| *previous == term)
                                    .map_or(PUT_REDELIVERY_INITIAL_READ_WAIT, |(_, _, window)| {
                                        window
                                    });
                                let read_deadline =
                                    now + window.min(deadline.saturating_duration_since(now));
                                put_path!(
                                    trace,
                                    "redelivery",
                                    "started",
                                    Some((term, prefix.epoch.value()))
                                );
                                let mut timed_out = false;
                                // Keep the redelivery-only futures out of the ordinary
                                // PUT's async frame.
                                let prepared = Box::pin(async {
                                    let read = request_put_redelivery(
                                        &watch.guard,
                                        &mut permit,
                                        &self.raft_transport,
                                        read_deadline,
                                    );
                                    let prepare = async {
                                        let proof = read.await.map_err(|error| {
                                            timed_out =
                                                error.code == ClientErrorCode::DeadlineExceeded;
                                            "read_index_refused"
                                        })?;
                                        let storage = lane
                                            .storage
                                            .acquire(deadline)
                                            .await
                                            .map_err(|_| "storage_unavailable")?;
                                        self.check_installed(&mutation)
                                            .map_err(|_| "image_unverified")?;
                                        Ok((proof, storage))
                                    };
                                    tokio::select! {
                                        biased;
                                        _ = &mut interrupted => Err("cut_changed"),
                                        result = prepare => result,
                                    }
                                })
                                .await;
                                let window = if timed_out {
                                    window.saturating_mul(2)
                                } else {
                                    window
                                };
                                redelivery_retry =
                                    Some((term, now + PUT_REDELIVERY_INTERVAL, window));
                                let result = prepared.map(|(proof, _storage)| {
                                    watch.guard.submit_redelivery(permit, proof, |view| {
                                        watch.scope == self.event_scope()
                                            && check(view, None) == Some(prefix.epoch)
                                            && self.allows_installed(
                                                view,
                                                &mutation,
                                                prior,
                                                cut.as_ref(),
                                                deadline,
                                            )
                                    })
                                });
                                put_path!(
                                    trace,
                                    "redelivery",
                                    match &result {
                                        Ok((RaftPutProposal::Submitted, _)) => "submitted",
                                        Ok((RaftPutProposal::PossiblySubmitted(_), _)) =>
                                            "possibly_submitted",
                                        Ok((RaftPutProposal::BeforeProposal(_), _)) =>
                                            "temporarily_unavailable",
                                        Ok(_) => "admission_refused",
                                        Err(reason) => *reason,
                                    }
                                );
                                if let Ok((
                                    RaftPutProposal::Submitted
                                    | RaftPutProposal::PossiblySubmitted(_),
                                    outbound,
                                )) = result
                                {
                                    submission_term = term;
                                    if !outbound.is_empty() {
                                        // The batch can include earlier work from another PUT.
                                        // Its transport owns it independently of this caller.
                                        let transport = Arc::clone(&self.raft_transport);
                                        tokio::spawn(async move {
                                            let _ = send_raft_messages_with_diagnostics(
                                                &transport, outbound, None,
                                            )
                                            .await;
                                        });
                                    }
                                }
                                // The original may have applied while waiting for the
                                // proof or storage. Recheck it before waiting again.
                                continue;
                            }
                        }
                    }
                    #[cfg(all(test, feature = "od7-read-trace"))]
                    if let Some((true, monitor)) = &mut progress {
                        if monitor.changed().await.is_err()
                            && watch.as_ref().is_none_or(|watch| !watch.guard.intact())
                        {
                            put_path!(trace, "certificate", "progress_closed");
                            return Err(ambiguous());
                        }
                        continue;
                    }
                    sleep(Duration::from_millis(5)).await;
                }
            }
        })
        .await;
        #[cfg(feature = "od7-read-trace")]
        if result.is_err() {
            if let Some(trace) = trace.as_deref_mut() {
                trace.expire_confirmation();
            }
            put_path!(trace, "deadline", "expired");
            stage("value_write_deadline");
            crate::imap_od7_lane_probe::deadline("h2_outer_write_expired", deadline);
        }
        result.map_err(|_| ambiguous())?
    }

    fn check_installed(&self, mutation: &Mutation) -> Result<(), ClientErrorEnvelope> {
        match self.has_installed(mutation) {
            Ok(true) => Ok(()),
            _ => Err(ambiguous()),
        }
    }

    fn has_installed(&self, mutation: &Mutation) -> CacheResult<bool> {
        #[cfg(test)]
        pending::journal_cost::read();
        self.replica.journal.has_pending(mutation)
    }

    fn allows_installed(
        &self,
        snapshot: &RaftPartitionSnapshot,
        mutation: &Mutation,
        prior: Option<PartitionValuePrefix>,
        cut: Option<&PromotionWriteCut>,
        deadline: Instant,
    ) -> bool {
        let partition = mutation.record.partition;
        Instant::now() < deadline
            && snapshot.epoch == mutation.record.epoch
            && snapshot.value_prefixes.get(&partition).copied() == prior
            && self.replica.roster_compatible(snapshot)
            && self
                .replica
                .placement(snapshot, partition)
                .is_some_and(|placement| {
                    placement.primary == mutation.owner && placement.backups == mutation.backups
                })
            && PromotionWriteCut::from_snapshot(snapshot, partition).as_ref() == cut
            && new_identity(
                mutation.identity.as_deref(),
                snapshot.epoch,
                !snapshot.value_promotions.is_empty()
                    || !snapshot.value_repairs.is_empty()
                    || snapshot.primary_rebalance.is_some(),
            )
    }

    async fn ready_to_write(
        &self,
        lane: &Lane,
        input: &WriteInput<'_>,
        retry: Option<(
            &RaftReadIndexProof<'_, S>,
            &PutRouteWatch<'_, S>,
            Option<RefreshRoute<'_>>,
        )>,
        mut remaining_retries: Option<&mut [u8; 2]>,
        deadline: Instant,
        #[cfg(feature = "od7-read-trace")] mut trace: Option<&mut put_path::Trace>,
    ) -> Option<PromotionWriteCut> {
        #[cfg(test)]
        if let Ok(Some((reached, resume))) = PUT_READINESS_TEST_GATE.try_with(|gate| gate.take()) {
            reached.send(()).unwrap();
            resume.await.unwrap();
        }
        let observed_snapshot;
        let ordinary_snapshot;
        let snapshot = if let Some((proof, _, refresh)) =
            retry.filter(|(proof, _, _)| proof.is_observed_initial())
        {
            observed_snapshot = proof.initial_readiness_snapshot()?;
            if proof.reauthorizes_initial_route()
                && refresh
                    .is_none_or(|check| check(&observed_snapshot, None) != Some(proof.epoch()))
            {
                return None;
            }
            observed_snapshot.as_ref()
        } else {
            ordinary_snapshot = self.raft.partition_snapshot()?;
            &ordinary_snapshot
        };
        if retry
            .is_some_and(|(proof, _, refresh)| refresh.is_some() && proof.epoch() != snapshot.epoch)
        {
            return None;
        }
        let (primary, _) = snapshot.value_assignment(input.partition)?;
        if primary != self.replica.local {
            return None;
        }
        let cut = PromotionWriteCut::from_snapshot(snapshot, input.partition)?;
        let identity = input.identity.as_deref();
        if !new_identity(identity, cut.epoch, true) {
            return None;
        }
        {
            let _guard = lane.storage.try_lock().ok()?;
            #[cfg(test)]
            pending::journal_cost::read();
            let meta = self.replica.journal.peek(input.partition).ok()?;
            if !meta.covers(cut.prefix)
                || identity.is_some_and(|id| meta.retained(cut.prefix, id).is_some())
            {
                return None;
            }
        }
        let current = || {
            let Some((proof, watch, refresh)) = retry else {
                return false;
            };
            Instant::now() < deadline
                && watch.partition == input.partition
                && watch.scope == self.event_scope()
                && proof.put_readiness_current(&watch.guard, |snapshot| {
                    self.replica.roster_compatible(snapshot)
                        && refresh.is_none_or(|check| {
                            check(
                                snapshot,
                                (!proof.is_observed_initial()).then_some(proof.leader_id()),
                            ) == Some(cut.epoch)
                        })
                        && snapshot
                            .value_assignment(input.partition)
                            .is_some_and(|(owner, _)| owner == self.replica.local)
                        && PromotionWriteCut::from_snapshot(snapshot, input.partition).as_ref()
                            == Some(&cut)
                })
        };
        let mut waited = false;
        for (slot, target) in cut.backups.iter().enumerate() {
            #[cfg(not(feature = "od7-read-trace"))]
            let _ = slot;
            let expected = ReplicaPrefix {
                target: target.clone(),
                epoch: cut.epoch,
                partition: input.partition,
                required: cut.prefix,
                wave: None,
            };
            loop {
                if retry.is_some_and(|(proof, _, _)| proof.initial_readiness_retired()) {
                    return None;
                }
                #[cfg(feature = "od7-read-trace")]
                let probe = trace
                    .as_deref_mut()
                    .map(|trace| trace.readiness_probe(slot, &expected));
                let echo = self.probe_backup_prefix(&expected, deadline).await;
                #[cfg(feature = "od7-read-trace")]
                if let Some(probe) = probe {
                    put_path::finish_probe(probe, &expected, &echo, deadline);
                }
                match echo {
                    Ok(echo) if echo == expected => break,
                    Ok(_) | Err(CacheError::Decode(_)) => return None,
                    Err(_) if !current() => return None,
                    Err(_) => {}
                }
                if remaining_retries
                    .as_deref()
                    .is_some_and(|remaining| remaining[slot] == 0)
                {
                    return None;
                }
                if !waited {
                    // Pending recovery keeps the existing one-shot coverage check.
                    let _storage = lane.storage.try_lock().ok()?;
                    #[cfg(test)]
                    pending::journal_cost::read();
                    let meta = self.replica.journal.peek(input.partition).ok()?;
                    if meta.pending_retry(cut.prefix, cut.epoch).is_some() {
                        return None;
                    }
                }
                waited = true;
                put_continuation::pause_backup_probe(deadline).await;
                if !current() {
                    return None;
                }
                if let Some(remaining) = remaining_retries.as_deref_mut() {
                    remaining[slot] -= 1;
                }
            }
        }
        (!waited || current()).then_some(cut)
    }

    async fn probe_backup_prefix(
        &self,
        expected: &ReplicaPrefix,
        deadline: Instant,
    ) -> CacheResult<ReplicaPrefix> {
        if Instant::now() >= deadline {
            return Err(replica_rejected());
        }
        let transport = self.value_transport.as_ref().ok_or_else(replica_rejected)?;
        let echo = timeout_at(deadline, transport.probe(expected.clone()))
            .await
            .map_err(|_| replica_rejected())??;
        if Instant::now() >= deadline {
            return Err(replica_rejected());
        }
        Ok(echo)
    }

    fn prepare<'a>(
        &self,
        input: WriteInput<'a>,
        snapshot: &RaftPartitionSnapshot,
        ready: Option<PromotionWriteCut>,
        deadline: Instant,
        stage: PrepareStage,
        #[cfg(feature = "od7-read-trace")] mut trace: Option<&mut put_path::Trace>,
    ) -> Result<PreparedWrite<'_, 'a>, ClientErrorEnvelope> {
        let completed = stage == PrepareStage::Successor;
        put_path!(trace, "prepare", "started");
        if !self.replica.roster_compatible(snapshot) {
            put_path!(trace, "prepare", "roster_refused");
            return Err(before_apply());
        }
        if input
            .routed_epoch
            .is_some_and(|epoch| epoch != snapshot.epoch)
        {
            put_path!(trace, "prepare", "route_epoch_refused");
            return Err(before_apply());
        }
        let placement = self
            .replica
            .placement(snapshot, input.partition)
            .ok_or_else(|| {
                put_path!(trace, "prepare", "placement_missing");
                before_apply()
            })?;
        if placement.primary != self.replica.local {
            put_path!(trace, "prepare", "owner_refused");
            return Err(before_apply());
        }
        let prior = snapshot.value_prefixes.get(&input.partition).copied();
        let journal = &self.replica.journal;
        #[cfg(test)]
        pending::journal_cost::read();
        let meta = journal.peek(input.partition).map_err(|_| {
            put_path!(trace, "prepare", "journal_unavailable");
            before_apply()
        })?;
        if !meta.covers(prior) {
            put_path!(trace, "prepare", "prior_unverified");
            return Err(before_apply());
        }
        if let Some((retained, prefix)) = input
            .identity
            .as_deref()
            .and_then(|id| meta.retained_proven(prior, id))
        {
            if completed && Instant::now() >= deadline {
                return Err(before_apply());
            }
            return if retained.request == input.fingerprint {
                if let Some(ops) = &self.replica.operations {
                    ops.counters.dedup_replays.fetch_add(1, Ordering::Relaxed);
                }
                Ok(PreparedWrite::Answer((
                    retained.response.clone(),
                    prefix.map(Into::into),
                )))
            } else {
                Err(identity_conflict())
            };
        }
        if input
            .identity
            .as_deref()
            .is_some_and(|id| meta.identity_retired(prior, id))
        {
            return Err(dedup_expired());
        }
        let cut = PromotionWriteCut::from_snapshot(snapshot, input.partition);
        if !new_identity(
            input.identity.as_deref(),
            snapshot.epoch,
            !snapshot.value_promotions.is_empty()
                || !snapshot.value_repairs.is_empty()
                || snapshot.primary_rebalance.is_some(),
        ) {
            put_path!(trace, "prepare", "identity_epoch_refused");
            #[cfg(feature = "od7-read-trace")]
            crate::imap_od7_lane_probe::point("h2_stale_mutation_unknown");
            return Err(write_error(false, OUTSIDE_IDENTITY_EPOCH));
        }
        if cut.is_some() && cut != ready {
            put_path!(trace, "prepare", "promotion_unready");
            return Err(before_apply());
        }
        let time = self.replica.time();
        if let WriteOp::ExpireDue(ticket) = input.operation {
            if time.is_none_or(|(lower, _)| lower < ticket.deadline) {
                return Err(before_apply());
            }
        }
        let pending = meta.pending_retry(prior, snapshot.epoch);
        let retry = pending.and_then(|pending| pending::retry_image(pending, &input));
        let reused_pending = retry.is_some();
        if reused_pending && stage == PrepareStage::ReauthorizedInitial {
            put_path!(trace, "prepare", "pending_reuse_refused");
            return Err(before_apply());
        }
        #[cfg(all(test, feature = "od7-read-trace"))]
        if !completed {
            tests::epoch_reply::probe::observe_pending_retry(reused_pending);
        }
        if let Some(pending) =
            pending.filter(|pending| pending.identity.is_none() && !reused_pending)
        {
            if completed {
                put_path!(trace, "prepare", "predecessor_failed");
                return Err(before_apply());
            }
            let prepared = self.prepare_predecessor(pending, input, snapshot, prior, cut, deadline);
            #[cfg(feature = "od7-read-trace")]
            let prepared = prepared.inspect_err(|_| {
                put_path!(trace, "prepare", "predecessor_failed");
            });
            return prepared;
        }
        if !matches!(input.operation, WriteOp::Put(_, None) | WriteOp::Delete)
            && input
                .identity
                .as_deref()
                .is_some_and(|id| meta.has_legacy_decision(prior, id))
        {
            return Err(identity_conflict());
        }
        let (mutation, response) = match retry {
            Some(retry) => retry,
            None => {
                let current = if input.operation.needs_current() {
                    #[cfg(test)]
                    pending::journal_cost::read();
                    let current = journal
                        .read_entry(input.partition, &input.key, &meta, prior)
                        .map_err(|_| {
                            put_path!(trace, "prepare", "prior_read_failed");
                            before_apply()
                        })?;
                    #[cfg(test)]
                    if completed {
                        pending::test_point::reach(pending::test_point::Point::ReadCurrent);
                    }
                    current
                } else {
                    None
                };
                let version = prior
                    .map_or(0, |prefix| prefix.version)
                    .checked_add(1)
                    .ok_or_else(|| {
                        put_path!(trace, "prepare", "version_exhausted");
                        before_apply()
                    })?;
                let decision = input.operation.decide(current.as_ref(), time, version);
                #[cfg(all(test, feature = "od7-read-trace"))]
                if completed {
                    pending::test_point::reach(pending::test_point::Point::BeforeSuccessorDecision);
                }
                if completed && Instant::now() >= deadline {
                    return Err(before_apply());
                }
                let decision = decision.ok_or_else(|| {
                    put_path!(trace, "prepare", "clock_refused");
                    write_error(true, "clock observation cannot authorize this decision")
                })?;
                let outcome_only = decision.change.is_none();
                if outcome_only && input.identity.is_none() {
                    let observed = prior.map(Into::into).unwrap_or(AppliedVersion {
                        epoch: snapshot.epoch,
                        version: 0,
                    });
                    return Ok(PreparedWrite::Answer((decision.response, Some(observed))));
                }
                let change = decision.change.unwrap_or_else(Change::tombstone);
                let mutation = Mutation {
                    owner: placement.primary,
                    backups: placement.backups,
                    previous: prior.map_or([0; 32], |prefix| prefix.digest),
                    key: input.key,
                    identity: input.identity,
                    record: next_record(input.partition, snapshot.epoch, prior, change.value)
                        .ok_or_else(|| {
                            put_path!(trace, "prepare", "record_refused");
                            before_apply()
                        })?,
                    expires_not_before_ms: change.expiry,
                    decision: Some(CachedDecision {
                        request: input.fingerprint,
                        response: decision.response.clone(),
                    }),
                    outcome_only,
                };
                (mutation, decision.response)
            }
        };
        let prefix = mutation.certificate();
        let next_image = mutation.clone();
        #[cfg(test)]
        if completed {
            pending::test_point::reach(pending::test_point::Point::CertifiedSuccessor);
        }
        put_path!(trace, "local_install", "started");
        if completed && Instant::now() >= deadline {
            return Err(before_apply());
        }
        #[cfg(test)]
        pending::journal_cost::install();
        let installed = journal.install(prior, next_image, true).map_err(|_| {
            put_path!(trace, "local_install", "failed");
            ambiguous()
        })?;
        put_path!(
            trace,
            "local_install",
            match &installed {
                InstallResult::Pending(_) => "pending",
                InstallResult::Replay => "replayed",
                InstallResult::Busy => "busy",
                InstallResult::Conflict => "conflict",
                InstallResult::IdentityCapacity => "identity_capacity",
                InstallResult::IdentityRetired => "identity_retired",
                InstallResult::SnapshotCapacity => "snapshot_capacity",
            }
        );
        match installed {
            InstallResult::Pending(pending) => Ok(PreparedWrite::Write(
                Box::new(InstalledWrite {
                    mutation,
                    prefix,
                    prior,
                    cut,
                    pending,
                    reused_pending,
                }),
                (response, Some(prefix.into())),
            )),
            InstallResult::Replay => {
                #[cfg(test)]
                if completed {
                    pending::test_point::reach(pending::test_point::Point::ReplaySuccessor);
                }
                if completed && Instant::now() >= deadline {
                    return Err(before_apply());
                }
                Ok(PreparedWrite::Answer((response, None)))
            }
            InstallResult::Busy => Err(before_apply()),
            InstallResult::Conflict => Err(identity_conflict()),
            InstallResult::IdentityCapacity => Err(ClientErrorEnvelope::new(
                ClientErrorCode::TenantQuota,
                false,
                IDEMPOTENCY_CAPACITY_DETAIL,
            )),
            InstallResult::IdentityRetired => Err(dedup_expired()),
            InstallResult::SnapshotCapacity => Err(ClientErrorEnvelope::new(
                ClientErrorCode::TenantQuota,
                false,
                SNAPSHOT_CAPACITY_DETAIL,
            )),
        }
    }

    pub(crate) async fn run_expiry(&self, mut shutdown: watch::Receiver<bool>) {
        let mut timer = tokio::time::interval(EXPIRY_TICK);
        timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        let mut cursor = None;
        while !*shutdown.borrow() {
            tokio::select! {
                changed = shutdown.changed() => {
                    if changed.is_err() { break; }
                }
                _ = timer.tick() => {
                    self.expire_batch(&mut cursor).await;
                }
            }
        }
    }

    pub(super) async fn expire_batch(&self, cursor: &mut Option<Vec<u8>>) {
        let Some((lower, _)) = self.replica.time() else {
            return;
        };
        let Ok(candidates) = self.replica.journal.expiry_batch(cursor, lower, 32) else {
            return;
        };
        for candidate in candidates {
            let is_owner = self
                .raft
                .partition_snapshot()
                .and_then(|snapshot| self.replica.placement(&snapshot, candidate.partition))
                .is_some_and(|placement| placement.primary == self.replica.local);
            if !is_owner {
                continue;
            }
            let _ = self
                .write_to(
                    WriteInput {
                        partition: candidate.partition,
                        key: candidate.key.clone(),
                        identity: None,
                        fingerprint: hash(&candidate),
                        operation: WriteOp::ExpireDue(&candidate),
                        routed_epoch: None,
                    },
                    Instant::now() + EXPIRY_TICK,
                    WriteReplyDeadline::Existing,
                    None,
                    PutRoute::Unobserved,
                )
                .await;
        }
    }
}

impl ValueReplica {
    fn departure_progress(
        &self,
        snapshot: &RaftPartitionSnapshot,
        reachable: &std::collections::BTreeSet<hydracache::ClusterNodeId>,
    ) -> (Vec<PartitionId>, bool) {
        let Ok(topology) = PartitionTopology::from_snapshot(
            snapshot.clone(),
            D2_PARTITION_COUNT,
            self.replication,
        ) else {
            return (Vec::new(), false);
        };
        let mut owned = Vec::new();
        let mut clear = !snapshot.primary_rebalance.as_ref().is_some_and(|wave| {
            wave.head().is_some()
                && wave.tasks.iter().skip(wave.completed).any(|task| {
                    task.source.node == self.local.node || task.target.node == self.local.node
                })
        });
        for &partition in snapshot.value_prefixes.keys() {
            let Ok(placement) = topology.placement(partition) else {
                clear = false;
                continue;
            };
            if placement.primary == self.local {
                owned.push(partition);
            }
            clear &= std::iter::once(&placement.primary)
                .chain(&placement.backups)
                .all(|member| {
                    member.node != self.local.node
                        && admitted(snapshot, member)
                        && reachable.contains(&member.node)
                });
        }
        (owned, clear)
    }
}

async fn probe_operational_members(
    transport: &Arc<dyn ReplicaTransport>,
    probes: Vec<ReplicaReady>,
    deadline: Instant,
) -> Vec<PartitionMember> {
    use futures_util::{stream, StreamExt};
    stream::iter(probes)
        .map(|probe| {
            let transport = transport.clone();
            async move {
                let limit = deadline.min(Instant::now() + Duration::from_millis(250));
                timeout_at(limit, transport.check_candidate(probe.clone()))
                    .await
                    .is_ok_and(|reply| reply.is_ok_and(|reply| reply == probe))
                    .then_some(probe.candidate)
            }
        })
        .buffer_unordered(4)
        .filter_map(std::future::ready)
        .collect()
        .await
}

fn identity_conflict() -> ClientErrorEnvelope {
    ClientErrorEnvelope::new(
        ClientErrorCode::Conflict,
        false,
        "mutation identity conflict",
    )
}

pub(crate) fn before_apply() -> ClientErrorEnvelope {
    write_error(true, "mutation refused before apply")
}

fn dedup_expired() -> ClientErrorEnvelope {
    write_error(false, DEDUP_EXPIRED_DETAIL)
}

pub(crate) fn is_dedup_expired(error: &ClientErrorEnvelope) -> bool {
    error.code == ClientErrorCode::BackendUnavailable
        && !error.retryable
        && error.message == DEDUP_EXPIRED_DETAIL
}

/// Reclaiming a marker cannot authorize a reconnect retry of an old epoch.
/// Keep this distinct from an interruption with a still-valid identity.
pub(crate) fn is_fenced_outcome(error: &ClientErrorEnvelope) -> bool {
    error.code == ClientErrorCode::BackendUnavailable
        && !error.retryable
        && matches!(
            error.message.as_str(),
            DEDUP_EXPIRED_DETAIL | OUTSIDE_IDENTITY_EPOCH
        )
}

fn ambiguous() -> ClientErrorEnvelope {
    write_error(false, AMBIGUOUS_DETAIL)
}

fn write_error(retry: bool, detail: &str) -> ClientErrorEnvelope {
    ClientErrorEnvelope::new(ClientErrorCode::BackendUnavailable, retry, detail)
}

#[cfg(test)]
#[path = "imap_value_plane_tests.rs"]
mod tests;
