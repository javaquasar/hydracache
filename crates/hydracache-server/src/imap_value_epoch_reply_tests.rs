use super::*;
use hydracache::ClusterGeneration;
use tokio::sync::oneshot;
use tokio::task::JoinHandle;

use crate::config::DistributedHc2Config;
use crate::imap_hc2_route::{BatchState, OwnerCall, RoutedValueBackend};

#[cfg(feature = "od7-read-trace")]
#[path = "imap_put_probe_tests.rs"]
pub(in crate::imap_value_plane) mod probe;

#[path = "imap_put_route_fixture.rs"]
mod route_fixture;

#[path = "imap_put_confirmation_tests.rs"]
pub(super) mod put_confirmation;

#[path = "imap_put_replay_tests.rs"]
mod put_replay;

#[path = "imap_put_cutover_tests.rs"]
mod put_cutover;

#[path = "imap_put_route_tests.rs"]
mod route_tests;

struct CheckpointWaiter {
    proposed: oneshot::Sender<PartitionValuePrefix>,
    resume: oneshot::Receiver<()>,
}

#[derive(Default)]
pub(in crate::imap_value_plane) struct ReplyCheckpoint(Mutex<Option<CheckpointWaiter>>);

impl ValueReplica {
    pub(crate) fn assert_put_history(
        &self,
        prefix: PartitionValuePrefix,
        expected: &[&[u8]],
    ) -> [u8; 32] {
        assert_eq!(prefix.version as usize, expected.len());
        let (digest, rows, retained) = self
            .journal
            .audit_image(prefix, |key| {
                self.scope.admits_storage_key(key, prefix.partition)
            })
            .unwrap();
        assert_eq!((rows, retained), (1, 0));
        let mut key = None;
        for (i, &value) in expected.iter().enumerate() {
            let version = (i + 1) as u64;
            let event = self
                .journal
                .certified_event(prefix.partition, version, prefix, true)
                .unwrap()
                .flatten()
                .unwrap();
            assert_eq!(event.version, version);
            assert!(!event.removed);
            assert_eq!(event.value.as_deref(), Some(value));
            assert_eq!(&event.key, key.get_or_insert_with(|| event.key.clone()));
        }
        digest
    }

    pub(crate) fn pause_put_reply(
        &self,
    ) -> (oneshot::Receiver<PartitionValuePrefix>, oneshot::Sender<()>) {
        self.reply_checkpoint.pause()
    }
}

impl ReplyCheckpoint {
    fn pause(&self) -> (oneshot::Receiver<PartitionValuePrefix>, oneshot::Sender<()>) {
        let (proposed, observed) = oneshot::channel();
        let (release, resume) = oneshot::channel();
        assert!(self
            .0
            .lock()
            .unwrap()
            .replace(CheckpointWaiter { proposed, resume })
            .is_none());
        (observed, release)
    }

    pub(in crate::imap_value_plane) async fn after_proposal(&self, prefix: PartitionValuePrefix) {
        let waiter = self.0.lock().unwrap().take();
        if let Some(waiter) = waiter {
            waiter.proposed.send(prefix).unwrap();
            let _ = waiter.resume.await;
        }
    }
}

async fn proposed_prefix(
    proposed: oneshot::Receiver<PartitionValuePrefix>,
) -> PartitionValuePrefix {
    tokio::time::timeout(WRITE_WAIT, proposed)
        .await
        .expect("the write must reach the post-proposal checkpoint")
        .unwrap()
}

async fn wait_for_durable_backup(fixture: &Fixture) {
    tokio::time::timeout(WRITE_WAIT, fixture.transport.entered.acquire())
        .await
        .expect("the backup must reach its acknowledgement checkpoint")
        .unwrap()
        .forget();
}

fn put(value: &[u8]) -> ClientRequest {
    let (ns, key) = parts();
    ClientRequest::Put {
        ns,
        key,
        value: value.to_vec(),
        ttl_ms: None,
        dimensions: Vec::new(),
    }
}

