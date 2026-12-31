//! Request-scoped Raft authority for the staged IMap GET backend.

use std::fmt;
use std::future::Future;
use std::num::{NonZeroU32, NonZeroU64};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use hydracache::{ClusterEpoch, PartitionId, ReplicationConfig};
use hydracache_client_protocol::{
    ClientErrorCode, ClientErrorEnvelope, ClientRequest, ClientResponse, Namespace, StructuredKey,
};
use hydracache_client_transport_axum::{
    ClientBackendFuture, ClientBackendOutcome, ClientDataBackend, VerifiedClientRequest,
};
#[cfg(feature = "od7-read-trace")]
use hydracache_cluster_raft::od7_read_trace as trace;
use hydracache_cluster_raft::{
    RaftLogStore, RaftMessageSink, RaftMetadataRuntime, RaftReadIndexError, RaftReadIndexProof,
    RaftReadIndexRequest, RaftWireMessage,
};
use tokio::time::{timeout_at, Instant};

use crate::grid_host::send_raft_messages_with_diagnostics;
use crate::imap_read_barrier::{OwnerReadBarrier, ReadInvocation};
use crate::imap_topology::{PartitionMember, PartitionTopology};
use crate::imap_value_plane::AppliedVersion;

const MAX_READ_WAIT: Duration = Duration::from_millis(500);

/// Admitted scope from the value executor's namespace catalog and partitioner.
#[derive(Debug, Clone, Copy)]
pub struct OwnerReadRoute {
    pub namespace_generation: NonZeroU64,
    pub partition: PartitionId,
}

/// Value progress for a particular namespace and ownership epoch.
#[derive(Debug, Clone, Copy)]
pub struct OwnerReadProgress {
    pub namespace_generation: NonZeroU64,
    pub epoch: ClusterEpoch,
    pub applied_prefix: u64,
    pub required_prefix: u64,
}

/// A held lane guard covering the final progress check and lookup. Mutations
/// and local ownership transitions must use this lane too. It must not reenter Raft.
pub trait OwnerReadLane {
    fn progress(&self) -> OwnerReadProgress;

    fn prove_prefix(
        &mut self,
        _snapshot: &hydracache_cluster_raft::RaftPartitionSnapshot,
    ) -> Result<OwnerReadProgress, ClientErrorEnvelope> {
        Ok(self.progress())
    }

    fn lookup(&self, key: &StructuredKey) -> ClientBackendOutcome;

    fn lookup_ttl(&self, _key: &StructuredKey) -> ClientBackendOutcome {
        Err(unavailable())
    }
}

/// Local value executor required by the owner backend. Routing admits the
/// authenticated tenant and resolves the current namespace incarnation and
/// partition. Acquisition must not read the key or materialize a value.
pub trait OwnerReadValues: Send + Sync + 'static {
    type Lane<'a>: OwnerReadLane
    where
        Self: 'a;

    fn route(
        &self,
        tenant: &str,
        namespace: &Namespace,
        key: &StructuredKey,
    ) -> Option<OwnerReadRoute>;

    fn try_lock_lane(&self, invocation: &ReadInvocation<'_>) -> Option<Self::Lane<'_>>;

    /// Only executors with cancellation-safe exclusion opt into waiting.
    /// A staged executor may have a non-Send guard: acquire it on the last
    /// poll, then use it synchronously without crossing another await.
    fn acquire_lane<'a>(
        &'a self,
        invocation: &ReadInvocation<'_>,
        _deadline: Instant,
    ) -> impl std::future::Future<Output = Option<Self::Lane<'a>>> + Send {
        async move { self.try_lock_lane(invocation) }
    }
}

/// Staged GET-only backend using the normal HC/1 and HC/2 dispatcher. Assembly
/// requires an explicit value executor and never grants public member readiness.
pub struct RaftOwnerReadBackend<S: RaftLogStore, V> {
    raft: Arc<RaftMetadataRuntime<S>>,
    transport: Arc<dyn RaftMessageSink>,
    values: V,
    local: PartitionMember,
    partition_count: NonZeroU32,
    replication: ReplicationConfig,
    next_invocation: AtomicU64,
}

impl<S: RaftLogStore, V> fmt::Debug for RaftOwnerReadBackend<S, V> {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("RaftOwnerReadBackend")
            .field("local", &self.local)
            .finish_non_exhaustive()
    }
}

impl<S: RaftLogStore, V: OwnerReadValues> RaftOwnerReadBackend<S, V> {
    pub fn new(
        raft: Arc<RaftMetadataRuntime<S>>,
        transport: Arc<dyn RaftMessageSink>,
        values: V,
        local: PartitionMember,
        partition_count: NonZeroU32,
        replication: ReplicationConfig,
    ) -> Self {
        Self {
            raft,
            transport,
            values,
            local,
            partition_count,
            replication,
            next_invocation: AtomicU64::new(1),
        }
    }

