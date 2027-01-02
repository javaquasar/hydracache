//! Durable apply and visibility for the W10c partition owner and its replicas.

use std::collections::BTreeMap;
use std::ops::Bound;
use std::path::Path;

use hydracache::{
    CacheError, CacheResult, ChecksummedReplicatedValueRecord, ClusterEpoch, PartitionId,
    PartitionValuePrefix, ReplicatedSlot, ReplicatedValueRecord,
};
use hydracache_client_protocol::ClientResponse;
#[cfg(feature = "od7-read-trace")]
use hydracache_cluster_raft::od7_raft_timing::ValueStoreTimer;
use serde::ser::SerializeMap;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::imap_topology::PartitionMember;

#[path = "imap_value_delta.rs"]
mod delta;
#[cfg(test)]
#[path = "imap_journal_cost_tests.rs"]
mod journal_cost_tests;
#[path = "imap_value_snapshot.rs"]
mod snapshot;
#[path = "imap_value_view.rs"]
mod view;
pub(crate) use delta::CapturedTransfer;
#[cfg(test)]
pub(crate) use delta::INSTALL_PRE_CAPTURE_IMAGE;
pub(crate) use view::JournalView;

const RETAINED_IDENTITIES: usize = 128;
const MAX_RECORDED_IDENTITIES: usize = 4096;
// Keep the exact key in the legacy map shape. A reader that predates
// retirement still sees a conflicting identity and cannot apply it again.
const RETIRED_DECISION: [u8; 32] = [0; 32];
pub(crate) const RETAINED_EVENT_VERSIONS: u64 = 16;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct JournalEvent {
    pub version: u64,
    pub key: String,
    pub removed: bool,
    pub value: Option<Vec<u8>>,
}

#[derive(Serialize, Deserialize)]
struct ArchivedEvent {
    event: Option<ArchivedMutation>,
    digest: [u8; 32],
}

#[derive(Serialize, Deserialize)]
struct ArchivedMutation {
    key: String,
    value_digest: Option<[u8; 32]>,
}

impl JournalEvent {
    fn from_mutation(mutation: &Mutation, include_value: bool) -> Option<Self> {
        if mutation.outcome_only {
            return None;
        }
        let value = mutation.value();
        Some(Self {
            version: mutation.record.version,
            key: mutation.key.clone(),
            removed: value.is_none(),
            value: if include_value {
                value.map(<[u8]>::to_vec)
            } else {
                None
            },
        })
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub(crate) struct Mutation {
    pub owner: PartitionMember,
    pub backups: Vec<PartitionMember>,
    pub previous: [u8; 32],
    pub key: String,
    pub identity: Option<String>,
    pub record: ReplicatedValueRecord,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expires_not_before_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub decision: Option<CachedDecision>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub outcome_only: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub(crate) struct CachedDecision {
    pub request: [u8; 32],
    pub response: ClientResponse,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(untagged)]
enum StoredDecision {
    Certified {
        #[serde(flatten)]
        decision: CachedDecision,
        prefix: PartitionValuePrefix,
    },
    Current(CachedDecision),
    Legacy([u8; 32]),
}

impl StoredDecision {
    fn is_retired(&self) -> bool {
        matches!(self, Self::Legacy(digest) if *digest == RETIRED_DECISION)
    }

    fn certified_version(&self) -> Option<u64> {
        match self {
            Self::Certified { prefix, .. } => Some(prefix.version),
            _ => None,
        }
    }
}

pub(super) fn issued_identity_epoch(identity: &str) -> Option<u64> {
    let (issued, nonce) = identity.strip_prefix("w10e:")?.split_once(':')?;
    if nonce.is_empty() {
        return None;
    }
    issued.parse().ok()
}

#[derive(Debug)]
pub(crate) struct StoredEntry {
    pub record: ReplicatedValueRecord,
    pub expires_not_before_ms: Option<u64>,
}

impl StoredEntry {
    pub fn value(&self) -> Option<&[u8]> {
        match &self.record.state {
            ReplicatedSlot::Value { value, .. } => Some(value),
            ReplicatedSlot::Tombstone { .. } => None,
        }
    }
}

#[derive(Serialize, Deserialize)]
struct JournalRecordV2 {
    format: u16,
    sealed: ChecksummedReplicatedValueRecord,
    expires_not_before_ms: Option<u64>,
    digest: [u8; 32],
}

impl JournalRecordV2 {
    fn from_mutation(mutation: &Mutation) -> Self {
        let sealed = ChecksummedReplicatedValueRecord::seal(mutation.record.clone());
        let expires_not_before_ms = mutation.expires_not_before_ms;
        Self {
            format: 2,
            digest: hash((2u16, &sealed, expires_not_before_ms)),
            sealed,
            expires_not_before_ms,
        }
    }
}

#[derive(Serialize, Deserialize)]
#[serde(untagged)]
enum JournalRecord {
    V2(JournalRecordV2),
    Legacy(ChecksummedReplicatedValueRecord),
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub(crate) struct ExpiryCandidate {
    pub partition: PartitionId,
    pub key: String,
    pub version: u64,
    pub deadline: u64,
}

impl Mutation {
    pub fn wire_version(&self) -> u16 {
        if self.expires_not_before_ms.is_some() || self.decision.is_some() || self.outcome_only {
            2
        } else {
            1
        }
    }

    fn expiry(&self) -> Option<ExpiryCandidate> {
        Some(ExpiryCandidate {
            partition: self.record.partition,
            key: self.key.clone(),
            version: self.record.version,
            deadline: self.expires_not_before_ms?,
        })
    }

    pub fn certificate(&self) -> PartitionValuePrefix {
        #[cfg(test)]
        tests::CERTIFICATE_CALLS.set(tests::CERTIFICATE_CALLS.get() + 1);
        PartitionValuePrefix {
            partition: self.record.partition,
            version: self.record.version,
            epoch: self.record.epoch,
            previous: self.previous,
            digest: hash(self),
        }
    }

    fn outcome_digest(&self) -> [u8; 32] {
        hash((&self.key, &self.identity, self.value()))
    }

    fn matches_legacy_outcome(&self, digest: [u8; 32]) -> bool {
        // The legacy digest describes the resulting slot only. It can match a
        // plain PUT or delete, but carries no proof of a predicate or TTL.
        !self.outcome_only
            && self.expires_not_before_ms.is_none()
            && self.decision.as_ref().is_none_or(|decision| {
                matches!(
                    decision.response,
                    ClientResponse::Stored | ClientResponse::Invalidated
                )
            })
            && self.outcome_digest() == digest
    }

    fn value(&self) -> Option<&[u8]> {
        match &self.record.state {
            ReplicatedSlot::Value { value, .. } => Some(value),
            ReplicatedSlot::Tombstone { .. } => None,
        }
    }
}

pub(crate) fn hash(input: impl Serialize) -> [u8; 32] {
    Sha256::digest(serde_json::to_vec(&input).expect("bounded value mutation serializes")).into()
}

#[derive(Debug, Default, Serialize, Deserialize)]
pub(crate) struct PartitionJournal {
    visible: Option<PartitionValuePrefix>,
    pending: Option<Mutation>,
    outcomes: BTreeMap<String, StoredDecision>,
}

impl PartitionJournal {
    fn reclaimable(identity: &str, outcome: &StoredDecision, epoch: ClusterEpoch) -> bool {
        outcome.is_retired()
            && issued_identity_epoch(identity).is_some_and(|issued| issued < epoch.value())
    }

    fn can_record_identity(&self, epoch: ClusterEpoch) -> bool {
        self.outcomes.len() < MAX_RECORDED_IDENTITIES
            || self
                .outcomes
                .iter()
                .any(|(id, outcome)| Self::reclaimable(id, outcome, epoch))
    }

    pub fn retained_decision_count(&self) -> usize {
        self.outcomes
            .values()
            .filter(|outcome| !outcome.is_retired())
            .count()
    }

    pub fn decision_bounds_hold(&self) -> bool {
        self.outcomes.len() <= MAX_RECORDED_IDENTITIES
            && self.retained_decision_count() <= RETAINED_IDENTITIES
    }

    /// Bound the projected JSON encoding without re-hashing a value body.
    fn projected_snapshot_meta_bytes(&self, mutation: &Mutation) -> CacheResult<usize> {
        #[derive(Serialize)]
        struct ImageMeta<'a> {
            visible: Option<PartitionValuePrefix>,
            pending: Option<()>,
            outcomes: ProjectedOutcomes<'a>,
        }

        struct ProjectedOutcomes<'a> {
            meta: &'a PartitionJournal,
            mutation: &'a Mutation,
            prefix: PartitionValuePrefix,
        }

        impl Serialize for ProjectedOutcomes<'_> {
            fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
                #[derive(Serialize)]
                struct CertifiedRef<'a> {
                    #[serde(flatten)]
                    decision: &'a CachedDecision,
                    prefix: PartitionValuePrefix,
                }

                let mut map = serializer.serialize_map(None)?;
                let retired = self.meta.retirement_candidate(self.mutation);
                for (id, outcome) in &self.meta.outcomes {
                    if PartitionJournal::reclaimable(id, outcome, self.prefix.epoch) {
                        continue;
                    }
                    if Some(id) == self.mutation.identity.as_ref() {
                        continue;
                    }
                    if Some(id.as_str()) == retired {
                        map.serialize_entry(id, &StoredDecision::Legacy(RETIRED_DECISION))?;
                    } else {
                        map.serialize_entry(id, outcome)?;
                    }
                }
                if let Some(identity) = &self.mutation.identity {
                    if let Some(decision) = &self.mutation.decision {
                        map.serialize_entry(
                            identity,
                            &CertifiedRef {
                                decision,
                                prefix: self.prefix,
                            },
                        )?;
                    } else {
                        map.serialize_entry(identity, &StoredDecision::Legacy([255; 32]))?;
                    }
                }
                map.end()
            }
        }

