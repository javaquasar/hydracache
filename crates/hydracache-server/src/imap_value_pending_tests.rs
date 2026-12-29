use super::*;

#[path = "imap_value_pending_deadline_tests.rs"]
mod deadline;
#[path = "imap_value_pending_legacy_tests.rs"]
mod legacy;
#[path = "imap_value_pending_recovery_tests.rs"]
mod recovery;
#[path = "imap_value_pending_repair_tests.rs"]
mod repair;

#[derive(Clone, Copy, Debug)]
enum CancelAt {
    Ack,
    ProposalStorage,
}

fn same_partition_key(group: &Group) -> StructuredKey {
    let owner = &group.fixture.owner;
    let (ns, original) = parts();
    let partition = group.fixture.partition;
    let (_, original_storage) = owner.scope.route_key("tenant", &ns, &original).unwrap();
    for candidate in 0..10_000 {
        let candidate = format!("plan022-{candidate}");
        let (located, storage) = owner.scope.locate(candidate.as_bytes().to_vec()).unwrap();
        if located == partition {
            let key = StructuredKey::new(vec![candidate]).unwrap();
            let (route, routed) = owner.scope.route_key("tenant", &ns, &key).unwrap();
            assert_eq!(route.partition, partition);
            assert_eq!(routed, storage);
            assert_ne!(storage, original_storage);
            return key;
        }
    }
    panic!("no second canonical key in {partition:?}");
}

fn put_key(key: StructuredKey, value: &[u8]) -> ClientRequest {
    ClientRequest::Put {
        ns: parts().0,
        key,
        value: value.to_vec(),
        ttl_ms: None,
        dimensions: Vec::new(),
    }
}

fn other_local_key(group: &Group) -> (PartitionId, StructuredKey) {
    let owner = &group.fixture.owner;
    let view = group.backend.raft.partition_snapshot().unwrap();
    (0..10_000)
        .find_map(|i| {
            let raw = format!("other-{i}");
            let partition = owner.scope.locate(raw.as_bytes().to_vec()).unwrap().0;
            (partition != group.fixture.partition
                && !view.value_prefixes.contains_key(&partition)
                && owner.placement(&view, partition).unwrap().primary == owner.local)
                .then(|| (partition, StructuredKey::new(vec![raw]).unwrap()))
        })
        .unwrap()
}

async fn write(
    group: &mut Group,
    request: ClientRequestEnvelope,
) -> Result<AppliedOutcome, ClientErrorEnvelope> {
    let deadline = Instant::now() + WRITE_WAIT;
    let attempt = group
        .backend
        .write_at_proven("tenant", &request, 1024, deadline, None);
    drive(
        &mut group.cluster,
        &mut group.messages,
        std::pin::pin!(attempt),
    )
    .await
}

async fn get(group: &mut Group, key: StructuredKey, value: Option<&[u8]>, version: u64) {
    let request = ClientRequest::Get { ns: parts().0, key };
    let attempt =
        group
            .backend
            .read
            .read_at_proven("tenant", &request, Instant::now() + WRITE_WAIT, None);
    let (response, observation) = drive(
        &mut group.cluster,
        &mut group.messages,
        std::pin::pin!(attempt),
    )
    .await
    .unwrap();
    assert_eq!(
        response,
        ClientResponse::Value {
            value: value.map(<[u8]>::to_vec)
        }
    );
    assert_eq!(observation.version, version);
}

fn prefix(group: &Group) -> Option<PartitionValuePrefix> {
    group
        .backend
        .raft
        .partition_snapshot()
        .unwrap()
        .value_prefixes
        .get(&group.fixture.partition)
        .copied()
}

fn last_apply(group: &Group) -> ReplicaApply {
    group
        .fixture
        .transport
        .last
        .lock()
        .unwrap()
        .clone()
        .unwrap()
}

