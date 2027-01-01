use hydracache::{ClusterNodeId, PrimaryRebalanceCommand, PrimaryTransferTask};
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter};

use super::super::route_fixture::propose_wave;
use super::*;
use crate::imap_hc2_route::OwnerReply;
use crate::imap_value_repair::{bytes_digest, RepairManifest, RepairStep, CHUNK_BYTES};

#[path = "imap_put_confirmation_cost_tests.rs"]
mod costs;

#[derive(Clone, Copy, Debug)]
pub(super) enum Transition {
    Start,
    Cancel,
    Seed,
    Promote,
    Replace,
    Join,
    Leave,
    Generation,
}

fn view(cluster: &RuntimeRaftCluster) -> RaftPartitionSnapshot {
    cluster
        .node(cluster.leader_id().unwrap())
        .partition_snapshot()
        .unwrap()
}

fn applied(
    cluster: &mut RuntimeRaftCluster,
    propose: impl FnOnce(&RaftMetadataRuntime) -> CacheResult<()>,
) {
    let leader = cluster.leader_id().unwrap();
    let raft = cluster.node(leader);
    let before = view(cluster);
    propose(&raft).unwrap();
    cluster.drain_until_idle(raft.take_outbound_messages());
    cluster.tick_node(leader);
    for follower in 1..=3 {
        let current = cluster.node(follower).partition_snapshot().unwrap();
        assert_eq!(current.epoch.value(), before.epoch.value() + 1);
        assert_eq!(current.applied_index, before.applied_index + 1);
    }
}

fn outsider(current: &RaftPartitionSnapshot, roles: &PartitionPlacement) -> PartitionMember {
    let member = current
        .members
        .iter()
        .find(|member| {
            member.node_id != roles.primary.node
                && roles
                    .backups
                    .iter()
                    .all(|backup| backup.node != member.node_id)
        })
        .unwrap();
    PartitionMember {
        node: member.node_id.clone(),
        generation: member.generation,
    }
}

fn task(
    owner: &ValueReplica,
    current: &RaftPartitionSnapshot,
    partition: PartitionId,
    seed: bool,
) -> PrimaryTransferTask {
    let roles = owner.placement(current, partition).unwrap();
    let target = if seed {
        outsider(current, &roles)
    } else {
        roles.backups[0].clone()
    };
    PrimaryTransferTask {
        partition,
        source: roles.primary,
        target,
        recovery: false,
    }
}

fn open_wave(
    cluster: &mut RuntimeRaftCluster,
    owner: &ValueReplica,
    tasks: Vec<PrimaryTransferTask>,
) {
    let current = view(cluster);
    applied(cluster, |raft| {
        raft.propose_primary_rebalance(PrimaryRebalanceCommand::Start {
            id: ClusterEpoch::new(current.epoch.value() + 1),
            scope: owner.repair_scope(),
            sync_backups: owner.replication.sync_backups,
            tasks,
        })
    });
}

fn open_for(
    cluster: &mut RuntimeRaftCluster,
    owner: &ValueReplica,
    partition: PartitionId,
    seed: bool,
) {
    let task = task(owner, &view(cluster), partition, seed);
    open_wave(cluster, owner, vec![task]);
}

pub(super) async fn membership(
    cluster: &mut RuntimeRaftCluster,
    node: &ClusterNodeId,
    generation: u64,
    leave: bool,
) {
    let leader = cluster.leader_id().unwrap();
    let raft = cluster.node(3);
    let operation = async {
        let generation = ClusterGeneration::new(generation);
        if leave {
            raft.leave(node, generation).await.map(|_| ())
        } else {
            raft.join_member(ClusterCandidate::member(node.as_str()).generation(generation))
                .await
                .map(|_| ())
        }
    };
    let mut operation = std::pin::pin!(operation);
    assert!(futures_util::poll!(operation.as_mut()).is_pending());
    cluster.drain_until_idle(raft.take_outbound_messages());
    cluster.tick_node(leader);
    operation.await.unwrap();
}

impl Transition {
    fn prepare(self, cluster: &mut RuntimeRaftCluster, owner: &ValueReplica, q: PartitionId) {
        if matches!(self, Self::Cancel | Self::Seed | Self::Promote) {
            open_for(cluster, owner, q, matches!(self, Self::Seed));
        }
    }

