use super::drain_handoff_tests::DrainCluster;
use super::*;
use raft::eraftpb::{Entry, Message, MessageType};
use std::collections::VecDeque;
use tokio::sync::oneshot;

pub(super) struct Rpc {
    pub(super) wire: RaftWireMessage,
    pub(super) finish: oneshot::Sender<CacheResult<()>>,
}

pub(super) struct Controlled(pub(super) mpsc::UnboundedSender<Rpc>);

#[async_trait::async_trait]
impl RaftMessageSink for Controlled {
    async fn send(&self, wire: RaftWireMessage) -> CacheResult<()> {
        let (finish, outcome) = oneshot::channel();
        self.0.send(Rpc { wire, finish }).unwrap();
        outcome.await.unwrap()
    }
}

pub(super) fn outbox(grid: &GridDriveHandles) -> GridRaftOutbox {
    let mut outbox = GridRaftOutbox::new(grid);
    outbox.reconcile_peers(&grid.raft.voter_ids().unwrap(), &grid.raft_peers);
    outbox
}

pub(super) fn controlled(
    group: &DrainCluster,
) -> (
    GridDriveHandles,
    GridRaftOutbox,
    mpsc::UnboundedReceiver<Rpc>,
) {
    let (mut grid, _) = group.grid(group.a);
    let (send, receive) = mpsc::unbounded_channel();
    grid.draining.store(false, Ordering::SeqCst);
    grid.message_sink = Arc::new(Controlled(send));
    let outbox = outbox(&grid);
    (grid, outbox, receive)
}

pub(super) fn append(from: u64, to: u64, term: u64, index: u64, bytes: usize) -> RaftWireMessage {
    let mut message = Message {
        from,
        to,
        term,
        index: index - 1,
        ..Default::default()
    };
    message.set_msg_type(MessageType::MsgAppend);
    message.entries.push(Entry {
        index,
        term,
        data: vec![0; bytes],
        ..Default::default()
    });
    RaftWireMessage::encode(&message).unwrap()
}

pub(super) async fn next(calls: &mut mpsc::UnboundedReceiver<Rpc>) -> Rpc {
    tokio::time::timeout(GRID_DRIVE_INTERVAL, calls.recv())
        .await
        .expect("an expected RPC should start before the next tick")
        .unwrap()
}

pub(super) async fn yield_ready() {
    for _ in 0..16 {
        tokio::task::yield_now().await;
    }
}

#[tokio::test(start_paused = true)]
async fn e2_06_per_peer_nonempty_appends_are_fifo_single_flight() {
    let group = DrainCluster::new().await;
    let (grid, mut outbox, mut calls) = controlled(&group);
    let term = grid.raft.snapshot().term;
    outbox.submit(vec![append(group.a, group.b, term, 10, 0)]);
    let active = next(&mut calls).await;
    outbox.submit(
        (11..=13)
            .map(|index| append(group.a, group.b, term, index, 0))
            .collect(),
    );
    yield_ready().await;
    assert!(
        calls.try_recv().is_err(),
        "a second RPC started while B was held"
    );
    assert_eq!(active.wire.decode().unwrap().entries[0].index, 10);
    active.finish.send(Ok(())).unwrap();
    for index in 11..=13 {
        let rpc = next(&mut calls).await;
        assert_eq!(rpc.wire.decode().unwrap().entries[0].index, index);
        assert!(calls.try_recv().is_err());
        rpc.finish.send(Ok(())).unwrap();
    }
    outbox.wait_idle().await;
    assert!(
        calls.try_recv().is_err(),
        "duplicate delivery after the FIFO drained"
    );
}

