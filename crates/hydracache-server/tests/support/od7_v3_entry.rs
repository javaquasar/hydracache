//! Opt-in FirstRead entry for an independently supervised disposable fixture.

use std::ffi::OsStr;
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

#[cfg(feature = "od7-p3")]
#[path = "od7_v3_connect_only.rs"]
mod connect_only;
#[cfg(feature = "od7-p3")]
pub(super) use connect_only::run as run_connect_only;

const COMPARISON_ENV: &str = "OD7_RV7_V3_COMPARISON";

pub(super) enum Workload {
    V3,
    #[cfg(feature = "od7-p3")]
    Fixed {
        run_id: String,
        member_binary_sha256: String,
        paced_samples: usize,
    },
}

#[cfg(feature = "od7-p3")]
#[derive(serde::Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct ComparisonRates {
    util_50: [u64; 2],
    util_80: [u64; 2],
}

#[cfg(feature = "od7-p3")]
#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct ComparisonProfile {
    schema_version: u32,
    mode: String,
    position: u8,
    run_id: String,
    registration_sha256: String,
    member_binary_sha256: String,
    measurement_binary_sha256: String,
    source_manifest_sha256: String,
    rates: ComparisonRates,
    seed: u64,
    payload_bytes: usize,
    samples: usize,
    release_eligible: bool,
}

#[cfg(feature = "od7-p3")]
fn lower_hex(value: &str, len: usize) -> bool {
    value.len() == len
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

#[cfg(feature = "od7-p3")]
fn require_fixed_profile(
    path: &Path,
    mode: &str,
    plan: &serde_json::Value,
) -> io::Result<Workload> {
    if !fs::symlink_metadata(path)?.is_file() {
        return Err(invalid("V3 comparison requires a regular comparison.json"));
    }
    let profile: ComparisonProfile = serde_json::from_reader(File::open(path)?)?;
    let expected_rates = ComparisonRates {
        util_50: [5_000_000_000_000, 2_515_849_547],
        util_80: [8_000_000_000_000, 2_515_849_547],
    };
    // Schema 2 is the stand-alone scout. It cannot consume a series ordinal.
    let expected_mode = match (profile.schema_version, profile.samples, profile.position) {
        (2, 50_000, 1) => "sequential",
        (2, 50_000, 2) => "p3",
        (1, 10_000, _) => match profile.position {
            1 | 2 | 5 | 6 | 9 | 10 | 13 | 14 | 17 | 20 => "sequential",
            3 | 4 | 7 | 8 | 11 | 12 | 15 | 16 | 18 | 19 => "p3",
            _ => return Err(invalid("unexpected comparison position")),
        },
        _ => return Err(invalid("unexpected scout or series profile")),
    };
    if profile.mode != mode
        || mode != expected_mode
        || !lower_hex(&profile.run_id, 32)
        || !lower_hex(&profile.registration_sha256, 64)
        || !lower_hex(&profile.member_binary_sha256, 64)
        || !lower_hex(&profile.measurement_binary_sha256, 64)
        || plan["run_id"] != profile.run_id
        || plan["registration_sha256"] != profile.registration_sha256
        || plan["member_binary_sha256"] != profile.member_binary_sha256
        || plan["measurement_binary_sha256"] != profile.measurement_binary_sha256
        || profile.source_manifest_sha256
            != "df5876c1ebad6855ed94b06999fbe99c117f750c92928daa1db0bf7e89319ff8"
        || profile.rates != expected_rates
        || profile.seed != 75_007
        || profile.payload_bytes != 128
        || profile.release_eligible
    {
        return Err(invalid("V3 comparison profile differs from registration"));
    }
    Ok(Workload::Fixed {
        run_id: profile.run_id,
        member_binary_sha256: profile.member_binary_sha256,
        paced_samples: profile.samples,
    })
}

fn require_comparison_absent(path: &Path) -> io::Result<()> {
    match fs::symlink_metadata(path) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(error),
        Ok(_) => Err(invalid(
            "V3 comparison profile requires an explicit comparison mode",
        )),
    }
}

fn measurement_workload(
    root: &Path,
    requested: Option<&OsStr>,
    plan: &serde_json::Value,
) -> io::Result<Workload> {
    let path = root.join("comparison.json");
    let Some(requested) = requested else {
        require_comparison_absent(&path)?;
        return Ok(Workload::V3);
    };
    let mode = match requested.to_str() {
        Some(mode @ ("sequential" | "p3")) => mode,
        _ => return Err(invalid("OD7_RV7_V3_COMPARISON must be sequential or p3")),
    };
    #[cfg(feature = "od7-p3")]
    return require_fixed_profile(&path, mode, plan);
    #[cfg(not(feature = "od7-p3"))]
    {
        let _ = (mode, plan);
        Err(invalid("V3 comparison requires the od7-p3 feature"))
    }
}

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
    require_supervisor(root)
}

