//! In-process Raft fixture shared by direct PUT tests.
use super::*;
use crate::imap_owner_read::initial_put_read_index_tests::record_requests;
use hydracache::{PrimaryRebalanceCommand, PrimaryTransferTask};
use hydracache_cluster_raft::InMemoryRaftLogStore;
use hydracache_cluster_testkit::RuntimeRaftCluster;
use tokio::sync::mpsc::UnboundedReceiver;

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
        let mut cluster = RuntimeRaftCluster::three_node();
        cluster.campaign(1);
        for id in ["a", "b", "c"] {
            cluster.join_member(1, id).await.unwrap();
        }
        let partition = scope().locate(b"key".to_vec()).unwrap().0;
        let unrelated = PartitionId::new((partition.value() + 1) % 271);
        let leader = cluster.node(1);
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
        cluster.tick_node(1);
        for id in 1..=3 {
            let view = cluster.node(id).partition_snapshot().unwrap();
            assert!(!view.value_prefixes.contains_key(&partition));
            assert_eq!(view.value_prefixes[&unrelated].version, 1);
        }
        Self::attach(cluster, partition, unrelated, open)
    }

    pub(super) fn attach(
        cluster: RuntimeRaftCluster,
        partition: PartitionId,
        unrelated: PartitionId,
        mut open: impl FnMut(PartitionMember, ReplicationConfig) -> Arc<ValueReplica>,
    ) -> Self {
        // Bind the owner to voter 2 and its backup to voter 3. Each checks its own applied metadata.
        let raft = cluster.node(2);
        let replication = ReplicationConfig {
            replication_factor: 2,
            sync_backups: 1,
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
        let fixture = Fixture::assemble(
            cluster.node(3),
            open(roles.primary, replication),
            vec![open(roles.backups[0].clone(), replication)],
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
            sync_backups: 1,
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
