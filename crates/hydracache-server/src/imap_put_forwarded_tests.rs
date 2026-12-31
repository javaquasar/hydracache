use super::super::transitions::{assert_read, membership};
use super::*;
use pending::journal_cost::{Cost, COST};
use std::cell::Cell;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Schedule {
    Flush,
    Ack,
    Configuration,
    BackupBehind,
    OwnPartition,
    CorruptAck,
    ReplacementFlushFails,
    MissingWatch,
    ConfirmationElection,
    SourceLeaves,
    SourceGeneration,
    SourceReadmission,
    Ordinary { pinned: bool },
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_reinstall_keeps_both_deadlines() {
    installed(Schedule::Flush, 1, false).await;
    installed(Schedule::Ack, 2, true).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_configuration_before_proposal() {
    installed(Schedule::Configuration, 1, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_installed_leader_transfer() {
    installed_leadership_transfer_via(InstalledSchedule::BothBackups, true).await;
    installed_leadership_transfer_via(InstalledSchedule::Uncommitted, true).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_backup_catches_up() {
    installed(Schedule::BackupBehind, 2, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_drain_proposal_dropped() {
    drain_proposal_dropped(true).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_confirmation_survives_election() {
    installed(Schedule::ConfirmationElection, 2, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_redelivery_then_reinstall() {
    for lost in [false, true] {
        proposed_leadership_transfer_via(ProposedSchedule::RedeliveryThenReinstall { lost }, true)
            .await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_outside_source_lost_after_effect() {
    installed(Schedule::SourceLeaves, 1, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_outside_source_generation_changes_after_effect() {
    installed(Schedule::SourceGeneration, 1, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_outside_source_cannot_rejoin_same_generation() {
    installed(Schedule::SourceReadmission, 1, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_redelivery_delivery_order() {
    use ProposedSchedule::*;
    for schedule in [
        RedeliverOldFirst,
        RedeliverNewFirst,
        RedeliverTogether,
        EffectWhileReading,
        LoseFirstRead,
        LoseBoth,
    ] {
        proposed_leadership_transfer_via(schedule, true).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_rejects_stale_evidence() {
    installed(Schedule::OwnPartition, 1, false).await;
    installed(Schedule::CorruptAck, 2, false).await;
    installed(Schedule::ReplacementFlushFails, 1, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_requires_fresh_install() {
    installed(Schedule::MissingWatch, 1, false).await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_forwarded_rechecks_origin_under_fence() {
    use crate::imap_hc2_route::ROUTE_PROFILE;

    #[derive(Debug, PartialEq, Eq)]
    enum Cut {
        BeforePrepare,
        AfterAck,
        AfterEpoch,
    }

    for cut in [Cut::BeforePrepare, Cut::AfterAck, Cut::AfterEpoch] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let raft = backend.raft.clone();
        let before = raft.partition_snapshot().unwrap();
        let (dispatcher, bridge) = dispatcher_for_put(
            backend,
            Some((cluster.node(3), fixture.transport.replicas[0].clone())),
        );
        let profile = deadline_profile();
        let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
        let active = Arc::new(RoutedValueBackend::new(
            fixture.backend.clone(),
            profile.clone(),
            1024,
        ));
        let mut denied = profile;
        if cut == Cut::AfterEpoch {
            denied.tenant = "other-tenant".into();
        } else {
            denied.client_cert_sha256 = "b".repeat(64);
        }
        let denied = Arc::new(RoutedValueBackend::new(
            fixture.backend.clone(),
            denied,
            1024,
        ));
        let (authorize, state) = tokio::sync::watch::channel(active);
        let deadline = Instant::now() + WRITE_WAIT;
        let mut op = std::pin::pin!(ROUTE_PROFILE.scope(state, async {
            dispatcher
                .dispatch_verified_request_with_deadline(
                    &identity,
                    ClientRequestEnvelope::new("forwarded-revoke-profile", put(b"new")),
                    Some(deadline),
                )
                .await
                .result
        }));
        let (_, initial) = hold_round(&mut cluster, op.as_mut(), &mut messages, false).await;
        if cut == Cut::BeforePrepare {
            authorize.send(denied).unwrap();
            cluster.drain_until_idle(initial);
        } else {
            fixture.transport.hold_ack.store(true, Ordering::Release);
            cluster.drain_until_idle(initial);
            tokio::select! {
                reply = &mut op => panic!("completed before the original ACK: {reply:?}"),
                permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
            }
            assert_eq!(fixture.owner.owner_applies(), 1);
            if cut == Cut::AfterEpoch {
                start_wave(&mut cluster, &fixture.owner, unrelated);
            }
            authorize.send(denied).unwrap();
            fixture.transport.hold_ack.store(false, Ordering::Release);
            fixture.transport.release.add_permits(1);
        }
        let result = drive(&mut cluster, &mut messages, op.as_mut()).await;
        assert_eq!(
            result,
            Err(if cut == Cut::BeforePrepare {
                before_apply()
            } else {
                ambiguous()
            }),
            "{cut:?}",
        );
        assert!(Instant::now() < deadline);
        assert_eq!(bridge.unwrap().calls.load(Ordering::Relaxed), 1);
        assert_eq!(
            fixture.owner.owner_applies(),
            u64::from(cut != Cut::BeforePrepare)
        );
        assert_eq!(
            raft.partition_snapshot().unwrap().value_prefixes,
            before.value_prefixes
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_deadline_edges() {
    use crate::imap_hc2_route::OwnerCall;

    for offset in [-1, 0, 1] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let raft = backend.raft.clone();
        let before = raft.partition_snapshot().unwrap();
        let source = &fixture.transport.replicas[0].local;
        let profile = deadline_profile();
        let call: OwnerCall = serde_json::from_value(serde_json::json!({
            "version": 1,
            "source": source,
            "target": fixture.owner.local,
            "epoch": before.epoch,
            "partition": fixture.partition,
            "principal": profile.principal(),
            "tenant": "tenant",
            "expires_at_ms": u64::MAX,
            "envelope": ClientRequestEnvelope::new("forwarded-owner-deadline", put(b"new"))
        }))
        .unwrap();
        let owner = RoutedValueBackend::new(Arc::new(backend), profile, 1024);
        let deadline = Arc::new(std::sync::OnceLock::new());
        let (checkpoint, release) = fixture.owner.pause_put_reply();
        fixture.transport.hold_ack.store(true, Ordering::Release);
        let mut op = Box::pin(CAPTURE_PUT_DEADLINE.scope(
            deadline.clone(),
            owner.receive(source.node.as_str(), before.epoch.value(), call),
        ));
        drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("completed before initial ACK: {:?}", reply.outcome),
                    permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
                }
            }),
        )
        .await;
        let captured = *deadline.get().unwrap();
        start_wave(&mut cluster, &fixture.owner, unrelated);
        fixture.transport.hold_ack.store(false, Ordering::Release);
        fixture.transport.release.add_permits(1);
        let prefix = drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("completed before replacement P': {:?}", reply.outcome),
                    prefix = checkpoint => prefix.unwrap(),
                }
            }),
        )
        .await;
        cluster.drain_until_idle(raft.take_outbound_messages());
        cluster.tick_node(1);
        assert_eq!(
            raft.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
            prefix
        );
        assert_eq!(prefix.epoch.value(), before.epoch.value() + 1);
        let edge =
            (captured - Duration::from_millis(1)) + Duration::from_millis((offset + 1) as u64);
        tokio::time::advance(edge - Instant::now()).await;
        release.send(()).unwrap();
        assert_eq!(
            op.await.outcome,
            if offset < 0 {
                Ok(ClientResponse::Stored)
            } else {
                Err(ambiguous())
            },
            "owner D{offset:+} ms"
        );
        assert_single_prefix_proposal(&cluster, prefix);
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_cancel_releases_resources() {
    for cancel_after_replacement in [false, true] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let partition = fixture.partition;
        let raft = backend.raft.clone();
        let (dispatcher, bridge) = dispatcher_for_put(
            backend,
            Some((cluster.node(3), fixture.transport.replicas[0].clone())),
        );
        let profile = deadline_profile();
        let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
        let mut op = Box::pin(async {
            dispatcher
                .dispatch_verified_request_with_deadline(
                    &identity,
                    ClientRequestEnvelope::new("forwarded-cancel", put(b"cancelled")),
                    Some(Instant::now() + WRITE_WAIT),
                )
                .await
                .result
        });
        let (_, initial) = hold_round(&mut cluster, op.as_mut(), &mut messages, false).await;
        if cancel_after_replacement {
            fixture.transport.hold_ack.store(true, Ordering::Release);
            cluster.drain_until_idle(initial);
            for attempt in 0..2 {
                drive(
                    &mut cluster,
                    &mut messages,
                    std::pin::pin!(async {
                        tokio::select! {
                            reply = &mut op => panic!("completed before ACK {attempt}: {reply:?}"),
                            permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
                        }
                    }),
                )
                .await;
                if attempt == 0 {
                    start_wave(&mut cluster, &fixture.owner, unrelated);
                    fixture.transport.release.add_permits(1);
                }
            }
            assert_eq!(fixture.owner.owner_applies(), 2);
        } else {
            assert_eq!(fixture.owner.owner_applies(), 0);
        }
        drop(op);
        assert_eq!(bridge.unwrap().calls.load(Ordering::Relaxed), 1);
        assert!(!raft
            .partition_snapshot()
            .unwrap()
            .value_prefixes
            .contains_key(&partition));
        let lane = fixture.owner.lane(partition).unwrap();
        assert!(lane.writer.try_acquire().is_ok());
        assert!(lane.storage.try_lock().is_ok());
        assert_eq!(fixture.owner.writes.available_permits(), MAX_WRITES);
        assert!(raft
            .watch_put_with_leader_if(
                partition,
                &fixture.owner.local,
                fixture.owner.replication.sync_backups,
                |_, _| true,
            )
            .unwrap()
            .1
            .is_some());
        let reads: Vec<_> = (0..256)
            .map(|_| raft.begin_read_index().unwrap().0)
            .collect();
        assert!(matches!(
            raft.begin_read_index(),
            Err(hydracache_cluster_raft::RaftReadIndexError::Busy)
        ));
        drop(reads);
        eprintln!("forwarded cancellation after replacement={cancel_after_replacement} restored ReadIndex slots=256");
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_ordinary_put_cost_is_unchanged() {
    for (backups, pinned) in [(0, false), (1, false), (1, true), (2, false), (2, true)] {
        for owner_leads in [false, true] {
            installed(Schedule::Ordinary { pinned }, backups, owner_leads).await;
        }
    }
}

async fn installed(schedule: Schedule, backups: usize, owner_leads: bool) {
    let mut group = Group::with_backup_count(backups, |member, replication| {
        replica(member, replication, scope)
    })
    .await;
    if matches!(schedule, Schedule::Ordinary { pinned: true }) {
        group.pin_original_placement();
    }
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = group;
    if owner_leads {
        cluster.request_leadership_transfer(1, 2).unwrap();
        cluster.tick_node(2);
    }
    let leader = cluster.leader_id().unwrap();
    let partition = fixture.partition;
    let raft = backend.raft.clone();
    let seeded = matches!(schedule, Schedule::OwnPartition | Schedule::Ack);
    if seeded {
        let seed = ClientRequestEnvelope::new("forwarded-predecessor", put(b"prior"));
        let op = backend.write_at_proven("tenant", &seed, 1024, Instant::now() + WRITE_WAIT, None);
        assert_eq!(
            drive(&mut cluster, &mut messages, std::pin::pin!(op))
                .await
                .unwrap()
                .0,
            ClientResponse::Stored,
        );
        cluster.tick_node(leader);
    }
    let before = raft.partition_snapshot().unwrap();
    let placement = fixture.owner.placement(&before, partition).unwrap();
    let source_changed = matches!(
        schedule,
        Schedule::SourceLeaves | Schedule::SourceGeneration | Schedule::SourceReadmission
    );
    let (source_voter, source) = if backups == 0 || source_changed {
        let member = before
            .members
            .iter()
            .find(|member| {
                member.node_id != placement.primary.node
                    && placement
                        .backups
                        .iter()
                        .all(|role| role.node != member.node_id)
            })
            .unwrap();
        let source = PartitionMember {
            node: member.node_id.clone(),
            generation: member.generation,
        };
        (1, replica(source, fixture.owner.replication, scope))
    } else {
        (3, fixture.transport.replicas[0].clone())
    };
    if schedule == Schedule::BackupBehind {
        backend.value_transport = Some(Arc::new(catchup::Calls::new(
            fixture.transport.clone(),
            backups - 1,
            before.epoch,
            catchup::Fault::Request,
        )));
    }
    if schedule == Schedule::Flush {
        let voters = [cluster.node(1), cluster.node(2), cluster.node(3)];
        let owner = fixture.owner.clone();
        fixture.owner.journal.before_next_flush(move || {
            let leader = &voters[0];
            let roles = owner.placement(&before, unrelated).unwrap();
            let epoch = ClusterEpoch::new(before.epoch.value() + 1);
            leader
                .propose_primary_rebalance(hydracache::PrimaryRebalanceCommand::Start {
                    id: epoch,
                    scope: [4; 32],
                    sync_backups: 1,
                    tasks: vec![hydracache::PrimaryTransferTask {
                        partition: unrelated,
                        source: roles.primary,
                        target: roles.backups[0].clone(),
                        recovery: false,
                    }],
                })
                .unwrap();
            let mut queue = std::collections::VecDeque::from(leader.take_outbound_messages());
            while let Some(packet) = queue.pop_front() {
                let target = &voters[(packet.to - 1) as usize];
                queue.extend(target.step(packet).unwrap());
            }
            assert_eq!(voters[1].partition_snapshot().unwrap().epoch, epoch);
            Ok(())
        });
    }
    let original = raft.partition_snapshot().unwrap();
    let authoritative_reader = ValueBackend {
        raft: raft.clone(),
        raft_transport: backend.raft_transport.clone(),
        replica: fixture.owner.clone(),
        read: RaftOwnerReadBackend::new(
            raft.clone(),
            backend.raft_transport.clone(),
            fixture.owner.clone(),
            fixture.owner.local.clone(),
            D2_PARTITION_COUNT,
            fixture.owner.replication,
        ),
        value_transport: backend.value_transport.clone(),
    };
    let _occupied_watch = (schedule == Schedule::MissingWatch).then(|| {
        authoritative_reader
            .watch_put_route(partition)
            .unwrap()
            .1
            .expect("occupy registration")
    });
    let source_id = source.local.clone();
    let (dispatcher, bridge) =
        dispatcher_for_put(backend, Some((cluster.node(source_voter), source)));
    let bridge = bridge.unwrap();
    let profile = deadline_profile();
    let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
    let ingress_deadline = Instant::now() + WRITE_WAIT;
    let certificates = ValueJournal::certificate_calls();
    let op = COST.scope(Cell::new(Cost::default()), async {
        let reply = dispatcher
            .dispatch_verified_request_with_deadline(
                &identity,
                ClientRequestEnvelope::new("forwarded-installed", put(b"forwarded")),
                Some(ingress_deadline),
            )
            .await
            .result;
        (reply, COST.with(Cell::get))
    });
    let owner_deadline = Arc::new(std::sync::OnceLock::new());
    let op = CAPTURE_PUT_DEADLINE.scope(owner_deadline.clone(), op);
    let mut op = std::pin::pin!(op);
    if matches!(
        schedule,
        Schedule::Ack
            | Schedule::Configuration
            | Schedule::OwnPartition
            | Schedule::CorruptAck
            | Schedule::ReplacementFlushFails
    ) {
        fixture.transport.hold_ack.store(true, Ordering::Release);
        drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("completed before an ACK: {reply:?}"),
                    permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
                }
            }),
        )
        .await;
        assert_eq!(fixture.owner.owner_applies(), 1 + u64::from(seeded));
        match schedule {
            Schedule::Ack => start_wave(&mut cluster, &fixture.owner, unrelated),
            Schedule::Configuration => {
                cluster.propose_remove_voter(1, 3).unwrap();
                cluster.tick_node(1);
                assert_eq!(raft.partition_snapshot().unwrap().epoch, original.epoch);
                assert_eq!(raft.voter_ids().unwrap(), [1, 2]);
            }
            Schedule::OwnPartition => {
                start_wave(&mut cluster, &fixture.owner, partition);
            }
            Schedule::CorruptAck => fixture.transport.corrupt_ack.store(true, Ordering::Release),
            Schedule::ReplacementFlushFails => {
                fixture.owner.journal.before_next_flush(|| {
                    Err(CacheError::Backend("replacement flush failed".into()))
                });
                start_wave(&mut cluster, &fixture.owner, unrelated);
            }
            _ => unreachable!(),
        }
        fixture.transport.hold_ack.store(false, Ordering::Release);
        fixture.transport.release.add_permits(1);
    }
    if schedule == Schedule::ConfirmationElection || source_changed {
        let (mut proposed, release) = fixture.owner.pause_put_reply();
        let prefix = drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("completed before proposal: {reply:?}"),
                    prefix = &mut proposed => prefix.unwrap(),
                }
            }),
        )
        .await;
        cluster.drain_until_idle(raft.take_outbound_messages());
        cluster.tick_node(leader);
        assert_eq!(
            raft.partition_snapshot().unwrap().value_prefixes[&partition],
            prefix
        );
        if source_changed {
            match schedule {
                Schedule::SourceLeaves => {
                    leave_unrelated_member(&mut cluster, &fixture.owner, partition).await;
                }
                Schedule::SourceGeneration => {
                    membership(
                        &mut cluster,
                        &source_id.node,
                        source_id.generation.next().value(),
                        false,
                    )
                    .await;
                }
                Schedule::SourceReadmission => {
                    leave_unrelated_member(&mut cluster, &fixture.owner, partition).await;
                    let error = cluster
                        .node(leader)
                        .join_member(
                            ClusterCandidate::member(source_id.node.as_str())
                                .generation(source_id.generation),
                        )
                        .await
                        .expect_err("the same generation's MemberUpsert is already applied");
                    assert!(error.to_string().contains("did not materialize member"));
                    eprintln!("same-generation join after leave: {error}");
                }
                _ => unreachable!(),
            }
            assert_eq!(cluster.leader_id(), Some(leader));
            let after = raft.partition_snapshot().unwrap();
            assert!(!admitted(&after, &source_id));
            let current = fixture.owner.placement(&after, partition).unwrap();
            assert_eq!(
                (current.primary, current.backups),
                (placement.primary, placement.backups)
            );
        } else {
            start_wave(&mut cluster, &fixture.owner, unrelated);
            cluster.request_leadership_transfer(leader, 3).unwrap();
            cluster.tick_node(3);
            assert_eq!(cluster.leader_id(), Some(3));
        }
        release.send(()).unwrap();
    }
    let mut reads = std::collections::BTreeSet::new();
    let (reply, cost) = loop {
        tokio::select! {
            biased;
            result = &mut op => break result,
            wire = messages.recv() => {
                let wire = wire.unwrap();
                let msg = wire.decode().unwrap();
                match msg.get_msg_type() {
                    MessageType::MsgReadIndex => {
                        assert!(reads.insert(msg.entries[0].data.to_vec()));
                    }
                    MessageType::MsgHeartbeat if !msg.context.is_empty() => {
                        reads.insert(msg.context.to_vec());
                    }
                    _ => {}
                }
                cluster.drain_until_idle([wire]);
            }
        }
    };
    let now = Instant::now();
    let owner_remaining = owner_deadline
        .get()
        .expect("owner budget was captured")
        .saturating_duration_since(now);
    eprintln!(
        "{schedule:?} b={backups} leader={owner_leads} E={} F={} owner_remaining={:?} ingress_remaining={:?} cost={cost:?} reply={reply:?}",
        original.epoch.value(),
        raft.partition_snapshot().unwrap().epoch.value(),
        owner_remaining,
        ingress_deadline.saturating_duration_since(now),
    );
    assert_eq!(bridge.calls.load(Ordering::Relaxed), 1);
    assert_eq!(cost.decisions, 1);
    if matches!(
        schedule,
        Schedule::OwnPartition | Schedule::CorruptAck | Schedule::ReplacementFlushFails
    ) {
        assert_unknown(reply);
        let attempted_replacement = schedule == Schedule::ReplacementFlushFails;
        assert_eq!(cost.installs, 1 + usize::from(attempted_replacement));
        let after = raft.partition_snapshot().unwrap();
        assert_eq!(
            after.value_prefixes.get(&partition),
            original.value_prefixes.get(&partition)
        );
        assert_eq!(fixture.owner.owner_applies(), 1 + u64::from(seeded));
        assert_eq!(reads.len(), usize::from(attempted_replacement));
        return;
    }
    if source_changed {
        assert_unknown(reply);
    } else {
        assert_eq!(reply, Ok(ClientResponse::Stored), "{schedule:?}");
        assert!(now < ingress_deadline);
        assert!(!owner_remaining.is_zero());
    }
    let reinstalled = matches!(schedule, Schedule::Ack | Schedule::Flush);
    assert_eq!(cost.installs, 1 + usize::from(reinstalled));
    if let Schedule::Ordinary { pinned } = schedule {
        let probes = fixture.transport.probe_calls.load(Ordering::Relaxed);
        let applies = fixture.transport.apply_calls.load(Ordering::Relaxed);
        let flushes = fixture.owner.owner_applies();
        let certificates = ValueJournal::certificate_calls() - certificates;
        assert_eq!(reads.len(), 1);
        assert_eq!(cost.reads, 3 + usize::from(pinned));
        assert_eq!(probes, if pinned { backups as u64 } else { 0 });
        assert_eq!(applies, backups as u64);
        assert_eq!(flushes, 1);
        assert_eq!(certificates, 1 + backups);
        eprintln!(
            "forwarded cost ReadIndex=1 OwnerCall=1 proposals=1 Apply={applies} Probe={probes} flushes={flushes} certificates={certificates}"
        );
    }
    if schedule == Schedule::Configuration {
        assert_eq!(reads.len(), 1, "one fresh ReadIndex after the original ACK");
        assert_eq!(fixture.transport.apply_calls.load(Ordering::Relaxed), 2);
    }
    if schedule == Schedule::BackupBehind {
        assert_eq!(fixture.transport.probe_calls.load(Ordering::Relaxed), 1);
        assert_eq!(
            fixture.transport.apply_calls.load(Ordering::Relaxed),
            backups as u64
        );
    }
    let prefix = raft.partition_snapshot().unwrap().value_prefixes[&partition];
    let prior = original.value_prefixes.get(&partition);
    assert_eq!(prefix.version, 1 + u64::from(seeded));
    assert_eq!(
        prefix.previous,
        prior.map_or([0; 32], |prefix| prefix.digest)
    );
    assert_eq!(
        prefix.epoch.value(),
        original.epoch.value() + u64::from(reinstalled)
    );
    let history: &[&[u8]] = if seeded {
        &[b"prior", b"forwarded"]
    } else {
        &[b"forwarded"]
    };
    let hash = fixture.owner.assert_put_history(prefix, history);
    assert_eq!(
        fixture.owner.owner_applies(),
        1 + u64::from(seeded) + u64::from(reinstalled)
    );
    for backup in &fixture.transport.replicas {
        assert_eq!(backup.assert_put_history(prefix, history), hash);
        assert!(fixture
            .transport
            .acks
            .lock()
            .unwrap()
            .iter()
            .any(|ack| { ack.prefix == prefix && ack.replica == backup.local }));
    }
    if schedule != Schedule::Configuration {
        assert_single_prefix_proposal(&cluster, prefix);
    }
    assert_read(
        &mut cluster,
        &authoritative_reader,
        &mut messages,
        Some(prefix),
        Some(b"forwarded"),
    )
    .await;
}

async fn forward(
    dispatcher: &ClientSurfaceDispatcher,
    value: &[u8],
    deadline: Instant,
) -> ClientBackendOutcome {
    let profile = deadline_profile();
    let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
    dispatcher
        .dispatch_verified_request_with_deadline(
            &identity,
            ClientRequestEnvelope::new("forwarded-review", put(value)),
            Some(deadline),
        )
        .await
        .result
}

async fn until_proposed(
    cluster: &mut RuntimeRaftCluster,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
    mut op: Pin<&mut impl Future<Output = ClientBackendOutcome>>,
    proposed: tokio::sync::oneshot::Receiver<PartitionValuePrefix>,
) -> PartitionValuePrefix {
    drive(
        cluster,
        messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = &mut op => panic!("completed before proposal: {reply:?}"),
                prefix = proposed => prefix.unwrap(),
            }
        }),
    )
    .await
}

/// A retry that reuses the image of an earlier call has no installation of its own.
#[tokio::test(start_paused = true)]
async fn plan027_forwarded_reused_image_cannot_continue() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let raft = backend.raft.clone();
    let partition = fixture.partition;
    let (dispatcher, bridge) = dispatcher_for_put(
        backend,
        Some((cluster.node(3), fixture.transport.replicas[0].clone())),
    );
    let (proposed, release) = fixture.owner.pause_put_reply();
    let mut first = Box::pin(forward(&dispatcher, b"same", Instant::now() + WRITE_WAIT));
    let original = until_proposed(&mut cluster, &mut messages, first.as_mut(), proposed).await;
    drop((first, release));
    // The first proposal is lost together with its caller.
    assert_eq!(raft.take_outbound_messages().len(), 1);

    fixture.transport.hold_ack.store(true, Ordering::Release);
    let mut retry = Box::pin(forward(&dispatcher, b"same", Instant::now() + WRITE_WAIT));
    drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = &mut retry => panic!("completed before the ACK: {reply:?}"),
                permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
            }
        }),
    )
    .await;
    let reused = {
        let last = fixture.transport.last.lock().unwrap();
        last.as_ref().unwrap().mutation.certificate()
    };
    assert_eq!(reused, original);
    start_wave(&mut cluster, &fixture.owner, unrelated);
    fixture.transport.hold_ack.store(false, Ordering::Release);
    fixture.transport.release.add_permits(1);
    assert_eq!(
        drive(&mut cluster, &mut messages, retry.as_mut()).await,
        Err(ambiguous())
    );
    let prefixes = raft.partition_snapshot().unwrap().value_prefixes;
    assert!(!prefixes.contains_key(&partition));
    assert_eq!(bridge.unwrap().calls.load(Ordering::Relaxed), 2);
}

/// A configuration change alone never sends the certificate again: the first
/// copy may still apply in the same term.
#[tokio::test(start_paused = true)]
async fn plan027_forwarded_configuration_after_submit_waits() {
    for delivered in [true, false] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            ..
        } = Group::new().await;
        cluster.request_leadership_transfer(1, 3).unwrap();
        cluster.tick_node(3);
        assert_eq!(cluster.leader_id(), Some(3));
        let raft = backend.raft.clone();
        let (dispatcher, bridge) = dispatcher_for_put(
            backend,
            Some((cluster.node(3), fixture.transport.replicas[0].clone())),
        );
        let (proposed, release) = fixture.owner.pause_put_reply();
        let deadline = Instant::now() + WRITE_WAIT;
        let mut op = Box::pin(forward(&dispatcher, b"new", deadline));
        let prefix = until_proposed(&mut cluster, &mut messages, op.as_mut(), proposed).await;
        let proposal = raft.take_outbound_messages();
        assert_eq!(proposal.len(), 1);
        let term = raft.partition_snapshot().unwrap().term;
        cluster.propose_remove_voter(3, 1).unwrap();
        cluster.tick_node(3);
        let after = raft.partition_snapshot().unwrap();
        assert_eq!((after.epoch, after.term), (prefix.epoch, term));
        assert_eq!(raft.voter_ids().unwrap().len(), 2);
        release.send(()).unwrap();
        let wait = if delivered {
            Duration::from_millis(500)
        } else {
            deadline - Instant::now() - Duration::from_millis(10)
        };
        tokio::select! {
            reply = &mut op => panic!("completed before application of P: {reply:?}"),
            packet = messages.recv() => panic!("extra request in the same term: {packet:?}"),
            () = tokio::time::sleep(wait) => {},
        }
        assert!(raft.take_outbound_messages().is_empty());
        if delivered {
            cluster.drain_until_idle(proposal);
            cluster.tick_node(3);
        }
        let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
        if delivered {
            assert_eq!(reply, Ok(ClientResponse::Stored));
            // Voter 1 has left the configuration.
            let command = hydracache::RaftMetadataCommand::CommitValuePrefix(prefix);
            for voter in [2, 3] {
                let commands = cluster.node(voter).commands();
                let applied = commands.iter().filter(|entry| **entry == command).count();
                assert_eq!(applied, 1);
            }
        } else {
            assert_eq!(reply, Err(ambiguous()));
            let prefixes = raft.partition_snapshot().unwrap().value_prefixes;
            assert!(!prefixes.contains_key(&prefix.partition));
        }
        assert_eq!(fixture.owner.owner_applies(), 1);
        assert_eq!(bridge.unwrap().calls.load(Ordering::Relaxed), 1);
    }
}

/// Without its own registered installation a forwarded PUT keeps no right to
/// continue, even when its watch is still valid.
#[tokio::test(start_paused = true)]
async fn plan027_forwarded_unregistered_install_cannot_continue() {
    for configuration_only in [false, true] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let raft = backend.raft.clone();
        let (dispatcher, bridge) = dispatcher_for_put(
            backend,
            Some((cluster.node(3), fixture.transport.replicas[0].clone())),
        );
        fixture.transport.hold_ack.store(true, Ordering::Release);
        let mut op = Box::pin(SKIP_INSTALL_REGISTRATION_FOR_TEST.scope(
            (),
            forward(&dispatcher, b"new", Instant::now() + WRITE_WAIT),
        ));
        drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("completed before the ACK: {reply:?}"),
                    permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
                }
            }),
        )
        .await;
        assert_eq!(fixture.owner.owner_applies(), 1);
        if configuration_only {
            cluster.propose_remove_voter(1, 3).unwrap();
            cluster.tick_node(1);
        } else {
            start_wave(&mut cluster, &fixture.owner, unrelated);
        }
        fixture.transport.hold_ack.store(false, Ordering::Release);
        fixture.transport.release.add_permits(1);
        let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
        assert_eq!(reply, Err(ambiguous()), "{configuration_only}");
        let prefixes = raft.partition_snapshot().unwrap().value_prefixes;
        assert!(!prefixes.contains_key(&fixture.partition));
        assert_eq!(fixture.owner.owner_applies(), 1);
        assert_eq!(bridge.unwrap().calls.load(Ordering::Relaxed), 1);
    }
}

