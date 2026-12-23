//! Opt-in FirstRead entry for an independently supervised disposable fixture.

use std::fs::{self, File, OpenOptions};
use std::io;
use std::os::unix::fs::{FileTypeExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use crate::imap_od7::{i5::local189::rv7_first_read, Od7Env};
use crate::od7_connect214::invalid;
use crate::od7_grid189;

fn absolute_existing(path: &Path) -> io::Result<PathBuf> {
    if !path.is_absolute() {
        return Err(invalid("V3 requires an absolute path"));
    }
    path.canonicalize()
}

fn parse_pids(value: &str) -> io::Result<[u32; 3]> {
    let pids: Vec<u32> = value
        .split(',')
        .map(str::parse)
        .collect::<Result<_, _>>()
        .map_err(|_| invalid("invalid V3 member PID"))?;
    let [first, second, third] = pids
        .try_into()
        .map_err(|_| invalid("V3 requires three member PIDs"))?;
    if first < 2 || second < 2 || third < 2 || first == second || first == third || second == third
    {
        return Err(invalid("V3 requires three distinct member PIDs above 1"));
    }
    Ok([first, second, third])
}

fn require_admission(root: &Path, admission: Option<&str>) -> io::Result<()> {
    if admission != Some("disposable-first-read") {
        return Err(invalid(
            "V3 measurement requires explicit disposable-first-read admission",
        ));
    }
    if !fs::symlink_metadata(root.join("private/v2.sock"))?
        .file_type()
        .is_socket()
    {
        return Err(invalid("V3 measurement requires the supervisor socket"));
    }
    if root.join("stop").try_exists()? {
        return Err(invalid("V3 measurement stopped before attachment"));
    }
    Ok(())
}

fn run_root() -> io::Result<PathBuf> {
    let requested_root = std::env::var_os("OD7_RV7_V3_ROOT")
        .ok_or_else(|| invalid("OD7_RV7_V3_ROOT is required"))?;
    absolute_existing(Path::new(&requested_root))
}

fn prepare(root: &Path) -> io::Result<()> {
    let binary = std::env::var_os("OD7_RV7_V3_MEMBER_BINARY")
        .unwrap_or_else(|| env!("CARGO_BIN_EXE_hydracache-server").into());
    let binary = absolute_existing(Path::new(&binary))?;
    if !binary.is_file() || !root.is_dir() {
        return Err(invalid(
            "V3 prepare requires a member binary and run directory",
        ));
    }
    let measurer = std::env::current_exe()?.canonicalize()?;
    od7_grid189::prepare_external(root, &binary, &measurer);
    Ok(())
}

async fn watch_stop(path: PathBuf, stop: Arc<AtomicBool>) -> io::Result<()> {
    loop {
        match fs::symlink_metadata(&path) {
            Ok(_) => {
                stop.store(true, Ordering::Release);
                return Ok(());
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => (),
            Err(error) => {
                stop.store(true, Ordering::Release);
                return Err(error);
            }
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

pub(super) async fn run() -> io::Result<()> {
    let mode = std::env::var("OD7_RV7_V3_MODE")
        .map_err(|_| invalid("OD7_RV7_V3_MODE must be prepare or measure"))?;
    let root = run_root()?;
    match mode.as_str() {
        "prepare" => prepare(&root),
        "measure" => {
            require_admission(&root, std::env::var("OD7_RV7_V3_ADMISSION").ok().as_deref())?;
            let pids = parse_pids(
                &std::env::var("OD7_RV7_V3_MEMBER_PIDS")
                    .map_err(|_| invalid("OD7_RV7_V3_MEMBER_PIDS is required"))?,
            )?;
            let digest = std::env::var("OD7_RV7_V3_REGISTRATION_SHA256")
                .map_err(|_| invalid("OD7_RV7_V3_REGISTRATION_SHA256 is required"))?;
            let timer_cpu = std::env::var("OD7_RV7_V3_TIMER_CPU")
                .ok()
                .and_then(|cpu| cpu.parse().ok())
                .ok_or_else(|| invalid("OD7_RV7_V3_TIMER_CPU is required"))?;
            let plan: serde_json::Value =
                serde_json::from_reader(File::open(root.join("private/member-plan.json"))?)?;
            let measurer = std::env::current_exe()?.canonicalize()?;
            if plan["schema_version"] != 1
                || plan["registration_sha256"] != digest
                || plan["run_id"] != plan["s2_id"]
                || plan["measurement_binary_sha256"]
                    != crate::hex_digest(&od7_grid189::hash_file(&measurer))
            {
                return Err(invalid(
                    "V3 measurer or registration differs from the prepared plan",
                ));
            }
            OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(root.join("private/measurement.claim"))?;
            let clients = od7_grid189::join_external(&root, pids, &digest).await?;
            let env = Od7Env {
                run_dir: root,
                emulated_rtt_us: Some(200),
                netem_hook: None,
                samples: 10_000,
                seed: 75007,
            };
            let stop = Arc::new(AtomicBool::new(false));
            let marker = env.run_dir.join("stop");
            let watcher = tokio::spawn(watch_stop(marker.clone(), stop.clone()));
            // The body closes admissions and drains; the watcher only publishes cancellation.
            let measured = rv7_first_read(&env, &clients, &stop, timer_cpu).await;
            watcher.abort();
            match watcher.await {
                Ok(result) => result?,
                Err(error) if error.is_cancelled() => (),
                Err(error) => return Err(io::Error::other(error)),
            }
            measured.map_err(io::Error::other)?;
            if stop.load(Ordering::Acquire) || marker.try_exists()? {
                return Err(invalid("V3 measure stopped by the supervisor"));
            }
            Ok(())
        }
        _ => Err(invalid("OD7_RV7_V3_MODE must be prepare or measure")),
    }
}

#[test]
#[ignore = "write a V3 member plan into an explicit fresh run directory without starting members"]
fn v3_prepare_real_member_plan() {
    prepare(&run_root().unwrap()).unwrap();
}

#[test]
fn v3_admission_requires_explicit_scope_and_private_socket() {
    let root = tempfile::tempdir().unwrap();
    fs::create_dir(root.path().join("private")).unwrap();
    let _wrong = std::os::unix::net::UnixListener::bind(root.path().join("v2.sock")).unwrap();
    let admission = Some("disposable-first-read");
    assert!(require_admission(root.path(), admission).is_err());
    let _owner =
        std::os::unix::net::UnixListener::bind(root.path().join("private/v2.sock")).unwrap();
    assert!(require_admission(root.path(), None).is_err());
    assert!(require_admission(root.path(), admission).is_ok());
    File::create(root.path().join("stop")).unwrap();
    assert!(require_admission(root.path(), admission).is_err());
}

#[test]
fn v3_member_pids_require_distinct_live_process_numbers() {
    for rejected in ["1,4,5", "0,4,5", "4,5,4", "4,5", "4,5,6,7", "4,5,-2"] {
        assert!(parse_pids(rejected).is_err(), "accepted {rejected}");
    }
    assert_eq!(parse_pids("42,40,41").unwrap(), [42, 40, 41]);
}

#[tokio::test]
async fn v3_file_stop_closes_admission() {
    let root = tempfile::tempdir().unwrap();
    let marker = root.path().join("stop");
    let stop = Arc::new(AtomicBool::new(false));
    let watcher = tokio::spawn(watch_stop(marker.clone(), stop.clone()));
    assert!(!stop.load(Ordering::Acquire));
    File::create(marker).unwrap();
    tokio::time::timeout(Duration::from_secs(1), watcher)
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    assert!(stop.load(Ordering::Acquire));
}
