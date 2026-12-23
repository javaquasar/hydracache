//! Opt-in AX42 ReadIndex observations on the legacy OD-7 process clock.

use std::cell::LazyCell;
use std::fmt;
use std::fs::File;
use std::io::{BufWriter, Write};
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::Instant;

use super::{ax42_marked, Context, Message};
use crate::{MessageType, RaftMessage, RaftWireMessage, StateRole};

const MAX_ROWS: u64 = 1_000_000;
static DIRECTORY: OnceLock<Option<PathBuf>> = OnceLock::new();
static CLOCK: OnceLock<Clock> = OnceLock::new();
static ORIGIN_BRACKET: OnceLock<(u64, u64)> = OnceLock::new();
static ACTIVE: AtomicU64 = AtomicU64::new(0);
static OUTPUT: Mutex<Option<Capture>> = Mutex::new(None);
static HEALTH_ID: AtomicU64 = AtomicU64::new(1);
static ACK_ID: AtomicU64 = AtomicU64::new(1);
static LAST_HEALTH: Mutex<Option<PublishedHealth>> = Mutex::new(None);

thread_local! {
    static TID: LazyCell<u64> = LazyCell::new(|| {
        std::fs::read_link("/proc/thread-self").ok()
            .and_then(|path| path.file_name()?.to_str()?.parse().ok())
            .unwrap_or(0)
    });
}

struct Clock {
    monotonic_ns: fn() -> u64,
    node_id: u64,
}

struct Capture {
    output: BufWriter<File>,
    origin: Instant,
    rows: u64,
    dropped: u64,
    block: u64,
    opening_ns: i128,
    closed: Vec<ClosedWindow>,
}

struct ClosedWindow {
    epoch: u64,
    opening_ns: i128,
    closing_ns: i128,
}

fn publication_epoch(
    open: Option<(u64, i128)>,
    closed: &[ClosedWindow],
    observed_ns: i128,
) -> Option<u64> {
    open.filter(|&(_, opening_ns)| observed_ns >= opening_ns)
        .map(|(epoch, _)| epoch)
        .or_else(|| {
            closed
                .iter()
                .rev()
                .find(|window| (window.opening_ns..=window.closing_ns).contains(&observed_ns))
                .map(|window| window.epoch)
        })
}

#[derive(Clone, Copy)]
pub struct Stamp {
    time: Instant,
    block: u64,
}

fn directory() -> Option<&'static PathBuf> {
    DIRECTORY
        .get_or_init(|| {
            if std::env::var("HYDRACACHE_OD7_READ_TRACE").as_deref() != Ok("1")
                || std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref() != Ok("1")
                || std::env::var_os("HYDRACACHE_OD7_AX42_TRACE_CONTROL").is_none()
            {
                return None;
            }
            std::env::var_os("OD7_156_DIR")
                .filter(|dir| !dir.is_empty())
                .map(PathBuf::from)
        })
        .as_ref()
}

/// The Linux daemon supplies its CLOCK_MONOTONIC reader before the fixture marks a block.
pub fn install_clock(monotonic_ns: fn() -> u64, node_id: u64) {
    if directory().is_some() {
        assert!(
            CLOCK
                .set(Clock {
                    monotonic_ns,
                    node_id
                })
                .is_ok(),
            "one H6 clock per daemon"
        );
    }
}

pub(super) fn capture_origin() -> Instant {
    let Some(clock) = CLOCK.get() else {
        return Instant::now();
    };
    let before = (clock.monotonic_ns)();
    let origin = Instant::now();
    let after = (clock.monotonic_ns)();
    assert!(
        ORIGIN_BRACKET.set((before, after)).is_ok(),
        "one H6 trace origin"
    );
    origin
}

fn tid() -> u64 {
    TID.with(|tid| **tid)
}

pub fn now() -> Option<Stamp> {
    let block = ACTIVE.load(Ordering::Acquire);
    (block != 0 && ax42_marked()).then(|| Stamp {
        time: Instant::now(),
        block,
    })
}

fn local_ns(origin: Instant, time: Instant) -> i128 {
    if let Some(duration) = time.checked_duration_since(origin) {
        duration.as_nanos() as i128
    } else {
        -(origin.duration_since(time).as_nanos() as i128)
    }
}

