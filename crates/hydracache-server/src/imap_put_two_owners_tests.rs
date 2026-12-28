//! Two active owners share one replicated log and serve as each other's backup.
use super::*;

#[path = "imap_put_start_pause_tests.rs"]
mod start_pause;
#[path = "imap_put_start_race_tests.rs"]
mod start_race;

struct Peer {
    backend: ValueBackend<InMemoryRaftLogStore>,
    fixture: Fixture,
    messages: UnboundedReceiver<RaftWireMessage>,
    key: StructuredKey,
}

fn peer(group: &Group) -> Peer {
    let owner = group.fixture.transport.replicas[0].clone();
    let backup = group.fixture.owner.clone();
    let raft = group.cluster.node(3);
    let view = raft.partition_snapshot().unwrap();
    let (partition, key) = (0..4096)
        .find_map(|i| {
            let key = format!("second-{i}");
            let partition = scope().locate(key.as_bytes().to_vec()).ok()?.0;
            let placement = owner.placement(&view, partition)?;
            (partition != group.unrelated
                && placement.primary == owner.local
                && placement.backups == [backup.local.clone()])
            .then_some((partition, key))
        })
        .expect("reverse placement");
    assert_ne!(partition, group.fixture.partition);
    let fixture = Fixture::assemble(
        group.cluster.node(2),
        owner.clone(),
        vec![backup],
        partition,
        Arc::new(ManualClock::default()),
    );
    let (raft_transport, messages) = record_requests();
    let read = RaftOwnerReadBackend::new(
        raft.clone(),
        raft_transport.clone(),
        owner.clone(),
        owner.local.clone(),
        D2_PARTITION_COUNT,
        owner.replication,
    );
    let backend = ValueBackend {
        raft,
        raft_transport,
        value_transport: Some(fixture.transport.clone()),
        replica: owner,
        read,
    };
    Peer {
        backend,
        fixture,
        messages,
        key: StructuredKey::new(vec![key]).unwrap(),
    }
}

async fn take<F: Future>(
    mut op: Pin<&mut F>,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
    kind: MessageType,
) -> RaftWireMessage {
    let wire = tokio::select! {
        _ = &mut op => panic!("early completion before {kind:?}"),
        packet = messages.recv() => packet.unwrap(),
    };
    assert_eq!((wire.from, wire.to), (3, 1));
    assert_eq!(wire.decode().unwrap().get_msg_type(), kind);
    wire
}

async fn cross(wait_for_b: bool, after_apply: bool) {
    let mut group = Group::new().await;
    let Peer {
        backend,
        fixture,
        mut messages,
        key,
    } = peer(&group);
    let epoch = backend.raft.partition_snapshot().unwrap().epoch;
    let deadline = Instant::now() + Duration::from_millis(100);
    let req = ClientRequestEnvelope::new(
        "other",
        ClientRequest::Put {
            ns: parts().0,
            key: key.clone(),
            value: b"other".to_vec(),
            ttl_ms: None,
            dimensions: Vec::new(),
        },
    );
    let mut op =
        Box::pin(backend.write_at_proven("tenant", &req, MAX_VALUE_BYTES, deadline, Some(epoch)));
    let mut held = Some(take(op.as_mut(), &mut messages, MessageType::MsgReadIndex).await);
    if after_apply {
        group.cluster.drain_until_idle(held.take());
        let wire = take(op.as_mut(), &mut messages, MessageType::MsgPropose).await;
        group.cluster.drain_until_idle([wire]);
        group.cluster.tick_node(1);
        assert_eq!(fixture.version(), 1);
    }
    // A completes while B is waiting for its initial proof or has not yet
    // consumed a certified result. Both use the same physical pair of journals.
    let first = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("first", put(b"first")),
    )
    .await;
    assert_eq!(first.epoch, epoch);
    let publish = |g: &mut Group| start_wave(&mut g.cluster, &g.fixture.owner, g.unrelated);
    if !wait_for_b {
        publish(&mut group);
    }
    if let Some(packet) = held {
        group.cluster.drain_until_idle([packet]);
        if wait_for_b {
            let wire = take(op.as_mut(), &mut messages, MessageType::MsgPropose).await;
            group.cluster.drain_until_idle([wire]);
            group.cluster.tick_node(1);
        }
    }
    if !wait_for_b && after_apply {
        let wire = take(op.as_mut(), &mut messages, MessageType::MsgReadIndex).await;
        group.cluster.drain_until_idle([wire]);
    }
    let reply = op.await;
    let second = (after_apply || wait_for_b).then(|| last_mutation(&fixture).certificate());
    if wait_for_b {
        assert_eq!(
            reply,
            Ok((ClientResponse::Stored, Some(second.unwrap().into())))
        );
        publish(&mut group);
    } else if after_apply {
        assert_eq!(
            reply,
            Ok((ClientResponse::Stored, Some(second.unwrap().into())))
        );
    } else {
        assert_eq!(reply, Err(unavailable()));
    }

    assert!(Instant::now() < deadline);
    let view = backend.raft.partition_snapshot().unwrap();
    assert_eq!(view.epoch.value(), epoch.value() + 1);
    assert_prefix_on_voters(
        &group.cluster,
        group.fixture.partition,
        view.applied_index,
        Some(first),
    );
    assert_prefix_on_voters(
        &group.cluster,
        fixture.partition,
        view.applied_index,
        second,
    );
    assert_eq!(install_counts(&group.fixture), (1, 1));
    let count = u64::from(second.is_some());
    assert_eq!(install_counts(&fixture), (count, count));
    assert_images(&group.fixture, first, 0);
    if let Some(prefix) = second {
        assert_eq!(prefix.version, 1);
        assert_images(&fixture, prefix, 0);
    }
    backup::read_visible(
        &group.backend,
        &mut group.cluster,
        &mut group.messages,
        first,
        b"first",
    )
    .await;
    let get = ClientRequest::Get { ns: parts().0, key };
    let mut read = Box::pin(backend.read.read_at_proven(
        "tenant",
        &get,
        Instant::now() + Duration::from_millis(500),
        Some(view.epoch),
    ));
    let wire = take(read.as_mut(), &mut messages, MessageType::MsgReadIndex).await;
    group.cluster.drain_until_idle([wire]);
    let (result, version) = read.await.unwrap();
    assert_eq!(
        result,
        ClientResponse::Value {
            value: second.map(|_| b"other".to_vec())
        }
    );
    assert_eq!(version.version, count);
    assert!(messages.try_recv().is_err());
    eprintln!("PLAN013 pair wait_b={wait_for_b} applied_cut={after_apply} versions=1,{count} index={} epoch={}",view.applied_index,view.epoch.value());
}

#[tokio::test(start_paused = true)]
async fn plan013_one_idle_owner_does_not_cover_the_other() {
    for after_apply in [false, true] {
        for wait in [false, true] {
            cross(wait, after_apply).await;
        }
    }
}