        struct Count(usize);
        impl std::io::Write for Count {
            fn write(&mut self, data: &[u8]) -> std::io::Result<usize> {
                self.0 = self
                    .0
                    .checked_add(data.len())
                    .ok_or_else(|| std::io::Error::other("snapshot metadata length overflow"))?;
                Ok(data.len())
            }

            fn flush(&mut self) -> std::io::Result<()> {
                Ok(())
            }
        }

        let prefix = PartitionValuePrefix {
            partition: mutation.record.partition,
            epoch: mutation.record.epoch,
            version: mutation.record.version,
            previous: mutation.previous,
            // JSON encodes each digest byte as at most three decimal digits.
            digest: [255; 32],
        };
        let mut count = Count(0);
        serde_json::to_writer(
            &mut count,
            &ImageMeta {
                visible: Some(prefix),
                pending: None,
                outcomes: ProjectedOutcomes {
                    meta: self,
                    mutation,
                    prefix,
                },
            },
        )
        .map_err(storage_error)?;
        Ok(count.0)
    }

    fn retirement_candidate(&self, pending: &Mutation) -> Option<&str> {
        let identity = pending.identity.as_deref()?;
        if self.outcomes.contains_key(identity)
            || self.retained_decision_count() < RETAINED_IDENTITIES
        {
            return None;
        }
        self.outcomes
            .iter()
            .filter(|(_, outcome)| !outcome.is_retired())
            // Legacy materialized outcomes predate per-decision certificates.
            // Use lexical order where their individual versions are unavailable.
            .map(|(id, outcome)| (outcome.certified_version().unwrap_or(0), id.as_str()))
            .filter(|(version, _)| *version < pending.record.version)
            .min()
            .map(|(_, id)| id)
    }

    pub fn identity_retired(&self, required: Option<PartitionValuePrefix>, id: &str) -> bool {
        self.outcomes.get(id).is_some_and(|outcome| {
            outcome.is_retired()
                || (self
                    .pending
                    .as_ref()
                    .and_then(|pending| self.retirement_candidate(pending))
                    == Some(id)
                    && self.matching_pending(required).is_some())
        })
    }

    pub fn coverage_and_retained_count(
        &self,
        prefix: Option<PartitionValuePrefix>,
    ) -> (bool, usize) {
        let pending = self.matching_pending(prefix);
        let covered = self.visible == prefix || pending.is_some();
        let retained = self.retained_decision_count()
            + usize::from(pending.is_some_and(|m| {
                m.identity
                    .as_ref()
                    .is_some_and(|id| !self.outcomes.contains_key(id))
                    && self.retirement_candidate(m).is_none()
            }));
        (covered, retained)
    }

    fn matching_pending(&self, required: Option<PartitionValuePrefix>) -> Option<&Mutation> {
        self.pending
            .as_ref()
            .filter(|pending| required == Some(pending.certificate()))
    }

    fn materialize_pending(&mut self, required: Option<PartitionValuePrefix>) -> Option<Mutation> {
        self.matching_pending(required)?;
        let previous = self.pending.take().expect("certified pending record");
        // An older scoped identity cannot be admitted in this certified epoch.
        // Keep opaque identities forever within the configured hard bound.
        self.outcomes
            .retain(|id, outcome| !Self::reclaimable(id, outcome, previous.record.epoch));
        if let Some(identity) = &previous.identity {
            if let Some(oldest) = self.retirement_candidate(&previous).map(str::to_owned) {
                self.outcomes
                    .insert(oldest, StoredDecision::Legacy(RETIRED_DECISION));
            }
            let decision = previous
                .decision
                .clone()
                .map(|decision| StoredDecision::Certified {
                    decision,
                    prefix: previous.certificate(),
                })
                .unwrap_or_else(|| StoredDecision::Legacy(previous.outcome_digest()));
            self.outcomes.insert(identity.clone(), decision);
        }
        self.visible = required;
        Some(previous)
    }

    pub fn covers(&self, required: Option<PartitionValuePrefix>) -> bool {
        self.visible == required || self.matching_pending(required).is_some()
    }

    pub fn retained(
        &self,
        required: Option<PartitionValuePrefix>,
        id: &str,
    ) -> Option<&CachedDecision> {
        self.retained_proven(required, id)
            .map(|(decision, _)| decision)
    }

    pub fn retained_proven(
        &self,
        required: Option<PartitionValuePrefix>,
        id: &str,
    ) -> Option<(&CachedDecision, Option<PartitionValuePrefix>)> {
        if self.identity_retired(required, id) {
            return None;
        }
        match self.outcomes.get(id) {
            Some(StoredDecision::Certified { decision, prefix }) => Some((decision, Some(*prefix))),
            Some(StoredDecision::Current(decision)) => Some((decision, None)),
            Some(StoredDecision::Legacy(_)) => None,
            None => {
                let pending = self.matching_pending(required)?;
                if pending.identity.as_deref() != Some(id) {
                    return None;
                }
                Some((pending.decision.as_ref()?, required))
            }
        }
    }

    pub fn pending_retry(
        &self,
        required: Option<PartitionValuePrefix>,
        epoch: ClusterEpoch,
    ) -> Option<&Mutation> {
        self.pending.as_ref().filter(|pending| {
            pending.record.epoch == epoch && required != Some(pending.certificate())
        })
    }

    pub fn has_legacy_decision(&self, required: Option<PartitionValuePrefix>, id: &str) -> bool {
        matches!(self.outcomes.get(id), Some(StoredDecision::Legacy(_)))
            || self.pending.as_ref().is_some_and(|pending| {
                pending.identity.as_deref() == Some(id)
                    && pending.decision.is_none()
                    && required == Some(pending.certificate())
            })
    }
}

