//! OD-7: pause one operation at a proven boundary, never by guessing a duration.
use super::*;
use crate::hc2_test_pki as pki;
use crate::{serve_hc2_listener, Hc2ClientPlaneService, Hc2ListenerTls, TlsConfig};
use bytes::Bytes;
use hydracache_client_hc2::{ClientConfig, GrpcMtlsAdapter, GrpcMtlsConfig, Hc2Client};
use tokio::sync::oneshot;

type Hook = Box<dyn FnOnce() + Send>;

#[derive(Default)]
pub(in crate::imap_value_plane) struct ReadHooks {
    before: Mutex<Option<Hook>>,
    after: Mutex<Option<Hook>>,
}

impl ReadHooks {
    pub(in crate::imap_value_plane) fn before(&self) {
        let hook = self.before.lock().unwrap().take();
        if let Some(hook) = hook {
            hook();
        }
    }

    pub(in crate::imap_value_plane) fn after(&self) {
        let hook = self.after.lock().unwrap().take();
        if let Some(hook) = hook {
            hook();
        }
    }
}

struct Pause {
    reached: oneshot::Receiver<()>,
    resume: std::sync::mpsc::Sender<()>,
}

impl Pause {
    fn new() -> (Self, Hook) {
        let (entered, reached) = oneshot::channel();
        let (resume, released) = std::sync::mpsc::channel();
        let hook = Box::new(move || {
            entered.send(()).unwrap();
            // The timeout is only a deadlock watchdog. Drop also unblocks
            // the worker if a controller assertion fails.
            tokio::task::block_in_place(|| {
                if let Err(std::sync::mpsc::RecvTimeoutError::Timeout) =
                    released.recv_timeout(Duration::from_secs(10))
                {
                    panic!("OD-7 test controller did not resume the operation");
                }
            });
        });
        (Self { reached, resume }, hook)
    }

    fn read(slot: &Mutex<Option<Hook>>) -> Self {
        let (pause, hook) = Self::new();
        assert!(slot.lock().unwrap().replace(hook).is_none());
        pause
    }

    fn flush(owner: &ValueReplica) -> Self {
        let (pause, hook) = Self::new();
        owner.journal.before_next_flush(move || {
            hook();
            Ok(())
        });
        pause
    }

    async fn entered(self) -> std::sync::mpsc::Sender<()> {
        tokio::time::timeout(Duration::from_secs(5), self.reached)
            .await
            .unwrap()
            .unwrap();
        self.resume
    }
}

fn hc2_scope() -> ReplicaReadScope {
    ReplicaReadScope::new(
        "tenant".into(),
        Namespace::new("hc2").unwrap(),
        NonZeroU64::MIN,
        crate::imap_hc2_route::decode_key,
    )
}

struct Sessions {
    fixture: Fixture,
    first: Hc2Client,
    second: Hc2Client,
    stop: watch::Sender<bool>,
    server: tokio::task::JoinHandle<Result<(), crate::Hc2ServeError>>,
}

fn key() -> Bytes {
    Bytes::from_static(b"key")
}
fn value() -> Bytes {
    Bytes::from_static(b"new")
}

impl Sessions {
    async fn open() -> Self {
        let fixture = Fixture::with_scope(1, hc2_scope).await;
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let pki = pki::pki();
        let root = tempfile::tempdir().unwrap();
        let (cert, private, ca) = pki::write_pki(root.path(), &pki);
        let tls = Hc2ListenerTls::from_server_config(&TlsConfig {
            enabled: true,
            cert_path: Some(cert),
            key_path: Some(private),
            ca_path: Some(ca),
            ..TlsConfig::default()
        })
        .unwrap();
        let service = Hc2ClientPlaneService::from_dispatcher(fixture.dispatcher.clone(), "od7");
        let (stop, receiver) = watch::channel(false);
        let server = tokio::spawn(serve_hc2_listener(listener, service.clone(), tls, receiver));
        let adapter = GrpcMtlsAdapter::new(
            GrpcMtlsConfig::new(
                format!("https://{address}"),
                "localhost",
                pki.ca.as_bytes(),
                pki.client_cert.as_bytes(),
                pki.client_key.as_bytes(),
            )
            .unwrap(),
        );
        let first = Hc2Client::connect(&adapter, ClientConfig::new("first", "tenant"))
            .await
            .unwrap();
        let second = Hc2Client::connect(&adapter, ClientConfig::new("second", "tenant"))
            .await
            .unwrap();
        assert_eq!(service.accounting().active_connections, 2);
        Self {
            fixture,
            first,
            second,
            stop,
            server,
        }
    }

