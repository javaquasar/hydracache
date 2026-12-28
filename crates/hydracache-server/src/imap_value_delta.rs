//! Durable, version-ordered changes behind an in-progress repair snapshot.

use std::io::{self, Write};

use super::*;
use crate::imap_replicated_read::D2_PARTITION_COUNT;
use crate::imap_value_plane::admits_mutation_record;
use crate::imap_value_repair::{
    is_prefix_at_most, repair_error, version, RepairManifest, CHUNK_BYTES, MAX_DELTA_BYTES,
    MAX_DELTA_ROWS, MAX_IMAGE_BYTES,
};
use hydracache::{fnv1a64_bytes, CanonicalMapKey, CanonicalMapKeyBounds, PartitionReplicaRepair};

const SOURCE_STATE: &[u8] = b"repair-source";
const SOURCE_IMAGE: &[u8] = b"repair-source-image";
#[cfg(test)]
use crate::imap_value_repair::bytes_digest;

const SOURCE_CHUNKS: &[u8] = b"y";
const DELTA_KEY: u8 = b'z';

#[derive(Debug, Serialize, Deserialize)]
pub(crate) struct CapturedTransfer {
    pub manifest: RepairManifest,
    last: Option<PartitionValuePrefix>,
    bytes: usize,
}

#[cfg(test)]
tokio::task_local! { pub(crate) static INSTALL_PRE_CAPTURE_IMAGE: (); }

impl ValueJournal {
    /// Overwrite a partition's metadata, or the captured transfer for `None`.
    #[cfg(test)]
    pub(crate) fn damage_for_test(&self, partition: Option<PartitionId>, bytes: &[u8]) {
        match partition {
            Some(partition) => self.0.insert(meta_key(partition), bytes),
            None => self.0.insert(SOURCE_STATE, bytes),
        }
        .unwrap();
        self.0.flush().unwrap();
    }

    /// Leave the marker that a restart finds after an unfinished install.
    #[cfg(test)]
    pub(crate) fn mark_installing_for_test(&self, partition: PartitionId) {
        self.damage_for_test(Some(partition), snapshot::INSTALLING);
    }

    #[cfg(test)]
    pub(crate) fn captured_record_for_test(&self) -> Vec<u8> {
        self.0.get(SOURCE_STATE).unwrap().unwrap().to_vec()
    }

    #[cfg(test)]
    pub(crate) fn captured_accounting(&self) -> (Option<PartitionValuePrefix>, usize, usize) {
        let state = self.captured_transfer().unwrap().unwrap();
        let rows = self
            .0
            .scan_prefix([DELTA_KEY])
            .keys()
            .collect::<Result<Vec<_>, _>>()
            .unwrap()
            .len();
        (state.last, state.bytes, rows)
    }

    #[cfg(test)]
    pub(crate) fn certificate_calls() -> usize {
        tests::CERTIFICATE_CALLS.get()
    }

    pub(crate) fn captured_transfer(&self) -> CacheResult<Option<CapturedTransfer>> {
        let capture = self
            .0
            .get(SOURCE_STATE)
            .map_err(storage_error)?
            .map(|bytes| serde_json::from_slice::<CapturedTransfer>(&bytes).map_err(storage_error))
            .transpose()?;
        if capture.as_ref().is_some_and(|state| {
            let base = state.manifest.plan.required;
            !state.manifest.is_bounded()
                || !is_prefix_at_most(base, state.last)
                || version(state.last).saturating_sub(version(base)) > MAX_DELTA_ROWS
                || state.bytes > MAX_DELTA_BYTES
        }) {
            return Err(repair_error("invalid persisted source transfer"));
        }
        Ok(capture)
    }

    /// Called with the captured partition's writer and storage locks.
    pub(crate) fn capture_source_image(
        &self,
        mut plan: PartitionReplicaRepair,
        scope: [u8; 32],
        admits_key: impl Fn(&str) -> bool,
    ) -> CacheResult<RepairManifest> {
        self.prepare_capture()?;
        let mut writer = CaptureWriter::new(self);
        self.write_image(plan.partition, plan.required, &mut writer, admits_key)?;
        let (image_len, digest) = writer.finish()?;
        plan.snapshot_digest = digest;
        let manifest = RepairManifest {
            plan,
            scope,
            image_len,
        };
        self.publish_capture(&manifest)?;
        Ok(manifest)
    }

    fn prepare_capture(&self) -> CacheResult<()> {
        if self.captured_transfer()?.is_some() {
            return Err(repair_error("overlapping source transfer"));
        }
        // A crash before publishing a capture can leave unreachable chunk keys.
        self.remove_source_chunks()
    }

