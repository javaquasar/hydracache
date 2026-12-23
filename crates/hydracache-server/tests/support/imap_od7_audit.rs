//! Local OD-7 fixture characterization, without daemons, netem or real credentials.
use super::*;
use hydracache_client_hc2::adapter::{AdapterConnection, ConnectionControl, TransportAdapter};
use hydracache_client_hc2::wire::{
    client_envelope, invocation_request, invocation_response, server_envelope, ClientEnvelope,
    HandshakeAck, InvocationResponse, MutationResult, ResponseMeta, RetryDirective, ServerEnvelope,
};
use hydracache_client_hc2::{ClientConfig, TransportKind};
use std::collections::{BTreeMap, BTreeSet};
use std::io::Write;

// Explicit opt-in for local evidence. Never overwrite another run or write
// to the qualification runner's output directory by default.
fn export(name: &str) -> Option<std::io::BufWriter<std::fs::File>> {
    let path = PathBuf::from(std::env::var_os("HYDRACACHE_OD7_LOCAL_AUDIT_DIR")?).join(name);
    Some(std::io::BufWriter::new(
        std::fs::File::create_new(path).unwrap(),
    ))
}

#[test]
fn h3_key_distribution_and_group_shape() {
    let names = ["alpha".to_owned(), "beta".to_owned(), "gamma".to_owned()];
    let keys = crate::od7_keys_for_members(&names, 75_007);
    let scope = crate::fixture_imap_scope();
    let partition = |key: &Bytes| scope.locate(key.to_vec()).unwrap().0.value();
    let mut group_coverage = BTreeSet::new();
    let mut point_frequency = BTreeMap::new();
    let mut owners = [0; 3];
    for sequence in 0..10_000 {
        let (owner, round) = owner_round(sequence, keys.len());
        owners[owner] += 1;
        let point = pick(&keys[owner].point, round);
        *point_frequency.entry(partition(&point)).or_insert(0_u32) += 1;
    }
    for target in &keys {
        let owned: BTreeSet<_> = target.point.iter().map(partition).collect();
        assert_eq!(owned.len(), target.point.len());
        assert_eq!(target.bulk.len(), 8);
        for group in &target.bulk {
            assert_eq!(group.iter().collect::<BTreeSet<_>>().len(), 16);
            let mut multiplicity = BTreeMap::new();
            for key in group {
                let p = partition(key);
                assert!(owned.contains(&p));
                group_coverage.insert(p);
                *multiplicity.entry(p).or_insert(0) += 1;
            }
            assert_eq!(multiplicity.len(), 8);
            assert!(multiplicity.values().all(|n| *n == 2));
        }
    }
    let counts = keys.iter().map(|k| k.point.len()).collect::<Vec<_>>();
    let min = *point_frequency.values().min().unwrap();
    let max = *point_frequency.values().max().unwrap();
    println!(
        "H3 keys: owned={counts:?}, selected={owners:?}, per partition={min}..{max}, bulk={}",
        group_coverage.len()
    );
    assert_eq!(point_frequency.len(), 271);
    assert_eq!(owners, [3334, 3333, 3333]);
    assert!(max > min + 1);
    assert_eq!(group_coverage.len(), 192);
}

