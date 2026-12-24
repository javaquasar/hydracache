use std::env;
use std::fs;
use std::net::{IpAddr, SocketAddr};
use std::path::{Path, PathBuf};
use std::time::Duration;

use hydracache::MemoryInstrumentationMode;
use hydracache_client_transport_axum::{ClientIdentity, ClientSurfaceLimits};
use hydracache_redis_compat::{
    RedisAuthConfig, RedisKeyspaceEventConfig, RedisListenerConfig,
    DEFAULT_REDIS_EVENT_SUBSCRIPTIONS_PER_CONNECTION,
    DEFAULT_REDIS_EVENT_SUBSCRIPTION_BYTES_PER_CONNECTION,
};
use serde::{Deserialize, Serialize};
use thiserror::Error;

/// Server role selected at startup.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ServerRole {
    /// Embedded-compatible single-process cache.
    #[default]
    Local,
    /// Cluster member that owns partitions and durable state.
    Member,
    /// Client/near-cache process that connects to members.
    Client,
}

/// Cluster startup mode for a durable member.
///
/// Restarting members keep their stored raft identity and log. The configured
/// mode remains authoritative so a retained late-join volume is re-admitted by
/// the live cluster instead of bootstrapping from a stale removed ConfState.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ClusterStartMode {
    /// Bootstrap a new cluster or bootstrap cohort.
    #[default]
    Bootstrap,
    /// Join an already bootstrapped cluster through seed members.
    Join,
}

/// TLS startup policy.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct TlsConfig {
    /// Whether TLS is enabled for externally reachable listeners.
    pub enabled: bool,
    /// Operator-supplied certificate path.
    pub cert_path: Option<PathBuf>,
    /// Operator-supplied private-key path.
    pub key_path: Option<PathBuf>,
    /// Operator-supplied CA bundle path.
    pub ca_path: Option<PathBuf>,
    /// Explicit acknowledgement for local/staging insecure deployments.
    pub acknowledge_insecure: bool,
}

impl TlsConfig {
    /// Return whether all configured TLS paths are present.
    pub fn has_complete_material(&self) -> bool {
        !self.enabled
            || (self.cert_path.is_some() && self.key_path.is_some() && self.ca_path.is_some())
    }
}

/// Cluster route credential policy.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ClusterAuthConfig {
    /// Current credential key id.
    pub key_id: Option<String>,
    /// File containing the current opaque token.
    pub token_file: Option<PathBuf>,
    /// Previous credential key id accepted during rotation.
    pub previous_key_id: Option<String>,
    /// File containing the previous opaque token.
    pub previous_token_file: Option<PathBuf>,
}

impl ClusterAuthConfig {
    /// Return whether a current credential is configured.
    pub fn is_configured(&self) -> bool {
        self.key_id.as_deref().is_some_and(non_empty)
            || self.token_file.as_deref().is_some_and(non_empty_path)
    }

    fn validate(&self) -> Result<(), ServerConfigError> {
        validate_cluster_auth_pair(
            self.key_id.as_deref(),
            self.token_file.as_deref(),
            "cluster_auth",
        )?;
        validate_cluster_auth_pair(
            self.previous_key_id.as_deref(),
            self.previous_token_file.as_deref(),
            "cluster_auth.previous",
        )
    }
}

/// Backup startup policy.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct BackupConfig {
    /// Whether background backup/PITR services are enabled.
    pub enabled: bool,
    /// Local/object-store destination URI.
    pub location: Option<String>,
}

/// Off-by-default fixed-query Prometheus history policy.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ManagementHistoryConfig {
    /// Explicitly enable the history adapter.
    pub enabled: bool,
    /// Single operator-reviewed Prometheus origin; paths and queries are rejected.
    pub origin: Option<String>,
    /// Optional file containing a bearer token. Its contents never enter management responses.
    pub bearer_token_file: Option<PathBuf>,
    /// Permit HTTP only for an explicitly reviewed test/development deployment.
    pub allow_http: bool,
    /// Permit private/loopback resolved addresses only for an explicitly reviewed deployment.
    pub allow_private_networks: bool,
}

/// External client API startup policy.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ClientApiConfig {
    /// Whether `/client/v1/*` routes are enabled.
    pub enabled: bool,
    /// External client request and stream limits.
    pub limits: ClientSurfaceLimits,
}

/// Off-by-default production HC/2 gRPC client-plane policy.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Hc2ClientPlaneConfig {
    /// Whether the mandatory-mTLS HC/2 listener is enabled.
    pub enabled: bool,
    /// Dedicated HC/2 listen address.
    pub listen_addr: SocketAddr,
    /// Stable cluster identity returned by the HC/2 handshake.
    pub cluster_id: String,
}

/// One explicitly admitted HC/2 IMap scope and its certificate principal.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DistributedHc2Config {
    /// The only tenant served by this IMap attachment.
    pub tenant: String,
    /// Lowercase SHA-256 of the admitted client leaf certificate in DER form.
    pub client_cert_sha256: String,
    /// Bounded controls for the distributed IMap profile.
    #[serde(default)]
    pub value_plane: IMapOperationalConfig,
    /// Optional managed Linux clock for distributed TTL.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub chrony: Option<IMapChronyConfig>,
}

impl std::fmt::Debug for DistributedHc2Config {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("DistributedHc2Config")
            .field("value_plane", &self.value_plane)
            .field("chrony", &self.chrony)
            .finish_non_exhaustive()
    }
}

/// Clock settings for a managed chronyd instance on the member's own host.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct IMapChronyConfig {
    /// Absolute path to the local monitoring client.
    pub chronyc: PathBuf,
    /// Permitted addresses of upstream chrony references.
    pub references: Vec<std::net::IpAddr>,
    /// Polling interval in milliseconds.
    pub sample_interval_ms: u64,
    /// Explicit uncertainty, freshness and drift bounds for the host.
    pub policy: crate::imap_chrony::ChronyPolicy,
}

