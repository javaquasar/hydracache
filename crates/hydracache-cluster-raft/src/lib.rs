//! raft-rs metadata control-plane runtime for HydraCache cluster mode.
//!
//! The base `hydracache` crate exposes a transport-neutral
//! [`hydracache::ClusterControlPlane`] trait. This crate plugs a real
//! `raft-rs` [`raft::RawNode`] behind that trait while keeping the local cache
//! crate free from Raft dependencies.
//!
//! The embedded default can run single-node and in-memory, while the standalone
//! server opens the feature-gated sled store for process-restart durability.
//! Both paths drive the real raft-rs lifecycle: campaign, propose, `Ready`,
//! stable-log append, and committed-entry application.
//!
//! Applied commands are stored as [`RaftMetadataCommandEnvelope`] values with a
//! stable command id. Duplicate command ids are reported as
//! [`RaftCommandStatus::Duplicate`], and materialized membership changes happen
//! only after a successful Raft commit. [`RaftMetadataRuntime::export_snapshot`]
//! and [`RaftMetadataRuntime::from_snapshot`] provide an in-memory recovery
//! boundary for tests and demos.
//!
//! ## Bridging Discovery To Raft Metadata
//!
//! The cluster composition is deliberately split:
//!
//! - `hydracache-cluster-chitchat` discovers member/client candidates.
//! - [`hydracache::ClusterAdmissionBridge`] polls those candidates.
//! - `RaftMetadataRuntime` commits accepted membership metadata.
//!
//! ```no_run
//! use std::net::SocketAddr;
//! use std::sync::Arc;
//!
//! use hydracache::{
//!     ClusterAdmissionBridge, ClusterCandidate, ClusterGeneration,
//!     ClusterDiscovery,
//! };
//! use hydracache_cluster_chitchat::{ChitchatDiscovery, ChitchatDiscoveryConfig};
//! use hydracache_cluster_raft::RaftMetadataRuntime;
//!
//! # #[tokio::main]
//! # async fn main() -> hydracache::CacheResult<()> {
//! let discovery = Arc::new(
//!     ChitchatDiscovery::spawn_udp(ChitchatDiscoveryConfig::new(
//!         "orders",
//!         "member-a",
//!         ClusterGeneration::new(1),
//!         "127.0.0.1:7000".parse::<SocketAddr>().unwrap(),
//!     ))
//!     .await?,
//! );
//! let control_plane = Arc::new(RaftMetadataRuntime::single_node("orders", 1)?);
//! let bridge = ClusterAdmissionBridge::new(discovery.clone(), control_plane.clone());
//!
//! discovery
//!     .announce(ClusterCandidate::member("member-a").generation(ClusterGeneration::new(1)))
//!     .await?;
//! bridge.run_once().await;
//!
//! assert_eq!(bridge.diagnostics().candidates_admitted, 1);
//! assert_eq!(control_plane.snapshot().commands_committed, 1);
//! # Ok(())
//! # }
//! ```
//!
//! # Example
//!
//! ```rust
//! use std::sync::Arc;
//!
//! use hydracache::{ClusterGeneration, HydraCache};
//! use hydracache_cluster_raft::RaftMetadataRuntime;
//!
//! # #[tokio::main]
//! # async fn main() -> hydracache::CacheResult<()> {
//! let control_plane = Arc::new(RaftMetadataRuntime::single_node("orders", 1)?);
//!
//! let member = HydraCache::member()
//!     .control_plane(control_plane.clone())
//!     .node_id("member-a")
//!     .generation(ClusterGeneration::new(1))
//!     .start()
//!     .await?;
//!
//! assert_eq!(member.cluster_diagnostics().unwrap().member_count, 1);
//! assert_eq!(control_plane.snapshot().commands_committed, 1);
//! # Ok(())
//! # }
//! ```

use std::collections::{BTreeMap, BTreeSet};
use std::fmt;
#[cfg(feature = "sled-log-store")]
use std::path::Path;
use std::sync::{Arc, Mutex};

use hydracache::{
    CacheError, CacheInvalidationBus, CacheResult, ClusterCandidate, ClusterControlPlane,
    ClusterDiagnostics, ClusterEpoch, ClusterGeneration, ClusterMember, ClusterMembershipEvent,
    ClusterMembershipSubscriber, ClusterNodeId, ClusterRole, InMemoryCluster, RaftMetadataCommand,
    RaftMetadataSnapshot,
};
#[cfg(test)]
mod drain_transfer_tests;
mod log_store;
#[cfg(feature = "od7-read-trace")]
#[doc(hidden)]
pub mod od7_epoch_trace;
#[cfg(feature = "od7-read-trace")]
#[doc(hidden)]
pub mod od7_raft_timing;
#[cfg(feature = "od7-read-trace")]
#[doc(hidden)]
pub mod od7_read_trace;
mod primary_rebalance;
mod read_index;

#[cfg(feature = "od7-read-trace")]
#[doc(hidden)]
pub use read_index::diagnostics::{
    ReadIndexAuthority, ReadIndexAuthorityChanges, ReadIndexCallerOutcome, ReadIndexDiagnostic,
    ReadIndexObservation, ReadIndexRetirement, ReadIndexRetirementReason,
};
#[cfg(feature = "od7-read-trace")]
#[doc(hidden)]
pub use read_index::put_continuity::{RaftPutDiagnostic, RaftPutObservation};
#[cfg(feature = "od7-read-trace")]
#[doc(hidden)]
pub use read_index::put_epoch_probe::{
    RaftPutEffectApplyObservation, RaftPutReplyProbe, RaftPutStartApplyObservation,
};
#[cfg(feature = "od7-read-trace")]
#[doc(hidden)]
pub use read_index::put_progress::RaftPutProgress;
#[cfg(feature = "od7-read-trace")]
#[doc(hidden)]
pub use read_index::RaftFenceTrace;

pub use read_index::put_continuity::{
    RaftPutCandidate, RaftPutCandidateRefusal, RaftPutCheck, RaftPutContinuation,
    RaftPutContinuationRefusal, RaftPutProposal, RaftPutRedelivery, RaftPutReplyCut, RaftPutWatch,
};
pub use read_index::{
    RaftFenceRefusal, RaftPrimaryCancelProposal, RaftReadIndexError, RaftReadIndexProof,
    RaftReadIndexRefresh, RaftReadIndexRequest, RaftValueWriteFence,
};

#[cfg(feature = "sled-log-store")]
pub use log_store::SledRaftLogStore;
#[cfg(feature = "durable-log")]
pub use log_store::{
    DurableControlPlaneCluster, DurableRaftLogDirectory, DurableRaftLogStore,
    RAFT_LOG_FORMAT_VERSION,
};
pub use log_store::{InMemoryRaftLogStore, RaftLogStore, RaftStoreError, RaftStoreResult};
#[cfg(feature = "test-failpoints")]
pub use log_store::{
    RaftStorageFaultController, RaftStorageFaultMode, RaftStorageFaultObservation,
    RaftStorageFaultOperation,
};

use raft::eraftpb::{
    ConfChange, ConfChangeType, ConfChangeV2, Entry, EntryType, Message as RaftMessage,
    MessageType, Snapshot,
};
use raft::protocompat::{PbMessage, PbMessageExt};
use raft::storage::Storage;
use raft::{Config, RawNode, SnapshotStatus, StateRole};
use serde::{Deserialize, Serialize};
use slog::{o, Logger};
use tokio::time::{sleep, Duration};

const FORWARDED_APPLY_WAIT_ATTEMPTS: usize = 500;
const FORWARDED_APPLY_WAIT_INTERVAL: Duration = Duration::from_millis(10);
const DEFAULT_MAX_SIZE_PER_MSG: u64 = 1024 * 1024;

/// Configuration for an embedded raft-rs metadata runtime.
#[derive(Debug, Clone)]
pub struct RaftMetadataRuntimeConfig {
    cluster_name: String,
    raft_node_id: u64,
    voters: Vec<u64>,
    auto_campaign: bool,
    election_tick: usize,
    heartbeat_tick: usize,
    max_size_per_msg: u64,
    max_inflight_msgs: usize,
    pre_vote: bool,
}

impl RaftMetadataRuntimeConfig {
    /// Build a single-node runtime configuration.
    pub fn single_node(cluster_name: impl Into<String>, raft_node_id: u64) -> Self {
        Self {
            cluster_name: cluster_name.into(),
            raft_node_id: raft_node_id.max(1),
            voters: vec![raft_node_id.max(1)],
            auto_campaign: true,
            election_tick: 10,
            heartbeat_tick: 3,
            max_size_per_msg: DEFAULT_MAX_SIZE_PER_MSG,
            max_inflight_msgs: 256,
            pre_vote: true,
        }
    }

    /// Build a runtime configuration for an explicitly bootstrapped voter set.
    pub fn multi_voter<I>(cluster_name: impl Into<String>, raft_node_id: u64, voters: I) -> Self
    where
        I: IntoIterator<Item = u64>,
    {
        let raft_node_id = raft_node_id.max(1);
        Self {
            cluster_name: cluster_name.into(),
            raft_node_id,
            voters: normalize_voters(raft_node_id, voters),
            auto_campaign: false,
            election_tick: 10,
            heartbeat_tick: 3,
            max_size_per_msg: DEFAULT_MAX_SIZE_PER_MSG,
            max_inflight_msgs: 256,
            pre_vote: true,
        }
    }

    /// Build a runtime configuration for a node joining an existing voter set.
    ///
    /// The local node is deliberately not added to `remote_voters`; it becomes
    /// a voter only after the existing leader commits a ConfChange for it.
    pub fn try_joining<I>(
        cluster_name: impl Into<String>,
        raft_node_id: u64,
        remote_voters: I,
    ) -> CacheResult<Self>
    where
        I: IntoIterator<Item = u64>,
    {
        let raft_node_id = raft_node_id.max(1);
        let voters = normalize_remote_voters(remote_voters);
        if voters.is_empty() {
            return Err(CacheError::Backend(
                "joining raft runtime requires at least one remote voter".to_owned(),
            ));
        }
        if voters.contains(&raft_node_id) {
            return Err(CacheError::Backend(format!(
                "joining raft runtime remote voters must not include local node {raft_node_id}"
            )));
        }
        Ok(Self {
            cluster_name: cluster_name.into(),
            raft_node_id,
            voters,
            auto_campaign: false,
            election_tick: 10,
            heartbeat_tick: 3,
            max_size_per_msg: DEFAULT_MAX_SIZE_PER_MSG,
            max_inflight_msgs: 256,
            pre_vote: true,
        })
    }

    /// Control whether the runtime campaigns during construction.
    pub fn auto_campaign(mut self, auto_campaign: bool) -> Self {
        self.auto_campaign = auto_campaign;
        self
    }

    /// Return the configured voter ids.
    pub fn voter_ids(&self) -> &[u64] {
        &self.voters
    }

    /// Set Raft election and heartbeat ticks.
    pub fn ticks(mut self, election_tick: usize, heartbeat_tick: usize) -> Self {
        self.election_tick = election_tick.max(2);
        self.heartbeat_tick = heartbeat_tick.max(1);
        self
    }

    /// Set the max bytes per Raft message.
    pub fn max_size_per_msg(mut self, size: u64) -> Self {
        self.max_size_per_msg = size.max(1);
        self
    }

    /// Set max inflight messages.
    pub fn max_inflight_msgs(mut self, value: usize) -> Self {
        self.max_inflight_msgs = value.max(1);
        self
    }

    /// Override raft pre-vote behavior for mixed-version compatibility tests.
    ///
    /// The production default is `true` starting with HydraCache 0.62.0.
    pub fn pre_vote(mut self, pre_vote: bool) -> Self {
        self.pre_vote = pre_vote;
        self
    }

    fn raft_config(&self) -> Config {
        #[cfg(feature = "test-failpoints")]
        fail::fail_point!("canary_raft_disable_prevote", |_| {
            Config {
                id: self.raft_node_id,
                election_tick: self.election_tick,
                heartbeat_tick: self.heartbeat_tick,
                max_size_per_msg: self.max_size_per_msg,
                max_inflight_msgs: self.max_inflight_msgs,
                pre_vote: false,
                ..Default::default()
            }
        });

        Config {
            id: self.raft_node_id,
            election_tick: self.election_tick,
            heartbeat_tick: self.heartbeat_tick,
            max_size_per_msg: self.max_size_per_msg,
            max_inflight_msgs: self.max_inflight_msgs,
            pre_vote: self.pre_vote,
            ..Default::default()
        }
    }
}

fn normalize_voters<I>(raft_node_id: u64, voters: I) -> Vec<u64>
where
    I: IntoIterator<Item = u64>,
{
    let mut voters = voters
        .into_iter()
        .map(|voter| voter.max(1))
        .chain(std::iter::once(raft_node_id.max(1)))
        .collect::<Vec<_>>();
    voters.sort_unstable();
    voters.dedup();
    voters
}

fn normalize_remote_voters<I>(voters: I) -> Vec<u64>
where
    I: IntoIterator<Item = u64>,
{
    let mut voters = voters
        .into_iter()
        .map(|voter| voter.max(1))
        .collect::<Vec<_>>();
    voters.sort_unstable();
    voters.dedup();
    voters
}

/// Point-in-time raft-rs metadata runtime snapshot.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RaftMetadataRuntimeSnapshot {
    /// Local raft node id.
    pub raft_node_id: u64,
    /// Current raft term.
    pub term: u64,
    /// Current committed index.
    pub commit_index: u64,
    /// Last index present in the local Raft log, including unstable entries.
    pub last_log_index: u64,
    /// Last applied index tracked by the metadata state machine.
    pub applied_index: u64,
    /// Current raft role.
    pub role: RaftRuntimeRole,
    /// Number of metadata commands applied from committed Raft entries.
    pub commands_committed: usize,
    /// Number of raft snapshots installed into the metadata state machine.
    pub snapshot_installs: u64,
    /// Last applied metadata command, if any.
    pub last_command: Option<RaftMetadataCommand>,
    /// Number of duplicate command ids skipped by the metadata state machine.
    pub duplicate_commands: usize,
    /// Last command result, if any.
    pub last_result: Option<RaftCommandResult>,
}

/// One local Raft metadata observation for partition placement.
///
/// Membership and epoch are captured at `applied_index` under the Raft apply lock.
/// Consumers must fence routing while committed work is still unapplied. This view
/// alone does not supply quorum authority for a particular read.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RaftPartitionSnapshot {
    /// Local Raft term when the view was captured.
    pub term: u64,
    /// Epoch of the materialized membership.
    pub epoch: ClusterEpoch,
    /// Raft commit index observed in the same critical section.
    pub commit_index: u64,
    /// Applied log index of the materialized membership.
    pub applied_index: u64,
    /// Applied member records, including process generations.
    pub members: Vec<ClusterMember>,
    /// Latest accepted value certificate of each touched partition.
    pub value_prefixes: BTreeMap<hydracache::PartitionId, hydracache::PartitionValuePrefix>,
    /// Effective overrides pin a primary and its backups to exact generations.
    pub value_promotions: BTreeMap<hydracache::PartitionId, hydracache::PartitionPromotion>,
    /// Latest committed repair for each active override.
    pub value_repairs: BTreeMap<hydracache::PartitionId, hydracache::PartitionReplicaRepair>,
    /// The active or most recently finished primary rebalance wave.
    pub primary_rebalance: Option<hydracache::PrimaryRebalanceWave>,
}

impl RaftPartitionSnapshot {
    /// Effective pinned assignment after a promotion or a backup replacement.
    pub fn value_assignment(
        &self,
        partition: hydracache::PartitionId,
    ) -> Option<(
        hydracache::PartitionReplicaIdentity,
        Vec<hydracache::PartitionReplicaIdentity>,
    )> {
        if let Some(promotion) = self.value_promotions.get(&partition) {
            return Some((promotion.new_owner.clone(), promotion.backups.clone()));
        }
        let repair = self.value_repairs.get(&partition)?;
        Some((repair.owner.clone(), repair.repaired_backups()?))
    }

    /// Compare a replacement against the current applied slot and membership.
    pub fn value_repair_slot(
        &self,
        repair: &hydracache::PartitionReplicaRepair,
        required: Option<hydracache::PartitionValuePrefix>,
    ) -> Option<usize> {
        if self.applied_index != self.commit_index
            || !primary_rebalance::allows_seed(self.primary_rebalance.as_ref(), repair)
        {
            return None;
        }
        value_repair_slot(
            &self.members,
            self.epoch,
            required,
            self.value_promotions.get(&repair.partition),
            self.value_repairs.get(&repair.partition),
            repair,
        )
    }
}

/// Read-only durable-log progress around the server compaction seam.
///
/// A valid observation always has `snapshot_index <= applied_index`. The
/// server uses this boundary to prove that an explicitly requested test/ops
/// compaction never truncates unapplied Raft entries.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RaftLogCompactionObservation {
    /// Last metadata-log index applied to the local state machine.
    pub applied_index: u64,
    /// Index carried by the durable Raft snapshot, or zero before compaction.
    pub snapshot_index: u64,
    /// First log index still readable from the durable store.
    pub first_log_index: u64,
    /// Last log index known to the durable store.
    pub last_log_index: u64,
}

/// Exact encoded-size check for the snapshot candidate at applied progress.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RaftSnapshotSizeObservation {
    /// Worst-case protobuf `MsgSnapshot` bytes for the current candidate.
    pub encoded_wire_bytes: u64,
    /// Configured Raft message budget applied to snapshot candidates.
    pub max_wire_bytes: u64,
    /// Whether compaction can publish this candidate without exceeding the
    /// transport-compatible Raft message budget.
    pub transportable: bool,
}

/// Metadata command plus a stable idempotency key.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RaftMetadataCommandEnvelope {
    /// Stable command id used to deduplicate retries.
    pub command_id: String,
    /// Metadata command applied after Raft commit.
    pub command: RaftMetadataCommand,
}

/// Result of proposing a metadata command.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RaftCommandResult {
    /// Stable command id.
    pub command_id: String,
    /// Result status.
    pub status: RaftCommandStatus,
    /// Applied index observed after the command was handled.
    pub applied_index: u64,
}

/// Status for a metadata command proposal.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RaftCommandStatus {
    /// Command was proposed, committed, and applied.
    Committed,
    /// Command was accepted by raft-rs but has not been applied locally yet.
    Forwarded,
    /// Command id was already applied and was skipped.
    Duplicate,
}

/// A drain handoff candidate from the server's Raft transport map.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RaftDrainCandidate {
    /// Stable node identity from the transport roster.
    pub node_id: ClusterNodeId,
    /// Control endpoint from the transport roster.
    pub endpoint: String,
    /// Latest relevant discovery observation for this node.
    pub liveness: RaftDrainLiveness,
}

/// Discovery evidence used when matching a drain candidate to applied membership.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RaftDrainLiveness {
    /// Discovery has no observation for this node.
    Unknown,
    /// Discovery considers this generation live.
    Live(ClusterGeneration),
    /// The newest generation that discovery considers dead. Older ones are superseded.
    Dead(ClusterGeneration),
}

/// Applied membership and local Raft leadership for one drain readiness check.
#[derive(Debug)]
pub struct RaftDrainReadinessSnapshot {
    /// Applied voters.
    pub voters: Vec<u64>,
    /// Applied cluster membership.
    pub members: Vec<ClusterMember>,
    /// Current term if this node is the leader.
    pub local_leader_term: Option<u64>,
}

/// Serialized Raft message envelope used by network transports.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RaftWireMessage {
    /// Source Raft node id.
    pub from: u64,
    /// Destination Raft node id.
    pub to: u64,
    /// Message term.
    pub term: u64,
    /// Protobuf-encoded `raft::eraftpb::Message`.
    pub payload: Vec<u8>,
}

/// Validated wire traffic that can renew a node's metadata-authority fence.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RaftAuthorityObservation {
    /// Leader commit-stream traffic observed by a follower.
    LeaderCommit {
        /// Raft node id that sent the commit-stream message.
        source_raft_node_id: u64,
        /// Term carried by the commit-stream message.
        term: u64,
        /// Whether this observation carries a Raft snapshot.
        is_snapshot: bool,
    },
    /// Replication acknowledgement observed by the current leader.
    VoterAcknowledgement {
        /// Raft voter that acknowledged append or heartbeat traffic.
        source_raft_node_id: u64,
        /// Term carried by the acknowledgement.
        term: u64,
    },
}

impl RaftWireMessage {
    /// Serialize a raft-rs message for transport.
    pub fn encode(message: &RaftMessage) -> CacheResult<Self> {
        Ok(Self {
            from: message.from,
            to: message.to,
            term: message.term,
            payload: message.write_to_bytes().map_err(|error| {
                CacheError::Encode(format!("failed to encode raft message: {error}"))
            })?,
        })
    }

    /// Decode the protobuf payload and verify its duplicated transport header.
    pub fn decode(&self) -> CacheResult<RaftMessage> {
        let message = RaftMessage::decode(self.payload.as_slice()).map_err(|error| {
            CacheError::Decode(format!("failed to decode raft message: {error}"))
        })?;
        validate_wire_header("from", self.from, message.from)?;
        validate_wire_header("to", self.to, message.to)?;
        validate_wire_header("term", self.term, message.term)?;
        validate_wire_structure(&message)?;
        Ok(message)
    }

    /// Return whether this envelope carries a raft snapshot.
    ///
    /// Transports use this narrow query to report the real delivery outcome
    /// back to raft-rs without taking a direct dependency on its protobuf
    /// message enum.
    pub fn is_snapshot(&self) -> CacheResult<bool> {
        Ok(self.decode()?.get_msg_type() == MessageType::MsgSnapshot)
    }

