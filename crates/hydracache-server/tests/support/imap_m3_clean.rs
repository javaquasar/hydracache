use std::cell::Cell;
use std::future::Future;
use std::io::{BufWriter, Seek, SeekFrom};
use std::panic::AssertUnwindSafe;
use std::process::ExitStatus;

use futures_util::FutureExt;
use hydracache_client_hc2::{ClientError, MutationResult};
use hydracache_server::IMapReplicaDigest;
use tokio::time::{timeout, timeout_at};

use super::clean_audit::{survivor_candidates, verified_image};
use super::*;

const ADMIN_TIMEOUT: Duration = Duration::from_secs(40);
const PUT_TIMEOUT: Duration = Duration::from_secs(4);
const LOG_INTERVAL: Duration = Duration::from_millis(25);
const RESERVE_BYTES: u64 = 64 * 1024 * 1024;
const IMAGE_WORK_BYTES: u64 = 8 * 1024 * 1024;
const SEED_BYTES: usize = 96 * 1024;
const STAGES: [&str; 5] = [
    "ownership",
    "hc2_resources",
    "raft_leave",
    "readiness",
    "services",
];

pub(super) struct WriterSeed {
    pub(super) slot: u8,
    pub(super) partition: u32,
    key: Bytes,
    initial_value: Bytes,
    before: ReplicaCheckpoint,
}

#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
impl WriterSeed {
    pub(super) fn trace_prefix(&self) -> hydracache::PartitionValuePrefix {
        self.before.prefix()
    }
}

pub(super) struct WriterResult {
    pub(super) attempts: Vec<Value>,
    acknowledged: u64,
    last_acknowledged: Bytes,
    hit_attempt_limit: bool,
    #[cfg(feature = "od7-read-trace")]
    hit_admin_timeout: bool,
}

#[derive(Clone, Copy)]
struct WriterFailure {
    slot: u8,
    seq: u64,
    finished_us: u128,
}

#[derive(Default)]
struct AdminResponse {
    status: Option<u16>,
    headers_us: Option<u128>,
    finished_us: u128,
    bytes: Option<Bytes>,
    error: Option<String>,
}

fn disk_checkpoint(evidence: &mut Evidence, stage: &str, paths: &[&Path]) {
    let available: Vec<_> = paths
        .iter()
        .map(|path| fs2::available_space(path).unwrap())
        .collect();
    evidence.record(stage, json!({
        "available_bytes":available, "reserve_bytes":RESERVE_BYTES, "image_work_bytes":IMAGE_WORK_BYTES
    }));
    assert!(available
        .iter()
        .all(|&bytes| bytes >= RESERVE_BYTES + IMAGE_WORK_BYTES));
}

fn checkpoint_digest(checkpoint: &Value) -> IMapReplicaDigest {
    serde_json::from_value(checkpoint["digests"][0].clone()).expect("typed M3 digest")
}

fn image_sha256(digest: &IMapReplicaDigest) -> String {
    digest
        .image_sha256
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

fn field<'a>(line: &'a str, key: &str) -> Option<&'a str> {
    line.split_whitespace().find_map(|part| {
        let (name, value) = part.split_once('=')?;
        (name == key).then_some(value)
    })
}

fn image_audit(
    cluster: &MemberCluster,
    slot: u8,
    partition: u32,
    image: &str,
) -> Option<(u64, String)> {
    let log =
        std::fs::read_to_string(cluster.spec.root.join(format!("member-{slot}.log"))).unwrap();
    log.lines().rev().find_map(|line| {
        if !line.starts_with("HYDRACACHE_M3_AUDIT ")
            || field(line, "partition")?.parse().ok() != Some(partition)
            || field(line, "image")? != image
        {
            return None;
        }
        Some((field(line, "bytes")?.parse().ok()?, line.to_owned()))
    })
}

async fn seed_writer(
    cluster: &MemberCluster,
    http: &reqwest::Client,
    slot: u8,
    exclude_partition: Option<u32>,
    epoch: u64,
    evidence: &mut Evidence,
) -> WriterSeed {
    let backup = 3 - slot;
    let label = if exclude_partition.is_some() {
        "ranking"
    } else {
        "writer"
    };
    let key = cluster.pick_key(
        usize::from(slot),
        Some(usize::from(backup)),
        |n| format!("m3/{label}/{slot}/{n}").into_bytes(),
        |partition| exclude_partition != Some(partition.value()),
    );
    let (partition, _) = fixture_imap_scope().locate(key.to_vec()).unwrap();
    let partition = partition.value();
    let identity = format!("m3-{label}-{slot}-seed");
    let initial_value = Bytes::from(identity.clone());
    let put = timeout(
        PUT_TIMEOUT,
        cluster.clients[usize::from(slot)].put(
            key.clone(),
            initial_value.clone(),
            None,
            scoped_request(epoch, &identity),
        ),
    )
    .await;
    evidence.record(
        "writer_seed_put",
        json!({"kind":label,"writer_slot":slot, "partition":partition, "result":format!("{put:?}")}),
    );
    assert!(put.is_ok_and(|result| result.is_ok_and(|reply| reply.applied)));
    let before = owner_checkpoint(http, &cluster.spec, [slot, backup], partition, 1, 0).await;
    assert_eq!(before.rows(), 1);
    WriterSeed {
        slot,
        partition,
        key,
        initial_value,
        before,
    }
}

async fn write_during_post(
    client: Option<&Hc2Client>,
    seed: &WriterSeed,
    posted: Instant,
    post_done: &Cell<bool>,
    failure: &Cell<Option<WriterFailure>>,
) -> WriterResult {
    run_writer(
        (seed.slot, seed.partition, &seed.initial_value),
        posted,
        post_done,
        failure,
        client.map(|client| {
            move |_seq, value| async move {
                let put = client.put(
                    seed.key.clone(),
                    value,
                    None,
                    Some(RequestOptions {
                        timeout: PUT_TIMEOUT,
                        idempotency_key: Bytes::new(),
                    }),
                );
                #[cfg(feature = "od7-read-trace")]
                return hydracache_client_hc2::od7_pair::within(
                    read_index_trace::sdk_slot(seed.slot, _seq),
                    put,
                )
                .await;
                #[cfg(not(feature = "od7-read-trace"))]
                put.await
            }
        }),
    )
    .await
}

