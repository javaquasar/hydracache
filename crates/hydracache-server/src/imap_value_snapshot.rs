use std::collections::{BTreeMap, BTreeSet};
use std::io::{BufRead, Read, Write};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::Instant;

use super::delta::consecutive;
use super::*;
use crate::imap_ops::{
    FencedInstallObservation, InstallObservation, InstallPhase, InstallProgress,
};
#[cfg(test)]
use crate::imap_value_repair::RepairRequest;
use crate::imap_value_repair::{
    bytes_digest, is_prefix_at_most, repair_error, version, RepairManifest, RepairReceipt,
    RepairStep, MAX_DELTA_ROWS, MAX_IMAGE_BYTES, MAX_IMAGE_META_BYTES, MAX_IMAGE_ROW_BYTES,
};

const TRANSFER_KEY: &[u8] = b"repair";
pub(super) const INSTALLING: &[u8] = b"repair snapshot install incomplete";
const ROWS_OPEN: &[u8] = b",\"rows\":[";
const META_OPEN: &[u8] = b"{\"meta\":";
const INSTALL_BATCH_ROWS: usize = 256;
const INSTALL_BATCH_BYTES: usize = 1024 * 1024;
const MAX_INSTALL_DETAILS: usize = 16;

pub(crate) struct PendingRepairReceipt<'a> {
    receipt: RepairReceipt,
    pending: PendingFlush<'a>,
    clear_chunks: bool,
    #[cfg(feature = "od7-read-trace")]
    delta: Option<PartitionValuePrefix>,
}

impl PendingRepairReceipt<'_> {
    pub(crate) fn finish(self) -> CacheResult<RepairReceipt> {
        let journal = self.pending.journal;
        #[cfg(feature = "od7-read-trace")]
        if let Some(prefix) = self.delta {
            if crate::imap_od7_lane_probe::root().is_some() {
                crate::imap_od7_lane_probe::prefix("h2_backup_flush_start", prefix, false);
            }
        }
        self.pending.flush()?;
        if self.clear_chunks {
            journal.remove_received_chunks()?;
        }
        Ok(self.receipt)
    }
}

#[derive(Default)]
pub(super) struct InstallTracker {
    state: Mutex<InstallTrackerState>,
    has_pending_publication: AtomicBool,
    publication_generation: AtomicU64,
    #[cfg(test)]
    checkpoint: Mutex<Option<(InstallCheckpoint, CheckpointHook)>>,
}

#[derive(Default)]
struct InstallTrackerState {
    active: Option<InstallProgress>,
    fenced_since: BTreeMap<u32, Instant>,
    pending_publications: BTreeSet<PartitionId>,
}

impl InstallTracker {
    fn begin(&self, partition: PartitionId) -> InstallProgressGuard<'_> {
        let mut state = self.state.lock().expect("snapshot install tracker");
        debug_assert!(state.active.is_none());
        state.active = Some(InstallProgress {
            partition: partition.value(),
            phase: InstallPhase::Fencing,
            started: Instant::now(),
        });
        InstallProgressGuard(self)
    }

    pub(super) fn publication_unconfirmed(&self, partition: PartitionId) -> bool {
        self.has_pending_publication.load(Ordering::Acquire)
            && self
                .state
                .lock()
                .expect("snapshot install tracker")
                .pending_publications
                .contains(&partition)
    }

    pub(super) fn publication_generation(&self) -> u64 {
        self.publication_generation.load(Ordering::Acquire)
    }

    fn set_publication_pending(&self, partition: PartitionId, pending: bool, confirmed: bool) {
        if pending || self.has_pending_publication.load(Ordering::Acquire) {
            let mut state = self.state.lock().expect("snapshot install tracker");
            let changed = if pending {
                state.pending_publications.insert(partition)
            } else {
                state.pending_publications.remove(&partition)
            };
            if confirmed {
                state.fenced_since.remove(&partition.value());
            }
            if changed {
                self.publication_generation.fetch_add(1, Ordering::Release);
            }
            self.has_pending_publication
                .store(!state.pending_publications.is_empty(), Ordering::Release);
        }
    }
}

struct InstallProgressGuard<'a>(&'a InstallTracker);

impl InstallProgressGuard<'_> {
    fn phase(&self, phase: InstallPhase) {
        if let Some(active) = &mut self
            .0
            .state
            .lock()
            .expect("snapshot install tracker")
            .active
        {
            active.phase = phase;
        }
    }
}

impl Drop for InstallProgressGuard<'_> {
    fn drop(&mut self) {
        self.0
            .state
            .lock()
            .expect("snapshot install tracker")
            .active = None;
    }
}

#[cfg(test)]
type CheckpointHook = Box<dyn FnOnce() -> CacheResult<()> + Send>;

#[cfg(test)]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum InstallCheckpoint {
    FenceInserted,
    FenceDurable,
    OldRowsRemoved,
    RowsWritten,
    RowsDurable,
    Published,
    PublicationDurable,
    ChunksRemoved,
}

#[derive(Serialize, Deserialize)]
struct ImageRow {
    key: String,
    value: JournalRecord,
}

pub(crate) struct PreparedSnapshotInstall<'a, F> {
    journal: &'a ValueJournal,
    state: RepairReceipt,
    admits_key: F,
}

pub(crate) struct FencedInstall<'a, F> {
    prepared: PreparedSnapshotInstall<'a, F>,
    progress: InstallProgressGuard<'a>,
}

pub(crate) struct WrittenInstall<'a> {
    journal: &'a ValueJournal,
    progress: InstallProgressGuard<'a>,
    previous: RepairReceipt,
    receipt: RepairReceipt,
    batches: Option<(sled::Batch, sled::Batch)>,
}

pub(crate) struct PublishedInstall<'a> {
    journal: &'a ValueJournal,
    progress: InstallProgressGuard<'a>,
    receipt: RepairReceipt,
    rollback: Option<sled::Batch>,
}

impl<'a, F: Fn(&str) -> bool> PreparedSnapshotInstall<'a, F> {
    #[cfg(test)]
    pub(crate) fn install(self) -> CacheResult<RepairReceipt> {
        self.recheck_root()?;
        self.fence()?.write_rows()?.publish()?.finish()
    }

    /// Re-read all staged bytes while holding the receiver lock, outside Raft.
    pub(crate) fn recheck_root(&self) -> CacheResult<()> {
        if !self.state.installed {
            self.journal.verify_snapshot_root(&self.state.manifest)?;
        }
        Ok(())
    }

    /// Call after admission under Raft, with the receiver and storage locks held.
    pub(crate) fn fence(self) -> CacheResult<FencedInstall<'a, F>> {
        if self.journal.received_cursor()?.as_ref() != Some(&self.state) {
            return Err(repair_error("snapshot cursor changed after preparation"));
        }
        let partition = self.state.manifest.plan.partition;
        let progress = self.journal.install_tracker().begin(partition);
        if !self.state.installed {
            self.journal.fence_partition(partition)?;
        }
        Ok(FencedInstall {
            prepared: self,
            progress,
        })
    }
}

impl<'a, F: Fn(&str) -> bool> FencedInstall<'a, F> {
    pub(crate) fn write_rows(self) -> CacheResult<WrittenInstall<'a>> {
        self.write_rows_mode(true)
    }

    fn write_rows_mode(self, batched: bool) -> CacheResult<WrittenInstall<'a>> {
        let PreparedSnapshotInstall {
            journal,
            state,
            admits_key,
        } = self.prepared;
        let partition = state.manifest.plan.partition;
        let mut receipt = state.clone();
        let batches = if state.installed {
            if !journal.load(partition)?.covers(state.applied) {
                return Err(repair_error(
                    "installed snapshot is missing from the recipient journal",
                ));
            }
            None
        } else {
            #[cfg(test)]
            journal.install_checkpoint(InstallCheckpoint::FenceInserted)?;
            // Rows may only change after the sentinel is durable.
            journal.sync_disk()?;
            #[cfg(test)]
            journal.install_checkpoint(InstallCheckpoint::FenceDurable)?;
            self.progress.phase(InstallPhase::WritingRows);
            let (meta, row_bytes) =
                journal.install_snapshot(&state.manifest, &admits_key, batched)?;
            receipt.installed = true;
            receipt.applied = state.manifest.plan.required;
            let mut publication = sled::Batch::default();
            publication.insert(
                meta_key(partition).as_slice(),
                serde_json::to_vec(&meta).map_err(storage_error)?,
            );
            stage_snapshot_budget(&mut publication, partition, meta.visible, row_bytes)?;
            publication.insert(
                TRANSFER_KEY,
                serde_json::to_vec(&receipt).map_err(storage_error)?,
            );
            let mut rollback = sled::Batch::default();
            rollback.insert(meta_key(partition).as_slice(), INSTALLING);
            let budget_key = snapshot_budget_key(partition);
            match journal.get(budget_key).map_err(storage_error)? {
                Some(budget) => rollback.insert(budget_key.as_slice(), budget),
                None => rollback.remove(budget_key.as_slice()),
            }
            rollback.insert(
                TRANSFER_KEY,
                serde_json::to_vec(&state).map_err(storage_error)?,
            );
            Some((publication, rollback))
        };
        self.progress.phase(InstallPhase::AwaitingPublication);
        Ok(WrittenInstall {
            journal,
            progress: self.progress,
            previous: state,
            receipt,
            batches,
        })
    }
}

impl<'a> WrittenInstall<'a> {
    /// The caller rechecks Raft authority while holding both local locks.
    pub(crate) fn publish(self) -> CacheResult<PublishedInstall<'a>> {
        if self.journal.received_cursor()?.as_ref() != Some(&self.previous) {
            return Err(repair_error("snapshot cursor changed before publication"));
        }
        let partition = self.receipt.manifest.plan.partition;
        let mut published = PublishedInstall {
            journal: self.journal,
            progress: self.progress,
            receipt: self.receipt,
            rollback: None,
        };
        if let Some((publication, rollback)) = self.batches {
            self.journal
                .install_tracker()
                .set_publication_pending(partition, true, false);
            published.rollback = Some(rollback);
            self.journal
                .apply_batch(publication)
                .map_err(storage_error)?;
        }
        Ok(published)
    }
}

impl PublishedInstall<'_> {
    pub(crate) fn finish(mut self) -> CacheResult<RepairReceipt> {
        self.progress.phase(InstallPhase::SyncingPublication);
        #[cfg(test)]
        if self.rollback.is_some() {
            self.journal
                .install_checkpoint(InstallCheckpoint::Published)?;
        }
        self.journal.sync_disk()?;
        self.rollback = None;
        self.journal.install_tracker().set_publication_pending(
            self.receipt.manifest.plan.partition,
            false,
            true,
        );
        self.progress.phase(InstallPhase::CleaningChunks);
        #[cfg(test)]
        self.journal
            .install_checkpoint(InstallCheckpoint::PublicationDurable)?;
        // A prior attempt can have flushed publication and lost its reply or
        // failed cleanup. Retry removal even for an already-installed receipt.
        self.journal.remove_received_chunks()?;
        Ok(self.receipt.clone())
    }
}

impl Drop for PublishedInstall<'_> {
    fn drop(&mut self) {
        if let Some(rollback) = self.rollback.take() {
            let partition = self.receipt.manifest.plan.partition;
            // Until this atomic re-fence succeeds, both data and receipts
            // remain denied in-process. Reopen may see either coherent batch.
            match self.journal.apply_batch(rollback) {
                Ok(()) => self
                    .journal
                    .install_tracker()
                    .set_publication_pending(partition, false, false),
                Err(error) => eprintln!(
                    "snapshot publication rollback failed for partition {}: {error}",
                    partition.value()
                ),
            }
        }
    }
}

