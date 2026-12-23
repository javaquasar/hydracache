//! Bounded OD-7 process-test capture. Context IDs are trace fields.

use std::cell::Cell;
use std::fmt;
use std::fs::File;
use std::io::{BufWriter, Write};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use crate::{MessageType, RaftMessage, RaftWireMessage};

#[path = "od7_h6_trace.rs"]
pub mod h6;

pub type Context = [u8; 16];
const MAX_ROWS: usize = 1_000_000;

struct Capture {
    output: Box<dyn Write + Send>,
    rows: usize,
    dropped: usize,
    mono_origin: Option<Instant>,
}

static CAPTURE: OnceLock<Option<Mutex<Capture>>> = OnceLock::new();
static AX42_CONTROLLED: AtomicBool = AtomicBool::new(false);
static AX42_MARKED: AtomicBool = AtomicBool::new(false);
static LANE_TEST: OnceLock<bool> = OnceLock::new();
thread_local! {
    static FLUSH: Cell<(u64, u64)> = const { Cell::new((0, 0)) };
}

fn capture() -> Option<&'static Mutex<Capture>> {
    let capture = CAPTURE
        .get_or_init(|| {
            if std::env::var("HYDRACACHE_OD7_READ_TRACE").as_deref() != Ok("1")
                || std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref() != Ok("1")
            {
                return None;
            }
            let ax42 = std::env::var_os("HYDRACACHE_OD7_AX42_TRACE_CONTROL").map(PathBuf::from);
            let dir = ax42
                .clone()
                .or_else(|| std::env::var_os("HYDRACACHE_STORAGE_DIR").map(PathBuf::from))?;
            let output = File::create_new(dir.join("od7-read-trace.tsv"))
                .expect("fresh OD-7 capture in the fixture storage directory");
            let (output, mono_origin): (Box<dyn Write + Send>, _) = if let Some(dir) = ax42 {
                AX42_CONTROLLED.store(true, Ordering::Release);
                std::thread::Builder::new()
                    .name("od7-read-observe".into())
                    .spawn(move || watch_ax42(dir))
                    .expect("AX42 trace control thread");
                (Box::new(BufWriter::new(output)), Some(h6::capture_origin()))
            } else {
                (Box::new(output), None)
            };
            Some(Mutex::new(Capture {
                output,
                rows: 0,
                dropped: 0,
                mono_origin,
            }))
        })
        .as_ref();
    if AX42_CONTROLLED.load(Ordering::Acquire) && !AX42_MARKED.load(Ordering::Acquire) {
        return None;
    }
    capture
}

fn watch_ax42(dir: PathBuf) {
    let mut previous = String::new();
    let request = dir.join("request");
    let ack = dir.join("ack");
    let incoming = dir.join("ack.incoming");
    loop {
        if let Ok(value) = std::fs::read_to_string(&request) {
            if value != previous {
                let Some((epoch, enabled)) = value.split_once('\t') else {
                    std::thread::sleep(std::time::Duration::from_millis(10));
                    continue;
                };
                assert!(epoch.parse::<u64>().is_ok() && matches!(enabled, "0" | "1"));
                AX42_MARKED.store(false, Ordering::Release);
                let mut capture = CAPTURE
                    .get()
                    .and_then(Option::as_ref)
                    .expect("AX42 capture")
                    .lock()
                    .expect("AX42 capture lock");
                capture.output.flush().expect("flush marked trace");
                let rows = capture.rows;
                let dropped = capture.dropped;
                let epoch = epoch.parse().expect("AX42 trace epoch");
                if enabled == "1" {
                    h6::open_block(epoch, capture.mono_origin.expect("AX42 trace clock"));
                } else {
                    h6::close_block(epoch);
                }
                let bytes = std::fs::metadata(dir.join("od7-read-trace.tsv"))
                    .expect("AX42 trace size")
                    .len();
                if enabled == "0" {
                    capture.rows = 0;
                    capture.dropped = 0;
                }
                drop(capture);
                AX42_MARKED.store(enabled == "1", Ordering::Release);
                std::fs::write(&incoming, format!("{value}\t{rows}\t{dropped}\t{bytes}"))
                    .expect("AX42 trace acknowledgement");
                std::fs::rename(&incoming, &ack).expect("publish AX42 trace acknowledgement");
                previous = value;
            }
        }
        std::thread::sleep(std::time::Duration::from_millis(10));
    }
}

/// True only while the opt-in H4 fixture collects a marked block.
pub fn ax42_marked() -> bool {
    AX42_MARKED.load(Ordering::Acquire)
}

pub fn start() -> Option<Instant> {
    capture().map(|_| Instant::now())
}

pub fn elapsed_ns(started: Option<Instant>) -> u64 {
    started.map_or(0, |started| started.elapsed().as_nanos() as u64)
}

pub fn flush_totals() -> (u64, u64) {
    FLUSH.get()
}

pub fn record_flush(started: Option<Instant>) {
    if let Some(started) = started {
        let (count, ns) = FLUSH.get();
        FLUSH.set((count + 1, ns + started.elapsed().as_nanos() as u64));
    }
}

