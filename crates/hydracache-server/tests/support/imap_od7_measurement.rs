use std::collections::HashMap;
use std::future::Future;
use std::time::Duration;

use hydracache_client_hc2::{ClientError, ErrorCode, RetryAdvice};
use serde::Serialize;
use tokio::task::{Id, JoinError, JoinSet};
use tokio::time::Instant;

#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
use super::ax42_timer::{AbsolutePacer, Clock, Ticket};

pub(super) fn ns(duration: Duration) -> u64 {
    duration.as_nanos().try_into().expect("OD-7 clock overflow")
}

#[derive(Debug, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub(super) enum Issue {
    PoolExhausted,
    InvalidInput,
    MissingValue,
    WrongValue,
    NotApplied,
    InFlightLimit {
        limit: usize,
    },
    WorkerLost {
        cancelled: bool,
    },
    MissingObservation,
    PredecessorFailed {
        id: usize,
    },
    PredecessorTimeout {
        id: usize,
    },
    BatchEvidence {
        item: usize,
    },
    Sdk {
        code: String,
        retry: String,
        detail: &'static str,
        peer_refused: bool,
        connection_lost: bool,
        mutation_outcome_unproven: bool,
    },
}

impl Issue {
    pub(super) fn sdk(error: ClientError, mutation: bool) -> Self {
        // The SDK exposes one error type for peer replies and local failures.
        // Preserve the evidence it provides and leave write application unproven.
        let detail = error.safe_detail();
        let peer_refused = detail == "peer rejected HC/2 operation";
        Self::Sdk {
            code: format!("{:?}", error.code()),
            retry: format!("{:?}", error.retry_advice()),
            detail,
            peer_refused,
            connection_lost: !peer_refused
                && (error.code() == ErrorCode::SessionLost
                    || error.retry_advice() == RetryAdvice::ReconnectIdempotent),
            mutation_outcome_unproven: mutation,
        }
    }

    pub(super) fn read_refusal(&self) -> bool {
        matches!(
            self,
            Self::Sdk {
                peer_refused: true,
                mutation_outcome_unproven: false,
                ..
            }
        )
    }
}

#[derive(Debug, Default, Serialize)]
pub(super) struct Rpc {
    pub(super) start_ns: Option<u64>,
    pub(super) reply_ns: Option<u64>,
    pub(super) issue: Option<Issue>,
}

#[derive(Debug, Serialize)]
pub(super) struct Attempt {
    pub(super) id: u64,
    pub(super) scheduled_ns: u64,
    pub(super) released_ns: u64,
    pub(super) permit_ns: Option<u64>,
    pub(super) worker_start_ns: Option<u64>,
    pub(super) owner_slot: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) endpoint_slot: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) mutation_method: Option<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) mutation_key_sha256: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) observed_value_sha256: Option<String>,
    pub(super) key_ready_ns: Option<u64>,
    pub(super) primary: Rpc,
    // At most one restoring PUT, owned by this attempt's id.
    pub(super) restore: Option<Rpc>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) batch_items: Option<Vec<super::planned::ItemEvidence>>,
    pub(super) key_return_ns: Option<u64>,
    pub(super) done_ns: Option<u64>,
    pub(super) issue: Option<Issue>,
}

impl Attempt {
    pub(super) fn released(id: u64, scheduled_ns: u64, released_ns: u64) -> Self {
        Self {
            id,
            scheduled_ns,
            released_ns,
            permit_ns: None,
            worker_start_ns: None,
            owner_slot: None,
            endpoint_slot: None,
            mutation_method: None,
            mutation_key_sha256: None,
            observed_value_sha256: None,
            key_ready_ns: None,
            primary: Rpc::default(),
            restore: None,
            batch_items: None,
            key_return_ns: None,
            done_ns: None,
            issue: None,
        }
    }

    pub(super) fn failure(&self) -> Option<&Issue> {
        self.issue
            .as_ref()
            .or(self.primary.issue.as_ref())
            .or(self.restore.as_ref().and_then(|rpc| rpc.issue.as_ref()))
    }