    async fn read(&self, request: VerifiedClientRequest<'_>) -> ClientBackendOutcome {
        let envelope = request.envelope();
        let now = Instant::now();
        let deadline = request
            .transport_deadline()
            .unwrap_or_else(|| {
                let budget = envelope
                    .deadline_ms
                    .map(Duration::from_millis)
                    .unwrap_or(MAX_READ_WAIT);
                now + budget.min(MAX_READ_WAIT)
            })
            .min(now + MAX_READ_WAIT);
        self.read_at(
            request.identity().tenant(),
            &envelope.request,
            deadline,
            None,
        )
        .await
    }

    pub(crate) async fn read_at(
        &self,
        tenant: &str,
        request: &ClientRequest,
        deadline: Instant,
        routed_epoch: Option<ClusterEpoch>,
    ) -> ClientBackendOutcome {
        self.read_at_proven(tenant, request, deadline, routed_epoch)
            .await
            .map(|(response, _)| response)
    }

    pub(crate) async fn read_at_proven(
        &self,
        tenant: &str,
        request: &ClientRequest,
        deadline: Instant,
        routed_epoch: Option<ClusterEpoch>,
    ) -> Result<(ClientResponse, AppliedVersion), ClientErrorEnvelope> {
        #[cfg(feature = "od7-read-trace")]
        let started = trace::start();
        let (ns, key, ttl) = match request {
            ClientRequest::Get { ns, key } => (ns, key, false),
            ClientRequest::GetTtl { ns, key } => (ns, key, true),
            _ => {
                return Err(ClientErrorEnvelope::new(
                    ClientErrorCode::BackendUnavailable,
                    false,
                    "the owner-read backend only supports value and TTL reads",
                ))
            }
        };
        let deadline = deadline.min(Instant::now() + MAX_READ_WAIT);
        #[cfg(feature = "od7-read-trace")]
        crate::imap_od7_lane_probe::deadline("h2_get_effective_deadline", deadline);
        check_deadline(deadline)?;

        let route = self.values.route(tenant, ns, key).ok_or_else(unavailable)?;
        let invocation_id = self
            .next_invocation
            .fetch_update(Ordering::Relaxed, Ordering::Relaxed, |id| id.checked_add(1))
            .ok()
            .and_then(NonZeroU64::new)
            .ok_or_else(unavailable)?;
        let invocation = ReadInvocation {
            invocation_id,
            tenant,
            namespace: ns.as_str(),
            namespace_generation: route.namespace_generation,
            partition: route.partition,
        };

        let snapshot = self.raft.partition_snapshot().ok_or_else(unavailable)?;
        let (term, epoch) = (snapshot.term, snapshot.epoch);
        if routed_epoch.is_some_and(|routed| routed != epoch) {
            return Err(unavailable());
        }
        let placement =
            PartitionTopology::from_snapshot(snapshot, self.partition_count, self.replication)
                .and_then(|topology| topology.placement(invocation.partition))
                .map_err(|_| unavailable())?;
        if placement.primary != self.local {
            return Err(unavailable());
        }
        check_deadline(deadline)?;

        #[cfg(feature = "od7-read-trace")]
        let routing_ns = trace::elapsed_ns(started);
        #[cfg(feature = "od7-read-trace")]
        let quorum_started = trace::start();
        let proof = request_read_index(&self.raft, &self.transport, deadline).await?;
        #[cfg(test)]
        crate::hc2::p3::after_proof({
            #[cfg(feature = "od7-read-trace")]
            {
                u128::from_be_bytes(proof.trace_context())
            }
            #[cfg(not(feature = "od7-read-trace"))]
            {
                u128::from(invocation_id.get())
            }
        })
        .await;
        #[cfg(feature = "od7-read-trace")]
        let context = proof.trace_context();
        #[cfg(feature = "od7-read-trace")]
        trace::h6::event(
            "owner_proof_received",
            context,
            format_args!(
                "{}\t{}\t{}",
                invocation.partition.value(),
                epoch.value(),
                invocation_id,
            ),
        );
        #[cfg(feature = "od7-read-trace")]
        if crate::imap_od7_lane_probe::active() || trace::ax42_marked() {
            crate::hc2::od7_invocation_stage(
                "h2_get_read_index_context",
                format_args!("{:032x}", u128::from_be_bytes(context)),
            );
        }
        #[cfg(feature = "od7-read-trace")]
        let quorum_ns = trace::elapsed_ns(quorum_started);
        #[cfg(feature = "od7-read-trace")]
        crate::hc2::od7_invocation_stage("hc2_read_quorum", format_args!("{quorum_ns}"));
        #[cfg(feature = "od7-read-trace")]
        crate::imap_od7_lane_probe::deadline("h2_read_proof_remaining", deadline);
        #[cfg(feature = "od7-read-trace")]
        crate::imap_od7_lane_probe::barrier("h2_read_proof")
            .await
            .map_err(|_| unavailable())?;

        #[cfg(feature = "od7-read-trace")]
        crate::imap_od7_lane_probe::deadline("h2_read_remaining", deadline);
        check_deadline(deadline)?;
        // Lock order is value lane, then Raft apply lock. No await or Raft
        // reentry is allowed while reading the value under both guards.
        #[cfg(feature = "od7-read-trace")]
        let lane_started = trace::start();
        // GetTtl shares the proof path but keeps its nonblocking policy.
        let lane = if ttl {
            self.values.try_lock_lane(&invocation)
        } else {
            self.values.acquire_lane(&invocation, deadline).await
        };
        #[cfg(feature = "od7-read-trace")]
        crate::imap_od7_lane_probe::deadline("h2_read_lane_remaining", deadline);
        // A ready guard may win the same poll as the timeout. The original
        // deadline still wins, even before inspecting the request's proof.
        check_deadline(deadline)?;
        let mut lane = lane.ok_or_else(unavailable)?;
        #[cfg(feature = "od7-read-trace")]
        let lane_ns = trace::elapsed_ns(lane_started);
        #[cfg(feature = "od7-read-trace")]
        let mut prefix_ns = 0;
        #[cfg(feature = "od7-read-trace")]
        let mut lookup_ns = 0;
        let result = proof
            .with_snapshot(|snapshot, index| {
                check_deadline(deadline)?;
                #[cfg(feature = "od7-read-trace")]
                let prefix_started = trace::start();
                #[cfg(feature = "od7-read-trace")]
                trace::h6::event("value_prefix_start", context, format_args!("{index}"));
                let progress = lane.prove_prefix(&snapshot);
                #[cfg(feature = "od7-read-trace")]
                match &progress {
                    Ok(progress) => trace::h6::event(
                        "value_prefix_finish",
                        context,
                        format_args!(
                            "ok\t{}\t{}\t{}",
                            progress.epoch.value(),
                            progress.applied_prefix,
                            progress.required_prefix,
                        ),
                    ),
                    Err(_) => trace::h6::event(
                        "value_prefix_finish",
                        context,
                        format_args!("unavailable"),
                    ),
                }
                let progress = progress?;
                #[cfg(feature = "od7-read-trace")]
                {
                    prefix_ns = trace::elapsed_ns(prefix_started);
                }
                if progress.epoch != epoch
                    || progress.namespace_generation != invocation.namespace_generation
                {
                    return Err(unavailable());
                }
                let version = snapshot
                    .value_prefixes
                    .get(&invocation.partition)
                    .copied()
                    .map(Into::into)
                    .unwrap_or(AppliedVersion { epoch, version: 0 });
                let topology = PartitionTopology::from_snapshot(
                    snapshot,
                    self.partition_count,
                    self.replication,
                )
                .map_err(|_| unavailable())?;
                let response = OwnerReadBarrier {
                    invocation,
                    term,
                    epoch,
                    owner: placement.primary,
                    quorum_index: index,
                    required_value_prefix: progress.required_prefix,
                }
                .lookup(
                    &invocation,
                    &topology,
                    &self.local,
                    progress.applied_prefix,
                    0,
                    || {
                        check_deadline(deadline)?;
                        #[cfg(feature = "od7-read-trace")]
                        crate::imap_od7_lane_probe::deadline("h2_read_lookup", deadline);
                        #[cfg(feature = "od7-read-trace")]
                        let lookup_started = trace::start();
                        #[cfg(feature = "od7-read-trace")]
                        trace::h6::event("lookup_start", context, format_args!("{ttl}"));
                        let result = if ttl {
                            lane.lookup_ttl(key)
                        } else {
                            lane.lookup(key)
                        };
                        #[cfg(feature = "od7-read-trace")]
                        {
                            trace::h6::event(
                                "lookup_finish",
                                context,
                                format_args!("{}", result.is_ok()),
                            );
                            lookup_ns = trace::elapsed_ns(lookup_started);
                        }
                        result
                    },
                )
                .map_err(|_| unavailable())??;
                Ok((response, version))
            })
            .map_err(|_| {
                #[cfg(feature = "od7-read-trace")]
                crate::imap_od7_lane_probe::deadline("h2_read_fenced", deadline);
                unavailable()
            })?;
        #[cfg(feature = "od7-read-trace")]
        trace::h6::event(
            "owner_read_finish",
            context,
            format_args!("{}", result.is_ok()),
        );
        #[cfg(feature = "od7-read-trace")]
        trace::record(
            "owner_read",
            Some(context),
            format_args!(
                "{}\t{}\t{routing_ns}\t{quorum_ns}\t{lane_ns}\t{prefix_ns}\t{lookup_ns}",
                result.is_ok(),
                trace::elapsed_ns(started)
            ),
        );
        result
    }
}