impl IMapChronyConfig {
    pub(crate) fn validate(&self) -> Result<(), ServerConfigError> {
        let policy = self.policy;
        if !cfg!(target_os = "linux")
            || !self.chronyc.is_absolute()
            || self.references.is_empty()
            || self
                .references
                .iter()
                .any(|ip| ip.is_loopback() || ip.is_unspecified() || ip.is_multicast())
            || policy.maximum_uncertainty_ms == 0
            || policy.maximum_reference_age_ms == 0
            || policy.maximum_acquisition_ms == 0
            || policy.maximum_acquisition_ms >= self.sample_interval_ms
            || self.sample_interval_ms >= policy.maximum_snapshot_age_ms
            || [
                policy.maximum_uncertainty_ms,
                policy.maximum_reference_age_ms,
                policy.maximum_snapshot_age_ms,
            ]
            .iter()
            .any(|ms| ms.checked_mul(1_000_000).is_none())
            || !(1..1_000_000).contains(&policy.maximum_drift_ppm)
        {
            return Err(ServerConfigError::InvalidDistributedHc2(
                "chrony requires Linux, an absolute executable path, external reference addresses, and valid finite time bounds",
            ));
        }
        Ok(())
    }
}

/// Admission, durability and readiness settings for the current RF2 value plane.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct IMapOperationalConfig {
    /// Exact replica count, including the primary.
    pub replication_factor: usize,
    /// Synchronous replicas required for a confirmed write, including the primary.
    pub write_quorum: usize,
    /// Minimum reachable members for the whole-node readiness check.
    pub minimum_ready_members: usize,
    /// Independent per-member bounds on public invocations and owner executions.
    pub max_inflight: usize,
}

impl Default for IMapOperationalConfig {
    fn default() -> Self {
        Self {
            replication_factor: 2,
            write_quorum: 2,
            minimum_ready_members: 2,
            max_inflight: 64,
        }
    }
}

impl IMapOperationalConfig {
    fn validate(self) -> Result<(), ServerConfigError> {
        if self.replication_factor != 2
            || self.write_quorum != self.replication_factor
            || !(self.replication_factor..=crate::imap_ops::MAX_VALUE_MEMBERS)
                .contains(&self.minimum_ready_members)
            || !(1..=256).contains(&self.max_inflight)
        {
            return Err(ServerConfigError::InvalidDistributedHc2(
                "value_plane requires RF2, write quorum 2, 2 to 16 ready members and 1 to 256 in-flight operations",
            ));
        }
        Ok(())
    }
}

impl DistributedHc2Config {
    pub(crate) fn principal(&self) -> String {
        format!("mtls-sha256:{}", self.client_cert_sha256)
    }
}

impl Default for Hc2ClientPlaneConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            listen_addr: "127.0.0.1:9443"
                .parse()
                .expect("default HC/2 listen address is valid"),
            cluster_id: "hydracache-local".to_owned(),
        }
    }
}

/// Internal operator/admin HTTP policy.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct AdminApiConfig {
    /// Whether `/healthz`, `/readyz`, and `/admin/*` routes are enabled.
    pub enabled: bool,
    /// Internal admin listen address, intentionally separate from the client surface.
    pub listen_addr: SocketAddr,
    /// Whether the local-only destructive diagnostic reset route is enabled.
    #[serde(default)]
    pub diagnostic_reset_enabled: bool,
}

impl Default for AdminApiConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            listen_addr: "127.0.0.1:9091"
                .parse()
                .expect("default admin listen address is valid"),
            diagnostic_reset_enabled: false,
        }
    }
}

/// Optional Redis RESP edge facade policy.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RedisApiConfig {
    /// Whether the RESP listener is enabled.
    pub enabled: bool,
    /// RESP listen address, intentionally separate from HTTP/admin/cluster surfaces.
    pub listen_addr: SocketAddr,
    /// Whether Redis AUTH is required before cache/data commands.
    pub auth_required: bool,
    /// Optional ACL-style username for AUTH and HELLO AUTH.
    pub auth_username: Option<String>,
    /// File containing the Redis AUTH token/password.
    pub auth_token_file: Option<PathBuf>,
    /// Whether to request native rediss:// on this listener.
    pub rediss_enabled: bool,
    /// Opt-in inbound client trust bundle; requires rediss and Redis AUTH.
    /// None preserves server-auth-only TLS. Never inherits tls.ca_path.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mtls_client_ca_path: Option<PathBuf>,
    /// Whether Redis keyspace notification subscriptions are enabled.
    pub keyspace_events_enabled: bool,
    /// Maximum exact plus pattern subscriptions retained per RESP connection.
    pub max_event_subscriptions_per_connection: usize,
    /// Maximum total channel plus pattern bytes retained per RESP connection.
    pub max_event_subscription_bytes_per_connection: usize,
}

impl Default for RedisApiConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            listen_addr: "127.0.0.1:6379"
                .parse()
                .expect("default Redis RESP listen address is valid"),
            auth_required: false,
            auth_username: None,
            auth_token_file: None,
            rediss_enabled: false,
            mtls_client_ca_path: None,
            keyspace_events_enabled: false,
            max_event_subscriptions_per_connection:
                DEFAULT_REDIS_EVENT_SUBSCRIPTIONS_PER_CONNECTION,
            max_event_subscription_bytes_per_connection:
                DEFAULT_REDIS_EVENT_SUBSCRIPTION_BYTES_PER_CONNECTION,
        }
    }
}

