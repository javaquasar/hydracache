//! Chitchat-backed discovery adapter for HydraCache cluster mode.
//!
//! This crate is intentionally separate from `hydracache` so local-only users
//! do not pay for gossip dependencies. `ChitchatDiscovery` implements
//! [`hydracache::ClusterDiscovery`] and stores HydraCache candidate metadata in
//! real `chitchat` node state.
//!
//! # Example
//!
//! ```no_run
//! use std::net::SocketAddr;
//! use std::sync::Arc;
//! use std::time::Duration;
//!
//! use hydracache::{ClusterGeneration, HydraCache, InMemoryCluster};
//! use hydracache_cluster_chitchat::{ChitchatDiscovery, ChitchatDiscoveryConfig};
//!
//! # #[tokio::main]
//! # async fn main() -> hydracache::CacheResult<()> {
//! let cluster = Arc::new(InMemoryCluster::new("orders"));
//! let discovery = Arc::new(
//!     ChitchatDiscovery::spawn_udp(
//!         ChitchatDiscoveryConfig::new(
//!             "orders",
//!             "member-a",
//!             ClusterGeneration::new(1),
//!             "127.0.0.1:7000".parse::<SocketAddr>().unwrap(),
//!         )
//!         .gossip_interval(Duration::from_millis(200)),
//!     )
//!     .await?,
//! );
//!
//! let member = HydraCache::member()
//!     .shared_cluster(cluster)
//!     .discovery(discovery)
//!     .node_id("member-a")
//!     .generation(ClusterGeneration::new(1))
//!     .start()
//!     .await?;
//!
//! assert!(member.cluster_discovery_diagnostics().unwrap().has_candidates());
//! # Ok(())
//! # }
//! ```

use std::collections::{BTreeMap, VecDeque};
use std::fmt;
use std::net::SocketAddr;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use chitchat::transport::{Transport, UdpTransport};
use chitchat::{
    spawn_chitchat, Chitchat, ChitchatConfig, ChitchatHandle, ChitchatId, FailureDetectorConfig,
    NodeState,
};
use hydracache::{
    CacheError, CacheResult, ClusterCandidate, ClusterDiscovery, ClusterDiscoveryEvent,
    ClusterDiscoveryLiveness, ClusterEndpoints, ClusterGeneration, ClusterNodeId, ClusterRole,
};
use tokio::sync::Mutex as TokioMutex;

const KEY_ADAPTER: &str = "hydracache.discovery.adapter";
const KEY_ROLE: &str = "hydracache.role";
const KEY_GENERATION: &str = "hydracache.generation";
const KEY_ENDPOINT_CONTROL: &str = "hydracache.endpoint.control";
const KEY_ENDPOINT_INVALIDATION: &str = "hydracache.endpoint.invalidation";
const KEY_ENDPOINT_DIAGNOSTICS: &str = "hydracache.endpoint.diagnostics";
const KEY_LIFECYCLE: &str = "hydracache.lifecycle";
const KEY_LEFT_GENERATION: &str = "hydracache.left.generation";
const KEY_LEFT_ROLE: &str = "hydracache.left.role";
const KEY_METADATA_PREFIX: &str = "hydracache.metadata.";

const LIFECYCLE_ACTIVE: &str = "active";
const LIFECYCLE_LEAVING: &str = "leaving";

const METADATA_LIFECYCLE: &str = "lifecycle";
const METADATA_LEFT_GENERATION: &str = "left.generation";
const METADATA_LEFT_ROLE: &str = "left.role";
const MAX_DISCOVERY_EVENTS: usize = 1024;

/// Configuration for a chitchat-backed HydraCache discovery node.
#[derive(Debug, Clone)]
pub struct ChitchatDiscoveryConfig {
    cluster_id: String,
    node_id: ClusterNodeId,
    generation: ClusterGeneration,
    listen_addr: SocketAddr,
    gossip_advertise_addr: SocketAddr,
    seed_nodes: Vec<String>,
    gossip_interval: Duration,
    marked_for_deletion_grace_period: Duration,
    failure_detector_config: FailureDetectorConfig,
}

impl ChitchatDiscoveryConfig {
    /// Build a config using the same listen and advertised gossip address.
    pub fn new(
        cluster_id: impl Into<String>,
        node_id: impl Into<ClusterNodeId>,
        generation: ClusterGeneration,
        listen_addr: SocketAddr,
    ) -> Self {
        Self {
            cluster_id: cluster_id.into(),
            node_id: node_id.into(),
            generation,
            listen_addr,
            gossip_advertise_addr: listen_addr,
            seed_nodes: Vec::new(),
            gossip_interval: Duration::from_millis(250),
            marked_for_deletion_grace_period: Duration::from_secs(60),
            failure_detector_config: FailureDetectorConfig::default(),
        }
    }

    /// Advertise a different gossip address than the local bind address.
    pub fn gossip_advertise_addr(mut self, addr: SocketAddr) -> Self {
        self.gossip_advertise_addr = addr;
        self
    }

    /// Add one seed node address.
    pub fn seed_node(mut self, seed: impl Into<String>) -> Self {
        self.seed_nodes.push(seed.into());
        self
    }

    /// Replace all seed node addresses.
    pub fn seed_nodes<I, S>(mut self, seeds: I) -> Self
    where
        I: IntoIterator<Item = S>,
        S: Into<String>,
    {
        self.seed_nodes = seeds.into_iter().map(Into::into).collect();
        self
    }

    /// Set the gossip interval.
    pub fn gossip_interval(mut self, interval: Duration) -> Self {
        self.gossip_interval = interval;
        self
    }

    /// Set the tombstone grace period for chitchat node-state keys.
    pub fn marked_for_deletion_grace_period(mut self, period: Duration) -> Self {
        self.marked_for_deletion_grace_period = period;
        self
    }

    /// Set chitchat's failure detector configuration.
    pub fn failure_detector_config(mut self, config: FailureDetectorConfig) -> Self {
        self.failure_detector_config = config;
        self
    }

