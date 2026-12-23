use super::*;
use futures_util::FutureExt;
use hydracache::PartitionValuePrefix;
use imap_hc2_campaign::{owner_checkpoint, ReplicaCheckpoint};
use imap_od7_read_refusal::{agreed_leader, leaders, Leader};
use serde_json::{json, Value};
use std::collections::BTreeSet;
use std::fs;
use std::io::Write;
use std::panic::AssertUnwindSafe;
use tokio::time::{sleep, timeout};

const SEED: u64 = 75007;
const GUARD: Duration = Duration::from_secs(12);
const CORRELATION: u64 = 2;
const OLD: &[u8] = b"old";
const NEXT: &[u8] = b"next";
const FINAL: &[u8] = b"after first replacement";

struct Test {
    cluster: MemberCluster,
    http: reqwest::Client,
    authority: Leader,
    owner: usize,
    backup: usize,
    candidate: usize,
    key: Bytes,
    partition: u32,
    next_id: u64,
    next_session: u64,
    writes: Vec<(String, &'static [u8])>,
    evidence: Vec<Value>,
}

async fn wait_for<T>(name: &str, mut load: impl FnMut() -> Option<T>) -> T {
    timeout(GUARD, async {
        loop {
            if let Some(value) = load() {
                return value;
            }
            sleep(Duration::from_millis(2)).await;
        }
    })
    .await
    .unwrap_or_else(|_| panic!("missing {name}"))
}

async fn authority(http: &reqwest::Client, cluster: &MemberCluster, epoch: Option<u64>) -> Leader {
    timeout(GUARD, async {
        loop {
            let views = leaders(http, cluster).await;
            if let Some(view) =
                agreed_leader(&views).filter(|view| epoch.is_none_or(|epoch| view.epoch == epoch))
            {
                return view.clone();
            }
            sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("all three daemons agree on the Raft leader, term and epoch")
}

fn write_new(path: &Path, bytes: &[u8]) {
    fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(path)
        .unwrap()
        .write_all(bytes)
        .unwrap();
}

fn number(value: &Value, field: &str) -> u64 {
    value[field]
        .as_u64()
        .unwrap_or_else(|| panic!("missing numeric field {field} in {value}"))
}

fn stamp() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos()
}

impl Test {
    async fn start(root: &Path) -> Self {
        let cluster = MemberCluster::start_fixture(
            "od7-lane-extension",
            &pki(),
            MemberOptions {
                lane_matrix: true,
                artifact_root: Some(root.to_owned()),
                ..Default::default()
            },
        )
        .await;
        let http = w10h_http();
        let authority = authority(&http, &cluster, None).await;
        let owner = 0;
        let backup = 1;
        let candidate = 2;
        let key = cluster.key_for(owner, Some(backup), &format!("h2/extension/{SEED}/"));
        let partition = fixture_imap_scope().locate(key.to_vec()).unwrap().0.value();
        Self {
            cluster,
            http,
            authority,
            owner,
            backup,
            candidate,
            key,
            partition,
            next_id: 1,
            next_session: 900,
            writes: Vec::new(),
            evidence: Vec::new(),
        }
    }

    fn control(&self, node: usize, suffix: &str) -> PathBuf {
        self.cluster
            .spec
            .root
            .join(format!("controls-{node}/{suffix}"))
    }

    fn trace_path(&self, node: usize) -> PathBuf {
        self.cluster
            .spec
            .root
            .join(&self.cluster.spec.names[node])
            .join("od7-read-trace.tsv")
    }

    fn trace(&self, node: usize) -> String {
        fs::read_to_string(self.trace_path(node)).unwrap()
    }

    async fn signal(&self, node: usize, suffix: &str) -> Value {
        let path = self.control(node, suffix);
        wait_for(suffix, || {
            fs::read(&path)
                .ok()
                .map(|bytes| serde_json::from_slice(&bytes).unwrap())
        })
        .await
    }

    async fn ready(&mut self) {
        let mut members = Vec::new();
        let mut voter_rows = Vec::new();
        for node in 0..3 {
            assert_eq!(
                self.signal(node, "extension-ready.json").await,
                self.cluster.spec.names[node]
            );
            let member = self.signal(node, "member.json").await;
            assert_eq!(member["node_id"], self.cluster.spec.names[node]);
            members.push(member);
            voter_rows.push(self.signal(node, "voters.json").await);
        }
        let pids: BTreeSet<_> = self
            .cluster
            .daemons
            .iter()
            .map(|daemon| daemon.0.id())
            .collect();
        assert_eq!(pids.len(), 3);
        let mut ids: Vec<_> = members
            .iter()
            .map(|member| number(member, "raft_node"))
            .collect();
        ids.sort_unstable();
        assert!(voter_rows.iter().all(|row| *row == json!(ids)));
        self.evidence.push(json!({"event": "cluster", "pids": pids, "members": members,
            "voters": voter_rows, "seed": SEED, "authority": self.authority, "partition": self.partition}));
    }

    fn start_command(&mut self, node: usize, action: Value) -> u64 {
        let id = self.next_id;
        self.next_id += 1;
        let command = json!({"id": id, "node": self.cluster.spec.names[node], "cut": {
            "term": self.authority.term, "epoch": self.authority.epoch, "partition": self.partition
        }, "action": action});
        let pending = self.control(node, "extension-command.json");
        assert!(!pending.exists());
        let temporary = self.control(node, &format!("extension-{id}-submit"));
        write_new(&temporary, &serde_json::to_vec(&command).unwrap());
        fs::rename(temporary, pending).unwrap();
        self.evidence
            .push(json!({"event": "command", "target": node, "request": command}));
        id
    }

    async fn event(&mut self, node: usize, id: u64, event: &str) -> Value {
        let value = self
            .signal(node, &format!("extension-{id}-{event}.json"))
            .await;
        self.evidence
            .push(json!({"event": event, "target": node, "id": id, "value": value}));
        value
    }

    async fn result(&mut self, node: usize, id: u64) -> Value {
        let result: Result<Value, String> =
            serde_json::from_value(self.event(node, id, "result").await).unwrap();
        result.unwrap_or_else(|error| panic!("fixture command {id} on {node}: {error}"))
    }

    async fn action(&mut self, node: usize, action: Value) -> Value {
        let id = self.start_command(node, action);
        self.result(node, id).await
    }

    async fn client(&mut self) -> (u64, Hc2Client) {
        let session = self.next_session;
        self.next_session += 1;
        let mut config = ClientConfig::new("w10i-sdk", "w10i");
        config.connection_generation = session;
        config.capabilities = vec![Capability::Data];
        let client = Hc2Client::connect(&self.cluster.adapters[self.owner], config)
            .await
            .unwrap();
        let handshake = format!("\th2_stream_handshake\t{:032x}\t{session}\t1\t", 0);
        let handshake_ns: u64 = wait_for("individual listener handshake", || {
            self.trace(self.owner).lines().find_map(|row| {
                row.split_once(&handshake)
                    .map(|(stamp, _)| stamp.parse().unwrap())
            })
        })
        .await;
        self.evidence
            .push(json!({"event": "sdk_connection", "node": self.owner,
            "session": session, "handshake_ns": handshake_ns}));
        (session, client)
    }

    fn read_index_context(&self, session: u64) -> String {
        let trace = self.trace(self.owner);
        let marker = format!(
            "\th2_get_read_index_context\t{:032x}\t{session}\t{CORRELATION}\t",
            0
        );
        let mut contexts = trace
            .lines()
            .filter_map(|row| row.split_once(&marker).map(|(_, context)| context));
        let context = contexts.next().expect("bound ReadIndex context");
        assert!(contexts.next().is_none());
        let observed = format!("\tindex_done\t{context}\t");
        assert_eq!(
            trace.lines().filter(|row| row.contains(&observed)).count(),
            1
        );
        context.to_owned()
    }

    async fn put(&mut self, value: &'static [u8]) {
        let (session, client) = self.client().await;
        let id = format!(
            "w10e:{}:od7-h2-extension-{}",
            self.authority.epoch,
            self.writes.len() + 1
        );
        self.writes.push((id.clone(), value));
        self.evidence.push(
            json!({"event": "put_start", "session": session, "correlation": CORRELATION,
            "wire_id": id, "value_sha256": sha256_hex(value)}),
        );
        assert!(
            client
                .put(
                    self.key.clone(),
                    Bytes::from_static(value),
                    None,
                    Some(RequestOptions {
                        timeout: GUARD,
                        idempotency_key: Bytes::from(id),
                    })
                )
                .await
                .unwrap()
                .applied
        );
        self.evidence
            .push(json!({"event": "put_ok", "session": session, "correlation": CORRELATION}));
    }

    async fn expect(&mut self, value: &[u8]) {
        let (session, client) = self.client().await;
        self.evidence.push(
            json!({"event": "get_start", "session": session, "correlation": CORRELATION,
            "node": self.owner, "unix_ns": stamp()}),
        );
        let actual = client
            .get(self.key.clone(), None)
            .await
            .unwrap()
            .unwrap()
            .value;
        let unix_ns = stamp();
        assert_eq!(actual.as_ref(), value);
        self.evidence.push(
            json!({"event": "get_ok", "session": session, "correlation": CORRELATION,
            "node": self.owner, "unix_ns": unix_ns, "read_index_context": self.read_index_context(session),
            "value_sha256": sha256_hex(&actual)}),
        );
    }

    async fn checkpoint(&mut self, name: &str, version: u64) -> ReplicaCheckpoint {
        let copy = owner_checkpoint(
            &self.http,
            &self.cluster.spec,
            [self.owner as u8, self.backup as u8],
            self.partition,
            version,
            self.authority.epoch,
        )
        .await;
        assert_eq!(copy.epoch(), self.authority.epoch);
        assert_eq!(copy.rows(), 1);
        self.evidence
            .push(json!({"event": "two_copies", "phase": name, "cut": copy}));
        copy
    }

    async fn stale_read(&mut self) {
        self.put(OLD).await;
        self.expect(OLD).await;
        let old = self.checkpoint("metadata_source_v1", 1).await;
        let (session, client) = self.client().await;
        let saved = self
            .action(
                self.owner,
                json!({"kind": "save_read_metadata", "session": session,
            "correlation": CORRELATION, "prefix": old.prefix()}),
            )
            .await;
        assert_eq!(saved["prefix"], json!(old.prefix()));
        self.put(NEXT).await;
        self.expect(NEXT).await;
        let new = self.checkpoint("control_before_stale_read_v2", 2).await;
        let before = self.action(self.owner, json!({"kind": "state"})).await;
        self.evidence
            .push(json!({"event": "stale_get_start", "session": session,
            "correlation": CORRELATION, "node": self.owner, "unix_ns": stamp(),
            "old": old.prefix(), "required": new.prefix()}));
        let error = client.get(self.key.clone(), None).await.unwrap_err();
        let unix_ns = stamp();
        assert_eq!(error.code(), ErrorCode::Unavailable);
        self.evidence.push(json!({"event": "stale_get_result", "session": session, "correlation": CORRELATION,
            "node": self.owner, "unix_ns": unix_ns, "read_index_context": self.read_index_context(session),
            "sdk_code": format!("{:?}", error.code()), "retry": format!("{:?}", error.retry_advice())}));
        let after = self.action(self.owner, json!({"kind": "state"})).await;
        assert_eq!(before, after);
        assert_eq!(after["required"], json!(new.prefix()));
        assert_eq!(after["covers"], true);
        assert_eq!(after["retained"], 2);

        let trace = self.trace(self.owner);
        let identity = format!("\t{:032x}\t{session}\t{CORRELATION}\t", 0);
        let invocation: Vec<_> = trace
            .lines()
            .filter(|row| row.contains(&identity))
            .collect();
        assert!(!invocation
            .iter()
            .any(|row| row.contains("\th2_read_lookup\t")));
        assert!(!invocation
            .iter()
            .any(|row| row.contains("\th2_read_fenced\t")));
        let [refusal]: [&str; 1] = invocation
            .iter()
            .filter(|row| row.contains("\th2_extension_journal_prefix_refused\t"))
            .copied()
            .collect::<Vec<_>>()
            .try_into()
            .expect("one exact prefix refusal");
        let fields: Vec<_> = refusal.split('\t').skip(5).collect();
        assert_eq!(
            &fields[0..5],
            [
                self.partition.to_string(),
                self.authority.term.to_string(),
                self.authority.epoch.to_string(),
                "1".into(),
                "2".into()
            ]
        );
        let remaining_ns = fields[5].parse::<u64>().unwrap();
        assert!(remaining_ns > 0);
        assert_eq!(
            fields[6].parse::<u64>().unwrap(),
            number(&before, "lookups")
        );
        assert_eq!(fields[7], format!("{:02x?}", old.prefix().digest));
        assert_eq!(fields[8], format!("{:02x?}", new.prefix().digest));
        assert_eq!(
            authority(&self.http, &self.cluster, None).await,
            self.authority
        );
        self.expect(NEXT).await;
        let control = self.checkpoint("control_after_stale_read_v2", 2).await;
        new.assert_same_image(&control);
        self.evidence.push(json!({"event": "stale_read_metadata", "simulation": "one read-only owner metadata sample from v1",
            "session": session, "correlation": CORRELATION, "sdk_code": format!("{:?}", error.code()),
            "retry": format!("{:?}", error.retry_advice()), "lookup_delta": 0, "remaining_ns": remaining_ns,
            "matching_trace": invocation}));
    }

    async fn ttl(&mut self) {
        let key_hex: String = self.key.iter().map(|byte| format!("{byte:02x}")).collect();
        let mut outcomes = Vec::new();
        for held in [false, true, false] {
            let result = self
                .action(
                    self.owner,
                    json!({"kind": "get_ttl", "key_hex": key_hex, "busy": held}),
                )
                .await;
            assert_eq!(result["held"], held);
            assert_eq!(result["acquired"], !held);
            assert!(number(&result, "remaining_ns") > 0);
            let lookup_delta = number(&result, "after_lookups") - number(&result, "before_lookups");
            assert_eq!(lookup_delta, u64::from(!held));
            let outcome: Result<ClientResponse, hydracache_client_protocol::ClientErrorEnvelope> =
                serde_json::from_value(result["outcome"].clone()).unwrap();
            if held {
                assert_eq!(
                    outcome.unwrap_err().code,
                    hydracache_client_protocol::ClientErrorCode::BackendUnavailable
                );
            } else {
                assert_eq!(
                    outcome.unwrap(),
                    ClientResponse::Ttl {
                        state: hydracache_client_protocol::TtlState::Persistent,
                    }
                );
            }
            outcomes.push(result);
        }
        assert_eq!(
            authority(&self.http, &self.cluster, None).await,
            self.authority
        );
        self.evidence
            .push(json!({"event": "get_ttl", "lane_refusal_and_controls": outcomes}));
    }

    fn watch(&mut self, node: usize, kind: &str) -> u64 {
        self.start_command(
            node,
            json!({"kind": kind, "owner": self.cluster.spec.names[self.owner]}),
        )
    }

    async fn repair(&mut self, busy: bool) -> Value {
        let result = self
            .action(
                self.owner,
                json!({"kind": "repair", "busy": busy,
            "replaced": self.cluster.spec.names[self.backup],
            "target": self.cluster.spec.names[self.candidate]}),
            )
            .await;
        assert_eq!(result["held"], busy);
        assert!(number(&result, "remaining_ns") > 0);
        result
    }

    async fn successful_repair(&mut self, watch: u64, prefix: PartitionValuePrefix) -> Value {
        let result = self.repair(false).await;
        let repair = &result["outcome"]["repair"];
        assert_eq!(repair["plan"]["required"], json!(prefix), "{result}");
        assert_eq!(
            repair["plan"]["target"]["node"],
            self.cluster.spec.names[self.candidate]
        );
        let next_epoch = self.authority.epoch + 1;
        assert_eq!(repair["plan"]["new_epoch"], next_epoch);
        let install = self.event(self.candidate, watch, "install").await;
        assert_eq!(install["operation"], "install");
        assert!(number(&install, "remaining_ns") > 0);
        assert_eq!(
            install["manifest"],
            install["outcome"]["receipt"]["manifest"]
        );
        assert_eq!(install["manifest"]["plan"], repair["plan"]);
        assert_eq!(install["outcome"]["receipt"]["applied"], json!(prefix));
        assert_eq!(install["outcome"]["receipt"]["installed"], true);
        assert!(number(repair, "chunks") > 0);
        assert_eq!(repair["deltas"], 0);
        let next_view = authority(&self.http, &self.cluster, Some(next_epoch)).await;
        assert_eq!(next_view.term, self.authority.term);
        assert_eq!(next_view.node_id, self.authority.node_id);
        self.authority = next_view;
        std::mem::swap(&mut self.backup, &mut self.candidate);
        json!({"repair": repair, "install": install})
    }

    async fn repair_and_install(&mut self) -> PartitionValuePrefix {
        let v2 = self.checkpoint("before_positive_repair", 2).await;
        let before_watch = self.watch(self.candidate, "watch_install");
        self.result(self.candidate, before_watch).await;
        let baseline = self.successful_repair(before_watch, v2.prefix()).await;
        v2.assert_same_image(&self.checkpoint("positive_repair", 2).await);

        // The former backup has v2. The real return transfer must install v3.
        self.put(FINAL).await;
        self.expect(FINAL).await;
        let v3 = self.checkpoint("before_busy_repair", 3).await;
        let required = v3.prefix();
        let target_before = self.action(self.candidate, json!({"kind": "state"})).await;
        assert_eq!(target_before["required"], json!(required));
        assert_eq!(target_before["covers"], false);
        let no_install = self.watch(self.candidate, "watch_install");
        self.result(self.candidate, no_install).await;
        let busy = self.repair(true).await;
        assert!(
            busy["outcome"]["error"]
                .as_str()
                .unwrap()
                .ends_with("W10f replica repair: owner storage lane busy"),
            "{busy}"
        );
        assert!(!self
            .control(
                self.candidate,
                &format!("extension-{no_install}-install.json")
            )
            .exists());
        assert_eq!(
            authority(&self.http, &self.cluster, None).await,
            self.authority
        );
        v3.assert_same_image(&self.checkpoint("after_busy_owner_repair", 3).await);

        let holder = self.watch(self.candidate, "hold_recipient");
        self.event(self.candidate, holder, "reached").await;
        let sender = self.repair(false).await;
        assert!(sender["outcome"]["error"].is_string(), "{sender}");
        let refused = self.event(self.candidate, holder, "install").await;
        assert!(
            refused["outcome"]["error"]
                .as_str()
                .unwrap()
                .ends_with("W10f replica repair: recipient lane busy"),
            "{refused}"
        );
        assert_eq!(refused["manifest"]["plan"]["required"], json!(required));
        assert!(number(&refused, "remaining_ns") > 0);
        assert!(!self
            .control(self.candidate, &format!("extension-{holder}-result.json"))
            .exists());
        write_new(
            &self.control(self.candidate, &format!("extension-{holder}-release")),
            &[],
        );
        self.result(self.candidate, holder).await;
        assert_eq!(
            self.action(self.candidate, json!({"kind": "state"})).await,
            target_before
        );
        assert_eq!(
            authority(&self.http, &self.cluster, None).await,
            self.authority
        );
        v3.assert_same_image(&self.checkpoint("after_busy_recipient_install", 3).await);

        let retry = self.watch(self.candidate, "watch_install");
        self.result(self.candidate, retry).await;
        let recovered = self.successful_repair(retry, required).await;
        assert_eq!(recovered["install"]["manifest"], refused["manifest"]);
        assert_eq!(
            recovered["repair"]["resumed_from"],
            recovered["repair"]["chunks"]
        );
        v3.assert_same_image(&self.checkpoint("after_retry_install", 3).await);
        self.expect(FINAL).await;
        self.evidence
            .push(json!({"event": "owner_repair", "before": baseline,
            "busy": busy, "no_install": no_install, "after": recovered}));
        self.evidence
            .push(json!({"event": "replica_install", "before": baseline,
            "busy": refused, "after": recovered, "held_by": holder}));
        required
    }

    fn stop(&mut self) {
        for daemon in &mut self.cluster.daemons {
            daemon.0.kill().unwrap();
            daemon.0.wait().unwrap();
        }
    }

    fn reopen(&mut self, prefix: PartitionValuePrefix) {
        let identities: Vec<_> = self.writes.iter().map(|(id, _)| id.clone()).collect();
        let journals = [self.owner, self.backup].map(|node| {
            let scratch = tempfile::tempdir_in(&self.cluster.spec.root).unwrap();
            let path = scratch.path().join("imap-hc2");
            let source = self
                .cluster
                .spec
                .root
                .join(&self.cluster.spec.names[node])
                .join("imap-hc2");
            copy_member_fixture(&source, &path);
            if node == self.owner {
                hydracache_server::od7_read_closed_journal(
                    &path,
                    &fixture_imap_scope(),
                    prefix,
                    &identities,
                )
            } else {
                hydracache_server::od7_audit_closed_repaired_journal(
                    &path,
                    &fixture_imap_scope(),
                    prefix,
                    &identities,
                )
            }
            .unwrap()
        });
        let [owner, replica] = &journals;
        for field in ["prefix", "image_sha256", "rows"] {
            assert_eq!(owner[field], replica[field]);
        }
        let effects = owner["effects"].as_array().unwrap();
        let decisions = replica["decisions"].as_array().unwrap();
        assert_eq!(effects.len(), self.writes.len());
        assert_eq!(decisions.len(), self.writes.len());
        for (index, ((id, value), (effect, decision))) in self
            .writes
            .iter()
            .zip(effects.iter().zip(decisions))
            .enumerate()
        {
            for field in ["wire_id", "prefix", "request_sha256"] {
                assert_eq!(effect[field], decision[field]);
            }
            assert_eq!(effect["wire_id"], *id);
            assert_eq!(effect["prefix"]["version"], index as u64 + 1);
            assert_eq!(effect["key"], sha256_hex(&self.key));
            assert_eq!(effect["value"], sha256_hex(value));
        }
        self.evidence.push(json!({"event": "reopened_journals", "prefix": prefix,
            "owner": self.owner, "backup": self.backup, "owner_effects": owner, "replica_decisions": replica}));
    }
}

pub(super) async fn run(output: &Path) {
    assert!(output.is_absolute() && output.is_dir());
    assert!(
        output.read_dir().unwrap().next().is_none(),
        "evidence directory must be empty"
    );
    let scratch = tempfile::Builder::new()
        .prefix("od7-h2-extension-")
        .tempdir_in(output.parent().unwrap())
        .unwrap();
    let mut test = Test::start(scratch.path()).await;
    let result = AssertUnwindSafe(async {
        test.ready().await;
        test.stale_read().await;
        test.ttl().await;
        let prefix = test.repair_and_install().await;
        test.stop();
        test.reopen(prefix);
        for node in 0..3 {
            super::imap_od7_lane_process::verify_deadline_trace(&test.trace(node));
        }
    })
    .catch_unwind()
    .await;

    for node in 0..3 {
        if let Ok(trace) = fs::read(test.trace_path(node)) {
            write_new(
                &output.join(format!("member-{node}-read-trace.tsv")),
                &trace,
            );
        }
    }
    write_new(
        &output.join("extension-events.json"),
        &serde_json::to_vec_pretty(&test.evidence).unwrap(),
    );
    let mut verdict = json!({"schema_version": 1, "seed": SEED, "passed": result.is_ok()});
    for point in [
        "stale_read_metadata",
        "get_ttl",
        "owner_repair",
        "replica_install",
        "reopened_journals",
    ] {
        verdict[point] = json!(test.evidence.iter().any(|event| event["event"] == point));
    }
    write_new(
        &output.join("extension-verdict.json"),
        &serde_json::to_vec_pretty(&verdict).unwrap(),
    );
    if let Err(panic) = result {
        std::panic::resume_unwind(panic);
    }
}