#[tokio::test(start_paused = true)]
async fn plan019_deadline_ready_prefix() {
    check_ready_prefix_deadline(false).await;
}

#[tokio::test(start_paused = true)]
async fn plan019_deadline_forwarded() {
    check_ready_prefix_deadline(true).await;
}

fn deadline_profile() -> DistributedHc2Config {
    DistributedHc2Config {
        tenant: "tenant".into(),
        client_cert_sha256: "a".repeat(64),
        value_plane: Default::default(),
        chrony: None,
    }
}

async fn check_ready_prefix_deadline(forwarded: bool) {
    let mut replies = Vec::new();
    for offset_ms in [-1, 0, 1] {
        let fixture = Fixture::new(1).await;
        assert_eq!(
            fixture.command(put(b"seed"), None).await,
            Ok(ClientResponse::Stored)
        );
        let seed = snapshot(&fixture).value_prefixes[&fixture.partition];
        let profile = deadline_profile();
        let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
        let routed = Arc::new(RoutedValueBackend::new(
            fixture.backend.clone(),
            profile,
            1024,
        ));
        let (mut proposed, release) = fixture.owner.reply_checkpoint.pause();
        let start = Instant::now();
        let budget = if forwarded {
            WRITE_WAIT
        } else {
            Duration::from_millis(20)
        };
        let deadline = start + budget;
        let envelope = ClientRequestEnvelope::new("deadline", put(b"two"));
        let backup = &fixture.transport.replicas[0];
        let attempt = async {
            if forwarded {
                // Force the receiver's 2 s cap to select the monotonic deadline.
                let call: OwnerCall = serde_json::from_value(serde_json::json!({
                    "version": 1,
                    "epoch": seed.epoch,
                    "target": fixture.owner.local,
                    "source": backup.local,
                    "partition": fixture.partition,
                    "principal": identity.client_id(),
                    "tenant": identity.tenant(),
                    "expires_at_ms": u64::MAX,
                    "envelope": envelope,
                }))
                .unwrap();
                routed
                    .receive(backup.local.node.as_str(), seed.epoch.value(), call)
                    .await
                    .outcome
            } else {
                let dispatcher =
                    ClientSurfaceDispatcher::from_backend(Default::default(), routed).unwrap();
                dispatcher
                    .dispatch_verified_request_with_deadline(&identity, envelope, Some(deadline))
                    .await
                    .result
            }
        };
        tokio::pin!(attempt);
        let prefix = tokio::select! {
            result = &mut attempt => panic!("completed before the proposal checkpoint: {result:?}"),
            result = &mut proposed => result.unwrap(),
        };
        let applied = snapshot(&fixture);
        assert_eq!(Instant::now(), start);
        assert_eq!(applied.epoch, seed.epoch);
        assert_eq!(applied.value_prefixes[&fixture.partition], prefix);
        assert_eq!((prefix.version, prefix.previous), (2, seed.digest));

        // Leave the entire future unpolled while the clock advances, then make
        // its post-proposal continuation ready before polling it again.
        let resume_ms = (budget.as_millis() as u64)
            .checked_add_signed(offset_ms)
            .unwrap();
        let elapsed = Duration::from_millis(resume_ms);
        tokio::time::advance(elapsed).await;
        release.send(()).unwrap();
        let reply = attempt.await;
        assert_eq!(Instant::now() - start, elapsed);

        assert_eq!(
            fixture.get().await,
            Ok(ClientResponse::Value {
                value: Some(b"two".to_vec())
            })
        );
        assert_eq!(
            snapshot(&fixture).value_prefixes[&fixture.partition],
            prefix
        );
        let counts = (fixture.owner.owner_applies(), backup.replica_applies());
        assert_eq!(counts, (2, 2));
        let history: &[&[u8]] = &[b"seed", b"two"];
        let owner_image = fixture.owner.assert_put_history(prefix, history);
        let backup_image = backup.assert_put_history(prefix, history);
        assert_eq!(owner_image, backup_image);
        eprintln!(
            "PLAN019 forwarded={forwarded} deadline={deadline:?} offset_ms={offset_ms} ready=true \
             reply={reply:?} commit={} applied={} get=2 installs={counts:?} events=[1, 2] \
             certificate={prefix:?} owner_image={owner_image:02x?} backup_image={backup_image:02x?}",
            applied.commit_index, applied.applied_index,
        );
        replies.push(reply);
    }
    assert_eq!(
        replies,
        [
            Ok(ClientResponse::Stored),
            Err(ambiguous()),
            Err(ambiguous())
        ]
    );
}

