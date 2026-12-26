//! Initial owner ReadIndex evidence for the clean process fixture.

use std::io::Write;
use std::sync::OnceLock;

use hydracache_cluster_raft::{
    ReadIndexCallerOutcome, ReadIndexObservation, ReadIndexRetirementReason,
};
use serde_json::{json, Value};

use super::{RaftReadIndexError, ReadIndexAttemptError};

static ENABLED: OnceLock<bool> = OnceLock::new();

pub(super) struct Attempt {
    generation: u64,
    correlation: u64,
    observation: Option<ReadIndexObservation>,
    begin_error: Option<&'static str>,
    finished: bool,
}

impl Attempt {
    pub(super) fn start() -> Option<Self> {
        if !*ENABLED.get_or_init(|| {
            std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref() == Ok("1")
                && std::env::var("HYDRACACHE_M3_WRITERS")
                    .ok()
                    .and_then(|writers| writers.parse::<u8>().ok())
                    .is_some_and(|writers| (1..=2).contains(&writers))
        }) {
            return None;
        }
        let (generation, correlation) = crate::hc2::od7_invocation_identity()?;
        // The clean fixture reserves these generations for its overlapping SDK writers.
        if !matches!(generation, 75101 | 75102) {
            return None;
        }
        let attempt = Self {
            generation,
            correlation,
            observation: None,
            begin_error: None,
            finished: false,
        };
        attempt.emit(json!({"stage":"entered"}));
        Some(attempt)
    }

    pub(super) fn begin_failed(&mut self, error: &RaftReadIndexError) {
        self.begin_error = Some(match error {
            RaftReadIndexError::Unavailable => "begin_unavailable",
            RaftReadIndexError::Busy => "begin_busy",
            RaftReadIndexError::Runtime(_) => "begin_runtime",
        });
    }

    pub(super) fn issued(&mut self, observation: ReadIndexObservation) {
        self.emit(json!({"stage":"issued", "context":context_hex(observation.snapshot().context)}));
        self.observation = Some(observation);
    }

    pub(super) fn finish<T, E>(mut self, result: &Result<T, ReadIndexAttemptError<E>>) {
        let outcome = match result {
            Ok(_) => "completed",
            Err(ReadIndexAttemptError::Begin) => self.begin_error.unwrap_or("missing_begin_reason"),
            Err(ReadIndexAttemptError::Complete(_)) => "unavailable",
            Err(ReadIndexAttemptError::Deadline) => {
                if let Some(observation) = &self.observation {
                    observation.mark_caller_timeout();
                }
                "timeout"
            }
        };
        self.emit_finish(outcome);
        self.finished = true;
    }

    fn emit_finish(&self, outcome: &'static str) {
        let observed = self
            .observation
            .as_ref()
            .map(ReadIndexObservation::snapshot);
        let retired = observed.and_then(|snapshot| snapshot.retired);
        let caller = observed.map(|snapshot| match snapshot.caller {
            ReadIndexCallerOutcome::Pending => "pending",
            ReadIndexCallerOutcome::Completed => "completed",
            ReadIndexCallerOutcome::ChannelClosed => "channel_closed",
            ReadIndexCallerOutcome::Dropped => "dropped",
            ReadIndexCallerOutcome::TimedOut => "timed_out",
        });
        let retirement = retired.map(|retired| match retired.reason {
            ReadIndexRetirementReason::AuthorityChanged => "authority_changed",
            ReadIndexRetirementReason::Applied { delivered: true } => "applied_delivered",
            ReadIndexRetirementReason::Applied { delivered: false } => "applied_undelivered",
            ReadIndexRetirementReason::CallerDropped => "caller_dropped",
        });
        let changes = retired.map(|retired| {
            let changes = retired.changes;
            json!({
                "leader_lost":changes.leader_lost, "leader_changed":changes.leader_changed,
                "term":changes.term, "configuration_index":changes.configuration_index,
                "epoch":changes.epoch, "eligible":changes.eligible,
            })
        });
        self.emit(json!({
            "stage":"finished", "outcome":outcome,
            "context":observed.map(|snapshot| context_hex(snapshot.context)),
            "caller":caller, "retirement":retirement,
            "index":retired.and_then(|retired| retired.read_state_index).map(|index| index.get()),
            "authority_changes":changes,
        }));
    }

    fn emit(&self, record: Value) {
        // The fixture detects missing rows, including a failed diagnostic write.
        let _ = writeln!(
            std::io::stderr().lock(),
            "HYDRACACHE_M3_READ_INDEX {} {} {record}",
            self.generation,
            self.correlation,
        );
    }
}

impl Drop for Attempt {
    fn drop(&mut self) {
        if !self.finished {
            self.emit_finish("cancelled");
        }
    }
}

fn context_hex(context: [u8; 16]) -> String {
    format!("{:032x}", u128::from_be_bytes(context))
}
