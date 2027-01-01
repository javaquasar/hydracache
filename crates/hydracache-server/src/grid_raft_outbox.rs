use super::*;
use futures_util::FutureExt;
use raft::eraftpb::MessageType;
use std::collections::VecDeque;
use tokio::sync::Notify;
use tokio::task::JoinHandle;

const PEER_MESSAGES: usize = 32;
const PEER_BYTES: usize = 4 * 1024 * 1024;

#[derive(Debug, Default)]
pub(super) struct OutboxMetrics {
    messages: AtomicU64,
    bytes: AtomicU64,
    messages_high_water: AtomicU64,
    bytes_high_water: AtomicU64,
    workers: AtomicU64,
    workers_high_water: AtomicU64,
    workers_started: AtomicU64,
    full: AtomicU64,
    http_errors: AtomicU64,
    discarded_after_error: Mutex<BTreeMap<i32, u64>>,
    pub(super) discarded_on_peer_change: AtomicU64,
    discarded_on_shutdown: AtomicU64,
    queue_delay_max_us: AtomicU64,
}

impl OutboxMetrics {
    #[cfg(test)]
    pub(super) fn active_workers(&self) -> u64 {
        self.workers.load(Ordering::Relaxed)
    }

    fn admit(&self, bytes: usize) {
        let messages = self.messages.fetch_add(1, Ordering::Relaxed) + 1;
        self.messages_high_water
            .fetch_max(messages, Ordering::Relaxed);
        let bytes = self.bytes.fetch_add(bytes as u64, Ordering::Relaxed) + bytes as u64;
        self.bytes_high_water.fetch_max(bytes, Ordering::Relaxed);
    }

    fn release(&self, messages: usize, bytes: usize) {
        self.messages.fetch_sub(messages as u64, Ordering::Relaxed);
        self.bytes.fetch_sub(bytes as u64, Ordering::Relaxed);
    }
}

struct Item {
    wire: RaftWireMessage,
    kind: MessageType,
    submitted: tokio::time::Instant,
}

impl Item {
    fn bytes(&self) -> usize {
        self.wire.payload.capacity()
    }
}

#[derive(Default)]
struct Pending {
    waiting: VecDeque<Item>,
    active_bytes: Option<usize>,
    messages: usize,
    bytes: usize,
    closing: Option<CloseReason>,
    retire_at: Option<tokio::time::Instant>,
}

#[derive(Clone, Copy)]
enum CloseReason {
    PeerChange,
    Shutdown,
}

struct PeerQueue {
    pending: Mutex<Pending>,
    ready: Notify,
    retired: Notify,
    diagnostics: Arc<GridDriveDiagnostics>,
}

impl PeerQueue {
    fn try_push(&self, item: Item) -> bool {
        let bytes = item.bytes();
        {
            let mut queue = self.pending.lock().expect("Raft outbox queue poisoned");
            if queue.closing.is_some() || queue.retire_at.is_some() {
                self.diagnostics
                    .outbox
                    .discarded_on_peer_change
                    .fetch_add(1, Ordering::Relaxed);
                return false;
            }
            if queue.messages == PEER_MESSAGES || bytes > PEER_BYTES - queue.bytes {
                self.diagnostics.outbox.full.fetch_add(1, Ordering::Relaxed);
                return false;
            }
            queue.bytes += bytes;
            queue.messages += 1;
            queue.waiting.push_back(item);
            self.diagnostics.outbox.admit(bytes);
        }
        self.ready.notify_one();
        true
    }

    fn take(&self) -> Option<Item> {
        let mut queue = self.pending.lock().expect("Raft outbox queue poisoned");
        if queue
            .retire_at
            .is_some_and(|at| tokio::time::Instant::now() >= at)
        {
            return None;
        }
        let item = queue.waiting.pop_front()?;
        queue.active_bytes = Some(item.bytes());
        Some(item)
    }

    fn complete(&self, failed: bool) {
        let discarded = {
            let mut queue = self.pending.lock().expect("Raft outbox queue poisoned");
            let bytes = queue.active_bytes.take().expect("active Raft outbox send");
            queue.bytes -= bytes;
            queue.messages -= 1;
            self.diagnostics.outbox.release(1, bytes);
            if !failed {
                return;
            }
            // This mutex acquisition separates previously queued items from
            // subsequent submissions. Dropping the detached items is lock-free.
            std::mem::take(&mut queue.waiting)
        };
        if !discarded.is_empty() {
            let mut by_type = self
                .diagnostics
                .outbox
                .discarded_after_error
                .lock()
                .expect("Raft outbox discard metrics poisoned");
            for item in &discarded {
                *by_type.entry(item.kind as i32).or_default() += 1;
            }
        }
        self.release_discarded(discarded);
    }

