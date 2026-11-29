//! Bounded OD-7 process-test capture. Context IDs are trace fields.

use std::cell::Cell;
use std::fmt;
use std::fs::File;
use std::io::Write;
use std::path::PathBuf;
use std::sync::{Mutex, OnceLock};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use crate::{MessageType, RaftMessage, RaftWireMessage};

pub type Context = [u8; 16];
const MAX_ROWS: usize = 1_000_000;

struct Capture {
    output: File,
    rows: usize,
}

static CAPTURE: OnceLock<Option<Mutex<Capture>>> = OnceLock::new();
thread_local! {
    static FLUSH: Cell<(u64, u64)> = const { Cell::new((0, 0)) };
}

fn capture() -> Option<&'static Mutex<Capture>> {
    CAPTURE
        .get_or_init(|| {
            if std::env::var("HYDRACACHE_OD7_READ_TRACE").as_deref() != Ok("1")
                || std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref() != Ok("1")
            {
                return None;
            }
            let dir = PathBuf::from(std::env::var_os("HYDRACACHE_STORAGE_DIR")?);
            let output = File::create_new(dir.join("od7-read-trace.tsv"))
                .expect("fresh OD-7 capture in the fixture storage directory");
            Some(Mutex::new(Capture { output, rows: 0 }))
        })
        .as_ref()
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
        let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap();
        let mut capture = capture.lock().expect("OD-7 capture lock");
        assert!(capture.rows < MAX_ROWS, "OD-7 capture capacity exhausted");
        let context = context.map_or(0, u128::from_be_bytes);
        writeln!(
            capture.output,
            "{}\t{kind}\t{context:032x}\t{fields}",
            now.as_nanos()
        )
        .expect("write OD-7 capture");
        capture.rows += 1;
    }
}

#[derive(Clone, Copy)]
pub struct Message {
    pub context: Context,
    kind: MessageType,
    source: u64,
    target: u64,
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