    pub(super) fn sample(&self) -> Option<u64> {
        if self.failure().is_some() {
            return None;
        }
        let sdk = self.primary.start_ns?;
        let reply = self.primary.reply_ns?;
        let done = self.done_ns?;
        (self.scheduled_ns <= sdk && sdk <= reply && reply <= done)
            .then(|| reply - self.scheduled_ns)
    }
}

#[derive(Debug, Serialize)]
pub(super) struct Phase {
    pub(super) planned: usize,
    pub(super) elapsed_ns: u64,
    pub(super) first_failure_id: Option<u64>,
    pub(super) attempts: Vec<Attempt>,
    pub(super) peak_active: usize,
}

impl Phase {
    fn record(&mut self, mut row: Attempt, completion: Completion) {
        if !completion.is_complete(&row) {
            if row.failure().is_none() {
                row.issue = Some(Issue::MissingObservation);
            }
            self.first_failure_id.get_or_insert(row.id);
        }
        self.attempts.push(row);
    }

    pub(super) fn samples(&self) -> Option<Vec<u64>> {
        if self.attempts.len() != self.planned || self.first_failure_id.is_some() {
            return None;
        }
        self.attempts.iter().map(Attempt::sample).collect()
    }

    pub(super) fn error(&self) -> String {
        let first = self
            .first_failure_id
            .and_then(|id| self.attempts.get(id as usize));
        format!(
            "first failed slot {:?}: {:?}; released {}/{}, admitted {}",
            self.first_failure_id,
            first.and_then(Attempt::failure),
            self.attempts.len(),
            self.planned,
            self.attempts
                .iter()
                .filter(|row| row.permit_ns.is_some())
                .count()
        )
    }
}

#[derive(Clone, Copy)]
pub(super) enum Completion {
    Rpc,
    Noop,
}

impl Completion {
    fn is_complete(self, row: &Attempt) -> bool {
        match self {
            Self::Rpc => row.sample().is_some(),
            Self::Noop => {
                let (Some(permit), Some(worker), Some(done)) =
                    (row.permit_ns, row.worker_start_ns, row.done_ns)
                else {
                    return false;
                };
                row.failure().is_none()
                    && row.scheduled_ns <= row.released_ns
                    && row.released_ns <= permit
                    && permit <= worker
                    && worker <= done
                    && row.primary.start_ns.is_none()
                    && row.primary.reply_ns.is_none()
                    && row.restore.is_none()
                    && row.batch_items.is_none()
            }
        }
    }
}

#[derive(Debug, Default, Serialize)]
pub(super) struct DispatchTrace {
    pub(super) releases: Vec<Release>,
    pub(super) reaps: Vec<Reap>,
    pub(super) window_end_ns: u64,
    pub(super) active_at_window_end: usize,
}

impl DispatchTrace {
    pub(super) fn with_capacity(planned: usize) -> Self {
        Self {
            releases: Vec::with_capacity(planned),
            reaps: Vec::with_capacity(planned),
            ..Self::default()
        }
    }

    fn sequence(&self) -> usize {
        self.releases.len() + self.reaps.len()
    }
}

#[derive(Debug, Serialize)]
pub(super) struct Release {
    pub(super) id: u64,
    pub(super) sequence: usize,
    pub(super) decision_ns: u64,
    pub(super) wake_kind: WakeKind,
    pub(super) wake_ns: Option<u64>,
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) producer_release_ns: Option<u64>,
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) ticket_receive_ns: Option<u64>,
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    #[serde(flatten, skip_serializing_if = "Option::is_none")]
    pub(super) ticket: Option<Ticket>,
}

#[derive(Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum WakeKind {
    Closed,
    Slept,
    AlreadyDue,
}

#[derive(Debug, Serialize)]
pub(super) struct Reap {
    pub(super) id: u64,
    pub(super) sequence: usize,
    pub(super) reaped_ns: u64,
}

