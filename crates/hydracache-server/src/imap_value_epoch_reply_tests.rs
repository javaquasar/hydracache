use super::*;
use hydracache::ClusterGeneration;
use tokio::sync::oneshot;
use tokio::task::JoinHandle;

#[cfg(feature = "od7-read-trace")]
#[path = "imap_put_probe_tests.rs"]
pub(in crate::imap_value_plane) mod probe;

#[cfg(feature = "od7-read-trace")]
#[path = "imap_put_route_tests.rs"]
mod route_tests;

struct CheckpointWaiter {
    proposed: oneshot::Sender<PartitionValuePrefix>,
    resume: oneshot::Receiver<()>,
}

#[derive(Default)]
pub(in crate::imap_value_plane) struct ReplyCheckpoint(Mutex<Option<CheckpointWaiter>>);

#[cfg(feature = "od7-read-trace")]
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
