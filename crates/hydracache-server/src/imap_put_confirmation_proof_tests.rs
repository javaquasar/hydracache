use tokio::sync::mpsc::{self, UnboundedReceiver};

use super::*;
use crate::imap_owner_read::initial_put_read_index_tests::record_requests;

#[path = "imap_put_confirmation_deadline_tests.rs"]
mod deadlines;
#[path = "imap_value_pending_tests.rs"]
mod pending;
#[path = "imap_put_confirmation_revalidate_tests.rs"]
mod revalidate;

pub(super) struct Probe {
    request: ReplicaPrefix,
    pub(super) answer: oneshot::Sender<ProbeAnswer>,
}

#[derive(Clone, Copy, Debug)]
pub(super) enum ProbeAnswer {
    Exact,
    Lost,
    WrongEcho,
    EchoGeneration,
    EchoEpoch,
    WrongSource,
    WrongTarget,
    OldRequestEpoch,
    WrongWireEpoch,
    WrongRequired,
    EmptyImage,
    Busy,
    HoldAfterProof,
}

struct Probes {
    peer: Arc<PeerTransport>,
    send: mpsc::UnboundedSender<Probe>,
    after_echo: Option<Arc<AfterEcho>>,
}

#[derive(Default)]
pub(super) struct AfterEcho {
    pub(super) received: tokio::sync::Notify,
    pub(super) resume: tokio::sync::Notify,
}

#[async_trait::async_trait]
impl ReplicaTransport for Probes {
    async fn apply(&self, message: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        self.peer.apply(message).await
    }

    async fn probe(&self, mut request: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        let (answer, response) = oneshot::channel();
        self.send
            .send(Probe {
                request: request.clone(),
                answer,
            })
            .unwrap_or_else(|_| panic!("probe observer disconnected"));
        let answer = response.await.unwrap();
        if matches!(answer, ProbeAnswer::Lost) {
            return Err(transport_unavailable());
        }
        let (backup, raft) = self.peer.receiver(&request.target)?;
        let view = raft.partition_snapshot().unwrap();
        let mut wire_epoch = request.epoch.value();
        if matches!(answer, ProbeAnswer::OldRequestEpoch) {
            request.epoch = ClusterEpoch::new(wire_epoch - 1);
        }
        if matches!(answer, ProbeAnswer::WrongWireEpoch) {
            wire_epoch -= 1;
        }
        if matches!(answer, ProbeAnswer::WrongRequired) {
            request.required = None;
        }
        let source = if matches!(answer, ProbeAnswer::WrongSource) {
            backup.local.node.as_str()
        } else {
            self.peer.source.node.as_str()
        };
        if matches!(answer, ProbeAnswer::WrongTarget) {
            request.target = self.peer.source.clone();
        }
        let empty = matches!(answer, ProbeAnswer::EmptyImage)
            .then(|| replica(backup.local.clone(), backup.replication, scope));
        let backup = empty.as_deref().unwrap_or(backup);
        if matches!(answer, ProbeAnswer::Busy) {
            let _guard = backup
                .lane(request.partition)
                .unwrap()
                .storage
                .try_lock()
                .unwrap();
            return backup.prove_replica(&view, source, wire_epoch, request);
        }
        let mut echo = backup.prove_replica(&view, source, wire_epoch, request)?;
        match answer {
            ProbeAnswer::WrongEcho => echo.required = None,
            ProbeAnswer::EchoGeneration => echo.target.generation = echo.target.generation.next(),
            ProbeAnswer::EchoEpoch => echo.epoch = ClusterEpoch::new(echo.epoch.value() - 1),
            _ => {}
        }
        if matches!(answer, ProbeAnswer::HoldAfterProof) {
            let gate = self.after_echo.as_ref().unwrap();
            gate.received.notify_one();
            gate.resume.notified().await;
        }
        Ok(echo)
    }
}

pub(super) fn track_probes(group: &mut Group) -> UnboundedReceiver<Probe> {
    track_probes_with_gate(group, None)
}

pub(super) fn track_probes_with_gate(
    group: &mut Group,
    after_echo: Option<Arc<AfterEcho>>,
) -> UnboundedReceiver<Probe> {
    let (send, receive) = mpsc::unbounded_channel();
    group.backend.value_transport = Some(Arc::new(Probes {
        peer: group.fixture.transport.clone(),
        send,
        after_echo,
    }));
    receive
}

