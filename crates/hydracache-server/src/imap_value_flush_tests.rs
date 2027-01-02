use super::*;
use crate::imap_value_repair::{bytes_digest, RepairManifest, RepairStep, CHUNK_BYTES};
use hydracache::{ClusterGeneration, PartitionReplicaRepair};
use hydracache_cluster_raft::SledRaftLogStore;
use std::future::{ready, Future};
use std::sync::mpsc;

const WATCHDOG: Duration = Duration::from_secs(5);

fn runtime() -> tokio::runtime::Runtime {
    crate::grid_host::grid_runtime().unwrap()
}

fn while_disk_flush_is_held<T: Send + 'static, D: FnMut() + Send + 'static>(
    runtime: &tokio::runtime::Runtime,
    journal: &ValueJournal,
    mut drive: D,
    after_tick: impl Future<Output = ()> + Send + 'static,
    request: impl Future<Output = T> + Send + 'static,
) -> (T, D) {
    let (events, observed) = mpsc::channel();
    let (release, held) = mpsc::channel();
    let (tick, run_tick) = tokio::sync::oneshot::channel();
    let flush_events = events.clone();
    journal.before_disk_flush(move || {
        flush_events.send("flush_enter").unwrap();
        held.recv_timeout(2 * WATCHDOG).expect("flush release");
        Ok(())
    });
    let tick_events = events.clone();
    let driver = runtime.spawn(async move {
        run_tick.await.unwrap();
        drive();
        tick_events.send("tick_completed").unwrap();
        after_tick.await;
        tick_events.send("raft_ready").unwrap();
        // Keep the fixture alive through the request's response.
        drive
    });
    let request = runtime.spawn(async move {
        let result = request.await;
        events.send("response").unwrap();
        result
    });

    let entered = observed.recv_timeout(WATCHDOG);
    let _ = tick.send(());
    let completed = observed.recv_timeout(WATCHDOG);
    let raft_ready = completed
        .as_ref()
        .ok()
        .map(|_| observed.recv_timeout(WATCHDOG));
    let before_release = observed.try_recv();
    let _ = release.send(());

    assert_eq!(entered, Ok("flush_enter"));
    assert_eq!(completed, Ok("tick_completed"), "Raft tick during flush");
    assert_eq!(raft_ready, Some(Ok("raft_ready")));
    assert_eq!(before_release, Err(mpsc::TryRecvError::Empty));
    assert_eq!(observed.recv_timeout(WATCHDOG), Ok("response"));
    let result = runtime.block_on(request).unwrap();
    let drive = runtime.block_on(driver).unwrap();
    eprintln!("flush_enter -> tick_completed -> flush_release -> response");
    (result, drive)
}

#[test]
fn plan027_7_put_allows_grid_tick_during_disk_flush() {
    let runtime = runtime();
    let (raft, drive) = runtime.block_on(crate::grid_host::value_flush_test_drive());
    let member = raft.members().into_iter().next().unwrap();
    let local = PartitionMember {
        node: member.node_id,
        generation: member.generation,
    };
    let replication = ReplicationConfig::local_first();
    let owner = replica(local.clone(), replication, scope);
    let raft_transport = Arc::new(InMemoryRaftMessageSink::default());
    let read = RaftOwnerReadBackend::new(
        raft.clone(),
        raft_transport.clone(),
        owner.clone(),
        local,
        D2_PARTITION_COUNT,
        replication,
    );
    let backend = Arc::new(ValueBackend {
        raft,
        raft_transport,
        value_transport: None,
        replica: owner.clone(),
        read,
    });
    let dispatcher = ClientSurfaceDispatcher::from_backend(Default::default(), backend).unwrap();
    let (ns, key) = parts();
    let (result, _drive) =
        while_disk_flush_is_held(&runtime, &owner.journal, drive, ready(()), async move {
            dispatcher
                .dispatch_verified_request(
                    &identity(),
                    ClientRequestEnvelope::new(
                        "put",
                        ClientRequest::Put {
                            ns,
                            key,
                            value: b"value".to_vec(),
                            ttl_ms: None,
                            dimensions: Vec::new(),
                        },
                    ),
                )
                .await
                .result
        });
    assert_eq!(result, Ok(ClientResponse::Stored));
}

