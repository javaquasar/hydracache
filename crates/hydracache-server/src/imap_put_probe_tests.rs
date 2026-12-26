//! Test-only reply evidence for anonymous direct PUTs.
use std::cell::Cell;
use std::fmt::Debug;
use std::future::Future;
use std::pin::Pin;

use super::*;
use crate::imap_owner_read::initial_put_read_index_tests::record_requests;
use hydracache::{PrimaryRebalanceCommand, PrimaryTransferTask};
use hydracache_cluster_raft::{InMemoryRaftLogStore, RaftPutReplyProbe};
use hydracache_cluster_testkit::RuntimeRaftCluster;
use tokio::sync::mpsc::UnboundedReceiver;

#[path = "imap_put_admission_tests.rs"]
mod admission;
#[path = "imap_put_start_authority_tests.rs"]
mod authority;
#[path = "imap_put_backup_tests.rs"]
mod backup;
#[path = "imap_put_start_competing_tests.rs"]
mod competing;
#[path = "imap_put_poll_tests.rs"]
pub(in crate::imap_value_plane) mod polling;
#[path = "imap_put_recovery_tests.rs"]
mod recovery;
#[path = "imap_put_two_owners_tests.rs"]
mod two_owners;

tokio::task_local! { static OBSERVED: std::cell::Cell<Option<u64>>; }
tokio::task_local! { static PENDING_RETRY: Cell<Option<bool>>; }

tokio::task_local! { static LEADER_APPEND: Cell<Option<u64>>; }

pub(in crate::imap_value_plane) fn leader_reuse() -> Option<bool> {
    LEADER_APPEND
        .try_with(|_| PENDING_RETRY.with(|slot| slot.get().expect("prepared")))
        .ok()
}

pub(in crate::imap_value_plane) fn effect_armed() -> bool {
    backup::effect_role().is_some()
}

pub(in crate::imap_value_plane) fn appended(index: u64) {
    LEADER_APPEND.with(|slot| assert_eq!(slot.replace(Some(index)), None));
}

pub(in crate::imap_value_plane) fn armed() -> bool {
    OBSERVED.try_with(|_| ()).is_ok()
}

pub(in crate::imap_value_plane) fn observe_pending_retry(reused: bool) {
    let _ = PENDING_RETRY.try_with(|result| assert_eq!(result.replace(Some(reused)), None));
}

async fn record_pending_retry<F: Future>(attempt: F) -> (F::Output, bool) {
    PENDING_RETRY
        .scope(Cell::new(None), async {
            let reply = attempt.await;
            let reused = PENDING_RETRY.with(|result| result.get().expect("PUT prepared once"));
            (reply, reused)
        })
        .await
}

pub(in crate::imap_value_plane) async fn observe<S: RaftLogStore>(
    backend: &ValueBackend<S>,
    probe: RaftPutReplyProbe<'_, S>,
    mutation: &Mutation,
    deadline: Instant,
) {
    if backup::armed() {
        let index = backup::matching_backup(backend, probe, mutation, deadline).await;
        OBSERVED.with(|result| result.set(index));
        return;
    }
    let Ok(fresh) = request_read_index(&backend.raft, &backend.raft_transport, deadline).await
    else {
        return;
    };
    let lane = backend.replica.lane(mutation.record.partition).unwrap();
    let Ok(_guard) = lane.storage.try_lock() else {
        return;
    };
    if backend.check_installed(mutation).is_err() {
        return;
    }
    let validate = |view: &RaftPartitionSnapshot| {
        backend.replica.roster_compatible(view)
            && admitted(view, &mutation.owner)
            && mutation.backups.iter().all(|member| admitted(view, member))
            && backend
                .replica
                .placement(view, mutation.record.partition)
                .is_some_and(|p| p.primary == mutation.owner && p.backups == mutation.backups)
            && Instant::now() < deadline
    };
    let index = if LEADER_APPEND.try_with(|_| ()).is_ok() {
        probe.matching_leader_entry(fresh, validate)
    } else {
        probe.matching_entry(fresh, validate)
    };
    OBSERVED.with(|result| result.set(index));
}

pub(super) struct Group {
    pub(super) cluster: RuntimeRaftCluster,
    pub(super) fixture: Fixture,
    pub(super) backend: ValueBackend<InMemoryRaftLogStore>,
    pub(super) messages: UnboundedReceiver<RaftWireMessage>,
    pub(super) unrelated: PartitionId,
}

