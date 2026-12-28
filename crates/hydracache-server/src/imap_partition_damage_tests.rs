//! PLAN-024 A: a damaged store must be visible and must stay local.
use std::collections::BTreeMap;

use super::*;
use crate::imap_ops::IMapReadinessReason as Reason;
use hydracache::{PrimaryRebalanceCommand, PrimaryRebalanceWave, PrimaryTransferTask};

/// The owner is gone, so no peer answers.
struct Silent;

#[async_trait::async_trait]
impl ReplicaTransport for Silent {
    async fn apply(&self, _: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        Err(transport_unavailable())
    }
    async fn probe(&self, _: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        Err(transport_unavailable())
    }
}

struct Survivor {
    raft: Arc<RaftMetadataRuntime>,
    sink: Arc<dyn RaftMessageSink>,
    owner: PartitionMember,
    replica: Arc<ValueReplica>,
    partitions: Vec<PartitionId>,
    dir: tempfile::TempDir,
}

fn compatible(view: &RaftPartitionSnapshot) -> Arc<IMapOps> {
    let ops = Arc::new(IMapOps::new(Default::default()));
    let members = view.members.iter().map(|member| PartitionMember {
        node: member.node_id.clone(),
        generation: member.generation,
    });
    ops.record_compatible(view, members.collect());
    ops
}

impl Survivor {
    /// `count` certified partitions share one owner and one backup. The local
    /// store belongs to the backup.
    async fn new(count: usize) -> Self {
        Self::with_role(count, false).await
    }

    async fn with_role(count: usize, as_owner: bool) -> Self {
        let dir = tempfile::tempdir().unwrap();
        let raft = Arc::new(RaftMetadataRuntime::single_node("plan024", 1).unwrap());
        for node in ["a", "b", "c"] {
            raft.join_member(ClusterCandidate::member(node))
                .await
                .unwrap();
        }
        let replication = ReplicationConfig {
            replication_factor: 2,
            sync_backups: 1,
            ..ReplicationConfig::local_first()
        };
        let topology = PartitionTopology::from_snapshot(
            raft.partition_snapshot().unwrap(),
            D2_PARTITION_COUNT,
            replication,
        )
        .unwrap();
        // The owner's partition holds the key that the client fixture uses.
        let client_key = scope().locate(b"key".to_vec()).unwrap();
        let first = if as_owner {
            topology.placement(client_key.0).unwrap()
        } else {
            topology.placement(PartitionId::new(0)).unwrap()
        };
        let (owner, backup) = (first.primary, first.backups[0].clone());
        let view = raft.partition_snapshot().unwrap();
        let local = if as_owner { &owner } else { &backup };
        let replica = ValueReplica::open(
            &dir.path().join("values"),
            local.clone(),
            scope(),
            replication,
        )
        .unwrap()
        .with_operations(Some(compatible(&view)));
        let mut keys = BTreeMap::new();
        if as_owner {
            keys.insert(client_key.0, client_key.1);
        }
        for index in 0..if as_owner { 0 } else { 20_000 } {
            let (partition, key) = scope().locate(format!("k{index}").into_bytes()).unwrap();
            let place = topology.placement(partition).unwrap();
            if place.primary == owner && place.backups == [backup.clone()] {
                keys.entry(partition).or_insert(key);
            }
        }
        assert!(keys.len() >= count);
        let mut partitions = Vec::new();
        for (partition, key) in keys.into_iter().take(count) {
            let mutation = Mutation {
                owner: owner.clone(),
                backups: vec![backup.clone()],
                previous: [0; 32],
                key,
                identity: None,
                record: next_record(partition, view.epoch, None, Some(b"v".to_vec())).unwrap(),
                expires_not_before_ms: None,
                decision: None,
                outcome_only: false,
            };
            let certificate = mutation.certificate();
            let InstallResult::Pending(pending) =
                replica.journal.install(None, mutation, false).unwrap()
            else {
                panic!("first image was not installed");
            };
            pending.flush().unwrap();
            raft.propose_value_prefix(certificate).unwrap();
            partitions.push(partition);
        }
        Self {
            raft,
            sink: Arc::new(InMemoryRaftMessageSink::default()),
            owner,
            replica: Arc::new(replica),
            partitions,
            dir,
        }
    }

