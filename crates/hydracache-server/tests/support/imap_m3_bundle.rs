use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io::{self, BufRead, BufReader, BufWriter, Write};
use std::path::{Path, PathBuf};
use std::time::Instant;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use super::imap_hc2_campaign::digest_file;

pub(super) const RAFT: &str = "m3-raft.jsonl";
pub(super) const HISTORY: &str = "m3-history.jsonl";
pub(super) const VERDICT: &str = "m3-verdict.json";
pub(super) const STORES: &str = "epoch-store.json";
const MANIFEST: &str = "SHA256SUMS";
const WRITERS: [&str; 2] = ["writer-1.jsonl", "writer-2.jsonl"];
const FILES: [&str; 8] = [
    "timeline.jsonl",
    "admin-response.body",
    "m3-read-index.json",
    RAFT,
    HISTORY,
    super::clean_audit::read_evidence::FILE,
    STORES,
    VERDICT,
];

pub(super) fn process_root(root: &Path) -> PathBuf {
    let mut name = root.file_name().unwrap_or_default().to_os_string();
    name.push(".processes");
    root.with_file_name(name)
}

pub(super) fn json_line(mut output: impl Write, value: &impl Serialize) -> io::Result<()> {
    serde_json::to_writer(&mut output, value)?;
    writeln!(output)
}

pub(super) fn write_json(root: &Path, name: &str, value: &impl Serialize) -> io::Result<()> {
    let mut output = BufWriter::new(File::create(root.join(name))?);
    json_line(&mut output, value)?;
    output.flush()?;
    output.get_ref().sync_all()
}

pub(super) fn mark_incomplete(root: &Path) -> io::Result<()> {
    let mut verdict = fs::read(root.join(VERDICT)).ok()
        .and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok())
        .filter(Value::is_object)
        .unwrap_or_else(|| json!({
            "history_profile":super::history::HistoryProfile::V2,
            "results":{
                "history_valid":null,"copies_valid":null,"trace_complete":false,
                "writers_progress":null,"zero_unknown":null,"all_writes_applied":null,"drain_valid":null
            },
            "counts":{},"reasons":[]
        }));
    verdict["passed"] = json!(false);
    if let Some(reasons) = verdict["reasons"].as_array_mut() {
        reasons.push(json!({"error":"evidence_incomplete"}));
    }
    write_json(root, VERDICT, &verdict)
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct SourceLine {
    member_slot: u8,
    line: usize,
    text: String,
}

fn relevant(text: &str) -> bool {
    [
        "HYDRACACHE_M3_EPOCH ",
        "HYDRACACHE_M3_PUT_RAFT ",
        "HYDRACACHE_M3_READ_INDEX ",
        "HYDRACACHE_M3_PUT_PATH ",
        "HYDRACACHE_M3_REPLY ",
        "HYDRACACHE_M3_OWNER_CALL ",
        "HYDRACACHE_M3_AUDIT ",
    ]
    .iter()
    .chain(super::LOG_PREFIXES)
    .any(|prefix| text.starts_with(prefix))
}

pub(super) fn export_logs(root: &Path, logs: &Path, nodes: Option<[u64; 3]>) -> io::Result<()> {
    let mut output = BufWriter::new(File::create_new(root.join(RAFT))?);
    json_line(&mut output, &json!({"member_raft_nodes":nodes}))?;
    let mut first_error = None;
    for member_slot in 0..3 {
        let mut copy_member = || -> io::Result<()> {
            let mut reader =
                BufReader::new(File::open(logs.join(format!("member-{member_slot}.log")))?);
            let mut line = 0;
            let mut text = String::new();
            while reader.read_line(&mut text)? != 0 {
                line += 1;
                if relevant(&text) {
                    json_line(
                        &mut output,
                        &SourceLine {
                            member_slot,
                            line,
                            text: std::mem::take(&mut text),
                        },
                    )?;
                }
                text.clear();
            }
            Ok(())
        };
        if let Err(error) = copy_member() {
            first_error.get_or_insert(error);
        }
    }
    output.flush()?;
    output.get_ref().sync_all()?;
    first_error.map_or(Ok(()), Err)
}

pub(super) type MemberLines = [Vec<(usize, String)>; 3];