#[tokio::test(start_paused = true)]
async fn plan006_fresh_proof_cannot_rewrite_the_direct_call_epoch() {
    use crate::imap_owner_read::request_initial_put_read_index;
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let before = backend.raft.partition_snapshot().unwrap();
    let deadline = Instant::now() + WRITE_WAIT;
    let req = put(b"first");
    let (ns, key, operation) = WriteOp::request(&req).unwrap();
    let (route, key) = backend.replica.scope.route_key("tenant", ns, key).unwrap();
    let input = WriteInput {
        partition: route.partition,
        key,
        identity: None,
        fingerprint: hash(&req),
        operation,
        routed_epoch: Some(before.epoch),
    };
    let lane = backend.replica.lane(input.partition).unwrap();
    let _write = backend.replica.writes.try_acquire().unwrap();
    let _permit = lane.writer.try_acquire().unwrap();
    // Give the candidate the strongest case: a fresh valid proof despite an old
    // route. Production still has to reject that route before any installation.
    let wait =
        request_initial_put_read_index(&backend.raft, &backend.raft_transport, deadline, || true);
    tokio::pin!(wait);
    let journals = || {
        [&fixture.owner, &fixture.transport.replicas[0]]
            .map(|r| serde_json::to_value(r.journal.load(fixture.partition).unwrap()).unwrap())
    };
    let original = journals();
    let mut contexts = Vec::new();
    let fresh = loop {
        tokio::select! {
            result = &mut wait => break result.unwrap(),
            Some(message) = messages.recv() => {
                let wire = message.decode().unwrap();
                assert_eq!(wire.get_msg_type(), MessageType::MsgReadIndex);
                contexts.push(wire.entries[0].data.clone());
                match contexts.len() {
                    1 => start_wave(&mut cluster, &fixture.owner, unrelated),
                    2 => cluster.drain_until_idle([message]),
                    _ => panic!("unexpected third proof request"),
                }
            }
        }
    };
    assert_eq!(contexts.len(), 2);
    assert_ne!(contexts[0], contexts[1]);
    let ready = backend.ready_to_write(lane, &input, deadline).await;
    let _storage = lane.storage.try_lock().unwrap();
    let (prepared, _fence) = fresh
        .with_value_write_fence(|view, _| {
            assert!(Instant::now() < deadline);
            assert!(view.epoch > before.epoch);
            let placement = backend.replica.placement(&view, input.partition).unwrap();
            assert_eq!(placement.primary, fixture.owner.local);
            assert_eq!(
                placement.backups,
                [fixture.transport.replicas[0].local.clone()]
            );
            assert!(admitted(&view, &placement.primary) && admitted(&view, &placement.backups[0]));
            backend.prepare(input, &view, ready, None)
        })
        .unwrap();
    assert_eq!(prepared.err(), Some(before_apply()));
    assert_eq!(fixture.owner.owner_applies(), 0);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 0);
    assert!(fixture.transport.last.lock().unwrap().is_none());
    assert_eq!(fixture.version(), 0);
    assert_eq!(journals(), original);
}

impl Group {
    pub(super) async fn new() -> Self {
        Self::with_replicas(|member, replication| replica(member, replication, scope)).await
    }

    async fn with_replicas(
        open: impl FnMut(PartitionMember, ReplicationConfig) -> Arc<ValueReplica>,
    ) -> Self {
        let mut cluster = RuntimeRaftCluster::three_node();
        cluster.campaign(1);
        for id in ["a", "b", "c"] {
            cluster.join_member(1, id).await.unwrap();
        }
        let partition = scope().locate(b"key".to_vec()).unwrap().0;
        let unrelated = PartitionId::new((partition.value() + 1) % 271);
        let leader = cluster.node(1);
        let epoch = leader.partition_snapshot().unwrap().epoch;
        // Only a control-plane seed is needed for the non-writer transfer.
        leader
            .propose_value_prefix(PartitionValuePrefix {
                partition: unrelated,
                epoch,
                version: 1,
                previous: [0; 32],
                digest: [7; 32],
            })
            .unwrap();
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(1);
        for id in 1..=3 {
            let view = cluster.node(id).partition_snapshot().unwrap();
            assert!(!view.value_prefixes.contains_key(&partition));
            assert_eq!(view.value_prefixes[&unrelated].version, 1);
        }
        Self::attach(cluster, partition, unrelated, open)
    }

