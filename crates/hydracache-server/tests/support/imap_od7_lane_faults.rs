use super::*;
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::oneshot;

#[allow(dead_code)] // The shared injector also implements unrelated fault types.
#[path = "../../../hydracache/tests/support/fault_injector.rs"]
mod fault_injector;

struct Relay {
    cut: oneshot::Sender<fault_injector::FaultInjector>,
    task: JoinHandle<()>,
    client: ClusterNodeId,
    member: ClusterNodeId,
}

impl Relay {
    async fn connect(test: &mut Diagnostic, stages: &[&str]) -> (u64, Hc2Client, Self) {
        let target = test.cluster.spec.addresses[9 + test.owner];
        assert!(target.ip().is_loopback());
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let adapter = GrpcMtlsAdapter::new(
            GrpcMtlsConfig::new(
                format!("https://{address}"),
                "localhost",
                test.credentials.ca.as_bytes(),
                test.credentials.client_cert.as_bytes(),
                test.credentials.client_key.as_bytes(),
            )
            .unwrap(),
        );
        let client = ClusterNodeId::from(format!("fixture-client-{}", test.generation));
        let member = ClusterNodeId::from(test.cluster.spec.names[test.owner].clone());
        let edge = (client.clone(), member.clone());
        let (cut, isolated) = oneshot::channel::<fault_injector::FaultInjector>();
        let task = tokio::spawn(async move {
            let (mut client, peer) = listener.accept().await.unwrap();
            assert!(peer.ip().is_loopback());
            let mut member = TcpStream::connect(target).await.unwrap();
            tokio::select! {
                biased;
                fault = isolated => {
                    if let Ok(fault) = fault {
                        assert!(!fault.can_deliver(&edge.0, &edge.1) && !fault.can_deliver(&edge.1, &edge.0));
                    }
                }
                result = tokio::io::copy_bidirectional(&mut client, &mut member) => {
                    panic!("mTLS transport ended before the fixture cut: {result:?}");
                }
            }
        });
        let (session, connection) = test.connect_with(test.owner, stages, &adapter).await;
        (
            session,
            connection,
            Self {
                cut,
                task,
                client,
                member,
            },
        )
    }

    async fn disconnect(self, test: &Diagnostic, session: u64) {
        let mut fault = fault_injector::FaultInjector::new(75007);
        assert!(fault.can_deliver(&self.client, &self.member));
        assert!(fault.can_deliver(&self.member, &self.client));
        fault.partition(self.client.clone(), self.member.clone(), true);
        assert!(!fault.can_deliver(&self.client, &self.member));
        assert!(!fault.can_deliver(&self.member, &self.client));
        self.cut.send(fault).unwrap();
        finish(self.task).await;
        test.mark(
            "transport_disconnect",
            json!({"session": session, "seed": 75007,
            "from": self.client, "to": self.member, "symmetric": true}),
        );
    }
}

