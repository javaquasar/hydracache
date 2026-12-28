use super::*;

use tokio::sync::mpsc;

fn anonymous_put(value: &[u8]) -> ClientRequest {
    let (ns, key) = parts();
    ClientRequest::Put {
        ns,
        key,
        value: value.to_vec(),
        ttl_ms: None,
        dimensions: Vec::new(),
    }
}

async fn put(
    fixture: &Fixture,
    deadline: Instant,
    routed_epoch: Option<ClusterEpoch>,
) -> Result<AppliedOutcome, ClientErrorEnvelope> {
    let request = ClientRequestEnvelope::new("path", anonymous_put(b"v2"));
    fixture
        .backend
        .write_at_proven("tenant", &request, MAX_VALUE_BYTES, deadline, routed_epoch)
        .await
}

fn one_path(paths: &mut mpsc::UnboundedReceiver<put_path::Path>) -> put_path::Path {
    let path = paths.try_recv().expect("one completed owner path");
    assert!(paths.try_recv().is_err());
    assert_eq!(path.events.first().unwrap().stage, "owner");
    assert_eq!(path.events.last().unwrap().stage, "decision");
    assert!(path
        .events
        .windows(2)
        .all(|pair| pair[0].remaining_us >= pair[1].remaining_us));
    path
}

fn suffix(path: &put_path::Path, expected: &[(&str, &str)]) {
    let stages: Vec<_> = path
        .events
        .iter()
        .map(|event| (event.stage, event.outcome))
        .collect();
    assert!(stages.ends_with(expected), "{stages:?}");
}

fn copies(fixture: &Fixture) -> (u64, u64) {
    (
        fixture.owner.owner_applies(),
        fixture.transport.replicas[0].replica_applies(),
    )
}

