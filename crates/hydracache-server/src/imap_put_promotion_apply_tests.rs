//! Compare a held handoff against the same handoff prepared after a Raft change.

use super::*;
use hydracache::PartitionReplicaRepair;
use hydracache_cluster_raft::RaftCommandStatus;
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter};
use raft::eraftpb::EntryType;

const CALLER: u64 = 2;
const INITIAL_LEADER: u64 = 1;
const THIRD: u64 = 3;
const ALL: &[u64] = &[1, 2, 3];
const RETAINED: &[u64] = &[1, 2];
const INITIAL: &[u8] = b"before-handoff";
const UPDATED: &[u8] = b"newer-prefix";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Change {
    RemoveVoter,
    RestoreVoters,
    Term,
    SourceGeneration,
    TargetGeneration,
    Cancel,
    Prefix,
    IndependentRepair,
}

struct TargetProbe<'a> {
    target: &'a ValueReplica,
    source: &'a PartitionMember,
    raft: Arc<RaftMetadataRuntime>,
    proved: Mutex<Vec<ReplicaPrefix>>,
}

#[async_trait::async_trait]
impl ReplicaTransport for TargetProbe<'_> {
    async fn apply(&self, _: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        panic!("handoff uses the existing synchronous backup")
    }

    async fn probe(&self, request: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        let snapshot = self.raft.partition_snapshot().unwrap();
        let proof = self.target.prove_replica(
            &snapshot,
            self.source.node.as_str(),
            request.epoch.value(),
            request,
        )?;
        self.proved.lock().unwrap().push(proof.clone());
        Ok(proof)
    }
}

pub(super) fn assert_copies(fixture: &Fixture, prefix: PartitionValuePrefix, bytes: &[u8]) {
    let (namespace, key) = parts();
    let (_, key) = fixture
        .owner
        .scope
        .route_key("tenant", &namespace, &key)
        .unwrap();
    for replica in [&fixture.owner, &fixture.transport.replicas[0]] {
        let meta = replica.journal.load(prefix.partition).unwrap();
        assert!(meta.covers(Some(prefix)));
        let record = replica
            .journal
            .read_entry(prefix.partition, &key, &meta, Some(prefix))
            .unwrap()
            .unwrap();
        assert_eq!(record.record.version, prefix.version);
        assert_eq!(record.value(), Some(bytes));
    }
}

fn start(group: &mut Group) -> PrimaryRebalanceWave {
    let leader = group.cluster.node(INITIAL_LEADER);
    let before = leader.partition_snapshot().unwrap();
    let task = PrimaryTransferTask {
        partition: group.fixture.partition,
        source: group.fixture.owner.local.clone(),
        target: group.fixture.transport.replicas[0].local.clone(),
        recovery: false,
    };
    let wave = PrimaryRebalanceWave {
        id: ClusterEpoch::new(before.epoch.value() + 1),
        scope: group.fixture.owner.repair_scope(),
        sync_backups: 1,
        tasks: vec![task],
        completed: 0,
        cancelled: false,
    };
    leader
        .propose_primary_rebalance(PrimaryRebalanceCommand::Start {
            id: wave.id,
            scope: wave.scope,
            sync_backups: wave.sync_backups,
            tasks: wave.tasks.clone(),
        })
        .unwrap();
    group
        .cluster
        .drain_until_idle(leader.take_outbound_messages());
    group.cluster.tick_node(INITIAL_LEADER);
    let active = leader.partition_snapshot().unwrap();
    assert_eq!(active.primary_rebalance.as_ref(), Some(&wave));
    assert_eq!(active.applied_index, before.applied_index + 1);
    assert_eq!(active.value_prefixes, before.value_prefixes);
    wave
}