pub(super) async fn wait_exits(test: &mut Diagnostic) {
    let key = test
        .cluster
        .key_for(test.owner, Some(test.backup), "h2/wait-exits/");
    test.write(&key, "wait-seed", b"prior").await;
    let (reader, holding) = test.read(&key, &["h2_read_acquired"]).await;
    test.reached(reader, "h2_read_acquired").await;
    let (cancelled, connection, relay) = Relay::connect(test, &[]).await;
    let waiting = tokio::spawn(tracked_read(
        connection,
        key.clone(),
        test.owner,
        cancelled,
        Arc::clone(&test.events),
    ));
    test.queued(cancelled).await;
    test.mark(
        "get_cancellation_queue",
        json!({"session": cancelled, "holder": reader}),
    );
    relay.disconnect(test, cancelled).await;
    assert!(finish(waiting).await.is_err());
    test.wait("server cancelled only the closed GET stream", || {
        test.seen(test.owner, cancelled, "h2_dispatch_cancelled")
            && test.seen(test.owner, cancelled, "h2_lane_wait_cancelled")
    })
    .await;
    let remaining_ns = test.remaining(test.owner, cancelled, "h2_lane_wait_cancelled");
    assert!(remaining_ns > 0);
    test.spent_between(cancelled, "h2_read_remaining", "h2_lane_wait_cancelled");
    assert!(!test.seen(test.owner, cancelled, "h2_read_lookup"));
    let (watcher, watching) = test.read(&key, &[]).await;
    test.queued(watcher).await;
    assert!(!holding.is_finished() && !watching.is_finished());
    test.release(reader, "h2_read_acquired");
    for read in [holding, watching] {
        assert_eq!(
            finish(read).await.unwrap().as_deref(),
            Some(b"prior".as_slice())
        );
    }
    test.mark(
        "get_cancelled_in_lane",
        json!({"holder": reader, "cancelled": cancelled, "watcher": watcher, "remaining_ns": remaining_ns}),
    );

    let (writer, put) = test
        .put(&key, "wait-deadline", b"next", &["h2_after_ack"])
        .await;
    test.reached(writer, "h2_after_ack").await;
    let (reader, holding) = test.read(&key, &["h2_read_acquired"]).await;
    test.reached(reader, "h2_read_acquired").await;
    test.release(writer, "h2_after_ack");
    test.queued(writer).await;
    test.mark(
        "put_deadline_queue",
        json!({"session": writer, "holder": reader}),
    );
    assert!(test.remaining(test.owner, writer, "h2_proposal_remaining") > 0);
    unavailable(test.settle(writer, put).await);
    let owner = test.traces(test.owner);
    let position = |stage| {
        let marker = format!("\t{stage}\t{:032x}\t{writer}\t{CORRELATION}\t", 0);
        owner.lines().position(|row| row.contains(&marker))
    };
    let (timer, expired) = match (
        position("h2_lane_wait_expired"),
        position("h2_outer_write_expired"),
    ) {
        (Some(row), None) => ("h2_lane_wait_expired", row),
        (None, Some(row)) => ("h2_outer_write_expired", row),
        _ => panic!("queued PUT must attest exactly one timer"),
    };
    assert_eq!(test.remaining(test.owner, writer, timer), 0);
    assert!(
        position("h2_lane_pending").unwrap() < expired
            && expired < position("hc2_dispatch_done").unwrap()
    );
    for rejected in [
        "h2_gate_timeout",
        "h2_dispatch_cancelled",
        "h2_proposal_fenced",
        "h2_proposal_admitted",
        "h2_certificate_found",
    ] {
        assert!(
            position(rejected).is_none(),
            "unexpected outcome {rejected} for expired PUT"
        );
    }
    assert!(!test.seen(test.owner, writer, "h2_proposal_admitted") && !holding.is_finished());
    test.release(reader, "h2_read_acquired");
    assert_eq!(
        finish(holding).await.unwrap_err().code(),
        ErrorCode::DeadlineExceeded
    );
    assert!(!test.seen(test.owner, reader, "h2_read_lookup"));
    test.expect(&key, b"prior").await;
    let confirmed = test.write(&key, "wait-deadline", b"next").await;
    let replay = test.write(&key, "wait-deadline", b"next").await;
    assert!(test.seen(test.owner, confirmed, "h2_certificate_found"));
    assert!(!test.seen(test.owner, replay, "h2_proposal_admitted"));
    test.expect(&key, b"next").await;
    test.recovery_checkpoint(&key, 2, "after_wait_deadline")
        .await;
    test.mark(
        "put_deadline_in_lane",
        json!({"holder": reader, "expired": writer, "confirmed": confirmed, "replay": replay, "timer": timer}),
    );
}

pub(super) async fn backup_crash(test: &mut Diagnostic) {
    let before = agreed(&test.http, &test.cluster).await;
    test.owner = test
        .cluster
        .spec
        .names
        .iter()
        .position(|name| *name == before.node_id)
        .unwrap();
    test.backup = (test.owner + 1) % 3;
    let key = test
        .cluster
        .key_for(test.owner, Some(test.backup), "h2/backup-crash/");
    let seed = test.write(&key, "backup-seed", b"prior").await;
    test.chain(seed).await;
    let prior = test
        .recovery_checkpoint(&key, 1, "before_backup_crash")
        .await;
    let (writer, connection, relay) = Relay::connect(test, &["h2_after_ack"]).await;
    let put = test.spawn_put(writer, connection, &key, "backup-inflight", b"next");
    test.reached(writer, "h2_after_ack").await;
    assert!(test.seen(test.owner, writer, "h2_exact_ack"));
    assert!(!test.seen(test.owner, writer, "h2_proposal_admitted"));
    test.kill(test.backup);
    relay.disconnect(test, writer).await;
    assert!(test.settle(writer, put).await.is_err());
    test.wait("owner discarded the closed stream before proposal", || {
        test.seen(test.owner, writer, "h2_dispatch_cancelled")
            && test.seen(test.owner, writer, "h2_post_ack_cancelled")
    })
    .await;
    let remaining_ns = test.remaining(test.owner, writer, "h2_post_ack_cancelled");
    assert!(remaining_ns > 0);
    test.spent_between(writer, "h2_ack_remaining", "h2_post_ack_cancelled");
    assert!(!test.seen(test.owner, writer, "h2_proposal_admitted"));
    test.restart(test.backup).await;
    assert_eq!(
        test.recovery_checkpoint(&key, 1, "backup_recovered_before_retry")
            .await,
        prior
    );
    test.expect(&key, b"prior").await;
    let restored_epoch = test.epoch;
    assert!(restored_epoch > before.epoch);
    test.epoch = before.epoch;
    let (old, failed) = test.put(&key, "backup-inflight", b"next", &[]).await;
    unavailable(test.settle(old, failed).await);
    assert!(test.seen(test.owner, old, "h2_stale_mutation_unknown"));
    test.epoch = restored_epoch;
    test.write(&key, "backup-current-epoch", b"next").await;
    let replay = test.write(&key, "backup-current-epoch", b"next").await;
    assert!(!test.seen(test.owner, replay, "h2_proposal_admitted"));
    test.expect(&key, b"next").await;
    test.recovery_checkpoint(&key, 2, "backup_recovered_after_retry")
        .await;
    test.mark(
        "backup_crash_reconciled",
        json!({"session": writer, "old_epoch_retry": old,
        "replay": replay, "owner": test.owner, "backup": test.backup, "remaining_ns": remaining_ns}),
    );
}