    /// Inspect whether this envelope can contribute to an authority fence.
    ///
    /// Append, heartbeat, and snapshot messages carry the leader's commit
    /// watermark to followers. Append and heartbeat responses let a leader
    /// prove that a current voter still acknowledges its term. Callers must
    /// still match the source against the runtime's current leader or voter set.
    pub fn authority_observation(&self) -> CacheResult<Option<RaftAuthorityObservation>> {
        let message = self.decode()?;
        let message_type = message.get_msg_type();
        Ok(match message_type {
            MessageType::MsgAppend | MessageType::MsgHeartbeat | MessageType::MsgSnapshot => {
                Some(RaftAuthorityObservation::LeaderCommit {
                    source_raft_node_id: message.from,
                    term: message.term,
                    is_snapshot: message_type == MessageType::MsgSnapshot,
                })
            }
            MessageType::MsgAppendResponse | MessageType::MsgHeartbeatResponse => {
                Some(RaftAuthorityObservation::VoterAcknowledgement {
                    source_raft_node_id: message.from,
                    term: message.term,
                })
            }
            _ => None,
        })
    }
}

/// Make Raft's own commit broadcast usable for a voter that it removed.
///
/// The broadcast refers to the last entry sent to the peer. If an entry after
/// the removal is still on its way, the peer rejects the broadcast, and the
/// leader no longer accepts its reply. Such an Append is rewritten to refer to
/// the removal entry. No message is added: they go out one after another inside
/// an inbound handler, which would then wait longer for a slow peer.
fn refer_to_removal(outbound: &mut Vec<RaftMessage>, removal: RemovalCommit) {
    let mut rewritten = false;
    outbound.retain_mut(|message| {
        if message.to != removal.peer
            || message.get_msg_type() != MessageType::MsgAppend
            || message.index <= removal.index
            || message.commit < removal.index
        {
            return true;
        }
        message.index = removal.index;
        message.log_term = removal.term;
        message.commit = removal.index;
        message.entries.clear();
        !std::mem::replace(&mut rewritten, true)
    });
}

#[derive(Clone, Copy)]
struct RemovalCommit {
    peer: u64,
    term: u64,
    index: u64,
}

fn outbound_read_control(message: &RaftMessage) -> Option<(MessageType, [u8; 16])> {
    let (outbound, context) = match message.get_msg_type() {
        MessageType::MsgReadIndex => (
            MessageType::MsgHeartbeat,
            message.entries.first()?.data.as_slice(),
        ),
        MessageType::MsgHeartbeat => (
            MessageType::MsgHeartbeatResponse,
            message.context.as_slice(),
        ),
        _ => return None,
    };
    Some((outbound, context.try_into().ok()?))
}

fn validate_wire_header(field: &str, envelope: u64, protobuf: u64) -> CacheResult<()> {
    if envelope == protobuf {
        return Ok(());
    }
    Err(CacheError::Decode(format!(
        "raft wire {field} mismatch: envelope={envelope}, protobuf={protobuf}"
    )))
}

fn validate_wire_structure(message: &RaftMessage) -> CacheResult<()> {
    let message_type = MessageType::from_i32(message.msg_type)
        .ok_or_else(|| CacheError::Decode("invalid raft wire message type".to_owned()))?;
    if message
        .entries
        .iter()
        .any(|entry| EntryType::from_i32(entry.entry_type).is_none())
    {
        return Err(CacheError::Decode(
            "invalid raft wire entry type".to_owned(),
        ));
    }
    if message_type == MessageType::MsgPropose && message.entries.is_empty() {
        return Err(CacheError::Decode(
            "raft proposal must carry at least one entry".to_owned(),
        ));
    }
    if matches!(
        message_type,
        MessageType::MsgReadIndex | MessageType::MsgReadIndexResp
    ) && message.entries.len() != 1
    {
        return Err(CacheError::Decode(format!(
            "raft {:?} must carry exactly one request-context entry, got {}",
            message_type,
            message.entries.len()
        )));
    }
    Ok(())
}

impl RaftMetadataCommandEnvelope {
    /// Encode this durable metadata command envelope.
    pub fn encode(&self) -> Vec<u8> {
        encode_envelope(self)
    }

    /// Decode a durable metadata command envelope.
    pub fn decode(data: &[u8]) -> CacheResult<Self> {
        decode_envelope(data)
    }
}

/// Transport seam for sending serialized Raft messages to peers.
#[async_trait::async_trait]
pub trait RaftMessageSink: Send + Sync {
    /// Send one serialized raft message.
    async fn send(&self, message: RaftWireMessage) -> CacheResult<()>;
}

/// In-memory sink used by tests and local harnesses.
#[derive(Debug, Clone, Default)]
pub struct InMemoryRaftMessageSink {
    messages: Arc<Mutex<Vec<RaftWireMessage>>>,
}

impl InMemoryRaftMessageSink {
    /// Return captured messages.
    pub fn messages(&self) -> Vec<RaftWireMessage> {
        self.messages
            .lock()
            .expect("raft message sink poisoned")
            .clone()
    }
}

#[async_trait::async_trait]
impl RaftMessageSink for InMemoryRaftMessageSink {
    async fn send(&self, message: RaftWireMessage) -> CacheResult<()> {
        self.messages
            .lock()
            .expect("raft message sink poisoned")
            .push(message);
        Ok(())
    }
}

/// Exported in-memory metadata snapshot for recovery tests and demos.
///
/// This is not a durable multi-node Raft log format yet. It captures the
/// materialized metadata commands that have already been applied so a new
/// runtime can rebuild the same membership view.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RaftMetadataRuntimeExport {
    /// Logical cluster name.
    pub cluster_name: String,
    /// Local raft node id.
    pub raft_node_id: u64,
    /// Last applied index tracked by the metadata state machine.
    pub applied_index: u64,
    /// Applied command envelopes in order.
    pub commands: Vec<RaftMetadataCommandEnvelope>,
}

#[derive(Debug)]
struct StagedMetadataSnapshot {
    cluster: InMemoryCluster,
    applied_index: u64,
    commands: Vec<RaftMetadataCommandEnvelope>,
    applied_command_ids: BTreeSet<String>,
    value_prefixes: BTreeMap<hydracache::PartitionId, hydracache::PartitionValuePrefix>,
    value_promotions: BTreeMap<hydracache::PartitionId, hydracache::PartitionPromotion>,
    value_repairs: BTreeMap<hydracache::PartitionId, hydracache::PartitionReplicaRepair>,
    primary_rebalance: Option<hydracache::PrimaryRebalanceWave>,
}

const RAFT_METADATA_SNAPSHOT_PAYLOAD_MAGIC: &[u8; 8] = b"HCMETA01";
const RAFT_METADATA_SNAPSHOT_PAYLOAD_VERSION: u32 = 1;

#[derive(Debug, Clone, Serialize, Deserialize)]
struct RaftMetadataSnapshotPayload {
    format_version: u32,
    cluster_name: String,
    source_raft_node_id: u64,
    applied_index: u64,
    commands: Vec<RaftMetadataCommandEnvelope>,
}

fn encode_metadata_snapshot_payload(snapshot: &RaftMetadataRuntimeExport) -> CacheResult<Vec<u8>> {
    let payload = RaftMetadataSnapshotPayload {
        format_version: RAFT_METADATA_SNAPSHOT_PAYLOAD_VERSION,
        cluster_name: snapshot.cluster_name.clone(),
        source_raft_node_id: snapshot.raft_node_id,
        applied_index: snapshot.applied_index,
        commands: snapshot.commands.clone(),
    };
    let mut bytes = Vec::from(RAFT_METADATA_SNAPSHOT_PAYLOAD_MAGIC.as_slice());
    bytes.extend(serde_json::to_vec(&payload).map_err(|error| {
        CacheError::Backend(format!("failed to encode raft metadata snapshot: {error}"))
    })?);
    Ok(bytes)
}

fn decode_metadata_snapshot_payload(bytes: &[u8]) -> CacheResult<RaftMetadataRuntimeExport> {
    let payload = bytes
        .strip_prefix(RAFT_METADATA_SNAPSHOT_PAYLOAD_MAGIC)
        .ok_or_else(|| {
            CacheError::Backend("unsupported raft metadata snapshot payload".to_owned())
        })?;
    let payload: RaftMetadataSnapshotPayload =
        serde_json::from_slice(payload).map_err(|error| {
            CacheError::Backend(format!("failed to decode raft metadata snapshot: {error}"))
        })?;
    if payload.format_version != RAFT_METADATA_SNAPSHOT_PAYLOAD_VERSION {
        return Err(CacheError::Backend(format!(
            "unsupported raft metadata snapshot payload version {}",
            payload.format_version
        )));
    }
    Ok(RaftMetadataRuntimeExport {
        cluster_name: payload.cluster_name,
        raft_node_id: payload.source_raft_node_id,
        applied_index: payload.applied_index,
        commands: payload.commands,
    })
}

fn encoded_snapshot_wire_bytes(snapshot: &Snapshot) -> CacheResult<u64> {
    let mut message = RaftMessage {
        from: u64::MAX,
        to: u64::MAX,
        term: u64::MAX,
        ..RaftMessage::default()
    };
    message.set_msg_type(MessageType::MsgSnapshot);
    message.set_snapshot(snapshot.clone());
    let encoded = message.write_to_bytes().map_err(|error| {
        CacheError::Encode(format!(
            "failed to encode raft snapshot size candidate: {error}"
        ))
    })?;
    u64::try_from(encoded.len())
        .map_err(|_| CacheError::Backend("encoded raft snapshot size does not fit u64".to_owned()))
}

/// Storage seam for exported raft metadata snapshots.
///
/// This trait stores the materialized metadata snapshot returned by
/// [`RaftMetadataRuntime::export_snapshot`]. It is not a replacement for the
/// full raft-rs log storage yet; it gives applications and tests a stable seam
/// for recovering committed membership metadata.
///
/// # Example
///
/// ```rust
/// use std::sync::Arc;
///
/// use hydracache::{ClusterCandidate, ClusterControlPlane, ClusterGeneration};
/// use hydracache_cluster_raft::{
///     InMemoryRaftMetadataStore, RaftMetadataRuntime, RaftMetadataRuntimeConfig,
/// };
///
/// # #[tokio::main]
/// # async fn main() -> hydracache::CacheResult<()> {
/// let store = Arc::new(InMemoryRaftMetadataStore::new());
/// let runtime = RaftMetadataRuntime::with_config_and_metadata_store(
///     RaftMetadataRuntimeConfig::single_node("orders", 1),
///     store.clone(),
/// )?;
/// runtime
///     .join_member(
///         ClusterCandidate::member("member-a").generation(ClusterGeneration::new(1)),
///     )
///     .await?;
///
/// let recovered = RaftMetadataRuntime::with_config_and_metadata_store(
///     RaftMetadataRuntimeConfig::single_node("orders", 1),
///     store,
/// )?;
/// assert_eq!(recovered.snapshot().commands_committed, 1);
/// # Ok(())
/// # }
/// ```
pub trait RaftMetadataStore: fmt::Debug + Send + Sync + 'static {
    /// Load the latest exported metadata snapshot, if one exists.
    fn load(&self) -> CacheResult<Option<RaftMetadataRuntimeExport>>;

    /// Save the latest exported metadata snapshot.
    fn save(&self, snapshot: RaftMetadataRuntimeExport) -> CacheResult<()>;
}

/// In-memory [`RaftMetadataStore`] for tests, demos, and sandbox flows.
#[derive(Debug, Clone, Default)]
pub struct InMemoryRaftMetadataStore {
    snapshot: Arc<Mutex<Option<RaftMetadataRuntimeExport>>>,
}

impl InMemoryRaftMetadataStore {
    /// Create an empty in-memory metadata store.
    pub fn new() -> Self {
        Self::default()
    }

    /// Create a store preloaded with an exported snapshot.
    pub fn with_snapshot(snapshot: RaftMetadataRuntimeExport) -> Self {
        Self {
            snapshot: Arc::new(Mutex::new(Some(snapshot))),
        }
    }

    /// Return the currently saved snapshot.
    pub fn snapshot(&self) -> Option<RaftMetadataRuntimeExport> {
        self.snapshot
            .lock()
            .expect("raft metadata store poisoned")
            .clone()
    }
}

impl RaftMetadataStore for InMemoryRaftMetadataStore {
    fn load(&self) -> CacheResult<Option<RaftMetadataRuntimeExport>> {
        Ok(self.snapshot())
    }

    fn save(&self, snapshot: RaftMetadataRuntimeExport) -> CacheResult<()> {
        *self.snapshot.lock().expect("raft metadata store poisoned") = Some(snapshot);
        Ok(())
    }
}

/// Stable debug-friendly view of raft-rs [`StateRole`].
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RaftRuntimeRole {
    /// Node is follower.
    Follower,
    /// Node is candidate or pre-candidate.
    Candidate,
    /// Node is leader.
    Leader,
}

impl From<StateRole> for RaftRuntimeRole {
    fn from(role: StateRole) -> Self {
        match role {
            StateRole::Follower => Self::Follower,
            StateRole::PreCandidate | StateRole::Candidate => Self::Candidate,
            StateRole::Leader => Self::Leader,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum DrainTransferObservation {
    Unselected,
    First { term: u64, target: u64 },
    Superseded,
}

struct RaftRuntimeState<S>
where
    S: RaftLogStore,
{
    cluster: Arc<InMemoryCluster>,
    raw_node: RawNode<S>,
    drain_transfer: DrainTransferObservation,
    commands: Vec<RaftMetadataCommandEnvelope>,
    applied_command_ids: BTreeSet<String>,
    results: Vec<RaftCommandResult>,
    outbound_messages: Vec<RaftWireMessage>,
    removal_commits: Vec<RemovalCommit>,
    applied_index: u64,
    partition_view_fenced: bool,
    cached_partition_snapshot: Option<Arc<RaftPartitionSnapshot>>,
    value_prefixes: BTreeMap<hydracache::PartitionId, hydracache::PartitionValuePrefix>,
    value_promotions: BTreeMap<hydracache::PartitionId, hydracache::PartitionPromotion>,
    reads: read_index::ReadIndexes,
    put_watches: read_index::put_continuity::PutWatches,
    put_reply_history: Arc<()>,
    #[cfg(feature = "od7-read-trace")]
    put_effects: read_index::put_epoch_probe::PutEffects,
    #[cfg(feature = "od7-read-trace")]
    put_progress: Option<tokio::sync::watch::Sender<read_index::put_progress::PutProgress>>,
    #[cfg(feature = "od7-read-trace")]
    tick_timing: Option<od7_raft_timing::TickSeries>,
    value_repairs: BTreeMap<hydracache::PartitionId, hydracache::PartitionReplicaRepair>,
    primary_rebalance: Option<hydracache::PrimaryRebalanceWave>,
    snapshot_installs: u64,
    max_wire_bytes: u64,
    #[cfg(test)]
    fail_next_proposal: bool,
}

impl<S> fmt::Debug for RaftRuntimeState<S>
where
    S: RaftLogStore,
{
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("RaftRuntimeState")
            .field("commands", &self.commands)
            .field("applied_index", &self.applied_index)
            .finish_non_exhaustive()
    }
}

/// Single-node raft-rs metadata control plane.
pub struct RaftMetadataRuntime<S = InMemoryRaftLogStore>
where
    S: RaftLogStore,
{
    cluster: Arc<InMemoryCluster>,
    raft_node_id: u64,
    raft: Mutex<RaftRuntimeState<S>>,
    metadata_store: Option<Arc<dyn RaftMetadataStore>>,
}

impl<S> fmt::Debug for RaftMetadataRuntime<S>
where
    S: RaftLogStore,
{
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("RaftMetadataRuntime")
            .field("cluster", &self.cluster.name())
            .field("raft_node_id", &self.raft_node_id)
            .field("snapshot", &self.snapshot())
            .finish_non_exhaustive()
    }
}

impl RaftMetadataRuntime<InMemoryRaftLogStore> {
    /// Start a single-node raft-rs metadata runtime.
    pub fn single_node(cluster_name: impl Into<String>, raft_node_id: u64) -> CacheResult<Self> {
        Self::with_config(RaftMetadataRuntimeConfig::single_node(
            cluster_name,
            raft_node_id,
        ))
    }

    /// Start a single-node raft-rs metadata runtime with explicit config.
    pub fn with_config(config: RaftMetadataRuntimeConfig) -> CacheResult<Self> {
        Self::build_empty(config, None)
    }

    /// Start a single-node raft-rs metadata runtime backed by a metadata store.
    pub fn single_node_with_metadata_store(
        cluster_name: impl Into<String>,
        raft_node_id: u64,
        store: Arc<dyn RaftMetadataStore>,
    ) -> CacheResult<Self> {
        Self::with_config_and_metadata_store(
            RaftMetadataRuntimeConfig::single_node(cluster_name, raft_node_id),
            store,
        )
    }

    /// Start a raft-rs metadata runtime from config and recover any stored
    /// materialized metadata snapshot.
    pub fn with_config_and_metadata_store(
        config: RaftMetadataRuntimeConfig,
        store: Arc<dyn RaftMetadataStore>,
    ) -> CacheResult<Self> {
        let stored = store.load()?;
        if let Some(snapshot) = stored.as_ref() {
            validate_snapshot_identity(&config, snapshot)?;
        }
        let runtime = Self::build_empty(config, Some(store))?;
        if let Some(snapshot) = stored {
            runtime.restore_export(snapshot)?;
        }
        Ok(runtime)
    }

    fn build_empty(
        config: RaftMetadataRuntimeConfig,
        metadata_store: Option<Arc<dyn RaftMetadataStore>>,
    ) -> CacheResult<Self> {
        let storage =
            InMemoryRaftLogStore::new_with_conf_state((config.voter_ids().to_vec(), vec![]));
        Self::build_with_storage(config, storage, metadata_store)
    }

    /// Rebuild a single-node runtime from an exported metadata snapshot.
    pub fn from_snapshot(snapshot: RaftMetadataRuntimeExport) -> CacheResult<Self> {
        let runtime = Self::single_node(snapshot.cluster_name.clone(), snapshot.raft_node_id)?;
        runtime.restore_export(snapshot)?;
        Ok(runtime)
    }
}

#[cfg(feature = "durable-log")]
impl RaftMetadataRuntime<DurableRaftLogStore> {
    /// Open or create a single-node runtime backed by a durable raft log.
    pub fn durable(
        cluster_name: impl Into<String>,
        raft_node_id: u64,
        directory: DurableRaftLogDirectory,
    ) -> CacheResult<Self> {
        let config = RaftMetadataRuntimeConfig::single_node(cluster_name, raft_node_id);
        Self::durable_with_config(config, directory)
    }

