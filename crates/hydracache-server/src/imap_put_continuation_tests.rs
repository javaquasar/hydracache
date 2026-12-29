use super::*;
#[cfg(feature = "od7-read-trace")]
use hydracache::{ClusterControlPlane, ClusterNodeId};
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter};

#[derive(Clone, Copy, Debug)]
enum Cut {
    Flush,
    Ack,
    Configuration,
    BackupBehind,
    BackupBehindAfterFlush,
}

#[cfg(feature = "od7-read-trace")]
fn event<'a>(path: &'a put_path::Path, stage: &str, outcome: &str) -> &'a put_path::Event {
    path.events
        .iter()
        .find(|event| event.stage == stage && event.outcome == outcome)
        .unwrap_or_else(|| panic!("missing {stage}/{outcome} in {:?}", path.events))
}

async fn before_proposal(cut: Cut) -> Result<AppliedOutcome, ClientErrorEnvelope> {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let before = backend.raft.partition_snapshot().unwrap();
    let ahead = matches!(cut, Cut::BackupBehind | Cut::BackupBehindAfterFlush);
    if ahead {
        cluster.filters().add_filter(
            RaftPacketFilter::new()
                .recv(3)
                .action(RaftFilterAction::Hold),
        );
    }
    if matches!(cut, Cut::BackupBehind) {
        start_wave_on_quorum(&mut cluster, &fixture.owner, unrelated);
    }
    if matches!(cut, Cut::Flush | Cut::BackupBehindAfterFlush) {
        // The journal runs its flush hook synchronously. Drive the real Raft
        // cluster there with the same already-open runtimes.
        let leader = cluster.node(1);
        let follower = cluster.node(2);
        let backup = cluster.node(3);
        let owner = fixture.owner.clone();
        fixture.owner.journal.before_next_flush(move || {
            let view = leader.partition_snapshot().unwrap();
            let roles = owner.placement(&view, unrelated).unwrap();
            let epoch = ClusterEpoch::new(view.epoch.value() + 1);
            let command = hydracache::PrimaryRebalanceCommand::Start {
                id: epoch,
                scope: [4; 32],
                sync_backups: 1,
                tasks: vec![hydracache::PrimaryTransferTask {
                    partition: unrelated,
                    source: roles.primary,
                    target: roles.backups[0].clone(),
                    recovery: false,
                }],
            };
            leader.propose_primary_rebalance(command).unwrap();
            let mut queue = std::collections::VecDeque::from(leader.take_outbound_messages());
            while let Some(packet) = queue.pop_front() {
                let target = match packet.decode().unwrap().to {
                    1 => &leader,
                    2 => &follower,
                    3 if !ahead => &backup,
                    3 => continue,
                    id => panic!("unexpected voter {id}"),
                };
                queue.extend(target.step(packet).unwrap());
            }
            assert_eq!(follower.partition_snapshot().unwrap().epoch, epoch);
            Ok(())
        });
    }
    let hold_ack = matches!(cut, Cut::Ack | Cut::Configuration);
    fixture
        .transport
        .hold_ack
        .store(hold_ack, Ordering::Release);
    let input = ClientRequestEnvelope::new("plan027", put(b"new"));
    let deadline = Instant::now() + WRITE_WAIT;
    let op = backend.write_at_proven("tenant", &input, 1024, deadline, None);
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let op = put_path::CAPTURE.scope(capture, op);
    let mut op = std::pin::pin!(op);
    if hold_ack {
        drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("before backup ACK: {reply:?}"),
                    permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
                }
            }),
        )
        .await;
        if matches!(cut, Cut::Ack) {
            start_wave(&mut cluster, &fixture.owner, unrelated);
        } else {
            cluster.propose_remove_voter(1, 3).unwrap();
            cluster.tick_node(1);
            assert_eq!(
                backend.raft.partition_snapshot().unwrap().epoch,
                before.epoch
            );
        }
        fixture.transport.release.add_permits(1);
    }
    let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
    let owner = backend.raft.partition_snapshot().unwrap();
    let backup = cluster.node(3).partition_snapshot().unwrap();
    assert!(Instant::now() < deadline);
    eprintln!("{cut:?} before={:?} owner={:?}/{}/{} backup={:?}/{}/{} owner_applies={} backup_applies={} ACK={:?} reply={reply:?}", before.epoch, owner.epoch, owner.applied_index, owner.commit_index, backup.epoch, backup.applied_index, backup.commit_index, fixture.owner.owner_applies(), fixture.transport.replicas[0].replica_applies(), fixture.transport.acks.lock().unwrap());
    #[cfg(feature = "od7-read-trace")]
    {
        let path = paths.try_recv().unwrap();
        if matches!(cut, Cut::Flush | Cut::BackupBehindAfterFlush) {
            event(&path, "local_flush", "durable");
            let refusal = event(&path, "local_authority", "refused");
            assert_eq!(refusal.epoch, Some(before.epoch.value() + 1));
            assert!(path.fence_refusal.unwrap().epoch_changed);
            assert!(fixture.transport.last.lock().unwrap().is_none());
            assert!(path.replica_acks.is_empty());
            assert!(!path.events.iter().any(|event| event.stage == "backup"));
        }
        if hold_ack {
            event(&path, "backup", "confirmed");
            let [ack] = path.replica_acks.as_slice() else {
                panic!("expected one exact ACK: {:?}", path.replica_acks);
            };
            let apply = fixture.transport.last.lock().unwrap();
            let apply = apply.as_ref().unwrap();
            assert_eq!(ack.version, apply.version);
            assert_eq!(ack.replica, (&apply.target).into());
            assert_eq!(
                serde_json::to_value(ack.prefix).unwrap(),
                serde_json::to_value(super::super::super::confirmation_trace::Prefix::from(
                    apply.mutation.certificate()
                ))
                .unwrap()
            );
            let refusal = event(&path, "proposal", "refused");
            let same_epoch = matches!(cut, Cut::Configuration);
            assert_eq!(path.start_epoch, Some(before.epoch.value()));
            assert_eq!(refusal.term, Some(before.term));
            assert_eq!(
                refusal.epoch,
                Some(before.epoch.value() + u64::from(!same_epoch))
            );
            let fence = path.fence_refusal.unwrap();
            assert_eq!(fence.epoch_changed, !same_epoch);
            assert_eq!(fence.configuration_changed, same_epoch);
            assert!(!fence.precondition);
            assert!(!path.events.iter().any(|event| {
                (event.stage, event.outcome) == ("proposal", "admitted")
                    || event.stage == "certificate"
            }));
        }
    }
    if ahead {
        assert_eq!(owner.epoch.value(), backup.epoch.value() + 1);
        assert_eq!(fixture.transport.replicas[0].replica_applies(), 0);
        let last = fixture.transport.last.lock().unwrap();
        if matches!(cut, Cut::BackupBehind) {
            assert_eq!(last.as_ref().unwrap().epoch(), owner.epoch.value());
        } else {
            assert!(
                last.is_none(),
                "the stale local fence must precede ReplicaApply"
            );
        }
    }
    reply
}

