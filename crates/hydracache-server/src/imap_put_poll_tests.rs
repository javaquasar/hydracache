//! Characterize the real reply loop, then pair two opt-in diagnostic waits.
use super::*;
use tokio::sync::mpsc;

#[path = "imap_put_drain_order_tests.rs"]
mod drain_order;

type Sample = (Instant, ClusterEpoch, Option<PartitionValuePrefix>);

tokio::task_local! { static POLLS: mpsc::UnboundedSender<Sample>; }

struct Guarded {
    signal: bool,
    backup: Arc<ValueReplica>,
    peer: Arc<PeerTransport>,
}

tokio::task_local! { static GUARDED: Guarded; }

pub(in crate::imap_value_plane) fn mode() -> Option<bool> {
    GUARDED.try_with(|g| g.signal).ok()
}

// Only the test can inspect the backup directly. No assumption about a
// remote echo staying fresh after this observation is made here.
pub(in crate::imap_value_plane) fn validate<S: RaftLogStore>(
    backend: &ValueBackend<S>,
    progress: &mut hydracache_cluster_raft::RaftPutProgress<'_, S>,
    mutation: &Mutation,
    deadline: Instant,
) -> Result<(), ClientErrorEnvelope> {
    let prefix = mutation.certificate();
    let [backup] = mutation.backups.as_slice() else {
        return Err(ambiguous());
    };
    let request = ReplicaPrefix {
        target: backup.clone(),
        epoch: prefix.epoch,
        partition: prefix.partition,
        required: Some(prefix),
        wave: None,
    };
    let echo = GUARDED.with(|g| {
        let snapshot = g.peer.raft.partition_snapshot()?;
        g.backup
            .prove_replica(
                &snapshot,
                mutation.owner.node.as_str(),
                prefix.epoch.value(),
                request.clone(),
            )
            .ok()
    });
    if echo.as_ref() != Some(&request) {
        return Err(ambiguous());
    }
    let lane = backend
        .replica
        .lane(prefix.partition)
        .ok_or_else(ambiguous)?;
    let _guard = lane.storage.try_lock().map_err(|_| ambiguous())?;
    backend.check_installed(mutation)?;
    let valid = progress
        .with_snapshot(|view| {
            view.applied_index == view.commit_index
                && view.epoch == prefix.epoch
                && view.value_prefixes.get(&prefix.partition) == Some(&prefix)
                && backend.replica.roster_compatible(view)
                && admitted(view, &mutation.owner)
                && admitted(view, backup)
                && backend
                    .replica
                    .placement(view, prefix.partition)
                    .is_some_and(|p| p.primary == mutation.owner && p.backups == mutation.backups)
                && Instant::now() < deadline
        })
        .map_err(|_| ambiguous())?;
    valid.then_some(()).ok_or_else(ambiguous)
}

