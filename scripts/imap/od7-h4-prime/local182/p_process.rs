//! Exercise the composed recorder and file gate with an inert Raft envelope.
use std::{fs, path::Path, sync::Barrier, thread, time::{Duration, Instant}};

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
pub enum MessageType { MsgHeartbeat, MsgHeartbeatResponse, MsgReadIndex, MsgReadIndexResp, MsgAppend }
pub struct Entry { data: Vec<u8> }
pub struct RaftMessage {
    from: u64, to: u64, term: u64, index: u64, context: Vec<u8>, entries: Vec<Entry>,
}
impl RaftMessage {
    fn get_msg_type(&self) -> MessageType { MessageType::MsgHeartbeat }
}
pub struct RaftWireMessage;
impl RaftWireMessage {
    fn decode(&self) -> Result<RaftMessage, ()> {
        Ok(RaftMessage{from:1,to:2,term:3,index:4,context:vec![13;16],entries:vec![]})
    }
}
#[allow(dead_code)]
mod od7_read_trace;

fn request(root: &Path, sequence: u32, enabled: bool) -> String {
    let value = format!("{sequence}\t{}", u8::from(enabled));
    let incoming = root.join("request.incoming");
    fs::write(&incoming, &value).unwrap();
    fs::rename(incoming, root.join("request")).unwrap();
    value
}

fn receipt(root: &Path, request: &str) -> (usize, usize, usize) {
    let deadline = Instant::now() + Duration::from_secs(3);
    while Instant::now() < deadline {
        if let Ok(ack) = fs::read_to_string(root.join("ack")) {
            if let Some(fields) = ack.strip_prefix(&format!("{request}\t")) {
                let v: Vec<usize> = fields.split('\t').map(|value| value.parse().unwrap()).collect();
                let epoch = request.split('\t').next().unwrap();
                fs::write(root.join(format!("ack-{epoch}.txt")), ack.as_bytes()).unwrap();
                return (v[0], v[1], v[2]);
            }
        }
        thread::sleep(Duration::from_millis(5));
    }
    panic!("no marker acknowledgement for {request}");
}

fn main() {
    use od7_read_trace::{Outbound, Payload, InvocationFields};
    let mut args = std::env::args_os().skip(1);
    let path = args.next().expect("new capture directory");
    let root = Path::new(&path);
    let failure = args.next().expect("case") == "timeout";
    fs::create_dir(root).unwrap();
    // Set flags before this process can start any capture thread.
    unsafe {
        std::env::set_var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E", "1");
        std::env::set_var("HYDRACACHE_OD7_READ_TRACE", "1");
        std::env::set_var("HYDRACACHE_OD7_AX42_TRACE_CONTROL", root);
        std::env::set_var("HYDRACACHE_OD7_LOCAL_TRACE_BUFFER", "1");
    }
    assert!(od7_read_trace::buffer_enabled());
    assert_eq!(receipt(root, &request(root, 1, false)), (0,0,0));
    assert_eq!(receipt(root, &request(root, 2, true)), (0,0,0));
    let first = Barrier::new(2);
    let finish = Barrier::new(2);
    thread::scope(|scope| {
        let (first, finish) = (&first, &finish);
        scope.spawn(move || {
            let outbound = Outbound::begin(&RaftWireMessage).unwrap();
            let work = od7_read_trace::begin_work().unwrap();
            first.wait();
            finish.wait();
            od7_read_trace::with_thread_work(Some(&work), || {
                od7_read_trace::record_typed("index_done", Some([13; 16]), Payload::One(4));
            });
            od7_read_trace::record_in_work(Some(&work), "hc2_reply_grpc_poll", None,
                Payload::Invocation(75001, 1337, InvocationFields::Empty, false));
            outbound.finish(true);
        });
        first.wait();
        let close = request(root, 3, false);
        let deadline = Instant::now() + Duration::from_millis(600);
        while od7_read_trace::ax42_marked() {
            assert!(Instant::now() < deadline);
            thread::yield_now();
        }
        assert!(od7_read_trace::begin_work().is_none());
        let output = root.join("od7-read-trace.tsv");
        assert_eq!(fs::metadata(&output).unwrap().len(), 0);
        let ack = fs::read_to_string(root.join("ack")).unwrap();
        assert!(ack.starts_with("2\t1\t"), "{ack:?}");
        fs::write(root.join("ack-before-capture-drain.txt"), ack.as_bytes()).unwrap();
        fs::write(root.join("bytes-before-capture-drain.txt"), b"0\n").unwrap();
        if failure {
            assert_eq!(receipt(root, &close), (0,1,0));
            finish.wait();
        } else {
            finish.wait();
            let (rows, faults, bytes) = receipt(root, &close);
            assert_eq!((rows, faults), (4,0));
            let tsv = fs::read_to_string(&output).unwrap();
            assert_eq!(bytes, tsv.len());
            let order: Vec<_> = tsv.lines().map(|line| line.split('\t').nth(1).unwrap()).collect();
            assert_eq!(order, ["send_started","index_done","hc2_reply_grpc_poll","send_finished"]);
            od7_read_trace::record_typed("index_done", None, Payload::One(1));
            assert_eq!(receipt(root, &request(root, 4, false)), (0,0,bytes));
            assert_eq!(receipt(root, &request(root, 5, true)), (0,0,bytes));
            od7_read_trace::record_typed("index_done", None, Payload::One(2));
            let (rows, faults, after) = receipt(root, &request(root, 6, false));
            assert_eq!((rows, faults), (1,0));
            assert!(after > bytes);
        }
    });
    let text = fs::read_to_string(root.join("od7-read-trace.tsv")).unwrap();
    if failure {
        assert!(text.is_empty());
        assert_eq!(fs::read_to_string(root.join("od7-local-buffer-fault")).unwrap().trim(),
            "capture writers did not finish");
        assert_eq!(receipt(root, &request(root, 4, true)), (0,1,0));
    } else {
        assert_eq!(text.lines().count(), 5);
    }
    println!("file gate, held Outbound and HC/2 work, timeout={failure}");
}
