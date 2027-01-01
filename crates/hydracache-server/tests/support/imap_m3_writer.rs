use std::{cell::Cell, future::Future, time::Duration};

use bytes::Bytes;
use hydracache_client_hc2::{ClientError, MutationResult};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use tokio::time::{timeout_at, Instant};

use super::{sha256_hex, MAX_ATTEMPTS};

pub(super) const ADMIN_TIMEOUT: Duration = Duration::from_secs(40);
pub(super) const PUT_TIMEOUT: Duration = Duration::from_secs(4);

pub(super) struct WriterResult {
    pub(super) attempts: Vec<Value>,
    pub(super) acknowledged: u64,
    pub(super) last_acknowledged: Bytes,
    pub(super) stop_reason: StopReason,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum StopReason {
    Inactive,
    PostDone,
    InFlightAtPostDone,
    AttemptLimit,
    AdminTimeout,
    FirstFailure,
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum PostState {
    Running,
    Done,
    TimedOut,
}

#[derive(Clone, Copy)]
pub(super) struct WriterFailure {
    pub(super) slot: u8,
    pub(super) seq: u64,
    pub(super) finished_us: u128,
}

#[cfg(not(feature = "od7-read-trace"))]
impl WriterResult {
    pub(super) fn applied_in_post(&self, post_finished_us: u128) -> usize {
        self.attempts
            .iter()
            .filter(|attempt| {
                attempt["outcome"] == "applied"
                    && u128::from(attempt["finished_us"].as_u64().unwrap()) <= post_finished_us
            })
            .count()
    }
}

#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub(super) struct PostIntervals([u64; 4]);

#[cfg(feature = "od7-read-trace")]
impl PostIntervals {
    pub(super) fn new(finished_us: u128) -> Self {
        let end: u64 = finished_us.try_into().unwrap();
        Self([0, end / 3, end - end.div_ceil(3), end])
    }

    fn third(self, time_us: u64) -> Option<usize> {
        let [_, first_end, second_end, end] = self.0;
        // The intermediate cuts belong to the following third. The POST end
        // is inclusive at microsecond precision, with the recorded POST state
        // distinguishing a reply received in the same tick after completion.
        (time_us <= end)
            .then(|| usize::from(time_us >= first_end) + usize::from(time_us >= second_end))
    }
}

#[cfg(feature = "od7-read-trace")]
#[derive(Debug, Deserialize, Eq, PartialEq, Serialize)]
pub(super) struct WriterProgress {
    issued: [u64; 3],
    pub(super) acknowledged: [u64; 3],
    first_started_us: u64,
    last_started_us: u64,
    last_finished_us: u64,
    max_issue_gap_us: u64,
    max_ack_gap_us: u64,
    stop_reason: StopReason,
}

#[cfg(feature = "od7-read-trace")]
impl WriterProgress {
    pub(super) fn new(result: &WriterResult, intervals: PostIntervals) -> Option<Self> {
        Self::from_attempts(&result.attempts, result.stop_reason, intervals)
    }

    pub(super) fn from_attempts(
        attempts: &[Value],
        stop_reason: StopReason,
        intervals: PostIntervals,
    ) -> Option<Self> {
        let mut progress = Self {
            issued: [0; 3],
            acknowledged: [0; 3],
            first_started_us: 0,
            last_started_us: 0,
            last_finished_us: 0,
            max_issue_gap_us: 0,
            max_ack_gap_us: 0,
            stop_reason,
        };
        let mut previous_issue: Option<u64> = None;
        let mut previous_ack: Option<u64> = None;
        for (index, attempt) in attempts.iter().enumerate() {
            let started = attempt["started_us"].as_u64()?;
            let finished = attempt["finished_us"].as_u64()?;
            let finished_in_post = attempt["finished_in_post"].as_bool()?;
            if index == 0 {
                progress.first_started_us = started;
            }
            progress.last_started_us = started;
            progress.last_finished_us = finished;
            if let Some(third) = intervals.third(started) {
                progress.issued[third] += 1;
                if let Some(previous) = previous_issue.replace(started) {
                    progress.max_issue_gap_us = progress
                        .max_issue_gap_us
                        .max(started.saturating_sub(previous));
                }
            }
            if attempt["outcome"] == "applied" && finished_in_post {
                if let Some(third) = intervals.third(finished) {
                    progress.acknowledged[third] += 1;
                    if let Some(previous) = previous_ack.replace(finished) {
                        progress.max_ack_gap_us = progress
                            .max_ack_gap_us
                            .max(finished.saturating_sub(previous));
                    }
                }
            }
        }
        Some(progress)
    }

    pub(super) fn passed(&self) -> bool {
        self.issued
            .iter()
            .chain(&self.acknowledged)
            .all(|&count| count > 0)
            && matches!(
                self.stop_reason,
                StopReason::PostDone | StopReason::InFlightAtPostDone
            )
    }
}

#[cfg(not(feature = "od7-read-trace"))]
pub(super) fn writer_passed(result: &WriterResult, post_finished_us: u128) -> bool {
    result.applied_in_post(post_finished_us) > 0 && result.stop_reason != StopReason::AttemptLimit
}

pub(super) async fn run_writer<F>(
    (slot, partition, initial_value): (u8, u32, &Bytes),
    posted: Instant,
    post_state: &Cell<PostState>,
    failure: &Cell<Option<WriterFailure>>,
    put: Option<impl FnMut(u64, Bytes) -> F>,
) -> WriterResult
where
    F: Future<Output = Result<MutationResult, ClientError>>,
{
    let mut result = WriterResult {
        attempts: Vec::new(),
        acknowledged: 0,
        last_acknowledged: initial_value.clone(),
        stop_reason: StopReason::Inactive,
    };
    let Some(mut put) = put else { return result };
    let stop = posted + ADMIN_TIMEOUT;
    for seq in 1..=MAX_ATTEMPTS {
        match post_state.get() {
            PostState::Done => {
                result.stop_reason = StopReason::PostDone;
                break;
            }
            PostState::TimedOut => {
                result.stop_reason = StopReason::AdminTimeout;
                break;
            }
            PostState::Running => {}
        }
        if !cfg!(feature = "od7-read-trace") && failure.get().is_some() {
            result.stop_reason = StopReason::FirstFailure;
            break;
        }
        if Instant::now() >= stop {
            result.stop_reason = StopReason::AdminTimeout;
            break;
        }
        let value = Bytes::from(format!("m3-writer-{slot}-{seq}"));
        let started = Instant::now();
        let reply = timeout_at((started + PUT_TIMEOUT).min(stop), put(seq, value.clone())).await;
        let finished = Instant::now();
        let finished_us = finished.duration_since(posted).as_micros();
        let post = post_state.get();
        let finished_in_post = post == PostState::Running;
        #[cfg(feature = "od7-read-trace")]
        let sdk_peer_rejected = matches!(
            &reply,
            Ok(Err(error)) if matches!(
                error.safe_detail(),
                "peer rejected HC/2 operation" | "snapshot_capacity_exhausted"
            )
        );
        let (outcome, error_code, retry, error) = match reply {
            Ok(Ok(reply)) if reply.applied => {
                result.acknowledged += 1;
                result.last_acknowledged = value.clone();
                ("applied", None, None, None)
            }
            Ok(Ok(_)) => ("rejected", None, None, None),
            Ok(Err(error)) => (
                "sdk_error",
                Some(format!("{:?}", error.code())),
                Some(format!("{:?}", error.retry_advice())),
                Some(error.to_string()),
            ),
            Err(error) => ("local_timeout", None, None, Some(error.to_string())),
        };
        let attempt = json!({
            "writer_slot":slot, "partition":partition, "seq":seq,
            "started_us":started.duration_since(posted).as_micros(), "finished_us":finished_us,
            "outcome":outcome, "error_code":error_code, "retry_advice":retry, "error":error,
            "value_sha256":sha256_hex(&value)
        });
        #[cfg(feature = "od7-read-trace")]
        let attempt = {
            let mut attempt = attempt;
            attempt["sdk_peer_rejected"] = json!(sdk_peer_rejected);
            attempt["finished_in_post"] = json!(finished_in_post);
            attempt
        };
        result.attempts.push(attempt);
        if outcome != "applied" && failure.get().is_none() {
            failure.set(Some(WriterFailure {
                slot,
                seq,
                finished_us,
            }));
        }
        if !finished_in_post {
            result.stop_reason = match post {
                PostState::Done => StopReason::InFlightAtPostDone,
                PostState::TimedOut => StopReason::AdminTimeout,
                PostState::Running => unreachable!(),
            };
            break;
        }
        if seq == MAX_ATTEMPTS {
            result.stop_reason = StopReason::AttemptLimit;
        } else if finished >= stop {
            result.stop_reason = StopReason::AdminTimeout;
        }
        // A disconnected SDK can return without yielding. Give the POST and
        // the other writer a chance to run even in that case.
        #[cfg(feature = "od7-read-trace")]
        tokio::task::consume_budget().await;
        if result.stop_reason == StopReason::AdminTimeout {
            break;
        }
    }
    result
}

mod tests {
    use super::*;
    use hydracache_client_hc2::ErrorCode;
    #[cfg(feature = "od7-read-trace")]
    use tokio::time::timeout;

    #[cfg(feature = "od7-read-trace")]
    fn writer_passed(result: &WriterResult, post_finished_us: u128) -> bool {
        WriterProgress::new(result, PostIntervals::new(post_finished_us))
            .is_some_and(|progress| progress.passed())
    }

    fn progress_fixture(times: &[(u64, u64, bool)]) -> WriterResult {
        WriterResult {
            attempts: times
                .iter()
                .map(|&(started, finished, applied)| {
                    json!({
                        "started_us":started, "finished_us":finished, "finished_in_post":true,
                        "outcome":if applied { "applied" } else { "sdk_error" }
                    })
                })
                .collect(),
            acknowledged: times.iter().filter(|row| row.2).count() as u64,
            last_acknowledged: Bytes::from_static(b"ack"),
            stop_reason: StopReason::PostDone,
        }
    }

    #[test]
    fn plan027_writer_progress_requires_each_post_interval() {
        let all_thirds = progress_fixture(&[(1, 2, true), (10, 11, true), (20, 21, true)]);
        assert!(writer_passed(&all_thirds, 30));
        assert_eq!(all_thirds.last_acknowledged, Bytes::from_static(b"ack"));

        #[cfg(feature = "od7-read-trace")]
        for times in [
            &[(1, 2, true)][..],
            &[(1, 2, true), (10, 11, true), (20, 31, true)],
            &[(1, 2, true), (9, 10, true), (20, 21, true)],
            &[(1, 2, true), (10, 11, true), (20, 21, false)],
        ] {
            assert!(!writer_passed(&progress_fixture(times), 30), "{times:?}");
        }
    }

    #[test]
    fn plan027_writer_limit_before_post_completion_fails() {
        let mut writer = progress_fixture(&[(1, 2, true), (10, 11, true), (20, 21, true)]);
        assert!(writer_passed(&writer, 30));
        writer.stop_reason = StopReason::AttemptLimit;
        assert!(!writer_passed(&writer, 30));
        #[cfg(feature = "od7-read-trace")]
        {
            writer.stop_reason = StopReason::AdminTimeout;
            assert!(!writer_passed(&writer, 30));
        }
    }

    #[cfg(feature = "od7-read-trace")]
    #[test]
    fn plan027_writer_progress_counts_issues_and_acks_at_their_own_boundaries() {
        let mut writer = progress_fixture(&[
            (1, 2, true),
            (9, 10, true),
            (17, 18, false),
            (19, 20, true),
            (29, 30, true),
        ]);
        writer.stop_reason = StopReason::InFlightAtPostDone;
        writer.attempts[4]["finished_in_post"] = json!(false);
        let progress = WriterProgress::new(&writer, PostIntervals::new(30)).unwrap();
        assert_eq!(progress.issued, [2, 2, 1]);
        assert_eq!(progress.acknowledged, [1, 1, 1]);
        assert_eq!(
            (
                progress.first_started_us,
                progress.last_started_us,
                progress.last_finished_us
            ),
            (1, 29, 30)
        );
        assert_eq!(
            (progress.max_issue_gap_us, progress.max_ack_gap_us),
            (10, 10)
        );
        assert!(progress.passed());
        assert_eq!(
            serde_json::to_value(PostIntervals::new(31)).unwrap(),
            json!([0, 10, 20, 31])
        );
    }

    #[cfg(feature = "od7-read-trace")]
    #[test]
    fn plan027_history_profile_requires_all_progress_fields() {
        let mut writer = progress_fixture(&[(1, 2, true), (10, 11, true), (20, 21, true)]);
        let intervals = PostIntervals::new(30);
        let progress = WriterProgress::new(&writer, intervals).unwrap();
        let record = json!(progress);
        assert_eq!(
            serde_json::from_value::<WriterProgress>(record.clone()).unwrap(),
            progress
        );
        for field in [
            "issued",
            "acknowledged",
            "first_started_us",
            "last_started_us",
            "last_finished_us",
            "max_issue_gap_us",
            "max_ack_gap_us",
            "stop_reason",
        ] {
            let mut missing = record.clone();
            assert!(missing.as_object_mut().unwrap().remove(field).is_some());
            assert!(
                serde_json::from_value::<WriterProgress>(missing).is_err(),
                "{field}"
            );
        }
        writer.attempts[0]
            .as_object_mut()
            .unwrap()
            .remove("finished_in_post");
        assert!(WriterProgress::new(&writer, intervals).is_none());
    }

    #[tokio::test(start_paused = true)]
    async fn plan027_writer_reports_post_state_with_a_request_in_flight() {
        for (end, expected) in [
            (PostState::Done, StopReason::InFlightAtPostDone),
            (PostState::TimedOut, StopReason::AdminTimeout),
        ] {
            let post = Cell::new(PostState::Running);
            let failure = Cell::new(None);
            let seed = Bytes::from_static(b"seed");
            let result = run_writer(
                (1, 78, &seed),
                Instant::now(),
                &post,
                &failure,
                Some(|_, _| async {
                    post.set(end);
                    Ok(MutationResult { applied: true })
                }),
            )
            .await;
            assert_eq!(result.stop_reason, expected);
            assert_eq!(result.acknowledged, 1);
            assert_eq!(
                result.last_acknowledged,
                Bytes::from_static(b"m3-writer-1-1")
            );
        }
    }

    fn writer_test_error() -> ClientError {
        ClientError::new(
            ErrorCode::Unavailable,
            hydracache_client_hc2::RetryAdvice::Never,
            "injected writer failure",
        )
    }

    #[cfg(not(feature = "od7-read-trace"))]
    #[tokio::test(start_paused = true)]
    async fn plan027_writers_stop_on_first_error_without_trace() {
        let posted = Instant::now();
        let post_done = Cell::new(PostState::Running);
        let failure = Cell::new(None);
        let seed = Bytes::from_static(b"seed");
        let second_started = &tokio::sync::Notify::new();
        let first = run_writer(
            (1, 149, &seed),
            posted,
            &post_done,
            &failure,
            Some(|seq, _| async move {
                assert_eq!(seq, 1);
                second_started.notified().await;
                Err(writer_test_error())
            }),
        );
        let failure = &failure;
        let second = run_writer(
            (2, 78, &seed),
            posted,
            &post_done,
            failure,
            Some(|seq, _| async move {
                assert_eq!(seq, 1);
                second_started.notify_one();
                tokio::time::sleep(Duration::from_millis(1)).await;
                assert!(failure.get().is_some());
                Ok(MutationResult { applied: true })
            }),
        );
        let (first, second) = tokio::join!(biased; first, second);
        let failure = failure.get().unwrap();
        assert_eq!((failure.slot, failure.seq), (1, 1));
        assert_eq!(first.attempts.len(), 1);
        assert_eq!(first.attempts[0]["outcome"], "sdk_error");
        assert_eq!(second.attempts.len(), 1);
        assert_eq!(second.attempts[0]["outcome"], "applied");
        assert!(
            failure.finished_us < u128::from(second.attempts[0]["finished_us"].as_u64().unwrap())
        );
        assert!(post_done.get() == PostState::Running);
    }

    #[cfg(feature = "od7-read-trace")]
    async fn writer_attempt_limit(post_finishes_before_reply: bool) -> WriterResult {
        let posted = Instant::now();
        let post_done = &Cell::new(PostState::Running);
        let final_reply = &Cell::new(false);
        let failure = Cell::new(None);
        let seed = Bytes::from_static(b"seed");
        let mut writer = std::pin::pin!(run_writer(
            (1, 149, &seed),
            posted,
            post_done,
            &failure,
            Some(|seq, _| async move {
                if seq == MAX_ATTEMPTS {
                    // Force the writer's next consume_budget to yield.
                    while tokio::task::coop::has_budget_remaining() {
                        tokio::task::consume_budget().await;
                    }
                    if post_finishes_before_reply {
                        post_done.set(PostState::Done);
                    }
                    final_reply.set(true);
                }
                Ok(MutationResult { applied: true })
            }),
        ));
        let result = std::future::poll_fn(|cx| {
            let poll = writer.as_mut().poll(cx);
            if final_reply.get() && post_done.get() == PostState::Running {
                assert!(
                    poll.is_pending(),
                    "POST must finish at the final budget yield"
                );
                post_done.set(PostState::Done);
            }
            poll
        })
        .await;
        assert_eq!(result.acknowledged, MAX_ATTEMPTS);
        assert_eq!(result.attempts.last().unwrap()["seq"], MAX_ATTEMPTS);
        result
    }

    #[cfg(feature = "od7-read-trace")]
    #[tokio::test(start_paused = true)]
    async fn plan027_writers_latch_attempt_limit_before_yield() {
        assert_eq!(
            writer_attempt_limit(false).await.stop_reason,
            StopReason::AttemptLimit
        );
    }

    #[cfg(feature = "od7-read-trace")]
    #[tokio::test(start_paused = true)]
    async fn plan027_writers_post_done_before_last_reply_does_not_hit_limit() {
        assert_eq!(
            writer_attempt_limit(true).await.stop_reason,
            StopReason::InFlightAtPostDone
        );
    }

    #[cfg(feature = "od7-read-trace")]
    #[tokio::test(start_paused = true)]
    async fn plan027_writers_continue_after_unknown() {
        let posted = Instant::now();
        let post_done = Cell::new(PostState::Running);
        let failure = Cell::new(None);
        let seed = Bytes::from_static(b"seed");
        let each_retried = tokio::sync::Barrier::new(3);
        let post_finished = tokio::sync::Barrier::new(3);
        let writer = |slot| {
            let each_retried = &each_retried;
            let post_finished = &post_finished;
            run_writer(
                (slot, 149, &seed),
                posted,
                &post_done,
                &failure,
                Some(move |seq, value| async move {
                    assert_eq!(value, Bytes::from(format!("m3-writer-{slot}-{seq}")));
                    match (slot, seq) {
                        (1, 1) => Err(writer_test_error()),
                        (2, 1) => Ok(MutationResult { applied: true }),
                        (_, 2) => {
                            each_retried.wait().await;
                            post_finished.wait().await;
                            Ok(MutationResult { applied: true })
                        }
                        _ => panic!("writer issued another PUT after POST completed"),
                    }
                }),
            )
        };
        let (first, second, ()) = timeout(Duration::from_secs(2), async {
            tokio::join!(biased; writer(1), writer(2), async {
                each_retried.wait().await;
                post_done.set(PostState::Done);
                post_finished.wait().await;
            })
        })
        .await
        .expect("both writers must issue seq=2 after writer 1 fails");
        for (slot, result) in [(1, first), (2, second)] {
            assert_eq!(result.attempts.len(), 2);
            assert_eq!(result.attempts[1]["seq"], 2);
            assert_eq!(result.attempts[1]["outcome"], "applied");
            assert_eq!(
                result.attempts[1]["value_sha256"],
                sha256_hex(format!("m3-writer-{slot}-2").as_bytes())
            );
        }
    }

    #[cfg(feature = "od7-read-trace")]
    #[tokio::test(start_paused = true)]
    async fn plan027_writers_keep_first_error_and_inflight_at_post_completion() {
        let posted = Instant::now();
        let post_done = Cell::new(PostState::Running);
        let failure = Cell::new(None);
        let seed = Bytes::from_static(b"seed");
        let second_started = tokio::sync::Notify::new();
        let first_retried = tokio::sync::Notify::new();
        let post_finished = tokio::sync::Barrier::new(3);
        let first_put = |seq, _| {
            let second_started = &second_started;
            let first_retried = &first_retried;
            let post_finished = &post_finished;
            async move {
                match seq {
                    1 => {
                        second_started.notified().await;
                        Err(writer_test_error())
                    }
                    2 => {
                        first_retried.notify_one();
                        post_finished.wait().await;
                        Ok(MutationResult { applied: true })
                    }
                    _ => panic!("first writer issued a PUT after POST completed"),
                }
            }
        };
        let second_put = |seq, _| {
            let second_started = &second_started;
            let post_finished = &post_finished;
            async move {
                assert_eq!(seq, 1);
                second_started.notify_one();
                post_finished.wait().await;
                Err(writer_test_error())
            }
        };
        let first = run_writer(
            (1, 149, &seed),
            posted,
            &post_done,
            &failure,
            Some(first_put),
        );
        let second = run_writer(
            (2, 78, &seed),
            posted,
            &post_done,
            &failure,
            Some(second_put),
        );
        let (first, second, post_finished_us) = timeout(Duration::from_secs(2), async {
            tokio::join!(biased; first, second, async {
                first_retried.notified().await;
                let first = failure.get().expect("first PUT error recorded before retry");
                assert_eq!((first.slot, first.seq), (1, 1));
                tokio::time::advance(Duration::from_millis(1)).await;
                post_done.set(PostState::Done);
                let finished_us = posted.elapsed().as_micros();
                post_finished.wait().await;
                finished_us
            })
        })
        .await
        .expect("POST waits until writer 1 has issued its next operation");
        let first_failure = failure.get().unwrap();
        assert_eq!((first_failure.slot, first_failure.seq), (1, 1));
        assert!(first_failure.finished_us < post_finished_us);
        assert_eq!(first.attempts.len(), 2);
        assert_eq!(second.attempts.len(), 1);
        assert_eq!(first.attempts[0]["outcome"], "sdk_error");
        assert_eq!(first.attempts[1]["outcome"], "applied");
        assert_eq!(second.attempts[0]["outcome"], "sdk_error");
        for attempt in [&first.attempts[1], &second.attempts[0]] {
            assert!(u128::from(attempt["started_us"].as_u64().unwrap()) < post_finished_us);
            assert!(u128::from(attempt["finished_us"].as_u64().unwrap()) >= post_finished_us);
        }
    }
}