#[tokio::test(start_paused = true)]
async fn plan019_excluded_batch_put() {
    // This test records the known late-confirmation limitation of batch PUTs.
    let fixture = Fixture::new(1).await;
    let profile = deadline_profile();
    let principal = profile.principal();
    let routed = RoutedValueBackend::new(fixture.backend.clone(), profile, 1024);
    let (batches, unassigned) = routed
        .group_batch(
            &principal,
            "tenant",
            u64::MAX,
            vec![ClientRequestEnvelope::new("batch-deadline", put(b"one"))],
        )
        .unwrap();
    assert!(unassigned.is_empty());
    let [batch]: [_; 1] = batches.try_into().unwrap();
    assert_eq!(batch.target, fixture.owner.local);
    let (mut proposed, release) = fixture.owner.reply_checkpoint.pause();
    let start = Instant::now();
    let attempt = routed.call_batch(&batch);
    tokio::pin!(attempt);
    let prefix = tokio::select! {
        result = &mut attempt => panic!("completed before the proposal checkpoint: {result:?}"),
        result = &mut proposed => result.unwrap(),
    };
    assert_eq!(
        snapshot(&fixture).value_prefixes[&fixture.partition],
        prefix
    );
    assert_eq!(Instant::now(), start);

    let elapsed = WRITE_WAIT + Duration::from_millis(1);
    tokio::time::advance(elapsed).await;
    release.send(()).unwrap();
    let [result]: [_; 1] = attempt.await.try_into().unwrap();
    assert_eq!(Instant::now() - start, elapsed);
    assert_eq!(result.outcome, Ok(ClientResponse::Stored));
    assert_eq!(result.applied, Some(prefix.into()));
    // Keep this compatibility assertion until batch PUTs enforce the deadline.
    assert!(matches!(result.state, BatchState::Confirmed));
    assert_eq!(
        fixture.get().await,
        Ok(ClientResponse::Value {
            value: Some(b"one".to_vec())
        })
    );
    let backup = &fixture.transport.replicas[0];
    assert_eq!(
        (fixture.owner.owner_applies(), backup.replica_applies()),
        (1, 1)
    );
    assert_eq!(
        fixture.owner.assert_put_history(prefix, &[b"one"]),
        backup.assert_put_history(prefix, &[b"one"])
    );
    eprintln!(
        "PLAN019 bulk deadline_ms={} offset_ms=1 ready=true state=Confirmed get=1 installs=(1, 1)",
        WRITE_WAIT.as_millis()
    );
}