    /// Close the store and open the same directory again.
    fn reopen(self) -> Self {
        let Self { replica, dir, .. } = self;
        let (local, replication) = (replica.local.clone(), replica.replication);
        assert_eq!(Arc::strong_count(&replica), 1);
        drop(replica);
        let path = dir.path().join("values");
        let replica = ValueReplica::open(&path, local, scope(), replication)
            .unwrap()
            .with_operations(Some(compatible(&self.raft.partition_snapshot().unwrap())));
        Self {
            replica: Arc::new(replica),
            dir,
            raft: self.raft,
            sink: self.sink,
            owner: self.owner,
            partitions: self.partitions,
        }
    }

    fn view(&self) -> RaftPartitionSnapshot {
        self.raft.partition_snapshot().unwrap()
    }

    /// Publish one health sample and read it back as a readiness probe does.
    fn evidence(&self, owner_alive: bool) -> crate::imap_ops::IMapEvidence {
        let view = self.view();
        let epoch = view.epoch;
        let reachable = view
            .members
            .iter()
            .map(|member| member.node_id.clone())
            .filter(|node| owner_alive || *node != self.owner.node)
            .collect();
        let ops = self.replica.operations.as_ref().unwrap();
        ops.publish(self.replica.operational_observation(view, &reachable));
        ops.evidence(Some((epoch, true)))
    }

    /// Readiness while the owner is down.
    fn reason(&self) -> Reason {
        self.evidence(false).readiness.reason
    }

    /// Readiness while every member is up.
    fn healthy_cluster_reason(&self) -> Reason {
        let readiness = self.evidence(true).readiness;
        assert_eq!(readiness.ready, readiness.reason == Reason::Ready);
        readiness.reason
    }

    /// Serve clients through this owner and a live backup.
    fn client(&self, backup: &Arc<ValueReplica>) -> Fixture {
        Fixture::assemble(
            self.raft.clone(),
            self.replica.clone(),
            vec![backup.clone()],
            self.partitions[0],
            Arc::new(ManualClock::default()),
        )
    }

    fn damage(&self, partition: PartitionId) {
        self.replica
            .journal
            .damage_for_test(Some(partition), b"damaged");
        assert!(self.replica.journal.load(partition).is_err());
    }

    /// One watcher pass after the owner has been declared failed.
    async fn recover(&self) -> CacheResult<()> {
        let health = RebalanceHealth {
            failed: std::iter::once(self.owner.node.clone()).collect(),
            ..Default::default()
        };
        self.replica
            .recover_failed_primaries(
                &self.raft,
                &self.sink,
                &Silent,
                &mut BackupObservations::default(),
                health,
            )
            .await
    }

    async fn drive(&self) -> CacheResult<()> {
        self.replica
            .drive_primary_wave(&self.raft, &self.sink, &Silent)
            .await
    }

    fn wave(&self) -> Option<PrimaryRebalanceWave> {
        self.view().primary_rebalance
    }

    /// Finish the open wave, then name the partitions that it moved.
    async fn finish(&self) -> Vec<PartitionId> {
        while self.wave().unwrap().head().is_some() {
            let completed = self.wave().unwrap().completed;
            self.drive().await.unwrap();
            assert_eq!(self.wave().unwrap().completed, completed + 1);
        }
        let wave = self.wave().unwrap();
        wave.tasks.iter().map(|task| task.partition).collect()
    }

    async fn cancel(&self) {
        let id = self.wave().unwrap().id;
        let wave = self
            .replica
            .cancel_primary_wave(&self.raft, &self.sink, id)
            .await
            .unwrap();
        assert!(wave.cancelled);
    }

    fn primary(&self, partition: PartitionId) -> PartitionMember {
        let place = self.replica.placement(&self.view(), partition);
        place.unwrap().primary
    }

    fn plan026_start(&self) -> PrimaryRebalanceWave {
        let id = ClusterEpoch::new(self.view().epoch.value() + 1);
        self.raft
            .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
                id,
                scope: self.replica.repair_scope(),
                sync_backups: 1,
                tasks: vec![PrimaryTransferTask {
                    partition: self.partitions[0],
                    source: self.owner.clone(),
                    target: self.replica.local.clone(),
                    recovery: false,
                }],
            })
            .unwrap();
        let wave = self.wave().unwrap();
        assert_eq!(wave.id, id);
        wave
    }
}