/// An election after the backup answered discards that answer. The next attempt
/// needs another probe and another read quorum.
#[tokio::test(start_paused = true)]
async fn plan027_forwarded_election_during_probe_restarts_confirmation() {
    use super::super::proof::{track_probes_with_gate, AfterEcho, ProbeAnswer};

    let mut group = Group::new().await;
    let gate = Arc::new(AfterEcho::default());
    let mut probes = track_probes_with_gate(&mut group, Some(gate.clone()));
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    let raft = backend.raft.clone();
    let (dispatcher, bridge) = dispatcher_for_put(
        backend,
        Some((cluster.node(3), fixture.transport.replicas[0].clone())),
    );
    let (proposed, release) = fixture.owner.pause_put_reply();
    let mut op = Box::pin(forward(&dispatcher, b"new", Instant::now() + WRITE_WAIT));
    let prefix = until_proposed(&mut cluster, &mut messages, op.as_mut(), proposed).await;
    cluster.drain_until_idle(raft.take_outbound_messages());
    cluster.tick_node(1);
    start_wave(&mut cluster, &fixture.owner, unrelated);
    release.send(()).unwrap();
    let first = drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = &mut op => panic!("completed before the first probe: {reply:?}"),
                probe = probes.recv() => probe.unwrap(),
            }
        }),
    )
    .await;
    // The backup proves P in the old term. Its answer is still on the way.
    assert!(first.answer.send(ProbeAnswer::HoldAfterProof).is_ok());
    drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = &mut op => panic!("completed before the answer: {reply:?}"),
                () = gate.received.notified() => {},
            }
        }),
    )
    .await;
    cluster.request_leadership_transfer(1, 3).unwrap();
    cluster.tick_node(3);
    assert_eq!(cluster.leader_id(), Some(3));
    gate.resume.notify_one();
    let mut repeated = 0;
    let mut reads = std::collections::BTreeSet::new();
    let reply = loop {
        tokio::select! {
            biased;
            reply = &mut op => break reply,
            probe = probes.recv() => {
                assert!(reads.is_empty(), "the probe comes before the read quorum");
                assert!(probe.unwrap().answer.send(ProbeAnswer::Exact).is_ok());
                repeated += 1;
            }
            wire = messages.recv() => {
                let wire = wire.unwrap();
                let message = wire.decode().unwrap();
                if message.get_msg_type() == MessageType::MsgReadIndex {
                    reads.insert(message.entries[0].data.to_vec());
                }
                cluster.drain_until_idle([wire]);
            }
        }
    };
    assert_eq!(reply, Ok(ClientResponse::Stored));
    assert_eq!((repeated, reads.len()), (1, 1));
    assert_eq!(bridge.unwrap().calls.load(Ordering::Relaxed), 1);
    assert_single_prefix_proposal(&cluster, prefix);
}
