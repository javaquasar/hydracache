use super::*;
use crate::imap_value_journal::INSTALL_PRE_CAPTURE_IMAGE;
use crate::imap_value_repair::{RepairManifest, RepairStep, MAX_DELTA_BYTES, MAX_DELTA_ROWS};
use hydracache::RaftMetadataCommand;
use hydracache_cluster_raft::RaftMetadataCommandEnvelope;

struct InstallGate {
    raft: Arc<RaftMetadataRuntime>,
    spare: Arc<ValueReplica>,
    installed: Semaphore,
    resume: Semaphore,
    steps: Mutex<Vec<RepairStep>>,
}

#[async_trait::async_trait]
impl ReplicaTransport for InstallGate {
    async fn apply(&self, _: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        panic!("repair sends the image protocol")
    }

    async fn probe(&self, _: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        panic!("repair sends the image protocol")
    }

    async fn repair(&self, request: RepairRequest) -> CacheResult<RepairReceipt> {
        let install = matches!(request.step, RepairStep::Install);
        self.steps.lock().unwrap().push(request.step.clone());
        let plan = &request.manifest.plan;
        let receipt = self.spare.receive_repair(
            &self.raft,
            plan.owner.node.clone().as_str(),
            plan.old_epoch.value(),
            request,
        )?;
        if install {
            self.installed.add_permits(1);
            self.resume.acquire().await.unwrap().forget();
        }
        Ok(receipt)
    }
}

fn target(group: &Group) -> PartitionMember {
    let view = group.backend.raft.partition_snapshot().unwrap();
    let owner = &group.fixture.owner.local.node;
    let backup = &group.fixture.transport.replicas[0].local.node;
    let spare = view
        .members
        .iter()
        .find(|m| &m.node_id != owner && &m.node_id != backup)
        .unwrap();
    PartitionMember {
        node: spare.node_id.clone(),
        generation: spare.generation,
    }
}

fn old_capture(group: &Group, target: &PartitionMember) -> RepairManifest {
    let partition = group.fixture.partition;
    let owner = &group.fixture.owner;
    let backup = &group.fixture.transport.replicas[0].local;
    let epoch = group.backend.raft.partition_snapshot().unwrap().epoch;
    let required = prefix(group);
    let lane = owner.lane(partition).unwrap();
    let _writer = lane.writer.try_acquire().unwrap();
    let _storage = lane.storage.try_lock().unwrap();
    owner
        .journal
        .capture_source_image(
            PartitionReplicaRepair {
                partition,
                old_epoch: epoch,
                new_epoch: ClusterEpoch::new(epoch.value() + 1),
                owner: owner.local.clone(),
                replaced: backup.clone(),
                target: target.clone(),
                required,
                snapshot_digest: [0; 32],
                prior_backups: Some(vec![backup.clone()]),
                wave: None,
            },
            owner.repair_scope(),
            |key| owner.scope.admits_storage_key(key, partition),
        )
        .unwrap()
}