fn require_supervisor(root: &Path) -> io::Result<()> {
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
    if std::env::var_os(COMPARISON_ENV).is_some() {
        return Err(invalid(
            "OD7_RV7_V3_COMPARISON is only valid in measure mode",
        ));
    }
    require_comparison_absent(&root.join("comparison.json"))?;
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

fn measurement_plan(root: &Path, digest: &str) -> io::Result<serde_json::Value> {
    let plan = serde_json::from_reader::<_, serde_json::Value>(File::open(
        root.join("private/member-plan.json"),
    )?)?;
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
    Ok(plan)
}

fn claim_measurement(root: &Path) -> io::Result<()> {
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(root.join("private/measurement.claim"))?;
    Ok(())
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
            let plan = measurement_plan(&root, &digest)?;
            let workload =
                measurement_workload(&root, std::env::var_os(COMPARISON_ENV).as_deref(), &plan)?;
            claim_measurement(&root)?;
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
            let measured = rv7_first_read(&env, &clients, &stop, timer_cpu, workload).await;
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

#[test]
fn v3_comparison_requires_explicit_mode() {
    let root = tempfile::tempdir().unwrap();
    let plan = serde_json::Value::Null;
    assert!(matches!(
        measurement_workload(root.path(), None, &plan).unwrap(),
        Workload::V3
    ));
    for mode in ["", "P3", "p3 ", "prepare"] {
        assert!(measurement_workload(root.path(), Some(OsStr::new(mode)), &plan).is_err());
    }
    let comparison = root.path().join("comparison.json");
    File::create(&comparison).unwrap();
    assert!(measurement_workload(root.path(), None, &plan).is_err());
    assert!(measurement_workload(root.path(), Some(OsStr::new("p3")), &plan).is_err());
    fs::remove_file(comparison).unwrap();
    let result = measurement_workload(root.path(), Some(OsStr::new("sequential")), &plan);
    #[cfg(feature = "od7-p3")]
    assert!(matches!(result, Err(error) if error.kind() == io::ErrorKind::NotFound));
    #[cfg(not(feature = "od7-p3"))]
    assert!(
        matches!(result, Err(error) if error.to_string().contains("requires the od7-p3 feature"))
    );
}

#[cfg(feature = "od7-p3")]
#[test]
fn v3_comparison_validates_profile_before_attachment() {
    use serde_json::{json, Value};

    let root = tempfile::tempdir().unwrap();
    let path = root.path().join("comparison.json");
    let plan = json!({
        "run_id": "1".repeat(32),
        "registration_sha256": "2".repeat(64),
        "member_binary_sha256": "3".repeat(64),
        "measurement_binary_sha256": "4".repeat(64),
    });
    let mut profile = json!({
        "schema_version": 1,
        "mode": "p3",
        "position": 19,
        "run_id": plan["run_id"],
        "registration_sha256": plan["registration_sha256"],
        "member_binary_sha256": plan["member_binary_sha256"],
        "measurement_binary_sha256": plan["measurement_binary_sha256"],
        "source_manifest_sha256": "df5876c1ebad6855ed94b06999fbe99c117f750c92928daa1db0bf7e89319ff8",
        "rates": {
            "util_50": [5_000_000_000_000u64, 2_515_849_547u64],
            "util_80": [8_000_000_000_000u64, 2_515_849_547u64],
        },
        "seed": 75007,
        "payload_bytes": 128,
        "samples": 10000,
        "release_eligible": false,
    });
    let validate = |value: &Value, mode: &str| {
        fs::write(&path, serde_json::to_vec(value).unwrap()).unwrap();
        measurement_workload(root.path(), Some(OsStr::new(mode)), &plan)
    };
    assert!(matches!(
        validate(&profile, "p3").unwrap(),
        Workload::Fixed { run_id, member_binary_sha256, paced_samples: 10_000 }
            if plan["run_id"] == run_id && plan["member_binary_sha256"] == member_binary_sha256
    ));
    assert!(validate(&profile, "sequential").is_err());
    profile["mode"] = json!("sequential");
    profile["position"] = json!(1);
    assert!(matches!(
        validate(&profile, "sequential").unwrap(),
        Workload::Fixed { .. }
    ));
    let mut scout = profile.clone();
    scout["schema_version"] = json!(2);
    scout["samples"] = json!(50_000);
    assert!(matches!(
        validate(&scout, "sequential").unwrap(),
        Workload::Fixed {
            paced_samples: 50_000,
            ..
        }
    ));
    scout["position"] = json!(2);
    assert!(validate(&scout, "sequential").is_err());
    scout["mode"] = json!("p3");
    assert!(validate(&scout, "p3").is_ok());
    scout["position"] = json!(3);
    assert!(validate(&scout, "p3").is_err());
    for (field, value) in [
        ("schema_version", json!(2)),
        ("position", json!(0)),
        ("position", json!(19)),
        ("position", json!(21)),
        ("run_id", json!("5".repeat(32))),
        ("registration_sha256", json!("6".repeat(64))),
        ("member_binary_sha256", json!("7".repeat(64))),
        ("measurement_binary_sha256", json!("8".repeat(64))),
        ("source_manifest_sha256", json!("9".repeat(64))),
        ("seed", json!(75008)),
        ("payload_bytes", json!(4096)),
        ("samples", json!(9999)),
        ("release_eligible", json!(true)),
        ("extra", Value::Null),
    ] {
        let mut bad = profile.clone();
        bad[field] = value;
        assert!(validate(&bad, "sequential").is_err(), "accepted {field}");
    }
    for load in ["util_50", "util_80"] {
        let mut bad = profile.clone();
        bad["rates"][load][1] = json!(2_515_849_548u64);
        assert!(validate(&bad, "sequential").is_err(), "accepted {load}");
    }
    profile.as_object_mut().unwrap().remove("rates").unwrap();
    assert!(validate(&profile, "sequential").is_err());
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