#[cfg(all(test, feature = "od7-read-trace"))]
tokio::task_local! {
    pub(crate) static CAPTURE_INITIAL: std::sync::Arc<std::sync::OnceLock<hydracache_cluster_raft::ReadIndexObservation>>;
}

#[cfg(feature = "od7-read-trace")]
#[path = "imap_owner_read_m3.rs"]
pub(crate) mod m3_read_trace;

#[cfg(feature = "od7-read-trace")]
pub(crate) async fn request_owner_put_read_index<'a, S: RaftLogStore>(
    raft: &'a RaftMetadataRuntime<S>,
    transport: &Arc<dyn RaftMessageSink>,
    deadline: Instant,
) -> Result<RaftReadIndexProof<'a, S>, ClientErrorEnvelope> {
    request_read_index_inner(raft, transport, deadline, m3_read_trace::Attempt::start()).await
}

#[cfg(not(feature = "od7-read-trace"))]
pub(crate) async fn request_read_index<'a, S: RaftLogStore>(
    raft: &'a RaftMetadataRuntime<S>,
    transport: &Arc<dyn RaftMessageSink>,
    deadline: Instant,
) -> Result<RaftReadIndexProof<'a, S>, ClientErrorEnvelope> {
    read_index_attempt(
        transport,
        deadline,
        false,
        || raft.begin_read_index(),
        RaftReadIndexRequest::complete,
    )
    .await
    .map_err(Into::into)
}