fn start_wave_on_quorum(
    cluster: &mut RuntimeRaftCluster,
    owner: &ValueReplica,
    unrelated: PartitionId,
) {
    let epoch = super::super::route_fixture::propose_wave(cluster, owner, unrelated);
    cluster.tick_node(1);
    for node in [1, 2] {
        assert_eq!(
            cluster.node(node).partition_snapshot().unwrap().epoch,
            epoch
        );
    }
    assert_ne!(cluster.node(3).partition_snapshot().unwrap().epoch, epoch);
}

#[tokio::test(start_paused = true)]
async fn plan027_current_epoch_after_local_flush() {
    assert_eq!(before_proposal(Cut::Flush).await, Err(ambiguous()));
}

#[tokio::test(start_paused = true)]
async fn plan027_current_epoch_after_exact_ack() {
    assert_eq!(before_proposal(Cut::Ack).await, Err(ambiguous()));
}

#[tokio::test(start_paused = true)]
async fn plan027_current_configuration_before_first_proposal() {
    assert_eq!(before_proposal(Cut::Configuration).await, Err(ambiguous()));
}

#[tokio::test(start_paused = true)]
async fn plan027_current_backup_one_epoch_behind_before_apply() {
    assert_eq!(before_proposal(Cut::BackupBehind).await, Err(ambiguous()));
}

