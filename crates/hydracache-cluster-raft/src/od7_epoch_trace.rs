//! Opt-in M3 evidence. No command, value, peer address or command id is printed.
use super::*;
use sha2::{Digest, Sha256};
use std::cell::Cell;
use std::fmt::Write as _;
use std::io::Write;
use std::sync::{
    atomic::{AtomicU64, Ordering},
    OnceLock,
};
use std::time::Instant;

/// Write one evidence row from one buffer. Another process can append to the
/// same log. A full write keeps its output outside the row.
pub fn write_row(row: std::fmt::Arguments<'_>) {
    let _ = std::io::stderr()
        .lock()
        .write_all(format!("{row}\n").as_bytes());
}

thread_local! { static ORIGIN: Cell<Option<&'static str>> = const {Cell::new(None)}; }

/// Label just the synchronous submission. Never carry this guard over an await.
pub fn with_origin<T>(origin: &'static str, call: impl FnOnce() -> T) -> T {
    struct Reset(Option<&'static str>);
    impl Drop for Reset {
        fn drop(&mut self) {
            ORIGIN.set(self.0);
        }
    }
    let _reset = Reset(ORIGIN.replace(Some(origin)));
    call()
}

tokio::task_local! { static PATH: &'static str; }

/// Retain the scheduling path even if Tokio moves the task to another thread.
pub async fn in_path<T>(name: &'static str, work: impl std::future::Future<Output = T>) -> T {
    PATH.scope(name, work).await
}

pub(super) fn fingerprint(data: &[u8]) -> String {
    let mut result = String::with_capacity(64);
    for byte in Sha256::digest(data).iter() {
        let _ = write!(result, "{byte:02x}");
    }
    result
}

fn run() -> Option<&'static str> {
    #[cfg(test)]
    if CAPTURE.with(|events| events.borrow().is_some()) {
        return Some("local");
    }
    static RUN: OnceLock<Option<String>> = OnceLock::new();
    RUN.get_or_init(|| {
        std::env::var("HYDRACACHE_M3_EPOCH")
            .ok()
            .filter(|v| valid(v))
    })
    .as_deref()
}
fn valid(label: &str) -> bool {
    (1..=64).contains(&label.len())
        && label
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-'))
}

pub(super) fn kind(command: &RaftMetadataCommand) -> &'static str {
    use hydracache::PrimaryRebalanceCommand;
    match command {
        RaftMetadataCommand::MemberUpsert { .. } => "member",
        RaftMetadataCommand::ClientUpsert { .. } => "client",
        RaftMetadataCommand::NodeLeft { .. } => "leave",
        RaftMetadataCommand::CommitTopology { .. } => "topology",
        RaftMetadataCommand::CommitValuePrefix(_) => "prefix",
        RaftMetadataCommand::ReplaceValueReplica(_) => "repair",
        RaftMetadataCommand::PromoteValuePartition(_) => "promote",
        RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Start { .. }) => "start",
        RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Cancel { .. }) => "cancel",
    }
}

pub(super) fn put_record(event: &'static str, data: &impl Serialize) {
    let Some(run) = run() else { return };
    #[derive(Serialize)]
    struct Row<'a, T> {
        run: &'static str,
        event: &'static str,
        data: &'a T,
    }
    let row = Row { run, event, data };
    #[cfg(test)]
    if CAPTURE_PUT.with(|capture| {
        if let Some(rows) = capture.borrow_mut().as_mut() {
            rows.push(serde_json::to_value(&row).unwrap());
            true
        } else {
            false
        }
    }) {
        return;
    }
    if let Ok(line) = serde_json::to_string(&row) {
        write_row(format_args!("HYDRACACHE_M3_PUT_RAFT {line}"));
    }
}

#[derive(Serialize)]
struct Record {
    run: &'static str,
    seq: u64,
    us: u64,
    node: u64,
    term: u64,
    leader: u64,
    role: String,
    epoch: u64,
    config: u64,
    event: &'static str,
    source: u64,
    kind: &'static str,
    hash: String,
    origin: &'static str,
    index: u64,
    entry_term: u64,
    before: u64,
    result: &'static str,
}

