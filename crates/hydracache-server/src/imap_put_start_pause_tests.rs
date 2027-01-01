//! Cooperative test ingress only. No process-wide or durable admission claim.
use super::*;
use crate::config::DistributedHc2Config;
use crate::imap_hc2_route::{OwnerCall, OwnerReply, RoutedValueBackend};
use crate::imap_ops::IMapOps;
use std::sync::{atomic::AtomicUsize, OnceLock, Weak};
use tokio::sync::RwLock;

#[path = "imap_put_late_restart_tests.rs"]
mod late_restart;

type Route = RoutedValueBackend<InMemoryRaftLogStore>;

// The dispatcher selects the route. An in-memory bridge replaces only the
// transport. Save the original packet so delivery can outlive the sender.
struct Bridge {
    replicas: Arc<PeerTransport>,
    remote: OnceLock<Weak<Route>>,
    source: String,
    sent: Mutex<Vec<Vec<u8>>>,
    hold: AtomicBool,
    arrived: Semaphore,
    resume: Semaphore,
}
impl Bridge {
    async fn deliver(&self, bytes: &[u8]) -> OwnerReply {
        let call: OwnerCall = serde_json::from_slice(bytes).unwrap();
        self.remote
            .get()
            .unwrap()
            .upgrade()
            .unwrap()
            .receive(&self.source, call.epoch.value(), call)
            .await
    }
}
#[async_trait::async_trait]
impl ReplicaTransport for Bridge {
    async fn apply(&self, r: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        self.replicas.apply(r).await
    }
    async fn probe(&self, r: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        self.replicas.probe(r).await
    }
    async fn call_owner(
        &self,
        r: &OwnerCall,
        _deadline: Option<tokio::time::Instant>,
    ) -> Result<OwnerReply, OwnerCallError> {
        let data = serde_json::to_vec(r).unwrap();
        self.sent.lock().unwrap().push(data.clone());
        if self.hold.load(Ordering::Acquire) {
            self.arrived.add_permits(1);
            self.resume.acquire().await.unwrap().forget();
        }
        Ok(self.deliver(&data).await)
    }
}
struct Ingress {
    admission: RwLock<()>,
    // Dropping a future must not erase the obligation. No timeout or restart
    // releases this debt in this test. Only a proved decision can do that.
    unresolved: AtomicUsize,
    route: Arc<Route>,
    link: Arc<Bridge>,
    identity: ClientIdentity,
    dispatcher: ClientSurfaceDispatcher,
}
impl Ingress {
    fn new(mut backend: ValueBackend<InMemoryRaftLogStore>, fixture: &Fixture) -> Self {
        let link = Arc::new(Bridge {
            replicas: fixture.transport.clone(),
            remote: OnceLock::new(),
            source: fixture.owner.local.node.as_str().to_owned(),
            sent: Mutex::new(Vec::new()),
            hold: AtomicBool::new(false),
            arrived: Semaphore::new(0),
            resume: Semaphore::new(0),
        });
        backend.value_transport = Some(link.clone());
        let config = DistributedHc2Config {
            tenant: "tenant".into(),
            client_cert_sha256: "a".repeat(64),
            value_plane: Default::default(),
            chrony: None,
        };
        let identity = ClientIdentity::new(config.principal(), &config.tenant).unwrap();
        let route = Arc::new(RoutedValueBackend::new(Arc::new(backend), config, 1024));
        let dispatcher =
            ClientSurfaceDispatcher::from_backend(Default::default(), route.clone()).unwrap();
        Self {
            link,
            route,
            dispatcher,
            identity,
            admission: RwLock::new(()),
            unresolved: AtomicUsize::new(0),
        }
    }
    async fn send(&self, id: &str, request: ClientRequest, until: Instant) -> ClientBackendOutcome {
        let _permit = self.route.operations().unwrap().enter(false).unwrap();
        self.dispatcher
            .dispatch_verified_request_with_deadline(
                &self.identity,
                ClientRequestEnvelope::new(id, request),
                Some(until),
            )
            .await
            .result
    }
    async fn write(
        &self,
        id: &str,
        req: ClientRequest,
        until: Instant,
    ) -> Option<ClientBackendOutcome> {
        let _slot = timeout_at(until, self.admission.read()).await.ok()?;
        if Instant::now() >= until {
            return None;
        }
        self.unresolved.fetch_add(1, Ordering::SeqCst);
        let result = self.send(id, req, until).await;
        if matches!(result, Ok(ClientResponse::Stored)) {
            self.unresolved.fetch_sub(1, Ordering::SeqCst);
        }
        Some(result)
    }
}
async fn setup() -> (Group, Peer) {
    let g = Group::with_replicas(|who, config| {
        Arc::new(
            ValueReplica::with_journal(ValueJournal::temporary(), who, scope(), config)
                .unwrap()
                .with_operations(Some(Arc::new(IMapOps::new(Default::default())))),
        )
    })
    .await;
    with_roster(g)
}
fn with_roster(g: Group) -> (Group, Peer) {
    let snapshot = g.backend.raft.partition_snapshot().unwrap();
    for replica in [&g.fixture.owner, &g.fixture.transport.replicas[0]] {
        replica.operations.as_ref().unwrap().record_compatible(
            &snapshot,
            snapshot
                .members
                .iter()
                .map(|m| PartitionMember {
                    node: m.node_id.clone(),
                    generation: m.generation,
                })
                .collect(),
        );
        assert!(replica.roster_compatible(&snapshot));
    }
    let p = peer(&g);
    (g, p)
}
fn connect(a: &Ingress, b: &Ingress) {
    assert!(a.link.remote.set(Arc::downgrade(&b.route)).is_ok());
    assert!(b.link.remote.set(Arc::downgrade(&a.route)).is_ok());
}
async fn pending<F: Future>(f: Pin<&mut F>) {
    tokio::select! {biased; _=f=>panic!("completed early"), _=std::future::ready(())=>{} }
}
struct Pause<'a> {
    _guards: [tokio::sync::RwLockWriteGuard<'a, ()>; 2],
    until: Instant,
}
async fn close<'a>(a: &'a Ingress, b: &'a Ingress, until: Instant) -> Option<Pause<'a>> {
    let (left, right) = timeout_at(until, async {
        tokio::join!(a.admission.write(), b.admission.write())
    })
    .await
    .ok()?;
    if Instant::now() >= until
        || [a, b]
            .iter()
            .any(|e| e.unresolved.load(Ordering::SeqCst) != 0)
    {
        return None;
    }
    Some(Pause {
        _guards: [left, right],
        until,
    })
}
impl Pause<'_> {
    fn authorized(
        &self,
        cluster: &RuntimeRaftCluster,
        initiator: &Arc<RaftMetadataRuntime<InMemoryRaftLogStore>>,
        proof: hydracache_cluster_raft::RaftReadIndexProof<'_, InMemoryRaftLogStore>,
        epoch: ClusterEpoch,
    ) -> bool {
        // Instance identity is an in-process test oracle. A remote protocol
        // would need fresh, durable authority instead of pointer equality.
        let local = initiator.snapshot();
        Arc::ptr_eq(initiator, &cluster.node(local.raft_node_id))
            && local.last_log_index == local.applied_index
            && Instant::now() < self.until
            && proof
                .with_snapshot(|view, _| {
                    view.epoch == epoch
                        && view.commit_index == view.applied_index
                        && view.primary_rebalance.is_none()
                })
                .unwrap_or(false)
    }
}
fn other(key: &StructuredKey, value: &[u8]) -> ClientRequest {
    let mut req = put(value);
    let ClientRequest::Put { key: k, .. } = &mut req else {
        unreachable!()
    };
    *k = key.clone();
    req
}