#[derive(Clone, Copy)]
pub(super) enum Mode {
    Closed,
    Paced { rate: f64 },
}

pub(super) fn paced_offset(rate: f64, id: u64) -> Duration {
    Duration::from_secs_f64(id as f64 / rate)
}

impl Mode {
    fn scheduled(self, start: Instant, id: u64, previous_done: Option<u64>) -> Instant {
        match self {
            Self::Closed => {
                previous_done.map_or_else(Instant::now, |ns| start + Duration::from_nanos(ns))
            }
            Self::Paced { rate } => start + paced_offset(rate, id),
        }
    }
}

pub(super) async fn run_phase<F, Fut>(
    planned: usize,
    mode: Mode,
    limit: usize,
    operation: F,
) -> Phase
where
    F: Fn(Attempt, Instant) -> Fut,
    Fut: Future<Output = Attempt> + Send + 'static,
{
    run_phase_at(planned, mode, limit, Instant::now(), None, operation).await
}

pub(super) async fn run_phase_at<F, Fut>(
    planned: usize,
    mode: Mode,
    limit: usize,
    start: Instant,
    stop: Option<Instant>,
    operation: F,
) -> Phase
where
    F: Fn(Attempt, Instant) -> Fut,
    Fut: Future<Output = Attempt> + Send + 'static,
{
    run_phase_impl(
        PhaseCycle {
            planned,
            mode,
            limit,
            start,
            stop,
            receipts: None,
        },
        Completion::Rpc,
        None,
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        None,
        operation,
    )
    .await
}

pub(super) async fn run_phase_observed<F, Fut>(
    planned: usize,
    mode: Mode,
    limit: usize,
    start: Instant,
    completion: Completion,
    trace: &mut DispatchTrace,
    operation: F,
) -> Phase
where
    F: Fn(Attempt, Instant) -> Fut,
    Fut: Future<Output = Attempt> + Send + 'static,
{
    run_phase_impl(
        PhaseCycle {
            planned,
            mode,
            limit,
            start,
            stop: None,
            receipts: None,
        },
        completion,
        Some(trace),
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        None,
        operation,
    )
    .await
}

struct PhaseCycle<'a> {
    planned: usize,
    mode: Mode,
    limit: usize,
    start: Instant,
    stop: Option<Instant>,
    receipts: Option<&'a dyn AdmissionReceipts>,
}

#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
pub(super) struct PairObservation<'a> {
    pub clock: Clock,
    pub timer: Option<&'a mut AbsolutePacer>,
    pub stop: &'a std::sync::atomic::AtomicBool,
    pub at_window_end: &'a mut (dyn FnMut() + Send),
    pub stop_reason: &'a mut Option<&'static str>,
}

pub(super) trait AdmissionReceipts: Sync {
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    fn lost(&self) -> bool;
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    fn stop_before_admission(&self) -> Option<&'static str>;
    fn issued(&self, id: u64) -> bool;
    fn terminal(&self, row: &Attempt);
    fn closed(&self);
    fn drained(&self, active: usize);
}

#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
impl PairObservation<'_> {
    fn externally_stopped(&mut self, receipts: Option<&dyn AdmissionReceipts>) -> bool {
        if receipts.is_some_and(AdmissionReceipts::lost) {
            *self.stop_reason = Some("v2_receipt_lost");
            return true;
        }
        if self.stop.load(std::sync::atomic::Ordering::Relaxed) {
            *self.stop_reason = Some("external_disk_stop");
            return true;
        }
        false
    }
}

#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
pub(super) async fn run_pair_phase<F, Fut>(
    planned: usize,
    mode: Mode,
    limit: usize,
    completion: Completion,
    pair: PairObservation<'_>,
    trace: &mut DispatchTrace,
    operation: F,
) -> Phase
where
    F: Fn(Attempt, Instant) -> Fut,
    Fut: Future<Output = Attempt> + Send + 'static,
{
    run_pair_until(
        planned, mode, limit, completion, pair, trace, operation, None,
    )
    .await
}