struct InstallBatches<'a> {
    journal: &'a ValueJournal,
    batch: sled::Batch,
    rows: usize,
    bytes: usize,
    limit_rows: usize,
}

impl<'a> InstallBatches<'a> {
    fn new(journal: &'a ValueJournal, limit_rows: usize) -> Self {
        Self {
            journal,
            batch: sled::Batch::default(),
            rows: 0,
            bytes: 0,
            limit_rows,
        }
    }

    fn add(&mut self, key: impl Into<sled::IVec>, value: Option<Vec<u8>>) -> CacheResult<()> {
        let key = key.into();
        let bytes = checked_install_bytes(key.len(), value.as_ref().map_or(0, Vec::len))?;
        if self.rows == self.limit_rows || self.bytes + bytes > INSTALL_BATCH_BYTES {
            self.write()?;
        }
        match value {
            Some(value) => self.batch.insert(key, value),
            None => self.batch.remove(key),
        }
        self.rows += 1;
        self.bytes += bytes;
        Ok(())
    }

    fn write(&mut self) -> CacheResult<()> {
        if self.rows != 0 {
            self.journal
                .apply_batch(std::mem::take(&mut self.batch))
                .map_err(storage_error)?;
            self.rows = 0;
            self.bytes = 0;
        }
        Ok(())
    }
}

fn checked_install_bytes(key: usize, value: usize) -> CacheResult<usize> {
    key.checked_add(value)
        .filter(|&bytes| bytes <= INSTALL_BATCH_BYTES)
        .ok_or_else(|| repair_error("snapshot row exceeds the install batch bound"))
}

impl ValueJournal {
    fn fence_partition(&self, partition: PartitionId) -> CacheResult<()> {
        let tracker = self.install_tracker();
        let mut state = tracker.state.lock().expect("snapshot install tracker");
        self.insert(meta_key(partition), INSTALLING)
            .map_err(storage_error)?;
        state
            .fenced_since
            .entry(partition.value())
            .or_insert_with(Instant::now);
        tracker
            .publication_generation
            .fetch_add(1, Ordering::Release);
        Ok(())
    }

    #[cfg(test)]
    pub(crate) fn before_snapshot_publication_flush(
        &self,
        hook: impl FnOnce() -> CacheResult<()> + Send + 'static,
    ) {
        self.before_install_checkpoint(InstallCheckpoint::Published, hook);
    }

    pub(crate) fn install_observation(&self) -> InstallObservation {
        self.scan_install_observation(
            #[cfg(test)]
            || {},
        )
        .unwrap_or(InstallObservation::ScanFailed)
    }

    fn scan_install_observation(
        &self,
        #[cfg(test)] at_cut: impl FnOnce(),
    ) -> CacheResult<InstallObservation> {
        // Only inspect raw metadata once and decode the small receiver cursor.
        let generation = self.install_tracker().publication_generation();
        let mut fenced = BTreeSet::new();
        for pair in self.0.scan_prefix(b"m") {
            let (key, value) = pair.map_err(storage_error)?;
            let id: [u8; 4] = key[1..].try_into().map_err(storage_error)?;
            if value.as_ref() == INSTALLING {
                fenced.insert(PartitionId::new(u32::from_be_bytes(id)));
            }
        }
        let cursor = self.received_cursor()?;
        #[cfg(test)]
        at_cut();
        let mut state = self
            .install_tracker()
            .state
            .lock()
            .expect("snapshot install tracker");
        if generation != self.install_tracker().publication_generation() {
            return Err(repair_error("snapshot install changed during observation"));
        }
        fenced.extend(state.pending_publications.iter().copied());
        state
            .fenced_since
            .retain(|id, _| fenced.contains(&PartitionId::new(*id)));
        let fenced_count = fenced.len();
        let mut oldest = None;
        let mut details = Vec::new();
        for partition in fenced {
            let id = partition.value();
            let first_seen = *state.fenced_since.entry(id).or_insert_with(Instant::now);
            oldest = Some(oldest.map_or(first_seen, |prior: Instant| prior.min(first_seen)));
            if details.len() < MAX_INSTALL_DETAILS {
                let cursor = cursor
                    .as_ref()
                    .filter(|cursor| cursor.manifest.plan.partition == partition);
                details.push(FencedInstallObservation {
                    partition: id,
                    first_seen,
                    epoch: cursor.map(|cursor| cursor.manifest.plan.old_epoch.value()),
                    staged_chunks: cursor.map(|cursor| cursor.next),
                    total_chunks: cursor.map(|cursor| cursor.manifest.chunks()),
                });
            }
        }
        Ok(InstallObservation::Observed {
            fenced_count,
            oldest,
            active: state.active.clone(),
            details,
        })
    }

    #[cfg(test)]
    fn before_install_checkpoint(
        &self,
        checkpoint: InstallCheckpoint,
        hook: impl FnOnce() -> CacheResult<()> + Send + 'static,
    ) {
        let mut pending = self.install_tracker().checkpoint.lock().unwrap();
        assert!(pending.replace((checkpoint, Box::new(hook))).is_none());
    }

    #[cfg(test)]
    fn install_checkpoint(&self, checkpoint: InstallCheckpoint) -> CacheResult<()> {
        let hook = {
            let mut pending = self.install_tracker().checkpoint.lock().unwrap();
            pending
                .as_ref()
                .is_some_and(|(next, _)| *next == checkpoint)
                .then(|| pending.take().unwrap().1)
        };
        if let Some(hook) = hook {
            hook()?;
        }
        Ok(())
    }

    #[cfg(test)]
    pub(crate) fn export_image(
        &self,
        partition: PartitionId,
        required: Option<PartitionValuePrefix>,
    ) -> CacheResult<Vec<u8>> {
        let mut bytes = Vec::new();
        self.write_image(partition, required, &mut bytes, |_| true)?;
        Ok(bytes)
    }

    /// Hash the canonical JSON incrementally, exactly as capture serializes it.
    pub(crate) fn audit_image(
        &self,
        required: PartitionValuePrefix,
        admits_key: impl Fn(&str) -> bool,
    ) -> CacheResult<([u8; 32], usize, usize)> {
        let mut writer = HashWriter(Sha256::new());
        let (rows, outcomes) =
            self.write_image(required.partition, Some(required), &mut writer, admits_key)?;
        Ok((writer.0.finalize().into(), rows, outcomes))
    }

    /// Call while holding the source storage lane. The canonical image stays
    /// stable when the same certified pending mutation is materialized.
    pub(super) fn write_image(
        &self,
        partition: PartitionId,
        required: Option<PartitionValuePrefix>,
        output: impl Write,
        admits_key: impl Fn(&str) -> bool,
    ) -> CacheResult<(usize, usize)> {
        #[cfg(feature = "od7-read-trace")]
        let _timing = ValueStoreTimer::start("read_rows");
        if self.install_tracker().publication_unconfirmed(partition) {
            return Err(repair_error("snapshot publication is not durable"));
        }
        let stored = self.get(meta_key(partition)).map_err(storage_error)?;
        if stored
            .as_ref()
            .is_some_and(|bytes| bytes.len() > MAX_IMAGE_META_BYTES + MAX_IMAGE_ROW_BYTES)
        {
            return Err(repair_error("partition metadata exceeds the buffer bound"));
        }
        let mut meta: PartitionJournal = stored
            .map(|bytes| serde_json::from_slice(&bytes).map_err(storage_error))
            .transpose()?
            .unwrap_or_default();
        if !meta.covers(required) {
            return Err(repair_error("owner lacks the certified prefix"));
        }
        let materialized = meta
            .materialize_pending(required)
            .filter(|row| !row.outcome_only);
        meta.pending = None;
        let encoded = serde_json::to_vec(&meta).map_err(storage_error)?;
        if encoded.len() > MAX_IMAGE_META_BYTES {
            return Err(repair_error(
                "partition metadata exceeds the snapshot bound",
            ));
        }
        validate_meta(&meta, partition, required)?;
        let mut output = BoundedWriter::new(output, MAX_IMAGE_BYTES);
        output.write_all(META_OPEN).map_err(storage_error)?;
        output.write_all(&encoded).map_err(storage_error)?;
        output.write_all(ROWS_OPEN).map_err(storage_error)?;
        drop(encoded);

        let records = record_key(partition, "");
        let mut materialized = materialized.map(|row| ImageRow {
            value: JournalRecord::V2(JournalRecordV2::from_mutation(&row)),
            key: row.key,
        });
        let mut count = 0;
        let mut emit = |image: ImageRow| -> CacheResult<()> {
            if !admits_key(&image.key) {
                return Err(repair_error("invalid snapshot key scope"));
            }
            let mut row = BoundedWriter::new(Vec::new(), MAX_IMAGE_ROW_BYTES);
            serde_json::to_writer(&mut row, &image).map_err(storage_error)?;
            image.value.into_entry(partition, required)?;
            if count != 0 {
                output.write_all(b",").map_err(storage_error)?;
            }
            output.write_all(&row.inner).map_err(storage_error)?;
            count += 1;
            Ok(())
        };
        for pair in self.0.scan_prefix(&records) {
            let (key, value) = pair.map_err(storage_error)?;
            let key = std::str::from_utf8(&key[records.len()..]).map_err(storage_error)?;
            if materialized
                .as_ref()
                .is_some_and(|row| row.key.as_str() <= key)
            {
                let pending = materialized.take().unwrap();
                let replaces = pending.key == key;
                emit(pending)?;
                if replaces {
                    continue;
                }
            }
            if value.len() > MAX_IMAGE_ROW_BYTES {
                return Err(repair_error("stored row exceeds the snapshot buffer bound"));
            }
            emit(ImageRow {
                key: key.to_owned(),
                value: serde_json::from_slice(&value).map_err(storage_error)?,
            })?;
        }
        if let Some(pending) = materialized {
            emit(pending)?;
        }
        output.write_all(b"]}").map_err(storage_error)?;
        Ok((count, meta.retained_decision_count()))
    }

    #[cfg(test)]
    fn receive_image(
        &self,
        request: RepairRequest,
        admits_key: impl Fn(&str) -> bool,
    ) -> CacheResult<RepairReceipt> {
        if matches!(request.step, RepairStep::Install) {
            self.prepare_snapshot_install(&request.manifest, admits_key)?
                .install()
        } else {
            self.receive_admitted_image(request, admits_key, |_| false)
        }
    }