/// Standalone daemon configuration.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct ServerConfig {
    /// Server role.
    pub role: ServerRole,
    /// Public actuator/data listen address.
    pub listen_addr: SocketAddr,
    /// Internal cluster listen address.
    pub cluster_addr: SocketAddr,
    /// First-boot cluster startup mode.
    pub cluster_start: ClusterStartMode,
    /// Routable cluster endpoint advertised to other members.
    pub cluster_advertise_addr: Option<String>,
    /// Optional stable member node identity.
    pub node_id: Option<String>,
    /// Seed members used by member/client roles.
    pub seeds: Vec<String>,
    /// Durable state directory for member mode.
    pub storage_dir: Option<PathBuf>,
    /// Graceful shutdown drain timeout.
    pub drain_timeout_ms: u64,
    /// Maximum time spent waiting for explicit join admission.
    pub join_timeout_ms: u64,
    /// TLS policy.
    pub tls: TlsConfig,
    /// Cluster route authentication policy.
    pub cluster_auth: ClusterAuthConfig,
    /// Backup policy.
    pub backup: BackupConfig,
    /// Optional guarded Management Center history adapter.
    pub management_history: ManagementHistoryConfig,
    /// Whether the read-only Management Center v1 API and embedded console are mounted.
    ///
    /// The legacy cluster overview remains available when this is disabled so an
    /// operator can roll back the 0.72 surface without losing the established
    /// administrative endpoint.
    pub management_api_enabled: bool,
    /// External client API policy.
    pub client_api: ClientApiConfig,
    /// Optional production HC/2 gRPC client plane.
    pub hc2_client_plane: Hc2ClientPlaneConfig,
    /// Explicit distributed mode for the HC/2 member listener.
    pub distributed_hc2: Option<DistributedHc2Config>,
    /// Internal operator/admin HTTP policy.
    pub admin_api: AdminApiConfig,
    /// Optional Redis RESP edge facade policy.
    pub redis_api: RedisApiConfig,
    /// Bounded memory-accounting posture used by the embedded cache.
    ///
    /// Production is the daemon default. The explicit off/profile variants
    /// let the 0.71 admitted host measure observability overhead with the same
    /// immutable binary; neither changes cache semantics.
    pub memory_instrumentation_mode: MemoryInstrumentationMode,
    /// Whether the narrow admin Raft compaction test/ops seam is enabled.
    ///
    /// This remains false in normal production configuration and does not
    /// enable automatic compaction.
    pub raft_compaction_enabled: bool,
}

impl Default for ServerConfig {
    fn default() -> Self {
        Self {
            role: ServerRole::Local,
            listen_addr: "127.0.0.1:8080"
                .parse()
                .expect("default listen address is valid"),
            cluster_addr: "127.0.0.1:7000"
                .parse()
                .expect("default cluster address is valid"),
            cluster_start: ClusterStartMode::Bootstrap,
            cluster_advertise_addr: None,
            node_id: None,
            seeds: Vec::new(),
            storage_dir: None,
            drain_timeout_ms: 30_000,
            join_timeout_ms: 15_000,
            tls: TlsConfig::default(),
            cluster_auth: ClusterAuthConfig::default(),
            backup: BackupConfig::default(),
            management_history: ManagementHistoryConfig::default(),
            management_api_enabled: true,
            client_api: ClientApiConfig::default(),
            hc2_client_plane: Hc2ClientPlaneConfig::default(),
            distributed_hc2: None,
            admin_api: AdminApiConfig::default(),
            redis_api: RedisApiConfig::default(),
            memory_instrumentation_mode: MemoryInstrumentationMode::Production,
            raft_compaction_enabled: false,
        }
    }
}

impl ServerConfig {
    /// Load config from a TOML file.
    pub fn from_file(path: impl AsRef<Path>) -> Result<Self, ServerConfigError> {
        let path = path.as_ref();
        let text = fs::read_to_string(path).map_err(|source| ServerConfigError::ConfigRead {
            path: path.to_path_buf(),
            source,
        })?;
        Self::from_toml_str(&text)
    }

    /// Load config from TOML text.
    pub fn from_toml_str(text: &str) -> Result<Self, ServerConfigError> {
        let config = toml::from_str::<Self>(text).map_err(ServerConfigError::ConfigParse)?;
        config.validate()?;
        Ok(config)
    }