    pub(super) async fn apply(
        self,
        cluster: &mut RuntimeRaftCluster,
        owner: &ValueReplica,
        p: PartitionId,
        q: PartitionId,
    ) {
        let current = view(cluster);
        let next = ClusterEpoch::new(current.epoch.value() + 1);
        let roles = owner.placement(&current, q).unwrap();
        let required = current.value_prefixes.get(&q).copied();
        let wave = current
            .primary_rebalance
            .as_ref()
            .and_then(|wave| wave.head().map(|head| (wave.id, head)));
        match self {
            Self::Start => open_for(cluster, owner, q, false),
            Self::Cancel => applied(cluster, |raft| {
                raft.propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                    id: wave.unwrap().0,
                    at_epoch: current.epoch,
                })
            }),
            Self::Seed | Self::Replace => {
                let target = if matches!(self, Self::Seed) {
                    wave.unwrap().1.target.clone()
                } else {
                    outsider(&current, &roles)
                };
                applied(cluster, |raft| {
                    raft.propose_value_repair(PartitionReplicaRepair {
                        partition: q,
                        old_epoch: current.epoch,
                        new_epoch: next,
                        owner: roles.primary,
                        replaced: roles.backups[0].clone(),
                        target,
                        required,
                        snapshot_digest: [5; 32],
                        prior_backups: (!current.value_promotions.contains_key(&q))
                            .then_some(roles.backups),
                        wave: wave.map(|(id, _)| id),
                    })
                });
            }
            Self::Promote => applied(cluster, |raft| {
                raft.propose_value_promotion(hydracache::PartitionPromotion {
                    partition: q,
                    old_epoch: current.epoch,
                    new_epoch: next,
                    old_owner: roles.primary.clone(),
                    new_owner: roles.backups[0].clone(),
                    backups: vec![roles.primary],
                    required,
                    wave: wave.map(|(id, _)| id),
                })
            }),
            Self::Join => membership(cluster, &ClusterNodeId::new("new-member"), 1, false).await,
            Self::Leave | Self::Generation => {
                let other = outsider(&current, &owner.placement(&current, p).unwrap());
                let leave = matches!(self, Self::Leave);
                membership(
                    cluster,
                    &other.node,
                    other.generation.value() + u64::from(!leave),
                    leave,
                )
                .await;
            }
        }
        assert_eq!(view(cluster).epoch, next, "{self:?}");
    }
}

async fn pause_at_proposal<F>(
    cluster: &mut RuntimeRaftCluster,
    messages: &mut tokio::sync::mpsc::UnboundedReceiver<RaftWireMessage>,
    mut operation: Pin<&mut F>,
    mut proposal: oneshot::Receiver<PartitionValuePrefix>,
) -> PartitionValuePrefix
where
    F: Future,
    F::Output: std::fmt::Debug,
{
    drive(
        cluster,
        messages,
        std::pin::pin!(async {
            tokio::select! {
                outcome = &mut operation => panic!("completed before proposal: {outcome:?}"),
                prefix = &mut proposal => prefix.unwrap(),
            }
        }),
    )
    .await
}

fn commit(cluster: &mut RuntimeRaftCluster, raft: &RaftMetadataRuntime) {
    cluster.drain_until_idle(raft.take_outbound_messages());
    cluster.tick_node(cluster.leader_id().unwrap());
}

