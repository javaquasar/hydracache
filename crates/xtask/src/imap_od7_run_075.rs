//! `cargo xtask imap-od7-run`: produce and evaluate an OD-7 single-host report.
//!
//! For each emulated RTT the command starts the `od7_member_latency_run`
//! scenario of `hc2_daemon_process` against three real member daemons, runs
//! the fsync probe in the same run directory, and assembles one report. It
//! then evaluates the report against the accepted budget. The source must be a
//! clean commit, and the output directory must not be on tmpfs.

use std::error::Error;
use std::fs::{self, File};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use serde_json::{json, Value};
use sha2::{Digest, Sha256};

const RELEASE: &str = "0.75";
const SCENARIO: &str = "od7_member_latency_run";

type RunResult<T> = Result<T, Box<dyn Error>>;

#[derive(Debug, PartialEq)]
pub struct Options {
    pub output: PathBuf,
    pub local_p99_us: f64,
    pub local_baseline: String,
    pub emulated_rtt_us: Vec<u64>,
    pub netem_hook: Option<PathBuf>,
    pub samples: u64,
    pub seed: u64,
}

pub fn parse(args: Vec<String>) -> RunResult<Options> {
    let mut release = None;
    let mut output = None;
    let mut local_p99_us = None;
    let mut local_baseline = None;
    let mut emulated = None;
    let mut netem_hook = None;
    let mut samples = None;
    let mut seed = None;
    let mut iter = args.into_iter();
    while let Some(option) = iter.next() {
        let slot = match option.as_str() {
            "--release" => &mut release,
            "--output" => &mut output,
            "--local-p99-us" => &mut local_p99_us,
            "--local-baseline" => &mut local_baseline,
            "--emulated-rtt-us" => &mut emulated,
            "--netem-hook" => &mut netem_hook,
            "--samples" => &mut samples,
            "--seed" => &mut seed,
            other => return Err(format!("unknown imap-od7-run option {other}").into()),
        };
        if slot.is_some() {
            return Err(format!("duplicate imap-od7-run option {option}").into());
        }
        *slot = Some(iter.next().ok_or(format!("{option} needs a value"))?);
    }
    if release.as_deref() != Some(RELEASE) {
        return Err(format!("imap-od7-run requires --release {RELEASE}").into());
    }
    let local_p99_us: f64 = local_p99_us
        .ok_or("imap-od7-run requires --local-p99-us from the same-host D1 baseline")?
        .parse()?;
    if !local_p99_us.is_finite() || local_p99_us <= 0.0 {
        return Err("--local-p99-us must be positive".into());
    }
    let local_baseline = local_baseline
        .filter(|value| !value.trim().is_empty())
        .ok_or("imap-od7-run requires --local-baseline naming the D1 receipt")?;
    let emulated_rtt_us = match emulated {
        Some(list) => list
            .split(',')
            .map(|value| value.trim().parse::<u64>())
            .collect::<Result<Vec<_>, _>>()?,
        None => Vec::new(),
    };
    if emulated_rtt_us.contains(&0) {
        return Err("--emulated-rtt-us values must be positive".into());
    }
    let netem_hook = netem_hook.map(PathBuf::from);
    if !emulated_rtt_us.is_empty() && netem_hook.is_none() {
        return Err("--emulated-rtt-us needs --netem-hook".into());
    }
    let samples = samples
        .map(|value| value.parse())
        .transpose()?
        .unwrap_or(10_000);
    if samples == 0 {
        return Err("--samples must be positive".into());
    }
    if samples > 100_000 {
        return Err("--samples exceeds the bounded OD-7 fixture plan".into());
    }
    Ok(Options {
        output: PathBuf::from(output.ok_or("imap-od7-run requires --output <new directory>")?),
        local_p99_us,
        local_baseline,
        emulated_rtt_us,
        netem_hook,
        samples,
        seed: seed
            .map(|value| value.parse())
            .transpose()?
            .unwrap_or(75_007),
    })
}