    fn release_discarded(&self, discarded: VecDeque<Item>) {
        if discarded.is_empty() {
            return;
        }
        let count = discarded.len();
        let bytes = discarded.iter().map(Item::bytes).sum::<usize>();
        drop(discarded);
        let mut queue = self.pending.lock().expect("Raft outbox queue poisoned");
        queue.bytes -= bytes;
        queue.messages -= count;
        self.diagnostics.outbox.release(count, bytes);
    }

    fn retire(&self) {
        {
            let mut queue = self.pending.lock().expect("Raft outbox queue poisoned");
            if queue.closing.is_some() || queue.retire_at.is_some() {
                return;
            }
            queue.retire_at = Some(tokio::time::Instant::now() + RAFT_HTTP_REQUEST_TIMEOUT);
        }
        self.retired.notify_one();
        self.ready.notify_one();
    }

    fn retirement_deadline(&self) -> Option<tokio::time::Instant> {
        self.pending
            .lock()
            .expect("Raft outbox queue poisoned")
            .retire_at
    }

    fn close(&self, reason: CloseReason, release_active: bool) {
        let (reason, discarded, active) = {
            let mut queue = self.pending.lock().expect("Raft outbox queue poisoned");
            let reason = *queue.closing.get_or_insert(reason);
            let discarded = std::mem::take(&mut queue.waiting);
            let active = if release_active {
                queue.active_bytes.take()
            } else {
                None
            };
            if let Some(bytes) = active {
                queue.bytes -= bytes;
                queue.messages -= 1;
                self.diagnostics.outbox.release(1, bytes);
            }
            (reason, discarded, active)
        };
        let count = discarded.len() as u64 + u64::from(active.is_some());
        self.release_discarded(discarded);
        let counter = match reason {
            CloseReason::PeerChange => &self.diagnostics.outbox.discarded_on_peer_change,
            CloseReason::Shutdown => &self.diagnostics.outbox.discarded_on_shutdown,
        };
        counter.fetch_add(count, Ordering::Relaxed);
    }
}

struct WorkerGuard(Arc<PeerQueue>);

impl WorkerGuard {
    fn new(queue: Arc<PeerQueue>) -> Self {
        let metrics = &queue.diagnostics.outbox;
        let workers = metrics.workers.fetch_add(1, Ordering::Relaxed) + 1;
        metrics
            .workers_high_water
            .fetch_max(workers, Ordering::Relaxed);
        metrics.workers_started.fetch_add(1, Ordering::Relaxed);
        Self(queue)
    }
}

impl Drop for WorkerGuard {
    fn drop(&mut self) {
        self.0.close(CloseReason::Shutdown, true);
        self.0
            .diagnostics
            .outbox
            .workers
            .fetch_sub(1, Ordering::Relaxed);
    }
}

struct Sender {
    endpoint: RaftPeer,
    generation: Option<ClusterGeneration>,
    queue: Arc<PeerQueue>,
    task: JoinHandle<()>,
}

struct SnapshotSender {
    endpoint: RaftPeer,
    task: JoinHandle<()>,
}

struct RemoveAttempt {
    proposed: Arc<AtomicBool>,
    delivered: bool,
}

impl Drop for RemoveAttempt {
    fn drop(&mut self) {
        if !self.delivered {
            self.proposed.store(false, Ordering::SeqCst);
        }
    }
}

pub(super) struct GridRaftOutbox {
    raft: Arc<NetworkedRaftRuntime>,
    sink: Arc<dyn RaftMessageSink>,
    http: Option<Arc<HttpRaftMessageSink>>,
    live_peers: SharedRaftPeers,
    diagnostics: Arc<GridDriveDiagnostics>,
    local: u64,
    roster: BTreeMap<u64, RaftPeer>,
    senders: BTreeMap<u64, Sender>,
    generations: BTreeMap<u64, ClusterGeneration>,
    snapshots: BTreeMap<u64, SnapshotSender>,
    removal: Option<JoinHandle<CacheResult<()>>>,
    transfer: Option<JoinHandle<()>>,
}