async fn stage_prefix(group: &mut Group) -> (RaftWireMessage, PartitionValuePrefix) {
    let before = group.backend.raft.partition_snapshot().unwrap();
    let envelope = ClientRequestEnvelope::new("competing-prefix", put(UPDATED));
    let op = group.backend.write_at_proven(
        "tenant",
        &envelope,
        MAX_VALUE_BYTES,
        Instant::now() + WRITE_WAIT,
        Some(before.epoch),
    );
    tokio::pin!(op);
    let message = capture_forward(op.as_mut(), &mut group.cluster, &mut group.messages).await;
    let mutation = last_mutation(&group.fixture);
    let prefix = mutation.certificate();
    let prior = before.value_prefixes[&prefix.partition];
    assert_eq!(
        (prefix.version, prefix.previous, prefix.epoch),
        (prior.version + 1, prior.digest, before.epoch)
    );
    for replica in [&group.fixture.owner, &group.fixture.transport.replicas[0]] {
        assert!(replica.journal.has_pending(&mutation).unwrap());
    }
    assert_eq!(group.backend.raft.partition_snapshot().unwrap(), before);
    (message, prefix)
}

async fn receive<F: Future<Output = CacheResult<()>>>(
    mut op: Pin<&mut F>,
    incoming: &mut UnboundedReceiver<RaftWireMessage>,
    leader: u64,
    kind: MessageType,
) -> RaftWireMessage {
    let message = tokio::select! {
        biased;
        reply = op.as_mut() => panic!("handoff finished before {kind:?}: {reply:?}"),
        message = incoming.recv() => message.expect("handoff sink alive"),
    };
    assert_eq!((message.from, message.to), (CALLER, leader));
    assert_eq!(message.decode().unwrap().get_msg_type(), kind);
    message
}

struct Forwarded {
    message: RaftWireMessage,
    envelope: RaftMetadataCommandEnvelope,
    bytes: Vec<u8>,
    plan: PartitionPromotion,
}

async fn capture<F: Future<Output = CacheResult<()>>>(
    mut op: Pin<&mut F>,
    incoming: &mut UnboundedReceiver<RaftWireMessage>,
    cluster: &mut RuntimeRaftCluster,
    leader: u64,
    wave: &PrimaryRebalanceWave,
    target: &TargetProbe<'_>,
) -> Forwarded {
    let view = cluster.node(CALLER).partition_snapshot().unwrap();
    let read = receive(op.as_mut(), incoming, leader, MessageType::MsgReadIndex).await;
    cluster.drain_until_idle([read]);
    let message = receive(op, incoming, leader, MessageType::MsgPropose).await;
    let wire = message.decode().unwrap();
    assert_eq!(wire.term, 0);
    let [entry] = wire.entries.as_slice() else {
        panic!("expected one handoff proposal")
    };
    let bytes = entry.data.to_vec();
    let envelope = RaftMetadataCommandEnvelope::decode(&bytes).unwrap();
    assert_eq!(bytes, envelope.encode());
    let RaftMetadataCommand::PromoteValuePartition(plan) = &envelope.command else {
        panic!("expected PromoteValuePartition")
    };
    let task = wave.head().unwrap();
    assert_eq!(
        *plan,
        PartitionPromotion {
            partition: task.partition,
            old_epoch: view.epoch,
            new_epoch: ClusterEpoch::new(view.epoch.value() + 1),
            old_owner: task.source.clone(),
            new_owner: task.target.clone(),
            backups: vec![task.source.clone()],
            required: view.value_prefixes.get(&task.partition).copied(),
            wave: Some(wave.id),
        }
    );
    assert_eq!(
        *target.proved.lock().unwrap(),
        [ReplicaPrefix {
            target: plan.new_owner.clone(),
            epoch: plan.old_epoch,
            partition: plan.partition,
            required: plan.required,
            wave: plan.wave,
        }]
    );
    assert!(cluster.node(CALLER).command_results().iter().any(|result| {
        result.command_id == envelope.command_id
            && result.status == RaftCommandStatus::Forwarded
            && result.applied_index == view.applied_index
    }));
    Forwarded {
        message,
        plan: plan.clone(),
        envelope,
        bytes,
    }
}