    /// Validate the complete staged image without writing to the journal. Keep
    /// the staging lock from preparation until the installation attempt ends.
    pub(crate) fn prepare_snapshot_install<F: Fn(&str) -> bool>(
        &self,
        manifest: &RepairManifest,
        admits_key: F,
    ) -> CacheResult<PreparedSnapshotInstall<'_, F>> {
        if !manifest.is_bounded() {
            return Err(repair_error("invalid snapshot size"));
        }
        let state = self
            .received_cursor()?
            .filter(|prior| prior.manifest == *manifest)
            .ok_or_else(|| repair_error("conflicting or missing staged manifest"))?;
        if state.next != manifest.chunks() {
            return Err(repair_error("snapshot is incomplete"));
        }
        if !state.installed {
            self.verify_snapshot_root(manifest)?;
            let partition = manifest.plan.partition;
            self.scan_snapshot(manifest, &admits_key, |key, record, expiry| {
                checked_install_bytes(record_key(partition, &key).len(), record.len())?;
                if let Some(expiry) = expiry {
                    checked_install_bytes(
                        expiry_key(partition, &key).len(),
                        serde_json::to_vec(&expiry).map_err(storage_error)?.len(),
                    )?;
                }
                Ok(())
            })?;
        }
        Ok(PreparedSnapshotInstall {
            journal: self,
            state,
            admits_key,
        })
    }

    #[cfg(test)]
    pub(crate) fn receive_admitted_image(
        &self,
        request: RepairRequest,
        admits_key: impl Fn(&str) -> bool,
        outside_placement: impl FnOnce(PartitionId) -> bool,
    ) -> CacheResult<RepairReceipt> {
        self.install_received_step(
            &request.manifest,
            request.step,
            admits_key,
            outside_placement,
        )?
        .finish()
    }

    /// Keep the staging lock through the flush. Delta and seal also require
    /// the partition lock and an applied placement.
    pub(crate) fn install_received_step(
        &self,
        manifest: &RepairManifest,
        step: RepairStep,
        admits_key: impl Fn(&str) -> bool,
        outside_placement: impl FnOnce(PartitionId) -> bool,
    ) -> CacheResult<PendingRepairReceipt<'_>> {
        if !manifest.is_bounded() {
            return Err(repair_error("invalid snapshot size"));
        }
        let previous = self.received_cursor()?;
        let mut batch = sled::Batch::default();
        let mut clear_chunks = false;
        let mut state = match previous {
            Some(prior) if prior.manifest == *manifest => prior,
            prior
                if matches!(step, RepairStep::Status)
                    && prior
                        .as_ref()
                        .is_none_or(|prior| supersedes(prior, manifest)) =>
            {
                if let Some(prior) = prior {
                    let old_partition = prior.manifest.plan.partition;
                    if old_partition != manifest.plan.partition
                        && self
                            .get(meta_key(old_partition))
                            .map_err(storage_error)?
                            .as_deref()
                            == Some(INSTALLING)
                        && (prior.installed
                            || prior.manifest.plan.old_epoch >= manifest.plan.old_epoch
                            || prior.manifest.scope != manifest.scope
                            || !outside_placement(old_partition))
                    {
                        return Err(repair_error(
                            "interrupted snapshot install must be recovered first",
                        ));
                    }
                }
                // Replacing staging leaves any previous partition fenced until
                // a validated image is installed there.
                clear_chunks = true;
                RepairReceipt {
                    manifest: manifest.clone(),
                    next: 0,
                    installed: false,
                    applied: None,
                }
            }
            _ => return Err(repair_error("conflicting or missing staged manifest")),
        };
        if state.installed
            && self
                .install_tracker()
                .publication_unconfirmed(state.manifest.plan.partition)
        {
            return Err(repair_error("snapshot publication is not durable"));
        }
        match step {
            RepairStep::Status => {
                clear_chunks |= state.installed || state.next == 0;
            }
            RepairStep::Chunk {
                index,
                digest,
                bytes,
            } => {
                if state.installed
                    || index > state.next
                    || state.manifest.chunk_len(index) != Some(bytes.len())
                    || bytes_digest(&bytes) != digest
                {
                    return Err(repair_error("chunk does not match the manifest or cursor"));
                }
                let key = chunk_key(index);
                if index == state.next {
                    batch.insert(&key, bytes);
                    state.next += 1;
                } else if self.get(key).map_err(storage_error)?.as_deref() != Some(bytes.as_slice())
                {
                    return Err(repair_error("conflicting duplicate chunk"));
                }
            }
            RepairStep::Install => {
                return Err(repair_error("snapshot install must be prepared"));
            }
            RepairStep::Delta { mutation } => {
                let plan = &state.manifest.plan;
                let next = mutation.certificate();
                if !state.installed
                    || next.partition != plan.partition
                    || next.epoch != plan.old_epoch
                    || mutation.owner != plan.owner
                    || !admits_key(&mutation.key)
                    || next.version.saturating_sub(version(plan.required)) > MAX_DELTA_ROWS
                {
                    return Err(repair_error("delta is outside the installed transfer"));
                }
                if state.applied != Some(next) {
                    if !consecutive(state.applied, next) {
                        return Err(repair_error("delta does not extend the recipient cursor"));
                    }
                    let prior = state.applied;
                    state.applied = Some(next);
                    batch.insert(
                        TRANSFER_KEY,
                        serde_json::to_vec(&state).map_err(storage_error)?,
                    );
                    let InstallResult::Pending(pending) =
                        self.install_with_batch(prior, *mutation, false, batch)?
                    else {
                        return Err(repair_error("recipient journal refused the next delta"));
                    };
                    return Ok(PendingRepairReceipt {
                        receipt: state,
                        pending,
                        clear_chunks: false,
                        #[cfg(feature = "od7-read-trace")]
                        delta: Some(next),
                    });
                }
                if !self.load(plan.partition)?.covers(Some(next)) {
                    return Err(repair_error(
                        "duplicate delta is missing from the recipient journal",
                    ));
                }
            }
            RepairStep::Seal { prefix } => {
                if !state.installed
                    || state.applied != prefix
                    || !self.load(state.manifest.plan.partition)?.covers(prefix)
                {
                    return Err(repair_error("recipient has not reached the final prefix"));
                }
            }
        }
        batch.insert(
            TRANSFER_KEY,
            serde_json::to_vec(&state).map_err(storage_error)?,
        );
        self.apply_batch(batch).map_err(storage_error)?;
        Ok(PendingRepairReceipt {
            receipt: state,
            pending: PendingFlush { journal: self },
            clear_chunks,
            #[cfg(feature = "od7-read-trace")]
            delta: None,
        })
    }

    fn received_cursor(&self) -> CacheResult<Option<RepairReceipt>> {
        let mut previous = self
            .get(TRANSFER_KEY)
            .map_err(storage_error)?
            .map(|bytes| serde_json::from_slice::<RepairReceipt>(&bytes).map_err(storage_error))
            .transpose()?;
        if let Some(prior) = previous.as_mut().filter(|prior| prior.installed) {
            // Snapshot-only receipts have no separate delta cursor.
            prior.applied = prior.applied.or(prior.manifest.plan.required);
        }
        if previous.as_ref().is_some_and(|prior| {
            !prior.manifest.is_bounded()
                || prior.next > prior.manifest.chunks()
                || (prior.installed && prior.next != prior.manifest.chunks())
                || (prior.installed
                    && !is_prefix_at_most(prior.manifest.plan.required, prior.applied))
                || (!prior.installed && prior.applied.is_some())
        }) {
            return Err(repair_error("invalid persisted transfer cursor"));
        }
        Ok(previous)
    }

    fn verify_snapshot_root(&self, manifest: &RepairManifest) -> CacheResult<()> {
        #[cfg(feature = "od7-read-trace")]
        let _timing = ValueStoreTimer::start("verify_snapshot");
        let mut digest = Sha256::new();
        for index in 0..manifest.chunks() {
            digest.update(self.received_chunk(manifest, index)?);
        }
        if <[u8; 32]>::from(digest.finalize()) != manifest.plan.snapshot_digest {
            return Err(repair_error("snapshot root checksum mismatch"));
        }
        Ok(())
    }

    fn install_snapshot(
        &self,
        manifest: &RepairManifest,
        admits_key: &impl Fn(&str) -> bool,
        batched: bool,
    ) -> CacheResult<(PartitionJournal, usize)> {
        #[cfg(feature = "od7-read-trace")]
        let _timing = ValueStoreTimer::start("install");
        let partition = manifest.plan.partition;
        let mut batches = InstallBatches::new(self, if batched { INSTALL_BATCH_ROWS } else { 1 });
        for prefix in [
            record_key(partition, ""),
            expiry_key(partition, ""),
            event_prefix(partition).to_vec(),
        ] {
            for key in self.0.scan_prefix(prefix).keys() {
                batches.add(key.map_err(storage_error)?, None)?;
            }
        }
        batches.write()?;
        #[cfg(test)]
        self.install_checkpoint(InstallCheckpoint::OldRowsRemoved)?;
        let image = self.scan_snapshot(manifest, admits_key, |key, record, expiry| {
            if let Some(expiry) = expiry {
                batches.add(
                    expiry_key(partition, &key),
                    Some(serde_json::to_vec(&expiry).map_err(storage_error)?),
                )?;
            }
            batches.add(record_key(partition, &key), Some(record))?;
            #[cfg(test)]
            if self.has_flush_hook() {
                // Preserve the existing first-row pause/fault for replay tests.
                batches.write()?;
                PendingFlush { journal: self }.flush()?;
            }
            Ok(())
        })?;
        batches.write()?;
        #[cfg(test)]
        self.install_checkpoint(InstallCheckpoint::RowsWritten)?;
        self.sync_disk()?;
        #[cfg(test)]
        self.install_checkpoint(InstallCheckpoint::RowsDurable)?;
        Ok(image)
    }

    fn received_chunk(&self, manifest: &RepairManifest, index: u32) -> CacheResult<sled::IVec> {
        let chunk = self
            .get(chunk_key(index))
            .map_err(storage_error)?
            .ok_or_else(|| repair_error("a verified chunk is missing"))?;
        if manifest.chunk_len(index) != Some(chunk.len()) {
            return Err(repair_error("stored chunk has the wrong size"));
        }
        Ok(chunk)
    }

    fn scan_snapshot(
        &self,
        manifest: &RepairManifest,
        admits_key: &impl Fn(&str) -> bool,
        mut on_row: impl FnMut(String, Vec<u8>, Option<ExpiryCandidate>) -> CacheResult<()>,
    ) -> CacheResult<(PartitionJournal, usize)> {
        #[cfg(feature = "od7-read-trace")]
        let _timing = ValueStoreTimer::start("read_rows");
        let mut input = ChunkReader {
            journal: self,
            manifest,
            next: 0,
            chunk: std::io::Cursor::new(sled::IVec::from(&[][..])),
        };
        let partition = manifest.plan.partition;
        let required = manifest.plan.required;
        expect(&mut input, META_OPEN)?;
        let meta = read_object(&mut input, MAX_IMAGE_META_BYTES)?;
        let meta: PartitionJournal = serde_json::from_slice(&meta).map_err(storage_error)?;
        validate_meta(&meta, partition, required)?;
        expect(&mut input, ROWS_OPEN)?;
        let mut prior = None;
        let mut row_bytes = 0;
        if input.fill_buf().map_err(storage_error)?.first() == Some(&b'{') {
            loop {
                let bytes = read_object(&mut input, MAX_IMAGE_ROW_BYTES)?;
                let ImageRow { key, value } =
                    serde_json::from_slice(&bytes).map_err(storage_error)?;
                if prior.as_ref().is_some_and(|previous| previous >= &key)
                    || !admits_key(&key)
                    || required.is_none()
                {
                    return Err(repair_error("invalid snapshot key order or scope"));
                }
                let record = serde_json::to_vec(&value).map_err(storage_error)?;
                row_bytes += row_encoded_len(&key, record.len())?;
                let entry = value.into_entry(partition, required)?;
                let expiry = entry.expires_not_before_ms.map(|deadline| ExpiryCandidate {
                    partition,
                    key: key.clone(),
                    version: entry.record.version,
                    deadline,
                });
                on_row(key.clone(), record, expiry)?;
                prior = Some(key);
                if input.fill_buf().map_err(storage_error)?.first() != Some(&b',') {
                    break;
                }
                input.consume(1);
            }
        }
        expect(&mut input, b"]}")?;
        if !input.fill_buf().map_err(storage_error)?.is_empty() {
            return Err(repair_error("trailing bytes in staged snapshot"));
        }
        Ok((meta, row_bytes))
    }

    fn remove_received_chunks(&self) -> CacheResult<()> {
        let mut batches = InstallBatches::new(self, INSTALL_BATCH_ROWS);
        let mut removed = false;
        for key in self.0.scan_prefix(b"x").keys() {
            batches.add(key.map_err(storage_error)?, None)?;
            removed = true;
        }
        if removed {
            batches.write()?;
            #[cfg(test)]
            self.install_checkpoint(InstallCheckpoint::ChunksRemoved)?;
            self.sync_disk()?;
        }
        Ok(())
    }
}