#[tokio::test]
async fn plan024_a1_unreadable_transfer_is_not_ready() {
    let mut node = Survivor::with_role(1, true).await;
    assert_eq!(node.healthy_cluster_reason(), Reason::Ready);

    let partition = node.partitions[0];
    let view = node.view();
    let certified = view.value_prefixes[&partition];
    let place = node.replica.placement(&view, partition).unwrap();
    let member = |id: &hydracache::ClusterNodeId| {
        let found = view.members.iter().find(|m| &m.node_id == id).unwrap();
        PartitionMember {
            node: found.node_id.clone(),
            generation: found.generation,
        }
    };
    let spare = view
        .members
        .iter()
        .map(|m| &m.node_id)
        .find(|id| **id != place.primary.node && **id != place.backups[0].node)
        .unwrap();
    let manifest = node
        .replica
        .journal
        .capture_source_image(
            hydracache::PartitionReplicaRepair {
                partition,
                old_epoch: view.epoch,
                new_epoch: ClusterEpoch::new(view.epoch.value() + 1),
                owner: place.primary.clone(),
                replaced: place.backups[0].clone(),
                target: member(spare),
                required: Some(certified),
                snapshot_digest: [0; 32],
                prior_backups: Some(place.backups.clone()),
                wave: None,
            },
            node.replica.repair_scope(),
            |key| node.replica.scope.admits_storage_key(key, partition),
        )
        .unwrap();
    assert_eq!(node.healthy_cluster_reason(), Reason::TransferIncomplete);
    let record = node.replica.journal.captured_record_for_test();

    // The backup holds the same certified image as the owner.
    let backup = replica(place.backups[0].clone(), node.replica.replication, scope);
    let image = Mutation {
        owner: place.primary.clone(),
        backups: place.backups.clone(),
        previous: [0; 32],
        key: scope().locate(b"key".to_vec()).unwrap().1,
        identity: None,
        record: next_record(partition, view.epoch, None, Some(b"v".to_vec())).unwrap(),
        expires_not_before_ms: None,
        decision: None,
        outcome_only: false,
    };
    assert_eq!(image.certificate(), certified);
    backup.journal.apply(None, image, false).unwrap();

    for bytes in [b"".as_slice(), b"{", b"null", b"damaged"] {
        node.replica.journal.damage_for_test(None, bytes);
        for restarted in [false, true] {
            if restarted {
                node = node.reopen();
            }
            assert!(node.replica.journal.captured_transfer().is_err());
            let evidence = node.evidence(true);
            assert!(!evidence.readiness.ready);
            assert_eq!(evidence.readiness.reason, Reason::StoreRecoveryIncomplete);

            // The certified value is still served. A client write is refused
            // and changes neither the journal nor the certificate.
            let client = node.client(&backup);
            let journal = &node.replica.journal;
            let before = journal.plan007_image();
            assert_eq!(client.get().await.unwrap(), served(b"v"));
            assert!(client.put(b"w", "refused").await.is_err());
            assert_eq!(client.get().await.unwrap(), served(b"v"));
            assert_eq!(journal.plan007_image(), before);
            assert_eq!(node.view().value_prefixes[&partition], certified);
            drop(client);

            let health = RebalanceHealth {
                failed: std::iter::once(place.backups[0].node.clone()).collect(),
                ..Default::default()
            };
            let drained = Default::default();
            let request = RebalanceRequest {
                partitions: &[],
                drained: &drained,
                health: &health,
            };
            let pass = node
                .replica
                .rebalance_backups(&node.raft, &node.sink, &Silent, request)
                .await;
            assert!(pass.is_err());
            assert_eq!(node.view().epoch, view.epoch);
        }
    }

    node.replica.journal.damage_for_test(None, &record);
    assert_eq!(node.healthy_cluster_reason(), Reason::TransferIncomplete);
    // The same write succeeds while the transfer is active and readable.
    let client = node.client(&backup);
    let reply = client.put(b"w", "refused").await.unwrap();
    assert_eq!(reply, ClientResponse::Stored);
    assert_eq!(client.get().await.unwrap(), served(b"w"));

    node.replica.journal.finish_capture(&manifest).unwrap();
    assert_eq!(node.healthy_cluster_reason(), Reason::Ready);
}

