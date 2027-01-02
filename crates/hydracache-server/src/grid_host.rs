use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::fmt;
use std::fs;
use std::future::Future;
use std::net::{SocketAddr, TcpListener as StdTcpListener};
use std::path::{Path, PathBuf};
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, Once, OnceLock, RwLock};
use std::task::{Context, Poll, RawWaker, RawWakerVTable, Waker};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use axum_server::tls_rustls::RustlsConfig;
use hydracache::{
    CacheError, CacheResult, ClusterAdmissionBridge, ClusterCandidate, ClusterDiscovery,
    ClusterDiscoveryLiveness, ClusterEndpoints, ClusterGeneration, ClusterMember, ClusterNodeId,
    ClusterRole, HydraCache, RaftMetadataCommand, RaftMetadataSnapshot,
    RaftStyleMetadataControlPlane,
};
use hydracache_client_transport_axum::ClientSurfaceDispatcher;
use hydracache_cluster_chitchat::{
    ChitchatDiscovery, ChitchatDiscoveryConfig, DrainPeerObservation,
};
use hydracache_cluster_raft::{
    RaftAuthorityObservation, RaftDrainCandidate, RaftDrainLiveness, RaftLogStore, RaftMessageSink,
    RaftMetadataRuntime, RaftMetadataRuntimeConfig, RaftMetadataRuntimeSnapshot,
    RaftPartitionSnapshot, RaftRuntimeRole, RaftWireMessage, SledRaftLogStore,
};
use hydracache_cluster_transport_axum::{
    tls::TlsStartupPolicy, AllowAllAuthorizer, AxumClusterMessageService, ClusterMessageAck,
    ClusterMessageHandler, ClusterOpaqueMessage, ClusterRoute, ClusterRouteAuth,
    ClusterRouteErrorBody, StaticNodeIdentityProvider, DEFAULT_RAFT_APPEND_PATH,
    DEFAULT_REPLICATION_PATH, MAX_CLUSTER_MESSAGE_HTTP_BODY_BYTES,
};
use serde::{Deserialize, Serialize};
use tokio::sync::{mpsc, watch, Notify};

use crate::cluster_status::{
    GridControlPlaneHandle, LocalConsensusStatus, RaftCompactionError, RaftCompactionStatus,
    Reachability, ReshardPhase,
};
use crate::config::{ClusterStartMode, ServerConfig, ServerConfigError};
use crate::imap_hc2_route::{
    decode_key, transport_unavailable, OwnerBatchCall, OwnerBatchReply, OwnerCall, OwnerReply,
    RoutedValueBackend,
};
use crate::imap_value_plane::{
    BackupObservations, CandidateMiss, CandidateMissReason, OrphanObservation,
    OrphanSourceActivity, OwnerCallError, RebalanceHealth, RebalanceRequest, ReplicaApply,
    ReplicaApplyAck, ReplicaMessage, ReplicaPrefix, ReplicaRebalanceReport, ReplicaTransport,
    ValueBackend, ValueReplica,
};
use crate::imap_value_repair::{
    RepairReceipt, RepairRequest, RepairStep, ReplicaReady, ReplicaRepairOutcome,
};
use crate::management_aggregation::{
    HttpManagementPeerTransport, LocalManagementSnapshotProvider, ManagementConsensusObservation,
    ManagementMemberSnapshot, ManagementPeerTarget, ManagementPeerTransport,
    ManagementSnapshotRpcService,
};
use crate::value_plane_subscription::{EventPage, EventPoll};

#[path = "grid_raft_outbox.rs"]
mod raft_outbox;
use raft_outbox::{GridRaftOutbox, OutboxMetrics};

const DEFAULT_CLUSTER_NAME: &str = "hydracache";
const GRID_INPROC_ENV: &str = "HYDRACACHE_GRID_INPROC";
const GRID_DRIVE_INTERVAL: Duration = Duration::from_millis(50);
const DRAIN_HANDOFF_MAX_WAIT: Duration = Duration::from_millis(200);
// Strictly shorter than the minimum five-tick election timeout. A follower
// needs current-leader commit traffic and a leader needs a current-voter
// acknowledgement before its local metadata can be advertised as authoritative.
const GRID_RAFT_AUTHORITY_FRESHNESS: Duration = Duration::from_millis(200);
const GRID_LEADER_WAIT_TIMEOUT: Duration = Duration::from_secs(5);
const GRID_RUNTIME_SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(1);
const FORWARDED_APPLY_TIMEOUT_MARKER: &str = "was forwarded but not applied locally before timeout";
const ELECTION_IN_PROGRESS_MARKER: &str = "no raft leader; retry metadata proposal after election";
const RAFT_HTTP_CONNECT_TIMEOUT: Duration = Duration::from_millis(500);
const RAFT_HTTP_REQUEST_TIMEOUT: Duration = Duration::from_secs(2);
const RAFT_READ_TRANSPORT_QUEUE_BATCHES: usize = 64;
const RAFT_READ_TRANSPORT_CONCURRENT_BATCHES: usize = 16;
const SNAPSHOT_AUTHORITY_POLL_INTERVAL: Duration = Duration::from_millis(10);
const TEST_RAFT_SNAPSHOT_HANDLER_DELAY_MS_ENV: &str =
    "HYDRACACHE_TEST_RAFT_SNAPSHOT_HANDLER_DELAY_MS";
const TEST_RAFT_OUTBOUND_FAULT_FILE_ENV: &str = "HYDRACACHE_TEST_RAFT_OUTBOUND_FAULT_FILE";
const DAEMON_PROCESS_E2E_ENV: &str = "HYDRACACHE_RUN_DAEMON_PROCESS_E2E";
const MAX_TEST_RAFT_SNAPSHOT_HANDLER_DELAY_MS: u64 = 60_000;
const TEST_RAFT_OUTBOUND_FAULT_SCHEMA_VERSION: u32 = 1;
const MAX_TEST_RAFT_OUTBOUND_DELAY_MS: u64 = 1_000;
const NODE_IDENTITY_FILE: &str = "node-identity.json";
pub(crate) const RAFT_LOG_DIR: &str = "raft-log";
pub(crate) const IMAP_HC2_DIR: &str = "imap-hc2";
const NODE_IDENTITY_FORMAT_VERSION: u32 = 1;
static NODE_IDENTITY_TEMP_SEQ: AtomicU64 = AtomicU64::new(0);

type NetworkedRaftRuntime = RaftMetadataRuntime<SledRaftLogStore>;
type SharedRaftPeers = Arc<RwLock<BTreeMap<u64, RaftPeer>>>;
type SharedRaftVoterSet = Arc<RwLock<BTreeSet<u64>>>;
type OwnerService<S = SledRaftLogStore> = Arc<OnceLock<Arc<RoutedValueBackend<S>>>>;
type ReadTransportSender = mpsc::Sender<Vec<RaftWireMessage>>;

pub(crate) struct MemberServices {
    pub cache: HydraCache,
    pub grid: Arc<dyn GridControlPlaneHandle>,
    pub hc2: Option<crate::Hc2ClientPlaneService>,
}

/// Build the grid-mode cache used by a member-role daemon.
pub(crate) fn build_member(config: &ServerConfig) -> Result<MemberServices, ServerConfigError> {
    if use_inprocess_grid() {
        if s2_requested() {
            return Err(ServerConfigError::GridHostStart(
                "OD7 S2 requires a networked member".to_owned(),
            ));
        }
        if config.distributed_hc2.is_some() {
            return Err(ServerConfigError::InvalidDistributedHc2(
                "requires the networked grid",
            ));
        }
        return build_inprocess_member(config);
    }
    build_networked_member(config)
}

pub(crate) fn s2_requested() -> bool {
    [
        "HC_OD7_S2_DIR",
        "HC_OD7_S2_ID",
        "HC_OD7_S2_SLOT",
        "HC_OD7_S2_PARENT",
    ]
    .into_iter()
    .any(|key| env::var_os(key).is_some())
}

fn build_inprocess_member(config: &ServerConfig) -> Result<MemberServices, ServerConfigError> {
    let control_plane =
        Arc::new(RaftStyleMetadataControlPlane::new(DEFAULT_CLUSTER_NAME).with_term(1));
    let (cache, runtime) = start_inprocess_member_cache(config, control_plane.clone())?;
    Ok(MemberServices {
        cache,
        grid: Arc::new(InProcessGridHandle::new(control_plane, runtime)),
        hc2: None,
    })
}

fn build_networked_member(config: &ServerConfig) -> Result<MemberServices, ServerConfigError> {
    let (stack, runtime) = start_networked_member_stack(config)?;
    let cache = stack.cache.clone();
    let host = MemberReadHost(Arc::new(NetworkedGridHandle::new(stack, Some(runtime))));
    let hc2 = match &config.distributed_hc2 {
        Some(profile) => Some(
            host.attach_distributed_hc2(config, profile.clone())
                .map_err(|error| ServerConfigError::GridHostStart(error.to_string()))?,
        ),
        None => None,
    };
    Ok(MemberServices {
        cache,
        grid: host.0,
        hc2,
    })
}

fn start_networked_member_stack(
    config: &ServerConfig,
) -> Result<(NetworkedMemberStack, DedicatedGridRuntime), ServerConfigError> {
    if tokio::runtime::Handle::try_current().is_ok() {
        let config = config.clone();
        return std::thread::spawn(move || start_networked_member_stack_without_current(&config))
            .join()
            .map_err(|_| {
                ServerConfigError::GridHostStart(
                    "networked member startup helper thread panicked".to_owned(),
                )
            })?;
    }

    start_networked_member_stack_without_current(config)
}

thread_local! { static GRID_WORKER: std::cell::Cell<bool> = const { std::cell::Cell::new(false) }; }

/// The grid runs on one worker: the Raft clock, messages and writes share it.
pub(crate) fn grid_runtime() -> std::io::Result<tokio::runtime::Runtime> {
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(1)
        .thread_name("hydracache-grid-host")
        .on_thread_start(|| GRID_WORKER.set(true))
        .enable_all()
        .build()
}

/// Whether blocking this thread would stop the grid. An application can run
/// the value plane on its own runtime, where `block_in_place` may panic.
pub(crate) fn on_grid_worker() -> bool {
    GRID_WORKER.get()
}

fn start_networked_member_stack_without_current(
    config: &ServerConfig,
) -> Result<(NetworkedMemberStack, DedicatedGridRuntime), ServerConfigError> {
    let runtime =
        grid_runtime().map_err(|error| ServerConfigError::GridHostStart(error.to_string()))?;
    let stack = runtime
        .block_on(networked_member_stack(config))
        .map_err(|error| ServerConfigError::GridHostStart(error.to_string()))?;
    Ok((stack, DedicatedGridRuntime::new(runtime)))
}

async fn networked_member_stack(config: &ServerConfig) -> CacheResult<NetworkedMemberStack> {
    #[cfg(not(all(feature = "od7-r9", target_os = "linux")))]
    if s2_requested() {
        return Err(CacheError::Backend(
            "OD7 S2 requires the od7-r9 server feature on Linux".to_owned(),
        ));
    }
    #[cfg(not(feature = "od7-r9"))]
    if env::var_os("HYDRACACHE_OD7_RTT_REGISTRATION").is_some() {
        return Err(CacheError::Backend(
            "R9 registration requires the od7-r9 server feature".to_owned(),
        ));
    }
    #[cfg(not(all(feature = "od7-r9", target_os = "linux")))]
    if env::var_os("OD7_R9_DIR").is_some() || env::var_os("OD7_R9_SLOT").is_some() {
        return Err(CacheError::Backend(
            "the R9 probe worker requires the od7-r9 server feature on Linux".to_owned(),
        ));
    }
    #[cfg(not(all(feature = "od7-r9", feature = "od7-read-trace", target_os = "linux")))]
    if [
        "OD7_LOCAL_189_DIR",
        "OD7_LOCAL_189_SLOT",
        "OD7_LOCAL_190_TRACE",
        "OD7_LOCAL_190_HOLD",
    ]
    .into_iter()
    .any(|key| env::var_os(key).is_some())
    {
        return Err(CacheError::Backend(
            "the local OD7 worker and observer require both od7-r9 and od7-read-trace on Linux"
                .to_owned(),
        ));
    }
    let test_snapshot_handler_delay = test_snapshot_handler_delay_from_env(config)?;
    let storage_dir = config.storage_dir.as_ref().ok_or_else(|| {
        CacheError::Backend("member role requires storage_dir before grid host startup".to_owned())
    })?;
    let identity = resolve_member_identity(config, storage_dir)?;
    let node_id = identity.node_id;
    let raft_node_id = identity.raft_node_id;
    #[cfg(all(feature = "od7-read-trace", target_os = "linux"))]
    hydracache_cluster_raft::od7_read_trace::h6::install_clock(
        || {
            let time = rustix::time::clock_gettime(rustix::time::ClockId::Monotonic);
            (time.tv_sec as u64) * 1_000_000_000 + (time.tv_nsec as u64)
        },
        raft_node_id,
    );
    let topology = raft_topology(config, node_id.clone(), raft_node_id)?;
    let raft_log_dir = storage_dir.join(RAFT_LOG_DIR);
    fs::create_dir_all(&raft_log_dir).map_err(|error| {
        CacheError::Backend(format!(
            "failed to create raft log directory {}: {error}",
            raft_log_dir.display()
        ))
    })?;
    let start_mode = resolved_start_mode(config);
    #[cfg(all(feature = "od7-r9", feature = "od7-read-trace", target_os = "linux"))]
    let local_189 = Local189Startup::from_env(config, &topology, start_mode, raft_node_id)?;
    #[cfg(all(feature = "od7-r9", target_os = "linux"))]
    let mut s2 = crate::od7_s2::Gate::from_env()?;
    #[cfg(all(feature = "od7-r9", target_os = "linux"))]
    if let Some(gate) = &s2 {
        if start_mode != ResolvedClusterStartMode::Bootstrap
            || topology.voters.len() != 3
            || !config.cluster_addr.ip().is_loopback()
            || config.cluster_advertise_endpoint() != config.cluster_addr.to_string()
            || topology.peers.values().any(|peer| {
                !peer
                    .endpoint
                    .parse::<SocketAddr>()
                    .is_ok_and(|address| address.ip().is_loopback())
            })
        {
            return Err(crate::od7_s2::refuse(
                "S2 requires three loopback bootstrap voters",
            ));
        }
        #[cfg(feature = "od7-read-trace")]
        if local_189.is_some() {
            return Err(crate::od7_s2::refuse(
                "S2 cannot be combined with the historical startup barrier",
            ));
        }
        gate.check_campaign_slot(raft_node_id == topology.bootstrap_raft_node_id)?;
    }

    let raft_config = match start_mode {
        ResolvedClusterStartMode::Bootstrap => RaftMetadataRuntimeConfig::multi_voter(
            DEFAULT_CLUSTER_NAME,
            raft_node_id,
            topology.voters.clone(),
        )
        .auto_campaign(!topology.multi_voter)
        .ticks(topology.election_tick_for(raft_node_id), 1),
        ResolvedClusterStartMode::Join => RaftMetadataRuntimeConfig::try_joining(
            DEFAULT_CLUSTER_NAME,
            raft_node_id,
            topology.remote_voters(raft_node_id),
        )?
        .ticks(topology.joiner_election_tick(), 1),
    };
    let raft = Arc::new(RaftMetadataRuntime::sled_with_config(
        raft_config,
        &raft_log_dir,
    )?);
    let generation = next_member_generation(&raft, &node_id);
    let discovery = Arc::new(
        ChitchatDiscovery::spawn_udp(
            ChitchatDiscoveryConfig::new(
                DEFAULT_CLUSTER_NAME,
                node_id.clone(),
                generation,
                config.cluster_addr,
            )
            .seed_nodes(config.seeds.clone()),
        )
        .await?,
    );
    if matches!(start_mode, ResolvedClusterStartMode::Join) {
        announce_join_candidate(&discovery, node_id.clone(), generation, config).await?;
    }
    let bridge = ClusterAdmissionBridge::new(discovery.clone(), raft.clone());
    let route_auth = cluster_route_auth(config, &node_id)?;
    let raft_peers = Arc::new(RwLock::new((*topology.peers).clone()));
    let last_voters = Arc::new(RwLock::new(
        raft.voter_ids()?.into_iter().collect::<BTreeSet<_>>(),
    ));
    let suppressed_raft_promotions = Arc::new(RwLock::new(BTreeSet::new()));
    let last_materialized_member_voters = Arc::new(RwLock::new(
        raft.members()
            .into_iter()
            .filter(|member| member.is_member())
            .map(|member| crate::grid_host::raft_node_id(&member.node_id))
            .collect::<BTreeSet<_>>(),
    ));
    let pending_voter_removals = Arc::new(RwLock::new(BTreeSet::new()));
    let use_network_sink =
        topology.multi_voter || matches!(start_mode, ResolvedClusterStartMode::Join);
    let drive_diagnostics = Arc::new(GridDriveDiagnostics::default());
    let drain_handoff = Arc::new(DrainHandoff::default());
    let network_sink = if use_network_sink {
        Some(Arc::new(
            HttpRaftMessageSink::new(
                node_id.clone(),
                raft_node_id,
                raft_peers.clone(),
                route_auth.clone(),
                config,
            )?
            .with_snapshot_feedback(raft.clone(), drive_diagnostics.clone())
            .with_drain_handoff(raft.clone(), drain_handoff.clone()),
        ))
    } else {
        None
    };
    let message_sink: Arc<dyn RaftMessageSink> = match &network_sink {
        Some(sink) => sink.clone(),
        None => Arc::new(NoopRaftMessageSink),
    };
    let value_replica = Arc::new(OnceLock::new());
    let owner_service = OwnerService::default();
    let draining = Arc::new(AtomicBool::new(false));
    let drain_remove_proposed = Arc::new(AtomicBool::new(false));
    let (shutdown, _) = watch::channel(false);
    let (read_transport, read_transport_worker) = spawn_read_transport_worker(
        message_sink.clone(),
        drive_diagnostics.clone(),
        shutdown.subscribe(),
    );
    #[cfg(all(feature = "od7-r9", target_os = "linux"))]
    let (release_tick, wait_tick) = {
        let gated = s2.is_some();
        #[cfg(feature = "od7-read-trace")]
        let gated = gated || local_189.is_some();
        gated.then(tokio::sync::oneshot::channel).unzip()
    };
    #[cfg(all(feature = "od7-r9", target_os = "linux"))]
    let (report_grid, wait_grid) = s2.as_ref().map(|_| tokio::sync::oneshot::channel()).unzip();
    let grid_drive_worker = spawn_grid_drive(
        #[cfg(all(feature = "od7-r9", target_os = "linux"))]
        wait_tick,
        #[cfg(all(feature = "od7-r9", target_os = "linux"))]
        s2.clone().zip(report_grid),
        GridDriveHandles {
            raft: raft.clone(),
            message_sink: message_sink.clone(),
            network_sink: network_sink.clone(),
            raft_peers: raft_peers.clone(),
            drain_peer_observations: {
                let discovery = discovery.clone();
                Arc::new(move || discovery.try_drain_peer_observations())
            },
            diagnostics: drive_diagnostics.clone(),
            last_voters,
            suppressed_raft_promotions,
            last_materialized_member_voters,
            pending_voter_removals,
            local_node_id: node_id.clone(),
            local_raft_node_id: raft_node_id,
            local_endpoint: config.cluster_advertise_endpoint(),
            local_generation: generation,
            draining: draining.clone(),
            drain_handoff: drain_handoff.clone(),
            drain_remove_proposed: drain_remove_proposed.clone(),
        },
        discovery.clone(),
        shutdown.subscribe(),
    );
    spawn_admission_drive(bridge.clone(), shutdown.subscribe());
    #[cfg(all(feature = "od7-r9", target_os = "linux"))]
    let s2_deadline = s2.as_ref().map(|_| crate::od7_s2::deadline());
    #[cfg(all(feature = "od7-r9", target_os = "linux"))]
    let (first_pending, wait_pending) =
        s2.as_ref().map(|_| tokio::sync::oneshot::channel()).unzip();
    spawn_cluster_transport(
        config,
        node_id.clone(),
        generation,
        ClusterTransportHandles {
            raft: raft.clone(),
            message_sink: message_sink.clone(),
            read_transport,
            raft_peers: raft_peers.clone(),
            drive_diagnostics: drive_diagnostics.clone(),
            value_replica: value_replica.clone(),
            owner_service: owner_service.clone(),
            draining: draining.clone(),
            test_snapshot_handler_delay,
            #[cfg(all(feature = "od7-r9", target_os = "linux"))]
            first_pending,
        },
        route_auth.clone(),
        shutdown.subscribe(),
        #[cfg(all(feature = "od7-r9", feature = "od7-read-trace", target_os = "linux"))]
        local_189.as_ref(),
    )
    .await?;
    #[cfg(all(feature = "od7-r9", target_os = "linux"))]
    let s2_roster = match (s2.as_mut(), wait_pending, s2_deadline) {
        (Some(gate), Some(pending), Some(deadline)) => {
            Some(gate.before_tick(pending, deadline).await?)
        }
        _ => None,
    };
    #[cfg(all(feature = "od7-r9", target_os = "linux"))]
    if let (Some(wait), Some(deadline)) = (wait_grid, s2_deadline) {
        tokio::time::timeout_at(deadline, wait)
            .await
            .map_err(|_| crate::od7_s2::refuse("timed out waiting for the grid thread"))?
            .map_err(|_| crate::od7_s2::refuse("grid thread ended before startup release"))??;
    }
    #[cfg(all(feature = "od7-r9", target_os = "linux"))]
    if let Some(release) = release_tick {
        release.send(()).map_err(|_| {
            CacheError::Backend("OD7 grid drive ended before startup release".to_owned())
        })?;
    }
    match start_mode {
        ResolvedClusterStartMode::Bootstrap if use_network_sink => {
            let campaign = raft_node_id == topology.bootstrap_raft_node_id;
            #[cfg(all(feature = "od7-r9", feature = "od7-read-trace", target_os = "linux"))]
            let campaign = match local_189.as_ref() {
                // Only after the registered three-member loopback listener barrier.
                Some(local) if std::env::var("OD7_LOCAL_SCOPE").as_deref() == Ok("role191") => {
                    match std::env::var("OD7_LOCAL_191_LEADER").as_deref() {
                        Ok("0") => local.slot == 0,
                        Ok("2") => local.slot == 2,
                        _ => return Err(Local189Startup::error("expected local leader 0 or 2")),
                    }
                }
                _ => campaign,
            };
            if campaign {
                #[cfg(all(feature = "od7-r9", target_os = "linux"))]
                if let (Some(gate), Some(roster), Some(deadline)) =
                    (s2.as_ref(), s2_roster.as_ref(), s2_deadline)
                {
                    gate.before_campaign(roster, deadline).await?;
                }
                let _ = send_raft_messages_with_diagnostics(
                    &message_sink,
                    raft.campaign()?,
                    Some(drive_diagnostics.as_ref()),
                )
                .await;
            }
            wait_for_raft_leader(&raft).await?;
            #[cfg(all(feature = "od7-r9", target_os = "linux"))]
            if s2.is_some() && raft.leader_id() != Some(topology.bootstrap_raft_node_id) {
                return Err(crate::od7_s2::refuse(
                    "the observed leader differs from S2 slot 2",
                ));
            }
        }
        ResolvedClusterStartMode::Join => {
            wait_for_join_complete(&raft, raft_node_id, config.join_timeout()).await?;
        }
        ResolvedClusterStartMode::Bootstrap => {}
    }

    let cache = networked_member_cache(
        config,
        raft.clone(),
        discovery.clone(),
        node_id.clone(),
        generation,
    )
    .await?;
    let (management_scheme, management_client) = raft_http_client(config)?;
    let management_transport: Arc<dyn ManagementPeerTransport> =
        Arc::new(HttpManagementPeerTransport::new(
            management_client,
            route_auth,
            management_scheme == "https",
        ));

    Ok(NetworkedMemberStack {
        cache,
        node_id,
        generation,
        raft_node_id,
        raft_peers,
        raft,
        discovery,
        bridge,
        message_sink,
        network_sink,
        value_replica,
        owner_service,
        drive_diagnostics,
        draining,
        drain_handoff,
        drain_remove_proposed,
        raft_compaction_enabled: config.raft_compaction_enabled,
        management_transport,
        shutdown,
        grid_drive_worker,
        read_transport_worker,
    })
}

fn next_member_generation(
    raft: &NetworkedRaftRuntime,
    node_id: &ClusterNodeId,
) -> ClusterGeneration {
    let materialized = raft
        .members()
        .into_iter()
        .filter_map(|member| (member.node_id == *node_id).then_some(member.generation));
    let retained = raft
        .commands()
        .into_iter()
        .filter_map(|command| match command {
            RaftMetadataCommand::MemberUpsert {
                node_id: command_node_id,
                generation,
                ..
            } if command_node_id == *node_id => Some(generation),
            _ => None,
        });
    materialized
        .chain(retained)
        .max()
        .map(ClusterGeneration::next)
        .unwrap_or_else(|| ClusterGeneration::new(1))
}

async fn networked_member_cache(
    config: &ServerConfig,
    raft: Arc<NetworkedRaftRuntime>,
    discovery: Arc<ChitchatDiscovery>,
    node_id: ClusterNodeId,
    generation: ClusterGeneration,
) -> CacheResult<HydraCache> {
    let deadline = Instant::now() + config.join_timeout();
    loop {
        let mut builder = HydraCache::member()
            .cluster(DEFAULT_CLUSTER_NAME)
            .control_plane(raft.clone())
            .discovery(discovery.clone())
            .node_id(node_id.clone())
            .generation(generation)
            .bind(config.cluster_addr.to_string())
            .diagnostics_endpoint(format!("http://{}", config.admin_api.listen_addr));
        for seed in &config.seeds {
            builder = builder.bootstrap(seed.clone());
        }
        match builder.start().await {
            Ok(cache) => return Ok(cache),
            Err(error)
                if is_retryable_member_admission_error(&error) && Instant::now() < deadline =>
            {
                // A durable follower can be behind the retained Raft log while
                // its own id/generation upsert commits on the leader. Keep the
                // already-running transport and drive alive so snapshot catch-up
                // can materialize that exact command locally. The same bounded
                // retry also covers the explicit no-leader interval during a
                // failover election. Both paths retry the idempotent admission
                // only within the configured join bound.
                tokio::time::sleep(GRID_DRIVE_INTERVAL).await;
            }
            Err(error) => {
                return Err(CacheError::Backend(format!(
                    "failed to admit local member {node_id} at generation {}: {error}",
                    generation.value()
                )))
            }
        }
    }
}

fn is_retryable_member_admission_error(error: &CacheError) -> bool {
    matches!(
        error,
        CacheError::Backend(message)
            if message.contains(FORWARDED_APPLY_TIMEOUT_MARKER)
                || message.contains(ELECTION_IN_PROGRESS_MARKER)
    )
}

async fn inprocess_member_cache(
    config: &ServerConfig,
    control_plane: Arc<RaftStyleMetadataControlPlane>,
) -> hydracache::CacheResult<HydraCache> {
    let mut builder = HydraCache::member()
        .memory_instrumentation_mode(config.memory_instrumentation_mode)
        .cluster(DEFAULT_CLUSTER_NAME)
        .control_plane(control_plane.clone())
        .node_id(member_node_id(config))
        .generation(ClusterGeneration::new(1))
        .bind(config.cluster_addr.to_string())
        .diagnostics_endpoint(format!("http://{}", config.admin_api.listen_addr));
    for seed in &config.seeds {
        builder = builder.bootstrap(seed.clone());
    }
    builder.start().await
}

fn start_inprocess_member_cache(
    config: &ServerConfig,
    control_plane: Arc<RaftStyleMetadataControlPlane>,
) -> Result<(HydraCache, Option<Arc<tokio::runtime::Runtime>>), ServerConfigError> {
    if tokio::runtime::Handle::try_current().is_ok() {
        let cache = poll_immediate(inprocess_member_cache(config, control_plane))?
            .map_err(|error| ServerConfigError::GridHostStart(error.to_string()))?;
        return Ok((cache, None));
    }

    let runtime = Arc::new(
        grid_runtime().map_err(|error| ServerConfigError::GridHostStart(error.to_string()))?,
    );
    let cache = runtime
        .block_on(inprocess_member_cache(config, control_plane))
        .map_err(|error| ServerConfigError::GridHostStart(error.to_string()))?;
    Ok((cache, Some(runtime)))
}

struct ClusterTransportHandles {
    test_snapshot_handler_delay: Option<Duration>,
    #[cfg(all(feature = "od7-r9", target_os = "linux"))]
    first_pending: Option<tokio::sync::oneshot::Sender<Option<String>>>,
    raft: Arc<NetworkedRaftRuntime>,
    message_sink: Arc<dyn RaftMessageSink>,
    read_transport: ReadTransportSender,
    raft_peers: SharedRaftPeers,
    drive_diagnostics: Arc<GridDriveDiagnostics>,
    value_replica: Arc<OnceLock<Arc<ValueReplica>>>,
    owner_service: OwnerService,
    draining: Arc<AtomicBool>,
}

#[derive(Debug)]
struct RaftLocalManagementSnapshotProvider {
    node_id: ClusterNodeId,
    generation: ClusterGeneration,
    raft_node_id: u64,
    raft: Arc<NetworkedRaftRuntime>,
    owner_service: OwnerService,
}

impl LocalManagementSnapshotProvider for RaftLocalManagementSnapshotProvider {
    fn local_snapshot(&self) -> Option<ManagementMemberSnapshot> {
        let metadata = self.raft.metadata_snapshot();
        let progress = self.raft.snapshot();
        let last_snapshot_index = self
            .raft
            .log_compaction_observation()
            .ok()
            .map(|observation| observation.snapshot_index);
        Some(ManagementMemberSnapshot {
            schema_version: hydracache_observability::MANAGEMENT_API_SCHEMA_VERSION,
            node_id: self.node_id.to_string(),
            generation: self.generation.value(),
            authority_epoch: metadata.epoch.value(),
            observation_seq: metadata.commit_index,
            imap: None,
            consensus: Some(ManagementConsensusObservation {
                commit_index: progress.commit_index,
                applied_index: progress.applied_index,
                last_snapshot_index,
                catch_up_target: metadata.commit_index,
                voter: self
                    .raft
                    .voter_ids()
                    .is_ok_and(|voters| voters.contains(&self.raft_node_id)),
            }),
        })
    }

    fn local_imap_snapshot(&self) -> Option<ManagementMemberSnapshot> {
        let mut report = self.local_snapshot()?;
        report.schema_version = crate::management_aggregation::IMAP_SNAPSHOT_SCHEMA_VERSION;
        report.consensus = None;
        if let Some(ops) = self
            .owner_service
            .get()
            .and_then(|service| service.operations())
        {
            let cut = self.raft.partition_snapshot()?;
            if cut.epoch.value() != report.authority_epoch {
                return None;
            }
            report.imap = Some(
                ops.evidence(Some((cut.epoch, cut.applied_index == cut.commit_index)))
                    .into(),
            );
        }
        Some(report)
    }
}

#[cfg(all(feature = "od7-r9", feature = "od7-read-trace", target_os = "linux"))]
struct Local189Startup {
    root: PathBuf,
    slot: u8,
}

#[cfg(all(feature = "od7-r9", feature = "od7-read-trace", target_os = "linux"))]
impl Local189Startup {
    const WAIT: Duration = Duration::from_secs(4);

    fn from_env(
        config: &ServerConfig,
        topology: &RaftTopology,
        mode: ResolvedClusterStartMode,
        raft_node_id: u64,
    ) -> CacheResult<Option<Self>> {
        let Some(root) = env::var_os("OD7_LOCAL_189_DIR") else {
            return Ok(None);
        };
        let slot = match env::var("OD7_LOCAL_189_SLOT").as_deref() {
            Ok("0") => 0,
            Ok("1") => 1,
            Ok("2") => 2,
            _ => return Err(Self::error("OD7_LOCAL_189_SLOT must be 0, 1 or 2")),
        };
        if !config.cluster_addr.ip().is_loopback()
            || env::var_os("HYDRACACHE_OD7_RTT_REGISTRATION").is_none()
        {
            return Err(Self::error(
                "a loopback cluster listener and R9 registration are required",
            ));
        }
        if mode != ResolvedClusterStartMode::Bootstrap
            || topology.voters.len() != 3
            || (raft_node_id == topology.bootstrap_raft_node_id) != (slot == 2)
        {
            return Err(Self::error(
                "three bootstrap voters with explicit campaign in slot 2 are required",
            ));
        }
        Ok(Some(Self {
            root: fs::canonicalize(root).map_err(Self::error)?,
            slot,
        }))
    }