    fn publish_capture(&self, manifest: &RepairManifest) -> CacheResult<()> {
        if !manifest.is_bounded() {
            return Err(repair_error("invalid source transfer length"));
        }
        // Only publish the resumable manifest once every source chunk is durable.
        self.0.flush().map_err(storage_error)?;
        let state = CapturedTransfer {
            manifest: manifest.clone(),
            last: manifest.plan.required,
            bytes: 0,
        };
        self.0
            .insert(
                SOURCE_STATE,
                serde_json::to_vec(&state).map_err(storage_error)?,
            )
            .map_err(storage_error)?;
        self.0.flush().map_err(storage_error)?;
        Ok(())
    }

    #[cfg(test)]
    pub(crate) fn start_capture(&self, manifest: &RepairManifest, image: &[u8]) -> CacheResult<()> {
        if image.len() != manifest.image_len || bytes_digest(image) != manifest.plan.snapshot_digest
        {
            return Err(repair_error("invalid source transfer digest"));
        }
        self.prepare_capture()?;
        let mut writer = CaptureWriter::new(self);
        writer.write_all(image).map_err(storage_error)?;
        writer.finish()?;
        self.publish_capture(manifest)
    }

    pub(crate) fn captured_chunk(
        &self,
        manifest: &RepairManifest,
        index: u32,
    ) -> CacheResult<Vec<u8>> {
        let length = manifest
            .chunk_len(index)
            .ok_or_else(|| repair_error("chunk index"))?;
        let value = match self.0.get(source_chunk_key(index)).map_err(storage_error)? {
            Some(bytes) => bytes.to_vec(),
            None => {
                // Older journals stored a single image. Its historical maximum
                // was 4 MiB. Resume without modifying the recorded manifest.
                let legacy = self.0.get(SOURCE_IMAGE).map_err(storage_error)?;
                let legacy = legacy
                    .filter(|data| {
                        data.len() == manifest.image_len && data.len() <= 4 * 1024 * 1024
                    })
                    .ok_or_else(|| repair_error("source snapshot chunk is missing"))?;
                let start = index as usize * CHUNK_BYTES;
                legacy[start..start + length].to_vec()
            }
        };
        if value.len() != length {
            return Err(repair_error("source chunk size changed"));
        }
        Ok(value)
    }

    pub(crate) fn verify_capture(&self, manifest: &RepairManifest) -> CacheResult<()> {
        let mut digest = Sha256::new();
        for index in 0..manifest.chunks() {
            digest.update(self.captured_chunk(manifest, index)?);
        }
        if <[u8; 32]>::from(digest.finalize()) != manifest.plan.snapshot_digest {
            return Err(repair_error("source snapshot digest changed"));
        }
        // A retry must also complete any interrupted durability barrier.
        self.0.flush().map_err(storage_error)?;
        Ok(())
    }

    #[cfg(test)]
    pub(crate) fn captured_image(&self, manifest: &RepairManifest) -> CacheResult<Vec<u8>> {
        let mut image = Vec::new();
        for index in 0..manifest.chunks() {
            image.extend(self.captured_chunk(manifest, index)?);
        }
        Ok(image)
    }

    fn remove_source_chunks(&self) -> CacheResult<()> {
        for key in self.0.scan_prefix(SOURCE_CHUNKS).keys() {
            self.0
                .remove(key.map_err(storage_error)?)
                .map_err(storage_error)?;
        }
        self.0.flush().map_err(storage_error)?;
        Ok(())
    }

    /// Clear after its epoch is fenced or under the original storage lock.
    pub(crate) fn finish_capture(&self, manifest: &RepairManifest) -> CacheResult<()> {
        let Some(current) = self.captured_transfer()? else {
            return Ok(());
        };
        if current.manifest != *manifest {
            return Err(repair_error("source transfer changed before cleanup"));
        }
        let start = version(manifest.plan.required);
        let end = version(current.last);
        let mut batch = sled::Batch::default();
        for offset in 1..=end - start {
            batch.remove(&delta_key(start + offset));
        }
        batch.remove(SOURCE_IMAGE);
        batch.remove(SOURCE_STATE);
        self.0.apply_batch(batch).map_err(storage_error)?;
        self.0.flush().map_err(storage_error)?;
        self.remove_source_chunks()
    }

