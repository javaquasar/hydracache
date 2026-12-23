use serde::Serialize;

use super::measurement::{Attempt, Issue, Phase};
use super::{Saturation, SATURATION_GAIN, SATURATION_LEVELS};

#[derive(Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Decision {
    Continue,
    LastLevel,
    BelowGain,
    ReadRefused,
    Invalid,
}

#[derive(Serialize)]
pub(super) struct Level {
    pub(super) workers: usize,
    pub(super) started_ns: u64,
    pub(super) ended_ns: u64,
    service_elapsed_ns: u64,
    planned: usize,
    released: usize,
    admitted: usize,
    completed: usize,
    failures: usize,
    peak_active: usize,
    ops_per_sec: Option<f64>,
    pub(super) decision: Decision,
}

pub(super) fn level(
    workers: usize,
    started_ns: u64,
    ended_ns: u64,
    phase: &Phase,
    best: &mut Option<Saturation>,
) -> Level {
    let completed = phase
        .attempts
        .iter()
        .filter(|row| row.sample().is_some())
        .count();
    let admitted = phase
        .attempts
        .iter()
        .filter(|row| row.permit_ns.is_some())
        .count();
    let failures = phase
        .attempts
        .iter()
        .filter(|row| row.failure().is_some())
        .count();
    let rate = (phase.elapsed_ns > 0).then(|| (completed as f64) / (phase.elapsed_ns as f64 / 1e9));
    let decision = if failures > 0 {
        if best.is_some()
            && phase
                .attempts
                .iter()
                .filter_map(Attempt::failure)
                .all(Issue::read_refusal)
        {
            Decision::ReadRefused
        } else {
            Decision::Invalid
        }
    } else if let Some(rate) =
        rate.filter(|_| completed == phase.planned && phase.first_failure_id.is_none())
    {
        if best.is_some_and(|best| rate < best.ops_per_sec * SATURATION_GAIN) {
            Decision::BelowGain
        } else {
            *best = Some(Saturation {
                ops_per_sec: rate,
                concurrency: workers,
            });
            if workers == *SATURATION_LEVELS.last().unwrap() {
                Decision::LastLevel
            } else {
                Decision::Continue
            }
        }
    } else {
        Decision::Invalid
    };
    Level {
        workers,
        started_ns,
        ended_ns,
        service_elapsed_ns: phase.elapsed_ns,
        planned: phase.planned,
        released: phase.attempts.len(),
        admitted,
        completed,
        failures,
        peak_active: phase.peak_active,
        ops_per_sec: rate,
        decision,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use hydracache_client_hc2::{ClientError, ErrorCode, RetryAdvice};

    fn phase(count: usize) -> Phase {
        let attempts = (0..count)
            .map(|id| {
                let mut row = Attempt::released(id as u64, 0, 0);
                row.permit_ns = Some(0);
                row.primary.start_ns = Some(0);
                row.primary.reply_ns = Some(1_000_000_000);
                row.done_ns = row.primary.reply_ns;
                row
            })
            .collect();
        Phase {
            planned: count,
            elapsed_ns: 1_000_000_000,
            first_failure_id: None,
            attempts,
            peak_active: 1,
        }
    }

    #[test]
    fn h33_saturation_threshold_uses_the_unrounded_gain() {
        let mut best = None;
        assert_eq!(
            level(1, 0, 1, &phase(100), &mut best).decision,
            Decision::Continue
        );
        assert_eq!(
            level(2, 1, 2, &phase(104), &mut best).decision,
            Decision::BelowGain
        );
        assert_eq!(best.unwrap().ops_per_sec, 100.0);
        assert_eq!(
            level(2, 1, 2, &phase(105), &mut best).decision,
            Decision::Continue
        );
        assert_eq!(best.unwrap().ops_per_sec, 105.0);
        assert_eq!(
            level(32, 2, 3, &phase(120), &mut best).decision,
            Decision::LastLevel
        );
    }

    #[test]
    fn h33_no_lower_level_on_mutation_failure_or_incomplete_series() {
        let mut best = None;
        let mut failed = phase(100);
        failed.first_failure_id = Some(0);
        let refusal = || {
            ClientError::new(
                ErrorCode::Unavailable,
                RetryAdvice::Never,
                "peer rejected HC/2 operation",
            )
        };
        failed.attempts[0].issue = Some(Issue::sdk(refusal(), false));
        assert_eq!(
            level(1, 0, 1, &failed, &mut best).decision,
            Decision::Invalid
        );
        level(1, 0, 1, &phase(100), &mut best);
        assert_eq!(
            level(2, 1, 2, &failed, &mut best).decision,
            Decision::ReadRefused
        );
        failed.attempts[0].issue = Some(Issue::sdk(refusal(), true));
        assert_eq!(
            level(2, 1, 2, &failed, &mut best).decision,
            Decision::Invalid
        );
        let mut missing = phase(100);
        missing.attempts.pop();
        assert_eq!(
            level(2, 1, 2, &missing, &mut best).decision,
            Decision::Invalid
        );
    }
}
