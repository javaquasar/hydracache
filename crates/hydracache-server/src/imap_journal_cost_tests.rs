//! Opt-in local journal cost diagnostic. Run only this ignored test with
//! `cargo test --release -p hydracache-server --lib imap_journal_cost_local -- --ignored --test-threads=1`.
//! Set HYDRACACHE_IMAP_JOURNAL_COST_JSONL to a new output file. Use TMPDIR to
//! select the sled filesystem and HYDRACACHE_IMAP_JOURNAL_COST_REVERSE=1 to
//! reverse the fixture order in a separate run.
//! Run `imap_journal_exact_local` with the same cargo flags and set
//! HYDRACACHE_IMAP_JOURNAL_EXACT_JSONL to a new file for both M2.2 directions.

use super::*;
use std::fs::OpenOptions;
use std::hint::black_box;
use std::io::{BufWriter, Write};
use std::time::{Duration, Instant};

const PARTITION: PartitionId = PartitionId::new(8);
const COUNTS: [usize; 6] = [0, 128, 129, 1024, 4000, 4096];
const PAYLOAD_SIZES: [usize; 2] = [128, 4096];
const WARMUPS: usize = 3;
const REPEATS: usize = 21;
const LOAD_ITERATIONS: usize = 8;
const GET_ITERATIONS: usize = 64;
const HOT_KEY: &str = "hot";
const OTHER_KEY: &str = "materialized";
const FRESH_ID: &str = "fresh";
const REQUEST: [u8; 32] = [42; 32];

#[derive(Clone, Copy, Serialize)]
struct Sample {
    case_order: usize,
    repeat: usize,
    payload_bytes: usize,
    recorded_ids: usize,
    retained_ids: usize,
    retired_markers: usize,
    meta_bytes: usize,
    pending: bool,
}

impl Sample {
    fn write(self, output: &mut impl Write, operation: &str, iterations: usize, elapsed: Duration) {
        #[derive(Serialize)]
        struct Row<'a> {
            kind: &'static str,
            #[serde(flatten)]
            sample: Sample,
            operation: &'a str,
            iterations: usize,
            elapsed_ns: u64,
        }

        jsonl(
            output,
            Row {
                kind: "sample",
                sample: self,
                operation,
                iterations,
                elapsed_ns: as_ns(elapsed),
            },
        );
    }
}

fn jsonl(output: &mut impl Write, value: impl Serialize) {
    serde_json::to_writer(&mut *output, &value).unwrap();
    writeln!(output).unwrap();
}

fn as_ns(duration: Duration) -> u64 {
    duration.as_nanos().try_into().unwrap()
}

fn timed(iterations: usize, mut run: impl FnMut()) -> Duration {
    let start = Instant::now();
    for _ in 0..iterations {
        run();
    }
    start.elapsed()
}

fn identity(index: usize) -> String {
    format!("opaque-{index:04}")
}

fn mutation(
    prior: Option<PartitionValuePrefix>,
    key: &str,
    id: Option<String>,
    bytes: &[u8],
) -> Mutation {
    Mutation {
        owner: PartitionMember {
            node: "owner".into(),
            generation: hydracache::ClusterGeneration::new(1),
        },
        backups: Vec::new(),
        previous: prior.map_or([0; 32], |prefix| prefix.digest),
        key: key.to_owned(),
        identity: id,
        record: next_record(PARTITION, ClusterEpoch::new(3), prior, Some(bytes.to_vec())).unwrap(),
        expires_not_before_ms: None,
        decision: Some(CachedDecision {
            request: REQUEST,
            response: ClientResponse::Stored,
        }),
        outcome_only: false,
    }
}

fn install_and_flush(
    journal: &ValueJournal,
    required: PartitionValuePrefix,
    next: Mutation,
) -> (Duration, Duration, Duration) {
    let start = Instant::now();
    let result = journal.install(Some(required), next, true).unwrap();
    let installed = Instant::now();
    let InstallResult::Pending(pending) = result else {
        panic!("owner install did not return a pending flush");
    };
    pending.flush().unwrap();
    let finished = Instant::now();
    (installed - start, finished - installed, finished - start)
}