fn served(value: &[u8]) -> ClientResponse {
    ClientResponse::Value {
        value: Some(value.to_vec()),
    }
}

/// A restart finds the marker of an unfinished install in one partition.
#[tokio::test]
async fn plan024_a2_unfinished_install_stays_local() {
    let node = Survivor::new(2).await;
    let (p, q) = (node.partitions[0], node.partitions[1]);
    node.replica.journal.mark_installing_for_test(p);
    let node = node.reopen();
    assert!(node.recover().await.is_err());
    assert_eq!(node.finish().await, [q]);
    assert_eq!(node.primary(p), node.owner);
}

#[tokio::test]
async fn plan024_a2_bad_partition_before_healthy_one() {
    bad_partition_stays_local(0).await;
}

#[tokio::test]
async fn plan024_a2_bad_partition_after_healthy_one() {
    bad_partition_stays_local(1).await;
}

async fn bad_partition_stays_local(bad: usize) {
    let node = Survivor::new(2).await;
    let (p, q) = (node.partitions[bad], node.partitions[1 - bad]);
    node.damage(p);
    let node = node.reopen();
    let evidence = node.evidence(false);
    assert_eq!(evidence.readiness.reason, Reason::StoreRecoveryIncomplete);
    let row = &evidence.observation.rows[p.value() as usize];
    assert_eq!(row.state, crate::imap_ops::PartitionState::CatchingUp);

    // The watcher still reports the damage after it opens the wave.
    assert!(node.recover().await.is_err());
    assert_eq!(node.finish().await, [q]);
    assert_eq!(node.primary(q), node.replica.local);
    for _ in 0..2 {
        let epoch = node.view().epoch;
        assert!(node.recover().await.is_err());
        assert_eq!(node.view().epoch, epoch);
    }
    assert_eq!(node.primary(p), node.owner);
    assert_eq!(node.reason(), Reason::StoreRecoveryIncomplete);
}

/// A failed device read is not damage of one partition. The neighbour can
/// still be answered from memory, so the whole pass has to stop.
#[tokio::test]
async fn plan024_a2_failed_store_read_promotes_nothing() {
    for bad in 0..2 {
        let node = Survivor::new(2).await;
        let journal = &node.replica.journal;
        journal.fail_reads_for_test(Some(node.partitions[bad]));
        assert!(journal.load(node.partitions[1 - bad]).is_ok());
        let epoch = node.view().epoch;
        assert!(node.recover().await.is_err());
        assert_eq!((node.view().epoch, node.wave()), (epoch, None));
        assert_eq!(node.reason(), Reason::StoreRecoveryIncomplete);

        journal.fail_reads_for_test(None);
        node.recover().await.unwrap();
        assert_eq!(node.finish().await, node.partitions);
    }
}

#[tokio::test]
async fn plan024_a2_bad_partitions_do_not_use_wave_slots() {
    const MAX: usize = PrimaryRebalanceWave::MAX_TASKS;
    let node = Survivor::new(MAX + 4).await;
    let (bad, healthy) = node.partitions.split_at(3);
    bad.iter().for_each(|partition| node.damage(*partition));

    let mut moved = Vec::new();
    for size in [MAX, 1] {
        assert!(node.recover().await.is_err());
        let wave = node.finish().await;
        assert_eq!(wave.len(), size);
        moved.extend(wave);
    }
    assert_eq!(moved, healthy);
    assert!(bad.iter().all(|p| node.primary(*p) == node.owner));
}

#[tokio::test]
async fn plan024_a2_all_partitions_damaged_promotes_nothing() {
    let node = Survivor::new(3).await;
    node.partitions.iter().for_each(|p| node.damage(*p));
    let epoch = node.view().epoch;
    assert!(node.recover().await.is_err());
    assert_eq!((node.view().epoch, node.wave()), (epoch, None));
}

