use super::*;
use crate::cluster_status::{Reachability, ReshardPhase};
use crate::config::DistributedHc2Config;
use crate::imap_hc2_route::RoutedValueBackend;
use crate::imap_ops::IMapOps;
use crate::imap_owner_read::RaftOwnerReadBackend;
use crate::imap_replicated_read::{ReplicaReadScope, D2_PARTITION_COUNT};
use crate::imap_topology::PartitionTopology;
use crate::imap_value_plane::{ValueBackend, ValueReplica};
use hydracache::{
    ClusterCandidate, ClusterControlPlane, ClusterMember, ClusterNodeId, RaftMetadataSnapshot,
    ReplicationConfig,
};
use hydracache_client_hc2::wire::{
    client_envelope::Message as Input, client_plane_alpha_client::ClientPlaneAlphaClient,
    invocation_request::Operation, invocation_response::Result as ResultKind, Cancel, GetRequest,
    Handshake, PutRequest,
};
use hydracache_cluster_raft::{
    InMemoryRaftMessageSink, RaftMetadataRuntime, RaftMetadataRuntimeConfig, RaftPartitionSnapshot,
    SledRaftLogStore,
};
use rustls::pki_types::{pem::PemObject, CertificateDer};
use tonic::transport::{ClientTlsConfig, Endpoint};

#[path = "../tests/support/hc2_pki.rs"]
mod pki;

#[derive(Debug)]
struct Grid(Arc<RaftMetadataRuntime<SledRaftLogStore>>);
impl GridControlPlaneHandle for Grid {
    fn begin_drain(&self) {}
    fn snapshot(&self) -> RaftMetadataSnapshot {
        unreachable!()
    }
    fn members(&self) -> Vec<ClusterMember> {
        self.0.members()
    }
    fn partition_snapshot(&self) -> Option<RaftPartitionSnapshot> {
        self.0.partition_snapshot()
    }
    fn raft_leader_id(&self) -> Option<String> {
        Some("1".into())
    }
    fn has_quorum(&self) -> bool {
        true
    }
    fn voter_count(&self) -> u32 {
        1
    }
    fn voter_ids(&self) -> Vec<u64> {
        vec![1]
    }
    fn reachability(&self, _: &ClusterNodeId) -> Reachability {
        Reachability::Reachable
    }
    fn reshard_phase(&self) -> ReshardPhase {
        ReshardPhase::Idle
    }
    fn is_draining(&self) -> bool {
        false
    }
}

fn scope() -> ReplicaReadScope {
    ReplicaReadScope::new(
        "tenant".into(),
        Namespace::new("hc2").unwrap(),
        std::num::NonZeroU64::MIN,
        crate::imap_hc2_route::decode_key,
    )
}
fn partition(key: &[u8]) -> hydracache::PartitionId {
    scope().locate(key.to_vec()).unwrap().0
}
const A: &[u8] = b"alpha";
fn other(same: bool) -> Bytes {
    let id = partition(A);
    (0..10000)
        .map(|i| Bytes::from(format!("other-{i}")))
        .find(|k| (partition(k) == id) == same)
        .unwrap()
}

fn envelope(id: u64, message: Input) -> ClientEnvelope {
    ClientEnvelope {
        generation: HC2_GENERATION,
        connection_generation: 7,
        correlation_id: id,
        message: Some(message),
    }
}
fn invoke(id: u64, key: impl Into<Bytes>, value: Option<&'static [u8]>) -> ClientEnvelope {
    let key = key.into();
    let op = match value {
        Some(val) => Operation::Put(PutRequest {
            key,
            value: Bytes::from_static(val),
            ttl_ms: 0,
        }),
        None => Operation::Get(GetRequest { key }),
    };
    envelope(
        id,
        Input::Invocation(InvocationRequest {
            meta: Some(RequestMeta {
                tenant: "tenant".into(),
                deadline_unix_ms: unix_time_ms() + 5000,
                ..Default::default()
            }),
            operation: Some(op),
        }),
    )
}
fn cancel(id: u64, target: u64) -> ClientEnvelope {
    envelope(
        id,
        Input::Cancel(Cancel {
            correlation_id: target,
            safe_reason: String::new(),
        }),
    )
}

