//! Timed §217 GET issuer. The surrounding fixture owns registration, connection
//! observations and custody. This module owns only admissions and local completions.
#![allow(dead_code)] // The live controller is deliberately not attached here.

use std::collections::HashMap;
use std::future::Future;
use std::sync::{Arc, OnceLock};

use bytes::Bytes;
use hydracache_client_hc2::{ErrorCode, Hc2Client, RequestOptions};
use serde::Serialize;
use tokio::sync::watch;
use tokio::task::{Id, JoinError, JoinSet};

const SECOND: u64 = 1_000_000_000;
const WARMUP: u64 = 2 * SECOND;
const WINDOW: u64 = WARMUP + 30 * SECOND;
const MAX_SLOTS: u64 = 100_000;
const MAX_ACTIVE: usize = 1_024;
const MIN_SCORED: usize = 10_000;

pub(super) trait Clock: Clone + Send + Sync + 'static {
    fn now_ns(&self) -> u64;
    fn wait_until_ns(&self, deadline: u64) -> impl Future<Output = std::io::Result<()>> + Send;
}

#[cfg(target_os = "linux")]
#[derive(Clone)]
pub(super) struct LinuxClock(Arc<tokio::io::unix::AsyncFd<rustix::fd::OwnedFd>>);

#[cfg(target_os = "linux")]
fn linux_monotonic_ns() -> u64 {
    let time = rustix::time::clock_gettime(rustix::time::ClockId::Monotonic);
    time.tv_sec as u64 * SECOND + time.tv_nsec as u64
}

#[cfg(target_os = "linux")]
impl LinuxClock {
    pub(super) fn new() -> std::io::Result<Self> {
        use rustix::time::{timerfd_create, TimerfdClockId, TimerfdFlags};
        let fd = timerfd_create(
            TimerfdClockId::Monotonic,
            TimerfdFlags::CLOEXEC | TimerfdFlags::NONBLOCK,
        )?;
        // SAFETY: AsyncFd owns this open timerfd for its entire lifetime.
        // The issuer only borrows it to arm and read the same timer descriptor.
        let timer = unsafe {
            tokio::io::unix::AsyncFd::register_with_interest(fd, tokio::io::Interest::READABLE)
        }
        .map_err(|error| error.into_parts().1)?;
        Ok(Self(Arc::new(timer)))
    }
}

#[cfg(target_os = "linux")]
impl Clock for LinuxClock {
    fn now_ns(&self) -> u64 {
        linux_monotonic_ns()
    }

    // The issuer is the sole waiter. Workers only sample the clock. Each wait
    // rearms the timer, including after cancellation by an earlier completion.
    async fn wait_until_ns(&self, deadline: u64) -> std::io::Result<()> {
        use rustix::time::{timerfd_settime, Itimerspec, TimerfdTimerFlags, Timespec};
        if self.now_ns() >= deadline {
            return Ok(());
        }
        timerfd_settime(
            self.0.get_ref(),
            TimerfdTimerFlags::ABSTIME,
            &Itimerspec {
                it_interval: Timespec::default(),
                it_value: Timespec {
                    tv_sec: (deadline / SECOND) as _,
                    tv_nsec: (deadline % SECOND) as _,
                },
            },
        )?;
        loop {
            let mut ready = self.0.readable().await?;
            let result = ready.try_io(|fd| {
                let mut expirations = [0; 8];
                rustix::io::read(fd.get_ref(), &mut expirations).map_err(std::io::Error::from)
            });
            match result {
                Ok(Ok(8)) if self.now_ns() >= deadline => return Ok(()),
                Ok(Ok(8)) | Err(_) => continue,
                Ok(Err(error)) if error.kind() == std::io::ErrorKind::Interrupted => continue,
                Ok(Err(error)) => return Err(error),
                Ok(Ok(_)) => return Err(std::io::ErrorKind::UnexpectedEof.into()),
            }
        }
    }
}

#[derive(Clone, Copy, Debug, Serialize)]
pub(super) struct Rate {
    pub(super) numerator: u64,
    pub(super) denominator: u64,
}

impl Rate {
    // Round k * period to the nearest ns, ties up, always from the phase origin.
    fn offset(self, ordinal: u64) -> u64 {
        let scaled = u128::from(ordinal) * u128::from(SECOND) * u128::from(self.denominator);
        let divisor = u128::from(self.numerator);
        let rounded = scaled / divisor + u128::from(2 * (scaled % divisor) >= divisor);
        rounded.try_into().unwrap_or(u64::MAX)
    }

    fn count(self) -> Result<u64, &'static str> {
        if self.numerator == 0 || self.denominator == 0 {
            return Err("invalid_rate");
        }
        let span_scaled = u128::from(WINDOW) * u128::from(self.numerator);
        let period_scaled = u128::from(SECOND) * u128::from(self.denominator);
        if span_scaled.div_ceil(period_scaled) > u128::from(MAX_SLOTS)
            || self.offset(MAX_SLOTS) < WINDOW
        {
            return Err("attempt_limit");
        }
        // The rounded grid can have one fewer slot than the nominal ceiling.
        let (mut low, mut high) = (0, MAX_SLOTS);
        while low < high {
            let middle = (low + high) / 2;
            if self.offset(middle) < WINDOW {
                low = middle + 1;
            } else {
                high = middle;
            }
        }
        Ok(low)
    }
}

pub(super) struct Config {
    pub(super) key: &'static str,
    pub(super) rate: Option<Rate>,
    pub(super) ladder_origin_ns: u64,
    pub(super) drain_timeout_ns: u64,
    // An externally registered absolute CLOCK_MONOTONIC horizon.
    pub(super) phase_deadline_ns: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum StopReason {
    ExternalStop,
    ReleaseMissed,
    ActiveLimit,
    AttemptLimit,
    DrainTimeout,
    WorkerFailed,
    ClockWaitError,
    InvalidRoute,
    InvalidClock,
    ReadRefusal,
    Timeout,
    ConnectionError,
    WrongValue,
    MissingValue,
    SampleCount,
}

#[derive(Clone, Copy)]
struct FirstStop {
    reason: StopReason,
    at_ns: u64,
}

#[derive(Clone)]
pub(super) struct Stop {
    first: watch::Sender<Option<FirstStop>>,
    now_ns: Arc<dyn Fn() -> u64 + Send + Sync>,
}

impl Stop {
    #[cfg(target_os = "linux")]
    pub(super) fn new() -> Self {
        Self::with_monotonic(linux_monotonic_ns)
    }