fn stage_row(batch: &mut sled::Batch, row: &Mutation) {
    batch.insert(
        record_key(PARTITION, &row.key),
        serde_json::to_vec(&JournalRecordV2::from_mutation(row)).unwrap(),
    );
}

fn seed(journal: &ValueJournal, recorded: usize, hot: &[u8], other: &[u8]) -> PartitionValuePrefix {
    // Generate the same bounded outcomes and current rows as a certified
    // overwrite chain. Do not repeatedly serialize all prior identities.
    let first = mutation(None, OTHER_KEY, None, other);
    let mut visible = first.certificate();
    let mut batch = sled::Batch::default();
    stage_row(&mut batch, &first);
    let mut outcomes = BTreeMap::new();
    let markers = recorded.saturating_sub(RETAINED_IDENTITIES);
    for index in 0..recorded {
        let id = identity(index);
        let next = mutation(Some(visible), HOT_KEY, Some(id.clone()), hot);
        visible = next.certificate();
        if index + 1 == recorded {
            stage_row(&mut batch, &next);
        }
        let outcome = if index < markers {
            StoredDecision::Legacy(RETIRED_DECISION)
        } else {
            StoredDecision::Certified {
                decision: next.decision.unwrap(),
                prefix: visible,
            }
        };
        outcomes.insert(id, outcome);
    }
    let meta = PartitionJournal {
        visible: Some(visible),
        pending: None,
        outcomes,
    };
    assert!(meta.decision_bounds_hold());
    batch.insert(
        meta_key(PARTITION).as_slice(),
        serde_json::to_vec(&meta).unwrap(),
    );
    journal.0.apply_batch(batch).unwrap();

    // Fill the archived event tail and snapshot budget with real owner
    // writes. The final certified anonymous pending is beyond the N IDs.
    for _ in 0..=RETAINED_EVENT_VERSIONS {
        let next = mutation(Some(visible), HOT_KEY, None, hot);
        let required = next.certificate();
        install_and_flush(journal, visible, next);
        visible = required;
    }
    visible
}

fn get(
    journal: &ValueJournal,
    meta: &PartitionJournal,
    required: PartitionValuePrefix,
    key: &str,
) -> StoredEntry {
    assert!(meta.covers(Some(required)));
    journal
        .read_entry(PARTITION, key, meta, Some(required))
        .unwrap()
        .unwrap()
}

// The identity branches used by prepare before it reaches journal.install.
// The caller has already checked coverage of the required certificate.
fn retained_response(
    meta: &PartitionJournal,
    required: PartitionValuePrefix,
    id: &str,
) -> Option<(ClientResponse, Option<PartitionValuePrefix>)> {
    let (decision, prefix) = meta.retained_proven(Some(required), id)?;
    (decision.request == black_box(REQUEST)).then(|| (decision.response.clone(), prefix))
}