#[tokio::test(start_paused = true)]
async fn plan015_pause_before_both_routes_preserves_old_work_and_expires_waiters() {
    for forwarded in [false, true] {
        let (
            Group {
                mut cluster,
                backend,
                fixture,
                mut messages,
                unrelated,
            },
            peer,
        ) = setup().await;
        let Peer {
            backend: second,
            fixture: other_fixture,
            messages: mut other_rx,
            key,
        } = peer;
        let a = Ingress::new(backend, &fixture);
        let b = Ingress::new(second, &other_fixture);
        connect(&a, &b);
        let (left, right) = if forwarded { (&b, &a) } else { (&a, &b) };
        let deadline = Instant::now() + Duration::from_secs(2);
        let mut old_a = Box::pin(left.write("left", put(b"first"), deadline));
        let pa = capture_forward(old_a.as_mut(), &mut cluster, &mut messages).await;
        let mut old_b = Box::pin(right.write("right", other(&key, b"peer"), deadline));
        let read = take(old_b.as_mut(), &mut other_rx, MessageType::MsgReadIndex).await;
        let mut pause = Box::pin(close(&a, &b, deadline));
        pending(pause.as_mut()).await;
        let mut later = Box::pin(left.write("queued", put(b"next"), deadline));
        let expired = Instant::now() + Duration::from_millis(20);
        let mut stale = Box::pin(right.write("expires", other(&key, b"expired"), expired));
        pending(later.as_mut()).await;
        pending(stale.as_mut()).await;
        cluster.drain_until_idle([pa]);
        cluster.tick_node(1);
        assert_eq!(old_a.await, Some(Ok(ClientResponse::Stored)));
        pending(pause.as_mut()).await;
        // The second owner still needs the first owner as a replica.
        cluster.drain_until_idle([read]);
        let pb = take(old_b.as_mut(), &mut other_rx, MessageType::MsgPropose).await;
        cluster.drain_until_idle([pb]);
        cluster.tick_node(1);
        pending(pause.as_mut()).await;
        assert_eq!(old_b.await, Some(Ok(ClientResponse::Stored)));
        let closed = pause.await.unwrap();
        let first = last_mutation(&fixture).certificate();
        let second = last_mutation(&other_fixture).certificate();
        assert_eq!((first.version, second.version), (1, 1));
        assert_eq!(first.epoch, second.epoch);
        for (f, p) in [(&fixture, first), (&other_fixture, second)] {
            assert_images(f, p, 0);
        }
        let leader = cluster.node(1);
        let (req, out) = leader.begin_read_index().unwrap();
        cluster.drain_until_idle(out);
        let proof = req.complete().await.unwrap();
        let before = leader.snapshot().applied_index;
        let mut get = Box::pin(a.send(
            "read",
            ClientRequest::Get {
                ns: parts().0,
                key: parts().1,
            },
            deadline,
        ));
        let request = tokio::select! {_= &mut get=>panic!("GET bypassed ReadIndex"), m=messages.recv()=>m.unwrap()};
        assert_eq!(
            request.decode().unwrap().get_msg_type(),
            MessageType::MsgReadIndex
        );
        cluster.drain_until_idle([request]);
        assert_eq!(
            get.await.unwrap(),
            ClientResponse::Value {
                value: Some(b"first".to_vec())
            }
        );
        assert!(closed.authorized(&cluster, &leader, proof, first.epoch));
        start_wave(&mut cluster, &fixture.owner, unrelated);
        for p in [first, second] {
            assert_prefix_on_voters(&cluster, p.partition, before + 1, Some(p));
        }
        tokio::time::advance(Duration::from_millis(20)).await;
        pending(later.as_mut()).await;
        assert!(messages.try_recv().is_err() && other_rx.try_recv().is_err());
        drop(closed);
        assert_eq!(stale.await, None);
        let wave = capture_forward(later.as_mut(), &mut cluster, &mut messages).await;
        let new = last_mutation(&fixture).certificate();
        assert_eq!(
            (new.epoch.value(), new.previous, new.version),
            (first.epoch.value() + 1, first.digest, 2)
        );
        cluster.drain_until_idle([wave]);
        cluster.tick_node(1);
        assert_eq!(later.await, Some(Ok(ClientResponse::Stored)));
        assert!(Instant::now() < deadline);
        for p in [new, second] {
            assert_prefix_on_voters(&cluster, p.partition, before + 2, Some(p));
        }
        assert_eq!(install_counts(&fixture), (2, 2));
        assert_eq!(install_counts(&other_fixture), (1, 1));
        assert_images(&fixture, new, 0);
        assert_images(&other_fixture, second, 0);
        let epochs = |e: &Ingress| {
            e.link
                .sent
                .lock()
                .unwrap()
                .iter()
                .map(|data| {
                    serde_json::from_slice::<OwnerCall>(data)
                        .unwrap()
                        .epoch
                        .value()
                })
                .collect::<Vec<_>>()
        };
        let old = first.epoch.value();
        assert_eq!(
            epochs(left),
            if forwarded {
                vec![old, old + 1]
            } else {
                vec![]
            }
        );
        assert_eq!(epochs(right), if forwarded { vec![old] } else { vec![] });
        eprintln!("PLAN015 coordinated forwarded={forwarded} stored=3 expired=1 get=1 epoch={old}->{} index={before}->{} versions=2,1",new.epoch.value(),before+2);
    }
}

