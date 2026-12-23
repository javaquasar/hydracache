//! Test-only guard at the C1 workload entry points, before any work is issued.
//! Inactive in ordinary fixtures. There is deliberately no per-request probe.
use std::sync::atomic::{AtomicUsize, Ordering};

#[derive(Clone, Copy, Debug)]
pub(super) enum Path {
    Plan,
    DriverPreload,
    PlannedPreload,
    Warmup,
    Snapshot,
    Block,
    Dispatch,
}

static CALLS: [AtomicUsize; 7] = [const { AtomicUsize::new(0) }; 7];

pub(super) fn entering(path: Path) {
    if std::env::var_os("OD7_199_MODE").is_some() {
        CALLS[path as usize].fetch_add(1, Ordering::SeqCst);
        panic!("idle probe attempted to enter {path:?}");
    }
}

pub(super) fn counts() -> serde_json::Value {
    assert_eq!(std::env::var("OD7_199_MODE").as_deref(), Ok("idle199"));
    let counts = CALLS.each_ref().map(|n| n.load(Ordering::SeqCst));
    assert_eq!(counts, [0; 7]);
    serde_json::json!({"plan":counts[0],"driver_preload":counts[1],"planned_preload":counts[2],
        "warmup":counts[3],"snapshot":counts[4],"block":counts[5],"dispatch":counts[6]})
}

#[test]
#[ignore = "isolated denial model with OD7_199_MODE set, no daemons"]
fn local199_tripwire() {
    use super::schedule::{model, CellPlan};
    use std::panic::catch_unwind;

    // This helper really calls CellPlan::build. The first instruction must reject it.
    fn nested() {
        let p = model([96, 85, 90]);
        let _ = CellPlan::build(&p, ("read", "owner", 128), "must-stop", 75007, 1);
    }
    let _ = counts();
    assert!(catch_unwind(nested).is_err());
    assert_eq!(CALLS[0].load(Ordering::SeqCst), 1);
    for path in [
        Path::DriverPreload,
        Path::PlannedPreload,
        Path::Warmup,
        Path::Snapshot,
        Path::Block,
        Path::Dispatch,
    ] {
        assert!(catch_unwind(|| entering(path)).is_err());
    }
    assert_eq!(CALLS.each_ref().map(|n| n.load(Ordering::SeqCst)), [1; 7]);
    assert!(catch_unwind(counts).is_err());
}
