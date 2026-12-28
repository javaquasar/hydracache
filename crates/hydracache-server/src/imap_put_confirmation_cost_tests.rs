use super::*;
use crate::imap_value_repair::version;

struct CountProbes {
    peer: Arc<PeerTransport>,
    calls: AtomicU64,
}

#[async_trait::async_trait]
impl ReplicaTransport for CountProbes {
    async fn apply(&self, request: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        self.peer.apply(request).await
    }

    async fn probe(&self, request: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        self.calls.fetch_add(1, Ordering::Relaxed);
        self.peer.probe(request).await
    }
}

#[tokio::test(start_paused = true)]
async fn plan020_exclusions_and_ordinary_cost() {
    for pinned in [false, true] {
        let Group {
            mut cluster,
            fixture,
            mut backend,
            mut messages,
            ..
        } = Group::new().await;
        let seed = seed_put(&backend, &mut cluster, &mut messages).await;
        if pinned {
            Transition::Promote
                .apply(&mut cluster, &fixture.owner, seed.partition, seed.partition)
                .await;
            Transition::Promote
                .apply(&mut cluster, &fixture.owner, seed.partition, seed.partition)
                .await;
            assert!(view(&cluster)
                .value_promotions
                .contains_key(&seed.partition));
        }
        let probes = Arc::new(CountProbes {
            peer: fixture.transport.clone(),
            calls: AtomicU64::new(0),
        });
        backend.value_transport = Some(probes.clone());
        let before = view(&cluster);
        let baseline = (
            fixture.owner.owner_applies(),
            fixture.transport.acks.lock().unwrap().len(),
        );
        let input = ClientRequestEnvelope::new("ordinary-cost", put(b"two"));
        let (mut proposal, resume) = fixture.owner.pause_put_reply();
        let begin = Instant::now();
        let wall_begin = std::time::Instant::now();
        let mut op = std::pin::pin!(backend.write_at_proven(
            "tenant",
            &input,
            1024,
            begin + WRITE_WAIT,
            None
        ));
        let first = tokio::select! {
            result = &mut op => panic!("write completed before its initial quorum: {result:?}"),
            packet = messages.recv() => packet.unwrap(),
        };
        assert_eq!(
            first.decode().unwrap().get_msg_type(),
            MessageType::MsgReadIndex
        );
        let lane = fixture.owner.lane(seed.partition).unwrap();
        assert!(lane.writer.try_acquire().is_err());
        cluster.drain_until_idle([first]);
        let prefix = tokio::select! {
            result = &mut op => panic!("write completed before proposal: {result:?}"),
            prefix = &mut proposal => prefix.unwrap(),
        };
        assert!(lane.writer.try_acquire().is_err());
        commit(&mut cluster, &backend.raft);
        resume.send(()).unwrap();
        assert_eq!(op.await, Ok((ClientResponse::Stored, Some(prefix.into()))));
        assert!(lane.writer.try_acquire().is_ok());
        let writer_elapsed = Instant::now() - begin;
        let writer_wall = wall_begin.elapsed();
        assert!(messages.try_recv().is_err());
        let after = view(&cluster);
        assert_eq!(prefix.epoch, before.epoch);
        assert_eq!(prefix.version, seed.version + 1);
        assert_eq!(after.applied_index, before.applied_index + 1);
        let acks = fixture.transport.acks.lock().unwrap().len() - baseline.1;
        assert_eq!(acks, 1);
        let flushes = fixture.owner.owner_applies() - baseline.0;
        assert_eq!(flushes, 1);
        let count = probes.calls.load(Ordering::Relaxed);
        assert_eq!(count, u64::from(pinned));
        assert_effect(&cluster, &fixture, prefix, &[b"seed", b"two"]);
        assert_read(
            &mut cluster,
            &backend,
            &mut messages,
            Some(prefix),
            Some(b"two"),
        )
        .await;
        eprintln!("cost pinned={pinned} read_index=1 owner_flush={flushes} replica_apply={acks} proposal=1 probe={count} writer_virtual={writer_elapsed:?} writer_wall={writer_wall:?}");
    }

    for kind in [
        "ttl",
        "cas",
        "conditional",
        "delete",
        "opaque",
        "scoped",
        "batch",
        "reused",
    ] {
        excluded_after_epoch_change(kind).await;
    }
}

