use std::collections::{BTreeMap, BTreeSet};
use std::fs::File;
use std::io::{self, BufRead, BufReader};
use std::path::{Component, Path};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use super::read_index_trace::{confirmation::Prefix, prefix_follows, ServerRow};

/// The registration for new clean runs with writer progress and GET receipts.
/// Archived per-call fixtures are handled by their existing validator.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub(super) enum HistoryProfile {
    #[serde(rename = "plan027-6-v1")]
    V1,
    #[serde(rename = "plan027-6-v2")]
    V2,
}

impl HistoryProfile {
    pub(super) fn register(self, mut registration: Value) -> Value {
        registration["history_profile"] = json!(self);
        registration
    }
}

#[test]
fn plan027_history_profile_requires_an_explicit_supported_registration() {
    #[derive(Debug, Deserialize)]
    struct Registration {
        history_profile: HistoryProfile,
        forward_profile: String,
    }

    let registration = HistoryProfile::V1.register(json!({"forward_profile":"plan027-b33c"}));
    let decoded: Registration = serde_json::from_value(registration.clone()).unwrap();
    assert_eq!(decoded.history_profile, HistoryProfile::V1);
    assert_eq!(decoded.forward_profile, "plan027-b33c");
    for field in ["history_profile", "forward_profile"] {
        let mut missing = registration.clone();
        assert!(missing.as_object_mut().unwrap().remove(field).is_some());
        assert!(
            serde_json::from_value::<Registration>(missing).is_err(),
            "{field}"
        );
    }
    let mut unknown = registration;
    unknown["history_profile"] = json!("future");
    assert!(serde_json::from_value::<Registration>(unknown).is_err());
}

pub(super) struct Registration {
    pub(super) profile: HistoryProfile,
    pub(super) members: [String; 3],
    pub(super) run: String,
    pub(super) forward: bool,
    pub(super) partitions: Vec<PartitionHistory>,
    pub(super) fixture: Value,
    pub(super) writer_attempts: [Option<u64>; 2],
}

impl Registration {
    pub(super) fn read(root: &Path) -> io::Result<Self> {
        let mut registration = Self::read_timeline(root)?;
        if registration.profile == HistoryProfile::V2 {
            registration.load_terminal_cuts(root)?;
        }
        Ok(registration)
    }

    pub(super) fn read_timeline(root: &Path) -> io::Result<Self> {
        Self::from_timeline(BufReader::new(File::open(root.join("timeline.jsonl"))?))
    }

    pub(super) fn load_terminal_cuts(&mut self, root: &Path) -> io::Result<()> {
        let cuts = super::clean_audit::read_evidence::terminal_cuts(root)?;
        for partition in &mut self.partitions {
            partition.terminal = cuts
                .get(&partition.seed.partition)
                .and_then(|cut| checkpoint_prefix(cut, partition.seed.partition));
        }
        Ok(())
    }

