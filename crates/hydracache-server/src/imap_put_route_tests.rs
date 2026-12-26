use std::future::{ready, Future};
use std::pin::Pin;

use hydracache::PrimaryRebalanceCommand;
use hydracache_cluster_raft::InMemoryRaftLogStore;
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter, RuntimeRaftCluster};
use tokio::sync::mpsc::{error::TryRecvError, UnboundedReceiver};

use super::probe::{start_wave, Group};
use super::*;
use crate::config::DistributedHc2Config;
use crate::imap_hc2_route::{OwnerCall, RoutedValueBackend, RECOMPUTE_LOCAL_PUT_ROUTE};

const BUDGET: Duration = Duration::from_millis(100);

#[tokio::test(start_paused = true)]
async fn plan008_direct_dispatch_rejects_an_unadmitted_principal_or_tenant_before_read_index() {
    for wrong_tenant in [false, true] {
        let Group {
            fixture,
            backend,
            mut messages,
            ..
        } = Group::new().await;
        let original = journal_images(&fixture);
        let mut entry = Entry::new(backend);
        let placement = entry.placement(fixture.partition);
        let principal = if wrong_tenant {
            entry.identity.client_id()
        } else {
            "other"
        };
        let tenant = if wrong_tenant {
            "other"
        } else {
            entry.identity.tenant()
        };
        entry.identity = ClientIdentity::new(principal, tenant).unwrap();
        let reply = entry
            .dispatch(
                Origin::Local,
                &placement,
                ClientRequestEnvelope::new("denied", put(b"first")),
                Instant::now() + BUDGET,
            )
            .await;
        assert_eq!(reply.unwrap_err().code, ClientErrorCode::Unauthorized);
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
        assert_untouched(&fixture, &original);
    }
}

#[tokio::test(start_paused = true)]
async fn plan008_recheck_access_and_raft_authority_before_the_first_install() {
    use crate::imap_hc2_route::ROUTE_PROFILE;
    for fault in [
        "principal_before_refresh",
        "principal_after_refresh",
        "tenant_after_refresh",
        "leader_after_refresh",
    ] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let original = journal_images(&fixture);
        let entry = Entry::new(backend);
        let placement = entry.placement(fixture.partition);
        let deadline = Instant::now() + BUDGET;
        let (replace, profile) = tokio::sync::watch::channel(entry.routed.clone());
        let revoke = || {
            let tenant = fault == "tenant_after_refresh";
            let changed = DistributedHc2Config {
                tenant: if tenant { "other" } else { "tenant" }.into(),
                client_cert_sha256: if tenant { "a" } else { "b" }.repeat(64),
                value_plane: Default::default(),
                chrony: None,
            };
            let replacement = Arc::new(RoutedValueBackend::new(entry.owner.clone(), changed, 1024));
            assert!(replacement
                .authorize(entry.identity.client_id(), entry.identity.tenant())
                .is_err());
            replace.send_replace(replacement);
        };
        let envelope = ClientRequestEnvelope::new("revoke", put(b"first"));
        let mut attempt = std::pin::pin!(ROUTE_PROFILE.scope(
            profile,
            entry.dispatch(Origin::Local, &placement, envelope, deadline)
        ));
        let initial = next_read_index(attempt.as_mut(), &mut messages).await;
        let late = hold_response(&mut cluster, initial);
        start_wave(&mut cluster, &fixture.owner, unrelated);
        tokio::time::advance(BUDGET / 2).await;
        if fault == "principal_before_refresh" {
            revoke();
            cluster.drain_until_idle([late]);
            assert_eq!(attempt.await, Err(crate::imap_owner_read::unavailable()));
        } else {
            let renewed = next_read_index(attempt.as_mut(), &mut messages).await;
            let fresh = hold_response(&mut cluster, renewed);
            assert_ne!(
                late.decode().unwrap().entries,
                fresh.decode().unwrap().entries
            );
            assert_held_lane(&fixture);
            assert_untouched(&fixture, &original);
            let expected = if fault == "leader_after_refresh" {
                let old = entry.owner.raft.snapshot().term;
                cluster.request_leadership_transfer(1, 3).unwrap();
                cluster.tick_node(3);
                assert_eq!(entry.owner.raft.leader_id(), Some(3));
                assert!(entry.owner.raft.snapshot().term > old);
                crate::imap_owner_read::unavailable()
            } else {
                revoke();
                before_apply()
            };
            cluster.drain_until_idle([late, fresh]);
            assert_eq!(attempt.await, Err(expected), "{fault}");
        }
        assert!(Instant::now() < deadline);
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
        assert_untouched(&fixture, &original);
        eprintln!("PLAN008 route fault={fault} installs=0 backup_calls=0 unchanged=true");
    }
}