    fn attach(
        cluster: RuntimeRaftCluster,
        partition: PartitionId,
        unrelated: PartitionId,
        mut open: impl FnMut(PartitionMember, ReplicationConfig) -> Arc<ValueReplica>,
    ) -> Self {
        // Bind the owner to voter 2 and its backup to voter 3. Each checks its own applied metadata.
        let raft = cluster.node(2);
        let replication = ReplicationConfig {
            replication_factor: 2,
            sync_backups: 1,
            ..ReplicationConfig::local_first()
        };
        let roles = PartitionTopology::from_snapshot(
            raft.partition_snapshot().unwrap(),
            D2_PARTITION_COUNT,
            replication,
        )
        .unwrap()
        .placement(partition)
        .unwrap();
        let fixture = Fixture::assemble(
            cluster.node(3),
            open(roles.primary, replication),
            vec![open(roles.backups[0].clone(), replication)],
            partition,
            Arc::new(ManualClock::default()),
        );
        let (raft_transport, messages) = record_requests();
        let owner = fixture.owner.clone();
        let read = RaftOwnerReadBackend::new(
            raft.clone(),
            raft_transport.clone(),
            owner.clone(),
            owner.local.clone(),
            D2_PARTITION_COUNT,
            owner.replication,
        );
        let backend = ValueBackend {
            raft,
            raft_transport,
            value_transport: Some(fixture.transport.clone()),
            replica: owner,
            read,
        };
        Self {
            cluster,
            fixture,
            backend,
            messages,
            unrelated,
        }
    }
}

pub(super) fn start_wave(
    cluster: &mut RuntimeRaftCluster,
    owner: &ValueReplica,
    partition: PartitionId,
) {
    let id = propose_wave(cluster, owner, partition);
    cluster.tick_node(cluster.leader_id().unwrap());
    for id_node in 1..=3 {
        let snapshot = cluster.node(id_node).partition_snapshot().unwrap();
        assert_eq!(snapshot.epoch, id);
        assert_eq!(
            snapshot
                .primary_rebalance
                .unwrap()
                .head()
                .unwrap()
                .partition,
            partition
        );
    }
}

fn propose_wave(
    cluster: &mut RuntimeRaftCluster,
    owner: &ValueReplica,
    partition: PartitionId,
) -> ClusterEpoch {
    let leader = cluster.node(cluster.leader_id().unwrap());
    let view = leader.partition_snapshot().unwrap();
    let placement = owner.placement(&view, partition).unwrap();
    let id = ClusterEpoch::new(view.epoch.value() + 1);
    leader
        .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
            id,
            scope: [4; 32],
            sync_backups: 1,
            tasks: vec![PrimaryTransferTask {
                partition,
                source: placement.primary,
                target: placement.backups[0].clone(),
                recovery: false,
            }],
        })
        .unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    id
}

