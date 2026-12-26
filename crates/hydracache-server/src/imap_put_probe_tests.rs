//! Test-only shadow decision for one clean anonymous direct PUT.
use super::*;
use crate::imap_owner_read::initial_put_read_index_tests::record_requests;
use hydracache::{PrimaryRebalanceCommand, PrimaryTransferTask};
use hydracache_cluster_raft::{InMemoryRaftLogStore, RaftPutReplyProbe};
use hydracache_cluster_testkit::RuntimeRaftCluster;
use tokio::sync::mpsc::UnboundedReceiver;

tokio::task_local! { static OBSERVED: std::cell::Cell<Option<u64>>; }

pub(in crate::imap_value_plane) fn armed() -> bool {
    OBSERVED.try_with(|_| ()).is_ok()
}

pub(in crate::imap_value_plane) async fn observe<S: RaftLogStore>(
    backend: &ValueBackend<S>,
    probe: RaftPutReplyProbe<'_, S>,
    mutation: &Mutation,
    deadline: Instant,
) {
    let Ok(fresh) = request_read_index(&backend.raft, &backend.raft_transport, deadline).await
    else {
        return;
    };
    let lane = backend.replica.lane(mutation.record.partition).unwrap();
    let Ok(_guard) = lane.storage.try_lock() else {
        return;
    };
    if backend.check_installed(mutation).is_err() {
        return;
    }
    let index = probe.matching_entry(fresh, |view| {
        backend.replica.roster_compatible(view)
            && admitted(view, &mutation.owner)
            && mutation.backups.iter().all(|member| admitted(view, member))
            && backend
                .replica
                .placement(view, mutation.record.partition)
                .is_some_and(|p| p.primary == mutation.owner && p.backups == mutation.backups)
            && Instant::now() < deadline
    });
    OBSERVED.with(|result| result.set(index));
}

struct Group {
    cluster: RuntimeRaftCluster,
    fixture: Fixture,
    backend: ValueBackend<InMemoryRaftLogStore>,
    messages: UnboundedReceiver<RaftWireMessage>,
    unrelated: PartitionId,
}

#[tokio::test(start_paused = true)]
async fn plan006_fresh_proof_cannot_rewrite_the_direct_call_epoch() {
    use crate::imap_owner_read::request_initial_put_read_index;
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let before = backend.raft.partition_snapshot().unwrap();
    let deadline = Instant::now() + WRITE_WAIT;
    let req = put(b"first");
    let (ns, key, operation) = WriteOp::request(&req).unwrap();
    let (route, key) = backend.replica.scope.route_key("tenant", ns, key).unwrap();
    let input = WriteInput {
        partition: route.partition,
        key,
        identity: None,
        fingerprint: hash(&req),
        operation,
        routed_epoch: Some(before.epoch),
    };
    let lane = backend.replica.lane(input.partition).unwrap();
    let _write = backend.replica.writes.try_acquire().unwrap();
    let _permit = lane.writer.try_acquire().unwrap();
    // Give the candidate the strongest case: a fresh valid proof despite an old
    // route. Production still has to reject that route before any installation.
    let wait =
        request_initial_put_read_index(&backend.raft, &backend.raft_transport, deadline, || true);
    tokio::pin!(wait);
    let journals = || {
        [&fixture.owner, &fixture.transport.replicas[0]]
            .map(|r| serde_json::to_value(r.journal.load(fixture.partition).unwrap()).unwrap())
    };
    let original = journals();
    let mut contexts = Vec::new();
    let fresh = loop {
        tokio::select! {
            result = &mut wait => break result.unwrap(),
            Some(message) = messages.recv() => {
                let wire = message.decode().unwrap();
                assert_eq!(wire.get_msg_type(), MessageType::MsgReadIndex);
                contexts.push(wire.entries[0].data.clone());
                match contexts.len() {
                    1 => start_wave(&mut cluster, &fixture.owner, unrelated),
                    2 => cluster.drain_until_idle([message]),
                    _ => panic!("unexpected third proof request"),
                }
            }
        }
    };
    assert_eq!(contexts.len(), 2);
    assert_ne!(contexts[0], contexts[1]);
    let ready = backend.ready_to_write(lane, &input, deadline).await;
    let _storage = lane.storage.try_lock().unwrap();
    let (prepared, _fence) = fresh
        .with_value_write_fence(|view, _| {
            assert!(Instant::now() < deadline);
            assert!(view.epoch > before.epoch);
            let placement = backend.replica.placement(&view, input.partition).unwrap();
            assert_eq!(placement.primary, fixture.owner.local);
            assert_eq!(
                placement.backups,
                [fixture.transport.replicas[0].local.clone()]
            );
            assert!(admitted(&view, &placement.primary) && admitted(&view, &placement.backups[0]));
            backend.prepare(input, &view, ready)
        })
        .unwrap();
    assert_eq!(prepared.err(), Some(before_apply()));
    assert_eq!(fixture.owner.owner_applies(), 0);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 0);
    assert!(fixture.transport.last.lock().unwrap().is_none());
    assert_eq!(fixture.version(), 0);
    assert_eq!(journals(), original);
}