    /// Append in the same batch as the owner apply, before acknowledging it.
    pub(super) fn capture_delta(
        &self,
        batch: &mut sled::Batch,
        prior: Option<PartitionValuePrefix>,
        mutation: &Mutation,
    ) -> CacheResult<bool> {
        #[cfg(test)]
        if INSTALL_PRE_CAPTURE_IMAGE.try_with(|_| ()).is_ok() {
            return Ok(true);
        }
        let Some(mut current) = self.captured_transfer()? else {
            return Ok(true);
        };
        let plan = &current.manifest.plan;
        if plan.partition != mutation.record.partition || plan.old_epoch != mutation.record.epoch {
            return Ok(true);
        }
        let certificate = mutation.certificate();
        if current.last == Some(certificate) {
            if self.read_delta(&current.manifest, certificate.version)?.0 != *mutation {
                return Err(repair_error("captured mutation changed"));
            }
            return Ok(true);
        }
        if current.last != prior {
            // install_with_batch has not published the materialization yet.
            // Recover only the exact pending image just certified by Raft.
            let meta = self.load(plan.partition)?;
            let required =
                prior.ok_or_else(|| repair_error("source delta is not the next mutation"))?;
            let predecessor = meta
                .matching_pending(Some(required))
                .filter(|pending| {
                    meta.visible == current.last
                        && pending.owner == mutation.owner
                        && pending.backups == mutation.backups
                        && admits_recovered_delta(&current.manifest, pending)
                })
                .ok_or_else(|| repair_error("source delta is not the next mutation"))?;
            if !self.append_delta(batch, &mut current, predecessor, required)? {
                return Ok(false);
            }
        }
        self.append_delta(batch, &mut current, mutation, certificate)
    }

    /// Begin or resume capture under the source writer and storage lanes.
    /// Retain the pending successor so a delayed certificate can be streamed
    /// even if there is no later write to materialize it.
    pub(crate) fn capture_pending_delta(
        &self,
        manifest: &RepairManifest,
        certified: Option<PartitionValuePrefix>,
        admits: impl FnOnce(&Mutation) -> bool,
    ) -> CacheResult<()> {
        let mut current = self
            .captured_transfer()?
            .filter(|capture| capture.manifest == *manifest)
            .ok_or_else(|| repair_error("source capture is missing"))?;
        let plan = &manifest.plan;
        let meta = self.load(plan.partition)?;
        let Some(pending) = meta
            .pending
            .as_ref()
            .filter(|pending| pending.record.epoch == plan.old_epoch)
        else {
            return Ok(());
        };
        let prefix = pending.certificate();
        if prefix.version <= version(manifest.plan.required) {
            return Ok(());
        }
        if current.last == Some(prefix) {
            if self.read_delta(manifest, prefix.version)?.0 != *pending {
                return Err(repair_error("captured mutation changed"));
            }
            return Ok(());
        }
        if (certified != current.last && certified != Some(prefix))
            || meta.visible != current.last
            || !admits(pending)
        {
            return Err(repair_error(
                "pending mutation is outside the source capture",
            ));
        }
        let mut batch = sled::Batch::default();
        if !self.append_delta(&mut batch, &mut current, pending, prefix)? {
            return Err(repair_error("source delta budget is full"));
        }
        self.0.apply_batch(batch).map_err(storage_error)?;
        self.0.flush().map_err(storage_error)?;
        Ok(())
    }

    fn append_delta(
        &self,
        batch: &mut sled::Batch,
        current: &mut CapturedTransfer,
        mutation: &Mutation,
        certificate: PartitionValuePrefix,
    ) -> CacheResult<bool> {
        let plan = &current.manifest.plan;
        if certificate.partition != plan.partition
            || certificate.epoch != plan.old_epoch
            || mutation.owner != plan.owner
            || !consecutive(current.last, certificate)
        {
            return Err(repair_error("source delta is not the next mutation"));
        }
        if certificate.version - version(plan.required) > MAX_DELTA_ROWS {
            return Ok(false);
        }
        let encoded = serde_json::to_vec(mutation).map_err(storage_error)?;
        if encoded.len() > MAX_DELTA_BYTES - current.bytes {
            return Ok(false);
        }
        current.bytes += encoded.len();
        current.last = Some(certificate);
        batch.insert(&delta_key(certificate.version), encoded);
        batch.insert(
            SOURCE_STATE,
            serde_json::to_vec(&current).map_err(storage_error)?,
        );
        Ok(true)
    }

    /// Return a chain ending at a certificate observed in Raft by the caller.
    pub(crate) fn captured_deltas(
        &self,
        manifest: &RepairManifest,
        from: Option<PartitionValuePrefix>,
        through: Option<PartitionValuePrefix>,
    ) -> CacheResult<(Vec<Mutation>, usize)> {
        let capture = self
            .captured_transfer()?
            .filter(|capture| capture.manifest == *manifest)
            .ok_or_else(|| repair_error("source capture is missing"))?;
        let base = manifest.plan.required;
        if !is_prefix_at_most(base, from)
            || !is_prefix_at_most(from, through)
            || !is_prefix_at_most(through, capture.last)
        {
            return Err(repair_error("delta cursor is outside the captured chain"));
        }
        if from != base
            && self.read_delta(manifest, version(from))?.0.certificate() != from.unwrap()
        {
            return Err(repair_error("recipient cursor has the wrong digest"));
        }
        let start = version(from);
        let mut previous = from;
        let mut deltas = Vec::new();
        let mut bytes = 0;
        for offset in 1..=version(through) - start {
            let (mutation, length) = self.read_delta(manifest, start + offset)?;
            let certificate = mutation.certificate();
            if !consecutive(previous, certificate) || length > MAX_DELTA_BYTES - bytes {
                return Err(repair_error("captured delta chain is invalid"));
            }
            bytes += length;
            previous = Some(certificate);
            deltas.push(mutation);
        }
        if previous != through {
            return Err(repair_error(
                "delta chain differs from the Raft certificate",
            ));
        }
        Ok((deltas, bytes))
    }

