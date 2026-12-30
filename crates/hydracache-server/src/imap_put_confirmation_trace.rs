//! Diagnostic records shared with the clean M3 validator. These are not wire types.

use serde::{Deserialize, Serialize};

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ConfirmationAttempt {
    pub(crate) attempt: u64,
    pub(crate) partition: u32,
    pub(crate) route_epoch: u64,
    pub(crate) install_epoch: u64,
    pub(crate) epoch: u64,
    pub(crate) prefix: Prefix,
    #[serde(deserialize_with = "nullable")]
    pub(crate) prior: Option<Prefix>,
    pub(crate) effect_index: u64,
    pub(crate) candidate_index: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) configuration_index: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) authority: Option<ConfirmationAuthority>,
    pub(crate) transitions: u64,
    pub(crate) last_transition_index: u64,
    pub(crate) original_roles: Roles,
    pub(crate) acks: Vec<Ack>,
    pub(crate) probes: Vec<ProbeSlot>,
    pub(crate) read_index_entered: bool,
    #[serde(deserialize_with = "nullable")]
    pub(crate) context: Option<String>,
    #[serde(deserialize_with = "nullable")]
    pub(crate) proof_index: Option<u64>,
    #[serde(deserialize_with = "nullable")]
    pub(crate) local_image: Option<LocalImage>,
    #[serde(deserialize_with = "nullable")]
    pub(crate) decision: Option<Decision>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) retry_reason: Option<RetryReason>,
    pub(crate) outcome: Outcome,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
