use super::*;
use std::sync::atomic::AtomicUsize;

#[derive(Clone, Copy, Debug)]
enum AckField {
    Slot,
    Generation,
    Wire,
    Digest,
    Previous,
    Version,
}

struct CountedLink {
    peer: Arc<PeerTransport>,
    fault: Option<(PartitionMember, AckField)>,
    calls: Mutex<Vec<ReplicaApply>>,
    probes: AtomicUsize,
}

#[async_trait::async_trait]
impl ReplicaTransport for CountedLink {
    async fn apply(&self, message: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        self.calls.lock().unwrap().push(message.clone());
        let mut ack = self.peer.apply(message).await?;
        if let Some((_, field)) = self
            .fault
            .as_ref()
            .filter(|(target, _)| *target == ack.replica)
        {
            match field {
                AckField::Slot => ack.replica = self.peer.source.clone(),
                AckField::Generation => ack.replica.generation = ack.replica.generation.next(),
                AckField::Wire => ack.version += 1,
                AckField::Digest => ack.prefix.digest[0] ^= 1,
                AckField::Previous => ack.prefix.previous[0] ^= 1,
                AckField::Version => ack.prefix.version += 1,
            }
        }
        Ok(ack)
    }

    async fn probe(&self, message: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        self.probes.fetch_add(1, Ordering::Relaxed);
        self.peer.probe(message).await
    }
}

fn track(group: &mut Group, fault: Option<(usize, AckField)>) -> Arc<CountedLink> {
    let peer = group.fixture.transport.clone();
    let fault = fault.map(|(slot, field)| (peer.replicas[slot].local.clone(), field));
    let link = Arc::new(CountedLink {
        peer,
        fault,
        calls: Mutex::default(),
        probes: AtomicUsize::new(0),
    });
    group.backend.value_transport = Some(link.clone());
    link
}

