use hydracache::{ClusterGridCounters, HydraCache};
use hydracache_client_transport_axum::{ClientSurfaceDrain, ClientSurfaceRuntime};
use hydracache_observability::{
    ClusterMemberView, ClusterOverview, ClusterTopologyOverview, ConsistencyView,
    HydraCacheRegistry, LeaderView, LifecycleView, PartitionSummary, TopologyReshardPhase,
    TopologyStatusSource,
};
use hydracache_redis_compat::{RedisListenerConfig, RedisRespServer, RedisServeError};
use serde::Serialize;
use sha2::{Digest, Sha256};
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Instant;
use thiserror::Error;

use crate::cluster_status::{
    ClusterStatus, ClusterStatusProvider, ClusterStatusRuntime, GridControlPlaneHandle,
    LiveClusterStatus, MemberRole, ModeledClusterStatus, RaftCompactionError, RaftCompactionStatus,
    Reachability, ReshardPhase, StatusSource,
};
use crate::config::{ServerConfig, ServerConfigError, ServerRole};
use crate::management_operations::{
    ManagementAuditSnapshot, ManagementOperationJournal, ManagementOperationKind,
    ManagementOperationSnapshot, ManagementOperationState,
};
use crate::redis_tcp::{RedisTlsAcceptor, RedisTlsError};
use crate::services::{DrainOutcome, GracefulShutdown, ServiceSet};

/// Runtime state exposed by health/readiness checks.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ServerState {
    /// Runtime has not started.
    Created,
    /// Runtime accepts requests.
    Running,
    /// Runtime is draining in-flight work.
    Draining,
    /// Runtime stopped cleanly.
    Stopped,
}

/// Liveness response.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ServerHealth {
    /// Stable status field for probes.
    pub status: &'static str,
    /// Current runtime state.
    pub state: ServerState,
}

/// Readiness response.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ServerReadiness {
    /// Whether the daemon can serve traffic.
    pub ready: bool,
    /// Whether durable storage has opened.
    pub storage_open: bool,
    /// Whether the configured cluster role is ready.
    pub cluster_ready: bool,
    /// Whether listeners are accepting new work.
    pub accepting: bool,
    /// Whether the external client surface is accepting work.
    pub client_surface_ready: bool,
    /// Whether the optional Redis RESP surface is accepting work.
    pub redis_surface_ready: bool,
    /// Readiness of the distributed value plane, when attached.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub imap: Option<crate::IMapReadiness>,
}

/// Admin status consumed by the Kubernetes operator.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ServerAdminStatus {
    /// Whether this status is live or modeled.
    pub source: StatusSource,
    /// Current leader id if known to the runtime.
    pub leader: Option<String>,
    /// Current control-plane term if known.
    pub term: u64,
    /// Current committed membership authority epoch.
    pub epoch: u64,
    /// Whether the runtime believes quorum is available.
    pub quorum_ok: bool,
    /// Observed member count.
    pub members: u32,
    /// Sorted logical member ids in the committed metadata view.
    pub member_ids: Vec<String>,
    /// Observed raft voter count.
    pub voters: u32,
    /// Sorted numeric ids in the committed Raft voter set.
    pub voter_ids: Vec<u64>,
    /// Current reshard phase.
    pub reshard_phase: String,
    /// Whether the runtime is draining.
    pub draining: bool,
}

/// Accepted admin action response.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ServerAdminAction {
    /// Stable action name.
    pub action: &'static str,
    /// Stable outcome string.
    pub outcome: &'static str,
    /// Human-readable detail, safe for operator Conditions.
    pub detail: String,
}

/// Modeled Redis RESP listener runtime.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RedisSurfaceRuntime {
    accepting: bool,
    active_connections: u64,
    // The modeled drain clears active_connections before detached Redis
    // connection guards necessarily drop. Keep real releases independent.
    outstanding_guards: u64,
    accepted_connections: u64,
    closed_connections: u64,
    rejected_connections: u64,
}

impl RedisSurfaceRuntime {
    fn new() -> Self {
        Self {
            accepting: false,
            active_connections: 0,
            outstanding_guards: 0,
            accepted_connections: 0,
            closed_connections: 0,
            rejected_connections: 0,
        }
    }

    fn start(&mut self) {
        self.accepting = true;
    }

    fn accepting(&self) -> bool {
        self.accepting
    }

    fn begin_connection(&mut self) -> bool {
        if !self.accepting {
            self.rejected_connections = self.rejected_connections.saturating_add(1);
            return false;
        }
        self.active_connections = self.active_connections.saturating_add(1);
        self.outstanding_guards = self.outstanding_guards.saturating_add(1);
        self.accepted_connections = self.accepted_connections.saturating_add(1);
        true
    }

    fn finish_connection(&mut self) {
        self.outstanding_guards = self.outstanding_guards.saturating_sub(1);
        if self.active_connections > 0 {
            self.closed_connections = self.closed_connections.saturating_add(1);
        }
        self.active_connections = self.active_connections.saturating_sub(1);
    }

    fn active_connections(&self) -> u64 {
        self.active_connections
    }

    fn shutdown(&mut self) -> RedisSurfaceDrain {
        self.accepting = false;
        let started_with = self.active_connections;
        self.closed_connections = self.closed_connections.saturating_add(started_with);
        self.active_connections = 0;
        RedisSurfaceDrain {
            started_with,
            remaining: self.active_connections,
        }
    }
}

/// Result of draining modeled Redis RESP connections.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RedisSurfaceDrain {
    /// Active RESP connections observed when drain started.
    pub started_with: u64,
    /// Active RESP connections after drain.
    pub remaining: u64,
}

/// Additional read-only observability signals supplied by the daemon host.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ServerObservabilityModel {
    cluster_grid: ClusterGridCounters,
    partition_count: u64,
    configured_default_consistency: Option<String>,
    backup_age_seconds: Option<u64>,
    upgrade_phase: String,
}

impl ServerObservabilityModel {
    /// Attach aggregate grid counters supplied by the hosting runtime.
    pub fn with_cluster_grid_counters(mut self, counters: ClusterGridCounters) -> Self {
        self.cluster_grid = counters;
        self
    }

    /// Attach the effective partition count.
    pub fn with_partition_count(mut self, count: u64) -> Self {
        self.partition_count = count;
        self
    }

    /// Attach the configured default consistency label.
    pub fn with_configured_default_consistency(mut self, level: impl Into<String>) -> Self {
        self.configured_default_consistency = Some(level.into());
        self
    }

    /// Attach the worst known backup age.
    pub fn with_backup_age_seconds(mut self, seconds: u64) -> Self {
        self.backup_age_seconds = Some(seconds);
        self
    }

    /// Attach backup ages for namespaces, keeping the oldest/worst age.
    pub fn with_backup_age_seconds_from_namespaces(
        mut self,
        ages: impl IntoIterator<Item = u64>,
    ) -> Self {
        self.backup_age_seconds = ages.into_iter().max();
        self
    }

    /// Attach the current graceful-upgrade phase.
    pub fn with_upgrade_phase(mut self, phase: impl Into<String>) -> Self {
        self.upgrade_phase = phase.into();
        self
    }
}

impl Default for ServerObservabilityModel {
    fn default() -> Self {
        Self {
            cluster_grid: ClusterGridCounters::default(),
            partition_count: 0,
            configured_default_consistency: None,
            backup_age_seconds: None,
            upgrade_phase: "idle".to_owned(),
        }
    }
}