async fn excluded_after_epoch_change(kind: &str) {
    let clock = Arc::new(ManualClock::default());
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = Group::with_replicas(|local, replication| {
        Arc::new(
            ValueReplica::with_journal(ValueJournal::temporary(), local, scope(), replication)
                .unwrap()
                .with_clock(Some(ReplicaClock {
                    authority: clock.clone(),
                    maximum_uncertainty_ms: 10,
                })),
        )
    })
    .await;
    let prior = seed_put(&backend, &mut cluster, &mut messages).await;
    let p = prior.partition;
    let probes = Arc::new(CountProbes {
        peer: fixture.transport.clone(),
        calls: AtomicU64::new(0),
    });
    backend.value_transport = Some(probes.clone());
    let (ns, key) = parts();
    let request = match kind {
        "ttl" => {
            *clock.0.lock().unwrap() = Some(TimeObservation {
                now_ms: 100,
                uncertainty_ms: 2,
            });
            ClientRequest::Put {
                ns,
                key,
                value: b"two".to_vec(),
                ttl_ms: Some(50),
                dimensions: Vec::new(),
            }
        }
        "cas" => ClientRequest::CompareAndSet {
            ns,
            key,
            expected: CasExpectation::Exact(b"seed".to_vec()),
            new_value: b"two".to_vec(),
            level: LockConsistency::Quorum,
        },
        "conditional" => ClientRequest::ConditionalPut {
            ns,
            key,
            value: b"two".to_vec(),
            ttl_ms: None,
            condition: ConditionalPutCondition::IfPresentValue(b"seed".to_vec()),
        },
        "delete" => ClientRequest::Invalidate { ns, key },
        _ => put(b"two"),
    };
    let mut input = ClientRequestEnvelope::new("excluded", request);
    if kind == "opaque" {
        input = input.with_idempotency_key("opaque");
    } else if kind == "scoped" {
        input = input.with_idempotency_key(format!("w10e:{}:scoped", prior.epoch.value()));
    }
    let reused = if kind == "reused" {
        fixture.transport.corrupt_ack.store(true, Ordering::Release);
        let cancelled =
            backend.write_at_proven("tenant", &input, 1024, Instant::now() + WRITE_WAIT, None);
        assert_eq!(
            drive(&mut cluster, &mut messages, std::pin::pin!(cancelled)).await,
            Err(ambiguous())
        );
        fixture
            .transport
            .corrupt_ack
            .store(false, Ordering::Release);
        Some(
            fixture
                .transport
                .last
                .lock()
                .unwrap()
                .clone()
                .unwrap()
                .mutation,
        )
    } else {
        None
    };
    assert_eq!(view(&cluster).value_prefixes[&p], prior);
    let (proposal, release) = fixture.owner.pause_put_reply();
    let deadline = Instant::now() + WRITE_WAIT;
    let backend = Arc::new(backend);
    let routed = RoutedValueBackend::new(backend.clone(), deadline_profile(), 1024);
    let mut op = std::pin::pin!(async {
        if kind == "batch" {
            let profile = deadline_profile();
            let (batches, rest) = routed
                .group_batch(&profile.principal(), &profile.tenant, u64::MAX, vec![input])
                .unwrap();
            assert!(rest.is_empty());
            let [batch]: [_; 1] = batches.try_into().unwrap();
            let [result]: [_; 1] = routed.call_batch(&batch).await.try_into().unwrap();
            result.outcome.map(|response| (response, result.applied))
        } else {
            backend
                .write_at_proven("tenant", &input, 1024, deadline, None)
                .await
        }
    });
    let prefix = pause_at_proposal(&mut cluster, &mut messages, op.as_mut(), proposal).await;
    if let Some(reused) = reused {
        assert_eq!(prefix, reused.certificate());
        let last = fixture.transport.last.lock().unwrap().clone().unwrap();
        assert_eq!(last.mutation, reused);
    }
    commit(&mut cluster, &backend.raft);
    assert_eq!(prefix.version, version(Some(prior)) + 1);
    assert_eq!(view(&cluster).value_prefixes[&p], prefix);
    Transition::Start
        .apply(&mut cluster, &fixture.owner, p, unrelated)
        .await;
    release.send(()).unwrap();
    let expected = if kind == "batch" {
        ClientErrorEnvelope::new(
            ClientErrorCode::BackendUnavailable,
            false,
            "HC/2 owner outcome unknown",
        )
    } else {
        ambiguous()
    };
    assert_eq!(
        drive(&mut cluster, &mut messages, op.as_mut()).await,
        Err(expected),
        "{kind}"
    );
    assert!(Instant::now() < deadline);
    assert_eq!(probes.calls.load(Ordering::Relaxed), 0);
    assert_single_prefix_proposal(&cluster, prefix);
    for copy in [&fixture.owner, &fixture.transport.replicas[0]] {
        assert!(copy.journal.view(p).unwrap().covers(Some(prefix)));
        assert_eq!(
            copy.journal
                .audit_image(prefix, |key| copy.scope.admits_storage_key(key, p))
                .unwrap(),
            fixture
                .owner
                .journal
                .audit_image(prefix, |key| fixture.owner.scope.admits_storage_key(key, p))
                .unwrap(),
            "{kind}"
        );
    }
    let value = (kind != "delete").then_some(b"two".as_slice());
    assert_read(&mut cluster, &backend, &mut messages, Some(prefix), value).await;
    eprintln!("excluded={kind} probe=0 P={prefix:?}");
}