    /// Open or create a runtime backed by a durable raft log using explicit config.
    pub fn durable_with_config(
        config: RaftMetadataRuntimeConfig,
        directory: DurableRaftLogDirectory,
    ) -> CacheResult<Self> {
        let storage = directory.open().map_err(to_cache_error)?;
        if storage
            .initial_state()
            .map_err(to_cache_error)?
            .conf_state
            .voters
            .is_empty()
        {
            storage.initialize_with_conf_state((config.voter_ids().to_vec(), vec![]));
        }
        Self::build_with_storage(config, storage, None)
    }
}

#[cfg(feature = "sled-log-store")]
impl RaftMetadataRuntime<SledRaftLogStore> {
    /// Open or create a process-restart durable runtime at `path`.
    pub fn sled_with_config(
        config: RaftMetadataRuntimeConfig,
        path: impl AsRef<Path>,
    ) -> CacheResult<Self> {
        let storage = SledRaftLogStore::open(path).map_err(to_cache_error)?;
        if storage
            .initial_state()
            .map_err(to_cache_error)?
            .conf_state
            .voters
            .is_empty()
        {
            storage.initialize_with_conf_state((config.voter_ids().to_vec(), vec![]));
            storage
                .save_conf_state(&storage.initial_state().map_err(to_cache_error)?.conf_state)
                .map_err(to_cache_error)?;
        }
        Self::build_with_storage(config, storage, None)
    }
}

/// Location of the first metadata command unsupported by the published 0.74.0 daemon.
#[cfg(feature = "sled-log-store")]
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum B74IncompatibleMetadata {
    Snapshot { index: u64 },
    Log { index: u64 },
}

#[cfg(feature = "sled-log-store")]
impl SledRaftLogStore {
    /// Inspect an offline copy of the durable metadata for the published 0.74.0 decoder.
    /// Uncommitted entries can still be applied after restart and are checked as well.
    pub fn b74_incompatible_metadata(&self) -> CacheResult<Option<B74IncompatibleMetadata>> {
        let state = self.initial_state().map_err(to_cache_error)?;
        if state.conf_state.voters.is_empty() {
            return Err(CacheError::Decode(
                "durable Raft voter configuration is missing".into(),
            ));
        }
        let snapshot = self.snapshot(0, 0).map_err(to_cache_error)?;
        let index = snapshot.get_metadata().index;
        if index != 0 || !snapshot.data.is_empty() {
            let exported = decode_metadata_snapshot_payload(&snapshot.data).map_err(|_| {
                CacheError::Decode("cannot verify the durable Raft snapshot format".to_owned())
            })?;
            if exported.applied_index != index {
                return Err(CacheError::Decode(
                    "Raft snapshot metadata index differs from its payload".into(),
                ));
            }
            if exported
                .commands
                .iter()
                .any(|entry| !b74_supports_command(&entry.command))
            {
                return Ok(Some(B74IncompatibleMetadata::Snapshot { index }));
            }
            validate_snapshot_apply_contract(&exported)?;
        }
        for entry in self.retained_entries().map_err(to_cache_error)? {
            if entry.index <= index
                || entry.data.is_empty()
                || entry.get_entry_type() != EntryType::EntryNormal
            {
                continue;
            }
            let command = decode_envelope(&entry.data).map_err(|_| {
                CacheError::Decode(format!(
                    "cannot verify the durable Raft command at index {}",
                    entry.index
                ))
            })?;
            if !b74_supports_command(&command.command) {
                return Ok(Some(B74IncompatibleMetadata::Log { index: entry.index }));
            }
        }
        Ok(None)
    }
}

#[cfg(feature = "sled-log-store")]
fn b74_supports_command(command: &RaftMetadataCommand) -> bool {
    matches!(
        command,
        RaftMetadataCommand::MemberUpsert { .. }
            | RaftMetadataCommand::ClientUpsert { .. }
            | RaftMetadataCommand::NodeLeft { .. }
            | RaftMetadataCommand::CommitTopology { .. }
    )
}

impl<S> RaftMetadataRuntime<S>
where
    S: RaftLogStore,
{
    /// Start a raft-rs metadata runtime over an explicit log store.
    pub fn with_storage(config: RaftMetadataRuntimeConfig, storage: S) -> CacheResult<Self> {
        Self::build_with_storage(config, storage, None)
    }

    fn build_with_storage(
        config: RaftMetadataRuntimeConfig,
        storage: S,
        metadata_store: Option<Arc<dyn RaftMetadataStore>>,
    ) -> CacheResult<Self> {
        let cluster_name = config.cluster_name.clone();
        let raft_node_id = config.raft_node_id;
        let max_wire_bytes = config.max_size_per_msg;
        let initial_state = storage.initial_state().map_err(to_cache_error)?;
        let persisted_applied_index = storage.applied_index().map_err(to_cache_error)?;
        let retained_entries = storage.retained_entries().map_err(to_cache_error)?;
        let durable_snapshot = storage.snapshot(0, raft_node_id).map_err(to_cache_error)?;
        let snapshot_index = durable_snapshot.get_metadata().index;
        let recovered_applied_index = persisted_applied_index.max(snapshot_index);
        if recovered_applied_index > initial_state.hard_state.commit {
            return Err(CacheError::Backend(format!(
                "durable raft applied index {recovered_applied_index} is past committed index {}",
                initial_state.hard_state.commit
            )));
        }
        let logger = Logger::root(slog::Discard, o!());
        let mut raft_config = config.raft_config();
        // Recovery below materializes the durable snapshot and only the normal
        // entries known to have been applied before the crash. A committed tail
        // beyond this persisted boundary must be returned by exactly one Ready
        // so ConfChange entries are never skipped.
        raft_config.applied = recovered_applied_index;
        let raw_node = RawNode::new(&raft_config, storage, &logger).map_err(to_cache_error)?;
        let auto_campaign = config.auto_campaign;

        let cluster = Arc::new(InMemoryCluster::new(cluster_name));
        let state = RaftRuntimeState {
            cluster: cluster.clone(),
            raw_node,
            drain_transfer: DrainTransferObservation::Unselected,
            commands: Vec::new(),
            applied_command_ids: BTreeSet::new(),
            results: Vec::new(),
            outbound_messages: Vec::new(),
            removal_commits: Vec::new(),
            applied_index: 0,
            partition_view_fenced: false,
            cached_partition_snapshot: None,
            value_prefixes: BTreeMap::new(),
            value_promotions: BTreeMap::new(),
            value_repairs: BTreeMap::new(),
            primary_rebalance: None,
            reads: read_index::ReadIndexes::default(),
            put_watches: read_index::put_continuity::PutWatches::default(),
            put_reply_history: Arc::new(()),
            #[cfg(feature = "od7-read-trace")]
            put_effects: read_index::put_epoch_probe::PutEffects::default(),
            #[cfg(feature = "od7-read-trace")]
            put_progress: None,
            #[cfg(feature = "od7-read-trace")]
            tick_timing: od7_raft_timing::enabled().then(od7_raft_timing::TickSeries::new),
            snapshot_installs: 0,
            max_wire_bytes,
            #[cfg(test)]
            fail_next_proposal: false,
        };

        let runtime = Self {
            cluster,
            raft_node_id,
            raft: Mutex::new(state),
            metadata_store,
        };
        runtime.restore_committed_state(
            durable_snapshot,
            retained_entries,
            recovered_applied_index,
        )?;
        {
            let mut state = runtime.raft.lock().expect("raft metadata state poisoned");
            // Apply a committed-but-not-applied recovery tail before a new
            // election can observe stale persisted configuration state.
            let _ = state.drain_ready()?;
        }
        if auto_campaign {
            let _ = runtime.campaign()?;
        }
        Ok(runtime)
    }

    /// Return applied metadata commands.
    pub fn commands(&self) -> Vec<RaftMetadataCommand> {
        self.raft
            .lock()
            .expect("raft metadata state poisoned")
            .commands
            .iter()
            .map(|envelope| envelope.command.clone())
            .collect()
    }

    /// Return applied command envelopes with idempotency keys.
    pub fn command_envelopes(&self) -> Vec<RaftMetadataCommandEnvelope> {
        self.raft
            .lock()
            .expect("raft metadata state poisoned")
            .commands
            .clone()
    }

    /// Return command proposal results.
    pub fn command_results(&self) -> Vec<RaftCommandResult> {
        self.raft
            .lock()
            .expect("raft metadata state poisoned")
            .results
            .clone()
    }

    /// Return a metadata-journal snapshot shaped like the base control-plane seam.
    pub fn metadata_snapshot(&self) -> RaftMetadataSnapshot {
        let state = self.raft.lock().expect("raft metadata state poisoned");
        let hard_state = state.raw_node.raft.hard_state();
        RaftMetadataSnapshot {
            term: state.raw_node.raft.term,
            commit_index: hard_state.commit,
            epoch: self.cluster.epoch(),
            member_count: self.cluster.members().len(),
            client_count: self.cluster.clients().len(),
            last_command: state
                .commands
                .last()
                .map(|envelope| envelope.command.clone()),
        }
    }

    /// Return admitted member snapshots from the runtime control plane.
    pub fn members(&self) -> Vec<ClusterMember> {
        self.cluster.members()
    }

    /// Capture the Raft indices, epoch and member generations under the apply lock.
    /// A failed Ready cycle fences the partition view for the lifetime of this runtime.
    pub fn partition_snapshot(&self) -> Option<RaftPartitionSnapshot> {
        let state = self.raft.lock().expect("raft metadata state poisoned");
        state.partition_snapshot()
    }

    /// Inspect a fully applied view while excluding changes to Raft authority.
    /// The callback must neither await nor call back into Raft.
    pub fn with_applied_partition_snapshot<T>(
        &self,
        action: impl FnOnce(RaftPartitionSnapshot) -> T,
    ) -> Option<T> {
        let state = self.raft.lock().expect("raft metadata state poisoned");
        let snapshot = state.partition_snapshot()?;
        (snapshot.applied_index == snapshot.commit_index).then(|| action(snapshot))
    }

    /// Submit an owner-issued certificate after replica application. The caller
    /// must observe this exact certificate in the applied view before replying.
    pub fn propose_value_prefix(
        &self,
        prefix: hydracache::PartitionValuePrefix,
    ) -> CacheResult<()> {
        let command = RaftMetadataCommand::CommitValuePrefix(prefix);
        self.commit_command(command_id_for(&command), command)?;
        Ok(())
    }

    /// Propose an explicit cutover. The caller checks the candidate's durable
    /// prefix first and waits for this exact plan to appear in the applied view.
    pub fn propose_value_promotion(&self, plan: hydracache::PartitionPromotion) -> CacheResult<()> {
        let command = RaftMetadataCommand::PromoteValuePartition(plan);
        self.commit_command(command_id_for(&command), command)?;
        Ok(())
    }

    /// Submit a backup replacement after the target durably installs the image.
    /// Authority changes when this exact plan appears in the applied view.
    pub fn propose_value_repair(
        &self,
        repair: hydracache::PartitionReplicaRepair,
    ) -> CacheResult<()> {
        let command = RaftMetadataCommand::ReplaceValueReplica(repair);
        self.commit_command(command_id_for(&command), command)?;
        Ok(())
    }

    /// Submit a staged primary wave control operation for Raft application.
    pub fn propose_primary_rebalance(
        &self,
        operation: hydracache::PrimaryRebalanceCommand,
    ) -> CacheResult<()> {
        let command = RaftMetadataCommand::PrimaryRebalance(operation);
        self.commit_command(command_id_for(&command), command)?;
        Ok(())
    }

    /// Return connected client snapshots from the runtime control plane.
    pub fn clients(&self) -> Vec<ClusterMember> {
        self.cluster.clients()
    }

    /// Ask raft-rs to campaign and return outbound peer messages.
    pub fn campaign(&self) -> CacheResult<Vec<RaftWireMessage>> {
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        #[cfg(feature = "od7-read-trace")]
        let before = state.timing_authority();
        let result = state.campaign();
        #[cfg(feature = "od7-read-trace")]
        let transition = state.timing_transition(before, od7_raft_timing::Source::Campaign);
        let result = result.and_then(|()| state.drain_ready());
        #[cfg(feature = "od7-read-trace")]
        {
            drop(state);
            if let Some(transition) = transition {
                transition.record(self.raft_node_id);
            }
        }
        result
    }

    /// Transfer leadership to another configured voter and return the
    /// resulting outbound messages.
    ///
    /// Graceful member drain uses this before removing a local leader from the
    /// voter set. The removal is then proposed by a leader that will survive
    /// the draining process, so its committed configuration can continue to
    /// propagate after the old process exits.
    pub fn transfer_leadership(&self, transferee: u64) -> CacheResult<Vec<RaftWireMessage>> {
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        let voters = state
            .raw_node
            .raft
            .raft_log
            .store
            .initial_state()
            .map_err(to_cache_error)?
            .conf_state
            .voters;
        if transferee == self.raft_node_id || !voters.contains(&transferee) {
            return Err(CacheError::Backend(format!(
                "raft leadership transferee {transferee} must be a configured remote voter"
            )));
        }
        if known_leader_id(state.raw_node.raft.leader_id) != Some(self.raft_node_id) {
            return Err(CacheError::Backend(
                "only the current raft leader can transfer leadership".to_owned(),
            ));
        }
        if matches!(state.drain_transfer, DrainTransferObservation::First { .. })
            && state.raw_node.raft.lead_transferee != Some(transferee)
        {
            state.drain_transfer = DrainTransferObservation::Superseded;
        }
        self.start_leadership_transfer(state, transferee)
    }

    /// Select and start a drain handoff using the server's transport candidates,
    /// keyed by Raft ID. Check applied membership and rank Raft progress under
    /// the same lock that starts the transfer.
    pub fn transfer_leadership_for_drain(
        &self,
        reachable: &BTreeMap<u64, RaftDrainCandidate>,
    ) -> CacheResult<Option<(u64, Vec<RaftWireMessage>)>> {
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        let raft = &state.raw_node.raft;
        if state.partition_view_fenced
            || raft.state != StateRole::Leader
            || raft.lead_transferee.is_some()
            || raft.has_pending_conf()
        {
            return Ok(None);
        }
        let conf = raft.prs().conf().to_conf_state();
        if !conf.voters_outgoing.is_empty() || !conf.voters.contains(&self.raft_node_id) {
            return Ok(None);
        }

        let members = state.cluster.members();
        let last_index = raft.raft_log.last_index();
        let last_index_in_current_term = raft.raft_log.last_term() == raft.term;
        let transferee = conf
            .voters
            .into_iter()
            .filter(|id| *id != self.raft_node_id)
            .filter_map(|id| {
                let candidate = reachable.get(&id)?;
                let admitted = members.iter().any(|member| {
                    member.is_member()
                        && member.node_id == candidate.node_id
                        && match candidate.liveness {
                            RaftDrainLiveness::Unknown => true,
                            RaftDrainLiveness::Live(generation) => member.generation == generation,
                            RaftDrainLiveness::Dead(generation) => member.generation > generation,
                        }
                });
                let progress = raft.prs().get(id)?;
                (admitted
                    && !candidate.endpoint.is_empty()
                    && progress.state != raft::ProgressState::Snapshot
                    && progress.pending_snapshot == raft::INVALID_INDEX
                    && progress.pending_request_snapshot == raft::INVALID_INDEX)
                    .then_some((id, progress.matched))
            })
            // Raft resets remote progress on election and ignores old-term ACKs.
            .max_by_key(|&(id, matched)| {
                (
                    last_index_in_current_term && matched == last_index,
                    matched,
                    std::cmp::Reverse(id),
                )
            })
            .map(|(id, _)| id);
        let Some(transferee) = transferee else {
            return Ok(None);
        };
        // The server waits for the first handoff. A later Raft transfer must
        // not let an old queued message satisfy that observation.
        state.drain_transfer = match state.drain_transfer {
            DrainTransferObservation::Unselected => DrainTransferObservation::First {
                term: raft.term,
                target: transferee,
            },
            _ => DrainTransferObservation::Superseded,
        };
        let messages = self.start_leadership_transfer(state, transferee)?;
        Ok(Some((transferee, messages)))
    }

    /// Check that this timeout command belongs to the active local drain transfer.
    pub fn is_current_drain_timeout_now(&self, wire: &RaftWireMessage) -> bool {
        if wire.from != self.raft_node_id
            || !wire
                .decode()
                .is_ok_and(|message| message.get_msg_type() == MessageType::MsgTimeoutNow)
        {
            return false;
        }
        let state = self.raft.lock().expect("raft metadata state poisoned");
        let raft = &state.raw_node.raft;
        state.drain_transfer
            == (DrainTransferObservation::First {
                term: wire.term,
                target: wire.to,
            })
            && raft.state == StateRole::Leader
            && raft.term == wire.term
            && raft.lead_transferee == Some(wire.to)
    }

    /// Base election timeout in ticks, before randomization.
    pub fn election_timeout_ticks(&self) -> usize {
        let state = self.raft.lock().expect("raft metadata state poisoned");
        state.raw_node.raft.election_timeout()
    }

    fn start_leadership_transfer(
        &self,
        mut state: std::sync::MutexGuard<'_, RaftRuntimeState<S>>,
        transferee: u64,
    ) -> CacheResult<Vec<RaftWireMessage>> {
        #[cfg(feature = "od7-read-trace")]
        let before = state.timing_authority();
        state.raw_node.transfer_leader(transferee);
        #[cfg(feature = "od7-read-trace")]
        let transition =
            state.timing_transition(before, od7_raft_timing::Source::Transfer(transferee));
        state.check_put_authority_inner(
            #[cfg(feature = "od7-read-trace")]
            Some(("transfer", transferee, 0)),
        );
        let result = state.drain_ready();
        #[cfg(feature = "od7-read-trace")]
        {
            drop(state);
            if let Some(transition) = transition {
                transition.record(self.raft_node_id);
            }
        }
        result
    }

    /// Advance the raft logical clock and return outbound peer messages.
    pub fn tick(&self) -> CacheResult<Vec<RaftWireMessage>> {
        self.tick_inner(
            #[cfg(feature = "od7-read-trace")]
            None,
        )
    }

    /// Advance the clock and associate the tick with its grid drive deadline.
    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn tick_with_timing(
        &self,
        deadline: std::time::Instant,
        period: std::time::Duration,
    ) -> CacheResult<Vec<RaftWireMessage>> {
        self.tick_inner(Some((deadline, period)))
    }

    fn tick_inner(
        &self,
        #[cfg(feature = "od7-read-trace")] schedule: Option<(
            std::time::Instant,
            std::time::Duration,
        )>,
    ) -> CacheResult<Vec<RaftWireMessage>> {
        #[cfg(feature = "od7-read-trace")]
        let waiting = od7_raft_timing::enabled().then(std::time::Instant::now);
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        #[cfg(feature = "od7-read-trace")]
        let lock_wait = waiting.map(|waiting| waiting.elapsed());
        state.expire_forwarded_read_indexes();
        #[cfg(feature = "od7-read-trace")]
        let before = state.timing_authority();
        #[cfg(feature = "od7-read-trace")]
        let started = lock_wait.map(|_| std::time::Instant::now());
        state.raw_node.tick();
        #[cfg(feature = "od7-read-trace")]
        let records = before
            .zip(started.zip(lock_wait))
            .map(|(before, (started, wait))| {
                let elapsed_after = state.raw_node.raft.election_elapsed;
                let timing = state.tick_timing.as_mut().expect("timing enabled");
                let tick = timing.observe_tick(
                    started,
                    wait,
                    (before.elapsed, elapsed_after),
                    before.timeout,
                    schedule,
                );
                let summary = timing.summary(started, false);
                let transition =
                    state.timing_transition(Some(before), od7_raft_timing::Source::Tick);
                (tick, summary, transition)
            });
        state.check_put_authority_inner(
            #[cfg(feature = "od7-read-trace")]
            Some(("tick", 0, 0)),
        );
        let result = state.drain_ready();
        #[cfg(feature = "od7-read-trace")]
        {
            drop(state);
            if let Some((tick, summary, transition)) = records {
                if let Some(tick) = tick {
                    tick.record(self.raft_node_id);
                }
                if let Some(summary) = summary {
                    summary.record(self.raft_node_id);
                }
                if let Some(transition) = transition {
                    transition.record(self.raft_node_id);
                }
            }
        }
        result
    }

    /// Emit the final grid drive counters after releasing the Raft lock.
    #[cfg(feature = "od7-read-trace")]
    #[doc(hidden)]
    pub fn finish_tick_timing(&self) {
        // The stopping task can be dropped during unwinding.
        let summary = self.raft.lock().ok().and_then(|mut state| {
            state
                .tick_timing
                .as_mut()?
                .summary(std::time::Instant::now(), true)
        });
        if let Some(summary) = summary {
            summary.record(self.raft_node_id);
        }
    }

    /// Step one inbound raft message and return outbound peer messages.
    pub fn step(&self, message: RaftWireMessage) -> CacheResult<Vec<RaftWireMessage>> {
        self.step_inbound(message, |_, _| Ok(()), |state, ()| state.drain_ready())
    }

    /// Step an inbound message and hand off its ReadIndex traffic to the transport.
    ///
    /// Reserve capacity before stepping Raft. Dispatch must take ownership synchronously
    /// without calling back into this runtime. Ordinary traffic is returned to the caller.
    #[doc(hidden)]
    pub fn step_with_read_transport_delivery<P>(
        &self,
        message: RaftWireMessage,
        reserve: impl FnOnce() -> CacheResult<P>,
        dispatch: impl FnOnce(P, Vec<RaftWireMessage>),
    ) -> CacheResult<Vec<RaftWireMessage>> {
        self.step_inbound(
            message,
            |state, message| {
                let quorum = outbound_read_control(message);
                // An acknowledgement or configuration change may release multiple
                // replies. A new round can also emit a contextual heartbeat or a
                // reply. Reserve once for the entire Ready batch.
                let permit = (quorum.is_some()
                    || state.raw_node.raft.read_only.pending_read_count() != 0
                    || state.raw_node.has_ready()
                    || message.get_msg_type() == MessageType::MsgReadIndex)
                    .then(reserve)
                    .transpose()?;
                Ok((permit, quorum))
            },
            |state, (permit, quorum)| {
                state.drain_ready_with(|messages| {
                    let mut direct = Vec::new();
                    let mut read_traffic = Vec::new();
                    for message in messages {
                        let wire = RaftWireMessage::encode(&message)?;
                        let kind = message.get_msg_type();
                        if kind == MessageType::MsgReadIndexResp
                            || quorum.is_some_and(|(expected, context)| {
                                kind == expected && message.context.as_slice() == context.as_slice()
                            })
                        {
                            read_traffic.push(wire);
                        } else {
                            direct.push(wire);
                        }
                    }
                    if !read_traffic.is_empty() {
                        let permit = permit.ok_or_else(|| {
                            CacheError::Backend("Raft ReadIndex transport was not reserved".into())
                        })?;
                        dispatch(permit, read_traffic);
                    }
                    Ok(direct)
                })
            },
        )
    }

    fn step_inbound<P>(
        &self,
        message: RaftWireMessage,
        reserve: impl FnOnce(&RaftRuntimeState<S>, &RaftMessage) -> CacheResult<P>,
        drain: impl FnOnce(&mut RaftRuntimeState<S>, P) -> CacheResult<Vec<RaftWireMessage>>,
    ) -> CacheResult<Vec<RaftWireMessage>> {
        let message = message.decode()?;
        if message.to != self.raft_node_id {
            return Err(CacheError::Decode(format!(
                "raft message destination {} does not match runtime node {}",
                message.to, self.raft_node_id
            )));
        }
        validate_inbound_metadata_snapshot(self.cluster.name(), &message)?;
        #[cfg(feature = "od7-read-trace")]
        let read_message =
            od7_read_trace::start().and_then(|_| od7_read_trace::Message::read(&message));
        #[cfg(feature = "od7-read-trace")]
        let lock_started = read_message.and_then(|_| od7_read_trace::start());
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        #[cfg(feature = "od7-read-trace")]
        let lock_ns = od7_read_trace::elapsed_ns(lock_started);
        #[cfg(feature = "od7-read-trace")]
        let flush_before = od7_read_trace::flush_totals();
        #[cfg(feature = "od7-read-trace")]
        let step_started = read_message.and_then(|_| od7_read_trace::start());
        let reservation = reserve(&state, &message)?;
        #[cfg(feature = "od7-read-trace")]
        let incoming = od7_epoch_trace::Proposal::incoming(&state, &message);
        #[cfg(feature = "od7-read-trace")]
        let timing = state.timing_authority().map(|before| {
            (
                before,
                od7_raft_timing::Source::Inbound(
                    message.get_msg_type(),
                    message.from,
                    message.term,
                ),
            )
        });
        #[cfg(feature = "od7-read-trace")]
        let put_source = (
            match message.get_msg_type() {
                MessageType::MsgTimeoutNow => "MsgTimeoutNow",
                MessageType::MsgAppend => "MsgAppend",
                MessageType::MsgHeartbeat => "MsgHeartbeat",
                MessageType::MsgRequestVote => "MsgRequestVote",
                MessageType::MsgRequestVoteResponse => "MsgRequestVoteResponse",
                _ => "inbound",
            },
            message.from,
            message.term,
        );
        let accepted = state.step_with_read_index_validation(message);
        #[cfg(feature = "od7-read-trace")]
        let transition =
            timing.and_then(|(before, source)| state.timing_transition(Some(before), source));
        state.check_put_authority_inner(
            #[cfg(feature = "od7-read-trace")]
            Some(put_source),
        );
        #[cfg(feature = "od7-read-trace")]
        if let Some(proposal) = incoming {
            proposal.finish(&state, matches!(accepted, Ok(true)));
        }
        #[cfg(feature = "od7-read-trace")]
        let step_ns = od7_read_trace::elapsed_ns(step_started);
        #[cfg(feature = "od7-read-trace")]
        let ready_started = read_message.and_then(|_| od7_read_trace::start());
        #[cfg(feature = "od7-read-trace")]
        let read_message = read_message.zip(accepted.as_ref().ok().copied());
        let result = match accepted {
            Ok(true) => drain(&mut state, reservation),
            Ok(false) => Ok(Vec::new()),
            Err(error) => Err(error),
        };
        #[cfg(feature = "od7-read-trace")]
        {
            let read_stats = read_message.map(|message| {
                (
                    message,
                    od7_read_trace::elapsed_ns(ready_started),
                    od7_read_trace::flush_totals(),
                )
            });
            drop(state);
            if let Some(((message, accepted), ready_ns, (flushes, flush_ns))) = read_stats {
                message.record(
                    "step",
                    format_args!(
                        "{accepted}\t{lock_ns}\t{step_ns}\t{ready_ns}\t{}\t{}",
                        flushes - flush_before.0,
                        flush_ns - flush_before.1
                    ),
                );
            }
            if let Some(transition) = transition {
                transition.record(self.raft_node_id);
            }
        }
        result
    }