/// Fail-loud admin action errors.
#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum ServerAdminActionError {
    /// The runtime is not ready to accept the requested action.
    #[error("server is not ready for admin action: {0}")]
    NotReady(&'static str),
    /// The action requires member mode in the current server model.
    #[error("{0} requires member mode")]
    RequiresMember(&'static str),
    /// Backup cannot run without configured backup support.
    #[error("backup admin action requires backup.enabled and backup.location")]
    BackupDisabled,
    /// The live grid rejected a Raft compaction request.
    #[error(transparent)]
    RaftCompaction(#[from] RaftCompactionError),
}

#[derive(Debug, Clone)]
struct ManagementSnapshotOverride {
    local: crate::management_aggregation::ManagementMemberSnapshot,
    committed_targets: Vec<crate::management_aggregation::ManagementPeerTarget>,
    transport: Arc<dyn crate::management_aggregation::ManagementPeerTransport>,
}

/// Standalone server runtime.
#[derive(Debug, Clone)]
pub struct ServerRuntime {
    config: ServerConfig,
    cache: HydraCache,
    services: ServiceSet,
    state: ServerState,
    storage_open: bool,
    cluster_ready: bool,
    accepting: bool,
    flushed: bool,
    client_surface: Option<ClientSurfaceRuntime>,
    client_dispatch_state: Option<Arc<hydracache_client_transport_axum::ClientSurfaceState>>,
    distributed_hc2_service: Option<crate::Hc2ClientPlaneService>,
    management_client_state: Option<Arc<hydracache_client_transport_axum::ClientSurfaceState>>,
    redis_listener_config: Option<RedisListenerConfig>,
    redis_surface: Option<RedisSurfaceRuntime>,
    cluster_status: Arc<dyn ClusterStatusProvider>,
    grid_control: Option<Arc<dyn GridControlPlaneHandle>>,
    management_snapshot_override: Option<ManagementSnapshotOverride>,
    management_topology: crate::management_topology::ManagementTopologyModel,
    management_operations: ManagementOperationJournal,
    observability: ServerObservabilityModel,
    last_client_surface_drain: Option<ClientSurfaceDrain>,
    last_redis_surface_drain: Option<RedisSurfaceDrain>,
    last_drain: Option<DrainOutcome>,
    imap_drain_running: bool,
    started_at: Instant,
}

/// Secret-free local process facts used by the authenticated management surface.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct LocalManagementDiagnostics {
    pub(crate) product_version: String,
    pub(crate) uptime_seconds: u64,
    pub(crate) rss_bytes: Option<u64>,
    pub(crate) open_fds: Option<u64>,
    pub(crate) thread_count: Option<u64>,
    pub(crate) client_count: u64,
    pub(crate) config_digest: String,
}

/// Node-local protocol accounting; unavailable dimensions stay optional.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct ClientLifecycleDiagnostics {
    pub(crate) hc1_rejected_total: Option<u64>,
    pub(crate) hc1_active_subscriptions: Option<u64>,
    pub(crate) resp_active: Option<u64>,
    pub(crate) resp_accepted: Option<u64>,
    pub(crate) resp_closed: Option<u64>,
    pub(crate) resp_rejected: Option<u64>,
}

pub(crate) enum IMapDrainStart {
    Run(String, Box<IMapDrainWork>),
    Finished(DrainOutcome),
    Busy,
}

pub(crate) struct IMapDrainWork {
    started: Instant,
    progress: Option<(ManagementOperationJournal, String)>,
    timeout: std::time::Duration,
    cache: HydraCache,
    cluster: Arc<dyn ClusterStatusProvider>,
    grid: Arc<dyn GridControlPlaneHandle>,
    service: crate::Hc2ClientPlaneService,
}

impl IMapDrainWork {
    pub fn run(self) -> (bool, Instant, std::time::Duration) {
        use std::sync::atomic::Ordering;
        let started = self.started;
        let remaining = || self.timeout.saturating_sub(started.elapsed());
        let leave_only = || (false, started, self.timeout);
        if remaining().is_zero() {
            return leave_only();
        }
        let progress = |count| {
            if let Some((journal, operation)) = &self.progress {
                let _ = journal.drain_progress(operation, count);
            }
        };
        let mut stage_started = started;
        let mut record = |stage: &str, complete: bool| {
            let now = Instant::now();
            eprintln!(
                "HYDRACACHE_IMAP_DRAIN stage={stage} complete={complete} stage_ms={} elapsed_ms={} remaining_ms={}",
                (now - stage_started).as_millis(),
                (now - started).as_millis(),
                self.timeout.saturating_sub(now - started).as_millis()
            );
            stage_started = now;
        };
        let ops = self
            .service
            .operations()
            .expect("distributed IMap controls");
        if !ops.ownership_evacuated.load(Ordering::Acquire) {
            let evacuated = self.grid.wait_for_value_drain(remaining());
            record("ownership", evacuated);
            if !evacuated {
                return leave_only();
            }
            ops.ownership_evacuated.store(true, Ordering::Release);
        }
        progress(1);
        while !self.service.accounting().live_resources_zero() {
            if remaining().is_zero() {
                record("hc2_resources", false);
                return leave_only();
            }
            std::thread::sleep(remaining().min(std::time::Duration::from_millis(10)));
        }
        record("hc2_resources", true);
        progress(2);
        if !ops.membership_left.load(Ordering::Acquire) {
            let left = !remaining().is_zero()
                && block_on_cluster_leave_bounded(&self.cache, Some(remaining())).is_ok();
            record("raft_leave", left);
            if !left {
                return leave_only();
            }
            ops.membership_left.store(true, Ordering::Release);
        }
        progress(3);
        if remaining().is_zero() {
            record("readiness", false);
            return leave_only();
        }
        self.cluster.begin_drain();
        let completed = self.cluster.wait_for_drain_ready(remaining());
        record("readiness", completed);
        if completed {
            progress(4);
        }
        (completed && !remaining().is_zero(), started, self.timeout)
    }
}

impl ServerRuntime {
    /// Validate config and construct a runtime.
    pub fn new(config: ServerConfig) -> Result<Self, ServerConfigError> {
        config.validate()?;
        crate::od7_p3_startup::reject_unavailable_feature()?;
        #[cfg(all(feature = "od7-p3", target_os = "linux"))]
        let p3_scope = crate::od7_p3_startup::Scope::from_env(&config)?;
        if crate::grid_host::s2_requested() && config.role != ServerRole::Member {
            return Err(ServerConfigError::GridHostStart(
                "OD7 S2 requires a networked member".to_owned(),
            ));
        }
        let (cache, cluster_status, grid_control, distributed_hc2_service) = match config.role {
            ServerRole::Member => {
                let member = crate::grid_host::build_member(&config)?;
                (
                    member.cache,
                    Arc::new(LiveClusterStatus::new(Arc::clone(&member.grid)))
                        as Arc<dyn ClusterStatusProvider>,
                    Some(member.grid),
                    member.hc2,
                )
            }
            ServerRole::Local | ServerRole::Client => (
                HydraCache::local()
                    .memory_instrumentation_mode(config.memory_instrumentation_mode)
                    .build(),
                Arc::new(ModeledClusterStatus) as Arc<dyn ClusterStatusProvider>,
                None,
                None,
            ),
        };
        #[cfg(all(feature = "od7-p3", target_os = "linux"))]
        let distributed_hc2_service = match p3_scope {
            Some(scope) => Some(scope.attach(&config, distributed_hc2_service)?),
            None => distributed_hc2_service,
        };
        let client_surface = if config.client_api.enabled {
            Some(
                ClientSurfaceRuntime::new(config.client_api.limits)
                    .map_err(|error| ServerConfigError::InvalidClientApi(error.to_string()))?,
            )
        } else {
            None
        };
        let client_dispatch_state = if config.redis_api.enabled
            || (config.hc2_client_plane.enabled && distributed_hc2_service.is_none())
        {
            Some(match &client_surface {
                Some(surface) => surface.state(),
                None => Arc::new(
                    hydracache_client_transport_axum::ClientSurfaceState::new(
                        config.client_api.limits,
                    )
                    .map_err(|error| ServerConfigError::InvalidClientApi(error.to_string()))?,
                ),
            })
        } else {
            None
        };
        let redis_surface = if config.redis_api.enabled {
            Some(RedisSurfaceRuntime::new())
        } else {
            None
        };
        let redis_listener_config = if config.redis_api.enabled {
            Some(config.redis_listener_config()?)
        } else {
            None
        };
        Ok(Self {
            config,
            cache,
            services: ServiceSet::default(),
            state: ServerState::Created,
            storage_open: false,
            cluster_ready: false,
            accepting: false,
            flushed: false,
            client_surface,
            client_dispatch_state,
            distributed_hc2_service,
            management_client_state: None,
            redis_listener_config,
            redis_surface,
            cluster_status,
            grid_control,
            management_snapshot_override: None,
            management_topology: crate::management_topology::ManagementTopologyModel::default(),
            management_operations: ManagementOperationJournal::default(),
            observability: ServerObservabilityModel::default(),
            last_client_surface_drain: None,
            last_redis_surface_drain: None,
            last_drain: None,
            imap_drain_running: false,
            started_at: Instant::now(),
        })
    }

