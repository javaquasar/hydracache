//! Owner execution for the mTLS HC/2 member profile.

use std::sync::{atomic::Ordering, Arc};
use std::time::Duration;

use hydracache::{CacheError, CacheResult, ClusterEpoch, PartitionId};
use hydracache_client_protocol::{
    ClientErrorCode, ClientErrorEnvelope, ClientRequest, ClientRequestEnvelope, ClientResponse,
    Namespace, StructuredKey,
};
use hydracache_client_transport_axum::{
    ClientBackendFuture, ClientBackendOutcome, ClientDataBackend, VerifiedClientRequest,
};
use hydracache_cluster_raft::{RaftLogStore, RaftPartitionSnapshot};
use serde::{Deserialize, Serialize};
use tokio::time::{timeout_at, Instant};

use crate::config::DistributedHc2Config;
#[cfg(feature = "od7-read-trace")]
use crate::hc2::m3_reply::{self, OwnerFingerprint, ACCEPTED_OWNER_CALL};
use crate::hc2::unix_time_ms;
use crate::imap_ops::{Denial, IMapOps};
use crate::imap_owner_read::unavailable;
use crate::imap_topology::{PartitionMember, PartitionPlacement};
use crate::imap_value_journal::hash;
use crate::imap_value_plane::{
    AppliedOutcome, AppliedVersion, CheckedPutRoute, OwnerCallError, PutRouteWatch, ValueBackend,
    WriteReplyDeadline,
};
use crate::value_plane_subscription::{EventPage, EventPoll, ListenerView};

const OWNER_CALL_VERSION: u16 = 1;
const OWNER_BUDGET: Duration = Duration::from_millis(2_000);
const OWNER_EPOCH_WAIT: Duration = Duration::from_millis(95);
const OWNER_EPOCH_PAUSES_MS: [u64; 6] = [5, 10, 20, 20, 20, 20];
const NOT_STARTED_PREFIX: &str = "imap_owner_not_started_";
const NOT_STARTED_V1: &str = "imap_owner_not_started_v1 ";

// The deployed profile is immutable. Exercise revocation at both test-only
// checkpoints using a replacement backend with the same authorization method.
#[cfg(all(test, feature = "od7-read-trace"))]
tokio::task_local! {
    pub(crate) static ROUTE_PROFILE: tokio::sync::watch::Receiver<Arc<RoutedValueBackend<hydracache_cluster_raft::InMemoryRaftLogStore>>>;
}

#[path = "imap_hc2_bulk_route.rs"]
mod bulk;
pub(crate) use bulk::{BatchExecution, BatchState, OwnerBatchCall, OwnerBatchReply};

#[path = "imap_hc2_put_ack.rs"]
pub(crate) mod put_ack;

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct OwnerCall {
    version: u16,
    pub target: PartitionMember,
    pub epoch: ClusterEpoch,
    source: PartitionMember,
    partition: PartitionId,
    principal: String,
    tenant: String,
    expires_at_ms: u64,
    envelope: ClientRequestEnvelope,
}

impl OwnerCall {
    pub(crate) fn is_anonymous_put(&self) -> bool {
        confirmable_put(&self.envelope)
    }
}

#[cfg(feature = "od7-read-trace")]
impl OwnerCall {
    fn trace_intent(&self) -> [u8; 32] {
        hash((
            self.version,
            &self.source,
            self.partition,
            &self.principal,
            &self.tenant,
            self.expires_at_ms,
            &self.envelope,
        ))
    }

    fn traced_put_value(&self) -> Option<[u8; 32]> {
        use sha2::{Digest, Sha256};
        let enabled = m3_reply::forward_writers();
        #[cfg(test)]
        let enabled = enabled || m3_reply::OWNER_CALL_ROWS.try_with(|_| ()).is_ok();
        if !enabled || self.envelope.idempotency_key.is_some() {
            return None;
        }
        match &self.envelope.request {
            ClientRequest::Put {
                value,
                ttl_ms: None,
                ..
            } => Some(Sha256::digest(value).into()),
            _ => None,
        }
    }
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct OwnerReply {
    fingerprint: [u8; 32],
    pub(crate) outcome: ClientBackendOutcome,
}

enum OwnerDecision {
    Finished(ClientBackendOutcome),
    NotStarted(ClusterEpoch),
}

impl OwnerDecision {
    fn encode(self, fingerprint: [u8; 32]) -> OwnerReply {
        let outcome = match self {
            Self::NotStarted(epoch) => Err(ClientErrorEnvelope::new(
                ClientErrorCode::BackendUnavailable,
                false,
                format!("{NOT_STARTED_V1}{}", epoch.value()),
            )),
            Self::Finished(Err(error)) if reserved_not_started(&error.message) => {
                Err(outcome_unknown())
            }
            Self::Finished(outcome) => outcome,
        };
        OwnerReply {
            fingerprint,
            outcome,
        }
    }
}

enum CheckedOwnerReply {
    Finished(ClientBackendOutcome),
    NotStarted { epoch: ClusterEpoch, late: bool },
}

impl OwnerReply {
    fn check(self, call: &OwnerCall, fingerprint: [u8; 32]) -> CheckedOwnerReply {
        if self.fingerprint != fingerprint {
            return CheckedOwnerReply::Finished(Err(outcome_unknown()));
        }
        match self.outcome {
            Err(error) if reserved_not_started(&error.message) => {
                if call.is_anonymous_put()
                    && error.code == ClientErrorCode::BackendUnavailable
                    && !error.retryable
                    && error.retry_after_ms.is_none()
                {
                    if let Some(epoch) = parse_not_started(&error.message, call.epoch) {
                        return CheckedOwnerReply::NotStarted { epoch, late: false };
                    }
                }
                CheckedOwnerReply::Finished(Err(outcome_unknown()))
            }
            Ok(response) if call.is_anonymous_put() && response != ClientResponse::Stored => {
                CheckedOwnerReply::Finished(Err(outcome_unknown()))
            }
            outcome => CheckedOwnerReply::Finished(outcome),
        }
    }
}

fn reserved_not_started(message: &str) -> bool {
    message.trim_start().starts_with(NOT_STARTED_PREFIX)
}

fn parse_not_started(message: &str, call_epoch: ClusterEpoch) -> Option<ClusterEpoch> {
    let value = message.strip_prefix(NOT_STARTED_V1)?;
    let epoch = value.parse::<u64>().ok()?;
    (epoch > call_epoch.value() && epoch.to_string() == value).then(|| ClusterEpoch::new(epoch))
}

struct ForwardedPutOrigin<'a> {
    peer: &'a str,
    source_epoch: ClusterEpoch,
    backups: &'a [PartitionMember],
    scope: [u8; 32],
}

#[cfg(test)]
tokio::task_local! {
    pub(crate) static BEFORE_FORWARDED_PUT_SNAPSHOT: Box<dyn Fn() + Send>;
    pub(crate) static BEFORE_REFRESH_ROUTE_WATCH: Box<dyn Fn() + Send>;
    pub(crate) static AFTER_OWNER_SEND_TRACE: Box<dyn Fn() + Send>;
    #[cfg(feature = "od7-read-trace")]
    pub(crate) static BEFORE_OWNER_CALL_BUDGET: Box<dyn Fn() + Send>;
    pub(crate) static BEFORE_OWNER_SEND_CHECK: Box<dyn Fn() + Send>;
    pub(crate) static OWNER_CALL_WALL_MS: u64;
    pub(crate) static SAVED_SOURCE_EPOCH: ClusterEpoch;
}

#[cfg(all(test, feature = "od7-read-trace"))]
tokio::task_local! {
    pub(crate) static AFTER_REFRESH_TRACE: Box<dyn Fn() + Send>;
}

pub(crate) struct RoutedValueBackend<S: RaftLogStore> {
    owner: Arc<ValueBackend<S>>,
    profile: DistributedHc2Config,
    principal: String,
    scope: [u8; 32],
    max_value_bytes: usize,
    owner_batches: tokio::sync::Semaphore,
}