    fn from_timeline(reader: impl BufRead) -> io::Result<Self> {
        let invalid = |message| io::Error::new(io::ErrorKind::InvalidData, message);
        let mut registration = None;
        let mut run = None;
        let mut fixture = None;
        let mut final_checkpoints = BTreeMap::new();
        let mut writer_attempts = [None; 2];
        for line in reader.lines() {
            let row: Value = serde_json::from_str(&line?)?;
            let data = &row["data"];
            match row["stage"].as_str() {
                Some("registration") if registration.replace(data.clone()).is_some() => {
                    return Err(invalid("duplicate M3 history registration"))
                }
                Some("raft_trace_run") if run.replace(data["run"].clone()).is_some() => {
                    return Err(invalid("duplicate M3 Raft run"))
                }
                Some("clean_fixture") if fixture.replace(data.clone()).is_some() => {
                    return Err(invalid("duplicate M3 seed checkpoints"))
                }
                Some("writer_complete") => {
                    let slot = data["writer_slot"]
                        .as_u64()
                        .filter(|slot| (1..=2).contains(slot))
                        .ok_or_else(|| invalid("invalid M3 completed writer slot"))?;
                    let attempts: u64 = serde_json::from_value(data["attempts"].clone())?;
                    if writer_attempts[slot as usize - 1]
                        .replace(attempts)
                        .is_some()
                    {
                        return Err(invalid("duplicate M3 writer completion"));
                    }
                }
                Some("post_drain_verified") => {
                    let partition: u32 = serde_json::from_value(data["partition"].clone())?;
                    let checkpoint = data
                        .get("checkpoint")
                        .unwrap_or(&data["receipt"]["checkpoint"]);
                    if final_checkpoints
                        .insert(partition, checkpoint.clone())
                        .is_some()
                    {
                        return Err(invalid("duplicate M3 final checkpoint"));
                    }
                }
                _ => {}
            }
        }
        let registration =
            registration.ok_or_else(|| invalid("missing M3 history registration"))?;
        let profile =
            serde_json::from_value(registration["history_profile"].clone()).map_err(|error| {
                io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("invalid M3 history_profile: {error}"),
                )
            })?;
        if profile == HistoryProfile::V2 && registration["mode"] != "clean" {
            return Err(invalid("new M3 history requires a clean run"));
        }
        let writers: usize = serde_json::from_value(registration["writers"].clone())?;
        if writers > writer_attempts.len()
            || writer_attempts
                .iter()
                .enumerate()
                .any(|(slot, count)| count.is_some() != (slot < writers))
        {
            return Err(invalid("missing or unexpected M3 writer completion"));
        }
        let forward = match registration["forward_profile"].as_str() {
            Some("direct") => false,
            Some("plan027-b33c") => true,
            _ => return Err(invalid("invalid M3 forward_profile")),
        };
        let members: [String; 3] = serde_json::from_value(registration["members"].clone())?;
        if members.iter().collect::<BTreeSet<_>>().len() != members.len()
            || !members.iter().all(|member| {
                let mut components = Path::new(member).components();
                member.starts_with("member-")
                    && matches!(components.next(), Some(Component::Normal(_)))
                    && components.next().is_none()
            })
        {
            return Err(invalid("invalid M3 history member roster"));
        }
        let run = run
            .and_then(|run| run.as_str().map(str::to_owned))
            .filter(|run| !run.is_empty())
            .ok_or_else(|| invalid("missing M3 Raft run"))?;
        let fixture = fixture.ok_or_else(|| invalid("missing M3 seed checkpoints"))?;
        let writers = fixture["writers"]
            .as_array()
            .filter(|writers| writers.len() == 2)
            .ok_or_else(|| invalid("missing M3 writer seed checkpoints"))?;
        let partitions = [
            &fixture["copy"],
            &fixture["ranking"],
            &writers[0],
            &writers[1],
        ]
        .into_iter()
        .map(|seed| {
            let partition: u32 = serde_json::from_value(seed["partition"].clone())?;
            let read = |checkpoint: &Value, stage: &str| {
                checkpoint_prefix(checkpoint, partition).ok_or_else(|| {
                    io::Error::new(
                        io::ErrorKind::InvalidData,
                        format!(
                            "invalid or missing M3 {stage} certificate for partition {partition}"
                        ),
                    )
                })
            };
            Ok(PartitionHistory {
                seed: read(&seed["checkpoint"], "seed")?,
                terminal: final_checkpoints
                    .get(&partition)
                    .and_then(|checkpoint| checkpoint_prefix(checkpoint, partition)),
            })
        })
        .collect::<io::Result<_>>()?;
        Ok(Self {
            profile,
            members,
            run,
            forward,
            partitions,
            fixture,
            writer_attempts,
        })
    }
    pub(super) fn successful_puts(&self, root: &Path) -> io::Result<Vec<SuccessfulPut>> {
        let mut successful = Vec::new();
        for (slot, &attempts) in (1..=2).zip(&self.writer_attempts) {
            let Some(attempts) = attempts else { continue };
            let file = File::open(root.join(format!("writer-{slot}.jsonl")))?;
            let invalid = |reason| {
                io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("M3 writer {slot}: {reason}"),
                )
            };
            let mut rows = 0;
            let mut seen = BTreeSet::new();
            for line in BufReader::new(file).lines() {
                rows += 1;
                let row: Value = serde_json::from_str(&line?)?;
                if row["seq"] != rows || row["writer_slot"] != slot {
                    return Err(invalid("invalid attempt sequence"));
                }
                let Some(outcome) = row["outcome"].as_str() else {
                    return Err(invalid("missing attempt outcome"));
                };
                if outcome == "applied" {
                    let generation = row["connection_generation"]
                        .as_u64()
                        .filter(|&generation| generation == super::writer_generation(slot))
                        .ok_or_else(|| invalid("invalid successful PUT generation"))?;
                    let correlation = row["correlation"]
                        .as_u64()
                        .filter(|&correlation| correlation != 0 && seen.insert(correlation))
                        .ok_or_else(|| invalid("invalid successful PUT correlation"))?;
                    let partition: u32 = serde_json::from_value(row["partition"].clone())?;
                    let value_sha256 = row["value_sha256"]
                        .as_str()
                        .ok_or_else(|| invalid("missing successful PUT value SHA-256"))?
                        .to_owned();
                    successful.push(SuccessfulPut {
                        id: (generation, correlation),
                        slot,
                        seq: rows,
                        partition,
                        value_sha256,
                    });
                }
            }
            if rows != attempts {
                return Err(invalid("attempt count differs from completion"));
            }
        }
        Ok(successful)
    }
}