fn assert_voters(
    cluster: &RuntimeRaftCluster,
    voters: &[u64],
    view: &RaftPartitionSnapshot,
    history: &[RaftMetadataCommandEnvelope],
    last_log_index: u64,
) {
    for &id in voters {
        let raft = cluster.node(id);
        let mut actual = raft.voter_ids().unwrap();
        actual.sort_unstable();
        assert_eq!(actual, voters, "voter {id}");
        assert_eq!(raft.snapshot().last_log_index, last_log_index, "voter {id}");
        assert_eq!(raft.partition_snapshot().unwrap(), *view, "voter {id}");
        assert_eq!(raft.command_envelopes(), history, "voter {id}");
    }
}

async fn change_generation(cluster: &mut RuntimeRaftCluster, prior: &PartitionMember) {
    let leader = cluster.node(INITIAL_LEADER);
    let next = ClusterGeneration::new(prior.generation.value() + 1);
    let join = leader.join_member(ClusterCandidate::member(prior.node.clone()).generation(next));
    tokio::pin!(join);
    tokio::select! {
        biased;
        result = &mut join => assert_eq!(result.unwrap().generation, next),
        _ = tokio::task::yield_now() => {
            cluster.drain_until_idle(leader.take_outbound_messages());
            assert_eq!(join.await.unwrap().generation, next);
        }
    }
    cluster.tick_node(INITIAL_LEADER);
    let view = leader.partition_snapshot().unwrap();
    assert!(!admitted(&view, prior));
    assert!(admitted(
        &view,
        &PartitionMember {
            node: prior.node.clone(),
            generation: next
        }
    ));
}

fn repair_attempt(
    cluster: &mut RuntimeRaftCluster,
    view: &RaftPartitionSnapshot,
    task: &PrimaryTransferTask,
) {
    let spare = view
        .members
        .iter()
        .find(|member| member.node_id != task.source.node && member.node_id != task.target.node)
        .unwrap();
    let repair = PartitionReplicaRepair {
        partition: task.partition,
        old_epoch: view.epoch,
        new_epoch: ClusterEpoch::new(view.epoch.value() + 1),
        owner: task.source.clone(),
        replaced: task.target.clone(),
        target: PartitionMember {
            node: spare.node_id.clone(),
            generation: spare.generation,
        },
        required: Some(view.value_prefixes[&task.partition]),
        snapshot_digest: [9; 32],
        prior_backups: Some(vec![task.target.clone()]),
        wave: None,
    };
    let leader = cluster.node(INITIAL_LEADER);
    leader.propose_value_repair(repair.clone()).unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(INITIAL_LEADER);
    assert_eq!(
        leader.command_envelopes().last().unwrap().command,
        RaftMetadataCommand::ReplaceValueReplica(repair)
    );
}

fn append_and_commit(
    cluster: &mut RuntimeRaftCluster,
    voters: &[u64],
    leader: u64,
    cut: &RaftPartitionSnapshot,
    history: &[RaftMetadataCommandEnvelope],
    forward: &Forwarded,
) {
    let index = cut.applied_index + 1;
    let filters = cluster.filters();
    for &follower in voters.iter().filter(|&&id| id != leader) {
        filters.add_filter(
            RaftPacketFilter::new()
                .from(follower)
                .to(leader)
                .message_type(MessageType::MsgAppendResponse)
                .action(RaftFilterAction::Hold),
        );
    }
    let traffic = cluster.delivered().len();
    cluster.drain_until_idle([forward.message.clone()]);
    assert_voters(cluster, voters, cut, history, index);
    for &id in voters {
        assert!(!cluster
            .node(id)
            .command_applied(&forward.envelope.command_id));
    }
    let traffic = &cluster.delivered()[traffic..];
    if forward.message.to != leader {
        assert!(traffic.iter().any(|packet| {
            let msg = packet.decode().unwrap();
            (packet.from, packet.to) == (CALLER, leader)
                && msg.get_msg_type() == MessageType::MsgPropose
                && msg.term == 0
                && msg.entries.len() == 1
                && msg.entries[0].data.as_slice() == forward.bytes
        }));
    }
    for &follower in voters.iter().filter(|&&id| id != leader) {
        assert!(traffic
            .iter()
            .filter(|packet| (packet.from, packet.to) == (leader, follower))
            .map(|packet| packet.decode().unwrap())
            .filter(|msg| msg.get_msg_type() == MessageType::MsgAppend)
            .flat_map(|msg| msg.entries)
            .any(|entry| entry.index == index
                && entry.term == cut.term
                && entry.data.as_slice() == forward.bytes));
    }
    let acks = filters.release_held();
    let ack = acks
        .iter()
        .find(|packet| {
            packet.from == CALLER && packet.to == leader && {
                let msg = packet.decode().unwrap();
                !msg.reject && msg.index == index && msg.term == cut.term
            }
        })
        .expect("caller's acknowledgement completes the quorum");
    filters.recover();
    cluster.drain_until_idle([ack.clone()]);
    assert_eq!(cluster.node(leader).snapshot().commit_index, index);
    cluster.tick_node(leader);
    cluster.drain_until_idle(acks);
}

