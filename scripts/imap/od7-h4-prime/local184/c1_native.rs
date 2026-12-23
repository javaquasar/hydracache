//! Native receipts for diagnostics. SDK and server traces remain disabled on clean C1.
use serde::Serialize;
use serde_json::{json, Value};
use std::fs;
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Instant;

const RESERVE: u64 = 64 * 1024 * 1024;

#[derive(Clone, Debug, Serialize)]
pub(crate) struct Connection {
    pub slot: usize,
    pub endpoint_sha256: String,
    pub connection_generation: u64,
    pub protocol_generation: u32,
    pub cluster_sha256: String,
}

#[derive(Clone, Debug, Serialize)]
struct Call {
    id: usize,
    partition: usize,
    use_index: u64,
    slot: usize,
    started_ns: u64,
    value_sha256: Option<String>,
    bytes_equal: Option<bool>,
}

pub(crate) struct Observation {
    calls: [AtomicU64; 3],
    rows: Mutex<Vec<Call>>,
    connections: Vec<Connection>,
    value_digest: String,
    expected_value: String,
}

impl Observation {
    pub(crate) fn new(
        count: usize, connections: &[Connection], value: &[u8],
    ) -> Result<Arc<Self>, String> {
        if connections.len() != 3 || value.len() != 4096
            || connections.iter().enumerate().any(|(slot, c)| {
                c.slot != slot || c.connection_generation != 75001 + slot as u64
                    || c.protocol_generation != 6 || c.endpoint_sha256.len() != 64
                    || c.cluster_sha256.len() != 64
            })
            || (0..3).any(|a| (a + 1..3).any(|b| {
                connections[a].endpoint_sha256 == connections[b].endpoint_sha256
            }))
        {
            return Err("clean C1 observed connection roster or expected value".into());
        }
        let expected_value = value.iter().map(|b| format!("{b:02x}")).collect::<String>();
        Ok(Arc::new(Self {
            calls: std::array::from_fn(|_| AtomicU64::new(0)),
            rows: Mutex::new(Vec::with_capacity(count)),
            connections: connections.to_vec(),
            value_digest: crate::sha256_hex(value),
            expected_value,
        }))
    }

    pub(crate) fn counts(&self) -> [u64; 3] {
        std::array::from_fn(|i| self.calls[i].load(Ordering::Acquire))
    }

    pub(crate) fn before_call(
        &self, id: usize, partition: usize, use_index: u64, slot: usize, started_ns: u64,
    ) {
        self.calls[slot].fetch_add(1, Ordering::Release);
        let mut rows = self.rows.lock().unwrap();
        assert_eq!(id, rows.len(), "clean C1 admits one contiguous ID at a time");
        rows.push(Call { id, partition, use_index, slot, started_ns,
                         value_sha256: None, bytes_equal: None });
    }

    pub(crate) fn after_value(&self, id: usize, digest: &str, bytes_equal: bool) {
        let mut rows = self.rows.lock().unwrap();
        let row = &mut rows[id];
        assert!(row.value_sha256.is_none());
        row.value_sha256 = Some(digest.to_owned());
        row.bytes_equal = Some(bytes_equal);
    }

    pub(crate) fn export(
        &self, before: &Resources, after: &Resources, source: &'static str,
        planned: usize, accepted: usize, boundary_passed: bool, issue: Option<&str>,
    ) -> Value {
        let rows = self.rows.lock().unwrap();
        let counts = self.counts();
        let complete = boundary_passed && issue.is_none() && before.reserve() && after.reserve()
            && rows.len() == planned && rows.len() == accepted
            && rows.iter().all(|row| row.bytes_equal == Some(true)
                && row.value_sha256.as_deref() == Some(&self.value_digest));
        json!({
            "schema":2, "source":source, "planned":planned, "accepted":accepted,
            "complete":complete, "issue":issue, "sdk_trace":false, "server_trace":false,
            "connections":self.connections, "calls_before":[0,0,0], "calls_after":counts,
            "rows":*rows, "expected_value":{"hex":self.expected_value,"sha256":self.value_digest},
            "resources":{"before":before,"after":after,"sampled_peak":before.peaks(after)}
        })
    }
}

#[derive(Debug, Serialize)]
struct Volume {
    available_bytes: u64,
    total_bytes: u64,
    directory_allocated_bytes: u64,
    device: u64,
    inode: u64,
}

