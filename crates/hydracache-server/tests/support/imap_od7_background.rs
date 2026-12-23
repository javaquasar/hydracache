//! Bounded background phase and accounting on one monotonic clock.

use std::future::Future;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::Duration;

use serde::Serialize;
use tokio::time::Instant;

use super::measurement::{ns, paced_offset, run_phase_at, Attempt, Mode, Phase};

#[derive(Clone, Copy, Serialize)]
pub(super) struct Window {
    pub(super) warmup_ns: u64,
    pub(super) duration_ns: u64,
    pub(super) minimum_warmup: usize,
    pub(super) minimum_completed: usize,
    pub(super) rate_tolerance: f64,
    pub(super) max_growth: usize,
}

impl Window {
    pub(super) fn slots(self, rate: f64) -> Result<usize, String> {
        let total = self
            .warmup_ns
            .checked_add(self.duration_ns)
            .ok_or("window overflow")?;
        if self.warmup_ns == 0
            || self.duration_ns == 0
            || !rate.is_finite()
            || rate <= 0.0
            || !(0.0..1.0).contains(&self.rate_tolerance)
        {
            return Err("invalid background window".into());
        }
        let count = (rate * (total as f64 / 1e9)).ceil();
        if !(1.0..=100_000.0).contains(&count) {
            return Err("background schedule exceeds fixture slot bounds".into());
        }
        let mut slots = count as u64;
        // Use the same rounded nanosecond schedule as the executor.
        let end = Duration::from_nanos(total);
        while slots > 0 && paced_offset(rate, slots - 1) >= end {
            slots -= 1;
        }
        while paced_offset(rate, slots) < end {
            slots += 1;
        }
        if !(1..=100_000).contains(&slots) {
            return Err("rounded schedule exceeds fixture slot bounds".into());
        }
        Ok(slots as usize)
    }
}

#[derive(Debug, Serialize)]
pub(super) struct Accounting {
    scheduled: usize,
    released: usize,
    admitted: usize,
    sdk_replies: usize,
    terminal: usize,
    completed: usize,
    warmup_completed: usize,
    inflight_start: usize,
    inflight_end: usize,
    issue_rows: usize,
    actual_ops_per_sec: f64,
    release_lag_p99_us: Option<f64>,
    pub(super) problems: Vec<&'static str>,
}

pub(super) fn account(window: Window, rate: f64, phase: &Phase) -> Accounting {
    let start = window.warmup_ns;
    let end = start + window.duration_ns;
    let in_window = |t| (start..end).contains(&t);
    let mut result = Accounting {
        scheduled: (0..phase.planned)
            .filter(|&id| in_window(ns(paced_offset(rate, id as u64))))
            .count(),
        released: 0,
        admitted: 0,
        sdk_replies: 0,
        terminal: 0,
        completed: 0,
        warmup_completed: 0,
        inflight_start: 0,
        inflight_end: 0,
        issue_rows: 0,
        actual_ops_per_sec: 0.0,
        release_lag_p99_us: None,
        problems: vec![],
    };
    let mut release_lag = vec![];
    let mut valid = phase.attempts.len() == phase.planned;
    for (id, row) in phase.attempts.iter().enumerate() {
        let admit = row.permit_ns;
        let done = row.done_ns;
        let sample = row.sample().is_some();
        valid &= row.id == id as u64 && row.scheduled_ns == ns(paced_offset(rate, id as u64));
        valid &= row.released_ns >= row.scheduled_ns
            && admit.is_none_or(|t| t >= row.released_ns)
            && done.is_none_or(|t| admit.is_some_and(|a| a <= t));
        if in_window(row.released_ns) {
            result.released += 1;
            if let Some(lag) = row.released_ns.checked_sub(row.scheduled_ns) {
                release_lag.push(lag);
            }
        }
        let outstanding = |t| admit.is_some_and(|a| a < t) && done.is_none_or(|d| d >= t);
        result.inflight_start += usize::from(outstanding(start));
        result.inflight_end += usize::from(outstanding(end));
        result.admitted += usize::from(admit.is_some_and(in_window));
        result.sdk_replies += usize::from(row.primary.reply_ns.is_some_and(in_window));
        result.terminal += usize::from(done.is_some_and(in_window));
        result.completed += usize::from(sample && done.is_some_and(in_window));
        result.warmup_completed += usize::from(sample && done.is_some_and(|t| t < start));
        result.issue_rows += usize::from(row.failure().is_some());
        valid &=
            admit.is_some() && done.is_some() && row.released_ns < end && row.sample().is_some();
    }
    if !valid {
        result.problems.push("incomplete_or_failed_background_plan");
    }
    if result.inflight_start + result.admitted != result.terminal + result.inflight_end {
        result.problems.push("inflight_balance");
    }
    if result.warmup_completed < window.minimum_warmup {
        result.problems.push("warmup_not_completed");
    }
    if result.completed < window.minimum_completed {
        result.problems.push("too_few_window_completions");
    }
    result.actual_ops_per_sec = (result.completed as f64) / (window.duration_ns as f64 / 1e9);
    if (result.actual_ops_per_sec / rate - 1.0).abs() > window.rate_tolerance {
        result.problems.push("completion_rate_outside_tolerance");
    }
    if result.inflight_end > result.inflight_start + window.max_growth {
        result.problems.push("growing_backlog");
    }
    result.release_lag_p99_us =
        (!release_lag.is_empty()).then(|| super::nearest_rank_us(&release_lag, 99));
    result
}