impl Group {
    async fn new() -> Self {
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
            replica(roles.primary, replication, scope),
            vec![replica(roles.backups[0].clone(), replication, scope)],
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
        for id in 1..=3 {
            let view = cluster.node(id).partition_snapshot().unwrap();
            assert!(!view.value_prefixes.contains_key(&fixture.partition));
            assert_eq!(view.value_prefixes[&unrelated].version, 1);
        }
        Self {
            cluster,
            fixture,
            backend,
            messages,
            unrelated,
        }
    }
}

fn start_wave(cluster: &mut RuntimeRaftCluster, owner: &ValueReplica, partition: PartitionId) {
    let leader = cluster.node(1);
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
    cluster.tick_node(1);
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

#[tokio::test(start_paused = true)]
async fn plan006_original_put_observes_only_a_disjoint_wave_with_fresh_authority() {
    for (disjoint, lose_quorum) in [(true, false), (false, false), (true, true)] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let before = backend.raft.partition_snapshot().unwrap();
        let (proposed, release) = fixture.owner.reply_checkpoint.pause();
        let deadline = Instant::now() + WRITE_WAIT;
        let envelope = ClientRequestEnvelope::new("direct", put(b"first"));
        let attempt = OBSERVED.scope(std::cell::Cell::new(None), async {
            let reply = backend
                .write_at_proven(
                    "tenant",
                    &envelope,
                    MAX_VALUE_BYTES,
                    deadline,
                    Some(before.epoch),
                )
                .await;
            (reply, OBSERVED.with(|r| r.get()))
        });
        tokio::pin!(attempt);
        let mut proposed = proposed;
        let prefix = loop {
            tokio::select! {
                early = &mut attempt => panic!("early PUT completion {early:?}"),
                result = &mut proposed => break result.unwrap(),
                Some(message) = messages.recv() => cluster.drain_until_idle([message]),
            }
        };
        assert_eq!(prefix, durable_attempt(&fixture, None));
        assert_eq!(prefix.version, 1);
        assert!(!backend
            .raft
            .partition_snapshot()
            .unwrap()
            .value_prefixes
            .contains_key(&fixture.partition));
        cluster.drain_until_idle(backend.raft.take_outbound_messages());
        cluster.tick_node(1);
        let index = before.applied_index + 1;
        for id in 1..=3 {
            let snapshot = cluster.node(id).partition_snapshot().unwrap();
            assert_eq!(snapshot.applied_index, index);
            assert_eq!(snapshot.commit_index, index);
            assert_eq!(snapshot.value_prefixes[&fixture.partition], prefix);
        }
        start_wave(
            &mut cluster,
            &fixture.owner,
            if disjoint {
                unrelated
            } else {
                fixture.partition
            },
        );
        if lose_quorum {
            cluster.filters().isolate(2, [1, 3]);
        }
        release.send(()).unwrap();
        let mut issued = 0;
        let (reply, observed) = loop {
            tokio::select! {
                result = &mut attempt => break result,
                Some(message) = messages.recv() => {
                    issued += 1;
                    cluster.drain_until_idle([message]);
                }
            }
        };
        assert_eq!(issued, 1);
        assert_eq!(reply, Err(ambiguous()));
        assert_eq!(observed, (disjoint && !lose_quorum).then_some(index));
        assert_eq!(Instant::now() >= deadline, lose_quorum);
        assert_eq!(prefix, durable_attempt(&fixture, None));
        assert_images(&fixture, prefix, 0);
        eprintln!("PLAN006 disjoint={disjoint} lost_quorum={lose_quorum} exact={prefix:?} applied={index} observed={observed:?} remaining_us={}",deadline.saturating_duration_since(Instant::now()).as_micros());
    }
}
