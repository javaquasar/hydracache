//! Isolated cancellation and timing controls, never a release measurement.
use super::*;

pub(super) fn enabled() -> bool {
    std::env::var("OD7_LOCAL_190_TRACE").as_deref() == Ok("1")
}

pub(super) fn record_stop(root: &Path, signal: &AtomicBool, disk_fault: bool, simulated: bool) {
    let seen = monotonic_ns();
    signal.store(true, Ordering::Release);
    let set = monotonic_ns();
    let marker = root.join("stop");
    let published = if disk_fault {
        let before = monotonic_ns();
        let result = fs::File::create_new(marker);
        let after = monotonic_ns();
        Some(
            json!({"before_ns":before,"after_ns":after,"created":result.is_ok(),
        "error":result.err().map(|e|e.to_string())}),
        )
    } else {
        None
    };
    save_sidecar(
        root.join("imap-stop.pending"),
        &json!({"observed_ns":seen,"flag_ns":set,
        "source":if disk_fault{"reserve_monitor"}else{"r9_marker"},"injected":simulated,"publication":published}),
    );
    fs::rename(root.join("imap-stop.pending"), root.join("imap-stop.json")).unwrap();
}

pub(super) async fn snapshot(driver: &Driver<'_>, plan: &CellPlan<'_>, path: &Path) {
    snapshot_checked(driver, plan, path, None).await
}

fn read_allowed(stop: Option<&AtomicBool>) -> bool {
    !stop.is_some_and(|flag| flag.load(Ordering::Acquire))
}

#[test]
fn local201_cancel_during_state_read() {
    let stop = AtomicBool::new(false);
    let mut issued = 0;
    for _ in 0..271 {
        if !read_allowed(Some(&stop)) {
            break;
        }
        issued += 1;
        stop.store(true, Ordering::Release);
    }
    assert_eq!(issued, 1);
    assert!(!read_allowed(Some(&stop)));
    assert!(read_allowed(None));
}

pub(super) async fn snapshot_checked(
    driver: &Driver<'_>,
    plan: &CellPlan<'_>,
    path: &Path,
    stop: Option<&AtomicBool>,
) {
    crate::imap_od7::idle_guard::entering(crate::imap_od7::idle_guard::Path::Snapshot);
    let started = monotonic_ns();
    let expected = planned::payload(plan.seed, plan.payload_bytes, 0);
    let mut keys = vec![];
    for (p, &slot) in driver.placement.primary.iter().enumerate() {
        let key = plan.keys[p][0].clone();
        if !read_allowed(stop) {
            save_sidecar(
                path.with_extension("partial.json"),
                &json!({"started_ns":started,"finish_ns":monotonic_ns(),"keys":keys,"stop":true}),
            );
            panic!("stop before state GET");
        }
        let observed = driver.host.clients[slot]
            .get(key.clone().into(), None)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(observed.value, expected);
        keys.push(
            json!({"partition":p,"owner":slot,"key":crate::sha256_hex(key.as_bytes()),
            "value":crate::sha256_hex(&observed.value),"has_expiry":observed.expires_at.is_some()}),
        );
    }
    save_sidecar(
        path.to_owned(),
        &json!({"started_ns":started,"finish_ns":monotonic_ns(),"keys":keys}),
    );
}

pub(super) async fn finish(
    driver: &Driver<'_>,
    output: &Path,
    plan: &CellPlan<'_>,
    evidence: &PhaseEvidence,
    write: bool,
) {
    let limit = Instant::now() + Duration::from_secs(40);
    while !(0..3).all(|s| driver.root.join(format!("trace-{s}.json")).is_file()) {
        assert!(Instant::now() < limit, "trace barrier missing");
        sleep(Duration::from_millis(10)).await;
    }
    let scope = std::env::var("OD7_LOCAL_SCOPE").unwrap();
    let stopped = evidence.stop_reason.is_some();
    let control = matches!(scope.as_str(), "hold190" | "disk190");
    let mut stops = Vec::new();
    for slot in 0..3 {
        let v = read(driver.root.join(format!("results/2-{slot}.json")));
        assert_eq!(v["registration_sha256"], driver.registration);
        stops.push(v["series"]["stopped"].clone());
    }
    let expected_disk = scope == "disk190";
    if stopped {
        while !driver.root.join("imap-stop.json").exists() {
            assert!(Instant::now() < limit, "missing IMap signal");
            sleep(Duration::from_millis(10)).await;
        }
        let m = read(driver.root.join("imap-stop.json"));
        assert_eq!(m["injected"], expected_disk);
        assert!(
            m["source"] == "r9_marker" || expected_disk,
            "real reserve failure"
        );
    }
    // The issuing phase and all probe senders have drained. A separate set
    // of GETs is allowed only after confirming the real free-space reserve.
    check_reserve(driver.root, &mut std::io::sink()).unwrap();
    let label = output.file_name().unwrap().to_str().unwrap();
    driver.observe(&format!("{label}/after")).await;
    if !write {
        snapshot(driver, plan, &output.join("state-after.json")).await;
        assert_eq!(
            read(output.join("state-before.json"))["keys"],
            read(output.join("state-after.json"))["keys"]
        );
        driver.observe(&format!("{label}/after-readback")).await;
    }
    if control {
        assert!(stopped && evidence.ledger.first_failure_id.is_none());
        assert!(evidence
            .ledger
            .attempts
            .iter()
            .all(|row| row.sample().is_some()));
        if expected_disk {
            assert!(stops.iter().all(|r| r == "disabled"));
        } else {
            assert_eq!(stops[2], "direction_busy");
        }
    } else {
        driver.collect(10002).await;
    }
}