#[tokio::test(start_paused = true)]
async fn plan019_excluded_point_writes_keep_ready_replies() {
    for kind in ["ttl", "cas", "conditional", "opaque", "scoped"] {
        let fixture = Fixture::new(1).await;
        assert_eq!(
            fixture.command(put(b"seed"), None).await,
            Ok(ClientResponse::Stored)
        );
        let before = snapshot(&fixture);
        let (ns, key) = parts();
        let (request, id, expected) = match kind {
            "ttl" => {
                fixture.time(100, 2);
                (
                    ClientRequest::Put {
                        ns,
                        key,
                        value: b"two".to_vec(),
                        ttl_ms: Some(50),
                        dimensions: Vec::new(),
                    },
                    None,
                    ClientResponse::Stored,
                )
            }
            "cas" => (
                ClientRequest::CompareAndSet {
                    ns,
                    key,
                    expected: CasExpectation::Exact(b"seed".to_vec()),
                    new_value: b"two".to_vec(),
                    level: LockConsistency::Quorum,
                },
                None,
                ClientResponse::CasApplied { new_version: 2 },
            ),
            "conditional" => (
                ClientRequest::ConditionalPut {
                    ns,
                    key,
                    value: b"two".to_vec(),
                    ttl_ms: None,
                    condition: ConditionalPutCondition::IfPresentValue(b"seed".to_vec()),
                },
                None,
                ClientResponse::ConditionalStored { stored: true },
            ),
            "opaque" => (
                put(b"two"),
                Some("opaque".to_owned()),
                ClientResponse::Stored,
            ),
            "scoped" => (
                put(b"two"),
                Some(scoped_id(before.epoch)),
                ClientResponse::Stored,
            ),
            _ => unreachable!(),
        };
        let retained = usize::from(id.is_some());
        let mut envelope = ClientRequestEnvelope::new("excluded-deadline", request);
        if let Some(id) = id {
            envelope = envelope.with_idempotency_key(id);
        }
        let (mut proposed, release) = fixture.owner.reply_checkpoint.pause();
        let start = Instant::now();
        let budget = Duration::from_millis(20);
        let attempt = fixture.backend.write_at_proven(
            "tenant",
            &envelope,
            MAX_VALUE_BYTES,
            start + budget,
            Some(before.epoch),
        );
        tokio::pin!(attempt);
        let prefix = tokio::select! {
            result = &mut attempt => panic!("{kind} completed before the proposal checkpoint: {result:?}"),
            result = &mut proposed => result.unwrap(),
        };
        assert_eq!(
            snapshot(&fixture).value_prefixes[&fixture.partition],
            prefix
        );
        assert_eq!(Instant::now(), start);
        let elapsed = budget + Duration::from_millis(1);
        tokio::time::advance(elapsed).await;
        release.send(()).unwrap();
        assert_eq!(attempt.await, Ok((expected, Some(prefix.into()))), "{kind}");
        assert_eq!(Instant::now() - start, elapsed);
        assert_eq!(
            fixture.get().await,
            Ok(ClientResponse::Value {
                value: Some(b"two".to_vec())
            })
        );
        assert_eq!(fixture.owner.owner_applies(), 2);
        assert_eq!(fixture.transport.replicas[0].replica_applies(), 2);
        assert_images(&fixture, prefix, retained);
        eprintln!("PLAN019 excluded={kind} deadline_ms=20 offset_ms=1 ready=true applied=true get=2 installs=(2, 2)");
    }
}

fn scoped_id(epoch: ClusterEpoch) -> String {
    format!("w10e:{}:attempt", epoch.value())
}

fn start_put(fixture: &Arc<Fixture>, id: Option<&str>) -> JoinHandle<ClientBackendOutcome> {
    let fixture = fixture.clone();
    let id = id.map(str::to_owned);
    tokio::spawn(async move { fixture.command(put(b"first"), id.as_deref()).await })
}

fn snapshot(fixture: &Fixture) -> RaftPartitionSnapshot {
    let snapshot = fixture.backend.raft.partition_snapshot().unwrap();
    assert_eq!(snapshot.applied_index, snapshot.commit_index);
    snapshot
}

fn durable_attempt(fixture: &Fixture, id: Option<&str>) -> PartitionValuePrefix {
    let sent = fixture.transport.last.lock().unwrap();
    let sent = sent.as_ref().unwrap();
    let mutation = &sent.mutation;
    let peer = &fixture.transport.replicas[0];
    assert_eq!(sent.target, peer.local);
    assert_eq!(mutation.owner, fixture.owner.local);
    assert_eq!(mutation.identity.as_deref(), id);
    assert_eq!(
        mutation.decision.as_ref().unwrap().request,
        hash(put(b"first"))
    );
    assert_eq!(fixture.owner.owner_applies(), 1);
    assert_eq!(peer.replica_applies(), 1);
    assert!(fixture.owner.journal.has_pending(mutation).unwrap());
    assert!(peer.journal.has_pending(mutation).unwrap());
    mutation.certificate()
}