use crate::imap_value_plane::{ReplicaApply, ReplicaApplyAck, ReplicaPrefix, ReplicaTransport};
struct Backup {
    raft: Arc<RaftMetadataRuntime<SledRaftLogStore>>,
    source: ClusterNodeId,
    replica: ValueReplica,
}
#[async_trait::async_trait]
impl ReplicaTransport for Backup {
    async fn apply(&self, r: ReplicaApply) -> hydracache::CacheResult<ReplicaApplyAck> {
        self.replica.apply_replica(
            &self.raft.partition_snapshot().unwrap(),
            self.source.as_str(),
            r.epoch(),
            r,
        )
    }
    async fn probe(&self, _: ReplicaPrefix) -> hydracache::CacheResult<ReplicaPrefix> {
        unreachable!()
    }
}

struct Fixture {
    topology: PartitionTopology,
    service: Hc2ClientPlaneService,
    events: mpsc::UnboundedReceiver<Event>,
    pki: pki::TestPki,
    dir: tempfile::TempDir,
}
impl Fixture {
    async fn new(hold: u64) -> Self {
        let dir = tempfile::tempdir().unwrap();
        let raft = Arc::new(
            RaftMetadataRuntime::sled_with_config(
                RaftMetadataRuntimeConfig::single_node("p3", 1),
                dir.path().join("raft"),
            )
            .unwrap(),
        );
        raft.join_member(ClusterCandidate::member("a"))
            .await
            .unwrap();
        raft.join_member(ClusterCandidate::member("b"))
            .await
            .unwrap();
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
        let placement = topology.placement(partition(A)).unwrap();
        let local = placement.primary;
        let backup = placement.backups[0].clone();
        let transport = Arc::new(Backup {
            raft: raft.clone(),
            source: local.node.clone(),
            replica: ValueReplica::open(
                &dir.path().join("backup"),
                backup.clone(),
                scope(),
                replication,
            )
            .unwrap(),
        });
        let pki = pki::pki();
        let cert = CertificateDer::from_pem_slice(pki.client_cert.as_bytes()).unwrap();
        let profile = DistributedHc2Config {
            tenant: "tenant".into(),
            client_cert_sha256: hex(&Sha256::digest(cert.as_ref())),
            value_plane: Default::default(),
            chrony: None,
        };
        let ops = Arc::new(IMapOps::new(profile.value_plane.clone()));
        ops.record_compatible(&raft.partition_snapshot().unwrap(), vec![backup]);
        let replica = Arc::new(
            ValueReplica::open(
                &dir.path().join("values"),
                local.clone(),
                scope(),
                replication,
            )
            .unwrap()
            .with_operations(Some(ops)),
        );
        let sink = Arc::new(InMemoryRaftMessageSink::default());
        let read = RaftOwnerReadBackend::new(
            raft.clone(),
            sink.clone(),
            replica.clone(),
            local,
            D2_PARTITION_COUNT,
            replication,
        );
        let backend = Arc::new(ValueBackend {
            raft: raft.clone(),
            raft_transport: sink,
            value_transport: Some(transport),
            replica,
            read,
        });
        let principal = profile.principal();
        let routed = Arc::new(RoutedValueBackend::new(backend, profile, 128 * 1024));
        let dispatcher = Arc::new(
            ClientSurfaceDispatcher::from_backend(Default::default(), routed.clone()).unwrap(),
        );
        let mut service = Hc2ClientPlaneService::distributed(
            dispatcher,
            "p3",
            Arc::new(Grid(raft)),
            principal,
            routed,
        );
        assert!(service.p3.is_none());
        let (tx, events) = mpsc::unbounded_channel();
        service.p3 = Some(Arc::new(Window {
            sending: AtomicBool::new(false),
            permit: Semaphore::new(1),
            events: tx,
            hold,
            release: Semaphore::new(0),
        }));
        Self {
            service,
            events,
            pki,
            dir,
            topology,
        }
    }
    fn b(&self) -> Bytes {
        (0..10000)
            .map(|i| Bytes::from(format!("other-{i}")))
            .find(|k| {
                partition(k) != partition(A)
                    && self.topology.placement(partition(k)).unwrap().primary
                        == self.topology.placement(partition(A)).unwrap().primary
            })
            .unwrap()
    }
    fn window(&self) -> &Window {
        self.service.p3.as_deref().unwrap()
    }
    fn cx<'a>(&'a self, output: &'a OutboundQueue) -> Connection<'a> {
        Connection {
            service: &self.service,
            peer_id: &self.service.member.as_ref().unwrap().principal,
            identity: SessionIdentity {
                protocol_generation: HC2_GENERATION,
                connection_generation: 7,
            },
            outbound: output,
            window: self.window(),
        }
    }
    fn idle(&self) {
        assert_eq!(self.window().permit.available_permits(), 1);
        assert_eq!(self.service.operations().unwrap().inflight(), 0);
        assert_eq!(self.service.accounting().pending_invocations, 0);
    }
    async fn event(&mut self) -> Event {
        tokio::time::timeout(Duration::from_secs(3), self.events.recv())
            .await
            .unwrap()
            .unwrap()
    }
    async fn rpc(
        &self,
    ) -> (
        mpsc::Sender<ClientEnvelope>,
        Streaming<ServerEnvelope>,
        watch::Sender<bool>,
        tokio::task::JoinHandle<Result<(), crate::Hc2ServeError>>,
    ) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let (cert, key, ca) = pki::write_pki(self.dir.path(), &self.pki);
        let server_tls = Hc2ListenerTls::from_server_config(&TlsConfig {
            enabled: true,
            cert_path: Some(cert),
            key_path: Some(key),
            ca_path: Some(ca),
            ..Default::default()
        })
        .unwrap();
        let (stop, rx) = watch::channel(false);
        let server = tokio::spawn(serve_hc2_listener(
            listener,
            self.service.clone(),
            server_tls,
            rx,
        ));
        let channel = Endpoint::from_shared(format!("https://{address}"))
            .unwrap()
            .tls_config(
                ClientTlsConfig::new()
                    .domain_name("localhost")
                    .ca_certificate(Certificate::from_pem(&self.pki.ca))
                    .identity(Identity::from_pem(
                        &self.pki.client_cert,
                        &self.pki.client_key,
                    )),
            )
            .unwrap()
            .connect()
            .await
            .unwrap();
        let mut client = ClientPlaneAlphaClient::new(channel);
        let (tx, rx) = mpsc::channel(8);
        tx.send(envelope(
            1,
            Input::Handshake(Handshake {
                generation: HC2_GENERATION,
                client_id: "client".into(),
                requested: vec![Capability::Data as i32],
                connection_generation: 7,
            }),
        ))
        .await
        .unwrap();
        let mut replies = client
            .open(ReceiverStream::new(rx))
            .await
            .unwrap()
            .into_inner();
        assert!(matches!(
            replies.message().await.unwrap().unwrap().message,
            Some(server_envelope::Message::Handshake(_))
        ));
        assert_eq!(self.service.accounting().active_connections, 1);
        (tx, replies, stop, server)
    }
}

