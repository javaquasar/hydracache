//! In-process Raft fixture shared by direct PUT tests.
use super::*;
use crate::imap_owner_read::initial_put_read_index_tests::record_requests;
use hydracache::{PartitionPromotion, PrimaryRebalanceCommand, PrimaryTransferTask};
use hydracache_cluster_raft::InMemoryRaftLogStore;
use hydracache_cluster_testkit::RuntimeRaftCluster;
use tokio::sync::mpsc::UnboundedReceiver;

#[cfg(feature = "od7-read-trace")]
pub(super) fn m3_voters() -> [u64; 3] {
    ["a", "b", "c"]
        .map(|name| crate::grid_host::raft_node_id(&hydracache::ClusterNodeId::new(name)))
}

pub(super) struct Group {
    pub(super) cluster: RuntimeRaftCluster,
    pub(super) fixture: Fixture,
    pub(super) backend: ValueBackend<InMemoryRaftLogStore>,
    pub(super) messages: UnboundedReceiver<RaftWireMessage>,
    pub(super) unrelated: PartitionId,
}

impl Group {
    pub(super) async fn new() -> Self {
        Self::with_replicas(|member, replication| replica(member, replication, scope)).await
    }

    pub(super) async fn with_replicas(
        open: impl FnMut(PartitionMember, ReplicationConfig) -> Arc<ValueReplica>,
    ) -> Self {
        Self::with_backup_count(1, open).await
    }

    pub(super) async fn with_backup_count(
        backups: usize,
        open: impl FnMut(PartitionMember, ReplicationConfig) -> Arc<ValueReplica>,
    ) -> Self {
        Self::with_voters([1, 2, 3], backups, open).await
    }

    pub(super) async fn with_voters(
        voters: [u64; 3],
        backups: usize,
        open: impl FnMut(PartitionMember, ReplicationConfig) -> Arc<ValueReplica>,
    ) -> Self {
        let mut cluster = RuntimeRaftCluster::with_voters(voters);
        cluster.campaign(voters[0]);
        for id in ["a", "b", "c"] {
            cluster.join_member(voters[0], id).await.unwrap();
        }
        let partition = scope().locate(b"key".to_vec()).unwrap().0;
        let unrelated = PartitionId::new((partition.value() + 1) % 271);
        let leader = cluster.node(voters[0]);
        let epoch = leader.partition_snapshot().unwrap().epoch;
        // Only a control-plane seed is needed for the non-writer transfer.
        leader
            .propose_value_prefix(PartitionValuePrefix {
                partition: unrelated,
                epoch,
                version: 1,
                previous: [0; 32],
                digest: [7; 32],
            })
            .unwrap();
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(voters[0]);
        for id in voters {
            let view = cluster.node(id).partition_snapshot().unwrap();
            assert!(!view.value_prefixes.contains_key(&partition));
            assert_eq!(view.value_prefixes[&unrelated].version, 1);
        }
        Self::attach_with_backup_count(cluster, voters, partition, unrelated, backups, open)
    }

    pub(super) fn pin_original_placement(&mut self) {
        let partition = self.fixture.partition;
        let owner = self.fixture.owner.local.clone();
        let backup = self.fixture.transport.replicas[0].local.clone();
        for (from, to) in [(&owner, &backup), (&backup, &owner)] {
            let leader = self.cluster.node(1);
            let before = leader.partition_snapshot().unwrap();
            let placement = self.fixture.owner.placement(&before, partition).unwrap();
            assert_eq!(&placement.primary, from);
            let mut backups = placement.backups;
            let slot = backups.iter_mut().find(|peer| **peer == *to).unwrap();
            *slot = from.clone();
            leader
                .propose_value_promotion(PartitionPromotion {
                    partition,
                    old_epoch: before.epoch,
                    new_epoch: ClusterEpoch::new(before.epoch.value() + 1),
                    old_owner: from.clone(),
                    new_owner: to.clone(),
                    backups,
                    required: before.value_prefixes.get(&partition).copied(),
                    wave: None,
                })
                .unwrap();
            self.cluster
                .drain_until_idle(leader.take_outbound_messages());
            self.cluster.tick_node(1);
        }
        let view = self.backend.raft.partition_snapshot().unwrap();
        assert_eq!(view.value_assignment(partition).unwrap().0, owner);
    }

    pub(super) fn attach(
        cluster: RuntimeRaftCluster,
        partition: PartitionId,
        unrelated: PartitionId,
        open: impl FnMut(PartitionMember, ReplicationConfig) -> Arc<ValueReplica>,
    ) -> Self {
        Self::attach_with_backup_count(cluster, [1, 2, 3], partition, unrelated, 1, open)
    }

    fn attach_with_backup_count(
        cluster: RuntimeRaftCluster,
        voters: [u64; 3],
        partition: PartitionId,
        unrelated: PartitionId,
        backups: usize,
        mut open: impl FnMut(PartitionMember, ReplicationConfig) -> Arc<ValueReplica>,
    ) -> Self {
        // The owner uses voter 2 and each backup uses its own applied metadata.
        let raft = cluster.node(voters[1]);
        let replication = ReplicationConfig {
            replication_factor: backups + 1,
            sync_backups: backups,
            ..ReplicationConfig::local_first()
        };
        let roles = PartitionTopology::from_snapshot(
            raft.partition_snapshot().unwrap(),
            D2_PARTITION_COUNT,
            replication,
        )
        .unwrap()
        .placement(partition)
        .unwrap();
        let owner = open(roles.primary, replication);
        let replicas = roles
            .backups
            .into_iter()
            .zip([voters[2], voters[0]])
            .map(|(role, voter)| (open(role, replication), cluster.node(voter)))
            .collect();
        let fixture = Fixture::assemble_with_replica_rafts(
            cluster.node(voters[2]),
            owner,
            replicas,
            partition,
            Arc::new(ManualClock::default()),
        );
        let (raft_transport, messages) = record_requests();
        let owner = fixture.owner.clone();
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
        Self {
            cluster,
            fixture,
            backend,
            messages,
            unrelated,
        }
    }
}

pub(super) fn start_wave(
    cluster: &mut RuntimeRaftCluster,
    owner: &ValueReplica,
    partition: PartitionId,
) {
    let id = propose_wave(cluster, owner, partition);
    cluster.tick_node(cluster.leader_id().unwrap());
    for id_node in 1..=3 {
        let snapshot = cluster.node(id_node).partition_snapshot().unwrap();
        assert_eq!(snapshot.epoch, id);
        assert_eq!(
            snapshot
                .primary_rebalance
                .unwrap()
                .head()
                .unwrap()
                .partition,
            partition
        );
    }
}

pub(super) fn propose_wave(
    cluster: &mut RuntimeRaftCluster,
    owner: &ValueReplica,
    partition: PartitionId,
) -> ClusterEpoch {
    let leader = cluster.node(cluster.leader_id().unwrap());
    let view = leader.partition_snapshot().unwrap();
    let placement = owner.placement(&view, partition).unwrap();
    let id = ClusterEpoch::new(view.epoch.value() + 1);
    leader
        .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
            id,
            scope: [4; 32],
            sync_backups: owner.replication.sync_backups,
            tasks: vec![PrimaryTransferTask {
                partition,
                source: placement.primary,
                target: placement.backups[0].clone(),
                recovery: false,
            }],
        })
        .unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    id
}
