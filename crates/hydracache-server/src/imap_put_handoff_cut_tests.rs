//! Real Start and handoff paths with deterministic delivery and two value journals.
use super::*;

struct BackupProof<'a> {
    fixture: &'a Fixture,
    entered: Semaphore,
    resume: Semaphore,
    missing: bool,
}

#[async_trait::async_trait]
impl ReplicaTransport for BackupProof<'_> {
    async fn apply(&self, _: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        panic!("the assigned backup is already seeded")
    }

    async fn probe(&self, req: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        let view = self.fixture.transport.raft.partition_snapshot().unwrap();
        let target = &self.fixture.transport.replicas[0];
        let substitute;
        let copy = if self.missing {
            substitute = replica(target.local.clone(), target.replication, scope);
            &substitute
        } else {
            target
        };
        let response = copy.prove_replica(
            &view,
            self.fixture.owner.local.node.as_str(),
            req.epoch.value(),
            req,
        )?;
        self.entered.add_permits(1);
        self.resume.acquire().await.unwrap().forget();
        Ok(response)
    }
}

async fn prepare() -> (Group, PartitionValuePrefix, PrimaryRebalanceWave) {
    let mut group = Group::new().await;
    let prefix = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("certified", put(b"cut")),
    )
    .await;
    let fixture = &group.fixture;
    let voter = group.cluster.node(2);
    let wave = PrimaryRebalanceWave {
        id: ClusterEpoch::new(prefix.epoch.value() + 1),
        scope: fixture.owner.repair_scope(),
        sync_backups: 1,
        tasks: vec![PrimaryTransferTask {
            partition: prefix.partition,
            source: fixture.owner.local.clone(),
            target: fixture.transport.replicas[0].local.clone(),
            recovery: false,
        }],
        completed: 0,
        cancelled: false,
    };
    let (sink, mut rx) = record_requests();
    let targets = targets_of(&wave);
    let mut start = Box::pin(fixture.owner.start_primary_wave(&voter, &sink, &targets));
    let (packet, _) = capture_start(start.as_mut(), &mut rx, &mut group.cluster, 2, &wave).await;
    group.cluster.drain_until_idle([packet]);
    group.cluster.tick_node(1);
    assert_eq!(start.await.unwrap(), wave);
    assert_images(fixture, prefix, 0);
    (group, prefix, wave)
}