fn validate_meta(
    meta: &PartitionJournal,
    partition: PartitionId,
    required: Option<PartitionValuePrefix>,
) -> CacheResult<()> {
    if meta.pending.is_some()
        || meta.visible != required
        || !meta.decision_bounds_hold()
        || meta
            .visible
            .is_some_and(|prefix| prefix.partition != partition)
        || (meta.visible.is_none() && !meta.outcomes.is_empty())
    {
        return Err(repair_error(
            "image does not cover the required partition prefix",
        ));
    }
    Ok(())
}

struct ChunkReader<'a> {
    journal: &'a ValueJournal,
    manifest: &'a RepairManifest,
    next: u32,
    chunk: std::io::Cursor<sled::IVec>,
}

impl Read for ChunkReader<'_> {
    fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
        let size = self.fill_buf()?.read(buf)?;
        self.consume(size);
        Ok(size)
    }
}

impl BufRead for ChunkReader<'_> {
    fn fill_buf(&mut self) -> std::io::Result<&[u8]> {
        if self.chunk.position() == self.chunk.get_ref().len() as u64
            && self.next < self.manifest.chunks()
        {
            let bytes = self
                .journal
                .received_chunk(self.manifest, self.next)
                .map_err(|error| std::io::Error::other(error.to_string()))?;
            self.next += 1;
            self.chunk = std::io::Cursor::new(bytes);
        }
        self.chunk.fill_buf()
    }

    fn consume(&mut self, amount: usize) {
        self.chunk.consume(amount);
    }
}

fn expect(input: &mut impl Read, expected: &[u8]) -> CacheResult<()> {
    let mut bytes = vec![0; expected.len()];
    input.read_exact(&mut bytes).map_err(storage_error)?;
    if bytes != expected {
        return Err(repair_error("invalid snapshot JSON envelope"));
    }
    Ok(())
}

/// Read exactly one bounded object. Serde validates its structure afterwards.
fn read_object(input: &mut impl Read, max_bytes: usize) -> CacheResult<Vec<u8>> {
    expect(input, b"{")?;
    let mut object = vec![b'{'];
    let mut depth = 1u32;
    let mut quoted = false;
    let mut escaped = false;
    let mut byte = [0];
    while depth != 0 && object.len() < max_bytes {
        input.read_exact(&mut byte).map_err(storage_error)?;
        let [value] = byte;
        object.push(value);
        if quoted {
            if escaped {
                escaped = false;
            } else if value == b'\\' {
                escaped = true;
            } else if value == b'"' {
                quoted = false;
            }
        } else {
            match value {
                b'"' => quoted = true,
                b'{' => depth += 1,
                b'}' => depth -= 1,
                _ => {}
            }
        }
    }
    if depth != 0 {
        return Err(repair_error("snapshot object exceeds its buffer bound"));
    }
    Ok(object)
}

struct HashWriter(Sha256);

impl Write for HashWriter {
    fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
        self.0.update(bytes);
        Ok(bytes.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

struct BoundedWriter<W> {
    inner: W,
    remaining: usize,
}

impl<W> BoundedWriter<W> {
    fn new(inner: W, limit: usize) -> Self {
        Self {
            inner,
            remaining: limit,
        }
    }
}

impl<W: Write> Write for BoundedWriter<W> {
    fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
        if bytes.len() > self.remaining {
            return Err(std::io::Error::other("snapshot size exceeds its bound"));
        }
        let written = self.inner.write(bytes)?;
        self.remaining -= written;
        Ok(written)
    }

    fn flush(&mut self) -> std::io::Result<()> {
        self.inner.flush()
    }
}

#[derive(Serialize, Deserialize)]
struct SnapshotBudget {
    materialized: Option<PartitionValuePrefix>,
    row_bytes: usize,
}

impl ValueJournal {
    // Bind the sidecar to the exact materialized certificate. Old journals or
    // writes by an older binary have no matching entry and must be recounted.
    pub(super) fn admit_snapshot_growth(
        &self,
        partition: PartitionId,
        old_visible: Option<PartitionValuePrefix>,
        meta: &PartitionJournal,
        materialized: Option<(&Mutation, usize)>,
        mutation: &Mutation,
        batch: &mut sled::Batch,
    ) -> CacheResult<bool> {
        let saved = self
            .get(snapshot_budget_key(partition))
            .map_err(storage_error)?;
        let saved = saved
            .map(|bytes| serde_json::from_slice::<SnapshotBudget>(&bytes).map_err(storage_error))
            .transpose()?;
        let mut row_bytes = match saved {
            Some(saved) if saved.materialized == old_visible => saved.row_bytes,
            _ => self.materialized_row_bytes(partition)?,
        };
        let mut just_materialized = None;
        if let Some((previous, encoded_len)) = materialized {
            let replaced = self.stored_row_size(partition, &previous.key)?;
            let inserted = row_encoded_len(&previous.key, encoded_len)?;
            row_bytes = replace_row_size(row_bytes, replaced, inserted)?;
            just_materialized = Some((previous.key.as_str(), inserted));
        }
        let projected_rows = if mutation.outcome_only {
            row_bytes
        } else {
            let replaced = match just_materialized {
                Some((key, size)) if key == mutation.key => size,
                _ => self.stored_row_size(partition, &mutation.key)?,
            };
            replace_row_size(row_bytes, replaced, pending_row_size(mutation)?)?
        };
        let metadata_bytes = meta.projected_snapshot_meta_bytes(mutation)?;
        let envelope = META_OPEN.len() + ROWS_OPEN.len() + 2;
        if metadata_bytes > MAX_IMAGE_META_BYTES
            || projected_rows
                .saturating_add(metadata_bytes)
                .saturating_add(envelope)
                > MAX_IMAGE_BYTES
        {
            return Ok(false);
        }
        stage_snapshot_budget(batch, partition, meta.visible, row_bytes)?;
        Ok(true)
    }

    fn stored_row_size(&self, partition: PartitionId, key: &str) -> CacheResult<usize> {
        self.get(record_key(partition, key))
            .map_err(storage_error)?
            .map_or(Ok(0), |value| row_encoded_len(key, value.len()))
    }

    fn materialized_row_bytes(&self, partition: PartitionId) -> CacheResult<usize> {
        #[cfg(feature = "od7-read-trace")]
        let _timing = ValueStoreTimer::start("read_rows");
        let records = record_key(partition, "");
        let mut size = 0usize;
        for pair in self.0.scan_prefix(&records) {
            let (key, value) = pair.map_err(storage_error)?;
            let key = std::str::from_utf8(&key[records.len()..]).map_err(storage_error)?;
            size = size
                .checked_add(row_encoded_len(key, value.len())?)
                .ok_or_else(|| repair_error("snapshot row accounting overflow"))?;
        }
        Ok(size)
    }
}

fn row_encoded_len(key: &str, record_bytes: usize) -> CacheResult<usize> {
    // Includes {"key":KEY,"value":ROW} and one separator byte.
    let bytes = 18 + serde_json::to_vec(key).map_err(storage_error)?.len() + record_bytes;
    if bytes > MAX_IMAGE_ROW_BYTES {
        return Err(repair_error("row exceeds the snapshot buffer bound"));
    }
    Ok(bytes)
}

fn pending_row_size(mutation: &Mutation) -> CacheResult<usize> {
    // The checksummed V2 envelope adds format, checksum, digest and deadline
    // around the serialized record. The largest possible envelope is <512 bytes.
    const RECORD_ENVELOPE: usize = 512;
    let mut counter = BoundedWriter::new(std::io::sink(), MAX_IMAGE_ROW_BYTES);
    serde_json::to_writer(&mut counter, &mutation.record).map_err(storage_error)?;
    row_encoded_len(
        &mutation.key,
        MAX_IMAGE_ROW_BYTES - counter.remaining + RECORD_ENVELOPE,
    )
}

fn replace_row_size(total: usize, remove: usize, insert: usize) -> CacheResult<usize> {
    total
        .checked_sub(remove)
        .and_then(|n| n.checked_add(insert))
        .ok_or_else(|| repair_error("invalid snapshot row accounting"))
}

fn snapshot_budget_key(partition: PartitionId) -> [u8; 5] {
    let [a, b, c, d] = partition.value().to_be_bytes();
    [b'w', a, b, c, d]
}

fn stage_snapshot_budget(
    batch: &mut sled::Batch,
    partition: PartitionId,
    materialized: Option<PartitionValuePrefix>,
    row_bytes: usize,
) -> CacheResult<()> {
    let budget = SnapshotBudget {
        materialized,
        row_bytes,
    };
    batch.insert(
        snapshot_budget_key(partition).as_slice(),
        serde_json::to_vec(&budget).map_err(storage_error)?,
    );
    Ok(())
}

fn supersedes(prior: &RepairReceipt, next: &RepairManifest) -> bool {
    let old = &prior.manifest.plan;
    let new = &next.plan;
    if old.old_epoch != new.old_epoch {
        return old.old_epoch < new.old_epoch;
    }
    if old.partition != new.partition {
        return prior.installed;
    }
    old.owner == new.owner
        && old.target == new.target
        && version(old.required) < version(new.required)
        && is_prefix_at_most(prior.applied, new.required)
}

fn chunk_key(index: u32) -> [u8; 5] {
    let [a, b, c, d] = index.to_be_bytes();
    [b'x', a, b, c, d]
}

#[cfg(test)]
mod tests {
    use super::*;
    use hydracache::{ClusterGeneration, ClusterNodeId, PartitionReplicaRepair};
    use std::time::SystemTime;

    #[test]
    fn m1_snapshot_transfers_more_than_4096_committed_rows() {
        assert_large_snapshot(4097, b"v");
    }

    #[test]
    fn m1_snapshot_transfers_more_than_four_mib_before_the_row_limit() {
        assert_large_snapshot(8, &vec![255; 128 * 1024]);
    }

