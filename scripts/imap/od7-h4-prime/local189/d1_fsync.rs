//! The imap-fsync-probe append-and-sync loop with the full raw timing stream.
use std::fs::{self, OpenOptions};
use std::io::{self, Write};
use std::path::Path;
use std::time::Instant;

const SAMPLES: usize = 10_000;
const PAYLOAD: [u8; 4096] = [0xA5; 4096];

fn probe(journal_dir: &Path) -> io::Result<Vec<u128>> {
    let path = journal_dir.join("od7-d1-189-fsync-probe.bin");
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&path)?;
    let mut durations = Vec::with_capacity(SAMPLES);
    let measured = (|| {
        for _ in 0..SAMPLES {
            let started = Instant::now();
            file.write_all(&PAYLOAD)?;
            file.sync_data()?;
            durations.push(started.elapsed().as_nanos());
        }
        if file.metadata()?.len() != (SAMPLES * PAYLOAD.len()) as u64 {
            return Err(io::Error::other("probe file length mismatch"));
        }
        Ok(durations)
    })();
    drop(file);
    let removed = fs::remove_file(path);
    let durations = measured?;
    removed?;
    Ok(durations)
}

fn main() -> io::Result<()> {
    let mut args = std::env::args_os().skip(1);
    let journal_dir = args
        .next()
        .ok_or_else(|| io::Error::other("expected journal directory"))?;
    if args.next().is_some() {
        return Err(io::Error::other("expected only the journal directory"));
    }
    let durations = probe(Path::new(&journal_dir))?;
    let mut output = io::BufWriter::new(io::stdout().lock());
    for (index, duration) in durations.into_iter().enumerate() {
        writeln!(output, "{index},{duration}")?;
    }
    output.flush()
}