pub(super) async fn next_probe(
    mut operation: Pin<&mut impl Future<Output = Result<AppliedOutcome, ClientErrorEnvelope>>>,
    probes: &mut UnboundedReceiver<Probe>,
    backup: &ValueReplica,
    prefix: PartitionValuePrefix,
    epoch: ClusterEpoch,
) -> Probe {
    let probe = tokio::select! {
        biased;
        reply = &mut operation => panic!("write completed before probe: {reply:?}"),
        probe = probes.recv() => probe.unwrap(),
    };
    assert_eq!(
        probe.request,
        ReplicaPrefix {
            target: backup.local.clone(),
            epoch,
            partition: prefix.partition,
            required: Some(prefix),
            wave: None,
        }
    );
    probe
}

async fn proposed_with_proof<F: Future>(
    cluster: &mut RuntimeRaftCluster,
    backend: &ValueBackend<hydracache_cluster_raft::InMemoryRaftLogStore>,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
    mut operation: Pin<&mut F>,
    mut proposed: oneshot::Receiver<PartitionValuePrefix>,
) -> (PartitionValuePrefix, Vec<u8>)
where
    F::Output: std::fmt::Debug,
{
    let barrier = next_quorum(operation.as_mut(), messages).await;
    let context = quorum_context(&barrier);
    cluster.drain_until_idle([barrier]);
    let prefix = tokio::select! {
        result = &mut operation => panic!("completed before proposal checkpoint: {result:?}"),
        prefix = &mut proposed => prefix.unwrap(),
    };
    cluster.drain_until_idle(backend.raft.take_outbound_messages());
    cluster.tick_node(cluster.leader_id().unwrap());
    assert_eq!(
        backend.raft.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
        prefix,
    );
    (prefix, context)
}

async fn next_quorum<F: Future>(
    mut operation: Pin<&mut F>,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
) -> RaftWireMessage
where
    F::Output: std::fmt::Debug,
{
    tokio::select! {
        biased;
        reply = &mut operation => panic!("operation completed before quorum request: {reply:?}"),
        message = messages.recv() => message.unwrap(),
    }
}

fn quorum_context(packet: &RaftWireMessage) -> Vec<u8> {
    let wire = packet.decode().unwrap();
    assert_eq!(wire.get_msg_type(), MessageType::MsgReadIndex);
    assert_eq!(wire.entries[0].data.len(), 16);
    wire.entries[0].data.to_vec()
}

fn cancel_wave(cluster: &mut RuntimeRaftCluster, active: ClusterEpoch) -> ClusterEpoch {
    let id = cluster.leader_id().unwrap();
    let raft = cluster.node(id);
    let old = raft.partition_snapshot().unwrap().epoch;
    raft.propose_primary_rebalance(hydracache::PrimaryRebalanceCommand::Cancel {
        id: active,
        at_epoch: old,
    })
    .unwrap();
    cluster.drain_until_idle(raft.take_outbound_messages());
    cluster.tick_node(id);
    let epoch = raft.partition_snapshot().unwrap().epoch;
    assert_eq!(epoch.value(), old.value() + 1);
    epoch
}

fn assert_first_effect(
    cluster: &RuntimeRaftCluster,
    fixture: &Fixture,
    prefix: PartitionValuePrefix,
) {
    assert_eq!(prefix.version, 1);
    assert_eq!(fixture.owner.owner_applies(), 1);
    let hash = fixture.owner.assert_put_history(prefix, &[b"first"]);
    for replica in &fixture.transport.replicas {
        assert_eq!(replica.replica_applies(), 1);
        assert_eq!(replica.assert_put_history(prefix, &[b"first"]), hash);
    }
    assert_single_prefix_proposal(cluster, prefix);
}