#[derive(Debug)]
pub(super) struct SuccessfulPut {
    pub(super) id: (u64, u64),
    pub(super) slot: u8,
    pub(super) seq: u64,
    pub(super) partition: u32,
    pub(super) value_sha256: String,
}

pub(super) fn checkpoint_prefix(checkpoint: &Value, partition: u32) -> Option<Prefix> {
    let [first, second] = checkpoint["digests"].as_array()?.as_slice() else {
        return None;
    };
    let prefix = Prefix::deserialize(&first["prefix"]).ok()?;
    (prefix.partition == partition && Prefix::deserialize(&second["prefix"]).ok()? == prefix)
        .then_some(prefix)
}

pub(super) struct HistoryInput<'a> {
    pub(super) run: &'a str,
    pub(super) nodes: [u64; 3],
    pub(super) partitions: &'a [PartitionHistory],
    pub(super) successful_puts: &'a [PutBounds],
}

#[derive(Clone, Copy)]
pub(super) struct PartitionHistory {
    pub(super) seed: Prefix,
    pub(super) terminal: Option<Prefix>,
}

#[derive(Clone, Copy)]
pub(super) struct PutBounds {
    pub(super) prefix: Prefix,
    pub(super) member_slot: u8,
    pub(super) line: usize,
    pub(super) proof: u64,
    pub(super) decision: u64,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub(super) struct EntryKey {
    pub(super) index: u64,
    pub(super) entry_term: u64,
    #[serde(alias = "hash", deserialize_with = "entry_hash")]
    pub(super) entry_sha256: [u8; 32],
}

fn entry_hash<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<[u8; 32], D::Error> {
    use serde::de::Error;

    let hex = String::deserialize(deserializer)?;
    if hex.len() != 64 || !hex.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return Err(D::Error::custom("expected a SHA-256 entry hash"));
    }
    let mut bytes = [0; 32];
    for (i, byte) in bytes.iter_mut().enumerate() {
        *byte = u8::from_str_radix(&hex[2 * i..2 * i + 2], 16).map_err(D::Error::custom)?;
    }
    Ok(bytes)
}

#[derive(Clone, Copy, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Kind {
    Empty,
    Conf,
    ConfV2,
    Member,
    Client,
    Leave,
    Topology,
    Prefix,
    Repair,
    Promote,
    Start,
    Cancel,
}

#[derive(Clone, Copy, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
enum EpochResult {
    Empty,
    Config,
    Changed,
    Unchanged,
    Duplicate,
}

#[derive(Deserialize, Eq, PartialEq)]
struct Apply {
    #[serde(flatten)]
    entry: EntryKey,
    #[serde(rename = "before")]
    epoch_before: u64,
    #[serde(rename = "epoch")]
    epoch_after: u64,
    #[serde(rename = "config")]
    configuration_index: u64,
    kind: Kind,
    result: EpochResult,
}

#[derive(Clone, Copy, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum ApplyResult {
    Effective,
    Duplicate,
    Ineffective,
}

#[derive(Deserialize, Eq, PartialEq, Serialize)]
struct AppliedPrefix {
    #[serde(flatten)]
    entry: EntryKey,
    epoch_before: u64,
    epoch_after: u64,
    configuration_index: u64,
    proposal: Prefix,
    #[serde(deserialize_with = "required_prefix")]
    before: Option<Prefix>,
    #[serde(deserialize_with = "required_prefix")]
    after: Option<Prefix>,
    result: ApplyResult,
}

fn required_prefix<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<Prefix>, D::Error> {
    Option::deserialize(deserializer)
}

type SeenCommands = BTreeSet<(u32, [u8; 32])>;

struct Located<T> {
    member_slot: u8,
    line: usize,
    data: T,
}

impl<T> Located<T> {
    fn error(&self, reason: &str, index: u64) -> Value {
        json!({"error":reason, "member_slot":self.member_slot, "line":self.line, "index":index})
    }
}