fn verify_seed(
    journal: &ValueJournal,
    required: PartitionValuePrefix,
    recorded: usize,
    hot: &[u8],
    other: &[u8],
) {
    let meta = journal.load(PARTITION).unwrap();
    assert!(meta.decision_bounds_hold());
    assert_eq!(meta.outcomes.len(), recorded);
    assert_ne!(meta.visible, Some(required));
    assert!(meta
        .matching_pending(Some(required))
        .unwrap()
        .identity
        .is_none());
    let markers = recorded.saturating_sub(RETAINED_IDENTITIES);
    let retained = recorded - markers;
    assert_eq!(
        meta.coverage_and_retained_count(Some(required)),
        (true, retained)
    );
    for (index, (id, outcome)) in meta.outcomes.iter().enumerate() {
        assert_eq!(*id, identity(index));
        if index < markers {
            assert!(outcome.is_retired());
        } else {
            let Some((decision, Some(prefix))) = meta.retained_proven(Some(required), id) else {
                panic!("missing certified decision for {id}");
            };
            assert_eq!(decision.request, REQUEST);
            assert_eq!(decision.response, ClientResponse::Stored);
            assert_eq!(prefix.version, index as u64 + 2);
        }
    }
    let hit = get(journal, &meta, required, HOT_KEY);
    assert_eq!(hit.value(), Some(hot));
    assert_eq!(hit.record.version, required.version);
    let hit = get(journal, &meta, required, OTHER_KEY);
    assert_eq!(hit.value(), Some(other));
    assert_eq!(hit.record.version, 1);
    for version in (required.version - RETAINED_EVENT_VERSIONS)..required.version {
        let event = journal
            .certified_event(PARTITION, version, required, true)
            .unwrap()
            .unwrap()
            .unwrap();
        assert_eq!(event.value.as_deref(), Some(hot));
    }
    assert_eq!(
        journal
            .certified_event(
                PARTITION,
                required.version - RETAINED_EVENT_VERSIONS - 1,
                required,
                false,
            )
            .unwrap(),
        None
    );
}

fn verify_id_boundary(
    output: &mut impl Write,
    journal: &ValueJournal,
    prior: PartitionValuePrefix,
    recorded: usize,
    hot: &[u8],
) {
    let fresh = mutation(Some(prior), HOT_KEY, Some(FRESH_ID.to_owned()), hot);
    let next = fresh.certificate();
    let start = Instant::now();
    let result = journal.install(Some(prior), fresh, true).unwrap();
    let install = start.elapsed();
    let retained = recorded.min(RETAINED_IDENTITIES);
    let (outcome, flush, readiness, recorded_after, retained_after) =
        if recorded == MAX_RECORDED_IDENTITIES {
            assert!(matches!(result, InstallResult::IdentityCapacity));
            let meta = journal.load(PARTITION).unwrap();
            assert_eq!(meta.outcomes.len(), recorded);
            assert!(meta.covers(Some(prior)));
            assert!(!meta.covers(Some(next)));
            assert!(meta.retained(Some(prior), FRESH_ID).is_none());
            ("identity_capacity", None, None, recorded, retained)
        } else {
            let InstallResult::Pending(pending) = result else {
                panic!("fresh identity rejected below the recorded limit");
            };
            let start = Instant::now();
            pending.flush().unwrap();
            let flush = start.elapsed();
            let expected_retained = (recorded + 1).min(RETAINED_IDENTITIES);
            let readiness_start = Instant::now();
            let meta = journal.load(PARTITION).unwrap();
            let ready = meta.coverage_and_retained_count(Some(next));
            let readiness = readiness_start.elapsed();
            assert_eq!(ready, (true, expected_retained));
            assert_eq!(
                retained_response(&meta, next, FRESH_ID),
                Some((ClientResponse::Stored, Some(next)))
            );
            let oldest_retained =
                (recorded >= RETAINED_IDENTITIES).then(|| identity(recorded - RETAINED_IDENTITIES));
            if let Some(id) = &oldest_retained {
                assert!(meta.retained(Some(prior), id).is_some());
                assert!(meta.identity_retired(Some(next), id));
            }
            install_and_flush(journal, next, mutation(Some(next), HOT_KEY, None, hot));
            let materialized = journal.load(PARTITION).unwrap();
            assert_eq!(materialized.outcomes.len(), recorded + 1);
            assert_eq!(materialized.retained_decision_count(), expected_retained);
            assert!(materialized.decision_bounds_hold());
            if let Some(id) = &oldest_retained {
                assert!(materialized.identity_retired(Some(next), id));
            }
            assert_eq!(
                retained_response(&materialized, next, FRESH_ID),
                Some((ClientResponse::Stored, Some(next)))
            );
            (
                "admitted",
                Some(as_ns(flush)),
                Some(as_ns(readiness)),
                recorded + 1,
                expected_retained,
            )
        };
    jsonl(
        output,
        serde_json::json!({
            "kind": "boundary",
            "payload_bytes": hot.len(),
            "recorded_ids": recorded,
            "retained_ids": retained,
            "retired_markers": recorded - retained,
            "fresh_outcome": outcome,
            "fresh_install_ns": as_ns(install),
            "fresh_flush_ns": flush,
            "readiness_identified_pending_ns": readiness,
            "recorded_after": recorded_after,
            "retained_after": retained_after,
            "retired_markers_after": recorded_after - retained_after,
        }),
    );
}