#[cfg(feature = "od7-read-trace")]
pub(crate) async fn request_read_index<'a, S: RaftLogStore>(
    raft: &'a RaftMetadataRuntime<S>,
    transport: &Arc<dyn RaftMessageSink>,
    deadline: Instant,
) -> Result<RaftReadIndexProof<'a, S>, ClientErrorEnvelope> {
    request_read_index_inner(raft, transport, deadline, None).await
}

#[cfg(feature = "od7-read-trace")]
async fn request_read_index_inner<'a, S: RaftLogStore>(
    raft: &'a RaftMetadataRuntime<S>,
    transport: &Arc<dyn RaftMessageSink>,
    deadline: Instant,
    m3: Option<m3_read_trace::Attempt<'_>>,
) -> Result<RaftReadIndexProof<'a, S>, ClientErrorEnvelope> {
    observed_read_index_attempt(
        transport,
        deadline,
        |observe| {
            if observe {
                raft.begin_read_index_observed()
            } else {
                raft.begin_read_index()
            }
        },
        RaftReadIndexRequest::complete,
        m3,
        None,
    )
    .await
    .map_err(Into::into)
}

#[cfg(feature = "od7-read-trace")]
async fn observed_read_index_attempt<'a, S, F, E>(
    transport: &Arc<dyn RaftMessageSink>,
    deadline: Instant,
    begin: impl FnOnce(
        bool,
    ) -> Result<
        (RaftReadIndexRequest<'a, S>, Vec<RaftWireMessage>),
        RaftReadIndexError,
    >,
    complete: impl FnOnce(RaftReadIndexRequest<'a, S>) -> F,
    mut m3: Option<m3_read_trace::Attempt<'_>>,
    put_attempt: Option<bool>,
) -> Result<RaftReadIndexProof<'a, S>, ReadIndexAttemptError<E>>
where
    S: RaftLogStore,
    F: Future<Output = Result<RaftReadIndexProof<'a, S>, E>>,
{
    #[cfg(test)]
    let capture = (put_attempt != Some(false))
        .then(|| CAPTURE_INITIAL.try_with(Arc::clone).ok())
        .flatten();
    let observe = m3.is_some();
    #[cfg(test)]
    let observe = observe || capture.is_some();
    let result = read_index_attempt(
        transport,
        deadline,
        put_attempt.is_some(),
        || {
            let (request, outbound) = begin(observe).inspect_err(|error| {
                if let Some(attempt) = &mut m3 {
                    attempt.begin_failed(error);
                }
            })?;
            if observe {
                let observation = request.trace_observation().expect("observed ReadIndex");
                if let Some(attempt) = &mut m3 {
                    attempt.issued(observation.clone());
                }
                #[cfg(test)]
                if let Some(slot) = &capture {
                    assert!(slot.set(observation).is_ok());
                }
            }
            Ok((request, outbound))
        },
        complete,
    )
    .await;
    if let Some(attempt) = m3 {
        attempt.finish(&result);
    }
    #[cfg(test)]
    if matches!(result, Err(ReadIndexAttemptError::Deadline)) {
        if let Some(observation) = capture.as_ref().and_then(|slot| slot.get()) {
            observation.mark_caller_timeout();
        }
    }
    result
}

pub(crate) enum InitialPutRead<'a, 'w, S: RaftLogStore> {
    First(
        ClusterEpoch,
        Option<&'w hydracache_cluster_raft::RaftPutWatch<'a, S>>,
    ),
    Observed(&'w hydracache_cluster_raft::RaftPutWatch<'a, S>),
    Refresh(Box<hydracache_cluster_raft::RaftReadIndexRefresh<'a, S>>),
}

const FIRST_AUTHORITY_PAUSE: Duration = Duration::from_millis(5);
const MAX_AUTHORITY_PAUSE: Duration = Duration::from_millis(20);

pub(crate) struct PutAuthorityWait {
    delay: Duration,
    #[cfg(feature = "od7-read-trace")]
    elapsed: (u64, u64),
}

#[cfg(feature = "od7-read-trace")]
#[derive(Debug, serde::Serialize)]
pub(crate) struct InitialAuthorityPause {
    after_context: Option<String>,
    started_remaining_ns: i64,
    scheduled_remaining_ns: i64,
    woke_remaining_ns: i64,
}

#[cfg(feature = "od7-read-trace")]
fn signed_remaining_ns(deadline: Instant, at: Instant) -> i64 {
    let ns = |duration: Duration| duration.as_nanos().min(i64::MAX as u128) as i64;
    if at > deadline {
        -ns(at - deadline)
    } else {
        ns(deadline - at)
    }
}

impl Default for PutAuthorityWait {
    fn default() -> Self {
        Self {
            delay: FIRST_AUTHORITY_PAUSE,
            #[cfg(feature = "od7-read-trace")]
            elapsed: (0, 0),
        }
    }
}

impl PutAuthorityWait {
    pub(crate) async fn pause(&mut self, deadline: Instant) {
        let started = Instant::now();
        self.pause_until(started, self.wake_at(started, deadline))
            .await;
    }

    fn wake_at(&self, started: Instant, deadline: Instant) -> Instant {
        (started + self.delay).min(deadline)
    }

    async fn pause_until(&mut self, started: Instant, wake_at: Instant) {
        tokio::time::sleep_until(wake_at).await;
        self.delay = (self.delay * 2).min(MAX_AUTHORITY_PAUSE);
        #[cfg(not(feature = "od7-read-trace"))]
        let _ = started;
        #[cfg(feature = "od7-read-trace")]
        {
            self.elapsed.0 += 1;
            self.elapsed.1 += started.elapsed().as_nanos().min(u64::MAX as u128) as u64;
        }
    }

    pub(crate) fn ready(&mut self) {
        self.delay = FIRST_AUTHORITY_PAUSE;
    }

    #[cfg(feature = "od7-read-trace")]
    pub(crate) fn take_elapsed(&mut self) -> (u64, u64) {
        std::mem::take(&mut self.elapsed)
    }
}

/// Obtain the initial proof for a routed unconditional PUT, using only
/// refresh permits recorded by Raft and reauthorizing each new request.
#[allow(clippy::too_many_arguments)]
pub(crate) async fn request_initial_put_read_index<'a, S: RaftLogStore>(
    raft: &'a RaftMetadataRuntime<S>,
    transport: &Arc<dyn RaftMessageSink>,
    deadline: Instant,
    mut read: InitialPutRead<'a, '_, S>,
    mut remaining_issues: Option<&mut u8>,
    mut allow_refresh: impl FnMut(ClusterEpoch, u64, bool) -> bool,
    allow_observed: impl Fn(&hydracache_cluster_raft::RaftPartitionSnapshot) -> bool + Sync,
    #[cfg(feature = "od7-read-trace")] trace: (
        impl FnMut(&hydracache_cluster_raft::RaftReadIndexRefresh<'a, S>),
        &mut Vec<InitialAuthorityPause>,
    ),
) -> Result<RaftReadIndexProof<'a, S>, ClientErrorEnvelope> {
    #[cfg(feature = "od7-read-trace")]
    let (mut on_refresh, waits) = trace;
    let mut pause = PutAuthorityWait::default();
    let mut waited = false;
    loop {
        if waited && Instant::now() >= deadline {
            return Err(deadline_exceeded());
        }
        let observed = match &read {
            InitialPutRead::Observed(..) => true,
            InitialPutRead::Refresh(refresh) => refresh.observed_initial(),
            InitialPutRead::First(..) => false,
        };
        #[cfg(feature = "od7-read-trace")]
        let (attempt, first) = match &read {
            InitialPutRead::First(..) => (m3_read_trace::Attempt::start(), true),
            InitialPutRead::Observed(..) => (m3_read_trace::Attempt::start_initial(), true),
            InitialPutRead::Refresh(refresh) => {
                on_refresh(refresh);
                (m3_read_trace::Attempt::refresh(refresh, deadline), false)
            }
        };
        if let InitialPutRead::Refresh(refresh) = &read {
            let refusal: Option<ReadIndexAttemptError<()>> = if Instant::now() >= deadline {
                Some(ReadIndexAttemptError::Deadline)
            } else if !observed
                && !allow_refresh(
                    refresh.epoch(),
                    refresh.leader_id(),
                    refresh.changes_epoch(),
                )
            {
                Some(ReadIndexAttemptError::Begin)
            } else {
                None
            };
            if let Some(refusal) = refusal {
                let error = if matches!(refusal, ReadIndexAttemptError::Deadline) {
                    deadline_exceeded()
                } else {
                    unavailable()
                };
                #[cfg(feature = "od7-read-trace")]
                if let Some(mut attempt) = attempt {
                    if matches!(refusal, ReadIndexAttemptError::Begin) {
                        attempt.begin_failed(&RaftReadIndexError::Unavailable);
                    }
                    attempt.finish::<(), ()>(&Err(refusal));
                }
                return Err(error);
            }
        }
        let mut current = Some(read);
        let begin = |#[cfg_attr(not(feature = "od7-read-trace"), allow(unused_variables))]
                     observe| {
            if remaining_issues.as_deref() == Some(&0) {
                return Err(RaftReadIndexError::Busy);
            }
            let issued = match current.as_ref().expect("initial PUT request") {
                InitialPutRead::Observed(watch) => raft.begin_observed_initial_put(
                    watch,
                    deadline,
                    waited,
                    &allow_observed,
                    #[cfg(feature = "od7-read-trace")]
                    observe,
                ),
                InitialPutRead::Refresh(refresh) if observed => refresh.begin_observed_initial(
                    deadline,
                    waited,
                    &allow_observed,
                    #[cfg(feature = "od7-read-trace")]
                    observe,
                ),
                _ => match current.take().expect("legacy initial PUT request") {
                    InitialPutRead::Refresh(refresh) => {
                        #[cfg(feature = "od7-read-trace")]
                        if observe {
                            return refresh.begin_observed();
                        }
                        refresh.begin()
                    }
                    InitialPutRead::First(epoch, Some(watch)) => raft
                        .begin_watched_initial_put_read_index(
                            epoch,
                            watch,
                            #[cfg(feature = "od7-read-trace")]
                            observe,
                        ),
                    InitialPutRead::First(epoch, None) => {
                        #[cfg(feature = "od7-read-trace")]
                        if observe {
                            return raft.begin_initial_put_read_index_observed(epoch);
                        }
                        raft.begin_initial_put_read_index(epoch)
                    }
                    InitialPutRead::Observed(..) => unreachable!("handled observed request"),
                },
            };
            if issued.is_ok() {
                if let Some(remaining) = remaining_issues.as_deref_mut() {
                    *remaining -= 1;
                }
            }
            issued
        };
        #[cfg(feature = "od7-read-trace")]
        let result = observed_read_index_attempt(
            transport,
            deadline,
            begin,
            RaftReadIndexRequest::complete_initial_put,
            attempt,
            Some(first),
        )
        .await;
        #[cfg(not(feature = "od7-read-trace"))]
        let result = {
            let mut begin = begin;
            read_index_attempt(
                transport,
                deadline,
                true,
                || begin(false),
                RaftReadIndexRequest::complete_initial_put,
            )
            .await
        };
        match result {
            Err(ReadIndexAttemptError::Complete(Some(refresh))) => {
                pause.ready();
                waited = false;
                read = InitialPutRead::Refresh(Box::new(refresh));
            }
            Err(ReadIndexAttemptError::WaitForPutLeader) if observed => {
                read = current.expect("unissued observed initial PUT request");
                #[cfg(not(feature = "od7-read-trace"))]
                pause.pause(deadline).await;
                #[cfg(feature = "od7-read-trace")]
                {
                    let started = Instant::now();
                    let wake_at = pause.wake_at(started, deadline);
                    pause.pause_until(started, wake_at).await;
                    let woke = Instant::now();
                    waits.push(InitialAuthorityPause {
                        after_context: match &read {
                            InitialPutRead::Refresh(permit) => {
                                Some(m3_read_trace::context_hex(permit.trace_previous_context()))
                            }
                            _ => None,
                        },
                        started_remaining_ns: signed_remaining_ns(deadline, started),
                        scheduled_remaining_ns: signed_remaining_ns(deadline, wake_at),
                        woke_remaining_ns: signed_remaining_ns(deadline, woke),
                    });
                }
                waited = true;
            }
            Ok(_) if Instant::now() >= deadline => return Err(deadline_exceeded()),
            result => return result.map_err(ClientErrorEnvelope::from),
        }
    }
}