fn decode<T: serde::de::DeserializeOwned>(
    input: &HistoryInput<'_>,
    row: &ServerRow<Value>,
    data: &Value,
    event: &str,
) -> Result<Located<T>, Value> {
    let fail = |reason| json!({"error":reason, "member_slot":row.member_slot, "line":row.line, "index":data["index"]});
    if input.run.is_empty() || row.record["run"] != input.run {
        return Err(fail("history_run_mismatch"));
    }
    if data["node"]
        .as_u64()
        .zip(input.nodes.get(usize::from(row.member_slot)))
        .is_none_or(|(node, expected)| node != *expected || node == 0)
    {
        return Err(fail("history_node_mismatch"));
    }
    if row.record["event"] != event {
        return Err(fail("history_unexpected_raft_event"));
    }
    let data = T::deserialize(data).map_err(|error| {
        let mut failure = fail("history_invalid_raft_row");
        failure["detail"] = json!(error.to_string());
        failure
    })?;
    Ok(Located {
        member_slot: row.member_slot,
        line: row.line,
        data,
    })
}

impl Apply {
    fn validate(&self, prior: Position, row: &Located<Self>) -> Result<(), Value> {
        let index = self.entry.index;
        let current = Position::from(row);
        current.check_after(prior, row)?;
        if prior.index.checked_add(1) != Some(index) {
            return Err(row.error("history_apply_index_gap", index));
        }
        let configuration = matches!(self.kind, Kind::Conf | Kind::ConfV2);
        if self.configuration_index > index
            || (configuration && self.configuration_index != index)
            || (!configuration && self.configuration_index == index)
        {
            return Err(row.error("history_invalid_configuration_transition", index));
        }
        let changes_epoch = match (self.kind, self.result) {
            (Kind::Empty, EpochResult::Empty)
            | (Kind::Conf | Kind::ConfV2, EpochResult::Config) => false,
            (Kind::Prefix, EpochResult::Unchanged | EpochResult::Duplicate) => false,
            (Kind::Prefix, _) => {
                return Err(row.error("history_invalid_prefix_epoch_result", index))
            }
            (Kind::Empty | Kind::Conf | Kind::ConfV2, _) => {
                return Err(row.error("history_invalid_epoch_result", index))
            }
            (_, EpochResult::Changed) => true,
            (_, EpochResult::Unchanged | EpochResult::Duplicate) => false,
            _ => return Err(row.error("history_invalid_epoch_result", index)),
        };
        if (changes_epoch && self.epoch_before.checked_add(1) != Some(self.epoch_after))
            || (!changes_epoch && self.epoch_after != self.epoch_before)
        {
            return Err(row.error("history_invalid_epoch_transition", index));
        }
        if prior.index != 0 && prior.epoch != self.epoch_before {
            return Err(row.error("history_epoch_discontinuity", index));
        }
        if !configuration && prior.configuration != self.configuration_index {
            return Err(row.error("history_invalid_configuration_transition", index));
        }
        Ok(())
    }
}

#[derive(Clone, Copy, Default)]
struct Position {
    index: u64,
    term: u64,
    epoch: u64,
    configuration: u64,
    line: usize,
}

impl From<&Located<Apply>> for Position {
    fn from(row: &Located<Apply>) -> Self {
        Self {
            index: row.data.entry.index,
            term: row.data.entry.entry_term,
            epoch: row.data.epoch_after,
            configuration: row.data.configuration_index,
            line: row.line,
        }
    }
}

impl Position {
    fn check_after(self, prior: Self, row: &Located<impl Sized>) -> Result<(), Value> {
        if self.index == 0 || self.term == 0 {
            return Err(row.error("history_invalid_entry_position", self.index));
        }
        if self.index <= prior.index || self.line <= prior.line {
            return Err(row.error("history_apply_index_order", self.index));
        }
        if self.term < prior.term {
            return Err(row.error("history_entry_term_regression", self.index));
        }
        Ok(())
    }
}

#[derive(Deserialize)]
struct Snapshot {
    #[serde(flatten)]
    entry: EntryKey,
    epoch: u64,
    config: u64,
    result: String,
}

impl AppliedPrefix {
    fn check_apply(&self, row: &Located<Self>, apply: &Located<Apply>) -> Result<(), Value> {
        let index = self.entry.index;
        if self.entry != apply.data.entry {
            return Err(row.error("history_epoch_effect_entry_mismatch", index));
        }
        if self.epoch_before != apply.data.epoch_before
            || self.epoch_after != apply.data.epoch_after
            || self.configuration_index != apply.data.configuration_index
        {
            return Err(row.error("history_epoch_effect_cut_mismatch", index));
        }
        Ok(())
    }

