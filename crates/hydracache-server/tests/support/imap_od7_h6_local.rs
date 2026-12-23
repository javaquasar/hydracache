//! Local C1 test adapter for the existing three-member H4/H6 gate.
use std::fs::{self, File};
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};

use serde::Serialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use super::{monotonic_ns, space, write_json, Clock, Diagnostic, ServerTrace, MIB};

#[cfg(feature = "od7-r9")]
pub(in crate::imap_od7) fn local_h6_now() -> u64 {
    monotonic_ns()
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize)]
struct Snapshot {
    bytes: u64,
    rows: u64,
    sha256: Option<String>,
}

#[derive(Clone, Copy)]
struct Block {
    index: usize,
    marked: bool,
    preload_off_epoch: u64,
    enabled_epoch: Option<u64>,
}

pub(in crate::imap_od7) struct LocalH6 {
    trace: ServerTrace,
    diagnostic: Diagnostic,
    trace_root: PathBuf,
    evidence: PathBuf,
    private: PathBuf,
    pids: Option<[u32; 3]>,
    before: [Snapshot; 3],
    prepared: Option<u64>,
    block: Option<Block>,
    poisoned: bool,
}

impl LocalH6 {
    #[cfg(feature = "od7-r9")]
    pub(in crate::imap_od7) fn create(
        trace_root: &Path,
        evidence: &Path,
        private: &Path,
    ) -> Result<Self, String> {
        if std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref() != Ok("1") {
            return Err("local H6 requires the daemon process test flag".into());
        }
        let diagnostic = Diagnostic::from_local_env(evidence, private)?;
        let trace_root = trace_root
            .canonicalize()
            .map_err(|error| error.to_string())?;
        if !trace_root.is_dir()
            || trace_root.starts_with(&diagnostic.root)
            || diagnostic.root.starts_with(&trace_root)
        {
            return Err("local H6 needs separate control and diagnostic directories".into());
        }
        if fs::read_dir(&diagnostic.root)
            .map_err(|error| error.to_string())?
            .next()
            .is_some()
        {
            return Err("local H6 needs a fresh diagnostic directory".into());
        }
        let trace = ServerTrace::create(&trace_root, Some(&diagnostic))?;
        let result = Self {
            trace,
            diagnostic,
            trace_root,
            evidence: evidence.into(),
            private: private.into(),
            pids: None,
            before: Default::default(),
            prepared: None,
            block: None,
            poisoned: false,
        };
        result.reserve()?;
        Ok(result)
    }

    pub(in crate::imap_od7) fn reserve(&self) -> Result<(), String> {
        let private = if self.private.is_dir() {
            &self.private
        } else {
            self.private.parent().ok_or("missing private volume")?
        };
        for path in [
            private,
            self.evidence.as_path(),
            self.trace_root.as_path(),
            self.diagnostic.root.as_path(),
        ] {
            space(path, 64 * MIB)?;
        }
        Ok(())
    }

    pub(in crate::imap_od7) async fn before_preload(
        &mut self,
        pids: [u32; 3],
    ) -> Result<(), String> {
        if self.poisoned || self.block.is_some() || self.prepared.is_some() {
            return Err("local H6 is not ready for preload".into());
        }
        if pids.contains(&0)
            || pids[0] == pids[1]
            || pids[1] == pids[2]
            || pids[0] == pids[2]
            || self.pids.is_some_and(|expected| expected != pids)
        {
            return Err("local H6 member PID roster changed or is invalid".into());
        }
        self.pids = Some(pids);
        self.poisoned = true;
        self.reserve()?;
        self.trace.gate(false).await?;
        self.trace.off_receipt()?;
        self.trace.verify_files()?;
        self.verify_no_changes()?;
        self.prepared = Some(self.trace.epoch());
        self.poisoned = false;
        Ok(())
    }

