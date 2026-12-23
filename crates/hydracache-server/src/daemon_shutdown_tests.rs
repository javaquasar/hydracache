use super::*;

const BUDGET: Duration = Duration::from_secs(10);
const HC2: &str = "HC/2 listener";
const R9: &str = "R9 worker";

fn assert_near_time(observed: Instant, expected: Instant) {
    assert!(observed >= expected);
    assert!(observed - expected <= Duration::from_millis(1));
}

#[tokio::test(start_paused = true)]
async fn partial_timeout_consumes_each_result_once_in_either_registration_order() {
    for (fast, slow, order) in [
        (HC2, R9, [HC2, R9]),
        (HC2, R9, [R9, HC2]),
        (R9, HC2, [R9, HC2]),
        (R9, HC2, [HC2, R9]),
    ] {
        let (shutdown, _) = watch::channel(false);
        let mut tasks = DaemonTasks::default();
        for name in order {
            tasks.spawn(name, async move {
                if name == slow {
                    pending().await
                } else {
                    Ok(())
                }
            });
        }
        let mut calls = 0;
        let started = Instant::now();
        let report = tasks
            .finish(&shutdown, None, BUDGET, |stopped, deadline| {
                calls += 1;
                assert!(!stopped);
                assert_eq!(deadline, started + BUDGET);
                Ok(())
            })
            .await;
        assert_eq!(calls, 1);
        assert!(*shutdown.borrow());
        assert_eq!(report.events.len(), 2);
        assert_eq!(report.events[0].name, fast);
        assert_eq!(report.events[0].outcome, Outcome::Completed);
        assert_eq!(report.events[0].observed_at, started);
        assert_eq!(report.events[1].name, slow);
        assert_eq!(report.events[1].outcome, Outcome::Cancelled);
        assert_near_time(report.finalizer_started_at, started + BUDGET * 9 / 10);
        assert_eq!(report.finished_at, report.finalizer_started_at);
        let error = report.into_result().unwrap_err();
        assert!(error.contains("client listener drain exceeded configured deadline"));
        assert!(error.contains(&format!("{slow}: was cancelled")));
    }
}

#[tokio::test(start_paused = true)]
async fn success_records_both_completion_orders_and_one_finalization() {
    for (first, last) in [(HC2, R9), (R9, HC2)] {
        let (shutdown, _) = watch::channel(false);
        let mut tasks = DaemonTasks::default();
        let started = Instant::now();
        for name in [HC2, R9] {
            let delay = if name == first { 1 } else { 2 };
            tasks.spawn(name, async move {
                tokio::time::sleep_until(started + Duration::from_secs(delay)).await;
                Ok(())
            });
        }
        let mut calls = 0;
        let report = tasks
            .finish(&shutdown, None, BUDGET, |stopped, _| {
                calls += 1;
                assert!(stopped);
                Ok(())
            })
            .await;
        assert_eq!(calls, 1);
        assert_eq!(report.events.len(), 2);
        assert_eq!(report.events[0].name, first);
        assert_eq!(report.events[1].name, last);
        assert!(report
            .events
            .iter()
            .all(|event| event.outcome == Outcome::Completed));
        assert_near_time(
            report.events[0].observed_at,
            started + Duration::from_secs(1),
        );
        assert_near_time(
            report.finalizer_started_at,
            started + Duration::from_secs(2),
        );
        assert_eq!(report.into_result(), Ok(()));
    }
}

#[tokio::test(start_paused = true)]
async fn hc2_and_r9_errors_survive_a_previously_selected_stop() {
    let (shutdown, _) = watch::channel(false);
    let mut tasks = DaemonTasks::default();
    for (name, reason) in [(HC2, "transport failed"), (R9, "stage failed")] {
        let mut stop = shutdown.subscribe();
        tasks.spawn(name, async move {
            let _ = stop.wait_for(|requested| *requested).await.unwrap();
            Err(reason.into())
        });
    }
    let mut calls = 0;
    let report = tasks
        .finish(
            &shutdown,
            Some("signal failed".into()),
            BUDGET,
            |stopped, _| {
                calls += 1;
                assert!(stopped);
                Ok(())
            },
        )
        .await;
    assert_eq!(calls, 1);
    assert_eq!(report.events.len(), 2);
    assert!(report
        .events
        .iter()
        .all(|event| matches!(&event.outcome, Outcome::Failed(_))));
    let error = report.into_result().unwrap_err();
    assert!(error.contains("signal failed"));
    assert!(error.contains("HC/2 listener: transport failed"));
    assert!(error.contains("R9 worker: stage failed"));
}

#[tokio::test(start_paused = true)]
async fn early_normal_worker_exit_does_not_mask_a_failure() {
    let (shutdown, _) = watch::channel(false);
    let mut tasks = DaemonTasks::default();
    let started = Instant::now();
    tasks.spawn(R9, async { Ok(()) });
    tasks.spawn(HC2, async move {
        tokio::time::sleep_until(started + Duration::from_secs(1)).await;
        Err("transport failed".into())
    });
    tasks.wait_for_failure().await;
    assert_near_time(Instant::now(), started + Duration::from_secs(1));
    let report = tasks
        .finish(&shutdown, None, BUDGET, |stopped, _| {
            assert!(stopped);
            Ok(())
        })
        .await;
    assert_eq!(report.events.len(), 2);
    assert_eq!(report.events[0].name, R9);
    assert_eq!(report.events[0].outcome, Outcome::Completed);
    assert_eq!(
        report.into_result().unwrap_err(),
        "HC/2 listener: transport failed"
    );
}

#[tokio::test(start_paused = true)]
async fn panic_cancellation_and_missing_result_prevent_safe_finalization() {
    let (shutdown, _) = watch::channel(false);
    let mut tasks = DaemonTasks::default();
    tasks.spawn("missing", async { Ok(()) });
    // Simulate losing the result channel while the role remains registered.
    tasks.joins.detach_all();
    tasks.spawn("panic", async { panic!("task crashed") });
    tasks.spawn("cancel", pending()).abort();

    let mut calls = 0;
    let report = tasks
        .finish(&shutdown, None, BUDGET, |stopped, _| {
            calls += 1;
            assert!(!stopped);
            Ok(())
        })
        .await;
    assert_eq!(calls, 1);
    assert_eq!(report.events.len(), 3);
    let error = report.into_result().unwrap_err();
    assert!(error.contains("panic: panicked") && error.contains("task crashed"));
    assert!(error.contains("cancel: was cancelled"));
    assert!(error.contains("missing: lost its result"));
}

#[tokio::test(start_paused = true)]
async fn finalizer_success_after_deadline_is_a_failure() {
    let (shutdown, _) = watch::channel(false);
    let mut calls = 0;
    let report = DaemonTasks::default()
        .finish(
            &shutdown,
            None,
            Duration::from_millis(1),
            |stopped, deadline| {
                calls += 1;
                assert!(stopped);
                assert!(*shutdown.borrow());
                tokio::time::resume();
                std::thread::sleep(
                    deadline.saturating_duration_since(Instant::now()) + Duration::from_millis(1),
                );
                Ok(())
            },
        )
        .await;
    assert_eq!(calls, 1);
    assert!(report.exceeded_deadline);
    assert_eq!(
        report.into_result().unwrap_err(),
        "daemon shutdown exceeded configured deadline"
    );
}