#[test]
fn plan027_7_journal_can_flush_inside_an_application_local_set() {
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(1)
        .build()
        .unwrap();
    tokio::task::LocalSet::new().block_on(&runtime, async {
        let (partition, key) = scope().locate(b"key".to_vec()).unwrap();
        let journal = ValueJournal::temporary();
        journal.bind_scope("tenant", "namespace", 1).unwrap();
        let mutation = Mutation {
            owner: PartitionMember {
                node: "value-a".into(),
                generation: ClusterGeneration::new(1),
            },
            backups: Vec::new(),
            previous: [0; 32],
            key,
            identity: None,
            record: next_record(partition, ClusterEpoch::new(1), None, Some(b"v".to_vec()))
                .unwrap(),
            expires_not_before_ms: None,
            decision: None,
            outcome_only: false,
        };
        assert_eq!(
            journal.apply(None, mutation, true).unwrap(),
            ApplyResult::Flushed
        );
    });
}

#[derive(Clone, Copy, PartialEq)]
enum Step {
    Delta,
    DuplicateDelta,
    Seal,
}

/// What Raft applies while the recipient waits for its disk.
#[derive(Clone, Copy, PartialEq)]
enum Change {
    Nothing,
    Epoch,
    Certificate,
}

#[test]
fn plan027_7_repair_steps_allow_grid_tick_during_disk_flush() {
    for step in [Step::Delta, Step::DuplicateDelta, Step::Seal] {
        repair_flush(step, Change::Nothing);
    }
}

#[test]
fn plan027_7_epoch_change_during_disk_flush_refuses_ack_and_retry_converges() {
    for step in [Step::Delta, Step::DuplicateDelta, Step::Seal] {
        repair_flush(step, Change::Epoch);
    }
}

#[test]
fn plan027_7_new_certificate_during_seal_flush_refuses_ack_and_retry_converges() {
    repair_flush(Step::Seal, Change::Certificate);
}

type TestRaft = RaftMetadataRuntime<SledRaftLogStore>;

fn send(
    target: &ValueReplica,
    raft: &TestRaft,
    manifest: &RepairManifest,
    step: RepairStep,
) -> CacheResult<RepairReceipt> {
    target.receive_repair(
        raft,
        manifest.plan.owner.node.as_str(),
        manifest.plan.old_epoch.value(),
        RepairRequest {
            manifest: manifest.clone(),
            step,
        },
    )
}

fn stage(target: &ValueReplica, raft: &TestRaft, manifest: &RepairManifest, image: &[u8]) {
    assert_eq!(
        send(target, raft, manifest, RepairStep::Status)
            .unwrap()
            .next,
        0
    );
    for (index, bytes) in image.chunks(CHUNK_BYTES).enumerate() {
        send(
            target,
            raft,
            manifest,
            RepairStep::Chunk {
                index: index as u32,
                digest: bytes_digest(bytes),
                bytes: bytes.to_vec(),
            },
        )
        .unwrap();
    }
    let receipt = send(target, raft, manifest, RepairStep::Install).unwrap();
    assert!(receipt.installed);
    assert_eq!(receipt.applied, manifest.plan.required);
}