async fn hold_proposal(
    group: &mut Group,
) -> (PartitionValuePrefix, RaftWireMessage, Option<ReplicaApply>) {
    let prior = prefix(group);
    let request = ClientRequestEnvelope::new("held-p", put(b"first"));
    let mut op = Box::pin(group.backend.write_at_proven(
        "tenant",
        &request,
        1024,
        Instant::now() + WRITE_WAIT,
        None,
    ));
    let proof = next_quorum(op.as_mut(), &mut group.messages).await;
    group.cluster.drain_until_idle([proof]);
    let packet = next_quorum(op.as_mut(), &mut group.messages).await;
    let prefix = proposed_prefix(&packet);
    drop(op);
    let last = group.fixture.transport.last.lock().unwrap().clone();
    assert_eq!(prefix.version, prior.map_or(1, |p| p.version + 1));
    assert_eq!(self::prefix(group), prior);
    (prefix, packet, last)
}

fn proposed_prefix(packet: &RaftWireMessage) -> PartitionValuePrefix {
    let wire = packet.decode().unwrap();
    assert_eq!(wire.get_msg_type(), MessageType::MsgPropose);
    assert_eq!(wire.entries.len(), 1);
    let entry = hydracache_cluster_raft::RaftMetadataCommandEnvelope::decode(&wire.entries[0].data)
        .unwrap();
    let hydracache::RaftMetadataCommand::CommitValuePrefix(prefix) = entry.command else {
        panic!("expected value prefix");
    };
    prefix
}

async fn cancel(
    group: &mut Group,
    phase: CancelAt,
    request: ClientRequestEnvelope,
) -> ReplicaApply {
    let Group {
        fixture,
        backend,
        cluster,
        messages,
        ..
    } = group;
    let mut op = Box::pin(backend.write_at_proven(
        "tenant",
        &request,
        1024,
        Instant::now() + WRITE_WAIT,
        None,
    ));
    let packet = next_quorum(op.as_mut(), messages).await;
    let context = quorum_context(&packet);
    cluster.drain_until_idle([packet]);
    let link = &fixture.transport;
    link.hold_ack.store(true, Ordering::Release);
    tokio::select! {
        reply = &mut op => panic!("write completed before ACK: {reply:?}"),
        permit = link.entered.acquire() => permit.unwrap().forget(),
    }
    let image = link.last.lock().unwrap().clone().unwrap();
    if matches!(phase, CancelAt::ProposalStorage) {
        let lane = fixture.owner.lane(fixture.partition).unwrap();
        let _storage = lane.storage.try_lock().unwrap();
        link.release.add_permits(1);
        assert!(poll_once(op.as_mut()).is_pending());
        assert!(poll_once(std::pin::pin!(lane.storage.queued.notified())).is_ready());
        drop(op);
    } else {
        drop(op);
    }
    link.hold_ack.store(false, Ordering::Release);
    assert!(messages.try_recv().is_err());
    assert!(backend.raft.take_outbound_messages().is_empty());
    eprintln!(
        "cancel {phase:?} context={context:02x?} P={:?} target={:?}",
        image.mutation.certificate(),
        image.target
    );
    image
}

fn assert_stranded(group: &Group, image: &ReplicaApply, prior: Option<PartitionValuePrefix>) {
    let owner = &group.fixture.owner;
    let partition = group.fixture.partition;
    let mutation = &image.mutation;
    let p = mutation.certificate();
    let epoch = group.backend.raft.partition_snapshot().unwrap().epoch;
    let view = group.backend.raft.partition_snapshot().unwrap();
    let place = owner.placement(&view, partition).unwrap();
    assert_eq!(owner.local, place.primary);
    assert_eq!(mutation.owner, place.primary);
    assert_eq!(mutation.backups, place.backups);
    assert_eq!(
        mutation.backups,
        vec![group.fixture.transport.replicas[0].local.clone()]
    );
    assert_eq!(p.partition, partition);
    assert_eq!(p.epoch, epoch);
    assert_eq!(p.version, prior.map_or(1, |r| r.version + 1));
    assert_eq!(p.previous, prior.map_or([0; 32], |r| r.digest));
    let lane = owner.lane(partition).unwrap();
    assert!(lane.writer.try_acquire().is_ok());
    assert!(lane.storage.try_lock().is_ok());
    for peer in std::iter::once(owner).chain(&group.fixture.transport.replicas) {
        assert!(peer.journal.has_pending(mutation).unwrap());
        assert!(peer.journal.peek(partition).unwrap().covers(prior));
    }
    for voter in 1..=3 {
        let raft = group.cluster.node(voter);
        let view = raft.partition_snapshot().unwrap();
        assert_eq!(view.epoch, epoch);
        assert_eq!(view.value_prefixes.get(&partition).copied(), prior);
        assert!(!raft.command_envelopes().iter().any(|entry| {
            entry.command == hydracache::RaftMetadataCommand::CommitValuePrefix(p)
        }));
    }
}