#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
#[allow(clippy::too_many_arguments)]
pub(super) async fn run_pair_until<F, Fut>(
    planned: usize,
    mode: Mode,
    limit: usize,
    completion: Completion,
    pair: PairObservation<'_>,
    trace: &mut DispatchTrace,
    operation: F,
    stop: Option<Instant>,
) -> Phase
where
    F: Fn(Attempt, Instant) -> Fut,
    Fut: Future<Output = Attempt> + Send + 'static,
{
    run_pair_with_receipts(
        planned, mode, limit, completion, pair, trace, operation, stop, None,
    )
    .await
}

#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
#[allow(clippy::too_many_arguments)]
pub(super) async fn run_pair_with_receipts<F, Fut>(
    planned: usize,
    mode: Mode,
    limit: usize,
    completion: Completion,
    pair: PairObservation<'_>,
    trace: &mut DispatchTrace,
    operation: F,
    stop: Option<Instant>,
    receipts: Option<&dyn AdmissionReceipts>,
) -> Phase
where
    F: Fn(Attempt, Instant) -> Fut,
    Fut: Future<Output = Attempt> + Send + 'static,
{
    run_phase_impl(
        PhaseCycle {
            planned,
            mode,
            limit,
            start: pair.clock.start,
            stop,
            receipts,
        },
        completion,
        Some(trace),
        Some(pair),
        operation,
    )
    .await
}