pub(super) fn invalid(reason: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, reason)
}

pub(super) fn read_json(root: &Path, file: &str) -> io::Result<Value> {
    Ok(serde_json::from_reader(BufReader::new(File::open(
        root.join(file),
    )?))?)
}

#[derive(Default)]
pub(super) struct Timeline(BTreeMap<String, Vec<Value>>);

impl Timeline {
    pub(super) fn read(root: &Path) -> io::Result<Self> {
        let mut timeline = Self::default();
        let mut elapsed = 0;
        for line in BufReader::new(File::open(root.join("timeline.jsonl"))?).lines() {
            let row: Value = serde_json::from_str(&line?)?;
            let stage = row["stage"]
                .as_str()
                .ok_or_else(|| invalid("invalid_timeline_stage"))?;
            elapsed = row["elapsed_ms"]
                .as_u64()
                .filter(|&time| time >= elapsed)
                .ok_or_else(|| invalid("invalid_timeline_clock"))?;
            timeline
                .0
                .entry(stage.to_owned())
                .or_default()
                .push(row["data"].clone());
        }
        Ok(timeline)
    }

    pub(super) fn rows(&self, stage: &str) -> &[Value] {
        self.0.get(stage).map_or(&[], Vec::as_slice)
    }

    pub(super) fn one(&self, stage: &str) -> io::Result<&Value> {
        match self.rows(stage) {
            [row] => Ok(row),
            _ => Err(invalid(&format!("expected one timeline row: {stage}"))),
        }
    }
}

pub(super) fn stage_samples(timeline: &Timeline, members: &MemberLines) -> io::Result<Vec<Value>> {
    let bad = || invalid("invalid_stage_observation");
    let start: [usize; 3] = Deserialize::deserialize(&timeline.one("admin_post")?["log_lines"])?;
    let end: [usize; 3] = Deserialize::deserialize(&timeline.one("departing_exit")?["log_lines"])?;
    let mut expected = BTreeMap::new();
    for (slot, rows) in members.iter().enumerate() {
        if end[slot] < start[slot] {
            return Err(bad());
        }
        for (line, text) in rows {
            if (start[slot] < *line
                && *line <= end[slot]
                && super::LOG_PREFIXES
                    .iter()
                    .any(|prefix| text.starts_with(prefix)))
                || text.starts_with("HYDRACACHE_TEST_RAFT_OUTBOUND_FAULT_HIT ")
            {
                expected.insert((slot, *line), text);
            }
        }
    }
    let mut samples = Vec::new();
    let mut previous_time = 0;
    let mut previous_line = start;
    for sample in timeline.rows("stage_observed") {
        let slot: usize = Deserialize::deserialize(&sample["slot"]).map_err(|_| bad())?;
        let line: usize = Deserialize::deserialize(&sample["source_line"]).map_err(|_| bad())?;
        let time = sample["since_post_us"].as_u64().ok_or_else(bad)?;
        let last_poll = sample["previous_poll_us"].as_u64().ok_or_else(bad)?;
        let text = expected.remove(&(slot, line)).ok_or_else(bad)?;
        if sample["file"] != RAFT
            || line <= previous_line[slot]
            || time < previous_time
            || last_poll > time
        {
            return Err(bad());
        }
        previous_time = time;
        previous_line[slot] = line;
        let mut sample = sample.clone();
        sample["line"] = json!(text.trim_end_matches(['\r', '\n']));
        samples.push(sample);
    }
    if !expected.is_empty() {
        return Err(invalid("missing_stage_observation"));
    }
    Ok(samples)
}