pub(crate) async fn request_put_confirmation<'a, S: RaftLogStore>(
    watch: &hydracache_cluster_raft::RaftPutWatch<'a, S>,
    candidate: &mut hydracache_cluster_raft::RaftPutCandidate,
    transport: &Arc<dyn RaftMessageSink>,
    deadline: Instant,
    #[cfg(feature = "od7-read-trace")] trace: Option<(
        &str,
        &mut crate::imap_value_plane::confirmation_trace::ConfirmationAttempt,
    )>,
) -> Result<RaftReadIndexProof<'a, S>, ClientErrorEnvelope> {
    #[cfg(feature = "od7-read-trace")]
    {
        let m3 = trace.and_then(|(context, attempt)| {
            let read = m3_read_trace::Attempt::confirmation(
                context,
                attempt.attempt,
                &mut attempt.context,
            );
            attempt.read_index_entered = read.is_some();
            if let Some(authority) = &mut attempt.authority {
                authority.read_remaining_ns = read.as_ref().map(|_| {
                    deadline
                        .saturating_duration_since(Instant::now())
                        .as_nanos()
                        .min(u64::MAX as u128) as u64
                });
            }
            read
        });
        observed_read_index_attempt(
            transport,
            deadline,
            |observe| watch.begin_confirmation(candidate, observe),
            RaftReadIndexRequest::complete,
            m3,
            Some(false),
        )
        .await
        .map_err(ClientErrorEnvelope::from)
    }
    #[cfg(not(feature = "od7-read-trace"))]
    read_index_attempt(
        transport,
        deadline,
        true,
        || watch.begin_confirmation(candidate, false),
        RaftReadIndexRequest::complete,
    )
    .await
    .map_err(ClientErrorEnvelope::from)
}