impl<S: RaftLogStore> std::fmt::Debug for RoutedValueBackend<S> {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("RoutedValueBackend")
            .field("owner", &self.owner)
            .finish_non_exhaustive()
    }
}

impl<S: RaftLogStore> RoutedValueBackend<S> {
    pub(crate) fn new(
        owner: Arc<ValueBackend<S>>,
        profile: DistributedHc2Config,
        max_value_bytes: usize,
    ) -> Self {
        let principal = profile.principal();
        let scope = owner.event_scope();
        Self {
            owner,
            profile,
            principal,
            scope,
            max_value_bytes,
            owner_batches: tokio::sync::Semaphore::new(bulk::MAX_OWNER_BATCHES),
        }
    }

    pub(crate) fn authorize(
        &self,
        principal: &str,
        tenant: &str,
    ) -> Result<(), ClientErrorEnvelope> {
        if self.principal != principal || self.profile.tenant != tenant {
            return Err(ClientErrorEnvelope::new(
                ClientErrorCode::Unauthorized,
                false,
                "HC/2 IMap scope is not admitted",
            ));
        }
        Ok(())
    }

    pub(crate) fn operations(&self) -> Option<&IMapOps> {
        self.owner.replica.operations.as_deref()
    }

    pub(crate) fn ttl_configured(&self) -> bool {
        self.profile.chrony.is_some()
    }

