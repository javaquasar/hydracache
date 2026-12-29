use super::*;
use crate::imap_value_repair::RepairStep;
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter};

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum During {
    FirstProbe,
    SecondProbe,
    LastEcho,
    InFlightRead,
    ReadDelivered,
    Storage,
}

#[tokio::test(start_paused = true)]
async fn plan020_revalidate_after_second_epoch_change() {
    for when in [
        During::FirstProbe,
        During::SecondProbe,
        During::LastEcho,
        During::InFlightRead,
        During::ReadDelivered,
        During::Storage,
    ] {
        for full_retry in [true, false] {
            revalidate(when, full_retry).await;
        }
    }
}

async fn revalidate(when: During, full_retry: bool) {
    let mut group =
        Group::with_backup_count(2, |member, replication| replica(member, replication, scope))
            .await;
    let gate = Arc::new(AfterEcho::default());
    let mut probes = track_probes_with_gate(&mut group, Some(gate.clone()));
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    let copies = &fixture.transport.replicas;
    let (proposal, release) = fixture.owner.pause_put_reply();
    let input = ClientRequestEnvelope::new("revalidate", put(b"first"));
    let deadline = Instant::now() + Duration::from_millis(20);
    let mut op = std::pin::pin!(backend.write_at_proven("tenant", &input, 1024, deadline, None));
    let (prefix, initial) =
        proposed_with_proof(&mut cluster, &backend, &mut messages, op.as_mut(), proposal).await;
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let epoch = backend.raft.partition_snapshot().unwrap().epoch;
    release.send(()).unwrap();
    let first = next_probe(op.as_mut(), &mut probes, &copies[0], prefix, epoch).await;
    let mut contexts = vec![initial];
    let final_epoch;
    if when == During::FirstProbe {
        final_epoch = cancel_wave(&mut cluster, epoch);
        first.answer.send(ProbeAnswer::Exact).unwrap();
    } else {
        first.answer.send(ProbeAnswer::Exact).unwrap();
        let second = next_probe(op.as_mut(), &mut probes, &copies[1], prefix, epoch).await;
        if when == During::SecondProbe {
            final_epoch = cancel_wave(&mut cluster, epoch);
            second.answer.send(ProbeAnswer::Exact).unwrap();
        } else if when == During::LastEcho {
            second.answer.send(ProbeAnswer::HoldAfterProof).unwrap();
            assert!(poll_once(op.as_mut()).is_pending());
            assert!(poll_once(std::pin::pin!(gate.received.notified())).is_ready());
            final_epoch = cancel_wave(&mut cluster, epoch);
            gate.resume.notify_one();
        } else {
            second.answer.send(ProbeAnswer::Exact).unwrap();
            let old = next_quorum(op.as_mut(), &mut messages).await;
            contexts.push(quorum_context(&old));
            if when == During::InFlightRead {
                final_epoch = cancel_wave(&mut cluster, epoch);
                cluster.drain_until_idle([old]);
            } else {
                cluster.drain_until_idle([old]);
                if when == During::Storage {
                    let lane = fixture.owner.lane(prefix.partition).unwrap();
                    let _storage = lane.storage.try_lock().unwrap();
                    assert!(poll_once(op.as_mut()).is_pending());
                    assert!(poll_once(std::pin::pin!(lane.storage.queued.notified())).is_ready());
                    final_epoch = cancel_wave(&mut cluster, epoch);
                } else {
                    final_epoch = cancel_wave(&mut cluster, epoch);
                }
            }
        }
    }
    assert!(poll_once(op.as_mut()).is_pending());
    tokio::time::advance(Duration::from_millis(5)).await;
    let first = next_probe(op.as_mut(), &mut probes, &copies[0], prefix, final_epoch).await;
    first.answer.send(ProbeAnswer::Exact).unwrap();
    let second = next_probe(op.as_mut(), &mut probes, &copies[1], prefix, final_epoch).await;
    if full_retry {
        second.answer.send(ProbeAnswer::Exact).unwrap();
        let read = next_quorum(op.as_mut(), &mut messages).await;
        let context = quorum_context(&read);
        assert!(!contexts.contains(&context));
        contexts.push(context);
        cluster.drain_until_idle([read]);
        assert_eq!(op.await, Ok((ClientResponse::Stored, Some(prefix.into()))));
    } else {
        tokio::time::advance(deadline - Instant::now()).await;
        assert_eq!(op.await, Err(ambiguous()));
        assert!(second.answer.send(ProbeAnswer::Exact).is_err());
        assert!(messages.try_recv().is_err());
    }
    assert_first_effect(&cluster, &fixture, prefix);
    fresh_get(&backend, &mut cluster, prefix, &contexts).await;
    eprintln!("revalidate phase={when:?} full_retry={full_retry} F={epoch:?}->{final_epoch:?} contexts={contexts:02x?}");
}