#[tokio::test(start_paused = true)]
async fn e2_07_count_and_byte_caps_include_active_and_do_not_skip_c() {
    for (count, bytes) in [(32, 1), (2, 1_500_000)] {
        let group = DrainCluster::new().await;
        let (grid, mut outbox, mut calls) = controlled(&group);
        let term = grid.raft.snapshot().term;
        outbox.submit(vec![append(group.a, group.b, term, 1, bytes)]);
        let active = next(&mut calls).await;
        let mut batch: Vec<_> = (2..=count + 1)
            .map(|index| append(group.a, group.b, term, index, bytes))
            .collect();
        batch.push(append(group.a, group.c, term, 1, 0));
        outbox.submit(batch);
        let healthy = next(&mut calls).await;
        assert_eq!(healthy.wire.to, group.c);
        healthy.finish.send(Ok(())).unwrap();
        active.finish.send(Ok(())).unwrap();
        for expected in 2..=count {
            let rpc = next(&mut calls).await;
            assert_eq!(rpc.wire.to, group.b);
            assert_eq!(rpc.wire.decode().unwrap().entries[0].index, expected);
            rpc.finish.send(Ok(())).unwrap();
        }
        yield_ready().await;
        assert!(
            calls.try_recv().is_err(),
            "the newest B message was admitted past its cap"
        );
        outbox.wait_idle().await;
        outbox.submit(vec![append(group.a, group.b, term, count + 2, bytes)]);
        next(&mut calls).await.finish.send(Ok(())).unwrap();
        outbox.wait_idle().await;
        eprintln!(
            "outbox count limit={count} payload={bytes}: {:?}",
            grid.diagnostics.outbox
        );
    }
}

#[tokio::test(start_paused = true)]
async fn e2_08_rpc_failure_discards_only_existing_waiters() {
    let group = DrainCluster::new().await;
    let (grid, mut outbox, mut calls) = controlled(&group);
    let term = grid.raft.snapshot().term;
    outbox.submit(
        (1..=4)
            .map(|index| append(group.a, group.b, term, index, 0))
            .collect(),
    );
    next(&mut calls)
        .await
        .finish
        .send(Err(CacheError::Backend("fixture HTTP 500".into())))
        .unwrap();
    yield_ready().await;
    assert_eq!(grid.diagnostics.snapshot().send_failures, 1);
    assert!(
        calls.try_recv().is_err(),
        "the failed RPC's residue was sent"
    );
    outbox.submit(vec![append(group.a, group.b, term, 5, 0)]);
    let first_new = next(&mut calls).await;
    assert_eq!(first_new.wire.decode().unwrap().entries[0].index, 5);
    first_new.finish.send(Ok(())).unwrap();
    outbox.wait_idle().await;
    eprintln!(
        "outbox after error and retry: {:?}",
        grid.diagnostics.outbox
    );
}

#[derive(Clone, Copy)]
enum Fault {
    None,
    FillWindow,
    LoseRequest,
    LoseResponse,
    LoseReject,
    Vote(MessageType),
    IsolateLeader,
}

#[derive(Clone, Copy, Debug)]
struct Delivery {
    from: u64,
    to: u64,
    kind: MessageType,
    term: u64,
    index: u64,
    entries: usize,
    reject: bool,
    dropped: bool,
}

struct WireNetwork {
    nodes: BTreeMap<u64, Arc<NetworkedRaftRuntime>>,
    leader: u64,
    slow: u64,
    fault: Mutex<Fault>,
    deliveries: Mutex<Vec<Delivery>>,
}

impl WireNetwork {
    fn new(group: &DrainCluster, fault: Fault) -> Arc<Self> {
        Arc::new(Self {
            nodes: [group.a, group.b, group.c]
                .into_iter()
                .map(|id| (id, group.raft.node(id)))
                .collect(),
            leader: group.a,
            slow: group.b,
            fault: Mutex::new(fault),
            deliveries: Mutex::new(Vec::new()),
        })
    }

    fn set_fault(&self, fault: Fault) {
        *self.fault.lock().unwrap() = fault;
    }

    fn deliveries(&self) -> Vec<Delivery> {
        self.deliveries.lock().unwrap().clone()
    }
}