fn clock_bridge(origin: Instant, monotonic_ns: fn() -> u64) -> (i128, u64, u64) {
    let before = monotonic_ns();
    let instant = Instant::now();
    let after = monotonic_ns();
    (local_ns(origin, instant), before, after)
}

impl Capture {
    fn new(dir: &std::path::Path, origin: Instant, clock: &Clock) -> Self {
        let pid = std::process::id();
        let boot_id =
            std::fs::read_to_string("/proc/sys/kernel/random/boot_id").expect("H6 Linux boot ID");
        let time_namespace =
            std::fs::read_link("/proc/self/ns/time").expect("H6 Linux time namespace");
        let file = File::create_new(dir.join(format!("h6-{pid}.tsv")))
            .expect("fresh H6 trace file in the fixture diagnostic directory");
        let mut output = BufWriter::with_capacity(65_536, file);
        writeln!(
            output,
            "od7-h6-v1\t{pid}\t{}\t{}\t{}",
            clock.node_id,
            boot_id.trim(),
            time_namespace.display()
        )
        .expect("write H6 metadata");
        let (before, after) = ORIGIN_BRACKET
            .get()
            .expect("bracketed startup trace origin");
        writeln!(
            output,
            "0\t0\tclock_origin\t-\t{}\t{before}\t{after}",
            tid()
        )
        .expect("write H6 origin bridge");
        Self {
            output,
            origin,
            rows: 0,
            dropped: 0,
            block: 0,
            opening_ns: 0,
            closed: Vec::new(),
        }
    }

    fn bridge(&mut self, phase: &str, clock: &Clock) -> i128 {
        let (ns, before, after) = clock_bridge(self.origin, clock.monotonic_ns);
        writeln!(
            self.output,
            "{ns}\t{}\tclock_{phase}\t-\t{}\t{before}\t{after}",
            self.block,
            tid()
        )
        .expect("write H6 clock bridge");
        ns
    }

    fn event(
        &mut self,
        stamp: Stamp,
        kind: &str,
        context: Option<Context>,
        fields: fmt::Arguments<'_>,
    ) {
        let ns = local_ns(self.origin, stamp.time);
        let block = stamp.block;
        if block != self.block || block == 0 {
            let tid = tid();
            if let Some(context) = context {
                let context = u128::from_be_bytes(context);
                writeln!(
                    self.output,
                    "{ns}\t{block}\tlate_event\t{context:032x}\t{tid}\t{kind}\t{fields}"
                )
            } else {
                writeln!(
                    self.output,
                    "{ns}\t{block}\tlate_event\t-\t{tid}\t{kind}\t{fields}"
                )
            }
            .expect("write H6 late event");
            self.output.flush().expect("retain H6 late event");
            return;
        }
        if self.rows == MAX_ROWS {
            self.dropped += 1;
            return;
        }
        let tid = tid();
        if let Some(context) = context {
            let context = u128::from_be_bytes(context);
            writeln!(
                self.output,
                "{ns}\t{block}\t{kind}\t{context:032x}\t{tid}\t{fields}"
            )
        } else {
            writeln!(self.output, "{ns}\t{block}\t{kind}\t-\t{tid}\t{fields}")
        }
        .expect("write H6 event");
        self.rows += 1;
    }

    fn health(&mut self, stamp: Stamp, health: PublishedHealth, kind: &str) {
        let started = local_ns(self.origin, health.started);
        let finished = local_ns(self.origin, health.finished);
        let observed = local_ns(self.origin, health.observed);
        let returned = local_ns(self.origin, health.returned);
        self.event(
            stamp,
            kind,
            None,
            format_args!(
                "{}\t{started}\t{finished}\t{observed}\t{returned}\t{}\t{}",
                health.id, health.epoch, health.reason,
            ),
        );
    }

    fn published_health(&mut self, health: PublishedHealth) {
        let open = (self.block != 0).then_some((self.block, self.opening_ns));
        let observed_ns = local_ns(self.origin, health.observed);
        if let Some(block) = publication_epoch(open, &self.closed, observed_ns) {
            self.health(
                Stamp {
                    time: health.observed,
                    block,
                },
                health,
                "health_publish",
            );
        }
    }
}

