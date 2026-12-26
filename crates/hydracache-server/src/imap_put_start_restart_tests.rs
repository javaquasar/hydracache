//! Start caller loss, late delivery and recovery from real Raft log stores.

use super::*;
use hydracache::ClusterGeneration;
use hydracache_cluster_raft::{RaftMetadataRuntimeConfig, SledRaftLogStore};
use raft::Storage;
use std::collections::VecDeque;
use tokio::sync::mpsc::{self, UnboundedSender};

#[path = "imap_put_promotion_replay_tests.rs"]
mod promotion_replay;

fn envelope(packet: &RaftWireMessage) -> RaftMetadataCommandEnvelope {
    let message = packet.decode().unwrap();
    assert_eq!(message.get_msg_type(), MessageType::MsgPropose);
    assert_eq!(message.entries.len(), 1);
    RaftMetadataCommandEnvelope::decode(&message.entries[0].data).unwrap()
}

struct BeforeSend {
    reads: UnboundedSender<RaftWireMessage>,
    staged: UnboundedSender<RaftWireMessage>,
    ended: UnboundedSender<()>,
}

struct ReportSendDrop<'a>(&'a UnboundedSender<()>);

impl Drop for ReportSendDrop<'_> {
    fn drop(&mut self) {
        let _ = self.0.send(());
    }
}

#[async_trait::async_trait]
impl RaftMessageSink for BeforeSend {
    async fn send(&self, message: RaftWireMessage) -> CacheResult<()> {
        match message.decode().unwrap().get_msg_type() {
            MessageType::MsgReadIndex => self.reads.send(message).unwrap(),
            MessageType::MsgPropose => {
                let _end = ReportSendDrop(&self.ended);
                self.staged.send(message).unwrap();
                // Inspection of the staged packet does not deliver it to Raft.
                std::future::pending::<()>().await;
            }
            other => panic!("unexpected outbound packet: {other:?}"),
        }
        Ok(())
    }
}

#[tokio::test(start_paused = true)]
async fn plan017_dropped_start_before_wire_send_leaves_no_wave() {
    let mut group = Group::new().await;
    let [wave, _] = prepare_requested(&mut group);
    let before = group.cluster.node(1).partition_snapshot().unwrap();
    let old_count = group.cluster.node(1).command_envelopes().len();
    let caller = group.cluster.node(2);
    let targets = targets_of(&wave);
    let (reads, mut incoming) = mpsc::unbounded_channel();
    let (staged, mut proposals) = mpsc::unbounded_channel();
    let (ended, mut dropped) = mpsc::unbounded_channel();
    let sink: Arc<dyn RaftMessageSink> = Arc::new(BeforeSend {
        reads,
        staged,
        ended,
    });
    let mut start = Box::pin(
        group
            .fixture
            .owner
            .start_primary_wave(&caller, &sink, &targets),
    );
    let read = next_packet(start.as_mut(), &mut incoming, 2, MessageType::MsgReadIndex).await;
    group.cluster.drain_until_idle([read]);
    let staged = next_packet(start.as_mut(), &mut proposals, 2, MessageType::MsgPropose).await;
    let staged_envelope = envelope(&staged);
    drop(start);
    assert_eq!(
        tokio::time::timeout(Duration::from_millis(50), dropped.recv())
            .await
            .unwrap(),
        Some(())
    );
    drop(staged);
    group.cluster.tick_node(1);
    assert_applied_starts(&group.cluster, &before, old_count, 0, &[], None);
    for id in 1..=3 {
        assert_eq!(
            group.cluster.node(id).snapshot().last_log_index,
            before.applied_index
        );
    }

    let (sink, mut incoming) = record_requests();
    let mut retry = Box::pin(
        group
            .fixture
            .owner
            .start_primary_wave(&caller, &sink, &targets),
    );
    let (packet, retry_envelope) =
        capture_start(retry.as_mut(), &mut incoming, &mut group.cluster, 2, &wave).await;
    assert_eq!(retry_envelope, staged_envelope);
    group.cluster.drain_until_idle([packet]);
    group.cluster.tick_node(1);
    assert_eq!(retry.await.unwrap(), wave);
    assert_applied_starts(
        &group.cluster,
        &before,
        old_count,
        1,
        &[retry_envelope],
        Some(&wave),
    );
    eprintln!(
        "PLAN017 caller_drop cut=before_wire_send prior_index={} retry_index={} wave={}",
        before.applied_index,
        before.applied_index + 1,
        wave.id.value()
    );
}

