use std::fs::{File, OpenOptions};
use std::io::{self, Write};

use serde_json::{json, Value};
use tokio::time::{sleep, Instant};

use super::*;
use imap_hc2_campaign::{observe_certified_pair, owner_checkpoint, ReplicaCheckpoint};

#[path = "imap_m3_writer.rs"]
mod writer;

#[cfg(feature = "od7-read-trace")]
#[path = "imap_m3_history.rs"]
mod history;

#[path = "imap_m3_clean_audit.rs"]
mod clean_audit;

#[cfg(target_os = "linux")]
#[path = "imap_m3_clean.rs"]
mod clean;

#[cfg(feature = "od7-read-trace")]
#[path = "imap_m3_read_index_trace.rs"]
mod read_index_trace;

#[cfg(feature = "od7-read-trace")]
#[path = "imap_m3_epoch_store.rs"]
mod epoch_store;

#[cfg(feature = "od7-read-trace")]
#[path = "imap_m3_bundle.rs"]
mod bundle;

const DRAIN_MS: u64 = 30_000;
#[cfg(any(target_os = "linux", feature = "od7-read-trace"))]
const PORTS: [u16; 12] = [
    32610, 32929, 32502, 32613, 32614, 32615, 32616, 32617, 32618, 32619, 32620, 32621,
];
const MAX_ATTEMPTS: u64 = 8_192;

#[cfg(any(target_os = "linux", feature = "od7-read-trace"))]
fn writer_generation(slot: u8) -> u64 {
    75100 + u64::from(slot)
}

#[cfg(any(target_os = "linux", feature = "od7-read-trace"))]
fn writer_ingress(slot: u8, forward: bool) -> u8 {
    if forward {
        3 - slot
    } else {
        slot
    }
}
const BLOCKED_CHUNK: u32 = 1;
const LOG_PREFIXES: &[&str] = &[
    "HYDRACACHE_IMAP_SNAPSHOT ",
    "HYDRACACHE_IMAP_EVACUATION ",
    "HYDRACACHE_IMAP_DRAIN ",
    "HYDRACACHE_IMAP_PRIMARY_WAVE ",
    "HYDRACACHE_IMAP_REPLICA_FAILED ",
    "HYDRACACHE_TEST_RAFT_OUTBOUND_FAULT_HIT ",
];

#[derive(Clone, Copy, PartialEq, Eq)]
enum Hold {
    None,
    ReleaseAt(u64),
    UntilTimeout,
}

struct Evidence {
    root: PathBuf,
    trace: File,
    started: Instant,
    finished: bool,
    #[cfg(feature = "od7-read-trace")]
    bundled: bool,
}

impl Evidence {
    fn new(root: PathBuf) -> Self {
        assert!(root.is_absolute(), "use an absolute HYDRACACHE_M3_DIR");
        std::fs::create_dir(&root).expect("M3 requires a fresh evidence directory");
        let trace = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(root.join("timeline.jsonl"))
            .unwrap();
        Self {
            root,
            trace,
            started: Instant::now(),
            finished: false,
            #[cfg(feature = "od7-read-trace")]
            bundled: false,
        }
    }

    fn record(&mut self, stage: &str, data: Value) {
        self.try_record(stage, data).unwrap();
    }

    fn try_record(&mut self, stage: &str, data: Value) -> io::Result<()> {
        writeln!(
            self.trace,
            "{}",
            json!({"elapsed_ms": self.started.elapsed().as_millis(), "stage": stage, "data": data})
        )?;
        self.trace.sync_data()
    }

    #[cfg(feature = "od7-read-trace")]
    fn finish_bundle(&mut self, writers: usize, verdict: Value) -> io::Result<bool> {
        let link = json!({"verdict":bundle::VERDICT});
        self.try_record("clean_result", link.clone())?;
        self.try_record("complete", link)?;
        let passed = verdict["passed"] == true;
        bundle::seal(&self.root, writers, verdict)?;
        self.finished = true;
        Ok(passed)
    }

    fn preserve(&self) -> io::Result<()> {
        #[cfg(feature = "od7-read-trace")]
        if self.bundled {
            return bundle::preserve_partial(&self.root);
        }
        self.preserve_legacy(&self.root.join("timeline.jsonl"))
    }

