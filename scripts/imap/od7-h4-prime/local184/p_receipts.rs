//! Primary storage observations for the native P diagnostic fixture.
use super::{monotonic_ns, write_json, Path, MIB};
use serde_json::{json, Value};
use std::io;
use std::os::unix::fs::MetadataExt;
use std::{fs, path::PathBuf};

pub(super) struct Capture<'a> {
    evidence: &'a Path,
    scratch: &'a Path,
    trace: &'a Path,
    diagnostic: &'a Path,
}

fn logical_bytes(root: &Path) -> io::Result<u64> {
    let mut total = 0u64;
    let mut pending = vec![root.to_path_buf()];
    while let Some(path) = pending.pop() {
        let metadata = fs::symlink_metadata(&path)?;
        if path == root && !metadata.is_dir() {
            return Err(io::Error::from(io::ErrorKind::InvalidData));
        }
        if metadata.is_dir() {
            for entry in fs::read_dir(path)? {
                pending.push(entry?.path());
            }
        } else if metadata.is_file() {
            total = total.checked_add(metadata.len())
                .ok_or_else(|| io::Error::from(io::ErrorKind::InvalidData))?;
        }
    }
    Ok(total)
}

fn mount(path: &Path) -> io::Result<Value> {
    let info = fs::symlink_metadata(path)?;
    if !info.is_dir() {
        return Err(io::Error::from(io::ErrorKind::InvalidData));
    }
    Ok(json!({"device":info.dev(),"available":fs2::available_space(path)?}))
}

pub(super) fn producer(evidence: &Path, server: Option<&Path>) -> Result<(), String> {
    let exe = std::env::current_exe().map_err(|error| error.to_string())?;
    let hash = |path: &Path| {
        fs::read(path).map(|bytes| crate::sha256_hex(&bytes))
            .map_err(|error| error.to_string())
    };
    write_json(&evidence.join("p-producer.json"),
        &json!({"fixture":hash(&exe)?,"server":server.map(hash).transpose()?,
                "sampled_mono_ns":monotonic_ns(),"debug_assertions":cfg!(debug_assertions)}))
}

pub(super) fn retain_refused_warmup(
    evidence: &Path, index: usize, warmup: &Option<Value>, reason: &str,
) -> Result<(), String> {
    write_json(&evidence.join(format!("p-refused-warmup-{index:03}.json")),
        &json!({"index":index,"reason":reason,"warmup":warmup,"measurement_released":0}))
}

#[cfg(test)]
#[tokio::test]
async fn local184_p_retained_warmup() {
    use super::{run_pair_phase,noop_operation,Clock,Mode,DispatchTrace,Completion,PairObservation};
    use std::{sync::atomic::AtomicBool,time::Duration};

    let temp = tempfile::tempdir().unwrap();
    let root = std::env::var_os("OD7_LOCAL184_TEST_OUTPUT").map(PathBuf::from)
        .unwrap_or_else(|| temp.path().to_path_buf()).join("refused-warmup-local");
    fs::create_dir(&root).unwrap();
    let stop_path = root.join("STOP");
    let stop = AtomicBool::new(false);
    let mut trace = DispatchTrace::default();
    let clock = Clock::capture(Duration::ZERO);
    let warmup = run_pair_phase(271,Mode::Closed,1,Completion::Noop,
        PairObservation {clock,timer:None,stop:&stop,first_release_stop:&stop_path,
                         at_window_end:&mut || {},stop_reason:&mut None},
        &mut trace, |row, start| async move { noop_operation(row, start) }).await;
    assert_eq!(trace.releases.len(),271);
    assert_eq!(warmup.attempts.len(),271);
    let reason = "local owner admission refused after warmup";
    let raw = Some(json!({"phase":warmup,"releases":trace.releases,"reaps":trace.reaps}));
    retain_refused_warmup(&root,0,&raw,reason).unwrap();
    let path = root.join("p-refused-warmup-000.json");
    let before = fs::read(&path).unwrap();
    assert!(retain_refused_warmup(&root,0,&None,"duplicate should fail").is_err());
    assert_eq!(fs::read(path).unwrap(),before);
    let record: Value = serde_json::from_slice(&before).unwrap();
    assert_eq!(record["warmup"]["phase"]["attempts"].as_array().unwrap().len(),271);
    assert_eq!(record["measurement_released"],0);
    println!("271 preserved warmup rows, zero measurement releases, duplicate refusal");
}

impl<'a> Capture<'a> {
    pub(super) fn new(
        evidence: &'a Path, scratch: &'a Path, trace: &'a Path, diagnostic: &'a Path,
    ) -> Self {
        Self { evidence, scratch, trace, diagnostic }
    }

    fn snapshot(&self) -> Result<Value, String> {
        (|| -> io::Result<Value> {
            let begin_ns = monotonic_ns();
            let local = mount(self.evidence)?;
            let scratch = mount(self.scratch)?;
            let trace = mount(self.trace)?;
            let diagnostic = mount(self.diagnostic)?;
            let evidence_bytes = logical_bytes(self.evidence)?;
            let scratch_bytes = logical_bytes(self.scratch)?;
            let diagnostic_bytes = logical_bytes(self.diagnostic)?;
            let mut raw = [None;3];
            for (slot, bytes) in raw.iter_mut().enumerate() {
                let path = self.trace.join(format!("member-{slot}/od7-read-trace.tsv"));
                *bytes = match fs::symlink_metadata(&path) {
                    Ok(info) if info.is_file() => Some(info.len()),
                    Ok(_) => return Err(io::Error::from(io::ErrorKind::InvalidData)),
                    Err(error) if error.kind() == io::ErrorKind::NotFound => None,
                    Err(error) => return Err(error),
                };
            }
            Ok(json!({"begin_ns":begin_ns,"end_ns":monotonic_ns(),
                "free":{"evidence":local,"scratch":scratch,"trace":trace,"diagnostic":diagnostic},
                "logical_bytes":{"raw_per_slot":raw,"diagnostic":diagnostic_bytes,
                    "evidence":evidence_bytes,"scratch":scratch_bytes}}))
        })().map_err(|error| error.to_string())
    }

