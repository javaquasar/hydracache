use super::super::transitions::Transition;
use super::*;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Fault {
    None,
    Request,
    PersistentRequest,
    SuccessorRequest,
    Reply,
    Storage,
    Decode,
    Ack,
    ProbeCall,
    ProbeDecode,
    ProbeEcho,
}

#[derive(Clone, Debug)]
enum Call {
    Apply(PartitionMember, PartitionValuePrefix, Instant),
    Probe(ReplicaPrefix, bool, Instant),
}

pub(super) struct Calls {
    peer: Arc<PeerTransport>,
    fault: Fault,
    target: PartitionMember,
    epoch: ClusterEpoch,
    injected: std::sync::atomic::AtomicBool,
    calls: Mutex<Vec<Call>>,
    probed: tokio::sync::Notify,
    hold_probe: std::sync::atomic::AtomicBool,
    resume_probe: Semaphore,
}

impl Calls {
    pub(super) fn new(
        peer: Arc<PeerTransport>,
        slot: usize,
        epoch: ClusterEpoch,
        fault: Fault,
    ) -> Self {
        Self {
            target: peer.replicas[slot].local.clone(),
            peer,
            fault,
            epoch,
            injected: Default::default(),
            calls: Default::default(),
            probed: Default::default(),
            hold_probe: Default::default(),
            resume_probe: Semaphore::new(0),
        }
    }
}

#[async_trait::async_trait]
impl ReplicaTransport for Calls {
    async fn apply(&self, request: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        self.calls.lock().unwrap().push(Call::Apply(
            request.target.clone(),
            request.mutation.certificate(),
            Instant::now(),
        ));
        let fault = if request.target == self.target
            && request.mutation.record.epoch == self.epoch
            && (self.fault != Fault::SuccessorRequest || request.mutation.certificate().version > 1)
            && (self.fault == Fault::PersistentRequest
                || !self.injected.swap(true, Ordering::AcqRel))
        {
            self.fault
        } else {
            Fault::None
        };
        match fault {
            Fault::Request
            | Fault::PersistentRequest
            | Fault::SuccessorRequest
            | Fault::ProbeCall
            | Fault::ProbeDecode
            | Fault::ProbeEcho => Err(replica_rejected()),
            Fault::Reply => {
                self.peer.apply(request).await.inspect_err(|_| {
                    // Inject the lost reply only once the replica can apply.
                    self.injected.store(false, Ordering::Release);
                })?;
                Err(replica_rejected())
            }
            Fault::Storage => {
                let (peer, _) = self.peer.receiver(&request.target)?;
                let lane = peer.lane(request.mutation.record.partition).unwrap();
                let _storage = lane.storage.try_lock().expect("occupy replica storage");
                let result = self.peer.apply(request).await;
                assert!(result.is_err());
                result
            }
            Fault::Decode => {
                self.peer.apply(request).await?;
                Err(CacheError::Decode("test Apply response".into()))
            }
            Fault::Ack => {
                let mut ack = self.peer.apply(request).await?;
                ack.prefix.digest[0] ^= 1;
                Ok(ack)
            }
            Fault::None => self.peer.apply(request).await,
        }
    }

    async fn probe(&self, request: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        let reply = if self.fault == Fault::ProbeCall {
            Err(replica_rejected())
        } else {
            self.peer.probe(request.clone()).await
        };
        self.calls
            .lock()
            .unwrap()
            .push(Call::Probe(request, reply.is_ok(), Instant::now()));
        self.probed.notify_one();
        if self.hold_probe.swap(false, Ordering::AcqRel) {
            self.resume_probe.acquire().await.unwrap().forget();
        }
        if self.injected.load(Ordering::Acquire) {
            match self.fault {
                Fault::ProbeDecode => {
                    return Err(CacheError::Decode("test Prefix response".into()))
                }
                Fault::ProbeEcho => {
                    let mut echo = reply?;
                    echo.partition = PartitionId::new(echo.partition.value() + 1);
                    return Ok(echo);
                }
                _ => {}
            }
        }
        reply
    }
}

#[derive(Clone, Copy, Debug)]
enum At {
    Apply,
    #[cfg(feature = "od7-read-trace")]
    ApplyThenTransfer,
    RepeatedApply,
    SecondSlot,
    Reinstall,
    ReinstallTwo,
    Pinned,
}