async fn reply(rx: &mut Streaming<ServerEnvelope>, id: u64) -> ResultKind {
    let frame = tokio::time::timeout(Duration::from_secs(4), rx.message())
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    assert_eq!(frame.correlation_id, id);
    let Some(server_envelope::Message::Invocation(response)) = frame.message else {
        panic!("expected invocation")
    };
    response
        .result
        .unwrap_or_else(|| panic!("id {id} response {:?}", response.meta))
}

fn value(result: ResultKind, expected: &[u8]) {
    let ResultKind::Value(v) = result else {
        panic!("expected value: {result:?}")
    };
    assert!(v.found);
    assert_eq!(v.value.as_ref(), expected);
}

#[tokio::test]
async fn delayed_first_get_distinct_proofs_and_ordered_values_on_one_rpc() {
    let mut f = Fixture::new(4).await;
    let (tx, mut rx, stop, server) = f.rpc().await;
    let b = f.b();
    for (id, key, val) in [
        (2, Bytes::from_static(A), b"first".as_slice()),
        (3, b.clone(), b"second".as_slice()),
    ] {
        tx.send(invoke(id, key, Some(val))).await.unwrap();
        assert!(matches!(
            reply(&mut rx, id).await,
            ResultKind::Mutation(MutationResult { applied: true })
        ));
    }
    tx.send(invoke(4, A, None)).await.unwrap();
    let Event::Proof(4, proof_a) = f.event().await else {
        panic!("A did not get ReadIndex")
    };
    tx.send(invoke(5, b, None)).await.unwrap();
    let Event::Proof(5, proof_b) = f.event().await else {
        panic!("B did not get ReadIndex")
    };
    assert_ne!(proof_a, proof_b);
    assert_eq!(f.event().await, Event::Ready(5));
    assert!(f.events.is_empty());
    assert_eq!(f.service.operations().unwrap().inflight(), 2);
    f.window().release.add_permits(1);
    value(reply(&mut rx, 4).await, b"first");
    value(reply(&mut rx, 5).await, b"second");
    assert_eq!(f.event().await, Event::Ready(4));
    assert_eq!(f.event().await, Event::Sent(4));
    assert_eq!(f.event().await, Event::Sent(5));
    drop(tx);
    assert!(rx.message().await.unwrap().is_none());
    drop(rx);
    stop.send(true).unwrap();
    server.await.unwrap().unwrap();
    f.idle();
}