    fn operation_key<'a>(
        &self,
        request: &'a ClientRequest,
    ) -> Option<(&'a Namespace, &'a StructuredKey)> {
        match request {
            ClientRequest::Put {
                ns, key, ttl_ms, ..
            } if ttl_ms.is_none() || self.ttl_configured() => Some((ns, key)),
            ClientRequest::Get { ns, key }
            | ClientRequest::Invalidate { ns, key }
            | ClientRequest::CompareAndSet { ns, key, .. }
            | ClientRequest::RemoveIfValue { ns, key, .. } => Some((ns, key)),
            _ => None,
        }
    }

    pub(crate) async fn replica_digest(
        &self,
        query: crate::imap_value_plane::audit::IMapReplicaDigestQuery,
    ) -> hydracache::CacheResult<crate::IMapReplicaDigest> {
        self.owner.replica_digest(query).await
    }

    pub(crate) fn roster_compatible(
        &self,
        snapshot: &hydracache_cluster_raft::RaftPartitionSnapshot,
    ) -> bool {
        self.owner.replica.roster_compatible(snapshot)
    }

    pub(crate) async fn evacuate_value_ownership(&self, timeout: Duration) -> bool {
        self.owner.evacuate(timeout).await
    }

    pub(crate) fn admit_owner(
        &self,
    ) -> Result<Option<tokio::sync::SemaphorePermit<'_>>, ClientErrorEnvelope> {
        self.operations()
            .map(|ops| ops.enter(true))
            .transpose()
            .map_err(|denial| match denial {
                Denial::Draining => owner_draining(),
                Denial::Saturated => ClientErrorEnvelope::new(
                    ClientErrorCode::RateLimited,
                    true,
                    "IMap owner admission exhausted",
                ),
            })
    }

    pub(crate) fn observe_route(&self, remote: bool) {
        if let Some(ops) = self.operations() {
            let counter = if remote {
                &ops.counters.proxy
            } else {
                &ops.counters.direct
            };
            counter.fetch_add(1, Ordering::Relaxed);
        }
    }

    pub(crate) fn observe_stale_route(&self) {
        if let Some(ops) = self.operations() {
            ops.counters.stale.fetch_add(1, Ordering::Relaxed);
        }
    }

    pub(crate) fn listener_view(&self) -> Option<ListenerView> {
        self.owner.listener_view()
    }

    pub(crate) fn local_member(&self) -> &PartitionMember {
        self.owner.replica.local_member()
    }

    pub(crate) fn event_scope(&self) -> [u8; 32] {
        self.scope
    }

    pub(crate) async fn fetch_events(&self, request: &EventPoll) -> CacheResult<EventPage> {
        if request.target == *self.local_member() {
            return self
                .owner
                .event_page(request.source.node.as_str(), request.epoch.value(), request)
                .await;
        }
        self.owner
            .value_transport
            .as_ref()
            .ok_or_else(transport_unavailable)?
            .poll_events(request)
            .await
    }

    pub(crate) async fn receive_events(
        &self,
        peer: &str,
        epoch: u64,
        request: &EventPoll,
    ) -> CacheResult<EventPage> {
        self.owner.event_page(peer, epoch, request).await
    }

    #[cfg(any(test, feature = "od7-p3"))]
    pub(crate) fn p3_candidate(
        &self,
        principal: &str,
        tenant: &str,
        request: &ClientRequest,
    ) -> Option<(PartitionPlacement, u64)> {
        if !matches!(request, ClientRequest::Get { .. }) {
            return None;
        }
        self.authorize(principal, tenant).ok()?;
        let (placement, term) = self.placement_with_term(tenant, request).ok()?;
        (placement.primary == *self.local_member()).then_some((placement, term))
    }

    #[cfg(any(test, feature = "od7-p3"))]
    pub(crate) fn p3_route_current(
        &self,
        view: &hydracache_cluster_raft::RaftPartitionSnapshot,
        expected: &PartitionPlacement,
        term: u64,
    ) -> bool {
        view.term == term
            && view.applied_index == view.commit_index
            && self.owner.replica.roster_compatible(view)
            && self
                .owner
                .replica
                .placement(view, expected.partition)
                .as_ref()
                == Some(expected)
    }

    fn placement_with_term(
        &self,
        tenant: &str,
        request: &ClientRequest,
    ) -> Result<(PartitionPlacement, u64), ClientErrorEnvelope> {
        let partition = self.route_partition(tenant, request)?;
        let view = self
            .owner
            .raft
            .partition_snapshot()
            .ok_or_else(unavailable)?;
        self.placement_at(&view, partition)
    }

    fn route_partition(
        &self,
        tenant: &str,
        request: &ClientRequest,
    ) -> Result<PartitionId, ClientErrorEnvelope> {
        let (ns, key) = self.operation_key(request).ok_or_else(unsupported)?;
        self.owner
            .replica
            .route_partition(tenant, ns, key)
            .ok_or_else(unsupported)
    }

    fn placement_at(
        &self,
        view: &hydracache_cluster_raft::RaftPartitionSnapshot,
        partition: PartitionId,
    ) -> Result<(PartitionPlacement, u64), ClientErrorEnvelope> {
        if !self.owner.replica.roster_compatible(view) {
            return Err(unavailable());
        }
        self.owner
            .replica
            .placement(view, partition)
            .map(|placement| (placement, view.term))
            .ok_or_else(unavailable)
    }

    async fn execute_at_owner(&self, call: &OwnerCall, deadline: Instant) -> ClientBackendOutcome {
        let _admission = self.admit_owner()?;
        self.execute_proven(
            &call.tenant,
            &call.envelope,
            deadline,
            call.epoch,
            WriteReplyDeadline::StrictForAnonymousPut,
        )
        .await
        .map(|(response, _)| response)
    }

    async fn execute_direct_put<'a>(
        &'a self,
        call: &'a OwnerCall,
        backups: &[PartitionMember],
        term: u64,
        route_leader: u64,
        deadline: Instant,
        watch: Option<PutRouteWatch<'a, S>>,
    ) -> ClientBackendOutcome {
        let admission = self.admit_owner();
        #[cfg(feature = "od7-read-trace")]
        let _ = m3_reply::REFRESHED_LOCAL_PUT.try_with(|id| {
            id.record(serde_json::json!({
                "stage": if admission.is_ok() { "local_put_entered" } else { "local_admission_refused" },
                "epoch": call.epoch.value(),
                "reason": admission.as_ref().err().map(refresh_stop_reason),
            }));
        });
        let _admission = admission?;
        if route_leader == 0 && watch.is_none() {
            return Err(crate::imap_value_plane::before_apply());
        }
        let scope = self.event_scope();
        let refresh_epoch = |view: &hydracache_cluster_raft::RaftPartitionSnapshot,
                             proof_leader: Option<u64>| {
            // Legacy initial reads name the original leader. Observed attempts
            // bind their own authority under the Raft lock.
            if proof_leader.is_some_and(|leader| leader != route_leader) {
                return None;
            }
            let required_term = proof_leader.map_or(view.term, |_| term);
            self.direct_put_refresh_epoch(call, backups, required_term, scope, view)
        };
        self.owner
            .write_at_direct_route(
                &call.tenant,
                &call.envelope,
                self.max_value_bytes,
                deadline,
                CheckedPutRoute {
                    epoch: call.epoch,
                    watch,
                },
                refresh_epoch,
            )
            .await
            .map(|(response, _)| response)
    }

    fn admit_forwarded_put(
        &self,
        _epoch: ClusterEpoch,
    ) -> Result<Option<tokio::sync::SemaphorePermit<'_>>, ClientErrorEnvelope> {
        let admission = self.admit_owner();
        #[cfg(feature = "od7-read-trace")]
        let admission = admission.inspect_err(|error| {
            let reason = if error.code == ClientErrorCode::RateLimited {
                "owner_saturated"
            } else {
                "owner_draining"
            };
            m3_reply::record_admission_refusal(_epoch, reason);
        });
        admission
    }

    async fn execute_forwarded_put<'a>(
        &'a self,
        call: &'a OwnerCall,
        deadline: Instant,
        route: CheckedPutRoute<'a, S>,
        origin: ForwardedPutOrigin<'_>,
    ) -> ClientBackendOutcome {
        self.owner
            .write_at_forwarded_put(
                &call.tenant,
                &call.envelope,
                self.max_value_bytes,
                deadline,
                route,
                |view, _| self.forwarded_put_epoch(call, &origin, view),
            )
            .await
            .map(|(response, _)| response)
    }

    pub(crate) fn direct_put_refresh_epoch(
        &self,
        call: &OwnerCall,
        backups: &[PartitionMember],
        term: u64,
        scope: [u8; 32],
        view: &RaftPartitionSnapshot,
    ) -> Option<ClusterEpoch> {
        if call.source != *self.local_member() || call.target != call.source || view.term != term {
            return None;
        }
        self.checked_put_epoch(call, backups, scope, view)
    }

    fn forwarded_put_epoch(
        &self,
        call: &OwnerCall,
        origin: &ForwardedPutOrigin<'_>,
        view: &RaftPartitionSnapshot,
    ) -> Option<ClusterEpoch> {
        if call.version != OWNER_CALL_VERSION
            || call.source.node.as_str() != origin.peer
            || call.source.node == call.target.node
            || call.target != *self.local_member()
            || !view.members.iter().any(|member| {
                member.node_id == call.source.node
                    && member.generation == call.source.generation
                    && member.epoch == origin.source_epoch
            })
        {
            return None;
        }
        self.checked_put_epoch(call, origin.backups, origin.scope, view)
    }

    // Called with the Raft lock held. Check only the supplied view and call data.
    fn checked_put_epoch(
        &self,
        call: &OwnerCall,
        backups: &[PartitionMember],
        scope: [u8; 32],
        view: &RaftPartitionSnapshot,
    ) -> Option<ClusterEpoch> {
        #[cfg(all(test, feature = "od7-read-trace"))]
        if ROUTE_PROFILE
            .try_with(|current| current.borrow().authorize(&call.principal, &call.tenant))
            .is_ok_and(|result| result.is_err())
        {
            return None;
        }
        if self.authorize(&call.principal, &call.tenant).is_err()
            || self.event_scope() != scope
            || !self.owner.replica.roster_compatible(view)
        {
            return None;
        }
        let (ns, key) = self.operation_key(&call.envelope.request)?;
        let partition = self.owner.replica.route_partition(&call.tenant, ns, key)?;
        if partition != call.partition {
            return None;
        }
        let current = self.owner.replica.placement(view, partition)?;
        (current.primary == call.target
            && current.backups == backups
            && std::iter::once(&current.primary)
                .chain(&current.backups)
                .all(|role| {
                    view.members.iter().any(|member| {
                        member.node_id == role.node && member.generation == role.generation
                    })
                }))
        .then_some(current.epoch)
    }

    async fn execute_proven(
        &self,
        tenant: &str,
        envelope: &ClientRequestEnvelope,
        deadline: Instant,
        epoch: ClusterEpoch,
        reply_deadline: WriteReplyDeadline,
    ) -> Result<AppliedOutcome, ClientErrorEnvelope> {
        if matches!(envelope.request, ClientRequest::Get { .. }) {
            self.owner
                .read
                .read_at_proven(tenant, &envelope.request, deadline, Some(epoch))
                .await
                .map(|(response, proof)| (response, Some(proof)))
        } else {
            self.owner
                .write_at_proven_with_reply_deadline(
                    tenant,
                    envelope,
                    self.max_value_bytes,
                    deadline,
                    Some(epoch),
                    reply_deadline,
                )
                .await
        }
    }

    pub(crate) async fn receive(
        &self,
        peer: &str,
        outer_epoch: u64,
        call: OwnerCall,
    ) -> OwnerReply {
        let fingerprint = hash(&call);
        let decision = self.receive_checked(peer, outer_epoch, &call);
        #[cfg(feature = "od7-read-trace")]
        let trace = call.traced_put_value().map(|value_sha256| {
            let id = OwnerFingerprint(fingerprint);
            id.record(serde_json::json!({
                "stage": "received", "partition": call.partition.value(), "epoch": call.epoch.value(),
                "value_sha256": value_sha256,
            }));
            id
        });
        #[cfg(feature = "od7-read-trace")]
        let decision = match trace {
            Some(id) => ACCEPTED_OWNER_CALL.scope(id, decision).await,
            None => decision.await,
        };
        #[cfg(not(feature = "od7-read-trace"))]
        let decision = decision.await;
        let decision = decision.unwrap_or_else(|error| OwnerDecision::Finished(Err(error)));
        #[cfg(feature = "od7-read-trace")]
        if let Some(id) = trace {
            id.record(serde_json::json!({
                "stage": "owner_reply",
                "kind": match &decision {
                    OwnerDecision::Finished(outcome) => m3_reply::owner_reply_kind(outcome),
                    OwnerDecision::NotStarted(_) => "not_started",
                },
            }));
        }
        decision.encode(fingerprint)
    }

    async fn receive_checked(
        &self,
        peer: &str,
        outer_epoch: u64,
        call: &OwnerCall,
    ) -> Result<OwnerDecision, ClientErrorEnvelope> {
        #[cfg(feature = "od7-read-trace")]
        let record_refusal = |reason, local_epoch: Option<ClusterEpoch>| {
            let _ = ACCEPTED_OWNER_CALL.try_with(|id| {
                id.record(serde_json::json!({
                    "stage": "route_refused", "reason": reason, "call_epoch": call.epoch.value(),
                    "outer_epoch": outer_epoch, "local_epoch": local_epoch.map(ClusterEpoch::value),
                }));
            });
        };
        macro_rules! checked {
            ($result:expr, $reason:expr, $local_epoch:expr) => {{
                let result = $result;
                #[cfg(feature = "od7-read-trace")]
                let result = result.inspect_err(|_| record_refusal($reason, $local_epoch));
                result?
            }};
        }
        checked!(
            self.authorize(&call.principal, &call.tenant),
            "unauthorized",
            None
        );
        checked!(call.envelope.validate_protocol(), "invalid_protocol", None);
        let confirmable = confirmable_put(&call.envelope);
        let watched;
        let ordinary;
        let (snapshot, partition, watch) = if confirmable {
            let partition = checked!(
                self.route_partition(&call.tenant, &call.envelope.request),
                "partition_unroutable",
                None
            );
            #[cfg(test)]
            let _ = BEFORE_FORWARDED_PUT_SNAPSHOT.try_with(|before| before());
            let (snapshot, watch) = checked!(
                self.owner
                    .watch_forwarded_put_route(partition)
                    .ok_or_else(unavailable),
                "snapshot_missing",
                None
            );
            watched = snapshot;
            (watched.as_ref(), partition, watch)
        } else {
            ordinary = self
                .owner
                .raft
                .partition_snapshot()
                .ok_or_else(unavailable)?;
            let partition = self.route_partition(&call.tenant, &call.envelope.request)?;
            (&ordinary, partition, None)
        };
        macro_rules! stale {
            ($reason:expr, $local_epoch:expr) => {{
                self.observe_stale_route();
                #[cfg(feature = "od7-read-trace")]
                record_refusal($reason, Some($local_epoch));
                return Err(unavailable());
            }};
        }
        if call.version != OWNER_CALL_VERSION {
            stale!("owner_call_version", snapshot.epoch);
        }
        if outer_epoch != call.epoch.value() {
            stale!("outer_epoch_mismatch", snapshot.epoch);
        }
        if call.source.node.as_str() != peer {
            stale!("source_peer_mismatch", snapshot.epoch);
        }
        if call.source.node == call.target.node {
            stale!("source_is_target", snapshot.epoch);
        }
        if &call.target != self.owner.replica.local_member() {
            stale!("target_mismatch", snapshot.epoch);
        }
        if call.partition != partition {
            stale!("partition_mismatch", snapshot.epoch);
        }
        let original_deadline = |epoch| {
            let remaining = call.expires_at_ms.saturating_sub(unix_time_ms());
            if remaining == 0 {
                #[cfg(feature = "od7-read-trace")]
                record_refusal("expired", Some(epoch));
                #[cfg(not(feature = "od7-read-trace"))]
                let _ = epoch;
                Err(deadline_error())
            } else {
                Ok(Instant::now() + Duration::from_millis(remaining).min(OWNER_BUDGET))
            }
        };
        let mut admission = None;
        let mut waited_deadline = None;
        let mut wait_count = 0;
        let caught;
        let (snapshot, watch) = if confirmable
            && self.owner.has_sync_backups()
            && snapshot.epoch < call.epoch
        {
            let mut observed_epoch = snapshot.epoch;
            if incompatible_source_generation(snapshot, &call.source) {
                stale!("source_generation_mismatch", observed_epoch);
            }
            // The registration from the lagging view cannot authorize this call.
            drop(watch);
            let deadline = original_deadline(observed_epoch)?;
            admission = Some(self.admit_forwarded_put(call.epoch)?);
            waited_deadline = Some(deadline);
            let wait_end = Instant::now() + OWNER_EPOCH_WAIT;
            let mut drain = self.operations().map(IMapOps::drain_signal);
            let mut matched = None;
            #[cfg(feature = "od7-read-trace")]
            let mut observed_progress = (snapshot.applied_index, snapshot.commit_index);
            for delay_ms in OWNER_EPOCH_PAUSES_MS {
                let wake = (Instant::now() + Duration::from_millis(delay_ms))
                    .min(wait_end)
                    .min(deadline);
                let sleep = tokio::time::sleep_until(wake);
                #[cfg(feature = "od7-read-trace")]
                let mut wait_trace = RouteWaitTrace(
                    ACCEPTED_OWNER_CALL
                        .try_with(|id| {
                            (
                                *id,
                                RouteWait::Owner {
                                    call_epoch: call.epoch.value(),
                                    observed_epoch: observed_epoch.value(),
                                    applied: observed_progress.0,
                                    commit: observed_progress.1,
                                },
                            )
                        })
                        .ok(),
                );
                if let Some(drain) = &mut drain {
                    tokio::select! {
                        biased;
                        _ = drain.wait_for(|draining| *draining) => {
                            #[cfg(feature = "od7-read-trace")]
                            {
                                wait_trace.0 = None;
                                m3_reply::record_admission_refusal(call.epoch, "owner_draining");
                            }
                            return Err(owner_draining());
                        }
                        () = sleep => {}
                    }
                } else {
                    sleep.await;
                }
                #[cfg(feature = "od7-read-trace")]
                {
                    wait_trace.0 = None;
                }
                wait_count += 1;
                let now = Instant::now();
                if now >= deadline {
                    #[cfg(feature = "od7-read-trace")]
                    record_refusal("expired", Some(observed_epoch));
                    return Err(deadline_error());
                }
                if now > wait_end {
                    break;
                }
                #[cfg(test)]
                let _ = BEFORE_FORWARDED_PUT_SNAPSHOT.try_with(|before| before());
                let (view, registration) = checked!(
                    self.owner
                        .watch_forwarded_put_route(partition)
                        .ok_or_else(unavailable),
                    "snapshot_missing",
                    None
                );
                observed_epoch = view.epoch;
                #[cfg(feature = "od7-read-trace")]
                {
                    observed_progress = (view.applied_index, view.commit_index);
                }
                // The synchronous Raft snapshot can take longer than the wait budget.
                let now = Instant::now();
                if now >= deadline {
                    #[cfg(feature = "od7-read-trace")]
                    record_refusal("expired", Some(observed_epoch));
                    return Err(deadline_error());
                }
                if now > wait_end {
                    stale!("owner_epoch_wait_exhausted", observed_epoch);
                }
                if incompatible_source_generation(&view, &call.source) {
                    stale!("source_generation_mismatch", observed_epoch);
                }
                if observed_epoch > call.epoch
                    || (observed_epoch == call.epoch && view.applied_index == view.commit_index)
                {
                    matched = Some((view, registration));
                    break;
                }
                if now >= wait_end {
                    break;
                }
            }
            let Some((view, registration)) = matched else {
                stale!(
                    if observed_epoch < call.epoch {
                        "call_epoch_ahead"
                    } else {
                        "owner_applied_behind"
                    },
                    observed_epoch
                );
            };
            caught = view;
            (caught.as_ref(), registration)
        } else {
            (snapshot, watch)
        };
        if confirmable && self.owner.has_sync_backups() && snapshot.epoch == call.epoch {
            if snapshot.applied_index != snapshot.commit_index {
                stale!("owner_applied_behind", snapshot.epoch);
            }
            if waited_deadline.is_some() {
                if !self.roster_compatible(snapshot) {
                    stale!("owner_incompatible_roster", snapshot.epoch);
                }
                if watch.is_none() {
                    stale!("owner_watch_unavailable", snapshot.epoch);
                }
            }
        }
        let Some(source_member) = snapshot.members.iter().find(|member| {
            member.node_id == call.source.node && member.generation == call.source.generation
        }) else {
            stale!(
                if snapshot
                    .members
                    .iter()
                    .any(|member| member.node_id == call.source.node)
                {
                    "source_generation_mismatch"
                } else {
                    "source_missing"
                },
                snapshot.epoch
            );
        };
        let Some(placement) = self.owner.replica.placement(snapshot, partition) else {
            stale!("placement_missing", snapshot.epoch);
        };
        if placement.epoch > call.epoch && confirmable && !self.owner.owner_only() {
            if source_member.epoch > call.epoch
                || !self.roster_compatible(snapshot)
                || admitted_epoch(snapshot, &call.target).is_none()
                || !valid_roles(snapshot, &placement)
            {
                stale!("call_epoch_behind", placement.epoch);
            }
            let deadline = match waited_deadline {
                Some(deadline) => deadline,
                None => original_deadline(placement.epoch)?,
            };
            let _admission = match admission {
                Some(permit) => permit,
                None => self.admit_forwarded_put(call.epoch)?,
            };
            drop(watch);
            if self.operations().is_some_and(IMapOps::is_draining) {
                #[cfg(feature = "od7-read-trace")]
                m3_reply::record_admission_refusal(call.epoch, "owner_draining");
                return Err(owner_draining());
            }
            let decision_at = Instant::now();
            if decision_at >= deadline {
                #[cfg(feature = "od7-read-trace")]
                record_refusal("expired", Some(placement.epoch));
                return Err(deadline_error());
            }
            self.observe_stale_route();
            #[cfg(feature = "od7-read-trace")]
            let _ = ACCEPTED_OWNER_CALL.try_with(|id| {
                id.record(serde_json::json!({
                    "stage": "not_started", "call_epoch": call.epoch.value(),
                    "outer_epoch": outer_epoch, "observed_epoch": snapshot.epoch.value(),
                    "applied": snapshot.applied_index, "commit": snapshot.commit_index,
                    "remaining_ns": deadline.saturating_duration_since(decision_at).as_nanos() as u64,
                    "source_admission_epoch": source_member.epoch.value(),
                    "wait_count": wait_count,
                }));
            });
            return Ok(OwnerDecision::NotStarted(placement.epoch));
        }
        if placement.epoch != call.epoch {
            stale!(
                if call.epoch < placement.epoch {
                    "call_epoch_behind"
                } else {
                    "call_epoch_ahead"
                },
                placement.epoch
            );
        }
        if placement.primary != call.target {
            stale!("placement_owner_mismatch", placement.epoch);
        }
        let deadline = match waited_deadline {
            Some(deadline) if Instant::now() < deadline => deadline,
            Some(_) => {
                #[cfg(feature = "od7-read-trace")]
                record_refusal("expired", Some(placement.epoch));
                return Err(deadline_error());
            }
            None => original_deadline(placement.epoch)?,
        };
        if confirmable {
            let _admission = match admission {
                Some(permit) => {
                    if self.operations().is_some_and(IMapOps::is_draining) {
                        #[cfg(feature = "od7-read-trace")]
                        m3_reply::record_admission_refusal(call.epoch, "owner_draining");
                        return Err(owner_draining());
                    }
                    permit
                }
                None => self.admit_forwarded_put(call.epoch)?,
            };
            #[cfg(not(feature = "od7-read-trace"))]
            let _ = wait_count;
            let source_epoch = source_member.epoch;
            #[cfg(test)]
            let source_epoch = SAVED_SOURCE_EPOCH
                .try_with(|epoch| *epoch)
                .unwrap_or(source_epoch);
            let execution = self.execute_forwarded_put(
                call,
                deadline,
                CheckedPutRoute {
                    epoch: call.epoch,
                    watch,
                },
                ForwardedPutOrigin {
                    peer,
                    source_epoch,
                    backups: &placement.backups,
                    scope: self.event_scope(),
                },
            );
            #[cfg(feature = "od7-read-trace")]
            let execution = m3_reply::OWNER_PUT_VIEW.scope((snapshot.epoch, wait_count), execution);
            Ok(OwnerDecision::Finished(execution.await))
        } else {
            Ok(OwnerDecision::Finished(
                self.execute_at_owner(call, deadline).await,
            ))
        }
    }
}

