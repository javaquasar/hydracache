//! Reopen real value journals after an ambiguous PUT. The Raft group stays live.

use std::collections::HashSet;
use std::fs;

use super::*;

const V1: &[u8] = b"before recovery";
const V2: &[u8] = b"certified before the wave";

#[tokio::test(start_paused = true)]
async fn plan009_owner_leader_reopens_both_journals_after_ambiguous_put() {
    for confirm in [false, true] {
        reopen_both_journals(true, confirm).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan009_owner_follower_reopens_both_journals_after_ambiguous_put() {
    for confirm in [false, true] {
        reopen_both_journals(false, confirm).await;
    }
}

async fn reopen_both_journals(owner_leader: bool, confirm: bool) {
    let directory = tempfile::tempdir().unwrap();
    let paths = [
        directory.path().join("owner"),
        directory.path().join("backup"),
    ];
    let mut initial_paths = paths.iter();
    let mut group = Group::with_replicas(|member, replication| {
        open_replica(initial_paths.next().unwrap(), member, replication)
    })
    .await;
    assert!(initial_paths.next().is_none());

    let prior = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("recovery-seed", put(V1)),
    )
    .await;
    if owner_leader {
        group.cluster.request_leadership_transfer(1, 2).unwrap();
        group.cluster.tick_node(2);
    }
    assert_eq!(
        group.cluster.leader_id(),
        Some(if owner_leader { 2 } else { 1 })
    );

    let prefix = put_across_wave(&mut group, prior, owner_leader, confirm).await;
    let Group {
        mut cluster,
        fixture,
        backend,
        ..
    } = group;
    let epoch = backend.raft.partition_snapshot().unwrap().epoch;
    let (namespace, key) = parts();
    let (_, storage_key) = fixture
        .owner
        .scope
        .route_key("tenant", &namespace, &key)
        .unwrap();
    let initial_copies = [&fixture.owner, &fixture.transport.replicas[0]];
    let members = initial_copies.map(|replica| replica.local.clone());
    let replication = fixture.owner.replication;
    let expected = journal_data(&fixture.owner, prefix, &storage_key);
    assert_eq!(
        journal_data(&fixture.transport.replicas[0], prefix, &storage_key),
        expected
    );
    drop(backend);
    drop(fixture);

    let open = |slot: usize, path: &Path| open_replica(path, members[slot].clone(), replication);
    let mut contexts = HashSet::new();
    {
        let copies = [open(0, &paths[0]), open(1, &paths[1])];
        for copy in &copies {
            assert_eq!(journal_data(copy, prefix, &storage_key), expected);
        }
        assert_fresh_data(&mut cluster, &copies, epoch, prefix, None, &mut contexts).await;
    }

    for (lost, survivor, label) in [(0, 1, "owner"), (1, 0, "backup")] {
        let empty = directory.path().join(format!("empty-{label}"));
        {
            // Present an empty volume with exactly the same placement and generation.
            let copies = std::array::from_fn(|slot| {
                open(slot, if slot == lost { &empty } else { &paths[slot] })
            });
            assert!(!copies[lost].journal.has_value_state().unwrap());
            assert!(copies[lost].journal.audit_image(prefix, |_| true).is_err());
            assert_eq!(
                journal_data(&copies[survivor], prefix, &storage_key),
                expected
            );
            assert_fresh_data(
                &mut cluster,
                &copies,
                epoch,
                prefix,
                Some(lost),
                &mut contexts,
            )
            .await;
        }

        // Restore the missing volume from the surviving closed journal. This is
        // an offline copy, separate from the network repair protocol.
        let restored = directory.path().join(format!("restored-{label}"));
        copy_closed_journal(&paths[survivor], &restored);
        let copies = std::array::from_fn(|slot| {
            open(
                slot,
                if slot == lost {
                    &restored
                } else {
                    &paths[slot]
                },
            )
        });
        for copy in &copies {
            assert_eq!(journal_data(copy, prefix, &storage_key), expected);
        }
        assert_fresh_data(&mut cluster, &copies, epoch, prefix, None, &mut contexts).await;
    }
    assert_eq!(contexts.len(), 5);
    eprintln!(
        "PLAN009 owner_leader={owner_leader} v1={} v2={} epoch={} confirmed={confirm} reopened=2 recovered_owner=true recovered_backup=true fresh_reads={}",
        prior.version,
        prefix.version,
        epoch.value(),
        contexts.len(),
    );
}

fn open_replica(
    path: &Path,
    member: PartitionMember,
    replication: ReplicationConfig,
) -> Arc<ValueReplica> {
    Arc::new(ValueReplica::open(path, member, scope(), replication).unwrap())
}

async fn put_across_wave(
    group: &mut Group,
    prior: PartitionValuePrefix,
    owner_leader: bool,
    confirm: bool,
) -> PartitionValuePrefix {
    let Group {
        cluster,
        fixture,
        backend,
        messages,
        unrelated,
    } = group;
    let before = backend.raft.partition_snapshot().unwrap();
    let (mut proposed, release) = fixture.owner.reply_checkpoint.pause();
    let deadline = Instant::now() + WRITE_WAIT;
    let envelope = ClientRequestEnvelope::new("recovery-put", put(V2));
    let attempt = record_pending_retry(backend.write_at_proven(
        "tenant",
        &envelope,
        MAX_VALUE_BYTES,
        deadline,
        Some(before.epoch),
    ));
    tokio::pin!(attempt);
    drive_read_index(attempt.as_mut(), cluster, messages, owner_leader).await;
    let prefix = tokio::select! {
        early = &mut attempt => panic!("PUT completed before the epoch transition: {early:?}"),
        result = &mut proposed => result.unwrap(),
        message = messages.recv() => panic!("unexpected message before checkpoint: {message:?}"),
    };
    let mutation = last_mutation(fixture);
    assert_eq!(
        (prior.version, prefix.version, prefix.previous),
        (1, 2, prior.digest)
    );
    assert_eq!(prefix.epoch, before.epoch);
    assert_eq!(prefix, mutation.certificate());
    assert_eq!(mutation.identity, None);
    assert_eq!(mutation.expires_not_before_ms, None);
    assert_eq!(install_counts(fixture), (2, 2));
    for copy in [&fixture.owner, &fixture.transport.replicas[0]] {
        assert!(copy.journal.has_pending(&mutation).unwrap());
    }
    assert_prefix_on_voters(cluster, prefix.partition, before.applied_index, Some(prior));
    cluster.drain_until_idle(backend.raft.take_outbound_messages());
    cluster.tick_node(cluster.leader_id().unwrap());
    assert_prefix_on_voters(
        cluster,
        prefix.partition,
        before.applied_index + 1,
        Some(prefix),
    );
    start_wave(cluster, &fixture.owner, *unrelated);
    assert_prefix_on_voters(
        cluster,
        prefix.partition,
        before.applied_index + 2,
        Some(prefix),
    );
    release.send(()).unwrap();
    if confirm {
        drive_read_index(attempt.as_mut(), cluster, messages, owner_leader).await;
        assert_eq!(
            attempt.await,
            (Ok((ClientResponse::Stored, Some(prefix.into()))), false)
        );
        assert!(Instant::now() < deadline);
    } else {
        let packet = tokio::select! {
            result = &mut attempt => panic!("completed before issuing confirmation: {result:?}"),
            packet = messages.recv() => packet.unwrap(),
        };
        assert!(!read_context(&packet, owner_leader).is_empty());
        assert_eq!(attempt.await, (Err(ambiguous()), false));
        assert!(Instant::now() >= deadline);
    }
    prefix
}

fn journal_data(replica: &ValueReplica, prefix: PartitionValuePrefix, key: &str) -> [u8; 32] {
    let (digest, rows, retained) = replica
        .journal
        .audit_image(prefix, |key| {
            replica.scope.admits_storage_key(key, prefix.partition)
        })
        .unwrap();
    assert_eq!((rows, retained), (1, 0));
    let meta = replica.journal.load(prefix.partition).unwrap();
    let entry = replica
        .journal
        .read_entry(prefix.partition, key, &meta, Some(prefix))
        .unwrap()
        .unwrap();
    assert_eq!(entry.record.version, prefix.version);
    assert_eq!(entry.record.epoch, prefix.epoch);
    assert_eq!(entry.value(), Some(V2));
    assert_eq!(entry.expires_not_before_ms, None);
    for (version, value) in [(1, V1), (2, V2)] {
        let event = replica
            .journal
            .certified_event(prefix.partition, version, prefix, true)
            .unwrap()
            .flatten()
            .unwrap();
        assert_eq!(
            (event.version, event.key.as_str(), event.removed),
            (version, key, false)
        );
        assert_eq!(event.value.as_deref(), Some(value));
    }
    digest
}

pub(super) async fn drive_read_index<F: Future>(
    mut operation: Pin<&mut F>,
    cluster: &mut RuntimeRaftCluster,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
    owner_leader: bool,
) -> Vec<u8>
where
    F::Output: Debug,
{
    if owner_leader {
        return drive_initial_leader_read(operation, cluster, messages).await;
    }
    let message = tokio::select! {
        early = &mut operation => panic!("operation completed before requesting a fresh quorum: {early:?}"),
        message = messages.recv() => message.expect("Raft probe sender alive"),
    };
    let context = read_context(&message, false);
    cluster.drain_until_idle([message]);
    context
}

async fn assert_fresh_data(
    cluster: &mut RuntimeRaftCluster,
    [owner, backup]: &[Arc<ValueReplica>; 2],
    epoch: ClusterEpoch,
    prefix: PartitionValuePrefix,
    lost: Option<usize>,
    contexts: &mut HashSet<Vec<u8>>,
) {
    let view = cluster.node(3).partition_snapshot().unwrap();
    let placement = owner.placement(&view, prefix.partition).unwrap();
    assert_eq!(placement.primary, owner.local);
    assert_eq!(
        placement.backups.as_slice(),
        std::slice::from_ref(&backup.local)
    );
    assert_eq!(view.epoch, epoch);
    assert!(epoch > prefix.epoch);
    assert!(view.value_promotions.is_empty());
    assert_eq!(view.value_prefixes[&prefix.partition], prefix);
    let request = ReplicaPrefix {
        target: backup.local.clone(),
        epoch,
        partition: prefix.partition,
        required: Some(prefix),
        wave: None,
    };
    let echo = backup.prove_replica(
        &view,
        owner.local.node.as_str(),
        epoch.value(),
        request.clone(),
    );
    if lost == Some(1) {
        assert_eq!(
            echo.unwrap_err().to_string(),
            replica_rejected().to_string()
        );
    } else {
        assert_eq!(echo.unwrap(), request);
    }

    let (transport, mut messages) = record_requests();
    let reader = RaftOwnerReadBackend::new(
        cluster.node(2),
        transport,
        owner.clone(),
        owner.local.clone(),
        D2_PARTITION_COUNT,
        owner.replication,
    );
    let (ns, key) = parts();
    let request = ClientRequest::Get { ns, key };
    let deadline = Instant::now() + Duration::from_millis(500);
    let read = reader.read_at_proven("tenant", &request, deadline, Some(epoch));
    tokio::pin!(read);
    let owner_leader = cluster.leader_id() == Some(2);
    assert!(contexts
        .insert(drive_read_index(read.as_mut(), cluster, &mut messages, owner_leader).await));
    let expected = if lost == Some(0) {
        Err(unavailable())
    } else {
        Ok((
            ClientResponse::Value {
                value: Some(V2.to_vec()),
            },
            prefix.into(),
        ))
    };
    assert_eq!(read.await, expected);
    assert!(Instant::now() < deadline);
}

fn copy_closed_journal(source: &Path, destination: &Path) {
    fs::create_dir(destination).unwrap();
    for entry in fs::read_dir(source).unwrap() {
        let entry = entry.unwrap();
        let target = destination.join(entry.file_name());
        let kind = entry.file_type().unwrap();
        if kind.is_dir() {
            copy_closed_journal(&entry.path(), &target);
        } else {
            assert!(kind.is_file());
            fs::copy(entry.path(), target).unwrap();
        }
    }
}
