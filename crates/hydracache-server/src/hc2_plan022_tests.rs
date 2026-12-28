use super::*;
use crate::imap_value_journal::{next_record, InstallResult, Mutation};
use crate::imap_value_plane::REFUSE_FIRST_PROPOSAL;
use hydracache_client_hc2::wire::{
    batch_item, BatchItem, BatchItemState, BatchRequest, RetryDirective,
};

fn batch(keys: [Bytes; 3], identified: bool) -> InvocationRequest {
    let items = keys
        .into_iter()
        .zip([b"B", b"C", b"D"])
        .enumerate()
        .map(|(index, (key, value))| BatchItem {
            item_id: u32::try_from(index).unwrap() + 1,
            operation: Some(batch_item::Operation::Put(PutRequest {
                key,
                value: Bytes::from_static(value),
                ttl_ms: 0,
            })),
        })
        .collect();
    InvocationRequest {
        meta: Some(RequestMeta {
            tenant: "tenant".into(),
            idempotency_key: if identified {
                Bytes::from_static(b"plan022-parent")
            } else {
                Bytes::new()
            },
            ..Default::default()
        }),
        operation: Some(Operation::Batch(BatchRequest { items })),
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_batch_wire_positions_after_real_proposal_refusal() {
    for identified in [false, true] {
        let fixture = Fixture::new(0).await;
        let peer = &fixture.service.member.as_ref().unwrap().principal;
        let mut a = match invoke(1, A, Some(b"first")).message.unwrap() {
            Input::Invocation(request) => request,
            _ => unreachable!(),
        };
        fixture.backup.withhold_ack.store(true, Ordering::Release);
        a.meta.as_mut().unwrap().idempotency_key = Bytes::new();
        let mut write_a = Box::pin(dispatch_invocation_async(&fixture.service, peer, 1, a));
        assert!(futures_util::poll!(write_a.as_mut()).is_pending());
        drop(write_a);
        let p = partition(A);
        assert!(fixture.backup.applied.load(Ordering::Acquire));
        assert!(!fixture
            .raft
            .partition_snapshot()
            .unwrap()
            .value_prefixes
            .contains_key(&p));
        fixture.backup.withhold_ack.store(false, Ordering::Release);

        let b = other(true);
        let c = fixture.b();
        let partitions = [p, partition(&c), p];
        let invocation = batch([b, c, Bytes::from_static(A)], identified);
        let reached = Arc::new(AtomicBool::new(false));
        let response = REFUSE_FIRST_PROPOSAL
            .scope(
                reached.clone(),
                dispatch_invocation_async(&fixture.service, peer, 2, invocation.clone()),
            )
            .await;
        assert!(reached.load(Ordering::Acquire));
        let Some(ResultKind::Batch(response)) = response.result else {
            panic!("expected batch: {response:?}")
        };
        assert_eq!(response.receipts.len(), 3);
        assert_eq!(response.items.len(), 3);
        let expected = [
            (
                BatchItemState::NotApplied,
                RetryDirective::SameConnection,
                None,
            ),
            (BatchItemState::Confirmed, RetryDirective::Never, Some(1)),
            (BatchItemState::Confirmed, RetryDirective::Never, Some(2)),
        ];
        for (index, ((receipt, item), (state, retry, version))) in response
            .receipts
            .iter()
            .zip(&response.items)
            .zip(expected)
            .enumerate()
        {
            assert_eq!(receipt.item_id, index as u32 + 1);
            assert_eq!(receipt.partition_id, partitions[index].value());
            assert_eq!(receipt.state, state as i32);
            assert_eq!(item.meta.as_ref().unwrap().retry, retry as i32);
            assert_eq!(receipt.applied_version, version);
        }
        let after = fixture.raft.partition_snapshot().unwrap();
        assert_eq!(after.value_prefixes[&p].version, 2);
        assert_eq!(after.value_prefixes[&partitions[1]].version, 1);

        let response = dispatch_invocation_async(&fixture.service, peer, 3, invocation).await;
        let Some(ResultKind::Batch(response)) = response.result else {
            panic!("expected retry batch: {response:?}")
        };
        let expected = if identified { [3, 1, 2] } else { [3, 2, 4] };
        assert_eq!(response.receipts.len(), expected.len());
        assert_eq!(response.items.len(), expected.len());
        for (index, ((receipt, item), version)) in response
            .receipts
            .iter()
            .zip(&response.items)
            .zip(expected)
            .enumerate()
        {
            assert_eq!(receipt.item_id, index as u32 + 1);
            assert_eq!(receipt.partition_id, partitions[index].value());
            assert_eq!(receipt.state, BatchItemState::Confirmed as i32);
            assert_eq!(
                item.meta.as_ref().unwrap().retry,
                RetryDirective::Never as i32
            );
            assert_eq!(receipt.applied_version, Some(version));
        }
        let final_view = fixture.raft.partition_snapshot().unwrap();
        assert_eq!(
            final_view.value_prefixes[&p].version,
            if identified { 3 } else { 4 }
        );
        assert_eq!(
            final_view.value_prefixes[&partitions[1]].version,
            if identified { 1 } else { 2 }
        );
        eprintln!(
            "wire batch identified={identified} partitions={partitions:?} retry receipts={:?}",
            response.receipts
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_point_wire_refuses_when_p_proposal_is_refused() {
    for identified in [false, true] {
        let fixture = Fixture::new(0).await;
        let peer = &fixture.service.member.as_ref().unwrap().principal;
        let request = |id, value| match invoke(id, A, Some(value)).message.unwrap() {
            Input::Invocation(request) => request,
            _ => unreachable!(),
        };
        fixture.backup.withhold_ack.store(true, Ordering::Release);
        let mut a = Box::pin(dispatch_invocation_async(
            &fixture.service,
            peer,
            1,
            request(1, b"first"),
        ));
        assert!(futures_util::poll!(a.as_mut()).is_pending());
        drop(a);
        fixture.backup.withhold_ack.store(false, Ordering::Release);
        let mut b = request(2, b"refused");
        if identified {
            b.meta.as_mut().unwrap().idempotency_key = Bytes::from_static(b"point-id");
        }
        let reached = Arc::new(AtomicBool::new(false));
        let response = REFUSE_FIRST_PROPOSAL
            .scope(
                reached.clone(),
                dispatch_invocation_async(&fixture.service, peer, 2, b),
            )
            .await;
        assert!(reached.load(Ordering::Acquire));
        assert!(response.result.is_none());
        let meta = response.meta.unwrap();
        assert_eq!(meta.error, StableErrorCode::StableErrorUnavailable as i32);
        assert_eq!(meta.retry, RetryDirective::Never as i32);
        assert!(!fixture
            .raft
            .partition_snapshot()
            .unwrap()
            .value_prefixes
            .contains_key(&partition(A)));
    }
}

#[derive(Clone, Copy, Debug)]
enum PredecessorFailure {
    Flush,
    Image,
    Ack,
}

struct LoseAck(Arc<Backup>);

#[async_trait::async_trait]
impl ReplicaTransport for LoseAck {
    async fn apply(&self, request: ReplicaApply) -> hydracache::CacheResult<ReplicaApplyAck> {
        self.0.apply(request).await?;
        Err(hydracache::CacheError::Backend(
            "lost predecessor ACK".into(),
        ))
    }

    async fn probe(&self, request: ReplicaPrefix) -> hydracache::CacheResult<ReplicaPrefix> {
        self.0.probe(request).await
    }
}

fn failure_service(
    fixture: &Fixture,
    transport: Arc<dyn ReplicaTransport>,
) -> (Hc2ClientPlaneService, Arc<ValueReplica>) {
    let placement = fixture.topology.placement(partition(A)).unwrap();
    let replication = ReplicationConfig {
        replication_factor: 2,
        sync_backups: 1,
        ..ReplicationConfig::local_first()
    };
    let profile = DistributedHc2Config {
        tenant: "tenant".into(),
        client_cert_sha256: hex(&Sha256::digest(
            CertificateDer::from_pem_slice(fixture.pki.client_cert.as_bytes())
                .unwrap()
                .as_ref(),
        )),
        value_plane: Default::default(),
        chrony: None,
    };
    let ops = Arc::new(IMapOps::new(profile.value_plane));
    let view = fixture.raft.partition_snapshot().unwrap();
    ops.record_compatible(&view, placement.backups);
    let owner = Arc::new(
        ValueReplica::open(
            &fixture.dir.path().join("failure-owner"),
            placement.primary.clone(),
            scope(),
            replication,
        )
        .unwrap()
        .with_operations(Some(ops)),
    );
    let sink = Arc::new(InMemoryRaftMessageSink::default());
    let read = RaftOwnerReadBackend::new(
        fixture.raft.clone(),
        sink.clone(),
        owner.clone(),
        placement.primary,
        D2_PARTITION_COUNT,
        replication,
    );
    let backend = Arc::new(ValueBackend {
        raft: fixture.raft.clone(),
        raft_transport: sink,
        value_transport: Some(transport),
        replica: owner.clone(),
        read,
    });
    let principal = profile.principal();
    let routed = Arc::new(RoutedValueBackend::new(backend, profile, 128 * 1024));
    let dispatcher = Arc::new(
        ClientSurfaceDispatcher::from_backend(Default::default(), routed.clone()).unwrap(),
    );
    let service = Hc2ClientPlaneService::distributed(
        dispatcher,
        "p3",
        Arc::new(Grid(fixture.raft.clone())),
        principal,
        routed,
    );
    (service, owner)
}

async fn wire_refuses_successor(fault: PredecessorFailure) {
    for identified in [false, true] {
        for batch in [false, true] {
            let fixture = Fixture::new(0).await;
            let transport: Arc<dyn ReplicaTransport> = if matches!(fault, PredecessorFailure::Ack) {
                Arc::new(LoseAck(fixture.backup.clone()))
            } else {
                fixture.backup.clone()
            };
            let (service, owner) = failure_service(&fixture, transport);
            let journal = owner.plan022_test_journal();
            let partition = partition(A);
            let view = fixture.raft.partition_snapshot().unwrap();
            let placement = fixture.topology.placement(partition).unwrap();
            let mut backups = placement.backups;
            if matches!(fault, PredecessorFailure::Image) {
                backups[0].generation = backups[0].generation.next();
            }
            let image = Mutation {
                owner: placement.primary,
                backups,
                previous: [0; 32],
                key: scope().locate(A.to_vec()).unwrap().1,
                identity: None,
                record: next_record(partition, view.epoch, None, Some(b"first".to_vec())).unwrap(),
                expires_not_before_ms: None,
                decision: None,
                outcome_only: false,
            };
            let InstallResult::Pending(pending) =
                journal.install(None, image.clone(), true).unwrap()
            else {
                unreachable!()
            };
            pending.flush().unwrap();
            let flush_failed = Arc::new(AtomicBool::new(false));
            if matches!(fault, PredecessorFailure::Flush) {
                let reached = flush_failed.clone();
                journal.before_next_flush(move || {
                    reached.store(true, Ordering::Release);
                    Err(hydracache::CacheError::Backend(
                        "repeated predecessor flush".into(),
                    ))
                });
            }
            let Some(Input::Invocation(mut invocation)) =
                invoke(1, other(true), Some(b"second")).message
            else {
                unreachable!()
            };
            if identified {
                invocation.meta.as_mut().unwrap().idempotency_key =
                    Bytes::from_static(b"plan022-successor");
            }
            if batch {
                let Some(Operation::Put(put)) = invocation.operation.take() else {
                    unreachable!()
                };
                invocation.operation = Some(Operation::Batch(BatchRequest {
                    items: vec![BatchItem {
                        item_id: 1,
                        operation: Some(batch_item::Operation::Put(put)),
                    }],
                }));
            }
            let peer = &service.member.as_ref().unwrap().principal;
            let response = dispatch_invocation_async(&service, peer, 1, invocation).await;
            let context = format!("{fault:?} batch={batch} identified={identified}");
            let retry = if batch {
                let Some(ResultKind::Batch(response)) = response.result else {
                    panic!("{context}: expected batch response, got {response:?}");
                };
                assert_eq!(response.receipts.len(), 1, "{context}");
                assert_eq!(response.items.len(), 1, "{context}");
                let receipt = &response.receipts[0];
                assert_eq!(receipt.item_id, 1, "{context}");
                assert_eq!(receipt.partition_id, partition.value(), "{context}");
                assert_eq!(
                    receipt.state,
                    BatchItemState::NotApplied as i32,
                    "{context}"
                );
                assert_eq!(receipt.applied_epoch, None, "{context}");
                assert_eq!(receipt.applied_version, None, "{context}");
                let item = &response.items[0];
                assert!(item.result.is_none(), "{context}");
                assert_eq!(
                    item.meta.as_ref().unwrap().error,
                    StableErrorCode::StableErrorUnavailable as i32,
                    "{context}"
                );
                item.meta.as_ref().unwrap().retry
            } else {
                assert!(response.result.is_none(), "{context}");
                let meta = response.meta.unwrap();
                assert_eq!(
                    meta.error,
                    StableErrorCode::StableErrorUnavailable as i32,
                    "{context}"
                );
                meta.retry
            };
            assert_eq!(
                retry,
                if batch {
                    RetryDirective::SameConnection
                } else {
                    RetryDirective::Never
                } as i32,
                "{context}"
            );
            assert_eq!(
                flush_failed.load(Ordering::Acquire),
                matches!(fault, PredecessorFailure::Flush),
                "{context}"
            );
            assert_eq!(
                owner.owner_applies(),
                u64::from(matches!(fault, PredecessorFailure::Ack)),
                "{context}"
            );
            assert!(
                !fixture
                    .raft
                    .partition_snapshot()
                    .unwrap()
                    .value_prefixes
                    .contains_key(&partition),
                "{context}"
            );
            assert!(journal.has_pending(&image).unwrap(), "{context}");
            assert_eq!(
                fixture
                    .backup
                    .replica
                    .plan022_test_journal()
                    .has_pending(&image)
                    .unwrap(),
                matches!(fault, PredecessorFailure::Ack),
                "{context}"
            );
            eprintln!("wire {context}: unavailable, retry={retry}, no applied version");
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_wire_refuses_after_failed_predecessor_flush() {
    wire_refuses_successor(PredecessorFailure::Flush).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_wire_refuses_invalid_predecessor_image() {
    wire_refuses_successor(PredecessorFailure::Image).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_wire_refuses_after_lost_predecessor_ack() {
    wire_refuses_successor(PredecessorFailure::Ack).await;
}