#[tokio::test(start_paused = true)]
async fn plan022_ordinary_write_has_zero_extra_rpcs() {
    use crate::imap_value_plane::pending::journal_cost::{Cost, COST};
    use std::cell::Cell;

    for backups in 0..=2 {
        let mut group =
            Group::with_backup_count(backups, |who, config| replica(who, config, scope)).await;
        for (certified, pinned) in [(false, false), (true, false), (true, true)] {
            if pinned {
                if backups == 0 {
                    continue;
                }
                group.pin_original_placement();
            }
            let link = track(&mut group, None);
            let installs = group.fixture.owner.owner_applies();
            let certificates = ValueJournal::certificate_calls();
            let request = ClientRequestEnvelope::new("ordinary", put(b"ordinary"));
            let op = COST.scope(Cell::new(Cost::default()), async {
                let result = group
                    .backend
                    .write_at_proven("tenant", &request, 1024, Instant::now() + WRITE_WAIT, None)
                    .await;
                (result, COST.with(Cell::get))
            });
            let mut proof_count = 0;
            let mut proposals = 0;
            let mut op = Box::pin(op);
            let (result, cost) = loop {
                tokio::select! {
                    biased;
                    reply = &mut op => break reply,
                    packet = group.messages.recv() => {
                        let packet = packet.unwrap();
                        match packet.decode().unwrap().get_msg_type() {
                            MessageType::MsgReadIndex => proof_count += 1,
                            MessageType::MsgPropose => proposals += 1,
                            kind => panic!("unexpected write packet {kind:?}"),
                        }
                        group.cluster.drain_until_idle([packet]);
                    }
                }
            };
            let calls = ValueJournal::certificate_calls() - certificates;
            let flushes = group.fixture.owner.owner_applies() - installs;
            let apply = link.calls.lock().unwrap().len();
            let probes = link.probes.load(Ordering::Relaxed);
            eprintln!("ordinary backup_count={backups} certified_pending={certified} pinned={pinned} ReadIndex={proof_count} proposals={proposals} Apply={apply} Probe={probes} owner_reads={} installs={} owner_flushes={flushes} certificates={calls}",
                cost.reads, cost.installs);
            assert_eq!(result.unwrap().0, ClientResponse::Stored);
            assert_eq!(
                (proof_count, proposals, apply, probes, flushes),
                (1, 1, backups, usize::from(pinned) * backups, 1)
            );
            assert_eq!(
                cost,
                Cost {
                    reads: 3 + usize::from(pinned),
                    installs: 1,
                    decisions: 1,
                }
            );
            // Readiness checks both copies. The older-epoch pending image
            // skips the retry certificate check, balancing the owner check.
            let expected_certificates = 1
                + backups
                + usize::from(certified) * (3 + backups)
                + usize::from(pinned) * backups;
            assert_eq!(calls, expected_certificates);
            drop(op);
            group.cluster.tick_node(1);
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_ordinary_direct_put_cost_is_unchanged() {
    use crate::imap_value_plane::pending::journal_cost::{Cost, COST};
    use crate::imap_value_plane::tests::epoch_reply::route_tests::{
        deliver_after_read_index, hold_round, Entry, Origin,
    };
    use std::cell::Cell;

    for (backups, pinned) in [(0, false), (1, false), (1, true), (2, false), (2, true)] {
        for leader in [false, true] {
            let mut group =
                Group::with_backup_count(backups, |who, config| replica(who, config, scope)).await;
            if pinned {
                group.pin_original_placement();
            }
            if leader {
                group.cluster.request_leadership_transfer(1, 2).unwrap();
                group.cluster.tick_node(2);
            }
            assert_eq!(group.cluster.leader_id(), Some(if leader { 2 } else { 1 }));
            let link = track(&mut group, None);
            let Group {
                mut cluster,
                fixture,
                backend,
                mut messages,
                ..
            } = group;
            let before = backend.raft.partition_snapshot().unwrap();
            let placement = fixture.owner.placement(&before, fixture.partition).unwrap();
            let raft = backend.raft.clone();
            let certificates = ValueJournal::certificate_calls();
            let entry = Entry::new(backend);
            let (response, cost) = COST.scope(Cell::new(Cost::default()), async {
                let request = ClientRequestEnvelope::new("ordinary-direct", put(b"ordinary"));
                let mut attempt = std::pin::pin!(entry.dispatch(
                    Origin::Unarmed, &placement, request, Instant::now() + WRITE_WAIT,
                ));
                let (_, quorum) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, leader).await;
                cluster.drain_until_idle(quorum);
                let response = loop {
                    tokio::select! {
                        biased;
                        response = attempt.as_mut() => break response,
                        message = messages.recv() => deliver_after_read_index(&mut cluster, message.unwrap()),
                    }
                };
                while let Ok(message) = messages.try_recv() {
                    deliver_after_read_index(&mut cluster, message);
                }
                (response, COST.with(Cell::get))
            }).await;
            let after = raft.partition_snapshot().unwrap();
            let calls = ValueJournal::certificate_calls() - certificates;
            assert_eq!(response, Ok(ClientResponse::Stored));
            assert_eq!(after.commit_index, before.commit_index + 1);
            assert_eq!(fixture.owner.owner_applies(), 1);
            assert_eq!(link.calls.lock().unwrap().len(), backups);
            assert_eq!(
                link.probes.load(Ordering::Relaxed),
                usize::from(pinned) * backups
            );
            assert_eq!(
                cost,
                Cost {
                    reads: 3 + usize::from(pinned),
                    installs: 1,
                    decisions: 1
                }
            );
            // These writes start with an empty prior. The owner reuses the
            // prepare-time certificate for the watch, proposal and diagnostics.
            let expected_certificates = 1 + backups;
            assert_eq!(
                calls, expected_certificates,
                "backups={backups} pinned={pinned} leader={leader}"
            );
            eprintln!(
                "ordinary PUT: backups={backups} pinned={pinned} leader={leader} Q=1 certified=1 Apply={} coverage={} journal={cost:?} certificates={calls}",
                link.calls.lock().unwrap().len(), link.probes.load(Ordering::Relaxed)
            );
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_completion_requires_every_exact_ack() {
    for (backups, fault) in (0..=2)
        .map(|count| (count, None))
        .chain((0..2).flat_map(|slot| {
            [
                AckField::Slot,
                AckField::Generation,
                AckField::Wire,
                AckField::Digest,
                AckField::Previous,
                AckField::Version,
            ]
            .map(|field| (2, Some((slot, field))))
        }))
    {
        let mut group =
            Group::with_backup_count(backups, |who, config| replica(who, config, scope)).await;
        let (p, held, _) = hold_proposal(&mut group).await;
        let untouched = group.backend.raft.partition_snapshot().unwrap();
        let link = track(&mut group, fault);
        let other = same_partition_key(&group);
        let started = Instant::now();
        let wall = std::time::Instant::now();
        let reply = write(
            &mut group,
            ClientRequestEnvelope::new("b", put_key(other.clone(), b"second")),
        )
        .await;
        let calls = link.calls.lock().unwrap();
        eprintln!("backup_count={backups} fault={fault:?} elapsed={:?} wall={:?} Apply={} Probe={} reply={reply:?}",
            started.elapsed(), wall.elapsed(), calls.len(), link.probes.load(Ordering::Relaxed));
        if let Some((slot, _)) = fault {
            assert_eq!(reply, Err(before_apply()));
            assert_eq!(group.backend.raft.partition_snapshot().unwrap(), untouched);
            assert!(!group.cluster.delivered().contains(&held));
            assert_eq!(calls.len(), slot + 1);
            assert_eq!(link.probes.load(Ordering::Relaxed), 0);
            assert!(calls.iter().all(|apply| apply.mutation.certificate() == p));
        } else {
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
            assert_eq!(calls.len(), 2 * backups);
            assert_eq!(link.probes.load(Ordering::Relaxed), backups);
            assert!(calls[..backups]
                .iter()
                .all(|apply| apply.mutation.certificate() == p));
            group.cluster.tick_node(1);
            let q = prefix(&group).unwrap();
            assert!(calls[backups..]
                .iter()
                .all(|apply| apply.mutation.certificate() == q));
            assert_event(&group, q, p, &parts().1, b"first");
            assert_event(&group, q, q, &other, b"second");
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_successor_waits_for_every_backup_to_apply_p() {
    let mut group = Group::new().await;
    let (p, _, Some(a)) = hold_proposal(&mut group).await else {
        unreachable!()
    };
    group.cluster.filters().isolate(3, [1, 2]);
    let next = ClientRequestEnvelope::new("b", put(b"second"));
    let outcome = write(&mut group, next.clone()).await;
    assert_eq!(outcome, Err(before_apply()));
    assert_eq!(prefix(&group), Some(p));
    assert!(!group
        .cluster
        .node(3)
        .partition_snapshot()
        .unwrap()
        .value_prefixes
        .contains_key(&p.partition));
    assert!(group
        .fixture
        .owner
        .journal
        .has_pending(&a.mutation)
        .unwrap());
    assert!(group.fixture.transport.replicas[0]
        .journal
        .has_pending(&a.mutation)
        .unwrap());
    group.cluster.filters().recover();
    group.cluster.tick_node(1);
    assert_eq!(
        group
            .cluster
            .node(3)
            .partition_snapshot()
            .unwrap()
            .value_prefixes[&p.partition],
        p
    );
    assert_eq!(
        write(&mut group, next).await.unwrap().0,
        ClientResponse::Stored
    );
    group.cluster.tick_node(1);
    let q = prefix(&group).unwrap();
    assert_event(&group, q, p, &parts().1, b"first");
    assert_event(&group, q, q, &parts().1, b"second");
}

#[tokio::test(start_paused = true)]
async fn plan022_late_proposals_have_one_effect() {
    for original_first in [true, false] {
        let mut group = Group::new().await;
        let (p, original, Some(apply)) = hold_proposal(&mut group).await else {
            unreachable!()
        };
        let Group {
            fixture,
            backend,
            cluster,
            messages,
            ..
        } = &mut group;
        let link = &fixture.transport;
        link.hold_ack.store(original_first, Ordering::Release);
        let b = ClientRequestEnvelope::new("b", put(b"second"));
        let mut b = Box::pin(backend.write_at_proven(
            "tenant",
            &b,
            1024,
            Instant::now() + WRITE_WAIT,
            None,
        ));
        let first = next_quorum(b.as_mut(), messages).await;
        let first_context = quorum_context(&first);
        cluster.drain_until_idle([first]);
        if original_first {
            tokio::select! {
                result = &mut b => panic!("B completed before predecessor ACK: {result:?}"),
                permit = link.entered.acquire() => permit.unwrap().forget(),
            }
            cluster.drain_until_idle([original.clone()]);
            cluster.tick_node(1);
            link.hold_ack.store(false, Ordering::Release);
            link.release.add_permits(1);
        } else {
            let repeated = next_quorum(b.as_mut(), messages).await;
            assert_eq!(proposed_prefix(&repeated), p);
            cluster.drain_until_idle([repeated]);
            cluster.tick_node(1);
        }
        let after_p = backend.raft.partition_snapshot().unwrap();
        assert_eq!(after_p.value_prefixes[&p.partition], p);
        assert!(link.apply(apply.clone()).await.is_err());
        let second = next_quorum(b.as_mut(), messages).await;
        let second_context = quorum_context(&second);
        assert_ne!(first_context, second_context);
        cluster.drain_until_idle([second]);
        assert_eq!(
            drive(cluster, messages, b.as_mut()).await.unwrap().0,
            ClientResponse::Stored
        );
        drop(b);
        cluster.tick_node(1);
        let q = backend.raft.partition_snapshot().unwrap().value_prefixes[&p.partition];
        assert_eq!((q.version, q.previous), (p.version + 1, p.digest));
        if !original_first {
            cluster.drain_until_idle([original]);
            cluster.tick_node(1);
        }
        assert!(link.apply(apply).await.is_err());
        assert_eq!(
            backend.raft.partition_snapshot().unwrap().value_prefixes[&p.partition],
            q
        );
        for voter in 1..=3 {
            let envelopes = cluster.node(voter).command_envelopes();
            for certificate in [p, q] {
                assert_eq!(
                    envelopes
                        .iter()
                        .filter(|entry| entry.command
                            == hydracache::RaftMetadataCommand::CommitValuePrefix(certificate))
                        .count(),
                    1
                );
            }
        }
        assert_eq!(
            fixture.owner.assert_put_history(q, &[b"first", b"second"]),
            link.replicas[0].assert_put_history(q, &[b"first", b"second"])
        );
        eprintln!("original_first={original_first} P applied={} Q applied={} contexts={first_context:02x?}/{second_context:02x?}",
            after_p.applied_index, backend.raft.partition_snapshot().unwrap().applied_index);
    }
}

fn prefix_log_indexes(
    packets: &[RaftWireMessage],
    prefix: PartitionValuePrefix,
) -> std::collections::BTreeSet<u64> {
    packets
        .iter()
        .flat_map(|packet| {
            let mut message = packet.decode().unwrap();
            message.take_entries().into_iter().filter_map(move |entry| {
                let envelope =
                    hydracache_cluster_raft::RaftMetadataCommandEnvelope::decode(&entry.data)
                        .ok()?;
                (entry.index != 0
                    && envelope.command
                        == hydracache::RaftMetadataCommand::CommitValuePrefix(prefix))
                .then_some(entry.index)
            })
        })
        .collect()
}

#[tokio::test(start_paused = true)]
async fn plan022_both_sent_proposals_change_prefix_at_one_index() {
    for original_first in [true, false] {
        for late in [false, true] {
            let directory = tempfile::tempdir().unwrap();
            let mut group = Group::with_replicas(reopen_values(directory.path())).await;
            let (p, original, Some(apply)) = hold_proposal(&mut group).await else {
                unreachable!()
            };
            let b = ClientRequestEnvelope::new("b", put(b"second"));
            let Group {
                fixture,
                backend,
                cluster,
                messages,
                ..
            } = &mut group;
            let mut write_b = Box::pin(backend.write_at_proven(
                "tenant",
                &b,
                1024,
                Instant::now() + WRITE_WAIT,
                None,
            ));
            let first_read = next_quorum(write_b.as_mut(), messages).await;
            cluster.drain_until_idle([first_read]);
            let repeat = next_quorum(write_b.as_mut(), messages).await;
            assert_eq!(proposed_prefix(&repeat), p);
            for packet in [&original, &repeat] {
                assert_eq!((packet.from, packet.to), (2, 1));
            }
            assert_eq!(
                original.decode().unwrap().entries[0].data,
                repeat.decode().unwrap().entries[0].data
            );
            let leader = cluster.node(1);
            assert!(!leader
                .partition_snapshot()
                .unwrap()
                .value_prefixes
                .contains_key(&p.partition));
            let [first, second] = if original_first {
                [original, repeat]
            } else {
                [repeat, original]
            };
            let before_delivery = cluster.delivered().len();
            let effect_index = leader.snapshot().last_log_index + 1;
            cluster.drain_until_idle([first]);
            cluster.tick_node(1);
            assert_eq!(
                leader.partition_snapshot().unwrap().value_prefixes[&p.partition],
                p
            );
            assert_eq!(
                prefix_log_indexes(&cluster.delivered()[before_delivery..], p),
                [effect_index].into()
            );

            let mut second = Some(second);
            if !late {
                cluster.drain_until_idle(second.take());
                cluster.tick_node(1);
                assert_eq!(
                    leader.partition_snapshot().unwrap().value_prefixes[&p.partition],
                    p
                );
            }
            let second_read = next_quorum(write_b.as_mut(), messages).await;
            cluster.drain_until_idle([second_read]);
            assert_eq!(
                drive(cluster, messages, write_b.as_mut()).await.unwrap().0,
                ClientResponse::Stored
            );
            drop(write_b);
            cluster.tick_node(1);
            let q = leader.partition_snapshot().unwrap().value_prefixes[&p.partition];
            assert_eq!((q.version, q.previous), (p.version + 1, p.digest));
            if late {
                // Replay the already-sent packet after recovering the owner and reserve.
                cluster.restart_node(2).unwrap();
                cluster.restart_node(3).unwrap();
                for voter in [2, 3] {
                    assert_eq!(
                        cluster
                            .node(voter)
                            .partition_snapshot()
                            .unwrap()
                            .value_prefixes[&p.partition],
                        q
                    );
                }
                cluster.drain_until_idle(second.take());
                cluster.tick_node(1);
            }
            let delivered = &cluster.delivered()[before_delivery..];
            assert_eq!(
                delivered
                    .iter()
                    .filter(|packet| {
                        let wire = packet.decode().unwrap();
                        wire.get_msg_type() == MessageType::MsgPropose
                            && proposed_prefix(packet) == p
                    })
                    .count(),
                2
            );
            let p_indexes = prefix_log_indexes(delivered, p);
            assert_eq!(p_indexes.len(), 2);
            assert_eq!(p_indexes.first(), Some(&effect_index));
            let q_indexes = prefix_log_indexes(delivered, q);
            assert_eq!(q_indexes.len(), 1);
            assert_eq!(p_indexes.last().unwrap() > q_indexes.first().unwrap(), late);
            assert!(fixture.transport.apply(apply).await.is_err());
            assert_event(&group, q, p, &parts().1, b"first");
            assert_event(&group, q, q, &parts().1, b"second");
            for voter in 1..=3 {
                assert_eq!(
                    group
                        .cluster
                        .node(voter)
                        .partition_snapshot()
                        .unwrap()
                        .value_prefixes[&p.partition],
                    q
                );
            }
            eprintln!("original_first={original_first} second_after_q={late} P physical={p_indexes:?} P effect={effect_index} Q effect={q_indexes:?}");
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_late_ack_cannot_authorize_successor() {
    let mut group = Group::new().await;
    write(&mut group, ClientRequestEnvelope::new("seed", put(b"base")))
        .await
        .unwrap();
    group.cluster.tick_node(1);
    let initial = prefix(&group).unwrap();
    let r0 = group.cluster.node(3).partition_snapshot().unwrap();
    let (p, _, Some(apply)) = hold_proposal(&mut group).await else {
        unreachable!()
    };
    struct ReplayAck {
        peer: Arc<PeerTransport>,
        p: PartitionValuePrefix,
    }
    #[async_trait::async_trait]
    impl ReplicaTransport for ReplayAck {
        async fn apply(&self, message: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
            let mut ack = self.peer.apply(message).await?;
            if ack.prefix != self.p {
                ack.prefix = self.p;
            }
            Ok(ack)
        }
        async fn probe(&self, message: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
            self.peer.probe(message).await
        }
    }
    let transport = group.fixture.transport.clone();
    group.backend.value_transport = Some(Arc::new(ReplayAck {
        peer: transport.clone(),
        p,
    }));
    assert_eq!(
        write(&mut group, ClientRequestEnvelope::new("b", put(b"second"))).await,
        Err(ambiguous())
    );
    assert_eq!(prefix(&group), Some(p));
    let q = last_apply(&group).mutation;
    assert_eq!(q.previous, p.digest);
    let backup = &transport.replicas[0];
    let prior_applies = backup.replica_applies();
    assert!(backup.journal.has_pending(&q).unwrap());
    assert_eq!(r0.value_prefixes[&p.partition], initial);
    assert_eq!(p.previous, initial.digest);
    assert!(backup
        .apply_replica(
            &r0,
            transport.source.node.as_str(),
            apply.epoch(),
            apply.clone()
        )
        .is_err());
    assert_eq!(backup.replica_applies(), prior_applies);
    assert!(transport.apply(apply).await.is_err());
    for copy in [&group.fixture.owner, &transport.replicas[0]] {
        assert!(copy.journal.has_pending(&q).unwrap());
        assert_eq!(
            copy.assert_put_history(p, &[b"base", b"first"]),
            group
                .fixture
                .owner
                .assert_put_history(p, &[b"base", b"first"])
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_two_writers_finish_one_predecessor() {
    let mut group = Group::new().await;
    let (p, _, _) = hold_proposal(&mut group).await;
    let Group {
        fixture,
        backend,
        cluster,
        messages,
        ..
    } = &mut group;
    let other = ClientRequestEnvelope::new("other", put(b"other"));
    let next = ClientRequestEnvelope::new("next", put(b"second"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut b = Box::pin(backend.write_at_proven("tenant", &next, 1024, deadline, None));
    let proof = next_quorum(b.as_mut(), messages).await;
    cluster.drain_until_idle([proof]);
    let link = &fixture.transport;
    link.hold_ack.store(true, Ordering::Release);
    tokio::select! {
        reply = &mut b => panic!("helper completed before ACK: {reply:?}"),
        permit = link.entered.acquire() => permit.unwrap().forget(),
    }
    assert_eq!(
        backend
            .write_at_proven("tenant", &other, 1024, deadline, None)
            .await,
        Err(before_apply())
    );
    let request = ClientRequest::Get {
        ns: parts().0,
        key: parts().1,
    };
    let get = backend
        .read
        .read_at_proven("tenant", &request, deadline, None);
    assert_eq!(
        drive(cluster, messages, std::pin::pin!(get))
            .await
            .unwrap()
            .0,
        ClientResponse::Value { value: None }
    );
    drop(b);
    link.hold_ack.store(false, Ordering::Release);
    let lane = fixture.owner.lane(p.partition).unwrap();
    assert!(lane.writer.try_acquire().is_ok());
    assert!(lane.storage.try_lock().is_ok());
    assert_eq!(
        write(&mut group, next).await.unwrap().0,
        ClientResponse::Stored
    );
    group.cluster.tick_node(1);
    let q = prefix(&group).unwrap();
    assert_event(&group, q, p, &parts().1, b"first");
    assert_event(&group, q, q, &parts().1, b"second");
}

pub(super) fn reopen_values(
    path: &Path,
) -> impl FnMut(PartitionMember, ReplicationConfig) -> Arc<ValueReplica> + '_ {
    move |who, config| {
        let volume = path.join(who.node.as_str());
        let started = std::time::Instant::now();
        let journal = loop {
            match ValueJournal::open(&volume) {
                Ok(journal) => break journal,
                Err(error) => {
                    let detail = error.to_string();
                    // Windows reports ERROR_LOCK_VIOLATION while Sled closes the old handle.
                    let locked = detail.contains("could not acquire lock")
                        && (detail.contains("WouldBlock")
                            || cfg!(windows) && detail.contains("Os { code: 33,"));
                    assert!(
                        locked && started.elapsed() < Duration::from_millis(250),
                        "reopen value volume: {error}"
                    );
                    std::thread::sleep(Duration::from_millis(5));
                }
            }
        };
        Arc::new(ValueReplica::with_journal(journal, who, scope(), config).unwrap())
    }
}

pub(super) fn detach(group: Group) -> (RuntimeRaftCluster, PartitionId) {
    let Group {
        cluster, unrelated, ..
    } = group;
    (cluster, unrelated)
}

#[tokio::test(start_paused = true)]
async fn plan022_reopen_preserves_pending_and_certified_history() {
    for certified in [false, true] {
        let directory = tempfile::tempdir().unwrap();
        let mut group = Group::with_replicas(reopen_values(directory.path())).await;
        let (p, held, Some(a)) = hold_proposal(&mut group).await else {
            unreachable!()
        };
        let snapshot_index = if certified {
            group.cluster.drain_until_idle([held.clone()]);
            group.cluster.tick_node(1);
            group.cluster.compact_applied_log_to_snapshot(2).unwrap()
        } else {
            0
        };
        let (mut cluster, unrelated) = detach(group);
        cluster.restart_node(2).unwrap();
        let mut group = Group::attach(
            cluster,
            p.partition,
            unrelated,
            reopen_values(directory.path()),
        );
        for copy in [&group.fixture.owner, &group.fixture.transport.replicas[0]] {
            assert!(copy.journal.has_pending(&a.mutation).unwrap());
        }
        assert_eq!(prefix(&group), certified.then_some(p));
        group.cluster.tick_node(1);
        get(
            &mut group,
            parts().1,
            certified.then_some(b"first".as_slice()),
            u64::from(certified),
        )
        .await;
        let other = same_partition_key(&group);
        assert_eq!(
            write(
                &mut group,
                ClientRequestEnvelope::new("b", put_key(other.clone(), b"second"))
            )
            .await
            .unwrap()
            .0,
            ClientResponse::Stored
        );
        group.cluster.tick_node(1);
        let q = prefix(&group).unwrap();
        assert_eq!(q.previous, p.digest);
        assert_event(&group, q, p, &parts().1, b"first");
        assert_event(&group, q, q, &other, b"second");
        if !certified {
            group.cluster.drain_until_idle([held.clone()]);
            group.cluster.tick_node(1);
        }
        let (mut cluster, unrelated) = detach(group);
        cluster.restart_node(2).unwrap();
        cluster.restart_node(3).unwrap();
        for voter in [2, 3] {
            assert_eq!(
                cluster
                    .node(voter)
                    .partition_snapshot()
                    .unwrap()
                    .value_prefixes[&p.partition],
                q
            );
        }
        let mut group = Group::attach(
            cluster,
            p.partition,
            unrelated,
            reopen_values(directory.path()),
        );
        assert_eq!(prefix(&group), Some(q));
        group.cluster.drain_until_idle([held]);
        group.cluster.tick_node(1);
        get(&mut group, parts().1, Some(b"first"), q.version).await;
        get(&mut group, other, Some(b"second"), q.version).await;
        let audit = |replica: &ValueReplica| {
            replica
                .journal
                .audit_image(q, |key| replica.scope.admits_storage_key(key, q.partition))
                .unwrap()
        };
        let owner = audit(&group.fixture.owner);
        assert_eq!(owner, audit(&group.fixture.transport.replicas[0]));
        eprintln!(
            "reopen certified={certified} snapshot_index={snapshot_index} applied={} P={p:?} Q={q:?} image={:02x?}",
            group
                .backend
                .raft
                .partition_snapshot()
                .unwrap()
                .applied_index,
            owner.0
        );
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RestartAt {
    ApplyUndelivered,
    AckLost,
    BeforeProposal,
    UnconfirmedQ,
}

async fn restart_image(group: &mut Group, phase: RestartAt) -> Mutation {
    let a = ClientRequestEnvelope::new("a", put(b"first"));
    match phase {
        RestartAt::AckLost => return cancel(group, CancelAt::Ack, a).await.mutation,
        RestartAt::BeforeProposal => {
            return cancel(group, CancelAt::ProposalStorage, a).await.mutation
        }
        _ => {}
    }
    let (request, predecessor) = if phase == RestartAt::UnconfirmedQ {
        let (p, _, _) = hold_proposal(group).await;
        (ClientRequestEnvelope::new("b", put(b"second")), Some(p))
    } else {
        (a, None)
    };
    let link = &group.fixture.transport;
    let mut op = Box::pin(group.backend.write_at_proven(
        "tenant",
        &request,
        1024,
        Instant::now() + WRITE_WAIT,
        None,
    ));
    let proof = next_quorum(op.as_mut(), &mut group.messages).await;
    group.cluster.drain_until_idle([proof]);
    if let Some(p) = predecessor {
        let motion = next_quorum(op.as_mut(), &mut group.messages).await;
        assert_eq!(proposed_prefix(&motion), p);
        group.cluster.drain_until_idle([motion]);
        group.cluster.tick_node(1);
        let proof = next_quorum(op.as_mut(), &mut group.messages).await;
        link.hold_ack.store(true, Ordering::Release);
        group.cluster.drain_until_idle([proof]);
    } else {
        link.hold.store(true, Ordering::Release);
    }
    tokio::select! {
        result = &mut op => panic!("write completed at {phase:?}: {result:?}"),
        permit = link.entered.acquire() => permit.unwrap().forget(),
    }
    drop(op);
    assert!(group.messages.try_recv().is_err());
    assert!(group.backend.raft.take_outbound_messages().is_empty());
    let view = group.backend.raft.partition_snapshot().unwrap();
    assert_eq!(
        view.value_prefixes.get(&group.fixture.partition).copied(),
        predecessor
    );
    group
        .fixture
        .owner
        .journal
        .peek(group.fixture.partition)
        .unwrap()
        .pending_retry(predecessor, view.epoch)
        .unwrap()
        .clone()
}

#[tokio::test(start_paused = true)]
async fn plan022_restart_each_copy_at_durable_boundaries() {
    for phase in [
        RestartAt::ApplyUndelivered,
        RestartAt::AckLost,
        RestartAt::BeforeProposal,
        RestartAt::UnconfirmedQ,
    ] {
        for voters in [&[2][..], &[3][..], &[2, 3][..]] {
            let directory = tempfile::tempdir().unwrap();
            let mut group = Group::with_replicas(reopen_values(directory.path())).await;
            let mutation = restart_image(&mut group, phase).await;
            let pending = mutation.certificate();
            let prior = prefix(&group);
            assert_eq!(prior.is_some(), phase == RestartAt::UnconfirmedQ);
            let count_expected = if phase == RestartAt::ApplyUndelivered {
                0
            } else {
                1
            };
            if phase != RestartAt::UnconfirmedQ {
                assert_eq!(
                    group.fixture.transport.replicas[0].replica_applies(),
                    count_expected
                );
                assert_eq!(
                    group.fixture.transport.acks.lock().unwrap().len(),
                    usize::from(phase == RestartAt::BeforeProposal)
                );
            }
            let live_copies = [
                (!voters.contains(&2)).then(|| group.fixture.owner.clone()),
                (!voters.contains(&3)).then(|| group.fixture.transport.replicas[0].clone()),
            ];
            let (mut cluster, unrelated) = detach(group);
            for voter in voters {
                cluster.restart_node(*voter).unwrap();
                let view = cluster.node(*voter).partition_snapshot().unwrap();
                assert_eq!(
                    view.value_prefixes.get(&pending.partition).copied(),
                    prior,
                    "{phase:?} voter {voter} immediately after restart"
                );
            }
            let mut reopen = reopen_values(directory.path());
            let mut group = Group::attach(cluster, pending.partition, unrelated, |who, config| {
                live_copies
                    .iter()
                    .flatten()
                    .find(|replica| replica.local == who)
                    .cloned()
                    .unwrap_or_else(|| reopen(who, config))
            });
            assert_eq!(prefix(&group), prior);
            for (index, copy) in [&group.fixture.owner, &group.fixture.transport.replicas[0]]
                .into_iter()
                .enumerate()
            {
                assert!(copy.journal.peek(pending.partition).unwrap().covers(prior));
                assert_eq!(
                    copy.journal.has_pending(&mutation).unwrap(),
                    index == 0 || count_expected == 1,
                    "{phase:?} voter {index}"
                );
            }
            group.cluster.tick_node(1);
            let b = ClientRequestEnvelope::new("b", put(b"second"));
            assert_eq!(
                write(&mut group, b).await.unwrap().0,
                ClientResponse::Stored
            );
            group.cluster.tick_node(1);
            let q = prefix(&group).unwrap();
            let p = prior.unwrap_or(pending);
            assert_eq!((q.version, q.previous), (p.version + 1, p.digest));
            if phase == RestartAt::UnconfirmedQ {
                assert_eq!(q, pending);
            }
            assert_event(&group, q, p, &parts().1, b"first");
            assert_event(&group, q, q, &parts().1, b"second");
            eprintln!("restart {phase:?} voters={voters:?} recovered={prior:?} durable={pending:?} final={q:?}");
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_cancelled_helper_can_resume() {
    for at_second_proof in [false, true] {
        let mut group = Group::new().await;
        let (p, _, _) = hold_proposal(&mut group).await;
        let input = ClientRequestEnvelope::new("cancelled-helper", put(b"second"));
        let mut attempt = Box::pin(group.backend.write_at_proven(
            "tenant",
            &input,
            1024,
            Instant::now() + WRITE_WAIT,
            None,
        ));
        let first = next_quorum(attempt.as_mut(), &mut group.messages).await;
        group.cluster.drain_until_idle([first]);
        let proposal = next_quorum(attempt.as_mut(), &mut group.messages).await;
        assert_eq!(proposed_prefix(&proposal), p);
        if at_second_proof {
            group.cluster.drain_until_idle([proposal]);
            group.cluster.tick_node(1);
            let proof = next_quorum(attempt.as_mut(), &mut group.messages).await;
            assert_eq!(
                proof.decode().unwrap().get_msg_type(),
                MessageType::MsgReadIndex
            );
        }
        drop(attempt);
        let lane = group.fixture.owner.lane(p.partition).unwrap();
        assert!(lane.writer.try_acquire().is_ok());
        assert!(lane.storage.try_lock().is_ok());
        assert_eq!(prefix(&group), at_second_proof.then_some(p));
        assert_eq!(
            write(&mut group, input).await.unwrap().0,
            ClientResponse::Stored
        );
        group.cluster.tick_node(1);
        let q = prefix(&group).unwrap();
        assert_event(&group, q, p, &parts().1, b"first");
        assert_event(&group, q, q, &parts().1, b"second");
    }
}

#[tokio::test(start_paused = true)]
async fn plan022_legacy_pending_keeps_wire_version() {
    let mut group = Group::new().await;
    let partition = group.fixture.partition;
    let view = group.backend.raft.partition_snapshot().unwrap();
    let place = group.fixture.owner.placement(&view, partition).unwrap();
    let mutation = Mutation {
        owner: place.primary,
        backups: place.backups,
        previous: [0; 32],
        key: group.fixture.owner.scope.locate(b"key".to_vec()).unwrap().1,
        identity: None,
        record: next_record(partition, view.epoch, None, Some(b"first".to_vec())).unwrap(),
        expires_not_before_ms: None,
        decision: None,
        outcome_only: false,
    };
    let InstallResult::Pending(pending) = group
        .fixture
        .owner
        .journal
        .install(None, mutation.clone(), true)
        .unwrap()
    else {
        unreachable!()
    };
    pending.flush().unwrap();
    let link = track(&mut group, None);
    let p = mutation.certificate();
    assert_eq!(
        write(&mut group, ClientRequestEnvelope::new("b", put(b"second")))
            .await
            .unwrap()
            .0,
        ClientResponse::Stored
    );
    group.cluster.tick_node(1);
    let q = prefix(&group).unwrap();
    let calls = link.calls.lock().unwrap();
    assert_eq!(calls[0].mutation, mutation);
    assert_eq!(calls[0].version, 1);
    assert_eq!(calls[1].version, 2);
    assert_event(&group, q, p, &parts().1, b"first");
    assert_event(&group, q, q, &parts().1, b"second");
}

#[tokio::test(start_paused = true)]
async fn plan022_negative_id_decision_survives_materialization() {
    let directory = tempfile::tempdir().unwrap();
    let mut group = Group::with_replicas(reopen_values(directory.path())).await;
    let (p, _, _) = hold_proposal(&mut group).await;
    let request =
        ClientRequestEnvelope::new("b", cas(b"missing")).with_idempotency_key("plan022-no-match");
    let expected = ClientResponse::CasMismatch {
        current: Some(b"first".to_vec()),
    };
    let result = write(&mut group, request.clone()).await;
    let q = prefix(&group).unwrap();
    assert_eq!(q.previous, p.digest);
    assert_eq!(result, Ok((expected.clone(), Some(q.into()))));
    group.cluster.tick_node(1);
    get(&mut group, parts().1, Some(b"first"), q.version).await;
    assert!(last_apply(&group).mutation.outcome_only);
    assert_eq!(
        write(&mut group, ClientRequestEnvelope::new("c", put(b"after")))
            .await
            .unwrap()
            .0,
        ClientResponse::Stored
    );
    group.cluster.tick_node(1);
    let r = prefix(&group).unwrap();
    let (cluster, unrelated) = detach(group);
    let mut group = Group::attach(
        cluster,
        p.partition,
        unrelated,
        reopen_values(directory.path()),
    );
    assert_eq!(
        write(&mut group, request).await,
        Ok((expected, Some(q.into())))
    );
    assert_eq!(prefix(&group), Some(r));
    assert_event(&group, r, p, &parts().1, b"first");
    for copy in [&group.fixture.owner, &group.fixture.transport.replicas[0]] {
        assert!(matches!(
            copy.journal
                .certified_event(r.partition, q.version, r, true)
                .unwrap(),
            Some(None)
        ));
    }
}

async fn expire_ticket(
    group: &mut Group,
    ticket: &crate::imap_value_journal::ExpiryCandidate,
) -> Result<AppliedOutcome, ClientErrorEnvelope> {
    let write = group.backend.write_to(
        WriteInput {
            partition: ticket.partition,
            key: ticket.key.clone(),
            identity: None,
            fingerprint: hash(ticket),
            operation: WriteOp::ExpireDue(ticket),
            routed_epoch: None,
        },
        Instant::now() + EXPIRY_TICK,
        WriteReplyDeadline::Existing,
        None,
        PutRoute::Unobserved,
    );
    drive(
        &mut group.cluster,
        &mut group.messages,
        std::pin::pin!(write),
    )
    .await
}

#[tokio::test(start_paused = true)]
async fn plan022_ttl_delete_and_expiry_keep_original_decision() {
    for action in ["extend", "persist", "zero", "delete"] {
        let clock = Arc::new(ManualClock::default());
        let set_time = |now_ms| {
            *clock.0.lock().unwrap() = Some(TimeObservation {
                now_ms,
                uncertainty_ms: 1,
            });
        };
        set_time(100);
        let mut group = Group::with_replicas(|who, config| {
            Arc::new(
                ValueReplica::with_journal(ValueJournal::temporary(), who, scope(), config)
                    .unwrap()
                    .with_clock(Some(ReplicaClock {
                        authority: clock.clone(),
                        maximum_uncertainty_ms: 10,
                    })),
            )
        })
        .await;
        let (ns, key) = parts();
        let put_ttl = |ttl_ms| ClientRequest::Put {
            ns: ns.clone(),
            key: key.clone(),
            value: b"first".to_vec(),
            ttl_ms: Some(ttl_ms),
            dimensions: Vec::new(),
        };
        let a = cancel(
            &mut group,
            CancelAt::Ack,
            ClientRequestEnvelope::new("a", put_ttl(50)),
        )
        .await;
        assert_eq!(a.mutation.expires_not_before_ms, Some(151));
        let p = a.mutation.certificate();
        let ticket = crate::imap_value_journal::ExpiryCandidate {
            partition: p.partition,
            key: a.mutation.key.clone(),
            version: p.version,
            deadline: 151,
        };
        set_time(120);
        assert_eq!(
            expire_ticket(&mut group, &ticket).await,
            Err(before_apply())
        );
        assert_stranded(&group, &a, None);
        let (command, response, deadline, removed) = match action {
            "extend" => (
                ClientRequest::CompareValueAndExpire {
                    ns: ns.clone(),
                    key: key.clone(),
                    expected_value: b"first".to_vec(),
                    ttl_ms: 30,
                    mode: CompareValueExpireMode::AddToRemaining,
                },
                ClientResponse::CompareValueApplied { applied: true },
                Some(181),
                false,
            ),
            "persist" => (
                ClientRequest::Persist {
                    ns: ns.clone(),
                    key: key.clone(),
                },
                ClientResponse::Expiry { applied: true },
                None,
                false,
            ),
            "zero" => (put_ttl(0), ClientResponse::Stored, None, true),
            "delete" => (
                ClientRequest::Invalidate {
                    ns: ns.clone(),
                    key: key.clone(),
                },
                ClientResponse::Invalidated,
                None,
                true,
            ),
            _ => unreachable!(),
        };
        let trace = track(&mut group, None);
        assert_eq!(
            write(&mut group, ClientRequestEnvelope::new("b", command))
                .await
                .unwrap()
                .0,
            response
        );
        group.cluster.tick_node(1);
        let q = prefix(&group).unwrap();
        assert_eq!(q.previous, p.digest);
        {
            let calls = trace.calls.lock().unwrap();
            assert_eq!(calls[0].mutation, a.mutation);
            assert_eq!(calls[1].mutation.expires_not_before_ms, deadline);
            assert_eq!(calls[1].mutation.record.is_tombstone(), removed);
        }
        set_time(160);
        assert_eq!(
            expire_ticket(&mut group, &ticket).await,
            Ok((ClientResponse::Expiry { applied: false }, Some(q.into())))
        );
        assert_eq!(prefix(&group), Some(q));
        get(
            &mut group,
            key,
            (!removed).then_some(b"first".as_slice()),
            q.version,
        )
        .await;
    }
}