fn owner_draining() -> ClientErrorEnvelope {
    ClientErrorEnvelope::new(
        ClientErrorCode::BackendUnavailable,
        true,
        "IMap owner is draining",
    )
}

fn incompatible_source_generation(view: &RaftPartitionSnapshot, source: &PartitionMember) -> bool {
    view.members
        .iter()
        .any(|member| member.node_id == source.node && member.generation != source.generation)
}

fn admitted_epoch(view: &RaftPartitionSnapshot, role: &PartitionMember) -> Option<ClusterEpoch> {
    view.members
        .iter()
        .find(|member| member.node_id == role.node && member.generation == role.generation)
        .map(|member| member.epoch)
}

fn valid_roles(view: &RaftPartitionSnapshot, placement: &PartitionPlacement) -> bool {
    let roles = std::iter::once(&placement.primary).chain(&placement.backups);
    roles
        .clone()
        .all(|role| admitted_epoch(view, role).is_some())
        && roles.clone().enumerate().all(|(index, role)| {
            !roles
                .clone()
                .take(index)
                .any(|prior| prior.node == role.node)
        })
}

#[cfg(feature = "od7-read-trace")]
fn refresh_stop_reason(error: &ClientErrorEnvelope) -> &'static str {
    match error.code {
        ClientErrorCode::Unauthorized => "unauthorized",
        ClientErrorCode::DeadlineExceeded => "expired",
        ClientErrorCode::RateLimited => "owner_saturated",
        _ if *error == owner_draining() => "owner_draining",
        _ => "unavailable",
    }
}

