//! Diagnostic recorder only. There is deliberately no workload entry point.
//! Attach to a fresh, separate journal probe file. Return the failed row as well.
use std::fs::File;
use std::io::{self, Seek, Write};

const PAYLOAD: [u8; 4096] = [0xA5; 4096];
const COUNT: usize = 10_000;

pub trait Probe: Write + Seek {
    fn sync_record(&self) -> io::Result<()>;
}

impl Probe for File {
    fn sync_record(&self) -> io::Result<()> {
        self.sync_data()
    }
}

#[derive(Debug)]
pub struct Row {
    pub id: usize,
    pub offset: Option<u64>,
    pub bytes: usize,
    pub synced: Option<bool>,
    pub start_ns: u64,
    pub end_ns: u64,
    pub failure: Option<&'static str>,
}

impl Row {
    /// Output after timing. Empty fields denote missing observations.
    pub fn csv(&self, out: &mut impl Write) -> io::Result<()> {
        writeln!(
            out,
            "{},{},{},{},{},{},{}",
            self.id,
            self.offset.map(|v| v.to_string()).unwrap_or_default(),
            self.bytes,
            self.synced.map(|v| v.to_string()).unwrap_or_default(),
            self.start_ns,
            self.end_ns,
            self.failure.unwrap_or_default()
        )
    }
}

/// The caller supplies CLOCK_MONOTONIC and the registered file handle.
/// Verify the handle before writing. Never seek past existing data.
pub fn record(file: &mut impl Probe, mut clock: impl FnMut() -> u64) -> Vec<Row> {
    let mut rows = Vec::with_capacity(COUNT);
    for id in 0..COUNT {
        let offset = file.stream_position().ok();
        let mut row = Row {
            id,
            offset,
            bytes: 0,
            synced: None,
            start_ns: clock(),
            end_ns: 0,
            failure: None,
        };
        if offset != Some((id * PAYLOAD.len()) as u64) {
            row.failure = Some("offset");
        } else {
            while row.bytes < PAYLOAD.len() {
                match file.write(&PAYLOAD[row.bytes..]) {
                    Ok(n) if n > 0 && n <= PAYLOAD.len() - row.bytes => row.bytes += n,
                    Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                    _ => {
                        row.failure = Some("write");
                        break;
                    }
                }
            }
            if row.bytes == PAYLOAD.len() {
                let success = file.sync_record().is_ok();
                row.synced = Some(success);
                if !success {
                    row.failure = Some("sync_data");
                }
            }
        }
        row.end_ns = clock();
        if row.failure.is_none()
            && (row.start_ns >= row.end_ns
                || rows
                    .last()
                    .is_some_and(|last: &Row| last.end_ns > row.start_ns))
        {
            row.failure = Some("clock");
        }
        let stopped = row.failure.is_some();
        rows.push(row);
        if stopped {
            break;
        }
    }
    rows
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;
    use std::io::SeekFrom;

    #[derive(Default)]
    struct Fake {
        pos: u64,
        syncs: Cell<usize>,
        fail_at: Option<usize>,
        short: bool,
    }

    impl Write for Fake {
        fn write(&mut self, data: &[u8]) -> io::Result<usize> {
            if self.short && self.pos > 0 {
                return Ok(0);
            }
            let n = if self.short { 11 } else { data.len() };
            self.pos += n as u64;
            Ok(n)
        }
        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }
    impl Seek for Fake {
        fn seek(&mut self, f: SeekFrom) -> io::Result<u64> {
            assert_eq!(f, SeekFrom::Current(0));
            Ok(self.pos)
        }
    }
    impl Probe for Fake {
        fn sync_record(&self) -> io::Result<()> {
            let id = self.syncs.get();
            self.syncs.set(id + 1);
            if Some(id) == self.fail_at {
                Err(io::Error::other("controlled failure"))
            } else {
                Ok(())
            }
        }
    }

    fn clock() -> impl FnMut() -> u64 {
        let mut t = 0;
        move || {
            t += 1;
            t
        }
    }

    #[test]
    fn in_memory_only() {
        let mut file = Fake::default();
        let rows = record(&mut file, clock());
        assert_eq!(rows.len(), 10_000);
        assert_eq!(file.syncs.get(), 10_000);
        assert_eq!(rows[9999].offset, Some(40_955_904));
        let mut output = Vec::new();
        rows[0].csv(&mut output).unwrap();
        assert_eq!(output, b"0,0,4096,true,1,2,\n");
        if let Some(path) = std::env::var_os("OD7_214_FAKE_EXPORT") {
            let mut out = io::BufWriter::new(File::create_new(path).unwrap());
            for row in rows {
                row.csv(&mut out).unwrap();
            }
            out.flush().unwrap();
        }
    }

    #[test]
    fn no_retries_after_failed_sync() {
        let mut file = Fake {
            fail_at: Some(2),
            ..Default::default()
        };
        let rows = record(&mut file, clock());
        assert_eq!(rows.len(), 3);
        assert_eq!(rows[2].synced, Some(false));
        assert_eq!(file.syncs.get(), 3);
        assert_eq!(rows[2].failure, Some("sync_data"));
    }

    #[test]
    fn preserve_partial_write_and_missing_sync() {
        let mut file = Fake {
            short: true,
            ..Default::default()
        };
        let rows = record(&mut file, clock());
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].bytes, 11);
        assert_eq!(rows[0].synced, None);
        assert_eq!(file.syncs.get(), 0);
    }

    #[test]
    fn stop_before_wrong_offset_and_on_clock_reversal() {
        let mut file = Fake {
            pos: 12,
            ..Default::default()
        };
        assert_eq!(record(&mut file, clock())[0].failure, Some("offset"));
        assert_eq!(file.syncs.get(), 0);
        let mut time = [1, 5, 4, 6].into_iter();
        let rows = record(&mut Fake::default(), || time.next().unwrap());
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[1].failure, Some("clock"));
    }
}