    async fn close(self) {
        drop((self.first, self.second));
        self.stop.send(true).unwrap();
        tokio::time::timeout(Duration::from_secs(5), self.server)
            .await
            .unwrap()
            .unwrap()
            .unwrap();
    }

    fn assert_copies(&self) {
        let f = &self.fixture;
        let last = f.transport.last.lock().unwrap();
        let mutation = &last.as_ref().unwrap().mutation;
        assert_eq!(f.owner.owner_applies(), 1);
        assert_eq!(f.transport.replicas[0].replica_applies(), 1);
        for replica in [&f.owner, &f.transport.replicas[0]] {
            let journal = replica.journal.load(f.partition).unwrap();
            assert!(journal.covers(Some(mutation.certificate())));
        }
    }

    fn control_key(&self, same: bool) -> Bytes {
        let f = &self.fixture;
        let topology = PartitionTopology::from_snapshot(
            f.transport.raft.partition_snapshot().unwrap(),
            D2_PARTITION_COUNT,
            f.owner.replication,
        )
        .unwrap();
        (0u32..100_000)
            .map(|i| Bytes::copy_from_slice(&i.to_be_bytes()))
            .find(|k| {
                let partition = f.owner.scope.locate(k.to_vec()).unwrap().0;
                (partition == f.partition) == same
                    && topology.placement(partition).unwrap().primary == f.owner.local
            })
            .unwrap()
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn p1_split_flush_and_independent_get() {
    for proven_first in [true, false] {
        let s = Sessions::open().await;
        let f = &s.fixture;
        let reader = s.second.clone();
        let writer = s.first.clone();
        let pause = Pause::flush(&f.owner);
        let before = Pause::read(&f.owner.read_hooks.before);
        let get = move || {
            tokio::spawn(async move {
                let started = Instant::now();
                let outcome = reader.get(key(), None).await;
                eprintln!(
                    "P1 proven_first={proven_first} client_elapsed={:?} err={:?}",
                    started.elapsed(),
                    outcome.as_ref().err()
                );
                outcome
            })
        };
        let put = move || tokio::spawn(async move { writer.put(key(), value(), None, None).await });
        let (get_job, put_job, resume_flush, resume_get) = if proven_first {
            let g = get();
            let rg = before.entered().await;
            let p = put();
            (g, p, pause.entered().await, rg)
        } else {
            let p = put();
            let rf = pause.entered().await;
            let g = get();
            (g, p, rf, before.entered().await)
        };
        f.transport.hold_ack.store(true, Ordering::Release);
        let resumed = Instant::now();
        resume_get.send(()).unwrap();
        let waiting = &f.owner.lane(f.partition).unwrap().storage;
        tokio::time::timeout(Duration::from_secs(3), waiting.queued.notified())
            .await
            .unwrap();
        assert!(!get_job.is_finished());
        assert_eq!(f.owner.store_lookups(), 0);
        assert_eq!(f.owner.owner_applies(), 0);
        resume_flush.send(()).unwrap();
        eprintln!(
            "P1 proven_first={proven_first} resume_to_flush_release={:?}",
            resumed.elapsed()
        );
        assert!(get_job.await.unwrap().unwrap().is_none());
        assert_eq!(f.owner.store_lookups(), 1);
        assert_eq!(f.version(), 0);
        f.transport.release.add_permits(1);
        assert!(put_job.await.unwrap().unwrap().applied);
        s.assert_copies();
        assert_eq!(f.version(), 1);
        assert_eq!(
            s.second.get(key(), None).await.unwrap().unwrap().value,
            value()
        );
        s.close().await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn p1_held_flush_expires_queued_sdk_get_without_lookup() {
    let s = Sessions::open().await;
    let f = &s.fixture;
    let pause = Pause::flush(&f.owner);
    let writer = s.first.clone();
    let put = tokio::spawn(async move { writer.put(key(), value(), None, None).await });
    let resume = pause.entered().await;
    let waiting = &f.owner.lane(f.partition).unwrap().storage;
    let reader = s.second.clone();
    let started = Instant::now();
    let get = tokio::spawn(async move { reader.get(key(), None).await });
    tokio::time::timeout(Duration::from_secs(3), waiting.queued.notified())
        .await
        .unwrap();
    // Keep the flush blocked until the same SDK path reports the error.
    let error = get.await.unwrap().unwrap_err();
    eprintln!(
        "P1 held flush elapsed={:?} err={error:?}",
        started.elapsed()
    );
    assert_eq!(
        error.code(),
        hydracache_client_hc2::ErrorCode::DeadlineExceeded
    );
    assert_eq!(f.owner.store_lookups(), 0);
    assert_eq!(f.owner.owner_applies(), 0);
    resume.send(()).unwrap();
    assert!(put.await.unwrap().unwrap().applied);
    s.assert_copies();
    s.close().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn p2_split_reader_between_durable_ack_and_proposal() {
    let s = Sessions::open().await;
    let f = &s.fixture;
    f.transport.hold_ack.store(true, Ordering::Release);
    let writer = s.first.clone();
    let put = tokio::spawn(async move { writer.put(key(), value(), None, None).await });
    tokio::time::timeout(Duration::from_secs(5), f.transport.entered.acquire())
        .await
        .unwrap()
        .unwrap()
        .forget();
    s.assert_copies();
    assert_eq!(f.version(), 0);
    let pause = Pause::read(&f.owner.read_hooks.after);
    let reader = s.second.clone();
    let get = tokio::spawn(async move { reader.get(key(), None).await });
    let resume = pause.entered().await;
    f.transport.release.add_permits(1);
    let waiting = &f.owner.lane(f.partition).unwrap().storage;
    tokio::time::timeout(Duration::from_secs(3), waiting.queued.notified())
        .await
        .unwrap();
    assert!(!put.is_finished());
    assert_eq!(f.version(), 0);
    resume.send(()).unwrap();
    assert!(get.await.unwrap().unwrap().is_none());
    assert!(put.await.unwrap().unwrap().applied);
    s.assert_copies();
    assert_eq!(f.version(), 1);
    assert_eq!(f.owner.store_lookups(), 1);
    assert_eq!(
        s.second.get(key(), None).await.unwrap().unwrap().value,
        value()
    );
    s.close().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn p3_split_independent_proven_readers() {
    for same_key in [true, false] {
        let s = Sessions::open().await;
        let f = &s.fixture;
        let pause = Pause::read(&f.owner.read_hooks.after);
        let reader = s.first.clone();
        let get = tokio::spawn(async move { reader.get(key(), None).await });
        let resume = pause.entered().await;
        assert_eq!(f.owner.store_lookups(), 0);
        assert!(s
            .second
            .get(s.control_key(false), None)
            .await
            .unwrap()
            .is_none());
        assert_eq!(f.owner.store_lookups(), 1);
        let k = if same_key { key() } else { s.control_key(true) };
        let reader = s.second.clone();
        let second = tokio::spawn(async move { reader.get(k, None).await });
        let waiting = &f.owner.lane(f.partition).unwrap().storage;
        tokio::time::timeout(Duration::from_secs(3), waiting.queued.notified())
            .await
            .unwrap();
        assert!(!second.is_finished());
        resume.send(()).unwrap();
        assert!(get.await.unwrap().unwrap().is_none());
        assert!(second.await.unwrap().unwrap().is_none());
        assert_eq!(f.owner.store_lookups(), 3);
        s.close().await;
    }
}

fn read_request() -> ClientRequest {
    let (ns, key) = parts();
    ClientRequest::Get { ns, key }
}

#[tokio::test(start_paused = true)]
async fn get_uses_remaining_deadline_and_never_looks_up_after_expiry() {
    for budget in [19, 900] {
        let f = Fixture::new(1).await;
        let storage = &f.owner.lane(f.partition).unwrap().storage;
        let guard = storage.try_lock().unwrap();
        let request = read_request();
        let deadline = Instant::now() + Duration::from_millis(budget);
        let read = f.backend.read.read_at("tenant", &request, deadline, None);
        tokio::pin!(read);
        tokio::select! {
            () = storage.queued.notified() => {}
            result = &mut read => panic!("read completed while storage was held: {result:?}"),
        }
        let limit = budget.min(500);
        tokio::time::advance(Duration::from_millis(limit - 1)).await;
        assert!(futures_util::poll!(&mut read).is_pending());
        tokio::time::advance(Duration::from_millis(1)).await;
        // A ready lock can win the timer race, never the deadline check.
        if budget == 19 {
            drop(guard);
        }
        assert_eq!(
            read.await.unwrap_err().code,
            ClientErrorCode::DeadlineExceeded
        );
        assert_eq!(f.owner.store_lookups(), 0);
    }
}

#[tokio::test]
async fn cancelled_fifo_waiter_cannot_release_another_holder() {
    let storage = storage_lane::Storage::default();
    let deadline = Instant::now() + Duration::from_secs(3);
    let held = storage.try_lock().unwrap();
    let mut cancelled = Box::pin(storage.acquire(deadline));
    assert!(futures_util::poll!(&mut cancelled).is_pending());
    let first = storage.acquire(deadline);
    tokio::pin!(first);
    assert!(futures_util::poll!(&mut first).is_pending());
    drop(cancelled);
    assert!(storage.try_lock().is_err());
    drop(held);
    assert!(storage.try_lock().is_err());
    let next = first.await.unwrap();
    assert!(storage.try_lock().is_err());
    drop(next);
    assert!(storage.try_lock().is_ok());
}

#[tokio::test(start_paused = true)]
async fn stale_or_cancelled_queued_get_cannot_use_its_proof() {
    for case in ["term", "epoch", "cancel", "prefix"] {
        let f = Fixture::new(1).await;
        let storage = &f.owner.lane(f.partition).unwrap().storage;
        let guard = storage.try_lock().unwrap();
        let mut read = Box::pin(f.get());
        tokio::select! {
            () = storage.queued.notified() => {}
            outcome = &mut read => panic!("read skipped queue: {outcome:?}"),
        }
        let raft = &f.transport.raft;
        match case {
            "term" => advance_term(raft),
            "epoch" => {
                raft.join_member(ClusterCandidate::member("extra"))
                    .await
                    .unwrap();
            }
            "prefix" => {
                let epoch = raft.partition_snapshot().unwrap().epoch;
                raft.propose_value_prefix(PartitionValuePrefix {
                    partition: f.partition,
                    epoch,
                    version: 1,
                    previous: [0; 32],
                    digest: [7; 32],
                })
                .unwrap();
            }
            _ => {
                drop(read);
                assert!(storage.try_lock().is_err());
                drop(guard);
                assert_eq!(f.owner.store_lookups(), 0);
                assert_eq!(
                    f.get().await.unwrap(),
                    ClientResponse::Value { value: None }
                );
                assert_eq!(f.owner.store_lookups(), 1);
                continue;
            }
        }
        drop(guard);
        assert_eq!(read.await, Err(unavailable()), "{case}");
        assert_eq!(f.owner.store_lookups(), 0);
    }
}

#[tokio::test(start_paused = true)]
async fn proposal_wait_preserves_ambiguity_fencing_and_cancellation() {
    for case in ["timeout", "tie", "term", "epoch", "cancel", "fifo"] {
        let f = Fixture::new(1).await;
        let lane = f.owner.lane(f.partition).unwrap();
        f.transport.hold_ack.store(true, Ordering::Release);
        let mut put = Box::pin(f.put(b"pending", "operation"));
        tokio::select! {
            ack = f.transport.entered.acquire() => ack.unwrap().forget(),
            result = &mut put => panic!("write skipped ACK barrier: {result:?}"),
        }
        assert_eq!(f.owner.owner_applies(), 1);
        assert_eq!(f.transport.replicas[0].replica_applies(), 1);
        let mutation = f
            .transport
            .last
            .lock()
            .unwrap()
            .as_ref()
            .unwrap()
            .mutation
            .clone();
        assert!(f.owner.journal.has_pending(&mutation).unwrap());
        assert!(f.transport.replicas[0]
            .journal
            .has_pending(&mutation)
            .unwrap());
        let guard = lane.storage.try_lock().unwrap();
        if case == "timeout" {
            // Only 17 ms remain for the proposal, not a second WRITE_WAIT.
            tokio::time::advance(WRITE_WAIT - Duration::from_millis(17)).await;
        }
        f.transport.hold_ack.store(false, Ordering::Release);
        f.transport.release.add_permits(1);
        tokio::select! {
            () = lane.storage.queued.notified() => {}
            outcome = &mut put => panic!("write skipped queue: {outcome:?}"),
        }
        assert_eq!(f.version(), 0);
        match case {
            "cancel" => {
                drop(put);
                assert!(lane.storage.try_lock().is_err());
                drop(guard);
            }
            "timeout" => {
                tokio::time::advance(Duration::from_millis(16)).await;
                assert!(futures_util::poll!(&mut put).is_pending());
                tokio::time::advance(Duration::from_millis(1)).await;
                let expired_at = Instant::now();
                assert_eq!(put.await, Err(ambiguous()));
                assert_eq!(Instant::now(), expired_at);
                drop(guard);
            }
            "fifo" => {
                // All readers are behind the post-ACK proposal. No later
                // synchronous maintenance attempt may jump ahead either.
                let mut reads: Vec<_> = (0..16).map(|_| Box::pin(f.get())).collect();
                for read in &mut reads {
                    assert!(futures_util::poll!(read).is_pending());
                }
                drop(guard);
                assert!(lane.storage.try_lock().is_err());
                assert_eq!(put.await.unwrap(), ClientResponse::Stored);
                assert_eq!(f.version(), 1);
                for read in reads {
                    assert_eq!(
                        read.await.unwrap(),
                        ClientResponse::Value {
                            value: Some(b"pending".to_vec())
                        }
                    );
                }
                assert_eq!(f.owner.store_lookups(), 16);
                continue;
            }
            _ => {
                if case == "term" {
                    advance_term(&f.transport.raft);
                } else if case == "epoch" {
                    f.transport
                        .raft
                        .join_member(ClusterCandidate::member("extra"))
                        .await
                        .unwrap();
                } else {
                    tokio::time::advance(WRITE_WAIT).await;
                }
                drop(guard);
                assert_eq!(put.await, Err(ambiguous()), "{case}");
            }
        }
        assert_eq!(lane.writer.available_permits(), 1);
        assert_eq!(f.owner.writes.available_permits(), MAX_WRITES);
        assert_eq!(f.version(), 0);
        assert_eq!(f.owner.owner_applies(), 1);
        assert_eq!(f.transport.replicas[0].replica_applies(), 1);
        if case == "epoch" {
            // A new epoch is not permission to reissue an unscoped mutation.
            continue;
        }
        if case == "term" {
            f.transport.raft.campaign().unwrap();
        }
        assert_eq!(
            f.get().await.unwrap(),
            ClientResponse::Value { value: None }
        );
        for _ in 0..2 {
            assert_eq!(
                f.put(b"pending", "operation").await.unwrap(),
                ClientResponse::Stored
            );
            assert_eq!(f.version(), 1);
        }
        assert_eq!(
            f.transport
                .raft
                .partition_snapshot()
                .unwrap()
                .value_prefixes[&f.partition],
            mutation.certificate()
        );
    }
}

#[tokio::test]
async fn poisoned_storage_and_wrong_scope_are_not_waitable_contention() {
    let f = Fixture::new(1).await;
    let invocation = crate::imap_read_barrier::ReadInvocation {
        invocation_id: NonZeroU64::MIN,
        tenant: "tenant",
        namespace: "orders",
        namespace_generation: NonZeroU64::MIN,
        partition: f.partition,
    };
    let wrong = crate::imap_read_barrier::ReadInvocation {
        tenant: "other",
        ..invocation
    };
    let deadline = Instant::now() + Duration::from_secs(2);
    assert!(f.owner.try_lock_lane(&wrong).is_none());
    assert!(f.owner.acquire_lane(&wrong, deadline).await.is_none());
    let missing = ReadInvocation {
        partition: PartitionId::new(D2_PARTITION_COUNT.get()),
        ..invocation
    };
    assert!(f.owner.try_lock_lane(&missing).is_none());
    assert!(f.owner.acquire_lane(&missing, deadline).await.is_none());
    assert!(f.owner.try_lock_lane(&invocation).is_some());
    let owner = f.owner.clone();
    let partition = f.partition;
    let failure = std::thread::spawn(move || {
        let _guard = owner.lane(partition).unwrap().storage.try_lock().unwrap();
        panic!("intentional lane poison");
    });
    assert!(failure.join().is_err());
    assert!(f.owner.try_lock_lane(&invocation).is_none());
    assert_eq!(f.get().await, Err(unavailable()));
    assert_eq!(f.owner.store_lookups(), 0);
    assert_eq!(f.put(b"x", "blocked").await, Err(before_apply()));
    assert_eq!(f.owner.owner_applies(), 0);
}

#[tokio::test]
async fn promotion_fences_a_queued_proposal_and_separates_old_ids_from_new_work() {
    let f = Fixture::new(1).await;
    let raft = &f.transport.raft;
    let epoch = raft.partition_snapshot().unwrap().epoch.value();
    let certified = format!("w10e:{epoch}:done");
    let pending = format!("w10e:{epoch}:open");
    assert_eq!(
        f.put(b"base", &certified).await.unwrap(),
        ClientResponse::Stored
    );
    let prefix = raft.partition_snapshot().unwrap().value_prefixes[&f.partition];
    f.transport.hold_ack.store(true, Ordering::Release);
    let mut put = Box::pin(f.put(b"uncertain", &pending));
    tokio::select! {
        ack = f.transport.entered.acquire() => ack.unwrap().forget(),
        result = &mut put => panic!("missing ACK: {result:?}"),
    }
    let storage = &f.owner.lane(f.partition).unwrap().storage;
    let held = storage.try_lock().unwrap();
    f.transport.release.add_permits(1);
    tokio::select! {
        () = storage.queued.notified() => {}
        result = &mut put => panic!("missing proposal wait: {result:?}"),
    }
    let next = &f.transport.replicas[0];
    let promotion = next
        .promote(
            raft,
            &f.backend.raft_transport,
            f.partition,
            vec![f.owner.local.clone()],
        )
        .await
        .unwrap();
    assert_eq!(promotion.required, Some(prefix));
    assert_eq!(promotion.new_epoch.value(), epoch + 1);
    drop(held);
    assert_eq!(put.await, Err(ambiguous()));
    assert_eq!(f.version(), 1);
    assert_eq!(f.get().await, Err(unavailable()));
    let promoted = Fixture::assemble(
        raft.clone(),
        next.clone(),
        vec![f.owner.clone()],
        f.partition,
        f.clock.clone(),
    );
    assert_eq!(
        promoted.get().await.unwrap(),
        ClientResponse::Value {
            value: Some(b"base".to_vec())
        }
    );
    assert_eq!(
        promoted.put(b"base", &certified).await.unwrap(),
        ClientResponse::Stored
    );
    assert_eq!(
        promoted.put(b"uncertain", &pending).await,
        Err(write_error(false, "W10e outcome_unknown"))
    );
    assert_eq!(promoted.owner.owner_applies(), 0);
    assert_eq!(
        raft.partition_snapshot().unwrap().value_prefixes[&f.partition],
        prefix
    );
    let new_id = format!("w10e:{}:new", promotion.new_epoch.value());
    assert_eq!(
        promoted.put(b"next", &new_id).await.unwrap(),
        ClientResponse::Stored
    );
    assert_eq!(promoted.version(), 2);
    assert_eq!(promoted.owner.owner_applies(), 1);
    assert_eq!(f.owner.replica_applies(), 1);
    assert_eq!(
        promoted.get().await.unwrap(),
        ClientResponse::Value {
            value: Some(b"next".to_vec())
        }
    );
    assert_eq!(
        promoted.put(b"uncertain", &pending).await,
        Err(write_error(false, "W10e outcome_unknown"))
    );
    assert_eq!(promoted.version(), 2);
}

#[tokio::test]
async fn audit_capture_and_recipient_install_respect_the_same_lane() {
    use crate::imap_value_repair::{bytes_digest, RepairStep, CHUNK_BYTES};

    let f = Fixture::new(1).await;
    f.put(b"certified", "audit").await.unwrap();
    let raft = &f.transport.raft;
    let snapshot = raft.partition_snapshot().unwrap();
    let epoch = snapshot.epoch.value();
    let query = || audit::IMapReplicaDigestQuery {
        partition: f.partition.value(),
        epoch,
        version: 1,
    };
    let digest = f.backend.replica_digest(query()).await.unwrap();
    assert!(digest.primary);
    assert_eq!(digest.rows, 1);
    let backup = &f.transport.replicas[0].local;
    let spare = snapshot
        .members
        .iter()
        .find(|m| m.node_id != f.owner.local.node && m.node_id != backup.node)
        .unwrap();
    let recipient = replica(
        PartitionMember {
            node: spare.node_id.clone(),
            generation: spare.generation,
        },
        f.owner.replication,
        scope,
    );
    let repair = || {
        f.owner.repair_backup(
            raft,
            &f.backend.raft_transport,
            f.transport.as_ref(),
            f.partition,
            backup.clone(),
            recipient.local.clone(),
        )
    };
    let held = f
        .owner
        .lane(f.partition)
        .unwrap()
        .storage
        .try_lock()
        .unwrap();
    assert!(f.backend.replica_digest(query()).await.is_err());
    assert_eq!(
        repair().await.unwrap_err().to_string(),
        repair_error("owner storage lane busy").to_string()
    );
    assert!(f.owner.journal.captured_transfer().unwrap().is_none());
    drop(held);
    assert_eq!(f.backend.replica_digest(query()).await.unwrap(), digest);
    // The test transport stops after the actual source capture. Manually
    // deliver the exact manifest and chunks through the recipient handler.
    assert_eq!(
        repair().await.unwrap_err().to_string(),
        repair_error("snapshot transport unavailable").to_string()
    );
    let manifest = f
        .owner
        .journal
        .captured_transfer()
        .unwrap()
        .unwrap()
        .manifest;
    assert_eq!(manifest.plan.snapshot_digest, digest.image_sha256);
    let image = f.owner.journal.captured_image(&manifest).unwrap();
    let send = |step| {
        recipient.receive_repair(
            raft,
            f.owner.local.node.as_str(),
            epoch,
            RepairRequest {
                manifest: manifest.clone(),
                step,
            },
        )
    };
    assert_eq!(send(RepairStep::Status).unwrap().next, 0);
    for (index, chunk) in image.chunks(CHUNK_BYTES).enumerate() {
        let receipt = send(RepairStep::Chunk {
            index: index as u32,
            digest: bytes_digest(chunk),
            bytes: chunk.to_vec(),
        })
        .unwrap();
        assert_eq!(receipt.next, index as u32 + 1);
    }
    let held = recipient
        .lane(f.partition)
        .unwrap()
        .storage
        .try_lock()
        .unwrap();
    assert_eq!(
        send(RepairStep::Install).unwrap_err().to_string(),
        repair_error("recipient lane busy").to_string()
    );
    assert!(!send(RepairStep::Status).unwrap().installed);
    assert!(!recipient
        .journal
        .load(f.partition)
        .unwrap()
        .covers(Some(digest.prefix)));
    drop(held);
    let receipt = send(RepairStep::Install).unwrap();
    assert!(receipt.installed);
    assert_eq!(receipt.applied, Some(digest.prefix));
    assert_eq!(
        recipient
            .journal
            .export_image(f.partition, receipt.applied)
            .unwrap(),
        image
    );
    assert_eq!(f.backend.replica_digest(query()).await.unwrap(), digest);
}

#[tokio::test(start_paused = true)]
async fn r1_does_not_queue_ttl_preinstall_or_a_non_put_proposal() {
    let f = Fixture::new(1).await;
    let storage = &f.owner.lane(f.partition).unwrap().storage;
    let held = storage.try_lock().unwrap();
    let (ns, key) = parts();
    let started = Instant::now();
    assert_eq!(
        f.command(ClientRequest::GetTtl { ns, key }, None).await,
        Err(unavailable())
    );
    assert_eq!(f.put(b"busy", "pre").await, Err(before_apply()));
    assert_eq!(Instant::now(), started);
    assert_eq!(f.owner.owner_applies(), 0);
    assert_eq!(f.owner.store_lookups(), 0);
    drop(held);

    f.put(b"base", "base").await.unwrap();
    let (ns, key) = parts();
    f.transport.hold_ack.store(true, Ordering::Release);
    let mut deletion = Box::pin(f.command(ClientRequest::Invalidate { ns, key }, Some("delete")));
    tokio::select! {
        ack = f.transport.entered.acquire() => ack.unwrap().forget(),
        result = &mut deletion => panic!("missing ACK: {result:?}"),
    }
    let held = storage.try_lock().unwrap();
    f.transport.release.add_permits(1);
    let started = Instant::now();
    assert_eq!(deletion.await, Err(ambiguous()));
    assert_eq!(Instant::now(), started);
    drop(held);
    assert_eq!(f.version(), 1);
    assert_eq!(
        f.get().await.unwrap(),
        ClientResponse::Value {
            value: Some(b"base".to_vec())
        }
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn p1_flush_blocks_another_key_only_within_its_partition() {
    let s = Sessions::open().await;
    let f = &s.fixture;
    let same = s.control_key(true);
    let other = s.control_key(false);
    let pause = Pause::flush(&f.owner);
    let writer = s.first.clone();
    let put = tokio::spawn(async move { writer.put(key(), value(), None, None).await });
    let resume = pause.entered().await;
    assert!(s.second.get(other, None).await.unwrap().is_none());
    let reader = s.second.clone();
    let get = tokio::spawn(async move { reader.get(same, None).await });
    let storage = &f.owner.lane(f.partition).unwrap().storage;
    tokio::time::timeout(Duration::from_secs(3), storage.queued.notified())
        .await
        .unwrap();
    assert!(!get.is_finished());
    assert_eq!(f.owner.store_lookups(), 1);
    resume.send(()).unwrap();
    assert!(get.await.unwrap().unwrap().is_none());
    assert!(put.await.unwrap().unwrap().applied);
    assert_eq!(f.owner.store_lookups(), 2);
    s.assert_copies();
    s.close().await;
}

#[tokio::test]
async fn cancelled_post_ack_put_reopens_pending_on_both_disks_and_replays_once() {
    let seed = Fixture::new(1).await;
    let owner_dir = tempfile::tempdir().unwrap();
    let backup_dir = tempfile::tempdir().unwrap();
    let reopen = || {
        let open = |path: &std::path::Path, member: &PartitionMember| {
            Arc::new(
                ValueReplica::open(path, member.clone(), scope(), seed.owner.replication).unwrap(),
            )
        };
        Fixture::assemble(
            seed.transport.raft.clone(),
            open(owner_dir.path(), &seed.owner.local),
            vec![open(backup_dir.path(), &seed.transport.replicas[0].local)],
            seed.partition,
            seed.clock.clone(),
        )
    };
    let f = reopen();
    f.put(b"base", "prior").await.unwrap();
    let prior = f
        .transport
        .raft
        .partition_snapshot()
        .unwrap()
        .value_prefixes[&f.partition];
    f.transport.hold_ack.store(true, Ordering::Release);
    let mut put = Box::pin(f.put(b"uncommitted", "retry"));
    tokio::select! {
        ack = f.transport.entered.acquire() => ack.unwrap().forget(),
        result = &mut put => panic!("missing ACK: {result:?}"),
    }
    let storage = &f.owner.lane(f.partition).unwrap().storage;
    let guard = storage.try_lock().unwrap();
    f.transport.release.add_permits(1);
    tokio::select! {
        () = storage.queued.notified() => {}
        result = &mut put => panic!("missing admission wait: {result:?}"),
    }
    let message = f.transport.last.lock().unwrap().clone().unwrap();
    let candidate = message.mutation.certificate();
    assert_eq!(candidate.previous, prior.digest);
    drop(put);
    assert!(storage.try_lock().is_err());
    drop(guard);
    assert_eq!(f.version(), 1);
    drop(f);

    let f = reopen();
    for replica in [&f.owner, &f.transport.replicas[0]] {
        assert!(replica.journal.has_pending(&message.mutation).unwrap());
        assert!(replica
            .journal
            .load(f.partition)
            .unwrap()
            .covers(Some(prior)));
    }
    assert_eq!(
        f.get().await.unwrap(),
        ClientResponse::Value {
            value: Some(b"base".to_vec())
        }
    );
    // A redelivery can confirm the backup image, never publish the prefix.
    let duplicate = f.transport.apply(message.clone()).await.unwrap();
    assert_eq!(duplicate.replica, message.target);
    assert_eq!(duplicate.prefix, candidate);
    assert_eq!(f.version(), 1);
    assert_eq!(f.put(b"different", "retry").await, Err(identity_conflict()));
    assert_eq!(
        f.put(b"uncommitted", "retry").await.unwrap(),
        ClientResponse::Stored
    );
    assert_eq!(
        f.transport
            .raft
            .partition_snapshot()
            .unwrap()
            .value_prefixes[&f.partition],
        candidate
    );
    assert!(f.transport.apply(message).await.is_err());
    drop(f);

    let f = reopen();
    assert_eq!(
        f.put(b"uncommitted", "retry").await.unwrap(),
        ClientResponse::Stored
    );
    assert_eq!(f.owner.owner_applies(), 0);
    assert_eq!(f.transport.replicas[0].replica_applies(), 0);
    assert_eq!(f.version(), 2);
    assert_eq!(
        f.get().await.unwrap(),
        ClientResponse::Value {
            value: Some(b"uncommitted".to_vec())
        }
    );
}

#[tokio::test]
async fn queued_proposal_rechecks_the_exact_image_and_predecessor_after_wait() {
    for different_image in [true, false] {
        let f = Fixture::new(1).await;
        f.transport.hold_ack.store(true, Ordering::Release);
        let mut put = Box::pin(f.put(b"pending", "write"));
        tokio::select! {
            ack = f.transport.entered.acquire() => ack.unwrap().forget(),
            result = &mut put => panic!("missing ACK: {result:?}"),
        }
        let storage = &f.owner.lane(f.partition).unwrap().storage;
        let guard = storage.try_lock().unwrap();
        f.transport.release.add_permits(1);
        tokio::select! {
            () = storage.queued.notified() => {}
            result = &mut put => panic!("missing proposal wait: {result:?}"),
        }
        let message = f.transport.last.lock().unwrap().clone().unwrap();
        let original = message.mutation.certificate();
        if different_image {
            // Fault injection by the current holder. Change only the durable
            // image. The test deliberately does not change Raft authority.
            let mut other = message.mutation;
            other.record.epoch = ClusterEpoch::new(original.epoch.value() + 1);
            assert_eq!(
                f.owner.journal.apply(None, other, false).unwrap(),
                ApplyResult::Flushed
            );
        } else {
            // A different prefix wins while the writer is queued. Leave the
            // original pending image intact to isolate the Raft fence.
            f.transport
                .raft
                .propose_value_prefix(PartitionValuePrefix {
                    digest: [0x73; 32],
                    ..original
                })
                .unwrap();
        }
        let before = f.transport.raft.partition_snapshot().unwrap();
        drop(guard);
        assert_eq!(put.await, Err(ambiguous()));
        let after = f.transport.raft.partition_snapshot().unwrap();
        assert_eq!(before.value_prefixes, after.value_prefixes);
        assert_eq!(before.commit_index, after.commit_index);
        assert_ne!(after.value_prefixes.get(&f.partition), Some(&original));
    }
}