    /// Return the logical HydraCache cluster id.
    pub fn cluster_id(&self) -> &str {
        &self.cluster_id
    }

    /// Return the stable HydraCache node id.
    pub fn node_id(&self) -> &ClusterNodeId {
        &self.node_id
    }

    /// Return the process generation advertised in chitchat.
    pub fn generation(&self) -> ClusterGeneration {
        self.generation
    }

    /// Return the UDP bind address.
    pub fn listen_addr(&self) -> SocketAddr {
        self.listen_addr
    }

    /// Return configured seed addresses.
    pub fn seed_nodes_value(&self) -> &[String] {
        &self.seed_nodes
    }

    fn chitchat_id(&self) -> ChitchatId {
        ChitchatId::new(
            self.node_id.as_str().to_owned(),
            self.generation.value(),
            self.gossip_advertise_addr,
        )
    }

    fn into_chitchat_config(self) -> ChitchatConfig {
        ChitchatConfig {
            chitchat_id: self.chitchat_id(),
            cluster_id: self.cluster_id,
            gossip_interval: self.gossip_interval,
            listen_addr: self.listen_addr,
            seed_nodes: self.seed_nodes,
            failure_detector_config: self.failure_detector_config,
            marked_for_deletion_grace_period: self.marked_for_deletion_grace_period,
            catchup_callback: None,
            extra_liveness_predicate: None,
        }
    }
}

#[derive(Debug, Default)]
struct DiscoveryState {
    candidates: BTreeMap<ClusterNodeId, ClusterCandidate>,
    liveness: BTreeMap<ClusterNodeId, ClusterDiscoveryLiveness>,
    // Advisory diagnostics only. The materialized liveness map and authoritative
    // control plane keep state even when old journal entries are dropped.
    events: VecDeque<ClusterDiscoveryEvent>,
}

/// Real chitchat-backed implementation of [`ClusterDiscovery`].
pub struct ChitchatDiscovery {
    chitchat_id: ChitchatId,
    chitchat: Arc<TokioMutex<Chitchat>>,
    handle: ChitchatHandle,
    state: Arc<Mutex<DiscoveryState>>,
}

/// A detector observation for a potential Raft handoff target.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DrainPeerObservation {
    /// The detector considers this generation live.
    Live {
        /// Generation announced by the live instance.
        generation: ClusterGeneration,
        /// Whether the instance advertises a different role or is leaving.
        ineligible: bool,
    },
    /// The detector considers this generation dead.
    Dead(ClusterGeneration),
}

/// A direct `Dead` sample and gossip progress for that node. Comparing
/// samples also detects a heartbeat or a new generation between polls.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct GenerationDeath {
    /// Last heartbeat from the exact dead generation.
    pub heartbeat: u64,
    /// Most recent generation seen for this node.
    pub newest_generation: u64,
    /// Last heartbeat for that most recent generation.
    pub newest_heartbeat: u64,
}

impl fmt::Debug for ChitchatDiscovery {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("ChitchatDiscovery")
            .field("chitchat_id", &self.chitchat_id)
            .field("candidate_count", &self.candidates().len())
            .field("event_count", &self.events().len())
            .finish_non_exhaustive()
    }
}

impl Drop for ChitchatDiscovery {
    fn drop(&mut self) {
        self.handle.abort();
    }
}

impl ChitchatDiscovery {
    /// Spawn a discovery node using chitchat's UDP transport.
    pub async fn spawn_udp(config: ChitchatDiscoveryConfig) -> CacheResult<Self> {
        Self::spawn_with_transport(config, &UdpTransport).await
    }

    /// Spawn a discovery node using a caller-provided chitchat transport.
    ///
    /// Tests can use `chitchat::transport::ChannelTransport`; production code
    /// usually uses [`spawn_udp`](Self::spawn_udp).
    pub async fn spawn_with_transport(
        config: ChitchatDiscoveryConfig,
        transport: &dyn Transport,
    ) -> CacheResult<Self> {
        let handle = spawn_chitchat(
            config.into_chitchat_config(),
            vec![(KEY_ADAPTER.to_owned(), "chitchat".to_owned())],
            transport,
        )
        .await
        .map_err(to_cache_error)?;
        let chitchat_id = handle.chitchat_id().clone();
        let chitchat = handle.chitchat();
        let state = Arc::new(Mutex::new(DiscoveryState::default()));

        spawn_live_node_watcher(chitchat.clone(), state.clone());

        Ok(Self {
            chitchat_id,
            chitchat,
            handle,
            state,
        })
    }

    /// Return this node's chitchat id.
    pub fn chitchat_id(&self) -> &ChitchatId {
        &self.chitchat_id
    }

    /// Return the latest known candidates.
    pub fn candidates(&self) -> Vec<ClusterCandidate> {
        self.state
            .lock()
            .expect("chitchat discovery state poisoned")
            .candidates
            .values()
            .cloned()
            .collect()
    }

    /// Return observed discovery events.
    pub fn events(&self) -> Vec<ClusterDiscoveryEvent> {
        self.state
            .lock()
            .expect("chitchat discovery state poisoned")
            .events
            .iter()
            .cloned()
            .collect()
    }

    /// Return the latest materialized liveness state by node id.
    pub fn liveness(&self) -> BTreeMap<ClusterNodeId, ClusterDiscoveryLiveness> {
        self.state
            .lock()
            .expect("chitchat discovery state poisoned")
            .liveness
            .clone()
    }

    /// Run a test scenario while the failure detector lock is held.
    #[cfg(feature = "test-util")]
    #[doc(hidden)]
    pub async fn with_detector_locked<R>(&self, scenario: impl FnOnce() -> R) -> R {
        let _detector = self.chitchat.lock().await;
        scenario()
    }

