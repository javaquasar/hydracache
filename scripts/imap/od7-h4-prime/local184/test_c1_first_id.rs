use super::*;

#[tokio::test]
async fn native_stop_prevents_first_id() {
    // At loop entry the monitor has not seen the marker. Only the synchronous
    // before-first-ID check can stop release and spawn.
    let folder = tempfile::tempdir().unwrap();
    let path = folder.path().join("STOP");
    std::fs::write(&path, "stop").unwrap();
    let flag = std::sync::atomic::AtomicBool::new(false);
    let mut reason = None;
    let mut trace = DispatchTrace::with_capacity(2);
    let phase = run_pair_phase(
        2, Mode::Closed, 1, Completion::Noop,
        PairObservation {
            clock: Clock::capture(std::time::Duration::ZERO), timer: None,
            stop: &flag, at_window_end: &mut || {}, stop_reason: &mut reason,
            first_id_stop: Some(&path),
        },
        &mut trace,
        |_, _| async { panic!("operation must never be reached") },
    ).await;
    assert_eq!(reason, Some("clean_c1_first_id_stop"));
    assert!(phase.attempts.is_empty());
    assert!(trace.releases.is_empty());
    assert!(trace.reaps.is_empty());
    assert_eq!(trace.active_at_window_end, 0);
}