fn stale_promotion(
    view: &RaftPartitionSnapshot,
    wave: &PrimaryRebalanceWave,
) -> PartitionPromotion {
    let task = &wave.tasks[0];
    PartitionPromotion {
        partition: task.partition,
        old_epoch: view.epoch,
        new_epoch: ClusterEpoch::new(view.epoch.value() + 1),
        old_owner: task.source.clone(),
        new_owner: task.target.clone(),
        backups: vec![task.source.clone()],
        required: Some(view.value_prefixes[&task.partition]),
        wave: Some(wave.id),
    }
}

fn assert_no_placement_change(
    raft: &RaftMetadataRuntime<impl RaftLogStore>,
    before: &RaftPartitionSnapshot,
    epoch: ClusterEpoch,
    entries: u64,
    wave: Option<&PrimaryRebalanceWave>,
) {
    let view = raft.partition_snapshot().unwrap();
    assert_eq!(view.applied_index, before.applied_index + entries);
    assert_eq!(view.commit_index, view.applied_index);
    assert_eq!(view.epoch, epoch);
    assert_eq!(view.primary_rebalance.as_ref(), wave);
    assert_eq!(view.members, before.members);
    assert_eq!(view.value_prefixes, before.value_prefixes);
    assert_eq!(view.value_promotions, before.value_promotions);
    assert_eq!(view.value_repairs, before.value_repairs);
}