impl GridRaftOutbox {
    pub(super) fn new(handles: &GridDriveHandles) -> Self {
        Self {
            raft: handles.raft.clone(),
            sink: handles.message_sink.clone(),
            http: handles.network_sink.clone(),
            live_peers: handles.raft_peers.clone(),
            diagnostics: handles.diagnostics.clone(),
            local: handles.local_raft_node_id,
            roster: BTreeMap::new(),
            senders: BTreeMap::new(),
            generations: BTreeMap::new(),
            snapshots: BTreeMap::new(),
            removal: None,
            transfer: None,
        }
    }

    pub(super) fn reconcile_peers(&mut self, voters: &[u64], peers: &SharedRaftPeers) {
        self.reap_finished();
        let members = self.raft.members();
        let peers = peers.read().expect("Raft peer map poisoned");
        self.roster
            .retain(|id, _| voters.contains(id) && peers.contains_key(id));
        for &id in voters.iter().filter(|&&id| id != self.local) {
            if let Some(peer) = peers.get(&id) {
                if self.roster.get(&id) != Some(peer) {
                    self.roster.insert(id, peer.clone());
                }
            }
        }
        // Keep the last committed generation across NodeLeft, while an old
        // voter or a retiring sender still needs its transport identity.
        self.generations
            .retain(|id, _| self.roster.contains_key(id) || self.senders.contains_key(id));
        for member in members.into_iter().filter(ClusterMember::is_member) {
            let id = raft_node_id(&member.node_id);
            if self.roster.contains_key(&id) || self.senders.contains_key(&id) {
                self.generations.insert(id, member.generation);
            }
        }
        // Keep each sender in the budget until its task actually exits.
        for (id, sender) in &self.senders {
            if peers.get(id) != Some(&sender.endpoint)
                || self.generations.get(id).copied() != sender.generation
            {
                sender.queue.close(CloseReason::PeerChange, false);
                sender.task.abort();
            } else if !self.roster.contains_key(id) {
                sender.queue.retire();
            }
        }
        drop(peers);
        for (id, sender) in &self.snapshots {
            if self.roster.get(id) != Some(&sender.endpoint) {
                sender.task.abort();
            }
        }
    }

    fn reap_finished(&mut self) {
        let diagnostics = &self.diagnostics;
        self.senders
            .retain(|_, sender| !finished(&mut sender.task, diagnostics));
        self.snapshots
            .retain(|_, sender| !finished(&mut sender.task, diagnostics));
        clear_finished(&mut self.transfer, diagnostics);
        if let Some(removal) = self.removal.as_mut() {
            if let Some(result) = removal.now_or_never() {
                self.removal = None;
                match result {
                    Ok(Ok(())) => {}
                    Ok(Err(error)) => diagnostics.record_drive_error(error.to_string()),
                    Err(error) if !error.is_cancelled() => {
                        diagnostics.record_drive_error(error.to_string())
                    }
                    Err(_) => {}
                }
            }
        }
    }

    pub(super) fn submit(&mut self, messages: Vec<RaftWireMessage>) {
        for wire in messages {
            if wire.to == self.local {
                continue;
            }
            match wire.decode().map(|message| message.get_msg_type()) {
                Ok(MessageType::MsgSnapshot) => self.submit_snapshot(wire),
                Ok(MessageType::MsgTimeoutNow) => self.submit_transfer(wire),
                Ok(kind) => self.submit_ordinary(wire, kind),
                Err(error) => self.diagnostics.record_send_failure(error.to_string()),
            }
        }
    }

    fn submit_ordinary(&mut self, wire: RaftWireMessage, kind: MessageType) {
        let id = wire.to;
        let Some(endpoint) = self.roster.get(&id) else {
            self.diagnostics.record_send_failure(format!(
                "Raft outbox peer {id} is outside the current roster"
            ));
            return;
        };
        let item = Item {
            wire,
            kind,
            submitted: tokio::time::Instant::now(),
        };
        if let Some(sender) = self.senders.get(&id) {
            sender.queue.try_push(item);
            return;
        }
        if self.senders.len() >= self.roster.len() {
            self.diagnostics.outbox.full.fetch_add(1, Ordering::Relaxed);
            return;
        }
        let queue = Arc::new(PeerQueue {
            pending: Mutex::new(Pending::default()),
            ready: Notify::new(),
            retired: Notify::new(),
            diagnostics: self.diagnostics.clone(),
        });
        if queue.try_push(item) {
            let guard = WorkerGuard::new(queue.clone());
            let task = tokio::spawn(send_ordinary(
                guard,
                self.sink.clone(),
                self.http.clone(),
                endpoint.clone(),
            ));
            self.senders.insert(
                id,
                Sender {
                    endpoint: endpoint.clone(),
                    generation: self.generations.get(&id).copied(),
                    queue,
                    task,
                },
            );
        }
    }