pub(super) async fn apply_delivery_lag(test: &mut Diagnostic) {
    let authority = agreed(&test.http, &test.cluster).await;
    let leader = test
        .cluster
        .spec
        .names
        .iter()
        .position(|name| *name == authority.node_id)
        .unwrap();
    test.owner = (leader + 1) % 3;
    test.backup = (leader + 2) % 3;
    let key = test
        .cluster
        .key_for(test.owner, Some(test.backup), "h2/apply-delivery-lag/");
    let seed = test.write(&key, "lag-seed", b"prior").await;
    test.chain(seed).await;
    let seed_trace = test.traces(test.owner);
    let seed_apply = seed_trace
        .lines()
        .find(|line| line.contains("\th2_apply_entry\t"))
        .unwrap();
    let (term_and_prefix, index) = seed_apply.rsplit_once('\t').unwrap();
    let term: u64 = term_and_prefix
        .rsplit_once('\t')
        .unwrap()
        .1
        .parse()
        .unwrap();
    let index = index.parse::<u64>().unwrap() + 1;
    assert_eq!(term, authority.term);
    let leader_manifest: Value =
        serde_json::from_slice(&fs::read(test.control(leader, "member.json")).unwrap()).unwrap();
    let leader_id = leader_manifest["raft_node"].as_u64().unwrap();
    let (writer, put) = test
        .put(&key, "lag-inflight", b"next", &["h2_after_ack"])
        .await;
    test.reached(writer, "h2_after_ack").await;
    let owner = test.traces(test.owner);
    let tag = format!("\th2_exact_ack\t{:032x}\t{writer}\t{CORRELATION}\t", 0);
    let prefix = owner
        .lines()
        .find_map(|line| line.split_once(&tag).map(|(_, prefix)| prefix))
        .unwrap();
    let exact = format!("\th2_apply_entry\t{:032x}\t{prefix}\t{term}\t{index}", 0);
    let gate = test.control(test.owner, "commit-delivery.arm");
    let temp = gate.with_extension("tmp");
    fs::write(
        &temp,
        serde_json::to_vec(&(leader_id, term, index)).unwrap(),
    )
    .unwrap();
    fs::rename(temp, &gate).unwrap();
    test.release(writer, "h2_after_ack");
    test.wait(
        "quorum applied the certified prefix and owner commit delivery is held",
        || {
            [leader, test.backup]
                .into_iter()
                .all(|node| test.traces(node).lines().any(|line| line.ends_with(&exact)))
                && test.traces(test.owner).lines().any(|line| {
                    line.contains("\th2_commit_delivery_held\t") && line.ends_with("\ttrue")
                })
        },
    )
    .await;
    assert!(!test.traces(test.owner).contains(&exact));
    test.mark(
        "commit_delivery_reached",
        json!({"session": writer, "owner": test.owner, "term": term, "index": index}),
    );
    let (reader, get) = test.read(&key, &[]).await;
    let code = finish(get).await.unwrap_err().code();
    assert!(matches!(
        code,
        ErrorCode::Unavailable | ErrorCode::DeadlineExceeded
    ));
    assert!(test.seen(test.owner, reader, "hc2_dispatch"));
    assert!(!test.seen(test.owner, reader, "h2_read_lookup"));
    assert!(!test.traces(test.owner).contains(&exact));
    test.mark("get_refused_on_lagging_owner", json!({"writer": writer, "reader": reader, "prefix": prefix,
        "term": term, "index": index, "quorum": [leader, test.backup], "owner": test.owner, "error": format!("{code:?}")}));
    fs::remove_file(gate).unwrap();
    assert!(test.settle(writer, put).await.unwrap());
    assert_eq!(
        test.traces(test.owner)
            .lines()
            .filter(|line| line.ends_with(&exact))
            .count(),
        1
    );
    assert!(!test
        .traces(test.owner)
        .contains("\th2_commit_delivery_timeout\t"));
    let replay = test.write(&key, "lag-inflight", b"next").await;
    assert!(!test.seen(test.owner, replay, "h2_proposal_admitted"));
    test.expect(&key, b"next").await;
    test.recovery_checkpoint(&key, 2, "after_apply_delivery_resumed")
        .await;
}