pub(crate) async fn request_predecessor_read_index<'a, S: RaftLogStore>(
    raft: &'a RaftMetadataRuntime<S>,
    transport: &Arc<dyn RaftMessageSink>,
    deadline: Instant,
    #[cfg(feature = "od7-read-trace")] mut trace: Option<(
        &str,
        &mut crate::imap_value_plane::confirmation_trace::PredecessorRead,
    )>,
) -> Result<RaftReadIndexProof<'a, S>, ClientErrorEnvelope> {
    #[cfg(feature = "od7-read-trace")]
    let result = {
        let m3 = trace.as_mut().and_then(|(context, record)| {
            m3_read_trace::Attempt::continuation(context, 0, &mut record.context)
        });
        observed_read_index_attempt(
            transport,
            deadline,
            |observe| {
                if observe {
                    raft.begin_read_index_observed()
                } else {
                    raft.begin_read_index()
                }
            },
            RaftReadIndexRequest::complete,
            m3,
            Some(false),
        )
        .await
    };
    #[cfg(not(feature = "od7-read-trace"))]
    let result = read_index_attempt(
        transport,
        deadline,
        true,
        || raft.begin_read_index(),
        RaftReadIndexRequest::complete,
    )
    .await;
    if Instant::now() >= deadline {
        #[cfg(feature = "od7-read-trace")]
        if let Some((_, record)) = trace {
            record.deadline_expired = true;
        }
        return Err(deadline_exceeded());
    }
    let proof = result.map_err(ClientErrorEnvelope::from)?;
    #[cfg(feature = "od7-read-trace")]
    if let Some((_, record)) = trace {
        record.proof_index = Some(proof.trace_confirmation().0);
        record
            .context
            .get_or_insert_with(|| m3_read_trace::context_hex(proof.trace_context()));
    }
    Ok(proof)
}