    fn submit_snapshot(&mut self, wire: RaftWireMessage) {
        let id = wire.to;
        let reserved = match self
            .http
            .as_ref()
            .and_then(|http| http.snapshot_feedback.as_ref())
        {
            Some(feedback) => match feedback.try_reserve(id) {
                Ok(reservation) => Some(reservation),
                Err(error) => {
                    self.diagnostics.record_send_failure(error.to_string());
                    return;
                }
            },
            None => None,
        };
        let Some(endpoint) = self.roster.get(&id) else {
            self.diagnostics.record_send_failure(format!(
                "Raft outbox snapshot peer {id} is outside the current roster"
            ));
            return;
        };
        if self.snapshots.contains_key(&id) || self.snapshots.len() >= self.roster.len() {
            self.diagnostics.record_send_failure(format!(
                "Raft outbox snapshot sender unavailable for peer {id}"
            ));
            return;
        }
        let endpoint = endpoint.clone();
        let task = tokio::spawn({
            let endpoint = endpoint.clone();
            let http = self.http.clone();
            let sink = self.sink.clone();
            let diagnostics = self.diagnostics.clone();
            let guard = SnapshotSenderTaskGuard::start(diagnostics.snapshot_sender_task_metrics());
            async move {
                let _guard = guard;
                let result = if let (Some(http), Some(reserved)) = (http, reserved) {
                    http.send_reserved_snapshot(wire, reserved, Some(&endpoint))
                        .await
                } else {
                    sink.send(wire).await
                };
                if let Err(error) = result {
                    diagnostics.record_send_failure(error.to_string());
                }
            }
        });
        self.snapshots.insert(id, SnapshotSender { endpoint, task });
    }

    fn submit_transfer(&mut self, wire: RaftWireMessage) {
        clear_finished(&mut self.transfer, &self.diagnostics);
        let id = wire.to;
        let Some(endpoint) = self.roster.get(&id) else {
            self.diagnostics.record_send_failure(format!(
                "Raft transfer peer {id} is outside the current roster"
            ));
            return;
        };
        if self.transfer.is_some() {
            self.diagnostics.record_send_failure(format!(
                "Raft transfer sender is already busy for peer {id}"
            ));
            return;
        }
        let endpoint = endpoint.clone();
        let raft = self.raft.clone();
        let live_peers = self.live_peers.clone();
        let sink = self.sink.clone();
        let http = self.http.clone();
        let diagnostics = self.diagnostics.clone();
        self.transfer = Some(tokio::spawn(async move {
            let state = raft.snapshot();
            if state.term != wire.term
                || state.role != RaftRuntimeRole::Leader
                || !raft.voter_ids().is_ok_and(|voters| voters.contains(&id))
                || live_peers.read().expect("Raft peer map poisoned").get(&id) != Some(&endpoint)
            {
                diagnostics
                    .record_send_failure(format!("Raft transfer lost authority for peer {id}"));
                return;
            }
            if let Err(error) = send_to_peer(&sink, http.as_deref(), &endpoint, wire).await {
                diagnostics.record_send_failure(error.to_string());
            }
        }));
    }

    pub(super) fn submit_immediate_drain(&mut self, handles: &GridDriveHandles) -> CacheResult<()> {
        let transfer = handles
            .drain_handoff
            .immediate
            .lock()
            .expect("drain handoff lock poisoned")
            .take();
        if let Some((transferee, messages)) = transfer {
            self.reconcile_peers(&handles.raft.voter_ids()?, &handles.raft_peers);
            self.submit_drain_transfer(transferee, messages)?;
        }
        Ok(())
    }

    fn submit_drain_transfer(
        &mut self,
        transferee: u64,
        messages: Vec<RaftWireMessage>,
    ) -> CacheResult<()> {
        for wire in messages {
            match wire.decode()?.get_msg_type() {
                MessageType::MsgAppend | MessageType::MsgTimeoutNow if wire.to == transferee => {
                    self.submit_transfer(wire);
                }
                _ => self.submit(vec![wire]),
            }
        }
        Ok(())
    }