impl Record {
    fn new<S: RaftLogStore>(
        s: &RaftRuntimeState<S>,
        run: &'static str,
        event: &'static str,
        kind: &'static str,
        data: &[u8],
    ) -> Self {
        static CLOCK: OnceLock<Instant> = OnceLock::new();
        let r = &s.raw_node.raft;
        let epoch = s.cluster.epoch().value();
        Self {
            run,
            seq: 0,
            us: CLOCK.get_or_init(Instant::now).elapsed().as_micros() as u64,
            node: r.id,
            term: r.term,
            leader: r.leader_id,
            role: format!("{:?}", r.state),
            epoch,
            config: s.reads.configuration_index,
            event,
            source: 0,
            kind,
            hash: fingerprint(data),
            origin: "-",
            index: 0,
            entry_term: 0,
            before: epoch,
            result: "-",
        }
    }
    fn entry<S: RaftLogStore>(
        s: &RaftRuntimeState<S>,
        run: &'static str,
        event: &'static str,
        e: &Entry,
    ) -> Self {
        let name = match e.get_entry_type() {
            EntryType::EntryConfChange => "conf",
            EntryType::EntryConfChangeV2 => "conf_v2",
            EntryType::EntryNormal if e.data.is_empty() => "empty",
            EntryType::EntryNormal => decode_envelope(&e.data)
                .map(|a| kind(&a.command))
                .unwrap_or("unknown"),
        };
        let mut row = Self::new(s, run, event, name, &e.data);
        row.index = e.index;
        row.entry_term = e.term;
        row
    }
    fn emit(mut self, result: &'static str) {
        static SEQ: AtomicU64 = AtomicU64::new(1);
        self.seq = SEQ.fetch_add(1, Ordering::Relaxed);
        self.result = result;
        #[cfg(test)]
        if CAPTURE.with(|events| {
            if let Some(rows) = events.borrow_mut().as_mut() {
                rows.push(serde_json::to_value(&self).unwrap());
                return true;
            }
            false
        }) {
            return;
        }
        if let Ok(line) = serde_json::to_string(&self) {
            write_row(format_args!("HYDRACACHE_M3_EPOCH {line}"));
        }
    }
}