    /// Sample the latest live generation, or the latest dead generation if no
    /// instance is live. An absent node is unknown. A busy detector returns `None`.
    pub fn try_drain_peer_observations(
        &self,
    ) -> Option<BTreeMap<ClusterNodeId, DrainPeerObservation>> {
        let chitchat = self.chitchat.try_lock().ok()?;
        let mut latest = BTreeMap::new();
        let instances = chitchat
            .live_nodes()
            .map(|id| (id, true))
            .chain(chitchat.dead_nodes().map(|id| (id, false)));
        for (id, live) in instances {
            let newest = latest.entry(id.node_id.as_ref()).or_insert((id, live));
            if (live, id.generation_id) > (newest.1, newest.0.generation_id) {
                *newest = (id, live);
            }
        }
        Some(
            latest
                .into_values()
                .map(|(id, live)| {
                    let state = chitchat.node_state(id);
                    let generation = state
                        .and_then(|state| parse_generation(state.get(KEY_GENERATION)))
                        .unwrap_or_else(|| ClusterGeneration::new(id.generation_id));
                    let observation = if live {
                        let ineligible = state.is_some_and(|state| {
                            state
                                .get(KEY_ROLE)
                                .and_then(parse_role)
                                .is_some_and(|role| role != ClusterRole::Member)
                                || state.get(KEY_LIFECYCLE) == Some(LIFECYCLE_LEAVING)
                        });
                        DrainPeerObservation::Live {
                            generation,
                            ineligible,
                        }
                    } else {
                        DrainPeerObservation::Dead(generation)
                    };
                    (ClusterNodeId::from(id.node_id.as_ref()), observation)
                })
                .collect(),
        )
    }

    /// Check the failure detector for this exact generation. A live instance
    /// of the same node (even a different generation) or an unavailable
    /// detector makes the result inconclusive.
    pub fn generation_death(
        &self,
        node: &ClusterNodeId,
        generation: ClusterGeneration,
    ) -> Option<GenerationDeath> {
        let chitchat = self.chitchat.try_lock().ok()?;
        if chitchat
            .live_nodes()
            .any(|id| id.node_id.as_ref() == node.as_str())
        {
            return None;
        }
        let mut dead = chitchat.dead_nodes().filter(|id| {
            id.node_id.as_ref() == node.as_str() && id.generation_id == generation.value()
        });
        let exact = dead.next()?;
        if dead.next().is_some() {
            return None;
        }
        let (newest_generation, newest_heartbeat) = chitchat
            .node_states()
            .iter()
            .filter(|(id, _)| id.node_id.as_ref() == node.as_str())
            .map(|(id, state)| (id.generation_id, u64::from(state.heartbeat())))
            .max()?;
        Some(GenerationDeath {
            heartbeat: chitchat.node_state(exact)?.heartbeat().into(),
            newest_generation,
            newest_heartbeat,
        })
    }

    /// Ask this node to gossip with a specific peer immediately.
    pub fn gossip_once(&self, addr: SocketAddr) -> CacheResult<()> {
        self.handle.gossip(addr).map_err(to_cache_error)
    }

    /// Return one local chitchat key-value for diagnostics and tests.
    pub async fn local_value(&self, key: &str) -> Option<String> {
        self.chitchat
            .lock()
            .await
            .self_node_state()
            .get(key)
            .map(ToOwned::to_owned)
    }

    /// Publish a generation-safe graceful-leave marker in local chitchat state.
    ///
    /// The marker is advisory discovery metadata. Authoritative leave still
    /// belongs to the configured HydraCache control plane, but remote discovery
    /// nodes can observe this marker and distinguish an intentional leave from
    /// ordinary suspect/dead failure detection.
    ///
    /// ```no_run
    /// # use std::net::SocketAddr;
    /// # use hydracache::{ClusterGeneration, ClusterRole};
    /// # use hydracache_cluster_chitchat::{ChitchatDiscovery, ChitchatDiscoveryConfig};
    /// # #[tokio::main]
    /// # async fn main() -> hydracache::CacheResult<()> {
    /// let discovery = ChitchatDiscovery::spawn_udp(
    ///     ChitchatDiscoveryConfig::new(
    ///         "orders",
    ///         "member-a",
    ///         ClusterGeneration::new(7),
    ///         "127.0.0.1:7000".parse::<SocketAddr>().unwrap(),
    ///     ),
    /// )
    /// .await?;
    ///
    /// discovery
    ///     .mark_leaving("member-a", ClusterGeneration::new(7), ClusterRole::Member)
    ///     .await?;
    /// # Ok(())
    /// # }
    /// ```
    pub async fn mark_leaving(
        &self,
        node_id: impl Into<ClusterNodeId>,
        generation: ClusterGeneration,
        role: ClusterRole,
    ) -> CacheResult<()> {
        let node_id = node_id.into();
        if node_id.as_str() != self.chitchat_id.node_id.as_ref() {
            return Err(CacheError::Backend(format!(
                "chitchat leave marker can only be written by local node {}; attempted {}",
                self.chitchat_id.node_id, node_id
            )));
        }
        if role == ClusterRole::Local {
            return Err(CacheError::Backend(
                "local caches do not publish chitchat leave markers".to_owned(),
            ));
        }

        let mut chitchat = self.chitchat.lock().await;
        let node_state = chitchat.self_node_state();
        reject_stale_leave_generation(node_state, generation)?;

        node_state.set(KEY_ROLE, role_to_str(role));
        node_state.set(KEY_GENERATION, generation.value().to_string());
        node_state.set(KEY_LIFECYCLE, LIFECYCLE_LEAVING);
        node_state.set(KEY_LEFT_GENERATION, generation.value().to_string());
        node_state.set(KEY_LEFT_ROLE, role_to_str(role));

        record_leave_marker(self.state.clone(), node_id, generation, role);
        Ok(())
    }