    /// Drain any pending raft ready state and return outbound peer messages.
    pub fn drain_ready(&self) -> CacheResult<Vec<RaftWireMessage>> {
        self.raft
            .lock()
            .expect("raft metadata state poisoned")
            .drain_ready()
    }

    /// Report completion or failure of a snapshot transport attempt.
    ///
    /// Raft keeps a follower in snapshot progress until the transport reports
    /// an outcome. Reporting failure releases that progress for a bounded retry.
    pub fn report_snapshot_delivery(
        &self,
        peer_id: u64,
        delivered: bool,
    ) -> CacheResult<Vec<RaftWireMessage>> {
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        report_snapshot_delivery_outcome(&mut state, peer_id, delivered);
        state.drain_ready()
    }

    /// Report a snapshot transport outcome without draining new ready state.
    ///
    /// The server HTTP sender uses this form from inside its outbound task.
    /// Any work made ready by the report remains owned by the normal bounded
    /// drive loop instead of being drained and accidentally discarded.
    pub fn report_snapshot_delivery_deferred(&self, peer_id: u64, delivered: bool) {
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        report_snapshot_delivery_outcome(&mut state, peer_id, delivered);
    }

    /// Persist a metadata snapshot and compact the durable log at the current
    /// applied index.
    ///
    /// This method deliberately does not accept an arbitrary index: the
    /// runtime only owns a materialized state-machine image for its current
    /// applied progress. Server callers must additionally guard this narrow
    /// seam behind an explicit off-by-default operator/test control.
    pub fn compact_applied_log_to_snapshot(&self) -> CacheResult<u64> {
        self.raft
            .lock()
            .expect("raft metadata state poisoned")
            .compact_applied_log_to_snapshot(self.raft_node_id)
    }

    /// Return durable-log progress used to observe compaction boundaries.
    pub fn log_compaction_observation(&self) -> CacheResult<RaftLogCompactionObservation> {
        self.raft
            .lock()
            .expect("raft metadata state poisoned")
            .log_compaction_observation(self.raft_node_id)
    }

    /// Measure the exact protobuf `MsgSnapshot` candidate before compaction.
    ///
    /// The observation is read-only. A false `transportable` result means the
    /// current snapshot must not replace the last deliverable snapshot or
    /// truncate its retained Raft tail.
    pub fn snapshot_size_observation(&self) -> CacheResult<RaftSnapshotSizeObservation> {
        self.raft
            .lock()
            .expect("raft metadata state poisoned")
            .snapshot_size_observation(self.raft_node_id)
    }

    /// Backward-compatible failpoint-test alias for the production-neutral
    /// compaction primitive.
    #[cfg(feature = "test-failpoints")]
    pub fn compact_applied_log_to_snapshot_for_tests(&self) -> CacheResult<u64> {
        self.compact_applied_log_to_snapshot()
    }

    /// Return outbound messages captured while committing metadata commands.
    pub fn take_outbound_messages(&self) -> Vec<RaftWireMessage> {
        std::mem::take(
            &mut self
                .raft
                .lock()
                .expect("raft metadata state poisoned")
                .outbound_messages,
        )
    }

    /// Return the current raft soft-state leader id.
    ///
    /// Raft-rs uses `0` when no leader is known, such as during an election.
    pub fn leader_id(&self) -> Option<u64> {
        let state = self.raft.lock().expect("raft metadata state poisoned");
        known_leader_id(state.raw_node.raft.leader_id)
    }

    /// Return the current raft voter ids from the persisted conf state.
    pub fn voter_ids(&self) -> CacheResult<Vec<u64>> {
        self.raft
            .lock()
            .expect("raft metadata state poisoned")
            .persisted_voter_ids()
    }

    /// Capture the applied voters, members and current leadership under the Raft lock.
    pub fn drain_readiness_snapshot(&self) -> CacheResult<RaftDrainReadinessSnapshot> {
        let state = self.raft.lock().expect("raft metadata state poisoned");
        let raft = &state.raw_node.raft;
        Ok(RaftDrainReadinessSnapshot {
            voters: state.persisted_voter_ids()?,
            members: state.cluster.members(),
            local_leader_term: (raft.state == StateRole::Leader).then_some(raft.term),
        })
    }

    /// Return whether a proposed voter change may still be waiting for apply.
    ///
    /// Raft replaces another voter change proposed in this state with an empty
    /// entry. The answer covers changes forwarded by other members.
    pub fn voter_change_pending(&self) -> bool {
        self.raft
            .lock()
            .expect("raft metadata state poisoned")
            .raw_node
            .raft
            .has_pending_conf()
    }

    /// Return whether a metadata command id has been applied locally.
    pub fn command_applied(&self, command_id: &str) -> bool {
        let state = self.raft.lock().expect("raft metadata state poisoned");
        state.applied_command_ids.contains(command_id)
    }

    /// Propose adding a raft voter through raft-rs ConfChange.
    pub fn propose_add_voter(&self, raft_node_id: u64) -> CacheResult<Vec<RaftWireMessage>> {
        self.propose_voter_change(raft_node_id, ConfChangeType::AddNode)
    }

    /// Propose removing a raft voter through raft-rs ConfChange.
    pub fn propose_remove_voter(&self, raft_node_id: u64) -> CacheResult<Vec<RaftWireMessage>> {
        self.propose_voter_change(raft_node_id, ConfChangeType::RemoveNode)
    }

    /// Request removing a raft voter through raft-rs ConfChange.
    ///
    /// Unlike the leader-only `propose_remove_voter` helper, this allows a
    /// follower with a known leader to forward its own graceful-drain removal.
    pub fn request_remove_voter(&self, raft_node_id: u64) -> CacheResult<Vec<RaftWireMessage>> {
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        state.request_voter_change(raft_node_id, ConfChangeType::RemoveNode)
    }

    /// Return a runtime snapshot.
    pub fn snapshot(&self) -> RaftMetadataRuntimeSnapshot {
        let state = self.raft.lock().expect("raft metadata state poisoned");
        let hard_state = state.raw_node.raft.hard_state();
        RaftMetadataRuntimeSnapshot {
            raft_node_id: self.raft_node_id,
            term: state.raw_node.raft.term,
            commit_index: hard_state.commit,
            last_log_index: state.raw_node.raft.raft_log.last_index(),
            applied_index: state.applied_index,
            role: state.raw_node.raft.state.into(),
            commands_committed: state.commands.len(),
            snapshot_installs: state.snapshot_installs,
            last_command: state
                .commands
                .last()
                .map(|envelope| envelope.command.clone()),
            duplicate_commands: state
                .results
                .iter()
                .filter(|result| result.status == RaftCommandStatus::Duplicate)
                .count(),
            last_result: state.results.last().cloned(),
        }
    }

    /// Export the applied metadata snapshot for in-memory recovery.
    ///
    /// # Example
    ///
    /// ```rust
    /// use hydracache::{ClusterCandidate, ClusterControlPlane, ClusterGeneration};
    /// use hydracache_cluster_raft::RaftMetadataRuntime;
    ///
    /// # #[tokio::main]
    /// # async fn main() -> hydracache::CacheResult<()> {
    /// let runtime = RaftMetadataRuntime::single_node("orders", 1)?;
    /// runtime
    ///     .join_member(
    ///         ClusterCandidate::member("member-a").generation(ClusterGeneration::new(1)),
    ///     )
    ///     .await?;
    ///
    /// let exported = runtime.export_snapshot();
    /// let recovered = RaftMetadataRuntime::from_snapshot(exported)?;
    ///
    /// assert_eq!(recovered.snapshot().commands_committed, 1);
    /// # Ok(())
    /// # }
    /// ```
    pub fn export_snapshot(&self) -> RaftMetadataRuntimeExport {
        let state = self.raft.lock().expect("raft metadata state poisoned");
        RaftMetadataRuntimeExport {
            cluster_name: self.cluster.name().to_owned(),
            raft_node_id: self.raft_node_id,
            applied_index: state.applied_index,
            commands: state.commands.clone(),
        }
    }

    fn restore_export(&self, snapshot: RaftMetadataRuntimeExport) -> CacheResult<()> {
        let staged = stage_metadata_snapshot(snapshot)?;
        self.raft
            .lock()
            .expect("raft metadata state poisoned")
            .publish_staged_metadata_snapshot(staged, false)
    }

    fn restore_committed_state(
        &self,
        durable_snapshot: Snapshot,
        entries: Vec<Entry>,
        recovered_applied_index: u64,
    ) -> CacheResult<()> {
        {
            let mut state = self.raft.lock().expect("raft metadata state poisoned");
            state.cached_partition_snapshot = None;
            state.reset_put_history("committed_state_restored", Some(recovered_applied_index));
            state.commands.clear();
            state.value_prefixes.clear();
            state.value_promotions.clear();
            state.value_repairs.clear();
            state.primary_rebalance = None;
            state.applied_command_ids.clear();
            state.results.clear();
            state.applied_index = 0;
            if !durable_snapshot.data.is_empty() {
                state.install_metadata_snapshot(&durable_snapshot)?;
            }
        }
        let snapshot_index = durable_snapshot.get_metadata().index;
        for entry in entries {
            if entry.index <= snapshot_index
                || entry.index > recovered_applied_index
                || entry.data.is_empty()
                || entry.get_entry_type() != EntryType::EntryNormal
            {
                continue;
            }
            self.apply_recovered_envelope_at(decode_envelope(entry.data.as_ref())?, entry.index)?;
        }
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        state.applied_index = state.applied_index.max(recovered_applied_index);
        state
            .raw_node
            .raft
            .raft_log
            .store
            .mark_applied(state.applied_index)
            .map_err(to_cache_error)?;
        Ok(())
    }

    fn commit_command(
        &self,
        command_id: String,
        command: RaftMetadataCommand,
    ) -> CacheResult<RaftCommandResult> {
        self.raft
            .lock()
            .expect("raft metadata state poisoned")
            .commit_command(RaftMetadataCommandEnvelope {
                command_id,
                command,
            })
    }

    async fn wait_for_forwarded_apply(&self, result: &RaftCommandResult) -> CacheResult<()> {
        if result.status != RaftCommandStatus::Forwarded {
            return Ok(());
        }
        for _ in 0..FORWARDED_APPLY_WAIT_ATTEMPTS {
            if self.command_applied(&result.command_id) {
                return Ok(());
            }
            sleep(FORWARDED_APPLY_WAIT_INTERVAL).await;
        }
        Err(CacheError::Backend(format!(
            "raft metadata command {} was forwarded but not applied locally before timeout",
            result.command_id
        )))
    }

    fn propose_voter_change(
        &self,
        raft_node_id: u64,
        change_type: ConfChangeType,
    ) -> CacheResult<Vec<RaftWireMessage>> {
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        state.propose_voter_change(raft_node_id, change_type)
    }

    fn apply_recovered_envelope_at(
        &self,
        envelope: RaftMetadataCommandEnvelope,
        index: u64,
    ) -> CacheResult<()> {
        let mut state = self.raft.lock().expect("raft metadata state poisoned");
        state.cached_partition_snapshot = None;
        if !state.applied_command_ids.contains(&envelope.command_id) {
            materialize_committed_command(&self.cluster, &envelope.command)?;
            let state = &mut *state;
            state
                .applied_command_ids
                .insert(envelope.command_id.clone());
            apply_partition_metadata(
                &self.cluster,
                &mut state.value_prefixes,
                &mut state.value_promotions,
                &mut state.value_repairs,
                &mut state.primary_rebalance,
                &envelope.command,
            );
            state.commands.push(envelope);
        }
        state.applied_index = state.applied_index.max(index);
        Ok(())
    }

    fn persist_metadata(&self) -> CacheResult<()> {
        if let Some(store) = &self.metadata_store {
            store.save(self.export_snapshot())?;
        }
        Ok(())
    }

    #[cfg(test)]
    fn fail_next_proposal_for_test(&self) {
        self.raft
            .lock()
            .expect("raft metadata state poisoned")
            .fail_next_proposal = true;
    }
}

fn command_id_for(command: &RaftMetadataCommand) -> String {
    match command {
        RaftMetadataCommand::MemberUpsert {
            node_id,
            generation,
            ..
        } => format!(
            "member-upsert:{}:{}",
            command_id_node(node_id),
            generation.value()
        ),
        RaftMetadataCommand::ClientUpsert {
            node_id,
            generation,
            ..
        } => format!(
            "client-upsert:{}:{}",
            command_id_node(node_id),
            generation.value()
        ),
        RaftMetadataCommand::NodeLeft { node_id, epoch, .. } => {
            format!("node-left:{}:{}", command_id_node(node_id), epoch.value())
        }
        RaftMetadataCommand::CommitTopology { epoch, members } => format!(
            "commit-topology:{}:{}",
            epoch.value(),
            members
                .iter()
                .map(command_id_node)
                .collect::<Vec<_>>()
                .join(",")
        ),
        RaftMetadataCommand::CommitValuePrefix(prefix) => {
            format!(
                "w10c-prefix-{}-{:02x?}",
                prefix.partition.value(),
                prefix.digest
            )
        }
        RaftMetadataCommand::PromoteValuePartition(plan) => {
            // Encode the full proposal so a rejected variant cannot suppress
            // another proposal at the same epoch.
            let bytes = serde_json::to_vec(plan).expect("promotion serializes");
            format!("w10e-promotion-{:02x?}", bytes)
        }
        RaftMetadataCommand::ReplaceValueReplica(plan) => {
            let bytes = serde_json::to_vec(plan).expect("replica repair serializes");
            format!("w10f-repair-{:02x?}", bytes)
        }
        RaftMetadataCommand::PrimaryRebalance(operation) => {
            let bytes = serde_json::to_vec(operation).expect("primary wave serializes");
            format!("w10f-primary-wave-{:02x?}", bytes)
        }
    }
}

fn apply_partition_metadata(
    cluster: &InMemoryCluster,
    prefixes: &mut BTreeMap<hydracache::PartitionId, hydracache::PartitionValuePrefix>,
    promotions: &mut BTreeMap<hydracache::PartitionId, hydracache::PartitionPromotion>,
    repairs: &mut BTreeMap<hydracache::PartitionId, hydracache::PartitionReplicaRepair>,
    wave: &mut Option<hydracache::PrimaryRebalanceWave>,
    command: &RaftMetadataCommand,
) {
    if let RaftMetadataCommand::CommitValuePrefix(prefix) = command {
        let (version, digest) = prefixes
            .get(&prefix.partition)
            .map_or((0, [0; 32]), |old| (old.version, old.digest));
        if prefix.partition.value() < 271
            && cluster.epoch() == prefix.epoch
            && version.checked_add(1) == Some(prefix.version)
            && digest == prefix.previous
        {
            prefixes.insert(prefix.partition, *prefix);
        }
    }
    if let RaftMetadataCommand::PromoteValuePartition(plan) = command {
        if plan.partition.value() < 271
            && cluster.epoch() == plan.old_epoch
            && prefixes.get(&plan.partition).copied() == plan.required
            && primary_rebalance::allows_handoff(
                wave.as_ref(),
                plan,
                &cluster.members(),
                promotions.get(&plan.partition),
                repairs.get(&plan.partition),
            )
            && valid_promotion(
                &cluster.members(),
                promotions.get(&plan.partition),
                repairs.get(&plan.partition),
                plan,
                wave.as_ref()
                    .and_then(hydracache::PrimaryRebalanceWave::head)
                    .is_some_and(|head| head.recovery),
            )
            && cluster.apply_partition_epoch(plan.old_epoch, plan.new_epoch)
        {
            promotions.insert(plan.partition, plan.clone());
            repairs.remove(&plan.partition);
            if let Some(current) = wave
                .as_mut()
                .filter(|current| Some(current.id) == plan.wave)
            {
                current.completed += 1;
            }
        }
    }
    if let RaftMetadataCommand::ReplaceValueReplica(repair) = command {
        if !primary_rebalance::allows_seed(wave.as_ref(), repair) {
            return;
        }
        let slot = value_repair_slot(
            &cluster.members(),
            cluster.epoch(),
            prefixes.get(&repair.partition).copied(),
            promotions.get(&repair.partition),
            repairs.get(&repair.partition),
            repair,
        );
        if let Some(slot) =
            slot.filter(|_| cluster.apply_partition_epoch(repair.old_epoch, repair.new_epoch))
        {
            if let Some(active) = promotions.get_mut(&repair.partition) {
                active.backups[slot] = repair.target.clone();
            }
            repairs.insert(repair.partition, repair.clone());
        }
    }
    if let RaftMetadataCommand::PrimaryRebalance(operation) = command {
        primary_rebalance::apply_control(cluster, wave, prefixes, promotions, repairs, operation);
    }
}

fn value_repair_slot(
    members: &[ClusterMember],
    epoch: ClusterEpoch,
    required: Option<hydracache::PartitionValuePrefix>,
    promotion: Option<&hydracache::PartitionPromotion>,
    previous: Option<&hydracache::PartitionReplicaRepair>,
    repair: &hydracache::PartitionReplicaRepair,
) -> Option<usize> {
    use hydracache::ClusterReplicationStrategy;
    if repair.partition.value() >= 271 {
        return None;
    }
    if let Some(promotion) = promotion {
        if repair.prior_backups.is_some() {
            return None;
        }
        return repair.replacement_slot(
            &promotion.new_owner,
            &promotion.backups,
            epoch,
            required,
            members,
        );
    }
    let before = repair.prior_backups.as_ref()?;
    if !(1..=2).contains(&before.len()) {
        return None;
    }
    if let Some(previous) = previous {
        if previous.owner != repair.owner || previous.repaired_backups().as_ref() != Some(before) {
            return None;
        }
    } else {
        let ranked = hydracache::RendezvousClusterOwnership.replicas_for_key(
            &format!("partition-{}", repair.partition.value()),
            members,
            before.len() + 1,
        )?;
        if ranked.primary != repair.owner.node
            || ranked.backups.len() != before.len()
            || ranked.backups.iter().zip(before).any(|(id, identity)| {
                id != &identity.node
                    || !members.iter().any(|member| {
                        member.node_id == identity.node && member.generation == identity.generation
                    })
            })
        {
            return None;
        }
    }
    repair.replacement_slot(&repair.owner, before, epoch, required, members)
}

fn valid_promotion(
    members: &[ClusterMember],
    previous: Option<&hydracache::PartitionPromotion>,
    repair: Option<&hydracache::PartitionReplicaRepair>,
    plan: &hydracache::PartitionPromotion,
    reserve_retired_owner: bool,
) -> bool {
    use hydracache::ClusterReplicationStrategy;
    if !(1..=2).contains(&plan.backups.len()) || plan.old_owner.node == plan.new_owner.node {
        return false;
    }
    let mut destinations = BTreeSet::new();
    if std::iter::once(&plan.new_owner)
        .chain(&plan.backups)
        .any(|identity| {
            !destinations.insert(&identity.node)
                || !(members.iter().any(|member| {
                    member.node_id == identity.node && member.generation == identity.generation
                }) || (reserve_retired_owner && identity == &plan.old_owner))
        })
    {
        return false;
    }
    if let Some(previous) = previous {
        return previous.backups.len() == plan.backups.len()
            && previous.new_owner == plan.old_owner
            && previous.backups.contains(&plan.new_owner);
    }
    if let Some(repair) = repair {
        return repair.owner == plan.old_owner
            && repair.repaired_backups().is_some_and(|backups| {
                backups.len() == plan.backups.len() && backups.contains(&plan.new_owner)
            });
    }
    let Some(ranked) = hydracache::RendezvousClusterOwnership.replicas_for_key(
        &format!("partition-{}", plan.partition.value()),
        members,
        plan.backups.len() + 1,
    ) else {
        return false;
    };
    ranked.primary == plan.old_owner.node
        && ranked.backups.contains(&plan.new_owner.node)
        && members.iter().any(|member| {
            member.node_id == plan.old_owner.node && member.generation == plan.old_owner.generation
        })
}

