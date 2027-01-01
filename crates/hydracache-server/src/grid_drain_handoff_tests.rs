use super::*;
use chitchat::transport::ChannelTransport;
use hydracache::{ClusterControlPlane, ClusterDiscovery, ClusterMembershipEvent};
use hydracache_cluster_raft::InMemoryRaftMessageSink;
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter, RuntimeRaftCluster};
use raft::eraftpb::{ConfState, Entry, EntryType, MessageType};

pub(super) struct DrainCluster {
    pub(super) raft: RuntimeRaftCluster<SledRaftLogStore>,
    pub(super) stores: BTreeMap<u64, SledRaftLogStore>,
    pub(super) names: BTreeMap<u64, ClusterNodeId>,
    pub(super) a: u64,
    pub(super) b: u64,
    pub(super) c: u64,
    log_dir: tempfile::TempDir,
}

impl DrainCluster {
    pub(super) async fn new() -> Self {
        Self::with_voters(3).await
    }

    pub(super) async fn with_voters(count: usize) -> Self {
        Self::with_named_voters(["drain-a", "drain-b", "drain-c"], count).await
    }

    async fn with_named_voters(node_names: [&str; 3], count: usize) -> Self {
        let names = node_names
            .map(ClusterNodeId::from)
            .into_iter()
            .map(|name| (raft_node_id(&name), name))
            .collect::<BTreeMap<_, _>>();
        let [a, b, c]: [u64; 3] = names
            .keys()
            .copied()
            .collect::<Vec<_>>()
            .try_into()
            .unwrap();
        let mut stores = BTreeMap::new();
        let log_dir = tempfile::tempdir().unwrap();
        let voters = &[a, b, c][..count];
        let mut raft = RuntimeRaftCluster::with_log_stores(voters.iter().copied(), |id, voters| {
            let store = SledRaftLogStore::open(log_dir.path().join(id.to_string())).unwrap();
            let mut conf = ConfState::default();
            conf.set_voters(voters.to_vec());
            store.save_conf_state(&conf).unwrap();
            stores.insert(id, store.clone());
            store
        });
        raft.campaign(a);
        for id in voters {
            raft.join_member(a, names[id].as_str()).await.unwrap();
        }
        raft.tick_node(a);
        assert_eq!(raft.leader_id(), Some(a));
        for &id in voters {
            assert_eq!(raft.node(id).members().len(), count);
            assert_eq!(raft.node(id).voter_ids().unwrap(), voters);
        }
        Self {
            raft,
            stores,
            names,
            a,
            b,
            c,
            log_dir,
        }
    }

    pub(super) fn grid(&self, id: u64) -> (GridDriveHandles, Arc<InMemoryRaftMessageSink>) {
        let raft = self.raft.node(id);
        let sink = Arc::new(InMemoryRaftMessageSink::default());
        let drain_handoff = Arc::new(DrainHandoff::default());
        let peers: BTreeMap<_, _> = self
            .names
            .iter()
            .enumerate()
            .map(|(index, (&id, name))| {
                (
                    id,
                    RaftPeer {
                        node_id: name.clone(),
                        endpoint: format!("127.0.0.1:{}", 7000 + index),
                    },
                )
            })
            .collect();
        let observations: DrainPeerObservations = peers
            .values()
            .map(|peer| {
                (
                    peer.node_id.clone(),
                    DrainPeerObservation::Live {
                        generation: ClusterGeneration::new(1),
                        ineligible: false,
                    },
                )
            })
            .collect();
        let handles = GridDriveHandles {
            last_voters: Arc::new(RwLock::new(raft.voter_ids().unwrap().into_iter().collect())),
            last_materialized_member_voters: Arc::new(RwLock::new(
                raft.members()
                    .iter()
                    .filter(|member| member.is_member())
                    .map(|member| raft_node_id(&member.node_id))
                    .collect(),
            )),
            raft,
            message_sink: sink.clone(),
            network_sink: None,
            raft_peers: Arc::new(RwLock::new(peers)),
            drain_peer_observations: Arc::new(move || Some(observations.clone())),
            diagnostics: Arc::new(GridDriveDiagnostics::default()),
            suppressed_raft_promotions: Arc::new(RwLock::new(BTreeSet::new())),
            pending_voter_removals: Arc::new(RwLock::new(BTreeSet::new())),
            local_node_id: self.names[&id].clone(),
            local_raft_node_id: id,
            local_endpoint: String::new(),
            local_generation: ClusterGeneration::new(1),
            draining: Arc::new(AtomicBool::new(id == self.a)),
            drain_handoff,
            drain_remove_proposed: Arc::new(AtomicBool::new(false)),
        };
        (handles, sink)
    }

    fn grid_with_handoff(&self, id: u64) -> (GridDriveHandles, Arc<InMemoryRaftMessageSink>) {
        let (mut grid, sink) = self.grid(id);
        grid.message_sink = Arc::new(ObservedDrainSink {
            tracking: DrainHandoffTransport {
                raft: grid.raft.clone(),
                handoff: grid.drain_handoff.clone(),
            },
            sink: sink.clone(),
        });
        (grid, sink)
    }

    async fn leave_a(&mut self) -> u64 {
        self.leave_a_at(self.a).await
    }

    async fn leave_a_at(&mut self, id: u64) -> u64 {
        let leader = self.raft.node(id);
        let mut leave =
            std::pin::pin!(leader.leave(&self.names[&self.a], ClusterGeneration::new(1)));
        assert!(futures_util::poll!(leave.as_mut()).is_pending());
        self.raft.drain_until_idle(leader.take_outbound_messages());
        self.raft.tick_node(id);
        assert!(matches!(
            leave.await.unwrap(),
            Some(ClusterMembershipEvent::NodeLeft { .. })
        ));
        let index = leader.snapshot().applied_index;
        self.assert_leave_applied(id, index);
        index
    }

    fn assert_leave_applied(&self, id: u64, index: u64) {
        let node = self.raft.node(id);
        assert!(node.snapshot().applied_index >= index);
        assert!(!node
            .members()
            .iter()
            .any(|member| member.node_id == self.names[&self.a]));
        assert!(node.commands().iter().any(|command| {
            matches!(command, hydracache::RaftMetadataCommand::NodeLeft { node_id, .. }
                if *node_id == self.names[&self.a])
        }));
    }

    fn entry(&self, id: u64, index: u64) -> Entry {
        self.stores[&id]
            .retained_entries()
            .unwrap()
            .into_iter()
            .find(|entry| entry.index == index)
            .expect("entry in the retained log")
    }

    fn stop_a(&self) {
        self.raft.filters().isolate(self.a, [self.b, self.c]);
    }

    fn reopen(&mut self, id: u64) {
        self.stores.remove(&id);
        let path = self.log_dir.path().join(id.to_string());
        self.raft
            .reopen_node_store(id, || {
                let store = SledRaftLogStore::open(path)
                    .map_err(|error| CacheError::Backend(error.to_string()))?;
                self.stores.insert(id, store.clone());
                Ok(store)
            })
            .unwrap();
    }
}

fn drain_outbox(grid: &GridDriveHandles) -> GridRaftOutbox {
    let mut outbox = GridRaftOutbox::new(grid);
    outbox.reconcile_peers(&grid.raft.voter_ids().unwrap(), &grid.raft_peers);
    outbox.retry_local_removal(grid).unwrap();
    outbox
}