    pub(super) fn before(&self, index: usize, root: u64, evidence: u64) -> Result<(), String> {
        let sample = self.snapshot()?;
        let path = self.evidence.join(format!("p-storage-{index:03}-before.json"));
        write_json(&path, &json!({"index":index,"boundary":"before_warmup",
            "native_available":{"root":root,"evidence":evidence},"sample":sample}))?;
        self.min_free(&sample)
    }

    pub(super) fn after(&self, index: usize) -> Result<(), String> {
        let sample = self.snapshot()?;
        write_json(&self.evidence.join(format!("p-storage-{index:03}-after.json")),
            &json!({"index":index,"boundary":"after_close","sample":sample}))?;
        self.min_free(&sample)
    }

    pub(super) fn final_observation(&self) -> Result<(), String> {
        let sample = self.snapshot()?;
        write_json(&self.evidence.join("p-storage-final.json"),
            &json!({"boundary":"after_native_export","sample":sample}))?;
        self.min_free(&sample)
    }

    fn min_free(&self, sample: &Value) -> Result<(), String> {
        for name in ["evidence", "scratch", "trace", "diagnostic"] {
            if sample["free"][name]["available"].as_u64().unwrap_or(0) < 64 * MIB {
                return Err(format!("P {name} has less than the protected 64 MiB free"));
            }
        }
        Ok(())
    }
}

#[cfg(test)]
fn retained(test: &str, fallback: &Path, late_failure: bool) {
    use super::{command, resources, Diagnostic, Process};
    let root = std::env::var_os("OD7_LOCAL184_TEST_OUTPUT").map(PathBuf::from)
        .unwrap_or_else(|| fallback.to_path_buf()).join(test);
    fs::create_dir(&root).unwrap();
    let evidence = root.join("evidence");
    let scratch = root.join("scratch");
    let trace = root.join("trace");
    let diagnostic = root.join("diag");
    for path in [&evidence, &scratch, &trace, &diagnostic] {
        fs::create_dir(path).unwrap();
    }
    let export = Diagnostic {
        root: diagnostic.clone(),
        clock_identity: json!({"clock":"CLOCK_MONOTONIC","test_source":"inert"}),
    };
    fs::write(scratch.join("scratch-used"), b"local P test").unwrap();
    let processes = [Process {pid:std::process::id(),role:"generator",slot:None}];
    let capture = Capture::new(&evidence,&scratch,&trace,&diagnostic);
    producer(&evidence,None).unwrap();
    // This is a local export test with fixed inputs and true process and filesystem readings.
    write_json(&evidence.join("run.json"), &json!({
        "schema_version":1,"kind":"native_export_selftest","issued_gets":0,
        "clk_tck":command("getconf",&["CLK_TCK"]).unwrap().trim().parse::<u64>().unwrap(),
        "processes":processes,"missing_members":3,
    })).unwrap();
    for slot in 0..3 {
        let dir = trace.join(format!("member-{slot}"));
        fs::create_dir(&dir).unwrap();
        fs::write(dir.join("od7-read-trace.tsv"), b"").unwrap();
    }
    let a = resources(&processes,false);
    capture.before(0,fs2::available_space(&scratch).unwrap(),
        fs2::available_space(&evidence).unwrap()).unwrap();
    let b = resources(&processes,false);
    for slot in 0..3 {
        let dir = trace.join(format!("member-{slot}"));
        // Include a background event outside the usual five-stage GET projection.
        let raw = format!("{}\tindex_done\t00000000000000000000000000000001\t{slot}\n",
                          monotonic_ns());
        let file = dir.join("od7-read-trace.tsv");
        fs::write(&file, &raw).unwrap();
        let delta = if slot == 2 && late_failure { 1 } else { 0 };
        fs::write(dir.join("ack"), format!("3\t0\t1\t0\t{}",raw.len()+delta)).unwrap();
    }
    let c = resources(&processes,false);
    let status = export.retain_native_markers(&trace,true);
    let e = resources(&processes,false);
    assert_eq!(status.is_err(),late_failure);
    write_json(&evidence.join("p-close-cpu-block-000.json"),
        &json!({"block":0,"label":"B","marked":true,"before":c,"after":e})).unwrap();
    write_json(&evidence.join("block-000.json"),
        &json!({"index":0,"arm":"B","passed":status.is_ok(),
            "issue":status.err(),"cpu":{"before":a,"window_end":b,"after":c}})).unwrap();
    capture.after(0).unwrap();
    capture.final_observation().unwrap();
    super::seal(&evidence).unwrap();
    println!("native P TSV and filesystem export, late_failure={late_failure}");
}

#[test]
fn local184_p_native_capture() {
    retained("native-local-ok",tempfile::tempdir().unwrap().path(),false);
}

#[test]
fn local184_p_native_incomplete() {
    retained("native-local-late",tempfile::tempdir().unwrap().path(),true);
}