async fn run_writer<F>(
    (slot, partition, initial_value): (u8, u32, &Bytes),
    posted: Instant,
    post_done: &Cell<bool>,
    failure: &Cell<Option<WriterFailure>>,
    put: Option<impl FnMut(u64, Bytes) -> F>,
) -> WriterResult
where
    F: Future<Output = Result<MutationResult, ClientError>>,
{
    let mut result = WriterResult {
        attempts: Vec::new(),
        acknowledged: 0,
        last_acknowledged: initial_value.clone(),
        hit_attempt_limit: false,
        #[cfg(feature = "od7-read-trace")]
        hit_admin_timeout: false,
    };
    let Some(mut put) = put else { return result };
    let stop = posted + ADMIN_TIMEOUT;
    for seq in 1..=MAX_ATTEMPTS {
        if post_done.get() || (!cfg!(feature = "od7-read-trace") && failure.get().is_some()) {
            break;
        }
        if Instant::now() >= stop {
            #[cfg(feature = "od7-read-trace")]
            {
                result.hit_admin_timeout = true;
            }
            break;
        }
        let value = Bytes::from(format!("m3-writer-{slot}-{seq}"));
        let started = Instant::now();
        let reply = timeout_at((started + PUT_TIMEOUT).min(stop), put(seq, value.clone())).await;
        let finished_us = posted.elapsed().as_micros();
        #[cfg(feature = "od7-read-trace")]
        let sdk_peer_rejected = matches!(
            &reply,
            Ok(Err(error)) if matches!(
                error.safe_detail(),
                "peer rejected HC/2 operation" | "snapshot_capacity_exhausted"
            )
        );
        let (outcome, error_code, retry, error) = match reply {
            Ok(Ok(reply)) if reply.applied => {
                result.acknowledged += 1;
                result.last_acknowledged = value.clone();
                ("applied", None, None, None)
            }
            Ok(Ok(_)) => ("rejected", None, None, None),
            Ok(Err(error)) => (
                "sdk_error",
                Some(format!("{:?}", error.code())),
                Some(format!("{:?}", error.retry_advice())),
                Some(error.to_string()),
            ),
            Err(error) => ("local_timeout", None, None, Some(error.to_string())),
        };
        let attempt = json!({
            "writer_slot":slot, "partition":partition, "seq":seq,
            "started_us":started.duration_since(posted).as_micros(), "finished_us":finished_us,
            "outcome":outcome, "error_code":error_code, "retry_advice":retry, "error":error,
            "value_sha256":sha256_hex(&value)
        });
        #[cfg(feature = "od7-read-trace")]
        let attempt = {
            let mut attempt = attempt;
            attempt["sdk_peer_rejected"] = json!(sdk_peer_rejected);
            attempt
        };
        result.attempts.push(attempt);
        if seq == MAX_ATTEMPTS {
            result.hit_attempt_limit = !post_done.get();
        }
        if outcome != "applied" && failure.get().is_none() {
            failure.set(Some(WriterFailure {
                slot,
                seq,
                finished_us,
            }));
        }
        // A disconnected SDK can return without yielding. Give the POST and
        // the other writer a chance to run even in that case.
        #[cfg(feature = "od7-read-trace")]
        tokio::task::consume_budget().await;
    }
    result
}

fn save_writer(
    evidence: &mut Evidence,
    seed: &WriterSeed,
    result: &WriterResult,
    response: &AdminResponse,
    #[cfg(feature = "od7-read-trace")] sdk: &hydracache_client_hc2::od7_pair::Capture,
    #[cfg(feature = "od7-read-trace")] ingress: SocketAddr,
) -> bool {
    let mut file = BufWriter::new(
        File::create(evidence.root.join(format!("writer-{}.jsonl", seed.slot))).unwrap(),
    );
    #[cfg(not(feature = "od7-read-trace"))]
    for attempt in &result.attempts {
        writeln!(file, "{attempt}").unwrap();
    }
    #[cfg(feature = "od7-read-trace")]
    let attempts_valid = {
        let mut valid = true;
        let mut previous_finished = 0;
        let mut correlations = std::collections::BTreeSet::new();
        let generation = writer_generation(seed.slot);
        for (index, attempt) in result.attempts.iter().enumerate() {
            let seq = index as u64 + 1;
            let value = format!("m3-writer-{}-{seq}", seed.slot);
            let mut attempt = attempt.clone();
            let started = attempt["started_us"].as_u64().unwrap();
            let finished = attempt["finished_us"].as_u64().unwrap();
            valid &= attempt["seq"] == seq
                && attempt["writer_slot"] == seed.slot
                && attempt["partition"] == seed.partition
                && attempt["value_sha256"] == sha256_hex(value.as_bytes())
                && previous_finished <= started
                && started <= finished;
            previous_finished = finished;
            let row = sdk
                .rows
                .get(read_index_trace::sdk_slot(seed.slot, seq))
                .filter(|row| row.invoke_submit_ns.is_some());
            if let Some(row) = row {
                valid &= row.generation == generation
                    && row.correlation != 0
                    && correlations.insert(row.correlation);
            }
            attempt["connection_generation"] = json!(generation);
            attempt["correlation"] = json!(row.map(|row| row.correlation));
            attempt["ingress"] = json!(ingress);
            writeln!(file, "{attempt}").unwrap();
        }
        valid
    };
    file.flush().unwrap();
    file.get_ref().sync_data().unwrap();
    let applied_in_post = result
        .attempts
        .iter()
        .filter(|attempt| {
            attempt["outcome"] == "applied"
                && u128::from(attempt["finished_us"].as_u64().unwrap()) <= response.finished_us
        })
        .count();
    evidence.record(
        "writer_complete",
        json!({
            "writer_slot":seed.slot, "partition":seed.partition, "attempts":result.attempts.len(),
            "acknowledged":result.acknowledged, "applied_in_post":applied_in_post,
            "hit_attempt_limit":result.hit_attempt_limit
        }),
    );
    #[cfg(feature = "od7-read-trace")]
    evidence.record("writer_attempt_checks", json!({
        "writer_slot": seed.slot, "valid": attempts_valid, "hit_admin_timeout": result.hit_admin_timeout
    }));
    let passed = applied_in_post > 0 && !result.hit_attempt_limit;
    #[cfg(feature = "od7-read-trace")]
    let passed = passed && attempts_valid && !result.hit_admin_timeout;
    passed
}