fn allocated(path: &Path) -> io::Result<u64> {
    let meta = fs::symlink_metadata(path)?;
    if meta.is_symlink() {
        return Err(io::Error::other("symlink in diagnostic resource root"));
    }
    let own = meta.blocks().checked_mul(512).ok_or_else(|| io::Error::other("blocks overflow"))?;
    if !meta.is_dir() {
        return Ok(own);
    }
    fs::read_dir(path)?.try_fold(own, |sum, child| {
        sum.checked_add(allocated(&child?.path())?).ok_or_else(|| io::Error::other("size overflow"))
    })
}

fn volume(path: &Path) -> Result<Volume, String> {
    (|| -> io::Result<Volume> {
        let meta = fs::symlink_metadata(path)?;
        if !meta.is_dir() {
            return Err(io::Error::other("diagnostic resource root must be a directory"));
        }
        Ok(Volume {
            available_bytes: fs2::available_space(path)?,
            total_bytes: fs2::total_space(path)?,
            directory_allocated_bytes: allocated(path)?,
            device: meta.dev(),
            inode: meta.ino(),
        })
    })().map_err(|error| error.to_string())
}

#[derive(Debug, Serialize)]
pub(crate) struct Resources {
    scratch: Result<Volume, String>,
    evidence: Result<Volume, String>,
}

impl Resources {
    pub(crate) fn read(scratch: &Path, evidence: &Path) -> Self {
        Self { scratch: volume(scratch), evidence: volume(evidence) }
    }

    pub(crate) fn reserve(&self) -> bool {
        [&self.scratch, &self.evidence].iter()
            .all(|v| v.as_ref().is_ok_and(|v| v.available_bytes >= RESERVE))
    }

    fn peaks(&self, after: &Self) -> Value {
        let peak = |a: &Result<Volume, String>, b: &Result<Volume, String>| {
            let (a, b) = a.as_ref().ok().zip(b.as_ref().ok())?;
            if (a.device, a.inode) != (b.device, b.inode) {
                return None;
            }
            Some(a.directory_allocated_bytes.max(b.directory_allocated_bytes))
        };
        json!({"scratch":peak(&self.scratch,&after.scratch),
               "evidence":peak(&self.evidence,&after.evidence),
               "method":"max_allocated_bytes_at_two_boundaries"})
    }

    pub(crate) fn follows(&self, before: &Self) -> bool {
        !self.peaks(before)["scratch"].is_null() && !self.peaks(before)["evidence"].is_null()
    }
}

pub(crate) fn first_id_stopped(path: &Path, flag: &AtomicBool) -> bool {
    let stopped = match fs::symlink_metadata(path) {
        Err(error) if error.kind() == io::ErrorKind::NotFound =>
            path.parent().and_then(|p| fs::symlink_metadata(p).ok()).is_none_or(|m| !m.is_dir()),
        _ => true,
    };
    if stopped {
        flag.store(true, Ordering::Release);
    }
    stopped || flag.load(Ordering::Acquire)
}

pub(crate) fn save_gate_refusal(
    output: &Path, block: usize, arm: char, plan_sha256: Option<&str>, warmup: Option<&Value>, error: &str,
) -> Result<(), String> {
    let path = output.join(format!("block-{block:03}.json"));
    let file = std::fs::OpenOptions::new().create_new(true).write(true).open(path)
        .map_err(|why| format!("C1 gate refusal before measurement: {error}; could not save: {why}"))?;
    serde_json::to_writer(&file, &json!({
        "schema_version":1,"index":block,"arm":arm,"generator":"c1","marked":false,
        "plan_sha256":plan_sha256,"warmup_count":warmup.and_then(|phase|phase["c1_primary"]["planned"].as_u64()),
        "warmup":warmup,"measurement":null,"passed":false,"issue":error,"stopped_before_measurement":true
    })).map_err(|why| why.to_string())?;
    file.sync_all().map_err(|why| why.to_string())?;
    Err(format!("C1 gate refusal before measurement: {error}"))
}

#[cfg(test)]
fn cost(samples: u32, mut operation: impl FnMut()) -> Value {
    // Loop and clock overhead apply equally to the reported baseline.
    let mut batch = Vec::new();
    for _ in 0..31 {
        let start = Instant::now();
        for _ in 0..samples {
            operation();
        }
        batch.push(start.elapsed().as_nanos() as u64);
    }
    json!({"iterations_per_batch":samples,"batch_ns":batch})
}