#[tokio::test]
async fn h3_rtt_request_and_authenticated_response_are_not_64_bytes() {
    use axum::body::{to_bytes, Body};
    use axum::http::Request;
    use hydracache_cluster_transport_axum::{
        AllowAllAuthorizer, ClusterRouteAuth, StaticNodeIdentityProvider,
    };
    use hydracache_server::{
        LocalManagementSnapshotProvider, ManagementMemberSnapshot, ManagementSnapshotRpcService,
    };
    use tower::ServiceExt;
    #[derive(Debug)]
    struct Unused;
    impl LocalManagementSnapshotProvider for Unused {
        fn local_snapshot(&self) -> Option<ManagementMemberSnapshot> {
            panic!("capabilities should not take a member snapshot");
        }
    }
    let http = reqwest::Client::new();
    let probe = RttProbe {
        http: &http,
        addresses: &[],
        key_id: "fixture",
        token: "fixture",
    };
    let request = probe.request(([127, 0, 0, 1], 1).into()).build().unwrap();
    assert_eq!(request.method(), reqwest::Method::GET);
    assert_eq!(request.url().path(), CAPABILITIES_PATH);
    assert!(request.headers().contains_key("x-hydracache-node-token"));
    assert!(request.body().is_none());
    let auth = ClusterRouteAuth::secure(
        Arc::new(StaticNodeIdentityProvider::new(
            hydracache::ClusterNodeId::from("member-a"),
            probe.key_id,
            probe.token,
        )),
        Arc::new(AllowAllAuthorizer),
    );
    let app = ManagementSnapshotRpcService::new(Arc::new(Unused), auth).routes();
    let mut get = Request::get(request.url().path())
        .body(Body::empty())
        .unwrap();
    *get.headers_mut() = request.headers().clone();
    let response = app.oneshot(get).await.unwrap();
    assert!(response.status().is_success());
    let bytes = to_bytes(response.into_body(), 4096).await.unwrap();
    assert_eq!(&bytes[..], br#"{"snapshot_schema_versions":[1,2]}"#);
    println!(
        "H3 capabilities payload bytes: request=0 response={}",
        bytes.len()
    );
}

#[test]
fn h3_cell_rank_units_and_failure_receipt() {
    let dir = tempfile::tempdir().unwrap();
    let env = Od7Env {
        run_dir: dir.path().to_owned(),
        emulated_rtt_us: Some(200),
        netem_hook: None,
        samples: 10_000,
        seed: 75_007,
    };
    let mut raw = vec![900_000; env.samples];
    raw[..100].fill(5_000_000);
    let saturation = Saturation {
        ops_per_sec: 3490.0,
        concurrency: 4,
    };
    let good = cell(
        "read",
        "owner",
        128,
        "util_50",
        &raw,
        saturation,
        Some(1745.0),
    );
    assert_eq!(good.member_p99_us, 900.0);
    raw[100] = 5_000_000;
    assert_eq!(nearest_rank_us(&raw, 99), 5000.0);
    let failure = FailureRecord {
        family: "read",
        endpoint: "owner",
        payload_bytes: 128,
        phase: "util_80".into(),
        saturation_ops_per_sec: Some(3490.0),
        saturation_concurrency: Some(4),
        error: "fixture refusal".into(),
    };
    let result = std::panic::catch_unwind(|| stop_run(&env, &[200_000], &[good], failure));
    assert!(result.is_err());
    let record: serde_json::Value =
        serde_json::from_slice(&std::fs::read(dir.path().join("run.json")).unwrap()).unwrap();
    assert!(record["rtt"].is_null());
    assert_eq!(record["cells"].as_array().unwrap().len(), 1);
    assert_eq!(record["cells"][0]["samples"], 10_000);
    assert_eq!(record["cells"][0]["member_p99_us"], 900.0);
    assert_eq!(record["failure"]["phase"], "util_80");
    assert_eq!(record["failure"]["error"], "fixture refusal");
    if let Some(mut out) = export("partial.json") {
        serde_json::to_writer_pretty(&mut out, &record).unwrap();
        out.flush().unwrap();
    }
}

// Advance the paused Tokio clock inside the actual SDK operation. No network
// timers or machine-speed assumptions enter the raw latency assertions.
#[derive(Clone, Default)]
struct Peer {
    member: usize,
    log: Arc<std::sync::Mutex<Vec<(usize, invocation_request::Operation)>>>,
    batch_fault: Option<&'static str>,
    put_error: Option<hydracache_client_hc2::wire::StableErrorCode>,
    get_fault: Option<&'static str>,
}

fn success(result: invocation_response::Result) -> InvocationResponse {
    InvocationResponse {
        meta: Some(ResponseMeta {
            retry: RetryDirective::Never.into(),
            topology_epoch: 1,
            ..Default::default()
        }),
        result: Some(result),
    }
}

fn applied() -> invocation_response::Result {
    invocation_response::Result::Mutation(MutationResult { applied: true })
}

fn batch_reply(count: usize, fault: Option<&str>) -> invocation_response::Result {
    use hydracache_client_hc2::wire::{BatchItemReceipt, BatchItemState, BatchResult};
    let mut items = vec![success(applied()); count];
    let mut receipts: Vec<_> = (1..=count as u32)
        .map(|item_id| BatchItemReceipt {
            item_id,
            state: BatchItemState::Confirmed.into(),
            ..Default::default()
        })
        .collect();
    match fault {
        Some("missing") => {
            items.pop();
        }
        Some("short") => {
            receipts.pop();
        }
        Some("reordered") => receipts.swap(0, 1),
        Some("absent") => receipts.clear(),
        None => {}
        _ => unreachable!(),
    }
    invocation_response::Result::Batch(BatchResult { items, receipts })
}
impl ConnectionControl for Peer {
    fn close(&self) {}
}

#[async_trait::async_trait]
impl TransportAdapter for Peer {
    fn kind(&self) -> TransportKind {
        TransportKind::GrpcBidirectional
    }

    async fn connect(&self, _: &ClientConfig) -> Result<AdapterConnection, ClientError> {
        use tokio::sync::mpsc;
        let (outbound, mut requests) = mpsc::channel::<ClientEnvelope>(8);
        let (send, inbound) = mpsc::channel(8);
        let peer = self.clone();
        tokio::spawn(async move {
            while let Some(frame) = requests.recv().await {
                let message = match frame.message.unwrap() {
                    client_envelope::Message::Handshake(hello) => {
                        server_envelope::Message::Handshake(HandshakeAck {
                            generation: frame.generation,
                            accepted: hello.requested,
                            connection_generation: frame.connection_generation,
                            topology_epoch: 1,
                            cluster_id: "clock-audit".into(),
                            ..Default::default()
                        })
                    }
                    client_envelope::Message::Invocation(invocation) => {
                        use invocation_request::Operation as Op;
                        let op = invocation.operation.unwrap();
                        let (ms, reply) = match &op {
                            Op::RemoveIfValue(_) | Op::CompareAndSet(_) | Op::Delete(_) => {
                                (3, applied())
                            }
                            Op::Put(_) => (17, applied()),
                            Op::Get(_) => (
                                3,
                                invocation_response::Result::Value(
                                    hydracache_client_hc2::wire::ValueResult {
                                        found: peer.get_fault != Some("missing"),
                                        value: peer.get_fault.map_or_else(
                                            || {
                                                let mut payload = vec![0; 128];
                                                payload[..8]
                                                    .copy_from_slice(&75_007_u64.to_be_bytes());
                                                Bytes::from(payload)
                                            },
                                            |_| Bytes::from_static(b"bad"),
                                        ),
                                        ..Default::default()
                                    },
                                ),
                            ),
                            Op::Batch(b) => (3, batch_reply(b.items.len(), peer.batch_fault)),
                            _ => panic!("unexpected operation"),
                        };
                        let error = match op {
                            Op::Put(_) => peer.put_error,
                            Op::Get(_) if peer.get_fault == Some("refused") =>
                                Some(hydracache_client_hc2::wire::StableErrorCode::StableErrorDeadlineExceeded),
                            _ => None,
                        };
                        peer.log.lock().unwrap().push((peer.member, op));
                        tokio::time::advance(Duration::from_millis(ms)).await;
                        let mut response = success(reply);
                        if let Some(error) = error {
                            response.meta.as_mut().unwrap().error = error.into();
                            response.result = None;
                        }
                        server_envelope::Message::Invocation(response)
                    }
                    _ => panic!("unexpected frame"),
                };
                send.send(Ok(ServerEnvelope {
                    generation: frame.generation,
                    connection_generation: frame.connection_generation,
                    correlation_id: frame.correlation_id,
                    message: Some(message),
                }))
                .await
                .unwrap();
            }
        });
        Ok(AdapterConnection::new(
            outbound,
            inbound,
            Arc::new(self.clone()),
        ))
    }
}

async fn workload() -> Workload {
    workload_with_peer(&Peer::default()).await
}

#[tokio::test(start_paused = true)]
#[ignore = "explicit H3.4 synthetic evidence export"]
async fn h34_export_four_families_for_independent_replay() {
    let dir = PathBuf::from(
        std::env::var_os("HYDRACACHE_OD7_H34_EXPORT_DIR").expect("absolute evidence directory"),
    );
    assert!(dir.is_absolute() && dir.is_dir());
    evidence::write_identity(&dir);
    let identity: serde_json::Value =
        serde_json::from_slice(&std::fs::read(dir.join("h34-identity.json")).unwrap()).unwrap();
    save_sidecar(
        dir.join("h34-registration.json"),
        &serde_json::json!({
            "schema_version": 1, "run_id": identity["run_id"],
            "source_commit": "885302834d581280b0369402110bcd20e64b230f",
            "evidence_class": "synthetic", "seed": 75_007, "samples": 10_000, "emulated_rtt_us": null,
        }),
    );
    let placement = schedule::model([96, 85, 90]);
    let mut clients = Vec::new();
    for member in 0..3 {
        clients.push(
            Hc2Client::connect(
                &Peer::default(),
                ClientConfig::new(format!("h34-{member}"), "tenant"),
            )
            .await
            .unwrap(),
        );
    }
    let mut cells = Vec::new();
    for family in FAMILIES {
        let count = if family == "read" { 10_000 } else { 272 };
        let plan = schedule::CellPlan::build(
            &placement,
            (family, "owner", 128),
            "inflight_1",
            75_007,
            count,
        )
        .unwrap();
        let name = format!("h32-{family}-owner-128-inflight_1");
        save_sidecar(dir.join(format!("{name}-plan.json")), &plan);
        save_sidecar(dir.join(format!("{name}-plan-sha256.json")), &plan.digest());
        let preload = planned::preload(&plan, &clients).await.unwrap();
        save_sidecar(
            dir.join(format!("{name}-admission.json")),
            &serde_json::json!({
                "plan_sha256": plan.digest(), "preload_operations": preload, "placement": placement,
            }),
        );
        let result = if family == "bulk_group" {
            run_phase(count, Mode::Closed, 1, |mut row, start| {
                let slot = &plan.slots[row.id as usize];
                let owner = slot.owner;
                let endpoint = slot.endpoint;
                let partitions: Vec<_> = slot.partitions.iter().flat_map(|&p| [p, p]).collect();
                async move {
                    use hydracache_client_hc2::{
                        AppliedVersion, BatchItemOutcome, BatchItemReceipt, BatchItemResult,
                        BatchItemState,
                    };
                    row.owner_slot = Some(owner);
                    row.endpoint_slot = Some(endpoint);
                    row.worker_start_ns = Some(ns(start.elapsed()));
                    row.key_ready_ns = Some(ns(start.elapsed()));
                    row.primary.start_ns = Some(ns(start.elapsed()));
                    tokio::time::advance(Duration::from_millis(3)).await;
                    row.primary.reply_ns = Some(ns(start.elapsed()));
                    let items: Vec<_> = partitions
                        .iter()
                        .enumerate()
                        .map(|(i, &p)| {
                            let id = i as u32 + 1;
                            BatchItemOutcome {
                                item_id: id,
                                topology_epoch: 3,
                                result: Ok(BatchItemResult {
                                    item_id: id,
                                    value: None,
                                    mutation: Some(hydracache_client_hc2::MutationResult {
                                        applied: true,
                                    }),
                                }),
                                receipt: Some(BatchItemReceipt {
                                    partition_id: p as u32,
                                    state: BatchItemState::Confirmed,
                                    applied: Some(AppliedVersion {
                                        epoch: 3,
                                        version: 2 * row.id + (i % 2) as u64 + 1,
                                    }),
                                }),
                            }
                        })
                        .collect();
                    row.batch_items = Some(planned::inspect_batch(&partitions, 3, &items));
                    row.key_return_ns = row.primary.reply_ns;
                    row.done_ns = row.primary.reply_ns;
                    row
                }
            })
            .await
        } else {
            planned::execute(&plan, &clients, Mode::Closed, 1).await
        };
        let samples = result
            .samples()
            .unwrap_or_else(|| panic!("{name}: {}", result.error()));
        cells.push(cell(
            family,
            "owner",
            128,
            "inflight_1",
            &samples,
            Saturation {
                ops_per_sec: 100.0,
                concurrency: 1,
            },
            None,
        ));
        evidence::save_bound_phase(&dir, &name, &plan, Mode::Closed, 1, &result);
        save_sidecar(dir.join(format!("{name}-placement-after.json")), &placement);
    }
    save_sidecar(
        dir.join("run.json"),
        &serde_json::json!({
            "run_version": 1, "fixture_profile": "fixture_v2", "failure": null,
            "emulated_rtt_us": null, "rtt": null, "cells": cells,
        }),
    );
    save_sidecar(
        dir.join("h34-synthetic-verdict.json"),
        &serde_json::json!({"passed": true, "families": 4}),
    );
}

async fn workload_with_peer(peer: &Peer) -> Workload {
    let client = Hc2Client::connect(peer, ClientConfig::new("clock", "tenant"))
        .await
        .unwrap();
    let payload = Bytes::from(vec![0; 128]);
    Workload {
        family: "conditional",
        targets: Arc::new(vec![Target {
            client,
            point: vec![Bytes::from_static(b"k")],
            bulk: vec![],
        }]),
        pool: Arc::new(Mutex::new(VecDeque::from([PoolEntry {
            owner: 0,
            key: Bytes::from_static(b"k"),
            value: Some(payload.clone()),
        }]))),
        payload,
    }
}

#[tokio::test(start_paused = true)]
async fn h3_1_same_reply_boundary_in_closed_and_paced() {
    let peer = Peer::default();
    let w = workload_with_peer(&peer).await;
    let closed = w.phase(4, Mode::Closed, 1).await;
    assert_eq!(peer.log.lock().unwrap().len(), 5);
    peer.log.lock().unwrap().clear();
    let paced = w.phase(4, Mode::Paced { rate: 10.0 }, 1).await;
    assert_eq!(peer.log.lock().unwrap().len(), 5);
    assert_eq!(closed.elapsed_ns, 29_000_000);
    assert_eq!(closed.samples().unwrap(), [3_000_000; 4]);
    assert_eq!(
        paced.samples(),
        closed.samples(),
        "restore must not move the measured reply"
    );
    for phase in [&closed, &paced] {
        let occupancy: Vec<_> = phase
            .attempts
            .iter()
            .map(|row| row.done_ns.unwrap() - row.scheduled_ns)
            .collect();
        assert_eq!(occupancy, [3_000_000, 3_000_000, 3_000_000, 20_000_000]);
        let restore = phase.attempts[3].restore.as_ref().unwrap();
        assert_eq!(
            restore.reply_ns.unwrap() - restore.start_ns.unwrap(),
            17_000_000
        );
    }
    let next = w.phase(5, Mode::Closed, 1).await;
    assert_eq!(next.attempts[4].scheduled_ns, 29_000_000);
    println!(
        "H3.1 response_ns={:?} closed_duration_ns={}",
        closed.samples().unwrap(),
        closed.elapsed_ns
    );
    export_h31("h31-closed.json", &closed);
    export_h31("h31-paced.json", &paced);
}

fn export_h31(name: &str, phase: &Phase) {
    if let Some(mut out) = export(name) {
        serde_json::to_writer(&mut out, phase).unwrap();
        out.flush().unwrap();
    }
}

#[tokio::test(start_paused = true)]
async fn h3_1_pool_wait_is_charged_and_exhaustion_stops_without_an_rpc() {
    let peer = Peer::default();
    let w = workload_with_peer(&peer).await;
    let lock = w.pool.clone().lock_owned().await;
    let start = Instant::now();
    let operation = w.operation(Attempt::released(0, 0, 0), start);
    tokio::pin!(operation);
    assert!(futures_util::poll!(&mut operation).is_pending());
    tokio::time::advance(Duration::from_millis(11)).await;
    drop(lock);
    let row = operation.await;
    assert_eq!(row.primary.start_ns, Some(11_000_000));
    assert_eq!(row.sample(), Some(14_000_000));
    w.pool.lock().await.clear();
    let phase = w.phase(3, Mode::Closed, 1).await;
    assert_eq!(phase.first_failure_id, Some(0));
    assert_eq!(phase.attempts.len(), 1);
    assert!(matches!(
        phase.attempts[0].issue,
        Some(Issue::PoolExhausted)
    ));
    assert!(phase.attempts[0].primary.start_ns.is_none());
    assert_eq!(peer.log.lock().unwrap().len(), 1);
}

#[tokio::test(start_paused = true)]
async fn h3_1_key_return_is_charged_only_to_settlement() {
    let w = workload().await;
    let started = Instant::now();
    let mut op = Box::pin(w.operation(Attempt::released(0, 0, 0), started));
    assert!(futures_util::poll!(&mut op).is_pending());
    let pool = w.pool.clone().lock_owned().await;
    assert!(pool.is_empty());
    tokio::select! {
        result = &mut op => panic!("gave back a key while pool locked: {result:?}"),
        () = tokio::time::sleep_until(started + Duration::from_millis(16)) => {}
    }
    assert!(futures_util::poll!(&mut op).is_pending());
    drop(pool);
    let row = op.await;
    assert_eq!(row.sample(), Some(3_000_000));
    assert_eq!(row.key_return_ns, Some(16_000_000));
    assert_eq!(row.done_ns, Some(16_000_000));
    assert_eq!(w.pool.lock().await.len(), 1);
}

#[tokio::test(start_paused = true)]
async fn h3_1_failed_restore_preserves_reply_quarantines_key_and_saves_partial() {
    use hydracache_client_hc2::wire::StableErrorCode;
    let peer = Peer {
        put_error: Some(StableErrorCode::StableErrorUnavailable),
        ..Default::default()
    };
    let w = workload_with_peer(&peer).await;
    let phase = w.phase(8, Mode::Paced { rate: 10.0 }, 1).await;
    assert_eq!(phase.attempts.len(), 4);
    assert_eq!(phase.first_failure_id, Some(3));
    assert!(phase.samples().is_none());
    assert!(w.pool.lock().await.is_empty());
    let row = &phase.attempts[3];
    assert!(row.primary.issue.is_none());
    assert_eq!(row.primary.reply_ns.unwrap() - row.scheduled_ns, 3_000_000);
    assert!(row.key_return_ns.is_none());
    assert!(matches!(
        row.restore.as_ref().unwrap().issue,
        Some(Issue::Sdk {
            peer_refused: true,
            mutation_outcome_unproven: true,
            ..
        })
    ));
    assert_eq!(peer.log.lock().unwrap().len(), 5);
    export_h31("h31-restore-failure.json", &phase);
}

#[tokio::test(start_paused = true)]
async fn h3_1_read_distinguishes_wrong_value_miss_and_refusal() {
    for fault in ["missing", "wrong", "refused"] {
        let mut w = workload_with_peer(&Peer {
            get_fault: Some(fault),
            ..Default::default()
        })
        .await;
        w.family = "read";
        let phase = w.phase(3, Mode::Closed, 1).await;
        assert_eq!(phase.attempts.len(), 1);
        let row = &phase.attempts[0];
        assert!(row.primary.reply_ns.is_some());
        assert!(row.sample().is_none());
        let issue = row.failure().unwrap();
        match fault {
            "missing" => assert!(matches!(issue, Issue::MissingValue)),
            "wrong" => assert!(matches!(issue, Issue::WrongValue)),
            _ => {
                assert!(issue.read_refusal());
                assert!(matches!(issue, Issue::Sdk { code, .. } if code == "DeadlineExceeded"));
            }
        }
    }
}

#[tokio::test(start_paused = true)]
async fn h3_1_saturation_stops_on_a_failed_first_level_and_keeps_its_rows() {
    let mut w = workload_with_peer(&Peer {
        get_fault: Some("refused"),
        ..Default::default()
    })
    .await;
    w.family = "read";
    let mut observed = vec![];
    let error = w
        .saturation(4, |level, phase| {
            observed.push((
                level,
                phase.planned,
                phase.attempts.len(),
                phase.first_failure_id,
            ));
        })
        .await
        .err()
        .unwrap();
    assert_eq!(observed, [(1, 8, 1, Some(0))]);
    assert!(error.contains("DeadlineExceeded"));
}

#[tokio::test(start_paused = true)]
async fn h3_1_background_failure_survives_stop_and_drain() {
    use hydracache_client_hc2::wire::StableErrorCode;
    let peer = Peer {
        put_error: Some(StableErrorCode::StableErrorUnavailable),
        ..Default::default()
    };
    let mut w = workload_with_peer(&peer).await;
    w.family = "write";
    w.pool.lock().await.front_mut().unwrap().value = None;
    let background = w.paced_until_stopped(10.0);
    tokio::time::sleep(Duration::from_millis(50)).await;
    let error = background.stop().await.unwrap_err();
    assert!(error.contains("background slot 0"));
    assert!(error.contains("Unavailable"));
    assert_eq!(peer.log.lock().unwrap().len(), 1);
    assert!(w.pool.lock().await.is_empty());
}

#[tokio::test(start_paused = true)]
async fn h3_1_failed_preload_records_id_and_keeps_good_cells() {
    use hydracache_client_hc2::wire::StableErrorCode;
    let dir = tempfile::tempdir().unwrap();
    let env = Od7Env {
        run_dir: dir.path().to_owned(),
        emulated_rtt_us: None,
        netem_hook: None,
        samples: 1,
        seed: 75_007,
    };
    let w = workload_with_peer(&Peer {
        put_error: Some(StableErrorCode::StableErrorUnavailable),
        ..Default::default()
    })
    .await;
    let client = w.targets[0].client.clone();
    let task_dir = dir.path().to_owned();
    let task = tokio::spawn(async move {
        let clients = [client];
        let keys = [OwnedKeys {
            point: vec![Bytes::from_static(b"k")],
            bulk: vec![],
        }];
        let cluster = Od7Cluster {
            clients: &clients,
            cluster_addresses: &[],
            ca_pem: &[],
            node_key_id: "",
            node_token: "",
            keys: &keys,
        };
        let good = cell(
            "read",
            "owner",
            128,
            "inflight_1",
            &[3_000_000],
            Saturation {
                ops_per_sec: 1.0,
                concurrency: 1,
            },
            None,
        );
        init_workload(&env, &cluster, &[200_000], &[good], ("write", "owner", 128)).await;
    });
    assert!(task.await.unwrap_err().is_panic());
    let read = |file| -> serde_json::Value {
        serde_json::from_slice(&std::fs::read(task_dir.join(file)).unwrap()).unwrap()
    };
    let partial = read("run.json");
    assert_eq!(partial["cells"][0]["member_p99_us"], 3000.0);
    assert_eq!(partial["failure"]["phase"], "preload");
    let row = read("h31-preload-failure.json");
    assert_eq!(row["id"], 0);
    assert_eq!(row["owner_slot"], 0);
    assert_eq!(row["issue"]["code"], "Unavailable");
}

#[tokio::test(start_paused = true)]
async fn h3_batch_correspondence_and_absent_receipts_are_distinct() {
    for fault in [
        None,
        Some("absent"),
        Some("missing"),
        Some("short"),
        Some("reordered"),
    ] {
        let peer = Peer {
            batch_fault: fault,
            ..Peer::default()
        };
        let client = Hc2Client::connect(&peer, ClientConfig::new("batch", "tenant"))
            .await
            .unwrap();
        let mut w = workload().await;
        w.family = "bulk_group";
        w.targets = Arc::new(vec![Target {
            client,
            point: vec![],
            bulk: vec![(0u8..16).map(|id| Bytes::from(vec![id])).collect()],
        }]);
        let result = w
            .operation(Attempt::released(0, 0, 0), Instant::now())
            .await;
        match fault {
            None | Some("absent") => assert!(result.sample().is_some()),
            _ => {
                let Some(Issue::Sdk {
                    code,
                    detail: actual_detail,
                    ..
                }) = result.failure()
                else {
                    panic!("expected SDK protocol error: {result:?}");
                };
                assert_eq!(code, "Internal");
                let detail = match fault {
                    Some("missing") => "peer returned the wrong batch result count",
                    Some("short") => "peer returned the wrong batch receipt count",
                    _ => "peer returned an out-of-order batch receipt",
                };
                assert_eq!(*actual_detail, detail);
            }
        }
        assert_eq!(peer.log.lock().unwrap().len(), 1);
    }
}

fn operation_keys(operation: &invocation_request::Operation) -> Vec<&Bytes> {
    use hydracache_client_hc2::wire::batch_item;
    use invocation_request::Operation as Op;
    match operation {
        Op::Get(x) => vec![&x.key],
        Op::Put(x) => vec![&x.key],
        Op::Delete(x) => vec![&x.key],
        Op::CompareAndSet(x) => vec![&x.key],
        Op::RemoveIfValue(x) => vec![&x.key],
        Op::Batch(x) => x
            .items
            .iter()
            .enumerate()
            .map(|(i, item)| {
                assert_eq!(item.item_id as usize, i + 1);
                let Some(batch_item::Operation::Put(put)) = &item.operation else {
                    panic!("unexpected batch operation");
                };
                &put.key
            })
            .collect(),
        _ => panic!("unexpected operation"),
    }
}

#[tokio::test(start_paused = true)]
async fn h3_seeded_schedule_is_replayable_for_every_family_and_route() {
    use invocation_request::Operation as Op;
    let mut schedule = export("schedule.jsonl");
    let names = ["alpha".to_owned(), "beta".to_owned(), "gamma".to_owned()];
    let keys = crate::od7_keys_for_members(&names, 75_007);
    let scope = crate::fixture_imap_scope();
    let partition = |key: &Bytes| scope.locate(key.to_vec()).unwrap().0.value();
    let by_partition: BTreeMap<_, _> = keys
        .iter()
        .enumerate()
        .flat_map(|(i, k)| {
            k.point
                .iter()
                .map(|key| (partition(key), i))
                .collect::<Vec<_>>()
        })
        .collect();
    assert_eq!(by_partition.len(), 271);
    let peer = Peer::default();
    let mut clients = Vec::new();
    for member in 0..3 {
        clients.push(
            Hc2Client::connect(
                &Peer {
                    member,
                    ..peer.clone()
                },
                ClientConfig::new(format!("member-{member}"), "tenant"),
            )
            .await
            .unwrap(),
        );
    }
    let cluster = Od7Cluster {
        clients: &clients,
        cluster_addresses: &[],
        ca_pem: &[],
        node_key_id: "",
        node_token: "",
        keys: &keys,
    };
    for family in FAMILIES {
        for endpoint in ENDPOINTS {
            let w = Workload::new(family, endpoint, 128, &cluster, 75_007)
                .await
                .unwrap();
            peer.log.lock().unwrap().clear();
            let mut visits = [0u32; 271];
            let mut owners = [0; 3];
            let mut extra = 0;
            for sequence in 0..10_000 {
                let start = Instant::now();
                assert!(w
                    .operation(Attempt::released(sequence, 0, 0), start)
                    .await
                    .sample()
                    .is_some());
                let mut log = peer.log.lock().unwrap();
                let restore = family == "conditional" && sequence % 4 == 3;
                assert_eq!(log.len(), if restore { 2 } else { 1 });
                let (client, op) = &log[0];
                let issued = operation_keys(op);
                let owner = by_partition[&partition(issued[0])];
                owners[owner] += 1;
                let expected = if endpoint == "owner" {
                    owner
                } else {
                    (owner + 1) % 3
                };
                assert_eq!(*client, expected);
                if restore {
                    assert!(matches!(op, Op::RemoveIfValue(_)));
                    assert!(matches!(log[1].1, Op::Put(_)));
                    assert_eq!(log[1].0, expected);
                    assert_eq!(operation_keys(&log[1].1), issued);
                    extra += 1;
                }
                if family == "bulk_group" {
                    let (i, round) = owner_round(sequence, 3);
                    let planned = &keys[i].bulk[round as usize % 8];
                    assert_eq!(issued, planned.iter().collect::<Vec<_>>());
                }
                if let Some(out) = schedule.as_mut() {
                    let row = serde_json::json!({
                        "family": family, "route": endpoint, "id": sequence,
                        "owner": owner, "client": client, "restore": restore,
                        "keys": issued.iter().map(|k| std::str::from_utf8(k).unwrap()).collect::<Vec<_>>(),
                        "partitions": issued.iter().map(|k| partition(k)).collect::<Vec<_>>(),
                    });
                    writeln!(out, "{row}").unwrap();
                }
                for key in issued {
                    let p = partition(key);
                    assert_eq!(by_partition[&p], owner);
                    visits[p as usize] += 1;
                }
                log.clear();
            }
            let coverage = visits.iter().filter(|n| **n != 0).count();
            let min = visits.iter().min().unwrap();
            let max = visits.iter().max().unwrap();
            println!("H3 {family}/{endpoint}: owners={owners:?} partitions={coverage} visits={min}..{max} restore={extra}");
            assert_eq!(coverage, if family == "bulk_group" { 192 } else { 271 });
            assert_eq!(extra, if family == "conditional" { 2500 } else { 0 });
            if matches!(family, "write" | "conditional") {
                assert_eq!((*min, *max), (36, 37));
            }
        }
    }
    if let Some(mut out) = schedule {
        out.flush().unwrap();
    }
}

// An independent test oracle for a single synthetic owner GET cell.
// The production aggregate cannot reconstruct these rows after the fact.
#[derive(Clone, Serialize)]
struct AuditRow {
    id: u64,
    owner: usize,
    client: usize,
    scheduled_ns: u64,
    released_ns: u64,
    sdk_ns: u64,
    completed_ns: u64,
    confirmed: bool,
}

fn audit_cell(rows: &[AuditRow], receipt: &CellRecord) -> Result<(), &'static str> {
    if rows.len() != 10_000 || receipt.samples != 10_000 {
        return Err("missing row");
    }
    if receipt.family != "read"
        || receipt.endpoint != "owner"
        || receipt.payload_bytes != 128
        || receipt.load_point != "util_50"
        || receipt.offered_ops_per_sec != Some(100.0)
        || receipt.saturation_ops_per_sec != 200.0
    {
        return Err("cell");
    }
    let mut elapsed = Vec::with_capacity(rows.len());
    for (i, row) in rows.iter().enumerate() {
        if row.id != i as u64 || row.scheduled_ns != i as u64 * 10_000_000 {
            return Err("schedule");
        }
        if row.owner != i % 3 || row.client != row.owner {
            return Err("role");
        }
        if !row.confirmed {
            return Err("refusal");
        }
        if !(row.scheduled_ns <= row.released_ns
            && row.released_ns <= row.sdk_ns
            && row.sdk_ns <= row.completed_ns)
        {
            return Err("clock");
        }
        elapsed.push(row.completed_ns - row.scheduled_ns);
    }
    elapsed.sort_unstable();
    if receipt.member_p99_us != elapsed[9899] as f64 / 1000.0 {
        return Err("rank or unit");
    }
    Ok(())
}