async fn admin_post(http: &reqwest::Client, address: SocketAddr, posted: Instant) -> AdminResponse {
    let mut observed = AdminResponse::default();
    let reply = timeout_at(posted + ADMIN_TIMEOUT, async {
        let reply = w10h_admin(http.post(format!("http://{address}{ADMIN_DRAIN_PATH}")))
            .send()
            .await?;
        observed.status = Some(reply.status().as_u16());
        observed.headers_us = Some(posted.elapsed().as_micros());
        reply.bytes().await
    })
    .await;
    observed.finished_us = posted.elapsed().as_micros();
    match reply {
        Ok(Ok(bytes)) => observed.bytes = Some(bytes),
        Ok(Err(error)) => observed.error = Some(error.to_string()),
        Err(error) => observed.error = Some(error.to_string()),
    }
    observed
}

struct LogTail {
    slot: usize,
    file: File,
    previous_poll_us: u128,
    partial: Vec<u8>,
}

impl LogTail {
    fn new(root: &Path, slot: usize) -> Self {
        let mut file = File::open(root.join(format!("member-{slot}.log"))).unwrap();
        file.seek(SeekFrom::End(0)).unwrap();
        Self {
            slot,
            file,
            previous_poll_us: 0,
            partial: Vec::new(),
        }
    }

    fn poll(&mut self, posted: Instant, samples: &mut Vec<Value>) -> io::Result<()> {
        self.file.read_to_end(&mut self.partial)?;
        let now_us = posted.elapsed().as_micros();
        if let Some(end) = self.partial.iter().rposition(|&byte| byte == b'\n') {
            let complete = self.partial.drain(..=end).collect::<Vec<_>>();
            for line in String::from_utf8_lossy(&complete).lines() {
                if LOG_PREFIXES.iter().any(|prefix| line.starts_with(prefix)) {
                    samples.push(json!({
                        "slot":self.slot, "since_post_us":now_us,
                        "previous_poll_us":self.previous_poll_us, "line":line
                    }));
                }
            }
        }
        self.previous_poll_us = now_us;
        Ok(())
    }
}

async fn watch_drain(
    child: &mut Child,
    mut tails: [LogTail; 3],
    posted: Instant,
    post_status: &Cell<Option<u16>>,
) -> (Vec<Value>, Option<(ExitStatus, u128)>, Vec<String>) {
    let mut samples = Vec::new();
    let mut errors = Vec::new();
    let mut exit = None;
    loop {
        for tail in &mut tails {
            if let Err(error) = tail.poll(posted, &mut samples) {
                errors.push(format!("slot {} log: {error}", tail.slot));
            }
        }
        if exit.is_none() {
            match child.try_wait() {
                Ok(Some(status)) => exit = Some((status, posted.elapsed().as_micros())),
                Ok(None) => (),
                Err(error) => errors.push(format!("departing process: {error}")),
            }
        }
        if (post_status.get().is_some() && (post_status.get() != Some(200) || exit.is_some()))
            || posted.elapsed() >= ADMIN_TIMEOUT
        {
            return (samples, exit, errors);
        }
        sleep(LOG_INTERVAL).await;
    }
}

fn check_stages(
    samples: &[Value],
    copy: &CopySeed,
    source_image: &str,
    expected_bytes: u64,
) -> Value {
    let mut drain = Vec::new();
    let mut snapshots = Vec::new();
    let mut active_epoch = None;
    let mut encoded_bytes = None;
    let mut cursor = 0;
    let mut cursor_regressed = false;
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
            drain.push(stage.unwrap());
        }
        if line.starts_with("HYDRACACHE_IMAP_SNAPSHOT ") {
            image_mismatch |= field(line, "partition").and_then(|part| part.parse().ok())
                != Some(copy.partition)
                || field(line, "image") != Some(source_image);
            let epoch = field(line, "epoch").and_then(|epoch| epoch.parse::<u64>().ok());
            let bytes = field(line, "bytes").and_then(|bytes| bytes.parse::<u64>().ok());
            image_mismatch |= active_epoch.is_some() && active_epoch != epoch;
            image_mismatch |= bytes != Some(expected_bytes);
            active_epoch = epoch;
            encoded_bytes = bytes;
            if let Some(next) = field(line, "next_chunk").and_then(|next| next.parse::<u64>().ok())
            {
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
        "image_mismatch":image_mismatch,"observed_max_progress_gap_us":max_observed_gap_us,
        "last_progress_observed_us":moved_at_us,
        "passed":drain == STAGES && ordered_snapshot && !cursor_regressed && !image_mismatch && fault_hits == 0
    })
}

async fn audit_pair(
    cluster: &MemberCluster,
    http: &reqwest::Client,
    candidates: &[[u8; 2]],
    partition: u32,
    min_version: u64,
    min_epoch: u64,
) -> Result<([u8; 2], ReplicaCheckpoint), String> {
    timeout(Duration::from_secs(12), async {
        loop {
            for &slots in candidates {
                let observed = AssertUnwindSafe(observe_certified_pair(
                    http,
                    &cluster.spec,
                    slots,
                    partition,
                    min_version,
                ))
                .catch_unwind()
                .await
                .map_err(|panic| {
                    let detail = panic
                        .downcast_ref::<String>()
                        .map(String::as_str)
                        .or_else(|| panic.downcast_ref::<&str>().copied())
                        .unwrap_or("non-text panic");
                    format!("audit failed on slots {slots:?}: {detail}")
                })?;
                if let Some(checkpoint) = observed {
                    if checkpoint.epoch() >= min_epoch {
                        return Ok((slots, checkpoint));
                    }
                }
            }
            sleep(Duration::from_millis(50)).await;
        }
    })
    .await
    .map_err(|error| error.to_string())?
}