fn assert_images(fixture: &Fixture, prefix: PartitionValuePrefix, retained: usize) {
    let audit = |replica: &ValueReplica| {
        replica
            .journal
            .audit_image(prefix, |key| {
                replica.scope.admits_storage_key(key, prefix.partition)
            })
            .unwrap()
    };
    let owner = audit(&fixture.owner);
    assert_eq!((owner.1, owner.2), (1, retained));
    assert_eq!(audit(&fixture.transport.replicas[0]), owner);
}

async fn rejoin(fixture: &Fixture, member: &PartitionMember) -> PartitionMember {
    let next = ClusterGeneration::new(member.generation.value() + 1);
    let joined = fixture
        .backend
        .raft
        .join_member(ClusterCandidate::member(member.node.clone()).generation(next))
        .await
        .unwrap();
    assert_eq!(joined.generation, next);
    PartitionMember {
        node: joined.node_id,
        generation: joined.generation,
    }
}

async fn promote_backup(fixture: &Fixture, required: Option<PartitionValuePrefix>) -> Fixture {
    let new_owner = &fixture.transport.replicas[0];
    let plan = new_owner
        .promote(
            &fixture.backend.raft,
            &fixture.backend.raft_transport,
            fixture.partition,
            vec![fixture.owner.local.clone()],
        )
        .await
        .unwrap();
    assert_eq!(plan.required, required);
    assert_eq!(plan.old_owner, fixture.owner.local);
    assert_eq!(plan.new_owner, new_owner.local);
    let active = snapshot(fixture);
    assert_eq!(active.epoch, plan.new_epoch);
    assert_eq!(active.value_promotions[&fixture.partition], plan);
    Fixture::assemble(
        fixture.backend.raft.clone(),
        new_owner.clone(),
        vec![fixture.owner.clone()],
        fixture.partition,
        fixture.clock.clone(),
    )
}

async fn assert_replay(fixture: &Fixture, id: &str, prefix: PartitionValuePrefix) {
    let current = snapshot(fixture);
    let owner_applies = fixture.owner.owner_applies();
    let backup_applies = fixture.transport.replicas[0].replica_applies();
    let request = ClientRequestEnvelope::new("replay", put(b"first")).with_idempotency_key(id);
    assert_eq!(
        fixture
            .backend
            .write_at_proven(
                "tenant",
                &request,
                MAX_VALUE_BYTES,
                Instant::now() + WRITE_WAIT,
                Some(current.epoch),
            )
            .await,
        Ok((ClientResponse::Stored, Some(prefix.into())))
    );
    assert_eq!(
        fixture.command(put(b"different"), Some(id)).await,
        Err(identity_conflict())
    );
    assert_eq!(snapshot(fixture).value_prefixes, current.value_prefixes);
    assert_eq!(fixture.owner.owner_applies(), owner_applies);
    assert_eq!(
        fixture.transport.replicas[0].replica_applies(),
        backup_applies
    );
}