async fn run_phase_impl<F, Fut>(
    cycle: PhaseCycle<'_>,
    completion: Completion,
    mut trace: Option<&mut DispatchTrace>,
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))] mut pair: Option<
        PairObservation<'_>,
    >,
    operation: F,
) -> Phase
where
    F: Fn(Attempt, Instant) -> Fut,
    Fut: Future<Output = Attempt> + Send + 'static,
{
    let PhaseCycle {
        planned,
        mode,
        limit,
        start,
        stop,
        receipts,
    } = cycle;
    assert!(planned > 0 && limit > 0);
    if let Mode::Paced { rate } = mode {
        assert!(rate.is_finite() && rate > 0.0);
    }
    let mut phase = Phase {
        planned,
        elapsed_ns: 0,
        first_failure_id: None,
        attempts: Vec::with_capacity(planned),
        peak_active: 0,
    };
    let mut tasks = JoinSet::new();
    let mut admitted = HashMap::new();
    let mut next = 0;
    while next < planned as u64 && phase.first_failure_id.is_none() {
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        if pair
            .as_mut()
            .is_some_and(|pair| pair.externally_stopped(receipts))
        {
            break;
        }
        if let Some(result) = tasks.try_join_next_with_id() {
            record_task(
                &mut phase,
                &mut admitted,
                result,
                completion,
                trace.as_deref_mut(),
                start,
                receipts,
            );
            continue;
        }
        if matches!(mode, Mode::Closed) && tasks.len() == limit {
            record_task(
                &mut phase,
                &mut admitted,
                tasks.join_next_with_id().await.unwrap(),
                completion,
                trace.as_deref_mut(),
                start,
                receipts,
            );
            continue;
        }
        let previous_done = (limit == 1)
            .then(|| phase.attempts.last().and_then(|row| row.done_ns))
            .flatten();
        let scheduled = mode.scheduled(start, next, previous_done);
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        let scheduled = if pair.is_some() && next == 0 && matches!(mode, Mode::Closed) {
            start
        } else {
            scheduled
        };
        if stop.is_some_and(|stop| scheduled >= stop) {
            break;
        }
        let decision = Instant::now();
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        let ticket = if let Some(pair) = pair.as_mut().filter(|pair| pair.timer.is_some()) {
            let result = tokio::select! {
                biased;
                Some(result) = tasks.join_next_with_id() => {
                    record_task(&mut phase, &mut admitted, result, completion, trace.as_deref_mut(), start, receipts);
                    continue;
                }
                ticket = pair.timer.as_mut().unwrap().receive() => ticket,
            };
            let Some(ticket) = result.filter(|ticket| ticket.id == next) else {
                *pair.stop_reason = Some("absolute_timer_ended_before_release");
                break;
            };
            Some((ticket, ns(start.elapsed()), pair.clock))
        } else {
            None
        };
        #[cfg(not(all(target_os = "linux", feature = "od7-read-trace")))]
        let has_ticket = false;
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        let has_ticket = ticket.is_some();
        let wake = if !has_ticket && scheduled > decision {
            tokio::select! {
                biased;
                Some(result) = tasks.join_next_with_id() => {
                    record_task(&mut phase, &mut admitted, result, completion, trace.as_deref_mut(), start, receipts);
                    continue;
                }
                () = tokio::time::sleep_until(scheduled) => trace.as_ref().map(|_| ns(start.elapsed()))
            }
        } else {
            None
        };
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        let wake = ticket.as_ref().map_or(wake, |(ticket, _, clock)| {
            ticket
                .wake_mono_ns
                .map(|time| Ticket::relative(*clock, time))
        });
        if stop.is_some_and(|stop| Instant::now() >= stop) {
            break;
        }
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        if pair
            .as_mut()
            .is_some_and(|pair| pair.externally_stopped(receipts))
        {
            break;
        }
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        if let Some(reason) = receipts.and_then(AdmissionReceipts::stop_before_admission) {
            if let Some(pair) = pair.as_mut() {
                *pair.stop_reason = Some(reason);
            }
            break;
        }
        let released = ns(start.elapsed());
        let mut row = Attempt::released(next, ns(scheduled - start), released);
        if let Some(trace) = trace.as_deref_mut() {
            let decision_ns = ns(decision.saturating_duration_since(start));
            #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
            let decision_ns = ticket.as_ref().map_or(decision_ns, |(ticket, _, clock)| {
                Ticket::relative(*clock, ticket.decision_mono_ns)
            });
            let wake_kind = match (mode, wake) {
                (_, Some(_)) => WakeKind::Slept,
                (Mode::Closed, None) => WakeKind::Closed,
                (Mode::Paced { .. }, None) => WakeKind::AlreadyDue,
            };
            let release = Release {
                id: next,
                sequence: trace.sequence(),
                decision_ns,
                wake_kind,
                wake_ns: wake,
                #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
                producer_release_ns: ticket.as_ref().map(|(ticket, _, clock)| {
                    Ticket::relative(*clock, ticket.producer_release_mono_ns)
                }),
                #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
                ticket_receive_ns: ticket.as_ref().map(|(_, receive, _)| *receive),
                #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
                ticket: ticket.map(|(ticket, _, _)| ticket),
            };
            trace.releases.push(release);
        }
        if tasks.len() == limit {
            row.issue = Some(Issue::InFlightLimit { limit });
            phase.record(row, completion);
            break;
        }
        let permit = ns(start.elapsed());
        row.permit_ns = Some(permit);
        if receipts.is_some_and(|receipts| !receipts.issued(next)) {
            #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
            if let Some(pair) = pair.as_mut() {
                *pair.stop_reason = Some("v2_receipt_lost");
            }
            break;
        }
        let task = tasks.spawn(operation(row, start)).id();
        admitted.insert(task, (next, ns(scheduled - start), released, permit));
        phase.peak_active = phase.peak_active.max(tasks.len());
        next += 1;
    }
    if let Some(trace) = trace.as_deref_mut() {
        trace.window_end_ns = ns(start.elapsed());
        trace.active_at_window_end = tasks.len();
    }
    if let Some(receipts) = receipts {
        receipts.closed();
    }
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    if let Some(pair) = pair {
        (pair.at_window_end)();
    }
    while let Some(result) = tasks.join_next_with_id().await {
        record_task(
            &mut phase,
            &mut admitted,
            result,
            completion,
            trace.as_deref_mut(),
            start,
            receipts,
        );
    }
    phase.elapsed_ns = ns(start.elapsed());
    if let Some(receipts) = receipts {
        receipts.drained(admitted.len());
    }
    phase.attempts.sort_unstable_by_key(|row| row.id);
    phase
}

