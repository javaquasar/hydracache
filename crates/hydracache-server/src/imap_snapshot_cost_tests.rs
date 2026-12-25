// Diagnostic for the journal portion of Install. Both arms use the actual
// applied-state mutex on an otherwise idle single voter. Membership and
// ownership transitions are exercised separately at the receiver entry.
#[test]
#[ignore = "explicit local file-backed repair cost diagnostic"]
fn m12_install_cost_local() {
    use hydracache_cluster_raft::RaftMetadataRuntime;
    use std::fs::OpenOptions;
    use std::time::Instant;

    let output = std::env::var_os("HYDRACACHE_INSTALL_COST_JSONL").unwrap();
    let mut output = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(output)
        .unwrap();
    let raft = RaftMetadataRuntime::single_node("cost", 1).unwrap();
    for (profile, rows, value) in [
        ("one96", 1, vec![0x5a; 96 * 1024]),
        ("rows4097", 4097, vec![b'v']),
        ("over4m", 8, vec![255; 128 * 1024]),
    ] {
        let dir = tempfile::tempdir().unwrap();
        let source = ValueJournal::open(&dir.path().join("source")).unwrap();
        let mut prefix = None;
        for i in 1..=rows {
            prefix = Some(write_row(
                PartitionId::new(7),
                &source,
                prefix,
                &format!("row-{i:04}"),
                Some(value.clone()),
                None,
                profile == "one96" || (profile == "rows4097" && i > rows - 130),
            ));
        }
        let prefix = prefix.unwrap();
        let image = source.export_image(prefix.partition, Some(prefix)).unwrap();
        assert!(profile != "over4m" || image.len() > 4 * 1024 * 1024);
        let manifest = manifest(Some(prefix), &image);
        let expected = source.audit_image(prefix, |_| true).unwrap();
        assert_eq!(expected.0, manifest.plan.snapshot_digest);
        assert_eq!(expected.1, rows);
        // Pair zero warms each arm. Alternate the first arm in each pair.
        for pair in 0..=8 {
            for position in 0..2 {
                let split = (pair + position) % 2 == 0;
                let path = dir.path().join(format!("{pair}-{position}"));
                let target = ValueJournal::open(&path).unwrap();
                let _ = write(&target, None, "stale", Some(vec![1]), Some(30));
                target
                    .receive_image(request(&manifest, RepairStep::Status), |_| true)
                    .unwrap();
                for (i, data) in image
                    .chunks(crate::imap_value_repair::CHUNK_BYTES)
                    .enumerate()
                {
                    let ack = target
                        .receive_image(request(&manifest, chunk(i as u32, data)), |_| true)
                        .unwrap();
                    assert_eq!(ack.next as usize, i + 1);
                }
                let mut cuts = Vec::with_capacity(2);
                let mut prepare_ns = 0;
                let started = Instant::now();
                let prepared = split.then(|| {
                    let enter = raft
                        .with_applied_partition_snapshot(|_| Instant::now())
                        .unwrap();
                    let left = Instant::now();
                    cuts.push((enter.duration_since(started), left.duration_since(enter)));
                    let before = Instant::now();
                    let prepared = target
                        .prepare_snapshot_install(&manifest, |_| true)
                        .unwrap();
                    prepare_ns = before.elapsed().as_nanos();
                    prepared
                });
                let requested = Instant::now();
                let (enter, ack) = raft
                    .with_applied_partition_snapshot(|_| {
                        let enter = Instant::now();
                        let result = if let Some(prepared) = prepared {
                            prepared.install()
                        } else {
                            // Original ordering, one digest and two full scans, all guarded.
                            let before = Instant::now();
                            let prepared = target
                                .prepare_snapshot_install(&manifest, |_| true)
                                .unwrap();
                            prepare_ns = before.elapsed().as_nanos();
                            prepared.publish()
                        };
                        (enter, result)
                    })
                    .unwrap();
                let finished = Instant::now();
                cuts.push((
                    enter.duration_since(requested),
                    finished.duration_since(enter),
                ));
                let ack = ack.unwrap();
                assert!(ack.installed);
                assert_eq!(ack.applied, Some(prefix));
                drop(target);
                // sled can release the file lock after the last handle drops.
                // Keep the first error and every retry outside the timed interval.
                let opening = Instant::now();
                let mut reopen_retries = 0;
                let reopened = loop {
                    match ValueJournal::open(&path) {
                        Ok(db) => break db,
                        Err(err) => {
                            let detail = err.to_string();
                            assert!(
                                detail.contains("could not acquire lock on")
                                    && detail.contains("WouldBlock")
                                    && opening.elapsed() < std::time::Duration::from_secs(2),
                                "{err}"
                            );
                            reopen_retries += 1;
                            eprintln!("{profile} {pair} {position} reopen {reopen_retries} {err}");
                            std::thread::sleep(std::time::Duration::from_millis(5));
                        }
                    }
                };
                let reopen_ns = opening.elapsed().as_nanos();
                assert_eq!(reopened.audit_image(prefix, |_| true).unwrap(), expected);
                assert_eq!(
                    reopened
                        .export_image(prefix.partition, Some(prefix))
                        .unwrap(),
                    image
                );
                assert!(reopened.0.scan_prefix(b"x").next().is_none());
                let row = serde_json::json!({
                    "profile": profile, "bytes": image.len(), "chunks": manifest.chunks(),
                    "rows": rows, "retained": expected.2, "root": expected.0,
                    "pair": pair, "position": position, "split": split,
                    "entry_ns": cuts.iter().map(|(entry, _)| entry.as_nanos()).collect::<Vec<_>>(),
                    "callback_to_return_ns": cuts.iter().map(|(_, held)| held.as_nanos()).collect::<Vec<_>>(),
                    "prepare_ns": prepare_ns,
                    "total_ns": finished.duration_since(started).as_nanos(),
                    "reopen_retries": reopen_retries, "reopen_ns": reopen_ns,
                    "debug": cfg!(debug_assertions)
                });
                writeln!(output, "{row}").unwrap();
            }
        }
    }
}