#[tokio::test(start_paused = true)]
async fn plan020_confirmation_trace_records_attempts() {
    use super::epoch_reply::put_confirmation::proof::capture_confirmation_trace;
    use confirmation_trace::{LocalImage, Outcome, ProbeResponse};

    for (case, expected, decision) in [
        ("ordinary", &[][..], "success"),
        ("two-transitions", &[Outcome::Confirmed], "success"),
        ("refused", &[Outcome::Rejected], "ambiguous"),
        ("expired", &[Outcome::Expired], "ambiguous"),
        ("image-absent", &[Outcome::Rejected], "ambiguous"),
        ("image-unreadable", &[Outcome::Rejected], "ambiguous"),
        ("cancelled", &[Outcome::Cancelled], "cancelled"),
        (
            "refresh-retry",
            &[Outcome::Retry, Outcome::Confirmed],
            "success",
        ),
    ] {
        let (path, reads) = capture_confirmation_trace(case).await;
        assert_eq!(path.events.last().unwrap().outcome, decision, "{case}");
        assert_eq!(path.refreshed, case == "refresh-retry");
        assert_eq!(
            path.confirmations
                .iter()
                .map(|attempt| attempt.outcome)
                .collect::<Vec<_>>(),
            expected
        );
        for (index, attempt) in path.confirmations.iter().enumerate() {
            assert_eq!(attempt.attempt, index as u64 + 1);
            assert_eq!(attempt.transitions, attempt.epoch - attempt.route_epoch);
            assert!(attempt.effect_index < attempt.last_transition_index);
            assert!(attempt.last_transition_index <= attempt.candidate_index);
            assert_eq!(attempt.acks.len(), 1);
            assert_eq!(attempt.acks[0].prefix, attempt.prefix);
            assert_eq!(attempt.acks[0].replica, attempt.original_roles.backups[0]);
            assert_eq!(attempt.read_index_entered, attempt.context.is_some());
            if attempt.read_index_entered {
                let entered = reads
                    .iter()
                    .position(|row| row["attempt"] == attempt.attempt)
                    .unwrap();
                assert_eq!(
                    reads[entered]["confirmation_of"].as_str(),
                    path.proof_context.as_deref()
                );
                assert_eq!(
                    reads[entered + 1]["context"].as_str(),
                    attempt.context.as_deref()
                );
                assert_eq!(
                    reads[entered + 2]["context"].as_str(),
                    attempt.context.as_deref()
                );
                assert_ne!(attempt.context, path.proof_context);
            }
            if attempt.outcome == Outcome::Confirmed {
                assert!(
                    matches!(attempt.probes[0].response, Some(ProbeResponse::Echo {
                    required: Some(prefix), epoch, ..
                }) if prefix == attempt.prefix && epoch == attempt.epoch)
                );
                let cut = attempt.decision.as_ref().unwrap();
                assert!(cut.remaining_ns > 0);
                assert!(cut.continuous && cut.no_own_task && cut.admitted && cut.scope_matches);
                assert_eq!(cut.roles, attempt.original_roles);
                assert_eq!(cut.prefix, attempt.prefix);
                assert_eq!(cut.epoch, attempt.epoch);
                assert_eq!(cut.applied, cut.commit);
                assert_eq!(attempt.local_image, Some(LocalImage::Exact));
                assert!(attempt.proof_index.unwrap() <= cut.applied);
                assert_eq!(
                    path.events[path.events.len() - 2].epoch,
                    Some(attempt.epoch)
                );
            } else {
                let image = match case {
                    "image-absent" => Some(LocalImage::Absent),
                    "image-unreadable" => Some(LocalImage::Unreadable),
                    _ => None,
                };
                assert_eq!(attempt.local_image, image, "{case}");
                assert!(attempt.decision.is_none());
                assert_eq!(attempt.proof_index.is_some(), image.is_some(), "{case}");
            }
        }
        if case == "two-transitions" {
            assert_eq!(path.confirmations[0].transitions, 2);
        }
        if case == "cancelled" {
            assert_eq!(reads.last().unwrap()["outcome"], "cancelled");
        }
        eprintln!(
            "PLAN020_B3_TRACE {}",
            serde_json::json!({"case":case, "owner":reads, "put_path":path})
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan019_deadline_path() {
    let fixture = Fixture::new(1).await;
    assert_eq!(
        fixture.command(anonymous_put(b"v1"), None).await,
        Ok(ClientResponse::Stored)
    );
    let epoch = fixture.backend.raft.partition_snapshot().unwrap().epoch;
    let (mut proposed, release) = fixture.owner.pause_put_reply();
    let (capture, mut paths) = mpsc::unbounded_channel();
    let start = Instant::now();
    let budget = Duration::from_millis(20);
    let deadline = start + budget;
    let writer = put_path::CAPTURE.scope(capture, put(&fixture, deadline, Some(epoch)));
    tokio::pin!(writer);
    let prefix = tokio::select! {
        result = &mut writer => panic!("completed before the proposal checkpoint: {result:?}"),
        result = &mut proposed => result.unwrap(),
    };
    let view = fixture.backend.raft.partition_snapshot().unwrap();
    assert_eq!(view.applied_index, view.commit_index);
    assert_eq!(view.value_prefixes[&fixture.partition], prefix);
    assert_eq!(Instant::now(), start);

    tokio::time::advance(budget).await;
    release.send(()).unwrap();
    assert_eq!(writer.await, Err(ambiguous()));
    assert_eq!(Instant::now(), deadline);
    let path = one_path(&mut paths);
    suffix(
        &path,
        &[
            ("certificate", "observed"),
            ("certificate", "deadline_expired"),
            ("decision", "ambiguous"),
        ],
    );
    let tail = &path.events[path.events.len() - 3..];
    assert!(tail.iter().all(|event| event.remaining_us == 0));
    assert_eq!(tail[0].epoch, Some(epoch.value()));
    assert_eq!(copies(&fixture), (2, 2));
    eprintln!("PLAN019 put_path deadline={deadline:?} offset_ms=0 ready=true remaining_us=0 commit={} applied={} observed -> deadline_expired -> ambiguous", view.commit_index, view.applied_index);
}

#[tokio::test]
async fn plan012_put_path_distinguishes_refusals_before_and_after_read_index() {
    let fixture = Fixture::new(1).await;
    let snapshot = fixture.backend.raft.partition_snapshot().unwrap();
    let lane = fixture.owner.lane(fixture.partition).unwrap();
    let busy = lane.writer.try_acquire().unwrap();
    let (capture, mut paths) = mpsc::unbounded_channel();
    let result = put_path::CAPTURE
        .scope(
            capture.clone(),
            put(&fixture, Instant::now() + WRITE_WAIT, None),
        )
        .await;
    assert_eq!(result, Err(before_apply()));
    let path = one_path(&mut paths);
    assert_eq!(path.events.len(), 3);
    assert_eq!((path.start_term, path.start_epoch), (None, None));
    assert!(path.fence_refusal.is_none());
    suffix(
        &path,
        &[("owner", "partition_busy"), ("decision", "before_apply")],
    );
    drop(busy);

    let wrong_epoch = ClusterEpoch::new(snapshot.epoch.value() - 1);
    let result = put_path::CAPTURE
        .scope(
            capture,
            put(&fixture, Instant::now() + WRITE_WAIT, Some(wrong_epoch)),
        )
        .await;
    assert_eq!(result, Err(before_apply()));
    let path = one_path(&mut paths);
    assert_eq!(
        (path.start_term, path.start_epoch),
        (Some(snapshot.term), Some(snapshot.epoch.value()))
    );
    suffix(
        &path,
        &[
            ("authority", "accepted"),
            ("prepare", "started"),
            ("prepare", "route_epoch_refused"),
            ("decision", "before_apply"),
        ],
    );
    assert_eq!(copies(&fixture), (0, 0));
    assert_eq!(fixture.version(), 0);
}

#[tokio::test]
async fn plan012_put_path_distinguishes_local_flush_and_post_backup_fences() {
    let fixture = Fixture::new(1).await;
    fixture
        .owner
        .journal
        .before_next_flush(|| Err(CacheError::Backend("fixture".into())));
    let (capture, mut paths) = mpsc::unbounded_channel();
    let result = put_path::CAPTURE
        .scope(capture, put(&fixture, Instant::now() + WRITE_WAIT, None))
        .await;
    assert_eq!(result, Err(ambiguous()));
    suffix(
        &one_path(&mut paths),
        &[
            ("local_install", "pending"),
            ("local_flush", "started"),
            ("local_flush", "failed"),
            ("decision", "ambiguous"),
        ],
    );
    assert_eq!(copies(&fixture), (0, 0));
    assert_eq!(fixture.version(), 0);

    let fixture = Fixture::new(1).await;
    let raft = fixture.backend.raft.clone();
    fixture.transport.replicas[0]
        .journal
        .before_next_flush(move || {
            advance_term(&raft);
            Ok(())
        });
    let (capture, mut paths) = mpsc::unbounded_channel();
    let result = put_path::CAPTURE
        .scope(capture, put(&fixture, Instant::now() + WRITE_WAIT, None))
        .await;
    assert_eq!(result, Err(ambiguous()));
    let path = one_path(&mut paths);
    suffix(
        &path,
        &[
            ("local_flush", "durable"),
            ("local_authority", "accepted"),
            ("backup", "started"),
            ("backup", "confirmed"),
            ("proposal", "started"),
            ("proposal", "refused"),
            ("decision", "ambiguous"),
        ],
    );
    let refused = &path.events[path.events.len() - 2];
    assert_eq!(refused.term, path.start_term.map(|term| term + 1));
    assert_eq!(refused.epoch, path.start_epoch);
    assert!(path.fence_refusal.is_some());
    assert_eq!(copies(&fixture), (1, 1));
    assert_eq!(fixture.version(), 0);
}

#[tokio::test(start_paused = true)]
async fn plan012_put_path_distinguishes_timeout_and_cancellation_during_backup() {
    for cancel in [false, true] {
        let fixture = Arc::new(Fixture::new(1).await);
        fixture.transport.hold_ack.store(true, Ordering::Release);
        let (capture, mut paths) = mpsc::unbounded_channel();
        let deadline = Instant::now() + Duration::from_millis(100);
        let writer = tokio::spawn({
            let fixture = fixture.clone();
            async move {
                put_path::CAPTURE
                    .scope(capture, put(&fixture, deadline, None))
                    .await
            }
        });
        tokio::time::timeout(WRITE_WAIT, fixture.transport.entered.acquire())
            .await
            .unwrap()
            .unwrap()
            .forget();
        assert_eq!(copies(&fixture), (1, 1));
        assert_eq!(fixture.version(), 0);
        if cancel {
            writer.abort();
            assert!(writer.await.unwrap_err().is_cancelled());
            suffix(
                &one_path(&mut paths),
                &[("backup", "started"), ("decision", "cancelled")],
            );
        } else {
            tokio::time::advance(Duration::from_millis(101)).await;
            assert_eq!(writer.await.unwrap(), Err(ambiguous()));
            let path = one_path(&mut paths);
            suffix(
                &path,
                &[
                    ("backup", "started"),
                    ("deadline", "expired"),
                    ("decision", "ambiguous"),
                ],
            );
            assert_eq!(path.events.last().unwrap().remaining_us, 0);
        }
    }
}

#[tokio::test]
async fn plan012_put_path_observes_exact_certificate_after_epoch_changes() {
    let fixture = Arc::new(Fixture::new(1).await);
    assert_eq!(
        fixture.command(anonymous_put(b"v1"), None).await.unwrap(),
        ClientResponse::Stored
    );
    let (proposed, release) = fixture.owner.pause_put_reply();
    let (capture, mut paths) = mpsc::unbounded_channel();
    let writer = tokio::spawn({
        let fixture = fixture.clone();
        async move {
            put_path::CAPTURE
                .scope(capture, put(&fixture, Instant::now() + WRITE_WAIT, None))
                .await
        }
    });
    let prefix = tokio::time::timeout(WRITE_WAIT, proposed)
        .await
        .unwrap()
        .unwrap();
    assert_eq!(prefix.version, 2);
    assert_eq!(fixture.version(), 2);
    let raft = &fixture.backend.raft;
    raft.join_member(ClusterCandidate::member("new-member"))
        .await
        .unwrap();
    let snapshot = raft.partition_snapshot().unwrap();
    assert_ne!(snapshot.epoch, prefix.epoch);
    assert_eq!(snapshot.value_prefixes[&fixture.partition], prefix);
    assert_eq!(fixture.partition, PartitionId::new(167));
    let placement = fixture
        .owner
        .placement(&snapshot, fixture.partition)
        .unwrap();
    assert_eq!(placement.primary.node.as_str(), "b");
    assert_eq!(placement.backups[0].node.as_str(), "c");
    assert_eq!(placement.primary, fixture.owner.local);
    assert_eq!(
        placement.backups,
        [fixture.transport.replicas[0].local.clone()]
    );
    release.send(()).unwrap();
    assert_eq!(
        writer.await.unwrap(),
        Ok((ClientResponse::Stored, Some(prefix.into())))
    );
    let path = one_path(&mut paths);
    suffix(
        &path,
        &[
            ("proposal", "admitted"),
            ("certificate", "waiting"),
            ("certificate", "epoch_changed_exact"),
            ("certificate", "confirmed_after_epoch_change"),
            ("decision", "success"),
        ],
    );
    let certificate = &path.events[path.events.len() - 3];
    assert_eq!(path.start_epoch, Some(prefix.epoch.value()));
    assert_eq!(certificate.epoch, Some(snapshot.epoch.value()));
    assert_eq!(certificate.term, Some(snapshot.term));
    assert!(path.fence_refusal.is_none());
    assert_eq!(copies(&fixture), (2, 2));
    let history = [b"v1".as_slice(), b"v2".as_slice()];
    assert_eq!(
        fixture.owner.assert_put_history(prefix, &history),
        fixture.transport.replicas[0].assert_put_history(prefix, &history)
    );
}
