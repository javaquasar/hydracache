use super::*;
use crate::imap_owner_read::initial_put_read_index_tests::record_requests;
use hydracache::{
    ClusterMember, ClusterNodeId, PrimaryRebalanceCommand, PrimaryRebalanceWave,
    PrimaryTransferTask,
};
use hydracache_cluster_raft::{
    RaftMetadataCommandEnvelope, RaftMetadataRuntimeConfig, RaftRuntimeRole, SledRaftLogStore,
};
use raft::eraftpb::Entry;
use raft::Storage;
use std::collections::{BTreeSet, VecDeque};
use std::future::Future;

#[tokio::test(start_paused = true)]
async fn plan020_reopen_after_confirmed_put() {
    for compact in [false, true] {
        reopen_confirmed(compact).await;
    }
}

type Runtime = RaftMetadataRuntime<SledRaftLogStore>;

const P: PartitionId = PartitionId::new(0);
const Q: PartitionId = PartitionId::new(1);
const VOTERS: [u64; 3] = [1, 2, 3];

fn config(id: u64) -> RaftMetadataRuntimeConfig {
    RaftMetadataRuntimeConfig::multi_voter("orders", id, VOTERS).ticks(5, 1)
}

fn replication() -> ReplicationConfig {
    ReplicationConfig {
        replication_factor: 2,
        sync_backups: 1,
        ..ReplicationConfig::local_first()
    }
}

#[derive(Debug, PartialEq, Eq)]
struct Cut {
    view: RaftPartitionSnapshot,
    history: Vec<RaftMetadataCommandEnvelope>,
    clients: Vec<ClusterMember>,
    placements: [PartitionPlacement; 2],
}

impl Cut {
    fn read(raft: &RaftMetadataRuntime<impl RaftLogStore>) -> Self {
        Self::with_view(raft, raft.partition_snapshot().unwrap())
    }

    fn with_view(
        raft: &RaftMetadataRuntime<impl RaftLogStore>,
        view: RaftPartitionSnapshot,
    ) -> Self {
        let topology =
            PartitionTopology::from_snapshot(view.clone(), D2_PARTITION_COUNT, replication())
                .unwrap();
        Self {
            view,
            history: raft.command_envelopes(),
            clients: raft.clients(),
            placements: [P, Q].map(|p| topology.placement(p).unwrap()),
        }
    }
}

struct Voters {
    nodes: [Arc<Runtime>; 3],
    stores: [SledRaftLogStore; 3],
    dir: tempfile::TempDir,
}

impl Voters {
    async fn new() -> Self {
        let dir = tempfile::tempdir().unwrap();
        let stores = VOTERS.map(|id| {
            let store = SledRaftLogStore::open(dir.path().join(id.to_string())).unwrap();
            store.initialize_with_conf_state((VOTERS.to_vec(), Vec::<u64>::new()));
            store
                .save_conf_state(&store.initial_state().unwrap().conf_state)
                .unwrap();
            store
        });
        let nodes = VOTERS.map(|id| {
            Arc::new(Runtime::with_storage(config(id), stores[id as usize - 1].clone()).unwrap())
        });
        let group = Self { dir, nodes, stores };
        group.apply(group.nodes[0].campaign().unwrap());
        for node in ["a", "b", "c"] {
            group.join(node, 1).await;
        }
        group
            .forward(group.nodes[1].join_client(ClusterCandidate::client("reader")))
            .await;
        group.prefix(Q, 7);
        group.cut();
        group
    }

    fn drain(&self, packets: impl IntoIterator<Item = RaftWireMessage>) {
        let mut queue = VecDeque::from_iter(packets);
        for _ in 0..1000 {
            if let Some(packet) = queue.pop_front() {
                queue.extend(self.nodes[packet.to as usize - 1].step(packet).unwrap());
            } else {
                for node in &self.nodes {
                    queue.extend(node.drain_ready().unwrap());
                }
                if queue.is_empty() {
                    return;
                }
            }
        }
        panic!("Raft traffic did not drain");
    }

    fn apply(&self, packets: impl IntoIterator<Item = RaftWireMessage>) {
        self.drain(packets);
        self.drain(self.nodes[0].tick().unwrap());
    }