#[async_trait::async_trait]
impl RaftMessageSink for WireNetwork {
    async fn send(&self, wire: RaftWireMessage) -> CacheResult<()> {
        let mut pending = VecDeque::from([wire]);
        let mut failed_outer = false;
        let mut first = true;
        while let Some(wire) = pending.pop_front() {
            let msg = wire.decode()?;
            let kind = msg.get_msg_type();
            let dropped = match *self.fault.lock().unwrap() {
                Fault::None => false,
                Fault::FillWindow => {
                    (wire.to == self.slow && kind == MessageType::MsgAppend)
                        || (wire.from == self.slow && kind == MessageType::MsgHeartbeatResponse)
                }
                Fault::LoseRequest => wire.to == self.slow,
                Fault::LoseResponse => {
                    wire.from == self.slow && kind == MessageType::MsgAppendResponse
                }
                Fault::LoseReject => {
                    wire.from == self.slow && kind == MessageType::MsgAppendResponse && msg.reject
                }
                Fault::Vote(target) => kind == target,
                Fault::IsolateLeader => wire.from == self.leader || wire.to == self.leader,
            };
            self.deliveries.lock().unwrap().push(Delivery {
                from: wire.from,
                to: wire.to,
                kind,
                term: wire.term,
                index: msg.index,
                entries: msg.entries.len(),
                reject: msg.reject,
                dropped,
            });
            if dropped {
                failed_outer |= first;
            } else {
                pending.extend(self.nodes[&wire.to].step(wire)?);
            }
            first = false;
        }
        if failed_outer {
            return Err(CacheError::Backend("fixture packet loss".into()));
        }
        Ok(())
    }
}

fn propose(raft: &NetworkedRaftRuntime, version: u64) {
    super::raft_outbox_tests::propose_prefix(raft, version);
}

pub(super) async fn drive(grid: &GridDriveHandles, outbox: &mut GridRaftOutbox) {
    drive_grid_once(grid, &[], outbox).unwrap();
    outbox.wait_idle().await;
}

fn assert_same_prefix_and_log(group: &DrainCluster, version: u64) {
    let a = group.raft.node(group.a).snapshot();
    let b = group.raft.node(group.b).snapshot();
    assert_eq!(a.last_log_index, b.last_log_index);
    assert_eq!(a.commit_index, b.commit_index);
    assert_eq!(a.applied_index, b.applied_index);
    assert_eq!(a.commit_index, a.applied_index);
    let entries_a = group.stores[&group.a].retained_entries().unwrap();
    let entries_b = group.stores[&group.b].retained_entries().unwrap();
    assert_eq!(entries_a, entries_b, "payload, term or index diverged");
    for id in [group.a, group.b, group.c] {
        let partition = hydracache::PartitionId::new(0);
        let snapshot = group.raft.node(id).partition_snapshot().unwrap();
        let prefix = &snapshot.value_prefixes[&partition];
        assert_eq!(
            (prefix.version, prefix.digest),
            (version, super::raft_outbox_tests::prefix_digest(version))
        );
    }
}

#[tokio::test(start_paused = true)]
async fn e2_09_actual_256_append_progress_window_recovers_from_http_loss() {
    let group = DrainCluster::new().await;
    let (mut grid, _) = group.grid(group.a);
    grid.draining.store(false, Ordering::SeqCst);
    let network = WireNetwork::new(&group, Fault::None);
    grid.message_sink = network.clone();
    let mut outbox = outbox(&grid);
    propose(&grid.raft, 1);
    drive(&grid, &mut outbox).await;
    drive(&grid, &mut outbox).await;
    assert_same_prefix_and_log(&group, 1);
    let before = grid.raft.snapshot().last_log_index;
    assert!(network.deliveries().iter().any(|d| d.from == group.b
        && d.kind == MessageType::MsgAppendResponse
        && !d.reject
        && d.index == before));
    network.set_fault(Fault::FillWindow);
    let losing_start = network.deliveries().len();
    for version in 2..=258 {
        propose(&grid.raft, version);
        drive(&grid, &mut outbox).await;
    }
    let lost = network.deliveries();
    let full_window: Vec<_> = lost[losing_start..]
        .iter()
        .filter(|d| {
            d.from == group.a
                && d.to == group.b
                && d.kind == MessageType::MsgAppend
                && d.entries > 0
        })
        .collect();
    assert_eq!(
        full_window.len(),
        256,
        "Raft Progress window did not fill as expected"
    );
    assert!(full_window
        .iter()
        .enumerate()
        .all(|(i, d)| d.index == before + i as u64
            && d.term == grid.raft.snapshot().term
            && d.dropped));
    assert_eq!(grid.raft.snapshot().applied_index, before + 257);
    assert_eq!(
        group.raft.node(group.c).snapshot().applied_index,
        before + 257
    );
    assert_eq!(group.raft.node(group.b).snapshot().last_log_index, before);
    network.set_fault(Fault::None);
    for _ in 0..3 {
        drive(&grid, &mut outbox).await;
    }
    let restored = network.deliveries();
    let restored = &restored[lost.len()..];
    let first_response = restored
        .iter()
        .position(|d| d.from == group.b && d.kind == MessageType::MsgHeartbeatResponse)
        .unwrap();
    let first_append = restored
        .iter()
        .position(|d| d.to == group.b && d.kind == MessageType::MsgAppend)
        .unwrap();
    assert!(first_response < first_append);
    assert!(restored.iter().any(|d| d.from == group.b && d.reject));
    assert!(restored.iter().any(|d| d.from == group.b
        && d.kind == MessageType::MsgAppendResponse
        && !d.reject
        && d.index == before + 257));
    assert_same_prefix_and_log(&group, 258);
    eprintln!("recovery after 256 appends starting at {before}: {restored:?}");
    propose(&grid.raft, 259);
    drive(&grid, &mut outbox).await;
    drive(&grid, &mut outbox).await;
    assert_same_prefix_and_log(&group, 259);
}