    /// Override the cluster-status provider.
    ///
    /// This is the W0 seam used by tests and later by the member-role grid host.
    pub fn with_cluster_status_provider(
        mut self,
        cluster_status: Arc<dyn ClusterStatusProvider>,
    ) -> Self {
        self.cluster_status = cluster_status;
        self
    }

    /// Override additional read-only observability signals.
    pub fn with_observability_model(mut self, observability: ServerObservabilityModel) -> Self {
        self.observability = observability;
        self
    }

    /// Override the tenant-scoped read source used by Management Center embeddings and tests.
    pub fn with_management_client_state(
        mut self,
        state: Arc<hydracache_client_transport_axum::ClientSurfaceState>,
    ) -> Self {
        self.management_client_state = Some(state);
        self
    }

    /// Start storage, cluster membership, listeners, and background services.
    pub fn start(mut self) -> Self {
        self.storage_open = true;
        self.cluster_ready = matches!(
            self.config.role,
            ServerRole::Local | ServerRole::Member | ServerRole::Client
        );
        self.accepting = true;
        if let Some(surface) = self.client_surface.as_mut() {
            surface.start();
        }
        if let Some(surface) = self.redis_surface.as_mut() {
            surface.start();
        }
        self.services.start();
        self.state = ServerState::Running;
        self
    }

    /// Return liveness.
    pub fn health(&self) -> ServerHealth {
        ServerHealth {
            status: if self.state == ServerState::Stopped {
                "stopped"
            } else {
                "ok"
            },
            state: self.state,
        }
    }

    /// Return readiness.
    pub fn ready(&self) -> ServerReadiness {
        let imap = self.imap_evidence().map(|evidence| evidence.readiness);
        ServerReadiness {
            ready: self.can_serve() && imap.is_none_or(|readiness| readiness.ready),
            storage_open: self.storage_open,
            cluster_ready: self.cluster_ready,
            accepting: self.accepting,
            client_surface_ready: self.client_surface_ready(),
            redis_surface_ready: self.redis_surface_ready(),
            imap,
        }
    }

    /// Return whether the runtime can serve traffic.
    pub fn can_serve(&self) -> bool {
        self.state == ServerState::Running
            && self.storage_open
            && self.cluster_ready
            && self.accepting
    }

    /// The process may exit after a completed operator drain.
    pub fn shutdown_requested(&self) -> bool {
        self.is_draining()
            && (self.distributed_hc2_service.is_none()
                || self.last_drain.is_some_and(|drain| !drain.timed_out))
    }

    pub(crate) fn imap_evidence(&self) -> Option<crate::imap_ops::IMapEvidence> {
        self.distributed_hc2_service.as_ref()?.imap_evidence()
    }

    /// Return whether the runtime is currently draining.
    pub fn is_draining(&self) -> bool {
        self.state == ServerState::Draining
    }

    /// Begin one in-flight request.
    pub fn begin_request(&mut self) -> bool {
        if !self.accepting {
            return false;
        }
        self.services.begin_request();
        true
    }

    /// Complete one in-flight request.
    pub fn finish_request(&mut self) {
        self.services.finish_request();
    }

    /// Return whether the external client surface is accepting work.
    pub fn client_surface_ready(&self) -> bool {
        self.client_surface
            .as_ref()
            .is_some_and(ClientSurfaceRuntime::accepting)
    }

    /// Begin a modeled client subscription stream.
    pub fn begin_client_subscription(&self) -> bool {
        self.client_surface
            .as_ref()
            .is_some_and(|surface| surface.begin_subscription().is_ok())
    }

    /// Return active modeled client subscription streams.
    pub fn client_active_subscriptions(&self) -> u64 {
        self.client_surface
            .as_ref()
            .map_or(0, |surface| surface.state().active_subscriptions())
    }

    /// Return the last client-surface drain result, if the surface is enabled.
    pub fn client_surface_drain(&self) -> Option<ClientSurfaceDrain> {
        self.last_client_surface_drain
    }

    /// Return whether the optional Redis RESP surface is accepting work.
    pub fn redis_surface_ready(&self) -> bool {
        self.redis_surface
            .as_ref()
            .is_some_and(RedisSurfaceRuntime::accepting)
    }

    /// Begin a modeled RESP connection.
    pub fn begin_redis_connection(&mut self) -> bool {
        self.redis_surface
            .as_mut()
            .is_some_and(RedisSurfaceRuntime::begin_connection)
    }

    /// Finish a modeled RESP connection.
    pub fn finish_redis_connection(&mut self) {
        if let Some(surface) = self.redis_surface.as_mut() {
            surface.finish_connection();
        }
    }

    /// Return active modeled RESP connections.
    pub fn redis_active_connections(&self) -> u64 {
        self.redis_surface
            .as_ref()
            .map_or(0, RedisSurfaceRuntime::active_connections)
    }

    /// Return the last Redis RESP surface drain result, if the surface is enabled.
    pub fn redis_surface_drain(&self) -> Option<RedisSurfaceDrain> {
        self.last_redis_surface_drain
    }

    /// Return the Redis RESP bind address when that optional listener is enabled.
    pub fn redis_listener_addr(&self) -> Option<SocketAddr> {
        self.redis_surface
            .as_ref()
            .map(|_| self.config.redis_api.listen_addr)
    }

    /// Build a Redis RESP executor using this runtime's shared client-surface state.
    pub fn redis_resp_server(&self) -> Result<Option<RedisRespServer>, RedisServeError> {
        let Some(state) = &self.client_dispatch_state else {
            return Ok(None);
        };
        let Some(config) = &self.redis_listener_config else {
            return Ok(None);
        };
        RedisRespServer::new(Arc::clone(state), config.clone())
            .map(|server| server.with_native_cache_events(self.cache.clone()))
            .map(Some)
    }

    /// Build the optional Redis TLS acceptor when rediss:// is enabled.
    pub fn redis_tls_acceptor(&self) -> Result<Option<RedisTlsAcceptor>, RedisTlsError> {
        if !self.config.redis_api.enabled || !self.config.redis_api.rediss_enabled {
            return Ok(None);
        }
        match self.config.redis_api.mtls_client_ca_path.as_deref() {
            Some(client_ca) => {
                RedisTlsAcceptor::from_tls_config_with_client_ca(&self.config.tls, client_ca)
                    .map(Some)
            }
            None => RedisTlsAcceptor::from_tls_config(&self.config.tls).map(Some),
        }
    }