/// Damage after `Start`: the head is not skipped without a Raft decision.
#[tokio::test]
async fn plan024_a2_damaged_wave_head_waits_for_cancel() {
    for bad in 0..2 {
        let node = Survivor::new(2).await;
        let (p, q) = (node.partitions[bad], node.partitions[1 - bad]);
        node.recover().await.unwrap();
        assert_eq!(node.wave().unwrap().tasks.len(), 2);
        node.damage(p);

        for _ in 0..bad {
            node.drive().await.unwrap();
        }
        let epoch = node.view().epoch;
        for _ in 0..2 {
            assert!(node.drive().await.is_err());
            node.recover().await.unwrap();
        }
        let wave = node.wave().unwrap();
        assert_eq!((wave.completed, wave.cancelled), (bad, false));
        assert_eq!(wave.head().unwrap().partition, p);
        assert_eq!(node.view().epoch, epoch);
        assert_eq!(node.reason(), Reason::StoreRecoveryIncomplete);

        node.cancel().await;
        assert!(node.recover().await.is_err());
        if bad == 0 {
            assert_eq!(node.finish().await, [q]);
        }
        assert_eq!(node.primary(q), node.replica.local);
        assert_eq!(node.primary(p), node.owner);
    }
}

/// The source of a planned move dies after `Start`. Its wave holds back every
/// recovery until an operator cancels it.
#[tokio::test]
async fn plan024_a2_dead_drain_source_waits_for_cancel() {
    let node = Survivor::new(2).await;
    let view = node.view();
    node.raft
        .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
            id: ClusterEpoch::new(view.epoch.value() + 1),
            scope: node.replica.repair_scope(),
            sync_backups: 1,
            tasks: vec![PrimaryTransferTask {
                partition: node.partitions[0],
                source: node.owner.clone(),
                target: node.replica.local.clone(),
                recovery: false,
            }],
        })
        .unwrap();
    let epoch = node.view().epoch;
    for _ in 0..3 {
        node.recover().await.unwrap();
        node.drive().await.unwrap();
    }
    assert_eq!(node.view().epoch, epoch);
    assert_eq!(node.wave().unwrap().completed, 0);
    assert_eq!(node.reason(), Reason::RequiredBackupUnavailable);

    node.cancel().await;
    node.recover().await.unwrap();
    assert_eq!(node.finish().await, node.partitions);
    // The failed owner is now the backup, so its replacement is still due.
    assert_eq!(node.reason(), Reason::RequiredBackupUnavailable);
}

#[tokio::test(start_paused = true)]
async fn plan026_dead_source_before_seed_recovers() {
    plan026_dead_source(false).await;
}

#[tokio::test(start_paused = true)]
async fn plan026_dead_source_after_seed_recovers() {
    plan026_dead_source(true).await;
}