#[tokio::test(start_paused = true)]
async fn plan022_late_capture_accepts_q_after_delayed_follower_proposal() {
    late_capture(Some(true)).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_late_capture_repair_seals_p_without_q() {
    late_capture(Some(false)).await;
}

#[tokio::test(start_paused = true)]
async fn plan022_repair_does_not_send_uncertified_m() {
    late_capture(None).await;
}

async fn late_capture(write_q: Option<bool>) {
    let mut group = Group::new().await;
    assert_eq!(group.cluster.leader_id(), Some(1));
    let owner = group.fixture.owner.clone();
    let backup = group.fixture.transport.replicas[0].clone();
    let partition = group.fixture.partition;
    let view = group.backend.raft.partition_snapshot().unwrap();
    let spare = view
        .members
        .iter()
        .find(|m| m.node_id != owner.local.node && m.node_id != backup.local.node)
        .unwrap();
    let target = PartitionMember {
        node: spare.node_id.clone(),
        generation: spare.generation,
    };
    let gate = InstallGate {
        raft: group.cluster.node(1),
        spare: replica(target.clone(), owner.replication, scope),
        installed: Semaphore::new(0),
        resume: Semaphore::new(0),
        steps: Mutex::new(Vec::new()),
    };
    let request = ClientRequestEnvelope::new("late-p", put(b"first"));
    let mut a = Box::pin(group.backend.write_at_proven(
        "tenant",
        &request,
        1024,
        Instant::now() + WRITE_WAIT,
        None,
    ));
    let proof = next_quorum(a.as_mut(), &mut group.messages).await;
    let context = quorum_context(&proof);
    group.cluster.drain_until_idle([proof]);
    let proposal = tokio::select! {
        reply = &mut a => panic!("A completed before its packet was held: {reply:?}"),
        packet = group.messages.recv() => packet.unwrap(),
    };
    let image = last_apply(&group);
    let p = image.mutation.certificate();
    assert_eq!((proposal.from, proposal.to), (2, 1));
    let wire = proposal.decode().unwrap();
    assert_eq!(wire.get_msg_type(), MessageType::MsgPropose);
    let entry = RaftMetadataCommandEnvelope::decode(&wire.entries[0].data).unwrap();
    assert_eq!(entry.command, RaftMetadataCommand::CommitValuePrefix(p));
    drop(a);
    assert_stranded(&group, &image, None);

    let raft = group.backend.raft.clone();
    let (sink, mut controls) = record_requests();
    let mut repair =
        Box::pin(owner.repair_backup(&raft, &sink, &gate, partition, backup.local.clone(), target));
    let reached_install = async {
        tokio::select! {
            result = &mut repair => panic!("repair finished before Install: {result:?}"),
            permit = gate.installed.acquire() => permit.unwrap().forget(),
        }
    };
    drive(
        &mut group.cluster,
        &mut controls,
        std::pin::pin!(reached_install),
    )
    .await;
    let manifest = owner.journal.captured_transfer().unwrap().unwrap().manifest;
    assert_eq!(manifest.plan.required, None);
    assert!(owner
        .journal
        .captured_deltas(&manifest, None, None)
        .unwrap()
        .0
        .is_empty());
    assert!(gate.spare.journal.peek(partition).unwrap().covers(None));
    assert_eq!(prefix(&group), None);

    if write_q.is_none() {
        assert_eq!(
            owner.journal.captured_accounting(),
            (Some(p), encoded_len(&image.mutation), 1)
        );
        gate.resume.add_permits(1);
        let repaired = drive(&mut group.cluster, &mut controls, repair.as_mut()).await;
        let steps = gate.steps.lock().unwrap();
        assert!(
            !steps
                .iter()
                .any(|step| matches!(step, RepairStep::Delta { .. })),
            "sent a delta for uncertified M: {steps:?}"
        );
        let repaired = repaired.unwrap();
        assert_eq!((repaired.deltas, repaired.plan.required), (0, None));
        assert_eq!(
            steps
                .iter()
                .filter_map(|step| match step {
                    RepairStep::Seal { prefix } => Some(*prefix),
                    _ => None,
                })
                .collect::<Vec<_>>(),
            vec![None]
        );
        assert!(!gate.spare.journal.has_pending(&image.mutation).unwrap());
        assert_eq!(prefix(&group), None);
        assert!(owner.journal.has_pending(&image.mutation).unwrap());
        eprintln!(
            "LiveRepair::finish sent no deltas and sealed R0=None while M={p:?} was captured"
        );
        return;
    }
    let write_q = write_q.unwrap();

    group.cluster.drain_until_idle([proposal]);
    group.cluster.tick_node(1);
    assert_eq!(prefix(&group), Some(p));
    assert!(owner.journal.has_pending(&image.mutation).unwrap());
    assert_single_prefix_proposal(&group.cluster, p);
    eprintln!("late capture write_q={write_q} context={context:02x?} manifest={manifest:?} P={p:?} applied={} id={:?}",
        raft.partition_snapshot().unwrap().applied_index, entry.command_id);
    let through = if write_q {
        let key = same_partition_key(&group);
        let reply = write(
            &mut group,
            ClientRequestEnvelope::new("q", put_key(key, b"second")),
        )
        .await;
        eprintln!("late capture Q reply={reply:?}");
        assert_eq!(
            reply,
            Ok((
                ClientResponse::Stored,
                Some(AppliedVersion {
                    epoch: p.epoch,
                    version: 2
                })
            ))
        );
        group.cluster.tick_node(1);
        let q = prefix(&group).unwrap();
        assert_eq!((q.epoch, q.version, q.previous), (p.epoch, 2, p.digest));
        q
    } else {
        p
    };
    gate.resume.add_permits(1);
    let result = drive(&mut group.cluster, &mut controls, repair.as_mut()).await;
    eprintln!("late capture LiveRepair::finish result={result:?}");
    let repaired = result.unwrap();
    assert_eq!(repaired.deltas, through.version);
    assert_eq!(repaired.plan.required, Some(through));
    assert_eq!(repaired.plan.snapshot_digest, manifest.plan.snapshot_digest);
    assert!(gate
        .spare
        .journal
        .peek(partition)
        .unwrap()
        .covers(Some(through)));
    let steps = gate.steps.lock().unwrap();
    let deltas: Vec<_> = steps
        .iter()
        .filter_map(|step| match step {
            RepairStep::Delta { mutation } => Some(mutation.certificate()),
            _ => None,
        })
        .collect();
    assert_eq!(deltas, if write_q { vec![p, through] } else { vec![p] });
    assert!(steps
        .iter()
        .any(|step| matches!(step, RepairStep::Seal { prefix } if *prefix == Some(through))));
    let audit = |replica: &ValueReplica| {
        replica
            .journal
            .audit_image(through, |key| {
                replica.scope.admits_storage_key(key, partition)
            })
            .unwrap()
    };
    assert_eq!(audit(&owner), audit(&gate.spare));
}

#[tokio::test(start_paused = true)]
async fn plan022_capture_before_and_after_install_has_one_delta() {
    for before in [true, false] {
        let directory = tempfile::tempdir().unwrap();
        let mut group = Group::with_replicas(recovery::reopen_values(directory.path())).await;
        let spare = target(&group);
        let manifest = before.then(|| old_capture(&group, &spare));
        let image = cancel(
            &mut group,
            CancelAt::Ack,
            ClientRequestEnvelope::new("a", put(b"first")),
        )
        .await;
        let manifest = manifest.unwrap_or_else(|| old_capture(&group, &spare));
        let p = image.mutation.certificate();
        let owner = &group.fixture.owner;
        let delta_before = owner.journal.captured_deltas(&manifest, None, Some(p));
        assert_eq!(delta_before.is_ok(), before);
        let bytes = encoded_len(&image.mutation);
        assert_eq!(
            owner.journal.captured_accounting(),
            if before {
                (Some(p), bytes, 1)
            } else {
                (None, 0, 0)
            }
        );
        if let Ok(delta) = delta_before {
            assert_eq!(delta, (vec![image.mutation.clone()], bytes));
        }
        for _ in 0..2 {
            install_image(owner, None, &image.mutation);
            assert_eq!(owner.journal.captured_accounting(), (Some(p), bytes, 1));
        }
        let (cluster, unrelated) = recovery::detach(group);
        let mut group = Group::attach(
            cluster,
            p.partition,
            unrelated,
            recovery::reopen_values(directory.path()),
        );
        assert_eq!(
            group.fixture.owner.journal.captured_accounting(),
            (Some(p), bytes, 1)
        );
        let b = ClientRequestEnvelope::new("b", put(b"second"));
        assert_eq!(
            write(&mut group, b).await.unwrap().0,
            ClientResponse::Stored
        );
        let q = prefix(&group).unwrap();
        let second = last_apply(&group).mutation;
        let owner = &group.fixture.owner;
        assert_eq!(
            owner.journal.captured_accounting(),
            (Some(q), bytes + encoded_len(&second), 2)
        );
        assert_eq!(
            owner
                .journal
                .captured_deltas(&manifest, None, Some(p))
                .unwrap(),
            (vec![image.mutation.clone()], bytes)
        );
        assert_eq!(
            owner
                .journal
                .captured_deltas(&manifest, None, Some(q))
                .unwrap(),
            (
                vec![image.mutation, second.clone()],
                bytes + serde_json::to_vec(&second).unwrap().len()
            )
        );
    }
}

/// Each read of a move in turn gets no answer.
#[tokio::test(start_paused = true)]
async fn plan027_transfer_survives_a_lost_read_index() {
    // Read 0 starts the transfer, read 1 catches up, read 2 makes the final cut.
    for lost in 0..3 {
        let mut group = Group::new().await;
        assert_eq!(
            write(
                &mut group,
                ClientRequestEnvelope::new("seed", put(b"prior"))
            )
            .await
            .unwrap()
            .0,
            ClientResponse::Stored
        );
        group.cluster.tick_node(1);
        let required = prefix(&group);
        assert!(required.is_some());
        let owner = group.fixture.owner.clone();
        let spare = target(&group);
        let gate = InstallGate {
            raft: group.cluster.node(1),
            spare: replica(spare.clone(), owner.replication, scope),
            installed: Semaphore::new(0),
            resume: Semaphore::new(1),
            steps: Mutex::default(),
        };
        let (sink, mut controls) = record_requests();
        let raft = group.backend.raft.clone();
        let started = Instant::now();
        let mut repair = Box::pin(owner.repair_backup(
            &raft,
            &sink,
            &gate,
            group.fixture.partition,
            group.fixture.transport.replicas[0].local.clone(),
            spare,
        ));
        let mut reads = 0;
        let result = loop {
            tokio::select! {
                biased;
                result = &mut repair => break result,
                message = controls.recv() => {
                    let message = message.unwrap();
                    if message.decode().unwrap().get_msg_type() == MessageType::MsgReadIndex {
                        reads += 1;
                        if reads == lost + 1 {
                            continue;
                        }
                    }
                    group.cluster.drain_until_idle([message]);
                }
            }
        };
        let elapsed = started.elapsed();
        assert!(
            elapsed >= READ_ATTEMPT && elapsed < READ_ATTEMPT * 2,
            "{lost}: {elapsed:?}"
        );
        if lost == 0 {
            // The writer lane is released, so the owner keeps serving writes.
            assert!(result.is_err());
            assert_eq!(reads, 1);
            assert!(owner
                .lane(group.fixture.partition)
                .unwrap()
                .writer
                .try_acquire()
                .is_ok());
        } else {
            assert_eq!(result.unwrap().plan.required, required, "lost read {lost}");
            assert_eq!(reads, 4);
            assert!(gate
                .spare
                .journal
                .peek(group.fixture.partition)
                .unwrap()
                .covers(required));
        }
    }
}

const READ_ATTEMPT: Duration = Duration::from_millis(500);

/// The writer lane can be granted exactly at the transfer deadline.
#[tokio::test(start_paused = true)]
async fn plan027_transfer_issues_no_read_after_its_deadline() {
    use crate::imap_value_plane::repair_owner::read_attempt;
    let group = Group::new().await;
    let raft = group.backend.raft.clone();
    let (sink, mut controls) = record_requests();
    for (left, requests) in [(Duration::ZERO, 0), (Duration::from_millis(5), 1)] {
        let started = Instant::now();
        let error = read_attempt(&raft, &sink, started + left)
            .await
            .err()
            .unwrap();
        // An expired request would register in Raft without reaching the network.
        assert_eq!(
            error.to_string().contains("read deadline expired"),
            left.is_zero(),
            "{error}"
        );
        assert_eq!(started.elapsed(), left);
        let mut sent = 0;
        while controls.try_recv().is_ok() {
            sent += 1;
        }
        assert_eq!(sent, requests, "{left:?} left");
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum AfterInstall {
    /// The owner won the election but has not committed in its own term.
    UncommittedLeader,
    /// The owner sees no leader at all.
    NoLeader,
}

/// The live failure: the owner became the leader while the image was being
/// installed and asked for a read before its first commit. Raft drops such a
/// read without an answer, and the move waited for the whole drain budget.
#[tokio::test(start_paused = true)]
async fn plan027_transfer_recovers_from_an_election_after_install() {
    for case in [AfterInstall::UncommittedLeader, AfterInstall::NoLeader] {
        let mut group = Group::new().await;
        assert_eq!(
            write(
                &mut group,
                ClientRequestEnvelope::new("seed", put(b"prior"))
            )
            .await
            .unwrap()
            .0,
            ClientResponse::Stored
        );
        group.cluster.tick_node(1);
        let required = prefix(&group);
        let owner = group.fixture.owner.clone();
        let spare = target(&group);
        let replaced = group.fixture.transport.replicas[0].local.clone();
        let partition = group.fixture.partition;
        let gate = InstallGate {
            raft: group.cluster.node(1),
            spare: replica(spare.clone(), owner.replication, scope),
            installed: Semaphore::new(0),
            resume: Semaphore::new(0),
            steps: Mutex::default(),
        };
        let (sink, mut controls) = record_requests();
        let raft = group.backend.raft.clone();
        let mut repair = Box::pin(owner.repair_backup(
            &raft,
            &sink,
            &gate,
            partition,
            replaced.clone(),
            spare.clone(),
        ));
        let reached_install = async {
            tokio::select! {
                result = &mut repair => panic!("repair finished before Install: {result:?}"),
                permit = gate.installed.acquire() => permit.unwrap().forget(),
            }
        };
        drive(
            &mut group.cluster,
            &mut controls,
            std::pin::pin!(reached_install),
        )
        .await;

        let filters = group.cluster.filters();
        if case == AfterInstall::UncommittedLeader {
            filters.add_filter(
                hydracache_cluster_testkit::RaftPacketFilter::new()
                    .to(2)
                    .message_type(MessageType::MsgAppendResponse)
                    .action(hydracache_cluster_testkit::RaftFilterAction::Hold),
            );
        } else {
            filters.isolate(2, [1, 3]);
        }
        group.cluster.campaign(2);
        let leads = case == AfterInstall::UncommittedLeader;
        assert_eq!(raft.leader_id() == Some(2), leads);
        let started = Instant::now();
        gate.resume.add_permits(1);
        let mut held = leads;
        let result = loop {
            tokio::select! {
                biased;
                result = &mut repair => break result,
                message = controls.recv() => group.cluster.drain_until_idle([message.unwrap()]),
                () = tokio::time::sleep_until(started + READ_ATTEMPT / 2), if held => {
                    held = false;
                    let acks = filters.release_held();
                    assert!(!acks.is_empty());
                    filters.recover();
                    group.cluster.drain_until_idle(acks);
                }
            }
        };
        let elapsed = started.elapsed();
        drop(repair);
        if leads {
            assert!(
                elapsed >= READ_ATTEMPT && elapsed < READ_ATTEMPT * 2,
                "{elapsed:?}"
            );
            assert_eq!(result.unwrap().plan.required, required);
            continue;
        }
        // The bound holds even when every attempt is refused at once.
        assert!(result.is_err());
        let bound = Duration::from_secs(2);
        assert!(
            elapsed >= bound && elapsed <= bound + Duration::from_millis(1),
            "{elapsed:?}"
        );
        filters.recover();
        group.cluster.campaign(2);
        gate.resume.add_permits(1);
        let retry = owner.repair_backup(&raft, &sink, &gate, partition, replaced, spare);
        let retried = drive(&mut group.cluster, &mut controls, std::pin::pin!(retry))
            .await
            .unwrap();
        assert_eq!(retried.resumed_from, retried.chunks);
        assert_eq!(retried.plan.required, required);
    }
}

fn encoded_len(mutation: &Mutation) -> usize {
    serde_json::to_vec(mutation).unwrap().len()
}

fn install_image(replica: &ValueReplica, prior: Option<PartitionValuePrefix>, mutation: &Mutation) {
    let lane = replica.lane(mutation.record.partition).unwrap();
    let _writer = lane.writer.try_acquire().unwrap();
    let _storage = lane.storage.try_lock().unwrap();
    let InstallResult::Pending(pending) = replica
        .journal
        .install(prior, mutation.clone(), true)
        .unwrap()
    else {
        unreachable!()
    };
    pending.flush().unwrap();
}

fn captured_image(group: &Group, value: Vec<u8>) -> Mutation {
    let owner = &group.fixture.owner;
    let partition = group.fixture.partition;
    let view = group.backend.raft.partition_snapshot().unwrap();
    let prior = prefix(group);
    Mutation {
        owner: owner.local.clone(),
        backups: owner.placement(&view, partition).unwrap().backups,
        previous: prior.map_or([0; 32], |prefix| prefix.digest),
        key: owner.scope.locate(b"key".to_vec()).unwrap().1,
        identity: None,
        record: next_record(partition, view.epoch, prior, Some(value)).unwrap(),
        expires_not_before_ms: None,
        decision: None,
        outcome_only: false,
    }
}

fn certify_image(group: &mut Group, mutation: &Mutation) -> PartitionValuePrefix {
    let prefix = mutation.certificate();
    let leader = group.cluster.node(1);
    leader.propose_value_prefix(prefix).unwrap();
    group
        .cluster
        .drain_until_idle(leader.take_outbound_messages());
    group.cluster.tick_node(1);
    assert_eq!(self::prefix(group), Some(prefix));
    prefix
}

#[tokio::test(start_paused = true)]
async fn plan022_capture_budget_admits_p_only_and_discards_partial_batch() {
    for row_limit in [true, false] {
        let directory = tempfile::tempdir().unwrap();
        let mut group = Group::with_replicas(recovery::reopen_values(directory.path())).await;
        let manifest = old_capture(&group, &target(&group));
        let rows = if row_limit {
            MAX_DELTA_ROWS as usize - 1
        } else {
            31
        };
        let mut bytes = 0;
        for _ in 0..rows {
            let m = captured_image(&group, vec![0; if row_limit { 1 } else { 64 * 1024 }]);
            let prior = prefix(&group);
            for copy in [&group.fixture.owner, &group.fixture.transport.replicas[0]] {
                install_image(copy, prior, &m);
            }
            bytes += encoded_len(&m);
            certify_image(&mut group, &m);
        }
        let prior = prefix(&group);
        let m = if row_limit {
            captured_image(&group, vec![0])
        } else {
            // JSON encodes each additional zero as two bytes, including the comma.
            // A two-digit byte adds one more byte when the remaining budget is odd.
            let remaining = MAX_DELTA_BYTES - bytes;
            let base = encoded_len(&captured_image(&group, vec![0]));
            let size = remaining - base;
            let mut value = vec![0; 1 + size / 2];
            if size % 2 == 1 {
                value[0] = 10;
            }
            assert!(value.len() <= MAX_VALUE_BYTES);
            let m = captured_image(&group, value);
            assert_eq!(encoded_len(&m), remaining);
            m
        };
        let owner = &group.fixture.owner;
        // Model the older source capture whose last saved delta predates M.
        INSTALL_PRE_CAPTURE_IMAGE.sync_scope((), || install_image(owner, prior, &m));
        install_image(&group.fixture.transport.replicas[0], prior, &m);
        let p = certify_image(&mut group, &m);
        assert_eq!(
            group.fixture.owner.journal.captured_accounting(),
            (prior, bytes, rows)
        );
        let b =
            ClientRequestEnvelope::new("b", put_key(same_partition_key(&group), b"no room for Q"));
        assert_eq!(write(&mut group, b).await, Err(before_apply()));
        let assert_no_partial_batch = |group: &Group| {
            assert_eq!(prefix(group), Some(p));
            let owner = &group.fixture.owner;
            for copy in [owner, &group.fixture.transport.replicas[0]] {
                assert!(copy.journal.has_pending(&m).unwrap());
                assert!(!copy.journal.archived_for_test(p));
            }
            assert_eq!(owner.journal.captured_accounting(), (prior, bytes, rows));
            assert!(owner
                .journal
                .captured_deltas(&manifest, prior, Some(p))
                .is_err());
        };
        assert_no_partial_batch(&group);
        let (cluster, unrelated) = recovery::detach(group);
        let group = Group::attach(
            cluster,
            p.partition,
            unrelated,
            recovery::reopen_values(directory.path()),
        );
        assert_no_partial_batch(&group);
        let owner = &group.fixture.owner;
        owner
            .journal
            .capture_pending_delta(&manifest, Some(p), |_| true)
            .unwrap();
        let expected = (Some(p), bytes + encoded_len(&m), rows + 1);
        for _ in 0..2 {
            install_image(owner, prior, &m);
            assert_eq!(owner.journal.captured_accounting(), expected);
        }
        let (cluster, unrelated) = recovery::detach(group);
        let group = Group::attach(
            cluster,
            p.partition,
            unrelated,
            recovery::reopen_values(directory.path()),
        );
        assert_eq!(group.fixture.owner.journal.captured_accounting(), expected);
        eprintln!(
            "capture row_limit={row_limit} through P={} persisted bytes={} rows={}",
            p.version, expected.1, expected.2
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_reopened_old_capture_recovers_certified_pending() {
    for append_q in [false, true] {
        let directory = tempfile::tempdir().unwrap();
        let mut group = Group::with_replicas(recovery::reopen_values(directory.path())).await;
        let (p, packet, Some(a)) = hold_proposal(&mut group).await else {
            unreachable!()
        };
        let spare = target(&group);
        let manifest = old_capture(&group, &spare);
        assert!(group
            .fixture
            .owner
            .journal
            .captured_deltas(&manifest, None, Some(p))
            .is_err());
        group.cluster.drain_until_idle([packet]);
        group.cluster.tick_node(1);
        let (cluster, unrelated) = recovery::detach(group);
        let mut group = Group::attach(
            cluster,
            p.partition,
            unrelated,
            recovery::reopen_values(directory.path()),
        );
        assert_eq!(prefix(&group), Some(p));
        assert!(group
            .fixture
            .owner
            .journal
            .has_pending(&a.mutation)
            .unwrap());
        let owner = group.fixture.owner.clone();
        if append_q {
            let b = ClientRequestEnvelope::new("b", put(b"second"));
            assert_eq!(
                write(&mut group, b).await.unwrap().0,
                ClientResponse::Stored
            );
            group.cluster.tick_node(1);
            let q = prefix(&group).unwrap();
            let deltas = owner
                .journal
                .captured_deltas(&manifest, None, Some(q))
                .unwrap()
                .0;
            assert_eq!(deltas.len(), 2);
            assert_eq!(deltas[0], a.mutation);
            assert_eq!(deltas[1].certificate(), q);
        }
        let required = prefix(&group).unwrap();
        let gate = InstallGate {
            raft: group.cluster.node(1),
            spare: replica(spare.clone(), owner.replication, scope),
            installed: Semaphore::new(0),
            resume: Semaphore::new(1),
            steps: Mutex::default(),
        };
        let (sink, mut controls) = record_requests();
        let repair = owner.repair_backup(
            &group.backend.raft,
            &sink,
            &gate,
            p.partition,
            group.fixture.transport.replicas[0].local.clone(),
            spare,
        );
        let result = drive(&mut group.cluster, &mut controls, std::pin::pin!(repair))
            .await
            .unwrap();
        assert_eq!(result.plan.required, Some(required));
        assert_eq!(result.plan.snapshot_digest, manifest.plan.snapshot_digest);
        assert_eq!(result.deltas, required.version);
        let audit = |replica: &ValueReplica| {
            replica
                .journal
                .audit_image(required, |key| {
                    replica.scope.admits_storage_key(key, p.partition)
                })
                .unwrap()
        };
        let owner_image = audit(&owner);
        assert_eq!(owner_image, audit(&gate.spare));
        eprintln!("reopened capture append_q={append_q} P={p:?} final={required:?} deltas={} image={:02x?}",
            result.deltas, owner_image.0);
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_handoff_never_loses_certified_predecessor() {
    for certified in [false, true] {
        let mut group = Group::new().await;
        assert_eq!(
            write(
                &mut group,
                ClientRequestEnvelope::new("seed", put(b"prior"))
            )
            .await
            .unwrap()
            .0,
            ClientResponse::Stored
        );
        group.cluster.tick_node(1);
        let prior = prefix(&group).unwrap();
        let (p, packet, Some(a)) = hold_proposal(&mut group).await else {
            unreachable!()
        };
        if certified {
            group.cluster.drain_until_idle([packet.clone()]);
            group.cluster.tick_node(1);
        }
        let required = if certified { p } else { prior };
        let owner = group.fixture.owner.clone();
        let backup = group.fixture.transport.replicas[0].clone();
        let (sink, mut controls) = record_requests();
        let targets = [(p.partition, backup.local.clone())];
        let start = owner.start_primary_wave(&group.backend.raft, &sink, &targets);
        let wave = drive(&mut group.cluster, &mut controls, std::pin::pin!(start))
            .await
            .unwrap();
        group.cluster.tick_node(1);
        let transfer =
            owner.drive_primary_wave(&group.backend.raft, &sink, group.fixture.transport.as_ref());
        drive(&mut group.cluster, &mut controls, std::pin::pin!(transfer))
            .await
            .unwrap();
        group.cluster.tick_node(1);
        let after = group.backend.raft.partition_snapshot().unwrap();
        assert!(after.epoch > wave.id);
        assert_eq!(after.value_prefixes[&p.partition], required);
        let placement = backup.placement(&after, p.partition).unwrap();
        assert_eq!(placement.primary, backup.local);
        assert_eq!(placement.backups, vec![owner.local.clone()]);
        // The old follower packet may still reach the current Raft leader.
        group.cluster.drain_until_idle([packet]);
        group.cluster.tick_node(1);
        assert_eq!(prefix(&group), Some(required));
        assert!(group.fixture.transport.apply(a).await.is_err());
        let read = RaftOwnerReadBackend::new(
            group.cluster.node(3),
            sink,
            backup.clone(),
            backup.local.clone(),
            D2_PARTITION_COUNT,
            backup.replication,
        );
        let key = ClientRequest::Get {
            ns: parts().0,
            key: parts().1,
        };
        let get = read.read_at_proven(
            "tenant",
            &key,
            Instant::now() + WRITE_WAIT,
            Some(after.epoch),
        );
        assert_eq!(
            drive(&mut group.cluster, &mut controls, std::pin::pin!(get)).await,
            Ok((
                ClientResponse::Value {
                    value: Some(if certified {
                        b"first".to_vec()
                    } else {
                        b"prior".to_vec()
                    })
                },
                required.into()
            ))
        );
        eprintln!(
            "handoff certified={certified} old={:?} new={:?} required={required:?}",
            p.epoch, after.epoch
        );
    }
}