async fn fresh_get(
    backend: &ValueBackend<hydracache_cluster_raft::InMemoryRaftLogStore>,
    cluster: &mut RuntimeRaftCluster,
    prefix: PartitionValuePrefix,
    used_contexts: &[Vec<u8>],
) {
    let (sink, mut messages) = record_requests();
    let owner = backend.replica.clone();
    let read = RaftOwnerReadBackend::new(
        backend.raft.clone(),
        sink,
        owner.clone(),
        owner.local.clone(),
        D2_PARTITION_COUNT,
        owner.replication,
    );
    let (ns, key) = parts();
    let request = ClientRequest::Get { ns, key };
    let read = read.read_at_proven("tenant", &request, Instant::now() + WRITE_WAIT, None);
    let mut read = std::pin::pin!(read);
    let packet = next_quorum(read.as_mut(), &mut messages).await;
    assert!(!used_contexts.contains(&quorum_context(&packet)));
    cluster.drain_until_idle([packet]);
    assert_eq!(
        read.await,
        Ok((
            ClientResponse::Value {
                value: Some(b"first".to_vec())
            },
            prefix.into()
        ))
    );
}

#[tokio::test(start_paused = true)]
async fn plan020_retry_proofs_only() {
    for cause in ["lost", "busy-storage", "behind", "busy-read", "new-epoch"] {
        let mut group = Group::new().await;
        let mut probes = track_probes(&mut group);
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = group;
        let backup = &fixture.transport.replicas[0];
        let (proposed, release) = fixture.owner.pause_put_reply();
        let input = ClientRequestEnvelope::new("retry-proofs", put(b"first"));
        let deadline = Instant::now() + Duration::from_millis(40);
        let mut op =
            std::pin::pin!(backend.write_at_proven("tenant", &input, 1024, deadline, None));
        let (prefix, initial) =
            proposed_with_proof(&mut cluster, &backend, &mut messages, op.as_mut(), proposed).await;
        if cause == "behind" {
            cluster.filters().isolate(3, [1, 2]);
            super::super::route_fixture::propose_wave(&mut cluster, &fixture.owner, unrelated);
            cluster.tick_node(1);
        } else {
            start_wave(&mut cluster, &fixture.owner, unrelated);
        }
        let epoch = backend.raft.partition_snapshot().unwrap().epoch;
        let stalled = if cause == "busy-read" {
            (0..256)
                .map(|_| backend.raft.begin_read_index().unwrap().0)
                .collect::<Vec<_>>()
        } else {
            Vec::new()
        };
        if cause == "behind" {
            assert_eq!(
                fixture.transport.raft.partition_snapshot().unwrap().epoch,
                prefix.epoch
            );
        }
        release.send(()).unwrap();
        let first = next_probe(op.as_mut(), &mut probes, backup, prefix, epoch).await;
        let start = Instant::now();
        let next_epoch = if cause == "new-epoch" {
            cancel_wave(&mut cluster, epoch)
        } else {
            epoch
        };
        let answer = match cause {
            "lost" => ProbeAnswer::Lost,
            "busy-storage" => ProbeAnswer::Busy,
            _ => ProbeAnswer::Exact,
        };
        first.answer.send(answer).unwrap();
        assert!(poll_once(op.as_mut()).is_pending());
        drop(stalled);
        if cause == "behind" {
            cluster.filters().recover();
            cluster.tick_node(1);
            assert_eq!(
                fixture.transport.raft.partition_snapshot().unwrap().epoch,
                epoch
            );
        }
        tokio::time::advance(Duration::from_millis(4)).await;
        assert!(poll_once(op.as_mut()).is_pending());
        assert!(probes.try_recv().is_err());
        assert!(messages.try_recv().is_err());
        tokio::time::advance(Duration::from_millis(1)).await;
        let second = next_probe(op.as_mut(), &mut probes, backup, prefix, next_epoch).await;
        assert_eq!(Instant::now() - start, Duration::from_millis(5));
        second.answer.send(ProbeAnswer::Exact).unwrap();
        let fresh = next_quorum(op.as_mut(), &mut messages).await;
        let context = quorum_context(&fresh);
        assert_ne!(context, initial);
        cluster.drain_until_idle([fresh]);
        assert_eq!(op.await, Ok((ClientResponse::Stored, Some(prefix.into()))));
        assert!(probes.try_recv().is_err());
        assert_first_effect(&cluster, &fixture, prefix);
        fresh_get(&backend, &mut cluster, prefix, &[initial, context]).await;
        eprintln!(
            "retry cause={cause} F={epoch:?}->{next_epoch:?} attempts=2 delay_ms=5 P={prefix:?}"
        );
    }
}

fn poll_once<F: Future>(op: Pin<&mut F>) -> std::task::Poll<F::Output> {
    op.poll(&mut std::task::Context::from_waker(std::task::Waker::noop()))
}