struct Evidence {
    submitted: Option<(String, Vec<u8>)>,
    prefix: PartitionValuePrefix,
    moved: bool,
}

async fn run(change: Change, held: bool) -> Evidence {
    let mut group = Group::new().await;
    let initial = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("base", put(INITIAL)),
    )
    .await;
    let wave = start(&mut group);
    let task = wave.head().unwrap();
    let staged = if change == Change::Prefix {
        Some(stage_prefix(&mut group).await)
    } else {
        None
    };
    let Group {
        mut cluster,
        fixture,
        ..
    } = group;
    let caller = cluster.node(CALLER);
    let original_leader = cluster.node(INITIAL_LEADER);
    let before = caller.partition_snapshot().unwrap();
    let before_history = caller.command_envelopes();
    assert_voters(
        &cluster,
        ALL,
        &before,
        &before_history,
        before.applied_index,
    );
    assert_copies(&fixture, initial, INITIAL);
    let target = TargetProbe {
        target: &fixture.transport.replicas[0],
        source: &task.source,
        raft: cluster.node(THIRD),
        proved: Mutex::new(Vec::new()),
    };
    let (sink, mut incoming) = record_requests();
    let mut op = Box::pin(fixture.owner.drive_primary_wave(&caller, &sink, &target));
    let old = if held {
        let proposal = capture(
            op.as_mut(),
            &mut incoming,
            &mut cluster,
            INITIAL_LEADER,
            &wave,
            &target,
        )
        .await;
        assert_eq!(proposal.plan.required, Some(initial));
        assert_voters(
            &cluster,
            ALL,
            &before,
            &before_history,
            before.applied_index,
        );
        Some(proposal)
    } else {
        None
    };

    let mut leader = INITIAL_LEADER;
    let mut voters = ALL;
    let mut expected = before.clone();
    let mut expected_entries = 1;
    let mut configuration_entries = 0;
    let mut latest = initial;
    let mut latest_bytes = INITIAL;
    let change_traffic = cluster.delivered().len();
    match change {
        Change::RemoveVoter | Change::RestoreVoters => {
            cluster.propose_remove_voter(leader, THIRD).unwrap();
            cluster.tick_node(leader);
            let mut removed = before.clone();
            removed.applied_index += 1;
            removed.commit_index += 1;
            assert_voters(
                &cluster,
                RETAINED,
                &removed,
                &before_history,
                removed.applied_index,
            );
            voters = RETAINED;
            configuration_entries = 1;
            if change == Change::RestoreVoters {
                cluster.propose_add_voter(leader, THIRD).unwrap();
                cluster.tick_node(leader);
                voters = ALL;
                expected_entries = 2;
                configuration_entries = 2;
            }
        }
        Change::Term => {
            cluster.request_leadership_transfer(leader, THIRD).unwrap();
            leader = THIRD;
            cluster.tick_node(leader);
            assert_eq!(cluster.leader_id(), Some(leader));
            assert_eq!(caller.leader_id(), Some(leader));
            expected.term += 1;
        }
        Change::SourceGeneration | Change::TargetGeneration => {
            let replaced = if change == Change::SourceGeneration {
                &task.source
            } else {
                &task.target
            };
            change_generation(&mut cluster, replaced).await;
            expected.epoch = ClusterEpoch::new(before.epoch.value() + 1);
            let actual = caller.partition_snapshot().unwrap();
            assert_eq!(actual.members.len(), expected.members.len());
            for member in &mut expected.members {
                if member.node_id == replaced.node {
                    *member = actual
                        .members
                        .iter()
                        .find(|current| current.node_id == member.node_id)
                        .unwrap()
                        .clone();
                    assert_eq!(member.generation.value(), replaced.generation.value() + 1);
                }
            }
        }
        Change::Cancel => {
            original_leader
                .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                    id: wave.id,
                    at_epoch: before.epoch,
                })
                .unwrap();
            cluster.drain_until_idle(original_leader.take_outbound_messages());
            cluster.tick_node(leader);
            expected.epoch = ClusterEpoch::new(before.epoch.value() + 1);
            expected.primary_rebalance.as_mut().unwrap().cancelled = true;
        }
        Change::Prefix => {
            let (message, prefix) = staged.unwrap();
            cluster.drain_until_idle([message]);
            cluster.tick_node(leader);
            expected.value_prefixes.insert(prefix.partition, prefix);
            latest = prefix;
            latest_bytes = UPDATED;
        }
        Change::IndependentRepair => repair_attempt(&mut cluster, &before, task),
    }
    let conf_entries = cluster.delivered()[change_traffic..]
        .iter()
        .filter(|wire| (wire.from, wire.to) == (leader, CALLER))
        .map(|wire| wire.decode().unwrap())
        .filter(|msg| msg.get_msg_type() == MessageType::MsgAppend)
        .flat_map(|msg| msg.entries)
        .filter(|entry| {
            matches!(
                entry.get_entry_type(),
                EntryType::EntryConfChange | EntryType::EntryConfChangeV2
            )
        })
        .map(|entry| entry.index)
        .collect::<std::collections::BTreeSet<_>>();
    assert_eq!(
        conf_entries,
        (1..=configuration_entries)
            .map(|pos| before.applied_index + pos)
            .collect()
    );
    expected.applied_index += expected_entries;
    expected.commit_index += expected_entries;
    let cut = expected;
    let mut history = caller.command_envelopes();
    assert_eq!(&history[..before_history.len()], before_history.as_slice());
    let added_command = !matches!(
        change,
        Change::RemoveVoter | Change::RestoreVoters | Change::Term
    );
    assert_eq!(
        history.len(),
        before_history.len() + usize::from(added_command)
    );
    assert_voters(&cluster, voters, &cut, &history, cut.applied_index);
    assert_copies(&fixture, latest, latest_bytes);
    let placement = fixture.owner.placement(&cut, task.partition).unwrap();
    assert_eq!(placement.primary.node, task.source.node);
    assert_eq!(placement.backups[0].node, task.target.node);
    assert_eq!(
        placement.primary.generation.value(),
        task.source.generation.value() + u64::from(change == Change::SourceGeneration)
    );
    assert_eq!(
        placement.backups[0].generation.value(),
        task.target.generation.value() + u64::from(change == Change::TargetGeneration)
    );

    let no_current_handoff = matches!(
        change,
        Change::SourceGeneration | Change::TargetGeneration | Change::Cancel
    );
    if !held && no_current_handoff {
        tokio::select! {
            biased;
            reply = &mut op => reply.unwrap(),
            packet = incoming.recv() => panic!("fenced fresh handoff emitted a packet: {packet:?}"),
        }
        assert!(target.proved.lock().unwrap().is_empty());
        assert!(incoming.try_recv().is_err());
        assert_voters(&cluster, voters, &cut, &history, cut.applied_index);
        eprintln!("PLAN018 promotion change={change:?} held=false fresh_proposal=false cut={} epoch={} progress={} owner={:?} prefix_version={}",
            cut.applied_index, cut.epoch.value(), cut.primary_rebalance.as_ref().unwrap().completed,
            placement.primary, latest.version);
        return Evidence {
            submitted: None,
            prefix: latest,
            moved: false,
        };
    }

    let forward = if let Some(old) = old {
        old
    } else {
        capture(
            op.as_mut(),
            &mut incoming,
            &mut cluster,
            leader,
            &wave,
            &target,
        )
        .await
    };
    if !held {
        assert_eq!(forward.plan.required, Some(latest));
    }
    assert_voters(&cluster, voters, &cut, &history, cut.applied_index);
    append_and_commit(&mut cluster, voters, leader, &cut, &history, &forward);
    let mut after = cut.clone();
    after.applied_index += 1;
    after.commit_index += 1;
    let moved = !no_current_handoff && (!held || change != Change::Prefix);
    if moved {
        after.epoch = forward.plan.new_epoch;
        after.primary_rebalance.as_mut().unwrap().completed = 1;
        after
            .value_promotions
            .insert(task.partition, forward.plan.clone());
    }
    let mut expected_placement = placement.clone();
    expected_placement.epoch = after.epoch;
    if moved {
        expected_placement.primary = task.target.clone();
        expected_placement.backups = vec![task.source.clone()];
    }
    history.push(forward.envelope.clone());
    assert_voters(&cluster, voters, &after, &history, after.applied_index);
    for &id in voters {
        let node = cluster.node(id);
        assert!(node.command_applied(&forward.envelope.command_id));
        let view = node.partition_snapshot().unwrap();
        assert_eq!(
            fixture.owner.placement(&view, task.partition).unwrap(),
            expected_placement
        );
    }
    assert_copies(&fixture, latest, latest_bytes);
    let reply = op.await;
    let outcome = if moved {
        reply.unwrap();
        "exact"
    } else if change == Change::Prefix {
        assert_start_refused(reply, "final primary handoff timed out");
        "timed_out"
    } else {
        assert_start_refused(reply, "primary handoff was fenced");
        "fenced"
    };
    assert!(incoming.try_recv().is_err());
    eprintln!("PLAN018 promotion change={change:?} held={held} voters={voters:?} term={}->{} cut={} append={} pre_quorum_owner={:?} post_quorum_owner={:?} epoch={}->{} wave={} progress={} prefix_version={} proposal_version={} envelope_bytes={} reply={outcome}",
        before.term, cut.term, cut.applied_index, after.applied_index, placement.primary, expected_placement.primary,
        cut.epoch.value(), after.epoch.value(), wave.id.value(), after.primary_rebalance.as_ref().unwrap().completed,
        latest.version, forward.plan.required.unwrap().version, forward.bytes.len());
    Evidence {
        submitted: Some((forward.envelope.command_id, forward.bytes)),
        prefix: latest,
        moved,
    }
}