async fn plan026_dead_source(activate_seed: bool) {
    use crate::imap_value_repair::{bytes_digest, RepairManifest, RepairStep, CHUNK_BYTES};
    use hydracache::PartitionReplicaRepair;

    let node = Survivor::new(1).await;
    let view = node.view();
    let partition = node.partitions[0];
    let original = node.replica.local.clone();
    let spare = view
        .members
        .iter()
        .find(|m| m.node_id != node.owner.node && m.node_id != original.node)
        .unwrap();
    let target = PartitionMember {
        node: spare.node_id.clone(),
        generation: spare.generation,
    };
    let id = ClusterEpoch::new(view.epoch.value() + 1);
    let repair_scope = node.replica.repair_scope();
    node.raft
        .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
            id,
            scope: repair_scope,
            sync_backups: 1,
            tasks: vec![PrimaryTransferTask {
                partition,
                source: node.owner.clone(),
                target: target.clone(),
                recovery: false,
            }],
        })
        .unwrap();
    let required = view.value_prefixes[&partition];
    let new_backup = ValueReplica::open(
        &node.dir.path().join("seed"),
        target.clone(),
        scope(),
        node.replica.replication,
    )
    .unwrap()
    .with_operations(Some(compatible(&node.view())));
    let backup = if activate_seed {
        let epoch = node.view().epoch;
        let image = node
            .replica
            .journal
            .export_image(partition, Some(required))
            .unwrap();
        let manifest = RepairManifest {
            plan: PartitionReplicaRepair {
                partition,
                old_epoch: epoch,
                new_epoch: ClusterEpoch::new(epoch.value() + 1),
                owner: node.owner.clone(),
                replaced: original.clone(),
                target: target.clone(),
                required: Some(required),
                snapshot_digest: bytes_digest(&image),
                prior_backups: Some(vec![original.clone()]),
                wave: Some(id),
            },
            scope: repair_scope,
            image_len: image.len(),
        };
        let send = |step| {
            new_backup
                .receive_repair(
                    &node.raft,
                    node.owner.node.as_str(),
                    epoch.value(),
                    RepairRequest {
                        manifest: manifest.clone(),
                        step,
                    },
                )
                .unwrap()
        };
        send(RepairStep::Status);
        for (index, data) in image.chunks(CHUNK_BYTES).enumerate() {
            send(RepairStep::Chunk {
                index: index as u32,
                digest: bytes_digest(data),
                bytes: data.to_vec(),
            });
        }
        send(RepairStep::Install);
        node.raft.propose_value_repair(manifest.plan).unwrap();
        &new_backup
    } else {
        node.replica.as_ref()
    };
    let before = node.view();
    assert_eq!(
        backup.placement(&before, partition).unwrap().backups,
        std::slice::from_ref(&backup.local)
    );
    let mut samples = BackupObservations::default();
    let activity = OrphanSourceActivity::default();
    let mut observation = OrphanObservation::default();
    let mut tick = async || {
        if backup
            .try_cancel_orphan_primary(
                &node.raft,
                &node.sink,
                &activity,
                &mut observation,
                |source| (*source == node.owner).then_some(PLAN026_DEAD),
                || false,
            )
            .await
        {
            return;
        }
        backup
            .recover_failed_primaries(
                &node.raft,
                &node.sink,
                &Silent,
                &mut samples,
                RebalanceHealth {
                    failed: [node.owner.node.clone()].into(),
                    ..Default::default()
                },
            )
            .await
            .unwrap();
    };

    tick().await;
    tokio::time::advance(Duration::from_secs(30) - Duration::from_millis(1)).await;
    tick().await;
    assert_eq!(node.wave(), before.primary_rebalance);
    tokio::time::advance(Duration::from_millis(1)).await;
    tick().await;
    let cancelled = node.wave().unwrap();
    assert!(
        cancelled.cancelled,
        "active planned head still blocks automatic recovery (seed activated: {activate_seed})"
    );
    assert_eq!((cancelled.id, cancelled.completed), (id, 0));
    assert_eq!(node.view().epoch.value(), before.epoch.value() + 1);
    assert_eq!(node.view().value_repairs, before.value_repairs);
    assert_eq!(node.view().value_prefixes[&partition], required);
    tick().await;
    let recovery = node.wave().unwrap();
    assert_eq!(recovery.tasks.len(), 1);
    let head = recovery.head().unwrap();
    assert!(head.recovery);
    assert_eq!(head.target, backup.local);
    backup
        .drive_primary_wave(&node.raft, &node.sink, &Silent)
        .await
        .unwrap();
    assert_eq!(node.primary(partition), backup.local);
    assert_eq!(node.view().value_prefixes[&partition], required);
}