    fn with_monotonic(now_ns: impl Fn() -> u64 + Send + Sync + 'static) -> Self {
        Self {
            first: watch::Sender::new(None),
            now_ns: Arc::new(now_ns),
        }
    }

    #[cfg(test)]
    fn with_clock(clock: impl Clock) -> Self {
        Self::with_monotonic(move || clock.now_ns())
    }

    pub(super) fn request(&self, reason: StopReason) {
        self.first.send_if_modified(|first| {
            if first.is_some() {
                return false;
            }
            *first = Some(FirstStop {
                reason,
                at_ns: (self.now_ns)(),
            });
            true
        });
    }

    fn reason(&self) -> Option<StopReason> {
        self.first.borrow().map(|event| event.reason)
    }

    fn admit_before(&self, deadline: u64) -> Option<u64> {
        self.before(deadline, std::convert::identity)
    }

    // Serialize the marker and synchronous callback handoff against the first stop.
    // The callback must return its future promptly and must not reenter Stop.
    fn before<T>(&self, deadline: u64, accepted: impl FnOnce(u64) -> T) -> Option<T> {
        let first = self.first.borrow();
        if first.is_some() {
            return None;
        }
        let now = (self.now_ns)();
        if now >= deadline {
            drop(first);
            self.request(StopReason::ReleaseMissed);
            return None;
        }
        let result = accepted(now);
        drop(first);
        Some(result)
    }
}

#[derive(Clone, Copy)]
pub(super) struct Route {
    pub(super) slot: usize,
    pub(super) owner_slot: usize,
    pub(super) connection_generation: u64,
}

pub(super) struct GetTarget {
    pub(super) route: Route,
    pub(super) key: Bytes,
    pub(super) expected: Bytes,
}

// This adapter is callable by OwnerGet with the existing connected clients and
// plan keys. It neither connects nor retries. The issuer samples immediately
// before invoking it and immediately after receiving its result.
pub(super) async fn sdk_get(
    client: &Hc2Client,
    key: Bytes,
    options: Option<RequestOptions>,
) -> Result<Option<Bytes>, ReplyError> {
    match client.get(key, options).await {
        Ok(value) => Ok(value.map(|value| value.value)),
        Err(error) if error.code() == ErrorCode::DeadlineExceeded => Err(ReplyError::Timeout),
        Err(error) if error.safe_detail() == "peer rejected HC/2 operation" => {
            Err(ReplyError::ReadRefusal)
        }
        Err(_) => Err(ReplyError::ConnectionError),
    }
}

#[derive(Clone, Copy)]
pub(super) enum ReplyError {
    ReadRefusal,
    Timeout,
    ConnectionError,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Outcome {
    Ok,
    ReadRefusal,
    Timeout,
    ConnectionError,
    WrongValue,
    MissingValue,
}

impl Outcome {
    fn check(result: Result<Option<Bytes>, ReplyError>, expected: Bytes) -> Self {
        match result {
            Ok(Some(value)) if value == expected => Self::Ok,
            Ok(Some(_)) => Self::WrongValue,
            Ok(None) => Self::MissingValue,
            Err(ReplyError::ReadRefusal) => Self::ReadRefusal,
            Err(ReplyError::Timeout) => Self::Timeout,
            Err(ReplyError::ConnectionError) => Self::ConnectionError,
        }
    }

    fn failure(self) -> Option<StopReason> {
        Some(match self {
            Self::Ok => return None,
            Self::ReadRefusal => StopReason::ReadRefusal,
            Self::Timeout => StopReason::Timeout,
            Self::ConnectionError => StopReason::ConnectionError,
            Self::WrongValue => StopReason::WrongValue,
            Self::MissingValue => StopReason::MissingValue,
        })
    }
}

#[derive(Debug, Serialize)]
struct Attempt {
    id: u64,
    scheduled_ns: u64,
    release_ns: u64,
    permit_ns: u64,
    sdk_start_ns: Option<u64>,
    #[serde(skip)]
    callback_ns: Option<u64>,
    reply_ns: Option<u64>,
    done_ns: Option<u64>,
    slot: usize,
    owner_slot: usize,
    connection_generation: u64,
    outcome: Option<Outcome>,
}

#[derive(Default, Debug, Serialize)]
struct Marks {
    warmup_start_ns: Option<u64>,
    scored_start_ns: Option<u64>,
    release_end_ns: Option<u64>,
    drain_end_ns: Option<u64>,
}

#[derive(Debug, Serialize)]
pub(super) struct PhaseExport {
    key: &'static str,
    rate: Option<Rate>,
    ladder_origin_ns: u64,
    windows: Marks,
    observed_windows: Marks,
    attempts: Vec<Attempt>,
    stop_reason: Option<StopReason>,
    first_stop_ns: Option<u64>,
    issued: u64,
    expected_count: u64,
}

struct Terminal {
    reply_ns: Option<u64>,
    done_ns: u64,
    outcome: Option<Outcome>,
}

#[derive(Default)]
struct Handoff {
    sdk_start: OnceLock<u64>,
    callback: OnceLock<u64>,
}

async fn run_get<C, Get, Response, Before, Ready>(
    clock: C,
    stop: Stop,
    release_end: u64,
    handoff: Arc<Handoff>,
    id: u64,
    target: GetTarget,
    get: Arc<Get>,
    before_callback: Arc<Before>,
) -> Terminal
where
    C: Clock,
    Get: Fn(u64, Route, Bytes) -> Response,
    Response: Future<Output = Result<Option<Bytes>, ReplyError>>,
    Before: Fn(u64) -> Ready,
    Ready: Future<Output = ()>,
{
    let response = async {
        stop.before(release_end, |start| handoff.sdk_start.set(start).unwrap())?;
        before_callback(id).await;
        stop.before(release_end, |called| {
            handoff.callback.set(called).unwrap();
            get(id, target.route, target.key)
        })
    }
    .await;
    let Some(response) = response else {
        return Terminal {
            reply_ns: None,
            done_ns: clock.now_ns(),
            outcome: None,
        };
    };
    let reply = response.await;
    let reply_ns = clock.now_ns();
    let outcome = Outcome::check(reply, target.expected);
    if let Some(reason) = outcome.failure() {
        stop.request(reason);
    }
    Terminal {
        reply_ns: Some(reply_ns),
        done_ns: clock.now_ns(),
        outcome: Some(outcome),
    }
}

type Joined = Result<(Id, Terminal), JoinError>;

struct Ledger {
    rows: Vec<Attempt>,
    active: HashMap<Id, (usize, Arc<Handoff>)>,
    terminal_order: Vec<usize>,
}

impl Ledger {
    fn new() -> Self {
        Self {
            rows: Vec::new(),
            active: HashMap::new(),
            terminal_order: Vec::new(),
        }
    }