    /// Load config from selected environment variables.
    pub fn from_env() -> Result<Self, ServerConfigError> {
        let mut config = Self::default();
        if let Ok(role) = env::var("HYDRACACHE_ROLE") {
            config.role = parse_role(&role)?;
        }
        if let Ok(listen) = env::var("HYDRACACHE_LISTEN_ADDR") {
            config.listen_addr = listen
                .parse()
                .map_err(|_| ServerConfigError::InvalidAddress(listen))?;
        }
        if let Ok(cluster) = env::var("HYDRACACHE_CLUSTER_ADDR") {
            config.cluster_addr = cluster
                .parse()
                .map_err(|_| ServerConfigError::InvalidAddress(cluster))?;
        }
        let cluster_start_explicit = if let Ok(cluster_start) = env::var("HYDRACACHE_CLUSTER_START")
        {
            config.cluster_start = parse_cluster_start(&cluster_start)?;
            true
        } else {
            false
        };
        if let Ok(advertise_addr) = env::var("HYDRACACHE_CLUSTER_ADVERTISE_ADDR") {
            config.cluster_advertise_addr = Some(advertise_addr);
        }
        if let Ok(node_id) = env::var("HYDRACACHE_NODE_ID") {
            config.node_id = Some(node_id);
        }
        if let Ok(storage_dir) = env::var("HYDRACACHE_STORAGE_DIR") {
            config.storage_dir = Some(PathBuf::from(storage_dir));
        }
        if let Ok(seeds) = env::var("HYDRACACHE_SEEDS") {
            config.seeds = seeds
                .split(',')
                .map(str::trim)
                .filter(|seed| !seed.is_empty())
                .map(ToOwned::to_owned)
                .collect();
        }
        if let Ok(mode) = env::var("HYDRACACHE_MEMORY_INSTRUMENTATION_MODE") {
            config.memory_instrumentation_mode = parse_memory_instrumentation_mode(&mode)?;
        }
        apply_statefulset_env(&mut config, cluster_start_explicit)?;
        if let Ok(join_timeout) = env::var("HYDRACACHE_JOIN_TIMEOUT_MS") {
            config.join_timeout_ms = join_timeout
                .parse()
                .map_err(|_| ServerConfigError::InvalidJoinTimeoutMs(join_timeout))?;
        }
        if let Ok(drain_timeout) = env::var("HYDRACACHE_DRAIN_TIMEOUT_MS") {
            config.drain_timeout_ms = drain_timeout
                .parse()
                .map_err(|_| ServerConfigError::InvalidDrainTimeoutMs(drain_timeout))?;
        }
        if env::var("HYDRACACHE_TLS_ACK_INSECURE").as_deref() == Ok("true") {
            config.tls.acknowledge_insecure = true;
        }
        if env::var("HYDRACACHE_TLS_ENABLED").as_deref() == Ok("true") {
            config.tls.enabled = true;
        }
        if let Ok(path) = env::var("HYDRACACHE_TLS_CERT_PATH") {
            config.tls.cert_path = Some(PathBuf::from(path));
        }
        if let Ok(path) = env::var("HYDRACACHE_TLS_KEY_PATH") {
            config.tls.key_path = Some(PathBuf::from(path));
        }
        if let Ok(path) = env::var("HYDRACACHE_TLS_CA_PATH") {
            config.tls.ca_path = Some(PathBuf::from(path));
        }
        if let Ok(key_id) = env::var("HYDRACACHE_CLUSTER_AUTH_KEY_ID") {
            config.cluster_auth.key_id = Some(key_id);
        }
        if let Ok(path) = env::var("HYDRACACHE_CLUSTER_AUTH_TOKEN_FILE") {
            config.cluster_auth.token_file = Some(PathBuf::from(path));
        }
        if let Ok(key_id) = env::var("HYDRACACHE_CLUSTER_AUTH_PREVIOUS_KEY_ID") {
            config.cluster_auth.previous_key_id = Some(key_id);
        }
        if let Ok(path) = env::var("HYDRACACHE_CLUSTER_AUTH_PREVIOUS_TOKEN_FILE") {
            config.cluster_auth.previous_token_file = Some(PathBuf::from(path));
        }
        if env::var("HYDRACACHE_BACKUP_ENABLED").as_deref() == Ok("true") {
            config.backup.enabled = true;
        }
        if let Ok(location) = env::var("HYDRACACHE_BACKUP_LOCATION") {
            config.backup.location = Some(location);
        }
        if env::var("HYDRACACHE_MANAGEMENT_HISTORY_ENABLED").as_deref() == Ok("true") {
            config.management_history.enabled = true;
        }
        if let Ok(origin) = env::var("HYDRACACHE_MANAGEMENT_HISTORY_ORIGIN") {
            config.management_history.origin = Some(origin);
        }
        if let Ok(path) = env::var("HYDRACACHE_MANAGEMENT_HISTORY_TOKEN_FILE") {
            config.management_history.bearer_token_file = Some(PathBuf::from(path));
        }
        if env::var("HYDRACACHE_MANAGEMENT_HISTORY_ALLOW_HTTP").as_deref() == Ok("true") {
            config.management_history.allow_http = true;
        }
        if env::var("HYDRACACHE_MANAGEMENT_HISTORY_ALLOW_PRIVATE_NETWORKS").as_deref() == Ok("true")
        {
            config.management_history.allow_private_networks = true;
        }
        if let Ok(enabled) = env::var("HYDRACACHE_MANAGEMENT_API_ENABLED") {
            config.management_api_enabled = enabled != "false";
        }
        if env::var("HYDRACACHE_CLIENT_API_ENABLED").as_deref() == Ok("true") {
            config.client_api.enabled = true;
        }
        apply_client_batch_profile(
            &mut config.client_api.limits,
            env::var_os("HYDRACACHE_CLIENT_BATCH_PROFILE").as_deref(),
        )?;
        if env::var("HYDRACACHE_HC2_ENABLED").as_deref() == Ok("true") {
            config.hc2_client_plane.enabled = true;
        }
        if let Ok(listen) = env::var("HYDRACACHE_HC2_ADDR") {
            config.hc2_client_plane.listen_addr = listen
                .parse()
                .map_err(|_| ServerConfigError::InvalidAddress(listen))?;
        }
        if let Ok(cluster_id) = env::var("HYDRACACHE_HC2_CLUSTER_ID") {
            config.hc2_client_plane.cluster_id = cluster_id;
        }
        if let Some(path) = env::var_os("HYDRACACHE_DISTRIBUTED_HC2_CONFIG") {
            let path = PathBuf::from(path);
            let text = fs::read_to_string(&path)
                .map_err(|source| ServerConfigError::ConfigRead { path, source })?;
            config.distributed_hc2 =
                Some(toml::from_str(&text).map_err(ServerConfigError::ConfigParse)?);
        }
        if let Some(profile) = &mut config.distributed_hc2 {
            if let Ok(value) = env::var("HYDRACACHE_IMAP_MAX_INFLIGHT") {
                profile.value_plane.max_inflight = value.parse().map_err(|_| {
                    ServerConfigError::InvalidDistributedHc2("invalid HYDRACACHE_IMAP_MAX_INFLIGHT")
                })?;
            }
            if let Ok(value) = env::var("HYDRACACHE_IMAP_MINIMUM_READY_MEMBERS") {
                profile.value_plane.minimum_ready_members = value.parse().map_err(|_| {
                    ServerConfigError::InvalidDistributedHc2(
                        "invalid HYDRACACHE_IMAP_MINIMUM_READY_MEMBERS",
                    )
                })?;
            }
        }
        if let Ok(enabled) = env::var("HYDRACACHE_ADMIN_API_ENABLED") {
            config.admin_api.enabled = enabled != "false";
        }
        if let Ok(listen) = env::var("HYDRACACHE_ADMIN_ADDR") {
            config.admin_api.listen_addr = listen
                .parse()
                .map_err(|_| ServerConfigError::InvalidAddress(listen))?;
        }
        if env::var("HYDRACACHE_DIAGNOSTIC_RESET_ENABLED").as_deref() == Ok("true") {
            config.admin_api.diagnostic_reset_enabled = true;
        }
        if env::var("HYDRACACHE_REDIS_API_ENABLED").as_deref() == Ok("true") {
            config.redis_api.enabled = true;
        }
        if let Ok(listen) = env::var("HYDRACACHE_REDIS_ADDR") {
            config.redis_api.listen_addr = listen
                .parse()
                .map_err(|_| ServerConfigError::InvalidAddress(listen))?;
        }
        if env::var("HYDRACACHE_REDIS_AUTH_REQUIRED").as_deref() == Ok("true") {
            config.redis_api.auth_required = true;
        }
        if let Ok(username) = env::var("HYDRACACHE_REDIS_AUTH_USERNAME") {
            config.redis_api.auth_username = Some(username);
        }
        if let Ok(path) = env::var("HYDRACACHE_REDIS_AUTH_TOKEN_FILE") {
            config.redis_api.auth_token_file = Some(PathBuf::from(path));
        }
        if env::var("HYDRACACHE_REDIS_REDISS_ENABLED").as_deref() == Ok("true") {
            config.redis_api.rediss_enabled = true;
        }
        if let Some(path) = env::var_os("HYDRACACHE_REDIS_MTLS_CLIENT_CA_PATH") {
            config.redis_api.mtls_client_ca_path = Some(PathBuf::from(path));
        }
        if env::var("HYDRACACHE_REDIS_KEYSPACE_EVENTS_ENABLED").as_deref() == Ok("true") {
            config.redis_api.keyspace_events_enabled = true;
        }
        if let Ok(limit) = env::var("HYDRACACHE_REDIS_MAX_EVENT_SUBSCRIPTIONS_PER_CONNECTION") {
            config.redis_api.max_event_subscriptions_per_connection = limit
                .parse()
                .map_err(|_| ServerConfigError::InvalidRedisEventSubscriptionLimit)?;
        }
        if let Ok(limit) = env::var("HYDRACACHE_REDIS_MAX_EVENT_SUBSCRIPTION_BYTES_PER_CONNECTION")
        {
            config.redis_api.max_event_subscription_bytes_per_connection = limit
                .parse()
                .map_err(|_| ServerConfigError::InvalidRedisEventSubscriptionByteLimit)?;
        }
        if env::var("HYDRACACHE_RAFT_COMPACTION").as_deref() == Ok("true") {
            config.raft_compaction_enabled = true;
        }
        config.validate()?;
        Ok(config)
    }