    /// Send the effective decoder and dispatch limits to the isolated W11 observer.
    #[cfg(target_os = "linux")]
    #[doc(hidden)]
    pub fn publish_w11_effective_config(&self) -> std::io::Result<()> {
        use crate::w11_effective_config::{publish, requested, Limits};

        let Some(profile) = requested()? else {
            return Ok(());
        };
        let listener = self.redis_listener_config.as_ref().ok_or_else(|| {
            std::io::Error::other("W11 config readback requires the active RESP listener")
        })?;
        let dispatch = self.client_dispatch_state.as_ref().ok_or_else(|| {
            std::io::Error::other("W11 config readback requires the active dispatch state")
        })?;
        let limits = dispatch.limits();
        publish(
            profile,
            Limits {
                resp_array_items: listener.decode_limits.max_array_elements,
                resp_frame_bytes: listener.decode_limits.max_frame_bytes,
                shared_batch_entries: limits.max_batch_entries,
                shared_batch_payload_bytes: limits.max_batch_bytes,
                shared_value_bytes: limits.max_value_bytes,
            },
        )
    }

    /// Return the shared verified-dispatch state used by HC/1, RESP, and HC/2.
    pub fn client_dispatch_state(
        &self,
    ) -> Option<Arc<hydracache_client_transport_axum::ClientSurfaceState>> {
        self.client_surface
            .as_ref()
            .map(ClientSurfaceRuntime::state)
            .or_else(|| self.client_dispatch_state.as_ref().map(Arc::clone))
    }

    /// Construct the HC/2 service for the selected member or local profile.
    pub fn hc2_client_service(&self) -> Option<crate::Hc2ClientPlaneService> {
        let cluster_id = &self.config.hc2_client_plane.cluster_id;
        if !self.config.hc2_client_plane.enabled {
            return None;
        }
        match &self.distributed_hc2_service {
            Some(service) => Some(service.clone()),
            None => self
                .client_dispatch_state()
                .map(|state| crate::Hc2ClientPlaneService::new(state, cluster_id)),
        }
    }

    /// Return whether the local-only destructive diagnostic reset is enabled.
    pub fn diagnostic_reset_enabled(&self) -> bool {
        self.config.admin_api.diagnostic_reset_enabled
    }

    /// Clone the owners cleared by the internal diagnostic reset route.
    pub fn diagnostic_reset_targets(
        &self,
    ) -> (
        HydraCache,
        Option<Arc<hydracache_client_transport_axum::ClientSurfaceState>>,
    ) {
        (self.cache.clone(), self.client_dispatch_state())
    }

    /// Stop accepting new work and enter the draining state.
    pub fn begin_drain(&mut self) {
        self.begin_local_drain();
        if self.distributed_hc2_service.is_none() {
            self.cluster_status.begin_drain();
        }
    }

    /// Accept an operator/admin drain request without stopping the daemon process.
    pub fn request_admin_drain(&mut self) -> DrainOutcome {
        if self.distributed_hc2_service.is_some() {
            return match self.start_imap_admin_drain() {
                IMapDrainStart::Run(operation, work) => {
                    let completed = work.run();
                    self.finish_imap_admin_drain(&operation, completed)
                }
                IMapDrainStart::Finished(outcome) => outcome,
                IMapDrainStart::Busy => DrainOutcome {
                    started_with: 0,
                    remaining: 0,
                    timed_out: true,
                },
            };
        }
        let operation_id = self
            .management_operations
            .request(ManagementOperationKind::Drain, "node");
        let _ = self.management_operations.transition(
            &operation_id,
            ManagementOperationState::Accepted,
            None,
            None,
        );
        if self.state == ServerState::Stopped {
            let _ = self.management_operations.transition(
                &operation_id,
                ManagementOperationState::Failed,
                Some("runtime_stopped"),
                Some("start_runtime"),
            );
            return self.last_drain.unwrap_or(DrainOutcome {
                started_with: 0,
                remaining: 0,
                timed_out: false,
            });
        }
        let _ = self.management_operations.transition(
            &operation_id,
            ManagementOperationState::Running,
            None,
            None,
        );
        self.begin_local_drain();
        let drain_timeout = self.config.drain_timeout();
        let started = Instant::now();
        let control_plane_drained = self.prepare_cluster_drain(drain_timeout);
        let mut outcome = GracefulShutdown::new(drain_timeout.saturating_sub(started.elapsed()))
            .drain(&mut self.services);
        outcome.timed_out |= !control_plane_drained;
        self.last_drain = Some(outcome);
        let _ = self.management_operations.transition(
            &operation_id,
            if outcome.timed_out {
                ManagementOperationState::Failed
            } else {
                ManagementOperationState::Completed
            },
            outcome.timed_out.then_some("drain_timeout"),
            outcome.timed_out.then_some("inspect_inflight_and_retry"),
        );
        outcome
    }

    fn begin_local_drain(&mut self) {
        if matches!(self.state, ServerState::Stopped) {
            return;
        }
        self.accepting = false;
        self.state = ServerState::Draining;
        if let Some(service) = &self.distributed_hc2_service {
            service.begin_member_drain();
        }
        if let Some(surface) = self.client_surface.as_mut() {
            if self
                .last_client_surface_drain
                .is_none_or(|drain| drain.remaining > 0)
            {
                self.last_client_surface_drain = Some(surface.shutdown());
            }
        }
        if let Some(surface) = self.redis_surface.as_mut() {
            if self
                .last_redis_surface_drain
                .is_none_or(|drain| drain.remaining > 0)
            {
                self.last_redis_surface_drain = Some(surface.shutdown());
            }
        }
    }

    /// Gracefully stop accepting, drain, flush, and stop services.
    pub fn graceful_shutdown(&mut self) -> DrainOutcome {
        if self.state == ServerState::Stopped {
            return self.last_drain.unwrap_or(DrainOutcome {
                started_with: 0,
                remaining: 0,
                timed_out: false,
            });
        }
        self.begin_local_drain();
        let drain_timeout = self.config.drain_timeout();
        let started = Instant::now();
        let control_plane_drained = self.prepare_cluster_drain(drain_timeout);
        let mut outcome = GracefulShutdown::new(drain_timeout.saturating_sub(started.elapsed()))
            .drain(&mut self.services);
        outcome.timed_out |= !control_plane_drained;
        self.complete_shutdown(outcome);
        outcome
    }

    /// Finalize a daemon that has drained its tasks, using the remaining shutdown budget.
    pub fn graceful_shutdown_with_budget(&mut self, timeout: std::time::Duration) -> DrainOutcome {
        if self.state == ServerState::Stopped {
            return self.graceful_shutdown();
        }
        let started = Instant::now();
        let remaining = || timeout.saturating_sub(started.elapsed());
        let failure = DrainOutcome {
            started_with: self.services.in_flight(),
            remaining: self.services.in_flight(),
            timed_out: true,
        };
        // An admin request can disappear while its blocking IMap worker still
        // owns the drain. Never start a second evacuation or leave in parallel.
        let redis_busy = self
            .redis_surface
            .as_ref()
            .is_some_and(|s| s.outstanding_guards != 0);
        if self.imap_drain_running || redis_busy || remaining().is_zero() {
            return failure;
        }
        self.begin_local_drain();
        if remaining().is_zero() {
            return failure;
        }
        let control_plane_drained = if let Some(work) = self.imap_drain_work(remaining()) {
            self.last_drain.is_some_and(|result| !result.timed_out) || work.run().0
        } else {
            let needs_leave = matches!(self.config.role, ServerRole::Member | ServerRole::Client);
            let left = !needs_leave
                || block_on_cluster_leave_bounded(&self.cache, Some(remaining())).is_ok();
            if !left || remaining().is_zero() {
                return failure;
            }
            self.cluster_status.begin_drain();
            self.cluster_status.wait_for_drain_ready(remaining())
        };
        if !control_plane_drained || remaining().is_zero() {
            return failure;
        }
        let mut outcome = GracefulShutdown::new(remaining()).drain(&mut self.services);
        outcome.timed_out |= remaining().is_zero();
        if !outcome.timed_out {
            self.complete_shutdown(outcome);
        }
        outcome
    }

