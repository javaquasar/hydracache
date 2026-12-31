//! Owner execution for the mTLS HC/2 member profile.

use std::sync::{atomic::Ordering, Arc};
use std::time::Duration;

use hydracache::{CacheError, CacheResult, ClusterEpoch, PartitionId};
use hydracache_client_protocol::{
    ClientErrorCode, ClientErrorEnvelope, ClientRequest, ClientRequestEnvelope, Namespace,
    StructuredKey,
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
    AppliedOutcome, AppliedVersion, CheckedPutRoute, PutRouteWatch, ValueBackend,
    WriteReplyDeadline,
};
use crate::value_plane_subscription::{EventPage, EventPoll, ListenerView};

const OWNER_CALL_VERSION: u16 = 1;
const OWNER_BUDGET: Duration = Duration::from_millis(2_000);
const OWNER_EPOCH_WAIT: Duration = Duration::from_millis(95);
const OWNER_EPOCH_PAUSES_MS: [u64; 6] = [5, 10, 20, 20, 20, 20];

// The deployed profile is immutable. Exercise revocation at both test-only
// checkpoints using a replacement backend with the same authorization method.
#[cfg(all(test, feature = "od7-read-trace"))]
tokio::task_local! {
    pub(crate) static ROUTE_PROFILE: tokio::sync::watch::Receiver<Arc<RoutedValueBackend<hydracache_cluster_raft::InMemoryRaftLogStore>>>;
}

#[path = "imap_hc2_bulk_route.rs"]
mod bulk;
pub(crate) use bulk::{BatchExecution, BatchState, OwnerBatchCall, OwnerBatchReply};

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

#[cfg(feature = "od7-read-trace")]
impl OwnerCall {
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

struct ForwardedPutOrigin<'a> {
    peer: &'a str,
    source_epoch: ClusterEpoch,
    backups: &'a [PartitionMember],
    scope: [u8; 32],
}

#[cfg(test)]
tokio::task_local! {
    pub(crate) static BEFORE_FORWARDED_PUT_SNAPSHOT: Box<dyn Fn() + Send>;
    pub(crate) static SAVED_SOURCE_EPOCH: ClusterEpoch;
}

pub(crate) struct RoutedValueBackend<S: RaftLogStore> {
    owner: Arc<ValueBackend<S>>,
    profile: DistributedHc2Config,
    principal: String,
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
        Self {
            owner,
            profile,
            principal,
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
        self.owner.event_scope()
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
        let _admission = self.admit_owner()?;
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
        #[cfg(feature = "od7-read-trace")]
        if let Some(value_sha256) = call.traced_put_value() {
            let id = OwnerFingerprint(fingerprint);
            id.record(serde_json::json!({
                "stage": "received", "partition": call.partition.value(), "epoch": call.epoch.value(),
                "value_sha256": value_sha256,
            }));
            let outcome = ACCEPTED_OWNER_CALL
                .scope(id, self.receive_checked(peer, outer_epoch, &call))
                .await;
            id.record(serde_json::json!({
                "stage": "owner_reply", "kind": m3_reply::owner_reply_kind(&outcome),
            }));
            return OwnerReply {
                fingerprint,
                outcome,
            };
        }
        let outcome = self.receive_checked(peer, outer_epoch, &call).await;
        OwnerReply {
            fingerprint,
            outcome,
        }
    }

    async fn receive_checked(
        &self,
        peer: &str,
        outer_epoch: u64,
        call: &OwnerCall,
    ) -> ClientBackendOutcome {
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
        let (snapshot, watch) =
            if confirmable && self.owner.has_sync_backups() && snapshot.epoch < call.epoch {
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
                for delay_ms in OWNER_EPOCH_PAUSES_MS {
                    let wake = (Instant::now() + Duration::from_millis(delay_ms))
                        .min(wait_end)
                        .min(deadline);
                    let sleep = tokio::time::sleep_until(wake);
                    if let Some(drain) = &mut drain {
                        tokio::select! {
                            biased;
                            _ = drain.wait_for(|draining| *draining) => {
                                #[cfg(feature = "od7-read-trace")]
                                m3_reply::record_admission_refusal(call.epoch, "owner_draining");
                                return Err(owner_draining());
                            }
                            () = sleep => {}
                        }
                    } else {
                        sleep.await;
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
                    if observed_epoch > call.epoch {
                        stale!("call_epoch_behind", observed_epoch);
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
                    if observed_epoch == call.epoch && view.applied_index == view.commit_index {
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
            execution.await
        } else {
            self.execute_at_owner(call, deadline).await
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
            let ((placement, _term), watch, route_leader) = if confirmable {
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
                (placement, watch, leader)
            } else {
                (
                    self.placement_with_term(&tenant, &request.envelope().request)?,
                    None,
                    0,
                )
            };
            #[cfg(any(test, feature = "od7-p3"))]
            if !crate::hc2::p3::matches_route(&placement, _term, self.event_scope(), &tenant) {
                return Err(unavailable());
            }
            let remaining = deadline
                .saturating_duration_since(Instant::now())
                .as_millis() as u64;
            if remaining == 0 {
                return Err(deadline_error());
            }
            let call = OwnerCall {
                version: OWNER_CALL_VERSION,
                target: placement.primary,
                epoch: placement.epoch,
                source: self.owner.replica.local_member().clone(),
                partition: placement.partition,
                principal,
                tenant,
                expires_at_ms: unix_time_ms().saturating_add(remaining),
                envelope: request.into_envelope(),
            };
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
            let transport = self
                .owner
                .value_transport
                .as_ref()
                .ok_or_else(unavailable)?;
            #[cfg(feature = "od7-read-trace")]
            let forward_trace = m3_reply::m3_writer_invocation().and_then(|id| {
                call.traced_put_value()
                    .map(|value_sha256| (id, value_sha256))
            });
            #[cfg(feature = "od7-read-trace")]
            if let Some(((generation, correlation), value_sha256)) = forward_trace {
                OwnerFingerprint(fingerprint).record(serde_json::json!({
                    "stage": "sent", "generation": generation, "correlation": correlation,
                    "partition": call.partition.value(), "epoch": call.epoch.value(),
                    "value_sha256": value_sha256,
                }));
            }
            let reply = timeout_at(deadline, transport.call_owner(&call))
                .await
                .map_err(|_| outcome_unknown())?
                .map_err(|_| outcome_unknown())?;
            if reply.fingerprint != fingerprint {
                return Err(outcome_unknown());
            }
            let reply_expired = confirmable && reply.outcome.is_ok() && Instant::now() >= deadline;
            #[cfg(feature = "od7-read-trace")]
            if let Some(((generation, correlation), _)) = forward_trace {
                OwnerFingerprint(reply.fingerprint).record(serde_json::json!({
                    "stage": "ingress_reply", "generation": generation, "correlation": correlation,
                    "kind": m3_reply::owner_reply_kind(&reply.outcome),
                    "reply_expired": reply_expired,
                }));
            }
            if reply_expired {
                return Err(outcome_unknown());
            }
            reply.outcome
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
