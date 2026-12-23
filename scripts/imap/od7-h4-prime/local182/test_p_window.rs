use super::*;
use std::io::{self, Write};
use std::sync::{mpsc, Barrier};

fn row(id: u64) -> Row {
    Row { ns: u128::from(id), kind: "index_done", context: 1, payload: Payload::One(id) }
}

#[test]
fn stops_admission_and_drains_only_after_all_writers_finish() {
    let capture = Window::new(4).unwrap();
    capture.open(1).unwrap();
    let ready = Barrier::new(3);
    let release = Barrier::new(3);
    std::thread::scope(|scope| {
        for id in 1..=2 {
            let (capture, ready, release) = (&capture, &ready, &release);
            scope.spawn(move || {
                let ticket = capture.begin().unwrap();
                ready.wait();
                release.wait();
                ticket.push(row(id)).unwrap();
            });
        }
        ready.wait();
        let (done, finished) = mpsc::channel();
        let capture = &capture;
        scope.spawn(move || {
            let mut out = Vec::new();
            let rows = capture.close(1, &mut out).unwrap();
            done.send((rows, out)).unwrap();
        });
        let until = Instant::now() + CLOSE_WAIT;
        while capture.lock().phase == Phase::Open {
            assert!(Instant::now() < until);
            std::thread::yield_now();
        }
        assert!(capture.begin().is_none());
        assert_eq!(finished.try_recv(), Err(mpsc::TryRecvError::Empty));
        release.wait();
        let (rows, out) = finished.recv_timeout(CLOSE_WAIT).unwrap();
        assert_eq!(rows, 2);
        let mut lines: Vec<_> = String::from_utf8(out).unwrap().lines().map(str::to_owned).collect();
        lines.sort();
        assert_eq!(lines, [
            "1\tindex_done\t00000000000000000000000000000001\t1",
            "2\tindex_done\t00000000000000000000000000000001\t2",
        ]);
    });
}

#[test]
fn off_preserves_bytes_and_reopening_reuses_capacity() {
    let capture = Window::new(2).unwrap();
    let bytes = capture.lock().rows.reserved_bytes();
    assert!(capture.begin().is_none());
    capture.record(row(3)).unwrap();
    let mut out = Vec::new();
    for epoch in [1, 3] {
        capture.open(epoch).unwrap();
        capture.record(row(epoch)).unwrap();
        assert_eq!(capture.close(epoch, &mut out).unwrap(), 1);
        assert_eq!(capture.lock().rows.reserved_bytes(), bytes);
        capture.record(row(3)).unwrap();
    }
    assert_eq!(out.iter().filter(|&&b| b == b'\n').count(), 2);
    assert!(capture.healthy().is_ok());
    println!("reserved_per_row={}", bytes / 2);
}

#[test]
fn unfinished_producer_rejects_close_and_cannot_append_late() {
    let capture = Window::new(2).unwrap();
    capture.open(1).unwrap();
    let ticket = capture.begin().unwrap();
    let fault = capture.close_with_wait(1, &mut io::sink(), Duration::ZERO).unwrap_err();
    assert_eq!(fault.to_string(), "capture writers did not finish");
    assert_eq!(ticket.push(row(1)).unwrap_err().to_string(), fault.to_string());
    drop(ticket);
    assert!(capture.open(2).is_err());
    assert!(capture.healthy().is_err());
}

#[test]
fn mismatched_epoch_overflow_and_unknown_shape_invalidate_the_window() {
    for case in ["epoch", "row limit", "shape", "error budget"] {
        let capture = Window::new(1).unwrap();
        capture.open(1).unwrap();
        match case {
            "epoch" => assert!(capture.close(2, &mut io::sink()).is_err()),
            "row limit" => {
                capture.record(row(1)).unwrap();
                assert!(capture.record(row(2)).is_err());
            }
            "shape" => {
                let unknown = Row { kind: "unknown", ..row(1) };
                assert!(capture.record(unknown).is_err());
            }
            _ => {
                let mut detail = String::with_capacity((1 << 20) + 1);
                detail.push('x');
                let large = Row { kind: "stream_error", payload: Payload::StreamError("Internal", detail), ..row(1) };
                assert!(capture.record(large).is_err());
            }
        }
        let mut out = Vec::new();
        assert!(capture.close(1, &mut out).is_err());
        assert!(out.is_empty());
    }
}

struct Faulty {
    remaining: usize,
    refuse_flush: bool,
}

impl Write for Faulty {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        if self.remaining == 0 {
            return Err(io::Error::other("controlled partial write"));
        }
        let n = self.remaining.min(data.len());
        self.remaining -= n;
        Ok(n)
    }

    fn flush(&mut self) -> io::Result<()> {
        if self.refuse_flush {
            return Err(io::Error::other("controlled flush"));
        }
        Ok(())
    }
}

#[test]
fn partial_write_and_flush_faults_cannot_release_a_positive_receipt() {
    for (remaining, refuse_flush, expect) in [(7, false, "write"), (500, true, "flush")] {
        let capture = Window::new(2).unwrap();
        capture.open(1).unwrap();
        capture.record(row(1)).unwrap();
        let mut out = Faulty { remaining, refuse_flush };
        let fault = capture.close(1, &mut out).unwrap_err();
        assert!(fault.to_string().contains(expect));
        assert!(capture.healthy().is_err());
        assert!(capture.open(2).is_err());
    }
}