    pub(in crate::imap_od7) async fn begin(
        &mut self,
        index: usize,
        marked: bool,
        pids: [u32; 3],
    ) -> Result<(), String> {
        if self.poisoned || self.block.is_some() || self.pids != Some(pids) {
            return Err("local H6 registration is unavailable or changed".into());
        }
        let preload_off_epoch = self
            .prepared
            .take()
            .ok_or("local H6 preload gate missing")?;
        let block = Block {
            index,
            marked,
            preload_off_epoch,
            enabled_epoch: marked.then(|| self.trace.epoch() + 1),
        };
        self.block = Some(block);
        self.poisoned = true;
        self.reserve()?;
        self.trace.verify_files()?;
        self.verify_no_changes()?;
        if marked {
            self.trace.gate(true).await?;
            for pid in pids {
                if !fs::symlink_metadata(self.diagnostic.root.join(format!("h6-{pid}.tsv")))
                    .is_ok_and(|file| file.is_file())
                {
                    return Err(format!(
                        "H4 is ON but H6 capture file is missing for PID {pid}"
                    ));
                }
            }
        }
        self.poisoned = false;
        Ok(())
    }

    #[cfg(feature = "od7-r9")]
    pub(in crate::imap_od7) async fn abort(&mut self) -> Result<(), String> {
        self.poisoned = true;
        self.prepared = None;
        if let Some(block) = self.block.take() {
            let result = self.trace.gate(false).await;
            write_json(
                &self
                    .diagnostic
                    .root
                    .join(format!("local-h6-abort-{:03}.json", block.index)),
                &json!({"schema_version":1,"block_index":block.index,"disabled_epoch":self.trace.epoch(),
                    "gate_issue":result.as_ref().err(),"complete":false}),
            )?;
            result?;
        }
        Ok(())
    }

    pub(in crate::imap_od7) async fn finish(
        &mut self,
        index: usize,
        clock: Clock,
        window_end_ns: u64,
        elapsed_ns: u64,
        window_observed: u64,
        drain_observed: u64,
    ) -> Result<Value, String> {
        if self.poisoned || self.block.is_none_or(|block| block.index != index) {
            return Err("local H6 is missing its matching open block".into());
        }
        let block = self.block.take().expect("checked open block");
        let pids = self.pids.expect("prepared H6 PID roster");
        self.poisoned = true;
        let close_check = monotonic_ns();
        let gate = self.trace.gate(false).await;
        let disabled_epoch = self.trace.epoch();
        let phase_clock_ok = clock.bridge_before_ns <= clock.bridge_after_ns
            && window_end_ns <= elapsed_ns
            && window_observed <= drain_observed
            && drain_observed <= close_check
            && clock
                .bridge_before_ns
                .checked_add(clock.start_lead_ns)
                .and_then(|start| start.checked_add(window_end_ns))
                .is_some_and(|earliest| earliest <= window_observed)
            && clock
                .bridge_before_ns
                .checked_add(clock.start_lead_ns)
                .and_then(|start| start.checked_add(elapsed_ns))
                .is_some_and(|earliest| earliest <= drain_observed);
        let sidecar = write_json(
            &self
                .diagnostic
                .root
                .join(format!("window-{index:03}-measurement.json")),
            &json!({"schema_version":1,"block_index":index,"phase":"measurement","marked":block.marked,
                "clock_identity":self.diagnostic.clock_identity,"clock":clock,
                "window_end_ns":window_end_ns,"elapsed_ns":elapsed_ns,
                "window_end_observed_mono_ns":window_observed,"drain_completed_observed_mono_ns":drain_observed}),
        );
        let markers = if gate.is_ok() {
            if block.marked {
                let marks = self.trace.collect();
                if marks["errors"].as_array().is_some_and(Vec::is_empty) {
                    self.trace.verify_files().map(|()| marks)
                } else {
                    Err(format!("H4 marker validation failed: {}", marks["errors"]))
                }
            } else {
                self.trace
                    .off_receipt()
                    .and_then(|receipt| self.trace.verify_files().map(|()| receipt))
            }
        } else {
            Err("server marker gate close failed".into())
        };
        let mut files = Vec::new();
        let mut snapshots = self.before.clone();
        let mut errors = Vec::new();
        for (slot, pid) in pids.into_iter().enumerate() {
            let name = format!("h6-{pid}.tsv");
            let previous = &self.before[slot];
            match snapshot(
                &self.diagnostic.root.join(&name),
                pid,
                &self.diagnostic.clock_identity,
                previous,
                block.enabled_epoch.map(|open| (open, disabled_epoch)),
            ) {
                Ok((file, event_rows)) => {
                    files.push(
                        json!({"slot":slot,"pid":pid,"file":name,"before_bytes":previous.bytes,
                        "bytes":file.bytes,"rows":file.rows,"sha256":file.sha256,
                        "present":file.sha256.is_some(),"event_rows":event_rows}),
                    );
                    snapshots[slot] = file;
                }
                Err(error) => errors.push(json!({"slot":slot,"pid":pid,"file":name,"issue":error})),
            }
        }
        let issue = gate
            .err()
            .or_else(|| (!phase_clock_ok).then(|| "invalid local H6 window clock".into()))
            .or_else(|| sidecar.err())
            .or_else(|| markers.as_ref().err().cloned())
            .or_else(|| (!errors.is_empty()).then(|| "H6 files are missing or incomplete".into()))
            .or_else(|| self.reserve().err());
        write_json(
            &self
                .diagnostic
                .root
                .join(format!("local-h6-block-{index:03}.json")),
            &json!({"schema_version":1,"block_index":index,"marked":block.marked,"pids":pids,
                "preload_off_epoch":block.preload_off_epoch,"enabled_epoch":block.enabled_epoch,
                "disabled_epoch":disabled_epoch,"files":files,"errors":errors,"issue":issue}),
        )?;
        if let Some(issue) = issue {
            return Err(issue);
        }
        self.before = snapshots;
        self.poisoned = false;
        markers
    }