pub(super) fn drain_checks(
    root: &Path,
    timeline: &Timeline,
    members: &MemberLines,
    registration: &super::history::Registration,
) -> io::Result<Value> {
    let registered = timeline.one("registration")?;
    if registered["ports"] != json!(super::PORTS)
        || registered["members"]
            != json!(super::PORTS[..3]
                .iter()
                .map(|port| format!("member-127-0-0-1-{port}"))
                .collect::<Vec<_>>())
        || registered["drain_ms"] != super::DRAIN_MS
        || registered["max_writer_attempts"] != super::MAX_ATTEMPTS
        || registered["forward_writers"] != registration.forward
        || registered["put_timeout_ms"] != json!(super::writer::PUT_TIMEOUT.as_millis())
        || registered["admin_timeout_ms"] != json!(super::writer::ADMIN_TIMEOUT.as_millis())
    {
        return Err(invalid("invalid_clean_registration"));
    }
    for (stage, count) in [("pre_start_disk", 1), ("pre_post_disk", 3)] {
        let row = timeline.one(stage)?;
        if row["reserve_bytes"] != super::RESERVE_BYTES
            || row["image_work_bytes"] != super::IMAGE_WORK_BYTES
            || !row["available_bytes"].as_array().is_some_and(|values| {
                values.len() == count
                    && values.iter().all(|value| {
                        value.as_u64().is_some_and(|bytes| {
                            bytes >= super::RESERVE_BYTES + super::IMAGE_WORK_BYTES
                        })
                    })
            })
        {
            return Err(invalid("invalid_clean_disk_reserve"));
        }
    }
    let copy = &registration.fixture["copy"];
    let partition: u32 = Deserialize::deserialize(&copy["partition"])?;
    let post = timeline.one("admin_post")?;
    if post["partition"] != partition || post["since_post_us"] != 0 {
        return Err(invalid("invalid_admin_post"));
    }
    let image = copy["image_sha256"]
        .as_str()
        .ok_or_else(|| invalid("invalid_source_image"))?;
    let bytes = copy["encoded_image_bytes"]
        .as_u64()
        .ok_or_else(|| invalid("invalid_source_image"))?;
    if !(super::SEED_BYTES as u64..=super::IMAGE_WORK_BYTES).contains(&bytes)
        || !registered["expected_image_sha256"].is_null()
            && registered["expected_image_sha256"] != image
        || !registered["expected_image_bytes"].is_null()
            && registered["expected_image_bytes"] != bytes
        || copy["slots"] != json!([0, 1])
        || copy["value_bytes"] != super::SEED_BYTES
    {
        return Err(invalid("invalid_source_image"));
    }
    let audit_lines = copy["audit_lines"]
        .as_array()
        .filter(|rows| rows.len() == 2)
        .ok_or_else(|| invalid("invalid_image_observation"))?;
    for (slot, source) in audit_lines.iter().enumerate() {
        let reference = &source[1];
        let line: usize = Deserialize::deserialize(&reference["line"])?;
        let text = members[slot]
            .binary_search_by_key(&line, |row| row.0)
            .ok()
            .map(|index| &members[slot][index].1)
            .ok_or_else(|| invalid("invalid_image_observation"))?;
        let digest: hydracache_server::IMapReplicaDigest =
            Deserialize::deserialize(&copy["checkpoint"]["digests"][slot])?;
        if reference["file"] != RAFT
            || reference["member_slot"] != slot
            || source[0] != bytes
            || !text.starts_with("HYDRACACHE_M3_AUDIT ")
            || super::field(text, "partition").and_then(|part| part.parse().ok()) != Some(partition)
            || super::field(text, "image") != Some(image)
            || super::field(text, "bytes").and_then(|num| num.parse().ok()) != Some(bytes)
            || super::super::hex_digest(&digest.image_sha256) != image
            || (digest.rows, digest.retained_outcomes, digest.prefix.version) != (1, 1, 1)
        {
            return Err(invalid("invalid_image_observation"));
        }
    }
    let samples = stage_samples(timeline, members)?;
    let stages = super::check_stages(&samples, partition, image, bytes);
    if *timeline.one("stage_summary")? != stages {
        return Err(invalid("stage_summary_mismatch"));
    }
    let admin = timeline.one("admin_response")?;
    let body_bytes = fs::read(root.join("admin-response.body"))?;
    if admin["body_file"] != "admin-response.body"
        || admin["body_sha256"] != super::sha256_hex(&body_bytes)
    {
        return Err(invalid("admin_body_digest_mismatch"));
    }
    let body: Value = serde_json::from_slice(&body_bytes)?;
    let post_us = admin["since_post_us"]
        .as_u64()
        .ok_or_else(|| invalid("invalid_admin_response_time"))?;
    let headers_us = admin["headers_since_post_us"].as_u64();
    let timed_out = admin["timed_out"]
        .as_bool()
        .ok_or_else(|| invalid("invalid_admin_timeout_state"))?;
    let exit = timeline.one("departing_exit")?;
    let observer_errors = exit["observer_errors"]
        .as_array()
        .ok_or_else(|| invalid("invalid_observer_errors"))?;
    let deadline_us = super::DRAIN_MS * 1_000;
    Ok(json!({
        "http_ok":admin["status"] == 200 && !timed_out && admin["error"].is_null() && headers_us.is_some_and(|headers| headers <= post_us),
        "within_deadline":post_us <= deadline_us && exit["success"] == true
            && exit["status"] == "exit status: 0" && exit["since_post_us"].as_u64().is_some_and(|time| time <= deadline_us),
        "drain_body_ok":body["drain"]["timed_out"] == false && body["drain"]["remaining"] == 0,
        "stages_ok":stages["passed"], "observers_ok":observer_errors.is_empty()
    }))
}

