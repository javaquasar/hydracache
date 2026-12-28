use super::*;
use crate::imap_hc2_route::OwnerCall;

#[tokio::test(start_paused = true)]
async fn plan020_final_deadline_and_cancellation() {
    for forwarded in [false, true] {
        for offset in [-1, 0, 1] {
            final_deadline(forwarded, offset).await;
        }
    }
    for phase in [
        CancelAt::InitialProof,
        CancelAt::Ack,
        CancelAt::ProposalStorage,
        CancelAt::Proposal,
        CancelAt::PendingCertificate,
        CancelAt::Probe,
        CancelAt::RetryPause,
        CancelAt::ConfirmationProof,
        CancelAt::ConfirmationStorage,
    ] {
        cancel_at(phase).await;
    }
}

async fn final_deadline(forwarded: bool, offset: i64) {
    let mut group = Group::new().await;
    let mut probes = track_probes(&mut group);
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    let backend = Arc::new(backend);
    let profile = deadline_profile();
    let principal = profile.principal();
    let routed = RoutedValueBackend::new(backend.clone(), profile, 1024);
    let backup = &fixture.transport.replicas[0];
    let (proposed, release) = fixture.owner.pause_put_reply();
    let input = ClientRequestEnvelope::new("owner-final-deadline", put(b"first"));
    let deadline = Instant::now() + WRITE_WAIT;
    let epoch = backend.raft.partition_snapshot().unwrap().epoch;
    let mut operation = std::pin::pin!(async {
        if forwarded {
            let call: OwnerCall = serde_json::from_value(serde_json::json!({
                "version": 1, "epoch": epoch, "target": fixture.owner.local,
                "source": backup.local, "partition": fixture.partition, "principal": principal,
                "tenant": "tenant", "expires_at_ms": u64::MAX, "envelope": input,
            }))
            .unwrap();
            routed
                .receive(backup.local.node.as_str(), epoch.value(), call)
                .await
                .outcome
                .map(|response| (response, None))
        } else {
            backend
                .write_at_proven("tenant", &input, 1024, deadline, None)
                .await
        }
    });
    let (prefix, initial) = proposed_with_proof(
        &mut cluster,
        &backend,
        &mut messages,
        operation.as_mut(),
        proposed,
    )
    .await;
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let current = backend.raft.partition_snapshot().unwrap().epoch;
    release.send(()).unwrap();
    let probe = next_probe(operation.as_mut(), &mut probes, backup, prefix, current).await;
    probe.answer.send(ProbeAnswer::Exact).unwrap();
    let fresh = next_quorum(operation.as_mut(), &mut messages).await;
    let context = quorum_context(&fresh);
    assert_ne!(context, initial);
    cluster.drain_until_idle([fresh]);
    let lane = fixture.owner.lane(prefix.partition).unwrap();
    let now = Instant::now();
    let resume = match offset {
        -1 => deadline - Duration::from_millis(1),
        0 => deadline,
        1 => deadline + Duration::from_millis(1),
        _ => unreachable!(),
    };
    let mut clock = std::pin::pin!(tokio::time::advance(resume - now));
    {
        let _storage = lane.storage.try_lock().unwrap();
        assert!(poll_once(operation.as_mut()).is_pending());
        assert!(poll_once(std::pin::pin!(lane.storage.queued.notified())).is_ready());
        assert!(poll_once(clock.as_mut()).is_pending());
        assert_eq!(Instant::now(), resume);
    }
    clock.await;
    let decision = operation.await;
    let expected = if offset < 0 {
        Ok((
            ClientResponse::Stored,
            (!forwarded).then_some(prefix.into()),
        ))
    } else {
        Err(ambiguous())
    };
    assert_eq!(decision, expected, "forwarded={forwarded} offset={offset}");
    assert!(lane.writer.try_acquire().is_ok());
    assert!(lane.storage.try_lock().is_ok());
    assert!(backend
        .raft
        .watch_put(prefix.partition, &fixture.owner.local, 1)
        .unwrap()
        .1
        .is_some());
    assert_first_effect(&cluster, &fixture, prefix);
    fresh_get(&backend, &mut cluster, prefix, &[initial, context]).await;
    eprintln!("owner deadline forwarded={forwarded} offset_ms={offset} reply={decision:?}");
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum CancelAt {
    InitialProof,
    Ack,
    ProposalStorage,
    Proposal,
    PendingCertificate,
    Probe,
    RetryPause,
    ConfirmationProof,
    ConfirmationStorage,
}

async fn cancel_at(phase: CancelAt) {
    let mut group = Group::new().await;
    let mut probes = track_probes(&mut group);
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    let p = fixture.partition;
    let lane = fixture.owner.lane(p).unwrap();
    let input = ClientRequestEnvelope::new("cancelled", put(b"first"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut initial = Box::pin(backend.write_at_proven("tenant", &input, 1024, deadline, None));
    let checkpoint = (!matches!(
        phase,
        CancelAt::InitialProof | CancelAt::Ack | CancelAt::ProposalStorage
    ))
    .then(|| fixture.owner.pause_put_reply());
    let issued = next_quorum(initial.as_mut(), &mut messages).await;
    let mut expected = None;
    if phase != CancelAt::InitialProof {
        cluster.drain_until_idle([issued]);
        if matches!(phase, CancelAt::Ack | CancelAt::ProposalStorage) {
            fixture.transport.hold_ack.store(true, Ordering::Release);
            tokio::select! {
                reply = &mut initial => panic!("write completed before ACK: {reply:?}"),
                permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
            }
            if phase == CancelAt::ProposalStorage {
                let _storage = lane.storage.try_lock().unwrap();
                fixture.transport.release.add_permits(1);
                assert!(poll_once(initial.as_mut()).is_pending());
                assert!(poll_once(std::pin::pin!(lane.storage.queued.notified())).is_ready());
            }
            fixture.transport.hold_ack.store(false, Ordering::Release);
        } else {
            let (mut proposal, resume) = checkpoint.unwrap();
            let prefix = tokio::select! {
                reply = &mut initial => panic!("completed before proposal: {reply:?}"),
                prefix = &mut proposal => prefix.unwrap(),
            };
            let outbound = backend.raft.take_outbound_messages();
            expected = Some(prefix);
            if phase == CancelAt::PendingCertificate {
                resume.send(()).unwrap();
                assert!(poll_once(initial.as_mut()).is_pending());
                assert!(!backend
                    .raft
                    .partition_snapshot()
                    .unwrap()
                    .value_prefixes
                    .contains_key(&p));
            } else if phase != CancelAt::Proposal {
                cluster.drain_until_idle(outbound.clone());
                cluster.tick_node(1);
                start_wave(&mut cluster, &fixture.owner, unrelated);
                let epoch = backend.raft.partition_snapshot().unwrap().epoch;
                resume.send(()).unwrap();
                let probe = next_probe(
                    initial.as_mut(),
                    &mut probes,
                    &fixture.transport.replicas[0],
                    prefix,
                    epoch,
                )
                .await;
                match phase {
                    CancelAt::Probe => {
                        drop(initial);
                        assert!(probe.answer.send(ProbeAnswer::Exact).is_err());
                        return assert_cancelled(
                            &fixture,
                            &backend,
                            &mut cluster,
                            &mut messages,
                            expected,
                        )
                        .await;
                    }
                    CancelAt::RetryPause => {
                        probe.answer.send(ProbeAnswer::Lost).unwrap();
                        assert!(poll_once(initial.as_mut()).is_pending());
                    }
                    _ => {
                        probe.answer.send(ProbeAnswer::Exact).unwrap();
                        let proof = next_quorum(initial.as_mut(), &mut messages).await;
                        if phase == CancelAt::ConfirmationStorage {
                            cluster.drain_until_idle([proof]);
                            let _storage = lane.storage.try_lock().unwrap();
                            assert!(poll_once(initial.as_mut()).is_pending());
                            assert!(poll_once(std::pin::pin!(lane.storage.queued.notified()))
                                .is_ready());
                        }
                    }
                }
            }
            if matches!(phase, CancelAt::Proposal | CancelAt::PendingCertificate) {
                drop(initial);
                cluster.drain_until_idle(outbound);
                cluster.tick_node(1);
                return assert_cancelled(&fixture, &backend, &mut cluster, &mut messages, expected)
                    .await;
            }
        }
    }
    drop(initial);
    assert_cancelled(&fixture, &backend, &mut cluster, &mut messages, expected).await;
    eprintln!("owner cancellation phase={phase:?}");
}

async fn assert_cancelled(
    fixture: &Fixture,
    backend: &ValueBackend<hydracache_cluster_raft::InMemoryRaftLogStore>,
    cluster: &mut RuntimeRaftCluster,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
    expected: Option<PartitionValuePrefix>,
) {
    let lane = fixture.owner.lane(fixture.partition).unwrap();
    assert!(lane.writer.try_acquire().is_ok());
    assert!(lane.storage.try_lock().is_ok());
    assert!(backend
        .raft
        .watch_put(fixture.partition, &fixture.owner.local, 1)
        .unwrap()
        .1
        .is_some());
    let view = backend.raft.partition_snapshot().unwrap();
    assert_eq!(
        view.value_prefixes.get(&fixture.partition).copied(),
        expected
    );
    if let Some(prefix) = expected {
        assert_single_prefix_proposal(cluster, prefix);
    }
    let (ns, key) = parts();
    let read = ClientRequest::Get { ns, key };
    let get = backend
        .read
        .read_at_proven("tenant", &read, Instant::now() + WRITE_WAIT, None);
    let (response, observation) = drive(cluster, messages, std::pin::pin!(get)).await.unwrap();
    assert_eq!(
        response,
        ClientResponse::Value {
            value: expected.map(|_| b"first".to_vec())
        }
    );
    assert_eq!(observation.version, expected.map_or(0, |p| p.version));
    let followup = ClientRequestEnvelope::new("after-cancel", put(b"first"));
    let write =
        backend.write_at_proven("tenant", &followup, 1024, Instant::now() + WRITE_WAIT, None);
    let (response, applied) = drive(cluster, messages, std::pin::pin!(write))
        .await
        .unwrap();
    assert_eq!(response, ClientResponse::Stored);
    assert_eq!(
        applied.unwrap().version,
        expected.map_or(1, |p| p.version + 1)
    );
}