    async fn announce_candidate(&self, mut candidate: ClusterCandidate) -> CacheResult<()> {
        candidate
            .metadata
            .entry("discovery.adapter".to_owned())
            .or_insert_with(|| "chitchat".to_owned());
        candidate
            .metadata
            .insert(METADATA_LIFECYCLE.to_owned(), LIFECYCLE_ACTIVE.to_owned());
        candidate.metadata.remove(METADATA_LEFT_GENERATION);
        candidate.metadata.remove(METADATA_LEFT_ROLE);

        self.chitchat
            .lock()
            .await
            .self_node_state()
            .set(KEY_ADAPTER, "chitchat");
        write_candidate_to_chitchat(self.chitchat.clone(), &candidate).await;
        record_candidate(self.state.clone(), candidate);
        Ok(())
    }

    fn push_event(&self, event: ClusterDiscoveryEvent) {
        let mut state = self
            .state
            .lock()
            .expect("chitchat discovery state poisoned");
        record_event(&mut state, event);
    }
}

#[async_trait::async_trait]
impl ClusterDiscovery for ChitchatDiscovery {
    async fn announce(&self, candidate: ClusterCandidate) -> CacheResult<()> {
        self.announce_candidate(candidate).await
    }

    async fn mark_live(&self, node_id: ClusterNodeId) -> CacheResult<()> {
        self.push_event(ClusterDiscoveryEvent::MemberLive(node_id));
        Ok(())
    }

    async fn mark_suspect(&self, node_id: ClusterNodeId) -> CacheResult<()> {
        self.push_event(ClusterDiscoveryEvent::MemberSuspect(node_id));
        Ok(())
    }

    async fn mark_dead(&self, node_id: ClusterNodeId) -> CacheResult<()> {
        self.push_event(ClusterDiscoveryEvent::MemberDead(node_id));
        Ok(())
    }

    fn candidates(&self) -> Vec<ClusterCandidate> {
        ChitchatDiscovery::candidates(self)
    }

    fn events(&self) -> Vec<ClusterDiscoveryEvent> {
        ChitchatDiscovery::events(self)
    }

    fn liveness(&self) -> BTreeMap<ClusterNodeId, ClusterDiscoveryLiveness> {
        ChitchatDiscovery::liveness(self)
    }
}

async fn write_candidate_to_chitchat(
    chitchat: Arc<TokioMutex<Chitchat>>,
    candidate: &ClusterCandidate,
) {
    let mut chitchat = chitchat.lock().await;
    let node_state = chitchat.self_node_state();
    node_state.set(KEY_ROLE, role_to_str(candidate.role));
    node_state.set(KEY_GENERATION, candidate.generation.value().to_string());
    node_state.set(KEY_LIFECYCLE, LIFECYCLE_ACTIVE);
    set_optional(
        node_state,
        KEY_ENDPOINT_CONTROL,
        candidate.endpoints.control.as_deref(),
    );
    set_optional(
        node_state,
        KEY_ENDPOINT_INVALIDATION,
        candidate.endpoints.invalidation.as_deref(),
    );
    set_optional(
        node_state,
        KEY_ENDPOINT_DIAGNOSTICS,
        candidate.endpoints.diagnostics.as_deref(),
    );
    for (key, value) in &candidate.metadata {
        node_state.set(format!("{KEY_METADATA_PREFIX}{key}"), value);
    }
}

fn reject_stale_leave_generation(
    node_state: &NodeState,
    generation: ClusterGeneration,
) -> CacheResult<()> {
    if let Some(active_generation) = parse_generation(node_state.get(KEY_GENERATION)) {
        if generation < active_generation {
            return Err(CacheError::Backend(format!(
                "stale chitchat leave marker rejected: marker generation {} is older than active generation {}",
                generation.value(),
                active_generation.value()
            )));
        }
    }
    if let Some(left_generation) = parse_generation(node_state.get(KEY_LEFT_GENERATION)) {
        if generation < left_generation {
            return Err(CacheError::Backend(format!(
                "stale chitchat leave marker rejected: marker generation {} is older than previous leave generation {}",
                generation.value(),
                left_generation.value()
            )));
        }
    }
    Ok(())
}

fn set_optional(node_state: &mut NodeState, key: &str, value: Option<&str>) {
    if let Some(value) = value {
        node_state.set(key, value);
    }
}

fn spawn_live_node_watcher(chitchat: Arc<TokioMutex<Chitchat>>, state: Arc<Mutex<DiscoveryState>>) {
    tokio::spawn(async move {
        let mut live_nodes = {
            let chitchat = chitchat.lock().await;
            chitchat.live_nodes_watcher()
        };

        while live_nodes.changed().await.is_ok() {
            let candidates = live_nodes
                .borrow()
                .iter()
                .filter_map(|(chitchat_id, node_state)| {
                    candidate_from_node(chitchat_id, node_state)
                })
                .collect::<Vec<_>>();

            let mut state = state.lock().expect("chitchat discovery state poisoned");
            for candidate in candidates {
                record_event(
                    &mut state,
                    ClusterDiscoveryEvent::MemberLive(candidate.node_id.clone()),
                );
                state
                    .candidates
                    .insert(candidate.node_id.clone(), candidate);
            }
        }
    });
}

fn record_candidate(state: Arc<Mutex<DiscoveryState>>, candidate: ClusterCandidate) {
    let mut state = state.lock().expect("chitchat discovery state poisoned");
    record_event(
        &mut state,
        ClusterDiscoveryEvent::CandidateSeen(candidate.clone()),
    );
    state
        .candidates
        .insert(candidate.node_id.clone(), candidate);
}