async fn audit_reads(
    cluster: &MemberCluster,
    slots: [u8; 2],
    key: &Bytes,
    expected: &Bytes,
) -> (bool, Vec<Value>) {
    let mut reads = Vec::new();
    let mut matched = true;
    for slot in slots {
        let deadline = Instant::now() + Duration::from_secs(8);
        loop {
            let read = timeout_at(
                deadline,
                cluster.clients[usize::from(slot)].get(key.clone(), None),
            )
            .await;
            let (matches, data) = match read {
                Ok(Ok(Some(entry))) => (
                    entry.value == *expected && entry.expires_at.is_none(),
                    json!({"value_sha256":sha256_hex(&entry.value), "ttl_none":entry.expires_at.is_none()}),
                ),
                Ok(Ok(None)) => (false, json!({"missing":true})),
                Ok(Err(error)) => (
                    false,
                    json!({"error_code":format!("{:?}",error.code()), "error":error.to_string()}),
                ),
                Err(error) => (false, json!({"error":error.to_string()})),
            };
            reads.push(json!({"ingress_slot":slot, "matches":matches, "result":data}));
            if matches {
                break;
            }
            if Instant::now() >= deadline {
                matched = false;
                break;
            }
            sleep(Duration::from_millis(70)).await;
        }
    }
    (matched, reads)
}

async fn audit_seed(
    evidence: &mut Evidence,
    cluster: &MemberCluster,
    http: &reqwest::Client,
    seed: &WriterSeed,
    result: Option<&WriterResult>,
    complete: bool,
) -> (bool, usize) {
    let initial_slots = [seed.slot, 3 - seed.slot];
    let candidates = survivor_candidates(initial_slots, complete);
    let (acknowledged, expected) = result.map_or((0, &seed.initial_value), |result| {
        (result.acknowledged, &result.last_acknowledged)
    });
    let version = 1 + acknowledged;
    let check = audit_pair(
        cluster,
        http,
        &candidates,
        seed.partition,
        version,
        seed.before.epoch(),
    )
    .await;
    let (slots, verified, receipt) = match check {
        Ok((slots, checkpoint)) => {
            let reads = audit_reads(cluster, slots, &seed.key, expected).await;
            let verified = verified_image(
                checkpoint.digests().each_ref().map(Some),
                &seed.before.digests()[0],
                version,
                acknowledged == 0,
            ) && reads.0;
            (
                Some(slots),
                verified,
                json!({"checkpoint":checkpoint, "sdk_reads":reads.1}),
            )
        }
        Err(error) => (None, false, json!({"error":error})),
    };
    let role_changed = slots.map(|slots| slots != initial_slots);
    let mut observation = json!({
        "partition":seed.partition, "slots":slots, "initial_slots":initial_slots,
        "role_changed":role_changed, "verified":verified
    });
    if result.is_some() {
        observation["kind"] = json!("writer");
        observation["writer_slot"] = json!(seed.slot);
        observation["expected_version"] = json!(version);
        observation["expected_value_sha256"] = json!(sha256_hex(expected));
        observation["receipt"] = receipt;
    } else {
        observation["kind"] = json!("ranking");
        observation
            .as_object_mut()
            .unwrap()
            .extend(receipt.as_object().unwrap().clone());
    }
    if slots.is_none() {
        observation["candidate_slots"] = json!(candidates);
    }
    evidence.record("post_drain_verified", observation);
    (verified, usize::from(role_changed == Some(true)))
}

async fn audit_after(
    evidence: &mut Evidence,
    cluster: &MemberCluster,
    http: &reqwest::Client,
    copy: &CopySeed,
    writers: &[WriterSeed; 2],
    results: &[WriterResult; 2],
    complete: bool,
) -> (bool, usize) {
    let initial_slots = [0, 1];
    let candidates: &[[u8; 2]] = if complete {
        &[[1, 2], [2, 1]]
    } else {
        &[[1, 2], [2, 1], [0, 1]]
    };
    let copy_epoch = copy.before.epoch() + u64::from(complete);
    let copy_audit = audit_pair(cluster, http, candidates, copy.partition, 1, copy_epoch).await;
    let (mut verified, mut role_changes) = match copy_audit {
        Ok((slots, checkpoint)) => {
            let reads = audit_reads(cluster, slots, &copy.key, &copy.value).await;
            let before = &copy.before.digests()[0];
            let verified = verified_image(
                checkpoint.digests().each_ref().map(Some),
                before,
                before.prefix.version,
                true,
            ) && reads.0;
            let role_changed = slots != initial_slots;
            evidence.record(
                "post_drain_verified",
                json!({
                    "kind":"copy", "partition":copy.partition, "slots":slots, "verified":verified,
                    "initial_slots":initial_slots, "role_changed":role_changed,
                    "checkpoint":checkpoint, "sdk_reads":reads.1
                }),
            );
            (verified, usize::from(role_changed))
        }
        Err(error) => {
            evidence.record(
                "post_drain_verified",
                json!({
                    "kind":"copy", "partition":copy.partition, "verified":false,
                    "initial_slots":initial_slots, "role_changed":null,
                    "error":error, "candidate_slots":candidates
                }),
            );
            (false, 0)
        }
    };
    for (writer, result) in writers.iter().zip(results) {
        let (matched, changes) =
            audit_seed(evidence, cluster, http, writer, Some(result), complete).await;
        verified &= matched;
        role_changes += changes;
    }
    (verified, role_changes)
}