#[tokio::test(start_paused = true)]
async fn plan018_forwarded_promotion_uses_the_current_quorum_and_term() {
    for change in [
        Change::RemoveVoter,
        Change::RestoreVoters,
        Change::Term,
        Change::IndependentRepair,
    ] {
        let held = run(change, true).await;
        let fresh = run(change, false).await;
        assert!(held.moved && fresh.moved);
        assert_eq!(held.prefix, fresh.prefix);
        assert_eq!(held.submitted.unwrap(), fresh.submitted.unwrap());
    }
}

#[tokio::test(start_paused = true)]
async fn plan018_forwarded_promotion_does_not_move_after_generation_or_cancellation() {
    for change in [
        Change::SourceGeneration,
        Change::TargetGeneration,
        Change::Cancel,
    ] {
        let held = run(change, true).await;
        let fresh = run(change, false).await;
        assert!(!held.moved && !fresh.moved);
        assert_eq!(held.prefix, fresh.prefix);
        assert!(held.submitted.is_some());
        assert!(fresh.submitted.is_none());
    }
}

#[tokio::test(start_paused = true)]
async fn plan018_forwarded_promotion_requires_the_current_prefix() {
    let held = run(Change::Prefix, true).await;
    let fresh = run(Change::Prefix, false).await;
    assert!(!held.moved && fresh.moved);
    assert_eq!(held.prefix, fresh.prefix);
    let (old_key, old_bytes) = held.submitted.unwrap();
    let (fresh_key, fresh_bytes) = fresh.submitted.unwrap();
    assert_ne!(old_key, fresh_key);
    assert_ne!(old_bytes, fresh_bytes);
}