#[tokio::test(start_paused = true)]
async fn plan027_current_backup_one_epoch_behind_at_local_fence() {
    assert_eq!(
        before_proposal(Cut::BackupBehindAfterFlush).await,
        Err(ambiguous())
    );
}

#[tokio::test(start_paused = true)]
async fn plan027_current_route_advanced_before_initial_issue() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let before = backend.raft.partition_snapshot().unwrap();
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let after = backend.raft.partition_snapshot().unwrap();
    assert_eq!(after.term, before.term);
    assert_eq!(after.epoch.value(), before.epoch.value() + 1);
    let input = ClientRequestEnvelope::new("route-advanced", put(b"new"));
    let deadline = Instant::now() + WRITE_WAIT;
    let op = backend.write_at_proven("tenant", &input, 1024, deadline, Some(before.epoch));
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let op = put_path::CAPTURE.scope(capture, op);
    let reply = drive(&mut cluster, &mut messages, std::pin::pin!(op)).await;
    assert!(Instant::now() < deadline);
    assert_eq!(fixture.owner.owner_applies(), 0);
    #[cfg(feature = "od7-read-trace")]
    {
        let path = paths.try_recv().unwrap();
        let completed = event(&path, "read_index", "completed");
        assert_eq!(
            (completed.term, completed.epoch),
            (Some(after.term), Some(after.epoch.value()))
        );
        assert!(path.proof_context.is_some());
        event(&path, "prepare", "route_epoch_refused");
        assert!(!path
            .events
            .iter()
            .any(|event| event.stage == "local_install"));
    }
    assert_eq!(reply, Err(before_apply()));
}

