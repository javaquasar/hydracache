//! Test-only checks for leader append attribution and role-independent PUT effects.

use super::*;
use hydracache::ClusterGeneration;
use tokio::sync::{mpsc, oneshot};

tokio::task_local! { static BACKUP_WITNESS: (); }

tokio::task_local! { static EFFECT_OWNER_LEADER: bool; }

pub(super) fn effect_role() -> Option<bool> {
    EFFECT_OWNER_LEADER.try_with(|role| *role).ok()
}

pub(super) fn armed() -> bool {
    BACKUP_WITNESS.try_with(|_| ()).is_ok()
}

pub(super) async fn matching_backup<S: RaftLogStore>(
    backend: &ValueBackend<S>,
    probe: RaftPutReplyProbe<'_, S>,
    mutation: &Mutation,
    deadline: Instant,
) -> Option<u64> {
    if effect_role().is_none() {
        probe.leader_append_index()?;
    }
    let [backup] = mutation.backups.as_slice() else {
        return None;
    };
    let prefix = mutation.certificate();
    let current = backend.raft.partition_snapshot()?;
    let request = ReplicaPrefix {
        target: backup.clone(),
        epoch: current.epoch,
        partition: prefix.partition,
        required: Some(prefix),
        wave: None,
    };
    let valid = |view: &RaftPartitionSnapshot| {
        view.epoch == request.epoch
            && view.value_prefixes.get(&prefix.partition) == Some(&prefix)
            && backend.replica.roster_compatible(view)
            && admitted(view, &mutation.owner)
            && admitted(view, backup)
            && backend
                .replica
                .placement(view, prefix.partition)
                .is_some_and(|p| p.primary == mutation.owner && p.backups == mutation.backups)
    };
    if Instant::now() >= deadline || !valid(&current) {
        return None;
    }

    let transport = backend.value_transport.as_deref()?;
    let echo = timeout_at(deadline, transport.probe(request.clone()))
        .await
        .ok()?
        .ok()?;
    if echo != request || Instant::now() >= deadline {
        return None;
    }

    let fresh = request_read_index(&backend.raft, &backend.raft_transport, deadline)
        .await
        .ok()?;
    let lane = backend.replica.lane(prefix.partition)?;
    let _guard = lane.storage.try_lock().ok()?;
    backend.check_installed(mutation).ok()?;
    let validate = |view: &RaftPartitionSnapshot| valid(view) && Instant::now() < deadline;
    if effect_role().is_some() {
        probe.matching_effect(fresh, validate)
    } else {
        probe.matching_leader_entry(fresh, validate)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Fault {
    None,
    LostEcho,
    OldRequestEpoch,
    WrongSource,
    WrongWireEpoch,
    WrongRequiredPrefix,
    MissingBackupImage,
    EchoGeneration,
    EchoEpoch,
    EchoPrefix,
    LeaderDuringProbe,
    LeaderAfterEcho,
    BackupGenerationDuringProbe,
    BackupGenerationAfterEcho,
    DeadlineAfterEcho,
    LostQuorumAfterEcho,
    OwnerPendingAfterEcho,
    NewPrefixAfterEcho,
    BusyOwnerLaneAfterEcho,
}

#[derive(Debug)]
struct Exchange {
    request: ReplicaPrefix,
    deliver: oneshot::Sender<()>,
    proved: oneshot::Receiver<Option<ReplicaPrefix>>,
    respond: oneshot::Sender<()>,
}

struct BackupTransport {
    peer: Arc<PeerTransport>,
    source: PartitionMember,
    seed: PartitionValuePrefix,
    fault: Fault,
    exchanges: mpsc::UnboundedSender<Exchange>,
}

#[async_trait::async_trait]
impl ReplicaTransport for BackupTransport {
    async fn apply(&self, message: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        self.peer.apply(message).await
    }

    async fn probe(&self, mut request: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        let (deliver, arrived) = oneshot::channel();
        let (prove, proved) = oneshot::channel();
        let (respond, reply) = oneshot::channel();
        self.exchanges
            .send(Exchange {
                request: request.clone(),
                deliver,
                proved,
                respond,
            })
            .expect("probe receiver alive");
        arrived.await.expect("deliver the probe to the backup");

        let snapshot = self.peer.raft.partition_snapshot().unwrap();
        assert!(snapshot.value_promotions.is_empty());
        let [backup] = self.peer.replicas.as_slice() else {
            panic!("expected exactly one backup");
        };
        let empty = (self.fault == Fault::MissingBackupImage)
            .then(|| replica(backup.local.clone(), backup.replication, scope));
        let receiver = empty.as_deref().unwrap_or(backup);
        if empty.is_some() {
            assert!(admitted(&snapshot, &receiver.local));
            assert_eq!(snapshot.value_prefixes[&request.partition].version, 2);
            assert!(receiver
                .journal
                .view(request.partition)
                .unwrap()
                .covers(None));
        }
        let source = if self.fault == Fault::WrongSource {
            backup.local.node.as_str()
        } else {
            self.source.node.as_str()
        };
        if self.fault == Fault::OldRequestEpoch {
            request.epoch = self.seed.epoch;
        }
        let wire_epoch = if self.fault == Fault::WrongWireEpoch {
            self.seed.epoch.value()
        } else {
            request.epoch.value()
        };
        if self.fault == Fault::WrongRequiredPrefix {
            request.required = Some(self.seed);
        }
        let result = receiver.prove_replica(&snapshot, source, wire_epoch, request);
        prove.send(result.as_ref().ok().cloned()).unwrap();
        reply.await.expect("release the backup response");
        let mut echo = result?;
        match self.fault {
            Fault::LostEcho => return std::future::pending().await,
            Fault::EchoGeneration => echo.target.generation = next_generation(&echo.target),
            Fault::EchoEpoch => echo.epoch = self.seed.epoch,
            Fault::EchoPrefix => echo.required = Some(self.seed),
            _ => {}
        }
        Ok(echo)
    }
}

fn next_generation(member: &PartitionMember) -> ClusterGeneration {
    ClusterGeneration::new(member.generation.value() + 1)
}

async fn replace_backup(cluster: &mut RuntimeRaftCluster, backup: &ValueReplica) {
    let id = cluster.leader_id().unwrap();
    let leader = cluster.node(id);
    let generation = next_generation(&backup.local);
    let candidate = ClusterCandidate::member(backup.local.node.clone()).generation(generation);
    let join = leader.join_member(candidate);
    tokio::pin!(join);
    tokio::select! {
        result = &mut join => {
            assert_eq!(result.unwrap().generation, generation);
        }
        () = tokio::task::yield_now() => {
            cluster.drain_until_idle(leader.take_outbound_messages());
            assert_eq!(join.await.unwrap().generation, generation);
        }
    }
    cluster.tick_node(id);
    assert!(!admitted(
        &cluster.node(3).partition_snapshot().unwrap(),
        &backup.local
    ));
}

fn change_leader(cluster: &mut RuntimeRaftCluster) {
    let old = cluster.leader_id().unwrap();
    let new = if old == 2 { 1 } else { 2 };
    cluster.request_leadership_transfer(old, new).unwrap();
    cluster.tick_node(new);
    assert_eq!(cluster.leader_id(), Some(new));
}

fn next_mutation(original: &Mutation, epoch: ClusterEpoch) -> Mutation {
    let prefix = original.certificate();
    let value = b"version three";
    let mut next = original.clone();
    next.previous = prefix.digest;
    next.record = next_record(prefix.partition, epoch, Some(prefix), Some(value.to_vec())).unwrap();
    next.decision = Some(CachedDecision {
        request: hash(put(value)),
        response: ClientResponse::Stored,
    });
    next
}

fn replace_owner_pending(fixture: &Fixture, original: &Mutation, epoch: ClusterEpoch) {
    let prefix = original.certificate();
    let lane = fixture.owner.lane(prefix.partition).unwrap();
    {
        let _storage = lane.storage.try_lock().unwrap();
        let journal = &fixture.owner.journal;
        let next = next_mutation(original, epoch);
        assert_eq!(
            journal.apply(Some(prefix), next.clone(), true).unwrap(),
            ApplyResult::Flushed
        );
        assert!(journal.has_pending(&next).unwrap());
        assert!(!journal.has_pending(original).unwrap());
    }
    drop(lane.storage.try_lock().expect("owner lane was released"));
    assert!(fixture.transport.replicas[0]
        .journal
        .has_pending(original)
        .unwrap());
}

pub(super) async fn read_visible(
    backend: &ValueBackend<InMemoryRaftLogStore>,
    cluster: &mut RuntimeRaftCluster,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
    expected: PartitionValuePrefix,
    value: &[u8],
) -> Vec<u8> {
    let (ns, key) = parts();
    let request = ClientRequest::Get { ns, key };
    let epoch = backend.raft.partition_snapshot().unwrap().epoch;
    let read = backend.read.read_at_proven(
        "tenant",
        &request,
        Instant::now() + Duration::from_millis(500),
        Some(epoch),
    );
    tokio::pin!(read);
    let leader = cluster.leader_id() == Some(2);
    let context = recovery::drive_read_index(read.as_mut(), cluster, messages, leader).await;
    assert_eq!(
        read.await,
        Ok((
            ClientResponse::Value {
                value: Some(value.to_vec())
            },
            expected.into()
        ))
    );
    context
}

// Artificial rollback only. Run A on a separate owner image seeded from v1,
// then resume from the untouched v1 owner with the same authority and backup.
// This deliberately violates continuity of the owner's durable journal.
async fn hold_earlier(group: &mut Group, seed: PartitionValuePrefix) -> RaftWireMessage {
    let owner = &group.fixture.owner;
    let copy = replica(owner.local.clone(), owner.replication, scope);
    let prior = last_mutation(&group.fixture);
    assert_eq!(prior.certificate(), seed);
    assert_eq!(
        copy.journal.apply(None, prior, true).unwrap(),
        ApplyResult::Flushed
    );
    let (transport, mut requests) = record_requests();
    let raft = group.cluster.node(2);
    let backend = ValueBackend {
        read: RaftOwnerReadBackend::new(
            raft.clone(),
            transport.clone(),
            copy.clone(),
            copy.local.clone(),
            D2_PARTITION_COUNT,
            copy.replication,
        ),
        raft,
        raft_transport: transport,
        replica: copy.clone(),
        value_transport: Some(group.fixture.transport.clone()),
    };
    let envelope = ClientRequestEnvelope::new("earlier", put(b"version two"));
    let attempt = record_pending_retry(backend.write_at_proven(
        "tenant",
        &envelope,
        MAX_VALUE_BYTES,
        Instant::now() + WRITE_WAIT,
        Some(seed.epoch),
    ));
    tokio::pin!(attempt);
    let held = capture_forward(attempt.as_mut(), &mut group.cluster, &mut requests).await;
    assert_eq!(attempt.await, (Err(ambiguous()), false));
    let pending = last_mutation(&group.fixture);
    assert!(copy.journal.has_pending(&pending).unwrap());
    assert!(group.fixture.transport.replicas[0]
        .journal
        .has_pending(&pending)
        .unwrap());
    assert!(!owner.journal.has_pending(&pending).unwrap());
    held
}

async fn check_backup(fault: Fault) {
    check_history(fault, false).await;
}

async fn check_history(fault: Fault, rewind: bool) {
    let mut group = Group::new().await;
    let seed = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("seed", put(b"seed")),
    )
    .await;
    let earlier = if rewind {
        assert_eq!(effect_role(), Some(false));
        Some(hold_earlier(&mut group, seed).await)
    } else {
        None
    };
    let expected_installs = (2, if rewind { 3 } else { 2 });
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = group;
    let role = effect_role();
    let leader = role.unwrap_or(true);
    let leader_id = if leader { 2 } else { 1 };
    if leader {
        cluster.request_leadership_transfer(1, 2).unwrap();
        cluster.tick_node(2);
    }
    assert_eq!(cluster.leader_id(), Some(leader_id));
    let (exchanges, mut probes) = mpsc::unbounded_channel();
    backend.value_transport = Some(Arc::new(BackupTransport {
        peer: fixture.transport.clone(),
        source: fixture.owner.local.clone(),
        seed,
        fault,
        exchanges,
    }));

    let before = backend.raft.partition_snapshot().unwrap();
    let appended_index = before.applied_index + 1;
    let (mut proposed, release) = fixture.owner.reply_checkpoint.pause();
    let deadline = Instant::now() + WRITE_WAIT;
    let envelope = ClientRequestEnvelope::new("leader", put(b"version two"));
    let attempt = BACKUP_WITNESS.scope(
        (),
        LEADER_APPEND.scope(
            Cell::new(None),
            OBSERVED.scope(Cell::new(None), async {
                let (reply, reused) = record_pending_retry(backend.write_at_proven(
                    "tenant",
                    &envelope,
                    MAX_VALUE_BYTES,
                    deadline,
                    Some(before.epoch),
                ))
                .await;
                assert!(!reused);
                assert_eq!(reply, Err(ambiguous()), "{fault:?}");
                (LEADER_APPEND.with(Cell::get), OBSERVED.with(Cell::get))
            }),
        ),
    );
    tokio::pin!(attempt);
    let initial =
        recovery::drive_read_index(attempt.as_mut(), &mut cluster, &mut messages, leader).await;
    let prefix = tokio::select! {
        early = &mut attempt => panic!("early PUT completion {early:?}"),
        result = &mut proposed => result.unwrap(),
        message = messages.recv() => panic!("unexpected send before proposal release: {message:?}"),
    };
    assert_eq!((prefix.version, prefix.previous), (2, seed.digest));
    assert_eq!(before.value_prefixes[&fixture.partition], seed);
    let installed = last_mutation(&fixture);
    assert_eq!(prefix, installed.certificate());
    assert_eq!(install_counts(&fixture), expected_installs);
    assert_eq!(backend.raft.snapshot().commit_index, appended_index - 1);
    let outbound = backend.raft.take_outbound_messages();
    let mut contexts = std::collections::HashSet::from([initial.clone()]);
    if !leader {
        assert_eq!(outbound.len(), 1);
        assert_eq!(
            outbound[0].decode().unwrap().get_msg_type(),
            MessageType::MsgPropose
        );
        // Keep the forwarded proposal out of the cluster through this GET.
        assert!(contexts
            .insert(read_visible(&backend, &mut cluster, &mut messages, seed, b"seed").await));
        assert_eq!(backend.raft.snapshot().commit_index, appended_index - 1);
    }
    if let Some(held) = earlier {
        assert_eq!(outbound.as_slice(), std::slice::from_ref(&held));
        drop(outbound);
        cluster.drain_until_idle([held]);
    } else {
        cluster.drain_until_idle(outbound);
    }
    cluster.tick_node(leader_id);
    assert_prefix_on_voters(&cluster, fixture.partition, appended_index, Some(prefix));
    if role.is_some() {
        assert!(contexts.insert(
            read_visible(
                &backend,
                &mut cluster,
                &mut messages,
                prefix,
                b"version two"
            )
            .await
        ));
    }
    start_wave(&mut cluster, &fixture.owner, unrelated);
    assert_prefix_on_voters(
        &cluster,
        fixture.partition,
        appended_index + 1,
        Some(prefix),
    );

    let current = backend.raft.partition_snapshot().unwrap();
    assert!(current.value_promotions.is_empty());
    assert!(current.epoch > prefix.epoch);
    let backup = &fixture.transport.replicas[0];
    release.send(()).unwrap();
    let Exchange {
        request,
        deliver,
        mut proved,
        respond,
    } = tokio::select! {
        early = &mut attempt => panic!("completed before probing its backup: {early:?}"),
        exchange = probes.recv() => exchange.unwrap(),
        message = messages.recv() => panic!("ReadIndex before backup exchange: {message:?}"),
    };
    assert_eq!(
        request,
        ReplicaPrefix {
            target: backup.local.clone(),
            epoch: current.epoch,
            partition: fixture.partition,
            required: Some(prefix),
            wave: None,
        }
    );
    let owner_lane = fixture.owner.lane(fixture.partition).unwrap();
    drop(
        owner_lane
            .storage
            .try_lock()
            .expect("owner storage during probe"),
    );
    drop(
        backup
            .lane(fixture.partition)
            .unwrap()
            .storage
            .try_lock()
            .expect("backup storage before handler"),
    );
    assert_eq!(backend.raft.partition_snapshot().unwrap(), current);
    match fault {
        Fault::LeaderDuringProbe => change_leader(&mut cluster),
        Fault::BackupGenerationDuringProbe => replace_backup(&mut cluster, backup).await,
        _ => {}
    }
    deliver.send(()).unwrap();

    let proof = tokio::select! {
        early = &mut attempt => panic!("completed with backup response held: {early:?}"),
        proof = &mut proved => proof.unwrap(),
        message = messages.recv() => panic!("ReadIndex before backup response: {message:?}"),
    };
    let backend_rejected = matches!(
        fault,
        Fault::OldRequestEpoch
            | Fault::WrongSource
            | Fault::WrongWireEpoch
            | Fault::WrongRequiredPrefix
            | Fault::MissingBackupImage
            | Fault::BackupGenerationDuringProbe
    );
    assert_eq!(proof, (!backend_rejected).then_some(request));
    if fault == Fault::NewPrefixAfterEcho {
        // Change just the Raft prefix while both durable v2 images remain intact.
        let next = next_mutation(&installed, current.epoch).certificate();
        backend.raft.propose_value_prefix(next).unwrap();
        cluster.drain_until_idle(backend.raft.take_outbound_messages());
        cluster.tick_node(leader_id);
        assert_prefix_on_voters(&cluster, fixture.partition, appended_index + 2, Some(next));
        assert!(fixture.owner.journal.has_pending(&installed).unwrap());
        assert!(backup.journal.has_pending(&installed).unwrap());
    }
    respond.send(()).unwrap();

    let mut fresh = None;
    let mut busy = None;
    let (appended, matched) = loop {
        tokio::select! {
            result = &mut attempt => break result,
            exchange = probes.recv() => panic!("a second backup exchange was issued: {}", exchange.is_some()),
            Some(message) = messages.recv() => {
                let context = read_context(&message, leader != (fault == Fault::LeaderDuringProbe));
                if fresh.as_ref() != Some(&context) {
                    assert!(fresh.replace(context.clone()).is_none(), "multiple fresh ReadIndexes");
                    assert!(contexts.insert(context));
                    drop(owner_lane.storage.try_lock().expect("owner storage during ReadIndex"));
                    assert_eq!(backend.raft.partition_snapshot().unwrap().epoch, current.epoch);
                    match fault {
                        Fault::LeaderAfterEcho => change_leader(&mut cluster),
                        Fault::BackupGenerationAfterEcho => replace_backup(&mut cluster, backup).await,
                        Fault::DeadlineAfterEcho => tokio::time::advance(WRITE_WAIT).await,
                        Fault::LostQuorumAfterEcho => cluster.filters().isolate(2, [1, 3]),
                        Fault::OwnerPendingAfterEcho => {
                            replace_owner_pending(&fixture, &installed, current.epoch);
                            assert_eq!(backend.raft.partition_snapshot().unwrap(), current);
                        }
                        Fault::BusyOwnerLaneAfterEcho => busy = Some(owner_lane.storage.try_lock().unwrap()),
                        _ => {}
                    }
                }
                cluster.drain_until_idle([message]);
            }
        }
    };
    drop(busy);
    let expected_fresh = matches!(
        fault,
        Fault::None
            | Fault::LeaderDuringProbe
            | Fault::LeaderAfterEcho
            | Fault::BackupGenerationAfterEcho
            | Fault::DeadlineAfterEcho
            | Fault::LostQuorumAfterEcho
            | Fault::OwnerPendingAfterEcho
            | Fault::NewPrefixAfterEcho
            | Fault::BusyOwnerLaneAfterEcho
    );
    assert_eq!(fresh.is_some(), expected_fresh, "{fault:?}");
    assert_eq!(
        appended,
        role.is_none().then_some(appended_index),
        "{fault:?}"
    );
    assert_eq!(
        matched,
        (fault == Fault::None).then_some(appended_index),
        "{fault:?}"
    );
    assert_eq!(
        Instant::now() >= deadline,
        matches!(
            fault,
            Fault::LostEcho | Fault::DeadlineAfterEcho | Fault::LostQuorumAfterEcho
        ),
        "{fault:?}"
    );
    assert_eq!(install_counts(&fixture), expected_installs);
    assert_images(&fixture, prefix, 0);
    if rewind {
        eprintln!("PLAN009 rollback_injected=true reused=false delivered=earlier_only prior_get=1 applied_get=2 matched={matched:?} reply=ambiguous");
        return;
    }
    if role.is_some() {
        eprintln!("PLAN009 effect owner_leader={leader} fault={fault:?} prior_get={} applied_get=2 applied={appended_index} matched={matched:?} reply=ambiguous", if leader {"omitted"} else {"1"});
        return;
    }
    eprintln!(
        "PLAN008 backup fault={fault:?} appended={appended:?} matched={matched:?} reply=ambiguous"
    );
}

#[tokio::test(start_paused = true)]
async fn plan009_observe_effect_on_both_roles_with_concurrent_get() {
    for leader in [true, false] {
        for fault in [
            Fault::None,
            Fault::LostEcho,
            Fault::OldRequestEpoch,
            Fault::WrongSource,
            Fault::WrongWireEpoch,
            Fault::WrongRequiredPrefix,
            Fault::MissingBackupImage,
            Fault::EchoGeneration,
            Fault::EchoEpoch,
            Fault::EchoPrefix,
            Fault::LeaderDuringProbe,
            Fault::LeaderAfterEcho,
            Fault::BackupGenerationDuringProbe,
            Fault::BackupGenerationAfterEcho,
            Fault::DeadlineAfterEcho,
            Fault::LostQuorumAfterEcho,
            Fault::OwnerPendingAfterEcho,
            Fault::NewPrefixAfterEcho,
            Fault::BusyOwnerLaneAfterEcho,
        ] {
            EFFECT_OWNER_LEADER.scope(leader, check_backup(fault)).await;
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan009_artificial_owner_rollback_can_hide_an_earlier_forward() {
    EFFECT_OWNER_LEADER
        .scope(false, check_history(Fault::None, true))
        .await;
}

#[tokio::test(start_paused = true)]
async fn plan009_old_pending_image_never_counts_as_a_fresh_effect() {
    EFFECT_OWNER_LEADER
        .scope(
            true,
            BACKUP_WITNESS.scope((), new_leader_cannot_attribute_the_old_pending_image()),
        )
        .await;
}

#[tokio::test(start_paused = true)]
async fn plan022_old_pending_image_completes_before_the_new_put() {
    EFFECT_OWNER_LEADER
        .scope(
            true,
            BACKUP_WITNESS.scope((), Box::pin(old_pending_image_case(true))),
        )
        .await;
}

#[tokio::test(start_paused = true)]
async fn plan008_leader_accepts_exact_backup_witness_without_new_ack() {
    check_backup(Fault::None).await;
}

#[tokio::test(start_paused = true)]
async fn plan008_leader_rejects_missing_or_inexact_backup_echo() {
    for fault in [
        Fault::LostEcho,
        Fault::OldRequestEpoch,
        Fault::WrongSource,
        Fault::WrongWireEpoch,
        Fault::WrongRequiredPrefix,
        Fault::MissingBackupImage,
        Fault::EchoGeneration,
        Fault::EchoEpoch,
        Fault::EchoPrefix,
    ] {
        check_backup(fault).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan008_leader_rechecks_authority_deadline_and_storage_after_backup_echo() {
    for fault in [
        Fault::LeaderDuringProbe,
        Fault::LeaderAfterEcho,
        Fault::BackupGenerationDuringProbe,
        Fault::BackupGenerationAfterEcho,
        Fault::DeadlineAfterEcho,
        Fault::LostQuorumAfterEcho,
        Fault::OwnerPendingAfterEcho,
        Fault::NewPrefixAfterEcho,
        Fault::BusyOwnerLaneAfterEcho,
    ] {
        check_backup(fault).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan008_reused_pending_image_never_gets_a_reply_witness() {
    BACKUP_WITNESS
        .scope((), new_leader_cannot_attribute_the_old_pending_image())
        .await;
}
