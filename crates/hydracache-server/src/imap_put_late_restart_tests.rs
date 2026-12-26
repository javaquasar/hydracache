//! Keep only the delayed wire packet, the journals and the live Raft group.
//! A lost in-memory debt is not a decision.
use super::*;

fn reopen_at(
    path: &Path,
) -> impl FnMut(PartitionMember, ReplicationConfig) -> Arc<ValueReplica> + '_ {
    move |who, config| {
        let volume = path.join(who.node.as_str());
        let started = std::time::Instant::now();
        let journal = loop {
            match ValueJournal::open(&volume) {
                Ok(journal) => break journal,
                Err(err)
                    if err.to_string().contains("could not acquire lock on")
                        && err.to_string().contains("WouldBlock")
                        && started.elapsed() < Duration::from_millis(250) =>
                {
                    std::thread::sleep(Duration::from_millis(5));
                }
                Err(err) => panic!("reopen value volume: {err}"),
            }
        };
        Arc::new(
            ValueReplica::with_journal(journal, who, scope(), config)
                .unwrap()
                .with_operations(Some(Arc::new(IMapOps::new(Default::default())))),
        )
    }
}

fn verify_copies(fixture: &Fixture, prefix: PartitionValuePrefix, expected: &[u8]) {
    let (namespace, key) = parts();
    let (_, storage_key) = fixture
        .owner
        .scope
        .route_key("tenant", &namespace, &key)
        .unwrap();
    let backup = &fixture.transport.replicas[0];
    assert_ne!(fixture.owner.local.node, backup.local.node);
    assert!(copies_match(&fixture.owner, backup, prefix));
    for replica in [&fixture.owner, backup] {
        let meta = replica.journal.load(prefix.partition).unwrap();
        let entry = replica
            .journal
            .read_entry(prefix.partition, &storage_key, &meta, Some(prefix))
            .unwrap()
            .unwrap();
        assert_eq!(entry.record.version, prefix.version);
        assert_eq!(entry.value(), Some(expected));
    }
}

enum Delayed {
    Owner(Vec<u8>),
    Proposal(RaftWireMessage),
}

async fn late_after_reopen(owner_call: bool, wave_first: bool) {
    let directory = tempfile::tempdir().unwrap();
    let open = || reopen_at(directory.path());
    let (mut group, old_peer) = with_roster(Group::with_replicas(open()).await);
    let prior = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("base", put(b"prior")),
    )
    .await;
    let partition = prior.partition;
    let deadline = Instant::now() + WRITE_WAIT;
    let (cluster, unrelated, delayed) = {
        let (
            Group {
                mut cluster,
                backend,
                fixture,
                unrelated,
                mut messages,
            },
            peer,
        ) = (group, old_peer);
        let a = Ingress::new(backend, &fixture);
        let b = Ingress::new(peer.backend, &peer.fixture);
        connect(&a, &b);
        b.link.hold.store(owner_call, Ordering::Release);
        let mut op = Box::pin(b.write("lost", put(b"late"), deadline));
        let delayed = if owner_call {
            tokio::select! {
                early = &mut op => panic!("unexpected early result {early:?}"),
                p = b.link.arrived.acquire() => p.unwrap().forget(),
            }
            Delayed::Owner(b.link.sent.lock().unwrap()[0].clone())
        } else {
            Delayed::Proposal(capture_forward(op.as_mut(), &mut cluster, &mut messages).await)
        };
        drop(op);
        assert_eq!(b.unresolved.load(Ordering::SeqCst), 1);
        assert!(close(&a, &b, deadline).await.is_none());
        (cluster, unrelated, delayed)
    };

    let group = Group::attach(cluster, partition, unrelated, open());
    let (
        Group {
            mut cluster,
            backend,
            fixture,
            mut messages,
            ..
        },
        peer,
    ) = with_roster(group);
    let a = Ingress::new(backend, &fixture);
    let b = Ingress::new(peer.backend, &peer.fixture);
    connect(&a, &b);
    verify_copies(&fixture, prior, b"prior");
    let leader = cluster.node(1);
    let before = leader.partition_snapshot().unwrap();
    assert_prefix_on_voters(&cluster, partition, before.applied_index, Some(prior));
    // Keep both new local gates closed during delivery to challenge their sufficiency.
    let paused = close(&a, &b, deadline).await.unwrap();
    let (read, packets) = leader.begin_read_index().unwrap();
    cluster.drain_until_idle(packets);
    assert!(paused.authorized(
        &cluster,
        &leader,
        read.complete().await.unwrap(),
        prior.epoch
    ));
    if wave_first {
        start_wave(&mut cluster, &fixture.owner, unrelated);
    }
    if let Delayed::Owner(bytes) = &delayed {
        // The serialized expiry is wall time, even while Tokio time is paused.
        // Never extend a packet or count expiry as a successful stale-route check.
        let expiry = serde_json::from_slice::<serde_json::Value>(bytes).unwrap()["expires_at_ms"]
            .as_u64()
            .unwrap();
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_millis();
        assert!(
            now < u128::from(expiry),
            "OwnerCall expired during journal reopen"
        );
    }
    match delayed {
        Delayed::Owner(bytes) if wave_first => {
            let refusal = b.link.deliver(&bytes).await.outcome.unwrap_err();
            assert_eq!(refusal.code, ClientErrorCode::BackendUnavailable);
            assert!(messages.try_recv().is_err());
            assert_eq!(install_counts(&fixture), (0, 0));
        }
        Delayed::Owner(bytes) => {
            let mut late = Box::pin(b.link.deliver(&bytes));
            let msg = capture_forward(late.as_mut(), &mut cluster, &mut messages).await;
            cluster.drain_until_idle([msg]);
            cluster.tick_node(1);
            assert_eq!(late.await.outcome, Ok(ClientResponse::Stored));
        }
        Delayed::Proposal(packet) => {
            cluster.drain_until_idle([packet]);
            cluster.tick_node(1);
        }
    }
    let cut = leader.partition_snapshot().unwrap();
    let prefix = cut.value_prefixes[&partition];
    assert_eq!(cut.primary_rebalance.is_some(), wave_first);
    let expected_index =
        before.applied_index + u64::from(wave_first) + u64::from(!owner_call || !wave_first);
    assert_prefix_on_voters(&cluster, partition, expected_index, Some(prefix));
    let bytes: &[u8] = if wave_first {
        assert_eq!(prefix, prior);
        b"prior"
    } else {
        assert_eq!(
            (prefix.version, prefix.previous, prefix.epoch),
            (2, prior.digest, prior.epoch)
        );
        b"late"
    };
    verify_copies(&fixture, prefix, bytes);
    drop(paused);
    drop((a, b, fixture, peer.fixture));
    let reopened = Group::attach(cluster, partition, unrelated, open());
    verify_copies(&reopened.fixture, prefix, bytes);
    eprintln!("PLAN017 delayed_owner={owner_call} wave_first={wave_first} lost_debt=1 fresh_gate=true applied={} version={} copies=2 client_ack=0",cut.applied_index,prefix.version);
}

#[tokio::test(start_paused = true)]
async fn plan017_delayed_owner_after_value_journals_reopen() {
    for first in [false, true] {
        late_after_reopen(true, first).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan017_delayed_proposal_after_value_journals_reopen() {
    for first in [false, true] {
        late_after_reopen(false, first).await;
    }
}
