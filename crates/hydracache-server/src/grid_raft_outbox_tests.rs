use super::drain_handoff_tests::DrainCluster;
use super::*;
use hydracache::ClusterControlPlane;
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter};
use raft::eraftpb::{EntryType, MessageType};
use std::collections::VecDeque;
use tokio::sync::Notify;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Schedule {
    Heartbeats,
    SharedOutbound,
    Membership,
    SelfRemoval,
    Snapshot,
}

struct Link {
    nodes: BTreeMap<u64, Arc<NetworkedRaftRuntime>>,
    leader: u64,
    slow: u64,
    healthy: u64,
    schedule: Schedule,
    entered: Notify,
    release: Notify,
    hold: AtomicBool,
    heartbeat_acks: AtomicU64,
    snapshot_feedback: Option<SnapshotDeliveryFeedback>,
}

impl Link {
    fn deliver(&self, wire: RaftWireMessage) -> CacheResult<()> {
        let mut pending = VecDeque::from([wire]);
        while let Some(wire) = pending.pop_front() {
            let decoded = wire.decode()?;
            if self.schedule == Schedule::Membership && has_conf_change(&decoded) {
                // Keep the membership change pending while observing the next tick.
                continue;
            }
            if wire.from == self.healthy
                && wire.to == self.leader
                && decoded.get_msg_type() == MessageType::MsgHeartbeatResponse
            {
                self.heartbeat_acks.fetch_add(1, Ordering::SeqCst);
            }
            pending.extend(self.nodes[&wire.to].step(wire)?);
        }
        Ok(())
    }

    async fn gate(&self) {
        self.entered.notify_one();
        if self.hold.swap(false, Ordering::SeqCst) {
            self.release.notified().await;
        }
    }
}

fn has_conf_change(message: &raft::eraftpb::Message) -> bool {
    message.entries.iter().any(|entry| {
        matches!(
            entry.get_entry_type(),
            EntryType::EntryConfChange | EntryType::EntryConfChangeV2
        )
    })
}

#[async_trait::async_trait]
impl RaftMessageSink for Link {
    async fn send(&self, wire: RaftWireMessage) -> CacheResult<()> {
        let decoded = wire.decode()?;
        if wire.to == self.slow {
            match self.schedule {
                Schedule::Heartbeats | Schedule::SharedOutbound
                    if decoded.get_msg_type() == MessageType::MsgHeartbeat =>
                {
                    self.gate().await;
                }
                Schedule::Membership if has_conf_change(&decoded) => self.gate().await,
                Schedule::Snapshot if decoded.get_msg_type() == MessageType::MsgSnapshot => {
                    let reservation = self
                        .snapshot_feedback
                        .as_ref()
                        .unwrap()
                        .try_reserve(wire.to)?;
                    self.gate().await;
                    let result = self.deliver(wire);
                    reservation.finish(result.is_ok());
                    return result;
                }
                _ => {}
            }
        }
        self.deliver(wire)
    }
}

struct RemovalReplication {
    link: Arc<Link>,
}

#[async_trait::async_trait]
impl RaftMessageSink for RemovalReplication {
    async fn send(&self, wire: RaftWireMessage) -> CacheResult<()> {
        if has_conf_change(&wire.decode()?) {
            self.link.gate().await;
            // Return a failed replication so the leader does not remove the
            // follower being observed or alter the topology under the test.
            return Err(CacheError::Backend(
                "held removal replication failed".into(),
            ));
        }
        self.link.deliver(wire)
    }
}

// Model the periodic scheduler with the production interval and drive pass.
// The yields delimit each paused-clock step even when a transport is held.
async fn periods(count: usize) {
    for _ in 0..count {
        tokio::time::advance(GRID_DRIVE_INTERVAL).await;
        for _ in 0..16 {
            tokio::task::yield_now().await;
        }
    }
}

tokio::task_local! {
    static FIXTURE_OUTBOUND: std::cell::RefCell<Option<RaftWireMessage>>;
}

pub(super) fn with_fixture_outbound(mut outbound: Vec<RaftWireMessage>) -> Vec<RaftWireMessage> {
    // Let the periodic phase own a real raft-rs snapshot that the fixture
    // extracts from step's Ready batch after the lagging follower rejects.
    if let Ok(Some(message)) = FIXTURE_OUTBOUND.try_with(|fixture| fixture.borrow_mut().take()) {
        outbound.push(message);
    }
    outbound
}

