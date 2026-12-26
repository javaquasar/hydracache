//! One cooperating ingress in a test. Neither Raft nor GET takes the lock.
use super::*;
use tokio::sync::RwLock;

async fn enter(
    gate: &RwLock<()>,
    backend: &ValueBackend<InMemoryRaftLogStore>,
    deadline: Instant,
    pinned: Option<ClusterEpoch>,
) -> Option<Result<AppliedOutcome, ClientErrorEnvelope>> {
    admit_value(gate, backend, deadline, pinned, b"second").await
}

async fn admit_value(
    gate: &RwLock<()>,
    backend: &ValueBackend<InMemoryRaftLogStore>,
    deadline: Instant,
    pinned: Option<ClusterEpoch>,
    value: &[u8],
) -> Option<Result<AppliedOutcome, ClientErrorEnvelope>> {
    let _admission = timeout_at(deadline, gate.read()).await.ok()?;
    // A grant can be ready on the same poll as expiry.
    if Instant::now() >= deadline {
        return None;
    }
    let epoch = pinned.unwrap_or_else(|| backend.raft.partition_snapshot().unwrap().epoch);
    let request = ClientRequestEnvelope::new("waiting", put(value));
    Some(
        backend
            .write_at_proven("tenant", &request, MAX_VALUE_BYTES, deadline, Some(epoch))
            .await,
    )
}

async fn seeded() -> (Group, PartitionValuePrefix) {
    let mut group = Group::new().await;
    let seed = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("seed", put(b"seed")),
    )
    .await;
    (group, seed)
}

async fn pending<F: Future>(mut f: Pin<&mut F>) {
    tokio::select! {
        biased;
        _ = &mut f => panic!("unexpected completion"),
        _ = std::future::ready(()) => {}
    }
}