    fn cut(&self) -> Cut {
        let cut = Cut::read(&self.nodes[0]);
        assert_eq!(cut.view.applied_index, cut.view.commit_index);
        assert_eq!(self.nodes[0].snapshot().role, RaftRuntimeRole::Leader);
        for node in &self.nodes {
            assert_eq!(node.leader_id(), Some(1));
            assert_eq!(node.voter_ids().unwrap(), VOTERS);
            assert_eq!(Cut::read(node), cut);
        }
        cut
    }

    async fn forward<T>(&self, future: impl Future<Output = CacheResult<T>>) -> RaftWireMessage {
        tokio::pin!(future);
        assert!(futures_util::poll!(future.as_mut()).is_pending());
        let [packet]: [_; 1] = self.nodes[1].take_outbound_messages().try_into().unwrap();
        assert_eq!((packet.from, packet.to), (2, 1));
        proposal_data(&packet);
        self.apply([packet.clone()]);
        future.await.unwrap();
        packet
    }

    async fn join(&self, name: &str, generation: u64) -> RaftWireMessage {
        self.forward(self.nodes[1].join_member(
            ClusterCandidate::member(name).generation(ClusterGeneration::new(generation)),
        ))
        .await
    }

    async fn leave(&self, generation: u64) -> RaftWireMessage {
        self.forward(
            self.nodes[1].leave(&ClusterNodeId::new("x"), ClusterGeneration::new(generation)),
        )
        .await
    }

    fn prefix(&self, partition: PartitionId, byte: u8) -> PartitionValuePrefix {
        let leader = &self.nodes[0];
        let view = leader.partition_snapshot().unwrap();
        let prior = view.value_prefixes.get(&partition);
        let prefix = PartitionValuePrefix {
            partition,
            epoch: view.epoch,
            version: prior.map_or(1, |p| p.version + 1),
            previous: prior.map_or([0; 32], |p| p.digest),
            digest: [byte; 32],
        };
        leader.propose_value_prefix(prefix).unwrap();
        self.apply(leader.take_outbound_messages());
        assert_eq!(
            self.cut().view.value_prefixes.get(&partition),
            Some(&prefix)
        );
        prefix
    }

    fn start(&self) -> PrimaryRebalanceWave {
        let cut = self.cut();
        let [_, q] = cut.placements;
        let wave = PrimaryRebalanceWave {
            id: ClusterEpoch::new(cut.view.epoch.value() + 1),
            scope: [4; 32],
            sync_backups: 1,
            tasks: vec![PrimaryTransferTask {
                partition: Q,
                source: q.primary,
                target: q.backups[0].clone(),
                recovery: false,
            }],
            completed: 0,
            cancelled: false,
        };
        self.nodes[0]
            .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
                id: wave.id,
                scope: wave.scope,
                sync_backups: wave.sync_backups,
                tasks: wave.tasks.clone(),
            })
            .unwrap();
        self.apply(self.nodes[0].take_outbound_messages());
        assert_eq!(self.cut().view.primary_rebalance.as_ref(), Some(&wave));
        wave
    }

    fn entry(&self, index: u64) -> Entry {
        let entries = self.stores.each_ref().map(|store| {
            store
                .retained_entries()
                .unwrap()
                .into_iter()
                .find(|entry| entry.index == index)
                .unwrap()
        });
        assert_eq!(entries[0], entries[1]);
        assert_eq!(entries[0], entries[2]);
        entries.into_iter().next().unwrap()
    }

    async fn serve<F: Future>(
        &self,
        messages: &mut tokio::sync::mpsc::UnboundedReceiver<RaftWireMessage>,
        operation: F,
    ) -> F::Output {
        let mut operation = std::pin::pin!(operation);
        loop {
            tokio::select! {
                biased;
                result = &mut operation => return result,
                packet = messages.recv() => self.apply([packet.unwrap()]),
            }
        }
    }
}

struct DurableBackup {
    raft: Arc<Runtime>,
    copy: Arc<ValueReplica>,
    source: PartitionMember,
}

#[async_trait::async_trait]
impl ReplicaTransport for DurableBackup {
    async fn apply(&self, request: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        let view = self.raft.partition_snapshot().unwrap();
        self.copy
            .apply_replica(&view, self.source.node.as_str(), request.epoch(), request)
    }