#[tokio::test(start_paused = true)]
async fn plan006_original_put_observes_only_a_disjoint_wave_with_fresh_authority() {
    for (disjoint, lose_quorum) in [(true, false), (false, false), (true, true)] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let before = backend.raft.partition_snapshot().unwrap();
        let (proposed, release) = fixture.owner.reply_checkpoint.pause();
        let deadline = Instant::now() + WRITE_WAIT;
        let envelope = ClientRequestEnvelope::new("direct", put(b"first"));
        let attempt = OBSERVED.scope(std::cell::Cell::new(None), async {
            let reply = backend
                .write_at_proven(
                    "tenant",
                    &envelope,
                    MAX_VALUE_BYTES,
                    deadline,
                    Some(before.epoch),
                )
                .await;
            (reply, OBSERVED.with(|r| r.get()))
        });
        tokio::pin!(attempt);
        let mut proposed = proposed;
        let prefix = loop {
            tokio::select! {
                early = &mut attempt => panic!("early PUT completion {early:?}"),
                result = &mut proposed => break result.unwrap(),
                Some(message) = messages.recv() => cluster.drain_until_idle([message]),
            }
        };
        assert_eq!(prefix, durable_attempt(&fixture, None));
        assert_eq!(prefix.version, 1);
        assert!(!backend
            .raft
            .partition_snapshot()
            .unwrap()
            .value_prefixes
            .contains_key(&fixture.partition));
        cluster.drain_until_idle(backend.raft.take_outbound_messages());
        cluster.tick_node(1);
        let index = before.applied_index + 1;
        for id in 1..=3 {
            let snapshot = cluster.node(id).partition_snapshot().unwrap();
            assert_eq!(snapshot.applied_index, index);
            assert_eq!(snapshot.commit_index, index);
            assert_eq!(snapshot.value_prefixes[&fixture.partition], prefix);
        }
        start_wave(
            &mut cluster,
            &fixture.owner,
            if disjoint {
                unrelated
            } else {
                fixture.partition
            },
        );
        if lose_quorum {
            cluster.filters().isolate(2, [1, 3]);
        }
        release.send(()).unwrap();
        let mut issued = 0;
        let (reply, observed) = loop {
            tokio::select! {
                result = &mut attempt => break result,
                Some(message) = messages.recv() => {
                    issued += 1;
                    cluster.drain_until_idle([message]);
                }
            }
        };
        assert_eq!(issued, 1);
        assert_eq!(reply, Err(ambiguous()));
        assert_eq!(observed, (disjoint && !lose_quorum).then_some(index));
        assert_eq!(Instant::now() >= deadline, lose_quorum);
        assert_eq!(prefix, durable_attempt(&fixture, None));
        assert_images(&fixture, prefix, 0);
        eprintln!("PLAN006 disjoint={disjoint} lost_quorum={lose_quorum} exact={prefix:?} applied={index} observed={observed:?} remaining_us={}",deadline.saturating_duration_since(Instant::now()).as_micros());
    }
}

async fn capture_forward<F: Future>(
    mut attempt: Pin<&mut F>,
    cluster: &mut RuntimeRaftCluster,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
) -> RaftWireMessage
where
    F::Output: Debug,
{
    for kind in [MessageType::MsgReadIndex, MessageType::MsgPropose] {
        let message = tokio::select! {
            early = &mut attempt => panic!("PUT completed before sending {kind:?}: {early:?}"),
            message = messages.recv() => message.expect("Raft probe sender alive"),
        };
        assert_eq!((message.from, message.to), (2, 1));
        let wire = message.decode().unwrap();
        assert_eq!(wire.get_msg_type(), kind);
        assert_eq!(wire.entries.len(), 1);
        if kind == MessageType::MsgPropose {
            return message;
        }
        cluster.drain_until_idle([message]);
    }
    unreachable!("PUT must forward a proposal");
}

fn read_context(message: &RaftWireMessage, leader: bool) -> Vec<u8> {
    let wire = message.decode().unwrap();
    assert_eq!(message.from, 2);
    let context = if leader {
        assert_eq!(wire.get_msg_type(), MessageType::MsgHeartbeat);
        wire.context.to_vec()
    } else {
        assert_eq!(wire.get_msg_type(), MessageType::MsgReadIndex);
        assert_eq!(message.to, 1);
        assert_eq!(wire.entries.len(), 1);
        wire.entries[0].data.to_vec()
    };
    assert!(!context.is_empty());
    context
}

async fn drive_initial_leader_read<F: Future>(
    mut attempt: Pin<&mut F>,
    cluster: &mut RuntimeRaftCluster,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
) -> Vec<u8>
where
    F::Output: Debug,
{
    // Collect both sends before returning quorum evidence. Delivering any
    // initial heartbeat once the proposal is appended can also flush that proposal.
    let mut heartbeats = Vec::new();
    for _ in 0..2 {
        heartbeats.push(tokio::select! {
            early = &mut attempt => panic!("write finished before initial ReadIndex: {early:?}"),
            message = messages.recv() => message.expect("Raft probe sender alive"),
        });
    }
    let first = read_context(&heartbeats[0], true);
    assert_eq!(first, read_context(&heartbeats[1], true));
    let mut targets = [heartbeats[0].to, heartbeats[1].to];
    targets.sort_unstable();
    assert_eq!(targets, [1, 3]);
    cluster.drain_until_idle(heartbeats);
    first
}

fn assert_prefix_on_voters(
    cluster: &RuntimeRaftCluster,
    partition: PartitionId,
    index: u64,
    expected: Option<PartitionValuePrefix>,
) {
    for id in 1..=3 {
        let view = cluster.node(id).partition_snapshot().unwrap();
        assert_eq!(view.applied_index, index, "voter {id}");
        assert_eq!(view.commit_index, index, "voter {id}");
        assert_eq!(view.value_prefixes.get(&partition).copied(), expected);
    }
}