#[tokio::test(start_paused = true)]
async fn plan005_put_exact_prefix_with_same_placement_is_fenced_only_after_epoch_change() {
    for advance_epoch in [false, true] {
        let fixture = Arc::new(Fixture::new(1).await);
        let id = scoped_id(snapshot(&fixture).epoch);
        let (proposed, release) = fixture.owner.reply_checkpoint.pause();
        let original = start_put(&fixture, Some(&id));
        let prefix = proposed_prefix(proposed).await;
        assert_eq!(prefix, durable_attempt(&fixture, Some(&id)));
        let before = snapshot(&fixture);
        assert_eq!(before.epoch, prefix.epoch);
        assert_eq!(before.value_prefixes[&fixture.partition], prefix);
        let roles = fixture.owner.placement(&before, fixture.partition).unwrap();

        if advance_epoch {
            let spare = before
                .members
                .iter()
                .find(|member| {
                    member.node_id != roles.primary.node
                        && roles.backups.iter().all(|role| member.node_id != role.node)
                })
                .unwrap();
            rejoin(
                &fixture,
                &PartitionMember {
                    node: spare.node_id.clone(),
                    generation: spare.generation,
                },
            )
            .await;
        }
        let after = snapshot(&fixture);
        assert_eq!(after.epoch > before.epoch, advance_epoch);
        assert_eq!(after.value_prefixes, before.value_prefixes);
        let current_roles = fixture.owner.placement(&after, fixture.partition).unwrap();
        assert_eq!(current_roles.primary, roles.primary);
        assert_eq!(current_roles.backups, roles.backups);
        assert!(std::iter::once(&roles.primary)
            .chain(&roles.backups)
            .all(|role| admitted(&after, role)));
        assert_images(&fixture, prefix, 1);

        release.send(()).unwrap();
        let expected = if advance_epoch {
            Err(ambiguous())
        } else {
            Ok(ClientResponse::Stored)
        };
        assert_eq!(original.await.unwrap(), expected);
        assert_replay(&fixture, &id, prefix).await;
        assert_eq!(
            fixture.get().await.unwrap(),
            ClientResponse::Value {
                value: Some(b"first".to_vec())
            }
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan005_put_exact_prefix_across_promotion_returns_ambiguous_then_replays() {
    let fixture = Arc::new(Fixture::new(1).await);
    let id = scoped_id(snapshot(&fixture).epoch);
    let (proposed, release) = fixture.owner.reply_checkpoint.pause();
    let original = start_put(&fixture, Some(&id));
    let prefix = proposed_prefix(proposed).await;
    assert_eq!(prefix, durable_attempt(&fixture, Some(&id)));
    assert_eq!(
        snapshot(&fixture).value_prefixes[&fixture.partition],
        prefix
    );
    assert_images(&fixture, prefix, 1);

    let successor = promote_backup(&fixture, Some(prefix)).await;
    let after = snapshot(&successor);
    assert!(after.epoch > prefix.epoch);
    assert_eq!(after.value_prefixes[&fixture.partition], prefix);
    release.send(()).unwrap();
    assert_eq!(original.await.unwrap(), Err(ambiguous()));
    assert_eq!(
        fixture.command(put(b"first"), Some(&id)).await,
        Err(before_apply())
    );
    assert_replay(&successor, &id, prefix).await;
    assert_eq!(
        successor.get().await.unwrap(),
        ClientResponse::Value {
            value: Some(b"first".to_vec())
        }
    );
}

#[tokio::test(start_paused = true)]
async fn plan005_put_superseded_prefix_is_ambiguous_but_replays_original_proof() {
    let fixture = Arc::new(Fixture::new(1).await);
    let id = scoped_id(snapshot(&fixture).epoch);
    let (proposed, release) = fixture.owner.reply_checkpoint.pause();
    let original = start_put(&fixture, Some(&id));
    let first = proposed_prefix(proposed).await;
    assert_eq!(first, durable_attempt(&fixture, Some(&id)));
    assert_eq!(snapshot(&fixture).value_prefixes[&fixture.partition], first);

    let successor = promote_backup(&fixture, Some(first)).await;
    assert_eq!(
        successor.command(put(b"second"), None).await.unwrap(),
        ClientResponse::Stored
    );
    let latest = snapshot(&successor).value_prefixes[&fixture.partition];
    assert_eq!(
        (latest.version, latest.previous),
        (first.version + 1, first.digest)
    );
    assert!(latest.epoch > first.epoch);
    assert_images(&successor, latest, 1);
    release.send(()).unwrap();
    assert_eq!(original.await.unwrap(), Err(ambiguous()));
    assert_replay(&successor, &id, first).await;
    assert_eq!(
        successor.get().await.unwrap(),
        ClientResponse::Value {
            value: Some(b"second".to_vec())
        }
    );
}

#[tokio::test(start_paused = true)]
async fn plan005_put_absent_prefix_with_stale_backup_generation_is_ambiguous() {
    let fixture = Arc::new(Fixture::new(1).await);
    let id = scoped_id(snapshot(&fixture).epoch);
    fixture.transport.hold_ack.store(true, Ordering::Release);
    let original = start_put(&fixture, Some(&id));
    wait_for_durable_backup(&fixture).await;
    let pending = durable_attempt(&fixture, Some(&id));
    assert_eq!(fixture.version(), 0);

    let backup = rejoin(&fixture, &fixture.transport.replicas[0].local).await;
    let current = snapshot(&fixture);
    assert!(current.epoch > pending.epoch);
    let placement = fixture
        .owner
        .placement(&current, fixture.partition)
        .unwrap();
    assert_eq!(placement.primary, fixture.owner.local);
    assert_eq!(placement.backups, [backup]);
    fixture.transport.release.add_permits(1);
    assert_eq!(original.await.unwrap(), Err(ambiguous()));
    assert_eq!(fixture.version(), 0);
    assert_eq!(durable_attempt(&fixture, Some(&id)), pending);
    assert_eq!(
        fixture.command(put(b"first"), Some(&id)).await,
        Err(write_error(false, OUTSIDE_IDENTITY_EPOCH))
    );
    assert_eq!(
        fixture.get().await.unwrap(),
        ClientResponse::Value { value: None }
    );
}

#[tokio::test(start_paused = true)]
async fn plan005_put_conflicting_certified_prefix_cannot_prove_the_original_request() {
    let fixture = Arc::new(Fixture::new(1).await);
    let id = scoped_id(snapshot(&fixture).epoch);
    fixture.transport.hold_ack.store(true, Ordering::Release);
    let original = start_put(&fixture, Some(&id));
    wait_for_durable_backup(&fixture).await;
    let pending = durable_attempt(&fixture, Some(&id));
    assert_eq!(fixture.version(), 0);

    let successor = promote_backup(&fixture, None).await;
    let replacement_id = scoped_id(snapshot(&successor).epoch);
    assert_eq!(
        successor
            .command(put(b"different"), Some(&replacement_id))
            .await,
        Ok(ClientResponse::Stored)
    );
    let actual = snapshot(&successor).value_prefixes[&fixture.partition];
    assert_eq!(
        (actual.version, actual.previous),
        (pending.version, pending.previous)
    );
    assert!(actual.epoch > pending.epoch);
    assert_ne!(actual.digest, pending.digest);
    assert_images(&successor, actual, 1);
    fixture.transport.release.add_permits(1);
    assert_eq!(original.await.unwrap(), Err(ambiguous()));
    assert_eq!(
        successor.command(put(b"first"), Some(&id)).await,
        Err(write_error(false, OUTSIDE_IDENTITY_EPOCH))
    );
    assert_eq!(
        snapshot(&successor).value_prefixes[&fixture.partition],
        actual
    );
    assert_eq!(
        successor.get().await.unwrap(),
        ClientResponse::Value {
            value: Some(b"different".to_vec())
        }
    );
}

#[tokio::test(start_paused = true)]
async fn plan005_put_anonymous_exact_prefix_is_ambiguous_without_replay_evidence() {
    let fixture = Arc::new(Fixture::new(1).await);
    let (proposed, release) = fixture.owner.reply_checkpoint.pause();
    let original = start_put(&fixture, None);
    let prefix = proposed_prefix(proposed).await;
    assert_eq!(prefix, durable_attempt(&fixture, None));
    assert_eq!(
        snapshot(&fixture).value_prefixes[&fixture.partition],
        prefix
    );

    let successor = promote_backup(&fixture, Some(prefix)).await;
    release.send(()).unwrap();
    assert_eq!(original.await.unwrap(), Err(ambiguous()));
    assert_eq!(
        snapshot(&successor).value_prefixes[&fixture.partition],
        prefix
    );
    assert_images(&successor, prefix, 0);
    // Explicitly resubmitting the payload is a new write. The ambiguous
    // result cannot authorize treating an anonymous retransmission as replay.
    assert_eq!(
        successor.command(put(b"first"), None).await,
        Ok(ClientResponse::Stored)
    );
    let repeated = snapshot(&successor).value_prefixes[&fixture.partition];
    assert_eq!(
        (repeated.version, repeated.previous),
        (prefix.version + 1, prefix.digest)
    );
    assert_images(&successor, repeated, 0);
}
