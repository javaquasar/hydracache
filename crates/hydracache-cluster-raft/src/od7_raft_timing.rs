//! Process-local Raft clock diagnostics for M3.

use std::fmt;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::OnceLock;
use std::time::{Duration, Instant};

use crate::{od7_epoch_trace::write_row, MessageType, RaftLogStore, RawNode, StateRole};

static ORIGIN: OnceLock<Option<Instant>> = OnceLock::new();
static SEQUENCE: AtomicU64 = AtomicU64::new(0);
const SHORT: Duration = Duration::from_millis(25);
const LONG: Duration = Duration::from_millis(100);
const SUMMARY_PERIOD: Duration = Duration::from_secs(5);

/// Enable timing records independently of the existing read and PUT traces.
pub fn enabled() -> bool {
    ORIGIN
        .get_or_init(|| {
            (std::env::var("HYDRACACHE_M3_RAFT_TIMING").as_deref() == Ok("1")).then(Instant::now)
        })
        .is_some()
}

#[derive(Clone, Copy)]
struct Stamp {
    time: Instant,
    sequence: u64,
}

impl Stamp {
    fn new(time: Instant) -> Self {
        Self {
            time,
            sequence: SEQUENCE.fetch_add(1, Ordering::Relaxed) + 1,
        }
    }

    fn record(self, node: u64, event: &str, fields: fmt::Arguments<'_>) {
        let origin = ORIGIN
            .get()
            .and_then(Option::as_ref)
            .expect("timing enabled");
        let mono_ns = self.time.saturating_duration_since(*origin).as_nanos();
        write_row(format_args!(
            "HYDRACACHE_M3_RAFT_TIMING event={event} node={node} seq={} mono_ns={mono_ns} {fields}",
            self.sequence,
        ));
    }
}

/// Report a slow grid drive and its total time awaiting send batches.
pub fn record_drive(node: u64, started: Instant, send_wait: Duration, ok: bool) {
    let finished = Instant::now();
    let duration = finished.duration_since(started);
    if duration > LONG {
        Stamp::new(finished).record(
            node,
            "drive",
            format_args!(
                "duration_ns={} send_wait_ns={} ok={ok}",
                duration.as_nanos(),
                send_wait.as_nanos()
            ),
        );
    }
}

/// Report a slow flush of the Raft log. The caller holds the Raft lock.
pub(crate) fn record_flush(started: Instant) {
    let finished = Instant::now();
    let duration = finished.duration_since(started);
    if enabled() && duration > LONG {
        Stamp::new(finished).record(
            0,
            "log_flush",
            format_args!("duration_ns={}", duration.as_nanos()),
        );
    }
}

/// Record slow journal operations using only a static operation name.
pub struct ValueStoreTimer {
    op: &'static str,
    started: Option<Instant>,
}

impl ValueStoreTimer {
    pub fn start(op: &'static str) -> Self {
        Self {
            op,
            started: enabled().then(Instant::now),
        }
    }
}