#[tokio::test(start_paused = true)]
async fn plan026_suspect_or_missing_evidence_waits() {
    let node = Survivor::new(1).await;
    let wave = node.plan026_start();
    let activity = OrphanSourceActivity::default();
    let mut observation = OrphanObservation::default();
    for _ in 0..3 {
        assert!(
            !node
                .replica
                .try_cancel_orphan_primary(
                    &node.raft,
                    &node.sink,
                    &activity,
                    &mut observation,
                    |_| None,
                    || false
                )
                .await
        );
        tokio::time::advance(Duration::from_secs(30)).await;
    }
    assert_eq!(node.wave().unwrap(), wave);
    let view = node.view();
    assert!(node.replica.orphan_head(&view).is_some());
    let mut ineligible = view.clone();
    ineligible.primary_rebalance.as_mut().unwrap().tasks[0].recovery = true;
    assert!(node.replica.orphan_head(&ineligible).is_none());
    ineligible = view.clone();
    ineligible.commit_index += 1;
    assert!(node.replica.orphan_head(&ineligible).is_none());
    ineligible = view.clone();
    ineligible
        .members
        .iter_mut()
        .find(|m| m.node_id == node.owner.node)
        .unwrap()
        .generation = hydracache::ClusterGeneration::new(123);
    assert!(node.replica.orphan_head(&ineligible).is_none());
    // Even when the new generation is proven compatible, an unpinned old
    // assignment cannot be reconstructed from current rendezvous placement.
    let replaced_source = ValueReplica::with_journal(
        ValueJournal::temporary(),
        node.replica.local.clone(),
        scope(),
        node.replica.replication,
    )
    .unwrap()
    .with_operations(Some(compatible(&ineligible)));
    assert!(replaced_source.roster_compatible(&ineligible));
    assert!(replaced_source.orphan_head(&ineligible).is_none());

    let incompatible = ValueReplica::with_journal(
        ValueJournal::temporary(),
        node.replica.local.clone(),
        scope(),
        node.replica.replication,
    )
    .unwrap()
    .with_operations(Some(Arc::new(IMapOps::new(Default::default()))));
    assert!(incompatible.orphan_head(&view).is_none());
    let rf3 = ValueReplica::with_journal(
        ValueJournal::temporary(),
        node.replica.local.clone(),
        scope(),
        ReplicationConfig {
            replication_factor: 3,
            sync_backups: 2,
            ..node.replica.replication
        },
    )
    .unwrap()
    .with_operations(Some(compatible(&view)));
    assert!(rf3.orphan_head(&view).is_none());
    node.replica.operations.as_ref().unwrap().begin_drain();
    assert!(node.replica.orphan_head(&view).is_none());
}

#[tokio::test(start_paused = true)]
async fn plan026_gossip_progress_between_ticks_resets_observation() {
    let node = Survivor::new(1).await;
    let wave = node.plan026_start();
    let activity = OrphanSourceActivity::default();
    let mut observation = OrphanObservation::default();
    let death = std::cell::Cell::new(PLAN026_DEAD);
    let mut tick = async || {
        node.replica
            .try_cancel_orphan_primary(
                &node.raft,
                &node.sink,
                &activity,
                &mut observation,
                |_| Some(death.get()),
                || false,
            )
            .await
    };
    assert!(!tick().await);
    // Both samples say Dead, but a heartbeat arrived in between.
    tokio::time::advance(Duration::from_secs(30)).await;
    death.set(hydracache_cluster_chitchat::GenerationDeath {
        heartbeat: PLAN026_DEAD.heartbeat + 1,
        newest_heartbeat: PLAN026_DEAD.newest_heartbeat + 1,
        ..PLAN026_DEAD
    });
    assert!(!tick().await);
    assert_eq!(node.wave().unwrap(), wave);
    tokio::time::advance(Duration::from_secs(30)).await;
    assert!(tick().await);
    assert!(node.wave().unwrap().cancelled);
}

#[tokio::test(start_paused = true)]
async fn plan026_recovery_requires_each_certified_prefix() {
    let node = Survivor::new(2).await;
    let wave = node.plan026_start();
    node.damage(node.partitions[0]);
    let activity = OrphanSourceActivity::default();
    let mut observation = OrphanObservation::default();
    let mut tick = async || {
        node.replica
            .try_cancel_orphan_primary(
                &node.raft,
                &node.sink,
                &activity,
                &mut observation,
                |_| Some(PLAN026_DEAD),
                || false,
            )
            .await
    };
    assert!(!tick().await);
    tokio::time::advance(Duration::from_secs(30)).await;
    assert!(tick().await);
    let result = node.wave().unwrap();
    assert_eq!(
        (result.id, result.cancelled, result.completed),
        (wave.id, true, 0)
    );
    let result = node.recover().await;
    let recovery = node.wave().unwrap();
    assert_eq!(
        recovery
            .tasks
            .iter()
            .map(|task| task.partition)
            .collect::<Vec<_>>(),
        [node.partitions[1]],
        "recovery must exclude a copy without its certified prefix",
    );
    assert!(result.is_err());
    assert_eq!(node.finish().await, [node.partitions[1]]);
    assert_eq!(node.primary(node.partitions[0]), node.owner);
    assert_eq!(node.reason(), Reason::StoreRecoveryIncomplete);
}