pub(super) fn read_logs(root: &Path) -> io::Result<([u64; 3], MemberLines)> {
    let invalid = || {
        io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid M3 Raft evidence provenance",
        )
    };
    let mut lines = BufReader::new(File::open(root.join(RAFT))?).lines();
    let header: Value = serde_json::from_str(&lines.next().ok_or_else(invalid)??)?;
    let nodes: [u64; 3] = Deserialize::deserialize(&header["member_raft_nodes"])?;
    if nodes.contains(&0) || nodes[0] == nodes[1] || nodes[0] == nodes[2] || nodes[1] == nodes[2] {
        return Err(invalid());
    }
    let mut members = [Vec::new(), Vec::new(), Vec::new()];
    let mut previous = (0, 0);
    for line in lines {
        let row: SourceLine = serde_json::from_str(&line?)?;
        let pos = (row.member_slot, row.line);
        let Some(member) = members.get_mut(usize::from(row.member_slot)) else {
            return Err(invalid());
        };
        if row.line == 0
            || pos <= previous
            || !relevant(&row.text)
            || row.text.trim_end_matches(['\r', '\n']).contains('\n')
        {
            return Err(invalid());
        }
        previous = pos;
        member.push((row.line, row.text));
    }
    Ok((nodes, members))
}

fn history_rows(mut output: impl Write, proof: &Value) -> io::Result<()> {
    let summary = proof.as_object().map(|report| {
        report
            .iter()
            .filter(|(key, _)| !matches!(key.as_str(), "prefix_entries" | "put_effect_origins"))
            .collect::<BTreeMap<_, _>>()
    });
    json_line(&mut output, &json!({"event":"summary","data":summary}))?;
    for row in proof["prefix_entries"].as_array().into_iter().flatten() {
        json_line(
            &mut output,
            &json!({
                "event":"prefix_entry","index":row["index"],"result":row["result"],"members":row["members"],
            }),
        )?;
    }
    for row in proof["put_effect_origins"].as_array().into_iter().flatten() {
        json_line(&mut output, &json!({"event":"effect_origin","data":row}))?;
    }
    Ok(())
}

#[cfg(any(test, target_os = "linux"))]
pub(super) fn write_history(root: &Path, proof: &Value) -> io::Result<()> {
    let mut output = BufWriter::new(File::create(root.join(HISTORY))?);
    history_rows(&mut output, proof)?;
    output.flush()?;
    output.get_ref().sync_all()
}

pub(super) fn verify_history_file(root: &Path, proof: &Value) -> io::Result<()> {
    let mut expected = Vec::new();
    history_rows(&mut expected, proof)?;
    if expected != fs::read(root.join(HISTORY))? {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "M3 history report differs from replay",
        ));
    }
    Ok(())
}

type Manifest = BTreeMap<String, (String, u64)>;

fn checksum(root: &Path, name: &str) -> io::Result<(String, u64)> {
    let path = root.join(name);
    let metadata = fs::symlink_metadata(&path)?;
    if !metadata.file_type().is_file() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("invalid evidence file {name}"),
        ));
    }
    Ok((digest_file(&path)?, metadata.len()))
}

fn manifest_text(entries: &Manifest) -> String {
    entries
        .iter()
        .map(|(name, (hash, _))| format!("{hash}  {name}\n"))
        .collect()
}

fn candidates() -> impl Iterator<Item = &'static str> {
    FILES.into_iter().chain(WRITERS)
}

