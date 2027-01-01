use std::cell::Cell;
use std::io::BufWriter;
#[cfg(not(feature = "od7-read-trace"))]
use std::io::{Seek, SeekFrom};
use std::panic::AssertUnwindSafe;
use std::process::ExitStatus;

use futures_util::FutureExt;
use hydracache_server::IMapReplicaDigest;
use tokio::time::{timeout, timeout_at};

use super::clean_audit::survivor_candidates;
#[cfg(not(feature = "od7-read-trace"))]
use super::clean_audit::{audit_reads, verified_image};
#[cfg(not(feature = "od7-read-trace"))]
use super::writer::writer_passed;
pub(super) use super::writer::WriterResult;
use super::writer::{run_writer, PostState, StopReason, WriterFailure, ADMIN_TIMEOUT, PUT_TIMEOUT};
use super::*;
#[cfg(feature = "od7-read-trace")]
use super::{
    clean_audit::{collect_reads, read_evidence},
    history::{HistoryProfile, Registration},
    writer::{PostIntervals, WriterProgress},
};

const LOG_INTERVAL: Duration = Duration::from_millis(25);
pub(super) struct WriterSeed {
    pub(super) slot: u8,
    pub(super) partition: u32,
    key: Bytes,
    initial_value: Bytes,
    before: ReplicaCheckpoint,
}