#[tokio::test(start_paused = true)]
async fn plan020_multiple_disjoint_transitions() {
    for poll_between in [false, true] {
        let mut group = Group::new().await;
        let mut probes = poll_between.then(|| super::proof::track_probes(&mut group));
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = group;
        let (proposal, release) = fixture.owner.pause_put_reply();
        let input = ClientRequestEnvelope::new("many-transitions", put(b"first"));
        let deadline = Instant::now() + WRITE_WAIT;
        let mut op =
            std::pin::pin!(backend.write_at_proven("tenant", &input, 1024, deadline, None));
        let prefix = pause_at_proposal(&mut cluster, &mut messages, op.as_mut(), proposal).await;
        commit(&mut cluster, &backend.raft);
        let before = view(&cluster);
        let roles = fixture.owner.placement(&before, prefix.partition).unwrap();
        open_for(&mut cluster, &fixture.owner, unrelated, true);
        let order = [
            Transition::Seed,
            Transition::Promote,
            Transition::Replace,
            Transition::Leave,
        ];
        if let Some(probes) = &mut probes {
            release.send(()).unwrap();
            let backup = &fixture.transport.replicas[0];
            for transition in order {
                let epoch = view(&cluster).epoch;
                let probe =
                    super::proof::next_probe(op.as_mut(), probes, backup, prefix, epoch).await;
                transition
                    .apply(&mut cluster, &fixture.owner, prefix.partition, unrelated)
                    .await;
                probe.answer.send(super::proof::ProbeAnswer::Exact).unwrap();
                assert!(futures_util::poll!(op.as_mut()).is_pending());
                assert!(messages.try_recv().is_err());
                tokio::time::advance(Duration::from_millis(5)).await;
            }
            let probe =
                super::proof::next_probe(op.as_mut(), probes, backup, prefix, view(&cluster).epoch)
                    .await;
            probe.answer.send(super::proof::ProbeAnswer::Exact).unwrap();
        } else {
            for transition in order {
                transition
                    .apply(&mut cluster, &fixture.owner, prefix.partition, unrelated)
                    .await;
            }
            release.send(()).unwrap();
        }
        let after = view(&cluster);
        assert_eq!(after.epoch.value(), prefix.epoch.value() + 5);
        assert_eq!(after.value_prefixes[&prefix.partition], prefix);
        let new_roles = fixture.owner.placement(&after, prefix.partition).unwrap();
        assert_eq!(
            (new_roles.primary, new_roles.backups),
            (roles.primary, roles.backups)
        );
        assert_eq!(
            drive(&mut cluster, &mut messages, op.as_mut()).await,
            Ok((ClientResponse::Stored, Some(prefix.into())))
        );
        assert_effect(&cluster, &fixture, prefix, &[b"first"]);
        assert_read(
            &mut cluster,
            &backend,
            &mut messages,
            Some(prefix),
            Some(b"first"),
        )
        .await;
        eprintln!(
            "transitions=5 poll_between={poll_between} P={prefix:?} F={:?}",
            after.epoch
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan020_joint_commit_preserves_effect_order() {
    for put_first in [true, false] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let seed = ClientRequestEnvelope::new("seed", put(b"seed"));
        let put = backend.write_at_proven("tenant", &seed, 1024, Instant::now() + WRITE_WAIT, None);
        drive(&mut cluster, &mut messages, std::pin::pin!(put))
            .await
            .unwrap();
        cluster.tick_node(1);
        let before = view(&cluster);
        let prior = before.value_prefixes[&fixture.partition];
        let (proposal, release) = fixture.owner.pause_put_reply();
        let input = ClientRequestEnvelope::new("joint", super::put(b"next"));
        let mut op = std::pin::pin!(backend.write_at_proven(
            "tenant",
            &input,
            1024,
            Instant::now() + WRITE_WAIT,
            None
        ));
        let prefix = pause_at_proposal(&mut cluster, &mut messages, op.as_mut(), proposal).await;
        let outbound = backend.raft.take_outbound_messages();
        let filters = cluster.filters();
        filters.add_filter(
            RaftPacketFilter::new()
                .to(1)
                .message_type(MessageType::MsgAppendResponse)
                .action(RaftFilterAction::Hold),
        );
        let epoch = if put_first {
            cluster.drain_until_idle(outbound);
            propose_wave(&mut cluster, &fixture.owner, unrelated)
        } else {
            let epoch = propose_wave(&mut cluster, &fixture.owner, unrelated);
            cluster.drain_until_idle(outbound);
            epoch
        };
        assert_eq!(view(&cluster).value_prefixes[&fixture.partition], prior);
        let covering = filters
            .release_held()
            .into_iter()
            .find(|packet| {
                let wire = packet.decode().unwrap();
                wire.from == 2 && !wire.reject && wire.index == before.applied_index + 2
            })
            .expect("one acknowledgement covers P and Start");
        filters.recover();
        cluster.drain_until_idle([covering]);
        cluster.tick_node(1);
        let expected = if put_first { prefix } else { prior };
        for voter in 1..=3 {
            let current = cluster.node(voter).partition_snapshot().unwrap();
            assert_eq!(current.applied_index, before.applied_index + 2);
            assert_eq!(current.epoch, epoch);
            assert_eq!(current.value_prefixes[&fixture.partition], expected);
        }
        release.send(()).unwrap();
        let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
        let certified = view(&cluster).value_prefixes[&fixture.partition];
        assert_eq!(reply, Ok((ClientResponse::Stored, Some(certified.into()))));
        assert_eq!(certified.version, prefix.version);
        assert_eq!(certified.previous, prior.digest);
        assert_eq!(
            certified.epoch,
            if put_first { prefix.epoch } else { epoch }
        );
        assert_eq!(fixture.owner.owner_applies(), if put_first { 2 } else { 3 });
        assert_single_prefix_proposal(&cluster, certified);
        let hash = fixture
            .owner
            .assert_put_history(certified, &[b"seed", b"next"]);
        for replica in &fixture.transport.replicas {
            assert_eq!(replica.replica_applies(), if put_first { 2 } else { 3 });
            assert_eq!(
                replica.assert_put_history(certified, &[b"seed", b"next"]),
                hash
            );
        }
        assert_read(
            &mut cluster,
            &backend,
            &mut messages,
            Some(certified),
            Some(b"next"),
        )
        .await;
        eprintln!(
            "joint put_first={put_first} indices={}..={} P={prefix:?} certified={expected:?}",
            before.applied_index + 1,
            before.applied_index + 2
        );
    }
}

#[derive(Clone, Copy, Debug)]
enum OwnChange {
    ActiveBeforeRoute,
    StartThenCancel,
    PromoteReturn,
    LeaveReturn,
    Generation,
    Successor,
}

async fn seed_put(
    backend: &ValueBackend<hydracache_cluster_raft::InMemoryRaftLogStore>,
    cluster: &mut RuntimeRaftCluster,
    messages: &mut tokio::sync::mpsc::UnboundedReceiver<RaftWireMessage>,
) -> PartitionValuePrefix {
    let input = ClientRequestEnvelope::new("seed", put(b"seed"));
    let op = backend.write_at_proven("tenant", &input, 1024, Instant::now() + WRITE_WAIT, None);
    assert_eq!(
        drive(cluster, messages, std::pin::pin!(op))
            .await
            .unwrap()
            .0,
        ClientResponse::Stored
    );
    cluster.tick_node(cluster.leader_id().unwrap());
    let cut = view(cluster);
    let partition = scope().locate(b"key".to_vec()).unwrap().0;
    cut.value_prefixes[&partition]
}

#[tokio::test(start_paused = true)]
async fn plan020_own_transition_or_aba_refuses() {
    for change in [
        OwnChange::ActiveBeforeRoute,
        OwnChange::StartThenCancel,
        OwnChange::PromoteReturn,
        OwnChange::LeaveReturn,
        OwnChange::Generation,
        OwnChange::Successor,
    ] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let prior = seed_put(&backend, &mut cluster, &mut messages).await;
        let p = prior.partition;
        let open_tail = |cluster: &mut RuntimeRaftCluster| {
            let current = view(cluster);
            let tasks =
                [unrelated, p].map(|partition| task(&fixture.owner, &current, partition, false));
            open_wave(cluster, &fixture.owner, tasks.to_vec());
            assert_eq!(
                view(cluster).primary_rebalance.unwrap().tasks[1].partition,
                p
            );
        };
        if matches!(change, OwnChange::ActiveBeforeRoute) {
            open_tail(&mut cluster);
        }
        let (proposal, release) = fixture.owner.pause_put_reply();
        let input = ClientRequestEnvelope::new("own-transition", put(b"two"));
        let deadline = Instant::now() + WRITE_WAIT;
        let mut op =
            std::pin::pin!(backend.write_at_proven("tenant", &input, 1024, deadline, None));
        let prefix = pause_at_proposal(&mut cluster, &mut messages, op.as_mut(), proposal).await;
        commit(&mut cluster, &backend.raft);
        let before = view(&cluster);
        let roles = fixture.owner.placement(&before, p).unwrap();
        match change {
            OwnChange::ActiveBeforeRoute | OwnChange::StartThenCancel => {
                if matches!(change, OwnChange::StartThenCancel) {
                    open_tail(&mut cluster);
                }
                Transition::Cancel
                    .apply(&mut cluster, &fixture.owner, p, unrelated)
                    .await;
                Transition::Start
                    .apply(&mut cluster, &fixture.owner, p, unrelated)
                    .await;
            }
            OwnChange::PromoteReturn => {
                Transition::Promote
                    .apply(&mut cluster, &fixture.owner, p, p)
                    .await;
                Transition::Promote
                    .apply(&mut cluster, &fixture.owner, p, p)
                    .await;
            }
            OwnChange::LeaveReturn => {
                let slot = &roles.backups[0];
                membership(&mut cluster, &slot.node, slot.generation.value(), true).await;
                membership(&mut cluster, &slot.node, slot.generation.value() + 1, false).await;
            }
            OwnChange::Generation => {
                membership(
                    &mut cluster,
                    &roles.backups[0].node,
                    roles.backups[0].generation.value() + 1,
                    false,
                )
                .await;
            }
            OwnChange::Successor => {
                let mut next = fixture
                    .transport
                    .last
                    .lock()
                    .unwrap()
                    .clone()
                    .unwrap()
                    .mutation;
                next.record =
                    next_record(p, prefix.epoch, Some(prefix), Some(b"three".to_vec())).unwrap();
                next.previous = prefix.digest;
                for copy in [&fixture.owner, &fixture.transport.replicas[0]] {
                    assert_eq!(
                        copy.journal
                            .apply(Some(prefix), next.clone(), true)
                            .unwrap(),
                        ApplyResult::Flushed
                    );
                }
                let next = next.certificate();
                let primary = cluster.node(1);
                primary.propose_value_prefix(next).unwrap();
                commit(&mut cluster, &primary);
                assert_eq!(view(&cluster).value_prefixes[&p], next);
                Transition::Start
                    .apply(&mut cluster, &fixture.owner, p, unrelated)
                    .await;
            }
        }
        let after = view(&cluster);
        assert!(after.epoch > prefix.epoch);
        if matches!(
            change,
            OwnChange::ActiveBeforeRoute | OwnChange::StartThenCancel | OwnChange::PromoteReturn
        ) {
            let restored = fixture.owner.placement(&after, p).unwrap();
            assert_eq!(
                (restored.primary, restored.backups),
                (roles.primary, roles.backups)
            );
        }
        release.send(()).unwrap();
        assert_eq!(
            drive(&mut cluster, &mut messages, op.as_mut()).await,
            Err(ambiguous()),
            "{change:?}"
        );
        assert!(Instant::now() < deadline);
        let stored = after.value_prefixes[&p];
        let values: &[&[u8]] = if matches!(change, OwnChange::Successor) {
            assert_eq!(stored.previous, prefix.digest);
            &[b"seed", b"two", b"three"]
        } else {
            assert_eq!(stored, prefix);
            &[b"seed", b"two"]
        };
        assert_eq!(
            fixture.owner.assert_put_history(stored, values),
            fixture.transport.replicas[0].assert_put_history(stored, values)
        );
        assert_single_prefix_proposal(&cluster, prefix);
        if !matches!(change, OwnChange::Generation | OwnChange::LeaveReturn) {
            assert_read(
                &mut cluster,
                &backend,
                &mut messages,
                Some(stored),
                values.last().copied(),
            )
            .await;
        }
        eprintln!("own change={change:?} refused P={prefix:?} stored={stored:?}");
    }
    reversed_backup_order().await;
}

async fn reversed_backup_order() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::with_backup_count(2, |member, replication| replica(member, replication, scope))
        .await;
    let (proposal, release) = fixture.owner.pause_put_reply();
    let input = ClientRequestEnvelope::new("reversed-backups", put(b"first"));
    let mut op = std::pin::pin!(backend.write_at_proven(
        "tenant",
        &input,
        1024,
        Instant::now() + WRITE_WAIT,
        None
    ));
    let prefix = pause_at_proposal(&mut cluster, &mut messages, op.as_mut(), proposal).await;
    commit(&mut cluster, &backend.raft);
    let concrete = view(&cluster);
    let placement = fixture
        .owner
        .placement(&concrete, prefix.partition)
        .unwrap();
    let [first, second]: [_; 2] = placement.backups.try_into().unwrap();
    let transition = |cluster: &mut RuntimeRaftCluster, old_owner, new_owner, backups| {
        let epoch = view(cluster).epoch;
        applied(cluster, |raft| {
            raft.propose_value_promotion(hydracache::PartitionPromotion {
                partition: prefix.partition,
                old_epoch: epoch,
                new_epoch: ClusterEpoch::new(epoch.value() + 1),
                old_owner,
                new_owner,
                backups,
                required: Some(prefix),
                wave: None,
            })
        });
    };
    transition(
        &mut cluster,
        placement.primary.clone(),
        first.clone(),
        vec![placement.primary.clone(), second.clone()],
    );
    transition(
        &mut cluster,
        first.clone(),
        placement.primary.clone(),
        vec![second.clone(), first.clone()],
    );
    let after = view(&cluster);
    let roles = fixture.owner.placement(&after, prefix.partition).unwrap();
    assert_eq!(roles.primary, placement.primary);
    assert_eq!(roles.backups, [second, first]);
    assert_eq!(after.value_prefixes[&prefix.partition], prefix);
    release.send(()).unwrap();
    assert_eq!(
        drive(&mut cluster, &mut messages, op.as_mut()).await,
        Err(ambiguous())
    );
    assert_effect(&cluster, &fixture, prefix, &[b"first"]);
    assert_read(
        &mut cluster,
        &backend,
        &mut messages,
        Some(prefix),
        Some(b"first"),
    )
    .await;
}

