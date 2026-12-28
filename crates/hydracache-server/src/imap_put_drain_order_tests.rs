//! Compare publication orders through the ordinary PUT path. The fixture
//! controls when the epoch publication enters Raft.

use super::*;
use crate::imap_owner_read::CAPTURE_INITIAL;
use hydracache_cluster_raft::{ReadIndexCallerOutcome, ReadIndexRetirementReason};
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter};

const BUDGET: Duration = Duration::from_millis(40);
const NEXT: &[u8] = b"draining write";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Cut {
    ReadIndexIssued,
    OwnerDurable,
    BackupAck,
    ProposalAdmitted,
    AppliedBeforeDecision,
}

#[tokio::test(start_paused = true)]
async fn plan013_epoch_order_at_put_checkpoints_on_both_roles() {
    for leader in [false, true] {
        for cut in [
            Cut::ReadIndexIssued,
            Cut::OwnerDurable,
            Cut::BackupAck,
            Cut::ProposalAdmitted,
            Cut::AppliedBeforeDecision,
        ] {
            check_order(leader, cut, true).await;
            check_order(leader, cut, false).await;
        }
    }
}

async fn seeded(leader: bool) -> (Group, PartitionValuePrefix) {
    let mut group = Group::new().await;
    let seed = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("plan013-seed", put(b"seed")),
    )
    .await;
    if leader {
        group.cluster.request_leadership_transfer(1, 2).unwrap();
        group.cluster.tick_node(2);
    }
    assert_eq!(group.cluster.leader_id(), Some(if leader { 2 } else { 1 }));
    (group, seed)
}

