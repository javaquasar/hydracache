//! Local three-process election witness. Installed only in a disposable copy.

use super::{CacheError, CacheResult, NetworkedRaftRuntime, RaftWireMessage};
use rustix::time::{clock_gettime, ClockId};
use serde_json::{json, Value};
use std::fs::{File, OpenOptions};
use std::io::Write;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::Duration;

struct Trace {
    directory: PathBuf,
    slot: usize,
    delay: Duration,
    barrier: bool,
    omit_first_tick: bool,
    saw_first_tick: AtomicBool,
    closed: AtomicBool,
    rows: Mutex<Writer>,
}

struct Writer {
    file: File,
    next: u64,
    last_state: Option<(u64, Option<u64>, &'static str)>,
}

fn init() -> Option<&'static Trace> {
    static TRACE: OnceLock<Option<Trace>> = OnceLock::new();
    TRACE.get_or_init(|| {
        if std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref() != Ok("1") {
            return None;
        }
        let directory = PathBuf::from(std::env::var_os("HC_OD7_LOCAL_STARTUP_CHILD_DIR")?);
        assert!(directory.is_absolute() && directory.canonicalize().unwrap() == directory);
        let slot = std::env::var("HC_OD7_LOCAL_STARTUP_CHILD_SLOT")
            .unwrap().parse::<usize>().unwrap();
        assert!(slot < 3);
        let delay = Duration::from_millis(std::env::var("HC_OD7_LOCAL_STARTUP_CHILD_DELAY_MS")
            .unwrap().parse::<u64>().unwrap());
        assert!(delay <= Duration::from_secs(2));
        let file = OpenOptions::new().write(true).create_new(true)
            .open(directory.join(format!("member-{slot}.jsonl"))).unwrap();
        Some(Trace {
            directory, slot, delay,
            barrier: std::env::var("HC_OD7_LOCAL_STARTUP_BARRIER").as_deref() == Ok("1"),
            omit_first_tick: std::env::var("HC_OD7_LOCAL_STARTUP_CHILD_OMIT_TICK").as_deref() == Ok("1"),
            saw_first_tick: AtomicBool::new(false),
            closed: AtomicBool::new(false),
            rows: Mutex::new(Writer { file, next: 0, last_state: None }),
        })
    }).as_ref()
}

fn active() -> Option<&'static Trace> {
    init().filter(|trace| !trace.closed.load(Ordering::Acquire))
}

pub(super) fn enabled() -> bool {
    active().is_some()
}

pub(super) fn ns() -> u64 {
    let time = clock_gettime(ClockId::Monotonic);
    time.tv_sec as u64 * 1_000_000_000 + time.tv_nsec as u64
}

fn write(trace: &Trace, writer: &mut Writer, event: &str, data: Value) {
    // Overflow invalidates this diagnostic startup. A complete journal and
    // closing receipt from every child are required before preload.
    assert!(writer.next < 4096, "local startup event limit exceeded");
    let row = json!({"seq":writer.next, "ns":ns(), "slot":trace.slot,
                     "event":event, "pid":std::process::id(), "data":data});
    let mut line = serde_json::to_vec(&row).unwrap();
    line.push(b'\n');
    writer.file.write_all(&line).unwrap();
    writer.next += 1;
}

pub(super) fn event(event: &str, data: Value) {
    if let Some(trace) = active() {
        let mut writer = trace.rows.lock().unwrap();
        if !trace.closed.load(Ordering::Acquire)
            && !(event == "first_tick" && trace.omit_first_tick)
        {
            write(trace, &mut writer, event, data);
        }
    }
}

pub(super) async fn before_bind() {
    if let Some(trace) = active() {
        event("bind_delay", json!({"ms":trace.delay.as_millis()}));
        if !trace.delay.is_zero() {
            tokio::time::sleep(trace.delay).await;
        }
        event("bind_begin", Value::Null);
    }
}

pub(super) fn serving() {
    if let Some(trace) = active() {
        event("serve_polled_pending", Value::Null);
        let file = trace.directory.join(format!("listening-{}", trace.slot));
        let mut marker = OpenOptions::new().write(true).create_new(true).open(file).unwrap();
        writeln!(marker, "{}", std::process::id()).unwrap();
    }
}

pub(super) async fn election_gate(point: &str) -> CacheResult<()> {
    let Some(trace) = active().filter(|trace| trace.barrier) else { return Ok(()) };
    let deadline = tokio::time::Instant::now() + Duration::from_secs(4);
    event("barrier_wait", json!({"point":point}));
    loop {
        if (0..3).all(|slot| {
            std::fs::read_to_string(trace.directory.join(format!("listening-{slot}"))).ok()
                .and_then(|contents| contents.trim().parse::<u32>().ok())
                .is_some_and(|pid| {
                    let stat = std::fs::read_to_string(format!("/proc/{pid}/stat"));
                    stat.ok().and_then(|stat| {
                        stat.rsplit_once(") ").and_then(|(_, tail)| tail.chars().next())
                    }).is_some_and(|state| !matches!(state, 'Z' | 'X' | 'x'))
                })
        }) {
            event("barrier_release", json!({"point":point}));
            return Ok(());
        }
        if tokio::time::Instant::now() >= deadline {
            event("barrier_timeout", json!({"point":point}));
            return Err(CacheError::Backend("local election listener barrier expired".into()));
        }
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

pub(super) fn close_if_requested() {
    if let Some(trace) = active().filter(|trace| trace.directory.join("stop").is_file()) {
        let mut writer = trace.rows.lock().unwrap();
        if !trace.closed.swap(true, Ordering::AcqRel) {
            write(trace, &mut writer, "closed", Value::Null);
            writer.file.flush().unwrap();
            let marker = trace.directory.join(format!("closed-{}", trace.slot));
            OpenOptions::new().write(true).create_new(true).open(marker).unwrap();
        }
    }
}

pub(super) fn before_tick() {
    if let Some(trace) = active() {
        if !trace.saw_first_tick.swap(true, Ordering::AcqRel) {
            event("first_tick", Value::Null);
        }
    }
}

pub(super) fn state(raft: &NetworkedRaftRuntime, point: &'static str) {
    let Some(trace) = active() else { return };
    let mut writer = trace.rows.lock().unwrap();
    if trace.closed.load(Ordering::Acquire) {
        return;
    }
    let snapshot = raft.snapshot();
    let role = match snapshot.role {
        hydracache_cluster_raft::RaftRuntimeRole::Follower => "follower",
        hydracache_cluster_raft::RaftRuntimeRole::Candidate => "candidate",
        hydracache_cluster_raft::RaftRuntimeRole::Leader => "leader",
    };
    let leader = raft.leader_id();
    let state = (snapshot.term, leader, role);
    if writer.last_state != Some(state) {
        writer.last_state = Some(state);
        write(trace, &mut writer, "state",
              json!({"point":point,"term":snapshot.term,"leader":leader,
                     "local_id":snapshot.raft_node_id,"role":role}));
    }
}

pub(super) fn vote(wire: &RaftWireMessage) -> Option<Value> {
    active()?;
    let message = wire.decode().ok()?;
    let kind = format!("{:?}", message.get_msg_type());
    if !matches!(kind.as_str(),
        "MsgRequestPreVote" | "MsgRequestPreVoteResponse" | "MsgRequestVote" | "MsgRequestVoteResponse")
    {
        return None;
    }
    Some(json!({"type":kind,"from":wire.from,"to":wire.to,"term":wire.term,
               "reject":message.reject}))
}