fn replacement(
    owner: &ValueReplica,
    current: &RaftPartitionSnapshot,
    p: PartitionId,
) -> PartitionReplicaRepair {
    let placement = owner.placement(current, p).unwrap();
    PartitionReplicaRepair {
        partition: p,
        old_epoch: current.epoch,
        new_epoch: ClusterEpoch::new(current.epoch.value() + 1),
        owner: placement.primary.clone(),
        replaced: placement.backups[0].clone(),
        target: outsider(current, &placement),
        required: current.value_prefixes.get(&p).copied(),
        snapshot_digest: [0; 32],
        prior_backups: Some(placement.backups),
        wave: None,
    }
}

#[tokio::test(start_paused = true)]
async fn plan020_capture_without_replace_preserves_confirmation() {
    for replace in [false, true] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let prior = seed_put(&backend, &mut cluster, &mut messages).await;
        let p = prior.partition;
        let owner = &fixture.owner;
        let capture = (!replace).then(|| {
            let lane = owner.lane(p).unwrap();
            let _writer = lane.writer.try_acquire().unwrap();
            let _storage = lane.storage.try_lock().unwrap();
            owner
                .journal
                .capture_source_image(
                    replacement(owner, &view(&cluster), p),
                    owner.repair_scope(),
                    |key| owner.scope.admits_storage_key(key, p),
                )
                .unwrap()
        });
        let (proposal, release) = owner.pause_put_reply();
        let input = ClientRequestEnvelope::new("during-capture", put(b"two"));
        let mut op = std::pin::pin!(backend.write_at_proven(
            "tenant",
            &input,
            1024,
            Instant::now() + WRITE_WAIT,
            None
        ));
        let prefix = pause_at_proposal(&mut cluster, &mut messages, op.as_mut(), proposal).await;
        commit(&mut cluster, &backend.raft);
        if let Some(capture) = capture {
            let (deltas, bytes) = owner
                .journal
                .captured_deltas(&capture, Some(prior), Some(prefix))
                .unwrap();
            assert_eq!(deltas.len(), 1);
            assert_eq!(deltas[0].certificate(), prefix);
            assert!(bytes > 0);
            Transition::Start
                .apply(&mut cluster, owner, p, unrelated)
                .await;
        } else {
            let mut plan = replacement(owner, &view(&cluster), p);
            let image = owner.journal.export_image(p, Some(prefix)).unwrap();
            plan.snapshot_digest = bytes_digest(&image);
            let target = replica(plan.target.clone(), owner.replication, scope);
            let manifest = RepairManifest {
                plan,
                scope: owner.repair_scope(),
                image_len: image.len(),
            };
            let raft = cluster.node(1);
            let send = |step| {
                target
                    .receive_repair(
                        &raft,
                        owner.local.node.as_str(),
                        prefix.epoch.value(),
                        RepairRequest {
                            manifest: manifest.clone(),
                            step,
                        },
                    )
                    .unwrap()
            };
            assert_eq!(send(RepairStep::Status).next, 0);
            for (index, bytes) in image.chunks(CHUNK_BYTES).enumerate() {
                assert_eq!(
                    send(RepairStep::Chunk {
                        index: index as u32,
                        digest: bytes_digest(bytes),
                        bytes: bytes.to_vec(),
                    })
                    .next,
                    index as u32 + 1
                );
            }
            assert!(send(RepairStep::Install).installed);
            assert!(target.journal.view(p).unwrap().covers(Some(prefix)));
            applied(&mut cluster, |raft| {
                raft.propose_value_repair(manifest.plan)
            });
        }
        release.send(()).unwrap();
        let expected = if replace {
            Err(ambiguous())
        } else {
            Ok((ClientResponse::Stored, Some(prefix.into())))
        };
        assert_eq!(
            drive(&mut cluster, &mut messages, op.as_mut()).await,
            expected
        );
        assert_eq!(view(&cluster).value_prefixes[&p], prefix);
        assert_effect(&cluster, &fixture, prefix, &[b"seed", b"two"]);
        assert_read(
            &mut cluster,
            &backend,
            &mut messages,
            Some(prefix),
            Some(b"two"),
        )
        .await;
    }
}