#[cfg(feature = "od7-read-trace")]
fn record_refresh_dispatch_refusal(id: Option<OwnerFingerprint>, reason: &'static str) {
    if let Some(id) = id {
        id.record(serde_json::json!({"stage": "refresh_dispatch_refused", "reason": reason}));
    }
}

#[cfg(feature = "od7-read-trace")]
fn trace_role(role: &PartitionMember) -> serde_json::Value {
    serde_json::json!({
        "node": crate::grid_host::raft_node_id(&role.node),
        "generation": role.generation.value(),
    })
}

struct OwnerSend {
    fingerprint: [u8; 32],
    #[cfg(feature = "od7-read-trace")]
    source_epoch: Option<ClusterEpoch>,
    #[cfg(feature = "od7-read-trace")]
    parent: Option<[u8; 32]>,
}

#[cfg(feature = "od7-read-trace")]
impl OwnerSend {
    fn record_before_send_refusal(&self, call: &OwnerCall, reason: &'static str) {
        if self.parent.is_some() {
            return;
        }
        if let (Some((generation, correlation)), Some(value_sha256)) =
            (m3_reply::m3_writer_invocation(), call.traced_put_value())
        {
            OwnerFingerprint(self.fingerprint).record(serde_json::json!({
                "stage": "send_refused", "generation": generation, "correlation": correlation,
                "reason": reason, "partition": call.partition.value(), "epoch": call.epoch.value(),
                "value_sha256": value_sha256, "source": trace_role(&call.source),
                "target": trace_role(&call.target),
            }));
        }
    }
}

#[cfg(feature = "od7-read-trace")]
struct RouteWaitTrace(Option<(OwnerFingerprint, RouteWait)>);

#[cfg(feature = "od7-read-trace")]
enum RouteWait {
    Owner {
        call_epoch: u64,
        observed_epoch: u64,
        applied: u64,
        commit: u64,
    },
    Ingress,
}

#[cfg(feature = "od7-read-trace")]
impl Drop for RouteWaitTrace {
    fn drop(&mut self) {
        if let Some((id, wait)) = self.0.take() {
            id.record(match wait {
                RouteWait::Owner {
                    call_epoch,
                    observed_epoch,
                    applied,
                    commit,
                } => serde_json::json!({
                    "stage": "owner_wait_cancelled", "call_epoch": call_epoch,
                    "observed_epoch": observed_epoch, "applied": applied, "commit": commit,
                }),
                RouteWait::Ingress => serde_json::json!({"stage": "refresh_cancelled"}),
            });
        }
    }
}

#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Copy, serde::Serialize)]
#[serde(rename_all = "snake_case")]
enum SendStoppedReason {
    DrainingBeforeSend,
    DeadlineBeforeSend,
    TransportUnknown,
}

#[cfg(feature = "od7-read-trace")]
struct SendTrace {
    fingerprint: OwnerFingerprint,
    invocation: Option<(u64, u64)>,
    send_no: u8,
}

#[cfg(feature = "od7-read-trace")]
impl SendTrace {
    fn stop(&mut self, reason: SendStoppedReason, dropped: bool) {
        if let Some((generation, correlation)) = self.invocation.take() {
            self.fingerprint.record(serde_json::json!({
                "stage": "send_stopped", "generation": generation, "correlation": correlation,
                "send_no": self.send_no, "reason": reason, "dropped": dropped,
            }));
        }
    }
}