#[derive(Serialize)]
pub(super) struct Evidence<T> {
    pub(super) window: Window,
    pub(super) target_ops_per_sec: f64,
    pub(super) background: Phase,
    pub(super) accounting: Accounting,
    pub(super) probe: ProbeRecord<T>,
    pub(super) probe_overlap: Option<Overlap>,
}

#[derive(Serialize)]
pub(super) struct ProbeRecord<T> {
    pub(super) start_ns: Option<u64>,
    pub(super) end_ns: u64,
    pub(super) result: Result<T, String>,
}

#[derive(Serialize)]
pub(super) struct Overlap {
    admitted: usize,
    completed: usize,
    actual_ops_per_sec: f64,
}

fn overlap<T>(phase: &Phase, probe: &ProbeRecord<T>) -> Option<Overlap> {
    let start = probe.start_ns?;
    let elapsed = probe.end_ns.checked_sub(start).filter(|&ns| ns > 0)?;
    let range = start..probe.end_ns;
    let admitted = phase
        .attempts
        .iter()
        .filter(|row| row.permit_ns.is_some_and(|ns| range.contains(&ns)))
        .count();
    let completed = phase
        .attempts
        .iter()
        .filter(|row| row.sample().is_some() && row.done_ns.is_some_and(|ns| range.contains(&ns)))
        .count();
    Some(Overlap {
        admitted,
        completed,
        actual_ops_per_sec: completed as f64 / (elapsed as f64 / 1e9),
    })
}

impl<T> Evidence<T> {
    pub(super) fn prove_overlap(&self) -> Result<(), String> {
        let overlap = self
            .probe_overlap
            .as_ref()
            .ok_or("no observed probe span")?;
        let elapsed = self
            .probe
            .end_ns
            .saturating_sub(self.probe.start_ns.unwrap_or(self.probe.end_ns));
        if elapsed < self.window.duration_ns / 2
            || overlap.completed == 0
            || (overlap.actual_ops_per_sec / self.target_ops_per_sec - 1.0).abs()
                > self.window.rate_tolerance
        {
            return Err(
                "offered window does not establish completed load throughout the probe span".into(),
            );
        }
        Ok(())
    }
}