#[cfg(test)]
type FlushHook = std::sync::Mutex<Option<Box<dyn FnOnce() -> CacheResult<()> + Send>>>;

#[derive(Default)]
struct JournalRuntime {
    #[cfg(test)]
    flush_hook: FlushHook,
    #[cfg(test)]
    sync_disk_hook: FlushHook,
    #[cfg(test)]
    unreadable: std::sync::Mutex<Option<PartitionId>>,
    views: view::ViewCache,
    install_tracker: snapshot::InstallTracker,
}

pub(crate) struct ValueJournal(sled::Db, JournalRuntime);

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum ApplyResult {
    Flushed,
    Replay,
    Conflict,
    Busy,
    IdentityCapacity,
    IdentityRetired,
    SnapshotCapacity,
}

pub(crate) enum CertifiedCoverage {
    Covered,
    Behind,
    Damaged(CacheError),
}

pub(crate) enum InstallResult<'a> {
    Pending(PendingFlush<'a>),
    Replay,
    Conflict,
    Busy,
    IdentityCapacity,
    IdentityRetired,
    SnapshotCapacity,
}

/// A batch was installed under the local partition lane. A caller must keep
/// that lane until this synchronous durability barrier has returned.
pub(crate) struct PendingFlush<'a> {
    journal: &'a ValueJournal,
}

impl PendingFlush<'_> {
    pub(crate) fn flush(self) -> CacheResult<()> {
        #[cfg(test)]
        {
            let hook = self.journal.1.flush_hook.lock().unwrap().take();
            if let Some(hook) = hook {
                hook()?;
            }
        }
        self.journal.sync_disk()
    }
}

impl ValueJournal {
    fn new(db: sled::Db) -> Self {
        Self(db, JournalRuntime::default())
    }

    fn install_tracker(&self) -> &snapshot::InstallTracker {
        &self.1.install_tracker
    }

    #[cfg(test)]
    pub fn temporary() -> Self {
        Self::new(sled::Config::new().temporary(true).open().unwrap())
    }
    pub fn open(path: &Path) -> CacheResult<Self> {
        sled::open(path).map(Self::new).map_err(storage_error)
    }

    #[cfg(test)]
    pub(crate) fn before_next_flush(
        &self,
        hook: impl FnOnce() -> CacheResult<()> + Send + 'static,
    ) {
        assert!(self
            .1
            .flush_hook
            .lock()
            .unwrap()
            .replace(Box::new(hook))
            .is_none());
    }

    #[cfg(test)]
    fn has_flush_hook(&self) -> bool {
        self.1.flush_hook.lock().unwrap().is_some()
    }

    #[cfg(test)]
    pub(crate) fn forget_flush_hook(&self) {
        let _ = self.1.flush_hook.lock().unwrap().take();
    }

    #[cfg(test)]
    pub(crate) fn before_disk_flush(
        &self,
        hook: impl FnOnce() -> CacheResult<()> + Send + 'static,
    ) {
        assert!(self
            .1
            .sync_disk_hook
            .lock()
            .unwrap()
            .replace(Box::new(hook))
            .is_none());
    }

    pub(crate) fn has_value_state(&self) -> CacheResult<bool> {
        for key in self.0.iter().keys() {
            if key.map_err(storage_error)?.as_ref() != b"scope" {
                return Ok(true);
            }
        }
        Ok(false)
    }

    #[cfg(test)]
    pub(crate) fn plan007_image(&self) -> Vec<(Vec<u8>, Vec<u8>)> {
        self.0
            .iter()
            .map(|row| {
                let (key, value) = row.expect("read every value journal row");
                (key.to_vec(), value.to_vec())
            })
            .collect()
    }

    /// Wait for the disk without stopping the other tasks of this runtime. The
    /// grid host has one worker, and the Raft clock runs on it.
    pub(crate) fn sync_disk(&self) -> CacheResult<()> {
        let flush = || {
            #[cfg(test)]
            {
                let hook = self.1.sync_disk_hook.lock().unwrap().take();
                if let Some(hook) = hook {
                    hook()?;
                }
            }
            #[cfg(feature = "od7-read-trace")]
            let _timing = ValueStoreTimer::start("flush");
            self.0.flush().map(|_| ()).map_err(storage_error)
        };
        if crate::grid_host::on_grid_worker() {
            tokio::task::block_in_place(flush)
        } else {
            flush()
        }
    }

    fn get(&self, key: impl AsRef<[u8]>) -> sled::Result<Option<sled::IVec>> {
        #[cfg(feature = "od7-read-trace")]
        let _timing = ValueStoreTimer::start("get");
        self.0.get(key)
    }

    fn insert(
        &self,
        key: impl AsRef<[u8]>,
        value: impl Into<sled::IVec>,
    ) -> sled::Result<Option<sled::IVec>> {
        #[cfg(feature = "od7-read-trace")]
        let _timing = ValueStoreTimer::start("insert");
        self.0.insert(key, value)
    }

    fn apply_batch(&self, batch: sled::Batch) -> sled::Result<()> {
        #[cfg(feature = "od7-read-trace")]
        let _timing = ValueStoreTimer::start("apply_batch");
        self.0.apply_batch(batch)
    }

    pub fn bind_scope(&self, tenant: &str, namespace: &str, generation: u64) -> CacheResult<()> {
        let expected =
            serde_json::to_vec(&(1u16, tenant, namespace, generation)).map_err(storage_error)?;
        if !self.0.is_empty() && !self.0.contains_key(b"scope").map_err(storage_error)? {
            return Err(storage_error("nonempty journal has no scope manifest"));
        }
        match self
            .0
            .compare_and_swap(b"scope", None::<&[u8]>, Some(expected.as_slice()))
            .map_err(storage_error)?
        {
            Ok(()) => self.sync_disk(),
            Err(conflict) if conflict.current.as_deref() == Some(expected.as_slice()) => Ok(()),
            Err(_) => Err(storage_error("journal belongs to another format or scope")),
        }
    }