    pub(in crate::imap_od7) fn seal(&self, fixture_passed: bool) -> Result<(), String> {
        let native = self
            .diagnostic
            .retain_native_markers(&self.trace_root, fixture_passed);
        let issue = native
            .err()
            .or_else(|| {
                (self.poisoned || self.block.is_some() || self.prepared.is_some())
                    .then(|| "local H6 fixture did not finish cleanly".into())
            })
            .or_else(|| self.trace.verify_files().err())
            .or_else(|| self.verify_no_changes().err());
        let mut files = Vec::new();
        for (slot, pid) in self.pids.into_iter().flatten().enumerate() {
            let file = &self.before[slot];
            files.push(json!({"slot":slot,"pid":pid,"file":format!("h6-{pid}.tsv"),
                "bytes":file.bytes,"rows":file.rows,"sha256":file.sha256,"present":file.sha256.is_some()}));
        }
        write_json(
            &self.diagnostic.root.join("local-h6-seal.json"),
            &json!({"schema_version":1,"fixture_passed":fixture_passed,"files":files,"issue":issue}),
        )?;
        issue.map_or(Ok(()), Err)
    }

    fn verify_no_changes(&self) -> Result<(), String> {
        let pids = self.pids.ok_or("local H6 PID roster missing")?;
        for file in fs::read_dir(&self.diagnostic.root).map_err(|error| error.to_string())? {
            let file = file.map_err(|error| error.to_string())?;
            let name = file.file_name();
            if name
                .to_str()
                .is_some_and(|name| name.starts_with("h6-") && name.ends_with(".tsv"))
                && !pids
                    .iter()
                    .any(|pid| name == format!("h6-{pid}.tsv").as_str())
            {
                return Err("unexpected H6 capture file outside the member roster".into());
            }
        }
        for (slot, pid) in pids.into_iter().enumerate() {
            snapshot(
                &self.diagnostic.root.join(format!("h6-{pid}.tsv")),
                pid,
                &self.diagnostic.clock_identity,
                &self.before[slot],
                None,
            )?;
        }
        Ok(())
    }
}

