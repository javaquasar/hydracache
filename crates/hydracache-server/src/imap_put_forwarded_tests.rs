use super::super::transitions::{assert_read, membership};
use super::*;
use hydracache_cluster_raft::InMemoryRaftLogStore;
use pending::journal_cost::{Cost, COST};
use std::cell::Cell;
use std::future::Future;
use std::pin::Pin;

#[tokio::test(start_paused = true)]
async fn plan027_b33c_ingress_behind_same_owner() {
    use crate::imap_hc2_route::BEFORE_FORWARDED_PUT_SNAPSHOT;

    let Group {
        cluster,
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
    let cluster = Arc::new(std::sync::Mutex::new(cluster));
    let hook_cluster = cluster.clone();
    let owner = fixture.owner.clone();
    let advanced = AtomicBool::new(false);
    let advance = Box::new(move || {
        if !advanced.swap(true, Ordering::Relaxed) {
            start_wave(&mut hook_cluster.lock().unwrap(), &owner, unrelated);
        }
    });
    let mut put = std::pin::pin!(forward(
        &dispatcher,
        b"after refusal",
        Instant::now() + WRITE_WAIT,
    ));
    let first = BEFORE_FORWARDED_PUT_SNAPSHOT.sync_scope(advance, || {
        put.as_mut()
            .poll(&mut std::task::Context::from_waker(std::task::Waker::noop()))
    });
    let mut cluster = Arc::try_unwrap(cluster).ok().unwrap().into_inner().unwrap();
    let result = match first {
        std::task::Poll::Ready(result) => result,
        std::task::Poll::Pending => drive(&mut cluster, &mut messages, put.as_mut()).await,
    };
    assert_eq!(result, Ok(ClientResponse::Stored));
    assert_eq!(bridge.unwrap().calls.load(Ordering::Relaxed), 2);
    assert_eq!(fixture.owner.owner_applies(), 1);
    let prefix = raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition];
    assert_eq!(prefix.version, 1);
    assert_eq!(
        fixture
            .owner
            .assert_put_history(prefix, &[b"after refusal"]),
        fixture.transport.replicas[0].assert_put_history(prefix, &[b"after refusal"]),
    );
    assert_single_prefix_proposal(&cluster, prefix);
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum RefreshCase {
    Remote,
    Local,
    FinalSnapshot {
        millis: u64,
        remote: bool,
    },
    SecondCallWaitsThenReauthorizes,
    Identical {
        lose_second: bool,
    },
    InterveningWrite,
    SourceReadmission,
    DrainAfterRefusal,
    DrainAfterSendTrace,
    DrainInTransport,
    #[cfg(feature = "od7-read-trace")]
    LoseStoredReply,
    #[cfg(feature = "od7-read-trace")]
    CancelRefresh,
    #[cfg(feature = "od7-read-trace")]
    CancelOwnerWait,
    #[cfg(feature = "od7-read-trace")]
    DrainBeforeDispatch,
    #[cfg(feature = "od7-read-trace")]
    DeadlineBeforeFirstSend,
    #[cfg(feature = "od7-read-trace")]
    DeadlineBeforeOwnerCall,
    #[cfg(feature = "od7-read-trace")]
    NoOwnerTransport,
    #[cfg(feature = "od7-read-trace")]
    RouteRefused,
    #[cfg(feature = "od7-read-trace")]
    IngressRefused,
    HttpDeadline {
        send_no: usize,
        offset_ms: i8,
    },
    WaitUntilApplied,
    WaitBudgetStops,
    LostRefusal,
    MalformedRefusal {
        field: &'static str,
        variant: &'static str,
    },
    SecondRefusal,
}

struct RefreshLink {
    receivers: Vec<Arc<RoutedValueBackend<InMemoryRaftLogStore>>>,
    replicas: Arc<PeerTransport>,
    ingress: PartitionMember,
    calls: Mutex<Vec<serde_json::Value>>,
    lose_reply: bool,
    resume_first: Option<Arc<tokio::sync::Notify>>,
    case: RefreshCase,
    operations: Arc<IMapOps>,
}

#[async_trait::async_trait]
impl ReplicaTransport for RefreshLink {
    async fn apply(&self, message: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        self.replicas.apply(message).await
    }

    async fn probe(&self, message: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        self.replicas.probe(message).await
    }

    async fn call_owner(
        &self,
        call: &crate::imap_hc2_route::OwnerCall,
        deadline: Option<tokio::time::Instant>,
    ) -> Result<crate::imap_hc2_route::OwnerReply, OwnerCallError> {
        let payload = serde_json::to_value(call).unwrap();
        let call_no = {
            let mut calls = self.calls.lock().unwrap();
            calls.push(payload.clone());
            calls.len()
        };
        let http_offset = match self.case {
            RefreshCase::HttpDeadline { send_no, offset_ms } if call_no == send_no => {
                Some(offset_ms)
            }
            _ => None,
        };
        if let Some(offset_ms) = http_offset {
            use crate::grid_host::{test_owner_sink, BEFORE_VALUE_HTTP_SEND};

            let sink = test_owner_sink(
                self.ingress.node.clone(),
                call.target.node.clone(),
                "owner.invalid".into(),
            );
            let remaining = deadline.unwrap() - Instant::now();
            let delay = match offset_ms {
                -1 => remaining - Duration::from_millis(1),
                0 => remaining,
                1 => remaining + Duration::from_millis(1),
                _ => unreachable!(),
            };
            return BEFORE_VALUE_HTTP_SEND
                .scope(delay, sink.call_owner(call, deadline))
                .await;
        }
        let owner = self
            .receivers
            .iter()
            .find(|owner| owner.local_member() == &call.target)
            .expect("an OwnerCall must select a configured receiver");
        let peer = self.ingress.node.as_str();
        #[cfg(feature = "od7-read-trace")]
        let peer = if self.case == RefreshCase::RouteRefused {
            "wrong-peer"
        } else {
            peer
        };
        let reply = owner
            .receive(
                peer,
                call.epoch.value(),
                serde_json::from_value(payload).unwrap(),
            )
            .await;
        #[cfg(feature = "od7-read-trace")]
        if call_no == 2 && self.case == RefreshCase::LoseStoredReply {
            assert_eq!(reply.outcome, Ok(ClientResponse::Stored));
            return Err(crate::imap_hc2_route::transport_unavailable().into());
        }
        if call_no == 1 {
            if let RefreshCase::MalformedRefusal { field, variant } = self.case {
                let bytes = serde_json::json!({
                    "route":"replicate", "handled_by":call.target.node,
                    "payload_len":8, "application":reply,
                })
                .to_string();
                let canonical = format!(r#""{field}":"{variant}""#);
                assert!(bytes.contains(&canonical));
                let bytes =
                    bytes.replace(&canonical, &format!(r#""{field}":{{"{variant}":null}}"#));
                return crate::imap_hc2_route::put_ack::decode(
                    bytes.as_bytes(),
                    &call.target.node,
                    8,
                )
                .map_err(Into::into);
            }
            if let Some(resume) = &self.resume_first {
                assert!(reply
                    .outcome
                    .as_ref()
                    .unwrap_err()
                    .message
                    .starts_with("imap_owner_not_started_v1 "));
                resume.notified().await;
            }
        }
        if call_no == 2 && self.case == (RefreshCase::Identical { lose_second: true }) {
            assert!(reply
                .outcome
                .unwrap_err()
                .message
                .starts_with("imap_owner_not_started_v1 "));
            return Err(crate::imap_hc2_route::transport_unavailable().into());
        }
        if self.lose_reply {
            assert!(reply
                .outcome
                .unwrap_err()
                .message
                .starts_with("imap_owner_not_started_v1 "));
            Err(crate::imap_hc2_route::transport_unavailable().into())
        } else {
            Ok(reply)
        }
    }
}

#[cfg(feature = "od7-read-trace")]
tokio::task_local! { static CAPTURE_FORWARD_REFRESH: (); }

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_6d_capture_refresh() {
    for (name, case) in [
        ("Remote", RefreshCase::Remote),
        ("Local", RefreshCase::Local),
        ("SameOwner", RefreshCase::WaitUntilApplied),
        (
            "SecondCallWaitsThenReauthorizes",
            RefreshCase::SecondCallWaitsThenReauthorizes,
        ),
        ("RefreshRefused", RefreshCase::WaitBudgetStops),
        ("SecondNotStarted", RefreshCase::SecondRefusal),
        (
            "DeadlineBeforeFirstSend",
            RefreshCase::DeadlineBeforeFirstSend,
        ),
        (
            "DeadlineBeforeOwnerCall",
            RefreshCase::DeadlineBeforeOwnerCall,
        ),
        ("NoOwnerTransport", RefreshCase::NoOwnerTransport),
        ("RouteRefused", RefreshCase::RouteRefused),
        ("IngressRefused", RefreshCase::IngressRefused),
        ("DrainBeforeSecond", RefreshCase::DrainAfterSendTrace),
        ("DrainAfterTransfer", RefreshCase::DrainInTransport),
        ("LostRefusal", RefreshCase::LostRefusal),
        ("LostStored", RefreshCase::LoseStoredReply),
        ("CancelRefresh", RefreshCase::CancelRefresh),
        ("CancelOwnerWait", RefreshCase::CancelOwnerWait),
        ("DrainBeforeDispatch", RefreshCase::DrainBeforeDispatch),
    ] {
        eprintln!("PLAN027_6D_BEGIN {name}");
        CAPTURE_FORWARD_REFRESH.scope((), refresh_case(case)).await;
        eprintln!("PLAN027_6D_END {name}");
    }
    for (name, send_no, offset) in [
        ("FirstDeadline", 1, 0),
        ("SecondDeadline", 2, 0),
        ("SecondLost", 2, -1),
    ] {
        eprintln!("PLAN027_6D_BEGIN {name}");
        CAPTURE_FORWARD_REFRESH
            .scope(
                (),
                check_http_deadline_after_request_preparation(send_no, offset),
            )
            .await;
        eprintln!("PLAN027_6D_END {name}");
    }
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_6d_capture_stopped_replay() {
    for (name, case) in [
        ("StoppedStored", RefreshCase::WaitUntilApplied),
        ("StoppedRefused", RefreshCase::IngressRefused),
        ("StoppedLostStored", RefreshCase::LoseStoredReply),
    ] {
        eprintln!("PLAN027_6D_BEGIN {name}");
        capture_stopped_replay(case).await;
        eprintln!("PLAN027_6D_END {name}");
    }
}

#[cfg(feature = "od7-read-trace")]
async fn capture_stopped_replay(case: RefreshCase) {
    use crate::imap_hc2_route::BEFORE_FORWARDED_PUT_SNAPSHOT;
    use crate::imap_owner_read::initial_put_read_index_tests::record_requests;

    fn clean_scope() -> ReplicaReadScope {
        ReplicaReadScope::new(
            "w10i".into(),
            Namespace::new("hc2").unwrap(),
            NonZeroU64::MIN,
            crate::imap_hc2_route::decode_key,
        )
    }

    let names = ["member-0", "member-1", "member-2"];
    let voters = names.map(|name| crate::grid_host::raft_node_id(&ClusterNodeId::new(name)));
    let leader_id = voters[0];
    let mut cluster = RuntimeRaftCluster::with_voters(voters);
    cluster.campaign(leader_id);
    for name in names {
        cluster.join_member(leader_id, name).await.unwrap();
    }
    let leader = cluster.node(leader_id);
    let before = leader.partition_snapshot().unwrap();
    let replication = ReplicationConfig {
        replication_factor: 2,
        sync_backups: 1,
        ..ReplicationConfig::local_first()
    };
    let topology =
        PartitionTopology::from_snapshot(before.clone(), D2_PARTITION_COUNT, replication).unwrap();
    let mut keys = (0u32..4096).map(|key| {
        let raw = key.to_be_bytes().to_vec();
        let (partition, storage) = clean_scope().locate(raw.clone()).unwrap();
        (raw, partition, storage)
    });
    let (writer_key, partition, storage) = keys
        .find(|(_, partition, _)| {
            let roles = topology.placement(*partition).unwrap();
            roles.primary.node.as_str() != names[0]
        })
        .unwrap();
    let roles = topology.placement(partition).unwrap();
    let owner_name = roles.primary.node.to_string();
    let ingress_name = roles.backups[0].node.to_string();
    let other = names
        .into_iter()
        .find(|&name| name != owner_name && name != ingress_name)
        .unwrap();
    let owner_id = crate::grid_host::raft_node_id(&roles.primary.node);
    let ingress_id = crate::grid_host::raft_node_id(&roles.backups[0].node);
    let owner = replica(roles.primary, replication, clean_scope);
    let ingress = replica(roles.backups[0].clone(), replication, clean_scope);
    let owner_raft = cluster.node(owner_id);
    let ingress_raft = cluster.node(ingress_id);
    let fixture = Fixture::assemble_with_replica_rafts(
        owner_raft.clone(),
        owner.clone(),
        vec![(ingress.clone(), ingress_raft.clone())],
        partition,
        Arc::new(ManualClock::default()),
    );
    let (raft_transport, mut messages) = record_requests();
    let backend = Arc::new(ValueBackend {
        raft: owner_raft.clone(),
        raft_transport: raft_transport.clone(),
        value_transport: Some(fixture.transport.clone()),
        replica: owner.clone(),
        read: RaftOwnerReadBackend::new(
            owner_raft,
            raft_transport.clone(),
            owner.clone(),
            owner.local.clone(),
            D2_PARTITION_COUNT,
            replication,
        ),
    });
    let mut profile = deadline_profile();
    profile.tenant = "w10i".into();
    let request = |value: &[u8]| {
        ClientRequestEnvelope::new(
            "stopped-replay",
            ClientRequest::Put {
                ns: Namespace::new("hc2").unwrap(),
                key: StructuredKey::new(vec![format!(
                    "{:08x}",
                    u32::from_be_bytes(writer_key.as_slice().try_into().unwrap())
                )])
                .unwrap(),
                value: value.to_vec(),
                ttl_ms: None,
                dimensions: vec![],
            },
        )
    };
    let seed_request = request(b"seed");
    let seed = backend.write_at_proven(
        "w10i",
        &seed_request,
        1024,
        Instant::now() + WRITE_WAIT,
        None,
    );
    assert_eq!(
        drive(&mut cluster, &mut messages, std::pin::pin!(seed))
            .await
            .unwrap()
            .0,
        ClientResponse::Stored
    );
    let mut selected = vec![(writer_key.clone(), partition, storage)];
    for entry in keys {
        if selected
            .iter()
            .any(|(_, partition, _)| *partition == entry.1)
        {
            continue;
        }
        leader
            .propose_value_prefix(PartitionValuePrefix {
                partition: entry.1,
                epoch: before.epoch,
                version: 1,
                previous: [0; 32],
                digest: [7; 32],
            })
            .unwrap();
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(leader_id);
        selected.push(entry);
        if selected.len() == 4 {
            break;
        }
    }
    let seeds = leader.partition_snapshot().unwrap();
    fixture
        .transport
        .corrupt_ack
        .store(case == RefreshCase::IngressRefused, Ordering::Release);
    let owner_route = Arc::new(RoutedValueBackend::new(
        backend.clone(),
        profile.clone(),
        1024,
    ));
    let link = Arc::new(RefreshLink {
        receivers: vec![owner_route],
        replicas: fixture.transport.clone(),
        ingress: ingress.local.clone(),
        calls: Mutex::default(),
        lose_reply: false,
        resume_first: None,
        case,
        operations: Arc::new(IMapOps::new(Default::default())),
    });
    let ingress_backend = Arc::new(ValueBackend {
        raft: ingress_raft.clone(),
        raft_transport: raft_transport.clone(),
        value_transport: Some(link.clone()),
        replica: ingress.clone(),
        read: RaftOwnerReadBackend::new(
            ingress_raft,
            raft_transport,
            ingress.clone(),
            ingress.local.clone(),
            D2_PARTITION_COUNT,
            replication,
        ),
    });
    let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
    let routed = Arc::new(RoutedValueBackend::new(ingress_backend, profile, 1024));
    let dispatcher = ClientSurfaceDispatcher::from_backend(Default::default(), routed).unwrap();
    let put = dispatcher.dispatch_verified_request_with_deadline(
        &identity,
        request(b"m3-writer-1-1"),
        Some(Instant::now() + WRITE_WAIT),
    );
    let mut put = std::pin::pin!(crate::hc2::capture_m3_put(1, put, Clone::clone));
    let cluster = Arc::new(Mutex::new(cluster));
    let during_receive = cluster.clone();
    let unrelated = selected[1].1;
    let advanced = AtomicBool::new(false);
    let first = BEFORE_FORWARDED_PUT_SNAPSHOT.sync_scope(
        Box::new(move || {
            if case == RefreshCase::LoseStoredReply && !advanced.swap(true, Ordering::Relaxed) {
                let mut cluster = during_receive.lock().unwrap();
                super::super::route_fixture::propose_wave(&mut cluster, &owner, unrelated);
                cluster.tick_node(leader_id);
            }
        }),
        || {
            put.as_mut()
                .poll(&mut std::task::Context::from_waker(std::task::Waker::noop()))
        },
    );
    assert!(first.is_pending());
    let mut cluster = Arc::try_unwrap(cluster).ok().unwrap().into_inner().unwrap();
    let response = drive(&mut cluster, &mut messages, put.as_mut()).await;
    let terminal = leader.partition_snapshot().unwrap();
    if case == RefreshCase::WaitUntilApplied {
        assert_eq!(response.result, Ok(ClientResponse::Stored));
    } else {
        assert_eq!(
            response.result.unwrap_err().code,
            ClientErrorCode::BackendUnavailable
        );
    }
    assert_eq!(
        terminal.value_prefixes[&partition].version,
        if case == RefreshCase::IngressRefused {
            1
        } else {
            2
        }
    );
    let checkpoints: Vec<_> = selected
        .into_iter()
        .map(|(raw, partition, storage)| {
            serde_json::json!({
                "key": raw, "storage": storage, "seed": seeds.value_prefixes[&partition],
                "terminal": terminal.value_prefixes[&partition],
            })
        })
        .collect();
    eprintln!(
        "PLAN027_6D_TOPOLOGY {}",
        serde_json::json!({
        "members": [other, &owner_name, &ingress_name], "owner": owner_name, "execution": owner_name, "ingress": ingress_name,
            "checkpoints": checkpoints,
        })
    );
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_refresh_changes_remote_owner() {
    refresh_case(RefreshCase::Remote).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_local_refresh_single_admission() {
    refresh_case(RefreshCase::Local).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_final_snapshot_at_limit() {
    for remote in [false, true] {
        check_final_snapshot(95, remote).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_final_snapshot_after_limit() {
    for remote in [false, true] {
        check_final_snapshot(96, remote).await;
    }
}

async fn check_final_snapshot(millis: u64, remote: bool) {
    let scenario = refresh_case(RefreshCase::FinalSnapshot { millis, remote });
    #[cfg(feature = "od7-read-trace")]
    {
        use crate::hc2::m3_reply::{INGRESS_REPLY_DELAY, OWNER_CALL_ROWS};
        let rows = OWNER_CALL_ROWS
            .scope(Default::default(), async {
                INGRESS_REPLY_DELAY.scope(Duration::ZERO, scenario).await;
                OWNER_CALL_ROWS.with(|rows| rows.take())
            })
            .await;
        let refreshed = rows
            .iter()
            .find(|(_, row)| row["stage"] == "route_refreshed");
        if millis == 95 {
            let (_, row) = refreshed.expect("final snapshot at the limit is accepted");
            assert_eq!(row["elapsed_ns"], 95_000_000);
            assert_eq!(row["local"], !remote);
        } else {
            assert!(refreshed.is_none());
            assert!(rows
                .iter()
                .any(|(_, row)| row["stage"] == "refresh_stopped"));
        }
    }
    #[cfg(not(feature = "od7-read-trace"))]
    scenario.await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_drain_after_send_trace_prevents_transfer() {
    refresh_case(RefreshCase::DrainAfterSendTrace).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_drain_after_transfer_preserves_admitted_work() {
    refresh_case(RefreshCase::DrainInTransport).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_http_deadline_after_request_preparation_via_dispatcher() {
    check_http_deadline_after_request_preparation(2, 0).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_http_deadline_after_request_preparation_past_deadline() {
    check_http_deadline_after_request_preparation(2, 1).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_http_deadline_after_request_preparation_lost_reply() {
    check_http_deadline_after_request_preparation(2, -1).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_first_http_send_deadline_is_terminal() {
    check_http_deadline_after_request_preparation(1, 0).await;
}

async fn check_http_deadline_after_request_preparation(send_no: usize, offset_ms: i8) {
    use crate::grid_host::TEST_VALUE_HTTP_POSTS;

    let (posts, received) = std::sync::mpsc::channel();
    TEST_VALUE_HTTP_POSTS
        .scope(
            posts,
            refresh_case(RefreshCase::HttpDeadline { send_no, offset_ms }),
        )
        .await;
    let posts: Vec<_> = received.try_iter().collect();
    assert_eq!(posts.len(), usize::from(offset_ms < 0));
    if let Some(post) = posts.first() {
        assert_eq!(post.method(), reqwest::Method::POST);
        assert_eq!(
            post.url().path(),
            hydracache_cluster_transport_axum::DEFAULT_REPLICATION_PATH
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_malformed_refusal_does_not_reroute() {
    for (field, variant) in [("route", "replicate"), ("code", "backend_unavailable")] {
        refresh_case(RefreshCase::MalformedRefusal { field, variant }).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_second_call_waits_then_reauthorizes() {
    let scenario = refresh_case(RefreshCase::SecondCallWaitsThenReauthorizes);
    #[cfg(feature = "od7-read-trace")]
    {
        use crate::hc2::m3_reply::{INGRESS_REPLY_DELAY, OWNER_CALL_ROWS};
        let rows = OWNER_CALL_ROWS
            .scope(Default::default(), async {
                INGRESS_REPLY_DELAY.scope(Duration::ZERO, scenario).await;
                OWNER_CALL_ROWS.with(|rows| rows.take())
            })
            .await;
        let [first, second]: [_; 2] = rows
            .iter()
            .filter(|(_, row)| row["stage"] == "received")
            .collect::<Vec<_>>()
            .try_into()
            .unwrap();
        let refusal = rows
            .iter()
            .find(|(_, row)| row["stage"] == "not_started")
            .unwrap();
        let entered = rows
            .iter()
            .find(|(_, row)| row["stage"] == "put_entered")
            .unwrap();
        assert_eq!(refusal.0, first.0);
        assert_eq!(entered.0, second.0);
        assert_ne!(first.0, second.0);
        assert!(entered.1["wait_count"].as_u64().unwrap() > 0);
        assert_eq!(entered.1["call_epoch"], entered.1["local_epoch"]);
    }
    #[cfg(not(feature = "od7-read-trace"))]
    scenario.await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_identical_live_calls_have_independent_permissions() {
    for lose_second in [false, true] {
        refresh_case(RefreshCase::Identical { lose_second }).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_excluded_operations_keep_head_timeout() {
    use crate::imap_hc2_route::AFTER_OWNER_SEND_TRACE;

    struct PendingOwner(AtomicU64);
    #[async_trait::async_trait]
    impl ReplicaTransport for PendingOwner {
        async fn apply(&self, _: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
            unreachable!()
        }

        async fn probe(&self, _: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
            unreachable!()
        }

        async fn call_owner(
            &self,
            _: &crate::imap_hc2_route::OwnerCall,
            _deadline: Option<tokio::time::Instant>,
        ) -> Result<crate::imap_hc2_route::OwnerReply, OwnerCallError> {
            self.0.fetch_add(1, Ordering::Relaxed);
            std::future::pending().await
        }
    }

    let group = Group::new().await;
    let raft = group.cluster.node(3);
    let replica = group.fixture.transport.replicas[0].clone();
    let raft_transport = group.backend.raft_transport;
    let read = RaftOwnerReadBackend::new(
        raft.clone(),
        raft_transport.clone(),
        replica.clone(),
        replica.local.clone(),
        D2_PARTITION_COUNT,
        replica.replication,
    );
    let transport = Arc::new(PendingOwner(AtomicU64::new(0)));
    let mut profile = deadline_profile();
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
    let routed = RoutedValueBackend::new(
        Arc::new(ValueBackend {
            value_transport: Some(transport.clone()),
            raft,
            raft_transport,
            replica,
            read,
        }),
        profile.clone(),
        1024,
    );
    let dispatcher =
        ClientSurfaceDispatcher::from_backend(Default::default(), Arc::new(routed)).unwrap();
    let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
    for (number, case) in ["get", "cas", "remove_if_value", "id", "ttl"]
        .into_iter()
        .enumerate()
    {
        let (ns, key) = parts();
        let request = match case {
            "get" => ClientRequest::Get { ns, key },
            "cas" => ClientRequest::CompareAndSet {
                ns,
                key,
                expected: CasExpectation::Exact(b"before".to_vec()),
                new_value: b"after".to_vec(),
                level: LockConsistency::Quorum,
            },
            "remove_if_value" => ClientRequest::RemoveIfValue {
                ns,
                key,
                expected: b"before".to_vec(),
                level: LockConsistency::Quorum,
            },
            "ttl" => ClientRequest::Put {
                ns,
                key,
                value: vec![1],
                ttl_ms: Some(50),
                dimensions: Vec::new(),
            },
            _ => put(b"id"),
        };
        let mut envelope = ClientRequestEnvelope::new("head-timeout", request);
        if case == "id" {
            envelope.idempotency_key = Some("stable-id".into());
        }
        let deadline = Instant::now() + Duration::from_millis(5);
        let result = AFTER_OWNER_SEND_TRACE
            .scope(Box::new(|| advance_paused_clock(5)), async {
                dispatcher
                    .dispatch_verified_request_with_deadline(&identity, envelope, Some(deadline))
                    .await
                    .result
            })
            .await;
        assert_eq!(
            result.unwrap_err().message,
            "HC/2 owner outcome unknown",
            "{case}"
        );
        assert_eq!(
            transport.0.load(Ordering::Relaxed),
            number as u64 + 1,
            "{case}"
        );
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_refresh_crosses_other_write() {
    refresh_case(RefreshCase::InterveningWrite).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_source_readmission_rejected() {
    refresh_case(RefreshCase::SourceReadmission).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_drain_after_refusal_prevents_resend() {
    refresh_case(RefreshCase::DrainAfterRefusal).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_ingress_wait_accepts_at_limit() {
    refresh_case(RefreshCase::WaitUntilApplied).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_ingress_wait_budget_stops() {
    refresh_case(RefreshCase::WaitBudgetStops).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_lost_refusal_never_reroutes() {
    refresh_case(RefreshCase::LostRefusal).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_second_not_started_is_terminal() {
    refresh_case(RefreshCase::SecondRefusal).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_owner_only_keeps_ordinary_refusal() {
    let Group {
        fixture, backend, ..
    } = Group::with_backup_count(0, |member, replication| replica(member, replication, scope))
        .await;
    let view = backend.raft.partition_snapshot().unwrap();
    let mut placement = fixture.owner.placement(&view, fixture.partition).unwrap();
    placement.epoch = ClusterEpoch::new(view.epoch.value() - 1);
    let source = view
        .members
        .iter()
        .find(|member| {
            member.node_id != fixture.owner.local.node && member.epoch <= placement.epoch
        })
        .map(|member| PartitionMember {
            node: member.node_id.clone(),
            generation: member.generation,
        })
        .unwrap();
    let owner = RoutedValueBackend::new(Arc::new(backend), deadline_profile(), 1024);
    let call = owner_call(&placement, &source, b"old route");
    let reply = owner
        .receive(source.node.as_str(), placement.epoch.value(), call)
        .await;
    assert_eq!(reply.outcome, Err(crate::imap_owner_read::unavailable()));
    assert_eq!(fixture.owner.owner_applies(), 0);
    assert_eq!(fixture.version(), 0);
}

async fn refresh_case(case: RefreshCase) {
    use crate::imap_hc2_route::{
        AFTER_OWNER_SEND_TRACE, BEFORE_FORWARDED_PUT_SNAPSHOT, BEFORE_REFRESH_ROUTE_WATCH,
        OWNER_CALL_WALL_MS,
    };
    use hydracache::PrimaryRebalanceCommand;

    #[cfg(feature = "od7-read-trace")]
    let capture = CAPTURE_FORWARD_REFRESH.try_with(|_| ()).is_ok();
    #[cfg(not(feature = "od7-read-trace"))]
    let capture = false;
    #[cfg(feature = "od7-read-trace")]
    let voters = if capture {
        super::super::route_fixture::m3_voters()
    } else {
        [1, 2, 3]
    };
    #[cfg(not(feature = "od7-read-trace"))]
    let voters = [1, 2, 3];
    let [leader_id, owner_id, ingress_id] = voters;
    #[cfg(feature = "od7-read-trace")]
    let cancel_refresh = case == RefreshCase::CancelRefresh;
    #[cfg(not(feature = "od7-read-trace"))]
    let cancel_refresh = false;
    #[cfg(feature = "od7-read-trace")]
    let cancel_owner_wait = case == RefreshCase::CancelOwnerWait;
    #[cfg(not(feature = "od7-read-trace"))]
    let cancel_owner_wait = false;
    let operations = Arc::new(IMapOps::new(crate::config::IMapOperationalConfig {
        max_inflight: 1,
        ..Default::default()
    }));
    let mut slot = 0;
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::with_voters(voters, 2, |member, replication| {
        let mut value = replica(member, replication, scope);
        if slot == 1 {
            Arc::get_mut(&mut value).unwrap().operations = Some(operations.clone());
        }
        slot += 1;
        value
    })
    .await;
    let bootstrap = backend.raft.partition_snapshot().unwrap();
    operations.record_compatible(
        &bootstrap,
        bootstrap
            .members
            .iter()
            .map(|member| PartitionMember {
                node: member.node_id.clone(),
                generation: member.generation,
            })
            .collect(),
    );
    if capture {
        let request = ClientRequestEnvelope::new("seed", put(b"seed"));
        let seed =
            backend.write_at_proven("tenant", &request, 1024, Instant::now() + WRITE_WAIT, None);
        drive(&mut cluster, &mut messages, std::pin::pin!(seed))
            .await
            .unwrap();
    }
    let initial_applies = fixture.owner.owner_applies();
    #[cfg(feature = "od7-read-trace")]
    if case == RefreshCase::IngressRefused {
        fixture.transport.corrupt_ack.store(true, Ordering::Release);
    }
    let before = backend.raft.partition_snapshot().unwrap();
    let seed = before.value_prefixes.get(&fixture.partition).copied();
    let replica_nodes = [
        (fixture.owner.clone(), cluster.node(owner_id)),
        (
            fixture.transport.replicas[0].clone(),
            cluster.node(ingress_id),
        ),
        (
            fixture.transport.replicas[1].clone(),
            cluster.node(leader_id),
        ),
    ];
    let make_fixture = |slot: usize| {
        let (owner, raft) = &replica_nodes[slot];
        let serving = Fixture::assemble_with_replica_rafts(
            raft.clone(),
            owner.clone(),
            replica_nodes
                .iter()
                .filter(|(other, _)| other.local != owner.local)
                .cloned()
                .collect(),
            fixture.partition,
            Arc::new(ManualClock::default()),
        );
        let backend = ValueBackend {
            raft: raft.clone(),
            raft_transport: backend.raft_transport.clone(),
            value_transport: Some(serving.transport.clone()),
            replica: owner.clone(),
            read: RaftOwnerReadBackend::new(
                raft.clone(),
                backend.raft_transport.clone(),
                owner.clone(),
                owner.local.clone(),
                D2_PARTITION_COUNT,
                owner.replication,
            ),
        };
        (serving, backend)
    };
    let (ingress_fixture, mut ingress) = make_fixture(1);
    let (_, replacement) = make_fixture(2);
    let original = Arc::new(backend);
    let old = Arc::new(RoutedValueBackend::new(
        original.clone(),
        deadline_profile(),
        1024,
    ));
    let replacement = Arc::new(replacement);
    let new = Arc::new(RoutedValueBackend::new(
        replacement.clone(),
        deadline_profile(),
        1024,
    ));
    let resume_first = (cancel_owner_wait
        || matches!(
            case,
            RefreshCase::InterveningWrite
                | RefreshCase::SourceReadmission
                | RefreshCase::DrainAfterRefusal
                | RefreshCase::SecondCallWaitsThenReauthorizes
        ))
    .then(|| Arc::new(tokio::sync::Notify::new()));
    let link = Arc::new(RefreshLink {
        receivers: vec![old, new],
        replicas: ingress_fixture.transport.clone(),
        ingress: ingress_fixture.owner.local.clone(),
        calls: Mutex::new(Vec::new()),
        lose_reply: case == RefreshCase::LostRefusal,
        resume_first: resume_first.clone(),
        case,
        operations: operations.clone(),
    });
    ingress.value_transport = Some(link.clone());
    #[cfg(feature = "od7-read-trace")]
    if case == RefreshCase::NoOwnerTransport {
        ingress.value_transport = None;
    }
    let ingress = Arc::new(ingress);
    let route = Arc::new(RoutedValueBackend::new(
        ingress.clone(),
        deadline_profile(),
        1024,
    ));
    let dispatcher = ClientSurfaceDispatcher::from_backend(Default::default(), route).unwrap();
    let cluster = Arc::new(Mutex::new(cluster));
    if cancel_refresh
        || matches!(
            case,
            RefreshCase::WaitUntilApplied
                | RefreshCase::WaitBudgetStops
                | RefreshCase::Identical { .. }
        )
    {
        cluster.lock().unwrap().filters().add_filter(
            RaftPacketFilter::new()
                .recv(ingress_id)
                .message_type(MessageType::MsgAppend)
                .action(RaftFilterAction::Hold),
        );
    }
    let observed_cluster = cluster.clone();
    let partition = fixture.partition;
    #[cfg(feature = "od7-read-trace")]
    let capture_topology = |view: &RaftPartitionSnapshot| {
        let placement = fixture.owner.placement(view, partition).unwrap();
        let initial = fixture.owner.placement(&before, partition).unwrap();
        eprintln!(
            "PLAN027_6D_TOPOLOGY {}",
            serde_json::json!({
                "seed": seed,
                "terminal": view.value_prefixes.get(&partition),
            "unrelated_seed": before.value_prefixes.get(&unrelated),
            "unrelated_terminal": view.value_prefixes.get(&unrelated),
                "owner": initial.primary.node.as_str(),
                "ingress": ingress_fixture.owner.local.node.as_str(),
                "execution": placement.primary.node.as_str(),
                "backups": placement.backups.iter().map(|member| member.node.as_str()).collect::<Vec<_>>(),
            })
        );
    };
    let original_owner = fixture.owner.clone();
    let promotion_target = match case {
        RefreshCase::Remote => Some(replica_nodes[2].0.local.clone()),
        RefreshCase::Local | RefreshCase::FinalSnapshot { .. } => {
            Some(replica_nodes[1].0.local.clone())
        }
        _ => None,
    };
    let deliveries = AtomicU64::new(0);
    let advance = Box::new(move || {
        let mut cluster = observed_cluster.lock().unwrap();
        let leader = cluster.node(leader_id);
        match deliveries.fetch_add(1, Ordering::Relaxed) {
            0 => {
                if let Some(target) = &promotion_target {
                    propose_refresh_promotion(&mut cluster, &original_owner, partition, target);
                    return;
                } else if cancel_refresh
                    || matches!(
                        case,
                        RefreshCase::WaitUntilApplied
                            | RefreshCase::WaitBudgetStops
                            | RefreshCase::Identical { .. }
                    )
                {
                    super::super::route_fixture::propose_wave(
                        &mut cluster,
                        &original_owner,
                        unrelated,
                    );
                    cluster.tick_node(leader_id);
                    return;
                } else {
                    if capture {
                        super::super::route_fixture::propose_wave(
                            &mut cluster,
                            &original_owner,
                            unrelated,
                        );
                        cluster.tick_node(leader_id);
                    } else {
                        start_wave(&mut cluster, &original_owner, unrelated);
                    }
                    return;
                }
            }
            1 if case == RefreshCase::SecondRefusal => {
                let view = leader.partition_snapshot().unwrap();
                leader
                    .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                        id: view.epoch,
                        at_epoch: view.epoch,
                    })
                    .unwrap();
            }
            _ => return,
        }
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(leader_id);
    });
    let _ingress_permit = operations.enter(false).unwrap();
    let started = Instant::now();
    let wall_ms = crate::hc2::unix_time_ms();
    let response_meta = Cell::new(None);
    let attempt = || {
        OWNER_CALL_WALL_MS.scope(wall_ms, async {
            let response = forward_response(&dispatcher, b"after refusal", started + WRITE_WAIT);
            #[cfg(feature = "od7-read-trace")]
            let response = if capture {
                crate::hc2::capture_m3_put(1, response, Clone::clone).await
            } else {
                response.await
            };
            #[cfg(not(feature = "od7-read-trace"))]
            let response = response.await;
            if matches!(case, RefreshCase::HttpDeadline { .. }) {
                response_meta.set(crate::hc2::from_dispatch_response(response.clone()).meta);
            }
            response.result
        })
    };
    let mut put = Box::pin(attempt());
    let poll_first = || {
        BEFORE_FORWARDED_PUT_SNAPSHOT.sync_scope(advance, || {
            put.as_mut()
                .poll(&mut std::task::Context::from_waker(std::task::Waker::noop()))
        })
    };
    let first = match case {
        #[cfg(feature = "od7-read-trace")]
        RefreshCase::DeadlineBeforeFirstSend => crate::imap_hc2_route::BEFORE_OWNER_SEND_CHECK
            .sync_scope(
                Box::new(move || advance_paused_clock(WRITE_WAIT.as_millis() as u64)),
                poll_first,
            ),
        #[cfg(feature = "od7-read-trace")]
        RefreshCase::DeadlineBeforeOwnerCall => crate::imap_hc2_route::BEFORE_OWNER_CALL_BUDGET
            .sync_scope(
                // Less than one millisecond of the budget is left.
                Box::new(move || {
                    advance_paused_clock_by(WRITE_WAIT - Duration::from_micros(500));
                }),
                poll_first,
            ),
        #[cfg(feature = "od7-read-trace")]
        RefreshCase::DrainBeforeDispatch => {
            let operations = operations.clone();
            crate::imap_hc2_route::AFTER_REFRESH_TRACE
                .sync_scope(Box::new(move || operations.begin_drain()), poll_first)
        }
        RefreshCase::FinalSnapshot { millis, remote } => {
            let cluster = cluster.clone();
            let local = ingress_fixture.owner.clone();
            let target = replica_nodes[2].0.local.clone();
            let delay = Box::new(move || {
                advance_paused_clock(millis);
                if remote {
                    propose_refresh_promotion(
                        &mut cluster.lock().unwrap(),
                        &local,
                        partition,
                        &target,
                    );
                }
            });
            BEFORE_REFRESH_ROUTE_WATCH.sync_scope(delay, poll_first)
        }
        RefreshCase::DrainAfterSendTrace => {
            let link = link.clone();
            let drain = Box::new(move || {
                if link.calls.lock().unwrap().len() == 1 {
                    link.operations.begin_drain();
                }
            });
            AFTER_OWNER_SEND_TRACE.sync_scope(drain, poll_first)
        }
        _ => poll_first(),
    };
    let mut cluster = Arc::try_unwrap(cluster).ok().unwrap().into_inner().unwrap();
    #[cfg(feature = "od7-read-trace")]
    if cancel_refresh {
        assert!(first.is_pending());
        assert_eq!(link.calls.lock().unwrap().len(), 1);
        drop(put);
        assert_eq!(fixture.owner.owner_applies(), initial_applies);
        capture_topology(&cluster.node(leader_id).partition_snapshot().unwrap());
        return;
    }
    let mut identical = std::pin::pin!(attempt());
    if let RefreshCase::Identical { lose_second } = case {
        assert!(first.is_pending());
        let second = futures_util::poll!(identical.as_mut());
        if lose_second {
            let std::task::Poll::Ready(result) = second else {
                panic!("lost refusal must be terminal")
            };
            assert_eq!(result.unwrap_err().message, "HC/2 owner outcome unknown");
        } else {
            assert!(second.is_pending());
        }
        {
            let calls = link.calls.lock().unwrap();
            assert_eq!(calls.len(), 2);
            assert_eq!(
                calls[0], calls[1],
                "the two first calls have identical fingerprints"
            );
        }
        assert_eq!(fixture.version(), 0);
        cluster.filters().recover();
        let held = cluster.filters().release_held();
        cluster.drain_until_idle(held);
        cluster.tick_node(leader_id);
        tokio::time::advance(Duration::from_millis(5)).await;
    }
    if matches!(
        case,
        RefreshCase::WaitUntilApplied | RefreshCase::WaitBudgetStops
    ) {
        assert!(first.is_pending());
        assert_eq!(link.calls.lock().unwrap().len(), 1);
        assert_eq!(operations.inflight(), 1);
        for millis in [5, 10, 20, 20, 20] {
            tokio::time::advance(Duration::from_millis(millis)).await;
            assert!(futures_util::poll!(put.as_mut()).is_pending());
            assert_eq!(link.calls.lock().unwrap().len(), 1);
        }
        if case == RefreshCase::WaitUntilApplied {
            cluster.filters().recover();
            let held = cluster.filters().release_held();
            cluster.drain_until_idle(held);
            cluster.tick_node(leader_id);
        }
        tokio::time::advance(Duration::from_millis(20)).await;
        assert_eq!(Instant::now() - started, Duration::from_millis(95));
    }
    if let Some(resume) = resume_first {
        assert!(first.is_pending());
        assert_eq!(fixture.owner.owner_applies(), initial_applies);
        match case {
            RefreshCase::InterveningWrite => {
                let envelope =
                    ClientRequestEnvelope::new("other-write", super::put(b"other write"));
                let other = original.write_at_proven(
                    "tenant",
                    &envelope,
                    1024,
                    Instant::now() + WRITE_WAIT,
                    None,
                );
                assert_eq!(
                    drive(&mut cluster, &mut messages, std::pin::pin!(other))
                        .await
                        .unwrap()
                        .0,
                    ClientResponse::Stored,
                );
            }
            RefreshCase::SourceReadmission => {
                let source = &ingress_fixture.owner.local;
                membership(&mut cluster, &source.node, source.generation.value(), true).await;
                membership(
                    &mut cluster,
                    &source.node,
                    source.generation.next().value(),
                    false,
                )
                .await;
                let updated = cluster.node(ingress_id).partition_snapshot().unwrap();
                operations.record_compatible(
                    &updated,
                    updated
                        .members
                        .iter()
                        .map(|member| PartitionMember {
                            node: member.node_id.clone(),
                            generation: member.generation,
                        })
                        .collect(),
                );
            }
            RefreshCase::DrainAfterRefusal => operations.begin_drain(),
            _ if cancel_owner_wait || case == RefreshCase::SecondCallWaitsThenReauthorizes => {
                let leader = cluster.node(leader_id);
                let epoch = leader.partition_snapshot().unwrap().epoch;
                cluster.filters().add_filter(
                    RaftPacketFilter::new()
                        .recv(owner_id)
                        .message_type(MessageType::MsgAppend)
                        .action(RaftFilterAction::Hold),
                );
                leader
                    .propose_primary_rebalance(PrimaryRebalanceCommand::Cancel {
                        id: epoch,
                        at_epoch: epoch,
                    })
                    .unwrap();
                cluster.drain_until_idle(leader.take_outbound_messages());
                cluster.tick_node(leader_id);
                assert!(ingress.raft.partition_snapshot().unwrap().epoch > epoch);
                assert_eq!(original.raft.partition_snapshot().unwrap().epoch, epoch);
            }
            _ => unreachable!("only these scenarios hold the first ACK"),
        }
        resume.notify_one();
    }
    #[cfg(feature = "od7-read-trace")]
    if cancel_owner_wait {
        assert!(futures_util::poll!(put.as_mut()).is_pending());
        assert_eq!(link.calls.lock().unwrap().len(), 2);
        drop(put);
        assert_eq!(fixture.owner.owner_applies(), initial_applies);
        capture_topology(&cluster.node(leader_id).partition_snapshot().unwrap());
        return;
    }
    if case == RefreshCase::SecondCallWaitsThenReauthorizes {
        assert!(futures_util::poll!(put.as_mut()).is_pending());
        assert_eq!(link.calls.lock().unwrap().len(), 2);
        assert_eq!(fixture.owner.owner_applies(), initial_applies);
        assert!(
            messages.try_recv().is_err(),
            "issued ReadIndex before B caught up"
        );
        cluster.filters().recover();
        let held = cluster.filters().release_held();
        cluster.drain_until_idle(held);
        cluster.tick_node(leader_id);
        tokio::time::advance(Duration::from_millis(5)).await;
        let (old, old_reply) = hold_round(&mut cluster, put.as_mut(), &mut messages, false).await;
        if capture {
            super::super::route_fixture::propose_wave(&mut cluster, &fixture.owner, unrelated);
            cluster.tick_node(leader_id);
        } else {
            start_wave(&mut cluster, &fixture.owner, unrelated);
        }
        let (new, new_reply) = hold_round(&mut cluster, put.as_mut(), &mut messages, false).await;
        assert_ne!(old, new, "A must issue fresh authority under the new epoch");
        cluster.drain_until_idle(old_reply.into_iter().chain(new_reply));
    }
    if case == RefreshCase::DrainInTransport {
        let (proposed, release) = fixture.owner.pause_put_reply();
        let prefix = until_proposed(&mut cluster, &mut messages, put.as_mut(), proposed).await;
        assert_eq!(prefix.version, 1 + u64::from(capture));
        assert_eq!(link.calls.lock().unwrap().len(), 2);
        operations.begin_drain();
        assert_eq!(operations.inflight(), 1);
        release.send(()).unwrap();
    }
    let result = match first {
        std::task::Poll::Ready(result) => result,
        std::task::Poll::Pending => drive(&mut cluster, &mut messages, put.as_mut()).await,
    };
    if let RefreshCase::Identical { lose_second: false } = case {
        assert_eq!(
            drive(&mut cluster, &mut messages, identical.as_mut()).await,
            Ok(ClientResponse::Stored),
        );
    }
    {
        let calls = link.calls.lock().unwrap();
        assert_eq!(
            calls.len(),
            match case {
                #[cfg(feature = "od7-read-trace")]
                RefreshCase::DeadlineBeforeFirstSend
                | RefreshCase::DeadlineBeforeOwnerCall
                | RefreshCase::NoOwnerTransport => 0,
                #[cfg(feature = "od7-read-trace")]
                RefreshCase::LoseStoredReply | RefreshCase::IngressRefused => 2,
                RefreshCase::Identical { lose_second: true } => 3,
                RefreshCase::Identical { lose_second: false } => 4,
                RefreshCase::Remote
                | RefreshCase::FinalSnapshot {
                    millis: 95,
                    remote: true,
                }
                | RefreshCase::DrainInTransport
                | RefreshCase::HttpDeadline { send_no: 2, .. }
                | RefreshCase::SecondRefusal
                | RefreshCase::InterveningWrite
                | RefreshCase::WaitUntilApplied
                | RefreshCase::SecondCallWaitsThenReauthorizes => 2,
                _ => 1,
            }
        );
        if let [first, second] = calls.as_slice() {
            let mut permitted = first.clone();
            permitted["target"] = second["target"].clone();
            permitted["epoch"] = second["epoch"].clone();
            assert_eq!(&permitted, second);
            assert!(second["epoch"].as_u64() > first["epoch"].as_u64());
        }
    }
    assert_eq!(operations.inflight(), 1);
    assert_eq!(
        fixture.owner.owner_applies() - initial_applies,
        match case {
            #[cfg(feature = "od7-read-trace")]
            RefreshCase::LoseStoredReply | RefreshCase::IngressRefused => 1,
            RefreshCase::InterveningWrite => 2,
            RefreshCase::WaitUntilApplied => 1,
            RefreshCase::DrainInTransport
            | RefreshCase::SecondCallWaitsThenReauthorizes
            | RefreshCase::Identical { lose_second: true } => 1,
            RefreshCase::Identical { lose_second: false } => 2,
            _ => 0,
        }
    );
    let view = cluster.node(leader_id).partition_snapshot().unwrap();
    #[cfg(feature = "od7-read-trace")]
    if capture {
        capture_topology(&view);
    }
    match case {
        #[cfg(feature = "od7-read-trace")]
        RefreshCase::RouteRefused => {
            assert_eq!(result, Err(crate::imap_owner_read::unavailable()));
            assert_eq!(view.value_prefixes.get(&partition).copied(), seed);
        }
        #[cfg(feature = "od7-read-trace")]
        RefreshCase::IngressRefused => {
            assert_eq!(
                result.unwrap_err().code,
                ClientErrorCode::BackendUnavailable
            );
            assert_eq!(view.value_prefixes.get(&partition).copied(), seed);
        }
        #[cfg(feature = "od7-read-trace")]
        RefreshCase::DeadlineBeforeFirstSend | RefreshCase::DeadlineBeforeOwnerCall => {
            assert_eq!(result.unwrap_err().code, ClientErrorCode::DeadlineExceeded);
            assert_eq!(view.value_prefixes.get(&partition).copied(), seed);
        }
        #[cfg(feature = "od7-read-trace")]
        RefreshCase::NoOwnerTransport => {
            assert_eq!(result, Err(crate::imap_owner_read::unavailable()));
            assert_eq!(view.value_prefixes.get(&partition).copied(), seed);
        }
        RefreshCase::Remote
        | RefreshCase::Local
        | RefreshCase::FinalSnapshot { millis: 95, .. }
        | RefreshCase::DrainInTransport
        | RefreshCase::SecondCallWaitsThenReauthorizes
        | RefreshCase::Identical { .. }
        | RefreshCase::InterveningWrite
        | RefreshCase::WaitUntilApplied => {
            assert_eq!(result, Ok(ClientResponse::Stored));
            let prefix = view.value_prefixes[&partition];
            let mut expected_history = vec![b"after refusal".as_slice()];
            if case == RefreshCase::InterveningWrite {
                expected_history.insert(0, b"other write");
            }
            if case == (RefreshCase::Identical { lose_second: false }) {
                expected_history.push(b"after refusal");
            }
            if capture {
                expected_history.insert(0, b"seed");
            }
            assert_eq!(prefix.version, expected_history.len() as u64);
            assert_eq!(prefix.epoch, view.epoch);
            let expected = fixture.owner.assert_put_history(prefix, &expected_history);
            for (replica, _) in &replica_nodes {
                assert_eq!(
                    replica.assert_put_history(prefix, &expected_history),
                    expected
                );
            }
            assert_single_prefix_proposal(&cluster, prefix);
            let current = match case {
                RefreshCase::Local | RefreshCase::FinalSnapshot { remote: false, .. } => &ingress,
                RefreshCase::Remote | RefreshCase::FinalSnapshot { remote: true, .. } => {
                    &replacement
                }
                _ => &original,
            };
            assert_read(
                &mut cluster,
                current,
                &mut messages,
                Some(prefix),
                Some(b"after refusal"),
            )
            .await;
        }
        RefreshCase::LostRefusal | RefreshCase::MalformedRefusal { .. } => {
            assert_eq!(result.unwrap_err().message, "HC/2 owner outcome unknown");
            assert_eq!(view.value_prefixes.get(&partition).copied(), seed);
        }
        #[cfg(feature = "od7-read-trace")]
        RefreshCase::CancelRefresh | RefreshCase::CancelOwnerWait => {
            unreachable!("stopped during a wait")
        }
        #[cfg(feature = "od7-read-trace")]
        RefreshCase::LoseStoredReply => {
            assert_eq!(result.unwrap_err().message, "HC/2 owner outcome unknown");
            let prefix = view.value_prefixes[&partition];
            assert_eq!(prefix.version, 2);
            assert_single_prefix_proposal(&cluster, prefix);
        }
        RefreshCase::HttpDeadline { offset_ms, .. } => {
            use hydracache_client_hc2::wire::{RetryDirective, StableErrorCode};

            assert_eq!(view.value_prefixes.get(&partition).copied(), seed);
            assert!(replica_nodes
                .iter()
                .all(|(replica, _)| replica.owner_applies()
                    == if replica.local == fixture.owner.local {
                        initial_applies
                    } else {
                        0
                    }));
            assert!(
                messages.try_recv().is_err(),
                "issued a ReadIndex or proposal"
            );
            let meta = response_meta.take().unwrap();
            assert_eq!(meta.retry(), RetryDirective::Never);
            assert_eq!(
                meta.error(),
                if offset_ms < 0 {
                    StableErrorCode::StableErrorUnavailable
                } else {
                    StableErrorCode::StableErrorDeadlineExceeded
                },
                "offset from the deadline: {offset_ms} ms",
            );
            if offset_ms < 0 {
                assert_eq!(result.unwrap_err().message, "HC/2 owner outcome unknown");
            }
        }
        RefreshCase::SecondRefusal | RefreshCase::SourceReadmission => {
            assert_eq!(result, Err(crate::imap_owner_read::unavailable()));
            assert_eq!(view.value_prefixes.get(&partition).copied(), seed);
        }
        RefreshCase::DrainAfterRefusal | RefreshCase::DrainAfterSendTrace => {
            assert_eq!(result.unwrap_err().message, "IMap owner is draining");
            assert_eq!(view.value_prefixes.get(&partition).copied(), seed);
        }
        #[cfg(feature = "od7-read-trace")]
        RefreshCase::DrainBeforeDispatch => {
            assert_eq!(result.unwrap_err().message, "IMap owner is draining");
            assert_eq!(view.value_prefixes.get(&partition).copied(), seed);
        }
        RefreshCase::WaitBudgetStops => {
            assert_eq!(result, Err(crate::imap_owner_read::unavailable()));
            assert_eq!(Instant::now() - started, Duration::from_millis(95));
            assert_eq!(view.value_prefixes.get(&partition).copied(), seed);
        }
        RefreshCase::FinalSnapshot { millis, remote } => {
            assert_eq!(result, Err(crate::imap_owner_read::unavailable()));
            assert_eq!(Instant::now() - started, Duration::from_millis(millis));
            assert_eq!(view.value_prefixes.get(&partition).copied(), seed);
            assert!(
                messages.try_recv().is_err(),
                "issued a ReadIndex or proposal"
            );
            if !remote {
                assert!(
                    ingress
                        .watch_initial_put_route(partition)
                        .unwrap()
                        .1
                        .is_some(),
                    "late local snapshot leaked its registration"
                );
            }
        }
    }
}

fn propose_refresh_promotion(
    cluster: &mut RuntimeRaftCluster,
    owner: &ValueReplica,
    partition: PartitionId,
    target: &PartitionMember,
) {
    let leader_id = cluster.leader_id().unwrap();
    let leader = cluster.node(leader_id);
    let view = leader.partition_snapshot().unwrap();
    let placement = owner.placement(&view, partition).unwrap();
    let mut backups = placement.backups;
    *backups.iter_mut().find(|role| *role == target).unwrap() = placement.primary.clone();
    leader
        .propose_value_promotion(hydracache::PartitionPromotion {
            partition,
            old_epoch: view.epoch,
            new_epoch: ClusterEpoch::new(view.epoch.value() + 1),
            old_owner: placement.primary,
            new_owner: target.clone(),
            backups,
            required: view.value_prefixes.get(&partition).copied(),
            wave: None,
        })
        .unwrap();
    cluster.drain_until_idle(leader.take_outbound_messages());
    cluster.tick_node(leader_id);
}

fn advance_paused_clock(millis: u64) {
    advance_paused_clock_by(Duration::from_millis(millis));
}

fn advance_paused_clock_by(duration: Duration) {
    // Tokio advances its paused clock before the future's first yield.
    let advance = tokio::time::advance(duration);
    assert!(std::pin::pin!(advance)
        .poll(&mut std::task::Context::from_waker(std::task::Waker::noop()))
        .is_pending());
}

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
        eprintln!(
            "forwarded cancellation after replacement={cancel_after_replacement} restored ReadIndex slots=256"
        );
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
    forward_response(dispatcher, value, deadline).await.result
}

async fn forward_response(
    dispatcher: &ClientSurfaceDispatcher,
    value: &[u8],
    deadline: Instant,
) -> hydracache_client_protocol::ClientResponseEnvelope {
    let profile = deadline_profile();
    let identity = ClientIdentity::new(profile.principal(), &profile.tenant).unwrap();
    dispatcher
        .dispatch_verified_request_with_deadline(
            &identity,
            ClientRequestEnvelope::new("forwarded-review", put(value)),
            Some(deadline),
        )
        .await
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
            LEGACY_FORWARDED_WATCH.scope(
                (),
                forward(&dispatcher, b"new", Instant::now() + WRITE_WAIT),
            ),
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

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum InitialForward {
    BeforeIssue,
    MissingWatch,
    DuringRead,
    Configuration,
    Election,
    Fence,
    Multiple,
    Readiness,
    Backup(u64),
    BackupDecode,
    BackupEcho,
    BackupAfterRefresh(u64),
    ThenInstalled,
    OwnPartition,
    ReadLimit(usize),
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_epoch_before_initial_issue() {
    forwarded_initial(InitialForward::BeforeIssue).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_initial_refresh_requires_its_registration() {
    forwarded_initial(InitialForward::MissingWatch).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_bad_initial_probe_is_terminal() {
    for schedule in [InitialForward::BackupDecode, InitialForward::BackupEcho] {
        forwarded_initial(schedule).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_epoch_during_initial_read() {
    forwarded_initial(InitialForward::DuringRead).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_configuration_during_initial_read() {
    forwarded_initial(InitialForward::Configuration).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_initial_election() {
    forwarded_initial(InitialForward::Election).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_initial_fence_refresh() {
    forwarded_initial(InitialForward::Fence).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_multiple_initial_transitions() {
    forwarded_initial(InitialForward::Multiple).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_pinned_readiness_refresh() {
    forwarded_initial(InitialForward::Readiness).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_pinned_backup_wait() {
    for misses in [1, 2, 3] {
        forwarded_initial(InitialForward::Backup(misses)).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_initial_then_installed_continuation() {
    forwarded_initial(InitialForward::ThenInstalled).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_initial_rejects_moving_partition() {
    forwarded_initial(InitialForward::OwnPartition).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_initial_shared_read_limit() {
    for cuts in [7, 8] {
        forwarded_initial(InitialForward::ReadLimit(cuts)).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_readiness_budget_survives_fence_refresh() {
    for misses in [3, 4] {
        forwarded_initial(InitialForward::BackupAfterRefresh(misses)).await;
    }
}

struct InitialProbe {
    inner: Arc<PeerTransport>,
    failures: u64,
    calls: AtomicU64,
    second_probe: Option<(Semaphore, Semaphore)>,
    fault: InitialForward,
}

#[async_trait::async_trait]
impl ReplicaTransport for InitialProbe {
    async fn apply(&self, request: ReplicaApply) -> CacheResult<ReplicaApplyAck> {
        self.inner.apply(request).await
    }

    async fn probe(&self, request: ReplicaPrefix) -> CacheResult<ReplicaPrefix> {
        let count = self.calls.fetch_add(1, Ordering::Relaxed);
        if let Some((entered, resume)) = self.second_probe.as_ref().filter(|_| count == 1) {
            entered.add_permits(1);
            resume.acquire().await.unwrap().forget();
        }
        if count < self.failures {
            return match self.fault {
                InitialForward::BackupDecode => {
                    Err(CacheError::Decode("initial readiness probe".into()))
                }
                InitialForward::BackupEcho => {
                    let mut echo = self.inner.probe(request).await?;
                    echo.partition = PartitionId::new(echo.partition.value() + 1);
                    Ok(echo)
                }
                _ => Err(replica_rejected()),
            };
        }
        self.inner.probe(request).await
    }
}

async fn forwarded_initial(schedule: InitialForward) {
    use InitialForward::*;

    let mut group = Group::new().await;
    if matches!(
        schedule,
        Fence | Readiness | Backup(_) | BackupAfterRefresh(_) | BackupDecode | BackupEcho
    ) {
        group.pin_original_placement();
    }
    let Group {
        mut cluster,
        fixture,
        mut backend,
        mut messages,
        unrelated,
    } = group;
    let raft = backend.raft.clone();
    if schedule == OwnPartition {
        let seed = ClientRequestEnvelope::new("seed before move", put(b"seed"));
        let op = backend.write_at_proven("tenant", &seed, 1024, Instant::now() + WRITE_WAIT, None);
        assert_eq!(
            drive(&mut cluster, &mut messages, std::pin::pin!(op))
                .await
                .unwrap()
                .0,
            ClientResponse::Stored
        );
    }
    let original = raft.partition_snapshot().unwrap();
    let _occupied = (schedule == MissingWatch).then(|| {
        raft.watch_direct_put_route(
            fixture.partition,
            &fixture.owner.local,
            fixture.owner.replication.sync_backups,
        )
        .unwrap()
        .1
        .expect("occupy the original observation")
    });
    let failures = match schedule {
        Backup(failures) | BackupAfterRefresh(failures) => Some(failures),
        BackupDecode | BackupEcho => Some(1),
        _ => None,
    };
    let probe = if let Some(failures) = failures {
        let probe = Arc::new(InitialProbe {
            inner: fixture.transport.clone(),
            failures,
            calls: AtomicU64::new(0),
            fault: schedule,
            second_probe: matches!(schedule, BackupAfterRefresh(_))
                .then(|| (Semaphore::new(0), Semaphore::new(0))),
        });
        backend.value_transport = Some(probe.clone());
        Some(probe)
    } else {
        None
    };
    let (dispatcher, bridge) = dispatcher_for_put(
        backend,
        Some((cluster.node(3), fixture.transport.replicas[0].clone())),
    );
    let bridge = bridge.unwrap();
    let deadline = Instant::now() + WRITE_WAIT;
    let reached = Arc::new(tokio::sync::Notify::new());
    let resume = Arc::new(tokio::sync::Notify::new());
    let (ready_reached, mut at_readiness) = tokio::sync::oneshot::channel();
    let (resume_ready, paused_readiness) = tokio::sync::oneshot::channel();
    let put = async {
        let op = forward(&dispatcher, b"initial", deadline);
        match schedule {
            BeforeIssue | MissingWatch | Fence => {
                PUT_ROUTE_TEST_GATE
                    .scope((reached.clone(), resume.clone(), schedule == Fence), op)
                    .await
            }
            Readiness => {
                PUT_READINESS_TEST_GATE
                    .scope(
                        std::cell::RefCell::new(Some((ready_reached, paused_readiness))),
                        op,
                    )
                    .await
            }
            _ => op.await,
        }
    };
    let owner_deadline = Arc::new(std::sync::OnceLock::new());
    #[cfg(feature = "od7-read-trace")]
    let (capture_path, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let put = async {
        if schedule == ThenInstalled {
            put_path::CAPTURE
                .scope(
                    capture_path,
                    crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, put),
                )
                .await
        } else {
            put.await
        }
    };
    let mut put = std::pin::pin!(CAPTURE_PUT_DEADLINE.scope(owner_deadline.clone(), put));
    let mut contexts = std::collections::BTreeSet::new();
    if matches!(schedule, BeforeIssue | MissingWatch | Fence) {
        tokio::select! {
            reply = &mut put => panic!("completed before first proof: {reply:?}"),
            () = reached.notified() => {}
        }
        if matches!(schedule, BeforeIssue | MissingWatch) {
            start_wave(&mut cluster, &fixture.owner, unrelated);
        }
        resume.notify_one();
    }
    let (first, response) = hold_round(&mut cluster, put.as_mut(), &mut messages, false).await;
    assert!(contexts.insert(first));
    match schedule {
        DuringRead | Multiple | ThenInstalled => {
            start_wave(&mut cluster, &fixture.owner, unrelated)
        }
        OwnPartition => start_wave(&mut cluster, &fixture.owner, fixture.partition),
        Configuration => {
            cluster.propose_remove_voter(1, 3).unwrap();
            cluster.tick_node(1);
        }
        Election => {
            cluster.request_leadership_transfer(1, 3).unwrap();
            cluster.tick_node(3);
            assert_eq!(cluster.leader_id(), Some(3));
        }
        _ => {}
    }
    cluster.drain_until_idle(response);
    if schedule == Fence {
        tokio::select! {
            reply = &mut put => panic!("completed before fence: {reply:?}"),
            () = reached.notified() => {}
        }
        start_wave(&mut cluster, &fixture.owner, unrelated);
        resume.notify_one();
    } else if schedule == Readiness {
        tokio::select! {
            reply = &mut put => panic!("completed before readiness: {reply:?}"),
            result = &mut at_readiness => result.unwrap(),
        }
        start_wave(&mut cluster, &fixture.owner, unrelated);
        resume_ready.send(()).unwrap();
    } else if let Some((entered, resume)) =
        probe.as_ref().and_then(|probe| probe.second_probe.as_ref())
    {
        tokio::select! {
            reply = &mut put => panic!("completed before the second probe: {reply:?}"),
            permit = entered.acquire() => permit.unwrap().forget(),
        }
        start_wave(&mut cluster, &fixture.owner, unrelated);
        resume.add_permits(1);
    }
    if matches!(
        schedule,
        DuringRead
            | Multiple
            | ThenInstalled
            | Configuration
            | Election
            | Fence
            | Readiness
            | BackupAfterRefresh(_)
    ) {
        let (next, response) = hold_round(&mut cluster, put.as_mut(), &mut messages, false).await;
        assert!(contexts.insert(next));
        assert_eq!(fixture.owner.owner_applies(), 0);
        if schedule == Multiple {
            let leader = cluster.leader_id().unwrap();
            let target = if leader == 1 { 3 } else { 1 };
            cluster.request_leadership_transfer(leader, target).unwrap();
            cluster.tick_node(target);
            cluster.drain_until_idle(response);
            let (last, response) =
                hold_round(&mut cluster, put.as_mut(), &mut messages, false).await;
            assert!(contexts.insert(last));
            cluster.drain_until_idle(response);
        } else {
            cluster.drain_until_idle(response);
        }
        if schedule == Fence {
            tokio::select! {
                reply = &mut put => panic!("completed before replacement fence: {reply:?}"),
                () = reached.notified() => {}
            }
            resume.notify_one();
        }
    }
    if let ReadLimit(cuts) = schedule {
        for cut in 0..cuts {
            // Hold each completed proof at the fence in the dedicated test.
            // Here retire an issued proof before delivering its response.
            let leader = cluster.leader_id().unwrap();
            let target = if leader == 1 { 3 } else { 1 };
            cluster.request_leadership_transfer(leader, target).unwrap();
            cluster.tick_node(target);
            if cut + 1 == 8 {
                break;
            }
            let (next, response) =
                hold_round(&mut cluster, put.as_mut(), &mut messages, false).await;
            assert!(contexts.insert(next));
            if cut + 1 == cuts {
                cluster.drain_until_idle(response);
            }
        }
    }
    if schedule == ThenInstalled {
        fixture.transport.hold_ack.store(true, Ordering::Release);
        tokio::select! {
            result = &mut put => panic!("completed before first ACK: {result:?}"),
            permit = fixture.transport.entered.acquire() => permit.unwrap().forget(),
        }
        assert_eq!(fixture.owner.owner_applies(), 1);
        let cut = raft.partition_snapshot().unwrap().epoch;
        // Finish the unrelated wave, preserving this PUT's placement.
        let leader = cluster.node(cluster.leader_id().unwrap());
        leader
            .propose_primary_rebalance(hydracache::PrimaryRebalanceCommand::Cancel {
                id: cut,
                at_epoch: cut,
            })
            .unwrap();
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(cluster.leader_id().unwrap());
        fixture.transport.hold_ack.store(false, Ordering::Release);
        fixture.transport.release.add_permits(1);
    }
    let outcome = drive(&mut cluster, &mut messages, put.as_mut()).await;
    assert_eq!(bridge.calls.load(Ordering::Relaxed), 1);
    if let Some(probe) = probe {
        let expected = match schedule {
            Backup(misses) => (misses + 1).min(3),
            BackupAfterRefresh(_) => 4,
            BackupDecode | BackupEcho => 1,
            _ => unreachable!(),
        };
        assert_eq!(probe.calls.load(Ordering::Relaxed), expected);
    }
    if matches!(
        schedule,
        OwnPartition
            | MissingWatch
            | ReadLimit(8)
            | Backup(3)
            | BackupAfterRefresh(4)
            | BackupDecode
            | BackupEcho
    ) {
        assert!(outcome.is_err(), "{schedule:?}: {outcome:?}");
        let prior_writes = u64::from(schedule == OwnPartition);
        assert_eq!(fixture.owner.owner_applies(), prior_writes);
        assert_eq!(fixture.version(), prior_writes);
        return;
    }
    assert_eq!(outcome, Ok(ClientResponse::Stored), "{schedule:?}");
    assert!(Instant::now() < *owner_deadline.get().unwrap());
    assert!(Instant::now() < deadline);
    let final_view = raft.partition_snapshot().unwrap();
    let prefix = final_view.value_prefixes[&fixture.partition];
    assert_eq!((prefix.epoch, prefix.version), (final_view.epoch, 1));
    assert_eq!(
        fixture.owner.owner_applies(),
        1 + u64::from(schedule == ThenInstalled)
    );
    let image = fixture.owner.assert_put_history(prefix, &[b"initial"]);
    assert_eq!(
        fixture.transport.replicas[0].assert_put_history(prefix, &[b"initial"]),
        image
    );
    if schedule != Configuration {
        assert_single_prefix_proposal(&cluster, prefix);
    }
    assert!(contexts.len() <= 8);
    assert!(final_view.epoch >= original.epoch);
    #[cfg(feature = "od7-read-trace")]
    if schedule == ThenInstalled {
        let captured = serde_json::json!({
            "case": "ForwardedLaterEpoch",
            "reads": std::iter::from_fn(|| reads.try_recv().ok()).collect::<Vec<_>>(),
            "path": paths.try_recv().unwrap(),
        });
        eprintln!("PLAN027_B33_WAIT_M3 {captured}");
    }
    eprintln!(
        "{schedule:?}: OwnerCall=1 contexts={} original={} installed={}",
        contexts.len(),
        original.epoch.value(),
        prefix.epoch.value()
    );
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum OwnerLag {
    CatchUp,
    NewSource,
    ThenRefresh,
    Admission,
    Cancel,
    Drain,
    SkipEpoch,
    LastCheck,
    AfterLimit,
    SnapshotAtLimit,
    SnapshotAfterLimit,
    ImmediateSlowSnapshot,
    Saturated,
    Incompatible,
    WrongGeneration,
    NoRegistration,
    #[cfg(feature = "od7-read-trace")]
    RefusedBeforeIssue,
    #[cfg(feature = "od7-read-trace")]
    Interleaved,
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_owner_behind() {
    forwarded_owner_lag(OwnerLag::CatchUp).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_owner_behind_new_source() {
    forwarded_owner_lag(OwnerLag::NewSource).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_owner_behind_then_initial_refresh() {
    forwarded_owner_lag(OwnerLag::ThenRefresh).await;
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_forwarded_wait_registration_traces() {
    use crate::hc2::m3_reply::OWNER_CALL_ROWS;

    for schedule in [
        OwnerLag::CatchUp,
        OwnerLag::ThenRefresh,
        OwnerLag::RefusedBeforeIssue,
        OwnerLag::Interleaved,
    ] {
        OWNER_CALL_ROWS
            .scope(Default::default(), forwarded_owner_lag(schedule))
            .await;
    }
}

#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RegistrationChange {
    Stable,
    Pinned,
    Joint,
    PinnedJoint,
    EnterJoint,
    LeaveJoint,
    JointAfterEffect,
    EpochBeforeEffect,
    EpochAfterEffect,
    EpochDuringPredecessor,
    ElectBeforeEffect,
    ElectAfterEffect,
    ElectDuringRead,
    ElectDuringPredecessor,
    JointEpochBeforeEffect,
    JointEpochAfterEffect,
    JointEpochDuringPredecessor,
    JointElectionBeforeEffect,
    JointElectionAfterEffect,
    JointElectionDuringRead,
    JointElectionDuringPredecessor,
    ObservedStable,
    ObservedJoint,
    ObservedExitJoint,
    ObservedEpoch,
    ObservedElection,
}

#[cfg(feature = "od7-read-trace")]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ReadFinish {
    Complete,
    Predecessor,
    BeforeIssue,
    InitialDeadline,
    PredecessorDeadline,
}

#[cfg(feature = "od7-read-trace")]
#[tokio::test(start_paused = true)]
async fn plan027_forwarded_interleaving_traces() {
    use ReadFinish::*;
    use RegistrationChange::*;

    for wait in [false, true] {
        for change in [
            Stable,
            Pinned,
            Joint,
            PinnedJoint,
            EnterJoint,
            LeaveJoint,
            JointAfterEffect,
            EpochBeforeEffect,
            EpochAfterEffect,
            EpochDuringPredecessor,
            ElectBeforeEffect,
            ElectAfterEffect,
            ElectDuringRead,
            ElectDuringPredecessor,
            JointEpochBeforeEffect,
            JointEpochAfterEffect,
            JointEpochDuringPredecessor,
            JointElectionBeforeEffect,
            JointElectionAfterEffect,
            JointElectionDuringRead,
            JointElectionDuringPredecessor,
            ObservedStable,
            ObservedJoint,
            ObservedExitJoint,
            ObservedEpoch,
            ObservedElection,
        ] {
            for finish in [
                Complete,
                Predecessor,
                BeforeIssue,
                InitialDeadline,
                PredecessorDeadline,
            ] {
                forwarded_interleaving_trace(wait, change, finish).await;
            }
        }
    }
}

#[cfg(feature = "od7-read-trace")]
async fn forwarded_interleaving_trace(wait: bool, change: RegistrationChange, finish: ReadFinish) {
    use super::super::route_tests::{apply_test_configuration, cancel_wave, tester_enter_joint};
    use crate::hc2::m3_reply::{INGRESS_REPLY_DELAY, OWNER_CALL_ROWS};
    use crate::imap_owner_read::m3_read_trace;
    use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter};
    use raft::eraftpb::{ConfChangeSingle, ConfChangeTransition, ConfChangeType, ConfChangeV2};
    use serde_json::json;
    use ReadFinish::*;
    use RegistrationChange::*;

    let case = format!("Interleaving-{wait}-{change:?}-{finish:?}");
    eprintln!("BEGIN_FORWARD_INTERLEAVING {case}");
    let mut group = Group::new().await;
    if matches!(change, Pinned | PinnedJoint) {
        group.pin_original_placement();
    }
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    let raft = backend.raft.clone();
    if wait {
        cluster.filters().add_filter(
            RaftPacketFilter::new()
                .recv(2)
                .message_type(MessageType::MsgAppend)
                .action(RaftFilterAction::Hold),
        );
        super::super::route_fixture::propose_wave(&mut cluster, &fixture.owner, unrelated);
        cluster.tick_node(1);
        assert!(
            cluster.node(3).partition_snapshot().unwrap().epoch
                > raft.partition_snapshot().unwrap().epoch
        );
    }
    if matches!(
        change,
        Joint
            | PinnedJoint
            | ObservedJoint
            | JointEpochBeforeEffect
            | JointEpochAfterEffect
            | JointEpochDuringPredecessor
    ) {
        tester_enter_joint(&mut cluster);
    }
    if matches!(
        change,
        LeaveJoint
            | ObservedExitJoint
            | JointElectionBeforeEffect
            | JointElectionAfterEffect
            | JointElectionDuringRead
            | JointElectionDuringPredecessor
    ) {
        // Keep both replicas in Raft through the exit or election.
        let mut learner = ConfChangeSingle {
            node_id: 4,
            ..Default::default()
        };
        learner.set_change_type(ConfChangeType::AddLearnerNode);
        let mut joint = ConfChangeV2 {
            changes: vec![learner],
            ..Default::default()
        };
        joint.set_transition(ConfChangeTransition::Explicit);
        apply_test_configuration(&mut cluster, joint);
    }
    let backend = Arc::new(backend);
    let (ingress, bridge) = forwarder(
        cluster.node(3),
        fixture.transport.replicas[0].clone(),
        Arc::new(RoutedValueBackend::new(
            backend.clone(),
            deadline_profile(),
            1024,
        )),
    );
    let dispatcher = ClientSurfaceDispatcher::from_backend(Default::default(), ingress).unwrap();
    // Let the owner's two-second limit expire while the ingress can still receive its reply.
    let started = Instant::now();
    let deadline = started + 2 * WRITE_WAIT;
    let (path_tx, mut paths) = mpsc::unbounded_channel();
    let (read_tx, mut reads) = mpsc::unbounded_channel();
    let capture = std::cell::RefCell::new(Vec::new());
    let reached = Arc::new(tokio::sync::Notify::new());
    let resume = Arc::new(tokio::sync::Notify::new());
    let mut op = std::pin::pin!(OWNER_CALL_ROWS.scope(Default::default(), async {
        let result = PUT_ROUTE_TEST_GATE
            .scope(
                (reached.clone(), resume.clone(), false),
                put_path::CAPTURE.scope(
                    path_tx,
                    m3_read_trace::CAPTURE.scope(
                        read_tx,
                        INGRESS_REPLY_DELAY
                            .scope(Duration::ZERO, forward(&dispatcher, b"x", deadline)),
                    ),
                ),
            )
            .await;
        capture.replace(OWNER_CALL_ROWS.with(|rows| rows.borrow().clone()));
        result
    }));
    if wait {
        assert!(futures_util::poll!(op.as_mut()).is_pending());
        cluster.filters().recover();
        let packets = cluster.filters().release_held();
        cluster.drain_until_idle(packets);
        cluster.tick_node(1);
        tokio::time::advance(Duration::from_millis(5)).await;
    }
    tokio::select! {
        result = op.as_mut() => panic!("{case}: completed before registration: {result:?}"),
        () = reached.notified() => {}
    }
    assert!(
        messages.try_recv().is_err(),
        "{case}: ReadIndex before the gate"
    );
    let elect = |cluster: &mut RuntimeRaftCluster| {
        cluster.request_leadership_transfer(1, 3).unwrap();
        cluster.tick_node(3);
        assert_eq!(cluster.leader_id(), Some(3));
    };
    let advance_epoch = |cluster: &mut RuntimeRaftCluster| {
        if wait {
            cancel_wave(cluster, raft.partition_snapshot().unwrap().epoch);
        } else {
            start_wave(cluster, &fixture.owner, unrelated);
        }
    };
    match change {
        EnterJoint => tester_enter_joint(&mut cluster),
        LeaveJoint | ObservedExitJoint => apply_test_configuration(
            &mut cluster,
            ConfChangeV2 {
                context: b"leave".to_vec(),
                ..Default::default()
            },
        ),
        EpochBeforeEffect | JointEpochBeforeEffect | ObservedEpoch => advance_epoch(&mut cluster),
        ElectBeforeEffect | JointElectionBeforeEffect | ObservedElection => elect(&mut cluster),
        _ => {}
    }
    let interleaved = !matches!(
        change,
        ObservedStable | ObservedJoint | ObservedExitJoint | ObservedEpoch | ObservedElection
    );
    let seed = if interleaved {
        let prior = ClientRequestEnvelope::new("interleaved-y", super::put(b"y"));
        let prior = backend.write_at_proven("tenant", &prior, 1024, deadline, None);
        assert_eq!(
            drive(&mut cluster, &mut messages, std::pin::pin!(prior))
                .await
                .unwrap()
                .0,
            ClientResponse::Stored,
            "{case}",
        );
        let seed = raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition];
        assert_eq!(seed.version, 1, "{case}");
        Some(seed)
    } else {
        None
    };
    match change {
        EpochAfterEffect | JointEpochAfterEffect => advance_epoch(&mut cluster),
        ElectAfterEffect | JointElectionAfterEffect => elect(&mut cluster),
        JointAfterEffect => tester_enter_joint(&mut cluster),
        _ => {}
    }
    if matches!(finish, Predecessor | PredecessorDeadline) {
        let pending = ClientRequestEnvelope::new("interleaved-z", super::put(b"z"));
        let mut pending =
            Box::pin(backend.write_at_proven("tenant", &pending, 1024, deadline, None));
        loop {
            let packet = tokio::select! {
                reply = pending.as_mut() => panic!("{case}: pending PUT completed: {reply:?}"),
                packet = messages.recv() => packet.unwrap(),
            };
            if packet.decode().unwrap().get_msg_type() == MessageType::MsgPropose {
                break;
            }
            cluster.drain_until_idle([packet]);
        }
        drop(pending);
        assert_eq!(fixture.version(), u64::from(interleaved), "{case}");
    }
    let expire = started + WRITE_WAIT + Duration::from_millis(1);
    if finish == BeforeIssue {
        tokio::time::advance(expire - Instant::now()).await;
    }
    resume.notify_one();
    let mut issues = 0;
    let result = loop {
        tokio::select! {
            biased;
            result = op.as_mut() => break result,
            packet = messages.recv() => {
                let packet = packet.unwrap();
                if packet.decode().unwrap().get_msg_type() == MessageType::MsgReadIndex {
                    issues += 1;
                    if issues == 1 && matches!(change, ElectDuringRead | JointElectionDuringRead) {
                        let reply = hold_response(&mut cluster, packet);
                        elect(&mut cluster);
                        cluster.drain_until_idle([reply]);
                        continue;
                    }
                    if issues == 2 && matches!(change, ElectDuringPredecessor | EpochDuringPredecessor
                        | JointElectionDuringPredecessor | JointEpochDuringPredecessor)
                    {
                        let reply = hold_response(&mut cluster, packet);
                        if matches!(change, ElectDuringPredecessor | JointElectionDuringPredecessor) {
                            elect(&mut cluster);
                        } else {
                            advance_epoch(&mut cluster);
                        }
                        cluster.drain_until_idle([reply]);
                        continue;
                    }
                    if (issues == 1 && finish == InitialDeadline)
                        || (issues == 2 && finish == PredecessorDeadline)
                    {
                        let _held = hold_response(&mut cluster, packet);
                        tokio::time::advance(expire - Instant::now()).await;
                        continue;
                    }
                }
                cluster.drain_until_idle([packet]);
            }
        }
    };
    assert_eq!(bridge.calls.load(Ordering::Relaxed), 1, "{case}");
    let path = paths.try_recv().unwrap();
    assert!(paths.try_recv().is_err(), "{case}");
    let reads: Vec<_> = std::iter::from_fn(|| reads.try_recv().ok()).collect();
    let captured = capture.take();
    let hop: Vec<_> = captured.iter().map(|(_, row)| row).collect();
    let decision = hop
        .iter()
        .copied()
        .find(|row| row["stage"] == "put_entered")
        .unwrap();
    assert_eq!(decision.get("wait_count").is_some(), wait, "{case}");
    let success = result == Ok(ClientResponse::Stored);
    let error = result.err().map(|error| error.code);
    assert!(
        success
            || matches!(
                error,
                Some(ClientErrorCode::BackendUnavailable | ClientErrorCode::DeadlineExceeded)
            ),
        "{case}: {error:?}"
    );
    let snapshot = raft.partition_snapshot().unwrap();
    let prefix = snapshot.value_prefixes.get(&fixture.partition).copied();
    let version = prefix.map_or(0, |prefix| prefix.version as usize);
    let mut history: Vec<&[u8]> = if interleaved { vec![b"y"] } else { Vec::new() };
    if version > history.len() + usize::from(success) {
        history.push(b"z");
    }
    if success {
        history.push(b"x");
    }
    assert_eq!(version, history.len(), "{case}");
    if let Some(prefix) = prefix {
        for replica in [&fixture.owner, &fixture.transport.replicas[0]] {
            replica.assert_put_history(prefix, &history);
        }
    }
    if matches!(change, Stable | Pinned | Joint | PinnedJoint) {
        assert_eq!(success, matches!(finish, Complete | Predecessor), "{case}");
    }
    if change == ObservedExitJoint && finish != BeforeIssue {
        assert!(
            reads
                .iter()
                .any(|row| row["stage"] == "issued" && row["initial_put"].is_array()),
            "{case}"
        );
    }
    let row = json!({
        "case": case, "decision": decision, "reads": reads, "path": path, "hop": hop,
        "error": match error {
            None => None,
            Some(ClientErrorCode::DeadlineExceeded) => Some("DeadlineExceeded"),
            Some(ClientErrorCode::BackendUnavailable) => Some("Unavailable"),
            Some(error) => panic!("{case}: unexpected {error:?}"),
        },
        "seed": seed,
        "history": history.iter().map(|value| std::str::from_utf8(value).unwrap()).collect::<Vec<_>>(),
    });
    eprintln!("PLAN027_FORWARD_INTERLEAVING {row}");
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_owner_wait_holds_only_admission() {
    forwarded_owner_lag(OwnerLag::Admission).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_owner_wait_cancelled() {
    forwarded_owner_lag(OwnerLag::Cancel).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_owner_wait_drain() {
    forwarded_owner_lag(OwnerLag::Drain).await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_owner_wait_boundaries() {
    for schedule in [
        OwnerLag::LastCheck,
        OwnerLag::AfterLimit,
        OwnerLag::Saturated,
        OwnerLag::Incompatible,
        OwnerLag::WrongGeneration,
        OwnerLag::NoRegistration,
    ] {
        forwarded_owner_lag(schedule).await;
    }
}

#[tokio::test(start_paused = true)]
async fn plan027_b33c_owner_wait_skips_requested_epoch() {
    let run = forwarded_owner_lag(OwnerLag::SkipEpoch);
    #[cfg(feature = "od7-read-trace")]
    {
        use crate::hc2::m3_reply::OWNER_CALL_ROWS;
        OWNER_CALL_ROWS
            .scope(Default::default(), async {
                run.await;
                OWNER_CALL_ROWS.with(|rows| {
                    let rows = rows.borrow();
                    let refusals: Vec<_> = rows
                        .iter()
                        .filter(|(_, row)| row["stage"] == "not_started")
                        .collect();
                    let executions: Vec<_> = rows
                        .iter()
                        .filter(|(_, row)| row["stage"] == "put_entered")
                        .collect();
                    assert_eq!(refusals.len(), 1);
                    assert_eq!(executions.len(), 1);
                    assert_ne!(refusals[0].0, executions[0].0);
                    assert!(refusals[0].1["wait_count"].as_u64().unwrap() > 0);
                    assert_eq!(
                        refusals[0].1["observed_epoch"],
                        executions[0].1["call_epoch"]
                    );
                });
            })
            .await;
    }
    #[cfg(not(feature = "od7-read-trace"))]
    run.await;
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_snapshot_wait_cap() {
    for schedule in [
        OwnerLag::SnapshotAtLimit,
        OwnerLag::ImmediateSlowSnapshot,
        OwnerLag::SnapshotAfterLimit,
    ] {
        #[cfg(not(feature = "od7-read-trace"))]
        forwarded_owner_lag(schedule).await;
        #[cfg(feature = "od7-read-trace")]
        {
            use crate::hc2::m3_reply::OWNER_CALL_ROWS;

            OWNER_CALL_ROWS
                .scope(Default::default(), async {
                    forwarded_owner_lag(schedule).await;
                    OWNER_CALL_ROWS.with(|rows| {
                        let rows = rows.borrow();
                        let decision = rows
                            .iter()
                            .map(|(_, row)| row)
                            .find(|row| {
                                matches!(
                                    row["stage"].as_str(),
                                    Some("put_entered" | "route_refused")
                                )
                            })
                            .unwrap();
                        assert_eq!(decision["call_epoch"], decision["local_epoch"]);
                        match schedule {
                            OwnerLag::SnapshotAtLimit => {
                                assert_eq!(decision["stage"], "put_entered");
                                assert_eq!(decision["wait_count"], 5);
                            }
                            OwnerLag::ImmediateSlowSnapshot => {
                                assert_eq!(decision["stage"], "put_entered");
                                assert!(decision.get("wait_count").is_none());
                            }
                            OwnerLag::SnapshotAfterLimit => {
                                assert_eq!(decision["stage"], "route_refused");
                                assert_eq!(decision["reason"], "owner_epoch_wait_exhausted");
                            }
                            _ => unreachable!(),
                        }
                    });
                })
                .await;
        }
    }
}

fn poll_with_snapshot_delay<F: Future>(
    mut put: Pin<&mut F>,
    millis: u64,
) -> std::task::Poll<F::Output> {
    use crate::imap_hc2_route::BEFORE_FORWARDED_PUT_SNAPSHOT;
    use std::task::{Context, Waker};

    let before = Instant::now();
    let context = &mut Context::from_waker(Waker::noop());
    let advance_snapshot = Box::new(move || {
        // Tokio advances its paused clock before the future's first yield.
        let advance = tokio::time::advance(Duration::from_millis(millis));
        assert!(std::pin::pin!(advance)
            .poll(&mut Context::from_waker(Waker::noop()))
            .is_pending());
    });
    let result =
        BEFORE_FORWARDED_PUT_SNAPSHOT.sync_scope(advance_snapshot, || put.as_mut().poll(context));
    assert_eq!(Instant::now() - before, Duration::from_millis(millis));
    result
}

async fn forwarded_owner_lag(schedule: OwnerLag) {
    use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter};
    use OwnerLag::*;

    #[cfg(feature = "od7-read-trace")]
    let interleaved = schedule == Interleaved;
    #[cfg(not(feature = "od7-read-trace"))]
    let interleaved = false;
    let operations = Arc::new(IMapOps::new(crate::config::IMapOperationalConfig {
        max_inflight: 1 + usize::from(interleaved),
        ..Default::default()
    }));
    // Each node owns its admission capacity. The fixture constructs the owner first.
    let mut owner_operations = Some(operations.clone());
    let mut group = Group::with_replicas(|who, config| {
        let mut replica = replica(who, config, scope);
        Arc::get_mut(&mut replica).unwrap().operations = owner_operations.take();
        replica
    })
    .await;
    if schedule == NewSource {
        group.pin_original_placement();
    }
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = group;
    let raft = backend.raft.clone();
    let old = raft.partition_snapshot().unwrap();
    cluster.filters().add_filter(
        RaftPacketFilter::new()
            .recv(2)
            .message_type(MessageType::MsgAppend)
            .action(RaftFilterAction::Hold),
    );
    if schedule == NewSource {
        cluster.join_member(1, "new-source").await.unwrap();
    } else {
        super::super::route_fixture::propose_wave(&mut cluster, &fixture.owner, unrelated);
        cluster.tick_node(1);
    }
    let source_view = cluster.node(3).partition_snapshot().unwrap();
    assert!(source_view.epoch > old.epoch);
    assert_eq!(raft.partition_snapshot().unwrap().epoch, old.epoch);
    let members = source_view
        .members
        .iter()
        .map(|member| PartitionMember {
            node: member.node_id.clone(),
            generation: member.generation,
        })
        .collect::<Vec<_>>();
    let compatibles = if schedule == Incompatible {
        Vec::new()
    } else {
        members.clone()
    };
    operations.record_compatible(&source_view, compatibles);
    let source = if schedule == NewSource {
        let member = members
            .into_iter()
            .find(|member| member.node.as_str() == "new-source")
            .unwrap();
        assert!(!old.members.iter().any(|entry| entry.node_id == member.node));
        replica(member, fixture.owner.replication, scope)
    } else if schedule == WrongGeneration {
        let mut member = fixture.transport.replicas[0].local.clone();
        member.generation = member.generation.next();
        replica(member, fixture.owner.replication, scope)
    } else {
        fixture.transport.replicas[0].clone()
    };
    let backend = Arc::new(backend);
    let owner = Arc::new(RoutedValueBackend::new(
        backend.clone(),
        deadline_profile(),
        1024,
    ));
    let (ingress, bridge) = forwarder(cluster.node(3), source, owner);
    let dispatcher = ClientSurfaceDispatcher::from_backend(Default::default(), ingress).unwrap();
    let started = Instant::now();
    let deadline = Instant::now() + WRITE_WAIT;
    let put = forward(&dispatcher, b"late view", deadline);
    #[cfg(feature = "od7-read-trace")]
    let (capture, mut paths) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let put = put_path::CAPTURE.scope(capture, put);
    #[cfg(feature = "od7-read-trace")]
    let (capture_reads, mut reads) = tokio::sync::mpsc::unbounded_channel();
    #[cfg(feature = "od7-read-trace")]
    let put = crate::imap_owner_read::m3_read_trace::CAPTURE.scope(capture_reads, put);
    #[cfg(feature = "od7-read-trace")]
    let (reached, resume) = (
        Arc::new(tokio::sync::Notify::new()),
        Arc::new(tokio::sync::Notify::new()),
    );
    #[cfg(feature = "od7-read-trace")]
    let put = async {
        if matches!(schedule, RefusedBeforeIssue | Interleaved) {
            PUT_ROUTE_TEST_GATE
                .scope((reached.clone(), resume.clone(), false), put)
                .await
        } else {
            put.await
        }
    };
    let mut put = Box::pin(put);
    if schedule == Saturated {
        let permit = operations.enter(true).unwrap();
        assert_eq!(put.await.unwrap_err().code, ClientErrorCode::RateLimited);
        drop(permit);
        assert_eq!(operations.inflight(), 0);
        return;
    }
    if schedule == WrongGeneration {
        assert_eq!(
            futures_util::poll!(put.as_mut()),
            std::task::Poll::Ready(Err(crate::imap_owner_read::unavailable()))
        );
        assert_eq!(operations.inflight(), 0);
        assert_eq!(fixture.version(), 0);
        return;
    }
    if schedule != ImmediateSlowSnapshot {
        assert!(
            futures_util::poll!(put.as_mut()).is_pending(),
            "{schedule:?}"
        );
    }
    if schedule != ImmediateSlowSnapshot {
        assert_eq!(operations.inflight(), 1);
        assert_eq!(fixture.owner.writes.available_permits(), MAX_WRITES);
        {
            let lane = fixture.owner.lane(fixture.partition).unwrap();
            let _writer = lane.writer.try_acquire().unwrap();
            let _storage = lane.storage.try_lock().unwrap();
            let (_, watch, _) = raft
                .watch_direct_put_route(
                    fixture.partition,
                    &fixture.owner.local,
                    fixture.owner.replication.sync_backups,
                )
                .unwrap();
            assert!(
                watch.is_some(),
                "owner waiting holds a registration from the old epoch"
            );
            let reads: Vec<_> = (0..256)
                .map(|_| raft.begin_read_index().unwrap().0)
                .collect();
            drop(reads);
        }
        assert!(messages.try_recv().is_err());
        assert_eq!(fixture.owner.owner_applies(), 0);
        if schedule == Cancel {
            drop(put);
            assert_eq!(operations.inflight(), 0);
            return;
        }
        if schedule == Drain {
            let before = Instant::now();
            operations.begin_drain();
            assert_eq!(
                put.await.unwrap_err().code,
                ClientErrorCode::BackendUnavailable
            );
            assert_eq!(Instant::now(), before);
            assert_eq!(operations.inflight(), 0);
            return;
        }
        if schedule == SkipEpoch {
            let leader = cluster.node(1);
            let epoch = source_view.epoch;
            leader
                .propose_primary_rebalance(hydracache::PrimaryRebalanceCommand::Cancel {
                    id: epoch,
                    at_epoch: epoch,
                })
                .unwrap();
            cluster.drain_until_idle(leader.take_outbound_messages());
            cluster.tick_node(1);
        }
        if matches!(schedule, LastCheck | AfterLimit) {
            for millis in [5, 10, 20, 20, 20] {
                tokio::time::advance(Duration::from_millis(millis)).await;
                assert!(futures_util::poll!(put.as_mut()).is_pending());
            }
            if schedule == AfterLimit {
                tokio::time::advance(Duration::from_millis(20)).await;
                assert_eq!(
                    put.await.unwrap_err().code,
                    ClientErrorCode::BackendUnavailable
                );
                assert_eq!(operations.inflight(), 0);
                assert_eq!(fixture.version(), 0);
                return;
            }
        }
        if matches!(schedule, SnapshotAtLimit | SnapshotAfterLimit) {
            for millis in [5, 10, 20, 20] {
                tokio::time::advance(Duration::from_millis(millis)).await;
                assert!(futures_util::poll!(put.as_mut()).is_pending());
                assert!(messages.try_recv().is_err());
            }
            tokio::time::advance(Duration::from_millis(20)).await;
            assert_eq!(Instant::now() - started, Duration::from_millis(75));
        }
    }
    cluster.filters().recover();
    let delayed = cluster.filters().release_held();
    cluster.drain_until_idle(delayed);
    cluster.tick_node(1);
    let caught = raft.partition_snapshot().unwrap();
    assert_eq!(
        caught.epoch.value(),
        source_view.epoch.value() + u64::from(schedule == SkipEpoch)
    );
    assert_eq!(caught.applied_index, caught.commit_index);
    match schedule {
        SnapshotAfterLimit => {
            assert_eq!(
                poll_with_snapshot_delay(put.as_mut(), 21),
                std::task::Poll::Ready(Err(crate::imap_owner_read::unavailable()))
            );
            assert_eq!(Instant::now() - started, Duration::from_millis(96));
            assert_eq!(operations.inflight(), 0);
            assert!(
                messages.try_recv().is_err(),
                "issued a ReadIndex or proposal"
            );
            #[cfg(feature = "od7-read-trace")]
            assert!(paths.try_recv().is_err(), "entered PUT");
            assert_eq!(fixture.owner.owner_applies(), 0);
            assert_eq!(fixture.version(), 0);
            let (_, watch, _) = raft
                .watch_direct_put_route(
                    fixture.partition,
                    &fixture.owner.local,
                    fixture.owner.replication.sync_backups,
                )
                .unwrap();
            assert!(watch.is_some(), "late snapshot leaked its registration");
            return;
        }
        SnapshotAtLimit => {
            assert!(poll_with_snapshot_delay(put.as_mut(), 20).is_pending());
            assert_eq!(Instant::now() - started, Duration::from_millis(95));
        }
        ImmediateSlowSnapshot => {
            assert!(poll_with_snapshot_delay(put.as_mut(), 96).is_pending());
            assert_eq!(Instant::now() - started, Duration::from_millis(96));
        }
        _ => {}
    }
    let _occupied = (schedule == NoRegistration).then(|| {
        raft.watch_direct_put_route(
            fixture.partition,
            &fixture.owner.local,
            fixture.owner.replication.sync_backups,
        )
        .unwrap()
        .1
        .expect("occupy registration in the caught-up epoch")
    });
    #[cfg(feature = "od7-read-trace")]
    if matches!(schedule, RefusedBeforeIssue | Interleaved) {
        tokio::time::advance(Duration::from_millis(5)).await;
        tokio::select! {
            reply = put.as_mut() => panic!("completed before registered PUT reached the gate: {reply:?}"),
            () = reached.notified() => {}
        }
        assert!(messages.try_recv().is_err(), "issued Q before the gate");
        if interleaved {
            let earlier = ClientRequestEnvelope::new("interleaved", super::put(b"interleaved"));
            let earlier = backend.write_at_proven("tenant", &earlier, 1024, deadline, None);
            assert_eq!(
                drive(&mut cluster, &mut messages, std::pin::pin!(earlier))
                    .await
                    .unwrap()
                    .0,
                ClientResponse::Stored
            );
            assert_eq!(fixture.version(), 1);
        } else {
            cluster.propose_remove_voter(1, 2).unwrap();
            cluster.tick_node(1);
        }
        resume.notify_one();
    }
    if schedule == ThenRefresh {
        let (first, old_reply) = hold_round(&mut cluster, put.as_mut(), &mut messages, false).await;
        let leader = cluster.node(1);
        let epoch = caught.epoch;
        leader
            .propose_primary_rebalance(hydracache::PrimaryRebalanceCommand::Cancel {
                id: epoch,
                at_epoch: epoch,
            })
            .unwrap();
        cluster.drain_until_idle(leader.take_outbound_messages());
        cluster.tick_node(1);
        let (next, reply) = hold_round(&mut cluster, put.as_mut(), &mut messages, false).await;
        assert_ne!(first, next);
        cluster.drain_until_idle(old_reply.into_iter().chain(reply));
    }
    let result = drive(&mut cluster, &mut messages, put.as_mut()).await;
    assert_eq!(
        bridge.calls.load(Ordering::Relaxed),
        if schedule == SkipEpoch { 2 } else { 1 },
    );
    assert_eq!(operations.inflight(), 0);
    if schedule == SkipEpoch {
        assert_eq!(fixture.owner.owner_applies(), 1);
    }
    #[cfg(feature = "od7-read-trace")]
    if matches!(
        schedule,
        CatchUp | ThenRefresh | RefusedBeforeIssue | Interleaved
    ) {
        use crate::hc2::m3_reply::OWNER_CALL_ROWS;

        let path = paths.try_recv().unwrap();
        let reads: Vec<_> = std::iter::from_fn(|| reads.try_recv().ok()).collect();
        let _ = OWNER_CALL_ROWS.try_with(|rows| {
            let rows = rows.borrow();
            let decision = rows
                .iter()
                .map(|(_, row)| row)
                .find(|row| row["stage"] == "put_entered")
                .unwrap();
            assert!(decision["wait_count"].as_u64().unwrap() > 0);
            let captured = serde_json::json!({
                "case": format!("Wait{schedule:?}"),
                "decision": decision,
                "reads": reads,
                "path": path,
            });
            eprintln!("PLAN027_B33_WAIT_M3 {captured}");
        });
        if schedule == RefusedBeforeIssue {
            assert!(result.is_err());
            assert!(reads.iter().all(|row| row["stage"] != "issued"));
            assert_eq!(fixture.version(), 0);
            return;
        }
        if interleaved {
            assert_eq!(result, Ok(ClientResponse::Stored));
            let prefix = raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition];
            assert_eq!(prefix.version, 2);
            assert_eq!(
                fixture
                    .owner
                    .assert_put_history(prefix, &[b"interleaved", b"late view"]),
                fixture.transport.replicas[0]
                    .assert_put_history(prefix, &[b"interleaved", b"late view"])
            );
            assert!(reads
                .iter()
                .any(|row| row["stage"] == "issued" && row["initial_put"].is_null()));
            return;
        }
    }
    if matches!(schedule, NoRegistration | Incompatible) {
        assert_eq!(result, Err(crate::imap_owner_read::unavailable()));
        assert_eq!(fixture.owner.owner_applies(), 0);
        assert_eq!(fixture.version(), 0);
        return;
    }
    assert_eq!(result, Ok(ClientResponse::Stored), "{schedule:?}");
    assert!(Instant::now() < deadline);
    let view = raft.partition_snapshot().unwrap();
    let prefix = view.value_prefixes[&fixture.partition];
    assert_eq!(prefix.version, 1);
    assert_eq!(prefix.epoch, view.epoch);
    let image = fixture.owner.assert_put_history(prefix, &[b"late view"]);
    assert_eq!(
        fixture.transport.replicas[0].assert_put_history(prefix, &[b"late view"]),
        image
    );
    assert_single_prefix_proposal(&cluster, prefix);
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_initial_rejects_mismatched_saved_source_epoch() {
    use crate::imap_hc2_route::SAVED_SOURCE_EPOCH;

    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    let source = &fixture.transport.replicas[0].local;
    let before = backend.raft.partition_snapshot().unwrap();
    let admitted = before
        .members
        .iter()
        .find(|member| member.node_id == source.node && member.generation == source.generation)
        .unwrap();
    let wrong_epoch = ClusterEpoch::new(admitted.epoch.value() + 1);
    let (dispatcher, _) = dispatcher_for_put(
        backend,
        Some((cluster.node(3), fixture.transport.replicas[0].clone())),
    );
    let attempt = SAVED_SOURCE_EPOCH.scope(
        wrong_epoch,
        forward(
            &dispatcher,
            b"mismatched source",
            Instant::now() + WRITE_WAIT,
        ),
    );
    let result = drive(&mut cluster, &mut messages, std::pin::pin!(attempt)).await;
    assert_eq!(result, Err(before_apply()));
    assert_eq!(fixture.owner.owner_applies(), 0);
    assert_eq!(fixture.version(), 0);
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_observed_unregistered_install_refuses_before_flush() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    let (dispatcher, bridge) = dispatcher_for_put(
        backend,
        Some((cluster.node(3), fixture.transport.replicas[0].clone())),
    );
    let attempt = SKIP_INSTALL_REGISTRATION_FOR_TEST.scope(
        (),
        forward(&dispatcher, b"new", Instant::now() + WRITE_WAIT),
    );
    let reply = drive(&mut cluster, &mut messages, std::pin::pin!(attempt)).await;
    assert_unknown(reply);
    assert_eq!(fixture.owner.owner_applies(), 0);
    assert_eq!(fixture.transport.apply_calls.load(Ordering::Relaxed), 0);
    assert_eq!(fixture.version(), 0);
    assert_eq!(bridge.unwrap().calls.load(Ordering::Relaxed), 1);
}

fn owner_call(
    route: &crate::imap_topology::PartitionPlacement,
    source: &PartitionMember,
    value: &[u8],
) -> OwnerCall {
    let profile = deadline_profile();
    serde_json::from_value(serde_json::json!({
        "version": 1,
        "target": route.primary,
        "epoch": route.epoch,
        "source": source,
        "partition": route.partition,
        "principal": profile.principal(),
        "tenant": profile.tenant,
        "expires_at_ms": u64::MAX,
        "envelope": ClientRequestEnvelope::new("owner-call", put(value)),
    }))
    .unwrap()
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_delayed_duplicate_after_other_write() {
    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    let raft = backend.raft.clone();
    let routed = RoutedValueBackend::new(Arc::new(backend), deadline_profile(), 1024);
    let route = || {
        fixture
            .owner
            .placement(&raft.partition_snapshot().unwrap(), fixture.partition)
            .unwrap()
    };
    let source = &fixture.transport.replicas[0].local;
    let original = route();
    for (index, value) in [b"first".as_slice(), b"second".as_slice()]
        .into_iter()
        .enumerate()
    {
        if index == 1 {
            start_wave(&mut cluster, &fixture.owner, unrelated);
        }
        let current = route();
        let put = routed.receive(
            source.node.as_str(),
            current.epoch.value(),
            owner_call(&current, source, value),
        );
        let result = drive(&mut cluster, &mut messages, std::pin::pin!(put)).await;
        assert_eq!(result.outcome, Ok(ClientResponse::Stored));
    }
    let duplicate = routed.receive(
        source.node.as_str(),
        original.epoch.value(),
        owner_call(&original, source, b"first"),
    );
    let result = drive(&mut cluster, &mut messages, std::pin::pin!(duplicate)).await;
    assert_eq!(
        result.outcome,
        Err(ClientErrorEnvelope::new(
            ClientErrorCode::BackendUnavailable,
            false,
            format!("imap_owner_not_started_v1 {}", route().epoch.value()),
        ))
    );
    assert_eq!(fixture.owner.owner_applies(), 2);
    let prefix = raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition];
    assert_eq!(prefix.version, 2);
    assert_eq!(
        fixture
            .owner
            .assert_put_history(prefix, &[b"first", b"second"]),
        fixture.transport.replicas[0].assert_put_history(prefix, &[b"first", b"second"])
    );
}

#[tokio::test]
async fn plan027_b33c_transport_real_owner_redirect_and_lost_reply() {
    use axum::{
        body::{Body, Bytes},
        extract::{ConnectInfo, Request},
        middleware::{self, Next},
        serve::ListenerExt,
    };
    use std::net::SocketAddr;

    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        ..
    } = Group::new().await;
    let raft = backend.raft.clone();
    let route = fixture
        .owner
        .placement(&raft.partition_snapshot().unwrap(), fixture.partition)
        .unwrap();
    let source = &fixture.transport.replicas[0].local;
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let (transport, routes) = crate::grid_host::test_owner_http_transport(
        Arc::new(RoutedValueBackend::new(
            Arc::new(backend),
            deadline_profile(),
            1024,
        )),
        fixture.owner.clone(),
        raft.clone(),
        source.node.clone(),
        listener.local_addr().unwrap(),
    );
    struct HttpReplies {
        connections: Mutex<Vec<SocketAddr>>,
        accepted: AtomicU64,
        mode: std::sync::atomic::AtomicU16,
        resume: Semaphore,
    }
    let replies = Arc::new(HttpReplies {
        connections: Mutex::new(Vec::new()),
        accepted: AtomicU64::new(0),
        mode: std::sync::atomic::AtomicU16::new(200),
        resume: Semaphore::new(0),
    });
    let routes = routes.layer(middleware::from_fn_with_state(
        replies.clone(),
        |axum::extract::State(replies): axum::extract::State<Arc<HttpReplies>>,
         ConnectInfo(peer): ConnectInfo<SocketAddr>,
         request: Request,
         next: Next| async move {
            assert_eq!(request.version(), axum::http::Version::HTTP_11);
            let path = request.uri().path().to_owned();
            replies.connections.lock().unwrap().push(peer);
            let mut response = next.run(request).await;
            assert_eq!(response.status(), StatusCode::OK);
            match replies.mode.load(Ordering::Relaxed) {
                code @ (307 | 308) => {
                    *response.status_mut() = StatusCode::from_u16(code).unwrap();
                    response
                        .headers_mut()
                        .insert(axum::http::header::LOCATION, path.parse().unwrap());
                    response
                }
                0 => {
                    let lost = std::io::Error::other("connection lost after owner response");
                    let stream = futures_util::stream::once(async { Err::<Bytes, _>(lost) });
                    axum::response::Response::new(Body::from_stream(stream))
                }
                1 => {
                    replies.resume.acquire().await.unwrap().forget();
                    response
                }
                200 => response,
                299 => {
                    response
                        .headers_mut()
                        .insert(axum::http::header::CONNECTION, "close".parse().unwrap());
                    response
                }
                code => panic!("unexpected test mode {code}"),
            }
        },
    ));
    let counted = replies.clone();
    let listener = listener.tap_io(move |_| {
        counted.accepted.fetch_add(1, Ordering::Relaxed);
    });
    let server = tokio::spawn(async move {
        axum::serve(
            listener,
            routes.into_make_service_with_connect_info::<SocketAddr>(),
        )
        .await
        .unwrap();
    });
    let values = [b"1", b"2", b"3", b"4", b"5", b"6", b"7", b"8"];
    for (index, (status, value)) in [200, 200, 200, 299, 307, 308, 0, 1]
        .into_iter()
        .zip(values)
        .enumerate()
    {
        replies.mode.store(status, Ordering::Relaxed);
        let call = owner_call(&route, source, value);
        let reply = drive(
            &mut cluster,
            &mut messages,
            std::pin::pin!(transport.call_owner(&call, None)),
        )
        .await;
        if matches!(status, 200 | 299) {
            assert_eq!(reply.unwrap().outcome, Ok(ClientResponse::Stored));
        } else {
            assert!(reply.is_err(), "response mode {status}");
        }
        assert_eq!(fixture.owner.owner_applies(), (index + 1) as u64);
        assert_eq!(fixture.version(), (index + 1) as u64);
        if status == 1 {
            replies.resume.add_permits(1);
        }
        assert_eq!(replies.connections.lock().unwrap().len(), index + 1);
        if index < 4 {
            assert_eq!(replies.accepted.load(Ordering::Relaxed), 1);
        }
    }
    server.abort();
    let peers = replies.connections.lock().unwrap();
    assert_ne!(
        peers[3], peers[4],
        "calls after closing the pooled socket must reconnect"
    );
    let ordinary_connections = peers[..4]
        .iter()
        .collect::<std::collections::BTreeSet<_>>()
        .len();
    assert_eq!(ordinary_connections, 1);
    eprintln!(
        "ordinary forwarded PUTs: 4 calls, 4 owner effects, {ordinary_connections} connection"
    );
    let prefix = raft.partition_snapshot().unwrap().value_prefixes[&fixture.partition];
    let history = values.map(|value| value.as_slice());
    assert_eq!(
        fixture.owner.assert_put_history(prefix, &history),
        fixture.transport.replicas[0].assert_put_history(prefix, &history)
    );
}

#[tokio::test(start_paused = true)]
async fn plan027_forwarded_owner_wait_preserves_original_deadline() {
    use hydracache_cluster_testkit::{RaftFilterAction, RaftPacketFilter};

    let Group {
        mut cluster,
        fixture,
        backend,
        mut messages,
        unrelated,
    } = Group::new().await;
    cluster.filters().add_filter(
        RaftPacketFilter::new()
            .recv(2)
            .message_type(MessageType::MsgAppend)
            .action(RaftFilterAction::Hold),
    );
    let epoch = super::super::route_fixture::propose_wave(&mut cluster, &fixture.owner, unrelated);
    cluster.tick_node(1);
    let view = cluster.node(3).partition_snapshot().unwrap();
    assert_eq!(view.epoch, epoch);
    let route = fixture.owner.placement(&view, fixture.partition).unwrap();
    let source = &fixture.transport.replicas[0].local;
    let routed = RoutedValueBackend::new(Arc::new(backend), deadline_profile(), 1024);
    let mut call = serde_json::to_value(owner_call(&route, source, b"deadline")).unwrap();
    call["expires_at_ms"] = serde_json::json!(crate::hc2::unix_time_ms() + 200);
    let mut put = std::pin::pin!(async {
        routed
            .receive(
                source.node.as_str(),
                epoch.value(),
                serde_json::from_value(call).unwrap(),
            )
            .await
            .outcome
    });
    assert!(futures_util::poll!(put.as_mut()).is_pending());
    for delay in [5, 10, 20, 20] {
        tokio::time::advance(Duration::from_millis(delay)).await;
        assert!(futures_util::poll!(put.as_mut()).is_pending());
    }
    cluster.filters().recover();
    let delayed = cluster.filters().release_held();
    cluster.drain_until_idle(delayed);
    cluster.tick_node(1);
    let (_, reply) = hold_round(&mut cluster, put.as_mut(), &mut messages, false).await;
    tokio::time::advance(Duration::from_millis(126)).await;
    cluster.drain_until_idle(reply);
    let result = drive(&mut cluster, &mut messages, put.as_mut()).await;
    assert_eq!(result.unwrap_err().code, ClientErrorCode::DeadlineExceeded);
    assert_eq!(fixture.owner.owner_applies(), 0);
    assert_eq!(fixture.version(), 0);
}

#[tokio::test]
async fn plan027_b33c_transport_disconnect_before_owner_receive() {
    use tokio::io::{AsyncBufReadExt, AsyncReadExt, BufReader};

    let Group {
        fixture, backend, ..
    } = Group::new().await;
    let raft = backend.raft.clone();
    let view = raft.partition_snapshot().unwrap();
    let route = fixture.owner.placement(&view, fixture.partition).unwrap();
    let source = &fixture.transport.replicas[0].local;
    let owner = Arc::new(RoutedValueBackend::new(
        Arc::new(backend),
        deadline_profile(),
        1024,
    ));
    for stop in 0..4 {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let (transport, _) = crate::grid_host::test_owner_http_transport(
            owner.clone(),
            fixture.owner.clone(),
            raft.clone(),
            source.node.clone(),
            listener.local_addr().unwrap(),
        );
        let call = owner_call(&route, source, b"disconnect");
        let mut pending = std::pin::pin!(transport.call_owner(&call, None));
        let disconnect = async {
            let (socket, _) = listener.accept().await.unwrap();
            // Read only the chosen portion of the request, then close without an ACK.
            if stop == 0 {
                return;
            }
            let mut socket = BufReader::new(socket);
            let mut line = String::new();
            assert_ne!(socket.read_line(&mut line).await.unwrap(), 0);
            assert!(line.starts_with("POST "));
            let mut len = None;
            loop {
                line.clear();
                assert_ne!(socket.read_line(&mut line).await.unwrap(), 0);
                if line == "\r\n" {
                    break;
                }
                if let Some(value) = line.to_ascii_lowercase().strip_prefix("content-length:") {
                    len = Some(value.trim().parse::<usize>().unwrap());
                }
            }
            if stop > 1 {
                let size = if stop == 2 { 1 } else { len.unwrap() };
                let mut body = vec![0; size];
                socket.read_exact(&mut body).await.unwrap();
                if stop == 3 {
                    let decoded: hydracache_cluster_transport_axum::ClusterOpaqueMessage =
                        serde_json::from_slice(&body).unwrap();
                    let full: OwnerCall =
                        serde_json::from_slice(&decoded.decode_payload().unwrap()).unwrap();
                    assert_eq!(hash(&full), hash(&call));
                }
            }
        };
        tokio::select! {
            biased;
            () = disconnect => {}
            reply = &mut pending => panic!("no local TCP connection reached cut {stop}: {reply:?}"),
        }
        assert!(pending.await.is_err());
        assert!(futures_util::poll!(std::pin::pin!(listener.accept())).is_pending());
        assert_eq!(fixture.owner.owner_applies(), 0);
    }
}