fn run_case(output: &mut impl Write, order: usize, recorded: usize, payload_bytes: usize) {
    let path = tempfile::tempdir().unwrap();
    let journal = ValueJournal::open(path.path()).unwrap();
    journal.bind_scope("local", "journal-cost", 1).unwrap();
    let hot: Vec<_> = (0..payload_bytes).map(|i| i as u8).collect();
    let other: Vec<_> = hot.iter().map(|byte| !byte).collect();
    let mut required = seed(&journal, recorded, &hot, &other);
    verify_seed(&journal, required, recorded, &hot, &other);
    let retained = recorded.min(RETAINED_IDENTITIES);
    let retained_id = (recorded > 0).then(|| identity(recorded - 1));
    let marker_id = (recorded > retained).then(|| identity(0));

    for round in 0..WARMUPS + REPEATS {
        let meta = journal.load(PARTITION).unwrap();
        let sample = Sample {
            case_order: order,
            repeat: (round + 1).saturating_sub(WARMUPS),
            payload_bytes,
            recorded_ids: recorded,
            retained_ids: retained,
            retired_markers: recorded - retained,
            meta_bytes: journal.0.get(meta_key(PARTITION)).unwrap().unwrap().len(),
            pending: meta.pending.is_some(),
        };
        // Warmups use the same operations without writing samples. Read-only
        // groups amortize timer overhead. Owner install/flush use one sample.
        let mut record = |operation, iterations, elapsed| {
            if sample.repeat > 0 {
                sample.write(output, operation, iterations, elapsed);
            }
        };
        record(
            "journal_load",
            LOAD_ITERATIONS,
            timed(LOAD_ITERATIONS, || {
                black_box(journal.load(PARTITION).unwrap());
            }),
        );
        for (get_op, load_get_op, key) in [
            ("get_pending", "load_get_pending", HOT_KEY),
            ("get_materialized", "load_get_materialized", OTHER_KEY),
        ] {
            record(
                get_op,
                GET_ITERATIONS,
                timed(GET_ITERATIONS, || {
                    black_box(get(&journal, black_box(&meta), required, key));
                }),
            );
            record(
                load_get_op,
                LOAD_ITERATIONS,
                timed(LOAD_ITERATIONS, || {
                    let loaded = journal.load(PARTITION).unwrap();
                    black_box(get(&journal, &loaded, required, key));
                }),
            );
        }
        record(
            "readiness",
            LOAD_ITERATIONS,
            timed(LOAD_ITERATIONS, || {
                let meta = journal.load(PARTITION).unwrap();
                black_box(meta.coverage_and_retained_count(Some(required)));
            }),
        );
        if let Some(id) = &retained_id {
            record(
                "owner_full_retry",
                LOAD_ITERATIONS,
                timed(LOAD_ITERATIONS, || {
                    let meta = journal.load(PARTITION).unwrap();
                    assert!(meta.covers(Some(required)));
                    black_box(retained_response(&meta, required, id).unwrap());
                }),
            );
        }
        if let Some(id) = &marker_id {
            record(
                "owner_marker_retry",
                LOAD_ITERATIONS,
                timed(LOAD_ITERATIONS, || {
                    let meta = journal.load(PARTITION).unwrap();
                    assert!(meta.covers(Some(required)));
                    assert!(retained_response(&meta, required, id).is_none());
                    assert!(black_box(meta.identity_retired(Some(required), id)));
                }),
            );
        }
        if recorded == MAX_RECORDED_IDENTITIES {
            let fresh = mutation(Some(required), HOT_KEY, Some(FRESH_ID.to_owned()), &hot);
            let start = Instant::now();
            let result = journal.install(Some(required), fresh, true).unwrap();
            let elapsed = start.elapsed();
            assert!(matches!(result, InstallResult::IdentityCapacity));
            record("owner_fresh_capacity", 1, elapsed);
        }
        let next = mutation(Some(required), HOT_KEY, None, &hot);
        let prefix = next.certificate();
        let (install, flush, total) = install_and_flush(&journal, required, next);
        record("owner_anon_install", 1, install);
        record("owner_anon_flush", 1, flush);
        record("owner_anon_install_and_flush", 1, total);
        required = prefix;
    }
    verify_seed(&journal, required, recorded, &hot, &other);
    verify_id_boundary(output, &journal, required, recorded, &hot);
}