fn check_owner(
    cluster: &RuntimeRaftCluster,
    fixture: &Fixture,
    prefix: PartitionValuePrefix,
    promoted: bool,
) {
    let source = &fixture.owner;
    let target = &fixture.transport.replicas[0];
    let (owner, backup) = if promoted {
        (target, source)
    } else {
        (source, target)
    };
    for id in 1..=3 {
        let view = cluster.node(id).partition_snapshot().unwrap();
        assert_eq!(view.applied_index, view.commit_index);
        assert_eq!(view.value_prefixes[&prefix.partition], prefix);
        let placement = owner.placement(&view, prefix.partition).unwrap();
        assert_eq!(placement.primary, owner.local);
        assert_eq!(
            placement.backups.as_slice(),
            std::slice::from_ref(&backup.local)
        );
    }
    assert_images(fixture, prefix, 0);
    super::promotion::assert_copies(fixture, prefix, b"cut");
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum Cut {
    BeforeProof,
    DuringProbe,
    CancelDuringProbe,
    EmptyTarget,
    TimedOut,
    PriorTerm,
    Replaced,
}

// Store the proposal on the old leader only, optionally also on voter 3.
// Never deliver the old acknowledgement. Elect 3 with 2, then heal 1.
fn change_after_append(cluster: &mut RuntimeRaftCluster, proposal: RaftWireMessage, keep: bool) {
    let leader = cluster.node(1);
    let prior = leader.partition_snapshot().unwrap();
    let packets = leader.step(proposal).unwrap();
    let index = prior.applied_index + 1;
    assert_eq!(leader.snapshot().last_log_index, index);
    let append = packets
        .into_iter()
        .find(|p| p.to == 3 && p.decode().unwrap().get_msg_type() == MessageType::MsgAppend)
        .unwrap();
    let wire = append.decode().unwrap();
    assert!(wire
        .entries
        .iter()
        .any(|e| e.index == index && e.term == prior.term));
    if keep {
        let withheld = cluster.node(3).step(append).unwrap();
        assert!(withheld.iter().any(|p| {
            let msg = p.decode().unwrap();
            msg.get_msg_type() == MessageType::MsgAppendResponse
                && msg.index == index
                && !msg.reject
        }));
    }
    assert_eq!(
        cluster.node(3).snapshot().last_log_index,
        prior.applied_index + u64::from(keep)
    );
    for id in 1..=3 {
        assert_eq!(cluster.node(id).partition_snapshot().unwrap(), prior);
    }
    let filters = cluster.filters();
    filters.isolate(1, [2, 3]);
    for _ in 0..50 {
        cluster.tick_node(3);
        if cluster.node(3).leader_id() == Some(3) {
            break;
        }
    }
    assert_eq!(cluster.node(3).leader_id(), Some(3));
    cluster.tick_node(3);
    let after = cluster.node(3).partition_snapshot().unwrap();
    assert_eq!(after.term, prior.term + 1);
    assert_eq!(after.applied_index, index + u64::from(keep));
    assert_eq!(after.commit_index, after.applied_index);
    filters.recover();
    for _ in 0..5 {
        cluster.tick_node(3);
    }
    for id in 1..=3 {
        assert_eq!(cluster.node(id).partition_snapshot().unwrap(), after);
    }
    eprintln!(
        "PLAN018 append={} old_term={} retained={keep} current_term={} applied={}",
        index, prior.term, after.term, after.applied_index
    );
}
async fn handoff(cut: Cut) {
    let (
        Group {
            mut cluster,
            fixture,
            ..
        },
        prefix,
        wave,
    ) = prepare().await;
    let caller = cluster.node(2);
    let initial = caller.partition_snapshot().unwrap();
    let transport = BackupProof {
        fixture: &fixture,
        entered: Semaphore::new(0),
        resume: Semaphore::new(0),
        missing: cut == Cut::EmptyTarget,
    };
    let (sink, mut rx) = record_requests();
    let mut op = Box::pin(fixture.owner.drive_primary_wave(&caller, &sink, &transport));
    let read = next_packet(op.as_mut(), &mut rx, 2, MessageType::MsgReadIndex).await;
    cluster.drain_until_idle([read]);
    if cut == Cut::BeforeProof || cut == Cut::EmptyTarget {
        if cut == Cut::BeforeProof {
            cluster.request_leadership_transfer(1, 3).unwrap();
            cluster.tick_node(3);
        }
        let error = op.await.unwrap_err();
        if cut == Cut::BeforeProof {
            assert!(
                error
                    .to_string()
                    .contains("primary handoff proof was fenced"),
                "{error}"
            );
        } else {
            assert_eq!(error.to_string(), replica_rejected().to_string());
        }
        assert!(rx.try_recv().is_err());
        assert_eq!(
            caller
                .partition_snapshot()
                .unwrap()
                .primary_rebalance
                .as_ref(),
            Some(&wave)
        );
        check_owner(&cluster, &fixture, prefix, false);
        eprintln!("PLAN018 cut={cut:?} proposed=false receipt={error}");
        return;
    }
    tokio::select! {
        result=&mut op=>panic!("handoff before proof {result:?}"),
        permit=transport.entered.acquire()=>permit.unwrap().forget()
    }
    if cut == Cut::DuringProbe {
        cluster.request_leadership_transfer(1, 3).unwrap();
        cluster.tick_node(3);
        assert_eq!(caller.snapshot().term, initial.term + 1);
    }
    if cut == Cut::CancelDuringProbe {
        let leader = cluster.node(1);
        leader
            .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                id: wave.id,
                at_epoch: wave.id,
            })
            .unwrap();
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(1);
        assert!(
            caller
                .partition_snapshot()
                .unwrap()
                .primary_rebalance
                .unwrap()
                .cancelled
        );
        transport.resume.add_permits(1);
        assert_start_refused(op.await, "primary handoff changed after the prefix proof");
        assert!(rx.try_recv().is_err());
        check_owner(&cluster, &fixture, prefix, false);
        eprintln!("PLAN018 cut={cut:?} proposed=false cancelled=true");
        return;
    }
    transport.resume.add_permits(1);
    let proposal = tokio::select! {
        result=&mut op=>panic!("handoff without a proposal {result:?}"),
        packet=rx.recv()=>packet.unwrap()
    };
    assert_eq!(
        (proposal.from, proposal.to),
        (2, cluster.leader_id().unwrap())
    );
    let wire = proposal.decode().unwrap();
    assert_eq!(wire.get_msg_type(), MessageType::MsgPropose);
    let envelope = RaftMetadataCommandEnvelope::decode(&wire.entries[0].data).unwrap();
    let RaftMetadataCommand::PromoteValuePartition(ref plan) = envelope.command else {
        panic!("expected promotion")
    };
    assert_eq!(plan.wave, Some(wave.id));
    assert_eq!(plan.required, Some(prefix));
    assert_eq!(plan.old_owner, fixture.owner.local);
    assert_eq!(plan.new_owner, fixture.transport.replicas[0].local);
    check_owner(&cluster, &fixture, prefix, false);
    if cut == Cut::TimedOut {
        assert_start_refused(op.await, "final primary handoff timed out");
        assert_eq!(caller.partition_snapshot().unwrap(), initial);
        cluster.drain_until_idle([proposal]);
        cluster.tick_node(1);
    } else {
        if cut == Cut::DuringProbe {
            cluster.drain_until_idle([proposal]);
            cluster.tick_node(3);
        } else {
            change_after_append(&mut cluster, proposal, cut == Cut::PriorTerm);
        }
        if cut == Cut::Replaced {
            assert_start_refused(op.await, "final primary handoff timed out");
        } else {
            op.await.unwrap();
        }
    }
    let promoted = cut != Cut::Replaced;
    check_owner(&cluster, &fixture, prefix, promoted);
    for id in 1..=3 {
        let voter = cluster.node(id);
        let view = voter.partition_snapshot().unwrap();
        assert_eq!(voter.command_applied(&envelope.command_id), promoted);
        assert_eq!(
            view.value_promotions.get(&prefix.partition),
            promoted.then_some(plan)
        );
        assert_eq!(
            view.primary_rebalance.unwrap().completed,
            usize::from(promoted)
        );
    }
    eprintln!(
        "PLAN018 cut={cut:?} promoted={promoted} prior_term={} final_term={} copies=2",
        initial.term,
        caller.snapshot().term
    );
}