    fn settle(&mut self, joined: Joined, stop: &Stop) -> Option<u64> {
        let task = match &joined {
            Ok((task, _)) => *task,
            Err(error) => error.id(),
        };
        let (ordinal, handoff) = self.active.remove(&task).expect("issued GET");
        let row = &mut self.rows[ordinal];
        row.sdk_start_ns = handoff.sdk_start.get().copied();
        row.callback_ns = handoff.callback.get().copied();
        match joined {
            Ok((_, terminal)) => {
                row.reply_ns = terminal.reply_ns;
                row.done_ns = Some(terminal.done_ns);
                row.outcome = terminal.outcome;
                self.terminal_order.push(ordinal);
                if let (Some(sdk), Some(callback), Some(reply)) =
                    (row.sdk_start_ns, row.callback_ns, row.reply_ns)
                {
                    if !(row.permit_ns <= sdk
                        && row.permit_ns < reply
                        && sdk <= callback
                        && callback <= reply
                        && reply <= terminal.done_ns)
                    {
                        stop.request(StopReason::InvalidClock);
                    }
                }
                (terminal.outcome == Some(Outcome::Ok)).then_some(terminal.done_ns)
            }
            Err(_) => {
                stop.request(StopReason::WorkerFailed);
                None
            }
        }
    }