fn validate_snapshot_identity(
    config: &RaftMetadataRuntimeConfig,
    snapshot: &RaftMetadataRuntimeExport,
) -> CacheResult<()> {
    if snapshot.cluster_name != config.cluster_name {
        return Err(CacheError::Backend(format!(
            "raft metadata store snapshot cluster '{}' does not match configured cluster '{}'",
            snapshot.cluster_name, config.cluster_name
        )));
    }
    if snapshot.raft_node_id != config.raft_node_id {
        return Err(CacheError::Backend(format!(
            "raft metadata store snapshot node {} does not match configured node {}",
            snapshot.raft_node_id, config.raft_node_id
        )));
    }
    Ok(())
}

fn validate_snapshot_apply_contract(snapshot: &RaftMetadataRuntimeExport) -> CacheResult<()> {
    if snapshot.applied_index < snapshot.commands.len() as u64 {
        let tail_index = snapshot.applied_index.saturating_add(1).max(1) as usize;
        let command_id = snapshot
            .commands
            .get(tail_index.saturating_sub(1))
            .or_else(|| snapshot.commands.last())
            .map(|envelope| envelope.command_id.as_str())
            .unwrap_or("<none>");
        return Err(CacheError::Backend(format!(
            "raft snapshot apply error: inconsistent snapshot membership indexes: snapshot_index={}, command_count={}, tail_index={}, command_id={}",
            snapshot.applied_index,
            snapshot.commands.len(),
            tail_index,
            command_id
        )));
    }

    let mut seen = BTreeSet::new();
    for (offset, envelope) in snapshot.commands.iter().enumerate() {
        let tail_index = offset + 1;
        if envelope.command_id.is_empty() {
            return Err(CacheError::Backend(format!(
                "raft snapshot apply error: empty command id: snapshot_index={}, tail_index={}",
                snapshot.applied_index, tail_index
            )));
        }
        let expected = command_id_for(&envelope.command);
        if envelope.command_id != expected {
            return Err(CacheError::Backend(format!(
                "raft snapshot apply error: command id does not match command: snapshot_index={}, tail_index={}, command_id={}, expected_command_id={}",
                snapshot.applied_index, tail_index, envelope.command_id, expected
            )));
        }
        if !seen.insert(envelope.command_id.as_str()) {
            return Err(CacheError::Backend(format!(
                "raft snapshot apply error: duplicate command id: snapshot_index={}, tail_index={}, command_id={}",
                snapshot.applied_index, tail_index, envelope.command_id
            )));
        }
    }
    Ok(())
}

fn stage_metadata_snapshot(
    snapshot: RaftMetadataRuntimeExport,
) -> CacheResult<StagedMetadataSnapshot> {
    validate_snapshot_apply_contract(&snapshot)?;
    let staged_cluster = InMemoryCluster::new(snapshot.cluster_name.clone());
    let mut applied_command_ids = BTreeSet::new();
    let mut value_prefixes = BTreeMap::new();
    let mut value_promotions = BTreeMap::new();
    let mut value_repairs = BTreeMap::new();
    let mut primary_rebalance = None;
    for (offset, envelope) in snapshot.commands.iter().enumerate() {
        let tail_index = offset + 1;
        materialize_snapshot_command(&staged_cluster, &envelope.command).map_err(|error| {
            snapshot_apply_error(
                snapshot.applied_index,
                tail_index,
                &envelope.command_id,
                error,
            )
        })?;
        apply_partition_metadata(
            &staged_cluster,
            &mut value_prefixes,
            &mut value_promotions,
            &mut value_repairs,
            &mut primary_rebalance,
            &envelope.command,
        );
        if !applied_command_ids.insert(envelope.command_id.clone()) {
            return Err(snapshot_apply_error(
                snapshot.applied_index,
                tail_index,
                &envelope.command_id,
                CacheError::Backend("duplicate raft snapshot command id".to_owned()),
            ));
        }
    }
    Ok(StagedMetadataSnapshot {
        cluster: staged_cluster,
        applied_index: snapshot.applied_index,
        commands: snapshot.commands,
        applied_command_ids,
        value_prefixes,
        value_promotions,
        value_repairs,
        primary_rebalance,
    })
}

fn validate_inbound_metadata_snapshot(
    cluster_name: &str,
    message: &RaftMessage,
) -> CacheResult<()> {
    if message.get_msg_type() != MessageType::MsgSnapshot {
        return Ok(());
    }
    if !message.has_snapshot() {
        return Err(CacheError::Decode(
            "raft MsgSnapshot is missing its snapshot field".to_owned(),
        ));
    }
    let snapshot = message.get_snapshot();
    // Empty snapshot data is the existing raft-only compatibility path. It
    // carries log/configuration progress but no HydraCache metadata image.
    if snapshot.data.is_empty() {
        return Ok(());
    }

    let export = decode_metadata_snapshot_payload(snapshot.data.as_ref())?;
    if export.applied_index != snapshot.get_metadata().index {
        return Err(CacheError::Decode(format!(
            "raft metadata snapshot payload index {} does not match raft snapshot index {}",
            export.applied_index,
            snapshot.get_metadata().index
        )));
    }
    if export.cluster_name != cluster_name {
        return Err(CacheError::Decode(format!(
            "raft metadata snapshot cluster '{}' does not match runtime cluster '{}'",
            export.cluster_name, cluster_name
        )));
    }
    if export.raft_node_id != message.from {
        return Err(CacheError::Decode(format!(
            "raft metadata snapshot source {} does not match protobuf sender {}",
            export.raft_node_id, message.from
        )));
    }
    stage_metadata_snapshot(export).map(|_| ())
}

fn command_id_node(node_id: &ClusterNodeId) -> String {
    node_id.as_str().replace('|', "%7C").replace(':', "%3A")
}

fn predicted_member_epoch(cluster: &InMemoryCluster, candidate: &ClusterCandidate) -> ClusterEpoch {
    let should_advance = cluster
        .members()
        .into_iter()
        .find(|member| member.node_id == candidate.node_id)
        .map(|existing| existing.generation < candidate.generation)
        .unwrap_or(true);
    if should_advance {
        ClusterEpoch::new(cluster.epoch().value().saturating_add(1))
    } else {
        cluster.epoch()
    }
}

fn predicted_leave_epoch(
    cluster: &InMemoryCluster,
    node_id: &ClusterNodeId,
) -> Option<(ClusterRole, ClusterEpoch)> {
    if let Some(member) = cluster
        .members()
        .into_iter()
        .find(|member| &member.node_id == node_id)
    {
        return Some((
            member.role,
            ClusterEpoch::new(cluster.epoch().value().saturating_add(1)),
        ));
    }
    cluster
        .clients()
        .into_iter()
        .find(|member| &member.node_id == node_id)
        .map(|member| (member.role, cluster.epoch()))
}

fn reject_stale_candidate(
    cluster: &InMemoryCluster,
    candidate: &ClusterCandidate,
) -> CacheResult<()> {
    let existing = cluster
        .members()
        .into_iter()
        .chain(cluster.clients())
        .find(|member| member.node_id == candidate.node_id);
    if let Some(existing) = existing {
        if existing.generation > candidate.generation {
            return Err(CacheError::Backend(format!(
                "stale cluster generation for node '{}': existing {}, attempted {}",
                candidate.node_id,
                existing.generation.value(),
                candidate.generation.value()
            )));
        }
    }
    Ok(())
}

fn find_materialized(
    cluster: &InMemoryCluster,
    node_id: &ClusterNodeId,
    role: ClusterRole,
) -> Option<ClusterMember> {
    match role {
        ClusterRole::Member => cluster
            .members()
            .into_iter()
            .find(|member| &member.node_id == node_id),
        ClusterRole::Client => cluster
            .clients()
            .into_iter()
            .find(|member| &member.node_id == node_id),
        ClusterRole::Local => None,
    }
}

fn materialize_command(
    cluster: &InMemoryCluster,
    command: &RaftMetadataCommand,
) -> CacheResult<Option<ClusterMembershipEvent>> {
    match command {
        RaftMetadataCommand::MemberUpsert {
            node_id,
            generation,
            ..
        } => {
            cluster
                .join_member(ClusterCandidate::member(node_id.clone()).generation(*generation))?;
            Ok(None)
        }
        RaftMetadataCommand::ClientUpsert {
            node_id,
            generation,
            ..
        } => {
            cluster
                .join_client(ClusterCandidate::client(node_id.clone()).generation(*generation))?;
            Ok(None)
        }
        RaftMetadataCommand::NodeLeft { node_id, .. } => {
            let generation = cluster
                .members()
                .into_iter()
                .chain(cluster.clients())
                .find(|member| member.node_id == *node_id)
                .map(|member| member.generation);
            if let Some(generation) = generation {
                cluster.leave(node_id, generation)
            } else {
                Ok(None)
            }
        }
        RaftMetadataCommand::CommitTopology { .. }
        | RaftMetadataCommand::CommitValuePrefix(_)
        | RaftMetadataCommand::PromoteValuePartition(_)
        | RaftMetadataCommand::ReplaceValueReplica(_)
        | RaftMetadataCommand::PrimaryRebalance(_) => Ok(None),
    }
}

fn materialize_snapshot_command(
    cluster: &InMemoryCluster,
    command: &RaftMetadataCommand,
) -> CacheResult<Option<ClusterMembershipEvent>> {
    if let RaftMetadataCommand::NodeLeft { node_id, role, .. } = command {
        let present = find_materialized(cluster, node_id, *role).is_some();
        if !present {
            return Err(CacheError::Backend(format!(
                "node-left references absent {role:?} '{node_id}'"
            )));
        }
    }
    materialize_command(cluster, command)
}

fn snapshot_apply_error(
    snapshot_index: u64,
    tail_index: usize,
    command_id: &str,
    error: CacheError,
) -> CacheError {
    CacheError::Backend(format!(
        "raft snapshot apply error: snapshot_index={snapshot_index}, tail_index={tail_index}, command_id={command_id}: {error}"
    ))
}

// The return value reports a change to the materialized member roster.
fn materialize_committed_command(
    cluster: &InMemoryCluster,
    command: &RaftMetadataCommand,
) -> CacheResult<bool> {
    match command {
        RaftMetadataCommand::MemberUpsert {
            node_id,
            generation,
            ..
        } => {
            if find_materialized(cluster, node_id, ClusterRole::Member)
                .is_some_and(|member| member.generation >= *generation)
            {
                return Ok(false);
            }
            materialize_command(cluster, command)?;
            Ok(true)
        }
        RaftMetadataCommand::ClientUpsert {
            node_id,
            generation,
            ..
        } => {
            if find_materialized(cluster, node_id, ClusterRole::Client)
                .is_some_and(|member| member.generation >= *generation)
            {
                return Ok(false);
            }
            materialize_command(cluster, command)?;
            Ok(false)
        }
        RaftMetadataCommand::NodeLeft { node_id, .. } => {
            let present = find_materialized(cluster, node_id, ClusterRole::Member).is_some()
                || find_materialized(cluster, node_id, ClusterRole::Client).is_some();
            if !present {
                return Ok(false);
            }
            Ok(matches!(
                materialize_command(cluster, command)?,
                Some(ClusterMembershipEvent::NodeLeft {
                    role: ClusterRole::Member,
                    ..
                })
            ))
        }
        RaftMetadataCommand::CommitTopology { .. }
        | RaftMetadataCommand::CommitValuePrefix(_)
        | RaftMetadataCommand::PromoteValuePartition(_)
        | RaftMetadataCommand::ReplaceValueReplica(_)
        | RaftMetadataCommand::PrimaryRebalance(_) => Ok(false),
    }
}