pub(in crate::imap_value_plane) fn sample(
    view: &RaftPartitionSnapshot,
    prefix: PartitionValuePrefix,
) {
    let _ = POLLS.try_with(|out| {
        out.send((
            Instant::now(),
            view.epoch,
            view.value_prefixes.get(&prefix.partition).copied(),
        ))
        .unwrap();
    });
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Schedule {
    PollThenStart,
    StartThenPoll,
    JointCommit,
    ExpireWaiting,
    ResumeLate,
    ResumeAtDeadline,
    DropReply,
    Deferred,
    MissingBackup,
    Transfer,
}

async fn check_poll(leader: bool, schedule: Schedule, signal: Option<bool>) {
    let mut group = Group::new().await;
    let seed = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("seed", put(b"seed")),
    )
    .await;
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    let id = if leader { 2 } else { 1 };
    if leader {
        cluster.request_leadership_transfer(1, 2).unwrap();
        cluster.tick_node(2);
    }
    assert_eq!(cluster.leader_id(), Some(id));
    let before = backend.raft.partition_snapshot().unwrap();
    let index = before.applied_index + 1;
    let (mut proposed, release) = fixture.owner.reply_checkpoint.pause();
    let (tx, mut samples) = mpsc::unbounded_channel();
    let request = ClientRequestEnvelope::new("poll", put(b"two"));
    let deadline = Instant::now() + Duration::from_millis(20);
    let attempt = POLLS.scope(
        tx,
        record_pending_retry(backend.write_at_proven(
            "tenant",
            &request,
            MAX_VALUE_BYTES,
            deadline,
            Some(before.epoch),
        )),
    );
    let attempt = async {
        if let Some(signal) = signal {
            let peer = fixture.transport.clone();
            let original = &peer.replicas[0];
            let backup = if schedule == Schedule::MissingBackup {
                replica(original.local.clone(), original.replication, scope)
            } else {
                original.clone()
            };
            let guarded = Guarded {
                signal,
                backup,
                peer,
            };
            GUARDED.scope(guarded, attempt).await
        } else {
            attempt.await
        }
    };
    tokio::pin!(attempt);
    let initial =
        recovery::drive_read_index(attempt.as_mut(), &mut cluster, &mut messages, leader).await;
    let prefix = tokio::select! {
        result = &mut attempt => panic!("early result {result:?}"),
        result = &mut proposed => result.unwrap(),
    };
    assert_eq!((prefix.version, prefix.previous), (2, seed.digest));
    let mutation = last_mutation(&fixture);
    assert_eq!(mutation.certificate(), prefix);
    assert_eq!(install_counts(&fixture), (2, 2));
    for replica in [&fixture.owner, &fixture.transport.replicas[0]] {
        assert!(replica.journal.has_pending(&mutation).unwrap());
    }
    let outbound = backend.raft.take_outbound_messages();
    assert!(!outbound.is_empty());
    assert_prefix_on_voters(&cluster, fixture.partition, index - 1, Some(seed));
    release.send(()).unwrap();
    let (t0, epoch, first) = tokio::select! {
        result = &mut attempt => panic!("early result {result:?}"),
        sample = samples.recv() => sample.unwrap(),
    };
    assert_eq!((epoch, first), (before.epoch, Some(seed)));
    assert!(deadline > t0 + Duration::from_millis(5));
    tokio::time::advance(Duration::from_millis(1)).await;
    if schedule == Schedule::ExpireWaiting {
        // Keep polling with no certificate, then deliver only after rejection.
        let (reply, reused) = attempt.await;
        assert!(!reused);
        assert!(Instant::now() >= deadline);
        assert_eq!(reply, Err(ambiguous()));
        assert_prefix_on_voters(&cluster, fixture.partition, index - 1, Some(seed));
        cluster.drain_until_idle(outbound);
        cluster.tick_node(id);
        assert_prefix_on_voters(&cluster, fixture.partition, index, Some(prefix));
        let ctx = backup::read_visible(&backend, &mut cluster, &mut messages, prefix, b"two").await;
        assert_ne!(ctx, initial);
        check_history(&fixture, prefix);
        eprintln!("{} poll leader={leader} schedule={schedule:?} signal={signal:?} reply=ambiguous applied_after_timeout=true get=2",if signal.is_some() {"PLAN011"} else {"PLAN010"});
        return;
    }
    if schedule == Schedule::JointCommit {
        use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter};
        let filters = cluster.filters();
        filters.add_filter(
            RaftPacketFilter::new()
                .to(id)
                .message_type(MessageType::MsgAppendResponse)
                .action(RaftFilterAction::Hold),
        );
        cluster.drain_until_idle(outbound);
        let epoch = propose_wave(&mut cluster, &fixture.owner, unrelated);
        assert_prefix_on_voters(&cluster, fixture.partition, index - 1, Some(seed));
        let ack = filters
            .release_held()
            .into_iter()
            .find(|msg| {
                let decoded = msg.decode().unwrap();
                decoded.from == (if leader { 1 } else { 2 })
                    && !decoded.reject
                    && decoded.index == index + 1
            })
            .expect("one acknowledgement covering both entries");
        filters.recover();
        cluster.drain_until_idle([ack]);
        cluster.tick_node(id);
        assert_prefix_on_voters(&cluster, fixture.partition, index + 1, Some(prefix));
        assert_eq!(backend.raft.partition_snapshot().unwrap().epoch, epoch);
    } else {
        cluster.drain_until_idle(outbound);
        cluster.tick_node(id);
        assert_prefix_on_voters(&cluster, fixture.partition, index, Some(prefix));
        assert_eq!(
            backend.raft.partition_snapshot().unwrap().epoch,
            before.epoch
        );
    }
    assert_eq!(Instant::now() - t0, Duration::from_millis(1));
    let ctx = backup::read_visible(&backend, &mut cluster, &mut messages, prefix, b"two").await;
    assert_ne!(ctx, initial);
    assert_eq!(Instant::now() - t0, Duration::from_millis(1));
    if let Some(signal) = signal {
        if schedule == Schedule::Transfer {
            cluster.request_leadership_transfer(id, 3).unwrap();
            cluster.tick_node(3);
            assert_eq!(cluster.leader_id(), Some(3));
        }
        let mut early = None;
        if !matches!(
            schedule,
            Schedule::Deferred | Schedule::ResumeLate | Schedule::ResumeAtDeadline
        ) {
            early = if signal && schedule == Schedule::JointCommit {
                recovery::drive_read_index(attempt.as_mut(), &mut cluster, &mut messages, leader)
                    .await;
                Some((attempt.as_mut().await, (Instant::now() - t0).as_millis()))
            } else {
                tokio::select! {
                    biased;
                    result=&mut attempt=>Some((result,(Instant::now()-t0).as_millis())),
                    ()=std::future::ready(())=>None,
                }
            };
            assert_eq!(early.is_some(), signal);
        }
        tokio::time::advance(Duration::from_millis(1)).await;
        if matches!(schedule, Schedule::Deferred | Schedule::StartThenPoll) {
            start_wave(&mut cluster, &fixture.owner, unrelated);
        }
        if matches!(schedule, Schedule::ResumeLate | Schedule::ResumeAtDeadline) {
            let extra = u64::from(schedule == Schedule::ResumeLate);
            tokio::time::advance(deadline - Instant::now() + Duration::from_millis(extra)).await;
        }
        let ((reply, reused), decision) = match early {
            Some(measured) => measured,
            None => {
                if matches!(
                    schedule,
                    Schedule::StartThenPoll | Schedule::JointCommit | Schedule::Deferred
                ) {
                    recovery::drive_read_index(
                        attempt.as_mut(),
                        &mut cluster,
                        &mut messages,
                        leader,
                    )
                    .await;
                }
                let result = attempt.await;
                (result, (Instant::now() - t0).as_millis())
            }
        };
        assert!(!reused);
        let success = matches!(
            schedule,
            Schedule::PollThenStart
                | Schedule::DropReply
                | Schedule::StartThenPoll
                | Schedule::JointCommit
                | Schedule::Deferred
        );
        if success {
            assert_eq!(reply, Ok((ClientResponse::Stored, Some(prefix.into()))));
            if schedule == Schedule::DropReply {
                let (send, receive) = oneshot::channel();
                drop(receive);
                assert!(send.send(reply.clone()).is_err());
            }
        } else {
            assert_eq!(reply, Err(ambiguous()));
        }
        if matches!(schedule, Schedule::ResumeLate | Schedule::ResumeAtDeadline) {
            assert_eq!(
                decision,
                (deadline - t0).as_millis() + u128::from(schedule == Schedule::ResumeLate)
            );
        } else {
            assert_eq!(
                decision,
                if !signal {
                    5
                } else if schedule == Schedule::Deferred {
                    2
                } else {
                    1
                }
            );
        }
        if matches!(schedule, Schedule::PollThenStart | Schedule::DropReply) {
            let start_at = t0 + Duration::from_millis(6);
            tokio::time::advance(start_at - Instant::now()).await;
            assert_eq!(Instant::now(), start_at);
            start_wave(&mut cluster, &fixture.owner, unrelated);
        }
        let view = backend.raft.partition_snapshot().unwrap();
        assert_prefix_on_voters(
            &cluster,
            fixture.partition,
            view.applied_index,
            Some(prefix),
        );
        assert_eq!(install_counts(&fixture), (2, 2));
        check_history(&fixture, prefix);
        eprintln!("PLAN011 poll leader={leader} schedule={schedule:?} signal={signal} decision_ms={decision} stored={} commit={} apply={} get=2",reply.is_ok(),view.commit_index,view.applied_index);
        return;
    }
    tokio::time::advance(Duration::from_millis(1)).await;
    if schedule == Schedule::StartThenPoll {
        start_wave(&mut cluster, &fixture.owner, unrelated);
    }
    tokio::time::advance(Duration::from_millis(2)).await;
    // At 4 ms the writer is polled but its timer is not due.
    tokio::select! {
        biased;
        result = &mut attempt => panic!("PUT woke before 5 ms {result:?}"),
        () = std::future::ready(()) => {}
    }
    assert!(samples.try_recv().is_err());
    let at_or_after_deadline =
        matches!(schedule, Schedule::ResumeAtDeadline | Schedule::ResumeLate);
    if at_or_after_deadline {
        // Model a stalled executor. The certificate and timer are both ready
        // before the writer gets another chance to run.
        let extra = u64::from(schedule == Schedule::ResumeLate);
        tokio::time::advance(deadline - Instant::now() + Duration::from_millis(extra)).await;
    }
    if matches!(schedule, Schedule::StartThenPoll | Schedule::JointCommit) {
        recovery::drive_read_index(attempt.as_mut(), &mut cluster, &mut messages, leader).await;
    }
    let (reply, reused) = attempt.await;
    assert!(!reused);
    let (observed, observed_epoch, visible) = samples.try_recv().unwrap();
    assert_eq!(visible, Some(prefix));
    assert!(samples.try_recv().is_err());
    let elapsed = (observed - t0).as_millis();
    if at_or_after_deadline {
        assert_eq!(
            observed,
            deadline + Duration::from_millis(u64::from(schedule == Schedule::ResumeLate))
        );
    } else {
        assert_eq!(elapsed, 5);
        assert!(observed < deadline);
    }
    let stored = Ok((ClientResponse::Stored, Some(prefix.into())));
    if matches!(schedule, Schedule::StartThenPoll | Schedule::JointCommit) {
        assert_eq!(observed_epoch.value(), before.epoch.value() + 1);
        assert_eq!(reply, stored);
    } else {
        assert_eq!(observed_epoch, before.epoch);
        assert_eq!(
            reply,
            if at_or_after_deadline {
                Err(ambiguous())
            } else {
                stored
            }
        );
        if schedule == Schedule::DropReply {
            let (send, receive) = oneshot::channel();
            drop(receive);
            assert!(send.send(reply.clone()).is_err());
        }
        start_wave(&mut cluster, &fixture.owner, unrelated);
    }
    assert_prefix_on_voters(&cluster, fixture.partition, index + 1, Some(prefix));
    assert_eq!(install_counts(&fixture), (2, 2));
    check_history(&fixture, prefix);
    eprintln!("PLAN010 poll leader={leader} schedule={schedule:?} first=1 applied_ms=1 get=2 sample_ms={elapsed} epoch_changed={} late={} stored={}",observed_epoch!=before.epoch,observed>deadline,reply.is_ok());
}

