use std::collections::BTreeMap;
use std::future::{pending, Future};
use std::time::Duration;

use tokio::sync::watch;
use tokio::task::{AbortHandle, Id, JoinSet};
use tokio::time::{timeout_at, Instant};

#[cfg(test)]
#[path = "daemon_shutdown_tests.rs"]
mod tests;

#[derive(Clone, Debug, PartialEq, Eq)]
enum Outcome {
    Completed,
    Failed(String),
    Panicked(String),
    Cancelled,
    Missing,
    TimedOut,
}

impl Outcome {
    fn error(&self) -> Option<String> {
        match self {
            Self::Completed => None,
            Self::Failed(error) => Some(error.clone()),
            Self::Panicked(error) => Some(format!("panicked: {error}")),
            Self::Cancelled => Some("was cancelled".into()),
            Self::Missing => Some("lost its result".into()),
            Self::TimedOut => Some("did not finish before the task drain deadline".into()),
        }
    }
}

#[derive(Debug)]
struct TaskEvent {
    name: &'static str,
    outcome: Outcome,
    observed_at: Instant,
}

#[derive(Default)]
pub(super) struct DaemonTasks {
    joins: JoinSet<Result<(), String>>,
    running: BTreeMap<Id, &'static str>,
    events: Vec<TaskEvent>,
}

impl DaemonTasks {
    pub(super) fn spawn(
        &mut self,
        name: &'static str,
        work: impl Future<Output = Result<(), String>> + Send + 'static,
    ) -> AbortHandle {
        let task = self.joins.spawn(work);
        self.running.insert(task.id(), name);
        task
    }

    pub(super) async fn wait_for_failure(&mut self) {
        while let Some(failed) = self.collect_next().await {
            if failed {
                return;
            }
        }
        // All configured tasks may legitimately finish (for example R9 after
        // its controller stops). A stop signal can still arrive independently.
        pending::<()>().await;
    }

    async fn collect_next(&mut self) -> Option<bool> {
        let completion = match self.joins.join_next_with_id().await {
            Some(completion) => completion,
            None if self.running.is_empty() => return None,
            None => {
                self.record_remaining(Outcome::Missing);
                return Some(true);
            }
        };
        let (id, outcome) = match completion {
            Ok((id, Ok(()))) => (id, Outcome::Completed),
            Ok((id, Err(error))) => (id, Outcome::Failed(error)),
            Err(error) if error.is_panic() => (error.id(), Outcome::Panicked(error.to_string())),
            Err(error) => (error.id(), Outcome::Cancelled),
        };
        let name = self.running.remove(&id).expect("joined task is registered");
        let failed = outcome != Outcome::Completed;
        self.events.push(TaskEvent {
            name,
            outcome,
            observed_at: Instant::now(),
        });
        Some(failed)
    }

    fn record_remaining(&mut self, outcome: Outcome) {
        let now = Instant::now();
        self.events.extend(
            std::mem::take(&mut self.running)
                .into_values()
                .map(|name| TaskEvent {
                    name,
                    outcome: outcome.clone(),
                    observed_at: now,
                }),
        );
    }

    pub(super) async fn finish(
        mut self,
        shutdown: &watch::Sender<bool>,
        stop_error: Option<String>,
        budget: Duration,
        finalize: impl FnOnce(bool, Instant) -> Result<(), String>,
    ) -> ShutdownReport {
        let started_at = Instant::now();
        let deadline = started_at + budget;
        // Leave part of the one budget for the runtime finalizer, even if a
        // listener uses its whole task allowance.
        let task_deadline = deadline - budget / 10;
        let abort_deadline = deadline - budget / 20;
        shutdown.send_replace(true);

        let task_drain_timed_out = !self.collect_until(task_deadline).await;
        if task_drain_timed_out {
            self.joins.abort_all();
            self.collect_until(abort_deadline).await;
            self.record_remaining(Outcome::TimedOut);
        }

        let tasks_stopped = !task_drain_timed_out
            && self
                .events
                .iter()
                .all(|event| matches!(event.outcome, Outcome::Completed | Outcome::Failed(_)));
        let finalizer_started_at = Instant::now();
        let finalizer = finalize(tasks_stopped, deadline);
        let finished_at = Instant::now();
        ShutdownReport {
            events: self.events,
            stop_error,
            finalizer,
            started_at,
            finalizer_started_at,
            finished_at,
            task_drain_timed_out,
            exceeded_deadline: finished_at > deadline,
        }
    }

    async fn collect_until(&mut self, deadline: Instant) -> bool {
        while !self.running.is_empty() {
            if Instant::now() >= deadline
                || timeout_at(deadline, self.collect_next()).await.is_err()
            {
                return false;
            }
        }
        Instant::now() <= deadline
    }
}

#[derive(Debug)]
pub(super) struct ShutdownReport {
    events: Vec<TaskEvent>,
    stop_error: Option<String>,
    finalizer: Result<(), String>,
    started_at: Instant,
    finalizer_started_at: Instant,
    finished_at: Instant,
    task_drain_timed_out: bool,
    exceeded_deadline: bool,
}

impl ShutdownReport {
    pub(super) fn into_result(self) -> Result<(), String> {
        let mut errors = Vec::new();
        if let Some(error) = self.stop_error {
            errors.push(error);
        }
        if self.task_drain_timed_out {
            errors.push("client listener drain exceeded configured deadline".into());
        }
        for event in self.events {
            let elapsed = event.observed_at.saturating_duration_since(self.started_at);
            eprintln!(
                "HYDRACACHE_DAEMON_SHUTDOWN task={} outcome={:?} elapsed_ms={}",
                event.name,
                event.outcome,
                elapsed.as_millis()
            );
            if let Some(error) = event.outcome.error() {
                errors.push(format!("{}: {error}", event.name));
            }
        }
        eprintln!(
            "HYDRACACHE_DAEMON_SHUTDOWN finalizer_calls=1 complete={} started_ms={} elapsed_ms={}",
            errors.is_empty() && self.finalizer.is_ok() && !self.exceeded_deadline,
            self.finalizer_started_at
                .duration_since(self.started_at)
                .as_millis(),
            self.finished_at.duration_since(self.started_at).as_millis(),
        );
        if let Err(error) = self.finalizer {
            errors.push(error);
        }
        if self.exceeded_deadline {
            errors.push("daemon shutdown exceeded configured deadline".into());
        }
        if errors.is_empty() {
            Ok(())
        } else {
            Err(errors.join("; "))
        }
    }
}