fn record_task(
    phase: &mut Phase,
    admitted: &mut HashMap<Id, (u64, u64, u64, u64)>,
    result: Result<(Id, Attempt), JoinError>,
    completion: Completion,
    trace: Option<&mut DispatchTrace>,
    start: Instant,
    receipts: Option<&dyn AdmissionReceipts>,
) {
    let row = match result {
        Ok((task, row)) => {
            admitted.remove(&task);
            row
        }
        Err(error) => {
            let (id, scheduled, released, permit) = admitted.remove(&error.id()).unwrap();
            let mut row = Attempt::released(id, scheduled, released);
            row.permit_ns = Some(permit);
            row.issue = Some(Issue::WorkerLost {
                cancelled: error.is_cancelled(),
            });
            row
        }
    };
    if let Some(trace) = trace {
        trace.reaps.push(Reap {
            id: row.id,
            sequence: trace.sequence(),
            reaped_ns: ns(start.elapsed()),
        });
    }
    if let Some(receipts) = receipts {
        receipts.terminal(&row);
    }
    phase.record(row, completion);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn cancellation_preserves_the_admitted_slot() {
        let mut tasks = JoinSet::new();
        let task = tasks.spawn(std::future::pending::<Attempt>());
        let mut admitted = HashMap::from([(task.id(), (0, 10, 11, 12))]);
        task.abort();
        let mut phase = Phase {
            planned: 2,
            elapsed_ns: 20,
            first_failure_id: None,
            attempts: vec![],
            peak_active: 1,
        };
        record_task(
            &mut phase,
            &mut admitted,
            tasks.join_next_with_id().await.unwrap(),
            Completion::Rpc,
            None,
            Instant::now(),
            None,
        );
        assert!(admitted.is_empty());
        assert_eq!(phase.first_failure_id, Some(0));
        assert!(phase.samples().is_none());
        let row = &phase.attempts[0];
        assert_eq!(
            (row.scheduled_ns, row.released_ns, row.permit_ns),
            (10, 11, Some(12))
        );
        assert!(matches!(
            row.failure(),
            Some(Issue::WorkerLost { cancelled: true })
        ));
        assert!(row.done_ns.is_none());
    }

    #[tokio::test]
    async fn incomplete_observation_is_a_failed_phase() {
        let phase = run_phase(1, Mode::Closed, 1, |row, _| async { row }).await;
        assert!(matches!(
            phase.attempts[0].failure(),
            Some(Issue::MissingObservation)
        ));
        assert!(phase.samples().is_none());
    }

    fn finish_noop(mut row: Attempt, start: Instant) -> Attempt {
        row.worker_start_ns = Some(ns(start.elapsed()));
        row.done_ns = Some(ns(start.elapsed()));
        row
    }

    #[tokio::test]
    async fn empty_completion_cannot_claim_a_sdk_sample() {
        let mut trace = DispatchTrace::with_capacity(2);
        let phase = run_phase_observed(
            1,
            Mode::Closed,
            1,
            Instant::now(),
            Completion::Noop,
            &mut trace,
            |row, start| async move { finish_noop(row, start) },
        )
        .await;
        assert!(phase.first_failure_id.is_none());
        assert!(phase.samples().is_none());

        let mut trace = DispatchTrace::with_capacity(2);
        let phase = run_phase_observed(
            1,
            Mode::Closed,
            1,
            Instant::now(),
            Completion::Noop,
            &mut trace,
            |row, start| async move {
                let mut row = finish_noop(row, start);
                row.primary.start_ns = row.worker_start_ns;
                row.primary.reply_ns = row.done_ns;
                row
            },
        )
        .await;
        assert!(matches!(
            phase.attempts[0].failure(),
            Some(Issue::MissingObservation)
        ));
        assert!(phase.samples().is_none());
    }

    #[tokio::test(start_paused = true)]
    async fn paced_wakeup_and_already_due_are_distinct() {
        let mut trace = DispatchTrace::with_capacity(3);
        let start = Instant::now();
        let phase = tokio::time::timeout(
            Duration::from_secs(2),
            run_phase_observed(
                3,
                Mode::Paced { rate: 2.0 },
                3,
                start,
                Completion::Noop,
                &mut trace,
                |row, start| async move { finish_noop(row, start) },
            ),
        )
        .await
        .expect("scheduled slots woke before the bound");
        assert!(phase.first_failure_id.is_none());
        assert_eq!(trace.releases.len(), 3);
        assert_eq!(trace.releases[0].wake_kind, WakeKind::AlreadyDue);
        assert!(trace.releases[0].wake_ns.is_none());
        for (row, release) in phase.attempts.iter().zip(&trace.releases).skip(1) {
            assert_eq!(release.wake_kind, WakeKind::Slept);
            assert!(release.decision_ns < row.scheduled_ns);
            assert!((row.scheduled_ns..=row.released_ns).contains(&release.wake_ns.unwrap()));
        }
    }

    #[tokio::test(start_paused = true)]
    async fn paced_overload_retains_the_rejected_slot_and_drains() {
        let mut trace = DispatchTrace::with_capacity(4);
        let phase = run_phase_observed(
            4,
            Mode::Paced { rate: 10.0 },
            1,
            Instant::now(),
            Completion::Noop,
            &mut trace,
            |mut row, start| async move {
                row.worker_start_ns = Some(ns(start.elapsed()));
                tokio::time::sleep(Duration::from_millis(250)).await;
                row.done_ns = Some(ns(start.elapsed()));
                row
            },
        )
        .await;
        assert_eq!(phase.first_failure_id, Some(1));
        assert_eq!(
            phase.attempts.iter().map(|row| row.id).collect::<Vec<_>>(),
            [0, 1]
        );
        assert!(phase.attempts[0].done_ns.is_some());
        let rejected = &phase.attempts[1];
        assert!(matches!(
            rejected.failure(),
            Some(Issue::InFlightLimit { limit: 1 })
        ));
        assert!(
            rejected.permit_ns.is_none()
                && rejected.worker_start_ns.is_none()
                && rejected.done_ns.is_none()
        );
        assert_eq!(trace.active_at_window_end, 1);
        assert_eq!(trace.reaps.len(), 1);
        assert_eq!(trace.reaps[0].id, 0);
        assert!(trace.window_end_ns < trace.reaps[0].reaped_ns);
    }

    #[tokio::test(start_paused = true)]
    async fn first_failure_stops_issuance_without_losing_drain_outcomes() {
        let mut trace = DispatchTrace::with_capacity(6);
        let phase = run_phase_observed(
            6,
            Mode::Paced { rate: 10.0 },
            4,
            Instant::now(),
            Completion::Noop,
            &mut trace,
            |mut row, start| async move {
                row.worker_start_ns = Some(ns(start.elapsed()));
                let wait = if row.id == 0 { 250 } else { 500 };
                tokio::time::sleep(Duration::from_millis(wait)).await;
                row.done_ns = Some(ns(start.elapsed()));
                if row.id < 2 {
                    row.issue = Some(Issue::WrongValue);
                }
                row
            },
        )
        .await;
        assert_eq!(phase.first_failure_id, Some(0));
        assert_eq!(
            phase.attempts.iter().map(|row| row.id).collect::<Vec<_>>(),
            [0, 1, 2]
        );
        assert!(phase.attempts.iter().all(|row| row.done_ns.is_some()));
        assert!(phase.attempts[1].failure().is_some());
        assert!(phase.attempts[2].failure().is_none());
        assert_eq!(trace.active_at_window_end, 2);
        assert_eq!(
            trace.reaps.iter().map(|event| event.id).collect::<Vec<_>>(),
            [0, 1, 2]
        );
    }
}