pub(super) fn preserve_partial(root: &Path) -> io::Result<()> {
    let mut first_error = None;
    let mut entries = Manifest::new();
    for name in candidates() {
        match checksum(root, name) {
            Ok(entry) => {
                entries.insert(name.to_owned(), entry);
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => {
                first_error.get_or_insert(error);
            }
        }
    }
    fs::write(root.join(MANIFEST), manifest_text(&entries))?;
    first_error.map_or(Ok(()), Err)
}

fn required(writers: usize) -> impl Iterator<Item = &'static str> {
    FILES.into_iter().chain(WRITERS.into_iter().take(writers))
}

pub(super) fn seal(root: &Path, writers: usize, mut verdict: Value) -> io::Result<()> {
    let started = Instant::now();
    let mut entries = Manifest::new();
    for name in required(writers).filter(|name| *name != VERDICT) {
        entries.insert(name.to_owned(), checksum(root, name)?);
    }
    verdict["cost"]["checksums_us"] = json!(started.elapsed().as_micros());
    let mut sizes: BTreeMap<_, _> = entries
        .iter()
        .map(|(name, (_, bytes))| (name.as_str(), *bytes))
        .collect();
    let manifest_bytes = required(writers).map(|name| 67 + name.len() as u64).sum();
    sizes.insert(MANIFEST, manifest_bytes);
    let payload: u64 = sizes.values().sum();
    let puts = verdict["counts"]["puts"]["attempts"].as_u64().unwrap_or(0);
    let mut verdict_bytes = 0;
    loop {
        sizes.insert(VERDICT, verdict_bytes);
        let total = payload + verdict_bytes;
        verdict["cost"]["file_bytes"] = json!(sizes);
        verdict["cost"]["bundle_bytes"] = json!(total);
        verdict["cost"]["bytes_per_put"] = json!((puts != 0).then(|| total.div_ceil(puts)));
        let actual = serde_json::to_vec(&verdict)?.len() as u64 + 1;
        if actual == verdict_bytes {
            break;
        }
        verdict_bytes = actual;
    }
    let mut bytes = Vec::new();
    json_line(&mut bytes, &verdict)?;
    entries.insert(
        VERDICT.to_owned(),
        (super::sha256_hex(&bytes), verdict_bytes),
    );
    let mut manifest = File::create(root.join(MANIFEST))?;
    manifest.write_all(manifest_text(&entries).as_bytes())?;
    manifest.sync_all()?;
    // Publishing the verdict is the last fallible step. Until then the
    // manifest cannot verify, and the final verdict path cannot show success.
    let mut pending = tempfile::NamedTempFile::new_in(root)?;
    pending.write_all(&bytes)?;
    pending.as_file().sync_all()?;
    pending
        .persist(root.join(VERDICT))
        .map_err(|error| error.error)?;
    Ok(())
}

pub(super) fn verify_manifest(root: &Path, writers: usize) -> io::Result<()> {
    for name in WRITERS.into_iter().skip(writers) {
        match fs::symlink_metadata(root.join(name)) {
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
            Ok(_) => return Err(invalid("unexpected_writer_file")),
        }
    }
    let mut entries = Manifest::new();
    for name in required(writers) {
        entries.insert(name.to_owned(), checksum(root, name)?);
    }
    if fs::read_to_string(root.join(MANIFEST))? != manifest_text(&entries) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "M3 evidence checksum mismatch",
        ));
    }
    let file = File::open(root.join("timeline.jsonl"))?;
    let last = BufReader::new(file)
        .lines()
        .last()
        .transpose()?
        .unwrap_or_default();
    let terminal: Value = serde_json::from_str(&last)?;
    if terminal["stage"] != "complete" {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "M3 evidence incomplete",
        ));
    }
    Ok(())
}

#[cfg(target_os = "linux")]
pub(super) fn peak_rss_bytes() -> Option<u64> {
    let status = fs::read_to_string("/proc/self/status").ok()?;
    let kb = status
        .lines()
        .find_map(|line| line.strip_prefix("VmHWM:"))?;
    let (amount, unit) = kb.trim().split_once(char::is_whitespace)?;
    (unit.trim() == "kB").then_some(amount.parse::<u64>().ok()?.checked_mul(1024)?)
}