    fn complete_shutdown(&mut self, outcome: DrainOutcome) {
        self.flushed = true;
        self.storage_open = false;
        self.cluster_ready = false;
        self.services.stop();
        self.state = ServerState::Stopped;
        self.last_drain = Some(outcome);
    }

    /// Backward-compatible alias for graceful shutdown.
    pub fn shutdown(&mut self) -> DrainOutcome {
        self.graceful_shutdown()
    }

    fn prepare_cluster_drain(&self, timeout: std::time::Duration) -> bool {
        let started = Instant::now();
        if let Some(work) = self.imap_drain_work(timeout) {
            return self.last_drain.is_some_and(|result| !result.timed_out) || work.run().0;
        }
        // NodeLeft must commit while this process is still a voter. Only then
        // may the voter-removal transition start. Waiting for that removal to
        // apply keeps a two-voter cluster live until its survivor owns a
        // single-voter configuration; surviving leaders also reconcile the
        // same committed membership if this bounded wait fails.
        let remaining = || timeout.saturating_sub(started.elapsed());
        if matches!(self.config.role, ServerRole::Member | ServerRole::Client) {
            let _ = block_on_cluster_leave_bounded(&self.cache, Some(remaining()));
            if remaining().is_zero() {
                return false;
            }
        }
        self.cluster_status.begin_drain();
        self.cluster_status.wait_for_drain_ready(remaining())
    }

    pub(crate) fn has_distributed_imap(&self) -> bool {
        self.distributed_hc2_service.is_some()
    }

    fn imap_drain_work(&self, timeout: std::time::Duration) -> Option<IMapDrainWork> {
        Some(IMapDrainWork {
            started: Instant::now(),
            progress: None,
            timeout,
            cache: self.cache.clone(),
            cluster: self.cluster_status.clone(),
            grid: self.grid_control.as_ref()?.clone(),
            service: self.distributed_hc2_service.as_ref()?.clone(),
        })
    }

    pub(crate) fn start_imap_admin_drain(&mut self) -> IMapDrainStart {
        if self.imap_drain_running {
            return IMapDrainStart::Busy;
        }
        if let Some(outcome) = self.last_drain.filter(|outcome| !outcome.timed_out) {
            return IMapDrainStart::Finished(outcome);
        }
        // Include dispatch, worker queueing and reacquiring the runtime.
        let started = Instant::now();
        let operation = self
            .management_operations
            .request(ManagementOperationKind::Drain, "node");
        for state in [
            ManagementOperationState::Accepted,
            ManagementOperationState::Running,
        ] {
            let _ = self
                .management_operations
                .transition(&operation, state, None, None);
        }
        self.imap_drain_running = true;
        self.begin_local_drain();
        let mut work = self
            .imap_drain_work(self.config.drain_timeout())
            .expect("distributed IMap grid");
        let _ = self.management_operations.drain_progress(&operation, 0);
        work.started = started;
        work.progress = Some((self.management_operations.clone(), operation.clone()));
        IMapDrainStart::Run(operation, Box::new(work))
    }

    pub(crate) fn finish_imap_admin_drain(
        &mut self,
        operation: &str,
        (complete, started, timeout): (bool, Instant, std::time::Duration),
    ) -> DrainOutcome {
        self.imap_drain_running = false;
        let services_started = Instant::now();
        let remaining = timeout.saturating_sub(services_started.duration_since(started));
        let mut outcome = GracefulShutdown::new(remaining).drain(&mut self.services);
        eprintln!(
            "HYDRACACHE_IMAP_DRAIN stage=services complete={} stage_ms={} budget_ms={} remaining_services={}",
            !outcome.timed_out,
            services_started.elapsed().as_millis(),
            remaining.as_millis(),
            outcome.remaining
        );
        outcome.timed_out |= !complete || started.elapsed() >= timeout;
        if !outcome.timed_out {
            let _ = self.management_operations.drain_progress(operation, 5);
        }
        self.last_drain = Some(outcome);
        let state = if outcome.timed_out {
            ManagementOperationState::Failed
        } else {
            ManagementOperationState::Completed
        };
        let _ = self.management_operations.transition(
            operation,
            state,
            outcome.timed_out.then_some("imap_drain_incomplete"),
            outcome.timed_out.then_some("inspect_imap_health_and_retry"),
        );
        outcome
    }

    /// Return admin/operator status derived from the runtime model.
    pub fn admin_status(&self) -> ServerAdminStatus {
        let status = self.cluster_status_snapshot();
        let mut member_ids = status
            .members
            .iter()
            .map(|member| member.node_id.clone())
            .collect::<Vec<_>>();
        member_ids.sort();
        ServerAdminStatus {
            source: status.source,
            leader: status.leader,
            term: status.term,
            epoch: status.epoch,
            quorum_ok: status.quorum_ok,
            members: status.members.len() as u32,
            member_ids,
            voters: status.voters,
            voter_ids: status.voter_ids,
            reshard_phase: status.reshard_phase.to_string(),
            draining: status.draining,
        }
    }

    /// Return current disk-backed Raft compaction progress without mutating it.
    pub fn raft_compaction_status(&self) -> Result<RaftCompactionStatus, RaftCompactionError> {
        self.grid_control.as_ref().map_or_else(
            || Ok(RaftCompactionStatus::unavailable()),
            |grid| grid.raft_compaction_status(),
        )
    }

    /// Explicitly compact the durable Raft log at current applied progress.
    pub fn request_raft_compaction(&self) -> Result<RaftCompactionStatus, ServerAdminActionError> {
        let operation_id = self
            .management_operations
            .request(ManagementOperationKind::RaftCompaction, "raft_metadata");
        if !self.can_serve() {
            let _ = self.management_operations.transition(
                &operation_id,
                ManagementOperationState::Failed,
                Some("not_ready"),
                Some("retry_when_ready"),
            );
            return Err(ServerAdminActionError::NotReady("raft compaction"));
        }
        if !matches!(self.config.role, ServerRole::Member) {
            let _ = self.management_operations.transition(
                &operation_id,
                ManagementOperationState::Failed,
                Some("member_role_required"),
                Some("run_on_member"),
            );
            return Err(ServerAdminActionError::RequiresMember("raft compaction"));
        }
        let _ = self.management_operations.transition(
            &operation_id,
            ManagementOperationState::Accepted,
            None,
            None,
        );
        let _ = self.management_operations.transition(
            &operation_id,
            ManagementOperationState::Running,
            None,
            None,
        );
        let result = self.grid_control.as_ref().map_or_else(
            || {
                Err(ServerAdminActionError::from(
                    RaftCompactionError::Unavailable,
                ))
            },
            |grid| {
                grid.compact_raft_log_at_applied()
                    .map_err(ServerAdminActionError::from)
            },
        );
        let _ = self.management_operations.transition(
            &operation_id,
            if result.is_ok() {
                ManagementOperationState::Completed
            } else {
                ManagementOperationState::Failed
            },
            result.as_ref().err().map(|_| "raft_compaction_failed"),
            result.as_ref().err().map(|_| "inspect_raft_storage"),
        );
        result
    }