    pub(super) fn retry_local_removal(&mut self, handles: &GridDriveHandles) -> CacheResult<()> {
        if !handles.draining.load(Ordering::SeqCst)
            || handles.drain_remove_proposed.load(Ordering::SeqCst)
            || self.removal.is_some()
        {
            return Ok(());
        }
        let voters = handles.raft.voter_ids()?;
        if voters.len() <= 1 || !voters.contains(&self.local) {
            handles.drain_remove_proposed.store(true, Ordering::SeqCst);
            return Ok(());
        }
        match handles.raft.leader_id() {
            None => return Ok(()),
            Some(leader) if leader == self.local => {
                if self.transfer.is_some() {
                    return Ok(());
                }
                let reachable =
                    drain_transfer_candidates((handles.drain_peer_observations)(), &self.roster);
                if let Some((transferee, messages)) =
                    handles.raft.transfer_leadership_for_drain(&reachable)?
                {
                    self.submit_drain_transfer(transferee, messages)?;
                }
                return Ok(());
            }
            Some(_) => {}
        }
        if handles
            .drain_remove_proposed
            .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
            .is_err()
        {
            return Ok(());
        }
        let attempt = RemoveAttempt {
            proposed: handles.drain_remove_proposed.clone(),
            delivered: false,
        };
        let mut request = BTreeMap::<u64, Vec<_>>::new();
        for wire in handles.raft.request_remove_voter(self.local)? {
            match wire.decode()?.get_msg_type() {
                MessageType::MsgSnapshot => self.submit_snapshot(wire),
                MessageType::MsgTimeoutNow => self.submit_transfer(wire),
                _ => request.entry(wire.to).or_default().push(wire),
            }
        }
        if request.is_empty() {
            return Err(CacheError::Backend(
                "Raft own-voter removal produced no outbound proposal".into(),
            ));
        }
        let sink = self.sink.clone();
        let diagnostics = self.diagnostics.clone();
        self.removal = Some(tokio::spawn(async move {
            let mut attempt = attempt;
            // Poll every peer's RPCs inside this tracked task. Awaiting its
            // cancellation also waits for every in-flight send to be dropped.
            let outcomes = futures_util::future::join_all(request.into_values().map(|messages| {
                let sink = &sink;
                let diagnostics = &diagnostics;
                async move {
                    let mut last_error = None;
                    for wire in messages {
                        if let Err(error) = sink.send(wire).await {
                            diagnostics.record_send_failure(error.to_string());
                            last_error = Some(error);
                        }
                    }
                    last_error
                }
            }))
            .await;
            if let Some(error) = outcomes.into_iter().flatten().last() {
                return Err(CacheError::Backend(format!(
                    "one or more raft messages failed: {error}"
                )));
            }
            attempt.delivered = true;
            Ok(())
        }));
        Ok(())
    }

    fn abort(&mut self) {
        for sender in self.senders.values() {
            sender.queue.close(CloseReason::Shutdown, false);
            sender.task.abort();
        }
        for sender in self.snapshots.values() {
            sender.task.abort();
        }
        if let Some(task) = &self.removal {
            task.abort();
        }
        if let Some(task) = &self.transfer {
            task.abort();
        }
    }

    pub(super) async fn shutdown(mut self) {
        self.abort();
        // Every cancellation is already requested. No task receives a
        // separate timeout; the owner bounds this entire shutdown.
        for (_, sender) in std::mem::take(&mut self.senders) {
            let _ = sender.task.await;
        }
        for (_, sender) in std::mem::take(&mut self.snapshots) {
            let _ = sender.task.await;
        }
        if let Some(task) = self.removal.take() {
            let _ = task.await;
        }
        if let Some(task) = self.transfer.take() {
            let _ = task.await;
        }
    }

    #[cfg(test)]
    pub(super) async fn wait_idle(&mut self) {
        let mut polls = 0;
        while self.diagnostics.outbox.messages.load(Ordering::Relaxed) != 0
            || self
                .snapshots
                .values()
                .any(|sender| !sender.task.is_finished())
            || self
                .transfer
                .as_ref()
                .is_some_and(|task| !task.is_finished())
            || self
                .removal
                .as_ref()
                .is_some_and(|task| !task.is_finished())
        {
            polls += 1;
            assert!(
                polls <= 4096,
                "Raft outbox failed to make progress while settling"
            );
            tokio::task::yield_now().await;
        }
    }

    #[cfg(test)]
    pub(super) fn removal_task(&mut self) -> Option<JoinHandle<CacheResult<()>>> {
        self.removal.take()
    }
}

impl Drop for GridRaftOutbox {
    fn drop(&mut self) {
        self.abort();
    }
}