pub(super) struct ForwardTo {
    owner: Arc<RoutedValueBackend<hydracache_cluster_raft::InMemoryRaftLogStore>>,
    source: PartitionMember,
    pub(super) calls: AtomicU64,
}

#[async_trait::async_trait]
impl ReplicaTransport for ForwardTo {
    async fn apply(&self, _: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        panic!("only the receiver installs")
    }

    async fn probe(&self, _: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        panic!("only the receiver probes")
    }

    async fn call_owner(
        &self,
        call: &OwnerCall,
        _deadline: Option<tokio::time::Instant>,
    ) -> Result<OwnerReply, OwnerCallError> {
        self.calls.fetch_add(1, Ordering::Relaxed);
        let call = serde_json::from_slice::<OwnerCall>(&serde_json::to_vec(call).unwrap()).unwrap();
        Ok(self
            .owner
            .receive(self.source.node.as_str(), call.epoch.value(), call)
            .await)
    }
}

pub(super) fn forwarder(
    raft: Arc<RaftMetadataRuntime>,
    backup: Arc<ValueReplica>,
    owner: Arc<RoutedValueBackend<hydracache_cluster_raft::InMemoryRaftLogStore>>,
) -> (
    Arc<RoutedValueBackend<hydracache_cluster_raft::InMemoryRaftLogStore>>,
    Arc<ForwardTo>,
) {
    let link = Arc::new(ForwardTo {
        owner,
        source: backup.local.clone(),
        calls: AtomicU64::new(0),
    });
    let raft_transport = Arc::new(InMemoryRaftMessageSink::default());
    let read = RaftOwnerReadBackend::new(
        raft.clone(),
        raft_transport.clone(),
        backup.clone(),
        backup.local.clone(),
        D2_PARTITION_COUNT,
        backup.replication,
    );
    let backend = Arc::new(ValueBackend {
        raft,
        raft_transport,
        value_transport: Some(link.clone()),
        replica: backup,
        read,
    });
    (
        Arc::new(RoutedValueBackend::new(backend, deadline_profile(), 1024)),
        link,
    )
}