fn assert_event(
    group: &Group,
    required: PartitionValuePrefix,
    effect: PartitionValuePrefix,
    key: &StructuredKey,
    value: &[u8],
) {
    let (_, storage) = group
        .fixture
        .owner
        .scope
        .route_key("tenant", &parts().0, key)
        .unwrap();
    for voter in 1..=3 {
        let entries = group.cluster.node(voter).command_envelopes();
        assert_eq!(
            entries
                .iter()
                .filter(|entry| {
                    entry.command == hydracache::RaftMetadataCommand::CommitValuePrefix(effect)
                })
                .count(),
            1
        );
    }
    for peer in std::iter::once(&group.fixture.owner).chain(&group.fixture.transport.replicas) {
        let event = peer
            .journal
            .certified_event(required.partition, effect.version, required, true)
            .unwrap()
            .unwrap()
            .unwrap();
        assert_eq!(event.version, effect.version);
        assert_eq!(event.key, storage);
        assert_eq!(event.value.as_deref(), Some(value));
        assert!(!event.removed);
    }
}

async fn cancelled_anonymous_put_does_not_block_other_key(phase: CancelAt, seeded: bool) {
    let mut group = Group::new().await;
    let (_, first) = parts();
    let second = same_partition_key(&group);
    if seeded {
        assert_eq!(
            write(&mut group, ClientRequestEnvelope::new("seed", put(b"seed")))
                .await
                .unwrap()
                .0,
            ClientResponse::Stored
        );
        group.cluster.tick_node(1);
    }
    let prior = prefix(&group);
    assert_eq!(prior.map(|r| r.version), seeded.then_some(1));
    let image = cancel(
        &mut group,
        phase,
        ClientRequestEnvelope::new("a", put(b"first")),
    )
    .await;
    assert!(image.mutation.identity.is_none());
    assert_stranded(&group, &image, prior);
    get(
        &mut group,
        first.clone(),
        seeded.then_some(b"seed".as_slice()),
        prior.map_or(0, |p| p.version),
    )
    .await;
    let p = image.mutation.certificate();
    let reply = write(
        &mut group,
        ClientRequestEnvelope::new("b", put_key(second.clone(), b"second")),
    )
    .await;
    eprintln!("B phase={phase:?} seeded={seeded} R0={prior:?} P={p:?} reply={reply:?}");
    assert_eq!(
        reply,
        Ok((
            ClientResponse::Stored,
            Some(AppliedVersion {
                epoch: p.epoch,
                version: p.version + 1
            })
        ))
    );
    group.cluster.tick_node(1);
    let q = prefix(&group).unwrap();
    assert_eq!(
        (q.epoch, q.version, q.previous),
        (p.epoch, p.version + 1, p.digest)
    );
    assert_event(&group, q, p, &first, b"first");
    assert_event(&group, q, q, &second, b"second");
    assert_single_prefix_proposal(&group.cluster, p);
    assert_single_prefix_proposal(&group.cluster, q);
    get(&mut group, first, Some(b"first"), q.version).await;
    get(&mut group, second, Some(b"second"), q.version).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_cancelled_anonymous_put_does_not_block_other_key_ack() {
    cancelled_anonymous_put_does_not_block_other_key(CancelAt::Ack, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_cancelled_anonymous_put_does_not_block_other_key_proposal_storage() {
    cancelled_anonymous_put_does_not_block_other_key(CancelAt::ProposalStorage, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_cancelled_anonymous_put_does_not_block_other_key_ack_seeded() {
    cancelled_anonymous_put_does_not_block_other_key(CancelAt::Ack, true).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_cancelled_anonymous_put_does_not_block_other_key_proposal_storage_seeded() {
    cancelled_anonymous_put_does_not_block_other_key(CancelAt::ProposalStorage, true).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_identical_anonymous_condition_has_one_winner() {
    let mut group = Group::new().await;
    let (ns, key) = parts();
    let request = ClientRequest::ConditionalPut {
        ns,
        key,
        value: b"first".to_vec(),
        ttl_ms: None,
        condition: ConditionalPutCondition::IfAbsent,
    };
    let image = cancel(
        &mut group,
        CancelAt::Ack,
        ClientRequestEnvelope::new("a", request.clone()),
    )
    .await;
    assert_stranded(&group, &image, None);
    let p = image.mutation.certificate();
    assert_eq!(
        write(&mut group, ClientRequestEnvelope::new("b", request)).await,
        Ok((
            ClientResponse::ConditionalStored { stored: false },
            Some(p.into())
        ))
    );
    assert_eq!(prefix(&group), Some(p));
}

fn cas(expected: &[u8]) -> ClientRequest {
    let (ns, key) = parts();
    ClientRequest::CompareAndSet {
        ns,
        key,
        expected: CasExpectation::Exact(expected.to_vec()),
        new_value: b"second".to_vec(),
        level: LockConsistency::Quorum,
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_negative_condition_observes_completed_predecessor() {
    let mut group = Group::new().await;
    let image = cancel(
        &mut group,
        CancelAt::Ack,
        ClientRequestEnvelope::new("a", put(b"first")),
    )
    .await;
    assert_stranded(&group, &image, None);
    let p = image.mutation.certificate();
    assert_eq!(
        write(&mut group, ClientRequestEnvelope::new("b", cas(b"first"))).await,
        Ok((
            ClientResponse::CasApplied { new_version: 2 },
            Some(AppliedVersion {
                epoch: p.epoch,
                version: 2
            })
        ))
    );
    assert_eq!(prefix(&group).unwrap().previous, p.digest);
}

#[derive(Clone, Copy, Debug)]
enum AckFailure {
    Undelivered,
    Lost,
    Mismatch,
}

struct FailedAck {
    transport: Arc<PeerTransport>,
    failure: AckFailure,
}

#[async_trait::async_trait]
impl ReplicaTransport for FailedAck {
    async fn apply(&self, message: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        if matches!(self.failure, AckFailure::Undelivered) {
            return Err(transport_unavailable());
        }
        let mut ack = self.transport.apply(message).await?;
        match self.failure {
            AckFailure::Undelivered => unreachable!(),
            AckFailure::Lost => Err(transport_unavailable()),
            AckFailure::Mismatch => {
                ack.replica.generation = ack.replica.generation.next();
                Ok(ack)
            }
        }
    }

    async fn probe(&self, message: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        self.transport.probe(message).await
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_lost_or_mismatched_ack_unblocks_after_recovery() {
    let mut replies = Vec::new();
    for failure in [
        AckFailure::Undelivered,
        AckFailure::Lost,
        AckFailure::Mismatch,
    ] {
        let mut group = Group::new().await;
        let transport = group.fixture.transport.clone();
        let partition = group.fixture.partition;
        group.backend.value_transport = Some(Arc::new(FailedAck {
            transport: transport.clone(),
            failure,
        }));
        assert_eq!(
            write(&mut group, ClientRequestEnvelope::new("a", put(b"first"))).await,
            Err(ambiguous())
        );
        assert_eq!(prefix(&group), None);
        assert_eq!(group.fixture.owner.owner_applies(), 1);
        let delivered = !matches!(failure, AckFailure::Undelivered);
        let physical_applies = transport.replicas[0].replica_applies();
        match failure {
            AckFailure::Undelivered => assert_eq!(physical_applies, 0),
            AckFailure::Lost => {
                assert!(physical_applies > 1);
                let acks = transport.acks.lock().unwrap();
                assert_eq!(acks.len() as u64, physical_applies);
                assert!(acks.iter().all(|ack| ack == &acks[0]));
            }
            AckFailure::Mismatch => assert_eq!(physical_applies, 1),
        }
        if delivered {
            assert_stranded(&group, &last_apply(&group), None);
        }
        group.backend.value_transport = Some(transport);
        let other = same_partition_key(&group);
        let reply = write(
            &mut group,
            ClientRequestEnvelope::new("b", put_key(other, b"second")),
        )
        .await;
        eprintln!("ACK failure={failure:?} partition={partition:?} recovered B={reply:?}");
        replies.push((failure, reply));
    }
    for (failure, reply) in replies {
        assert_eq!(
            reply
                .unwrap_or_else(|error| panic!("{failure:?}: {error:?}"))
                .0,
            ClientResponse::Stored
        );
    }
}

fn fail_flush(group: &Group) {
    group
        .fixture
        .owner
        .journal
        .before_next_flush(|| Err(CacheError::Backend("plan022 owner flush".into())));
}

#[tokio::test(start_paused = true)]
async fn plan022_failed_flush_requires_fresh_durability() {
    let mut group = Group::new().await;
    let transport = group.fixture.transport.clone();
    fail_flush(&group);
    assert_eq!(
        write(&mut group, ClientRequestEnvelope::new("a", put(b"first"))).await,
        Err(ambiguous())
    );
    assert_eq!(prefix(&group), None);
    assert!(transport.last.lock().unwrap().is_none());
    fail_flush(&group);
    let b = ClientRequestEnvelope::new("b", put_key(same_partition_key(&group), b"second"));
    assert_eq!(write(&mut group, b.clone()).await, Err(before_apply()));
    assert!(transport.last.lock().unwrap().is_none());
    assert_eq!(prefix(&group), None);
    let reply = write(&mut group, b).await;
    eprintln!("after two injected flush failures recovered B={reply:?}");
    assert_eq!(reply.unwrap().0, ClientResponse::Stored);
    assert_eq!(prefix(&group).unwrap().version, 2);
}

#[tokio::test(start_paused = true)]
async fn plan022_other_partition_and_identical_put_are_controls() {
    let mut group = Group::new().await;
    let image = cancel(
        &mut group,
        CancelAt::Ack,
        ClientRequestEnvelope::new("a", put(b"first")),
    )
    .await;
    assert_stranded(&group, &image, None);
    let owner = &group.fixture.owner;
    let view = group.backend.raft.partition_snapshot().unwrap();
    let other = (0..10_000)
        .find_map(|i| {
            let raw = format!("other-{i}");
            let partition = owner.scope.locate(raw.as_bytes().to_vec()).unwrap().0;
            (partition != group.fixture.partition
                && !view.value_prefixes.contains_key(&partition)
                && owner.placement(&view, partition).unwrap().primary == owner.local)
                .then(|| (partition, StructuredKey::new(vec![raw]).unwrap()))
        })
        .unwrap();
    assert_eq!(
        write(
            &mut group,
            ClientRequestEnvelope::new("other", put_key(other.1, b"other"))
        )
        .await
        .unwrap()
        .0,
        ClientResponse::Stored
    );
    group.cluster.tick_node(1);
    assert_eq!(
        group
            .backend
            .raft
            .partition_snapshot()
            .unwrap()
            .value_prefixes[&other.0]
            .version,
        1
    );
    assert_stranded(&group, &image, None);
    let p = image.mutation.certificate();
    assert_eq!(
        write(
            &mut group,
            ClientRequestEnvelope::new("retry", put(b"first"))
        )
        .await,
        Ok((ClientResponse::Stored, Some(p.into())))
    );
    group.cluster.tick_node(1);
    assert_event(&group, p, p, &parts().1, b"first");
}

#[tokio::test(start_paused = true)]
async fn plan022_identified_negative_pending_requires_its_identity() {
    let mut group = Group::new().await;
    let request =
        ClientRequestEnvelope::new("a", cas(b"missing")).with_idempotency_key("plan022-cas");
    let image = cancel(&mut group, CancelAt::Ack, request.clone()).await;
    assert!(image.mutation.outcome_only);
    assert_stranded(&group, &image, None);
    let other = same_partition_key(&group);
    assert_eq!(
        write(
            &mut group,
            ClientRequestEnvelope::new("other", put_key(other, b"other"))
        )
        .await,
        Err(before_apply())
    );
    assert_stranded(&group, &image, None);
    let p = image.mutation.certificate();
    assert_eq!(
        write(&mut group, request).await,
        Ok((
            ClientResponse::CasMismatch { current: None },
            Some(p.into())
        ))
    );
    assert_eq!(prefix(&group), Some(p));
}