    fn assert_large_snapshot(rows: usize, value: &[u8]) {
        let with_retained_ids = rows > 4096;
        let directory = tempfile::tempdir().unwrap();
        let source_path = directory.path().join("source");
        let target_path = directory.path().join("target");
        let source = ValueJournal::open(&source_path).unwrap();
        let stale = ValueJournal::open(&target_path).unwrap();
        let stale_prefix = write(&stale, None, "stale", Some(b"stale".to_vec()), Some(90));
        drop(stale);

        let mut prefix = None;
        for row in 1..=rows {
            prefix = Some(write_row(
                stale_prefix.partition,
                &source,
                prefix,
                &format!("row-{row:04}"),
                Some(value.to_vec()),
                None,
                with_retained_ids && row > rows - 130,
            ));
        }
        let prefix = prefix.unwrap();
        let partition = prefix.partition;
        let old_format = legacy_json_image(&source, prefix);
        let expected = (
            bytes_digest(&old_format),
            rows,
            if with_retained_ids { 128 } else { 0 },
        );
        assert!(rows > 4096 || old_format.len() > 4 * 1024 * 1024);
        assert_eq!(source.audit_image(prefix, |_| true).unwrap(), expected);

        let described = manifest(Some(prefix), &old_format);
        let manifest = source
            .capture_source_image(described.plan.clone(), described.scope, |_| true)
            .unwrap();
        assert_eq!(manifest, described);
        drop(source);
        let source = ValueJournal::open(&source_path).unwrap();
        source.verify_capture(&manifest).unwrap();
        let target = ValueJournal::open(&target_path).unwrap();
        target
            .receive_image(request(&manifest, RepairStep::Status), |_| true)
            .unwrap();
        let checkpoint = manifest.chunks() / 2;
        for index in 0..checkpoint {
            let bytes = source.captured_chunk(&manifest, index).unwrap();
            target
                .receive_image(request(&manifest, chunk(index, &bytes)), |_| true)
                .unwrap();
        }
        assert!(target
            .receive_image(request(&manifest, RepairStep::Install), |_| true)
            .is_err());
        assert!(target.load(partition).unwrap().covers(Some(stale_prefix)));
        drop(target);

        let target = ValueJournal::open(&target_path).unwrap();
        assert_eq!(
            target
                .receive_image(request(&manifest, RepairStep::Status), |_| true)
                .unwrap()
                .next,
            checkpoint
        );
        for index in checkpoint..manifest.chunks() {
            let bytes = source.captured_chunk(&manifest, index).unwrap();
            target
                .receive_image(request(&manifest, chunk(index, &bytes)), |_| true)
                .unwrap();
        }
        let last = format!("row-{rows:04}");
        assert!(target
            .receive_image(request(&manifest, RepairStep::Install), |key| key != last)
            .is_err());
        assert!(target.load(partition).unwrap().covers(Some(stale_prefix)));
        let ack = target
            .receive_image(request(&manifest, RepairStep::Install), |_| true)
            .unwrap();
        assert!(ack.installed);
        assert_eq!(ack.applied, Some(prefix));
        drop(target);

        let target = ValueJournal::open(&target_path).unwrap();
        assert_eq!(target.audit_image(prefix, |_| true).unwrap(), expected);
        let meta = target.load(partition).unwrap();
        assert!(target
            .read_entry(partition, "stale", &meta, Some(prefix))
            .unwrap()
            .is_none());
        let installed = target
            .read_entry(partition, &last, &meta, Some(prefix))
            .unwrap()
            .unwrap();
        assert_eq!(installed.value(), Some(value));
        assert_eq!(installed.record.version, prefix.version);
        assert!(target.expiry_batch(&mut None, 90, 8).unwrap().is_empty());
        if with_retained_ids {
            let oldest_id = format!("request-{}", rows - 129);
            assert!(meta.identity_retired(Some(prefix), &oldest_id));
            assert!(meta
                .retained(Some(prefix), &format!("request-{rows}"))
                .is_some());
            let mut mutation = delta(
                &manifest,
                Some(prefix),
                "after-repair",
                Some(b"delta".to_vec()),
            );
            mutation.identity = Some("delta-id".into());
            mutation.decision = Some(CachedDecision {
                request: [8; 32],
                response: ClientResponse::Stored,
            });
            let applied = mutation.certificate();
            assert_eq!(
                source.apply(Some(prefix), mutation.clone(), true).unwrap(),
                ApplyResult::Flushed
            );
            target
                .receive_image(
                    request(
                        &manifest,
                        RepairStep::Delta {
                            mutation: Box::new(mutation),
                        },
                    ),
                    |_| true,
                )
                .unwrap();
            assert_eq!(
                target
                    .receive_image(
                        request(
                            &manifest,
                            RepairStep::Seal {
                                prefix: Some(applied)
                            }
                        ),
                        |_| true
                    )
                    .unwrap()
                    .applied,
                Some(applied)
            );
            assert_eq!(
                target.audit_image(applied, |_| true).unwrap(),
                source.audit_image(applied, |_| true).unwrap()
            );
            let loaded = target.load(partition).unwrap();
            assert!(loaded.identity_retired(Some(applied), &oldest_id));
            let mut retry = delta(
                &manifest,
                Some(applied),
                "row-0001",
                Some(b"must not apply".to_vec()),
            );
            retry.identity = Some(oldest_id);
            assert_eq!(
                target.apply(Some(applied), retry, true).unwrap(),
                ApplyResult::IdentityRetired
            );
        }
        source.finish_capture(&manifest).unwrap();
        assert!(source.captured_transfer().unwrap().is_none());
        assert!(source.captured_chunk(&manifest, 0).is_err());
    }

    fn legacy_json_image(source: &ValueJournal, prefix: PartitionValuePrefix) -> Vec<u8> {
        #[derive(Serialize)]
        struct LegacyImage {
            meta: PartitionJournal,
            rows: Vec<ImageRow>,
        }
        let partition = prefix.partition;
        let mut meta = source.load(partition).unwrap();
        let pending = meta.materialize_pending(Some(prefix)).unwrap();
        let key_prefix = record_key(partition, "");
        let mut rows: Vec<_> = source
            .0
            .scan_prefix(&key_prefix)
            .map(|pair| {
                let (key, value) = pair.unwrap();
                ImageRow {
                    key: std::str::from_utf8(&key[key_prefix.len()..])
                        .unwrap()
                        .to_owned(),
                    value: serde_json::from_slice(&value).unwrap(),
                }
            })
            .filter(|row| row.key != pending.key)
            .collect();
        let index = rows.partition_point(|row| row.key < pending.key);
        rows.insert(
            index,
            ImageRow {
                key: pending.key.clone(),
                value: JournalRecord::V2(JournalRecordV2::from_mutation(&pending)),
            },
        );
        serde_json::to_vec(&LegacyImage { meta, rows }).unwrap()
    }

    #[test]
    fn partial_snapshot_install_is_fenced_across_journal_reopen_and_replayed() {
        let directory = tempfile::tempdir().unwrap();
        let source = ValueJournal::temporary();
        let target = ValueJournal::open(directory.path()).unwrap();
        let prefix = write(&source, None, "canonical", Some(b"value".to_vec()), None);
        let image = source.export_image(prefix.partition, Some(prefix)).unwrap();
        let manifest = manifest(Some(prefix), &image);
        target
            .receive_image(request(&manifest, RepairStep::Status), |_| true)
            .unwrap();
        target
            .receive_image(request(&manifest, chunk(0, &image)), |_| true)
            .unwrap();
        target.before_next_flush(|| Err(repair_error("injected snapshot interruption")));
        assert!(target
            .receive_image(request(&manifest, RepairStep::Install), |_| true)
            .unwrap_err()
            .to_string()
            .contains("injected snapshot interruption"));
        assert!(target
            .0
            .get(record_key(prefix.partition, "canonical"))
            .unwrap()
            .is_some());
        assert_eq!(
            target
                .0
                .get(meta_key(prefix.partition))
                .unwrap()
                .unwrap()
                .as_ref(),
            INSTALLING
        );
        target.0.flush().unwrap();
        drop(target);

        let target = ValueJournal::open(directory.path()).unwrap();
        assert!(target.load(prefix.partition).is_err());
        assert!(target.audit_image(prefix, |_| true).is_err());
        assert!(target
            .receive_image(
                request(
                    &manifest,
                    RepairStep::Seal {
                        prefix: Some(prefix)
                    }
                ),
                |_| true
            )
            .is_err());
        assert!(
            target
                .receive_image(request(&manifest, RepairStep::Install), |_| true)
                .unwrap()
                .installed
        );
        assert_eq!(
            target.audit_image(prefix, |_| true).unwrap(),
            (bytes_digest(&image), 1, 1)
        );
        let meta = target.load(prefix.partition).unwrap();
        assert_eq!(
            target
                .read_entry(prefix.partition, "canonical", &meta, Some(prefix))
                .unwrap()
                .unwrap()
                .value(),
            Some(b"value".as_slice())
        );
    }

    #[test]
    fn m12_install_failure_boundaries_reopen_and_cleanup_on_retry() {
        use InstallCheckpoint::*;

        for checkpoint in [
            FenceInserted,
            FenceDurable,
            OldRowsRemoved,
            RowsWritten,
            RowsDurable,
            Published,
            PublicationDurable,
            ChunksRemoved,
        ] {
            let directory = tempfile::tempdir().unwrap();
            let source = ValueJournal::temporary();
            let target = ValueJournal::open(directory.path()).unwrap();
            let first = write(&target, None, "old", Some(b"previous".to_vec()), Some(90));
            let previous = write(&target, Some(first), "old-tail", Some(vec![1]), None);
            assert!(target
                .0
                .contains_key(record_key(previous.partition, "old"))
                .unwrap());
            assert!(target
                .0
                .contains_key(expiry_key(previous.partition, "old"))
                .unwrap());
            let prefix = write(&source, None, "new", Some(b"incoming".to_vec()), Some(120));
            let partition = prefix.partition;
            let image = source.export_image(partition, Some(prefix)).unwrap();
            let manifest = manifest(Some(prefix), &image);
            target
                .receive_image(request(&manifest, RepairStep::Status), |_| true)
                .unwrap();
            target
                .receive_image(request(&manifest, chunk(0, &image)), |_| true)
                .unwrap();
            target.before_install_checkpoint(checkpoint, || {
                Err(repair_error("checkpoint storage failure"))
            });
            let error = target
                .receive_image(request(&manifest, RepairStep::Install), |_| true)
                .unwrap_err();
            assert!(
                error.to_string().contains("checkpoint storage failure"),
                "{checkpoint:?}: {error}"
            );
            let durable_publication = matches!(checkpoint, PublicationDurable | ChunksRemoved);
            assert_eq!(
                target.received_cursor().unwrap().unwrap().installed,
                durable_publication,
                "{checkpoint:?}"
            );
            if durable_publication {
                assert_eq!(target.export_image(partition, Some(prefix)).unwrap(), image);
            } else {
                assert!(target.load(partition).is_err(), "{checkpoint:?}");
                assert!(
                    target.audit_image(prefix, |_| true).is_err(),
                    "{checkpoint:?}"
                );
                assert!(target
                    .receive_image(
                        request(
                            &manifest,
                            RepairStep::Seal {
                                prefix: Some(prefix)
                            }
                        ),
                        |_| true
                    )
                    .is_err());
                assert_eq!(
                    target.0.get(chunk_key(0)).unwrap().unwrap().as_ref(),
                    image.as_slice()
                );
            }
            if checkpoint == FenceInserted {
                // Insertion alone must never delete prior rows or TTL keys.
                assert!(target
                    .0
                    .contains_key(record_key(previous.partition, "old"))
                    .unwrap());
                assert!(target
                    .0
                    .contains_key(expiry_key(previous.partition, "old"))
                    .unwrap());
            }
            drop(target);

            let target = ValueJournal::open(directory.path()).unwrap();
            let cursor = target.received_cursor().unwrap().unwrap();
            if cursor.installed {
                assert_eq!(cursor.applied, Some(prefix));
                assert_eq!(target.export_image(partition, Some(prefix)).unwrap(), image);
            } else {
                // Before the marker's first flush, an actual crash can leave
                // the whole old image. Later failures keep the partition fenced.
                if checkpoint != FenceInserted || target.load(partition).is_err() {
                    assert!(target.load(partition).is_err(), "{checkpoint:?}");
                } else {
                    assert!(target.load(partition).unwrap().covers(Some(previous)));
                }
            }
            let ack = target
                .receive_image(request(&manifest, RepairStep::Install), |_| true)
                .unwrap();
            assert_eq!(ack.applied, Some(prefix));
            assert!(ack.installed);
            assert_eq!(target.export_image(partition, Some(prefix)).unwrap(), image);
            assert!(!target.0.contains_key(expiry_key(partition, "old")).unwrap());
            assert!(target.0.contains_key(expiry_key(partition, "new")).unwrap());
            assert!(target.0.scan_prefix(b"x").next().is_none());
        }
    }