#[cfg(feature = "od7-read-trace")]
pub(in crate::imap_value_plane::tests) async fn capture_confirmation_trace(
    case: &str,
) -> (put_path::Path, Vec<serde_json::Value>) {
    use crate::imap_owner_read::m3_read_trace;

    let mut group = Group::new().await;
    let mut probes = track_probes(&mut group);
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    let (before, watch) = backend.watch_put_route(fixture.partition).unwrap();
    assert!(watch.is_some());
    let route = CheckedPutRoute {
        epoch: before.epoch,
        watch,
    };
    let (paths, mut path_rows) = mpsc::unbounded_channel();
    let (reads, mut read_rows) = mpsc::unbounded_channel();
    let (proposed, release) = fixture.owner.pause_put_reply();
    let input = ClientRequestEnvelope::new("confirmation-trace", put(b"first"));
    let deadline = Instant::now() + Duration::from_millis(40);
    let write = async {
        if case == "refused" {
            backend
                .write_at_forwarded_put("tenant", &input, 1024, deadline, route, |view, _| {
                    Some(view.epoch)
                })
                .await
        } else {
            backend
                .write_at_direct_route("tenant", &input, 1024, deadline, route, |view, _| {
                    (view.epoch.value() == before.epoch.value() + 1
                        && fixture
                            .owner
                            .placement(view, fixture.partition)
                            .is_some_and(|roles| roles.primary == fixture.owner.local))
                    .then_some(view.epoch)
                })
                .await
        }
    };
    let mut operation =
        Box::pin(put_path::CAPTURE.scope(paths, m3_read_trace::CAPTURE.scope(reads, write)));
    let initial = next_quorum(operation.as_mut(), &mut messages).await;
    let active = if case == "refresh-retry" {
        start_wave(&mut cluster, &fixture.owner, unrelated);
        let fresh = next_quorum(operation.as_mut(), &mut messages).await;
        assert_ne!(quorum_context(&fresh), quorum_context(&initial));
        cluster.drain_until_idle([fresh]);
        Some(backend.raft.partition_snapshot().unwrap().epoch)
    } else {
        cluster.drain_until_idle([initial]);
        None
    };
    let prefix = tokio::select! {
        reply = &mut operation => panic!("write completed before proposal: {reply:?}"),
        prefix = proposed => prefix.unwrap(),
    };
    cluster.drain_until_idle(backend.raft.take_outbound_messages());
    cluster.tick_node(1);
    assert_first_effect(&cluster, &fixture, prefix);

    if case == "ordinary" {
        release.send(()).unwrap();
        assert_eq!(
            operation.await,
            Ok((ClientResponse::Stored, Some(prefix.into())))
        );
    } else {
        let first = if let Some(active) = active {
            cancel_wave(&mut cluster, active)
        } else {
            start_wave(&mut cluster, &fixture.owner, unrelated);
            let started = backend.raft.partition_snapshot().unwrap().epoch;
            cancel_wave(&mut cluster, started)
        };
        release.send(()).unwrap();
        let replica = &fixture.transport.replicas[0];
        let probe = next_probe(operation.as_mut(), &mut probes, replica, prefix, first).await;
        match case {
            "refused" => {
                start_wave(&mut cluster, &fixture.owner, prefix.partition);
                probe.answer.send(ProbeAnswer::Lost).unwrap();
                assert_eq!(operation.await, Err(ambiguous()));
                assert!(Instant::now() < deadline);
            }
            "expired" => {
                tokio::time::advance(Duration::from_millis(40)).await;
                assert_eq!(operation.await, Err(ambiguous()));
                drop(probe);
            }
            "cancelled" => {
                probe.answer.send(ProbeAnswer::Exact).unwrap();
                let _held = next_quorum(operation.as_mut(), &mut messages).await;
                drop(operation);
            }
            "image-absent" | "image-unreadable" => {
                probe.answer.send(ProbeAnswer::Exact).unwrap();
                let fresh = next_quorum(operation.as_mut(), &mut messages).await;
                cluster.drain_until_idle([fresh]);
                let journal = &fixture.owner.journal;
                if case == "image-unreadable" {
                    journal.fail_reads_for_test(Some(prefix.partition));
                } else {
                    let last = fixture.transport.last.lock().unwrap().clone().unwrap();
                    let mut other = last.mutation;
                    other.previous = prefix.digest;
                    other.record = next_record(
                        prefix.partition,
                        first,
                        Some(prefix),
                        Some(b"other".to_vec()),
                    )
                    .unwrap();
                    assert_eq!(
                        journal.apply(Some(prefix), other, true).unwrap(),
                        ApplyResult::Flushed
                    );
                }
                assert_eq!(operation.await, Err(ambiguous()), "{case}");
                journal.fail_reads_for_test(None);
            }
            "two-transitions" | "refresh-retry" => {
                let probe = if case == "refresh-retry" {
                    probe.answer.send(ProbeAnswer::WrongEcho).unwrap();
                    assert!(poll_once(operation.as_mut()).is_pending());
                    start_wave(&mut cluster, &fixture.owner, unrelated);
                    let next = backend.raft.partition_snapshot().unwrap().epoch;
                    tokio::time::advance(Duration::from_millis(5)).await;
                    next_probe(operation.as_mut(), &mut probes, replica, prefix, next).await
                } else {
                    probe
                };
                probe.answer.send(ProbeAnswer::Exact).unwrap();
                let fresh = next_quorum(operation.as_mut(), &mut messages).await;
                cluster.drain_until_idle([fresh]);
                assert_eq!(
                    operation.await,
                    Ok((ClientResponse::Stored, Some(prefix.into())))
                );
            }
            _ => panic!("unknown trace case {case}"),
        }
    }

    let path = path_rows.try_recv().expect("owner path");
    assert!(path_rows.try_recv().is_err());
    let reads = std::iter::from_fn(|| read_rows.try_recv().ok()).collect();
    (path, reads)
}