    /// Validate startup invariants.
    pub fn validate(&self) -> Result<(), ServerConfigError> {
        if self.drain_timeout_ms == 0 {
            return Err(ServerConfigError::DrainTimeoutZero);
        }
        if self.join_timeout_ms == 0 {
            return Err(ServerConfigError::JoinTimeoutZero);
        }
        if matches!(self.cluster_start, ClusterStartMode::Join) {
            if !matches!(self.role, ServerRole::Member) {
                return Err(ServerConfigError::JoinRequiresMemberRole);
            }
            if self.seeds.is_empty() {
                return Err(ServerConfigError::JoinRequiresSeeds);
            }
        }
        if matches!(self.role, ServerRole::Member) && self.storage_dir.is_none() {
            return Err(ServerConfigError::MissingStorageDir);
        }
        if self.raft_compaction_enabled && !matches!(self.role, ServerRole::Member) {
            return Err(ServerConfigError::RaftCompactionRequiresMember);
        }
        if matches!(self.role, ServerRole::Member | ServerRole::Client) && self.seeds.is_empty() {
            return Err(ServerConfigError::MissingSeeds);
        }
        if self
            .node_id
            .as_deref()
            .is_some_and(|node_id| node_id.trim().is_empty())
        {
            return Err(ServerConfigError::InvalidNodeId);
        }
        if self
            .cluster_advertise_addr
            .as_deref()
            .is_some_and(invalid_cluster_advertise_addr)
        {
            return Err(ServerConfigError::InvalidClusterAdvertiseAddr);
        }
        if self.backup.enabled
            && self
                .backup
                .location
                .as_deref()
                .unwrap_or("")
                .trim()
                .is_empty()
        {
            return Err(ServerConfigError::MissingBackupLocation);
        }
        validate_management_history(&self.management_history)?;
        if !self.tls.has_complete_material() {
            return Err(ServerConfigError::IncompleteTlsMaterial);
        }
        self.cluster_auth.validate()?;
        if self.role == ServerRole::Member
            && self.hc2_client_plane.enabled
            && self.distributed_hc2.is_none()
        {
            return Err(ServerConfigError::InvalidDistributedHc2(
                "member HC/2 requires an explicit IMap profile",
            ));
        }
        if let Some(profile) = &self.distributed_hc2 {
            profile.value_plane.validate()?;
            if let Some(chrony) = &profile.chrony {
                chrony.validate()?;
            }
            if self.role != ServerRole::Member
                || !self.hc2_client_plane.enabled
                || !self.tls.enabled
                || self.cluster_auth.key_id.is_none()
                || self.client_api.enabled
                || self.redis_api.enabled
            {
                return Err(ServerConfigError::InvalidDistributedHc2(
                    "requires a member with authenticated cluster transport and HC/2 as its client surface",
                ));
            }
            if profile.client_cert_sha256.len() != 64
                || !profile
                    .client_cert_sha256
                    .bytes()
                    .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
                || ClientIdentity::new(profile.principal(), &profile.tenant).is_err()
                || profile.tenant.len() > 128
                || profile.tenant.chars().any(char::is_control)
            {
                return Err(ServerConfigError::InvalidDistributedHc2(
                    "invalid tenant or client certificate fingerprint",
                ));
            }
            self.client_api
                .limits
                .validate()
                .map_err(|error| ServerConfigError::InvalidClientApi(error.to_string()))?;
        }
        if self.exposes_non_loopback() && !self.tls.enabled && !self.tls.acknowledge_insecure {
            return Err(ServerConfigError::NonLoopbackWithoutTls);
        }
        if self.client_api.enabled {
            self.client_api
                .limits
                .validate()
                .map_err(|error| ServerConfigError::InvalidClientApi(error.to_string()))?;
        }
        if self.hc2_client_plane.enabled {
            if !self.tls.enabled {
                return Err(ServerConfigError::Hc2RequiresMutualTls);
            }
            if self.hc2_client_plane.cluster_id.trim().is_empty() {
                return Err(ServerConfigError::InvalidHc2ClusterId);
            }
            for (address, surface) in [
                (self.listen_addr, "listen_addr"),
                (self.cluster_addr, "cluster_addr"),
                (self.admin_api.listen_addr, "admin_api.listen_addr"),
                (self.redis_api.listen_addr, "redis_api.listen_addr"),
            ] {
                if self.hc2_client_plane.listen_addr == address
                    && (surface != "admin_api.listen_addr" || self.admin_api.enabled)
                    && (surface != "redis_api.listen_addr" || self.redis_api.enabled)
                {
                    return Err(ServerConfigError::Hc2AddressConflicts { surface });
                }
            }
        }
        if self.admin_api.enabled && self.admin_api.listen_addr == self.listen_addr {
            return Err(ServerConfigError::AdminAddressConflicts);
        }
        if self.admin_api.diagnostic_reset_enabled
            && (!self.admin_api.enabled
                || self.role != ServerRole::Local
                || !is_loopback(self.admin_api.listen_addr.ip()))
        {
            return Err(ServerConfigError::UnsafeDiagnosticReset);
        }
        if let Some(path) = &self.redis_api.mtls_client_ca_path {
            if path.as_os_str().is_empty()
                || !self.redis_api.enabled
                || !self.redis_api.rediss_enabled
                || !self.tls.enabled
                || !self.redis_api.auth_required
            {
                return Err(ServerConfigError::RedisMtlsRequiresTlsAndAuth);
            }
        }
        if self.redis_api.enabled {
            if self.redis_api.max_event_subscriptions_per_connection == 0 {
                return Err(ServerConfigError::InvalidRedisEventSubscriptionLimit);
            }
            if self.redis_api.max_event_subscription_bytes_per_connection == 0 {
                return Err(ServerConfigError::InvalidRedisEventSubscriptionByteLimit);
            }
            if self.redis_api.rediss_enabled && !self.tls.enabled {
                return Err(ServerConfigError::RedisRedissRequiresTls);
            }
            validate_redis_auth(&self.redis_api)?;
            if self.redis_api.listen_addr == self.listen_addr {
                return Err(ServerConfigError::RedisAddressConflicts {
                    surface: "listen_addr",
                });
            }
            if self.redis_api.listen_addr == self.cluster_addr {
                return Err(ServerConfigError::RedisAddressConflicts {
                    surface: "cluster_addr",
                });
            }
            if self.admin_api.enabled && self.redis_api.listen_addr == self.admin_api.listen_addr {
                return Err(ServerConfigError::RedisAddressConflicts {
                    surface: "admin_api.listen_addr",
                });
            }
        }
        Ok(())
    }