pub fn run(args: Vec<String>) -> RunResult<()> {
    let opts = parse(args)?;
    let root = crate::doc_check::find_repo_root()?;
    let source = crate::imap_ci_075::source_state(&root)?;
    fs::create_dir(&opts.output)
        .map_err(|error| format!("cannot create new {}: {error}", opts.output.display()))?;
    let output = opts.output.canonicalize()?;
    let storage = storage_of(&output)?;
    if storage.tmpfs {
        return Err(format!(
            "{} is on {}; OD-7 needs a persistent journal",
            output.display(),
            storage.fs_type
        )
        .into());
    }
    let checker = root.join("scripts/imap/od7_verify_fixture.py");
    check_replayer(&checker)?;
    let hook = opts
        .netem_hook
        .as_ref()
        .map(|hook| hook.canonicalize())
        .transpose()?;
    let rtts: Vec<Option<u64>> = if opts.emulated_rtt_us.is_empty() {
        vec![None]
    } else {
        opts.emulated_rtt_us.iter().copied().map(Some).collect()
    };
    let mut runs = Vec::new();
    for rtt in rtts {
        let label = rtt.map_or("unemulated".to_owned(), |rtt| format!("rtt-{rtt}us"));
        let directory = output.join(&label);
        fs::create_dir(&directory)?;
        let run_id = evidence_run_id(&source, &directory, &label)?;
        let registration = json!({
            "schema_version": 1,
            "run_id": run_id,
            "source_commit": source,
            "evidence_class": "diagnostic",
            "seed": opts.seed,
            "samples": opts.samples,
            "emulated_rtt_us": rtt,
        });
        fs::write(
            directory.join("h34-registration.json"),
            serde_json::to_vec(&registration)?,
        )?;
        let mut cargo = Command::new(std::env::var_os("CARGO").unwrap_or_else(|| "cargo".into()));
        cargo
            .current_dir(&root)
            .args([
                "test",
                "--locked",
                "--offline",
                "--release",
                "-p",
                "hydracache-server",
                "--test",
                "hc2_daemon_process",
                "--",
                "--exact",
                SCENARIO,
                "--nocapture",
            ])
            .env("HYDRACACHE_RUN_DAEMON_PROCESS_E2E", "1")
            .env("HYDRACACHE_OD7_RUN_DIR", &directory)
            .env("HYDRACACHE_OD7_SAMPLES", opts.samples.to_string())
            .env("HYDRACACHE_OD7_SEED", opts.seed.to_string())
            .env("HYDRACACHE_OD7_EVIDENCE_RUN_ID", &run_id)
            .env_remove("HYDRACACHE_OD7_EMULATED_RTT_US")
            .env_remove("HYDRACACHE_OD7_NETEM_HOOK");
        if let (Some(rtt), Some(hook)) = (rtt, &hook) {
            cargo
                .env("HYDRACACHE_OD7_EMULATED_RTT_US", rtt.to_string())
                .env("HYDRACACHE_OD7_NETEM_HOOK", hook);
        }
        let log = File::create(directory.join("cargo.log"))?;
        let status = cargo
            .stdout(Stdio::from(log.try_clone()?))
            .stderr(Stdio::from(log))
            .status()?;
        if !status.success() {
            // A failed load point leaves the measured cells and the failure in run.json.
            let failed = fs::read(directory.join("run.json"))
                .ok()
                .and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok())
                .filter(|record| !record["failure"].is_null());
            if let Some(record) = failed {
                let failure = json!({
                    "run": label,
                    "source_commit": source,
                    "failure": record["failure"],
                    "idle_rtt_us": record["idle_rtt_us"],
                    "measured_cells": record["cells"],
                });
                fs::write(
                    output.join("failure.json"),
                    serde_json::to_vec_pretty(&failure)?,
                )?;
                return Err(format!(
                    "OD-7 {label} stopped: {}; see {}",
                    record["failure"],
                    output.join("failure.json").display()
                )
                .into());
            }
            return Err(format!(
                "OD-7 {label} run failed; see {}",
                directory.join("cargo.log").display()
            )
            .into());
        }
        let record = match admit_run(
            &checker,
            &directory,
            &output.join(format!("{label}-evidence.json")),
            &registration,
        ) {
            Ok(record) => record,
            Err(error) => {
                fs::write(output.join("evidence-error.txt"), error.to_string())?;
                return Err(error);
            }
        };
        require_reportable_fixture(&record)?;
        let fsync = crate::imap_fsync_probe_075::probe(&directory, opts.samples, 4096)?;
        fs::write(
            directory.join("fsync.json"),
            serde_json::to_vec_pretty(&fsync)?,
        )?;
        runs.push(report_run(&record, &fsync, opts.local_p99_us)?);
        println!("OD-7 {label} measured into {}", directory.display());
    }
    let report = json!({
        "release": RELEASE,
        "report_version": 1,
        "host_layout": "single_host",
        "source_commit": source,
        "local_baseline_source": opts.local_baseline,
        "storage": {
            "journal": if storage.verified { "persistent" } else { "unverified" },
            "tmpfs": storage.tmpfs,
            "fs_type": storage.fs_type,
        },
        "runs": runs,
    });
    let report_path = output.join("report.json");
    fs::write(&report_path, serde_json::to_vec_pretty(&report)?)?;
    let parsed: crate::imap_latency_budget_075::Report = serde_json::from_value(report)?;
    let verdict = crate::imap_latency_budget_075::evaluate(
        &crate::imap_contract::contract_dir(&root),
        &parsed,
    );
    match verdict {
        Ok(verdict) => {
            fs::write(
                output.join("verdict.json"),
                serde_json::to_vec_pretty(&verdict)?,
            )?;
            println!(
                "OD-7 verdict {}: {}",
                verdict.outcome,
                output.join("verdict.json").display()
            );
            if verdict.outcome != "passed" {
                return Err("OD-7 latency budget missed".into());
            }
            Ok(())
        }
        Err(error) => {
            fs::write(output.join("evaluation-error.txt"), error.to_string())?;
            Err(format!("OD-7 report was not admitted for evaluation: {error}").into())
        }
    }
}