    async fn probe(&self, request: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        let view = self.raft.partition_snapshot().unwrap();
        self.copy.prove_replica(
            &view,
            self.source.node.as_str(),
            request.epoch.value(),
            request,
        )
    }
}

fn durable_backend(
    group: &Voters,
    place: &PartitionPlacement,
) -> (
    ValueBackend<SledRaftLogStore>,
    Arc<ValueReplica>,
    tokio::sync::mpsc::UnboundedReceiver<RaftWireMessage>,
) {
    let open = |slot: &str, member: PartitionMember| {
        let path = group.dir.path().join(slot);
        for attempt in 0..100 {
            match ValueReplica::open(&path, member.clone(), scope(), replication()) {
                Ok(replica) => return Arc::new(replica),
                Err(error) => {
                    assert!(
                        attempt < 99 && error.to_string().contains("could not acquire lock"),
                        "{error}"
                    );
                    std::thread::sleep(Duration::from_millis(10));
                }
            }
        }
        unreachable!()
    };
    let owner = open("value-owner", place.primary.clone());
    let copy = open("value-backup", place.backups[0].clone());
    let raft = group.nodes[1].clone();
    let (raft_transport, messages) = record_requests();
    let read = RaftOwnerReadBackend::new(
        raft.clone(),
        raft_transport.clone(),
        owner.clone(),
        owner.local.clone(),
        D2_PARTITION_COUNT,
        owner.replication,
    );
    let transport = DurableBackup {
        raft: group.nodes[2].clone(),
        copy: copy.clone(),
        source: owner.local.clone(),
    };
    (
        ValueBackend {
            raft,
            raft_transport,
            replica: owner,
            value_transport: Some(Arc::new(transport)),
            read,
        },
        copy,
        messages,
    )
}

async fn reopen_confirmed(compact: bool) {
    let group = Voters::new().await;
    let p = scope().locate(b"key".to_vec()).unwrap().0;
    let place =
        PartitionTopology::from_snapshot(group.cut().view, D2_PARTITION_COUNT, replication())
            .unwrap()
            .placement(p)
            .unwrap();
    let (backend, backup, mut messages) = durable_backend(&group, &place);
    let request = ClientRequestEnvelope::new("durable-seed", put(b"seed"));
    let deadline = Instant::now() + WRITE_WAIT;
    let (result, seed) = group
        .serve(
            &mut messages,
            backend.write_at_proven("tenant", &request, 1024, deadline, None),
        )
        .await
        .unwrap();
    assert_eq!(result, ClientResponse::Stored);
    assert_eq!(seed.unwrap().version, 1);
    group.apply([]);
    let boundary = if compact {
        let index = group.cut().view.applied_index;
        for node in &group.nodes {
            assert_eq!(node.compact_applied_log_to_snapshot().unwrap(), index);
        }
        index
    } else {
        0
    };
    let prefix = {
        let (mut proposal, resume) = backend.replica.pause_put_reply();
        let input = ClientRequestEnvelope::new("durable-confirmed", put(b"two"));
        let mut op =
            std::pin::pin!(backend.write_at_proven("tenant", &input, 1024, deadline, None));
        let prefix = group
            .serve(&mut messages, async {
                tokio::select! {
                    result = &mut op => panic!("completed before proposal: {result:?}"),
                    prefix = &mut proposal => prefix.unwrap(),
                }
            })
            .await;
        group.apply(backend.raft.take_outbound_messages());
        assert_eq!(group.cut().view.value_prefixes[&p], prefix);
        group.start();
        resume.send(()).unwrap();
        assert_eq!(
            group.serve(&mut messages, op).await,
            Ok((ClientResponse::Stored, Some(prefix.into())))
        );
        prefix
    };
    let image = backend
        .replica
        .assert_put_history(prefix, &[b"seed", b"two"]);
    assert_eq!(backup.assert_put_history(prefix, &[b"seed", b"two"]), image);
    assert_eq!(
        (backend.replica.owner_applies(), backup.replica_applies()),
        (2, 2)
    );
    let live = group.cut();
    assert!(live.view.applied_index > boundary);
    drop((backend, backup));
    let Voters { nodes, stores, dir } = group;
    drop((nodes, stores));
    let stores = VOTERS.map(|id| reopen(&dir.path().join(id.to_string())));
    for (store, id) in stores.iter().zip(VOTERS) {
        inspect(store, id, boundary, live.view.applied_index, &live, &[]);
    }
    let nodes = VOTERS.map(|id| {
        Arc::new(Runtime::with_storage(config(id), stores[id as usize - 1].clone()).unwrap())
    });
    for node in &nodes {
        assert_eq!(Cut::read(node), live);
    }
    let group = Voters { nodes, stores, dir };
    group.apply(group.nodes[0].campaign().unwrap());
    let (backend, backup, mut messages) = durable_backend(&group, &place);
    assert_eq!(
        backend
            .replica
            .assert_put_history(prefix, &[b"seed", b"two"]),
        image
    );
    assert_eq!(backup.assert_put_history(prefix, &[b"seed", b"two"]), image);
    assert!(backend
        .raft
        .watch_put(p, &place.primary, 1)
        .unwrap()
        .1
        .is_some());
    let (ns, key) = parts();
    let get = ClientRequest::Get { ns, key };
    let read = backend
        .read
        .read_at_proven("tenant", &get, Instant::now() + WRITE_WAIT, None);
    assert_eq!(
        group.serve(&mut messages, read).await,
        Ok((
            ClientResponse::Value {
                value: Some(b"two".to_vec())
            },
            prefix.into()
        ))
    );
    let input = ClientRequestEnvelope::new("different-invocation", put(b"two"));
    let new = backend.write_at_proven("tenant", &input, 1024, Instant::now() + WRITE_WAIT, None);
    let (reply, effect) = group.serve(&mut messages, new).await.unwrap();
    group.apply([]);
    let confirmed = group.cut().view.value_prefixes[&p];
    assert_eq!(
        (reply, effect),
        (ClientResponse::Stored, Some(confirmed.into()))
    );
    assert_eq!(
        (confirmed.version, confirmed.previous),
        (prefix.version + 1, prefix.digest)
    );
    assert_eq!(
        backend
            .replica
            .assert_put_history(confirmed, &[b"seed", b"two", b"two"]),
        backup.assert_put_history(confirmed, &[b"seed", b"two", b"two"])
    );
    eprintln!(
        "durable reload boundary={boundary} applied={} P={prefix:?} image={image:02x?}",
        live.view.applied_index
    );
}