fn preregister(
    cluster: &MemberCluster,
    evidence: &mut Evidence,
    copy: &CopySeed,
    writers: &[WriterSeed; 2],
    ranking: &WriterSeed,
    expected_image_sha256: Option<String>,
    expected_image_bytes: Option<u64>,
) -> (String, u64) {
    let checkpoint = json!(copy.before);
    let digest = checkpoint_digest(&checkpoint);
    let image = image_sha256(&digest);
    let [source, backup] = [0, 1].map(|slot| image_audit(cluster, slot, copy.partition, &image));
    let encoded_bytes = source.as_ref().map(|(bytes, _)| *bytes);
    evidence.record("clean_fixture", json!({
        "copy":{
            "partition":copy.partition,"slots":[0,1],"key_sha256":sha256_hex(&copy.key), "value_sha256":sha256_hex(&copy.value),
            "value_bytes":SEED_BYTES,"ttl_ms":null,"image_sha256":image,"encoded_image_bytes":encoded_bytes,
            "checkpoint":checkpoint,"audit_lines":[source,backup]
        },
        "ranking":{
            "partition":ranking.partition,"slots":[1,2],"checkpoint":ranking.before,
            "key_sha256":sha256_hex(&ranking.key),"value_sha256":sha256_hex(&ranking.initial_value),"ttl_ms":null
        },
        "writers":writers.iter().map(|writer| json!({
            "writer_slot":writer.slot,"slots":[writer.slot,3-writer.slot],"partition":writer.partition,
            "key_sha256":sha256_hex(&writer.key),"value_sha256":sha256_hex(&writer.initial_value),
            "checkpoint":writer.before,"ttl_ms":null
        })).collect::<Vec<_>>()
    }));
    let encoded_bytes = encoded_bytes
        .expect("clean M3 requires the passive HYDRACACHE_M3_AUDIT marker in the source daemon");
    assert_eq!(
        backup.map(|(bytes, _)| bytes),
        Some(encoded_bytes),
        "backup image length differs or its passive audit marker is missing"
    );
    assert!(encoded_bytes >= SEED_BYTES as u64 && encoded_bytes <= IMAGE_WORK_BYTES);
    assert_eq!(
        (digest.rows, digest.retained_outcomes, digest.prefix.version),
        (1, 1, 1)
    );
    assert!(
        expected_image_sha256.is_none_or(|expected| expected == image),
        "source image differs from preregistration"
    );
    assert!(
        expected_image_bytes.is_none_or(|expected| expected == encoded_bytes),
        "source image length differs from preregistration"
    );
    assert_ne!(writers[0].partition, writers[1].partition);
    assert!(writers
        .iter()
        .all(|writer| writer.partition != copy.partition));
    (image, encoded_bytes)
}

#[cfg(feature = "od7-read-trace")]
async fn select_drain_leader(http: &reqwest::Client, cluster: &MemberCluster) -> Value {
    use super::super::imap_od7_read_refusal::{agreed_leader, leaders};

    let target = &cluster.spec.names[0];
    timeout(Duration::from_secs(8), async {
        let mut requested = None;
        loop {
            let views = leaders(http, cluster).await;
            if let Some(leader) = agreed_leader(&views) {
                if leader.node_id == *target {
                    return json!({"slot":0, "term":leader.term, "epoch":leader.epoch});
                }
                if requested != Some(leader.term) {
                    let slot = cluster.spec.names.iter().position(|name| *name == leader.node_id)
                        .expect("clean M3 observed a leader outside the fixture roster");
                    let control = cluster.spec.root.join(format!("controls-{slot}"));
                    let action = control.join("authority.json");
                    let response = control.join("authority-result.json");
                    let temporary = action.with_extension("tmp");
                    std::fs::write(&temporary, json!({"action":"transfer", "target":target}).to_string()).unwrap();
                    std::fs::rename(temporary, action).unwrap();
                    while !response.is_file() {
                        tokio::time::sleep(LOG_INTERVAL).await;
                    }
                    let result: Result<Value, String> = serde_json::from_slice(&std::fs::read(&response).unwrap()).unwrap();
                    std::fs::remove_file(response).unwrap();
                    result.expect("clean M3 leadership transfer to departing slot 0 was refused");
                    requested = Some(leader.term);
                }
            }
            tokio::time::sleep(LOG_INTERVAL).await;
        }
    })
    .await
    .expect("HYDRACACHE_M3_DRAIN_LEADER=1: all three participants must observe slot 0 as leader before writes or drain begin")
}