    fn into_attempts(self) -> Vec<Attempt> {
        let mut rows: Vec<_> = self.rows.into_iter().map(Some).collect();
        let mut attempts: Vec<_> = self
            .terminal_order
            .into_iter()
            .map(|ordinal| rows[ordinal].take().expect("unique terminal"))
            .collect();
        attempts.extend(rows.into_iter().flatten());
        attempts
    }
}

enum Wake {
    Worker(Joined),
    Timer(std::io::Result<()>),
    Stop,
}

async fn wait<C: Clock>(
    clock: &C,
    deadline: u64,
    tasks: &mut JoinSet<Terminal>,
    stop_rx: &mut watch::Receiver<Option<FirstStop>>,
    watch_stop: bool,
) -> Wake {
    tokio::select! {
        biased;
        result = stop_rx.wait_for(Option::is_some), if watch_stop => {
            let _ = result;
            Wake::Stop
        }
        result = tasks.join_next_with_id(), if !tasks.is_empty() => {
            Wake::Worker(result.expect("active GET"))
        }
        result = clock.wait_until_ns(deadline) => Wake::Timer(result),
    }
}

/// Collect a phase or a stopped prefix. `target` follows the registered owner
/// order, keyed by ordinal. Each accepted target invokes `get` at most once.
pub(super) async fn issue_phase<C, Target, Get, Response>(
    clock: C,
    config: Config,
    stop: Stop,
    target: Target,
    get: Get,
) -> Result<PhaseExport, &'static str>
where
    C: Clock,
    Target: FnMut(u64) -> Option<GetTarget>,
    Get: Fn(u64, Route, Bytes) -> Response + Send + Sync + 'static,
    Response: Future<Output = Result<Option<Bytes>, ReplyError>> + Send + 'static,
{
    issue_phase_with_handoff(clock, config, stop, target, get, |_| async {}).await
}

async fn issue_phase_with_handoff<C, Target, Get, Response, Before, Ready>(
    clock: C,
    config: Config,
    stop: Stop,
    mut target: Target,
    get: Get,
    before_callback: Before,
) -> Result<PhaseExport, &'static str>
where
    C: Clock,
    Target: FnMut(u64) -> Option<GetTarget>,
    Get: Fn(u64, Route, Bytes) -> Response + Send + Sync + 'static,
    Response: Future<Output = Result<Option<Bytes>, ReplyError>> + Send + 'static,
    Before: Fn(u64) -> Ready + Send + Sync + 'static,
    Ready: Future<Output = ()> + Send + 'static,
{
    let (size, mode) = config.key.split_once('-').ok_or("invalid_key")?;
    let size = match size {
        "128" => 128,
        "4096" => 4096,
        _ => return Err("invalid_key"),
    };
    let mut expected_count = match (mode, config.rate) {
        ("inflight_1", None) => 1,
        ("util_50" | "util_80", Some(rate)) => rate.count()?,
        _ => return Err("invalid_rate"),
    };
    let start = clock.now_ns();
    let end = start.checked_add(WINDOW).ok_or("phase_horizon")?;
    let latest_drain = end
        .checked_add(config.drain_timeout_ns)
        .ok_or("phase_horizon")?;
    if config.drain_timeout_ns == 0
        || start < config.ladder_origin_ns
        || latest_drain >= config.phase_deadline_ns
    {
        return Err("phase_horizon");
    }
    let scored = start + WARMUP;
    let mut windows = Marks {
        warmup_start_ns: Some(start),
        ..Marks::default()
    };
    let mut observed = Marks {
        warmup_start_ns: Some(start),
        ..Marks::default()
    };
    let mut ledger = Ledger::new();
    let mut tasks = JoinSet::new();
    let mut stop_rx = stop.first.subscribe();
    let get = Arc::new(get);
    let before_callback = Arc::new(before_callback);
    let mut due = Some(start);
    let mut joined = None;
    let mut drain_deadline = None;
    let mut verified_drain = true;

    loop {
        while let Some(result) = joined.take().or_else(|| tasks.try_join_next_with_id()) {
            if let Some(done) = ledger.settle(result, &stop) {
                if config.rate.is_none() && done < end && stop.reason().is_none() {
                    due = Some(done);
                    expected_count += 1;
                }
            }
        }
        let now = clock.now_ns();
        let stopped = stop.reason().is_some();
        if !stopped && drain_deadline.is_none() {
            if now >= scored && windows.scored_start_ns.is_none() {
                windows.scored_start_ns = Some(scored);
                observed.scored_start_ns = Some(now);
            }
            if now >= end {
                windows.release_end_ns = Some(end);
                observed.release_end_ns = Some(now);
                drain_deadline = Some(latest_drain);
                if due.is_some_and(|due| due < end) {
                    stop.request(StopReason::ReleaseMissed);
                }
            }
        }
        if stopped && drain_deadline.is_none() {
            drain_deadline = Some(
                now.saturating_add(config.drain_timeout_ns)
                    .min(latest_drain),
            );
        }
        if let Some(deadline) = drain_deadline {
            if now > deadline || (now == deadline && !tasks.is_empty()) {
                stop.request(StopReason::DrainTimeout);
                verified_drain = false;
                break;
            }
            if tasks.is_empty() {
                break;
            }
        } else if let Some(planned) = due.filter(|&due| due <= now) {
            let id = ledger.rows.len() as u64;
            if id == MAX_SLOTS {
                stop.request(StopReason::AttemptLimit);
                continue;
            }
            let next_paced = config
                .rate
                .map(|rate| start.saturating_add(rate.offset(id + 1)));
            let accept_before = next_paced.unwrap_or(end).min(end);
            if now >= accept_before {
                stop.request(StopReason::ReleaseMissed);
                continue;
            }
            if tasks.len() >= MAX_ACTIVE {
                stop.request(StopReason::ActiveLimit);
                continue;
            }
            let Some(target) = target(id).filter(|target| {
                target.route.slot < 3
                    && target.route.slot == target.route.owner_slot
                    && target.route.connection_generation > 0
                    && target.expected.len() == size
            }) else {
                stop.request(StopReason::InvalidRoute);
                continue;
            };
            let Some(permit) = stop.admit_before(accept_before) else {
                continue;
            };
            ledger.rows.push(Attempt {
                id,
                scheduled_ns: planned,
                release_ns: now,
                permit_ns: permit,
                sdk_start_ns: None,
                callback_ns: None,
                reply_ns: None,
                done_ns: None,
                slot: target.route.slot,
                owner_slot: target.route.owner_slot,
                connection_generation: target.route.connection_generation,
                outcome: None,
            });
            let handoff = Arc::new(Handoff::default());
            let worker = tasks.spawn(run_get(
                clock.clone(),
                stop.clone(),
                end,
                handoff.clone(),
                id,
                target,
                get.clone(),
                before_callback.clone(),
            ));
            ledger.active.insert(worker.id(), (id as usize, handoff));
            due = next_paced;
            continue;
        }

        let deadline = drain_deadline.unwrap_or_else(|| {
            let boundary = if now < scored { scored } else { end };
            due.unwrap_or(boundary).min(boundary)
        });
        match wait(&clock, deadline, &mut tasks, &mut stop_rx, !stopped).await {
            Wake::Worker(result) => joined = Some(result),
            Wake::Timer(Ok(())) | Wake::Stop => {}
            Wake::Timer(Err(_)) => {
                stop.request(StopReason::ClockWaitError);
                verified_drain = false;
                break;
            }
        }
    }

    if !verified_drain {
        tasks.abort_all();
        while let Some(result) = tasks.join_next_with_id().await {
            ledger.settle(result, &stop);
        }
    }
    if verified_drain && ledger.rows.iter().all(|row| row.done_ns.is_some()) {
        let drained = clock.now_ns();
        windows.drain_end_ns = Some(drained);
        observed.drain_end_ns = Some(drained);
    }
    if stop.reason().is_none() {
        if ledger.rows.len() as u64 != expected_count {
            stop.request(StopReason::ReleaseMissed);
        }
        let successes = ledger
            .rows
            .iter()
            .filter(|row| row.outcome == Some(Outcome::Ok));
        let scored_count = successes
            .filter(|row| (scored..end).contains(&row.scheduled_ns))
            .count();
        if scored_count < MIN_SCORED || !ledger.rows.iter().any(|row| row.scheduled_ns < scored) {
            stop.request(StopReason::SampleCount);
        }
    }
    let first_stop = *stop.first.borrow();
    Ok(PhaseExport {
        key: config.key,
        rate: config.rate,
        ladder_origin_ns: config.ladder_origin_ns,
        windows,
        observed_windows: observed,
        issued: ledger.rows.len() as u64,
        expected_count,
        attempts: ledger.into_attempts(),
        stop_reason: first_stop.map(|event| event.reason),
        first_stop_ns: first_stop.map(|event| event.at_ns),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;
    use std::time::Duration;
    use tokio::sync::Notify;
    use tokio::time::{sleep_until, Instant};

    const ORIGIN: u64 = SECOND;
    const MS: u64 = 1_000_000;

    #[derive(Clone, Copy)]
    struct VirtualClock(Instant, u64);

    impl VirtualClock {
        fn new() -> Self {
            Self::at(ORIGIN)
        }

        fn at(origin: u64) -> Self {
            Self(Instant::now(), origin)
        }
    }

    impl Clock for VirtualClock {
        fn now_ns(&self) -> u64 {
            self.1 + self.0.elapsed().as_nanos() as u64
        }

        async fn wait_until_ns(&self, deadline: u64) -> std::io::Result<()> {
            sleep_until(self.0 + Duration::from_nanos(deadline - self.1)).await;
            Ok(())
        }
    }

    fn config(key: &'static str, rate: Option<Rate>) -> Config {
        Config {
            key,
            rate,
            ladder_origin_ns: ORIGIN,
            drain_timeout_ns: 20 * MS,
            phase_deadline_ns: ORIGIN + WINDOW + SECOND,
        }
    }

    const PACED: Rate = Rate {
        numerator: 500,
        denominator: 1,
    };

    fn fixtures(size: usize) -> impl FnMut(u64) -> Option<GetTarget> {
        let expected = Bytes::from(vec![42; size]);
        move |id| {
            let slot = (id % 3) as usize;
            Some(GetTarget {
                route: Route {
                    slot,
                    owner_slot: slot,
                    connection_generation: [11, 22, 33][slot],
                },
                key: expected.clone(),
                expected: expected.clone(),
            })
        }
    }

    fn write_export(path: impl AsRef<std::path::Path>, value: &impl Serialize) {
        use std::io::Write;

        let mut file = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(path)
            .unwrap();
        let mut writer = std::io::BufWriter::new(&mut file);
        serde_json::to_writer(&mut writer, value).unwrap();
        writer.flush().unwrap();
        drop(writer);
        file.sync_all().unwrap();
    }

    fn write_raw_export(path: impl AsRef<std::path::Path>, bytes: &[u8]) {
        use std::io::Write;

        let mut file = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(path)
            .unwrap();
        file.write_all(bytes).unwrap();
        file.sync_all().unwrap();
    }

    #[derive(Debug, PartialEq, Eq, Serialize)]
    struct CallbackEntry {
        id: u64,
        at_ns: u64,
    }

    #[derive(Serialize)]
    struct CallbackRow {
        id: u64,
        callback_ns: Option<u64>,
        disposition: &'static str,
    }

    #[derive(Serialize)]
    struct CallbackEvidence {
        rows: Vec<CallbackRow>,
        observed_entries: Vec<CallbackEntry>,
    }

    fn callback_evidence(export: &PhaseExport, entries: Vec<CallbackEntry>) -> CallbackEvidence {
        let mut by_id = HashMap::new();
        for entry in &entries {
            assert!(
                by_id.insert(entry.id, entry.at_ns).is_none(),
                "callback retried"
            );
        }
        let mut rows: Vec<_> = export.attempts.iter().collect();
        rows.sort_by_key(|row| row.id);
        assert_eq!(rows.len() as u64, export.issued);
        let rows = rows
            .into_iter()
            .enumerate()
            .map(|(i, row)| {
                assert_eq!(row.id, i as u64);
                assert!(row.scheduled_ns <= row.release_ns && row.release_ns <= row.permit_ns);
                assert_eq!(row.callback_ns, by_id.remove(&row.id));
                if let Some(first) = export.first_stop_ns {
                    assert!(row.permit_ns <= first);
                    assert!(row.sdk_start_ns.is_none_or(|sdk| sdk <= first));
                    assert!(row.callback_ns.is_none_or(|called| called <= first));
                }
                if let Some(sdk) = row.sdk_start_ns {
                    assert!(row.permit_ns <= sdk);
                    assert!(row.callback_ns.is_none_or(|called| sdk <= called));
                }
                let disposition = match (row.reply_ns, row.done_ns, row.outcome) {
                    (Some(reply), Some(done), Some(_)) => {
                        assert!(row.callback_ns.unwrap() <= reply && reply <= done);
                        "replied"
                    }
                    (None, Some(done), None) => {
                        assert!(export.first_stop_ns.is_some_and(|first| first <= done));
                        assert!(row.callback_ns.is_none());
                        if row.sdk_start_ns.is_some() {
                            "cancelled_before_callback"
                        } else {
                            "cancelled_before_sdk"
                        }
                    }
                    (None, None, None) => {
                        assert!(export.stop_reason.is_some());
                        assert!(export.windows.drain_end_ns.is_none());
                        "unresolved"
                    }
                    _ => panic!("inconsistent terminal evidence for {}", row.id),
                };
                CallbackRow {
                    id: row.id,
                    callback_ns: row.callback_ns,
                    disposition,
                }
            })
            .collect();
        assert!(by_id.is_empty(), "callback without an admitted ID");
        CallbackEvidence {
            rows,
            observed_entries: entries,
        }
    }

    async fn successful(clock: VirtualClock, paced: bool) -> PhaseExport {
        let (key, rate, size) = if paced {
            ("4096-util_50", Some(PACED), 4096)
        } else {
            ("128-inflight_1", None, 128)
        };
        let export = issue_phase(
            clock,
            config(key, rate),
            Stop::with_clock(clock),
            fixtures(size),
            move |id, _, value| async move {
                let now = clock.now_ns();
                let delay = if (paced && id == 10) || now >= ORIGIN + WINDOW - 3 * MS {
                    5 * MS
                } else if paced {
                    MS
                } else {
                    2 * MS
                };
                clock.wait_until_ns(now + delay).await.unwrap();
                Ok(Some(value))
            },
        )
        .await
        .unwrap();
        assert_eq!(export.stop_reason, None);
        assert_eq!(export.first_stop_ns, None);
        assert_eq!(export.issued, export.expected_count);
        assert_eq!(export.windows.scored_start_ns, Some(ORIGIN + WARMUP));
        assert_eq!(export.windows.release_end_ns, Some(ORIGIN + WINDOW));
        assert!(export.windows.drain_end_ns > export.windows.release_end_ns);
        let mut rows: Vec<_> = export.attempts.iter().collect();
        rows.sort_by_key(|row| row.id);
        let mut previous_done = ORIGIN;
        let mut scored = 0;
        for (index, row) in rows.iter().enumerate() {
            assert_eq!(row.id, index as u64);
            assert_eq!(
                row.scheduled_ns,
                rate.map_or(previous_done, |rate| ORIGIN + rate.offset(row.id))
            );
            assert!(row.scheduled_ns <= row.release_ns && row.release_ns <= row.permit_ns);
            assert!(row.sdk_start_ns.unwrap() < ORIGIN + WINDOW);
            assert_eq!(row.outcome, Some(Outcome::Ok));
            previous_done = row.done_ns.unwrap();
            scored += usize::from(row.scheduled_ns >= ORIGIN + WARMUP);
        }
        assert!(scored >= MIN_SCORED);
        if paced {
            assert_eq!(scored, 15_000);
            assert_eq!(rows[999].scheduled_ns, ORIGIN + WARMUP - 2 * MS);
            assert_eq!(rows[1000].scheduled_ns, ORIGIN + WARMUP);
            assert_eq!(rows.last().unwrap().scheduled_ns, ORIGIN + WINDOW - 2 * MS);
            assert!(export
                .attempts
                .windows(2)
                .any(|pair| pair[0].id > pair[1].id));
        } else {
            assert!(previous_done >= ORIGIN + WINDOW);
        }
        assert!(rows.last().unwrap().reply_ns.unwrap() > ORIGIN + WINDOW);
        export
    }

    async fn stopped(clock: VirtualClock, error: bool) -> PhaseExport {
        let stop = Stop::with_clock(clock);
        let stop_from_controller = stop.clone();
        let controller = tokio::spawn(async move {
            if !error {
                clock.wait_until_ns(ORIGIN + MS).await.unwrap();
                stop_from_controller.request(StopReason::ExternalStop);
            }
        });
        let export = issue_phase(
            clock,
            config("128-util_80", Some(PACED)),
            stop,
            fixtures(128),
            move |id, _, value| async move {
                let delay = if id == 0 { 7 * MS } else { MS };
                clock.wait_until_ns(clock.now_ns() + delay).await.unwrap();
                if id == 1 {
                    Err(ReplyError::ReadRefusal)
                } else {
                    Ok(Some(value))
                }
            },
        )
        .await
        .unwrap();
        controller.await.unwrap();
        assert_eq!(
            export.stop_reason,
            Some(if error {
                StopReason::ReadRefusal
            } else {
                StopReason::ExternalStop
            })
        );
        assert_eq!(export.issued, if error { 2 } else { 1 });
        let first = ORIGIN + if error { 3 * MS } else { MS };
        assert_eq!(export.first_stop_ns, Some(first));
        assert!(export
            .attempts
            .iter()
            .all(|row| row.permit_ns <= first && row.sdk_start_ns.is_some_and(|sdk| sdk <= first)));
        assert!(export.attempts.last().unwrap().done_ns.unwrap() > first);
        assert!(export.expected_count > export.issued);
        assert_eq!(export.attempts.last().unwrap().id, 0);
        assert_eq!(export.attempts.last().unwrap().outcome, Some(Outcome::Ok));
        assert_eq!(export.windows.release_end_ns, None);
        assert!(export.windows.drain_end_ns.is_some());
        export
    }

    async fn no_terminal(clock: VirtualClock) -> PhaseExport {
        let export = issue_phase(
            clock,
            config("128-inflight_1", None),
            Stop::with_clock(clock),
            fixtures(128),
            |_, _, _| std::future::pending(),
        )
        .await
        .unwrap();
        assert_eq!(export.stop_reason, Some(StopReason::DrainTimeout));
        assert_eq!(export.first_stop_ns, Some(ORIGIN + WINDOW + 20 * MS));
        assert_eq!(export.issued, 1);
        assert_eq!(export.expected_count, 1);
        assert!(export.attempts[0].sdk_start_ns.is_some());
        assert_eq!(export.attempts[0].reply_ns, None);
        assert_eq!(export.attempts[0].done_ns, None);
        assert_eq!(export.windows.drain_end_ns, None);
        export
    }

    #[tokio::test(start_paused = true)]
    async fn od7_phase217_virtual_exports() {
        let c1 = successful(VirtualClock::new(), false).await;
        let r8 = successful(VirtualClock::new(), true).await;
        let refusal = stopped(VirtualClock::new(), true).await;
        let external_stop = stopped(VirtualClock::new(), false).await;
        let missing_terminal = no_terminal(VirtualClock::new()).await;
        if let Some(path) = std::env::var_os("HYDRACACHE_OD7_PHASE217_VIRTUAL_EXPORT") {
            write_export(
                path,
                &serde_json::json!({
                    "c1": c1,
                    "r8": r8,
                    "refusal": refusal,
                    "external_stop": external_stop,
                    "missing_terminal": missing_terminal
                }),
            );
        }
    }

    #[derive(Clone, Copy, PartialEq, Eq)]
    enum StopPoint {
        BeforePermit,
        AfterMarker,
        InCallback,
    }

    async fn handoff_case(point: StopPoint, release: bool) -> serde_json::Value {
        use std::sync::atomic::{AtomicUsize, Ordering};

        struct CountDrop(Arc<AtomicUsize>);
        impl Drop for CountDrop {
            fn drop(&mut self) {
                self.0.fetch_add(1, Ordering::Relaxed);
            }
        }

        let clock = VirtualClock::new();
        let stop = Stop::with_clock(clock);
        let reached = Arc::new(Notify::new());
        let resume = Arc::new(Notify::new());
        let entries = Arc::new(Mutex::new(Vec::new()));
        let drops = Arc::new(AtomicUsize::new(0));
        let mut routes = fixtures(128);
        let controller = async {
            if point != StopPoint::BeforePermit {
                reached.notified().await;
                clock.wait_until_ns(ORIGIN + MS).await.unwrap();
                stop.request(StopReason::ExternalStop);
                if release {
                    clock.wait_until_ns(ORIGIN + 2 * MS).await.unwrap();
                    resume.notify_one();
                }
            }
        };
        let issuer = issue_phase_with_handoff(
            clock,
            config("128-util_80", Some(PACED)),
            stop.clone(),
            |id| {
                assert_eq!(id, 0, "no new release after the stop");
                if point == StopPoint::BeforePermit {
                    stop.request(StopReason::ExternalStop);
                }
                routes(id)
            },
            {
                let reached = reached.clone();
                let resume = resume.clone();
                let entries = entries.clone();
                let drops = drops.clone();
                move |id, _, value| {
                    assert!(point == StopPoint::InCallback, "unexpected callback");
                    entries.lock().unwrap().push(CallbackEntry {
                        id,
                        at_ns: clock.now_ns(),
                    });
                    reached.notify_one();
                    let resume = resume.clone();
                    let drop_guard = CountDrop(drops.clone());
                    async move {
                        let _drop_guard = drop_guard;
                        resume.notified().await;
                        Ok(Some(value))
                    }
                }
            },
            {
                let reached = reached.clone();
                let resume = resume.clone();
                move |id| {
                    let reached = reached.clone();
                    let resume = resume.clone();
                    async move {
                        assert_eq!(id, 0);
                        if point == StopPoint::AfterMarker {
                            reached.notify_one();
                            resume.notified().await;
                        }
                    }
                }
            },
        );
        let (export, ()) = tokio::time::timeout(Duration::from_secs(33), async {
            tokio::join!(issuer, controller)
        })
        .await
        .expect("handoff and drain complete within the test horizon");
        let export = export.unwrap();
        let evidence = callback_evidence(&export, std::mem::take(&mut *entries.lock().unwrap()));
        let called = usize::from(point == StopPoint::InCallback);
        let admitted = u64::from(point != StopPoint::BeforePermit);
        assert_eq!(export.stop_reason, Some(StopReason::ExternalStop));
        assert_eq!(export.first_stop_ns, Some(ORIGIN + admitted * MS));
        assert_eq!(export.issued, admitted);
        assert_eq!(export.expected_count, 16_000);
        assert_eq!(evidence.observed_entries.len(), called);
        assert_eq!(
            drops.load(Ordering::Relaxed),
            called,
            "callback future must be dropped"
        );
        assert_eq!(export.windows.drain_end_ns.is_some(), release);
        if admitted != 0 {
            let row = &export.attempts[0];
            assert_eq!(row.sdk_start_ns, Some(ORIGIN));
            assert_eq!(row.callback_ns, (called != 0).then_some(ORIGIN));
            assert_eq!(
                row.reply_ns,
                (called != 0 && release).then_some(ORIGIN + 2 * MS)
            );
            assert_eq!(row.done_ns, release.then_some(ORIGIN + 2 * MS));
            assert_eq!(row.outcome, (called != 0 && release).then_some(Outcome::Ok));
        }
        let settled = export
            .attempts
            .iter()
            .filter(|row| row.done_ns.is_some())
            .count();
        println!(
            "{} {}: issued={admitted} callbacks={called} settled={settled} unresolved={}",
            match point {
                StopPoint::BeforePermit => "before_permit",
                StopPoint::AfterMarker => "after_marker",
                StopPoint::InCallback => "in_callback",
            },
            if release { "drained" } else { "timed_out" },
            admitted as usize - settled,
        );
        serde_json::json!({"phase": export, "callback_evidence": evidence})
    }

    #[tokio::test(start_paused = true)]
    async fn od7_phase217_stop_at_callback_handoff() {
        let before_permit = handoff_case(StopPoint::BeforePermit, true).await;
        let after_marker = handoff_case(StopPoint::AfterMarker, true).await;
        let after_marker_unresolved = handoff_case(StopPoint::AfterMarker, false).await;
        let in_callback = handoff_case(StopPoint::InCallback, true).await;
        let in_callback_unresolved = handoff_case(StopPoint::InCallback, false).await;
        if let Some(path) = std::env::var_os("HYDRACACHE_OD7_PHASE218_HANDOFF_EXPORT") {
            write_export(
                path,
                &serde_json::json!({
                    "before_permit": before_permit,
                    "after_marker": after_marker,
                    "after_marker_unresolved": after_marker_unresolved,
                    "in_callback": in_callback,
                    "in_callback_unresolved": in_callback_unresolved,
                }),
            );
        }
    }

    #[cfg(all(
        target_os = "linux",
        feature = "od7-r9",
        not(feature = "od7-read-trace")
    ))]
    #[tokio::test(start_paused = true)]
    async fn od7_phase217_recorded_owner_export() {
        use crate::imap_od7::p1::{recorded_owner_cycle, Prepared};

        async fn window(
            plan: &Prepared,
            start: u64,
            paced: bool,
        ) -> (PhaseExport, CallbackEvidence) {
            let clock = VirtualClock::at(start);
            let (key, rate) = if paced {
                ("4096-util_50", Some(PACED))
            } else {
                ("128-inflight_1", None)
            };
            let mut cfg = config(key, rate);
            cfg.ladder_origin_ns = 8 * SECOND;
            cfg.phase_deadline_ns = start + WINDOW + SECOND;
            let values: HashMap<_, _> = plan
                .preload()
                .1
                .iter()
                .map(|row| (row.key.clone(), (row.route.slot, row.expected.clone())))
                .collect();
            let keys: Vec<_> = plan.preload().1.iter().map(|row| row.key.clone()).collect();
            assert_eq!(values.len(), keys.len());
            let entries = Arc::new(Mutex::new(Vec::new()));
            let observed = entries.clone();
            let phase = issue_phase(
                clock,
                cfg,
                Stop::with_clock(clock),
                |id| plan.target(id),
                move |id, route, key| {
                    let now = clock.now_ns();
                    observed
                        .lock()
                        .unwrap()
                        .push(CallbackEntry { id, at_ns: now });
                    assert_eq!(key, keys[id as usize % keys.len()]);
                    let (owner, value) = &values[&key];
                    assert_eq!(route.slot, *owner);
                    let value = value.clone();
                    async move {
                        let delay = if (paced && id == 10) || now >= start + WINDOW - 3 * MS {
                            5 * MS
                        } else if paced {
                            MS
                        } else {
                            2 * MS
                        };
                        clock.wait_until_ns(now + delay).await.unwrap();
                        Ok(Some(value))
                    }
                },
            )
            .await
            .unwrap();
            assert_eq!(phase.windows.warmup_start_ns, Some(start));
            assert_eq!(phase.issued, 16_000);
            assert_eq!(phase.stop_reason, None);
            assert_eq!(phase.issued, phase.expected_count);
            for attempt in &phase.attempts {
                let expected = plan.target(attempt.id).unwrap();
                assert_eq!(attempt.slot, expected.route.slot);
                assert_eq!(attempt.owner_slot, expected.route.owner_slot);
                assert_eq!(
                    attempt.connection_generation,
                    expected.route.connection_generation
                );
                assert_eq!(attempt.outcome, Some(Outcome::Ok));
            }
            let evidence = callback_evidence(&phase, std::mem::take(&mut *entries.lock().unwrap()));
            assert_eq!(evidence.observed_entries.len(), phase.issued as usize);
            (phase, evidence)
        }

        let Some(path) = std::env::var_os("HYDRACACHE_OD7_PHASE218_OWNER_EXPORT") else {
            return;
        };
        let primary: Vec<usize> = std::env::var("HYDRACACHE_OD7_PHASE218_OWNER_SLOTS")
            .expect("recorded §215 owner slots")
            .bytes()
            .map(|slot| match slot {
                b'0'..=b'2' => (slot - b'0') as usize,
                _ => panic!("invalid owner slot"),
            })
            .collect();
        let generations = [75_001, 75_002, 75_003];
        let (small, small_plan) = recorded_owner_cycle(primary.clone(), 128, generations).unwrap();
        let (large, large_plan) = recorded_owner_cycle(primary.clone(), 4096, generations).unwrap();
        let (c1_a, a_evidence) = window(&small, 200 * SECOND, false).await;
        let (c1_b, b_evidence) = window(&small, 234 * SECOND, false).await;
        let (r8, r8_evidence) = window(&large, 268 * SECOND, true).await;
        let path = std::path::PathBuf::from(path);
        write_raw_export(path.with_extension("plan-128.json"), &small_plan.raw_plan);
        write_raw_export(path.with_extension("plan-4096.json"), &large_plan.raw_plan);
        write_export(
            path,
            &serde_json::json!({
                "seed": 75_007,
                "owner_slots": primary,
                "generations": generations,
                "plans": {"128": small_plan.replay, "4096": large_plan.replay},
                "phases": {"c1_a": c1_a, "c1_b": c1_b, "r8": r8},
                "callback_evidence": {"c1_a": a_evidence, "c1_b": b_evidence, "r8": r8_evidence},
            }),
        );
    }