#[test]
#[ignore = "explicit local file-backed journal cost diagnostic"]
fn imap_journal_cost_local() {
    let path = std::env::var_os("HYDRACACHE_IMAP_JOURNAL_COST_JSONL")
        .expect("HYDRACACHE_IMAP_JOURNAL_COST_JSONL must name a new output file");
    let file = OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(path)
        .expect("create a new journal cost JSONL file");
    let mut output = BufWriter::with_capacity(1024 * 1024, file);
    let reverse = std::env::var("HYDRACACHE_IMAP_JOURNAL_COST_REVERSE").as_deref() == Ok("1");
    let mut cases: Vec<_> = PAYLOAD_SIZES
        .into_iter()
        .flat_map(|bytes| COUNTS.into_iter().map(move |count| (count, bytes)))
        .collect();
    if reverse {
        cases.reverse();
    }
    assert_eq!(RETAINED_IDENTITIES, 128);
    assert_eq!(MAX_RECORDED_IDENTITIES, 4096);
    jsonl(
        &mut output,
        serde_json::json!({
            "kind": "config",
            "schema": 1,
            "reverse": reverse,
            "warmups": WARMUPS,
            "repeats": REPEATS,
            "counts": COUNTS,
            "payload_sizes": PAYLOAD_SIZES,
            "debug_assertions": cfg!(debug_assertions),
            "scope": "single partition, warm file-backed sled, opaque IDs, one thread",
            "limitations": [
                "get_* samples covers plus read_entry against already-loaded metadata",
                "load_get_* samples load, covers and read_entry in one interval",
                "readiness samples one load plus coverage_and_retained_count for one partition",
                "anonymous PUT samples journal.install and PendingFlush::flush without the first owner prepare load",
                "retained and retired retries sample the local owner lookup only",
                "no HTTP, HC2, Raft, network, replica acknowledgments, TTL, repair capture, or load concurrency",
                "elapsed_ns is the wall-clock total for iterations, without subtraction or latency gates",
            ],
        }),
    );
    for (order, (count, bytes)) in cases.into_iter().enumerate() {
        run_case(&mut output, order + 1, count, bytes);
    }
    output.flush().unwrap();
}

// Scoped to one fixture journal and PARTITION. A fresh metadata read is
// mandatory for each lookup, under the same assumed lock as the baseline.
#[derive(Default)]
struct ExactMetadata {
    raw: Option<sled::IVec>,
    decoded: PartitionJournal,
}

impl ExactMetadata {
    fn load(&mut self, fresh: sled::Result<Option<sled::IVec>>) -> CacheResult<&PartitionJournal> {
        match fresh {
            Ok(Some(bytes)) => {
                if self.raw.as_deref() != Some(bytes.as_ref()) {
                    *self = Self::default();
                    if bytes.as_ref() == snapshot::INSTALLING {
                        return Err(storage_error("replica snapshot install is incomplete"));
                    }
                    self.decoded = serde_json::from_slice(&bytes).map_err(storage_error)?;
                    self.raw = Some(bytes);
                }
                Ok(&self.decoded)
            }
            Ok(None) => {
                *self = Self::default();
                Ok(&self.decoded)
            }
            Err(error) => {
                *self = Self::default();
                Err(storage_error(error))
            }
        }
    }
}