#[tokio::test(start_paused = true)]
async fn plan018_handoff_proof_and_destination_boundaries() {
    for cut in [
        Cut::BeforeProof,
        Cut::EmptyTarget,
        Cut::CancelDuringProbe,
        Cut::DuringProbe,
    ] {
        handoff(cut).await;
    }
}
#[tokio::test(start_paused = true)]
async fn plan018_promotion_can_arrive_after_timeout() {
    handoff(Cut::TimedOut).await;
}

#[tokio::test(start_paused = true)]
async fn plan018_prior_term_promotion_preserved_or_overwritten() {
    for cut in [Cut::PriorTerm, Cut::Replaced] {
        handoff(cut).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan018_standalone_promotion_without_wave_or_after_cancel() {
    for mode in ["empty", "populated", "cancelled"] {
        let mut group = Group::new().await;
        let mut prefix = None;
        if mode == "populated" {
            prefix = Some(
                certify_new_put(
                    &mut group,
                    &ClientRequestEnvelope::new("certified", put(b"cut")),
                )
                .await,
            );
        } else if mode == "cancelled" {
            let (mut active, prior, wave) = prepare().await;
            // Control: this same standalone path refuses while a head is active.
            let voter = active.cluster.node(3);
            let (sink, mut rx) = record_requests();
            let mut denied = Box::pin(active.fixture.transport.replicas[0].promote(
                &voter,
                &sink,
                prior.partition,
                vec![active.fixture.owner.local.clone()],
            ));
            let read = next_packet(denied.as_mut(), &mut rx, 3, MessageType::MsgReadIndex).await;
            active.cluster.drain_until_idle([read]);
            assert_eq!(
                denied.await.unwrap_err().to_string(),
                promotion_refused().to_string()
            );
            assert!(rx.try_recv().is_err());
            check_owner(&active.cluster, &active.fixture, prior, false);
            let leader = active.cluster.node(1);
            leader
                .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                    id: wave.id,
                    at_epoch: wave.id,
                })
                .unwrap();
            active
                .cluster
                .drain_until_idle(leader.take_outbound_messages());
            active.cluster.tick_node(1);
            assert!(
                leader
                    .partition_snapshot()
                    .unwrap()
                    .primary_rebalance
                    .unwrap()
                    .cancelled
            );
            group = active;
            prefix = Some(prior);
        }
        let Group {
            mut cluster,
            fixture,
            ..
        } = group;
        let caller = cluster.node(3);
        let before = caller.partition_snapshot().unwrap();
        let target = &fixture.transport.replicas[0];
        let (sink, mut rx) = record_requests();
        let mut promote = Box::pin(target.promote(
            &caller,
            &sink,
            fixture.partition,
            vec![fixture.owner.local.clone()],
        ));
        let packet = capture_standalone(&mut promote, &mut rx, &mut cluster).await;
        cluster.request_leadership_transfer(1, 2).unwrap();
        cluster.tick_node(2);
        assert_eq!(caller.snapshot().term, before.term + 1);
        cluster.drain_until_idle([packet]);
        cluster.tick_node(2);
        let result = promote.await.unwrap();
        assert_eq!(result.wave, None);
        assert_eq!(result.required, prefix);
        for id in 1..=3 {
            let view = cluster.node(id).partition_snapshot().unwrap();
            assert_eq!(view.primary_rebalance, before.primary_rebalance);
            assert_eq!(view.value_promotions[&fixture.partition], result);
            assert_eq!(
                target.placement(&view, fixture.partition).unwrap().primary,
                target.local
            );
        }
        if let Some(cert) = prefix {
            check_owner(&cluster, &fixture, cert, true);
        }
        eprintln!(
            "PLAN018 standalone={mode} term_change=true promoted=true prefix={}",
            prefix.is_some()
        );
    }
}