#[test]
#[ignore = "local offline C1 receipt export"]
fn native_receipts() {
    use std::hint::black_box;

    let output = std::path::PathBuf::from(std::env::var_os("OD7_C1_NATIVE_EXPORT_184").unwrap());
    assert!(output.is_absolute() && output.is_dir());
    let scratch = tempfile::tempdir().unwrap();
    let evidence = tempfile::tempdir().unwrap();
    let before = Resources::read(scratch.path(), evidence.path());
    assert!(before.reserve());
    let connections = (0..3).map(|slot| Connection {
        slot, endpoint_sha256: crate::sha256_hex(&[slot as u8]),
        connection_generation: 75001 + slot as u64, protocol_generation: 6,
        cluster_sha256: crate::sha256_hex(b"local_test_input"),
    }).collect::<Vec<_>>();
    let value = (0..4096).map(|i| (i % 251) as u8).collect::<Vec<_>>();
    let good = Observation::new(3, &connections, &value).unwrap();
    let digest = crate::sha256_hex(&value);
    let fail = Observation::new(3, &connections, &value).unwrap();
    for slot in [2,0,1] {
        let id = good.rows.lock().unwrap().len();
        good.before_call(id, 17+id, id as u64, slot, (1+id) as u64);
        good.after_value(id, &digest, true);
    }
    fail.before_call(0, 17, 0, 2, 1);
    fs::write(evidence.path().join("observed-buffer"), vec![7; 16384]).unwrap();
    let after = Resources::read(scratch.path(), evidence.path());
    assert!(after.reserve() && after.follows(&before));
    let good = good.export(&before,&after,"offline_fixture",3,3,true,None);
    let failed = fail.export(&before,&after,"offline_fixture",3,1,false,Some("sdk_error"));
    assert_eq!(good["complete"], true);
    assert_eq!(failed["complete"], false);
    assert_eq!(failed["calls_after"], json!([0,0,1]));
    let stop = scratch.path().join("STOP");
    let flag = AtomicBool::new(false);
    assert!(!first_id_stopped(&stop, &flag));
    let baseline = cost(1000, || { black_box(()); });
    let count_read = cost(1000, || { black_box(fail.counts()); });
    let count = 1000;
    let mut before_call_batches = Vec::new();
    for _ in 0..31 {
        let observe = Observation::new(count,&connections,&value).unwrap();
        let start = Instant::now();
        for id in 0..count {
            observe.before_call(id,id%271,(id/271) as u64,id%3,id as u64);
        }
        before_call_batches.push(start.elapsed().as_nanos() as u64);
        assert_eq!(observe.counts().iter().sum::<u64>(), count as u64);
    }
    let before_call = json!({"iterations_per_batch":count,"batch_ns":before_call_batches});
    let stop_check = cost(1000, || { assert!(!black_box(first_id_stopped(&stop, &flag))); });
    assert!(first_id_stopped(&scratch.path().join("missing/STOP"), &AtomicBool::new(false)));
    fs::write(&stop, b"local control").unwrap();
    assert!(first_id_stopped(&stop, &flag));
    assert!(flag.load(Ordering::Acquire));
    let warmup = Observation::new(271, &connections, &value).unwrap();
    for i in 0..271 {
        warmup.before_call(i,i,0,i%3,i as u64);
        warmup.after_value(i,&digest,true);
    }
    let warmup = json!({"c1_primary":warmup.export(&before,&after,"offline_fixture",271,271,true,None)});
    let refusal = save_gate_refusal(evidence.path(),0,'A',None,Some(&warmup),"test admission refusal");
    assert!(refusal.unwrap_err().contains("test admission refusal"));
    let refusal_path = evidence.path().join("block-000.json");
    let refusal_bytes = fs::read(&refusal_path).unwrap();
    let repeated = save_gate_refusal(evidence.path(),0,'A',None,None,"repeated attempt");
    assert!(repeated.unwrap_err().contains("could not save"));
    assert_eq!(fs::read(&refusal_path).unwrap(),refusal_bytes);
    let partial: Value = serde_json::from_slice(&refusal_bytes).unwrap();
    assert_eq!(partial["warmup"]["c1_primary"]["accepted"],271);
    assert!(partial["measurement"].is_null());
    let partial_file = std::fs::OpenOptions::new().create_new(true).write(true)
        .open(output.join("c1-partial-271.json")).unwrap();
    serde_json::to_writer(partial_file,&partial).unwrap();
    let record = json!({
        "schema":2,"scope":"local_native_no_issue","network_gets":0,
        "success":good,"failed_call":failed,
        "timing":{"baseline":baseline,"counter_read":count_read,"before_call":before_call,"first_id_stop_check":stop_check}
    });
    let file = std::fs::OpenOptions::new().create_new(true).write(true)
        .open(output.join("natively-local.json")).unwrap();
    serde_json::to_writer(file, &record).unwrap();
}