impl<S> RaftRuntimeState<S>
where
    S: RaftLogStore,
{
    fn persisted_voter_ids(&self) -> CacheResult<Vec<u64>> {
        Ok(self
            .raw_node
            .raft
            .raft_log
            .store
            .initial_state()
            .map_err(to_cache_error)?
            .conf_state
            .voters)
    }

    #[cfg(feature = "od7-read-trace")]
    fn timing_authority(&self) -> Option<od7_raft_timing::ElectionState> {
        self.tick_timing
            .as_ref()
            .map(|_| od7_raft_timing::ElectionState::read(&self.raw_node))
    }

    #[cfg(feature = "od7-read-trace")]
    fn timing_transition(
        &self,
        before: Option<od7_raft_timing::ElectionState>,
        source: od7_raft_timing::Source,
    ) -> Option<od7_raft_timing::Transition> {
        od7_raft_timing::Transition::capture(before, &self.raw_node, source)
    }

    fn campaign(&mut self) -> CacheResult<()> {
        let result = self.raw_node.campaign();
        self.check_put_authority_inner(
            #[cfg(feature = "od7-read-trace")]
            Some(("campaign", 0, 0)),
        );
        result.map_err(to_cache_error)
    }

    fn publish_staged_metadata_snapshot(
        &mut self,
        staged: StagedMetadataSnapshot,
        count_install: bool,
    ) -> CacheResult<()> {
        if staged.cluster.name() != self.cluster.name() {
            return Err(CacheError::Backend(format!(
                "raft metadata snapshot cluster '{}' does not match runtime cluster '{}'",
                staged.cluster.name(),
                self.cluster.name()
            )));
        }

        self.cached_partition_snapshot = None;
        self.reset_put_history("metadata_snapshot_published", None);
        #[cfg(feature = "od7-read-trace")]
        self.clear_put_effects();
        self.commands = staged.commands;
        self.applied_command_ids = staged.applied_command_ids;
        self.value_prefixes = staged.value_prefixes;
        self.value_promotions = staged.value_promotions;
        self.value_repairs = staged.value_repairs;
        self.primary_rebalance = staged.primary_rebalance;
        self.results.clear();
        self.applied_index = staged.applied_index;
        // The cluster names were checked above, so replacement has no
        // recoverable failure after the runtime metadata has been staged.
        self.cluster.replace_membership_from(staged.cluster)?;
        if count_install {
            self.snapshot_installs = self.snapshot_installs.saturating_add(1);
        }
        Ok(())
    }

    fn propose_voter_change(
        &mut self,
        raft_node_id: u64,
        change_type: ConfChangeType,
    ) -> CacheResult<Vec<RaftWireMessage>> {
        if self.raw_node.raft.state != StateRole::Leader {
            return Err(CacheError::Backend(
                "raft voter changes must be proposed by the leader".to_owned(),
            ));
        }
        let mut change = ConfChange {
            node_id: raft_node_id.max(1),
            ..ConfChange::default()
        };
        change.set_change_type(change_type);
        #[cfg(feature = "od7-read-trace")]
        let trace = od7_epoch_trace::Proposal::config(self, &change, "propose_voter");
        let submitted = self.raw_node.propose_conf_change(Vec::new(), change);
        self.check_put_authority();
        #[cfg(feature = "od7-read-trace")]
        if let Some(proposal) = trace {
            proposal.finish(self, submitted.is_ok());
        }
        submitted.map_err(to_cache_error)?;
        self.drain_ready()
    }

    fn request_voter_change(
        &mut self,
        raft_node_id: u64,
        change_type: ConfChangeType,
    ) -> CacheResult<Vec<RaftWireMessage>> {
        if self.raw_node.raft.state != StateRole::Leader
            && known_leader_id(self.raw_node.raft.leader_id).is_none()
        {
            return Err(CacheError::Backend(
                "raft voter changes require a known leader".to_owned(),
            ));
        }
        let mut change = ConfChange {
            node_id: raft_node_id.max(1),
            ..ConfChange::default()
        };
        change.set_change_type(change_type);
        #[cfg(feature = "od7-read-trace")]
        let trace = od7_epoch_trace::Proposal::config(self, &change, "request_voter");
        let submitted = self.raw_node.propose_conf_change(Vec::new(), change);
        self.check_put_authority();
        #[cfg(feature = "od7-read-trace")]
        if let Some(proposal) = trace {
            proposal.finish(self, submitted.is_ok());
        }
        submitted.map_err(to_cache_error)?;
        self.drain_ready()
    }

    fn commit_command(
        &mut self,
        envelope: RaftMetadataCommandEnvelope,
    ) -> CacheResult<RaftCommandResult> {
        self.commit_command_if(envelope, || true)
            .map(|result| result.expect("unconditional Raft command must be admitted"))
    }

    fn commit_command_if(
        &mut self,
        envelope: RaftMetadataCommandEnvelope,
        admit: impl FnOnce() -> bool,
    ) -> CacheResult<Option<RaftCommandResult>> {
        #[cfg(feature = "od7-read-trace")]
        let trace = od7_epoch_trace::Proposal::local(self, &envelope);
        if self.applied_command_ids.contains(&envelope.command_id) {
            #[cfg(feature = "od7-read-trace")]
            if let Some(proposal) = trace {
                proposal.duplicate();
            }
            let result = RaftCommandResult {
                command_id: envelope.command_id,
                status: RaftCommandStatus::Duplicate,
                applied_index: self.applied_index,
            };
            self.results.push(result.clone());
            return Ok(Some(result));
        }
        #[cfg(test)]
        if self.fail_next_proposal {
            self.fail_next_proposal = false;
            #[cfg(feature = "od7-read-trace")]
            if let Some(proposal) = trace {
                proposal.finish(self, false);
            }
            return Err(CacheError::Backend(
                "forced raft proposal failure".to_owned(),
            ));
        }
        let command_id = envelope.command_id.clone();
        if self.raw_node.raft.state != StateRole::Leader
            && known_leader_id(self.raw_node.raft.leader_id).is_none()
        {
            #[cfg(feature = "od7-read-trace")]
            if let Some(proposal) = trace {
                proposal.finish(self, false);
            }
            return Err(CacheError::Backend(
                "no raft leader; retry metadata proposal after election".to_owned(),
            ));
        }
        let payload = encode_envelope(&envelope);
        if !admit() {
            #[cfg(feature = "od7-read-trace")]
            if let Some(proposal) = trace {
                proposal.finish(self, false);
            }
            return Ok(None);
        }
        let submitted = self.raw_node.propose(vec![], payload);
        self.check_put_authority();
        #[cfg(feature = "od7-read-trace")]
        if let Some(proposal) = trace {
            proposal.finish(self, submitted.is_ok());
        }
        submitted.map_err(to_cache_error)?;
        let outbound = self.drain_ready()?;
        self.outbound_messages.extend(outbound);
        let status = if self.applied_command_ids.contains(&command_id) {
            RaftCommandStatus::Committed
        } else {
            RaftCommandStatus::Forwarded
        };
        let result = RaftCommandResult {
            command_id,
            status,
            applied_index: self.applied_index,
        };
        self.results.push(result.clone());
        Ok(Some(result))
    }

    fn build_applied_snapshot(&self, raft_node_id: u64) -> CacheResult<Snapshot> {
        if self.applied_index == 0 {
            return Err(CacheError::Backend(
                "cannot compact raft metadata log before any entry is applied".to_owned(),
            ));
        }
        let commit_index = self.raw_node.raft.hard_state().commit;
        if self.applied_index > commit_index {
            return Err(CacheError::Backend(format!(
                "cannot compact raft metadata log at applied index {} past committed index {commit_index}",
                self.applied_index
            )));
        }
        let store = self.raw_node.raft.raft_log.store.clone();
        let term = store.term(self.applied_index).map_err(to_cache_error)?;
        let conf_state = store
            .initial_state()
            .map_err(to_cache_error)?
            .conf_state
            .clone();
        let export = RaftMetadataRuntimeExport {
            cluster_name: self.cluster.name().to_owned(),
            raft_node_id,
            applied_index: self.applied_index,
            commands: self.commands.clone(),
        };
        let mut snapshot = Snapshot::default();
        snapshot.mut_metadata().index = self.applied_index;
        snapshot.mut_metadata().term = term;
        snapshot.mut_metadata().set_conf_state(conf_state);
        snapshot.data = encode_metadata_snapshot_payload(&export)?;
        Ok(snapshot)
    }

    fn snapshot_size_observation(
        &self,
        raft_node_id: u64,
    ) -> CacheResult<RaftSnapshotSizeObservation> {
        let snapshot = self.build_applied_snapshot(raft_node_id)?;
        let encoded_wire_bytes = encoded_snapshot_wire_bytes(&snapshot)?;
        Ok(RaftSnapshotSizeObservation {
            encoded_wire_bytes,
            max_wire_bytes: self.max_wire_bytes,
            transportable: encoded_wire_bytes <= self.max_wire_bytes,
        })
    }

    fn compact_applied_log_to_snapshot(&mut self, raft_node_id: u64) -> CacheResult<u64> {
        let snapshot = self.build_applied_snapshot(raft_node_id)?;
        let encoded_wire_bytes = encoded_snapshot_wire_bytes(&snapshot)?;
        if encoded_wire_bytes > self.max_wire_bytes {
            return Err(CacheError::Backend(format!(
                "raft snapshot compaction rejected: encoded MsgSnapshot is {} bytes, exceeding configured transport limit {} bytes; previous snapshot and retained log are unchanged",
                encoded_wire_bytes, self.max_wire_bytes
            )));
        }
        let store = self.raw_node.raft.raft_log.store.clone();
        store
            .save_snapshot(&snapshot, usize::MAX)
            .map_err(to_cache_error)?;
        Ok(self.applied_index)
    }

    fn log_compaction_observation(
        &self,
        raft_node_id: u64,
    ) -> CacheResult<RaftLogCompactionObservation> {
        let store = self.raw_node.raft.raft_log.store.clone();
        let snapshot_index = store
            .snapshot(0, raft_node_id)
            .map_err(to_cache_error)?
            .get_metadata()
            .index;
        let observation = RaftLogCompactionObservation {
            applied_index: self.applied_index,
            snapshot_index,
            first_log_index: store.first_index().map_err(to_cache_error)?,
            last_log_index: store.last_index().map_err(to_cache_error)?,
        };
        if observation.snapshot_index > observation.applied_index {
            return Err(CacheError::Backend(format!(
                "durable raft snapshot index {} is past applied index {}",
                observation.snapshot_index, observation.applied_index
            )));
        }
        Ok(observation)
    }

    fn drain_ready(&mut self) -> CacheResult<Vec<RaftWireMessage>> {
        self.drain_ready_with(|messages| messages.iter().map(RaftWireMessage::encode).collect())
    }

    fn drain_ready_with<T>(
        &mut self,
        finish: impl FnOnce(Vec<RaftMessage>) -> CacheResult<T>,
    ) -> CacheResult<T> {
        self.check_put_authority();
        let result = self.apply_ready().and_then(finish);
        if result.is_err() {
            self.fence_partition_view();
        }
        self.check_put_authority();
        #[cfg(feature = "od7-read-trace")]
        self.finish_put_effects();
        self.finish_read_indexes();
        #[cfg(feature = "od7-read-trace")]
        self.finish_put_progress();
        result
    }

    fn fence_partition_view(&mut self) {
        self.partition_view_fenced = true;
        self.cached_partition_snapshot = None;
        self.clear_put_watches("partition_view_fenced", None);
        #[cfg(feature = "od7-read-trace")]
        self.clear_put_effects();
    }

    fn apply_ready(&mut self) -> CacheResult<Vec<RaftMessage>> {
        let mut outbound = Vec::new();
        // Drop what an earlier failed pass left behind.
        self.removal_commits.clear();
        while self.raw_node.has_ready() {
            let store = self.raw_node.raft.raft_log.store.clone();
            let mut ready = self.raw_node.ready();
            #[cfg(feature = "od7-read-trace")]
            if let Some(stamp) = od7_read_trace::h6::now() {
                let raft = &self.raw_node.raft;
                use od7_read_trace::h6;
                h6::ready_messages(stamp, "ready_message", ready.messages(), raft.term);
                h6::ready_messages(
                    stamp,
                    "ready_persisted_message",
                    ready.persisted_messages(),
                    raft.term,
                );
                h6::ready_read_states(stamp, ready.read_states(), raft.id, raft.term);
            }

            if !ready.snapshot().is_empty() {
                self.reset_put_history(
                    "raft_snapshot_received",
                    Some(ready.snapshot().get_metadata().index),
                );
                store
                    .save_snapshot(ready.snapshot(), 0)
                    .map_err(to_cache_error)?;
                #[cfg(feature = "test-failpoints")]
                fail::fail_point!("raft_after_save_snapshot_before_entries", |_| {
                    Err(CacheError::Backend(
                        "injected crash after raft snapshot save before entries".to_owned(),
                    ))
                });
                #[cfg(feature = "test-failpoints")]
                fail::fail_point!("raft_after_install_snapshot_before_apply", |_| {
                    Err(CacheError::Backend(
                        "injected crash after raft snapshot install before apply".to_owned(),
                    ))
                });
                self.install_metadata_snapshot(ready.snapshot())?;
                self.reads.configuration_index = ready.snapshot().get_metadata().index;
                #[cfg(feature = "od7-read-trace")]
                od7_epoch_trace::snapshot(self, ready.snapshot());
            }

            self.record_read_states(ready.take_read_states());
            let committed_entries = ready.take_committed_entries();
            outbound.extend(ready.take_messages());
            outbound.extend(ready.take_persisted_messages());

            if !ready.entries().is_empty() {
                store.append(ready.entries()).map_err(to_cache_error)?;
                #[cfg(feature = "od7-read-trace")]
                od7_epoch_trace::append(self, ready.entries());
                #[cfg(feature = "od7-read-trace")]
                if od7_read_trace::lane_test_active() {
                    for entry in ready.entries().iter().filter(|entry| {
                        entry.get_entry_type() == EntryType::EntryNormal && !entry.data.is_empty()
                    }) {
                        if let Ok(RaftMetadataCommandEnvelope {
                            command: RaftMetadataCommand::CommitValuePrefix(prefix),
                            ..
                        }) = decode_envelope(entry.data.as_ref())
                        {
                            od7_read_trace::record(
                                "h2_raft_append",
                                None,
                                format_args!(
                                    "{}\t{}\t{}\t{}\t{:02x?}\t{}\t{}",
                                    self.raw_node.raft.id,
                                    prefix.partition.value(),
                                    prefix.epoch.value(),
                                    prefix.version,
                                    prefix.digest,
                                    entry.term,
                                    entry.index,
                                ),
                            );
                            if entry.index > self.raw_node.raft.raft_log.committed {
                                od7_read_trace::exit_at_prefix(
                                    "h2_exit_uncommitted",
                                    prefix,
                                    entry.term,
                                    entry.index,
                                );
                            }
                        }
                    }
                }
            }

            if let Some(hard_state) = ready.hs() {
                store.save_hard_state(hard_state).map_err(to_cache_error)?;
                #[cfg(feature = "test-failpoints")]
                fail::fail_point!("raft_after_save_hard_state_before_send", |_| {
                    Err(CacheError::Backend(
                        "injected crash after raft hard state save before send".to_owned(),
                    ))
                });
            }

            let mut light_ready = self.raw_node.advance(ready);
            self.check_put_authority();
            if let Some(commit) = light_ready.commit_index() {
                store.set_commit(commit).map_err(to_cache_error)?;
            }
            // Materialization follows durable commit. A commit persistence
            // failure must fail loud before externally visible membership is
            // changed; restart recovery then follows the durable boundary.
            self.apply_committed_entries(committed_entries)?;
            self.apply_committed_entries(light_ready.take_committed_entries())?;
            #[cfg(feature = "od7-read-trace")]
            if let Some(stamp) = od7_read_trace::h6::now() {
                od7_read_trace::h6::ready_messages(
                    stamp,
                    "light_ready_message",
                    light_ready.messages(),
                    self.raw_node.raft.term,
                );
            }
            outbound.extend(light_ready.take_messages());
            store
                .mark_applied(self.applied_index)
                .map_err(to_cache_error)?;
            self.raw_node.advance_apply();
            self.check_put_authority();
            for removal in self.removal_commits.drain(..) {
                refer_to_removal(&mut outbound, removal);
            }
        }
        Ok(outbound)
    }

    fn apply_committed_entries(&mut self, entries: Vec<Entry>) -> CacheResult<()> {
        if entries.is_empty() {
            return Ok(());
        }
        self.cached_partition_snapshot = None;
        #[cfg(feature = "od7-read-trace")]
        let batch_first_index = entries[0].index;
        for entry in entries {
            #[cfg(feature = "od7-read-trace")]
            if od7_read_trace::lane_test_active() {
                od7_read_trace::record(
                    "h2_raft_committed",
                    None,
                    format_args!(
                        "{}\t{}\t{}\t{:?}\t{}",
                        self.raw_node.raft.id,
                        entry.term,
                        entry.index,
                        entry.get_entry_type(),
                        entry.data.is_empty(),
                    ),
                );
            }
            self.applied_index = self.applied_index.max(entry.index);
            #[cfg(feature = "od7-read-trace")]
            let observation = od7_epoch_trace::Apply::start(self, &entry);
            if entry.data.is_empty() {
                #[cfg(feature = "od7-read-trace")]
                if let Some(event) = observation {
                    event.finish(self);
                }
                continue;
            }
            match entry.get_entry_type() {
                EntryType::EntryNormal => {
                    let envelope = decode_envelope(entry.data.as_ref())?;
                    if self.applied_command_ids.insert(envelope.command_id.clone()) {
                        let before_put = self.before_put_entry(&envelope.command);
                        #[cfg(feature = "od7-read-trace")]
                        let before_effect = self.before_put_effect(&envelope.command);
                        #[cfg(feature = "od7-read-trace")]
                        let prefix = match &envelope.command {
                            RaftMetadataCommand::CommitValuePrefix(prefix) => Some(*prefix),
                            _ => None,
                        };
                        #[cfg(feature = "od7-read-trace")]
                        let trace = |stage, prefix: hydracache::PartitionValuePrefix| {
                            od7_read_trace::record(
                                stage,
                                None,
                                format_args!(
                                    "{}\t{}\t{}\t{:02x?}\t{}\t{}",
                                    prefix.partition.value(),
                                    prefix.epoch.value(),
                                    prefix.version,
                                    prefix.digest,
                                    entry.term,
                                    entry.index,
                                ),
                            );
                        };
                        #[cfg(feature = "od7-read-trace")]
                        if let Some(prefix) = prefix {
                            trace("h2_commit_entry", prefix);
                            od7_read_trace::exit_at_prefix(
                                "h2_exit_committed",
                                prefix,
                                entry.term,
                                entry.index,
                            );
                        }
                        let membership_changed =
                            materialize_committed_command(&self.cluster, &envelope.command)?;
                        apply_partition_metadata(
                            &self.cluster,
                            &mut self.value_prefixes,
                            &mut self.value_promotions,
                            &mut self.value_repairs,
                            &mut self.primary_rebalance,
                            &envelope.command,
                        );
                        self.observe_put_entry(
                            before_put,
                            &envelope.command,
                            membership_changed,
                            entry.index,
                            #[cfg(feature = "od7-read-trace")]
                            entry.term,
                        );
                        #[cfg(feature = "od7-read-trace")]
                        self.observe_put_effect(
                            before_effect,
                            entry.term,
                            entry.index,
                            batch_first_index,
                        );
                        #[cfg(feature = "od7-read-trace")]
                        if let Some(prefix) = prefix {
                            if self.value_prefixes.get(&prefix.partition) == Some(&prefix) {
                                trace("h2_apply_entry", prefix);
                            }
                        }
                        self.commands.push(envelope);
                        self.applied_index = self.applied_index.max(self.commands.len() as u64);
                    }
                }
                EntryType::EntryConfChange => {
                    let change = ConfChange::decode(entry.data.as_ref()).map_err(|error| {
                        CacheError::Decode(format!("failed to decode raft conf change: {error}"))
                    })?;
                    self.apply_configuration(entry.index, |state| {
                        state.raw_node.apply_conf_change(&change)
                    })?;
                    if change.get_change_type() == ConfChangeType::RemoveNode {
                        self.removal_commits.push(RemovalCommit {
                            peer: change.node_id,
                            term: entry.term,
                            index: entry.index,
                        });
                    }
                }
                EntryType::EntryConfChangeV2 => {
                    let change = ConfChangeV2::decode(entry.data.as_ref()).map_err(|error| {
                        CacheError::Decode(format!("failed to decode raft conf change v2: {error}"))
                    })?;
                    self.apply_configuration(entry.index, |state| {
                        state.raw_node.apply_conf_change(&change)
                    })?;
                }
            }
            #[cfg(feature = "od7-read-trace")]
            if let Some(event) = observation {
                event.finish(self);
            }
        }
        Ok(())
    }

    fn install_metadata_snapshot(&mut self, snapshot: &Snapshot) -> CacheResult<()> {
        self.reset_put_history(
            "metadata_snapshot_installed",
            Some(snapshot.get_metadata().index),
        );
        if snapshot.data.is_empty() {
            return Ok(());
        }
        #[cfg(feature = "test-failpoints")]
        fail::fail_point!("raft_install_snapshot_oom", |_| {
            Err(CacheError::Backend(
                "injected OOM during raft snapshot install".to_owned(),
            ))
        });
        let export = decode_metadata_snapshot_payload(snapshot.data.as_ref())?;
        if export.applied_index != snapshot.get_metadata().index {
            return Err(CacheError::Backend(format!(
                "raft metadata snapshot payload index {} does not match raft snapshot index {}",
                export.applied_index,
                snapshot.get_metadata().index
            )));
        }
        if export.cluster_name != self.cluster.name() {
            return Err(CacheError::Backend(format!(
                "raft metadata snapshot cluster '{}' does not match runtime cluster '{}'",
                export.cluster_name,
                self.cluster.name()
            )));
        }
        let staged = stage_metadata_snapshot(export)?;
        self.publish_staged_metadata_snapshot(staged, true)
    }
}

#[async_trait::async_trait]
impl<S> ClusterControlPlane for RaftMetadataRuntime<S>
where
    S: RaftLogStore,
{
    fn name(&self) -> String {
        self.cluster.name().to_owned()
    }

    fn invalidation_bus(&self) -> Arc<dyn CacheInvalidationBus> {
        self.cluster.invalidation_bus()
    }

    async fn join_member(&self, candidate: ClusterCandidate) -> CacheResult<ClusterMember> {
        let mut candidate = candidate;
        candidate.role = ClusterRole::Member;
        reject_stale_candidate(&self.cluster, &candidate)?;
        let command = RaftMetadataCommand::MemberUpsert {
            node_id: candidate.node_id.clone(),
            generation: candidate.generation,
            epoch: predicted_member_epoch(&self.cluster, &candidate),
        };
        let result = self.commit_command(command_id_for(&command), command)?;
        if result.status == RaftCommandStatus::Duplicate {
            if let Some(member) =
                find_materialized(&self.cluster, &candidate.node_id, ClusterRole::Member)
            {
                return Ok(member);
            }
        }
        self.wait_for_forwarded_apply(&result).await?;
        if let Some(member) =
            find_materialized(&self.cluster, &candidate.node_id, ClusterRole::Member)
        {
            self.persist_metadata()?;
            return Ok(member);
        }
        Err(CacheError::Backend(format!(
            "committed raft metadata command {} did not materialize member {}",
            result.command_id, candidate.node_id
        )))
    }

    async fn join_client(&self, candidate: ClusterCandidate) -> CacheResult<ClusterMember> {
        let mut candidate = candidate;
        candidate.role = ClusterRole::Client;
        reject_stale_candidate(&self.cluster, &candidate)?;
        let command = RaftMetadataCommand::ClientUpsert {
            node_id: candidate.node_id.clone(),
            generation: candidate.generation,
            epoch: self.cluster.epoch(),
        };
        let result = self.commit_command(command_id_for(&command), command)?;
        if result.status == RaftCommandStatus::Duplicate {
            if let Some(member) =
                find_materialized(&self.cluster, &candidate.node_id, ClusterRole::Client)
            {
                return Ok(member);
            }
        }
        self.wait_for_forwarded_apply(&result).await?;
        if let Some(member) =
            find_materialized(&self.cluster, &candidate.node_id, ClusterRole::Client)
        {
            self.persist_metadata()?;
            return Ok(member);
        }
        Err(CacheError::Backend(format!(
            "committed raft metadata command {} did not materialize client {}",
            result.command_id, candidate.node_id
        )))
    }

    async fn validate_generation(
        &self,
        node_id: &ClusterNodeId,
        generation: ClusterGeneration,
    ) -> CacheResult<()> {
        self.cluster.validate_generation(node_id, generation)
    }

    async fn leave(
        &self,
        node_id: &ClusterNodeId,
        generation: ClusterGeneration,
    ) -> CacheResult<Option<ClusterMembershipEvent>> {
        if predicted_leave_epoch(&self.cluster, node_id).is_none() {
            return Ok(None);
        };
        self.cluster.validate_generation(node_id, generation)?;
        let Some((role, epoch)) = predicted_leave_epoch(&self.cluster, node_id) else {
            return Ok(None);
        };
        let command = RaftMetadataCommand::NodeLeft {
            node_id: node_id.clone(),
            role,
            epoch,
        };
        let result = self.commit_command(command_id_for(&command), command)?;
        if result.status == RaftCommandStatus::Duplicate {
            return Ok(None);
        }
        self.wait_for_forwarded_apply(&result).await?;
        if predicted_leave_epoch(&self.cluster, node_id).is_none() {
            self.persist_metadata()?;
            return Ok(Some(ClusterMembershipEvent::NodeLeft {
                node_id: node_id.clone(),
                role,
                epoch,
            }));
        }
        Err(CacheError::Backend(format!(
            "committed raft metadata command {} did not materialize leave for {}",
            result.command_id, node_id
        )))
    }

    fn subscribe_membership(&self) -> ClusterMembershipSubscriber {
        self.cluster.subscribe_membership()
    }

    fn diagnostics_for(
        &self,
        role: ClusterRole,
        node_id: ClusterNodeId,
        generation: ClusterGeneration,
        bootstrap: Vec<String>,
    ) -> ClusterDiagnostics {
        self.cluster
            .diagnostics_for(role, node_id, generation, bootstrap)
    }
}

fn encode_command(command: &RaftMetadataCommand) -> Vec<u8> {
    match command {
        RaftMetadataCommand::MemberUpsert {
            node_id,
            generation,
            epoch,
        } => format!("member|{node_id}|{}|{}", generation.value(), epoch.value()).into_bytes(),
        RaftMetadataCommand::ClientUpsert {
            node_id,
            generation,
            epoch,
        } => format!("client|{node_id}|{}|{}", generation.value(), epoch.value()).into_bytes(),
        RaftMetadataCommand::NodeLeft {
            node_id,
            role,
            epoch,
        } => format!("left|{node_id}|{}|{}", role_to_str(*role), epoch.value()).into_bytes(),
        RaftMetadataCommand::CommitTopology { epoch, members } => format!(
            "topology|{}|{}",
            epoch.value(),
            members
                .iter()
                .map(ClusterNodeId::as_str)
                .collect::<Vec<_>>()
                .join(",")
        )
        .into_bytes(),
        RaftMetadataCommand::CommitValuePrefix(prefix) => format!(
            "w10c-prefix|{}",
            serde_json::to_string(prefix).expect("value prefix serializes")
        )
        .into_bytes(),
        RaftMetadataCommand::PromoteValuePartition(plan) => format!(
            "w10e-promote|{}",
            serde_json::to_string(plan).expect("promotion serializes")
        )
        .into_bytes(),
        RaftMetadataCommand::ReplaceValueReplica(plan) => format!(
            "w10f-repair|{}",
            serde_json::to_string(plan).expect("replica repair serializes")
        )
        .into_bytes(),
        RaftMetadataCommand::PrimaryRebalance(operation) => format!(
            "w10f-primary-wave|{}",
            serde_json::to_string(operation).expect("primary wave serializes")
        )
        .into_bytes(),
    }
}

fn encode_envelope(envelope: &RaftMetadataCommandEnvelope) -> Vec<u8> {
    let command = String::from_utf8(encode_command(&envelope.command))
        .expect("raft metadata command encoding is utf8");
    format!("v1|{}|{command}", envelope.command_id).into_bytes()
}

fn decode_envelope(data: &[u8]) -> CacheResult<RaftMetadataCommandEnvelope> {
    let text = std::str::from_utf8(data)
        .map_err(|error| CacheError::Backend(format!("invalid raft envelope utf8: {error}")))?;
    if let Some(rest) = text.strip_prefix("v1|") {
        let Some((command_id, command_text)) = rest.split_once('|') else {
            return Err(CacheError::Backend(format!(
                "invalid raft metadata envelope: {text}"
            )));
        };
        return Ok(RaftMetadataCommandEnvelope {
            command_id: command_id.to_owned(),
            command: decode_command(command_text.as_bytes())?,
        });
    }
    let command = decode_command(data)?;
    Ok(RaftMetadataCommandEnvelope {
        command_id: command_id_for(&command),
        command,
    })
}

fn decode_command(data: &[u8]) -> CacheResult<RaftMetadataCommand> {
    let text = std::str::from_utf8(data)
        .map_err(|error| CacheError::Backend(format!("invalid raft command utf8: {error}")))?;
    if let Some(plan) = text.strip_prefix("w10e-promote|") {
        return serde_json::from_str(plan)
            .map(RaftMetadataCommand::PromoteValuePartition)
            .map_err(|error| CacheError::Decode(format!("invalid partition promotion: {error}")));
    }
    if let Some(plan) = text.strip_prefix("w10f-repair|") {
        return serde_json::from_str(plan)
            .map(RaftMetadataCommand::ReplaceValueReplica)
            .map_err(|error| CacheError::Decode(format!("invalid replica repair: {error}")));
    }
    if let Some(operation) = text.strip_prefix("w10f-primary-wave|") {
        return serde_json::from_str(operation)
            .map(RaftMetadataCommand::PrimaryRebalance)
            .map_err(|error| CacheError::Decode(format!("invalid primary wave: {error}")));
    }
    let parts = text.split('|').collect::<Vec<_>>();
    match parts.as_slice() {
        ["member", node_id, generation, epoch] => Ok(RaftMetadataCommand::MemberUpsert {
            node_id: ClusterNodeId::from((*node_id).to_owned()),
            generation: ClusterGeneration::new(parse_u64(generation, "generation")?),
            epoch: hydracache::ClusterEpoch::new(parse_u64(epoch, "epoch")?),
        }),
        ["client", node_id, generation, epoch] => Ok(RaftMetadataCommand::ClientUpsert {
            node_id: ClusterNodeId::from((*node_id).to_owned()),
            generation: ClusterGeneration::new(parse_u64(generation, "generation")?),
            epoch: hydracache::ClusterEpoch::new(parse_u64(epoch, "epoch")?),
        }),
        ["left", node_id, role, epoch] => Ok(RaftMetadataCommand::NodeLeft {
            node_id: ClusterNodeId::from((*node_id).to_owned()),
            role: parse_role(role)?,
            epoch: hydracache::ClusterEpoch::new(parse_u64(epoch, "epoch")?),
        }),
        ["topology", epoch, members] => Ok(RaftMetadataCommand::CommitTopology {
            epoch: hydracache::ClusterEpoch::new(parse_u64(epoch, "epoch")?),
            members: members
                .split(',')
                .filter(|member| !member.is_empty())
                .map(|member| ClusterNodeId::from(member.to_owned()))
                .collect(),
        }),
        ["w10c-prefix", prefix] => serde_json::from_str(prefix)
            .map(RaftMetadataCommand::CommitValuePrefix)
            .map_err(|error| CacheError::Decode(format!("invalid value prefix: {error}"))),
        _ => Err(CacheError::Backend(format!(
            "invalid raft metadata command: {text}"
        ))),
    }
}