    #[tokio::test(start_paused = true)]
    async fn od7_phase217_rejects_an_overdue_absolute_slot() {
        #[derive(Clone, Copy)]
        struct LateClock(VirtualClock);

        impl Clock for LateClock {
            fn now_ns(&self) -> u64 {
                self.0.now_ns()
            }

            async fn wait_until_ns(&self, due: u64) -> std::io::Result<()> {
                let wake = if due == ORIGIN + 2 * MS {
                    ORIGIN + 4 * MS
                } else {
                    due
                };
                self.0.wait_until_ns(wake).await
            }
        }

        let clock = VirtualClock::new();
        let export = issue_phase(
            LateClock(clock),
            config("128-util_80", Some(PACED)),
            Stop::with_clock(clock),
            fixtures(128),
            move |_, _, value| async move {
                clock.wait_until_ns(clock.now_ns() + MS).await.unwrap();
                Ok(Some(value))
            },
        )
        .await
        .unwrap();
        assert_eq!(export.stop_reason, Some(StopReason::ReleaseMissed));
        assert_eq!(export.first_stop_ns, Some(ORIGIN + 4 * MS));
        assert_eq!(export.issued, 1);
        assert_eq!(export.expected_count, 16_000);
        assert!(export.windows.drain_end_ns.is_some());
    }