#[derive(Clone, Copy, Debug)]
enum Origin {
    Unarmed,
    Local,
    Explicit,
    Forwarded,
}

struct Entry {
    owner: Arc<ValueBackend<InMemoryRaftLogStore>>,
    routed: Arc<RoutedValueBackend<InMemoryRaftLogStore>>,
    dispatcher: ClientSurfaceDispatcher,
    identity: ClientIdentity,
}

impl Entry {
    fn new(owner: ValueBackend<InMemoryRaftLogStore>) -> Self {
        let owner = Arc::new(owner);
        let profile = DistributedHc2Config {
            tenant: "tenant".into(),
            client_cert_sha256: "a".repeat(64),
            value_plane: Default::default(),
            chrony: None,
        };
        let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
        let routed = Arc::new(RoutedValueBackend::new(owner.clone(), profile, 1024));
        let dispatcher =
            ClientSurfaceDispatcher::from_backend(Default::default(), routed.clone()).unwrap();
        Self {
            owner,
            routed,
            dispatcher,
            identity,
        }
    }

    async fn dispatch(
        &self,
        origin: Origin,
        placement: &PartitionPlacement,
        envelope: ClientRequestEnvelope,
        deadline: Instant,
    ) -> ClientBackendOutcome {
        let request_id = envelope.request_id.clone();
        let invoke = async {
            match origin {
                Origin::Unarmed | Origin::Local => {
                    let reply = self
                        .dispatcher
                        .dispatch_verified_request_with_deadline(
                            &self.identity,
                            envelope,
                            Some(deadline),
                        )
                        .await;
                    assert_eq!(reply.request_id, request_id);
                    reply.result
                }
                Origin::Explicit => self
                    .owner
                    .write_at_proven(
                        self.identity.tenant(),
                        &envelope,
                        1024,
                        deadline,
                        Some(placement.epoch),
                    )
                    .await
                    .map(|(response, _)| response),
                Origin::Forwarded => {
                    let source = &placement.backups[0];
                    let call: OwnerCall = serde_json::from_value(serde_json::json!({
                        "version": 1,
                        "target": placement.primary,
                        "epoch": placement.epoch,
                        "source": source,
                        "partition": placement.partition,
                        "principal": self.identity.client_id(),
                        "tenant": self.identity.tenant(),
                        "expires_at_ms": crate::hc2::unix_time_ms() + 2_000,
                        "envelope": envelope,
                    }))
                    .unwrap();
                    self.routed
                        .receive(source.node.as_str(), placement.epoch.value(), call)
                        .await
                        .outcome
                }
            }
        };
        if matches!(origin, Origin::Unarmed) {
            invoke.await
        } else {
            RECOMPUTE_LOCAL_PUT_ROUTE.scope((), invoke).await
        }
    }

    fn placement(&self, partition: PartitionId) -> PartitionPlacement {
        let snapshot = self.owner.raft.partition_snapshot().unwrap();
        self.owner.replica.placement(&snapshot, partition).unwrap()
    }
}

async fn next_read_index(
    attempt: Pin<&mut impl Future<Output = ClientBackendOutcome>>,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
) -> RaftWireMessage {
    let message = tokio::select! {
        biased;
        result = attempt => panic!("completed before the expected ReadIndex request: {result:?}"),
        message = messages.recv() => message.unwrap(),
    };
    assert_eq!(
        message.decode().unwrap().get_msg_type(),
        MessageType::MsgReadIndex
    );
    message
}