#[tokio::test(start_paused = true)]
async fn e2_10_lost_append_ack_and_reject_recover_without_a_new_write() {
    for reject in [false, true] {
        let group = DrainCluster::new().await;
        let (mut grid, _) = group.grid(group.a);
        grid.draining.store(false, Ordering::SeqCst);
        let network = WireNetwork::new(&group, Fault::None);
        grid.message_sink = network.clone();
        let mut outbox = outbox(&grid);
        propose(&grid.raft, 1);
        drive(&grid, &mut outbox).await;
        if reject {
            network.set_fault(Fault::LoseRequest);
            propose(&grid.raft, 2);
            drive(&grid, &mut outbox).await;
            network.set_fault(Fault::LoseReject);
            propose(&grid.raft, 3);
        } else {
            network.set_fault(Fault::LoseResponse);
            propose(&grid.raft, 2);
        }
        drive(&grid, &mut outbox).await;
        let old_index = grid.raft.snapshot().last_log_index;
        assert!(network.deliveries().iter().any(|d| d.from == group.b
            && d.kind == MessageType::MsgAppendResponse
            && d.reject == reject
            && d.dropped));
        network.set_fault(Fault::None);
        for _ in 0..3 {
            drive(&grid, &mut outbox).await;
        }
        assert_same_prefix_and_log(&group, if reject { 3 } else { 2 });
        assert_eq!(grid.raft.snapshot().last_log_index, old_index);
    }
}

#[tokio::test(start_paused = true)]
async fn e2_11_each_lost_election_message_allows_a_later_election() {
    for target in [
        MessageType::MsgRequestPreVote,
        MessageType::MsgRequestPreVoteResponse,
        MessageType::MsgRequestVote,
        MessageType::MsgRequestVoteResponse,
    ] {
        let group = DrainCluster::new().await;
        let (mut b, _) = group.grid(group.b);
        let (mut c, _) = group.grid(group.c);
        let network = WireNetwork::new(&group, Fault::Vote(target));
        b.message_sink = network.clone();
        c.message_sink = network.clone();
        let mut b_outbox = outbox(&b);
        let mut c_outbox = outbox(&c);
        for _ in 0..16 {
            drive(&b, &mut b_outbox).await;
            drive(&c, &mut c_outbox).await;
        }
        assert!(
            network
                .deliveries()
                .iter()
                .any(|d| d.kind == target && d.dropped),
            "{target:?}"
        );
        assert_ne!(b.raft.leader_id(), Some(group.b));
        assert_ne!(c.raft.leader_id(), Some(group.c));
        network.set_fault(Fault::IsolateLeader);
        for _ in 0..32 {
            drive(&b, &mut b_outbox).await;
            drive(&c, &mut c_outbox).await;
            if b.raft.leader_id() == c.raft.leader_id()
                && b.raft.leader_id().is_some_and(|id| id != group.a)
            {
                break;
            }
        }
        assert_eq!(b.raft.leader_id(), c.raft.leader_id());
        assert!(
            b.raft.leader_id().is_some_and(|id| id != group.a),
            "{target:?}"
        );
    }
}