#[tokio::test(start_paused = true)]
async fn h3_paced_id_to_cell_rejects_bad_evidence() {
    // At 100/s a 3 ms SDK call finishes before the next release. Use this
    // controlled slope to compare the scheduler's returned samples by ID.
    let peer = Peer::default();
    let mut clients = Vec::new();
    for member in 0..3 {
        clients.push(
            Hc2Client::connect(
                &Peer {
                    member,
                    ..peer.clone()
                },
                ClientConfig::new(format!("member-{member}"), "tenant"),
            )
            .await
            .unwrap(),
        );
    }
    let keys =
        crate::od7_keys_for_members(&["alpha".into(), "beta".into(), "gamma".into()], 75_007);
    let cluster = Od7Cluster {
        clients: &clients,
        cluster_addresses: &[],
        ca_pem: &[],
        node_key_id: "",
        node_token: "",
        keys: &keys,
    };
    let w = Workload::new("read", "owner", 128, &cluster, 75_007)
        .await
        .unwrap();
    peer.log.lock().unwrap().clear();
    let entries = Arc::new(std::sync::Mutex::new(Vec::new()));
    let start = Instant::now();
    let now = move || start.elapsed().as_nanos() as u64;
    let phase = run_phase(
        10_000,
        Mode::Paced { rate: 100.0 },
        MAX_IN_FLIGHT,
        |row, start| {
            let id = row.id;
            let released_ns = row.released_ns;
            let log = peer.log.clone();
            let entries = entries.clone();
            let w = w.clone();
            async move {
                let sdk_ns = now();
                let result = w.operation(row, start).await;
                let completed_ns = now();
                let mut messages = log.lock().unwrap();
                assert_eq!(messages.len(), 1);
                let (client, op) = messages.pop().unwrap();
                let invocation_request::Operation::Get(get) = op else {
                    panic!("expected GET")
                };
                let owner = id as usize % 3;
                assert_eq!(get.key, pick(&w.targets[owner].point, id / 3));
                entries.lock().unwrap().push(AuditRow {
                    id,
                    owner,
                    client,
                    scheduled_ns: id * 10_000_000,
                    released_ns,
                    sdk_ns,
                    completed_ns,
                    confirmed: result.sample().is_some(),
                });
                result
            }
        },
    )
    .await;
    let latencies = phase.samples().unwrap();
    let mut rows = std::mem::take(&mut *entries.lock().unwrap());
    for (r, latency) in rows.iter().zip(&latencies) {
        assert_eq!(r.completed_ns - r.scheduled_ns, *latency);
    }
    let mut receipt = cell(
        "read",
        "owner",
        128,
        "util_50",
        &latencies,
        Saturation {
            ops_per_sec: 200.0,
            concurrency: 1,
        },
        Some(100.0),
    );
    assert_eq!(audit_cell(&rows, &receipt), Ok(()));
    println!(
        "H3 synthetic paced cell: rows={} p99_us={}",
        rows.len(),
        receipt.member_p99_us
    );
    if let Some(mut out) = export("cell.json") {
        serde_json::to_writer_pretty(&mut out, &receipt).unwrap();
        out.flush().unwrap();
    }
    if let Some(mut out) = export("ledger.jsonl") {
        for row in &rows {
            serde_json::to_writer(&mut out, row).unwrap();
            writeln!(out).unwrap();
        }
        out.flush().unwrap();
    }
    assert_eq!(audit_cell(&rows[1..], &receipt), Err("missing row"));
    let original = rows[1].clone();
    rows[1].client = 0;
    assert_eq!(audit_cell(&rows, &receipt), Err("role"));
    rows[1] = original.clone();
    rows[1].confirmed = false;
    assert_eq!(audit_cell(&rows, &receipt), Err("refusal"));
    rows[1] = original.clone();
    rows[1].id = 0;
    assert_eq!(audit_cell(&rows, &receipt), Err("schedule"));
    rows[1] = original.clone();
    rows[1].sdk_ns = 0;
    assert_eq!(audit_cell(&rows, &receipt), Err("clock"));
    rows[1] = original;
    receipt.member_p99_us *= 1000.0;
    assert_eq!(audit_cell(&rows, &receipt), Err("rank or unit"));
    receipt.endpoint = "non_owner";
    assert_eq!(audit_cell(&rows, &receipt), Err("cell"));
}