    pub fn load(&self, partition: PartitionId) -> CacheResult<PartitionJournal> {
        self.read_meta_bytes(partition)?
            .map(|bytes| view::decode(&bytes))
            .transpose()
            .map(Option::unwrap_or_default)
    }

    /// Check a partition before it is promoted. `Damaged` is limited to the
    /// bytes of this partition. A store that cannot be read is an `Err`,
    /// because cached neighbours prove nothing about it.
    pub(crate) fn certified_coverage(
        &self,
        partition: PartitionId,
        required: PartitionValuePrefix,
    ) -> CacheResult<CertifiedCoverage> {
        let Some(bytes) = self.read_meta_bytes(partition)? else {
            return Ok(CertifiedCoverage::Behind);
        };
        Ok(match view::decode(&bytes) {
            Ok(journal) if journal.covers(Some(required)) => CertifiedCoverage::Covered,
            Ok(_) => CertifiedCoverage::Behind,
            Err(error) => CertifiedCoverage::Damaged(error),
        })
    }

    /// Fail each metadata read of one partition as a failed device read does.
    #[cfg(test)]
    pub(crate) fn fail_reads_for_test(&self, partition: Option<PartitionId>) {
        *self.1.unreadable.lock().unwrap() = partition;
    }

    fn check_publication(&self, partition: PartitionId) -> CacheResult<()> {
        if self.install_tracker().publication_unconfirmed(partition) {
            return Err(storage_error("replica snapshot install is incomplete"));
        }
        Ok(())
    }

    fn read_meta_bytes(&self, partition: PartitionId) -> CacheResult<Option<sled::IVec>> {
        #[cfg(test)]
        if *self.1.unreadable.lock().unwrap() == Some(partition) {
            return Err(storage_error("injected device read failure"));
        }
        for _ in 0..2 {
            let generation = self.install_tracker().publication_generation();
            self.check_publication(partition)?;
            let bytes = self.get(meta_key(partition)).map_err(storage_error)?;
            self.check_publication(partition)?;
            if generation == self.install_tracker().publication_generation() {
                return Ok(bytes);
            }
        }
        Err(storage_error(
            "replica snapshot publication changed during metadata read",
        ))
    }

    /// Apply and flush under the local partition lane before acknowledging.
    pub fn apply(
        &self,
        required: Option<PartitionValuePrefix>,
        mutation: Mutation,
        owner_request: bool,
    ) -> CacheResult<ApplyResult> {
        #[cfg(feature = "od7-read-trace")]
        let backup_prefix = (!owner_request && crate::imap_od7_lane_probe::root().is_some())
            .then(|| mutation.certificate());
        match self.install(required, mutation, owner_request)? {
            InstallResult::Pending(pending) => {
                #[cfg(feature = "od7-read-trace")]
                if let Some(prefix) = backup_prefix {
                    crate::imap_od7_lane_probe::prefix("h2_backup_flush_start", prefix, false);
                }
                pending.flush()?;
                Ok(ApplyResult::Flushed)
            }
            InstallResult::Replay => Ok(ApplyResult::Replay),
            InstallResult::Conflict => Ok(ApplyResult::Conflict),
            InstallResult::Busy => Ok(ApplyResult::Busy),
            InstallResult::IdentityCapacity => Ok(ApplyResult::IdentityCapacity),
            InstallResult::IdentityRetired => Ok(ApplyResult::IdentityRetired),
            InstallResult::SnapshotCapacity => Ok(ApplyResult::SnapshotCapacity),
        }
    }