    fn result(
        &self,
        row: &Located<Self>,
        apply: &Apply,
        partition: &PartitionHistory,
        predecessor: Option<Prefix>,
        earlier_commands: &mut SeenCommands,
    ) -> Result<ApplyResult, Value> {
        let index = self.entry.index;
        let error = |reason| {
            let mut error = row.error(reason, index);
            error["partition"] = json!(self.proposal.partition);
            error["version"] = json!(self.proposal.version);
            error
        };
        if predecessor.is_none() && self.before.is_some() {
            return Err(error("history_transition_before_seed"));
        }
        if self.before != predecessor {
            return Err(error("history_predecessor_mismatch"));
        }

        let follows = prefix_follows(self.proposal, predecessor);
        let epoch_allows = self.proposal.epoch == apply.epoch_before;
        if self.before != self.after {
            if !follows {
                return Err(error("history_invalid_prefix_successor"));
            }
            if !epoch_allows {
                return Err(error("history_prefix_epoch_forbidden"));
            }
            if apply.result != EpochResult::Unchanged {
                return Err(error("history_invalid_prefix_epoch_result"));
            }
        }
        // Raft assigns prefix command IDs from partition and digest.
        let duplicate = !earlier_commands.insert((self.proposal.partition, self.proposal.digest));
        if duplicate != (apply.result == EpochResult::Duplicate) {
            return Err(error("history_inconsistent_duplicate_command"));
        }
        let effective = !duplicate && follows && epoch_allows;
        let expected_after = if effective {
            Some(self.proposal)
        } else {
            predecessor
        };
        if self.after != expected_after {
            return Err(error("history_invalid_prefix_transition"));
        }
        if effective && predecessor.is_none() && self.proposal != partition.seed {
            return Err(error("history_seed_certificate_mismatch"));
        }
        let result = if effective {
            ApplyResult::Effective
        } else if duplicate || self.before == Some(self.proposal) {
            ApplyResult::Duplicate
        } else {
            ApplyResult::Ineffective
        };
        if self.result != result {
            return Err(error("history_invalid_put_raft_result"));
        }
        Ok(result)
    }
}

type Applies = BTreeMap<(u8, u64), Located<Apply>>;

struct AppliedHistory {
    applies: Applies,
    canonical: BTreeMap<u64, (u8, u64)>,
    snapshots: BTreeMap<(u8, u64), Located<Snapshot>>,
    tails: [u64; 3],
}

fn index_applies(
    input: &HistoryInput<'_>,
    rows: &[ServerRow<Value>],
) -> Result<AppliedHistory, Value> {
    let mut applies = Applies::new();
    let mut snapshots = BTreeMap::new();
    // The clean fixture starts all members with fresh Raft stores.
    let mut previous = [Position::default(); 3];
    for source in rows {
        if source.record["event"] == "snapshot" {
            let row: Located<Snapshot> = decode(input, source, &source.record, "snapshot")?;
            let slot = usize::from(row.member_slot);
            let position = Position {
                index: row.data.entry.index,
                term: row.data.entry.entry_term,
                epoch: row.data.epoch,
                configuration: row.data.config,
                line: row.line,
            };
            position.check_after(previous[slot], &row)?;
            if row.data.result != "installed"
                || position.configuration != position.index
                || position.epoch < previous[slot].epoch
            {
                return Err(row.error("history_invalid_snapshot", position.index));
            }
            previous[slot] = position;
            snapshots.insert((row.member_slot, position.index), row);
            continue;
        }
        let row: Located<Apply> = decode(input, source, &source.record, "apply")?;
        let slot = usize::from(row.member_slot);
        row.data.validate(previous[slot], &row)?;
        let key = (row.member_slot, row.data.entry.index);
        previous[slot] = Position::from(&row);
        applies.insert(key, row);
    }
    let tails = previous.map(|position| position.index);
    for (slot, tail) in tails.iter().enumerate() {
        if *tail == 0 {
            return Err(json!({"error":"history_member_missing_applies", "member_slot":slot}));
        }
    }
    let mut canonical = BTreeMap::new();
    for (&(slot, index), row) in &applies {
        let first = &applies[canonical.entry(index).or_insert((slot, index))];
        // An installed snapshot resets the local configuration index to its
        // boundary. Each member's configuration was checked in log order above.
        if first.data.entry != row.data.entry
            || first.data.kind != row.data.kind
            || first.data.result != row.data.result
            || first.data.epoch_before != row.data.epoch_before
            || first.data.epoch_after != row.data.epoch_after
        {
            return Err(row.error("history_replica_apply_mismatch", index));
        }
    }
    let mut prior = Position::default();
    for (&index, key) in &canonical {
        let row = &applies[key];
        if prior.index.checked_add(1) != Some(index) {
            return Err(row.error("history_apply_index_gap", index));
        }
        if prior.index != 0 && prior.epoch != row.data.epoch_before {
            return Err(row.error("history_epoch_discontinuity", index));
        }
        if row.data.entry.entry_term < prior.term {
            return Err(row.error("history_entry_term_regression", index));
        }
        prior = Position::from(row);
    }
    for (&(_, index), row) in &snapshots {
        let Some(key) = canonical.get(&index) else {
            return Err(row.error("history_snapshot_without_replica_apply", index));
        };
        let witness = &applies[key].data;
        if row.data.entry.entry_term != witness.entry.entry_term
            || row.data.epoch != witness.epoch_after
        {
            return Err(row.error("history_snapshot_cut_mismatch", index));
        }
    }
    Ok(AppliedHistory {
        applies,
        canonical,
        snapshots,
        tails,
    })
}