fn finished(task: &mut JoinHandle<()>, diagnostics: &GridDriveDiagnostics) -> bool {
    match task.now_or_never() {
        None => false,
        Some(result) => {
            if let Err(error) = result {
                if !error.is_cancelled() {
                    diagnostics.record_send_failure(format!("Raft outbox sender stopped: {error}"));
                }
            }
            true
        }
    }
}

fn clear_finished(task: &mut Option<JoinHandle<()>>, diagnostics: &GridDriveDiagnostics) {
    if task
        .as_mut()
        .is_some_and(|task| finished(task, diagnostics))
    {
        *task = None;
    }
}

async fn send_ordinary(
    guard: WorkerGuard,
    sink: Arc<dyn RaftMessageSink>,
    http: Option<Arc<HttpRaftMessageSink>>,
    endpoint: RaftPeer,
) {
    let queue = &guard.0;
    tokio::select! {
        biased;
        () = async {
            queue.retired.notified().await;
            let deadline = queue.retirement_deadline().expect("retiring Raft sender deadline");
            tokio::time::sleep_until(deadline).await;
        } => {}
        () = send_queued(queue, &sink, http.as_deref(), &endpoint) => {}
    }
    queue.close(CloseReason::PeerChange, true);
}

async fn send_queued(
    queue: &PeerQueue,
    sink: &Arc<dyn RaftMessageSink>,
    http: Option<&HttpRaftMessageSink>,
    endpoint: &RaftPeer,
) {
    loop {
        queue.ready.notified().await;
        while let Some(item) = queue.take() {
            let delay_us = item.submitted.elapsed().as_micros().min(u64::MAX as u128) as u64;
            queue
                .diagnostics
                .outbox
                .queue_delay_max_us
                .fetch_max(delay_us, Ordering::Relaxed);
            let result = send_to_peer(sink, http, endpoint, item.wire).await;
            queue.complete(result.is_err());
            if let Err(error) = result {
                queue
                    .diagnostics
                    .outbox
                    .http_errors
                    .fetch_add(1, Ordering::Relaxed);
                queue.diagnostics.record_send_failure(error.to_string());
            }
        }
        if queue.retirement_deadline().is_some() {
            return;
        }
    }
}

async fn send_to_peer(
    sink: &Arc<dyn RaftMessageSink>,
    http: Option<&HttpRaftMessageSink>,
    peer: &RaftPeer,
    wire: RaftWireMessage,
) -> CacheResult<()> {
    if let Some(http) = http {
        http.send_ordinary(wire, Some(peer)).await
    } else {
        sink.send(wire).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_item(index: u64) -> Item {
        Item {
            wire: RaftWireMessage {
                from: 1,
                to: 2,
                term: 1,
                payload: vec![index as u8],
            },
            kind: MessageType::MsgAppend,
            submitted: tokio::time::Instant::now(),
        }
    }

    #[test]
    fn e2_08_submission_between_detach_and_release_survives_failure_cleanup() {
        let diagnostics = Arc::new(GridDriveDiagnostics::default());
        let queue = Arc::new(PeerQueue {
            pending: Mutex::new(Pending::default()),
            ready: Notify::new(),
            retired: Notify::new(),
            diagnostics: diagnostics.clone(),
        });
        for index in 1..=4 {
            assert!(queue.try_push(test_item(index)));
        }
        assert_eq!(queue.take().unwrap().wire.payload, vec![1]);
        let pause_cleanup = diagnostics.outbox.discarded_after_error.lock().unwrap();
        let cleanup = std::thread::spawn({
            let queue = queue.clone();
            move || queue.complete(true)
        });
        let deadline = Instant::now() + Duration::from_secs(2);
        while !queue.pending.lock().unwrap().waiting.is_empty() {
            assert!(
                Instant::now() < deadline,
                "the failed queue was never detached"
            );
            std::thread::yield_now();
        }
        assert!(queue.try_push(test_item(5)));
        drop(pause_cleanup);
        cleanup.join().unwrap();
        assert_eq!(queue.take().unwrap().wire.payload, vec![5]);
        queue.complete(false);
        assert_eq!(diagnostics.outbox.messages.load(Ordering::Relaxed), 0);
        assert_eq!(diagnostics.outbox.bytes.load(Ordering::Relaxed), 0);
        assert_eq!(
            diagnostics
                .outbox
                .discarded_after_error
                .lock()
                .unwrap()
                .get(&(MessageType::MsgAppend as i32)),
            Some(&3)
        );
    }
}