#[tokio::test(start_paused = true)]
async fn plan017_late_distinct_start_and_handoffs_cannot_revive_cancelled_wave() {
    let mut group = Group::new().await;
    let [wave, late_wave] = prepare_requested(&mut group);
    let leader = group.cluster.node(1);
    let caller = group.cluster.node(2);
    let canceller = group.cluster.node(3);
    let before = leader.partition_snapshot().unwrap();
    let base_envelopes = leader.command_envelopes();
    let targets = targets_of(&wave);
    let late_targets = targets_of(&late_wave);
    let ((sink, mut incoming), (late_sink, mut late_incoming)) =
        (record_requests(), record_requests());
    let mut late = Box::pin(group.fixture.owner.start_primary_wave(
        &caller,
        &late_sink,
        &late_targets,
    ));
    let issued = Instant::now();
    let (delayed, delayed_envelope) = capture_start(
        late.as_mut(),
        &mut late_incoming,
        &mut group.cluster,
        2,
        &late_wave,
    )
    .await;
    assert_start_refused(late.await, "primary wave decision timed out");
    let decision_wait = issued.elapsed();
    assert_eq!(decision_wait, WRITE_WAIT);
    assert_applied_starts(&group.cluster, &before, base_envelopes.len(), 0, &[], None);

    let mut original = Box::pin(
        group
            .fixture
            .owner
            .start_primary_wave(&caller, &sink, &targets),
    );
    let (packet, original_envelope) = capture_start(
        original.as_mut(),
        &mut incoming,
        &mut group.cluster,
        2,
        &wave,
    )
    .await;
    assert_ne!(delayed_envelope.command_id, original_envelope.command_id);
    group.cluster.drain_until_idle([packet]);
    group.cluster.tick_node(1);
    assert_applied_starts(
        &group.cluster,
        &before,
        base_envelopes.len(),
        1,
        std::slice::from_ref(&original_envelope),
        Some(&wave),
    );

    let (cancel_sink, mut cancel_messages) = record_requests();
    let mut cancel = Box::pin(group.fixture.owner.cancel_primary_wave(
        &canceller,
        &cancel_sink,
        wave.id,
    ));
    let read = next_packet(
        cancel.as_mut(),
        &mut cancel_messages,
        3,
        MessageType::MsgReadIndex,
    )
    .await;
    group.cluster.drain_until_idle([read]);
    let packet = next_packet(
        cancel.as_mut(),
        &mut cancel_messages,
        3,
        MessageType::MsgPropose,
    )
    .await;
    let cancel_envelope = envelope(&packet);
    assert_eq!(
        cancel_envelope.command,
        RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Cancel {
            id: wave.id,
            at_epoch: wave.id
        })
    );
    group.cluster.drain_until_idle([packet]);
    group.cluster.tick_node(1);
    let cancelled = PrimaryRebalanceWave {
        cancelled: true,
        ..wave.clone()
    };
    let cancelled_epoch = ClusterEpoch::new(wave.id.value() + 1);
    assert_eq!(cancel.await.unwrap(), cancelled);
    assert_start_refused(original.await, "primary wave was cancelled");
    assert!(cancelled.head().is_none());

    group.cluster.drain_until_idle([delayed]);
    group.cluster.tick_node(1);
    let after_late = leader.partition_snapshot().unwrap();
    for id in 1..=3 {
        let raft = group.cluster.node(id);
        assert_no_placement_change(&raft, &before, cancelled_epoch, 3, Some(&cancelled));
        assert_eq!(
            &raft.command_envelopes()[base_envelopes.len()..],
            &[
                original_envelope.clone(),
                cancel_envelope.clone(),
                delayed_envelope.clone()
            ]
        );
    }

    // Rebind the old wave's handoff to the current epoch to isolate the wave fence.
    let first_handoff = stale_promotion(&after_late, &wave);
    leader
        .propose_value_promotion(first_handoff.clone())
        .unwrap();
    group
        .cluster
        .drain_until_idle(leader.take_outbound_messages());
    group.cluster.tick_node(1);
    for id in 1..=3 {
        assert_no_placement_change(
            &group.cluster.node(id),
            &before,
            cancelled_epoch,
            4,
            Some(&cancelled),
        );
    }

    let fresh = PrimaryRebalanceWave {
        id: ClusterEpoch::new(cancelled_epoch.value() + 1),
        ..wave.clone()
    };
    let mut retry = Box::pin(
        group
            .fixture
            .owner
            .start_primary_wave(&caller, &sink, &targets),
    );
    let (packet, fresh_envelope) =
        capture_start(retry.as_mut(), &mut incoming, &mut group.cluster, 2, &fresh).await;
    group.cluster.drain_until_idle([packet]);
    group.cluster.tick_node(1);
    assert_eq!(retry.await.unwrap(), fresh);
    assert_eq!(fresh.head(), wave.head());
    let after_retry = leader.partition_snapshot().unwrap();
    let second_handoff = stale_promotion(&after_retry, &wave);
    leader
        .propose_value_promotion(second_handoff.clone())
        .unwrap();
    group
        .cluster
        .drain_until_idle(leader.take_outbound_messages());
    group.cluster.tick_node(1);
    for id in 1..=3 {
        let raft = group.cluster.node(id);
        assert_no_placement_change(&raft, &before, fresh.id, 6, Some(&fresh));
        let history = raft.command_envelopes();
        assert_eq!(&history[..base_envelopes.len()], base_envelopes.as_slice());
        let tail = &history[base_envelopes.len()..];
        assert_eq!(tail.len(), 6);
        assert_eq!(
            tail[..3],
            [
                original_envelope.clone(),
                cancel_envelope.clone(),
                delayed_envelope.clone()
            ]
        );
        assert_eq!(
            tail[3].command,
            RaftMetadataCommand::PromoteValuePartition(first_handoff.clone())
        );
        assert_eq!(tail[4], fresh_envelope);
        assert_eq!(
            tail[5].command,
            RaftMetadataCommand::PromoteValuePartition(second_handoff.clone())
        );
    }
    eprintln!(
        "PLAN017 late_start deadline_ms={} start_index={} cancel_index={} late_index={} \
         first_handoff_index={} retry_index={} second_handoff_index={} old_wave={} \
         new_wave={} placement_unchanged=true",
        decision_wait.as_millis(),
        before.applied_index + 1,
        before.applied_index + 2,
        after_late.applied_index,
        before.applied_index + 4,
        after_retry.applied_index,
        before.applied_index + 6,
        wave.id.value(),
        fresh.id.value(),
    );
}

type DurableRaft = RaftMetadataRuntime<SledRaftLogStore>;

struct SledVoters {
    nodes: Vec<DurableRaft>,
    directory: tempfile::TempDir,
    snapshot_index: u64,
}

impl SledVoters {
    fn config(id: u64) -> RaftMetadataRuntimeConfig {
        RaftMetadataRuntimeConfig::multi_voter("orders", id, [1, 2, 3]).ticks(5, 1)
    }

    fn reopen_store(path: &Path) -> SledRaftLogStore {
        // Sled can release its process lock asynchronously after drop.
        for attempt in 0..100 {
            match SledRaftLogStore::open(path) {
                Ok(store) => return store,
                Err(error) => {
                    let message = error.to_string();
                    assert!(
                        attempt < 99
                            && (message.contains("could not acquire lock")
                                || message.contains("Resource temporarily unavailable")),
                        "open {}: {error}",
                        path.display(),
                    );
                    std::thread::sleep(Duration::from_millis(10));
                }
            }
        }
        unreachable!("bounded sled reopen exits on a runtime or a permanent error");
    }