fn run_periodic(
    grid: Arc<GridDriveHandles>,
    snapshot: Option<RaftWireMessage>,
) -> tokio::task::JoinHandle<()> {
    tokio::spawn(
        FIXTURE_OUTBOUND.scope(std::cell::RefCell::new(snapshot), async move {
            let mut interval = grid_drive_interval();
            let mut outbox = GridRaftOutbox::new(&grid);
            loop {
                interval.tick().await;
                if let Err(error) = drive_grid_once(&grid, &[], &mut outbox) {
                    grid.diagnostics.record_drive_error(error.to_string());
                }
            }
        }),
    )
}

pub(super) fn prefix_digest(version: u64) -> [u8; 32] {
    let mut digest = [version as u8; 32];
    // Keep the shorter schedules' payloads and keep IDs unique after 255.
    for (byte, high) in digest[25..].iter_mut().zip(&version.to_le_bytes()[1..]) {
        *byte ^= high;
    }
    digest
}

pub(super) fn propose_prefix(raft: &NetworkedRaftRuntime, version: u64) {
    raft.propose_value_prefix(hydracache::PartitionValuePrefix {
        partition: hydracache::PartitionId::new(0),
        epoch: raft.metadata_snapshot().epoch,
        version,
        previous: prefix_digest(version - 1),
        digest: prefix_digest(version),
    })
    .unwrap();
}

async fn leave(group: &mut DrainCluster, id: u64) {
    let node = group.raft.node(group.a);
    let mut leave = std::pin::pin!(node.leave(&group.names[&id], ClusterGeneration::new(1)));
    assert!(futures_util::poll!(leave.as_mut()).is_pending());
    group.raft.drain_until_idle(node.take_outbound_messages());
    group.raft.tick_node(group.a);
    assert!(leave.await.unwrap().is_some());
}

struct Observation {
    heartbeats: u64,
    ticks: u64,
    commit_advanced: bool,
}

async fn observe(schedule: Schedule, hold: bool, count: usize) -> Observation {
    let mut group = DrainCluster::new().await;
    let (a, b, c) = (group.a, group.b, group.c);
    let (mut grid, _) = group.grid(a);
    grid.draining.store(false, Ordering::SeqCst);
    let leader = if schedule == Schedule::SelfRemoval {
        leave(&mut group, a).await;
        group.raft.request_leadership_transfer(a, b).unwrap();
        group.raft.tick_node(b);
        assert_eq!(grid.raft.leader_id(), Some(b));
        grid.draining.store(true, Ordering::SeqCst);
        b
    } else {
        a
    };
    if schedule == Schedule::Membership {
        leave(&mut group, b).await;
    }
    let nodes = [a, b, c]
        .into_iter()
        .map(|id| (id, group.raft.node(id)))
        .collect::<BTreeMap<_, _>>();
    let snapshot = (schedule == Schedule::Snapshot).then(|| prepare_snapshot(&mut group));
    let removal = schedule == Schedule::SelfRemoval;
    let link = Arc::new(Link {
        nodes: nodes.clone(),
        leader,
        slow: b,
        healthy: c,
        schedule,
        entered: Notify::new(),
        release: Notify::new(),
        hold: AtomicBool::new(hold),
        heartbeat_acks: AtomicU64::new(0),
        snapshot_feedback: (schedule == Schedule::Snapshot)
            .then(|| SnapshotDeliveryFeedback::new(grid.raft.clone(), grid.diagnostics.clone())),
    });
    grid.message_sink = if removal {
        let (peer, _reads) = RaftHttpTestPeer::new(
            b,
            nodes[&b].clone(),
            group.names.clone(),
            Arc::new(RemovalReplication { link: link.clone() }),
        );
        Arc::new(RemovalLink {
            link: link.clone(),
            peer,
        })
    } else {
        link.clone()
    };
    let grid = Arc::new(grid);
    let drive = run_periodic(grid.clone(), snapshot);
    tokio::time::timeout(3 * GRID_DRIVE_INTERVAL, link.entered.notified())
        .await
        .unwrap_or_else(|_| panic!("{schedule:?}: RPC did not reach the gate"));
    periods(1).await;
    let before_acks = link.heartbeat_acks.load(Ordering::SeqCst);
    if !removal {
        assert!(
            before_acks > 0,
            "{schedule:?}: the first heartbeat was not processed by C"
        );
    }
    if schedule == Schedule::Snapshot && hold {
        assert_eq!(grid.diagnostics.snapshot().snapshot_sends_in_flight, 1);
    }
    let before_ticks = grid.diagnostics.snapshot().ticks;
    let before_commit = grid.raft.snapshot().commit_index;
    if schedule == Schedule::SharedOutbound {
        propose_prefix(&grid.raft, 1);
        assert!(grid.raft.snapshot().last_log_index > before_commit);
    }
    periods(count).await;
    let progress = grid.raft.snapshot();
    let observation = Observation {
        heartbeats: link.heartbeat_acks.load(Ordering::SeqCst) - before_acks,
        ticks: grid.diagnostics.snapshot().ticks - before_ticks,
        commit_advanced: progress.commit_index > before_commit
            && progress.applied_index == progress.commit_index,
    };
    eprintln!(
        "{schedule:?} hold={hold}: heartbeat_ack_delta={} ticks={} term={} commit={} applied={}",
        observation.heartbeats,
        observation.ticks,
        progress.term,
        progress.commit_index,
        progress.applied_index,
    );
    eprintln!(
        "{schedule:?} hold={hold}: outbox {:?}",
        grid.diagnostics.outbox
    );
    link.release.notify_one();
    periods(5).await;
    assert!(grid.diagnostics.snapshot().ticks > before_ticks + observation.ticks);
    if !removal {
        assert!(link.heartbeat_acks.load(Ordering::SeqCst) > before_acks + observation.heartbeats);
    }
    if schedule == Schedule::SharedOutbound {
        assert!(grid.raft.snapshot().applied_index > before_commit);
    }
    if schedule == Schedule::Snapshot {
        assert_eq!(grid.diagnostics.snapshot().snapshot_sends_in_flight, 0);
        assert_eq!(nodes[&b].snapshot().snapshot_installs, 1);
    }
    drive.abort();
    assert!(drive.await.unwrap_err().is_cancelled());
    observation
}

