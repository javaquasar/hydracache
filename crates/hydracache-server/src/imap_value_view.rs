//! Reuse a strict metadata decode after rereading the exact journal bytes.

use std::collections::VecDeque;
use std::ops::Deref;
use std::sync::{Arc, LazyLock, Mutex};

use hydracache::{CacheResult, PartitionId};
use hydracache_client_protocol::{BatchItemStatus, ClientResponse};

use super::{
    snapshot, storage_error, PartitionJournal, StoredDecision, ValueJournal,
    MAX_RECORDED_IDENTITIES,
};

const MAX_VIEWS: usize = 8;
const MAX_VIEW_BYTES: usize = 64 * 1024 * 1024;

#[derive(Clone, Copy, Default)]
struct Usage {
    views: usize,
    bytes: usize,
}

static LIVE: LazyLock<Arc<Mutex<Usage>>> = LazyLock::new(Arc::default);

struct Reservation {
    budget: Arc<Mutex<Usage>>,
    bytes: usize,
}

impl Reservation {
    fn try_acquire(budget: &Arc<Mutex<Usage>>, bytes: usize) -> Option<Self> {
        let mut live = budget.lock().unwrap();
        if live.views == MAX_VIEWS || bytes > MAX_VIEW_BYTES - live.bytes {
            return None;
        }
        live.views += 1;
        live.bytes += bytes;
        Some(Self {
            budget: Arc::clone(budget),
            bytes,
        })
    }
}

impl Drop for Reservation {
    fn drop(&mut self) {
        let mut live = self.budget.lock().unwrap();
        live.views -= 1;
        live.bytes -= self.bytes;
    }
}

struct ViewData {
    metadata: PartitionJournal,
    // Drop the decoded state and raw IVec before releasing their reservation.
    cached: Option<(sled::IVec, Reservation)>,
}