#[tokio::test(start_paused = true)]
async fn plan010_poll_order_changes_anonymous_put_reply_on_both_roles() {
    for leader in [true, false] {
        for schedule in [
            Schedule::PollThenStart,
            Schedule::StartThenPoll,
            Schedule::JointCommit,
            Schedule::DropReply,
            Schedule::ExpireWaiting,
            Schedule::ResumeAtDeadline,
            Schedule::ResumeLate,
        ] {
            check_poll(leader, schedule, None).await;
        }
    }
}

fn check_history(f: &Fixture, prefix: PartitionValuePrefix) {
    let values: &[&[u8]] = &[b"seed", b"two"];
    assert_eq!(
        f.owner.assert_put_history(prefix, values),
        f.transport.replicas[0].assert_put_history(prefix, values)
    );
}

#[tokio::test(start_paused = true)]
async fn plan011_paired_waits_on_both_roles() {
    for leader in [true, false] {
        for schedule in [
            Schedule::PollThenStart,
            Schedule::StartThenPoll,
            Schedule::JointCommit,
            Schedule::Deferred,
            Schedule::DropReply,
            Schedule::ExpireWaiting,
            Schedule::ResumeLate,
            Schedule::MissingBackup,
            Schedule::ResumeAtDeadline,
            Schedule::Transfer,
        ] {
            for signal in [false, true] {
                check_poll(leader, schedule, Some(signal)).await;
            }
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan011_expiry_before_install_preserves_seed() {
    let mut group = Group::new().await;
    let seed = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("seed", put(b"seed")),
    )
    .await;
    let Group {
        backend,
        fixture,
        mut cluster,
        mut messages,
        ..
    } = group;
    let request = ClientRequestEnvelope::new("expired", put(b"two"));
    let deadline = Instant::now() + Duration::from_millis(20);
    let seen = Arc::new(std::sync::OnceLock::new());
    let attempt = CAPTURE_PUT_DEADLINE.scope(
        seen.clone(),
        backend.write_at_proven(
            "tenant",
            &request,
            MAX_VALUE_BYTES,
            deadline,
            Some(seed.epoch),
        ),
    );
    tokio::pin!(attempt);
    let initial =
        recovery::drive_read_index(attempt.as_mut(), &mut cluster, &mut messages, false).await;
    tokio::time::advance(deadline - Instant::now()).await;
    assert_eq!(attempt.await, Err(before_apply()));
    assert_eq!(seen.get(), Some(&deadline));
    let ctx = backup::read_visible(&backend, &mut cluster, &mut messages, seed, b"seed").await;
    assert_ne!(ctx, initial);
    assert_eq!(install_counts(&fixture), (1, 1));
    assert_eq!(last_mutation(&fixture).certificate(), seed);
    assert_eq!(
        fixture.owner.assert_put_history(seed, &[b"seed"]),
        fixture.transport.replicas[0].assert_put_history(seed, &[b"seed"])
    );
    eprintln!("PLAN011 preinstall deadline=true installs=1,1 get=1");
}

#[tokio::test(start_paused = true)]
async fn plan010_completed_get_precedes_fresh_identical_anonymous_put() {
    let mut group = Group::new().await;
    let seed = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("seed", put(b"seed")),
    )
    .await;
    let (prefix, epoch) = certify_earlier_put(&mut group, Some(seed), true).await;
    assert_eq!(prefix.version, 2);
    backup::read_visible(
        &group.backend,
        &mut group.cluster,
        &mut group.messages,
        prefix,
        b"first",
    )
    .await;
    let next = certify_new_put(
        &mut group,
        &ClientRequestEnvelope::new("after-get", put(b"first")),
    )
    .await;
    assert_eq!(
        (next.epoch, next.version, next.previous),
        (epoch, 3, prefix.digest)
    );
    assert_images(&group.fixture, next, 0);
    eprintln!("PLAN010 ordering completed_get=2 fresh_put=3");
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum ReadCase {
    Epoch,
    Transfer,
    Timeout,
    Cancel,
}

#[tokio::test(start_paused = true)]
async fn plan010_bind_initial_put_to_actual_read_index_removal() {
    use crate::imap_owner_read::CAPTURE_INITIAL;
    use hydracache_cluster_raft::{
        ReadIndexAuthorityChanges, ReadIndexCallerOutcome as Caller,
        ReadIndexRetirementReason as Reason,
    };

    for case in [
        ReadCase::Epoch,
        ReadCase::Transfer,
        ReadCase::Timeout,
        ReadCase::Cancel,
    ] {
        let mut group = Group::new().await;
        let seed = certify_new_put(
            &mut group,
            &ClientRequestEnvelope::new("seed", put(b"seed")),
        )
        .await;
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = group;
        let initial_images = || {
            [&fixture.owner, &fixture.transport.replicas[0]]
                .map(|r| serde_json::to_value(r.journal.load(fixture.partition).unwrap()).unwrap())
        };
        let before = initial_images();
        let request = ClientRequestEnvelope::new(format!("put-{case:?}"), put(b"two"));
        let capture = Arc::new(std::sync::OnceLock::new());
        let deadline = Instant::now() + Duration::from_millis(100);
        let mut attempt = Box::pin(CAPTURE_INITIAL.scope(
            capture.clone(),
            backend.write_at_proven(
                "tenant",
                &request,
                MAX_VALUE_BYTES,
                deadline,
                Some(seed.epoch),
            ),
        ));
        let wire = tokio::select! {
            result=&mut attempt=>panic!("completed before initial ReadIndex {result:?}"),
            message=messages.recv()=>message.unwrap(),
        };
        let observed = capture.get().unwrap();
        let issue = observed.snapshot();
        assert_eq!(read_context(&wire, false), issue.context);
        assert_eq!(issue.issued.epoch, seed.epoch);
        assert_eq!(issue.caller, Caller::Pending);
        assert!(issue.retired.is_none());

        // Complete an independent read first on the same runtime. It must not
        // fill the PUT's one-shot diagnostic or release that reservation.
        let other = Arc::new(std::sync::OnceLock::new());
        let get = CAPTURE_INITIAL
            .scope(
                other.clone(),
                backup::read_visible(&backend, &mut cluster, &mut messages, seed, b"seed"),
            )
            .await;
        let read = other.get().unwrap().snapshot();
        assert_eq!(read.context.as_slice(), get);
        assert_ne!(issue.context, read.context);
        assert_eq!(read.caller, Caller::Completed);
        assert_eq!(
            read.retired.unwrap().reason,
            Reason::Applied { delivered: true }
        );
        assert_eq!(observed.snapshot(), issue);
        match case {
            ReadCase::Epoch => start_wave(&mut cluster, &fixture.owner, unrelated),
            ReadCase::Transfer => {
                cluster.request_leadership_transfer(1, 2).unwrap();
                cluster.tick_node(2);
                assert_eq!(cluster.leader_id(), Some(2));
            }
            ReadCase::Timeout | ReadCase::Cancel => {}
        }
        let reply = match case {
            ReadCase::Cancel => {
                drop(attempt);
                None
            }
            _ => Some(attempt.await.unwrap_err()),
        };
        let end = observed.snapshot();
        assert_eq!(end.context, issue.context);
        let retired = end.retired.unwrap();
        assert_eq!(retired.read_state_index, None);
        match case {
            ReadCase::Epoch | ReadCase::Transfer => {
                assert_eq!(reply, Some(unavailable()));
                assert_eq!(end.caller, Caller::ChannelClosed);
                assert_eq!(retired.reason, Reason::AuthorityChanged);
                if case == ReadCase::Epoch {
                    assert_eq!(
                        retired.changes,
                        ReadIndexAuthorityChanges {
                            epoch: true,
                            ..Default::default()
                        }
                    );
                    assert_eq!(
                        retired.authority.epoch.value(),
                        issue.issued.epoch.value() + 1
                    );
                } else {
                    assert!(!retired.changes.epoch);
                    assert!(
                        retired.changes.term
                            || retired.changes.leader_lost
                            || retired.changes.leader_changed
                    );
                }
            }
            ReadCase::Timeout | ReadCase::Cancel => {
                assert_eq!(retired.reason, Reason::CallerDropped);
                assert_eq!(retired.changes, ReadIndexAuthorityChanges::default());
                if case == ReadCase::Timeout {
                    assert_eq!(end.caller, Caller::TimedOut);
                    assert_eq!(reply.unwrap().code, ClientErrorCode::DeadlineExceeded);
                } else {
                    assert_eq!(end.caller, Caller::Dropped);
                    assert!(reply.is_none());
                }
            }
        }
        assert_eq!(Instant::now() >= deadline, case == ReadCase::Timeout);
        cluster.drain_until_idle([wire]);
        assert_eq!(observed.snapshot(), end);
        assert_eq!(other.get().unwrap().snapshot(), read);
        assert!(messages.try_recv().is_err());
        assert_eq!(install_counts(&fixture), (1, 1));
        assert_eq!(initial_images(), before);
        eprintln!("PLAN010 request={} issue={:?} concurrent_get={:?} retirement={retired:?} caller={:?} installs=0",request.request_id,issue,read.context,end.caller);
    }
}