async fn check_order(leader: bool, cut: Cut, publish_early: bool) {
    let (group, seed) = seeded(leader).await;
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    let id = cluster.leader_id().unwrap();
    let before = backend.raft.partition_snapshot().unwrap();
    let index = before.applied_index;
    let partition = fixture.partition;
    let lane = fixture.owner.lane(partition).unwrap();
    let (mut proposed, resume) = fixture.owner.pause_put_reply();
    if cut == Cut::OwnerDurable {
        fixture.transport.hold.store(true, Ordering::Release);
    }
    if cut == Cut::BackupAck {
        fixture.transport.hold_ack.store(true, Ordering::Release);
    }
    let start = Instant::now();
    let deadline = start + BUDGET;
    let request = ClientRequestEnvelope::new("plan013-old", put(NEXT));
    let initial = Arc::new(std::sync::OnceLock::new());
    let (capture, mut paths) = mpsc::unbounded_channel();
    let attempt = CAPTURE_INITIAL.scope(
        initial.clone(),
        put_path::CAPTURE.scope(
            capture,
            backend.write_at_proven(
                "tenant",
                &request,
                MAX_VALUE_BYTES,
                deadline,
                Some(seed.epoch),
            ),
        ),
    );
    tokio::pin!(attempt);
    let mut initial_wires = Vec::new();
    for _ in 0..if leader { 2 } else { 1 } {
        let wire = tokio::select! {
            result = &mut attempt => panic!("completed before initial ReadIndex: {result:?}"),
            wire = messages.recv() => wire.unwrap(),
        };
        let observed = initial.get().unwrap().snapshot();
        assert_eq!(read_context(&wire, leader), observed.context);
        assert_eq!(observed.caller, ReadIndexCallerOutcome::Pending);
        assert!(observed.retired.is_none());
        initial_wires.push(wire);
    }
    assert_eq!(install_counts(&fixture), (1, 1));

    let (reply, certified, installs, branch) = if cut == Cut::ReadIndexIssued && publish_early {
        start_wave(&mut cluster, &fixture.owner, unrelated);
        let reply = attempt.await;
        let observed = initial.get().unwrap().snapshot();
        assert_eq!(observed.caller, ReadIndexCallerOutcome::ChannelClosed);
        let retired = observed.retired.unwrap();
        assert_eq!(retired.reason, ReadIndexRetirementReason::AuthorityChanged);
        assert!(retired.changes.epoch);
        cluster.drain_until_idle(initial_wires);
        (reply, seed, (1, 1), ("read_index", "refused"))
    } else {
        cluster.drain_until_idle(initial_wires);
        if matches!(cut, Cut::OwnerDurable | Cut::BackupAck) {
            tokio::select! {
                result = &mut attempt => panic!("completed before transport checkpoint: {result:?}"),
                entered = fixture.transport.entered.acquire() => entered.unwrap().forget(),
            }
            let journal = fixture.owner.journal.load(partition).unwrap();
            let pending = journal.pending_retry(Some(seed), seed.epoch).unwrap();
            assert!(
                matches!(&pending.record.state, ReplicatedSlot::Value { value, .. } if value.as_slice() == NEXT)
            );
            assert!(fixture.owner.journal.has_pending(pending).unwrap());
            let backup = &fixture.transport.replicas[0];
            assert_eq!(
                backup.journal.has_pending(pending).unwrap(),
                cut == Cut::BackupAck
            );
            assert_eq!(
                install_counts(&fixture),
                (2, if cut == Cut::BackupAck { 2 } else { 1 })
            );
            assert_prefix_on_voters(&cluster, partition, index, Some(seed));
            if cut == Cut::BackupAck {
                // The exact ACK returns on the next poll. Hold proposal's
                // storage acquisition so publication can run in that gap.
                let storage = lane.storage.try_lock().unwrap();
                fixture.transport.release.add_permits(1);
                tokio::select! {
                    biased;
                    result = &mut attempt => panic!("completed at ACK: {result:?}"),
                    () = std::future::ready(()) => {},
                }
                assert!(matches!(
                    proposed.try_recv(),
                    Err(oneshot::error::TryRecvError::Empty)
                ));
                if publish_early {
                    start_wave(&mut cluster, &fixture.owner, unrelated);
                }
                drop(storage);
            } else {
                if publish_early {
                    start_wave(&mut cluster, &fixture.owner, unrelated);
                }
                fixture.transport.release.add_permits(1);
            }
        }
        if publish_early && matches!(cut, Cut::OwnerDurable | Cut::BackupAck) {
            let branch = if cut == Cut::OwnerDurable {
                ("backup", "failed")
            } else {
                ("proposal", "refused")
            };
            (attempt.await, seed, install_counts(&fixture), branch)
        } else {
            let prefix = tokio::select! {
                result = &mut attempt => panic!("completed before proposal checkpoint: {result:?}"),
                prefix = &mut proposed => prefix.unwrap(),
            };
            assert_eq!(prefix, last_mutation(&fixture).certificate());
            assert_eq!(
                (prefix.version, prefix.previous),
                (seed.version + 1, seed.digest)
            );
            assert_prefix_on_voters(&cluster, partition, index, Some(seed));
            let outbound = backend.raft.take_outbound_messages();
            assert!(!outbound.is_empty());
            if publish_early && cut == Cut::ProposalAdmitted {
                let filters = cluster.filters();
                filters.add_filter(
                    RaftPacketFilter::new()
                        .to(id)
                        .message_type(MessageType::MsgAppendResponse)
                        .action(RaftFilterAction::Hold),
                );
                cluster.drain_until_idle(outbound);
                let epoch = propose_wave(&mut cluster, &fixture.owner, unrelated);
                assert_prefix_on_voters(&cluster, partition, index, Some(seed));
                let both = filters
                    .release_held()
                    .into_iter()
                    .find(|msg| {
                        let decoded = msg.decode().unwrap();
                        decoded.from == (if leader { 1 } else { 2 })
                            && !decoded.reject
                            && decoded.index == index + 2
                    })
                    .expect("one quorum acknowledgement covers both entries");
                filters.recover();
                cluster.drain_until_idle([both]);
                cluster.tick_node(id);
                assert_prefix_on_voters(&cluster, partition, index + 2, Some(prefix));
                assert_eq!(backend.raft.partition_snapshot().unwrap().epoch, epoch);
            } else {
                cluster.drain_until_idle(outbound);
                cluster.tick_node(id);
                assert_prefix_on_voters(&cluster, partition, index + 1, Some(prefix));
                assert_eq!(backend.raft.partition_snapshot().unwrap().epoch, seed.epoch);
                if cut == Cut::AppliedBeforeDecision {
                    // This independent quorum read completes while the PUT
                    // caller is still paused before checking its certificate.
                    let get =
                        backup::read_visible(&backend, &mut cluster, &mut messages, prefix, NEXT)
                            .await;
                    assert_ne!(get, initial.get().unwrap().snapshot().context);
                    if publish_early {
                        start_wave(&mut cluster, &fixture.owner, unrelated);
                    }
                }
            }
            resume.send(()).unwrap();
            if publish_early {
                recovery::drive_read_index(attempt.as_mut(), &mut cluster, &mut messages, leader)
                    .await;
            }
            let branch = (
                "certificate",
                if publish_early {
                    "epoch_changed_exact"
                } else {
                    "observed"
                },
            );
            (attempt.await, prefix, (2, 2), branch)
        }
    };
    assert_eq!(Instant::now(), start);
    if publish_early && certified == seed {
        assert_eq!(
            reply,
            Err(if cut == Cut::ReadIndexIssued {
                unavailable()
            } else {
                ambiguous()
            })
        );
    } else if publish_early {
        assert_eq!(reply, Ok((ClientResponse::Stored, Some(certified.into()))));
    } else {
        assert_eq!(reply, Ok((ClientResponse::Stored, Some(certified.into()))));
        assert_eq!(backend.raft.partition_snapshot().unwrap().epoch, seed.epoch);
        start_wave(&mut cluster, &fixture.owner, unrelated);
    }
    let stages = read_path(&mut paths, BUDGET.as_micros() as u64);
    assert!(
        stages.contains(&branch),
        "{cut:?}, {publish_early}: {stages:?}"
    );
    if cut == Cut::BackupAck {
        assert!(stages.contains(&("backup", "confirmed")));
    }
    let installed = if certified != seed {
        (2, 2)
    } else if cut == Cut::OwnerDurable {
        (2, 1)
    } else if cut == Cut::BackupAck {
        (2, 2)
    } else {
        (1, 1)
    };
    assert_eq!(installs, installed);
    assert_eq!(install_counts(&fixture), installed);
    assert_eq!(messages.try_recv(), Err(mpsc::error::TryRecvError::Empty));
    let new_index = index + if certified == seed { 1 } else { 2 };
    assert_prefix_on_voters(&cluster, partition, new_index, Some(certified));
    let view = backend.raft.partition_snapshot().unwrap();
    assert_eq!(view.epoch.value(), seed.epoch.value() + 1);
    assert_eq!(view.term, before.term);
    let values: &[&[u8]] = if certified == seed {
        &[b"seed"]
    } else {
        &[b"seed", NEXT]
    };
    assert_history(&fixture, certified, values);
    backup::read_visible(
        &backend,
        &mut cluster,
        &mut messages,
        certified,
        values[values.len() - 1],
    )
    .await;
    eprintln!(
        "PLAN013 order owner={} cut={cut:?} publish={} branch={}/{} version={} installs={},{} index={new_index} epoch={} remaining_us={}",
        if leader { "leader" } else { "follower" },
        if publish_early { "early" } else { "deferred" },
        branch.0,
        branch.1,
        certified.version,
        installed.0,
        installed.1,
        view.epoch.value(),
        deadline.saturating_duration_since(Instant::now()).as_micros(),
    );
}

