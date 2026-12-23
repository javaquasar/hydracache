mod marker;
use marker::{Body, Event, Fault, Kind, MessageType, Packed, Record};
use std::io::{self, Write};

const ROW: &str = "340282366920938463463374607431768211455\tsend_finished\t00000000000000000000000000000001\tMsgReadIndexResp\t1\t2\tfalse\t340282366920938463463374607431768211455\n";

fn emit(queue: &Packed, epoch: u64, prior: Option<u64>) -> Record {
    let event = Event::parse(ROW).unwrap();
    queue.record(epoch, prior, event.ns, event.context, event.payload())
}

#[test]
fn repeats_and_wide_values_survive_ordered_close_and_reopen() {
    let queue = Packed::new(4, 48).unwrap();
    assert_eq!(emit(&queue, 0, None), Record::Off);
    queue.open(3).unwrap();
    let body = Body::typed(Kind::Dispatch, &[7, 9], MessageType::MsgHeartbeat, false).unwrap();
    assert_eq!(queue.record(3, None, 7, 0, body), Record::Stored);
    assert_eq!(emit(&queue, 3, Some(3)), Record::Stored);
    assert_eq!(emit(&queue, 3, Some(3)), Record::Stored);
    let mut output = Vec::new();
    assert_eq!(queue.close(3, &mut output), Ok((3, 200)));
    let prefix = "7\thc2_dispatch\t00000000000000000000000000000000\t7\t9\t\n";
    assert_eq!(output, format!("{prefix}{ROW}{ROW}").into_bytes());
    queue.open(5).unwrap();
    assert_eq!(queue.close(5, &mut output), Ok((0, 0)));
    assert_eq!(output, format!("{prefix}{ROW}{ROW}").into_bytes());
}

#[test]
fn both_row_and_word_caps_invalidate_the_window() {
    for (row_limit, word_limit) in [(1, 24), (10, 9)] {
        let queue = Packed::new(row_limit, word_limit).unwrap();
        queue.open(1).unwrap();
        assert_eq!(emit(&queue, 1, None), Record::Stored);
        assert_eq!(emit(&queue, 1, None), Record::Failed(Fault::Capacity));
        let mut output = Vec::new();
        assert_eq!(queue.close(1, &mut output), Err(Fault::Capacity));
        assert_eq!(queue.open(2), Err(Fault::Capacity));
        assert!(output.is_empty());
    }
}

#[test]
fn late_writer_cannot_append_after_a_concurrent_epoch_change() {
    use std::sync::Barrier;
    let queue = Packed::new(4, 48).unwrap();
    let captured = Barrier::new(2);
    let changed = Barrier::new(2);
    queue.open(1).unwrap();
    std::thread::scope(|scope| {
        scope.spawn(|| {
            captured.wait();
            changed.wait();
            assert_eq!(emit(&queue, 1, Some(1)), Record::Failed(Fault::Epoch));
        });
        captured.wait();
        queue.close(1, &mut io::sink()).unwrap();
        queue.open(2).unwrap();
        changed.wait();
    });
    assert_eq!(queue.close(2, &mut io::sink()), Err(Fault::Epoch));
}

#[test]
fn mismatched_prior_epoch_and_duplicate_close_fail_closed() {
    let queue = Packed::new(4, 48).unwrap();
    queue.open(1).unwrap();
    assert_eq!(emit(&queue, 1, Some(0)), Record::Failed(Fault::Epoch));
    let queue = Packed::new(4, 48).unwrap();
    queue.open(1).unwrap();
    assert_eq!(queue.close(1, &mut io::sink()), Ok((0, 0)));
    assert_eq!(queue.close(1, &mut io::sink()), Err(Fault::Epoch));
}

struct BrokenWriter {
    remaining: usize,
    writes: usize,
}

impl Write for BrokenWriter {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        self.writes += 1;
        if self.remaining == 0 {
            return Err(io::Error::other("partial write"));
        }
        let written = self.remaining.min(data.len());
        self.remaining -= written;
        Ok(written)
    }

    fn flush(&mut self) -> io::Result<()> {
        Err(io::Error::new(io::ErrorKind::BrokenPipe, "flush failed"))
    }
}

#[test]
fn partial_write_and_flush_failure_do_not_acknowledge_or_retry() {
    for (remaining, error) in [
        (11, io::ErrorKind::Other),
        (4096, io::ErrorKind::BrokenPipe),
    ] {
        let queue = Packed::new(4, 48).unwrap();
        queue.open(1).unwrap();
        let mut writer = BrokenWriter {
            remaining,
            writes: 0,
        };
        assert_eq!(emit(&queue, 1, None), Record::Stored);
        assert_eq!(writer.writes, 0);
        assert_eq!(queue.close(1, &mut writer), Err(Fault::Write(error)));
        let attempted = writer.writes;
        assert!(attempted > 0);
        assert_eq!(queue.close(1, &mut writer), Err(Fault::Write(error)));
        assert_eq!(writer.writes, attempted);
        assert_eq!(queue.open(2), Err(Fault::Write(error)));
    }
}

#[test]
fn unknown_shape_and_missing_trailing_field_are_rejected() {
    assert!(Event::parse(&ROW.replace("send_finished", "send_future")).is_err());
    assert!(
        Event::parse("1\tsend_started\t00000000000000000000000000000000\tMsgReadIndex\t1\t2\n")
            .is_err()
    );
    assert!(Body::typed(Kind::Begin, &[7, 9], MessageType::MsgHeartbeat, false).is_none());
    let queue = Packed::new(1, 13).unwrap();
    queue.open(1).unwrap();
    assert_eq!(
        queue.reject_unsupported(),
        Record::Failed(Fault::Unsupported)
    );
    assert_eq!(queue.close(1, &mut io::sink()), Err(Fault::Unsupported));
}