    fn preserve_legacy(&self, timeline: &Path) -> io::Result<()> {
        let mut files = vec![String::from("timeline.jsonl")];
        for name in [
            "writer-1.jsonl",
            "writer-2.jsonl",
            "admin-response.body",
            "m3-read-index.json",
        ] {
            if self.root.join(name).is_file() {
                files.push(name.to_owned());
            }
        }
        for slot in 0..3 {
            let name = format!("member-{slot}.stages.log");
            let raw = self.root.join(format!("processes/member-{slot}.log"));
            if !raw.is_file() {
                continue;
            }
            let content = std::fs::read_to_string(raw)?;
            let relevant = content
                .lines()
                .filter(|line| LOG_PREFIXES.iter().any(|prefix| line.starts_with(prefix)))
                .map(|line| format!("{line}\n"))
                .collect::<String>();
            std::fs::write(self.root.join(&name), relevant)?;
            files.push(name);
        }
        let mut manifest = String::new();
        for name in files {
            let data = if name == "timeline.jsonl" {
                std::fs::read(timeline)?
            } else {
                std::fs::read(self.root.join(&name))?
            };
            manifest.push_str(&format!("{}  {name}\n", sha256_hex(&data)));
        }
        std::fs::write(self.root.join("SHA256SUMS"), manifest)
    }

    #[cfg(target_os = "linux")]
    #[cfg(not(feature = "od7-read-trace"))]
    fn finish_legacy_clean(&mut self, result: Value, status: Option<u16>) -> io::Result<()> {
        let timeline = self.root.join("timeline.jsonl");
        let mut pending = tempfile::NamedTempFile::new_in(&self.root)?;
        io::copy(&mut File::open(&timeline)?, &mut pending)?;
        for (stage, data) in [
            ("clean_result", result),
            ("complete", json!({"status":status})),
        ] {
            writeln!(
                pending,
                "{}",
                json!({"stage":stage, "elapsed_ms":self.started.elapsed().as_millis(), "data":data})
            )?;
        }
        pending.as_file().sync_all()?;
        self.preserve_legacy(pending.path())?;
        pending.persist(timeline).map_err(|error| error.error)?;
        self.finished = true;
        Ok(())
    }
}

impl Drop for Evidence {
    fn drop(&mut self) {
        if self.finished {
            return;
        }
        // The cluster is dropped first, including its local process guards.
        let _ = writeln!(
            self.trace,
            "{}",
            json!({"stage":"incomplete","elapsed_ms":self.started.elapsed().as_millis()})
        );
        let _ = self.trace.sync_data();
        #[cfg(feature = "od7-read-trace")]
        if self.bundled {
            if !self.root.join(bundle::RAFT).exists() {
                let _ = bundle::export_logs(&self.root, &bundle::process_root(&self.root), None);
            }
            let _ = bundle::mark_incomplete(&self.root);
        }
        if let Err(error) = self.preserve() {
            eprintln!("M3 incomplete evidence collection: {error}");
        }
    }
}

fn fixture_number(name: &str, default: usize, max: usize) -> usize {
    let number = match std::env::var(name) {
        Ok(raw) => raw.parse().unwrap_or_else(|_| panic!("invalid {name}")),
        Err(std::env::VarError::NotPresent) => default,
        Err(error) => panic!("could not read {name}: {error}"),
    };
    assert!(number <= max, "{name} exceeds {max}");
    number
}

fn set_chunk_drop(cluster: &MemberCluster, generation: u64, index: u32) {
    cluster.spec.set_outbound_fault(
        0,
        2,
        generation,
        Some(json!({"kind":"value_chunk_drop", "index": index})),
    );
}

fn has_fault_hit(log: &str, generation: u64, index: u32) -> bool {
    let prefix = format!("HYDRACACHE_TEST_RAFT_OUTBOUND_FAULT_HIT generation={generation} ");
    let suffix = format!(" action=ValueChunkDrop {{ index: {index} }}");
    log.lines()
        .any(|line| line.starts_with(&prefix) && line.ends_with(&suffix))
}

fn snapshot_stage(line: &str, stage: &str, partition: u32) -> bool {
    line.starts_with(&format!(
        "HYDRACACHE_IMAP_SNAPSHOT stage={stage} partition={partition} "
    ))
}

#[cfg(any(target_os = "linux", feature = "od7-read-trace"))]
const RESERVE_BYTES: u64 = 64 * 1024 * 1024;
#[cfg(any(target_os = "linux", feature = "od7-read-trace"))]
const IMAGE_WORK_BYTES: u64 = 8 * 1024 * 1024;
#[cfg(any(target_os = "linux", feature = "od7-read-trace"))]
const SEED_BYTES: usize = 96 * 1024;
#[cfg(any(target_os = "linux", feature = "od7-read-trace"))]
const STAGES: [&str; 5] = [
    "ownership",
    "hc2_resources",
    "raft_leave",
    "readiness",
    "services",
];