fn repair_plan(
    snapshot: &RaftPartitionSnapshot,
    replication: ReplicationConfig,
    partition: PartitionId,
    image: &[u8],
) -> PartitionReplicaRepair {
    let placement =
        PartitionTopology::from_snapshot(snapshot.clone(), D2_PARTITION_COUNT, replication)
            .unwrap()
            .placement(partition)
            .unwrap();
    let target = snapshot
        .members
        .iter()
        .find(|member| {
            member.node_id != placement.primary.node && member.node_id != placement.backups[0].node
        })
        .unwrap();
    PartitionReplicaRepair {
        partition,
        old_epoch: snapshot.epoch,
        new_epoch: ClusterEpoch::new(snapshot.epoch.value() + 1),
        owner: placement.primary,
        replaced: placement.backups[0].clone(),
        target: PartitionMember {
            node: target.node_id.clone(),
            generation: target.generation,
        },
        required: snapshot.value_prefixes.get(&partition).copied(),
        snapshot_digest: bytes_digest(image),
        prior_backups: Some(placement.backups),
        wave: None,
    }
}

fn repair_flush(cut: Step, change: Change) {
    let runtime = runtime();
    let (raft, drive) = runtime.block_on(crate::grid_host::value_flush_test_drive());
    runtime.block_on(async {
        for node in ["value-b", "value-c"] {
            raft.join_member(ClusterCandidate::member(node))
                .await
                .unwrap();
        }
    });
    let snapshot = raft.partition_snapshot().unwrap();
    let replication = ReplicationConfig {
        replication_factor: 2,
        sync_backups: 1,
        ..ReplicationConfig::local_first()
    };
    let (partition, key) = scope().locate(b"key".to_vec()).unwrap();
    let source = ValueJournal::temporary();
    let image = source.export_image(partition, None).unwrap();
    let plan = repair_plan(&snapshot, replication, partition, &image);
    let directory = tempfile::tempdir().unwrap();
    let reopen = || {
        Arc::new(
            ValueReplica::open(directory.path(), plan.target.clone(), scope(), replication)
                .unwrap(),
        )
    };
    let target = reopen();
    let manifest = RepairManifest {
        plan: plan.clone(),
        scope: target.repair_scope(),
        image_len: image.len(),
    };
    stage(&target, &raft, &manifest, &image);

    let next = |prior: Option<PartitionValuePrefix>, value: &[u8]| Mutation {
        owner: plan.owner.clone(),
        backups: vec![plan.replaced.clone()],
        previous: prior.map_or([0; 32], |prefix| prefix.digest),
        key: key.clone(),
        identity: None,
        record: next_record(partition, snapshot.epoch, prior, Some(value.to_vec())).unwrap(),
        expires_not_before_ms: None,
        decision: None,
        outcome_only: false,
    };
    let mutation = next(None, b"delta");
    let certificate = mutation.certificate();
    let later = next(Some(certificate), b"later");
    let later_certificate = later.certificate();
    assert_eq!(
        source.apply(None, mutation.clone(), false).unwrap(),
        ApplyResult::Flushed
    );
    raft.propose_value_prefix(certificate).unwrap();
    assert_eq!(
        raft.partition_snapshot().unwrap().value_prefixes[&partition],
        certificate
    );
    let delta = RepairStep::Delta {
        mutation: Box::new(mutation),
    };
    let seal = RepairStep::Seal {
        prefix: Some(certificate),
    };
    if cut != Step::Delta {
        assert_eq!(
            send(&target, &raft, &manifest, delta.clone())
                .unwrap()
                .applied,
            Some(certificate)
        );
    }
    let step = if cut == Step::Seal {
        seal.clone()
    } else {
        delta
    };

    // A failed flush gives no answer. The retry must wait for the disk again.
    if cut == Step::DuplicateDelta && change == Change::Nothing {
        let fail = || Err(CacheError::Backend("injected flush failure".into()));
        target.journal.before_disk_flush(fail);
        let failed = send(&target, &raft, &manifest, step.clone()).unwrap_err();
        assert!(failed.to_string().contains("injected flush failure"));
        target.journal.before_disk_flush(fail);
        let retried = send(&target, &raft, &manifest, step.clone()).unwrap_err();
        assert!(retried.to_string().contains("injected flush failure"));
    }

    let advance = (change == Change::Epoch).then(|| {
        let next_partition = PartitionId::new((partition.value() + 1) % D2_PARTITION_COUNT.get());
        let image = source.export_image(next_partition, None).unwrap();
        repair_plan(&snapshot, replication, next_partition, &image)
    });
    let (request_target, request_raft, request_manifest, request_step) =
        (target.clone(), raft.clone(), manifest.clone(), step.clone());
    let (check_target, check_raft, check_manifest) =
        (target.clone(), raft.clone(), manifest.clone());
    let check_key = key.clone();
    let (result, _drive) = while_disk_flush_is_held(
        &runtime,
        &target.journal,
        drive,
        async move {
            // Both local locks must still fence concurrent work during flush.
            assert!(check_target.repair_receiver.try_lock().is_err());
            assert!(check_target
                .lane(partition)
                .unwrap()
                .storage
                .try_lock()
                .is_err());
            let meta = check_target.journal.load(partition).unwrap();
            assert!(check_target
                .journal
                .read_entry(partition, &check_key, &meta, None)
                .unwrap()
                .is_none());
            if change == Change::Certificate {
                check_raft.propose_value_prefix(later_certificate).unwrap();
            }
            if let Some(plan) = advance {
                let new_epoch = plan.new_epoch;
                check_raft.propose_value_repair(plan).unwrap();
                let after = check_raft.partition_snapshot().unwrap();
                assert_eq!(after.epoch, new_epoch);
                assert_eq!(after.value_prefixes[&partition], certificate);
                eprintln!(
                    "epoch={} -> {}, certificate={certificate:?}",
                    check_manifest.plan.old_epoch.value(),
                    new_epoch.value()
                );
            }
        },
        async move {
            send(
                &request_target,
                &request_raft,
                &request_manifest,
                request_step,
            )
        },
    );
    let expected = source.export_image(partition, Some(certificate)).unwrap();
    let Err(refused) = result else {
        assert!(change == Change::Nothing);
        let ack = result.unwrap();
        assert_eq!(ack.manifest, manifest);
        assert_eq!(ack.applied, Some(certificate));
        drop(target);
        assert_eq!(
            reopen()
                .journal
                .export_image(partition, Some(certificate))
                .unwrap(),
            expected
        );
        return;
    };
    let reason = match change {
        Change::Nothing => panic!("{refused}"),
        Change::Epoch => "no matching applied cut",
        Change::Certificate => "final Raft certificate",
    };
    assert!(refused.to_string().contains(reason), "{refused}");
    assert!(send(&target, &raft, &manifest, step.clone()).is_err());

    // The refused step is already durable. A restart must neither lose it nor
    // turn it into an answer for the old cut.
    drop(target);
    let target = reopen();
    assert_eq!(
        target
            .journal
            .export_image(partition, Some(certificate))
            .unwrap(),
        expected
    );
    assert!(send(&target, &raft, &manifest, step).is_err());

    let (manifest, last, expected) = if change == Change::Epoch {
        let updated = RepairManifest {
            plan: repair_plan(
                &raft.partition_snapshot().unwrap(),
                replication,
                partition,
                &expected,
            ),
            image_len: expected.len(),
            ..manifest
        };
        assert_eq!(updated.plan.target, plan.target);
        stage(&target, &raft, &updated, &expected);
        (updated, certificate, expected)
    } else {
        assert_eq!(
            source
                .apply(Some(certificate), later.clone(), false)
                .unwrap(),
            ApplyResult::Flushed
        );
        let delta = RepairStep::Delta {
            mutation: Box::new(later),
        };
        send(&target, &raft, &manifest, delta).unwrap();
        let expected = source
            .export_image(partition, Some(later_certificate))
            .unwrap();
        (manifest, later_certificate, expected)
    };
    let seal = RepairStep::Seal { prefix: Some(last) };
    assert_eq!(
        send(&target, &raft, &manifest, seal).unwrap().applied,
        Some(last)
    );
    drop(target);
    assert_eq!(
        reopen()
            .journal
            .export_image(partition, Some(last))
            .unwrap(),
        expected
    );
}