fn record_leave_marker(
    state: Arc<Mutex<DiscoveryState>>,
    node_id: ClusterNodeId,
    generation: ClusterGeneration,
    role: ClusterRole,
) {
    let mut state = state.lock().expect("chitchat discovery state poisoned");
    {
        let candidate = state
            .candidates
            .entry(node_id.clone())
            .or_insert_with(|| match role {
                ClusterRole::Member => ClusterCandidate::member(node_id.clone()),
                ClusterRole::Client => ClusterCandidate::client(node_id.clone()),
                ClusterRole::Local => ClusterCandidate::client(node_id.clone()),
            });
        candidate.generation = generation;
        candidate.role = role;
        candidate
            .metadata
            .insert(METADATA_LIFECYCLE.to_owned(), LIFECYCLE_LEAVING.to_owned());
        candidate.metadata.insert(
            METADATA_LEFT_GENERATION.to_owned(),
            generation.value().to_string(),
        );
        candidate
            .metadata
            .insert(METADATA_LEFT_ROLE.to_owned(), role_to_str(role).to_owned());
    }
    record_event(
        &mut state,
        ClusterDiscoveryEvent::MemberLeaving {
            node_id,
            generation,
            role,
        },
    );
}

fn record_event(state: &mut DiscoveryState, event: ClusterDiscoveryEvent) {
    match &event {
        ClusterDiscoveryEvent::MemberLive(node_id) => {
            state
                .liveness
                .insert(node_id.clone(), ClusterDiscoveryLiveness::Live);
        }
        ClusterDiscoveryEvent::MemberSuspect(node_id) => {
            state
                .liveness
                .insert(node_id.clone(), ClusterDiscoveryLiveness::Suspect);
        }
        ClusterDiscoveryEvent::MemberDead(node_id) => {
            state
                .liveness
                .insert(node_id.clone(), ClusterDiscoveryLiveness::Dead);
        }
        ClusterDiscoveryEvent::CandidateSeen(_) | ClusterDiscoveryEvent::MemberLeaving { .. } => {}
    }
    if state.events.len() == MAX_DISCOVERY_EVENTS {
        state.events.pop_front();
    }
    state.events.push_back(event);
}

fn candidate_from_node(
    chitchat_id: &ChitchatId,
    node_state: &NodeState,
) -> Option<ClusterCandidate> {
    let role = parse_role(node_state.get(KEY_ROLE)?)?;
    let generation = parse_generation(node_state.get(KEY_GENERATION))
        .unwrap_or_else(|| ClusterGeneration::new(chitchat_id.generation_id));
    let mut candidate = match role {
        ClusterRole::Member => ClusterCandidate::member(chitchat_id.node_id.to_string()),
        ClusterRole::Client => ClusterCandidate::client(chitchat_id.node_id.to_string()),
        ClusterRole::Local => return None,
    }
    .generation(generation)
    .endpoints(ClusterEndpoints {
        control: node_state.get(KEY_ENDPOINT_CONTROL).map(ToOwned::to_owned),
        invalidation: node_state
            .get(KEY_ENDPOINT_INVALIDATION)
            .map(ToOwned::to_owned),
        diagnostics: node_state
            .get(KEY_ENDPOINT_DIAGNOSTICS)
            .map(ToOwned::to_owned),
    });

    for (key, value) in node_state.key_values() {
        if let Some(metadata_key) = key.strip_prefix(KEY_METADATA_PREFIX) {
            candidate
                .metadata
                .insert(metadata_key.to_owned(), value.to_owned());
        }
    }
    if let Some(lifecycle) = node_state.get(KEY_LIFECYCLE) {
        candidate
            .metadata
            .insert(METADATA_LIFECYCLE.to_owned(), lifecycle.to_owned());
        if lifecycle == LIFECYCLE_LEAVING {
            copy_node_state_metadata(
                node_state,
                &mut candidate,
                KEY_LEFT_GENERATION,
                METADATA_LEFT_GENERATION,
            );
            copy_node_state_metadata(
                node_state,
                &mut candidate,
                KEY_LEFT_ROLE,
                METADATA_LEFT_ROLE,
            );
        }
    }
    candidate
        .metadata
        .entry("discovery.adapter".to_owned())
        .or_insert_with(|| "chitchat".to_owned());
    Some(candidate)
}

fn parse_generation(value: Option<&str>) -> Option<ClusterGeneration> {
    value
        .and_then(|value| value.parse::<u64>().ok())
        .map(ClusterGeneration::new)
}

fn copy_node_state_metadata(
    node_state: &NodeState,
    candidate: &mut ClusterCandidate,
    node_state_key: &str,
    metadata_key: &str,
) {
    if let Some(value) = node_state.get(node_state_key) {
        candidate
            .metadata
            .insert(metadata_key.to_owned(), value.to_owned());
    }
}

fn role_to_str(role: ClusterRole) -> &'static str {
    match role {
        ClusterRole::Local => "local",
        ClusterRole::Client => "client",
        ClusterRole::Member => "member",
    }
}

fn parse_role(value: &str) -> Option<ClusterRole> {
    match value {
        "client" => Some(ClusterRole::Client),
        "member" => Some(ClusterRole::Member),
        "local" => Some(ClusterRole::Local),
        _ => None,
    }
}

fn to_cache_error(error: impl std::fmt::Display) -> CacheError {
    CacheError::Backend(format!("chitchat discovery failed: {error}"))
}

#[cfg(test)]
mod tests {
    use std::time::Instant;

    use chitchat::transport::ChannelTransport;
    use hydracache::{ClusterDiscovery, ClusterEndpoints};
    use tokio::time::{sleep, timeout};

    use super::*;

    fn addr(port: u16) -> SocketAddr {
        ([127, 0, 0, 1], port).into()
    }

    fn config(port: u16, node: &str) -> ChitchatDiscoveryConfig {
        ChitchatDiscoveryConfig::new(
            "orders",
            node,
            ClusterGeneration::new(port as u64),
            addr(port),
        )
        .gossip_interval(Duration::from_millis(20))
    }