pub(super) async fn run(root: PathBuf, writer_count: usize) {
    let forward_writers = std::env::var("HYDRACACHE_M3_FORWARD_WRITERS").as_deref() == Ok("1");
    assert!(
        !forward_writers || cfg!(feature = "od7-read-trace"),
        "HYDRACACHE_M3_FORWARD_WRITERS requires od7-read-trace"
    );
    let mut evidence = Evidence::new(root);
    let expected_image_sha256 = std::env::var("HYDRACACHE_M3_IMAGE_SHA256").ok();
    let expected_image_bytes = std::env::var("HYDRACACHE_M3_IMAGE_BYTES").ok().map(|raw| {
        raw.parse::<u64>()
            .expect("invalid HYDRACACHE_M3_IMAGE_BYTES")
    });
    let names = PORTS[..3]
        .iter()
        .map(|port| format!("member-127-0-0-1-{port}"))
        .collect::<Vec<_>>();
    #[cfg(feature = "od7-read-trace")]
    let drain_leader = std::env::var("HYDRACACHE_M3_DRAIN_LEADER").as_deref() == Ok("1");
    #[cfg(feature = "od7-read-trace")]
    let raft_trace_run = match std::env::var("HYDRACACHE_M3_EPOCH") {
        Ok(run) => run,
        Err(std::env::VarError::NotPresent) => {
            let mode = if forward_writers { "forward" } else { "direct" };
            let started = std::time::UNIX_EPOCH.elapsed().unwrap().as_nanos();
            let runner = std::process::id();
            format!("m3-{mode}-{runner}-{started}")
        }
        Err(error) => panic!("invalid HYDRACACHE_M3_EPOCH: {error}"),
    };
    #[cfg(feature = "od7-read-trace")]
    assert!(
        (1..=64).contains(&raft_trace_run.len())
            && raft_trace_run
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'-')),
        "invalid HYDRACACHE_M3_EPOCH label"
    );
    let roster = serde_json::from_value(json!({"ports":PORTS, "identities":names})).unwrap();
    evidence.record("registration", json!({
        "mode":"clean", "writers":writer_count, "forward_writers":forward_writers,
        "forward_profile":if forward_writers { "plan027-b33c" } else { "direct" },
        "ports":PORTS, "members":names, "drain_ms":DRAIN_MS,
        "clock":"driver monotonic Instant relative to POST for *_us; timeline envelope relative to evidence creation",
        "log_poll_ms":LOG_INTERVAL.as_millis(), "max_writer_attempts":MAX_ATTEMPTS,
        "put_timeout_ms":PUT_TIMEOUT.as_millis(), "admin_timeout_ms":ADMIN_TIMEOUT.as_millis(),
        "expected_image_sha256":expected_image_sha256, "expected_image_bytes":expected_image_bytes,
        "daemon_sha256":imap_hc2_campaign::digest_file(Path::new(env!("CARGO_BIN_EXE_hydracache-server"))).unwrap(),
        "runner_sha256":imap_hc2_campaign::digest_file(&std::env::current_exe().unwrap()).unwrap()
    }));
    let evidence_dir = evidence.root.clone();
    #[cfg(feature = "od7-read-trace")]
    evidence.record("raft_trace_run", json!({"run":raft_trace_run}));
    disk_checkpoint(&mut evidence, "pre_start_disk", &[&evidence_dir]);
    let mut cluster = timeout(
        Duration::from_secs(45),
        MemberCluster::start_fixture(
            "m3-clean",
            &pki(),
            MemberOptions {
                artifact_root: Some(evidence.root.join("processes")),
                fixed_owners: Some(roster),
                drain_timeout_ms: Some(DRAIN_MS),
                #[cfg(feature = "od7-read-trace")]
                authority_control: drain_leader,
                #[cfg(feature = "od7-read-trace")]
                m3_epoch_trace: Some(raft_trace_run.clone()),
                ..Default::default()
            },
        ),
    )
    .await
    .expect("clean M3 member startup deadline");
    let http = w10h_http();
    let ready = timeout(
        Duration::from_secs(18),
        wait_cluster_imap(&http, cluster.spec.addresses[7], |body| {
            body["ready"] == true && cluster_imap_members(body).len() == 3
        }),
    )
    .await
    .expect("clean M3 readiness deadline");
    #[cfg(feature = "od7-read-trace")]
    if drain_leader {
        let verified = select_drain_leader(&http, &cluster).await;
        evidence.record("drain_leader_before_seed", verified);
    }
    let epoch = ready["epoch"].as_u64().unwrap();
    let writers = [
        seed_writer(&cluster, &http, 1, None, epoch, &mut evidence).await,
        seed_writer(&cluster, &http, 2, None, epoch, &mut evidence).await,
    ];
    // With equal survivor primary counts the planner can favor the existing backup.
    // The static 2:1 counts give slot 2 priority for the new copy.
    let ranking = seed_writer(
        &cluster,
        &http,
        1,
        Some(writers[0].partition),
        epoch,
        &mut evidence,
    )
    .await;
    let partition = first_copy_partitions(&cluster, 1)[0];
    let copy = timeout(
        Duration::from_secs(18),
        seed_copy(
            &cluster,
            &http,
            partition,
            Bytes::from(vec![0x5a; SEED_BYTES]),
            epoch,
            &mut evidence,
        ),
    )
    .await
    .expect("clean M3 copy seed deadline");
    let (source_image, image_bytes) = preregister(
        &cluster,
        &mut evidence,
        &copy,
        &writers,
        &ranking,
        expected_image_sha256,
        expected_image_bytes,
    );

    let mut clients = Vec::new();
    for writer in &writers[..writer_count] {
        let ingress = usize::from(writer_ingress(writer.slot, forward_writers));
        let address = cluster.spec.addresses[9 + ingress];
        let mut config = ClientConfig::new(format!("m3-sdk-writer-{}", writer.slot), "w10i");
        config.connection_generation = writer_generation(writer.slot);
        config.capabilities = vec![Capability::Data];
        let connected = timeout(
            Duration::from_secs(8),
            Hc2Client::connect(&cluster.adapters[ingress], config),
        )
        .await;
        evidence.record(
            "writer_connect",
            json!({
                "writer_slot":writer.slot, "ingress_slot":ingress, "ingress_port":address.port(),
                "result":format!("{connected:?}")
            }),
        );
        clients.push((
            address,
            connected
                .expect("SDK writer connection deadline")
                .expect("SDK writer connection"),
        ));
    }
    let member_dirs = cluster
        .spec
        .names
        .iter()
        .map(|name| cluster.spec.root.join(name))
        .collect::<Vec<_>>();
    disk_checkpoint(
        &mut evidence,
        "pre_post_disk",
        &member_dirs.iter().map(PathBuf::as_path).collect::<Vec<_>>(),
    );
    #[cfg(feature = "od7-read-trace")]
    if drain_leader {
        let verified = select_drain_leader(&http, &cluster).await;
        evidence.record("drain_leader_before_post", verified);
    }
    let tails = std::array::from_fn(|slot| LogTail::new(&cluster.spec.root, slot));
    evidence.record(
        "admin_post",
        json!({"partition":partition,"since_post_us":0}),
    );
    let posted = Instant::now();
    #[cfg(feature = "od7-read-trace")]
    let sdk_trace = hydracache_client_hc2::od7_pair::Guard::start(
        posted.into_std(),
        writer_count * MAX_ATTEMPTS as usize,
    );
    let post_done = Cell::new(false);
    let post_status = Cell::new(None);
    let writer_failure = Cell::new(None);
    let address = cluster.spec.addresses[6];
    let post = async {
        let response = admin_post(&http, address, posted).await;
        post_done.set(true);
        post_status.set(Some(response.status.unwrap_or(0)));
        response
    };
    let (response, first, second, (samples, exit, observer_errors)) = tokio::join!(biased;
        post,
        write_during_post(clients.first().map(|(_, client)| client), &writers[0], posted, &post_done, &writer_failure),
        write_during_post(clients.get(1).map(|(_, client)| client), &writers[1], posted, &post_done, &writer_failure),
        watch_drain(&mut cluster.daemons[0].0, tails, posted, &post_status),
    );
    #[cfg(feature = "od7-read-trace")]
    let sdk_trace = sdk_trace.finish();
    let results = [first, second];
    let body = response.bytes.as_ref().and_then(|bytes| {
        std::fs::write(evidence.root.join("admin-response.body"), bytes).unwrap();
        match serde_json::from_slice::<Value>(bytes) {
            Ok(body) => Some(body),
            Err(error) => {
                evidence.record(
                    "admin_response_invalid_json",
                    json!({"error":error.to_string()}),
                );
                None
            }
        }
    });
    evidence.record("admin_response", json!({
        "status":response.status,"headers_since_post_us":response.headers_us,"since_post_us":response.finished_us,
        "body":body,"error":response.error,"body_sha256":response.bytes.as_ref().map(|bytes| sha256_hex(bytes))
    }));
    let mut writers_overlapped = true;
    for ((writer, result), (_ingress, _)) in writers.iter().zip(&results).zip(&clients) {
        writers_overlapped &= save_writer(
            &mut evidence,
            writer,
            result,
            &response,
            #[cfg(feature = "od7-read-trace")]
            &sdk_trace,
            #[cfg(feature = "od7-read-trace")]
            *_ingress,
        );
    }
    let writer_failure = writer_failure.get();
    if let Some(failure) = writer_failure {
        evidence.record(
            "writer_failed",
            json!({
                "writer_slot":failure.slot, "seq":failure.seq, "since_post_us":failure.finished_us
            }),
        );
    }
    for sample in &samples {
        evidence.record("stage_observed", sample.clone());
    }
    let stages = check_stages(&samples, &copy, &source_image, image_bytes);
    evidence.record("stage_summary", stages.clone());
    evidence.record("departing_exit", json!({
        "status":exit.map(|(status, _)| status.to_string()),"success":exit.map(|(status, _)| status.success()),
        "since_post_us":exit.map(|(_, at)| at),"observer_errors":observer_errors
    }));
    let complete = response.status == Some(200);
    if !complete && exit.is_none() {
        let reply = w10h_admin(http.get(format!(
            "http://{}{ADMIN_CLUSTER_OVERVIEW_PATH}",
            cluster.spec.addresses[7]
        )))
        .timeout(Duration::from_secs(2))
        .send()
        .await;
        let roster = match reply {
            Ok(reply) => {
                json!({"status":reply.status().as_u16(),"body":reply.text().await.map_err(|error| error.to_string())})
            }
            Err(error) => json!({"error":error.to_string()}),
        };
        evidence.record("failed_drain_roster", roster);
    }
    let (replicas_verified, role_changes) = audit_after(
        &mut evidence,
        &cluster,
        &http,
        &copy,
        &writers,
        &results,
        complete,
    )
    .await;
    let (ranking_verified, ranking_role_changes) =
        audit_seed(&mut evidence, &cluster, &http, &ranking, None, complete).await;
    let replicas_verified = replicas_verified && ranking_verified;
    let drain_body_ok = body
        .is_some_and(|body| body["drain"]["timed_out"] == false && body["drain"]["remaining"] == 0);
    let deadline_us = u128::from(DRAIN_MS) * 1_000;
    let within_deadline = response.finished_us <= deadline_us
        && exit.is_some_and(|(status, at)| status.success() && at <= deadline_us);
    #[cfg(feature = "od7-read-trace")]
    let process_root = cluster.spec.root.clone();
    drop(cluster);
    #[cfg(feature = "od7-read-trace")]
    let (trace_complete, trace_run_passed) = match read_index_trace::save(
        &mut evidence,
        &process_root,
        &writers[..writer_count],
        &results[..writer_count],
        sdk_trace,
        forward_writers,
        &raft_trace_run,
    ) {
        Ok(trace) => (trace.complete, trace.run_passed),
        Err(error) => {
            evidence.record(
                "m3_read_index",
                json!({"complete":false, "error":error.to_string()}),
            );
            (false, false)
        }
    };
    #[cfg(not(feature = "od7-read-trace"))]
    let trace_run_passed = true;
    let passed = complete
        && drain_body_ok
        && within_deadline
        && writers_overlapped
        && writer_failure.is_none()
        && stages["passed"] == true
        && observer_errors.is_empty()
        && replicas_verified
        && trace_run_passed;
    let clean_result = json!({
        "passed":passed,"within_deadline":within_deadline,"replicas_verified":replicas_verified,
        "drain_body_ok":drain_body_ok,"writers_overlapped":writers_overlapped,"writers_ok":writer_failure.is_none(),
        "stages_ok":stages["passed"], "role_changes":role_changes + ranking_role_changes
    });
    #[cfg(feature = "od7-read-trace")]
    let clean_result = {
        let mut result = clean_result;
        result["trace_complete"] = json!(trace_complete);
        result
    };
    evidence.record("clean_result", clean_result);
    assert!(
        passed,
        "clean M3 failed; evidence {}",
        evidence.root.display()
    );
    evidence.record("complete", json!({"status":response.status}));
    evidence.preserve().unwrap();
    evidence.finished = true;
    println!("M3 evidence {}", evidence.root.display());
}