    #[tokio::test(start_paused = true)]
    async fn od7_phase217_retains_every_admitted_id_at_the_active_limit() {
        let clock = VirtualClock::new();
        let export = issue_phase(
            clock,
            config("128-util_80", Some(PACED)),
            Stop::with_clock(clock),
            fixtures(128),
            |_, _, _| std::future::pending(),
        )
        .await
        .unwrap();
        assert_eq!(export.stop_reason, Some(StopReason::ActiveLimit));
        assert_eq!(
            export.first_stop_ns,
            Some(ORIGIN + MAX_ACTIVE as u64 * 2 * MS)
        );
        assert_eq!(export.issued, MAX_ACTIVE as u64);
        assert_eq!(export.attempts.len(), MAX_ACTIVE);
        assert_eq!(export.windows.drain_end_ns, None);
        for (ordinal, row) in export.attempts.iter().enumerate() {
            assert_eq!(row.id, ordinal as u64);
            assert!(row.sdk_start_ns.is_some());
            assert_eq!(row.done_ns, None);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn od7_phase217_external_stop_during_target_selection_vetoes_permit() {
        let clock = VirtualClock::new();
        let stop = Stop::with_clock(clock);
        let stop_from_controller = stop.clone();
        let mut routes = fixtures(128);
        let export = issue_phase(
            clock,
            config("128-inflight_1", None),
            stop,
            |id| {
                stop_from_controller.request(StopReason::ExternalStop);
                routes(id)
            },
            |_, _, _| async { panic!("GET after the first stop") },
        )
        .await
        .unwrap();
        assert_eq!(export.stop_reason, Some(StopReason::ExternalStop));
        assert_eq!(export.first_stop_ns, Some(ORIGIN));
        assert_eq!(export.issued, 0);
        assert!(export.attempts.is_empty());
    }

    #[tokio::test(start_paused = true)]
    async fn od7_phase217_stop_vetoes_sdk_start_for_an_existing_permit() {
        let clock = VirtualClock::new();
        let stop = Stop::with_clock(clock);
        let deadline = ORIGIN + WINDOW;
        assert_eq!(stop.admit_before(deadline), Some(ORIGIN));
        clock.wait_until_ns(ORIGIN + MS).await.unwrap();
        stop.request(StopReason::ExternalStop);
        let handoff = Arc::new(Handoff::default());
        let target = fixtures(128)(0).unwrap();
        let terminal = run_get(
            clock,
            stop.clone(),
            deadline,
            handoff.clone(),
            0,
            target,
            Arc::new(|_, _, _| async { panic!("SDK after the first stop") }),
            Arc::new(|_| async {}),
        )
        .await;
        assert!(handoff.sdk_start.get().is_none());
        assert!(handoff.callback.get().is_none());
        assert_eq!(terminal.outcome, None);
        clock.wait_until_ns(ORIGIN + 2 * MS).await.unwrap();
        stop.request(StopReason::WorkerFailed);
        let first = stop.first.borrow().unwrap();
        assert_eq!(first.reason, StopReason::ExternalStop);
        assert_eq!(first.at_ns, ORIGIN + MS);
    }

    #[test]
    fn od7_phase217_first_stop_serializes_with_a_concurrent_admission() {
        use std::sync::atomic::{AtomicU64, Ordering};
        use std::sync::Barrier;

        for _ in 0..32 {
            let ticks = AtomicU64::new(ORIGIN);
            let stop = Stop::with_monotonic(move || ticks.fetch_add(1, Ordering::Relaxed));
            let together = Barrier::new(2);
            std::thread::scope(|scope| {
                let admission = scope.spawn(|| {
                    together.wait();
                    stop.admit_before(ORIGIN + WINDOW)
                });
                together.wait();
                stop.request(StopReason::ExternalStop);
                let first = stop.first.borrow().unwrap();
                if let Some(admitted_ns) = admission.join().unwrap() {
                    assert!(admitted_ns < first.at_ns);
                }
                assert_eq!(stop.admit_before(ORIGIN + WINDOW), None);
            });
        }
    }

    #[test]
    fn od7_phase217_absolute_rounding_and_plan_limit() {
        let rate = Rate {
            numerator: 512,
            denominator: 1,
        };
        assert_eq!(rate.offset(1), 1_953_125);
        assert_eq!(rate.count(), Ok(16_384));
        let half_ns = Rate {
            numerator: 1024,
            denominator: 1,
        };
        assert_eq!(half_ns.offset(4), 3_906_250);
        assert_eq!(half_ns.offset(2), 1_953_125);
        assert_eq!(half_ns.offset(1), 976_563);
        assert_eq!(
            Rate {
                numerator: 3125,
                denominator: 1,
            }
            .count(),
            Ok(MAX_SLOTS)
        );
        assert_eq!(
            Rate {
                numerator: 3_125_001,
                denominator: 1000,
            }
            .count(),
            Err("attempt_limit")
        );
    }
}