fn sha256(bytes: &[u8]) -> String {
    Sha256::digest(bytes)
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

fn evidence_run_id(source: &str, directory: &Path, label: &str) -> RunResult<String> {
    let time = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?;
    Ok(sha256(
        format!(
            "{source}/{}/{label}/{}/{time:?}",
            directory.display(),
            std::process::id()
        )
        .as_bytes(),
    ))
}

fn python(checker: &Path) -> Command {
    let mut command = Command::new("python3");
    command.args(["-I", "-B"]).arg(checker);
    command
}

fn check_replayer(checker: &Path) -> RunResult<()> {
    let output = python(checker)
        .arg("--help")
        .output()
        .map_err(|error| format!("start OD-7 evidence verifier with python3: {error}"))?;
    if !output.status.success() {
        return Err(format!(
            "OD-7 evidence verifier unavailable: {}",
            String::from_utf8_lossy(&output.stderr).trim()
        )
        .into());
    }
    Ok(())
}

fn replay_run(
    checker: &Path,
    directory: &Path,
    replay_output: &Path,
    registration: &Value,
) -> RunResult<Value> {
    let seal = python(checker).arg(directory).arg("--seal").output()?;
    if !seal.status.success() {
        return Err(format!(
            "OD-7 evidence sealing failed: {}",
            String::from_utf8_lossy(&seal.stderr).trim()
        )
        .into());
    }
    let digest = sha256(&fs::read(directory.join("manifest.json"))?);
    let replay = python(checker)
        .arg(directory)
        .args(["--manifest-sha256", &digest])
        .arg("--output")
        .arg(replay_output)
        .output()?;
    if !replay.status.success() {
        return Err(format!(
            "OD-7 evidence replay failed: {}",
            String::from_utf8_lossy(&replay.stderr).trim()
        )
        .into());
    }
    let result: Value = serde_json::from_slice(&fs::read(replay_output)?)?;
    verify_replay_binding(&result, registration, &digest)?;
    Ok(result)
}

fn admit_run(
    checker: &Path,
    directory: &Path,
    replay_output: &Path,
    registration: &Value,
) -> RunResult<Value> {
    let replay = replay_run(checker, directory, replay_output, registration)?;
    let record = verified_phase_record(directory, registration, &replay)?;
    require_publishable_replay(&replay)?;
    Ok(record)
}

fn verify_replay_binding(replay: &Value, registration: &Value, digest: &str) -> RunResult<()> {
    if replay["schema_version"] != 1
        || replay["manifest_sha256"].as_str() != Some(digest)
        || !["run_id", "source_commit", "evidence_class"]
            .into_iter()
            .all(|key| registration[key].is_string() && registration[key] == replay[key])
    {
        return Err("OD-7 replay belongs to a different run, source or manifest".into());
    }
    Ok(())
}

fn verified_phase_record(
    directory: &Path,
    registration: &Value,
    replay: &Value,
) -> RunResult<Value> {
    let manifest = fs::read(directory.join("manifest.json"))?;
    verify_replay_binding(replay, registration, &sha256(&manifest))?;
    let registered = fs::read(directory.join("h34-registration.json"))?;
    if serde_json::from_slice::<Value>(&registered)? != *registration
        || replay["registration_sha256"].as_str() != Some(sha256(&registered).as_str())
    {
        return Err("OD-7 run registration differs from the verified settings".into());
    }
    let raw = fs::read(directory.join("run.json"))?;
    if replay["run_sha256"].as_str() != Some(sha256(&raw).as_str()) {
        return Err("OD-7 run.json SHA-256 differs from verified replay".into());
    }
    Ok(serde_json::from_slice(&raw)?)
}

fn require_publishable_replay(replay: &Value) -> RunResult<()> {
    if replay["publishable"] != true {
        return Err(format!(
            "OD-7 report publication blocked: {}",
            replay["publication_blocker"]
                .as_str()
                .unwrap_or("missing publication evidence")
        )
        .into());
    }
    Ok(())
}

fn require_reportable_fixture(record: &Value) -> RunResult<()> {
    if record.get("fixture_profile").is_some() {
        return Err("diagnostic OD-7 fixture evidence cannot enter a release report".into());
    }
    Ok(())
}

/// Convert one scenario `run.json` and its fsync probe into a report run.
fn report_run(
    record: &Value,
    fsync: &crate::imap_fsync_probe_075::FsyncProbeReport,
    local_p99_us: f64,
) -> RunResult<Value> {
    require_reportable_fixture(record)?;
    if record["run_version"] != 1 {
        return Err("unsupported OD-7 run.json version".into());
    }
    if !record["failure"].is_null() {
        return Err("an OD-7 run with a failed load point cannot enter a report".into());
    }
    Ok(json!({
        "emulated_rtt_us": record["emulated_rtt_us"],
        "rtt": record["rtt"],
        "fsync": {
            "p99_us": fsync.p99_us,
            "samples": fsync.samples,
            "payload_bytes": fsync.payload_bytes,
        },
        "local_p99_us": local_p99_us,
        "cells": record["cells"],
    }))
}

#[derive(Debug, PartialEq)]
pub struct Storage {
    pub fs_type: String,
    pub tmpfs: bool,
    pub verified: bool,
}

/// File system that holds `path`. Only Linux can verify it, from mountinfo.
pub fn storage_of(path: &Path) -> RunResult<Storage> {
    if cfg!(target_os = "linux") {
        let mountinfo = fs::read_to_string("/proc/self/mountinfo")?;
        let fs_type = mount_fs_type(&mountinfo, path)
            .ok_or_else(|| format!("no mount found for {}", path.display()))?;
        Ok(Storage {
            tmpfs: matches!(fs_type.as_str(), "tmpfs" | "ramfs"),
            fs_type,
            verified: true,
        })
    } else {
        Ok(Storage {
            fs_type: "unverified".into(),
            tmpfs: false,
            verified: false,
        })
    }
}

/// File system type of the longest mount point that contains `path`.
pub fn mount_fs_type(mountinfo: &str, path: &Path) -> Option<String> {
    let path = path.to_str()?;
    mountinfo
        .lines()
        .filter_map(|line| {
            let fields = line.split(' ').collect::<Vec<_>>();
            let mount_point = unescape_mount(fields.get(4)?);
            let separator = fields.iter().position(|field| *field == "-")?;
            let fs_type = fields.get(separator + 1)?.to_string();
            let contains = path == mount_point
                || mount_point == "/"
                || path.starts_with(&format!("{mount_point}/"));
            contains.then_some((mount_point.len(), fs_type))
        })
        .max_by_key(|(length, _)| *length)
        .map(|(_, fs_type)| fs_type)
}

fn unescape_mount(value: &str) -> String {
    value
        .replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn args(values: &[&str]) -> Vec<String> {
        values.iter().map(|value| value.to_string()).collect()
    }

    #[test]
    fn parse_requires_baseline_and_hook_for_emulation() {
        let base = [
            "--release",
            "0.75",
            "--output",
            "out",
            "--local-p99-us",
            "2.5",
            "--local-baseline",
            "d1/receipt.json",
        ];
        let opts = parse(args(&base)).unwrap();
        assert_eq!(opts.emulated_rtt_us, Vec::<u64>::new());
        assert_eq!(opts.samples, 10_000);

        let mut emulated = base.to_vec();
        emulated.extend(["--emulated-rtt-us", "200,500,1000"]);
        assert!(parse(args(&emulated))
            .unwrap_err()
            .to_string()
            .contains("--netem-hook"));
        emulated.extend(["--netem-hook", "hook.sh"]);
        assert_eq!(
            parse(args(&emulated)).unwrap().emulated_rtt_us,
            vec![200, 500, 1000]
        );

        assert!(parse(args(&base[..6]))
            .unwrap_err()
            .to_string()
            .contains("--local-baseline"));
        let mut duplicate = base.to_vec();
        duplicate.extend(["--output", "again"]);
        assert!(parse(args(&duplicate))
            .unwrap_err()
            .to_string()
            .contains("duplicate"));
        let mut zero = base.to_vec();
        zero.extend(["--emulated-rtt-us", "0", "--netem-hook", "h"]);
        assert!(parse(args(&zero)).is_err());
    }

    #[test]
    fn mountinfo_picks_the_longest_containing_mount() {
        let mountinfo = "\
22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw
30 22 0:26 / /tmp rw,nosuid shared:5 - tmpfs tmpfs rw
31 22 8:2 / /data rw,relatime shared:6 - xfs /dev/sdb1 rw
32 31 0:27 / /data/ram\\040disk rw shared:7 - tmpfs tmpfs rw";
        let kind = |path: &str| mount_fs_type(mountinfo, Path::new(path));
        assert_eq!(kind("/home/runner/od7").as_deref(), Some("ext4"));
        assert_eq!(kind("/tmp/od7").as_deref(), Some("tmpfs"));
        assert_eq!(kind("/tmpfoo/od7").as_deref(), Some("ext4"));
        assert_eq!(kind("/data/od7").as_deref(), Some("xfs"));
        assert_eq!(kind("/data/ram disk/od7").as_deref(), Some("tmpfs"));
    }

    #[test]
    fn report_run_combines_scenario_fsync_and_local_inputs() {
        let record = json!({
            "run_version": 1,
            "emulated_rtt_us": 500,
            "rtt": {"p99_us": 510.0},
            "cells": [{"family": "read"}],
        });
        let fsync = crate::imap_fsync_probe_075::FsyncProbeReport {
            probe_version: 1,
            dir: "d".into(),
            payload_bytes: 4096,
            samples: 10_000,
            p50_us: 300.0,
            p99_us: 900.0,
            max_us: 2000.0,
        };
        let run = report_run(&record, &fsync, 2.5).unwrap();
        assert_eq!(run["emulated_rtt_us"], 500);
        assert_eq!(run["fsync"]["p99_us"], 900.0);
        assert_eq!(run["local_p99_us"], 2.5);
        assert_eq!(run["cells"][0]["family"], "read");
        assert!(report_run(&json!({"run_version": 2}), &fsync, 2.5).is_err());
        let refused = json!({"run_version": 1, "failure": {"phase": "util_50"}});
        assert!(report_run(&refused, &fsync, 2.5).is_err());
        let mut diagnostic = record;
        diagnostic["fixture_profile"] = json!("fixture_v2");
        assert!(report_run(&diagnostic, &fsync, 2.5)
            .unwrap_err()
            .to_string()
            .contains("diagnostic"));
    }

    #[test]
    fn h34_requires_replay_and_rechecks_source_manifest_and_raw_record() {
        let directory = tempfile::tempdir().unwrap();
        let root = directory.path();
        let registration =
            json!({"source_commit":"source","run_id":"run","evidence_class":"diagnostic"});
        let manifest = b"manifest";
        fs::write(root.join("manifest.json"), manifest).unwrap();
        let run = b"{\"run_version\":1}";
        fs::write(root.join("run.json"), run).unwrap();
        let registered = serde_json::to_vec(&registration).unwrap();
        fs::write(root.join("h34-registration.json"), &registered).unwrap();
        let replay = json!({"schema_version":1,"manifest_sha256":sha256(manifest),"run_sha256":sha256(run),
            "registration_sha256":sha256(&registered),
            "run_id":"run","source_commit":"source","evidence_class":"diagnostic","publishable":false,
            "publication_blocker":"member RTT qualification unavailable"});
        assert!(verified_phase_record(root, &registration, &json!({})).is_err());
        assert_eq!(
            verified_phase_record(root, &registration, &replay).unwrap()["run_version"],
            1
        );
        assert!(require_publishable_replay(&replay)
            .unwrap_err()
            .to_string()
            .contains("member RTT"));
        let mut foreign = replay.clone();
        foreign["source_commit"] = json!("elsewhere");
        assert!(verified_phase_record(root, &registration, &foreign).is_err());
        fs::write(root.join("h34-registration.json"), b"{}").unwrap();
        assert!(verified_phase_record(root, &registration, &replay)
            .unwrap_err()
            .to_string()
            .contains("verified settings"));
        fs::write(root.join("h34-registration.json"), registered).unwrap();
        fs::write(root.join("run.json"), b"{\"run_version\":2}").unwrap();
        assert!(verified_phase_record(root, &registration, &replay)
            .unwrap_err()
            .to_string()
            .contains("run.json SHA-256"));
        fs::write(root.join("manifest.json"), b"other").unwrap();
        assert!(verified_phase_record(root, &registration, &replay)
            .unwrap_err()
            .to_string()
            .contains("manifest"));
    }

    #[test]
    #[ignore = "requires the local synthetic H3.4 export and python3"]
    fn h34_runner_executes_replay_and_blocks_sealed_diagnostic_evidence() {
        let input =
            std::env::var_os("HYDRACACHE_OD7_H34_RUNNER_INPUT").expect("synthetic evidence input");
        let input = PathBuf::from(input);
        let scratch = tempfile::tempdir().unwrap();
        let directory = scratch.path().join("evidence");
        fs::create_dir(&directory).unwrap();
        for entry in fs::read_dir(input).unwrap() {
            let entry = entry.unwrap();
            if entry.file_name() != "manifest.json" {
                fs::copy(entry.path(), directory.join(entry.file_name())).unwrap();
            }
        }
        let registration: Value =
            serde_json::from_slice(&fs::read(directory.join("h34-registration.json")).unwrap())
                .unwrap();
        let repo = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
        let checker = repo.join("scripts/imap/od7_verify_fixture.py");
        check_replayer(&checker).unwrap();
        let replay_output = scratch.path().join("verified.json");
        let error = admit_run(&checker, &directory, &replay_output, &registration).unwrap_err();
        assert!(error
            .to_string()
            .contains("publication blocked: synthetic evidence"));
        let replay: Value = serde_json::from_slice(&fs::read(replay_output).unwrap()).unwrap();
        assert_eq!(
            replay["cells"]["read-owner-128-inflight_1"]["p99_us"],
            3000.0
        );
        let replay = scratch.path().join("absent.json");
        fs::create_dir(scratch.path().join("legacy")).unwrap();
        fs::write(
            scratch.path().join("legacy/run.json"),
            b"{\"run_version\":1}",
        )
        .unwrap();
        let error = admit_run(
            &checker,
            &scratch.path().join("legacy"),
            &replay,
            &registration,
        )
        .unwrap_err();
        assert!(error
            .to_string()
            .contains("required evidence missing from manifest"));
        assert!(!replay.exists());
        println!("H3.4 native runner replay verified and blocked both synthetic and aggregate-only inputs");
    }
}