impl Drop for ValueStoreTimer {
    fn drop(&mut self) {
        if let Some(started) = self.started {
            let finished = Instant::now();
            let duration = finished.duration_since(started);
            if duration > LONG {
                Stamp::new(finished).record(
                    0,
                    "value_store",
                    format_args!("op={} duration_ns={}", self.op, duration.as_nanos()),
                );
            }
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct Authority {
    role: StateRole,
    term: u64,
    leader: u64,
}

pub(crate) struct ElectionState {
    authority: Authority,
    pub(crate) elapsed: usize,
    pub(crate) timeout: usize,
}

impl ElectionState {
    pub(crate) fn read<S: RaftLogStore>(raw: &RawNode<S>) -> Self {
        Self {
            authority: Authority {
                role: raw.raft.state,
                term: raw.raft.term,
                leader: raw.raft.leader_id,
            },
            elapsed: raw.raft.election_elapsed,
            timeout: raw.raft.randomized_election_timeout(),
        }
    }
}

pub(crate) enum Source {
    Tick,
    Inbound(MessageType, u64, u64),
    Campaign,
    Transfer(u64),
}

pub(crate) struct Transition {
    stamp: Stamp,
    source: Source,
    before: Authority,
    after: Authority,
    elapsed_before: usize,
    elapsed_after: usize,
    election_timeout_before: usize,
}

impl Transition {
    pub(crate) fn capture<S: RaftLogStore>(
        before: Option<ElectionState>,
        raw: &RawNode<S>,
        source: Source,
    ) -> Option<Self> {
        let before = before?;
        let after = ElectionState::read(raw);
        // An unanswered pre-vote starts another campaign without changing the
        // role, term or leader. A timer campaign resets the elapsed ticks.
        let campaign_repeated = after.authority.role == StateRole::PreCandidate
            && match source {
                Source::Tick => after.elapsed < before.elapsed,
                Source::Campaign => true,
                Source::Inbound(..) | Source::Transfer(_) => false,
            };
        (before.authority != after.authority || campaign_repeated).then(|| Self {
            stamp: Stamp::new(Instant::now()),
            source,
            before: before.authority,
            after: after.authority,
            elapsed_before: before.elapsed,
            elapsed_after: after.elapsed,
            election_timeout_before: before.timeout,
        })
    }

    pub(crate) fn record(self, node: u64) {
        let (source, message_type, peer, message_term) = match self.source {
            Source::Tick => ("tick", None, 0, 0),
            Source::Inbound(kind, from, term) => ("inbound", Some(kind), from, term),
            Source::Campaign => ("campaign", None, 0, 0),
            Source::Transfer(to) => ("transfer", None, to, 0),
        };
        self.stamp.record(
            node,
            "transition",
            format_args!(
                "source={source} message_type={message_type:?} peer={peer} message_term={message_term} \
                 role_before={:?} role_after={:?} term_before={} term_after={} \
                 leader_before={} leader_after={} election_elapsed_before={} \
                 election_elapsed_after={} election_timeout_before={}",
                self.before.role,
                self.after.role,
                self.before.term,
                self.after.term,
                self.before.leader,
                self.after.leader,
                self.elapsed_before,
                self.elapsed_after,
                self.election_timeout_before,
            ),
        );
    }
}

#[derive(Default, Clone, Copy)]
struct Counters {
    ticks: u64,
    compressed: u64,
    delayed: u64,
    overdue_periods: u128,
    longest_compressed_run: u64,
    max_lock_wait: Duration,
}

pub(crate) struct TickSeries {
    previous_tick: Option<Instant>,
    last_summary: Instant,
    counted_through: Option<Instant>,
    compressed_run: u64,
    counters: Counters,
}

impl TickSeries {
    pub(crate) fn new() -> Self {
        Self {
            previous_tick: None,
            last_summary: Instant::now(),
            counted_through: None,
            compressed_run: 0,
            counters: Counters::default(),
        }
    }

    fn new_overdue_periods(&mut self, time: Instant, deadline: Instant, period: Duration) -> u128 {
        let overdue_at =
            |at: Instant| at.saturating_duration_since(deadline).as_nanos() / period.as_nanos();
        // Burst returns older deadlines and Delay moves them. Count only the
        // deadlines that passed since the previous sample.
        let counted = self.counted_through.replace(time).map_or(0, overdue_at);
        overdue_at(time).saturating_sub(counted)
    }

    pub(crate) fn observe_tick(
        &mut self,
        time: Instant,
        lock_wait: Duration,
        elapsed: (usize, usize),
        election_timeout_before: usize,
        schedule: Option<(Instant, Duration)>,
    ) -> Option<Tick> {
        let overdue = schedule.map_or(0, |(deadline, period)| {
            self.new_overdue_periods(time, deadline, period)
        });
        self.counters.overdue_periods += overdue;
        self.counters.ticks += 1;
        self.counters.max_lock_wait = self.counters.max_lock_wait.max(lock_wait);
        let delta = self
            .previous_tick
            .replace(time)
            .map(|previous| time - previous)?;
        let kind = if delta < SHORT {
            self.counters.compressed += 1;
            self.compressed_run += 1;
            self.counters.longest_compressed_run = self
                .counters
                .longest_compressed_run
                .max(self.compressed_run);
            "compressed"
        } else {
            self.compressed_run = 0;
            if delta <= LONG {
                return None;
            }
            self.counters.delayed += 1;
            "delayed"
        };
        Some(Tick {
            stamp: Stamp::new(time),
            kind,
            delta,
            lock_wait,
            elapsed,
            election_timeout_before,
            overdue,
        })
    }

    pub(crate) fn summary(&mut self, now: Instant, stopping: bool) -> Option<Summary> {
        if !stopping && now.duration_since(self.last_summary) < SUMMARY_PERIOD {
            return None;
        }
        self.last_summary = now;
        Some(Summary {
            stamp: Stamp::new(now),
            counters: self.counters,
            stopping,
        })
    }
}

pub(crate) struct Tick {
    stamp: Stamp,
    kind: &'static str,
    delta: Duration,
    lock_wait: Duration,
    elapsed: (usize, usize),
    election_timeout_before: usize,
    overdue: u128,
}

impl Tick {
    pub(crate) fn record(self, node: u64) {
        self.stamp.record(
            node,
            "tick",
            format_args!(
                "kind={} interval_ns={} lock_wait_ns={} election_elapsed_before={} \
                 election_elapsed_after={} election_timeout_before={} new_overdue_periods={}",
                self.kind,
                self.delta.as_nanos(),
                self.lock_wait.as_nanos(),
                self.elapsed.0,
                self.elapsed.1,
                self.election_timeout_before,
                self.overdue,
            ),
        );
    }
}

pub(crate) struct Summary {
    stamp: Stamp,
    counters: Counters,
    stopping: bool,
}

impl Summary {
    pub(crate) fn record(self, node: u64) {
        let counters = self.counters;
        self.stamp.record(
            node,
            "summary",
            format_args!(
                "stopping={} ticks={} compressed={} delayed={} overdue_periods={} \
                 longest_compressed_run={} max_lock_wait_ns={}",
                self.stopping,
                counters.ticks,
                counters.compressed,
                counters.delayed,
                counters.overdue_periods,
                counters.longest_compressed_run,
                counters.max_lock_wait.as_nanos(),
            ),
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shifted_deadline_does_not_count_an_overdue_period_twice() {
        let start = Instant::now();
        let period = Duration::from_millis(50);
        let at = |ms| start + Duration::from_millis(ms);
        let mut series = TickSeries::new();
        assert_eq!(series.new_overdue_periods(at(181), at(50), period), 2);
        assert_eq!(series.new_overdue_periods(at(182), at(130), period), 0);
        assert_eq!(series.new_overdue_periods(at(201), at(130), period), 0);
        assert_eq!(series.new_overdue_periods(at(260), at(182), period), 1);
    }

    #[test]
    fn unanswered_pre_vote_records_each_campaign() {
        let storage = crate::InMemoryRaftLogStore::new_with_conf_state((vec![1, 2, 3], vec![]));
        let config = raft::Config {
            id: 2,
            election_tick: 5,
            heartbeat_tick: 1,
            pre_vote: true,
            ..Default::default()
        };
        let logger = crate::Logger::root(slog::Discard, slog::o!());
        let mut raw = RawNode::new(&config, storage, &logger).unwrap();
        let mut campaigns = 0;
        for _ in 0..30 {
            let before = ElectionState::read(&raw);
            raw.tick();
            let requested = raw
                .raft
                .msgs
                .drain(..)
                .any(|message| message.get_msg_type() == MessageType::MsgRequestPreVote);
            let recorded = Transition::capture(Some(before), &raw, Source::Tick).is_some();
            assert_eq!(recorded, requested);
            campaigns += u32::from(requested);
        }
        assert!(campaigns >= 3);
        for _ in 0..2 {
            let before = ElectionState::read(&raw);
            raw.campaign().unwrap();
            assert!(raw.raft.msgs.drain(..).count() > 0);
            assert!(Transition::capture(Some(before), &raw, Source::Campaign).is_some());
        }
    }

    #[test]
    fn counts_new_overdue_deadlines_once_and_keeps_cumulative_summaries() {
        let start = Instant::now();
        let period = Duration::from_millis(50);
        let resumed = start + 10 * period;
        let lock_wait = Duration::from_millis(35);
        let mut series = TickSeries::new();
        assert!(series
            .observe_tick(start, Duration::ZERO, (0, 1), 5, Some((start, period)))
            .is_none());
        let delayed = series
            .observe_tick(
                resumed,
                lock_wait,
                (0, 1),
                5,
                Some((start + period, period)),
            )
            .unwrap();
        assert_eq!(
            (delayed.kind, delayed.overdue, delayed.lock_wait),
            ("delayed", 9, lock_wait)
        );
        for i in 2..=10 {
            let compressed = series
                .observe_tick(
                    resumed,
                    Duration::ZERO,
                    (1, 2),
                    5,
                    Some((start + i * period, period)),
                )
                .unwrap();
            assert_eq!((compressed.kind, compressed.overdue), ("compressed", 0));
        }
        let last_summary = series.last_summary;
        assert!(series
            .summary(last_summary + SUMMARY_PERIOD - period, false)
            .is_none());
        let periodic = series
            .summary(last_summary + SUMMARY_PERIOD, false)
            .unwrap();
        assert_eq!(periodic.counters.ticks, 11);
        assert_eq!(periodic.counters.compressed, 9);
        assert_eq!(periodic.counters.delayed, 1);
        assert_eq!(periodic.counters.longest_compressed_run, 9);
        assert_eq!(periodic.counters.overdue_periods, 9);
        let stop = series
            .summary(last_summary + SUMMARY_PERIOD + period, true)
            .unwrap();
        assert!(stop.stopping);
        assert_eq!(stop.counters.ticks, 11);
    }
}