fn index_effects(
    input: &HistoryInput<'_>,
    rows: &[ServerRow<Value>],
    indexed: &AppliedHistory,
) -> Result<BTreeMap<(u8, u64), Located<AppliedPrefix>>, Value> {
    let applies = &indexed.applies;
    let mut effects = BTreeMap::new();
    for source in rows {
        let row: Located<AppliedPrefix> = decode(input, source, &source.record["data"], "effect")?;
        let index = row.data.entry.index;
        let key = (row.member_slot, index);
        let apply = applies
            .get(&key)
            .filter(|apply| apply.data.kind == Kind::Prefix)
            .ok_or_else(|| row.error("history_effect_without_prefix_apply", index))?;
        row.data.check_apply(&row, apply)?;
        let prior_apply_line = applies
            .range((row.member_slot, 0)..key)
            .next_back()
            .map(|(_, apply)| apply.line);
        let prior_snapshot_line = indexed
            .snapshots
            .range((row.member_slot, 0)..key)
            .next_back()
            .map(|(_, snapshot)| snapshot.line);
        if row.line >= apply.line
            || prior_apply_line
                .max(prior_snapshot_line)
                .is_some_and(|line| row.line <= line)
        {
            return Err(row.error("history_effect_log_order", index));
        }
        if effects.contains_key(&key) {
            return Err(row.error("history_repeated_put_raft_effect", index));
        }
        effects.insert(key, row);
    }
    for (key, row) in applies {
        if row.data.kind == Kind::Prefix && !effects.contains_key(key) {
            return Err(row.error("history_missing_put_raft_effect", row.data.entry.index));
        }
    }
    let mut canonical = BTreeMap::new();
    for row in effects.values() {
        let index = row.data.entry.index;
        let first = canonical.entry(index).or_insert(row);
        if first.data.entry != row.data.entry
            || first.data.epoch_before != row.data.epoch_before
            || first.data.epoch_after != row.data.epoch_after
            || first.data.proposal != row.data.proposal
            || first.data.before != row.data.before
            || first.data.after != row.data.after
            || first.data.result != row.data.result
        {
            return Err(row.error("history_replica_effect_mismatch", index));
        }
    }
    Ok(effects)
}

fn check_put_bounds(put: &PutBounds, index: u64, apply_line: Option<usize>) -> Result<(), Value> {
    let error = |reason| {
        json!({"error":reason, "partition":put.prefix.partition,
        "version":put.prefix.version, "member_slot":put.member_slot, "line":put.line,
        "index":index, "proof":put.proof, "decision":put.decision})
    };
    if index <= put.proof {
        return Err(error("history_effect_before_put_proof"));
    }
    if index > put.decision || apply_line.is_some_and(|line| line >= put.line) {
        return Err(error("history_effect_after_put_decision"));
    }
    if apply_line.is_none() {
        return Err(error("history_missing_put_effect_at_owner"));
    }
    Ok(())
}

