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
            // A refused request leaves the measured cells and the failure in run.json.
            let refused = fs::read(directory.join("run.json"))
                .ok()
                .and_then(|bytes| serde_json::from_slice::<Value>(&bytes).ok())
                .filter(|record| !record["failure"].is_null());
            if let Some(record) = refused {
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
                    "OD-7 {label} stopped on a refused request: {}; see {}",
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
        let fsync = crate::imap_fsync_probe_075::probe(&directory, opts.samples, 4096)?;
        fs::write(
            directory.join("fsync.json"),
            serde_json::to_vec_pretty(&fsync)?,
        )?;
        let record: Value = serde_json::from_slice(&fs::read(directory.join("run.json"))?)?;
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

/// Convert one scenario `run.json` and its fsync probe into a report run.
pub fn report_run(
    record: &Value,
    fsync: &crate::imap_fsync_probe_075::FsyncProbeReport,
    local_p99_us: f64,
) -> RunResult<Value> {
    if record["run_version"] != 1 {
        return Err("unsupported OD-7 run.json version".into());
    }
    if !record["failure"].is_null() {
        return Err("an OD-7 run that stopped on a refused request cannot enter a report".into());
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
    }
}