pub(super) fn open_block(epoch: u64, origin: Instant) {
    let Some(dir) = directory() else { return };
    let clock = CLOCK
        .get()
        .expect("AX42 H6 daemon clock registered before marking");
    let mut output = OUTPUT.lock().expect("H6 trace lock");
    let capture = output.get_or_insert_with(|| Capture::new(dir, origin, clock));
    assert!(epoch != 0 && capture.block == 0, "fresh H6 trace block");
    capture.block = epoch;
    capture.rows = 0;
    capture.dropped = 0;
    capture.opening_ns = capture.bridge("begin", clock);
    if let Some(last) = *LAST_HEALTH.lock().expect("H6 health lock") {
        capture.health(
            Stamp {
                time: last.observed,
                block: epoch,
            },
            last,
            "health_baseline",
        );
    }
    ACTIVE.store(epoch, Ordering::Release);
}

pub(super) fn close_block(epoch: u64) {
    if ACTIVE.swap(0, Ordering::AcqRel) == 0 {
        return;
    }
    let mut output = OUTPUT.lock().expect("H6 trace lock");
    let capture = output.as_mut().expect("active H6 capture");
    let closing_ns = capture.bridge("end", CLOCK.get().expect("H6 clock"));
    capture.closed.push(ClosedWindow {
        epoch: capture.block,
        opening_ns: capture.opening_ns,
        closing_ns,
    });
    writeln!(
        capture.output,
        "-\t{}\tblock_end\t-\t{}\t{epoch}\t{}\t{}",
        capture.block,
        tid(),
        capture.rows,
        capture.dropped
    )
    .expect("write H6 capture receipt");
    capture
        .output
        .flush()
        .expect("flush H6 capture before acknowledgement");
    capture.block = 0;
}

pub fn event(kind: &str, context: Context, fields: fmt::Arguments<'_>) {
    if let Some(stamp) = now() {
        event_at(stamp, kind, context, fields);
    }
}

pub fn event_at(stamp: Stamp, kind: &str, context: Context, fields: fmt::Arguments<'_>) {
    record(stamp, kind, Some(context), fields);
}

fn record(stamp: Stamp, kind: &str, context: Option<Context>, fields: fmt::Arguments<'_>) {
    let mut output = OUTPUT.lock().expect("H6 trace lock");
    output
        .as_mut()
        .expect("H6 capture for active stamp")
        .event(stamp, kind, context, fields);
}

pub struct TransportMessage(Message);

impl TransportMessage {
    pub fn from_wire(wire: &RaftWireMessage) -> Option<Self> {
        now()?;
        let message = Message::read(&wire.decode().ok()?)?;
        matches!(
            message.kind,
            MessageType::MsgReadIndex | MessageType::MsgReadIndexResp
        )
        .then_some(Self(message))
    }

    pub fn mark(&self, stage: &str) {
        if let Some(stamp) = now() {
            message_event(stamp, stage, self.0, 0);
        }
    }

    pub fn mark_result(&self, stage: &str, ok: bool) {
        let message = self.0;
        event(
            stage,
            message.context,
            format_args!(
                "{:?}\t{}\t{}\t{}\t{}\t{ok}",
                message.kind, message.source, message.target, message.term, message.index
            ),
        );
    }
}

pub(crate) fn message_event(stamp: Stamp, stage: &str, message: Message, term: u64) {
    event_at(
        stamp,
        stage,
        message.context,
        format_args!(
            "{:?}\t{}\t{}\t{}\t{}\t{term}",
            message.kind, message.source, message.target, message.term, message.index
        ),
    );
}

pub(crate) fn ready_messages(stamp: Stamp, stage: &str, messages: &[RaftMessage], term: u64) {
    for message in messages.iter().filter_map(Message::read) {
        if matches!(
            message.kind,
            MessageType::MsgReadIndex | MessageType::MsgReadIndexResp
        ) {
            message_event(stamp, stage, message, term);
        }
    }
}

pub(crate) fn ready_read_states(stamp: Stamp, states: &[raft::ReadState], node: u64, term: u64) {
    for state in states {
        if let Ok(context) = state.request_ctx.as_slice().try_into() {
            event_at(
                stamp,
                "ready_read_state",
                context,
                format_args!("{node}\t{term}\t{}", state.index),
            );
        }
    }
}

/// A suffix of Raft output produced by this one exact, synchronous step.
/// Read-only advance can release earlier contexts with the triggering ACK's context.
pub(crate) struct AckStep {
    entered: Stamp,
    message: Message,
    term: u64,
    message_offset: usize,
    read_offset: usize,
}

