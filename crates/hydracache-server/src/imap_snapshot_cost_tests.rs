// Diagnostic for the journal portion of Install. Every mode takes the real
// applied-state mutex on the same otherwise-idle single voter. The receiver
// tests exercise authority changes with real admission checks.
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
        // Round zero warms all modes. Rotate order to scatter storage effects.
        for populated in [false, true] {
            for pair in 0..=8 {
                for position in 0..3 {
                    let mode = (pair + position) % 3;
                    let path = dir.path().join(format!("{populated}-{pair}-{position}"));
                    let target = ValueJournal::open(&path).unwrap();
                    if populated {
                        let stale = write(&target, None, "stale", Some(vec![1]), Some(30));
                        write(&target, Some(stale), "stale-tail", Some(vec![2]), None);
                        assert!(target
                            .0
                            .contains_key(record_key(prefix.partition, "stale"))
                            .unwrap());
                        assert!(target
                            .0
                            .contains_key(expiry_key(prefix.partition, "stale"))
                            .unwrap());
                    }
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
                    let mut cuts = Vec::with_capacity(4);
                    let mut prepare_ns = 0;
                    let started = Instant::now();
                    macro_rules! cut {
                        ($action:expr) => {{
                            let requested = Instant::now();
                            let (entered, exiting, result) = raft
                                .with_applied_partition_snapshot(|snapshot| {
                                    let entered = Instant::now();
                                    assert_eq!(snapshot.applied_index, snapshot.commit_index);
                                    let result = $action;
                                    (entered, Instant::now(), result)
                                })
                                .unwrap();
                            let returned = Instant::now();
                            cuts.push((
                                entered.duration_since(requested).as_nanos(),
                                exiting.duration_since(entered).as_nanos(),
                                returned.duration_since(entered).as_nanos(),
                            ));
                            result
                        }};
                    }
                    cut!(());
                    let mut prepare = || {
                        let before = Instant::now();
                        let prepared = target
                            .prepare_snapshot_install(&manifest, |_| true)
                            .unwrap();
                        prepared.recheck_root().unwrap();
                        prepare_ns = before.elapsed().as_nanos();
                        prepared
                    };
                    let ack = if mode == 2 {
                        let prepared = prepare();
                        let fenced = cut!(prepared.fence()).unwrap();
                        let written = fenced.write_rows().unwrap();
                        let published = cut!(written.publish()).unwrap();
                        let receipt = published.finish();
                        cut!(());
                        receipt
                    } else {
                        cut!(prepare()
                            .fence()
                            .unwrap()
                            .write_rows_mode(mode == 1)
                            .unwrap()
                            .publish()
                            .unwrap()
                            .finish())
                    }
                    .unwrap();
                    let finished = Instant::now();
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
                                eprintln!(
                                    "{profile} {pair} {position} reopen {reopen_retries} {err}"
                                );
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
                    assert!(!reopened
                        .0
                        .contains_key(expiry_key(prefix.partition, "stale"))
                        .unwrap());
                    let row = serde_json::json!({
                        "profile": profile, "bytes": image.len(), "chunks": manifest.chunks(),
                        "rows": rows, "retained": expected.2, "root": expected.0,
                        "pair": pair, "position": position, "populated": populated,
                        "mode": (["one_operation_guarded", "bounded_guarded", "bounded_staged"][mode]),
                        "cuts": cuts.len(),
                        "request_to_callback_ns": cuts.iter().map(|(entry, _, _)| entry).collect::<Vec<_>>(),
                        "callback_ns": cuts.iter().map(|(_, held, _)| held).collect::<Vec<_>>(),
                        "callback_to_return_ns": cuts.iter().map(|(_, _, held)| held).collect::<Vec<_>>(),
                        "callback_sum_ns": cuts.iter().map(|(_, held, _)| held).sum::<u128>(),
                        "callback_max_ns": cuts.iter().map(|(_, held, _)| held).max(),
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
}

#[test]
#[ignore = "explicit local file-backed metadata scan diagnostic"]
fn m12_install_observation_cost_local() {
    let dir = tempfile::tempdir().unwrap();
    let journal = ValueJournal::open(dir.path()).unwrap();
    for id in 0..271 {
        let mut prefix = None;
        for i in 0..16 {
            prefix = Some(write_row(
                PartitionId::new(id),
                &journal,
                prefix,
                &format!("row-{i}"),
                Some(vec![255; 1024]),
                None,
                true,
            ));
        }
    }
    let mut scans = Vec::new();
    for _ in 0..64 {
        let start = Instant::now();
        assert!(matches!(
            journal.install_observation(),
            InstallObservation::Observed {
                fenced_count: 0,
                ..
            }
        ));
        scans.push(start.elapsed().as_nanos());
    }
    scans.sort_unstable();
    eprintln!(
        "install observation across 271 populated partitions: p50={} ns p95={} ns max={} ns",
        scans[32], scans[60], scans[63]
    );
}

#[test]
fn m13_snapshot_byte_limits_refuse_the_first_excess_byte() {
    // Exercise the real counting writer without constructing a 256 MiB Vec.
    let chunk = [0u8; crate::imap_value_repair::CHUNK_BYTES];
    for limit in [MAX_IMAGE_ROW_BYTES, MAX_IMAGE_META_BYTES, MAX_IMAGE_BYTES] {
        let mut writer = BoundedWriter::new(std::io::sink(), limit);
        for _ in 0..limit / chunk.len() - 1 {
            writer.write_all(&chunk).unwrap();
        }
        writer.write_all(&chunk[..chunk.len() - 1]).unwrap();
        assert_eq!(writer.remaining, 1);
        assert!(writer.write_all(&[0, 0]).is_err());
        assert_eq!(writer.remaining, 1);
        writer.write_all(&[0]).unwrap();
        assert_eq!(writer.remaining, 0);
        assert!(writer.write_all(&[0]).is_err());
    }
    for limit in [MAX_IMAGE_ROW_BYTES, MAX_IMAGE_META_BYTES] {
        let mut object = vec![b' '; limit];
        object[0] = b'{';
        object[limit - 1] = b'}';
        assert_eq!(read_object(&mut object.as_slice(), limit).unwrap(), object);
        object.insert(1, b' ');
        assert!(read_object(&mut object.as_slice(), limit).is_err());
    }
    let mut transfer = manifest(None, b"{}");
    transfer.image_len = MAX_IMAGE_BYTES;
    assert!(transfer.is_bounded());
    assert_eq!(transfer.chunks(), 4096);
    assert_eq!(transfer.chunk_len(4095), Some(chunk.len()));
    assert_eq!(transfer.chunk_len(4096), None);
    transfer.image_len += 1;
    assert!(!transfer.is_bounded());
}