    fn read_delta(
        &self,
        manifest: &RepairManifest,
        version: u64,
    ) -> CacheResult<(Mutation, usize)> {
        let encoded = self
            .0
            .get(delta_key(version))
            .map_err(storage_error)?
            .ok_or_else(|| repair_error("captured mutation is missing"))?;
        let mutation: Mutation = serde_json::from_slice(&encoded).map_err(storage_error)?;
        let plan = &manifest.plan;
        if mutation.record.version != version
            || mutation.record.epoch != plan.old_epoch
            || mutation.record.partition != plan.partition
            || mutation.owner != plan.owner
        {
            return Err(repair_error("captured mutation is outside the transfer"));
        }
        Ok((mutation, encoded.len()))
    }
}

fn admits_recovered_delta(manifest: &RepairManifest, mutation: &Mutation) -> bool {
    if !admits_mutation_record(mutation) {
        return false;
    }
    let bytes = mutation.key.as_bytes();
    if !bytes.len().is_multiple_of(2)
        || !bytes
            .iter()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(byte))
    {
        return false;
    }
    let raw: Vec<_> = (0..bytes.len())
        .step_by(2)
        .map(|index| {
            u8::from_str_radix(&mutation.key[index..index + 2], 16)
                .expect("validated lowercase hex")
        })
        .collect();
    let Ok(key) = CanonicalMapKey::decode(&raw, CanonicalMapKeyBounds::default()) else {
        return false;
    };
    fnv1a64_bytes(&raw) % u64::from(D2_PARTITION_COUNT.get())
        == u64::from(manifest.plan.partition.value())
        && manifest.scope
            == hash((
                1u16,
                key.tenant.as_str(),
                key.namespace.as_str(),
                key.namespace_generation,
            ))
}

pub(super) fn consecutive(prior: Option<PartitionValuePrefix>, next: PartitionValuePrefix) -> bool {
    version(prior).checked_add(1) == Some(next.version)
        && prior.map_or([0; 32], |prefix| prefix.digest) == next.previous
        && prior
            .is_none_or(|prefix| prefix.epoch <= next.epoch && prefix.partition == next.partition)
}

fn delta_key(version: u64) -> [u8; 9] {
    let [a, b, c, d, e, f, g, h] = version.to_be_bytes();
    [DELTA_KEY, a, b, c, d, e, f, g, h]
}

fn source_chunk_key(index: u32) -> [u8; 5] {
    let [a, b, c, d] = index.to_be_bytes();
    [SOURCE_CHUNKS[0], a, b, c, d]
}

struct CaptureWriter<'a> {
    journal: &'a ValueJournal,
    next: u32,
    total: usize,
    buffer: Vec<u8>,
    digest: Sha256,
}

impl<'a> CaptureWriter<'a> {
    fn new(journal: &'a ValueJournal) -> Self {
        Self {
            journal,
            next: 0,
            total: 0,
            buffer: Vec::with_capacity(CHUNK_BYTES),
            digest: Sha256::new(),
        }
    }

    fn stage_buffer(&mut self) -> io::Result<()> {
        self.journal
            .0
            .insert(source_chunk_key(self.next), self.buffer.as_slice())
            .map_err(io::Error::other)?;
        self.buffer.clear();
        self.next += 1;
        Ok(())
    }

    fn finish(mut self) -> CacheResult<(usize, [u8; 32])> {
        if !self.buffer.is_empty() {
            self.stage_buffer().map_err(storage_error)?;
        }
        Ok((self.total, self.digest.finalize().into()))
    }
}

impl Write for CaptureWriter<'_> {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        let size = (CHUNK_BYTES - self.buffer.len()).min(data.len());
        if self.total.saturating_add(size) > MAX_IMAGE_BYTES {
            return Err(io::Error::other(
                "snapshot capture exceeds its storage bound",
            ));
        }
        let bytes = &data[..size];
        self.buffer.extend_from_slice(bytes);
        if self.buffer.len() == CHUNK_BYTES {
            self.stage_buffer()?;
        }
        self.digest.update(bytes);
        self.total += size;
        Ok(size)
    }

    fn flush(&mut self) -> io::Result<()> {
        // Only finish can write the final short chunk.
        Ok(())
    }
}