pub(crate) async fn request_put_continuation<'a, S: RaftLogStore>(
    watch: &hydracache_cluster_raft::RaftPutWatch<'a, S>,
    permit: &mut hydracache_cluster_raft::RaftPutContinuation,
    transport: &Arc<dyn RaftMessageSink>,
    deadline: Instant,
    #[cfg(feature = "od7-read-trace")] trace: Option<(
        &str,
        &mut crate::imap_value_plane::confirmation_trace::ContinuationAttempt,
    )>,
) -> Result<RaftReadIndexProof<'a, S>, ClientErrorEnvelope> {
    #[cfg(feature = "od7-read-trace")]
    {
        let m3 = trace.and_then(|(context, attempt)| {
            m3_read_trace::Attempt::continuation(context, attempt.attempt, &mut attempt.context)
        });
        observed_read_index_attempt(
            transport,
            deadline,
            |observe| watch.begin_continuation(permit, observe),
            RaftReadIndexRequest::complete,
            m3,
            Some(false),
        )
        .await
        .map_err(ClientErrorEnvelope::from)
    }
    #[cfg(not(feature = "od7-read-trace"))]
    read_index_attempt(
        transport,
        deadline,
        true,
        || watch.begin_continuation(permit, false),
        RaftReadIndexRequest::complete,
    )
    .await
    .map_err(ClientErrorEnvelope::from)
}

pub(crate) fn request_put_redelivery<'a, 'b, S: RaftLogStore>(
    watch: &'b hydracache_cluster_raft::RaftPutWatch<'a, S>,
    permit: &'b mut hydracache_cluster_raft::RaftPutRedelivery,
    transport: &'b Arc<dyn RaftMessageSink>,
    deadline: Instant,
) -> impl Future<Output = Result<RaftReadIndexProof<'a, S>, ClientErrorEnvelope>> + 'b {
    #[cfg(feature = "od7-read-trace")]
    let request = {
        // Record entry even if the interrupt wins before the first poll.
        let m3 = m3_read_trace::Attempt::redelivery(permit);
        observed_read_index_attempt(
            transport,
            deadline,
            move |observe| watch.begin_redelivery(permit, observe),
            RaftReadIndexRequest::complete,
            m3,
            Some(false),
        )
    };
    #[cfg(not(feature = "od7-read-trace"))]
    let request = read_index_attempt(
        transport,
        deadline,
        true,
        move || watch.begin_redelivery(permit, false),
        RaftReadIndexRequest::complete,
    );
    async move { request.await.map_err(ClientErrorEnvelope::from) }
}