#[cfg(feature = "od7-read-trace")]
impl Drop for SendTrace {
    fn drop(&mut self) {
        // A dropped transport future may already have handed off the call.
        self.stop(SendStoppedReason::TransportUnknown, true);
    }
}

impl<S: RaftLogStore> RoutedValueBackend<S> {
    async fn send_owner_once(
        &self,
        call: &OwnerCall,
        send: OwnerSend,
        deadline: Instant,
    ) -> CheckedOwnerReply {
        #[cfg(all(test, feature = "od7-read-trace"))]
        let _ = BEFORE_OWNER_SEND_CHECK.try_with(|before| before());
        #[cfg(feature = "od7-read-trace")]
        let refresh = send
            .parent
            .and_then(|parent| m3_reply::m3_writer_invocation().map(|_| OwnerFingerprint(parent)));
        let Some(transport) = &self.owner.value_transport else {
            #[cfg(feature = "od7-read-trace")]
            send.record_before_send_refusal(call, "no_transport");
            return CheckedOwnerReply::Finished(Err(unavailable()));
        };
        let anonymous_put = call.is_anonymous_put();
        if anonymous_put && Instant::now() >= deadline {
            #[cfg(feature = "od7-read-trace")]
            {
                send.record_before_send_refusal(call, "expired");
                record_refresh_dispatch_refusal(refresh, "expired");
            }
            return CheckedOwnerReply::Finished(Err(deadline_error()));
        }
        #[cfg(feature = "od7-read-trace")]
        let forward_trace = m3_reply::m3_writer_invocation().and_then(|id| {
            call.traced_put_value()
                .map(|value_sha256| (id, value_sha256))
        });
        #[cfg(feature = "od7-read-trace")]
        let mut terminal = SendTrace {
            fingerprint: OwnerFingerprint(send.fingerprint),
            invocation: forward_trace.map(|(id, _)| id),
            send_no: if send.parent.is_some() { 2 } else { 1 },
        };
        #[cfg(feature = "od7-read-trace")]
        if let Some(((generation, correlation), value_sha256)) = forward_trace {
            OwnerFingerprint(send.fingerprint).record(serde_json::json!({
                "stage": "sent", "generation": generation, "correlation": correlation,
                "partition": call.partition.value(), "epoch": call.epoch.value(),
                "value_sha256": value_sha256,
                "intent": {
                    "send_no": terminal.send_no,
                    "intent_sha256": call.trace_intent(),
                    "scope": self.event_scope(),
                    "expires_at_ms": call.expires_at_ms,
                    "source": trace_role(&call.source),
                    "source_admission_epoch": send.source_epoch.map(ClusterEpoch::value),
                    "target": trace_role(&call.target),
                    "parent_fingerprint": send.parent.map(|parent| OwnerFingerprint(parent).to_string()),
                },
            }));
        }
        #[cfg(test)]
        let _ = AFTER_OWNER_SEND_TRACE.try_with(|after| after());
        // A drain during diagnostic recording still precedes transport handoff.
        if anonymous_put {
            if let Err(error) = self.check_refresh_live(deadline) {
                #[cfg(feature = "od7-read-trace")]
                terminal.stop(
                    if error.code == ClientErrorCode::DeadlineExceeded {
                        SendStoppedReason::DeadlineBeforeSend
                    } else {
                        SendStoppedReason::DrainingBeforeSend
                    },
                    false,
                );
                return CheckedOwnerReply::Finished(Err(error));
            }
        }
        let reply = match timeout_at(
            deadline,
            transport.call_owner(call, anonymous_put.then_some(deadline)),
        )
        .await
        {
            Ok(Ok(reply)) => reply,
            Ok(Err(OwnerCallError::DeadlineBeforeSend)) => {
                #[cfg(feature = "od7-read-trace")]
                terminal.stop(SendStoppedReason::DeadlineBeforeSend, false);
                return CheckedOwnerReply::Finished(Err(deadline_error()));
            }
            Ok(Err(OwnerCallError::Transport(_))) | Err(_) => {
                #[cfg(feature = "od7-read-trace")]
                terminal.stop(SendStoppedReason::TransportUnknown, false);
                return CheckedOwnerReply::Finished(Err(outcome_unknown()));
            }
        };
        let mut checked = reply.check(call, send.fingerprint);
        let decision_at = Instant::now();
        if let CheckedOwnerReply::NotStarted { late, .. } = &mut checked {
            *late = decision_at >= deadline;
        }
        let reply_expired = anonymous_put
            && matches!(checked, CheckedOwnerReply::Finished(Ok(_)))
            && decision_at >= deadline;
        #[cfg(feature = "od7-read-trace")]
        if let Some((generation, correlation)) = terminal.invocation.take() {
            OwnerFingerprint(send.fingerprint).record(serde_json::json!({
                "stage": "ingress_reply", "generation": generation, "correlation": correlation,
                "kind": match &checked {
                    CheckedOwnerReply::Finished(outcome) => m3_reply::owner_reply_kind(outcome),
                    CheckedOwnerReply::NotStarted { .. } => "not_started",
                },
                "reply_expired": reply_expired,
                "refusal": match &checked {
                    CheckedOwnerReply::NotStarted { epoch, .. } => Some(serde_json::json!({
                        "epoch": epoch.value(),
                        "remaining_ns": deadline.saturating_duration_since(decision_at).as_nanos() as u64,
                    })),
                    _ => None,
                },
            }));
        }
        if reply_expired {
            return CheckedOwnerReply::Finished(Err(outcome_unknown()));
        }
        checked
    }

    fn validate_refreshed_route(
        &self,
        call: &OwnerCall,
        view: &RaftPartitionSnapshot,
        refused_epoch: ClusterEpoch,
        source_epoch: ClusterEpoch,
    ) -> Result<PartitionPlacement, ClientErrorEnvelope> {
        #[cfg(all(test, feature = "od7-read-trace"))]
        if let Ok(result) = ROUTE_PROFILE
            .try_with(|current| current.borrow().authorize(&call.principal, &call.tenant))
        {
            result?;
        }
        self.authorize(&call.principal, &call.tenant)?;
        call.envelope.validate_protocol()?;
        let partition = self.route_partition(&call.tenant, &call.envelope.request)?;
        if !call.is_anonymous_put()
            || self.owner.owner_only()
            || partition != call.partition
            || call.source != *self.local_member()
            || admitted_epoch(view, &call.source) != Some(source_epoch)
            || view.epoch < refused_epoch
            || view.applied_index != view.commit_index
            || view.primary_rebalance.as_ref().is_some_and(|wave| {
                !wave.cancelled
                    && wave
                        .tasks
                        .iter()
                        .skip(wave.completed)
                        .any(|task| task.partition == partition)
            })
        {
            return Err(unavailable());
        }
        let (placement, _term) = self.placement_at(view, partition)?;
        if !valid_roles(view, &placement) {
            return Err(unavailable());
        }
        #[cfg(any(test, feature = "od7-p3"))]
        if !crate::hc2::p3::matches_route(&placement, _term, self.event_scope(), &call.tenant) {
            return Err(unavailable());
        }
        Ok(placement)
    }

    async fn wait_for_refreshed_view(
        &self,
        refused_epoch: ClusterEpoch,
        wait_end: Instant,
        deadline: Instant,
    ) -> Result<(RaftPartitionSnapshot, usize, Instant), ClientErrorEnvelope> {
        let mut drain = self.operations().map(IMapOps::drain_signal);
        for (pauses, delay_ms) in std::iter::once(0).chain(OWNER_EPOCH_PAUSES_MS).enumerate() {
            if delay_ms != 0 {
                let wake = (Instant::now() + Duration::from_millis(delay_ms))
                    .min(wait_end)
                    .min(deadline);
                let sleep = tokio::time::sleep_until(wake);
                if let Some(drain) = &mut drain {
                    tokio::select! {
                        biased;
                        _ = drain.wait_for(|draining| *draining) => return Err(owner_draining()),
                        () = sleep => {}
                    }
                } else {
                    sleep.await;
                }
            }
            self.check_refresh_live(deadline)?;
            if Instant::now() > wait_end {
                break;
            }
            let view = self.owner.raft.partition_snapshot();
            self.check_refresh_live(deadline)?;
            let now = Instant::now();
            if now <= wait_end {
                if let Some(view) = view.filter(|view| {
                    view.epoch >= refused_epoch && view.applied_index == view.commit_index
                }) {
                    return Ok((view, pauses, now));
                }
            }
            if now >= wait_end {
                break;
            }
        }
        Err(unavailable())
    }