async fn delayed_backup(at: At) {
    let repeat_twice = matches!(at, At::RepeatedApply);
    let second_slot = matches!(at, At::SecondSlot | At::ReinstallTwo);
    let reinstall = matches!(at, At::Reinstall | At::ReinstallTwo);
    let backups = 1 + usize::from(second_slot);
    let behind = if second_slot { 1 } else { 3 };
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = Group::with_backup_count(backups, |member, config| replica(member, config, scope)).await;
    if reinstall {
        cluster.request_leadership_transfer(1, 2).unwrap();
        cluster.tick_node(2);
    } else if second_slot {
        cluster.request_leadership_transfer(1, 3).unwrap();
        cluster.tick_node(3);
    }
    let leader = cluster.leader_id().unwrap();
    if matches!(at, At::Pinned) {
        let seed = ClientRequestEnvelope::new("seed", put(b"seed"));
        let op = backend.write_at_proven("tenant", &seed, 1024, Instant::now() + WRITE_WAIT, None);
        drive(&mut cluster, &mut messages, std::pin::pin!(op))
            .await
            .unwrap();
        cluster.tick_node(leader);
        for _ in 0..2 {
            Transition::Promote
                .apply(
                    &mut cluster,
                    &fixture.owner,
                    fixture.partition,
                    fixture.partition,
                )
                .await;
        }
    }
    let before = backend.raft.partition_snapshot().unwrap();
    assert_eq!(
        before.value_promotions.contains_key(&fixture.partition),
        matches!(at, At::Pinned)
    );
    let prior = before.value_prefixes.get(&fixture.partition).copied();
    let epoch = ClusterEpoch::new(before.epoch.value() + 1);
    let calls = Arc::new(Calls::new(
        fixture.transport.clone(),
        backups - 1,
        epoch,
        if repeat_twice {
            Fault::Reply
        } else {
            Fault::None
        },
    ));
    backend.value_transport = Some(calls.clone());
    let filters = cluster.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .recv(behind)
            .action(RaftFilterAction::Hold),
    );
    let initial_installs = fixture.owner.owner_applies();
    if !reinstall {
        start_wave_on_quorum(&mut cluster, &fixture.owner, unrelated, behind);
    } else {
        fixture.transport.hold_ack.store(true, Ordering::Release);
    }
    let req = ClientRequestEnvelope::new("catchup", put(b"new"));
    let deadline = Instant::now() + WRITE_WAIT;
    let op = backend.write_at_proven("tenant", &req, 1024, deadline, None);
    #[cfg(feature = "od7-read-trace")]
    let (path_tx, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (reads_tx, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let op = put_path::CAPTURE.scope(
        path_tx,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(reads_tx, op),
    );
    let mut op = std::pin::pin!(op);
    if reinstall {
        drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("before first ACK: {reply:?}"),
                    permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
                }
            }),
        )
        .await;
        start_wave_on_quorum(&mut cluster, &fixture.owner, unrelated, behind);
        fixture.transport.hold_ack.store(false, Ordering::Release);
        fixture.transport.release.add_permits(1);
    }
    let probes = drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            loop {
                tokio::select! {
                    biased;
                    reply = &mut op => panic!("{at:?} returned before backup caught up: {reply:?}"),
                    _ = calls.probed.notified() => {}
                }
                let probes: Vec<_> = calls
                    .calls
                    .lock()
                    .unwrap()
                    .iter()
                    .filter_map(|call| match call {
                        Call::Probe(request, false, at) if request.epoch == epoch => Some(*at),
                        _ => None,
                    })
                    .collect();
                if probes.len() >= 2 {
                    break probes;
                }
            }
        }),
    )
    .await;
    assert!(probes[1] - probes[0] >= Duration::from_millis(5));
    assert_eq!(
        fixture.owner.owner_applies() - initial_installs,
        u64::from(!matches!(at, At::Pinned))
    );
    let lane = fixture.owner.lane(fixture.partition).unwrap();
    assert!(lane.storage.try_lock().is_ok());
    assert!(lane.writer.try_acquire().is_err());
    let held = filters.release_held();
    filters.recover();
    cluster.drain_until_idle(held);
    cluster.tick_node(leader);
    #[cfg(feature = "od7-read-trace")]
    if matches!(at, At::ApplyThenTransfer) {
        let (mut proposed, release) = fixture.owner.reply_checkpoint.pause();
        let prefix = drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("before proposal checkpoint: {reply:?}"),
                    prefix = &mut proposed => prefix.unwrap(),
                }
            }),
        )
        .await;
        assert_eq!(
            fixture.transport.acks.lock().unwrap().as_slice(),
            &[ReplicaApplyAck {
                version: 2,
                replica: calls.target.clone(),
                prefix,
            }]
        );
        cluster.drain_until_idle(backend.raft.take_outbound_messages());
        cluster.tick_node(leader);
        let applied = backend.raft.partition_snapshot().unwrap();
        assert_eq!(applied.value_prefixes[&fixture.partition], prefix);
        cluster.request_leadership_transfer(leader, behind).unwrap();
        cluster.tick_node(behind);
        assert_eq!(cluster.leader_id(), Some(behind));
        let transferred = backend.raft.partition_snapshot().unwrap();
        assert!(transferred.term > applied.term);
        assert_eq!(transferred.epoch, applied.epoch);
        assert_eq!(transferred.value_prefixes[&fixture.partition], prefix);
        release.send(()).unwrap();
    }
    let (ClientResponse::Stored, Some(_)) = drive(&mut cluster, &mut messages, op.as_mut())
        .await
        .unwrap()
    else {
        panic!("catch-up did not store");
    };
    assert!(Instant::now() < deadline);
    assert!(lane.writer.try_acquire().is_ok());
    let final_prefix =
        backend.raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition];
    assert_eq!(final_prefix.epoch, epoch);
    assert_eq!(
        fixture.owner.owner_applies() - initial_installs,
        if reinstall { 2 } else { 1 }
    );
    assert_single_prefix_proposal(&cluster, final_prefix);
    let seen = calls.calls.lock().unwrap();
    assert!(seen
        .iter()
        .any(|call| matches!(call, Call::Probe(request, true, _) if
        request.target == calls.target && request.epoch == epoch && request.required == prior)));
    let applied: Vec<_> = seen
        .iter()
        .filter_map(|call| match call {
            Call::Apply(target, p, _) if *p == final_prefix => Some(target),
            _ => None,
        })
        .collect();
    let repeated = match at {
        At::Apply | At::SecondSlot => true,
        #[cfg(feature = "od7-read-trace")]
        At::ApplyThenTransfer => true,
        _ => false,
    };
    assert_eq!(
        applied.len(),
        backups + usize::from(repeated) + 2 * usize::from(repeat_twice)
    );
    if repeated {
        assert_eq!(&applied[backups - 1..], &[&calls.target, &calls.target]);
    }
    assert!(seen
        .iter()
        .all(|call| !matches!(call, Call::Probe(request, _, _) if request.epoch != epoch)));
    if repeat_twice {
        let [Call::Apply(_, first, fail1), Call::Probe(_, false, failed_probe1), Call::Probe(_, false, failed_probe2), Call::Probe(exact1, true, probe1), Call::Apply(_, second, fail2), Call::Probe(exact2, true, probe2), Call::Apply(_, third, _)] =
            seen.as_slice()
        else {
            panic!("expected a fresh exact probe after each failed Apply: {seen:?}");
        };
        assert_eq!(
            (*first, *second, *third),
            (final_prefix, final_prefix, final_prefix)
        );
        for exact in [exact1, exact2] {
            assert_eq!(exact.epoch, epoch);
            assert_eq!(exact.target, calls.target);
            assert_eq!(exact.required, prior);
        }
        assert!(*failed_probe1 - *fail1 >= Duration::from_millis(5));
        assert!(*probe1 - *failed_probe2 >= Duration::from_millis(5));
        assert!(*probe2 - *fail2 >= Duration::from_millis(5));
    }
    eprintln!("{at:?} calls={seen:?}");
    #[cfg(feature = "od7-read-trace")]
    {
        let path = paths.try_recv().unwrap();
        let reads: Vec<_> = std::iter::from_fn(|| reads.try_recv().ok()).collect();
        eprintln!(
            "PLAN027_5A_M3 {}",
            serde_json::json!({"case":format!("Catchup{at:?}"), "path":path, "reads":reads})
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_backup_one_epoch_behind_before_apply() {
    delayed_backup(At::Apply).await;
}

async fn backup_certificate_lags_in_same_epoch(deliver: bool) {
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        ..
    } = Group::new().await;
    assert_eq!(cluster.leader_id(), Some(1));
    let filters = cluster.filters();
    filters.add_filter(
        RaftPacketFilter::new()
            .recv(3)
            .action(RaftFilterAction::Hold),
    );
    let partition = fixture.partition;
    let backup = &fixture.transport.replicas[0];
    let seed = ClientRequestEnvelope::new("seed", put(b"seed"));
    let op = backend.write_at_proven("tenant", &seed, 1024, Instant::now() + WRITE_WAIT, None);
    assert!(matches!(
        drive(&mut cluster, &mut messages, std::pin::pin!(op)).await,
        Ok((ClientResponse::Stored, Some(_)))
    ));
    cluster.tick_node(1);
    let owner_cut = backend.raft.partition_snapshot().unwrap();
    let backup_cut = cluster.node(3).partition_snapshot().unwrap();
    let prior = owner_cut.value_prefixes[&partition];
    let seed_apply = fixture.transport.last.lock().unwrap().clone().unwrap();
    assert_eq!(owner_cut.epoch, backup_cut.epoch);
    assert_eq!(owner_cut.epoch, prior.epoch);
    assert!(owner_cut.applied_index > backup_cut.applied_index);
    assert!(!backup_cut.value_prefixes.contains_key(&partition));
    assert_eq!(
        cluster.node(1).partition_snapshot().unwrap().value_prefixes[&partition],
        prior
    );
    assert_eq!(seed_apply.mutation.certificate(), prior);
    assert!(backup.journal.has_pending(&seed_apply.mutation).unwrap());
    let seed_ack = ReplicaApplyAck {
        version: 2,
        replica: backup.local.clone(),
        prefix: prior,
    };
    assert_eq!(
        fixture.transport.acks.lock().unwrap().as_slice(),
        std::slice::from_ref(&seed_ack)
    );
    eprintln!("seed R0={prior:?} owner applied={} backup applied={} ACK={seed_ack:?} durable pending=true",
        owner_cut.applied_index, backup_cut.applied_index);

    let calls = Arc::new(Calls::new(
        fixture.transport.clone(),
        0,
        prior.epoch,
        Fault::None,
    ));
    backend.value_transport = Some(calls.clone());
    let req = ClientRequestEnvelope::new("same-epoch", put(b"next"));
    let start = Instant::now();
    let deadline = start + WRITE_WAIT;
    let op = backend.write_at_proven("tenant", &req, 1024, deadline, None);
    #[cfg(feature = "od7-read-trace")]
    let (path_tx, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (reads_tx, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let op = put_path::CAPTURE.scope(
        path_tx,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(reads_tx, op),
    );
    let mut op = std::pin::pin!(op);
    if deliver {
        let early = drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                loop {
                    tokio::select! {
                        biased;
                        reply = &mut op => break Some(reply),
                        _ = calls.probed.notified() => {}
                    }
                    if calls.calls.lock().unwrap().iter().filter(|call| {
                    matches!(call, Call::Probe(request, false, _) if request.epoch == prior.epoch)
                }).count() >= 2 {
                    break None;
                }
                }
            }),
        )
        .await;
        assert!(
            early.is_none(),
            "returned before delivery: {early:?}; RPCs={:?}",
            calls.calls.lock().unwrap()
        );
        assert_eq!(fixture.transport.acks.lock().unwrap().len(), 1);
        let held = filters.release_held();
        assert!(!held.is_empty());
        filters.recover();
        cluster.drain_until_idle(held);
        cluster.tick_node(1);
        let caught_up = cluster.node(3).partition_snapshot().unwrap();
        assert_eq!(caught_up.epoch, prior.epoch);
        assert_eq!(caught_up.value_prefixes[&partition], prior);
        eprintln!("delivered R0 backup applied={}", caught_up.applied_index);
    }
    let result = drive(&mut cluster, &mut messages, op.as_mut()).await;
    let lane = fixture.owner.lane(partition).unwrap();
    assert!(lane.writer.try_acquire().is_ok());
    let seen = calls.calls.lock().unwrap();
    let Some(Call::Apply(_, next, first_at)) = seen.first() else {
        panic!("initial Apply missing: {seen:?}");
    };
    assert_eq!(
        (next.epoch, next.version, next.previous),
        (prior.epoch, prior.version + 1, prior.digest)
    );
    if deliver {
        assert!(matches!(result, Ok((ClientResponse::Stored, Some(_)))));
        assert!(Instant::now() < deadline);
        let [Call::Apply(first_target, _, _), Call::Probe(first, false, first_probe), Call::Probe(second, false, second_probe), Call::Probe(exact, true, exact_at), Call::Apply(last_target, repeated, last_at)] =
            seen.as_slice()
        else {
            panic!("unexpected RPC order: {seen:?}");
        };
        assert_eq!(first, second);
        assert_eq!(second, exact);
        assert_eq!(
            (&exact.target, exact.epoch, exact.required),
            (&backup.local, prior.epoch, Some(prior))
        );
        assert_eq!(
            (first_target, last_target, repeated),
            (&backup.local, &backup.local, next)
        );
        assert!(*first_probe - *first_at >= Duration::from_millis(5));
        assert!(*second_probe - *first_probe >= Duration::from_millis(5));
        assert!(*exact_at - *second_probe >= Duration::from_millis(5));
        assert!(last_at >= exact_at);
        let acks = fixture.transport.acks.lock().unwrap();
        assert_eq!(
            acks.as_slice(),
            &[
                seed_ack,
                ReplicaApplyAck {
                    version: 2,
                    replica: backup.local.clone(),
                    prefix: *next,
                }
            ]
        );
        assert_single_prefix_proposal(&cluster, *next);
        let owner_digest = fixture.owner.assert_put_history(*next, &[b"seed", b"next"]);
        assert_eq!(
            backup.assert_put_history(*next, &[b"seed", b"next"]),
            owner_digest
        );
        eprintln!("Stored RPCs={seen:?} ACKs={acks:?} matching journals and events=[seed,next]");
    } else {
        assert_eq!(result, Err(ambiguous()));
        assert!(Instant::now() >= deadline);
        assert!(backup.journal.has_pending(&seed_apply.mutation).unwrap());
        assert!(seen.len() > 2);
        let mut previous = *first_at;
        for call in &seen[1..] {
            let Call::Probe(request, false, at) = call else {
                panic!("expected only refused probes after the first Apply: {call:?}");
            };
            assert_eq!(
                (&request.target, request.epoch, request.required),
                (&backup.local, prior.epoch, Some(prior))
            );
            assert!(*at - previous >= Duration::from_millis(5));
            assert!(*at < deadline);
            previous = *at;
        }
        for id in 1..=3 {
            assert!(!cluster.node(id).command_envelopes().iter().any(|entry| {
                entry.command == hydracache::RaftMetadataCommand::CommitValuePrefix(*next)
            }));
        }
        for replica in [&fixture.owner, backup] {
            assert!(replica
                .journal
                .certified_event(partition, next.version, prior, true)
                .unwrap()
                .is_none());
            assert!(!replica.journal.archived_for_test(*next));
        }
        assert_eq!(
            fixture.transport.acks.lock().unwrap().as_slice(),
            &[seed_ack]
        );
        eprintln!("ambiguous after {:?}; RPC count={} first={:?} last={:?}; no P proposal or event; writer released",
            Instant::now() - start, seen.len(), seen.get(1), seen.last());
    }
    #[cfg(feature = "od7-read-trace")]
    {
        let path = paths.try_recv().unwrap();
        if deliver {
            let path = serde_json::to_value(path).unwrap();
            let installs = path["continuity"]["installations"]
                .as_array()
                .expect("ordinary installation missing");
            assert_eq!(installs.len(), 1);
            assert_eq!(installs[0]["number"], 1, "ordinary installation number");
            assert_eq!(installs[0]["kind"], "write");
            assert_eq!(
                installs[0]["flush"], "durable",
                "ordinary installation flush"
            );
            assert_eq!(
                installs[0]["image"]["prefix"],
                path["replication"]["prefix"]
            );
            let ClientRequest::Put { value, .. } = &req.request else {
                unreachable!("same-epoch schedule issues a PUT");
            };
            assert_eq!(
                installs[0]["image"]["value_sha256"],
                serde_json::json!(crate::imap_value_repair::bytes_digest(value))
            );
            let reads: Vec<_> = std::iter::from_fn(|| reads.try_recv().ok()).collect();
            eprintln!(
                "PLAN027_5A_M3 {}",
                serde_json::json!({"case":"CatchupSameEpoch", "path":path, "reads":reads})
            );
        } else {
            assert!(path.events.iter().all(|event| event.stage != "proposal"));
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_backup_certificate_lags_in_same_epoch() {
    backup_certificate_lags_in_same_epoch(true).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_backup_certificate_lags_in_same_epoch_without_delivery() {
    backup_certificate_lags_in_same_epoch(false).await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_catchup_stored_after_effect_and_term_change() {
    delayed_backup(At::ApplyThenTransfer).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_two_apply_refusals_require_two_fresh_exact_probes() {
    delayed_backup(At::RepeatedApply).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_backup_one_epoch_behind_before_reinstall() {
    delayed_backup(At::Reinstall).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_two_backup_coverage_labels_follow_their_probes() {
    delayed_backup(At::ReinstallTwo).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_pinned_backup_one_epoch_behind() {
    delayed_backup(At::Pinned).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_pinned_pending_recovery_keeps_one_coverage_call() {
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        ..
    } = Group::new().await;
    let seed = ClientRequestEnvelope::new("seed", put(b"seed"));
    let op = backend.write_at_proven("tenant", &seed, 1024, Instant::now() + WRITE_WAIT, None);
    drive(&mut cluster, &mut messages, std::pin::pin!(op))
        .await
        .unwrap();
    cluster.tick_node(1);
    for _ in 0..2 {
        Transition::Promote
            .apply(
                &mut cluster,
                &fixture.owner,
                fixture.partition,
                fixture.partition,
            )
            .await;
    }
    let epoch = backend.raft.partition_snapshot().unwrap().epoch;
    backend.value_transport = Some(Arc::new(Calls::new(
        fixture.transport.clone(),
        0,
        epoch,
        Fault::PersistentRequest,
    )));
    let req = ClientRequestEnvelope::new("strand", put(b"new"));
    let op = backend.write_at_proven("tenant", &req, 1024, Instant::now() + WRITE_WAIT, None);
    assert_eq!(
        drive(&mut cluster, &mut messages, std::pin::pin!(op)).await,
        Err(ambiguous())
    );
    assert_eq!(fixture.owner.owner_applies(), 2);

    for value in [b"new".as_slice(), b"other"] {
        let calls = Arc::new(Calls::new(
            fixture.transport.clone(),
            0,
            epoch,
            Fault::ProbeCall,
        ));
        backend.value_transport = Some(calls.clone());
        let req = ClientRequestEnvelope::new("recover", put(value));
        let start = Instant::now();
        let op = backend.write_at_proven("tenant", &req, 1024, start + WRITE_WAIT, None);
        assert_eq!(
            drive(&mut cluster, &mut messages, std::pin::pin!(op)).await,
            Err(before_apply())
        );
        assert!(matches!(
            calls.calls.lock().unwrap().as_slice(),
            [Call::Probe(_, false, _)]
        ));
        assert_eq!(Instant::now(), start);
        assert_eq!(fixture.owner.owner_applies(), 2);
    }
}

async fn failed_slot(backups: usize, transition: bool, fault: Fault) {
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = Group::with_backup_count(backups, |member, config| replica(member, config, scope)).await;
    let initial = backend.raft.partition_snapshot().unwrap().epoch;
    let epoch = ClusterEpoch::new(initial.value() + u64::from(transition));
    let calls = Arc::new(Calls::new(
        fixture.transport.clone(),
        backups - 1,
        epoch,
        fault,
    ));
    backend.value_transport = Some(calls.clone());
    let req = ClientRequestEnvelope::new("failed-slot", put(b"new"));
    let deadline = Instant::now() + WRITE_WAIT;
    let (route, watch) = backend.watch_put_route(fixture.partition).unwrap();
    if transition {
        start_wave(&mut cluster, &fixture.owner, unrelated);
    }
    let op = backend.write_at_direct_route(
        "tenant",
        &req,
        1024,
        deadline,
        CheckedPutRoute {
            epoch: route.epoch,
            watch,
        },
        |view, leader| {
            (leader.is_none_or(|leader| leader == 1) && view.term == route.term)
                .then_some(view.epoch)
        },
    );
    let result = drive(&mut cluster, &mut messages, std::pin::pin!(op)).await;
    let seen = calls.calls.lock().unwrap();
    let apply: Vec<_> = seen
        .iter()
        .filter_map(|call| match call {
            Call::Apply(target, prefix, _) => Some((target, prefix)),
            _ => None,
        })
        .collect();
    let success = matches!(fault, Fault::Request | Fault::Reply);
    if success {
        assert!(
            matches!(result, Ok((ClientResponse::Stored, Some(_)))),
            "{result:?} calls={seen:?}"
        );
        assert_eq!(apply[backups - 1], apply[backups]);
        let prefix = *apply[backups].1;
        assert_single_prefix_proposal(&cluster, prefix);
        assert!(seen.iter().any(|call| matches!(call, Call::Probe(p, true, _) if p.epoch == epoch && p.target == calls.target)));
    } else {
        assert_eq!(result, Err(ambiguous()), "{fault:?} calls={seen:?}");
        assert!(!backend
            .raft
            .partition_snapshot()
            .unwrap()
            .value_prefixes
            .contains_key(&fixture.partition));
    }
    assert_eq!(apply.len(), backups + usize::from(success), "{seen:?}");
    assert_eq!(fixture.owner.owner_applies(), 1);
    assert!(Instant::now() < deadline);
}

#[tokio::test(start_paused = true)]
async fn plan027_retry_only_failed_backup_slot() {
    delayed_backup(At::SecondSlot).await;
    failed_slot(2, true, Fault::Request).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_catchup_retries_request_or_lost_reply_in_same_epoch() {
    failed_slot(1, false, Fault::Request).await;
    failed_slot(1, false, Fault::Reply).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_catchup_rejects_damaged_responses() {
    for fault in [
        Fault::Decode,
        Fault::Ack,
        Fault::ProbeDecode,
        Fault::ProbeEcho,
    ] {
        failed_slot(1, true, fault).await;
    }
}

#[derive(Clone, Copy, Debug)]
enum DuringProbe {
    AdvanceCut,
    UnreadableImage,
    NewTerm,
    ChangedPrior,
    RouteRefused,
    Deadline(i64),
    Cancel,
    CancelApply,
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_election_during_pinned_readiness() {
    use super::super::super::route_tests::{deliver_after_read_index, hold_round, Entry, Origin};

    let mut group =
        Group::with_backup_count(2, |member, config| replica(member, config, scope)).await;
    group.pin_original_placement();
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        ..
    } = group;
    let epoch = backend.raft.partition_snapshot().unwrap().epoch;
    let calls = Arc::new(Calls::new(
        fixture.transport.clone(),
        0,
        ClusterEpoch::new(epoch.value() + 1),
        Fault::Request,
    ));
    calls.hold_probe.store(true, Ordering::Release);
    backend.value_transport = Some(calls.clone());
    let entry = Entry::new(backend);
    let route = fixture
        .owner
        .placement(
            &cluster.node(2).partition_snapshot().unwrap(),
            fixture.partition,
        )
        .unwrap();
    let deadline = Instant::now() + WRITE_WAIT;
    let mut attempt = std::pin::pin!(entry.dispatch(
        Origin::Unarmed,
        &route,
        ClientRequestEnvelope::new("initial-election-readiness", put(b"new")),
        deadline,
    ));
    let (first, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    cluster.drain_until_idle(replies);
    tokio::select! {
        reply = attempt.as_mut() => panic!("completed before the first readiness response: {reply:?}"),
        () = calls.probed.notified() => {},
    }
    assert_eq!(calls.calls.lock().unwrap().len(), 1);
    assert_eq!(fixture.owner.owner_applies(), 0);
    cluster.request_leadership_transfer(1, 3).unwrap();
    cluster.tick_node(3);
    calls.resume_probe.add_permits(1);
    let (second, fresh) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    assert_ne!(first, second);
    assert_eq!(
        calls.calls.lock().unwrap().len(),
        1,
        "the withdrawn proof started another probe"
    );
    cluster.drain_until_idle(fresh);
    let mut proposals = 0;
    let reply = loop {
        tokio::select! {
            result = attempt.as_mut() => break result,
            message = messages.recv() => {
                let message = message.unwrap();
                proposals += usize::from(message.decode().unwrap().get_msg_type() == raft::eraftpb::MessageType::MsgPropose);
                deliver_after_read_index(&mut cluster, message);
            }
        }
    };
    assert_eq!(reply, Ok(ClientResponse::Stored));
    let seen = calls.calls.lock().unwrap();
    assert_eq!(
        seen.iter()
            .filter(|call| matches!(call, Call::Probe(..)))
            .count(),
        3
    );
    assert_eq!(
        seen.iter()
            .filter(|call| matches!(call, Call::Apply(..)))
            .count(),
        2
    );
    assert_eq!(proposals, 1);
    assert_eq!(fixture.owner.owner_applies(), 1);
    assert_eq!(fixture.version(), 1);
    assert!(Instant::now() < deadline);
}

async fn interrupt_probe(at: DuringProbe) {
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = Group::with_backup_count(2, |member, config| replica(member, config, scope)).await;
    let epoch = backend.raft.partition_snapshot().unwrap().epoch;
    let calls = Arc::new(Calls::new(
        fixture.transport.clone(),
        1,
        ClusterEpoch::new(epoch.value() + 1),
        Fault::Request,
    ));
    calls.hold_probe.store(true, Ordering::Release);
    backend.value_transport = Some(calls.clone());
    let request = ClientRequestEnvelope::new("probe-boundary", put(b"new"));
    let deadline = Instant::now() + WRITE_WAIT;
    let (route, watch) = backend.watch_put_route(fixture.partition).unwrap();
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let route_intact = std::sync::atomic::AtomicBool::new(true);
    let op = backend.write_at_direct_route(
        "tenant",
        &request,
        1024,
        deadline,
        CheckedPutRoute { epoch, watch },
        |view, leader| {
            (leader.is_none_or(|leader| leader == 1)
                && view.term == route.term
                && route_intact.load(Ordering::Acquire))
            .then_some(view.epoch)
        },
    );
    #[cfg(feature = "od7-read-trace")]
    let (path_tx, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (reads_tx, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let op = put_path::CAPTURE.scope(
        path_tx,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(reads_tx, op),
    );
    let mut op = Box::pin(op);
    drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = &mut op => panic!("before exact probe: {reply:?}"),
                _ = calls.probed.notified() => {}
            }
        }),
    )
    .await;
    let lane = fixture.owner.lane(fixture.partition).unwrap();
    assert!(lane.storage.try_lock().is_ok());
    assert!(lane.writer.try_acquire().is_err());
    {
        let seen = calls.calls.lock().unwrap();
        assert!(matches!(seen.last(), Some(Call::Probe(p, true, _)) if p.epoch == calls.epoch));
    }
    match at {
        DuringProbe::AdvanceCut => {
            let leader = cluster.node(1);
            let view = leader.partition_snapshot().unwrap();
            leader
                .propose_primary_rebalance(hydracache::PrimaryRebalanceCommand::Cancel {
                    id: view.primary_rebalance.unwrap().id,
                    at_epoch: view.epoch,
                })
                .unwrap();
            cluster.drain_until_idle(leader.take_outbound_messages());
            cluster.tick_node(1);
        }
        DuringProbe::UnreadableImage => fixture
            .owner
            .journal
            .fail_reads_for_test(Some(fixture.partition)),
        DuringProbe::NewTerm => {
            tokio::time::advance(Duration::from_millis(1)).await;
            cluster.request_leadership_transfer(1, 2).unwrap();
            cluster.tick_node(2);
            assert_ne!(backend.raft.partition_snapshot().unwrap().term, route.term);
        }
        DuringProbe::ChangedPrior => {
            let leader = cluster.node(1);
            let intervening = PartitionValuePrefix {
                partition: fixture.partition,
                epoch: calls.epoch,
                version: 1,
                previous: [0; 32],
                digest: [91; 32],
            };
            leader.propose_value_prefix(intervening).unwrap();
            cluster.drain_until_idle(leader.take_outbound_messages());
            cluster.tick_node(1);
            assert_eq!(
                backend.raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition],
                intervening
            );
        }
        DuringProbe::RouteRefused => route_intact.store(false, Ordering::Release),
        DuringProbe::Deadline(offset) => {
            let advance = deadline - Instant::now();
            tokio::time::advance(if offset < 0 {
                advance - Duration::from_millis(offset.unsigned_abs())
            } else {
                advance + Duration::from_millis(offset as u64)
            })
            .await;
        }
        DuringProbe::Cancel => {
            drop(op);
            assert!(lane.writer.try_acquire().is_ok());
            assert!(backend
                .watch_put_route(fixture.partition)
                .unwrap()
                .1
                .is_some());
            assert_eq!(calls.calls.lock().unwrap().len(), 3);
            return;
        }
        DuringProbe::CancelApply => {
            fixture.transport.hold.store(true, Ordering::Release);
            calls.resume_probe.add_permits(1);
            drive(
                &mut cluster,
                &mut messages,
                std::pin::pin!(async {
                    tokio::select! {
                        reply = &mut op => panic!("before repeated Apply: {reply:?}"),
                        permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
                    }
                }),
            )
            .await;
            assert!(lane.storage.try_lock().is_ok());
            drop(op);
            assert!(lane.writer.try_acquire().is_ok());
            assert!(backend
                .watch_put_route(fixture.partition)
                .unwrap()
                .1
                .is_some());
            assert_eq!(calls.calls.lock().unwrap().len(), 4);
            assert_eq!(fixture.transport.acks.lock().unwrap().len(), 1);
            return;
        }
    }
    calls.resume_probe.add_permits(1);
    let output = drive(&mut cluster, &mut messages, op.as_mut()).await;
    fixture.owner.journal.fail_reads_for_test(None);
    drop(op);
    assert!(lane.writer.try_acquire().is_ok());
    assert!(backend
        .watch_put_route(fixture.partition)
        .unwrap()
        .1
        .is_some());
    let seen = calls.calls.lock().unwrap();
    let attempts: Vec<_> = seen
        .iter()
        .filter_map(|call| match call {
            Call::Apply(target, p, _) => Some((target, p)),
            _ => None,
        })
        .collect();
    match at {
        DuringProbe::AdvanceCut => {
            assert!(
                matches!(output, Ok((ClientResponse::Stored, Some(_)))),
                "{output:?}"
            );
            let [first, failed, new_first, new_second] = attempts.as_slice() else {
                panic!("expected both slots to apply in the new cut: {attempts:?}");
            };
            assert_eq!((first.0, failed.0), (new_first.0, new_second.0));
            assert_eq!(new_first.1, new_second.1);
            assert_eq!(new_first.1.epoch.value(), calls.epoch.value() + 1);
            assert_single_prefix_proposal(&cluster, *new_first.1);
            assert_eq!(fixture.owner.owner_applies(), 2);
        }
        DuringProbe::Deadline(-1) => {
            assert_eq!(
                attempts.len(),
                3,
                "the last millisecond permits the exact repeat"
            );
            if output.is_ok() {
                assert!(Instant::now() < deadline);
            }
        }
        _ => {
            assert_eq!(output, Err(ambiguous()), "{at:?}");
            assert_eq!(attempts.len(), 2, "{at:?} sent another Apply");
            assert_eq!(fixture.owner.owner_applies(), 1);
        }
    }
    #[cfg(feature = "od7-read-trace")]
    if matches!(at, DuringProbe::NewTerm | DuringProbe::RouteRefused) {
        let path = paths.try_recv().unwrap();
        if matches!(at, DuringProbe::NewTerm) {
            let [attempt] = path.continuations.as_slice() else {
                panic!("a new term must get a fresh proof before rechecking the route");
            };
            assert!(attempt.proof_index.is_some() && attempt.prepared.is_none());
            event(&path, "continuation", "route_refused");
            let reads: Vec<_> = std::iter::from_fn(|| reads.try_recv().ok()).collect();
            eprintln!(
                "PLAN027_INSTALLED_M3 {}",
                serde_json::json!({"case":"CatchupNewTerm","path":path,"reads":reads})
            );
        } else {
            assert!(path.continuations.is_empty());
        }
    }
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_nontransition_fence_refusal_never_enters_continuation() {
    let Group {
        mut cluster,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    let request = ClientRequestEnvelope::new("fence-refusal", put(b"new"));
    let (tx, mut paths) = tokio::sync::mpsc::unbounded_channel();
    let op = put_path::CAPTURE.scope(
        tx,
        REFUSE_INSTALLED_PUT_FOR_TEST.scope(
            (),
            backend.write_at_proven("tenant", &request, 1024, Instant::now() + WRITE_WAIT, None),
        ),
    );
    assert_eq!(
        drive(&mut cluster, &mut messages, std::pin::pin!(op)).await,
        Err(ambiguous())
    );
    let path = paths.try_recv().unwrap();
    assert!(path
        .events
        .iter()
        .any(|e| (e.stage, e.outcome) == ("local_authority", "refused")));
    assert!(
        path.events.iter().all(|e| e.stage != "continuation"),
        "{:?}",
        path.events
    );
    assert!(path.replica_applies.is_empty());
}

#[tokio::test(start_paused = true)]
async fn plan027_catchup_reacquires_all_backup_acks_after_cut_change() {
    interrupt_probe(DuringProbe::AdvanceCut).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_catchup_stops_if_pending_image_is_unreadable() {
    interrupt_probe(DuringProbe::UnreadableImage).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_catchup_rechecks_term_prior_and_route_after_probe() {
    for boundary in [
        DuringProbe::NewTerm,
        DuringProbe::ChangedPrior,
        DuringProbe::RouteRefused,
    ] {
        interrupt_probe(boundary).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_catchup_respects_deadline_and_cancellation_during_probe() {
    for boundary in [
        DuringProbe::Deadline(-1),
        DuringProbe::Deadline(0),
        DuringProbe::Deadline(1),
        DuringProbe::Cancel,
        DuringProbe::CancelApply,
    ] {
        interrupt_probe(boundary).await;
    }
}

#[derive(Clone, Copy, Debug)]
enum AuditEcho {
    Ahead,
    Behind,
    Prior,
    Address,
    Generation,
    Decode,
}

#[derive(Clone, Debug)]
enum AuditCall {
    Apply(usize, bool),
    Probe(usize, bool, bool, Instant),
}

struct AuditTransport {
    peer: Arc<PeerTransport>,
    older: RaftPartitionSnapshot,
    caught_up: [AtomicBool; 2],
    calls: Mutex<Vec<AuditCall>>,
    probe_gate: Semaphore,
    hold_current: bool,
    hold_initial_ack: bool,
    hold_certified_probe: bool,
    ack_entered: Semaphore,
    ack_gate: Semaphore,
    first_current: Semaphore,
    invalid: Option<AuditEcho>,
    entered: Semaphore,
}

impl AuditTransport {
    fn new(peer: Arc<PeerTransport>, older: RaftPartitionSnapshot) -> Self {
        Self {
            peer,
            older,
            caught_up: Default::default(),
            calls: Default::default(),
            probe_gate: Semaphore::new(0),
            hold_current: false,
            hold_initial_ack: false,
            hold_certified_probe: false,
            ack_entered: Semaphore::new(0),
            ack_gate: Semaphore::new(0),
            first_current: Semaphore::new(0),
            invalid: None,
            entered: Semaphore::new(0),
        }
    }

    fn slot(&self, target: &PartitionMember) -> usize {
        self.peer
            .replicas
            .iter()
            .position(|replica| replica.local == *target)
            .unwrap()
    }

    fn snapshot(&self, slot: usize) -> RaftPartitionSnapshot {
        if self.caught_up[slot].load(Ordering::Acquire) {
            self.peer.replica_rafts[slot].partition_snapshot().unwrap()
        } else {
            self.older.clone()
        }
    }
}

#[async_trait::async_trait]
impl ReplicaTransport for AuditTransport {
    async fn apply(&self, message: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        let slot = self.slot(&message.target);
        let source = message.mutation.owner.node.clone();
        let reply = self.peer.replicas[slot].apply_replica(
            &self.snapshot(slot),
            source.as_str(),
            message.epoch(),
            message,
        );
        self.calls
            .lock()
            .unwrap()
            .push(AuditCall::Apply(slot, reply.is_ok()));
        if self.hold_initial_ack && reply.is_ok() && !self.caught_up[slot].load(Ordering::Acquire) {
            self.ack_entered.add_permits(1);
            self.ack_gate.acquire().await.unwrap().forget();
        }
        reply
    }

    async fn probe(&self, message: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        let slot = self.slot(&message.target);
        let previous = message.epoch == self.older.epoch;
        let reply = self.peer.replicas[slot].prove_replica(
            &self.snapshot(slot),
            self.peer.source.node.as_str(),
            message.epoch.value(),
            message.clone(),
        );
        self.calls.lock().unwrap().push(AuditCall::Probe(
            slot,
            previous,
            reply.is_ok(),
            Instant::now(),
        ));
        if !previous {
            if let Some(change) = self.invalid {
                let mut echo = message.clone();
                match change {
                    AuditEcho::Ahead => echo.epoch = ClusterEpoch::new(echo.epoch.value() + 2),
                    AuditEcho::Behind => echo.epoch = self.older.epoch,
                    AuditEcho::Prior => {
                        echo.required = Some(PartitionValuePrefix {
                            partition: echo.partition,
                            epoch: echo.epoch,
                            version: 1,
                            previous: [0; 32],
                            digest: [19; 32],
                        });
                    }
                    AuditEcho::Address => echo.target.node = self.peer.source.node.clone(),
                    AuditEcho::Generation => {
                        echo.target.generation = hydracache::ClusterGeneration::new(99);
                    }
                    AuditEcho::Decode => return Err(CacheError::Decode("audit prefix".into())),
                }
                return Ok(echo);
            }
        }
        if !previous {
            self.first_current.add_permits(1);
        }
        if (self.hold_current && !previous)
            || (self.hold_certified_probe && message.required.is_some())
        {
            self.entered.add_permits(1);
            self.probe_gate.acquire().await.unwrap().forget();
        }
        reply
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_b1_audit_two_backups_catch_up_sequentially() {
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = Group::with_backup_count(2, |member, config| replica(member, config, scope)).await;
    let older = backend.raft.partition_snapshot().unwrap();
    let mut transport = AuditTransport::new(fixture.transport.clone(), older);
    transport.hold_current = true;
    let transport = Arc::new(transport);
    backend.value_transport = Some(transport.clone());
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let request = ClientRequestEnvelope::new("audit-both", put(b"both"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut op = Box::pin(backend.write_at_proven("tenant", &request, 1024, deadline, None));
    for slot in 0..2 {
        // The held reply was produced under F-1. Let it return, then F is
        // visible only at this slot on the next probe.
        for expected_ok in [false, true] {
            drive(
                &mut cluster,
                &mut messages,
                std::pin::pin!(async {
                    tokio::select! {
                        reply = &mut op => panic!("slot {slot} exited early: {reply:?}"),
                        permit = transport.entered.acquire() => permit.unwrap().forget(),
                    }
                }),
            )
            .await;
            assert!(matches!(
                transport.calls.lock().unwrap().last(),
                Some(AuditCall::Probe(seen, false, ok, _)) if *seen == slot && *ok == expected_ok
            ));
            assert_eq!(fixture.owner.owner_applies(), 1);
            transport.caught_up[slot].store(true, Ordering::Release);
            transport.probe_gate.add_permits(1);
        }
    }
    let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
    let prefix = backend.raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition];
    assert_eq!(reply, Ok((ClientResponse::Stored, Some(prefix.into()))));
    assert_eq!(fixture.owner.owner_applies(), 1);
    let history = fixture.owner.assert_put_history(prefix, &[b"both"]);
    for backup in &fixture.transport.replicas {
        assert_eq!(backup.replica_applies(), 1);
        assert_eq!(backup.assert_put_history(prefix, &[b"both"]), history);
    }
    assert_single_prefix_proposal(&cluster, prefix);
    let calls = transport.calls.lock().unwrap();
    eprintln!("audit sequential {calls:?}");
    assert_eq!(calls.len(), 8);
    for (slot, segment) in calls.chunks_exact(4).enumerate() {
        let [AuditCall::Apply(first, false), AuditCall::Probe(failed, false, false, failed_at), AuditCall::Probe(exact, false, true, exact_at), AuditCall::Apply(last, true)] =
            segment
        else {
            panic!("unexpected slot {slot} history: {segment:?}");
        };
        assert_eq!([*first, *failed, *exact, *last], [slot; 4]);
        assert!(*exact_at - *failed_at >= Duration::from_millis(5));
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_b1_audit_echo_matrix_never_retries_apply() {
    for damage in [
        AuditEcho::Ahead,
        AuditEcho::Behind,
        AuditEcho::Prior,
        AuditEcho::Address,
        AuditEcho::Generation,
        AuditEcho::Decode,
    ] {
        let Group {
            mut cluster,
            fixture,
            mut backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let older = backend.raft.partition_snapshot().unwrap();
        let mut transport = AuditTransport::new(fixture.transport.clone(), older);
        transport.invalid = Some(damage);
        let transport = Arc::new(transport);
        backend.value_transport = Some(transport.clone());
        start_wave(&mut cluster, &fixture.owner, unrelated);
        let request = ClientRequestEnvelope::new("audit-invalid", put(b"value"));
        let deadline = Instant::now() + WRITE_WAIT;
        let op = backend.write_at_proven("tenant", &request, 1024, deadline, None);
        assert_eq!(
            drive(&mut cluster, &mut messages, std::pin::pin!(op)).await,
            Err(ambiguous()),
            "{damage:?}"
        );
        let calls = transport.calls.lock().unwrap();
        eprintln!("audit invalid damage={damage:?} {calls:?}");
        assert!(matches!(
            calls.as_slice(),
            [
                AuditCall::Apply(0, false),
                AuditCall::Probe(0, false, false, _)
            ]
        ));
        assert_eq!(fixture.owner.owner_applies(), 1);
        assert!(!backend
            .raft
            .partition_snapshot()
            .unwrap()
            .value_prefixes
            .contains_key(&fixture.partition));
        assert!(Instant::now() < deadline);
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum AuditWait {
    Apply,
    Readiness,
    Continuation,
}

#[derive(Clone, Copy, Debug)]
enum AuditStop {
    Deadline,
    CancelPause,
    CancelProbe,
}

#[derive(Clone, Copy, Debug)]
enum PrefixWaitBoundary {
    Damaged(AuditEcho),
    ReadinessRouteRefused,
    CoverageCutChanged,
}

async fn prefix_wait_boundary(place: AuditWait, boundary: PrefixWaitBoundary) {
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    if place == AuditWait::Readiness {
        let seed = ClientRequestEnvelope::new("ready-seed", put(b"seed"));
        let op = backend.write_at_proven("tenant", &seed, 1024, Instant::now() + WRITE_WAIT, None);
        drive(&mut cluster, &mut messages, std::pin::pin!(op))
            .await
            .unwrap();
        cluster.tick_node(1);
        for _ in 0..2 {
            Transition::Promote
                .apply(
                    &mut cluster,
                    &fixture.owner,
                    fixture.partition,
                    fixture.partition,
                )
                .await;
        }
    }
    let installs = fixture.owner.owner_applies();
    let older = backend.raft.partition_snapshot().unwrap();
    let mut transport = AuditTransport::new(fixture.transport.clone(), older);
    transport.hold_initial_ack = place == AuditWait::Continuation;
    transport.hold_current = !matches!(boundary, PrefixWaitBoundary::Damaged(_));
    if let PrefixWaitBoundary::Damaged(change) = boundary {
        transport.invalid = Some(change);
    }
    let transport = Arc::new(transport);
    backend.value_transport = Some(transport.clone());
    if place == AuditWait::Readiness {
        start_wave(&mut cluster, &fixture.owner, unrelated);
    }
    let (route, watch) = backend.watch_put_route(fixture.partition).unwrap();
    let route_intact = AtomicBool::new(true);
    let request = ClientRequestEnvelope::new("prefix-boundary", put(b"new"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut op = std::pin::pin!(backend.write_at_direct_route(
        "tenant",
        &request,
        1024,
        deadline,
        CheckedPutRoute {
            epoch: route.epoch,
            watch
        },
        |view, _| route_intact.load(Ordering::Acquire).then_some(view.epoch),
    ));
    if place == AuditWait::Continuation {
        drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("before initial ACK: {reply:?}"),
                    permit = transport.ack_entered.acquire() => permit.unwrap().forget(),
                }
            }),
        )
        .await;
        start_wave(&mut cluster, &fixture.owner, unrelated);
        transport.ack_gate.add_permits(1);
    }
    let wait = async |mut op: std::pin::Pin<&mut _>| {
        tokio::select! {
            reply = &mut op => panic!("before coverage reply: {reply:?}"),
            permit = transport.entered.acquire() => permit.unwrap().forget(),
        }
    };
    match boundary {
        PrefixWaitBoundary::Damaged(_) => {
            let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
            let calls = transport.calls.lock().unwrap();
            if place == AuditWait::Readiness {
                assert_eq!(reply, Err(before_apply()));
                assert!(
                    matches!(calls.as_slice(), [AuditCall::Probe(0, false, _, _)]),
                    "{calls:?}"
                );
                assert_eq!(fixture.owner.owner_applies(), installs);
            } else {
                assert_eq!(reply, Err(ambiguous()));
                assert!(
                    matches!(
                        calls.as_slice(),
                        [AuditCall::Apply(0, true), AuditCall::Probe(0, false, _, _)]
                    ),
                    "{calls:?}"
                );
                assert_eq!(fixture.owner.owner_applies(), installs + 1);
            }
        }
        PrefixWaitBoundary::ReadinessRouteRefused => {
            drive(
                &mut cluster,
                &mut messages,
                std::pin::pin!(wait(op.as_mut())),
            )
            .await;
            transport.caught_up[0].store(true, Ordering::Release);
            transport.probe_gate.add_permits(1);
            drive(
                &mut cluster,
                &mut messages,
                std::pin::pin!(wait(op.as_mut())),
            )
            .await;
            {
                let calls = transport.calls.lock().unwrap();
                assert!(
                    matches!(
                        calls.as_slice(),
                        [
                            AuditCall::Probe(0, false, false, _),
                            AuditCall::Probe(0, false, true, _)
                        ]
                    ),
                    "{calls:?}"
                );
            }
            route_intact.store(false, Ordering::Release);
            transport.probe_gate.add_permits(1);
            assert_eq!(
                drive(&mut cluster, &mut messages, op.as_mut()).await,
                Err(before_apply())
            );
            assert_eq!(fixture.owner.owner_applies(), installs);
        }
        PrefixWaitBoundary::CoverageCutChanged => {
            drive(
                &mut cluster,
                &mut messages,
                std::pin::pin!(wait(op.as_mut())),
            )
            .await;
            let leader = cluster.node(1);
            let view = leader.partition_snapshot().unwrap();
            leader
                .propose_primary_rebalance(hydracache::PrimaryRebalanceCommand::Cancel {
                    id: view.primary_rebalance.unwrap().id,
                    at_epoch: view.epoch,
                })
                .unwrap();
            cluster.drain_until_idle(leader.take_outbound_messages());
            cluster.tick_node(1);
            transport.caught_up[0].store(true, Ordering::Release);
            transport.probe_gate.add_permits(2);
            let reply = drive(&mut cluster, &mut messages, op.as_mut()).await;
            let calls = transport.calls.lock().unwrap();
            assert!(
                matches!(
                    calls.as_slice(),
                    [
                        AuditCall::Apply(0, true),
                        AuditCall::Probe(0, false, false, _),
                        AuditCall::Probe(0, false, true, _),
                        AuditCall::Apply(0, true)
                    ]
                ),
                "{calls:?}"
            );
            assert!(
                matches!(reply, Ok((ClientResponse::Stored, Some(_)))),
                "{reply:?}"
            );
            assert_eq!(fixture.owner.owner_applies(), installs + 2);
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_readiness_rechecks_route_after_wait() {
    prefix_wait_boundary(
        AuditWait::Readiness,
        PrefixWaitBoundary::ReadinessRouteRefused,
    )
    .await;
}

#[tokio::test(start_paused = true)]
async fn plan027_readiness_does_not_retry_damaged_probe() {
    for fault in [AuditEcho::Generation, AuditEcho::Decode] {
        prefix_wait_boundary(AuditWait::Readiness, PrefixWaitBoundary::Damaged(fault)).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_coverage_does_not_retry_damaged_probe() {
    for fault in [AuditEcho::Generation, AuditEcho::Decode] {
        prefix_wait_boundary(AuditWait::Continuation, PrefixWaitBoundary::Damaged(fault)).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_coverage_stops_probing_the_old_cut() {
    prefix_wait_boundary(
        AuditWait::Continuation,
        PrefixWaitBoundary::CoverageCutChanged,
    )
    .await;
}

async fn audit_stopped_wait(place: AuditWait, stop: AuditStop) {
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    if place == AuditWait::Readiness {
        let seed = ClientRequestEnvelope::new("audit-ready-seed", put(b"seed"));
        let seed =
            backend.write_at_proven("tenant", &seed, 1024, Instant::now() + WRITE_WAIT, None);
        drive(&mut cluster, &mut messages, std::pin::pin!(seed))
            .await
            .unwrap();
        cluster.tick_node(1);
        for _ in 0..2 {
            Transition::Promote
                .apply(
                    &mut cluster,
                    &fixture.owner,
                    fixture.partition,
                    fixture.partition,
                )
                .await;
        }
    }
    let initial_installs = fixture.owner.owner_applies();
    let older = backend.raft.partition_snapshot().unwrap();
    let mut transport = AuditTransport::new(fixture.transport.clone(), older);
    transport.hold_current = matches!(stop, AuditStop::CancelProbe);
    transport.hold_initial_ack = place == AuditWait::Continuation;
    let transport = Arc::new(transport);
    backend.value_transport = Some(transport.clone());
    if place != AuditWait::Continuation {
        start_wave(&mut cluster, &fixture.owner, unrelated);
    }
    let req = ClientRequestEnvelope::new("audit-stopped", put(b"stopped"));
    let begin = Instant::now();
    let deadline = begin + Duration::from_millis(31);
    let mut op = Box::pin(backend.write_at_proven("tenant", &req, 1024, deadline, None));
    if place == AuditWait::Continuation {
        drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    reply = &mut op => panic!("before ACK: {reply:?}"),
                    permit = transport.ack_entered.acquire() => permit.unwrap().forget(),
                }
            }),
        )
        .await;
        start_wave(&mut cluster, &fixture.owner, unrelated);
        transport.ack_gate.add_permits(1);
    }
    let lane = fixture.owner.lane(fixture.partition).unwrap();
    match stop {
        AuditStop::Deadline => {
            let result = drive(&mut cluster, &mut messages, op.as_mut()).await;
            assert_eq!(
                result,
                if place == AuditWait::Readiness {
                    Err(before_apply())
                } else {
                    Err(ambiguous())
                },
                "{place:?}"
            );
            assert_eq!(Instant::now(), deadline, "{place:?}");
            let calls = transport.calls.lock().unwrap();
            let attempts: Vec<_> = calls
                .iter()
                .filter_map(|call| match call {
                    AuditCall::Probe(0, false, false, at) => Some(*at),
                    _ => None,
                })
                .collect();
            eprintln!(
                "audit expiry {place:?} calls={calls:?} elapsed={:?}",
                Instant::now() - begin
            );
            assert!((3..=7).contains(&attempts.len()), "{attempts:?}");
            assert!(attempts
                .windows(2)
                .all(|pair| pair[1] - pair[0] >= Duration::from_millis(5)));
        }
        AuditStop::CancelPause | AuditStop::CancelProbe => {
            // Poll the PUT first after the notification. A non-held negative probe
            // has returned and the PUT is parked on its timer at this point.
            drive(
                &mut cluster,
                &mut messages,
                std::pin::pin!(async {
                    tokio::select! {
                        biased;
                        reply = &mut op => panic!("before cancellation at {place:?}: {reply:?}"),
                        permit = transport.first_current.acquire() => permit.unwrap().forget(),
                    }
                }),
            )
            .await;
            assert!(lane.writer.try_acquire().is_err());
            assert!(lane.storage.try_lock().is_ok());
            assert_eq!(fixture.owner.writes.available_permits(), MAX_WRITES - 1);
            assert_eq!(
                transport.entered.available_permits(),
                usize::from(matches!(stop, AuditStop::CancelProbe)),
            );
        }
    }
    drop(op);
    assert_eq!(
        fixture.owner.owner_applies() - initial_installs,
        u64::from(place != AuditWait::Readiness)
    );
    assert!(lane.writer.try_acquire().is_ok());
    assert!(lane.storage.try_lock().is_ok());
    assert_eq!(fixture.owner.writes.available_permits(), MAX_WRITES);
    // One watch exists per partition, so a leaked one refuses the next.
    drop(
        backend
            .watch_put_route(fixture.partition)
            .unwrap()
            .1
            .expect("leaked watch slot"),
    );
    if !matches!(stop, AuditStop::Deadline) {
        transport.caught_up[0].store(true, Ordering::Release);
        backend.value_transport = Some(fixture.transport.clone());
        let next = ClientRequestEnvelope::new("audit-after-cancel", put(b"next"));
        let next =
            backend.write_at_proven("tenant", &next, 1024, Instant::now() + WRITE_WAIT, None);
        let result = drive(&mut cluster, &mut messages, std::pin::pin!(next)).await;
        assert!(
            matches!(result, Ok((ClientResponse::Stored, Some(_)))),
            "{place:?} {stop:?} {result:?}"
        );
        let prefix = backend.raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition];
        let values: &[&[u8]] = match place {
            AuditWait::Readiness => &[b"seed", b"next"],
            AuditWait::Apply => &[b"stopped", b"next"],
            AuditWait::Continuation => &[b"next"],
        };
        let history = fixture.owner.assert_put_history(prefix, values);
        assert_eq!(
            fixture.transport.replicas[0].assert_put_history(prefix, values),
            history
        );
        eprintln!("audit cancellation {place:?} {stop:?} history={history:?}");
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_b1_audit_original_deadline_all_waits() {
    for place in [
        AuditWait::Apply,
        AuditWait::Readiness,
        AuditWait::Continuation,
    ] {
        audit_stopped_wait(place, AuditStop::Deadline).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_b1_audit_cancel_and_recover_all_waits() {
    for place in [
        AuditWait::Apply,
        AuditWait::Readiness,
        AuditWait::Continuation,
    ] {
        for stop in [AuditStop::CancelPause, AuditStop::CancelProbe] {
            audit_stopped_wait(place, stop).await;
        }
    }
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_b1_audit_term_refusal_never_enters_continuation() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    fixture.transport.hold_ack.store(true, Ordering::Release);
    let req = ClientRequestEnvelope::new("audit-term", put(b"term"));
    let deadline = Instant::now() + WRITE_WAIT;
    let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
    let mut op = Box::pin(put_path::CAPTURE.scope(
        tx,
        backend.write_at_proven("tenant", &req, 1024, deadline, None),
    ));
    wait_for_durable_ack(&mut cluster, &mut messages, &fixture.transport, op.as_mut()).await;
    let old_term = backend.raft.partition_snapshot().unwrap().term;
    cluster.request_leadership_transfer(1, 2).unwrap();
    cluster.tick_node(2);
    assert_ne!(backend.raft.partition_snapshot().unwrap().term, old_term);
    fixture.transport.release.add_permits(1);
    assert_eq!(
        drive(&mut cluster, &mut messages, op.as_mut()).await,
        Err(ambiguous())
    );
    let path = rx.try_recv().unwrap();
    assert!(path
        .events
        .iter()
        .any(|entry| (entry.stage, entry.outcome) == ("proposal", "refused")));
    assert!(
        path.events
            .iter()
            .all(|entry| entry.stage != "continuation"),
        "{:?}",
        path.events
    );
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_b1_audit_predecessor_rechecked_at_registration() {
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let seed = ClientRequestEnvelope::new("audit-predecessor", put(b"predecessor"));
    let next = ClientRequestEnvelope::new("audit-successor", put(b"successor"));
    let deadline = Instant::now() + WRITE_WAIT;
    fixture.transport.hold_ack.store(true, Ordering::Release);
    let mut first = Box::pin(backend.write_at_proven("tenant", &seed, 1024, deadline, None));
    wait_for_durable_ack(
        &mut cluster,
        &mut messages,
        &fixture.transport,
        first.as_mut(),
    )
    .await;
    drop(first);
    fixture.transport.hold_ack.store(false, Ordering::Release);
    let start = backend.raft.partition_snapshot().unwrap();
    let mut transport = AuditTransport::new(fixture.transport.clone(), start.clone());
    transport.hold_current = true;
    transport.hold_certified_probe = true;
    transport.caught_up[0].store(true, Ordering::Release);
    let transport = Arc::new(transport);
    backend.value_transport = Some(transport.clone());
    let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel();
    let mut op = Box::pin(put_path::CAPTURE.scope(
        tx,
        backend.write_at_proven("tenant", &next, 1024, deadline, None),
    ));
    drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                reply = &mut op => panic!("before final predecessor coverage: {reply:?}"),
                permit = transport.entered.acquire() => permit.unwrap().forget(),
            }
        }),
    )
    .await;
    let certified = backend.raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition];
    assert_eq!(certified.version, 1);
    start_wave(&mut cluster, &fixture.owner, unrelated);
    transport.probe_gate.add_permits(1);
    assert_eq!(
        drive(&mut cluster, &mut messages, op.as_mut()).await,
        Err(before_apply())
    );
    let path = rx.try_recv().unwrap();
    assert!(
        path.events.iter().any(|entry| {
            (entry.stage, entry.outcome) == ("prepare", "predecessor_uncertified")
        }),
        "{:?}",
        path.events
    );
}

#[derive(Clone, Copy, Debug)]
enum AuditChange {
    Pause,
    Probe,
    AfterExact,
}

#[tokio::test(start_paused = true)]
async fn plan027_b1_audit_configuration_recollects_both_slots() {
    for point in [
        AuditChange::Pause,
        AuditChange::Probe,
        AuditChange::AfterExact,
    ] {
        let Group {
            mut cluster,
            fixture,
            mut backend,
            mut messages,
            unrelated,
        } = Group::with_backup_count(2, |member, config| replica(member, config, scope)).await;
        let older = backend.raft.partition_snapshot().unwrap();
        let mut transport = AuditTransport::new(fixture.transport.clone(), older);
        transport.hold_current = !matches!(point, AuditChange::Pause);
        transport.caught_up[0].store(true, Ordering::Release);
        let transport = Arc::new(transport);
        backend.value_transport = Some(transport.clone());
        start_wave(&mut cluster, &fixture.owner, unrelated);
        let req = ClientRequestEnvelope::new("audit-config", put(b"configuration"));
        let mut op = Box::pin(backend.write_at_proven(
            "tenant",
            &req,
            1024,
            Instant::now() + WRITE_WAIT,
            None,
        ));
        drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(async {
                tokio::select! {
                    biased;
                    reply = &mut op => panic!("before configuration switch: {reply:?}"),
                    permit = transport.first_current.acquire() => permit.unwrap().forget(),
                }
            }),
        )
        .await;
        let lane = fixture.owner.lane(fixture.partition).unwrap();
        let storage = if matches!(point, AuditChange::AfterExact) {
            transport.caught_up[1].store(true, Ordering::Release);
            transport.probe_gate.add_permits(1);
            drive(
                &mut cluster,
                &mut messages,
                std::pin::pin!(async {
                    tokio::select! {
                        biased;
                        reply = &mut op => panic!("before exact probe: {reply:?}"),
                        permit = transport.first_current.acquire() => permit.unwrap().forget(),
                    }
                }),
            )
            .await;
            assert!(matches!(
                transport.calls.lock().unwrap().last(),
                Some(AuditCall::Probe(1, false, true, _))
            ));
            let storage = lane.storage.try_lock().unwrap();
            transport.probe_gate.add_permits(1);
            assert!(
                std::future::poll_fn(|cx| std::task::Poll::Ready(
                    std::future::Future::poll(op.as_mut(), cx).is_pending()
                ))
                .await
            );
            Some(storage)
        } else {
            None
        };
        let epoch = backend.raft.partition_snapshot().unwrap().epoch;
        cluster.propose_remove_voter(1, 3).unwrap();
        cluster.tick_node(1);
        assert_eq!(backend.raft.partition_snapshot().unwrap().epoch, epoch);
        transport.caught_up[1].store(true, Ordering::Release);
        drop(storage);
        transport.probe_gate.add_permits(8);
        let result = drive(&mut cluster, &mut messages, op.as_mut()).await;
        let calls = transport.calls.lock().unwrap();
        eprintln!("audit config {point:?} {result:?} {calls:?}");
        assert!(matches!(result, Ok((ClientResponse::Stored, Some(_)))));
        let applies: Vec<_> = calls
            .iter()
            .filter_map(|call| match call {
                AuditCall::Apply(slot, ok) => Some((*slot, *ok)),
                _ => None,
            })
            .collect();
        assert_eq!(applies, [(0, true), (1, false), (0, true), (1, true)]);
        assert_eq!(fixture.owner.owner_applies(), 1);
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_b1_audit_wait_isolates_partition_and_hides_pending() {
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let older = backend.raft.partition_snapshot().unwrap();
    let transport = Arc::new(AuditTransport::new(fixture.transport.clone(), older));
    backend.value_transport = Some(transport.clone());
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let view = backend.raft.partition_snapshot().unwrap();
    let other = (0..4096)
        .find_map(|i| {
            let raw = format!("audit-other-{i}");
            let partition = scope().locate(raw.as_bytes().to_vec()).ok()?.0;
            let assignment = fixture.owner.placement(&view, partition)?;
            (partition != unrelated
                && partition != fixture.partition
                && assignment.primary == fixture.owner.local
                && assignment.backups == [fixture.transport.replicas[0].local.clone()])
            .then(|| StructuredKey::new(vec![raw]).unwrap())
        })
        .unwrap();
    let req = ClientRequestEnvelope::new("audit-hidden", put(b"hidden"));
    let deadline = Instant::now() + WRITE_WAIT;
    let mut op = Box::pin(backend.write_at_proven("tenant", &req, 1024, deadline, None));
    drive(
        &mut cluster,
        &mut messages,
        std::pin::pin!(async {
            tokio::select! {
                biased;
                reply = &mut op => panic!("blocked PUT returned: {reply:?}"),
                permit = transport.first_current.acquire() => permit.unwrap().forget(),
            }
        }),
    )
    .await;
    transport.caught_up[0].store(true, Ordering::Release);
    // Keep the first PUT parked while driving the other partition on the same backend.
    let other_put = ClientRequestEnvelope::new(
        "audit-independent",
        ClientRequest::Put {
            ns: parts().0,
            key: other.clone(),
            value: b"visible".to_vec(),
            ttl_ms: None,
            dimensions: Vec::new(),
        },
    );
    let other_op = backend.write_at_proven("tenant", &other_put, 1024, deadline, None);
    assert!(matches!(
        drive(&mut cluster, &mut messages, std::pin::pin!(other_op)).await,
        Ok((ClientResponse::Stored, Some(_)))
    ));
    for (key, value) in [(other, Some(b"visible".to_vec())), (parts().1, None)] {
        let req = ClientRequest::Get { ns: parts().0, key };
        let read = backend
            .read
            .read_at_proven("tenant", &req, deadline, Some(view.epoch));
        let result = drive(&mut cluster, &mut messages, std::pin::pin!(read)).await;
        assert_eq!(
            result.map(|(reply, _)| reply),
            Ok(ClientResponse::Value { value })
        );
    }
    assert!(fixture
        .owner
        .lane(fixture.partition)
        .unwrap()
        .writer
        .try_acquire()
        .is_err());
    assert!(matches!(
        drive(&mut cluster, &mut messages, op.as_mut()).await,
        Ok((ClientResponse::Stored, Some(_)))
    ));
}

#[tokio::test(start_paused = true)]
async fn plan027_b1_audit_only_eligible_writes_wait_for_a_backup() {
    for kind in [
        "plain",
        "forwarded",
        "ttl",
        "cas",
        "conditional",
        "delete",
        "identified",
    ] {
        let clock = Arc::new(ManualClock::default());
        *clock.0.lock().unwrap() = Some(TimeObservation {
            now_ms: 100,
            uncertainty_ms: 2,
        });
        let Group {
            mut cluster,
            fixture,
            mut backend,
            mut messages,
            unrelated,
        } = Group::with_replicas(|local, replication| {
            Arc::new(
                ValueReplica::with_journal(ValueJournal::temporary(), local, scope(), replication)
                    .unwrap()
                    .with_clock(Some(ReplicaClock {
                        authority: clock.clone(),
                        maximum_uncertainty_ms: 10,
                    })),
            )
        })
        .await;
        let seed = ClientRequestEnvelope::new("audit-seed", put(b"seed"));
        let seed =
            backend.write_at_proven("tenant", &seed, 1024, Instant::now() + WRITE_WAIT, None);
        drive(&mut cluster, &mut messages, std::pin::pin!(seed))
            .await
            .unwrap();
        cluster.tick_node(1);
        let older = backend.raft.partition_snapshot().unwrap();
        let prior = older.value_prefixes[&fixture.partition];
        let installs = fixture.owner.owner_applies();
        let transport = Arc::new(AuditTransport::new(fixture.transport.clone(), older));
        backend.value_transport = Some(transport.clone());
        start_wave(&mut cluster, &fixture.owner, unrelated);
        let (ns, key) = parts();
        let request = match kind {
            "ttl" => ClientRequest::Put {
                ns,
                key,
                value: b"two".to_vec(),
                ttl_ms: Some(50),
                dimensions: Vec::new(),
            },
            "cas" => ClientRequest::CompareAndSet {
                ns,
                key,
                expected: CasExpectation::Exact(b"seed".to_vec()),
                new_value: b"two".to_vec(),
                level: LockConsistency::Quorum,
            },
            "conditional" => ClientRequest::ConditionalPut {
                ns,
                key,
                value: b"two".to_vec(),
                ttl_ms: None,
                condition: ConditionalPutCondition::IfPresentValue(b"seed".to_vec()),
            },
            "delete" => ClientRequest::Invalidate { ns, key },
            _ => put(b"two"),
        };
        let mut input = ClientRequestEnvelope::new("audit-excluded", request);
        if kind == "identified" {
            let epoch = backend.raft.partition_snapshot().unwrap().epoch;
            input = input.with_idempotency_key(format!("w10e:{}:audit", epoch.value()));
        }
        let start = Instant::now();
        let deadline = start + Duration::from_millis(31);
        let result = if kind == "forwarded" {
            let (route, watch) = backend.watch_put_route(fixture.partition).unwrap();
            assert!(watch.is_some());
            let op = backend.write_at_forwarded_put(
                "tenant",
                &input,
                1024,
                deadline,
                CheckedPutRoute {
                    epoch: route.epoch,
                    watch,
                },
                |view, _| Some(view.epoch),
            );
            drive(&mut cluster, &mut messages, std::pin::pin!(op))
                .await
                .map(|_| ())
        } else {
            let op = backend.write_at_proven("tenant", &input, 1024, deadline, None);
            drive(&mut cluster, &mut messages, std::pin::pin!(op))
                .await
                .map(|_| ())
        };
        assert_eq!(result, Err(ambiguous()), "{kind}");
        let calls = transport.calls.lock().unwrap();
        if matches!(kind, "plain" | "forwarded") {
            // Both watched PUTs hold the original deadline while probing the stale replica.
            assert!(calls.len() > 3, "{calls:?}");
            assert_eq!(Instant::now(), deadline);
        } else {
            assert!(
                matches!(calls.as_slice(), [AuditCall::Apply(0, false)]),
                "{kind} {calls:?}"
            );
            assert_eq!(Instant::now(), start, "{kind}");
        }
        assert_eq!(fixture.owner.owner_applies() - installs, 1, "{kind}");
        assert_eq!(
            backend.raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition],
            prior,
            "{kind}"
        );
    }
}