#[derive(Default)]
struct AdminResponse {
    status: Option<u16>,
    headers_us: Option<u128>,
    finished_us: u128,
    bytes: Option<Bytes>,
    error: Option<String>,
    timed_out: bool,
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

fn image_sha256(digest: &IMapReplicaDigest) -> String {
    digest
        .image_sha256
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

fn image_audit(
    cluster: &MemberCluster,
    slot: u8,
    partition: u32,
    image: &str,
) -> Option<(u64, Value)> {
    let log =
        std::fs::read_to_string(cluster.spec.root.join(format!("member-{slot}.log"))).unwrap();
    let rows: Vec<_> = log.lines().enumerate().collect();
    rows.into_iter().rev().find_map(|(_number, line)| {
        if !line.starts_with("HYDRACACHE_M3_AUDIT ")
            || field(line, "partition")?.parse().ok() != Some(partition)
            || field(line, "image")? != image
        {
            return None;
        }
        #[cfg(feature = "od7-read-trace")]
        let source = json!({"file":bundle::RAFT,"member_slot":slot,"line":_number + 1});
        #[cfg(not(feature = "od7-read-trace"))]
        let source = json!(line);
        Some((field(line, "bytes")?.parse().ok()?, source))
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
    post_state: &Cell<PostState>,
    failure: &Cell<Option<WriterFailure>>,
) -> WriterResult {
    run_writer(
        (seed.slot, seed.partition, &seed.initial_value),
        posted,
        post_state,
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

fn save_writer(
    evidence: &mut Evidence,
    seed: &WriterSeed,
    result: &WriterResult,
    #[cfg(not(feature = "od7-read-trace"))] post_finished_us: u128,
    #[cfg(feature = "od7-read-trace")] post_intervals: PostIntervals,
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
            attempt["sdk"] = json!(row.map(read_index_trace::sdk_record));
            if let Some(row) = row {
                attempt["sdk_response_decoded"] = json!(row.grpc_decoded_response_ns.is_some());
            }
            attempt["ingress"] = json!(ingress);
            writeln!(file, "{attempt}").unwrap();
        }
        valid
    };
    file.flush().unwrap();
    file.get_ref().sync_data().unwrap();
    #[cfg(feature = "od7-read-trace")]
    let progress = WriterProgress::new(result, post_intervals);
    #[cfg(feature = "od7-read-trace")]
    let applied_in_post = progress
        .as_ref()
        .map(|progress| progress.acknowledged.iter().sum::<u64>());
    #[cfg(not(feature = "od7-read-trace"))]
    let applied_in_post = result.applied_in_post(post_finished_us);
    let completion = json!({
        "writer_slot":seed.slot, "partition":seed.partition, "attempts":result.attempts.len(),
        "acknowledged":result.acknowledged, "applied_in_post":applied_in_post,
        "hit_attempt_limit":result.stop_reason == StopReason::AttemptLimit,
        "stop_reason":result.stop_reason
    });
    #[cfg(feature = "od7-read-trace")]
    let completion = {
        let mut completion = completion;
        completion["progress"] = json!(progress);
        completion
    };
    evidence.record("writer_complete", completion);
    #[cfg(feature = "od7-read-trace")]
    evidence.record(
        "writer_attempt_checks",
        json!({
            "writer_slot": seed.slot, "valid": attempts_valid,
            "hit_admin_timeout": result.stop_reason == StopReason::AdminTimeout
        }),
    );
    #[cfg(not(feature = "od7-read-trace"))]
    let passed = writer_passed(result, post_finished_us);
    #[cfg(feature = "od7-read-trace")]
    let passed = progress.is_some_and(|progress| progress.passed()) && attempts_valid;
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
        Ok(Err(error)) => {
            // The HTTP client has the same limit and can report it first.
            observed.timed_out = error.is_timeout();
            observed.error = Some(error.to_string());
        }
        Err(error) => {
            observed.timed_out = true;
            observed.error = Some(error.to_string());
        }
    }
    observed
}

#[tokio::test]
async fn plan027_http_client_timeout_is_an_admin_timeout() {
    let silent = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let http = reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_millis(50))
        .build()
        .unwrap();
    let observed = admin_post(&http, silent.local_addr().unwrap(), Instant::now()).await;
    assert!(observed.timed_out, "{:?}", observed.error);
    assert!(observed.bytes.is_none());
}

struct LogTail {
    slot: usize,
    file: File,
    previous_poll_us: u128,
    partial: Vec<u8>,
    line: usize,
}

impl LogTail {
    fn new(root: &Path, slot: usize) -> Self {
        let mut file = File::open(root.join(format!("member-{slot}.log"))).unwrap();
        #[cfg(not(feature = "od7-read-trace"))]
        file.seek(SeekFrom::End(0)).unwrap();
        #[cfg(feature = "od7-read-trace")]
        let (line, partial) = {
            use std::io::{BufRead, BufReader};
            let mut reader = BufReader::new(&mut file);
            let mut partial = Vec::new();
            let mut line = 0;
            while reader.read_until(b'\n', &mut partial).unwrap() != 0 && partial.ends_with(b"\n") {
                line += 1;
                partial.clear();
            }
            (line, partial)
        };
        Self {
            slot,
            file,
            previous_poll_us: 0,
            #[cfg(feature = "od7-read-trace")]
            partial,
            #[cfg(not(feature = "od7-read-trace"))]
            partial: Vec::new(),
            #[cfg(feature = "od7-read-trace")]
            line,
            #[cfg(not(feature = "od7-read-trace"))]
            line: 0,
        }
    }

    fn poll(&mut self, posted: Instant, samples: &mut Vec<Value>) -> io::Result<()> {
        self.file.read_to_end(&mut self.partial)?;
        let now_us = posted.elapsed().as_micros();
        if let Some(end) = self.partial.iter().rposition(|&byte| byte == b'\n') {
            let complete = self.partial.drain(..=end).collect::<Vec<_>>();
            for line in String::from_utf8_lossy(&complete).lines() {
                self.line += 1;
                if LOG_PREFIXES.iter().any(|prefix| line.starts_with(prefix)) {
                    samples.push(json!({
                        "slot":self.slot, "since_post_us":now_us,
                        "previous_poll_us":self.previous_poll_us, "line":line, "source_line":self.line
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
) -> (
    Vec<Value>,
    Option<(ExitStatus, u128)>,
    Vec<String>,
    [usize; 3],
) {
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
            return (
                samples,
                exit,
                errors,
                tails.each_ref().map(|tail| tail.line),
            );
        }
        sleep(LOG_INTERVAL).await;
    }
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

#[cfg(not(feature = "od7-read-trace"))]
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
            let reads = audit_reads(seed.partition, slots, expected, |slot| {
                cluster.clients[usize::from(slot)].get(seed.key.clone(), None)
            })
            .await;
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

#[cfg(not(feature = "od7-read-trace"))]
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
            let reads = audit_reads(copy.partition, slots, &copy.value, |slot| {
                cluster.clients[usize::from(slot)].get(copy.key.clone(), None)
            })
            .await;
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

#[cfg(feature = "od7-read-trace")]
async fn capture_reads(
    output: &mut File,
    cluster: &MemberCluster,
    http: &reqwest::Client,
    candidates: &[[u8; 2]],
    (partition, min_epoch): (u32, u64),
    key: &Bytes,
    mut writer_image: Option<&mut Evidence>,
) {
    use read_evidence::Row;

    let before = audit_pair(cluster, http, candidates, partition, 1, min_epoch).await;
    let slots = match before {
        Ok((slots, checkpoint)) => {
            let checkpoint = json!(checkpoint);
            if let Some(evidence) = writer_image.as_deref_mut() {
                evidence.record(
                    "writer_image",
                    read_evidence::image_observation(partition, true, &checkpoint),
                );
            }
            bundle::json_line(
                &mut *output,
                &Row::Before {
                    partition,
                    slots,
                    checkpoint,
                },
            )
            .unwrap();
            slots
        }
        Err(error) => {
            bundle::json_line(
                &mut *output,
                &Row::CutUnavailable {
                    partition,
                    before: true,
                    error,
                },
            )
            .unwrap();
            candidates[0]
        }
    };
    collect_reads(
        partition,
        slots,
        &Bytes::new(),
        |slot| cluster.clients[usize::from(slot)].get(key.clone(), None),
        |read| bundle::json_line(&mut *output, &Row::from(read)).unwrap(),
    )
    .await;
    let after = audit_pair(cluster, http, candidates, partition, 1, min_epoch).await;
    let row = match after {
        Ok((slots, checkpoint)) => {
            let checkpoint = json!(checkpoint);
            if let Some(evidence) = writer_image {
                evidence.record(
                    "writer_image",
                    read_evidence::image_observation(partition, false, &checkpoint),
                );
            }
            Row::After {
                partition,
                slots,
                checkpoint,
            }
        }
        Err(error) => Row::CutUnavailable {
            partition,
            before: false,
            error,
        },
    };
    bundle::json_line(&mut *output, &row).unwrap();
    output.sync_data().unwrap();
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
    let digest = &copy.before.digests()[0];
    let image = image_sha256(digest);
    let [source, backup] = [0, 1].map(|slot| image_audit(cluster, slot, copy.partition, &image));
    let encoded_bytes = source.as_ref().map(|(bytes, _)| *bytes);
    let storage_key_digest = |key: &[u8]| {
        let (_, internal) = fixture_imap_scope().locate(key.to_vec()).unwrap();
        sha256_hex(internal.as_bytes())
    };
    let fixture = json!({
        "copy":{
            "partition":copy.partition,"slots":[0,1],"key_sha256":sha256_hex(&copy.key), "value_sha256":sha256_hex(&copy.value),
            "key_bytes":copy.key.as_ref(),"storage_key_sha256":storage_key_digest(&copy.key),
            "value_bytes":SEED_BYTES,"ttl_ms":null,"image_sha256":image,"encoded_image_bytes":encoded_bytes,
            "checkpoint":checkpoint,"audit_lines":[source,backup]
        },
        "ranking":{
            "partition":ranking.partition,"slots":[1,2],"checkpoint":ranking.before,
            "key_bytes":ranking.key.as_ref(),"storage_key_sha256":storage_key_digest(&ranking.key),
            "key_sha256":sha256_hex(&ranking.key),"value_sha256":sha256_hex(&ranking.initial_value),"ttl_ms":null
        },
        "writers":writers.iter().map(|writer| json!({
            "writer_slot":writer.slot,"slots":[writer.slot,3-writer.slot],"partition":writer.partition,
            "key_bytes":writer.key.as_ref(),"storage_key_sha256":storage_key_digest(&writer.key),
            "key_sha256":sha256_hex(&writer.key),"value_sha256":sha256_hex(&writer.initial_value),
            "checkpoint":writer.before,"ttl_ms":null
        })).collect::<Vec<_>>()
    });
    #[cfg(feature = "od7-read-trace")]
    let fixture = {
        fn keep_key_index(seed: &mut Value) {
            let raw = seed.as_object_mut().unwrap().remove("key_bytes").unwrap();
            let raw: Vec<u8> = serde_json::from_value(raw).unwrap();
            let index: u32 = std::str::from_utf8(&raw)
                .unwrap()
                .rsplit('/')
                .next()
                .unwrap()
                .parse()
                .unwrap();
            seed["key_fixture_index"] = json!(index);
        }
        let mut fixture = fixture;
        keep_key_index(&mut fixture["copy"]);
        keep_key_index(&mut fixture["ranking"]);
        for writer in fixture["writers"].as_array_mut().unwrap() {
            keep_key_index(writer);
        }
        fixture
    };
    evidence.record("clean_fixture", fixture);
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
    #[cfg(feature = "od7-read-trace")]
    let process_root = {
        evidence.bundled = true;
        bundle::process_root(&evidence.root)
    };
    #[cfg(not(feature = "od7-read-trace"))]
    let process_root = evidence.root.join("processes");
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
    let registration = json!({
        "mode":"clean", "writers":writer_count, "forward_writers":forward_writers,
        "forward_profile":if forward_writers { "plan027-b33c" } else { "direct" },
        "ports":PORTS, "members":names, "drain_ms":DRAIN_MS,
        "clock":"driver monotonic Instant relative to POST for *_us; timeline envelope relative to evidence creation",
        "log_poll_ms":LOG_INTERVAL.as_millis(), "max_writer_attempts":MAX_ATTEMPTS,
        "put_timeout_ms":PUT_TIMEOUT.as_millis(), "admin_timeout_ms":ADMIN_TIMEOUT.as_millis(),
        "expected_image_sha256":expected_image_sha256, "expected_image_bytes":expected_image_bytes,
        "daemon_sha256":imap_hc2_campaign::digest_file(Path::new(env!("CARGO_BIN_EXE_hydracache-server"))).unwrap(),
        "runner_sha256":imap_hc2_campaign::digest_file(&std::env::current_exe().unwrap()).unwrap()
    });
    #[cfg(feature = "od7-read-trace")]
    let registration = HistoryProfile::V2.register(registration);
    evidence.record("registration", registration);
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
                artifact_root: Some(process_root.clone()),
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
        json!({"partition":partition,"since_post_us":0,
            "log_lines":if cfg!(feature = "od7-read-trace") { Some(tails.each_ref().map(|tail| tail.line)) } else { None }}),
    );
    let posted = Instant::now();
    #[cfg(feature = "od7-read-trace")]
    let sdk_trace = hydracache_client_hc2::od7_pair::Guard::start(
        posted.into_std(),
        writer_count * MAX_ATTEMPTS as usize,
    );
    let post_state = Cell::new(PostState::Running);
    let post_status = Cell::new(None);
    let writer_failure = Cell::new(None);
    let address = cluster.spec.addresses[6];
    let post = async {
        let response = admin_post(&http, address, posted).await;
        post_state.set(if response.timed_out {
            PostState::TimedOut
        } else {
            PostState::Done
        });
        post_status.set(Some(response.status.unwrap_or(0)));
        response
    };
    let (response, first, second, (samples, exit, observer_errors, _end_lines)) = tokio::join!(biased;
        post,
        write_during_post(clients.first().map(|(_, client)| client), &writers[0], posted, &post_state, &writer_failure),
        write_during_post(clients.get(1).map(|(_, client)| client), &writers[1], posted, &post_state, &writer_failure),
        watch_drain(&mut cluster.daemons[0].0, tails, posted, &post_status),
    );
    #[cfg(feature = "od7-read-trace")]
    let sdk_trace = sdk_trace.finish();
    let results = [first, second];
    #[cfg(feature = "od7-read-trace")]
    evidence.record(
        "sdk_capture",
        read_index_trace::capture_extras(
            &sdk_trace,
            results.each_ref().map(|result| result.attempts.len()),
        ),
    );
    let _body = response.bytes.as_ref().and_then(|bytes| {
        let mut file = File::create(evidence.root.join("admin-response.body")).unwrap();
        file.write_all(bytes).unwrap();
        file.sync_all().unwrap();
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
    let admin_response = json!({
        "status":response.status,"headers_since_post_us":response.headers_us,"since_post_us":response.finished_us,
        "body":_body,"error":response.error,"body_sha256":response.bytes.as_ref().map(|bytes| sha256_hex(bytes))
    });
    #[cfg(feature = "od7-read-trace")]
    let post_intervals = PostIntervals::new(response.finished_us);
    #[cfg(feature = "od7-read-trace")]
    let admin_response = {
        let mut admin_response = admin_response;
        admin_response.as_object_mut().unwrap().remove("body");
        admin_response["timed_out"] = json!(response.timed_out);
        admin_response["body_file"] = json!("admin-response.body");
        admin_response["post_intervals_us"] = json!(post_intervals);
        admin_response
    };
    evidence.record("admin_response", admin_response);
    let mut _writers_overlapped = true;
    for ((writer, result), (_ingress, _)) in writers.iter().zip(&results).zip(&clients) {
        _writers_overlapped &= save_writer(
            &mut evidence,
            writer,
            result,
            #[cfg(not(feature = "od7-read-trace"))]
            response.finished_us,
            #[cfg(feature = "od7-read-trace")]
            post_intervals,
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
        let mut sample = sample.clone();
        #[cfg(feature = "od7-read-trace")]
        sample.as_object_mut().unwrap().remove("line");
        #[cfg(feature = "od7-read-trace")]
        {
            sample["file"] = json!(bundle::RAFT);
        }
        #[cfg(not(feature = "od7-read-trace"))]
        sample.as_object_mut().unwrap().remove("source_line");
        evidence.record("stage_observed", sample);
    }
    let stages = check_stages(&samples, copy.partition, &source_image, image_bytes);
    evidence.record("stage_summary", stages.clone());
    evidence.record("departing_exit", json!({
        "status":exit.map(|(status, _)| status.to_string()),"success":exit.map(|(status, _)| status.success()),
        "since_post_us":exit.map(|(_, at)| at),"observer_errors":observer_errors,
        "log_lines":if cfg!(feature = "od7-read-trace") { Some(_end_lines) } else { None }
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
    #[cfg(not(feature = "od7-read-trace"))]
    let (replicas_verified, role_changes) = {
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
        (
            replicas_verified && ranking_verified,
            role_changes + ranking_role_changes,
        )
    };
    #[cfg(feature = "od7-read-trace")]
    {
        let mut reads = File::create(evidence.root.join(read_evidence::FILE)).unwrap();
        let candidates: &[[u8; 2]] = if complete {
            &[[1, 2], [2, 1]]
        } else {
            &[[1, 2], [2, 1], [0, 1]]
        };
        capture_reads(
            &mut reads,
            &cluster,
            &http,
            candidates,
            (copy.partition, copy.before.epoch() + u64::from(complete)),
            &copy.key,
            None,
        )
        .await;
        for (index, seed) in writers.iter().chain(std::iter::once(&ranking)).enumerate() {
            let candidates = survivor_candidates([seed.slot, 3 - seed.slot], complete);
            capture_reads(
                &mut reads,
                &cluster,
                &http,
                &candidates,
                (seed.partition, seed.before.epoch()),
                &seed.key,
                (index < writer_count).then_some(&mut evidence),
            )
            .await;
        }
        reads.sync_all().unwrap();
    }
    drop(cluster);
    #[cfg(feature = "od7-read-trace")]
    let passed =
        finish_history(&mut evidence, &process_root).expect("close the M3 evidence bundle");

    #[cfg(not(feature = "od7-read-trace"))]
    let passed = {
        let drain_body_ok = _body.is_some_and(|body| {
            body["drain"]["timed_out"] == false && body["drain"]["remaining"] == 0
        });
        let deadline_us = u128::from(DRAIN_MS) * 1_000;
        let within_deadline = response.finished_us <= deadline_us
            && exit.is_some_and(|(status, at)| status.success() && at <= deadline_us);
        let drain_valid = complete
            && drain_body_ok
            && within_deadline
            && stages["passed"] == true
            && observer_errors.is_empty();
        let passed =
            drain_valid && _writers_overlapped && writer_failure.is_none() && replicas_verified;
        let mut clean_result = json!({
            "http_ok":complete,"within_deadline":within_deadline,"drain_body_ok":drain_body_ok,
            "writers_overlapped":_writers_overlapped,"writers_ok":writer_failure.is_none(),
            "stages_ok":stages["passed"],"observers_ok":observer_errors.is_empty()
        });
        clean_result["passed"] = json!(passed);
        clean_result["replicas_verified"] = json!(replicas_verified);
        clean_result["role_changes"] = json!(role_changes);
        if passed {
            evidence
                .finish_legacy_clean(clean_result, response.status)
                .unwrap();
        } else {
            evidence.record("clean_result", clean_result);
        }
        passed
    };
    assert!(
        passed,
        "clean M3 failed; evidence {}",
        evidence.root.display()
    );
    println!("M3 evidence {}", evidence.root.display());
}

#[cfg(feature = "od7-read-trace")]
fn finish_history(evidence: &mut Evidence, process_root: &Path) -> io::Result<bool> {
    let mut registration = Registration::read_timeline(&evidence.root)?;
    let nodes = read_index_trace::fixture_member_nodes(process_root, &registration.members);
    bundle::export_logs(&evidence.root, process_root, nodes.as_ref().copied().ok())?;

    let started = Instant::now();
    let mut stores = Vec::new();
    let mut unreadable = Vec::new();
    match tempfile::tempdir() {
        Ok(copies) => {
            for (slot, report) in
                epoch_store::read_stopped_stores(process_root, &registration.members, copies.path())
            {
                match report {
                    Ok(report) => stores.push(report),
                    Err(error) => unreadable.push(json!({"error":"stopped_store_unreadable",
                        "member_slot":slot,"kind":format!("{:?}", error.kind())})),
                }
            }
        }
        Err(error) => unreadable.push(
            json!({"error":"stopped_store_copy_unavailable","kind":format!("{:?}", error.kind())}),
        ),
    }
    bundle::write_json(&evidence.root, bundle::STORES, &stores)?;
    let sled_read_us = started.elapsed().as_micros();
    if !unreadable.is_empty() {
        evidence.record("stopped_store_errors", json!(unreadable));
    }
    let mut assessed = nodes.and_then(|_| registration.load_terminal_cuts(&evidence.root))
        .and_then(|()| read_index_trace::evaluate(&evidence.root, &registration, &stores))
        .inspect_err(|error| {
            let _ = bundle::write_json(&evidence.root, bundle::VERDICT, &json!({
                "passed":false,"reasons":[{"error":"evidence_invalid","detail":error.to_string()}]
            }));
        })?;
    assessed.verdict["cost"]["sled_read_us"] = json!(sled_read_us);
    assessed.verdict["cost"]["checker_peak_rss_bytes"] = json!(bundle::peak_rss_bytes());
    bundle::write_history(&evidence.root, &assessed.history)?;
    bundle::write_json(&evidence.root, "m3-read-index.json", &assessed.trace)?;
    evidence.finish_bundle(
        registration.writer_attempts.iter().flatten().count(),
        assessed.verdict,
    )
}