    #[tokio::test]
    async fn plan026_discovery_tracks_exact_generation() {
        async fn wait_for(stage: &str, mut condition: impl AsyncFnMut() -> bool) {
            let result = timeout(Duration::from_secs(50), async {
                while !condition().await {
                    sleep(Duration::from_millis(20)).await;
                }
            })
            .await;
            assert!(result.is_ok(), "Chitchat detector did not reach {stage}");
        }

        let transport = ChannelTransport::default();
        let observer_config = config(47_060, "observer");
        let source_config =
            |port| config(port, "source").seed_node(observer_config.listen_addr().to_string());
        let observer = ChitchatDiscovery::spawn_with_transport(observer_config.clone(), &transport)
            .await
            .unwrap();
        let source = ChitchatDiscovery::spawn_with_transport(source_config(47_061), &transport)
            .await
            .unwrap();
        let id = source.chitchat_id().clone();
        let node = ClusterNodeId::new(id.node_id.as_ref());
        let generation = ClusterGeneration::new(id.generation_id);
        let live = async || {
            observer
                .chitchat
                .lock()
                .await
                .live_nodes()
                .any(|peer| peer == &id)
        };
        let dead = async || {
            observer
                .chitchat
                .lock()
                .await
                .dead_nodes()
                .any(|peer| peer == &id)
        };
        wait_for("initial Live", async || {
            source.gossip_once(observer_config.listen_addr()).unwrap();
            live().await
        })
        .await;
        assert!(!dead().await);
        assert!(observer.generation_death(&node, generation).is_none());
        println!("observed exact source generation {} Live", id.generation_id);
        sleep(Duration::from_millis(300)).await;

        transport
            .remove_link(observer_config.listen_addr(), id.gossip_advertise_addr)
            .await;
        wait_for("Dead after gossip isolation", dead).await;
        assert!(!live().await);
        let isolated = observer.generation_death(&node, generation).unwrap();
        assert!(observer
            .generation_death(&node, ClusterGeneration::new(id.generation_id + 1))
            .is_none());
        println!(
            "observed exact source generation {} transition Live -> Dead",
            id.generation_id
        );

        transport
            .add_link(observer_config.listen_addr(), id.gossip_advertise_addr)
            .await;
        wait_for("same generation Live after gossip reconnects", async || {
            source.gossip_once(observer_config.listen_addr()).unwrap();
            live().await
        })
        .await;
        assert!(!dead().await);
        assert!(observer.generation_death(&node, generation).is_none());
        println!("same generation returned to Live");

        drop(source);
        wait_for("Dead after source stops", dead).await;
        assert!(
            observer
                .generation_death(&node, generation)
                .unwrap()
                .heartbeat
                > isolated.heartbeat
        );
        let restarted = ChitchatDiscovery::spawn_with_transport(source_config(47_062), &transport)
            .await
            .unwrap();
        let next = restarted.chitchat_id();
        wait_for("new generation Live", async || {
            restarted
                .gossip_once(observer_config.listen_addr())
                .unwrap();
            observer
                .chitchat
                .lock()
                .await
                .live_nodes()
                .any(|peer| peer == next)
        })
        .await;
        assert_eq!(id.node_id, next.node_id);
        assert_ne!(id.generation_id, next.generation_id);
        assert!(!live().await);
        assert!(observer.generation_death(&node, generation).is_none());
        println!("new source generation {} is Live", next.generation_id);
    }

    #[test]
    fn config_builds_chitchat_identity_with_generation() {
        let config = ChitchatDiscoveryConfig::new(
            "orders",
            "member-a",
            ClusterGeneration::new(42),
            addr(47_001),
        )
        .seed_node("127.0.0.1:47000");

        let id = config.chitchat_id();

        assert_eq!(config.cluster_id(), "orders");
        assert_eq!(config.node_id().as_str(), "member-a");
        assert_eq!(config.generation(), ClusterGeneration::new(42));
        assert_eq!(config.listen_addr(), addr(47_001));
        assert_eq!(config.seed_nodes_value(), &["127.0.0.1:47000".to_owned()]);
        assert_eq!(id.node_id.as_ref(), "member-a");
        assert_eq!(id.generation_id, 42);
    }

    #[test]
    fn config_builder_setters_feed_chitchat_config() {
        let config = ChitchatDiscoveryConfig::new(
            "orders",
            "member-a",
            ClusterGeneration::new(43),
            addr(47_002),
        )
        .gossip_advertise_addr(addr(48_002))
        .seed_node("127.0.0.1:47001")
        .seed_nodes(["127.0.0.1:47002", "127.0.0.1:47003"])
        .gossip_interval(Duration::from_millis(33))
        .marked_for_deletion_grace_period(Duration::from_secs(7))
        .failure_detector_config(FailureDetectorConfig::default());

        let id = config.chitchat_id();
        assert_eq!(id.node_id.as_ref(), "member-a");
        assert_eq!(id.generation_id, 43);
        assert_eq!(id.gossip_advertise_addr, addr(48_002));
        assert_eq!(
            config.seed_nodes_value(),
            &["127.0.0.1:47002".to_owned(), "127.0.0.1:47003".to_owned()]
        );

        let chitchat_config = config.into_chitchat_config();
        assert_eq!(chitchat_config.cluster_id, "orders");
        assert_eq!(chitchat_config.gossip_interval, Duration::from_millis(33));
        assert_eq!(
            chitchat_config.marked_for_deletion_grace_period,
            Duration::from_secs(7)
        );
    }

    #[test]
    fn discovery_liveness_map_tracks_latest_state() {
        let mut state = DiscoveryState::default();
        let node = ClusterNodeId::from("member-a");

        record_event(&mut state, ClusterDiscoveryEvent::MemberLive(node.clone()));
        assert_eq!(
            state.liveness.get(&node),
            Some(&ClusterDiscoveryLiveness::Live)
        );

        record_event(
            &mut state,
            ClusterDiscoveryEvent::MemberSuspect(node.clone()),
        );
        assert_eq!(
            state.liveness.get(&node),
            Some(&ClusterDiscoveryLiveness::Suspect)
        );

        record_event(&mut state, ClusterDiscoveryEvent::MemberDead(node.clone()));
        assert_eq!(
            state.liveness.get(&node),
            Some(&ClusterDiscoveryLiveness::Dead)
        );
    }

