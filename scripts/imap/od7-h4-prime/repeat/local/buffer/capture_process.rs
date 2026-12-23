//! Process-level test of the actual generated writer and gate on local files.

use std::{fs, path::Path, thread, time::{Duration, Instant}};

extern crate self as hydracache;
pub struct ValueId(u64);
impl ValueId {
    pub fn value(&self) -> u64 { self.0 }
}
pub struct PartitionValuePrefix {
    pub partition: ValueId,
    pub epoch: ValueId,
    pub version: u64,
    pub digest: [u8; 32],
}

#[derive(Clone, Copy, Debug)]
pub enum MessageType {
    MsgHeartbeat,
    MsgHeartbeatResponse,
    MsgReadIndex,
    MsgReadIndexResp,
    Other,
}

pub struct Entry {
    data: Vec<u8>,
}

pub struct RaftMessage {
    from: u64,
    to: u64,
    term: u64,
    index: u64,
    context: Vec<u8>,
    entries: Vec<Entry>,
}

impl RaftMessage {
    fn get_msg_type(&self) -> MessageType {
        MessageType::MsgHeartbeat
    }
}

pub struct RaftWireMessage;

impl RaftWireMessage {
    fn decode(&self) -> Result<RaftMessage, ()> {
        Ok(RaftMessage {
            from: 1, to: 2, term: 1, index: 4, context: vec![13; 16], entries: vec![],
        })
    }
}

#[allow(dead_code)]
mod od7_read_trace;

fn gate(root: &Path, sequence: u32, enabled: bool) -> (usize, usize, usize) {
    let request = format!("{sequence}\t{}", u8::from(enabled));
    fs::write(root.join("request"), &request).unwrap();
    let deadline = Instant::now() + Duration::from_secs(3);
    while Instant::now() < deadline {
        if let Ok(ack) = fs::read_to_string(root.join("ack")) {
            if let Some(fields) = ack.strip_prefix(&format!("{request}\t")) {
                let fields: Vec<usize> = fields.split('\t').map(|value| value.parse().unwrap()).collect();
                return (fields[0], fields[1], fields[2]);
            }
        }
        thread::sleep(Duration::from_millis(5));
    }
    panic!("missing marker gate acknowledgement {sequence}");
}

fn main() {
    use od7_read_trace::{buffer_enabled, record_typed, InvocationFields, Outbound, Payload};

    let mut args = std::env::args_os().skip(1);
    let path = args.next().expect("new capture directory");
    let root = Path::new(&path);
    let mode = args.next().expect("mode");
    assert!(mode == "legacy" || mode == "typed" || mode == "stale");
    fs::create_dir(root).unwrap();
    // Set flags before this process can start any capture thread.
    unsafe {
        std::env::set_var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E", "1");
        std::env::set_var("HYDRACACHE_OD7_READ_TRACE", "1");
        std::env::set_var("HYDRACACHE_OD7_AX42_TRACE_CONTROL", root);
        std::env::set_var("HYDRACACHE_OD7_LOCAL_TRACE_BUFFER", if mode == "legacy" { "0" } else { "1" });
    }
    assert_eq!(buffer_enabled(), mode != "legacy");
    assert_eq!(gate(root, 1, true), (0, 0, 0));

    thread::scope(|scope| {
        for id in 1..=2u64 {
            scope.spawn(move || {
                for n in 0..64 {
                    let correlation = 100 * id + n;
                    if buffer_enabled() {
                        record_typed("hc2_dispatch", None, Payload::Invocation(42, correlation, InvocationFields::Empty, true));
                    } else {
                        od7_read_trace::record("hc2_dispatch", None, format_args!("42\t{correlation}\t"));
                    }
                }
            });
        }
    });
    let wire = RaftWireMessage;
    let pending = if mode == "stale" { Outbound::begin(&wire) } else { None };
    let (rows, dropped, bytes) = gate(root, 2, false);
    assert_eq!((rows, dropped), (128 + usize::from(mode == "stale"), 0));
    let tsv_path = root.join("od7-read-trace.tsv");
    let raw = fs::read_to_string(&tsv_path).unwrap();
    assert_eq!(bytes, raw.len());
    println!("rows {rows}, bytes {bytes}, dropped {dropped}");

    if let Some(pending) = pending {
        assert_eq!(gate(root, 3, true), (0, 0, bytes));
        pending.finish(true);
        assert!(root.join("od7-local-buffer-fault").is_file());
        assert_eq!(gate(root, 4, false), (0, 1, bytes));
        assert_eq!(fs::read_to_string(&tsv_path).unwrap(), raw);
        println!("stale send rejected, original TSV intact and failure sticky");
    } else {
        assert_eq!(gate(root, 3, false), (0, 0, bytes));
    }
}
