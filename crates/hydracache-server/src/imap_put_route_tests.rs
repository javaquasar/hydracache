use std::future::{ready, Future};
use std::pin::Pin;

use hydracache::{PartitionReplicaRepair, PrimaryRebalanceCommand};
use hydracache_cluster_raft::InMemoryRaftLogStore;
use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter, RuntimeRaftCluster};
use tokio::sync::mpsc::{error::TryRecvError, UnboundedReceiver};

use super::route_fixture::{propose_wave, start_wave, Group};
use super::*;
use crate::config::DistributedHc2Config;
use crate::imap_hc2_route::{OwnerCall, OwnerReply, RoutedValueBackend};

const BUDGET: Duration = Duration::from_millis(100);

struct HeldOwnerReply {
    owner: Arc<RoutedValueBackend<InMemoryRaftLogStore>>,
    source: PartitionMember,
    answered: Semaphore,
    release: Semaphore,
    result: Mutex<Option<ClientBackendOutcome>>,
    calls: AtomicU64,
    fault: HeldReplyFault,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum HeldReplyFault {
    None,
    Fingerprint,
    Transport,
}

#[async_trait::async_trait]
impl ReplicaTransport for HeldOwnerReply {
    async fn apply(&self, _: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        panic!("ingress cannot install a forwarded value")
    }

    async fn probe(&self, _: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        panic!("ingress cannot probe replicas for a forwarded write")
    }