    /// Materialize the previous certified image and install the new pending
    /// record atomically. The returned barrier must succeed before replication.
    pub(crate) fn install(
        &self,
        required: Option<PartitionValuePrefix>,
        mutation: Mutation,
        owner_request: bool,
    ) -> CacheResult<InstallResult<'_>> {
        self.install_with_batch(required, mutation, owner_request, sled::Batch::default())
    }

    fn install_with_batch(
        &self,
        required: Option<PartitionValuePrefix>,
        mutation: Mutation,
        owner_request: bool,
        mut batch: sled::Batch,
    ) -> CacheResult<InstallResult<'_>> {
        let partition = mutation.record.partition;
        let mut meta = self.load(partition)?;
        let old_visible = meta.visible;
        let mut materialized = None;
        if meta.visible != required {
            let Some(previous) = meta.materialize_pending(required) else {
                return Ok(InstallResult::Busy);
            };
            let version = previous.record.version;
            // Only a pending record matching the required Raft certificate can
            // become history. Keep decision-only versions to prove continuity.
            let event = (!previous.outcome_only).then(|| {
                let value_digest = previous.value().map(|value| {
                    batch.insert(event_value_key(partition, version), value);
                    Sha256::digest(value).into()
                });
                ArchivedMutation {
                    key: previous.key.clone(),
                    value_digest,
                }
            });
            let stored = ArchivedEvent {
                digest: hash((partition, version, &event)),
                event,
            };
            batch.insert(
                event_key(partition, version),
                serde_json::to_vec(&stored).map_err(storage_error)?,
            );
            if let Some(expired) = version.checked_sub(RETAINED_EVENT_VERSIONS) {
                batch.remove(event_key(partition, expired));
                batch.remove(event_value_key(partition, expired));
            }
            if !previous.outcome_only {
                let stored = JournalRecordV2::from_mutation(&previous);
                let encoded = serde_json::to_vec(&stored).map_err(storage_error)?;
                let encoded_len = encoded.len();
                batch.insert(record_key(partition, &previous.key), encoded);
                let timer = expiry_key(partition, &previous.key);
                if let Some(expiry) = previous.expiry() {
                    batch.insert(timer, serde_json::to_vec(&expiry).map_err(storage_error)?);
                } else {
                    batch.remove(timer);
                }
                materialized = Some((previous, encoded_len));
            }
        }

        if let Some(identity) = &mutation.identity {
            if meta.identity_retired(required, identity)
                || issued_identity_epoch(identity)
                    .is_some_and(|epoch| epoch < mutation.record.epoch.value())
            {
                return Ok(InstallResult::IdentityRetired);
            }
            if let Some(stored) = meta.outcomes.get(identity) {
                return Ok(
                    if owner_request
                        && matches!(stored, StoredDecision::Legacy(digest) if mutation.matches_legacy_outcome(*digest))
                    {
                        InstallResult::Replay
                    } else {
                        InstallResult::Conflict
                    },
                );
            }
            if !meta.can_record_identity(mutation.record.epoch) {
                return Ok(InstallResult::IdentityCapacity);
            }
        }
        if let Some(pending) = &meta.pending {
            if pending.record.epoch == mutation.record.epoch && pending != &mutation {
                return Ok(
                    if mutation.identity.is_some() && pending.identity == mutation.identity {
                        InstallResult::Conflict
                    } else {
                        InstallResult::Busy
                    },
                );
            }
            if pending.record.epoch > mutation.record.epoch {
                return Ok(InstallResult::Busy);
            }
        }
        if !self.admit_snapshot_growth(
            partition,
            old_visible,
            &meta,
            materialized.as_ref().map(|(item, len)| (item, *len)),
            &mutation,
            &mut batch,
        )? {
            return Ok(InstallResult::SnapshotCapacity);
        }
        if owner_request && !self.capture_delta(&mut batch, required, &mutation)? {
            return Ok(InstallResult::Busy);
        }
        meta.pending = Some(mutation);
        let encoded = serde_json::to_vec(&meta).map_err(storage_error)?;
        if encoded.len()
            > crate::imap_value_repair::MAX_IMAGE_META_BYTES
                + crate::imap_value_repair::MAX_IMAGE_ROW_BYTES
        {
            return Ok(InstallResult::SnapshotCapacity);
        }
        batch.insert(meta_key(partition).as_slice(), encoded);
        self.1.views.invalidate(partition);
        self.apply_batch(batch).map_err(storage_error)?;
        Ok(InstallResult::Pending(PendingFlush { journal: self }))
    }

    pub(crate) fn has_pending(&self, mutation: &Mutation) -> CacheResult<bool> {
        Ok(self.peek(mutation.record.partition)?.pending.as_ref() == Some(mutation))
    }

    #[cfg(test)]
    pub(crate) fn archived_for_test(&self, prefix: PartitionValuePrefix) -> bool {
        self.0
            .contains_key(event_key(prefix.partition, prefix.version))
            .unwrap()
    }

    /// A missing event slot cannot prove continuity. An existing empty slot is
    /// a certified decision that changed no value.
    pub fn certified_event(
        &self,
        partition: PartitionId,
        version: u64,
        required: PartitionValuePrefix,
        include_value: bool,
    ) -> CacheResult<Option<Option<JournalEvent>>> {
        if version > required.version {
            return Ok(None);
        }
        let meta = self.view(partition)?;
        if !meta.covers(Some(required)) {
            return Ok(None);
        }
        if version == required.version {
            if let Some(pending) = meta.matching_pending(Some(required)) {
                return Ok(Some(JournalEvent::from_mutation(pending, include_value)));
            }
        }
        let Some(bytes) = self
            .get(event_key(partition, version))
            .map_err(storage_error)?
        else {
            return Ok(None);
        };
        let ArchivedEvent { event, digest } =
            serde_json::from_slice(&bytes).map_err(storage_error)?;
        if digest != hash((partition, version, &event)) {
            return Err(storage_error("archived event digest mismatch"));
        }
        let Some(event) = event else {
            return Ok(Some(None));
        };
        let value = if let Some(expected) = event.value_digest.filter(|_| include_value) {
            let value = self
                .get(event_value_key(partition, version))
                .map_err(storage_error)?
                .ok_or_else(|| storage_error("archived event value is missing"))?;
            let digest: [u8; 32] = Sha256::digest(&value).into();
            if digest != expected {
                return Err(storage_error("archived event value digest mismatch"));
            }
            Some(value.to_vec())
        } else {
            None
        };
        Ok(Some(Some(JournalEvent {
            version,
            key: event.key,
            removed: event.value_digest.is_none(),
            value,
        })))
    }

    pub fn read_entry(
        &self,
        partition: PartitionId,
        key: &str,
        meta: &PartitionJournal,
        required: Option<PartitionValuePrefix>,
    ) -> CacheResult<Option<StoredEntry>> {
        #[cfg(feature = "od7-read-trace")]
        let _timing = ValueStoreTimer::start("read_row");
        if let Some(mutation) = meta
            .matching_pending(required)
            .filter(|mutation| !mutation.outcome_only && mutation.key == key)
        {
            return Ok(Some(StoredEntry {
                record: mutation.record.clone(),
                expires_not_before_ms: mutation.expires_not_before_ms,
            }));
        }
        let Some(bytes) = self
            .get(record_key(partition, key))
            .map_err(storage_error)?
        else {
            return Ok(None);
        };
        let stored: JournalRecord = serde_json::from_slice(&bytes).map_err(storage_error)?;
        stored.into_entry(partition, required).map(Some)
    }
}

/// Read value effects from a closed fixture journal copied to a scratch volume.
#[cfg(feature = "od7-read-trace")]
pub fn od7_read_closed_journal(
    scratch_path: &Path,
    scope: &crate::imap_replicated_read::ReplicaReadScope,
    required: PartitionValuePrefix,
    identities: &[String],
) -> CacheResult<serde_json::Value> {
    use serde_json::json;

    let journal = ValueJournal::open(scratch_path)?;
    let partition = required.partition;
    let meta = journal.load(partition)?;
    let (image_sha256, rows, retained) =
        journal.audit_image(required, |key| scope.admits_storage_key(key, partition))?;
    let mut effects = Vec::new();
    for identity in identities {
        let Some((decision, prefix)) = meta.retained_proven(Some(required), identity) else {
            continue;
        };
        let prefix = prefix.ok_or_else(|| storage_error("retained decision has no certificate"))?;
        let event = journal
            .certified_event(partition, prefix.version, required, true)?
            .flatten()
            .ok_or_else(|| storage_error("certified PUT effect is absent"))?;
        let key = scope
            .decode_storage_key(&event.key, partition)
            .ok_or_else(|| storage_error("certified effect has an invalid key"))?;
        let value = event
            .value
            .ok_or_else(|| storage_error("certified PUT value is absent"))?;
        let digest = |bytes: &[u8]| {
            Sha256::digest(bytes)
                .iter()
                .map(|byte| format!("{byte:02x}"))
                .collect::<String>()
        };
        effects.push(
            json!({"wire_id": identity, "prefix": prefix, "request_sha256": decision.request,
            "key": digest(&key), "value": digest(&value)}),
        );
    }
    if effects.len() != retained {
        return Err(storage_error(
            "unexplained retained decision in the fixture journal",
        ));
    }
    Ok(json!({"prefix": required, "image_sha256": image_sha256, "rows": rows, "effects": effects}))
}

impl JournalRecord {
    fn into_entry(
        self,
        partition: PartitionId,
        required: Option<PartitionValuePrefix>,
    ) -> CacheResult<StoredEntry> {
        let (sealed, expires_not_before_ms) = match self {
            JournalRecord::Legacy(sealed) => (sealed, None),
            JournalRecord::V2(stored) => {
                if stored.format != 2
                    || stored.digest
                        != hash((stored.format, &stored.sealed, stored.expires_not_before_ms))
                {
                    return Err(storage_error(
                        "invalid W10d journal record format or digest",
                    ));
                }
                (stored.sealed, stored.expires_not_before_ms)
            }
        };
        sealed
            .verify()
            .map_err(|_| storage_error("stored record checksum mismatch"))?;
        let record = sealed.record;
        if record.partition != partition
            || required.is_none_or(|prefix| record.version > prefix.version)
        {
            return Err(storage_error("record is outside the certified prefix"));
        }
        if record.is_tombstone() && expires_not_before_ms.is_some() {
            return Err(storage_error("tombstone has a deadline"));
        }
        Ok(StoredEntry {
            record,
            expires_not_before_ms,
        })
    }
}