    async fn wait_for_roster(
        &self,
        endpoint: &crate::od7_rtt::RttEndpoint,
        listen: axum_server::Handle<SocketAddr>,
        mut server: tokio::task::JoinHandle<std::io::Result<()>>,
        address: SocketAddr,
    ) -> CacheResult<()> {
        use std::io::Write;

        #[derive(Deserialize, Serialize)]
        struct Ready {
            slot: u8,
            pid: u32,
            registration_sha256: String,
        }

        if endpoint.slot() != self.slot
            || endpoint
                .registration()
                .members
                .iter()
                .any(|m| !m.address.ip().is_loopback())
        {
            return Err(Self::error("registered slot or loopback roster differs"));
        }
        let wait = async {
            if listen.listening().await != Some(address) {
                return Err(Self::error(
                    "local R9 listener did not report its registered address",
                ));
            }
            let directory = self.root.join("listeners");
            fs::create_dir_all(&directory).map_err(Self::error)?;
            let mark_path = |slot| directory.join(format!("ready-{slot}.json"));
            let registration_sha256 = endpoint.registration_sha256();
            let mut receipt = tempfile::NamedTempFile::new_in(&directory).map_err(Self::error)?;
            serde_json::to_writer(
                &mut receipt,
                &Ready {
                    slot: self.slot,
                    pid: std::process::id(),
                    registration_sha256: registration_sha256.to_owned(),
                },
            )
            .map_err(Self::error)?;
            receipt.flush().map_err(Self::error)?;
            receipt
                .persist_noclobber(mark_path(self.slot))
                .map_err(Self::error)?;

            loop {
                if self.root.join("stop").try_exists().map_err(Self::error)? {
                    return Err(Self::error(
                        "controller stopped before all R9 listeners became ready",
                    ));
                }
                let mut pids = BTreeSet::new();
                for slot in 0..3 {
                    let bytes = match fs::read(mark_path(slot)) {
                        Ok(bytes) => bytes,
                        Err(error) if error.kind() == std::io::ErrorKind::NotFound => break,
                        Err(error) => return Err(Self::error(error)),
                    };
                    let ready: Ready = serde_json::from_slice(&bytes).map_err(Self::error)?;
                    if ready.slot != slot
                        || ready.registration_sha256 != registration_sha256
                        || ready.pid == 0
                        || !pids.insert(ready.pid)
                    {
                        return Err(Self::error("R9 listener receipt differs from the roster"));
                    }
                }
                if pids.len() == 3 {
                    return Ok(());
                }
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
        };
        tokio::select! {
            result = tokio::time::timeout(Self::WAIT, wait) => {
                result.map_err(|_| Self::error("timed out waiting for all R9 listeners"))?
            }
            _ = &mut server => Err(Self::error("local R9 listener exited during startup")),
        }
    }

    fn error(error: impl fmt::Display) -> CacheError {
        CacheError::Backend(format!("OD7 §189 startup refused: {error}"))
    }
}

async fn spawn_cluster_transport(
    config: &ServerConfig,
    node_id: ClusterNodeId,
    generation: ClusterGeneration,
    handles: ClusterTransportHandles,
    auth: ClusterRouteAuth,
    mut shutdown: watch::Receiver<bool>,
    #[cfg(all(feature = "od7-r9", feature = "od7-read-trace", target_os = "linux"))]
    local_189: Option<&Local189Startup>,
) -> CacheResult<()> {
    #[cfg(all(feature = "od7-r9", target_os = "linux"))]
    let first_pending = handles.first_pending;
    TlsStartupPolicy::new(config.cluster_addr, config.tls.enabled)
        .acknowledge_insecure(config.tls.acknowledge_insecure)
        .validate()
        .map_err(|error| CacheError::Backend(error.to_string()))?;
    let listener = StdTcpListener::bind(config.cluster_addr).map_err(|error| {
        CacheError::Backend(format!("failed to bind cluster transport: {error}"))
    })?;
    listener.set_nonblocking(true).map_err(|error| {
        CacheError::Backend(format!(
            "failed to configure cluster transport listener: {error}"
        ))
    })?;
    let snapshot_provider: Arc<dyn LocalManagementSnapshotProvider> =
        Arc::new(RaftLocalManagementSnapshotProvider {
            node_id: node_id.clone(),
            generation,
            raft_node_id: raft_node_id(&node_id),
            raft: Arc::clone(&handles.raft),
            owner_service: handles.owner_service.clone(),
        });
    let routes = AxumClusterMessageService::new(
        node_id.clone(),
        Arc::new(RaftClusterMessageHandler {
            node_id: node_id.clone(),
            raft_node_id: raft_node_id(&node_id),
            raft: handles.raft,
            message_sink: handles.message_sink,
            read_transport: handles.read_transport,
            raft_peers: handles.raft_peers,
            drive_diagnostics: handles.drive_diagnostics,
            value_replica: handles.value_replica,
            owner_service: handles.owner_service,
            draining: handles.draining,
            test_snapshot_handler_delay: handles.test_snapshot_handler_delay,
        }),
        auth.clone(),
    )
    .routes()
    .merge(ManagementSnapshotRpcService::new(snapshot_provider, auth).routes());
    #[cfg(feature = "od7-r9")]
    if let Some((endpoint, registration_path)) = crate::od7_rtt::RttEndpoint::from_grid(
        node_id.as_str(),
        generation.value(),
        config.cluster_addr,
        &config.tls,
    )
    .map_err(|error| CacheError::Backend(error.to_string()))?
    {
        let listen = axum_server::Handle::new();
        let _server = endpoint
            .clone()
            .serve_with_handle(
                listener,
                routes,
                shutdown.clone(),
                listen.clone(),
                #[cfg(target_os = "linux")]
                first_pending,
            )
            .map_err(|error| {
                CacheError::Backend(format!("failed to start R9 TLS cluster listener: {error}"))
            })?;
        #[cfg(all(feature = "od7-read-trace", target_os = "linux"))]
        if let Some(gate) = local_189 {
            gate.wait_for_roster(&endpoint, listen, _server, config.cluster_addr)
                .await?;
        }
        endpoint.publish_grid(config.cluster_addr);
        endpoint.watch_grid_registration(registration_path, shutdown);
        return Ok(());
    }
    // Keep small, latency-sensitive Raft responses from waiting on TCP coalescing.
    let acceptor = axum_server::accept::NoDelayAcceptor::new();
    if config.tls.enabled {
        install_default_rustls_provider();
        let cert_path = config
            .tls
            .cert_path
            .as_deref()
            .ok_or_else(|| CacheError::Backend("tls.enabled requires cert_path".to_owned()))?;
        let key_path = config
            .tls
            .key_path
            .as_deref()
            .ok_or_else(|| CacheError::Backend("tls.enabled requires key_path".to_owned()))?;
        let rustls_config = RustlsConfig::from_pem_file(cert_path, key_path)
            .await
            .map_err(|error| {
                CacheError::Backend(format!(
                    "failed to load cluster TLS cert/key {} / {}: {error}",
                    cert_path.display(),
                    key_path.display()
                ))
            })?;
        let server = axum_server::from_tcp_rustls(listener, rustls_config)
            .map_err(|error| {
                CacheError::Backend(format!("failed to start TLS cluster transport: {error}"))
            })?
            .map(|tls| tls.acceptor(acceptor));
        tokio::spawn(async move {
            let handle = axum_server::Handle::new();
            let shutdown_handle = handle.clone();
            tokio::spawn(async move {
                wait_for_shutdown(&mut shutdown).await;
                shutdown_handle.graceful_shutdown(None);
            });
            let serving = server.handle(handle).serve(routes.into_make_service());
            #[cfg(all(feature = "od7-r9", target_os = "linux"))]
            let serving = crate::od7_s2::serve(serving, first_pending.map(|sender| (sender, None)));
            let _ = serving.await;
        });
    } else {
        let server = axum_server::from_tcp(listener)
            .map_err(|error| {
                CacheError::Backend(format!("failed to start cluster transport: {error}"))
            })?
            .acceptor(acceptor);
        tokio::spawn(async move {
            let handle = axum_server::Handle::new();
            let shutdown_handle = handle.clone();
            tokio::spawn(async move {
                wait_for_shutdown(&mut shutdown).await;
                shutdown_handle.graceful_shutdown(None);
            });
            let serving = server.handle(handle).serve(routes.into_make_service());
            #[cfg(all(feature = "od7-r9", target_os = "linux"))]
            let serving = crate::od7_s2::serve(serving, first_pending.map(|sender| (sender, None)));
            let _ = serving.await;
        });
    }
    Ok(())
}

async fn wait_for_shutdown(shutdown: &mut watch::Receiver<bool>) {
    loop {
        if *shutdown.borrow() {
            break;
        }
        if shutdown.changed().await.is_err() {
            break;
        }
    }
}

fn cluster_route_auth(
    config: &ServerConfig,
    node_id: &ClusterNodeId,
) -> CacheResult<ClusterRouteAuth> {
    if let Some(identity) = cluster_auth_provider(config, node_id)? {
        return Ok(ClusterRouteAuth::secure(
            Arc::new(identity),
            Arc::new(AllowAllAuthorizer),
        ));
    }
    if config.tls.enabled {
        return Err(CacheError::Backend(
            "tls.enabled member requires [cluster_auth]: a TLS listener without peer auth rejects every inbound raft message and the cluster cannot form"
                .to_owned(),
        ));
    }
    Ok(
        ClusterRouteAuth::missing_provider().acknowledge_insecure_trust_boundary(
            config.cluster_addr.ip().is_loopback() || config.tls.acknowledge_insecure,
        ),
    )
}

fn cluster_auth_provider(
    config: &ServerConfig,
    node_id: &ClusterNodeId,
) -> CacheResult<Option<StaticNodeIdentityProvider>> {
    let Some(key_id) = config.cluster_auth.key_id.as_deref() else {
        return Ok(None);
    };
    let token_file = config.cluster_auth.token_file.as_deref().ok_or_else(|| {
        CacheError::Backend("cluster_auth requires key_id and readable token_file".to_owned())
    })?;
    let token = read_cluster_auth_token(token_file, "cluster_auth")?;
    let mut provider = StaticNodeIdentityProvider::new(node_id.clone(), key_id, token);
    if let Some(previous_key_id) = config.cluster_auth.previous_key_id.as_deref() {
        let previous_token_file = config
            .cluster_auth
            .previous_token_file
            .as_deref()
            .ok_or_else(|| {
                CacheError::Backend(
                    "cluster_auth.previous requires key_id and readable token_file".to_owned(),
                )
            })?;
        let previous_token = read_cluster_auth_token(previous_token_file, "cluster_auth.previous")?;
        provider = provider.with_previous(previous_key_id, previous_token);
    }
    Ok(Some(provider))
}

fn read_cluster_auth_token(path: &Path, section: &str) -> CacheResult<String> {
    let token = fs::read_to_string(path).map_err(|error| {
        CacheError::Backend(format!(
            "failed to read {section}.token_file {}: {error}",
            path.display()
        ))
    })?;
    let token = token.trim_end_matches(['\r', '\n']).to_owned();
    if token.trim().is_empty() {
        return Err(CacheError::Backend(format!(
            "{section}.token_file {} is empty",
            path.display()
        )));
    }
    Ok(token)
}

async fn announce_join_candidate(
    discovery: &ChitchatDiscovery,
    node_id: ClusterNodeId,
    generation: ClusterGeneration,
    config: &ServerConfig,
) -> CacheResult<()> {
    let candidate = ClusterCandidate::member(node_id)
        .generation(generation)
        .endpoints(ClusterEndpoints::new().control(config.cluster_advertise_endpoint()));
    discovery.announce(candidate).await
}

#[derive(Clone)]
struct GridDriveHandles {
    raft: Arc<NetworkedRaftRuntime>,
    message_sink: Arc<dyn RaftMessageSink>,
    network_sink: Option<Arc<HttpRaftMessageSink>>,
    raft_peers: SharedRaftPeers,
    drain_peer_observations: Arc<dyn Fn() -> Option<DrainPeerObservations> + Send + Sync>,
    diagnostics: Arc<GridDriveDiagnostics>,
    last_voters: SharedRaftVoterSet,
    suppressed_raft_promotions: SharedRaftVoterSet,
    last_materialized_member_voters: SharedRaftVoterSet,
    pending_voter_removals: SharedRaftVoterSet,
    local_node_id: ClusterNodeId,
    local_raft_node_id: u64,
    local_endpoint: String,
    local_generation: ClusterGeneration,
    draining: Arc<AtomicBool>,
    drain_handoff: Arc<DrainHandoff>,
    drain_remove_proposed: Arc<AtomicBool>,
}

#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
#[path = "od7_ax42_grid_thread.rs"]
mod ax42_grid_thread;

#[cfg(feature = "od7-read-trace")]
use hydracache_cluster_raft::od7_raft_timing;

#[cfg(feature = "od7-read-trace")]
struct GridDriveTiming {
    deadline: Instant,
}

#[cfg(feature = "od7-read-trace")]
tokio::task_local! {
    static GRID_DRIVE_TIMING: GridDriveTiming;
}

#[cfg(feature = "od7-read-trace")]
struct GridTickTimingShutdown<'a>(&'a NetworkedRaftRuntime);

#[cfg(feature = "od7-read-trace")]
impl Drop for GridTickTimingShutdown<'_> {
    fn drop(&mut self) {
        self.0.finish_tick_timing();
    }
}

fn grid_drive_interval() -> tokio::time::Interval {
    use tokio::time::MissedTickBehavior;

    let mut interval = tokio::time::interval(GRID_DRIVE_INTERVAL);
    let behavior = MissedTickBehavior::Delay;
    #[cfg(feature = "od7-read-trace")]
    let behavior = if env::var("HYDRACACHE_M3_RAFT_TICK_BURST").as_deref() == Ok("1") {
        MissedTickBehavior::Burst
    } else {
        behavior
    };
    interval.set_missed_tick_behavior(behavior);
    interval
}

fn spawn_grid_drive(
    #[cfg(all(feature = "od7-r9", target_os = "linux"))] wait_tick: Option<
        tokio::sync::oneshot::Receiver<()>,
    >,
    #[cfg(all(feature = "od7-r9", target_os = "linux"))] report_grid: Option<(
        crate::od7_s2::Gate,
        tokio::sync::oneshot::Sender<CacheResult<()>>,
    )>,
    handles: GridDriveHandles,
    discovery: Arc<ChitchatDiscovery>,
    mut shutdown: watch::Receiver<bool>,
) -> GridDriveWorker {
    let (completed, drained) = std::sync::mpsc::sync_channel(1);
    let task = tokio::spawn(async move {
        #[cfg(all(feature = "od7-r9", target_os = "linux"))]
        if let Some((gate, report)) = report_grid {
            let result = gate.publish_grid();
            let failed = result.is_err();
            if report.send(result).is_err() || failed {
                return;
            }
        }
        #[cfg(all(feature = "od7-r9", target_os = "linux"))]
        if let Some(wait_tick) = wait_tick {
            tokio::select! {
                result = wait_tick => {
                    if result.is_err() {
                        return;
                    }
                }
                _ = wait_for_shutdown(&mut shutdown) => return,
            }
        }
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        let mut ax42_thread_witness = ax42_grid_thread::pending();
        #[cfg(feature = "od7-read-trace")]
        let _timing_shutdown =
            od7_raft_timing::enabled().then(|| GridTickTimingShutdown(&handles.raft));
        let mut interval = grid_drive_interval();
        let mut outbox = GridRaftOutbox::new(&handles);
        loop {
            tokio::select! {
                biased;
                _ = wait_for_shutdown(&mut shutdown) => break,
                _ = handles.drain_handoff.immediate_ready.notified() => {
                    if let Err(error) = outbox.submit_immediate_drain(&handles) {
                        handles.diagnostics.record_drive_error(error.to_string());
                    }
                }
                _deadline = interval.tick() => {
                    let candidates = discovery.candidates();
                    #[cfg(feature = "od7-read-trace")]
                    let result = if od7_raft_timing::enabled() {
                        let started = Instant::now();
                        GRID_DRIVE_TIMING.scope(
                            GridDriveTiming {
                                deadline: _deadline.into_std(),
                            },
                            async {
                                let result = drive_grid_once(&handles, &candidates, &mut outbox);
                                od7_raft_timing::record_drive(
                                    handles.local_raft_node_id, started, Duration::ZERO, result.is_ok(),
                                );
                                result
                            },
                        ).await
                    } else {
                        drive_grid_once(&handles, &candidates, &mut outbox)
                    };
                    #[cfg(not(feature = "od7-read-trace"))]
                    let result = drive_grid_once(&handles, &candidates, &mut outbox);
                    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
                    if let Some(witness) = &mut ax42_thread_witness {
                        witness.observe(result.is_ok());
                    }
                    if let Err(_error) = result {
                        handles.diagnostics.record_drive_error(_error.to_string());
                        continue;
                    }
                }
            }
        }
        outbox.shutdown().await;
        let _ = completed.send(());
    });
    GridDriveWorker { task, drained }
}

fn spawn_admission_drive(bridge: ClusterAdmissionBridge, mut shutdown: watch::Receiver<bool>) {
    tokio::spawn(async move {
        let mut interval = tokio::time::interval(GRID_DRIVE_INTERVAL);
        loop {
            tokio::select! {
                changed = shutdown.changed() => {
                    if changed.is_err() || *shutdown.borrow() {
                        break;
                    }
                }
                _ = interval.tick() => {
                    let _ = bridge.run_once().await;
                }
            }
        }
    });
}

fn drive_grid_once(
    handles: &GridDriveHandles,
    candidates: &[ClusterCandidate],
    outbox: &mut GridRaftOutbox,
) -> CacheResult<()> {
    handles.diagnostics.record_tick();
    #[cfg(feature = "od7-read-trace")]
    let messages = match GRID_DRIVE_TIMING.try_with(|timing| timing.deadline) {
        Ok(deadline) => handles
            .raft
            .tick_with_timing(deadline, GRID_DRIVE_INTERVAL)?,
        Err(_) => handles.raft.tick()?,
    };
    #[cfg(not(feature = "od7-read-trace"))]
    let messages = handles.raft.tick()?;
    let voters = handles.raft.voter_ids()?;
    refresh_raft_peers(
        &handles.raft_peers,
        &handles.local_node_id,
        handles.local_endpoint.clone(),
        &handles.raft.members(),
        handles.local_generation,
        candidates,
    );
    refresh_suppressed_raft_promotions(
        &handles.last_voters,
        &handles.suppressed_raft_promotions,
        &voters,
        &handles.raft.members(),
    );
    refresh_pending_voter_removals(
        &handles.last_materialized_member_voters,
        &handles.pending_voter_removals,
        &voters,
        &handles.raft.members(),
    );
    outbox.reconcile_peers(&voters, &handles.raft_peers);
    outbox.submit(messages);
    outbox.retry_local_removal(handles)?;
    let membership_outbound = sync_raft_voters(
        &handles.raft,
        &handles.raft_peers,
        &handles.suppressed_raft_promotions,
        &handles.pending_voter_removals,
    )?;
    if !membership_outbound.is_empty() {
        outbox.reconcile_peers(&handles.raft.voter_ids()?, &handles.raft_peers);
        outbox.submit(membership_outbound);
    }
    let outbound = handles.raft.take_outbound_messages();
    #[cfg(test)]
    let outbound = raft_outbox_tests::with_fixture_outbound(outbound);
    outbox.submit(outbound);
    outbox.submit(handles.raft.drain_ready()?);
    Ok(())
}

#[cfg(test)]
async fn drive_once_and_deliver(handles: &GridDriveHandles) -> CacheResult<()> {
    let mut outbox = GridRaftOutbox::new(handles);
    let result = drive_grid_once(handles, &[], &mut outbox);
    outbox.wait_idle().await;
    result
}

fn refresh_raft_peers(
    raft_peers: &SharedRaftPeers,
    local_node_id: &ClusterNodeId,
    local_endpoint: String,
    members: &[ClusterMember],
    local_generation: ClusterGeneration,
    candidates: &[ClusterCandidate],
) {
    let mut peers = raft_peers.write().expect("raft peer map poisoned");
    peers.insert(
        raft_node_id(local_node_id),
        RaftPeer {
            node_id: local_node_id.clone(),
            endpoint: local_endpoint,
        },
    );
    for member in members {
        if !member.is_member() {
            continue;
        }
        let Some(endpoint) = member
            .endpoints
            .control
            .as_deref()
            .and_then(valid_raft_endpoint)
        else {
            continue;
        };
        peers.insert(
            raft_node_id(&member.node_id),
            RaftPeer {
                node_id: member.node_id.clone(),
                endpoint,
            },
        );
    }
    for candidate in candidates {
        if candidate.role != ClusterRole::Member || candidate.generation != local_generation {
            continue;
        }
        let Some(endpoint) = candidate
            .endpoints
            .control
            .as_deref()
            .and_then(valid_raft_endpoint)
        else {
            continue;
        };
        peers
            .entry(raft_node_id(&candidate.node_id))
            .or_insert_with(|| RaftPeer {
                node_id: candidate.node_id.clone(),
                endpoint,
            });
    }
}

fn refresh_suppressed_raft_promotions(
    last_voters: &SharedRaftVoterSet,
    suppressed_raft_promotions: &SharedRaftVoterSet,
    current_voters: &[u64],
    members: &[ClusterMember],
) {
    let current_voters = current_voters.iter().copied().collect::<BTreeSet<_>>();
    let materialized_member_voters = members
        .iter()
        .filter(|member| member.is_member())
        .map(|member| raft_node_id(&member.node_id))
        .collect::<BTreeSet<_>>();

    let mut last_voters = last_voters.write().expect("last raft voters poisoned");
    let mut suppressed = suppressed_raft_promotions
        .write()
        .expect("suppressed raft promotions poisoned");
    suppressed.retain(|raft_id| materialized_member_voters.contains(raft_id));
    for removed in last_voters.difference(&current_voters) {
        if materialized_member_voters.contains(removed) {
            suppressed.insert(*removed);
        }
    }
    *last_voters = current_voters;
}

fn sync_raft_voters(
    raft: &Arc<NetworkedRaftRuntime>,
    raft_peers: &SharedRaftPeers,
    suppressed_raft_promotions: &SharedRaftVoterSet,
    pending_voter_removals: &SharedRaftVoterSet,
) -> CacheResult<Vec<RaftWireMessage>> {
    let snapshot = raft.snapshot();
    if raft.leader_id() != Some(snapshot.raft_node_id) || raft.voter_change_pending() {
        return Ok(Vec::new());
    }
    let current_voters = raft.voter_ids()?;
    let pending_removal = pending_voter_removals
        .read()
        .expect("pending voter removals poisoned")
        .iter()
        .copied()
        .find(|raft_id| *raft_id != snapshot.raft_node_id && current_voters.contains(raft_id));
    if let Some(raft_id) = pending_removal {
        return raft.propose_remove_voter(raft_id);
    }
    let suppressed = suppressed_raft_promotions
        .read()
        .expect("suppressed raft promotions poisoned")
        .clone();
    for member in raft.members() {
        if !member.is_member() {
            continue;
        }
        let raft_id = raft_node_id(&member.node_id);
        if current_voters.contains(&raft_id) {
            continue;
        }
        if suppressed.contains(&raft_id) {
            continue;
        }
        if !raft_peers
            .read()
            .expect("raft peer map poisoned")
            .contains_key(&raft_id)
        {
            continue;
        }
        return raft.propose_add_voter(raft_id);
    }
    Ok(Vec::new())
}

fn refresh_pending_voter_removals(
    last_materialized_member_voters: &SharedRaftVoterSet,
    pending_voter_removals: &SharedRaftVoterSet,
    current_voters: &[u64],
    members: &[ClusterMember],
) {
    let current_voters = current_voters.iter().copied().collect::<BTreeSet<_>>();
    let materialized = members
        .iter()
        .filter(|member| member.is_member())
        .map(|member| raft_node_id(&member.node_id))
        .collect::<BTreeSet<_>>();
    let mut last = last_materialized_member_voters
        .write()
        .expect("last materialized member voters poisoned");
    let mut pending = pending_voter_removals
        .write()
        .expect("pending voter removals poisoned");

    pending.retain(|raft_id| current_voters.contains(raft_id) && !materialized.contains(raft_id));
    for removed in last.difference(&materialized) {
        if current_voters.contains(removed) {
            pending.insert(*removed);
        }
    }
    for admitted in &materialized {
        pending.remove(admitted);
    }
    *last = materialized;
}

pub(crate) async fn send_raft_messages_with_diagnostics(
    message_sink: &Arc<dyn RaftMessageSink>,
    messages: Vec<RaftWireMessage>,
    diagnostics: Option<&GridDriveDiagnostics>,
) -> CacheResult<()> {
    let mut messages_by_peer = BTreeMap::<u64, Vec<RaftWireMessage>>::new();
    for message in messages {
        messages_by_peer
            .entry(message.to)
            .or_default()
            .push(message);
    }

    let mut sends = tokio::task::JoinSet::new();
    for (_peer, peer_messages) in messages_by_peer {
        let message_sink = Arc::clone(message_sink);
        let snapshot_sender_metrics = diagnostics
            .filter(|_| raft_batch_contains_valid_snapshot(&peer_messages))
            .map(GridDriveDiagnostics::snapshot_sender_task_metrics);
        sends.spawn(async move {
            let _snapshot_sender_task = snapshot_sender_metrics.map(SnapshotSenderTaskGuard::start);
            let mut errors = Vec::new();
            for message in peer_messages {
                if let Err(error) = message_sink.send(message).await {
                    errors.push(error.to_string());
                }
            }
            errors
        });
    }

    let mut last_error = None;
    while let Some(result) = sends.join_next().await {
        match result {
            Ok(errors) => {
                for error in errors {
                    if let Some(diagnostics) = diagnostics {
                        diagnostics.record_send_failure(error.clone());
                    }
                    last_error = Some(error);
                }
            }
            Err(error) => {
                let error = format!("raft send task failed: {error}");
                if let Some(diagnostics) = diagnostics {
                    diagnostics.record_send_failure(error.clone());
                }
                last_error = Some(error);
            }
        }
    }
    if let Some(error) = last_error {
        return Err(CacheError::Backend(format!(
            "one or more raft messages failed: {error}"
        )));
    }
    Ok(())
}

struct ReadTransportWorker {
    task: tokio::task::JoinHandle<()>,
    drained: std::sync::mpsc::Receiver<()>,
}

struct GridDriveWorker {
    task: tokio::task::JoinHandle<()>,
    drained: std::sync::mpsc::Receiver<()>,
}

impl GridDriveWorker {
    fn finish(&self, deadline: Instant, diagnostics: &GridDriveDiagnostics) {
        if self
            .drained
            .recv_timeout(deadline.saturating_duration_since(Instant::now()))
            .is_err()
            && !self.task.is_finished()
        {
            diagnostics.record_send_failure("Raft outbox shutdown drain timed out".into());
            self.task.abort();
        }
    }
}

impl Drop for GridDriveWorker {
    fn drop(&mut self) {
        self.task.abort();
    }
}

impl ReadTransportWorker {
    fn finish(&self, timeout: Duration, diagnostics: &GridDriveDiagnostics) {
        use std::sync::mpsc::RecvTimeoutError;
        // The grid runtime may be shutting down. Bound the wait with a
        // wall-clock timer that does not depend on its scheduler making progress.
        let failure = match self.drained.recv_timeout(timeout) {
            Ok(()) => return,
            Err(RecvTimeoutError::Timeout) => "Raft ReadIndex shutdown drain timed out",
            Err(RecvTimeoutError::Disconnected) => "Raft ReadIndex worker stopped before draining",
        };
        diagnostics.record_send_failure(failure.into());
        self.task.abort();
    }
}

fn spawn_read_transport_worker(
    message_sink: Arc<dyn RaftMessageSink>,
    diagnostics: Arc<GridDriveDiagnostics>,
    mut shutdown: watch::Receiver<bool>,
) -> (ReadTransportSender, ReadTransportWorker) {
    let (sender, mut queued) = mpsc::channel(RAFT_READ_TRANSPORT_QUEUE_BATCHES);
    let (completed, drained) = std::sync::mpsc::sync_channel(1);
    let task = tokio::spawn(async move {
        let mut sends = tokio::task::JoinSet::new();
        let mut stopping = false;
        loop {
            tokio::select! {
                biased;
                _ = wait_for_shutdown(&mut shutdown), if !stopping => {
                    queued.close();
                    stopping = true;
                }
                result = sends.join_next(), if !sends.is_empty() => {
                    if let Some(Err(error)) = result {
                        diagnostics.record_send_failure(format!("Raft ReadIndex delivery task failed: {error}"));
                    }
                }
                batch = queued.recv(), if sends.len() < RAFT_READ_TRANSPORT_CONCURRENT_BATCHES => {
                    let Some(batch) = batch else { break };
                    let sink = message_sink.clone();
                    let diagnostics = diagnostics.clone();
                    // Each peer stays in wire order within this Ready batch.
                    // Other peer sends can progress independently.
                    sends.spawn(async move {
                        let _ = send_raft_messages_with_diagnostics(&sink, batch, Some(&diagnostics)).await;
                    });
                }
            }
        }
        while let Some(result) = sends.join_next().await {
            if let Err(error) = result {
                diagnostics
                    .record_send_failure(format!("Raft ReadIndex delivery task failed: {error}"));
            }
        }
        let _ = completed.send(());
    });
    (sender, ReadTransportWorker { task, drained })
}

fn raft_batch_contains_valid_snapshot(messages: &[RaftWireMessage]) -> bool {
    messages
        .iter()
        .any(|message| message.is_snapshot().unwrap_or(false))
}

#[derive(Debug, Default)]
struct NoopRaftMessageSink;