// Capture role, leader and term before step. Only a leader advancing the log by
// this exact number can assign slots. The reader also checks persisted bytes.
pub(super) struct Proposal {
    last: u64,
    rows: Vec<Record>,
}
impl Proposal {
    fn submit<S: RaftLogStore>(
        s: &RaftRuntimeState<S>,
        mut row: Record,
        origin: &'static str,
    ) -> Self {
        row.origin = match (PATH.try_with(|v| *v).ok(), origin) {
            (Some("automatic"), "backup_replace") => "automatic_backup_replace",
            (Some("automatic"), "same_node_repair") => "automatic_same_node_repair",
            (Some("evacuation"), "drain_start") => "evacuation_start",
            _ if valid(origin) => origin,
            _ => "unknown",
        };
        row.source = row.node;
        Self {
            last: s.raw_node.raft.raft_log.last_index(),
            rows: vec![row],
        }
    }
    pub(super) fn local<S: RaftLogStore>(
        s: &RaftRuntimeState<S>,
        env: &RaftMetadataCommandEnvelope,
    ) -> Option<Self> {
        let id = run()?;
        let name = kind(&env.command);
        let row = Record::new(s, id, "submit", name, &encode_envelope(env));
        let origin = ORIGIN.get().unwrap_or(match name {
            "leave" => "membership_leave",
            "member" => "join_member",
            "client" => "join_client",
            "prefix" => "value_prefix",
            _ => "metadata",
        });
        Some(Self::submit(s, row, origin))
    }
    pub(super) fn config<S: RaftLogStore>(
        s: &RaftRuntimeState<S>,
        change: &ConfChange,
        origin: &'static str,
    ) -> Option<Self> {
        let id = run()?;
        let row = Record::new(s, id, "submit", "conf", &change.write_to_bytes().ok()?);
        Some(Self::submit(s, row, origin))
    }
    pub(super) fn incoming<S: RaftLogStore>(
        s: &RaftRuntimeState<S>,
        msg: &RaftMessage,
    ) -> Option<Self> {
        if msg.get_msg_type() != MessageType::MsgPropose {
            return None;
        }
        let id = run()?;
        let rows = msg
            .entries
            .iter()
            .map(|e| {
                let mut row = Record::entry(s, id, "receive", e);
                row.source = msg.from;
                row.index = 0;
                row.entry_term = 0;
                row
            })
            .collect();
        Some(Self {
            last: s.raw_node.raft.raft_log.last_index(),
            rows,
        })
    }
    pub(super) fn duplicate(self) {
        for row in self.rows {
            row.emit("duplicate");
        }
    }
    pub(super) fn finish<S: RaftLogStore>(self, s: &RaftRuntimeState<S>, ok: bool) {
        let now = s.raw_node.raft.raft_log.last_index();
        let grew = now.checked_sub(self.last) == Some(self.rows.len() as u64);
        for (i, mut row) in self.rows.into_iter().enumerate() {
            let status = if !ok {
                "rejected"
            } else if row.role == "Leader" && grew && row.term == s.raw_node.raft.term {
                row.index = self.last + 1 + i as u64;
                row.entry_term = row.term;
                "assigned"
            } else if row.role == "Follower" && row.leader != 0 && now == self.last {
                "forwarded"
            } else {
                "unassigned"
            };
            row.emit(status);
        }
    }
}

pub(super) fn append<S: RaftLogStore>(s: &RaftRuntimeState<S>, entries: &[Entry]) {
    if let Some(id) = run() {
        for e in entries {
            Record::entry(s, id, "append", e).emit("persisted");
        }
    }
}
pub(super) fn snapshot<S: RaftLogStore>(s: &RaftRuntimeState<S>, snap: &Snapshot) {
    if let Some(id) = run() {
        let mut row = Record::new(s, id, "snapshot", "unknown", &snap.data);
        row.index = snap.get_metadata().index;
        row.entry_term = snap.get_metadata().term;
        row.emit("installed");
    }
}
pub(super) struct Apply {
    row: Record,
    duplicate: bool,
    prefix: Option<(
        hydracache::PartitionValuePrefix,
        Option<hydracache::PartitionValuePrefix>,
    )>,
    configuration: Option<raft::eraftpb::ConfState>,
}
impl Apply {
    pub(super) fn start<S: RaftLogStore>(s: &RaftRuntimeState<S>, e: &Entry) -> Option<Self> {
        let row = Record::entry(s, run()?, "apply", e);
        let envelope = (e.get_entry_type() == EntryType::EntryNormal && !e.data.is_empty())
            .then(|| decode_envelope(&e.data).ok())
            .flatten();
        let duplicate = envelope
            .as_ref()
            .is_some_and(|env| s.applied_command_ids.contains(&env.command_id));
        let prefix = envelope.and_then(|env| match env.command {
            RaftMetadataCommand::CommitValuePrefix(prefix) => {
                Some((prefix, s.value_prefixes.get(&prefix.partition).copied()))
            }
            _ => None,
        });
        let configuration = matches!(
            e.get_entry_type(),
            EntryType::EntryConfChange | EntryType::EntryConfChangeV2
        )
        .then(|| s.raw_node.raft.prs().conf().to_conf_state());
        Some(Self {
            row,
            duplicate,
            prefix,
            configuration,
        })
    }
    pub(super) fn finish<S: RaftLogStore>(self, s: &RaftRuntimeState<S>) {
        let mut row = self.row;
        if let Some((prefix, before)) = self.prefix {
            let after = s.value_prefixes.get(&prefix.partition).copied();
            put_record(
                "effect",
                &serde_json::json!({
                    "node": row.node, "term": row.term, "leader": row.leader,
                    "entry_term": row.entry_term, "index": row.index, "entry_sha256": row.hash,
                    "epoch_before": row.before, "epoch_after": s.cluster.epoch().value(),
                    "configuration_index": s.reads.configuration_index,
                    "proposal": prefix, "before": before, "after": after,
                    "result": effect_result(prefix, before, after, self.duplicate),
                }),
            );
        }
        if let Some(before) = self.configuration {
            let after = s.raw_node.raft.prs().conf().to_conf_state();
            let voter =
                |node| after.voters.contains(&node) || after.voters_outgoing.contains(&node);
            put_record(
                "configuration",
                &serde_json::json!({
                    "node": row.node, "term": row.term, "leader": row.leader,
                    "entry_term": row.entry_term, "epoch": row.epoch,
                    "previous_configuration_index": row.config, "configuration_index": s.reads.configuration_index,
                "index": row.index, "kind": row.kind,
                    "before": {"voters": before.voters, "outgoing": before.voters_outgoing, "learners": before.learners, "learners_next": before.learners_next, "auto_leave": before.auto_leave},
                    "after": {"voters": after.voters, "outgoing": after.voters_outgoing, "learners": after.learners, "learners_next": after.learners_next, "auto_leave": after.auto_leave},
                    "joint": !after.voters_outgoing.is_empty(),
                    "leader_is_voter": voter(row.leader), "local_is_voter": voter(row.node),
                }),
            );
        }
        row.config = s.reads.configuration_index;
        row.epoch = s.cluster.epoch().value();
        let result = match row.kind {
            "empty" => "empty",
            "conf" | "conf_v2" => "config",
            _ if self.duplicate => "duplicate",
            _ if row.before != row.epoch => "changed",
            _ => "unchanged",
        };
        row.emit(result);
    }
}

