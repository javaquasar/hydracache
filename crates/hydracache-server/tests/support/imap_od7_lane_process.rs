use super::*;
use futures_util::FutureExt;
use imap_hc2_campaign::owner_checkpoint;
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::fs;
use std::panic::AssertUnwindSafe;
use std::sync::{Arc, Mutex as LedgerMutex};
use tokio::task::JoinHandle;
use tokio::time::{sleep, timeout};

#[path = "imap_od7_lane_faults.rs"]
mod faults;
#[path = "imap_od7_lane_recovery.rs"]
mod recovery;

const CORRELATION: u64 = 2;
const GUARD: Duration = Duration::from_secs(8);
type Ledger = Arc<LedgerMutex<Vec<Value>>>;
type ReadResult = Result<Option<Bytes>, hydracache_client_hc2::ClientError>;
type PutResult = Result<bool, hydracache_client_hc2::ClientError>;

#[derive(Clone, Copy, Debug)]
struct DeadlineSample {
    remaining: u64,
    mono: u64,
}

impl DeadlineSample {
    fn read(remaining: &str, mono: &str) -> Self {
        Self {
            remaining: remaining.parse().unwrap(),
            mono: mono.parse().unwrap(),
        }
    }

    fn limit(self) -> u64 {
        self.mono
            .checked_add(self.remaining)
            .expect("representable deadline")
    }
}

// One file belongs to one daemon incarnation. Invocation ids and the
// monotonic origin must never be compared across processes or restarts.
pub(super) fn verify_deadline_trace(trace: &str) {
    let mut anchors = BTreeMap::new();
    for row in trace.lines() {
        let fields: Vec<_> = row.split('\t').collect();
        let Some(&stage) = fields.get(1) else {
            continue;
        };
        let (remaining, mono) = match stage {
            "h2_extension_journal_prefix_refused" => (10, 14),
            "h2_get_effective_deadline"
            | "h2_write_effective_deadline"
            | "h2_read_proof_remaining"
            | "h2_read_remaining"
            | "h2_read_lane_remaining"
            | "h2_read_lookup"
            | "h2_read_fenced"
            | "h2_get_deadline_expired"
            | "h2_read_index_expired"
            | "h2_prepare_fenced"
            | "h2_ack_remaining"
            | "h2_post_ack_cancelled"
            | "h2_proposal_remaining"
            | "h2_proposal_lane_remaining"
            | "h2_proposal_fenced"
            | "h2_outer_write_expired"
            | "h2_lane_wait_expired"
            | "h2_lane_wait_cancelled" => (5, 6),
            _ => continue,
        };
        let identity = (fields[3], fields[4]);
        let sample = DeadlineSample::read(fields[remaining], fields[mono]);
        let cap = match stage {
            "h2_get_effective_deadline" => Some(500_000_000),
            "h2_write_effective_deadline" => Some(2_000_000_000),
            _ => None,
        };
        if let Some(cap) = cap {
            assert!(
                (1..=cap).contains(&sample.remaining),
                "non-live or excessive entry deadline: {row}"
            );
            assert!(
                anchors
                    .insert(identity, (sample.limit(), sample.mono))
                    .is_none(),
                "duplicate deadline anchor: {row}"
            );
            continue;
        }
        let (limit, previous) = anchors
            .get_mut(&identity)
            .unwrap_or_else(|| panic!("missing effective deadline: {row}"));
        assert!(
            sample.mono >= *previous,
            "monotonic samples moved backwards: {row}"
        );
        if sample.remaining == 0 {
            assert!(sample.mono >= *limit, "deadline expired early: {row}");
        } else {
            assert_eq!(sample.limit(), *limit, "effective deadline changed: {row}");
        }
        *previous = sample.mono;
    }
}

#[test]
fn deadline_trace_rejects_refunds_and_early_expiry() {
    let trace = concat!(
        "1\th2_get_effective_deadline\t0\t100\t2\t400\t100\n",
        "2\th2_read_remaining\t0\t100\t2\t350\t150\n",
    );
    verify_deadline_trace(&format!(
        "{trace}3\th2_get_deadline_expired\t0\t100\t2\t0\t500\n"
    ));
    for bad in [
        "3\th2_read_lane_remaining\t0\t100\t2\t51\t450\n",
        "3\th2_read_lane_remaining\t0\t100\t2\t351\t149\n",
        "3\th2_get_deadline_expired\t0\t100\t2\t0\t499\n",
    ] {
        assert!(
            std::panic::catch_unwind(|| verify_deadline_trace(&format!("{trace}{bad}"))).is_err()
        );
    }
}

struct Diagnostic {
    cluster: MemberCluster,
    credentials: TestPki,
    http: reqwest::Client,
    owner: usize,
    backup: usize,
    epoch: u64,
    generation: u64,
    events: Ledger,
    attempts: BTreeMap<String, u64>,
    checkpoints: BTreeMap<u32, (hydracache::PartitionValuePrefix, [usize; 2])>,
}

fn partition(key: &Bytes) -> u32 {
    fixture_imap_scope().locate(key.to_vec()).unwrap().0.value()
}