    #[test]
    fn m12_live_publication_is_fenced_until_final_flush() {
        let target = ValueJournal::temporary();
        let source = ValueJournal::temporary();
        let first = write(&source, None, "materialized", Some(vec![1]), Some(120));
        let prefix = write(&source, Some(first), "pending", Some(vec![2]), Some(120));
        assert!(source
            .0
            .contains_key(expiry_key(prefix.partition, "materialized"))
            .unwrap());
        assert!(!source
            .0
            .contains_key(expiry_key(prefix.partition, "pending"))
            .unwrap());
        let image = source.export_image(prefix.partition, Some(prefix)).unwrap();
        let manifest = manifest(Some(prefix), &image);
        target
            .receive_image(request(&manifest, RepairStep::Status), |_| true)
            .unwrap();
        target
            .receive_image(request(&manifest, chunk(0, &image)), |_| true)
            .unwrap();
        let prepared = target
            .prepare_snapshot_install(&manifest, |_| true)
            .unwrap();
        prepared.recheck_root().unwrap();
        let published = prepared
            .fence()
            .unwrap()
            .write_rows()
            .unwrap()
            .publish()
            .unwrap();
        assert!(target.received_cursor().unwrap().unwrap().installed);
        assert!(target.load(prefix.partition).is_err());
        assert!(target.view(prefix.partition).is_err());
        assert!(target.audit_image(prefix, |_| true).is_err());
        assert!(target.expiry_batch(&mut None, 120, 32).unwrap().is_empty());
        assert!(matches!(
            target.install_observation(),
            InstallObservation::Observed {
                fenced_count: 1,
                active: Some(_),
                ..
            }
        ));
        assert!(published.finish().unwrap().installed);
        let expiry_keys = target
            .expiry_batch(&mut None, 120, 32)
            .unwrap()
            .into_iter()
            .map(|candidate| candidate.key)
            .collect::<BTreeSet<_>>();
        assert_eq!(
            expiry_keys,
            BTreeSet::from(["materialized".to_owned(), "pending".to_owned()])
        );
        assert!(matches!(
            target.install_observation(),
            InstallObservation::Observed {
                fenced_count: 0,
                active: None,
                ..
            }
        ));
        assert_eq!(
            target.export_image(prefix.partition, Some(prefix)).unwrap(),
            image
        );
    }

    #[test]
    fn m12_install_observation_rejects_a_rollback_during_its_scan() {
        let target = ValueJournal::temporary();
        let source = ValueJournal::temporary();
        let prefix = write(&source, None, "new", Some(vec![1]), None);
        let image = source.export_image(prefix.partition, Some(prefix)).unwrap();
        let manifest = manifest(Some(prefix), &image);
        target
            .receive_image(request(&manifest, RepairStep::Status), |_| true)
            .unwrap();
        target
            .receive_image(request(&manifest, chunk(0, &image)), |_| true)
            .unwrap();
        let prepared = target
            .prepare_snapshot_install(&manifest, |_| true)
            .unwrap();
        prepared.recheck_root().unwrap();
        let mut fenced = None;
        assert!(target
            .scan_install_observation(|| fenced = Some(prepared.fence().unwrap()))
            .is_err());
        let published = fenced.unwrap().write_rows().unwrap().publish().unwrap();
        assert!(target.scan_install_observation(|| drop(published)).is_err());
        assert!(matches!(
            target.install_observation(),
            InstallObservation::Observed {
                fenced_count: 1,
                active: None,
                ..
            }
        ));
        assert!(
            target
                .receive_image(request(&manifest, RepairStep::Install), |_| true)
                .unwrap()
                .installed
        );
        // Clear history on confirmed publication even without a later sampler.
        assert!(!target
            .install_tracker()
            .state
            .lock()
            .unwrap()
            .fenced_since
            .contains_key(&prefix.partition.value()));
    }

    #[test]
    fn m12_install_batches_include_keys_and_split_before_the_boundary() {
        let target = ValueJournal::temporary();
        let mut batch = InstallBatches::new(&target, INSTALL_BATCH_ROWS);
        batch
            .add(b"a", Some(vec![0; INSTALL_BATCH_BYTES - 1]))
            .unwrap();
        assert_eq!(batch.bytes, INSTALL_BATCH_BYTES);
        assert!(batch
            .add(b"oversized", Some(vec![0; INSTALL_BATCH_BYTES]))
            .is_err());
        assert!(target.0.get(b"a").unwrap().is_none());
        batch.add(b"b", None).unwrap();
        assert_eq!(batch.bytes, 1);
        assert_eq!(batch.rows, 1);
        assert!(target.0.get(b"a").unwrap().is_some());
        batch.write().unwrap();
        for id in 0..=INSTALL_BATCH_ROWS {
            batch
                .add(id.to_be_bytes().as_slice(), Some(vec![0]))
                .unwrap();
        }
        assert_eq!(batch.rows, 1);
        assert!(target
            .0
            .get((INSTALL_BATCH_ROWS - 1).to_be_bytes())
            .unwrap()
            .is_some());
        assert!(target
            .0
            .get(INSTALL_BATCH_ROWS.to_be_bytes())
            .unwrap()
            .is_none());
        batch.write().unwrap();
        assert!(target
            .0
            .get(INSTALL_BATCH_ROWS.to_be_bytes())
            .unwrap()
            .is_some());
    }

    #[test]
    fn m12_install_observation_caps_detail_and_reports_unknown() {
        let target = ValueJournal::temporary();
        for id in 0..MAX_INSTALL_DETAILS as u32 + 3 {
            target
                .0
                .insert(meta_key(PartitionId::new(id)), INSTALLING)
                .unwrap();
        }
        let observation = target.install_observation();
        assert_eq!(target.install_observation(), observation);
        let InstallObservation::Observed {
            fenced_count,
            oldest,
            active,
            details,
        } = observation
        else {
            panic!("expected a successful scan");
        };
        assert_eq!(fenced_count, MAX_INSTALL_DETAILS + 3);
        assert_eq!(details.len(), MAX_INSTALL_DETAILS);
        assert!(oldest.is_some() && active.is_none());
        assert!(details.iter().all(|row| row.staged_chunks.is_none()));
        target
            .0
            .insert(TRANSFER_KEY, b"corrupt".as_slice())
            .unwrap();
        assert_eq!(target.install_observation(), InstallObservation::ScanFailed);
    }

    #[test]
    fn interrupted_install_does_not_block_another_partition_in_a_new_epoch() {
        let directory = tempfile::tempdir().unwrap();
        let source = ValueJournal::temporary();
        let prefix = write(&source, None, "canonical", Some(b"value".to_vec()), None);
        let image = source.export_image(prefix.partition, Some(prefix)).unwrap();
        let interrupted = manifest(Some(prefix), &image);
        let target = ValueJournal::open(directory.path()).unwrap();
        target
            .receive_image(request(&interrupted, RepairStep::Status), |_| true)
            .unwrap();
        target
            .receive_image(request(&interrupted, chunk(0, &image)), |_| true)
            .unwrap();
        target.before_next_flush(|| Err(repair_error("injected snapshot interruption")));
        assert!(target
            .receive_image(request(&interrupted, RepairStep::Install), |_| true)
            .unwrap_err()
            .to_string()
            .contains("injected snapshot interruption"));
        target.0.flush().unwrap();
        drop(target);

        let target = ValueJournal::open(directory.path()).unwrap();
        assert!(target.load(prefix.partition).is_err());

        let other_partition = PartitionId::new(8);
        let other_prefix = write_row(
            other_partition,
            &source,
            None,
            "other",
            Some(b"independent".to_vec()),
            None,
            true,
        );
        let other_image = source
            .export_image(other_partition, Some(other_prefix))
            .unwrap();
        let mut newer = manifest(Some(other_prefix), &other_image);
        newer.plan.owner = member("new-owner");
        assert!(target
            .receive_admitted_image(request(&newer, RepairStep::Status), |_| true, |_| true)
            .is_err());
        newer.plan.old_epoch = interrupted.plan.new_epoch;
        newer.plan.new_epoch = ClusterEpoch::new(newer.plan.old_epoch.value() + 1);
        let mut other_scope = newer.clone();
        other_scope.scope = [3; 32];
        assert!(target
            .receive_admitted_image(
                request(&other_scope, RepairStep::Status),
                |_| true,
                |_| true,
            )
            .is_err());
        assert!(target
            .receive_image(request(&newer, RepairStep::Status), |_| true)
            .unwrap_err()
            .to_string()
            .contains("interrupted snapshot install"));
        let receipt = target
            .receive_image(request(&interrupted, RepairStep::Status), |_| true)
            .unwrap();
        assert_eq!(receipt.next, interrupted.chunks());
        let contradictory = RepairReceipt {
            installed: true,
            applied: Some(prefix),
            ..receipt.clone()
        };
        target
            .0
            .insert(TRANSFER_KEY, serde_json::to_vec(&contradictory).unwrap())
            .unwrap();
        assert!(target
            .receive_admitted_image(request(&newer, RepairStep::Status), |_| true, |_| true)
            .is_err());
        target
            .0
            .insert(TRANSFER_KEY, serde_json::to_vec(&receipt).unwrap())
            .unwrap();
        assert_eq!(
            target
                .receive_admitted_image(
                    request(&newer, RepairStep::Status),
                    |_| true,
                    |partition| partition == prefix.partition,
                )
                .unwrap()
                .next,
            0
        );
        assert!(target.0.get(chunk_key(0)).unwrap().is_none());
        assert!(target
            .receive_admitted_image(
                request(&interrupted, RepairStep::Status),
                |_| true,
                |_| true
            )
            .is_err());
        assert!(target
            .prepare_snapshot_install(&interrupted, |_| true)
            .is_err());
        assert!(target
            .receive_image(request(&newer, RepairStep::Install), |_| true)
            .is_err());
        target
            .receive_image(request(&newer, chunk(0, &other_image)), |_| true)
            .unwrap();
        assert!(
            target
                .receive_image(request(&newer, RepairStep::Install), |_| true)
                .unwrap()
                .installed
        );
        assert_eq!(
            target.audit_image(other_prefix, |_| true).unwrap(),
            (bytes_digest(&other_image), 1, 1)
        );
        drop(target);

        let target = ValueJournal::open(directory.path()).unwrap();
        assert!(target.load(prefix.partition).is_err());
        assert!(target.audit_image(prefix, |_| true).is_err());

        let mut returning = interrupted.clone();
        returning.plan.owner = newer.plan.owner;
        returning.plan.old_epoch = newer.plan.new_epoch;
        returning.plan.new_epoch = ClusterEpoch::new(returning.plan.old_epoch.value() + 1);
        assert_eq!(
            target
                .receive_image(request(&returning, RepairStep::Status), |_| true)
                .unwrap()
                .next,
            0
        );
        assert!(target
            .receive_image(request(&returning, RepairStep::Install), |_| true)
            .is_err());
        assert!(target.load(prefix.partition).is_err());
        target
            .receive_image(request(&returning, chunk(0, &image)), |_| true)
            .unwrap();
        assert!(
            target
                .receive_image(request(&returning, RepairStep::Install), |_| true)
                .unwrap()
                .installed
        );
        assert_eq!(
            target.audit_image(prefix, |_| true).unwrap(),
            (bytes_digest(&image), 1, 1)
        );
        assert_eq!(
            target.audit_image(other_prefix, |_| true).unwrap(),
            (bytes_digest(&other_image), 1, 1)
        );
    }

    #[test]
    fn snapshot_capacity_fails_before_applying_a_new_mutation() {
        let journal = ValueJournal::temporary();
        let prefix = write(&journal, None, "current", Some(b"value".to_vec()), None);
        let next = write(
            &journal,
            Some(prefix),
            "current",
            Some(b"new-value".to_vec()),
            None,
        );
        let mut batch = sled::Batch::default();
        stage_snapshot_budget(&mut batch, prefix.partition, Some(prefix), MAX_IMAGE_BYTES).unwrap();
        journal.0.apply_batch(batch).unwrap();
        let plan = manifest(Some(next), b"").plan;
        let mutation = Mutation {
            owner: plan.owner,
            backups: vec![plan.replaced],
            previous: next.digest,
            key: "overflows".into(),
            identity: None,
            record: next_record(
                next.partition,
                next.epoch,
                Some(next),
                Some(b"overflow".to_vec()),
            )
            .unwrap(),
            expires_not_before_ms: None,
            decision: None,
            outcome_only: false,
        };
        let request_prefix = mutation.certificate();
        assert_eq!(
            journal.apply(Some(next), mutation, true).unwrap(),
            ApplyResult::SnapshotCapacity
        );
        assert!(!journal
            .load(prefix.partition)
            .unwrap()
            .covers(Some(request_prefix)));
        assert!(journal.load(prefix.partition).unwrap().covers(Some(next)));
        assert!(journal
            .0
            .get(record_key(prefix.partition, "overflows"))
            .unwrap()
            .is_none());
    }