pub(super) async fn busy_lane_policy(test: &mut Diagnostic) {
    use hydracache_server::{
        HYDRACACHE_MANAGEMENT_READ_HEADER, MANAGEMENT_IMAP_REPLICA_DIGEST_PATH,
    };

    let key = test
        .cluster
        .key_for(test.owner, Some(test.backup), "h2/policy/");
    test.write(&key, "policy-seed", b"prior").await;
    test.checkpoint(&key, 1).await;
    let (reader, holding) = test.read(&key, &["h2_read_acquired"]).await;
    test.reached(reader, "h2_read_acquired").await;
    let (put_id, put) = test.put(&key, "policy-put", b"blocked", &[]).await;
    let (delete_id, delete) = policy_call(test, &key, "delete").await;
    let (cas_id, cas) = policy_call(test, &key, "cas").await;
    assert_eq!(
        test.settle(put_id, put).await.unwrap_err().code(),
        ErrorCode::Unavailable
    );
    assert_eq!(
        finish(delete).await.unwrap_err().code(),
        ErrorCode::Unavailable
    );
    assert_eq!(
        finish(cas).await.unwrap_err().code(),
        ErrorCode::Unavailable
    );
    for session in [put_id, delete_id, cas_id] {
        assert!(test.seen(test.owner, session, "hc2_dispatch_done"));
        assert!(!test.seen(test.owner, session, "h2_lane_pending"));
        assert!(!test.seen(test.owner, session, "h2_owner_pending"));
    }
    let admin = test.cluster.spec.addresses[6 + test.owner];
    let (p, epoch) = (partition(&key), test.epoch);
    test.mark(
        "audit_start",
        json!({"node": test.owner, "partition": p, "epoch": epoch, "version": 1}),
    );
    let audit = test.http.get(format!("http://{admin}{MANAGEMENT_IMAP_REPLICA_DIGEST_PATH}?partition={p}&epoch={epoch}&version=1"))
        .header(HYDRACACHE_CLIENT_ID_HEADER, "h2-digest").header(HYDRACACHE_TENANT_HEADER, "system")
        .header(HYDRACACHE_MANAGEMENT_READ_HEADER, "true").send().await.unwrap();
    test.mark("audit_result", json!({"node": test.owner, "partition": p, "epoch": epoch, "version": 1, "status": audit.status().as_u16()}));
    assert_eq!(audit.status(), reqwest::StatusCode::SERVICE_UNAVAILABLE);
    assert!(!holding.is_finished());
    test.release(reader, "h2_read_acquired");
    assert_eq!(
        finish(holding).await.unwrap().as_deref(),
        Some(b"prior".as_slice())
    );
    test.expect(&key, b"prior").await;
    test.recovery_checkpoint(&key, 1, "after_policy_refusals")
        .await;
    test.mark(
        "busy_lane_policy",
        json!({"holder": reader, "put": put_id, "delete": delete_id, "cas": cas_id,
        "audit_status": audit.status().as_u16()}),
    );
}

async fn policy_call(
    test: &mut Diagnostic,
    key: &Bytes,
    method: &'static str,
) -> (u64, JoinHandle<PutResult>) {
    let (session, client) = test.connect(test.owner, &[]).await;
    let events = Arc::clone(&test.events);
    let node = test.owner;
    let key = key.clone();
    let task = tokio::spawn(async move {
        let fields = json!({"method": method, "session": session, "correlation": CORRELATION,
            "node": node, "key": sha256_hex(&key), "partition": partition(&key)});
        let mut start = fields.clone();
        start["event"] = json!("policy_start");
        emit(&events, start);
        let result = if method == "delete" {
            client.delete(key, None).await
        } else {
            client
                .compare_and_set(
                    key,
                    Bytes::from_static(b"prior"),
                    Bytes::from_static(b"blocked"),
                    None,
                    None,
                )
                .await
        }
        .map(|result| result.applied);
        let mut end = fields;
        end["event"] = json!("policy_result");
        end["success"] = json!(result.as_ref().is_ok_and(|applied| *applied));
        end["error"] = json!(result
            .as_ref()
            .err()
            .map(|error| format!("{:?}", error.code())));
        end["retry"] = json!(result
            .as_ref()
            .err()
            .map(|error| format!("{:?}", error.retry_advice())));
        emit(&events, end);
        result
    });
    (session, task)
}