async fn capture_standalone<F: Future>(
    op: &mut Pin<Box<F>>,
    rx: &mut UnboundedReceiver<RaftWireMessage>,
    cluster: &mut RuntimeRaftCluster,
) -> RaftWireMessage {
    let read = next_packet(op.as_mut(), rx, 3, MessageType::MsgReadIndex).await;
    cluster.drain_until_idle([read]);
    next_packet(op.as_mut(), rx, 3, MessageType::MsgPropose).await
}

#[tokio::test(start_paused = true)]
async fn plan018_start_ordered_in_the_previous_term_or_replaced() {
    for keep in [true, false] {
        let mut group = Group::new().await;
        let [wave, _] = prepare_requested(&mut group);
        let voter = group.cluster.node(2);
        let before = voter.partition_snapshot().unwrap();
        let targets = targets_of(&wave);
        let (sink, mut rx) = record_requests();
        let mut call = Box::pin(
            group
                .fixture
                .owner
                .start_primary_wave(&voter, &sink, &targets),
        );
        let (proposal, envelope) =
            capture_start(call.as_mut(), &mut rx, &mut group.cluster, 2, &wave).await;
        change_after_append(&mut group.cluster, proposal, keep);
        if keep {
            assert_eq!(call.await.unwrap(), wave);
        } else {
            assert_start_refused(call.await, "primary wave decision timed out");
        }
        let after = voter.partition_snapshot().unwrap();
        assert_eq!(voter.command_applied(&envelope.command_id), keep);
        assert_eq!(after.primary_rebalance.as_ref(), keep.then_some(&wave));
        assert_eq!(after.epoch, if keep { wave.id } else { before.epoch });
        assert_eq!(after.value_prefixes, before.value_prefixes);
        assert_eq!(after.value_promotions, before.value_promotions);
        eprintln!(
            "PLAN018 start_prior_term retained={keep} active={keep} applied={}",
            after.applied_index
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan018_start_after_configuration_round_trip_or_unrelated_write() {
    for change_voters in [false, true] {
        let mut group = Group::new().await;
        let [wave, other] = prepare_requested(&mut group);
        let voter = group.cluster.node(2);
        let leader = group.cluster.node(1);
        let before = voter.partition_snapshot().unwrap();
        let targets = targets_of(&wave);
        let (sink, mut rx) = record_requests();
        let mut call = Box::pin(
            group
                .fixture
                .owner
                .start_primary_wave(&voter, &sink, &targets),
        );
        let (proposal, envelope) =
            capture_start(call.as_mut(), &mut rx, &mut group.cluster, 2, &wave).await;
        if change_voters {
            group.cluster.propose_remove_voter(1, 3).unwrap();
            group.cluster.tick_node(1);
            assert!(!voter.voter_ids().unwrap().contains(&3));
            group.cluster.propose_add_voter(1, 3).unwrap();
            group.cluster.tick_node(1);
            let mut ids = voter.voter_ids().unwrap();
            ids.sort_unstable();
            assert_eq!(ids, [1, 2, 3]);
        } else {
            let prior = before.value_prefixes[&other.tasks[0].partition];
            assert_ne!(prior.partition, wave.tasks[0].partition);
            let next = PartitionValuePrefix {
                version: prior.version + 1,
                previous: prior.digest,
                digest: [12; 32],
                ..prior
            };
            leader.propose_value_prefix(next).unwrap();
            group
                .cluster
                .drain_until_idle(leader.take_outbound_messages());
            group.cluster.tick_node(1);
            assert_eq!(
                voter.partition_snapshot().unwrap().value_prefixes[&prior.partition],
                next
            );
        }
        let cut = voter.partition_snapshot().unwrap();
        assert_eq!((cut.term, cut.epoch), (before.term, before.epoch));
        assert_eq!(
            cut.applied_index,
            before.applied_index + 1 + u64::from(change_voters)
        );
        group.cluster.drain_until_idle([proposal]);
        group.cluster.tick_node(1);
        assert_eq!(call.await.unwrap(), wave);
        for id in 1..=3 {
            let node = group.cluster.node(id);
            let view = node.partition_snapshot().unwrap();
            assert_eq!(view.applied_index, cut.applied_index + 1);
            assert_eq!(view.commit_index, view.applied_index);
            assert_eq!(view.value_prefixes, cut.value_prefixes);
            assert_eq!(view.primary_rebalance.as_ref(), Some(&wave));
            assert!(node.command_applied(&envelope.command_id));
        }
        eprintln!("PLAN018 start_same_term config_roundtrip={change_voters} original={} intervening_cut={} activated=true",before.applied_index,cut.applied_index);
    }
}