fn hold_response(cluster: &mut RuntimeRaftCluster, message: RaftWireMessage) -> RaftWireMessage {
    let context = message.decode().unwrap().entries[0].data.clone();
    cluster.filters().add_filter(
        RaftPacketFilter::new()
            .from(message.to)
            .to(message.from)
            .message_type(MessageType::MsgReadIndexResp)
            .action(RaftFilterAction::Hold),
    );
    cluster.drain_until_idle([message]);
    cluster.filters().recover();
    let [response]: [RaftWireMessage; 1] = cluster.filters().release_held().try_into().unwrap();
    assert_eq!(response.decode().unwrap().entries[0].data, context);
    response
}

type JournalImage = Vec<(Vec<u8>, Vec<u8>)>;

fn journal_images(fixture: &Fixture) -> [JournalImage; 2] {
    [&fixture.owner, &fixture.transport.replicas[0]].map(|r| r.journal.plan007_image())
}

fn assert_untouched(fixture: &Fixture, original: &[JournalImage; 2]) {
    assert_eq!(original[0], original[1]);
    assert_eq!(&journal_images(fixture), original);
    assert_eq!(fixture.owner.owner_applies(), 0);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 0);
    assert!(fixture.transport.last.lock().unwrap().is_none());
    assert_eq!(fixture.version(), 0);
}

fn assert_held_lane(fixture: &Fixture) {
    let lane = fixture.owner.lane(fixture.partition).unwrap();
    assert!(lane.writer.try_acquire().is_err());
}

#[tokio::test(start_paused = true)]
async fn plan007_direct_put_recomputes_before_install_and_uses_only_the_fresh_proof() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let images = journal_images(&fixture);
    let entry = Entry::new(backend);
    let original = entry.placement(fixture.partition);
    let deadline = Instant::now() + BUDGET;
    let envelope = ClientRequestEnvelope::new("direct-put", put(b"first"));
    let mut attempt = std::pin::pin!(entry.dispatch(Origin::Local, &original, envelope, deadline));

    let initial = next_read_index(attempt.as_mut(), &mut messages).await;
    let late = hold_response(&mut cluster, initial);
    assert_held_lane(&fixture);
    assert_untouched(&fixture, &images);
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let current = entry.placement(fixture.partition);
    assert_eq!(current.epoch.value(), original.epoch.value() + 1);
    assert_eq!(current.primary, original.primary);
    assert_eq!(current.backups, original.backups);
    let renewed = next_read_index(attempt.as_mut(), &mut messages).await;
    let fresh = hold_response(&mut cluster, renewed);
    assert_ne!(
        late.decode().unwrap().entries,
        fresh.decode().unwrap().entries
    );
    cluster.drain_until_idle([late]);
    tokio::select! {
        biased;
        result = attempt.as_mut() => panic!("old proof produced an outcome: {result:?}"),
        _ = ready(()) => {}
    }
    assert_held_lane(&fixture);
    assert_untouched(&fixture, &images);

    cluster.drain_until_idle([fresh]);
    let response = loop {
        tokio::select! {
            result = attempt.as_mut() => break result,
            Some(message) = messages.recv() => {
                assert_ne!(message.decode().unwrap().get_msg_type(), MessageType::MsgReadIndex);
                cluster.drain_until_idle([message]);
            }
        }
    };
    assert_eq!(response, Ok(ClientResponse::Stored));
    assert!(Instant::now() < deadline);
    let prefix = durable_attempt(&fixture, None);
    assert_eq!((prefix.epoch, prefix.version), (current.epoch, 1));
    assert_eq!(
        snapshot(&fixture).value_prefixes[&fixture.partition],
        prefix
    );
    assert_images(&fixture, prefix, 0);
    assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
}

#[tokio::test(start_paused = true)]
async fn plan007_original_route_is_preserved_when_unarmed_explicit_forwarded_or_scoped() {
    for (origin, scoped) in [
        (Origin::Unarmed, false),
        (Origin::Explicit, false),
        (Origin::Forwarded, false),
        (Origin::Local, true),
    ] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let images = journal_images(&fixture);
        let entry = Entry::new(backend);
        let placement = entry.placement(fixture.partition);
        let mut envelope = ClientRequestEnvelope::new("fenced-put", put(b"first"));
        if scoped {
            envelope = envelope.with_idempotency_key(scoped_id(placement.epoch));
        }
        let deadline = Instant::now() + BUDGET;
        let mut attempt = std::pin::pin!(entry.dispatch(origin, &placement, envelope, deadline));
        let initial = next_read_index(attempt.as_mut(), &mut messages).await;
        let late = hold_response(&mut cluster, initial);
        assert_untouched(&fixture, &images);
        start_wave(&mut cluster, &fixture.owner, unrelated);
        cluster.drain_until_idle([late]);
        let error = attempt.await.unwrap_err();
        assert_eq!(error, crate::imap_owner_read::unavailable(), "{origin:?}");
        assert!(Instant::now() < deadline);
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
        assert_untouched(&fixture, &images);
    }
}