pub(super) fn validate(
    profile: HistoryProfile,
    input: HistoryInput<'_>,
    epochs: &[ServerRow<Value>],
    effect_rows: &[ServerRow<Value>],
    stores: &[super::epoch_store::StoreReport],
) -> Result<Value, Value> {
    if profile == HistoryProfile::V2
        && (stores.len() != 3
            || !stores
                .iter()
                .enumerate()
                .all(|(slot, store)| store.slot == slot))
    {
        return Err(json!({"error":"history_missing_stopped_members"}));
    }
    let partitions: BTreeMap<_, _> = input
        .partitions
        .iter()
        .map(|partition| (partition.seed.partition, partition))
        .collect();
    if partitions.is_empty() || partitions.len() != input.partitions.len() {
        return Err(json!({"error":"history_invalid_seed_roster"}));
    }
    if let Some(partition) = input
        .partitions
        .iter()
        .find(|partition| partition.terminal.is_none())
    {
        return Err(json!({"error":"history_missing_final_checkpoint",
            "partition":partition.seed.partition}));
    }
    let indexed = index_applies(&input, epochs)?;
    indexed.check_stores(stores, profile)?;
    let effects = index_effects(&input, effect_rows, &indexed)?;
    let mut terminal = [BTreeMap::new(), BTreeMap::new(), BTreeMap::new()];
    let mut latest = BTreeMap::new();
    let mut earlier_commands = SeenCommands::new();
    let mut entries = BTreeMap::new();
    let mut effective = BTreeMap::new();
    for (&(slot, index), row) in &effects {
        let entry = entries.entry(index).or_insert_with(|| (row, Vec::new()));
        entry.1.push(
            json!({"member_slot":slot, "node":input.nodes[usize::from(slot)],
            "effect_line":row.line, "epoch_line":indexed.applies[&(slot, index)].line}),
        );
    }
    for (&index, (row, _)) in &entries {
        let proposal = row.data.proposal;
        let partition = partitions
            .get(&proposal.partition)
            .ok_or_else(|| row.error("history_unregistered_partition", index))?;
        let result = row.data.result(
            row,
            &indexed.applies[&(row.member_slot, index)].data,
            partition,
            latest.get(&proposal.partition).copied(),
            &mut earlier_commands,
        )?;
        if result == ApplyResult::Effective {
            latest.insert(proposal.partition, proposal);
            effective.insert((proposal.partition, proposal.version), (proposal, index));
            for (member, tail) in terminal.iter_mut().zip(indexed.tails) {
                if index <= tail {
                    member.insert(proposal.partition, proposal);
                }
            }
        }
    }
    for (slot, latest) in terminal.iter().enumerate().skip(1) {
        for partition in input.partitions {
            if latest.get(&partition.seed.partition) != partition.terminal.as_ref() {
                return Err(
                    json!({"error":"history_survivor_missing_terminal", "member_slot":slot,
                    "partition":partition.seed.partition, "expected":partition.terminal,
                    "observed":latest.get(&partition.seed.partition)}),
                );
            }
        }
    }
    for put in input.successful_puts {
        let Some((_, index)) = effective
            .get(&(put.prefix.partition, put.prefix.version))
            .filter(|(prefix, _)| *prefix == put.prefix)
        else {
            return Err(
                json!({"error":"history_success_without_effect", "member_slot":put.member_slot,
                "line":put.line, "prefix":put.prefix}),
            );
        };
        check_put_bounds(
            put,
            *index,
            effects.get(&(put.member_slot, *index)).map(|row| row.line),
        )?;
    }
    let count = |expected| {
        entries
            .values()
            .filter(|(entry, _)| entry.data.result == expected)
            .count()
    };
    let prefix_entries: Vec<_> = entries
        .values()
        .map(|(entry, members)| {
            let mut value = json!(entry.data);
            value["members"] = json!(members);
            value
        })
        .collect();
    let lagging: Vec<_> = stores
        .iter()
        .filter(|store| store.applied < indexed.tails[store.slot])
        .map(|store| json!({"member_slot":store.slot, "saved":store.applied}))
        .collect();
    let mut report = json!({
        "applied_through":indexed.tails,
        "departing_boundary_verified":stores.iter().any(|store| store.slot == 0),
        "effective_entries":count(ApplyResult::Effective),
        "duplicate_entries":count(ApplyResult::Duplicate),
        "ineffective_entries":count(ApplyResult::Ineffective),
        "terminal":terminal,
        "prefix_entries":prefix_entries
    });
    // Older bundles have no such field, and their stored reports must replay.
    if !lagging.is_empty() {
        report["applied_lag"] = json!(lagging);
    }
    Ok(report)
}

fn entry_type(kind: &Kind) -> &'static str {
    match kind {
        Kind::Conf => "EntryConfChange",
        Kind::ConfV2 => "EntryConfChangeV2",
        _ => "EntryNormal",
    }
}