#[tokio::test]
async fn same_key_same_partition_and_put_cannot_overtake() {
    for case in 0..3 {
        let mut f = Fixture::new(3).await;
        let (tx, mut rx, stop, server) = f.rpc().await;
        tx.send(invoke(2, A, Some(b"before"))).await.unwrap();
        assert!(matches!(reply(&mut rx, 2).await, ResultKind::Mutation(_)));
        tx.send(invoke(3, A, None)).await.unwrap();
        assert!(matches!(f.event().await, Event::Proof(3, _)));
        // Start each deadline in its own case, after A reaches the barrier.
        let second = match case {
            0 => invoke(4, A, None),
            1 => invoke(4, other(true), None),
            2 => invoke(4, A, Some(b"after")),
            _ => unreachable!(),
        };
        tx.send(second).await.unwrap();
        assert_eq!(f.event().await, Event::Deferred(4));
        tx.send(invoke(5, A, None)).await.unwrap();
        f.window().release.add_permits(1);
        value(reply(&mut rx, 3).await, b"before");
        let expected = match (case, reply(&mut rx, 4).await) {
            (2, ResultKind::Mutation(MutationResult { applied: true })) => b"after".as_slice(),
            (0, v @ ResultKind::Value(_)) => {
                value(v, b"before");
                b"before".as_slice()
            }
            (1, ResultKind::Value(v)) if !v.found => b"before".as_slice(),
            e => panic!("bad intervening result: {e:?}"),
        };
        value(reply(&mut rx, 5).await, expected);
        drop(tx);
        assert!(rx.message().await.unwrap().is_none());
        drop(rx);
        stop.send(true).unwrap();
        server.await.unwrap().unwrap();
        f.idle();
    }
}