    /// Build the Redis RESP listener config used by the optional edge server.
    pub fn redis_listener_config(&self) -> Result<RedisListenerConfig, ServerConfigError> {
        let mut config = RedisListenerConfig {
            keyspace_events: RedisKeyspaceEventConfig {
                enabled: self.redis_api.keyspace_events_enabled,
                max_subscriptions_per_connection: self
                    .redis_api
                    .max_event_subscriptions_per_connection,
                max_subscription_bytes_per_connection: self
                    .redis_api
                    .max_event_subscription_bytes_per_connection,
            },
            ..RedisListenerConfig::default()
        };
        if self.redis_api.auth_required {
            let path = self
                .redis_api
                .auth_token_file
                .as_deref()
                .ok_or(ServerConfigError::IncompleteRedisAuth)?;
            config.auth = RedisAuthConfig {
                required: true,
                username: self.redis_api.auth_username.clone(),
                password: Some(read_redis_auth_token(path)?),
            };
        }
        Ok(config)
    }

    /// Return the configured drain timeout.
    pub fn drain_timeout(&self) -> Duration {
        Duration::from_millis(self.drain_timeout_ms)
    }

    /// Return the configured join admission timeout.
    pub fn join_timeout(&self) -> Duration {
        Duration::from_millis(self.join_timeout_ms)
    }

    /// Return the endpoint this member should advertise to peers.
    pub fn cluster_advertise_endpoint(&self) -> String {
        self.cluster_advertise_addr
            .clone()
            .unwrap_or_else(|| self.cluster_addr.to_string())
    }

    /// Return whether any listener is externally reachable.
    pub fn exposes_non_loopback(&self) -> bool {
        !is_loopback(self.listen_addr.ip())
            || !is_loopback(self.cluster_addr.ip())
            || (self.admin_api.enabled && !is_loopback(self.admin_api.listen_addr.ip()))
            || (self.redis_api.enabled && !is_loopback(self.redis_api.listen_addr.ip()))
            || (self.hc2_client_plane.enabled
                && !is_loopback(self.hc2_client_plane.listen_addr.ip()))
    }
}

fn validate_management_history(history: &ManagementHistoryConfig) -> Result<(), ServerConfigError> {
    if !history.enabled {
        return Ok(());
    }
    let origin = history
        .origin
        .as_deref()
        .ok_or(ServerConfigError::InvalidManagementHistory(
            "enabled adapter requires origin",
        ))?;
    let url = reqwest::Url::parse(origin).map_err(|_| {
        ServerConfigError::InvalidManagementHistory("origin must be an absolute http(s) URL")
    })?;
    if url.scheme() != "https" && !(url.scheme() == "http" && history.allow_http) {
        return Err(ServerConfigError::InvalidManagementHistory(
            "origin requires https unless allow_http=true",
        ));
    }
    if url.host_str().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
        || !matches!(url.path(), "" | "/")
    {
        return Err(ServerConfigError::InvalidManagementHistory(
            "origin must contain only scheme, host, and optional port",
        ));
    }
    if history
        .bearer_token_file
        .as_deref()
        .is_some_and(|path| path.as_os_str().is_empty())
    {
        return Err(ServerConfigError::InvalidManagementHistory(
            "bearer_token_file must not be empty",
        ));
    }
    Ok(())
}