impl ValueJournal {
    /// Bounded rotating scan of persisted timers and still-pending entries.
    pub fn expiry_batch(
        &self,
        cursor: &mut Option<Vec<u8>>,
        lower: u64,
        limit: usize,
    ) -> CacheResult<Vec<ExpiryCandidate>> {
        #[cfg(feature = "od7-read-trace")]
        let _timing = ValueStoreTimer::start("read_rows");
        let start = cursor
            .take()
            .map_or(Bound::Included(vec![b'e']), Bound::Excluded);
        let mut expiries = Vec::new();
        let mut scan = self.0.range((start, Bound::Excluded(vec![b'n'])));
        for _ in 0..limit {
            let generation = self.install_tracker().publication_generation();
            let Some((key, data)) = scan.next().transpose().map_err(storage_error)? else {
                *cursor = None;
                break;
            };
            let expiry = match key.first() {
                Some(b'e') => {
                    // Materialized timers are installed before publication.
                    // A scan can overlap either the durable marker or a live
                    // publication that subsequently rolls back.
                    let expiry: ExpiryCandidate =
                        serde_json::from_slice(&data).map_err(storage_error)?;
                    if expiry.deadline <= lower
                        && self.check_publication(expiry.partition).is_ok()
                        && self
                            .get(meta_key(expiry.partition))
                            .map_err(storage_error)?
                            .is_some_and(|raw| raw.as_ref() != snapshot::INSTALLING)
                        && self.check_publication(expiry.partition).is_ok()
                        && generation == self.install_tracker().publication_generation()
                    {
                        Some(expiry)
                    } else {
                        None
                    }
                }
                Some(b'm') if data.as_ref() != snapshot::INSTALLING => {
                    let meta = view::decode(&data)?;
                    meta.pending.as_ref().and_then(|pending| {
                        if let [b'm', a, b, c, d] = key.as_ref() {
                            let partition = PartitionId::new(u32::from_be_bytes([*a, *b, *c, *d]));
                            self.check_publication(partition).ok()?;
                        }
                        (generation == self.install_tracker().publication_generation())
                            .then(|| pending.expiry())
                            .flatten()
                    })
                }
                _ => None,
            };
            if let Some(expiry) = expiry.filter(|expiry| expiry.deadline <= lower) {
                expiries.push(expiry);
            }
            *cursor = Some(key.to_vec());
        }
        Ok(expiries)
    }
}

fn expiry_key(partition: PartitionId, storage_key: &str) -> Vec<u8> {
    [
        b"e".as_slice(),
        &partition.value().to_be_bytes(),
        storage_key.as_bytes(),
    ]
    .concat()
}

fn meta_key(partition: PartitionId) -> [u8; 5] {
    let [a, b, c, d] = partition.value().to_be_bytes();
    [b'm', a, b, c, d]
}

fn event_prefix(partition: PartitionId) -> [u8; 5] {
    let [a, b, c, d] = partition.value().to_be_bytes();
    [b'h', a, b, c, d]
}

fn event_key(partition: PartitionId, version: u64) -> Vec<u8> {
    [event_prefix(partition).as_slice(), &version.to_be_bytes()].concat()
}

fn event_value_key(partition: PartitionId, version: u64) -> Vec<u8> {
    let mut key = event_key(partition, version);
    key.push(b'v');
    key
}

fn record_key(partition: PartitionId, storage_key: &str) -> Vec<u8> {
    [
        b"v".as_slice(),
        &partition.value().to_be_bytes(),
        storage_key.as_bytes(),
    ]
    .concat()
}

fn storage_error(error: impl std::fmt::Display) -> CacheError {
    CacheError::Backend(format!("W10c durable journal: {error}"))
}