#[serde(tag = "reason", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum RetryReason {
    LeaderTransfer,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct CertificateCut {
    pub(crate) term: u64,
    pub(crate) leader: u64,
    pub(crate) epoch: u64,
    pub(crate) configuration_index: u64,
    pub(crate) applied: u64,
    pub(crate) commit: u64,
    pub(crate) generation: Option<u64>,
    pub(crate) prefix: Prefix,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ConfirmationAuthority {
    pub(crate) watch: u64,
    pub(crate) generation: u64,
    pub(crate) term: u64,
    pub(crate) leader: u64,
    pub(crate) commit_term: Option<u64>,
    pub(crate) authority_polls: u64,
    pub(crate) authority_wait_ns: u64,
    pub(crate) started_remaining_ns: u64,
    pub(crate) read_remaining_ns: Option<u64>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct PredecessorRead {
    pub(crate) prefix: Prefix,
    pub(crate) context: Option<String>,
    pub(crate) proof_index: Option<u64>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub(crate) deadline_expired: bool,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ContinuationAttempt {
    pub(crate) attempt: u64,
    pub(crate) image: u64,
    pub(crate) installed: Prefix,
    pub(crate) prior: Option<Prefix>,
    pub(crate) configuration_before: u64,
    pub(crate) epoch: u64,
    pub(crate) configuration_index: u64,
    pub(crate) candidate_index: u64,
    pub(crate) invalidated: Option<(u64, u64)>,
    pub(crate) last_transition_index: u64,
    pub(crate) roles: Roles,
    pub(crate) previous_acks: Vec<Ack>,
    pub(crate) probes: Vec<ProbeSlot>,
    pub(crate) context: Option<String>,
    pub(crate) proof_index: Option<u64>,
    pub(crate) local_image_exact: bool,
    pub(crate) prepared: Option<Decision>,
    pub(crate) durable: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) authority: Option<InstalledAuthority>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct InstalledAuthority {
    pub(crate) watch: u64,
    pub(crate) generation: u64,
    pub(crate) term: u64,
    pub(crate) leader: u64,
    pub(crate) commit_term: u64,
    pub(crate) previous_context: String,
    pub(crate) polls: u64,
    pub(crate) waited_ns: u64,
    pub(crate) remaining_ns: u64,
}

/// The owner's pending image after the fresh proof. A failed read proves nothing
/// about the image, so it is not recorded as an absent one.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum LocalImage {
    Exact,
    Absent,
    Unreadable,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Decision {
    pub(crate) term: u64,
    pub(crate) epoch: u64,
    pub(crate) leader: u64,
    pub(crate) configuration_index: u64,
    pub(crate) applied: u64,
    pub(crate) commit: u64,
    pub(crate) continuous: bool,
    pub(crate) no_own_task: bool,
    pub(crate) admitted: bool,
    pub(crate) scope_matches: bool,
    pub(crate) roles: Roles,
    pub(crate) prefix: Prefix,
    pub(crate) remaining_ns: u64,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Outcome {
    Retry,
    Rejected,
    Expired,
    Cancelled,
    Confirmed,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Roles {
    pub(crate) owner: Role,
    pub(crate) backups: Vec<Role>,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Role {
    pub(crate) node: u64,
    pub(crate) generation: u64,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Prefix {
    pub(crate) partition: u32,
    pub(crate) epoch: u64,
    pub(crate) version: u64,
    pub(crate) previous: [u8; 32],
    pub(crate) digest: [u8; 32],
}

impl From<hydracache::PartitionValuePrefix> for Prefix {
    fn from(prefix: hydracache::PartitionValuePrefix) -> Self {
        Self {
            partition: prefix.partition.value(),
            epoch: prefix.epoch.value(),
            version: prefix.version,
            previous: prefix.previous,
            digest: prefix.digest,
        }
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Ack {
    pub(crate) version: u16,
    pub(crate) replica: Role,
    pub(crate) prefix: Prefix,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ReplicaApplyAttempt {
    pub(crate) attempt: u64,
    pub(crate) slot: usize,
    pub(crate) expected: Ack,
    pub(crate) response: Option<Ack>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) error: Option<ApplyError>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) recovery: Option<ApplyRecovery>,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ApplyError {
    Call,
    Decode,
    Mismatch,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum WaitBasis {
    ObservedEpoch,
    PreviousPrefix,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ApplyRecovery {
    pub(crate) configuration_index: u64,
    pub(crate) context: String,
    // Archive only. An explicit null still uses the archived validation rules.
    #[serde(
        default,
        deserialize_with = "present_basis",
        skip_serializing_if = "Option::is_none"
    )]
    pub(crate) basis: Option<Option<WaitBasis>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) basis_remaining_ns: Option<u64>,
    pub(crate) probes: Vec<ProbeSlot>,
    #[serde(deserialize_with = "nullable")]
    pub(crate) image_checked_remaining_ns: Option<u64>,
}

fn present_basis<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<Option<WaitBasis>>, D::Error> {
    nullable(deserializer).map(Some)
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ReplicationCut {
    pub(crate) prefix: Prefix,
    #[serde(deserialize_with = "nullable")]
    pub(crate) prior: Option<Prefix>,
    pub(crate) roles: Roles,
    pub(crate) configuration_index: u64,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ProbeSlot {
    pub(crate) slot: usize,
    #[serde(deserialize_with = "nullable")]
    pub(crate) response: Option<ProbeResponse>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) request: Option<ProbeRequest>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ProbeRequest {
    pub(crate) target: Role,
    pub(crate) epoch: u64,
    pub(crate) partition: u32,
    #[serde(deserialize_with = "nullable")]
    pub(crate) required: Option<Prefix>,
    #[serde(deserialize_with = "nullable")]
    pub(crate) wave: Option<u64>,
    pub(crate) started_remaining_ns: u64,
    #[serde(deserialize_with = "nullable")]
    pub(crate) finished_remaining_ns: Option<u64>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum ProbeResponse {
    Error,
    Call,
    Decode,
    Mismatch {
        target: Role,
        epoch: u64,
        partition: u32,
        #[serde(deserialize_with = "nullable")]
        required: Option<Prefix>,
        #[serde(deserialize_with = "nullable")]
        wave: Option<u64>,
    },
    Echo {
        target: Role,
        epoch: u64,
        partition: u32,
        #[serde(deserialize_with = "nullable")]
        required: Option<Prefix>,
        #[serde(deserialize_with = "nullable")]
        wave: Option<u64>,
    },
}

fn nullable<'de, D, T>(deserializer: D) -> Result<Option<T>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de>,
{
    Option::deserialize(deserializer)
}