const EXACT_REPEATS: usize = 10;

fn run_exact_case(
    output: &mut impl Write,
    reverse: bool,
    case_order: usize,
    recorded: usize,
    payload_bytes: usize,
) {
    let path = tempfile::tempdir().unwrap();
    let journal = ValueJournal::open(path.path()).unwrap();
    journal.bind_scope("local", "journal-cost", 1).unwrap();
    let hot: Vec<_> = (0..payload_bytes).map(|i| i as u8).collect();
    let other: Vec<_> = hot.iter().map(|byte| !byte).collect();
    let required = seed(&journal, recorded, &hot, &other);
    verify_seed(&journal, required, recorded, &hot, &other);

    let mut exact = ExactMetadata::default();
    let mut read = |reuse, key| {
        if reuse {
            let meta = exact.load(journal.0.get(meta_key(PARTITION))).unwrap();
            get(&journal, meta, required, key)
        } else {
            let meta = journal.load(PARTITION).unwrap();
            get(&journal, &meta, required, key)
        }
    };
    let operations = [("get_pending", HOT_KEY), ("get_materialized", OTHER_KEY)];
    for (_, key) in operations {
        let baseline = read(false, key);
        let reused = read(true, key);
        assert_eq!(baseline.record, reused.record);
        assert_eq!(baseline.expires_not_before_ms, reused.expires_not_before_ms);
    }
    let meta_bytes = journal.0.get(meta_key(PARTITION)).unwrap().unwrap().len();
    let retained_ids = recorded.min(RETAINED_IDENTITIES);
    let direction = if reverse { "reverse" } else { "forward" };
    for round in 0..WARMUPS + EXACT_REPEATS {
        for (operation_index, (operation, key)) in operations.into_iter().enumerate() {
            // Balance both arm orders per key and phase without an RNG in the interval.
            let exact_first =
                (round + case_order + operation_index + usize::from(reverse)).is_multiple_of(2);
            for (position, reuse) in [exact_first, !exact_first].into_iter().enumerate() {
                let elapsed = timed(LOAD_ITERATIONS, || {
                    black_box(read(reuse, key));
                });
                if round >= WARMUPS {
                    jsonl(
                        output,
                        serde_json::json!({
                            "kind": "sample",
                            "direction": direction,
                            "case_order": case_order,
                            "repeat": round + 1 - WARMUPS,
                            "operation": operation,
                            "arm": if reuse { "exact" } else { "baseline" },
                            "arm_order": position + 1,
                            "iterations": LOAD_ITERATIONS,
                            "elapsed_ns": as_ns(elapsed),
                            "payload_bytes": payload_bytes,
                            "recorded_ids": recorded,
                            "retained_ids": retained_ids,
                            "retired_markers": recorded - retained_ids,
                            "meta_bytes": meta_bytes,
                            "pending": true,
                        }),
                    );
                }
            }
        }
    }
}