pub(crate) fn next_record(
    partition: PartitionId,
    epoch: ClusterEpoch,
    previous: Option<PartitionValuePrefix>,
    bytes: Option<Vec<u8>>,
) -> Option<ReplicatedValueRecord> {
    let version = previous.map_or(0, |prefix| prefix.version).checked_add(1)?;
    Some(match bytes {
        Some(bytes) => ReplicatedValueRecord::value(partition, version, epoch, bytes),
        None => ReplicatedValueRecord::tombstone(partition, version, epoch, None),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    thread_local! {
        pub(super) static CERTIFICATE_CALLS: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
    }

    fn identity_mutation(
        partition: PartitionId,
        epoch: ClusterEpoch,
        prior: Option<PartitionValuePrefix>,
        id: &str,
    ) -> Mutation {
        Mutation {
            owner: PartitionMember {
                node: "owner".into(),
                generation: hydracache::ClusterGeneration::new(1),
            },
            backups: Vec::new(),
            previous: prior.map_or([0; 32], |prefix| prefix.digest),
            key: "key".into(),
            identity: Some(id.to_owned()),
            record: next_record(partition, epoch, prior, Some(vec![1])).unwrap(),
            expires_not_before_ms: None,
            decision: Some(CachedDecision {
                request: [42; 32],
                response: ClientResponse::Stored,
            }),
            outcome_only: false,
        }
    }

    #[test]
    fn m2_retirement_requires_the_new_certificate_and_matches_materialization() {
        let partition = PartitionId::new(8);
        let epoch = ClusterEpoch::new(3);
        let mut meta = PartitionJournal::default();
        let mut prior = None;
        for id in 0..RETAINED_IDENTITIES {
            let mutation = identity_mutation(partition, epoch, prior, &format!("id-{id}"));
            prior = Some(mutation.certificate());
            meta.pending = Some(mutation);
            meta.materialize_pending(prior).unwrap();
        }
        let pending = identity_mutation(partition, epoch, prior, "latest");
        let certificate = pending.certificate();
        let committed = Some(certificate);
        let projected_bytes = meta.projected_snapshot_meta_bytes(&pending).unwrap();
        meta.pending = Some(pending);

        assert!(meta.retained(prior, "id-0").is_some());
        assert!(!meta.identity_retired(prior, "id-0"));
        let mut wrong_prefix = certificate;
        wrong_prefix.digest[0] ^= 1;
        let mut uncommitted: PartitionJournal =
            serde_json::from_slice(&serde_json::to_vec(&meta).unwrap()).unwrap();
        assert!(uncommitted
            .materialize_pending(Some(wrong_prefix))
            .is_none());
        assert!(uncommitted.retained(prior, "id-0").is_some());
        assert!(!uncommitted.identity_retired(prior, "id-0"));
        assert!(uncommitted.retained(prior, "latest").is_none());

        assert!(meta.retained(committed, "id-0").is_none());
        assert!(meta.identity_retired(committed, "id-0"));
        assert_eq!(
            meta.coverage_and_retained_count(committed),
            (true, RETAINED_IDENTITIES)
        );
        assert!(meta.retained(committed, "latest").is_some());
        meta.materialize_pending(committed).unwrap();

        let bytes = serde_json::to_vec(&meta).unwrap();
        assert!(projected_bytes >= bytes.len());
        assert!(projected_bytes - bytes.len() <= 128);
        let reopened: PartitionJournal = serde_json::from_slice(&bytes).unwrap();
        assert!(reopened.identity_retired(committed, "id-0"));
        assert!(reopened.retained(committed, "id-0").is_none());
        assert!(reopened.retained(committed, "latest").is_some());
        assert!(reopened.decision_bounds_hold());
    }

    #[test]
    fn m2_marker_bound_is_terminal_for_opaque_ids_and_scoped_markers_can_be_reclaimed() {
        let partition = PartitionId::new(8);
        let epoch = ClusterEpoch::new(3);
        let next_epoch = ClusterEpoch::new(4);
        let journal = ValueJournal::temporary();
        let mut meta = PartitionJournal {
            outcomes: (0..MAX_RECORDED_IDENTITIES)
                .map(|n| {
                    (
                        format!("opaque-{n}"),
                        StoredDecision::Legacy(RETIRED_DECISION),
                    )
                })
                .collect(),
            ..PartitionJournal::default()
        };
        let save = |meta: &PartitionJournal| {
            journal
                .0
                .insert(meta_key(partition), serde_json::to_vec(meta).unwrap())
                .unwrap();
        };
        save(&meta);
        assert_eq!(
            journal
                .apply(
                    None,
                    identity_mutation(partition, epoch, None, "fresh"),
                    true
                )
                .unwrap(),
            ApplyResult::IdentityCapacity
        );
        assert_eq!(
            journal
                .apply(
                    None,
                    identity_mutation(partition, epoch, None, "opaque-0"),
                    true,
                )
                .unwrap(),
            ApplyResult::IdentityRetired
        );
        assert!(journal.load(partition).unwrap().pending.is_none());

        let marker = meta.outcomes.remove("opaque-0").unwrap();
        meta.outcomes.insert("w10e:3:retired".into(), marker);
        assert!(!meta.can_record_identity(epoch));
        assert!(meta.can_record_identity(next_epoch));
        let mutation = identity_mutation(partition, next_epoch, None, "w10e:4:live");
        let required = Some(mutation.certificate());
        meta.pending = Some(mutation);
        assert!(meta.identity_retired(None, "w10e:3:retired"));
        meta.materialize_pending(required).unwrap();
        assert!(!meta.outcomes.contains_key("w10e:3:retired"));
        assert!(meta.identity_retired(required, "opaque-1"));
        assert!(meta.decision_bounds_hold());
        save(&meta);
        assert_eq!(
            journal
                .apply(
                    required,
                    identity_mutation(partition, next_epoch, required, "w10e:3:retired"),
                    true,
                )
                .unwrap(),
            ApplyResult::IdentityRetired
        );
    }

    #[test]
    fn readiness_checks_a_pending_certificate_once() {
        let mut pending = Mutation {
            owner: PartitionMember {
                node: "owner".into(),
                generation: hydracache::ClusterGeneration::new(1),
            },
            backups: Vec::new(),
            previous: [0; 32],
            key: "key".into(),
            identity: None,
            record: next_record(
                PartitionId::new(4),
                ClusterEpoch::new(3),
                None,
                Some(vec![1]),
            )
            .unwrap(),
            expires_not_before_ms: None,
            decision: None,
            outcome_only: false,
        };
        for identity in [None, Some("request".to_owned())] {
            pending.identity = identity;
            let matching = pending.certificate();
            let mut other = matching;
            other.digest[0] ^= 1;
            for visible in [None, Some(matching), Some(other)] {
                for has_pending in [false, true] {
                    let journal = PartitionJournal {
                        visible,
                        pending: has_pending.then(|| pending.clone()),
                        outcomes: BTreeMap::from([(
                            "prior".to_owned(),
                            StoredDecision::Legacy([1; 32]),
                        )]),
                    };
                    for prefix in [None, Some(matching), Some(other)] {
                        let matches = has_pending && prefix == Some(matching);
                        let expected = (
                            visible == prefix || matches,
                            1 + usize::from(matches && pending.identity.is_some()),
                        );
                        CERTIFICATE_CALLS.set(0);
                        assert_eq!(journal.coverage_and_retained_count(prefix), expected);
                        assert!(CERTIFICATE_CALLS.get() <= usize::from(has_pending));
                    }
                }
            }
        }
    }

    #[test]
    fn event_history_requires_certification_and_keeps_bounded_decision_slots() {
        let journal = ValueJournal::temporary();
        let partition = PartitionId::new(8);
        let epoch = ClusterEpoch::new(4);
        let mut required = None;
        for version in 1..=20 {
            let mutation = Mutation {
                owner: PartitionMember {
                    node: hydracache::ClusterNodeId::new("a"),
                    generation: hydracache::ClusterGeneration::new(1),
                },
                backups: vec![],
                previous: required.map_or([0; 32], |prefix: PartitionValuePrefix| prefix.digest),
                key: "event-key".to_owned(),
                identity: None,
                record: next_record(partition, epoch, required, Some(vec![version as u8])).unwrap(),
                expires_not_before_ms: None,
                decision: None,
                outcome_only: version == 19,
            };
            let certificate = mutation.certificate();
            assert_eq!(
                journal.apply(required, mutation, true).unwrap(),
                ApplyResult::Flushed
            );
            if let Some(prior) = required {
                assert_eq!(
                    journal
                        .certified_event(partition, version, prior, true)
                        .unwrap(),
                    None
                );
            }
            required = Some(certificate);
        }
        let required = required.unwrap();
        assert!(journal
            .certified_event(partition, 1, required, true)
            .unwrap()
            .is_none());
        assert_eq!(
            journal
                .certified_event(partition, 19, required, true)
                .unwrap(),
            Some(None)
        );
        let event = journal
            .certified_event(partition, 20, required, true)
            .unwrap()
            .flatten()
            .unwrap();
        assert_eq!(event.value, Some(vec![20]));
        assert_eq!(
            journal
                .certified_event(partition, 18, required, false)
                .unwrap()
                .flatten()
                .unwrap()
                .value,
            None
        );
        assert_eq!(
            journal.0.scan_prefix(event_prefix(partition)).count(),
            2 * RETAINED_EVENT_VERSIONS as usize - 1
        );
        journal
            .0
            .insert(event_value_key(partition, 18), b"tampered-value".as_slice())
            .unwrap();
        assert!(journal
            .certified_event(partition, 18, required, true)
            .is_err());
        assert!(journal
            .certified_event(partition, 18, required, false)
            .unwrap()
            .is_some());
        let key = event_key(partition, 18);
        let mut stored: ArchivedEvent =
            serde_json::from_slice(&journal.0.get(&key).unwrap().unwrap()).unwrap();
        stored.event.as_mut().unwrap().key = "tampered".into();
        journal
            .0
            .insert(key, serde_json::to_vec(&stored).unwrap())
            .unwrap();
        assert!(journal
            .certified_event(partition, 18, required, true)
            .is_err());
    }

    #[test]
    fn historical_record_is_checked_after_next_apply() {
        let journal = ValueJournal::temporary();
        journal.bind_scope("tenant", "orders", 1).unwrap();
        let partition = PartitionId::new(4);
        let epoch = ClusterEpoch::new(3);
        let owner = PartitionMember {
            node: "owner".into(),
            generation: hydracache::ClusterGeneration::new(1),
        };
        let first = Mutation {
            owner,
            backups: Vec::new(),
            previous: [0; 32],
            key: "key-a".into(),
            identity: None,
            record: next_record(partition, epoch, None, Some(b"one".to_vec())).unwrap(),
            expires_not_before_ms: None,
            decision: None,
            outcome_only: false,
        };
        let certificate = first.certificate();
        assert_eq!(
            journal.apply(None, first.clone(), true).unwrap(),
            ApplyResult::Flushed
        );
        let next = Mutation {
            previous: certificate.digest,
            key: "key-b".into(),
            record: next_record(partition, epoch, Some(certificate), Some(b"two".to_vec()))
                .unwrap(),
            ..first.clone()
        };
        assert_eq!(
            journal.apply(Some(certificate), next, true).unwrap(),
            ApplyResult::Flushed
        );
        let meta = journal.load(partition).unwrap();
        assert_eq!(
            journal
                .read_entry(partition, &first.key, &meta, Some(certificate))
                .unwrap()
                .as_ref()
                .and_then(StoredEntry::value)
                .map(<[u8]>::to_vec),
            Some(b"one".to_vec())
        );
        let mut damaged = ChecksummedReplicatedValueRecord::seal(first.record);
        damaged.checksum ^= 1;
        journal
            .0
            .insert(
                record_key(partition, &first.key),
                serde_json::to_vec(&damaged).unwrap(),
            )
            .unwrap();
        assert!(journal
            .read_entry(partition, &first.key, &meta, Some(certificate))
            .is_err());
    }

    #[test]
    fn installed_owner_batch_survives_crash_only_as_pending_until_certified() {
        const CHILD_PATH: &str = "HYDRACACHE_TEST_PENDING_CRASH_PATH";
        const CHILD_FLUSH: &str = "HYDRACACHE_TEST_PENDING_CRASH_FLUSH";
        let partition = PartitionId::new(4);
        let epoch = ClusterEpoch::new(3);
        let first = Mutation {
            owner: PartitionMember {
                node: "owner".into(),
                generation: hydracache::ClusterGeneration::new(1),
            },
            backups: Vec::new(),
            previous: [0; 32],
            key: "key".into(),
            identity: None,
            record: next_record(partition, epoch, None, Some(b"old".to_vec())).unwrap(),
            expires_not_before_ms: None,
            decision: None,
            outcome_only: false,
        };
        let prior = first.certificate();
        let second = Mutation {
            previous: prior.digest,
            record: next_record(partition, epoch, Some(prior), Some(b"new".to_vec())).unwrap(),
            ..first.clone()
        };
        if let Some(path) = std::env::var_os(CHILD_PATH) {
            let journal = ValueJournal::open(Path::new(&path)).unwrap();
            let InstallResult::Pending(pending) =
                journal.install(Some(prior), second, true).unwrap()
            else {
                panic!("the child must install a pending mutation");
            };
            if std::env::var_os(CHILD_FLUSH).is_some_and(|flag| flag == "1") {
                pending.flush().unwrap();
            }
            // Exit without dropping sled to cover recovery without graceful shutdown.
            std::process::exit(86);
        }

        for flush in [false, true] {
            let directory = tempfile::tempdir().unwrap();
            let journal = ValueJournal::open(directory.path()).unwrap();
            journal.bind_scope("tenant", "orders", 1).unwrap();
            assert_eq!(
                journal.apply(None, first.clone(), true).unwrap(),
                ApplyResult::Flushed
            );
            drop(journal);

            let status = std::process::Command::new(std::env::current_exe().unwrap())
                .args(["--exact", "imap_value_journal::tests::installed_owner_batch_survives_crash_only_as_pending_until_certified"])
                .env(CHILD_PATH, directory.path())
                .env(CHILD_FLUSH, if flush { "1" } else { "0" })
                .status()
                .unwrap();
            assert_eq!(status.code(), Some(86));

            let journal = ValueJournal::open(directory.path()).unwrap();
            let meta = journal.load(partition).unwrap();
            let entry = journal
                .read_entry(partition, &first.key, &meta, Some(prior))
                .unwrap();
            assert_eq!(
                entry.as_ref().and_then(StoredEntry::value),
                Some(b"old".as_slice())
            );
            if flush {
                assert!(journal.has_pending(&second).unwrap());
            }
            assert_eq!(
                journal.apply(Some(prior), second.clone(), true).unwrap(),
                ApplyResult::Flushed
            );
            let meta = journal.load(partition).unwrap();
            let entry = journal
                .read_entry(partition, &second.key, &meta, Some(second.certificate()))
                .unwrap();
            assert_eq!(
                entry.as_ref().and_then(StoredEntry::value),
                Some(b"new".as_slice())
            );
        }
    }

    #[test]
    fn legacy_rows_are_eternal_and_future_or_modified_deadlines_fail_closed() {
        let journal = ValueJournal::temporary();
        let partition = PartitionId::new(1);
        let epoch = ClusterEpoch::new(1);
        let sealed = ChecksummedReplicatedValueRecord::seal(ReplicatedValueRecord::value(
            partition,
            1,
            epoch,
            b"v".to_vec(),
        ));
        let required = Some(PartitionValuePrefix {
            partition,
            epoch,
            version: 1,
            previous: [0; 32],
            digest: [1; 32],
        });
        let key = record_key(partition, "fixture");
        journal
            .0
            .insert(&key, serde_json::to_vec(&sealed).unwrap())
            .unwrap();
        let meta = PartitionJournal::default();
        assert_eq!(
            journal
                .read_entry(partition, "fixture", &meta, required)
                .unwrap()
                .unwrap()
                .expires_not_before_ms,
            None
        );
        let mut record = JournalRecordV2 {
            format: 2,
            expires_not_before_ms: Some(7),
            digest: hash((2u16, &sealed, Some(7u64))),
            sealed,
        };
        journal
            .0
            .insert(&key, serde_json::to_vec(&record).unwrap())
            .unwrap();
        assert_eq!(
            journal
                .read_entry(partition, "fixture", &meta, required)
                .unwrap()
                .unwrap()
                .expires_not_before_ms,
            Some(7)
        );
        record.expires_not_before_ms = Some(8);
        journal
            .0
            .insert(&key, serde_json::to_vec(&record).unwrap())
            .unwrap();
        assert!(journal
            .read_entry(partition, "fixture", &meta, required)
            .is_err());
        record.format = 3;
        record.digest = hash((3u16, &record.sealed, record.expires_not_before_ms));
        journal
            .0
            .insert(&key, serde_json::to_vec(&record).unwrap())
            .unwrap();
        assert!(journal
            .read_entry(partition, "fixture", &meta, required)
            .is_err());
    }
}