#[cfg(any(target_os = "linux", feature = "od7-read-trace"))]
fn field<'a>(line: &'a str, key: &str) -> Option<&'a str> {
    line.split_whitespace().find_map(|part| {
        let (name, value) = part.split_once('=')?;
        (name == key).then_some(value)
    })
}

#[cfg(any(target_os = "linux", feature = "od7-read-trace"))]
fn check_stages(
    samples: &[Value],
    partition: u32,
    source_image: &str,
    expected_bytes: u64,
) -> Value {
    let mut drain = Vec::new();
    let mut snapshots = Vec::new();
    let mut active_epoch = None;
    let mut encoded_bytes = None;
    let mut cursor = 0;
    let mut cursor_regressed = false;
    let mut cursor_missing = false;
    let mut image_mismatch = false;
    let mut fault_hits = 0;
    let mut moved_at_us = 0;
    let mut max_observed_gap_us = 0;
    for sample in samples {
        let line = sample["line"].as_str().unwrap();
        fault_hits += usize::from(line.starts_with("HYDRACACHE_TEST_RAFT_OUTBOUND_FAULT_HIT "));
        if sample["slot"] != 0 {
            continue;
        }
        let stage = field(line, "stage");
        let mut movement = line.starts_with("HYDRACACHE_IMAP_DRAIN ");
        if movement && field(line, "complete") == Some("true") {
            drain.push(stage.unwrap_or_default());
        }
        if line.starts_with("HYDRACACHE_IMAP_SNAPSHOT ") {
            image_mismatch |= field(line, "partition").and_then(|part| part.parse().ok())
                != Some(partition)
                || field(line, "image") != Some(source_image);
            let epoch = field(line, "epoch").and_then(|epoch| epoch.parse::<u64>().ok());
            let bytes = field(line, "bytes").and_then(|bytes| bytes.parse::<u64>().ok());
            image_mismatch |= epoch.is_none() || active_epoch.is_some() && active_epoch != epoch;
            image_mismatch |= bytes != Some(expected_bytes);
            active_epoch = epoch;
            encoded_bytes = bytes;
            let next = field(line, "next_chunk").and_then(|next| next.parse::<u64>().ok());
            cursor_missing |= next.is_none();
            if let Some(next) = next {
                cursor_regressed |= next < cursor;
                movement = next > cursor
                    || stage.is_some_and(|stage| ["installed", "activated"].contains(&stage));
                cursor = next;
            }
            if let Some(stage) = stage {
                snapshots.push(stage);
            }
        }
        if movement {
            let observed_us = sample["since_post_us"].as_u64().unwrap();
            max_observed_gap_us = max_observed_gap_us.max(observed_us.saturating_sub(moved_at_us));
            moved_at_us = observed_us;
        }
    }
    let mut sequence = snapshots.iter();
    let ordered_snapshot = ["resume", "chunk_staged", "installed", "activated"]
        .iter()
        .all(|expected| sequence.any(|stage| stage == expected));
    json!({
        "drain_stages_completed":drain, "snapshot_stages":snapshots, "fault_hits":fault_hits,
        "source_epoch":active_epoch,"encoded_image_bytes":encoded_bytes,"cursor_regressed":cursor_regressed,
        "cursor_missing":cursor_missing,
        "image_mismatch":image_mismatch,"observed_max_progress_gap_us":max_observed_gap_us,
        "last_progress_observed_us":moved_at_us,
        "passed":drain == STAGES && ordered_snapshot && !cursor_regressed && !cursor_missing
            && !image_mismatch && fault_hits == 0
    })
}