async fn joint_commit(
    put_first: bool,
    transitions: usize,
) -> Result<AppliedOutcome, ClientErrorEnvelope> {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let seed = ClientRequestEnvelope::new("seed", put(b"seed"));
    let seed = backend.write_at_proven("tenant", &seed, 1024, Instant::now() + WRITE_WAIT, None);
    drive(&mut cluster, &mut messages, std::pin::pin!(seed))
        .await
        .unwrap();
    cluster.tick_node(1);
    let before = backend.raft.partition_snapshot().unwrap();
    assert_eq!(before.applied_index, before.commit_index);
    let prior = before.value_prefixes[&fixture.partition];
    let (checkpoint, release) = fixture.owner.pause_put_reply();
    let input = ClientRequestEnvelope::new("joint", put(b"new"));
    let deadline = Instant::now() + WRITE_WAIT;
    let op = backend.write_at_proven("tenant", &input, 1024, deadline, None);
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let op = put_path::CAPTURE.scope(capture, op);
    let mut op = std::pin::pin!(op);
    let prefix = drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = &mut op => panic!("completed before proposal: {reply:?}"),
                prefix = checkpoint => prefix.unwrap(),
            }
        }),
    )
    .await;
    let outbound = backend.raft.take_outbound_messages();
    assert_eq!(outbound.len(), 1);
    let proposal = outbound[0].decode().unwrap();
    assert_eq!(proposal.get_msg_type(), MessageType::MsgPropose);
    assert_eq!((proposal.from, proposal.to), (2, 1));
    let filters = cluster.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .recv(1)
            .message_type(MessageType::MsgAppendResponse)
            .action(RaftFilterAction::Hold),
    );
    let start = |cluster: &mut RuntimeRaftCluster| {
        super::super::route_fixture::propose_wave(cluster, &fixture.owner, unrelated)
    };
    let first_epoch = if put_first {
        cluster.drain_until_idle(outbound);
        start(&mut cluster)
    } else {
        let epoch = start(&mut cluster);
        cluster.drain_until_idle(outbound);
        epoch
    };
    assert_eq!(
        cluster.node(1).partition_snapshot().unwrap().applied_index,
        before.applied_index
    );
    let end = before.applied_index + 2;
    let covering = filters
        .release_held()
        .into_iter()
        .find(|packet| {
            let wire = packet.decode().unwrap();
            wire.from == 2 && !wire.reject && wire.index == end
        })
        .expect("one ACK covers both P and Start");
    filters.recover();
    cluster.drain_until_idle([covering]);
    cluster.tick_node(1);
    let expected = if put_first { prefix } else { prior };
    for node in 1..=3 {
        let cut = cluster.node(node).partition_snapshot().unwrap();
        assert_eq!(
            (cut.applied_index, cut.commit_index, cut.epoch),
            (end, end, first_epoch)
        );
        assert_eq!(cut.value_prefixes[&prefix.partition], expected);
    }
    let applied = fixture.transport.last.lock().unwrap().clone().unwrap();
    assert_eq!(applied.mutation.certificate(), prefix);
    assert_eq!(
        fixture
            .transport
            .acks
            .lock()
            .unwrap()
            .last()
            .unwrap()
            .prefix,
        prefix
    );
    let history: &[&[u8]] = if put_first {
        &[b"seed", b"new"]
    } else {
        &[b"seed"]
    };
    for copy in [&fixture.owner, &fixture.transport.replicas[0]] {
        assert_eq!(
            copy.assert_put_history(expected, history),
            fixture.owner.assert_put_history(expected, history)
        );
        if !put_first {
            assert!(copy.journal.has_pending(&applied.mutation).unwrap());
        }
    }
    let leader = cluster.node(1);
    for i in 1..transitions {
        if i % 2 == 1 {
            let view = leader.partition_snapshot().unwrap();
            leader
                .propose_primary_rebalance(hydracache::PrimaryRebalanceCommand::Cancel {
                    id: view.primary_rebalance.unwrap().id,
                    at_epoch: view.epoch,
                })
                .unwrap();
            cluster.drain_until_idle(leader.take_outbound_messages());
        } else {
            start(&mut cluster);
        }
        cluster.tick_node(1);
    }
    let cut = backend.raft.partition_snapshot().unwrap();
    assert_eq!(cut.epoch.value(), prefix.epoch.value() + transitions as u64);
    assert_eq!(cut.value_prefixes[&prefix.partition], expected);
    release.send(()).unwrap();
    let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
    assert!(Instant::now() < deadline);
    assert_single_prefix_proposal(&cluster, prefix);
    #[cfg(feature = "od7-read-trace")]
    if !put_first {
        let path = paths.try_recv().unwrap();
        event(&path, "certificate", "epoch_changed_without_exact");
        let path = serde_json::to_value(path).unwrap();
        let continuity = &path["continuity"];
        assert_eq!(continuity["candidate_refusal"], "effect_mismatch");
        assert_eq!(
            continuity["registration"]["cut"]["epoch"],
            prefix.epoch.value()
        );
        assert_eq!(continuity["revocation"]["reason"], "epoch_before_effect");
        assert_eq!(continuity["revocation"]["cut"]["index"], end - 1);
    }
    eprintln!("put_first={put_first} term={} leader=1 indices={}..={end} after={}/{} prior={prior:?} P={prefix:?} certified={expected:?} wave={:?} remaining={:?} reply={reply:?}", cut.term, end - 1, cut.applied_index, cut.commit_index, cut.primary_rebalance.as_ref().map(|wave| wave.id), deadline - Instant::now());
    reply
}

#[tokio::test(start_paused = true)]
async fn plan027_current_joint_commit_orders() {
    assert!(joint_commit(true, 1).await.is_ok());
    assert_eq!(joint_commit(false, 1).await, Err(ambiguous()));
}

#[tokio::test(start_paused = true)]
async fn plan027_current_five_disjoint_transitions() {
    assert!(joint_commit(true, 5).await.is_ok());
    assert_eq!(joint_commit(false, 5).await, Err(ambiguous()));
}