pub fn record(kind: &'static str, context: Option<Context>, fields: fmt::Arguments<'_>) {
    if let Some(capture) = capture() {
        let pair_time = AX42_CONTROLLED.load(Ordering::Acquire).then(Instant::now);
        let prior_time = pair_time
            .is_none()
            .then(|| SystemTime::now().duration_since(UNIX_EPOCH).unwrap());
        let mut capture = capture.lock().expect("OD-7 capture lock");
        if capture.mono_origin.is_some() && !ax42_marked() {
            return;
        }
        if capture.rows == MAX_ROWS && capture.mono_origin.is_some() {
            capture.dropped += 1;
            return;
        }
        assert!(capture.rows < MAX_ROWS, "OD-7 capture capacity exhausted");
        let context = context.map_or(0, u128::from_be_bytes);
        let ns = match pair_time.zip(capture.mono_origin) {
            Some((monotonic, origin)) => monotonic.saturating_duration_since(origin).as_nanos(),
            None => prior_time.expect("legacy trace clock").as_nanos(),
        };
        writeln!(capture.output, "{ns}\t{kind}\t{context:032x}\t{fields}",)
            .expect("write OD-7 capture");
        capture.rows += 1;
    }
}

pub(crate) fn prefix_exit_trigger() -> Option<PathBuf> {
    capture()?;
    let path = PathBuf::from(std::env::var_os("HYDRACACHE_OD7_LANE_TEST_DIR")?).join("raft-exit");
    path.is_file().then_some(path)
}

pub(crate) fn lane_test_active() -> bool {
    *LANE_TEST.get_or_init(|| {
        std::env::var_os("HYDRACACHE_OD7_LANE_TEST_DIR").is_some() && capture().is_some()
    })
}

pub(crate) fn exit_at_prefix(
    stage: &'static str,
    prefix: hydracache::PartitionValuePrefix,
    term: u64,
    index: u64,
) {
    let Some(path) = prefix_exit_trigger() else {
        return;
    };
    let trigger = format!("{stage}\t{}\t{}", prefix.partition.value(), prefix.version);
    if std::fs::read_to_string(&path).is_ok_and(|value| value == trigger) {
        std::fs::remove_file(path).expect("one-shot process-exit trigger");
        record(
            stage,
            None,
            format_args!(
                "{}\t{}\t{}\t{:02x?}\t{term}\t{index}",
                prefix.partition.value(),
                prefix.epoch.value(),
                prefix.version,
                prefix.digest
            ),
        );
        std::process::exit(86);
    }
}

#[derive(Clone, Copy)]
pub struct Message {
    pub context: Context,
    pub(crate) kind: MessageType,
    pub(crate) source: u64,
    pub(crate) target: u64,
    pub(crate) term: u64,
    pub(crate) index: u64,
}

impl Message {
    pub(crate) fn read(message: &RaftMessage) -> Option<Self> {
        let kind = message.get_msg_type();
        let source = message.from;
        let target = message.to;
        let bytes: &[u8] = match kind {
            MessageType::MsgHeartbeat | MessageType::MsgHeartbeatResponse => &message.context,
            MessageType::MsgReadIndex | MessageType::MsgReadIndexResp => {
                let [entry] = message.entries.as_slice() else {
                    return None;
                };
                &entry.data
            }
            _ => return None,
        };
        Some(Self {
            context: bytes.try_into().ok()?,
            kind,
            source,
            target,
            term: message.term,
            index: message.index,
        })
    }

    pub fn from_wire(message: &RaftWireMessage) -> Option<Self> {
        capture()?;
        Self::read(&message.decode().ok()?)
    }

    pub fn record(self, kind: &'static str, fields: fmt::Arguments<'_>) {
        record(
            kind,
            Some(self.context),
            format_args!(
                "{:?}\t{}\t{}\t{fields}",
                self.kind, self.source, self.target
            ),
        );
    }
}

pub struct Outbound {
    message: Message,
    sent_at: Instant,
    finished: bool,
}

impl Outbound {
    pub fn begin(wire: &RaftWireMessage) -> Option<Self> {
        let message = Message::from_wire(wire)?;
        message.record("send_started", format_args!(""));
        Some(Self {
            message,
            sent_at: Instant::now(),
            finished: false,
        })
    }

    pub fn finish(mut self, ok: bool) {
        self.finished = true;
        self.message.record(
            "send_finished",
            format_args!("{ok}\t{}", self.sent_at.elapsed().as_nanos()),
        );
    }
}

impl Drop for Outbound {
    fn drop(&mut self) {
        if !self.finished {
            self.message.record(
                "send_cancelled",
                format_args!("{}", self.sent_at.elapsed().as_nanos()),
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use raft::prelude::Entry;

    #[test]
    fn read_context_requires_exact_shape() {
        for kind in [
            MessageType::MsgReadIndex,
            MessageType::MsgReadIndexResp,
            MessageType::MsgHeartbeat,
            MessageType::MsgHeartbeatResponse,
        ] {
            let mut message = RaftMessage::default();
            message.set_msg_type(kind);
            assert!(Message::read(&message).is_none());
            message.context = vec![7; 16];
            message.entries.push(Entry {
                data: vec![7; 16],
                ..Entry::default()
            });
            assert_eq!(Message::read(&message).unwrap().context, [7; 16]);
        }
        let mut other = RaftMessage::default();
        other.set_msg_type(MessageType::MsgAppend);
        other.context = vec![7; 16];
        assert!(Message::read(&other).is_none());
    }
}