#[test]
#[ignore = "explicit local file-backed exact metadata reuse diagnostic"]
fn imap_journal_exact_local() {
    let path = std::env::var_os("HYDRACACHE_IMAP_JOURNAL_EXACT_JSONL")
        .expect("HYDRACACHE_IMAP_JOURNAL_EXACT_JSONL must name a new output file");
    let file = OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(path)
        .expect("create a new exact metadata JSONL file");
    let mut output = BufWriter::with_capacity(1024 * 1024, file);
    let cases: Vec<_> = PAYLOAD_SIZES
        .into_iter()
        .flat_map(|bytes| COUNTS.into_iter().map(move |count| (count, bytes)))
        .collect();
    assert_eq!(RETAINED_IDENTITIES, 128);
    assert_eq!(MAX_RECORDED_IDENTITIES, 4096);
    jsonl(
        &mut output,
        serde_json::json!({
            "kind": "config",
            "schema": 1,
            "directions": ["forward", "reverse"],
            "warmups": WARMUPS,
            "repeats": EXACT_REPEATS,
            "counts": COUNTS,
            "payload_sizes": PAYLOAD_SIZES,
            "debug_assertions": cfg!(debug_assertions),
            "scope": "single partition, warm file-backed sled, opaque IDs, one thread",
            "baseline": "load, covers, read_entry",
            "exact": "fresh metadata get, full byte equality, covers, read_entry",
            "limitations": [
                "the exact arm holds one raw metadata value and one decoded PartitionJournal",
                "the timed interval covers unchanged metadata only, after warming the decoded copy",
                "no mutations, full PUT, full readiness, concurrency, Raft, network or replica acknowledgments",
                "elapsed_ns is the wall-clock total for iterations, without subtraction or latency gates",
            ],
        }),
    );
    for reverse in [false, true] {
        for order in 0..cases.len() {
            let index = if reverse {
                cases.len() - 1 - order
            } else {
                order
            };
            let (recorded, bytes) = cases[index];
            run_exact_case(&mut output, reverse, order + 1, recorded, bytes);
            output.flush().unwrap();
        }
    }
}

#[test]
fn imap_journal_exact_observes_changed_outcome_at_same_prefix() {
    let path = tempfile::tempdir().unwrap();
    let journal = ValueJournal::open(path.path()).unwrap();
    let required = seed(&journal, 1, b"hot", b"other");
    let key = meta_key(PARTITION);
    let id = identity(0);
    let mut exact = ExactMetadata::default();
    let stale = journal.load(PARTITION).unwrap();
    let original = journal.0.get(key).unwrap().unwrap();
    let first = exact.load(journal.0.get(key)).unwrap();
    assert_eq!(
        retained_response(first, required, &id),
        retained_response(&stale, required, &id)
    );

    // Keep both prefixes and the encoded length unchanged. A repair or a
    // change in the outcome map cannot be detected from those fields alone.
    let mut changed = journal.load(PARTITION).unwrap();
    let Some(StoredDecision::Certified { decision, .. }) = changed.outcomes.get_mut(&id) else {
        panic!("expected a certified outcome on the seeded image");
    };
    decision.request = [43; 32];
    let bytes = serde_json::to_vec(&changed).unwrap();
    assert_eq!(original.len(), bytes.len());
    assert_ne!(original.as_ref(), bytes.as_slice());
    journal.0.insert(key, bytes).unwrap();

    let current = exact.load(journal.0.get(key)).unwrap();
    assert_eq!(stale.visible, current.visible);
    assert_eq!(stale.pending, current.pending);
    assert!(stale.covers(Some(required)));
    assert!(current.covers(Some(required)));
    assert!(retained_response(&stale, required, &id).is_some());
    assert_eq!(retained_response(current, required, &id), None);
    let baseline = journal.load(PARTITION).unwrap();
    assert_eq!(retained_response(&baseline, required, &id), None);
}