#[cfg(feature = "od7-read-trace")]
#[test]
fn plan027_6e_review2_every_snapshot_row_needs_its_cursor() {
    let report = |changed: &str, cursor: &str| {
        let drain =
            STAGES.map(|stage| format!("HYDRACACHE_IMAP_DRAIN stage={stage} complete=true"));
        let copy = ["resume", "chunk_staged", "installed", "activated"].map(|stage| {
            let cursor = if stage == changed { cursor } else { "next_chunk=1" };
            let cursor = if stage == "resume" && stage != changed {
                "next_chunk=0"
            } else {
                cursor
            };
            format!("HYDRACACHE_IMAP_SNAPSHOT stage={stage} partition=7 epoch=5 {cursor} bytes=9 image=ab")
        });
        let samples: Vec<_> = drain
            .iter()
            .chain(&copy)
            .map(|line| json!({"slot":0,"since_post_us":1,"line":line}))
            .collect();
        check_stages(&samples, 7, "ab", 9)
    };
    assert_eq!(report("", "")["passed"], true);
    for stage in ["resume", "chunk_staged", "installed", "activated"] {
        for cursor in ["", "next_chunk=x"] {
            let changed = report(stage, cursor);
            assert_eq!(changed["passed"], false, "{stage} {cursor}");
            assert_eq!(changed["cursor_missing"], true, "{stage} {cursor}");
        }
    }
}

fn assert_completed_resume(log: &str, release_offset: usize, partition: u32) {
    let lines: Vec<_> = log.split_inclusive('\n').collect();
    let hit = lines
        .iter()
        .rposition(|line| has_fault_hit(line, 2, BLOCKED_CHUNK))
        .expect("recorded chunk 1 fault");
    let resume = lines
        .iter()
        .rposition(|line| snapshot_stage(line, "resume", partition))
        .expect("final resume of the first image");
    assert!(hit < resume && lines[resume].contains("next_chunk=1 "));
    let epoch = lines[resume]
        .split_whitespace()
        .find(|field| field.starts_with("epoch="))
        .expect("snapshot epoch");
    let stage_matches = |line: &str, stage: &str| {
        snapshot_stage(line, stage, partition)
            && line.split_whitespace().any(|field| field == epoch)
    };
    let resume_end: usize = lines[..=resume].iter().map(|line| line.len()).sum();
    let eligible = &log[release_offset.max(resume_end)..];
    let mut stages = eligible.lines();
    assert!(
        stages.any(|line| stage_matches(line, "chunk_staged") && line.contains("next_chunk=2 ")),
        "the resumed transfer must stage chunk 1 after the release"
    );
    assert!(
        stages.any(|line| stage_matches(line, "installed")),
        "the resumed image must install"
    );
    assert!(
        stages.any(|line| stage_matches(line, "activated")),
        "the resumed image must activate"
    );
}

fn first_copy_partitions(cluster: &MemberCluster, count: usize) -> Vec<u32> {
    let members = placement_members(&cluster.spec.names);
    let selected: Vec<_> = (0..D2_PARTITION_COUNT.get())
        .filter(|id| {
            let placement = RendezvousClusterOwnership
                .replicas_for_key(&format!("partition-{id}"), &members, 2)
                .unwrap();
            placement.primary == members[0].node_id
                && placement.backups == [members[1].node_id.clone()]
        })
        .take(count)
        .collect();
    assert_eq!(selected.len(), count);
    selected
}

struct CopySeed {
    partition: u32,
    key: Bytes,
    value: Bytes,
    before: ReplicaCheckpoint,
}

fn scoped_request(epoch: u64, nonce: &str) -> Option<RequestOptions> {
    Some(RequestOptions {
        timeout: Duration::from_secs(4),
        idempotency_key: Bytes::from(format!("w10e:{epoch}:{nonce}")),
    })
}

async fn seed_copy(
    cluster: &MemberCluster,
    http: &reqwest::Client,
    partition: u32,
    value: Bytes,
    epoch: u64,
    evidence: &mut Evidence,
) -> CopySeed {
    let key = cluster.pick_key(
        0,
        Some(1),
        |n| format!("m3/copy/{n}").into_bytes(),
        |candidate| candidate.value() == partition,
    );
    let result = cluster.clients[1]
        .put(
            key.clone(),
            value.clone(),
            None,
            scoped_request(epoch, &format!("m3-copy-{partition}")),
        )
        .await;
    assert!(
        result.as_ref().is_ok_and(|reply| reply.applied),
        "copy seed {partition}: {result:?}"
    );
    let before = owner_checkpoint(http, &cluster.spec, [0, 1], partition, 1, 0).await;
    assert_eq!(before.rows(), 1);
    evidence.record(
        "copy_seed",
        json!({
            "partition": partition, "rows":before.rows(), "version":1,
            "epoch":before.epoch(), "value_bytes":value.len(), "value_sha256":sha256_hex(&value)
        }),
    );
    CopySeed {
        partition,
        key,
        value,
        before,
    }
}