    #[test]
    fn replica_audit_rejects_corruption_in_an_older_row() {
        let journal = ValueJournal::temporary();
        let first = write(
            &journal,
            None,
            "first",
            Some(b"original".to_vec()),
            Some(90),
        );
        let current = write(&journal, Some(first), "current", None, None);
        assert!(journal.audit_image(current, |_| true).is_ok());
        let key = record_key(current.partition, "first");
        let row = journal.0.get(&key).unwrap().unwrap();
        let JournalRecord::V2(mut record) = serde_json::from_slice(&row).unwrap() else {
            panic!("expected checksummed row");
        };
        record.expires_not_before_ms = Some(91);
        journal
            .0
            .insert(key, serde_json::to_vec(&JournalRecord::V2(record)).unwrap())
            .unwrap();
        assert!(journal.audit_image(current, |_| true).is_err());
    }

    fn journal_directory() -> std::path::PathBuf {
        let directory = std::env::temp_dir().join(format!(
            "hc-w10f-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(SystemTime::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        std::fs::create_dir(&directory).unwrap();
        directory
    }

    fn member(node: &str) -> PartitionMember {
        PartitionMember {
            node: ClusterNodeId::new(node),
            generation: ClusterGeneration::new(1),
        }
    }

    fn write(
        journal: &ValueJournal,
        required: Option<PartitionValuePrefix>,
        key: &str,
        value: Option<Vec<u8>>,
        deadline: Option<u64>,
    ) -> PartitionValuePrefix {
        write_row(
            PartitionId::new(7),
            journal,
            required,
            key,
            value,
            deadline,
            true,
        )
    }

    fn write_row(
        partition: PartitionId,
        journal: &ValueJournal,
        required: Option<PartitionValuePrefix>,
        key: &str,
        value: Option<Vec<u8>>,
        deadline: Option<u64>,
        retain_identity: bool,
    ) -> PartitionValuePrefix {
        let epoch = ClusterEpoch::new(2);
        let record = next_record(partition, epoch, required, value).unwrap();
        let mutation = Mutation {
            owner: member("owner"),
            backups: vec![member("old")],
            previous: required.map_or([0; 32], |prefix| prefix.digest),
            key: key.into(),
            identity: retain_identity.then(|| format!("request-{}", record.version)),
            decision: retain_identity.then_some(CachedDecision {
                request: [0; 32],
                response: ClientResponse::CasApplied {
                    new_version: record.version,
                },
            }),
            outcome_only: false,
            record,
            expires_not_before_ms: deadline,
        };
        let prefix = mutation.certificate();
        assert_eq!(
            journal.apply(required, mutation, true).unwrap(),
            ApplyResult::Flushed
        );
        prefix
    }

    fn manifest(required: Option<PartitionValuePrefix>, bytes: &[u8]) -> RepairManifest {
        RepairManifest {
            plan: PartitionReplicaRepair {
                partition: required.map_or(PartitionId::new(7), |prefix| prefix.partition),
                old_epoch: ClusterEpoch::new(3),
                new_epoch: ClusterEpoch::new(4),
                owner: member("owner"),
                replaced: member("old"),
                target: member("replacement"),
                required,
                snapshot_digest: bytes_digest(bytes),
                prior_backups: None,
                wave: None,
            },
            scope: [2; 32],
            image_len: bytes.len(),
        }
    }

    fn request(manifest: &RepairManifest, step: RepairStep) -> RepairRequest {
        RepairRequest {
            manifest: manifest.clone(),
            step,
        }
    }

    fn chunk(index: u32, bytes: &[u8]) -> RepairStep {
        RepairStep::Chunk {
            index,
            digest: bytes_digest(bytes),
            bytes: bytes.to_vec(),
        }
    }

    #[test]
    fn reopened_journal_resumes_verified_chunks_and_installs_only_certified_data() {
        let source = ValueJournal::temporary();
        let first = write(&source, None, "ttl", Some(vec![0xaa; 20 * 1024]), Some(90));
        let second = write(&source, Some(first), "removed", None, None);
        let prefix = write(
            &source,
            Some(second),
            "latest",
            Some(b"certified".to_vec()),
            None,
        );
        let image_with_certified_pending =
            source.export_image(prefix.partition, Some(prefix)).unwrap();
        let pending_audit = source.audit_image(prefix, |_| true).unwrap();
        assert_eq!(
            pending_audit,
            (bytes_digest(&image_with_certified_pending), 3, 3)
        );
        let _uncertified = write(
            &source,
            Some(prefix),
            "latest",
            Some(b"uncertified".to_vec()),
            None,
        );
        let partition = prefix.partition;
        let image = source.export_image(partition, Some(prefix)).unwrap();
        assert_eq!(image, image_with_certified_pending);
        let manifest = manifest(Some(prefix), &image);
        assert!(manifest.chunks() > 1);
        assert_eq!(image, source.export_image(partition, Some(prefix)).unwrap());
        assert!(source.export_image(partition, Some(second)).is_err());
        assert!(source.audit_image(second, |_| true).is_err());
        assert_eq!(source.audit_image(prefix, |_| true).unwrap(), pending_audit);

        let directory = journal_directory();
        let accept = |key: &str| matches!(key, "ttl" | "removed" | "latest");
        let target = ValueJournal::open(&directory).unwrap();
        target.bind_scope("tenant", "ns", 1).unwrap();
        let parts: Vec<_> = image
            .chunks(crate::imap_value_repair::CHUNK_BYTES)
            .collect();
        assert_eq!(
            target
                .receive_image(request(&manifest, RepairStep::Status), accept)
                .unwrap()
                .next,
            0
        );
        assert!(target
            .receive_image(request(&manifest, chunk(1, parts[1])), accept)
            .is_err());
        assert_eq!(
            target
                .receive_image(request(&manifest, chunk(0, parts[0])), accept)
                .unwrap()
                .next,
            1
        );
        assert!(target
            .receive_image(request(&manifest, RepairStep::Install), accept)
            .is_err());
        assert!(!target.load(partition).unwrap().covers(Some(prefix)));
        drop(target);

        let target = ValueJournal::open(&directory).unwrap();
        target.bind_scope("tenant", "ns", 1).unwrap();
        assert_eq!(
            target
                .receive_image(request(&manifest, RepairStep::Status), accept)
                .unwrap()
                .next,
            1
        );
        assert_eq!(
            target
                .receive_image(request(&manifest, chunk(0, parts[0])), accept)
                .unwrap()
                .next,
            1
        );
        let mut wrong = parts[0].to_vec();
        wrong[0] ^= 1;
        assert!(target
            .receive_image(request(&manifest, chunk(0, &wrong)), accept)
            .is_err());
        for (index, bytes) in parts.iter().enumerate().skip(1) {
            let index = index as u32;
            assert_eq!(
                target
                    .receive_image(request(&manifest, chunk(index, bytes)), accept)
                    .unwrap()
                    .next,
                index + 1
            );
        }
        assert!(target
            .receive_image(request(&manifest, RepairStep::Install), |_| false)
            .is_err());
        assert!(!target.load(partition).unwrap().covers(Some(prefix)));
        for _ in 0..2 {
            assert!(
                target
                    .receive_image(request(&manifest, RepairStep::Install), accept)
                    .unwrap()
                    .installed
            );
        }
        assert!(target.0.scan_prefix(b"x").next().is_none());
        assert_eq!(target.audit_image(prefix, accept).unwrap(), pending_audit);
        assert!(target.audit_image(prefix, |key| key != "removed").is_err());
        let meta = target.load(partition).unwrap();
        assert!(meta.covers(Some(prefix)));
        assert!(meta.pending.is_none());
        assert_eq!(
            meta.retained(Some(prefix), "request-3").unwrap().response,
            ClientResponse::CasApplied { new_version: 3 }
        );
        assert!(meta.retained(Some(prefix), "request-4").is_none());
        let latest = target
            .read_entry(partition, "latest", &meta, Some(prefix))
            .unwrap()
            .unwrap();
        assert_eq!(latest.value(), Some(b"certified".as_slice()));
        let removed = target
            .read_entry(partition, "removed", &meta, Some(prefix))
            .unwrap()
            .unwrap();
        assert!(removed.record.is_tombstone());
        let expiries = target.expiry_batch(&mut None, 90, 10).unwrap();
        assert_eq!(
            expiries,
            vec![ExpiryCandidate {
                partition,
                key: "ttl".into(),
                version: 1,
                deadline: 90
            }]
        );
        drop(target);
        std::fs::remove_dir_all(directory).unwrap();
    }

    #[test]
    fn root_mismatch_blocks_install_even_when_chunk_checksum_passes() {
        let journal = ValueJournal::temporary();
        let image = journal.export_image(PartitionId::new(7), None).unwrap();
        let manifest = manifest(None, &image);
        let mut wrong = image;
        wrong[0] ^= 1;
        assert_eq!(
            journal
                .receive_image(request(&manifest, RepairStep::Status), |_| true)
                .unwrap()
                .next,
            0
        );
        journal
            .receive_image(request(&manifest, chunk(0, &wrong)), |_| true)
            .unwrap();
        assert!(journal
            .receive_image(request(&manifest, RepairStep::Install), |_| true)
            .is_err());
        assert!(
            !journal
                .receive_image(request(&manifest, RepairStep::Status), |_| true)
                .unwrap()
                .installed
        );
        assert!(journal
            .0
            .get(meta_key(PartitionId::new(7)))
            .unwrap()
            .is_none());
    }

    #[test]
    fn m12_prepared_install_rejects_replaced_cursor_before_touching_rows() {
        let source = ValueJournal::temporary();
        let target = ValueJournal::temporary();
        let stale = write(&target, None, "old", Some(b"previous".to_vec()), Some(90));
        let previous_image = target.audit_image(stale, |_| true).unwrap();
        let prefix = write(&source, None, "new", Some(b"incoming".to_vec()), None);
        let image = source.export_image(prefix.partition, Some(prefix)).unwrap();
        let manifest = manifest(Some(prefix), &image);
        target
            .receive_image(request(&manifest, RepairStep::Status), |_| true)
            .unwrap();
        let original_cursor = target
            .receive_image(request(&manifest, chunk(0, &image)), |_| true)
            .unwrap();
        let prepared = target
            .prepare_snapshot_install(&manifest, |_| true)
            .unwrap();

        let mut newer = manifest.clone();
        newer.plan.old_epoch = manifest.plan.new_epoch;
        newer.plan.new_epoch = ClusterEpoch::new(newer.plan.old_epoch.value() + 1);
        target
            .receive_image(request(&newer, RepairStep::Status), |_| true)
            .unwrap();
        let new_cursor = target
            .receive_image(request(&newer, chunk(0, &image)), |_| true)
            .unwrap();
        assert_eq!(new_cursor.next, original_cursor.next);
        assert!(prepared
            .install()
            .unwrap_err()
            .to_string()
            .contains("snapshot cursor changed after preparation"));
        assert_eq!(target.received_cursor().unwrap(), Some(new_cursor));
        assert_eq!(target.audit_image(stale, |_| true).unwrap(), previous_image);
    }

    #[test]
    fn m12_prepared_install_rejects_changed_chunk_with_same_cursor() {
        let source = ValueJournal::temporary();
        let target = ValueJournal::temporary();
        let stale = write(&target, None, "old", Some(b"previous".to_vec()), Some(90));
        let previous_image = target.audit_image(stale, |_| true).unwrap();
        let prefix = write(&source, None, "new", Some(b"incoming".to_vec()), None);
        let image = source.export_image(prefix.partition, Some(prefix)).unwrap();
        let manifest = manifest(Some(prefix), &image);
        target
            .receive_image(request(&manifest, RepairStep::Status), |_| true)
            .unwrap();
        let cursor = target
            .receive_image(request(&manifest, chunk(0, &image)), |_| true)
            .unwrap();
        let prepared = target
            .prepare_snapshot_install(&manifest, |_| true)
            .unwrap();
        let mut wrong = image.clone();
        wrong[0] ^= 1;
        target.0.insert(chunk_key(0), wrong).unwrap();
        assert!(prepared
            .install()
            .unwrap_err()
            .to_string()
            .contains("snapshot root checksum mismatch"));
        assert_eq!(target.received_cursor().unwrap(), Some(cursor));
        assert_eq!(target.audit_image(stale, |_| true).unwrap(), previous_image);

        target.0.insert(chunk_key(0), image).unwrap();
        let receipt = target
            .prepare_snapshot_install(&manifest, |key| key == "new")
            .unwrap()
            .install()
            .unwrap();
        assert!(receipt.installed);
        assert_eq!(receipt.applied, Some(prefix));
        assert_eq!(
            target.audit_image(prefix, |_| true).unwrap(),
            source.audit_image(prefix, |_| true).unwrap()
        );
        assert!(target.0.get(chunk_key(0)).unwrap().is_none());
        assert_eq!(
            target
                .prepare_snapshot_install(&manifest, |_| true)
                .unwrap()
                .install()
                .unwrap(),
            receipt
        );
    }

    #[test]
    fn m12_rejected_or_cancelled_preparation_preserves_the_installed_image() {
        let source = ValueJournal::temporary();
        let target = ValueJournal::temporary();
        let stale = write(&target, None, "old", Some(b"previous".to_vec()), Some(90));
        let previous_image = target.audit_image(stale, |_| true).unwrap();
        let first = write(&source, None, "allowed", Some(b"incoming".to_vec()), None);
        let prefix = write(&source, Some(first), "wrong-scope", Some(vec![1]), None);
        let image = source.export_image(prefix.partition, Some(prefix)).unwrap();
        let manifest = manifest(Some(prefix), &image);
        target
            .receive_image(request(&manifest, RepairStep::Status), |_| true)
            .unwrap();
        let cursor = target
            .receive_image(request(&manifest, chunk(0, &image)), |_| true)
            .unwrap();

        let Err(error) = target.prepare_snapshot_install(&manifest, |key| key == "allowed") else {
            panic!("accepted a snapshot with an out-of-scope key");
        };
        assert!(error
            .to_string()
            .contains("invalid snapshot key order or scope"));
        {
            let _cancelled = target
                .prepare_snapshot_install(&manifest, |_| true)
                .unwrap();
        }
        assert_eq!(target.received_cursor().unwrap(), Some(cursor));
        assert_eq!(target.audit_image(stale, |_| true).unwrap(), previous_image);
    }

    #[test]
    fn a_new_epoch_replaces_the_cursor_and_an_oversized_transfer_leaves_it_intact() {
        let journal = ValueJournal::temporary();
        let image = journal.export_image(PartitionId::new(7), None).unwrap();
        let active = manifest(None, &image);
        journal
            .receive_image(request(&active, RepairStep::Status), |_| true)
            .unwrap();
        journal
            .receive_image(request(&active, chunk(0, &image)), |_| true)
            .unwrap();
        let mut incompatible = active.clone();
        incompatible.plan.snapshot_digest = [5; 32];
        assert!(journal
            .receive_image(request(&incompatible, RepairStep::Status), |_| true)
            .is_err());
        let mut oversized = active.clone();
        oversized.image_len = MAX_IMAGE_BYTES + 1;
        assert!(journal
            .receive_image(request(&oversized, RepairStep::Status), |_| true)
            .is_err());
        assert_eq!(
            journal
                .receive_image(request(&active, RepairStep::Status), |_| true)
                .unwrap()
                .next,
            1
        );
        let mut newer = active.clone();
        newer.plan.old_epoch = active.plan.new_epoch;
        newer.plan.new_epoch = ClusterEpoch::new(newer.plan.old_epoch.value() + 1);
        assert_eq!(
            journal
                .receive_image(request(&newer, RepairStep::Status), |_| true)
                .unwrap()
                .next,
            0
        );
        assert!(journal.0.get(chunk_key(0)).unwrap().is_none());
        assert!(journal
            .receive_image(request(&active, RepairStep::Install), |_| true)
            .is_err());
    }

    fn delta(
        manifest: &RepairManifest,
        prior: Option<PartitionValuePrefix>,
        key: &str,
        value: Option<Vec<u8>>,
    ) -> Mutation {
        let plan = &manifest.plan;
        Mutation {
            record: next_record(plan.partition, plan.old_epoch, prior, value).unwrap(),
            owner: plan.owner.clone(),
            backups: vec![plan.replaced.clone()],
            previous: prior.map_or([0; 32], |prefix| prefix.digest),
            key: key.to_owned(),
            identity: None,
            expires_not_before_ms: None,
            decision: None,
            outcome_only: false,
        }
    }

    #[test]
    fn live_delta_receipt_is_ordered_idempotent_and_seals_only_the_caught_up_prefix() {
        let source = ValueJournal::temporary();
        let directory = journal_directory();
        let target = ValueJournal::open(&directory).unwrap();
        let base = write(&source, None, "remove", Some(b"initial".to_vec()), None);
        let image = source.export_image(base.partition, Some(base)).unwrap();
        let manifest = manifest(Some(base), &image);
        source.start_capture(&manifest, &image).unwrap();
        assert_eq!(source.captured_image(&manifest).unwrap(), image);

        let mut ttl = delta(&manifest, Some(base), "ttl", Some(b"timed".to_vec()));
        ttl.expires_not_before_ms = Some(90);
        let first = ttl.certificate();
        let tombstone = delta(&manifest, Some(first), "remove", None);
        let second = tombstone.certificate();
        let mut outcome = delta(&manifest, Some(second), "remove", None);
        outcome.identity = Some("failed-cas".into());
        outcome.decision = Some(CachedDecision {
            request: [7; 32],
            response: ClientResponse::CasMismatch { current: None },
        });
        outcome.outcome_only = true;
        let last = outcome.certificate();
        for (previous, item) in [
            (base, &ttl),
            (base, &ttl),
            (first, &tombstone),
            (second, &outcome),
        ] {
            assert_eq!(
                source.apply(Some(previous), item.clone(), true).unwrap(),
                ApplyResult::Flushed
            );
        }
        let unseen = delta(
            &manifest,
            Some(last),
            "not-certified",
            Some(b"speculative".to_vec()),
        );
        assert_eq!(
            source.apply(Some(last), unseen, true).unwrap(),
            ApplyResult::Flushed
        );
        let (certified, _) = source
            .captured_deltas(&manifest, Some(base), Some(last))
            .unwrap();
        assert_eq!(certified, [ttl, tombstone, outcome]);
        assert!(source
            .captured_deltas(
                &manifest,
                Some(base),
                Some(PartitionValuePrefix {
                    digest: [4; 32],
                    ..last
                })
            )
            .is_err());

        target
            .receive_image(request(&manifest, RepairStep::Status), |_| true)
            .unwrap();
        let transfer = |item: &Mutation| RepairStep::Delta {
            mutation: Box::new(item.clone()),
        };
        assert!(target
            .receive_image(request(&manifest, transfer(&certified[0])), |_| true)
            .is_err());
        for (index, bytes) in image
            .chunks(crate::imap_value_repair::CHUNK_BYTES)
            .enumerate()
        {
            target
                .receive_image(request(&manifest, chunk(index as u32, bytes)), |_| true)
                .unwrap();
        }
        assert_eq!(
            target
                .receive_image(request(&manifest, RepairStep::Install), |_| true)
                .unwrap()
                .applied,
            Some(base)
        );
        assert!(target
            .receive_image(request(&manifest, transfer(&certified[1])), |_| true)
            .is_err());
        for _ in 0..2 {
            assert_eq!(
                target
                    .receive_image(request(&manifest, transfer(&certified[0])), |_| true)
                    .unwrap()
                    .applied,
                Some(first)
            );
        }
        let wrong_first = delta(&manifest, Some(base), "ttl", Some(b"diverged".to_vec()));
        assert!(target
            .receive_image(request(&manifest, transfer(&wrong_first)), |_| true)
            .is_err());
        drop(target);
        let target = ValueJournal::open(&directory).unwrap();
        let progress = target
            .receive_image(request(&manifest, RepairStep::Status), |_| true)
            .unwrap();
        assert_eq!(progress.applied, Some(first));
        assert!(target
            .receive_image(
                request(&manifest, RepairStep::Seal { prefix: Some(last) }),
                |_| true
            )
            .is_err());
        let (rest, _) = source
            .captured_deltas(&manifest, progress.applied, Some(last))
            .unwrap();
        for item in rest {
            target
                .receive_image(request(&manifest, transfer(&item)), |_| true)
                .unwrap();
        }
        assert_eq!(
            target
                .receive_image(
                    request(&manifest, RepairStep::Seal { prefix: Some(last) }),
                    |_| true
                )
                .unwrap()
                .applied,
            Some(last)
        );
        let meta = target.load(base.partition).unwrap();
        assert!(meta.covers(Some(last)));
        assert!(meta.retained(Some(last), "failed-cas").is_some());
        assert!(target
            .read_entry(base.partition, "remove", &meta, Some(last))
            .unwrap()
            .unwrap()
            .record
            .is_tombstone());
        assert!(target
            .read_entry(base.partition, "not-certified", &meta, Some(last))
            .unwrap()
            .is_none());
        assert_eq!(
            target.expiry_batch(&mut None, 90, 10).unwrap()[0].deadline,
            90
        );
        source.finish_capture(&manifest).unwrap();
        assert!(source.captured_transfer().unwrap().is_none());
        assert!(source.captured_image(&manifest).is_err());
        drop(target);
        std::fs::remove_dir_all(directory).unwrap();
    }

    #[test]
    fn a_full_delta_budget_backpressures_before_owner_apply() {
        let journal = ValueJournal::temporary();
        let partition = PartitionId::new(7);
        let image = journal.export_image(partition, None).unwrap();
        let manifest = manifest(None, &image);
        journal.start_capture(&manifest, &image).unwrap();
        let mut prior = None;
        for _ in 0..MAX_DELTA_ROWS {
            let item = delta(&manifest, prior, "key", Some(b"bounded".to_vec()));
            let next = item.certificate();
            assert_eq!(
                journal.apply(prior, item, true).unwrap(),
                ApplyResult::Flushed
            );
            prior = Some(next);
        }
        let excess = delta(&manifest, prior, "key", Some(b"too far".to_vec()));
        assert_eq!(
            journal.apply(prior, excess.clone(), true).unwrap(),
            ApplyResult::Busy
        );
        assert!(journal.load(partition).unwrap().covers(prior));
        assert!(!journal
            .load(partition)
            .unwrap()
            .covers(Some(excess.certificate())));
        journal.finish_capture(&manifest).unwrap();
        assert_eq!(
            journal.apply(prior, excess, true).unwrap(),
            ApplyResult::Flushed
        );
    }

    include!("imap_snapshot_cost_tests.rs");
}