#[tokio::test]
async fn cancel_one_position_repeatedly_preserves_the_other() {
    for target in [2, 3] {
        let mut f = Fixture::new(2).await;
        let (tx, mut rx, stop, server) = f.rpc().await;
        tx.send(invoke(2, A, None)).await.unwrap();
        tx.send(invoke(3, f.b(), None)).await.unwrap();
        let event = f.event().await;
        assert!(matches!(event, Event::Proof(2, _)), "{event:?}");
        assert!(matches!(f.event().await, Event::Proof(3, _)));
        assert_eq!(f.event().await, Event::Ready(3));
        tx.send(cancel(4, target)).await.unwrap();
        tx.send(cancel(5, target)).await.unwrap();
        assert_eq!(f.event().await, Event::Cancelled(target));
        f.window().release.add_permits(1);
        assert!(matches!(
            reply(&mut rx, 5 - target).await,
            ResultKind::Value(_)
        ));
        tx.send(invoke(6, A, None)).await.unwrap();
        assert!(matches!(reply(&mut rx, 6).await, ResultKind::Value(_)));
        drop(tx);
        assert!(rx.message().await.unwrap().is_none());
        drop(rx);
        stop.send(true).unwrap();
        server.await.unwrap().unwrap();
        f.idle();
    }
}

#[tokio::test]
async fn stream_loss_releases_proof_and_waiting_reply() {
    let f = Fixture::new(2).await;
    let (output, rx) = OutboundQueue::new(2);
    let cx = f.cx(&output);
    let mut look = Lookahead::new(1, true);
    let mut input = futures_util::stream::iter([Ok(invoke(3, f.b(), None))])
        .chain(futures_util::stream::pending());
    {
        let job = look.process(&cx, &mut input, invoke(2, A, None), true);
        tokio::pin!(job);
        tokio::select! {
            _=&mut job=>panic!("unexpected completion"),
            _=until_events(&f,3)=>{}
        }
        drop(rx);
        assert!(matches!(job.await,Err(e) if e.code()==tonic::Code::Cancelled));
    }
    f.idle();
}

#[tokio::test]
async fn full_queue_holds_both_replies_in_order_and_releases_budget() {
    for bytes in [false, true] {
        let f = Fixture::new(2).await;
        let (out, mut rx) = OutboundQueue::new(1);
        let cx = f.cx(&out);
        let mut look = Lookahead::new(1, true);
        let mut input = futures_util::stream::iter([Ok(invoke(3, f.b(), None))]);
        let blocked = if bytes {
            Some(
                out.byte_budget
                    .acquire_many(HC2_OUTBOUND_QUEUE_BYTE_BUDGET as u32)
                    .await
                    .unwrap(),
            )
        } else {
            out.send(Err(Status::unavailable("occupied")))
                .await
                .unwrap();
            None
        };
        {
            let job = look.process(&cx, &mut input, invoke(2, A, None), true);
            tokio::pin!(job);
            tokio::select! {
                _=&mut job=>panic!("completed despite full queue"),
                _=until_events(&f,3)=>{}
            }
            f.window().release.add_permits(1);
            tokio::select! {
                _=&mut job=>panic!("overtook blocked head"),
                _=until_events(&f,4)=>{}
            }
            if bytes {
                drop(blocked)
            } else {
                assert!(rx.recv().await.unwrap().frame.is_err());
            }
            let (done, ids) = tokio::join!(&mut job, async {
                let mut ids = Vec::new();
                for _ in 0..2 {
                    ids.push(rx.recv().await.unwrap().frame.unwrap().correlation_id);
                }
                ids
            });
            assert!(done.is_ok());
            assert_eq!(ids, [2, 3]);
        }
        f.idle();
        assert_eq!(
            out.byte_budget.available_permits(),
            HC2_OUTBOUND_QUEUE_BYTE_BUDGET
        );
    }
}

async fn until_events(f: &Fixture, n: usize) {
    tokio::time::timeout(Duration::from_secs(3), async {
        while f.events.len() < n {
            tokio::task::yield_now().await;
        }
    })
    .await
    .expect("missing P3 progress event");
}

