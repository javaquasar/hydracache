use super::*;
use hydracache_cluster_raft::RaftMetadataRuntimeConfig;

async fn command(
    dispatcher: &ClientSurfaceDispatcher,
    request: ClientRequest,
    id: Option<&str>,
) -> ClientResponse {
    let mut envelope = ClientRequestEnvelope::new("recovery", request);
    envelope.idempotency_key = id.map(str::to_owned);
    dispatcher
        .dispatch_verified_request(&identity(), envelope)
        .await
        .result
        .unwrap()
}

#[tokio::test]
async fn partition_version_recovers_past_tombstone_high_water() {
    let dir = tempfile::tempdir().unwrap();
    let (partition, storage_key) = scope().locate(b"key".to_vec()).unwrap();
    let (ns, key) = parts();
    let put = |bytes: &[u8]| ClientRequest::Put {
        ns: ns.clone(),
        key: key.clone(),
        value: bytes.to_vec(),
        ttl_ms: None,
        dimensions: Vec::new(),
    };
    let remove = ClientRequest::RemoveIfValue {
        ns: ns.clone(),
        key: key.clone(),
        expected: b"old".to_vec(),
        level: LockConsistency::Quorum,
    };
    let get = ClientRequest::Get {
        ns: ns.clone(),
        key: key.clone(),
    };
    let deleted = ClientResponse::CasApplied { new_version: 2 };
    for pass in 0..3 {
        // Drop and reopen both stores between passes. A metadata export alone
        // does not recover the Raft log's term and applied boundary.
        let raft = Arc::new(
            RaftMetadataRuntime::sled_with_config(
                RaftMetadataRuntimeConfig::single_node("high-water", 1),
                dir.path().join("raft"),
            )
            .unwrap(),
        );
        if pass == 0 {
            raft.join_member(ClusterCandidate::member("a"))
                .await
                .unwrap();
        }
        let replication = ReplicationConfig {
            replication_factor: 1,
            sync_backups: 0,
            ..ReplicationConfig::local_first()
        };
        let member = PartitionTopology::from_snapshot(
            raft.partition_snapshot().unwrap(),
            D2_PARTITION_COUNT,
            replication,
        )
        .unwrap()
        .placement(partition)
        .unwrap()
        .primary;
        let replica = Arc::new(
            ValueReplica::open(
                &dir.path().join("values"),
                member.clone(),
                scope(),
                replication,
            )
            .unwrap(),
        );
        let sink = Arc::new(InMemoryRaftMessageSink::default());
        let read = RaftOwnerReadBackend::new(
            raft.clone(),
            sink.clone(),
            replica.clone(),
            member,
            D2_PARTITION_COUNT,
            replication,
        );
        let backend = Arc::new(ValueBackend {
            raft: raft.clone(),
            raft_transport: sink,
            value_transport: None,
            replica: replica.clone(),
            read,
        });
        let dispatcher =
            ClientSurfaceDispatcher::from_backend(Default::default(), backend).unwrap();
        let prefix = || raft.partition_snapshot().unwrap().value_prefixes[&partition];
        match pass {
            0 => {
                assert_eq!(
                    command(&dispatcher, put(b"old"), Some("original")).await,
                    ClientResponse::Stored
                );
                assert_eq!(
                    command(&dispatcher, remove.clone(), Some("delete")).await,
                    deleted
                );
                assert_eq!(prefix().version, 2);
            }
            1 => {
                let prior = prefix();
                assert_eq!(prior.version, 2);
                let journal = &replica.journal;
                let meta = journal.load(partition).unwrap();
                let row = journal
                    .read_entry(partition, &storage_key, &meta, Some(prior))
                    .unwrap()
                    .unwrap();
                assert!(row.record.is_tombstone());
                assert_eq!(row.record.version, prior.version);
                assert_eq!(
                    command(&dispatcher, put(b"old"), Some("original")).await,
                    ClientResponse::Stored
                );
                assert_eq!(
                    command(&dispatcher, get.clone(), None).await,
                    ClientResponse::Value { value: None }
                );
                assert_eq!(prefix(), prior);
                assert_eq!(
                    command(&dispatcher, put(b"new"), Some("replacement")).await,
                    ClientResponse::Stored
                );
                assert_eq!(prefix().version, 3);
            }
            _ => {
                let prior = prefix();
                assert_eq!(prior.version, 3);
                assert_eq!(
                    command(&dispatcher, remove.clone(), Some("delete")).await,
                    deleted
                );
                assert_eq!(
                    command(&dispatcher, get.clone(), None).await,
                    ClientResponse::Value {
                        value: Some(b"new".to_vec())
                    }
                );
                assert_eq!(prefix(), prior);
            }
        }
    }
}