struct RemovalLink {
    link: Arc<Link>,
    peer: RaftHttpTestPeer,
}

#[async_trait::async_trait]
impl RaftMessageSink for RemovalLink {
    async fn send(&self, wire: RaftWireMessage) -> CacheResult<()> {
        if wire.to == self.peer.id && wire.decode()?.get_msg_type() == MessageType::MsgPropose {
            self.peer.send(wire).await
        } else {
            self.link.send(wire).await
        }
    }
}

pub(super) fn prepare_snapshot(group: &mut DrainCluster) -> RaftWireMessage {
    let (a, b) = (group.a, group.b);
    group.raft.filters().isolate(b, group.raft.node_ids());
    let leader = group.raft.node(a);
    propose_prefix(&leader, 1);
    group.raft.drain_until_idle(leader.take_outbound_messages());
    group.raft.tick_node(a);
    let applied = group.raft.compact_applied_log_to_snapshot(a).unwrap();
    let slow = group.raft.node(b);
    assert!(slow.snapshot().applied_index < applied);
    let filters = group.raft.filters();
    filters.recover();
    filters.add_filter(
        RaftPacketFilter::new()
            .from(a)
            .to(b)
            .message_type(MessageType::MsgSnapshot)
            .action(RaftFilterAction::Hold),
    );
    group.raft.tick_node(a);
    let snapshots = filters.release_held();
    filters.recover();
    let [snapshot]: [RaftWireMessage; 1] = snapshots.try_into().expect("one snapshot");
    assert_eq!(
        snapshot
            .decode()
            .unwrap()
            .get_snapshot()
            .get_metadata()
            .index,
        applied
    );
    snapshot
}

async fn check(schedule: Schedule, ticks: usize) {
    for hold in [false, true] {
        let observation = observe(schedule, hold, ticks).await;
        assert!(
            observation.ticks >= ticks as u64,
            "{schedule:?}: periodic drive did not run {ticks} times with hold={hold}"
        );
        if schedule != Schedule::SelfRemoval {
            assert!(
                observation.heartbeats >= ticks as u64,
                "{schedule:?}: C did not process {ticks} heartbeats with hold={hold}"
            );
        }
        if schedule == Schedule::SharedOutbound {
            assert!(
                observation.commit_advanced,
                "shared outbound did not commit while B was held"
            );
        }
    }
}

#[tokio::test(start_paused = true)]
async fn e2_01_live_peer_heartbeats_during_600ms_hold() {
    check(Schedule::Heartbeats, 12).await;
}

#[tokio::test(start_paused = true)]
async fn e2_02_shared_outbound_commits_during_1500ms_hold() {
    check(Schedule::SharedOutbound, 30).await;
}

#[tokio::test(start_paused = true)]
async fn e2_03_periodic_membership_append_does_not_hold_drive() {
    check(Schedule::Membership, 12).await;
}

#[tokio::test(start_paused = true)]
async fn e2_04_self_removal_http_waits_for_replication_but_drive_continues() {
    check(Schedule::SelfRemoval, 12).await;
}

#[tokio::test(start_paused = true)]
async fn e2_05_reserved_snapshot_does_not_hold_drive() {
    check(Schedule::Snapshot, 12).await;
}