impl AckStep {
    pub(crate) fn begin<S: raft::Storage>(
        message: &RaftMessage,
        raft: &raft::Raft<S>,
    ) -> Option<Self> {
        if message.get_msg_type() != MessageType::MsgHeartbeatResponse {
            return None;
        }
        Self::with_stamp(message, raft, now()?)
    }

    fn with_stamp<S: raft::Storage>(
        message: &RaftMessage,
        raft: &raft::Raft<S>,
        entered: Stamp,
    ) -> Option<Self> {
        let message = Message::read(message)?;
        if message.kind != MessageType::MsgHeartbeatResponse
            || raft.state != StateRole::Leader
            || message.term != raft.term
            || message.target != raft.id
            || raft.prs().get(message.source).is_none()
        {
            return None;
        }
        Some(Self {
            entered,
            message,
            term: raft.term,
            message_offset: raft.msgs.len(),
            read_offset: raft.read_states.len(),
        })
    }

    pub(crate) fn finished<S: raft::Storage>(self, raft: &raft::Raft<S>) {
        let finished = Stamp {
            time: Instant::now(),
            ..self.entered
        };
        let ack = ACK_ID.fetch_add(1, Ordering::Relaxed);
        let message = self.message;
        event_at(
            self.entered,
            "heartbeat_ack_step",
            message.context,
            format_args!(
                "{ack}\t{}\t{}\t{}",
                message.source, message.target, message.term,
            ),
        );
        if raft.state != StateRole::Leader || raft.term != self.term {
            return;
        }
        for reply in self.generated_replies(&raft.msgs) {
            event_at(
                finished,
                "quorum_response_generated",
                reply.context,
                format_args!(
                    "{ack}\t{}\t{}\t{}\t{}\t{:032x}",
                    reply.source,
                    reply.target,
                    reply.term,
                    reply.index,
                    u128::from_be_bytes(message.context),
                ),
            );
        }
        for state in raft
            .read_states
            .get(self.read_offset..)
            .into_iter()
            .flatten()
        {
            if let Ok(context) = state.request_ctx.as_slice().try_into() {
                event_at(
                    finished,
                    "quorum_read_state_generated",
                    context,
                    format_args!(
                        "{ack}\t{}\t{}\t{}\t{:032x}",
                        raft.id,
                        self.term,
                        state.index,
                        u128::from_be_bytes(message.context),
                    ),
                );
            }
        }
    }

    fn generated_replies<'a>(
        &'a self,
        messages: &'a [RaftMessage],
    ) -> impl Iterator<Item = Message> + 'a {
        messages
            .get(self.message_offset..)
            .into_iter()
            .flatten()
            .filter_map(Message::read)
            .filter(|reply| reply.kind == MessageType::MsgReadIndexResp && reply.term == self.term)
    }
}

pub struct HealthProbe {
    id: u64,
    started: Instant,
}

#[derive(Clone, Copy)]
struct PublishedHealth {
    id: u64,
    started: Instant,
    finished: Instant,
    observed: Instant,
    returned: Instant,
    epoch: u64,
    reason: &'static str,
}

pub fn health_start() -> Option<HealthProbe> {
    CLOCK.get()?;
    let started = Instant::now();
    let id = HEALTH_ID.fetch_add(1, Ordering::Relaxed);
    if let Some(stamp) = now() {
        record(
            Stamp {
                time: started,
                ..stamp
            },
            "health_start",
            None,
            format_args!("{id}"),
        );
    }
    Some(HealthProbe { id, started })
}