    async fn new() -> Self {
        let directory = tempfile::tempdir().unwrap();
        let nodes = (1..=3)
            .map(|id| {
                DurableRaft::sled_with_config(
                    Self::config(id),
                    directory.path().join(id.to_string()),
                )
                .unwrap()
            })
            .collect();
        let group = Self {
            nodes,
            directory,
            snapshot_index: 0,
        };
        group.drain(group.nodes[0].campaign().unwrap());
        for name in ["a", "b", "c"] {
            let leader = &group.nodes[0];
            let join = leader
                .join_member(ClusterCandidate::member(name).generation(ClusterGeneration::new(1)));
            tokio::pin!(join);
            // Drive the real Ready loop while the join waits for the quorum.
            assert!(futures_util::poll!(join.as_mut()).is_pending());
            group.apply(leader.take_outbound_messages());
            join.await.unwrap();
        }
        group
    }

    fn drain(&self, packets: impl IntoIterator<Item = RaftWireMessage>) {
        assert!(self.drain_online(packets).is_empty());
    }

    fn drain_online(
        &self,
        packets: impl IntoIterator<Item = RaftWireMessage>,
    ) -> Vec<RaftWireMessage> {
        let mut held = Vec::new();
        let mut queue = VecDeque::from_iter(packets);
        for _ in 0..1_000 {
            while let Some(packet) = queue.pop_front() {
                if self.nodes.len() == 2 && packet.to == 3 {
                    held.push(packet);
                    continue;
                }
                queue.extend(self.nodes[packet.to as usize - 1].step(packet).unwrap());
            }
            for raft in &self.nodes {
                queue.extend(raft.drain_ready().unwrap());
            }
            if queue.is_empty() {
                return held;
            }
        }
        panic!("durable raft voters did not become idle");
    }

    fn apply(&self, packets: impl IntoIterator<Item = RaftWireMessage>) {
        self.drain(packets);
        self.drain(self.nodes[0].tick().unwrap());
    }

    fn read_current_cut(&self) -> (RaftPartitionSnapshot, Vec<RaftMetadataCommandEnvelope>) {
        let view = self.nodes[0].partition_snapshot().unwrap();
        let history = self.nodes[0].command_envelopes();
        assert_eq!(view.applied_index, view.commit_index);
        for raft in &self.nodes {
            assert_eq!(raft.partition_snapshot().unwrap(), view);
            assert_eq!(raft.command_envelopes(), history);
            let log = raft.log_compaction_observation().unwrap();
            assert_eq!(log.snapshot_index, self.snapshot_index);
            assert_eq!(log.first_log_index, self.snapshot_index + 1);
            assert_eq!(log.last_log_index, view.applied_index);
        }
        (view, history)
    }

    fn reopen_followers(&mut self) -> RaftPartitionSnapshot {
        self.reopen_followers_inspecting(|_, _| {})
    }

    fn reopen_followers_inspecting(
        &mut self,
        mut inspect: impl FnMut(u64, &SledRaftLogStore),
    ) -> RaftPartitionSnapshot {
        let before = self.read_current_cut();
        self.nodes.truncate(1);
        for id in 2..=3 {
            let store = Self::reopen_store(&self.directory.path().join(id.to_string()));
            let snapshot = store.snapshot(0, id).unwrap();
            let index = snapshot.get_metadata().index;
            let entries = store.retained_entries().unwrap();
            assert_eq!(
                store.initial_state().unwrap().hard_state.commit,
                before.0.commit_index
            );
            assert_eq!(
                RaftLogStore::applied_index(&store).unwrap(),
                before.0.applied_index
            );
            assert_eq!(index, self.snapshot_index);
            let expected_tail = if index == 0 {
                assert!(snapshot.data.is_empty());
                before.1.as_slice()
            } else {
                let mut voters = snapshot.get_metadata().get_conf_state().voters.clone();
                voters.sort_unstable();
                assert_eq!(voters, [1, 2, 3]);
                let tail_len = usize::try_from(before.0.applied_index - index).unwrap();
                let (prefix, tail) = before.1.split_at(before.1.len() - tail_len);
                let payload = snapshot
                    .data
                    .strip_prefix(b"HCMETA01")
                    .expect("durable metadata snapshot magic");
                assert_eq!(
                    serde_json::from_slice::<serde_json::Value>(payload).unwrap(),
                    serde_json::json!({
                        "format_version": 1,
                        "cluster_name": "orders",
                        "source_raft_node_id": id,
                        "applied_index": index,
                        "commands": prefix,
                    })
                );
                assert_eq!(entries.len(), tail_len);
                assert!(entries
                    .iter()
                    .zip(index + 1..)
                    .all(|(entry, next)| entry.index == next));
                tail
            };
            let decoded_tail: Vec<_> = entries
                .iter()
                .filter(|entry| !entry.data.is_empty())
                .map(|entry| {
                    assert_eq!(
                        entry.get_entry_type(),
                        raft::eraftpb::EntryType::EntryNormal
                    );
                    RaftMetadataCommandEnvelope::decode(&entry.data).unwrap()
                })
                .collect();
            assert_eq!(decoded_tail, expected_tail);
            inspect(id, &store);
            self.nodes
                .push(DurableRaft::with_storage(Self::config(id), store).unwrap());
        }
        // Compare both independently stored images before any messages or ticks.
        assert_eq!(self.read_current_cut(), before);
        self.drain(self.nodes[0].tick().unwrap());
        before.0
    }
}