/// Fail-loud configuration errors.
#[derive(Debug, Error)]
pub enum ServerConfigError {
    /// The explicit distributed HC/2 profile is invalid.
    #[error("invalid distributed HC/2 profile: {0}")]
    InvalidDistributedHc2(&'static str),
    /// Config file could not be read.
    #[error("failed to read config {path}: {source}")]
    ConfigRead {
        /// Config path.
        path: PathBuf,
        /// Source IO error.
        source: std::io::Error,
    },
    /// Config file could not be parsed.
    #[error("failed to parse config: {0}")]
    ConfigParse(toml::de::Error),
    /// Role value is unknown.
    #[error("invalid server role: {0}")]
    InvalidRole(String),
    /// Cluster start mode value is unknown.
    #[error("invalid cluster start mode: {0}")]
    InvalidClusterStart(String),
    /// Memory instrumentation posture is unknown.
    #[error("invalid memory instrumentation mode: {0}")]
    InvalidMemoryInstrumentationMode(String),
    /// Address value is invalid.
    #[error("invalid listen address: {0}")]
    InvalidAddress(String),
    /// StatefulSet bootstrap replica count could not be parsed.
    #[error("invalid bootstrap_replicas: {0}")]
    InvalidBootstrapReplicas(String),
    /// StatefulSet hostname could not be used to derive an ordinal identity.
    #[error("invalid StatefulSet HOSTNAME: {0}")]
    InvalidStatefulSetHostname(String),
    /// Join timeout value could not be parsed.
    #[error("invalid join_timeout_ms: {0}")]
    InvalidJoinTimeoutMs(String),
    /// Drain timeout cannot be zero.
    #[error("drain_timeout_ms must be greater than zero")]
    DrainTimeoutZero,
    #[error("invalid drain_timeout_ms: {0}")]
    InvalidDrainTimeoutMs(String),
    /// Join timeout cannot be zero.
    #[error("join_timeout_ms must be greater than zero")]
    JoinTimeoutZero,
    /// Join mode is only valid for durable members.
    #[error("cluster_start=join requires role=member")]
    JoinRequiresMemberRole,
    /// Join mode requires at least one seed.
    #[error("cluster_start=join requires at least one seed")]
    JoinRequiresSeeds,
    /// Member mode requires durable state.
    #[error("member role requires storage_dir")]
    MissingStorageDir,
    /// The disk-backed compaction seam is only valid for durable members.
    #[error("raft compaction control requires role=member")]
    RaftCompactionRequiresMember,
    /// Member/client mode requires seeds.
    #[error("member/client role requires at least one seed")]
    MissingSeeds,
    /// Configured node identity cannot be empty.
    #[error("node_id must not be empty")]
    InvalidNodeId,
    /// Advertised cluster endpoint must be a routable non-empty endpoint.
    #[error("cluster_advertise_addr must be non-empty and routable when set")]
    InvalidClusterAdvertiseAddr,
    /// Backup enabled without a destination.
    #[error("backup.enabled requires backup.location")]
    MissingBackupLocation,
    /// TLS enabled without full material paths.
    #[error("tls.enabled requires cert_path, key_path, and ca_path")]
    IncompleteTlsMaterial,
    /// Cluster auth material is incomplete.
    #[error("{section} requires key_id and readable token_file")]
    IncompleteClusterAuth {
        /// Config section.
        section: &'static str,
    },
    /// Cluster auth token file could not be read.
    #[error("failed to read {section}.token_file {path}: {source}")]
    ClusterAuthTokenRead {
        /// Config section.
        section: &'static str,
        /// Token file path.
        path: PathBuf,
        /// Source IO error.
        source: std::io::Error,
    },
    /// Cluster auth token file was empty.
    #[error("{section}.token_file {path} is empty")]
    EmptyClusterAuthToken {
        /// Config section.
        section: &'static str,
        /// Token file path.
        path: PathBuf,
    },
    /// External listener without TLS and without explicit acknowledgement.
    #[error("non-loopback listeners require TLS or acknowledge_insecure=true")]
    NonLoopbackWithoutTls,
    /// External client API config is invalid.
    #[error("invalid client_api config: {0}")]
    InvalidClientApi(String),
    /// Guarded history adapter configuration is incomplete or unsafe.
    #[error("invalid management_history config: {0}")]
    InvalidManagementHistory(&'static str),
    /// Member grid host could not be constructed.
    #[error("failed to start member grid host: {0}")]
    GridHostStart(String),
    /// Admin and client/listen surfaces must be independently bindable.
    #[error("admin_api.listen_addr must differ from listen_addr")]
    AdminAddressConflicts,
    /// Destructive diagnostic reset is restricted to an enabled loopback admin surface in local mode.
    #[error("diagnostic reset requires role=local and an enabled loopback admin API")]
    UnsafeDiagnosticReset,
    /// Redis RESP and existing surfaces must be independently bindable.
    #[error("redis_api.listen_addr must differ from {surface}")]
    RedisAddressConflicts {
        /// Conflicting surface.
        surface: &'static str,
    },
    /// Redis AUTH required without readable token material.
    #[error("redis_api auth requires auth_token_file and a non-empty token")]
    IncompleteRedisAuth,
    /// Redis AUTH token file could not be read.
    #[error("failed to read redis_api.auth_token_file {path}: {source}")]
    RedisAuthTokenRead {
        /// Token file path.
        path: PathBuf,
        /// Source IO error.
        source: std::io::Error,
    },
    /// Redis AUTH token file was empty.
    #[error("redis_api.auth_token_file {path} is empty")]
    EmptyRedisAuthToken {
        /// Token file path.
        path: PathBuf,
    },
    /// Native rediss:// requires server TLS material.
    #[error("redis_api.rediss_enabled requires tls.enabled with certificate/key material")]
    RedisRedissRequiresTls,
    /// Opt-in mTLS cannot be dormant, plaintext, or used to bypass Redis AUTH.
    #[error("redis mTLS requires enabled Redis/rediss/TLS, required AUTH and a non-empty client CA path")]
    RedisMtlsRequiresTlsAndAuth,
    /// Redis event listeners require a non-zero per-connection subscription bound.
    #[error("redis_api.max_event_subscriptions_per_connection must be greater than zero")]
    InvalidRedisEventSubscriptionLimit,
    /// Redis event listeners require a non-zero retained subscription-byte bound.
    #[error("redis_api.max_event_subscription_bytes_per_connection must be greater than zero")]
    InvalidRedisEventSubscriptionByteLimit,
    /// HC/2 never exposes a plaintext production constructor/listener.
    #[error("hc2_client_plane.enabled requires tls.enabled and mutual TLS material")]
    Hc2RequiresMutualTls,
    /// Cluster identity must be non-empty when HC/2 is enabled.
    #[error("hc2_client_plane.cluster_id must be non-empty")]
    InvalidHc2ClusterId,
    /// HC/2 must own an independently bindable port.
    #[error("hc2_client_plane.listen_addr must differ from {surface}")]
    Hc2AddressConflicts {
        /// Conflicting surface.
        surface: &'static str,
    },
}

fn apply_client_batch_profile(
    limits: &mut ClientSurfaceLimits,
    value: Option<&std::ffi::OsStr>,
) -> Result<(), ServerConfigError> {
    match value {
        None => Ok(()),
        Some(value) if value == std::ffi::OsStr::new("w11-256") => {
            limits.max_batch_entries = 256;
            Ok(())
        }
        Some(_) => Err(ServerConfigError::InvalidClientApi(
            "HYDRACACHE_CLIENT_BATCH_PROFILE must be w11-256 when set".to_owned(),
        )),
    }
}

fn parse_role(value: &str) -> Result<ServerRole, ServerConfigError> {
    match value.trim().to_ascii_lowercase().as_str() {
        "local" => Ok(ServerRole::Local),
        "member" => Ok(ServerRole::Member),
        "client" => Ok(ServerRole::Client),
        _ => Err(ServerConfigError::InvalidRole(value.to_owned())),
    }
}

fn parse_cluster_start(value: &str) -> Result<ClusterStartMode, ServerConfigError> {
    match value.trim().to_ascii_lowercase().as_str() {
        "bootstrap" => Ok(ClusterStartMode::Bootstrap),
        "join" => Ok(ClusterStartMode::Join),
        _ => Err(ServerConfigError::InvalidClusterStart(value.to_owned())),
    }
}

fn parse_memory_instrumentation_mode(
    value: &str,
) -> Result<MemoryInstrumentationMode, ServerConfigError> {
    match value.trim().to_ascii_lowercase().as_str() {
        "off" => Ok(MemoryInstrumentationMode::Off),
        "production" => Ok(MemoryInstrumentationMode::Production),
        "profile" => Ok(MemoryInstrumentationMode::Profile),
        _ => Err(ServerConfigError::InvalidMemoryInstrumentationMode(
            value.to_owned(),
        )),
    }
}

fn apply_statefulset_env(
    config: &mut ServerConfig,
    cluster_start_explicit: bool,
) -> Result<(), ServerConfigError> {
    let bootstrap_replicas = match env::var("HYDRACACHE_BOOTSTRAP_REPLICAS") {
        Ok(value) => {
            let replicas = value
                .parse::<u32>()
                .map_err(|_| ServerConfigError::InvalidBootstrapReplicas(value.clone()))?;
            if replicas == 0 {
                return Err(ServerConfigError::InvalidBootstrapReplicas(value));
            }
            Some(replicas)
        }
        Err(_) => None,
    };
    let headless_service = env::var("HYDRACACHE_CLUSTER_HEADLESS_SERVICE")
        .ok()
        .filter(|value| non_empty(value));
    if bootstrap_replicas.is_none() && headless_service.is_none() {
        return Ok(());
    }

    let hostname = env::var("HOSTNAME")
        .map_err(|_| ServerConfigError::InvalidStatefulSetHostname(String::new()))
        .and_then(|value| {
            if non_empty(&value) {
                Ok(value)
            } else {
                Err(ServerConfigError::InvalidStatefulSetHostname(value))
            }
        })?;

    if config.node_id.is_none() {
        config.node_id = Some(hostname.clone());
    }

    if let Some(headless) = headless_service {
        if config.cluster_advertise_addr.is_none() {
            config.cluster_advertise_addr = Some(format!(
                "{hostname}.{headless}:{}",
                config.cluster_addr.port()
            ));
        }
    }

    if let Some(replicas) = bootstrap_replicas {
        if !cluster_start_explicit {
            let ordinal = statefulset_ordinal(&hostname)
                .ok_or_else(|| ServerConfigError::InvalidStatefulSetHostname(hostname.clone()))?;
            config.cluster_start = if ordinal < replicas {
                ClusterStartMode::Bootstrap
            } else {
                ClusterStartMode::Join
            };
        }
    }

    Ok(())
}

fn statefulset_ordinal(hostname: &str) -> Option<u32> {
    let (_, ordinal) = hostname.rsplit_once('-')?;
    ordinal.parse().ok()
}

fn validate_cluster_auth_pair(
    key_id: Option<&str>,
    token_file: Option<&Path>,
    section: &'static str,
) -> Result<(), ServerConfigError> {
    let has_key = key_id.is_some_and(non_empty);
    let has_file = token_file.is_some_and(non_empty_path);
    if has_key != has_file {
        return Err(ServerConfigError::IncompleteClusterAuth { section });
    }
    let Some(path) = token_file else {
        return Ok(());
    };
    let token =
        fs::read_to_string(path).map_err(|source| ServerConfigError::ClusterAuthTokenRead {
            section,
            path: path.to_path_buf(),
            source,
        })?;
    if token.trim().is_empty() {
        return Err(ServerConfigError::EmptyClusterAuthToken {
            section,
            path: path.to_path_buf(),
        });
    }
    Ok(())
}

fn validate_redis_auth(config: &RedisApiConfig) -> Result<(), ServerConfigError> {
    if config
        .auth_username
        .as_deref()
        .is_some_and(|username| username.trim().is_empty())
    {
        return Err(ServerConfigError::IncompleteRedisAuth);
    }
    if !config.auth_required {
        return Ok(());
    }
    let Some(path) = config
        .auth_token_file
        .as_deref()
        .filter(|path| non_empty_path(path))
    else {
        return Err(ServerConfigError::IncompleteRedisAuth);
    };
    read_redis_auth_token(path).map(|_| ())
}

fn read_redis_auth_token(path: &Path) -> Result<String, ServerConfigError> {
    let token =
        fs::read_to_string(path).map_err(|source| ServerConfigError::RedisAuthTokenRead {
            path: path.to_path_buf(),
            source,
        })?;
    let token = token.trim().to_owned();
    if token.is_empty() {
        return Err(ServerConfigError::EmptyRedisAuthToken {
            path: path.to_path_buf(),
        });
    }
    Ok(token)
}

fn non_empty(value: &str) -> bool {
    !value.trim().is_empty()
}

fn non_empty_path(path: &Path) -> bool {
    !path.as_os_str().is_empty()
}

fn invalid_cluster_advertise_addr(value: &str) -> bool {
    let value = value.trim();
    if value.is_empty() {
        return true;
    }
    value
        .parse::<SocketAddr>()
        .is_ok_and(|addr| addr.ip().is_unspecified())
}

fn is_loopback(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(ip) => ip.is_loopback(),
        IpAddr::V6(ip) => ip.is_loopback(),
    }
}