fn writer_test_error() -> ClientError {
    ClientError::new(
        ErrorCode::Unavailable,
        hydracache_client_hc2::RetryAdvice::Never,
        "injected writer failure",
    )
}

#[cfg(not(feature = "od7-read-trace"))]
#[tokio::test(start_paused = true)]
async fn plan027_writers_stop_on_first_error_without_trace() {
    let posted = Instant::now();
    let post_done = Cell::new(false);
    let failure = Cell::new(None);
    let seed = Bytes::from_static(b"seed");
    let second_started = &tokio::sync::Notify::new();
    let first = run_writer(
        (1, 149, &seed),
        posted,
        &post_done,
        &failure,
        Some(|seq, _| async move {
            assert_eq!(seq, 1);
            second_started.notified().await;
            Err(writer_test_error())
        }),
    );
    let failure = &failure;
    let second = run_writer(
        (2, 78, &seed),
        posted,
        &post_done,
        failure,
        Some(|seq, _| async move {
            assert_eq!(seq, 1);
            second_started.notify_one();
            tokio::time::sleep(Duration::from_millis(1)).await;
            assert!(failure.get().is_some());
            Ok(MutationResult { applied: true })
        }),
    );
    let (first, second) = tokio::join!(biased; first, second);
    let failure = failure.get().unwrap();
    assert_eq!((failure.slot, failure.seq), (1, 1));
    assert_eq!(first.attempts.len(), 1);
    assert_eq!(first.attempts[0]["outcome"], "sdk_error");
    assert_eq!(second.attempts.len(), 1);
    assert_eq!(second.attempts[0]["outcome"], "applied");
    assert!(!post_done.get());
}