fn response_error(q: QueuedResponse) -> i32 {
    let Some(server_envelope::Message::Invocation(response)) = q.frame.unwrap().message else {
        panic!("missing invocation")
    };
    assert!(response.result.is_none());
    response.meta.unwrap().error
}

#[tokio::test]
async fn stale_route_rejected_without_owner_dispatch_and_scope_restored() {
    let f = Fixture::new(0).await;
    let (out, mut rx) = OutboundQueue::new(2);
    let cx = f.cx(&out);
    let frame = invoke(2, A, None);
    let mut stale = cx.select_get(&frame).unwrap();
    stale.scope[0] ^= 1;
    cx.run(frame, stale, None).await.unwrap();
    let code = response_error(rx.recv().await.unwrap());
    assert_eq!(code, StableErrorCode::StableErrorUnavailable as i32);
    assert_eq!(f.events.len(), 2); // ready + sent, no proof
    let frame = invoke(3, A, None);
    cx.run(frame.clone(), cx.select_get(&frame).unwrap(), None)
        .await
        .unwrap();
    assert_eq!(rx.recv().await.unwrap().frame.unwrap().correlation_id, 3);
    assert_eq!(f.events.len(), 5);
    f.idle();
}

#[tokio::test]
async fn ready_b_expiring_behind_head_loses_its_value() {
    let f = Fixture::new(0).await;
    let (out, mut rx) = OutboundQueue::new(2);
    let cx = f.cx(&out);
    let frame = invoke(2, A, None);
    let mut candidate = cx.select_get(&frame).unwrap();
    candidate.deadline = Instant::now() + Duration::from_secs(1);
    let deadline = candidate.deadline;
    let (tx, turn) = oneshot::channel();
    let job = cx.run(frame, candidate, Some(turn));
    tokio::pin!(job);
    tokio::select! {
        _=&mut job=>panic!("sent before turn"),
        _=until_events(&f,2)=>{}
    }
    tokio::time::sleep_until(deadline).await;
    tx.send(()).unwrap();
    job.await.unwrap();
    assert_eq!(
        response_error(rx.recv().await.unwrap()),
        StableErrorCode::StableErrorDeadlineExceeded as i32
    );
    f.idle();
}

#[tokio::test]
async fn invalid_generation_and_duplicate_live_id_drop_both_positions() {
    for duplicate in [false, true] {
        let f = Fixture::new(2).await;
        let (out, mut rx) = OutboundQueue::new(2);
        let cx = f.cx(&out);
        let mut b = invoke(if duplicate { 2 } else { 3 }, f.b(), None);
        if !duplicate {
            b.connection_generation += 1;
        }
        let mut input = futures_util::stream::iter([Ok(b)]);
        let result = Lookahead::new(1, true)
            .process(&cx, &mut input, invoke(2, A, None), true)
            .await;
        assert!(matches!(result,Err(e) if e.code()==tonic::Code::FailedPrecondition));
        assert!(rx.try_recv().is_err());
        f.idle();
    }
}

#[tokio::test]
async fn occupied_member_window_unnegotiated_data_and_unsafe_ids_fall_back() {
    let f = Fixture::new(0).await;
    let (out, _rx) = OutboundQueue::new(2);
    let cx = f.cx(&out);
    for (high, data, plain, busy) in [
        (1, true, true, true),
        (1, false, true, false),
        (3, true, true, false),
        (1, true, false, false),
    ] {
        let permit = busy.then(|| f.window().permit.try_acquire().unwrap());
        let mut look = Lookahead::new(high, data);
        let mut input = futures_util::stream::pending();
        assert!(matches!(
            look.process(&cx, &mut input, invoke(2, A, None), plain)
                .await
                .unwrap(),
            Next::Serial(_)
        ));
        drop(permit);
    }
    let mut frame = invoke(7, A, None);
    let Some(Input::Invocation(ref mut req)) = frame.message else {
        unreachable!()
    };
    req.meta.as_mut().unwrap().tenant = "other".into();
    assert!(cx.select_get(&frame).is_none());
    assert!(cx
        .select_get(&invoke(8, vec![1u8; MAX_REQUEST], None))
        .is_none());
    assert!(f.events.is_empty());
    f.idle();
}