#[tokio::test(start_paused = true)]
async fn plan013_wait_before_route_or_reject_a_stale_route() {
    for stale in [true, false] {
        let (
            Group {
                mut cluster,
                fixture,
                backend,
                mut messages,
                unrelated,
            },
            seed,
        ) = seeded().await;
        let gate = RwLock::new(());
        let closed = gate.write().await;
        let deadline = Instant::now() + Duration::from_millis(100);
        let mut next = Box::pin(enter(
            &gate,
            &backend,
            deadline,
            stale.then_some(seed.epoch),
        ));
        pending(next.as_mut()).await;
        assert!(messages.try_recv().is_err());
        start_wave(&mut cluster, &fixture.owner, unrelated);
        backup::read_visible(&backend, &mut cluster, &mut messages, seed, b"seed").await;
        tokio::time::advance(Duration::from_millis(30)).await;
        assert_eq!(install_counts(&fixture), (1, 1));
        let current = backend.raft.partition_snapshot().unwrap();
        assert_eq!(current.epoch.value(), seed.epoch.value() + 1);
        drop(closed);
        let (prefix, value) = if stale {
            recovery::drive_read_index(next.as_mut(), &mut cluster, &mut messages, false).await;
            assert_eq!(next.await, Some(Err(before_apply())));
            assert_eq!(install_counts(&fixture), (1, 1));
            (seed, b"seed".as_slice())
        } else {
            let wire = capture_forward(next.as_mut(), &mut cluster, &mut messages).await;
            let cert = last_mutation(&fixture).certificate();
            assert_eq!(
                (cert.epoch, cert.previous, cert.version),
                (current.epoch, seed.digest, 2)
            );
            cluster.drain_until_idle([wire]);
            cluster.tick_node(1);
            assert_eq!(
                next.await,
                Some(Ok((ClientResponse::Stored, Some(cert.into()))))
            );
            assert_eq!(install_counts(&fixture), (2, 2));
            (cert, b"second".as_slice())
        };
        assert!(Instant::now() < deadline);
        assert!(messages.try_recv().is_err());
        assert_prefix_on_voters(
            &cluster,
            fixture.partition,
            current.applied_index + u64::from(!stale),
            Some(prefix),
        );
        assert_images(&fixture, prefix, 0);
        backup::read_visible(&backend, &mut cluster, &mut messages, prefix, value).await;
        eprintln!(
            "PLAN013 route stale={stale} version={} installs={:?}",
            prefix.version,
            install_counts(&fixture)
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan013_cancel_expire_or_grant_at_deadline_never_dispatch() {
    let (
        Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            ..
        },
        seed,
    ) = seeded().await;
    let gate = RwLock::new(());
    let closed = gate.write().await;
    let deadline = Instant::now() + Duration::from_millis(50);
    let mut cancelled = Box::pin(enter(&gate, &backend, deadline, None));
    pending(cancelled.as_mut()).await;
    drop(cancelled);
    let mut tie = Box::pin(enter(&gate, &backend, deadline, None));
    pending(tie.as_mut()).await;
    assert_eq!(enter(&gate, &backend, deadline, None).await, None);
    assert_eq!(Instant::now(), deadline);
    drop(closed);
    assert_eq!(tie.await, None);
    assert!(gate.try_write().is_ok());
    assert!(messages.try_recv().is_err());
    assert_eq!(install_counts(&fixture), (1, 1));
    assert_images(&fixture, seed, 0);
    backup::read_visible(&backend, &mut cluster, &mut messages, seed, b"seed").await;
}

#[tokio::test(start_paused = true)]
async fn plan013_empty_admission_after_cancel_does_not_exclude_a_forwarded_put() {
    let (
        Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        },
        seed,
    ) = seeded().await;
    let gate = RwLock::new(());
    let deadline = Instant::now() + Duration::from_millis(100);
    let mut active = Box::pin(enter(&gate, &backend, deadline, None));
    let wire = capture_forward(active.as_mut(), &mut cluster, &mut messages).await;
    assert!(gate.try_write().is_err());
    let prefix = last_mutation(&fixture).certificate();
    assert_eq!((prefix.version, prefix.previous), (2, seed.digest));
    drop(active);
    let _closed = gate.try_write().unwrap();
    let old = backend.raft.partition_snapshot().unwrap();
    assert_prefix_on_voters(&cluster, fixture.partition, old.applied_index, Some(seed));
    // No PUT future is alive. Delivery of the original packet alone can
    // still certify the new value while the gate is closed.
    cluster.drain_until_idle([wire]);
    cluster.tick_node(1);
    assert_prefix_on_voters(
        &cluster,
        fixture.partition,
        old.applied_index + 1,
        Some(prefix),
    );
    start_wave(&mut cluster, &fixture.owner, unrelated);
    assert_prefix_on_voters(
        &cluster,
        fixture.partition,
        old.applied_index + 2,
        Some(prefix),
    );
    assert!(messages.try_recv().is_err());
    assert_eq!(install_counts(&fixture), (2, 2));
    assert_images(&fixture, prefix, 0);
    backup::read_visible(&backend, &mut cluster, &mut messages, prefix, b"second").await;
    eprintln!(
        "PLAN013 cancelled forwarded=1 live_calls=0 certified_version={} ack=0",
        prefix.version
    );
}

// Close while a real packet is outstanding. A later request must neither
// overtake the closer nor pin its route before the new epoch is applied.
#[tokio::test(start_paused = true)]
async fn plan013_drain_one_ingress_and_resume_waiting_put_after_apply() {
    let (
        Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        },
        seed,
    ) = seeded().await;
    let gate = RwLock::new(());
    let deadline = Instant::now() + Duration::from_millis(100);
    let mut old = Box::pin(enter(&gate, &backend, deadline, None));
    let packet = capture_forward(old.as_mut(), &mut cluster, &mut messages).await;
    let second = last_mutation(&fixture).certificate();
    assert_eq!(
        (second.version, second.previous, second.epoch),
        (2, seed.digest, seed.epoch)
    );
    let mut close = Box::pin(timeout_at(deadline, gate.write()));
    pending(close.as_mut()).await;
    let mut next = Box::pin(admit_value(&gate, &backend, deadline, None, b"third"));
    pending(next.as_mut()).await;
    assert!(messages.try_recv().is_err());
    cluster.drain_until_idle([packet]);
    cluster.tick_node(1);
    pending(close.as_mut()).await;
    assert_eq!(
        old.await,
        Some(Ok((ClientResponse::Stored, Some(second.into()))))
    );
    let closed = close.await.unwrap();
    start_wave(&mut cluster, &fixture.owner, unrelated);
    backup::read_visible(&backend, &mut cluster, &mut messages, second, b"second").await;
    tokio::time::advance(Duration::from_millis(25)).await;
    pending(next.as_mut()).await;
    assert!(messages.try_recv().is_err());
    drop(closed);
    let packet = capture_forward(next.as_mut(), &mut cluster, &mut messages).await;
    let third = last_mutation(&fixture).certificate();
    assert_eq!(
        (third.version, third.previous, third.epoch.value()),
        (3, second.digest, seed.epoch.value() + 1)
    );
    cluster.drain_until_idle([packet]);
    cluster.tick_node(1);
    assert_eq!(
        next.await,
        Some(Ok((ClientResponse::Stored, Some(third.into()))))
    );
    assert!(Instant::now() < deadline);
    let view = backend.raft.partition_snapshot().unwrap();
    assert_prefix_on_voters(&cluster, fixture.partition, view.applied_index, Some(third));
    assert!(messages.try_recv().is_err());
    assert_eq!(install_counts(&fixture), (3, 3));
    let history: &[&[u8]] = &[b"seed", b"second", b"third"];
    assert_eq!(
        fixture.owner.assert_put_history(third, history),
        fixture.transport.replicas[0].assert_put_history(third, history)
    );
    backup::read_visible(&backend, &mut cluster, &mut messages, third, b"third").await;
    eprintln!(
        "PLAN013 cycle old_epoch={} new_epoch={} versions=1,2,3 installs=3,3",
        second.epoch.value(),
        third.epoch.value()
    );
}