#[cfg(feature = "od7-read-trace")]
async fn writer_attempt_limit(post_finishes_before_reply: bool) -> WriterResult {
    let posted = Instant::now();
    let post_done = &Cell::new(false);
    let final_reply = &Cell::new(false);
    let failure = Cell::new(None);
    let seed = Bytes::from_static(b"seed");
    let mut writer = std::pin::pin!(run_writer(
        (1, 149, &seed),
        posted,
        post_done,
        &failure,
        Some(|seq, _| async move {
            if seq == MAX_ATTEMPTS {
                // Force the writer's next consume_budget to yield.
                while tokio::task::coop::has_budget_remaining() {
                    tokio::task::consume_budget().await;
                }
                if post_finishes_before_reply {
                    post_done.set(true);
                }
                final_reply.set(true);
            }
            Ok(MutationResult { applied: true })
        }),
    ));
    let result = std::future::poll_fn(|cx| {
        let poll = writer.as_mut().poll(cx);
        if final_reply.get() && !post_done.get() {
            assert!(
                poll.is_pending(),
                "POST must finish at the final budget yield"
            );
            post_done.set(true);
        }
        poll
    })
    .await;
    assert_eq!(result.acknowledged, MAX_ATTEMPTS);
    assert_eq!(result.attempts.last().unwrap()["seq"], MAX_ATTEMPTS);
    result
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_writers_latch_attempt_limit_before_yield() {
    assert!(writer_attempt_limit(false).await.hit_attempt_limit);
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_writers_post_done_before_last_reply_does_not_hit_limit() {
    assert!(!writer_attempt_limit(true).await.hit_attempt_limit);
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_writers_continue_after_unknown() {
    let posted = Instant::now();
    let post_done = Cell::new(false);
    let failure = Cell::new(None);
    let seed = Bytes::from_static(b"seed");
    let each_retried = tokio::sync::Barrier::new(3);
    let post_finished = tokio::sync::Barrier::new(3);
    let writer = |slot| {
        let each_retried = &each_retried;
        let post_finished = &post_finished;
        run_writer(
            (slot, 149, &seed),
            posted,
            &post_done,
            &failure,
            Some(move |seq, value| async move {
                assert_eq!(value, Bytes::from(format!("m3-writer-{slot}-{seq}")));
                match (slot, seq) {
                    (1, 1) => Err(writer_test_error()),
                    (2, 1) => Ok(MutationResult { applied: true }),
                    (_, 2) => {
                        each_retried.wait().await;
                        post_finished.wait().await;
                        Ok(MutationResult { applied: true })
                    }
                    _ => panic!("writer issued another PUT after POST completed"),
                }
            }),
        )
    };
    let (first, second, ()) = timeout(Duration::from_secs(2), async {
        tokio::join!(biased; writer(1), writer(2), async {
            each_retried.wait().await;
            post_done.set(true);
            post_finished.wait().await;
        })
    })
    .await
    .expect("both writers must issue seq=2 after writer 1 fails");
    for (slot, result) in [(1, first), (2, second)] {
        assert_eq!(result.attempts.len(), 2);
        assert_eq!(result.attempts[1]["seq"], 2);
        assert_eq!(result.attempts[1]["outcome"], "applied");
        assert_eq!(
            result.attempts[1]["value_sha256"],
            sha256_hex(format!("m3-writer-{slot}-2").as_bytes())
        );
    }
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_writers_keep_first_error_and_inflight_at_post_completion() {
    let posted = Instant::now();
    let post_done = Cell::new(false);
    let failure = Cell::new(None);
    let seed = Bytes::from_static(b"seed");
    let second_started = tokio::sync::Notify::new();
    let first_retried = tokio::sync::Notify::new();
    let post_finished = tokio::sync::Barrier::new(3);
    let first_put = |seq, _| {
        let second_started = &second_started;
        let first_retried = &first_retried;
        let post_finished = &post_finished;
        async move {
            match seq {
                1 => {
                    second_started.notified().await;
                    Err(writer_test_error())
                }
                2 => {
                    first_retried.notify_one();
                    post_finished.wait().await;
                    Ok(MutationResult { applied: true })
                }
                _ => panic!("first writer issued a PUT after POST completed"),
            }
        }
    };
    let second_put = |seq, _| {
        let second_started = &second_started;
        let post_finished = &post_finished;
        async move {
            assert_eq!(seq, 1);
            second_started.notify_one();
            post_finished.wait().await;
            Err(writer_test_error())
        }
    };
    let first = run_writer(
        (1, 149, &seed),
        posted,
        &post_done,
        &failure,
        Some(first_put),
    );
    let second = run_writer(
        (2, 78, &seed),
        posted,
        &post_done,
        &failure,
        Some(second_put),
    );
    let (first, second, post_finished_us) = timeout(Duration::from_secs(2), async {
        tokio::join!(biased; first, second, async {
            first_retried.notified().await;
            let first = failure.get().expect("first PUT error recorded before retry");
            assert_eq!((first.slot, first.seq), (1, 1));
            tokio::time::advance(Duration::from_millis(1)).await;
            post_done.set(true);
            let finished_us = posted.elapsed().as_micros();
            post_finished.wait().await;
            finished_us
        })
    })
    .await
    .expect("POST waits until writer 1 has issued its next operation");
    let first_failure = failure.get().unwrap();
    assert_eq!((first_failure.slot, first_failure.seq), (1, 1));
    assert!(first_failure.finished_us < post_finished_us);
    assert_eq!(first.attempts.len(), 2);
    assert_eq!(second.attempts.len(), 1);
    assert_eq!(first.attempts[0]["outcome"], "sdk_error");
    assert_eq!(first.attempts[1]["outcome"], "applied");
    assert_eq!(second.attempts[0]["outcome"], "sdk_error");
    for attempt in [&first.attempts[1], &second.attempts[0]] {
        assert!(u128::from(attempt["started_us"].as_u64().unwrap()) < post_finished_us);
        assert!(u128::from(attempt["finished_us"].as_u64().unwrap()) >= post_finished_us);
    }
}
