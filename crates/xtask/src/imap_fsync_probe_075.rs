//! OD-7 fsync probe: measures the flush latency of the journal volume.
//!
//! `cargo xtask imap-fsync-probe --dir <journal-dir> [--samples N]
//! [--payload-bytes B] [--output <file>]` creates `od7-fsync-probe.bin` inside
//! `--dir`, appends one `B`-byte record per sample and calls
//! `File::sync_data` after each append. It times each append-plus-sync pair,
//! removes the probe file and prints percentiles as JSON. It refuses to start
//! when the probe file already exists, so it never overwrites data.

use serde::Serialize;
use std::error::Error;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::Instant;

pub const PROBE_FILE: &str = "od7-fsync-probe.bin";
const DEFAULT_SAMPLES: u64 = 10_000;
const DEFAULT_PAYLOAD_BYTES: u64 = 4096;
const MAX_SAMPLES: u64 = 1_000_000;
const MAX_PAYLOAD_BYTES: u64 = 1 << 20;

#[derive(Debug, Serialize, PartialEq)]
pub struct FsyncProbeReport {
    pub probe_version: u32,
    pub dir: String,
    pub payload_bytes: u64,
    pub samples: u64,
    pub p50_us: f64,
    pub p99_us: f64,
    pub max_us: f64,
}

/// Run the probe in `dir`.
pub fn probe(
    dir: &Path,
    samples: u64,
    payload_bytes: u64,
) -> Result<FsyncProbeReport, Box<dyn Error>> {
    if samples == 0 || samples > MAX_SAMPLES {
        return Err(format!("samples must be within 1..={MAX_SAMPLES}").into());
    }
    if payload_bytes == 0 || payload_bytes > MAX_PAYLOAD_BYTES {
        return Err(format!("payload bytes must be within 1..={MAX_PAYLOAD_BYTES}").into());
    }
    if !dir.is_dir() {
        return Err(format!("{} is not a directory", dir.display()).into());
    }
    let path = dir.join(PROBE_FILE);
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&path)
        .map_err(|error| format!("cannot create {}: {error}", path.display()))?;
    let payload = vec![0xA5_u8; payload_bytes as usize];
    let mut durations = Vec::with_capacity(samples as usize);
    let measured = (|| -> std::io::Result<()> {
        for _ in 0..samples {
            let started = Instant::now();
            file.write_all(&payload)?;
            file.sync_data()?;
            durations.push(started.elapsed().as_secs_f64() * 1_000_000.0);
        }
        Ok(())
    })();
    drop(file);
    let removed = fs::remove_file(&path);
    measured.map_err(|error| format!("fsync probe failed in {}: {error}", path.display()))?;
    removed.map_err(|error| format!("cannot remove {}: {error}", path.display()))?;

    durations.sort_by(f64::total_cmp);
    Ok(FsyncProbeReport {
        probe_version: 1,
        dir: dir.display().to_string(),
        payload_bytes,
        samples,
        p50_us: nearest_rank(&durations, 50),
        p99_us: nearest_rank(&durations, 99),
        max_us: durations[durations.len() - 1],
    })
}

/// Nearest-rank percentile of sorted, non-empty `values`.
pub fn nearest_rank(values: &[f64], percent: u64) -> f64 {
    let rank = (percent as usize * values.len()).div_ceil(100).max(1);
    values[rank - 1]
}

/// Command entry point.
pub fn run(args: Vec<String>) -> Result<(), Box<dyn Error>> {
    let mut dir = None;
    let mut samples = DEFAULT_SAMPLES;
    let mut payload_bytes = DEFAULT_PAYLOAD_BYTES;
    let mut output = None;
    let mut iter = args.into_iter();
    while let Some(arg) = iter.next() {
        let mut value = || iter.next().ok_or(format!("{arg} needs a value"));
        match arg.as_str() {
            "--dir" => dir = Some(PathBuf::from(value()?)),
            "--samples" => samples = value()?.parse()?,
            "--payload-bytes" => payload_bytes = value()?.parse()?,
            "--output" => output = Some(PathBuf::from(value()?)),
            other => return Err(format!("unknown argument {other}").into()),
        }
    }
    let dir = dir.ok_or("imap-fsync-probe requires --dir <journal directory>")?;
    let report = probe(&dir, samples, payload_bytes)?;
    let json = serde_json::to_string_pretty(&report)?;
    match output {
        Some(path) => fs::write(&path, format!("{json}\n"))
            .map_err(|error| format!("cannot write {}: {error}", path.display()))?,
        None => println!("{json}"),
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn nearest_rank_matches_definition() {
        let values = (1..=100).map(f64::from).collect::<Vec<_>>();
        assert_eq!(nearest_rank(&values, 50), 50.0);
        assert_eq!(nearest_rank(&values, 99), 99.0);
        assert_eq!(nearest_rank(&[7.0], 99), 7.0);
        assert_eq!(nearest_rank(&[1.0, 2.0, 3.0], 50), 2.0);
    }

    #[test]
    fn probe_measures_and_removes_its_file() {
        let dir = tempfile::tempdir().unwrap();
        let report = probe(dir.path(), 20, 512).unwrap();
        assert_eq!(report.samples, 20);
        assert_eq!(report.payload_bytes, 512);
        assert!(report.p50_us > 0.0 && report.p50_us <= report.p99_us);
        assert!(report.p99_us <= report.max_us);
        assert!(!dir.path().join(PROBE_FILE).exists());
    }

    #[test]
    fn probe_refuses_an_existing_probe_file() {
        let dir = tempfile::tempdir().unwrap();
        fs::write(dir.path().join(PROBE_FILE), b"keep").unwrap();
        assert!(probe(dir.path(), 1, 1).is_err());
        assert_eq!(fs::read(dir.path().join(PROBE_FILE)).unwrap(), b"keep");
    }

    #[test]
    fn probe_rejects_out_of_range_arguments() {
        let dir = tempfile::tempdir().unwrap();
        assert!(probe(dir.path(), 0, 1).is_err());
        assert!(probe(dir.path(), 1, 0).is_err());
        assert!(probe(&dir.path().join("missing"), 1, 1).is_err());
    }
}