fn snapshot(
    path: &Path,
    pid: u32,
    identity: &Value,
    previous: &Snapshot,
    epoch: Option<(u64, u64)>,
) -> Result<(Snapshot, u64), String> {
    let metadata = match fs::symlink_metadata(path) {
        Ok(meta) if meta.is_file() => meta,
        Ok(_) => return Err("H6 capture is not a regular file".into()),
        Err(error)
            if error.kind() == std::io::ErrorKind::NotFound
                && epoch.is_none()
                && previous.sha256.is_none() =>
        {
            return Ok((Snapshot::default(), 0))
        }
        Err(error) => return Err(error.to_string()),
    };
    if epoch.is_none() && previous.sha256.is_none() {
        return Err("H6 capture appeared while OFF".into());
    }
    let mut stream = BufReader::new(File::open(path).map_err(|error| error.to_string())?);
    let mut hash = Sha256::new();
    let mut line = Vec::new();
    let mut bytes = 0;
    for _ in 0..previous.rows {
        read_line(&mut stream, &mut line)?;
        bytes += line.len() as u64;
        hash.update(&line);
    }
    if bytes != previous.bytes
        || previous
            .sha256
            .as_ref()
            .is_some_and(|digest| *digest != crate::hex_digest(&hash.clone().finalize()))
    {
        return Err("H6 capture changed in a previously accepted prefix".into());
    }
    let mut rows = previous.rows;
    // Every successful read updates the complete-file accounting, including framing.
    let mut read = |line: &mut Vec<u8>| -> Result<bool, String> {
        line.clear();
        let count = stream
            .read_until(b'\n', line)
            .map_err(|error| error.to_string())?;
        if count == 0 {
            return Ok(false);
        }
        if !line.ends_with(b"\n") {
            return Err("truncated H6 capture row".into());
        }
        hash.update(&line);
        bytes += count as u64;
        rows += 1;
        Ok(true)
    };
    let count = match epoch {
        Some((open, close)) => {
            if previous.sha256.is_none() {
                new_startup(&mut read, &mut line, pid, identity)?;
            }
            new_block(&mut read, &mut line, open, close)?
        }
        None => 0,
    };
    if read(&mut line)? || metadata.len() != bytes {
        return Err("extra H6 capture rows or changed byte boundary".into());
    }
    Ok((
        Snapshot {
            bytes,
            rows,
            sha256: Some(crate::hex_digest(&hash.finalize())),
        },
        count,
    ))
}

fn read_line(stream: &mut impl BufRead, line: &mut Vec<u8>) -> Result<(), String> {
    line.clear();
    stream
        .read_until(b'\n', line)
        .map_err(|error| error.to_string())?;
    if !line.ends_with(b"\n") {
        return Err("truncated H6 capture prefix".into());
    }
    Ok(())
}

fn fields(line: &[u8]) -> Result<Vec<&str>, String> {
    Ok(std::str::from_utf8(line)
        .map_err(|error| error.to_string())?
        .strip_suffix('\n')
        .ok_or("truncated H6 row")?
        .split('\t')
        .collect())
}

fn number(value: &str) -> Result<u64, String> {
    value.parse().map_err(|_| "invalid H6 numeric field".into())
}

fn bridge(row: &[&str], kind: &str, epoch: u64) -> Result<u64, String> {
    let [ns, actual_epoch, event, "-", tid, lo, hi] = row else {
        return Err("invalid H6 bridge format".into());
    };
    let local_ns = number(ns)?;
    if *event != kind
        || number(actual_epoch)? != epoch
        || number(tid)? == 0
        || number(lo)? > number(hi)?
    {
        return Err("invalid H6 bridge identity or clock".into());
    }
    Ok(local_ns)
}

fn new_startup(
    read: &mut impl FnMut(&mut Vec<u8>) -> Result<bool, String>,
    line: &mut Vec<u8>,
    pid: u32,
    identity: &Value,
) -> Result<(), String> {
    if !read(line)? {
        return Err("H6 startup header missing".into());
    }
    let header = fields(line)?;
    let ["od7-h6-v1", recorded_pid, node, boot, namespace] = header.as_slice() else {
        return Err("invalid H6 startup header".into());
    };
    if number(recorded_pid)? != u64::from(pid)
        || number(node)? == 0
        || identity["boot_id"].as_str() != Some(*boot)
        || identity["time_namespace"].as_str() != Some(*namespace)
        || !read(line)?
        || bridge(&fields(line)?, "clock_origin", 0)? != 0
    {
        return Err("H6 startup PID or clock identity mismatch".into());
    }
    Ok(())
}