    async fn call_owner(
        &self,
        call: &OwnerCall,
        _deadline: Option<tokio::time::Instant>,
    ) -> Result<OwnerReply, OwnerCallError> {
        self.calls.fetch_add(1, Ordering::Relaxed);
        let call = serde_json::from_slice::<OwnerCall>(&serde_json::to_vec(call).unwrap()).unwrap();
        let reply = self
            .owner
            .receive(self.source.node.as_str(), call.epoch.value(), call)
            .await;
        *self.result.lock().unwrap() = Some(reply.outcome.clone());
        self.answered.add_permits(1);
        self.release.acquire().await.unwrap().forget();
        match self.fault {
            HeldReplyFault::None => Ok(reply),
            HeldReplyFault::Fingerprint => {
                let mut wire = serde_json::to_value(reply).unwrap();
                wire["fingerprint"] = serde_json::to_value([0u8; 32]).unwrap();
                Ok(serde_json::from_value(wire).unwrap())
            }
            HeldReplyFault::Transport => Err(transport_unavailable().into()),
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan020_forwarded_reply_preserves_ingress_deadline() {
    for cut in [IngressCut::Ordinary, IngressCut::AfterProposal] {
        for offset in [-1, 0, 1] {
            ingress_reply(offset, cut, false, false, HeldReplyFault::None).await;
        }
    }
    ingress_reply(1, IngressCut::Ordinary, true, false, HeldReplyFault::None).await;
    ingress_reply(1, IngressCut::Ordinary, false, true, HeldReplyFault::None).await;
    for fault in [HeldReplyFault::Fingerprint, HeldReplyFault::Transport] {
        ingress_reply(-1, IngressCut::Ordinary, false, false, fault).await;
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum IngressCut {
    Ordinary,
    AfterProposal,
    Reinstall,
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_b32_fix1_receive_checks_both_epoch_directions() {
    use crate::hc2::m3_reply::OWNER_CALL_ROWS;
    use crate::imap_owner_read::m3_read_trace;
    use crate::imap_value_journal::hash;
    use serde_json::json;

    let fixture = Fixture::new(1).await;
    let profile = deadline_profile();
    let principal = profile.principal();
    let tenant = profile.tenant.clone();
    let owner = RoutedValueBackend::new(fixture.backend.clone(), profile, 1024);
    let view = snapshot(&fixture);
    let placement = fixture.owner.placement(&view, fixture.partition).unwrap();
    let epoch = placement.epoch.value();
    let source = &placement.backups[0];
    let source_admitted_before_stale_call = view
        .members
        .iter()
        .any(|member| member.node_id == source.node && member.epoch.value() < epoch);
    let original = journal_images(&fixture);
    for (call_epoch, reason) in [
        (epoch - 1, Some("call_epoch_behind")),
        (epoch + 1, Some("call_epoch_ahead")),
        (epoch, Some("expired")),
        (epoch, None),
    ] {
        let call: OwnerCall = serde_json::from_value(json!({
            "version": 1,
            "target": placement.primary,
            "epoch": call_epoch,
            "source": source,
            "partition": placement.partition,
            "principal": principal,
            "tenant": tenant,
            "expires_at_ms": if reason == Some("expired") { 0 } else { u64::MAX },
            "envelope": ClientRequestEnvelope::new("route-check", put(b"value")),
        }))
        .unwrap();
        let fingerprint = hash(&call);
        let (put_capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
        let (read_capture, mut reads) = tokio::sync::mpsc::unbounded_channel();
        let receive = owner.receive(source.node.as_str(), call_epoch, call);
        let receive = put_path::CAPTURE.scope(
            put_capture,
            m3_read_trace::CAPTURE.scope(read_capture, receive),
        );
        let (reply, rows) = OWNER_CALL_ROWS
            .scope(Default::default(), async {
                let reply = receive.await;
                (reply, OWNER_CALL_ROWS.with(|rows| rows.take()))
            })
            .await;
        let [(accepted, received), (checked, decision), (returned, response)] = rows.as_slice()
        else {
            panic!("expected receive, decision and reply: {rows:?}");
        };
        assert_eq!([*accepted, *checked, *returned], [fingerprint; 3]);
        assert_eq!(received["stage"], "received");
        assert_eq!(received["epoch"], call_epoch);
        if let Some(reason) = reason {
            let expected = if reason == "expired" {
                ClientErrorCode::DeadlineExceeded
            } else {
                ClientErrorCode::BackendUnavailable
            };
            let error = reply.outcome.unwrap_err();
            assert_eq!(error.code, expected);
            if reason == "call_epoch_behind" && source_admitted_before_stale_call {
                let source_epoch = view
                    .members
                    .iter()
                    .find(|member| member.node_id == source.node)
                    .unwrap()
                    .epoch;
                assert_eq!(
                    decision,
                    &json!({"stage":"not_started", "call_epoch":call_epoch, "outer_epoch":call_epoch,
                        "observed_epoch":epoch,"applied":view.applied_index,"commit":view.commit_index,
                        "remaining_ns":2_000_000_000u64, "source_admission_epoch":source_epoch.value(),
                        "wait_count":0})
                );
                assert_eq!(
                    response,
                    &json!({"stage":"owner_reply", "kind":"not_started"})
                );
                assert_eq!(error.message, format!("imap_owner_not_started_v1 {epoch}"));
                assert!(!error.retryable && error.retry_after_ms.is_none());
            } else {
                assert_eq!(
                    decision,
                    &json!({"stage":"route_refused", "reason":reason, "call_epoch":call_epoch, "outer_epoch":call_epoch, "local_epoch":epoch})
                );
                assert_eq!(response, &json!({"stage":"owner_reply", "kind":"refused"}));
            }
            assert!(matches!(paths.try_recv(), Err(TryRecvError::Disconnected)));
            assert!(matches!(reads.try_recv(), Err(TryRecvError::Disconnected)));
            assert_untouched(&fixture, &original);
        } else {
            assert_eq!(reply.outcome, Ok(ClientResponse::Stored));
            assert_eq!(
                decision,
                &json!({"stage":"put_entered", "call_epoch":epoch, "local_epoch":epoch})
            );
            assert_eq!(response, &json!({"stage":"owner_reply", "kind":"stored"}));
            assert!(paths.try_recv().is_ok());
            assert_eq!(reads.try_recv().unwrap()["stage"], "entered");
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_b32_fix2_ingress_deadline_with_diagnostic_delay() {
    for offset in [-1, 0, 1] {
        let run = ingress_reply(
            offset,
            IngressCut::Ordinary,
            false,
            false,
            HeldReplyFault::None,
        );
        #[cfg(feature = "od7-read-trace")]
        {
            use crate::hc2::m3_reply::{INGRESS_REPLY_DELAY, OWNER_CALL_ROWS};
            OWNER_CALL_ROWS
                .scope(Default::default(), async {
                    INGRESS_REPLY_DELAY
                        .scope(Duration::from_millis(3), run)
                        .await;
                    let rows = OWNER_CALL_ROWS.with(|rows| rows.take());
                    assert_eq!(
                        rows.iter()
                            .filter(|(_, row)| row["stage"] == "ingress_reply")
                            .count(),
                        1
                    );
                    let (_, returned) = rows
                        .iter()
                        .find(|(_, row)| row["stage"] == "ingress_reply")
                        .unwrap();
                    assert_eq!(returned["kind"], "stored", "{offset} ms");
                    assert_eq!(returned["reply_expired"], offset >= 0, "{offset} ms");
                })
                .await;
        }
        #[cfg(not(feature = "od7-read-trace"))]
        run.await;
    }
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_b32_fix2_receive_reports_admission_refusal() {
    use crate::config::IMapOperationalConfig;
    use crate::hc2::m3_reply::OWNER_CALL_ROWS;
    use crate::imap_ops::IMapOps;
    use crate::imap_value_journal::hash;
    use serde_json::json;

    let fixture = Fixture::new(1).await;
    let profile = deadline_profile();
    let view = snapshot(&fixture);
    let placement = fixture.owner.placement(&view, fixture.partition).unwrap();
    let source = &placement.backups[0];
    let epoch = placement.epoch.value();
    let original = journal_images(&fixture);
    let call = json!({
        "version": 1, "target": placement.primary, "epoch": epoch, "source": source,
        "partition": placement.partition, "principal": profile.principal(), "tenant": profile.tenant,
        "expires_at_ms": u64::MAX, "envelope": ClientRequestEnvelope::new("admit-check", put(b"value")),
    });
    for (reason, code) in [
        ("owner_draining", ClientErrorCode::BackendUnavailable),
        ("owner_saturated", ClientErrorCode::RateLimited),
        ("write_input_too_large", ClientErrorCode::TooLarge),
    ] {
        let ops = Arc::new(IMapOps::new(IMapOperationalConfig {
            max_inflight: 1,
            ..Default::default()
        }));
        let _busy = (reason == "owner_saturated").then(|| ops.enter(true).ok().unwrap());
        if reason == "owner_draining" {
            ops.begin_drain();
        }
        let max_value_bytes = if reason == "write_input_too_large" {
            1
        } else {
            1024
        };
        let replica = Arc::new(
            ValueReplica::with_journal(
                ValueJournal::temporary(),
                fixture.owner.local.clone(),
                scope(),
                fixture.owner.replication,
            )
            .unwrap()
            .with_operations(Some(ops.clone())),
        );
        let backend = Arc::new(ValueBackend {
            raft: fixture.backend.raft.clone(),
            raft_transport: fixture.backend.raft_transport.clone(),
            value_transport: fixture.backend.value_transport.clone(),
            read: RaftOwnerReadBackend::new(
                fixture.backend.raft.clone(),
                fixture.backend.raft_transport.clone(),
                replica.clone(),
                fixture.owner.local.clone(),
                D2_PARTITION_COUNT,
                fixture.owner.replication,
            ),
            replica,
        });
        let owner = RoutedValueBackend::new(backend, profile.clone(), max_value_bytes);
        let call: OwnerCall = serde_json::from_value(call.clone()).unwrap();
        let fingerprint = hash(&call);
        let (paths, mut observed_paths) = tokio::sync::mpsc::unbounded_channel();
        let (reads, mut observed_reads) = tokio::sync::mpsc::unbounded_channel();
        let (reply, rows) = OWNER_CALL_ROWS
            .scope(Default::default(), async {
                let reply = put_path::CAPTURE
                    .scope(
                        paths,
                        crate::imap_owner_read::m3_read_trace::CAPTURE
                            .scope(reads, owner.receive(source.node.as_str(), epoch, call)),
                    )
                    .await;
                (reply, OWNER_CALL_ROWS.with(|rows| rows.take()))
            })
            .await;
        assert_eq!(reply.outcome.unwrap_err().code, code);
        let [(accepted, received), (checked, decision), (returned, response)] = rows.as_slice()
        else {
            panic!("expected receive, decision and reply: {rows:?}");
        };
        assert_eq!([*accepted, *checked, *returned], [fingerprint; 3]);
        assert_eq!(received["stage"], "received");
        assert_eq!(
            *decision,
            json!({"stage":"admission_refused", "reason":reason, "call_epoch":epoch})
        );
        assert_eq!(*response, json!({"stage":"owner_reply", "kind":"refused"}));
        assert!(matches!(
            observed_paths.try_recv(),
            Err(TryRecvError::Disconnected)
        ));
        assert!(matches!(
            observed_reads.try_recv(),
            Err(TryRecvError::Disconnected)
        ));
        assert_untouched(&fixture, &original);
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_ingress_checks_final_reply_after_reinstall() {
    for offset in [-1, 0, 1] {
        ingress_reply(
            offset,
            IngressCut::Reinstall,
            false,
            false,
            HeldReplyFault::None,
        )
        .await;
    }
    for fault in [HeldReplyFault::Fingerprint, HeldReplyFault::Transport] {
        ingress_reply(-1, IngressCut::Reinstall, false, false, fault).await;
    }
}

async fn ingress_reply(
    offset: i64,
    cut: IngressCut,
    identified: bool,
    denied: bool,
    fault: HeldReplyFault,
) {
    let fixture = Fixture::new(1).await;
    let raft = fixture.backend.raft.clone();
    let backup = fixture.transport.replicas[0].clone();
    let mut profile = deadline_profile();
    if denied {
        profile.client_cert_sha256 = "b".repeat(64);
    }
    let bridge = Arc::new(HeldOwnerReply {
        owner: Arc::new(RoutedValueBackend::new(
            fixture.backend.clone(),
            profile,
            1024,
        )),
        source: backup.local.clone(),
        answered: Semaphore::new(0),
        release: Semaphore::new(0),
        result: Mutex::new(None),
        calls: AtomicU64::new(0),
        fault,
    });
    let sink = Arc::new(InMemoryRaftMessageSink::default());
    let reader = RaftOwnerReadBackend::new(
        raft.clone(),
        sink.clone(),
        backup.clone(),
        backup.local.clone(),
        D2_PARTITION_COUNT,
        backup.replication,
    );
    let entry = Entry::new(ValueBackend {
        raft,
        raft_transport: sink,
        replica: backup.clone(),
        read: reader,
        value_transport: Some(bridge.clone()),
    });
    let started = Instant::now();
    let deadline = started + WRITE_WAIT;
    let placement = entry.placement(fixture.partition);
    let checkpoint = (cut == IngressCut::AfterProposal).then(|| fixture.owner.pause_put_reply());
    let reinstalled = cut == IngressCut::Reinstall;
    fixture
        .transport
        .hold_ack
        .store(reinstalled, Ordering::Release);
    let mut envelope = ClientRequestEnvelope::new("held-success", put(b"held"));
    if identified {
        envelope = envelope.with_idempotency_key("original");
    }
    let mut attempt =
        std::pin::pin!(entry.dispatch(Origin::Unarmed, &placement, envelope, deadline,));
    let resume_proposal = if let Some((mut proposed, release)) = checkpoint {
        let proposed = tokio::select! {
            result = &mut attempt => panic!("completed before proposal: {result:?}"),
            prefix = &mut proposed => prefix.unwrap(),
        };
        assert_eq!(proposed.epoch, placement.epoch);
        Some(release)
    } else {
        None
    };
    if reinstalled {
        tokio::select! {
            result = &mut attempt => panic!("completed before ACK: {result:?}"),
            permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
        }
        assert_eq!(fixture.owner.owner_applies(), 1);
    }
    if cut != IngressCut::Ordinary {
        fixture
            .backend
            .raft
            .join_member(ClusterCandidate::member("new-member"))
            .await
            .unwrap();
        let new = entry.placement(fixture.partition);
        assert_eq!(
            (new.primary, new.backups),
            (placement.primary.clone(), placement.backups.clone())
        );
        assert_eq!(new.epoch.value(), placement.epoch.value() + 1);
    }
    if let Some(release) = resume_proposal {
        release.send(()).unwrap();
    }
    if reinstalled {
        fixture.transport.hold_ack.store(false, Ordering::Release);
        fixture.transport.release.add_permits(1);
    }
    tokio::select! {
        result = &mut attempt => panic!("ingress returned before the owner result: {result:?}"),
        permit = bridge.answered.acquire() => permit.unwrap().forget(),
    }
    assert!(Instant::now() < deadline);
    let owner_reply = bridge.result.lock().unwrap().clone().unwrap();
    if denied {
        assert_eq!(
            owner_reply.as_ref().unwrap_err().code,
            ClientErrorCode::Unauthorized
        );
    } else {
        assert_eq!(owner_reply, Ok(ClientResponse::Stored));
    }
    assert_eq!(bridge.calls.load(Ordering::Relaxed), 1);
    let resume_ms = (WRITE_WAIT.as_millis() as u64)
        .checked_add_signed(offset)
        .unwrap();
    let elapsed = Duration::from_millis(resume_ms);
    tokio::time::advance(started + elapsed - Instant::now()).await;
    bridge.release.add_permits(1);
    let reply = attempt.await;
    assert_eq!(bridge.calls.load(Ordering::Relaxed), 1);
    #[cfg(feature = "od7-read-trace")]
    let elapsed = elapsed
        + crate::hc2::m3_reply::INGRESS_REPLY_DELAY
            .try_with(|delay| *delay)
            .unwrap_or_default();
    assert_eq!(Instant::now() - started, elapsed);
    let expected = if fault != HeldReplyFault::None || (!identified && !denied && offset >= 0) {
        Err(ClientErrorEnvelope::new(
            ClientErrorCode::BackendUnavailable,
            false,
            "HC/2 owner outcome unknown",
        ))
    } else {
        owner_reply
    };
    assert_eq!(reply, expected);
    if denied {
        assert_eq!(fixture.version(), 0);
        assert_eq!(fixture.owner.owner_applies(), 0);
        return;
    }
    let prefix = snapshot(&fixture).value_prefixes[&fixture.partition];
    let expected_epoch = placement.epoch.value() + u64::from(reinstalled);
    assert_eq!((prefix.epoch.value(), prefix.version), (expected_epoch, 1));
    if !identified {
        let owner_image = fixture.owner.assert_put_history(prefix, &[b"held"]);
        let backup_image = backup.assert_put_history(prefix, &[b"held"]);
        assert_eq!(owner_image, backup_image);
    }
    let physical = 1 + u64::from(reinstalled);
    assert_eq!(
        (fixture.owner.owner_applies(), backup.replica_applies()),
        (physical, physical)
    );
    assert_eq!(
        fixture.get().await,
        Ok(ClientResponse::Value {
            value: Some(b"held".to_vec())
        })
    );
    eprintln!(
        "ingress offset_ms={offset} cut={cut:?} identified={identified} fault={fault:?} P={prefix:?} reply={reply:?}"
    );
}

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
                Origin::Unarmed,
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

#[cfg(feature = "od7-read-trace")]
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
            entry.dispatch(Origin::Unarmed, &placement, envelope, deadline)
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
                revoke();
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
pub(super) enum Origin {
    Unarmed,
    Explicit,
    Forwarded,
}

pub(super) struct Entry {
    owner: Arc<ValueBackend<InMemoryRaftLogStore>>,
    routed: Arc<RoutedValueBackend<InMemoryRaftLogStore>>,
    dispatcher: ClientSurfaceDispatcher,
    identity: ClientIdentity,
}

impl Entry {
    pub(super) fn new(owner: ValueBackend<InMemoryRaftLogStore>) -> Self {
        Self::with_profile(owner, deadline_profile())
    }

    fn with_profile(
        owner: ValueBackend<InMemoryRaftLogStore>,
        profile: DistributedHc2Config,
    ) -> Self {
        let owner = Arc::new(owner);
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

    pub(super) async fn dispatch(
        &self,
        origin: Origin,
        placement: &PartitionPlacement,
        envelope: ClientRequestEnvelope,
        deadline: Instant,
    ) -> ClientBackendOutcome {
        let request_id = envelope.request_id.clone();
        match origin {
            Origin::Unarmed => {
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

pub(super) fn hold_response(
    cluster: &mut RuntimeRaftCluster,
    message: RaftWireMessage,
) -> RaftWireMessage {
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

pub(super) fn deliver_after_read_index(cluster: &mut RuntimeRaftCluster, message: RaftWireMessage) {
    let wire = message.decode().unwrap();
    assert!(
        wire.get_msg_type() != MessageType::MsgReadIndex
            && (wire.get_msg_type() != MessageType::MsgHeartbeat || wire.context.is_empty()),
        "unexpected ReadIndex after the two PUT attempts: {:?} {}->{}",
        wire.get_msg_type(),
        message.from,
        message.to,
    );
    cluster.drain_until_idle([message]);
}

#[tokio::test(start_paused = true)]
async fn plan007_direct_put_recomputes_before_install_and_uses_only_the_fresh_proof() {
    direct_refresh(false, DirectRefreshCase::RouteProof).await;
}

#[tokio::test(start_paused = true)]
async fn plan019_direct_refresh() {
    direct_refresh(false, DirectRefreshCase::ReadBack).await;
}

#[tokio::test(start_paused = true)]
async fn plan019_direct_refresh_leader() {
    direct_refresh(true, DirectRefreshCase::ReadBack).await;
}

#[tokio::test(start_paused = true)]
async fn plan019_refresh_then_deadline() {
    for leader in [false, true] {
        direct_refresh(leader, DirectRefreshCase::AtDeadline).await;
    }
}

pub(super) async fn hold_round(
    cluster: &mut RuntimeRaftCluster,
    attempt: Pin<&mut impl Future<Output = ClientBackendOutcome>>,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
    leader: bool,
) -> (Vec<u8>, Vec<RaftWireMessage>) {
    if !leader {
        let request = next_read_index(attempt, messages).await;
        let reply = hold_response(cluster, request);
        return (
            reply.decode().unwrap().entries[0].data.to_vec(),
            vec![reply],
        );
    }
    let mut attempt = attempt;
    let mut heartbeats = Vec::new();
    for _ in 0..2 {
        heartbeats.push(tokio::select! {
            biased;
            result = &mut attempt => panic!("completed before ReadIndex quorum: {result:?}"),
            message = messages.recv() => message.unwrap(),
        });
    }
    let wire = heartbeats[0].decode().unwrap();
    let context = wire.context.to_vec();
    assert_eq!(context.len(), 16);
    for heartbeat in &heartbeats {
        let wire = heartbeat.decode().unwrap();
        assert_eq!(wire.get_msg_type(), MessageType::MsgHeartbeat);
        assert_eq!(wire.context.as_ref(), context);
        assert_eq!(heartbeat.from, 2);
    }
    assert_ne!(heartbeats[0].to, heartbeats[1].to);
    cluster.filters().add_filter(
        RaftPacketFilter::new()
            .to(2)
            .message_type(MessageType::MsgHeartbeatResponse)
            .action(RaftFilterAction::Hold),
    );
    cluster.drain_until_idle(heartbeats);
    cluster.filters().recover();
    let replies = cluster.filters().release_held();
    assert_eq!(replies.len(), 2);
    assert!(replies
        .iter()
        .all(|reply| reply.decode().unwrap().context.as_ref() == context));
    (context, replies)
}

#[derive(Clone, Copy, Debug)]
enum InitialCut {
    TwoConfigurations,
    FenceEpoch,
    FenceConfiguration,
    Combined,
    #[cfg(feature = "od7-read-trace")]
    FenceRevoked,
}

#[derive(Clone, Copy, Debug)]
enum TesterInitialStop {
    Store,
    DeadlineBeforeFence,
    DeadlineWhileReading,
    CancelWhileReading,
    CancelDuringReadiness,
    CancelBeforeFence,
}

#[derive(Clone, Copy, Debug)]
enum TesterAuthorityCut {
    Epoch,
    CancelEpoch,
    Configuration,
    RestoreConfiguration,
    EpochAndConfiguration,
    Leadership,
    OwnerVote,
    OwnerVoteRestored,
    Joint,
    OwnPrior,
    OwnPlacement,
}

#[tokio::test(start_paused = true)]
async fn plan027_tester_epoch_configuration_order() {
    use TesterAuthorityCut::*;
    // A wave needs every original voter, so the epoch follows a restored configuration.
    for cuts in [
        &[Epoch, Configuration][..],
        &[Configuration, RestoreConfiguration, Epoch],
    ] {
        tester_initial_authority_cuts(false, cuts, true).await;
    }
    tester_initial_authority_cuts(false, &[Epoch, CancelEpoch], true).await;
    tester_initial_authority_cuts(true, &[Configuration], true).await;
    tester_initial_authority_cuts(true, &[CancelEpoch], true).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_tester_initial_authority_rejections() {
    use TesterAuthorityCut::*;
    for cut in [EpochAndConfiguration, Leadership] {
        tester_initial_authority_cuts(false, &[cut], true).await;
    }
    for cut in [OwnerVote, Joint] {
        tester_initial_authority_cuts(false, &[cut], false).await;
    }
    for cut in [OwnPrior, OwnPlacement] {
        tester_initial_authority_cuts(false, &[Configuration, cut], false).await;
    }
}

pub(super) fn tester_enter_joint(cluster: &mut RuntimeRaftCluster) {
    enter_joint_without(cluster, 3);
}

fn enter_joint_without(cluster: &mut RuntimeRaftCluster, removed: u64) {
    use raft::eraftpb::{ConfChangeSingle, ConfChangeTransition, ConfChangeType, ConfChangeV2};
    let mut remove = ConfChangeSingle {
        node_id: removed,
        ..Default::default()
    };
    remove.set_change_type(ConfChangeType::RemoveNode);
    let mut joint = ConfChangeV2 {
        changes: vec![remove],
        ..Default::default()
    };
    joint.set_transition(ConfChangeTransition::Explicit);
    apply_test_configuration(cluster, joint);
}

pub(super) fn apply_test_configuration(
    cluster: &mut RuntimeRaftCluster,
    change: raft::eraftpb::ConfChangeV2,
) {
    use raft::eraftpb::{Entry, EntryType, Message};
    use raft::protocompat::PbMessageExt;

    let leader_id = cluster.leader_id().unwrap();
    let mut entry = Entry {
        data: change.write_to_bytes().unwrap(),
        ..Default::default()
    };
    entry.set_entry_type(EntryType::EntryConfChangeV2);
    let mut message = Message {
        from: 2,
        to: leader_id,
        entries: vec![entry],
        ..Default::default()
    };
    message.set_msg_type(MessageType::MsgPropose);
    let leader = cluster.node(leader_id);
    cluster.drain_until_idle(
        leader
            .step(RaftWireMessage::encode(&message).unwrap())
            .unwrap(),
    );
    cluster.tick_node(leader_id);
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_initial_rejects_lost_authority_and_prior() {
    use TesterAuthorityCut::*;
    for cut in [OwnerVote, Joint, OwnPrior, OwnPlacement] {
        initial_authority_cuts(Origin::Forwarded, false, &[cut], false).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_initial_cannot_replace_revoked_watch() {
    initial_authority_cuts(
        Origin::Forwarded,
        false,
        &[TesterAuthorityCut::OwnerVoteRestored],
        false,
    )
    .await;
}

async fn tester_initial_authority_cuts(
    epoch_before_issue: bool,
    cuts: &[TesterAuthorityCut],
    store: bool,
) {
    initial_authority_cuts(Origin::Unarmed, epoch_before_issue, cuts, store).await;
}

async fn initial_authority_cuts(
    origin: Origin,
    epoch_before_issue: bool,
    cuts: &[TesterAuthorityCut],
    store: bool,
) {
    use TesterAuthorityCut::*;
    let mut group = Group::new().await;
    group.pin_original_placement();
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    let entry = Entry::new(backend);
    let original = entry.placement(fixture.partition);
    let images = journal_images(&fixture);
    let deadline = Instant::now() + BUDGET;
    let reached = Arc::new(tokio::sync::Notify::new());
    let resume = Arc::new(tokio::sync::Notify::new());
    let attempt = entry.dispatch(
        origin,
        &original,
        ClientRequestEnvelope::new("tester-authority", put(b"order")),
        deadline,
    );
    let mut attempt =
        Box::pin(PUT_ROUTE_TEST_GATE.scope((reached.clone(), resume.clone(), true), attempt));
    tokio::select! {
        outcome = attempt.as_mut() => panic!("finished before routing: {outcome:?}"),
        () = reached.notified() => {}
    }
    if epoch_before_issue {
        tester_start_foreign_wave(&mut cluster, &fixture, unrelated, &entry);
    }
    resume.notify_one();
    let mut contexts = std::collections::BTreeSet::new();
    let rounds = cuts.len() + usize::from(store);
    for round in 0..rounds {
        let (context, replies) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert!(contexts.insert(context));
        cluster.drain_until_idle(replies);
        tokio::select! {
            outcome = attempt.as_mut() => panic!("finished before fence {round}: {outcome:?}"),
            () = reached.notified() => {}
        }
        assert_untouched(&fixture, &images);
        if let Some(cut) = cuts.get(round) {
            let before = entry.owner.raft.partition_snapshot().unwrap();
            match cut {
                Epoch => tester_start_foreign_wave(&mut cluster, &fixture, unrelated, &entry),
                CancelEpoch => cancel_wave(&mut cluster, before.epoch),
                Configuration => {
                    cluster.propose_remove_voter(1, 3).unwrap();
                    cluster.tick_node(1);
                }
                RestoreConfiguration => {
                    cluster.propose_add_voter(1, 3).unwrap();
                    cluster.tick_node(1);
                }
                EpochAndConfiguration => {
                    tester_start_foreign_wave(&mut cluster, &fixture, unrelated, &entry);
                    cluster.propose_remove_voter(1, 3).unwrap();
                    cluster.tick_node(1);
                }
                Leadership => {
                    cluster.request_leadership_transfer(1, 3).unwrap();
                    cluster.tick_node(3);
                    assert_eq!(cluster.leader_id(), Some(3));
                }
                OwnerVote | OwnerVoteRestored => {
                    cluster.propose_remove_voter(1, 2).unwrap();
                    cluster.tick_node(1);
                    assert_eq!(entry.owner.raft.voter_ids().unwrap(), vec![1, 3]);
                    let removed = entry.owner.raft.partition_snapshot().unwrap();
                    assert_eq!(removed.applied_index, before.applied_index + 1);
                    assert_eq!(removed.applied_index, removed.commit_index);
                    if matches!(cut, OwnerVoteRestored) {
                        cluster.propose_add_voter(1, 2).unwrap();
                        cluster.tick_node(1);
                        assert_eq!(entry.owner.raft.voter_ids().unwrap(), vec![1, 2, 3]);
                        let restored = entry.owner.raft.partition_snapshot().unwrap();
                        assert_eq!(restored.applied_index, removed.applied_index + 1);
                        assert_eq!(restored.applied_index, restored.commit_index);
                        assert_eq!(restored.epoch, before.epoch);
                        assert_eq!(restored.value_prefixes, before.value_prefixes);
                        assert_eq!(entry.placement(fixture.partition), original);
                    }
                }
                Joint => {
                    tester_enter_joint(&mut cluster);
                    assert_eq!(entry.owner.raft.voter_ids().unwrap(), vec![1, 2]);
                    let after = entry.owner.raft.partition_snapshot().unwrap();
                    assert_eq!(after.applied_index, before.applied_index + 1);
                    assert_eq!((after.term, after.epoch), (before.term, before.epoch));
                }
                OwnPrior => {
                    let leader = cluster.node(1);
                    leader
                        .propose_value_prefix(PartitionValuePrefix {
                            partition: fixture.partition,
                            epoch: before.epoch,
                            version: 1,
                            previous: [0; 32],
                            digest: [9; 32],
                        })
                        .unwrap();
                    cluster.drain_until_idle(leader.take_outbound_messages());
                    cluster.tick_node(1);
                    assert_eq!(
                        entry
                            .owner
                            .raft
                            .partition_snapshot()
                            .unwrap()
                            .value_prefixes[&fixture.partition]
                            .digest,
                        [9; 32]
                    );
                }
                OwnPlacement => {
                    let leader = cluster.node(1);
                    let old_owner = original.primary.clone();
                    let new_owner = original.backups[0].clone();
                    leader
                        .propose_value_promotion(hydracache::PartitionPromotion {
                            partition: fixture.partition,
                            old_epoch: before.epoch,
                            new_epoch: ClusterEpoch::new(before.epoch.value() + 1),
                            old_owner: old_owner.clone(),
                            new_owner: new_owner.clone(),
                            backups: vec![old_owner],
                            required: None,
                            wave: None,
                        })
                        .unwrap();
                    cluster.drain_until_idle(leader.take_outbound_messages());
                    cluster.tick_node(1);
                    assert_eq!(entry.placement(fixture.partition).primary, new_owner);
                }
            }
        }
        resume.notify_one();
    }
    let mut proposals = 0;
    let outcome = loop {
        tokio::select! {
            biased;
            result = attempt.as_mut() => break result,
            message = messages.recv() => {
                let message = message.unwrap();
                let kind = message.decode().unwrap().get_msg_type();
                if matches!(cuts.last(), Some(OwnerVoteRestored)) {
                    assert_ne!(kind, MessageType::MsgReadIndex, "revoked watch issued a second Q");
                }
                proposals += usize::from(kind == MessageType::MsgPropose);
                deliver_after_read_index(&mut cluster, message);
            }
        }
    };
    assert_eq!(contexts.len(), rounds);
    if matches!(cuts.last(), Some(OwnerVoteRestored)) {
        assert!(
            messages.try_recv().is_err(),
            "revoked watch left a queued Raft request"
        );
    }
    eprintln!(
        "epoch_before_issue={epoch_before_issue} cuts={cuts:?} reads={rounds} installs={} proposals={proposals} outcome={outcome:?}",
        fixture.owner.owner_applies()
    );
    if store {
        assert_eq!(outcome, Ok(ClientResponse::Stored));
        assert_eq!(proposals, 1);
        assert_eq!(fixture.owner.owner_applies(), 1);
    } else {
        if matches!(cuts.last(), Some(Joint)) {
            assert_eq!(outcome.unwrap_err().code, ClientErrorCode::DeadlineExceeded);
        } else {
            assert_eq!(outcome, Err(before_apply()));
        }
        assert_eq!(proposals, 0);
        if matches!(origin, Origin::Forwarded) && matches!(cuts.last(), Some(OwnPrior)) {
            assert_eq!(journal_images(&fixture), images);
            assert_eq!(fixture.owner.owner_applies(), 0);
        } else {
            assert_untouched(&fixture, &images);
        }
    }
}

fn tester_start_foreign_wave(
    cluster: &mut RuntimeRaftCluster,
    fixture: &Fixture,
    unrelated: PartitionId,
    entry: &super::route_tests::Entry,
) {
    let epoch = propose_wave(cluster, &fixture.owner, unrelated);
    cluster.tick_node(1);
    assert_eq!(entry.owner.raft.partition_snapshot().unwrap().epoch, epoch);
}

#[tokio::test(start_paused = true)]
async fn plan027_tester_three_configuration_cuts() {
    use TesterInitialStop::*;
    for cuts in [0b000, 0b111, 0b101] {
        tester_three_configuration_cuts(cuts, Store).await;
    }
    tester_three_configuration_cuts(0b101, DeadlineBeforeFence).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_tester_deadline_during_fresh_read_has_no_effect() {
    tester_three_configuration_cuts(0b101, TesterInitialStop::DeadlineWhileReading).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_tester_cancel_reissued_proofs_releases_capacity() {
    use TesterInitialStop::*;
    for stop in [CancelWhileReading, CancelDuringReadiness, CancelBeforeFence] {
        tester_three_configuration_cuts(0b101, stop).await;
    }
}

struct HoldProbeWhileBackupBehind {
    inner: Arc<PeerTransport>,
    backup: Arc<RaftMetadataRuntime<InMemoryRaftLogStore>>,
    blocked: AtomicU64,
}

#[async_trait::async_trait]
impl ReplicaTransport for HoldProbeWhileBackupBehind {
    async fn apply(&self, message: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        self.inner.apply(message).await
    }

    async fn probe(&self, message: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        if self.backup.partition_snapshot().unwrap().epoch < message.epoch {
            self.blocked.fetch_add(1, Ordering::Relaxed);
            std::future::pending::<()>().await;
        }
        self.inner.probe(message).await
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_epoch_at_readiness_entry_reissues_before_waiting_for_backup() {
    let mut group = Group::new().await;
    group.pin_original_placement();
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = group;
    let transport = Arc::new(HoldProbeWhileBackupBehind {
        inner: fixture.transport.clone(),
        backup: cluster.node(3),
        blocked: AtomicU64::new(0),
    });
    backend.value_transport = Some(transport.clone());
    let entry = Entry::new(backend);
    let route = entry.placement(fixture.partition);
    let deadline = Instant::now() + BUDGET;
    let (reached, mut at_readiness) = tokio::sync::oneshot::channel();
    let (resume, paused) = tokio::sync::oneshot::channel();
    let mut attempt = std::pin::pin!(PUT_READINESS_TEST_GATE.scope(
        std::cell::RefCell::new(Some((reached, paused))),
        entry.dispatch(
            Origin::Unarmed,
            &route,
            ClientRequestEnvelope::new("epoch-at-readiness", put(b"second cut")),
            deadline,
        ),
    ));
    let (initial, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    cluster.drain_until_idle(replies);
    tokio::select! {
        result = attempt.as_mut() => panic!("completed before readiness: {result:?}"),
        result = &mut at_readiness => result.unwrap(),
    }

    cluster.filters().add_filter(
        RaftPacketFilter::new()
            .recv(3)
            .message_type(MessageType::MsgAppend)
            .action(RaftFilterAction::Hold),
    );
    let epoch = propose_wave(&mut cluster, &fixture.owner, unrelated);
    cluster.tick_node(1);
    assert_eq!(entry.owner.raft.partition_snapshot().unwrap().epoch, epoch);
    assert_eq!(
        transport.backup.partition_snapshot().unwrap().epoch,
        route.epoch
    );
    resume.send(()).unwrap();

    let replacement = next_read_index(attempt.as_mut(), &mut messages).await;
    assert_ne!(replacement.decode().unwrap().entries[0].data, initial);
    assert_eq!(transport.blocked.load(Ordering::Relaxed), 0);
    assert_eq!(fixture.owner.owner_applies(), 0);
    assert!(Instant::now() < deadline);

    cluster.filters().recover();
    let held = cluster.filters().release_held();
    cluster.drain_until_idle(held);
    cluster.tick_node(1);
    assert_eq!(transport.backup.partition_snapshot().unwrap().epoch, epoch);
    cluster.drain_until_idle([replacement]);
    let result = loop {
        tokio::select! {
            result = attempt.as_mut() => break result,
            message = messages.recv() => cluster.drain_until_idle([message.unwrap()]),
        }
    };
    assert_eq!(result, Ok(ClientResponse::Stored));
    assert_eq!(fixture.owner.owner_applies(), 1);
    assert_eq!(transport.inner.probe_calls.load(Ordering::Relaxed), 1);
    assert!(Instant::now() < deadline);
}

struct TesterHoldSecondProbe {
    inner: Arc<PeerTransport>,
    calls: AtomicU64,
    entered: Semaphore,
    release: Semaphore,
}

#[async_trait::async_trait]
impl ReplicaTransport for TesterHoldSecondProbe {
    async fn apply(&self, message: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        self.inner.apply(message).await
    }

    async fn probe(&self, message: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        if self.calls.fetch_add(1, Ordering::Relaxed) == 1 {
            self.entered.add_permits(1);
            self.release.acquire().await.unwrap().forget();
        }
        self.inner.probe(message).await
    }
}

async fn tester_three_configuration_cuts(fence_cuts: u8, stop: TesterInitialStop) {
    let mut group = Group::new().await;
    group.pin_original_placement();
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        ..
    } = group;
    let probe_gate = matches!(stop, TesterInitialStop::CancelDuringReadiness).then(|| {
        let transport = Arc::new(TesterHoldSecondProbe {
            inner: fixture.transport.clone(),
            calls: AtomicU64::new(0),
            entered: Semaphore::new(0),
            release: Semaphore::new(0),
        });
        backend.value_transport = Some(transport.clone());
        transport
    });
    let entry = Entry::new(backend);
    let original = entry.placement(fixture.partition);
    let images = journal_images(&fixture);
    let deadline = Instant::now() + BUDGET;
    let reached = Arc::new(tokio::sync::Notify::new());
    let resume = Arc::new(tokio::sync::Notify::new());
    let attempt = entry.dispatch(
        Origin::Unarmed,
        &original,
        ClientRequestEnvelope::new("tester-cuts", put(b"tester")),
        deadline,
    );
    let mut attempt =
        Box::pin(PUT_ROUTE_TEST_GATE.scope((reached.clone(), resume.clone(), true), attempt));
    tokio::select! {
        outcome = attempt.as_mut() => panic!("finished before routing: {outcome:?}"),
        () = reached.notified() => {}
    }
    resume.notify_one();
    let mut contexts = std::collections::BTreeSet::new();
    let mut late = Vec::new();
    let mut configurations = Vec::new();
    let mut probes = 0;
    let cancel = matches!(
        stop,
        TesterInitialStop::CancelWhileReading
            | TesterInitialStop::CancelDuringReadiness
            | TesterInitialStop::CancelBeforeFence
    );
    let rounds = if cancel { 2 } else { 4 };
    for round in 0..rounds {
        let (context, replies) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert!(contexts.insert(context));
        if round + 1 == rounds
            && matches!(
                stop,
                TesterInitialStop::CancelWhileReading | TesterInitialStop::DeadlineWhileReading
            )
        {
            late.extend(replies);
            break;
        }
        let at_fence = round + 1 == rounds || fence_cuts & (1 << round) != 0;
        if at_fence {
            cluster.drain_until_idle(replies);
            if let Some(probe_gate) = probe_gate.as_ref().filter(|_| round == 1) {
                tokio::select! {
                    outcome = attempt.as_mut() => panic!("finished during readiness: {outcome:?}"),
                    entered = probe_gate.entered.acquire() => entered.unwrap().forget(),
                }
                assert_held_lane(&fixture);
                assert!(fixture
                    .owner
                    .lane(fixture.partition)
                    .unwrap()
                    .storage
                    .try_lock()
                    .is_ok());
                break;
            }
            tokio::select! {
                outcome = attempt.as_mut() => panic!("finished before fence {round}: {outcome:?}"),
                () = reached.notified() => {}
            }
            probes += 1;
            assert_eq!(
                fixture.transport.probe_calls.load(Ordering::Relaxed),
                probes
            );
        } else {
            late.extend(replies);
        }
        assert_untouched(&fixture, &images);
        if round + 1 == rounds {
            break;
        }
        let before = entry.owner.raft.partition_snapshot().unwrap();
        if round % 2 == 0 {
            cluster.propose_remove_voter(1, 3).unwrap();
        } else {
            cluster.propose_add_voter(1, 3).unwrap();
        }
        cluster.tick_node(1);
        let after = entry.owner.raft.partition_snapshot().unwrap();
        assert_eq!(after.applied_index, after.commit_index);
        assert_eq!(after.applied_index, before.applied_index + 1);
        assert_eq!((after.epoch, after.term), (before.epoch, before.term));
        configurations.push(after.applied_index);
        tokio::time::advance(Duration::from_millis(17)).await;
        if at_fence {
            resume.notify_one();
        }
    }

    if cancel {
        drop(attempt);
        let lane = fixture.owner.lane(fixture.partition).unwrap();
        assert!(lane.writer.try_acquire().is_ok());
        assert!(lane.storage.try_lock().is_ok());
        assert_eq!(fixture.owner.writes.available_permits(), MAX_WRITES);
        assert!(entry
            .owner
            .watch_put_route(fixture.partition)
            .unwrap()
            .1
            .is_some());
        assert_untouched(&fixture, &images);
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
        let requests: Vec<_> = (0..256)
            .map(|_| entry.owner.raft.begin_read_index().unwrap().0)
            .collect();
        assert!(matches!(
            entry.owner.raft.begin_read_index(),
            Err(hydracache_cluster_raft::RaftReadIndexError::Busy)
        ));
        drop(requests);
        cluster.drain_until_idle(late);
        let mut next = Box::pin(entry.dispatch(
            Origin::Unarmed,
            &original,
            ClientRequestEnvelope::new("tester-after-cancel", put(b"after")),
            deadline,
        ));
        let (_, replies) = hold_round(&mut cluster, next.as_mut(), &mut messages, false).await;
        cluster.drain_until_idle(replies);
        let outcome = loop {
            tokio::select! {
                result = next.as_mut() => break result,
                message = messages.recv() => deliver_after_read_index(&mut cluster, message.unwrap()),
            }
        };
        assert_eq!(outcome, Ok(ClientResponse::Stored));
        eprintln!("cancel={stop:?} reads=2 restored_read_slots=256 next_put={outcome:?}");
        return;
    }

    if !matches!(stop, TesterInitialStop::Store) {
        tokio::time::advance(deadline - Instant::now()).await;
    }
    if !matches!(stop, TesterInitialStop::DeadlineWhileReading) {
        cluster.drain_until_idle(late);
        resume.notify_one();
    }
    let before = entry.owner.raft.partition_snapshot().unwrap();
    let mut proposals = 0;
    let outcome = loop {
        tokio::select! {
            biased;
            result = attempt.as_mut() => break result,
            message = messages.recv() => {
                let message = message.unwrap();
                proposals += usize::from(message.decode().unwrap().get_msg_type() == MessageType::MsgPropose);
                deliver_after_read_index(&mut cluster, message);
            }
        }
    };
    assert_eq!(contexts.len(), 4);
    assert_eq!(configurations.len(), 3);
    eprintln!(
        "cuts={fence_cuts:03b} stop={stop:?} configurations={configurations:?} reads={} probes={probes} proposals={proposals} installs={} outcome={outcome:?}",
        contexts.len(),
        fixture.owner.owner_applies(),
    );
    if matches!(stop, TesterInitialStop::Store) {
        assert_eq!(outcome, Ok(ClientResponse::Stored));
        assert_eq!(proposals, 1);
        assert_eq!(fixture.owner.owner_applies(), 1);
        let after = entry.owner.raft.partition_snapshot().unwrap();
        assert_eq!(after.commit_index, before.commit_index + 1);
        let prefix = after.value_prefixes[&fixture.partition];
        fixture.owner.assert_put_history(prefix, &[b"tester"]);
        fixture.transport.replicas[0].assert_put_history(prefix, &[b"tester"]);
    } else {
        assert_eq!(proposals, 0);
        assert_untouched(&fixture, &images);
        if matches!(stop, TesterInitialStop::DeadlineWhileReading) {
            // PLAN-019 already fixes this answer for an unfinished initial read.
            assert_eq!(outcome.unwrap_err().code, ClientErrorCode::DeadlineExceeded);
        } else {
            assert_eq!(outcome, Err(before_apply()));
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_tester_other_partition_during_fresh_read() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    let entry = Entry::new(backend);
    let original = entry.placement(fixture.partition);
    let (ns, _) = parts();
    let (other, key) = (0..4096)
        .find_map(|index| {
            let key = StructuredKey::new(vec![format!("independent-{index}")]).unwrap();
            let partition =
                entry
                    .owner
                    .replica
                    .route_partition(entry.identity.tenant(), &ns, &key)?;
            let placement = entry.placement(partition);
            (partition != fixture.partition
                && placement.primary == original.primary
                && placement.backups == original.backups
                && !entry
                    .owner
                    .raft
                    .partition_snapshot()
                    .unwrap()
                    .value_prefixes
                    .contains_key(&partition))
            .then_some((placement, key))
        })
        .expect("another partition with the same replicas and an empty journal");
    let deadline = Instant::now() + BUDGET;
    let mut first = Box::pin(entry.dispatch(
        Origin::Unarmed,
        &original,
        ClientRequestEnvelope::new("tester-held", put(b"held")),
        deadline,
    ));
    let (_, stale) = hold_round(&mut cluster, first.as_mut(), &mut messages, false).await;
    cluster.propose_remove_voter(1, 3).unwrap();
    cluster.tick_node(1);
    let (fresh_context, fresh) =
        hold_round(&mut cluster, first.as_mut(), &mut messages, false).await;
    let fresh_index = fresh[0].decode().unwrap().index;
    let mut other_put = Box::pin(entry.dispatch(
        Origin::Unarmed,
        &other,
        ClientRequestEnvelope::new(
            "tester-other-put",
            ClientRequest::Put {
                ns: ns.clone(),
                key: key.clone(),
                value: b"other".to_vec(),
                ttl_ms: None,
                dimensions: Vec::new(),
            },
        ),
        deadline,
    ));
    let (context, replies) =
        hold_round(&mut cluster, other_put.as_mut(), &mut messages, false).await;
    assert_ne!(context, fresh_context);
    cluster.drain_until_idle(replies);
    let mut other_proposals = 0;
    let result = loop {
        tokio::select! {
            biased;
            result = other_put.as_mut() => break result,
            message = messages.recv() => {
                let message = message.unwrap();
                other_proposals += usize::from(message.decode().unwrap().get_msg_type() == MessageType::MsgPropose);
                deliver_after_read_index(&mut cluster, message);
            }
        }
    };
    assert_eq!(result, Ok(ClientResponse::Stored));
    assert_eq!(other_proposals, 1);
    assert_eq!(fixture.owner.owner_applies(), 1);
    let view = entry.owner.raft.partition_snapshot().unwrap();
    assert_eq!(view.applied_index, view.commit_index);
    assert!(view.commit_index > fresh_index);
    assert!(view.value_prefixes.contains_key(&other.partition));
    assert!(!view.value_prefixes.contains_key(&fixture.partition));
    let mut other_get = Box::pin(entry.dispatch(
        Origin::Unarmed,
        &other,
        ClientRequestEnvelope::new("tester-other-get", ClientRequest::Get { ns, key }),
        deadline,
    ));
    let (_, replies) = hold_round(&mut cluster, other_get.as_mut(), &mut messages, false).await;
    cluster.drain_until_idle(replies);
    assert_eq!(
        other_get.await,
        Ok(ClientResponse::Value {
            value: Some(b"other".to_vec())
        })
    );
    cluster.drain_until_idle(stale.into_iter().chain(fresh));
    let result = loop {
        tokio::select! {
            result = first.as_mut() => break result,
            message = messages.recv() => deliver_after_read_index(&mut cluster, message.unwrap()),
        }
    };
    assert_eq!(result, Ok(ClientResponse::Stored));
    assert_eq!(fixture.owner.owner_applies(), 2);
    eprintln!(
        "other partition stored and read at commit={} while original ReadIndex index={} was held",
        view.commit_index, fresh_index
    );
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_read_survives_two_configurations() {
    initial_cut(InitialCut::TwoConfigurations).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_leader_transfer_retires_first_read() {
    initial_leader_transfer(false, 1).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_leader_transfer_cannot_restore_revoked_watch() {
    initial_leader_transfer(true, 1).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_leader_transfer_covers_zero_and_two_backups() {
    for backups in [0, 2] {
        initial_leader_transfer(false, backups).await;
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum InitialRouteHistory {
    JointWhileWaiting,
    SeparateCuts,
    BeforeFirstRead,
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_read_observes_membership_and_joint_history() {
    use hydracache::ClusterControlPlane;
    use InitialRouteHistory::*;

    for history in [JointWhileWaiting, SeparateCuts, BeforeFirstRead] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let entry = Entry::new(backend);
        let route = entry.placement(fixture.partition);
        let original = journal_images(&fixture);
        let deadline = Instant::now() + BUDGET;
        let reached = Arc::new(tokio::sync::Notify::new());
        let resume = Arc::new(tokio::sync::Notify::new());
        let mut attempt = std::pin::pin!(PUT_ROUTE_TEST_GATE.scope(
            (reached.clone(), resume.clone(), false),
            entry.dispatch(
                Origin::Unarmed,
                &route,
                ClientRequestEnvelope::new("initial-route-history", put(b"first")),
                deadline
            ),
        ));
        tokio::select! {
            result = attempt.as_mut() => panic!("completed before registration: {result:?}"),
            () = reached.notified() => {},
        }
        let mut contexts = std::collections::BTreeSet::new();
        let mut old = Vec::new();
        if history == JointWhileWaiting {
            resume.notify_one();
            let (context, replies) =
                hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
            assert!(contexts.insert(context));
            old.extend(replies);
        }
        if history == BeforeFirstRead {
            start_wave(&mut cluster, &fixture.owner, unrelated);
            cancel_wave(&mut cluster, entry.placement(fixture.partition).epoch);
            cluster.propose_remove_voter(1, 3).unwrap();
            cluster.propose_add_voter(1, 3).unwrap();
            cluster.tick_node(1);
            resume.notify_one();
        } else {
            let leader = cluster.node(1);
            let snapshot = leader.partition_snapshot().unwrap();
            let leaving = snapshot
                .members
                .iter()
                .find(|member| {
                    member.node_id != route.primary.node
                        && route.backups.iter().all(|role| role.node != member.node_id)
                })
                .unwrap();
            let mut leave = std::pin::pin!(leader.leave(&leaving.node_id, leaving.generation));
            assert!(futures_util::poll!(leave.as_mut()).is_pending());
            cluster.drain_until_idle(leader.take_outbound_messages());
            cluster.tick_node(1);
            leave.await.unwrap();
            let after = entry.placement(fixture.partition);
            assert_eq!(after.epoch.value(), route.epoch.value() + 1);
            assert_eq!(
                (&after.primary, &after.backups),
                (&route.primary, &route.backups)
            );
            if history == SeparateCuts {
                resume.notify_one();
                let (context, replies) =
                    hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
                assert!(contexts.insert(context));
                old.extend(replies);
            }
            cluster.request_leadership_transfer(1, 3).unwrap();
            cluster.tick_node(3);
            if history == SeparateCuts {
                let (context, replies) =
                    hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
                assert!(contexts.insert(context));
                old.extend(replies);
                cluster.propose_remove_voter(3, 1).unwrap();
                cluster.tick_node(3);
            } else {
                enter_joint_without(&mut cluster, 1);
                assert!(futures_util::poll!(attempt.as_mut()).is_pending());
                assert!(messages.try_recv().is_err());
                assert_untouched(&fixture, &original);
                apply_test_configuration(
                    &mut cluster,
                    raft::eraftpb::ConfChangeV2 {
                        context: b"leave".to_vec(),
                        ..Default::default()
                    },
                );
            }
        }
        let (context, replies) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert!(contexts.insert(context));
        assert_eq!(
            contexts.len(),
            match history {
                JointWhileWaiting => 2,
                SeparateCuts => 3,
                BeforeFirstRead => 1,
            }
        );
        cluster.drain_until_idle(old);
        assert_untouched(&fixture, &original);
        cluster.drain_until_idle(replies);
        let mut proposals = 0;
        let result = loop {
            tokio::select! {
                biased;
                result = attempt.as_mut() => break result,
                Some(packet) = messages.recv() => {
                    proposals += usize::from(packet.decode().unwrap().get_msg_type() == MessageType::MsgPropose);
                    deliver_after_read_index(&mut cluster, packet);
                }
            }
        };
        assert_eq!(result, Ok(ClientResponse::Stored), "{history:?}");
        assert_eq!(proposals, 1);
        assert_eq!(fixture.owner.owner_applies(), 1);
        assert_eq!(fixture.transport.replicas[0].replica_applies(), 1);
        assert_eq!(fixture.version(), 1);
        assert!(Instant::now() < deadline);
        eprintln!(
            "{history:?} Q={} Install=1 Apply=1 Propose=1 Stored",
            contexts.len()
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_leader_gap_other_registration_preserves_term_leader() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    let entry = Entry::new(backend);
    let route = entry.placement(fixture.partition);
    let original = journal_images(&fixture);
    let term = entry.owner.raft.snapshot().term;
    let deadline = Instant::now() + BUDGET;
    let mut attempt = std::pin::pin!(entry.dispatch(
        Origin::Unarmed,
        &route,
        ClientRequestEnvelope::new("same-term-leader", put(b"first")),
        deadline,
    ));
    let (_, late) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    lose_initial_leader(&entry.owner.raft);
    let other = (0..271)
        .map(PartitionId::new)
        .filter(|partition| *partition != fixture.partition)
        .find(|&partition| entry.placement(partition).primary == route.primary)
        .unwrap();
    let (_, watch, leader) = entry.owner.watch_initial_put_route(other).unwrap();
    assert!(watch.is_some());
    assert_eq!(leader, 0);
    let mut heartbeat = raft::eraftpb::Message {
        from: 3,
        to: 2,
        term,
        ..Default::default()
    };
    heartbeat.set_msg_type(MessageType::MsgHeartbeat);
    entry
        .owner
        .raft
        .step(RaftWireMessage::encode(&heartbeat).unwrap())
        .unwrap();
    assert_eq!(entry.owner.raft.leader_id(), Some(3));
    cluster.drain_until_idle(late);
    tokio::select! {
        biased;
        result = attempt.as_mut() => assert_eq!(result, Err(crate::imap_owner_read::unavailable())),
        packet = messages.recv() => panic!("a different leader of the same term issued a read: {packet:?}"),
    }
    assert_untouched(&fixture, &original);
    assert!(Instant::now() < deadline);
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_leader_waits_through_elections_for_current_term_commit() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    let entry = Entry::new(backend);
    let route = entry.placement(fixture.partition);
    let original = journal_images(&fixture);
    lose_initial_leader(&entry.owner.raft);
    let deadline = Instant::now() + BUDGET;
    let mut attempt = std::pin::pin!(entry.dispatch(
        Origin::Unarmed,
        &route,
        ClientRequestEnvelope::new("initial-uncommitted-term", put(b"first")),
        deadline,
    ));
    assert!(futures_util::poll!(attempt.as_mut()).is_pending());
    cluster.request_leadership_transfer(1, 3).unwrap();
    cluster.tick_node(3);
    assert_eq!(entry.owner.raft.leader_id(), Some(3));
    let old = entry.owner.raft.partition_snapshot().unwrap();
    cluster.filters().add_filter(
        RaftPacketFilter::new()
            .to(2)
            .message_type(MessageType::MsgAppendResponse)
            .action(RaftFilterAction::Hold),
    );
    cluster.request_leadership_transfer(3, 2).unwrap();
    assert_eq!(entry.owner.raft.leader_id(), Some(2));
    let uncommitted = entry.owner.raft.partition_snapshot().unwrap();
    assert_eq!(uncommitted.term, old.term + 1);
    assert_eq!(uncommitted.commit_index, old.commit_index);
    tokio::time::advance(Duration::from_millis(6)).await;
    assert!(futures_util::poll!(attempt.as_mut()).is_pending());
    assert!(messages.try_recv().is_err());
    assert_untouched(&fixture, &original);
    assert_held_lane(&fixture);
    let acknowledgements = cluster.filters().release_held();
    assert!(!acknowledgements.is_empty());
    cluster.filters().recover();
    cluster.drain_until_idle(acknowledgements);
    cluster.tick_node(2);
    let current = entry.owner.raft.partition_snapshot().unwrap();
    assert!(current.commit_index > uncommitted.commit_index);
    let (_, quorum) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, true).await;
    cluster.drain_until_idle(quorum);
    let outcome = loop {
        tokio::select! {
            biased;
            result = attempt.as_mut() => break result,
            message = messages.recv() => deliver_after_read_index(&mut cluster, message.unwrap()),
        }
    };
    assert_eq!(outcome, Ok(ClientResponse::Stored));
    assert_eq!(
        entry.owner.raft.partition_snapshot().unwrap().commit_index,
        current.commit_index + 1
    );
    assert_eq!(fixture.owner.owner_applies(), 1);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 1);
    assert!(Instant::now() < deadline);
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum AfterInitialRefresh {
    Retain,
    Confirm,
    Reinstall,
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_leader_transfer_flows_into_installed_put_authority() {
    for action in [
        AfterInitialRefresh::Retain,
        AfterInitialRefresh::Confirm,
        AfterInitialRefresh::Reinstall,
    ] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let entry = Entry::new(backend);
        let route = entry.placement(fixture.partition);
        let deadline = Instant::now() + BUDGET;
        let attempt = entry.dispatch(
            Origin::Unarmed,
            &route,
            ClientRequestEnvelope::new("initial-and-installed", put(b"first")),
            deadline,
        );
        #[cfg(feature = "od7-read-trace")]
        let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
        #[cfg(feature = "od7-read-trace")]
        let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
        #[cfg(feature = "od7-read-trace")]
        let attempt = put_path::CAPTURE.scope(
            capture,
            crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, attempt),
        );
        let mut attempt = std::pin::pin!(attempt);
        let images = journal_images(&fixture);
        let (first, late) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        cluster.request_leadership_transfer(1, 3).unwrap();
        cluster.tick_node(3);
        let (second, replies) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert_ne!(first, second);
        cluster.drain_until_idle(late);
        assert_untouched(&fixture, &images);
        let retain = action == AfterInitialRefresh::Retain;
        if retain {
            fixture.transport.hold_ack.store(true, Ordering::Release);
        }
        cluster.drain_until_idle(replies);
        let mut proposals = 0;
        if retain {
            tokio::select! {
                result = attempt.as_mut() => panic!("finished before first ACK: {result:?}"),
                entered = fixture.transport.entered.acquire() => entered.unwrap().forget(),
            }
            cluster.request_leadership_transfer(3, 1).unwrap();
            cluster.tick_node(1);
            fixture.transport.hold_ack.store(false, Ordering::Release);
            fixture.transport.release.add_permits(1);
        } else {
            let proposal = tokio::select! {
                biased;
                result = attempt.as_mut() => panic!("finished before proposal: {result:?}"),
                packet = messages.recv() => packet.unwrap(),
            };
            assert_eq!(
                proposal.decode().unwrap().get_msg_type(),
                MessageType::MsgPropose
            );
            proposals += 1;
            if action == AfterInitialRefresh::Confirm {
                cluster.drain_until_idle([proposal]);
                cluster.tick_node(3);
                assert_eq!(fixture.version(), 1);
                start_wave(&mut cluster, &fixture.owner, unrelated);
            } else {
                start_wave(&mut cluster, &fixture.owner, unrelated);
                cluster.drain_until_idle([proposal]);
                assert_eq!(fixture.version(), 0);
            }
        }
        let (third, latest) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert_ne!(first, third);
        assert_ne!(second, third);
        cluster.drain_until_idle(latest);
        let reply = loop {
            tokio::select! {
                biased;
                result = attempt.as_mut() => break result,
                Some(packet) = messages.recv() => {
                    proposals += usize::from(packet.decode().unwrap().get_msg_type() == MessageType::MsgPropose);
                    deliver_after_read_index(&mut cluster, packet);
                }
            }
        };
        let installs = 1 + u64::from(action == AfterInitialRefresh::Reinstall);
        let acks = 1 + usize::from(action != AfterInitialRefresh::Confirm);
        assert_eq!(reply, Ok(ClientResponse::Stored), "{action:?}");
        assert_eq!(fixture.owner.owner_applies(), installs);
        assert_eq!(fixture.transport.acks.lock().unwrap().len(), acks);
        assert_eq!(proposals, installs as usize);
        assert_eq!(fixture.version(), 1);
        assert!(Instant::now() < deadline);
        #[cfg(feature = "od7-read-trace")]
        if retain {
            capture_initial_m3(
                "InitialTransferThenRetain",
                &paths.try_recv().unwrap(),
                &mut reads,
            );
        }
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_two_authority_waits_end_after_elections() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    let entry = Entry::new(backend);
    let route = entry.placement(fixture.partition);
    let original = journal_images(&fixture);
    lose_initial_leader(&entry.owner.raft);
    let deadline = Instant::now() + BUDGET;
    let attempt = entry.dispatch(
        Origin::Unarmed,
        &route,
        ClientRequestEnvelope::new("initial-two-waits", put(b"first")),
        deadline,
    );
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let attempt = put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, attempt),
    );
    let mut attempt = std::pin::pin!(attempt);
    assert!(futures_util::poll!(attempt.as_mut()).is_pending());
    assert!(messages.try_recv().is_err());
    cluster.tick_node(1);
    let (_, late) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    for (from, to) in [(1, 3), (3, 1)] {
        cluster.request_leadership_transfer(from, to).unwrap();
        cluster.tick_node(to);
        assert_eq!(entry.owner.raft.leader_id(), Some(to));
    }
    cluster.drain_until_idle(late);
    lose_initial_leader(&entry.owner.raft);
    assert!(futures_util::poll!(attempt.as_mut()).is_pending());
    assert!(messages.try_recv().is_err());
    tokio::time::advance(deadline - Instant::now() + Duration::from_micros(450)).await;
    assert_eq!(
        attempt.as_mut().await.unwrap_err().code,
        ClientErrorCode::DeadlineExceeded
    );
    assert!(Instant::now() > deadline);
    assert!(messages.try_recv().is_err());
    assert_untouched(&fixture, &original);
    #[cfg(feature = "od7-read-trace")]
    capture_initial_m3(
        "InitialTwoWaitsDeadline",
        &paths.try_recv().unwrap(),
        &mut reads,
    );
}

#[tokio::test(start_paused = true)]
#[cfg(feature = "od7-read-trace")]
async fn plan027_initial_round3_deadline_rows() {
    for (case, transfer, fence) in [
        ("InitialQuorumDeadline", false, false),
        ("InitialElectionQuorumDeadline", true, false),
        ("InitialFenceLeaderDeadline", false, true),
    ] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            ..
        } = Group::new().await;
        let entry = Entry::new(backend);
        let route = entry.placement(fixture.partition);
        let images = journal_images(&fixture);
        let deadline = Instant::now() + BUDGET;
        let reached = Arc::new(tokio::sync::Notify::new());
        let resume = Arc::new(tokio::sync::Notify::new());
        let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
        let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
        let mut attempt = std::pin::pin!(put_path::CAPTURE.scope(
            capture,
            crate::imap_owner_read::m3_read_trace::CAPTURE.scope(
                capture_reads,
                PUT_ROUTE_TEST_GATE.scope(
                    (reached.clone(), resume.clone(), fence),
                    entry.dispatch(
                        Origin::Unarmed,
                        &route,
                        ClientRequestEnvelope::new(case, put(b"first")),
                        deadline,
                    ),
                ),
            ),
        ));
        tokio::select! {
            outcome = attempt.as_mut() => panic!("completed before first Q: {outcome:?}"),
            () = reached.notified() => {}
        }
        if transfer {
            cluster.request_leadership_transfer(1, 3).unwrap();
            cluster.tick_node(3);
            assert_eq!(entry.owner.raft.leader_id(), Some(3));
        }
        resume.notify_one();
        let (_, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        if fence {
            cluster.drain_until_idle(replies);
            tokio::select! {
                outcome = attempt.as_mut() => panic!("completed before fence: {outcome:?}"),
                () = reached.notified() => {}
            }
            lose_initial_leader(&entry.owner.raft);
            resume.notify_one();
            assert!(futures_util::poll!(attempt.as_mut()).is_pending());
        }
        tokio::time::advance(deadline - Instant::now() + Duration::from_micros(450)).await;
        assert_eq!(
            attempt.as_mut().await.unwrap_err().code,
            ClientErrorCode::DeadlineExceeded
        );
        assert!(Instant::now() > deadline);
        assert!(messages.try_recv().is_err());
        assert_untouched(&fixture, &images);
        capture_initial_m3(case, &paths.try_recv().unwrap(), &mut reads);
    }
}

#[tokio::test(start_paused = true)]
#[cfg(feature = "od7-read-trace")]
async fn plan027_initial_round3_stage_rows() {
    for (authority, wait) in [
        ("Stable", false),
        ("Joint", true),
        ("Election", false),
        ("Restored", true),
    ] {
        for stage in [
            "BeforeQ",
            "Quorum",
            "PendingRetired",
            "PendingWait",
            "FenceRemoved",
            "FenceDeadline",
            "FenceRefresh",
            "FenceWait",
            "Readiness",
            "Prepare",
            "Install",
            "ReuseRefused",
            "Predecessor",
            "PredecessorDeadline",
            "PredecessorUnready",
        ] {
            if (stage == "ReuseRefused" && authority == "Stable")
                || (stage == "FenceRemoved" && authority != "Stable")
                || (stage == "PredecessorUnready" && authority != "Joint")
            {
                continue;
            }
            let mut group = Group::new().await;
            group.pin_original_placement();
            let Group {
                mut cluster,
                fixture,
                backend,
                mut messages,
                ..
            } = group;
            let entry = Entry::new(backend);
            let route = entry.placement(fixture.partition);
            let deadline = Instant::now() + BUDGET;
            let predecessor = matches!(
                stage,
                "Predecessor" | "PredecessorDeadline" | "PredecessorUnready"
            );
            if stage == "ReuseRefused" {
                abandon_round3_pending(
                    &entry,
                    &route,
                    &mut cluster,
                    &mut messages,
                    deadline,
                    b"first",
                )
                .await;
            } else if predecessor {
                abandon_round3_pending(
                    &entry,
                    &route,
                    &mut cluster,
                    &mut messages,
                    deadline,
                    b"earlier",
                )
                .await;
            }
            let images = journal_images(&fixture);
            if authority == "Restored" {
                lose_initial_leader(&entry.owner.raft);
            }
            let case = format!("InitialRound3{authority}{stage}");
            let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
            let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
            let reached = Arc::new(tokio::sync::Notify::new());
            let resume = Arc::new(tokio::sync::Notify::new());
            let mut attempt = std::pin::pin!(put_path::CAPTURE.scope(
                capture,
                crate::imap_owner_read::m3_read_trace::CAPTURE.scope(
                    capture_reads,
                    PUT_ROUTE_TEST_GATE.scope(
                        (reached.clone(), resume.clone(), true),
                        entry.dispatch(
                            Origin::Unarmed,
                            &route,
                            ClientRequestEnvelope::new(&case, put(b"first")),
                            deadline,
                        ),
                    ),
                ),
            ));
            tokio::select! {
                outcome = attempt.as_mut() => panic!("{case} completed before Q: {outcome:?}"),
                () = reached.notified() => {}
            }
            if authority == "Joint" {
                tester_enter_joint(&mut cluster);
            } else if authority == "Election" {
                cluster.request_leadership_transfer(1, 3).unwrap();
                cluster.tick_node(3);
            }
            if stage == "BeforeQ" && !wait {
                tokio::time::advance(deadline - Instant::now()).await;
                resume.notify_one();
                assert_eq!(
                    attempt.as_mut().await.unwrap_err().code,
                    ClientErrorCode::DeadlineExceeded,
                    "{case}"
                );
                assert!(messages.try_recv().is_err(), "{case}");
                assert_untouched(&fixture, &images);
                capture_initial_m3(&case, &paths.try_recv().unwrap(), &mut reads);
                continue;
            }
            resume.notify_one();
            if wait {
                assert!(futures_util::poll!(attempt.as_mut()).is_pending(), "{case}");
                assert!(messages.try_recv().is_err(), "{case}");
                if stage == "BeforeQ" {
                    if authority == "Restored" {
                        cluster.tick_node(1);
                        lose_initial_leader(&entry.owner.raft);
                    }
                    tokio::time::advance(deadline - Instant::now() + Duration::from_micros(450))
                        .await;
                    assert_eq!(
                        attempt.as_mut().await.unwrap_err().code,
                        ClientErrorCode::DeadlineExceeded,
                        "{case}"
                    );
                    assert_untouched(&fixture, &images);
                    capture_initial_m3(&case, &paths.try_recv().unwrap(), &mut reads);
                    continue;
                }
                if authority == "Joint" {
                    apply_test_configuration(
                        &mut cluster,
                        raft::eraftpb::ConfChangeV2 {
                            context: b"leave".to_vec(),
                            ..Default::default()
                        },
                    );
                    if predecessor && stage != "PredecessorUnready" {
                        cluster.propose_add_voter(1, 3).unwrap();
                        cluster.tick_node(1);
                    }
                } else {
                    cluster.tick_node(1);
                }
                tokio::time::advance(Duration::from_millis(6)).await;
            }
            let (_, replies) =
                hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
            let leader = entry.owner.raft.leader_id().unwrap();
            if matches!(stage, "Quorum" | "PendingRetired" | "PendingWait") {
                if stage == "PendingRetired" {
                    cluster.propose_remove_voter(leader, 2).unwrap();
                    cluster.tick_node(leader);
                    assert_eq!(
                        attempt.as_mut().await,
                        Err(crate::imap_owner_read::unavailable()),
                        "{case}"
                    );
                } else {
                    if stage == "PendingWait" {
                        lose_initial_leader(&entry.owner.raft);
                        assert!(futures_util::poll!(attempt.as_mut()).is_pending(), "{case}");
                    }
                    tokio::time::advance(deadline - Instant::now() + Duration::from_micros(450))
                        .await;
                    assert_eq!(
                        attempt.as_mut().await.unwrap_err().code,
                        ClientErrorCode::DeadlineExceeded,
                        "{case}"
                    );
                }
            } else {
                let lane = fixture.owner.lane(fixture.partition).unwrap();
                let readiness = (stage == "Readiness").then(|| lane.storage.try_lock().unwrap());
                cluster.drain_until_idle(replies);
                tokio::select! {
                    outcome = attempt.as_mut() => panic!("{case} completed before prepare: {outcome:?}"),
                    () = reached.notified() => {}
                }
                drop(readiness);
                let prepare = (stage == "Prepare").then(|| lane.storage.try_lock().unwrap());
                if stage == "FenceWait" {
                    lose_initial_leader(&entry.owner.raft);
                } else if stage == "FenceRemoved" {
                    let removal = cluster.node(leader).request_remove_voter(leader).unwrap();
                    cluster.drain_until_idle(removal);
                    cluster.tick_node(leader);
                } else if stage == "FenceRefresh" {
                    let other = if leader == 1 { 3 } else { 1 };
                    if authority == "Joint" {
                        cluster.propose_add_voter(leader, other).unwrap();
                    } else {
                        cluster.propose_remove_voter(leader, other).unwrap();
                    }
                    cluster.tick_node(leader);
                } else if stage == "FenceDeadline" {
                    tokio::time::advance(deadline - Instant::now()).await;
                }
                resume.notify_one();
                if matches!(stage, "FenceWait" | "FenceRemoved") {
                    assert!(futures_util::poll!(attempt.as_mut()).is_pending(), "{case}");
                    tokio::time::advance(deadline - Instant::now() + Duration::from_micros(450))
                        .await;
                    assert_eq!(
                        attempt.as_mut().await.unwrap_err().code,
                        ClientErrorCode::DeadlineExceeded,
                        "{case}"
                    );
                    assert_untouched(&fixture, &images);
                    capture_initial_m3(&case, &paths.try_recv().unwrap(), &mut reads);
                    continue;
                } else if stage == "FenceRefresh" {
                    let (_, replacement) =
                        hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
                    cluster.drain_until_idle(replacement);
                    tokio::select! {
                        outcome = attempt.as_mut() => panic!("{case} completed before replacement fence: {outcome:?}"),
                        () = reached.notified() => {}
                    }
                    resume.notify_one();
                }
                let outcome = loop {
                    tokio::select! {
                        biased;
                        result = attempt.as_mut() => break result,
                        Some(packet) = messages.recv() => {
                            if predecessor {
                                if stage == "PredecessorDeadline" && packet.decode().unwrap().get_msg_type() == MessageType::MsgReadIndex {
                                    tokio::time::advance(deadline - Instant::now()).await;
                                } else {
                                    cluster.drain_until_idle([packet]);
                                }
                            } else {
                                deliver_after_read_index(&mut cluster, packet);
                            }
                        }
                    }
                };
                drop(prepare);
                if matches!(stage, "Install" | "FenceRefresh" | "Predecessor") {
                    assert_eq!(outcome, Ok(ClientResponse::Stored), "{case}");
                    assert_eq!(
                        entry
                            .owner
                            .raft
                            .partition_snapshot()
                            .unwrap()
                            .value_prefixes[&fixture.partition]
                            .version,
                        if predecessor { 2 } else { 1 },
                        "{case}"
                    );
                } else if stage == "PredecessorDeadline" {
                    assert_eq!(
                        outcome.unwrap_err().code,
                        ClientErrorCode::DeadlineExceeded,
                        "{case}"
                    );
                    assert_eq!(
                        entry
                            .owner
                            .raft
                            .partition_snapshot()
                            .unwrap()
                            .value_prefixes[&fixture.partition]
                            .version,
                        1,
                        "{case}"
                    );
                } else {
                    assert_eq!(outcome, Err(before_apply()), "{case}");
                }
            }
            if !predecessor && !matches!(stage, "Install" | "FenceRefresh" | "ReuseRefused") {
                assert_untouched(&fixture, &images);
            } else if stage == "ReuseRefused" {
                assert_eq!(fixture.version(), 0, "{case}");
                assert_eq!(fixture.owner.owner_applies(), 1, "{case}");
            }
            let path = paths.try_recv().unwrap();
            let value = serde_json::to_value(&path).unwrap();
            assert_eq!(
                value["initial_authority_waits"].is_array(),
                wait || stage == "PendingWait",
                "{case}"
            );
            capture_initial_m3(&case, &path, &mut reads);
        }
    }
}

#[tokio::test(start_paused = true)]
#[cfg(feature = "od7-read-trace")]
async fn plan027_initial_round4_prepare_deadline_rows() {
    use super::pending::test_point::{Point, AT};

    for (stage, point) in [
        ("Predecessor", Point::BeforePredecessorPrepare),
        ("Prepare", Point::BeforeSuccessorDecision),
        ("Install", Point::CertifiedSuccessor),
    ] {
        for offset in [0, 1] {
            let Group {
                mut cluster,
                fixture,
                backend,
                mut messages,
                ..
            } = Group::new().await;
            let entry = Entry::new(backend);
            let route = entry.placement(fixture.partition);
            let deadline = Instant::now() + BUDGET;
            abandon_round3_pending(
                &entry,
                &route,
                &mut cluster,
                &mut messages,
                deadline,
                b"earlier",
            )
            .await;
            let case = if point == Point::BeforePredecessorPrepare {
                format!("InitialRound4PredecessorPrepareD{offset}")
            } else {
                format!("InitialRound4Successor{stage}D{offset}")
            };
            let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
            let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
            let target = deadline + Duration::from_nanos(offset);
            let before_deadline = Arc::new(Mutex::new(None));
            let before = before_deadline.clone();
            let fixture = &fixture;
            let owner = fixture.owner.clone();
            let backup = fixture.transport.replicas[0].clone();
            let mut attempt = std::pin::pin!(put_path::CAPTURE.scope(
                capture,
                crate::imap_owner_read::m3_read_trace::CAPTURE.scope(
                    capture_reads,
                    AT.scope(
                        Box::new(move |actual| {
                            if actual == point {
                                assert!(before
                                    .lock()
                                    .unwrap()
                                    .replace([
                                        owner.journal.plan007_image(),
                                        backup.journal.plan007_image(),
                                    ])
                                    .is_none());
                                assert!(Instant::now() < deadline);
                                let mut advance =
                                    std::pin::pin!(tokio::time::advance(target - Instant::now()));
                                let mut cx = std::task::Context::from_waker(
                                    futures_util::task::noop_waker_ref(),
                                );
                                assert!(advance.as_mut().poll(&mut cx).is_pending());
                                assert_eq!(Instant::now(), target);
                            }
                        }),
                        entry.dispatch(
                            Origin::Unarmed,
                            &route,
                            ClientRequestEnvelope::new(&case, put(b"first")),
                            deadline,
                        ),
                    ),
                ),
            ));
            let mut proposals = 0;
            let result = loop {
                tokio::select! {
                    biased;
                    result = attempt.as_mut() => break result,
                    Some(packet) = messages.recv() => {
                        proposals += usize::from(packet.decode().unwrap().get_msg_type() == MessageType::MsgPropose);
                        cluster.drain_until_idle([packet]);
                    }
                }
            };
            assert_eq!(result, Err(before_apply()), "{case}");
            assert_eq!(Instant::now(), target, "{case}");
            let finishes_predecessor = point != Point::BeforePredecessorPrepare;
            assert_eq!(proposals, usize::from(finishes_predecessor), "{case}");
            assert!(messages.try_recv().is_err(), "{case}");
            assert_eq!(
                journal_images(fixture),
                before_deadline.lock().unwrap().take().unwrap(),
                "{case}"
            );
            let snapshot = entry.owner.raft.partition_snapshot().unwrap();
            let prefix = snapshot.value_prefixes.get(&fixture.partition);
            if finishes_predecessor {
                let prefix = *prefix.unwrap();
                assert_eq!(prefix.version, 1, "{case}");
                assert_eq!(
                    fixture.owner.assert_put_history(prefix, &[b"earlier"]),
                    fixture.transport.replicas[0].assert_put_history(prefix, &[b"earlier"]),
                    "{case}"
                );
            } else {
                assert!(prefix.is_none(), "{case}");
            }
            let path = paths.try_recv().unwrap();
            capture_initial_m3(&case, &path, &mut reads);
            if !finishes_predecessor {
                let path = serde_json::to_value(path).unwrap();
                let events = path["events"].as_array().unwrap();
                assert_eq!(
                    events[events.len() - 2]["outcome"],
                    "predecessor_failed",
                    "{case}"
                );
            }
        }
    }
}

#[cfg(feature = "od7-read-trace")]
async fn abandon_round3_pending(
    entry: &Entry,
    route: &PartitionPlacement,
    cluster: &mut RuntimeRaftCluster,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
    deadline: Instant,
    value: &[u8],
) {
    let mut seed = std::pin::pin!(entry.dispatch(
        Origin::Explicit,
        route,
        ClientRequestEnvelope::new("round3-abandoned", put(value)),
        deadline,
    ));
    let (_, replies) = hold_round(cluster, seed.as_mut(), messages, false).await;
    cluster.drain_until_idle(replies);
    let proposal = tokio::select! {
        outcome = seed.as_mut() => panic!("completed before abandonment: {outcome:?}"),
        packet = messages.recv() => packet.unwrap(),
    };
    assert_eq!(
        proposal.decode().unwrap().get_msg_type(),
        MessageType::MsgPropose
    );
}

#[tokio::test(start_paused = true)]
#[cfg(feature = "od7-read-trace")]
async fn plan027_initial_round3_reuses_pending() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    let entry = Entry::new(backend);
    let route = entry.placement(fixture.partition);
    let deadline = Instant::now() + BUDGET;
    abandon_round3_pending(
        &entry,
        &route,
        &mut cluster,
        &mut messages,
        deadline,
        b"first",
    )
    .await;
    let before_install = fixture.owner.owner_applies();
    assert_eq!(before_install, 1);
    assert_eq!(fixture.version(), 0);
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    let mut attempt = std::pin::pin!(put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(
            capture_reads,
            entry.dispatch(
                Origin::Unarmed,
                &route,
                ClientRequestEnvelope::new("round3-reuse", put(b"first")),
                deadline,
            ),
        ),
    ));
    let (_, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    cluster.drain_until_idle(replies);
    let reply = loop {
        tokio::select! {
            biased;
            result = attempt.as_mut() => break result,
            Some(message) = messages.recv() => deliver_after_read_index(&mut cluster, message),
        }
    };
    assert_eq!(reply, Ok(ClientResponse::Stored));
    assert_eq!(fixture.owner.owner_applies(), before_install + 1);
    assert_eq!(fixture.version(), 1);
    let path = paths.try_recv().unwrap();
    let value = serde_json::to_value(&path).unwrap();
    assert_eq!(value["continuity"]["candidate_refusal"], "reused_pending");
    assert!(value["predecessor_read"].is_null());
    capture_initial_m3("InitialReusedPending", &path, &mut reads);
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_leader_gap_waits_on_the_original_deadline() {
    for (restore, issued) in [(true, false), (false, false), (false, true), (true, true)] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            ..
        } = Group::new().await;
        let entry = Entry::new(backend);
        let original = entry.placement(fixture.partition);
        let images = journal_images(&fixture);
        if !issued {
            lose_initial_leader(&entry.owner.raft);
        }
        let start = Instant::now();
        let deadline = start + BUDGET;
        let attempt = entry.dispatch(
            Origin::Unarmed,
            &original,
            ClientRequestEnvelope::new("initial-leader-gap", put(b"first")),
            deadline,
        );
        #[cfg(feature = "od7-read-trace")]
        let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
        #[cfg(feature = "od7-read-trace")]
        let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
        #[cfg(feature = "od7-read-trace")]
        let attempt = put_path::CAPTURE.scope(
            capture,
            crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, attempt),
        );
        let mut attempt = std::pin::pin!(attempt);
        let first = if issued {
            let (context, pending) =
                hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
            #[cfg(feature = "od7-read-trace")]
            if !restore {
                capture_round3_contender(
                    &entry,
                    &original,
                    deadline,
                    "InitialRound3BusyWithLeader",
                    true,
                )
                .await;
            }
            lose_initial_leader(&entry.owner.raft);
            Some((context, pending))
        } else {
            None
        };
        assert!(futures_util::poll!(attempt.as_mut()).is_pending());
        assert_held_lane(&fixture);
        assert!(fixture
            .owner
            .lane(fixture.partition)
            .unwrap()
            .storage
            .try_lock()
            .is_ok());
        assert!(messages.try_recv().is_err());
        assert_eq!(fixture.transport.probe_calls.load(Ordering::Relaxed), 0);
        assert_untouched(&fixture, &images);
        let competing = entry.dispatch(
            Origin::Unarmed,
            &original,
            ClientRequestEnvelope::new("initial-leader-gap-contender", put(b"second")),
            deadline,
        );
        // Admission remains nonblocking while the first call holds the writer.
        #[cfg(feature = "od7-read-trace")]
        if !issued && !restore {
            capture_round3_contender(
                &entry,
                &original,
                deadline,
                "InitialLeaderGapContender",
                false,
            )
            .await;
        } else {
            assert_eq!(competing.await, Err(before_apply()));
        }
        #[cfg(not(feature = "od7-read-trace"))]
        assert_eq!(competing.await, Err(before_apply()));
        if !restore {
            let before = deadline - Duration::from_nanos(1);
            tokio::time::advance(before - Instant::now()).await;
            assert!(futures_util::poll!(attempt.as_mut()).is_pending());
            tokio::time::advance(Duration::from_nanos(1)).await;
            assert_eq!(
                attempt.as_mut().await.unwrap_err().code,
                ClientErrorCode::DeadlineExceeded
            );
            assert!(messages.try_recv().is_err());
            assert_untouched(&fixture, &images);
            #[cfg(feature = "od7-read-trace")]
            capture_initial_m3(
                if issued {
                    "InitialRetiredLeaderDeadline"
                } else {
                    "InitialAbsentLeaderDeadline"
                },
                &paths.try_recv().unwrap(),
                &mut reads,
            );
            continue;
        }
        tokio::time::advance(Duration::from_millis(5)).await;
        assert!(futures_util::poll!(attempt.as_mut()).is_pending());
        cluster.tick_node(1);
        assert_eq!(entry.owner.raft.leader_id(), Some(1));
        let (context, replies) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        if let Some((old, late)) = first {
            assert_ne!(context, old);
            cluster.drain_until_idle(late);
            assert_untouched(&fixture, &images);
        }
        cluster.drain_until_idle(replies);
        let mut proposals = 0;
        let result = loop {
            tokio::select! {
                biased;
                result = attempt.as_mut() => break result,
                Some(packet) = messages.recv() => {
                    proposals += usize::from(packet.decode().unwrap().get_msg_type() == MessageType::MsgPropose);
                    deliver_after_read_index(&mut cluster, packet);
                }
            }
        };
        assert_eq!(result, Ok(ClientResponse::Stored));
        assert_eq!(proposals, 1);
        assert_eq!(fixture.owner.owner_applies(), 1);
        assert_eq!(fixture.transport.replicas[0].replica_applies(), 1);
        assert_eq!(fixture.version(), 1);
        assert!(Instant::now() < deadline);
        #[cfg(feature = "od7-read-trace")]
        capture_initial_m3(
            if issued {
                "InitialSameTermLeaderRestored"
            } else {
                "InitialAbsentLeaderRestored"
            },
            &paths.try_recv().unwrap(),
            &mut reads,
        );
    }
}

#[cfg(feature = "od7-read-trace")]
async fn capture_round3_contender(
    entry: &Entry,
    route: &PartitionPlacement,
    deadline: Instant,
    case: &str,
    enters_owner: bool,
) {
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    let outcome = put_path::CAPTURE
        .scope(
            capture,
            crate::imap_owner_read::m3_read_trace::CAPTURE.scope(
                capture_reads,
                entry.dispatch(
                    Origin::Unarmed,
                    route,
                    ClientRequestEnvelope::new(case, put(b"second")),
                    deadline,
                ),
            ),
        )
        .await;
    assert_eq!(outcome, Err(before_apply()));
    assert!(reads.try_recv().is_err(), "{case}");
    let path = paths.try_recv().ok();
    assert_eq!(path.is_some(), enters_owner, "{case}");
    let captured = serde_json::json!({
        "case": case,
        "partition": route.partition.value(),
        "reads": [],
        "path": path,
    });
    eprintln!("PLAN027_INITIAL_M3 {captured}");
}

async fn initial_leader_transfer(revoke: bool, backups: usize) {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::with_backup_count(backups, |who, config| replica(who, config, scope)).await;
    let entry = Entry::new(backend);
    let placement = entry.placement(fixture.partition);
    if revoke {
        let seed = entry.dispatch(
            Origin::Explicit,
            &placement,
            ClientRequestEnvelope::new("initial-transfer-seed", put(b"seed")),
            Instant::now() + BUDGET,
        );
        let mut seed = std::pin::pin!(seed);
        let result = loop {
            tokio::select! {
                result = seed.as_mut() => break result,
                packet = messages.recv() => cluster.drain_until_idle([packet.unwrap()]),
            }
        };
        assert_eq!(result, Ok(ClientResponse::Stored));
        cluster.tick_node(1);
    }
    let images = || {
        std::iter::once(&fixture.owner)
            .chain(&fixture.transport.replicas)
            .map(|replica| replica.journal.plan007_image())
            .collect::<Vec<_>>()
    };
    let original = images();
    let before_install = fixture.owner.owner_applies();
    let applies = || {
        fixture
            .transport
            .replicas
            .iter()
            .map(|replica| replica.replica_applies())
            .sum::<u64>()
    };
    let before_apply = applies();
    let unchanged = || {
        assert_eq!(images(), original);
        assert_eq!(fixture.owner.owner_applies(), before_install);
        assert_eq!(applies(), before_apply);
    };
    let deadline = Instant::now() + BUDGET;
    let attempt = entry.dispatch(
        Origin::Unarmed,
        &placement,
        ClientRequestEnvelope::new("initial-transfer", put(b"first")),
        deadline,
    );
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let attempt = put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, attempt),
    );
    let mut attempt = std::pin::pin!(attempt);
    let (first, late) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    assert_held_lane(&fixture);
    if revoke {
        start_wave(&mut cluster, &fixture.owner, fixture.partition);
        let epoch = entry.placement(fixture.partition).epoch;
        cancel_wave(&mut cluster, epoch);
        let after = entry.placement(fixture.partition);
        assert_eq!(
            (&after.primary, &after.backups),
            (&placement.primary, &placement.backups)
        );
    }
    cluster.request_leadership_transfer(1, 3).unwrap();
    cluster.tick_node(3);
    assert_eq!(entry.owner.raft.leader_id(), Some(3));
    assert_eq!(entry.owner.raft.partition_snapshot().unwrap().term, 2);
    cluster.drain_until_idle(late);
    unchanged();
    if revoke {
        tokio::select! {
            biased;
            result = attempt.as_mut() => assert!(result.is_err()),
            packet = messages.recv() => panic!("revoked watch issued a packet: {packet:?}"),
        }
        assert!(Instant::now() < deadline);
        unchanged();
        return;
    }
    let (second, fresh) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    assert_ne!(first, second);
    unchanged();
    cluster.drain_until_idle(fresh);
    let mut proposals = 0;
    let reply = loop {
        tokio::select! {
            biased;
            result = attempt.as_mut() => break result,
            Some(packet) = messages.recv() => {
                proposals += usize::from(packet.decode().unwrap().get_msg_type() == MessageType::MsgPropose);
                deliver_after_read_index(&mut cluster, packet);
            }
        }
    };
    assert_eq!(reply, Ok(ClientResponse::Stored));
    assert!(Instant::now() < deadline);
    assert_eq!(proposals, 1);
    assert_eq!(fixture.owner.owner_applies(), 1);
    assert_eq!(applies(), backups as u64);
    assert_eq!(fixture.version(), 1);
    #[cfg(feature = "od7-read-trace")]
    if backups == 1 {
        capture_initial_m3(
            "InitialLeaderTransfer",
            &paths.try_recv().unwrap(),
            &mut reads,
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_fence_reacquires_epoch() {
    initial_cut(InitialCut::FenceEpoch).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_fence_reacquires_configuration() {
    initial_cut(InitialCut::FenceConfiguration).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_refresh_accepts_combined_cut() {
    initial_cut(InitialCut::Combined).await;
    initial_cut_with_backups(InitialCut::Combined, 2).await;
    direct_refresh(false, DirectRefreshCase::ThenEpoch).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_refresh_stops_at_prepare() {
    for advance in [
        RouteAdvance::RefreshedPredecessor,
        RouteAdvance::RefreshedPredecessorCut,
    ] {
        route_advanced_before_issue(false, Origin::Unarmed, advance).await;
    }
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_initial_fence_reauthorizes_before_issuing() {
    initial_cut(InitialCut::FenceRevoked).await;
}

async fn initial_cut(cut: InitialCut) {
    initial_cut_with_backups(cut, 1).await;
}

async fn initial_cut_with_backups(cut: InitialCut, backups: usize) {
    let fence_cut = !matches!(cut, InitialCut::TwoConfigurations);
    let mut group =
        Group::with_backup_count(backups, |who, config| replica(who, config, scope)).await;
    if fence_cut {
        group.pin_original_placement();
    }
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    let entry = Entry::new(backend);
    let original = entry.placement(fixture.partition);
    let images = journal_images(&fixture);
    let deadline = Instant::now() + BUDGET;
    let reached = Arc::new(tokio::sync::Notify::new());
    let resume = Arc::new(tokio::sync::Notify::new());
    let attempt = entry.dispatch(
        Origin::Unarmed,
        &original,
        ClientRequestEnvelope::new("initial-cut", put(b"first")),
        deadline,
    );
    #[cfg(feature = "od7-read-trace")]
    let (replace_profile, profile) = tokio::sync::watch::channel(entry.routed.clone());
    #[cfg(feature = "od7-read-trace")]
    let attempt = crate::imap_hc2_route::ROUTE_PROFILE.scope(profile, attempt);
    #[cfg(feature = "od7-read-trace")]
    let (path_capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (read_capture, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let attempt = put_path::CAPTURE.scope(
        path_capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(read_capture, attempt),
    );
    let attempt = PUT_ROUTE_TEST_GATE.scope((reached.clone(), resume.clone(), fence_cut), attempt);
    let mut attempt = std::pin::pin!(attempt);
    resume.notify_one();
    let (first, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    reached.notified().await;
    let mut late = Vec::new();
    if fence_cut {
        cluster.drain_until_idle(replies);
        tokio::select! {
            outcome = attempt.as_mut() => panic!("completed before first fence: {outcome:?}"),
            () = reached.notified() => {}
        }
        assert_eq!(
            fixture.transport.probe_calls.load(Ordering::Relaxed),
            backups as u64
        );
    } else {
        late.extend(replies);
    }

    if backups == 2 {
        start_wave(&mut cluster, &fixture.owner, unrelated);
    } else if matches!(cut, InitialCut::FenceEpoch | InitialCut::Combined) {
        let leader = cluster.node(1);
        let view = leader.partition_snapshot().unwrap();
        let placement = fixture.owner.placement(&view, unrelated).unwrap();
        let target = view
            .members
            .iter()
            .find(|member| {
                member.node_id != placement.primary.node
                    && member.node_id != placement.backups[0].node
            })
            .unwrap();
        let repair = PartitionReplicaRepair {
            partition: unrelated,
            old_epoch: view.epoch,
            new_epoch: ClusterEpoch::new(view.epoch.value() + 1),
            owner: placement.primary,
            replaced: placement.backups[0].clone(),
            target: PartitionMember {
                node: target.node_id.clone(),
                generation: target.generation,
            },
            required: view.value_prefixes.get(&unrelated).copied(),
            snapshot_digest: [5; 32],
            prior_backups: Some(placement.backups),
            wave: None,
        };
        leader.propose_value_repair(repair.clone()).unwrap();
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(1);
        let repaired = entry.owner.raft.partition_snapshot().unwrap();
        assert_eq!(repaired.value_repairs[&unrelated], repair);
        assert_eq!(repaired.epoch, repair.new_epoch);
        if matches!(cut, InitialCut::Combined) {
            start_wave(&mut cluster, &fixture.owner, unrelated);
            assert_eq!(
                entry.placement(fixture.partition).epoch.value(),
                repair.new_epoch.value() + 1
            );
        }
    }
    if !matches!(cut, InitialCut::FenceEpoch) {
        cluster.propose_remove_voter(1, 3).unwrap();
        cluster.tick_node(1);
        assert_eq!(entry.owner.raft.voter_ids().unwrap(), vec![1, 2]);
    }
    assert_untouched(&fixture, &images);
    tokio::time::advance(Duration::from_millis(1)).await;
    let revoked = {
        #[cfg(feature = "od7-read-trace")]
        {
            matches!(cut, InitialCut::FenceRevoked)
        }
        #[cfg(not(feature = "od7-read-trace"))]
        false
    };
    #[cfg(feature = "od7-read-trace")]
    if revoked {
        replace_profile.send_replace(Arc::new(RoutedValueBackend::new(
            entry.owner.clone(),
            DistributedHc2Config {
                client_cert_sha256: "b".repeat(64),
                ..deadline_profile()
            },
            1024,
        )));
    }
    if fence_cut {
        resume.notify_one();
    }
    let mut contexts = vec![first];
    if !revoked {
        let (second, mut replies) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        contexts.push(second);
        if matches!(cut, InitialCut::TwoConfigurations) {
            late.extend(replies);
            cluster.propose_add_voter(1, 3).unwrap();
            cluster.tick_node(1);
            assert_eq!(entry.owner.raft.voter_ids().unwrap(), vec![1, 2, 3]);
            tokio::time::advance(Duration::from_millis(1)).await;
            let (third, fresh) =
                hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
            contexts.push(third);
            replies = fresh;
        }
        cluster.drain_until_idle(late);
        assert_untouched(&fixture, &images);
        cluster.drain_until_idle(replies);
        if fence_cut {
            tokio::select! {
                outcome = attempt.as_mut() => panic!("completed before the replacement fence: {outcome:?}"),
                () = reached.notified() => {}
            }
            assert_eq!(
                fixture.transport.probe_calls.load(Ordering::Relaxed),
                2 * backups as u64,
                "readiness must be checked again before the replacement fence"
            );
            assert_untouched(&fixture, &images);
        }
        resume.notify_one();
    }
    let before_proposal = entry.owner.raft.partition_snapshot().unwrap();
    let mut proposals = 0;
    let response = loop {
        tokio::select! {
            biased;
            result = attempt.as_mut() => break result,
            Some(message) = messages.recv() => {
                proposals += u64::from(message.decode().unwrap().get_msg_type() == MessageType::MsgPropose);
                deliver_after_read_index(&mut cluster, message);
            }
        }
    };
    assert!(Instant::now() < deadline);
    assert_eq!(
        contexts
            .iter()
            .collect::<std::collections::BTreeSet<_>>()
            .len(),
        contexts.len()
    );
    if revoked {
        assert_eq!(response, Err(crate::imap_owner_read::unavailable()));
        assert_eq!(proposals, 0);
        assert_eq!(fixture.transport.probe_calls.load(Ordering::Relaxed), 1);
        assert_untouched(&fixture, &images);
    } else {
        assert_eq!(response, Ok(ClientResponse::Stored));
        assert_eq!(proposals, 1);
        assert_eq!(
            fixture.transport.probe_calls.load(Ordering::Relaxed),
            if fence_cut { 2 * backups as u64 } else { 0 }
        );
        assert_eq!(fixture.owner.owner_applies(), 1);
        let after = entry.owner.raft.partition_snapshot().unwrap();
        assert_eq!(after.commit_index, before_proposal.commit_index + 1);
        let prefix = after.value_prefixes[&fixture.partition];
        assert_eq!(prefix.epoch, before_proposal.epoch);
        fixture.owner.assert_put_history(prefix, &[b"first"]);
        for replica in &fixture.transport.replicas {
            replica.assert_put_history(prefix, &[b"first"]);
        }
    }
    eprintln!(
        "initial cut contexts={contexts:02x?} proposals={proposals} remaining={:?}",
        deadline - Instant::now()
    );
    #[cfg(feature = "od7-read-trace")]
    {
        let captured = serde_json::json!({
            "case": if backups == 1 { format!("Initial{cut:?}") } else { format!("Initial{cut:?}TwoBackups") },
            "reads": std::iter::from_fn(|| reads.try_recv().ok()).collect::<Vec<_>>(),
            "path": paths.try_recv().unwrap(),
        });
        eprintln!("PLAN027_INITIAL_M3 {captured}");
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_route_advanced_before_initial_issue() {
    route_advanced_before_issue(false, Origin::Unarmed, RouteAdvance::Once).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_route_advanced_before_initial_issue_leader() {
    route_advanced_before_issue(true, Origin::Unarmed, RouteAdvance::Once).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_updated_route_is_rechecked_after_predecessor() {
    route_advanced_before_issue(false, Origin::Unarmed, RouteAdvance::Predecessor).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_route_accepts_observed_epochs_and_configuration() {
    for advance in [
        RouteAdvance::SkippedEpoch,
        RouteAdvance::SkippedEpochWithConfiguration,
        RouteAdvance::SkippedEpochAtFence,
        RouteAdvance::StaleProof,
    ] {
        route_advanced_before_issue(false, Origin::Unarmed, advance).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_route_accepts_one_prior_epoch_then_configuration_refresh() {
    route_advanced_before_issue(false, Origin::Unarmed, RouteAdvance::OnceThenConfiguration).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_explicit_route_never_self_refreshes() {
    route_advanced_before_issue(false, Origin::Explicit, RouteAdvance::Once).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_observed_forwarded_route_reauthorizes_before_issue() {
    route_advanced_before_issue(false, Origin::Forwarded, RouteAdvance::Once).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_route_accepts_observed_term_changes() {
    route_advanced_before_issue(false, Origin::Unarmed, RouteAdvance::ChangedTerm).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_route_update_at_deadline_never_installs() {
    route_advanced_before_issue(false, Origin::Unarmed, RouteAdvance::AtDeadline).await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_route_rechecks_access_before_prepare_and_after_predecessor() {
    for advance in [
        RouteAdvance::RevokedBeforePrepare,
        RouteAdvance::RevokedAfterPredecessor,
    ] {
        route_advanced_before_issue(false, Origin::Unarmed, advance).await;
    }
    route_advanced_before_issue(
        false,
        Origin::Forwarded,
        RouteAdvance::RevokedAfterPredecessor,
    )
    .await;
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RouteAdvance {
    Once,
    OnceThenConfiguration,
    Predecessor,
    PredecessorElection,
    PredecessorThenEpoch,
    PredecessorAcrossEpoch,
    RefreshedPredecessor,
    RefreshedPredecessorCut,
    RefreshedPredecessorDeadline,
    #[cfg(feature = "od7-read-trace")]
    RefreshedPredecessorCoverage,
    #[cfg(feature = "od7-read-trace")]
    LateTraceCompletion,
    ChangedConfiguration,
    LearnedLeader,
    SkippedEpoch,
    SkippedEpochWithConfiguration,
    SkippedEpochAtFence,
    StaleProof,
    ChangedTerm,
    AtDeadline,
    #[cfg(feature = "od7-read-trace")]
    RevokedBeforePrepare,
    #[cfg(feature = "od7-read-trace")]
    RevokedAfterPredecessor,
}

#[tokio::test(start_paused = true)]
async fn plan027_route_update_accepts_voters_changed_before_the_first_proof() {
    // The first ReadIndex is issued after the change, so the new voters confirm it.
    route_advanced_before_issue(false, Origin::Unarmed, RouteAdvance::ChangedConfiguration).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_route_refresh_uses_newly_learned_leader_for_second_read() {
    let Group {
        mut cluster,
        fixture,
        unrelated,
        ..
    } = Group::new().await;
    cluster.restart_node(2).unwrap();
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::attach(
        cluster,
        fixture.partition,
        unrelated,
        |member, replication| replica(member, replication, scope),
    );
    let entry = Entry::new(backend);
    assert_eq!(entry.owner.raft.leader_id(), None);
    let route = entry.placement(fixture.partition);
    let term = entry.owner.raft.partition_snapshot().unwrap().term;
    let images = journal_images(&fixture);
    let deadline = Instant::now() + BUDGET;
    let reached = Arc::new(tokio::sync::Notify::new());
    let resume = Arc::new(tokio::sync::Notify::new());
    let mut attempt = std::pin::pin!(PUT_ROUTE_TEST_GATE.scope(
        (reached.clone(), resume.clone(), false),
        entry.dispatch(
            Origin::Unarmed,
            &route,
            ClientRequestEnvelope::new("leader-before-retry", put(b"second cut")),
            deadline,
        ),
    ));
    tokio::select! {
        result = attempt.as_mut() => panic!("completed before routing gate: {result:?}"),
        () = reached.notified() => {}
    }
    cluster.tick_node(1);
    let learned = entry.owner.raft.partition_snapshot().unwrap();
    assert_eq!((learned.term, learned.epoch), (term, route.epoch));
    assert_eq!(entry.owner.raft.leader_id(), Some(1));
    resume.notify_one();

    let (first, late) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    start_wave(&mut cluster, &fixture.owner, unrelated);
    cluster.drain_until_idle(late);
    let (second, fresh) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    assert_ne!(first, second);
    assert_untouched(&fixture, &images);
    cluster.drain_until_idle(fresh);
    let mut proposals = 0;
    let result = loop {
        tokio::select! {
            biased;
            result = attempt.as_mut() => break result,
            Some(message) = messages.recv() => {
                proposals += usize::from(message.decode().unwrap().get_msg_type() == MessageType::MsgPropose);
                deliver_after_read_index(&mut cluster, message);
            }
        }
    };
    assert_eq!(result, Ok(ClientResponse::Stored));
    assert_eq!(proposals, 1);
    assert_eq!(fixture.owner.owner_applies(), 1);
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 1);
    assert!(Instant::now() < deadline);
}

#[tokio::test(start_paused = true)]
async fn plan027_route_accepts_newly_learned_leader_in_same_term() {
    route_advanced_before_issue(false, Origin::Unarmed, RouteAdvance::LearnedLeader).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_live_watch_replaces_two_retired_initial_proofs() {
    for leader in [false, true] {
        direct_refresh(leader, DirectRefreshCase::ThenEpoch).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_no_second_refresh_after_predecessor() {
    route_advanced_before_issue(false, Origin::Unarmed, RouteAdvance::PredecessorThenEpoch).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_route_never_updates_after_a_predecessor() {
    route_advanced_before_issue(false, Origin::Unarmed, RouteAdvance::PredecessorAcrossEpoch).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_route_refuses_single_mismatches_under_real_fence() {
    for fault in [
        "owner",
        "order",
        "generation",
        "scope",
        "principal",
        "tenant",
    ] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::with_backup_count(2, |member, replication| replica(member, replication, scope))
            .await;
        let entry = Entry::new(backend);
        let original = entry.placement(fixture.partition);
        let term = entry.owner.raft.snapshot().term;
        let expected_scope = entry.routed.event_scope();
        let envelope = ClientRequestEnvelope::new("plan027-mismatch", put(b"first"));
        let mut payload = serde_json::json!({
            "version": 1, "epoch": original.epoch,
            "target": original.primary, "source": original.primary,
            "partition": original.partition, "principal": entry.identity.client_id(),
            "tenant": entry.identity.tenant(), "expires_at_ms": u64::MAX,
            "envelope": envelope,
        });
        let baseline = serde_json::from_value(payload.clone()).unwrap();
        let mut backups = original.backups.clone();
        let mut test_scope = expected_scope;
        match fault {
            "owner" => payload["target"] = serde_json::json!(original.backups[0]),
            "order" => backups.swap(0, 1),
            "generation" => backups[0].generation = backups[0].generation.next(),
            "scope" => test_scope[0] ^= 1,
            "principal" => payload["principal"] = serde_json::json!("unadmitted"),
            "tenant" => payload["tenant"] = serde_json::json!("another-tenant"),
            _ => unreachable!(),
        }
        let call = serde_json::from_value(payload).unwrap();
        let replicas = std::iter::once(&fixture.owner)
            .chain(&fixture.transport.replicas)
            .collect::<Vec<_>>();
        let images = || {
            replicas
                .iter()
                .map(|replica| replica.journal.plan007_image())
                .collect::<Vec<_>>()
        };
        let before = images();
        start_wave(&mut cluster, &fixture.owner, unrelated);
        let advanced = entry.owner.raft.partition_snapshot().unwrap();
        assert_eq!(
            entry.routed.direct_put_refresh_epoch(
                &baseline,
                &original.backups,
                term,
                expected_scope,
                &advanced,
            ),
            Some(advanced.epoch),
        );
        let deadline = Instant::now() + BUDGET;
        let checked = AtomicU64::new(0);
        let attempt = entry.owner.write_at_direct_route(
            entry.identity.tenant(),
            &envelope,
            1024,
            deadline,
            CheckedPutRoute {
                epoch: original.epoch,
                watch: None,
            },
            |view, leader| {
                assert_eq!(view.epoch, advanced.epoch);
                assert_eq!(leader, Some(1));
                checked.fetch_add(1, Ordering::Relaxed);
                entry
                    .routed
                    .direct_put_refresh_epoch(&call, &backups, term, test_scope, view)
            },
        );
        let mut attempt = std::pin::pin!(async { attempt.await.map(|(reply, _)| reply) });
        let (_, proof) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        cluster.drain_until_idle(proof);
        let result = tokio::select! {
            result = attempt.as_mut() => result,
            packet = messages.recv() => panic!("{fault}: unexpected packet {:?}", packet),
        };
        assert_eq!(result, Err(before_apply()), "{fault}");
        assert_eq!(checked.load(Ordering::Relaxed), 1, "{fault}");
        assert_eq!(images(), before, "{fault}");
        assert_eq!(
            entry.owner.raft.partition_snapshot().unwrap().commit_index,
            advanced.commit_index
        );
        assert_eq!(fixture.version(), 0, "{fault}");
        assert_eq!(fixture.owner.owner_applies(), 0, "{fault}");
        assert!(fixture.transport.last.lock().unwrap().is_none(), "{fault}");
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
        eprintln!(
            "PLAN027 tester fault={fault} read_index=1 proposals=0 apply=0 journals_equal=true"
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_first_proof_update_preserves_confirmation() {
    for change_voters in [false, true] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        cluster.request_leadership_transfer(1, 3).unwrap();
        cluster.tick_node(3);
        assert_eq!(cluster.leader_id(), Some(3));
        let entry = Entry::new(backend);
        let route = entry.placement(fixture.partition);
        let images = journal_images(&fixture);
        let (mut proposed, release_reply) = fixture.owner.pause_put_reply();
        let reached = Arc::new(tokio::sync::Notify::new());
        let resume = Arc::new(tokio::sync::Notify::new());
        let deadline = Instant::now() + BUDGET;
        let envelope = ClientRequestEnvelope::new("plan027-confirmation", put(b"first"));
        let attempt = entry.dispatch(Origin::Unarmed, &route, envelope, deadline);
        #[cfg(feature = "od7-read-trace")]
        let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
        #[cfg(feature = "od7-read-trace")]
        let attempt = put_path::CAPTURE.scope(capture, attempt);
        let mut attempt = std::pin::pin!(
            PUT_ROUTE_TEST_GATE.scope((reached.clone(), resume.clone(), false), attempt)
        );
        tokio::select! {
            reply = attempt.as_mut() => panic!("finished before routing checkpoint: {reply:?}"),
            () = reached.notified() => {}
        }
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
        assert_untouched(&fixture, &images);
        start_wave(&mut cluster, &fixture.owner, unrelated);
        let advanced = entry.owner.raft.partition_snapshot().unwrap();
        assert_eq!(advanced.epoch.value(), route.epoch.value() + 1);
        resume.notify_one();
        let (first, response) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        cluster.drain_until_idle(response);
        let prefix = tokio::select! {
            result = attempt.as_mut() => panic!("finished before certificate proposal: {result:?}"),
            prefix = &mut proposed => prefix.unwrap(),
        };
        assert_eq!(prefix.epoch, advanced.epoch);
        assert_eq!(durable_attempt(&fixture, None), prefix);
        let packets = entry.owner.raft.take_outbound_messages();
        assert_eq!(
            packets
                .iter()
                .filter(|packet| {
                    packet.decode().unwrap().get_msg_type() == MessageType::MsgPropose
                })
                .count(),
            1,
        );
        cluster.drain_until_idle(packets);
        cluster.tick_node(3);
        let committed = entry.owner.raft.partition_snapshot().unwrap();
        assert_eq!(committed.commit_index, advanced.commit_index + 1);
        assert_eq!(committed.value_prefixes[&fixture.partition], prefix);
        cancel_wave(&mut cluster, advanced.epoch);
        let confirmation = entry.owner.raft.partition_snapshot().unwrap();
        assert_eq!(confirmation.epoch.value(), prefix.epoch.value() + 1);
        if change_voters {
            cluster.propose_remove_voter(3, 1).unwrap();
            cluster.tick_node(3);
            assert_eq!(entry.owner.raft.voter_ids().unwrap(), vec![2, 3]);
            let current = entry.owner.raft.partition_snapshot().unwrap();
            assert_eq!(
                (current.epoch, current.term),
                (confirmation.epoch, confirmation.term)
            );
        }
        release_reply.send(()).unwrap();
        let (confirm, response) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert_ne!(confirm, first);
        cluster.drain_until_idle(response);
        assert_eq!(attempt.as_mut().await, Ok(ClientResponse::Stored));
        assert!(Instant::now() < deadline);
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
        assert_eq!(fixture.owner.owner_applies(), 1);
        assert_eq!(fixture.transport.acks.lock().unwrap().len(), 1);
        assert_eq!(
            fixture.owner.assert_put_history(prefix, &[b"first"]),
            fixture.transport.replicas[0].assert_put_history(prefix, &[b"first"]),
        );
        #[cfg(feature = "od7-read-trace")]
        {
            let trace = paths.try_recv().unwrap();
            assert_eq!(trace.direct_route_epoch, Some(route.epoch.value()));
            assert_eq!(trace.start_epoch, Some(prefix.epoch.value()));
            assert!(!trace.refreshed);
            assert_eq!(trace.confirmations.len(), 1);
            eprintln!("PLAN027 tester confirmation trace={trace:?}");
        }
        eprintln!(
            "PLAN027 tester changed_voters={change_voters} route={} certificate={} confirmation={} read_index=2 replica_apply=1 proposals=1",
            route.epoch.value(),
            prefix.epoch.value(),
            confirmation.epoch.value(),
        );
    }
}

pub(super) fn cancel_wave(cluster: &mut RuntimeRaftCluster, epoch: ClusterEpoch) {
    let id = cluster.leader_id().unwrap();
    let leader = cluster.node(id);
    leader
        .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
            id: epoch,
            at_epoch: epoch,
        })
        .unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(id);
}

fn set_route_test_learner(cluster: &mut RuntimeRaftCluster, kind: raft::eraftpb::ConfChangeType) {
    use raft::eraftpb::{ConfChangeSingle, ConfChangeV2, Entry, EntryType, Message};
    use raft::protocompat::PbMessageExt;

    let before = cluster.node(2).partition_snapshot().unwrap();
    let mut learner = ConfChangeSingle {
        node_id: 4,
        ..Default::default()
    };
    learner.set_change_type(kind);
    let change = ConfChangeV2 {
        changes: vec![learner],
        ..Default::default()
    };
    let mut entry = Entry {
        data: change.write_to_bytes().unwrap(),
        ..Default::default()
    };
    entry.set_entry_type(EntryType::EntryConfChangeV2);
    let mut message = Message {
        from: 2,
        to: 1,
        entries: vec![entry],
        ..Default::default()
    };
    message.set_msg_type(MessageType::MsgPropose);
    cluster.drain_until_idle(
        cluster
            .node(1)
            .step(RaftWireMessage::encode(&message).unwrap())
            .unwrap(),
    );
    cluster.tick_node(1);
    let after = cluster.node(2).partition_snapshot().unwrap();
    assert_eq!(after.applied_index, before.applied_index + 1);
    assert_eq!(after.epoch, before.epoch);
    assert_eq!(cluster.node(2).voter_ids().unwrap(), vec![1, 2, 3]);
}

async fn route_advanced_before_issue(leader: bool, origin: Origin, advance: RouteAdvance) {
    let group = Group::new().await;
    let group = if advance == RouteAdvance::LearnedLeader {
        let Group {
            mut cluster,
            fixture,
            unrelated,
            ..
        } = group;
        cluster.restart_node(2).unwrap();
        assert_eq!(cluster.node(2).leader_id(), None);
        Group::attach(
            cluster,
            fixture.partition,
            unrelated,
            |member, replication| replica(member, replication, scope),
        )
    } else {
        group
    };
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    if leader {
        cluster.request_leadership_transfer(1, 2).unwrap();
        cluster.tick_node(2);
    }
    let entry = Entry::new(backend);
    let original = entry.placement(fixture.partition);
    let before = entry.owner.raft.partition_snapshot().unwrap();
    let images = journal_images(&fixture);
    let deadline = Instant::now() + BUDGET;
    let chosen = Arc::new(tokio::sync::Notify::new());
    let resume = Arc::new(tokio::sync::Notify::new());
    let envelope = ClientRequestEnvelope::new("route-update", put(b"second"));
    let attempt = entry.dispatch(origin, &original, envelope, deadline);
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let attempt = put_path::CAPTURE.scope(capture, attempt);
    #[cfg(feature = "od7-read-trace")]
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let attempt = crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, attempt);
    #[cfg(feature = "od7-read-trace")]
    let (replace, profile) = tokio::sync::watch::channel(entry.routed.clone());
    #[cfg(feature = "od7-read-trace")]
    let attempt = crate::imap_hc2_route::ROUTE_PROFILE.scope(profile, attempt);
    #[cfg(feature = "od7-read-trace")]
    let attempt =
        put_path::DELAY_COMPLETION.scope(advance == RouteAdvance::LateTraceCompletion, attempt);
    #[cfg(feature = "od7-read-trace")]
    let revoke = || {
        let changed = DistributedHc2Config {
            client_cert_sha256: "b".repeat(64),
            ..deadline_profile()
        };
        let replacement = Arc::new(RoutedValueBackend::new(entry.owner.clone(), changed, 1024));
        assert!(replacement
            .authorize(entry.identity.client_id(), entry.identity.tenant())
            .is_err());
        replace.send_replace(replacement);
    };
    let pause_at_fence = matches!(
        advance,
        RouteAdvance::AtDeadline | RouteAdvance::StaleProof | RouteAdvance::SkippedEpochAtFence
    );
    let mut attempt = std::pin::pin!(
        PUT_ROUTE_TEST_GATE.scope((chosen.clone(), resume.clone(), pause_at_fence), attempt,)
    );
    tokio::select! {
        reply = attempt.as_mut() => panic!("finished before ReadIndex gate: {reply:?}"),
        () = chosen.notified() => {}
    }
    assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
    assert_untouched(&fixture, &images);
    if !matches!(
        advance,
        RouteAdvance::PredecessorAcrossEpoch | RouteAdvance::PredecessorElection
    ) {
        start_wave(&mut cluster, &fixture.owner, unrelated);
    }
    let skipped_epoch = matches!(
        advance,
        RouteAdvance::SkippedEpoch
            | RouteAdvance::SkippedEpochWithConfiguration
            | RouteAdvance::SkippedEpochAtFence
    );
    if skipped_epoch {
        cancel_wave(&mut cluster, entry.placement(fixture.partition).epoch);
    }
    if advance == RouteAdvance::ChangedTerm {
        for (from, to) in [(1, 3), (3, 1)] {
            cluster.request_leadership_transfer(from, to).unwrap();
            cluster.tick_node(to);
            assert_eq!(cluster.leader_id(), Some(to));
        }
    }
    if advance == RouteAdvance::PredecessorElection {
        cluster.request_leadership_transfer(1, 3).unwrap();
        cluster.tick_node(3);
    }
    let advanced = entry.owner.raft.partition_snapshot().unwrap();
    let current = entry.placement(fixture.partition);
    assert_eq!(
        current.epoch.value(),
        original.epoch.value()
            + match advance {
                RouteAdvance::SkippedEpoch
                | RouteAdvance::SkippedEpochWithConfiguration
                | RouteAdvance::SkippedEpochAtFence => 2,
                RouteAdvance::PredecessorAcrossEpoch | RouteAdvance::PredecessorElection => 0,
                _ => 1,
            }
    );
    assert_eq!(current.primary, original.primary);
    assert_eq!(current.backups, original.backups);
    assert_eq!(
        advanced.term > before.term,
        matches!(
            advance,
            RouteAdvance::ChangedTerm | RouteAdvance::PredecessorElection
        )
    );
    assert_eq!(
        cluster.leader_id(),
        Some(if leader {
            2
        } else if advance == RouteAdvance::PredecessorElection {
            3
        } else {
            1
        })
    );
    if advance == RouteAdvance::LearnedLeader {
        assert_eq!(entry.owner.raft.leader_id(), Some(1));
    }

    let predecessor = matches!(
        advance,
        RouteAdvance::Predecessor
            | RouteAdvance::PredecessorElection
            | RouteAdvance::PredecessorThenEpoch
            | RouteAdvance::PredecessorAcrossEpoch
            | RouteAdvance::RefreshedPredecessor
            | RouteAdvance::RefreshedPredecessorCut
            | RouteAdvance::RefreshedPredecessorDeadline
    );
    #[cfg(feature = "od7-read-trace")]
    let predecessor = predecessor || advance == RouteAdvance::RevokedAfterPredecessor;
    #[cfg(feature = "od7-read-trace")]
    let predecessor = predecessor || advance == RouteAdvance::RefreshedPredecessorCoverage;
    if predecessor {
        let earlier = ClientRequestEnvelope::new("abandoned", put(b"first"));
        let mut earlier = Box::pin(entry.dispatch(Origin::Explicit, &current, earlier, deadline));
        let request = next_read_index(earlier.as_mut(), &mut messages).await;
        cluster.drain_until_idle([request]);
        let proposal = tokio::select! {
            reply = earlier.as_mut() => panic!("finished before abandoned proposal: {reply:?}"),
            packet = messages.recv() => packet.unwrap(),
        };
        assert_eq!(
            proposal.decode().unwrap().get_msg_type(),
            MessageType::MsgPropose
        );
        drop(earlier);
        assert_eq!(fixture.owner.owner_applies(), 1);
        assert_eq!(fixture.version(), 0);
    }
    if advance == RouteAdvance::ChangedConfiguration {
        cluster.propose_remove_voter(1, 3).unwrap();
        cluster.tick_node(1);
        let changed = entry.owner.raft.partition_snapshot().unwrap();
        assert_eq!(
            (changed.epoch, changed.term),
            (advanced.epoch, advanced.term)
        );
        assert_eq!(cluster.leader_id(), Some(1));
        assert_eq!(entry.owner.raft.voter_ids().unwrap(), vec![1, 2]);
        assert_eq!(entry.placement(fixture.partition), current);
    }
    resume.notify_one();
    let (context, proof) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, leader).await;
    let refreshed_predecessor = matches!(
        advance,
        RouteAdvance::RefreshedPredecessor
            | RouteAdvance::RefreshedPredecessorCut
            | RouteAdvance::RefreshedPredecessorDeadline
    );
    #[cfg(feature = "od7-read-trace")]
    let refused_coverage = advance == RouteAdvance::RefreshedPredecessorCoverage;
    #[cfg(feature = "od7-read-trace")]
    let refreshed_predecessor = refreshed_predecessor || refused_coverage;
    #[cfg(feature = "od7-read-trace")]
    let late_trace = advance == RouteAdvance::LateTraceCompletion;
    #[cfg(not(feature = "od7-read-trace"))]
    let late_trace = false;
    let configuration_after_issue = late_trace
        || refreshed_predecessor
        || matches!(
            advance,
            RouteAdvance::SkippedEpochWithConfiguration | RouteAdvance::OnceThenConfiguration
        );
    if refreshed_predecessor {
        // Keep the backup voter current while PLAN-022 certifies the predecessor.
        set_route_test_learner(&mut cluster, raft::eraftpb::ConfChangeType::AddLearnerNode);
    } else if configuration_after_issue {
        cluster.propose_remove_voter(1, 3).unwrap();
        cluster.tick_node(1);
        assert_eq!(entry.owner.raft.voter_ids().unwrap(), vec![1, 2]);
        assert_eq!(entry.placement(fixture.partition), current);
    }
    #[cfg(feature = "od7-read-trace")]
    if advance == RouteAdvance::RevokedBeforePrepare {
        revoke();
    }
    cluster.drain_until_idle(proof);
    if pause_at_fence {
        tokio::select! {
            reply = attempt.as_mut() => panic!("finished before fence gate: {reply:?}"),
            () = chosen.notified() => {}
        }
        if advance == RouteAdvance::StaleProof {
            cancel_wave(&mut cluster, advanced.epoch);
        } else if advance == RouteAdvance::SkippedEpochAtFence {
            cluster.propose_remove_voter(1, 3).unwrap();
            cluster.tick_node(1);
            assert_eq!(entry.owner.raft.voter_ids().unwrap(), vec![1, 2]);
            assert_eq!(entry.placement(fixture.partition), current);
        } else {
            tokio::time::advance(deadline - Instant::now()).await;
            assert_eq!(Instant::now(), deadline);
        }
        resume.notify_one();
    }
    let mut extra_reads = 0;
    let mut proposals = 0;
    #[cfg(feature = "od7-read-trace")]
    let mut blocked_coverage = None;
    let reply = loop {
        tokio::select! {
            biased;
            result = attempt.as_mut() => break result,
            Some(message) = messages.recv() => {
                if message.decode().unwrap().get_msg_type() == MessageType::MsgReadIndex {
                    extra_reads += 1;
                    if advance == RouteAdvance::RefreshedPredecessorDeadline && extra_reads == 2 {
                        assert_eq!(fixture.version(), 1);
                        assert_eq!(proposals, 1);
                        tokio::time::advance(deadline - Instant::now()).await;
                        continue;
                    }
                    if advance == RouteAdvance::RefreshedPredecessorCut && extra_reads == 2 {
                        assert_eq!(fixture.version(), 1);
                        assert_eq!(proposals, 1, "only the abandoned write may be proposed");
                        set_route_test_learner(&mut cluster, raft::eraftpb::ConfChangeType::RemoveNode);
                    }
                    #[cfg(feature = "od7-read-trace")]
                    if refused_coverage && extra_reads == 2 {
                        assert_eq!(fixture.version(), 1);
                        assert_eq!(proposals, 1);
                        let backup = fixture.transport.replicas[0].lane(fixture.partition).unwrap();
                        blocked_coverage = Some((
                            backup.storage.try_lock().unwrap(),
                            fixture.transport.probe_calls.load(Ordering::Relaxed),
                        ));
                    }
                    #[cfg(feature = "od7-read-trace")]
                    if advance == RouteAdvance::RevokedAfterPredecessor {
                        assert_eq!(fixture.version(), 1);
                        revoke();
                    }
                    if advance == RouteAdvance::PredecessorThenEpoch {
                        assert_eq!(fixture.version(), 1);
                        cancel_wave(&mut cluster, advanced.epoch);
                        assert_eq!(entry.placement(fixture.partition).epoch.value(), advanced.epoch.value() + 1);
                    }
                    cluster.drain_until_idle([message]);
                    if pause_at_fence {
                        resume.notify_one();
                    }
                } else {
                    if message.decode().unwrap().get_msg_type() == MessageType::MsgPropose {
                        proposals += 1;
                    }
                    deliver_after_read_index(&mut cluster, message);
                    if advance == RouteAdvance::PredecessorAcrossEpoch && proposals == 1 {
                        // The epoch moves after the certificate and before the second read.
                        assert_eq!(fixture.version(), 1);
                        start_wave(&mut cluster, &fixture.owner, unrelated);
                    }
                }
            }
        }
    };
    while let Ok(message) = messages.try_recv() {
        if configuration_after_issue {
            match message.decode().unwrap().get_msg_type() {
                MessageType::MsgReadIndex => extra_reads += 1,
                MessageType::MsgPropose => proposals += 1,
                _ => {}
            }
        }
        deliver_after_read_index(&mut cluster, message);
    }
    #[cfg(feature = "od7-read-trace")]
    let path = paths.try_recv().unwrap();
    #[cfg(feature = "od7-read-trace")]
    eprintln!("PLAN027 path={path:?}");
    eprintln!(
        "PLAN027 origin={origin:?} case={advance:?} owner_is_leader={leader} term={}->{} route={} proof={} context={context:02x?} extra_reads={extra_reads} proposals={proposals} owner_applies={} replica_acks={} reply={reply:?}",
        before.term,
        advanced.term,
        original.epoch.value(),
        advanced.epoch.value(),
        fixture.owner.owner_applies(),
        fixture.transport.acks.lock().unwrap().len(),
    );
    // An epoch that moved after the certificate is refused without a second read.
    assert_eq!(
        extra_reads,
        usize::from(
            configuration_after_issue
                || matches!(
                    advance,
                    RouteAdvance::SkippedEpochAtFence | RouteAdvance::StaleProof
                )
        ) + usize::from(predecessor && advance != RouteAdvance::PredecessorAcrossEpoch)
    );
    if advance == RouteAdvance::RefreshedPredecessorDeadline {
        let Err(error) = reply else {
            panic!("success after the predecessor ReadIndex deadline");
        };
        assert_eq!(error.code, ClientErrorCode::DeadlineExceeded);
        assert_eq!(fixture.version(), 1);
        assert_eq!(proposals, 1);
        #[cfg(feature = "od7-read-trace")]
        capture_initial_m3("InitialThenPredecessorDeadline", &path, &mut reads);
        return;
    }
    #[cfg(feature = "od7-read-trace")]
    if refused_coverage {
        let (_guard, prior_probes) = blocked_coverage.unwrap();
        assert_eq!(reply, Err(before_apply()));
        assert_eq!(
            fixture.transport.probe_calls.load(Ordering::Relaxed),
            prior_probes + 1
        );
        assert_eq!(fixture.version(), 1);
        assert_eq!(proposals, 1);
        let proof = path.predecessor_read.as_ref().unwrap();
        assert_eq!(proof.proof_index, Some(8));
        assert!(!proof.deadline_expired);
        capture_initial_m3("InitialThenPredecessorCoverageRefused", &path, &mut reads);
        return;
    }
    let matched = late_trace
        || (matches!(origin, Origin::Forwarded)
            && matches!(
                advance,
                RouteAdvance::Once | RouteAdvance::Predecessor | RouteAdvance::PredecessorElection
            ))
        || matches!(origin, Origin::Unarmed)
            && matches!(
                advance,
                RouteAdvance::Once
                    | RouteAdvance::OnceThenConfiguration
                    | RouteAdvance::Predecessor
                    | RouteAdvance::RefreshedPredecessor
                    | RouteAdvance::ChangedConfiguration
                    | RouteAdvance::LearnedLeader
                    | RouteAdvance::ChangedTerm
                    | RouteAdvance::SkippedEpoch
                    | RouteAdvance::SkippedEpochWithConfiguration
                    | RouteAdvance::SkippedEpochAtFence
                    | RouteAdvance::StaleProof
            );
    if !matched {
        let error = if matches!(
            advance,
            RouteAdvance::PredecessorThenEpoch | RouteAdvance::RefreshedPredecessorCut
        ) {
            assert_eq!(proposals, 1, "only the abandoned write may be proposed");
            crate::imap_owner_read::unavailable()
        } else {
            before_apply()
        };
        assert_eq!(reply, Err(error));
        if predecessor {
            let prefix = snapshot(&fixture).value_prefixes[&fixture.partition];
            assert_eq!((prefix.epoch, prefix.version), (advanced.epoch, 1));
            assert_eq!(fixture.owner.owner_applies(), 2);
            fixture.owner.assert_put_history(prefix, &[b"first"]);
            fixture.transport.replicas[0].assert_put_history(prefix, &[b"first"]);
            #[cfg(feature = "od7-read-trace")]
            if advance == RouteAdvance::RevokedAfterPredecessor {
                let refusal = if matches!(origin, Origin::Forwarded) {
                    "forwarded_route_refused"
                } else {
                    "refreshed_route_refused"
                };
                assert!(path.events.iter().any(|event| event.outcome == refusal));
                assert_eq!(proposals, 1, "only the predecessor may be proposed");
            }
        } else {
            assert_untouched(&fixture, &images);
            #[cfg(feature = "od7-read-trace")]
            if advance == RouteAdvance::AtDeadline {
                assert!(path
                    .events
                    .iter()
                    .any(|event| (event.stage, event.outcome) == ("authority", "refused")));
                assert!(!path.events.iter().any(|event| event.stage == "route"));
            }
        }
        return;
    }
    assert_eq!(reply, Ok(ClientResponse::Stored));
    assert_eq!(Instant::now() >= deadline, late_trace);
    assert_eq!(
        fixture.owner.owner_applies(),
        if predecessor { 3 } else { 1 }
    );
    let after = entry.owner.raft.partition_snapshot().unwrap();
    assert_eq!(after.applied_index, after.commit_index);
    assert_eq!(
        after.commit_index,
        advanced.commit_index
            + 1
            + u64::from(predecessor)
            + u64::from(
                advance == RouteAdvance::ChangedConfiguration
                    || configuration_after_issue
                    || matches!(
                        advance,
                        RouteAdvance::SkippedEpochAtFence | RouteAdvance::StaleProof
                    )
            )
    );
    let prefix = after.value_prefixes[&fixture.partition];
    assert_eq!(
        (prefix.epoch, prefix.version),
        (
            ClusterEpoch::new(
                advanced.epoch.value() + u64::from(advance == RouteAdvance::StaleProof)
            ),
            1 + u64::from(predecessor)
        )
    );
    let history: &[&[u8]] = if predecessor {
        &[b"first", b"second"]
    } else {
        &[b"second"]
    };
    assert_eq!(
        fixture.owner.assert_put_history(prefix, history),
        fixture.transport.replicas[0].assert_put_history(prefix, history)
    );
    #[cfg(feature = "od7-read-trace")]
    {
        if advance == RouteAdvance::RefreshedPredecessor {
            capture_initial_m3("InitialThenPredecessor", &path, &mut reads);
        }
        if advance == RouteAdvance::PredecessorElection {
            capture_initial_m3("ForwardedPredecessorElection", &path, &mut reads);
        }
        if late_trace {
            capture_initial_m3("InitialLateTraceCompletion", &path, &mut reads);
        }
        if matches!(origin, Origin::Forwarded) && predecessor {
            let trace = serde_json::to_value(&path).unwrap();
            assert_eq!(
                trace["continuity"]["registration"]["cut"]["epoch"],
                original.epoch.value()
            );
            assert!(trace["initial_registration"].is_null());
            assert!(trace["continuity"]["fresh_install"].is_null());
            assert_eq!(proposals, 2, "one proposal for each installed write");
        }
        assert!(!path.refreshed);
        assert_eq!(path.start_epoch, Some(prefix.epoch.value()));
        assert_eq!(
            path.events
                .iter()
                .filter(|event| event.stage == "route" && event.outcome == "updated_under_proof")
                .count(),
            usize::from(advance != RouteAdvance::PredecessorElection)
        );
        assert_eq!(
            path.events
                .iter()
                .filter(|event| event.outcome == "predecessor_finished")
                .count(),
            usize::from(predecessor)
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_updated_route_after_predecessor() {
    for advance in [
        RouteAdvance::Predecessor,
        RouteAdvance::PredecessorElection,
        RouteAdvance::PredecessorThenEpoch,
    ] {
        route_advanced_before_issue(false, Origin::Forwarded, advance).await;
    }
}

#[cfg(feature = "od7-read-trace")]
fn capture_initial_m3(
    case: &str,
    path: &put_path::Path,
    reads: &mut tokio::sync::mpsc::UnboundedReceiver<serde_json::Value>,
) {
    let captured = serde_json::json!({
        "case": case,
        "reads": std::iter::from_fn(|| reads.try_recv().ok()).collect::<Vec<_>>(),
        "path": path,
    });
    eprintln!("PLAN027_INITIAL_M3 {captured}");
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_refresh_predecessor_read_deadline() {
    route_advanced_before_issue(
        false,
        Origin::Unarmed,
        RouteAdvance::RefreshedPredecessorDeadline,
    )
    .await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_initial_refresh_predecessor_coverage_refused_after_proof() {
    route_advanced_before_issue(
        false,
        Origin::Unarmed,
        RouteAdvance::RefreshedPredecessorCoverage,
    )
    .await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_initial_refresh_trace_completion_after_decision_deadline() {
    route_advanced_before_issue(false, Origin::Unarmed, RouteAdvance::LateTraceCompletion).await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_initial_refresh_leader_change_after_strict_decision() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let entry = Entry::new(backend);
    let original = entry.placement(fixture.partition);
    let deadline = Instant::now() + BUDGET;
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    let (reached, mut decisions) = tokio::sync::mpsc::unbounded_channel();
    let resume = Arc::new(tokio::sync::Notify::new());
    let attempt = entry.dispatch(
        Origin::Unarmed,
        &original,
        ClientRequestEnvelope::new("revoke-after-decision", put(b"first")),
        deadline,
    );
    let attempt = put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(
            capture_reads,
            put_path::AFTER_STRICT_DECISION.scope((reached, resume.clone()), attempt),
        ),
    );
    let mut attempt = std::pin::pin!(attempt);
    let (first, late) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let (renewed, fresh) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    assert_ne!(first, renewed);
    cluster.drain_until_idle(late.into_iter().chain(fresh));
    let observation = loop {
        tokio::select! {
            reply = attempt.as_mut() => panic!("completed before releasing watch: {reply:?}"),
            observed = decisions.recv() => break observed.unwrap(),
            wire = messages.recv() => deliver_after_read_index(&mut cluster, wire.unwrap()),
        }
    };
    assert!(Instant::now() < deadline);
    let before = snapshot(&fixture);
    let prefix = before.value_prefixes[&fixture.partition];
    assert_eq!(prefix.epoch, before.epoch);
    assert_eq!(prefix.epoch.value(), original.epoch.value() + 1);
    let at_decision = serde_json::to_value(observation.snapshot()).unwrap();
    assert_eq!(at_decision["phase"], "applied");
    assert!(at_decision["revocation"].is_null());

    tokio::time::advance(Duration::from_millis(1)).await;
    cancel_wave(&mut cluster, before.epoch);
    let advanced = snapshot(&fixture);
    assert_eq!(advanced.epoch.value(), before.epoch.value() + 1);
    assert_eq!(advanced.value_prefixes[&fixture.partition], prefix);
    cluster.request_leadership_transfer(1, 3).unwrap();
    cluster.tick_node(3);
    assert_eq!(entry.owner.raft.leader_id(), Some(3));
    assert!(snapshot(&fixture).term > before.term);
    let after_decision = serde_json::to_value(observation.snapshot()).unwrap();
    assert_eq!(after_decision["phase"], "applied");
    assert!(after_decision["revocation"].is_null());
    assert_eq!(
        after_decision["authority_changes"][0]["cut"]["epoch"],
        advanced.epoch.value()
    );
    assert_eq!(after_decision["effect_index"], at_decision["effect_index"]);
    assert!(matches!(paths.try_recv(), Err(TryRecvError::Empty)));
    resume.notify_one();
    assert_eq!(attempt.as_mut().await, Ok(ClientResponse::Stored));
    let path = paths.try_recv().unwrap();
    assert!(path.confirmations.is_empty());
    assert_eq!(std::iter::from_fn(|| reads.try_recv().ok()).count(), 6);
}

#[tokio::test(start_paused = true)]
async fn plan020_refresh_then_confirmation() {
    for own_cancel in [false, true] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        if own_cancel {
            let seed = ClientRequestEnvelope::new("seed", put(b"seed"));
            let mut initial = std::pin::pin!(backend.write_at_proven(
                "tenant",
                &seed,
                1024,
                Instant::now() + BUDGET,
                None
            ));
            let response = loop {
                tokio::select! {
                    reply = &mut initial => break reply.unwrap(),
                    wire = messages.recv() => cluster.drain_until_idle([wire.unwrap()]),
                }
            };
            assert_eq!(response.0, ClientResponse::Stored);
            cluster.tick_node(1);
            start_wave(&mut cluster, &fixture.owner, fixture.partition);
        }
        let entry = Entry::new(backend);
        let before = entry.placement(fixture.partition);
        let (mut proposed, release) = fixture.owner.pause_put_reply();
        let deadline = Instant::now() + BUDGET;
        let input = ClientRequestEnvelope::new("refresh-confirm", put(b"next"));
        let attempt = entry.dispatch(Origin::Unarmed, &before, input, deadline);
        #[cfg(feature = "od7-read-trace")]
        let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
        #[cfg(feature = "od7-read-trace")]
        let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
        #[cfg(feature = "od7-read-trace")]
        let attempt = put_path::CAPTURE.scope(
            capture,
            crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, attempt),
        );
        let mut attempt = std::pin::pin!(attempt);
        let (initial, late) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        if own_cancel {
            let leader = cluster.node(1);
            leader
                .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                    id: before.epoch,
                    at_epoch: before.epoch,
                })
                .unwrap();
            cluster.drain_until_idle(leader.take_outbound_messages());
            cluster.tick_node(1);
        } else {
            start_wave(&mut cluster, &fixture.owner, unrelated);
        }
        let refreshed = entry.placement(fixture.partition);
        assert_eq!(refreshed.epoch.value(), before.epoch.value() + 1);
        let (renewed, answers) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert_ne!(renewed, initial);
        cluster.drain_until_idle(late);
        assert!(futures_util::poll!(attempt.as_mut()).is_pending());
        cluster.drain_until_idle(answers);
        let prefix = tokio::select! {
            result = &mut attempt => panic!("completed before proposal: {result:?}"),
            prefix = &mut proposed => prefix.unwrap(),
        };
        assert_eq!(prefix.epoch, refreshed.epoch);
        cluster.drain_until_idle(entry.owner.raft.take_outbound_messages());
        cluster.tick_node(1);
        assert_eq!(
            snapshot(&fixture).value_prefixes[&fixture.partition],
            prefix
        );
        if own_cancel {
            start_wave(&mut cluster, &fixture.owner, unrelated);
        } else {
            let leader = cluster.node(1);
            leader
                .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                    id: refreshed.epoch,
                    at_epoch: refreshed.epoch,
                })
                .unwrap();
            cluster.drain_until_idle(leader.take_outbound_messages());
            cluster.tick_node(1);
        }
        let current = entry.placement(fixture.partition);
        assert_eq!(current.epoch.value(), refreshed.epoch.value() + 1);
        release.send(()).unwrap();
        let mut contexts = vec![initial, renewed];
        if own_cancel {
            assert_eq!(attempt.as_mut().await, Err(ambiguous()));
            assert!(messages.try_recv().is_err());
        } else {
            let (confirmation, answers) =
                hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
            assert!(!contexts.contains(&confirmation));
            contexts.push(confirmation);
            cluster.drain_until_idle(answers);
            assert_eq!(attempt.as_mut().await, Ok(ClientResponse::Stored));
            #[cfg(feature = "od7-read-trace")]
            capture_initial_m3(
                "InitialThenConfirmation",
                &paths.try_recv().unwrap(),
                &mut reads,
            );
        }
        assert!(Instant::now() < deadline);
        let history: &[&[u8]] = if own_cancel {
            &[b"seed", b"next"]
        } else {
            &[b"next"]
        };
        assert_eq!(
            fixture.owner.assert_put_history(prefix, history),
            fixture.transport.replicas[0].assert_put_history(prefix, history)
        );
        assert_eq!(fixture.owner.owner_applies(), prefix.version);
        assert_eq!(
            fixture.transport.replicas[0].replica_applies(),
            prefix.version
        );
        let (ns, key) = parts();
        let get = entry.dispatch(
            Origin::Unarmed,
            &current,
            ClientRequestEnvelope::new("get", ClientRequest::Get { ns, key }),
            deadline,
        );
        let mut get = std::pin::pin!(get);
        let (read, answers) = hold_round(&mut cluster, get.as_mut(), &mut messages, false).await;
        assert!(!contexts.contains(&read));
        cluster.drain_until_idle(answers);
        assert_eq!(
            get.await,
            Ok(ClientResponse::Value {
                value: Some(b"next".to_vec())
            })
        );
        eprintln!(
            "refresh own_cancel={own_cancel} E0={:?} E={:?} F={:?} contexts={contexts:02x?}",
            before.epoch, refreshed.epoch, current.epoch
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_confirmation_survives_leader_leave() {
    election_during_put(ElectionCut::LeaderRemoved).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_effect_after_leader_removal_uses_logical_leader() {
    election_during_put_with_value(
        ElectionCut::LeaderRemovedBeforeEffect,
        b"first",
        "EffectAfterLeaderRemoved",
        Some(Group::new().await),
    )
    .await;

    let mut cluster = RuntimeRaftCluster::three_node();
    cluster.campaign(1);
    for member in ["writer-b", "backup-b", "other-b"] {
        cluster.join_member(1, member).await.unwrap();
    }
    let partition = scope().locate(b"key".to_vec()).unwrap().0;
    let unrelated = PartitionId::new((partition.value() + 1) % 271);
    let group = Group::attach(cluster, partition, unrelated, |member, replication| {
        replica(member, replication, scope)
    });
    election_during_put_with_value(
        ElectionCut::LeaderRemovedBeforeEffect,
        b"second writer",
        "OtherEffectAfterLeaderRemoved",
        Some(group),
    )
    .await;
}

#[tokio::test(start_paused = true)]
async fn plan027_confirmation_survives_held_read() {
    election_during_put(ElectionCut::HeldConfirmation).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_confirmation_waits_for_current_term_commit() {
    election_during_put(ElectionCut::UncommittedTerm).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_term_only_stores_without_confirmation() {
    election_during_put(ElectionCut::TermOnly).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_term_only_before_effect_stores_without_confirmation() {
    election_during_put(ElectionCut::BeforeEffect).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_term_only_before_effect_after_refresh_stores_without_confirmation() {
    election_during_put(ElectionCut::BeforeEffectAfterRefresh).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_term_only_without_watch_stores_without_confirmation() {
    election_during_put(ElectionCut::NoWatch).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_term_only_after_continuation_stores_without_confirmation() {
    election_during_put(ElectionCut::Continuation).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_term_only_before_effect_after_continuation_stores_without_confirmation() {
    election_during_put(ElectionCut::ContinuationBeforeEffect).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_confirmation_survives_election_and_configuration_after_continuation() {
    election_during_put(ElectionCut::ContinuationThenConfiguration).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_installed_leader_gap_before_proposal_retains() {
    leader_gap_before_proposal(false, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_installed_leader_gap_after_refresh_retains() {
    leader_gap_before_proposal(true, false).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_installed_leader_gap_then_configuration_confirms() {
    for refresh in [false, true] {
        leader_gap_before_proposal(refresh, true).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_leader_gap_and_configuration_before_read_keep_ordinary_reply() {
    lost_registration_before_read(LostRegistration::LeaderGap).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_other_put_before_read_keeps_ordinary_reply() {
    lost_registration_before_read(LostRegistration::OtherPut).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_leader_removed_before_read_keeps_ordinary_reply() {
    lost_registration_before_read(LostRegistration::LeaderRemoved).await;
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum LostRegistration {
    LeaderGap,
    LeaderRemoved,
    OtherPut,
}

async fn lost_registration_before_read(cut: LostRegistration) {
    let other_put = cut == LostRegistration::OtherPut;
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    let entry = Entry::new(backend);
    let placement = entry.placement(fixture.partition);
    let (reached, resume) = (
        Arc::new(tokio::sync::Notify::new()),
        Arc::new(tokio::sync::Notify::new()),
    );
    let attempt = PUT_ROUTE_TEST_GATE.scope(
        (reached.clone(), resume.clone(), false),
        entry.dispatch(
            Origin::Unarmed,
            &placement,
            ClientRequestEnvelope::new("early-leader-gap", put(b"first")),
            Instant::now() + BUDGET,
        ),
    );
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let attempt = put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, attempt),
    );
    let mut attempt = std::pin::pin!(attempt);
    tokio::select! {
        result = attempt.as_mut() => panic!("completed before the first read: {result:?}"),
        () = reached.notified() => {}
    }
    assert!(messages.try_recv().is_err());
    if other_put {
        // The lane and the registration belong to different calls here.
        for (request, value, version) in [
            ("other-put", &b"other"[..], 1),
            ("another-put", &b"another"[..], 2),
        ] {
            let other = entry.dispatch(
                Origin::Unarmed,
                &placement,
                ClientRequestEnvelope::new(request, put(value)),
                Instant::now() + BUDGET,
            );
            let prefix = ordinary_put(&mut cluster, &fixture, &entry, &mut messages, other).await;
            assert_eq!(prefix.version, version);
        }
    } else if cut == LostRegistration::LeaderRemoved {
        let removal = cluster.node(1).request_remove_voter(1).unwrap();
        cluster.drain_until_idle(removal);
        cluster.tick_node(1);
        assert_eq!(entry.owner.raft.voter_ids().unwrap(), vec![2, 3]);
        cluster.campaign(3);
        cluster.tick_node(3);
        assert_eq!(entry.owner.raft.leader_id(), Some(3));
    } else {
        leader_gap(&entry.owner.raft, &cluster.node(1));
        cluster.propose_remove_voter(1, 3).unwrap();
        cluster.tick_node(1);
        assert_eq!(entry.owner.raft.voter_ids().unwrap(), vec![1, 2]);
    }
    resume.notify_one();
    let prefix = ordinary_put(
        &mut cluster,
        &fixture,
        &entry,
        &mut messages,
        attempt.as_mut(),
    )
    .await;
    assert_eq!(prefix.version, if other_put { 3 } else { 1 });
    assert_eq!(prefix.epoch, placement.epoch);
    #[cfg(feature = "od7-read-trace")]
    let path = paths.try_recv().unwrap();
    #[cfg(feature = "od7-read-trace")]
    if other_put {
        assert_eq!(
            serde_json::to_value(&path).unwrap()["observed_initial"],
            serde_json::Value::Null
        );
    }
    #[cfg(feature = "od7-read-trace")]
    capture_initial_m3(
        match cut {
            LostRegistration::LeaderGap => "LeaderGapThenConfigurationBeforeRead",
            LostRegistration::LeaderRemoved => "LeaderRemovedBeforeRead",
            LostRegistration::OtherPut => "OtherPutBeforeRead",
        },
        &path,
        &mut reads,
    );
}

/// Finish a PUT that needs one ReadIndex and no confirmation.
async fn ordinary_put(
    cluster: &mut RuntimeRaftCluster,
    fixture: &Fixture,
    entry: &Entry,
    messages: &mut UnboundedReceiver<RaftWireMessage>,
    attempt: impl Future<Output = ClientBackendOutcome>,
) -> PartitionValuePrefix {
    let mut attempt = std::pin::pin!(attempt);
    let (mut proposed, release) = fixture.owner.pause_put_reply();
    let (_, replies) = hold_round(cluster, attempt.as_mut(), messages, false).await;
    cluster.drain_until_idle(replies);
    let prefix = tokio::select! {
        result = attempt.as_mut() => panic!("completed before proposal: {result:?}"),
        prefix = &mut proposed => prefix.unwrap(),
    };
    cluster.drain_until_idle(entry.owner.raft.take_outbound_messages());
    cluster.tick_node(entry.owner.raft.leader_id().unwrap());
    release.send(()).unwrap();
    assert_eq!(attempt.as_mut().await, Ok(ClientResponse::Stored));
    assert!(messages.try_recv().is_err());
    prefix
}

fn leader_gap(owner: &RaftMetadataRuntime, leader: &RaftMetadataRuntime) {
    lose_initial_leader(owner);
    for _ in 0..3 {
        for wire in leader.tick().unwrap() {
            if wire.to == 2 {
                drop(owner.step(wire).unwrap());
            }
        }
    }
    assert_eq!(owner.leader_id(), Some(1));
}

fn lose_initial_leader(owner: &RaftMetadataRuntime) {
    let mut ticks = 0;
    while owner.leader_id().is_some() {
        // Lose the unanswered pre-vote. It does not change the term.
        drop(owner.tick().unwrap());
        ticks += 1;
        assert!(ticks <= 40, "the follower kept its leader");
    }
}

#[cfg(feature = "od7-read-trace")]
struct DeadlineApply {
    peer: Arc<PeerTransport>,
    lose_leader: Option<Arc<RaftMetadataRuntime>>,
    applies: AtomicU64,
    acknowledge: bool,
}

#[cfg(feature = "od7-read-trace")]
#[async_trait::async_trait]
impl ReplicaTransport for DeadlineApply {
    async fn apply(&self, request: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        assert_eq!(self.applies.fetch_add(1, Ordering::Relaxed), 0);
        let response = if self.acknowledge {
            self.peer.apply(request).await
        } else {
            Err(replica_rejected())
        };
        if let Some(owner) = &self.lose_leader {
            lose_initial_leader(owner);
        }
        response
    }

    async fn probe(&self, request: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        self.peer.probe(request).await
    }
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_initial_round5_backup_deadline_rows() {
    for leader_lost in [true, false] {
        let Group {
            mut cluster,
            fixture,
            mut backend,
            mut messages,
            ..
        } = Group::new().await;
        let transport = Arc::new(DeadlineApply {
            peer: fixture.transport.clone(),
            lose_leader: leader_lost.then(|| backend.raft.clone()),
            applies: AtomicU64::new(0),
            acknowledge: false,
        });
        backend.value_transport = Some(transport.clone());
        let entry = Entry::new(backend);
        let route = entry.placement(fixture.partition);
        let deadline = Instant::now() + BUDGET;
        let attempt = entry.dispatch(
            Origin::Unarmed,
            &route,
            ClientRequestEnvelope::new("backup-deadline", put(b"first")),
            deadline,
        );
        let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
        let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
        let attempt = put_path::CAPTURE.scope(
            capture,
            crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, attempt),
        );
        let attempt = async {
            if leader_lost {
                attempt.await
            } else {
                put_continuation::AFTER_RECOVERY
                    .scope(
                        Box::new(move || {
                            assert!(Instant::now() < deadline);
                            let mut advance =
                                std::pin::pin!(tokio::time::advance(deadline - Instant::now()));
                            let mut cx = std::task::Context::from_waker(
                                futures_util::task::noop_waker_ref(),
                            );
                            assert!(advance.as_mut().poll(&mut cx).is_pending());
                            assert_eq!(Instant::now(), deadline);
                        }),
                        attempt,
                    )
                    .await
            }
        };
        let mut attempt = std::pin::pin!(attempt);
        let (_, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        cluster.drain_until_idle(replies);
        assert_eq!(attempt.await, Err(ambiguous()));
        assert!(Instant::now() >= deadline);
        assert!(messages.try_recv().is_err());
        assert_eq!(
            entry.owner.raft.leader_id(),
            if leader_lost { None } else { Some(1) }
        );
        assert_eq!(fixture.version(), 0);
        assert_eq!(fixture.owner.owner_applies(), 1);
        assert_eq!(transport.applies.load(Ordering::Relaxed), 1);
        assert_eq!(fixture.transport.replicas[0].replica_applies(), 0);
        let path = paths.try_recv().unwrap();
        let raw = serde_json::to_value(&path).unwrap();
        let events = raw["events"].as_array().unwrap();
        assert_eq!(
            events[events.len() - 3..]
                .iter()
                .map(|event| (
                    event["stage"].as_str().unwrap(),
                    event["outcome"].as_str().unwrap()
                ))
                .collect::<Vec<_>>(),
            [
                ("backup", "failed"),
                ("deadline", "expired"),
                ("decision", "ambiguous")
            ]
        );
        assert_eq!(raw["decision_remaining_ns"], 0);
        let recovery = &raw["replica_applies"][0]["recovery"];
        assert!(recovery.is_object());
        assert_eq!(
            recovery["image_checked_remaining_ns"]
                .as_u64()
                .is_some_and(|ns| ns > 0),
            !leader_lost
        );
        assert_eq!(
            recovery["probes"].as_array().unwrap().len(),
            usize::from(!leader_lost)
        );
        capture_initial_m3(
            if leader_lost {
                "InitialRound5BackupLeaderGap"
            } else {
                "InitialRound5BackupRecovered"
            },
            &path,
            &mut reads,
        );
    }
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_initial_round5_fence_deadline_rows() {
    for (stage, case) in [
        ("local_authority", "InitialRound5LocalFenceLeaderGap"),
        ("proposal", "InitialRound5ProposalFenceLeaderGap"),
    ] {
        let Group {
            mut cluster,
            fixture,
            mut backend,
            mut messages,
            ..
        } = Group::new().await;
        let owner = backend.raft.clone();
        if stage == "local_authority" {
            fixture.owner.journal.before_next_flush(move || {
                lose_initial_leader(&owner);
                Ok(())
            });
        } else {
            backend.value_transport = Some(Arc::new(DeadlineApply {
                peer: fixture.transport.clone(),
                lose_leader: Some(owner),
                applies: AtomicU64::new(0),
                acknowledge: true,
            }));
        }
        let entry = Entry::new(backend);
        let route = entry.placement(fixture.partition);
        let deadline = Instant::now() + BUDGET;
        let attempt = entry.dispatch(
            Origin::Unarmed,
            &route,
            ClientRequestEnvelope::new("fence-deadline", put(b"first")),
            deadline,
        );
        let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
        let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
        let mut attempt = std::pin::pin!(put_path::CAPTURE.scope(
            capture,
            crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, attempt),
        ));
        let (_, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        cluster.drain_until_idle(replies);
        assert_eq!(attempt.await, Err(ambiguous()));
        assert!(Instant::now() >= deadline);
        assert!(messages.try_recv().is_err());
        assert_eq!(entry.owner.raft.leader_id(), None);
        assert_eq!(fixture.version(), 0);
        assert_eq!(fixture.owner.owner_applies(), 1);
        assert_eq!(
            fixture.transport.replicas[0].replica_applies(),
            u64::from(stage == "proposal"),
        );
        let path = paths.try_recv().unwrap();
        let raw = serde_json::to_value(&path).unwrap();
        let events = raw["events"].as_array().unwrap();
        assert_eq!(events[events.len() - 3]["stage"], stage);
        assert_eq!(events[events.len() - 3]["outcome"], "refused");
        assert_eq!(events[events.len() - 2]["stage"], "deadline");
        assert_eq!(events[events.len() - 2]["outcome"], "expired");
        assert_eq!(raw["decision_remaining_ns"], 0);
        assert!(raw["fence_refusal"].is_object());
        capture_initial_m3(case, &path, &mut reads);
    }
}

async fn leader_gap_before_proposal(refresh: bool, configuration: bool) {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let entry = Entry::new(backend);
    let placement = entry.placement(fixture.partition);
    let before = entry.owner.raft.partition_snapshot().unwrap();
    let leader = cluster.node(1);
    let owner = entry.owner.raft.clone();
    fixture.owner.journal.before_next_flush(move || {
        leader_gap(&owner, &leader);
        Ok(())
    });
    let (mut proposed, release) = fixture.owner.pause_put_reply();
    let deadline = Instant::now() + BUDGET;
    let attempt = entry.dispatch(
        Origin::Unarmed,
        &placement,
        ClientRequestEnvelope::new("leader-gap", put(b"first")),
        deadline,
    );
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let attempt = put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, attempt),
    );
    let mut attempt = std::pin::pin!(attempt);
    let (initial, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    if refresh {
        start_wave(&mut cluster, &fixture.owner, unrelated);
        let (_, fresh) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        cluster.drain_until_idle(fresh);
    }
    cluster.drain_until_idle(replies);
    let (fresh, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    assert_ne!(fresh, initial);
    cluster.drain_until_idle(replies);
    let prefix = tokio::select! {
        result = attempt.as_mut() => panic!("completed before proposal: {result:?}"),
        prefix = &mut proposed => prefix.unwrap(),
    };
    let after = entry.owner.raft.partition_snapshot().unwrap();
    assert_eq!(after.term, before.term);
    assert_eq!(
        after.epoch.value(),
        before.epoch.value() + u64::from(refresh)
    );
    cluster.drain_until_idle(entry.owner.raft.take_outbound_messages());
    cluster.tick_node(1);
    if configuration {
        cluster.propose_remove_voter(1, 3).unwrap();
        cluster.tick_node(1);
        assert_eq!(entry.owner.raft.voter_ids().unwrap(), vec![1, 2]);
    }
    release.send(()).unwrap();
    if configuration {
        let (_, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        cluster.drain_until_idle(replies);
    }
    assert_eq!(attempt.as_mut().await, Ok(ClientResponse::Stored));
    assert!(messages.try_recv().is_err());
    #[cfg(feature = "od7-read-trace")]
    capture_initial_m3(
        match (refresh, configuration) {
            (false, false) => "LeaderGapBeforeProposal",
            (false, true) => "LeaderGapThenConfiguration",
            (true, false) => "LeaderGapAfterRefresh",
            (true, true) => "LeaderGapThenConfigurationAfterRefresh",
        },
        &paths.try_recv().unwrap(),
        &mut reads,
    );
    assert!(Instant::now() < deadline);
    assert_eq!(
        fixture.transport.probe_calls.load(Ordering::Relaxed),
        1 + u64::from(configuration)
    );
    assert_eq!(fixture.transport.replicas[0].replica_applies(), 1);
    assert_eq!(fixture.owner.owner_applies(), 1);
    for voter in 1..=if configuration { 2 } else { 3 } {
        assert_eq!(
            cluster
                .node(voter)
                .command_envelopes()
                .iter()
                .filter(|entry| {
                    entry.command == hydracache::RaftMetadataCommand::CommitValuePrefix(prefix)
                })
                .count(),
            1
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_installed_revoked_watch_cannot_fall_back_to_ordinary_proposal() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    let entry = Entry::new(backend);
    let placement = entry.placement(fixture.partition);
    let owner = entry.owner.raft.clone();
    let initial = owner.partition_snapshot().unwrap();
    let term = initial.term;
    let revoke = Box::new(move || same_term_leader_round_trip(&owner, term));
    let attempt = entry.dispatch(
        Origin::Unarmed,
        &placement,
        ClientRequestEnvelope::new("revoked-installed", put(b"new")),
        Instant::now() + BUDGET,
    );
    let mut attempt = std::pin::pin!(PUT_INSTALL_TEST_GATE.scope(revoke, attempt));
    let (_, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    cluster.drain_until_idle(replies);
    tokio::select! {
        biased;
        packet = messages.recv() => panic!("revoked registration sent {packet:?}"),
        result = attempt.as_mut() => assert_eq!(result, Err(ambiguous())),
    }
    assert!(messages.try_recv().is_err());
    let final_cut = entry.owner.raft.partition_snapshot().unwrap();
    assert_eq!(final_cut.value_prefixes, initial.value_prefixes);
    assert_eq!(fixture.owner.owner_applies(), 1);
    assert!(fixture.transport.acks.lock().unwrap().is_empty());
}

#[tokio::test(start_paused = true)]
async fn plan027_election_before_effect_confirms_after_epoch_change() {
    election_during_put(ElectionCut::BeforeEffectThenEpoch).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_election_before_plan022_successor() {
    successor_after_initial_election(SuccessorCut::Ordinary).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_election_before_plan022_successor_recovers_apply() {
    successor_after_initial_election(SuccessorCut::ApplyFailure).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_initial_election_before_plan022_successor_continues_after_epoch() {
    successor_after_initial_election(SuccessorCut::Epoch).await;
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum SuccessorCut {
    Ordinary,
    ApplyFailure,
    Epoch,
}

struct RefuseFirstSuccessorApply {
    peer: Arc<PeerTransport>,
    attempts: AtomicU64,
    covered: AtomicBool,
}

#[async_trait::async_trait]
impl ReplicaTransport for RefuseFirstSuccessorApply {
    async fn apply(&self, message: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        if message.mutation.certificate().version == 2
            && self.attempts.fetch_add(1, Ordering::AcqRel) == 0
        {
            return Err(replica_rejected());
        }
        self.peer.apply(message).await
    }

    async fn probe(&self, message: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        let response = self.peer.probe(message.clone()).await;
        if self.attempts.load(Ordering::Acquire) == 1
            && message.required.is_some_and(|prior| prior.version == 1)
            && response.as_ref().is_ok_and(|echo| echo == &message)
        {
            self.covered.store(true, Ordering::Release);
        }
        response
    }
}

async fn successor_after_initial_election(cut: SuccessorCut) {
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let apply_failure = (cut == SuccessorCut::ApplyFailure).then(|| {
        let transport = Arc::new(RefuseFirstSuccessorApply {
            peer: fixture.transport.clone(),
            attempts: AtomicU64::new(0),
            covered: AtomicBool::new(false),
        });
        backend.value_transport = Some(transport.clone());
        transport
    });
    let entry = Entry::new(backend);
    let route = entry.placement(fixture.partition);
    let deadline = Instant::now() + BUDGET;
    let original = {
        let mut predecessor = std::pin::pin!(entry.dispatch(
            Origin::Explicit,
            &route,
            ClientRequestEnvelope::new("initial-election-abandoned", put(b"first")),
            deadline,
        ));
        let (_, replies) =
            hold_round(&mut cluster, predecessor.as_mut(), &mut messages, false).await;
        cluster.drain_until_idle(replies);
        tokio::select! {
            outcome = predecessor.as_mut() => panic!("completed before abandonment: {outcome:?}"),
            packet = messages.recv() => packet.unwrap(),
        }
    };
    assert_eq!(
        original.decode().unwrap().get_msg_type(),
        MessageType::MsgPropose
    );
    let before_install = fixture.owner.owner_applies();
    let before_apply = fixture.transport.acks.lock().unwrap().len();
    let mut attempt = std::pin::pin!(entry.dispatch(
        Origin::Unarmed,
        &route,
        ClientRequestEnvelope::new("initial-election-successor", put(b"second")),
        deadline,
    ));
    let (first, late) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    cluster.request_leadership_transfer(1, 3).unwrap();
    cluster.tick_node(3);
    let (second, fresh) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    assert_ne!(first, second);
    cluster.drain_until_idle(late);
    assert_eq!(fixture.version(), 0);
    cluster.drain_until_idle(fresh);
    let predecessor = tokio::select! {
        outcome = attempt.as_mut() => panic!("completed before predecessor proposal: {outcome:?}"),
        packet = messages.recv() => packet.unwrap(),
    };
    assert_eq!(
        predecessor.decode().unwrap().get_msg_type(),
        MessageType::MsgPropose
    );
    cluster.drain_until_idle([predecessor]);
    let (third, successor) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    assert_ne!(first, third);
    assert_ne!(second, third);
    if cut == SuccessorCut::Epoch {
        fixture.transport.hold_ack.store(true, Ordering::Release);
    }
    cluster.drain_until_idle(successor);
    if cut == SuccessorCut::Epoch {
        tokio::select! {
            result = attempt.as_mut() => panic!("completed before successor ACK: {result:?}"),
            entered = fixture.transport.entered.acquire() => entered.unwrap().forget(),
        }
        start_wave(&mut cluster, &fixture.owner, unrelated);
        fixture.transport.hold_ack.store(false, Ordering::Release);
        fixture.transport.release.add_permits(1);
        let (fourth, replies) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert!(![first, second, third].contains(&fourth));
        cluster.drain_until_idle(replies);
    }
    let mut proposals = 1;
    let reply = loop {
        tokio::select! {
            result = attempt.as_mut() => break result,
            message = messages.recv() => {
                let message = message.unwrap();
                proposals += usize::from(message.decode().unwrap().get_msg_type() == MessageType::MsgPropose);
                deliver_after_read_index(&mut cluster, message);
            }
        }
    };
    assert_eq!(reply, Ok(ClientResponse::Stored));
    cluster.drain_until_idle([original]);
    cluster.tick_node(3);
    assert_eq!(fixture.version(), 2);
    assert_eq!(
        fixture.owner.owner_applies() - before_install,
        2 + u64::from(cut == SuccessorCut::Epoch)
    );
    assert_eq!(
        fixture.transport.acks.lock().unwrap().len() - before_apply,
        2 + usize::from(cut == SuccessorCut::Epoch)
    );
    if let Some(transport) = apply_failure {
        assert_eq!(transport.attempts.load(Ordering::Acquire), 2);
        assert!(transport.covered.load(Ordering::Acquire));
    }
    assert_eq!(proposals, 2);
    let effects: Vec<_> = cluster
        .node(3)
        .command_envelopes()
        .into_iter()
        .filter_map(|entry| match entry.command {
            hydracache::RaftMetadataCommand::CommitValuePrefix(prefix)
                if prefix.partition == fixture.partition =>
            {
                Some(prefix.version)
            }
            _ => None,
        })
        .collect();
    assert_eq!(effects, [1, 2]);
    let prefix = entry
        .owner
        .raft
        .partition_snapshot()
        .unwrap()
        .value_prefixes[&fixture.partition];
    assert_eq!(
        fixture
            .owner
            .assert_put_history(prefix, &[b"first", b"second"]),
        fixture.transport.replicas[0].assert_put_history(prefix, &[b"first", b"second"])
    );
    assert!(Instant::now() < deadline);
}

#[tokio::test(start_paused = true)]
async fn plan027_successor_election_uses_its_own_watch_and_confirms() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    let entry = Entry::new(backend);
    let placement = entry.placement(fixture.partition);
    let deadline = Instant::now() + BUDGET;
    let abandoned = entry.dispatch(
        Origin::Explicit,
        &placement,
        ClientRequestEnvelope::new("abandoned-before-election", put(b"first")),
        deadline,
    );
    {
        let mut abandoned = std::pin::pin!(abandoned);
        let (.., replies) =
            hold_round(&mut cluster, abandoned.as_mut(), &mut messages, false).await;
        cluster.drain_until_idle(replies);
        let original = tokio::select! {
            reply = abandoned.as_mut() => panic!("abandoned PUT completed: {reply:?}"),
            packet = messages.recv() => packet.unwrap(),
        };
        assert_eq!(
            original.decode().unwrap().get_msg_type(),
            MessageType::MsgPropose
        );
    }

    let successor = entry.dispatch(
        Origin::Unarmed,
        &placement,
        ClientRequestEnvelope::new("successor-with-election", put(b"second")),
        deadline,
    );
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let successor = put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, successor),
    );
    let mut successor = std::pin::pin!(successor);
    let (_, replies) = hold_round(&mut cluster, successor.as_mut(), &mut messages, false).await;
    cluster.drain_until_idle(replies);
    let predecessor = tokio::select! {
        reply = successor.as_mut() => panic!("completed before predecessor proposal: {reply:?}"),
        packet = messages.recv() => packet.unwrap(),
    };
    assert_eq!(
        predecessor.decode().unwrap().get_msg_type(),
        MessageType::MsgPropose
    );
    deliver_after_read_index(&mut cluster, predecessor);
    let (old, replies) = hold_round(&mut cluster, successor.as_mut(), &mut messages, false).await;
    fixture.transport.hold_ack.store(true, Ordering::Release);
    let (mut proposed, release) = fixture.owner.pause_put_reply();
    cluster.drain_until_idle(replies);
    tokio::select! {
        result = successor.as_mut() => panic!("completed before successor ACK: {result:?}"),
        entered = fixture.transport.entered.acquire() => entered.unwrap().forget(),
    }
    cluster.request_leadership_transfer(1, 3).unwrap();
    cluster.tick_node(3);
    fixture.transport.hold_ack.store(false, Ordering::Release);
    fixture.transport.release.add_permits(1);
    let (fresh, replies) = hold_round(&mut cluster, successor.as_mut(), &mut messages, false).await;
    assert_ne!(fresh, old);
    cluster.drain_until_idle(replies);
    let prefix = tokio::select! {
        result = successor.as_mut() => panic!("completed before successor proposal: {result:?}"),
        prefix = &mut proposed => prefix.unwrap(),
    };
    cluster.drain_until_idle(entry.owner.raft.take_outbound_messages());
    cluster.tick_node(3);
    cluster.propose_remove_voter(3, 1).unwrap();
    cluster.tick_node(3);
    release.send(()).unwrap();
    let (confirmation, replies) =
        hold_round(&mut cluster, successor.as_mut(), &mut messages, false).await;
    assert_ne!(confirmation, fresh);
    cluster.drain_until_idle(replies);
    assert_eq!(successor.await, Ok(ClientResponse::Stored));
    assert_eq!(fixture.version(), 2);
    assert_eq!(
        fixture
            .owner
            .assert_put_history(prefix, &[b"first", b"second"]),
        fixture.transport.replicas[0].assert_put_history(prefix, &[b"first", b"second"]),
    );
    #[cfg(feature = "od7-read-trace")]
    capture_initial_m3(
        "SuccessorElectionThenConfiguration",
        &paths.try_recv().unwrap(),
        &mut reads,
    );
}

#[tokio::test(start_paused = true)]
async fn plan027_confirmation_survives_multiple_elections() {
    election_during_put(ElectionCut::ReturnToOriginalLeader).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_confirmation_wait_ends_at_original_deadline() {
    election_during_put(ElectionCut::Deadline).await;
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum ElectionCut {
    BeforeEffect,
    BeforeEffectAfterRefresh,
    BeforeEffectThenEpoch,
    Continuation,
    ContinuationBeforeEffect,
    RevokedBeforeEffect,
    RevokedContinuationBeforeEffect,
    ContinuationThenConfiguration,
    HeldConfirmation,
    LeaderRemoved,
    LeaderRemovedBeforeEffect,
    NoWatch,
    TermOnly,
    UncommittedTerm,
    ReturnToOriginalLeader,
    Deadline,
}

fn same_term_leader_round_trip(owner: &RaftMetadataRuntime, term: u64) {
    for from in [3, 1] {
        let mut heartbeat = raft::eraftpb::Message {
            from,
            to: 2,
            term,
            ..Default::default()
        };
        heartbeat.set_msg_type(MessageType::MsgHeartbeat);
        owner
            .step(RaftWireMessage::encode(&heartbeat).unwrap())
            .unwrap();
        assert_eq!(owner.leader_id(), Some(from));
    }
    assert_eq!(owner.partition_snapshot().unwrap().term, term);
}

#[tokio::test(start_paused = true)]
async fn plan027_revoked_watch_stores_exact_proposal_without_confirmation() {
    for cut in [
        ElectionCut::RevokedBeforeEffect,
        ElectionCut::RevokedContinuationBeforeEffect,
    ] {
        election_during_put(cut).await;
    }
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_confirmation_retries_cancelled_transfer_during_probe() {
    cancelled_confirmation_transfer(false).await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_confirmation_retries_cancelled_transfer_after_proof() {
    cancelled_confirmation_transfer(true).await;
}

#[cfg(feature = "od7-read-trace")]
async fn cancelled_confirmation_transfer(after_proof: bool) {
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    cluster.request_leadership_transfer(1, 2).unwrap();
    cluster.tick_node(2);
    let gate = Arc::new(TesterHoldSecondProbe {
        inner: fixture.transport.clone(),
        calls: AtomicU64::new(0),
        entered: Semaphore::new(0),
        release: Semaphore::new(0),
    });
    if !after_proof {
        backend.value_transport = Some(gate.clone());
    }
    let entry = Entry::new(backend);
    let placement = entry.placement(fixture.partition);
    let (mut proposed, release) = fixture.owner.pause_put_reply();
    let deadline = Instant::now() + BUDGET;
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    let mut attempt = std::pin::pin!(put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(
            capture_reads,
            entry.dispatch(
                Origin::Unarmed,
                &placement,
                ClientRequestEnvelope::new("cancelled-transfer", put(b"first")),
                deadline,
            ),
        ),
    ));
    let (initial, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, true).await;
    cluster.drain_until_idle(replies);
    let prefix = tokio::select! {
        result = attempt.as_mut() => panic!("completed before proposal: {result:?}"),
        prefix = &mut proposed => prefix.unwrap(),
    };
    cluster.drain_until_idle(entry.owner.raft.take_outbound_messages());
    cluster.tick_node(2);
    assert_eq!(
        snapshot(&fixture).value_prefixes[&fixture.partition],
        prefix
    );
    start_wave(&mut cluster, &fixture.owner, unrelated);
    gate.calls.store(1, Ordering::Relaxed);
    release.send(()).unwrap();
    let lane = fixture.owner.lane(fixture.partition).unwrap();
    let (storage, previous_context) = if after_proof {
        let (context, replies) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, true).await;
        let storage = lane.storage.try_lock().unwrap();
        cluster.drain_until_idle(replies);
        assert!(futures_util::poll!(attempt.as_mut()).is_pending());
        (Some(storage), Some(context))
    } else {
        tokio::select! {
            outcome = attempt.as_mut() => panic!("completed during probe: {outcome:?}"),
            entered = gate.entered.acquire() => entered.unwrap().forget(),
        }
        (None, None)
    };
    let before = snapshot(&fixture);
    cluster.filters().add_filter(
        RaftPacketFilter::new()
            .message_type(MessageType::MsgTimeoutNow)
            .action(RaftFilterAction::Hold),
    );
    cluster.request_leadership_transfer(2, 3).unwrap();
    drop(storage);
    gate.release.add_permits(1);
    assert!(futures_util::poll!(attempt.as_mut()).is_pending());
    assert!(messages.try_recv().is_err());
    for _ in 0..20 {
        cluster.tick_node(2);
    }
    assert!(!cluster.filters().release_held().is_empty());
    cluster.filters().recover();
    let after = snapshot(&fixture);
    assert_eq!(entry.owner.raft.leader_id(), Some(2));
    assert_eq!(
        (
            after.term,
            after.epoch,
            after.applied_index,
            after.commit_index
        ),
        (
            before.term,
            before.epoch,
            before.applied_index,
            before.commit_index
        )
    );
    let (fresh, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, true).await;
    assert_ne!(fresh, initial);
    assert_ne!(Some(fresh), previous_context);
    cluster.drain_until_idle(replies);
    assert_eq!(attempt.as_mut().await, Ok(ClientResponse::Stored));
    let path = paths.try_recv().unwrap();
    assert_eq!(path.confirmations.len(), 2);
    capture_initial_m3(
        if after_proof {
            "CancelledTransferAfterProof"
        } else {
            "CancelledTransferDuringProbe"
        },
        &path,
        &mut reads,
    );
    let path = serde_json::to_value(path).unwrap();
    assert_eq!(
        path["confirmations"][0]["retry_reason"]["reason"],
        "leader_transfer"
    );
}

async fn election_during_put(cut: ElectionCut) {
    election_during_put_with_value(cut, b"first", "", None).await;
}

async fn election_during_put_with_value(
    cut: ElectionCut,
    value: &[u8],
    _case: &str,
    group: Option<Group>,
) {
    let refresh = cut == ElectionCut::BeforeEffectAfterRefresh;
    let revoked = matches!(
        cut,
        ElectionCut::RevokedBeforeEffect | ElectionCut::RevokedContinuationBeforeEffect
    );
    let continued = matches!(
        cut,
        ElectionCut::Continuation
            | ElectionCut::ContinuationBeforeEffect
            | ElectionCut::RevokedContinuationBeforeEffect
            | ElectionCut::ContinuationThenConfiguration
    );
    let effect_observed = !revoked
        && !matches!(
            cut,
            ElectionCut::BeforeEffect
                | ElectionCut::BeforeEffectAfterRefresh
                | ElectionCut::BeforeEffectThenEpoch
                | ElectionCut::ContinuationBeforeEffect
                | ElectionCut::LeaderRemovedBeforeEffect
        );
    let ordinary = revoked
        || matches!(
            cut,
            ElectionCut::TermOnly
                | ElectionCut::Continuation
                | ElectionCut::NoWatch
                | ElectionCut::BeforeEffect
                | ElectionCut::BeforeEffectAfterRefresh
                | ElectionCut::ContinuationBeforeEffect
        );
    let hold_confirmation = cut == ElectionCut::HeldConfirmation;
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = if let Some(group) = group {
        group
    } else if hold_confirmation {
        Group::with_backup_count(2, |member, replication| replica(member, replication, scope)).await
    } else {
        Group::new().await
    };
    let entry = Entry::new(backend);
    let placement = entry.placement(fixture.partition);
    let _occupied = (cut == ElectionCut::NoWatch)
        .then(|| entry.owner.watch_put_route(fixture.partition).unwrap().1);
    let (mut proposed, release) = fixture.owner.pause_put_reply();
    let deadline = Instant::now() + BUDGET;
    let attempt = entry.dispatch(
        Origin::Unarmed,
        &placement,
        ClientRequestEnvelope::new("election-put", put(value)),
        deadline,
    );
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let attempt = put_path::CAPTURE.scope(
        capture,
        crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, attempt),
    );
    let mut attempt = std::pin::pin!(attempt);
    fixture
        .transport
        .hold_ack
        .store(continued, Ordering::Release);
    let (initial, replies) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    let initial = if continued {
        cluster.drain_until_idle(replies);
        tokio::select! {
            result = attempt.as_mut() => panic!("completed before backup ACK: {result:?}"),
            entered = fixture.transport.entered.acquire() => entered.unwrap().forget(),
        }
        start_wave(&mut cluster, &fixture.owner, unrelated);
        fixture.transport.hold_ack.store(false, Ordering::Release);
        fixture.transport.release.add_permits(1);
        let (renewed, fresh) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert_ne!(renewed, initial);
        cluster.drain_until_idle(fresh);
        renewed
    } else if refresh {
        start_wave(&mut cluster, &fixture.owner, unrelated);
        let (renewed, fresh) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert_ne!(renewed, initial);
        cluster.drain_until_idle(replies.into_iter().chain(fresh));
        renewed
    } else {
        cluster.drain_until_idle(replies);
        initial
    };
    let prefix = tokio::select! {
        result = attempt.as_mut() => panic!("completed before proposal: {result:?}"),
        prefix = &mut proposed => prefix.unwrap(),
    };
    let proposal = entry.owner.raft.take_outbound_messages();
    let probes_before = fixture.transport.probe_calls.load(Ordering::Relaxed);
    let backups = fixture.transport.replicas.len() as u64;
    if effect_observed {
        cluster.drain_until_idle(proposal.clone());
        cluster.tick_node(1);
    }
    let view = || entry.owner.raft.partition_snapshot().unwrap();
    assert_eq!(
        view().value_prefixes.get(&fixture.partition).copied(),
        effect_observed.then_some(prefix),
    );
    let mut release = Some(release);
    let held = if hold_confirmation {
        start_wave(&mut cluster, &fixture.owner, unrelated);
        release.take().unwrap().send(()).unwrap();
        let (context, replies) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert_ne!(context, initial);
        assert_eq!(
            fixture.transport.probe_calls.load(Ordering::Relaxed),
            probes_before + backups
        );
        Some((context, replies))
    } else {
        None
    };
    if matches!(
        cut,
        ElectionCut::UncommittedTerm | ElectionCut::ReturnToOriginalLeader | ElectionCut::Deadline
    ) {
        start_wave(&mut cluster, &fixture.owner, unrelated);
    }
    let old_term = view().term;
    let delay_commit = matches!(cut, ElectionCut::UncommittedTerm | ElectionCut::Deadline);
    if delay_commit {
        cluster.filters().add_filter(
            RaftPacketFilter::new()
                .to(3)
                .message_type(MessageType::MsgAppendResponse)
                .action(RaftFilterAction::Hold),
        );
    }
    if revoked {
        let before = view();
        same_term_leader_round_trip(&entry.owner.raft, old_term);
        assert_eq!(view().epoch, before.epoch);
        assert!(!view().value_prefixes.contains_key(&fixture.partition));
    } else if matches!(
        cut,
        ElectionCut::LeaderRemoved | ElectionCut::LeaderRemovedBeforeEffect
    ) {
        let removal = cluster.node(1).request_remove_voter(1).unwrap();
        if cut == ElectionCut::LeaderRemovedBeforeEffect {
            // Enter P on the leader while removal is uncommitted. The owner
            // then applies the removal followed by P in the same term.
            let mut outbound = Vec::new();
            for message in proposal.iter().cloned() {
                assert_eq!(message.to, 1);
                outbound.extend(cluster.node(1).step(message).unwrap());
            }
            let replies = removal
                .into_iter()
                .chain(outbound)
                .flat_map(|message| cluster.node(message.to).step(message).unwrap());
            let last_ack = replies
                .filter(|reply| reply.from == 2)
                .max_by_key(|reply| reply.decode().unwrap().index)
                .unwrap();
            cluster.drain_until_idle([last_ack]);
        } else {
            cluster.drain_until_idle(removal);
        }
        cluster.tick_node(1);
        assert_eq!(entry.owner.raft.voter_ids().unwrap(), vec![2, 3]);
        assert_eq!(entry.owner.raft.leader_id(), Some(1));
        assert_eq!(view().value_prefixes[&fixture.partition], prefix);
        release.take().unwrap().send(()).unwrap();
        assert!(futures_util::poll!(attempt.as_mut()).is_pending());
        assert!(messages.try_recv().is_err());
        assert_eq!(
            fixture.transport.probe_calls.load(Ordering::Relaxed),
            probes_before
        );
        let other_owner = fixture.owner.placement(&view(), unrelated).unwrap().primary;
        assert!(entry
            .owner
            .raft
            .watch_put(unrelated, &other_owner, 1)
            .unwrap()
            .1
            .is_none());
        cluster.campaign(3);
    } else {
        cluster.request_leadership_transfer(1, 3).unwrap();
    }
    if !revoked {
        cluster.tick_node(3);
        assert_eq!(entry.owner.raft.leader_id(), Some(3));
        assert!(view().term > old_term);
    }
    if cut == ElectionCut::ContinuationThenConfiguration {
        cluster.propose_remove_voter(3, 1).unwrap();
        cluster.tick_node(if revoked { 1 } else { 3 });
        assert_eq!(entry.owner.raft.voter_ids().unwrap(), vec![2, 3]);
    }
    if !effect_observed && cut != ElectionCut::LeaderRemovedBeforeEffect {
        cluster.drain_until_idle(proposal);
        cluster.tick_node(3);
        assert_eq!(view().value_prefixes[&fixture.partition], prefix);
        if cut == ElectionCut::BeforeEffectThenEpoch {
            start_wave(&mut cluster, &fixture.owner, unrelated);
        }
    }
    if let Some(release) = release {
        release.send(()).unwrap();
    }
    if delay_commit {
        for millis in [0, 5, 10, 20] {
            tokio::time::advance(Duration::from_millis(millis)).await;
            assert!(futures_util::poll!(attempt.as_mut()).is_pending());
            assert!(
                messages.try_recv().is_err(),
                "issued before current-term commit"
            );
            assert_eq!(
                fixture.transport.probe_calls.load(Ordering::Relaxed),
                probes_before,
                "probed before current-term commit"
            );
        }
        if cut != ElectionCut::Deadline {
            cluster.filters().recover();
            let held = cluster.filters().release_held();
            assert!(!held.is_empty());
            cluster.drain_until_idle(held);
            cluster.tick_node(3);
        }
    }
    if ordinary {
        tokio::select! {
            biased;
            message = messages.recv() => panic!("ordinary PUT requested a new ReadIndex: {message:?}"),
            result = attempt.as_mut() => assert_eq!(result, Ok(ClientResponse::Stored)),
        }
        assert_eq!(
            fixture.transport.probe_calls.load(Ordering::Relaxed),
            probes_before
        );
        assert_eq!(view().epoch, prefix.epoch);
        #[cfg(feature = "od7-read-trace")]
        capture_initial_m3(
            match cut {
                ElectionCut::BeforeEffect => "BeforeEffectTermOnly",
                ElectionCut::BeforeEffectAfterRefresh => "BeforeEffectAfterRefresh",
                ElectionCut::Continuation => "ContinuationTermOnly",
                ElectionCut::ContinuationBeforeEffect => "ContinuationBeforeEffectTermOnly",
                ElectionCut::RevokedBeforeEffect => "RevokedBeforeEffect",
                ElectionCut::RevokedContinuationBeforeEffect => "RevokedContinuationBeforeEffect",
                ElectionCut::NoWatch => "UnregisteredTermOnly",
                _ => "AppliedTermOnly",
            },
            &paths.try_recv().unwrap(),
            &mut reads,
        );
    } else if cut == ElectionCut::Deadline {
        tokio::time::advance(deadline - Instant::now()).await;
        assert_eq!(attempt.as_mut().await, Err(ambiguous()));
        assert_eq!(Instant::now(), deadline);
        assert_eq!(
            fixture.transport.probe_calls.load(Ordering::Relaxed),
            probes_before
        );
    } else {
        let (context, replies) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        assert_ne!(context, initial);
        assert_eq!(
            fixture.transport.probe_calls.load(Ordering::Relaxed),
            probes_before + backups * if hold_confirmation { 2 } else { 1 },
        );
        if let Some((old_context, old_replies)) = held {
            assert_ne!(context, old_context);
            cluster.drain_until_idle(old_replies);
            assert!(futures_util::poll!(attempt.as_mut()).is_pending());
        }
        let replies = if cut == ElectionCut::ReturnToOriginalLeader {
            let term = view().term;
            cluster.request_leadership_transfer(3, 1).unwrap();
            cluster.tick_node(1);
            assert_eq!(entry.owner.raft.leader_id(), Some(1));
            assert!(view().term > term);
            let (new_context, fresh) =
                hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
            assert_ne!(new_context, initial);
            assert_ne!(new_context, context);
            cluster.drain_until_idle(replies);
            assert!(futures_util::poll!(attempt.as_mut()).is_pending());
            assert_eq!(
                fixture.transport.probe_calls.load(Ordering::Relaxed),
                probes_before + 2 * backups
            );
            fresh
        } else {
            replies
        };
        cluster.drain_until_idle(replies);
        assert_eq!(attempt.as_mut().await, Ok(ClientResponse::Stored));
        #[cfg(feature = "od7-read-trace")]
        if matches!(
            cut,
            ElectionCut::ContinuationThenConfiguration
                | ElectionCut::BeforeEffectThenEpoch
                | ElectionCut::HeldConfirmation
                | ElectionCut::LeaderRemoved
                | ElectionCut::LeaderRemovedBeforeEffect
                | ElectionCut::UncommittedTerm
        ) {
            let path = paths.try_recv().unwrap();
            if cut == ElectionCut::LeaderRemovedBeforeEffect {
                let evidence = serde_json::to_value(&path).unwrap();
                assert_eq!(
                    evidence["continuity"]["authority_changes"][0]["reason"],
                    "leader_removed"
                );
                assert_eq!(evidence["continuity"]["effect_cut"]["leader"], 0);
            }
            capture_initial_m3(
                match cut {
                    ElectionCut::ContinuationThenConfiguration => "ContinuationConfiguration",
                    ElectionCut::BeforeEffectThenEpoch => "BeforeEffectThenEpoch",
                    ElectionCut::HeldConfirmation => "AppliedLeaderLeave",
                    ElectionCut::LeaderRemoved => "AppliedLeaderRemoved",
                    ElectionCut::LeaderRemovedBeforeEffect => _case,
                    _ => "AppliedUncommittedTerm",
                },
                &path,
                &mut reads,
            );
        }
    }
    if cut != ElectionCut::Deadline {
        assert!(Instant::now() < deadline);
    }
    assert!(messages.try_recv().is_err());
    assert_eq!(view().value_prefixes[&fixture.partition], prefix);
    assert_eq!(prefix.version, 1);
    assert_eq!(
        prefix.epoch.value(),
        placement.epoch.value() + u64::from(refresh || continued)
    );
    let history = fixture.owner.assert_put_history(prefix, &[value]);
    for replica in &fixture.transport.replicas {
        assert_eq!(replica.assert_put_history(prefix, &[value]), history);
        assert_eq!(replica.replica_applies(), 1 + u64::from(continued));
    }
    assert_eq!(fixture.owner.owner_applies(), 1 + u64::from(continued));
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum DirectRefreshCase {
    RouteProof,
    ReadBack,
    AtDeadline,
    ThenEpoch,
}

async fn direct_refresh(leader: bool, case: DirectRefreshCase) {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    if leader {
        cluster.request_leadership_transfer(1, 2).unwrap();
        cluster.tick_node(2);
    }
    assert_eq!(cluster.leader_id(), Some(if leader { 2 } else { 1 }));
    let images = journal_images(&fixture);
    let entry = Entry::new(backend);
    let original = entry.placement(fixture.partition);
    let before = entry.owner.raft.partition_snapshot().unwrap();
    let initial_time = Instant::now();
    let deadline = initial_time + BUDGET;
    let envelope = ClientRequestEnvelope::new("direct-put", put(b"first"));
    let at_deadline = case == DirectRefreshCase::AtDeadline;
    let checkpoint = at_deadline.then(|| fixture.owner.reply_checkpoint.pause());
    let attempt = entry.dispatch(Origin::Unarmed, &original, envelope, deadline);
    #[cfg(feature = "od7-read-trace")]
    let initial_observation = Arc::new(std::sync::OnceLock::new());
    #[cfg(feature = "od7-read-trace")]
    let attempt =
        crate::imap_owner_read::CAPTURE_INITIAL.scope(initial_observation.clone(), attempt);
    let armed = Arc::new(tokio::sync::Notify::new());
    let resume = Arc::new(tokio::sync::Notify::new());
    let second_epoch = case == DirectRefreshCase::ThenEpoch;
    let attempt = PUT_ROUTE_TEST_GATE.scope((armed.clone(), resume.clone(), true), attempt);
    let mut attempt = std::pin::pin!(attempt);
    resume.notify_one();

    let (first_context, late) =
        hold_round(&mut cluster, attempt.as_mut(), &mut messages, leader).await;
    if second_epoch {
        armed.notified().await;
    }
    assert_held_lane(&fixture);
    assert_untouched(&fixture, &images);
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let current = entry.placement(fixture.partition);
    let refreshed = entry.owner.raft.partition_snapshot().unwrap();
    assert_eq!(current.epoch.value(), original.epoch.value() + 1);
    assert_eq!(current.primary, original.primary);
    assert_eq!(current.backups, original.backups);
    assert_eq!(refreshed.term, before.term);
    tokio::time::advance(BUDGET / 2).await;
    let (second_context, fresh) =
        hold_round(&mut cluster, attempt.as_mut(), &mut messages, leader).await;
    assert_ne!(first_context, second_context);
    #[cfg(feature = "od7-read-trace")]
    {
        use hydracache_cluster_raft::{ReadIndexCallerOutcome, ReadIndexRetirementReason};
        let first = initial_observation.get().unwrap().snapshot();
        let retired = first.retired.unwrap();
        assert_eq!(first.context.as_slice(), first_context);
        assert_eq!(first.caller, ReadIndexCallerOutcome::ChannelClosed);
        assert_eq!(retired.reason, ReadIndexRetirementReason::AuthorityChanged);
        assert_eq!(first.issued.epoch, original.epoch);
        assert_eq!(retired.authority.epoch, current.epoch);
        assert_eq!(
            first.issued.configuration_index,
            retired.authority.configuration_index
        );
        assert!(retired.changes.epoch && !retired.changes.eligible);
        eprintln!("PLAN019 first_read={first:?}");
    }
    cluster.drain_until_idle(late);
    tokio::select! {
        biased;
        result = attempt.as_mut() => panic!("old proof produced an outcome: {result:?}"),
        _ = ready(()) => {}
    }
    assert_held_lane(&fixture);
    assert_untouched(&fixture, &images);
    eprintln!(
        "PLAN019 leader={:?} owner_is_leader={leader} term={} epoch={:?}->{:?} roles={:?}/{:?}          first={first_context:02x?} second={second_context:02x?} remaining={:?} installs=0/0",
        cluster.leader_id(),
        before.term,
        original.epoch,
        current.epoch,
        current.primary,
        current.backups,
        deadline - Instant::now(),
    );

    cluster.drain_until_idle(fresh);
    if second_epoch {
        tokio::select! {
            reply = attempt.as_mut() => panic!("finished before second proof fence: {reply:?}"),
            () = armed.notified() => {}
        }
        cancel_wave(&mut cluster, current.epoch);
        assert_eq!(
            entry.placement(fixture.partition).epoch.value(),
            current.epoch.value() + 1
        );
    }
    resume.notify_one();
    let (current, refreshed) = if second_epoch {
        let (third, latest) =
            hold_round(&mut cluster, attempt.as_mut(), &mut messages, leader).await;
        assert_ne!(third, first_context);
        assert_ne!(third, second_context);
        assert_untouched(&fixture, &images);
        cluster.drain_until_idle(latest);
        resume.notify_one();
        (
            entry.placement(fixture.partition),
            entry.owner.raft.partition_snapshot().unwrap(),
        )
    } else {
        (current, refreshed)
    };
    if let Some((mut proposed, release)) = checkpoint {
        let prefix = tokio::select! {
            result = attempt.as_mut() => panic!("completed before proposal checkpoint: {result:?}"),
            prefix = &mut proposed => prefix.unwrap(),
        };
        for message in entry.owner.raft.take_outbound_messages() {
            deliver_after_read_index(&mut cluster, message);
        }
        cluster.tick_node(cluster.leader_id().unwrap());
        assert_eq!(
            entry
                .owner
                .raft
                .partition_snapshot()
                .unwrap()
                .value_prefixes[&fixture.partition],
            prefix
        );
        tokio::time::advance(deadline - Instant::now()).await;
        release.send(()).unwrap();
    }
    let response = loop {
        tokio::select! {
            result = attempt.as_mut() => break result,
            Some(message) = messages.recv() => {
                deliver_after_read_index(&mut cluster, message);
            }
        }
    };
    // The quorum can complete the PUT while an append to another voter is queued.
    loop {
        match messages.try_recv() {
            Ok(message) => deliver_after_read_index(&mut cluster, message),
            Err(TryRecvError::Empty) => break,
            Err(error) => panic!("recorded transport: {error}"),
        }
    }
    if at_deadline {
        assert_eq!(response, Err(ambiguous()));
        assert_eq!(Instant::now(), deadline);
    } else {
        assert_eq!(response, Ok(ClientResponse::Stored));
        assert!(Instant::now() < deadline);
    }
    let prefix = durable_attempt(&fixture, None);
    assert_eq!((prefix.epoch, prefix.version), (current.epoch, 1));
    let after = entry.owner.raft.partition_snapshot().unwrap();
    assert_eq!(after.applied_index, after.commit_index);
    assert_eq!(after.commit_index, refreshed.commit_index + 1);
    assert_eq!(after.value_prefixes[&fixture.partition], prefix);
    let backup = snapshot(&fixture);
    assert_eq!(
        backup.value_prefixes.get(&fixture.partition),
        Some(&prefix),
        "backup voter 3 must apply the PUT certificate"
    );
    assert_images(&fixture, prefix, 0);
    assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
    if case == DirectRefreshCase::RouteProof {
        assert_eq!(backup.commit_index, after.commit_index);
        return;
    }

    let owner_image = fixture.owner.assert_put_history(prefix, &[b"first"]);
    assert_eq!(
        owner_image,
        fixture.transport.replicas[0].assert_put_history(prefix, &[b"first"])
    );

    let (ns, key) = parts();
    let envelope = ClientRequestEnvelope::new("refresh-get", ClientRequest::Get { ns, key });
    let get = entry.dispatch(Origin::Unarmed, &current, envelope, Instant::now() + BUDGET);
    tokio::pin!(get);
    let value = loop {
        tokio::select! {
            result = &mut get => break result,
            Some(message) = messages.recv() => cluster.drain_until_idle([message]),
        }
    };
    assert_eq!(
        value,
        Ok(ClientResponse::Value {
            value: Some(b"first".to_vec())
        })
    );
    eprintln!(
        "PLAN019 at_deadline={at_deadline} response={response:?} applied={} commit={}         proposals=1 installs=1/1 event_version=1 GET=1 image={owner_image:02x?}",
        after.applied_index, after.commit_index,
    );
}

#[tokio::test(start_paused = true)]
async fn plan019_refresh_cancel() {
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
    let envelope = ClientRequestEnvelope::new("cancel-put", put(b"first"));
    let mut attempt = Box::pin(entry.dispatch(Origin::Unarmed, &original, envelope, deadline));
    let (_, late) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let (_, fresh) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
    assert_held_lane(&fixture);
    drop(attempt);
    cluster.drain_until_idle(late.into_iter().chain(fresh));
    assert!(fixture
        .owner
        .lane(fixture.partition)
        .unwrap()
        .writer
        .try_acquire()
        .is_ok());
    assert_eq!(fixture.owner.writes.available_permits(), MAX_WRITES);
    let reserved: Vec<_> = (0..256)
        .map(|_| entry.owner.raft.begin_read_index().unwrap().0)
        .collect();
    drop(reserved);
    assert_untouched(&fixture, &images);
    assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
}

#[tokio::test(start_paused = true)]
async fn plan007_original_route_is_preserved_when_explicit_or_scoped() {
    for (origin, scoped) in [(Origin::Explicit, false), (Origin::Unarmed, true)] {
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
async fn plan027_pending_refresh_obeys_the_original_deadline_after_each_epoch() {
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
            std::pin::pin!(entry.dispatch(Origin::Unarmed, &placement, envelope, deadline));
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
            let previous = fresh.decode().unwrap().entries;
            cluster.drain_until_idle([fresh]);
            let third = next_read_index(attempt.as_mut(), &mut messages).await;
            let held = hold_response(&mut cluster, third);
            assert_ne!(held.decode().unwrap().entries, previous);
            assert!(Instant::now() < deadline);
            assert_eq!(
                attempt.await.unwrap_err().code,
                ClientErrorCode::DeadlineExceeded
            );
            cluster.drain_until_idle([held]);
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
            std::pin::pin!(entry.dispatch(Origin::Unarmed, &original, envelope, deadline));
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

#[tokio::test(start_paused = true)]
async fn plan019_route_requires_the_original_placement_scope_and_partition() {
    let Group {
        mut cluster,
        fixture,
        backend,
        unrelated,
        ..
    } = Group::new().await;
    let replication = ReplicationConfig {
        replication_factor: 3,
        sync_backups: 2,
        ..fixture.owner.replication
    };
    let make_entry = |operations| {
        let local = fixture.owner.local.clone();
        let replica = Arc::new(
            ValueReplica::with_journal(
                ValueJournal::temporary(),
                local.clone(),
                scope(),
                replication,
            )
            .unwrap()
            .with_operations(operations),
        );
        let read = RaftOwnerReadBackend::new(
            backend.raft.clone(),
            backend.raft_transport.clone(),
            replica.clone(),
            local,
            D2_PARTITION_COUNT,
            replication,
        );
        Entry::new(ValueBackend {
            raft: backend.raft.clone(),
            raft_transport: backend.raft_transport.clone(),
            value_transport: None,
            replica,
            read,
        })
    };
    let entry = make_entry(None);
    let original = entry.placement(fixture.partition);
    let term = entry.owner.raft.snapshot().term;
    let scope = entry.routed.event_scope();
    start_wave(&mut cluster, &fixture.owner, unrelated);
    let snapshot = entry.owner.raft.partition_snapshot().unwrap();
    let mut payload = serde_json::json!({
        "version": 1, "epoch": original.epoch,
        "target": original.primary, "source": original.primary,
        "partition": original.partition, "principal": entry.identity.client_id(),
        "tenant": entry.identity.tenant(), "expires_at_ms": u64::MAX,
        "envelope": ClientRequestEnvelope::new("route-check", put(b"first")),
    });
    let matched = |body: &serde_json::Value, backups: &[PartitionMember], expected_scope| {
        let call = serde_json::from_value(body.clone()).unwrap();
        entry
            .routed
            .direct_put_refresh_epoch(&call, backups, term, expected_scope, &snapshot)
    };
    assert_eq!(
        matched(&payload, &original.backups, scope),
        Some(snapshot.epoch)
    );
    assert_eq!(matched(&payload, &original.backups, [0; 32]), None);
    assert_eq!(
        matched(&payload, std::slice::from_ref(&original.primary), scope),
        None,
    );
    assert_eq!(original.backups.len(), 2);
    let mut reversed = original.backups.clone();
    reversed.reverse();
    assert_eq!(matched(&payload, &reversed, scope), None);
    let mut replaced = original.backups.clone();
    replaced[0].generation = replaced[0].generation.next();
    assert_eq!(matched(&payload, &replaced, scope), None);
    let mut wrong_access = payload.clone();
    wrong_access["principal"] = serde_json::json!("unadmitted");
    assert_eq!(matched(&wrong_access, &original.backups, scope), None);
    wrong_access["principal"] = payload["principal"].clone();
    wrong_access["tenant"] = serde_json::json!("other");
    assert_eq!(matched(&wrong_access, &original.backups, scope), None);
    let incompatible = make_entry(Some(Arc::new(crate::imap_ops::IMapOps::new(
        Default::default(),
    ))));
    let call = serde_json::from_value(payload.clone()).unwrap();
    assert_eq!(
        incompatible.routed.direct_put_refresh_epoch(
            &call,
            &original.backups,
            term,
            scope,
            &snapshot
        ),
        None,
    );
    payload["target"] = serde_json::json!(original.backups[0]);
    assert_eq!(matched(&payload, &original.backups, scope), None);
    payload["target"] = serde_json::json!(original.primary);
    payload["partition"] = serde_json::json!(unrelated);
    assert_eq!(matched(&payload, &original.backups, scope), None);
}

#[tokio::test(start_paused = true)]
async fn plan019_route_excluded_mutations_use_one_attempt() {
    for case in ["cas", "ttl", "bulk"] {
        let Group {
            mut cluster,
            fixture,
            backend,
            mut messages,
            unrelated,
        } = Group::new().await;
        let images = journal_images(&fixture);
        let mut profile = deadline_profile();
        if case == "ttl" {
            profile.chrony = Some(crate::config::IMapChronyConfig {
                chronyc: Default::default(),
                references: Vec::new(),
                sample_interval_ms: 10,
                policy: crate::imap_chrony::ChronyPolicy {
                    maximum_uncertainty_ms: 1,
                    maximum_snapshot_age_ms: 1,
                    maximum_reference_age_ms: 1,
                    maximum_acquisition_ms: 1,
                    maximum_drift_ppm: 1,
                },
            });
        }
        let entry = Entry::with_profile(backend, profile);
        let placement = entry.placement(fixture.partition);
        let deadline = Instant::now() + BUDGET;
        let (ns, key) = parts();
        let request = match case {
            "cas" => ClientRequest::CompareAndSet {
                ns,
                key,
                expected: CasExpectation::Exact(b"first".to_vec()),
                new_value: b"first".to_vec(),
                level: LockConsistency::Quorum,
            },
            "ttl" => ClientRequest::Put {
                ns,
                key,
                value: b"first".to_vec(),
                ttl_ms: Some(50),
                dimensions: Vec::new(),
            },
            _ => put(b"first"),
        };
        let envelope = ClientRequestEnvelope::new("excluded-put", request);
        let mut attempt = std::pin::pin!(async {
            if case == "bulk" {
                let (batches, unassigned) = entry
                    .routed
                    .group_batch(
                        entry.identity.client_id(),
                        entry.identity.tenant(),
                        u64::MAX,
                        vec![envelope],
                    )
                    .unwrap();
                assert!(unassigned.is_empty());
                let [batch]: [_; 1] = batches.try_into().unwrap();
                let [result]: [_; 1] = entry.routed.call_batch(&batch).await.try_into().unwrap();
                assert!(result.applied.is_none());
                result.outcome
            } else {
                entry
                    .dispatch(Origin::Unarmed, &placement, envelope, deadline)
                    .await
            }
        });
        let (_, late) = hold_round(&mut cluster, attempt.as_mut(), &mut messages, false).await;
        start_wave(&mut cluster, &fixture.owner, unrelated);
        cluster.drain_until_idle(late);
        assert_eq!(
            attempt.await,
            Err(crate::imap_owner_read::unavailable()),
            "{case}"
        );
        assert_untouched(&fixture, &images);
        assert!(Instant::now() < deadline);
        assert!(matches!(messages.try_recv(), Err(TryRecvError::Empty)));
    }
}