    #[test]
    fn discovery_event_journal_is_bounded() {
        let mut state = DiscoveryState::default();

        for index in 0..(MAX_DISCOVERY_EVENTS + 10) {
            record_event(
                &mut state,
                ClusterDiscoveryEvent::MemberLive(ClusterNodeId::from(format!("member-{index}"))),
            );
        }

        assert_eq!(state.events.len(), MAX_DISCOVERY_EVENTS);
        assert!(matches!(
            state.events.front(),
            Some(ClusterDiscoveryEvent::MemberLive(node_id))
                if node_id.as_str() == "member-10"
        ));
        assert!(matches!(
            state.events.back(),
            Some(ClusterDiscoveryEvent::MemberLive(node_id))
                if node_id.as_str() == "member-1033"
        ));
    }

    #[tokio::test]
    async fn announce_writes_candidate_to_real_chitchat_state() {
        let transport = ChannelTransport::default();
        let discovery =
            ChitchatDiscovery::spawn_with_transport(config(47_011, "member-a"), &transport)
                .await
                .unwrap();

        discovery
            .announce(
                ClusterCandidate::member("member-a")
                    .generation(ClusterGeneration::new(47_011))
                    .endpoints(ClusterEndpoints::new().control("127.0.0.1:7000"))
                    .metadata("zone", "eu"),
            )
            .await
            .unwrap();

        assert_eq!(
            discovery.local_value(KEY_ROLE).await.as_deref(),
            Some("member")
        );
        assert_eq!(
            discovery.local_value(KEY_ENDPOINT_CONTROL).await.as_deref(),
            Some("127.0.0.1:7000")
        );
        assert_eq!(
            discovery
                .local_value(&format!("{KEY_METADATA_PREFIX}zone"))
                .await
                .as_deref(),
            Some("eu")
        );
        assert_eq!(discovery.candidates().len(), 1);
        assert!(matches!(
            discovery.events().first(),
            Some(ClusterDiscoveryEvent::CandidateSeen(candidate))
                if candidate.node_id.as_str() == "member-a"
        ));
    }

    #[tokio::test]
    async fn leave_marker_is_written_to_local_chitchat_state() {
        let transport = ChannelTransport::default();
        let discovery =
            ChitchatDiscovery::spawn_with_transport(config(47_012, "member-a"), &transport)
                .await
                .unwrap();

        discovery
            .announce(
                ClusterCandidate::member("member-a").generation(ClusterGeneration::new(47_012)),
            )
            .await
            .unwrap();
        discovery
            .mark_leaving(
                "member-a",
                ClusterGeneration::new(47_012),
                ClusterRole::Member,
            )
            .await
            .unwrap();

        assert_eq!(
            discovery.local_value(KEY_LIFECYCLE).await.as_deref(),
            Some(LIFECYCLE_LEAVING)
        );
        assert_eq!(
            discovery.local_value(KEY_LEFT_GENERATION).await.as_deref(),
            Some("47012")
        );
        assert_eq!(
            discovery.local_value(KEY_LEFT_ROLE).await.as_deref(),
            Some("member")
        );
        let candidate = discovery
            .candidates()
            .into_iter()
            .find(|candidate| candidate.node_id.as_str() == "member-a")
            .expect("candidate should remain visible after graceful leave");
        assert_eq!(
            candidate
                .metadata
                .get(METADATA_LIFECYCLE)
                .map(String::as_str),
            Some(LIFECYCLE_LEAVING)
        );
        assert!(discovery.events().iter().any(|event| {
            matches!(
                event,
                ClusterDiscoveryEvent::MemberLeaving { node_id, generation, role }
                    if node_id.as_str() == "member-a"
                        && *generation == ClusterGeneration::new(47_012)
                        && *role == ClusterRole::Member
            )
        }));
    }

    #[tokio::test]
    async fn stale_leave_marker_cannot_overwrite_newer_generation() {
        let transport = ChannelTransport::default();
        let discovery =
            ChitchatDiscovery::spawn_with_transport(config(47_013, "member-a"), &transport)
                .await
                .unwrap();

        discovery
            .announce(ClusterCandidate::member("member-a").generation(ClusterGeneration::new(3)))
            .await
            .unwrap();

        let error = discovery
            .mark_leaving("member-a", ClusterGeneration::new(2), ClusterRole::Member)
            .await
            .unwrap_err();

        assert!(error
            .to_string()
            .contains("stale chitchat leave marker rejected"));
        assert_eq!(
            discovery.local_value(KEY_LIFECYCLE).await.as_deref(),
            Some(LIFECYCLE_ACTIVE)
        );
    }

    #[tokio::test]
    async fn leave_marker_rejects_wrong_node_and_local_role() {
        let transport = ChannelTransport::default();
        let discovery =
            ChitchatDiscovery::spawn_with_transport(config(47_017, "member-a"), &transport)
                .await
                .unwrap();

        discovery
            .announce(
                ClusterCandidate::member("member-a").generation(ClusterGeneration::new(47_017)),
            )
            .await
            .unwrap();

        let wrong_node = discovery
            .mark_leaving(
                "member-b",
                ClusterGeneration::new(47_017),
                ClusterRole::Member,
            )
            .await
            .unwrap_err();
        assert!(wrong_node
            .to_string()
            .contains("can only be written by local node"));

        let local_role = discovery
            .mark_leaving(
                "member-a",
                ClusterGeneration::new(47_017),
                ClusterRole::Local,
            )
            .await
            .unwrap_err();
        assert!(local_role
            .to_string()
            .contains("local caches do not publish"));
    }