impl HealthProbe {
    pub fn finish(self) -> impl FnOnce(Instant, u64, &'static str) {
        let finished = Instant::now();
        move |observed, epoch, reason| {
            let returned = Instant::now();
            let health = PublishedHealth {
                id: self.id,
                started: self.started,
                finished,
                observed,
                returned,
                epoch,
                reason,
            };
            // Snapshot this publication even between marks so the next block has a baseline.
            let mut output = OUTPUT.lock().expect("H6 trace lock");
            *LAST_HEALTH.lock().expect("H6 health lock") = Some(health);
            // OFF can advance while IMapOps publishes. The observation belongs to
            // the window containing observed_at, even when its receipt was already written.
            if let Some(capture) = output.as_mut() {
                capture.published_health(health);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use raft::prelude::Entry;
    use raft::storage::MemStorage;

    fn proposal(source: u64, context: Context) -> RaftMessage {
        let mut message = RaftMessage {
            from: source,
            to: 1,
            entries: vec![Entry {
                data: context.to_vec(),
                ..Entry::default()
            }],
            ..RaftMessage::default()
        };
        message.set_msg_type(MessageType::MsgReadIndex);
        message
    }

    fn heartbeat_response(term: u64, context: Context) -> RaftMessage {
        let mut message = RaftMessage {
            from: 3,
            to: 1,
            term,
            context: context.to_vec(),
            ..RaftMessage::default()
        };
        message.set_msg_type(MessageType::MsgHeartbeatResponse);
        message
    }

    #[test]
    fn exact_ack_reports_only_new_outputs_and_keeps_batch_context() {
        let mut raft = raft::Raft::new(
            &raft::Config {
                id: 1,
                ..raft::Config::default()
            },
            MemStorage::new_with_conf_state((vec![1, 2, 3], vec![])),
            &slog::Logger::root(slog::Discard, slog::o!()),
        )
        .unwrap();
        raft.become_follower(5, 0);
        raft.become_candidate();
        raft.become_leader();
        raft.raft_log.commit_to(1);
        let term = raft.term;
        raft.step(proposal(2, [9; 16])).unwrap();
        raft.step(heartbeat_response(term, [9; 16])).unwrap();
        assert!(raft
            .msgs
            .iter()
            .filter_map(Message::read)
            .any(|msg| msg.kind == MessageType::MsgReadIndexResp && msg.context == [9; 16]));

        raft.step(proposal(1, [1; 16])).unwrap();
        raft.step(proposal(2, [2; 16])).unwrap();
        let entered = Stamp {
            time: Instant::now(),
            block: 1,
        };
        let stale = heartbeat_response(term - 1, [2; 16]);
        assert!(AckStep::with_stamp(&stale, &raft, entered).is_none());
        raft.step(stale).unwrap();
        let unrelated = heartbeat_response(term, [7; 16]);
        let observed = AckStep::with_stamp(&unrelated, &raft, entered).unwrap();
        raft.step(unrelated).unwrap();
        assert_eq!(observed.generated_replies(&raft.msgs).count(), 0);

        let decisive = heartbeat_response(term, [2; 16]);
        let observed = AckStep::with_stamp(&decisive, &raft, entered).unwrap();
        raft.step(decisive.clone()).unwrap();
        assert_eq!(observed.message.context, [2; 16]);
        assert_eq!(
            observed
                .generated_replies(&raft.msgs)
                .map(|reply| (reply.context, reply.term))
                .collect::<Vec<_>>(),
            vec![([2; 16], term)],
        );
        assert_eq!(raft.read_states[observed.read_offset].request_ctx, [1; 16]);

        let repeated = AckStep::with_stamp(&decisive, &raft, entered).unwrap();
        raft.step(decisive).unwrap();
        assert_eq!(repeated.generated_replies(&raft.msgs).count(), 0);
        assert!(raft.read_states[repeated.read_offset..].is_empty());
    }

    #[test]
    fn bridge_reads_monotonic_on_both_sides_of_the_instant() {
        static SAMPLE: AtomicU64 = AtomicU64::new(700);
        let (local, before, after) =
            clock_bridge(Instant::now(), || SAMPLE.fetch_add(1, Ordering::Relaxed));
        assert_eq!((before, after), (700, 701));
        assert!(local >= 0);
    }

    #[test]
    fn publication_racing_off_is_classified_by_observed_at() {
        let closed = [ClosedWindow {
            epoch: 5,
            opening_ns: 100,
            closing_ns: 150,
        }];
        assert_eq!(publication_epoch(None, &[], 120), None);
        assert_eq!(publication_epoch(Some((5, 100)), &[], 120), Some(5));
        assert_eq!(publication_epoch(None, &closed, 120), Some(5));
        assert_eq!(publication_epoch(None, &closed, 150), Some(5));
        assert_eq!(publication_epoch(None, &closed, 151), None);
        assert_eq!(publication_epoch(Some((8, 200)), &closed, 120), Some(5));
        assert_eq!(publication_epoch(Some((8, 200)), &closed, 199), None);
        assert_eq!(publication_epoch(Some((8, 200)), &closed, 200), Some(8));
    }
}