    /// Build a metrics registry snapshot for the admin surface.
    pub fn metrics_registry(&self) -> HydraCacheRegistry {
        let status = self.cluster_status_snapshot();
        let registry = HydraCacheRegistry::new()
            .with_cache("server", self.cache.clone())
            .with_cluster_grid_counters(self.observability.cluster_grid)
            .with_topology(ClusterTopologyOverview::new(
                topology_status_source(status.source),
                status.members.len() as u64,
                status.leader,
                status.epoch,
                topology_reshard_phase(status.reshard_phase),
            ));
        if let Some(seconds) = self.observability.backup_age_seconds {
            registry.with_backup_age_seconds(seconds)
        } else {
            registry
        }
    }

    /// Build a read-only Management Center cluster overview.
    pub fn cluster_overview(&self) -> ClusterOverview {
        let status = self.cluster_status_snapshot();
        let counters = overview_cluster_grid_counters(
            self.cache.cluster_grid_counters(),
            self.observability.cluster_grid,
        );
        ClusterOverview::new(
            topology_status_source(status.source),
            status
                .members
                .iter()
                .map(|member| {
                    ClusterMemberView::new(
                        member.node_id.clone(),
                        member_role_label(member.role),
                        member.reachable == Reachability::Reachable,
                        reachability_label(member.reachable),
                        member.generation,
                    )
                })
                .collect(),
            cluster_overview_leader(&status),
            PartitionSummary::from_grid_counters(counters, self.observability.partition_count),
            ConsistencyView::from_grid_counters(
                self.observability.configured_default_consistency.clone(),
                counters,
            ),
            self.observability.backup_age_seconds,
            LifecycleView::new(
                status.reshard_phase.to_string(),
                self.observability.upgrade_phase.clone(),
            ),
        )
    }

    pub(crate) fn cluster_status_snapshot(&self) -> ClusterStatus {
        let cluster_ready = self.cluster_ready && self.state != ServerState::Stopped;
        self.cluster_status
            .cluster_status(ClusterStatusRuntime::new(cluster_ready, self.is_draining()))
    }

    /// Override the read-only management aggregation source for embedding and tests.
    pub fn with_management_snapshot_source(
        mut self,
        local: crate::management_aggregation::ManagementMemberSnapshot,
        committed_targets: Vec<crate::management_aggregation::ManagementPeerTarget>,
        transport: Arc<dyn crate::management_aggregation::ManagementPeerTransport>,
    ) -> Self {
        self.management_snapshot_override = Some(ManagementSnapshotOverride {
            local,
            committed_targets,
            transport,
        });
        self
    }

    /// Attach validated immutable partition and placement evidence.
    pub fn with_management_topology_model(
        mut self,
        model: crate::management_topology::ManagementTopologyModel,
    ) -> Self {
        self.management_topology = model;
        self
    }

    pub(crate) fn management_topology_model(
        &self,
    ) -> crate::management_topology::ManagementTopologyModel {
        self.management_topology.clone()
    }

    pub(crate) fn management_local_diagnostics(&self) -> LocalManagementDiagnostics {
        let (rss_bytes, open_fds, thread_count) = process_resource_counts();
        let mut hasher = Sha256::new();
        hasher.update(b"hydracache-management-config-v1\0");
        hasher.update(format!(
            "role={:?};tls={};client={};hc2={};admin={};redis={};backup={};partitions={}",
            self.config.role,
            self.config.tls.enabled,
            self.config.client_api.enabled,
            self.config.hc2_client_plane.enabled,
            self.config.admin_api.enabled,
            self.config.redis_api.enabled,
            self.config.backup.enabled,
            self.observability.partition_count,
        ));
        let digest = hasher.finalize();
        LocalManagementDiagnostics {
            product_version: env!("CARGO_PKG_VERSION").to_owned(),
            uptime_seconds: self.started_at.elapsed().as_secs(),
            rss_bytes,
            open_fds,
            thread_count,
            client_count: self
                .client_active_subscriptions()
                .saturating_add(self.redis_active_connections()),
            config_digest: format!(
                "sha256-v1:{}",
                digest[..12]
                    .iter()
                    .map(|byte| format!("{byte:02x}"))
                    .collect::<String>()
            ),
        }
    }

    pub(crate) fn management_cache(&self) -> HydraCache {
        self.cache.clone()
    }

    pub(crate) fn management_client_lifecycle(&self) -> ClientLifecycleDiagnostics {
        let hc1 = self
            .config
            .client_api
            .enabled
            .then(|| self.client_dispatch_state())
            .flatten();
        ClientLifecycleDiagnostics {
            hc1_rejected_total: hc1.as_ref().map(|state| {
                state
                    .rejected_anonymous()
                    .saturating_add(state.rejected_oversized())
            }),
            hc1_active_subscriptions: hc1.as_ref().map(|state| state.active_subscriptions()),
            resp_active: self
                .redis_surface
                .as_ref()
                .map(RedisSurfaceRuntime::active_connections),
            resp_accepted: self
                .redis_surface
                .as_ref()
                .map(|surface| surface.accepted_connections),
            resp_closed: self
                .redis_surface
                .as_ref()
                .map(|surface| surface.closed_connections),
            resp_rejected: self
                .redis_surface
                .as_ref()
                .map(|surface| surface.rejected_connections),
        }
    }

    pub(crate) fn management_client_state(
        &self,
    ) -> Option<Arc<hydracache_client_transport_axum::ClientSurfaceState>> {
        self.management_client_state
            .as_ref()
            .map(Arc::clone)
            .or_else(|| self.client_dispatch_state())
    }

    pub(crate) fn management_snapshot_input(
        &self,
    ) -> Option<(
        crate::management_aggregation::ManagementMemberSnapshot,
        Vec<crate::management_aggregation::ManagementPeerTarget>,
    )> {
        if let Some(source) = &self.management_snapshot_override {
            return Some((source.local.clone(), source.committed_targets.clone()));
        }
        let grid = self.grid_control.as_ref()?;
        Some((
            grid.local_management_snapshot()?,
            grid.management_peer_targets(),
        ))
    }

    pub(crate) fn management_peer_transport(
        &self,
    ) -> Option<Arc<dyn crate::management_aggregation::ManagementPeerTransport>> {
        if let Some(source) = &self.management_snapshot_override {
            return Some(Arc::clone(&source.transport));
        }
        self.grid_control
            .as_ref()
            .and_then(|grid| grid.management_peer_transport())
    }

    /// Request an online reshard through the current runtime model.
    pub fn request_reshard(&self) -> Result<ServerAdminAction, ServerAdminActionError> {
        let operation_id = self
            .management_operations
            .request(ManagementOperationKind::Reshard, "cluster");
        if !self.can_serve() {
            let _ = self.management_operations.transition(
                &operation_id,
                ManagementOperationState::Failed,
                Some("not_ready"),
                Some("retry_when_ready"),
            );
            return Err(ServerAdminActionError::NotReady("reshard"));
        }
        if !matches!(self.config.role, ServerRole::Member) {
            let _ = self.management_operations.transition(
                &operation_id,
                ManagementOperationState::Failed,
                Some("member_role_required"),
                Some("run_on_member"),
            );
            return Err(ServerAdminActionError::RequiresMember("reshard"));
        }
        let _ = self.management_operations.transition(
            &operation_id,
            ManagementOperationState::Accepted,
            None,
            None,
        );
        Ok(ServerAdminAction {
            action: "reshard",
            outcome: "accepted",
            detail: "reshard request accepted by member runtime".to_owned(),
        })
    }