#[derive(PartialEq)]
enum Replay {
    Log,
    Snapshot,
    OfflineCaller,
}

async fn replay_start_and_cancel(mode: Replay) {
    let mut group = SledVoters::new().await;
    let leader = &group.nodes[0];
    let partition = PartitionId::new(0);
    let before = leader.partition_snapshot().unwrap();
    let prefix = PartitionValuePrefix {
        partition,
        epoch: before.epoch,
        version: 1,
        previous: [0; 32],
        digest: [7; 32],
    };
    leader.propose_value_prefix(prefix).unwrap();
    group.apply(leader.take_outbound_messages());
    let (seeded, base_history) = group.read_current_cut();
    assert_eq!(seeded.value_prefixes.get(&partition), Some(&prefix));
    let replication = ReplicationConfig {
        replication_factor: 2,
        sync_backups: 1,
        ..ReplicationConfig::local_first()
    };
    let placement =
        PartitionTopology::from_snapshot(seeded.clone(), D2_PARTITION_COUNT, replication)
            .unwrap()
            .placement(partition)
            .unwrap();
    let owner = replica(placement.primary.clone(), replication, scope);
    let wave = PrimaryRebalanceWave {
        id: ClusterEpoch::new(seeded.epoch.value() + 1),
        scope: owner.repair_scope(),
        sync_backups: 1,
        tasks: vec![PrimaryTransferTask {
            partition,
            source: placement.primary,
            target: placement.backups[0].clone(),
            recovery: false,
        }],
        completed: 0,
        cancelled: false,
    };
    let targets = targets_of(&wave);
    let (sink, mut incoming) = record_requests();
    let caller = if mode == Replay::OfflineCaller { 3 } else { 2 };
    let mut start =
        Box::pin(owner.start_primary_wave(&group.nodes[caller as usize - 1], &sink, &targets));
    let read = next_packet(
        start.as_mut(),
        &mut incoming,
        caller,
        MessageType::MsgReadIndex,
    )
    .await;
    group.drain([read]);
    let packet = next_packet(
        start.as_mut(),
        &mut incoming,
        caller,
        MessageType::MsgPropose,
    )
    .await;
    let start_envelope = envelope(&packet);
    assert_eq!(
        start_envelope.command,
        RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Start {
            id: wave.id,
            scope: wave.scope,
            sync_backups: wave.sync_backups,
            tasks: wave.tasks.clone()
        })
    );
    let append = group.nodes[0].step(packet).unwrap();
    let pending = group.nodes[0].snapshot();
    assert_eq!(pending.last_log_index, seeded.applied_index + 1);
    assert_eq!(pending.commit_index, seeded.applied_index);
    assert_eq!(group.nodes[1].partition_snapshot().unwrap(), seeded);
    // The leader already has the proposal. Dropping the initiator cannot retract it.
    drop(start);
    if mode == Replay::OfflineCaller {
        // Close the actual initiating runtime. No node 3 is available to vote.
        drop(group.nodes.pop().unwrap());
        let mut held = group.drain_online(append);
        held.extend(group.drain_online(group.nodes[0].tick().unwrap()));
        assert!(!held.is_empty());
        for voter in &group.nodes {
            let committed = voter.partition_snapshot().unwrap();
            assert_eq!(committed.primary_rebalance.as_ref(), Some(&wave));
            assert_eq!(committed.commit_index, pending.last_log_index);
            assert_eq!(committed.applied_index, pending.last_log_index);
        }
        let store = SledVoters::reopen_store(&group.directory.path().join("3"));
        assert_eq!(store.last_index().unwrap(), seeded.applied_index);
        let reopened = DurableRaft::with_storage(SledVoters::config(3), store).unwrap();
        assert_eq!(reopened.partition_snapshot().unwrap(), seeded);
        group.nodes.push(reopened);
        group.apply(held);
        assert_eq!(
            group.read_current_cut().0.primary_rebalance.as_ref(),
            Some(&wave)
        );
        eprintln!(
            "PLAN017 offline_caller=3 reopened={} quorum_applied={} caught_up=true",
            seeded.applied_index, pending.last_log_index
        );
    } else {
        group.apply(append);
    }
    if mode == Replay::Snapshot {
        group.snapshot_index = seeded.applied_index + 1;
        for raft in &group.nodes {
            assert_eq!(
                raft.compact_applied_log_to_snapshot().unwrap(),
                group.snapshot_index
            );
        }
    }
    let active = group.reopen_followers();
    assert_no_placement_change(&group.nodes[0], &seeded, wave.id, 1, Some(&wave));
    assert_eq!(active.primary_rebalance.as_ref(), Some(&wave));

    let retry_started = Instant::now();
    let mut retry = Box::pin(owner.start_primary_wave(&group.nodes[1], &sink, &targets));
    let read = next_packet(retry.as_mut(), &mut incoming, 2, MessageType::MsgReadIndex).await;
    group.drain([read]);
    let reply = tokio::select! {
        biased;
        reply = retry.as_mut() => reply,
        packet = incoming.recv() => panic!("retry proposed again after replay: {packet:?}"),
    };
    drop(retry);
    assert_eq!(reply.unwrap(), wave);
    assert!(retry_started.elapsed() < WRITE_WAIT);
    assert_eq!(
        group.read_current_cut(),
        (
            active.clone(),
            [
                base_history.as_slice(),
                std::slice::from_ref(&start_envelope)
            ]
            .concat()
        )
    );

    let (sink, mut incoming) = record_requests();
    let mut cancel = Box::pin(owner.cancel_primary_wave(&group.nodes[2], &sink, wave.id));
    let read = next_packet(cancel.as_mut(), &mut incoming, 3, MessageType::MsgReadIndex).await;
    group.drain([read]);
    let packet = next_packet(cancel.as_mut(), &mut incoming, 3, MessageType::MsgPropose).await;
    let cancel_envelope = envelope(&packet);
    assert_eq!(
        cancel_envelope.command,
        RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Cancel {
            id: wave.id,
            at_epoch: wave.id
        })
    );
    group.apply([packet]);
    let cancelled = PrimaryRebalanceWave {
        cancelled: true,
        ..wave.clone()
    };
    assert_eq!(cancel.await.unwrap(), cancelled);
    let recovered = group.reopen_followers();
    let cancelled_epoch = ClusterEpoch::new(wave.id.value() + 1);
    for raft in &group.nodes {
        assert_no_placement_change(raft, &seeded, cancelled_epoch, 2, Some(&cancelled));
        assert_eq!(
            &raft.command_envelopes()[base_history.len()..],
            &[start_envelope.clone(), cancel_envelope.clone()]
        );
        assert!(raft
            .partition_snapshot()
            .unwrap()
            .primary_rebalance
            .unwrap()
            .head()
            .is_none());
    }
    eprintln!(
        "PLAN017 sled_replay voters=2,3 snapshot_index={} retained_tail_entries={} \
         drop_after_append={} prior_commit={} \
         active_index={} active_wave={} cancel_index={} cancelled_epoch={} retry_new_entry=false",
        group.snapshot_index,
        recovered.applied_index - group.snapshot_index,
        pending.last_log_index,
        pending.commit_index,
        active.applied_index,
        wave.id.value(),
        recovered.applied_index,
        recovered.epoch.value(),
    );
}

#[tokio::test(start_paused = true)]
async fn plan017_lost_start_reply_and_cancellation_replay_on_two_file_backed_voters() {
    replay_start_and_cancel(Replay::Log).await;
}

#[tokio::test(start_paused = true)]
async fn plan017_cancel_tail_replays_after_compacting_active_wave_on_two_file_backed_voters() {
    replay_start_and_cancel(Replay::Snapshot).await;
}

#[tokio::test(start_paused = true)]
async fn plan017_offline_caller_catches_up_after_quorum_commits_start() {
    replay_start_and_cancel(Replay::OfflineCaller).await;
}