async fn agreed(http: &reqwest::Client, cluster: &MemberCluster) -> imap_od7_read_refusal::Leader {
    timeout(GUARD, async {
        loop {
            let views = imap_od7_read_refusal::leaders(http, cluster).await;
            if let Some(view) = imap_od7_read_refusal::agreed_leader(&views) {
                return view.clone();
            }
            sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("three nodes agreed on authority")
}

impl Diagnostic {
    async fn start(root: &Path) -> Self {
        let credentials = pki();
        let cluster = MemberCluster::start_fixture(
            "od7-lane",
            &credentials,
            MemberOptions {
                lane_matrix: true,
                artifact_root: Some(root.to_owned()),
                ..Default::default()
            },
        )
        .await;
        let http = w10h_http();
        let authority = agreed(&http, &cluster).await;
        let pids: Vec<_> = cluster.daemons.iter().map(|daemon| daemon.0.id()).collect();
        assert_eq!(
            pids.iter()
                .copied()
                .collect::<std::collections::BTreeSet<_>>()
                .len(),
            3
        );
        let members: Vec<_> = cluster
            .spec
            .names
            .iter()
            .zip(&pids)
            .enumerate()
            .map(|(slot, (name, pid))| json!({"slot": slot, "node_id": name, "pid": pid}))
            .collect();
        Self {
            cluster,
            credentials,
            http,
            owner: 0,
            backup: 1,
            epoch: authority.epoch,
            generation: 100,
            events: Arc::new(LedgerMutex::new(vec![
                json!({"event": "cluster", "pids": pids, "authority": authority, "members": members}),
            ])),
            attempts: BTreeMap::new(),
            checkpoints: BTreeMap::new(),
        }
    }

    fn control(&self, node: usize, file: &str) -> PathBuf {
        self.cluster
            .spec
            .root
            .join(format!("controls-{node}/{file}"))
    }

    async fn voters(&mut self) {
        let mut rows = Vec::new();
        let mut members = Vec::new();
        for node in 0..3 {
            let path = self.control(node, "voters.json");
            self.wait("voter manifest", || path.is_file()).await;
            let voters: Vec<u64> = serde_json::from_slice(&fs::read(path).unwrap()).unwrap();
            assert_eq!(voters.len(), 3);
            rows.push(voters);
            let path = self.control(node, "member.json");
            self.wait("Raft member manifest", || path.is_file()).await;
            let mut member: Value = serde_json::from_slice(&fs::read(path).unwrap()).unwrap();
            assert_eq!(member["node_id"], self.cluster.spec.names[node]);
            member["slot"] = json!(node);
            members.push(member);
        }
        assert!(rows.windows(2).all(|p| p[0] == p[1]));
        let mut ids: Vec<_> = members
            .iter()
            .map(|member| member["raft_node"].as_u64().unwrap())
            .collect();
        ids.sort_unstable();
        assert_eq!(ids, rows[0]);
        self.mark("voters", json!(rows));
        self.mark("raft_members", json!(members));
        let authority = timeout(GUARD, async {
            loop {
                let before = agreed(&self.http, &self.cluster).await;
                let current_term = before.term.to_string();
                let verified = (0..3).all(|node| {
                    let trace = self.traces(node);
                    let mut saw_read_index = false;
                    for row in trace.lines().rev() {
                        if row.contains("\th2_raft_committed\t")
                            && row.split('\t').nth(4) == Some(current_term.as_str())
                        {
                            return saw_read_index;
                        }
                        saw_read_index |= row.contains("\tindex_done\t");
                    }
                    false
                });
                if verified && agreed(&self.http, &self.cluster).await == before {
                    break before;
                }
                sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("all voters applied the current term and completed a ReadIndex before workload");
        self.epoch = authority.epoch;
        self.mark("fixture_ready", json!(authority));
    }

    async fn authority(&mut self, node: usize, action: Value) -> Value {
        let path = self.control(node, "authority.json");
        let temp = path.with_extension("tmp");
        let reply = self.control(node, "authority-result.json");
        assert!(!reply.exists());
        self.mark("authority_action", json!({"node": node, "action": action}));
        fs::write(&temp, serde_json::to_vec(&action).unwrap()).unwrap();
        fs::rename(temp, path).unwrap();
        self.wait("authority action", || reply.is_file()).await;
        let result: Result<Value, String> =
            serde_json::from_slice(&fs::read(&reply).unwrap()).unwrap();
        fs::remove_file(reply).unwrap();
        result.unwrap()
    }

    fn gate(&self, node: usize, generation: u64, stage: &str, state: &str) -> PathBuf {
        self.cluster.spec.root.join(format!(
            "controls-{node}/{generation}-{CORRELATION}-{stage}.{state}"
        ))
    }

    fn traces(&self, node: usize) -> String {
        fs::read_to_string(
            self.cluster
                .spec
                .root
                .join(&self.cluster.spec.names[node])
                .join("od7-read-trace.tsv"),
        )
        .unwrap_or_default()
    }

    fn trace_history(&self, node: usize) -> String {
        let mut rows =
            fs::read_to_string(self.control(node, "before-restart.tsv")).unwrap_or_default();
        rows.push_str(&self.traces(node));
        rows
    }

    fn seen(&self, node: usize, generation: u64, stage: &str) -> bool {
        let identity = format!("\t{generation}\t{CORRELATION}\t");
        self.traces(node)
            .lines()
            .any(|row| row.split('\t').nth(1) == Some(stage) && row.contains(&identity))
    }

    fn deadline_sample(&self, node: usize, generation: u64, stage: &str) -> DeadlineSample {
        let stage = format!("\t{stage}\t{:032x}\t{generation}\t{CORRELATION}\t", 0);
        self.traces(node)
            .lines()
            .find_map(|row| {
                let (_, sample) = row.split_once(&stage)?;
                let (remaining, mono) = sample.split_once('\t').expect("two deadline coordinates");
                Some(DeadlineSample::read(remaining, mono))
            })
            .unwrap_or_else(|| {
                panic!("missing deadline observation for session {generation} at {stage}")
            })
    }

    fn remaining(&self, node: usize, generation: u64, stage: &str) -> u64 {
        self.deadline_sample(node, generation, stage).remaining
    }

    fn spent_between(&self, session: u64, before: &str, after: &str) {
        let first = self.deadline_sample(self.owner, session, before);
        let second = self.deadline_sample(self.owner, session, after);
        assert!(first.mono < second.mono && second.remaining > 0);
        assert_eq!(
            first.remaining.checked_sub(second.remaining),
            Some(second.mono - first.mono)
        );
    }

    async fn wait(&self, message: &str, ready: impl Fn() -> bool) {
        timeout(GUARD, async {
            while !ready() {
                sleep(Duration::from_millis(1)).await;
            }
        })
        .await
        .unwrap_or_else(|_| panic!("missing step {message}"));
    }

    async fn reached(&self, generation: u64, stage: &str) {
        self.wait(stage, || {
            self.gate(self.owner, generation, stage, "reached").exists()
        })
        .await;
        self.mark("barrier_reached", json!({"node": self.owner, "session": generation, "correlation": CORRELATION, "stage": stage}));
    }

    async fn queued(&self, generation: u64) {
        self.wait("actual pending mutex poll", || {
            self.seen(self.owner, generation, "h2_lane_pending")
        })
        .await;
        self.mark(
            "lane_queued",
            json!({"node": self.owner, "session": generation, "correlation": CORRELATION}),
        );
    }

    fn release(&self, generation: u64, stage: &str) {
        assert!(self.gate(self.owner, generation, stage, "reached").exists());
        self.mark("barrier_release", json!({"node": self.owner, "session": generation, "correlation": CORRELATION, "stage": stage}));
        fs::write(self.gate(self.owner, generation, stage, "release"), []).unwrap();
    }

    async fn call<F, Fut, T>(&mut self, node: usize, stages: &[&str], f: F) -> (u64, JoinHandle<T>)
    where
        F: FnOnce(Hc2Client) -> Fut + Send + 'static,
        Fut: std::future::Future<Output = T> + Send + 'static,
        T: Send + 'static,
    {
        let (generation, client) = self.connect(node, stages).await;
        (generation, tokio::spawn(async move { f(client).await }))
    }

    async fn connect(&mut self, node: usize, stages: &[&str]) -> (u64, Hc2Client) {
        let adapter = self.cluster.adapters[node].clone();
        self.connect_with(node, stages, &adapter).await
    }

    async fn connect_with(
        &mut self,
        node: usize,
        stages: &[&str],
        adapter: &GrpcMtlsAdapter,
    ) -> (u64, Hc2Client) {
        let generation = self.generation;
        self.generation += 1;
        let client = connect_once(adapter, generation).await;
        self.assert_listener_handshake(node, generation);
        self.mark(
            "sdk_connection",
            json!({"node": node, "session": generation}),
        );
        for stage in stages {
            fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(self.gate(node, generation, stage, "arm"))
                .unwrap();
        }
        (generation, client)
    }

    fn assert_listener_handshake(&self, node: usize, generation: u64) {
        let marker = format!("\th2_stream_handshake\t{:032x}\t{generation}\t1\t", 0);
        assert_eq!(
            self.traces(node)
                .lines()
                .filter(|row| row.contains(&marker))
                .count(),
            1
        );
    }

    async fn read(&mut self, key: &Bytes, stages: &[&str]) -> (u64, JoinHandle<ReadResult>) {
        let key = key.clone();
        let events = Arc::clone(&self.events);
        let (owner, session) = (self.owner, self.generation);
        self.call(owner, stages, move |client| {
            tracked_read(client, key, owner, session, events)
        })
        .await
    }

    async fn put(
        &mut self,
        key: &Bytes,
        id: &str,
        value: &'static [u8],
        stages: &[&str],
    ) -> (u64, JoinHandle<PutResult>) {
        let (session, client) = self.connect(self.owner, stages).await;
        (session, self.spawn_put(session, client, key, id, value))
    }

    fn spawn_put(
        &mut self,
        session: u64,
        client: Hc2Client,
        key: &Bytes,
        id: &str,
        value: &'static [u8],
    ) -> JoinHandle<PutResult> {
        let key = key.clone();
        let wire_id = format!("w10e:{}:od7-h2-{id}", self.epoch);
        let attempt = self.attempts.entry(wire_id.clone()).or_default();
        *attempt += 1;
        let options = RequestOptions {
            timeout: Duration::from_secs(8),
            idempotency_key: Bytes::from(wire_id.clone()),
        };
        let start = json!({"event": "put_start", "session": session, "operation_id": id,
            "wire_id": wire_id, "attempt": *attempt, "correlation": CORRELATION, "owner": self.owner, "backup": self.backup,
            "key": sha256_hex(&key), "value": sha256_hex(value), "partition": partition(&key),
            "epoch": self.epoch});
        let events = Arc::clone(&self.events);
        tokio::spawn(async move {
            emit(&events, start);
            client
                .put(key, Bytes::from_static(value), None, Some(options))
                .await
                .map(|response| response.applied)
        })
    }

    async fn settle(&mut self, session: u64, put: JoinHandle<PutResult>) -> PutResult {
        let result = finish(put).await;
        emit(
            &self.events,
            json!({"event": "put_result", "session": session, "correlation": CORRELATION,
            "success": result.as_ref().is_ok_and(|applied| *applied),
            "error": result.as_ref().err().map(|err| format!("{:?}", err.code())),
            "retry": result.as_ref().err().map(|err| format!("{:?}", err.retry_advice()))}),
        );
        result
    }

    async fn write(&mut self, key: &Bytes, id: &str, value: &'static [u8]) -> u64 {
        let (session, put) = self.put(key, id, value, &[]).await;
        assert!(self
            .settle(session, put)
            .await
            .unwrap_or_else(|error| panic!("PUT {id} session {session}: {error:?}")));
        session
    }

    async fn expect(&mut self, key: &Bytes, value: &'static [u8]) {
        let (session, read) = self.read(key, &[]).await;
        let actual = finish(read).await.unwrap().unwrap();
        assert_eq!(actual.as_ref(), value);
        self.mark(
            "observed_get",
            json!({"session": session, "key": sha256_hex(key), "value": sha256_hex(&actual)}),
        );
    }

    async fn checkpoint(&self, key: &Bytes, version: u64) {
        owner_checkpoint(
            &self.http,
            &self.cluster.spec,
            [self.owner as u8, self.backup as u8],
            partition(key),
            version,
            self.epoch,
        )
        .await;
    }

    async fn recovery_checkpoint(
        &mut self,
        key: &Bytes,
        version: u64,
        recovery: &str,
    ) -> hydracache::PartitionValuePrefix {
        let slots = [self.owner, self.backup];
        let copy = owner_checkpoint(
            &self.http,
            &self.cluster.spec,
            slots.map(|slot| slot as u8),
            partition(key),
            version,
            self.epoch,
        )
        .await;
        self.mark(
            "recovery_checkpoint",
            json!({"point": recovery, "key": sha256_hex(key), "version": version, "copies": copy}),
        );
        self.checkpoints
            .insert(partition(key), (copy.prefix(), slots));
        copy.prefix()
    }

    fn kill(&mut self, node: usize) {
        let daemon = &mut self.cluster.daemons[node].0;
        let pid = daemon.id();
        daemon.kill().unwrap();
        daemon.wait().unwrap();
        self.mark("child_kill", json!({"node": node, "pid": pid}));
    }

    async fn restart(&mut self, node: usize) {
        self.cluster.daemons[node] = self.cluster.spec.spawn(node);
        wait_imap_readiness(&self.http, self.cluster.spec.addresses[6 + node], "ready").await;
        let view = agreed(&self.http, &self.cluster).await;
        self.epoch = view.epoch;
        self.mark(
            "child_reopened",
            json!({"node": node, "pid": self.cluster.daemons[node].0.id(), "authority": view}),
        );
    }

    fn stop(&mut self) {
        for client in &self.cluster.clients {
            client.close();
        }
        for daemon in &mut self.cluster.daemons {
            if daemon.0.try_wait().unwrap().is_none() {
                daemon.0.kill().unwrap();
                daemon.0.wait().unwrap();
            }
        }
    }

    fn mark(&self, name: &str, fields: Value) {
        emit(&self.events, json!({"event": name, "detail": fields}));
    }

    async fn chain(&self, generation: u64) {
        let owner = self.traces(self.owner);
        let fields = format!("\t{generation}\t{CORRELATION}\t");
        let row = owner
            .lines()
            .find(|row| row.split('\t').nth(1) == Some("h2_owner_pending") && row.contains(&fields))
            .expect("installed prefix");
        let certificate = row.split_once(&fields).unwrap().1.to_owned();
        let stage = |node: usize, event: &'static str| {
            self.traces(node)
                .lines()
                .filter(|row| row.split('\t').nth(1) == Some(event) && row.contains(&certificate))
                .map(|row| row.split('\t').next().unwrap().parse::<u128>().unwrap())
                .collect::<Vec<_>>()
        };
        let observed = [
            (self.owner, "h2_owner_pending"),
            (self.owner, "h2_owner_flush_start"),
            (self.owner, "h2_owner_durable"),
            (self.backup, "h2_backup_flush_start"),
            (self.backup, "h2_backup_durable"),
            (self.owner, "h2_exact_ack"),
            (self.owner, "h2_proposal_admitted"),
            (self.owner, "h2_commit_entry"),
            (self.owner, "h2_apply_entry"),
            (self.owner, "h2_certificate_found"),
        ];
        let times = observed.map(|(node, event)| {
            let times = stage(node, event);
            assert_eq!(times.len(), 1, "{event}: {certificate}");
            times[0]
        });
        assert!(times[..7].windows(2).all(|p| p[0] <= p[1]));
        assert!(times[5] <= times[7] && times[7..].windows(2).all(|p| p[0] <= p[1]));
        for node in 0..3 {
            self.wait("commit on every voter", || {
                stage(node, "h2_apply_entry").len() == 1
            })
            .await;
            assert_eq!(stage(node, "h2_commit_entry").len(), 1);
        }
    }
}

fn unavailable(result: Result<bool, hydracache_client_hc2::ClientError>) {
    let error = result.unwrap_err();
    assert_eq!(error.code(), ErrorCode::Unavailable, "{error:?}");
    assert_eq!(
        error.retry_advice(),
        hydracache_client_hc2::RetryAdvice::Never
    );
}

async fn lost_ack(test: &mut Diagnostic) {
    let key = test
        .cluster
        .key_for(test.owner, Some(test.backup), "h2/lost-ack/");
    let prior = test.write(&key, "lost-seed", b"prior").await;
    test.chain(prior).await;
    test.checkpoint(&key, 1).await;
    test.cluster.spec.set_outbound_fault(
        test.owner,
        test.backup,
        2,
        Some(json!({
            "kind": "value_apply_ack_drop", "version": 2
        })),
    );
    let (writer, put) = test
        .put(&key, "lost-ack", b"durable-but-uncertified", &[])
        .await;
    unavailable(test.settle(writer, put).await);
    assert!(test.seen(test.owner, writer, "h2_owner_durable"));
    let owner = test.traces(test.owner);
    let field = format!("\t{writer}\t{CORRELATION}\t");
    let cert = owner
        .lines()
        .find(|row| row.contains("\th2_owner_durable\t") && row.contains(&field))
        .and_then(|row| row.split_once(&field))
        .unwrap()
        .1;
    assert!(test
        .traces(test.backup)
        .lines()
        .any(|row| row.contains("\th2_backup_durable\t") && row.ends_with(cert)));
    assert!(!test.seen(test.owner, writer, "h2_exact_ack"));
    assert!(!test.seen(test.owner, writer, "h2_proposal_admitted"));
    assert!(test.seen(test.owner, writer, "value_backup_ambiguous"));
    test.mark(
        "backup_ack_drop_observed",
        json!({"session": writer, "owner": test.owner, "backup": test.backup}),
    );
    test.expect(&key, b"prior").await;
    test.cluster
        .spec
        .set_outbound_fault(test.owner, test.backup, 3, None);
    test.write(&key, "lost-ack", b"durable-but-uncertified")
        .await;
    let replay = test
        .write(&key, "lost-ack", b"durable-but-uncertified")
        .await;
    assert!(!test.seen(test.owner, replay, "h2_owner_pending"));
    test.expect(&key, b"durable-but-uncertified").await;
    test.recovery_checkpoint(&key, 2, "lost_ack").await;
    test.mark(
        "lost_ack",
        json!({"session": writer, "exact_replay": replay}),
    );
}

async fn authority_change(test: &mut Diagnostic, epoch_change: bool, stage: &str) {
    let before = agreed(&test.http, &test.cluster).await;
    let leader = test
        .cluster
        .spec
        .names
        .iter()
        .position(|name| *name == before.node_id)
        .unwrap();
    test.owner = (leader + 1) % 3;
    test.backup = (leader + 2) % 3;
    let old_owner = test.owner;
    let key = test
        .cluster
        .key_for(test.owner, Some(test.backup), "h2/authority/");
    let seed = test.write(&key, "authority-seed", b"prior").await;
    test.chain(seed).await;
    test.checkpoint(&key, 1).await;
    let (writer, put) = test.put(&key, "inflight", b"next", &[stage]).await;
    test.reached(writer, stage).await;
    let holder = if stage == "h2_after_ack" {
        let read = test.read(&key, &["h2_read_acquired"]).await;
        test.reached(read.0, "h2_read_acquired").await;
        test.release(writer, stage);
        test.queued(writer).await;
        assert!(test.remaining(old_owner, writer, "h2_proposal_remaining") > 0);
        Some(read)
    } else {
        None
    };
    if epoch_change {
        let promotion = test
            .authority(
                test.backup,
                json!({"action": "promote", "partition": partition(&key),
            "backup": test.cluster.spec.names[test.owner]}),
            )
            .await;
        assert_eq!(promotion["old_epoch"], before.epoch);
        assert_eq!(promotion["new_epoch"], before.epoch + 1);
        test.mark("promotion", promotion);
    } else {
        test.authority(
            leader,
            json!({"action": "transfer", "target": test.cluster.spec.names[test.backup]}),
        )
        .await;
    }
    let after = timeout(Duration::from_secs(2), async {
        loop {
            let after = agreed(&test.http, &test.cluster).await;
            if if epoch_change {
                after.epoch == before.epoch + 1
            } else {
                after.term > before.term
            } {
                break after;
            }
            sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .expect("independent authority change");
    if epoch_change {
        assert_eq!(
            (after.node_id.as_str(), after.term),
            (before.node_id.as_str(), before.term)
        );
    } else {
        assert_eq!(after.epoch, before.epoch);
    }
    let views = imap_od7_read_refusal::leaders(&test.http, &test.cluster).await;
    assert_eq!(imap_od7_read_refusal::agreed_leader(&views), Some(&after));
    test.mark(
        "authority_agreed",
        json!({"session": writer, "before": before, "after": after, "views": views}),
    );
    if let Some((reader, get)) = holder {
        assert!(!get.is_finished() && !test.seen(old_owner, writer, "h2_proposal_admitted"));
        test.release(reader, "h2_read_acquired");
        assert_eq!(
            finish(get).await.unwrap_err().code(),
            ErrorCode::Unavailable
        );
        assert!(!test.seen(old_owner, reader, "h2_read_lookup"));
        assert!(test.remaining(old_owner, reader, "h2_read_fenced") > 0);
        test.spent_between(reader, "h2_read_remaining", "h2_read_fenced");
        test.mark(
            "read_fenced",
            json!({"before": before, "after": after, "session": reader}),
        );
    } else {
        test.release(writer, stage);
    }
    unavailable(test.settle(writer, put).await);
    assert!(!test.seen(old_owner, writer, "h2_proposal_admitted"));
    let fenced = if stage == "h2_after_ack" {
        "h2_proposal_fenced"
    } else {
        "h2_prepare_fenced"
    };
    assert!(test.remaining(old_owner, writer, fenced) > 0);
    test.spent_between(writer, "h2_write_effective_deadline", fenced);
    test.mark(
        "authority_fenced",
        json!({"before":before, "after":after, "session":writer, "stage":stage}),
    );
    if epoch_change {
        std::mem::swap(&mut test.owner, &mut test.backup);
        test.expect(&key, b"prior").await;
        let seed_replay = test.write(&key, "authority-seed", b"prior").await;
        assert!(!test.seen(test.owner, seed_replay, "h2_owner_pending"));
        let (unknown, old) = test.put(&key, "inflight", b"next", &[]).await;
        unavailable(test.settle(unknown, old).await);
        assert!(test.seen(test.owner, unknown, "h2_stale_mutation_unknown"));
        test.epoch = after.epoch;
        test.write(&key, "new-authority", b"final").await;
        test.epoch = before.epoch;
        let (unknown, old) = test.put(&key, "inflight", b"next", &[]).await;
        unavailable(test.settle(unknown, old).await);
        assert!(test.seen(test.owner, unknown, "h2_stale_mutation_unknown"));
        test.epoch = after.epoch;
        test.expect(&key, b"final").await;
    } else {
        test.expect(&key, b"prior").await;
        let (wrong, bad) = test.put(&key, "inflight", b"changed", &[]).await;
        assert_eq!(
            test.settle(wrong, bad).await.unwrap_err().code(),
            ErrorCode::Conflict
        );
        let confirmed = test.write(&key, "inflight", b"next").await;
        let replay = test.write(&key, "inflight", b"next").await;
        assert!(!test.seen(test.owner, replay, "h2_owner_pending"));
        assert!(test.seen(test.owner, confirmed, "h2_certificate_found"));
        test.expect(&key, b"next").await;
    }
    test.recovery_checkpoint(&key, 2, stage).await;
}

async fn crash(test: &mut Diagnostic, stage: &str, unique: bool) {
    let key = test
        .cluster
        .key_for(test.owner, Some(test.backup), "h2/crash/");
    let p = partition(&key);
    let other = test.cluster.pick_key(
        test.owner,
        Some(test.backup),
        |n| format!("h2/independent/{n}").into_bytes(),
        |id| id.value() != p,
    );
    let seed = test.write(&key, "crash-seed", b"prior").await;
    test.chain(seed).await;
    if !unique {
        test.write(&other, "survivor", b"independent").await;
    }
    let target = if unique { &other } else { &key };
    let baseline_version = u64::from(!unique);
    let original_epoch = test.epoch;
    let (writer, put) = test.put(target, "crash-inflight", b"next", &[stage]).await;
    test.reached(writer, stage).await;
    let applied = stage == "h2_before_reply";
    if applied {
        test.chain(writer).await;
    }
    test.kill(test.owner);
    let result = test.settle(writer, put).await;
    assert!(result.is_err());
    test.restart(test.owner).await;
    if applied || !unique {
        test.expect(target, if applied { b"next" } else { b"prior" })
            .await;
        test.recovery_checkpoint(target, baseline_version + u64::from(applied), stage)
            .await;
    } else {
        let (_, read) = test.read(target, &[]).await;
        assert!(finish(read).await.unwrap().is_none());
    }
    let current_epoch = test.epoch;
    test.epoch = original_epoch;
    let (old, exact) = test.put(target, "crash-inflight", b"next", &[]).await;
    let result = test.settle(old, exact).await;
    test.epoch = current_epoch;
    let replay = if applied || original_epoch == current_epoch {
        assert!(result.unwrap());
        old
    } else {
        unavailable(result);
        assert!(test.seen(test.owner, old, "h2_stale_mutation_unknown"));
        test.write(target, "recovered-new-epoch", b"next").await
    };
    assert_eq!(test.seen(test.owner, replay, "h2_owner_pending"), !applied);
    test.expect(target, b"next").await;
    test.expect(
        if unique { &key } else { &other },
        if unique { b"prior" } else { b"independent" },
    )
    .await;
    test.recovery_checkpoint(target, baseline_version + 1, "after_recovery")
        .await;
    test.recovery_checkpoint(
        if unique { &key } else { &other },
        1,
        "survivor_after_recovery",
    )
    .await;
    test.mark("crash_reconciled", json!({"stage": stage, "session": writer, "replay": replay, "applied": applied, "separate_partition": unique}));
}

fn stamp() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos()
}

async fn connect_once(adapter: &GrpcMtlsAdapter, session: u64) -> Hc2Client {
    let mut config = ClientConfig::new("w10i-sdk", "w10i");
    config.connection_generation = session;
    config.capabilities = vec![
        Capability::Data,
        Capability::Batch,
        Capability::Subscriptions,
    ];
    Hc2Client::connect(adapter, config)
        .await
        .expect("one mTLS SDK connection attempt")
}

fn emit(ledger: &Ledger, mut row: Value) {
    let mut rows = ledger.lock().unwrap();
    row["unix_ns"] = json!(stamp());
    rows.push(row);
}

async fn tracked_read(
    client: Hc2Client,
    key: Bytes,
    node: usize,
    session: u64,
    events: Ledger,
) -> ReadResult {
    let key_sha256 = sha256_hex(&key);
    emit(
        &events,
        json!({"event": "get_start", "session": session, "correlation": CORRELATION,
        "node": node, "key": key_sha256, "partition": partition(&key)}),
    );
    let result = client
        .get(key, None)
        .await
        .map(|value| value.map(|value| value.value));
    emit(
        &events,
        json!({"event": "get_result", "session": session, "correlation": CORRELATION,
        "node": node, "key": key_sha256, "value": result.as_ref().ok().and_then(|value| value.as_ref()).map(|value| sha256_hex(value)),
        "success": result.is_ok(), "error": result.as_ref().err().map(|err| format!("{:?}", err.code())),
        "retry": result.as_ref().err().map(|err| format!("{:?}", err.retry_advice()))}),
    );
    result
}

async fn finish<T>(task: JoinHandle<T>) -> T {
    timeout(GUARD, task)
        .await
        .expect("SDK settled")
        .expect("SDK task")
}

async fn lanes(test: &mut Diagnostic, leader: bool) {
    let authority = agreed(&test.http, &test.cluster).await;
    let leader_slot = test
        .cluster
        .spec
        .names
        .iter()
        .position(|name| *name == authority.node_id)
        .unwrap();
    test.owner = (leader_slot + usize::from(!leader)) % 3;
    test.backup = (test.owner + 1) % 3;
    let key = test
        .cluster
        .key_for(test.owner, Some(test.backup), &format!("h2/role-{leader}/"));
    let p = partition(&key);
    let second_key = test.cluster.pick_key(
        test.owner,
        Some(test.backup),
        |n| format!("h2/second-{leader}/{n}").into_bytes(),
        |id| id.value() == p,
    );
    let control = test.cluster.pick_key(
        test.owner,
        Some(test.backup),
        |n| format!("h2/control-{leader}/{n}").into_bytes(),
        |id| id.value() != p,
    );
    let seed = test.write(&key, &format!("seed-{leader}"), b"prior").await;
    test.chain(seed).await;
    test.write(&second_key, &format!("second-{leader}"), b"second")
        .await;
    test.write(&control, &format!("control-{leader}"), b"control")
        .await;
    test.checkpoint(&key, 2).await;
    for pre_proof in [true, false] {
        let early = if pre_proof {
            let pair = test.read(&key, &["h2_read_proof"]).await;
            test.reached(pair.0, "h2_read_proof").await;
            Some(pair)
        } else {
            None
        };
        let (writer, put) = test
            .put(
                &key,
                &format!("p1-{leader}-{pre_proof}"),
                if pre_proof { b"next" } else { b"new" },
                &["h2_before_flush", "h2_after_ack"],
            )
            .await;
        test.reached(writer, "h2_before_flush").await;
        let (reader, get) = if let Some(pair) = early {
            test.release(pair.0, "h2_read_proof");
            pair
        } else {
            test.read(&key, &[]).await
        };
        test.queued(reader).await;
        assert!(!get.is_finished() && !test.seen(test.owner, reader, "h2_read_lookup"));
        test.expect(&control, b"control").await;
        test.release(writer, "h2_before_flush");
        test.reached(writer, "h2_after_ack").await;
        let old: &[u8] = if pre_proof { b"prior" } else { b"next" };
        assert_eq!(finish(get).await.unwrap().as_deref(), Some(old));
        if pre_proof {
            test.spent_between(reader, "h2_read_proof_remaining", "h2_read_remaining");
        }
        test.spent_between(reader, "h2_read_remaining", "h2_read_lane_remaining");
        test.release(writer, "h2_after_ack");
        assert!(test.settle(writer, put).await.unwrap());
        test.chain(writer).await;
        test.expect(&key, if pre_proof { b"next" } else { b"new" })
            .await;
        test.mark("P1", json!({"leader_owner": leader, "proof_before_pending": pre_proof, "put": writer, "get": reader}));
    }

    let (writer, put) = test
        .put(&key, &format!("p2-{leader}"), b"final", &["h2_after_ack"])
        .await;
    test.reached(writer, "h2_after_ack").await;
    let (reader, get) = test.read(&key, &["h2_read_acquired"]).await;
    test.reached(reader, "h2_read_acquired").await;
    test.release(writer, "h2_after_ack");
    test.queued(writer).await;
    assert!(!test.seen(test.owner, writer, "h2_proposal_admitted"));
    test.release(reader, "h2_read_acquired");
    assert_eq!(
        finish(get).await.unwrap().as_deref(),
        Some(b"new".as_slice())
    );
    assert!(test.settle(writer, put).await.unwrap());
    test.spent_between(
        writer,
        "h2_proposal_remaining",
        "h2_proposal_lane_remaining",
    );
    test.chain(writer).await;
    test.expect(&key, b"final").await;
    test.mark(
        "P2",
        json!({"leader_owner": leader, "put": writer, "get": reader}),
    );

    for same_key in [true, false] {
        let (first, holder) = test.read(&key, &["h2_read_acquired"]).await;
        test.reached(first, "h2_read_acquired").await;
        let (second, waiting) = test
            .read(if same_key { &key } else { &second_key }, &[])
            .await;
        test.queued(second).await;
        test.expect(&control, b"control").await;
        assert!(!waiting.is_finished());
        test.release(first, "h2_read_acquired");
        assert_eq!(
            finish(holder).await.unwrap().as_deref(),
            Some(b"final".as_slice())
        );
        let value: &[u8] = if same_key { b"final" } else { b"second" };
        assert_eq!(finish(waiting).await.unwrap().as_deref(), Some(value));
        test.spent_between(second, "h2_read_remaining", "h2_read_lane_remaining");
        test.mark(
            "P3",
            json!({"leader_owner": leader, "same_key": same_key, "first": first, "second": second}),
        );
    }

    let (first, holder) = test.read(&key, &["h2_read_acquired"]).await;
    test.reached(first, "h2_read_acquired").await;
    let (late, waiting) = test.read(&key, &[]).await;
    test.queued(late).await;
    let err = finish(waiting).await.unwrap_err();
    assert_eq!(err.code(), ErrorCode::DeadlineExceeded);
    assert_eq!(test.remaining(test.owner, late, "h2_lane_wait_expired"), 0);
    assert!(!test.seen(test.owner, late, "h2_read_lookup") && !holder.is_finished());
    test.release(first, "h2_read_acquired");
    assert_eq!(
        finish(holder).await.unwrap_err().code(),
        ErrorCode::DeadlineExceeded
    );
    assert!(!test.seen(test.owner, first, "h2_read_lookup"));
    assert_eq!(
        test.remaining(test.owner, first, "h2_get_deadline_expired"),
        0
    );
    test.mark(
        "get_deadline",
        json!({"leader_owner": leader, "first": first, "waiting": late}),
    );
    test.expect(&key, b"final").await;

    let (writer, put) = test
        .put(&key, &format!("fair-{leader}"), b"fair", &["h2_after_ack"])
        .await;
    test.reached(writer, "h2_after_ack").await;
    let (first, holder) = test.read(&key, &["h2_read_acquired"]).await;
    test.reached(first, "h2_read_acquired").await;
    test.release(writer, "h2_after_ack");
    test.queued(writer).await;
    let waiters = futures_util::future::join_all((0..16).map(|i| {
        let session = test.generation + i;
        connect_once(&test.cluster.adapters[test.owner], session)
    }))
    .await;
    let first_waiter = test.generation;
    test.generation += 16;
    let readers = waiters
        .into_iter()
        .enumerate()
        .map(|(index, client)| {
            let key = key.clone();
            let session = first_waiter + index as u64;
            test.assert_listener_handshake(test.owner, session);
            test.mark(
                "sdk_connection",
                json!({"node": test.owner, "session": session}),
            );
            tokio::spawn(tracked_read(
                client,
                key,
                test.owner,
                session,
                Arc::clone(&test.events),
            ))
        })
        .collect::<Vec<_>>();
    for session in first_waiter..first_waiter + 16 {
        test.queued(session).await;
    }
    test.release(first, "h2_read_acquired");
    assert_eq!(
        finish(holder).await.unwrap().as_deref(),
        Some(b"final".as_slice())
    );
    assert!(test.settle(writer, put).await.unwrap());
    for get in readers {
        let result = finish(get).await.unwrap().unwrap();
        assert!(result == b"final"[..] || result == b"fair"[..]);
    }
    let owner = test.traces(test.owner);
    let proposal = owner
        .lines()
        .position(|row| {
            row.contains(&format!(
                "\th2_proposal_admitted\t{:032x}\t{writer}\t{CORRELATION}\t",
                0
            ))
        })
        .unwrap();
    for session in first_waiter..first_waiter + 16 {
        let lookup = owner
            .lines()
            .position(|row| {
                row.contains(&format!(
                    "\th2_read_lookup\t{:032x}\t{session}\t{CORRELATION}\t",
                    0
                ))
            })
            .unwrap();
        assert!(
            proposal < lookup,
            "a later reader overtook the queued writer"
        );
    }
    test.mark(
        "fifo_16",
        json!({"leader_owner": leader, "writer": writer, "first_reader": first_waiter}),
    );
    test.chain(writer).await;
    test.expect(&key, b"fair").await;
    test.expect(&second_key, b"second").await;
    test.expect(&control, b"control").await;
    test.recovery_checkpoint(&key, 6, "after_lane_contention")
        .await;
    test.recovery_checkpoint(&control, 1, "uncontended_partition")
        .await;
}

pub(super) async fn run(output: &Path) {
    assert!(output.is_absolute() && output.is_dir());
    assert!(
        output.read_dir().unwrap().next().is_none(),
        "evidence directory must be empty"
    );
    let cases = [
        "lanes",
        "lost-ack",
        "term-pending",
        "term-ack",
        "epoch-pending",
        "epoch-ack",
        "crash-before-install",
        "crash-before-flush",
        "crash-after-ack",
        "crash-before-reply",
        "crash-reply-other-key",
        "crash-uncommitted",
        "crash-uncommitted-replaced",
        "crash-committed",
        "wait-exits",
        "crash-backup-after-ack",
        "apply-delivery-lag",
        "busy-lane-policy",
    ];
    let selected = std::env::var("HYDRACACHE_OD7_LANE_CASE").ok();
    assert!(selected.as_deref().is_none_or(|name| cases.contains(&name)));
    let mut completed = Vec::new();
    let mut failed = Vec::new();
    let mut case_accounting = Vec::new();
    for (index, case) in cases.into_iter().enumerate() {
        if selected.as_ref().is_some_and(|choice| choice != case) {
            continue;
        }
        println!("H2 case {case}");
        let evidence = output.join(case);
        fs::create_dir(&evidence).unwrap();
        let temp = tempfile::Builder::new()
            .prefix("od7-h2-work-")
            .tempdir_in(output.parent().unwrap())
            .unwrap();
        let mut test = None;
        let result = AssertUnwindSafe(async {
            let test = test.insert(Diagnostic::start(temp.path()).await);
            test.voters().await;
            match index {
                0 => {
                    lanes(test, false).await;
                    lanes(test, true).await;
                }
                1 => lost_ack(test).await,
                2..=5 => {
                    authority_change(
                        test,
                        index >= 4,
                        if index % 2 == 0 {
                            "h2_before_flush"
                        } else {
                            "h2_after_ack"
                        },
                    )
                    .await
                }
                6..=10 => {
                    crash(
                        test,
                        [
                            "h2_before_install",
                            "h2_before_flush",
                            "h2_after_ack",
                            "h2_before_reply",
                            "h2_before_reply",
                        ][index - 6],
                        index == 10,
                    )
                    .await
                }
                11 => recovery::raft_crash(test, recovery::RaftCrash::RestartImmediately).await,
                12 => recovery::raft_crash(test, recovery::RaftCrash::ReplaceTail).await,
                13 => recovery::raft_crash(test, recovery::RaftCrash::CommittedBeforeApply).await,
                14 => faults::wait_exits(test).await,
                15 => faults::backup_crash(test).await,
                16 => faults::apply_delivery_lag(test).await,
                17 => faults::busy_lane_policy(test).await,
                _ => unreachable!("every declared H2 case has a scenario"),
            }
            if case.starts_with("crash-")
                || case.starts_with("term-")
                || case.starts_with("epoch-")
                || [
                    "lanes",
                    "lost-ack",
                    "wait-exits",
                    "apply-delivery-lag",
                    "busy-lane-policy",
                ]
                .contains(&case)
            {
                test.stop();
                recovery::reconcile_journals(test);
            }
            for point in case_points(case, &test.events.lock().unwrap()) {
                assert_eq!(point.reached, point.planned, "fixture point {}", point.name);
            }
            test.stop();
            for node in 0..3 {
                verify_deadline_trace(&test.traces(node));
                if let Ok(previous) = fs::read_to_string(test.control(node, "before-restart.tsv")) {
                    verify_deadline_trace(&previous);
                }
            }
        })
        .catch_unwind()
        .await;
        if let Some(test) = &mut test {
            test.stop();
        }
        let error = result.as_ref().err().map(|error| {
            error
                .downcast_ref::<String>()
                .map(String::as_str)
                .or_else(|| error.downcast_ref::<&str>().copied())
                .unwrap_or("scenario panicked")
        });
        case_accounting.push(capture(case, temp.path(), &evidence, test.as_ref(), error));
        if result.is_ok() {
            completed.push(case);
        } else {
            failed.push(case);
        }
    }
    fs::write(output.join("process-verdict.json"), serde_json::to_vec_pretty(&json!({
            "seed": 75007, "planned": cases, "selected": selected, "completed": completed, "failed": failed,
            "case_accounting": case_accounting, "qualification": false
    })).unwrap()).unwrap();
    assert!(
        failed.is_empty(),
        "H2 cases without sufficient evidence: {failed:?}"
    );
}

#[derive(serde::Serialize)]
struct CasePoint {
    name: &'static str,
    planned: usize,
    reached: usize,
    sessions: Vec<u64>,
}

fn case_points(case: &str, events: &[Value]) -> Vec<CasePoint> {
    let planned: &[(&str, usize)] = match case {
        "lanes" => &[
            ("h2_before_flush", 4),
            ("h2_after_ack", 8),
            ("h2_read_proof", 2),
            ("h2_read_acquired", 10),
        ],
        "lost-ack" => &[("backup_ack_drop_observed", 1)],
        "term-pending" | "epoch-pending" => &[("h2_before_flush", 1), ("authority_agreed", 1)],
        "term-ack" | "epoch-ack" => &[
            ("h2_after_ack", 1),
            ("h2_read_acquired", 1),
            ("lane_queued", 1),
            ("authority_agreed", 1),
        ],
        "crash-before-install" => &[("h2_before_install", 1), ("child_kill", 1)],
        "crash-before-flush" => &[("h2_before_flush", 1), ("child_kill", 1)],
        "crash-after-ack" | "crash-backup-after-ack" => &[("h2_after_ack", 1), ("child_kill", 1)],
        "crash-before-reply" | "crash-reply-other-key" => {
            &[("h2_before_reply", 1), ("child_kill", 1)]
        }
        "crash-uncommitted" => &[("h2_exit_uncommitted", 1)],
        "crash-uncommitted-replaced" => &[
            ("h2_exit_uncommitted", 1),
            ("replacement_quorum_before_restart", 1),
        ],
        "crash-committed" => &[("h2_exit_committed", 1)],
        "wait-exits" => &[
            ("h2_read_acquired", 2),
            ("h2_after_ack", 1),
            ("get_cancellation_queue", 1),
            ("put_deadline_queue", 1),
        ],
        "apply-delivery-lag" => &[("h2_after_ack", 1), ("commit_delivery_reached", 1)],
        "busy-lane-policy" => &[("h2_read_acquired", 1), ("audit_result", 1)],
        _ => unreachable!("every declared H2 case accounts for its points"),
    };
    planned
        .iter()
        .map(|&(name, planned)| {
            let observed: Vec<_> = events
                .iter()
                .filter(|row| {
                    row["event"] == name
                        || (matches!(
                            row["event"].as_str(),
                            Some("barrier_reached" | "raft_boundary_reached")
                        ) && row["detail"]["stage"] == name)
                })
                .collect();
            CasePoint {
                name,
                planned,
                reached: observed.len(),
                sessions: observed
                    .iter()
                    .filter_map(|row| row["detail"]["session"].as_u64())
                    .collect(),
            }
        })
        .collect()
}

fn capture(
    case: &str,
    root: &Path,
    output: &Path,
    test: Option<&Diagnostic>,
    error: Option<&str>,
) -> Value {
    for node in 0..3 {
        let log = format!("member-{node}.log");
        let traces = [
            (root.join(&log), log),
            (
                root.join(format!("controls-{node}/before-restart.tsv")),
                format!("member-{node}-before-restart.tsv"),
            ),
        ];
        for (source, name) in traces {
            if source.is_file() {
                fs::copy(source, output.join(name)).unwrap();
            }
        }
        if let Some(test) = test {
            fs::write(output.join(format!("member-{node}.tsv")), test.traces(node)).unwrap();
        }
    }
    let events = test.map(|test| test.events.lock().unwrap());
    let events = events.as_deref().map(Vec::as_slice).unwrap_or_default();
    let points = case_points(case, events);
    let status = if error.is_none() {
        "passed"
    } else {
        "not_proven"
    };
    let client_outcomes: Vec<_> = events
        .iter()
        .filter(|row| row["event"] == "put_start")
        .map(|attempt| {
            let result = events
                .iter()
                .find(|row| row["event"] == "put_result" && row["session"] == attempt["session"]);
            json!({"attempt": attempt, "result": result})
        })
        .collect();
    let certified_effects: Vec<_> = events
        .iter()
        .filter(|row| row["event"] == "value_history_confirmed")
        .map(|row| &row["detail"])
        .collect();
    fs::write(
        output.join("process-verdict.json"),
        serde_json::to_vec_pretty(&json!({
        "seed": 75007, "case": case, "points": points, "client_outcomes": client_outcomes,
        "certified_effects": certified_effects, "events": events,
        "verdict": status, "error": error,
            "qualification": false
        }))
        .unwrap(),
    )
    .unwrap();
    json!({"case": case, "points": points, "verdict": status})
}