#[tokio::test]
async fn stalled_output_times_out_without_leaking_permits() {
    let f = Fixture::new(0).await;
    let (out, mut rx) = OutboundQueue::new(1);
    out.send(Err(Status::unavailable("occupied")))
        .await
        .unwrap();
    let cx = f.cx(&out);
    let mut input = futures_util::stream::empty();
    let result = Lookahead::new(1, true)
        .process(&cx, &mut input, invoke(2, A, None), true)
        .await;
    assert!(matches!(result,Err(e) if e.code()==tonic::Code::DeadlineExceeded));
    assert!(rx.try_recv().unwrap().frame.is_err());
    assert!(rx.try_recv().is_err());
    assert_eq!(
        out.byte_budget.available_permits(),
        HC2_OUTBOUND_QUEUE_BYTE_BUDGET
    );
    f.idle();
}

#[tokio::test]
async fn drain_preserves_admitted_get_and_denies_deferred_put() {
    let mut f = Fixture::new(2).await;
    let (tx, mut rx, stop, server) = f.rpc().await;
    tx.send(invoke(2, A, None)).await.unwrap();
    assert!(matches!(f.event().await, Event::Proof(2, _)));
    tx.send(invoke(3, A, Some(b"not applied"))).await.unwrap();
    assert_eq!(f.event().await, Event::Deferred(3));
    f.service.operations().unwrap().begin_drain();
    f.window().release.add_permits(1);
    assert!(matches!(reply(&mut rx, 2).await, ResultKind::Value(_)));
    let denied = rx.message().await.unwrap().unwrap();
    assert_eq!(denied.correlation_id, 3);
    let Some(server_envelope::Message::Invocation(r)) = denied.message else {
        panic!("expected denial")
    };
    assert_eq!(
        r.meta.unwrap().error,
        StableErrorCode::StableErrorUnavailable as i32
    );
    assert!(r.result.is_none());
    drop(tx);
    assert!(rx.message().await.unwrap().is_none());
    drop(rx);
    stop.send(true).unwrap();
    server.await.unwrap().unwrap();
    f.idle();
}

#[tokio::test]
async fn default_member_stays_serial_without_test_window() {
    let mut f = Fixture::new(2).await;
    f.service.p3 = None;
    let (tx, mut rx, stop, server) = f.rpc().await;
    tx.send(invoke(3, A, None)).await.unwrap();
    tx.send(invoke(2, f.b(), None)).await.unwrap();
    for id in [3, 2] {
        assert!(matches!(reply(&mut rx, id).await, ResultKind::Value(_)));
    }
    drop(tx);
    assert!(rx.message().await.unwrap().is_none());
    drop(rx);
    stop.send(true).unwrap();
    server.await.unwrap().unwrap();
    assert!(f.events.is_empty());
    assert_eq!(f.service.operations().unwrap().inflight(), 0);
}

#[tokio::test]
async fn terminal_error_survives_full_queue() {
    let (out, rx) = OutboundQueue::new(1);
    let frame = ServerEnvelope {
        correlation_id: 11,
        ..Default::default()
    };
    out.send(Ok(frame)).await.unwrap();
    let (tx, terminal) = oneshot::channel();
    tx.send(Status::deadline_exceeded("stalled")).unwrap();
    let budget = out.byte_budget.clone();
    drop(out);
    let stream = responses(rx, terminal);
    tokio::pin!(stream);
    assert_eq!(stream.next().await.unwrap().unwrap().correlation_id, 11);
    assert_eq!(
        stream.next().await.unwrap().unwrap_err().code(),
        tonic::Code::DeadlineExceeded
    );
    assert!(stream.next().await.is_none());
    assert_eq!(budget.available_permits(), HC2_OUTBOUND_QUEUE_BYTE_BUDGET);
}