    fn check_refresh_live(&self, deadline: Instant) -> Result<(), ClientErrorEnvelope> {
        if self.operations().is_some_and(IMapOps::is_draining) {
            return Err(owner_draining());
        }
        if Instant::now() >= deadline {
            return Err(deadline_error());
        }
        Ok(())
    }

    async fn execute_refreshed_put(
        &self,
        mut call: OwnerCall,
        refused_epoch: ClusterEpoch,
        source_epoch: ClusterEpoch,
        first_fingerprint: [u8; 32],
        deadline: Instant,
    ) -> ClientBackendOutcome {
        #[cfg(feature = "od7-read-trace")]
        let trace = m3_reply::m3_writer_invocation().map(|_| OwnerFingerprint(first_fingerprint));
        #[cfg(feature = "od7-read-trace")]
        let mut wait_trace = RouteWaitTrace(trace.map(|id| (id, RouteWait::Ingress)));
        let started = Instant::now();
        let wait_end = started + OWNER_EPOCH_WAIT;
        let refreshed = async {
            if Instant::now() >= deadline {
                return Err(deadline_error());
            }
            let (view, pauses, observed_at) = self
                .wait_for_refreshed_view(refused_epoch, wait_end, deadline)
                .await?;
            let placement =
                self.validate_refreshed_route(&call, &view, refused_epoch, source_epoch)?;
            if placement.primary == call.source {
                #[cfg(test)]
                let _ = BEFORE_REFRESH_ROUTE_WATCH.try_with(|before| before());
                let (view, watch, leader) = self
                    .owner
                    .watch_initial_put_route(call.partition)
                    .ok_or_else(unavailable)?;
                let observed_at = Instant::now();
                self.check_refresh_live(deadline)?;
                if observed_at > wait_end {
                    return Err(unavailable());
                }
                let placement =
                    self.validate_refreshed_route(&call, &view, refused_epoch, source_epoch)?;
                if placement.primary == call.source {
                    let watch = watch.ok_or_else(unavailable)?;
                    return Ok((
                        placement,
                        Some((watch, view.term, leader)),
                        pauses,
                        observed_at,
                    ));
                }
                return Ok((placement, None, pauses, observed_at));
            }
            Ok((placement, None, pauses, observed_at))
        }
        .await;
        #[cfg(feature = "od7-read-trace")]
        {
            wait_trace.0 = None;
        }
        let (placement, local, _pauses, _observed_at) = match refreshed.and_then(|route| {
            self.check_refresh_live(deadline)?;
            Ok(route)
        }) {
            Ok(route) => route,
            Err(error) => {
                #[cfg(feature = "od7-read-trace")]
                if let Some(id) = trace {
                    id.record(serde_json::json!({
                        "stage":"refresh_stopped", "reason":refresh_stop_reason(&error),
                    }));
                }
                return Err(error);
            }
        };
        #[cfg(feature = "od7-read-trace")]
        if let Some(id) = trace {
            id.record(serde_json::json!({
                "stage":"route_refreshed", "epoch":placement.epoch.value(),
                "target":trace_role(&placement.primary),
                "backups":placement.backups.iter().map(trace_role).collect::<Vec<_>>(),
                "expires_at_ms":call.expires_at_ms, "pauses":_pauses,
                "elapsed_ns":(_observed_at - started).as_nanos() as u64,
                "remaining_ns":deadline.saturating_duration_since(_observed_at).as_nanos() as u64,
                "local":local.is_some(),
            }));
        }
        #[cfg(all(test, feature = "od7-read-trace"))]
        let _ = AFTER_REFRESH_TRACE.try_with(|after| after());
        call.target = placement.primary;
        call.epoch = placement.epoch;
        if let Some((watch, term, leader)) = local {
            #[cfg(not(feature = "od7-read-trace"))]
            self.check_refresh_live(deadline)?;
            #[cfg(feature = "od7-read-trace")]
            self.check_refresh_live(deadline).inspect_err(|error| {
                record_refresh_dispatch_refusal(trace, refresh_stop_reason(error));
            })?;
            let execute = self.execute_direct_put(
                &call,
                &placement.backups,
                term,
                leader,
                deadline,
                Some(watch),
            );
            #[cfg(feature = "od7-read-trace")]
            if let Some(id) = trace {
                return m3_reply::REFRESHED_LOCAL_PUT.scope(id, execute).await;
            }
            return execute.await;
        }
        let fingerprint = hash(&call);
        if fingerprint == first_fingerprint {
            return Err(unavailable());
        }
        #[cfg(not(feature = "od7-read-trace"))]
        self.check_refresh_live(deadline)?;
        #[cfg(feature = "od7-read-trace")]
        self.check_refresh_live(deadline).inspect_err(|error| {
            record_refresh_dispatch_refusal(trace, refresh_stop_reason(error));
        })?;
        let send = OwnerSend {
            fingerprint,
            #[cfg(feature = "od7-read-trace")]
            source_epoch: Some(source_epoch),
            #[cfg(feature = "od7-read-trace")]
            parent: Some(first_fingerprint),
        };
        match self.send_owner_once(&call, send, deadline).await {
            CheckedOwnerReply::Finished(outcome) => outcome,
            CheckedOwnerReply::NotStarted { late: true, .. } => Err(deadline_error()),
            CheckedOwnerReply::NotStarted { late: false, .. } => Err(unavailable()),
        }
    }
}