impl AppliedHistory {
    fn check_stores(
        &self,
        stores: &[super::epoch_store::StoreReport],
        profile: HistoryProfile,
    ) -> Result<(), Value> {
        // Raft allows one entry for an index and term, committed or not.
        let mut entries = BTreeMap::new();
        for store in stores {
            let slot = store.slot as u8;
            let logged = self.tails[store.slot];
            // A member prints an apply row before it saves the applied index, and
            // it can exit in between. One such entry is allowed when the member
            // had it committed on disk: a restart applies it again.
            let unsaved = profile == HistoryProfile::V2
                && logged <= store.commit
                && store.applied.checked_add(1) == Some(logged);
            if store.commit < store.applied || (logged != store.applied && !unsaved) {
                return Err(json!({"error":"history_stopped_apply_boundary_mismatch",
                    "member_slot":slot, "index":store.applied, "logged":logged, "commit":store.commit}));
            }
            let latest_install = self
                .snapshots
                .range((slot, 0)..=(slot, u64::MAX))
                .next_back()
                .map_or(0, |(&(_, index), _)| index);
            if !(latest_install..=store.applied).contains(&store.snapshot_index) {
                return Err(json!({"error":"history_stopped_snapshot_boundary_mismatch",
                    "member_slot":slot, "index":store.snapshot_index, "latest_install":latest_install,
                    "applied":store.applied}));
            }
            let expected_term = self
                .canonical
                .get(&store.snapshot_index)
                .map_or(0, |key| self.applies[key].data.entry.entry_term);
            if store.snapshot_term != expected_term {
                return Err(json!({"error":"history_stopped_snapshot_term_mismatch",
                    "member_slot":slot, "index":store.snapshot_index,
                    "expected_term":expected_term, "term":store.snapshot_term}));
            }
            if profile == HistoryProfile::V2 {
                let mut expected = store.snapshot_index + 1;
                for entry in store.entries.iter().filter(|entry| {
                    entry.index > store.snapshot_index && entry.index <= store.commit
                }) {
                    let row = self
                        .canonical
                        .get(&entry.index)
                        .map(|key| &self.applies[key]);
                    if entry.index != expected || row.is_none() {
                        return Err(json!({"error":"history_stopped_commit_entry_missing",
                            "member_slot":slot,"index":expected,"commit":store.commit}));
                    }
                    let row = row.unwrap();
                    let kind = entry_type(&row.data.kind);
                    if entry.term != row.data.entry.entry_term
                        || entry.hash != super::super::hex_digest(&row.data.entry.entry_sha256)
                        || entry.entry_type != kind
                    {
                        return Err(json!({"error":"history_stopped_commit_entry_mismatch",
                            "member_slot":slot,"index":entry.index,"source_slot":row.member_slot,"line":row.line}));
                    }
                    expected += 1;
                }
                if expected <= store.commit {
                    return Err(json!({"error":"history_stopped_commit_entry_missing",
                        "member_slot":slot,"index":expected,"commit":store.commit}));
                }
                let mut previous = None;
                for entry in &store.entries {
                    let boundary = previous.or_else(|| {
                        (entry.index > store.snapshot_index)
                            .then_some((store.snapshot_index, store.snapshot_term))
                    });
                    if let Some((index, term)) = boundary {
                        if index.checked_add(1) != Some(entry.index) {
                            return Err(json!({"error":"history_stopped_tail_index_gap",
                                "member_slot":slot,"previous":index,"index":entry.index}));
                        }
                        if entry.term < term {
                            return Err(json!({"error":"history_stopped_tail_term_regressed",
                                "member_slot":slot,"index":entry.index,"previous_term":term,"term":entry.term}));
                        }
                    }
                    if entry.index == 0
                        || entry.term == 0
                        || !matches!(
                            entry.entry_type.as_str(),
                            "EntryNormal" | "EntryConfChange" | "EntryConfChangeV2"
                        )
                        || entry.hash.len() != 64
                        || !entry
                            .hash
                            .bytes()
                            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
                    {
                        return Err(json!({"error":"history_invalid_stopped_entry",
                            "member_slot":slot,"index":entry.index}));
                    }
                    previous = Some((entry.index, entry.term));
                    let applied = self.canonical.get(&entry.index).is_some_and(|key| {
                        let data = &self.applies[key].data;
                        data.entry.entry_term == entry.term
                            && (super::super::hex_digest(&data.entry.entry_sha256) != entry.hash
                                || entry_type(&data.kind) != entry.entry_type)
                    });
                    let content = (&entry.hash, &entry.entry_type);
                    let known = entries.entry((entry.index, entry.term)).or_insert(content);
                    if applied || *known != content {
                        return Err(json!({"error":"history_stopped_tail_entry_conflict",
                            "member_slot":slot,"index":entry.index,"term":entry.term}));
                    }
                }
            }
            for entry in store.entries.iter().filter(|entry| entry.index <= logged) {
                let Some(trace) = self.applies.get(&(slot, entry.index)) else {
                    return Err(json!({"error":"history_stopped_entry_without_apply",
                        "member_slot":slot, "index":entry.index}));
                };
                let key = &trace.data.entry;
                if entry.term != key.entry_term
                    || entry.hash != super::super::hex_digest(&key.entry_sha256)
                {
                    return Err(trace.error("history_stopped_entry_mismatch", entry.index));
                }
            }
        }
        Ok(())
    }
}

#[cfg(test)]
#[path = "imap_m3_history_tests.rs"]
mod tests;