    /// Request a backup through the current runtime model.
    pub fn request_backup(&self) -> Result<ServerAdminAction, ServerAdminActionError> {
        let operation_id = self
            .management_operations
            .request(ManagementOperationKind::Backup, "cluster");
        if !self.can_serve() {
            let _ = self.management_operations.transition(
                &operation_id,
                ManagementOperationState::Failed,
                Some("not_ready"),
                Some("retry_when_ready"),
            );
            return Err(ServerAdminActionError::NotReady("backup"));
        }
        if !self.config.backup.enabled
            || self
                .config
                .backup
                .location
                .as_deref()
                .unwrap_or("")
                .trim()
                .is_empty()
        {
            let _ = self.management_operations.transition(
                &operation_id,
                ManagementOperationState::Failed,
                Some("backup_disabled"),
                Some("configure_backup"),
            );
            return Err(ServerAdminActionError::BackupDisabled);
        }
        let _ = self.management_operations.transition(
            &operation_id,
            ManagementOperationState::Accepted,
            None,
            None,
        );
        Ok(ServerAdminAction {
            action: "backup",
            outcome: "accepted",
            detail: "backup request accepted by configured runtime".to_owned(),
        })
    }

    /// Return whether shutdown flushed durable state.
    pub fn flushed(&self) -> bool {
        self.flushed
    }

    /// Return a bounded snapshot of operations owned by this process generation.
    pub fn management_operations(&self) -> ManagementOperationSnapshot {
        self.management_operations.snapshot()
    }

    /// Return redacted audit metadata derived from management operation transitions.
    pub fn management_audit(&self) -> ManagementAuditSnapshot {
        self.management_operations.audit_snapshot()
    }

    /// Return the worst verified backup age signal, without implying an artifact identity.
    pub fn management_backup_age_seconds(&self) -> Option<u64> {
        self.observability.backup_age_seconds
    }

    /// Return cache handle used by embedded tests/adapters.
    pub fn cache(&self) -> &HydraCache {
        &self.cache
    }

    /// Return the runtime config.
    pub fn config(&self) -> &ServerConfig {
        &self.config
    }
}

#[cfg(target_os = "linux")]
fn process_resource_counts() -> (Option<u64>, Option<u64>, Option<u64>) {
    let open_fds = std::fs::read_dir("/proc/self/fd")
        .ok()
        .map(|entries| entries.filter_map(Result::ok).count() as u64);
    let status = std::fs::read_to_string("/proc/self/status").ok();
    let rss_bytes = status.as_deref().and_then(|status| {
        status.lines().find_map(|line| {
            line.strip_prefix("VmRSS:").and_then(|value| {
                value
                    .split_whitespace()
                    .next()
                    .and_then(|kilobytes| kilobytes.parse::<u64>().ok())
                    .and_then(|kilobytes| kilobytes.checked_mul(1024))
            })
        })
    });
    let thread_count = status.as_deref().and_then(|status| {
        status.lines().find_map(|line| {
            line.strip_prefix("Threads:")
                .and_then(|value| value.trim().parse().ok())
        })
    });
    (rss_bytes, open_fds, thread_count)
}

#[cfg(not(target_os = "linux"))]
fn process_resource_counts() -> (Option<u64>, Option<u64>, Option<u64>) {
    (None, None, None)
}

fn topology_status_source(source: StatusSource) -> TopologyStatusSource {
    match source {
        StatusSource::Live => TopologyStatusSource::Live,
        StatusSource::Modeled => TopologyStatusSource::Modeled,
    }
}

fn block_on_cluster_leave_bounded(
    cache: &HydraCache,
    timeout: Option<std::time::Duration>,
) -> hydracache::CacheResult<()> {
    let cache = cache.clone();
    if tokio::runtime::Handle::try_current().is_ok() {
        return std::thread::spawn(move || block_on_cluster_leave_without_current(cache, timeout))
            .join()
            .map_err(|_| {
                hydracache::CacheError::Backend("cluster leave helper thread panicked".to_owned())
            })?;
    }

    block_on_cluster_leave_without_current(cache, timeout)
}

fn block_on_cluster_leave_without_current(
    cache: HydraCache,
    timeout: Option<std::time::Duration>,
) -> hydracache::CacheResult<()> {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|error| {
            hydracache::CacheError::Backend(format!(
                "failed to build cluster leave runtime: {error}"
            ))
        })?;
    let left = runtime.block_on(async {
        if let Some(timeout) = timeout {
            tokio::time::timeout(timeout, cache.leave_cluster())
                .await
                .map_err(|_| {
                    hydracache::CacheError::Backend(
                        "IMap membership leave deadline expired".to_owned(),
                    )
                })?
        } else {
            cache.leave_cluster().await
        }
    })?;
    let _ = left;
    Ok(())
}

fn topology_reshard_phase(phase: ReshardPhase) -> TopologyReshardPhase {
    match phase {
        ReshardPhase::Idle => TopologyReshardPhase::Idle,
        ReshardPhase::Planning => TopologyReshardPhase::Planning,
        ReshardPhase::Moving => TopologyReshardPhase::Moving,
        ReshardPhase::Finalizing => TopologyReshardPhase::Finalizing,
    }
}

fn cluster_overview_leader(status: &ClusterStatus) -> Option<LeaderView> {
    if status.source != StatusSource::Live || !status.quorum_ok {
        return None;
    }
    status
        .leader
        .as_ref()
        .map(|node_id| LeaderView::new(node_id.clone(), status.term, status.epoch))
}

fn member_role_label(role: MemberRole) -> &'static str {
    match role {
        MemberRole::Local => "local",
        MemberRole::Client => "client",
        MemberRole::Member => "member",
    }
}

fn reachability_label(reachability: Reachability) -> &'static str {
    match reachability {
        Reachability::Reachable => "reachable",
        Reachability::Suspect => "suspect",
        Reachability::Unreachable => "unreachable",
    }
}

fn overview_cluster_grid_counters(
    mut left: ClusterGridCounters,
    right: ClusterGridCounters,
) -> ClusterGridCounters {
    left.under_replicated_keys = left
        .under_replicated_keys
        .saturating_add(right.under_replicated_keys);
    left.consistency_level_operations_total = left
        .consistency_level_operations_total
        .saturating_add(right.consistency_level_operations_total);
    left
}

#[cfg(test)]
mod shutdown_budget_tests {
    use super::*;
    use std::time::Duration;

    #[derive(Debug)]
    enum Readiness {
        Refused,
        Late,
    }

    impl ClusterStatusProvider for Readiness {
        fn cluster_status(&self, runtime: ClusterStatusRuntime) -> ClusterStatus {
            ModeledClusterStatus.cluster_status(runtime)
        }

        fn wait_for_drain_ready(&self, remaining: Duration) -> bool {
            match self {
                Self::Refused => false,
                Self::Late => {
                    // This seam uses std::time, independent of the paused Tokio clock.
                    std::thread::sleep(remaining);
                    true
                }
            }
        }
    }

    #[derive(Debug, Default)]
    struct SlowTransition(std::sync::Mutex<Option<Duration>>);

    impl ClusterStatusProvider for SlowTransition {
        fn cluster_status(&self, runtime: ClusterStatusRuntime) -> ClusterStatus {
            ModeledClusterStatus.cluster_status(runtime)
        }

        fn begin_drain(&self) {
            std::thread::sleep(Duration::from_millis(60));
        }

        fn wait_for_drain_ready(&self, remaining: Duration) -> bool {
            *self.0.lock().unwrap() = Some(remaining);
            true
        }
    }

    #[test]
    fn f1d_drain_wait_gets_only_the_remaining_budget() {
        let status = Arc::new(SlowTransition::default());
        let runtime = local_runtime().with_cluster_status_provider(status.clone());
        for (budget, left) in [(1_000, 940), (50, 0)] {
            assert!(runtime.prepare_cluster_drain(Duration::from_millis(budget)));
            let remaining = status.0.lock().unwrap().take().unwrap();
            assert!(remaining <= Duration::from_millis(left), "{remaining:?}");
        }
    }