impl<S: RaftLogStore + 'static> ClientDataBackend for RoutedValueBackend<S> {
    fn execute<'a>(&'a self, request: VerifiedClientRequest<'a>) -> ClientBackendFuture<'a> {
        Box::pin(async move {
            let now = Instant::now();
            let deadline = request
                .transport_deadline()
                .unwrap_or(now + OWNER_BUDGET)
                .min(now + OWNER_BUDGET);
            let principal = request.identity().client_id().to_owned();
            let tenant = request.identity().tenant().to_owned();
            self.authorize(&principal, &tenant)?;
            let confirmable = confirmable_put(request.envelope());
            let ((placement, _term), watch, route_leader, source_epoch) = if confirmable {
                let partition = self.route_partition(&tenant, &request.envelope().request)?;
                let (view, watch, leader) = self
                    .owner
                    .watch_initial_put_route(partition)
                    .ok_or_else(unavailable)?;
                let placement = if self.owner.owner_only() && watch.is_some() {
                    if !self.owner.replica.roster_compatible(&view) {
                        return Err(unavailable());
                    }
                    // Raft registration already verified the sole owner in this view.
                    (
                        PartitionPlacement {
                            partition,
                            epoch: view.epoch,
                            primary: self.local_member().clone(),
                            backups: Vec::new(),
                        },
                        view.term,
                    )
                } else {
                    self.placement_at(&view, partition)?
                };
                let source_epoch = (!self.owner.owner_only()
                    && placement.0.primary != *self.local_member())
                .then(|| admitted_epoch(&view, self.local_member()))
                .flatten();
                (placement, watch, leader, source_epoch)
            } else {
                (
                    self.placement_with_term(&tenant, &request.envelope().request)?,
                    None,
                    0,
                    None,
                )
            };
            #[cfg(any(test, feature = "od7-p3"))]
            if !crate::hc2::p3::matches_route(&placement, _term, self.event_scope(), &tenant) {
                return Err(unavailable());
            }
            #[cfg(all(test, feature = "od7-read-trace"))]
            let _ = BEFORE_OWNER_CALL_BUDGET.try_with(|before| before());
            let remaining = deadline
                .saturating_duration_since(Instant::now())
                .as_millis() as u64;
            #[cfg(not(feature = "od7-read-trace"))]
            if remaining == 0 {
                return Err(deadline_error());
            }
            let wall_ms = unix_time_ms();
            #[cfg(test)]
            let wall_ms = OWNER_CALL_WALL_MS.try_with(|ms| *ms).unwrap_or(wall_ms);
            let call = OwnerCall {
                version: OWNER_CALL_VERSION,
                target: placement.primary,
                epoch: placement.epoch,
                source: self.owner.replica.local_member().clone(),
                partition: placement.partition,
                principal,
                tenant,
                expires_at_ms: wall_ms.saturating_add(remaining),
                envelope: request.into_envelope(),
            };
            // The refusal names the route, so the diagnostic build needs the call.
            #[cfg(feature = "od7-read-trace")]
            if remaining == 0 {
                if call.target != call.source {
                    let send = OwnerSend {
                        fingerprint: hash(&call),
                        source_epoch,
                        parent: None,
                    };
                    send.record_before_send_refusal(&call, "expired");
                }
                return Err(deadline_error());
            }
            self.observe_route(call.target != call.source);
            if call.target == call.source {
                if confirmable {
                    return self
                        .execute_direct_put(
                            &call,
                            &placement.backups,
                            _term,
                            route_leader,
                            deadline,
                            watch,
                        )
                        .await;
                }
                return self.execute_at_owner(&call, deadline).await;
            }
            drop(watch);
            let fingerprint = hash(&call);
            let send = OwnerSend {
                fingerprint,
                #[cfg(feature = "od7-read-trace")]
                source_epoch,
                #[cfg(feature = "od7-read-trace")]
                parent: None,
            };
            match self.send_owner_once(&call, send, deadline).await {
                CheckedOwnerReply::Finished(outcome) => outcome,
                CheckedOwnerReply::NotStarted {
                    epoch: refused_epoch,
                    ..
                } => {
                    let source_epoch = source_epoch.ok_or_else(unavailable)?;
                    self.execute_refreshed_put(
                        call,
                        refused_epoch,
                        source_epoch,
                        fingerprint,
                        deadline,
                    )
                    .await
                }
            }
        })
    }
}

fn confirmable_put(envelope: &ClientRequestEnvelope) -> bool {
    envelope.idempotency_key.is_none()
        && matches!(envelope.request, ClientRequest::Put { ttl_ms: None, .. })
}

pub(crate) fn decode_key(key: &StructuredKey) -> Option<Vec<u8>> {
    let [hex] = key.segments() else { return None };
    if hex.is_empty()
        || hex.len() % 2 != 0
        || !hex
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
    {
        return None;
    }
    (0..hex.len())
        .step_by(2)
        .map(|index| u8::from_str_radix(&hex[index..index + 2], 16).ok())
        .collect()
}

pub(crate) fn transport_unavailable() -> CacheError {
    CacheError::Backend("HC/2 IMap owner transport unavailable".into())
}

fn outcome_unknown() -> ClientErrorEnvelope {
    ClientErrorEnvelope::new(
        ClientErrorCode::BackendUnavailable,
        false,
        "HC/2 owner outcome unknown",
    )
}

fn unsupported() -> ClientErrorEnvelope {
    ClientErrorEnvelope::new(
        ClientErrorCode::MalformedFrame,
        false,
        "request is outside the admitted HC/2 IMap scope",
    )
}

fn deadline_error() -> ClientErrorEnvelope {
    ClientErrorEnvelope::new(
        ClientErrorCode::DeadlineExceeded,
        true,
        "HC/2 owner deadline expired",
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn example_put() -> OwnerCall {
        OwnerCall {
            version: OWNER_CALL_VERSION,
            target: PartitionMember {
                node: hydracache::ClusterNodeId::new("owner"),
                generation: hydracache::ClusterGeneration::new(1),
            },
            epoch: ClusterEpoch::new(17),
            source: PartitionMember {
                node: hydracache::ClusterNodeId::new("source"),
                generation: hydracache::ClusterGeneration::new(1),
            },
            partition: PartitionId::new(1),
            principal: "principal".into(),
            tenant: "tenant".into(),
            expires_at_ms: 100,
            envelope: ClientRequestEnvelope::new(
                "request",
                ClientRequest::Put {
                    ns: Namespace::new("orders").unwrap(),
                    key: StructuredKey::new(vec!["01".into()]).unwrap(),
                    dimensions: Vec::new(),
                    value: vec![42],
                    ttl_ms: None,
                },
            ),
        }
    }

    #[test]
    fn plan027_b33c_reserved_message_from_executor() {
        let call = example_put();
        let fingerprint = hash(&call);
        let error = ClientErrorEnvelope::new(
            ClientErrorCode::BackendUnavailable,
            false,
            "imap_owner_not_started_v1 18",
        );
        let reply = OwnerDecision::Finished(Err(error)).encode(fingerprint);
        assert_eq!(reply.outcome, Err(outcome_unknown()));
        assert!(matches!(
            reply.check(&call, fingerprint),
            CheckedOwnerReply::Finished(Err(_))
        ));
    }

    #[test]
    fn plan027_b33c_unexpected_success_is_unknown() {
        let call = example_put();
        let fingerprint = hash(&call);
        let reply = OwnerReply {
            fingerprint,
            outcome: Ok(ClientResponse::Invalidated),
        };
        assert!(matches!(
            reply.check(&call, fingerprint),
            CheckedOwnerReply::Finished(Err(error)) if error == outcome_unknown()
        ));
    }

    #[test]
    fn plan027_b33c_refusal_requires_exact_epoch_and_fingerprint() {
        let call = example_put();
        let fingerprint = hash(&call);
        let reply = |message| OwnerReply {
            fingerprint,
            outcome: Err(ClientErrorEnvelope::new(
                ClientErrorCode::BackendUnavailable,
                false,
                message,
            )),
        };
        let valid = "imap_owner_not_started_v1 18";
        assert!(matches!(
            reply(valid).check(&call, fingerprint),
            CheckedOwnerReply::NotStarted { epoch, late: false } if epoch.value() == 18
        ));
        assert!(matches!(
            reply(valid).check(&call, [0; 32]),
            CheckedOwnerReply::Finished(Err(error)) if error == outcome_unknown()
        ));
        for invalid in [
            "imap_owner_not_started_v1 17",
            "imap_owner_not_started_v1 018",
            "imap_owner_not_started_v1 +18",
            "imap_owner_not_started_v1 -18",
            "imap_owner_not_started_v1  18",
            "imap_owner_not_started_v1 18 ",
            " imap_owner_not_started_v1 18",
            "imap_owner_not_started_v1 18446744073709551616",
            "imap_owner_not_started_v2 18",
        ] {
            // Check the received diagnostic bytes, independently of constructor redaction.
            let mut raw = reply(valid);
            raw.outcome.as_mut().unwrap_err().message = invalid.into();
            assert!(
                matches!(
                    raw.check(&call, fingerprint),
                    CheckedOwnerReply::Finished(Err(error)) if error == outcome_unknown()
                ),
                "{invalid}"
            );
        }
    }

    #[test]
    fn hc2_keys_are_canonical_binary_segments() {
        let key = |parts: &[&str]| {
            StructuredKey::new(parts.iter().map(ToString::to_string).collect()).unwrap()
        };
        assert_eq!(decode_key(&key(&["00ff61"])), Some(vec![0, 255, b'a']));
        for parts in [&["0"][..], &["AB"], &["00", "ff"], &["zz"]] {
            assert_eq!(decode_key(&key(parts)), None);
        }
    }
}