pub(super) async fn run<F, Fut, P, Probe, T>(
    window: Window,
    rate: f64,
    limit: usize,
    operation: F,
    probe: P,
) -> Result<Evidence<T>, String>
where
    F: Fn(Attempt, Instant) -> Fut,
    Fut: Future<Output = Attempt> + Send + 'static,
    P: FnOnce() -> Probe,
    Probe: Future<Output = Result<T, String>>,
{
    let planned = window.slots(rate)?;
    let start = Instant::now();
    let open = start + Duration::from_nanos(window.warmup_ns);
    let close = open + Duration::from_nanos(window.duration_ns);
    let warmup = Arc::new(AtomicUsize::new(0));
    let writes = run_phase_at(
        planned,
        Mode::Paced { rate },
        limit,
        start,
        Some(close),
        |row, start| {
            let future = operation(row, start);
            let warmup = warmup.clone();
            async move {
                let row = future.await;
                if row.sample().is_some() && row.done_ns.is_some_and(|ns| ns < window.warmup_ns) {
                    warmup.fetch_add(1, Ordering::Release);
                }
                row
            }
        },
    );
    let measure = async {
        tokio::time::sleep_until(open).await;
        if warmup.load(Ordering::Acquire) < window.minimum_warmup {
            return ProbeRecord {
                start_ns: None,
                end_ns: ns(start.elapsed()),
                result: Err("background had not completed warmup; probe did not start".into()),
            };
        }
        let opened = ns(start.elapsed());
        let mut result = tokio::time::timeout_at(close, probe())
            .await
            .unwrap_or_else(|_| Err("probe exceeded the registered window".into()));
        let end = ns(start.elapsed());
        if end > window.warmup_ns + window.duration_ns {
            result = Err("probe exceeded the registered window".into());
        }
        ProbeRecord {
            start_ns: Some(opened),
            end_ns: end,
            result,
        }
    };
    let (background, probe) = tokio::join!(writes, measure);
    let accounting = account(window, rate, &background);
    let probe_overlap = overlap(&background, &probe);
    Ok(Evidence {
        window,
        target_ops_per_sec: rate,
        background,
        accounting,
        probe,
        probe_overlap,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::imap_od7::measurement::Issue;

    fn limits() -> Window {
        Window {
            warmup_ns: 1_000_000_000,
            duration_ns: 2_000_000_000,
            minimum_warmup: 5,
            minimum_completed: 10,
            rate_tolerance: 0.10,
            max_growth: 1,
        }
    }

    async fn operation(mut row: Attempt, start: Instant, delay: Duration) -> Attempt {
        row.primary.start_ns = Some(ns(start.elapsed()));
        tokio::time::sleep(delay).await;
        row.primary.reply_ns = Some(ns(start.elapsed()));
        row.done_ns = row.primary.reply_ns;
        row
    }

    #[tokio::test(start_paused = true)]
    async fn h33_observed_completions_cover_fixed_window_and_exclude_drain() {
        let evidence = run(
            limits(),
            10.0,
            4,
            |row, start| operation(row, start, Duration::from_millis(150)),
            || async { Ok(3) },
        )
        .await
        .unwrap();
        assert_eq!(evidence.probe.result, Ok(3));
        assert_eq!(evidence.probe.start_ns, Some(1_000_000_000));
        assert_eq!(evidence.background.planned, 30);
        assert_eq!(evidence.accounting.warmup_completed, 9);
        assert_eq!(evidence.accounting.completed, 20);
        assert_eq!(evidence.accounting.inflight_start, 1);
        assert_eq!(evidence.accounting.inflight_end, 1);
        assert_eq!(evidence.accounting.admitted, 20);
        assert_eq!(evidence.accounting.sdk_replies, 20);
        assert_eq!(evidence.accounting.actual_ops_per_sec, 10.0);
        assert!(
            evidence.accounting.problems.is_empty(),
            "{:?}",
            evidence.accounting
        );
        assert!(evidence.background.elapsed_ns > 3_000_000_000);
        assert!(evidence.prove_overlap().is_err());
        let sustained = run(
            limits(),
            10.0,
            4,
            |row, start| operation(row, start, Duration::from_millis(150)),
            || async {
                tokio::time::sleep(Duration::from_millis(1600)).await;
                Ok(())
            },
        )
        .await
        .unwrap();
        assert!(sustained.prove_overlap().is_ok());
        assert_eq!(sustained.probe_overlap.unwrap().completed, 16);
    }

    #[tokio::test(start_paused = true)]
    async fn h33_running_timer_and_tail_only_completions_cannot_admit_probe() {
        let evidence = run(
            limits(),
            10.0,
            64,
            |row, start| operation(row, start, Duration::from_secs(4)),
            || async { Err::<(), _>("unexpected probe execution".into()) },
        )
        .await
        .unwrap();
        assert_eq!(
            evidence.probe.result,
            Err("background had not completed warmup; probe did not start".into())
        );
        assert_eq!(evidence.accounting.completed, 0);
        assert_eq!(evidence.accounting.inflight_end, 30);
        assert!(evidence.accounting.problems.contains(&"growing_backlog"));
        assert!(evidence
            .accounting
            .problems
            .contains(&"completion_rate_outside_tolerance"));
    }

    #[tokio::test(start_paused = true)]
    async fn h33_cap_and_worker_failures_leave_evidence() {
        let cap = run(
            limits(),
            10.0,
            1,
            |row, start| operation(row, start, Duration::from_secs(1)),
            || async { Ok(()) },
        )
        .await
        .unwrap();
        assert_eq!(cap.background.peak_active, 1);
        assert!(matches!(
            cap.background.attempts[1].issue,
            Some(Issue::InFlightLimit { limit: 1 })
        ));
        assert!(cap.probe.result.is_err());
        let worker = run(
            limits(),
            10.0,
            1,
            |_, _| async {
                panic!("test worker failed");
            },
            || async { Ok(()) },
        )
        .await
        .unwrap();
        assert!(matches!(
            worker.background.attempts[0].issue,
            Some(Issue::WorkerLost { .. })
        ));
        assert_eq!(worker.accounting.issue_rows, 1);
        assert!(worker.probe.result.is_err());
    }

    #[tokio::test(start_paused = true)]
    async fn h33_probe_cannot_extend_window_and_slot_limits_are_checked() {
        assert!(limits().slots(f64::NAN).is_err());
        assert!(limits().slots(1_000_000.0).is_err());
        let evidence = run(
            limits(),
            10.0,
            2,
            |row, start| operation(row, start, Duration::from_millis(10)),
            std::future::pending::<Result<(), String>>,
        )
        .await
        .unwrap();
        assert!(evidence.probe.result.unwrap_err().contains("exceeded"));
        assert!(evidence.accounting.problems.is_empty());
    }
}
