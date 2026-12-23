#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
fn first_release_refusal(path: &std::path::Path) -> Option<&'static str> {
    match std::fs::symlink_metadata(path) {
        Ok(_) => Some("external_disk_stop_at_first_release"),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            match path.parent().and_then(|parent| std::fs::metadata(parent).ok()) {
                Some(parent) if parent.is_dir() => None,
                _ => Some("missing_stop_directory_at_first_release"),
            }
        }
        Err(_) => Some("unreadable_stop_at_first_release"),
    }
}

#[cfg(all(test, target_os = "linux", feature = "od7-read-trace"))]
async fn local184_stop_case(paced: bool) {
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::time::Duration;

    let temp = tempfile::tempdir().unwrap();
    let stop_path = temp.path().join("STOP");
    let stop = AtomicBool::new(false);
    let count = 3;
    let rate = 500.0;
    for marker in ["absent", "present", "missing_directory"] {
        let marker_path = if marker == "missing_directory" {
            temp.path().join("absent").join("STOP")
        } else {
            stop_path.clone()
        };
        if marker == "present" {
            std::fs::write(&marker_path, b"").unwrap();
        }
        let clock = Clock::capture(Duration::from_millis(20));
        let mut timer = paced.then(|| AbsolutePacer::start_on(clock, count, rate, None).unwrap());
        let mode = if paced { Mode::Paced { rate } } else { Mode::Closed };
        let mut reason = None;
        let mut window_closed = false;
        let mut trace = DispatchTrace::default();
        let phase = run_pair_phase(
            count, mode, if paced { 1024 } else { 1 }, Completion::Noop,
            PairObservation {
                clock, timer: timer.as_mut(), stop: &stop, first_release_stop: &marker_path,
                at_window_end: &mut || { window_closed = true; }, stop_reason: &mut reason,
            },
            &mut trace,
            |row, start| async move { super::h4::noop_operation(row, start) },
        ).await;
        assert!(window_closed);
        assert!(!stop.load(Ordering::Relaxed), "polling flag must remain clear");
        let expected = match marker {
            "absent" => None,
            "present" => Some("external_disk_stop_at_first_release"),
            _ => Some("missing_stop_directory_at_first_release"),
        };
        assert_eq!(reason, expected);
        if expected.is_some() {
            assert!(trace.releases.is_empty());
            assert!(phase.attempts.is_empty());
        } else {
            assert_eq!(trace.releases.len(),count);
            assert_eq!(trace.reaps.len(),count);
            assert_eq!(phase.attempts.len(),count);
            assert_eq!(phase.first_failure_id,None);
        }
        let timer = timer.map(AbsolutePacer::finish);
        println!("paced={paced} marker={marker} releases={} attempts={} reason={reason:?} timer={}",
                 trace.releases.len(), phase.attempts.len(), timer.is_some());
    }
}

#[cfg(all(test, target_os = "linux", feature = "od7-read-trace"))]
#[tokio::test]
async fn local184_p_first_release_closed() {
    local184_stop_case(false).await;
}

#[cfg(all(test, target_os = "linux", feature = "od7-read-trace"))]
#[tokio::test]
async fn local184_p_first_release_paced() {
    local184_stop_case(true).await;
}