pub(super) async fn assert_read(
    cluster: &mut RuntimeRaftCluster,
    backend: &ValueBackend<hydracache_cluster_raft::InMemoryRaftLogStore>,
    messages: &mut tokio::sync::mpsc::UnboundedReceiver<RaftWireMessage>,
    prefix: Option<PartitionValuePrefix>,
    value: Option<&[u8]>,
) {
    let (ns, key) = parts();
    let request = ClientRequest::Get { ns, key };
    let read = backend
        .read
        .read_at_proven("tenant", &request, Instant::now() + WRITE_WAIT, None);
    let (response, applied) = drive(cluster, messages, std::pin::pin!(read))
        .await
        .unwrap();
    assert_eq!(
        response,
        ClientResponse::Value {
            value: value.map(<[u8]>::to_vec)
        }
    );
    assert_eq!(applied.version, prefix.map_or(0, |p| p.version));
    if let Some(prefix) = prefix {
        assert_eq!(applied, prefix.into());
    }
}

fn assert_effect(
    cluster: &RuntimeRaftCluster,
    fixture: &Fixture,
    prefix: PartitionValuePrefix,
    expected: &[&[u8]],
) {
    let hash = fixture.owner.assert_put_history(prefix, expected);
    assert_eq!(fixture.owner.owner_applies(), prefix.version);
    for replica in &fixture.transport.replicas {
        assert_eq!(replica.replica_applies(), prefix.version);
        assert_eq!(replica.assert_put_history(prefix, expected), hash);
    }
    assert_single_prefix_proposal(cluster, prefix);
}