fn proposal_data(packet: &RaftWireMessage) -> Vec<u8> {
    let message = packet.decode().unwrap();
    assert_eq!(message.get_msg_type(), MessageType::MsgPropose);
    assert_eq!(message.entries.len(), 1);
    message.entries[0].data.to_vec()
}

fn reopen(path: &Path) -> SledRaftLogStore {
    for attempt in 0..100 {
        match SledRaftLogStore::open(path) {
            Ok(store) => return store,
            Err(error) => {
                let message = error.to_string();
                assert!(
                    attempt < 99
                        && (message.contains("could not acquire lock")
                            || message.contains("Resource temporarily unavailable")),
                    "{error}"
                );
                std::thread::sleep(Duration::from_millis(10));
            }
        }
    }
    unreachable!()
}

fn inspect(
    store: &SledRaftLogStore,
    id: u64,
    boundary: u64,
    applied: u64,
    live: &Cut,
    physical: &[&Entry],
) {
    let state = store.initial_state().unwrap();
    assert_eq!(state.hard_state.commit, live.view.commit_index);
    assert_eq!(state.hard_state.term, live.view.term);
    assert_eq!(state.conf_state.voters, VOTERS);
    assert_eq!(store.applied_index().unwrap(), applied);
    let snapshot = store.snapshot(0, id).unwrap();
    assert_eq!(snapshot.get_metadata().index, boundary);
    let mut history: Vec<RaftMetadataCommandEnvelope> = if boundary == 0 {
        assert!(snapshot.data.is_empty());
        Vec::new()
    } else {
        let payload = snapshot.data.strip_prefix(b"HCMETA01").unwrap();
        let decoded: serde_json::Value = serde_json::from_slice(payload).unwrap();
        assert_eq!(decoded["applied_index"], boundary);
        assert_eq!(decoded["source_raft_node_id"], id);
        assert_eq!(decoded["format_version"], 1);
        assert_eq!(decoded["cluster_name"], "orders");
        serde_json::from_value(decoded["commands"].clone()).unwrap()
    };
    let tail = store.retained_entries().unwrap();
    assert!(tail
        .iter()
        .map(|entry| entry.index)
        .eq(boundary + 1..=live.view.commit_index));
    for entry in physical.iter().filter(|entry| entry.index > boundary) {
        assert_eq!(&tail[(entry.index - boundary - 1) as usize], *entry);
    }
    let mut seen: BTreeSet<_> = history.iter().map(|e| e.command_id.clone()).collect();
    assert_eq!(seen.len(), history.len());
    if let Some(first) = physical.first().filter(|entry| entry.index == boundary) {
        assert_eq!(
            history.last().unwrap(),
            &RaftMetadataCommandEnvelope::decode(&first.data).unwrap(),
        );
    }
    let snapshot_ids: Vec<_> = history.iter().map(|e| e.command_id.clone()).collect();
    let mut tail_ids = Vec::new();
    for entry in tail.iter().filter(|entry| !entry.data.is_empty()) {
        let envelope = RaftMetadataCommandEnvelope::decode(&entry.data).unwrap();
        tail_ids.push((entry.index, envelope.command_id.clone()));
        if seen.insert(envelope.command_id.clone()) {
            history.push(envelope);
        }
    }
    assert_eq!(history, live.history);
    eprintln!(
        "PLAN020 disk voter={id} term={} voters={VOTERS:?} commit={} applied={applied} snapshot={boundary} snapshot_ids={snapshot_ids:?} tail={tail_ids:?}",
        state.hard_state.term, state.hard_state.commit,
    );
}