enum ReadIndexAttemptError<E> {
    Begin,
    WaitForPutLeader,
    Complete(E),
    Deadline,
}

impl<E> From<ReadIndexAttemptError<E>> for ClientErrorEnvelope {
    fn from(error: ReadIndexAttemptError<E>) -> Self {
        match error {
            ReadIndexAttemptError::Begin
            | ReadIndexAttemptError::WaitForPutLeader
            | ReadIndexAttemptError::Complete(_) => unavailable(),
            ReadIndexAttemptError::Deadline => deadline_exceeded(),
        }
    }
}

async fn read_index_attempt<'a, S, F, E>(
    transport: &Arc<dyn RaftMessageSink>,
    deadline: Instant,
    check_before_issue: bool,
    begin: impl FnOnce() -> Result<
        (RaftReadIndexRequest<'a, S>, Vec<RaftWireMessage>),
        RaftReadIndexError,
    >,
    complete: impl FnOnce(RaftReadIndexRequest<'a, S>) -> F,
) -> Result<RaftReadIndexProof<'a, S>, ReadIndexAttemptError<E>>
where
    S: RaftLogStore,
    F: Future<Output = Result<RaftReadIndexProof<'a, S>, E>>,
{
    #[cfg(feature = "od7-read-trace")]
    let wait_started = trace::start();
    #[cfg(feature = "od7-read-trace")]
    let mut context = None;
    let result = timeout_at(deadline, async {
        #[cfg(feature = "od7-read-trace")]
        let request_started = trace::h6::now();
        if check_before_issue && Instant::now() >= deadline {
            return Err(ReadIndexAttemptError::Deadline);
        }
        let (pending, outbound) = begin().map_err(|error| match error {
            RaftReadIndexError::WaitForPutLeader => ReadIndexAttemptError::WaitForPutLeader,
            RaftReadIndexError::Unavailable if check_before_issue && Instant::now() >= deadline => {
                ReadIndexAttemptError::Deadline
            }
            _ => ReadIndexAttemptError::Begin,
        })?;
        #[cfg(feature = "od7-read-trace")]
        {
            let pending_context = pending.trace_context();
            context = Some(pending_context);
            if let Some(stamp) = request_started {
                if let Some((generation, correlation)) = crate::hc2::od7_invocation_identity() {
                    trace::h6::event_at(
                        stamp,
                        "owner_wait_invocation",
                        pending_context,
                        format_args!("{generation}\t{correlation}"),
                    );
                } else {
                    trace::h6::event_at(
                        stamp,
                        "owner_wait_invocation",
                        pending_context,
                        format_args!("-\t-"),
                    );
                }
            }
        }
        let sending = send_raft_messages_with_diagnostics(transport, outbound, None);
        let proof = complete(pending);
        tokio::pin!(proof);
        // A failed peer send can coexist with a successful quorum.
        let result = tokio::select! {
            result = &mut proof => result,
            _ = sending => proof.await,
        };
        result.map_err(ReadIndexAttemptError::Complete)
    })
    .await;
    #[cfg(feature = "od7-read-trace")]
    {
        if result.is_err() {
            crate::imap_od7_lane_probe::deadline("h2_read_index_expired", deadline);
        }
        let stage = match &result {
            Ok(Ok(_)) => "index_done",
            Ok(Err(_)) => "index_unavailable",
            Err(_) => "index_timeout",
        };
        if let Some(context) = context {
            trace::h6::event("owner_wait_return", context, format_args!("{stage}"));
        }
        trace::record(
            stage,
            context,
            format_args!("{}", trace::elapsed_ns(wait_started)),
        );
    }
    result.map_err(|_| ReadIndexAttemptError::Deadline)?
}

impl<S: RaftLogStore + 'static, V: OwnerReadValues> ClientDataBackend
    for RaftOwnerReadBackend<S, V>
{
    fn execute<'a>(&'a self, request: VerifiedClientRequest<'a>) -> ClientBackendFuture<'a> {
        Box::pin(self.read(request))
    }
}

pub(crate) fn unavailable() -> ClientErrorEnvelope {
    ClientErrorEnvelope::new(
        ClientErrorCode::BackendUnavailable,
        true,
        "IMap owner read authority is unavailable",
    )
}

fn check_deadline(deadline: Instant) -> Result<(), ClientErrorEnvelope> {
    if Instant::now() >= deadline {
        #[cfg(feature = "od7-read-trace")]
        crate::imap_od7_lane_probe::deadline("h2_get_deadline_expired", deadline);
        return Err(deadline_exceeded());
    }
    Ok(())
}

fn deadline_exceeded() -> ClientErrorEnvelope {
    ClientErrorEnvelope::new(
        ClientErrorCode::DeadlineExceeded,
        true,
        "IMap owner read deadline expired",
    )
}

#[cfg(test)]
#[path = "imap_owner_read_initial_put_tests.rs"]
pub(crate) mod initial_put_read_index_tests;