async fn dispatch_immediate_drain(grid: &GridDriveHandles) {
    tokio::time::timeout(
        Duration::from_secs(2),
        grid.drain_handoff.immediate_ready.notified(),
    )
    .await
    .expect("the immediate handoff must wake the worker without a tick");
    let mut outbox = GridRaftOutbox::new(grid);
    outbox.submit_immediate_drain(grid).unwrap();
    outbox.wait_idle().await;
}

struct ObservedDrainSink {
    tracking: DrainHandoffTransport,
    sink: Arc<dyn RaftMessageSink>,
}

#[async_trait::async_trait]
impl RaftMessageSink for ObservedDrainSink {
    async fn send(&self, message: RaftWireMessage) -> CacheResult<()> {
        let attempt = self.tracking.start(&message);
        DrainSendAttempt::complete(attempt, self.sink.send(message)).await
    }
}

fn refresh_removals(grid: &GridDriveHandles) {
    refresh_pending_voter_removals(
        &grid.last_materialized_member_voters,
        &grid.pending_voter_removals,
        &grid.raft.voter_ids().unwrap(),
        &grid.raft.members(),
    );
}

fn pending_removals(grid: &GridDriveHandles) -> BTreeSet<u64> {
    grid.pending_voter_removals.read().unwrap().clone()
}

fn is_kind(wire: &RaftWireMessage, kind: MessageType) -> bool {
    wire.decode().unwrap().get_msg_type() == kind
}

fn assert_voters<const N: usize>(raft: &NetworkedRaftRuntime, expected: [u64; N]) {
    let mut voters = raft.voter_ids().unwrap();
    voters.sort_unstable();
    assert_eq!(voters, expected);
}

fn immediate_drain_handle(
    grid: &GridDriveHandles,
    discovery: Arc<ChitchatDiscovery>,
) -> NetworkedGridHandle {
    let (shutdown, _) = watch::channel(false);
    let (drive_done, drive_drained) = std::sync::mpsc::channel();
    let (read_done, read_drained) = std::sync::mpsc::channel();
    drive_done.send(()).unwrap();
    read_done.send(()).unwrap();
    NetworkedGridHandle {
        node_id: grid.local_node_id.clone(),
        generation: grid.local_generation,
        raft_node_id: grid.local_raft_node_id,
        raft_peers: grid.raft_peers.clone(),
        raft: grid.raft.clone(),
        _bridge: ClusterAdmissionBridge::new(discovery.clone(), grid.raft.clone()),
        discovery,
        _message_sink: grid.message_sink.clone(),
        network_sink: None,
        value_replica: Default::default(),
        owner_service: Default::default(),
        drive_diagnostics: grid.diagnostics.clone(),
        draining: grid.draining.clone(),
        drain_handoff: grid.drain_handoff.clone(),
        drain_remove_proposed: grid.drain_remove_proposed.clone(),
        raft_compaction_enabled: false,
        management_transport: Arc::new(HttpManagementPeerTransport::new(
            reqwest::Client::new(),
            ClusterRouteAuth::missing_provider(),
            false,
        )),
        shutdown,
        // The fixture only drives Raft on explicit calls.
        grid_drive_worker: Mutex::new(GridDriveWorker {
            task: tokio::spawn(async {}),
            drained: drive_drained,
        }),
        read_transport_worker: Mutex::new(ReadTransportWorker {
            task: tokio::spawn(async {}),
            drained: read_drained,
        }),
        _runtime: Some(DedicatedGridRuntime::new(
            tokio::runtime::Builder::new_current_thread()
                .build()
                .unwrap(),
        )),
    }
}

async fn spawn_drain_discovery(
    transport: &ChannelTransport,
    node: &ClusterNodeId,
    generation: u64,
    port: u16,
) -> Arc<ChitchatDiscovery> {
    Arc::new(
        ChitchatDiscovery::spawn_with_transport(
            ChitchatDiscoveryConfig::new(
                DEFAULT_CLUSTER_NAME,
                node.clone(),
                ClusterGeneration::new(generation),
                ([127, 0, 0, 1], port).into(),
            )
            .gossip_interval(Duration::from_millis(20))
            .failure_detector_config(chitchat::FailureDetectorConfig {
                initial_interval: Duration::from_millis(100),
                ..Default::default()
            }),
            transport,
        )
        .await
        .unwrap(),
    )
}

