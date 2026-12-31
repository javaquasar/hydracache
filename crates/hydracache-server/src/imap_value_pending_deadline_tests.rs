use super::*;
use crate::imap_hc2_route::BatchState;
use crate::imap_value_plane::pending::test_point::{AckGate, Point, AFTER_ACK, AT};

pub(super) fn at_deadline(deadline: Instant, offset: i32) -> Instant {
    let ms = Duration::from_millis(u64::from(offset.unsigned_abs()));
    if offset < 0 {
        deadline - ms
    } else {
        deadline + ms
    }
}

// Poll advance up to its yield. The test clock changes while prepare still
// holds the synchronous fence and before the next journal operation can run.
pub(super) fn advance_in_sync(target: Instant) {
    assert!(poll_once(std::pin::pin!(tokio::time::advance(
        target - Instant::now()
    )))
    .is_pending());
    assert_eq!(Instant::now(), target);
}

async fn successor_deadline_in_prepare(point: Point) {
    let mut observed = Vec::new();
    for offset in [-1, 0, 1] {
        let mut group = Group::new().await;
        let (p, _, Some(a)) = hold_proposal(&mut group).await else {
            unreachable!()
        };
        let request = match point {
            Point::ReadCurrent => ClientRequest::ConditionalPut {
                ns: parts().0,
                key: same_partition_key(&group),
                value: b"second".to_vec(),
                ttl_ms: None,
                condition: ConditionalPutCondition::IfPresentValue(b"missing".to_vec()),
            },
            Point::CertifiedSuccessor => put(b"second"),
            #[cfg(feature = "od7-read-trace")]
            Point::BeforeSuccessorDecision | Point::BeforePredecessorPrepare => unreachable!(),
            Point::ReplaySuccessor | Point::CheckProposedPrefix => unreachable!(),
        };
        let b = ClientRequestEnvelope::new("b", request);
        let deadline = Instant::now() + WRITE_WAIT;
        let target = at_deadline(deadline, offset);
        let reached = std::rc::Rc::new(std::cell::Cell::new(false));
        let flag = reached.clone();
        let attempt = AT.scope(
            Box::new(move |actual| {
                if actual == point {
                    assert!(!flag.replace(true));
                    advance_in_sync(target);
                }
            }),
            group
                .backend
                .write_at_proven("tenant", &b, 1024, deadline, None),
        );
        let mut attempt = Box::pin(attempt);
        let result = if offset < 0 && point == Point::CertifiedSuccessor {
            let (mut pause, resume) = group.fixture.owner.pause_put_reply();
            let first = next_quorum(attempt.as_mut(), &mut group.messages).await;
            group.cluster.drain_until_idle([first]);
            let predecessor = next_quorum(attempt.as_mut(), &mut group.messages).await;
            assert_eq!(proposed_prefix(&predecessor), p);
            group.cluster.drain_until_idle([predecessor]);
            group.cluster.tick_node(1);
            let second = next_quorum(attempt.as_mut(), &mut group.messages).await;
            group.cluster.drain_until_idle([second]);
            let q = tokio::select! {
                reply = &mut attempt => panic!("B completed before Q: {reply:?}"),
                prefix = &mut pause => prefix.unwrap(),
            };
            group
                .cluster
                .drain_until_idle(group.backend.raft.take_outbound_messages());
            group.cluster.tick_node(1);
            assert_eq!(prefix(&group), Some(q));
            resume.send(()).unwrap();
            attempt.as_mut().await
        } else {
            drive(&mut group.cluster, &mut group.messages, attempt.as_mut()).await
        };
        drop(attempt);
        assert!(reached.get(), "D{offset:+}");
        let current = prefix(&group).unwrap();
        let pending_p = group
            .fixture
            .owner
            .journal
            .has_pending(&a.mutation)
            .unwrap();
        let copy_pending_p = group.fixture.transport.replicas[0]
            .journal
            .has_pending(&a.mutation)
            .unwrap();
        let expected = if offset >= 0 {
            Err(before_apply())
        } else if point == Point::ReadCurrent {
            Ok((
                ClientResponse::ConditionalStored { stored: false },
                Some(p.into()),
            ))
        } else {
            assert_eq!(current.previous, p.digest);
            assert_eq!(current.version, p.version + 1);
            Ok((ClientResponse::Stored, Some(current.into())))
        };
        eprintln!("D{offset:+}ms B={result:?} P pending on owner/copy={pending_p}/{copy_pending_p}, prefix version={}", current.version);
        if offset >= 0 && result == expected {
            // A new writer must create the very next effect, with no B image to help.
            write(
                &mut group,
                ClientRequestEnvelope::new("next", put(b"new writer")),
            )
            .await
            .unwrap();
            group.cluster.tick_node(1);
            let next = prefix(&group).unwrap();
            assert_eq!((next.version, next.previous), (p.version + 1, p.digest));
            assert_event(&group, next, next, &parts().1, b"new writer");
        }
        observed.push((
            offset,
            result,
            expected,
            current == p,
            pending_p,
            copy_pending_p,
        ));
    }
    for (offset, result, expected, prefix_is_p, pending_p, copy_pending_p) in observed {
        assert_eq!(result, expected, "D{offset:+}ms");
        let only_p = offset >= 0 || point == Point::ReadCurrent;
        assert_eq!(
            (prefix_is_p, pending_p, copy_pending_p),
            (only_p, only_p, only_p),
            "D{offset:+}ms"
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_red_successor_deadline_after_read() {
    successor_deadline_in_prepare(Point::ReadCurrent).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_red_successor_deadline_after_certificate() {
    successor_deadline_in_prepare(Point::CertifiedSuccessor).await;
}

async fn pending_after_failed_flush(group: &mut Group) -> Mutation {
    fail_flush(group);
    let a = ClientRequestEnvelope::new("a", put(b"first"));
    assert_eq!(write(group, a).await, Err(ambiguous()));
    assert_eq!(prefix(group), None);
    let partition = group.fixture.partition;
    let epoch = group.backend.raft.partition_snapshot().unwrap().epoch;
    let image = group
        .fixture
        .owner
        .journal
        .peek(partition)
        .unwrap()
        .pending_retry(None, epoch)
        .unwrap()
        .clone();
    assert!(group.fixture.transport.last.lock().unwrap().is_none());
    image
}

#[tokio::test(start_paused = true)]
async fn plan022_deadline_on_predecessor_flush() {
    for offset in [-1, 0, 1] {
        let mut group = Group::new().await;
        let image = pending_after_failed_flush(&mut group).await;
        let p = image.certificate();
        let deadline = Instant::now() + WRITE_WAIT;
        let target = at_deadline(deadline, offset);
        let owner = &group.fixture.owner;
        let link = &group.fixture.transport;
        let did_flush = Arc::new(AtomicBool::new(false));
        let reached = did_flush.clone();
        owner.journal.before_next_flush(move || {
            reached.store(true, Ordering::Release);
            advance_in_sync(target);
            Ok(())
        });
        let b = ClientRequestEnvelope::new("b", put(b"second"));
        let mut op = Box::pin(
            group
                .backend
                .write_at_proven("tenant", &b, 1024, deadline, None),
        );
        let proof = next_quorum(op.as_mut(), &mut group.messages).await;
        group.cluster.drain_until_idle([proof]);
        if offset < 0 {
            let proposal = next_quorum(op.as_mut(), &mut group.messages).await;
            assert_eq!(proposed_prefix(&proposal), p);
            assert_eq!(last_apply(&group).mutation.certificate(), p);
        } else {
            assert_eq!(op.as_mut().await, Err(before_apply()));
            assert!(link.last.lock().unwrap().is_none());
            assert!(group.messages.try_recv().is_err());
            assert!(group.backend.raft.take_outbound_messages().is_empty());
        }
        drop(op);
        assert!(did_flush.load(Ordering::Acquire), "D{offset:+}ms");
        assert_eq!(owner.owner_applies(), 1);
        assert!(owner.journal.has_pending(&image).unwrap());
        assert_eq!(
            link.replicas[0].journal.has_pending(&image).unwrap(),
            offset < 0
        );
        assert_eq!(prefix(&group), None);
        eprintln!(
            "predecessor flush D{offset:+}ms emitted Apply and P={}",
            offset < 0
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_cancel_during_predecessor_flush() {
    use futures_util::future::{AbortHandle, Abortable};

    let mut group = Group::new().await;
    let image = pending_after_failed_flush(&mut group).await;
    let p = image.certificate();
    let b = ClientRequestEnvelope::new("b", put(b"cancelled"));
    let deadline = Instant::now() + WRITE_WAIT;
    let Group {
        fixture,
        backend,
        cluster,
        messages,
        ..
    } = &mut group;
    let owner = &fixture.owner;
    let link = &fixture.transport;
    let lane = owner.lane(p.partition).unwrap();
    // Drop the polled write at its first suspension after the synchronous flush.
    // Holding Apply before delivery prevents that poll from finishing M itself.
    link.hold.store(true, Ordering::Release);
    let (abort, registration) = AbortHandle::new_pair();
    let in_flush = owner.clone();
    owner.journal.before_next_flush(move || {
        let lane = in_flush.lane(p.partition).unwrap();
        assert_eq!(in_flush.writes.available_permits(), MAX_WRITES - 1);
        assert!(lane.writer.try_acquire().is_err());
        assert!(lane.storage.try_lock().is_err());
        abort.abort();
        Ok(())
    });
    let mut op = Box::pin(Abortable::new(
        backend.write_at_proven("tenant", &b, 1024, deadline, None),
        registration,
    ));
    let proof = next_quorum(op.as_mut(), messages).await;
    cluster.drain_until_idle([proof]);
    assert!(op.as_mut().await.is_err());
    drop(op);
    link.hold.store(false, Ordering::Release);
    assert_eq!(owner.writes.available_permits(), MAX_WRITES);
    assert!(lane.writer.try_acquire().is_ok());
    assert!(lane.storage.try_lock().is_ok());
    assert_eq!(owner.owner_applies(), 1);
    assert!(owner.journal.has_pending(&image).unwrap());
    assert!(!link.replicas[0].journal.has_pending(&image).unwrap());
    assert!(messages.try_recv().is_err());
    assert!(backend.raft.take_outbound_messages().is_empty());
    assert_eq!(prefix(&group), None);

    let key = same_partition_key(&group);
    let next = ClientRequestEnvelope::new("next", put_key(key.clone(), b"next"));
    let q = write(&mut group, next).await.unwrap().1.unwrap();
    let certified = prefix(&group).unwrap();
    assert_eq!(q, certified.into());
    assert_eq!(
        (certified.version, certified.previous),
        (p.version + 1, p.digest)
    );
    assert_event(&group, certified, p, &parts().1, b"first");
    assert_event(&group, certified, certified, &key, b"next");
    eprintln!(
        "cancelled during predecessor flush: permits returned, next writer committed P and Q"
    );
}

#[tokio::test(start_paused = true)]
async fn plan022_deadline_on_predecessor_ack() {
    for offset in [-1, 0, 1] {
        let mut group = Group::new().await;
        let (p, _, Some(a)) = hold_proposal(&mut group).await else {
            unreachable!()
        };
        let deadline = Instant::now() + WRITE_WAIT;
        let link = &group.fixture.transport;
        link.hold_ack.store(true, Ordering::Release);
        let b = ClientRequestEnvelope::new("b", put(b"second"));
        let mut op = Box::pin(
            group
                .backend
                .write_at_proven("tenant", &b, 1024, deadline, None),
        );
        let proof = next_quorum(op.as_mut(), &mut group.messages).await;
        group.cluster.drain_until_idle([proof]);
        tokio::select! {
            reply = &mut op => panic!("B completed before ACK: {reply:?}"),
            permit = link.entered.acquire() => permit.unwrap().forget(),
        }
        let target = at_deadline(deadline, offset);
        advance_in_sync(target);
        link.hold_ack.store(false, Ordering::Release);
        link.release.add_permits(1);
        if offset < 0 {
            let proposal = next_quorum(op.as_mut(), &mut group.messages).await;
            assert_eq!(proposed_prefix(&proposal), p);
        } else {
            assert_eq!(op.as_mut().await, Err(before_apply()));
            assert!(group.messages.try_recv().is_err());
        }
        drop(op);
        assert_eq!(prefix(&group), None);
        assert!(group
            .fixture
            .owner
            .journal
            .has_pending(&a.mutation)
            .unwrap());
        assert!(link.replicas[0].journal.has_pending(&a.mutation).unwrap());
        eprintln!("predecessor ACK D{offset:+}ms emitted P={}", offset < 0);
    }
}

fn negative_successor() -> ClientRequestEnvelope {
    ClientRequestEnvelope::new("b", cas(b"missing"))
}

fn negative_answer(p: PartitionValuePrefix) -> Result<AppliedOutcome, ClientErrorEnvelope> {
    Ok((
        ClientResponse::CasMismatch {
            current: Some(b"first".to_vec()),
        },
        Some(p.into()),
    ))
}

#[tokio::test(start_paused = true)]
async fn plan022_deadline_waiting_for_p_to_apply() {
    for offset in [-1, 0, 1] {
        let mut group = Group::new().await;
        let (p, _, Some(a)) = hold_proposal(&mut group).await else {
            unreachable!()
        };
        let deadline = Instant::now() + WRITE_WAIT;
        let target = at_deadline(deadline, offset);
        let b = negative_successor();
        let checks = std::rc::Rc::new(std::cell::Cell::new(0));
        let seen = checks.clone();
        let mut op = Box::pin(
            AT.scope(
                Box::new(move |point| {
                    if point == Point::CheckProposedPrefix {
                        let check = seen.get() + 1;
                        seen.set(check);
                        if check == 2 {
                            advance_in_sync(target);
                        }
                    }
                }),
                group
                    .backend
                    .write_at_proven("tenant", &b, 1024, deadline, None),
            ),
        );
        let proof = next_quorum(op.as_mut(), &mut group.messages).await;
        group.cluster.drain_until_idle([proof]);
        let proposal = next_quorum(op.as_mut(), &mut group.messages).await;
        assert_eq!(proposed_prefix(&proposal), p);
        assert_eq!(checks.get(), 1);
        group.cluster.drain_until_idle([proposal]);
        group.cluster.tick_node(1);
        let result = if offset < 0 {
            let second = next_quorum(op.as_mut(), &mut group.messages).await;
            assert_ne!(quorum_context(&second), [0; 16]);
            group.cluster.drain_until_idle([second]);
            op.as_mut().await
        } else {
            let result = op.as_mut().await;
            assert!(group.messages.try_recv().is_err());
            result
        };
        assert_eq!(checks.get(), 2);
        assert_eq!(
            result,
            if offset < 0 {
                negative_answer(p)
            } else {
                Err(before_apply())
            }
        );
        assert_eq!(prefix(&group), Some(p));
        assert!(group
            .fixture
            .owner
            .journal
            .has_pending(&a.mutation)
            .unwrap());
        eprintln!("P observed at D{offset:+}ms B={result:?}");
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_deadline_and_cancellation_during_coverage() {
    for offset in [Some(-1), Some(0), Some(1), None] {
        let mut group = Group::new().await;
        let (p, _, Some(a)) = hold_proposal(&mut group).await else {
            unreachable!()
        };
        let mut probes = track_probes(&mut group);
        let deadline = Instant::now() + WRITE_WAIT;
        let b = negative_successor();
        let mut op = Box::pin(
            group
                .backend
                .write_at_proven("tenant", &b, 1024, deadline, None),
        );
        let proof = next_quorum(op.as_mut(), &mut group.messages).await;
        group.cluster.drain_until_idle([proof]);
        let packet = next_quorum(op.as_mut(), &mut group.messages).await;
        assert_eq!(proposed_prefix(&packet), p);
        group.cluster.drain_until_idle([packet]);
        group.cluster.tick_node(1);
        let proof = next_quorum(op.as_mut(), &mut group.messages).await;
        group.cluster.drain_until_idle([proof]);
        let owner = &group.fixture.owner;
        let backup = &group.fixture.transport.replicas[0];
        let probe = next_probe(op.as_mut(), &mut probes, backup, p, p.epoch).await;
        let lane = owner.lane(p.partition).unwrap();
        assert!(lane.writer.try_acquire().is_err());
        assert!(lane.storage.try_lock().is_ok());
        assert_eq!(owner.writes.available_permits(), MAX_WRITES - 1);
        if let Some(offset) = offset {
            advance_in_sync(at_deadline(deadline, offset));
            probe.answer.send(ProbeAnswer::Exact).unwrap();
            assert_eq!(
                op.as_mut().await,
                if offset < 0 {
                    negative_answer(p)
                } else {
                    Err(before_apply())
                }
            );
            drop(op);
        } else {
            drop(op);
            assert!(probe.answer.send(ProbeAnswer::Exact).is_err());
        }
        assert_eq!(owner.writes.available_permits(), MAX_WRITES);
        assert!(lane.writer.try_acquire().is_ok());
        assert!(lane.storage.try_lock().is_ok());
        assert!(owner.journal.has_pending(&a.mutation).unwrap());
        assert!(backup.journal.has_pending(&a.mutation).unwrap());
        assert_eq!(prefix(&group), Some(p));
        if offset.is_none() {
            group.backend.value_transport = Some(group.fixture.transport.clone());
            let result = write(
                &mut group,
                ClientRequestEnvelope::new("resume", put(b"second")),
            )
            .await;
            assert_eq!(result.unwrap().0, ClientResponse::Stored);
            group.cluster.tick_node(1);
            let q = prefix(&group).unwrap();
            assert_event(&group, q, p, &parts().1, b"first");
            assert_event(&group, q, q, &parts().1, b"second");
        }
        eprintln!("coverage offset={offset:?}, writes restored to {MAX_WRITES}");
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_generation_after_ack_and_epoch_after_send_fence_p() {
    for after_ack in [true, false] {
        let mut group = Group::new().await;
        let (p, _, Some(a)) = hold_proposal(&mut group).await else {
            unreachable!()
        };
        let gate = Arc::new(AckGate {
            entered: Semaphore::new(0),
            resume: Semaphore::new(usize::from(!after_ack)),
        });
        let b = ClientRequestEnvelope::new("b", put(b"second"));
        let mut op =
            Box::pin(AFTER_ACK.scope(
                gate.clone(),
                group.backend.write_at_proven(
                    "tenant",
                    &b,
                    1024,
                    Instant::now() + WRITE_WAIT,
                    None,
                ),
            ));
        let first = next_quorum(op.as_mut(), &mut group.messages).await;
        group.cluster.drain_until_idle([first]);
        if after_ack {
            tokio::select! {
                result = &mut op => panic!("B finished before ACK gate: {result:?}"),
                permit = gate.entered.acquire() => permit.unwrap().forget(),
            }
            let backup = &group.fixture.transport.replicas[0].local;
            let leader = group.cluster.node(1);
            let mut join = std::pin::pin!(leader.join_member(
                ClusterCandidate::member(backup.node.clone()).generation(backup.generation.next())
            ));
            assert!(poll_once(join.as_mut()).is_pending());
            group
                .cluster
                .drain_until_idle(leader.take_outbound_messages());
            group.cluster.tick_node(1);
            join.await.unwrap();
            assert!(!admitted(
                &group.backend.raft.partition_snapshot().unwrap(),
                backup
            ));
            gate.resume.add_permits(1);
        } else {
            let proposal = next_quorum(op.as_mut(), &mut group.messages).await;
            assert_eq!(proposed_prefix(&proposal), p);
            assert_eq!(prefix(&group), None);
            start_wave(&mut group.cluster, &group.fixture.owner, group.unrelated);
            group.cluster.drain_until_idle([proposal]);
            group.cluster.tick_node(1);
        }
        assert_eq!(
            drive(&mut group.cluster, &mut group.messages, op.as_mut()).await,
            Err(before_apply())
        );
        assert!(group.messages.try_recv().is_err());
        assert_eq!(prefix(&group), None);
        assert!(group.backend.raft.partition_snapshot().unwrap().epoch > p.epoch);
        for copy in [&group.fixture.owner, &group.fixture.transport.replicas[0]] {
            assert!(copy.journal.has_pending(&a.mutation).unwrap());
        }
        eprintln!(
            "P fenced after {}: {p:?}",
            if after_ack {
                "ACK and generation change"
            } else {
                "send and epoch change"
            }
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_refreshed_route_is_rechecked_after_predecessor() {
    let Group {
        fixture,
        backend,
        mut cluster,
        mut messages,
        unrelated,
    } = Group::new().await;
    let partition = fixture.partition;
    let (before, watch) = backend.watch_put_route(partition).unwrap();
    let allowed = AtomicBool::new(true);
    let expected_epoch = ClusterEpoch::new(before.epoch.value() + 1);
    let deadline = Instant::now() + WRITE_WAIT;
    let input = ClientRequestEnvelope::new("b", put(b"second"));
    let mut b = Box::pin(backend.write_at_direct_route(
        "tenant",
        &input,
        1024,
        deadline,
        CheckedPutRoute {
            epoch: before.epoch,
            watch,
        },
        |view, _| {
            (allowed.load(Ordering::Acquire) && view.epoch == expected_epoch).then_some(view.epoch)
        },
    ));
    let initial = next_quorum(b.as_mut(), &mut messages).await;
    start_wave(&mut cluster, &fixture.owner, unrelated);
    // A normal competing request cannot install an image while B holds writer.
    // Supply the durable image directly to exercise the renewed route's second check.
    let lane = fixture.owner.lane(partition).unwrap();
    assert!(lane.writer.try_acquire().is_err());
    let p = {
        let _storage = lane.storage.try_lock().unwrap();
        let mutation = Mutation {
            owner: fixture.owner.local.clone(),
            backups: vec![fixture.transport.replicas[0].local.clone()],
            previous: [0; 32],
            key: fixture.owner.scope.locate(b"key".to_vec()).unwrap().1,
            identity: None,
            record: next_record(partition, expected_epoch, None, Some(b"first".to_vec())).unwrap(),
            expires_not_before_ms: None,
            decision: None,
            outcome_only: false,
        };
        let p = mutation.certificate();
        let InstallResult::Pending(pending) =
            fixture.owner.journal.install(None, mutation, true).unwrap()
        else {
            unreachable!()
        };
        pending.flush().unwrap();
        p
    };
    let refresh = next_quorum(b.as_mut(), &mut messages).await;
    cluster.drain_until_idle([refresh.clone()]);
    let held_p = next_quorum(b.as_mut(), &mut messages).await;
    assert_eq!(proposed_prefix(&held_p), p);
    cluster.drain_until_idle([held_p]);
    cluster.tick_node(1);
    let second = next_quorum(b.as_mut(), &mut messages).await;
    let contexts = [initial, refresh, second.clone()].map(|message| quorum_context(&message));
    assert_ne!(contexts[0], contexts[1]);
    assert_ne!(contexts[1], contexts[2]);
    allowed.store(false, Ordering::Release);
    cluster.drain_until_idle([second]);
    assert_eq!(
        drive(&mut cluster, &mut messages, b.as_mut()).await,
        Err(before_apply())
    );
    assert_eq!(
        backend.raft.partition_snapshot().unwrap().value_prefixes[&partition],
        p
    );
    assert_eq!(fixture.owner.owner_applies(), 1);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 1);
    eprintln!("revoked PLAN-019 route after P contexts={contexts:02x?} P={p:?}");
}

struct LosePredecessorAck {
    p: PartitionValuePrefix,
    transport: Arc<PeerTransport>,
}

#[async_trait::async_trait]
impl ReplicaTransport for LosePredecessorAck {
    async fn apply(&self, message: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        let ack = self.transport.apply(message).await?;
        if ack.prefix == self.p {
            Err(transport_unavailable())
        } else {
            Ok(ack)
        }
    }

    async fn probe(&self, message: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        self.transport.probe(message).await
    }
}

#[derive(Clone, Copy, Debug)]
enum CompletionFault {
    Flush,
    Image,
    ProposalStorage,
}

fn invalid_pending_image(group: &Group) -> Mutation {
    let partition = group.fixture.partition;
    let epoch = group.backend.raft.partition_snapshot().unwrap().epoch;
    let owner = &group.fixture.owner;
    let copy = &group.fixture.transport.replicas[0];
    let mut stale = copy.local.clone();
    stale.generation = stale.generation.next();
    let image = Mutation {
        owner: owner.local.clone(),
        backups: vec![stale],
        previous: [0; 32],
        key: owner.scope.locate(b"key".to_vec()).unwrap().1,
        identity: None,
        record: next_record(partition, epoch, None, Some(b"first".to_vec())).unwrap(),
        expires_not_before_ms: None,
        decision: None,
        outcome_only: false,
    };
    for replica in [owner, copy] {
        let lane = replica.lane(partition).unwrap();
        let _storage = lane.storage.try_lock().unwrap();
        let InstallResult::Pending(pending) =
            replica.journal.install(None, image.clone(), true).unwrap()
        else {
            unreachable!()
        };
        pending.flush().unwrap();
    }
    image
}

#[tokio::test(start_paused = true)]
async fn plan022_surfaces_refuse_b_when_predecessor_cannot_finish() {
    for fault in [
        CompletionFault::Flush,
        CompletionFault::Image,
        CompletionFault::ProposalStorage,
    ] {
        for identified in [false, true] {
            for batch in [false, true] {
                let mut group = Group::new().await;
                let image = if matches!(fault, CompletionFault::Image) {
                    invalid_pending_image(&group)
                } else {
                    let (_, _, Some(a)) = hold_proposal(&mut group).await else {
                        unreachable!()
                    };
                    a.mutation
                };
                let p = image.certificate();
                if matches!(fault, CompletionFault::Flush) {
                    fail_flush(&group);
                }
                let mut b = ClientRequestEnvelope::new("b", put(b"second"));
                if identified {
                    b = b.with_idempotency_key("plan022-new-item");
                }
                let Group {
                    fixture,
                    backend,
                    mut cluster,
                    mut messages,
                    ..
                } = group;
                let profile = deadline_profile();
                let principal = profile.principal();
                let backend = Arc::new(backend);
                let routed = RoutedValueBackend::new(backend.clone(), profile, 1024);
                let attempt = async {
                    if batch {
                        let (calls, unassigned) = routed
                            .group_batch(&principal, "tenant", u64::MAX, vec![b])
                            .unwrap();
                        assert!(unassigned.is_empty());
                        let [call]: [_; 1] = calls.try_into().unwrap();
                        let [outcome]: [_; 1] = routed.call_batch(&call).await.try_into().unwrap();
                        assert!(matches!(outcome.state, BatchState::NotApplied));
                        assert_eq!(outcome.applied, None);
                        outcome.outcome
                    } else {
                        let call = serde_json::from_value(serde_json::json!({
                            "version": 1, "epoch": p.epoch, "target": fixture.owner.local,
                            "source": fixture.transport.replicas[0].local, "partition": p.partition,
                            "principal": principal, "tenant": "tenant", "expires_at_ms": u64::MAX,
                            "envelope": b,
                        }))
                        .unwrap();
                        routed
                            .receive(
                                fixture.transport.replicas[0].local.node.as_str(),
                                p.epoch.value(),
                                call,
                            )
                            .await
                            .outcome
                    }
                };
                let mut attempt = Box::pin(attempt);
                let result = if matches!(fault, CompletionFault::ProposalStorage) {
                    let link = &fixture.transport;
                    link.hold_ack.store(true, Ordering::Release);
                    let at_ack = async {
                        tokio::select! {
                            reply = &mut attempt => panic!("B completed before the predecessor ACK: {reply:?}"),
                            permit = link.entered.acquire() => permit.unwrap().forget(),
                        }
                    };
                    drive(&mut cluster, &mut messages, std::pin::pin!(at_ack)).await;
                    let lane = fixture.owner.lane(p.partition).unwrap();
                    let _storage = lane.storage.try_lock().unwrap();
                    link.hold_ack.store(false, Ordering::Release);
                    link.release.add_permits(1);
                    drive(&mut cluster, &mut messages, attempt.as_mut()).await
                } else {
                    drive(&mut cluster, &mut messages, attempt.as_mut()).await
                };
                assert_eq!(
                    result,
                    Err(before_apply()),
                    "{fault:?}, batch={batch}, identified={identified}"
                );
                assert!(!backend
                    .raft
                    .partition_snapshot()
                    .unwrap()
                    .value_prefixes
                    .contains_key(&p.partition));
                for copy in [&fixture.owner, &fixture.transport.replicas[0]] {
                    assert!(copy.journal.has_pending(&image).unwrap());
                }
                eprintln!("surface failure={fault:?} batch={batch} identified={identified} P={p:?} B={result:?}");
            }
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_original_deadline_covers_both_writes() {
    for offset in [-1, 0, 1] {
        let mut group = Group::new().await;
        let (p, _, _) = hold_proposal(&mut group).await;
        let Group {
            fixture,
            backend,
            cluster,
            messages,
            ..
        } = &mut group;
        let b = ClientRequestEnvelope::new("b", put(b"second"));
        let deadline = Instant::now() + WRITE_WAIT;
        let (mut pause, resume) = fixture.owner.pause_put_reply();
        let op = backend.write_at_proven("tenant", &b, 1024, deadline, None);
        #[cfg(feature = "od7-read-trace")]
        let capture = Arc::new(std::sync::OnceLock::new());
        #[cfg(feature = "od7-read-trace")]
        let op = crate::imap_owner_read::CAPTURE_INITIAL.scope(capture.clone(), op);
        let mut op = Box::pin(op);
        let barrier = next_quorum(op.as_mut(), messages).await;
        let first = quorum_context(&barrier);
        cluster.drain_until_idle([barrier]);
        let held_p = next_quorum(op.as_mut(), messages).await;
        assert_eq!(proposed_prefix(&held_p), p);
        cluster.drain_until_idle([held_p]);
        cluster.tick_node(1);
        let barrier = next_quorum(op.as_mut(), messages).await;
        let second = quorum_context(&barrier);
        assert_ne!(first, second);
        #[cfg(feature = "od7-read-trace")]
        assert!(capture.get().is_some());
        let time = match offset {
            -1 => deadline - Duration::from_millis(1),
            0 => deadline,
            _ => deadline + Duration::from_millis(1),
        };
        tokio::time::advance(time - Instant::now()).await;
        if offset < 0 {
            cluster.drain_until_idle([barrier]);
            let q = tokio::select! {
                reply = &mut op => panic!("B completed before Q: {reply:?}"),
                prefix = &mut pause => prefix.unwrap(),
            };
            assert_eq!(q.previous, p.digest);
            cluster.drain_until_idle(backend.raft.take_outbound_messages());
            cluster.tick_node(1);
            resume.send(()).unwrap();
            assert_eq!(op.await, Ok((ClientResponse::Stored, Some(q.into()))));
        } else {
            let error = op.await.unwrap_err();
            assert_eq!(error.code, ClientErrorCode::DeadlineExceeded);
            assert!(error.retryable);
            assert_eq!(Instant::now(), time);
            assert_eq!(
                backend.raft.partition_snapshot().unwrap().value_prefixes[&p.partition],
                p
            );
            assert_eq!(fixture.owner.owner_applies(), 2);
            assert!(messages.try_recv().is_err());
        }
        eprintln!("fresh proof at D{offset:+}ms initial={first:02x?} second={second:02x?} P={p:?}");
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_epoch_or_generation_change_fences_completion() {
    for change in [
        "epoch-before-p",
        "epoch-after-p",
        "term-before-p",
        "term-after-p",
        "generation-after-p",
    ] {
        let mut group = Group::new().await;
        let (p, _, _) = hold_proposal(&mut group).await;
        let Group {
            fixture,
            backend,
            cluster,
            messages,
            unrelated,
        } = &mut group;
        let link = &fixture.transport;
        let before_p = change.ends_with("before-p");
        link.hold_ack.store(before_p, Ordering::Release);
        let b = ClientRequestEnvelope::new("b", put(b"second"));
        let mut b = Box::pin(backend.write_at_proven(
            "tenant",
            &b,
            1024,
            Instant::now() + WRITE_WAIT,
            None,
        ));
        let first = next_quorum(b.as_mut(), messages).await;
        cluster.drain_until_idle([first]);
        let second = if before_p {
            tokio::select! {
                reply = &mut b => panic!("helper completed before the ACK: {reply:?}"),
                permit = link.entered.acquire() => permit.unwrap().forget(),
            }
            None
        } else {
            let packet = next_quorum(b.as_mut(), messages).await;
            assert_eq!(proposed_prefix(&packet), p);
            cluster.drain_until_idle([packet]);
            cluster.tick_node(1);
            Some(next_quorum(b.as_mut(), messages).await)
        };
        let before = backend.raft.partition_snapshot().unwrap();
        if change.starts_with("epoch") {
            start_wave(cluster, &fixture.owner, *unrelated);
            assert_ne!(
                backend.raft.partition_snapshot().unwrap().epoch,
                before.epoch
            );
        } else if change.starts_with("generation") {
            let leader = cluster.node(1);
            let old = &link.replicas[0].local;
            let generation = old.generation.next();
            let join = leader
                .join_member(ClusterCandidate::member(old.node.clone()).generation(generation));
            let mut join = std::pin::pin!(join);
            assert!(poll_once(join.as_mut()).is_pending());
            cluster.drain_until_idle(leader.take_outbound_messages());
            cluster.tick_node(1);
            join.await.unwrap();
            let changed = backend.raft.partition_snapshot().unwrap();
            assert!(changed.epoch > before.epoch);
            assert!(!admitted(&changed, old));
        } else {
            cluster.request_leadership_transfer(1, 2).unwrap();
            cluster.tick_node(2);
            assert_eq!(cluster.leader_id(), Some(2));
            assert!(backend.raft.partition_snapshot().unwrap().term > before.term);
        }
        if let Some(packet) = second {
            cluster.drain_until_idle([packet]);
        } else {
            link.hold_ack.store(false, Ordering::Release);
            link.release.add_permits(1);
        }
        let result = drive(cluster, messages, b.as_mut()).await;
        if before_p {
            assert_eq!(result, Err(before_apply()));
        } else {
            let error = result.unwrap_err();
            assert!(error.retryable);
            assert!(
                error == before_apply() || error == unavailable(),
                "{error:?}"
            );
        }
        let view = backend.raft.partition_snapshot().unwrap();
        assert_eq!(
            view.value_prefixes.get(&p.partition).copied(),
            (!before_p).then_some(p)
        );
        assert_eq!(fixture.owner.owner_applies(), 2);
        assert_eq!(link.replicas[0].replica_applies(), 2);
        eprintln!(
            "completion fenced at {change} term={}->{} epoch={:?}->{:?}",
            before.term, view.term, before.epoch, view.epoch
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_batch_keeps_item_identity_and_order() {
    for identified in [false, true] {
        for batch in [false, true] {
            let mut group = Group::new().await;
            let (p, _, Some(a)) = hold_proposal(&mut group).await else {
                unreachable!()
            };
            group.backend.value_transport = Some(Arc::new(LosePredecessorAck {
                p,
                transport: group.fixture.transport.clone(),
            }));
            let key = same_partition_key(&group);
            let mut b = ClientRequestEnvelope::new("b", put_key(key, b"second"));
            if identified {
                b = b.with_idempotency_key("plan022-b");
            }
            let (_, other) = other_local_key(&group);
            let Group {
                fixture,
                backend,
                cluster,
                messages,
                ..
            } = group;
            let profile = deadline_profile();
            let principal = profile.principal();
            let routed = RoutedValueBackend::new(Arc::new(backend), profile, 1024);
            let mut cluster = cluster;
            let mut messages = messages;
            if batch {
                let c = ClientRequestEnvelope::new("c", put_key(other, b"other partition"));
                let (calls, unassigned) = routed
                    .group_batch(&principal, "tenant", u64::MAX, vec![b, c])
                    .unwrap();
                assert!(unassigned.is_empty());
                let [call]: [_; 1] = calls.try_into().unwrap();
                assert_eq!(
                    call.items.iter().map(|item| item.index).collect::<Vec<_>>(),
                    vec![0, 1]
                );
                let expected_id = identified.then_some("plan022-b");
                assert_eq!(
                    call.items[0].envelope.idempotency_key.as_deref(),
                    expected_id
                );
                let run = routed.call_batch(&call);
                let result = drive(&mut cluster, &mut messages, std::pin::pin!(run)).await;
                let [failed, stored]: [_; 2] = result.try_into().unwrap();
                assert!(matches!(failed.state, BatchState::NotApplied));
                assert_eq!(failed.outcome, Err(before_apply()));
                assert_eq!(failed.applied, None);
                assert!(matches!(stored.state, BatchState::Confirmed));
                assert_eq!(stored.outcome, Ok(ClientResponse::Stored));
            } else {
                let owner_call = serde_json::from_value(serde_json::json!({
                    "version": 1, "epoch": p.epoch, "target": fixture.owner.local,
                    "source": fixture.transport.replicas[0].local, "partition": p.partition,
                    "principal": principal, "tenant": "tenant", "expires_at_ms": u64::MAX,
                    "envelope": b,
                }))
                .unwrap();
                let run = routed.receive(
                    fixture.transport.replicas[0].local.node.as_str(),
                    p.epoch.value(),
                    owner_call,
                );
                assert_eq!(
                    drive(&mut cluster, &mut messages, std::pin::pin!(run))
                        .await
                        .outcome,
                    Err(before_apply())
                );
            }
            cluster.tick_node(1);
            assert!(!cluster
                .node(2)
                .partition_snapshot()
                .unwrap()
                .value_prefixes
                .contains_key(&p.partition));
            assert!(fixture.owner.journal.has_pending(&a.mutation).unwrap());
            assert!(fixture.transport.replicas[0]
                .journal
                .has_pending(&a.mutation)
                .unwrap());
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_only_direct_completion_rearms_put_watch() {
    for leader in [false, true] {
        for forwarded in [false, true] {
            let mut group = Group::new().await;
            let (p, _, _) = hold_proposal(&mut group).await;
            if leader {
                group.cluster.request_leadership_transfer(1, 2).unwrap();
                group.cluster.tick_node(2);
            }
            let Group {
                fixture,
                backend,
                mut cluster,
                mut messages,
                unrelated,
            } = group;
            let (_, watch) = backend.watch_put_route(p.partition).unwrap();
            assert!(watch.is_some());
            let (mut pause, resume) = fixture.owner.pause_put_reply();
            let b = ClientRequestEnvelope::new("b", put(b"second"));
            let deadline = Instant::now() + WRITE_WAIT;
            let attempt = async {
                if forwarded {
                    backend
                        .write_at_forwarded_put(
                            "tenant",
                            &b,
                            1024,
                            deadline,
                            CheckedPutRoute {
                                epoch: p.epoch,
                                watch,
                            },
                            |view, _| Some(view.epoch),
                        )
                        .await
                } else {
                    backend
                        .write_at_direct_route(
                            "tenant",
                            &b,
                            1024,
                            deadline,
                            CheckedPutRoute {
                                epoch: p.epoch,
                                watch,
                            },
                            |view, _| (view.epoch == p.epoch).then_some(view.epoch),
                        )
                        .await
                }
            };
            let mut attempt = Box::pin(attempt);
            let at_q = async {
                tokio::select! {
                    reply = &mut attempt => panic!("B completed before Q: {reply:?}"),
                    prefix = &mut pause => prefix.unwrap(),
                }
            };
            let q = drive(&mut cluster, &mut messages, std::pin::pin!(at_q)).await;
            assert_eq!(q.previous, p.digest);
            cluster.drain_until_idle(backend.raft.take_outbound_messages());
            cluster.tick_node(cluster.leader_id().unwrap());
            start_wave(&mut cluster, &fixture.owner, unrelated);
            resume.send(()).unwrap();
            let reply = drive(&mut cluster, &mut messages, attempt.as_mut()).await;
            assert_eq!(
                reply,
                if forwarded {
                    Err(ambiguous())
                } else {
                    Ok((ClientResponse::Stored, Some(q.into())))
                }
            );
            let view = backend.raft.partition_snapshot().unwrap();
            assert_eq!(view.value_prefixes[&q.partition], q);
            assert!(view.epoch > q.epoch);
            eprintln!(
                "watch leader={leader} forwarded={forwarded} P={p:?} Q={q:?} became {:?}",
                view.epoch
            );
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_observed_predecessor_cannot_rearm() {
    use crate::imap_hc2_route::{OwnerCall, RoutedValueBackend};

    let mut group = Group::new().await;
    let (p, _, _) = hold_proposal(&mut group).await;
    let Group {
        fixture,
        backend,
        mut cluster,
        mut messages,
        unrelated,
    } = group;
    let raft = backend.raft.clone();
    let profile = deadline_profile();
    let replica = &fixture.transport.replicas[0].local;
    let call: OwnerCall = serde_json::from_value(serde_json::json!({
        "version": 1,
        "epoch": p.epoch,
        "partition": p.partition,
        "target": fixture.owner.local,
        "source": replica,
        "principal": profile.principal(),
        "tenant": profile.tenant,
        "expires_at_ms": u64::MAX,
        "envelope": ClientRequestEnvelope::new("b", put(b"second")),
    }))
    .unwrap();
    let owner = RoutedValueBackend::new(Arc::new(backend), profile, 1024);
    let (mut pause, resume) = fixture.owner.pause_put_reply();
    let mut attempt = Box::pin(owner.receive(replica.node.as_str(), p.epoch.value(), call));
    let at_q = async {
        tokio::select! {
            reply = &mut attempt => panic!("completed before the successor proposal: {reply:?}"),
            prefix = &mut pause => prefix.unwrap(),
        }
    };
    let q = drive(&mut cluster, &mut messages, std::pin::pin!(at_q)).await;
    assert_eq!(q.previous, p.digest);
    cluster.drain_until_idle(raft.take_outbound_messages());
    cluster.tick_node(cluster.leader_id().unwrap());
    start_wave(&mut cluster, &fixture.owner, unrelated);
    resume.send(()).unwrap();
    let reply = drive(&mut cluster, &mut messages, attempt.as_mut()).await;
    assert_eq!(reply.outcome, Err(ambiguous()));
    let view = raft.partition_snapshot().unwrap();
    assert_eq!(view.value_prefixes[&q.partition], q);
    assert!(view.epoch > q.epoch);
    assert_eq!(
        fixture.owner.assert_put_history(q, &[b"first", b"second"]),
        fixture.transport.replicas[0].assert_put_history(q, &[b"first", b"second"])
    );
}