#[test]
fn imap_journal_exact_revalidates_pending_and_invalidates_on_read_failure() {
    let path = tempfile::tempdir().unwrap();
    let journal = ValueJournal::open(path.path()).unwrap();
    let old_pending = seed(&journal, 0, b"hot", b"other");
    let key = meta_key(PARTITION);
    let mut exact = ExactMetadata::default();
    let stale = journal.load(PARTITION).unwrap();
    let visible = stale.visible.unwrap();
    assert!(exact
        .load(journal.0.get(key))
        .unwrap()
        .covers(Some(old_pending)));

    // The local pending from an earlier epoch can be replaced while the
    // materialized prefix stays fixed. A stale copy would still cover it.
    let mut next = mutation(Some(visible), HOT_KEY, None, b"new");
    next.record = next_record(
        PARTITION,
        ClusterEpoch::new(4),
        Some(visible),
        Some(b"new".to_vec()),
    )
    .unwrap();
    let new_pending = next.certificate();
    install_and_flush(&journal, visible, next);
    let current = exact.load(journal.0.get(key)).unwrap();
    let baseline = journal.load(PARTITION).unwrap();
    assert_eq!(current.visible, stale.visible);
    assert_eq!(current.pending, baseline.pending);
    assert!(stale.covers(Some(old_pending)));
    assert!(!current.covers(Some(old_pending)));
    assert_eq!(
        get(&journal, current, new_pending, HOT_KEY).value(),
        Some(b"new".as_slice())
    );

    let raw = journal.0.get(key).unwrap().unwrap();
    for rejected in [snapshot::INSTALLING, b"malformed"] {
        journal.0.insert(key, rejected).unwrap();
        let expected = journal.load(PARTITION).unwrap_err();
        let failed = exact.load(journal.0.get(key)).unwrap_err();
        assert_eq!(expected.to_string(), failed.to_string());
        assert!(exact.raw.is_none());
        assert!(!exact.decoded.covers(Some(new_pending)));
        journal.0.insert(key, raw.clone()).unwrap();
        assert!(exact
            .load(journal.0.get(key))
            .unwrap()
            .covers(Some(new_pending)));
    }

    let io_error = sled::Error::Io(std::io::Error::other("injected metadata read failure"));
    let expected = storage_error(&io_error);
    assert_eq!(
        exact.load(Err(io_error)).unwrap_err().to_string(),
        expected.to_string()
    );
    assert!(exact.raw.is_none());
    assert!(!exact.decoded.covers(Some(new_pending)));
    assert!(exact
        .load(journal.0.get(key))
        .unwrap()
        .covers(Some(new_pending)));

    journal.0.remove(key).unwrap();
    let missing = exact.load(journal.0.get(key)).unwrap();
    assert!(missing.covers(None));
    assert!(!missing.covers(Some(new_pending)));
    assert!(exact.raw.is_none());
}

#[test]
fn last_opaque_id_survives_reopen_and_the_next_refusal() {
    let path = tempfile::tempdir().unwrap();
    let open = || {
        let journal = ValueJournal::open(path.path()).unwrap();
        journal.bind_scope("local", "journal-cost", 1).unwrap();
        journal
    };
    let journal = open();
    let prior = seed(&journal, MAX_RECORDED_IDENTITIES - 1, b"hot", b"other");
    let oldest = identity(MAX_RECORDED_IDENTITIES - 1 - RETAINED_IDENTITIES);
    let previous = journal.load(PARTITION).unwrap();
    assert!(previous.retained(Some(prior), &oldest).is_some());
    let last = mutation(Some(prior), HOT_KEY, Some(FRESH_ID.to_owned()), b"last");
    let committed = last.certificate();
    install_and_flush(&journal, prior, last);
    drop(journal);

    let journal = open();
    let before = journal.0.get(meta_key(PARTITION)).unwrap().unwrap();
    let overflow = mutation(Some(committed), HOT_KEY, Some("extra".into()), b"extra");
    let refused = overflow.certificate();
    assert!(matches!(
        journal.install(Some(committed), overflow, true).unwrap(),
        InstallResult::IdentityCapacity
    ));
    assert_eq!(journal.0.get(meta_key(PARTITION)).unwrap().unwrap(), before);
    let meta = journal.load(PARTITION).unwrap();
    assert!(meta.covers(Some(committed)));
    assert!(!meta.covers(Some(refused)));
    assert_eq!(meta.outcomes.len(), MAX_RECORDED_IDENTITIES - 1);
    assert_eq!(
        meta.coverage_and_retained_count(Some(committed)),
        (true, RETAINED_IDENTITIES)
    );
    assert_eq!(
        retained_response(&meta, committed, FRESH_ID),
        Some((ClientResponse::Stored, Some(committed)))
    );
    assert!(meta.identity_retired(Some(committed), &identity(0)));
    assert!(meta.identity_retired(Some(committed), &oldest));
    assert!(meta.retained(Some(committed), &oldest).is_none());
    assert_eq!(
        get(&journal, &meta, committed, HOT_KEY).value(),
        Some(b"last".as_slice())
    );
}