#[test]
fn plan027_6e_review1_failed_manifest_never_publishes_success() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    for name in required(0).filter(|name| *name != VERDICT) {
        fs::write(root.join(name), "{}\n").unwrap();
    }
    fs::create_dir(root.join(MANIFEST)).unwrap();
    assert!(seal(root, 0, json!({"passed":true})).is_err());
    assert!(!root.join(VERDICT).exists());
}

#[test]
fn plan027_6e_review1_partial_close_is_negative_at_each_publication_step() {
    for (number, obstruction) in ["missing_input", "timeline_write", MANIFEST, VERDICT]
        .into_iter()
        .enumerate()
    {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().join(format!("bundle-{number}"));
        let mut evidence = super::Evidence::new(root.clone());
        evidence.bundled = true;
        for name in required(0).filter(|name| !matches!(*name, VERDICT | "timeline.jsonl")) {
            if obstruction != "missing_input" || name != STORES {
                fs::write(root.join(name), "{}\n").unwrap();
            }
        }
        match obstruction {
            MANIFEST | VERDICT => fs::create_dir(root.join(obstruction)).unwrap(),
            "timeline_write" => evidence.trace = File::open(root.join("timeline.jsonl")).unwrap(),
            _ => {}
        }
        assert!(
            evidence.finish_bundle(0, json!({"passed":true})).is_err(),
            "{obstruction}"
        );
        drop(evidence);
        let timeline = fs::read_to_string(root.join("timeline.jsonl")).unwrap();
        assert!(!timeline.contains("\"passed\":true"), "{obstruction}");
        if obstruction != VERDICT {
            assert_eq!(
                read_json(&root, VERDICT).unwrap()["passed"],
                false,
                "{obstruction}"
            );
        }
        assert!(verify_manifest(&root, 0).is_err(), "{obstruction}");
    }
}

#[test]
fn plan027_6e_portable_bundle_rejects_missing_files_and_incomplete_timeline() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path().join("bundle");
    let raw = process_root(&root);
    fs::create_dir(&root).unwrap();
    fs::create_dir(&raw).unwrap();
    for slot in 0..3 {
        fs::write(
            raw.join(format!("member-{slot}.log")),
            "ignored\nHYDRACACHE_M3_EPOCH {}\n",
        )
        .unwrap();
    }
    fs::write(raw.join("server.key"), "fixture private material").unwrap();
    export_logs(&root, &raw, Some([1, 2, 3])).unwrap();
    let (_, rows) = read_logs(&root).unwrap();
    assert_eq!(rows[0], [(2, "HYDRACACHE_M3_EPOCH {}\n".to_owned())]);
    for name in required(1).filter(|name| !matches!(*name, RAFT | HISTORY)) {
        fs::write(root.join(name), "{}\n").unwrap();
    }
    fs::write(root.join("timeline.jsonl"), "{\"stage\":\"complete\"}\n").unwrap();
    preserve_partial(&root).unwrap();
    assert!(!root.join("server.key").exists());
    assert!(!fs::read_to_string(root.join(MANIFEST))
        .unwrap()
        .contains("server.key"));
    assert!(verify_manifest(&root, 1).is_err());
    fs::write(root.join(HISTORY), "{}\n").unwrap();
    seal(&root, 1, json!({"counts":{"puts":{"attempts":2}}})).unwrap();
    verify_manifest(&root, 1).unwrap();
    let verdict: Value = serde_json::from_slice(&fs::read(root.join(VERDICT)).unwrap()).unwrap();
    let mut total = 0;
    for (name, bytes) in verdict["cost"]["file_bytes"].as_object().unwrap() {
        let actual = fs::metadata(root.join(name)).unwrap().len();
        assert_eq!(*bytes, actual, "{name}");
        total += actual;
    }
    assert_eq!(verdict["cost"]["bundle_bytes"], total);
    assert_eq!(verdict["cost"]["bytes_per_put"], total.div_ceil(2));
    fs::write(root.join("timeline.jsonl"), "{\"stage\":\"incomplete\"}\n").unwrap();
    assert!(verify_manifest(&root, 1).is_err());
    preserve_partial(&root).unwrap();
    assert!(verify_manifest(&root, 1).is_err());
}