#[tokio::test(start_paused = true)]
async fn plan020_exact_images_and_echo_required() {
    for fault in [
        ProbeAnswer::Lost,
        ProbeAnswer::WrongEcho,
        ProbeAnswer::EchoGeneration,
        ProbeAnswer::EchoEpoch,
        ProbeAnswer::WrongSource,
        ProbeAnswer::WrongTarget,
        ProbeAnswer::OldRequestEpoch,
        ProbeAnswer::WrongWireEpoch,
        ProbeAnswer::WrongRequired,
        ProbeAnswer::EmptyImage,
        ProbeAnswer::Exact,
    ] {
        let mut group = Group::new().await;
        let mut probes = track_probes(&mut group);
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = group;
        let (proposed, release) = fixture.owner.pause_put_reply();
        let input = ClientRequestEnvelope::new("require-proof", put(b"first"));
        let deadline = Instant::now() + Duration::from_millis(8);
        let mut op =
            std::pin::pin!(backend.write_at_proven("tenant", &input, 1024, deadline, None));
        let (prefix, initial) =
            proposed_with_proof(&mut cluster, &backend, &mut messages, op.as_mut(), proposed).await;
        start_wave(&mut cluster, &fixture.owner, unrelated);
        let epoch = backend.raft.partition_snapshot().unwrap().epoch;
        release.send(()).unwrap();
        let probe = next_probe(
            op.as_mut(),
            &mut probes,
            &fixture.transport.replicas[0],
            prefix,
            epoch,
        )
        .await;
        probe.answer.send(fault).unwrap();
        let mut contexts = vec![initial];
        if matches!(fault, ProbeAnswer::Exact) {
            let fresh = next_quorum(op.as_mut(), &mut messages).await;
            contexts.push(quorum_context(&fresh));
        } else {
            assert!(poll_once(op.as_mut()).is_pending());
            assert!(messages.try_recv().is_err(), "{fault:?}");
            tokio::time::advance(Duration::from_millis(5)).await;
            let probe = next_probe(
                op.as_mut(),
                &mut probes,
                &fixture.transport.replicas[0],
                prefix,
                epoch,
            )
            .await;
            probe.answer.send(fault).unwrap();
            assert!(poll_once(op.as_mut()).is_pending());
        }
        assert_eq!(op.await, Err(ambiguous()), "{fault:?}");
        assert_eq!(Instant::now(), deadline);
        assert!(messages.try_recv().is_err());
        assert!(probes.try_recv().is_err());
        assert_first_effect(&cluster, &fixture, prefix);
        fresh_get(&backend, &mut cluster, prefix, &contexts).await;
        eprintln!("refused {fault:?} with preserved P={prefix:?}");
    }
}