#[cfg(feature = "od7-read-trace")]
async fn exact_leave(
    order: Option<bool>,
    owner_leads: bool,
    block_watch: bool,
    remove_leader: bool,
    expire: bool,
) -> (Result<AppliedOutcome, ClientErrorEnvelope>, put_path::Path) {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    let leader = if owner_leads { 2 } else { 3 };
    cluster.request_leadership_transfer(1, leader).unwrap();
    cluster.tick_node(leader);
    assert_eq!(cluster.leader_id(), Some(leader));
    let blocked = block_watch.then(|| {
        backend
            .watch_put_route(fixture.partition)
            .unwrap()
            .1
            .unwrap()
    });
    let before = backend.raft.partition_snapshot().unwrap();
    assert_eq!(before.applied_index, before.commit_index);
    let (checkpoint, release) = fixture.owner.pause_put_reply();
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    let (read_capture, mut reads) = tokio::sync::mpsc::unbounded_channel();
    let request = ClientRequestEnvelope::new("plan027-c", put(b"exact"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut op = std::pin::pin!(put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(
            read_capture,
            backend.write_at_proven("tenant", &request, 1024, deadline, None),
        ),
    ));
    let prefix = drive(&mut cluster, &mut messages, std::pin::pin!(async { tokio::select! { result = &mut op => panic!("completed before proposal: {result:?}"), prefix = checkpoint => prefix.unwrap(), } })).await;
    cluster.drain_until_idle(backend.raft.take_outbound_messages());
    cluster.tick_node(leader);
    let exact = backend.raft.partition_snapshot().unwrap();
    assert_eq!(exact.value_prefixes[&prefix.partition], prefix);
    assert_eq!(exact.applied_index, before.applied_index + 1);
    let placement = fixture.owner.placement(&exact, prefix.partition).unwrap();
    let outside = ClusterNodeId::from("a");
    assert_ne!(placement.primary.node, outside);
    assert_ne!(placement.backups[0].node, outside);
    if order != Some(true) {
        cluster.propose_remove_voter(leader, 1).unwrap();
        cluster.tick_node(leader);
        assert_eq!(
            backend.raft.partition_snapshot().unwrap().epoch,
            exact.epoch
        );
    }
    if order.is_some() {
        let runtime = cluster.node(leader);
        let generation = exact
            .members
            .iter()
            .find(|member| member.node_id == outside)
            .unwrap()
            .generation;
        let mut leave = std::pin::pin!(runtime.leave(&outside, generation));
        assert!(futures_util::poll!(leave.as_mut()).is_pending());
        cluster.drain_until_idle(runtime.take_outbound_messages());
        assert!(leave.await.unwrap().is_some());
        cluster.tick_node(leader);
    }
    if order == Some(true) {
        cluster.propose_remove_voter(leader, 1).unwrap();
        cluster.tick_node(leader);
    }
    let after = backend.raft.partition_snapshot().unwrap();
    assert_eq!(after.term, before.term);
    let mut voters = backend.raft.voter_ids().unwrap();
    voters.sort_unstable();
    assert_eq!(voters, vec![2, 3]);
    assert_eq!(cluster.leader_id(), Some(leader));
    assert_eq!(
        after.epoch.value(),
        before.epoch.value() + u64::from(order.is_some())
    );
    assert_eq!(
        after.applied_index,
        exact.applied_index + 1 + u64::from(order.is_some())
    );
    assert_eq!(after.applied_index, after.commit_index);
    assert_eq!(after.value_prefixes[&prefix.partition], prefix);
    let current = fixture.owner.placement(&after, prefix.partition).unwrap();
    assert_eq!(
        (current.primary, current.backups),
        (placement.primary, placement.backups)
    );
    if remove_leader {
        cluster.propose_remove_voter(leader, leader).unwrap();
        cluster.tick_node(leader);
        assert!(!backend.raft.voter_ids().unwrap().contains(&leader));
    }
    assert!(Instant::now() < deadline);
    if expire {
        tokio::time::advance(deadline - Instant::now()).await;
    }
    release.send(()).unwrap();
    let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
    let path = paths.try_recv().unwrap();
    if let [attempt] = path.confirmations.as_slice() {
        let issued = std::iter::from_fn(|| reads.try_recv().ok())
            .filter(|row| row["stage"] == "issued")
            .collect::<Vec<_>>();
        let [initial, confirmation] = issued.as_slice() else {
            panic!("expected the initial and confirmation reads: {issued:?}");
        };
        assert_eq!(initial["context"].as_str(), path.proof_context.as_deref());
        assert_eq!(confirmation["context"].as_str(), attempt.context.as_deref());
        assert_eq!(
            confirmation["authority"]["configuration_index"].as_u64(),
            attempt.configuration_index
        );
    }
    eprintln!("leave_first={order:?} owner_leads={owner_leads} block_watch={block_watch} term={} leader={leader} P={prefix:?} exact={} after={} reply={reply:?} path={}", after.term, exact.applied_index, after.applied_index, serde_json::to_string(&path).unwrap());
    drop(blocked);
    (reply, path)
}

#[cfg(feature = "od7-read-trace")]
async fn assert_confirmed_in_new_configuration(order: Option<bool>) {
    for owner_leads in [false, true] {
        let (reply, path) = exact_leave(order, owner_leads, false, false, false).await;
        let [attempt] = path.confirmations.as_slice() else {
            panic!("expected a fresh confirmation in the new configuration, reply={reply:?}");
        };
        let decision = attempt.decision.as_ref().expect("confirmation decision");
        assert_eq!(Some(decision.term), path.start_term);
        assert_eq!(decision.leader, if owner_leads { 2 } else { 3 });
        assert_eq!(
            attempt.epoch,
            attempt.install_epoch + u64::from(order.is_some())
        );
        assert_eq!(
            decision.configuration_index,
            attempt.effect_index + if order == Some(true) { 2 } else { 1 }
        );
        assert_eq!(
            attempt.configuration_index,
            Some(decision.configuration_index)
        );
        assert!(attempt.candidate_index >= decision.configuration_index);
        assert!(attempt.proof_index.unwrap() >= attempt.candidate_index);
        assert_eq!(decision.applied, decision.commit);
        assert!(decision.applied >= attempt.proof_index.unwrap());
        assert!(decision.remaining_ns > 0);
        assert_ne!(
            attempt.context.as_deref().expect("confirmation context"),
            path.proof_context.as_deref().expect("initial context")
        );
        assert_eq!(attempt.probes.len(), 1);
        assert!(matches!(
            attempt.probes[0].response,
            Some(super::super::super::confirmation_trace::ProbeResponse::Echo { .. })
        ));
        assert_eq!(
            attempt.outcome,
            super::super::super::confirmation_trace::Outcome::Confirmed
        );
        assert_eq!(reply.unwrap().0, ClientResponse::Stored);
    }
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_exact_leave_then_remove_voter() {
    assert_confirmed_in_new_configuration(Some(true)).await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_exact_remove_voter_then_leave() {
    assert_confirmed_in_new_configuration(Some(false)).await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_configuration_only_requires_new_confirmation() {
    assert_confirmed_in_new_configuration(None).await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_configuration_only_keeps_ordinary_reply_without_watch() {
    let (reply, path) = exact_leave(None, false, true, false, false).await;
    assert_eq!(reply.unwrap().0, ClientResponse::Stored);
    assert!(path.confirmations.is_empty());
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_trace_distinguishes_missing_watch_and_revocation() {
    let (missing_reply, missing) = exact_leave(Some(true), false, true, false, false).await;
    let (revoked_reply, revoked) = exact_leave(Some(true), false, false, true, false).await;
    assert_eq!(missing_reply, Err(ambiguous()));
    assert_eq!(revoked_reply, Err(ambiguous()));
    event(&missing, "certificate", "epoch_changed_exact");
    let missing = serde_json::to_value(missing).unwrap();
    assert_eq!(missing["continuity"]["candidate_refusal"], "missing_watch");
    assert!(missing["continuity"]["registration"].is_null());
    let revoked = serde_json::to_value(revoked).unwrap();
    assert_eq!(revoked["continuity"]["candidate_refusal"], "revoked");
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_trace_keeps_routed_watch_on_early_refusal() {
    let Group {
        fixture, backend, ..
    } = Group::new().await;
    let partition = fixture.partition;
    let (route, watch) = backend.watch_put_route(partition).unwrap();
    assert!(watch.is_some());
    let _writer = fixture
        .owner
        .lane(partition)
        .unwrap()
        .writer
        .try_acquire()
        .unwrap();
    let request = ClientRequestEnvelope::new("busy", put(b"new"));
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    let result = put_path::CAPTURE
        .scope(
            capture,
            backend.write_at_forwarded_put(
                "tenant",
                &request,
                1024,
                Instant::now() + WRITE_WAIT,
                route.epoch,
                watch,
            ),
        )
        .await;
    assert_eq!(result, Err(before_apply()));
    let path = paths.try_recv().unwrap();
    event(&path, "owner", "partition_busy");
    let path = serde_json::to_value(path).unwrap();
    assert_eq!(
        path["continuity"]["registration"]["cut"]["epoch"],
        route.epoch.value()
    );
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_trace_records_reused_pending_exclusion() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let request = ClientRequestEnvelope::new("reuse", put(b"same"));
    let deadline = Instant::now() + WRITE_WAIT;
    let invoke = || backend.write_at_proven("tenant", &request, 1024, deadline, None);
    let (checkpoint, release) = fixture.owner.pause_put_reply();
    let mut first = Box::pin(invoke());
    let prefix = drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                result = &mut first => panic!("completed before first proposal: {result:?}"),
                prefix = checkpoint => prefix.unwrap(),
            }
        }),
    )
    .await;
    drop(first);
    drop(release);
    let unsent = backend.raft.take_outbound_messages();
    assert_eq!(unsent.len(), 1);
    assert_eq!(
        unsent[0].decode().unwrap().get_msg_type(),
        MessageType::MsgPropose
    );
    assert!(!backend
        .raft
        .partition_snapshot()
        .unwrap()
        .value_prefixes
        .contains_key(&prefix.partition));

    let (checkpoint, release) = fixture.owner.pause_put_reply();
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    let mut retry = std::pin::pin!(put_path::CAPTURE.scope(capture, invoke()));
    let retried = drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                result = &mut retry => panic!("completed before retry proposal: {result:?}"),
                prefix = checkpoint => prefix.unwrap(),
            }
        }),
    )
    .await;
    assert_eq!(retried, prefix);
    assert!(
        backend
            .watch_put_route(prefix.partition)
            .unwrap()
            .1
            .is_some(),
        "the retry must have released its guard by the proposal"
    );
    cluster.drain_until_idle(backend.raft.take_outbound_messages());
    cluster.tick_node(1);
    start_wave(&mut cluster, &fixture.owner, unrelated);
    assert_eq!(
        backend.raft.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
        prefix
    );
    release.send(()).unwrap();
    assert_eq!(
        drive(&mut cluster, &mut messages, retry.as_mut()).await,
        Err(ambiguous())
    );
    let path = paths.try_recv().unwrap();
    event(&path, "certificate", "epoch_changed_exact");
    assert!(path.confirmations.is_empty());
    let path = serde_json::to_value(path).unwrap();
    assert_eq!(path["continuity"]["candidate_refusal"], "reused_pending");
    assert_eq!(
        path["continuity"]["registration"]["cut"]["epoch"],
        prefix.epoch.value()
    );
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_trace_records_configuration_revocation_before_candidate() {
    let (_, path) = exact_leave(Some(false), false, false, true, false).await;
    assert!(path.confirmations.is_empty());
    assert_eq!(
        serde_json::to_value(path).unwrap()["continuity"]["revocation"]["reason"],
        "configuration_changed"
    );
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_trace_distinguishes_deadline_from_revocation() {
    let (reply, path) = exact_leave(Some(true), false, false, false, true).await;
    assert_eq!(reply, Err(ambiguous()));
    assert!(path.confirmations.is_empty());
    let path = serde_json::to_value(path).unwrap();
    assert_eq!(path["decision_remaining_ns"], 0);
    assert_eq!(path["continuity"]["candidate_refusal"], "deadline_expired");
    assert!(path["continuity"]["revocation"].is_null());
}