fn effect_result(
    proposal: hydracache::PartitionValuePrefix,
    before: Option<hydracache::PartitionValuePrefix>,
    after: Option<hydracache::PartitionValuePrefix>,
    duplicate_command: bool,
) -> &'static str {
    if before != after && after == Some(proposal) && read_index::follows_prefix(proposal, before) {
        "effective"
    } else if duplicate_command || before == Some(proposal) {
        "duplicate"
    } else {
        "ineffective"
    }
}
#[cfg(test)]
thread_local! {
    static CAPTURE: std::cell::RefCell<Option<Vec<serde_json::Value>>> = const {std::cell::RefCell::new(None)};
    static CAPTURE_PUT: std::cell::RefCell<Option<Vec<serde_json::Value>>> = const {std::cell::RefCell::new(None)};
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn plan027_effect_rows_distinguish_effective_duplicate_and_ineffective() {
        let runtime = RaftMetadataRuntime::single_node("plan027", 1).unwrap();
        runtime
            .join_member(ClusterCandidate::member("member"))
            .await
            .unwrap();
        let epoch = runtime.metadata_snapshot().epoch;
        let prefix = hydracache::PartitionValuePrefix {
            partition: hydracache::PartitionId::new(1),
            epoch,
            version: 1,
            previous: [0; 32],
            digest: [1; 32],
        };
        let ineffective = hydracache::PartitionValuePrefix {
            version: 2,
            previous: [2; 32],
            digest: [3; 32],
            ..prefix
        };
        CAPTURE.set(Some(vec![]));
        CAPTURE_PUT.set(Some(vec![]));
        runtime.propose_value_prefix(prefix).unwrap();
        {
            // Replay the same envelope at a distinct committed index.
            let mut state = runtime.raft.lock().unwrap();
            let envelope = state.commands.last().unwrap().clone();
            state
                .raw_node
                .propose(vec![], encode_envelope(&envelope))
                .unwrap();
            state.drain_ready().unwrap();
        }
        runtime.propose_value_prefix(ineffective).unwrap();
        let rows = CAPTURE_PUT.take().unwrap();
        let _ = CAPTURE.take();
        assert_eq!(rows.len(), 3);
        let expected = serde_json::to_value(prefix).unwrap();
        for (row, result) in rows.iter().zip(["effective", "duplicate", "ineffective"]) {
            assert_eq!(row["event"], "effect");
            assert_eq!(row["data"]["result"], result);
            assert_eq!(row["data"]["epoch_before"], row["data"]["epoch_after"]);
            assert_eq!(row["data"]["after"], expected);
            assert!(row["data"]["entry_term"].as_u64().unwrap() > 0);
        }
        assert!(rows[0]["data"]["before"].is_null());
        assert_eq!(rows[1]["data"]["before"], expected);
        assert_eq!(rows[2]["data"]["before"], expected);
        for pair in rows.windows(2) {
            assert_eq!(
                pair[0]["data"]["index"].as_u64().unwrap() + 1,
                pair[1]["data"]["index"].as_u64().unwrap()
            );
        }
    }
    #[tokio::test]
    async fn plan014_local_rejection_and_duplicates_are_not_epoch_publications() {
        let runtime = RaftMetadataRuntime::single_node("plan014", 1).unwrap();
        let member =
            || ClusterCandidate::member("diagnostic-member").generation(ClusterGeneration::new(1));
        CAPTURE.set(Some(vec![]));
        runtime.fail_next_proposal_for_test();
        assert!(runtime.join_member(member()).await.is_err());
        runtime.join_member(member()).await.unwrap();
        {
            let mut s = runtime.raft.lock().unwrap();
            let envelope = s.commands.last().unwrap().clone();
            assert_eq!(
                s.commit_command(envelope.clone()).unwrap().status,
                RaftCommandStatus::Duplicate
            );
            // A second log position carrying the same bytes is distinct from
            // short-circuiting the second local submission above.
            s.raw_node
                .propose(vec![], encode_envelope(&envelope))
                .unwrap();
            s.drain_ready().unwrap();
        }
        let events = CAPTURE.take().unwrap();
        let results: Vec<_> = events
            .iter()
            .map(|row| row["result"].as_str().unwrap())
            .collect();
        assert_eq!(
            results,
            [
                "rejected",
                "assigned",
                "persisted",
                "changed",
                "duplicate",
                "persisted",
                "duplicate"
            ]
        );
        assert!(events.iter().all(|row| row["hash"] == events[0]["hash"]
            && row["kind"] == "member"
            && !row.to_string().contains("diagnostic-member")));
        assert_eq!(events[0]["index"], 0);
        assert_eq!(events[1]["index"], events[3]["index"]);
        assert_eq!(events[3]["before"], 0);
        assert_eq!(events[3]["epoch"], 1);
        assert_eq!(events[4]["index"], 0);
        assert_eq!(events[6]["event"], "apply");
        assert_eq!(
            events[6]["index"].as_u64().unwrap(),
            events[3]["index"].as_u64().unwrap() + 1
        );
        assert_eq!(events[6]["before"], events[6]["epoch"]);
    }
    #[test]
    fn plan014_origin_is_scoped_even_on_early_exit() {
        assert_eq!(ORIGIN.get(), None);
        with_origin("outer", || {
            assert_eq!(ORIGIN.get(), Some("outer"));
            let inner: Result<(), ()> = with_origin("inner", || {
                assert_eq!(ORIGIN.get(), Some("inner"));
                Err(())
            });
            assert!(inner.is_err());
            assert_eq!(ORIGIN.get(), Some("outer"));
        });
        assert_eq!(ORIGIN.get(), None);
        for bad in ["", "a/b", "a b", "a.b", "a\nb", &"x".repeat(65)] {
            assert!(!valid(bad));
        }
        assert!(valid("m3_0-2"));
    }
}