#[tokio::test(start_paused = true)]
async fn plan020_disjoint_transitions_confirm_exact_put_on_both_routes() {
    for leader in [false, true] {
        for forwarded in [false, true] {
            for seeded in [false, true] {
                for transition in [
                    Transition::Start,
                    Transition::Cancel,
                    Transition::Seed,
                    Transition::Promote,
                    Transition::Replace,
                    Transition::Join,
                    Transition::Leave,
                    Transition::Generation,
                ] {
                    disjoint_transition(leader, forwarded, seeded, transition).await;
                }
            }
        }
    }
}

async fn disjoint_transition(leader: bool, forwarded: bool, seeded: bool, transition: Transition) {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    if leader {
        cluster.request_leadership_transfer(1, 2).unwrap();
        cluster.tick_node(2);
    }
    let p = fixture.partition;
    if seeded {
        let seed = ClientRequestEnvelope::new("seed", put(b"seed"));
        let request =
            backend.write_at_proven("tenant", &seed, 1024, Instant::now() + WRITE_WAIT, None);
        assert_eq!(
            drive(&mut cluster, &mut messages, std::pin::pin!(request))
                .await
                .unwrap()
                .0,
            ClientResponse::Stored
        );
        cluster.tick_node(cluster.leader_id().unwrap());
    }
    transition.prepare(&mut cluster, &fixture.owner, unrelated);
    let before = view(&cluster);
    let placement = fixture.owner.placement(&before, p).unwrap();
    let backend = Arc::new(backend);
    let profile = deadline_profile();
    let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
    let routed = Arc::new(RoutedValueBackend::new(backend.clone(), profile, 1024));
    let (routed, bridge) = if forwarded {
        let (routed, bridge) = forwarder(
            cluster.node(3),
            fixture.transport.replicas[0].clone(),
            routed,
        );
        (routed, Some(bridge))
    } else {
        (routed, None)
    };
    let dispatcher = ClientSurfaceDispatcher::from_backend(Default::default(), routed).unwrap();
    let (mut proposed, release) = fixture.owner.pause_put_reply();
    let deadline = Instant::now() + WRITE_WAIT;
    let input = ClientRequestEnvelope::new("confirm", put(b"next"));
    let mut op = std::pin::pin!(dispatcher.dispatch_verified_request_with_deadline(
        &identity,
        input,
        Some(deadline)
    ));
    let prefix = drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = &mut op => panic!("completed before proposal: {:?}", reply.result),
                prefix = &mut proposed => prefix.unwrap(),
            }
        }),
    )
    .await;
    cluster.drain_until_idle(backend.raft.take_outbound_messages());
    cluster.tick_node(cluster.leader_id().unwrap());
    assert_eq!(view(&cluster).value_prefixes[&p], prefix);
    transition
        .apply(&mut cluster, &fixture.owner, p, unrelated)
        .await;
    let after = view(&cluster);
    let new_place = fixture.owner.placement(&after, p).unwrap();
    assert_eq!(
        (new_place.primary, new_place.backups),
        (placement.primary, placement.backups)
    );
    let prior = before.value_prefixes.get(&p).copied();
    assert_eq!(prefix.previous, prior.map_or([0; 32], |prior| prior.digest));
    assert_eq!(prefix.epoch, before.epoch);
    assert_eq!(prefix.version, 1 + u64::from(seeded));
    let remaining_before = deadline - Instant::now();
    let wall_before = std::time::Instant::now();
    release.send(()).unwrap();
    let reply = drive(&mut cluster, &mut messages, op.as_mut()).await.result;
    assert_eq!(
        reply,
        Ok(ClientResponse::Stored),
        "{transition:?} leader={leader} forwarded={forwarded} seeded={seeded}"
    );
    assert!(Instant::now() < deadline);
    if let Some(bridge) = bridge {
        assert_eq!(bridge.calls.load(Ordering::Relaxed), 1);
    }
    let expected: &[&[u8]] = if seeded {
        &[b"seed", b"next"]
    } else {
        &[b"next"]
    };
    assert_effect(&cluster, &fixture, prefix, expected);
    assert_read(
        &mut cluster,
        &backend,
        &mut messages,
        Some(prefix),
        Some(b"next"),
    )
    .await;
    eprintln!(
        "{transition:?} leader={leader} forwarded={forwarded} E={:?} F={:?} version={} remaining_before={remaining_before:?} confirm_wall={:?}",
        prefix.epoch, after.epoch, prefix.version, wall_before.elapsed()
    );
}
