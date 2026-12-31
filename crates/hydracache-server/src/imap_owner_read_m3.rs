//! Owner ReadIndex evidence for the clean process fixture.

use std::io::Write;

use hydracache_cluster_raft::{
    ReadIndexAuthority, ReadIndexCallerOutcome, ReadIndexObservation, ReadIndexRetirementReason,
};
use serde_json::{json, Value};

use super::{RaftReadIndexError, ReadIndexAttemptError};

pub(super) struct Attempt<'a> {
    invocation: Option<crate::hc2::m3_reply::OwnerTraceId>,
    observation: Option<ReadIndexObservation>,
    begin_error: Option<&'static str>,
    finished: bool,
    deferred: Option<Value>,
    context: Option<&'a mut Option<String>>,
    #[cfg(test)]
    capture: Option<tokio::sync::mpsc::UnboundedSender<Value>>,
}

#[cfg(test)]
tokio::task_local! {
    pub(crate) static CAPTURE: tokio::sync::mpsc::UnboundedSender<Value>;
}

impl<'a> Attempt<'a> {
    pub(super) fn start() -> Option<Self> {
        Self::entered(|| json!({"stage":"entered"}), None, false)
    }

    pub(super) fn start_initial() -> Option<Self> {
        Self::entered(|| json!({"stage":"entered"}), None, true)
    }

    pub(super) fn refresh<S: super::RaftLogStore>(
        permit: &hydracache_cluster_raft::RaftReadIndexRefresh<'_, S>,
        deadline: tokio::time::Instant,
    ) -> Option<Self> {
        Self::entered(
            || {
                let mut row = json!({
                    "stage": "entered",
                    "refresh_of": context_hex(permit.trace_previous_context()),
                });
                if let Some(evidence) = permit.trace_initial_refresh() {
                    row["initial_refresh"] = json!(evidence);
                    row["initial_refresh"]["remaining_us"] = json!(deadline
                        .saturating_duration_since(tokio::time::Instant::now())
                        .as_micros()
                        .min(u64::MAX as u128)
                        as u64);
                }
                row
            },
            None,
            permit.observed_initial(),
        )
    }

    pub(super) fn confirmation(
        confirmation_of: &str,
        attempt: u64,
        context: &'a mut Option<String>,
    ) -> Option<Self> {
        Self::entered(
            || json!({"stage":"entered", "confirmation_of":confirmation_of, "attempt":attempt}),
            Some(context),
            false,
        )
    }

    pub(super) fn continuation(
        initial: &str,
        attempt: u64,
        context: &'a mut Option<String>,
    ) -> Option<Self> {
        Self::entered(
            || json!({"stage":"entered", "continuation_of":initial, "attempt":attempt}),
            Some(context),
            false,
        )
    }

    pub(super) fn redelivery(permit: &hydracache_cluster_raft::RaftPutRedelivery) -> Option<Self> {
        let (original, [_, attempt, _]) = permit.trace_binding();
        Self::entered(
            || json!({"stage":"entered", "redelivery_of":context_hex(original), "attempt":attempt}),
            None,
            false,
        )
    }

    fn entered(
        record: impl FnOnce() -> Value,
        context: Option<&'a mut Option<String>>,
        defer: bool,
    ) -> Option<Self> {
        let invocation = crate::hc2::m3_reply::owner_trace_id();
        #[cfg(test)]
        let capture = CAPTURE.try_with(Clone::clone).ok();
        #[cfg(test)]
        let enabled = invocation.is_some() || capture.is_some();
        #[cfg(not(test))]
        let enabled = invocation.is_some();
        if !enabled {
            return None;
        }
        let mut attempt = Self {
            invocation,
            observation: None,
            begin_error: None,
            finished: false,
            deferred: None,
            context,
            #[cfg(test)]
            capture,
        };
        if defer {
            attempt.deferred = Some(record());
        } else {
            attempt.emit(record());
        }
        Some(attempt)
    }

    pub(super) fn begin_failed(&mut self, error: &RaftReadIndexError) {
        self.begin_error = Some(match error {
            RaftReadIndexError::Unavailable => "begin_unavailable",
            RaftReadIndexError::WaitForPutLeader => "wait_for_leader",
            RaftReadIndexError::Busy => "begin_busy",
            RaftReadIndexError::Runtime(_) => "begin_runtime",
        });
    }

    pub(super) fn issued(&mut self, observation: ReadIndexObservation) {
        self.emit_entered();
        let snapshot = observation.snapshot();
        let context = context_hex(snapshot.context);
        if let Some(record) = self.context.as_deref_mut() {
            *record = Some(context.clone());
        }
        let mut row = json!({
            "stage":"issued", "context":context,
            "authority":authority(snapshot.issued),
        });
        if let Some(binding) = snapshot.installed_put {
            row["installed_put"] = json!(binding);
        }
        if let Some(binding) = snapshot.initial_put {
            row["initial_put"] = json!(binding);
        }
        self.emit(row);
        self.observation = Some(observation);
    }

    pub(super) fn finish<T, E>(mut self, result: &Result<T, ReadIndexAttemptError<E>>) {
        if matches!(result, Err(ReadIndexAttemptError::WaitForPutLeader)) {
            self.finished = true;
            return;
        }
        self.emit_entered();
        let outcome = match result {
            Ok(_) => "completed",
            Err(ReadIndexAttemptError::Begin) => self.begin_error.unwrap_or("missing_begin_reason"),
            Err(ReadIndexAttemptError::WaitForPutLeader) => "wait_for_leader",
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
        let mut row = json!({
            "stage":"finished", "outcome":outcome,
            "context":observed.map(|snapshot| context_hex(snapshot.context)),
            "caller":caller, "retirement":retirement,
            "index":retired.and_then(|retired| retired.read_state_index).map(|index| index.get()),
            "authority_changes":changes,
            "retired_authority":retired.map(|retired| authority(retired.authority)),
        });
        if observed.is_some_and(|snapshot| {
            snapshot.installed_put.is_some() || snapshot.initial_put.is_some()
        }) {
            row["put_generation"] = json!(retired.and_then(|retired| retired.put_generation));
        }
        self.emit(row);
    }

    fn emit(&self, record: Value) {
        // The fixture detects missing rows, including a failed diagnostic write.
        if let Some(invocation) = &self.invocation {
            let _ = writeln!(
                std::io::stderr().lock(),
                "HYDRACACHE_M3_READ_INDEX {invocation} {record}",
            );
        }
        #[cfg(test)]
        if let Some(capture) = &self.capture {
            let _ = capture.send(record);
        }
    }

    fn emit_entered(&mut self) {
        if let Some(row) = self.deferred.take() {
            self.emit(row);
        }
    }
}

impl Drop for Attempt<'_> {
    fn drop(&mut self) {
        if !self.finished {
            self.emit_entered();
            self.emit_finish("cancelled");
        }
    }
}

fn authority(view: ReadIndexAuthority) -> Value {
    json!({
        "node":view.node, "term":view.term, "leader":view.leader,
        "epoch":view.epoch.value(), "configuration_index":view.configuration_index,
        "eligible":view.eligible,
    })
}

pub(crate) fn context_hex(context: [u8; 16]) -> String {
    format!("{:032x}", u128::from_be_bytes(context))
}