fn assert_history(fixture: &Fixture, prefix: PartitionValuePrefix, values: &[&[u8]]) {
    assert_eq!(
        fixture.owner.assert_put_history(prefix, values),
        fixture.transport.replicas[0].assert_put_history(prefix, values)
    );
}

fn read_path(
    paths: &mut mpsc::UnboundedReceiver<put_path::Path>,
    remaining_us: u64,
) -> Vec<(&'static str, &'static str)> {
    let path = paths.try_recv().expect("one completed owner path");
    assert!(paths.try_recv().is_err());
    let last = path.events.last().unwrap();
    assert_eq!(last.stage, "decision");
    assert_eq!(last.remaining_us, remaining_us);
    assert!(path
        .events
        .windows(2)
        .all(|pair| pair[0].remaining_us >= pair[1].remaining_us));
    path.events
        .into_iter()
        .map(|event| (event.stage, event.outcome))
        .collect()
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Interruption {
    Cancel,
    Deadline,
    LeaderTransfer,
    BackupFlushFailure,
}

#[tokio::test(start_paused = true)]
async fn plan013_drain_interruptions_preserve_confirmed_history_on_both_roles() {
    for leader in [false, true] {
        for interruption in [
            Interruption::Cancel,
            Interruption::Deadline,
            Interruption::LeaderTransfer,
            Interruption::BackupFlushFailure,
        ] {
            check_interruption(leader, interruption).await;
        }
    }
}

async fn check_interruption(leader: bool, interruption: Interruption) {
    let (group, seed) = seeded(leader).await;
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    let before = backend.raft.partition_snapshot().unwrap();
    let lost_backup = interruption == Interruption::BackupFlushFailure;
    if lost_backup {
        fixture.transport.hold.store(true, Ordering::Release);
        fixture.transport.replicas[0]
            .journal
            .before_next_flush(|| Err(CacheError::Backend("fixture backup flush failed".into())));
    } else {
        fixture.transport.hold_ack.store(true, Ordering::Release);
    }
    let request = ClientRequestEnvelope::new("plan013-interruption", put(NEXT));
    let deadline = Instant::now() + BUDGET;
    let (capture, mut paths) = mpsc::unbounded_channel();
    let mut attempt = Box::pin(put_path::CAPTURE.scope(
        capture,
        backend.write_at_proven(
            "tenant",
            &request,
            MAX_VALUE_BYTES,
            deadline,
            Some(seed.epoch),
        ),
    ));
    recovery::drive_read_index(attempt.as_mut(), &mut cluster, &mut messages, leader).await;
    tokio::select! {
        result = &mut attempt => panic!("completed before backup checkpoint: {result:?}"),
        entered = fixture.transport.entered.acquire() => entered.unwrap().forget(),
    }
    let installs = (2, if lost_backup { 1 } else { 2 });
    assert_eq!(install_counts(&fixture), installs);
    assert_prefix_on_voters(
        &cluster,
        fixture.partition,
        before.applied_index,
        Some(seed),
    );

    let decision = match interruption {
        Interruption::Cancel => {
            drop(attempt);
            fixture.transport.release.add_permits(1);
            ("decision", "cancelled")
        }
        Interruption::Deadline => {
            tokio::time::advance(BUDGET + Duration::from_millis(1)).await;
            assert_eq!(attempt.await, Err(ambiguous()));
            fixture.transport.release.add_permits(1);
            ("deadline", "expired")
        }
        Interruption::LeaderTransfer => {
            cluster
                .request_leadership_transfer(cluster.leader_id().unwrap(), 3)
                .unwrap();
            cluster.tick_node(3);
            assert_eq!(cluster.leader_id(), Some(3));
            let current = backend.raft.partition_snapshot().unwrap();
            assert_eq!(current.epoch, seed.epoch);
            assert!(current.term > before.term);
            fixture.transport.release.add_permits(1);
            assert_eq!(attempt.await, Err(ambiguous()));
            ("proposal", "refused")
        }
        Interruption::BackupFlushFailure => {
            fixture.transport.release.add_permits(1);
            assert_eq!(attempt.await, Err(ambiguous()));
            ("backup", "failed")
        }
    };
    let elapsed = interruption == Interruption::Deadline;
    assert_eq!(Instant::now() >= deadline, elapsed);
    let stages = read_path(
        &mut paths,
        if elapsed {
            0
        } else {
            BUDGET.as_micros() as u64
        },
    );
    assert!(stages.contains(&decision), "{stages:?}");
    assert!(!stages.contains(&("proposal", "admitted")));
    assert!(!stages.contains(&("certificate", "observed")));
    assert_eq!(
        stages.contains(&("backup", "confirmed")),
        interruption == Interruption::LeaderTransfer
    );
    assert!(messages.try_recv().is_err());
    assert!(fixture
        .owner
        .lane(fixture.partition)
        .unwrap()
        .writer
        .try_acquire()
        .is_ok());
    let after = backend.raft.partition_snapshot().unwrap();
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let active = backend.raft.partition_snapshot().unwrap();
    assert_prefix_on_voters(
        &cluster,
        fixture.partition,
        after.applied_index + 1,
        Some(seed),
    );
    assert_eq!(install_counts(&fixture), installs);
    assert_history(&fixture, seed, &[b"seed"]);
    eprintln!(
        "PLAN013 interruption owner={} case={interruption:?} publish=deferred branch={}/{} version={} installs={},{} index={} epoch={} remaining_us={}",
        if leader { "leader" } else { "follower" },
        decision.0,
        decision.1,
        seed.version,
        installs.0,
        installs.1,
        active.applied_index,
        active.epoch.value(),
        deadline.saturating_duration_since(Instant::now()).as_micros(),
    );
}