    #[tokio::test]
    async fn remote_discovery_observes_leave_marker_metadata() {
        let transport = ChannelTransport::default();
        let first = ChitchatDiscovery::spawn_with_transport(config(47_014, "member-a"), &transport)
            .await
            .unwrap();
        let second = ChitchatDiscovery::spawn_with_transport(
            config(47_015, "client-a").seed_node("127.0.0.1:47014"),
            &transport,
        )
        .await
        .unwrap();

        first
            .announce(
                ClusterCandidate::member("member-a").generation(ClusterGeneration::new(47_014)),
            )
            .await
            .unwrap();
        first
            .mark_leaving(
                "member-a",
                ClusterGeneration::new(47_014),
                ClusterRole::Member,
            )
            .await
            .unwrap();

        first.gossip_once(addr(47_015)).unwrap();
        second.gossip_once(addr(47_014)).unwrap();

        wait_until(Duration::from_secs(2), || {
            second.candidates().iter().any(|candidate| {
                candidate.node_id.as_str() == "member-a"
                    && candidate
                        .metadata
                        .get(METADATA_LIFECYCLE)
                        .is_some_and(|value| value == LIFECYCLE_LEAVING)
            })
        })
        .await;

        let remote = second
            .candidates()
            .into_iter()
            .find(|candidate| candidate.node_id.as_str() == "member-a")
            .expect("remote candidate should be present");
        assert_eq!(
            remote
                .metadata
                .get(METADATA_LEFT_GENERATION)
                .map(String::as_str),
            Some("47014")
        );
        assert_eq!(
            remote.metadata.get(METADATA_LEFT_ROLE).map(String::as_str),
            Some("member")
        );
    }

    #[tokio::test]
    async fn newer_rejoin_supersedes_leave_marker() {
        let transport = ChannelTransport::default();
        let discovery =
            ChitchatDiscovery::spawn_with_transport(config(47_016, "member-a"), &transport)
                .await
                .unwrap();

        discovery
            .announce(ClusterCandidate::member("member-a").generation(ClusterGeneration::new(2)))
            .await
            .unwrap();
        discovery
            .mark_leaving("member-a", ClusterGeneration::new(2), ClusterRole::Member)
            .await
            .unwrap();
        discovery
            .announce(ClusterCandidate::member("member-a").generation(ClusterGeneration::new(3)))
            .await
            .unwrap();

        assert_eq!(
            discovery.local_value(KEY_LIFECYCLE).await.as_deref(),
            Some(LIFECYCLE_ACTIVE)
        );
        assert_eq!(
            discovery.local_value(KEY_GENERATION).await.as_deref(),
            Some("3")
        );
        let candidate = discovery
            .candidates()
            .into_iter()
            .find(|candidate| candidate.node_id.as_str() == "member-a")
            .expect("candidate should be visible after rejoin");
        assert_eq!(candidate.generation, ClusterGeneration::new(3));
        assert_eq!(
            candidate
                .metadata
                .get(METADATA_LIFECYCLE)
                .map(String::as_str),
            Some(LIFECYCLE_ACTIVE)
        );
        assert!(!candidate.metadata.contains_key(METADATA_LEFT_GENERATION));
    }

    #[tokio::test]
    async fn chitchat_gossip_discovers_remote_candidate() {
        let transport = ChannelTransport::default();
        let first = ChitchatDiscovery::spawn_with_transport(config(47_021, "member-a"), &transport)
            .await
            .unwrap();
        let second = ChitchatDiscovery::spawn_with_transport(
            config(47_022, "client-a").seed_node("127.0.0.1:47021"),
            &transport,
        )
        .await
        .unwrap();

        first
            .announce(
                ClusterCandidate::member("member-a").generation(ClusterGeneration::new(47_021)),
            )
            .await
            .unwrap();
        second
            .announce(
                ClusterCandidate::client("client-a").generation(ClusterGeneration::new(47_022)),
            )
            .await
            .unwrap();
        second.gossip_once(addr(47_021)).unwrap();

        wait_until(Duration::from_secs(2), || {
            first
                .candidates()
                .iter()
                .any(|candidate| candidate.node_id.as_str() == "client-a")
        })
        .await;

        let remote = first
            .candidates()
            .into_iter()
            .find(|candidate| candidate.node_id.as_str() == "client-a")
            .expect("remote candidate should be present");
        assert_eq!(remote.role, ClusterRole::Client);
        assert_eq!(remote.generation, ClusterGeneration::new(47_022));
        assert_eq!(
            remote.metadata.get("discovery.adapter").map(String::as_str),
            Some("chitchat")
        );
        assert!(format!("{first:?}").contains("ChitchatDiscovery"));
    }

    #[tokio::test]
    async fn f1c_drain_snapshot_marks_leaving_member_even_while_gossip_is_live() {
        let transport = ChannelTransport::default();
        let discovery =
            ChitchatDiscovery::spawn_with_transport(config(47_031, "member-a"), &transport)
                .await
                .unwrap();
        let node = ClusterNodeId::from("member-a");
        let generation = ClusterGeneration::new(47_031);
        discovery
            .announce(
                ClusterCandidate::member(node.clone())
                    .generation(generation)
                    .endpoints(ClusterEndpoints::new().control("127.0.0.1:47031")),
            )
            .await
            .unwrap();
        discovery.mark_live(node.clone()).await.unwrap();
        assert_eq!(
            discovery.try_drain_peer_observations().unwrap()[&node],
            DrainPeerObservation::Live {
                generation,
                ineligible: false
            }
        );
        discovery
            .mark_leaving(node.clone(), generation, ClusterRole::Member)
            .await
            .unwrap();
        assert_eq!(discovery.liveness()[&node], ClusterDiscoveryLiveness::Live);
        assert_eq!(
            discovery.try_drain_peer_observations().unwrap()[&node],
            DrainPeerObservation::Live {
                generation,
                ineligible: true
            }
        );
    }

    async fn wait_until(timeout_after: Duration, mut condition: impl FnMut() -> bool) {
        timeout(timeout_after, async {
            let started = Instant::now();
            loop {
                if condition() {
                    return;
                }
                assert!(started.elapsed() < timeout_after);
                sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("condition should become true");
    }
}