#[tokio::test(start_paused = true)]
async fn plan007_identical_put_reuses_pending_and_returns_the_earlier_certificate() {
    identical_put_after_timeout(false, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan007_identical_put_probe_matches_earlier_proposal_across_disjoint_wave() {
    identical_put_after_timeout(true, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan007_identical_put_reuses_pending_version_two_across_disjoint_wave() {
    identical_put_after_timeout(true, true).await;
}

fn install_counts(fixture: &Fixture) -> (u64, u64) {
    (
        fixture.owner.owner_applies(),
        fixture.transport.replicas[0].replica_applies(),
    )
}

fn last_mutation(fixture: &Fixture) -> Mutation {
    fixture
        .transport
        .last
        .lock()
        .unwrap()
        .as_ref()
        .unwrap()
        .mutation
        .clone()
}

async fn certify_new_put(
    group: &mut Group,
    envelope: &ClientRequestEnvelope,
) -> PartitionValuePrefix {
    let before = group.backend.raft.partition_snapshot().unwrap();
    let partition = group.fixture.partition;
    let prior = before.value_prefixes.get(&partition).copied();
    let (owner_installs, backup_installs) = install_counts(&group.fixture);
    let deadline = Instant::now() + WRITE_WAIT;
    let attempt = record_pending_retry(group.backend.write_at_proven(
        "tenant",
        envelope,
        MAX_VALUE_BYTES,
        deadline,
        Some(before.epoch),
    ));
    tokio::pin!(attempt);
    let wire = capture_forward(attempt.as_mut(), &mut group.cluster, &mut group.messages).await;
    let mutation = last_mutation(&group.fixture);
    let latest = mutation.certificate();
    assert_eq!(mutation.identity, None);
    assert_eq!(latest.epoch, before.epoch);
    assert_eq!(latest.version, prior.map_or(1, |prefix| prefix.version + 1));
    assert_eq!(
        latest.previous,
        prior.map_or([0; 32], |prefix| prefix.digest)
    );
    for replica in [&group.fixture.owner, &group.fixture.transport.replicas[0]] {
        assert!(replica.journal.has_pending(&mutation).unwrap());
    }
    assert_eq!(
        install_counts(&group.fixture),
        (owner_installs + 1, backup_installs + 1)
    );
    group.cluster.drain_until_idle([wire]);
    group.cluster.tick_node(1);
    assert_eq!(
        attempt.await,
        (Ok((ClientResponse::Stored, Some(latest.into()))), false)
    );
    assert!(Instant::now() < deadline);
    assert_prefix_on_voters(
        &group.cluster,
        partition,
        before.applied_index + 1,
        Some(latest),
    );
    assert_images(&group.fixture, latest, 0);
    latest
}

async fn identical_put_after_timeout(advance_epoch: bool, seed: bool) {
    let mut group = Group::new().await;
    let seed_prefix = if seed {
        let envelope = ClientRequestEnvelope::new("seed", put(b"seed"));
        Some(certify_new_put(&mut group, &envelope).await)
    } else {
        None
    };
    let (prefix, certified_epoch) =
        certify_earlier_put(&mut group, seed_prefix, advance_epoch).await;
    let fresh = ClientRequestEnvelope::new("fresh", put(b"first"));
    let latest = certify_new_put(&mut group, &fresh).await;
    assert_eq!(latest.epoch, certified_epoch);
    assert_eq!(latest.version, prefix.version + 1);
    assert_eq!(latest.previous, prefix.digest);
    assert_ne!(latest.digest, prefix.digest);
    let expected_installs = u64::from(seed) + 3;
    assert_eq!(
        install_counts(&group.fixture),
        (expected_installs, expected_installs)
    );
    eprintln!(
        "PLAN007 seed={seed} advanced_epoch={advance_epoch} fresh_version={} installations={:?}",
        latest.version,
        install_counts(&group.fixture)
    );
}

async fn certify_earlier_put(
    group: &mut Group,
    seed_prefix: Option<PartitionValuePrefix>,
    advance_epoch: bool,
) -> (PartitionValuePrefix, ClusterEpoch) {
    let Group {
        cluster,
        fixture,
        backend,
        messages,
        unrelated,
    } = group;
    let partition = fixture.partition;
    let before = backend.raft.partition_snapshot().unwrap();
    assert_eq!(before.value_prefixes.get(&partition).copied(), seed_prefix);
    let base_installs = seed_prefix.map_or(0, |prefix| prefix.version);
    let backup = &fixture.transport.replicas[0];
    let journals = [&fixture.owner.journal, &backup.journal];
    let first = ClientRequestEnvelope::new("first", put(b"first"));
    let first_deadline = Instant::now() + WRITE_WAIT;
    let attempt = record_pending_retry(backend.write_at_proven(
        "tenant",
        &first,
        MAX_VALUE_BYTES,
        first_deadline,
        Some(before.epoch),
    ));
    tokio::pin!(attempt);
    let first_wire = capture_forward(attempt.as_mut(), cluster, messages).await;
    let first_mutation = last_mutation(fixture);
    let prefix = first_mutation.certificate();
    assert_eq!(prefix.epoch, before.epoch);
    assert_eq!(prefix.version, base_installs + 1);
    assert_eq!(
        prefix.previous,
        seed_prefix.map_or([0; 32], |prefix| prefix.digest)
    );
    assert_eq!(first_mutation.identity, None);
    assert_eq!(first_mutation.expires_not_before_ms, None);
    assert_eq!(
        first_mutation.decision.as_ref().unwrap().request,
        hash(&first.request)
    );
    assert_eq!(
        install_counts(fixture),
        (base_installs + 1, base_installs + 1)
    );
    assert!(Instant::now() < first_deadline);
    assert_eq!(attempt.await, (Err(ambiguous()), false));
    assert!(Instant::now() >= first_deadline);
    assert_prefix_on_voters(cluster, partition, before.applied_index, seed_prefix);
    let pending = journals.map(|journal| {
        let image = journal.load(partition).unwrap();
        assert_eq!(
            image.pending_retry(seed_prefix, before.epoch),
            Some(&first_mutation)
        );
        let stored = journal
            .read_entry(partition, &first_mutation.key, &image, seed_prefix)
            .unwrap();
        assert_eq!(
            stored.map(|entry| entry.record.version),
            seed_prefix.map(|prefix| prefix.version)
        );
        serde_json::to_value(image).unwrap()
    });
    assert_eq!(pending[0], pending[1]);

    let second = ClientRequestEnvelope::new("second", first.request.clone());
    let second_deadline = Instant::now() + WRITE_WAIT;
    let attempt = OBSERVED.scope(Cell::new(None), async {
        let (reply, reused) = record_pending_retry(backend.write_at_proven(
            "tenant",
            &second,
            MAX_VALUE_BYTES,
            second_deadline,
            Some(before.epoch),
        ))
        .await;
        (reply, reused, OBSERVED.with(Cell::get))
    });
    tokio::pin!(attempt);
    let second_wire = capture_forward(attempt.as_mut(), cluster, messages).await;
    assert_eq!(first_wire, second_wire);
    assert_eq!(last_mutation(fixture), first_mutation);
    assert_eq!(
        install_counts(fixture),
        (base_installs + 2, base_installs + 2)
    );
    assert_eq!(
        journals.map(|journal| serde_json::to_value(journal.load(partition).unwrap()).unwrap()),
        pending
    );
    assert_prefix_on_voters(cluster, partition, before.applied_index, seed_prefix);

    // Both calls reached forwarding. Only the earlier call's packet reaches Raft.
    cluster.drain_until_idle([first_wire]);
    cluster.tick_node(1);
    let earlier_index = before.applied_index + 1;
    assert_prefix_on_voters(cluster, partition, earlier_index, Some(prefix));
    if advance_epoch {
        let roles = fixture.owner.placement(&before, partition).unwrap();
        assert_eq!(roles.primary, fixture.owner.local);
        assert_eq!(
            roles.backups.as_slice(),
            std::slice::from_ref(&backup.local)
        );
        start_wave(cluster, &fixture.owner, *unrelated);
        assert_prefix_on_voters(cluster, partition, earlier_index + 1, Some(prefix));
        for id in 1..=3 {
            let view = cluster.node(id).partition_snapshot().unwrap();
            let current = fixture.owner.placement(&view, partition).unwrap();
            assert_eq!(current.primary, roles.primary);
            assert_eq!(current.backups, roles.backups);
            assert!(admitted(&view, &current.primary) && admitted(&view, &current.backups[0]));
        }
    }
    let mut reply_reads = 0;
    let (reply, reused, observed) = loop {
        tokio::select! {
            result = &mut attempt => break result,
            message = messages.recv() => {
                let message = message.expect("Raft probe sender alive");
                assert_eq!(message.decode().unwrap().get_msg_type(), MessageType::MsgReadIndex);
                reply_reads += 1;
                cluster.drain_until_idle([message]);
            }
        }
    };
    assert!(reused);
    let probe_can_scan = advance_epoch && seed_prefix.is_none();
    assert_eq!(reply_reads, usize::from(probe_can_scan));
    assert_eq!(observed, probe_can_scan.then_some(earlier_index));
    let expected = if advance_epoch {
        Err(ambiguous())
    } else {
        Ok((ClientResponse::Stored, Some(prefix.into())))
    };
    assert_eq!(reply, expected);
    assert!(Instant::now() < second_deadline);
    assert_eq!(
        cluster
            .delivered()
            .iter()
            .filter(|m| **m == second_wire)
            .count(),
        1
    );
    assert_eq!(
        install_counts(fixture),
        (base_installs + 2, base_installs + 2)
    );
    assert_images(fixture, prefix, 0);

    let certified = backend.raft.partition_snapshot().unwrap();
    for journal in journals {
        let image = journal.load(partition).unwrap();
        assert!(image.pending_retry(Some(prefix), certified.epoch).is_none());
    }
    eprintln!(
        "PLAN007 seed={} advanced_epoch={advance_epoch} first=ambiguous second={reply:?} reused_pending={reused} earlier_index={earlier_index} probe_index={observed:?} version={} installations={:?}",
        seed_prefix.is_some(),
        prefix.version,
        install_counts(fixture)
    );
    (prefix, certified.epoch)
}

#[tokio::test(start_paused = true)]
async fn plan007_new_leader_cannot_attribute_the_old_pending_image() {
    new_leader_cannot_attribute_the_old_pending_image().await;
}

async fn new_leader_cannot_attribute_the_old_pending_image() {
    let mut group = Group::new().await;
    let seed = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("seed", put(b"seed")),
    )
    .await;
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = group;
    let first = ClientRequestEnvelope::new("held", put(b"first"));
    let attempt = record_pending_retry(backend.write_at_proven(
        "tenant",
        &first,
        MAX_VALUE_BYTES,
        Instant::now() + WRITE_WAIT,
        Some(seed.epoch),
    ));
    tokio::pin!(attempt);
    let held = capture_forward(attempt.as_mut(), &mut cluster, &mut messages).await;
    assert_eq!(attempt.await, (Err(ambiguous()), false));
    let pending = last_mutation(&fixture);
    if effect_armed() {
        // A timed out while forwarded. A different B must not evict pending A
        // in this epoch just because it misses the retry fingerprint filter.
        let other = ClientRequestEnvelope::new("other", put(b"different"));
        let before = install_counts(&fixture);
        let write_b = record_pending_retry(backend.write_at_proven(
            "tenant",
            &other,
            MAX_VALUE_BYTES,
            Instant::now() + WRITE_WAIT,
            Some(seed.epoch),
        ));
        tokio::pin!(write_b);
        recovery::drive_read_index(write_b.as_mut(), &mut cluster, &mut messages, false).await;
        assert_eq!(write_b.await, (Err(before_apply()), false));
        assert_eq!(install_counts(&fixture), before);
        assert!(fixture.owner.journal.has_pending(&pending).unwrap());
        assert!(fixture.transport.replicas[0]
            .journal
            .has_pending(&pending)
            .unwrap());
        assert_eq!(
            backend.raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition],
            seed
        );
        eprintln!("PLAN009 held_a=ambiguous different_b=before_apply pending_copies=2");
    }
    cluster.request_leadership_transfer(1, 2).unwrap();
    cluster.tick_node(2);
    assert_eq!(cluster.leader_id(), Some(2));
    let before = backend
        .raft
        .log_compaction_observation()
        .unwrap()
        .last_log_index;
    assert_eq!(backend.raft.snapshot().commit_index, before);
    let second = ClientRequestEnvelope::new("retry", first.request.clone());
    let deadline = Instant::now() + WRITE_WAIT;
    let attempt = LEADER_APPEND.scope(
        Cell::new(None),
        OBSERVED.scope(Cell::new(None), async {
            let (reply, reused) = record_pending_retry(backend.write_at_proven(
                "tenant",
                &second,
                MAX_VALUE_BYTES,
                deadline,
                Some(seed.epoch),
            ))
            .await;
            assert!(reused);
            assert_eq!(reply, Err(ambiguous()));
            assert_eq!(LEADER_APPEND.with(Cell::get), None);
            assert_eq!(OBSERVED.with(Cell::get), None);
        }),
    );
    tokio::pin!(attempt);
    loop {
        tokio::select! {
            () = &mut attempt => break,
            Some(message) = messages.recv() => cluster.drain_until_idle([message]),
        }
    }
    assert!(Instant::now() < deadline);
    assert_eq!(install_counts(&fixture), (3, 3));
    assert_eq!(last_mutation(&fixture), pending);
    assert_eq!(
        backend
            .raft
            .log_compaction_observation()
            .unwrap()
            .last_log_index,
        before
    );
    assert!(!cluster.delivered().contains(&held));
    assert_prefix_on_voters(&cluster, fixture.partition, before, Some(seed));
    eprintln!(
        "PLAN007 server_leader reused_pending=true last={before} appended=None reply=ambiguous"
    );
}

#[tokio::test(start_paused = true)]
async fn plan007_owner_leader_binds_the_seeded_put_but_never_overrides_the_error() {
    for lose_quorum in [false, true] {
        let mut group = Group::new().await;
        let seed = certify_new_put(
            &mut group,
            &ClientRequestEnvelope::new("seed", put(b"seed")),
        )
        .await;
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = group;
        cluster.request_leadership_transfer(1, 2).unwrap();
        cluster.tick_node(2);
        assert_eq!(cluster.leader_id(), Some(2));
        let before = backend.raft.partition_snapshot().unwrap();
        let expected = before.applied_index + 1;
        let (mut proposed, release) = fixture.owner.reply_checkpoint.pause();
        let deadline = Instant::now() + WRITE_WAIT;
        let envelope = ClientRequestEnvelope::new("leader", put(b"first"));
        let attempt = LEADER_APPEND.scope(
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
                assert_eq!(reply, Err(ambiguous()));
                (LEADER_APPEND.with(Cell::get), OBSERVED.with(Cell::get))
            }),
        );
        tokio::pin!(attempt);
        drive_initial_leader_read(attempt.as_mut(), &mut cluster, &mut messages).await;
        let prefix = tokio::select! {
            early = &mut attempt => panic!("early PUT completion {early:?}"),
            result = &mut proposed => result.unwrap(),
            message = messages.recv() => panic!("unexpected send before proposal release: {message:?}"),
        };
        assert_eq!((prefix.version, prefix.previous), (2, seed.digest));
        assert_eq!(install_counts(&fixture), (2, 2));
        let mutation = last_mutation(&fixture);
        assert_eq!(prefix, mutation.certificate());
        for replica in [&fixture.owner, &fixture.transport.replicas[0]] {
            assert!(replica.journal.has_pending(&mutation).unwrap());
        }
        assert_eq!(backend.raft.snapshot().commit_index, expected - 1);
        cluster.drain_until_idle(backend.raft.take_outbound_messages());
        cluster.tick_node(2);
        assert_prefix_on_voters(&cluster, fixture.partition, expected, Some(prefix));
        start_wave(&mut cluster, &fixture.owner, unrelated);
        assert_prefix_on_voters(&cluster, fixture.partition, expected + 1, Some(prefix));
        if lose_quorum {
            cluster.filters().isolate(2, [1, 3]);
        }
        release.send(()).unwrap();
        let (appended, matched) = loop {
            tokio::select! {
                result = &mut attempt => break result,
                Some(message) = messages.recv() => cluster.drain_until_idle([message]),
            }
        };
        assert_eq!(appended, Some(expected));
        assert_eq!(matched, (!lose_quorum).then_some(expected));
        assert_eq!(Instant::now() >= deadline, lose_quorum);
        assert_images(&fixture, prefix, 0);
        eprintln!("PLAN007 server_leader version=2 lost_quorum={lose_quorum} appended={appended:?} matched={matched:?} reply=ambiguous");
    }
}