fn parse_u64(value: &str, label: &str) -> CacheResult<u64> {
    value
        .parse::<u64>()
        .map_err(|error| CacheError::Backend(format!("invalid {label} in raft command: {error}")))
}

fn role_to_str(role: ClusterRole) -> &'static str {
    match role {
        ClusterRole::Local => "local",
        ClusterRole::Client => "client",
        ClusterRole::Member => "member",
    }
}

fn parse_role(value: &str) -> CacheResult<ClusterRole> {
    match value {
        "local" => Ok(ClusterRole::Local),
        "client" => Ok(ClusterRole::Client),
        "member" => Ok(ClusterRole::Member),
        _ => Err(CacheError::Backend(format!(
            "invalid raft metadata role: {value}"
        ))),
    }
}

fn known_leader_id(leader_id: u64) -> Option<u64> {
    if leader_id == 0 {
        None
    } else {
        Some(leader_id)
    }
}

fn report_snapshot_delivery_outcome<S>(
    state: &mut RaftRuntimeState<S>,
    peer_id: u64,
    delivered: bool,
) where
    S: RaftLogStore,
{
    let status = if delivered {
        SnapshotStatus::Finish
    } else {
        SnapshotStatus::Failure
    };
    state.raw_node.report_snapshot(peer_id, status);
    state.check_put_authority();
}