async fn prefill(
    cluster: &MemberCluster,
    http: &reqwest::Client,
    history: usize,
    extra_keys: usize,
    second_copy: bool,
    epoch: u64,
    evidence: &mut Evidence,
) {
    let scope = fixture_imap_scope();
    let key = cluster.key_for(1, Some(2), "m3/history/");
    let (partition, _) = scope.locate(key.to_vec()).unwrap();
    let started = Instant::now();
    let client = &cluster.clients[1];
    let mut confirmed = 0u64;
    for update in 0..history {
        let value = Bytes::from(update.to_le_bytes().to_vec());
        let result = client.put(key.clone(), value, None, None).await;
        if update % 256 == 0 || !result.as_ref().is_ok_and(|reply| reply.applied) {
            evidence.record(
                "prefill_progress",
                json!({
                    "partition": partition.value(),
                    "confirmed": confirmed,
                    "prefill_ms": started.elapsed().as_millis(),
                    "error_code": result.as_ref().err().map(|error| format!("{:?}", error.code()))
                }),
            );
        }
        assert!(
            result.as_ref().is_ok_and(|reply| reply.applied),
            "M3 repeat-key prefill stopped at {confirmed}: {result:?}"
        );
        confirmed += 1;
    }
    // Load the surviving partition independently of the size and order
    // of the departing member's images.
    let mut remaining = extra_keys;
    for candidate in 0..2_000_000 {
        if remaining == 0 {
            break;
        }
        let extra = format!("m3/rows/{candidate}").into_bytes();
        if scope.locate(extra.clone()).unwrap().0 != partition {
            continue;
        }
        let result = client
            .put(Bytes::from(extra), Bytes::from_static(b"row"), None, None)
            .await;
        if !result.as_ref().is_ok_and(|reply| reply.applied) {
            evidence.record(
                "prefill_row_failed",
                json!({
                    "partition": partition.value(), "confirmed": confirmed,
                    "remaining": remaining, "prefill_ms": started.elapsed().as_millis(),
                    "error_code": result.as_ref().err().map(|error| format!("{:?}", error.code()))
                }),
            );
            panic!("M3 row prefill stopped at {confirmed}: {result:?}");
        }
        confirmed += 1;
        remaining -= 1;
    }
    assert_eq!(
        remaining, 0,
        "could not select enough keys for the partition"
    );
    let probe = Bytes::from_static(b"history-end");
    let result = client
        .put(
            key.clone(),
            probe.clone(),
            None,
            scoped_request(epoch, "m3-history-end"),
        )
        .await;
    if !result.as_ref().is_ok_and(|reply| reply.applied) {
        evidence.record(
            "prefill_probe_failed",
            json!({
                "confirmed": confirmed,
                "error_code": result.as_ref().err().map(|error| format!("{:?}", error.code()))
            }),
        );
        panic!("M3 prefill did not certify the copy probe: {result:?}");
    }
    confirmed += 1;
    let history_cut =
        owner_checkpoint(http, &cluster.spec, [1, 2], partition.value(), confirmed, 0).await;
    assert_eq!(history_cut.rows(), extra_keys + 1);
    evidence.record(
        "prefill_complete",
        json!({
            "partition": partition.value(),
            "version": confirmed,
            "rows": history_cut.rows(),
            "prefill_ms": started.elapsed().as_millis(),
            "probe_sha256": sha256_hex(&probe)
        }),
    );
    if second_copy {
        // The planner orders certified partitions by ID and prefers the
        // survivor with fewer certified primaries. Establish counts 3:0
        // on slots 1:2, so both departing images target slot 2.
        let mut occupied = vec![partition];
        for i in 0..2 {
            let key = cluster.pick_key(
                1,
                Some(2),
                |n| format!("m3/ranking/{i}/{n}").into_bytes(),
                |candidate| !occupied.contains(&candidate),
            );
            let (rank_partition, _) = scope.locate(key.to_vec()).unwrap();
            let result = client
                .put(
                    key,
                    Bytes::from_static(b"rank"),
                    None,
                    scoped_request(epoch, &format!("m3-ranking-{i}")),
                )
                .await;
            assert!(
                result.as_ref().is_ok_and(|reply| reply.applied),
                "ranking seed: {result:?}"
            );
            owner_checkpoint(http, &cluster.spec, [1, 2], rank_partition.value(), 1, 0).await;
            occupied.push(rank_partition);
            evidence.record(
                "survivor_ranking_seed",
                json!({"partition":rank_partition.value()}),
            );
        }
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
#[ignore = "explicit local three-process M3 drain diagnostic"]
async fn imap_m3_drain_diagnostic() {
    assert!(w10h_enabled(), "set HYDRACACHE_RUN_DAEMON_PROCESS_E2E=1");
    let _guard = async_daemon_process_guard().await;
    let root = PathBuf::from(std::env::var_os("HYDRACACHE_M3_DIR").expect("set HYDRACACHE_M3_DIR"));
    let hold = match std::env::var("HYDRACACHE_M3_HOLD").as_deref() {
        Ok("timeout") => Hold::UntilTimeout,
        Ok("0") | Err(_) => Hold::None,
        Ok(at) => {
            let at = at.parse::<u64>().expect("invalid HYDRACACHE_M3_HOLD");
            assert!((1..DRAIN_MS).contains(&at));
            Hold::ReleaseAt(at)
        }
    };
    let history = fixture_number("HYDRACACHE_M3_HISTORY", 0, 40_000);
    let extra_keys = fixture_number("HYDRACACHE_M3_EXTRA_KEYS", 0, 4_400);
    let second_copy = fixture_number("HYDRACACHE_M3_SECOND_COPY", 0, 1) == 1;
    let clear_on_release = fixture_number("HYDRACACHE_M3_CLEAR_ON_RELEASE", 0, 1) == 1;
    let second_timeout = fixture_number("HYDRACACHE_M3_EXPECT_SECOND_TIMEOUT", 0, 1) == 1;
    assert!(!clear_on_release || matches!(hold, Hold::ReleaseAt(_)));
    assert!(
        !second_timeout || (second_copy && !clear_on_release && matches!(hold, Hold::ReleaseAt(_)))
    );
    if std::env::var_os("HYDRACACHE_M3_WRITERS").is_some() {
        let writers = fixture_number("HYDRACACHE_M3_WRITERS", 0, 2);
        assert!(
            hold == Hold::None && history == 0 && extra_keys == 0 && !second_copy,
            "clean M3 requires the fixed single-image fixture"
        );
        #[cfg(target_os = "linux")]
        {
            clean::run(root, writers).await;
            return;
        }
        #[cfg(not(target_os = "linux"))]
        panic!("the clean M3 fixture with {writers} writers requires Linux fixed owners");
    }
    assert_ne!(
        std::env::var("HYDRACACHE_M3_FORWARD_WRITERS").as_deref(),
        Ok("1"),
        "HYDRACACHE_M3_FORWARD_WRITERS requires clean M3"
    );
    let mut evidence = Evidence::new(root);
    evidence.record("registration", json!({
        "history": history, "extra_keys": extra_keys, "drain_ms": DRAIN_MS,
        "second_copy":second_copy, "clear_on_release":clear_on_release, "expect_second_timeout":second_timeout,
        "mode": match hold {
            Hold::None => "baseline",
            Hold::ReleaseAt(_) => "released",
            Hold::UntilTimeout => "held_until_timeout",
        },
        "release_offset_ms": match hold { Hold::ReleaseAt(at) => Some(at), _ => None },
        "daemon_sha256": imap_hc2_campaign::digest_file(Path::new(env!("CARGO_BIN_EXE_hydracache-server"))).unwrap(),
        "runner_sha256": imap_hc2_campaign::digest_file(&std::env::current_exe().unwrap()).unwrap()
    }));
    let mut cluster = MemberCluster::start_fixture(
        "m3-local",
        &pki(),
        MemberOptions {
            artifact_root: Some(evidence.root.join("processes")),
            interrupt_copy: true,
            drain_timeout_ms: Some(DRAIN_MS),
            minimum_survivor_partitions: if second_copy { 3 } else { 1 },
            ..Default::default()
        },
    )
    .await;
    evidence.record("members_ready", json!({"slots": 3}));
    let http = w10h_http();
    let ready = wait_cluster_imap(&http, cluster.spec.addresses[7], |body| {
        body["ready"] == true && cluster_imap_members(body).len() == 3
    })
    .await;
    let epoch = ready["epoch"].as_u64().unwrap();
    prefill(
        &cluster,
        &http,
        history,
        extra_keys,
        second_copy,
        epoch,
        &mut evidence,
    )
    .await;
    let partitions = first_copy_partitions(&cluster, 1 + usize::from(second_copy));
    let partition = partitions[0];
    let mut copies = Vec::new();
    for (i, &id) in partitions.iter().enumerate() {
        let value = if i == 0 {
            Bytes::from(vec![0x5a; 96 * 1024])
        } else {
            Bytes::from_static(b"second-copy")
        };
        copies.push(seed_copy(&cluster, &http, id, value, epoch, &mut evidence).await);
    }
    evidence.record(
        "before_drain",
        json!({"partitions":partitions,"epoch":copies[0].before.epoch()}),
    );

    if hold != Hold::None {
        set_chunk_drop(&cluster, 2, BLOCKED_CHUNK);
    }
    let log_path = cluster.spec.root.join("member-0.log");
    let [departing, surviving] = [6, 7].map(|index| cluster.spec.addresses[index]);
    let log_before_post = std::fs::read_to_string(&log_path).unwrap().len();
    evidence.record("admin_post", json!({"partition": partition}));
    let posted = Instant::now();
    let request = w10h_admin(http.post(format!("http://{departing}{ADMIN_DRAIN_PATH}"))).send();
    tokio::pin!(request);
    let mut hit = false;
    let mut release_offset = None;
    let mut hit_before_release = false;
    let reply = loop {
        tokio::select! {
            response = &mut request => break response,
            _ = sleep(Duration::from_millis(25)) => {
                if hold == Hold::None {
                    continue;
                }
                if !hit && has_fault_hit(&std::fs::read_to_string(&log_path).unwrap()[log_before_post..], 2, BLOCKED_CHUNK) {
                    hit = true;
                    evidence.record("chunk_hit", json!({
                        "since_post_ms":posted.elapsed().as_millis(), "chunk":BLOCKED_CHUNK
                    }));
                }
                if let Hold::ReleaseAt(at) = hold {
                    if release_offset.is_none() && posted.elapsed() >= Duration::from_millis(at) {
                        // Leave chunk 0 blocked so a restart from scratch cannot
                        // masquerade as resumption from chunk 1.
                        let before_release = std::fs::read_to_string(&log_path).unwrap().len();
                        if clear_on_release {
                            cluster.spec.set_outbound_fault(0, 2, 3, None);
                        } else {
                            set_chunk_drop(&cluster, 3, 0);
                        }
                        release_offset = Some(before_release - log_before_post);
                        hit_before_release = hit;
                        evidence.record("chunk_released", json!({
                            "since_post_ms":posted.elapsed().as_millis(),
                            "log_offset_before_release":before_release,
                            "hit_before_release":hit, "new_blocked_chunk":(!clear_on_release).then_some(0)
                        }));
                    }
                }
            }
        }
    }.unwrap();
    let response_time = posted.elapsed();
    let status = reply.status().as_u16();
    let body = reply.json::<Value>().await.unwrap();
    evidence.record(
        "admin_response",
        json!({
            "status": status, "since_post_ms":response_time.as_millis(), "body":body
        }),
    );
    let current_log = std::fs::read_to_string(&log_path).unwrap();
    let log = &current_log[log_before_post..];
    if matches!(hold, Hold::ReleaseAt(_)) {
        assert!(
            hit_before_release,
            "no chunk 1 hit within the registered hold"
        );
        assert_completed_resume(log, release_offset.expect("registered release"), partition);
    }
    if hold == Hold::UntilTimeout || second_timeout {
        assert!(hit, "HTTP outcome lacked a fault-hit receipt");
        assert_eq!(status, 504);
        assert_eq!(body["drain"]["timed_out"], true);
        assert!(log.contains("HYDRACACHE_IMAP_DRAIN stage=ownership complete=false"));
        assert!(!log.contains("HYDRACACHE_IMAP_DRAIN stage=raft_leave"));
        assert!(response_time >= Duration::from_millis(DRAIN_MS));
        let (blocked, generation, index) = if second_timeout {
            (partitions[1], 3, 0)
        } else {
            (partition, 2, BLOCKED_CHUNK)
        };
        let cursor = format!("next_chunk={index} ");
        let refusal = format!("test raft outbound fault generation {generation} dropped message");
        let attempts = log
            .lines()
            .skip_while(|line| !has_fault_hit(line, generation, index))
            .take_while(|line| !line.starts_with("HYDRACACHE_IMAP_DRAIN stage=ownership"));
        let mut retries = 0;
        let mut logged_refusals = 0;
        for line in attempts {
            if snapshot_stage(line, "resume", blocked) {
                assert!(line.contains(&cursor));
                retries += 1;
            }
            if line.contains(&refusal) {
                logged_refusals += 1;
            }
            for stage in ["chunk_staged", "installed", "activated"] {
                assert!(!snapshot_stage(line, stage, blocked));
            }
        }
        assert!(
            retries > 0 && logged_refusals > 1,
            "missing repeated refusals"
        );
        evidence.record(
            "held_copy_blocked",
            json!({"partition":blocked,"chunk":index,"retries":retries,"logged_refusals":logged_refusals}),
        );
        if second_timeout {
            let activated = log
                .find(&format!(
                    "HYDRACACHE_IMAP_SNAPSHOT stage=activated partition={partition} "
                ))
                .expect("first image activation");
            let second_resume = log
                .find(&format!(
                    "HYDRACACHE_IMAP_SNAPSHOT stage=resume partition={} ",
                    partitions[1]
                ))
                .expect("second image attempt");
            let second_hit = log
                .find("HYDRACACHE_TEST_RAFT_OUTBOUND_FAULT_HIT generation=3 ")
                .expect("second image fault");
            assert!(activated < second_resume && second_resume < second_hit);
            assert!(log[second_resume..second_hit]
                .lines()
                .next()
                .unwrap()
                .contains("next_chunk=0 "));
            assert!(
                has_fault_hit(log, 3, 0),
                "second image never attempted chunk 0"
            );
            assert!(!log.contains(&format!(
                "HYDRACACHE_IMAP_SNAPSHOT stage=activated partition={} ",
                partitions[1]
            )));
            evidence.record(
                "second_copy_blocked",
                json!({"partition":partitions[1],"chunk":0,"generation":3}),
            );
        }
        assert!(cluster.daemons[0].0.try_wait().unwrap().is_none());
        let roster = wait_management_json(&http, surviving, ADMIN_CLUSTER_OVERVIEW_PATH, |body| {
            body["members"].as_array().is_some_and(|members| {
                members.len() == 3
                    && cluster
                        .spec
                        .names
                        .iter()
                        .all(|name| members.iter().any(|member| member["node_id"] == *name))
            })
        })
        .await;
        evidence.record(
            "timeout_retains_member",
            json!({"members": roster["members"].as_array().unwrap().len()}),
        );
    } else {
        assert_eq!(status, 200);
        assert_eq!(body["drain"]["timed_out"], false);
        assert!(log.contains("HYDRACACHE_IMAP_DRAIN stage=ownership complete=true"));
        assert!(log.contains("HYDRACACHE_IMAP_DRAIN stage=raft_leave complete=true"));
        if matches!(hold, Hold::ReleaseAt(_)) {
            assert!(
                !has_fault_hit(log, 3, 0),
                "transfer tried to restart from chunk 0"
            );
        }
        if second_copy {
            let second = partitions[1];
            let mut steps = log.lines();
            assert!(steps.any(|line| snapshot_stage(line, "activated", partition)));
            assert!(steps.any(|line| {
                snapshot_stage(line, "resume", second) && line.contains("next_chunk=0 ")
            }));
            assert!(steps.any(|line| snapshot_stage(line, "installed", second)));
            assert!(steps.any(|line| snapshot_stage(line, "activated", second)));
        }
        wait_success(&mut cluster.daemons[0].0, Duration::from_secs(8));
        for copy in &copies {
            let after = tokio::time::timeout(Duration::from_secs(12), async {
                loop {
                    for slots in [[1, 2], [2, 1]] {
                        if let Some(after) =
                            observe_certified_pair(&http, &cluster.spec, slots, copy.partition, 1)
                                .await
                        {
                            if after.epoch() > copy.before.epoch() {
                                return after;
                            }
                        }
                    }
                    sleep(Duration::from_millis(50)).await;
                }
            })
            .await
            .expect("post-drain replica checkpoint");
            copy.before.assert_same_image(&after);
            for survivor in &cluster.clients[1..] {
                wait_w10i_get(survivor, copy.key.clone(), Some(&copy.value)).await;
            }
            evidence.record(
                "post_drain_verified",
                json!({"partition":copy.partition,"epoch":after.epoch(),"rows":after.rows()}),
            );
        }
    }
    drop(cluster);
    evidence.record("complete", json!({"status":status}));
    evidence.preserve().unwrap();
    evidence.finished = true;
    println!("M3 evidence {}", evidence.root.display());
}