#[async_trait::async_trait]
impl RaftMessageSink for NoopRaftMessageSink {
    async fn send(&self, _message: RaftWireMessage) -> CacheResult<()> {
        Ok(())
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct GridDriveDiagnosticsSnapshot {
    ticks: u64,
    drive_errors: u64,
    send_failures: u64,
    snapshot_send_attempts: u64,
    snapshot_send_successes: u64,
    snapshot_send_failures: u64,
    snapshot_sends_in_flight: u64,
    snapshot_sender_tasks_current: u64,
    snapshot_sender_tasks_high_water: u64,
    last_error: Option<String>,
}

#[derive(Debug, Clone, Default)]
struct SnapshotSenderTaskMetrics {
    current: Arc<AtomicU64>,
    high_water: Arc<AtomicU64>,
}

#[derive(Debug)]
struct SnapshotSenderTaskGuard {
    metrics: SnapshotSenderTaskMetrics,
}

impl SnapshotSenderTaskGuard {
    fn start(metrics: SnapshotSenderTaskMetrics) -> Self {
        let current = metrics.current.fetch_add(1, Ordering::SeqCst) + 1;
        metrics.high_water.fetch_max(current, Ordering::SeqCst);
        Self { metrics }
    }
}

impl Drop for SnapshotSenderTaskGuard {
    fn drop(&mut self) {
        let previous = self.metrics.current.fetch_sub(1, Ordering::SeqCst);
        debug_assert!(
            previous > 0,
            "snapshot sender task finished without a start"
        );
    }
}

#[derive(Debug, Default)]
pub(crate) struct GridDriveDiagnostics {
    ticks: AtomicU64,
    drive_errors: AtomicU64,
    send_failures: AtomicU64,
    snapshot_send_attempts: AtomicU64,
    snapshot_send_successes: AtomicU64,
    snapshot_send_failures: AtomicU64,
    snapshot_sends_in_flight: AtomicU64,
    snapshot_sender_tasks: SnapshotSenderTaskMetrics,
    last_raft_inbound: Mutex<Option<(Instant, u64)>>,
    pub(crate) orphan_source: OrphanSourceActivity,
    last_error: Mutex<Option<String>>,
    outbox: OutboxMetrics,
}

impl GridDriveDiagnostics {
    fn record_tick(&self) {
        self.ticks.fetch_add(1, Ordering::Relaxed);
    }

    fn record_drive_error(&self, error: String) {
        self.drive_errors.fetch_add(1, Ordering::Relaxed);
        self.set_last_error(error);
    }

    fn record_send_failure(&self, error: String) {
        self.send_failures.fetch_add(1, Ordering::Relaxed);
        self.set_last_error(error);
    }

    fn record_raft_inbound(&self, term: u64) {
        *self
            .last_raft_inbound
            .lock()
            .expect("raft authority observation poisoned") = Some((Instant::now(), term));
    }

    fn record_orphan_source_response(&self, observation: Option<RaftAuthorityObservation>) {
        if let Some(RaftAuthorityObservation::VoterAcknowledgement {
            source_raft_node_id,
            term,
        }) = observation
        {
            self.orphan_source.record_ack(source_raft_node_id, term);
        }
    }

    fn raft_authority_fresh(&self, term: u64) -> bool {
        let observation = *self
            .last_raft_inbound
            .lock()
            .expect("raft authority observation poisoned");
        raft_authority_observation_is_fresh(observation, Instant::now(), term)
    }

    fn record_snapshot_send_started(&self) {
        self.snapshot_send_attempts.fetch_add(1, Ordering::Relaxed);
        self.snapshot_sends_in_flight
            .fetch_add(1, Ordering::Relaxed);
    }

    fn record_snapshot_send_finished(&self, delivered: bool) {
        if delivered {
            self.snapshot_send_successes.fetch_add(1, Ordering::Relaxed);
        } else {
            self.snapshot_send_failures.fetch_add(1, Ordering::Relaxed);
        }
        let previous = self
            .snapshot_sends_in_flight
            .fetch_sub(1, Ordering::Relaxed);
        debug_assert!(previous > 0, "snapshot send completion without a start");
    }

    fn snapshot_sender_task_metrics(&self) -> SnapshotSenderTaskMetrics {
        self.snapshot_sender_tasks.clone()
    }

    fn snapshot(&self) -> GridDriveDiagnosticsSnapshot {
        GridDriveDiagnosticsSnapshot {
            ticks: self.ticks.load(Ordering::Relaxed),
            drive_errors: self.drive_errors.load(Ordering::Relaxed),
            send_failures: self.send_failures.load(Ordering::Relaxed),
            snapshot_send_attempts: self.snapshot_send_attempts.load(Ordering::Relaxed),
            snapshot_send_successes: self.snapshot_send_successes.load(Ordering::Relaxed),
            snapshot_send_failures: self.snapshot_send_failures.load(Ordering::Relaxed),
            snapshot_sends_in_flight: self.snapshot_sends_in_flight.load(Ordering::Relaxed),
            snapshot_sender_tasks_current: self
                .snapshot_sender_tasks
                .current
                .load(Ordering::SeqCst),
            snapshot_sender_tasks_high_water: self
                .snapshot_sender_tasks
                .high_water
                .load(Ordering::SeqCst),
            last_error: self
                .last_error
                .lock()
                .expect("grid drive diagnostics poisoned")
                .clone(),
        }
    }

    fn set_last_error(&self, error: String) {
        *self
            .last_error
            .lock()
            .expect("grid drive diagnostics poisoned") = Some(error);
    }
}

fn raft_authority_observation_is_fresh(
    observation: Option<(Instant, u64)>,
    now: Instant,
    current_term: u64,
) -> bool {
    observation.is_some_and(|(observed_at, observed_term)| {
        observed_term >= current_term
            && now.saturating_duration_since(observed_at) <= GRID_RAFT_AUTHORITY_FRESHNESS
    })
}

fn raft_metadata_committed_state_is_fully_applied(progress: &RaftMetadataRuntimeSnapshot) -> bool {
    // An uncommitted local tail is not part of the authoritative metadata
    // state and can legitimately survive a leader change until a later entry
    // overwrites it. Fence only while committed metadata is still unapplied.
    progress.applied_index == progress.commit_index
}

fn confirmed_raft_authority_term(
    observation: Option<RaftAuthorityObservation>,
    current_leader: Option<u64>,
    local_role: RaftRuntimeRole,
    current_voters: &[u64],
) -> Option<u64> {
    match observation? {
        RaftAuthorityObservation::LeaderCommit {
            source_raft_node_id,
            term,
            ..
        } if current_leader == Some(source_raft_node_id) => Some(term),
        RaftAuthorityObservation::VoterAcknowledgement {
            source_raft_node_id,
            term,
        } if local_role == RaftRuntimeRole::Leader
            && current_voters.contains(&source_raft_node_id) =>
        {
            Some(term)
        }
        _ => None,
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct RaftPeer {
    node_id: ClusterNodeId,
    endpoint: String,
}

fn committed_management_targets(
    local_node_id: &ClusterNodeId,
    committed_members: Vec<ClusterMember>,
    peers: &BTreeMap<u64, RaftPeer>,
) -> Vec<ManagementPeerTarget> {
    let mut targets = committed_members
        .into_iter()
        .filter(|member| member.node_id != *local_node_id)
        .map(|member| {
            let endpoint = peers
                .get(&raft_node_id(&member.node_id))
                .filter(|peer| peer.node_id == member.node_id)
                .map(|peer| peer.endpoint.clone())
                .unwrap_or_default();
            ManagementPeerTarget {
                node_id: member.node_id.to_string(),
                generation: member.generation.value(),
                endpoint,
                management_schema_version: Some(
                    hydracache_observability::MANAGEMENT_API_SCHEMA_VERSION,
                ),
            }
        })
        .collect::<Vec<_>>();
    targets.sort();
    targets
}

#[derive(Debug, Clone)]
struct RaftTopology {
    voters: Vec<u64>,
    peers: Arc<BTreeMap<u64, RaftPeer>>,
    multi_voter: bool,
    bootstrap_raft_node_id: u64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ResolvedClusterStartMode {
    Bootstrap,
    Join,
}

fn resolved_start_mode(config: &ServerConfig) -> ResolvedClusterStartMode {
    match config.cluster_start {
        ClusterStartMode::Bootstrap => ResolvedClusterStartMode::Bootstrap,
        ClusterStartMode::Join => ResolvedClusterStartMode::Join,
    }
}

fn raft_topology(
    config: &ServerConfig,
    local_node_id: ClusterNodeId,
    local_raft_node_id: u64,
) -> CacheResult<RaftTopology> {
    let mut peers = BTreeMap::new();
    if let Some(local_endpoint) = valid_raft_endpoint(&config.cluster_advertise_endpoint()) {
        insert_raft_peer(
            &mut peers,
            local_raft_node_id,
            local_node_id,
            local_endpoint.clone(),
        )?;
        for seed in &config.seeds {
            let Some(endpoint) = valid_raft_endpoint(seed) else {
                continue;
            };
            if endpoint == local_endpoint {
                continue;
            }
            let Some(node_id) = node_id_for_seed_endpoint(seed) else {
                continue;
            };
            let raft_id = raft_node_id(&node_id);
            if raft_id == local_raft_node_id {
                continue;
            }
            insert_raft_peer(&mut peers, raft_id, node_id, endpoint)?;
        }
    }

    let multi_voter = peers.len() > 1;
    let mut voters = if multi_voter {
        peers.keys().copied().collect::<Vec<_>>()
    } else {
        vec![local_raft_node_id]
    };
    voters.sort_unstable();
    voters.dedup();
    let bootstrap_raft_node_id = voters.iter().copied().min().unwrap_or(local_raft_node_id);
    Ok(RaftTopology {
        voters,
        peers: Arc::new(peers),
        multi_voter,
        bootstrap_raft_node_id,
    })
}

fn insert_raft_peer(
    peers: &mut BTreeMap<u64, RaftPeer>,
    raft_id: u64,
    node_id: ClusterNodeId,
    endpoint: String,
) -> CacheResult<()> {
    if let Some(existing) = peers.get(&raft_id) {
        if existing.node_id != node_id {
            return Err(CacheError::Backend(format!(
                "raft node id collision for {raft_id}: {} and {}",
                existing.node_id, node_id
            )));
        }
        return Ok(());
    }
    peers.insert(raft_id, RaftPeer { node_id, endpoint });
    Ok(())
}

fn valid_raft_endpoint(endpoint: &str) -> Option<String> {
    let endpoint = endpoint.trim();
    if endpoint.is_empty() {
        return None;
    }
    if endpoint
        .parse::<SocketAddr>()
        .is_ok_and(|address| address.port() == 0 || address.ip().is_unspecified())
    {
        return None;
    }
    Some(endpoint.to_owned())
}

fn node_id_for_seed_endpoint(endpoint: &str) -> Option<ClusterNodeId> {
    let endpoint = endpoint.trim();
    if let Ok(address) = endpoint.parse::<SocketAddr>() {
        return Some(member_node_id_for_addr(address));
    }
    let host = endpoint
        .rsplit_once(':')
        .map(|(host, _port)| host)
        .unwrap_or(endpoint)
        .trim_matches(['[', ']']);
    host.split('.')
        .next()
        .map(str::trim)
        .filter(|node_id| !node_id.is_empty())
        .map(ClusterNodeId::from)
}

impl RaftTopology {
    fn remote_voters(&self, local_raft_node_id: u64) -> Vec<u64> {
        self.voters
            .iter()
            .copied()
            .filter(|voter| *voter != local_raft_node_id)
            .collect()
    }

    fn election_tick_for(&self, raft_node_id: u64) -> usize {
        let rank = self
            .voters
            .iter()
            .position(|voter| *voter == raft_node_id)
            .unwrap_or(0);
        5 + (rank * 2)
    }

    fn joiner_election_tick(&self) -> usize {
        5 + (2 * (self.voters.len() + 1))
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
struct TestRaftOutboundFaultDocument {
    schema_version: u32,
    generation: u64,
    #[serde(default)]
    rules: Vec<TestRaftOutboundFaultRule>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
struct TestRaftOutboundFaultRule {
    from: String,
    to: String,
    action: TestRaftOutboundFaultAction,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum TestRaftOutboundFaultAction {
    Drop,
    ValueDrop,
    ValueApplyAckDrop { version: u64 },
    ValueChunkDrop { index: u32 },
    ValueChunkDelay { index: u32, millis: u64 },
    ValueDeltaDelay { version: u64, millis: u64 },
    Delay { millis: u64 },
    SnapshotDelay { millis: u64 },
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum TestValueSend {
    Chunk(u32),
    Delta(u64),
}

#[derive(Debug, Clone)]
struct TestRaftOutboundFaultController {
    path: PathBuf,
    local_node_id: String,
    last_document: Arc<Mutex<Option<TestRaftOutboundFaultDocument>>>,
    logged_hits: Arc<Mutex<BTreeSet<(u64, String)>>>,
}

impl TestRaftOutboundFaultController {
    fn new(path: PathBuf, local_node_id: &ClusterNodeId) -> CacheResult<Self> {
        let controller = Self {
            path,
            local_node_id: local_node_id.to_string(),
            last_document: Arc::new(Mutex::new(None)),
            logged_hits: Arc::new(Mutex::new(BTreeSet::new())),
        };
        controller.load_document()?;
        Ok(controller)
    }

    fn load_document(&self) -> CacheResult<TestRaftOutboundFaultDocument> {
        let bytes = fs::read(&self.path).map_err(|error| {
            CacheError::Backend(format!(
                "configured {TEST_RAFT_OUTBOUND_FAULT_FILE_ENV} {} could not be read: {error}",
                self.path.display()
            ))
        })?;
        let document =
            serde_json::from_slice::<TestRaftOutboundFaultDocument>(&bytes).map_err(|error| {
                CacheError::Backend(format!(
                    "configured {TEST_RAFT_OUTBOUND_FAULT_FILE_ENV} {} is invalid JSON: {error}",
                    self.path.display()
                ))
            })?;
        validate_test_raft_outbound_fault_document(&document, &self.local_node_id)?;
        let mut previous = self
            .last_document
            .lock()
            .expect("test raft outbound fault document poisoned");
        if let Some(previous) = previous.as_ref() {
            if document.generation < previous.generation {
                return Err(CacheError::Backend(format!(
                    "configured {TEST_RAFT_OUTBOUND_FAULT_FILE_ENV} generation regressed from {} to {}",
                    previous.generation, document.generation
                )));
            }
            if document.generation == previous.generation && document != *previous {
                return Err(CacheError::Backend(format!(
                    "configured {TEST_RAFT_OUTBOUND_FAULT_FILE_ENV} changed rules without advancing generation {}",
                    document.generation
                )));
            }
        }
        *previous = Some(document.clone());
        Ok(document)
    }

    async fn apply(&self, to: &ClusterNodeId, is_snapshot: bool) -> CacheResult<()> {
        self.apply_for_route(to, is_snapshot, false, None).await
    }

    async fn apply_for_route(
        &self,
        to: &ClusterNodeId,
        is_snapshot: bool,
        is_value: bool,
        value_send: Option<TestValueSend>,
    ) -> CacheResult<()> {
        let document = self.load_document()?;
        let Some(rule) = document.rules.iter().find(|rule| rule.to == to.as_str()) else {
            return Ok(());
        };
        if matches!(
            rule.action,
            TestRaftOutboundFaultAction::ValueApplyAckDrop { .. }
        ) {
            return Ok(());
        }
        if rule.action == TestRaftOutboundFaultAction::ValueDrop && !is_value {
            return Ok(());
        }
        if let TestRaftOutboundFaultAction::ValueChunkDrop { index }
        | TestRaftOutboundFaultAction::ValueChunkDelay { index, .. } = rule.action
        {
            if value_send != Some(TestValueSend::Chunk(index)) {
                return Ok(());
            }
        }
        if let TestRaftOutboundFaultAction::ValueDeltaDelay { version, .. } = rule.action {
            if value_send != Some(TestValueSend::Delta(version)) {
                return Ok(());
            }
        }
        if matches!(
            rule.action,
            TestRaftOutboundFaultAction::SnapshotDelay { .. }
        ) && !is_snapshot
        {
            return Ok(());
        }
        self.record_hit(document.generation, rule);
        match rule.action {
            TestRaftOutboundFaultAction::ValueApplyAckDrop { .. } => Ok(()),
            TestRaftOutboundFaultAction::Drop
            | TestRaftOutboundFaultAction::ValueDrop
            | TestRaftOutboundFaultAction::ValueChunkDrop { .. } => {
                Err(CacheError::Backend(format!(
                    "test raft outbound fault generation {} dropped message {} -> {}",
                    document.generation, rule.from, rule.to
                )))
            }
            TestRaftOutboundFaultAction::Delay { millis }
            | TestRaftOutboundFaultAction::SnapshotDelay { millis }
            | TestRaftOutboundFaultAction::ValueChunkDelay { millis, .. }
            | TestRaftOutboundFaultAction::ValueDeltaDelay { millis, .. } => {
                let expected_generation = document.generation;
                let expected_rule = rule.clone();
                tokio::time::sleep(Duration::from_millis(millis)).await;
                let refreshed = self.load_document()?;
                if refreshed.generation != expected_generation
                    || !refreshed.rules.contains(&expected_rule)
                {
                    return Err(CacheError::Backend(format!(
                        "test raft outbound delay generation {expected_generation} was cleared or replaced before delivery; stale message {} -> {} was cancelled",
                        expected_rule.from, expected_rule.to
                    )));
                }
                Ok(())
            }
        }
    }

    fn after_value_apply_ack(&self, to: &ClusterNodeId, version: u64) -> CacheResult<()> {
        let document = self.load_document()?;
        if let Some(rule) = document.rules.iter().find(|rule| {
            rule.to == to.as_str()
                && rule.action == TestRaftOutboundFaultAction::ValueApplyAckDrop { version }
        }) {
            self.record_hit(document.generation, rule);
            return Err(CacheError::Backend(
                "test fault discarded a backup apply acknowledgement".into(),
            ));
        }
        Ok(())
    }

    fn record_hit(&self, generation: u64, rule: &TestRaftOutboundFaultRule) {
        let hit = (generation, rule.to.clone());
        if self
            .logged_hits
            .lock()
            .expect("test raft outbound fault hit set poisoned")
            .insert(hit)
        {
            eprintln!(
                "HYDRACACHE_TEST_RAFT_OUTBOUND_FAULT_HIT generation={} from={} to={} action={:?}",
                generation, rule.from, rule.to, rule.action
            );
        }
    }
}

fn validate_test_raft_outbound_fault_document(
    document: &TestRaftOutboundFaultDocument,
    local_node_id: &str,
) -> CacheResult<()> {
    if document.schema_version != TEST_RAFT_OUTBOUND_FAULT_SCHEMA_VERSION {
        return Err(CacheError::Backend(format!(
            "configured {TEST_RAFT_OUTBOUND_FAULT_FILE_ENV} schema_version must be {TEST_RAFT_OUTBOUND_FAULT_SCHEMA_VERSION}, got {}",
            document.schema_version
        )));
    }
    let mut destinations = BTreeSet::new();
    for rule in &document.rules {
        if rule.from != local_node_id || rule.to.trim().is_empty() || rule.to == local_node_id {
            return Err(CacheError::Backend(format!(
                "configured {TEST_RAFT_OUTBOUND_FAULT_FILE_ENV} rule must match exact local from={local_node_id:?} and a distinct non-empty peer, got from={:?} to={:?}",
                rule.from, rule.to
            )));
        }
        if !destinations.insert(rule.to.as_str()) {
            return Err(CacheError::Backend(format!(
                "configured {TEST_RAFT_OUTBOUND_FAULT_FILE_ENV} has duplicate rule for {} -> {}",
                rule.from, rule.to
            )));
        }
        if let TestRaftOutboundFaultAction::Delay { millis }
        | TestRaftOutboundFaultAction::SnapshotDelay { millis }
        | TestRaftOutboundFaultAction::ValueChunkDelay { millis, .. }
        | TestRaftOutboundFaultAction::ValueDeltaDelay { millis, .. } = rule.action
        {
            if !(1..=MAX_TEST_RAFT_OUTBOUND_DELAY_MS).contains(&millis) {
                return Err(CacheError::Backend(format!(
                    "configured {TEST_RAFT_OUTBOUND_FAULT_FILE_ENV} delay must be in 1..={MAX_TEST_RAFT_OUTBOUND_DELAY_MS}ms, got {millis}"
                )));
            }
        }
    }
    Ok(())
}

#[derive(Debug, Clone)]
struct HttpRaftMessageSink {
    local_node_id: ClusterNodeId,
    local_raft_node_id: u64,
    peers: SharedRaftPeers,
    auth: ClusterRouteAuth,
    scheme: &'static str,
    client: reqwest::Client,
    owner_client: reqwest::Client,
    snapshot_feedback: Option<SnapshotDeliveryFeedback>,
    drain_transport: Option<DrainHandoffTransport>,
    test_outbound_faults: Option<TestRaftOutboundFaultController>,
}

#[derive(Debug, Clone)]
struct SnapshotDeliveryFeedback {
    raft: Arc<NetworkedRaftRuntime>,
    diagnostics: Arc<GridDriveDiagnostics>,
    in_flight_peers: Arc<Mutex<BTreeSet<u64>>>,
}

impl SnapshotDeliveryFeedback {
    fn new(raft: Arc<NetworkedRaftRuntime>, diagnostics: Arc<GridDriveDiagnostics>) -> Self {
        Self {
            raft,
            diagnostics,
            in_flight_peers: Arc::new(Mutex::new(BTreeSet::new())),
        }
    }

    fn try_reserve(&self, peer_id: u64) -> CacheResult<SnapshotSendReservation> {
        let inserted = self
            .in_flight_peers
            .lock()
            .expect("snapshot delivery reservations poisoned")
            .insert(peer_id);
        if !inserted {
            return Err(CacheError::Backend(format!(
                "snapshot delivery to raft peer {peer_id} is already in flight; duplicate send was coalesced without a second HTTP request"
            )));
        }
        self.diagnostics.record_snapshot_send_started();
        Ok(SnapshotSendReservation {
            peer_id,
            feedback: self.clone(),
            completed: false,
        })
    }
}

#[derive(Debug)]
struct SnapshotSendReservation {
    peer_id: u64,
    feedback: SnapshotDeliveryFeedback,
    completed: bool,
}

impl SnapshotSendReservation {
    fn finish(mut self, delivered: bool) {
        self.release(delivered);
    }

    fn release(&mut self, delivered: bool) {
        self.release_with_report(delivered, |feedback, peer_id, outcome| {
            feedback
                .raft
                .report_snapshot_delivery_deferred(peer_id, outcome);
        });
    }

    fn release_with_report<F>(&mut self, delivered: bool, report: F)
    where
        F: FnOnce(&SnapshotDeliveryFeedback, u64, bool),
    {
        if self.completed {
            return;
        }
        self.completed = true;
        self.feedback
            .diagnostics
            .record_snapshot_send_finished(delivered);
        let removed = self
            .feedback
            .in_flight_peers
            .lock()
            .expect("snapshot delivery reservations poisoned")
            .remove(&self.peer_id);
        debug_assert!(removed, "snapshot reservation released more than once");
        report(&self.feedback, self.peer_id, delivered);
    }
}

impl Drop for SnapshotSendReservation {
    fn drop(&mut self) {
        // Dropping the outbound future (for example on task cancellation) is
        // a failed delivery. Release both the per-peer reservation and Raft's
        // snapshot progress so the bounded drive loop can retry.
        self.release(false);
    }
}

fn snapshot_send_authority_is_valid(
    state: &RaftMetadataRuntimeSnapshot,
    expected_term: u64,
) -> bool {
    state.term == expected_term && state.role == RaftRuntimeRole::Leader
}

async fn wait_for_snapshot_authority_loss(
    feedback: SnapshotDeliveryFeedback,
    expected_term: u64,
) -> String {
    loop {
        let state = feedback.raft.snapshot();
        if !snapshot_send_authority_is_valid(&state, expected_term) {
            return format!(
                "snapshot sender lost authority: expected_term={expected_term} current_term={} role={:?}",
                state.term, state.role
            );
        }
        tokio::time::sleep(SNAPSHOT_AUTHORITY_POLL_INTERVAL).await;
    }
}

#[cfg(test)]
tokio::task_local! {
    pub(crate) static BEFORE_VALUE_HTTP_SEND: std::time::Duration;
    pub(crate) static TEST_VALUE_HTTP_POSTS: std::sync::mpsc::Sender<reqwest::Request>;
}

#[cfg(test)]
pub(crate) use tests::test_owner_sink;

impl HttpRaftMessageSink {
    fn new(
        local_node_id: ClusterNodeId,
        local_raft_node_id: u64,
        peers: SharedRaftPeers,
        auth: ClusterRouteAuth,
        config: &ServerConfig,
    ) -> CacheResult<Self> {
        let (scheme, certificate) = raft_http_tls(config)?;
        let client = build_raft_http_client(raft_http_client_builder(), certificate.clone())?;
        // Cleartext remains available for the explicitly non-TLS server profiles.
        // Distributed HC/2 requires TLS and authorized cluster routes.
        let owner_client = build_raft_http_client(
            raft_http_client_builder()
                .https_only(config.tls.enabled)
                .http1_only()
                .no_proxy()
                .redirect(reqwest::redirect::Policy::none())
                .retry(reqwest::retry::never()),
            certificate,
        )?;
        let test_outbound_faults =
            test_raft_outbound_fault_controller_from_env(config, &local_node_id)?;
        Ok(Self {
            local_node_id,
            local_raft_node_id,
            peers,
            auth,
            scheme,
            client,
            owner_client,
            snapshot_feedback: None,
            drain_transport: None,
            test_outbound_faults,
        })
    }

    fn with_drain_handoff(
        mut self,
        raft: Arc<NetworkedRaftRuntime>,
        handoff: Arc<DrainHandoff>,
    ) -> Self {
        self.drain_transport = Some(DrainHandoffTransport { raft, handoff });
        self
    }

    fn with_snapshot_feedback(
        mut self,
        raft: Arc<NetworkedRaftRuntime>,
        diagnostics: Arc<GridDriveDiagnostics>,
    ) -> Self {
        self.snapshot_feedback = Some(SnapshotDeliveryFeedback::new(raft, diagnostics));
        self
    }

    fn node_id_for(&self, raft_node_id: u64) -> String {
        if raft_node_id == self.local_raft_node_id {
            self.local_node_id.to_string()
        } else {
            self.peers
                .read()
                .expect("raft peer map poisoned")
                .get(&raft_node_id)
                .map(|peer| peer.node_id.to_string())
                .unwrap_or_else(|| raft_node_id.to_string())
        }
    }

    fn authenticated_headers(&self) -> CacheResult<reqwest::header::HeaderMap> {
        let mut headers = reqwest::header::HeaderMap::new();
        self.auth
            .apply_outbound_headers(&mut headers)
            .map_err(|error| {
                CacheError::Backend(format!("failed to apply cluster auth headers: {error}"))
            })?;
        Ok(headers)
    }

    async fn send_http(
        &self,
        message: RaftWireMessage,
        is_snapshot: bool,
        endpoint: Option<&RaftPeer>,
    ) -> CacheResult<()> {
        #[cfg(feature = "od7-read-trace")]
        let observed =
            hydracache_cluster_raft::od7_read_trace::h6::TransportMessage::from_wire(&message);
        let resolved;
        let peer = if let Some(peer) = endpoint {
            peer
        } else {
            resolved = self
                .peers
                .read()
                .expect("raft peer map poisoned")
                .get(&message.to)
                .cloned()
                .ok_or_else(|| {
                    CacheError::Backend(format!(
                        "no HTTP raft peer endpoint for raft node {}",
                        message.to
                    ))
                })?;
            &resolved
        };
        if let Some(faults) = &self.test_outbound_faults {
            #[cfg(feature = "plan026-process-test")]
            if faults.path.with_file_name("plan026-hold-entries").is_file()
                && !faults
                    .path
                    .with_file_name("plan026-release-entries")
                    .is_file()
                && matches!(
                    message.authority_observation()?,
                    Some(RaftAuthorityObservation::LeaderCommit {
                        is_snapshot: false,
                        ..
                    })
                )
                && !message.decode()?.get_entries().is_empty()
            {
                return Err(CacheError::Backend(
                    "PLAN-026 fixture holds Raft append entries".into(),
                ));
            }
            faults.apply(&peer.node_id, is_snapshot).await?;
        }
        // Base64 alone would exceed the wire limit. Reject before allocating
        // a Base64 string and JSON body that could never fit.
        if message.payload.len() > (MAX_CLUSTER_MESSAGE_HTTP_BODY_BYTES / 4) * 3 {
            return Err(CacheError::Backend(format!(
                "raft HTTP protobuf for peer {} is {} bytes, exceeding transport body limit {} bytes after encoding",
                peer.node_id, message.payload.len(), MAX_CLUSTER_MESSAGE_HTTP_BODY_BYTES
            )));
        }
        let request = ClusterOpaqueMessage::new(
            self.node_id_for(message.from),
            peer.node_id.to_string(),
            message.term,
            &message.payload,
        );
        let body = request.encode_json()?;
        if body.len() > MAX_CLUSTER_MESSAGE_HTTP_BODY_BYTES {
            return Err(CacheError::Backend(format!(
                "raft HTTP message for peer {} is {} bytes, exceeding transport body limit {} bytes",
                peer.node_id,
                body.len(),
                MAX_CLUSTER_MESSAGE_HTTP_BODY_BYTES
            )));
        }
        let headers = self.authenticated_headers()?;
        #[cfg(feature = "od7-read-trace")]
        if let Some(message) = &observed {
            message.mark("http_send_submit");
        }
        let attempt = self
            .drain_transport
            .as_ref()
            .and_then(|transport| transport.start(&message));
        let send = self
            .client
            .post(format!(
                "{}://{}{}",
                self.scheme, peer.endpoint, DEFAULT_RAFT_APPEND_PATH
            ))
            .headers(headers)
            .header(reqwest::header::CONTENT_TYPE, "application/json")
            .body(body)
            .send();
        let response = DrainSendAttempt::complete(attempt, send).await;
        #[cfg(feature = "od7-read-trace")]
        if let Some(message) = &observed {
            message.mark_result(
                "http_send_return",
                response
                    .as_ref()
                    .is_ok_and(|response| response.status().is_success()),
            );
        }
        let response = response.map_err(|error| {
            CacheError::Backend(format!(
                "failed to send raft message to {} at {}: {error}",
                peer.node_id, peer.endpoint
            ))
        })?;
        if !response.status().is_success() {
            return Err(CacheError::Backend(format!(
                "raft peer {} rejected message with {}",
                peer.node_id,
                response.status()
            )));
        }
        Ok(())
    }
}

impl HttpRaftMessageSink {
    async fn send_value_message<T: serde::Serialize + Sync, R: serde::de::DeserializeOwned>(
        &self,
        target: &ClusterNodeId,
        epoch: u64,
        request: &T,
        value_send: Option<TestValueSend>,
    ) -> CacheResult<R> {
        let (response, payload_len) = self
            .send_value_request(target, epoch, request, value_send)
            .await?;
        let response = response
            .and_then(reqwest::Response::error_for_status)
            .map_err(|_| CacheError::Backend("W10c replica unavailable".into()))?;
        read_value_ack(response, target, payload_len).await
    }

    async fn send_value_request<T: serde::Serialize + Sync>(
        &self,
        target: &ClusterNodeId,
        epoch: u64,
        request: &T,
        value_send: Option<TestValueSend>,
    ) -> CacheResult<(Result<reqwest::Response, reqwest::Error>, usize)> {
        let (request, payload_len) = self
            .prepare_value_request(&self.client, target, epoch, request, value_send)
            .await?;
        Ok((request.send().await, payload_len))
    }

    async fn prepare_value_request<T: serde::Serialize + Sync>(
        &self,
        client: &reqwest::Client,
        target: &ClusterNodeId,
        epoch: u64,
        request: &T,
        value_send: Option<TestValueSend>,
    ) -> CacheResult<(reqwest::RequestBuilder, usize)> {
        let endpoint = self
            .peers
            .read()
            .expect("raft peer map poisoned")
            .get(&raft_node_id(target))
            .filter(|peer| &peer.node_id == target)
            .map(|peer| peer.endpoint.clone())
            .ok_or_else(|| CacheError::Backend("value replica peer unavailable".into()))?;
        if let Some(faults) = &self.test_outbound_faults {
            faults
                .apply_for_route(target, false, true, value_send)
                .await?;
        }
        let payload = serde_json::to_vec(request)
            .map_err(|_| CacheError::Encode("W10c replica request".into()))?;
        let wire = ClusterOpaqueMessage::new(
            self.local_node_id.to_string(),
            target.to_string(),
            epoch,
            &payload,
        );
        let body = wire.encode_json()?;
        if body.len() > MAX_CLUSTER_MESSAGE_HTTP_BODY_BYTES {
            return Err(CacheError::Encode(
                "W10c replica request exceeds transport bounds".into(),
            ));
        }
        let request = client
            .post(format!(
                "{}://{}{}",
                self.scheme, endpoint, DEFAULT_REPLICATION_PATH
            ))
            .headers(self.authenticated_headers()?)
            .header(reqwest::header::CONTENT_TYPE, "application/json")
            .body(body);
        Ok((request, payload.len()))
    }
}

async fn read_value_ack<R: serde::de::DeserializeOwned>(
    response: reqwest::Response,
    target: &ClusterNodeId,
    payload_len: usize,
) -> CacheResult<R> {
    let ack = response
        .json()
        .await
        .map_err(|_| CacheError::Decode("invalid W10c acknowledgement envelope".into()))?;
    decode_value_ack(ack, target, payload_len)
}

fn decode_value_ack<R: serde::de::DeserializeOwned>(
    ack: ClusterMessageAck,
    target: &ClusterNodeId,
    payload_len: usize,
) -> CacheResult<R> {
    if ack.route != ClusterRoute::Replicate
        || ack.handled_by != target.as_str()
        || ack.payload_len != payload_len
    {
        return Err(CacheError::Decode(
            "wrong W10c acknowledgement envelope".into(),
        ));
    }
    serde_json::from_value(
        ack.application
            .ok_or_else(|| CacheError::Decode("typed replica ACK missing".into()))?,
    )
    .map_err(|_| CacheError::Decode("invalid W10c application acknowledgement".into()))
}

fn candidate_http_failure(error: reqwest::Error) -> CandidateMiss {
    if error.is_timeout() {
        CandidateMissReason::Timeout.into()
    } else if error.is_decode() {
        CandidateMissReason::InvalidReply.into()
    } else {
        CandidateMissReason::Transport.into()
    }
}

fn candidate_http_refusal(body: &[u8]) -> CandidateMiss {
    match serde_json::from_slice::<ClusterRouteErrorBody>(body) {
        Ok(error)
            if error.route == ClusterRoute::Replicate.as_str() && error.code == "handler-error" =>
        {
            CandidateMiss::from_http_refusal(&error.message)
        }
        _ => CandidateMissReason::InvalidReply.into(),
    }
}

#[cfg(test)]
#[test]
fn plan027_w1_http_candidate_refusal_preserves_legacy_and_reports_lag() {
    let encoded = |message: &str, route: &str| {
        serde_json::to_vec(&ClusterRouteErrorBody {
            code: "handler-error".to_owned(),
            message: message.to_owned(),
            route: route.to_owned(),
        })
        .unwrap()
    };
    let route = ClusterRoute::Replicate.as_str();
    let legacy =
        "cache backend error: W10f replica repair: candidate scope, owner or membership changed";
    let lag = format!("{legacy}: epoch_behind 2 7 11 11");
    let expected = CandidateMiss::from_error(CacheError::Backend(
        lag.strip_prefix("cache backend error: ")
            .unwrap()
            .to_owned(),
    ));
    assert_ne!(expected, CandidateMissReason::InvalidReply.into());
    assert_eq!(candidate_http_refusal(&encoded(&lag, route)), expected);
    for detail in [
        format!("{legacy}: draining"),
        "cache backend error: draining member cannot receive a repair".to_owned(),
    ] {
        assert_eq!(
            candidate_http_refusal(&encoded(&detail, route)),
            CandidateMissReason::Draining.into()
        );
    }
    assert_eq!(
        candidate_http_refusal(&encoded(legacy, route)),
        CandidateMissReason::RefusedUnknown.into()
    );
    assert_eq!(
        candidate_http_refusal(&encoded(&lag, "wrong-route")),
        CandidateMissReason::InvalidReply.into()
    );
    assert_eq!(
        candidate_http_refusal(&encoded(
            &format!("{legacy}: unknown_reason 2 7 11 11"),
            route
        )),
        CandidateMissReason::InvalidReply.into()
    );
    assert_eq!(
        candidate_http_refusal(b"malformed"),
        CandidateMissReason::InvalidReply.into()
    );
}

/// How long a refused probe waits for the text of the refusal.
///
/// The status already decides the miss. Members are probed one after another,
/// so a peer that stalls its body must not hold up the rest of the pass.
const REFUSAL_DETAIL_WAIT: Duration = Duration::from_millis(20);

async fn read_candidate_refusal(
    mut response: reqwest::Response,
    deadline: tokio::time::Instant,
) -> CandidateMiss {
    const MAX_ERROR_BYTES: usize = 1024;
    let read = async {
        let mut body = Vec::new();
        loop {
            match response.chunk().await {
                Ok(Some(chunk)) if chunk.len() <= MAX_ERROR_BYTES - body.len() => {
                    body.extend_from_slice(&chunk)
                }
                Ok(Some(_)) => return CandidateMissReason::InvalidReply.into(),
                Ok(None) => return candidate_http_refusal(&body),
                Err(_) => return CandidateMissReason::RefusedUnknown.into(),
            }
        }
    };
    // Ending no later than the probe keeps a received refusal from being
    // reported as a timeout.
    let deadline = deadline.min(tokio::time::Instant::now() + REFUSAL_DETAIL_WAIT);
    tokio::time::timeout_at(deadline, read)
        .await
        .unwrap_or_else(|_| CandidateMissReason::RefusedUnknown.into())
}

#[cfg(test)]
#[tokio::test(start_paused = true)]
async fn plan027_w1_stalled_refusal_body_does_not_hold_up_the_pass() {
    let refusal = serde_json::to_vec(&ClusterRouteErrorBody {
        code: "handler-error".to_owned(),
        message: "cache backend error: draining member cannot receive a repair".to_owned(),
        route: ClusterRoute::Replicate.as_str().to_owned(),
    })
    .unwrap();
    // JSON allows trailing spaces, so padding keeps the refusal readable.
    let padded = |size| {
        let mut body = refusal.clone();
        body.resize(size, b' ');
        body
    };
    let reply = |body: reqwest::Body| {
        reqwest::Response::from(
            axum::http::Response::builder()
                .status(500)
                .body(body)
                .unwrap(),
        )
    };
    let delayed = |delay: Duration| {
        let body = refusal.clone();
        reqwest::Body::wrap_stream(futures_util::stream::once(async move {
            tokio::time::sleep(delay).await;
            Ok::<_, std::io::Error>(body)
        }))
    };
    for (body, expected) in [
        (padded(1024).into(), CandidateMissReason::Draining),
        (padded(1025).into(), CandidateMissReason::InvalidReply),
        (
            delayed(Duration::from_millis(5)),
            CandidateMissReason::Draining,
        ),
        (
            delayed(Duration::from_millis(500)),
            CandidateMissReason::RefusedUnknown,
        ),
        (delayed(Duration::MAX), CandidateMissReason::RefusedUnknown),
    ] {
        let started = tokio::time::Instant::now();
        let deadline = started + Duration::from_millis(600);
        assert_eq!(
            read_candidate_refusal(reply(body), deadline).await,
            expected.into()
        );
        assert!(started.elapsed() <= REFUSAL_DETAIL_WAIT + Duration::from_millis(1));
    }

    // The status arrives just before the probe ends and the body never does.
    let deadline = tokio::time::Instant::now() + Duration::from_millis(600);
    let late = async {
        tokio::time::sleep(Duration::from_millis(590)).await;
        read_candidate_refusal(reply(delayed(Duration::MAX)), deadline).await
    };
    assert_eq!(
        tokio::time::timeout_at(deadline, late).await,
        Ok(CandidateMissReason::RefusedUnknown.into())
    );
}

#[async_trait::async_trait]
impl ReplicaTransport for HttpRaftMessageSink {
    async fn apply(&self, request: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        let ack: ReplicaApplyAck = self
            .send_value_message(&request.target.node, request.epoch(), &request, None)
            .await?;
        if let Some(faults) = &self.test_outbound_faults {
            faults.after_value_apply_ack(&request.target.node, ack.applied_version())?;
        }
        Ok(ack)
    }

    async fn probe(&self, request: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        self.send_value_message(&request.target.node, request.epoch.value(), &request, None)
            .await
    }

    async fn repair(&self, request: RepairRequest) -> CacheResult<RepairReceipt> {
        let value_send = match &request.step {
            RepairStep::Chunk { index, .. } => Some(TestValueSend::Chunk(*index)),
            RepairStep::Delta { mutation } => Some(TestValueSend::Delta(mutation.record.version)),
            _ => None,
        };
        self.send_value_message(
            &request.manifest.plan.target.node,
            request.manifest.plan.old_epoch.value(),
            &request,
            value_send,
        )
        .await
    }

    async fn check_candidate(&self, request: ReplicaReady) -> CacheResult<ReplicaReady> {
        self.send_value_message(
            &request.candidate.node,
            request.epoch.value(),
            &request,
            None,
        )
        .await
    }

    async fn observe_candidate(
        &self,
        request: ReplicaReady,
        deadline: tokio::time::Instant,
    ) -> Result<ReplicaReady, CandidateMiss> {
        let target = &request.candidate.node;
        let (response, payload_len) = self
            .send_value_request(target, request.epoch.value(), &request, None)
            .await
            .map_err(CandidateMiss::from_error)?;
        let response = response.map_err(candidate_http_failure)?;
        if response.status() == reqwest::StatusCode::INTERNAL_SERVER_ERROR {
            return Err(read_candidate_refusal(response, deadline).await);
        }
        let response = response
            .error_for_status()
            .map_err(candidate_http_failure)?;
        let ack = response.json().await.map_err(candidate_http_failure)?;
        decode_value_ack(ack, target, payload_len).map_err(CandidateMiss::from_error)
    }

    async fn call_owner(
        &self,
        request: &OwnerCall,
        deadline: Option<tokio::time::Instant>,
    ) -> Result<OwnerReply, OwnerCallError> {
        let target = &request.target.node;
        let anonymous_put = request.is_anonymous_put();
        let (http_request, payload_len) = self
            .prepare_value_request(
                &self.owner_client,
                target,
                request.epoch.value(),
                request,
                None,
            )
            .await?;
        #[cfg(test)]
        if let Ok(delay) = BEFORE_VALUE_HTTP_SEND.try_with(|delay| *delay) {
            use std::future::Future;
            let advance = tokio::time::advance(delay);
            // Advance during request preparation without yielding to the caller's timeout.
            assert!(std::pin::pin!(advance)
                .poll(&mut std::task::Context::from_waker(std::task::Waker::noop()))
                .is_pending());
        }
        // Request serialization and authenticated header construction have completed.
        if anonymous_put && deadline.is_some_and(|deadline| tokio::time::Instant::now() >= deadline)
        {
            return Err(OwnerCallError::DeadlineBeforeSend);
        }
        #[cfg(test)]
        let response = if let Ok(posts) = TEST_VALUE_HTTP_POSTS.try_with(Clone::clone) {
            // Hand the prepared POST to the test transport, then lose the ACK body.
            posts.send(http_request.build().unwrap()).unwrap();
            let body = reqwest::Body::wrap_stream(futures_util::stream::once(async {
                Err::<Vec<u8>, _>(std::io::Error::from(std::io::ErrorKind::ConnectionReset))
            }));
            Ok(reqwest::Response::from(axum::http::Response::new(body)))
        } else {
            http_request.send().await
        };
        #[cfg(not(test))]
        let response = http_request.send().await;
        let mut response = response
            .ok()
            .filter(|reply| reply.status() == reqwest::StatusCode::OK)
            .ok_or_else(|| CacheError::Backend("W10c replica unavailable".into()))?;
        if anonymous_put {
            let invalid = || CacheError::Decode("invalid W10c PUT acknowledgement".into());
            let mut body = Vec::new();
            while let Some(chunk) = response.chunk().await.map_err(|_| invalid())? {
                if chunk.len() > MAX_CLUSTER_MESSAGE_HTTP_BODY_BYTES - body.len() {
                    return Err(invalid().into());
                }
                body.extend_from_slice(&chunk);
            }
            return crate::imap_hc2_route::put_ack::decode(&body, target, payload_len)
                .map_err(Into::into);
        }
        read_value_ack(response, target, payload_len)
            .await
            .map_err(Into::into)
    }

    async fn call_owner_batch(&self, request: &OwnerBatchCall) -> CacheResult<OwnerBatchReply> {
        self.send_value_message(&request.target.node, request.epoch.value(), request, None)
            .await
    }

    async fn poll_events(&self, request: &EventPoll) -> CacheResult<EventPage> {
        self.send_value_message(&request.target.node, request.epoch.value(), request, None)
            .await
    }
}

#[async_trait::async_trait]
impl RaftMessageSink for HttpRaftMessageSink {
    async fn send(&self, message: RaftWireMessage) -> CacheResult<()> {
        if message.to == self.local_raft_node_id {
            return Ok(());
        }
        if let Some(feedback) = &self.snapshot_feedback {
            if message.is_snapshot()? {
                let reservation = feedback.try_reserve(message.to)?;
                return self
                    .send_reserved_snapshot(message, reservation, None)
                    .await;
            }
        }
        self.send_ordinary(message, None).await
    }
}

impl HttpRaftMessageSink {
    async fn send_reserved_snapshot(
        &self,
        message: RaftWireMessage,
        reservation: SnapshotSendReservation,
        peer: Option<&RaftPeer>,
    ) -> CacheResult<()> {
        let expected_term = message.term;
        let result = tokio::select! {
            biased;
            reason = wait_for_snapshot_authority_loss(reservation.feedback.clone(), expected_term) => {
                Err(CacheError::Backend(reason))
            }
            result = self.send_http(message, true, peer) => result,
        };
        reservation.finish(result.is_ok());
        result
    }

    async fn send_ordinary(
        &self,
        message: RaftWireMessage,
        peer: Option<&RaftPeer>,
    ) -> CacheResult<()> {
        #[cfg(feature = "od7-read-trace")]
        {
            let observation = hydracache_cluster_raft::od7_read_trace::Outbound::begin(&message);
            let result = self.send_http(message, false, peer).await;
            if let Some(observation) = observation {
                observation.finish(result.is_ok());
            }
            result
        }
        #[cfg(not(feature = "od7-read-trace"))]
        self.send_http(message, false, peer).await
    }
}

fn raft_http_client(config: &ServerConfig) -> CacheResult<(&'static str, reqwest::Client)> {
    let (scheme, certificate) = raft_http_tls(config)?;
    Ok((
        scheme,
        build_raft_http_client(raft_http_client_builder(), certificate)?,
    ))
}

fn raft_http_tls(
    config: &ServerConfig,
) -> CacheResult<(&'static str, Option<reqwest::Certificate>)> {
    if !config.tls.enabled {
        return Ok(("http", None));
    }
    install_default_rustls_provider();
    let ca_path = config
        .tls
        .ca_path
        .as_deref()
        .ok_or_else(|| CacheError::Backend("tls.enabled requires ca_path".to_owned()))?;
    let ca_pem = fs::read(ca_path).map_err(|error| {
        CacheError::Backend(format!(
            "failed to read cluster TLS CA {}: {error}",
            ca_path.display()
        ))
    })?;
    let certificate = reqwest::Certificate::from_pem(&ca_pem).map_err(|error| {
        CacheError::Backend(format!(
            "failed to parse cluster TLS CA {}: {error}",
            ca_path.display()
        ))
    })?;
    Ok(("https", Some(certificate)))
}

fn build_raft_http_client(
    builder: reqwest::ClientBuilder,
    certificate: Option<reqwest::Certificate>,
) -> CacheResult<reqwest::Client> {
    match certificate {
        Some(certificate) => builder
            .add_root_certificate(certificate)
            .build()
            .map_err(|error| {
                CacheError::Backend(format!("failed to build TLS raft client: {error}"))
            }),
        None => builder.build().map_err(|error| {
            CacheError::Backend(format!("failed to build raft HTTP client: {error}"))
        }),
    }
}

fn raft_http_client_builder() -> reqwest::ClientBuilder {
    reqwest::Client::builder()
        .connect_timeout(RAFT_HTTP_CONNECT_TIMEOUT)
        .timeout(RAFT_HTTP_REQUEST_TIMEOUT)
}

fn install_default_rustls_provider() {
    static INSTALL: Once = Once::new();
    INSTALL.call_once(|| {
        let _ = rustls::crypto::aws_lc_rs::default_provider().install_default();
    });
}

async fn wait_for_raft_leader(raft: &Arc<NetworkedRaftRuntime>) -> CacheResult<()> {
    let deadline = tokio::time::Instant::now() + GRID_LEADER_WAIT_TIMEOUT;
    loop {
        if raft.leader_id().is_some() {
            return Ok(());
        }
        if tokio::time::Instant::now() >= deadline {
            return Err(CacheError::Backend(
                "timed out waiting for networked raft leader".to_owned(),
            ));
        }
        tokio::time::sleep(GRID_DRIVE_INTERVAL).await;
    }
}

async fn wait_for_join_complete(
    raft: &Arc<NetworkedRaftRuntime>,
    raft_node_id: u64,
    deadline: Duration,
) -> CacheResult<()> {
    let timeout_ms = deadline.as_millis();
    let deadline = tokio::time::Instant::now() + deadline;
    loop {
        if raft.leader_id().is_some() && raft.voter_ids()?.contains(&raft_node_id) {
            return Ok(());
        }
        if tokio::time::Instant::now() >= deadline {
            return Err(CacheError::Backend(format!(
                "timed out after {timeout_ms}ms waiting for joining raft member {raft_node_id} to become a voter; check seed reachability, cluster auth/TLS compatibility, and live leader availability"
            )));
        }
        tokio::time::sleep(GRID_DRIVE_INTERVAL).await;
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct MemberIdentity {
    node_id: ClusterNodeId,
    raft_node_id: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
struct PersistedNodeIdentity {
    format_version: u32,
    cluster: String,
    node_id: String,
    raft_node_id: u64,
}

impl PersistedNodeIdentity {
    fn new(node_id: ClusterNodeId, raft_node_id: u64) -> Self {
        Self {
            format_version: NODE_IDENTITY_FORMAT_VERSION,
            cluster: DEFAULT_CLUSTER_NAME.to_owned(),
            node_id: node_id.to_string(),
            raft_node_id,
        }
    }

    fn into_member_identity(self) -> CacheResult<MemberIdentity> {
        if self.format_version > NODE_IDENTITY_FORMAT_VERSION {
            return Err(CacheError::Backend(format!(
                "unknown future node identity format version {}",
                self.format_version
            )));
        }
        if self.cluster != DEFAULT_CLUSTER_NAME {
            return Err(CacheError::Backend(format!(
                "node identity belongs to cluster {}, expected {DEFAULT_CLUSTER_NAME}",
                self.cluster
            )));
        }
        let node_id = ClusterNodeId::from(self.node_id);
        let expected_raft_node_id = raft_node_id(&node_id);
        if self.raft_node_id != expected_raft_node_id {
            return Err(CacheError::Backend(format!(
                "node identity raft_node_id {} does not match node_id {} (expected {})",
                self.raft_node_id, node_id, expected_raft_node_id
            )));
        }
        Ok(MemberIdentity {
            node_id,
            raft_node_id: self.raft_node_id,
        })
    }
}

fn resolve_member_identity(
    config: &ServerConfig,
    storage_dir: &Path,
) -> CacheResult<MemberIdentity> {
    let path = storage_dir.join(NODE_IDENTITY_FILE);
    if path.exists() {
        return read_member_identity(config, &path);
    }

    fs::create_dir_all(storage_dir).map_err(|error| {
        CacheError::Backend(format!(
            "failed to create member storage directory {}: {error}",
            storage_dir.display()
        ))
    })?;
    let node_id = member_node_id(config);
    let raft_node_id = raft_node_id(&node_id);
    let persisted = PersistedNodeIdentity::new(node_id.clone(), raft_node_id);
    let text = serde_json::to_string_pretty(&persisted)
        .map_err(|error| CacheError::Backend(format!("failed to encode node identity: {error}")))?;
    if !write_node_identity_create_once(&path, &text)? {
        return read_member_identity(config, &path);
    }
    Ok(MemberIdentity {
        node_id,
        raft_node_id,
    })
}

fn read_member_identity(config: &ServerConfig, path: &Path) -> CacheResult<MemberIdentity> {
    let persisted = read_persisted_node_identity(path)?;
    let identity = persisted.into_member_identity()?;
    if let Some(configured_node_id) = configured_member_node_id(config) {
        if configured_node_id != identity.node_id {
            return Err(CacheError::Backend(format!(
                "configured node_id {} conflicts with persisted node identity {} in {}",
                configured_node_id,
                identity.node_id,
                path.display()
            )));
        }
    }
    Ok(identity)
}

fn write_node_identity_create_once(path: &Path, text: &str) -> CacheResult<bool> {
    let storage_dir = path.parent().ok_or_else(|| {
        CacheError::Backend(format!(
            "node identity path {} has no parent directory",
            path.display()
        ))
    })?;
    let unique = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let sequence = NODE_IDENTITY_TEMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let temp_path = storage_dir.join(format!(
        ".{NODE_IDENTITY_FILE}.{}.{}.{}.tmp",
        std::process::id(),
        unique,
        sequence
    ));
    fs::write(&temp_path, text).map_err(|error| {
        CacheError::Backend(format!(
            "failed to write temporary node identity {}: {error}",
            temp_path.display()
        ))
    })?;
    let link_result = fs::hard_link(&temp_path, path);
    let cleanup_result = fs::remove_file(&temp_path);
    if let Err(error) = cleanup_result {
        return Err(CacheError::Backend(format!(
            "failed to remove temporary node identity {}: {error}",
            temp_path.display()
        )));
    }
    match link_result {
        Ok(()) => Ok(true),
        Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => Ok(false),
        Err(error) => Err(CacheError::Backend(format!(
            "failed to persist node identity {}: {error}",
            path.display()
        ))),
    }
}

fn read_persisted_node_identity(path: &Path) -> CacheResult<PersistedNodeIdentity> {
    let text = fs::read_to_string(path).map_err(|error| {
        CacheError::Backend(format!(
            "failed to read node identity {}: {error}",
            path.display()
        ))
    })?;
    serde_json::from_str(&text).map_err(|error| {
        CacheError::Backend(format!(
            "failed to parse node identity {}: {error}",
            path.display()
        ))
    })
}

fn member_node_id(config: &ServerConfig) -> ClusterNodeId {
    configured_member_node_id(config)
        .unwrap_or_else(|| member_node_id_for_addr(config.cluster_addr))
}

fn configured_member_node_id(config: &ServerConfig) -> Option<ClusterNodeId> {
    config
        .node_id
        .as_deref()
        .map(str::trim)
        .filter(|node_id| !node_id.is_empty())
        .map(ClusterNodeId::from)
}

fn member_node_id_for_addr(addr: SocketAddr) -> ClusterNodeId {
    let suffix = addr
        .to_string()
        .chars()
        .map(|character| {
            if character.is_ascii_alphanumeric() {
                character
            } else {
                '-'
            }
        })
        .collect::<String>();
    ClusterNodeId::from(format!("member-{suffix}"))
}

pub(crate) fn raft_node_id(node_id: &ClusterNodeId) -> u64 {
    stable_nonzero_hash(node_id.as_str())
}

fn stable_nonzero_hash(value: &str) -> u64 {
    const FNV_OFFSET: u64 = 0xcbf2_9ce4_8422_2325;
    const FNV_PRIME: u64 = 0x0000_0100_0000_01b3;

    let mut hash = FNV_OFFSET;
    for byte in value.as_bytes() {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(FNV_PRIME);
    }
    hash.max(1)
}

fn use_inprocess_grid() -> bool {
    match env::var(GRID_INPROC_ENV) {
        Ok(value) => truthy_env_value(&value),
        Err(_) => false,
    }
}

fn truthy_env_value(value: &str) -> bool {
    matches!(
        value.trim().to_ascii_lowercase().as_str(),
        "1" | "true" | "yes"
    )
}

fn test_raft_outbound_fault_controller_from_env(
    config: &ServerConfig,
    local_node_id: &ClusterNodeId,
) -> CacheResult<Option<TestRaftOutboundFaultController>> {
    let Some(value) = env::var_os(TEST_RAFT_OUTBOUND_FAULT_FILE_ENV) else {
        return Ok(None);
    };
    if value.is_empty() {
        return Err(CacheError::Backend(format!(
            "{TEST_RAFT_OUTBOUND_FAULT_FILE_ENV} must name a control file"
        )));
    }
    let path = validate_test_raft_outbound_fault_scope(
        Path::new(&value),
        env::var(DAEMON_PROCESS_E2E_ENV)
            .map(|value| value == "1")
            .unwrap_or(false),
        config.cluster_addr,
        config.storage_dir.as_deref(),
    )?;
    TestRaftOutboundFaultController::new(path, local_node_id).map(Some)
}

fn validate_test_raft_outbound_fault_scope(
    path: &Path,
    daemon_process_e2e_claimed: bool,
    cluster_addr: SocketAddr,
    storage_dir: Option<&Path>,
) -> CacheResult<PathBuf> {
    if !daemon_process_e2e_claimed || !cluster_addr.ip().is_loopback() {
        return Err(CacheError::Backend(format!(
            "{TEST_RAFT_OUTBOUND_FAULT_FILE_ENV} is a loopback process-test seam and requires {DAEMON_PROCESS_E2E_ENV}=1 plus a loopback cluster_addr; got process_e2e={daemon_process_e2e_claimed} cluster_addr={cluster_addr}"
        )));
    }
    let storage_dir = storage_dir.ok_or_else(|| {
        CacheError::Backend(format!(
            "{TEST_RAFT_OUTBOUND_FAULT_FILE_ENV} requires a node storage_dir"
        ))
    })?;
    let canonical_storage = fs::canonicalize(storage_dir).map_err(|error| {
        CacheError::Backend(format!(
            "failed to canonicalize storage_dir {} for {TEST_RAFT_OUTBOUND_FAULT_FILE_ENV}: {error}",
            storage_dir.display()
        ))
    })?;
    let canonical_path = fs::canonicalize(path).map_err(|error| {
        CacheError::Backend(format!(
            "failed to canonicalize {TEST_RAFT_OUTBOUND_FAULT_FILE_ENV} {}: {error}",
            path.display()
        ))
    })?;
    if !canonical_path.is_file() || !canonical_path.starts_with(&canonical_storage) {
        return Err(CacheError::Backend(format!(
            "{TEST_RAFT_OUTBOUND_FAULT_FILE_ENV} must be a file beneath node storage_dir {}; got {}",
            canonical_storage.display(),
            canonical_path.display()
        )));
    }
    Ok(canonical_path)
}

fn test_snapshot_handler_delay_from_env(config: &ServerConfig) -> CacheResult<Option<Duration>> {
    let delay = match env::var(TEST_RAFT_SNAPSHOT_HANDLER_DELAY_MS_ENV) {
        Ok(value) => parse_test_snapshot_handler_delay(Some(&value)),
        Err(env::VarError::NotPresent) => parse_test_snapshot_handler_delay(None),
        Err(env::VarError::NotUnicode(_)) => Err(CacheError::Backend(format!(
            "{TEST_RAFT_SNAPSHOT_HANDLER_DELAY_MS_ENV} must be a UTF-8 integer number of milliseconds"
        ))),
    }?;
    validate_test_snapshot_handler_delay_scope(
        delay,
        env::var(DAEMON_PROCESS_E2E_ENV)
            .map(|value| truthy_env_value(&value))
            .unwrap_or(false),
        config.cluster_addr,
    )
}

fn parse_test_snapshot_handler_delay(value: Option<&str>) -> CacheResult<Option<Duration>> {
    let Some(value) = value else {
        return Ok(None);
    };
    let milliseconds = value.parse::<u64>().map_err(|_| {
        CacheError::Backend(format!(
            "{TEST_RAFT_SNAPSHOT_HANDLER_DELAY_MS_ENV} must be an integer in 1..={MAX_TEST_RAFT_SNAPSHOT_HANDLER_DELAY_MS}, got {value:?}"
        ))
    })?;
    if !(1..=MAX_TEST_RAFT_SNAPSHOT_HANDLER_DELAY_MS).contains(&milliseconds) {
        return Err(CacheError::Backend(format!(
            "{TEST_RAFT_SNAPSHOT_HANDLER_DELAY_MS_ENV} must be in 1..={MAX_TEST_RAFT_SNAPSHOT_HANDLER_DELAY_MS}, got {milliseconds}"
        )));
    }
    Ok(Some(Duration::from_millis(milliseconds)))
}

fn validate_test_snapshot_handler_delay_scope(
    delay: Option<Duration>,
    daemon_process_e2e_claimed: bool,
    cluster_addr: SocketAddr,
) -> CacheResult<Option<Duration>> {
    let Some(delay) = delay else {
        return Ok(None);
    };
    if !daemon_process_e2e_claimed || !cluster_addr.ip().is_loopback() {
        return Err(CacheError::Backend(format!(
            "{TEST_RAFT_SNAPSHOT_HANDLER_DELAY_MS_ENV} is a loopback process-test seam and requires {DAEMON_PROCESS_E2E_ENV}=1 plus a loopback cluster_addr; got process_e2e={daemon_process_e2e_claimed} cluster_addr={cluster_addr}"
        )));
    }
    Ok(Some(delay))
}

fn poll_immediate<F>(future: F) -> Result<F::Output, ServerConfigError>
where
    F: Future,
{
    let waker = noop_waker();
    let mut context = Context::from_waker(&waker);
    let mut future = Box::pin(future);
    match Future::poll(Pin::as_mut(&mut future), &mut context) {
        Poll::Ready(output) => Ok(output),
        Poll::Pending => Err(ServerConfigError::GridHostStart(
            "in-process member host unexpectedly yielded during startup".to_owned(),
        )),
    }
}

fn noop_waker() -> Waker {
    fn raw_waker() -> RawWaker {
        RawWaker::new(std::ptr::null(), &VTABLE)
    }

    unsafe fn clone(_: *const ()) -> RawWaker {
        raw_waker()
    }

    unsafe fn wake(_: *const ()) {}

    static VTABLE: RawWakerVTable = RawWakerVTable::new(clone, wake, wake, wake);

    unsafe { Waker::from_raw(raw_waker()) }
}

struct NetworkedMemberStack {
    cache: HydraCache,
    node_id: ClusterNodeId,
    generation: ClusterGeneration,
    raft_node_id: u64,
    raft_peers: SharedRaftPeers,
    raft: Arc<NetworkedRaftRuntime>,
    discovery: Arc<ChitchatDiscovery>,
    bridge: ClusterAdmissionBridge,
    message_sink: Arc<dyn RaftMessageSink>,
    network_sink: Option<Arc<HttpRaftMessageSink>>,
    value_replica: Arc<OnceLock<Arc<ValueReplica>>>,
    owner_service: OwnerService,
    drive_diagnostics: Arc<GridDriveDiagnostics>,
    draining: Arc<AtomicBool>,
    drain_handoff: Arc<DrainHandoff>,
    drain_remove_proposed: Arc<AtomicBool>,
    raft_compaction_enabled: bool,
    management_transport: Arc<dyn ManagementPeerTransport>,
    shutdown: watch::Sender<bool>,
    grid_drive_worker: GridDriveWorker,
    read_transport_worker: ReadTransportWorker,
}

struct NetworkedGridHandle {
    node_id: ClusterNodeId,
    generation: ClusterGeneration,
    raft_node_id: u64,
    raft_peers: SharedRaftPeers,
    raft: Arc<NetworkedRaftRuntime>,
    discovery: Arc<ChitchatDiscovery>,
    _bridge: ClusterAdmissionBridge,
    _message_sink: Arc<dyn RaftMessageSink>,
    network_sink: Option<Arc<HttpRaftMessageSink>>,
    value_replica: Arc<OnceLock<Arc<ValueReplica>>>,
    owner_service: OwnerService,
    drive_diagnostics: Arc<GridDriveDiagnostics>,
    draining: Arc<AtomicBool>,
    drain_handoff: Arc<DrainHandoff>,
    drain_remove_proposed: Arc<AtomicBool>,
    raft_compaction_enabled: bool,
    management_transport: Arc<dyn ManagementPeerTransport>,
    shutdown: watch::Sender<bool>,
    grid_drive_worker: Mutex<GridDriveWorker>,
    read_transport_worker: Mutex<ReadTransportWorker>,
    _runtime: Option<DedicatedGridRuntime>,
}

#[derive(Debug, Default)]
struct DrainHandoff {
    wait: OnceLock<DrainHandoffWait>,
    // The immediate path wakes the existing grid worker without waiting for a tick.
    immediate: Mutex<Option<(u64, Vec<RaftWireMessage>)>>,
    immediate_ready: Notify,
}

#[derive(Debug, Default)]
struct DrainHandoffWait {
    leader_term: OnceLock<u64>,
    deadline: OnceLock<Instant>,
    first_send_started: AtomicBool,
    first_send_finished: AtomicBool,
    fallback_logged: AtomicBool,
}

#[derive(Debug, Clone)]
struct DrainHandoffTransport {
    raft: Arc<NetworkedRaftRuntime>,
    handoff: Arc<DrainHandoff>,
}

struct DrainSendAttempt<'a>(&'a AtomicBool);

impl DrainSendAttempt<'_> {
    async fn complete<T>(attempt: Option<Self>, send: impl Future<Output = T>) -> T {
        let result = send.await;
        if let Some(attempt) = attempt {
            attempt.0.store(true, Ordering::Release);
        }
        result
    }
}

impl DrainHandoffTransport {
    fn start(&self, message: &RaftWireMessage) -> Option<DrainSendAttempt<'_>> {
        let wait = self.handoff.wait.get()?;
        if wait.first_send_started.load(Ordering::Acquire)
            || wait.fallback_logged.load(Ordering::Acquire)
            || !self.raft.is_current_drain_timeout_now(message)
            || *wait.leader_term.get_or_init(|| message.term) != message.term
            || wait.first_send_started.swap(true, Ordering::AcqRel)
        {
            return None;
        }
        Some(DrainSendAttempt(&wait.first_send_finished))
    }
}

fn drain_handoff_wait_budget(remaining: Duration, election_timeout: Duration) -> Duration {
    DRAIN_HANDOFF_MAX_WAIT
        .min(election_timeout)
        .min(remaining / 10)
}

/// The staged value-read attachment to a member's real Raft transport.
/// Kept separate from control-plane status and ordinary daemon readiness.
#[doc(hidden)]
pub struct MemberReadHost(Arc<NetworkedGridHandle>);

impl MemberReadHost {
    pub fn start(config: &ServerConfig) -> Result<Self, ServerConfigError> {
        config.validate()?;
        if config.role != crate::config::ServerRole::Member {
            return Err(ServerConfigError::GridHostStart(
                "the IMap read host requires member role".to_owned(),
            ));
        }
        let (stack, runtime) = start_networked_member_stack(config)?;
        Ok(Self(Arc::new(NetworkedGridHandle::new(
            stack,
            Some(runtime),
        ))))
    }

    pub fn partition_snapshot(&self) -> Option<RaftPartitionSnapshot> {
        self.0.raft.partition_snapshot()
    }

    fn attach_distributed_hc2(
        &self,
        config: &ServerConfig,
        profile: crate::config::DistributedHc2Config,
    ) -> CacheResult<crate::Hc2ClientPlaneService> {
        let storage = config
            .storage_dir
            .as_ref()
            .ok_or_else(transport_unavailable)?;
        let scope = crate::imap_replicated_read::ReplicaReadScope::new(
            profile.tenant.clone(),
            hydracache_client_protocol::Namespace::new("hc2").expect("valid HC/2 namespace"),
            std::num::NonZeroU64::MIN,
            decode_key,
        );
        let replication = hydracache::ReplicationConfig {
            replication_factor: profile.value_plane.replication_factor,
            sync_backups: profile.value_plane.write_quorum - 1,
            ..hydracache::ReplicationConfig::local_first()
        };
        let operations = Arc::new(crate::imap_ops::IMapOps::new(profile.value_plane));
        #[cfg(target_os = "linux")]
        let clock = profile.chrony.as_ref().map(|config| {
            let clock = Arc::new(crate::imap_chrony::linux::ChronyClock::new());
            self.0
                ._runtime
                .as_ref()
                .expect("member owns a runtime")
                .spawn(
                    clock
                        .clone()
                        .run(config.clone(), self.0.shutdown.subscribe()),
                );
            crate::imap_value_plane::ReplicaClock {
                authority: clock,
                maximum_uncertainty_ms: config.policy.maximum_uncertainty_ms,
            }
        });
        #[cfg(not(target_os = "linux"))]
        let clock = None;
        let backend = self.attach_value_backend(
            &storage.join(IMAP_HC2_DIR),
            replication,
            scope,
            clock,
            Some(operations.clone()),
            #[cfg(feature = "plan026-process-test")]
            None,
        )?;
        let limits = config.client_api.limits;
        let principal = profile.principal();
        let routed = Arc::new(RoutedValueBackend::new(
            backend.clone(),
            profile,
            limits.max_value_bytes,
        ));
        let dispatcher = ClientSurfaceDispatcher::from_backend(limits, routed.clone())
            .map_err(|error| CacheError::Backend(error.to_string()))?;
        self.0
            .owner_service
            .set(routed.clone())
            .map_err(|_| transport_unavailable())?;
        self.start_automatic_primary_failover()?;
        #[cfg(feature = "od7-read-trace")]
        if crate::imap_od7_lane_probe::root().is_some() {
            self.start_od7_authority_control();
        }
        #[cfg(feature = "od7-read-trace")]
        if crate::imap_value_plane::od7_lane_extension::enabled() {
            self.0
                ._runtime
                .as_ref()
                .expect("member diagnostics runtime")
                .spawn(crate::imap_value_plane::od7_lane_extension::run(
                    Self(self.0.clone()),
                    backend.clone(),
                    self.0.node_id.to_string(),
                    self.0.shutdown.subscribe(),
                ));
        }
        self.start_value_health_sampler(backend, operations);
        Ok(crate::Hc2ClientPlaneService::distributed(
            Arc::new(dispatcher),
            &config.hc2_client_plane.cluster_id,
            self.0.clone(),
            principal,
            routed,
        ))
    }

    #[cfg(feature = "od7-read-trace")]
    fn start_od7_authority_control(&self) {
        use crate::imap_od7_lane_probe::{self as probe, AuthorityAction};
        let host = Self(self.0.clone());
        let mut shutdown = self.0.shutdown.subscribe();
        self.0
            ._runtime
            .as_ref()
            .expect("member diagnostics runtime")
            .spawn(async move {
                probe::publish(
                    "voters.json",
                    &host.0.raft.voter_ids().expect("admitted voters"),
                );
                probe::publish(
                    "member.json",
                    &serde_json::json!({"node_id": host.0.node_id,
                "raft_node": host.0.raft_node_id, "generation": host.0.generation}),
                );
                loop {
                    tokio::select! {
                        _ = shutdown.changed() => break,
                        _ = tokio::time::sleep(Duration::from_millis(1)) => {}
                    }
                    let Some(action) = probe::authority_action() else {
                        continue;
                    };
                    let result = match action {
                        AuthorityAction::Transfer { target } => {
                            let target = raft_node_id(&ClusterNodeId::from(target));
                            match host.0.raft.transfer_leadership(target) {
                                Ok(messages) => send_raft_messages_with_diagnostics(
                                    &host.0._message_sink,
                                    messages,
                                    None,
                                )
                                .await
                                .map(|()| serde_json::Value::Null),
                                Err(error) => Err(error),
                            }
                        }
                        AuthorityAction::Promote { partition, backup } => {
                            let snapshot = host
                                .partition_snapshot()
                                .expect("current applied membership");
                            let member = snapshot
                                .members
                                .iter()
                                .find(|member| member.node_id.as_str() == backup)
                                .expect("test backup belongs to the roster");
                            host.promote_partition(
                                hydracache::PartitionId::new(partition),
                                vec![crate::imap_topology::PartitionMember {
                                    node: member.node_id.clone(),
                                    generation: member.generation,
                                }],
                            )
                            .await
                            .map(|promotion| serde_json::to_value(promotion).unwrap())
                        }
                    };
                    probe::publish(
                        "authority-result.json",
                        &result.map_err(|error| error.to_string()),
                    );
                }
            });
    }

    fn start_value_health_sampler(
        &self,
        backend: Arc<ValueBackend<SledRaftLogStore>>,
        operations: Arc<crate::imap_ops::IMapOps>,
    ) {
        use crate::imap_ops::{HealthObservation, IMapReadinessReason as Reason};
        #[cfg(feature = "od7-read-trace")]
        use hydracache_cluster_raft::od7_read_trace::h6;
        let mut shutdown = self.0.shutdown.subscribe();
        self.0
            ._runtime
            .as_ref()
            .expect("member owns a runtime")
            .spawn(async move {
                let mut ticks = tokio::time::interval(Duration::from_millis(750));
                ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
                while !*shutdown.borrow() {
                    tokio::select! {
                        _ = shutdown.changed() => return,
                        _ = ticks.tick() => {}
                    }
                    #[cfg(feature = "od7-read-trace")]
                    let probe = h6::health_start();
                    let observation = match backend.raft.partition_snapshot() {
                        None => HealthObservation::unavailable(Reason::TopologyUnavailable, 0),
                        Some(snapshot) if snapshot.applied_index != snapshot.commit_index => {
                            backend
                                .replica
                                .operational_observation(snapshot, &BTreeSet::new())
                        }
                        Some(snapshot) => {
                            let epoch = snapshot.epoch.value();
                            backend
                                .observe_operational_health()
                                .await
                                .unwrap_or_else(|| {
                                    HealthObservation::unavailable(
                                        Reason::TopologyUnavailable,
                                        epoch,
                                    )
                                })
                        }
                    };
                    #[cfg(feature = "od7-read-trace")]
                    if let Some(probe) = probe {
                        let health: &'static str = match observation.reason {
                            Reason::Ready => "ready",
                            Reason::Draining => "draining",
                            Reason::TopologyUnavailable => "topology_unavailable",
                            Reason::EpochStale => "epoch_stale",
                            Reason::PartitionCatchingUp => "partition_catching_up",
                            Reason::RequiredBackupUnavailable => "required_backup_unavailable",
                            Reason::StoreRecoveryIncomplete => "store_recovery_incomplete",
                            Reason::TransferIncomplete => "transfer_incomplete",
                            Reason::ClockUncertaintyExceeded => "clock_uncertainty_exceeded",
                            Reason::WireGenerationIncompatible => "wire_generation_incompatible",
                        };
                        let epoch = observation.epoch;
                        let publish = probe.finish();
                        let observed_at = operations.publish(observation);
                        publish(observed_at, epoch, health);
                        continue;
                    }
                    operations.publish(observation);
                }
            });
    }

    /// Queue generation-bound primary transfers in the supplied order.
    pub async fn start_primary_rebalance(
        &self,
        targets: &[(
            hydracache::PartitionId,
            crate::imap_topology::PartitionMember,
        )],
    ) -> CacheResult<hydracache::PrimaryRebalanceWave> {
        let replica = self
            .0
            .value_replica
            .get()
            .ok_or_else(|| CacheError::Backend("staged value plane is not attached".into()))?;
        replica
            .start_primary_wave(&self.0.raft, &self.0._message_sink, targets)
            .await
    }

    /// Select eligible primary destinations for the certified partitions on a drain list.
    pub async fn plan_primary_drain(
        &self,
        partitions: &[hydracache::PartitionId],
        drained: &BTreeSet<ClusterNodeId>,
    ) -> CacheResult<Option<hydracache::PrimaryRebalanceWave>> {
        let replica = self
            .0
            .value_replica
            .get()
            .ok_or_else(|| CacheError::Backend("staged value plane is not attached".into()))?;
        let transport = self
            .0
            .network_sink
            .as_deref()
            .ok_or_else(|| CacheError::Backend("snapshot transport unavailable".into()))?;
        replica
            .plan_primary_drain(
                &self.0.raft,
                &self.0._message_sink,
                transport,
                RebalanceRequest {
                    partitions,
                    drained,
                    health: &rebalance_health(&self.0.discovery),
                },
            )
            .await
    }

    /// Start the staged RF2 owner failure watcher and the backup repair worker.
    pub fn start_automatic_primary_failover(&self) -> CacheResult<()> {
        let replica = self
            .0
            .value_replica
            .get()
            .cloned()
            .ok_or_else(|| CacheError::Backend("staged value plane is not attached".into()))?;
        if !replica.supports_primary_failover() {
            return Err(CacheError::Backend(
                "automatic primary failover requires RF2".into(),
            ));
        }
        let transport = self
            .0
            .network_sink
            .clone()
            .ok_or_else(|| CacheError::Backend("snapshot transport unavailable".into()))?;
        self.start_automatic_replica_rebalance()?;
        if replica
            .primary_failover_started
            .swap(true, Ordering::AcqRel)
        {
            return Ok(());
        }
        let raft = self.0.raft.clone();
        let sink = self.0._message_sink.clone();
        let discovery = self.0.discovery.clone();
        let diagnostics = self.0.drive_diagnostics.clone();
        let draining = self.0.draining.clone();
        let mut shutdown = self.0.shutdown.subscribe();
        self.0._runtime.as_ref().expect("member owns a runtime").spawn(async move {
            let mut ticks = tokio::time::interval(Duration::from_secs(2));
            ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
            let mut samples = BackupObservations::default();
            let mut orphan = OrphanObservation::default();
            while !*shutdown.borrow() {
                tokio::select! {
                    _ = shutdown.changed() => return,
                    _ = ticks.tick() => {}
                }
                tokio::select! {
                    _ = shutdown.changed() => return,
                    _ = async {
                        if replica.try_cancel_orphan_primary(
                            &raft, &sink, &diagnostics.orphan_source, &mut orphan,
                            |source| discovery.generation_death(&source.node, source.generation),
                            || draining.load(Ordering::Acquire),
                        ).await {
                            samples = BackupObservations::default();
                            return;
                        }
                        let _ = replica.recover_failed_primaries(
                            &raft, &sink, transport.as_ref(), &mut samples, rebalance_health(&discovery),
                        ).await;
                    } => {}
                }
            }
        });
        Ok(())
    }

    /// Fence the unfinished part of a wave, preserving committed movements.
    pub async fn cancel_primary_rebalance(
        &self,
        id: hydracache::ClusterEpoch,
    ) -> CacheResult<hydracache::PrimaryRebalanceWave> {
        let replica = self
            .0
            .value_replica
            .get()
            .ok_or_else(|| CacheError::Backend("staged value plane is not attached".into()))?;
        replica
            .cancel_primary_wave(&self.0.raft, &self.0._message_sink, id)
            .await
    }

    /// Request a staged cutover on the successor's host. The successor must
    /// prove its local committed journal before proposing the Raft change.
    pub async fn promote_partition(
        &self,
        partition: hydracache::PartitionId,
        backups: Vec<crate::imap_topology::PartitionMember>,
    ) -> CacheResult<hydracache::PartitionPromotion> {
        let replica = self
            .0
            .value_replica
            .get()
            .ok_or_else(|| CacheError::Backend("staged value plane is not attached".into()))?;
        replica
            .promote(&self.0.raft, &self.0._message_sink, partition, backups)
            .await
    }

    /// Repair one backup from the live owner.
    pub async fn repair_partition_backup(
        &self,
        partition: hydracache::PartitionId,
        replaced: crate::imap_topology::PartitionMember,
        target: crate::imap_topology::PartitionMember,
    ) -> CacheResult<ReplicaRepairOutcome> {
        let replica = self
            .0
            .value_replica
            .get()
            .ok_or_else(|| CacheError::Backend("staged value plane is not attached".into()))?;
        let transport = self
            .0
            .network_sink
            .as_deref()
            .ok_or_else(|| CacheError::Backend("snapshot transport unavailable".into()))?;
        replica
            .repair_backup(
                &self.0.raft,
                &self.0._message_sink,
                transport,
                partition,
                replaced,
                target,
            )
            .await
    }

    /// Reconcile the local owner's certified slots affected by the supplied
    /// drain list or by current discovery failures. An empty partition list
    /// considers all locally owned certified partitions.
    pub async fn rebalance_partition_backups(
        &self,
        partitions: &[hydracache::PartitionId],
        drained: &BTreeSet<ClusterNodeId>,
    ) -> CacheResult<ReplicaRebalanceReport> {
        let replica = self
            .0
            .value_replica
            .get()
            .ok_or_else(|| CacheError::Backend("staged value plane is not attached".into()))?;
        let transport = self
            .0
            .network_sink
            .as_deref()
            .ok_or_else(|| CacheError::Backend("snapshot transport unavailable".into()))?;
        replica
            .rebalance_backups(
                &self.0.raft,
                &self.0._message_sink,
                transport,
                RebalanceRequest {
                    partitions,
                    drained,
                    health: &rebalance_health(&self.0.discovery),
                },
            )
            .await
    }

    /// Enable periodic owner-local repair of failed backup slots on this staged host.
    pub fn start_automatic_replica_rebalance(&self) -> CacheResult<()> {
        let replica = self
            .0
            .value_replica
            .get()
            .cloned()
            .ok_or_else(|| CacheError::Backend("staged value plane is not attached".into()))?;
        let transport = self
            .0
            .network_sink
            .clone()
            .ok_or_else(|| CacheError::Backend("snapshot transport unavailable".into()))?;
        if replica.rebalance_started.swap(true, Ordering::AcqRel) {
            return Ok(());
        }
        let raft = self.0.raft.clone();
        let raft_transport = self.0._message_sink.clone();
        let discovery = self.0.discovery.clone();
        let mut shutdown = self.0.shutdown.subscribe();
        self.0
            ._runtime
            .as_ref()
            .expect("member owns a runtime")
            .spawn(async move {
                let mut ticks = tokio::time::interval(Duration::from_secs(2));
                ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
                let drained = BTreeSet::new();
                let mut samples = BackupObservations::default();
                while !*shutdown.borrow() {
                    tokio::select! {
                        _ = shutdown.changed() => return,
                        _ = ticks.tick() => {}
                    }
                    let mut health = rebalance_health(&discovery);
                    let pass = async {
                        replica
                            .observe_backups(&raft, transport.as_ref(), &mut samples, &mut health)
                            .await;
                        replica
                            .rebalance_backups(
                                &raft,
                                &raft_transport,
                                transport.as_ref(),
                                RebalanceRequest {
                                    partitions: &[],
                                    drained: &drained,
                                    health: &health,
                                },
                            )
                            .await
                    };
                    #[cfg(feature = "od7-read-trace")]
                    let pass = hydracache_cluster_raft::od7_epoch_trace::in_path("automatic", pass);
                    tokio::select! {
                        _ = shutdown.changed() => return,
                        _ = pass => {}
                    }
                }
            });
        Ok(())
    }

    /// Attach the experimental synchronous value plane to this live member.
    pub fn value_dispatcher(
        &self,
        journal: &Path,
        limits: hydracache_client_transport_axum::ClientSurfaceLimits,
        replication: hydracache::ReplicationConfig,
        scope: crate::imap_replicated_read::ReplicaReadScope,
    ) -> CacheResult<(
        Arc<hydracache_client_transport_axum::ClientSurfaceDispatcher>,
        Arc<ValueReplica>,
    )> {
        self.value_dispatcher_with_clock(journal, limits, replication, scope, None)
    }

    /// Attach an explicit bounded time provider for staged W10d owner expiry.
    pub fn value_dispatcher_with_clock(
        &self,
        journal: &Path,
        limits: hydracache_client_transport_axum::ClientSurfaceLimits,
        replication: hydracache::ReplicationConfig,
        scope: crate::imap_replicated_read::ReplicaReadScope,
        clock: Option<crate::imap_value_plane::ReplicaClock>,
    ) -> CacheResult<(
        Arc<hydracache_client_transport_axum::ClientSurfaceDispatcher>,
        Arc<ValueReplica>,
    )> {
        #[cfg(feature = "plan026-process-test")]
        let process_root = journal.parent().filter(|root| {
            env::var(DAEMON_PROCESS_E2E_ENV).as_deref() == Ok("1")
                && root.join("plan026-process").is_file()
        });
        #[cfg(feature = "plan026-process-test")]
        let operations =
            process_root.map(|_| Arc::new(crate::imap_ops::IMapOps::new(Default::default())));
        let backend = self.attach_value_backend(
            journal,
            replication,
            scope,
            clock,
            #[cfg(feature = "plan026-process-test")]
            operations.clone(),
            #[cfg(not(feature = "plan026-process-test"))]
            None,
            #[cfg(feature = "plan026-process-test")]
            process_root,
        )?;
        let replica = backend.replica.clone();
        let dispatcher = ClientSurfaceDispatcher::from_backend(limits, backend.clone())
            .map_err(|error| CacheError::Backend(error.to_string()))?;
        #[cfg(feature = "plan026-process-test")]
        if let Some(operations) = operations {
            self.start_value_health_sampler(backend, operations);
        }
        Ok((Arc::new(dispatcher), replica))
    }

    /// Sample the compatibility/health controls and the local certificate in
    /// the opt-in drain process fixture.
    #[cfg(feature = "plan026-process-test")]
    #[doc(hidden)]
    pub fn plan026_process_observation(
        &self,
        partition: hydracache::PartitionId,
        begin_drain: bool,
    ) -> Option<(
        crate::IMapReadiness,
        Option<hydracache::PartitionValuePrefix>,
        bool,
        u64,
    )> {
        if env::var(DAEMON_PROCESS_E2E_ENV).as_deref() != Ok("1") {
            return None;
        }
        let replica = self.0.value_replica.get()?;
        let operations = replica.operations.as_ref()?;
        if begin_drain && !operations.is_draining() {
            operations.begin_drain();
        }
        let view = self.partition_snapshot()?;
        let readiness = operations
            .evidence(Some((view.epoch, view.applied_index == view.commit_index)))
            .readiness;
        let covered = view
            .value_prefixes
            .get(&partition)
            .copied()
            .filter(|prefix| replica.covers_local_prefix(*prefix));
        let progress = self.0.raft.snapshot();
        let leader = self.0.raft.leader_id() == Some(self.0.raft_node_id);
        Some((readiness, covered, leader, progress.last_log_index))
    }

    fn attach_value_backend(
        &self,
        journal: &Path,
        replication: hydracache::ReplicationConfig,
        scope: crate::imap_replicated_read::ReplicaReadScope,
        clock: Option<crate::imap_value_plane::ReplicaClock>,
        operations: Option<Arc<crate::imap_ops::IMapOps>>,
        #[cfg(feature = "plan026-process-test")] process_root: Option<&Path>,
    ) -> CacheResult<Arc<ValueBackend<SledRaftLogStore>>> {
        use crate::imap_owner_read::RaftOwnerReadBackend;
        use crate::imap_replicated_read::D2_PARTITION_COUNT;
        use crate::imap_topology::PartitionMember;

        let local = PartitionMember {
            node: self.0.node_id.clone(),
            generation: self.0.generation,
        };
        let schedules_expiry = clock.is_some();
        let replica = Arc::new(
            ValueReplica::open(journal, local.clone(), scope, replication)?
                .with_clock(clock)
                .with_operations(operations),
        );
        let read = RaftOwnerReadBackend::new(
            self.0.raft.clone(),
            self.0._message_sink.clone(),
            replica.clone(),
            local,
            D2_PARTITION_COUNT,
            replication,
        );
        let backend = Arc::new(ValueBackend {
            raft: self.0.raft.clone(),
            raft_transport: self.0._message_sink.clone(),
            value_transport: self
                .0
                .network_sink
                .clone()
                .map(|sink| sink as Arc<dyn ReplicaTransport>),
            read,
            replica: replica.clone(),
        });
        self.0
            .value_replica
            .set(replica.clone())
            .map_err(|_| CacheError::Backend("value plane already attached".into()))?;
        if let Some(transport) = self.0.network_sink.clone() {
            let values = replica.clone();
            let raft = self.0.raft.clone();
            let sink = self.0._message_sink.clone();
            let mut shutdown = self.0.shutdown.subscribe();
            #[cfg(feature = "plan026-process-test")]
            let process_root = process_root.map(Path::to_owned);
            self.0
                ._runtime
                .as_ref()
                .expect("member owns a runtime")
                .spawn(async move {
                    let mut ticks = tokio::time::interval(Duration::from_millis(250));
                    ticks.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
                    let mut report_after = Instant::now();
                    while !*shutdown.borrow() {
                        tokio::select! {
                            _ = shutdown.changed() => return,
                            _ = ticks.tick() => {}
                        }
                        #[cfg(feature = "plan026-process-test")]
                        let gated = process_root
                            .as_ref()
                            .filter(|root| !root.join("plan026-release-wave").is_file());
                        #[cfg(feature = "plan026-process-test")]
                        if gated.is_some_and(|root| root.join("plan026-before-seed").is_file()) {
                            continue;
                        }
                        let drive = async {
                            #[cfg(feature = "plan026-process-test")]
                            if gated
                                .is_some_and(|root| root.join("plan026-before-handoff").is_file())
                            {
                                return values
                                    .drive_primary_wave_step(
                                        &raft,
                                        &sink,
                                        transport.as_ref(),
                                        false,
                                    )
                                    .await;
                            }
                            values
                                .drive_primary_wave(&raft, &sink, transport.as_ref())
                                .await
                        };
                        tokio::select! {
                            _ = shutdown.changed() => return,
                            result = drive => {
                                if let Err(error) = result {
                                    if Instant::now() >= report_after && values.operations.as_ref()
                                        .is_some_and(|ops| ops.observes_evacuation())
                                    {
                                        eprintln!("HYDRACACHE_IMAP_PRIMARY_WAVE error={error}");
                                        report_after = Instant::now() + Duration::from_secs(1);
                                    }
                                }
                            }
                        }
                    }
                });
        }
        if schedules_expiry {
            let shutdown = self.0.shutdown.subscribe();
            let backend = backend.clone();
            self.0
                ._runtime
                .as_ref()
                .expect("member owns a runtime")
                .spawn(async move {
                    backend.run_expiry(shutdown).await;
                });
        }
        Ok(backend)
    }

    pub fn dispatcher<S: hydracache::ReplicatedValueStore + 'static>(
        &self,
        limits: hydracache_client_transport_axum::ClientSurfaceLimits,
        replication: hydracache::ReplicationConfig,
        values: crate::imap_replicated_read::ReplicatedReadValues<S>,
    ) -> Result<
        Arc<hydracache_client_transport_axum::ClientSurfaceDispatcher>,
        hydracache_client_transport_axum::ClientSurfaceError,
    > {
        use crate::imap_owner_read::RaftOwnerReadBackend;
        use crate::imap_replicated_read::D2_PARTITION_COUNT;
        use crate::imap_topology::PartitionMember;
        use hydracache_client_transport_axum::ClientSurfaceDispatcher;

        let backend = RaftOwnerReadBackend::new(
            self.0.raft.clone(),
            self.0._message_sink.clone(),
            values,
            PartitionMember {
                node: self.0.node_id.clone(),
                generation: self.0.generation,
            },
            D2_PARTITION_COUNT,
            replication,
        );
        ClientSurfaceDispatcher::from_backend(limits, Arc::new(backend)).map(Arc::new)
    }
}

impl NetworkedGridHandle {
    fn new(stack: NetworkedMemberStack, runtime: Option<DedicatedGridRuntime>) -> Self {
        Self {
            node_id: stack.node_id,
            generation: stack.generation,
            raft_node_id: stack.raft_node_id,
            raft_peers: stack.raft_peers,
            raft: stack.raft,
            discovery: stack.discovery,
            _bridge: stack.bridge,
            _message_sink: stack.message_sink,
            network_sink: stack.network_sink,
            value_replica: stack.value_replica,
            owner_service: stack.owner_service,
            drive_diagnostics: stack.drive_diagnostics,
            draining: stack.draining,
            drain_handoff: stack.drain_handoff,
            drain_remove_proposed: stack.drain_remove_proposed,
            raft_compaction_enabled: stack.raft_compaction_enabled,
            management_transport: stack.management_transport,
            shutdown: stack.shutdown,
            grid_drive_worker: Mutex::new(stack.grid_drive_worker),
            read_transport_worker: Mutex::new(stack.read_transport_worker),
            _runtime: runtime,
        }
    }
}

struct DedicatedGridRuntime {
    runtime: Mutex<Option<tokio::runtime::Runtime>>,
}

impl DedicatedGridRuntime {
    fn new(runtime: tokio::runtime::Runtime) -> Self {
        Self {
            runtime: Mutex::new(Some(runtime)),
        }
    }

    fn block_on<F>(&self, future: F) -> F::Output
    where
        F: Future,
    {
        let guard = self.runtime.lock().expect("grid runtime holder poisoned");
        guard
            .as_ref()
            .expect("grid runtime must exist while handle is live")
            .block_on(future)
    }

    fn block_on_from_any_thread<F>(&self, future: F) -> F::Output
    where
        F: Future + Send,
        F::Output: Send,
    {
        if tokio::runtime::Handle::try_current().is_ok() {
            return std::thread::scope(|scope| {
                scope
                    .spawn(move || self.block_on(future))
                    .join()
                    .expect("dedicated grid runtime helper thread panicked")
            });
        }
        self.block_on(future)
    }

    fn spawn<F>(&self, future: F)
    where
        F: Future<Output = ()> + Send + 'static,
    {
        let guard = self.runtime.lock().expect("grid runtime holder poisoned");
        let handle = guard
            .as_ref()
            .expect("grid runtime must exist while handle is live")
            .spawn(future);
        std::mem::drop(handle);
    }
}

impl Drop for DedicatedGridRuntime {
    fn drop(&mut self) {
        if let Some(runtime) = self
            .runtime
            .lock()
            .expect("grid runtime holder poisoned")
            .take()
        {
            if tokio::runtime::Handle::try_current().is_ok() {
                let _ = std::thread::spawn(move || {
                    runtime.shutdown_timeout(GRID_RUNTIME_SHUTDOWN_TIMEOUT);
                })
                .join();
            } else {
                runtime.shutdown_timeout(GRID_RUNTIME_SHUTDOWN_TIMEOUT);
            }
        }
    }
}

impl Drop for NetworkedGridHandle {
    fn drop(&mut self) {
        finish_grid_workers(
            &self.shutdown,
            self.grid_drive_worker
                .get_mut()
                .expect("grid drive worker lock not used until shutdown"),
            self.read_transport_worker
                .get_mut()
                .expect("read reply worker lock not used until shutdown"),
            &self.drive_diagnostics,
        );
    }
}

fn finish_grid_workers(
    shutdown: &watch::Sender<bool>,
    drive: &GridDriveWorker,
    reads: &ReadTransportWorker,
    diagnostics: &GridDriveDiagnostics,
) {
    let deadline = Instant::now() + GRID_RUNTIME_SHUTDOWN_TIMEOUT;
    let _ = shutdown.send(true);
    drive.finish(deadline, diagnostics);
    reads.finish(
        deadline.saturating_duration_since(Instant::now()),
        diagnostics,
    );
}

impl fmt::Debug for NetworkedGridHandle {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("NetworkedGridHandle")
            .field("node_id", &self.node_id)
            .field("raft_node_id", &self.raft_node_id)
            .field("snapshot", &self.raft.metadata_snapshot())
            .field("drive_diagnostics", &self.drive_diagnostics.snapshot())
            .field("has_dedicated_runtime", &self._runtime.is_some())
            .finish()
    }
}

impl GridControlPlaneHandle for NetworkedGridHandle {
    fn wait_for_value_drain(&self, timeout: Duration) -> bool {
        let Some(service) = self.owner_service.get() else {
            return true;
        };
        let Some(runtime) = &self._runtime else {
            return false;
        };
        runtime.block_on_from_any_thread(service.evacuate_value_ownership(timeout))
    }

    fn begin_drain(&self) {
        self.publish_draining();
        self.try_remove_local_voter_for_drain();
    }

    fn wait_for_drain_ready(&self, timeout: Duration) -> bool {
        let started = Instant::now();
        let deadline = started + timeout;
        let handoff_deadline = self.drain_handoff.wait.get().map_or(started, |wait| {
            (*wait.deadline.get_or_init(|| {
                let election_timeout = GRID_DRIVE_INTERVAL.saturating_mul(
                    u32::try_from(self.raft.election_timeout_ticks()).unwrap_or(u32::MAX),
                );
                started + drain_handoff_wait_budget(timeout, election_timeout)
            }))
            .min(deadline)
        });
        loop {
            let checked_at = Instant::now();
            if self.drain_ready_at(checked_at, handoff_deadline) {
                return true;
            }
            let now = Instant::now();
            if now >= deadline {
                return false;
            }
            let next_deadline = if checked_at < handoff_deadline {
                handoff_deadline
            } else {
                deadline
            };
            let pause = next_deadline
                .saturating_duration_since(now)
                .min(Duration::from_millis(10));
            if !pause.is_zero() {
                std::thread::sleep(pause);
            }
        }
    }

    fn snapshot(&self) -> RaftMetadataSnapshot {
        self.raft.metadata_snapshot()
    }

    fn members(&self) -> Vec<ClusterMember> {
        self.raft.members()
    }

    fn partition_snapshot(&self) -> Option<RaftPartitionSnapshot> {
        self.raft.partition_snapshot()
    }

    fn raft_leader_id(&self) -> Option<String> {
        self.raft.leader_id().map(|leader| {
            if leader == self.raft_node_id {
                self.node_id.to_string()
            } else {
                self.raft_peers
                    .read()
                    .expect("raft peer map poisoned")
                    .get(&leader)
                    .map(|peer| peer.node_id.to_string())
                    .unwrap_or_else(|| format!("raft-{leader}"))
            }
        })
    }

    fn has_quorum(&self) -> bool {
        let members = self.raft.members();
        if self.raft.leader_id().is_none() || members.is_empty() {
            return false;
        }
        let Ok(voters) = self.raft.voter_ids() else {
            return false;
        };
        if voters.is_empty() {
            return false;
        }
        let reachable = voters
            .iter()
            .filter(|raft_id| {
                self.raft_voter_reachability(**raft_id, &members) == Reachability::Reachable
            })
            .count();
        let has_quorum = raft_voter_majority_reachable(voters.len(), reachable);
        if !has_quorum {
            let committed_member_voters = voters
                .iter()
                .filter(|raft_id| {
                    members
                        .iter()
                        .any(|member| raft_node_id(&member.node_id) == **raft_id)
                })
                .count();
            let peers = self.raft_peers.read().expect("raft peer map poisoned");
            let known_peer_voters = voters
                .iter()
                .filter(|raft_id| peers.contains_key(raft_id))
                .count();
            eprintln!(
                "HC_RAFT_QUORUM_NOT_READY node_id={} voters={} reachable_voters={} committed_member_voters={} known_peer_voters={}",
                self.node_id,
                voters.len(),
                reachable,
                committed_member_voters,
                known_peer_voters,
            );
        }
        has_quorum
    }

    fn metadata_authority_matches(&self, observed: &RaftMetadataSnapshot) -> bool {
        let progress = self.raft.snapshot();
        let Ok(voters) = self.raft.voter_ids() else {
            return false;
        };
        let raft_authority_fresh =
            voters.len() <= 1 || self.drive_diagnostics.raft_authority_fresh(progress.term);
        let fully_applied = raft_metadata_committed_state_is_fully_applied(&progress);
        let snapshot_matches = self.raft.metadata_snapshot() == *observed;
        let authoritative = raft_authority_fresh && fully_applied && snapshot_matches;
        if !authoritative {
            eprintln!(
                "HC_RAFT_METADATA_AUTHORITY_NOT_READY node_id={} term={} authority_fresh={} fully_applied={} applied_index={} commit_index={} last_log_index={} snapshot_matches={}",
                self.node_id,
                progress.term,
                raft_authority_fresh,
                fully_applied,
                progress.applied_index,
                progress.commit_index,
                progress.last_log_index,
                snapshot_matches,
            );
        }
        authoritative
    }

    fn local_consensus_status(&self) -> Option<LocalConsensusStatus> {
        let progress = self.raft.snapshot();
        let voters = self.raft.voter_ids().ok()?;
        let last_snapshot_index = self
            .raft
            .log_compaction_observation()
            .ok()
            .map(|observation| observation.snapshot_index);
        Some(LocalConsensusStatus {
            node_id: self.node_id.to_string(),
            generation: self.generation.value(),
            voter: voters.contains(&self.raft_node_id),
            commit_index: progress.commit_index,
            applied_index: progress.applied_index,
            last_snapshot_index,
            catch_up_target: progress.commit_index,
        })
    }

    fn local_management_snapshot(&self) -> Option<ManagementMemberSnapshot> {
        let metadata = self.raft.metadata_snapshot();
        let consensus = self.local_consensus_status()?;
        Some(ManagementMemberSnapshot {
            schema_version: hydracache_observability::MANAGEMENT_API_SCHEMA_VERSION,
            node_id: consensus.node_id,
            generation: consensus.generation,
            authority_epoch: metadata.epoch.value(),
            observation_seq: metadata.commit_index,
            imap: None,
            consensus: Some(ManagementConsensusObservation {
                commit_index: consensus.commit_index,
                applied_index: consensus.applied_index,
                last_snapshot_index: consensus.last_snapshot_index,
                catch_up_target: consensus.catch_up_target,
                voter: consensus.voter,
            }),
        })
    }

    fn management_peer_targets(&self) -> Vec<ManagementPeerTarget> {
        let peers = self.raft_peers.read().expect("raft peer map poisoned");
        committed_management_targets(&self.node_id, self.raft.members(), &peers)
    }

    fn management_peer_transport(&self) -> Option<Arc<dyn ManagementPeerTransport>> {
        Some(Arc::clone(&self.management_transport))
    }

    fn voter_count(&self) -> u32 {
        self.raft
            .voter_ids()
            .map(|voters| voters.len() as u32)
            .unwrap_or(0)
    }

    fn voter_ids(&self) -> Vec<u64> {
        let mut voters = self.raft.voter_ids().unwrap_or_default();
        voters.sort_unstable();
        voters
    }

    fn reachability(&self, node: &ClusterNodeId) -> Reachability {
        if node == &self.node_id {
            return Reachability::Reachable;
        }

        if let Some(reachability) =
            reachability_from_discovery_liveness(self.discovery.liveness().get(node).copied())
        {
            return reachability;
        }

        if self
            .raft
            .members()
            .into_iter()
            .any(|member| member.node_id == *node)
        {
            Reachability::Reachable
        } else {
            Reachability::Unreachable
        }
    }

    fn reshard_phase(&self) -> ReshardPhase {
        ReshardPhase::Idle
    }

    fn is_draining(&self) -> bool {
        self.draining.load(Ordering::SeqCst)
    }

    fn raft_compaction_status(&self) -> Result<RaftCompactionStatus, RaftCompactionError> {
        raft_compaction_status(
            &self.raft,
            self.raft_compaction_enabled,
            &self.drive_diagnostics,
        )
    }

    fn compact_raft_log_at_applied(&self) -> Result<RaftCompactionStatus, RaftCompactionError> {
        if !self.raft_compaction_enabled {
            return Err(RaftCompactionError::Disabled);
        }
        self.raft
            .compact_applied_log_to_snapshot()
            .map_err(|error| RaftCompactionError::Runtime(error.to_string()))?;
        raft_compaction_status(&self.raft, true, &self.drive_diagnostics)
    }
}

fn local_voter_removal_applied(voters: &[u64], local_raft_node_id: u64) -> bool {
    voters.len() <= 1 || !voters.contains(&local_raft_node_id)
}

fn local_voter_drain_ready(
    voters: &[u64],
    local_raft_node_id: u64,
    local_member_committed: bool,
    reachable_remote_voters: usize,
) -> bool {
    if local_voter_removal_applied(voters, local_raft_node_id) {
        return true;
    }

    // A removed voter is not guaranteed to receive the commit-index advance
    // for its own ConfChange after the leader applies that change and drops
    // the peer from replication. Once NodeLeft is committed locally, stopping
    // is nevertheless safe when the reachable survivors still form a quorum
    // of the current voter set; they can commit or retain the removal without
    // the draining process. Two-voter clusters deliberately cannot use this
    // path and continue waiting for the single-voter configuration to apply.
    !local_member_committed && raft_voter_majority_reachable(voters.len(), reachable_remote_voters)
}

fn raft_voter_node_id(
    raft_id: u64,
    members: &[ClusterMember],
    peers: &BTreeMap<u64, RaftPeer>,
) -> Option<ClusterNodeId> {
    members
        .iter()
        .find(|member| raft_node_id(&member.node_id) == raft_id)
        .map(|member| member.node_id.clone())
        .or_else(|| peers.get(&raft_id).map(|peer| peer.node_id.clone()))
}

type DrainPeerObservations = BTreeMap<ClusterNodeId, DrainPeerObservation>;

fn drain_transfer_candidates(
    observations: Option<DrainPeerObservations>,
    peers: &BTreeMap<u64, RaftPeer>,
) -> BTreeMap<u64, RaftDrainCandidate> {
    peers
        .iter()
        .filter_map(|(&id, peer)| {
            let liveness = match observations
                .as_ref()
                .and_then(|peers| peers.get(&peer.node_id))
            {
                Some(DrainPeerObservation::Live {
                    ineligible: true, ..
                }) => return None,
                Some(DrainPeerObservation::Live { generation, .. }) => {
                    RaftDrainLiveness::Live(*generation)
                }
                Some(DrainPeerObservation::Dead(generation)) => {
                    RaftDrainLiveness::Dead(*generation)
                }
                None => RaftDrainLiveness::Unknown,
            };
            let endpoint = valid_raft_endpoint(&peer.endpoint)?;
            Some((
                id,
                RaftDrainCandidate {
                    node_id: peer.node_id.clone(),
                    endpoint,
                    liveness,
                },
            ))
        })
        .collect()
}

fn raft_compaction_status(
    raft: &NetworkedRaftRuntime,
    enabled: bool,
    diagnostics: &GridDriveDiagnostics,
) -> Result<RaftCompactionStatus, RaftCompactionError> {
    let observation = raft
        .log_compaction_observation()
        .map_err(|error| RaftCompactionError::Runtime(error.to_string()))?;
    let runtime = raft.snapshot();
    let delivery = diagnostics.snapshot();
    Ok(RaftCompactionStatus {
        available: true,
        enabled,
        applied_index: Some(observation.applied_index),
        snapshot_index: Some(observation.snapshot_index),
        first_log_index: Some(observation.first_log_index),
        last_log_index: Some(observation.last_log_index),
        snapshot_send_attempts: Some(delivery.snapshot_send_attempts),
        snapshot_send_successes: Some(delivery.snapshot_send_successes),
        snapshot_send_failures: Some(delivery.snapshot_send_failures),
        snapshot_sends_in_flight: Some(delivery.snapshot_sends_in_flight),
        snapshot_sender_tasks_current: Some(delivery.snapshot_sender_tasks_current),
        snapshot_sender_tasks_high_water: Some(delivery.snapshot_sender_tasks_high_water),
        snapshot_installs: Some(runtime.snapshot_installs),
    })
}

impl NetworkedGridHandle {
    fn publish_draining(&self) {
        self.drain_handoff.wait.get_or_init(|| {
            let wait = DrainHandoffWait::default();
            let raft = self.raft.snapshot();
            if raft.role == RaftRuntimeRole::Leader {
                let _ = wait.leader_term.set(raft.term);
            }
            wait
        });
        self.draining.store(true, Ordering::SeqCst);
    }

    fn drain_ready_at(&self, now: Instant, handoff_deadline: Instant) -> bool {
        let Ok(snapshot) = self.raft.drain_readiness_snapshot() else {
            return false;
        };
        if local_voter_removal_applied(&snapshot.voters, self.raft_node_id) {
            return true;
        }
        if let Some((wait, term)) = self
            .drain_handoff
            .wait
            .get()
            .zip(snapshot.local_leader_term)
        {
            if *wait.leader_term.get_or_init(|| term) == term
                && !wait.first_send_finished.load(Ordering::Acquire)
            {
                if now < handoff_deadline {
                    return false;
                }
                if !wait.fallback_logged.swap(true, Ordering::AcqRel) {
                    eprintln!("HC_GRID_DRAIN_HANDOFF_WAIT_EXPIRED first_timeout_now_incomplete");
                }
            }
        }
        let liveness = self.discovery.liveness();
        let peers = self.raft_peers.read().expect("raft peer map poisoned");
        let local_member_committed = snapshot
            .members
            .iter()
            .any(|member| member.node_id == self.node_id);
        let reachable_remote_voters = snapshot
            .voters
            .iter()
            .copied()
            .filter(|&raft_id| raft_id != self.raft_node_id)
            .filter_map(|raft_id| raft_voter_node_id(raft_id, &snapshot.members, &peers))
            .filter(|node| {
                reachability_from_discovery_liveness(liveness.get(node).copied()).map_or_else(
                    || {
                        snapshot
                            .members
                            .iter()
                            .any(|member| member.node_id == *node)
                    },
                    |reachability| reachability == Reachability::Reachable,
                )
            })
            .count();
        local_voter_drain_ready(
            &snapshot.voters,
            self.raft_node_id,
            local_member_committed,
            reachable_remote_voters,
        )
    }

    fn raft_voter_reachability(&self, raft_id: u64, members: &[ClusterMember]) -> Reachability {
        if raft_id == self.raft_node_id {
            return Reachability::Reachable;
        }
        let peers = self.raft_peers.read().expect("raft peer map poisoned");
        let Some(node_id) = raft_voter_node_id(raft_id, members, &peers) else {
            return Reachability::Unreachable;
        };
        self.reachability(&node_id)
    }

    fn try_remove_local_voter_for_drain(&self) {
        if self.drain_remove_proposed.load(Ordering::SeqCst) {
            return;
        }
        let Ok(voters) = self.raft.voter_ids() else {
            return;
        };
        if voters.len() <= 1 || !voters.contains(&self.raft_node_id) {
            return;
        }
        if self.raft.leader_id() == Some(self.raft_node_id) {
            let observations = self.discovery.try_drain_peer_observations();
            let reachable = {
                let peers = self.raft_peers.read().expect("raft peer map poisoned");
                drain_transfer_candidates(observations, &peers)
            };
            let Ok(Some(transfer)) = self.raft.transfer_leadership_for_drain(&reachable) else {
                return;
            };
            let mut immediate = self
                .drain_handoff
                .immediate
                .lock()
                .expect("drain handoff lock poisoned");
            immediate.get_or_insert(transfer);
            drop(immediate);
            self.drain_handoff.immediate_ready.notify_one();
            return;
        }
        if self.raft.leader_id().is_none() {
            return;
        }
        if self
            .drain_remove_proposed
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .is_err()
        {
            return;
        }
        let Ok(messages) = self.raft.request_remove_voter(self.raft_node_id) else {
            self.drain_remove_proposed.store(false, Ordering::SeqCst);
            return;
        };
        if let Some(runtime) = &self._runtime {
            // Returning before delivery makes the subsequent topology leave
            // race this ConfChange. Run the bounded send to completion even
            // when begin_drain is called from the admin Tokio runtime; the
            // dedicated grid runtime is entered from a helper OS thread so we
            // never nest Tokio runtimes on one thread.
            if runtime
                .block_on_from_any_thread(send_raft_messages_with_diagnostics(
                    &self._message_sink,
                    messages,
                    Some(self.drive_diagnostics.as_ref()),
                ))
                .is_err()
            {
                self.drain_remove_proposed.store(false, Ordering::SeqCst);
            }
        } else {
            self.drain_remove_proposed.store(false, Ordering::SeqCst);
        }
    }
}

struct InProcessGridHandle {
    control_plane: Arc<RaftStyleMetadataControlPlane>,
    _runtime: Option<Arc<tokio::runtime::Runtime>>,
}

impl InProcessGridHandle {
    fn new(
        control_plane: Arc<RaftStyleMetadataControlPlane>,
        runtime: Option<Arc<tokio::runtime::Runtime>>,
    ) -> Self {
        Self {
            control_plane,
            _runtime: runtime,
        }
    }
}

impl fmt::Debug for InProcessGridHandle {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("InProcessGridHandle")
            .field("snapshot", &self.control_plane.snapshot())
            .field("has_dedicated_runtime", &self._runtime.is_some())
            .finish()
    }
}

impl GridControlPlaneHandle for InProcessGridHandle {
    fn begin_drain(&self) {}

    fn snapshot(&self) -> RaftMetadataSnapshot {
        self.control_plane.snapshot()
    }

    fn members(&self) -> Vec<ClusterMember> {
        self.control_plane.members()
    }

    fn raft_leader_id(&self) -> Option<String> {
        None
    }

    fn has_quorum(&self) -> bool {
        !self.control_plane.members().is_empty()
    }

    fn local_consensus_status(&self) -> Option<LocalConsensusStatus> {
        let members = self.control_plane.members();
        let [member] = members.as_slice() else {
            return None;
        };
        let snapshot = self.control_plane.snapshot();
        Some(LocalConsensusStatus {
            node_id: member.node_id.to_string(),
            generation: member.generation.value(),
            voter: member.is_member(),
            commit_index: snapshot.commit_index,
            applied_index: snapshot.commit_index,
            last_snapshot_index: None,
            catch_up_target: snapshot.commit_index,
        })
    }

    fn local_management_snapshot(&self) -> Option<ManagementMemberSnapshot> {
        let snapshot = self.control_plane.snapshot();
        let consensus = self.local_consensus_status()?;
        Some(ManagementMemberSnapshot {
            schema_version: hydracache_observability::MANAGEMENT_API_SCHEMA_VERSION,
            node_id: consensus.node_id,
            generation: consensus.generation,
            authority_epoch: snapshot.epoch.value(),
            observation_seq: snapshot.commit_index,
            imap: None,
            consensus: Some(ManagementConsensusObservation {
                commit_index: consensus.commit_index,
                applied_index: consensus.applied_index,
                last_snapshot_index: None,
                catch_up_target: consensus.catch_up_target,
                voter: consensus.voter,
            }),
        })
    }

    fn voter_count(&self) -> u32 {
        self.control_plane.members().len() as u32
    }

    fn voter_ids(&self) -> Vec<u64> {
        let mut voters = self
            .control_plane
            .members()
            .iter()
            .map(|member| raft_node_id(&member.node_id))
            .collect::<Vec<_>>();
        voters.sort_unstable();
        voters
    }

    fn reachability(&self, node: &ClusterNodeId) -> Reachability {
        if self
            .control_plane
            .members()
            .iter()
            .any(|member| &member.node_id == node)
        {
            Reachability::Reachable
        } else {
            Reachability::Unreachable
        }
    }

    fn reshard_phase(&self) -> ReshardPhase {
        ReshardPhase::Idle
    }

    fn is_draining(&self) -> bool {
        false
    }
}

fn reachability_from_discovery_liveness(
    liveness: Option<ClusterDiscoveryLiveness>,
) -> Option<Reachability> {
    match liveness {
        Some(ClusterDiscoveryLiveness::Live) => Some(Reachability::Reachable),
        Some(ClusterDiscoveryLiveness::Suspect) => Some(Reachability::Suspect),
        Some(ClusterDiscoveryLiveness::Dead) => Some(Reachability::Unreachable),
        None => None,
    }
}

fn rebalance_health(discovery: &ChitchatDiscovery) -> RebalanceHealth {
    let mut health = RebalanceHealth::default();
    for (id, liveness) in discovery.liveness() {
        match liveness {
            ClusterDiscoveryLiveness::Dead => {
                health.failed.insert(id);
            }
            ClusterDiscoveryLiveness::Suspect => {
                health.suspect.insert(id);
            }
            ClusterDiscoveryLiveness::Live => {}
        }
    }
    health
}

fn raft_voter_majority_reachable(total_voters: usize, reachable_voters: usize) -> bool {
    total_voters > 0 && reachable_voters >= (total_voters / 2).saturating_add(1)
}

#[derive(Clone)]
struct RaftClusterMessageHandler<S: RaftLogStore = SledRaftLogStore> {
    node_id: ClusterNodeId,
    raft_node_id: u64,
    raft: Arc<RaftMetadataRuntime<S>>,
    message_sink: Arc<dyn RaftMessageSink>,
    read_transport: ReadTransportSender,
    raft_peers: SharedRaftPeers,
    drive_diagnostics: Arc<GridDriveDiagnostics>,
    test_snapshot_handler_delay: Option<Duration>,
    value_replica: Arc<OnceLock<Arc<ValueReplica>>>,
    owner_service: OwnerService<S>,
    draining: Arc<AtomicBool>,
}

impl<S: RaftLogStore> fmt::Debug for RaftClusterMessageHandler<S> {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("RaftClusterMessageHandler")
            .field("node_id", &self.node_id)
            .field("raft_node_id", &self.raft_node_id)
            .field(
                "test_snapshot_handler_delay",
                &self.test_snapshot_handler_delay,
            )
            .finish()
    }
}

#[async_trait::async_trait]
impl<S: RaftLogStore> ClusterMessageHandler for RaftClusterMessageHandler<S> {
    async fn handle(
        &self,
        route: ClusterRoute,
        message: ClusterOpaqueMessage,
    ) -> CacheResult<ClusterMessageAck> {
        let payload = message.decode_payload()?;
        if matches!(route, ClusterRoute::Replicate) {
            let mut ack = ClusterMessageAck::new(route, self.node_id.to_string(), payload.len());
            if let Some(replica) = self.value_replica.get() {
                let request: ReplicaMessage = serde_json::from_slice(&payload)
                    .map_err(|_| CacheError::Decode("invalid W10c application message".into()))?;
                if self.draining.load(Ordering::Acquire)
                    && (matches!(
                        request,
                        ReplicaMessage::Ready(_)
                            | ReplicaMessage::Repair(_)
                            | ReplicaMessage::Owner(_)
                            | ReplicaMessage::OwnerBatch(_)
                            | ReplicaMessage::Events(_)
                    ) || matches!(&request, ReplicaMessage::Prefix(probe) if probe.wave.is_some()))
                {
                    if matches!(request, ReplicaMessage::Ready(_)) {
                        return Err(CandidateMiss::refusal(
                            CandidateMissReason::Draining,
                            self.raft.partition_snapshot().as_ref(),
                        ));
                    }
                    return Err(CacheError::Backend(
                        "draining member cannot receive a repair".into(),
                    ));
                }
                let snapshot = self.raft.partition_snapshot().ok_or_else(|| {
                    CacheError::Backend("value replica topology unavailable".into())
                })?;
                let encoded = match request {
                    ReplicaMessage::OwnerBatch(batch) => serde_json::to_value(
                        self.owner_service
                            .get()
                            .ok_or_else(transport_unavailable)?
                            .receive_owner_batch(&message.from, message.term, &batch)
                            .await,
                    ),
                    ReplicaMessage::Events(request) => serde_json::to_value(
                        self.owner_service
                            .get()
                            .ok_or_else(transport_unavailable)?
                            .receive_events(&message.from, message.term, &request)
                            .await?,
                    ),
                    ReplicaMessage::Owner(call) => serde_json::to_value(
                        self.owner_service
                            .get()
                            .ok_or_else(transport_unavailable)?
                            .receive(&message.from, message.term, call)
                            .await,
                    ),
                    ReplicaMessage::Apply(request) => serde_json::to_value(replica.apply_replica(
                        &snapshot,
                        &message.from,
                        message.term,
                        request,
                    )?),
                    ReplicaMessage::Prefix(request) => serde_json::to_value(
                        replica.prove_replica(&snapshot, &message.from, message.term, request)?,
                    ),
                    ReplicaMessage::Repair(request) => {
                        #[cfg(feature = "od7-read-trace")]
                        let observation =
                            crate::imap_value_plane::od7_lane_extension::install_observation(
                                &snapshot,
                                &message.from,
                                &request,
                            );
                        let outcome = replica.receive_repair(
                            &self.raft,
                            &message.from,
                            message.term,
                            request,
                        );
                        #[cfg(feature = "od7-read-trace")]
                        crate::imap_value_plane::od7_lane_extension::report_install(
                            observation,
                            &outcome,
                        );
                        serde_json::to_value(outcome?)
                    }
                    ReplicaMessage::Ready(request) => serde_json::to_value(
                        replica.check_candidate(&snapshot, &message.from, message.term, request)?,
                    ),
                };
                ack.application = Some(
                    encoded
                        .map_err(|_| CacheError::Encode("invalid value acknowledgement".into()))?,
                );
            }
            return Ok(ack);
        }

        let wire_message = RaftWireMessage {
            from: self.resolve_wire_sender(&message.from)?,
            to: self.raft_node_id,
            term: message.term,
            payload: payload.to_vec(),
        };
        let authority_observation = wire_message.authority_observation()?;
        self.drive_diagnostics
            .record_orphan_source_response(authority_observation);
        #[cfg(feature = "od7-read-trace")]
        if let Some(message) =
            hydracache_cluster_raft::od7_read_trace::h6::TransportMessage::from_wire(&wire_message)
        {
            message.mark("http_envelope_received");
        }
        #[cfg(feature = "od7-read-trace")]
        if matches!(
            authority_observation,
            Some(RaftAuthorityObservation::LeaderCommit { .. })
        ) {
            crate::imap_od7_lane_probe::before_commit_delivery(&wire_message).await?;
        }
        if matches!(
            authority_observation,
            Some(RaftAuthorityObservation::LeaderCommit {
                is_snapshot: true,
                ..
            })
        ) {
            if let Some(delay) = self.test_snapshot_handler_delay {
                // This opt-in process-test seam runs only after Axum received
                // and decoded the real HTTP body. Holding before raft.step/ack
                // keeps the sender's real request and feedback reservation live.
                eprintln!(
                    "HC_TEST_RAFT_SNAPSHOT_HANDLER_DELAY_STARTED from={} to={} term={} delay_ms={}",
                    message.from,
                    self.node_id,
                    message.term,
                    delay.as_millis()
                );
                tokio::time::sleep(delay).await;
            }
        }
        let outbound = self.raft.step_with_read_transport_delivery(
            wire_message,
            || {
                self.read_transport.try_reserve().map_err(|error| {
                    let reason =
                        format!("Raft ReadIndex transport queue cannot admit a batch: {error}");
                    self.drive_diagnostics.record_send_failure(reason.clone());
                    CacheError::Backend(reason)
                })
            },
            |permit, batch| permit.send(batch),
        )?;
        let progress = self.raft.snapshot();
        let voters = self.raft.voter_ids()?;
        if let Some(term) = confirmed_raft_authority_term(
            authority_observation,
            self.raft.leader_id(),
            progress.role,
            &voters,
        ) {
            self.drive_diagnostics.record_raft_inbound(term);
        }
        send_raft_messages_with_diagnostics(
            &self.message_sink,
            outbound,
            Some(self.drive_diagnostics.as_ref()),
        )
        .await?;
        Ok(ClusterMessageAck::new(
            route,
            self.node_id.to_string(),
            payload.len(),
        ))
    }
}

#[cfg(test)]
pub(crate) fn test_owner_http_transport<S: RaftLogStore>(
    owner: Arc<RoutedValueBackend<S>>,
    replica: Arc<ValueReplica>,
    raft: Arc<RaftMetadataRuntime<S>>,
    source: ClusterNodeId,
    endpoint: std::net::SocketAddr,
) -> (impl ReplicaTransport, axum::Router) {
    let target = replica.local_member().node.clone();
    let peers = Arc::new(RwLock::new(BTreeMap::from([(
        raft_node_id(&target),
        RaftPeer {
            node_id: target.clone(),
            endpoint: endpoint.to_string(),
        },
    )])));
    let auth = ClusterRouteAuth::secure(
        Arc::new(StaticNodeIdentityProvider::new(
            source.clone(),
            "key",
            "token",
        )),
        Arc::new(AllowAllAuthorizer),
    );
    let (handler, _, _) = test_raft_handler(
        target.clone(),
        raft_node_id(&target),
        raft,
        peers.clone(),
        Arc::new(NoopRaftMessageSink),
    );
    assert!(handler.value_replica.set(replica).is_ok());
    handler.owner_service.set(owner).unwrap();
    let routes = AxumClusterMessageService::new(target, Arc::new(handler), auth.clone()).routes();
    let transport = HttpRaftMessageSink::new(
        source.clone(),
        raft_node_id(&source),
        peers,
        auth,
        &ServerConfig::default(),
    )
    .unwrap();
    (transport, routes)
}

#[cfg(test)]
pub(crate) struct RaftHttpTestPeer {
    id: u64,
    names: BTreeMap<u64, ClusterNodeId>,
    routes: axum::Router,
}

#[cfg(test)]
impl RaftHttpTestPeer {
    pub(crate) fn new<S: RaftLogStore>(
        id: u64,
        raft: Arc<RaftMetadataRuntime<S>>,
        names: BTreeMap<u64, ClusterNodeId>,
        sink: Arc<dyn RaftMessageSink>,
    ) -> (Self, mpsc::Receiver<Vec<RaftWireMessage>>) {
        let peers = Arc::new(RwLock::new(
            names
                .iter()
                .map(|(&id, node_id)| {
                    (
                        id,
                        RaftPeer {
                            node_id: node_id.clone(),
                            endpoint: String::new(),
                        },
                    )
                })
                .collect(),
        ));
        let node_id = names[&id].clone();
        let (handler, _, read_transport) =
            test_raft_handler(node_id.clone(), id, raft, peers.clone(), sink);
        let auth = ClusterRouteAuth::missing_provider().acknowledge_insecure_trust_boundary(true);
        let routes = AxumClusterMessageService::new(node_id, Arc::new(handler), auth).routes();
        (Self { id, names, routes }, read_transport)
    }

    pub(crate) async fn exchange(&self, wire: RaftWireMessage) -> axum::response::Response {
        use axum::{body::Body, http::Request};
        use tower::ServiceExt;

        assert_eq!(wire.to, self.id);
        let message = ClusterOpaqueMessage::new(
            self.names[&wire.from].as_str(),
            self.names[&wire.to].as_str(),
            wire.term,
            wire.payload,
        );
        self.routes
            .clone()
            .oneshot(
                Request::post(DEFAULT_RAFT_APPEND_PATH)
                    .header("content-type", "application/json")
                    .body(Body::from(message.encode_json().unwrap()))
                    .unwrap(),
            )
            .await
            .unwrap()
    }

    pub(crate) fn send_result(&self, status: axum::http::StatusCode) -> CacheResult<()> {
        // Match HttpRaftMessageSink::send_http, which only reads the status.
        if status.is_success() {
            Ok(())
        } else {
            Err(CacheError::Backend(format!(
                "raft peer {} rejected message with {status}",
                self.names[&self.id]
            )))
        }
    }
}

#[cfg(test)]
#[async_trait::async_trait]
impl RaftMessageSink for RaftHttpTestPeer {
    async fn send(&self, wire: RaftWireMessage) -> CacheResult<()> {
        let response = self.exchange(wire).await;
        self.send_result(response.status())
    }
}

#[cfg(test)]
pub(crate) fn plan026_raft_handler<S: RaftLogStore>(
    node_id: ClusterNodeId,
    raft: Arc<RaftMetadataRuntime<S>>,
    peers: impl IntoIterator<Item = ClusterNodeId>,
    sink: Arc<dyn RaftMessageSink>,
) -> (
    impl ClusterMessageHandler,
    Arc<GridDriveDiagnostics>,
    mpsc::Receiver<Vec<RaftWireMessage>>,
) {
    test_raft_handler(
        node_id.clone(),
        raft_node_id(&node_id),
        raft,
        Arc::new(RwLock::new(
            peers
                .into_iter()
                .map(|node_id| {
                    (
                        raft_node_id(&node_id),
                        RaftPeer {
                            node_id,
                            endpoint: String::new(),
                        },
                    )
                })
                .collect(),
        )),
        sink,
    )
}

#[cfg(test)]
fn test_raft_handler<S: RaftLogStore>(
    node_id: ClusterNodeId,
    raft_node_id: u64,
    raft: Arc<RaftMetadataRuntime<S>>,
    raft_peers: SharedRaftPeers,
    sink: Arc<dyn RaftMessageSink>,
) -> (
    RaftClusterMessageHandler<S>,
    Arc<GridDriveDiagnostics>,
    mpsc::Receiver<Vec<RaftWireMessage>>,
) {
    let diagnostics = Arc::new(GridDriveDiagnostics::default());
    let (read_transport, receiver) = mpsc::channel(1);
    let handler = RaftClusterMessageHandler {
        raft_node_id,
        node_id,
        raft,
        message_sink: sink,
        read_transport,
        raft_peers,
        drive_diagnostics: diagnostics.clone(),
        test_snapshot_handler_delay: None,
        value_replica: Arc::new(OnceLock::new()),
        owner_service: OwnerService::default(),
        draining: Arc::new(AtomicBool::new(false)),
    };
    (handler, diagnostics, receiver)
}

impl<S: RaftLogStore> RaftClusterMessageHandler<S> {
    fn resolve_wire_sender(&self, wire_from: &str) -> CacheResult<u64> {
        if wire_from == self.node_id.as_str() {
            return Ok(self.raft_node_id);
        }
        let peers = self.raft_peers.read().expect("raft peer map poisoned");
        if let Some((raft_id, _)) = peers
            .iter()
            .find(|(_, peer)| peer.node_id.as_str() == wire_from)
        {
            return Ok(*raft_id);
        }
        let known = peers
            .values()
            .map(|peer| peer.node_id.as_str())
            .collect::<Vec<_>>()
            .join(", ");
        Err(CacheError::Backend(format!(
            "unknown raft wire sender {wire_from}; known senders: local={}, peers=[{}]",
            self.node_id, known
        )))
    }
}

#[cfg(test)]
#[path = "grid_raft_clock_tests.rs"]
mod raft_clock_tests;

#[cfg(test)]
#[path = "grid_raft_outbox_tests.rs"]
mod raft_outbox_tests;

#[cfg(test)]
#[path = "grid_raft_outbox_recovery_tests.rs"]
mod raft_outbox_recovery_tests;

#[cfg(test)]
#[path = "grid_raft_outbox_service_tests.rs"]
mod raft_outbox_service_tests;

#[cfg(test)]
#[path = "grid_drain_handoff_tests.rs"]
mod drain_handoff_tests;

#[cfg(test)]
pub(crate) async fn value_flush_test_drive() -> (Arc<NetworkedRaftRuntime>, impl FnMut()) {
    let cluster = drain_handoff_tests::DrainCluster::with_voters(1).await;
    let (grid, _) = cluster.grid(cluster.a);
    grid.draining.store(false, Ordering::Relaxed);
    let raft = grid.raft.clone();
    let mut outbox = GridRaftOutbox::new(&grid);
    (raft, move || {
        // Keep the Raft log directory alive with the driver.
        let _cluster = &cluster;
        drive_grid_once(&grid, &[], &mut outbox).unwrap();
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::{http::StatusCode, routing::post, Router};
    use hydracache::{
        ClusterCandidate, ClusterControlPlane, ClusterEndpoints, ClusterEpoch, ClusterRole,
        InMemoryClusterDiscovery,
    };
    use hydracache_cluster_raft::InMemoryRaftMessageSink;
    use hydracache_cluster_transport_axum::{
        HYDRACACHE_NODE_KEY_ID_HEADER, HYDRACACHE_NODE_TOKEN_HEADER,
    };
    use proptest::prelude::*;
    use std::collections::BTreeSet;
    use std::path::PathBuf;

    struct FaultTestDir(PathBuf);

    impl FaultTestDir {
        fn new(name: &str) -> Self {
            let sequence = NODE_IDENTITY_TEMP_SEQ.fetch_add(1, Ordering::Relaxed);
            let path = PathBuf::from(format!(
                "target/test-hydracache-grid-host/outbound-fault-{name}-{}-{sequence}",
                std::process::id()
            ));
            let _ = fs::remove_dir_all(&path);
            fs::create_dir_all(&path).unwrap();
            Self(path)
        }

        fn control_file(&self) -> PathBuf {
            self.0.join("raft-outbound-fault.json")
        }
    }

    impl Drop for FaultTestDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn write_outbound_fault_document(
        path: &Path,
        generation: u64,
        rules: Vec<TestRaftOutboundFaultRule>,
    ) {
        let document = TestRaftOutboundFaultDocument {
            schema_version: TEST_RAFT_OUTBOUND_FAULT_SCHEMA_VERSION,
            generation,
            rules,
        };
        fs::write(path, serde_json::to_vec_pretty(&document).unwrap()).unwrap();
    }

    fn outbound_fault_rule(
        to: &str,
        action: TestRaftOutboundFaultAction,
    ) -> TestRaftOutboundFaultRule {
        TestRaftOutboundFaultRule {
            from: "node-a".to_owned(),
            to: to.to_owned(),
            action,
        }
    }

    #[tokio::test]
    async fn value_apply_ack_fault_is_scoped_to_the_result_and_version() {
        let storage = FaultTestDir::new("value-apply-ack");
        let path = storage.control_file();
        let destination = ClusterNodeId::from("node-b");
        write_outbound_fault_document(
            &path,
            1,
            vec![outbound_fault_rule(
                destination.as_str(),
                TestRaftOutboundFaultAction::ValueApplyAckDrop { version: 7 },
            )],
        );
        let faults =
            TestRaftOutboundFaultController::new(path, &ClusterNodeId::from("node-a")).unwrap();
        assert!(faults.apply(&destination, false).await.is_ok());
        assert!(faults
            .apply_for_route(&destination, false, true, None)
            .await
            .is_ok());
        assert!(faults.after_value_apply_ack(&destination, 6).is_ok());
        assert!(faults
            .after_value_apply_ack(&ClusterNodeId::from("node-c"), 7)
            .is_ok());
        assert!(faults.after_value_apply_ack(&destination, 7).is_err());
    }

    #[test]
    fn outbound_fault_scope_is_limited_to_loopback_process_e2e_storage() {
        let storage = FaultTestDir::new("scope-storage");
        let control_file = storage.control_file();
        write_outbound_fault_document(&control_file, 0, Vec::new());
        let outside = FaultTestDir::new("scope-outside");
        let outside_control_file = outside.control_file();
        write_outbound_fault_document(&outside_control_file, 0, Vec::new());

        let accepted = validate_test_raft_outbound_fault_scope(
            &control_file,
            true,
            "127.0.0.1:7000".parse().unwrap(),
            Some(&storage.0),
        )
        .unwrap();
        assert_eq!(accepted, fs::canonicalize(&control_file).unwrap());

        assert!(validate_test_raft_outbound_fault_scope(
            &control_file,
            false,
            "127.0.0.1:7000".parse().unwrap(),
            Some(&storage.0),
        )
        .is_err());
        assert!(validate_test_raft_outbound_fault_scope(
            &control_file,
            true,
            "192.0.2.1:7000".parse().unwrap(),
            Some(&storage.0),
        )
        .is_err());
        assert!(validate_test_raft_outbound_fault_scope(
            &outside_control_file,
            true,
            "127.0.0.1:7000".parse().unwrap(),
            Some(&storage.0),
        )
        .is_err());
    }

    #[tokio::test]
    async fn configured_outbound_fault_file_fails_closed_when_missing_or_malformed() {
        let missing_storage = FaultTestDir::new("missing");
        let missing_control_file = missing_storage.control_file();
        write_outbound_fault_document(&missing_control_file, 0, Vec::new());
        let missing = TestRaftOutboundFaultController::new(
            missing_control_file.clone(),
            &ClusterNodeId::from("node-a"),
        )
        .unwrap();
        fs::remove_file(missing_control_file).unwrap();
        assert!(missing
            .apply(&ClusterNodeId::from("node-b"), false)
            .await
            .is_err());

        let malformed_storage = FaultTestDir::new("malformed");
        let malformed_control_file = malformed_storage.control_file();
        write_outbound_fault_document(&malformed_control_file, 0, Vec::new());
        let malformed = TestRaftOutboundFaultController::new(
            malformed_control_file.clone(),
            &ClusterNodeId::from("node-a"),
        )
        .unwrap();
        fs::write(malformed_control_file, b"{not-json").unwrap();
        assert!(malformed
            .apply(&ClusterNodeId::from("node-b"), false)
            .await
            .is_err());
    }

    #[tokio::test]
    async fn outbound_fault_rules_match_exact_destination_for_drop_and_delay() {
        let storage = FaultTestDir::new("exact-match");
        let control_file = storage.control_file();
        write_outbound_fault_document(
            &control_file,
            1,
            vec![outbound_fault_rule(
                "node-b",
                TestRaftOutboundFaultAction::Drop,
            )],
        );
        let controller = TestRaftOutboundFaultController::new(
            control_file.clone(),
            &ClusterNodeId::from("node-a"),
        )
        .unwrap();
        assert!(controller
            .apply(&ClusterNodeId::from("node-b-suffix"), false)
            .await
            .is_ok());
        assert!(controller
            .apply(&ClusterNodeId::from("node-b"), false)
            .await
            .is_err());

        write_outbound_fault_document(
            &control_file,
            2,
            vec![outbound_fault_rule(
                "node-c",
                TestRaftOutboundFaultAction::Delay { millis: 1 },
            )],
        );
        assert!(controller
            .apply(&ClusterNodeId::from("node-c"), false)
            .await
            .is_ok());
        assert!(controller
            .apply(&ClusterNodeId::from("node-c-suffix"), false)
            .await
            .is_ok());
    }

    #[tokio::test(start_paused = true)]
    async fn snapshot_scoped_delay_is_inert_for_non_snapshot_traffic() {
        let storage = FaultTestDir::new("snapshot-delay");
        let control_file = storage.control_file();
        write_outbound_fault_document(
            &control_file,
            3,
            vec![outbound_fault_rule(
                "node-b",
                TestRaftOutboundFaultAction::SnapshotDelay { millis: 100 },
            )],
        );
        let controller =
            TestRaftOutboundFaultController::new(control_file, &ClusterNodeId::from("node-a"))
                .unwrap();

        controller
            .apply(&ClusterNodeId::from("node-b"), false)
            .await
            .unwrap();
        let delayed =
            tokio::spawn(
                async move { controller.apply(&ClusterNodeId::from("node-b"), true).await },
            );
        tokio::task::yield_now().await;
        assert!(!delayed.is_finished());
        tokio::time::advance(Duration::from_millis(100)).await;
        delayed.await.unwrap().unwrap();
    }

    #[tokio::test(start_paused = true)]
    async fn clearing_delay_generation_cancels_stale_outbound_message() {
        let storage = FaultTestDir::new("clear-delay");
        let control_file = storage.control_file();
        write_outbound_fault_document(
            &control_file,
            7,
            vec![outbound_fault_rule(
                "node-b",
                TestRaftOutboundFaultAction::Delay { millis: 100 },
            )],
        );
        let controller = TestRaftOutboundFaultController::new(
            control_file.clone(),
            &ClusterNodeId::from("node-a"),
        )
        .unwrap();

        let delayed = tokio::spawn(async move {
            controller
                .apply(&ClusterNodeId::from("node-b"), false)
                .await
        });
        tokio::task::yield_now().await;
        write_outbound_fault_document(&control_file, 8, Vec::new());
        tokio::time::advance(Duration::from_millis(100)).await;

        let error = delayed.await.unwrap().unwrap_err().to_string();
        assert!(error.contains("stale message"), "unexpected error: {error}");
    }

    fn test_raft_runtime() -> Arc<NetworkedRaftRuntime> {
        let sequence = NODE_IDENTITY_TEMP_SEQ.fetch_add(1, Ordering::Relaxed);
        let path = PathBuf::from(format!(
            "target/test-hydracache-grid-host/unit/raft-runtime-{}-{sequence}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&path);
        Arc::new(
            RaftMetadataRuntime::sled_with_config(
                RaftMetadataRuntimeConfig::single_node(DEFAULT_CLUSTER_NAME, 1),
                path,
            )
            .unwrap(),
        )
    }

    #[tokio::test]
    async fn drive_loop_admits_a_gossip_candidate_into_the_shared_raft_runtime() {
        let raft = test_raft_runtime();
        let discovery = Arc::new(InMemoryClusterDiscovery::new());
        let bridge = ClusterAdmissionBridge::new(discovery.clone(), raft.clone());
        let message_sink: Arc<dyn RaftMessageSink> = Arc::new(InMemoryRaftMessageSink::default());
        let raft_peers = Arc::new(RwLock::new(BTreeMap::new()));
        let diagnostics = GridDriveDiagnostics::default();

        discovery
            .announce(ClusterCandidate::member("member-a").generation(ClusterGeneration::new(1)));
        bridge.run_once().await;
        let handles = GridDriveHandles {
            raft: raft.clone(),
            message_sink: message_sink.clone(),
            network_sink: None,
            raft_peers: raft_peers.clone(),
            drain_peer_observations: Arc::new(|| Some(BTreeMap::new())),
            diagnostics: Arc::new(diagnostics),
            last_voters: Arc::new(RwLock::new(BTreeSet::new())),
            suppressed_raft_promotions: Arc::new(RwLock::new(BTreeSet::new())),
            last_materialized_member_voters: Arc::new(RwLock::new(BTreeSet::new())),
            pending_voter_removals: Arc::new(RwLock::new(BTreeSet::new())),
            local_node_id: ClusterNodeId::from("local"),
            local_raft_node_id: 1,
            local_endpoint: "127.0.0.1:7000".to_owned(),
            local_generation: ClusterGeneration::new(1),
            draining: Arc::new(AtomicBool::new(false)),
            drain_handoff: Arc::new(DrainHandoff::default()),
            drain_remove_proposed: Arc::new(AtomicBool::new(false)),
        };
        drive_once_and_deliver(&handles).await.unwrap();

        assert!(raft
            .members()
            .iter()
            .any(|member| member.node_id.as_str() == "member-a"));
        assert!(raft.commands().iter().any(|command| matches!(
            command,
            hydracache::RaftMetadataCommand::MemberUpsert { node_id, .. }
                if node_id.as_str() == "member-a"
        )));
    }

    #[test]
    fn resolved_start_mode_honors_explicit_join_with_retained_state() {
        let mut config = test_member_config("127.0.0.1:7000");
        assert_eq!(
            resolved_start_mode(&config),
            ResolvedClusterStartMode::Bootstrap
        );

        config.cluster_start = ClusterStartMode::Join;
        assert_eq!(resolved_start_mode(&config), ResolvedClusterStartMode::Join);
    }

    #[test]
    fn member_identity_creation_is_safe_under_concurrent_startup() {
        let unique = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos();
        let dir = PathBuf::from(format!(
            "target/test-hydracache-grid-host/unit/identity-concurrent-{}-{unique}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);

        let mut config = test_member_config("127.0.0.1:7000");
        config.node_id = Some("member-concurrent".to_owned());
        let config = Arc::new(config);
        let handles = (0..24)
            .map(|_| {
                let config = Arc::clone(&config);
                let dir = dir.clone();
                std::thread::spawn(move || resolve_member_identity(config.as_ref(), &dir).unwrap())
            })
            .collect::<Vec<_>>();

        let identities = handles
            .into_iter()
            .map(|handle| handle.join().unwrap())
            .collect::<Vec<_>>();
        let first = identities.first().unwrap();
        assert!(identities.iter().all(|identity| identity == first));

        let identity_path = dir.join(NODE_IDENTITY_FILE);
        let persisted = read_persisted_node_identity(&identity_path).unwrap();
        assert_eq!(persisted.into_member_identity().unwrap(), first.clone());
        let leftovers = fs::read_dir(&dir)
            .unwrap()
            .filter_map(Result::ok)
            .filter(|entry| entry.file_name().to_string_lossy().ends_with(".tmp"))
            .count();
        assert_eq!(leftovers, 0);
        let _ = fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn announce_join_candidate_uses_advertised_control_endpoint() {
        let mut config = test_member_config("127.0.0.1:0");
        config.cluster_advertise_addr = Some("127.0.0.1:7100".to_owned());
        let node_id = ClusterNodeId::from("joiner-a");
        let generation = ClusterGeneration::new(1);
        let discovery = ChitchatDiscovery::spawn_udp(ChitchatDiscoveryConfig::new(
            DEFAULT_CLUSTER_NAME,
            node_id.clone(),
            generation,
            "127.0.0.1:0".parse().unwrap(),
        ))
        .await
        .unwrap();

        announce_join_candidate(&discovery, node_id.clone(), generation, &config)
            .await
            .unwrap();

        let candidates = discovery.candidates();
        assert_eq!(candidates.len(), 1);
        assert_eq!(candidates[0].node_id, node_id);
        assert_eq!(candidates[0].role, ClusterRole::Member);
        assert_eq!(
            candidates[0].endpoints.control.as_deref(),
            Some("127.0.0.1:7100")
        );
    }

    #[test]
    fn raft_topology_remote_voters_exclude_local_member() {
        let mut config = test_member_config("127.0.0.1:7000");
        config.seeds = vec!["127.0.0.1:7001".to_owned(), "127.0.0.1:7002".to_owned()];
        let local_node = member_node_id_for_addr(config.cluster_addr);
        let local_raft_id = raft_node_id(&local_node);
        let topology = raft_topology(&config, local_node, local_raft_id).unwrap();
        let remote_voters = topology
            .remote_voters(local_raft_id)
            .into_iter()
            .collect::<BTreeSet<_>>();
        let expected_remote_voters = config
            .seeds
            .iter()
            .map(|seed| seed.parse::<SocketAddr>().unwrap())
            .map(member_node_id_for_addr)
            .map(|node_id| raft_node_id(&node_id))
            .collect::<BTreeSet<_>>();

        assert!(topology.multi_voter);
        assert!(topology.voters.contains(&local_raft_id));
        assert!(!remote_voters.contains(&local_raft_id));
        assert_eq!(remote_voters, expected_remote_voters);
        let slowest_bootstrap_tick = topology
            .voters
            .iter()
            .map(|voter| topology.election_tick_for(*voter))
            .max()
            .unwrap();
        assert!(topology.joiner_election_tick() > slowest_bootstrap_tick);
    }

    pub(super) fn dns_seed_member_config() -> ServerConfig {
        let mut config = test_member_config("0.0.0.0:7000");
        config.node_id = Some("demo-0".to_owned());
        config.cluster_advertise_addr = Some("demo-0.demo-headless:7000".to_owned());
        config.seeds = vec![
            "demo-0.demo-headless:7000".to_owned(),
            "demo-1.demo-headless:7000".to_owned(),
            "demo-2.demo-headless:7000".to_owned(),
        ];
        config
    }

    #[test]
    fn raft_topology_accepts_dns_seed_endpoints() {
        let config = dns_seed_member_config();
        let local_node = member_node_id(&config);
        let local_raft_id = raft_node_id(&local_node);

        let topology = raft_topology(&config, local_node, local_raft_id).unwrap();
        let voters = topology.voters.iter().copied().collect::<BTreeSet<_>>();

        assert!(topology.multi_voter);
        assert_eq!(voters.len(), 3);
        assert!(voters.contains(&raft_node_id(&ClusterNodeId::from("demo-0"))));
        assert!(voters.contains(&raft_node_id(&ClusterNodeId::from("demo-1"))));
        assert!(voters.contains(&raft_node_id(&ClusterNodeId::from("demo-2"))));
        assert_eq!(
            topology
                .peers
                .get(&raft_node_id(&ClusterNodeId::from("demo-1")))
                .map(|peer| peer.endpoint.as_str()),
            Some("demo-1.demo-headless:7000")
        );
    }

    #[test]
    fn canary_management_fanout_uses_only_committed_roster_endpoints() {
        let local = ClusterNodeId::from("local");
        let committed = ClusterNodeId::from("member-a");
        let injected = ClusterNodeId::from("metadata-service");
        let members = vec![ClusterMember {
            node_id: committed.clone(),
            generation: ClusterGeneration::new(4),
            role: ClusterRole::Member,
            epoch: hydracache::ClusterEpoch::new(9),
            endpoints: ClusterEndpoints::new().control("127.0.0.1:7001"),
            metadata: BTreeMap::new(),
        }];
        let peers = BTreeMap::from([
            (
                raft_node_id(&committed),
                RaftPeer {
                    node_id: committed.clone(),
                    endpoint: "127.0.0.1:7001".to_owned(),
                },
            ),
            (
                raft_node_id(&injected),
                RaftPeer {
                    node_id: injected,
                    endpoint: "169.254.169.254:80".to_owned(),
                },
            ),
        ]);

        let targets = if std::env::var("HYDRACACHE_CANARY_DEFECT").as_deref() == Ok("MC72-W3") {
            peers
                .values()
                .map(|peer| ManagementPeerTarget {
                    node_id: peer.node_id.to_string(),
                    generation: 1,
                    endpoint: peer.endpoint.clone(),
                    management_schema_version: Some(
                        hydracache_observability::MANAGEMENT_API_SCHEMA_VERSION,
                    ),
                })
                .collect()
        } else {
            committed_management_targets(&local, members, &peers)
        };

        assert!(
            targets
                .iter()
                .all(|target| !target.endpoint.contains("169.254.169.254")),
            "HC-CANARY-RED:MC72-W3 uncommitted endpoint entered management fan-out"
        );
        assert_eq!(targets.len(), 1);
        assert_eq!(targets[0].node_id, "member-a");
        assert_eq!(targets[0].generation, 4);
        assert_eq!(targets[0].endpoint, "127.0.0.1:7001");
    }

    #[test]
    fn refresh_raft_peers_tracks_admitted_member_control_endpoints() {
        let local_node = ClusterNodeId::from("local");
        let member_node = ClusterNodeId::from("member-a");
        let member = ClusterMember {
            node_id: member_node.clone(),
            generation: ClusterGeneration::new(1),
            role: ClusterRole::Member,
            epoch: ClusterEpoch::new(1),
            endpoints: ClusterEndpoints::new().control("127.0.0.1:7001"),
            metadata: BTreeMap::new(),
        };
        let raft_peers = Arc::new(RwLock::new(BTreeMap::new()));

        refresh_raft_peers(
            &raft_peers,
            &local_node,
            "127.0.0.1:7000".to_owned(),
            &[member],
            ClusterGeneration::new(1),
            &[],
        );

        let peers = raft_peers.read().expect("raft peer map poisoned");
        assert_eq!(
            peers
                .get(&raft_node_id(&local_node))
                .map(|peer| peer.endpoint.as_str()),
            Some("127.0.0.1:7000")
        );
        assert_eq!(
            peers
                .get(&raft_node_id(&member_node))
                .map(|peer| peer.endpoint.as_str()),
            Some("127.0.0.1:7001")
        );
    }

    #[test]
    fn refresh_raft_peers_uses_candidate_endpoints_only_as_missing_hints() {
        let local_node = ClusterNodeId::from("local");
        let member_node = ClusterNodeId::from("member-a");
        let candidate_node = ClusterNodeId::from("member-b");
        let stale_candidate_node = ClusterNodeId::from("member-stale");
        let member = ClusterMember {
            node_id: member_node.clone(),
            generation: ClusterGeneration::new(1),
            role: ClusterRole::Member,
            epoch: ClusterEpoch::new(1),
            endpoints: ClusterEndpoints::new().control("127.0.0.1:7001"),
            metadata: BTreeMap::new(),
        };
        let candidates = vec![
            ClusterCandidate::member(member_node.clone())
                .generation(ClusterGeneration::new(1))
                .endpoints(ClusterEndpoints::new().control("127.0.0.1:7999")),
            ClusterCandidate::member(candidate_node.clone())
                .generation(ClusterGeneration::new(1))
                .endpoints(ClusterEndpoints::new().control("127.0.0.1:7002")),
            ClusterCandidate::member(stale_candidate_node.clone())
                .generation(ClusterGeneration::new(2))
                .endpoints(ClusterEndpoints::new().control("127.0.0.1:7003")),
            ClusterCandidate::client("client-a")
                .generation(ClusterGeneration::new(1))
                .endpoints(ClusterEndpoints::new().control("127.0.0.1:7004")),
        ];
        let raft_peers = Arc::new(RwLock::new(BTreeMap::new()));

        refresh_raft_peers(
            &raft_peers,
            &local_node,
            "127.0.0.1:7000".to_owned(),
            &[member],
            ClusterGeneration::new(1),
            &candidates,
        );

        let peers = raft_peers.read().expect("raft peer map poisoned");
        assert_eq!(
            peers
                .get(&raft_node_id(&member_node))
                .map(|peer| peer.endpoint.as_str()),
            Some("127.0.0.1:7001")
        );
        assert_eq!(
            peers
                .get(&raft_node_id(&candidate_node))
                .map(|peer| peer.endpoint.as_str()),
            Some("127.0.0.1:7002")
        );
        assert!(!peers.contains_key(&raft_node_id(&stale_candidate_node)));
        assert!(!peers.contains_key(&raft_node_id(&ClusterNodeId::from("client-a"))));
    }

    #[tokio::test]
    async fn sync_raft_voters_adds_admitted_member_with_known_peer() {
        let raft = test_raft_runtime();
        let member_node = ClusterNodeId::from("member-a");
        let member_raft_id = raft_node_id(&member_node);
        let raft_peers = Arc::new(RwLock::new(BTreeMap::from([(
            member_raft_id,
            RaftPeer {
                node_id: member_node.clone(),
                endpoint: "127.0.0.1:7001".to_owned(),
            },
        )])));

        raft.join_member(
            ClusterCandidate::member(member_node)
                .generation(ClusterGeneration::new(1))
                .endpoints(ClusterEndpoints::new().control("127.0.0.1:7001")),
        )
        .await
        .unwrap();
        let suppressed_raft_promotions = Arc::new(RwLock::new(BTreeSet::new()));
        let pending_voter_removals = Arc::new(RwLock::new(BTreeSet::new()));
        sync_raft_voters(
            &raft,
            &raft_peers,
            &suppressed_raft_promotions,
            &pending_voter_removals,
        )
        .unwrap();

        assert!(raft.voter_ids().unwrap().contains(&member_raft_id));
    }

    #[tokio::test]
    async fn sync_raft_voters_does_not_resurrect_recently_removed_member() {
        let raft = test_raft_runtime();
        let member_node = ClusterNodeId::from("member-draining");
        let member_raft_id = raft_node_id(&member_node);
        let raft_peers = Arc::new(RwLock::new(BTreeMap::from([(
            member_raft_id,
            RaftPeer {
                node_id: member_node.clone(),
                endpoint: "127.0.0.1:7001".to_owned(),
            },
        )])));

        raft.join_member(
            ClusterCandidate::member(member_node)
                .generation(ClusterGeneration::new(1))
                .endpoints(ClusterEndpoints::new().control("127.0.0.1:7001")),
        )
        .await
        .unwrap();
        let suppressed_raft_promotions = Arc::new(RwLock::new(BTreeSet::from([member_raft_id])));
        let pending_voter_removals = Arc::new(RwLock::new(BTreeSet::new()));

        let outbound = sync_raft_voters(
            &raft,
            &raft_peers,
            &suppressed_raft_promotions,
            &pending_voter_removals,
        )
        .unwrap();

        assert!(!raft.voter_ids().unwrap().contains(&member_raft_id));
        assert!(
            outbound.is_empty(),
            "recently removed voter must not receive a resurrecting AddNode"
        );
    }

    #[test]
    fn committed_member_removal_is_retained_until_the_voter_is_pruned() {
        let removed_node = ClusterNodeId::from("member-removed");
        let removed_raft_id = raft_node_id(&removed_node);
        let retained_node = ClusterNodeId::from("member-retained");
        let retained_raft_id = raft_node_id(&retained_node);
        let last_materialized = Arc::new(RwLock::new(BTreeSet::from([
            removed_raft_id,
            retained_raft_id,
        ])));
        let pending = Arc::new(RwLock::new(BTreeSet::new()));
        let retained = ClusterMember {
            node_id: retained_node,
            generation: ClusterGeneration::new(1),
            role: ClusterRole::Member,
            epoch: ClusterEpoch::new(1),
            endpoints: ClusterEndpoints::new(),
            metadata: BTreeMap::new(),
        };

        refresh_pending_voter_removals(
            &last_materialized,
            &pending,
            &[removed_raft_id, retained_raft_id],
            std::slice::from_ref(&retained),
        );
        assert_eq!(
            *pending.read().expect("pending voter removals poisoned"),
            BTreeSet::from([removed_raft_id])
        );

        refresh_pending_voter_removals(
            &last_materialized,
            &pending,
            &[removed_raft_id, retained_raft_id],
            std::slice::from_ref(&retained),
        );
        assert!(pending
            .read()
            .expect("pending voter removals poisoned")
            .contains(&removed_raft_id));

        refresh_pending_voter_removals(
            &last_materialized,
            &pending,
            &[retained_raft_id],
            std::slice::from_ref(&retained),
        );
        assert!(!pending
            .read()
            .expect("pending voter removals poisoned")
            .contains(&removed_raft_id));
    }

    #[tokio::test]
    async fn wait_for_join_complete_returns_when_self_is_voter() {
        let raft = test_raft_runtime();

        wait_for_join_complete(&raft, 1, Duration::from_millis(1))
            .await
            .unwrap();
    }

    #[tokio::test]
    async fn drive_loop_counts_and_reports_send_failures() {
        let sink: Arc<dyn RaftMessageSink> = Arc::new(FailingRaftMessageSink);
        let diagnostics = GridDriveDiagnostics::default();
        let message = RaftWireMessage {
            from: 1,
            to: 2,
            term: 1,
            payload: Vec::new(),
        };

        let error = send_raft_messages_with_diagnostics(&sink, vec![message], Some(&diagnostics))
            .await
            .unwrap_err();
        let snapshot = diagnostics.snapshot();

        assert!(error.to_string().contains("forced raft send failure"));
        assert_eq!(snapshot.send_failures, 1);
        assert_eq!(snapshot.snapshot_sender_tasks_current, 0);
        assert_eq!(snapshot.snapshot_sender_tasks_high_water, 0);
        assert!(snapshot
            .last_error
            .as_deref()
            .is_some_and(|error| error.contains("forced raft send failure")));
    }

    #[tokio::test]
    async fn snapshot_sender_task_metrics_track_blocked_valid_snapshot_until_release() {
        let started = Arc::new(tokio::sync::Notify::new());
        let release = Arc::new(tokio::sync::Notify::new());
        let sink: Arc<dyn RaftMessageSink> = Arc::new(BlockingRaftMessageSink {
            started: Arc::clone(&started),
            release: Arc::clone(&release),
        });
        let diagnostics = Arc::new(GridDriveDiagnostics::default());
        let send = tokio::spawn({
            let sink = Arc::clone(&sink);
            let diagnostics = Arc::clone(&diagnostics);
            async move {
                send_raft_messages_with_diagnostics(
                    &sink,
                    vec![test_snapshot_wire_message(2)],
                    Some(diagnostics.as_ref()),
                )
                .await
            }
        });

        tokio::time::timeout(Duration::from_millis(100), started.notified())
            .await
            .expect("valid snapshot sender task should reach the blocked sink");
        let active = diagnostics.snapshot();
        assert_eq!(active.snapshot_sender_tasks_current, 1);
        assert_eq!(active.snapshot_sender_tasks_high_water, 1);

        release.notify_one();
        send.await
            .expect("sender task should not panic")
            .expect("released snapshot send should succeed");
        let finished = diagnostics.snapshot();
        assert_eq!(finished.snapshot_sender_tasks_current, 0);
        assert_eq!(finished.snapshot_sender_tasks_high_water, 1);
    }

    #[tokio::test]
    async fn canceling_snapshot_send_releases_actual_sender_task_metric() {
        let started = Arc::new(tokio::sync::Notify::new());
        let sink: Arc<dyn RaftMessageSink> = Arc::new(BlockingRaftMessageSink {
            started: Arc::clone(&started),
            release: Arc::new(tokio::sync::Notify::new()),
        });
        let diagnostics = Arc::new(GridDriveDiagnostics::default());
        let send = tokio::spawn({
            let sink = Arc::clone(&sink);
            let diagnostics = Arc::clone(&diagnostics);
            async move {
                send_raft_messages_with_diagnostics(
                    &sink,
                    vec![test_snapshot_wire_message(2)],
                    Some(diagnostics.as_ref()),
                )
                .await
            }
        });

        tokio::time::timeout(Duration::from_millis(100), started.notified())
            .await
            .expect("valid snapshot sender task should reach the blocked sink");
        assert_eq!(diagnostics.snapshot().snapshot_sender_tasks_current, 1);
        send.abort();
        assert!(send.await.unwrap_err().is_cancelled());
        tokio::time::timeout(Duration::from_millis(100), async {
            while diagnostics.snapshot().snapshot_sender_tasks_current != 0 {
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("cancelled per-peer sender future should drop its metrics guard");
        let cancelled = diagnostics.snapshot();
        assert_eq!(cancelled.snapshot_sender_tasks_current, 0);
        assert_eq!(cancelled.snapshot_sender_tasks_high_water, 1);
    }

    #[tokio::test]
    async fn raft_drive_continues_after_bounded_peer_send_timeout() {
        let delivered_to_live_peer = Arc::new(tokio::sync::Notify::new());
        let sink: Arc<dyn RaftMessageSink> = Arc::new(SlowPeerRaftMessageSink {
            slow_peer: 2,
            live_peer: 3,
            delivered_to_live_peer: Arc::clone(&delivered_to_live_peer),
        });
        let diagnostics = GridDriveDiagnostics::default();
        let messages = vec![
            RaftWireMessage {
                from: 1,
                to: 2,
                term: 1,
                payload: Vec::new(),
            },
            RaftWireMessage {
                from: 1,
                to: 3,
                term: 1,
                payload: Vec::new(),
            },
        ];

        let first_error = send_raft_messages_with_diagnostics(&sink, messages, Some(&diagnostics))
            .await
            .unwrap_err();
        assert!(
            first_error.to_string().contains("slow peer unavailable"),
            "bounded peer failure should be surfaced: {first_error}"
        );
        assert_eq!(diagnostics.snapshot().send_failures, 1);
        tokio::time::timeout(
            Duration::from_millis(100),
            delivered_to_live_peer.notified(),
        )
        .await
        .expect("first batch should still reach the live peer");

        send_raft_messages_with_diagnostics(
            &sink,
            vec![RaftWireMessage {
                from: 1,
                to: 3,
                term: 1,
                payload: Vec::new(),
            }],
            Some(&diagnostics),
        )
        .await
        .unwrap();

        tokio::time::timeout(
            Duration::from_millis(100),
            delivered_to_live_peer.notified(),
        )
        .await
        .expect("later live-peer message should still be processed after a bounded peer failure");
        let snapshot = diagnostics.snapshot();
        assert_eq!(snapshot.send_failures, 1);
        assert!(snapshot
            .last_error
            .as_deref()
            .is_some_and(|error| error.contains("slow peer unavailable")));
    }

    #[tokio::test]
    async fn raft_send_batch_does_not_head_of_line_block_live_peers() {
        let delivered_to_live_peer = Arc::new(tokio::sync::Notify::new());
        let sink: Arc<dyn RaftMessageSink> = Arc::new(SlowPeerRaftMessageSink {
            slow_peer: 2,
            live_peer: 3,
            delivered_to_live_peer: Arc::clone(&delivered_to_live_peer),
        });
        let messages = vec![
            RaftWireMessage {
                from: 1,
                to: 2,
                term: 1,
                payload: Vec::new(),
            },
            RaftWireMessage {
                from: 1,
                to: 3,
                term: 1,
                payload: Vec::new(),
            },
        ];
        let send = tokio::spawn({
            let sink = Arc::clone(&sink);
            async move { send_raft_messages_with_diagnostics(&sink, messages, None).await }
        });

        tokio::time::timeout(
            Duration::from_millis(100),
            delivered_to_live_peer.notified(),
        )
        .await
        .expect("slow peer must not block delivery to another peer");

        let error = send
            .await
            .expect("send task should not panic")
            .expect_err("slow peer failure should still be reported");
        assert!(
            error.to_string().contains("slow peer unavailable"),
            "slow peer error should be preserved: {error}"
        );
    }

    #[tokio::test]
    async fn single_voter_sink_does_not_accumulate() {
        let sink = NoopRaftMessageSink;
        let message = RaftWireMessage {
            from: 1,
            to: 1,
            term: 1,
            payload: Vec::new(),
        };

        sink.send(message).await.unwrap();
    }

    #[test]
    fn reachability_maps_chitchat_liveness() {
        assert_eq!(
            reachability_from_discovery_liveness(Some(ClusterDiscoveryLiveness::Live)),
            Some(Reachability::Reachable)
        );
        assert_eq!(
            reachability_from_discovery_liveness(Some(ClusterDiscoveryLiveness::Suspect)),
            Some(Reachability::Suspect)
        );
        assert_eq!(
            reachability_from_discovery_liveness(Some(ClusterDiscoveryLiveness::Dead)),
            Some(Reachability::Unreachable)
        );
        assert_eq!(reachability_from_discovery_liveness(None), None);
    }

    #[test]
    fn has_quorum_reflects_voter_majority() {
        assert!(!raft_voter_majority_reachable(0, 0));
        assert!(raft_voter_majority_reachable(1, 1));
        assert!(!raft_voter_majority_reachable(3, 1));
        assert!(raft_voter_majority_reachable(3, 2));
        assert!(!raft_voter_majority_reachable(4, 2));
        assert!(raft_voter_majority_reachable(4, 3));
    }

    #[test]
    fn raft_authority_requires_recent_current_term_inbound_activity() {
        let now = Instant::now();
        let within_lease = now - (GRID_RAFT_AUTHORITY_FRESHNESS / 2);
        let expired = now - GRID_RAFT_AUTHORITY_FRESHNESS - Duration::from_millis(1);

        assert!(!raft_authority_observation_is_fresh(None, now, 7));
        assert!(!raft_authority_observation_is_fresh(
            Some((within_lease, 6)),
            now,
            7
        ));
        assert!(!raft_authority_observation_is_fresh(
            Some((expired, 7)),
            now,
            7
        ));
        assert!(raft_authority_observation_is_fresh(
            Some((within_lease, 7)),
            now,
            7
        ));
    }

    #[test]
    fn metadata_authority_requires_committed_state_to_be_fully_applied() {
        let mut progress = test_raft_runtime().snapshot();
        assert!(raft_metadata_committed_state_is_fully_applied(&progress));

        progress.last_log_index += 1;
        assert!(raft_metadata_committed_state_is_fully_applied(&progress));

        progress.commit_index = progress.last_log_index;
        assert!(!raft_metadata_committed_state_is_fully_applied(&progress));

        progress.applied_index = progress.commit_index;
        assert!(raft_metadata_committed_state_is_fully_applied(&progress));
    }

    #[test]
    fn raft_authority_requires_current_leader_commit_or_current_voter_acknowledgement() {
        let leader_commit = RaftAuthorityObservation::LeaderCommit {
            source_raft_node_id: 11,
            term: 7,
            is_snapshot: false,
        };
        assert_eq!(
            confirmed_raft_authority_term(
                Some(leader_commit),
                Some(11),
                RaftRuntimeRole::Follower,
                &[11, 12, 13]
            ),
            Some(7)
        );
        assert_eq!(
            confirmed_raft_authority_term(
                Some(leader_commit),
                Some(12),
                RaftRuntimeRole::Follower,
                &[11, 12, 13]
            ),
            None
        );

        let voter_ack = RaftAuthorityObservation::VoterAcknowledgement {
            source_raft_node_id: 12,
            term: 7,
        };
        assert_eq!(
            confirmed_raft_authority_term(
                Some(voter_ack),
                Some(11),
                RaftRuntimeRole::Leader,
                &[11, 12, 13]
            ),
            Some(7)
        );
        assert_eq!(
            confirmed_raft_authority_term(
                Some(voter_ack),
                Some(11),
                RaftRuntimeRole::Follower,
                &[11, 12, 13]
            ),
            None
        );
        assert_eq!(
            confirmed_raft_authority_term(
                Some(voter_ack),
                Some(11),
                RaftRuntimeRole::Leader,
                &[11, 13]
            ),
            None
        );
        assert_eq!(
            confirmed_raft_authority_term(None, Some(11), RaftRuntimeRole::Leader, &[11, 12, 13]),
            None
        );
    }

    #[derive(Debug)]
    struct FailingRaftMessageSink;

    #[async_trait::async_trait]
    impl RaftMessageSink for FailingRaftMessageSink {
        async fn send(&self, _message: RaftWireMessage) -> CacheResult<()> {
            Err(CacheError::Backend("forced raft send failure".to_owned()))
        }
    }

    #[derive(Debug)]
    struct SlowPeerRaftMessageSink {
        slow_peer: u64,
        live_peer: u64,
        delivered_to_live_peer: Arc<tokio::sync::Notify>,
    }

    #[async_trait::async_trait]
    impl RaftMessageSink for SlowPeerRaftMessageSink {
        async fn send(&self, message: RaftWireMessage) -> CacheResult<()> {
            if message.to == self.slow_peer {
                tokio::time::sleep(Duration::from_millis(250)).await;
                return Err(CacheError::Backend("slow peer unavailable".to_owned()));
            }
            if message.to == self.live_peer {
                self.delivered_to_live_peer.notify_one();
            }
            Ok(())
        }
    }

    #[derive(Debug)]
    struct BlockingRaftMessageSink {
        started: Arc<tokio::sync::Notify>,
        release: Arc<tokio::sync::Notify>,
    }

    #[async_trait::async_trait]
    impl RaftMessageSink for BlockingRaftMessageSink {
        async fn send(&self, _message: RaftWireMessage) -> CacheResult<()> {
            self.started.notify_one();
            self.release.notified().await;
            Ok(())
        }
    }

    struct CoalescedReadFixture {
        nodes: BTreeMap<u64, Arc<NetworkedRaftRuntime>>,
        _storage: tempfile::TempDir,
    }

    impl CoalescedReadFixture {
        fn new() -> Self {
            let storage = tempfile::tempdir().unwrap();
            let nodes: BTreeMap<_, _> = (1..=3)
                .map(|node| {
                    let config =
                        RaftMetadataRuntimeConfig::multi_voter(DEFAULT_CLUSTER_NAME, node, 1..=3);
                    let raft = RaftMetadataRuntime::sled_with_config(
                        config,
                        storage.path().join(node.to_string()),
                    )
                    .unwrap();
                    (node, Arc::new(raft))
                })
                .collect();
            let mut pending = std::collections::VecDeque::from(nodes[&1].campaign().unwrap());
            while let Some(message) = pending.pop_front() {
                pending.extend(nodes[&message.to].step(message).unwrap());
            }
            for node in nodes.values() {
                assert_eq!(node.leader_id(), Some(1));
            }
            Self {
                nodes,
                _storage: storage,
            }
        }

        fn leader_handler(
            &self,
            message_sink: Arc<dyn RaftMessageSink>,
        ) -> RaftClusterMessageHandler {
            let mut handler = test_raft_handler(
                (2..=3)
                    .map(|id| {
                        (
                            id,
                            RaftPeer {
                                node_id: ClusterNodeId::from(format!("follower-{id}")),
                                endpoint: String::new(),
                            },
                        )
                    })
                    .collect(),
            );
            handler.raft_node_id = 1;
            handler.raft = Arc::clone(&self.nodes[&1]);
            handler.message_sink = message_sink;
            handler
        }

        fn acknowledge_latest_read(&self, forwarded: Vec<RaftWireMessage>) -> ClusterOpaqueMessage {
            let [request]: [RaftWireMessage; 1] = forwarded.try_into().unwrap();
            self.acknowledge_heartbeats(self.nodes[&1].step(request).unwrap())
        }

        fn acknowledge_heartbeats(&self, heartbeats: Vec<RaftWireMessage>) -> ClusterOpaqueMessage {
            let heartbeat = heartbeats
                .into_iter()
                .find(|message| message.to == 3)
                .expect("quorum heartbeat to follower 3");
            let [ack]: [RaftWireMessage; 1] =
                self.nodes[&3].step(heartbeat).unwrap().try_into().unwrap();
            assert_eq!(
                ack.decode().unwrap().get_msg_type(),
                raft::eraftpb::MessageType::MsgHeartbeatResponse
            );
            ClusterOpaqueMessage::new("follower-3", "local", ack.term, ack.payload)
        }
    }

    #[derive(Debug)]
    struct CoalescedReadSink {
        followers: BTreeMap<u64, Arc<NetworkedRaftRuntime>>,
        first_send_started: tokio::sync::Notify,
        release_first_send: tokio::sync::Notify,
    }

    #[async_trait::async_trait]
    impl RaftMessageSink for CoalescedReadSink {
        async fn send(&self, message: RaftWireMessage) -> CacheResult<()> {
            assert_eq!(
                message.decode().unwrap().get_msg_type(),
                raft::eraftpb::MessageType::MsgReadIndexResp
            );
            if message.to == 2 {
                self.first_send_started.notify_one();
                self.release_first_send.notified().await;
            }
            let outbound = self.followers[&message.to].step(message)?;
            assert!(outbound.is_empty());
            Ok(())
        }
    }

    #[tokio::test(start_paused = true)]
    async fn coalesced_read_reply_survives_cancellation_of_completing_http_chain() {
        let fixture = CoalescedReadFixture::new();
        let first_owner = &fixture.nodes[&2];
        let second_owner = &fixture.nodes[&3];
        let (first, messages) = first_owner.begin_read_index().unwrap();
        for message in messages {
            // Leave both contexts outstanding at the leader. A quorum for its
            // own later read will release both replies in the same step.
            assert_eq!(fixture.nodes[&1].step(message).unwrap().len(), 2);
        }
        let (second, messages) = second_owner.begin_read_index().unwrap();
        for message in messages {
            assert_eq!(fixture.nodes[&1].step(message).unwrap().len(), 2);
        }
        let (_leader_read, heartbeats) = fixture.nodes[&1].begin_read_index().unwrap();
        let ack = fixture.acknowledge_heartbeats(heartbeats);
        let sink = Arc::new(CoalescedReadSink {
            followers: BTreeMap::from([
                (2, Arc::clone(first_owner)),
                (3, Arc::clone(second_owner)),
            ]),
            first_send_started: tokio::sync::Notify::new(),
            release_first_send: tokio::sync::Notify::new(),
        });
        let mut handler = fixture.leader_handler(sink.clone());
        let (shutdown, stop) = watch::channel(false);
        let (read_transport, worker) =
            spawn_read_transport_worker(sink.clone(), handler.drive_diagnostics.clone(), stop);
        handler.read_transport = read_transport;
        let parent = tokio::spawn({
            let handler = handler.clone();
            async move { handler.handle(ClusterRoute::RaftAppend, ack).await }
        });
        tokio::time::timeout(
            Duration::from_millis(100),
            sink.first_send_started.notified(),
        )
        .await
        .expect("the first reply must be in flight");
        let second_proof = tokio::time::timeout(Duration::from_millis(100), second.complete())
            .await
            .expect("the second read must complete before the first reply is released")
            .unwrap();
        second_proof
            .with_snapshot(|snapshot, index| assert!(snapshot.applied_index >= index.get()))
            .unwrap();

        // The owning read can now drop its original HTTP chain. That must
        // leave the other context's already produced reply available.
        parent.abort();
        match parent.await {
            Ok(ack) => assert!(ack.is_ok()),
            Err(error) => assert!(error.is_cancelled()),
        }
        sink.release_first_send.notify_one();

        let first_proof = tokio::time::timeout(Duration::from_millis(500), first.complete())
            .await
            .expect("the first read must receive its own proof after HTTP cancellation")
            .unwrap();
        first_proof
            .with_snapshot(|snapshot, index| assert!(snapshot.applied_index >= index.get()))
            .unwrap();
        shutdown.send(true).unwrap();
        worker.task.await.unwrap();
        assert_eq!(worker.drained.try_recv(), Ok(()));
    }

    #[tokio::test(start_paused = true)]
    async fn read_reply_backpressure_preserves_context_and_late_reply_cannot_complete_fresh_read() {
        let fixture = CoalescedReadFixture::new();
        let first_owner = &fixture.nodes[&2];
        let (expired, messages) = first_owner.begin_read_index().unwrap();
        let ack = fixture.acknowledge_latest_read(messages);
        let mut handler = fixture.leader_handler(Arc::new(InMemoryRaftMessageSink::default()));
        let (queue, mut queued) = mpsc::channel(1);
        handler.read_transport = queue.clone();
        let occupied = queue.try_reserve().unwrap();
        let error = handler
            .handle(ClusterRoute::RaftAppend, ack.clone())
            .await
            .unwrap_err();
        assert!(error.to_string().contains("cannot admit a batch"));
        assert_eq!(handler.drive_diagnostics.snapshot().send_failures, 1);

        // Rejecting the step while capacity was exhausted must leave the exact
        // acknowledgement usable once the server can own its replies.
        drop(occupied);
        handler.handle(ClusterRoute::RaftAppend, ack).await.unwrap();
        let [late]: [RaftWireMessage; 1] = queued.try_recv().unwrap().try_into().unwrap();
        assert!(
            tokio::time::timeout(Duration::from_millis(500), expired.complete())
                .await
                .is_err()
        );

        let (fresh, messages) = first_owner.begin_read_index().unwrap();
        let mut fresh = std::pin::pin!(fresh.complete());
        assert!(first_owner.step(late).unwrap().is_empty());
        tokio::select! {
            biased;
            _ = fresh.as_mut() => panic!("an expired context completed a distinct fresh read"),
            _ = std::future::ready(()) => {}
        }
        handler
            .handle(
                ClusterRoute::RaftAppend,
                fixture.acknowledge_latest_read(messages),
            )
            .await
            .unwrap();
        let [reply]: [RaftWireMessage; 1] = queued.try_recv().unwrap().try_into().unwrap();
        assert!(first_owner.step(reply).unwrap().is_empty());
        fresh
            .await
            .unwrap()
            .with_snapshot(|snapshot, index| assert!(snapshot.applied_index >= index.get()))
            .unwrap();
    }

    #[tokio::test]
    async fn read_transport_worker_closes_admission_and_drains_an_existing_reservation() {
        let started = Arc::new(tokio::sync::Notify::new());
        let release = Arc::new(tokio::sync::Notify::new());
        let sink = Arc::new(BlockingRaftMessageSink {
            started: Arc::clone(&started),
            release: Arc::clone(&release),
        });
        let (shutdown, stop) = watch::channel(false);
        let (queue, worker) =
            spawn_read_transport_worker(sink, Arc::new(GridDriveDiagnostics::default()), stop);
        let reservation = queue.try_reserve().unwrap();
        shutdown.send(true).unwrap();
        queue.closed().await;
        assert!(matches!(
            queue.try_reserve(),
            Err(mpsc::error::TrySendError::Closed(()))
        ));

        let mut reply = raft::eraftpb::Message {
            from: 1,
            to: 2,
            term: 1,
            index: 1,
            entries: vec![raft::eraftpb::Entry {
                data: vec![1; 16],
                ..Default::default()
            }],
            ..Default::default()
        };
        reply.set_msg_type(raft::eraftpb::MessageType::MsgReadIndexResp);
        reservation.send(vec![RaftWireMessage::encode(&reply).unwrap()]);
        started.notified().await;
        assert!(!worker.task.is_finished());
        release.notify_one();
        worker.task.await.unwrap();
        assert_eq!(worker.drained.try_recv(), Ok(()));
    }

    #[tokio::test]
    async fn read_reply_shutdown_reports_timeout_and_unexpected_worker_exit() {
        let diagnostics = Arc::new(GridDriveDiagnostics::default());
        let (shutdown, stop) = watch::channel(false);
        let sink = Arc::new(InMemoryRaftMessageSink::default());
        let (queue, mut worker) =
            spawn_read_transport_worker(sink.clone(), diagnostics.clone(), stop);
        worker.finish(Duration::ZERO, &diagnostics);
        assert!((&mut worker.task).await.unwrap_err().is_cancelled());
        assert!(queue.is_closed());
        assert!(diagnostics
            .snapshot()
            .last_error
            .unwrap()
            .contains("shutdown drain timed out"));

        let (_, mut worker) =
            spawn_read_transport_worker(sink, diagnostics.clone(), shutdown.subscribe());
        worker.task.abort();
        assert!((&mut worker.task).await.unwrap_err().is_cancelled());
        worker.finish(Duration::ZERO, &diagnostics);
        assert!(diagnostics
            .snapshot()
            .last_error
            .unwrap()
            .contains("worker stopped before draining"));
    }

    #[tokio::test(start_paused = true)]
    async fn read_control_http_ack_finishes_after_handoff_before_peer_delivery() {
        use raft::eraftpb::MessageType;

        let fixture = CoalescedReadFixture::new();
        let owner = &fixture.nodes[&2];
        let (pending, outbound) = owner.begin_read_index().unwrap();
        let [forwarded]: [RaftWireMessage; 1] = outbound.try_into().unwrap();
        let request =
            ClusterOpaqueMessage::new("follower-2", "local", forwarded.term, &forwarded.payload);
        let mut leader = fixture.leader_handler(Arc::new(FailingRaftMessageSink));
        let (leader_queue, mut queued_at_leader) = mpsc::channel(1);
        leader.read_transport = leader_queue.clone();

        let full = leader_queue.try_reserve().unwrap();
        let refused = leader
            .handle(ClusterRoute::RaftAppend, request.clone())
            .await
            .unwrap_err();
        assert!(refused.to_string().contains("cannot admit a batch"));
        drop(full);

        let accepted = leader.handle(ClusterRoute::RaftAppend, request).await;
        assert!(
            accepted.is_ok(),
            "forwarded read must ack without waiting for heartbeat delivery"
        );
        let heartbeats = queued_at_leader.try_recv().unwrap();
        assert_eq!(heartbeats.len(), 2);
        assert!(heartbeats.iter().all(|message| {
            message.decode().unwrap().get_msg_type() == MessageType::MsgHeartbeat
        }));
        let heartbeat = heartbeats
            .into_iter()
            .find(|message| message.to == 2)
            .unwrap();
        let mut ordinary_heartbeat = heartbeat.decode().unwrap();
        ordinary_heartbeat.context.clear();
        let ordinary_heartbeat = RaftWireMessage::encode(&ordinary_heartbeat).unwrap();

        let mut follower = test_raft_handler(BTreeMap::from([(
            1,
            RaftPeer {
                node_id: ClusterNodeId::from("leader"),
                endpoint: String::new(),
            },
        )]));
        follower.raft_node_id = 2;
        follower.raft = Arc::clone(owner);
        follower.message_sink = Arc::new(FailingRaftMessageSink);
        let (follower_queue, mut queued_at_follower) = mpsc::channel(1);
        follower.read_transport = follower_queue.clone();

        let accepted = follower
            .handle(
                ClusterRoute::RaftAppend,
                ClusterOpaqueMessage::new("leader", "local", heartbeat.term, heartbeat.payload),
            )
            .await
            .unwrap();
        assert!(accepted.application.is_none());
        let [heartbeat_ack]: [RaftWireMessage; 1] =
            queued_at_follower.try_recv().unwrap().try_into().unwrap();
        assert_eq!(
            heartbeat_ack.decode().unwrap().get_msg_type(),
            MessageType::MsgHeartbeatResponse,
        );
        leader
            .handle(
                ClusterRoute::RaftAppend,
                ClusterOpaqueMessage::new(
                    "follower-2",
                    "local",
                    heartbeat_ack.term,
                    heartbeat_ack.payload,
                ),
            )
            .await
            .unwrap();
        let [reply]: [RaftWireMessage; 1] =
            queued_at_leader.try_recv().unwrap().try_into().unwrap();
        assert!(owner.step(reply).unwrap().is_empty());
        tokio::time::timeout(Duration::from_millis(100), pending.complete())
            .await
            .unwrap()
            .unwrap()
            .with_snapshot(|snapshot, index| assert!(snapshot.applied_index >= index.get()))
            .unwrap();

        let sink = Arc::new(InMemoryRaftMessageSink::default());
        follower.message_sink = sink.clone();
        let full = follower_queue.try_reserve().unwrap();
        follower
            .handle(
                ClusterRoute::RaftAppend,
                ClusterOpaqueMessage::new(
                    "leader",
                    "local",
                    ordinary_heartbeat.term,
                    ordinary_heartbeat.payload,
                ),
            )
            .await
            .unwrap();
        assert_eq!(sink.messages().len(), 1);
        assert!(queued_at_follower.try_recv().is_err());
        drop(full);
    }

    fn test_snapshot_wire_message(to: u64) -> RaftWireMessage {
        let mut snapshot = raft::eraftpb::Message {
            from: 1,
            to,
            term: 1,
            ..Default::default()
        };
        snapshot.set_msg_type(raft::eraftpb::MessageType::MsgSnapshot);
        RaftWireMessage::encode(&snapshot).unwrap()
    }

    fn test_raft_handler(peers: BTreeMap<u64, RaftPeer>) -> RaftClusterMessageHandler {
        let node_id = ClusterNodeId::from("local");
        RaftClusterMessageHandler {
            raft_node_id: raft_node_id(&node_id),
            node_id,
            raft: test_raft_runtime(),
            message_sink: Arc::new(InMemoryRaftMessageSink::default()),
            read_transport: mpsc::channel(1).0,
            raft_peers: Arc::new(RwLock::new(peers)),
            drive_diagnostics: Arc::new(GridDriveDiagnostics::default()),
            test_snapshot_handler_delay: None,
            value_replica: Arc::new(OnceLock::new()),
            owner_service: OwnerService::default(),
            draining: Arc::new(AtomicBool::new(false)),
        }
    }

    #[test]
    fn test_snapshot_handler_delay_is_inert_by_default_and_bounded() {
        assert_eq!(parse_test_snapshot_handler_delay(None).unwrap(), None);
        assert_eq!(
            parse_test_snapshot_handler_delay(Some("1")).unwrap(),
            Some(Duration::from_millis(1))
        );
        assert_eq!(
            parse_test_snapshot_handler_delay(Some("60000")).unwrap(),
            Some(Duration::from_secs(60))
        );
        for invalid in ["", "0", "60001", "not-a-number"] {
            let error = parse_test_snapshot_handler_delay(Some(invalid)).unwrap_err();
            assert!(
                error
                    .to_string()
                    .contains(TEST_RAFT_SNAPSHOT_HANDLER_DELAY_MS_ENV),
                "invalid delay must name the explicit test seam: {error}"
            );
        }

        let loopback = "127.0.0.1:7000".parse().unwrap();
        let non_loopback = "10.0.0.1:7000".parse().unwrap();
        let delay = Some(Duration::from_secs(30));
        assert_eq!(
            validate_test_snapshot_handler_delay_scope(None, false, non_loopback).unwrap(),
            None,
            "the absent seam must remain inert in ordinary deployments"
        );
        assert_eq!(
            validate_test_snapshot_handler_delay_scope(delay, true, loopback).unwrap(),
            delay
        );
        for (claimed, address) in [(false, loopback), (true, non_loopback)] {
            let error =
                validate_test_snapshot_handler_delay_scope(delay, claimed, address).unwrap_err();
            assert!(error.to_string().contains(DAEMON_PROCESS_E2E_ENV));
            assert!(error.to_string().contains("loopback"));
        }

        for enabled in ["1", "true", "TRUE", "yes", "YeS", "  true  "] {
            assert!(
                truthy_env_value(enabled),
                "process-E2E alias {enabled:?} must enable the guarded seam"
            );
        }
        for disabled in ["", "0", "false", "no", "enabled"] {
            assert!(
                !truthy_env_value(disabled),
                "unexpected process-E2E value {disabled:?} must stay inert"
            );
        }
    }

    #[test]
    fn only_explicit_transient_failures_are_retryable_during_local_admission() {
        let forwarded_apply = CacheError::Backend(format!(
            "raft metadata command member-upsert:member-a:2 {FORWARDED_APPLY_TIMEOUT_MARKER}"
        ));
        assert!(is_retryable_member_admission_error(&forwarded_apply));

        let election = CacheError::Backend(ELECTION_IN_PROGRESS_MARKER.to_owned());
        assert!(is_retryable_member_admission_error(&election));

        let permanent = CacheError::Backend("stale cluster generation".to_owned());
        assert!(!is_retryable_member_admission_error(&permanent));
    }

    #[test]
    fn snapshot_single_flight_reservation_is_clone_shared_and_releases_on_error_or_cancel() {
        let diagnostics = Arc::new(GridDriveDiagnostics::default());
        let feedback = SnapshotDeliveryFeedback::new(test_raft_runtime(), Arc::clone(&diagnostics));
        let clone = feedback.clone();

        let canceled = feedback.try_reserve(2).unwrap();
        let duplicate = clone.try_reserve(2).unwrap_err();
        assert!(duplicate.to_string().contains("already in flight"));
        assert!(duplicate.to_string().contains("coalesced"));
        let active = diagnostics.snapshot();
        assert_eq!(active.snapshot_send_attempts, 1);
        assert_eq!(active.snapshot_sends_in_flight, 1);
        assert_eq!(active.snapshot_send_failures, 0);

        drop(canceled);
        let after_cancel = diagnostics.snapshot();
        assert_eq!(after_cancel.snapshot_sends_in_flight, 0);
        assert_eq!(after_cancel.snapshot_send_failures, 1);

        let failed = clone.try_reserve(2).unwrap();
        failed.finish(false);
        let after_error = diagnostics.snapshot();
        assert_eq!(after_error.snapshot_send_attempts, 2);
        assert_eq!(after_error.snapshot_sends_in_flight, 0);
        assert_eq!(after_error.snapshot_send_failures, 2);
    }

    #[test]
    fn snapshot_release_frees_peer_before_report_can_trigger_reentrant_retry() {
        let diagnostics = Arc::new(GridDriveDiagnostics::default());
        let feedback = SnapshotDeliveryFeedback::new(test_raft_runtime(), Arc::clone(&diagnostics));
        let mut first = feedback.try_reserve(2).unwrap();
        let mut retry = None;

        first.release_with_report(false, |feedback, peer_id, delivered| {
            assert_eq!(diagnostics.snapshot().snapshot_sends_in_flight, 0);
            retry = Some(
                feedback
                    .try_reserve(peer_id)
                    .expect("report-triggered retry must see the released peer reservation"),
            );
            feedback
                .raft
                .report_snapshot_delivery_deferred(peer_id, delivered);
        });

        assert_eq!(diagnostics.snapshot().snapshot_sends_in_flight, 1);
        retry
            .expect("report hook must create one bounded retry")
            .finish(false);
        assert_eq!(diagnostics.snapshot().snapshot_sends_in_flight, 0);
    }

    #[test]
    fn snapshot_send_authority_requires_same_term_leader_role() {
        let mut state = test_raft_runtime().snapshot();
        state.term = 7;
        state.role = RaftRuntimeRole::Leader;
        assert!(snapshot_send_authority_is_valid(&state, 7));

        state.term = 8;
        assert!(!snapshot_send_authority_is_valid(&state, 7));
        state.term = 7;
        for role in [RaftRuntimeRole::Follower, RaftRuntimeRole::Candidate] {
            state.role = role;
            assert!(!snapshot_send_authority_is_valid(&state, 7));
        }
    }

    #[tokio::test]
    async fn term_mismatch_cancels_snapshot_send_and_releases_without_http_success() {
        let raft = test_raft_runtime();
        let local_term = raft.snapshot().term;
        let peers = BTreeMap::from([(
            2,
            RaftPeer {
                node_id: ClusterNodeId::from("peer"),
                endpoint: "127.0.0.1:9".to_owned(),
            },
        )]);
        let diagnostics = Arc::new(GridDriveDiagnostics::default());
        let sink = HttpRaftMessageSink::new(
            ClusterNodeId::from("local"),
            1,
            Arc::new(RwLock::new(peers)),
            ClusterRouteAuth::missing_provider().acknowledge_insecure_trust_boundary(true),
            &test_member_config("127.0.0.1:7000"),
        )
        .unwrap()
        .with_snapshot_feedback(Arc::clone(&raft), Arc::clone(&diagnostics));
        let mut snapshot = raft::eraftpb::Message {
            from: 1,
            to: 2,
            term: local_term.saturating_add(1),
            ..Default::default()
        };
        snapshot.set_msg_type(raft::eraftpb::MessageType::MsgSnapshot);

        let error = sink
            .send(RaftWireMessage::encode(&snapshot).unwrap())
            .await
            .unwrap_err();
        assert!(error.to_string().contains("lost authority"));
        let observation = diagnostics.snapshot();
        assert_eq!(observation.snapshot_send_attempts, 1);
        assert_eq!(observation.snapshot_send_successes, 0);
        assert_eq!(observation.snapshot_send_failures, 1);
        assert_eq!(observation.snapshot_sends_in_flight, 0);
    }

    #[test]
    fn plaintext_route_is_acknowledged_only_on_loopback_or_staged_boundary() {
        let node_id = ClusterNodeId::from("member-a");
        let mut config = test_member_config("127.0.0.1:7000");
        let auth = cluster_route_auth(&config, &node_id).unwrap();
        assert!(auth.route_enabled(ClusterRoute::RaftAppend));

        config.cluster_addr = "10.0.0.1:7000".parse().unwrap();
        config.tls.acknowledge_insecure = false;
        let auth = cluster_route_auth(&config, &node_id).unwrap();
        assert!(!auth.route_enabled(ClusterRoute::RaftAppend));

        config.tls.acknowledge_insecure = true;
        let auth = cluster_route_auth(&config, &node_id).unwrap();
        assert!(auth.route_enabled(ClusterRoute::RaftAppend));
    }

    #[test]
    fn cluster_auth_rotation_and_token_failures_are_explicit() {
        let dir = unique_test_dir("cluster-auth");
        fs::create_dir_all(&dir).unwrap();
        let current = dir.join("current.token");
        let previous = dir.join("previous.token");
        let node_id = ClusterNodeId::from("member-auth");
        let mut config = test_member_config("127.0.0.1:7000");
        config.cluster_auth.key_id = Some("current".to_owned());
        config.cluster_auth.token_file = Some(current.clone());

        let error = cluster_auth_provider(&config, &node_id).unwrap_err();
        assert!(error
            .to_string()
            .contains("failed to read cluster_auth.token_file"));

        fs::write(&current, "\r\n").unwrap();
        let error = cluster_auth_provider(&config, &node_id).unwrap_err();
        assert!(error.to_string().contains("cluster_auth.token_file"));
        assert!(error.to_string().contains("is empty"));

        fs::write(&current, "current-secret\r\n").unwrap();
        config.cluster_auth.previous_key_id = Some("previous".to_owned());
        let error = cluster_auth_provider(&config, &node_id).unwrap_err();
        assert!(error
            .to_string()
            .contains("cluster_auth.previous requires key_id and readable token_file"));

        config.cluster_auth.previous_token_file = Some(previous.clone());
        fs::write(&previous, "previous-secret\n").unwrap();
        assert!(cluster_auth_provider(&config, &node_id).unwrap().is_some());

        let mut tls_without_auth = test_member_config("127.0.0.1:7000");
        tls_without_auth.tls.enabled = true;
        let error = cluster_route_auth(&tls_without_auth, &node_id).unwrap_err();
        assert!(error.to_string().contains("requires [cluster_auth]"));
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn raft_tls_client_rejects_missing_and_unreadable_ca() {
        let dir = unique_test_dir("raft-client-ca");
        fs::create_dir_all(&dir).unwrap();
        let mut config = test_member_config("127.0.0.1:7000");
        config.tls.enabled = true;

        let error = raft_http_client(&config).unwrap_err();
        assert!(error.to_string().contains("tls.enabled requires ca_path"));

        let missing = dir.join("missing-ca.pem");
        config.tls.ca_path = Some(missing);
        let error = raft_http_client(&config).unwrap_err();
        assert!(error.to_string().contains("failed to read cluster TLS CA"));

        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn persisted_identity_rejects_wrong_cluster_hash_and_malformed_files() {
        let node_id = ClusterNodeId::from("member-identity");
        let raft_id = raft_node_id(&node_id);
        let error = PersistedNodeIdentity {
            format_version: NODE_IDENTITY_FORMAT_VERSION,
            cluster: "other-cluster".to_owned(),
            node_id: node_id.to_string(),
            raft_node_id: raft_id,
        }
        .into_member_identity()
        .unwrap_err();
        assert!(error
            .to_string()
            .contains("belongs to cluster other-cluster"));

        let error = PersistedNodeIdentity {
            format_version: NODE_IDENTITY_FORMAT_VERSION,
            cluster: DEFAULT_CLUSTER_NAME.to_owned(),
            node_id: node_id.to_string(),
            raft_node_id: raft_id.saturating_add(1),
        }
        .into_member_identity()
        .unwrap_err();
        assert!(error.to_string().contains("does not match node_id"));

        let dir = unique_test_dir("identity-errors");
        fs::create_dir_all(&dir).unwrap();
        let missing = dir.join("missing.json");
        let error = read_persisted_node_identity(&missing).unwrap_err();
        assert!(error.to_string().contains("failed to read node identity"));

        let malformed = dir.join("malformed.json");
        fs::write(&malformed, "{").unwrap();
        let error = read_persisted_node_identity(&malformed).unwrap_err();
        assert!(error.to_string().contains("failed to parse node identity"));

        let storage_file = dir.join("storage-is-a-file");
        fs::write(&storage_file, "occupied").unwrap();
        let error = resolve_member_identity(&test_member_config("127.0.0.1:7000"), &storage_file)
            .unwrap_err();
        assert!(error
            .to_string()
            .contains("failed to create member storage directory"));

        let missing_parent = dir.join("missing-parent").join(NODE_IDENTITY_FILE);
        let error = write_node_identity_create_once(&missing_parent, "{}").unwrap_err();
        assert!(error
            .to_string()
            .contains("failed to write temporary node identity"));
        let _ = fs::remove_dir_all(dir);
    }

    #[tokio::test(start_paused = true)]
    async fn leader_wait_timeout_is_bounded_and_contextual() {
        let dir = unique_test_dir("leader-timeout");
        let raft = Arc::new(
            RaftMetadataRuntime::sled_with_config(
                RaftMetadataRuntimeConfig::try_joining(DEFAULT_CLUSTER_NAME, 2, [1]).unwrap(),
                &dir,
            )
            .unwrap(),
        );

        let error = wait_for_raft_leader(&raft).await.unwrap_err();

        assert!(error
            .to_string()
            .contains("timed out waiting for networked raft leader"));
        let _ = fs::remove_dir_all(dir);
    }

    #[test]
    fn immediate_poll_and_dedicated_runtime_lifecycle_cover_both_outcomes() {
        assert_eq!(poll_immediate(std::future::ready(7)).unwrap(), 7);
        let error = poll_immediate(std::future::pending::<()>()).unwrap_err();
        assert!(error.to_string().contains("unexpectedly yielded"));

        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        let runtime = DedicatedGridRuntime::new(runtime);
        assert_eq!(runtime.block_on(async { 11 }), 11);
        let (tx, rx) = std::sync::mpsc::channel();
        runtime.spawn(async move {
            tx.send(13).unwrap();
        });
        runtime.block_on(async { tokio::task::yield_now().await });
        assert_eq!(rx.recv_timeout(Duration::from_secs(1)).unwrap(), 13);
        drop(runtime);
    }

    #[tokio::test]
    async fn dedicated_runtime_can_be_dropped_inside_tokio() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        drop(DedicatedGridRuntime::new(runtime));
    }

    #[tokio::test]
    async fn dedicated_runtime_can_block_from_a_tokio_caller() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        let runtime = DedicatedGridRuntime::new(runtime);

        assert_eq!(runtime.block_on_from_any_thread(async { 17 }), 17);
    }

    #[test]
    fn drain_readiness_accepts_applied_removal_or_safe_remote_quorum() {
        assert!(!local_voter_drain_ready(&[1, 2, 3], 2, true, 2));
        assert!(local_voter_drain_ready(&[1, 2, 3], 2, false, 2));
        assert!(!local_voter_drain_ready(&[1, 2], 2, false, 1));
        assert!(!local_voter_drain_ready(
            &[1, 2, 3, 4, 5, 6, 7],
            7,
            false,
            3,
        ));
        assert!(local_voter_drain_ready(&[1, 2, 3, 4, 5, 6, 7], 7, false, 4,));
        assert!(local_voter_drain_ready(&[1, 3], 2, true, 0));
        assert!(local_voter_drain_ready(&[2], 2, true, 0));
    }

    #[test]
    fn voter_identity_comes_from_committed_members_when_peer_map_is_incomplete() {
        let node_id = ClusterNodeId::from("member-restarted");
        let member = ClusterMember {
            node_id: node_id.clone(),
            generation: ClusterGeneration::new(1),
            role: ClusterRole::Member,
            epoch: ClusterEpoch::new(1),
            endpoints: ClusterEndpoints::new(),
            metadata: BTreeMap::new(),
        };

        assert_eq!(
            raft_voter_node_id(raft_node_id(&node_id), &[member], &BTreeMap::new()),
            Some(node_id)
        );
    }

    #[test]
    fn f1c_drain_uses_the_transport_address_for_the_live_node() {
        let node = ClusterNodeId::from("candidate");
        let id = raft_node_id(&node);
        let endpoint = "127.0.0.1:7002";
        let peers = BTreeMap::from([(
            id,
            RaftPeer {
                node_id: node.clone(),
                endpoint: endpoint.to_owned(),
            },
        )]);
        let generation = ClusterGeneration::new(1);
        let live = BTreeMap::from([(
            node.clone(),
            DrainPeerObservation::Live {
                generation,
                ineligible: false,
            },
        )]);
        assert_eq!(
            drain_transfer_candidates(Some(BTreeMap::new()), &peers)[&id].liveness,
            RaftDrainLiveness::Unknown
        );
        assert!(drain_transfer_candidates(Some(live.clone()), &BTreeMap::new()).is_empty());
        assert_eq!(
            drain_transfer_candidates(Some(live), &peers),
            BTreeMap::from([(
                id,
                RaftDrainCandidate {
                    node_id: node,
                    endpoint: endpoint.to_owned(),
                    liveness: RaftDrainLiveness::Live(generation),
                },
            )])
        );
    }

    #[test]
    fn lightweight_handles_and_diagnostics_expose_failure_state() {
        let control_plane = Arc::new(RaftStyleMetadataControlPlane::new(DEFAULT_CLUSTER_NAME));
        let handle = InProcessGridHandle::new(control_plane, None);
        handle.begin_drain();
        assert_eq!(
            handle.reachability(&ClusterNodeId::from("unknown")),
            Reachability::Unreachable
        );
        assert!(format!("{handle:?}").contains("InProcessGridHandle"));

        let diagnostics = GridDriveDiagnostics::default();
        diagnostics.record_drive_error("drive failed".to_owned());
        let snapshot = diagnostics.snapshot();
        assert_eq!(snapshot.drive_errors, 1);
        assert_eq!(snapshot.last_error.as_deref(), Some("drive failed"));

        let handler = test_raft_handler(BTreeMap::new());
        assert_eq!(
            handler.resolve_wire_sender("local").unwrap(),
            handler.raft_node_id
        );
        assert!(format!("{handler:?}").contains("RaftClusterMessageHandler"));
    }

    #[tokio::test]
    async fn plan027_b33c_transport_refuses_redirects() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let requests = Arc::new(Mutex::new(Vec::new()));
        let status = Arc::new(std::sync::atomic::AtomicU16::new(200));
        let app = Router::new().route(
            DEFAULT_REPLICATION_PATH,
            axum::routing::any({
                let requests = requests.clone();
                let status = status.clone();
                move |axum::extract::ConnectInfo(peer): axum::extract::ConnectInfo<
                    std::net::SocketAddr,
                >,
                      version: axum::http::Version,
                      method: axum::http::Method,
                      headers: axum::http::HeaderMap,
                      body: axum::body::Bytes| async move {
                    requests.lock().unwrap().push((peer, version, method));
                    let mut ack = ClusterMessageAck::new(ClusterRoute::Replicate, "peer", 0);
                    if let Ok(wire) = serde_json::from_slice::<ClusterOpaqueMessage>(&body) {
                        assert_eq!(headers[HYDRACACHE_NODE_KEY_ID_HEADER], "key");
                        assert_eq!(headers[HYDRACACHE_NODE_TOKEN_HEADER], "token");
                        let payload = wire.decode_payload().unwrap();
                        let call: OwnerCall = serde_json::from_slice(&payload).unwrap();
                        ack.payload_len = payload.len();
                        ack.application = Some(serde_json::json!({
                            "fingerprint": crate::imap_value_journal::hash(&call),
                            "outcome": {"Ok": hydracache_client_protocol::ClientResponse::Stored},
                        }));
                    }
                    (
                        StatusCode::from_u16(status.load(Ordering::Relaxed)).unwrap(),
                        [(axum::http::header::LOCATION, DEFAULT_REPLICATION_PATH)],
                        axum::Json(ack),
                    )
                }
            }),
        );
        let server = tokio::spawn(async move {
            axum::serve(
                listener,
                app.into_make_service_with_connect_info::<std::net::SocketAddr>(),
            )
            .await
            .unwrap()
        });
        let local = ClusterNodeId::from("local");
        let target = ClusterNodeId::from("peer");
        let call = sample_owner_put(&local, &target);
        let sink = test_owner_sink(local, target, address.to_string());
        // Sequential ordinary calls share a pool and consume the full ACK.
        for _ in 0..4 {
            let reply = sink.call_owner(&call, None).await.unwrap();
            assert_eq!(
                reply.outcome,
                Ok(hydracache_client_protocol::ClientResponse::Stored)
            );
        }
        {
            let rows = requests.lock().unwrap();
            assert_eq!(rows.len(), 4);
            let peers = rows
                .iter()
                .map(|(peer, _, _)| peer)
                .collect::<BTreeSet<_>>();
            assert_eq!(peers.len(), 1);
            eprintln!(
                "OwnerCall: {} calls across {} connection",
                rows.len(),
                peers.len()
            );
            assert!(rows.iter().all(|(_, version, method)| *version
                == axum::http::Version::HTTP_11
                && *method == axum::http::Method::POST));
        }
        // The JSON on each 3xx is an otherwise valid ACK.
        for code in [301, 302, 303, 307, 308] {
            status.store(code, Ordering::Relaxed);
            let before = requests.lock().unwrap().len();
            assert!(sink.call_owner(&call, None).await.is_err(), "HTTP {code}");
            assert_eq!(requests.lock().unwrap().len() - before, 1, "HTTP {code}");
        }
        status.store(200, Ordering::Relaxed);
        tokio::time::pause();
        let before = requests.lock().unwrap().len();
        for elapsed in [5, 6] {
            let deadline = tokio::time::Instant::now() + std::time::Duration::from_millis(5);
            let reply = BEFORE_VALUE_HTTP_SEND
                .scope(
                    std::time::Duration::from_millis(elapsed),
                    sink.call_owner(&call, Some(deadline)),
                )
                .await;
            assert!(
                matches!(reply, Err(OwnerCallError::DeadlineBeforeSend)),
                "elapsed={elapsed}"
            );
        }
        tokio::time::resume();
        // A subsequent call acts as a barrier on the reused connection.
        assert!(sink.call_owner(&call, None).await.is_ok());
        assert_eq!(requests.lock().unwrap().len(), before + 1);
        server.abort();
    }

    fn sample_owner_put(local: &ClusterNodeId, target: &ClusterNodeId) -> OwnerCall {
        use hydracache_client_protocol::{ClientRequest, ClientRequestEnvelope};
        serde_json::from_value(serde_json::json!({
            "version": 1,
            "target": {"node": target, "generation": 1},
            "epoch": 1,
            "source": {"node": local, "generation": 1},
            "partition": 0,
            "principal": "test",
            "tenant": "test",
            "expires_at_ms": u64::MAX,
            "envelope": ClientRequestEnvelope::new("transport", ClientRequest::Put {
                ns: serde_json::from_value(serde_json::json!("test")).unwrap(),
                key: serde_json::from_value(serde_json::json!({"segments": ["test"]})).unwrap(),
                value: vec![1], ttl_ms: None, dimensions: vec![],
            }),
        }))
        .unwrap()
    }

    pub(crate) fn test_owner_sink(
        local: ClusterNodeId,
        target: ClusterNodeId,
        endpoint: String,
    ) -> impl ReplicaTransport {
        HttpRaftMessageSink::new(
            local.clone(),
            raft_node_id(&local),
            Arc::new(RwLock::new(BTreeMap::from([(
                raft_node_id(&target),
                RaftPeer {
                    node_id: target,
                    endpoint,
                },
            )]))),
            ClusterRouteAuth::secure(
                Arc::new(StaticNodeIdentityProvider::new(local, "key", "token")),
                Arc::new(AllowAllAuthorizer),
            ),
            &test_member_config("127.0.0.1:7000"),
        )
        .unwrap()
    }

    #[tokio::test(start_paused = true)]
    async fn plan027_b33c_http_deadline_after_request_preparation() {
        let local = ClusterNodeId::from("local");
        let target = ClusterNodeId::from("peer");
        let call = sample_owner_put(&local, &target);
        // An invalid URL makes the send path observable without using a socket.
        let sink = test_owner_sink(local, target, "[invalid".into());
        for (elapsed, expired) in [(4, false), (5, true), (6, true)] {
            let now = tokio::time::Instant::now();
            let deadline = now + std::time::Duration::from_millis(5);
            let reply = BEFORE_VALUE_HTTP_SEND
                .scope(
                    std::time::Duration::from_millis(elapsed),
                    sink.call_owner(&call, Some(deadline)),
                )
                .await;
            let error = reply.unwrap_err();
            assert!(
                if expired {
                    matches!(error, OwnerCallError::DeadlineBeforeSend)
                } else {
                    matches!(error, OwnerCallError::Transport(CacheError::Backend(_)))
                },
                "elapsed={elapsed}, error={error:?}"
            );
        }
    }

    #[tokio::test]
    async fn http_raft_sink_fails_loud_for_missing_peer_and_bad_headers() {
        let local = ClusterNodeId::from("local");
        let local_raft_id = raft_node_id(&local);
        let config = test_member_config("127.0.0.1:7000");
        let sink = HttpRaftMessageSink::new(
            local.clone(),
            local_raft_id,
            Arc::new(RwLock::new(BTreeMap::new())),
            ClusterRouteAuth::missing_provider().acknowledge_insecure_trust_boundary(true),
            &config,
        )
        .unwrap();
        let local_message = RaftWireMessage {
            from: local_raft_id,
            to: local_raft_id,
            term: 1,
            payload: Vec::new(),
        };
        sink.send(local_message).await.unwrap();
        assert_eq!(sink.node_id_for(local_raft_id), "local");
        assert_eq!(sink.node_id_for(99), "99");

        let error = sink
            .send(RaftWireMessage {
                from: local_raft_id,
                to: 99,
                term: 1,
                payload: Vec::new(),
            })
            .await
            .unwrap_err();
        assert!(error
            .to_string()
            .contains("no HTTP raft peer endpoint for raft node 99"));

        let bad_auth = ClusterRouteAuth::secure(
            Arc::new(StaticNodeIdentityProvider::new(local, "key", "bad\nvalue")),
            Arc::new(AllowAllAuthorizer),
        );
        let bad_sink = HttpRaftMessageSink::new(
            ClusterNodeId::from("local"),
            local_raft_id,
            Arc::new(RwLock::new(BTreeMap::new())),
            bad_auth,
            &config,
        )
        .unwrap();
        let error = bad_sink.authenticated_headers().unwrap_err();
        assert!(error
            .to_string()
            .contains("failed to apply cluster auth headers"));
    }

    #[tokio::test]
    async fn http_raft_sink_rejects_oversized_json_before_connecting() {
        let local = ClusterNodeId::from("local");
        let local_raft_id = raft_node_id(&local);
        let peers = BTreeMap::from([(
            2,
            RaftPeer {
                node_id: ClusterNodeId::from("unreachable-peer"),
                endpoint: "127.0.0.1:9".to_owned(),
            },
        )]);
        let sink = HttpRaftMessageSink::new(
            local,
            local_raft_id,
            Arc::new(RwLock::new(peers)),
            ClusterRouteAuth::missing_provider().acknowledge_insecure_trust_boundary(true),
            &test_member_config("127.0.0.1:7000"),
        )
        .unwrap();

        let error = sink
            .send(RaftWireMessage {
                from: local_raft_id,
                to: 2,
                term: 1,
                payload: vec![0_u8; MAX_CLUSTER_MESSAGE_HTTP_BODY_BYTES],
            })
            .await
            .unwrap_err();

        assert!(error.to_string().contains("exceeding transport body limit"));
        assert!(!error.to_string().contains("failed to send raft message"));
    }

    #[test]
    fn topology_and_identity_paths_fail_loud_on_invalid_inputs() {
        assert_eq!(valid_raft_endpoint("  "), None);
        assert_eq!(valid_raft_endpoint("0.0.0.0:7000"), None);
        assert_eq!(valid_raft_endpoint("127.0.0.1:0"), None);

        let mut peers = BTreeMap::new();
        insert_raft_peer(
            &mut peers,
            7,
            ClusterNodeId::from("member-a"),
            "127.0.0.1:7000".to_owned(),
        )
        .unwrap();
        insert_raft_peer(
            &mut peers,
            7,
            ClusterNodeId::from("member-a"),
            "127.0.0.1:7000".to_owned(),
        )
        .unwrap();
        assert_eq!(peers.len(), 1);

        let root = Path::new(std::path::MAIN_SEPARATOR_STR);
        assert!(root.parent().is_none());
        let error = write_node_identity_create_once(root, "{}").unwrap_err();
        assert!(error.to_string().contains("has no parent directory"));
    }

    struct PanicRaftMessageSink;

    #[async_trait::async_trait]
    impl RaftMessageSink for PanicRaftMessageSink {
        async fn send(&self, _message: RaftWireMessage) -> CacheResult<()> {
            panic!("intentional send-task panic")
        }
    }

    #[tokio::test]
    async fn send_task_panic_is_reported_in_diagnostics() {
        let sink: Arc<dyn RaftMessageSink> = Arc::new(PanicRaftMessageSink);
        let diagnostics = GridDriveDiagnostics::default();
        let error = send_raft_messages_with_diagnostics(
            &sink,
            vec![test_snapshot_wire_message(2)],
            Some(&diagnostics),
        )
        .await
        .unwrap_err();

        assert!(error.to_string().contains("raft send task failed"));
        let snapshot = diagnostics.snapshot();
        assert_eq!(snapshot.send_failures, 1);
        assert_eq!(snapshot.snapshot_sender_tasks_current, 0);
        assert_eq!(snapshot.snapshot_sender_tasks_high_water, 1);
        assert!(snapshot
            .last_error
            .as_deref()
            .is_some_and(|error| error.contains("intentional send-task panic")));
    }

    #[test]
    fn seed_hash_collision_fails_loud_at_topology_build() {
        let mut peers = BTreeMap::new();
        insert_raft_peer(
            &mut peers,
            42,
            ClusterNodeId::from("member-a"),
            "127.0.0.1:7000".to_owned(),
        )
        .unwrap();

        let error = insert_raft_peer(
            &mut peers,
            42,
            ClusterNodeId::from("member-b"),
            "127.0.0.1:7001".to_owned(),
        )
        .unwrap_err();

        assert!(
            error.to_string().contains("raft node id collision"),
            "collision should fail loud: {error}"
        );
    }

    proptest! {
        #[test]
        fn wire_id_mapping_is_consistent_across_sink_and_handler(
            wire_from in "[0-9A-Za-z:_|-]{1,24}"
        ) {
            prop_assume!(wire_from != "local");
            let peer_node_id = ClusterNodeId::from(wire_from.clone());
            let peer_raft_id = raft_node_id(&peer_node_id);
            let handler = test_raft_handler(BTreeMap::from([(
                peer_raft_id,
                RaftPeer {
                    node_id: peer_node_id,
                    endpoint: "127.0.0.1:7001".to_owned(),
                },
            )]));

            prop_assert_eq!(
                handler.resolve_wire_sender(&wire_from).unwrap(),
                peer_raft_id
            );
        }
    }

    #[test]
    fn wire_id_mapping_fails_loud_for_unknown_sender() {
        let handler = test_raft_handler(BTreeMap::new());

        let error = handler.resolve_wire_sender("42").unwrap_err();

        assert!(
            error.to_string().contains("unknown raft wire sender 42"),
            "unknown sender should fail loud: {error}"
        );
    }

    #[test]
    fn http_raft_sink_attaches_cluster_auth_headers() {
        let node_id = ClusterNodeId::from("member-a");
        let auth = ClusterRouteAuth::secure(
            Arc::new(StaticNodeIdentityProvider::new(
                node_id.clone(),
                "k1",
                "secret",
            )),
            Arc::new(AllowAllAuthorizer),
        );
        let config = test_member_config("127.0.0.1:7000");
        let sink = HttpRaftMessageSink::new(
            node_id,
            1,
            Arc::new(RwLock::new(BTreeMap::new())),
            auth,
            &config,
        )
        .unwrap();

        let headers = sink.authenticated_headers().unwrap();

        assert_eq!(headers[HYDRACACHE_NODE_KEY_ID_HEADER], "k1");
        assert_eq!(headers[HYDRACACHE_NODE_TOKEN_HEADER], "secret");
    }

    #[tokio::test]
    async fn http_raft_sink_times_out_when_peer_accepts_without_reply() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let peer_addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (_stream, _addr) = listener.accept().await.unwrap();
            tokio::time::sleep(RAFT_HTTP_REQUEST_TIMEOUT + Duration::from_secs(2)).await;
        });
        let mut peers = BTreeMap::new();
        peers.insert(
            2,
            RaftPeer {
                node_id: ClusterNodeId::from("peer"),
                endpoint: peer_addr.to_string(),
            },
        );
        let sink = HttpRaftMessageSink::new(
            ClusterNodeId::from("local"),
            1,
            Arc::new(RwLock::new(peers)),
            ClusterRouteAuth::missing_provider().acknowledge_insecure_trust_boundary(true),
            &test_member_config("127.0.0.1:7000"),
        )
        .unwrap();
        let message = RaftWireMessage {
            from: 1,
            to: 2,
            term: 1,
            payload: Vec::new(),
        };

        let result =
            tokio::time::timeout(RAFT_HTTP_REQUEST_TIMEOUT + Duration::from_secs(1), async {
                sink.send(message).await
            })
            .await;

        server.abort();
        let error = result
            .expect("raft send should use the bounded HTTP client timeout")
            .expect_err("silent peer should time out");
        assert!(
            error.to_string().contains("failed to send raft message"),
            "timeout should be reported as a raft send failure: {error}"
        );
    }

    #[tokio::test]
    async fn snapshot_http_timeout_reports_failure_and_releases_inflight_feedback() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let peer_addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (_stream, _addr) = listener.accept().await.unwrap();
            tokio::time::sleep(RAFT_HTTP_REQUEST_TIMEOUT + Duration::from_secs(2)).await;
        });
        let peers = BTreeMap::from([(
            2,
            RaftPeer {
                node_id: ClusterNodeId::from("peer"),
                endpoint: peer_addr.to_string(),
            },
        )]);
        let diagnostics = Arc::new(GridDriveDiagnostics::default());
        let raft = test_raft_runtime();
        let sink = HttpRaftMessageSink::new(
            ClusterNodeId::from("local"),
            1,
            Arc::new(RwLock::new(peers)),
            ClusterRouteAuth::missing_provider().acknowledge_insecure_trust_boundary(true),
            &test_member_config("127.0.0.1:7000"),
        )
        .unwrap()
        .with_snapshot_feedback(raft, Arc::clone(&diagnostics));
        let mut snapshot = raft::eraftpb::Message {
            from: 1,
            to: 2,
            term: 1,
            ..Default::default()
        };
        snapshot.set_msg_type(raft::eraftpb::MessageType::MsgSnapshot);
        let message = RaftWireMessage::encode(&snapshot).unwrap();

        let send = tokio::spawn(async move { sink.send(message).await });
        tokio::time::timeout(Duration::from_secs(1), async {
            loop {
                if diagnostics.snapshot().snapshot_sends_in_flight == 1 {
                    break;
                }
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("snapshot request should become observable while awaiting its HTTP outcome");

        let error = send
            .await
            .expect("snapshot send task should not panic")
            .expect_err("silent snapshot receiver should time out");
        server.abort();
        assert!(error.to_string().contains("failed to send raft message"));
        let snapshot = diagnostics.snapshot();
        assert_eq!(snapshot.snapshot_send_attempts, 1);
        assert_eq!(snapshot.snapshot_send_successes, 0);
        assert_eq!(snapshot.snapshot_send_failures, 1);
        assert_eq!(snapshot.snapshot_sends_in_flight, 0);
    }

    #[tokio::test]
    async fn sink_verifies_peer_against_configured_ca() {
        install_default_rustls_provider();
        let server_tls = write_test_tls_material("sink-ca/server");
        let wrong_tls = write_test_tls_material("sink-ca/wrong");
        let listener = StdTcpListener::bind("127.0.0.1:0").unwrap();
        let peer_addr = listener.local_addr().unwrap();
        listener.set_nonblocking(true).unwrap();
        let rustls_config =
            RustlsConfig::from_pem_file(&server_tls.cert_path, &server_tls.key_path)
                .await
                .unwrap();
        let handle = axum_server::Handle::new();
        let shutdown_handle = handle.clone();
        let server = axum_server::from_tcp_rustls(listener, rustls_config)
            .unwrap()
            .handle(handle)
            .serve(
                Router::new()
                    .route(
                        DEFAULT_RAFT_APPEND_PATH,
                        post(|| async { StatusCode::NO_CONTENT }),
                    )
                    .into_make_service(),
            );
        let server_task = tokio::spawn(async move { server.await.unwrap() });
        let auth = ClusterRouteAuth::missing_provider().acknowledge_insecure_trust_boundary(true);
        let mut peers = BTreeMap::new();
        peers.insert(
            2,
            RaftPeer {
                node_id: ClusterNodeId::from("peer"),
                endpoint: peer_addr.to_string(),
            },
        );
        let mut config = test_member_config("127.0.0.1:7000");
        config.tls = crate::config::TlsConfig {
            enabled: true,
            cert_path: Some(server_tls.cert_path.clone()),
            key_path: Some(server_tls.key_path.clone()),
            ca_path: Some(server_tls.ca_path.clone()),
            acknowledge_insecure: false,
        };
        let sink = HttpRaftMessageSink::new(
            ClusterNodeId::from("local"),
            1,
            Arc::new(RwLock::new(peers)),
            auth,
            &config,
        )
        .unwrap();
        assert_eq!(sink.scheme, "https");

        let message = RaftWireMessage {
            from: 1,
            to: 2,
            term: 1,
            payload: Vec::new(),
        };
        let ok = tokio::time::timeout(Duration::from_secs(3), async {
            loop {
                if sink.send(message.clone()).await.is_ok() {
                    break true;
                }
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
        })
        .await
        .unwrap();
        assert!(ok);

        let mut wrong_config = config;
        wrong_config.tls.ca_path = Some(wrong_tls.ca_path);
        let wrong_sink = HttpRaftMessageSink::new(
            ClusterNodeId::from("local"),
            1,
            sink.peers.clone(),
            ClusterRouteAuth::missing_provider().acknowledge_insecure_trust_boundary(true),
            &wrong_config,
        )
        .unwrap();
        let error = wrong_sink.send(message).await.unwrap_err();
        assert!(
            error.to_string().contains("failed to send raft message"),
            "wrong CA should fail during TLS verification: {error}"
        );

        shutdown_handle.graceful_shutdown(None);
        server_task.await.unwrap();
    }

    struct TestTlsMaterial {
        cert_path: PathBuf,
        key_path: PathBuf,
        ca_path: PathBuf,
    }

    fn write_test_tls_material(name: &str) -> TestTlsMaterial {
        let dir = PathBuf::from(format!("target/test-hydracache-grid-host/unit/{name}"));
        fs::create_dir_all(&dir).unwrap();
        let rcgen::CertifiedKey { cert, signing_key } =
            rcgen::generate_simple_self_signed(["127.0.0.1".to_owned(), "localhost".to_owned()])
                .unwrap();
        let cert_path = dir.join("cert.pem");
        let key_path = dir.join("key.pem");
        let ca_path = dir.join("ca.pem");
        fs::write(&cert_path, cert.pem()).unwrap();
        fs::write(&key_path, signing_key.serialize_pem()).unwrap();
        fs::write(&ca_path, cert.pem()).unwrap();
        TestTlsMaterial {
            cert_path,
            key_path,
            ca_path,
        }
    }

    fn unique_test_dir(name: &str) -> PathBuf {
        let sequence = NODE_IDENTITY_TEMP_SEQ.fetch_add(1, Ordering::Relaxed);
        PathBuf::from(format!(
            "target/test-hydracache-grid-host/unit/{name}-{}-{sequence}",
            std::process::id()
        ))
    }

    fn test_member_config(cluster_addr: &str) -> ServerConfig {
        ServerConfig {
            role: crate::config::ServerRole::Member,
            listen_addr: "127.0.0.1:18080".parse().unwrap(),
            cluster_addr: cluster_addr.parse().unwrap(),
            node_id: None,
            seeds: vec![cluster_addr.to_owned()],
            storage_dir: Some(PathBuf::from("target/test-hydracache-grid-host/unit")),
            drain_timeout_ms: 1_000,
            tls: crate::config::TlsConfig::default(),
            cluster_auth: crate::config::ClusterAuthConfig::default(),
            backup: crate::config::BackupConfig::default(),
            client_api: crate::config::ClientApiConfig::default(),
            admin_api: crate::config::AdminApiConfig::default(),
            ..ServerConfig::default()
        }
    }
}