#[tokio::test(start_paused = true)]
async fn plan007_renewal_refuses_a_second_epoch_change_and_obeys_the_original_deadline() {
    for second_transition in [true, false] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let images = journal_images(&fixture);
        let entry = Entry::new(backend);
        let placement = entry.placement(fixture.partition);
        let deadline = Instant::now() + BUDGET;
        let envelope = ClientRequestEnvelope::new("bounded-put", put(b"first"));
        let mut attempt =
            std::pin::pin!(entry.dispatch(Origin::Local, &placement, envelope, deadline));
        let initial = next_read_index(attempt.as_mut(), &mut messages).await;
        let _late = hold_response(&mut cluster, initial);
        start_wave(&mut cluster, &fixture.owner, unrelated);
        tokio::time::advance(BUDGET / 2).await;
        let renewed = next_read_index(attempt.as_mut(), &mut messages).await;
        let fresh = hold_response(&mut cluster, renewed);
        assert_held_lane(&fixture);
        assert_untouched(&fixture, &images);
        if second_transition {
            let current = entry.placement(fixture.partition).epoch;
            let leader = cluster.node(1);
            leader
                .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                    id: current,
                    at_epoch: current,
                })
                .unwrap();
            cluster.drain_until_idle(leader.take_outbound_messages());
            cluster.tick_node(1);
            assert_eq!(
                entry.placement(fixture.partition).epoch.value(),
                current.value() + 1
            );
            cluster.drain_until_idle([fresh]);
            assert_eq!(attempt.await, Err(crate::imap_owner_read::unavailable()));
            assert!(Instant::now() < deadline);
        } else {
            tokio::time::advance(BUDGET / 2).await;
            cluster.drain_until_idle([fresh]);
            assert_eq!(
                attempt.await.unwrap_err().code,
                ClientErrorCode::DeadlineExceeded
            );
            assert_eq!(Instant::now(), deadline);
        }
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
        assert_untouched(&fixture, &images);
    }
}

#[tokio::test(start_paused = true)]
async fn plan007_recomputed_route_requires_the_original_replica_generations() {
    for primary in [true, false] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            ..
        } = Group::new().await;
        let images = journal_images(&fixture);
        let entry = Entry::new(backend);
        let original = entry.placement(fixture.partition);
        let changed = if primary {
            &original.primary
        } else {
            &original.backups[0]
        };
        let deadline = Instant::now() + BUDGET;
        let envelope = ClientRequestEnvelope::new("generation-put", put(b"first"));
        let mut attempt =
            std::pin::pin!(entry.dispatch(Origin::Local, &original, envelope, deadline));
        let initial = next_read_index(attempt.as_mut(), &mut messages).await;
        let late = hold_response(&mut cluster, initial);

        let leader = cluster.node(1);
        let next = ClusterGeneration::new(changed.generation.value() + 1);
        let mut join = std::pin::pin!(
            leader.join_member(ClusterCandidate::member(changed.node.clone()).generation(next))
        );
        tokio::select! {
            biased;
            result = join.as_mut() => panic!("generation changed without the Raft quorum: {result:?}"),
            _ = ready(()) => {}
        }
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(1);
        assert_eq!(join.await.unwrap().generation, next);
        let after = entry.placement(fixture.partition);
        assert_eq!(after.epoch.value(), original.epoch.value() + 1);
        let after_role = if primary {
            &after.primary
        } else {
            &after.backups[0]
        };
        assert_eq!(after_role.node, changed.node);
        assert_eq!(after_role.generation, next);
        cluster.drain_until_idle([late]);

        assert_eq!(attempt.await, Err(crate::imap_owner_read::unavailable()));
        assert!(Instant::now() < deadline);
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
        assert_untouched(&fixture, &images);
    }
}