async fn announce_drain_member(
    observer: &ChitchatDiscovery,
    remote: &ChitchatDiscovery,
    candidate: ClusterCandidate,
) {
    remote.announce(candidate.clone()).await.unwrap();
    remote
        .gossip_once(observer.chitchat_id().gossip_advertise_addr)
        .unwrap();
    tokio::time::timeout(Duration::from_secs(2), async {
        loop {
            if observer
                .try_drain_peer_observations()
                .is_some_and(|members| {
                    members.get(&candidate.node_id)
                        == Some(&DrainPeerObservation::Live {
                            generation: candidate.generation,
                            ineligible: false,
                        })
                })
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("the announcement should reach the failure detector");
}

async fn assert_dns_drain_transfer(immediate: bool, use_bind: bool) {
    let mut group = DrainCluster::with_named_voters(["demo-0", "demo-1", "demo-2"], 3).await;
    let (mut grid, sink) = group.grid(group.a);
    let (a, b) = (group.a, group.b);
    let mut config = super::tests::dns_seed_member_config();
    config.node_id = Some(group.names[&a].as_str().to_owned());
    config.cluster_advertise_addr = Some(format!("{}.demo-headless:7000", group.names[&a]));
    let topology = raft_topology(&config, group.names[&a].clone(), a).unwrap();
    let transport_endpoint = format!("{}.demo-headless:7000", group.names[&b]);
    assert_eq!(topology.peers[&b].endpoint, transport_endpoint);
    grid.local_endpoint = config.cluster_advertise_endpoint();
    *grid.raft_peers.write().unwrap() = (*topology.peers).clone();

    let transport = ChannelTransport::default();
    let observer = spawn_drain_discovery(&transport, &group.names[&a], 1, 47_101).await;
    let remote = spawn_drain_discovery(&transport, &group.names[&b], 1, 47_102).await;
    let advertised = if use_bind {
        config.cluster_addr.to_string()
    } else {
        "192.0.2.10:7000".to_owned()
    };
    announce_drain_member(
        &observer,
        &remote,
        ClusterCandidate::member(group.names[&b].clone())
            .generation(ClusterGeneration::new(1))
            .endpoints(ClusterEndpoints::new().control(advertised)),
    )
    .await;
    group.leave_a().await;
    if immediate {
        let handle = immediate_drain_handle(&grid, observer);
        handle.begin_drain();
        dispatch_immediate_drain(&grid).await;
    } else {
        grid.drain_peer_observations = Arc::new(move || observer.try_drain_peer_observations());
        drive_once_and_deliver(&grid).await.unwrap();
    }
    assert_eq!(
        grid.raft_peers.read().unwrap()[&b].endpoint,
        transport_endpoint
    );
    assert!(
        sink.messages().iter().any(|wire| {
            wire.from == a && wire.to == b && is_kind(wire, MessageType::MsgTimeoutNow)
        }),
        "expected MsgTimeoutNow for the DNS transport peer"
    );
}

#[tokio::test]
async fn f1c_dns_transport_immediate_drain_with_bind_address() {
    assert_dns_drain_transfer(true, true).await;
}

#[tokio::test]
async fn f1c_dns_transport_immediate_drain_with_ip_address() {
    assert_dns_drain_transfer(true, false).await;
}

#[tokio::test]
async fn f1c_dns_transport_on_drive_tick_with_bind_address() {
    assert_dns_drain_transfer(false, true).await;
}

#[tokio::test]
async fn f1c_dns_transport_on_drive_tick_with_ip_address() {
    assert_dns_drain_transfer(false, false).await;
}

#[tokio::test]
async fn f1c_busy_detector_does_not_skip_immediate_handoff() {
    let mut group = DrainCluster::new().await;
    let (a, b) = (group.a, group.b);
    let (grid, sink) = group.grid_with_handoff(a);
    let transport = ChannelTransport::default();
    let discovery = spawn_drain_discovery(&transport, &group.names[&a], 1, 47_101).await;
    group.leave_a().await;
    let handle = immediate_drain_handle(&grid, discovery.clone());
    discovery
        .with_detector_locked(|| {
            assert!(discovery.try_drain_peer_observations().is_none());
            handle.begin_drain();
        })
        .await;
    dispatch_immediate_drain(&grid).await;
    assert!(handle.wait_for_drain_ready(Duration::ZERO));
    let [timeout]: [_; 1] = sink
        .messages()
        .try_into()
        .expect("expected the first transfer attempt before stopping");
    assert_eq!((timeout.from, timeout.to), (a, b));
    assert!(is_kind(&timeout, MessageType::MsgTimeoutNow));
}

#[tokio::test]
async fn f1c_free_detector_without_announcements_does_not_skip_immediate_handoff() {
    let mut group = DrainCluster::new().await;
    let (a, b) = (group.a, group.b);
    let (grid, sink) = group.grid_with_handoff(a);
    let transport = ChannelTransport::default();
    let observer = spawn_drain_discovery(&transport, &group.names[&a], 1, 47_101).await;
    group.leave_a().await;
    let observations = observer.try_drain_peer_observations().unwrap();
    assert!(!observations.contains_key(&group.names[&b]));
    assert!(!observations.contains_key(&group.names[&group.c]));
    let handle = immediate_drain_handle(&grid, observer);
    handle.begin_drain();
    dispatch_immediate_drain(&grid).await;
    assert!(handle.wait_for_drain_ready(Duration::ZERO));
    let [timeout]: [_; 1] = sink
        .messages()
        .try_into()
        .expect("expected a transfer with neither remote node observed");
    assert_eq!((timeout.from, timeout.to), (a, b));
    assert!(is_kind(&timeout, MessageType::MsgTimeoutNow));
}

async fn assert_drain_with_dead_generation(dead_generation: u64, expect_dead_excluded: bool) {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    let (grid, sink) = group.grid(a);
    let transport = ChannelTransport::default();
    let observer = spawn_drain_discovery(&transport, &group.names[&a], 1, 47_101).await;
    let dead = spawn_drain_discovery(&transport, &group.names[&b], dead_generation, 47_103).await;
    let generation = ClusterGeneration::new(dead_generation);
    let endpoint = grid.raft_peers.read().unwrap()[&b].endpoint.clone();
    announce_drain_member(
        &observer,
        &dead,
        ClusterCandidate::member(group.names[&b].clone())
            .generation(generation)
            .endpoints(ClusterEndpoints::new().control(endpoint)),
    )
    .await;
    drop(dead);
    tokio::time::timeout(Duration::from_secs(10), async {
        while observer
            .generation_death(&group.names[&b], generation)
            .is_none()
        {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    })
    .await
    .expect("the detector must declare the advertised generation dead");
    assert!(grid.raft.members().iter().any(|member| {
        member.node_id == group.names[&b] && member.generation == ClusterGeneration::new(1)
    }));

    let remote = spawn_drain_discovery(&transport, &group.names[&c], 1, 47_102).await;
    let endpoint = grid.raft_peers.read().unwrap()[&c].endpoint.clone();
    announce_drain_member(
        &observer,
        &remote,
        ClusterCandidate::member(group.names[&c].clone())
            .generation(ClusterGeneration::new(1))
            .endpoints(ClusterEndpoints::new().control(endpoint)),
    )
    .await;
    group.leave_a().await;
    immediate_drain_handle(&grid, observer).begin_drain();
    dispatch_immediate_drain(&grid).await;
    let [timeout]: [_; 1] = sink
        .messages()
        .try_into()
        .expect("expected a transfer to an eligible successor");
    assert_eq!(
        (timeout.from, timeout.to),
        (a, if expect_dead_excluded { c } else { b })
    );
    assert!(is_kind(&timeout, MessageType::MsgTimeoutNow));
}

#[tokio::test]
async fn f1c_immediate_drain_excludes_dead_applied_generation() {
    assert_drain_with_dead_generation(1, true).await;
}

#[tokio::test]
async fn f1c_immediate_drain_excludes_an_applied_generation_older_than_the_dead_one() {
    assert_drain_with_dead_generation(2, true).await;
}

#[tokio::test]
async fn f1c_immediate_drain_accepts_newer_applied_generation_than_dead() {
    assert_drain_with_dead_generation(0, false).await;
}

#[tokio::test]
async fn f1c_immediate_drain_excludes_new_generation_until_applied() {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    let (grid, sink) = group.grid(a);
    let transport = ChannelTransport::default();
    let observer = spawn_drain_discovery(&transport, &group.names[&a], 1, 47_101).await;
    let remote = spawn_drain_discovery(&transport, &group.names[&b], 2, 47_102).await;
    let endpoint = grid.raft_peers.read().unwrap()[&b].endpoint.clone();
    announce_drain_member(
        &observer,
        &remote,
        ClusterCandidate::member(group.names[&b].clone())
            .generation(ClusterGeneration::new(2))
            .endpoints(ClusterEndpoints::new().control(endpoint)),
    )
    .await;
    group.leave_a().await;
    assert!(grid.raft.members().iter().any(|member| {
        member.node_id == group.names[&b] && member.generation == ClusterGeneration::new(1)
    }));
    immediate_drain_handle(&grid, observer).begin_drain();
    dispatch_immediate_drain(&grid).await;
    let [timeout]: [_; 1] = sink
        .messages()
        .try_into()
        .expect("expected the eligible successor");
    assert_eq!((timeout.from, timeout.to), (a, c));
    assert!(is_kind(&timeout, MessageType::MsgTimeoutNow));
}

#[tokio::test(start_paused = true)]
async fn plan027_drain_lagging_first_voter() {
    f1c_drain_handoff_with_lag(false).await;
}

#[tokio::test(start_paused = true)]
async fn f1c_drain_unreachable_up_to_date_voter() {
    f1c_drain_handoff_with_lag(true).await;
}

async fn f1c_drain_handoff_with_lag(ready_voter_unreachable: bool) {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    let (mut outgoing, sink) = group.grid(a);
    if ready_voter_unreachable {
        let mut observations = (outgoing.drain_peer_observations)().unwrap();
        observations.insert(
            group.names[&c].clone(),
            DrainPeerObservation::Dead(ClusterGeneration::new(1)),
        );
        outgoing.drain_peer_observations = Arc::new(move || Some(observations.clone()));
    }
    let filters = group.raft.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .from(a)
            .to(b)
            .message_type(MessageType::MsgAppend)
            .action(RaftFilterAction::Hold),
    );
    let leave = group.leave_a().await;
    group.assert_leave_applied(c, leave);
    let last = group.raft.node(a).snapshot().last_log_index;
    assert!(group.raft.node(b).snapshot().last_log_index < last);
    assert!(group.raft.delivered().iter().any(|wire| {
        let msg = wire.decode().unwrap();
        msg.from == c
            && msg.to == a
            && msg.get_msg_type() == MessageType::MsgAppendResponse
            && !msg.reject
            && msg.index == last
    }));
    assert_voters(&outgoing.raft, [a, b, c]);

    drain_outbox(&outgoing).wait_idle().await;
    let sent = sink.messages();
    if !ready_voter_unreachable {
        let [timeout] = sent.as_slice() else {
            panic!("expected an immediate transfer to the ready voter");
        };
        assert_eq!((timeout.from, timeout.to), (a, c));
        assert!(is_kind(timeout, MessageType::MsgTimeoutNow));
        group.raft.drain_until_idle(sent);
        assert_eq!(group.raft.leader_id(), Some(c));
        return;
    }
    assert!(sent
        .iter()
        .any(|wire| wire.to == b && is_kind(wire, MessageType::MsgAppend)));
    assert!(sent
        .iter()
        .all(|wire| !is_kind(wire, MessageType::MsgTimeoutNow)));
    group.raft.drain_until_idle(sent);

    let append = filters
        .release_held()
        .into_iter()
        .find(|wire| {
            wire.decode()
                .unwrap()
                .entries
                .iter()
                .any(|entry| entry.index == last)
        })
        .expect("A sent the missing entry to B");
    filters.recover();
    filters.add_filter(
        RaftPacketFilter::new()
            .from(b)
            .to(a)
            .message_type(MessageType::MsgAppendResponse)
            .action(RaftFilterAction::Hold),
    );
    filters.add_filter(
        RaftPacketFilter::new()
            .from(a)
            .message_type(MessageType::MsgTimeoutNow)
            .action(RaftFilterAction::Hold),
    );
    group.raft.drain_until_idle([append]);
    assert_eq!(group.raft.node(b).snapshot().last_log_index, last);
    let withheld = filters.release_held();
    assert!(
        withheld
            .iter()
            .all(|wire| is_kind(wire, MessageType::MsgAppendResponse)),
        "transfer fired before B's ACK"
    );
    let ack = withheld
        .into_iter()
        .find(|wire| {
            let msg = wire.decode().unwrap();
            !msg.reject && msg.index == last
        })
        .expect("B acknowledged the missing log suffix");
    // Keep holding TimeoutNow, but allow this exact successful acknowledgement through.
    let outbound = group.raft.node(a).step(ack).unwrap();
    group.raft.drain_until_idle(outbound);
    let held = filters.release_held();
    let [timeout] = held.as_slice() else {
        panic!("expected exactly one transfer packet: {held:?}")
    };
    assert_eq!((timeout.from, timeout.to), (a, b));
    assert!(is_kind(timeout, MessageType::MsgTimeoutNow));
}

#[tokio::test(start_paused = true)]
async fn f1c_drain_waits_without_an_eligible_successor() {
    let mut group = DrainCluster::new().await;
    let (mut outgoing, sink) = group.grid(group.a);
    group.leave_a().await;
    let before = outgoing.raft.snapshot();
    let observations = group
        .names
        .values()
        .cloned()
        .map(|name| (name, DrainPeerObservation::Dead(ClusterGeneration::new(1))))
        .collect::<DrainPeerObservations>();
    outgoing.drain_peer_observations = Arc::new(move || Some(observations.clone()));
    drain_outbox(&outgoing).wait_idle().await;
    assert!(sink.messages().is_empty());
    assert_eq!(outgoing.raft.leader_id(), Some(group.a));
    assert_eq!(
        outgoing.raft.snapshot().last_log_index,
        before.last_log_index
    );
    assert!(!outgoing.drain_remove_proposed.load(Ordering::SeqCst));
}

#[tokio::test(start_paused = true)]
async fn plan027_drain_timeout_now_lost() {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    let (outgoing, sink) = group.grid(a);
    assert!(!local_voter_drain_ready(&[a, b, c], a, true, 2));
    let leave = group.leave_a().await;
    for id in [b, c] {
        group.assert_leave_applied(id, leave);
    }
    let term = outgoing.raft.snapshot().term;
    assert_voters(&outgoing.raft, [a, b, c]);
    let filters = group.raft.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .from(a)
            .to(b)
            .message_type(MessageType::MsgTimeoutNow)
            .action(RaftFilterAction::Drop),
    );
    drain_outbox(&outgoing).wait_idle().await;
    group.raft.drain_until_idle(sink.messages());
    let dropped = filters.dropped();
    let [timeout] = dropped.as_slice() else {
        panic!("expected one lost transfer: {dropped:?}")
    };
    assert_eq!((timeout.from, timeout.to), (a, b));
    assert!(is_kind(timeout, MessageType::MsgTimeoutNow));
    assert_eq!(group.raft.node(b).leader_id(), Some(a));
    assert_eq!(group.raft.node(c).leader_id(), Some(a));
    assert_eq!(group.raft.leader_id(), Some(a));
    assert!(local_voter_drain_ready(
        &outgoing.raft.voter_ids().unwrap(),
        a,
        false,
        2
    ));

    group.stop_a();
    let delivered = group.raft.delivered().len();
    let ticks = (1..=10)
        .find(|_| {
            group.raft.tick_node(b);
            group.raft.node(b).leader_id() == Some(b)
        })
        .expect("ordinary election within the fixture's randomized election window");
    let recovery = &group.raft.delivered()[delivered..];
    assert!(recovery.iter().any(|wire| {
        let msg = wire.decode().unwrap();
        msg.from == b && msg.to == c && msg.get_msg_type() == MessageType::MsgRequestPreVote
    }));
    assert!(recovery.iter().any(|wire| {
        let msg = wire.decode().unwrap();
        msg.from == b
            && msg.to == c
            && msg.get_msg_type() == MessageType::MsgRequestVote
            && msg.context.is_empty()
            && msg.term == term + 1
    }));
    assert!(recovery
        .iter()
        .all(|wire| !is_kind(wire, MessageType::MsgTimeoutNow)));
    assert!((5..=9).contains(&ticks));
    group.raft.tick_node(b);
    assert_eq!(group.raft.node(c).leader_id(), Some(b));
    for id in [b, c] {
        let progress = group.raft.node(id).snapshot();
        assert_eq!(progress.term, term + 1);
        assert!(progress.applied_index > leave);
        assert_eq!(progress.commit_index, progress.applied_index);
    }
    eprintln!("readiness allowed A to stop in term {term}; B elected after {ticks} logical ticks");
}

async fn f1d_handle(group: &DrainCluster, grid: &GridDriveHandles) -> NetworkedGridHandle {
    grid.draining.store(false, Ordering::SeqCst);
    let transport = ChannelTransport::default();
    let discovery = spawn_drain_discovery(&transport, &group.names[&group.a], 1, 47_101).await;
    immediate_drain_handle(grid, discovery)
}

#[tokio::test]
async fn f1d_immediate_path_waits_for_its_timeout_now() {
    let mut group = DrainCluster::new().await;
    let (grid, sink) = group.grid_with_handoff(group.a);
    group.leave_a().await;
    let handle = f1d_handle(&group, &grid).await;
    handle.begin_drain();
    let now = Instant::now();
    let deadline = now + Duration::from_millis(200);
    assert!(sink.messages().is_empty());
    assert!(!handle.drain_ready_at(now, deadline));

    dispatch_immediate_drain(&grid).await;
    assert!(sink
        .messages()
        .iter()
        .any(|wire| is_kind(wire, MessageType::MsgTimeoutNow)));
    assert!(handle.drain_ready_at(now, deadline));
}

#[tokio::test]
async fn f1d_tick_queued_timeout_now_keeps_leader_from_stopping() {
    let mut group = DrainCluster::new().await;
    let (grid, sink) = group.grid_with_handoff(group.a);
    group.leave_a().await;
    let handle = f1d_handle(&group, &grid).await;
    // Let the tick win after draining is published and before the immediate path runs.
    handle.publish_draining();
    let mut outbox = GridRaftOutbox::new(&grid);
    drive_grid_once(&grid, &[], &mut outbox).unwrap();
    let now = Instant::now();
    let deadline = now + Duration::from_millis(200);
    assert!(sink.messages().is_empty(), "the sender task has not run");
    assert!(!handle.drain_ready_at(now, deadline));

    outbox.wait_idle().await;
    assert!(sink
        .messages()
        .iter()
        .any(|wire| is_kind(wire, MessageType::MsgTimeoutNow)));
    assert!(handle.drain_ready_at(now, deadline));
}

#[tokio::test]
async fn f1d_waits_for_both_lagging_successors_then_counts_handler_send() {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    let (grid, sink) = group.grid_with_handoff(a);
    group.leave_a().await;
    let mut extra = std::pin::pin!(grid.raft.join_member(ClusterCandidate::member("extra")));
    assert!(futures_util::poll!(extra.as_mut()).is_pending());
    let appends = grid.raft.take_outbound_messages();
    let last = grid.raft.snapshot().last_log_index;
    assert!(group.raft.node(b).snapshot().last_log_index < last);
    assert!(group.raft.node(c).snapshot().last_log_index < last);

    let handle = f1d_handle(&group, &grid).await;
    handle.publish_draining();
    drain_outbox(&grid).wait_idle().await;
    let now = Instant::now();
    let deadline = now + Duration::from_millis(200);
    let sent = sink.messages();
    assert!(sent
        .iter()
        .any(|wire| wire.to == b && is_kind(wire, MessageType::MsgAppend)));
    assert!(sent
        .iter()
        .all(|wire| !is_kind(wire, MessageType::MsgTimeoutNow)));
    assert!(
        !handle.drain_ready_at(now, deadline),
        "an append cannot complete the handoff"
    );

    let append = appends
        .into_iter()
        .find(|wire| {
            wire.to == b
                && wire
                    .decode()
                    .unwrap()
                    .entries
                    .iter()
                    .any(|entry| entry.index == last)
        })
        .unwrap();
    let ack = group
        .raft
        .node(b)
        .step(append)
        .unwrap()
        .into_iter()
        .find(|wire| {
            let message = wire.decode().unwrap();
            message.get_msg_type() == MessageType::MsgAppendResponse
                && !message.reject
                && message.index == last
        })
        .unwrap();
    let (handler, _, _reads) = test_raft_handler(
        group.names[&a].clone(),
        a,
        grid.raft.clone(),
        grid.raft_peers.clone(),
        grid.message_sink.clone(),
    );
    let request = ClusterOpaqueMessage::new(
        group.names[&b].to_string(),
        group.names[&a].to_string(),
        ack.term,
        ack.payload,
    );
    handler
        .handle(ClusterRoute::RaftAppend, request)
        .await
        .unwrap();
    assert!(sink
        .messages()
        .iter()
        .any(|wire| is_kind(wire, MessageType::MsgTimeoutNow)));
    assert!(handle.drain_ready_at(now, deadline));
}

#[derive(Default)]
struct FailTimeoutNow {
    started: tokio::sync::Notify,
    finish: tokio::sync::Notify,
}

#[async_trait::async_trait]
impl RaftMessageSink for FailTimeoutNow {
    async fn send(&self, message: RaftWireMessage) -> CacheResult<()> {
        if is_kind(&message, MessageType::MsgTimeoutNow) {
            self.started.notify_one();
            self.finish.notified().await;
            return Err(CacheError::Backend("fixture send failed".to_owned()));
        }
        Ok(())
    }
}

#[tokio::test]
async fn f1d_failed_send_counts_once_it_finishes() {
    let mut group = DrainCluster::new().await;
    let (mut grid, _) = group.grid(group.a);
    let sender = Arc::new(FailTimeoutNow::default());
    grid.message_sink = Arc::new(ObservedDrainSink {
        tracking: DrainHandoffTransport {
            raft: grid.raft.clone(),
            handoff: grid.drain_handoff.clone(),
        },
        sink: sender.clone(),
    });
    group.leave_a().await;
    let handle = f1d_handle(&group, &grid).await;
    handle.publish_draining();
    let mut outbox = drain_outbox(&grid);
    tokio::time::timeout(Duration::from_secs(2), sender.started.notified())
        .await
        .unwrap();

    let now = Instant::now();
    let deadline = now + Duration::from_millis(200);
    assert!(
        !handle.drain_ready_at(now, deadline),
        "a pending send is still in flight"
    );
    sender.finish.notify_one();
    outbox.wait_idle().await;
    assert!(handle.drain_ready_at(now, deadline));
}

#[tokio::test]
async fn f1d_no_eligible_target_uses_previous_readiness_at_window_end() {
    let mut group = DrainCluster::new().await;
    let (grid, sink) = group.grid(group.a);
    group.leave_a().await;
    grid.raft_peers.write().unwrap().clear();
    let handle = f1d_handle(&group, &grid).await;
    handle.begin_drain();
    let now = Instant::now();
    let deadline = now + Duration::from_millis(200);
    assert!(!handle.drain_ready_at(now, deadline));
    assert!(handle.drain_ready_at(deadline, deadline));
    assert!(sink.messages().is_empty());
}

#[tokio::test]
async fn f1d_small_remaining_budget_waits_for_only_its_tenth() {
    let mut group = DrainCluster::new().await;
    let (grid, _) = group.grid(group.a);
    group.leave_a().await;
    grid.raft_peers.write().unwrap().clear();
    let handle = f1d_handle(&group, &grid).await;
    handle.begin_drain();
    let budget = Duration::from_millis(120);
    let start = Instant::now();
    assert!(handle.wait_for_drain_ready(budget));
    let elapsed = start.elapsed();
    assert!(
        elapsed >= budget / 10 && elapsed < budget,
        "elapsed {elapsed:?}"
    );
}

#[tokio::test]
async fn f1d_follower_can_stop_without_waiting_for_a_send() {
    let mut group = DrainCluster::new().await;
    let (grid, _sink) = group.grid(group.a);
    group.leave_a().await;
    let transfer = grid.raft.transfer_leadership(group.b).unwrap();
    group.raft.drain_until_idle(transfer);
    assert_eq!(grid.raft.leader_id(), Some(group.b));
    assert_voters(&grid.raft, [group.a, group.b, group.c]);

    let handle = f1d_handle(&group, &grid).await;
    handle.publish_draining();
    let now = Instant::now();
    assert!(handle.drain_ready_at(now, now + Duration::from_millis(200)));
}

#[tokio::test]
async fn f1d_leadership_loss_releases_a_pending_wait() {
    let mut group = DrainCluster::new().await;
    let (grid, _sink) = group.grid(group.a);
    group.leave_a().await;
    let handle = f1d_handle(&group, &grid).await;
    handle.publish_draining();
    let now = Instant::now();
    let deadline = now + Duration::from_millis(200);
    assert!(!handle.drain_ready_at(now, deadline));

    let transfer = grid.raft.transfer_leadership(group.b).unwrap();
    group.raft.drain_until_idle(transfer);
    assert_eq!(grid.raft.leader_id(), Some(group.b));
    assert!(handle.drain_ready_at(now, deadline));
}

#[tokio::test]
async fn f1d_applied_local_voter_removal_releases_a_pending_wait() {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    let (grid, _sink) = group.grid(a);
    group.leave_a().await;
    let handle = f1d_handle(&group, &grid).await;
    handle.publish_draining();
    let now = Instant::now();
    let deadline = now + Duration::from_millis(200);
    assert!(!handle.drain_ready_at(now, deadline));

    group.raft.propose_remove_voter(a, a).unwrap();
    assert_voters(&grid.raft, [b, c]);
    assert!(handle.drain_ready_at(now, deadline));
}

#[test]
fn f1d_handoff_window_is_bounded_by_all_three_limits() {
    assert_eq!(
        drain_handoff_wait_budget(Duration::from_secs(8), Duration::from_millis(250)),
        Duration::from_millis(200)
    );
    assert_eq!(
        drain_handoff_wait_budget(Duration::from_secs(8), Duration::from_millis(100)),
        Duration::from_millis(100)
    );
    assert_eq!(
        drain_handoff_wait_budget(Duration::from_millis(45), Duration::from_millis(250)),
        Duration::from_micros(4500)
    );
}

#[derive(Clone, Copy, Debug)]
enum RemovalInterruption {
    PendingConfChange,
    LeaderChangeBeforeCommit,
}

struct RemovalRequest {
    peer: RaftHttpTestPeer,
    wire: Mutex<Option<RaftWireMessage>>,
}

#[async_trait::async_trait]
impl RaftMessageSink for RemovalRequest {
    async fn send(&self, wire: RaftWireMessage) -> CacheResult<()> {
        assert!(self.wire.lock().unwrap().replace(wire.clone()).is_none());
        self.peer.send(wire).await
    }
}

// Keep the handler's HTTP response pending until the test finishes each
// outgoing delivery or reports a transport error.
struct RemovalReplication {
    sends: mpsc::UnboundedSender<(
        RaftWireMessage,
        tokio::sync::oneshot::Sender<CacheResult<()>>,
    )>,
}

#[async_trait::async_trait]
impl RaftMessageSink for RemovalReplication {
    async fn send(&self, wire: RaftWireMessage) -> CacheResult<()> {
        let (reply, result) = tokio::sync::oneshot::channel();
        self.sends.send((wire, reply)).unwrap();
        result.await.unwrap()
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_drain_remove_ack_without_apply() {
    for interruption in [
        RemovalInterruption::PendingConfChange,
        RemovalInterruption::LeaderChangeBeforeCommit,
    ] {
        check_removal_interruption(interruption).await;
    }
}

async fn check_removal_interruption(interruption: RemovalInterruption) {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    let (mut outgoing, _) = group.grid(a);
    let (grid_b, sink_b) = group.grid(b);
    let (grid_c, sink_c) = group.grid(c);
    let leave = group.leave_a().await;
    group.raft.request_leadership_transfer(a, b).unwrap();
    group.raft.tick_node(b);
    assert_eq!(group.raft.leader_id(), Some(b));
    assert_eq!(outgoing.raft.leader_id(), Some(b));
    assert_eq!(
        grid_b.raft.snapshot().applied_index,
        grid_b.raft.snapshot().last_log_index
    );
    let filters = group.raft.filters();
    let old = grid_b.raft.snapshot();
    let deliver = matches!(interruption, RemovalInterruption::PendingConfChange);
    if deliver {
        filters.add_filter(
            RaftPacketFilter::new()
                .recv(b)
                .message_type(MessageType::MsgAppendResponse)
                .action(RaftFilterAction::Hold),
        );
        // An AddNode for an existing voter occupies the configuration slot
        // without altering the quorum when released.
        group.raft.propose_add_voter(b, c).unwrap();
        assert_eq!(
            group.entry(b, old.last_log_index + 1).get_entry_type(),
            EntryType::EntryConfChange
        );
        assert_eq!(grid_b.raft.snapshot().applied_index, old.applied_index);
        assert!(filters
            .held()
            .iter()
            .any(|wire| is_kind(wire, MessageType::MsgAppendResponse)));
    }

    let request_index = grid_b.raft.snapshot().last_log_index + 1;
    let (sends, mut replication) = mpsc::unbounded_channel();
    let (peer, _read_transport) = RaftHttpTestPeer::new(
        b,
        grid_b.raft.clone(),
        group.names.clone(),
        Arc::new(RemovalReplication { sends }),
    );
    let request_sink = Arc::new(RemovalRequest {
        peer,
        wire: Mutex::new(None),
    });
    outgoing.message_sink = request_sink.clone();
    let mut outbox = drain_outbox(&outgoing);
    let mut request = outbox.removal_task().expect("own-voter removal task");
    let (first_append, reply) = tokio::select! {
        result = &mut request => panic!("handler replied before replication: {result:?}"),
        send = replication.recv() => send.unwrap(),
    };
    assert!(futures_util::poll!(&mut request).is_pending());
    assert!(outgoing.drain_remove_proposed.load(Ordering::SeqCst));
    let sent = request_sink.wire.lock().unwrap().take().unwrap();
    assert_eq!((sent.from, sent.to), (a, b));
    let proposal = sent.decode().unwrap();
    assert_eq!(proposal.get_msg_type(), MessageType::MsgPropose);
    let [requested] = proposal.entries.as_slice() else {
        panic!("expected exactly one ConfChange");
    };
    assert_eq!(requested.get_entry_type(), EntryType::EntryConfChange);
    assert_eq!(first_append.from, b);
    assert!(is_kind(&first_append, MessageType::MsgAppend));
    assert!(first_append
        .decode()
        .unwrap()
        .entries
        .iter()
        .any(|entry| entry.index == request_index));
    assert_eq!(grid_b.raft.snapshot().commit_index, old.commit_index);
    assert_eq!(grid_b.raft.snapshot().applied_index, old.applied_index);
    assert_voters(&grid_b.raft, [a, b, c]);
    let attempted = group.entry(b, request_index);
    if deliver {
        // The extra ConfChange had already reached the followers. Deliver the
        // leader's new appends and the followers' responses before returning OK.
        let acks = filters.release_held();
        filters.recover();
        group.raft.drain_until_idle(acks);
    }
    let mut destinations = BTreeSet::new();
    let mut finish_send = |group: &mut DrainCluster,
                           wire: RaftWireMessage,
                           reply: tokio::sync::oneshot::Sender<_>| {
        if wire
            .decode()
            .unwrap()
            .entries
            .iter()
            .any(|entry| entry.index == request_index)
        {
            destinations.insert(wire.to);
        }
        if deliver {
            group.raft.drain_until_idle([wire]);
            reply.send(Ok(())).unwrap();
        } else {
            reply
                .send(Err(CacheError::Backend(
                    "test transport lost the append".into(),
                )))
                .unwrap();
        }
    };
    finish_send(&mut group, first_append, reply);
    let result = loop {
        tokio::select! {
            result = &mut request => break result.unwrap(),
            send = replication.recv() => {
                let (wire, reply) = send.unwrap();
                finish_send(&mut group, wire, reply);
            }
        }
    };
    assert_eq!(destinations, BTreeSet::from([a, c]));
    let (survivor, next_sink, leader) = match interruption {
        RemovalInterruption::PendingConfChange => {
            result.expect("HTTP ACK after successful outbound deliveries");
            assert!(outgoing.drain_remove_proposed.load(Ordering::SeqCst));
            assert_eq!(attempted.get_entry_type(), EntryType::EntryNormal);
            assert!(
                attempted.data.is_empty(),
                "pending ConfChange replaced removal with a no-op"
            );
            group.raft.tick_node(b);
            assert!(group.raft.delivered().iter().any(|wire| {
                let message = wire.decode().unwrap();
                wire.from == c
                    && wire.to == b
                    && message.get_msg_type() == MessageType::MsgAppendResponse
                    && !message.reject
                    && message.index == request_index
            }));
            assert_eq!(grid_b.raft.snapshot().applied_index, request_index);
            assert_voters(&grid_b.raft, [a, b, c]);
            (grid_b, sink_b, b)
        }
        RemovalInterruption::LeaderChangeBeforeCommit => {
            let Err(CacheError::Backend(error)) = result else {
                panic!("expected the handler's HTTP failure: {result:?}");
            };
            assert_eq!(
                error,
                format!(
                    "one or more raft messages failed: {}",
                    CacheError::Backend(format!(
                        "raft peer {} rejected message with 500 Internal Server Error",
                        group.names[&b]
                    ))
                )
            );
            assert!(!outgoing.drain_remove_proposed.load(Ordering::SeqCst));
            assert_eq!(grid_b.raft.snapshot().commit_index, old.commit_index);
            assert_eq!(grid_b.raft.snapshot().applied_index, old.applied_index);
            assert_eq!(attempted.get_entry_type(), EntryType::EntryConfChange);
            assert_eq!(attempted.data, requested.data);
            for follower in [&outgoing, &grid_c] {
                assert!(follower.raft.snapshot().last_log_index < request_index);
            }
            // A can still vote for C before it stops. C and A have the same log,
            // while B alone has the uncommitted removal.
            group.raft.campaign(c);
            group.raft.tick_node(c);
            assert_eq!(group.raft.leader_id(), Some(c));
            assert_eq!(grid_b.raft.leader_id(), Some(c));
            let replacement = group.entry(b, request_index);
            assert_eq!(replacement.get_entry_type(), EntryType::EntryNormal);
            assert!(replacement.data.is_empty());
            assert_eq!(replacement.term, old.term + 1);
            (grid_c, sink_c, c)
        }
    };

    group.stop_a();
    group.assert_leave_applied(leader, leave);
    assert_voters(&survivor.raft, [a, b, c]);
    assert!(pending_removals(&survivor).is_empty());
    let before_retry = survivor.raft.snapshot().last_log_index;
    drive_once_and_deliver(&survivor).await.unwrap();
    assert_eq!(pending_removals(&survivor), BTreeSet::from([a]));
    let retried = group.entry(leader, before_retry + 1);
    assert_eq!(retried.get_entry_type(), EntryType::EntryConfChange);
    assert_eq!(retried.data, requested.data);
    group.raft.drain_until_idle(next_sink.messages());
    group.raft.tick_node(leader);
    for id in [b, c] {
        assert_voters(&group.raft.node(id), [b, c]);
        assert!(group.raft.node(id).snapshot().applied_index > request_index);
    }
    refresh_removals(&survivor);
    assert!(pending_removals(&survivor).is_empty());
    eprintln!(
        "{interruption:?}: request at index {request_index}, drain_remove_proposed={}, survivor applied removal at {}",
        outgoing.drain_remove_proposed.load(Ordering::SeqCst),
        before_retry + 1
    );
}

#[tokio::test(start_paused = true)]
async fn plan027_drain_restart_between_leave_and_remove() {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    let (grid_b, _) = group.grid(b);
    let (grid_c, _) = group.grid(c);
    let leave = group.leave_a().await;
    for grid in [grid_b, grid_c] {
        let id = grid.local_raft_node_id;
        group.assert_leave_applied(id, leave);
        assert_voters(&grid.raft, [a, b, c]);
        refresh_removals(&grid);
        assert_eq!(pending_removals(&grid), BTreeSet::from([a]));
        assert_eq!(grid.raft.snapshot().last_log_index, leave);
    }
    group.stop_a();
    for id in [b, c] {
        group.reopen(id);
        group.assert_leave_applied(id, leave);
        assert_eq!(
            group.entry(id, leave).get_entry_type(),
            EntryType::EntryNormal
        );
        assert_eq!(group.raft.node(id).snapshot().applied_index, leave);
        assert_voters(&group.raft.node(id), [a, b, c]);
        assert_eq!(group.raft.node(id).leader_id(), None);
    }

    let (grid_b, sink_b) = group.grid(b);
    let (grid_c, sink_c) = group.grid(c);
    let term = grid_b.raft.snapshot().term;
    group.raft.campaign(b);
    assert_eq!(grid_b.raft.leader_id(), Some(b));
    let mut offsets = [0, 0];
    // Ten base election timeouts with a working survivor quorum and reconciliation on each tick.
    for _ in 0..50 {
        for ((grid, sink), offset) in [(&grid_b, &sink_b), (&grid_c, &sink_c)]
            .into_iter()
            .zip(&mut offsets)
        {
            drive_once_and_deliver(grid).await.unwrap();
            let sent = sink.messages();
            group.raft.drain_until_idle(sent[*offset..].iter().cloned());
            *offset = sent.len();
            assert!(pending_removals(grid).is_empty());
            assert_voters(&grid.raft, [a, b, c]);
        }
    }
    for id in [b, c] {
        let progress = group.raft.node(id).snapshot();
        assert_eq!(progress.term, term + 1);
        assert_eq!(
            progress.applied_index,
            leave + 1,
            "only the new leader's no-op applied"
        );
        assert_eq!(progress.last_log_index, progress.applied_index);
    }
    eprintln!("after reopening both Sled logs and 50 reconciliation ticks per survivor, NodeLeft at {leave} has no corresponding voter removal");

    // The same absence from membership is legitimate between AddNode and admission.
    let mut joining = DrainCluster::new().await;
    let newcomer = ClusterNodeId::from("drain-joining");
    let id = raft_node_id(&newcomer);
    let (leader, sink) = joining.grid(joining.a);
    leader.draining.store(false, Ordering::SeqCst);
    joining.raft.propose_add_voter(joining.a, id).unwrap();
    assert!(leader.raft.voter_ids().unwrap().contains(&id));
    assert!(!leader
        .raft
        .members()
        .iter()
        .any(|member| member.node_id == newcomer));
    let index = leader.raft.snapshot().last_log_index;
    drive_once_and_deliver(&leader).await.unwrap();
    joining.raft.drain_until_idle(sink.messages());
    assert!(pending_removals(&leader).is_empty());
    assert_eq!(leader.raft.snapshot().last_log_index, index);
    joining
        .raft
        .join_member(joining.a, newcomer.as_str())
        .await
        .unwrap();
    assert!(leader
        .raft
        .members()
        .iter()
        .any(|member| member.node_id == newcomer));
    assert!(leader.raft.voter_ids().unwrap().contains(&id));
}

impl DrainCluster {
    async fn drive_removals(&mut self, grid: &GridDriveHandles, sink: &InMemoryRaftMessageSink) {
        let offset = sink.messages().len();
        drive_once_and_deliver(grid).await.unwrap();
        self.raft
            .drain_until_idle(sink.messages().into_iter().skip(offset));
    }
}

async fn readmit_a(group: &mut DrainCluster, leader: u64) {
    let node = group.raft.node(leader);
    let mut join = std::pin::pin!(node.join_member(
        ClusterCandidate::member(group.names[&group.a].clone())
            .generation(ClusterGeneration::new(2)),
    ));
    assert!(futures_util::poll!(join.as_mut()).is_pending());
    group.raft.drain_until_idle(node.take_outbound_messages());
    group.raft.tick_node(leader);
    assert_eq!(join.await.unwrap().generation, ClusterGeneration::new(2));
}

fn generation_a(group: &DrainCluster, id: u64) -> Option<ClusterGeneration> {
    group
        .raft
        .node(id)
        .members()
        .into_iter()
        .find(|member| member.node_id == group.names[&group.a])
        .map(|member| member.generation)
}

async fn deliver_delayed_proposal(group: &mut DrainCluster, wire: RaftWireMessage) -> u64 {
    let leader = group.raft.node(group.b);
    let index = leader.snapshot().last_log_index + 1;
    let data = wire.decode().unwrap().entries[0].data.clone();
    let sink = Arc::new(InMemoryRaftMessageSink::default());
    let (peer, _read_transport) =
        RaftHttpTestPeer::new(group.b, leader.clone(), group.names.clone(), sink.clone());
    peer.send(wire).await.unwrap();
    group.raft.drain_until_idle(sink.messages());
    group.raft.tick_node(group.b);
    assert!(leader.snapshot().applied_index >= index);
    assert_eq!(group.entry(group.b, index).data, data);
    eprintln!("delayed proposal committed and applied at index {index}");
    index
}

#[tokio::test(start_paused = true)]
async fn plan027_drain_delayed_remove_after_rejoin() {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    group.leave_a().await;
    group.raft.request_leadership_transfer(a, b).unwrap();
    group.raft.tick_node(b);
    let wire = group
        .raft
        .node(a)
        .request_remove_voter(a)
        .unwrap()
        .into_iter()
        .find(|wire| is_kind(wire, MessageType::MsgPropose))
        .unwrap();
    assert_eq!((wire.from, wire.to), (a, b));
    assert_eq!(
        wire.decode().unwrap().entries[0].get_entry_type(),
        EntryType::EntryConfChange
    );
    readmit_a(&mut group, b).await;
    assert_eq!(generation_a(&group, b), Some(ClusterGeneration::new(2)));
    assert_voters(&group.raft.node(b), [a, b, c]);

    let removal = deliver_delayed_proposal(&mut group, wire).await;
    // The red oracle expected the new generation to retain its vote.
    for id in [b, c] {
        assert_eq!(generation_a(&group, id), Some(ClusterGeneration::new(2)));
        assert_voters(&group.raft.node(id), [b, c]);
        assert_eq!(
            group.entry(id, removal).get_entry_type(),
            EntryType::EntryConfChange
        );
        group.reopen(id);
        assert_eq!(generation_a(&group, id), Some(ClusterGeneration::new(2)));
        assert_voters(&group.raft.node(id), [b, c]);
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_drain_delayed_node_left_removes_new_generation() {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    group.raft.request_leadership_transfer(a, b).unwrap();
    group.raft.tick_node(b);
    let (grid, sink) = group.grid(b);
    let outgoing = group.raft.node(a);
    let name = group.names[&a].clone();
    let mut leave = std::pin::pin!(outgoing.leave(&name, ClusterGeneration::new(1)));
    assert!(futures_util::poll!(leave.as_mut()).is_pending());
    let wire = outgoing
        .take_outbound_messages()
        .into_iter()
        .find(|wire| is_kind(wire, MessageType::MsgPropose))
        .unwrap();
    assert_eq!((wire.from, wire.to), (a, b));
    let entry = wire.decode().unwrap().entries.remove(0);
    assert_eq!(entry.get_entry_type(), EntryType::EntryNormal);
    assert!(std::str::from_utf8(&entry.data).unwrap().contains("|left|"));
    readmit_a(&mut group, b).await;
    assert_eq!(generation_a(&group, b), Some(ClusterGeneration::new(2)));
    assert_voters(&grid.raft, [a, b, c]);

    let delayed_leave = deliver_delayed_proposal(&mut group, wire).await;
    // The red oracle expected g+1 to survive the old, generationless proposal.
    assert_eq!(generation_a(&group, b), None);
    drive_once_and_deliver(&grid).await.unwrap();
    group.raft.drain_until_idle(sink.messages());
    group.raft.tick_node(b);
    group.drive_removals(&grid, &sink).await;
    drop(grid);
    for id in [b, c] {
        assert_eq!(
            group.entry(id, delayed_leave + 1).get_entry_type(),
            EntryType::EntryConfChange
        );
        assert_eq!(generation_a(&group, id), None);
        assert_voters(&group.raft.node(id), [b, c]);
        group.reopen(id);
        assert_eq!(generation_a(&group, id), None);
        assert_voters(&group.raft.node(id), [b, c]);
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_drain_live_removal_with_put_tail() {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    let (grid, sink) = group.grid(b);
    group.raft.request_leadership_transfer(a, b).unwrap();
    let leave = group.leave_a_at(b).await;
    group.stop_a();
    let filters = group.raft.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .from(c)
            .to(b)
            .message_type(MessageType::MsgAppendResponse)
            .action(RaftFilterAction::Hold),
    );
    let partition = hydracache::PartitionId::new(0);
    let epoch = grid.raft.metadata_snapshot().epoch;
    for version in 1..=5 {
        grid.raft
            .propose_value_prefix(hydracache::PartitionValuePrefix {
                partition,
                epoch,
                version,
                previous: [(version - 1) as u8; 32],
                digest: [version as u8; 32],
            })
            .unwrap();
    }
    group
        .raft
        .drain_until_idle(grid.raft.take_outbound_messages());
    let put_tail = grid.raft.snapshot().last_log_index;
    assert_eq!(put_tail, leave + 5);
    assert_eq!(grid.raft.snapshot().applied_index, leave);
    group.drive_removals(&grid, &sink).await;
    assert_eq!(grid.raft.snapshot().last_log_index, put_tail + 1);
    assert_eq!(
        group.entry(b, put_tail + 1).get_entry_type(),
        EntryType::EntryConfChange
    );
    let acks = filters.release_held();
    filters.recover();
    group.stop_a();
    group.raft.drain_until_idle(acks);
    group.raft.tick_node(b);
    assert_voters(&grid.raft, [b, c]);
    assert_eq!(grid.raft.snapshot().applied_index, put_tail + 1);
    assert_eq!(
        grid.raft.partition_snapshot().unwrap().value_prefixes[&partition].version,
        5
    );
}

/// A member that left can still be needed for the quorum while it returns.
/// Removing its vote right after the restart would strand the group.
#[tokio::test(start_paused = true)]
async fn plan027_drain_returning_voter_keeps_quorum_after_restart() {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    group.leave_a().await;
    group.raft.filters().isolate(c, [a, b]);
    for id in [a, b] {
        group.reopen(id);
    }
    group.raft.campaign(b);
    let (grid, sink) = group.grid(b);
    assert_eq!(grid.raft.leader_id(), Some(b));
    for _ in 0..3 {
        group.drive_removals(&grid, &sink).await;
        group.raft.tick_node(b);
    }
    assert_voters(&grid.raft, [a, b, c]);
    readmit_a(&mut group, b).await;
    for id in [a, b] {
        assert_eq!(generation_a(&group, id), Some(ClusterGeneration::new(2)));
        assert_voters(&group.raft.node(id), [a, b, c]);
    }
}