fn to_cache_error(error: impl fmt::Display) -> CacheError {
    CacheError::Backend(format!("raft metadata runtime failed: {error}"))
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;

    use hydracache::{ClusterControlPlane, HydraCache, InMemoryCluster};

    use super::*;

    proptest::proptest! {
        #![proptest_config(proptest::test_runner::Config {
            cases: 64,
            rng_seed: proptest::test_runner::RngSeed::Fixed(0x7502),
            ..proptest::test_runner::Config::default()
        })]

        #[test]
        fn read_index_snapshot_cache_tracks_committed_transitions(
            operations in proptest::collection::vec(0_u8..9, 1..36)
        ) {
            let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
            let mut state = runtime.raft.lock().unwrap();
            for (step, operation) in operations.into_iter().enumerate() {
                let _ = state.cached_partition_snapshot();
                let index = state.applied_index;
                let mut entry = Entry { index, term: state.raw_node.raft.term, ..Entry::default() };
                match operation {
                    0 => {
                        entry.index += 1;
                        state.apply_committed_entries(vec![entry]).unwrap();
                    }
                    1 => {
                        let prefix = hydracache::PartitionValuePrefix {
                            partition: hydracache::PartitionId::new(step as u32),
                            epoch: state.cluster.epoch(),
                            version: 1,
                            previous: [0; 32],
                            digest: [step as u8; 32],
                        };
                        entry.data = encode_envelope(&RaftMetadataCommandEnvelope {
                            command_id: format!("prefix-{step}"),
                            command: RaftMetadataCommand::CommitValuePrefix(prefix),
                        });
                        // Keep the applied index and epoch constant to exercise invalidation.
                        state.apply_committed_entries(vec![entry]).unwrap();
                        proptest::prop_assert_eq!(state.value_prefixes.get(&prefix.partition), Some(&prefix));
                    }
                    2 => {
                        let mut change = ConfChange { node_id: step as u64 + 2, ..ConfChange::default() };
                        change.set_change_type(ConfChangeType::AddLearnerNode);
                        entry.data = change.write_to_bytes().unwrap();
                        entry.set_entry_type(EntryType::EntryConfChange);
                        state.apply_committed_entries(vec![entry]).unwrap();
                    }
                    3 => state.fence_partition_view(),
                    4 => {
                        // Restore an unfenced view in the model. A failed runtime
                        // stays fenced in production until recovery.
                        state.partition_view_fenced = false;
                    }
                    5 => state.raw_node.raft.term += 1,
                    6 => state.raw_node.raft.raft_log.committed += 1,
                    7 => {
                        let export = metadata_export_from_commands("orders", 1, index, Vec::new());
                        let staged = stage_metadata_snapshot(export).unwrap();
                        state.publish_staged_metadata_snapshot(staged, true).unwrap();
                    }
                    _ => {
                        let node_id = ClusterNodeId::new(format!("cache-member-{step}"));
                        entry.data = encode_envelope(&RaftMetadataCommandEnvelope {
                            command_id: format!("member-{step}"),
                            command: RaftMetadataCommand::MemberUpsert {
                                node_id: node_id.clone(),
                                generation: ClusterGeneration::new(1),
                                epoch: ClusterEpoch::new(state.cluster.epoch().value() + 1),
                            },
                        });
                        state.apply_committed_entries(vec![entry]).unwrap();
                        proptest::prop_assert!(state.cluster.members().iter().any(|member| member.node_id == node_id));
                    }
                }

                let fresh = state.partition_snapshot();
                let shared = state.cached_partition_snapshot();
                proptest::prop_assert_eq!(shared.as_deref(), fresh.as_ref());
                if let Some(shared) = shared {
                    let again = state.cached_partition_snapshot().unwrap();
                    proptest::prop_assert!(Arc::ptr_eq(&shared, &again));
                }
            }
        }
    }

    #[test]
    fn removal_commit_only_rewrites_what_raft_already_sends_to_the_removed_peer() {
        let append = |to, index, commit, entries: usize| {
            let mut message = RaftMessage {
                to,
                index,
                commit,
                log_term: 9,
                term: 9,
                entries: vec![Entry::default(); entries],
                ..RaftMessage::default()
            };
            message.set_msg_type(MessageType::MsgAppend);
            message
        };
        let removal = RemovalCommit {
            peer: 2,
            term: 4,
            index: 7,
        };
        let mut none = Vec::new();
        refer_to_removal(&mut none, removal);
        assert!(none.is_empty(), "a message was added");

        let kept = [append(3, 8, 7, 0), append(2, 7, 7, 1), append(2, 8, 6, 0)];
        let mut outbound = kept.to_vec();
        outbound.push(append(2, 8, 7, 1));
        outbound.push(append(2, 9, 7, 0));
        refer_to_removal(&mut outbound, removal);
        assert_eq!(outbound[..3], kept);
        assert_eq!(outbound.len(), 4, "one commit is enough");
        let commit = &outbound[3];
        assert_eq!(
            (commit.index, commit.log_term, commit.commit, commit.term),
            (7, 4, 7, 9)
        );
        assert!(commit.entries.is_empty());
    }

    #[tokio::test]
    async fn read_index_keeps_apply_lock_during_cached_snapshot_action() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        let mut previous = None;
        for _ in 0..2 {
            let (pending, outbound) = runtime.begin_read_index().unwrap();
            assert!(outbound.is_empty());
            let view = pending
                .complete()
                .await
                .unwrap()
                .with_snapshot(|snapshot, index| {
                    assert!(matches!(
                        runtime.raft.try_lock(),
                        Err(std::sync::TryLockError::WouldBlock)
                    ));
                    assert!(snapshot.applied_index >= index.get());
                    snapshot
                })
                .unwrap();
            if let Some(previous) = previous {
                assert!(Arc::ptr_eq(&previous, &view));
            }
            previous = Some(view);
        }
    }

    fn metadata_export_from_commands(
        cluster_name: &str,
        source_raft_node_id: u64,
        applied_index: u64,
        commands: Vec<RaftMetadataCommand>,
    ) -> RaftMetadataRuntimeExport {
        RaftMetadataRuntimeExport {
            cluster_name: cluster_name.to_owned(),
            raft_node_id: source_raft_node_id,
            applied_index,
            commands: commands
                .into_iter()
                .map(|command| RaftMetadataCommandEnvelope {
                    command_id: command_id_for(&command),
                    command,
                })
                .collect(),
        }
    }

    fn protobuf_snapshot_from_export(export: &RaftMetadataRuntimeExport) -> Snapshot {
        let mut snapshot = Snapshot::default();
        snapshot.mut_metadata().index = export.applied_index;
        snapshot.data = encode_metadata_snapshot_payload(export).unwrap();
        snapshot
    }

    #[cfg(feature = "sled-log-store")]
    #[test]
    fn b74_guard_checks_uncommitted_log_and_compacted_metadata() {
        let store = SledRaftLogStore::new_for_tests();
        let voters = raft::eraftpb::ConfState::from((vec![1], Vec::<u64>::new()));
        store.save_conf_state(&voters).unwrap();
        let member = RaftMetadataCommand::MemberUpsert {
            node_id: ClusterNodeId::new("a"),
            epoch: ClusterEpoch::new(1),
            generation: ClusterGeneration::new(1),
        };
        let prefix = RaftMetadataCommand::CommitValuePrefix(hydracache::PartitionValuePrefix {
            partition: hydracache::PartitionId::new(3),
            epoch: ClusterEpoch::new(1),
            version: 1,
            previous: [0; 32],
            digest: [1; 32],
        });
        let export = metadata_export_from_commands("test", 1, 2, vec![member, prefix]);
        let entries: Vec<_> = export
            .commands
            .iter()
            .enumerate()
            .map(|(i, envelope)| Entry {
                index: i as u64 + 1,
                term: 1,
                data: envelope.encode(),
                ..Default::default()
            })
            .collect();
        store.append(&entries[..1]).unwrap();
        assert_eq!(store.b74_incompatible_metadata().unwrap(), None);
        store.append(&entries[1..]).unwrap();
        assert_eq!(store.initial_state().unwrap().hard_state.commit, 0);
        assert_eq!(
            store.b74_incompatible_metadata().unwrap(),
            Some(B74IncompatibleMetadata::Log { index: 2 })
        );
        let mut snapshot = protobuf_snapshot_from_export(&export);
        snapshot.mut_metadata().term = 1;
        snapshot.mut_metadata().set_conf_state(voters);
        store.save_snapshot(&snapshot, 0).unwrap();
        assert_eq!(
            store.b74_incompatible_metadata().unwrap(),
            Some(B74IncompatibleMetadata::Snapshot { index: 2 })
        );
    }

    #[cfg(feature = "sled-log-store")]
    #[test]
    fn b74_guard_refuses_unrecognized_raft_commands() {
        let store = SledRaftLogStore::new_for_tests();
        store
            .save_conf_state(&raft::eraftpb::ConfState::from((
                vec![1],
                Vec::<u64>::new(),
            )))
            .unwrap();
        store
            .append(&[Entry {
                index: 1,
                term: 1,
                data: b"v1|test|future-command|private-payload".to_vec(),
                ..Default::default()
            }])
            .unwrap();
        let error = store.b74_incompatible_metadata().unwrap_err().to_string();
        assert!(error.contains("index 1"));
        assert!(!error.contains("private-payload"));
    }

    #[test]
    fn wire_envelope_identifies_snapshot_without_transport_raft_dependency() {
        let mut snapshot = RaftMessage::default();
        snapshot.set_msg_type(MessageType::MsgSnapshot);
        snapshot.from = 1;
        snapshot.to = 2;
        let snapshot = RaftWireMessage::encode(&snapshot).unwrap();
        assert!(snapshot.is_snapshot().unwrap());

        let mut heartbeat = RaftMessage::default();
        heartbeat.set_msg_type(MessageType::MsgHeartbeat);
        let heartbeat = RaftWireMessage::encode(&heartbeat).unwrap();
        assert!(!heartbeat.is_snapshot().unwrap());

        let malformed = RaftWireMessage {
            from: 1,
            to: 2,
            term: 1,
            payload: vec![0xff],
        };
        assert!(malformed.is_snapshot().is_err());
    }

    #[test]
    fn wire_decode_rejects_empty_proposal_before_runtime_step() {
        let runtime = RaftMetadataRuntime::single_node("empty-wire-proposal", 1).unwrap();
        let before = runtime.snapshot();
        let mut message = RaftMessage {
            from: 1,
            to: 1,
            term: 1,
            ..RaftMessage::default()
        };
        message.set_msg_type(MessageType::MsgPropose);
        let wire = RaftWireMessage::encode(&message).unwrap();

        let error = wire.decode().unwrap_err();
        assert!(error.to_string().contains("at least one entry"));
        assert!(runtime.step(wire).is_err());
        assert_eq!(runtime.snapshot(), before);
    }

    #[test]
    fn wire_decode_preserves_nonempty_proposal() {
        let mut message = RaftMessage {
            from: 1,
            to: 2,
            term: 1,
            entries: vec![Entry {
                data: b"proposal".to_vec(),
                ..Entry::default()
            }],
            ..RaftMessage::default()
        };
        message.set_msg_type(MessageType::MsgPropose);
        let wire = RaftWireMessage::encode(&message).unwrap();

        assert_eq!(wire.decode().unwrap(), message);
    }

    #[test]
    fn wire_decode_rejects_read_index_without_request_context_entry() {
        for message_type in [MessageType::MsgReadIndex, MessageType::MsgReadIndexResp] {
            let mut message = RaftMessage {
                from: 1,
                to: 1,
                term: 1,
                ..RaftMessage::default()
            };
            message.set_msg_type(message_type);
            let wire = RaftWireMessage::encode(&message).unwrap();

            let error = wire.decode().unwrap_err();
            assert!(
                error
                    .to_string()
                    .contains("must carry exactly one request-context entry"),
                "unexpected rejection for {message_type:?}: {error}"
            );
        }
    }

    #[test]
    fn wire_authority_observation_classifies_commit_stream_and_voter_acknowledgements() {
        for (message_type, is_snapshot) in [
            (MessageType::MsgAppend, false),
            (MessageType::MsgHeartbeat, false),
            (MessageType::MsgSnapshot, true),
        ] {
            let mut message = RaftMessage {
                from: 11,
                to: 12,
                term: 7,
                ..RaftMessage::default()
            };
            message.set_msg_type(message_type);
            let observation = RaftWireMessage::encode(&message)
                .unwrap()
                .authority_observation()
                .unwrap()
                .expect("leader commit-stream message should be observable");
            assert_eq!(
                observation,
                RaftAuthorityObservation::LeaderCommit {
                    source_raft_node_id: 11,
                    term: 7,
                    is_snapshot,
                }
            );
        }

        for message_type in [
            MessageType::MsgAppendResponse,
            MessageType::MsgHeartbeatResponse,
        ] {
            let mut message = RaftMessage {
                from: 12,
                to: 11,
                term: 7,
                ..RaftMessage::default()
            };
            message.set_msg_type(message_type);
            assert_eq!(
                RaftWireMessage::encode(&message)
                    .unwrap()
                    .authority_observation()
                    .unwrap(),
                Some(RaftAuthorityObservation::VoterAcknowledgement {
                    source_raft_node_id: 12,
                    term: 7,
                })
            );
        }

        for message_type in [MessageType::MsgRequestVote, MessageType::MsgTimeoutNow] {
            let mut message = RaftMessage::default();
            message.set_msg_type(message_type);
            assert_eq!(
                RaftWireMessage::encode(&message)
                    .unwrap()
                    .authority_observation()
                    .unwrap(),
                None
            );
        }
    }

    #[test]
    fn snapshot_wire_size_includes_the_maximal_routing_header() {
        let snapshot = Snapshot::default();
        let mut message = RaftMessage {
            from: u64::MAX,
            to: u64::MAX,
            term: u64::MAX,
            ..RaftMessage::default()
        };
        message.set_msg_type(MessageType::MsgSnapshot);
        message.set_snapshot(snapshot.clone());
        let expected = u64::try_from(message.write_to_bytes().unwrap().len()).unwrap();

        assert_eq!(encoded_snapshot_wire_bytes(&snapshot).unwrap(), expected);
    }

    #[test]
    fn restore_ignores_normal_entries_past_the_persisted_applied_boundary() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        let snapshot = protobuf_snapshot_from_export(&metadata_export_from_commands(
            "orders",
            1,
            1,
            Vec::new(),
        ));
        let command = RaftMetadataCommand::MemberUpsert {
            node_id: ClusterNodeId::from("unapplied-member"),
            generation: ClusterGeneration::new(1),
            epoch: hydracache::ClusterEpoch::new(1),
        };
        let envelope = RaftMetadataCommandEnvelope {
            command_id: command_id_for(&command),
            command,
        };
        let mut unapplied_entry = Entry {
            index: 2,
            term: 1,
            data: encode_envelope(&envelope),
            ..Entry::default()
        };
        unapplied_entry.set_entry_type(EntryType::EntryNormal);

        runtime
            .restore_committed_state(snapshot, vec![unapplied_entry], 1)
            .unwrap();

        assert!(!runtime.command_applied(&envelope.command_id));
        assert!(runtime.members().is_empty());
        assert_eq!(runtime.snapshot().applied_index, 1);
    }

    #[test]
    fn applied_snapshot_rejects_progress_past_the_commit_index() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        let mut state = runtime.raft.lock().expect("raft metadata state poisoned");
        let commit_index = state.raw_node.raft.hard_state().commit;
        state.applied_index = commit_index + 1;

        let error = state.build_applied_snapshot(1).unwrap_err();

        assert!(
            error.to_string().contains("past committed index"),
            "{error}"
        );
    }

    #[tokio::test]
    async fn partition_view_stays_fenced_after_a_ready_apply_failure() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        assert!(runtime.partition_snapshot().is_some());
        let (pending, outbound) = runtime.begin_read_index().unwrap();
        assert!(outbound.is_empty());
        let proof = tokio::time::timeout(Duration::from_secs(2), pending.complete())
            .await
            .unwrap()
            .unwrap();
        {
            let mut state = runtime.raft.lock().expect("raft metadata state poisoned");
            assert!(state.cached_partition_snapshot().is_some());
            state.raw_node.propose(Vec::new(), vec![0xff]).unwrap();
        }
        let error = runtime.drain_ready().unwrap_err();
        assert!(
            matches!(error, CacheError::Backend(ref detail) if detail.starts_with("invalid raft envelope utf8")),
            "{error}"
        );
        assert!(runtime.partition_snapshot().is_none());
        assert!(runtime.drain_ready().is_ok());
        assert!(runtime.partition_snapshot().is_none());
        assert!(matches!(
            proof.with_snapshot(|_, _| panic!("proof reached lookup after a Ready failure")),
            Err(RaftReadIndexError::Unavailable)
        ));
        assert!(matches!(
            runtime.begin_read_index(),
            Err(RaftReadIndexError::Unavailable)
        ));
    }

    #[tokio::test]
    async fn snapshot_compaction_accepts_a_candidate_exactly_at_the_wire_limit() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        runtime
            .join_member(
                ClusterCandidate::member("wire-boundary-member")
                    .generation(ClusterGeneration::new(1)),
            )
            .await
            .unwrap();
        let mut state = runtime.raft.lock().expect("raft metadata state poisoned");
        let candidate = state.build_applied_snapshot(1).unwrap();
        let encoded_wire_bytes = encoded_snapshot_wire_bytes(&candidate).unwrap();
        state.max_wire_bytes = encoded_wire_bytes;

        let observation = state.snapshot_size_observation(1).unwrap();
        assert_eq!(observation.encoded_wire_bytes, encoded_wire_bytes);
        assert_eq!(observation.max_wire_bytes, encoded_wire_bytes);
        assert!(observation.transportable);
        let applied_index = state.applied_index;
        assert_eq!(
            state.compact_applied_log_to_snapshot(1).unwrap(),
            applied_index
        );
    }

    #[test]
    fn runtime_campaigns_single_node_to_leader() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        let snapshot = runtime.snapshot();

        assert_eq!(snapshot.raft_node_id, 1);
        assert_eq!(snapshot.role, RaftRuntimeRole::Leader);
        assert_eq!(runtime.leader_id(), Some(1));
        assert_eq!(snapshot.commands_committed, 0);

        let non_default_id = RaftMetadataRuntime::single_node("billing", 7).unwrap();
        assert_eq!(non_default_id.leader_id(), Some(7));
    }

    #[test]
    fn leader_id_maps_zero_soft_state_to_none() {
        assert_eq!(known_leader_id(0), None);
        assert_eq!(known_leader_id(7), Some(7));
    }

    #[tokio::test]
    async fn member_and_client_admission_are_committed_through_raft() {
        let runtime = Arc::new(RaftMetadataRuntime::single_node("orders", 1).unwrap());

        let member = HydraCache::member()
            .control_plane(runtime.clone())
            .node_id("member-a")
            .generation(ClusterGeneration::new(1))
            .start()
            .await
            .unwrap();
        let client = HydraCache::client()
            .control_plane(runtime.clone())
            .node_id("client-a")
            .generation(ClusterGeneration::new(1))
            .connect()
            .await
            .unwrap();

        let snapshot = runtime.snapshot();
        assert_eq!(member.cluster_diagnostics().unwrap().member_count, 1);
        assert_eq!(client.cluster_diagnostics().unwrap().client_count, 1);
        assert_eq!(snapshot.role, RaftRuntimeRole::Leader);
        assert_eq!(snapshot.commands_committed, 2);
        assert!(snapshot.commit_index >= 3);
        assert!(matches!(
            &runtime.commands()[0],
            RaftMetadataCommand::MemberUpsert { node_id, .. } if node_id.as_str() == "member-a"
        ));
        assert!(matches!(
            snapshot.last_command,
            Some(RaftMetadataCommand::ClientUpsert { ref node_id, .. })
                if node_id.as_str() == "client-a"
        ));
    }

    #[tokio::test]
    async fn command_idempotency_prevents_duplicate_admission_after_retry() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        let candidate = ClusterCandidate::member("member-a").generation(ClusterGeneration::new(1));

        let first = runtime.join_member(candidate.clone()).await.unwrap();
        let second = runtime.join_member(candidate).await.unwrap();
        let snapshot = runtime.snapshot();

        assert_eq!(first.node_id, second.node_id);
        assert_eq!(snapshot.commands_committed, 1);
        assert_eq!(snapshot.duplicate_commands, 1);
        assert_eq!(
            snapshot.last_result.map(|result| result.status),
            Some(RaftCommandStatus::Duplicate)
        );
        assert_eq!(runtime.command_results().len(), 2);
        assert_eq!(runtime.cluster.members().len(), 1);
    }

    #[tokio::test]
    async fn runtime_recovers_materialized_metadata_from_exported_snapshot() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();

        runtime
            .join_member(ClusterCandidate::member("member-a").generation(ClusterGeneration::new(1)))
            .await
            .unwrap();
        runtime
            .join_client(ClusterCandidate::client("client-a").generation(ClusterGeneration::new(1)))
            .await
            .unwrap();
        runtime
            .leave(&ClusterNodeId::from("member-a"), ClusterGeneration::new(1))
            .await
            .unwrap();

        let exported = runtime.export_snapshot();
        let recovered = RaftMetadataRuntime::from_snapshot(exported).unwrap();

        assert_eq!(recovered.commands(), runtime.commands());
        assert_eq!(recovered.cluster.members().len(), 0);
        assert_eq!(recovered.cluster.clients().len(), 1);
        assert_eq!(
            recovered
                .cluster
                .clients()
                .first()
                .map(|client| client.node_id.as_str().to_owned()),
            Some("client-a".to_owned())
        );
        assert_eq!(
            recovered.snapshot().applied_index,
            runtime.snapshot().applied_index
        );
    }

    #[tokio::test]
    async fn restore_export_rejects_late_error_without_partial_membership_publish() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        runtime
            .join_member(
                ClusterCandidate::member("stable-member").generation(ClusterGeneration::new(1)),
            )
            .await
            .unwrap();
        let export_before = runtime.export_snapshot();
        let members_before = runtime.members();
        let events_before = runtime.cluster.events();
        let results_before = runtime.command_results();
        let snapshot_before = runtime.snapshot();
        let malformed = metadata_export_from_commands(
            "orders",
            2,
            2,
            vec![
                RaftMetadataCommand::MemberUpsert {
                    node_id: ClusterNodeId::from("partial-prefix"),
                    generation: ClusterGeneration::new(1),
                    epoch: ClusterEpoch::new(1),
                },
                RaftMetadataCommand::NodeLeft {
                    node_id: ClusterNodeId::from("missing-member"),
                    role: ClusterRole::Member,
                    epoch: ClusterEpoch::new(2),
                },
            ],
        );

        let error = runtime.restore_export(malformed).unwrap_err();

        assert!(error.to_string().contains("tail_index=2"));
        assert!(error.to_string().contains("missing-member"));
        assert_eq!(runtime.export_snapshot(), export_before);
        assert_eq!(runtime.members(), members_before);
        assert_eq!(runtime.cluster.events(), events_before);
        assert_eq!(runtime.command_results(), results_before);
        assert_eq!(runtime.snapshot(), snapshot_before);
    }

    #[tokio::test]
    async fn raft_snapshot_install_rejects_late_error_without_partial_publish() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        runtime
            .join_member(
                ClusterCandidate::member("stable-member").generation(ClusterGeneration::new(1)),
            )
            .await
            .unwrap();
        let export_before = runtime.export_snapshot();
        let members_before = runtime.members();
        let events_before = runtime.cluster.events();
        let snapshot_before = runtime.snapshot();
        let malformed = metadata_export_from_commands(
            "orders",
            2,
            2,
            vec![
                RaftMetadataCommand::MemberUpsert {
                    node_id: ClusterNodeId::from("partial-prefix"),
                    generation: ClusterGeneration::new(1),
                    epoch: ClusterEpoch::new(1),
                },
                RaftMetadataCommand::NodeLeft {
                    node_id: ClusterNodeId::from("missing-member"),
                    role: ClusterRole::Member,
                    epoch: ClusterEpoch::new(2),
                },
            ],
        );
        let snapshot = protobuf_snapshot_from_export(&malformed);

        let error = runtime
            .raft
            .lock()
            .unwrap()
            .install_metadata_snapshot(&snapshot)
            .unwrap_err();

        assert!(error.to_string().contains("tail_index=2"));
        assert_eq!(runtime.export_snapshot(), export_before);
        assert_eq!(runtime.members(), members_before);
        assert_eq!(runtime.cluster.events(), events_before);
        assert_eq!(runtime.snapshot(), snapshot_before);
    }

    #[tokio::test]
    async fn raft_snapshot_install_replaces_membership_instead_of_layering_it() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        runtime
            .join_member(
                ClusterCandidate::member("stale-local-member")
                    .generation(ClusterGeneration::new(1)),
            )
            .await
            .unwrap();
        let snapshot_before = runtime.snapshot();
        let replacement = metadata_export_from_commands(
            "orders",
            2,
            2,
            vec![
                RaftMetadataCommand::MemberUpsert {
                    node_id: ClusterNodeId::from("authoritative-member"),
                    generation: ClusterGeneration::new(2),
                    epoch: ClusterEpoch::new(1),
                },
                RaftMetadataCommand::ClientUpsert {
                    node_id: ClusterNodeId::from("authoritative-client"),
                    generation: ClusterGeneration::new(3),
                    epoch: ClusterEpoch::new(1),
                },
            ],
        );
        let snapshot = protobuf_snapshot_from_export(&replacement);

        runtime
            .raft
            .lock()
            .unwrap()
            .install_metadata_snapshot(&snapshot)
            .unwrap();

        assert_eq!(
            runtime
                .members()
                .into_iter()
                .map(|member| member.node_id.as_str().to_owned())
                .collect::<Vec<_>>(),
            vec!["authoritative-member".to_owned()]
        );
        assert_eq!(
            runtime
                .clients()
                .into_iter()
                .map(|client| client.node_id.as_str().to_owned())
                .collect::<Vec<_>>(),
            vec!["authoritative-client".to_owned()]
        );
        let installed = runtime.export_snapshot();
        assert_eq!(installed.applied_index, replacement.applied_index);
        assert_eq!(installed.commands, replacement.commands);
        assert!(runtime.command_results().is_empty());
        assert_eq!(
            runtime.snapshot().snapshot_installs,
            snapshot_before.snapshot_installs + 1
        );
    }

    #[tokio::test]
    async fn metadata_store_saves_committed_membership_and_recovers_runtime() {
        let store = Arc::new(InMemoryRaftMetadataStore::new());
        let runtime = RaftMetadataRuntime::with_config_and_metadata_store(
            RaftMetadataRuntimeConfig::single_node("orders", 1),
            store.clone(),
        )
        .unwrap();

        runtime
            .join_member(ClusterCandidate::member("member-a").generation(ClusterGeneration::new(1)))
            .await
            .unwrap();
        runtime
            .join_client(ClusterCandidate::client("client-a").generation(ClusterGeneration::new(1)))
            .await
            .unwrap();

        let stored = store.snapshot().expect("snapshot saved");
        assert_eq!(stored.cluster_name, "orders");
        assert_eq!(stored.raft_node_id, 1);
        assert_eq!(stored.commands.len(), 2);

        let recovered = RaftMetadataRuntime::with_config_and_metadata_store(
            RaftMetadataRuntimeConfig::single_node("orders", 1),
            store,
        )
        .unwrap();

        assert_eq!(recovered.snapshot().commands_committed, 2);
        assert_eq!(recovered.cluster.members().len(), 1);
        assert_eq!(recovered.cluster.clients().len(), 1);
    }

    #[test]
    fn metadata_store_rejects_snapshot_for_another_cluster_or_node() {
        let snapshot = RaftMetadataRuntimeExport {
            cluster_name: "orders".to_owned(),
            raft_node_id: 1,
            applied_index: 0,
            commands: Vec::new(),
        };
        let wrong_cluster = Arc::new(InMemoryRaftMetadataStore::with_snapshot(snapshot.clone()));
        let error = RaftMetadataRuntime::with_config_and_metadata_store(
            RaftMetadataRuntimeConfig::single_node("billing", 1),
            wrong_cluster,
        )
        .unwrap_err();
        assert!(error.to_string().contains("snapshot cluster"));

        let wrong_node = Arc::new(InMemoryRaftMetadataStore::with_snapshot(snapshot));
        let error = RaftMetadataRuntime::with_config_and_metadata_store(
            RaftMetadataRuntimeConfig::single_node("orders", 2),
            wrong_node,
        )
        .unwrap_err();
        assert!(error.to_string().contains("snapshot node"));
    }

    #[tokio::test]
    async fn metadata_store_does_not_save_failed_proposals() {
        let store = Arc::new(InMemoryRaftMetadataStore::new());
        let runtime = RaftMetadataRuntime::with_config_and_metadata_store(
            RaftMetadataRuntimeConfig::single_node("orders", 1),
            store.clone(),
        )
        .unwrap();
        runtime.fail_next_proposal_for_test();

        let result = runtime
            .join_member(ClusterCandidate::member("member-a").generation(ClusterGeneration::new(1)))
            .await;

        assert!(result.is_err());
        assert!(store.snapshot().is_none());
        assert_eq!(runtime.snapshot().commands_committed, 0);
    }

    #[tokio::test]
    async fn failed_proposal_does_not_mutate_materialized_metadata() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        runtime.fail_next_proposal_for_test();

        let error = runtime
            .join_member(ClusterCandidate::member("member-a").generation(ClusterGeneration::new(1)))
            .await
            .unwrap_err();

        assert!(error.to_string().contains("forced raft proposal failure"));
        assert_eq!(runtime.snapshot().commands_committed, 0);
        assert!(runtime.cluster.members().is_empty());
    }

    #[tokio::test]
    async fn stale_generation_rejection_does_not_commit_raft_command() {
        let runtime = Arc::new(RaftMetadataRuntime::single_node("orders", 1).unwrap());

        HydraCache::member()
            .control_plane(runtime.clone())
            .node_id("member-a")
            .generation(ClusterGeneration::new(2))
            .start()
            .await
            .unwrap();

        let error = HydraCache::member()
            .control_plane(runtime.clone())
            .node_id("member-a")
            .generation(ClusterGeneration::new(1))
            .start()
            .await
            .unwrap_err();

        assert!(error.to_string().contains("stale cluster generation"));
        assert_eq!(runtime.snapshot().commands_committed, 1);
    }

    #[tokio::test]
    async fn leave_is_generation_safe_and_committed_through_raft() {
        let runtime = Arc::new(RaftMetadataRuntime::single_node("orders", 1).unwrap());
        let stale = HydraCache::member()
            .control_plane(runtime.clone())
            .node_id("member-a")
            .generation(ClusterGeneration::new(1))
            .start()
            .await
            .unwrap();
        let current = HydraCache::member()
            .control_plane(runtime.clone())
            .node_id("member-a")
            .generation(ClusterGeneration::new(2))
            .start()
            .await
            .unwrap();

        let error = stale.leave_cluster().await.unwrap_err();
        assert!(error.to_string().contains("stale cluster generation"));
        assert_eq!(runtime.snapshot().commands_committed, 2);

        let left = current.leave_cluster().await.unwrap();
        assert!(left.is_some());
        assert_eq!(runtime.snapshot().commands_committed, 3);
        assert!(matches!(
            runtime.snapshot().last_command,
            Some(RaftMetadataCommand::NodeLeft { .. })
        ));
    }

    #[test]
    fn command_encoding_round_trips_without_json_dependency() {
        let commands = [
            RaftMetadataCommand::MemberUpsert {
                node_id: ClusterNodeId::from("member-a"),
                generation: ClusterGeneration::new(1),
                epoch: hydracache::ClusterEpoch::new(2),
            },
            RaftMetadataCommand::ClientUpsert {
                node_id: ClusterNodeId::from("client-a"),
                generation: ClusterGeneration::new(3),
                epoch: hydracache::ClusterEpoch::new(4),
            },
            RaftMetadataCommand::NodeLeft {
                node_id: ClusterNodeId::from("member-a"),
                role: ClusterRole::Member,
                epoch: hydracache::ClusterEpoch::new(5),
            },
        ];

        for command in commands {
            assert_eq!(decode_command(&encode_command(&command)).unwrap(), command);
            let envelope = RaftMetadataCommandEnvelope {
                command_id: command_id_for(&command),
                command: command.clone(),
            };
            assert_eq!(
                decode_envelope(&encode_envelope(&envelope)).unwrap(),
                envelope
            );
        }
    }

    #[test]
    fn command_decoding_reports_malformed_metadata() {
        assert!(decode_command(b"not|a|command")
            .unwrap_err()
            .to_string()
            .contains("invalid raft metadata command"));
        assert!(decode_command(b"member|member-a|nan|1")
            .unwrap_err()
            .to_string()
            .contains("invalid generation"));
        assert!(decode_command(b"left|member-a|unknown|1")
            .unwrap_err()
            .to_string()
            .contains("invalid raft metadata role"));
        assert!(decode_command(&[0xff])
            .unwrap_err()
            .to_string()
            .contains("invalid raft command utf8"));
        assert!(decode_envelope(b"v1|missing-command")
            .unwrap_err()
            .to_string()
            .contains("invalid raft metadata envelope"));

        let legacy = decode_envelope(b"client|client-a|1|2").unwrap();
        assert!(matches!(
            legacy.command,
            RaftMetadataCommand::ClientUpsert { ref node_id, .. }
                if node_id.as_str() == "client-a"
        ));
        assert_eq!(parse_role("local").unwrap(), ClusterRole::Local);
        assert_eq!(parse_role("client").unwrap(), ClusterRole::Client);
    }

    #[test]
    fn runtime_keeps_invalidation_bus_from_inner_cluster() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        let _subscriber = runtime.invalidation_bus().subscribe();

        let diagnostics = runtime.diagnostics_for(
            ClusterRole::Member,
            ClusterNodeId::from("member-a"),
            ClusterGeneration::new(1),
            Vec::new(),
        );

        assert_eq!(diagnostics.invalidation_subscribers, 1);
    }

    #[tokio::test]
    async fn runtime_accessors_and_unknown_leave_are_observable() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        assert_eq!(runtime.name(), "orders");
        assert!(format!("{:?}", runtime.snapshot()).contains("RaftMetadataRuntimeSnapshot"));

        let left = runtime
            .leave(&ClusterNodeId::from("missing"), ClusterGeneration::new(1))
            .await
            .unwrap();
        assert!(left.is_none());
        assert_eq!(runtime.snapshot().commands_committed, 0);

        runtime
            .join_member(ClusterCandidate::member("member-a").generation(ClusterGeneration::new(1)))
            .await
            .unwrap();
        assert_eq!(runtime.command_envelopes().len(), 1);
        assert_eq!(runtime.command_results().len(), 1);
        assert!(format!("{runtime:?}").contains("RaftMetadataRuntime"));
    }

    #[test]
    fn config_clamps_small_values() {
        let config = RaftMetadataRuntimeConfig::single_node("orders", 0)
            .ticks(0, 0)
            .max_size_per_msg(0)
            .max_inflight_msgs(0);

        assert_eq!(config.raft_node_id, 1);
        assert_eq!(config.election_tick, 2);
        assert_eq!(config.heartbeat_tick, 1);
        assert_eq!(config.max_size_per_msg, 1);
        assert_eq!(config.max_inflight_msgs, 1);
    }

    #[test]
    fn runtime_config_constructors_keep_reviewed_transport_defaults() {
        let configs = [
            RaftMetadataRuntimeConfig::single_node("single", 1),
            RaftMetadataRuntimeConfig::multi_voter("multi", 1, [1, 2, 3]),
            RaftMetadataRuntimeConfig::try_joining("joining", 4, [1, 2, 3]).unwrap(),
        ];

        for config in configs {
            assert_eq!(config.max_size_per_msg, 1_048_576);
            assert_eq!(config.max_inflight_msgs, 256);
        }
    }

    #[test]
    fn raft_config_preserves_runtime_limits_and_fresh_applied_index() {
        let config = RaftMetadataRuntimeConfig::single_node("orders", 7)
            .ticks(17, 5)
            .max_size_per_msg(8_192)
            .max_inflight_msgs(19)
            .pre_vote(false)
            .raft_config();

        assert_eq!(config.id, 7);
        assert_eq!(config.election_tick, 17);
        assert_eq!(config.heartbeat_tick, 5);
        assert_eq!(config.max_size_per_msg, 8_192);
        assert_eq!(config.max_inflight_msgs, 19);
        assert!(!config.pre_vote);
        assert_eq!(config.applied, 0);
    }

    #[test]
    fn raft_runtime_state_debug_keeps_progress_context() {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        let state = runtime.raft.lock().unwrap();
        let debug = format!("{state:?}");

        assert!(debug.contains("RaftRuntimeState"));
        assert!(debug.contains("commands"));
        assert!(debug.contains("applied_index"));
    }

    #[test]
    fn predicted_member_epoch_advances_only_for_newer_membership() {
        let cluster = InMemoryCluster::new("orders");
        let first = ClusterCandidate::member("member-a").generation(ClusterGeneration::new(3));
        assert_eq!(predicted_member_epoch(&cluster, &first).value(), 1);
        cluster.join_member(first).unwrap();
        let current_epoch = cluster.epoch();

        for generation in [2, 3] {
            let candidate =
                ClusterCandidate::member("member-a").generation(ClusterGeneration::new(generation));
            assert_eq!(predicted_member_epoch(&cluster, &candidate), current_epoch);
        }
        let newer = ClusterCandidate::member("member-a").generation(ClusterGeneration::new(4));
        assert_eq!(
            predicted_member_epoch(&cluster, &newer).value(),
            current_epoch.value() + 1
        );
        let different = ClusterCandidate::member("member-b").generation(ClusterGeneration::new(1));
        assert_eq!(
            predicted_member_epoch(&cluster, &different).value(),
            current_epoch.value() + 1
        );
    }

    #[test]
    fn committed_replay_accepts_an_already_newer_materialized_member() {
        let cluster = InMemoryCluster::new("orders");
        cluster
            .join_member(ClusterCandidate::member("member-a").generation(ClusterGeneration::new(5)))
            .unwrap();
        let replay = RaftMetadataCommand::MemberUpsert {
            node_id: ClusterNodeId::from("member-a"),
            generation: ClusterGeneration::new(3),
            epoch: cluster.epoch(),
        };

        materialize_committed_command(&cluster, &replay).unwrap();
        assert_eq!(cluster.members()[0].generation, ClusterGeneration::new(5));
    }

    #[test]
    fn committed_replay_accepts_an_already_newer_materialized_client() {
        let cluster = InMemoryCluster::new("orders");
        cluster
            .join_client(ClusterCandidate::client("client-a").generation(ClusterGeneration::new(5)))
            .unwrap();
        let replay = RaftMetadataCommand::ClientUpsert {
            node_id: ClusterNodeId::from("client-a"),
            generation: ClusterGeneration::new(3),
            epoch: cluster.epoch(),
        };

        materialize_committed_command(&cluster, &replay).unwrap();
        assert_eq!(cluster.clients()[0].generation, ClusterGeneration::new(5));
    }

    #[test]
    fn voter_change_without_a_known_leader_fails_loud() {
        let config = RaftMetadataRuntimeConfig::multi_voter("orders", 2, [1, 2, 3]);
        let runtime = RaftMetadataRuntime::with_config(config).unwrap();

        let error = runtime.request_remove_voter(2).unwrap_err();
        assert!(error.to_string().contains("require a known leader"));
    }

    fn three_voter_runtime_with_leader(local_node_id: u64, leader_id: u64) -> RaftMetadataRuntime {
        let config =
            RaftMetadataRuntimeConfig::multi_voter("leadership-transfer", local_node_id, [1, 2, 3]);
        let runtime = RaftMetadataRuntime::with_config(config).unwrap();
        runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned")
            .raw_node
            .raft
            .leader_id = leader_id;
        runtime
    }

    #[test]
    fn leadership_transfer_rejects_the_local_voter() {
        let runtime = three_voter_runtime_with_leader(1, 1);

        let error = runtime.transfer_leadership(1).unwrap_err();

        assert!(error
            .to_string()
            .contains("must be a configured remote voter"));
    }

    #[test]
    fn leadership_transfer_rejects_an_unconfigured_remote_node() {
        let runtime = three_voter_runtime_with_leader(1, 1);

        let error = runtime.transfer_leadership(4).unwrap_err();

        assert!(error
            .to_string()
            .contains("must be a configured remote voter"));
    }

    #[test]
    fn leadership_transfer_accepts_a_configured_remote_voter_on_the_leader() {
        let runtime = three_voter_runtime_with_leader(1, 1);

        runtime.transfer_leadership(2).unwrap();
    }

    #[test]
    fn leadership_transfer_rejects_a_configured_voter_on_a_follower() {
        let runtime = three_voter_runtime_with_leader(1, 2);

        let error = runtime.transfer_leadership(2).unwrap_err();

        assert!(error
            .to_string()
            .contains("only the current raft leader can transfer leadership"));
    }

    #[test]
    fn joining_config_requires_remote_voters_without_self() {
        let config = RaftMetadataRuntimeConfig::try_joining("orders", 4, [3, 1, 1, 2])
            .unwrap()
            .ticks(0, 0);

        assert_eq!(config.raft_node_id, 4);
        assert_eq!(config.voter_ids(), &[1, 2, 3]);
        assert_eq!(config.election_tick, 2);
        assert_eq!(config.heartbeat_tick, 1);

        let empty = RaftMetadataRuntimeConfig::try_joining("orders", 4, []).unwrap_err();
        assert!(empty.to_string().contains("at least one remote voter"));

        let includes_self =
            RaftMetadataRuntimeConfig::try_joining("orders", 4, [1, 2, 4]).unwrap_err();
        assert!(includes_self
            .to_string()
            .contains("must not include local node 4"));
    }

    #[test]
    fn can_still_use_in_memory_cluster_for_comparison() {
        let cluster = InMemoryCluster::new("orders");
        assert_eq!(cluster.name(), "orders");
    }
}