fn new_block(
    read: &mut impl FnMut(&mut Vec<u8>) -> Result<bool, String>,
    line: &mut Vec<u8>,
    open: u64,
    close: u64,
) -> Result<u64, String> {
    if close != open + 1 || !read(line)? {
        return Err("missing H6 opening epoch or clock".into());
    }
    let start = bridge(&fields(line)?, "clock_begin", open)?;
    let mut count = 0;
    let mut last_event_ns = start;
    while read(line)? {
        let row = fields(line)?;
        let [ns, epoch, kind, _, tid, ..] = row.as_slice() else {
            return Err("short H6 capture row".into());
        };
        if *kind == "late_event" || number(epoch)? != open || number(tid)? == 0 {
            return Err("late H6 event, unexpected epoch or invalid thread".into());
        }
        match *kind {
            "clock_end" => {
                if bridge(&row, "clock_end", open)? < last_event_ns || !read(line)? {
                    return Err("unordered H6 closing clock or missing receipt".into());
                }
                let receipt = fields(line)?;
                let ["-", epoch, "block_end", "-", tid, end, rows, dropped] = receipt.as_slice()
                else {
                    return Err("invalid H6 block receipt".into());
                };
                if number(epoch)? != open
                    || number(end)? != close
                    || number(tid)? == 0
                    || number(rows)? != count
                    || number(dropped)? != 0
                    || count > 1_000_000
                {
                    return Err(
                        "H6 block receipt reports an unexpected epoch, row count or loss".into(),
                    );
                }
                return Ok(count);
            }
            "clock_origin" | "clock_begin" | "block_end" => {
                return Err("unexpected H6 framing row".into())
            }
            "health_baseline" | "health_publish" => {}
            _ => {
                let value = number(ns)?;
                if value < start {
                    return Err("H6 event predates the opening clock".into());
                }
                last_event_ns = last_event_ns.max(value);
            }
        }
        count += 1;
    }
    Err("H6 closing clock and receipt are missing".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn identity() -> Value {
        json!({"clock":"CLOCK_MONOTONIC","boot_id":"test-boot","time_namespace":"time:[2]"})
    }

    const START: &str =
        "od7-h6-v1\t17\t2\ttest-boot\ttime:[2]\n0\t0\tclock_origin\t-\t7\t1000\t1001\n";
    const BLOCK: &str = "10\t2\tclock_begin\t-\t7\t1010\t1011\n11\t2\thealth_start\t-\t7\t1\n20\t2\tclock_end\t-\t7\t1020\t1021\n-\t2\tblock_end\t-\t7\t3\t1\t0\n";

    #[test]
    fn local_h6_capture_seals_off_and_rejects_late_data() {
        let sandbox = tempfile::tempdir().unwrap();
        let path = sandbox.path().join("h6-17.tsv");
        let empty = Snapshot::default();
        assert_eq!(
            snapshot(&path, 17, &identity(), &empty, None).unwrap(),
            (empty.clone(), 0)
        );
        assert!(snapshot(&path, 17, &identity(), &empty, Some((2, 3))).is_err());
        let raw = format!("{START}{BLOCK}");
        fs::write(&path, &raw).unwrap();
        assert!(snapshot(&path, 17, &identity(), &empty, None).is_err());
        let value = snapshot(&path, 17, &identity(), &empty, Some((2, 3))).unwrap();
        assert_eq!(value.1, 1);
        assert_eq!(value.0.bytes as usize, raw.len());
        assert_eq!(value.0.rows, 6);
        assert_eq!(
            value.0.sha256.as_deref(),
            Some(crate::sha256_hex(raw.as_bytes()).as_str())
        );
        assert_eq!(
            snapshot(&path, 17, &identity(), &value.0, None).unwrap(),
            (value.0.clone(), 0)
        );
        let next = BLOCK
            .replace("\t2\t", "\t5\t")
            .replace("\t3\t1\t0", "\t6\t1\t0");
        fs::write(&path, format!("{raw}{next}")).unwrap();
        assert_eq!(
            snapshot(&path, 17, &identity(), &value.0, Some((5, 6)))
                .unwrap()
                .1,
            1
        );
        fs::write(
            &path,
            format!("{raw}18\t2\tlate_event\t-\t7\thealth_start\t1\n"),
        )
        .unwrap();
        assert!(snapshot(&path, 17, &identity(), &value.0, None).is_err());
        fs::write(&path, raw.replace("1010", "1009")).unwrap();
        assert!(snapshot(&path, 17, &identity(), &value.0, None).is_err());
    }

    #[test]
    fn local_h6_capture_rejects_receipt_count_loss_truncation_and_clocks() {
        let sandbox = tempfile::tempdir().unwrap();
        let path = sandbox.path().join("h6-17.tsv");
        for raw in [
            format!("{START}{}", BLOCK.replace("\t3\t1\t0", "\t4\t1\t0")),
            format!("{START}{}", BLOCK.replace("\t3\t1\t0", "\t3\t0\t0")),
            format!("{START}{}", BLOCK.replace("\t3\t1\t0", "\t3\t1\t1")),
            format!("{START}{}", BLOCK.trim_end()),
            format!("{START}{}", BLOCK.replace("\t1010\t1011", "\t1011\t1010")),
            format!(
                "{START}{}",
                BLOCK.replace("\n11\t2\thealth_start", "\n21\t2\thealth_start")
            ),
            format!("{START}{}", BLOCK.replace("health_start", "late_event")),
        ] {
            fs::write(&path, raw).unwrap();
            assert!(snapshot(&path, 17, &identity(), &Snapshot::default(), Some((2, 3))).is_err());
        }
    }

    #[tokio::test(start_paused = true)]
    async fn local_h6_off_requires_all_three_acknowledgements() {
        let sandbox = tempfile::tempdir().unwrap();
        let trace_root = sandbox.path().join("control");
        let diagnostic = Diagnostic {
            root: sandbox.path().join("diag"),
            clock_identity: identity(),
        };
        fs::create_dir(&trace_root).unwrap();
        fs::create_dir(&diagnostic.root).unwrap();
        let mut trace = ServerTrace::create(&trace_root, Some(&diagnostic)).unwrap();
        for slot in 0..2 {
            fs::write(
                trace_root.join(format!("member-{slot}/ack")),
                "1\t0\t0\t0\t0",
            )
            .unwrap();
        }
        fs::write(trace_root.join("member-2/ack"), "0\t0\t0\t0\t0").unwrap();
        assert!(trace.gate(false).await.is_err());
        let failed: Value =
            serde_json::from_slice(&fs::read(diagnostic.root.join("h4-gate-001.json")).unwrap())
                .unwrap();
        assert!(failed["issue"].is_string());
        assert!(failed["receipts"][0].is_object());
        assert!(failed["receipts"][1].is_object());
        assert!(failed["receipts"][2].is_null());
    }

    // Exercise the same gate, file accounting and final seal as the driver with
    // prerecorded responses only. No process, socket or request generator.
    #[tokio::test]
    async fn local_h6_gate_lifecycle_off_on_off() {
        let sandbox = tempfile::tempdir().unwrap();
        let root = sandbox.path();
        let trace_root = root.join("control");
        fs::create_dir(&trace_root).unwrap();
        let diagnostic = Diagnostic {
            root: root.join("diag"),
            clock_identity: identity(),
        };
        fs::create_dir(&diagnostic.root).unwrap();
        let trace = ServerTrace::create(&trace_root, Some(&diagnostic)).unwrap();
        let mut local = LocalH6 {
            trace,
            diagnostic,
            trace_root,
            evidence: root.into(),
            private: root.into(),
            pids: None,
            before: Default::default(),
            prepared: None,
            block: None,
            poisoned: false,
        };
        let pids = [17, 18, 19];
        let ack = |epoch, enabled| {
            for i in 0..3 {
                fs::write(
                    root.join(format!("control/member-{i}/ack")),
                    format!("{epoch}\t{enabled}\t0\t0\t0"),
                )
                .unwrap();
            }
        };
        for i in 0..3 {
            fs::write(
                root.join(format!("control/member-{i}/od7-read-trace.tsv")),
                b"",
            )
            .unwrap();
        }
        for (index, marked, pre, off) in [(1, false, 1, 2), (2, true, 3, 5), (3, false, 6, 7)] {
            ack(pre, 0);
            local.before_preload(pids).await.unwrap();
            let responses = async {
                if marked {
                    for (i, pid) in pids.into_iter().enumerate() {
                        let request = root.join(format!("control/member-{i}/request"));
                        while fs::read_to_string(&request).ok().as_deref() != Some("4\t1") {
                            tokio::task::yield_now().await;
                        }
                        let header = START.replacen("\t17\t", &format!("\t{pid}\t"), 1);
                        let block = BLOCK
                            .replace("\t2\t", "\t4\t")
                            .replace("\t3\t1\t0\n", "\t5\t1\t0\n");
                        fs::write(
                            root.join(format!("diag/h6-{pid}.tsv")),
                            format!("{header}{block}"),
                        )
                        .unwrap();
                    }
                    ack(pre + 1, 1);
                }
            };
            let (opened, replied) = tokio::join!(
                local.begin(index, marked, pids),
                tokio::time::timeout(std::time::Duration::from_secs(2), responses)
            );
            replied.unwrap();
            opened.unwrap();
            let clock = Clock::capture(std::time::Duration::ZERO);
            let window = monotonic_ns();
            ack(off, 0);
            let receipt = local
                .finish(index, clock, 0, 0, window, monotonic_ns())
                .await
                .unwrap();
            assert_eq!(receipt["epoch"], off);
            let snapshot: Value = serde_json::from_slice(
                &fs::read(root.join(format!("diag/local-h6-block-{index:03}.json"))).unwrap(),
            )
            .unwrap();
            assert_eq!(snapshot["files"][2]["event_rows"], u64::from(marked));
            assert_eq!(snapshot["files"][2]["present"], index >= 2);
        }
        local.seal(true).unwrap();
        assert!(root.join("diag/h4-native-seal.json").is_file());
        assert!(root.join("diag/local-h6-seal.json").is_file());
    }

    #[test]
    #[ignore = "requires an offline copy of the archived H6 traces"]
    fn local194_archived_h6_frames() {
        use std::io::Write;
        let dir = PathBuf::from(std::env::var_os("OD7_194_ARCHIVE_DIAG").unwrap());
        let identity: Value =
            serde_json::from_slice(&fs::read(dir.join("window-001-measurement.json")).unwrap())
                .unwrap();
        let sandbox = tempfile::tempdir().unwrap();
        let mut files = 0;
        for entry in fs::read_dir(dir).unwrap() {
            let path = entry.unwrap().path();
            let Some(number) = path
                .file_name()
                .unwrap()
                .to_str()
                .unwrap()
                .strip_prefix("h6-")
                .and_then(|s| s.strip_suffix(".tsv"))
            else {
                continue;
            };
            let pid: u32 = number.parse().unwrap();
            let copy = sandbox.path().join(number);
            let mut out = File::create_new(&copy).unwrap();
            let mut state = Snapshot::default();
            let mut epochs = vec![];
            for line in BufReader::new(File::open(path).unwrap()).lines() {
                let line = line.unwrap();
                writeln!(out, "{line}").unwrap();
                if line.contains("\tblock_end\t") {
                    let fields: Vec<_> = line.split('\t').collect();
                    let epoch = fields[1].parse().unwrap();
                    let closed = fields[5].parse().unwrap();
                    let (next, count) = snapshot(
                        &copy,
                        pid,
                        &identity["clock_identity"],
                        &state,
                        Some((epoch, closed)),
                    )
                    .unwrap();
                    assert!(count > 0);
                    state = next;
                    epochs.push(epoch);
                }
            }
            assert_eq!(epochs, [2, 4, 7, 11]);
            assert_eq!(
                snapshot(&copy, pid, &identity["clock_identity"], &state, None)
                    .unwrap()
                    .0,
                state
            );
            eprintln!(
                "archive frames {epochs:?} rows {} bytes {}",
                state.rows, state.bytes
            );
            files += 1;
        }
        assert_eq!(files, 3);
    }
}