#[tokio::test(start_paused = true)]
async fn plan015_cancellation_keeps_the_pause_ineligible_until_resolution() {
    for owner_call in [true, false] {
        let (
            Group {
                mut cluster,
                backend,
                fixture,
                mut messages,
                ..
            },
            peer,
        ) = setup().await;
        let a = Ingress::new(backend, &fixture);
        let b = Ingress::new(peer.backend, &peer.fixture);
        connect(&a, &b);
        let deadline = Instant::now() + Duration::from_secs(2);
        b.link.hold.store(owner_call, Ordering::Release);
        let mut job = Box::pin(b.write("cancel", put(b"sent"), deadline));
        let leader = cluster.node(1);
        let before = leader.partition_snapshot().unwrap();
        let held = if owner_call {
            tokio::select! {_=&mut job=>panic!("owner packet not held"), p=b.link.arrived.acquire()=>p.unwrap().forget()}
            None
        } else {
            Some(capture_forward(job.as_mut(), &mut cluster, &mut messages).await)
        };
        drop(job);
        assert!(a.admission.try_write().is_ok() && b.admission.try_write().is_ok());
        assert_eq!(b.unresolved.load(Ordering::SeqCst), 1);
        assert!(close(&a, &b, deadline).await.is_none());
        assert_prefix_on_voters(&cluster, fixture.partition, before.applied_index, None);
        if let Some(packet) = held {
            cluster.drain_until_idle([packet]);
            cluster.tick_node(1);
        } else {
            let [bytes]: [Vec<u8>; 1] = b.link.sent.lock().unwrap().clone().try_into().unwrap();
            // The wire has wall time. A paused Tokio clock cannot expire it.
            let mut expired: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
            expired["expires_at_ms"] = 0.into();
            let refusal = b
                .link
                .deliver(&serde_json::to_vec(&expired).unwrap())
                .await
                .outcome
                .unwrap_err();
            assert_eq!(refusal.code, ClientErrorCode::DeadlineExceeded);
            assert!(messages.try_recv().is_err());
            assert_eq!(install_counts(&fixture), (0, 0));
            let mut late = Box::pin(b.link.deliver(&bytes));
            let msg = capture_forward(late.as_mut(), &mut cluster, &mut messages).await;
            cluster.drain_until_idle([msg]);
            cluster.tick_node(1);
            assert_eq!(late.await.outcome, Ok(ClientResponse::Stored));
        }
        let cert = last_mutation(&fixture).certificate();
        assert_eq!((cert.version, cert.epoch), (1, before.epoch));
        assert_prefix_on_voters(
            &cluster,
            fixture.partition,
            before.applied_index + 1,
            Some(cert),
        );
        assert_images(&fixture, cert, 0);
        assert_eq!(install_counts(&fixture), (1, 1));
        assert!(close(&a, &b, deadline).await.is_none());
        assert!(leader
            .partition_snapshot()
            .unwrap()
            .primary_rebalance
            .is_none());
        eprintln!(
            "PLAN015 cancelled owner_call={owner_call} late_apply=1 client_ack=0 pause=false"
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan015_old_replication_needs_an_open_backup() {
    let (
        Group {
            mut cluster,
            backend,
            fixture,
            mut messages,
            ..
        },
        peer,
    ) = setup().await;
    let a = Ingress::new(backend, &fixture);
    let b = Ingress::new(peer.backend, &peer.fixture);
    connect(&a, &b);
    let deadline = Instant::now() + Duration::from_secs(2);
    fixture.transport.hold.store(true, Ordering::Release);
    let mut op = Box::pin(a.write("old", put(b"old"), deadline));
    let read = tokio::select! {_=&mut op=>panic!("no proof"), m=messages.recv()=>m.unwrap()};
    assert_eq!(
        read.decode().unwrap().get_msg_type(),
        MessageType::MsgReadIndex
    );
    cluster.drain_until_idle([read]);
    tokio::select! {_=&mut op=>panic!("no backup call"), p=fixture.transport.entered.acquire()=>p.unwrap().forget()}
    let mut stop = Box::pin(close(&a, &b, deadline));
    pending(stop.as_mut()).await;
    b.route.operations().unwrap().begin_drain();
    fixture.transport.release.add_permits(1);
    let refusal = op.await.unwrap().unwrap_err();
    assert!(stop.await.is_none());
    assert_eq!(refusal, ambiguous());
    assert!(messages.try_recv().is_err());
    assert_eq!(install_counts(&fixture), (1, 0));
    let view = cluster.node(1).partition_snapshot().unwrap();
    assert_prefix_on_voters(&cluster, fixture.partition, view.applied_index, None);
    eprintln!("PLAN015 early_backup_drain refusal={refusal:?} installs=1,0 pause=false");
}

#[tokio::test(start_paused = true)]
async fn plan015_invalidate_earlier_consent() {
    for fault in [
        "leader",
        "config",
        "wave",
        "deadline",
        "restart",
        "in_flight",
    ] {
        let (
            Group {
                mut cluster,
                backend,
                fixture,
                unrelated,
                ..
            },
            peer,
        ) = setup().await;
        let a = Ingress::new(backend, &fixture);
        let b = Ingress::new(peer.backend, &peer.fixture);
        connect(&a, &b);
        let deadline = Instant::now() + Duration::from_millis(100);
        let closed = close(&a, &b, deadline).await.unwrap();
        let leader = cluster.node(1);
        let epoch = leader.partition_snapshot().unwrap().epoch;
        let (request, packets) = leader.begin_read_index().unwrap();
        cluster.drain_until_idle(packets);
        let proof = request.complete().await.unwrap();
        match fault {
            "leader" => {
                cluster.request_leadership_transfer(1, 2).unwrap();
                cluster.tick_node(2);
                assert_eq!(cluster.leader_id(), Some(2));
            }
            "config" => {
                let out = leader.propose_remove_voter(3).unwrap();
                cluster.drain_until_idle(out);
                cluster.tick_node(1);
                assert!(!leader.voter_ids().unwrap().contains(&3));
                assert_eq!(leader.partition_snapshot().unwrap().epoch, epoch);
            }
            "restart" => {
                cluster.restart_node(1).unwrap();
                assert!(!Arc::ptr_eq(&leader, &cluster.node(1)));
            }
            "in_flight" => {
                let snapshot = leader.partition_snapshot().unwrap();
                let roles = fixture.owner.placement(&snapshot, unrelated).unwrap();
                leader
                    .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
                        id: ClusterEpoch::new(epoch.value() + 1),
                        scope: [4; 32],
                        sync_backups: 1,
                        tasks: vec![PrimaryTransferTask {
                            partition: unrelated,
                            source: roles.primary,
                            target: roles.backups[0].clone(),
                            recovery: false,
                        }],
                    })
                    .unwrap();
                assert_eq!(leader.snapshot().last_log_index, snapshot.applied_index + 1);
                assert_eq!(leader.snapshot().applied_index, snapshot.applied_index);
            }
            "wave" => start_wave(&mut cluster, &fixture.owner, unrelated),
            "deadline" => tokio::time::advance(Duration::from_millis(100)).await,
            _ => unreachable!(),
        }
        let last = leader.snapshot().last_log_index;
        assert!(!closed.authorized(&cluster, &leader, proof, epoch));
        assert_eq!(last, leader.snapshot().last_log_index);
        assert_eq!(
            leader
                .partition_snapshot()
                .unwrap()
                .primary_rebalance
                .is_some(),
            fault == "wave"
        );
        if fault == "in_flight" {
            // Dropping the coordinator does not retract a submitted Start.
            drop(closed);
            cluster.drain_until_idle(leader.take_outbound_messages());
            cluster.tick_node(1);
            for voter in 1..=3 {
                let view = cluster.node(voter).partition_snapshot().unwrap();
                assert_eq!(view.applied_index, last);
                assert_eq!(view.epoch.value(), epoch.value() + 1);
                assert_eq!(
                    view.primary_rebalance.unwrap().head().unwrap().partition,
                    unrelated
                );
            }
        }
        eprintln!("PLAN015 invalidated fault={fault} accepted=false");
    }
}

fn copies_match(owner: &ValueReplica, backup: &ValueReplica, prefix: PartitionValuePrefix) -> bool {
    let inspect = |replica: &ValueReplica| {
        replica.journal.audit_image(prefix, |key| {
            replica.scope.admits_storage_key(key, prefix.partition)
        })
    };
    matches!((inspect(owner),inspect(backup)),(Ok(left),Ok(right)) if left==right && left.1==1)
}

// Substitute an empty test journal at the same identity. The real copy is
// deliberately left untouched so the control remains independently readable.
#[tokio::test(start_paused = true)]
async fn plan015_authority_and_zero_inflight_do_not_prove_a_stored_copy() {
    let (mut group, peer) = setup().await;
    let stored = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("stored", put(b"first")),
    )
    .await;
    let Group {
        mut cluster,
        backend,
        fixture,
        ..
    } = group;
    let a = Ingress::new(backend, &fixture);
    let b = Ingress::new(peer.backend, &peer.fixture);
    connect(&a, &b);
    let closed = close(&a, &b, Instant::now() + Duration::from_secs(2))
        .await
        .unwrap();
    let leader = cluster.node(1);
    let (req, out) = leader.begin_read_index().unwrap();
    cluster.drain_until_idle(out);
    let proof = req.complete().await.unwrap();
    let backup = &fixture.transport.replicas[0];
    let empty = replica(backup.local.clone(), backup.replication, scope);
    let view = leader.partition_snapshot().unwrap();
    assert_prefix_on_voters(
        &cluster,
        fixture.partition,
        view.applied_index,
        Some(stored),
    );
    assert!(closed.authorized(&cluster, &leader, proof, stored.epoch));
    assert!(copies_match(&fixture.owner, backup, stored));
    assert!(!copies_match(&fixture.owner, &empty, stored));
    assert!(leader
        .partition_snapshot()
        .unwrap()
        .primary_rebalance
        .is_none());
    assert_images(&fixture, stored, 0);
    eprintln!(
        "PLAN015 synthetic_empty_backup authority=true valid_pair=true substituted_pair=false"
    );
}