pub(crate) struct JournalView(Arc<ViewData>, #[cfg(test)] bool);

impl JournalView {
    fn new(data: Arc<ViewData>, _reused: bool) -> Self {
        Self(
            data,
            #[cfg(test)]
            _reused,
        )
    }
}

impl From<PartitionJournal> for JournalView {
    fn from(metadata: PartitionJournal) -> Self {
        Self::new(
            Arc::new(ViewData {
                metadata,
                cached: None,
            }),
            false,
        )
    }
}

impl Deref for JournalView {
    type Target = PartitionJournal;

    fn deref(&self) -> &Self::Target {
        &self.0.metadata
    }
}

pub(super) struct ViewCache {
    entries: Mutex<VecDeque<(PartitionId, Arc<ViewData>)>>,
    budget: Arc<Mutex<Usage>>,
}

impl Default for ViewCache {
    fn default() -> Self {
        Self {
            entries: Mutex::default(),
            budget: Arc::clone(&LIVE),
        }
    }
}

fn same_bytes(left: &sled::IVec, right: &sled::IVec) -> bool {
    // Both IVecs are alive and sled gives shared buffers copy-on-write semantics.
    left.len() == right.len() && (std::ptr::eq(left.as_ptr(), right.as_ptr()) || left == right)
}

fn response_bytes(response: &ClientResponse) -> usize {
    match response {
        ClientResponse::Value { value } | ClientResponse::CasMismatch { current: value } => {
            value.as_ref().map_or(0, Vec::capacity)
        }
        ClientResponse::Batch { items } => {
            items.capacity() * size_of::<BatchItemStatus>()
                + items
                    .iter()
                    .map(|item| {
                        16 + match &item.result {
                            Ok(value) => value.as_ref().map_or(0, Vec::capacity),
                            Err(error) => error.message.capacity(),
                        }
                    })
                    .sum::<usize>()
        }
        _ => 0,
    }
}

fn charge(raw: &sled::IVec, metadata: &PartitionJournal) -> usize {
    // Allow a full padded B-tree node for each entry, plus per-allocation overhead.
    // This overcounts even sparse nodes and includes the larger legacy-compatible value enum.
    let node_bytes = 16 * (size_of::<String>() + size_of::<StoredDecision>() + size_of::<usize>());
    let outcomes_bytes = metadata.outcomes.len() * node_bytes
        + metadata
            .outcomes
            .iter()
            .map(|(key, decision)| {
                let response = match decision {
                    StoredDecision::Certified { decision, .. }
                    | StoredDecision::Current(decision) => response_bytes(&decision.response),
                    StoredDecision::Legacy(_) => 0,
                };
                key.capacity() + response + 32
            })
            .sum::<usize>();
    let pending_bytes = metadata.pending.as_ref().map_or(0, |pending| {
        let member_bytes = |member: &super::PartitionMember| member.node.as_str().len() + 16;
        member_bytes(&pending.owner)
            + pending.backups.capacity() * size_of::<super::PartitionMember>()
            + pending.backups.iter().map(member_bytes).sum::<usize>()
            + pending.key.capacity()
            + pending.identity.as_ref().map_or(0, String::capacity)
            + pending
                .decision
                .as_ref()
                .map_or(0, |decision| response_bytes(&decision.response))
            + match &pending.record.state {
                super::ReplicatedSlot::Value { value, .. } => value.capacity(),
                super::ReplicatedSlot::Tombstone { .. } => 0,
            }
    });
    raw.len() + size_of::<ViewData>() + outcomes_bytes + pending_bytes + 128
}

impl ViewCache {
    fn find(&self, partition: PartitionId, raw: &sled::IVec, touch: bool) -> Option<JournalView> {
        let entry = self
            .entries
            .lock()
            .unwrap()
            .iter()
            .find(|(key, _)| *key == partition)
            .map(|(_, entry)| Arc::clone(entry))?;
        let matches = same_bytes(&entry.cached.as_ref()?.0, raw);
        if touch {
            let mut lru = self.entries.lock().unwrap();
            // Recheck identity after comparing potentially large buffers outside the lock.
            if let Some(at) = lru.iter().position(|(_, live)| Arc::ptr_eq(live, &entry)) {
                let item = lru.remove(at).expect("located view is present");
                if matches {
                    lru.push_back(item);
                }
            }
        }
        matches.then_some(JournalView::new(entry, true))
    }

    pub(super) fn invalidate(&self, partition: PartitionId) {
        let removed = {
            let mut lru = self.entries.lock().unwrap();
            let at = lru.iter().position(|(key, _)| *key == partition);
            at.and_then(|at| lru.remove(at))
        };
        drop(removed);
    }

    fn remember(
        &self,
        partition: PartitionId,
        raw: sled::IVec,
        metadata: PartitionJournal,
    ) -> JournalView {
        // A legacy or damaged journal may deserialize outside current write bounds.
        if raw.len() > MAX_VIEW_BYTES || metadata.outcomes.len() > MAX_RECORDED_IDENTITIES {
            return metadata.into();
        }
        let bytes = charge(&raw, &metadata);
        if bytes > MAX_VIEW_BYTES {
            return metadata.into();
        }
        let reservation = loop {
            if let Some(reservation) = Reservation::try_acquire(&self.budget, bytes) {
                break reservation;
            }
            let evicted = {
                let mut lru = self.entries.lock().unwrap();
                let at = lru
                    .iter()
                    .position(|(_, live)| Arc::strong_count(live) == 1);
                at.and_then(|at| lru.remove(at))
            };
            if evicted.is_none() {
                return metadata.into();
            }
            drop(evicted);
        };
        let entry = Arc::new(ViewData {
            metadata,
            cached: Some((raw, reservation)),
        });
        let replaced = {
            let mut lru = self.entries.lock().unwrap();
            let at = lru.iter().position(|(key, _)| *key == partition);
            let replaced = at.and_then(|at| lru.remove(at));
            lru.push_back((partition, Arc::clone(&entry)));
            replaced
        };
        drop(replaced);
        JournalView::new(entry, false)
    }
}

pub(super) fn decode(raw: &[u8]) -> CacheResult<PartitionJournal> {
    if raw == snapshot::INSTALLING {
        return Err(storage_error("replica snapshot install is incomplete"));
    }
    serde_json::from_slice(raw).map_err(storage_error)
}

impl ValueJournal {
    /// Fetch current bytes under the caller's existing partition lane.
    pub(crate) fn view(&self, partition: PartitionId) -> CacheResult<JournalView> {
        self.read_view(partition, true)
    }

    /// Permit existing hits during sweeps without admitting or promoting entries.
    pub(crate) fn peek(&self, partition: PartitionId) -> CacheResult<JournalView> {
        self.read_view(partition, false)
    }

    fn read_view(&self, partition: PartitionId, admit: bool) -> CacheResult<JournalView> {
        let cache = &self.1.views;
        let Some(raw) = self.read_meta_bytes(partition)? else {
            if admit {
                cache.invalidate(partition);
            }
            return Ok(PartitionJournal::default().into());
        };
        let hit = cache.find(partition, &raw, admit);
        let result = if let Some(view) = hit {
            view
        } else {
            let metadata = decode(&raw)?;
            if admit {
                cache.remember(partition, raw, metadata)
            } else {
                metadata.into()
            }
        };
        self.check_publication(partition)?;
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use std::fs::OpenOptions;
    use std::hint::black_box;
    use std::io::{BufWriter, Write};
    use std::time::Instant;

    use hydracache::{ClusterEpoch, ClusterGeneration, PartitionValuePrefix};
    use serde_json::json;

    use super::*;
    use crate::imap_replicated_read::D2_PARTITION_COUNT;
    use crate::imap_value_journal::{
        meta_key, next_record, record_key, ApplyResult, CachedDecision, InstallResult,
        JournalRecordV2, Mutation, PartitionMember, RETAINED_IDENTITIES, RETIRED_DECISION,
    };

    fn local_journal() -> (tempfile::TempDir, ValueJournal) {
        let path = tempfile::tempdir().unwrap();
        let mut journal = ValueJournal::open(path.path()).unwrap();
        journal.1.views.budget = Arc::default();
        journal.bind_scope("local", "journal-k2", 1).unwrap();
        (path, journal)
    }

    fn mutation(
        partition: PartitionId,
        prior: Option<PartitionValuePrefix>,
        key: &str,
        identity: Option<String>,
        value: Vec<u8>,
    ) -> Mutation {
        Mutation {
            owner: PartitionMember {
                node: "owner".into(),
                generation: ClusterGeneration::new(1),
            },
            backups: Vec::new(),
            key: key.to_owned(),
            identity,
            previous: prior.map_or([0; 32], |prefix| prefix.digest),
            record: next_record(partition, ClusterEpoch::new(1), prior, Some(value)).unwrap(),
            expires_not_before_ms: None,
            decision: Some(CachedDecision {
                request: [7; 32],
                response: ClientResponse::Stored,
            }),
            outcome_only: false,
        }
    }

    fn write_meta(journal: &ValueJournal, partition: PartitionId, meta: &PartitionJournal) {
        journal
            .0
            .insert(meta_key(partition), serde_json::to_vec(meta).unwrap())
            .unwrap();
    }

    fn assert_same_read(
        journal: &ValueJournal,
        prefix: PartitionValuePrefix,
        key: &str,
        metadata: &PartitionJournal,
        expected: &[u8],
    ) {
        assert!(metadata.covers(Some(prefix)));
        let entry = journal
            .read_entry(prefix.partition, key, metadata, Some(prefix))
            .unwrap()
            .unwrap();
        assert_eq!(entry.value(), Some(expected));
    }

    #[test]
    fn imap_k2_detects_missing_corrupt_or_installed_metadata_after_a_hit() {
        let (_path, journal) = local_journal();
        let partition = PartitionId::new(4);
        let mut first = mutation(partition, None, "timed", None, vec![1]);
        first.expires_not_before_ms = Some(8);
        let committed = first.certificate();
        assert_eq!(
            journal.apply(None, first, true).unwrap(),
            ApplyResult::Flushed
        );
        let old = journal.view(partition).unwrap();
        assert_same_read(&journal, committed, "timed", &old, &[1]);
        assert!(Arc::ptr_eq(&old.0, &journal.view(partition).unwrap().0));
        assert_eq!(journal.expiry_batch(&mut None, 8, 8).unwrap().len(), 1);

        for invalid in [
            &br#"{"pending":null,"visible":null,"outcomes":false}"#[..],
            &br#"{"pending":null,"visible":null}"#[..],
            &br#"{"pending":null,"visible":null,"outcomes":{"bad":false}}"#[..],
        ] {
            journal.0.insert(meta_key(partition), invalid).unwrap();
            assert!(journal.peek(partition).is_err());
            assert!(journal.view(partition).is_err());
            assert!(journal.load(partition).is_err());
            assert!(journal.expiry_batch(&mut None, 8, 8).is_err());
        }
        journal
            .0
            .insert(meta_key(partition), snapshot::INSTALLING)
            .unwrap();
        assert!(journal.view(partition).is_err());
        assert!(journal.peek(partition).is_err());
        assert!(journal.expiry_batch(&mut None, 8, 8).unwrap().is_empty());
        journal.0.remove(meta_key(partition)).unwrap();
        assert!(!journal.view(partition).unwrap().covers(Some(committed)));
        assert!(journal.view(partition).unwrap().covers(None));
        assert!(old.covers(Some(committed)));
    }

    #[test]
    fn imap_k2_matches_all_bytes_and_rechecks_full_certificate_after_change() {
        let (_path, journal) = local_journal();
        let partition = PartitionId::new(5);
        let first = mutation(partition, None, "key", Some("key-1".into()), vec![1]);
        let committed = first.certificate();
        journal.apply(None, first, true).unwrap();
        let old = journal.view(partition).unwrap();
        let raw = journal.0.get(meta_key(partition)).unwrap().unwrap();
        let separate = sled::IVec::from(raw.as_ref());
        assert_ne!(raw.as_ptr(), separate.as_ptr());
        assert!(same_bytes(&raw, &separate));

        // A bytewise difference requires a fresh strict decode even if the state is equal.
        let reordered = format!(
            "{{\"outcomes\":{},\"pending\":{},\"visible\":{}}}",
            serde_json::to_string(&old.outcomes).unwrap(),
            serde_json::to_string(&old.pending).unwrap(),
            serde_json::to_string(&old.visible).unwrap(),
        );
        assert_ne!(raw.as_ref(), reordered.as_bytes());
        journal
            .0
            .insert(meta_key(partition), reordered.into_bytes())
            .unwrap();
        let reordered = journal.view(partition).unwrap();
        assert!(!Arc::ptr_eq(&old.0, &reordered.0));
        assert_same_read(&journal, committed, "key", &reordered, &[1]);

        let next = mutation(
            partition,
            Some(committed),
            "key",
            Some("key-2".into()),
            vec![2],
        );
        let required = next.certificate();
        journal.before_next_flush(|| Err(storage_error("injected flush failure")));
        assert!(journal.apply(Some(committed), next, true).is_err());
        let current = journal.view(partition).unwrap();
        assert_same_read(&journal, committed, "key", &current, &[1]);
        assert!(current.retained(Some(committed), "key-2").is_none());
        let mut different_predecessor = required;
        different_predecessor.previous[0] ^= 1;
        assert!(!current.covers(Some(different_predecessor)));
        assert!(!old.covers(Some(required)));
    }

    #[test]
    fn imap_k2_budget_counts_detached_views_and_sweeps_preserve_hot_entries() {
        let (_path, journal) = local_journal();
        let cache = &journal.1.views;
        let meta = PartitionJournal::default();
        let held: Vec<_> = (0..MAX_VIEWS as u32)
            .map(|index| {
                let partition = PartitionId::new(index);
                write_meta(&journal, partition, &meta);
                let view = journal.view(partition).unwrap();
                assert!(view.0.cached.is_some());
                cache.invalidate(partition);
                view
            })
            .collect();
        assert!(cache.entries.lock().unwrap().is_empty());
        assert_eq!(cache.budget.lock().unwrap().views, MAX_VIEWS);
        let partition = PartitionId::new(16);
        write_meta(&journal, partition, &meta);
        assert!(journal.view(partition).unwrap().0.cached.is_none());
        drop(held);
        let hot = journal.view(partition).unwrap();
        assert!(hot.0.cached.is_some());
        for id in 17..32 {
            let other = PartitionId::new(id);
            write_meta(&journal, other, &meta);
            assert!(journal.peek(other).unwrap().0.cached.is_none());
        }
        assert!(Arc::ptr_eq(&hot.0, &journal.peek(partition).unwrap().0));
        assert_eq!(cache.entries.lock().unwrap().len(), 1);

        let shared_budget = Arc::clone(&cache.budget);
        cache.invalidate(partition);
        assert!(Reservation::try_acquire(&shared_budget, MAX_VIEW_BYTES).is_none());
        drop(hot);
        let all_bytes = Reservation::try_acquire(&shared_budget, MAX_VIEW_BYTES).unwrap();
        assert!(Reservation::try_acquire(&shared_budget, 1).is_none());
        drop(all_bytes);
        assert_eq!(shared_budget.lock().unwrap().bytes, 0);
    }

    fn seed(
        journal: &ValueJournal,
        partition: PartitionId,
        ids: usize,
        payload: &[u8],
    ) -> PartitionValuePrefix {
        let retiring = ids.saturating_sub(RETAINED_IDENTITIES);
        let first = mutation(partition, None, "materialized", None, payload.to_vec());
        let first_prefix = first.certificate();
        journal
            .0
            .insert(
                record_key(partition, &first.key),
                serde_json::to_vec(&JournalRecordV2::from_mutation(&first)).unwrap(),
            )
            .unwrap();
        let pending = mutation(
            partition,
            Some(first_prefix),
            "pending",
            None,
            payload.to_vec(),
        );
        let required = pending.certificate();
        let outcomes = (0..ids)
            .map(|id| {
                let decision = if id < retiring {
                    StoredDecision::Legacy(RETIRED_DECISION)
                } else {
                    StoredDecision::Current(CachedDecision {
                        request: [7; 32],
                        response: ClientResponse::Stored,
                    })
                };
                (format!("seed-{id}"), decision)
            })
            .collect();
        write_meta(
            journal,
            partition,
            &PartitionJournal {
                visible: Some(first_prefix),
                pending: Some(pending),
                outcomes,
            },
        );
        required
    }

    fn rss_kib() -> Option<u64> {
        std::fs::read_to_string("/proc/self/status")
            .ok()?
            .lines()
            .find_map(|line| line.strip_prefix("VmRSS:"))?
            .split_whitespace()
            .next()?
            .parse()
            .ok()
    }

    #[test]
    #[ignore = "opt-in local diagnostics for K2 metadata reads and writes"]
    fn imap_k2_metadata_view_local() {
        let output = std::env::var_os("HYDRACACHE_IMAP_K2_JSONL")
            .expect("HYDRACACHE_IMAP_K2_JSONL must name a new output file");
        let mut output = BufWriter::new(
            OpenOptions::new()
                .create_new(true)
                .write(true)
                .open(output)
                .unwrap(),
        );
        let mut emit = |record| {
            serde_json::to_writer(&mut output, &record).unwrap();
            writeln!(output).unwrap();
        };
        emit(json!({
            "kind": "config", "schema": 1, "local_prefixes": 12,
            "readiness_partitions": D2_PARTITION_COUNT.get(),
            "scope": "local sled, journal proof and lookup, prepare/install/flush/check, metadata portion of readiness",
            "views_limit": MAX_VIEWS, "charged_bytes_limit": MAX_VIEW_BYTES,
            "rss_scope": "Linux process VmRSS, including sled and allocations from prior arms",
        }));
        for reverse in [false, true] {
            for ids in [0, 128, 4096] {
                for payload_bytes in [128, 4096] {
                    for reuse in [reverse, !reverse] {
                        let (_path, journal) = local_journal();
                        let payload = vec![2; payload_bytes];
                        let mut prefixes: Vec<_> = (0..12)
                            .map(|id| seed(&journal, PartitionId::new(id), ids, &payload))
                            .collect();
                        journal.0.flush().unwrap();
                        let initial_rss_kib = rss_kib();
                        let read = |prefix: PartitionValuePrefix, key| {
                            let start = Instant::now();
                            let meta = if reuse {
                                journal.view(prefix.partition).unwrap()
                            } else {
                                journal.load(prefix.partition).unwrap().into()
                            };
                            assert_same_read(&journal, prefix, key, black_box(&meta), &payload);
                            let hit = meta.1;
                            drop(meta);
                            (start.elapsed().as_nanos(), hit)
                        };
                        let arm = if reuse { "view" } else { "full_decode" };
                        for sample in 0..96 {
                            let (operation, at) = match sample {
                                0 => ("cold_view", 0),
                                1..=16 => ("warm", 0),
                                _ if sample % 4 == 0 => ("mixed", 0),
                                _ => ("mixed", (sample * 5 + sample / 4) % prefixes.len()),
                            };
                            let key = if sample % 2 == 0 {
                                "pending"
                            } else {
                                "materialized"
                            };
                            let (elapsed_ns, hit) = read(prefixes[at], key);
                            let usage = *journal.1.views.budget.lock().unwrap();
                            emit(json!({
                                "kind": "sample", "operation": operation, "sample": sample, "arm": arm,
                                "reverse": reverse, "ids": ids, "payload_bytes": payload_bytes,
                                "partition": at, "key": key, "elapsed_ns": elapsed_ns, "hit": hit,
                                "charged_bytes": usage.bytes, "live_views": usage.views,
                            }));
                            if sample % 24 == 0 && sample != 0 {
                                let start = Instant::now();
                                let mut retained = 0;
                                let mut covered = 0;
                                for index in 0..D2_PARTITION_COUNT.get() {
                                    if let Some(prefix) = prefixes.get(index as usize) {
                                        let meta = if reuse {
                                            journal.peek(prefix.partition).unwrap()
                                        } else {
                                            journal.load(prefix.partition).unwrap().into()
                                        };
                                        let stats = meta.coverage_and_retained_count(Some(*prefix));
                                        covered += usize::from(stats.0);
                                        retained += stats.1;
                                    }
                                }
                                let elapsed_ns = start.elapsed().as_nanos();
                                assert_eq!(covered, prefixes.len());
                                emit(json!({
                                    "kind": "sample", "operation": "readiness_metadata", "sample": sample,
                                    "arm": arm, "reverse": reverse, "ids": ids, "payload_bytes": payload_bytes,
                                    "elapsed_ns": elapsed_ns, "retained": retained, "covered": covered,
                                }));

                                let prior = prefixes[at];
                                let next = mutation(
                                    prior.partition,
                                    Some(prior),
                                    "pending",
                                    Some(format!("new-{sample}")),
                                    payload.clone(),
                                );
                                let certified = next.certificate();
                                let start = Instant::now();
                                let meta = if reuse {
                                    journal.peek(prior.partition).unwrap()
                                } else {
                                    journal.load(prior.partition).unwrap().into()
                                };
                                assert!(meta.covers(Some(prior)));
                                assert!(meta
                                    .retained(Some(prior), next.identity.as_deref().unwrap())
                                    .is_none());
                                drop(meta);
                                let prepared = start.elapsed().as_nanos();
                                let result =
                                    journal.install(Some(prior), next.clone(), true).unwrap();
                                let installed = start.elapsed().as_nanos();
                                let flushed = match result {
                                    InstallResult::Pending(barrier) => {
                                        assert!(ids < 4096);
                                        barrier.flush().unwrap();
                                        prefixes[at] = certified;
                                        let flushed = start.elapsed().as_nanos();
                                        assert!(if reuse {
                                            journal.has_pending(&next).unwrap()
                                        } else {
                                            journal.load(prior.partition).unwrap().pending.as_ref()
                                                == Some(&next)
                                        });
                                        Some(flushed)
                                    }
                                    InstallResult::IdentityCapacity => {
                                        assert_eq!(ids, 4096);
                                        None
                                    }
                                    _ => panic!("unexpected local install result"),
                                };
                                emit(json!({
                                    "kind": "sample", "operation": "local_write", "sample": sample, "arm": arm,
                                    "reverse": reverse, "ids": ids, "payload_bytes": payload_bytes,
                                    "elapsed_ns": start.elapsed().as_nanos(), "prepared_ns": prepared,
                                    "installed_ns": installed, "flushed_ns": flushed,
                                }));
                            }
                        }
                        let usage = *journal.1.views.budget.lock().unwrap();
                        emit(json!({
                            "kind": "memory", "arm": arm, "reverse": reverse, "ids": ids,
                            "payload_bytes": payload_bytes, "charged_bytes": usage.bytes,
                            "live_views": usage.views, "initial_rss_kib": initial_rss_kib,
                            "final_rss_kib": rss_kib(),
                        }));
                    }
                }
            }
        }
        output.flush().unwrap();
    }
}