fn generation(cut: &Cut) -> Option<ClusterGeneration> {
    cut.view
        .members
        .iter()
        .find(|member| member.node_id == ClusterNodeId::new("x"))
        .map(|member| member.generation)
}

fn compare(label: &str, actual: &Cut, expected: &Cut) -> bool {
    let matches = actual == expected;
    eprintln!(
        "PLAN020 {label} equal={matches} applied={} epoch={} x={:?} clients={:?} p={:?} q={:?} wave={:?} placements={:?} history_equal={}",
        actual.view.applied_index, actual.view.epoch.value(), generation(actual), actual.clients,
        actual.view.value_prefixes.get(&P), actual.view.value_prefixes.get(&Q),
        actual.view.primary_rebalance, actual.placements, actual.history == expected.history,
    );
    if !matches {
        eprintln!(
            "PLAN020 {label} live_view={:?} recovered_view={:?}",
            expected.view, actual.view
        );
    }
    matches
}

async fn replay(leave: bool, compact: bool, distinct: bool) -> bool {
    let group = Voters::new().await;
    let form = if compact { "HCMETA01+tail" } else { "journal" };
    let operation = if leave { "L" } else { "U" };
    let first_packet = group.join("x", 1).await;
    let first_packet = if leave {
        group.leave(1).await
    } else {
        first_packet
    };
    let first = group.entry(group.cut().view.applied_index);
    assert_eq!(first.data.as_ref(), proposal_data(&first_packet));
    let boundary = if compact {
        for node in &group.nodes {
            assert_eq!(node.compact_applied_log_to_snapshot().unwrap(), first.index);
        }
        first.index
    } else {
        0
    };
    if leave {
        group.join("x", 2).await;
    } else {
        group.leave(1).await;
    }
    let before = group.cut();
    let second_packet = if !distinct {
        group.apply([first_packet.clone()]);
        first_packet
    } else if leave {
        group.leave(2).await
    } else {
        group.join("x", 2).await
    };
    let after = group.cut();
    let second = group.entry(after.view.applied_index);
    assert_eq!(second.index, before.view.applied_index + 1);
    assert!(second.index > first.index);
    assert_eq!(second.data.as_ref(), proposal_data(&second_packet));
    assert_eq!(first.term, second.term);
    assert_eq!(second.term, before.view.term);
    assert_eq!((second_packet.to, second_packet.from), (1, 2));
    let first_envelope = RaftMetadataCommandEnvelope::decode(&first.data).unwrap();
    let second_envelope = RaftMetadataCommandEnvelope::decode(&second.data).unwrap();
    assert_eq!(
        first_envelope.command_id == second_envelope.command_id,
        !distinct
    );
    assert_eq!(first.data == second.data, !distinct);
    for envelope in [&first_envelope, &second_envelope] {
        assert_eq!(
            after
                .history
                .iter()
                .filter(|e| e.command_id == envelope.command_id)
                .count(),
            1
        );
    }
    assert_eq!(
        after.view.epoch.value(),
        before.view.epoch.value() + u64::from(distinct)
    );
    assert_eq!(
        generation(&after),
        (leave != distinct).then_some(ClusterGeneration::new(2))
    );
    eprintln!(
        "PLAN020 case={operation}/{form} distinct={distinct} leader=1 term={} from=2 to=1 first={} second={} applied={} commit={} before_epoch={} after_epoch={} first_bytes={:?} second_bytes={:?}",
        second.term, first.index, second.index, after.view.applied_index, after.view.commit_index,
        before.view.epoch.value(), after.view.epoch.value(), String::from_utf8_lossy(&first.data),
        String::from_utf8_lossy(&second.data),
    );

    let p = group.prefix(P, 9);
    assert_eq!(p.epoch, after.view.epoch);
    let wave = group.start();
    assert_eq!(wave.id.value(), p.epoch.value() + 1);
    let live = group.cut();
    assert_eq!(live.view.value_prefixes.get(&P), Some(&p));

    let export = group.nodes[0].export_snapshot();
    let imported = RaftMetadataRuntime::from_snapshot(export.clone()).unwrap();
    assert_eq!(imported.export_snapshot(), export);
    let imported_view = imported.partition_snapshot().unwrap();
    assert_eq!(imported_view.term, imported.snapshot().term);
    assert_eq!(imported_view.commit_index, imported.snapshot().commit_index);
    let imported_cut = Cut::with_view(
        &imported,
        RaftPartitionSnapshot {
            term: live.view.term,
            commit_index: live.view.commit_index,
            ..imported_view
        },
    );
    assert!(compare("export", &imported_cut, &live));
    let mut invalid = export;
    invalid.commands.push(first_envelope);
    invalid.applied_index += 1;
    let Err(error) = RaftMetadataRuntime::from_snapshot(invalid) else {
        panic!("export accepted a duplicate ID");
    };
    assert!(error.to_string().contains("duplicate command id"));

    let Voters { nodes, stores, dir } = group;
    drop(nodes);
    drop(stores);
    let mut equal = true;
    for id in [2, 3] {
        let path = dir.path().join(id.to_string());
        for pass in 1..=2 {
            let store = reopen(&path);
            inspect(
                &store,
                id,
                boundary,
                live.view.applied_index,
                &live,
                &[&first, &second],
            );
            let restored = Runtime::with_storage(config(id), store).unwrap();
            equal &= compare(
                &format!("{operation}/{form} voter={id} reopen={pass}"),
                &Cut::read(&restored),
                &live,
            );
        }
    }
    // Stage a crash boundary with the real retained entries, on a closed test voter.
    // Its duplicate and the commands after it must run via Ready on the first open.
    if !distinct {
        let path = dir.path().join("3");
        let store = reopen(&path);
        store.mark_applied(before.view.applied_index).unwrap();
        drop(store);
        let store = reopen(&path);
        inspect(
            &store,
            3,
            boundary,
            before.view.applied_index,
            &live,
            &[&first, &second],
        );
        let recovered = Runtime::with_storage(config(3), store).unwrap();
        equal &= compare(
            &format!("{operation}/{form} committed tail before election"),
            &Cut::read(&recovered),
            &live,
        );
    }
    equal
}

#[tokio::test(start_paused = true)]
async fn plan020_duplicate_membership_replay_preserves_prefix() {
    let mut results = Vec::new();
    for leave in [false, true] {
        for compact in [false, true] {
            results.push((leave, compact, replay(leave, compact, false).await));
        }
    }
    assert!(results.iter().all(|(_, _, equal)| *equal), "{results:?}");
}

#[tokio::test(start_paused = true)]
async fn plan020_distinct_membership_replay_applies_once() {
    for leave in [false, true] {
        for compact in [false, true] {
            assert!(replay(leave, compact, true).await);
        }
    }
}