    /// A control plane whose membership removal never commits.
    #[derive(Debug)]
    struct StalledLeave(hydracache::InMemoryCluster);

    #[async_trait::async_trait]
    impl hydracache::ClusterControlPlane for StalledLeave {
        fn name(&self) -> String {
            hydracache::ClusterControlPlane::name(&self.0)
        }

        fn invalidation_bus(&self) -> Arc<dyn hydracache::CacheInvalidationBus> {
            hydracache::ClusterControlPlane::invalidation_bus(&self.0)
        }

        async fn join_member(
            &self,
            candidate: hydracache::ClusterCandidate,
        ) -> hydracache::CacheResult<hydracache::ClusterMember> {
            hydracache::ClusterControlPlane::join_member(&self.0, candidate).await
        }

        async fn join_client(
            &self,
            candidate: hydracache::ClusterCandidate,
        ) -> hydracache::CacheResult<hydracache::ClusterMember> {
            hydracache::ClusterControlPlane::join_client(&self.0, candidate).await
        }

        async fn validate_generation(
            &self,
            node_id: &hydracache::ClusterNodeId,
            generation: hydracache::ClusterGeneration,
        ) -> hydracache::CacheResult<()> {
            hydracache::ClusterControlPlane::validate_generation(&self.0, node_id, generation).await
        }

        async fn leave(
            &self,
            _node_id: &hydracache::ClusterNodeId,
            _generation: hydracache::ClusterGeneration,
        ) -> hydracache::CacheResult<Option<hydracache::ClusterMembershipEvent>> {
            tokio::time::sleep(Duration::from_secs(3)).await;
            Ok(None)
        }

        fn diagnostics_for(
            &self,
            role: hydracache::ClusterRole,
            node_id: hydracache::ClusterNodeId,
            generation: hydracache::ClusterGeneration,
            bootstrap: Vec<String>,
        ) -> hydracache::ClusterDiagnostics {
            hydracache::ClusterControlPlane::diagnostics_for(
                &self.0, role, node_id, generation, bootstrap,
            )
        }
    }

    #[test]
    fn f1d_stalled_membership_leave_cannot_outlive_the_drain_budget() {
        let status = Arc::new(SlowTransition::default());
        let mut runtime = local_runtime().with_cluster_status_provider(status.clone());
        runtime.cache = tokio::runtime::Runtime::new()
            .unwrap()
            .block_on(
                HydraCache::member()
                    .cluster("stalled")
                    .control_plane(Arc::new(StalledLeave(hydracache::InMemoryCluster::new(
                        "stalled",
                    ))))
                    .node_id("member-a")
                    .generation(hydracache::ClusterGeneration::new(1))
                    .start(),
            )
            .unwrap();
        runtime.config.role = ServerRole::Member;
        let started = Instant::now();
        assert!(!runtime.prepare_cluster_drain(Duration::from_millis(150)));
        assert!(started.elapsed() < Duration::from_secs(1));
        // Voter removal must not start before the member is known to have left.
        assert!(status.0.lock().unwrap().is_none());
    }

    fn local_runtime() -> ServerRuntime {
        let config = ServerConfig::default();
        assert_eq!(config.role, ServerRole::Local);
        let mut runtime = ServerRuntime::new(config).unwrap();
        runtime.services.begin_request();
        runtime
    }

    fn assert_incomplete(runtime: &ServerRuntime, outcome: DrainOutcome) {
        assert!(outcome.timed_out);
        assert_eq!((outcome.started_with, outcome.remaining), (1, 1));
        assert_eq!(runtime.services.in_flight(), 1);
        assert!(!runtime.flushed());
        assert_ne!(runtime.health().state, ServerState::Stopped);
    }

    #[test]
    fn late_admin_completion_preserves_four_stages_even_with_empty_services() {
        let mut runtime = ServerRuntime::new(ServerConfig::default()).unwrap();
        let journal = runtime.management_operations.clone();
        let id = journal.request(ManagementOperationKind::Drain, "node");
        for state in [
            ManagementOperationState::Accepted,
            ManagementOperationState::Running,
        ] {
            journal.transition(&id, state, None, None).unwrap();
        }
        journal.drain_progress(&id, 4).unwrap();
        let budget = Duration::from_millis(5);
        let result = runtime.finish_imap_admin_drain(&id, (true, Instant::now() - budget, budget));
        assert!(result.timed_out);
        assert_eq!(result.remaining, 0);
        let record = &journal.snapshot().items[0];
        assert_eq!(record.state, ManagementOperationState::Failed);
        assert_eq!(record.progress_current, Some(4));
    }

    #[test]
    fn unfinished_admin_worker_excludes_a_second_drain() {
        let mut runtime = local_runtime();
        runtime.imap_drain_running = true;
        let outcome = runtime.graceful_shutdown_with_budget(Duration::from_secs(1));
        assert_incomplete(&runtime, outcome);
        assert!(runtime.imap_drain_running);
        assert_eq!(runtime.health().state, ServerState::Created);
    }

    #[test]
    fn live_redis_connection_is_not_erased_by_modeled_drain() {
        let mut runtime = local_runtime();
        let mut redis = RedisSurfaceRuntime::new();
        redis.start();
        assert!(redis.begin_connection());
        runtime.redis_surface = Some(redis);
        let outcome = runtime.graceful_shutdown_with_budget(Duration::from_secs(1));
        assert_incomplete(&runtime, outcome);
        assert_eq!(runtime.redis_active_connections(), 1);
    }

    #[test]
    fn admin_drain_cannot_substitute_for_redis_guard_release() {
        let mut runtime = local_runtime();
        let mut redis = RedisSurfaceRuntime::new();
        redis.start();
        assert!(redis.begin_connection());
        runtime.redis_surface = Some(redis);
        assert!(!runtime.request_admin_drain().timed_out);
        assert_eq!(runtime.redis_active_connections(), 0);
        let budget = Duration::from_secs(1);
        assert!(runtime.graceful_shutdown_with_budget(budget).timed_out);
        assert!(!runtime.flushed());
        runtime.finish_redis_connection();
        assert!(!runtime.graceful_shutdown_with_budget(budget).timed_out);
        assert!(runtime.flushed());
    }

    #[test]
    fn zero_budget_cannot_clear_inflight_work() {
        let mut runtime = local_runtime();
        let outcome = runtime.graceful_shutdown_with_budget(Duration::ZERO);
        assert_incomplete(&runtime, outcome);
    }

    #[test]
    fn refused_readiness_does_not_publish_a_flush() {
        let mut runtime =
            local_runtime().with_cluster_status_provider(Arc::new(Readiness::Refused));
        let outcome = runtime.graceful_shutdown_with_budget(Duration::from_secs(1));
        assert_incomplete(&runtime, outcome);
        assert!(runtime.is_draining());
    }

    #[test]
    fn late_readiness_cannot_restart_the_budget() {
        let mut runtime = local_runtime().with_cluster_status_provider(Arc::new(Readiness::Late));
        let outcome = runtime.graceful_shutdown_with_budget(Duration::from_millis(5));
        assert_incomplete(&runtime, outcome);
    }

    #[test]
    fn completed_runtime_returns_original_outcome_without_draining_twice() {
        let mut runtime = local_runtime();
        let outcome = runtime.graceful_shutdown_with_budget(Duration::from_secs(1));
        assert_eq!((outcome.started_with, outcome.remaining), (1, 0));
        assert!(!outcome.timed_out);
        assert_eq!(runtime.health().state, ServerState::Stopped);
        assert!(runtime.flushed());
        assert_eq!(
            runtime.graceful_shutdown_with_budget(Duration::ZERO),
            outcome
        );
        assert_eq!(runtime.graceful_shutdown(), outcome);
    }
}