#[tokio::test(start_paused = true)]
async fn plan027_configuration_during_probe_restarts_confirmation() {
    configuration_revalidate(ConfigurationCut::Probe).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_configuration_after_proof_restarts_confirmation() {
    configuration_revalidate(ConfigurationCut::Proof).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_old_context_after_configuration_never_reaches_callback() {
    configuration_revalidate(ConfigurationCut::Response).await;
}

#[derive(Clone, Copy)]
enum ConfigurationCut {
    Probe,
    Proof,
    Response,
}

async fn configuration_revalidate(cut: ConfigurationCut) {
    let mut group = Group::new().await;
    let mut probes = track_probes(&mut group);
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    cluster.request_leadership_transfer(1, 3).unwrap();
    cluster.tick_node(3);
    assert_eq!(cluster.leader_id(), Some(3));
    let backup = &fixture.transport.replicas[0];
    let (proposal, release) = fixture.owner.pause_put_reply();
    let input = ClientRequestEnvelope::new("revalidate-configuration", put(b"first"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut op = std::pin::pin!(backend.write_at_proven("tenant", &input, 1024, deadline, None));
    let (prefix, initial) =
        proposed_with_proof(&mut cluster, &backend, &mut messages, op.as_mut(), proposal).await;
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let before = backend.raft.partition_snapshot().unwrap();
    release.send(()).unwrap();
    let probe = next_probe(op.as_mut(), &mut probes, backup, prefix, before.epoch).await;
    let filters = cluster.filters();
    if matches!(cut, ConfigurationCut::Response) {
        filters.add_filter(
            RaftPacketFilter::new()
                .from(3)
                .to(2)
                .message_type(MessageType::MsgReadIndexResp)
                .action(RaftFilterAction::Hold),
        );
    }
    let (held_probe, old_context) = if matches!(cut, ConfigurationCut::Probe) {
        (Some(probe), None)
    } else {
        probe.answer.send(ProbeAnswer::Exact).unwrap();
        let read = next_quorum(op.as_mut(), &mut messages).await;
        let context = quorum_context(&read);
        cluster.drain_until_idle([read]);
        (None, Some(context))
    };
    if matches!(cut, ConfigurationCut::Response) {
        let held = filters.held();
        let [response] = held.as_slice() else {
            panic!("expected exactly one held quorum response");
        };
        assert_eq!(
            &response.decode().unwrap().entries[0].data,
            old_context.as_ref().unwrap()
        );
    }
    cluster.propose_remove_voter(3, 1).unwrap();
    cluster.tick_node(3);
    let changed = backend.raft.partition_snapshot().unwrap();
    let mut voters = backend.raft.voter_ids().unwrap();
    voters.sort_unstable();
    assert_eq!(voters, vec![2, 3]);
    assert_eq!((changed.term, changed.epoch), (before.term, before.epoch));
    assert_eq!(changed.applied_index, before.applied_index + 1);
    if let Some(probe) = held_probe {
        probe.answer.send(ProbeAnswer::Exact).unwrap();
    }

    assert!(
        matches!(poll_once(op.as_mut()), std::task::Poll::Pending),
        "configuration change must restart the attempt"
    );
    assert!(
        messages.try_recv().is_err(),
        "an old probe must not issue a new ReadIndex"
    );
    tokio::time::advance(Duration::from_millis(5)).await;
    let fresh = next_probe(op.as_mut(), &mut probes, backup, prefix, changed.epoch).await;
    fresh.answer.send(ProbeAnswer::Exact).unwrap();
    let read = next_quorum(op.as_mut(), &mut messages).await;
    let context = quorum_context(&read);
    assert_ne!(context, initial);
    assert_ne!(Some(&context), old_context.as_ref());
    if matches!(cut, ConfigurationCut::Response) {
        filters.recover();
        cluster.drain_until_idle(filters.release_held());
        assert!(
            poll_once(op.as_mut()).is_pending(),
            "late response authorized the new attempt"
        );
    }
    cluster.drain_until_idle([read]);
    assert_eq!(op.await, Ok((ClientResponse::Stored, Some(prefix.into()))));
    assert!(probes.try_recv().is_err());
    assert_eq!(
        backend.raft.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
        prefix
    );
}

#[tokio::test(start_paused = true)]
async fn plan027_joint_without_leave_expires_at_original_deadline() {
    use raft::eraftpb::{
        ConfChangeSingle, ConfChangeTransition, ConfChangeType, ConfChangeV2, Entry, EntryType,
        Message,
    };
    use raft::protocompat::PbMessageExt;

    let mut group = Group::new().await;
    let mut probes = track_probes(&mut group);
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = group;
    let leader = cluster.node(1);
    let (proposal, release) = fixture.owner.pause_put_reply();
    let input = ClientRequestEnvelope::new("joint-cut", put(b"first"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut op = std::pin::pin!(backend.write_at_proven("tenant", &input, 1024, deadline, None));
    let (prefix, _) =
        proposed_with_proof(&mut cluster, &backend, &mut messages, op.as_mut(), proposal).await;
    let effect = backend.raft.partition_snapshot().unwrap();

    let mut remove = ConfChangeSingle {
        node_id: 3,
        ..ConfChangeSingle::default()
    };
    remove.set_change_type(ConfChangeType::RemoveNode);
    let mut joint = ConfChangeV2 {
        changes: vec![remove],
        ..ConfChangeV2::default()
    };
    joint.set_transition(ConfChangeTransition::Explicit);
    let mut entry = Entry {
        data: joint.write_to_bytes().unwrap(),
        ..Entry::default()
    };
    entry.set_entry_type(EntryType::EntryConfChangeV2);
    let mut message = Message {
        from: 2,
        to: 1,
        entries: vec![entry],
        ..Message::default()
    };
    message.set_msg_type(MessageType::MsgPropose);
    cluster.drain_until_idle(
        leader
            .step(RaftWireMessage::encode(&message).unwrap())
            .unwrap(),
    );
    cluster.tick_node(1);
    let after = backend.raft.partition_snapshot().unwrap();
    let mut voters = backend.raft.voter_ids().unwrap();
    voters.sort_unstable();
    assert_eq!(voters, vec![1, 2]);
    assert_eq!((after.term, after.epoch), (effect.term, effect.epoch));
    assert_eq!(after.applied_index, effect.applied_index + 1);
    assert_eq!(after.value_prefixes[&prefix.partition], prefix);
    release.send(()).unwrap();
    assert!(
        poll_once(op.as_mut()).is_pending(),
        "joint configuration must wait for an applied leave"
    );
    assert!(messages.try_recv().is_err());
    assert!(probes.try_recv().is_err());
    tokio::time::advance(deadline - Instant::now()).await;
    assert_eq!(op.await, Err(ambiguous()));
    assert_eq!(Instant::now(), deadline);
    assert!(messages.try_recv().is_err());
    assert!(probes.try_recv().is_err());
}

#[tokio::test(start_paused = true)]
async fn plan020_exact_images_and_echo_required_on_both_slots() {
    for missing in [ProbeAnswer::EmptyImage, ProbeAnswer::WrongEcho] {
        let mut group =
            Group::with_backup_count(2, |member, replication| replica(member, replication, scope))
                .await;
        let mut probes = track_probes(&mut group);
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = group;
        let (proposal, release) = fixture.owner.pause_put_reply();
        let input = ClientRequestEnvelope::new("two-slots", put(b"first"));
        let deadline = Instant::now() + Duration::from_millis(9);
        let mut op =
            std::pin::pin!(backend.write_at_proven("tenant", &input, 1024, deadline, None));
        let (prefix, initial) =
            proposed_with_proof(&mut cluster, &backend, &mut messages, op.as_mut(), proposal).await;
        start_wave(&mut cluster, &fixture.owner, unrelated);
        let epoch = backend.raft.partition_snapshot().unwrap().epoch;
        release.send(()).unwrap();
        for round in 0..2 {
            for (slot, copy) in fixture.transport.replicas.iter().enumerate() {
                let probe = next_probe(op.as_mut(), &mut probes, copy, prefix, epoch).await;
                probe
                    .answer
                    .send(if slot == 0 {
                        ProbeAnswer::Exact
                    } else {
                        missing
                    })
                    .unwrap();
            }
            assert!(poll_once(op.as_mut()).is_pending());
            assert!(messages.try_recv().is_err());
            if round == 0 {
                tokio::time::advance(Duration::from_millis(5)).await;
            }
        }
        assert_eq!(op.await, Err(ambiguous()));
        assert_eq!(Instant::now(), deadline);
        assert_first_effect(&cluster, &fixture, prefix);
        fresh_get(&backend, &mut cluster, prefix, &[initial]).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan020_confirmation_rejects_replaced_pending_and_leader() {
    for change_leader in [false, true] {
        let mut group = Group::new().await;
        let mut probes = track_probes(&mut group);
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = group;
        let (proposal, release) = fixture.owner.pause_put_reply();
        let input = ClientRequestEnvelope::new("different-pending", put(b"first"));
        let mut op = std::pin::pin!(backend.write_at_proven(
            "tenant",
            &input,
            1024,
            Instant::now() + WRITE_WAIT,
            None
        ));
        let (prefix, initial) =
            proposed_with_proof(&mut cluster, &backend, &mut messages, op.as_mut(), proposal).await;
        start_wave(&mut cluster, &fixture.owner, unrelated);
        let epoch = backend.raft.partition_snapshot().unwrap().epoch;
        release.send(()).unwrap();
        let probe = next_probe(
            op.as_mut(),
            &mut probes,
            &fixture.transport.replicas[0],
            prefix,
            epoch,
        )
        .await;
        probe.answer.send(ProbeAnswer::Exact).unwrap();
        let proof = next_quorum(op.as_mut(), &mut messages).await;
        let context = quorum_context(&proof);
        cluster.drain_until_idle([proof]);
        if change_leader {
            cluster.request_leadership_transfer(1, 3).unwrap();
            cluster.tick_node(3);
            assert_eq!(cluster.leader_id(), Some(3));
        } else {
            let applied = fixture
                .transport
                .last
                .lock()
                .unwrap()
                .clone()
                .unwrap()
                .mutation;
            let mut unrelated_pending = applied.clone();
            unrelated_pending.previous = prefix.digest;
            unrelated_pending.record = next_record(
                prefix.partition,
                epoch,
                Some(prefix),
                Some(b"third".to_vec()),
            )
            .unwrap();
            assert_eq!(
                fixture
                    .owner
                    .journal
                    .apply(Some(prefix), unrelated_pending, true)
                    .unwrap(),
                ApplyResult::Flushed
            );
            assert!(!fixture.owner.journal.has_pending(&applied).unwrap());
            assert!(fixture
                .owner
                .journal
                .view(prefix.partition)
                .unwrap()
                .covers(Some(prefix)));
        }
        assert_eq!(op.await, Err(ambiguous()), "leader_changed={change_leader}");
        assert_eq!(
            backend.raft.partition_snapshot().unwrap().value_prefixes[&prefix.partition],
            prefix
        );
        assert_first_effect(&cluster, &fixture, prefix);
        fresh_get(&backend, &mut cluster, prefix, &[initial, context]).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan020_confirmation_rechecks_applied_cut() {
    for fault in [
        "leader-during-probe",
        "generation-during-probe",
        "generation-after-proof",
        "successor-after-proof",
        "unrelated-index",
    ] {
        let mut group = Group::new().await;
        let mut probes = track_probes(&mut group);
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = group;
        let (proposal, release) = fixture.owner.pause_put_reply();
        let input = ClientRequestEnvelope::new("authority-cut", put(b"first"));
        let mut op = std::pin::pin!(backend.write_at_proven(
            "tenant",
            &input,
            1024,
            Instant::now() + WRITE_WAIT,
            None
        ));
        let (prefix, initial) =
            proposed_with_proof(&mut cluster, &backend, &mut messages, op.as_mut(), proposal).await;
        start_wave(&mut cluster, &fixture.owner, unrelated);
        let current = backend.raft.partition_snapshot().unwrap();
        let backup = &fixture.transport.replicas[0];
        release.send(()).unwrap();
        let probe = next_probe(op.as_mut(), &mut probes, backup, prefix, current.epoch).await;
        let mut contexts = vec![initial];
        let delayed_probe = if fault.ends_with("during-probe") {
            Some(probe)
        } else {
            probe.answer.send(ProbeAnswer::Exact).unwrap();
            let proof = next_quorum(op.as_mut(), &mut messages).await;
            contexts.push(quorum_context(&proof));
            cluster.drain_until_idle([proof]);
            None
        };
        let lane = fixture.owner.lane(prefix.partition).unwrap();
        if fault.starts_with("generation") {
            let proposer = cluster.node(3);
            let mut join = std::pin::pin!(proposer.join_member(
                ClusterCandidate::member(backup.local.node.as_str())
                    .generation(backup.local.generation.next())
            ));
            assert!(poll_once(join.as_mut()).is_pending());
            {
                let _storage = lane.storage.try_lock().unwrap();
                if delayed_probe.is_none() {
                    assert!(poll_once(op.as_mut()).is_pending());
                    assert!(poll_once(std::pin::pin!(lane.storage.queued.notified())).is_ready());
                }
                cluster.drain_until_idle(proposer.take_outbound_messages());
                cluster.tick_node(1);
            }
            join.await.unwrap();
        } else if fault == "leader-during-probe" {
            cluster.request_leadership_transfer(1, 3).unwrap();
            cluster.tick_node(3);
            assert_eq!(cluster.leader_id(), Some(3));
        } else {
            let leader = cluster.node(1);
            let next = if fault == "unrelated-index" {
                let prior = current.value_prefixes[&unrelated];
                PartitionValuePrefix {
                    partition: unrelated,
                    epoch: current.epoch,
                    version: prior.version + 1,
                    digest: [9; 32],
                    previous: prior.digest,
                }
            } else {
                let mut next = fixture
                    .transport
                    .last
                    .lock()
                    .unwrap()
                    .clone()
                    .unwrap()
                    .mutation;
                next.record = next_record(
                    prefix.partition,
                    current.epoch,
                    Some(prefix),
                    Some(b"next".to_vec()),
                )
                .unwrap();
                next.previous = prefix.digest;
                for copy in [&fixture.owner, backup] {
                    assert_eq!(
                        copy.journal
                            .apply(Some(prefix), next.clone(), true)
                            .unwrap(),
                        ApplyResult::Flushed
                    );
                }
                next.certificate()
            };
            {
                let _storage = lane.storage.try_lock().unwrap();
                assert!(poll_once(op.as_mut()).is_pending());
                assert!(poll_once(std::pin::pin!(lane.storage.queued.notified())).is_ready());
                leader.propose_value_prefix(next).unwrap();
                cluster.drain_until_idle(leader.take_outbound_messages());
                cluster.tick_node(1);
            }
            let after = backend.raft.partition_snapshot().unwrap();
            assert_eq!(after.applied_index, current.applied_index + 1);
            assert_eq!(after.epoch, current.epoch);
            assert_eq!(after.value_prefixes[&next.partition], next);
        }
        if let Some(probe) = delayed_probe {
            probe.answer.send(ProbeAnswer::Exact).unwrap();
        }
        let reply = op.await;
        if fault == "unrelated-index" {
            assert_eq!(reply, Ok((ClientResponse::Stored, Some(prefix.into()))));
            assert_first_effect(&cluster, &fixture, prefix);
            fresh_get(&backend, &mut cluster, prefix, &contexts).await;
        } else {
            assert_eq!(reply, Err(ambiguous()), "{fault}");
            let stored =
                backend.raft.partition_snapshot().unwrap().value_prefixes[&prefix.partition];
            if fault == "successor-after-proof" {
                assert_eq!(stored.previous, prefix.digest);
                assert_single_prefix_proposal(&cluster, prefix);
                assert_eq!(
                    fixture
                        .owner
                        .assert_put_history(stored, &[b"first", b"next"]),
                    backup.assert_put_history(stored, &[b"first", b"next"])
                );
            } else {
                assert_eq!(stored, prefix);
                assert_first_effect(&cluster, &fixture, prefix);
            }
        }
    }
}

#[derive(Clone, Copy, Debug)]
enum OriginalAckFault {
    Generation,
    Version,
    Prefix,
}

struct OriginalAcks {
    peer: Arc<PeerTransport>,
    target: PartitionMember,
    fault: OriginalAckFault,
}

#[async_trait::async_trait]
impl ReplicaTransport for OriginalAcks {
    async fn apply(&self, request: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        let corrupt = request.target == self.target;
        let mut ack = self.peer.apply(request).await?;
        if corrupt {
            match self.fault {
                OriginalAckFault::Generation => {
                    ack.replica.generation = ack.replica.generation.next();
                }
                OriginalAckFault::Version => ack.version += 1,
                OriginalAckFault::Prefix => ack.prefix.digest[0] ^= 1,
            }
        }
        Ok(ack)
    }

    async fn probe(&self, request: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        self.peer.probe(request).await
    }
}

#[tokio::test(start_paused = true)]
async fn plan020_confirmation_requires_every_original_ack() {
    let cases = (0..2).flat_map(|slot| {
        [
            OriginalAckFault::Generation,
            OriginalAckFault::Version,
            OriginalAckFault::Prefix,
        ]
        .map(|fault| Some((slot, fault)))
    });
    for fault in cases.chain([None]) {
        let Group {
            mut cluster,
            fixture,
            mut backend,
            mut messages,
            ..
        } = Group::with_backup_count(2, |member, replication| replica(member, replication, scope))
            .await;
        let copies = &fixture.transport.replicas;
        assert_eq!(copies.len(), 2);
        if let Some((slot, fault)) = fault {
            backend.value_transport = Some(Arc::new(OriginalAcks {
                peer: fixture.transport.clone(),
                target: copies[slot].local.clone(),
                fault,
            }));
        }
        let cut = backend.raft.partition_snapshot().unwrap();
        let voters = [1, 2, 3];
        let before = voters.map(|voter| cluster.node(voter).command_results());
        let request = ClientRequestEnvelope::new("original-acks", put(b"first"));
        let deadline = Instant::now() + WRITE_WAIT;
        let mut op =
            std::pin::pin!(backend.write_at_proven("tenant", &request, 1024, deadline, None));
        let quorum = next_quorum(op.as_mut(), &mut messages).await;
        let initial = quorum_context(&quorum);
        cluster.drain_until_idle([quorum]);
        let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
        cluster.tick_node(cluster.leader_id().unwrap());
        let after = voters.map(|voter| cluster.node(voter).command_results());
        let proposals =
            after.iter().map(Vec::len).sum::<usize>() - before.iter().map(Vec::len).sum::<usize>();
        let last = fixture.transport.last.lock().unwrap().clone().unwrap();
        let prefix = last.mutation.certificate();
        let contacted = fault.map_or(2, |(slot, _)| slot + 1);
        let acks = fixture.transport.acks.lock().unwrap().clone();
        eprintln!(
            "original ACK fault={fault:?} P={prefix:?} proposals={proposals} reply={reply:?}"
        );

        assert_eq!(prefix.epoch, cut.epoch);
        if fault.is_some() {
            assert_eq!(reply, Err(ambiguous()), "{fault:?}");
            assert_eq!(after, before, "{fault:?} submitted a Raft proposal");
            for voter in voters {
                let view = cluster.node(voter).partition_snapshot().unwrap();
                assert_eq!(view.applied_index, cut.applied_index);
                assert!(!view.value_prefixes.contains_key(&prefix.partition));
            }
            assert!(fixture.owner.journal.has_pending(&last.mutation).unwrap());
            for (slot, copy) in copies.iter().enumerate() {
                assert_eq!(
                    copy.journal.has_pending(&last.mutation).unwrap(),
                    slot < contacted,
                    "{fault:?}, slot {slot}"
                );
            }
        } else {
            assert_eq!(reply, Ok((ClientResponse::Stored, Some(prefix.into()))));
            assert_first_effect(&cluster, &fixture, prefix);
            fresh_get(&backend, &mut cluster, prefix, &[initial]).await;
        }
        assert_eq!(acks.len(), contacted, "{fault:?}");
        for (ack, copy) in acks.iter().zip(copies) {
            // PeerTransport records the real ACK before the wrapper changes the wire reply.
            assert_eq!(
                *ack,
                ReplicaApplyAck {
                    version: last.version,
                    replica: copy.local.clone(),
                    prefix,
                },
                "{fault:?}"
            );
        }
    }
}

struct RepairGate {
    raft: Arc<RaftMetadataRuntime>,
    spare: Arc<ValueReplica>,
    entered_install: Semaphore,
    finish_install: Semaphore,
    entered_delta: Semaphore,
    finish_delta: Semaphore,
}

#[async_trait::async_trait]
impl ReplicaTransport for RepairGate {
    async fn apply(&self, _: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        panic!("repair sends the image protocol")
    }
    async fn probe(&self, _: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        panic!("repair sends the image protocol")
    }
    async fn repair(&self, request: RepairRequest) -> CacheResult<RepairReceipt> {
        let phase = match request.step {
            RepairStep::Install => Some((&self.entered_install, &self.finish_install)),
            RepairStep::Delta { .. } => Some((&self.entered_delta, &self.finish_delta)),
            _ => None,
        };
        let owner = request.manifest.plan.owner.node.clone();
        let epoch = request.manifest.plan.old_epoch.value();
        let receipt = self
            .spare
            .receive_repair(&self.raft, owner.as_str(), epoch, request)?;
        if let Some((entered, resume)) = phase {
            entered.add_permits(1);
            resume.acquire().await.unwrap().forget();
        }
        Ok(receipt)
    }
}

#[tokio::test(start_paused = true)]
async fn plan020_writer_blocks_handoff_until_decision() {
    for repair in [false, true] {
        writer_blocks(repair).await;
    }
}

async fn writer_blocks(repair: bool) {
    let mut group = Group::new().await;
    let mut probes = track_probes(&mut group);
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    let owner = &fixture.owner;
    let backup = &fixture.transport.replicas[0];
    let p = fixture.partition;
    let input = ClientRequestEnvelope::new("seed", put(b"seed"));
    let seed = backend.write_at_proven("tenant", &input, 1024, Instant::now() + WRITE_WAIT, None);
    assert_eq!(
        drive(&mut cluster, &mut messages, std::pin::pin!(seed))
            .await
            .unwrap()
            .0,
        ClientResponse::Stored
    );
    cluster.tick_node(1);
    let before = backend.raft.partition_snapshot().unwrap();
    let spare = before
        .members
        .iter()
        .find(|member| member.node_id != owner.local.node && member.node_id != backup.local.node)
        .unwrap();
    let target = PartitionMember {
        node: spare.node_id.clone(),
        generation: spare.generation,
    };
    let gate = RepairGate {
        raft: cluster.node(1),
        spare: replica(target.clone(), owner.replication, scope),
        entered_install: Semaphore::new(0),
        finish_install: Semaphore::new(0),
        entered_delta: Semaphore::new(0),
        finish_delta: Semaphore::new(0),
    };
    let (sink, mut controls) = record_requests();
    let mut repair_op = std::pin::pin!(owner.repair_backup(
        &backend.raft,
        &sink,
        &gate,
        p,
        backup.local.clone(),
        target
    ));
    if repair {
        drive(&mut cluster, &mut controls, std::pin::pin!(async {
            tokio::select! {
                result = &mut repair_op => panic!("repair completed before snapshot install: {result:?}"),
                permit = gate.entered_install.acquire() => permit.unwrap().forget(),
            }
        })).await;
        let middle = ClientRequestEnvelope::new("capture-delta", put(b"middle"));
        let middle =
            backend.write_at_proven("tenant", &middle, 1024, Instant::now() + WRITE_WAIT, None);
        assert_eq!(
            drive(&mut cluster, &mut messages, std::pin::pin!(middle))
                .await
                .unwrap()
                .0,
            ClientResponse::Stored
        );
        cluster.tick_node(1);
        gate.finish_install.add_permits(1);
        drive(&mut cluster, &mut controls, std::pin::pin!(async {
            tokio::select! {
                result = &mut repair_op => panic!("repair completed before delta ACK: {result:?}"),
                permit = gate.entered_delta.acquire() => permit.unwrap().forget(),
            }
        })).await;
    }
    let input = ClientRequestEnvelope::new("writer-busy", put(b"final"));
    let deadline = Instant::now() + WRITE_WAIT;
    let (proposal, release) = owner.pause_put_reply();
    let mut op = std::pin::pin!(backend.write_at_proven("tenant", &input, 1024, deadline, None));
    let (prefix, _) =
        proposed_with_proof(&mut cluster, &backend, &mut messages, op.as_mut(), proposal).await;
    start_wave(&mut cluster, owner, unrelated);
    let epoch = backend.raft.partition_snapshot().unwrap().epoch;
    let epoch = cancel_wave(&mut cluster, epoch);
    release.send(()).unwrap();
    let probe = next_probe(op.as_mut(), &mut probes, backup, prefix, epoch).await;
    let writer = owner.lane(p).unwrap();
    assert!(writer.writer.try_acquire().is_err());
    let (namespace, key) = parts();
    let get = ClientRequest::Get { ns: namespace, key };
    let read = backend
        .read
        .read_at_proven("tenant", &get, deadline, Some(epoch));
    assert_eq!(
        drive(&mut cluster, &mut messages, std::pin::pin!(read))
            .await
            .unwrap()
            .0,
        ClientResponse::Value {
            value: Some(b"final".to_vec())
        }
    );
    if repair {
        gate.finish_delta.add_permits(1);
        assert!(poll_once(repair_op.as_mut()).is_pending());
        assert!(controls.try_recv().is_err());
        probe.answer.send(ProbeAnswer::Exact).unwrap();
        assert_eq!(
            drive(&mut cluster, &mut messages, op.as_mut()).await,
            Ok((ClientResponse::Stored, Some(prefix.into())))
        );
        let result = drive(&mut cluster, &mut controls, repair_op.as_mut()).await;
        assert!(result
            .unwrap_err()
            .to_string()
            .contains("placement changed during catch-up"));
        assert!(!backend
            .raft
            .partition_snapshot()
            .unwrap()
            .value_repairs
            .contains_key(&p));
        assert_eq!(
            owner.assert_put_history(prefix, &[b"seed", b"middle", b"final"]),
            backup.assert_put_history(prefix, &[b"seed", b"middle", b"final"])
        );
    } else {
        let leader = cluster.node(1);
        let wave_id = ClusterEpoch::new(epoch.value() + 1);
        leader
            .propose_primary_rebalance(hydracache::PrimaryRebalanceCommand::Start {
                id: wave_id,
                scope: owner.repair_scope(),
                sync_backups: 1,
                tasks: vec![hydracache::PrimaryTransferTask {
                    partition: p,
                    source: owner.local.clone(),
                    target: backup.local.clone(),
                    recovery: false,
                }],
            })
            .unwrap();
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(1);
        let mut handoff = std::pin::pin!(owner.drive_primary_wave(
            &backend.raft,
            &sink,
            fixture.transport.as_ref()
        ));
        assert!(poll_once(handoff.as_mut()).is_pending());
        assert!(controls.try_recv().is_err());
        assert_eq!(backend.raft.partition_snapshot().unwrap().epoch, wave_id);
        probe.answer.send(ProbeAnswer::Exact).unwrap();
        assert_eq!(op.await, Err(ambiguous()));
        drive(&mut cluster, &mut controls, handoff.as_mut())
            .await
            .unwrap();
        let new = backend.raft.partition_snapshot().unwrap();
        assert_eq!(new.value_promotions[&p].required, Some(prefix));
        assert_eq!(new.value_prefixes[&p], prefix);
        assert_eq!(
            owner.assert_put_history(prefix, &[b"seed", b"final"]),
            backup.assert_put_history(prefix, &[b"seed", b"final"])
        );
    }
    assert_single_prefix_proposal(&cluster, prefix);
    assert!(writer.writer.try_acquire().is_ok());
    assert!(writer.storage.try_lock().is_ok());
}
