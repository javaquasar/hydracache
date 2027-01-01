use std::collections::{BTreeMap, BTreeSet};
use std::fs::File;
use std::io::{self, BufRead, BufReader};
use std::path::Path;

use hydracache_client_hc2::od7_pair::{Capture, RequestStages};
use hydracache_client_hc2::wire::{RetryDirective, StableErrorCode};
use hydracache_cluster_raft::RaftFenceRefusal;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use super::{
    bundle::{self, invalid, Timeline},
    history::{self, HistoryInput, PutBounds},
    writer_generation, writer_ingress, MAX_ATTEMPTS,
};

#[path = "imap_m3_forward_trace.rs"]
mod forward;
use forward::{ForwardHop, ForwardTraces, RouteRefusal};

#[path = "imap_m3_put_history.rs"]
mod put_history;

#[path = "../../src/imap_put_confirmation_trace.rs"]
pub(super) mod confirmation;

use confirmation::{
    ApplyError, ConfirmationAttempt, ContinuationAttempt, LocalImage,
    Outcome as ConfirmationOutcome, ProbeResponse, ProbeSlot, Role, WaitBasis,
};

const PREFIX: &str = "HYDRACACHE_M3_READ_INDEX ";
const PUT_PATH_PREFIX: &str = "HYDRACACHE_M3_PUT_PATH ";
const REPLY_PREFIX: &str = "HYDRACACHE_M3_REPLY ";

type Invocation = (u64, u64);
type OwnerRecords = BTreeMap<Invocation, InvocationRows>;

#[derive(Default, Serialize)]
struct InvocationRows {
    owner: Vec<OwnerRow>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    redelivery: Vec<OwnerRow>,
    put_path: Vec<ServerRow<PutPath>>,
    reply: Vec<ServerRow<Reply>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    forwarded: Option<ForwardHop>,
    #[serde(skip_serializing_if = "Option::is_none")]
    first_forward: Option<ForwardHop>,
    #[serde(skip)]
    forward_profile_c: bool,
    #[serde(skip)]
    expected_refresh_slot: Option<u8>,
    #[serde(skip)]
    history_v1: bool,
}

#[derive(Serialize)]
pub(super) struct ServerRow<T> {
    pub(super) member_slot: u8,
    pub(super) line: usize,
    #[serde(flatten)]
    pub(super) record: T,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct PutPath {
    #[serde(deserialize_with = "required_nullable")]
    start_term: Option<u64>,
    #[serde(deserialize_with = "required_nullable")]
    start_epoch: Option<u64>,
    #[serde(deserialize_with = "required_nullable")]
    fence_refusal: Option<RaftFenceRefusal>,
    events: Vec<PutEvent>,
    refreshed: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    direct_route_epoch: Option<u64>,
    // Filled only by the fingerprint join, never by deserializing a PUT path.
    #[serde(skip)]
    forwarded_epoch: Option<u64>,
    #[serde(deserialize_with = "required_nullable")]
    proof_context: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    first_read_context: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    initial_registration: Option<Value>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    initial_fences: Vec<InitialFence>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    initial_authority_waits: Vec<InitialAuthorityPause>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    initial_wait_deadline_overrun_ns: Option<u64>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    observed_initial: bool,
    #[serde(default)]
    confirmations: Vec<ConfirmationAttempt>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    continuations: Vec<ContinuationAttempt>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    predecessor_read: Option<confirmation::PredecessorRead>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    continuity: Option<Value>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    watch_revoked_remaining_ns: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    decision_remaining_ns: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    certificate_cut: Option<confirmation::CertificateCut>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    replica_acks: Vec<confirmation::Ack>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    replica_applies: Vec<confirmation::ReplicaApplyAttempt>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    replication: Option<confirmation::ReplicationCut>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    readiness_probes: Vec<ProbeSlot>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct InitialFence {
    context: String,
    refusal: RaftFenceRefusal,
    readiness_probes: Vec<ProbeSlot>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    refresh: Option<InitialRefresh>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct PutEvent {
    stage: String,
    outcome: String,
    remaining_us: u64,
    #[serde(deserialize_with = "required_nullable")]
    term: Option<u64>,
    #[serde(deserialize_with = "required_nullable")]
    epoch: Option<u64>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Reply {
    #[serde(deserialize_with = "required_nullable")]
    error: Option<i32>,
    #[serde(deserialize_with = "required_nullable")]
    retry: Option<i32>,
    #[serde(deserialize_with = "required_nullable")]
    applied: Option<bool>,
    kind: ReplyKind,
    cancelled: bool,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum ReplyKind {
    None,
    Mutation,
    Unexpected,
    Cancelled,
}

fn required_nullable<'de, D, T>(deserializer: D) -> Result<Option<T>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de>,
{
    Option::deserialize(deserializer)
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "stage", rename_all = "snake_case", deny_unknown_fields)]
enum Event {
    Entered {
        #[serde(skip_serializing_if = "Option::is_none")]
        refresh_of: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        initial_refresh: Option<InitialRefresh>,
        #[serde(skip_serializing_if = "Option::is_none")]
        confirmation_of: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        continuation_of: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        redelivery_of: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        attempt: Option<u64>,
    },
    Issued {
        context: String,
        authority: Authority,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        installed_put: Option<[u64; 3]>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        initial_put: Option<[u64; 4]>,
    },
    Finished {
        context: Option<String>,
        outcome: Outcome,
        caller: Option<Caller>,
        retirement: Option<Retirement>,
        index: Option<u64>,
        authority_changes: Option<AuthorityChanges>,
        #[serde(deserialize_with = "required_nullable")]
        retired_authority: Option<Authority>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        put_generation: Option<u64>,
    },
}

#[derive(Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct InitialRefresh {
    watch: u64,
    source: InitialRefreshSource,
    reason: InitialRefreshReason,
    before: Authority,
    after: Authority,
    applied: u64,
    commit: u64,
    remaining_us: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    generations: Option<[u64; 2]>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    fence_leader: Option<u64>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct InitialAuthorityPause {
    #[serde(deserialize_with = "required_nullable")]
    after_context: Option<String>,
    started_remaining_ns: i64,
    scheduled_remaining_ns: i64,
    woke_remaining_ns: i64,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum InitialRefreshSource {
    Pending,
    Fence,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum InitialRefreshReason {
    Epoch,
    Configuration,
    Observed,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Outcome {
    BeginUnavailable,
    BeginBusy,
    BeginRuntime,
    Completed,
    Unavailable,
    Timeout,
    Cancelled,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Caller {
    Completed,
    ChannelClosed,
    Dropped,
    TimedOut,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Retirement {
    AuthorityChanged,
    AppliedDelivered,
    AppliedUndelivered,
    CallerDropped,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct Authority {
    node: u64,
    term: u64,
    #[serde(deserialize_with = "required_nullable")]
    leader: Option<u64>,
    epoch: u64,
    configuration_index: u64,
    eligible: bool,
}

impl Authority {
    fn follows(self, old: Self) -> bool {
        self.eligible
            && old.eligible
            && old.epoch.checked_add(1) == Some(self.epoch)
            && Self {
                epoch: old.epoch,
                ..self
            } == old
    }

    fn changes_from(self, issued: Self) -> AuthorityChanges {
        AuthorityChanges {
            leader_lost: issued.leader.is_some() && self.leader.is_none(),
            leader_changed: matches!((issued.leader, self.leader), (Some(old), Some(new)) if old != new),
            term: issued.term != self.term,
            configuration_index: issued.configuration_index != self.configuration_index,
            epoch: issued.epoch != self.epoch,
            eligible: issued.eligible != self.eligible,
        }
    }
}

#[derive(Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct AuthorityChanges {
    leader_lost: bool,
    leader_changed: bool,
    term: bool,
    configuration_index: bool,
    epoch: bool,
    eligible: bool,
}

#[derive(Serialize)]
struct OwnerRow {
    member_slot: u8,
    line: usize,
    event: Event,
}

pub(super) fn sdk_slot(writer_slot: u8, seq: u64) -> usize {
    (u64::from(writer_slot - 1) * MAX_ATTEMPTS + seq - 1) as usize
}

fn parse_record<T: serde::de::DeserializeOwned>(record: &str) -> Option<(Invocation, T)> {
    let (generation, rest) = record.split_once(' ')?;
    let (correlation, payload) = rest.split_once(' ')?;
    let generation = generation.parse::<u64>().ok().filter(|value| *value != 0)?;
    let correlation = correlation
        .parse::<u64>()
        .ok()
        .filter(|value| *value != 0)?;
    Some((
        (generation, correlation),
        serde_json::from_str(payload).ok()?,
    ))
}

fn add_log_row(
    records: &mut OwnerRecords,
    member_slot: u8,
    line: usize,
    text: &str,
) -> Result<(), &'static str> {
    if let Some(record) = text.strip_prefix(PREFIX) {
        let (id, event) = parse_record(record).ok_or("malformed_owner_row")?;
        add_read_row(
            records.entry(id).or_default(),
            OwnerRow {
                member_slot,
                line,
                event,
            },
        );
    } else if let Some(record) = text.strip_prefix(PUT_PATH_PREFIX) {
        let (id, record) = parse_record(record).ok_or("malformed_put_path_row")?;
        records.entry(id).or_default().put_path.push(ServerRow {
            member_slot,
            line,
            record,
        });
    } else if let Some(record) = text.strip_prefix(REPLY_PREFIX) {
        let (id, record) = parse_record(record).ok_or("malformed_reply_row")?;
        records.entry(id).or_default().reply.push(ServerRow {
            member_slot,
            line,
            record,
        });
    }
    Ok(())
}

fn add_read_row(rows: &mut InvocationRows, row: OwnerRow) {
    let target = if matches!(
        row.event,
        Event::Entered {
            redelivery_of: Some(_),
            ..
        }
    ) || rows
        .redelivery
        .last()
        .is_some_and(|row| !matches!(row.event, Event::Finished { .. }))
    {
        &mut rows.redelivery
    } else {
        &mut rows.owner
    };
    target.push(row);
}

#[cfg(test)]
fn owner_records(process_root: &Path) -> io::Result<(OwnerRecords, Vec<Value>)> {
    owner_records_with_seeds(process_root, &[], None, None)
}

#[cfg(test)]
fn owner_records_with_seeds(
    process_root: &Path,
    seeds: &[confirmation::Prefix],
    expected_nodes: Option<&[u64; 3]>,
    expected_run: Option<&str>,
) -> io::Result<(OwnerRecords, Vec<Value>)> {
    owner_records_with_profile(process_root, seeds, expected_nodes, expected_run, None)
}

#[cfg(test)]
fn owner_records_with_profile(
    process_root: &Path,
    seeds: &[confirmation::Prefix],
    expected_nodes: Option<&[u64; 3]>,
    expected_run: Option<&str>,
    refreshed_slots: Option<&BTreeMap<Invocation, u8>>,
) -> io::Result<(OwnerRecords, Vec<Value>)> {
    let records = read_owner_records(
        process_root,
        seeds,
        expected_nodes,
        expected_run,
        refreshed_slots,
        None,
    )?;
    Ok((records.calls, records.errors))
}

struct ReadRecords {
    calls: OwnerRecords,
    errors: Vec<Value>,
    epoch_log_error: Option<Value>,
    epochs: Vec<ServerRow<Value>>,
    effects: Vec<ServerRow<Value>>,
}

type LogLines = Box<dyn Iterator<Item = io::Result<(usize, String)>>>;

fn read_owner_records(
    process_root: &Path,
    seeds: &[confirmation::Prefix],
    expected_nodes: Option<&[u64; 3]>,
    expected_run: Option<&str>,
    refreshed_slots: Option<&BTreeMap<Invocation, u8>>,
    history_profile: Option<history::HistoryProfile>,
) -> io::Result<ReadRecords> {
    read_records(
        |slot| {
            let file = File::open(process_root.join(format!("member-{slot}.log")))?;
            let mut reader = BufReader::new(file);
            let mut line = 0;
            Ok(Box::new(std::iter::from_fn(move || {
                let mut buffer = String::new();
                line += 1;
                match reader.read_line(&mut buffer) {
                    Ok(0) => None,
                    Ok(_) => Some(Ok((line, buffer))),
                    Err(error) => Some(Err(error)),
                }
            })))
        },
        seeds,
        expected_nodes,
        expected_run,
        refreshed_slots,
        history_profile,
    )
}

fn read_records(
    mut member_lines: impl FnMut(u8) -> io::Result<LogLines>,
    seeds: &[confirmation::Prefix],
    expected_nodes: Option<&[u64; 3]>,
    expected_run: Option<&str>,
    refreshed_slots: Option<&BTreeMap<Invocation, u8>>,
    history_profile: Option<history::HistoryProfile>,
) -> io::Result<ReadRecords> {
    let mut records = OwnerRecords::new();
    let mut forwards = ForwardTraces::default();
    let mut errors = Vec::new();
    let mut epoch_log_error = None;
    let check_epoch_sequence = history_profile.is_some();
    let mut epoch_rows = Vec::new();
    let mut snapshot_rows = Vec::new();
    let mut effect_rows = Vec::new();
    let mut watch_rows = BTreeMap::<_, Vec<_>>::new();
    for member_slot in 0..3 {
        let rows = member_lines(member_slot).map_err(|error| {
            io::Error::new(error.kind(), format!("member {member_slot} log: {error}"))
        })?;
        let expected_node = expected_nodes.map(|nodes| nodes[usize::from(member_slot)]);
        let mut process_run = expected_run.map(str::to_owned);
        let mut expected = 1u64;
        for row in rows {
            let (line_number, buffer) = row.map_err(|error| {
                io::Error::new(error.kind(), format!("member {member_slot} log: {error}"))
            })?;
            let terminated = buffer.strip_suffix('\n');
            let line = terminated.map_or(buffer.as_str(), |line| {
                line.strip_suffix('\r').unwrap_or(line)
            });
            let raft_row = line
                .strip_prefix("HYDRACACHE_M3_EPOCH ")
                .map(|payload| (true, payload))
                .or_else(|| {
                    line.strip_prefix("HYDRACACHE_M3_PUT_RAFT ")
                        .map(|payload| (false, payload))
                });
            if let Some((epoch, payload)) = raft_row {
                let record = match serde_json::from_str::<Value>(payload) {
                    Ok(record) => record,
                    // A process can stop during its final write. An earlier
                    // malformed row or a complete JSON record still counts.
                    Err(error)
                        if check_epoch_sequence && terminated.is_none() && error.is_eof() =>
                    {
                        break;
                    }
                    Err(_) => {
                        let error = json!({"error":"malformed_raft_trace_row",
                            "member_slot":member_slot, "line":line_number});
                        if epoch && check_epoch_sequence {
                            epoch_log_error.get_or_insert(error);
                        } else {
                            errors.push(error);
                        }
                        continue;
                    }
                };
                if epoch && check_epoch_sequence {
                    // The counter also covers events that never reach the history validator.
                    if record["seq"].as_u64() != Some(expected) {
                        epoch_log_error.get_or_insert_with(|| {
                            json!({"error":"history_epoch_sequence_gap", "member_slot":member_slot,
                                "line":line_number, "index":record["index"], "seq":record["seq"],
                                "expected_seq":expected})
                        });
                    }
                    expected += 1;
                }
                let apply = if epoch {
                    record["event"] == "apply"
                } else {
                    record["event"] == "effect"
                };
                let row = ServerRow {
                    member_slot,
                    line: line_number,
                    record,
                };
                if let Err(error) =
                    validate_raft_origin(&row, epoch, expected_node, &mut process_run)
                {
                    errors.push(error);
                } else if epoch && row.record["event"] == "snapshot" {
                    snapshot_rows.push(row);
                } else if apply {
                    if epoch {
                        epoch_rows.push(row);
                    } else {
                        effect_rows.push(row);
                    }
                } else {
                    let data = &row.record["data"];
                    let watch = match row.record["event"].as_str() {
                        Some("registration") if data["result"] == "registered" => {
                            data["watch"].as_u64()
                        }
                        Some("epoch_transition") => data[0].as_u64(),
                        Some("proposal") if check_epoch_sequence => data[0].as_u64(),
                        _ => None,
                    };
                    if let Some(watch) = watch {
                        watch_rows
                            .entry((member_slot, watch))
                            .or_default()
                            .push(row);
                    }
                }
                continue;
            }
            let parsed = forwards
                .parse(member_slot, line_number, line, check_epoch_sequence)
                .and_then(|parsed| {
                    if parsed {
                        Ok(())
                    } else {
                        add_log_row(&mut records, member_slot, line_number, line)
                    }
                });
            if let Err(error) = parsed {
                errors.push(json!({"error":error, "member_slot":member_slot, "line":line_number}));
            }
        }
    }
    if let Some(slots) = refreshed_slots {
        forwards.bind_c(&mut records, &mut errors, slots);
    } else {
        forwards.bind(&mut records, &mut errors);
    }
    for invocation in records.values_mut() {
        invocation.history_v1 = check_epoch_sequence;
    }
    let effect_positions: BTreeMap<_, _> = effect_rows
        .iter()
        .filter(|row| check_epoch_sequence && row.record["data"]["result"] == "effective")
        .filter_map(|row| {
            let prefix = confirmation::Prefix::deserialize(&row.record["data"]["after"]).ok()?;
            Some(((row.member_slot, prefix.digest), (prefix, row.line)))
        })
        .collect();
    for (&(generation, correlation), invocation) in &records {
        for path in &invocation.put_path {
            let Some(watch) = path.record.continuity.as_ref() else {
                continue;
            };
            let Some(id) = watch["registration"]["watch"].as_u64() else {
                continue;
            };
            let witnesses = watch_rows.get(&(path.member_slot, id));
            let registration = &watch["registration"];
            let epoch = &watch["last_epoch_transition"];
            if let Some((error, line)) = proposal_error(
                witnesses.map(Vec::as_slice),
                &effect_positions,
                path.member_slot,
            ) {
                errors.push(json!({"error":error, "generation":generation,
                    "correlation":correlation, "member_slot":path.member_slot, "line":line}));
            }
            // Fixtures can omit the separate watch stream. When the owner
            // records it, join by watch ID and compare the reported cuts.
            let owner_records_watches = watch_rows
                .range((path.member_slot, 0)..=(path.member_slot, u64::MAX))
                .any(|(_, rows)| rows.iter().any(|row| row.record["event"] == "registration"));
            if invocation.forwarded.is_some()
                && owner_records_watches
                && registration["initial_joint"].is_boolean()
                && witnesses.is_none_or(|rows| {
                    !rows.iter().any(|row| {
                        row.record["event"] == "registration" && row.record["data"] == *registration
                    }) || (!epoch.is_null()
                        && !rows.iter().any(|row| {
                            row.record["event"] == "epoch_transition"
                                && row.record["data"][1] == *epoch
                        }))
                })
            {
                errors.push(
                    json!({"error":"invalid_forwarded_watch_witness", "generation":generation,
                    "correlation":correlation, "member_slot":path.member_slot, "line":path.line}),
                );
            }
        }
    }
    errors.extend(cluster_redelivery_errors(
        &records,
        &epoch_rows,
        &effect_rows,
        seeds,
    ));
    epoch_rows.extend(snapshot_rows);
    epoch_rows.sort_unstable_by_key(|row| (row.member_slot, row.line));
    Ok(ReadRecords {
        calls: records,
        errors,
        epoch_log_error,
        epochs: epoch_rows,
        effects: effect_rows,
    })
}

type EffectPositions = BTreeMap<(u8, [u8; 32]), (confirmation::Prefix, usize)>;

fn proposal_error(
    witnesses: Option<&[ServerRow<Value>]>,
    effects: &EffectPositions,
    member: u8,
) -> Option<(&'static str, usize)> {
    let mut submissions = witnesses?.iter().filter(|row| {
        row.record["event"] == "proposal" && row.record["data"][1]["entered"] == true
    });
    let mut earliest_effect = None;
    let mut submissions_by_prefix = BTreeSet::new();
    submissions.find_map(|row| {
        if earliest_effect.is_some_and(|line| line < row.line) {
            return Some(("history_proposal_after_effect", row.line));
        }
        let proposal = confirmation::Prefix::deserialize(&row.record["data"][1]["prefix"]).ok()?;
        if !submissions_by_prefix.insert(proposal.digest) {
            return Some(("history_repeated_proposal", row.line));
        }
        if let Some(&(_, effect_line)) = effects
            .get(&(member, proposal.digest))
            .filter(|(prefix, _)| *prefix == proposal)
        {
            earliest_effect =
                Some(earliest_effect.map_or(effect_line, |line: usize| line.min(effect_line)));
        }
        None
    })
}

fn validate_raft_origin(
    row: &ServerRow<Value>,
    epoch: bool,
    expected_node: Option<u64>,
    process_run: &mut Option<String>,
) -> Result<(), Value> {
    let record = &row.record;
    let run = record["run"].as_str().filter(|run| !run.is_empty());
    if run.is_none()
        || process_run
            .as_deref()
            .is_some_and(|expected| run != Some(expected))
    {
        return Err(
            json!({"error":"raft_trace_run_mismatch", "member_slot":row.member_slot,
            "line":row.line, "run":run, "expected_run":process_run}),
        );
    }
    if process_run.is_none() {
        *process_run = run.map(str::to_owned);
    }
    // Other PUT_RAFT events describe watches and proposals with different payloads.
    if epoch || matches!(record["event"].as_str(), Some("effect" | "configuration")) {
        let node = if epoch {
            &record["node"]
        } else {
            &record["data"]["node"]
        };
        if expected_node.is_some() && node.as_u64() != expected_node {
            return Err(
                json!({"error":"raft_node_slot_mismatch", "member_slot":row.member_slot,
                "line":row.line, "raft_node":node, "expected_raft_node":expected_node}),
            );
        }
    }
    Ok(())
}

type AppliedEntry<'a> = (&'a str, u64, u64, &'a str);

fn applied_entry<'a>(
    row: &'a Value,
    data: &'a Value,
    hash_field: &str,
) -> Option<AppliedEntry<'a>> {
    Some((
        row["run"].as_str()?,
        data["index"].as_u64()?,
        data["entry_term"].as_u64()?,
        data[hash_field].as_str()?,
    ))
}

fn effect_entry(row: &ServerRow<Value>) -> Option<AppliedEntry<'_>> {
    applied_entry(&row.record, &row.record["data"], "entry_sha256")
}

fn forwarded_predecessor_evidence<'a>(
    path: &PutPath,
    rows: &'a [OwnerRow],
) -> Option<(confirmation::Prefix, u64, OwnerAttempt<'a>)> {
    let predecessor = path.predecessor_read.as_ref()?;
    let split = rows.iter().position(|row| {
        matches!(
            row.event,
            Event::Entered {
                continuation_of: Some(_),
                attempt: Some(0),
                ..
            }
        )
    })?;
    let start = rows[..split]
        .iter()
        .rposition(|row| matches!(row.event, Event::Entered { .. }))?;
    let initial = validate_attempt(&rows[start..split], true).ok()?;
    if initial.context != path.proof_context.as_deref()
        || path
            .replication
            .as_ref()
            .is_some_and(|replication| replication.prior != Some(predecessor.prefix))
    {
        return None;
    }
    let (read, _) = validate_predecessor_read(
        path,
        Some(&initial),
        &rows[split..],
        predecessor.prefix.partition,
    )
    .ok()?;
    Some((predecessor.prefix, initial.index?, read?))
}

fn cluster_redelivery_errors(
    records: &OwnerRecords,
    epoch_rows: &[ServerRow<Value>],
    effect_rows: &[ServerRow<Value>],
    seeds: &[confirmation::Prefix],
) -> Vec<Value> {
    let mut errors = Vec::new();
    let epoch_entries = epoch_rows
        .iter()
        .filter_map(|row| Some((applied_entry(&row.record, &row.record, "hash")?, row)));
    let mut applied_entries = BTreeMap::new();
    for (run, index, term, hash) in epoch_entries
        .clone()
        .map(|(entry, _)| entry)
        .chain(effect_rows.iter().filter_map(effect_entry))
    {
        let first = applied_entries.entry((run, index)).or_insert((term, hash));
        if *first != (term, hash) {
            errors.push(json!({"error":"conflicting_applied_raft_entry", "run":run,
                "index":index, "first_term":first.0, "first_hash":first.1,
                "entry_term":term, "entry_sha256":hash}));
        }
    }
    let mut epochs = BTreeMap::new();
    let mut epoch_lines = BTreeMap::new();
    for (entry @ (run, index, term, hash), row) in
        epoch_entries.filter(|(_, row)| row.record.get("kind").is_none_or(|kind| kind == "prefix"))
    {
        epoch_lines
            .entry((entry, row.member_slot))
            .or_insert(row.line);
        if let Some(node) = row.record["node"].as_u64() {
            let result = &row.record["result"];
            let first = epochs
                .entry((run, node, index, term, hash))
                .or_insert(result);
            if *first != result {
                errors.push(json!({"error":"conflicting_epoch_apply_result", "run":run,
                    "node":node, "index":index, "first_result":first, "result":result}));
            }
        }
    }
    let mut effects = BTreeMap::new();
    let mut by_prefix = BTreeMap::<_, Vec<usize>>::new();
    let mut by_hash = BTreeMap::<_, Vec<usize>>::new();
    let certificate_key = |prefix: &Value| {
        let typed = confirmation::Prefix::deserialize(prefix).ok()?;
        Some((
            typed.partition,
            typed.epoch,
            typed.version,
            typed.previous,
            typed.digest,
        ))
    };
    for (position, row) in effect_rows.iter().enumerate() {
        let data = &row.record["data"];
        if let Some(hash) = data["entry_sha256"].as_str() {
            by_hash.entry(hash).or_default().push(position);
        }
        if let Some(key) = certificate_key(&data["proposal"]) {
            by_prefix.entry(key).or_default().push(position);
        }
        if data["before"] != data["after"] && data["proposal"] != data["after"] {
            if let Some(key) = certificate_key(&data["after"]) {
                by_prefix.entry(key).or_default().push(position);
            }
        }
        let Some(((run, index, term, hash), node)) = effect_entry(row).zip(data["node"].as_u64())
        else {
            continue;
        };
        let first = effects
            .entry((run, node, index, term, hash))
            .or_insert(data);
        if ["proposal", "before", "after", "result"]
            .into_iter()
            .any(|field| first.get(field) != data.get(field))
        {
            errors.push(json!({"error":"conflicting_put_raft_effect", "run":run,
                "node":node, "index":index, "first_effect":first, "effect":data}));
        }
    }
    let mut writer_partitions: BTreeSet<_> = seeds.iter().map(|seed| seed.partition).collect();
    let mut refused_partitions = BTreeSet::new();
    for rows in records.values() {
        if let Some(hop) = &rows.forwarded {
            if let Some(partition) = hop.partition() {
                writer_partitions.insert(partition);
                if hop.route_was_refused() {
                    refused_partitions.insert(partition);
                }
            }
        }
        writer_partitions.extend(rows.put_path.iter().filter_map(|path| {
            path.record
                .replication
                .as_ref()
                .map(|cut| cut.prefix.partition)
        }));
    }
    // A failed call can leave a traceable effect. Only successful calls claim
    // exclusive credit for the effect, keyed independently of the observer.
    let mut claimed_effects = BTreeMap::<_, Option<Invocation>>::new();
    let failed_flushes: BTreeMap<_, _> = records
        .iter()
        .filter(|(_, invocation)| invocation.history_v1)
        .flat_map(|(&id, invocation)| {
            invocation.put_path.iter().filter_map(move |path| {
                let position = put_history::failed_flush_installation(&path.record)?;
                Some((position.0.digest, (id, position)))
            })
        })
        .collect();
    for (&id, invocation) in records {
        let (generation, correlation) = id;
        let received = invocation
            .forwarded
            .as_ref()
            .and_then(ForwardHop::execution_at);
        for path in &invocation.put_path {
            let forwarded = path.record.forwarded_epoch.is_some();
            let success = path
                .record
                .events
                .last()
                .is_some_and(|event| event.step() == ("decision", "success"));
            let local_success = success
                && invocation.forward_profile_c
                && invocation
                    .forwarded
                    .as_ref()
                    .and_then(ForwardHop::local_execution_at)
                    .is_some();
            let check_own_effect = forwarded || local_success;
            let watch = path.record.continuity.as_ref().unwrap_or(&Value::Null);
            let Ok(deliveries) = physical_redeliveries(watch) else {
                continue;
            };
            let redelivered =
                !deliveries.is_empty() || path.record.events.iter().any(is_redelivery_start);
            // PLAN-022 certifies the predecessor before installing the writer's
            // value. Its certificate is visible in Raft even if the second Q times out.
            let predecessor = forwarded
                .then(|| forwarded_predecessor_evidence(&path.record, &invocation.owner))
                .flatten();
            // A forwarded call that ended before its repeat read has only the
            // record of the completion it started.
            let completed_failed_flush = (invocation.history_v1 && predecessor.is_none())
                .then(|| {
                    put_history::predecessor_witness(&path.record, invocation)
                        .ok()
                        .flatten()
                })
                .flatten()
                .filter(|witness| {
                    witness.sent
                        && matches!(witness.outcome, "certified" | "unknown")
                        && failed_flushes.get(&witness.position.0.digest).is_some_and(
                            |&(original, position)| original != id && position == witness.position,
                        )
                });
            if !check_own_effect
                && !redelivered
                && path.record.replication.is_none()
                && completed_failed_flush.is_none()
            {
                continue;
            }
            if !forwarded && redelivered && epochs.is_empty() && effect_rows.is_empty() {
                errors.push(json!({"error":"invalid_cluster_redelivery_effect",
                    "generation":generation, "correlation":correlation}));
                continue;
            }
            let mut checked = BTreeSet::new();
            let mut certificates: Vec<_> = deliveries
                .into_iter()
                .filter(|delivery| checked.insert(delivery.original_context))
                .map(|delivery| {
                    (
                        json!(delivery.prefix),
                        Some(json!(delivery.prior)),
                        delivery.entry_sha256,
                    )
                })
                .collect();
            if check_own_effect || path.record.replication.is_some() {
                let prefixes = path
                    .record
                    .replication
                    .iter()
                    .map(|cut| (cut.prefix, cut.prior))
                    .chain(path.record.continuations.iter().filter_map(|attempt| {
                        attempt
                            .prepared
                            .as_ref()
                            .map(|cut| (cut.prefix, attempt.prior))
                    }));
                for (prefix, prior) in prefixes {
                    if !certificates
                        .iter()
                        .any(|(known, _, _)| *known == json!(prefix))
                    {
                        certificates.push((
                            json!(prefix),
                            Some(json!(prior)),
                            redelivery_hashes(prefix).1,
                        ));
                    }
                }
            }
            let observed = watch["effects"].as_array().map_or(&[][..], Vec::as_slice);
            // The owner excluded these certificates before it moved on, so no
            // node may ever show one of them as effective.
            let excluded = watch["invalidations"]
                .as_array()
                .map_or(&[][..], Vec::as_slice);
            let excluded = excluded
                .iter()
                .map(|entry| (&entry["prefix"], &entry["prior"]));
            let observed_pairs = observed
                .iter()
                .map(|effect| (&effect["after"], &effect["before"]));
            for (after, before) in observed_pairs.chain(excluded.clone()) {
                // A failed redelivery can leave the original effective, and
                // an expired certificate can be replaced in a foreign epoch.
                // Both paths still need the cluster evidence for their effect.
                if certificates.iter().any(|(prefix, _, _)| prefix == after) {
                    continue;
                }
                let Ok(prefix) = serde_json::from_value(after.clone()) else {
                    continue;
                };
                certificates.push((
                    after.clone(),
                    Some(before.clone()),
                    redelivery_hashes(prefix).1,
                ));
            }
            if let Some((prefix, _, _)) = &predecessor {
                certificates.push((json!(prefix), None, redelivery_hashes(*prefix).1));
            }
            if let Some(witness) = &completed_failed_flush {
                let (prefix, prior) = witness.position;
                certificates.push((
                    json!(prefix),
                    Some(json!(prior)),
                    redelivery_hashes(prefix).1,
                ));
            }
            let mut invocation_effects = Vec::new();
            for (prefix, prior, expected_hash) in certificates {
                let predecessor = predecessor.as_ref().filter(|_| prior.is_none());
                let failed_flush = completed_failed_flush
                    .as_ref()
                    .filter(|witness| json!(witness.position.0) == prefix);
                let predecessor_effect = predecessor.is_some() || failed_flush.is_some();
                let mut effective = BTreeSet::new();
                let mut valid = true;
                let candidates = certificate_key(&prefix)
                    .and_then(|key| by_prefix.get(&key))
                    .into_iter()
                    .flatten()
                    .chain(by_hash.get(expected_hash.as_str()).into_iter().flatten())
                    .copied()
                    .collect::<BTreeSet<_>>();
                for position in candidates {
                    let row = &effect_rows[position];
                    let data = &row.record["data"];
                    // One applied entry fills all of these fields, so a row that
                    // names this certificate anywhere must name it everywhere.
                    let names_prefix = data["proposal"] == prefix;
                    if !names_prefix
                        && data["entry_sha256"] != expected_hash
                        && (data["after"] != prefix || data["before"] == data["after"])
                    {
                        continue;
                    }
                    valid &= names_prefix;
                    let Some((entry @ (run, index, term, hash), node)) =
                        effect_entry(row).zip(data["node"].as_u64())
                    else {
                        valid = false;
                        continue;
                    };
                    let effect = data["after"] == prefix
                        && data["before"] != prefix
                        && failed_flush.is_none_or(|witness| witness.lower < index)
                        && if let Some(prior) = &prior {
                            data.get("before") == Some(prior)
                        } else {
                            predecessor.is_some_and(|(prefix, initial_index, read)| {
                                data.get("before")
                                    .and_then(|before| serde_json::from_value(before.clone()).ok())
                                    .is_some_and(|before| prefix_follows(*prefix, before))
                                    && *initial_index < index
                                    && read.index.is_none_or(|proof| index <= proof)
                                    && read.issued.is_none_or(|authority| term <= authority.term)
                            })
                        };
                    let epoch = epochs.get(&(run, node, index, term, hash));
                    valid &= hash == expected_hash
                        && epoch.is_some()
                        && (data["before"] == data["after"] || effect)
                        && match data["result"].as_str() {
                            Some("effective") => effect,
                            Some("duplicate" | "ineffective") => !effect,
                            _ => false,
                        };
                    if effect {
                        valid &= epoch.is_some_and(|result| *result == "unchanged");
                        let first_observation = effective.insert(entry);
                        if let Some((owner_slot, received_line)) = received {
                            let early = [
                                (
                                    "PUT_RAFT",
                                    (row.member_slot == owner_slot).then_some(row.line),
                                ),
                                (
                                    "EPOCH",
                                    epoch_lines
                                        .get(&(entry, owner_slot))
                                        .copied()
                                        .filter(|_| first_observation),
                                ),
                            ];
                            for (source, line) in early {
                                if let Some(line) = line.filter(|&line| line < received_line) {
                                    errors.push(json!({"error":"raft_apply_before_owner_receive",
                                        "source":source, "member_slot":owner_slot, "line":line,
                                        "received_line":received_line, "generation":generation,
                                        "correlation":correlation, "index":index}));
                                }
                            }
                        }
                    }
                }
                let observed = observed.iter().find(|effect| effect["after"] == prefix);
                let future_term_in_direct_cut = !forwarded
                    && path.record.certificate_cut.as_ref().is_some_and(|cut| {
                        json!(cut.prefix) == prefix
                            && effective.iter().any(|(_, _, term, _)| *term > cut.term)
                    });
                if !valid
                    || effective.len() > 1
                    || future_term_in_direct_cut
                    || (!effective.is_empty()
                        && excluded.clone().any(|(excluded, _)| *excluded == prefix))
                    || observed.is_some_and(|effect| {
                        effective
                            .first()
                            .is_none_or(|(_, index, _, _)| effect["cut"]["index"] != *index)
                    })
                {
                    let error = if predecessor.is_some() {
                        "invalid_forward_predecessor_effect"
                    } else {
                        "invalid_cluster_redelivery_effect"
                    };
                    errors.push(json!({"error":error,
                        "generation":generation, "correlation":correlation, "prefix":prefix}));
                }
                if valid {
                    for &entry in &effective {
                        let claimant = claimed_effects.entry(entry).or_default();
                        if success && !predecessor_effect {
                            let first = *claimant.get_or_insert(id);
                            if first != id {
                                errors.push(json!({"error":"raft_effect_claimed_by_multiple_successful_calls",
                                    "run":entry.0, "index":entry.1, "first_call":first,
                                    "generation":generation, "correlation":correlation}));
                            }
                        }
                    }
                }
                if check_own_effect && !predecessor_effect {
                    invocation_effects.extend(
                        effective
                            .into_iter()
                            .map(|(_, index, term, _)| (prefix.clone(), index, term)),
                    );
                }
            }
            if check_own_effect {
                let valid = match invocation_effects.as_slice() {
                    [] => !success,
                    [(prefix, index, entry_term)] => {
                        let initial_proof = path.record.proof_context.as_deref();
                        let read_index = invocation.owner.iter().find_map(|row| match &row.event {
                            Event::Finished {
                                context,
                                index,
                                outcome: Outcome::Completed,
                                ..
                            } if context.as_deref() == initial_proof => *index,
                            _ => None,
                        });
                        read_index.is_some_and(|read_index| read_index < *index)
                            && watch["effect_index"]
                                .as_u64()
                                .is_none_or(|recorded| recorded == *index)
                            && path.record.certificate_cut.as_ref().is_none_or(|cut| {
                                json!(cut.prefix) != *prefix || *entry_term <= cut.term
                            })
                            && (!success
                                || path.record.certificate_cut.as_ref().is_some_and(|cut| {
                                    json!(cut.prefix) == *prefix && *index <= cut.applied
                                }))
                    }
                    _ => false,
                };
                if !valid {
                    let effects: Vec<_> = invocation_effects
                        .iter()
                        .map(|(prefix, index, _)| (prefix, index))
                        .collect();
                    errors.push(json!({"error":"invalid_forward_effect",
                        "generation": generation, "correlation": correlation, "effects":effects}));
                }
            }
        }
    }
    // The Raft log carries the proposed prefix, without the OwnerCall fingerprint.
    // Every writer partition's effects must belong to a seed or a traced PUT.
    if !writer_partitions.is_empty() {
        let seeds: Vec<_> = seeds
            .iter()
            .map(|seed| (json!(seed), redelivery_hashes(*seed).1))
            .collect();
        let mut seed_indexes = BTreeMap::new();
        for row in effect_rows {
            let data = &row.record["data"];
            if data["result"] != "effective" && data["before"] == data["after"] {
                continue;
            }
            let partitions = [&data["proposal"], &data["after"]]
                .into_iter()
                .filter_map(|prefix| u32::try_from(prefix["partition"].as_u64()?).ok());
            if let Some(entry @ (run, index, _, hash)) = effect_entry(row) {
                if let Some(seed) = seeds.iter().position(|(seed, expected_hash)| {
                    data["proposal"] == *seed
                        && data["after"] == *seed
                        && data.get("before") == Some(&Value::Null)
                        && data["result"] == "effective"
                        && hash == expected_hash
                }) {
                    let first_index = seed_indexes.entry((run, seed)).or_insert(index);
                    if *first_index != index {
                        errors.push(json!({"error":"repeated_effective_seed", "run":run,
                            "first_index":first_index, "index":index, "effect":data}));
                    }
                    continue;
                }
                if claimed_effects.contains_key(&entry) {
                    continue;
                }
            }
            if partitions
                .clone()
                .any(|partition| writer_partitions.contains(&partition))
            {
                let error = if partitions
                    .clone()
                    .any(|partition| refused_partitions.contains(&partition))
                {
                    "unclaimed_effect_on_refused_partition"
                } else {
                    "unclaimed_effect_on_writer_partition"
                };
                errors.push(json!({"error":error, "effect":data}));
            }
        }
    }
    errors
}

pub(super) fn fixture_member_nodes(
    process_root: &Path,
    names: &[String; 3],
) -> io::Result<[u64; 3]> {
    #[derive(Deserialize)]
    struct Identity {
        node_id: String,
        raft_node_id: u64,
    }

    // The clean fixture registers these names in slot order and uses each name
    // as both the configured member ID and the directory for its durable identity.
    let mut nodes = [0; 3];
    for (node, name) in nodes.iter_mut().zip(names) {
        let file = File::open(process_root.join(name).join("node-identity.json"))?;
        let identity: Identity = serde_json::from_reader(BufReader::new(file))?;
        if identity.node_id != *name
            || identity.raft_node_id != hydracache::fnv1a64_bytes(name.as_bytes()).max(1)
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("invalid Raft identity for {name}"),
            ));
        }
        *node = identity.raft_node_id;
    }
    if nodes.into_iter().collect::<BTreeSet<_>>().len() != nodes.len() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "duplicate Raft identity in the M3 fixture",
        ));
    }
    Ok(nodes)
}

fn validate_member_nodes(records: &OwnerRecords, expected: Option<&[u64; 3]>) -> Result<(), Value> {
    let mut observed = BTreeMap::new();
    for row in records
        .values()
        .flat_map(|rows| rows.owner.iter().chain(&rows.redelivery))
    {
        let node = match &row.event {
            Event::Issued { authority, .. }
            | Event::Finished {
                retired_authority: Some(authority),
                ..
            } => authority.node,
            _ => continue,
        };
        let slot = row.member_slot;
        let expected_node = expected.and_then(|nodes| nodes.get(usize::from(slot)).copied());
        if (expected.is_some() && expected_node != Some(node))
            || observed.get(&slot).is_some_and(|&known| known != node)
            || observed
                .iter()
                .any(|(&other, &known)| other != slot && known == node)
        {
            return Err(json!({
                "error":"raft_node_slot_mismatch", "member_slot":slot, "line":row.line,
                "raft_node":node, "expected_raft_node":expected_node,
            }));
        }
        observed.insert(slot, node);
    }
    Ok(())
}

struct OwnerAttempt<'a> {
    context: Option<&'a str>,
    outcome: Outcome,
    issued: Option<Authority>,
    retired: Option<Authority>,
    index: Option<u64>,
    installed_put: Option<[u64; 3]>,
    initial_put: Option<[u64; 4]>,
    put_generation: Option<u64>,
}

fn validate_owner(
    writer_slot: u8,
    applied: bool,
    rows: &[OwnerRow],
) -> Result<Vec<OwnerAttempt<'_>>, &'static str> {
    if rows.is_empty() {
        return Err("missing_owner_trace");
    }
    if rows.iter().any(|row| row.member_slot != writer_slot) {
        return Err("wrong_owner");
    }
    if rows.windows(2).any(|pair| pair[0].line >= pair[1].line) {
        return Err("missing_or_repeated_owner_stage");
    }
    if !matches!(
        rows[0].event,
        Event::Entered {
            refresh_of: None,
            initial_refresh: None,
            confirmation_of: None,
            continuation_of: None,
            redelivery_of: None,
            attempt: None,
        }
    ) {
        return Err("missing_or_repeated_owner_stage");
    }
    let second = rows[1..]
        .iter()
        .position(|row| matches!(row.event, Event::Entered { .. }))
        .map_or(rows.len(), |index| index + 1);
    let first = validate_attempt(&rows[..second], applied && second == rows.len())?;
    if second == rows.len() {
        return Ok(vec![first]);
    }
    let next = validate_attempt(&rows[second..], applied)?;
    let Event::Entered {
        refresh_of,
        initial_refresh: None,
        confirmation_of: None,
        continuation_of: None,
        redelivery_of: None,
        attempt: None,
    } = &rows[second].event
    else {
        return Err("missing_or_repeated_owner_stage");
    };
    if first.outcome != Outcome::Unavailable
        || first.context.is_none()
        || refresh_of.as_deref() != first.context
        || next.context == first.context
        || !first
            .retired
            .zip(first.issued)
            .is_some_and(|(new, old)| new.follows(old))
        || next
            .issued
            .is_some_and(|issued| Some(issued) != first.retired)
    {
        return Err("invalid_read_index_refresh");
    }
    Ok(vec![first, next])
}

fn validate_watched_initial_reads<'a>(
    path: &PutPath,
    rows: &'a [OwnerRow],
    success: bool,
    partition: u32,
    backups: usize,
) -> Result<Vec<OwnerAttempt<'a>>, &'static str> {
    if path.initial_registration.is_some() && path.predecessor_read.is_none() {
        return Err("unexpected_initial_registration");
    }
    let registration = path
        .initial_registration
        .as_ref()
        .or_else(|| {
            path.continuity
                .as_ref()
                .and_then(|watch| watch.get("registration"))
        })
        .ok_or("missing_initial_watch")?;
    let watch = registration["watch"]
        .as_u64()
        .ok_or("missing_initial_watch")?;
    let prior = serde_json::from_value::<Option<confirmation::Prefix>>(
        registration
            .get("prior")
            .ok_or("invalid_initial_watch")?
            .clone(),
    )
    .map_err(|_| "invalid_initial_watch")?;
    let route_epoch = path.direct_route_epoch.ok_or("missing_initial_route")?;
    let registered = &registration["cut"];
    let mut applied_floor = registered["applied"]
        .as_u64()
        .filter(|applied| registered["commit"] == *applied)
        .ok_or("invalid_initial_watch")?;
    let start = path.events.get(1).ok_or("missing_initial_read_event")?;
    let mut remaining = start.remaining_us;
    let mut fences = path.initial_fences.iter();
    let mut path_fences = path.events[1..].chunks_exact(5);
    let mut attempts: Vec<OwnerAttempt<'a>> = Vec::new();
    let mut epoch_spent = false;
    let mut index = 0;
    while index < rows.len() {
        let start = index;
        index += 1;
        while index < rows.len() && !matches!(rows[index].event, Event::Entered { .. }) {
            index += 1;
        }
        let Event::Entered {
            refresh_of,
            initial_refresh,
            confirmation_of: None,
            continuation_of: None,
            redelivery_of: None,
            attempt: None,
        } = &rows[start].event
        else {
            return Err("invalid_initial_read_order");
        };
        let current = validate_attempt(&rows[start..index], success && index == rows.len())?;
        if let Some(previous) = attempts.last() {
            let permit = initial_refresh.as_ref().ok_or("missing_initial_refresh")?;
            if previous.context.is_none()
                || refresh_of.as_deref() != previous.context
                || current
                    .context
                    .is_some_and(|id| attempts.iter().any(|old| old.context == Some(id)))
                || previous.issued != Some(permit.before)
                || current.issued.is_some_and(|issued| issued != permit.after)
                || current.index.is_some_and(|index| index < permit.applied)
                || permit.after.configuration_index > permit.applied
                || permit.applied < applied_floor
                || permit.applied != permit.commit
                || permit.watch != watch
                || permit.watch == 0
                || permit.generations.is_some()
            {
                return Err("invalid_initial_refresh");
            }
            if registration["result"] != "registered"
                || registration["partition"].as_u64() != Some(u64::from(partition))
                || registered["node"].as_u64() != Some(permit.before.node)
                || registered["leader"].as_u64() != permit.before.leader
                || registered["term"].as_u64() != Some(permit.before.term)
                || registered["configuration_index"]
                    .as_u64()
                    .is_none_or(|k| k > permit.before.configuration_index)
                || registered["epoch"].as_u64() != Some(route_epoch)
            {
                return Err("invalid_initial_watch");
            }
            match permit.reason {
                InitialRefreshReason::Epoch
                    if !epoch_spent
                        && permit.before.epoch == route_epoch
                        && permit.after.follows(permit.before) =>
                {
                    epoch_spent = true;
                }
                InitialRefreshReason::Configuration
                    if permit.after.configuration_index > permit.before.configuration_index
                        && Authority {
                            configuration_index: permit.before.configuration_index,
                            ..permit.after
                        } == permit.before => {}
                _ => return Err("invalid_initial_refresh_authority"),
            }
            if permit.source == InitialRefreshSource::Fence {
                let fence = fences.next().ok_or("missing_initial_fence")?;
                let cycle = path_fences.next().ok_or("missing_initial_fence")?;
                let [begin, proof, readiness, checked, refused] = cycle else {
                    return Err("invalid_initial_fence_order");
                };
                if [
                    begin.step(),
                    proof.step(),
                    readiness.step(),
                    checked.step(),
                    refused.step(),
                ] != [
                    ("read_index", "started"),
                    ("read_index", "completed"),
                    ("readiness", "started"),
                    ("readiness", "checked"),
                    ("authority", "refused"),
                ] {
                    return Err("invalid_initial_fence_order");
                }
                let old = Some((permit.before.term, permit.before.epoch));
                let new = Some((permit.after.term, permit.after.epoch));
                let change = permit.after.changes_from(permit.before);
                if previous.outcome != Outcome::Completed
                    || previous.index.is_none_or(|i| i > permit.applied)
                    || Some(fence.context.as_str()) != previous.context
                    || !cycle.iter().all(|event| valid_put_observation(event, old))
                    || refused.authority() != new
                    || !valid_fence_refusal(refused, old, Some(&fence.refusal))
                    || fence.refusal.configuration_changed != change.configuration_index
                    || fence.refusal.leader_changed
                    || fence.refusal.ineligible
                    || fence.refusal.behind
                    || permit.remaining_us > refused.remaining_us
                {
                    return Err("invalid_initial_fence");
                }
                validate_probe_window(&fence.readiness_probes, readiness, Some(checked))?;
                if let Some(first) = fence.readiness_probes.first() {
                    let request = first
                        .request
                        .as_ref()
                        .ok_or("missing_backup_probe_request")?;
                    if request.epoch != permit.before.epoch || request.required != prior {
                        return Err("invalid_initial_readiness_authority");
                    }
                    let roles = path
                        .replication
                        .as_ref()
                        .filter(|_| path.predecessor_read.is_none())
                        .map(|cut| cut.roles.backups.as_slice());
                    coverage_slots(
                        &fence.readiness_probes,
                        request.epoch,
                        partition,
                        request.required,
                        roles,
                        backups,
                        |_, _| Ok(()),
                    )?;
                }
            } else if previous.outcome != Outcome::Unavailable
                || previous.retired != Some(permit.after)
                || previous.index.is_some_and(|index| index > permit.applied)
            {
                return Err("invalid_initial_pending_refresh");
            }
            if permit.remaining_us > remaining {
                return Err("invalid_initial_refresh_deadline");
            }
            remaining = permit.remaining_us;
            applied_floor = permit.applied;
        } else if refresh_of.is_some()
            || initial_refresh.is_some()
            || current.context != path.first_read_context.as_deref()
            || current.index.is_some_and(|index| index < applied_floor)
            || current.issued.is_none_or(|issued| {
                issued.epoch != route_epoch && route_epoch.checked_add(1) != Some(issued.epoch)
            })
        {
            return Err("invalid_initial_read_order");
        }
        attempts.push(current);
    }
    if attempts.len() < 2
        || fences.next().is_some()
        || path.refreshed != epoch_spent
        || path
            .events
            .get(2 + 5 * path.initial_fences.len())
            .is_none_or(|result| result.remaining_us > remaining)
    {
        return Err("invalid_initial_refresh_path");
    }
    if success
        && path.readiness_probes.is_empty()
        && path
            .initial_fences
            .iter()
            .any(|fence| !fence.readiness_probes.is_empty())
    {
        return Err("missing_initial_readiness");
    }
    Ok(attempts)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct InitialTransition {
    cut: ConfirmationWatchCut,
    generation: u64,
    joint: bool,
    reason: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct InitialEpochSummary {
    cut: ConfirmationWatchCut,
    previous_epoch: u64,
    entry_term: u64,
    command: String,
    affects_partition: bool,
    previous_phase: String,
    phase: String,
}

fn validate_initial_epoch_summary(
    path: &PutPath,
    continuity: &Value,
    history: &[InitialTransition],
) -> Result<(), &'static str> {
    let invalid = "invalid_initial_history";
    let last = history.last().ok_or(invalid)?.cut;
    let initial_epoch = history.iter().rfind(|item| item.reason == "epoch");
    let Some(summary) = continuity
        .get("last_epoch_transition")
        .filter(|row| !row.is_null())
    else {
        return if initial_epoch.is_none()
            && path
                .continuations
                .iter()
                .all(|attempt| attempt.last_transition_index == 0)
            && path
                .confirmations
                .iter()
                .all(|attempt| attempt.last_transition_index == 0)
        {
            Ok(())
        } else {
            Err(invalid)
        };
    };
    let summary: InitialEpochSummary =
        serde_json::from_value(summary.clone()).map_err(|_| invalid)?;
    let cut = summary.cut;
    if cut.node != last.node
        || summary.previous_epoch.checked_add(1) != Some(cut.epoch)
        || cut.index != cut.applied
        || cut.configuration_index > cut.index
        || cut.index > cut.commit
        || !(1..=cut.term).contains(&summary.entry_term)
        || !matches!(
            summary.command.as_str(),
            "member" | "leave" | "start" | "cancel" | "promote" | "repair"
        )
        || (summary.command == "cancel" && summary.affects_partition)
    {
        return Err(invalid);
    }

    if cut.epoch == last.epoch {
        let expected = initial_epoch.ok_or(invalid)?.cut;
        // The epoch summary uses the raw leader. Initial history masks a
        // removed leader until the runtime recognizes an eligible one.
        let removed = history
            .iter()
            .position(|item| item.cut == expected)
            .and_then(|position| {
                history[..position]
                    .windows(2)
                    .rfind(|pair| {
                        pair[1].reason == "leader_removed" && pair[1].cut.term == expected.term
                    })
                    .map(|pair| pair[0].cut.leader)
            });
        if (ConfirmationWatchCut {
            leader: expected.leader,
            ..cut
        }) != expected
            || (cut.leader != expected.leader
                && !(expected.leader == 0 && removed == Some(cut.leader)))
            || summary.affects_partition
            || summary.previous_phase != "watching"
            || summary.phase != "watching"
        {
            return Err(invalid);
        }
        return Ok(());
    }

    // A later apply can overwrite the summary once initial preparation is over.
    // Order it after the initial history and, when present, the first install.
    let install: Option<ConfirmationWatchCut> = continuity["fresh_install"]
        .get("cut")
        .map(|value| serde_json::from_value(value.clone()).map_err(|_| invalid))
        .transpose()?;
    let lower = install.unwrap_or(last);
    let expected_phase = if summary.affects_partition {
        "revoked"
    } else if summary.previous_phase == "proposed" {
        "proposal_expired"
    } else {
        summary.previous_phase.as_str()
    };
    if summary.previous_epoch < lower.epoch
        || cut.index <= lower.applied
        || cut.term < lower.term
        || cut.configuration_index < lower.configuration_index
        || cut.commit < lower.commit
        || (cut.term == lower.term
            && lower.leader != 0
            && cut.leader != 0
            && cut.leader != lower.leader)
        || !matches!(
            summary.previous_phase.as_str(),
            "watching" | "proposed" | "proposal_expired" | "applied"
        )
        || summary.phase != expected_phase
        || (summary.affects_partition
            && (continuity["revocation"]["cut"] != continuity["last_epoch_transition"]["cut"]
                || continuity["revocation"]["phase"] != summary.previous_phase
                || !matches!(
                    (
                        summary.command.as_str(),
                        continuity["revocation"]["reason"].as_str()
                    ),
                    ("start", Some("own_task_started"))
                        | (
                            "member",
                            Some(
                                "backup_generation_changed"
                                    | "owner_generation_changed"
                                    | "member_placement_changed"
                            )
                        )
                        | ("leave", Some("member_left_placement_changed"))
                        | ("promote", Some("primary_promoted"))
                        | ("repair", Some("backup_replaced"))
                )))
    {
        return Err(invalid);
    }
    if let Some(invalidation) = continuity["invalidations"]
        .as_array()
        .and_then(|rows| rows.last())
    {
        let transition = &invalidation["transition"];
        let invalidated = transition["cut"]["epoch"].as_u64().ok_or(invalid)?;
        if invalidated > cut.epoch
            || (invalidated == cut.epoch && transition != &continuity["last_epoch_transition"])
        {
            return Err(invalid);
        }
    }
    // A continuation, confirmation or final certificate observed at this
    // epoch bounds the apply cut. An older observation can precede this entry.
    if path.continuations.iter().any(|attempt| {
        (attempt.epoch == cut.epoch
            && !summary.affects_partition
            && attempt.last_transition_index != cut.index)
            || (attempt.epoch >= cut.epoch
                && (attempt.candidate_index < cut.index
                    || attempt.configuration_index < cut.configuration_index))
    }) || path.confirmations.iter().any(|attempt| {
        (attempt.epoch == cut.epoch
            && !summary.affects_partition
            && attempt.last_transition_index != cut.index)
            || (attempt.epoch >= cut.epoch && attempt.candidate_index < cut.index)
    }) || path.certificate_cut.as_ref().is_some_and(|certificate| {
        certificate.epoch >= cut.epoch
            && (certificate.applied < cut.index
                || certificate.commit < cut.commit
                || certificate.configuration_index < cut.configuration_index
                || certificate.term < cut.term)
    }) {
        return Err(invalid);
    }
    Ok(())
}

fn observed_route_epoch(path: &PutPath) -> Option<u64> {
    match (path.direct_route_epoch, path.forwarded_epoch) {
        (Some(epoch), None) | (None, Some(epoch)) => Some(epoch),
        _ => None,
    }
}

fn validate_initial_history(
    path: &PutPath,
    partition: u32,
) -> Result<(u64, Vec<InitialTransition>), &'static str> {
    let invalid = "invalid_initial_history";
    let continuity = path.continuity.as_ref().unwrap_or(&Value::Null);
    let registration = path
        .initial_registration
        .as_ref()
        .unwrap_or(&continuity["registration"]);
    let mut previous: ConfirmationWatchCut =
        serde_json::from_value(registration["cut"].clone()).map_err(|_| invalid)?;
    let watch = registration["watch"]
        .as_u64()
        .filter(|&watch| watch != 0)
        .ok_or(invalid)?;
    if registration["result"] != "registered"
        || registration["partition"] != partition
        || Some(previous.epoch) != observed_route_epoch(path)
        || previous.node == 0
        || previous.index != previous.applied
        || previous.commit != previous.applied
        || previous.configuration_index > previous.applied
    {
        return Err(invalid);
    }
    let history = if path.initial_registration.is_some() {
        registration
    } else {
        continuity
    };
    let transitions: Vec<InitialTransition> = history
        .get("initial_transitions")
        .map(|value| serde_json::from_value(value.clone()).map_err(|_| invalid))
        .transpose()?
        .unwrap_or_default();
    let mut generation = 0u64;
    let mut term_leader = previous.leader;
    let mut joint = registration["initial_joint"].as_bool().ok_or(invalid)?;
    let mut checked = vec![InitialTransition {
        cut: previous,
        generation,
        joint,
        reason: "registration".into(),
    }];
    for transition in transitions {
        let cut = transition.cut;
        let term_or_leader = (cut.term, cut.leader) != (previous.term, previous.leader);
        let configuration = cut.configuration_index > previous.configuration_index;
        let epoch = cut.epoch != previous.epoch;
        let reason = if epoch {
            if previous.epoch.checked_add(1) != Some(cut.epoch)
                || cut.index <= previous.applied
                || configuration
                || term_or_leader
            {
                return Err(invalid);
            }
            "epoch"
        } else if configuration && term_or_leader {
            if cut.term != previous.term || cut.leader != 0 || previous.leader == 0 {
                return Err(invalid);
            }
            "leader_removed"
        } else if configuration {
            "configuration"
        } else if cut.term > previous.term {
            "term_changed"
        } else if previous.leader != 0 && cut.leader == 0 {
            "leader_lost"
        } else if previous.leader == 0
            && cut.leader != 0
            && (term_leader == 0 || term_leader == cut.leader)
        {
            "leader_restored"
        } else {
            return Err(invalid);
        };
        generation += u64::from(term_or_leader);
        if transition.reason != reason
            || transition.generation != generation
            || cut.node != previous.node
            || cut.term < previous.term
            || cut.configuration_index < previous.configuration_index
            || cut.applied < previous.applied
            || cut.commit < previous.commit
            || cut.index != cut.applied
            || cut.index > cut.commit
            || cut.configuration_index > cut.applied
            || (!configuration && joint != transition.joint)
            || (configuration
                && (cut.configuration_index != cut.index || cut.index <= previous.applied))
        {
            return Err(invalid);
        }
        if cut.term > previous.term || cut.leader != 0 {
            term_leader = cut.leader;
        }
        joint = transition.joint;
        previous = cut;
        checked.push(transition);
    }
    if path.initial_registration.is_none() {
        validate_initial_epoch_summary(path, continuity, &checked)?;
    }
    let changes = watch_authority_changes(history).map_err(|_| invalid)?;
    if changes.len() < generation as usize
        || ((path.initial_registration.is_some() || !continuity["fresh_install"].is_object())
            && changes.len() != generation as usize)
    {
        return Err(invalid);
    }
    let mut term_leader = checked[0].cut.leader;
    for (pair, change) in checked
        .windows(2)
        .filter(|pair| pair[0].generation != pair[1].generation)
        .zip(&changes)
    {
        let before = pair[0].cut;
        let after = &pair[1];
        let old = &change.previous;
        if change.watch != watch
            || change.partition != partition
            || change.phase != "watching"
            || change.generation != after.generation
            || change.reason != after.reason
            || change.cut != after.cut
            || !valid_authority_role(change)
            || !valid_initial_authority_source(change, term_leader)
            || (old.term, old.leader, old.epoch, old.configuration_index)
                != (
                    before.term,
                    before.leader,
                    before.epoch,
                    before.configuration_index,
                )
        {
            return Err(invalid);
        }
        if after.cut.term > before.term || after.cut.leader != 0 {
            term_leader = after.cut.leader;
        }
    }
    Ok((watch, checked))
}

fn valid_authority_role(change: &ConfirmationAuthorityChange) -> bool {
    match change.role.as_str() {
        "leader" => change.cut.leader == change.cut.node,
        "candidate" | "pre_candidate" => change.cut.leader == 0,
        "follower" => true,
        _ => false,
    }
}

fn valid_initial_authority_source(change: &ConfirmationAuthorityChange, term_leader: u64) -> bool {
    if change.reason == "leader_removed" {
        return change.source.as_ref().is_some_and(|(source, from, term)| {
            source == "configuration" && *from == 0 && *term == 0
        });
    }
    let Some((source, from, term)) = &change.source else {
        return true;
    };
    match source.as_str() {
        "MsgTimeoutNow" => {
            *from != 0
                && *term >= change.previous.term
                && *term < change.cut.term
                && (*term != change.previous.term || term_leader == 0 || *from == term_leader)
                && change.reason == "term_changed"
                && change.role == "candidate"
        }
        "tick" | "campaign" => *from == 0 && *term == 0,
        "transfer" => *from != 0 && *term == 0,
        "MsgAppend" | "MsgHeartbeat" => {
            *from != 0 && *from == change.cut.leader && *term == change.cut.term
        }
        "MsgRequestVote" | "MsgRequestVoteResponse" | "inbound" => *from != 0,
        _ => false,
    }
}

fn validate_initial_authority_waits(
    path: &PutPath,
    reads: &[OwnerAttempt<'_>],
    refresh_times: &[u64],
    retired_contexts: &BTreeSet<&str>,
    started: &PutEvent,
    result: &PutEvent,
) -> Result<(), &'static str> {
    let invalid = "invalid_initial_authority_waits";
    let waits = &path.initial_authority_waits;
    let expired = result.step() == ("read_index", "deadline_expired");
    let overrun = path.initial_wait_deadline_overrun_ns;
    if overrun.is_some() != (expired && !waits.is_empty()) || (expired && result.remaining_us != 0)
    {
        return Err(invalid);
    }
    let remaining_us = |ns: i64| (ns.max(0) as u64) / 1000;
    let mut previous = None;
    let mut delay_ns = 5_000_000;
    for wait in waits {
        let position = match wait.after_context.as_deref() {
            Some(context) => {
                if !retired_contexts.contains(context) {
                    return Err(invalid);
                }
                reads
                    .iter()
                    .position(|read| read.context == Some(context))
                    .ok_or(invalid)?
                    + 1
            }
            None => 0,
        };
        if let Some((last_position, last_woke)) = previous {
            if position < last_position || wait.started_remaining_ns > last_woke || last_woke <= 0 {
                return Err(invalid);
            }
            delay_ns = if position == last_position {
                (delay_ns * 2).min(20_000_000)
            } else {
                5_000_000
            };
        }
        let next = if position == 0 {
            refresh_times.first()
        } else {
            refresh_times.get(position - 1)
        };
        if remaining_us(wait.started_remaining_ns) > started.remaining_us
            || wait.scheduled_remaining_ns
                != wait.started_remaining_ns.saturating_sub(delay_ns).max(0)
            || wait.woke_remaining_ns > wait.started_remaining_ns.min(wait.scheduled_remaining_ns)
            || remaining_us(wait.woke_remaining_ns) < next.copied().unwrap_or(result.remaining_us)
            || (wait.woke_remaining_ns <= 0
                && (position != reads.len()
                    || overrun.is_none_or(|ns| wait.woke_remaining_ns.unsigned_abs() > ns)))
        {
            return Err(invalid);
        }
        previous = Some((position, wait.woke_remaining_ns));
    }
    Ok(())
}

fn validate_initial_fence(
    path: &PutPath,
    previous: &OwnerAttempt<'_>,
    permit: &InitialRefresh,
    number: usize,
    history: &[InitialTransition],
    position: usize,
    partition: u32,
) -> Result<(), &'static str> {
    let invalid = "invalid_observed_initial_read";
    let new_g = history[position].generation;
    let fence = path.initial_fences.get(number).ok_or(invalid)?;
    let base = 1 + number * 5;
    let cycle = path.events.get(base..base + 5).ok_or(invalid)?;
    let [begin, completed, readiness, checked, refused] = cycle else {
        return Err(invalid);
    };
    let old = Some((permit.before.term, permit.before.epoch));
    let new = Some((permit.after.term, permit.after.epoch));
    let refusal = &fence.refusal;
    let recorded = fence.refresh.as_ref().ok_or(invalid)?;
    if recorded.remaining_us != refused.remaining_us
        || permit.remaining_us > recorded.remaining_us
        || *recorded
            != (InitialRefresh {
                remaining_us: recorded.remaining_us,
                ..permit.clone()
            })
    {
        return Err(invalid);
    }
    let fence_leader = permit.fence_leader.ok_or(invalid)?;
    // Removing a leader updates the observed cut before Raft clears its raw leader ID.
    let removed_leader = history[..=position].windows(2).rev().find_map(|pair| {
        (pair[1].generation == new_g && pair[1].reason == "leader_removed")
            .then_some(pair[0].cut.leader)
    });
    if previous.outcome != Outcome::Completed
        || Some(fence.context.as_str()) != previous.context
        || [
            begin.step(),
            completed.step(),
            readiness.step(),
            checked.step(),
            refused.step(),
        ] != [
            ("read_index", "started"),
            ("read_index", "completed"),
            ("readiness", "started"),
            ("readiness", "checked"),
            ("authority", "refused"),
        ]
        || !cycle[..4]
            .iter()
            .all(|event| valid_put_observation(event, old))
        || refused.authority() != new
        || refusal.behind
        || refusal.precondition
        || refusal.term_changed != (permit.before.term != permit.after.term)
        || (fence_leader != permit.after.leader.unwrap_or(0)
            && (permit.after.leader.is_some() || Some(fence_leader) != removed_leader))
        || refusal.leader_changed != (permit.before.leader != Some(fence_leader))
        || refusal.ineligible != (fence_leader == 0)
        || refusal.epoch_changed != (permit.before.epoch != permit.after.epoch)
        || refusal.configuration_changed
            != (permit.before.configuration_index != permit.after.configuration_index)
        || permit.remaining_us > refused.remaining_us
    {
        return Err(invalid);
    }
    validate_probe_window(&fence.readiness_probes, readiness, Some(checked))?;
    if !fence.readiness_probes.is_empty() {
        let registration = path
            .initial_registration
            .as_ref()
            .or_else(|| {
                path.continuity
                    .as_ref()
                    .and_then(|watch| watch.get("registration"))
            })
            .ok_or(invalid)?;
        let prior = serde_json::from_value(registration["prior"].clone()).map_err(|_| invalid)?;
        let roles: Vec<_> = registration["backups"]
            .as_array()
            .ok_or(invalid)?
            .iter()
            .map(|role| {
                Ok(Role {
                    node: role["node"].as_u64().ok_or(invalid)?,
                    generation: role["generation"].as_u64().ok_or(invalid)?,
                })
            })
            .collect::<Result<_, &'static str>>()?;
        coverage_slots(
            &fence.readiness_probes,
            permit.before.epoch,
            partition,
            prior,
            Some(&roles),
            roles.len(),
            |_, _| Ok(()),
        )?;
    }
    Ok(())
}

fn initial_pending_retirement(
    read: &OwnerAttempt<'_>,
    history: &[InitialTransition],
    issued_position: usize,
) -> Option<usize> {
    let retired = read.retired?;
    history
        .windows(2)
        .enumerate()
        .skip(issued_position)
        .find_map(|(index, pair)| {
            let next = &pair[1];
            let cut = next.cut;
            let raw_leader = retired.leader.unwrap_or(0);
            (cut.node == retired.node
                && cut.term == retired.term
                && cut.epoch == retired.epoch
                && cut.configuration_index == retired.configuration_index
                && (cut.leader == raw_leader
                    || (next.reason == "leader_removed" && raw_leader == pair[0].cut.leader)))
                .then_some(index + 1)
        })
}

fn validate_observed_initial_reads<'a>(
    path: &PutPath,
    rows: &'a [OwnerRow],
    success: bool,
    partition: u32,
) -> Result<Vec<OwnerAttempt<'a>>, &'static str> {
    let invalid = "invalid_observed_initial_read";
    let (watch, history) = validate_initial_history(path, partition)?;
    if path.refreshed || (path.initial_registration.is_some() && path.predecessor_read.is_none()) {
        return Err(invalid);
    }
    let started = path.events.get(1).ok_or(invalid)?;
    let locate = |authority: Authority, generation: u64| {
        history.iter().position(|item| {
            let cut = item.cut;
            authority.eligible == (cut.leader != 0)
                && (
                    cut.node,
                    cut.term,
                    cut.leader,
                    cut.epoch,
                    cut.configuration_index,
                    item.generation,
                ) == (
                    authority.node,
                    authority.term,
                    authority.leader.unwrap_or(0),
                    authority.epoch,
                    authority.configuration_index,
                    generation,
                )
        })
    };
    let mut last_position = None;
    let mut remaining = started.remaining_us;
    let mut reads: Vec<OwnerAttempt<'a>> = Vec::new();
    let mut refresh_times = Vec::new();
    let mut fences = 0;
    let mut retired_contexts = BTreeSet::new();
    let mut pending_retirement = None;
    let mut cursor = 0;
    while cursor < rows.len() {
        let start = cursor;
        cursor += 1;
        while cursor < rows.len() && !matches!(rows[cursor].event, Event::Entered { .. }) {
            cursor += 1;
        }
        let current = validate_attempt(&rows[start..cursor], success && cursor == rows.len())?;
        let Event::Entered {
            refresh_of,
            initial_refresh,
            confirmation_of: None,
            continuation_of: None,
            redelivery_of: None,
            attempt: None,
        } = &rows[start].event
        else {
            return Err(invalid);
        };
        let retired_position = if let Some(previous) = reads.last() {
            let permit = initial_refresh.as_ref().ok_or(invalid)?;
            let [old_g, new_g] = permit.generations.ok_or(invalid)?;
            let position = locate(permit.after, new_g).ok_or(invalid)?;
            if previous.context.is_none()
                || previous.context != refresh_of.as_deref()
                || previous.issued != Some(permit.before)
                || previous.initial_put.is_none_or(|[_, g, _, _]| g != old_g)
                || permit.watch != watch
                || permit.reason != InitialRefreshReason::Observed
                || permit.applied > permit.commit
                || permit.applied < history[position].cut.applied
                || previous.index.is_some_and(|index| index > permit.applied)
                || last_position.is_none_or(|last| position <= last)
                || permit.remaining_us > remaining
            {
                return Err(invalid);
            }
            if permit.source == InitialRefreshSource::Fence {
                validate_initial_fence(
                    path, previous, permit, fences, &history, position, partition,
                )?;
                fences += 1;
                retired_contexts.insert(previous.context.ok_or(invalid)?);
            } else if pending_retirement != Some(position) {
                return Err(invalid);
            }
            remaining = permit.remaining_us;
            refresh_times.push(remaining);
            Some(position)
        } else {
            if refresh_of.is_some()
                || initial_refresh.is_some()
                || path
                    .first_read_context
                    .as_deref()
                    .is_some_and(|first| current.context != Some(first))
            {
                return Err(invalid);
            }
            None
        };
        if let Some(issued) = current.issued {
            let [id, generation, index, term] = current.initial_put.ok_or(invalid)?;
            let position = locate(issued, generation).ok_or(invalid)?;
            if id != watch
                || term != issued.term
                || history[position].joint
                || index < issued.configuration_index
                || index < history[position].cut.commit
                || initial_refresh
                    .as_ref()
                    .is_some_and(|permit| index < permit.applied)
                || current.index.is_some_and(|proof| proof < index)
                || retired_position.is_some_and(|retired| position < retired)
                || current
                    .context
                    .is_some_and(|context| reads.iter().any(|old| old.context == Some(context)))
                || (current.outcome == Outcome::Completed
                    && current.put_generation != Some(generation))
            {
                return Err(invalid);
            }
            last_position = Some(position);
            pending_retirement = None;
            if current.outcome == Outcome::Unavailable {
                if let Some(generation) = current.put_generation {
                    let retirement =
                        initial_pending_retirement(&current, &history, position).ok_or(invalid)?;
                    if history[retirement].generation != generation {
                        return Err(invalid);
                    }
                    pending_retirement = Some(retirement);
                    retired_contexts.insert(current.context.ok_or(invalid)?);
                }
            }
        } else if cursor != rows.len() || success {
            return Err(invalid);
        }
        reads.push(current);
    }
    if path.forwarded_epoch.is_some() {
        if reads.iter().filter(|read| read.issued.is_some()).count() > 8 {
            return Err("forward_initial_read_limit");
        }
        let mut retries = BTreeMap::<usize, usize>::new();
        for probes in path
            .initial_fences
            .iter()
            .map(|fence| &fence.readiness_probes)
            .chain(std::iter::once(&path.readiness_probes))
        {
            for pair in probes
                .windows(2)
                .filter(|pair| pair[0].slot == pair[1].slot)
            {
                let spent = retries.entry(pair[0].slot).or_default();
                *spent += 1;
                if *spent > 2 {
                    return Err("forward_initial_probe_limit");
                }
            }
        }
    }
    let result = path
        .events
        .get(2 + 5 * path.initial_fences.len())
        .ok_or(invalid)?;
    if let Some(fence) = path.initial_fences.get(fences) {
        let previous = reads.last().ok_or(invalid)?;
        let permit = fence.refresh.as_ref().ok_or(invalid)?;
        let [old_g, new_g] = permit.generations.ok_or(invalid)?;
        let position = locate(permit.after, new_g).ok_or(invalid)?;
        if success
            || result.step() != ("read_index", "deadline_expired")
            || path.events.len() != 4 + 5 * path.initial_fences.len()
            || path.replication.is_some()
            || !path.replica_applies.is_empty()
            || !path.replica_acks.is_empty()
            || path.continuity.as_ref().is_some_and(|watch| {
                !watch["fresh_install"].is_null() || !watch["proposal"].is_null()
            })
            || path
                .initial_authority_waits
                .last()
                .is_none_or(|wait| wait.after_context.as_deref() != previous.context)
            || permit.source != InitialRefreshSource::Fence
            || permit.reason != InitialRefreshReason::Observed
            || permit.watch != watch
            || previous.issued != Some(permit.before)
            || previous.initial_put.is_none_or(|[_, g, _, _]| g != old_g)
            || last_position.is_none_or(|last| position <= last)
            || permit.applied > permit.commit
            || permit.applied < history[position].cut.applied
            || previous.index.is_some_and(|index| index > permit.applied)
            || permit.remaining_us > remaining
        {
            return Err(invalid);
        }
        validate_initial_fence(
            path, previous, permit, fences, &history, position, partition,
        )?;
        retired_contexts.insert(previous.context.ok_or(invalid)?);
        fences += 1;
    }
    validate_initial_authority_waits(
        path,
        &reads,
        &refresh_times,
        &retired_contexts,
        started,
        result,
    )?;
    if fences != path.initial_fences.len()
        || (success
            && (last_position != Some(history.len() - 1) || path.first_read_context.is_none()))
        || result.remaining_us > remaining
        || (reads.is_empty() && path.initial_authority_waits.is_empty())
    {
        return Err(invalid);
    }
    if success
        && path.readiness_probes.is_empty()
        && path
            .initial_fences
            .iter()
            .any(|fence| !fence.readiness_probes.is_empty())
    {
        return Err("missing_initial_readiness");
    }
    if path.predecessor_read.is_none() {
        if let Some((watch, image)) = path
            .continuity
            .as_ref()
            .and_then(|watch| watch.get("fresh_install").map(|image| (watch, image)))
        {
            let proof = reads.last().ok_or(invalid)?;
            let [_, generation, issued_index, _] = proof.initial_put.ok_or(invalid)?;
            let cut: ConfirmationWatchCut =
                serde_json::from_value(image["cut"].clone()).map_err(|_| invalid)?;
            let authority = proof.issued.ok_or(invalid)?;
            let context: [u8; 16] =
                serde_json::from_value(image["proof_context"].clone()).map_err(|_| invalid)?;
            let prefix: confirmation::Prefix =
                serde_json::from_value(image["prefix"].clone()).map_err(|_| invalid)?;
            let prior: Option<confirmation::Prefix> =
                serde_json::from_value(image.get("prior").ok_or(invalid)?.clone())
                    .map_err(|_| invalid)?;
            if image["generation"] != generation
                || image["prepare_started"] != true
                || prefix.partition != partition
                || prefix.epoch != cut.epoch
                || !prefix_follows(prefix, prior)
                || watch["registration"].get("prior") != image.get("prior")
                || path.replication.as_ref().is_some_and(|replication| {
                    prefix != replication.prefix || prior != replication.prior
                })
                || proof.outcome != Outcome::Completed
                || proof.context != Some(format!("{:032x}", u128::from_be_bytes(context)).as_str())
                || (
                    cut.node,
                    cut.term,
                    Some(cut.leader),
                    cut.epoch,
                    cut.configuration_index,
                ) != (
                    authority.node,
                    authority.term,
                    authority.leader,
                    authority.epoch,
                    authority.configuration_index,
                )
                || cut.index != cut.applied
                || cut.applied != cut.commit
                || watch["proposal"]["cut"]["applied"]
                    .as_u64()
                    .is_some_and(|applied| applied < cut.applied)
                || watch["effect_index"]
                    .as_u64()
                    .is_some_and(|effect| effect <= cut.applied)
                || proof
                    .index
                    .is_none_or(|index| cut.applied < index || index < issued_index)
            {
                return Err(invalid);
            }
        }
    }
    Ok(reads)
}

fn validate_attempt(rows: &[OwnerRow], applied: bool) -> Result<OwnerAttempt<'_>, &'static str> {
    let (issued, issued_authority, installed_put, initial_put, finished) = match rows {
        [OwnerRow {
            event: Event::Entered { .. },
            ..
        }, finished] => (None, None, None, None, &finished.event),
        [OwnerRow {
            event: Event::Entered { .. },
            ..
        }, OwnerRow {
            event:
                Event::Issued {
                    context,
                    authority,
                    installed_put,
                    initial_put,
                },
            ..
        }, finished] => (
            Some(context.as_str()),
            Some(*authority),
            *installed_put,
            *initial_put,
            &finished.event,
        ),
        _ => return Err("missing_or_repeated_owner_stage"),
    };
    let Event::Finished {
        context,
        outcome,
        caller,
        retirement,
        index,
        authority_changes,
        retired_authority,
        put_generation,
    } = finished
    else {
        return Err("missing_or_repeated_owner_stage");
    };
    let installed = matches!(
        &rows[0].event,
        Event::Entered {
            continuation_of: Some(_),
            ..
        } | Event::Entered {
            redelivery_of: Some(_),
            ..
        }
    );
    if (!installed && installed_put.is_some())
        || (installed && initial_put.is_some())
        || (installed_put.is_none() && initial_put.is_none() && put_generation.is_some())
    {
        return Err("unbound_installed_read");
    }
    if issued != context.as_deref()
        || issued.is_some_and(|id| {
            id.len() != 32
                || !id
                    .bytes()
                    .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
        })
    {
        return Err("owner_context_mismatch");
    }
    if applied && *outcome != Outcome::Completed {
        return Err("applied_without_read_index");
    }
    if *outcome == Outcome::BeginRuntime {
        // Driving Ready can fail after submitting a context inside Raft.
        return Err("unobserved_runtime_failure");
    }
    let terminal_matches = match (issued, outcome, caller, retirement) {
        (
            None,
            Outcome::BeginUnavailable | Outcome::BeginBusy | Outcome::Timeout | Outcome::Cancelled,
            None,
            None,
        ) => index.is_none() && authority_changes.is_none() && retired_authority.is_none(),
        (
            Some(_),
            Outcome::Completed,
            Some(Caller::Completed),
            Some(Retirement::AppliedDelivered),
        )
        | (
            Some(_),
            Outcome::Unavailable,
            Some(Caller::ChannelClosed),
            Some(Retirement::AuthorityChanged),
        )
        | (Some(_), Outcome::Timeout, Some(Caller::TimedOut), Some(_))
        | (Some(_), Outcome::Cancelled, Some(Caller::Dropped), Some(_)) => {
            issued_authority
                .zip(*retired_authority)
                .is_some_and(|(issued, retired)| {
                    issued.node != 0
                        && issued.node == retired.node
                        && issued.eligible
                        && issued.leader.is_some_and(|id| id != 0)
                        && authority_changes.as_ref() == Some(&retired.changes_from(issued))
                        && (!matches!(retirement, Some(Retirement::AuthorityChanged))
                            || issued != retired
                            || installed_put.is_some_and(|[_, _, generation]| {
                                *put_generation != Some(generation)
                            })
                            || initial_put.is_some_and(|[_, generation, _, _]| {
                                *put_generation != Some(generation)
                            }))
                        && (!matches!(
                            retirement,
                            Some(Retirement::AppliedDelivered | Retirement::AppliedUndelivered)
                        ) || issued == retired)
                })
                && *index != Some(0)
                && (!matches!(
                    retirement,
                    Some(Retirement::AppliedDelivered | Retirement::AppliedUndelivered)
                ) || index.is_some())
        }
        _ => false,
    };
    if !terminal_matches {
        return Err("invalid_owner_termination");
    }
    Ok(OwnerAttempt {
        context: issued,
        outcome: *outcome,
        issued: issued_authority,
        retired: *retired_authority,
        index: *index,
        installed_put,
        initial_put,
        put_generation: *put_generation,
    })
}

#[derive(Clone, Copy)]
struct WriterAttempt<'a> {
    writer_slot: u8,
    partition: u32,
    seq: u64,
    outcome: &'a str,
    error_code: Option<&'a str>,
    retry_advice: Option<&'a str>,
    peer_rejected: bool,
    value_sha256: Option<&'a str>,
}

impl WriterAttempt<'_> {
    /// The SDK and the stand use equal timers, so either one can stop the wait.
    fn expired_locally(&self) -> bool {
        self.outcome == "local_timeout"
            || self.outcome == "sdk_error"
                && !self.peer_rejected
                && self.error_code == Some("DeadlineExceeded")
                && self.retry_advice == Some("Never")
    }
}

fn sdk_request(row: &RequestStages, writer_slot: u8) -> Result<Invocation, &'static str> {
    if row.invoke_submit_ns.is_none() || row.grpc_send_poll_ns.is_none() {
        return Err("missing_sdk_submit_or_send");
    }
    if row.generation != writer_generation(writer_slot) || row.correlation == 0 {
        return Err("invalid_sdk_identity");
    }
    Ok((row.generation, row.correlation))
}

fn sdk_completion(row: &RequestStages, attempt: WriterAttempt<'_>) -> Result<(), &'static str> {
    let response_recorded = match attempt.outcome {
        "applied" | "rejected" => {
            row.grpc_decoded_response_ns.is_some() && row.invoke_done_ns.is_some()
        }
        _ if attempt.expired_locally() => row.invoke_done_ns.is_none(),
        // The SDK propagates a refusal before reaching invoke_done.
        "sdk_error" if !attempt.peer_rejected => return Err("sdk_error_without_peer_refusal"),
        "sdk_error" => row.grpc_decoded_response_ns.is_some() && row.invoke_done_ns.is_none(),
        _ => return Err("unknown_sdk_outcome"),
    };
    if !response_recorded {
        return Err("missing_sdk_response");
    }
    let stamps = [
        row.invoke_submit_ns,
        row.grpc_send_poll_ns,
        row.grpc_decoded_response_ns,
        row.invoke_done_ns,
    ];
    if !stamps.into_iter().flatten().is_sorted() {
        return Err("invalid_sdk_trace_order");
    }
    Ok(())
}

type PutStep<'a> = (&'a str, &'a str);

impl PutEvent {
    fn step(&self) -> PutStep<'_> {
        (&self.stage, &self.outcome)
    }

    fn authority(&self) -> Option<(u64, u64)> {
        self.term.zip(self.epoch)
    }
}

// The path grammar permits another backup pair. The fixture checks its exact count.
fn valid_put_transition(previous: PutStep<'_>, next: PutStep<'_>) -> bool {
    let delivery_result = |step: PutStep<'_>| {
        matches!(
            step,
            (
                "redelivery",
                "submitted"
                    | "possibly_submitted"
                    | "admission_refused"
                    | "temporarily_unavailable"
                    | "storage_unavailable"
                    | "image_unverified"
                    | "read_index_refused"
                    | "cut_changed"
            )
        )
    };
    if next == ("redelivery", "started") {
        return matches!(previous, ("certificate", "waiting" | "term_changed"))
            || delivery_result(previous);
    }
    if previous == ("redelivery", "started") {
        return delivery_result(next) || next == ("deadline", "expired");
    }
    if delivery_result(previous) {
        return valid_put_transition(("certificate", "waiting"), next);
    }
    if next.0 == "continuation" {
        return matches!(
            (previous, next.1),
            (
                ("local_authority" | "proposal", "refused")
                    | ("backup", "failed")
                    | ("certificate", "epoch_changed_without_exact")
                    | (
                        "continuation",
                        "fenced"
                            | "cut_changed"
                            | "cut_refused"
                            | "read_index_refused"
                            | "authority_changed"
                            | "coverage_refused",
                    ),
                "retain" | "reinstall" | "permit_refused" | "cut_unchanged",
            ) | (
                ("backup", "confirmed")
                    | ("continuation", "ready")
                    | ("local_authority", "accepted"),
                "authority_changed",
            ) | (("local_authority", "accepted"), "permit_refused",)
                | (
                    ("continuation", "retain" | "reinstall" | "coverage_exact"),
                    "coverage_exact"
                        | "coverage_refused"
                        | "read_index_refused"
                        | "snapshot_unavailable"
                        | "cut_changed"
                        | "route_refused"
                        | "storage_unavailable"
                        | "image_unverified"
                        | "cut_refused"
                        | "install_failed"
                        | "flush_started"
                        | "ready"
                        | "fenced",
                )
                | (
                    ("continuation", "flush_started"),
                    "durable" | "flush_failed"
                )
                | (
                    ("continuation", "durable"),
                    "ready" | "fenced" | "image_unverified"
                )
        );
    }
    if previous == ("continuation", "ready") {
        return matches!(
            next,
            ("backup", "started" | "transport_missing") | ("deadline", "expired")
        );
    }
    if next == ("deadline", "expired") {
        return matches!(
            previous,
            ("local_authority", "accepted" | "refused")
                | ("continuation", _)
                | ("proposal", "refused")
                | ("certificate", "epoch_changed_without_exact")
                | ("backup", "started" | "confirmed")
                | ("proposal", "started" | "admitted" | "runtime_unknown")
                | (
                    "certificate",
                    "waiting"
                        | "term_changed"
                        | "observed"
                        | "epoch_changed_exact"
                        | "configuration_changed_exact"
                )
        );
    }
    matches!(
        (previous, next),
        (
            ("owner", "entered"),
            (
                "owner",
                "write_busy" | "partition_missing" | "partition_busy"
            ) | ("read_index", "started")
        ) | (
            ("read_index", "started"),
            ("read_index", "completed" | "refused" | "deadline_expired")
        ) | (("read_index", "completed"), ("readiness", "started"))
            | (("readiness", "started"), ("readiness", "checked"))
            | (
                ("readiness", "checked"),
                ("prepare", "gate_refused" | "storage_busy")
                    | ("authority", "accepted" | "refused")
            )
            | (
                ("authority", "accepted"),
                ("route", "updated_under_proof")
                    | (
                        "prepare",
                        "started"
                            | "refreshed_route_refused"
                            | "deadline_expired"
                            | "predecessor_uncertified"
                            | "predecessor_route_refused"
                    )
            )
            | (("route", "updated_under_proof"), ("prepare", "started"))
            | (
                ("prepare", "started"),
                // PLAN-022 finishes an earlier write first, then prepares again.
                ("local_install", "started")
                    | (
                        "prepare",
                        "predecessor_finished"
                            | "predecessor_failed"
                            | "roster_refused"
                            | "route_epoch_refused"
                            | "placement_missing"
                            | "owner_refused"
                            | "journal_unavailable"
                            | "prior_unverified"
                            | "pending_reuse_refused"
                            | "identity_epoch_refused"
                            | "promotion_unready"
                            | "prior_read_failed"
                            | "version_exhausted"
                            | "clock_refused"
                            | "record_refused"
                    )
            )
            | (
                ("prepare", "predecessor_finished"),
                (
                    "prepare",
                    "storage_busy"
                        | "predecessor_uncertified"
                        | "predecessor_route_refused"
                        | "refreshed_route_refused"
                ) | ("authority", "accepted" | "refused")
            )
            | (
                ("local_install", "started"),
                (
                    "local_install",
                    "pending" | "failed" | "busy" | "snapshot_capacity"
                )
            )
            | (
                ("local_install", "pending"),
                ("local_flush", "started" | "gate_refused")
            )
            | (
                ("local_flush", "started"),
                ("local_flush", "durable" | "failed")
            )
            | (
                ("local_flush", "durable"),
                (
                    "local_authority",
                    "accepted" | "image_unverified" | "refused"
                )
            )
            | (
                ("local_authority", "accepted"),
                ("backup", "started" | "transport_missing")
            )
            | (
                ("backup", "started"),
                ("backup", "confirmed" | "failed" | "mismatch")
            )
            | (
                ("backup", "confirmed"),
                ("proposal", "started") | ("backup", "gate_refused" | "started")
            )
            | (
                ("proposal", "started"),
                (
                    "proposal",
                    "admitted"
                        | "subscription_refused"
                        | "storage_unavailable"
                        | "deadline_expired"
                        | "image_unverified"
                        | "refused"
                        | "runtime_unknown"
                )
            )
            | (
                ("proposal", "admitted" | "runtime_unknown"),
                ("certificate", "waiting") | ("proposal", "gate_refused")
            )
            | (
                ("certificate", "waiting" | "observed"),
                ("certificate", "term_changed")
            )
            | (
                ("certificate", "waiting" | "term_changed"),
                (
                    "certificate",
                    "observed"
                        | "snapshot_unavailable"
                        | "epoch_changed_exact"
                        | "configuration_changed_exact"
                        | "epoch_changed_without_exact"
                        | "progress_closed"
                        | "gate_refused"
                        | "validation_refused"
                )
            )
            | (
                (
                    "certificate",
                    "epoch_changed_exact" | "configuration_changed_exact"
                ),
                ("certificate", "confirmed_after_epoch_change")
            )
            | (
                ("certificate", "configuration_changed_exact"),
                ("certificate", "confirmed_after_configuration_change")
            )
            | (
                (
                    "certificate",
                    "epoch_changed_exact" | "configuration_changed_exact"
                ),
                ("certificate", "confirmed_after_authority_change")
            )
            | (
                ("certificate", "observed"),
                (
                    "certificate",
                    "epoch_changed_exact" | "configuration_changed_exact"
                )
            )
            | (
                ("certificate", "observed"),
                (
                    "certificate",
                    "gate_refused" | "validation_refused" | "deadline_expired"
                )
            )
    )
}

fn has_no_installed_put(path: &PutPath) -> bool {
    let watch = path.continuity.as_ref().unwrap_or(&Value::Null);
    path.replication.is_none()
        && path.continuations.is_empty()
        && path.confirmations.is_empty()
        && path.certificate_cut.is_none()
        && path.replica_applies.is_empty()
        && path.replica_acks.is_empty()
        && [
            "fresh_install",
            "proposal",
            "proposals",
            "effect_index",
            "effect_cut",
        ]
        .iter()
        .all(|field| watch[*field].is_null())
        && !path
            .events
            .iter()
            .any(|event| event.step() == ("local_install", "pending"))
}

fn valid_put_decision(last: PutStep<'_>, decision: &PutEvent, path: &PutPath) -> bool {
    if last == ("prepare", "forwarded_route_refused") {
        return decision.outcome == "before_apply"
            && path
                .forwarded_epoch
                .zip(path.start_epoch)
                .is_some_and(|(routed, read)| routed <= read)
            && has_no_installed_put(path);
    }
    if matches!(last, ("prepare" | "local_install", "started"))
        && decision.outcome == "before_apply"
    {
        return path.decision_remaining_ns == Some(0)
            && decision.remaining_us == 0
            && path
                .predecessor_read
                .as_ref()
                .is_some_and(|read| read.proof_index.is_some())
            && path
                .events
                .iter()
                .any(|event| event.step() == ("prepare", "predecessor_finished"))
            && has_no_installed_put(path);
    }
    matches!(
        (last, decision.outcome.as_str()),
        (
            (
                "owner",
                "write_busy" | "partition_missing" | "partition_busy"
            ) | ("read_index", "refused" | "deadline_expired")
                | ("authority", "refused")
                | (
                    "prepare",
                    "gate_refused"
                        | "storage_busy"
                        | "refreshed_route_refused"
                        | "deadline_expired"
                        | "predecessor_failed"
                        | "predecessor_uncertified"
                        | "predecessor_route_refused"
                        | "roster_refused"
                        | "route_epoch_refused"
                        | "placement_missing"
                        | "owner_refused"
                        | "journal_unavailable"
                        | "prior_unverified"
                        | "pending_reuse_refused"
                        | "promotion_unready"
                        | "prior_read_failed"
                        | "version_exhausted"
                        | "clock_refused"
                        | "record_refused"
                )
                | ("local_install", "busy"),
            "before_apply"
        ) | (
            (
                "certificate",
                "observed"
                    | "confirmed_after_epoch_change"
                    | "confirmed_after_configuration_change"
                    | "confirmed_after_authority_change"
            ),
            "success"
        ) | (
            ("prepare", "identity_epoch_refused") | ("local_install", "snapshot_capacity"),
            "refused"
        ) | (
            ("local_install", "failed")
                | ("local_flush", "gate_refused" | "failed")
                | ("local_authority", "image_unverified" | "refused")
                | (
                    "backup",
                    "transport_missing" | "failed" | "mismatch" | "gate_refused"
                )
                | (
                    "proposal",
                    "subscription_refused"
                        | "storage_unavailable"
                        | "deadline_expired"
                        | "image_unverified"
                        | "refused"
                        | "runtime_unknown"
                        | "gate_refused"
                )
                | (
                    "certificate",
                    "snapshot_unavailable"
                        | "epoch_changed_exact"
                        | "configuration_changed_exact"
                        | "epoch_changed_without_exact"
                        | "progress_closed"
                        | "gate_refused"
                        | "validation_refused"
                        | "deadline_expired"
                )
                | ("deadline", "expired")
                | (
                    "continuation",
                    "ready"
                        | "fenced"
                        | "permit_refused"
                        | "cut_unchanged"
                        | "cut_refused"
                        | "route_refused"
                        | "snapshot_unavailable"
                        | "coverage_refused"
                        | "storage_unavailable"
                        | "image_unverified"
                        | "read_index_refused"
                        | "install_failed"
                        | "flush_failed"
                ),
            "ambiguous"
        ) | (
            ("read_index", "started")
                | ("readiness", "started" | "checked")
                | ("local_install", "pending")
                | ("backup", "started" | "confirmed")
                | ("proposal", "started" | "admitted")
                | ("continuation", "retain" | "reinstall" | "coverage_exact")
                | (
                    "certificate",
                    "waiting"
                        | "term_changed"
                        | "observed"
                        | "epoch_changed_exact"
                        | "configuration_changed_exact"
                ),
            "cancelled"
        )
    ) || (decision.outcome == "cancelled" && last.0 == "redelivery")
}

fn valid_put_observation(event: &PutEvent, start: Option<(u64, u64)>) -> bool {
    if event.term.is_some() != event.epoch.is_some() {
        return false;
    }
    if matches!(event.outcome.as_str(), "expired" | "deadline_expired") && event.remaining_us != 0 {
        return false;
    }
    let observed = event.authority();
    match event.step() {
        ("read_index", "completed")
        | ("authority" | "local_authority", "accepted")
        | ("route", "updated_under_proof")
        | ("proposal", "admitted") => observed.is_some() && observed == start,
        ("authority", "refused") => observed.is_some(),
        ("proposal", "runtime_unknown") => observed.is_some() && observed == start,
        ("local_authority" | "proposal", "refused") => true,
        ("certificate", "term_changed") => observed
            .zip(start)
            .is_some_and(|(observed, start)| observed.0 > start.0),
        ("redelivery", "started") => observed
            .zip(start)
            .is_some_and(|(observed, start)| observed.0 > start.0 && observed.1 == start.1),
        ("certificate", "epoch_changed_exact" | "epoch_changed_without_exact") => observed
            .zip(start)
            .is_some_and(|(observed, start)| observed.1 != start.1),
        ("certificate", "confirmed_after_epoch_change") => observed
            .zip(start)
            .is_some_and(|(observed, start)| observed.0 == start.0 && observed.1 > start.1),
        ("certificate", "confirmed_after_configuration_change") => {
            observed.is_some() && observed == start
        }
        ("certificate", "confirmed_after_authority_change") => observed
            .zip(start)
            .is_some_and(|(observed, start)| observed.0 >= start.0 && observed.1 >= start.1),
        ("certificate", "observed" | "configuration_changed_exact") => observed
            .zip(start)
            .is_some_and(|(observed, start)| observed.1 == start.1),
        _ => observed.is_none(),
    }
}

fn valid_fence_refusal(
    event: &PutEvent,
    start: Option<(u64, u64)>,
    refusal: Option<&RaftFenceRefusal>,
) -> bool {
    let stage = match event.step() {
        (stage @ ("authority" | "local_authority" | "proposal"), "refused") => stage,
        // Finishing the earlier write can consume the first authority check.
        ("prepare", "predecessor_failed") => return true,
        // The owner rechecks its authority after a refused backup.
        ("backup", "failed") => return refusal.is_none_or(|refusal| !refusal.precondition),
        _ => return refusal.is_none(),
    };
    let Some((observed, start)) = event.authority().zip(start) else {
        return false;
    };
    let Some(refusal) = refusal else {
        // The local check can fail in the callback even with a valid Raft fence.
        return stage == "local_authority" && observed == start;
    };
    let authority_changed = refusal.term_changed
        || refusal.epoch_changed
        || refusal.leader_changed
        || refusal.configuration_changed
        || refusal.ineligible
        || refusal.behind;
    refusal.term_changed == (observed.0 != start.0)
        && refusal.epoch_changed == (observed.1 != start.1)
        && if refusal.precondition {
            stage == "proposal" && !authority_changed
        } else {
            authority_changed
        }
}

#[cfg(test)]
fn validate_put_path(
    path: &PutPath,
    read_outcome: Option<Outcome>,
    observed_initial: bool,
) -> Result<(&str, PutStep<'_>), &'static str> {
    validate_put_path_with_predecessor(path, read_outcome, observed_initial, false)
}

fn validate_put_path_with_predecessor(
    path: &PutPath,
    read_outcome: Option<Outcome>,
    observed_initial: bool,
    predecessor_cancellation: bool,
) -> Result<(&str, PutStep<'_>), &'static str> {
    let skipped = 5 * path.initial_fences.len();
    if skipped != 0
        && (path.events.len() <= skipped + 1
            || !path
                .events
                .windows(2)
                .all(|pair| pair[0].remaining_us >= pair[1].remaining_us))
    {
        return Err("invalid_initial_fence_order");
    }
    let events: Vec<_> = path
        .events
        .first()
        .into_iter()
        .chain(path.events.iter().skip(1 + skipped))
        .collect();
    let [steps @ .., decision] = events.as_slice() else {
        return Err("missing_put_decision");
    };
    let decision = *decision;
    if decision.stage != "decision" {
        return Err("missing_put_decision");
    }
    if steps.first().map(|event| event.step()) != Some(("owner", "entered"))
        || !steps.windows(2).all(|pair| {
            let (previous, next) = (pair[0].step(), pair[1].step());
            if (previous, next)
                == (
                    ("authority", "accepted"),
                    ("prepare", "forwarded_route_refused"),
                )
            {
                return path.forwarded_epoch.is_some();
            }
            if (previous, next) == (("backup", "failed"), ("deadline", "expired")) {
                return path.replication.is_some()
                    && path
                        .replica_applies
                        .last()
                        .is_some_and(|apply| apply.recovery.is_some())
                    && path.decision_remaining_ns == Some(0);
            }
            valid_put_transition(previous, next)
                || (path.replication.is_some()
                    && matches!(
                        (previous, next),
                        (("backup", "failed"), ("backup", "started"))
                            | (
                                ("continuation", "coverage_refused"),
                                (
                                    "continuation",
                                    "coverage_refused" | "coverage_exact" | "cut_changed"
                                )
                            )
                    ))
        })
        || steps
            .iter()
            .filter(|event| event.step() == ("prepare", "started"))
            .count()
            > 2
    {
        return Err("invalid_put_path_order");
    }
    let last = steps.last().copied().unwrap().step();
    let update = ("route", "updated_under_proof");
    let checked_route = steps.iter().position(|event| event.step() == update);
    let route_epoch = if observed_initial {
        observed_route_epoch(path)
    } else {
        path.direct_route_epoch
    };
    if let Some(position) = checked_route {
        if path.refreshed
            || route_epoch.is_none_or(|epoch| {
                if observed_initial {
                    path.start_epoch.is_none_or(|start| start <= epoch)
                } else {
                    epoch.checked_add(1) != path.start_epoch
                }
            })
            || steps[..position]
                .iter()
                .any(|event| event.stage == "prepare")
            || steps[position + 1..]
                .iter()
                .any(|event| event.step() == update)
        {
            return Err("invalid_route_update_under_proof");
        }
    } else if !path.refreshed
        && route_epoch.is_some_and(|epoch| path.start_epoch != Some(epoch))
        && steps.iter().any(|event| {
            event.stage == "local_install"
                || matches!(
                    event.step(),
                    ("prepare", "predecessor_finished" | "predecessor_failed")
                )
        })
    {
        return Err("missing_route_update_under_proof");
    }
    if last == ("prepare", "refreshed_route_refused")
        && !path.refreshed
        && checked_route.is_none()
        && path.first_read_context.is_none()
    {
        return Err("read_index_refresh_path_mismatch");
    }
    let cancelled_wait = decision.outcome == "cancelled"
        && path.replication.is_some()
        && matches!(
            last,
            ("backup", "failed") | ("continuation", "coverage_refused")
        );
    let cancelled_predecessor = predecessor_cancellation
        && last == ("prepare", "started")
        && decision.outcome == "cancelled";
    if !cancelled_wait && !cancelled_predecessor && !valid_put_decision(last, decision, path) {
        return Err("unexplained_put_decision");
    }
    let start = path.start_term.zip(path.start_epoch);
    let mut prepared = path
        .continuations
        .iter()
        .filter_map(|attempt| attempt.prepared.as_ref());
    let mut event_start = start;
    if !events
        .windows(2)
        .all(|pair| pair[0].remaining_us >= pair[1].remaining_us)
        || !events.iter().all(|event| {
            if matches!(event.step(), ("continuation", "ready" | "fenced")) {
                let Some(cut) = prepared.next() else {
                    return false;
                };
                event_start = Some((cut.term, cut.epoch));
            }
            valid_put_observation(event, event_start)
        })
        || path.start_term.is_some() != path.start_epoch.is_some()
    {
        return Err("invalid_put_path_observation");
    }
    let initial_end = steps
        .iter()
        .position(|event| event.stage == "continuation")
        .unwrap_or(steps.len());
    let terminal_fence = match &steps[..initial_end] {
        [.., previous, deadline] if deadline.step() == ("deadline", "expired") => *previous,
        [.., event] => *event,
        [] => unreachable!("the path starts with owner/entered"),
    };
    let refreshed_precondition = path.first_read_context.is_some()
        && terminal_fence.step() == ("authority", "refused")
        && terminal_fence.authority() == start
        && path.fence_refusal.as_ref().is_some_and(|r| {
            r.precondition
                && !r.term_changed
                && !r.epoch_changed
                && !r.leader_changed
                && !r.configuration_changed
                && !r.ineligible
                && !r.behind
        });
    let restored_authority = terminal_fence.step() == ("proposal", "refused")
        && terminal_fence.authority() == start
        && path.fence_refusal == Some(RaftFenceRefusal::default())
        && path
            .continuations
            .first()
            .and_then(|attempt| attempt.authority.as_ref())
            .is_some_and(|authority| authority.generation > 0);
    if !refreshed_precondition
        && !restored_authority
        && !valid_fence_refusal(terminal_fence, start, path.fence_refusal.as_ref())
    {
        return Err("invalid_fence_refusal");
    }
    let started = steps
        .iter()
        .any(|event| event.step() == ("read_index", "started"));
    let completed = steps
        .iter()
        .find(|event| event.step() == ("read_index", "completed"));
    let refused = steps
        .iter()
        .any(|event| event.step() == ("read_index", "refused"));
    if last == ("read_index", "deadline_expired")
        && !matches!(
            read_outcome,
            Some(Outcome::Timeout | Outcome::Completed | Outcome::Unavailable)
        )
    {
        return Err("read_index_put_path_mismatch");
    }
    match (
        started,
        completed,
        refused || last == ("read_index", "deadline_expired"),
        read_outcome,
    ) {
        (false, None, false, None) => {}
        (true, _, _, None) => return Err("missing_owner_trace"),
        (true, Some(_), false, Some(Outcome::Completed)) => {}
        (true, None, true, Some(Outcome::Completed))
            if last == ("read_index", "deadline_expired") => {}
        (
            true,
            None,
            true,
            Some(Outcome::BeginUnavailable | Outcome::BeginBusy | Outcome::Unavailable),
        ) => {}
        (true, None, true, Some(Outcome::Timeout))
            if !path.refreshed || last == ("read_index", "deadline_expired") => {}
        (true, None, false, Some(Outcome::Cancelled)) if decision.outcome == "cancelled" => {}
        _ => return Err("read_index_put_path_mismatch"),
    }
    if completed.is_none() && path.start_term.is_some() {
        return Err("read_index_put_path_mismatch");
    }
    if let Some((mut start_term, mut start_epoch)) = start {
        let mut changed_term = None;
        let mut prepared = path
            .continuations
            .iter()
            .filter_map(|attempt| attempt.prepared.as_ref());
        for (index, event) in steps.iter().enumerate() {
            match event.step() {
                ("continuation", "ready" | "fenced") => {
                    // The certificate belongs to the last installed attempt.
                    let cut = prepared.next().ok_or("invalid_put_path_observation")?;
                    (start_term, start_epoch) = (cut.term, cut.epoch);
                    changed_term = None;
                }
                ("certificate", "term_changed") => {
                    if index > 0 && steps[index - 1].step() == ("certificate", "observed") {
                        return Err("unexplained_certificate_term");
                    }
                    if event.epoch != Some(start_epoch)
                        && !steps.get(index + 1).is_some_and(|next| {
                            matches!(
                                next.step(),
                                (
                                    "certificate",
                                    "epoch_changed_exact" | "epoch_changed_without_exact"
                                )
                            ) && next.authority() == event.authority()
                        })
                    {
                        return Err("unexplained_certificate_epoch");
                    }
                    changed_term = event.term;
                }
                (
                    "certificate",
                    "observed"
                    | "epoch_changed_exact"
                    | "configuration_changed_exact"
                    | "epoch_changed_without_exact",
                ) if match changed_term {
                    Some(term) => event.term < Some(term),
                    None => event.term != Some(start_term),
                } =>
                {
                    return Err("unexplained_certificate_term");
                }
                _ => {}
            }
        }
    }
    Ok((&decision.outcome, last))
}

fn put_reply_error(
    last: PutStep<'_>,
    read_outcome: Option<Outcome>,
    predecessor_expired: bool,
) -> (StableErrorCode, &'static str) {
    match (read_outcome, last, predecessor_expired) {
        (Some(Outcome::Timeout), _, _)
        | (_, ("read_index", "deadline_expired"), _)
        | (_, _, true) => (
            StableErrorCode::StableErrorDeadlineExceeded,
            "DeadlineExceeded",
        ),
        (_, ("local_install", "snapshot_capacity"), false) => {
            (StableErrorCode::StableErrorQuotaExceeded, "QuotaExceeded")
        }
        _ => (StableErrorCode::StableErrorUnavailable, "Unavailable"),
    }
}

fn validate_reply(
    decision: &str,
    (peer_error, sdk_error_code): (StableErrorCode, &str),
    reply: &Reply,
    attempt: WriterAttempt<'_>,
) -> Result<(), &'static str> {
    let never = Some(RetryDirective::Never as i32);
    let response_outcome = match (reply.kind, reply.cancelled) {
        (ReplyKind::Cancelled, true)
            if reply.error.is_none() && reply.retry.is_none() && reply.applied.is_none() =>
        {
            "cancelled"
        }
        (ReplyKind::Mutation, false)
            if reply.error == Some(StableErrorCode::StableErrorUnspecified as i32)
                && reply.retry == never =>
        {
            if reply.applied != Some(true) {
                return Err("invalid_hc2_reply");
            }
            "applied"
        }
        (ReplyKind::None, false)
            if reply.error == Some(peer_error as i32)
                && reply.retry == never
                && reply.applied.is_none() =>
        {
            "sdk_error"
        }
        _ => return Err("invalid_hc2_reply"),
    };
    match (decision, response_outcome) {
        ("success", "applied")
        | ("before_apply" | "ambiguous" | "refused", "sdk_error")
        | ("cancelled", "cancelled") => {}
        _ => return Err("put_decision_reply_mismatch"),
    }

    match (attempt.outcome, response_outcome) {
        ("applied", "applied") => Ok(()),
        ("sdk_error", "sdk_error")
            if attempt.error_code == Some(sdk_error_code)
                && attempt.retry_advice == Some("Never") =>
        {
            Ok(())
        }
        // The reply can be lost or decoded after the writer stopped waiting.
        _ if attempt.expired_locally() => Ok(()),
        _ => Err("hc2_sdk_outcome_mismatch"),
    }
}

/// `RETRY_DELAY` between two confirmation attempts of the server.
const CONFIRMATION_PAUSE_NS: u64 = 5_000_000;

fn validate_backup_count(path: &PutPath, expected: usize) -> Result<(), &'static str> {
    for events in path.events.split(|event| event.stage == "continuation") {
        let count = |stage, outcome| {
            events
                .iter()
                .filter(|event| event.step() == (stage, outcome))
                .count()
        };
        if (path.replication.is_none() && count("backup", "started") > expected)
            || count("backup", "confirmed") > expected
            || (count("proposal", "started") == 1 && count("backup", "confirmed") != expected)
        {
            return Err("invalid_backup_count");
        }
    }
    Ok(())
}

fn exact_echo(attempt: &ConfirmationAttempt, role: &Role, response: &ProbeResponse) -> bool {
    matches!(
        response,
        ProbeResponse::Echo { target, epoch, partition, required, wave: None }
            if target == role && *epoch == attempt.epoch
                && *partition == attempt.partition && *required == Some(attempt.prefix)
    )
}

fn validate_predecessor_read<'a>(
    path: &PutPath,
    initial: Option<&OwnerAttempt<'a>>,
    rows: &'a [OwnerRow],
    partition: u32,
) -> Result<(Option<OwnerAttempt<'a>>, &'a [OwnerRow]), &'static str> {
    let Some(record) = &path.predecessor_read else {
        return Ok((None, rows));
    };
    let completed = path
        .events
        .iter()
        .any(|event| event.step() == ("prepare", "predecessor_finished"));
    let [entered, next, ..] = rows else {
        return Err("missing_predecessor_read");
    };
    if !matches!(&entered.event, Event::Entered {
        continuation_of: Some(context), refresh_of: None, initial_refresh: None, confirmation_of: None, redelivery_of: None, attempt: Some(0),
    } if Some(context.as_str()) == path.proof_context.as_deref())
    {
        return Err("invalid_predecessor_link");
    }
    let count = if matches!(next.event, Event::Issued { .. }) {
        3
    } else {
        2
    };
    let (group, tail) = rows
        .split_at_checked(count)
        .ok_or("missing_predecessor_read")?;
    let read = validate_attempt(group, completed)?;
    let used = initial
        .and_then(|read| read.issued)
        .ok_or("missing_predecessor_initial_read")?;
    if record.prefix.partition != partition
        || record.prefix.version == 0
        || record.prefix.epoch != used.epoch
        || read.context != record.context.as_deref()
        || read
            .context
            .is_some_and(|context| Some(context) == path.proof_context.as_deref())
        || (record.proof_index
            != read
                .index
                .filter(|_| read.outcome == Outcome::Completed && !record.deadline_expired))
        || (read.outcome == Outcome::Completed
            && path.first_read_context.is_some()
            && initial
                .and_then(|read| read.index)
                .zip(read.index)
                .is_none_or(|(initial, predecessor)| predecessor <= initial))
        || (record.deadline_expired
            && (completed
                || record.proof_index.is_some()
                || !path.events.iter().rev().nth(1).is_some_and(|event| {
                    event.step() == ("prepare", "predecessor_failed") && event.remaining_us == 0
                })))
        || read
            .issued
            .is_some_and(|authority| authority.node != used.node)
    {
        return Err("invalid_predecessor_read");
    }
    // A replacement watch preserves its predecessor's prefix even when the
    // successor exits before there is a replication cut to compare it with.
    if completed
        && path.replication.is_none()
        && path.initial_registration.is_some()
        && path
            .continuity
            .as_ref()
            .and_then(|watch| watch["registration"].get("prior"))
            != Some(&json!(record.prefix))
    {
        return Err("invalid_successor_watch");
    }
    Ok((Some(read), tail))
}

fn validate_continuation_applies(path: &PutPath) -> Result<(), &'static str> {
    let Some(first) = path.continuations.first() else {
        return Ok(());
    };
    if path.replica_applies.len()
        != path
            .events
            .iter()
            .filter(|event| event.step() == ("backup", "started"))
            .count()
    {
        return Err("invalid_continuation_apply_count");
    }
    let mut applies = path.replica_applies.iter().peekable();
    for number in 0..=path.continuations.len() {
        let expected = if number == 0 {
            Some(first.installed)
        } else {
            path.continuations[number - 1]
                .prepared
                .as_ref()
                .map(|cut| cut.prefix)
        };
        let matching = path
            .continuations
            .get(number)
            .map_or(path.replica_acks.as_slice(), |attempt| {
                attempt.previous_acks.as_slice()
            });
        let mut acknowledged = 0;
        while applies
            .peek()
            .is_some_and(|apply| apply.attempt == number as u64)
        {
            let apply = applies.next().expect("peeked ReplicaApply");
            if apply.slot != acknowledged
                || apply.expected.version != 2
                || Some(apply.expected.prefix) != expected
                || first.roles.backups.get(apply.slot) != Some(&apply.expected.replica)
            {
                return Err("invalid_continuation_apply");
            }
            if apply.response.as_ref() == Some(&apply.expected) {
                if matching.get(acknowledged) != apply.response.as_ref() {
                    return Err("invalid_continuation_apply_ack");
                }
                acknowledged += 1;
            } else {
                break;
            }
        }
        if acknowledged != matching.len() {
            return Err("invalid_continuation_apply_ack");
        }
    }
    if applies.next().is_some() {
        return Err("invalid_continuation_apply");
    }
    let outcomes = path
        .events
        .iter()
        .enumerate()
        .filter(|(_, event)| event.step() == ("backup", "started"))
        .map(|(position, _)| path.events.get(position + 1).map(PutEvent::step));
    for (apply, outcome) in path.replica_applies.iter().zip(outcomes) {
        let exact = apply.response.as_ref() == Some(&apply.expected);
        // An undecodable reply is a mismatch without a recorded response.
        let matches = match outcome {
            Some(("backup", "confirmed")) => exact,
            Some(("backup", "failed")) => apply.response.is_none(),
            Some(("backup", "mismatch")) => !exact,
            _ => apply.response.is_none(),
        };
        if !matches {
            return Err("invalid_continuation_apply_outcome");
        }
    }
    Ok(())
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum ProbeResult {
    Exact,
    Call,
    Damaged,
    Pending,
}

fn backup_probe(
    probe: &ProbeSlot,
    slot: usize,
    target: &Role,
    epoch: u64,
    partition: u32,
    prior: Option<confirmation::Prefix>,
) -> Result<ProbeResult, &'static str> {
    let request = probe
        .request
        .as_ref()
        .ok_or("missing_backup_probe_request")?;
    if probe.slot != slot
        || request.target != *target
        || request.epoch != epoch
        || request.partition != partition
        || request.required != prior
        || request.wave.is_some()
    {
        return Err("invalid_backup_probe_cut");
    }
    let Some(finished) = request.finished_remaining_ns else {
        return if probe.response.is_none() && request.started_remaining_ns > 0 {
            Ok(ProbeResult::Pending)
        } else {
            Err("invalid_backup_probe_deadline")
        };
    };
    if request.started_remaining_ns == 0 || finished > request.started_remaining_ns {
        return Err("invalid_backup_probe_deadline");
    }
    match &probe.response {
        Some(ProbeResponse::Echo {
            target,
            epoch,
            partition,
            required,
            wave: None,
        }) if *target == request.target
            && *epoch == request.epoch
            && *partition == request.partition
            && *required == prior =>
        {
            if finished == 0 {
                return Err("invalid_backup_probe_deadline");
            }
            Ok(ProbeResult::Exact)
        }
        Some(ProbeResponse::Call) => Ok(ProbeResult::Call),
        Some(ProbeResponse::Decode) => Ok(ProbeResult::Damaged),
        Some(ProbeResponse::Mismatch {
            target,
            epoch,
            partition,
            required,
            wave,
        }) if *target != request.target
            || *epoch != request.epoch
            || *partition != request.partition
            || *required != prior
            || wave.is_some() =>
        {
            Ok(ProbeResult::Damaged)
        }
        Some(_) => Err("invalid_backup_probe_response"),
        None => Err("missing_backup_probe_response"),
    }
}

fn coverage_slots(
    probes: &[ProbeSlot],
    epoch: u64,
    partition: u32,
    prior: Option<confirmation::Prefix>,
    roles: Option<&[Role]>,
    backups: usize,
    mut observe: impl FnMut(&confirmation::ProbeRequest, ProbeResult) -> Result<(), &'static str>,
) -> Result<usize, &'static str> {
    let mut slot = 0;
    let mut last = None;
    for probe in probes {
        let request = probe
            .request
            .as_ref()
            .ok_or("missing_backup_probe_request")?;
        if slot >= backups {
            return Err("invalid_backup_probe_cut");
        }
        let target = match roles {
            Some(roles) => roles.get(slot).ok_or("invalid_replication_cut")?,
            None => &request.target,
        };
        if let Some((previous, result)) = last {
            let previous: &confirmation::ProbeRequest = previous;
            if matches!(result, ProbeResult::Damaged | ProbeResult::Pending)
                || (result == ProbeResult::Call
                    && (previous.target != request.target
                        || previous
                            .finished_remaining_ns
                            .unwrap_or(0)
                            .saturating_sub(request.started_remaining_ns)
                            < CONFIRMATION_PAUSE_NS))
            {
                return Err("invalid_backup_probe_retry");
            }
            if request.started_remaining_ns > previous.finished_remaining_ns.unwrap_or(0) {
                return Err("invalid_backup_probe_deadline");
            }
        }
        let result = backup_probe(probe, slot, target, epoch, partition, prior)?;
        observe(request, result)?;
        slot += usize::from(result == ProbeResult::Exact);
        last = Some((request, result));
    }
    Ok(slot)
}

fn validate_apply_recovery(
    apply: &confirmation::ReplicaApplyAttempt,
    prior: Option<confirmation::Prefix>,
    configuration_index: u64,
    context: Option<&str>,
    observed_epoch: bool,
    previous_prefix: &mut bool,
    failed_remaining_us: u64,
) -> Result<Option<u64>, &'static str> {
    let Some(recovery) = &apply.recovery else {
        return Ok(None);
    };
    if apply.error != Some(ApplyError::Call)
        || configuration_index != recovery.configuration_index
        || Some(recovery.context.as_str()) != context
    {
        return Err("invalid_replica_recovery_authority");
    }
    let prefix = apply.expected.prefix;
    let mut remaining = failed_remaining_us.saturating_mul(1000).saturating_add(999);
    let mut exact_current = false;
    let mut terminal = false;
    for (number, probe) in recovery.probes.iter().enumerate() {
        let request = probe
            .request
            .as_ref()
            .ok_or("missing_backup_probe_request")?;
        if request.started_remaining_ns > remaining {
            return Err("invalid_backup_probe_deadline");
        }
        if terminal || exact_current {
            return Err("invalid_backup_probe_retry");
        }
        if request.epoch != prefix.epoch && recovery.basis.is_some() {
            if number != 0
                || observed_epoch
                || *previous_prefix
                || request.epoch.checked_add(1) != Some(prefix.epoch)
            {
                return Err("invalid_replica_recovery_basis");
            }
            *previous_prefix = backup_probe(
                probe,
                apply.slot,
                &apply.expected.replica,
                request.epoch,
                prefix.partition,
                prior,
            )? == ProbeResult::Exact;
            terminal = !*previous_prefix;
        } else {
            if remaining.saturating_sub(request.started_remaining_ns) < CONFIRMATION_PAUSE_NS {
                return Err("invalid_backup_probe_retry");
            }
            if recovery.basis == Some(None) {
                return Err("invalid_replica_recovery_basis");
            }
            match backup_probe(
                probe,
                apply.slot,
                &apply.expected.replica,
                prefix.epoch,
                prefix.partition,
                prior,
            )? {
                ProbeResult::Exact => exact_current = true,
                ProbeResult::Damaged | ProbeResult::Pending => terminal = true,
                ProbeResult::Call => {}
            }
        }
        remaining = request.finished_remaining_ns.unwrap_or(0);
    }
    match recovery.basis {
        None => {}
        Some(Some(WaitBasis::ObservedEpoch)) if observed_epoch => {}
        Some(Some(WaitBasis::PreviousPrefix)) if !observed_epoch && *previous_prefix => {}
        Some(None) if !exact_current && recovery.image_checked_remaining_ns.is_none() => {}
        _ => return Err("invalid_replica_recovery_basis"),
    }
    if recovery
        .image_checked_remaining_ns
        .is_some_and(|checked| !exact_current || checked == 0 || checked > remaining)
    {
        return Err("invalid_replica_recovery_image");
    }
    Ok(recovery.image_checked_remaining_ns)
}

fn validate_probe_window(
    probes: &[ProbeSlot],
    started: &PutEvent,
    ended: Option<&PutEvent>,
) -> Result<(), &'static str> {
    let Some(first) = probes.first() else {
        return Ok(());
    };
    if first
        .request
        .as_ref()
        .ok_or("missing_backup_probe_request")?
        .started_remaining_ns
        / 1000
        > started.remaining_us
        || probes
            .last()
            .and_then(|probe| probe.request.as_ref())
            .is_none_or(|last| {
                ended.is_some_and(|event| {
                    last.finished_remaining_ns
                        .is_none_or(|ns| ns / 1000 < event.remaining_us)
                })
            })
    {
        return Err("invalid_backup_probe_deadline");
    }
    Ok(())
}

fn validate_readiness_probes(
    path: &PutPath,
    initial: Option<&OwnerAttempt<'_>>,
    partition: u32,
    backups: usize,
) -> Result<(), &'static str> {
    let Some(first) = path.readiness_probes.first() else {
        return Ok(());
    };
    let request = first
        .request
        .as_ref()
        .ok_or("missing_backup_probe_request")?;
    let mut events = path.events.iter().skip(5 * path.initial_fences.len());
    let started = events
        .find(|event| event.step() == ("readiness", "started"))
        .ok_or("missing_readiness_event")?;
    let ended = events.find(|event| event.step() == ("readiness", "checked"));
    validate_probe_window(&path.readiness_probes, started, ended)?;
    let cut = path
        .replication
        .as_ref()
        .filter(|_| path.predecessor_read.is_none());
    if cut.is_some_and(|cut| cut.roles.backups.len() != backups) {
        return Err("invalid_replication_cut");
    }
    let exact = coverage_slots(
        &path.readiness_probes,
        request.epoch,
        partition,
        request.required,
        cut.map(|cut| cut.roles.backups.as_slice()),
        backups,
        |_, _| Ok(()),
    )?;
    // A predecessor read starts only after every backup proved its image.
    if path.predecessor_read.is_some() && exact != backups {
        return Err("invalid_readiness_coverage");
    }
    if cut.is_some_and(|cut| {
        exact != backups
            || cut.prior != request.required
            || cut.prefix.epoch != request.epoch
            || initial
                .and_then(|read| read.issued)
                .is_none_or(|issued| issued.epoch != request.epoch)
    }) {
        return Err("invalid_readiness_coverage");
    }
    Ok(())
}

fn waited_for_replica(path: &PutPath) -> bool {
    path.readiness_probes
        .iter()
        .any(|probe| matches!(probe.response, Some(ProbeResponse::Call)))
        || path
            .replica_applies
            .iter()
            .any(|apply| apply.recovery.is_some())
}

fn validate_replication(
    path: &PutPath,
    initial: Option<&OwnerAttempt<'_>>,
    partition: u32,
    backups: usize,
) -> Result<(), &'static str> {
    let same_cut_catchup_success = path.continuations.is_empty()
        && path
            .events
            .last()
            .is_some_and(|event| event.outcome == "success")
        && waited_for_replica(path);
    let Some(first) = &path.replication else {
        if same_cut_catchup_success
            || path
                .replica_applies
                .iter()
                .any(|apply| apply.error.is_some() || apply.recovery.is_some())
        {
            return Err("missing_replication_cut");
        }
        return validate_continuation_applies(path);
    };
    let read = initial.ok_or("missing_replication_authority")?;
    let initial = read.issued.ok_or("missing_replication_authority")?;
    if first.configuration_index != initial.configuration_index
        || first.prefix.partition != partition
        || first.prefix.epoch != initial.epoch
        || !valid_replica_roles(&first.roles, initial.node, backups, None)
        || !prefix_follows(first.prefix, first.prior)
        || path.continuations.first().is_some_and(|attempt| {
            attempt.installed != first.prefix
                || attempt.prior != first.prior
                || attempt.roles != first.roles
        })
    {
        return Err("invalid_replication_cut");
    }
    let mut events = path
        .events
        .iter()
        .enumerate()
        .filter(|(_, event)| event.step() == ("backup", "started"));
    let mut applies = path.replica_applies.iter().peekable();
    let mut cut_events = path
        .events
        .split(|event| matches!(event.step(), ("continuation", "retain" | "reinstall")));
    let recovered = path
        .replica_applies
        .iter()
        .any(|apply| apply.recovery.is_some());
    let revoked = path
        .continuity
        .as_ref()
        .is_some_and(|watch| watch["revocation"]["cut"].is_object());
    // The time checks below apply only while this time is present, so a row that
    // waited for a backup must record it with every revocation.
    if path.watch_revoked_remaining_ns.is_some() != revoked
        && (recovered || path.watch_revoked_remaining_ns.is_some())
    {
        return Err("invalid_replica_recovery_authority");
    }
    let registration = path.continuity.as_ref().map(|value| &value["registration"]);
    if path.first_read_context.is_some() {
        validate_initial_replication_registration(
            path,
            registration.ok_or("missing_replication_cut")?,
            first,
            read,
        )?;
    }
    // Waiting and continuing need the watched placement. A generation it did not
    // register is another copy, even when every reply agrees on it.
    if same_cut_catchup_success || !path.continuations.is_empty() || recovered {
        let watched = registration.ok_or("missing_replication_cut")?;
        let generations = |roles: &Value| -> Option<Vec<u64>> {
            roles
                .as_array()?
                .iter()
                .map(|role| role["generation"].as_u64())
                .collect()
        };
        if watched["result"] != "registered"
            || watched["partition"] != partition
            || watched["prior"] != json!(first.prior)
            || watched["owner"]["generation"] != first.roles.owner.generation
            || generations(&watched["backups"]).is_none_or(|watched| {
                !watched
                    .iter()
                    .eq(first.roles.backups.iter().map(|role| &role.generation))
            })
        {
            return Err("invalid_replication_cut");
        }
    }
    // At the same clock tick, the effect check below establishes order.
    let orders_same_tick_revocation = same_cut_catchup_success
        && path.confirmations.is_empty()
        && path
            .continuity
            .as_ref()
            .is_some_and(|watch| watch["phase"] == "revoked");
    for number in 0..=path.continuations.len() {
        let cut = if number == 0 {
            None
        } else {
            path.continuations.get(number - 1)
        };
        let prefix = cut.map_or(Some(first.prefix), |cut| {
            cut.prepared.as_ref().map(|decision| decision.prefix)
        });
        let configuration = cut.map_or(first.configuration_index, |cut| cut.configuration_index);
        let context = cut.map_or(read.context, |cut| cut.context.as_deref());
        let authority_events = cut_events.next().ok_or("invalid_replica_apply_cut")?;
        let expected_count = authority_events
            .iter()
            .filter(|event| event.step() == ("backup", "started"))
            .count();
        let matching = path
            .continuations
            .get(number)
            .map_or(path.replica_acks.as_slice(), |attempt| {
                attempt.previous_acks.as_slice()
            });
        let mut slot = 0;
        let mut retry = None;
        let mut previous_prefix = false;
        let mut attempts = 0;
        let mut last_expected = None;
        let mut last_probe = None;
        while applies
            .peek()
            .is_some_and(|apply| apply.attempt == number as u64)
        {
            let apply = applies.next().expect("peeked apply");
            let (position, started) = events.next().ok_or("invalid_replica_apply_count")?;
            if apply.slot != slot
                || !matches!(apply.expected.version, 1 | 2)
                || (apply.expected.version != 2
                    && (!path.continuations.is_empty()
                        || apply.recovery.is_some()
                        || last_expected.is_some()))
                || Some(apply.expected.prefix) != prefix
                || first.roles.backups.get(slot) != Some(&apply.expected.replica)
            {
                return Err("invalid_replica_apply");
            }
            if let Some(expected) = last_expected {
                if expected != &apply.expected
                    || retry.is_none_or(|remaining| started.remaining_us > remaining / 1000)
                    || path.watch_revoked_remaining_ns.is_some_and(|revoked| {
                        started
                            .remaining_us
                            .saturating_mul(1000)
                            .saturating_add(999)
                            < revoked
                    })
                {
                    return Err("invalid_replica_apply_retry");
                }
            }
            let exact = apply.response.as_ref() == Some(&apply.expected);
            let completed = path
                .events
                .get(position + 1)
                .ok_or("missing_replica_apply_outcome")?;
            match (completed.step(), apply.error) {
                (("backup", "confirmed"), None) if exact => {}
                (("backup", "failed"), Some(ApplyError::Call)) if apply.response.is_none() => {}
                (("backup", "mismatch"), Some(ApplyError::Decode)) if apply.response.is_none() => {}
                (("backup", "mismatch"), Some(ApplyError::Mismatch))
                    if !exact && apply.response.is_some() => {}
                ((stage, _), None) if stage != "backup" && apply.response.is_none() => {}
                _ => return Err("invalid_replica_apply_outcome"),
            }
            let observed_epoch = apply
                .recovery
                .as_ref()
                .is_some_and(|recovery| recovery.basis.is_some())
                && registration.is_some_and(|record| {
                    record["result"] == "registered"
                        && record["cut"]["epoch"]
                            .as_u64()
                            .is_some_and(|epoch| epoch < apply.expected.prefix.epoch)
                        && record["cut"]["term"].as_u64() == Some(initial.term)
                })
                && path.continuity.as_ref().is_some_and(|watch| {
                    let transition = &watch["last_epoch_transition"];
                    transition["cut"]["epoch"].as_u64().is_some_and(|epoch| {
                        epoch > apply.expected.prefix.epoch
                            || (epoch == apply.expected.prefix.epoch
                                && transition["affects_partition"] == false)
                    }) && watch["revocation"]["cut"]["epoch"]
                        .as_u64()
                        .is_none_or(|epoch| {
                            // Remaining time decreases. A same-epoch revocation can
                            // end the wait while leaving its initial basis intact.
                            epoch > apply.expected.prefix.epoch
                                || (epoch == apply.expected.prefix.epoch
                                    && path
                                        .watch_revoked_remaining_ns
                                        .zip(
                                            apply
                                                .recovery
                                                .as_ref()
                                                .and_then(|recovery| recovery.basis_remaining_ns),
                                        )
                                        .is_some_and(|(revoked, basis)| basis >= revoked))
                        })
                });
            if let Some(recovery) = &apply.recovery {
                if recovery.basis_remaining_ns.is_some_and(|basis| {
                    recovery.basis.flatten().is_none()
                        || basis / 1000 > completed.remaining_us
                        || recovery
                            .probes
                            .iter()
                            .filter_map(|probe| probe.request.as_ref())
                            .any(|request| {
                                request.epoch == apply.expected.prefix.epoch
                                    && request.started_remaining_ns > basis
                            })
                }) {
                    return Err("invalid_replica_recovery_basis");
                }
                if path.watch_revoked_remaining_ns.is_some_and(|revoked| {
                    recovery
                        .probes
                        .iter()
                        .filter_map(|probe| probe.request.as_ref())
                        .any(|request| request.started_remaining_ns < revoked)
                        || recovery.image_checked_remaining_ns.is_some_and(|checked| {
                            checked < revoked
                                || (checked == revoked && !orders_same_tick_revocation)
                        })
                }) {
                    return Err("invalid_replica_apply_retry");
                }
            }
            retry = validate_apply_recovery(
                apply,
                first.prior,
                configuration,
                context,
                observed_epoch,
                &mut previous_prefix,
                completed.remaining_us,
            )?;
            attempts += 1;
            last_probe = apply
                .recovery
                .as_ref()
                .and_then(|recovery| recovery.probes.last());
            if exact {
                if matching.get(slot) != apply.response.as_ref() {
                    return Err("invalid_replica_apply_ack");
                }
                slot += 1;
                last_expected = None;
                previous_prefix = false;
            } else {
                last_expected = Some(&apply.expected);
            }
        }
        if attempts != expected_count {
            return Err("invalid_replica_apply_count");
        }
        // The owner stops at a damaged reply and never reaches another cut.
        if number < path.continuations.len()
            && last_probe.is_some_and(|probe| {
                !matches!(
                    probe.response,
                    Some(ProbeResponse::Call | ProbeResponse::Echo { .. })
                )
            })
        {
            return Err("invalid_replica_apply_cut");
        }
        if slot != matching.len()
            || (authority_events
                .iter()
                .any(|event| event.step() == ("proposal", "started"))
                && slot != backups)
        {
            return Err("invalid_replica_apply_ack");
        }
    }
    if applies.next().is_some() || events.next().is_some() || cut_events.next().is_some() {
        return Err("invalid_replica_apply_cut");
    }
    Ok(())
}

pub(super) fn prefix_follows(
    prefix: confirmation::Prefix,
    prior: Option<confirmation::Prefix>,
) -> bool {
    prior.map_or(prefix.version == 1 && prefix.previous == [0; 32], |prior| {
        prior.partition == prefix.partition
            && prior.epoch <= prefix.epoch
            && prior.version.checked_add(1) == Some(prefix.version)
            && prior.digest == prefix.previous
    })
}

fn validate_initial_replication_registration(
    path: &PutPath,
    registration: &Value,
    replication: &confirmation::ReplicationCut,
    read: &OwnerAttempt<'_>,
) -> Result<(), &'static str> {
    let role_matches = |record: &Value, role: &Role| {
        record["node"] == role.node && record["generation"] == role.generation
    };
    let matches_replication = |registration: &Value| {
        registration["result"] == "registered"
            && registration["partition"] == replication.prefix.partition
            && role_matches(&registration["owner"], &replication.roles.owner)
            && registration["backups"].as_array().is_some_and(|backups| {
                backups.len() == replication.roles.backups.len()
                    && backups
                        .iter()
                        .zip(&replication.roles.backups)
                        .all(|(record, role)| role_matches(record, role))
            })
    };
    if let Some(predecessor) = path
        .predecessor_read
        .as_ref()
        .filter(|_| path.forwarded_epoch.is_some())
    {
        let prior = registration.get("prior").ok_or("invalid_initial_watch")?;
        let prior = serde_json::from_value(prior.clone()).map_err(|_| "invalid_initial_watch")?;
        if !matches_replication(registration)
            || path.initial_registration.is_some()
            || !prefix_follows(predecessor.prefix, prior)
            || replication.prior != Some(predecessor.prefix)
        {
            return Err("invalid_successor_watch");
        }
        return Ok(());
    }
    if !matches_replication(registration)
        || registration.get("prior") != Some(&json!(replication.prior))
    {
        return Err("invalid_replication_cut");
    }
    if let Some(predecessor) = &path.predecessor_read {
        let original = path
            .initial_registration
            .as_ref()
            .ok_or("missing_initial_watch")?;
        let prior = original.get("prior").ok_or("invalid_initial_watch")?;
        let prior = serde_json::from_value(prior.clone()).map_err(|_| "invalid_initial_watch")?;
        if !matches_replication(original) || !prefix_follows(predecessor.prefix, prior) {
            return Err("invalid_initial_watch");
        }
        let authority = read.issued.ok_or("invalid_successor_watch")?;
        let cut = &registration["cut"];
        if replication.prior != Some(predecessor.prefix)
            || registration["watch"]
                .as_u64()
                .is_none_or(|watch| watch == 0 || original["watch"] == watch)
            || cut["node"] != authority.node
            || cut["leader"].as_u64() != authority.leader
            || cut["term"] != authority.term
            || cut["epoch"] != authority.epoch
            || cut["configuration_index"] != authority.configuration_index
            || cut["applied"] != cut["commit"]
            || cut["index"] != cut["applied"]
            || cut["applied"]
                .as_u64()
                .zip(read.index)
                .is_none_or(|(applied, index)| applied < index)
        {
            return Err("invalid_successor_watch");
        }
    }
    Ok(())
}

fn validate_continuations<'a>(
    path: &PutPath,
    initial: Option<&OwnerAttempt<'a>>,
    mut rows: &'a [OwnerRow],
    partition: u32,
    backups: usize,
    initial_history_checked: bool,
) -> Result<(Vec<OwnerAttempt<'a>>, &'a [OwnerRow]), &'static str> {
    let events = &path.events;
    let mut starts = events
        .iter()
        .enumerate()
        .filter(|(_, event)| matches!(event.step(), ("continuation", "retain" | "reinstall")));
    let mut reads = Vec::new();
    let mut contexts: BTreeSet<_> = initial.and_then(|read| read.context).into_iter().collect();
    let mut image_number = 1;
    let mut current = None;
    let mut previous: Option<&ContinuationAttempt> = None;
    let mut authorised: Option<&confirmation::Decision> = None;
    let history = installed_authority_history(path, initial, initial_history_checked)?;
    let mut previous_context = initial.and_then(|read| read.context);
    let mut previous_retirement: Option<Authority> = None;
    let first_generation = initial
        .and_then(|read| read.initial_put)
        .map_or(0, |[_, g, _, _]| g);
    let mut installed_generation = first_generation;
    let mut previous_generation = first_generation;
    for (number, attempt) in path.continuations.iter().enumerate() {
        let (position, step) = starts.next().ok_or("missing_continuation_event")?;
        let initial = initial.ok_or("missing_continuation_initial_read")?;
        let used = initial.issued.ok_or("missing_continuation_initial_read")?;
        let configuration =
            authorised.map_or(used.configuration_index, |cut| cut.configuration_index);
        let installed = attempt.installed;
        let reinstall = attempt.epoch > installed.epoch;
        let generation = attempt.authority.as_ref().map_or(0, |cut| cut.generation);
        let expected = if let Some(authority) = &attempt.authority {
            let watch = path
                .continuity
                .as_ref()
                .ok_or("invalid_installed_authority")?;
            let last = generation
                .checked_sub(1)
                .and_then(|n| history.get(n as usize));
            let next = history.get(generation as usize);
            let (term, leader) = last.map_or((used.term, used.leader), |change| {
                (change.cut.term, Some(change.cut.leader))
            });
            let min_wait = match authority.polls {
                0 => 0,
                1 => CONFIRMATION_PAUSE_NS,
                count => (count - 2)
                    .saturating_mul(4 * CONFIRMATION_PAUSE_NS)
                    .saturating_add(3 * CONFIRMATION_PAUSE_NS),
            };
            if generation < previous_generation
                || generation > history.len() as u64
                || watch["registration"]["watch"] != authority.watch
                || Some(authority.previous_context.as_str()) != previous_context
                || authority.term != term
                || Some(authority.leader) != leader
                || authority.leader == 0
                || authority.commit_term != term
                || (attempt.invalidated.is_some() && !watch["proposals"].is_array())
                || last.is_some_and(|change| {
                    change.cut.commit > attempt.candidate_index
                        || change.cut.epoch > attempt.epoch
                        || change.cut.configuration_index > attempt.configuration_index
                })
                || next.is_some_and(|change| {
                    change.cut.applied < attempt.candidate_index
                        || change.previous.epoch < attempt.epoch
                        || change.previous.configuration_index < attempt.configuration_index
                })
                || authority.remaining_ns == 0
                || authority.remaining_ns / 1000 > step.remaining_us
                || authority.waited_ns < min_wait
                || (authority.polls == 0 && authority.waited_ns != 0)
                || position
                    .checked_sub(1)
                    .and_then(|index| events.get(index))
                    .is_none_or(|before| {
                        authority.remaining_ns.saturating_add(authority.waited_ns) / 1000
                            > before.remaining_us
                    })
            {
                return Err("invalid_installed_authority");
            }
            Authority {
                term,
                leader,
                ..used
            }
        } else {
            if previous_generation != 0 {
                return Err("missing_installed_authority");
            }
            used
        };
        if attempt.attempt != number as u64 + 1
            || attempt.image != image_number
            || previous_retirement.is_some_and(|cut| {
                attempt.epoch < cut.epoch || attempt.configuration_index < cut.configuration_index
            })
            || (number == 0 && installed.epoch != used.epoch)
            || current.is_some_and(|expected| expected != installed)
            || previous.is_some_and(|last| {
                last.prior != attempt.prior
                    || last.roles != attempt.roles
                    || last.epoch > attempt.epoch
                    || last.configuration_index > attempt.configuration_index
                    || (last.epoch, last.configuration_index, previous_generation)
                        == (attempt.epoch, attempt.configuration_index, generation)
                    || last.candidate_index > attempt.candidate_index
            })
            || installed.partition != partition
            || installed.version == 0
            || !prefix_follows(installed, attempt.prior)
            || attempt.configuration_before != configuration
            || attempt.configuration_index < configuration
            || attempt.configuration_index > attempt.candidate_index
            || attempt.last_transition_index > attempt.candidate_index
            || (reinstall && attempt.last_transition_index == 0)
            || (reinstall != (step.outcome == "reinstall"))
            || (!reinstall
                && (attempt.epoch != installed.epoch
                    || (attempt.configuration_index <= configuration
                        && generation <= installed_generation)))
        {
            return Err("invalid_continuation_cut");
        }
        let trigger = events
            .get(..position)
            .and_then(|earlier| earlier.last())
            .ok_or("missing_continuation_event")?
            .step();
        let expired = trigger == ("certificate", "epoch_changed_without_exact");
        if let Some((epoch, index)) = attempt.invalidated {
            if !reinstall
                || epoch <= installed.epoch
                || epoch > attempt.epoch
                || index == 0
                || index > attempt.last_transition_index
                || (!expired
                    && !previous.is_some_and(|last| {
                        last.invalidated == attempt.invalidated && last.prepared.is_none()
                    }))
            {
                return Err("invalid_continuation_expiry");
            }
        } else if expired {
            return Err("invalid_continuation_expiry");
        }
        if number == 0
            && !expired
            && generation == 0
            && !path
                .fence_refusal
                .as_ref()
                .is_some_and(RaftFenceRefusal::permits_put_continuation)
        {
            return Err("invalid_continuation_refusal");
        }
        if !valid_replica_roles(&attempt.roles, used.node, backups, None) {
            return Err("invalid_continuation_roles");
        }
        let ack_count = if expired || trigger == ("proposal", "refused") {
            backups
        } else if matches!(
            trigger,
            ("backup", "failed") | ("continuation", "authority_changed")
        ) {
            // Only the backups before the refused one had confirmed the image.
            events[..position]
                .iter()
                .filter(|event| event.step() != ("continuation", "authority_changed"))
                .rev()
                .take_while(|event| event.stage == "backup")
                .filter(|event| event.outcome == "confirmed")
                .count()
                .min(backups)
        } else {
            0
        };
        if !exact_continuation_acks(
            &attempt.previous_acks,
            &attempt.roles.backups[..ack_count],
            installed,
        ) {
            return Err("invalid_continuation_ack");
        }
        let [entered, next, ..] = rows else {
            return Err("missing_continuation_read");
        };
        if !matches!(&entered.event, Event::Entered {
            continuation_of: Some(context), refresh_of: None, initial_refresh: None, confirmation_of: None, redelivery_of: None, attempt: Some(index),
        } if Some(context.as_str()) == path.proof_context.as_deref() && *index == attempt.attempt)
        {
            return Err("invalid_continuation_link");
        }
        let count = if matches!(next.event, Event::Issued { .. }) {
            3
        } else {
            2
        };
        let (group, tail) = rows
            .split_at_checked(count)
            .ok_or("missing_continuation_read")?;
        rows = tail;
        let read = validate_attempt(group, attempt.prepared.is_some())?;
        if read.context != attempt.context.as_deref()
            || read
                .context
                .is_some_and(|context| !contexts.insert(context))
            || read.issued.is_some_and(|issued| {
                issued
                    != Authority {
                        epoch: attempt.epoch,
                        configuration_index: attempt.configuration_index,
                        ..expected
                    }
            })
            || attempt.proof_index != read.index.filter(|_| read.outcome == Outcome::Completed)
            || attempt
                .proof_index
                .is_some_and(|index| index < attempt.candidate_index)
        {
            return Err("invalid_continuation_read");
        }
        if let Some(authority) = &attempt.authority {
            // The path numbers only continuation records. Raft allocates
            // from the same sequence for continuations and redelivery permits.
            let raft_attempt = attempt.attempt
                + events[..position]
                    .iter()
                    .filter(|event| is_redelivery_start(event))
                    .count() as u64;
            if (read.context.is_some()
                && read.installed_put != Some([authority.watch, raft_attempt, generation]))
                || (read.outcome == Outcome::Completed && read.put_generation != Some(generation))
                || read
                    .put_generation
                    .is_some_and(|retired| retired < generation || retired > history.len() as u64)
                || (read.context.is_some()
                    && read.put_generation.is_none()
                    && path
                        .continuity
                        .as_ref()
                        .is_none_or(|watch| watch["revocation"].is_null()))
            {
                return Err("invalid_installed_read_binding");
            }
        } else if read.installed_put.is_some() {
            return Err("missing_installed_authority");
        }
        if generation != 0 || !history.is_empty() {
            if read
                .issued
                .zip(read.retired)
                .is_some_and(|(issued, retired)| {
                    read.outcome == Outcome::Unavailable
                        && ((issued.term, issued.leader) != (retired.term, retired.leader)
                            || read
                                .put_generation
                                .is_some_and(|retired| generation != retired))
                        && !history[generation as usize..].iter().any(|change| {
                            read.put_generation == Some(change.generation)
                                && retires_in_installed_generation(change, retired)
                        })
                })
            {
                return Err("invalid_installed_read_retirement");
            }
            if read.outcome != Outcome::Completed && attempt.prepared.is_some() {
                return Err("invalid_installed_read_retirement");
            }
        }

        if path.replication.is_some() {
            let mut coverage = events[position + 1..]
                .iter()
                .take_while(|event| {
                    !matches!(event.step(), ("continuation", "retain" | "reinstall"))
                })
                .filter(|event| {
                    matches!(
                        event.step(),
                        ("continuation", "coverage_exact" | "coverage_refused")
                    )
                });
            let count = coverage_slots(
                &attempt.probes,
                attempt.epoch,
                partition,
                attempt.prior,
                Some(&attempt.roles.backups),
                backups,
                |request, result| {
                    if request.started_remaining_ns / 1000 > step.remaining_us {
                        return Err("invalid_continuation_coverage");
                    }
                    if result == ProbeResult::Pending {
                        return Ok(());
                    }
                    let event = coverage.next().ok_or("invalid_continuation_coverage")?;
                    if (event.outcome == "coverage_exact") != (result == ProbeResult::Exact)
                        || request
                            .finished_remaining_ns
                            .is_none_or(|ns| ns / 1000 < event.remaining_us)
                    {
                        return Err("invalid_continuation_coverage");
                    }
                    Ok(())
                },
            )?;
            if coverage.next().is_some()
                || (!attempt.probes.is_empty() && attempt.proof_index.is_none())
                || (attempt.local_image_exact && count != backups)
            {
                return Err("invalid_continuation_coverage");
            }
        } else {
            let mut exact = true;
            if attempt.probes.len() > backups
                || (!attempt.probes.is_empty() && attempt.proof_index.is_none())
            {
                return Err("invalid_continuation_coverage");
            }
            for (slot, (probe, role)) in attempt
                .probes
                .iter()
                .zip(&attempt.roles.backups)
                .enumerate()
            {
                if probe.slot != slot || !exact || probe.response.is_none() {
                    return Err("invalid_continuation_coverage");
                }
                exact = matches!(&probe.response, Some(ProbeResponse::Echo {
                    target, epoch, partition, required, wave: None,
                }) if target == role && *epoch == attempt.epoch && *partition == installed.partition
                    && *required == attempt.prior);
            }
            if attempt.local_image_exact && (!exact || attempt.probes.len() != backups) {
                return Err("invalid_continuation_coverage");
            }
        }
        if let Some(cut) = &attempt.prepared {
            if !attempt.local_image_exact
                || cut.roles != attempt.roles
                || !cut.continuous
                || !cut.no_own_task
                || !cut.admitted
                || !cut.scope_matches
                || cut.term != expected.term
                || Some(cut.leader) != expected.leader
                || cut.epoch != attempt.epoch
                || cut.configuration_index != attempt.configuration_index
                || cut.applied != cut.commit
                || attempt.proof_index.is_none_or(|index| index > cut.applied)
                || cut.remaining_ns == 0
                || cut.remaining_ns / 1000 > step.remaining_us
                || cut.prefix
                    != (confirmation::Prefix {
                        epoch: attempt.epoch,
                        digest: cut.prefix.digest,
                        ..installed
                    })
                || (cut.prefix.digest != installed.digest) != reinstall
                || (!reinstall && attempt.durable)
            {
                return Err("invalid_continuation_install");
            }
            let attempt_events = events[position + 1..].iter().take_while(|event| {
                !matches!(event.step(), ("continuation", "retain" | "reinstall"))
            });
            let used = number + 1 < path.continuations.len()
                || attempt_events.clone().any(|event| {
                    matches!(
                        event.step(),
                        ("continuation", "ready" | "fenced") | ("backup", "started")
                    )
                });
            if reinstall
                && ((used && !attempt.durable)
                    || attempt.durable
                        != attempt_events
                            .clone()
                            .any(|event| event.step() == ("continuation", "durable")))
            {
                return Err(
                    if number + 1 == path.continuations.len() && !attempt.durable {
                        "invalid_continuation_ack_or_deadline"
                    } else {
                        "invalid_continuation_durability"
                    },
                );
            }
            authorised = Some(cut);
            current = Some(cut.prefix);
            installed_generation = generation;
            image_number += u64::from(attempt.durable);
        } else {
            if attempt.durable {
                return Err("invalid_continuation_install");
            }
            current = Some(installed);
        }
        previous_generation = generation;
        previous_context = read.context.or(previous_context);
        previous_retirement = read.retired.or(previous_retirement);
        reads.push(read);
        previous = Some(attempt);
    }
    if starts.next().is_some() {
        return Err("missing_continuation_evidence");
    }
    validate_replication(path, initial, partition, backups)?;
    validate_submitted_history(path, initial, &reads)?;
    Ok((reads, rows))
}

fn validate_submitted_history(
    path: &PutPath,
    initial: Option<&OwnerAttempt<'_>>,
    reads: &[OwnerAttempt<'_>],
) -> Result<(), &'static str> {
    let invalid = "invalid_submitted_put_history";
    let watch = path.continuity.as_ref().unwrap_or(&Value::Null);
    let redelivered = path.events.iter().any(|event| event.stage == "redelivery");
    let Some(proposals) = watch["proposals"].as_array() else {
        let submissions = path
            .events
            .iter()
            .filter(|event| event.step() == ("proposal", "admitted"))
            .count();
        let observes_uncertain = path.events.windows(2).any(|events| {
            events[0].step() == ("proposal", "runtime_unknown")
                && events[1].step() == ("certificate", "waiting")
        });
        return if (submissions <= 1 || watch["fresh_install"].is_null())
            && !observes_uncertain
            && watch["invalidations"].is_null()
            && watch["effects"].is_null()
            && watch["proposed_images"].is_null()
            && watch["redeliveries"].is_null()
            && !redelivered
        {
            Ok(())
        } else {
            Err(invalid)
        };
    };
    let replication = path.replication.as_ref().ok_or(invalid)?;
    let images = watch["proposed_images"].as_array().ok_or(invalid)?;
    let invalidations = watch["invalidations"]
        .as_array()
        .map_or(&[][..], Vec::as_slice);
    let effects = watch["effects"].as_array().map_or(&[][..], Vec::as_slice);
    let success = path
        .events
        .last()
        .is_some_and(|event| event.outcome == "success");
    let late_ordinary = success
        && !redelivered
        && effects.is_empty()
        && path.confirmations.is_empty()
        && watch["phase"] == "revoked"
        && watch["revocation"]["phase"] == "proposed"
        && proposals.last() == Some(&watch["proposal"]);
    let mut attempt_number = 0;
    let events: Vec<_> = path
        .events
        .iter()
        .filter_map(|event| match event.step() {
            ("continuation", "retain" | "reinstall") => {
                attempt_number += 1;
                None
            }
            ("proposal", "admitted" | "runtime_unknown") => Some((attempt_number, event)),
            _ => None,
        })
        .collect();
    if proposals.is_empty()
        || proposals.len() != events.len()
        || proposals.len() != images.len()
        || proposals.len() > invalidations.len() + 1
        || invalidations.len() > proposals.len()
        || (success
            && ((!late_ordinary && effects.len() != 1)
                || invalidations.len() + 1 != proposals.len()))
        || (effects.is_empty() && !watch["effect_index"].is_null())
        || effects.len() > 1
    {
        return Err(invalid);
    }

    let changes = watch_authority_changes(watch)?;
    let first_generation = proposals[0]["generation"].as_u64().ok_or(invalid)?;
    if changes
        .get(..first_generation as usize)
        .ok_or(invalid)?
        .iter()
        .any(|change| change.phase != "watching")
    {
        return Err(invalid);
    }
    let mut last_attempt = None;
    let mut last_prefix: Option<confirmation::Prefix> = None;
    let mut last_index = None;
    for (number, ((proposal, image), &(attempt, event))) in
        proposals.iter().zip(images).zip(&events).enumerate()
    {
        let (prefix, prior, read, generation, prepared_index) = if attempt == 0 {
            (
                replication.prefix,
                replication.prior,
                initial.ok_or(invalid)?,
                initial
                    .and_then(|read| read.initial_put)
                    .map_or(0, |[_, g, _, _]| g),
                watch["fresh_install"]["cut"]["applied"]
                    .as_u64()
                    .ok_or(invalid)?,
            )
        } else {
            let attempt = path.continuations.get(attempt - 1).ok_or(invalid)?;
            let prepared = attempt.prepared.as_ref().ok_or(invalid)?;
            let read = reads.get((attempt.attempt - 1) as usize).ok_or(invalid)?;
            let authority = attempt.authority.as_ref().ok_or(invalid)?;
            if read.put_generation != Some(authority.generation) {
                return Err(invalid);
            }
            (
                prepared.prefix,
                attempt.prior,
                read,
                authority.generation,
                prepared.applied,
            )
        };
        let issued = read.issued.ok_or(invalid)?;
        let cut: ConfirmationWatchCut =
            serde_json::from_value(proposal["cut"].clone()).map_err(|_| invalid)?;
        let context = serde_json::from_value::<[u8; 16]>(proposal["proof_context"].clone())
            .map(|bytes| format!("{:032x}", u128::from_be_bytes(bytes)))
            .map_err(|_| invalid)?;
        let viewing = changes.get(..generation as usize).ok_or(invalid)?;
        if viewing.iter().any(|change| change.phase == "applied")
            || viewing
                .last()
                .is_some_and(|change| change.cut.applied > cut.applied)
            || changes.get(generation as usize).is_some_and(|change| {
                change.cut.applied < cut.applied
                    || (change.phase == "watching"
                        && invalidations.get(number).is_none_or(|entry| {
                            entry["transition"]["cut"]["applied"]
                                .as_u64()
                                .is_none_or(|invalidated| invalidated > change.cut.applied)
                        }))
            })
            || last_attempt.is_some_and(|last| attempt <= last)
            || last_prefix
                .is_some_and(|last| prefix.epoch <= last.epoch || prefix.digest == last.digest)
            || last_index.is_some_and(|index| cut.applied < index)
            || proposal["entered"] != true
            || proposal["result"]
                != if event.outcome == "admitted" {
                    "submitted"
                } else {
                    "possibly_submitted"
                }
            || proposal["generation"] != generation
            || proposal["prefix"] != json!(prefix)
            || proposal.get("prior") != Some(&json!(prior))
            || read.context != Some(context.as_str())
            || event.authority() != Some((cut.term, cut.epoch))
            || (
                cut.node,
                cut.term,
                Some(cut.leader),
                cut.epoch,
                cut.configuration_index,
            ) != (
                issued.node,
                issued.term,
                issued.leader,
                issued.epoch,
                issued.configuration_index,
            )
            || cut.applied != cut.commit
            || cut.index != cut.applied
            || cut.applied < prepared_index
            || read.index.is_none_or(|index| index > cut.applied)
            || image["prefix"] != proposal["prefix"]
            || serde_json::from_value::<[u8; 32]>(image["key_sha256"].clone()).is_err()
            || serde_json::from_value::<[u8; 32]>(image["value_sha256"].clone()).is_err()
            || image["key_sha256"] != images[0]["key_sha256"]
            || image["value_sha256"] != images[0]["value_sha256"]
        {
            return Err(invalid);
        }
        let next_generation = proposals
            .get(number + 1)
            .map(|next| next["generation"].as_u64().ok_or(invalid))
            .transpose()?
            .unwrap_or(changes.len() as u64);
        let after_proposal = changes
            .get(generation as usize..next_generation as usize)
            .ok_or(invalid)?;
        if let Some(invalidation) = invalidations.get(number) {
            let transition = &invalidation["transition"];
            let expired: ConfirmationWatchCut =
                serde_json::from_value(transition["cut"].clone()).map_err(|_| invalid)?;
            if invalidation["prefix"] != proposal["prefix"]
                || invalidation.get("prior") != Some(&json!(prior))
                || transition["affects_partition"] != false
                || !matches!(
                    transition["command"].as_str(),
                    Some("member" | "leave" | "start" | "cancel" | "promote" | "repair")
                )
                || transition["previous_phase"] != "proposed"
                || transition["phase"] != "proposal_expired"
                || transition["previous_epoch"] != prefix.epoch
                || prefix.epoch.checked_add(1) != Some(expired.epoch)
                || expired.node != cut.node
                || expired.term < cut.term
                || expired.configuration_index < cut.configuration_index
                || expired.index <= cut.applied
                || expired.index != expired.applied
                || expired.index > expired.commit
            {
                return Err(invalid);
            }
            let next_attempt = events
                .get(number + 1)
                .map_or(path.continuations.len(), |&(number, _)| number);
            let replacement = path
                .continuations
                .get(attempt..next_attempt)
                .ok_or(invalid)?
                .iter()
                .find(|attempt| attempt.prepared.is_some());
            if path.continuations[attempt..next_attempt]
                .iter()
                .find(|candidate| candidate.invalidated == Some((expired.epoch, expired.index)))
                .is_some_and(|candidate| {
                    candidate
                        .authority
                        .as_ref()
                        .is_some_and(|authority| authority.term < expired.term)
                })
            {
                return Err(invalid);
            }
            if number + 1 < proposals.len() && replacement.is_none() {
                return Err(invalid);
            }
            if let Some(replacement) = replacement {
                if replacement.installed != prefix
                    || replacement.invalidated != Some((expired.epoch, expired.index))
                    || replacement.candidate_index < expired.index
                    || (number + 1 < proposals.len() && !replacement.durable)
                    || replacement.prepared.as_ref().is_none_or(|prepared| {
                        prepared.epoch < expired.epoch
                            || prepared.applied < expired.index
                            || prepared.term < expired.term
                            || prepared.configuration_index < expired.configuration_index
                    })
                {
                    return Err(invalid);
                }
            }
            let installed_generation = replacement
                .and_then(|attempt| attempt.authority.as_ref())
                .map(|authority| authority.generation);
            for change in after_proposal {
                let expected = if installed_generation.is_some_and(|g| change.generation > g) {
                    "watching"
                } else if change.cut.applied >= expired.index {
                    "proposal_expired"
                } else {
                    "proposed"
                };
                if change.phase != expected {
                    return Err(invalid);
                }
            }
            last_index = Some(expired.index);
        } else {
            let effect_index = effects
                .first()
                .and_then(|effect| effect["cut"]["index"].as_u64());
            if number + 1 != proposals.len()
                || after_proposal.iter().any(|change| {
                    let expected = if effect_index.is_some_and(|index| change.cut.applied >= index)
                    {
                        "applied"
                    } else {
                        "proposed"
                    };
                    change.phase != expected
                })
            {
                return Err(invalid);
            }
        }
        last_attempt = Some(attempt);
        last_prefix = Some(prefix);
    }
    if let Some(effect) = effects.first() {
        let proposal = proposals.last().ok_or(invalid)?;
        if invalidations.len() == proposals.len()
            || effect["after"] != proposal["prefix"]
            || effect.get("before") != proposal.get("prior")
            || effect["cut"] != watch["effect_cut"]
            || effect["cut"]["index"] != watch["effect_index"]
            || effect["cut"]["epoch"] != proposal["prefix"]["epoch"]
            || effect["cut"]["index"]
                .as_u64()
                .zip(proposal["cut"]["applied"].as_u64())
                .is_none_or(|(effect, before)| effect <= before)
            || (success && watch["proposal"] != *proposal)
        {
            return Err(invalid);
        }
    }
    validate_redelivery_history(path, watch, proposals, invalidations, effects, &changes)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PhysicalRedelivery {
    original_context: [u8; 16],
    prefix: confirmation::Prefix,
    #[serde(deserialize_with = "required_nullable")]
    prior: Option<confirmation::Prefix>,
    command_id_sha256: String,
    entry_sha256: String,
    watch: u64,
    attempt: u64,
    generation: u64,
    original_configuration: u64,
    previous_term: u64,
    previous_generation: u64,
    proof_context: [u8; 16],
    candidate_index: u64,
    proof_index: u64,
    cut: ConfirmationWatchCut,
    remaining_ns: u64,
    result: String,
}

pub(super) fn redelivery_hashes(prefix: confirmation::Prefix) -> (String, String) {
    use hydracache::{ClusterEpoch, PartitionId, PartitionValuePrefix, RaftMetadataCommand};
    use hydracache_cluster_raft::RaftMetadataCommandEnvelope;
    use sha2::{Digest, Sha256};

    let envelope = RaftMetadataCommandEnvelope {
        command_id: format!("w10c-prefix-{}-{:02x?}", prefix.partition, prefix.digest),
        command: RaftMetadataCommand::CommitValuePrefix(PartitionValuePrefix {
            partition: PartitionId::new(prefix.partition),
            epoch: ClusterEpoch::new(prefix.epoch),
            version: prefix.version,
            previous: prefix.previous,
            digest: prefix.digest,
        }),
    };
    (
        crate::hex_digest(&Sha256::digest(envelope.command_id.as_bytes())),
        crate::hex_digest(&Sha256::digest(envelope.encode())),
    )
}

fn physical_redeliveries(watch: &Value) -> Result<Vec<PhysicalRedelivery>, &'static str> {
    watch.get("redeliveries").map_or_else(
        || Ok(Vec::new()),
        |rows| serde_json::from_value(rows.clone()).map_err(|_| "invalid_redelivery_record"),
    )
}

fn validate_redelivery_history(
    path: &PutPath,
    watch: &Value,
    proposals: &[Value],
    invalidations: &[Value],
    effects: &[Value],
    changes: &[ConfirmationAuthorityChange],
) -> Result<(), &'static str> {
    let invalid = "invalid_redelivery_history";
    let records = physical_redeliveries(watch)?;
    let sent: Vec<_> = path
        .events
        .windows(2)
        .filter_map(|pair| {
            (pair[0].step() == ("redelivery", "started")
                && matches!(
                    pair[1].step(),
                    ("redelivery", "submitted" | "possibly_submitted")
                ))
            .then_some((&pair[0], &pair[1]))
        })
        .collect();
    if sent.len() != records.len() {
        return Err(invalid);
    }
    let mut previous = None::<(usize, &PhysicalRedelivery)>;
    let mut contexts = BTreeSet::new();
    for (record, (started, result)) in records.iter().zip(sent) {
        let context = json!(record.original_context);
        let (position, proposal) = proposals
            .iter()
            .enumerate()
            .find(|(_, proposal)| proposal["proof_context"] == context)
            .ok_or(invalid)?;
        let original: ConfirmationWatchCut =
            serde_json::from_value(proposal["cut"].clone()).map_err(|_| invalid)?;
        let original_generation = proposal["generation"].as_u64().ok_or(invalid)?;
        let cut = record.cut;
        let change = record
            .generation
            .checked_sub(1)
            .and_then(|index| changes.get(index as usize))
            .ok_or(invalid)?;
        let (term, generation, index) = match previous {
            Some((last_position, last)) if last_position == position => {
                if last.attempt >= record.attempt || last.entry_sha256 != record.entry_sha256 {
                    return Err(invalid);
                }
                (last.cut.term, last.generation, last.cut.applied)
            }
            Some((last_position, last))
                if last_position >= position || last.attempt >= record.attempt =>
            {
                return Err(invalid);
            }
            _ => (original.term, original_generation, original.applied),
        };
        let (command_id_sha256, entry_sha256) = redelivery_hashes(record.prefix);
        let revoked = watch["revocation"]["cut"]["index"].as_u64();
        let final_index = invalidations
            .get(position)
            .and_then(|entry| entry["transition"]["cut"]["index"].as_u64())
            .or_else(|| {
                (position + 1 == proposals.len())
                    .then(|| {
                        effects
                            .first()
                            .and_then(|effect| effect["cut"]["index"].as_u64())
                    })
                    .flatten()
            });
        if record.watch == 0
            || watch["registration"]["watch"] != record.watch
            || record.prefix.epoch != cut.epoch
            || proposal["prefix"] != json!(record.prefix)
            || proposal.get("prior") != Some(&json!(record.prior))
            || record.command_id_sha256 != command_id_sha256
            || record.entry_sha256 != entry_sha256
            || record.attempt == 0
            || !contexts.insert(record.proof_context)
            || proposals
                .iter()
                .any(|proposal| proposal["proof_context"] == json!(record.proof_context))
            || record.original_configuration != original.configuration_index
            || record.previous_term != term
            || record.previous_generation != generation
            || cut.term <= term
            || record.generation <= generation
            || cut.node != original.node
            || cut.leader == 0
            || change.phase != "proposed"
            || change.cut.term != cut.term
            || change.cut.leader != cut.leader
            || change.cut.configuration_index > cut.configuration_index
            || cut.configuration_index < original.configuration_index
            || cut.configuration_index > record.candidate_index
            || record.candidate_index < change.cut.commit
            || record.candidate_index < index
            || record.candidate_index > record.proof_index
            || record.proof_index > cut.applied
            || cut.index != cut.applied
            || cut.applied != cut.commit
            || final_index.is_some_and(|final_index| cut.applied >= final_index)
            || revoked.is_some_and(|revoked| cut.applied > revoked)
            || path
                .watch_revoked_remaining_ns
                .is_some_and(|revocation| record.remaining_ns < revocation)
            || started.authority() != Some((cut.term, cut.epoch))
            || record.result != result.outcome
            || record.remaining_ns == 0
            || record.remaining_ns / 1000 > started.remaining_us
            || record.remaining_ns / 1000 < result.remaining_us
        {
            return Err(invalid);
        }
        previous = Some((position, record));
    }
    Ok(())
}

fn validate_put_success(
    path: &PutPath,
    initial: Option<&OwnerAttempt<'_>>,
    continuations: &[OwnerAttempt<'_>],
    interleaved_forward: bool,
) -> Result<(), &'static str> {
    let [.., previous, decision] = path.events.as_slice() else {
        return Err("missing_put_decision");
    };
    if decision.outcome != "success" {
        return Ok(());
    }

    let confirmation = path.confirmations.first();
    let requires_effect = (path.first_read_context.is_some()
        && !(path.forwarded_epoch.is_some() && path.predecessor_read.is_some()))
        || !path.continuations.is_empty()
        || confirmation.is_some()
        || waited_for_replica(path);
    let watch = path.continuity.as_ref();
    let registered_effect = watch.is_some_and(|watch| {
        !watch["effect_index"].is_null()
            || matches!(watch["phase"].as_str(), Some("applied" | "consumed"))
            || watch["revocation"]["phase"] == "applied"
    });
    if watch.is_some_and(|watch| {
        watch["phase"] == "revoked"
            && match watch["revocation"]["phase"].as_str() {
                Some("watching") => false,
                Some("proposed" | "proposal_expired" | "applied") => watch["proposal"].is_null(),
                _ => true,
            }
    }) {
        return Err("invalid_watch_revocation");
    }
    let revoked_phase = watch.and_then(|watch| watch["revocation"]["phase"].as_str());
    let direct = path.direct_route_epoch.is_some();
    let checked_route = direct || path.forwarded_epoch.is_some();
    let reused_pending = watch.is_some_and(|watch| watch["candidate_refusal"] == "reused_pending");
    if reused_pending
        && (!checked_route
            || registered_effect
            || watch.is_some_and(|watch| {
                !watch["fresh_install"].is_null()
                    || !watch["proposal"].is_null()
                    || !watch["effect_cut"].is_null()
                    || watch["initial_transitions"]
                        .as_array()
                        .is_some_and(|history| !history.is_empty())
            })
            || !path.continuations.is_empty()
            || confirmation.is_some()
            || path.predecessor_read.is_some()
            || !path.initial_fences.is_empty()
            || !path.initial_authority_waits.is_empty()
            || initial.is_none_or(|read| {
                read.initial_put
                    .is_some_and(|[_, generation, _, _]| generation != 0)
            })
            || path
                .certificate_cut
                .as_ref()
                .is_none_or(|cut| cut.generation.is_some()))
    {
        return Err("invalid_reused_pending_success");
    }
    // Classify the registration before checking any evidence that belongs to it.
    // Other origins may submit without a registration that they have lost.
    let late_effect = !registered_effect
        && (matches!(revoked_phase, Some("proposed" | "proposal_expired"))
            || (checked_route && watch.is_some_and(|watch| !watch["proposal"].is_null())));
    let late_submitted = late_effect && watch.is_some_and(|watch| watch["proposals"].is_array());
    if late_effect
        && !late_submitted
        && watch.is_some_and(|watch| watch["fresh_install"].is_object())
    {
        return Err("late_installed_effect");
    }
    // An election can revoke a registration before its proposal. A direct PUT then
    // continues as an ordinary one and has no registered effect to show.
    let discarded = direct
        && !registered_effect
        && !late_effect
        && revoked_phase == Some("watching")
        && confirmation.is_none()
        && path.continuations.is_empty()
        && path
            .replica_applies
            .iter()
            .all(|apply| apply.recovery.is_none());
    let (prefix, prior, roles, read, lower_bound) = if let Some(last) = path.continuations.last() {
        let cut = last
            .prepared
            .as_ref()
            .ok_or("missing_continuation_install")?;
        if cut.epoch > last.installed.epoch && !last.durable {
            return Err("invalid_continuation_ack_or_deadline");
        }
        let read = continuations.last().ok_or("invalid_continuation_effect")?;
        (cut.prefix, last.prior, &last.roles, read, cut.applied)
    } else {
        let (prefix, prior, roles) = if let Some(cut) = &path.replication {
            (cut.prefix, cut.prior, &cut.roles)
        } else if let Some(first) = confirmation
            .filter(|_| path.first_read_context.is_none() && path.certificate_cut.is_none())
        {
            // The older records use the confirmation itself for the original roles.
            (first.prefix, first.prior, &first.original_roles)
        } else if requires_effect
            || registered_effect
            || late_effect
            || discarded
            || path.certificate_cut.is_some()
        {
            return Err("missing_replication_cut");
        } else {
            return Ok(());
        };
        let read = initial.ok_or("missing_replication_authority")?;
        let index = read.index.ok_or("missing_replication_authority")?;
        (prefix, prior, roles, read, index)
    };

    // A certificate cut belongs to a decision that checked the original deadline.
    if (requires_effect && !exact_continuation_acks(&path.replica_acks, &roles.backups, prefix))
        || ((requires_effect || path.certificate_cut.is_some())
            && path.decision_remaining_ns.is_none_or(|remaining| {
                remaining == 0
                    || remaining / 1000 > decision.remaining_us
                    || remaining / 1000 > previous.remaining_us
            }))
    {
        return Err("invalid_continuation_ack_or_deadline");
    }

    let used = read.issued.ok_or("invalid_continuation_effect")?;
    let used_generation = path
        .continuations
        .last()
        .and_then(|attempt| attempt.authority.as_ref())
        .map_or_else(
            || read.initial_put.map_or(0, |[_, g, _, _]| g),
            |authority| authority.generation,
        );
    if let Some(watch) = watch.filter(|watch| watch["fresh_install"].is_object()) {
        let watching = watch_authority_changes(watch)?
            .into_iter()
            .rfind(|change| change.phase == "watching")
            .map_or(0, |change| change.generation);
        if watching > used_generation
            || (used_generation != 0 && read.put_generation != Some(used_generation))
        {
            return Err("invalid_installed_proposal_history");
        }
        if used_generation != 0 {
            let initial_generation = initial
                .and_then(|read| read.initial_put)
                .map_or(0, |[_, g, _, _]| g);
            validate_installed_proposals(path, watch, used_generation, initial_generation)?;
        }
    }
    if confirmation.is_none() {
        if let Some(cut) = &path.certificate_cut {
            let history = if late_submitted {
                None
            } else {
                confirmation_history(path, prefix, used)?
            };
            validate_certificate_cut(cut, previous, prefix, used, history.as_ref())?;
            if cut.epoch != prefix.epoch
                || cut.applied <= lower_bound
                || (cut.generation.is_some() && cut.configuration_index != used.configuration_index)
                || (cut.generation.is_none()
                    && watch.is_some_and(|watch| watch["proposal"]["prefix"] == json!(prefix)))
                || history.as_ref().is_some_and(|history| {
                    cut.generation != Some(history.generation + history.changes.len() as u64)
                })
            {
                return Err("invalid_ordinary_put_cut");
            }
            let late_generation = if late_submitted {
                watch_authority_changes(watch.ok_or("missing_continuation_effect")?)?.len() as u64
            } else {
                0
            };
            if (late_effect
                && (cut.generation != Some(late_generation)
                    || !watch.is_some_and(|watch| {
                        if interleaved_forward {
                            registration_was_lost(watch, prior, false, read, cut)
                        } else {
                            late_effect_was_revoked(watch, used, cut)
                        }
                    })))
                || (discarded
                    && (cut.generation.is_some()
                        || !watch.is_some_and(|watch| {
                            registration_was_lost(
                                watch,
                                prior,
                                path.first_read_context.is_some(),
                                read,
                                cut,
                            )
                        })))
                || (cut.generation.is_some() && watch.is_none())
            {
                return Err("invalid_continuation_effect");
            }
        } else if late_effect
            || discarded
            || watch.is_some_and(|watch| {
                !watch["effect_cut"].is_null() || !watch["authority_changes"].is_null()
            })
        {
            return Err("missing_certificate_cut");
        }
    }

    if late_submitted && confirmation.is_some() {
        return Err("invalid_continuation_effect");
    }

    if (requires_effect && !discarded && !reused_pending) || registered_effect || late_effect {
        let watch = watch.ok_or("missing_continuation_effect")?;
        let lower_bound = if path.first_read_context.is_some() && path.predecessor_read.is_some() {
            let registered = watch["registration"]["cut"]["applied"]
                .as_u64()
                .ok_or("invalid_successor_watch")?;
            lower_bound.max(registered)
        } else {
            lower_bound
        };
        validate_proposal_effect(path, watch, prefix, prior, read, lower_bound, late_effect)?;
        if let Some(first) = confirmation {
            if first.prefix != prefix
                || first.prior != prior
                || first.original_roles != *roles
                || watch["effect_index"] != first.effect_index
            {
                return Err("invalid_continuation_effect");
            }
        }
    }
    Ok(())
}

fn validate_installed_proposals(
    path: &PutPath,
    watch: &Value,
    generation: u64,
    initial_generation: u64,
) -> Result<(), &'static str> {
    let invalid = "invalid_installed_proposal_history";
    let proposal = &watch["proposal"];
    let count = |expected| {
        path.events
            .iter()
            .filter(|event| event.step() == expected)
            .count()
    };
    let refusals = watch["proposal_refusals"]
        .as_array()
        .map_or(&[][..], Vec::as_slice);
    let history = watch["proposals"].as_array();
    if history.is_none() && path.events.iter().any(|event| event.stage == "redelivery") {
        return Err(invalid);
    }
    if (history.is_none()
        && (count(("proposal", "admitted")) != 1 || count(("proposal", "runtime_unknown")) != 0))
        || count(("proposal", "started")) != refusals.len() + history.map_or(1, Vec::len)
        || count(("proposal", "refused")) != refusals.len()
        || proposal["generation"] != generation
        || proposal["entered"] != true
        || (proposal["result"] != "submitted"
            && !(history.is_some() && proposal["result"] == "possibly_submitted"))
        || watch["revocation"]["phase"] == "watching"
    {
        return Err(invalid);
    }
    let initial = path
        .predecessor_read
        .as_ref()
        .and_then(|read| read.context.as_deref())
        .or(path.proof_context.as_deref());
    let mut last_position = None;
    let refused = path
        .events
        .iter()
        .enumerate()
        .filter(|(_, event)| event.step() == ("proposal", "refused"));
    for (refusal, (event_index, event)) in refusals.iter().zip(refused) {
        let context = serde_json::from_value::<[u8; 16]>(refusal["proof_context"].clone())
            .map(|bytes| format!("{:032x}", u128::from_be_bytes(bytes)))
            .map_err(|_| invalid)?;
        let (position, generation, prefix, prior) = if Some(context.as_str()) == initial {
            let initial = path.replication.as_ref().ok_or(invalid)?;
            (0, initial_generation, initial.prefix, initial.prior)
        } else {
            let (index, attempt) = path
                .continuations
                .iter()
                .enumerate()
                .find(|(_, attempt)| attempt.context.as_deref() == Some(context.as_str()))
                .ok_or(invalid)?;
            let cut = attempt.prepared.as_ref().ok_or(invalid)?;
            (
                index + 1,
                attempt.authority.as_ref().ok_or(invalid)?.generation,
                cut.prefix,
                attempt.prior,
            )
        };
        if last_position.is_some_and(|last| position <= last)
            || position >= path.continuations.len()
            || position
                != path.events[..event_index]
                    .iter()
                    .filter(|event| {
                        matches!(event.step(), ("continuation", "reinstall" | "retain"))
                    })
                    .count()
            || refusal["entered"] != false
            || refusal["result"] != "before_proposal"
            || refusal["generation"] != generation
            || refusal["prefix"] != json!(prefix)
            || refusal.get("prior") != Some(&json!(prior))
            || refusal["cut"]["node"] != watch["registration"]["cut"]["node"]
            || refusal["cut"]["term"]
                .as_u64()
                .zip(refusal["cut"]["epoch"].as_u64())
                != event.authority()
            || refusal["cut"]["applied"] != refusal["cut"]["index"]
            || refusal["cut"]["applied"]
                .as_u64()
                .zip(refusal["cut"]["commit"].as_u64())
                .is_none_or(|(applied, commit)| applied > commit)
        {
            return Err(invalid);
        }
        last_position = Some(position);
    }
    Ok(())
}

/// Read the revocation cut only if it is complete and orders after `earlier`
/// and before the decision.
fn ordered_revocation(
    watch: &Value,
    phase: &str,
    earlier: &Value,
    decision: &confirmation::CertificateCut,
) -> Option<ConfirmationWatchCut> {
    let revocation = &watch["revocation"];
    let cut: ConfirmationWatchCut = serde_json::from_value(revocation["cut"].clone()).ok()?;
    (watch["phase"] == "revoked"
        && revocation["phase"] == phase
        && cut.index == cut.applied
        && cut.applied <= cut.commit
        && earlier["index"] == earlier["applied"]
        && earlier["applied"]
            .as_u64()
            .is_some_and(|earlier| earlier <= cut.applied)
        && earlier["commit"]
            .as_u64()
            .is_some_and(|earlier| earlier <= cut.commit)
        && cut.applied < decision.applied
        && cut.commit <= decision.commit)
        .then_some(cut)
}

fn revoked_by_election(watch: &Value) -> bool {
    matches!(
        watch["revocation"]["reason"].as_str(),
        Some("term_changed" | "leader_lost" | "leader_changed")
    )
}

/// The proposal lost its registration in an election and was applied later.
fn late_effect_was_revoked(
    watch: &Value,
    used: Authority,
    decision: &confirmation::CertificateCut,
) -> bool {
    ordered_revocation(watch, "proposed", &watch["proposal"]["cut"], decision).is_some_and(|cut| {
        revoked_by_election(watch)
            && cut.node == used.node
            && cut.epoch == decision.epoch
            && cut.configuration_index == used.configuration_index
            && decision.configuration_index == used.configuration_index
            && (used.term..=decision.term).contains(&cut.term)
    })
}

/// The registration was lost before any proposal. A later configuration keeps
/// the ordinary reply because no registration observes it.
fn registration_was_lost(
    watch: &Value,
    prior: Option<confirmation::Prefix>,
    refreshed: bool,
    read: &OwnerAttempt<'_>,
    decision: &confirmation::CertificateCut,
) -> bool {
    let (Some(used), Some(index)) = (read.issued, read.index) else {
        return false;
    };
    let registered = &watch["registration"]["cut"];
    ordered_revocation(watch, "watching", registered, decision).is_some_and(|cut| {
        let unchanged =
            cut.epoch == used.epoch && cut.configuration_index == used.configuration_index;
        cut.node == used.node
            && used.epoch == decision.epoch
            && cut.term <= decision.term
            && (
                // The PUT held a proof when an election revoked the registration.
                (unchanged && cut.term >= used.term && revoked_by_election(watch))
                    // Before the first proof another entry can also revoke it. A
                    // refreshed proof is issued only for a live registration.
                    || (!refreshed
                        && cut.applied <= index
                        && cut.term <= used.term
                        && cut.epoch <= used.epoch
                        && cut.configuration_index <= used.configuration_index
                        && match watch["revocation"]["reason"].as_str() {
                            Some("different_effect") => {
                                prior.is_some() && watch["registration"]["prior"] != json!(prior)
                            }
                            // A restored state can keep the epoch and configuration.
                            Some(
                                "metadata_snapshot_published"
                                | "partition_view_fenced"
                                | "committed_state_restored",
                            ) => true,
                            Some(_) => {
                                // Any other reason belongs to an entry that moved the cut.
                                registered["epoch"] != cut.epoch
                                    || registered["configuration_index"] != cut.configuration_index
                                    || revoked_by_election(watch)
                            }
                            None => false,
                        })
            )
    })
}

fn validate_proposal_effect(
    path: &PutPath,
    watch: &Value,
    prefix: confirmation::Prefix,
    prior: Option<confirmation::Prefix>,
    read: &OwnerAttempt<'_>,
    applied: u64,
    late_effect: bool,
) -> Result<(), &'static str> {
    let authority = read.issued.ok_or("invalid_continuation_effect")?;
    let proposal = &watch["proposal"];
    let proposed = serde_json::from_value::<confirmation::Prefix>(proposal["prefix"].clone())
        .map_err(|_| "missing_continuation_effect")?;
    let proof_context = serde_json::from_value::<[u8; 16]>(proposal["proof_context"].clone())
        .ok()
        .map(|bytes| format!("{:032x}", u128::from_be_bytes(bytes)));
    let cut = &proposal["cut"];
    let effect = watch["effect_index"].as_u64();
    let revocation = &watch["revocation"];
    let revoked_after_decision = path
        .watch_revoked_remaining_ns
        .zip(path.decision_remaining_ns)
        .is_some_and(|(revoked, decision)| revoked < decision);
    if path.events.iter().any(|event| event.stage == "redelivery")
        && (late_effect
            || effect.is_none()
            || (watch["phase"] == "revoked" && !revoked_after_decision))
    {
        return Err("unobserved_redelivery_effect");
    }
    let revoked_after_effect = watch["phase"] == "revoked"
        && path.continuations.is_empty()
        && path.confirmations.is_empty()
        && revocation["phase"] == "applied"
        && (revocation["cut"]["epoch"] == prefix.epoch
            || revoked_after_decision
            || (path.first_read_context.is_none() && !waited_for_replica(path)))
        && effect
            .zip(revocation["cut"]["applied"].as_u64())
            .is_some_and(|(effect, applied)| effect <= applied);
    if !(late_effect
        || matches!(watch["phase"].as_str(), Some("applied" | "consumed"))
        || revoked_after_effect)
        || (watch["phase"] == "consumed" && path.confirmations.is_empty())
        || cut["applied"].as_u64().is_none_or(|current| {
            current < applied
                || if late_effect {
                    path.certificate_cut
                        .as_ref()
                        .is_none_or(|cut| cut.applied <= current)
                } else {
                    effect.is_none_or(|index| index <= current)
                }
        })
        || proposal["entered"] != true
        || (proposal["result"] != "submitted"
            && !(watch["proposals"].is_array() && proposal["result"] == "possibly_submitted"))
        || cut["configuration_index"] != authority.configuration_index
        || cut["node"] != authority.node
        || cut["epoch"] != prefix.epoch
        || cut["term"] != authority.term
        || cut["leader"].as_u64() != authority.leader
        || cut["applied"] != cut["commit"]
        || cut
            .get("index")
            .is_some_and(|index| index != &cut["applied"])
        || proposal.get("prior") != Some(&json!(prior))
        || proof_context.as_deref() != read.context
        || proposed != prefix
    {
        return Err("invalid_continuation_effect");
    }
    Ok(())
}

fn exact_continuation_acks(
    acks: &[confirmation::Ack],
    roles: &[Role],
    prefix: confirmation::Prefix,
) -> bool {
    acks.len() == roles.len()
        && acks
            .iter()
            .zip(roles)
            .all(|(ack, role)| ack.version == 2 && ack.replica == *role && ack.prefix == prefix)
}

fn valid_replica_roles(
    roles: &confirmation::Roles,
    owner: u64,
    backups: usize,
    fixture_nodes: Option<&[u64; 3]>,
) -> bool {
    let mut nodes = BTreeSet::new();
    roles.owner.node == owner
        && roles.backups.len() == backups
        && std::iter::once(&roles.owner)
            .chain(&roles.backups)
            .all(|role| {
                role.node != 0
                    && role.generation != 0
                    && nodes.insert(role.node)
                    && fixture_nodes.is_none_or(|members| members.contains(&role.node))
            })
}

fn validate_writer_replica_roles(
    path: &PutPath,
    writer_slot: u8,
    nodes: &[u64; 3],
    backups: usize,
    history_v1: bool,
) -> Result<(), &'static str> {
    let owner = nodes[usize::from(writer_slot)];
    let backup = nodes[usize::from(writer_ingress(writer_slot, true))];
    let roles = path
        .replication
        .iter()
        .map(|cut| (&cut.roles, "invalid_replication_cut"))
        .chain(
            path.continuations
                .iter()
                .map(|cut| (&cut.roles, "invalid_continuation_roles")),
        )
        .chain(
            path.confirmations
                .iter()
                .map(|cut| (&cut.original_roles, "invalid_confirmation_roles")),
        );
    for (roles, error) in roles {
        if !valid_replica_roles(roles, owner, backups, Some(nodes))
            || (!(history_v1 && backups == 2)
                && roles.backups.iter().any(|role| role.node != backup))
        {
            return Err(error);
        }
    }
    Ok(())
}

#[derive(Clone, Copy, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct ConfirmationWatchCut {
    node: u64,
    term: u64,
    leader: u64,
    epoch: u64,
    configuration_index: u64,
    applied: u64,
    commit: u64,
    index: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ConfirmationPreviousCut {
    term: u64,
    leader: u64,
    epoch: u64,
    configuration_index: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ConfirmationAuthorityChange {
    watch: u64,
    partition: u32,
    generation: u64,
    reason: String,
    phase: String,
    previous: ConfirmationPreviousCut,
    cut: ConfirmationWatchCut,
    role: String,
    #[serde(default)]
    source: Option<(String, u64, u64)>,
}

fn retires_in_installed_generation(
    change: &ConfirmationAuthorityChange,
    retired: Authority,
) -> bool {
    let cut = change.cut;
    let leader = (cut.leader != 0).then_some(cut.leader);
    retired.term == cut.term
        && (retired.leader == leader
            || (change.reason == "leader_removed"
                && retired.leader == Some(change.previous.leader)))
        && retired.epoch >= cut.epoch
        && retired.configuration_index >= cut.configuration_index
}

struct ConfirmationHistory {
    watch: u64,
    effect: ConfirmationWatchCut,
    generation: u64,
    changes: Vec<ConfirmationAuthorityChange>,
}

fn watch_authority_changes(
    watch: &Value,
) -> Result<Vec<ConfirmationAuthorityChange>, &'static str> {
    let changes: Vec<ConfirmationAuthorityChange> = watch
        .get("authority_changes")
        .map(|changes| {
            serde_json::from_value(changes.clone())
                .map_err(|_| "invalid_confirmation_authority_history")
        })
        .transpose()
        .map(Option::unwrap_or_default)?;
    if changes.iter().any(|change| {
        !matches!(
            change.phase.as_str(),
            "watching" | "proposed" | "proposal_expired" | "applied"
        )
    }) {
        return Err("invalid_confirmation_authority_history");
    }
    Ok(changes)
}

fn forwarded_predecessor_uses_initial_watch(path: &PutPath, watch: &Value) -> bool {
    path.forwarded_epoch.is_some()
        && path.predecessor_read.is_some()
        && path.initial_registration.is_none()
        && [
            "fresh_install",
            "proposal",
            "proposals",
            "effect_index",
            "effect_cut",
        ]
        .iter()
        .all(|field| watch[*field].is_null())
}

fn installed_authority_history(
    path: &PutPath,
    initial: Option<&OwnerAttempt<'_>>,
    initial_history_checked: bool,
) -> Result<Vec<ConfirmationAuthorityChange>, &'static str> {
    let invalid = "invalid_installed_authority_history";
    let watch = path.continuity.as_ref().unwrap_or(&Value::Null);
    let mut changes = watch_authority_changes(watch)?;
    if watch.get("redeliveries").is_some() && !watch["proposals"].is_array() {
        return Err(invalid);
    }
    // The initial validators already checked pre-install changes against the registration.
    // A forwarded successor can also install with the original watch still recorded.
    if initial_history_checked
        && (has_no_installed_put(path) || forwarded_predecessor_uses_initial_watch(path, watch))
    {
        return Ok(Vec::new());
    }
    if watch["proposals"].is_array() {
        changes.retain(|change| change.phase != "applied");
    } else {
        changes.truncate(
            changes
                .iter()
                .take_while(|change| change.phase == "watching")
                .count(),
        );
    }
    if changes.is_empty() {
        if watch["proposal"]["generation"].as_u64().unwrap_or(0) > 0 {
            return Err(invalid);
        }
        return Ok(changes);
    }
    let used = initial.and_then(|read| read.issued).ok_or(invalid)?;
    let image = &watch["fresh_install"];
    let replication = path.replication.as_ref().ok_or(invalid)?;
    let mut previous: ConfirmationWatchCut =
        serde_json::from_value(image["cut"].clone()).map_err(|_| invalid)?;
    let registration = &watch["registration"];
    let generation = initial
        .and_then(|read| read.initial_put)
        .map_or(0, |[_, g, _, _]| g);
    if generation != image["generation"].as_u64().unwrap_or(0) {
        return Err(invalid);
    }
    let initial_context = serde_json::from_value::<[u8; 16]>(image["proof_context"].clone())
        .map(|bytes| format!("{:032x}", u128::from_be_bytes(bytes)))
        .map_err(|_| invalid)?;
    if path.direct_route_epoch.or(path.forwarded_epoch).is_none()
        || image["prepare_started"] != true
        || image["prefix"] != json!(replication.prefix)
        || image.get("prior") != Some(&json!(replication.prior))
        || registration["prior"] != image["prior"]
        || registration["partition"] != replication.prefix.partition
        || registration["result"] != "registered"
        || registration["owner"]["node"] != replication.roles.owner.node
        || registration["owner"]["generation"] != replication.roles.owner.generation
        || registration["backups"].as_array().is_none_or(|roles| {
            roles.len() != replication.roles.backups.len()
                || roles
                    .iter()
                    .zip(&replication.roles.backups)
                    .any(|(record, role)| {
                        record["node"] != role.node || record["generation"] != role.generation
                    })
        })
        || initial.and_then(|read| read.context) != Some(initial_context.as_str())
        || previous.node != used.node
        || previous.term != used.term
        || Some(previous.leader) != used.leader
        || previous.epoch != used.epoch
        || previous.configuration_index != used.configuration_index
        || previous.index != previous.applied
        || previous.applied > previous.commit
        || initial
            .and_then(|read| read.index)
            .is_none_or(|index| index > previous.applied)
        || !path
            .events
            .iter()
            .any(|event| event.step() == ("local_flush", "durable"))
    {
        return Err(invalid);
    }
    let mut term_leader = previous.leader;
    for (index, change) in changes.iter().enumerate().skip(generation as usize) {
        let old = &change.previous;
        let cut = change.cut;
        let expected = if cut.term > old.term {
            "term_changed"
        } else if old.leader != 0 && cut.leader == 0 {
            if cut.configuration_index > old.configuration_index {
                "leader_removed"
            } else {
                "leader_lost"
            }
        } else if old.leader == 0 && cut.leader != 0 {
            "leader_restored"
        } else {
            return Err(invalid);
        };
        if registration["watch"] != change.watch
            || change.watch == 0
            || change.partition != replication.prefix.partition
            || change.generation != index as u64 + 1
            || change.reason != expected
            || cut.node != used.node
            || (old.term, old.leader) != (previous.term, previous.leader)
            || old.epoch < previous.epoch
            || cut.epoch != old.epoch
            || old.configuration_index < previous.configuration_index
            || (expected != "leader_removed" && cut.configuration_index != old.configuration_index)
            || cut.term < old.term
            || cut.applied < previous.applied
            || cut.commit < previous.commit
            || cut.applied != cut.index
            || cut.applied > cut.commit
            || cut.configuration_index > cut.commit
            || (cut.term == old.term
                && cut.leader != 0
                && term_leader != 0
                && cut.leader != term_leader)
            || match change.role.as_str() {
                "leader" => cut.leader != cut.node,
                "candidate" | "pre_candidate" => cut.leader != 0,
                "follower" => false,
                _ => true,
            }
            || match change
                .source
                .as_ref()
                .map(|(source, from, term)| (source.as_str(), *from, *term))
            {
                Some(("MsgTimeoutNow", from, term)) => {
                    from == 0
                        || term < old.term
                        || term >= cut.term
                        || (term == old.term && term_leader != 0 && from != term_leader)
                        || expected != "term_changed"
                        || change.role != "candidate"
                }
                Some(("configuration", 0, 0)) => {
                    !matches!(expected, "leader_removed" | "leader_restored")
                }
                Some(("tick" | "campaign", 0, 0)) => {
                    !matches!(expected, "term_changed" | "leader_lost" | "leader_restored")
                }
                Some((_, from, _)) => from == 0,
                None => true,
            }
        {
            return Err(invalid);
        }
        if cut.term > old.term || cut.leader != 0 {
            term_leader = cut.leader;
        }
        previous = cut;
    }
    Ok(changes)
}

fn confirmation_history(
    path: &PutPath,
    prefix: confirmation::Prefix,
    used: Authority,
) -> Result<Option<ConfirmationHistory>, &'static str> {
    let invalid = "invalid_confirmation_authority_history";
    let diagnostic = path.continuity.as_ref().unwrap_or(&Value::Null);
    if (diagnostic["effect_cut"].is_null() && diagnostic["authority_changes"].is_null())
        || forwarded_predecessor_uses_initial_watch(path, diagnostic)
    {
        return Ok(None);
    }
    let watch = diagnostic["registration"]["watch"]
        .as_u64()
        .ok_or(invalid)?;
    let effect: ConfirmationWatchCut =
        serde_json::from_value(diagnostic["effect_cut"].clone()).map_err(|_| invalid)?;
    let proposal = &diagnostic["proposal"]["cut"];
    let mut changes = watch_authority_changes(diagnostic)?;
    let submitted_history = diagnostic["proposals"].is_array();
    let generation = changes
        .iter()
        .take_while(|change| {
            if submitted_history {
                change.phase != "applied"
            } else {
                change.phase == "watching"
            }
        })
        .count() as u64;
    let proposed = diagnostic["proposal"]["generation"].as_u64().unwrap_or(0);
    if if submitted_history {
        proposed > generation
    } else {
        generation != 0 && proposed != generation
    } {
        return Err(invalid);
    }
    let before_effect = (generation > proposed).then(|| changes[generation as usize - 1].cut);
    let (effect_term, effect_leader) =
        before_effect.map_or((used.term, used.leader), |cut| (cut.term, Some(cut.leader)));
    if watch == 0
        || diagnostic["registration"]["partition"] != prefix.partition
        || diagnostic["effect_index"] != effect.index
        || effect.node != used.node
        || effect.term != effect_term
        || Some(effect.leader) != effect_leader
        || before_effect.is_some_and(|cut| {
            cut.applied >= effect.index
                || cut.epoch != effect.epoch
                || cut.configuration_index > effect.configuration_index
                || cut.commit > effect.commit
        })
        || effect.epoch != prefix.epoch
        || effect.configuration_index < used.configuration_index
        || effect.applied != effect.index
        || effect.index > effect.commit
        || proposal["applied"]
            .as_u64()
            .is_none_or(|index| index >= effect.applied)
        || proposal["commit"]
            .as_u64()
            .is_none_or(|commit| commit > effect.commit)
    {
        return Err(invalid);
    }
    changes.drain(..generation as usize);
    let mut previous = effect;
    let mut term_leader = effect.leader;
    for (number, change) in changes.iter().enumerate() {
        let old = &change.previous;
        let cut = change.cut;
        let leader_removed = cut.configuration_index > old.configuration_index
            && cut.term == old.term
            && old.leader != 0
            && cut.leader == 0;
        let expected_reason = if leader_removed {
            "leader_removed"
        } else if cut.term > old.term {
            "term_changed"
        } else if old.leader != 0 && cut.leader == 0 {
            "leader_lost"
        } else if old.leader == 0 && cut.leader != 0 {
            "leader_restored"
        } else {
            return Err(invalid);
        };
        if change.watch != watch
            || change.partition != prefix.partition
            || change.generation != generation + number as u64 + 1
            || change.phase != "applied"
            || change.reason != expected_reason
            || cut.node != used.node
            || old.term != previous.term
            || old.leader != previous.leader
            || old.epoch < previous.epoch
            || old.configuration_index < previous.configuration_index
            || cut.term < old.term
            || cut.epoch != old.epoch
            || (!leader_removed && cut.configuration_index != old.configuration_index)
            || cut.applied < previous.applied.max(effect.index)
            || cut.index != cut.applied
            || cut.applied > cut.commit
            || cut.commit < previous.commit
            || cut.configuration_index > cut.commit
            || (cut.term == old.term
                && cut.leader != 0
                && term_leader != 0
                && cut.leader != term_leader)
            || match change.role.as_str() {
                "follower" => false,
                "leader" => cut.leader != cut.node,
                "candidate" | "pre_candidate" => cut.leader != 0,
                _ => true,
            }
        {
            return Err(invalid);
        }
        if cut.term > old.term || cut.leader != 0 {
            term_leader = cut.leader;
        }
        previous = cut;
    }
    Ok(Some(ConfirmationHistory {
        watch,
        effect,
        generation,
        changes,
    }))
}

fn validate_certificate_cut(
    cut: &confirmation::CertificateCut,
    event: &PutEvent,
    prefix: confirmation::Prefix,
    used: Authority,
    history: Option<&ConfirmationHistory>,
) -> Result<(), &'static str> {
    let invalid = "invalid_certificate_cut";
    if event.authority() != Some((cut.term, cut.epoch))
        || cut.prefix != prefix
        || cut.term < used.term
        || cut.epoch < used.epoch
        || !(used.configuration_index..=cut.applied).contains(&cut.configuration_index)
        || cut.applied > cut.commit
    {
        return Err(invalid);
    }
    if let Some(history) = history {
        let generation = cut
            .generation
            .and_then(|number| number.checked_sub(history.generation))
            .and_then(|number| usize::try_from(number).ok())
            .ok_or(invalid)?;
        let (before, after) = history
            .changes
            .split_at_checked(generation)
            .ok_or(invalid)?;
        let lower = before.last().map_or(history.effect, |change| change.cut);
        if (cut.term, cut.leader) != (lower.term, lower.leader)
            || cut.epoch < lower.epoch
            || cut.configuration_index < lower.configuration_index
            || cut.applied < lower.applied
            || cut.commit < lower.commit
            || after.first().is_some_and(|next| {
                next.previous.epoch < cut.epoch
                    || next.previous.configuration_index < cut.configuration_index
                    || next.cut.applied < cut.applied
                    || next.cut.commit < cut.commit
            })
        {
            return Err(invalid);
        }
    }
    Ok(())
}

fn validate_confirmation_replicas(
    attempt: &ConfirmationAttempt,
    backups: usize,
    owner: u64,
    fixture_nodes: Option<&[u64; 3]>,
) -> Result<(), &'static str> {
    let roles = &attempt.original_roles;
    if !valid_replica_roles(roles, owner, backups, fixture_nodes) {
        return Err("invalid_confirmation_roles");
    }
    if attempt.acks.len() != backups
        || attempt.acks.iter().zip(&roles.backups).any(|(ack, role)| {
            // A fresh mutation includes the cached decision, so ReplicaApply uses v2.
            ack.version != 2 || ack.replica != *role || ack.prefix != attempt.prefix
        })
    {
        return Err("invalid_confirmation_ack");
    }
    if attempt.probes.len() != backups {
        return Err("invalid_confirmation_echo");
    }
    let mut exact = true;
    let mut remaining = attempt
        .authority
        .as_ref()
        .map(|cut| cut.started_remaining_ns);
    for (slot, (probe, role)) in attempt.probes.iter().zip(&roles.backups).enumerate() {
        if probe.slot != slot
            || matches!(
                probe.response,
                Some(ProbeResponse::Call | ProbeResponse::Decode | ProbeResponse::Mismatch { .. })
            )
            || (!exact && probe.response.is_some())
            || match (&probe.request, remaining) {
                (Some(request), Some(before)) => {
                    !exact
                        || request.target != *role
                        || request.epoch != attempt.epoch
                        || request.partition != attempt.partition
                        || request.required != Some(attempt.prefix)
                        || request.wave.is_some()
                        || request.started_remaining_ns == 0
                        || request.started_remaining_ns > before
                        || request.finished_remaining_ns.is_some() != probe.response.is_some()
                        || request
                            .finished_remaining_ns
                            .is_some_and(|after| after > request.started_remaining_ns)
                }
                (None, _) => attempt.authority.is_some() && probe.response.is_some(),
                (Some(_), None) => true,
            }
        {
            return Err("invalid_confirmation_echo");
        }
        exact = probe
            .response
            .as_ref()
            .is_some_and(|response| exact_echo(attempt, role, response));
        if let Some(request) = &probe.request {
            remaining = request.finished_remaining_ns;
        }
    }
    if (!exact && (attempt.read_index_entered || attempt.outcome == ConfirmationOutcome::Confirmed))
        || attempt.authority.as_ref().is_some_and(|cut| {
            attempt.read_index_entered != cut.read_remaining_ns.is_some()
                || cut
                    .read_remaining_ns
                    .is_some_and(|read| read == 0 || remaining.is_none_or(|last| read > last))
        })
    {
        return Err("invalid_confirmation_echo");
    }
    Ok(())
}

fn validate_confirmation_read<'a>(
    rows: &mut &'a [OwnerRow],
    attempt: &ConfirmationAttempt,
    initial_context: Option<&str>,
    authority: Authority,
    later_authority_changes: &[ConfirmationAuthorityChange],
) -> Result<Option<OwnerAttempt<'a>>, &'static str> {
    if !attempt.read_index_entered {
        if attempt.context.is_some()
            || attempt.proof_index.is_some()
            || attempt.outcome == ConfirmationOutcome::Confirmed
        {
            return Err("missing_confirmation_read");
        }
        return Ok(None);
    }
    let [entered, tail @ ..] = *rows else {
        return Err("missing_confirmation_read");
    };
    if !matches!(
        &entered.event,
        Event::Entered { refresh_of: None, initial_refresh: None, confirmation_of: Some(context), continuation_of: None, redelivery_of: None, attempt: Some(number) }
            if Some(context.as_str()) == initial_context && *number == attempt.attempt
    ) {
        return Err("invalid_confirmation_link");
    }
    let count = if matches!(
        tail.first().map(|row| &row.event),
        Some(Event::Issued { .. })
    ) {
        3
    } else {
        2
    };
    let (group, rest) = rows
        .split_at_checked(count)
        .ok_or("missing_confirmation_read")?;
    if rest
        .first()
        .is_some_and(|row| !matches!(row.event, Event::Entered { .. }))
    {
        return Err("missing_or_repeated_owner_stage");
    }
    let read = validate_attempt(group, attempt.outcome == ConfirmationOutcome::Confirmed)?;
    if read.context != attempt.context.as_deref() {
        return Err("confirmation_context_mismatch");
    }
    if read.issued.is_some_and(|issued| issued != authority) {
        return Err("confirmation_authority_mismatch");
    }
    // A newer epoch or configuration can explain a retry. Confirmation itself
    // still requires equality with the issued authority.
    let revoked = read
        .issued
        .zip(read.retired)
        .is_some_and(|(issued, retired)| {
            retired.epoch < issued.epoch
                || retired.configuration_index < issued.configuration_index
                || retired
                    != Authority {
                        epoch: retired.epoch,
                        configuration_index: if attempt.configuration_index.is_some() {
                            retired.configuration_index
                        } else {
                            issued.configuration_index
                        },
                        ..issued
                    }
        });
    let election_retry = revoked
        && attempt.outcome == ConfirmationOutcome::Retry
        && read.outcome == Outcome::Unavailable
        && read.retired.is_some_and(|retired| {
            later_authority_changes.iter().any(|change| {
                let cut = change.cut;
                retired.term == cut.term
                    && retired.leader.unwrap_or(0) == cut.leader
                    && retired.eligible == (cut.leader != 0)
                    && retired.epoch >= cut.epoch
                    && retired.configuration_index >= cut.configuration_index
            })
        });
    if (read.outcome == Outcome::Timeout && attempt.outcome != ConfirmationOutcome::Expired)
        || (revoked
            && !election_retry
            && matches!(
                attempt.outcome,
                ConfirmationOutcome::Retry | ConfirmationOutcome::Confirmed
            ))
    {
        return Err("invalid_confirmation_outcome");
    }
    if attempt.proof_index != read.index.filter(|_| read.outcome == Outcome::Completed)
        || attempt
            .proof_index
            .is_some_and(|index| index < attempt.candidate_index)
    {
        return Err("confirmation_index_mismatch");
    }
    if read.outcome == Outcome::Cancelled
        && !matches!(
            attempt.outcome,
            ConfirmationOutcome::Cancelled | ConfirmationOutcome::Expired
        )
    {
        return Err("invalid_confirmation_outcome");
    }
    *rows = rest;
    Ok(Some(read))
}

fn validate_confirmation<'a>(
    path: &PutPath,
    writer: WriterAttempt<'_>,
    initial_reads: &[OwnerAttempt<'_>],
    (successor_read, continued_read): (Option<&OwnerAttempt<'_>>, Option<&OwnerAttempt<'_>>),
    mut rows: &'a [OwnerRow],
    fixture_nodes: Option<&[u64; 3]>,
    backups: usize,
) -> Result<Vec<&'a str>, &'static str> {
    use ConfirmationOutcome::{Cancelled, Confirmed, Expired, Rejected, Retry};

    let [steps @ .., decision] = path.events.as_slice() else {
        return Err("missing_put_decision");
    };
    let terminal = &steps[steps.len() - 1];
    let confirmed_after_election =
        terminal.step() == ("certificate", "confirmed_after_authority_change");
    let confirmed = matches!(
        terminal.step(),
        (
            "certificate",
            "confirmed_after_epoch_change"
                | "confirmed_after_configuration_change"
                | "confirmed_after_authority_change"
        )
    );
    validate_backup_count(path, backups)?;
    let Some(first) = path.confirmations.first() else {
        return if confirmed || !rows.is_empty() {
            Err("missing_confirmation_evidence")
        } else {
            Ok(Vec::new())
        };
    };
    let observed = steps
        .iter()
        .rfind(|event| {
            matches!(
                event.step(),
                (
                    "certificate",
                    "epoch_changed_exact" | "configuration_changed_exact"
                )
            )
        })
        .ok_or("missing_confirmation_observation")?;
    let observation_epoch = observed.epoch.ok_or("missing_confirmation_observation")?;
    let initial = continued_read
        .or(successor_read)
        .or_else(|| initial_reads.last())
        .ok_or("missing_confirmation_initial_proof")?;
    let used = initial.issued.ok_or("missing_confirmation_initial_proof")?;
    let history = confirmation_history(path, first.prefix, used)?;
    if let Some(cut) = &path.certificate_cut {
        validate_certificate_cut(cut, observed, first.prefix, used, history.as_ref())?;
    } else if history.is_some() {
        return Err("missing_certificate_cut");
    }
    let successor_epoch = if let Some(predecessor) = &path.predecessor_read {
        let registration =
            &path.continuity.as_ref().ok_or("missing_successor_watch")?["registration"];
        let cut = &registration["cut"];
        let successor = successor_read
            .and_then(|read| read.issued)
            .ok_or("missing_successor_watch")?;
        if registration["prior"] != json!(predecessor.prefix)
            || first.prior != Some(predecessor.prefix)
            || cut["term"] != successor.term
            || cut["leader"].as_u64() != successor.leader
            || cut["applied"] != cut["commit"]
            || cut["index"]
                .as_u64()
                .zip(predecessor.proof_index)
                .is_none_or(|(registered, proof)| registered < proof)
        {
            return Err("invalid_successor_watch");
        }
        Some(cut["epoch"].as_u64().ok_or("missing_successor_watch")?)
    } else {
        None
    };
    let configuration_observed = observed.step() == ("certificate", "configuration_changed_exact");
    if confirmed
        && !confirmed_after_election
        && (observed.term != Some(used.term)
            || steps
                .iter()
                .any(|event| event.step() == ("certificate", "term_changed")))
    {
        return Err("confirmation_authority_mismatch");
    }
    let mut contexts = Vec::new();
    let mut previous: Option<&ConfirmationAttempt> = None;
    // The latest epoch and applied index that an earlier attempt observed.
    // Whether the previous attempt could end in a retry at an unchanged epoch.
    let mut retry_explained = true;
    // Whether Raft itself refused the final cut after the exact image.
    let mut retried_by_raft = false;
    let (mut seen_epoch, mut seen_index) = (observation_epoch, first.effect_index);
    let mut seen_configuration = used.configuration_index;
    let mut previous_generation = history.as_ref().map_or(0, |history| history.generation);
    let mut previous_remaining_ns = None;
    for (index, attempt) in path.confirmations.iter().enumerate() {
        let last = index + 1 == path.confirmations.len();
        if attempt.attempt != index as u64 + 1
            || (!last && attempt.outcome != Retry)
            || (last
                && match (decision.outcome.as_str(), attempt.outcome) {
                    ("success", Confirmed) => !confirmed,
                    ("ambiguous", Retry | Rejected | Expired)
                    | ("cancelled", Retry | Cancelled) => false,
                    _ => true,
                })
        {
            return Err("invalid_confirmation_outcome");
        }
        if attempt.partition != writer.partition
            || attempt.prefix.partition != writer.partition
            || attempt.prefix.epoch != attempt.install_epoch
            || attempt.prefix != first.prefix
            || attempt.prior != first.prior
            || attempt.prefix.version == 0
            || attempt.prior.is_some_and(|prior| {
                prior.partition != attempt.partition
                    || prior.epoch > attempt.route_epoch
                    || prior.version == 0
                    || prior.version.checked_add(1) != Some(attempt.prefix.version)
                    || prior.digest != attempt.prefix.previous
            })
            || (attempt.prior.is_none()
                && (attempt.prefix.version != 1 || attempt.prefix.previous != [0; 32]))
        {
            return Err("invalid_confirmation_prefix");
        }
        let configuration = attempt
            .configuration_index
            .unwrap_or(used.configuration_index);
        let mut candidate_authority = Authority {
            epoch: attempt.epoch,
            configuration_index: configuration,
            ..used
        };
        let mut later_changes = &[][..];
        let generation = match (&history, &attempt.authority) {
            (None, None) if !confirmed_after_election => 0,
            (Some(history), Some(authority)) => {
                let position = authority
                    .generation
                    .checked_sub(history.generation)
                    .and_then(|value| usize::try_from(value).ok())
                    .ok_or("invalid_confirmation_authority_history")?;
                let (changes, later) = history
                    .changes
                    .split_at_checked(position)
                    .ok_or("invalid_confirmation_authority_history")?;
                later_changes = later;
                let latest = changes.last().map_or(history.effect, |change| change.cut);
                let term = latest.term;
                let leader = Some(latest.leader);
                let min_wait = match authority.authority_polls {
                    0 => 0,
                    1 => CONFIRMATION_PAUSE_NS,
                    count => (count - 2)
                        .saturating_mul(4 * CONFIRMATION_PAUSE_NS)
                        .saturating_add(3 * CONFIRMATION_PAUSE_NS),
                };
                let before_wait = previous_remaining_ns.map_or_else(
                    || {
                        observed
                            .remaining_us
                            .saturating_mul(1000)
                            .saturating_add(999)
                    },
                    |earlier: u64| earlier.saturating_sub(CONFIRMATION_PAUSE_NS),
                );
                let bad_budget = authority.started_remaining_ns == 0
                    || authority.authority_wait_ns < min_wait
                    || (authority.authority_polls == 0 && authority.authority_wait_ns != 0)
                    || authority
                        .started_remaining_ns
                        .saturating_add(authority.authority_wait_ns)
                        > before_wait;
                if authority.watch != history.watch
                    || authority.term != term
                    || leader != Some(authority.leader)
                    || authority.leader == 0
                    || authority.commit_term != Some(term)
                    || authority.generation < previous_generation
                    || history.effect.index != attempt.effect_index
                    || latest.epoch > attempt.epoch
                    || latest.configuration_index > configuration
                    || latest.commit > attempt.candidate_index
                    || later.first().is_some_and(|next| {
                        next.previous.epoch < attempt.epoch
                            || next.previous.configuration_index < configuration
                            || next.cut.applied < attempt.candidate_index
                            || next.cut.commit < attempt.candidate_index
                    })
                    || (attempt.outcome == Confirmed
                        && (!later.is_empty()
                            || confirmed_after_election != (authority.generation != 0)
                            || terminal.term != Some(term)))
                {
                    return Err("invalid_confirmation_authority_history");
                }
                if bad_budget {
                    return Err("invalid_confirmation_deadline");
                }
                candidate_authority.term = term;
                candidate_authority.leader = leader;
                previous_remaining_ns = Some(
                    authority
                        .read_remaining_ns
                        .unwrap_or(authority.started_remaining_ns),
                );
                authority.generation
            }
            _ => return Err("invalid_confirmation_authority_history"),
        };
        let generation_advanced = generation > previous_generation;
        if observed
            .term
            .is_some_and(|term| term > candidate_authority.term)
            || path.certificate_cut.as_ref().is_some_and(|cut| {
                cut.generation.is_none_or(|observed| observed > generation)
                    || cut.configuration_index > configuration
                    || cut.commit > attempt.candidate_index
            })
        {
            return Err("invalid_confirmation_authority_history");
        }
        previous_generation = generation;
        if configuration < seen_configuration
            || configuration > attempt.candidate_index
            || (configuration_observed && configuration <= used.configuration_index)
        {
            return Err("confirmation_authority_mismatch");
        }
        let configuration_advanced = configuration
            > previous
                .and_then(|last| last.configuration_index)
                .unwrap_or(used.configuration_index);
        if attempt.install_epoch != used.epoch
            || attempt.route_epoch != first.route_epoch
            || successor_epoch
                .or(path.direct_route_epoch)
                .or(path.forwarded_epoch)
                .is_some_and(|epoch| attempt.route_epoch != epoch)
            || attempt.route_epoch > attempt.install_epoch
            || (attempt.route_epoch < attempt.install_epoch
                && !path.refreshed
                && path.direct_route_epoch.is_none()
                && path.forwarded_epoch.is_none()
                && successor_read.is_none()
                && continued_read.is_none())
            || (path.refreshed
                && successor_epoch.is_none()
                && Some(attempt.route_epoch) != initial_reads[0].issued.map(|a| a.epoch))
            || if configuration_observed {
                attempt.install_epoch != observation_epoch
            } else {
                attempt.install_epoch >= observation_epoch
            }
            || attempt.epoch < seen_epoch
            || attempt.epoch.checked_sub(attempt.route_epoch) != Some(attempt.transitions)
        {
            return Err("invalid_confirmation_epoch");
        }
        // Each entry changes the epoch at most once, so the transitions since the
        // effect or the previous attempt need as many indices of their own.
        let (from_epoch, unchanged) = previous.map_or((attempt.install_epoch, None), |last| {
            (last.epoch, Some(last.last_transition_index))
        });
        let since = attempt.epoch - from_epoch;
        if initial
            .index
            .is_none_or(|index| index >= attempt.effect_index)
            || attempt.effect_index != first.effect_index
            || ((attempt.transitions == 0) != (attempt.last_transition_index == 0))
            || attempt.last_transition_index > attempt.candidate_index
            || attempt.candidate_index < seen_index
            || if since == 0 {
                unchanged.map_or(
                    attempt.last_transition_index > attempt.effect_index,
                    |last| attempt.last_transition_index != last,
                ) || (retried_by_raft
                    && !generation_advanced
                    && attempt.candidate_index == seen_index)
            } else {
                attempt
                    .last_transition_index
                    .checked_sub(seen_index)
                    .is_none_or(|indices| indices < since)
            }
        {
            return Err("invalid_confirmation_indices");
        }
        if since == 0 && !configuration_advanced && !generation_advanced && !retry_explained {
            return Err("unexplained_confirmation_retry");
        }
        previous = Some(attempt);
        seen_epoch = attempt.epoch;
        seen_index = attempt.candidate_index;
        seen_configuration = configuration;
        if attempt.original_roles != first.original_roles {
            return Err("invalid_confirmation_roles");
        }
        validate_confirmation_replicas(attempt, backups, used.node, fixture_nodes)?;
        let read = validate_confirmation_read(
            &mut rows,
            attempt,
            path.proof_context.as_deref(),
            candidate_authority,
            later_changes,
        )?;
        if let Some(read) = &read {
            contexts.extend(read.context);
            if let Some(retired) = read.retired {
                seen_epoch = seen_epoch.max(retired.epoch);
                seen_configuration = seen_configuration.max(retired.configuration_index);
            }
        }
        // ReadIndex delivery means that this index was applied before the epoch grew.
        seen_index = seen_index.max(attempt.proof_index.unwrap_or(0));
        if attempt.local_image.is_some() && attempt.proof_index.is_none() {
            return Err("missing_confirmation_read");
        }
        // The server refuses at once without the exact image, and nothing after
        // this check waits, so the caller cannot cancel there.
        if match attempt.local_image {
            None => false,
            Some(LocalImage::Exact) => attempt.outcome == Cancelled,
            Some(LocalImage::Absent | LocalImage::Unreadable) => {
                attempt.decision.is_some() || !matches!(attempt.outcome, Rejected | Expired)
            }
        } {
            return Err("invalid_confirmation_local_image");
        }
        let wrong_echo = attempt
            .probes
            .iter()
            .zip(&attempt.original_roles.backups)
            .any(|(probe, role)| {
                probe
                    .response
                    .as_ref()
                    .is_some_and(|response| !exact_echo(attempt, role, response))
            });
        // The server waits only for an echo, the fresh proof or the storage lane.
        let waiting = match &read {
            None => !wrong_echo && attempt.probes.iter().any(|probe| probe.response.is_none()),
            Some(read) => {
                read.outcome == Outcome::Cancelled
                    || (attempt.proof_index.is_some() && attempt.local_image.is_none())
            }
        };
        if attempt.outcome == Cancelled && !waiting {
            return Err("invalid_confirmation_outcome");
        }
        let transfer = attempt.retry_reason.is_some();
        if transfer
            && (attempt.authority.is_none()
                || candidate_authority.leader != Some(used.node)
                || !matches!(attempt.outcome, Retry | Expired)
                || attempt.decision.is_some())
        {
            return Err("invalid_confirmation_retry_reason");
        }
        retried_by_raft = attempt.local_image.is_some() && !transfer;
        retry_explained = wrong_echo
            || transfer
            || attempt.local_image.is_some()
            || read
                .as_ref()
                .is_some_and(|read| read.outcome != Outcome::Completed);
        // Each earlier attempt was followed by the full pause.
        let pauses = index as u64 * CONFIRMATION_PAUSE_NS;
        let too_early = |remaining_ns: u64| {
            remaining_ns.saturating_add(pauses) >= (observed.remaining_us + 1).saturating_mul(1000)
        };
        if last
            && (too_early(decision.remaining_us.saturating_mul(1000))
                || (attempt.outcome == Expired && decision.remaining_us != 0))
        {
            return Err("invalid_confirmation_deadline");
        }
        if let Some(final_cut) = &attempt.decision {
            if final_cut.prefix != attempt.prefix
                || final_cut.roles != attempt.original_roles
                || !final_cut.continuous
                || !final_cut.no_own_task
                || !final_cut.admitted
                || !final_cut.scope_matches
                || attempt.local_image != Some(LocalImage::Exact)
            {
                return Err("invalid_confirmation_final_cut");
            }
            // The server reads this epoch under the lock of the strict decision.
            if final_cut.epoch != attempt.epoch {
                return Err("invalid_confirmation_epoch");
            }
            if final_cut.term != candidate_authority.term
                || Some(final_cut.leader) != candidate_authority.leader
                || final_cut.configuration_index != configuration
            {
                return Err("confirmation_authority_mismatch");
            }
            if attempt
                .proof_index
                .is_none_or(|index| index > final_cut.applied)
                || final_cut.applied != final_cut.commit
            {
                return Err("invalid_confirmation_indices");
            }
            if attempt.outcome == Confirmed {
                if terminal.epoch != Some(attempt.epoch) {
                    return Err("invalid_confirmation_epoch");
                }
                if final_cut.remaining_ns == 0
                    || attempt.authority.as_ref().is_some_and(|cut| {
                        cut.read_remaining_ns
                            .is_none_or(|read| final_cut.remaining_ns > read)
                    })
                    || too_early(final_cut.remaining_ns)
                    || !(terminal.remaining_us..=observed.remaining_us)
                        .contains(&(final_cut.remaining_ns / 1000))
                {
                    return Err("invalid_confirmation_deadline");
                }
            } else if attempt.outcome != Expired || final_cut.remaining_ns != 0 {
                return Err("invalid_confirmation_outcome");
            }
        } else if attempt.outcome == Confirmed {
            return Err("missing_confirmation_final_cut");
        }
    }
    if !rows.is_empty() {
        return Err("unexpected_confirmation_read");
    }
    Ok(contexts)
}

fn uses_observed_initial(path: &PutPath, rows: &[OwnerRow]) -> bool {
    path.observed_initial
        || rows.iter().any(|row| {
            matches!(
                row.event,
                Event::Issued {
                    initial_put: Some(_),
                    ..
                }
            )
        })
        // A modern watch can expire before issuing Q. After an intervening
        // effect, the server can issue an ordinary Q under that same watch.
        || (path.continuity.as_ref().is_some_and(|watch| {
            watch["registration"]["initial_joint"].is_boolean()
                && !(path.forwarded_epoch.is_some()
                    && watch["revocation"]["reason"] == "different_effect"
                    && rows.iter().any(|row| matches!(row.event, Event::Issued { .. })))
        }) && path.events.iter().rev().nth(1).is_some_and(|event| {
            event.step() == ("read_index", "deadline_expired")
        }))
}

fn validate_forwarded_registration(
    path: &PutPath,
    reads: &[OwnerAttempt<'_>],
    attempt: WriterAttempt<'_>,
    fixture_nodes: Option<&[u64; 3]>,
    backups: usize,
    observed_initial: bool,
) -> Result<bool, &'static str> {
    let invalid = "invalid_initial_history";
    let watch = path.continuity.as_ref().ok_or(invalid)?;
    let registration = &watch["registration"];
    let cut: ConfirmationWatchCut =
        serde_json::from_value(registration["cut"].clone()).map_err(|_| invalid)?;
    let prior: Option<confirmation::Prefix> =
        serde_json::from_value(registration.get("prior").ok_or(invalid)?.clone())
            .map_err(|_| invalid)?;
    let role = |record: &Value| {
        let fingerprint = record["node_sha256"].as_str().ok_or(invalid)?;
        if fingerprint.len() != 64
            || !fingerprint
                .bytes()
                .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
        {
            return Err(invalid);
        }
        Ok(Role {
            node: record["node"].as_u64().ok_or(invalid)?,
            generation: record["generation"].as_u64().ok_or(invalid)?,
        })
    };
    let roles = confirmation::Roles {
        owner: role(&registration["owner"])?,
        backups: registration["backups"]
            .as_array()
            .ok_or(invalid)?
            .iter()
            .map(role)
            .collect::<Result<_, _>>()?,
    };
    if !valid_replica_roles(&roles, cut.node, backups, fixture_nodes)
        || fixture_nodes.is_some_and(|nodes| {
            roles.owner.node != nodes[usize::from(attempt.writer_slot)]
                || !roles.backups.iter().any(|role| {
                    role.node == nodes[usize::from(writer_ingress(attempt.writer_slot, true))]
                })
        })
        || prior.is_some_and(|prior| {
            prior.partition != attempt.partition || prior.version == 0 || prior.epoch > cut.epoch
        })
        || path
            .replication
            .as_ref()
            .is_some_and(|replication| replication.roles != roles)
    {
        return Err(invalid);
    }

    let mut interleaved = false;
    let readiness_prior = if observed_initial {
        if let Some(predecessor) = &path.predecessor_read {
            if !prefix_follows(predecessor.prefix, prior) {
                return Err(invalid);
            }
        } else if path
            .replication
            .as_ref()
            .is_some_and(|replication| replication.prior != prior)
        {
            return Err(invalid);
        }
        Some(prior)
    } else {
        let (_, history) = validate_initial_history(path, attempt.partition)?;
        if let Some((read, authority)) = reads
            .first()
            .and_then(|read| read.issued.map(|authority| (read, authority)))
        {
            // An ordinary Q is allowed only after an intervening effect revoked
            // the registration on its original route, before its first issue.
            let revocation: ConfirmationWatchCut =
                serde_json::from_value(watch["revocation"]["cut"].clone()).map_err(|_| invalid)?;
            let same_authority = |cut: ConfirmationWatchCut| {
                (
                    cut.node,
                    cut.term,
                    Some(cut.leader),
                    cut.epoch,
                    cut.configuration_index,
                ) == (
                    authority.node,
                    authority.term,
                    authority.leader,
                    authority.epoch,
                    authority.configuration_index,
                )
            };
            if history.len() != 1
                || !same_authority(cut)
                || !same_authority(revocation)
                || watch["phase"] != "revoked"
                || watch["revocation"]["phase"] != "watching"
                || watch["revocation"]["reason"] != "different_effect"
                || ["fresh_install", "proposals", "effect_index", "effect_cut"]
                    .iter()
                    .any(|field| !watch[*field].is_null())
                || path.initial_registration.is_some()
                || !path.confirmations.is_empty()
                || !path.continuations.is_empty()
                || revocation.index != revocation.applied
                || revocation.index <= cut.applied
                || revocation.commit < revocation.index
                || read.index.is_some_and(|index| index < revocation.commit)
            {
                return Err(invalid);
            }
            let follows_interleaving = |current: confirmation::Prefix| {
                let registered_version = prior.map_or(0, |prior| prior.version);
                current.partition == attempt.partition
                    && current.epoch <= cut.epoch
                    && current.version > registered_version
                    && (current.version - registered_version != 1 || prefix_follows(current, prior))
            };
            interleaved = true;
            if let Some(predecessor) = &path.predecessor_read {
                // Readiness used Y before PLAN-022 completed Z. The ensuing
                // installation is based on Z, without registering a new watch.
                let ready = path
                    .readiness_probes
                    .first()
                    .map(|probe| {
                        probe
                            .request
                            .as_ref()
                            .and_then(|request| request.required)
                            .filter(|&required| {
                                follows_interleaving(required)
                                    && prefix_follows(predecessor.prefix, Some(required))
                            })
                            .ok_or(invalid)
                    })
                    .transpose()?;
                if predecessor
                    .prefix
                    .version
                    .saturating_sub(prior.map_or(0, |prior| prior.version))
                    < 2
                    || path
                        .replication
                        .as_ref()
                        .is_some_and(|replication| replication.prior != Some(predecessor.prefix))
                {
                    return Err(invalid);
                }
                ready.map(Some)
            } else {
                let readiness_prior = path
                    .replication
                    .as_ref()
                    .map(|replication| replication.prior);
                if readiness_prior
                    .is_some_and(|prior| prior.is_none_or(|current| !follows_interleaving(current)))
                {
                    return Err(invalid);
                }
                readiness_prior
            }
        } else {
            if !has_no_installed_put(path) {
                return Err(invalid);
            }
            if let Some(revocation) = watch.get("revocation").filter(|row| !row.is_null()) {
                let revoked: ConfirmationWatchCut =
                    serde_json::from_value(revocation["cut"].clone()).map_err(|_| invalid)?;
                let last = history.last().ok_or(invalid)?.cut;
                if watch["phase"] != "revoked"
                    || revocation["phase"] != "watching"
                    || revoked.node != last.node
                    || revoked.term < last.term
                    || revoked.epoch < last.epoch
                    || revoked.configuration_index < last.configuration_index
                    || revoked.configuration_index > revoked.applied
                    || revoked.index != revoked.applied
                    || revoked.applied < last.applied
                    || revoked.commit < last.commit.max(revoked.applied)
                {
                    return Err(invalid);
                }
            }
            Some(prior)
        }
    };

    if path.readiness_probes.iter().any(|probe| {
        probe.request.as_ref().is_none_or(|request| {
            roles.backups.get(probe.slot) != Some(&request.target)
                || readiness_prior.is_some_and(|prior| request.required != prior)
        })
    }) {
        return Err(invalid);
    }
    Ok(interleaved)
}

#[derive(Debug, PartialEq)]
enum ServerValidation<'a> {
    Put {
        contexts: Vec<&'a str>,
        execution_index: Option<u64>,
    },
    RouteRefused(RouteRefusal),
    ForwardUnknown,
}

fn required_put_path<'a>(
    rows: &'a InvocationRows,
    attempt: WriterAttempt<'_>,
) -> Result<&'a ServerRow<PutPath>, &'static str> {
    let path = match rows.put_path.as_slice() {
        [] => return Err("missing_put_path"),
        [path] => path,
        _ => return Err("repeated_put_path"),
    };
    validate_proposed_value_digest(&path.record, attempt.value_sha256)?;
    Ok(path)
}

fn validate_server_history<'a>(
    attempt: WriterAttempt<'_>,
    rows: &'a InvocationRows,
    fixture_nodes: Option<&[u64; 3]>,
    backups: usize,
) -> Result<ServerValidation<'a>, &'static str> {
    let checked = validate_server(attempt, rows, fixture_nodes, backups)?;
    if let (true, ServerValidation::Put { contexts, .. }, [path]) =
        (rows.history_v1, &checked, rows.put_path.as_slice())
    {
        let distinct: BTreeSet<_> = contexts.iter().collect();
        if distinct.len() != contexts.len() {
            return Err("repeated_raft_context");
        }
        let (decision, last) = match path.record.events.as_slice() {
            [.., last, decision] => (decision, last),
            _ => return Err("missing_put_decision"),
        };
        let path = &path.record;
        if path
            .confirmations
            .iter()
            .any(|attempt| attempt.configuration_index.is_none())
        {
            return Err("history_missing_candidate_configuration");
        }
        if decision.outcome == "success"
            && path.decision_remaining_ns.is_none_or(|ns| {
                ns == 0 || ns / 1000 != decision.remaining_us || ns / 1000 > last.remaining_us
            })
        {
            return Err("history_invalid_decision_deadline");
        }
        let watch = path.continuity.as_ref().unwrap_or(&Value::Null);
        let reused_installation = decision.outcome == "success"
            && path.direct_route_epoch.is_some()
            && path.first_read_context.is_some()
            && path.predecessor_read.is_none()
            && path
                .certificate_cut
                .as_ref()
                .is_some_and(|cut| cut.generation.is_none())
            && watch["registration"].is_object()
            && watch["phase"] == "watching"
            && watch["fresh_install"].is_null()
            && watch["proposal"].is_null();
        let valid_reason = match (last.step(), decision.outcome.as_str()) {
            (_, _) if reused_installation => watch["candidate_refusal"] == "reused_pending",
            (
                ("certificate", "epoch_changed_exact" | "configuration_changed_exact"),
                "ambiguous",
            ) if path.confirmations.is_empty() => {
                (watch["candidate_refusal"] == "deadline_expired" && decision.remaining_us == 0)
                    || (watch["candidate_refusal"] == "revoked" && watch["phase"] == "revoked")
                    || (watch["candidate_refusal"] == "missing_watch"
                        && watch["proposal"].is_null())
            }
            _ => true,
        };
        if !valid_reason {
            return Err("history_missing_candidate_refusal");
        }
        let mut initial = path
            .events
            .iter()
            .take_while(|event| !is_continuation_start(event));
        if initial.any(|event| event.step() == ("proposal", "started"))
            && path.replication.as_ref().is_none_or(|cut| {
                let acks = path
                    .continuations
                    .first()
                    .map_or(path.replica_acks.as_slice(), |attempt| {
                        attempt.previous_acks.as_slice()
                    });
                !exact_continuation_acks(acks, &cut.roles.backups, cut.prefix)
            })
        {
            return Err("history_initial_ack_mismatch");
        }
    }
    Ok(checked)
}

fn validate_traced_attempt<'a>(
    attempt: WriterAttempt<'_>,
    rows: &'a InvocationRows,
    nodes: Option<&[u64; 3]>,
    backups: usize,
    forward: bool,
) -> Result<ServerValidation<'a>, &'static str> {
    match (forward, rows.forwarded.is_some()) {
        (true, false) => Err("missing_forward_hop"),
        (false, true) => Err("unexpected_forward_hop"),
        _ => validate_server_history(attempt, rows, nodes, backups),
    }
}

fn validate_server<'a>(
    attempt: WriterAttempt<'_>,
    rows: &'a InvocationRows,
    fixture_nodes: Option<&[u64; 3]>,
    backups: usize,
) -> Result<ServerValidation<'a>, &'static str> {
    let path = if rows.forwarded.is_none() {
        Some(required_put_path(rows, attempt)?)
    } else {
        None
    };
    let reply = match rows.reply.as_slice() {
        [] => return Err("missing_hc2_reply"),
        [reply] => reply,
        _ => return Err("repeated_hc2_reply"),
    };
    let forwarded = rows.forwarded.is_some();
    let execution_slot = rows.expected_refresh_slot.unwrap_or(attempt.writer_slot);
    if path.is_some_and(|path| path.member_slot != execution_slot)
        || rows
            .owner
            .iter()
            .chain(&rows.redelivery)
            .any(|row| row.member_slot != execution_slot)
    {
        return Err("wrong_owner");
    }
    if reply.member_slot != writer_ingress(attempt.writer_slot, forwarded) {
        return Err(if forwarded {
            "wrong_forward_ingress"
        } else {
            "wrong_owner"
        });
    }
    let mut unknown_owner = None;
    let (path, reply_expired, waited, forwarded) = if let Some(hop) = &rows.forwarded {
        let checked = if rows.forward_profile_c {
            hop.validate_c(attempt, reply, rows, fixture_nodes, backups)?
        } else {
            hop.validate(attempt, reply, rows)?
        };
        let (reply_expired, waited, remote) = match checked {
            forward::ForwardDisposition::Put {
                reply_expired,
                waited,
            } => (reply_expired, waited, true),
            forward::ForwardDisposition::Local => (false, false, false),
            forward::ForwardDisposition::SendRefused(reason) => {
                validate_reply("refused", reason.reply(), &reply.record, attempt)?;
                return Ok(ServerValidation::RouteRefused(reason));
            }
            forward::ForwardDisposition::Unknown { dropped, owner } => {
                validate_reply(
                    if dropped { "cancelled" } else { "ambiguous" },
                    (StableErrorCode::StableErrorUnavailable, "Unavailable"),
                    &reply.record,
                    attempt,
                )?;
                let Some(owner) = owner else {
                    return Ok(ServerValidation::ForwardUnknown);
                };
                let waited = owner.waited;
                unknown_owner = Some(owner);
                (false, waited, true)
            }
            forward::ForwardDisposition::Refused(reason)
            | forward::ForwardDisposition::RefreshRefused(reason) => {
                if !rows.put_path.is_empty()
                    || !rows.owner.is_empty()
                    || !rows.redelivery.is_empty()
                {
                    return Err("execution_after_forward_route_refusal");
                }
                validate_reply("refused", reason.reply(), &reply.record, attempt).map_err(
                    |error| match error {
                        "invalid_hc2_reply" | "put_decision_reply_mismatch"
                            if matches!(
                                checked,
                                forward::ForwardDisposition::RefreshRefused(_)
                            ) =>
                        {
                            "invalid_forward_refresh_stop_reply"
                        }
                        "invalid_hc2_reply" | "put_decision_reply_mismatch" => {
                            "invalid_forward_route_refusal_reply"
                        }
                        _ => error,
                    },
                )?;
                return Ok(ServerValidation::RouteRefused(reason));
            }
        };
        let path = required_put_path(rows, attempt)?;
        if path.member_slot != execution_slot {
            return Err("wrong_owner");
        }
        if remote {
            forward::validate_path(&path.record, waited)?;
        }
        (path, reply_expired, waited, remote)
    } else {
        (
            path.expect("direct path already checked"),
            false,
            false,
            false,
        )
    };
    let execution_nodes = fixture_nodes.map(|nodes| {
        let mut nodes = *nodes;
        nodes.swap(
            usize::from(execution_slot),
            usize::from(attempt.writer_slot),
        );
        nodes
    });
    let fixture_nodes = execution_nodes.as_ref();
    if rows
        .owner
        .windows(2)
        .any(|pair| pair[0].line >= pair[1].line)
    {
        return Err("missing_or_repeated_owner_stage");
    }
    if rows
        .owner
        .iter()
        .chain(&rows.redelivery)
        .any(|row| row.line >= path.line)
        || (!forwarded && path.line >= reply.line)
    {
        return Err("invalid_server_trace_order");
    }
    validate_read_order(&path.record, &rows.owner, &rows.redelivery)?;
    let confirmation = rows
        .owner
        .iter()
        .position(|row| {
            matches!(
                row.event,
                Event::Entered {
                    confirmation_of: Some(_),
                    ..
                } | Event::Entered {
                    attempt: Some(_),
                    ..
                }
            )
        })
        .unwrap_or(rows.owner.len());
    let (initial, confirmation) = rows.owner.split_at(confirmation);
    let observed_initial = uses_observed_initial(&path.record, initial);
    if rows.forward_profile_c
        && rows
            .forwarded
            .as_ref()
            .and_then(ForwardHop::local_execution_at)
            .is_some()
        && path
            .record
            .events
            .last()
            .is_some_and(|event| event.step() == ("decision", "success"))
    {
        validate_initial_history(&path.record, attempt.partition)?;
        if path.record.certificate_cut.is_none() {
            return Err("missing_certificate_cut");
        }
    }
    if !observed_initial
        && (!path.record.initial_authority_waits.is_empty()
            || path.record.initial_wait_deadline_overrun_ns.is_some())
    {
        return Err("missing_initial_refresh");
    }
    let watched_initial = observed_initial || path.record.first_read_context.is_some();
    let reads = if observed_initial {
        let success = path
            .record
            .events
            .last()
            .is_some_and(|event| event.step() == ("decision", "success"));
        validate_observed_initial_reads(&path.record, initial, success, attempt.partition)?
    } else if watched_initial {
        let success = path
            .record
            .events
            .last()
            .is_some_and(|event| event.step() == ("decision", "success"));
        validate_watched_initial_reads(&path.record, initial, success, attempt.partition, backups)?
    } else if !path.record.initial_fences.is_empty() || path.record.initial_registration.is_some() {
        return Err("missing_initial_refresh");
    } else if initial.is_empty() {
        Vec::new()
    } else {
        validate_owner(execution_slot, attempt.outcome == "applied", initial)?
    };
    let check_forwarded_registration = waited
        || (forwarded
            && !observed_initial
            && path.record.continuity.as_ref().is_some_and(|watch| {
                watch["registration"]["initial_joint"].is_boolean()
                    && (watch["revocation"]["reason"] == "different_effect"
                        || (has_no_installed_put(&path.record)
                            && reads.iter().all(|read| read.issued.is_none())))
            }));
    let interleaved_forward = if check_forwarded_registration {
        validate_forwarded_registration(
            &path.record,
            &reads,
            attempt,
            fixture_nodes,
            backups,
            observed_initial,
        )?
    } else {
        false
    };
    if !watched_initial && path.record.refreshed != (reads.len() == 2) {
        return Err("read_index_refresh_path_mismatch");
    }
    if !watched_initial
        && path.record.refreshed
        && path.record.direct_route_epoch.is_some_and(|epoch| {
            reads[0]
                .issued
                .is_none_or(|authority| authority.epoch != epoch)
        })
    {
        return Err("read_index_refresh_path_mismatch");
    }
    let read = reads.last();
    let waits_until_deadline = observed_initial
        && !path.record.initial_authority_waits.is_empty()
        && path
            .record
            .events
            .iter()
            .rev()
            .nth(1)
            .is_some_and(|event| event.step() == ("read_index", "deadline_expired"));
    let read_outcome = if waits_until_deadline {
        Some(Outcome::Timeout)
    } else {
        read.map(|read| read.outcome)
    };
    let predecessor_cancellation = rows.history_v1
        && path
            .record
            .events
            .last()
            .is_some_and(|event| event.step() == ("decision", "cancelled"))
        // The server does not wait between this event and its own installation.
        && !path
            .record
            .events
            .iter()
            .any(|event| event.step() == ("prepare", "predecessor_finished"))
        && put_history::predecessor_witness(&path.record, rows).is_ok_and(|witness| {
            witness.is_some_and(|witness| {
                // prepare stays started until the repeat read and coverage finish.
                matches!(
                    (witness.outcome, path.record.predecessor_read.is_some()),
                    ("unknown", false) | ("certified", true)
                )
            })
        });
    let (decision, last) = validate_put_path_with_predecessor(
        &path.record,
        read_outcome,
        observed_initial,
        predecessor_cancellation,
    )?;
    let stamp = path.record.start_term.zip(path.record.start_epoch);
    let proof = read.filter(|read| read.outcome == Outcome::Completed && stamp.is_some());
    if path.record.proof_context.as_deref() != proof.and_then(|read| read.context)
        || stamp
            != proof.and_then(|read| {
                read.issued
                    .map(|authority| (authority.term, authority.epoch))
            })
    {
        return Err("read_index_proof_mismatch");
    }
    if last == ("read_index", "deadline_expired")
        && !observed_initial
        && read_outcome == Some(Outcome::Unavailable)
        && (reads.len() != 1
            || !reads[0]
                .retired
                .zip(reads[0].issued)
                .is_some_and(|(new, old)| new.follows(old)))
    {
        return Err("read_index_put_path_mismatch");
    }
    validate_readiness_probes(&path.record, read, attempt.partition, backups)?;
    let (predecessor, confirmation) =
        validate_predecessor_read(&path.record, read, confirmation, attempt.partition)?;
    let predecessor_expired = path.record.predecessor_read.as_ref().is_some_and(|record| {
        record.deadline_expired
            || (last == ("prepare", "predecessor_failed")
                && predecessor
                    .as_ref()
                    .is_some_and(|read| read.outcome == Outcome::Timeout))
    });
    let (reply_decision, expected_error) = if reply_expired {
        if decision != "success" {
            return Err("forward_reply_mismatch");
        }
        // The owner applied the PUT. Ingress only knows that its deadline elapsed.
        (
            "ambiguous",
            (StableErrorCode::StableErrorUnavailable, "Unavailable"),
        )
    } else {
        (
            decision,
            put_reply_error(last, read_outcome, predecessor_expired),
        )
    };
    if let Some(owner) = unknown_owner {
        owner.check_decision(decision)?;
    } else {
        validate_reply(reply_decision, expected_error, &reply.record, attempt)?;
    }
    if let Some(nodes) = fixture_nodes.filter(|_| forwarded) {
        validate_writer_replica_roles(
            &path.record,
            attempt.writer_slot,
            nodes,
            backups,
            rows.history_v1,
        )?;
    }
    let (continuations, confirmation) = validate_continuations(
        &path.record,
        predecessor.as_ref().or(read),
        confirmation,
        attempt.partition,
        backups,
        observed_initial || (check_forwarded_registration && has_no_installed_put(&path.record)),
    )?;
    let confirmations = validate_confirmation(
        &path.record,
        attempt,
        &reads,
        (predecessor.as_ref(), continuations.last()),
        confirmation,
        fixture_nodes,
        backups,
    )?;
    validate_put_success(
        &path.record,
        predecessor.as_ref().or(read),
        &continuations,
        interleaved_forward,
    )?;
    let redelivered = validate_redelivery_reads(&path.record, &rows.redelivery)?;
    // Keep direct trace diagnostics ahead of the fixture-specific placement check.
    if let Some(nodes) = fixture_nodes.filter(|_| !forwarded) {
        validate_writer_replica_roles(
            &path.record,
            attempt.writer_slot,
            nodes,
            backups,
            rows.history_v1,
        )?;
    }
    let execution_index = continuations
        .last()
        .or(predecessor.as_ref())
        .or(read)
        .filter(|read| read.outcome == Outcome::Completed)
        .and_then(|read| read.index);
    Ok(ServerValidation::Put {
        execution_index,
        contexts: reads
            .into_iter()
            .filter_map(|read| read.context)
            .chain(predecessor.and_then(|read| read.context))
            .chain(continuations.into_iter().filter_map(|read| read.context))
            .chain(confirmations)
            .chain(redelivered)
            .collect(),
    })
}

fn is_redelivery_start(event: &PutEvent) -> bool {
    event.step() == ("redelivery", "started")
}

fn is_continuation_start(event: &PutEvent) -> bool {
    matches!(event.step(), ("continuation", "retain" | "reinstall"))
}

fn validate_read_order(
    path: &PutPath,
    owner: &[OwnerRow],
    redelivery: &[OwnerRow],
) -> Result<(), &'static str> {
    if redelivery.is_empty() && !path.events.iter().any(is_redelivery_start) {
        return Ok(());
    }

    #[derive(PartialEq, Eq)]
    enum Followup {
        Predecessor,
        Redelivery,
        Continuation,
        Confirmation,
    }
    let mut expected = path
        .predecessor_read
        .iter()
        .map(|_| Followup::Predecessor)
        .chain(path.events.iter().filter_map(|event| {
            if is_redelivery_start(event) {
                Some(Followup::Redelivery)
            } else if is_continuation_start(event) {
                Some(Followup::Continuation)
            } else {
                None
            }
        }))
        // An attempt that stops at a backup probe never enters ReadIndex.
        .chain(
            path.confirmations
                .iter()
                .filter(|attempt| attempt.read_index_entered)
                .map(|_| Followup::Confirmation),
        );
    let mut rows: Vec<_> = owner
        .iter()
        .map(|row| (row, false))
        .chain(redelivery.iter().map(|row| (row, true)))
        .collect();
    rows.sort_unstable_by_key(|(row, _)| row.line);
    let invalid = "invalid_server_trace_order";
    let mut active = None;
    let mut followups_started = false;
    let mut previous_line = 0;
    for (row, is_redelivery) in rows {
        if row.line <= previous_line {
            return Err(invalid);
        }
        previous_line = row.line;
        match &row.event {
            Event::Entered {
                redelivery_of,
                continuation_of,
                confirmation_of,
                attempt,
                ..
            } => {
                if active.replace(is_redelivery).is_some() {
                    return Err(invalid);
                }
                let kind = if redelivery_of.is_some() {
                    Some(Followup::Redelivery)
                } else if continuation_of.is_some() {
                    // Attempt 0 waits for the predecessor before the install.
                    Some(if *attempt == Some(0) {
                        Followup::Predecessor
                    } else {
                        Followup::Continuation
                    })
                } else if confirmation_of.is_some() {
                    Some(Followup::Confirmation)
                } else {
                    None
                };
                if let Some(kind) = kind {
                    followups_started = true;
                    if Some(kind) != expected.next() {
                        return Err(invalid);
                    }
                } else if followups_started {
                    return Err(invalid);
                }
            }
            Event::Issued { .. } if active == Some(is_redelivery) => {}
            Event::Finished { .. } if active == Some(is_redelivery) => active = None,
            _ => return Err(invalid),
        }
    }
    if active.is_some() || expected.next().is_some() {
        return Err(invalid);
    }
    Ok(())
}

fn validate_redelivery_reads<'a>(
    path: &PutPath,
    mut rows: &'a [OwnerRow],
) -> Result<Vec<&'a str>, &'static str> {
    let invalid = "invalid_redelivery_read";
    let watch = path.continuity.as_ref().unwrap_or(&Value::Null);
    let records = physical_redeliveries(watch)?;
    let changes = watch_authority_changes(watch)?;
    let mut submitted = records.iter();
    let mut contexts = Vec::new();
    if rows.windows(2).any(|pair| pair[0].line >= pair[1].line) {
        return Err(invalid);
    }
    let mut raft_attempt = 0;
    let mut admitted = 0;
    for pair in path.events.windows(2) {
        if is_continuation_start(&pair[0]) {
            raft_attempt += 1;
        }
        if matches!(pair[0].step(), ("proposal", "admitted" | "runtime_unknown")) {
            admitted += 1;
        }
        if !is_redelivery_start(&pair[0]) {
            continue;
        }
        raft_attempt += 1;
        let result = pair[1].step();
        let sent = matches!(result, ("redelivery", "submitted" | "possibly_submitted"));
        let [entered, next, ..] = rows else {
            return Err(invalid);
        };
        let Event::Entered {
            redelivery_of: Some(original),
            attempt: Some(attempt),
            refresh_of: None,
            initial_refresh: None,
            confirmation_of: None,
            continuation_of: None,
        } = &entered.event
        else {
            return Err(invalid);
        };
        let count = if matches!(next.event, Event::Issued { .. }) {
            3
        } else {
            2
        };
        let (group, tail) = rows.split_at_checked(count).ok_or(invalid)?;
        let read = validate_attempt(group, sent)?;
        rows = tail;
        let proposals = watch["proposals"].as_array().ok_or(invalid)?;
        // Only the proposal that is current at this event can be sent again.
        let current = usize::checked_sub(admitted, 1).and_then(|index| proposals.get(index));
        let original_matches = current.is_some_and(|proposal| {
            serde_json::from_value::<[u8; 16]>(proposal["proof_context"].clone())
                .is_ok_and(|bytes| format!("{:032x}", u128::from_be_bytes(bytes)) == *original)
        });
        let completed = read.outcome == Outcome::Completed;
        // Every later cut of this PUT bounds the configuration of this read.
        let later_configuration = |generation: u64| {
            let position = admitted.saturating_sub(1);
            changes
                .iter()
                .skip(generation as usize)
                .map(|change| change.cut.configuration_index)
                .chain(
                    [
                        &watch["invalidations"][position]["transition"]["cut"],
                        &proposals.get(admitted).unwrap_or(&Value::Null)["cut"],
                        &watch["effects"][0]["cut"],
                    ]
                    .into_iter()
                    .filter_map(|cut| cut["configuration_index"].as_u64()),
                )
                .min()
        };
        let interrupted = matches!(read.outcome, Outcome::Completed | Outcome::Cancelled);
        let outcome_matches = match result {
            // The interrupt can win during the read or while storage is awaited.
            ("redelivery", "cut_changed") => interrupted,
            // Cancelling the whole PUT leaves no redelivery result behind.
            ("decision", "cancelled") | ("deadline", "expired") => interrupted,
            // A returned error is never a dropped read.
            ("redelivery", "read_index_refused") => !interrupted,
            (
                "redelivery",
                "submitted"
                | "possibly_submitted"
                | "temporarily_unavailable"
                | "admission_refused"
                | "storage_unavailable"
                | "image_unverified",
            ) => completed,
            _ => false,
        };
        if !original_matches
            || !outcome_matches
            || *attempt != raft_attempt
            || read.issued.is_some_and(|cut| {
                Some((cut.term, cut.epoch)) != pair[0].authority()
                    || read
                        .installed_put
                        .is_none_or(|[id, attempt_number, generation]| {
                            watch["registration"]["watch"] != id
                                || attempt_number != *attempt
                                || (completed && read.put_generation != Some(generation))
                                || read.put_generation.is_some_and(|finished| {
                                    finished < generation || finished > changes.len() as u64
                                })
                                || later_configuration(generation)
                                    .is_some_and(|later| cut.configuration_index > later)
                                || !generation
                                    .checked_sub(1)
                                    .and_then(|index| changes.get(index as usize))
                                    .is_some_and(|change| {
                                        change.phase == "proposed"
                                            && change.generation == generation
                                            && change.cut.node == cut.node
                                            && change.cut.term == cut.term
                                            && change.cut.leader != 0
                                            && Some(change.cut.leader) == cut.leader
                                            && change.cut.configuration_index
                                                <= cut.configuration_index
                                    })
                        })
            })
        {
            return Err(invalid);
        }
        contexts.extend(read.context);
        if sent {
            let record = submitted.next().ok_or(invalid)?;
            let cut = record.cut;
            let authority = read.issued.ok_or(invalid)?;
            if format!("{:032x}", u128::from_be_bytes(record.original_context)) != *original
                || read.context
                    != Some(format!("{:032x}", u128::from_be_bytes(record.proof_context)).as_str())
                || read.installed_put != Some([record.watch, record.attempt, record.generation])
                || read.put_generation != Some(record.generation)
                || read.index != Some(record.proof_index)
                || (
                    cut.node,
                    cut.term,
                    Some(cut.leader),
                    cut.epoch,
                    cut.configuration_index,
                ) != (
                    authority.node,
                    authority.term,
                    authority.leader,
                    authority.epoch,
                    authority.configuration_index,
                )
            {
                return Err(invalid);
            }
        }
    }
    if !rows.is_empty() || submitted.next().is_some() {
        return Err(invalid);
    }
    Ok(contexts)
}

fn validate_proposed_value_digest(
    path: &PutPath,
    expected: Option<&str>,
) -> Result<(), &'static str> {
    let images = path
        .continuity
        .as_ref()
        .and_then(|watch| watch["proposed_images"].as_array());
    for image in images.into_iter().flatten() {
        let digest = serde_json::from_value::<[u8; 32]>(image["value_sha256"].clone())
            .map_err(|_| "invalid_proposed_value_digest")?;
        if expected != Some(super::super::hex_digest(&digest).as_str()) {
            return Err("invalid_proposed_value_digest");
        }
    }
    Ok(())
}

pub(super) fn sdk_record(row: &RequestStages) -> Value {
    json!({
        "generation":row.generation, "correlation":row.correlation,
        "invoke_submit_ns":row.invoke_submit_ns, "grpc_send_poll_ns":row.grpc_send_poll_ns,
        "grpc_decoded_response_ns":row.grpc_decoded_response_ns, "invoke_done_ns":row.invoke_done_ns,
    })
}

#[cfg(target_os = "linux")]
pub(super) fn capture_extras(sdk: &Capture, attempts: [usize; 2]) -> Value {
    let extras: Vec<_> = sdk
        .rows
        .iter()
        .enumerate()
        .filter(|(index, row)| {
            let writer = index / MAX_ATTEMPTS as usize;
            let seq = index % MAX_ATTEMPTS as usize;
            (seq >= attempts[writer] || row.invoke_submit_ns.is_none())
                && (row.generation != 0
                    || row.correlation != 0
                    || row.invoke_submit_ns.is_some()
                    || row.grpc_send_poll_ns.is_some()
                    || row.grpc_decoded_response_ns.is_some()
                    || row.invoke_done_ns.is_some())
        })
        .map(|(index, row)| json!({"capture_slot":index,"sdk":sdk_record(row)}))
        .collect();
    json!({"repeated_stages":sdk.repeated_stages,"extras":extras})
}

fn reconcile<'a>(
    sdk: Capture,
    attempts: impl IntoIterator<Item = WriterAttempt<'a>>,
    mut owner: OwnerRecords,
    mut errors: Vec<Value>,
    fixture_nodes: Option<[u64; 3]>,
    backups: usize,
    forward_writers: bool,
) -> Value {
    let member_nodes = validate_member_nodes(&owner, fixture_nodes.as_ref());
    let mut calls = Vec::new();
    let mut sdk_ids = BTreeSet::new();
    let mut slots = BTreeSet::new();
    let mut contexts = BTreeSet::new();
    let mut forwarded_puts = 0;
    let mut forward_counts = forward::Counts::default();
    let mut route_refusals = BTreeMap::<RouteRefusal, usize>::new();
    let mut all_applied = true;
    if sdk.repeated_stages != 0 {
        errors.push(json!({"error":"repeated_sdk_stage", "count":sdk.repeated_stages}));
    }
    for attempt in attempts {
        let WriterAttempt {
            writer_slot,
            seq,
            outcome,
            ..
        } = attempt;
        all_applied &= outcome == "applied";
        let slot = sdk_slot(writer_slot, seq);
        let row = sdk.rows.get(slot);
        let checked = row
            .ok_or("missing_sdk_slot")
            .and_then(|row| sdk_request(row, writer_slot).map(|id| (row, id)));
        let (id, rows, error) = match checked {
            Ok((row, id)) if slots.insert(slot) && sdk_ids.insert(id) => {
                let rows = owner.remove(&id).unwrap_or_default();
                let sdk_error = sdk_completion(row, attempt).err();
                if let Some(error) = sdk_error {
                    errors.push(json!({"error":error, "writer_slot":writer_slot, "seq":seq}));
                }
                let checked = validate_traced_attempt(
                    attempt,
                    &rows,
                    fixture_nodes.as_ref(),
                    backups,
                    forward_writers,
                );
                let error = match checked {
                    Ok(ServerValidation::Put {
                        contexts: read_contexts,
                        ..
                    }) => {
                        forwarded_puts += usize::from(rows.forwarded.is_some());
                        let mut repeated = false;
                        for context in read_contexts {
                            repeated |= !contexts.insert(context.to_owned());
                        }
                        repeated.then_some("repeated_raft_context")
                    }
                    Ok(ServerValidation::RouteRefused(reason)) => {
                        if sdk_error.is_none() {
                            *route_refusals.entry(reason).or_default() += 1;
                        }
                        None
                    }
                    Ok(ServerValidation::ForwardUnknown) => None,
                    Err(error) => Some(error),
                };
                (Some(id), rows, error)
            }
            Ok((_, id)) => (
                Some(id),
                InvocationRows::default(),
                Some("repeated_sdk_request"),
            ),
            Err(error) => (None, InvocationRows::default(), Some(error)),
        };
        if let Some(error) = error {
            errors.push(json!({"error":error, "writer_slot":writer_slot, "seq":seq}));
        }
        let mut call = json!({
            "writer_slot":writer_slot, "seq":seq,
            "generation":id.map(|id| id.0), "correlation":id.map(|id| id.1),
            "sdk_outcome":outcome,
            "sdk_error_code":attempt.error_code, "sdk_retry_advice":attempt.retry_advice,
            "sdk_peer_rejected":attempt.peer_rejected,
            "sdk":row.map(sdk_record),
            "owner":rows.owner, "redelivery":rows.redelivery, "put_path":rows.put_path, "reply":rows.reply,
        });
        if let Some(hop) = rows.forwarded {
            hop.count(&mut forward_counts);
            call["forwarded"] = json!(hop);
        }
        if let Some(hop) = rows.first_forward {
            hop.count(&mut forward_counts);
            call["first_forward"] = json!(hop);
        }
        calls.push(call);
    }
    for (slot, row) in sdk.rows.iter().enumerate() {
        if row.invoke_submit_ns.is_some() && !slots.contains(&slot) {
            errors.push(
                json!({"error":"unmatched_sdk_submit", "capture_slot":slot, "sdk":sdk_record(row)}),
            );
        }
    }
    for ((generation, correlation), rows) in owner {
        errors.push(json!({
            "error":"unmatched_owner_trace", "generation":generation, "correlation":correlation,
            "owner":rows.owner, "redelivery":rows.redelivery, "put_path":rows.put_path, "reply":rows.reply,
        }));
    }
    errors.extend(member_nodes.err());
    if forward_writers && calls.is_empty() {
        errors.push(json!({"error":"no_forwarded_puts"}));
    }
    let complete = errors.is_empty();
    let run_passed = complete && (!forward_writers || (all_applied && forwarded_puts > 0));
    json!({"complete":complete, "run_passed":run_passed,
        "calls":calls, "errors":errors, "member_raft_nodes":fixture_nodes,
        "sdk_attempts":calls.len(), "forwarded_puts":forwarded_puts, "route_refusals":route_refusals,
        "owner_calls":forward_counts.owner_calls,
        "not_started_refusals":forward_counts.not_started,
        "refresh_attempts":forward_counts.refreshed + forward_counts.stopped,
        "remote_resends":forward_counts.resends, "local_after_refresh":forward_counts.local,
        "refresh_stops":forward_counts.stopped})
}

/// The clean fixture keeps one backup of each partition.
const CLEAN_BACKUPS: usize = 1;

pub(super) struct Assessment {
    pub(super) history: Value,
    pub(super) trace: Value,
    pub(super) verdict: Value,
}

fn successful_put_bounds(
    receipt: &history::SuccessfulPut,
    rows: &OwnerRecords,
    nodes: Option<&[u64; 3]>,
    backups: usize,
    forward: bool,
) -> Result<PutBounds, Value> {
    let (generation, correlation) = receipt.id;
    let missing = || json!({"error":"history_missing_put_bounds", "generation":generation, "correlation":correlation});
    let invocation = rows.get(&receipt.id).ok_or_else(missing)?;
    let invalid = |detail| {
        json!({"error":"history_invalid_successful_put", "detail":detail,
        "generation":generation, "correlation":correlation, "writer_slot":receipt.slot, "seq":receipt.seq})
    };
    let attempt = WriterAttempt {
        writer_slot: receipt.slot,
        partition: receipt.partition,
        seq: receipt.seq,
        outcome: "applied",
        error_code: None,
        retry_advice: None,
        peer_rejected: false,
        value_sha256: Some(&receipt.value_sha256),
    };
    // The writer receipt already records the SDK outcome. Recheck the server's
    // full per-call trace, including the executing ReadIndex and its reply.
    let checked =
        validate_traced_attempt(attempt, invocation, nodes, backups, forward).map_err(invalid)?;
    let ServerValidation::Put {
        execution_index: Some(proof),
        ..
    } = checked
    else {
        return Err(missing());
    };
    let [path] = invocation.put_path.as_slice() else {
        return Err(missing());
    };
    decision_bounds(path, proof).ok_or_else(missing)
}

fn decision_bounds(path: &ServerRow<PutPath>, proof: u64) -> Option<PutBounds> {
    let put = &path.record;
    let confirmation = put
        .confirmations
        .last()
        .filter(|attempt| attempt.outcome == ConfirmationOutcome::Confirmed)
        .and_then(|attempt| attempt.decision.as_ref());
    let cut = put
        .certificate_cut
        .as_ref()
        .map(|cut| (cut.prefix, cut.applied))
        .or_else(|| confirmation.map(|decision| (decision.prefix, decision.applied)))?;
    // A continuation can prepare after the validated proof was delivered.
    // Preserve that additional bound on its proposal.
    let proof = put
        .continuations
        .last()
        .and_then(|continuation| continuation.prepared.as_ref())
        .map_or(proof, |prepared| proof.max(prepared.applied));
    // Both cuts constrain the effect when both were recorded for the successful PUT.
    let decision = confirmation.map_or(cut.1, |decision| cut.1.min(decision.applied));
    Some(PutBounds {
        prefix: cut.0,
        member_slot: path.member_slot,
        line: path.line,
        proof,
        decision,
    })
}

fn check_full_history(
    registration: &history::Registration,
    nodes: [u64; 3],
    records: &ReadRecords,
    successes: &[history::SuccessfulPut],
    stores: &[super::epoch_store::StoreReport],
) -> Result<Value, Value> {
    if let Some(error) = &records.epoch_log_error {
        return Err(error.clone());
    }
    let successful_puts = successes
        .iter()
        .map(|receipt| {
            successful_put_bounds(
                receipt,
                &records.calls,
                Some(&nodes),
                CLEAN_BACKUPS,
                registration.forward,
            )
        })
        .collect::<Result<Vec<_>, _>>()?;
    history::validate(
        registration.profile,
        HistoryInput {
            run: &registration.run,
            nodes,
            partitions: &registration.partitions,
            successful_puts: &successful_puts,
        },
        &records.epochs,
        &records.effects,
        stores,
    )
}

pub(super) fn replay_full_history(
    root: &Path,
    stores: &[super::epoch_store::StoreReport],
) -> io::Result<Result<Value, Value>> {
    let registration = history::Registration::read(root)?;
    let process_root = root.join("processes");
    let seeds: Vec<_> = registration
        .partitions
        .iter()
        .map(|partition| partition.seed)
        .collect();
    let refreshed_slots = BTreeMap::new();
    let refreshed = registration.forward.then_some(&refreshed_slots);
    let (nodes, records) = if registration.profile == history::HistoryProfile::V2 {
        read_bundle_records(root, &registration, &seeds)?
    } else {
        let nodes = fixture_member_nodes(&process_root, &registration.members)?;
        let records = read_owner_records(
            &process_root,
            &seeds,
            Some(&nodes),
            Some(&registration.run),
            refreshed,
            Some(registration.profile),
        )?;
        (nodes, records)
    };
    let successes = registration.successful_puts(root)?;
    if let Some(error) = records.errors.first() {
        return Ok(Err(error.clone()));
    }
    Ok(
        check_full_history(&registration, nodes, &records, &successes, stores).and_then(|report| {
            put_history::validate(
                root,
                &registration,
                nodes,
                &records.calls,
                &records.epochs,
                report,
            )
        }),
    )
}

fn read_bundle_records(
    root: &Path,
    registration: &history::Registration,
    seeds: &[confirmation::Prefix],
) -> io::Result<([u64; 3], ReadRecords)> {
    let (nodes, members) = bundle::read_logs(root)?;
    Ok((
        nodes,
        decode_bundle_records(nodes, members, registration, seeds)?,
    ))
}

fn decode_bundle_records(
    nodes: [u64; 3],
    mut members: bundle::MemberLines,
    registration: &history::Registration,
    seeds: &[confirmation::Prefix],
) -> io::Result<ReadRecords> {
    let refreshed_slots = BTreeMap::new();
    read_records(
        |slot| {
            Ok(Box::new(
                std::mem::take(&mut members[usize::from(slot)])
                    .into_iter()
                    .map(Ok),
            ))
        },
        seeds,
        Some(&nodes),
        Some(&registration.run),
        registration.forward.then_some(&refreshed_slots),
        Some(registration.profile),
    )
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SavedSdk {
    generation: u64,
    correlation: u64,
    #[serde(deserialize_with = "required_nullable")]
    invoke_submit_ns: Option<u64>,
    #[serde(deserialize_with = "required_nullable")]
    grpc_send_poll_ns: Option<u64>,
    #[serde(deserialize_with = "required_nullable")]
    grpc_decoded_response_ns: Option<u64>,
    #[serde(deserialize_with = "required_nullable")]
    invoke_done_ns: Option<u64>,
}

impl From<SavedSdk> for RequestStages {
    fn from(row: SavedSdk) -> Self {
        Self {
            generation: row.generation,
            correlation: row.correlation,
            invoke_submit_ns: row.invoke_submit_ns,
            grpc_send_poll_ns: row.grpc_send_poll_ns,
            grpc_decoded_response_ns: row.grpc_decoded_response_ns,
            invoke_done_ns: row.invoke_done_ns,
        }
    }
}

#[derive(Deserialize)]
struct WriterSdk {
    #[serde(deserialize_with = "required_nullable")]
    sdk: Option<SavedSdk>,
}

struct WriterEvidence {
    sdk: Capture,
    rows: [Vec<Value>; 2],
    progress: bool,
    all_applied: bool,
}

fn writer_attempt(row: &Value) -> WriterAttempt<'_> {
    WriterAttempt {
        writer_slot: row["writer_slot"].as_u64().unwrap() as u8,
        partition: row["partition"].as_u64().unwrap() as u32,
        seq: row["seq"].as_u64().unwrap(),
        outcome: row["outcome"].as_str().unwrap(),
        error_code: row["error_code"].as_str(),
        retry_advice: row["retry_advice"].as_str(),
        peer_rejected: row["sdk_peer_rejected"] == true,
        value_sha256: row["value_sha256"].as_str(),
    }
}

fn writer_evidence(
    root: &Path,
    registration: &history::Registration,
    timeline: &Timeline,
) -> io::Result<WriterEvidence> {
    use super::writer::{PostIntervals, StopReason, WriterProgress};

    let capture = timeline.one("sdk_capture")?;
    if capture["repeated_stages"] != 0 {
        return Err(invalid("repeated_sdk_stage"));
    }
    if capture["extras"] != json!([]) {
        return Err(invalid("unmatched_sdk_event"));
    }
    let admin = timeline.one("admin_response")?;
    let post_us = admin["since_post_us"]
        .as_u64()
        .ok_or_else(|| invalid("invalid_admin_response_time"))?;
    let intervals = PostIntervals::new(u128::from(post_us));
    if admin["post_intervals_us"] != json!(intervals) {
        return Err(invalid("post_intervals_mismatch"));
    }
    let active = registration.writer_attempts.iter().flatten().count();
    let mut result = WriterEvidence {
        sdk: Capture {
            rows: vec![RequestStages::default(); active * MAX_ATTEMPTS as usize],
            repeated_stages: 0,
        },
        rows: std::array::from_fn(|_| Vec::new()),
        progress: true,
        all_applied: true,
    };
    let completions = timeline.rows("writer_complete");
    let checks = timeline.rows("writer_attempt_checks");
    let connects = timeline.rows("writer_connect");
    if completions.len() != active || checks.len() != active || connects.len() != active {
        return Err(invalid("unexpected_writer_timeline_rows"));
    }
    let mut first_failed = None;
    for (number, count) in registration.writer_attempts.iter().enumerate() {
        let Some(count) = count else { continue };
        if *count > MAX_ATTEMPTS {
            return Err(invalid("writer_attempt_limit"));
        }
        let slot = (number + 1) as u8;
        let partition = registration.partitions[2 + number].seed.partition;
        let ingress_slot = writer_ingress(slot, registration.forward);
        let port = super::PORTS[9 + usize::from(ingress_slot)];
        let connect = &connects[number];
        if connect["writer_slot"] != slot
            || connect["ingress_slot"] != ingress_slot
            || connect["ingress_port"] != port
        {
            return Err(invalid("writer_ingress_mismatch"));
        }
        let mut previous_finished = 0;
        let mut correlations = BTreeSet::new();
        let mut acknowledged = 0;
        let rows = &mut result.rows[number];
        let file = File::open(root.join(format!("writer-{slot}.jsonl")))?;
        for (index, line) in BufReader::new(file).lines().enumerate() {
            let line = line?;
            let row: Value = serde_json::from_str(&line)?;
            let seq = index as u64 + 1;
            let bad = || invalid("invalid_writer_attempt");
            let started = row["started_us"].as_u64().ok_or_else(bad)?;
            let finished = row["finished_us"].as_u64().ok_or_else(bad)?;
            let in_post = row["finished_in_post"].as_bool().ok_or_else(bad)?;
            let outcome = row["outcome"].as_str().ok_or_else(bad)?;
            let endpoint: std::net::SocketAddr =
                Deserialize::deserialize(&row["ingress"]).map_err(|_| bad())?;
            if row["seq"] != seq
                || seq > *count
                || row["writer_slot"] != slot
                || row["partition"] != partition
                || row["value_sha256"]
                    != super::sha256_hex(format!("m3-writer-{slot}-{seq}").as_bytes())
                || row["connection_generation"] != writer_generation(slot)
                || endpoint.port() != port
                || endpoint.ip() != std::net::Ipv4Addr::LOCALHOST
                || started < previous_finished
                || started > finished
                || started > post_us
                || (if in_post {
                    finished > post_us
                } else {
                    finished < post_us || seq != *count
                })
                || row["sdk_peer_rejected"].as_bool().is_none()
                || !matches!(
                    outcome,
                    "applied" | "rejected" | "local_timeout" | "sdk_error"
                )
                || ["error_code", "retry_advice", "error"].iter().any(|field| {
                    !row.get(field)
                        .is_some_and(|value| value.is_null() || value.is_string())
                })
                || ["error_code", "retry_advice"].iter().any(|field| {
                    if outcome == "sdk_error" {
                        row[field].as_str().is_none_or(str::is_empty)
                    } else {
                        !row[field].is_null()
                    }
                })
                || (outcome != "sdk_error" && row["sdk_peer_rejected"] == true)
                || (matches!(outcome, "local_timeout" | "sdk_error") != row["error"].is_string())
            {
                return Err(bad());
            }
            previous_finished = finished;
            let WriterSdk { sdk } =
                serde_json::from_str(&line).map_err(|_| invalid("invalid_sdk_record"))?;
            if let Some(sdk) = sdk {
                let sdk: RequestStages = sdk.into();
                let (_, correlation) = sdk_request(&sdk, slot).map_err(invalid)?;
                let submit = sdk.invoke_submit_ns.unwrap() / 1_000;
                if row["correlation"] != correlation
                    || !correlations.insert(correlation)
                    || row["sdk_response_decoded"] != sdk.grpc_decoded_response_ns.is_some()
                    || submit < started
                    || submit > finished
                    || sdk
                        .invoke_done_ns
                        .is_some_and(|time| time / 1_000 > finished)
                {
                    return Err(invalid("sdk_receipt_mismatch"));
                }
                result.sdk.rows[sdk_slot(slot, seq)] = sdk;
            } else if row.get("correlation") != Some(&Value::Null)
                || row.get("sdk_response_decoded").is_some()
            {
                return Err(invalid("sdk_receipt_mismatch"));
            }
            if outcome == "applied" {
                acknowledged += 1;
            } else if first_failed.is_none_or(|(time, _, _)| finished < time) {
                first_failed = Some((finished, slot, seq));
            }
            rows.push(row);
        }
        if rows.len() as u64 != *count {
            return Err(invalid("writer_attempt_count_mismatch"));
        }
        result.all_applied &= acknowledged == *count;
        let completion = &completions[number];
        let stop: StopReason = Deserialize::deserialize(&completion["stop_reason"])?;
        let hit_admin = stop == StopReason::AdminTimeout;
        let hit_attempt_limit = stop == StopReason::AttemptLimit;
        let completed_in_post = rows
            .last()
            .is_none_or(|row| row["finished_in_post"] == true);
        let normal_stop = if completed_in_post {
            StopReason::PostDone
        } else {
            StopReason::InFlightAtPostDone
        };
        let observed_admin_timeout = admin["timed_out"] == true
            || post_us >= super::writer::ADMIN_TIMEOUT.as_micros() as u64
            || previous_finished >= super::writer::ADMIN_TIMEOUT.as_micros() as u64;
        if stop != normal_stop
            && !(hit_attempt_limit && *count == MAX_ATTEMPTS && completed_in_post)
            && !(hit_admin && observed_admin_timeout)
            || stop == normal_stop && admin["timed_out"] == true
            || stop == StopReason::PostDone && *count == MAX_ATTEMPTS
        {
            return Err(invalid("writer_stop_reason_mismatch"));
        }
        let progress = WriterProgress::from_attempts(rows, stop, intervals)
            .ok_or_else(|| invalid("invalid_writer_progress"))?;
        if *completion
            != json!({
                "writer_slot":slot,"partition":partition,"attempts":count,"acknowledged":acknowledged,
                "applied_in_post":progress.acknowledged.iter().sum::<u64>(),
                "hit_attempt_limit":hit_attempt_limit,"stop_reason":stop,"progress":progress
            })
            || checks[number]
                != json!({"writer_slot":slot,"valid":true,"hit_admin_timeout":hit_admin})
        {
            return Err(invalid("writer_completion_mismatch"));
        }
        result.progress &= progress.passed();
    }
    match (first_failed, timeline.rows("writer_failed")) {
        (None, []) => {}
        (Some((time, _, _)), [failure]) if result.rows.iter().flatten().any(|row|
            row["finished_us"] == time && row["outcome"] != "applied"
            && failure == &json!({"writer_slot":row["writer_slot"], "seq":row["seq"], "since_post_us":time})
        ) => {}
        _ => return Err(invalid("writer_failure_mismatch")),
    }
    Ok(result)
}

pub(super) fn evaluate(
    root: &Path,
    registration: &history::Registration,
    stores: &[super::epoch_store::StoreReport],
) -> io::Result<Assessment> {
    use super::clean_audit::read_evidence;
    use std::time::Instant;

    let started = Instant::now();
    let timeline = Timeline::read(root)?;
    let (nodes, members) = bundle::read_logs(root)?;
    if nodes
        != registration
            .members
            .each_ref()
            .map(|name| hydracache::fnv1a64_bytes(name.as_bytes()).max(1))
    {
        return Err(invalid("invalid_bundle_raft_nodes"));
    }
    let mut checks = bundle::drain_checks(root, &timeline, &members, registration)?;
    let writers = writer_evidence(root, registration, &timeline)?;
    checks["writers_overlapped"] = json!(writers.progress);
    checks["writers_ok"] = json!(writers.all_applied);
    let seeds: Vec<_> = registration
        .partitions
        .iter()
        .map(|partition| partition.seed)
        .collect();
    let records = decode_bundle_records(nodes, members, registration, &seeds)?;
    let parse_us = started.elapsed().as_micros();

    let started = Instant::now();
    let cancelled = records
        .calls
        .values()
        .filter(|call| call.reply.iter().any(|reply| reply.record.cancelled))
        .count();
    let physical_redeliveries: usize = records
        .calls
        .values()
        .flat_map(|call| &call.put_path)
        .filter_map(|path| {
            path.record
                .continuity
                .as_ref()?
                .get("redeliveries")?
                .as_array()
        })
        .map(Vec::len)
        .sum();
    let successes = registration.successful_puts(root)?;
    let proof = if let Some(error) = records.errors.first() {
        Err(error.clone())
    } else {
        check_full_history(registration, nodes, &records, &successes, stores)
    };
    let raft_check_us = started.elapsed().as_micros();
    let started = Instant::now();
    let proof = proof.and_then(|report| {
        put_history::validate(
            root,
            registration,
            nodes,
            &records.calls,
            &records.epochs,
            report,
        )
    });
    let mut trace = reconcile(
        writers.sdk,
        writers.rows.iter().flatten().map(writer_attempt),
        records.calls,
        records.errors,
        Some(nodes),
        CLEAN_BACKUPS,
        registration.forward,
    );
    let calls_us = parse_us + started.elapsed().as_micros();
    let mut reasons = match timeline.rows("stopped_store_errors") {
        [] => Vec::new(),
        [errors] if stores.len() < 3 => errors
            .as_array()
            .filter(|errors| !errors.is_empty())
            .cloned()
            .ok_or_else(|| invalid("invalid_stopped_store_errors"))?,
        _ => return Err(invalid("unexpected_stopped_store_errors")),
    };
    reasons.extend(proof.as_ref().err().cloned());
    let history = proof.unwrap_or(Value::Null);
    let history_valid = !history.is_null();
    let (trace_complete, run_passed) = trace_results(&trace, history_valid);
    for error in trace["errors"].as_array().unwrap() {
        let mut reference = json!({"file":"m3-read-index.json","error":error["error"]});
        for field in ["writer_slot", "seq", "member_slot", "line"] {
            if let Some(value) = error.get(field) {
                reference[field] = value.clone();
            }
        }
        reasons.push(reference);
    }
    trace["complete"] = json!(trace_complete);
    trace["run_passed"] = json!(run_passed);
    trace["history_profile"] = json!(registration.profile);
    trace["raft_history"] = json!({"file":bundle::HISTORY});
    trace["forward_profile"] = json!(if registration.forward {
        "plan027-b33c"
    } else {
        "direct"
    });
    compact_trace(&mut trace);

    let (values, puts) = read_evidence::writer_values(root, registration, &history)?;
    let audit = read_evidence::verify(root, registration, &history, &values, &timeline)?;
    let copies_valid = audit.copies && audit.gets;
    let drain_valid = [
        "http_ok",
        "within_deadline",
        "drain_body_ok",
        "stages_ok",
        "observers_ok",
    ]
    .into_iter()
    .all(|name| checks[name] == true);
    let results = json!({
        "history_valid":history_valid, "copies_valid":copies_valid, "trace_complete":trace_complete,
        "writers_progress":writers.progress, "zero_unknown":puts.unknown == 0,
        "all_writes_applied":puts.lossless(), "drain_valid":drain_valid
    });
    let passed = results
        .as_object()
        .unwrap()
        .values()
        .all(|value| *value == true)
        && writers.all_applied;
    reasons.extend(audit.reasons);
    for group in [&checks, &results] {
        reasons.extend(
            group
                .as_object()
                .unwrap()
                .iter()
                .filter(|(_, value)| **value != true)
                .map(|(name, _)| json!({"error":name})),
        );
    }
    let verdict = json!({
        "history_profile":registration.profile,"passed":passed,"results":results,
        "lossless_responses":puts.lossless(),"checks":checks,"reasons":reasons,
        "counts":{"puts":puts,"get_attempts":audit.attempts,"role_changes":audit.role_changes,
            "effective_entries":history["effective_entries"],"duplicate_entries":history["duplicate_entries"],
            "ineffective_entries":history["ineffective_entries"],"cancelled":cancelled,
            "physical_redeliveries":physical_redeliveries},
        "cost":{"post_us":timeline.one("admin_response")?["since_post_us"],"calls_us":calls_us,"raft_check_us":raft_check_us}
    });
    Ok(Assessment {
        history,
        trace,
        verdict,
    })
}

/// A refused or unknown PUT can have a complete trace. It fails other results.
fn trace_results(trace: &Value, history_valid: bool) -> (bool, bool) {
    (
        trace["complete"] == true && history_valid,
        trace["run_passed"] == true && history_valid,
    )
}

pub(super) fn verify_call_report(expected: &Value, saved: &Value) -> io::Result<()> {
    let rows = saved["calls"]
        .as_array()
        .ok_or_else(|| invalid("invalid_call_rows"))?;
    let calls = expected["calls"].as_array().unwrap();
    if rows.len() != calls.len() {
        return Err(invalid("call_count_mismatch"));
    }
    for (row, call) in rows.iter().zip(calls) {
        for field in ["writer_slot", "seq", "generation", "correlation"] {
            if row[field] != call[field] {
                return Err(invalid("call_identity_mismatch"));
            }
        }
        for field in [
            "sdk",
            "owner",
            "redelivery",
            "put_path",
            "reply",
            "forwarded",
            "first_forward",
        ] {
            if row.get(field) != call.get(field) {
                return Err(invalid(&format!("call_source_mismatch: {field}")));
            }
        }
    }
    if expected != saved {
        return Err(invalid("call_report_mismatch"));
    }
    Ok(())
}

fn compact_trace(report: &mut Value) {
    fn references(rows: &mut Value) {
        for row in rows.as_array_mut().into_iter().flatten() {
            *row = json!({"file":super::bundle::RAFT,"member_slot":row["member_slot"],"line":row["line"]});
        }
    }
    for field in ["calls", "errors"] {
        for call in report[field].as_array_mut().into_iter().flatten() {
            if field == "calls" && !call["sdk"].is_null() {
                call["sdk"] = json!({"file":format!("writer-{}.jsonl",call["writer_slot"]), "line":call["seq"]});
            }
            for name in ["owner", "redelivery", "put_path", "reply"] {
                if let Some(rows) = call.get_mut(name) {
                    references(rows);
                }
            }
            for name in ["forwarded", "first_forward"] {
                if let Some(hop) = call.get_mut(name) {
                    references(&mut hop["events"]);
                }
            }
        }
    }
}

#[cfg(test)]
fn trace_report<'a>(
    sdk: Capture,
    attempts: impl IntoIterator<Item = WriterAttempt<'a>>,
    mut records: ReadRecords,
    nodes: [u64; 3],
    registration: &history::Registration,
    history: Result<Value, Value>,
) -> Value {
    let history = match history {
        Ok(report) => report,
        Err(error) => {
            records.errors.push(error);
            Value::Null
        }
    };
    let mut report = reconcile(
        sdk,
        attempts,
        records.calls,
        records.errors,
        Some(nodes),
        CLEAN_BACKUPS,
        registration.forward,
    );
    report["history_profile"] = json!(registration.profile);
    report["raft_history"] = history;
    report["forward_profile"] = json!(if registration.forward {
        "plan027-b33c"
    } else {
        "direct"
    });
    report
}

#[cfg(any(test, target_os = "linux"))]
pub(super) fn write_trace_report(root: &Path, report: &Value) -> io::Result<()> {
    std::fs::write(root.join("m3-read-index.json"), report.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use sha2::Digest;

    fn cluster_redelivery_errors_for_payloads(
        records: &OwnerRecords,
        epochs: &[Value],
        effects: &[Value],
        seeds: &[confirmation::Prefix],
    ) -> Vec<Value> {
        let without_provenance = |rows: &[Value]| {
            rows.iter()
                .cloned()
                .map(|record| ServerRow {
                    member_slot: 0,
                    line: 0,
                    record,
                })
                .collect::<Vec<_>>()
        };
        cluster_redelivery_errors(
            records,
            &without_provenance(epochs),
            &without_provenance(effects),
            seeds,
        )
    }

    #[test]
    fn plan027_m3_ignores_raft_timing_lines_in_member_logs() {
        let mut records = OwnerRecords::new();
        let id = (75101, 7);
        add_log_row(
            &mut records,
            1,
            1,
            "HYDRACACHE_M3_RAFT_TIMING event=tick node=2 seq=17 mono_ns=500000000 kind=delayed",
        )
        .unwrap();
        add_log_row(
            &mut records,
            1,
            2,
            &format!(
                "{REPLY_PREFIX}{} {} {}",
                id.0,
                id.1,
                json!(reply(ReplyKind::Mutation, Some(0), Some(true))),
            ),
        )
        .unwrap();
        for (line, event) in ["transition", "drive", "summary"].into_iter().enumerate() {
            add_log_row(
                &mut records,
                1,
                line + 3,
                &format!("HYDRACACHE_M3_RAFT_TIMING event={event} node=2 seq=18 mono_ns=501000000"),
            )
            .unwrap();
        }
        assert_eq!(records.len(), 1);
        let record = &records[&id];
        assert_eq!(record.reply.len(), 1);
        assert_eq!(record.reply[0].line, 2);
        assert!(record.put_path.is_empty());
        assert!(record.owner.is_empty());
    }

    fn reconcile<'a>(
        sdk: Capture,
        attempts: impl IntoIterator<Item = WriterAttempt<'a>>,
        owner: OwnerRecords,
        errors: Vec<Value>,
    ) -> Value {
        super::reconcile(sdk, attempts, owner, errors, None, CLEAN_BACKUPS, false)
    }

    const CONTEXT_ONE: &str = "00000000000000000000000000000001";
    const CONTEXT_TWO: &str = "00000000000000000000000000000002";
    const CALLS: [WriterAttempt<'static>; 2] = [attempt(1, "applied"), attempt(2, "applied")];

    const fn attempt(writer_slot: u8, outcome: &'static str) -> WriterAttempt<'static> {
        WriterAttempt {
            writer_slot,
            partition: if writer_slot == 1 { 149 } else { 78 },
            seq: 1,
            outcome,
            error_code: None,
            retry_advice: None,
            peer_rejected: false,
            value_sha256: None,
        }
    }

    fn event(stage: &str, outcome: &str, authority: Option<(u64, u64)>) -> Value {
        json!({
            "stage":stage, "outcome":outcome, "remaining_us":100,
            "term":authority.map(|authority| authority.0),
            "epoch":authority.map(|authority| authority.1),
        })
    }

    fn success_events() -> Vec<Value> {
        [
            ("owner", "entered", None),
            ("read_index", "started", None),
            ("read_index", "completed", Some((3, 5))),
            ("readiness", "started", None),
            ("readiness", "checked", None),
            ("authority", "accepted", Some((3, 5))),
            ("prepare", "started", None),
            ("local_install", "started", None),
            ("local_install", "pending", None),
            ("local_flush", "started", None),
            ("local_flush", "durable", None),
            ("local_authority", "accepted", Some((3, 5))),
            ("backup", "started", None),
            ("backup", "confirmed", None),
            ("proposal", "started", None),
            ("proposal", "admitted", Some((3, 5))),
            ("certificate", "waiting", None),
            ("certificate", "observed", Some((3, 5))),
            ("decision", "success", None),
        ]
        .into_iter()
        .map(|(stage, outcome, authority)| event(stage, outcome, authority))
        .collect()
    }

    fn path(authority: Option<(u64, u64)>, events: Vec<Value>) -> PutPath {
        serde_json::from_value(json!({
            "start_term":authority.map(|authority| authority.0),
            "start_epoch":authority.map(|authority| authority.1),
            "fence_refusal":null,
            "refreshed":false,
            "proof_context":authority.map(|_| CONTEXT_ONE),
            "events":events,
        }))
        .unwrap()
    }

    fn fence_refusal(
        epoch_changed: bool,
        leader_changed: bool,
        precondition: bool,
    ) -> RaftFenceRefusal {
        serde_json::from_value(json!({
            "term_changed":false, "epoch_changed":epoch_changed,
            "leader_changed":leader_changed, "configuration_changed":false,
            "ineligible":false, "behind":false, "precondition":precondition,
        }))
        .unwrap()
    }

    fn reply(kind: ReplyKind, error: Option<i32>, applied: Option<bool>) -> Reply {
        Reply {
            error,
            retry: error.map(|_| RetryDirective::Never as i32),
            applied,
            kind,
            cancelled: kind == ReplyKind::Cancelled,
        }
    }

    fn authority(member: u8, epoch: u64) -> Authority {
        Authority {
            node: member.into(),
            term: 3,
            leader: Some(1),
            epoch,
            configuration_index: 2,
            eligible: true,
        }
    }

    fn owner_rows(member: u8, context: &str) -> Vec<OwnerRow> {
        let issued = authority(member, 5);
        [
            json!({"stage":"entered"}),
            json!({"stage":"issued", "context":context, "authority":issued}),
            json!({
                "stage":"finished", "context":context, "outcome":"completed",
                "caller":"completed", "retirement":"applied_delivered", "index":17,
                "retired_authority":issued,
                "authority_changes":{
                    "leader_lost":false, "leader_changed":false, "term":false,
                    "configuration_index":false, "epoch":false, "eligible":false,
                },
            }),
        ]
        .into_iter()
        .enumerate()
        .map(|(index, payload)| OwnerRow {
            member_slot: member,
            line: index + 1,
            event: parse_record(&format!("{} 7 {payload}", writer_generation(member)))
                .unwrap()
                .1,
        })
        .collect()
    }

    fn capture(repeated_stages: u64) -> Capture {
        let mut rows = vec![RequestStages::default(); sdk_slot(2, 1) + 1];
        for writer_slot in [1, 2] {
            rows[sdk_slot(writer_slot, 1)] = RequestStages {
                generation: writer_generation(writer_slot),
                correlation: 7,
                invoke_submit_ns: Some(5),
                grpc_send_poll_ns: Some(6),
                grpc_decoded_response_ns: Some(8),
                invoke_done_ns: Some(9),
            };
        }
        Capture {
            rows,
            repeated_stages,
        }
    }

    fn two_writers() -> OwnerRecords {
        [(1, CONTEXT_ONE), (2, CONTEXT_TWO)]
            .into_iter()
            .map(|(member_slot, context)| {
                let id = (writer_generation(member_slot), 7);
                let mut records = OwnerRecords::new();
                let mut put = path(Some((3, 5)), success_events());
                put.proof_context = Some(context.to_owned());
                for (line, prefix, payload) in [
                    (4, PUT_PATH_PREFIX, json!(put)),
                    (
                        5,
                        REPLY_PREFIX,
                        json!(reply(ReplyKind::Mutation, Some(0), Some(true))),
                    ),
                ] {
                    add_log_row(
                        &mut records,
                        member_slot,
                        line,
                        &format!("{prefix}{} {} {payload}", id.0, id.1),
                    )
                    .unwrap();
                }
                let mut rows = records.remove(&id).unwrap();
                rows.owner = owner_rows(member_slot, context);
                (id, rows)
            })
            .collect()
    }

    #[test]
    fn review1_audit_failure_preserves_per_call_report() {
        let directory = tempfile::tempdir().unwrap();
        let root = directory.path();
        let seed = |partition| {
            let prefix = json!({"partition":partition, "epoch":5, "version":1,
                "previous":vec![0; 32], "digest":vec![1; 32]});
            json!({"partition":partition, "checkpoint":{"digests":[{"prefix":prefix},{"prefix":prefix}]}})
        };
        let registration = history::HistoryProfile::V1.register(json!({
            "writers":2, "forward_profile":"direct", "members":["member-0","member-1","member-2"]
        }));
        let timeline = [
            json!({"stage":"registration", "data":registration}),
            json!({"stage":"raft_trace_run", "data":{"run":"audit-failure"}}),
            json!({"stage":"clean_fixture", "data":{"copy":seed(10),"ranking":seed(20),"writers":[seed(30),seed(40)]}}),
            json!({"stage":"writer_complete","data":{"writer_slot":1,"attempts":1}}),
            json!({"stage":"writer_complete","data":{"writer_slot":2,"attempts":1}}),
            json!({"stage":"post_drain_failed","data":{"partition":10}}),
        ];
        let timeline = timeline
            .iter()
            .map(Value::to_string)
            .collect::<Vec<_>>()
            .join("\n");
        std::fs::write(root.join("timeline.jsonl"), timeline).unwrap();
        let registration = history::Registration::read(root).unwrap();
        let nodes = [3, 1, 2];
        let records = ReadRecords {
            calls: two_writers(),
            errors: Vec::new(),
            epoch_log_error: None,
            epochs: Vec::new(),
            effects: Vec::new(),
        };
        let history = check_full_history(&registration, nodes, &records, &[], &[]);
        let report = trace_report(capture(0), CALLS, records, nodes, &registration, history);
        write_trace_report(root, &report).unwrap();
        let saved: Value =
            serde_json::from_reader(File::open(root.join("m3-read-index.json")).unwrap()).unwrap();
        assert_eq!(saved["calls"].as_array().unwrap().len(), 2);
        assert_eq!(saved["calls"][0]["owner"].as_array().unwrap().len(), 3);
        assert_eq!(saved["complete"], false);
        assert_eq!(saved["run_passed"], false);
        assert_eq!(
            saved["errors"],
            json!([{"error":"history_missing_final_checkpoint","partition":10}])
        );
    }

    #[test]
    fn history_uses_direct_execution_proof_and_certificate_cut() {
        let mut records = two_writers();
        let id = (writer_generation(1), 7);
        let prefix = confirmation::Prefix {
            partition: 149,
            epoch: 5,
            version: 2,
            previous: [1; 32],
            digest: [2; 32],
        };
        let path = &mut records.get_mut(&id).unwrap().put_path[0].record;
        path.direct_route_epoch = Some(5);
        path.certificate_cut = Some(confirmation::CertificateCut {
            term: 3,
            leader: 1,
            epoch: 5,
            configuration_index: 2,
            applied: 18,
            commit: 18,
            generation: None,
            prefix,
        });
        let bounds = decision_bounds(&records[&id].put_path[0], 17).unwrap();
        assert_eq!(
            (
                bounds.proof,
                bounds.decision,
                bounds.member_slot,
                bounds.line
            ),
            (17, 18, 1, 4)
        );
        assert_eq!(bounds.prefix, prefix);
    }

    #[test]
    fn review1_replay_requires_continuation_finished() {
        review1_replay_checks_proof("CatchupReinstallTwo", true);
    }

    #[test]
    fn review1_replay_requires_predecessor_proof() {
        review1_replay_checks_proof("PredecessorApplyRetried", false);
    }

    fn review1_replay_checks_proof(case: &str, remove_finished: bool) {
        let captured = catchup_server_row(case);
        let mut path = captured_path(&captured).unwrap();
        let watch = path.continuity.as_ref().unwrap();
        let proposal = &watch["proposal"];
        let index = watch["effect_index"].as_u64().unwrap();
        path.certificate_cut = Some(serde_json::from_value(json!({
                "term":proposal["cut"]["term"], "leader":proposal["cut"]["leader"],
                "epoch":proposal["cut"]["epoch"], "configuration_index":proposal["cut"]["configuration_index"],
                "applied":index, "commit":index, "generation":0, "prefix":proposal["prefix"]
            })).unwrap());
        let backups = path.replication.as_ref().unwrap().roles.backups.len();
        let owner = captured_owner_rows(&captured, &path);
        let id = (writer_generation(1), 7);
        let mut rows = OwnerRecords::from([(
            id,
            InvocationRows {
                put_path: vec![ServerRow {
                    member_slot: 1,
                    line: owner.len() + 1,
                    record: path,
                }],
                reply: vec![ServerRow {
                    member_slot: 1,
                    line: owner.len() + 2,
                    record: reply(ReplyKind::Mutation, Some(0), Some(true)),
                }],
                owner,
                ..Default::default()
            },
        )]);
        let receipt = history::SuccessfulPut {
            id,
            slot: 1,
            seq: 1,
            partition: 167,
            value_sha256: String::new(),
        };
        let bounds =
            |rows: &OwnerRecords| successful_put_bounds(&receipt, rows, None, backups, false);
        match bounds(&rows) {
            Ok(_) => {}
            Err(error) => panic!("{case}: {error}"),
        }
        let invocation = rows.get_mut(&id).unwrap();
        let path = &mut invocation.put_path[0].record;
        if remove_finished {
            let context = path.continuations.last().unwrap().context.as_ref().unwrap();
            let position = invocation.owner.iter().position(|row| {
                    matches!(&row.event, Event::Finished { context: Some(actual), .. } if actual == context)
                }).unwrap();
            invocation.owner.remove(position);
        } else {
            path.predecessor_read.as_mut().unwrap().proof_index = Some(1);
        }
        let error = bounds(&rows).err().unwrap();
        assert_eq!(
            error["error"], "history_invalid_successful_put",
            "{case}: {error}"
        );
        if !remove_finished {
            assert_eq!(error["detail"], "invalid_predecessor_read", "{error}");
        }
    }

    #[derive(Clone)]
    struct ForwardFixture {
        logs: Vec<(u8, String)>,
        attempts: Vec<(u8, u32, String)>,
        sdk_refusal: Option<(&'static str, bool)>,
    }

    impl ForwardFixture {
        fn change_path(&mut self, change: impl FnOnce(&mut Value)) {
            let (_, line) = self
                .logs
                .iter_mut()
                .find(|(_, line)| line.starts_with(PUT_PATH_PREFIX))
                .unwrap();
            let (prefix, payload) = line.split_once(" {").unwrap();
            let mut path = serde_json::from_str(&format!("{{{payload}")).unwrap();
            change(&mut path);
            *line = format!("{prefix} {path}");
        }

        fn record_epoch_wait(&mut self, count: u8) {
            let index = self.hop("put_entered");
            let (prefix, payload) = self.logs[index].1.split_once(" {").unwrap();
            let mut decision: Value = serde_json::from_str(&format!("{{{payload}")).unwrap();
            decision["wait_count"] = json!(count);
            self.logs[index].1 = format!("{prefix} {decision}");
        }

        fn push_call(&mut self, slot: u8, path: PutPath, reads: Vec<OwnerRow>, value: &[u8]) {
            let ingress = writer_ingress(slot, true);
            let generation = writer_generation(slot);
            let fingerprint = format!("{slot:064x}");
            let digest: [u8; 32] = sha2::Sha256::digest(value).into();
            let replication = path.replication.as_ref();
            let partition = replication.map_or_else(
                || {
                    path.continuity.as_ref().unwrap()["registration"]["partition"]
                        .as_u64()
                        .unwrap() as u32
                },
                |cut| cut.prefix.partition,
            );
            let epoch = path
                .forwarded_epoch
                .unwrap_or_else(|| replication.unwrap().prefix.epoch);
            let (kind, reply) = if let Some((error, _)) = self.sdk_refusal {
                let error = if error == "DeadlineExceeded" {
                    StableErrorCode::StableErrorDeadlineExceeded
                } else {
                    StableErrorCode::StableErrorUnavailable
                };
                ("refused", reply(ReplyKind::None, Some(error as i32), None))
            } else {
                ("stored", reply(ReplyKind::Mutation, Some(0), Some(true)))
            };
            let hop = |payload: Value| format!("HYDRACACHE_M3_OWNER_CALL {fingerprint} {payload}");
            self.attempts
                .push((slot, partition, crate::hex_digest(&digest)));
            self.logs.extend([
                (ingress, hop(json!({"stage":"sent", "generation":generation, "correlation":7,
                    "partition":partition, "epoch":epoch, "value_sha256":digest}))),
                (slot, hop(json!({"stage":"received", "partition":partition, "epoch":epoch, "value_sha256":digest}))),
                (slot, hop(json!({"stage":"put_entered", "call_epoch":epoch, "local_epoch":epoch}))),
            ]);
            self.logs.extend(reads.into_iter().map(|row| {
                (
                    slot,
                    format!("{PREFIX}owner_call {fingerprint} {}", json!(row.event)),
                )
            }));
            self.logs.extend([
                (slot, format!("{PUT_PATH_PREFIX}owner_call {fingerprint} {}", json!(path))),
                (slot, hop(json!({"stage":"owner_reply", "kind":kind}))),
                (ingress, hop(json!({"stage":"ingress_reply", "generation":generation, "correlation":7, "kind":kind}))),
                (ingress, format!("{REPLY_PREFIX}{generation} 7 {}", json!(reply))),
            ]);
            let (Some(replication), Some(cut)) = (replication, path.certificate_cut.as_ref())
            else {
                return;
            };
            let index = path
                .continuity
                .as_ref()
                .and_then(|watch| watch["effect_index"].as_u64())
                .unwrap_or(cut.applied);
            let prior = replication.prior;
            // Both processes can observe the same Raft entry at different local lines.
            for (member_slot, node) in [
                (slot, replication.roles.owner.node),
                (ingress, replication.roles.backups[0].node),
            ] {
                self.logs.extend(effect_log(
                    member_slot,
                    node,
                    index,
                    cut.term,
                    cut.prefix,
                    prior,
                ));
            }
        }

        fn records(&self, seeds: &[confirmation::Prefix]) -> (OwnerRecords, Vec<Value>) {
            self.records_with_identity(seeds, None, Some("synthetic"))
        }

        fn records_with_identity(
            &self,
            seeds: &[confirmation::Prefix],
            nodes: Option<&[u64; 3]>,
            run: Option<&str>,
        ) -> (OwnerRecords, Vec<Value>) {
            self.records_for_profile(seeds, nodes, run, None)
        }

        fn records_for_profile(
            &self,
            seeds: &[confirmation::Prefix],
            nodes: Option<&[u64; 3]>,
            run: Option<&str>,
            refreshed_slots: Option<&BTreeMap<Invocation, u8>>,
        ) -> (OwnerRecords, Vec<Value>) {
            let temp = tempfile::tempdir().unwrap();
            for slot in 0..3 {
                let log = self
                    .logs
                    .iter()
                    .filter(|(member, _)| *member == slot)
                    .map(|(_, line)| line.as_str())
                    .collect::<Vec<_>>()
                    .join("\n");
                std::fs::write(temp.path().join(format!("member-{slot}.log")), log).unwrap();
            }
            owner_records_with_profile(temp.path(), seeds, nodes, run, refreshed_slots).unwrap()
        }

        fn report(&self, forward_writers: bool) -> Value {
            self.report_with_nodes(forward_writers, None)
        }

        fn report_with_nodes(&self, forward_writers: bool, nodes: Option<[u64; 3]>) -> Value {
            self.report_with_seeds(forward_writers, nodes, &[])
        }

        fn report_with_seeds(
            &self,
            forward_writers: bool,
            nodes: Option<[u64; 3]>,
            seeds: &[confirmation::Prefix],
        ) -> Value {
            self.report_for_profile(forward_writers, nodes, seeds, None)
        }

        fn report_for_profile(
            &self,
            forward_writers: bool,
            nodes: Option<[u64; 3]>,
            seeds: &[confirmation::Prefix],
            refreshed_slots: Option<&BTreeMap<Invocation, u8>>,
        ) -> Value {
            let (records, errors) =
                self.records_for_profile(seeds, nodes.as_ref(), Some("synthetic"), refreshed_slots);
            let mut sdk = capture(0);
            for slot in [1, 2] {
                if !self.attempts.iter().any(|(writer, _, _)| *writer == slot) {
                    sdk.rows[sdk_slot(slot, 1)] = RequestStages::default();
                }
            }
            if let Some((_, decoded)) = self.sdk_refusal {
                let row = &mut sdk.rows[sdk_slot(1, 1)];
                row.invoke_done_ns = None;
                if !decoded {
                    row.grpc_decoded_response_ns = None;
                }
            }
            super::reconcile(
                sdk,
                self.attempts.iter().map(|(slot, partition, digest)| {
                    let writer = match (*slot, self.sdk_refusal) {
                        (1, Some((error, _))) => WriterAttempt {
                            error_code: Some(error),
                            retry_advice: Some("Never"),
                            peer_rejected: true,
                            ..attempt(1, "sdk_error")
                        },
                        _ => attempt(*slot, "applied"),
                    };
                    WriterAttempt {
                        partition: *partition,
                        value_sha256: Some(digest),
                        ..writer
                    }
                }),
                records,
                errors,
                nodes,
                CLEAN_BACKUPS,
                forward_writers,
            )
        }

        fn hop(&self, stage: &str) -> usize {
            self.logs
                .iter()
                .position(|(_, line)| line.contains(&format!("\"stage\":\"{stage}\"")))
                .unwrap()
        }

        fn reject(&self, error: &str) {
            let report = self.report(true);
            assert_eq!(report["complete"], false, "{report}");
            assert!(
                report["errors"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|row| row["error"] == error),
                "expected {error}, got {}",
                report["errors"]
            );
        }
    }

    fn effect_log(
        slot: u8,
        node: u64,
        index: u64,
        term: u64,
        prefix: confirmation::Prefix,
        prior: Option<confirmation::Prefix>,
    ) -> [(u8, String); 2] {
        let (_, hash) = redelivery_hashes(prefix);
        let epoch = json!({"run":"synthetic", "event":"apply", "kind":"prefix",
            "node":node, "index":index, "entry_term":term, "hash":hash, "result":"unchanged"});
        let effect = json!({"run":"synthetic", "event":"effect", "data":{"node":node,
            "index":index, "entry_term":term, "entry_sha256":hash, "proposal":prefix,
            "before":prior, "after":prefix, "result":"effective"}});
        [
            (slot, format!("HYDRACACHE_M3_EPOCH {epoch}")),
            (slot, format!("HYDRACACHE_M3_PUT_RAFT {effect}")),
        ]
    }

    fn forwarded_fixture(writers: u8) -> ForwardFixture {
        forwarded_fixture_for(1..=writers)
    }

    fn rewrite_forward_row(line: &mut String, rewrite: impl FnOnce(&mut Value)) {
        let (prefix, payload) = line.split_once(" {").unwrap();
        let mut row: Value = serde_json::from_str(&format!("{{{payload}")).unwrap();
        rewrite(&mut row);
        *line = format!("{prefix} {row}");
    }

    fn refresh_fixture() -> ForwardFixture {
        let mut fixture = forwarded_fixture(1);
        // The rejected fingerprint sorts after the executing fingerprint.
        // Filesystem order and fingerprint order cannot establish causality.
        let first = "f1".repeat(32);
        let generation = writer_generation(1);
        let value_sha: [u8; 32] = sha2::Sha256::digest(b"m3-writer-1-1").into();
        let partition = fixture.attempts[0].1;
        let source = json!({"node":2,"generation":2});
        let target = json!({"node":1,"generation":1});
        let intent = json!({
            "send_no":1, "intent_sha256":vec![11; 32], "scope":vec![12; 32],
            "expires_at_ms":2000, "source":source, "target":target,
            "source_admission_epoch":1, "parent_fingerprint":null,
        });
        rewrite_forward_row(&mut fixture.logs[0].1, |row| {
            row["intent"] = intent.clone();
            row["intent"]["send_no"] = json!(2);
            row["intent"]["parent_fingerprint"] = json!(first);
        });
        let event = |slot, row: Value| (slot, format!("HYDRACACHE_M3_OWNER_CALL {first} {row}"));
        fixture.logs.splice(0..0, [
            event(2, json!({"stage":"sent","generation":generation,"correlation":7,
                "partition":partition,"epoch":4,"value_sha256":value_sha,"intent":intent})),
            event(1, json!({"stage":"received","partition":partition,"epoch":4,"value_sha256":value_sha})),
            event(1, json!({"stage":"not_started","call_epoch":4,"outer_epoch":4,
                "observed_epoch":5,"applied":17,"commit":17,
                "source_admission_epoch":1,"remaining_ns":200000000,"wait_count":0})),
            event(1, json!({"stage":"owner_reply","kind":"not_started"})),
            event(2, json!({"stage":"ingress_reply","generation":generation,"correlation":7,
                "kind":"not_started","reply_expired":false,"refusal":{"epoch":5,"remaining_ns":200000000}})),
            event(2, json!({"stage":"route_refreshed","epoch":5,"target":target,"backups":[source],
                "expires_at_ms":2000,"pauses":1,"elapsed_ns":5000000,"remaining_ns":195000000,"local":false})),
        ]);
        fixture
    }

    fn refresh_report(fixture: &ForwardFixture) -> Value {
        fixture.report_for_profile(true, Some([3, 1, 2]), &[], Some(&BTreeMap::new()))
    }

    fn reject_refresh(fixture: &ForwardFixture, expected: &str) {
        let report = refresh_report(fixture);
        assert_eq!(report["complete"], false, "{report}");
        assert!(
            report["errors"]
                .as_array()
                .unwrap()
                .iter()
                .any(|row| row["error"] == expected),
            "expected {expected}, got {}",
            report["errors"]
        );
    }

    #[test]
    fn plan027_b33c_trace_links_two_sends_to_one_execution() {
        let report = refresh_report(&refresh_fixture());
        assert_eq!(report["errors"], json!([]), "{report}");
        assert_eq!(report["complete"], true);
        assert_eq!(report["run_passed"], true);
        assert_eq!(report["sdk_attempts"], 1);
        assert_eq!(report["owner_calls"], 2);
        assert_eq!(report["remote_resends"], 1);
        assert_eq!(report["not_started_refusals"], 1);
        assert_eq!(report["forwarded_puts"], 1);
    }

    #[test]
    fn plan027_b33c_trace_refresh_spends_original_remaining_time() {
        let mut fixture = refresh_fixture();
        assert_eq!(refresh_report(&fixture)["run_passed"], true);
        let refused = fixture.hop("ingress_reply");
        rewrite_forward_row(&mut fixture.logs[refused].1, |row| {
            row["refusal"]["remaining_ns"] = json!(4_000_000);
        });
        let refreshed = fixture.hop("route_refreshed");
        rewrite_forward_row(&mut fixture.logs[refreshed].1, |row| {
            row["remaining_ns"] = json!(1_000_000);
        });
        reject_refresh(&fixture, "forward_refresh_budget_exceeded");
    }

    #[test]
    fn plan027_b33c_trace_requires_explicit_send_intent() {
        let legacy = forwarded_fixture(1);
        assert_eq!(legacy.report(true)["run_passed"], true);
        reject_refresh(&legacy, "missing_forward_send_intent");
    }

    #[test]
    fn plan027_b33c_trace_stopped_refresh_is_complete_but_fails_the_run() {
        let mut fixture = refresh_fixture();
        fixture.logs.truncate(6);
        rewrite_forward_row(&mut fixture.logs[5].1, |row| {
            *row = json!({"stage":"refresh_stopped","reason":"unavailable"});
        });
        fixture.logs.push((
            2,
            format!(
                "{REPLY_PREFIX}{} 7 {}",
                writer_generation(1),
                json!(reply(
                    ReplyKind::None,
                    Some(StableErrorCode::StableErrorUnavailable as i32),
                    None
                ))
            ),
        ));
        fixture.sdk_refusal = Some(("Unavailable", true));
        let report = refresh_report(&fixture);
        assert_eq!(report["errors"], json!([]), "{report}");
        assert_eq!(report["complete"], true);
        assert_eq!(report["run_passed"], false);
        assert_eq!(report["refresh_stops"], 1);
        assert_eq!(report["forwarded_puts"], 0);
    }

    #[test]
    fn plan027_b33c_trace_local_success_requires_its_execution_evidence() {
        let captured = observed_initial_server_row("InitialFenceConfiguration");
        // Use the fixture's Raft IDs for both authority and wire roles.
        let roles = &captured["path"]["replication"]["roles"];
        let normalized = captured
            .to_string()
            .replace(
                &format!(r#""node":{}"#, roles["owner"]["node"]),
                r#""node":2"#,
            )
            .replace(
                &format!(r#""node":{}"#, roles["backups"][0]["node"]),
                r#""node":1"#,
            );
        let captured: Value = serde_json::from_str(&normalized).unwrap();
        let proven: PutPath = serde_json::from_value(captured["path"].clone()).unwrap();
        let replication = proven.replication.as_ref().unwrap();
        let owner = replication.roles.owner;
        let backup = replication.roles.backups[0];
        let prefix = replication.prefix;
        let value_sha: [u8; 32] = serde_json::from_value(
            captured["path"]["continuity"]["proposed_images"][0]["value_sha256"].clone(),
        )
        .unwrap();
        let digest = crate::hex_digest(&value_sha);
        let generation = writer_generation(1);
        let slots = BTreeMap::from([((generation, 7), 2)]);
        let report = |fixture: &ForwardFixture| {
            fixture.report_for_profile(true, Some([3, 1, 2]), &[], Some(&slots))
        };
        let mut fixture = refresh_fixture();
        fixture.attempts[0] = (1, prefix.partition, digest);
        fixture.logs.truncate(6);
        rewrite_forward_row(&mut fixture.logs[0].1, |row| {
            row["partition"] = json!(prefix.partition);
            row["value_sha256"] = json!(value_sha);
            row["intent"]["source"] = json!(owner);
            row["intent"]["target"] = json!(backup);
        });
        rewrite_forward_row(&mut fixture.logs[1].1, |row| {
            row["partition"] = json!(prefix.partition);
            row["value_sha256"] = json!(value_sha);
        });
        rewrite_forward_row(&mut fixture.logs[5].1, |row| {
            row["local"] = json!(true);
            row["target"] = json!(owner);
            row["backups"] = json!([backup]);
        });
        fixture.logs.push((
            2,
            format!(
                "HYDRACACHE_M3_OWNER_CALL {} {}",
                "f1".repeat(32),
                json!({"stage":"local_put_entered","epoch":5,"reason":null})
            ),
        ));
        let with_path = |fixture: &mut ForwardFixture, reads: &[Value], path: Value| {
            fixture.logs.extend(
                reads
                    .iter()
                    .map(|event| (2, format!("{PREFIX}{generation} 7 {event}"))),
            );
            fixture
                .logs
                .push((2, format!("{PUT_PATH_PREFIX}{generation} 7 {path}")));
            fixture.logs.push((
                2,
                format!(
                    "{REPLY_PREFIX}{generation} 7 {}",
                    json!(reply(ReplyKind::Mutation, Some(0), Some(true)))
                ),
            ));
        };
        let mut no_proof = fixture.clone();
        let mut ordinary = path(Some((3, 5)), success_events());
        ordinary.direct_route_epoch = Some(5);
        with_path(
            &mut no_proof,
            &owner_rows(2, CONTEXT_ONE)
                .iter()
                .map(|row| json!(row.event))
                .collect::<Vec<_>>(),
            json!(ordinary),
        );
        let reads = captured["reads"].as_array().unwrap();
        with_path(&mut fixture, reads, captured["path"].clone());
        let no_effect = fixture.clone();

        let cut = proven.certificate_cut.as_ref().unwrap();
        fixture.logs.extend(effect_log(
            2,
            owner.node,
            cut.applied,
            cut.term,
            prefix,
            None,
        ));
        let positive = report(&fixture);
        assert_eq!(positive["complete"], true, "{}", positive["errors"]);
        assert_eq!(positive["run_passed"], true, "{}", positive["errors"]);

        let mut no_registration = fixture.clone();
        let path_line = no_registration
            .logs
            .iter_mut()
            .find(|(_, line)| line.starts_with(PUT_PATH_PREFIX))
            .unwrap();
        let mut damaged = captured["path"].clone();
        damaged["continuity"]["registration"] = Value::Null;
        path_line.1 = format!("{PUT_PATH_PREFIX}{generation} 7 {damaged}");
        let mut no_certificate = fixture.clone();
        let path_line = no_certificate
            .logs
            .iter_mut()
            .find(|(_, line)| line.starts_with(PUT_PATH_PREFIX))
            .unwrap();
        let mut damaged = captured["path"].clone();
        damaged["certificate_cut"] = Value::Null;
        path_line.1 = format!("{PUT_PATH_PREFIX}{generation} 7 {damaged}");

        let mut duplicate_effect = fixture.clone();
        duplicate_effect.logs.extend(effect_log(
            2,
            owner.node,
            cut.applied + 1,
            cut.term,
            prefix,
            None,
        ));
        for (broken, expected) in [
            (no_proof, "invalid_initial_history"),
            (no_registration, "invalid_initial_history"),
            (no_certificate, "missing_certificate_cut"),
            (no_effect, "invalid_forward_effect"),
            (duplicate_effect, "invalid_forward_effect"),
        ] {
            let result = report(&broken);
            assert_eq!(
                result["complete"], false,
                "{expected}: {}",
                result["errors"]
            );
            assert!(
                result["errors"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|row| row["error"] == expected),
                "expected {expected}: {}",
                result["errors"]
            );
        }
    }

    #[test]
    fn plan027_b33c_trace_local_path_needs_an_independent_placement_and_entry() {
        let mut fixture = refresh_fixture();
        let remote_lines = fixture.logs.split_off(6);
        rewrite_forward_row(&mut fixture.logs[5].1, |row| {
            row["local"] = json!(true);
            row["target"] = json!({"node":2,"generation":2});
            row["backups"] = json!([{"node":1,"generation":1}]);
        });
        fixture.logs.push((
            2,
            format!(
                "HYDRACACHE_M3_OWNER_CALL {} {}",
                "f1".repeat(32),
                json!({"stage":"local_put_entered","epoch":5,"reason":null})
            ),
        ));
        let remote_id = format!("owner_call {:064x}", 1);
        let direct_id = format!("{} 7", writer_generation(1));
        for (_, line) in remote_lines {
            if line.starts_with(REPLY_PREFIX) {
                fixture.logs.push((2, line));
            } else if line.starts_with(PUT_PATH_PREFIX) {
                let mut line = line.replacen(&remote_id, &direct_id, 1);
                rewrite_forward_row(&mut line, |row| {
                    row["direct_route_epoch"] = json!(5);
                    row["replication"]["roles"] = json!({"owner":{"node":2,"generation":2},
                        "backups":[{"node":1,"generation":1}]});
                });
                fixture.logs.push((2, line));
            }
        }
        let slots = BTreeMap::from([((writer_generation(1), 7), 2)]);
        let nodes = [3, 1, 2];
        let validate = |fixture: &ForwardFixture, slots: &BTreeMap<Invocation, u8>| {
            let (records, _) =
                fixture.records_for_profile(&[], Some(&nodes), Some("synthetic"), Some(slots));
            let rows = &records[&(writer_generation(1), 7)];
            let (slot, partition, digest) = &fixture.attempts[0];
            let attempt = WriterAttempt {
                partition: *partition,
                value_sha256: Some(digest),
                ..attempt(*slot, "applied")
            };
            rows.forwarded.as_ref().unwrap().validate_c(
                attempt,
                &rows.reply[0],
                rows,
                Some(&nodes),
                1,
            )
        };
        assert!(matches!(
            validate(&fixture, &slots),
            Ok(forward::ForwardDisposition::Local)
        ));
        assert_eq!(
            validate(&fixture, &BTreeMap::new()).err(),
            Some("wrong_forward_roles")
        );
        fixture.logs.remove(6);
        assert_eq!(
            validate(&fixture, &slots).err(),
            Some("missing_forward_local_decision")
        );
    }

    #[test]
    fn plan027_b33c_trace_rejects_damaged_chain() {
        let changes = [
            (
                6,
                "/intent/parent_fingerprint",
                json!("e0".repeat(32)),
                "invalid_forward_retry_parent",
            ),
            (
                6,
                "/intent/send_no",
                json!(1),
                "invalid_forward_send_sequence",
            ),
            (
                6,
                "/intent/expires_at_ms",
                json!(2001),
                "forward_deadline_changed",
            ),
            (
                6,
                "/intent/source_admission_epoch",
                json!(2),
                "forward_intent_mismatch",
            ),
            (
                6,
                "/intent/intent_sha256/0",
                json!(99),
                "forward_intent_mismatch",
            ),
            (6, "/intent/scope/0", json!(99), "forward_intent_mismatch"),
            (5, "/epoch", json!(4), "invalid_forward_refresh_epoch"),
            (
                5,
                "/elapsed_ns",
                json!(95_000_001),
                "forward_refresh_budget_exceeded",
            ),
            (5, "/backups/0/node", json!(3), "wrong_forward_roles"),
            (4, "/refusal/epoch", json!(6), "invalid_forward_not_started"),
            (2, "/applied", json!(16), "invalid_forward_not_started"),
        ];
        for (index, field, value, error) in changes {
            let mut fixture = refresh_fixture();
            rewrite_forward_row(&mut fixture.logs[index].1, |row| {
                *row.pointer_mut(field).unwrap() = value
            });
            reject_refresh(&fixture, error);
        }
        let mut missing = refresh_fixture();
        rewrite_forward_row(&mut missing.logs[6].1, |row| {
            row.as_object_mut().unwrap().remove("intent");
        });
        reject_refresh(&missing, "missing_forward_send_intent");
        let mut missing = refresh_fixture();
        missing.logs.remove(5);
        reject_refresh(&missing, "missing_forward_refresh_decision");
        let mut ordinary = refresh_fixture();
        rewrite_forward_row(&mut ordinary.logs[2].1, |row| {
            *row = json!({"stage":"route_refused","reason":"call_epoch_behind",
                "call_epoch":4,"outer_epoch":4,"local_epoch":5});
        });
        reject_refresh(&ordinary, "forward_retry_without_not_started");
        let mut repeated = refresh_fixture();
        repeated.logs.insert(2, (0, repeated.logs[1].1.clone()));
        reject_refresh(&repeated, "repeated_forward_hop");
        let mut crossed = refresh_fixture();
        rewrite_forward_row(&mut crossed.logs[6].1, |row| row["correlation"] = json!(8));
        reject_refresh(&crossed, "invalid_forward_send_sequence");
        let mut missing_reply = refresh_fixture();
        let last = missing_reply
            .logs
            .iter()
            .rposition(|(_, line)| line.contains("\"stage\":\"ingress_reply\""))
            .unwrap();
        missing_reply.logs.remove(last);
        reject_refresh(&missing_reply, "missing_forward_ingress_reply");
        let mut early = refresh_fixture();
        let (_, owner_effect) = early
            .logs
            .iter()
            .find(|(slot, line)| *slot == 1 && line.starts_with("HYDRACACHE_M3_PUT_RAFT "))
            .unwrap()
            .clone();
        let index = early
            .logs
            .iter()
            .position(|(slot, line)| *slot == 1 && line == &owner_effect)
            .unwrap();
        early.logs.remove(index);
        early.logs.insert(6, (1, owner_effect));
        reject_refresh(&early, "raft_apply_before_owner_receive");
        let mut first_executed = refresh_fixture();
        let index = first_executed
            .logs
            .iter()
            .position(|(_, line)| line.starts_with(PUT_PATH_PREFIX))
            .unwrap();
        first_executed.logs[index].1 =
            first_executed.logs[index]
                .1
                .replacen(&format!("{:064x}", 1), &"f1".repeat(32), 1);
        reject_refresh(&first_executed, "execution_after_forward_route_refusal");
    }

    fn forwarded_fixture_for(slots: impl IntoIterator<Item = u8>) -> ForwardFixture {
        let mut fixture = ForwardFixture {
            logs: Vec::new(),
            attempts: Vec::new(),
            sdk_refusal: None,
        };
        let mut records = two_writers();
        for slot in slots {
            let mut rows = records.remove(&(writer_generation(slot), 7)).unwrap();
            let mut path = rows.put_path.pop().unwrap().record;
            let backup = writer_ingress(slot, true);
            let prefix = json!({"partition":attempt(slot, "applied").partition, "epoch":5,
                "version":1, "previous":vec![0; 32], "digest":vec![slot; 32]});
            let target = json!({"node":backup, "generation":backup});
            let ack = json!({"version":1, "replica":target, "prefix":prefix});
            let roles = json!({"owner":{"node":slot, "generation":slot},"backups":[target]});
            path.replication = Some(
                serde_json::from_value(json!({
                    "prefix":prefix,"prior":null,"roles":roles,"configuration_index":2,
                }))
                .unwrap(),
            );
            path.replica_applies = serde_json::from_value(json!([
                {"attempt":0, "slot":0, "expected":ack, "response":ack},
            ]))
            .unwrap();
            path.replica_acks = serde_json::from_value(json!([ack])).unwrap();
            path.decision_remaining_ns = Some(100_000);
            path.certificate_cut = Some(
                serde_json::from_value(json!({
                    "term":3, "leader":1, "epoch":5, "configuration_index":2, "applied":17+slot,
                    "commit":19, "generation":null, "prefix":prefix,
                }))
                .unwrap(),
            );
            fixture.push_call(
                slot,
                path,
                rows.owner,
                format!("m3-writer-{slot}-1").as_bytes(),
            );
        }
        fixture
    }

    fn tester_forwarded_trace() -> ForwardFixture {
        let value = b"tester-payload";
        let digest: [u8; 32] = sha2::Sha256::digest(value).into();
        let fingerprint = "9c".repeat(32);
        let prefix: confirmation::Prefix = serde_json::from_value(json!({
            "partition": 149, "epoch": 5, "version": 1,
            "previous": vec![0; 32], "digest": vec![199; 32],
        }))
        .unwrap();
        let owner = json!({"node":1, "generation":17});
        let backup = json!({"node":2, "generation":41});
        let ack = json!({"version":1, "replica":backup,"prefix":prefix});
        let mut path = json!(path(Some((3, 5)), success_events()));
        path["replication"] = json!({
            "prefix":prefix, "prior":null,
            "roles":{"owner":owner, "backups":[backup]}, "configuration_index":2,
        });
        path["replica_applies"] = json!([{"attempt":0, "slot":0, "expected":ack, "response":ack}]);
        path["replica_acks"] = json!([ack]);
        path["decision_remaining_ns"] = json!(100_000);
        path["certificate_cut"] = json!({
            "term":3, "leader":1, "epoch":5, "configuration_index":2, "applied":23,
            "commit":25, "generation":null, "prefix":prefix,
        });

        let hop = |payload: Value| format!("HYDRACACHE_M3_OWNER_CALL {fingerprint} {payload}");
        let generation = writer_generation(1);
        let mut logs = vec![
            (
                2,
                hop(
                    json!({"stage":"sent", "generation":generation, "correlation":7,
                "partition":149, "epoch":5, "value_sha256":digest}),
                ),
            ),
            (
                1,
                hop(json!({"stage":"received", "partition":149, "epoch":5, "value_sha256":digest})),
            ),
            (
                1,
                hop(json!({"stage":"put_entered", "call_epoch":5, "local_epoch":5})),
            ),
        ];
        logs.extend(owner_rows(1, CONTEXT_ONE).into_iter().map(|row| {
            (
                1,
                format!("{PREFIX}owner_call {fingerprint} {}", json!(row.event)),
            )
        }));
        logs.extend(effect_log(1, 1, 23, 3, prefix, None));
        logs.extend([
            (
                1,
                format!("{PUT_PATH_PREFIX}owner_call {fingerprint} {path}"),
            ),
            (1, hop(json!({"stage":"owner_reply", "kind":"stored"}))),
            (
                2,
                hop(json!({"stage":"ingress_reply", "generation":generation,
                "correlation":7, "kind":"stored"})),
            ),
            (
                2,
                format!(
                    "{REPLY_PREFIX}{generation} 7 {}",
                    json!(reply(ReplyKind::Mutation, Some(0), Some(true)))
                ),
            ),
        ]);
        ForwardFixture {
            logs,
            attempts: vec![(1, 149, crate::hex_digest(&digest))],
            sdk_refusal: None,
        }
    }

    #[test]
    fn plan027_b32_fix4_rejects_raft_node_from_another_member() {
        for forged in [2, 999] {
            let mut fixture = tester_forwarded_trace();
            let nodes = Some([101, 1, 2]);
            assert_eq!(fixture.report_with_nodes(true, nodes)["run_passed"], true);
            for (_, line) in &mut fixture.logs {
                if line.starts_with("HYDRACACHE_M3_EPOCH ")
                    || line.starts_with("HYDRACACHE_M3_PUT_RAFT ")
                {
                    *line = line.replace("\"node\":1", &format!("\"node\":{forged}"));
                }
            }
            let report = fixture.report_with_nodes(true, nodes);
            assert_eq!(report["complete"], false, "{report}");
            let errors = report["errors"].as_array().unwrap();
            for line in [6, 7] {
                assert!(
                    errors
                        .iter()
                        .any(|error| error["error"] == "raft_node_slot_mismatch"
                            && error["member_slot"] == 1
                            && error["line"] == line),
                    "{errors:?}"
                );
            }
        }
    }

    #[test]
    fn plan027_b32_fix4_rejects_raft_rows_from_another_run() {
        let mut fixture = tester_forwarded_trace();
        assert_eq!(fixture.report(true)["run_passed"], true);
        for (_, line) in &mut fixture.logs {
            *line = line.replace("\"run\":\"synthetic\"", "\"run\":\"foreign\"");
        }
        fixture.reject("raft_trace_run_mismatch");
        assert!(fixture.records_with_identity(&[], None, None).1.is_empty());

        let (_, epoch) = fixture
            .logs
            .iter()
            .find(|(_, line)| line.starts_with("HYDRACACHE_M3_EPOCH "))
            .unwrap();
        fixture.logs.push((
            1,
            epoch
                .replace("\"run\":\"foreign\"", "\"run\":\"synthetic\"")
                .replace("\"event\":\"apply\"", "\"event\":\"append\""),
        ));
        let (_, errors) = fixture.records_with_identity(&[], None, None);
        assert_eq!(errors.len(), 1, "{errors:?}");
        assert_eq!(errors[0]["error"], "raft_trace_run_mismatch");
        assert_eq!(errors[0]["expected_run"], "foreign");
    }

    #[test]
    fn plan027_b32_fix4_checks_raft_order_only_on_owner() {
        for tag in ["HYDRACACHE_M3_EPOCH ", "HYDRACACHE_M3_PUT_RAFT "] {
            let mut fixture = tester_forwarded_trace();
            let index = fixture
                .logs
                .iter()
                .position(|(_, line)| line.starts_with(tag))
                .unwrap();
            let (slot, line) = fixture.logs.remove(index);
            fixture.logs.insert(0, (slot, line));
            fixture.reject("raft_apply_before_owner_receive");
        }

        let mut fixture = tester_forwarded_trace();
        let mut replica = fixture
            .logs
            .iter()
            .filter(|(_, line)| {
                line.starts_with("HYDRACACHE_M3_EPOCH ")
                    || line.starts_with("HYDRACACHE_M3_PUT_RAFT ")
            })
            .map(|(_, line)| (2, line.replace("\"node\":1", "\"node\":2")))
            .collect::<Vec<_>>();
        // The replica's line numbers precede the receive line on the owner.
        fixture.logs.insert(0, (1, "unrelated owner output".into()));
        replica.append(&mut fixture.logs);
        fixture.logs = replica;
        assert_eq!(fixture.report(true)["run_passed"], true);
    }

    #[test]
    fn plan027_b32_fix4_rejects_shared_effect_between_successful_calls() {
        let mut fixture = tester_forwarded_trace();
        assert_eq!(fixture.report(true)["run_passed"], true);
        let mut sdk = capture(0);
        sdk.rows[sdk_slot(2, 1)] = RequestStages::default();
        let second_slot = sdk_slot(1, 2);
        sdk.rows[second_slot] = RequestStages {
            generation: writer_generation(1),
            correlation: 8,
            invoke_submit_ns: Some(10),
            grpc_send_poll_ns: Some(11),
            grpc_decoded_response_ns: Some(13),
            invoke_done_ns: Some(14),
        };
        let second_call: Vec<_> = fixture
            .logs
            .iter()
            .filter(|(_, line)| {
                !line.starts_with("HYDRACACHE_M3_EPOCH ")
                    && !line.starts_with("HYDRACACHE_M3_PUT_RAFT ")
            })
            .map(|(slot, line)| {
                (
                    *slot,
                    line.replace(&"9c".repeat(32), &"9d".repeat(32))
                        .replace(CONTEXT_ONE, CONTEXT_TWO)
                        .replace("\"correlation\":7", "\"correlation\":8")
                        .replace(
                            &format!("{REPLY_PREFIX}75101 7 "),
                            &format!("{REPLY_PREFIX}75101 8 "),
                        ),
                )
            })
            .collect();
        fixture.logs.extend(second_call);
        let (records, errors) = fixture.records(&[]);
        let digest = &fixture.attempts[0].2;
        let first = WriterAttempt {
            value_sha256: Some(digest),
            ..attempt(1, "applied")
        };
        let report = super::reconcile(
            sdk,
            [first, WriterAttempt { seq: 2, ..first }],
            records,
            errors,
            None,
            CLEAN_BACKUPS,
            true,
        );
        assert_eq!(report["forwarded_puts"], 2, "{report}");
        assert_eq!(report["complete"], false, "{report}");
        assert!(
            report["errors"]
                .as_array()
                .unwrap()
                .iter()
                .any(|error| error["error"] == "raft_effect_claimed_by_multiple_successful_calls"),
            "{report}"
        );
    }

    fn refused_forward(reason: Option<(&str, u64, Option<u64>)>) -> ForwardFixture {
        let mut fixture = tester_forwarded_trace();
        fixture.logs.retain(|(_, line)| {
            !line.starts_with("HYDRACACHE_M3_EPOCH ")
                && !line.starts_with("HYDRACACHE_M3_PUT_RAFT ")
        });
        for stage in ["owner_reply", "ingress_reply"] {
            let index = fixture.hop(stage);
            fixture.logs[index].1 = fixture.logs[index].1.replace("stored", "refused");
        }
        let (wire, sdk) = match reason {
            Some(("unauthorized", ..)) => {
                (StableErrorCode::StableErrorUnauthorized, "Unauthorized")
            }
            Some(("invalid_protocol" | "partition_unroutable", ..)) => {
                (StableErrorCode::StableErrorInvalidRequest, "InvalidRequest")
            }
            Some(("expired", ..)) => (
                StableErrorCode::StableErrorDeadlineExceeded,
                "DeadlineExceeded",
            ),
            _ => (StableErrorCode::StableErrorUnavailable, "Unavailable"),
        };
        fixture.sdk_refusal = Some((sdk, true));
        let reply_line = fixture
            .logs
            .iter_mut()
            .find(|(_, line)| line.starts_with(REPLY_PREFIX))
            .unwrap();
        reply_line.1 = format!(
            "{REPLY_PREFIX}75101 7 {}",
            json!(reply(ReplyKind::None, Some(wire as i32), None))
        );
        let fingerprint = "9c".repeat(32);
        if let Some((reason, outer_epoch, local_epoch)) = reason {
            fixture.logs.retain(|(_, line)| {
                !line.starts_with(PUT_PATH_PREFIX) && !line.starts_with(PREFIX)
            });
            let decision = fixture.hop("put_entered");
            let payload = json!({"stage":"route_refused", "reason":reason, "call_epoch":5, "outer_epoch":outer_epoch, "local_epoch":local_epoch});
            fixture.logs[decision].1 = format!("HYDRACACHE_M3_OWNER_CALL {fingerprint} {payload}");
        } else {
            let mut events = success_events();
            events.truncate(6);
            events.push(event("prepare", "forwarded_route_refused", None));
            events.push(event("decision", "before_apply", None));
            let path_line = fixture
                .logs
                .iter_mut()
                .find(|(_, line)| line.starts_with(PUT_PATH_PREFIX))
                .unwrap();
            path_line.1 = format!(
                "{PUT_PATH_PREFIX}owner_call {fingerprint} {}",
                json!(path(Some((3, 5)), events))
            );
        }
        fixture
    }

    #[test]
    fn plan027_b32_fix1_refusal_trace_completeness() {
        let early = Some(("call_epoch_behind", 5, Some(6)));
        for (case, reason, missing, expected) in [
            ("late-refusal", None, None, None),
            (
                "late-refusal-lost-path",
                None,
                Some(PUT_PATH_PREFIX),
                Some("missing_put_path"),
            ),
            ("early-refusal", early, None, None),
            (
                "early-refusal-lost-reply",
                early,
                Some("\"stage\":\"owner_reply\""),
                Some("missing_forward_owner_reply"),
            ),
        ] {
            let mut fixture = refused_forward(reason);
            if let Some(missing) = missing {
                fixture.logs.retain(|(_, line)| !line.contains(missing));
            }
            let report = fixture.report(true);
            eprintln!("{case}: {}", report["errors"]);
            assert_eq!(report["complete"], expected.is_none(), "{case}: {report}");
            assert_eq!(report["run_passed"], false, "{case}: {report}");
            assert_eq!(trace_results(&report, true), (expected.is_none(), false));
            assert_eq!(trace_results(&report, false), (false, false));
            assert_eq!(
                report["forwarded_puts"],
                usize::from(case == "late-refusal")
            );
            if let Some(error) = expected {
                assert_eq!(report["errors"][0]["error"], error, "{case}");
            } else {
                assert_eq!(report["errors"], json!([]));
            }
        }

        let mut fixture = refused_forward(early);
        let other_writer = forwarded_fixture_for([2]);
        fixture.logs.extend(other_writer.logs);
        fixture.attempts.extend(other_writer.attempts);
        let report = fixture.report(true);
        assert_eq!(report["complete"], true, "{report}");
        assert_eq!(report["forwarded_puts"], 1);
        assert_eq!(report["run_passed"], false);
    }

    #[test]
    fn plan027_b32_fix1_counts_each_route_refusal() {
        for (reason, outer_epoch, local_epoch) in [
            ("unauthorized", 5, None),
            ("invalid_protocol", 5, None),
            ("partition_unroutable", 5, None),
            ("snapshot_missing", 5, None),
            ("owner_call_version", 5, Some(5)),
            ("outer_epoch_mismatch", 4, Some(5)),
            ("source_peer_mismatch", 5, Some(5)),
            ("source_is_target", 5, Some(5)),
            ("target_mismatch", 5, Some(5)),
            ("partition_mismatch", 5, Some(5)),
            ("source_missing", 5, Some(5)),
            ("source_generation_mismatch", 5, Some(5)),
            ("placement_missing", 5, Some(5)),
            ("call_epoch_behind", 5, Some(6)),
            ("call_epoch_ahead", 5, Some(4)),
            ("placement_owner_mismatch", 5, Some(5)),
            ("expired", 5, Some(5)),
        ] {
            let report = refused_forward(Some((reason, outer_epoch, local_epoch))).report(true);
            assert_eq!(report["complete"], true, "{reason}: {report}");
            assert_eq!(report["run_passed"], false);
            assert_eq!(report["forwarded_puts"], 0);
            assert_eq!(report["route_refusals"], json!({reason: 1}));
        }
    }

    #[test]
    fn plan027_b32_fix1_requires_one_ordered_route_decision() {
        let early = Some(("call_epoch_ahead", 5, Some(4)));
        for reason in [None, early] {
            let stage = if reason.is_some() {
                "route_refused"
            } else {
                "put_entered"
            };
            let mut fixture = refused_forward(reason);
            let marker = fixture.hop(stage);
            fixture.logs.remove(marker);
            fixture.reject("missing_forward_route_decision");

            let mut fixture = refused_forward(reason);
            let marker = fixture.hop(stage);
            fixture
                .logs
                .insert(marker + 1, fixture.logs[marker].clone());
            fixture.reject("repeated_forward_route_decision");
            fixture.logs[marker + 1] =
                refused_forward(if reason.is_some() { None } else { early }).logs[marker].clone();
            fixture.reject("conflicting_forward_route_decision");
        }

        let mut fixture = refused_forward(early);
        let marker = fixture.hop("route_refused");
        fixture.logs[marker].1 = fixture.logs[marker]
            .1
            .replace("\"local_epoch\":4", "\"local_epoch\":6");
        fixture.reject("invalid_forward_route_decision");
        fixture.logs[marker].1 = fixture.logs[marker]
            .1
            .replace("\"local_epoch\":6", "\"local_epoch\":4");
        fixture.logs[marker].0 = 2;
        fixture.reject("wrong_forward_roles");
        fixture.logs[marker].0 = 1;
        let received = fixture.hop("received");
        fixture.logs.swap(received, marker);
        fixture.reject("invalid_forward_trace_order");
        fixture.logs.swap(received, marker);
        fixture.logs[marker].1 = fixture.logs[marker]
            .1
            .replace(&"9c".repeat(32), &"e3".repeat(32));
        fixture.reject("unmatched_forward_fingerprint");
    }

    #[test]
    fn plan027_b32_fix1_refusal_rejects_replies_and_execution_evidence() {
        let early = Some(("call_epoch_behind", 5, Some(6)));
        let mut fixture = refused_forward(early);
        fixture.logs.remove(fixture.hop("ingress_reply"));
        fixture.reject("missing_forward_ingress_reply");
        let mut fixture = refused_forward(early);
        fixture
            .logs
            .retain(|(_, line)| !line.starts_with(REPLY_PREFIX));
        fixture.reject("missing_hc2_reply");
        let mut fixture = refused_forward(early);
        let returned = fixture.hop("ingress_reply");
        fixture.logs[returned].1 = fixture.logs[returned].1.replace("75101", "75102");
        fixture.reject("wrong_forward_roles");
        let mut fixture = refused_forward(early);
        let owner_reply = fixture.hop("owner_reply");
        fixture.logs[owner_reply].1 = fixture.logs[owner_reply].1.replace("refused", "stored");
        fixture.reject("forward_reply_mismatch");
        let mut fixture = refused_forward(early);
        fixture.sdk_refusal = Some(("DeadlineExceeded", true));
        fixture.reject("hc2_sdk_outcome_mismatch");
        fixture.sdk_refusal = Some(("Unavailable", false));
        fixture.reject("missing_sdk_response");
        let mut fixture = refused_forward(early);
        fixture.sdk_refusal = None;
        fixture.reject("hc2_sdk_outcome_mismatch");

        for (prefix, error) in [
            (PREFIX, "execution_after_forward_route_refusal"),
            (PUT_PATH_PREFIX, "execution_after_forward_route_refusal"),
            (
                "HYDRACACHE_M3_PUT_RAFT ",
                "unclaimed_effect_on_refused_partition",
            ),
        ] {
            let mut fixture = refused_forward(early);
            let index = fixture.hop("owner_reply");
            let forbidden = tester_forwarded_trace()
                .logs
                .into_iter()
                .find(|(_, line)| line.starts_with(prefix))
                .unwrap();
            fixture.logs.insert(index, forbidden);
            fixture.reject(error);
        }
    }

    #[test]
    fn plan027_b32_fix1_accounts_for_seed_and_other_put_on_refused_partition() {
        let mut fixture = refused_forward(Some(("call_epoch_behind", 5, Some(6))));
        let prefix: confirmation::Prefix = serde_json::from_value(json!({
            "partition":149, "epoch":4, "version":1, "previous":vec![0; 32], "digest":vec![55; 32],
        }))
        .unwrap();
        let before_seed = fixture.logs.len();
        fixture.logs.extend(effect_log(1, 1, 12, 3, prefix, None));
        fixture.reject("unclaimed_effect_on_refused_partition");
        assert!(fixture.records(&[prefix]).1.is_empty());
        fixture.logs.truncate(before_seed);
        let mut next = tester_forwarded_trace();
        for (_, line) in &mut next.logs {
            *line = line
                .replace(&"9c".repeat(32), &"e3".repeat(32))
                .replace("\"correlation\":7", "\"correlation\":8")
                .replace(
                    "HYDRACACHE_M3_REPLY 75101 7 ",
                    "HYDRACACHE_M3_REPLY 75101 8 ",
                );
        }
        fixture.logs.extend(next.logs);
        let (records, errors) = fixture.records(&[]);
        assert_eq!(records.len(), 2);
        assert!(errors.is_empty(), "{errors:?}");
    }

    #[test]
    fn plan027_b32_tester_cross_process_order() {
        let mut fixture = tester_forwarded_trace();
        let first = fixture.report(true);
        assert_eq!(first["complete"], true, "{}", first["errors"]);
        assert_eq!(first["forwarded_puts"], 1);
        let path_line = &first["calls"][0]["put_path"][0]["line"];
        assert!(path_line.as_u64().unwrap() > 3);

        // Keep local event order while reversing process order and shifting the
        // ingress log beyond all owner lines. These are unrelated local clocks.
        fixture
            .logs
            .sort_by_key(|(slot, _)| std::cmp::Reverse(*slot));
        for line in 0..24 {
            fixture
                .logs
                .insert(line, (2, format!("local_ns={}", 9000 + line)));
        }
        fixture.logs.insert(24, (1, "local_ns=2".into()));
        let second = fixture.report(true);
        assert_eq!(second["complete"], true, "{}", second["errors"]);
        assert_eq!(second["forwarded_puts"], 1);
        assert!(
            second["calls"][0]["put_path"][0]["line"].as_u64().unwrap()
                < second["calls"][0]["reply"][0]["line"].as_u64().unwrap()
        );
    }

    #[test]
    fn plan027_b32_tester_rejects_forwarded_mutations() {
        let baseline = tester_forwarded_trace().report(true);
        assert_eq!(baseline["complete"], true, "{}", baseline["errors"]);

        let mut fixture = tester_forwarded_trace();
        let (slot, send) = &fixture.logs[fixture.hop("sent")];
        fixture.logs.push((
            *slot,
            send.replace("\"correlation\":7", "\"correlation\":77"),
        ));
        fixture.reject("ambiguous_forward_fingerprint");

        let mut fixture = tester_forwarded_trace();
        fixture
            .logs
            .push(fixture.logs[fixture.hop("received")].clone());
        fixture.reject("repeated_forward_hop");

        let mut fixture = tester_forwarded_trace();
        fixture.logs.remove(fixture.hop("ingress_reply"));
        fixture.reject("missing_forward_ingress_reply");

        let mut fixture = tester_forwarded_trace();
        let row = fixture.hop("ingress_reply");
        fixture.logs[row].1 = fixture.logs[row].1.replace("75101", "75102");
        fixture.reject("wrong_forward_roles");

        let mut fixture = tester_forwarded_trace();
        let row = fixture.hop("received");
        fixture.logs[row].1 = fixture.logs[row]
            .1
            .replace(&"9c".repeat(32), &"e3".repeat(32));
        fixture.reject("unmatched_forward_fingerprint");

        let mut fixture = tester_forwarded_trace();
        let other_entry = fixture
            .logs
            .iter()
            .filter(|(_, line)| {
                line.starts_with("HYDRACACHE_M3_EPOCH ")
                    || line.starts_with("HYDRACACHE_M3_PUT_RAFT ")
            })
            .map(|(slot, line)| (*slot, line.replace("\"index\":23", "\"index\":24")))
            .collect::<Vec<_>>();
        assert_eq!(other_entry.len(), 2);
        assert!(other_entry
            .iter()
            .all(|(_, line)| line.contains("\"index\":24")));
        fixture.logs.extend(other_entry);
        fixture.reject("invalid_forward_effect");

        let mut fixture = tester_forwarded_trace();
        let row = fixture.hop("received");
        fixture.logs[row].0 = 2;
        fixture.reject("wrong_forward_roles");
    }

    #[test]
    fn plan027_b32_tester_direct_and_empty_forward_mode() {
        let mut fixture = tester_forwarded_trace();
        fixture.logs.clear();
        fixture.attempts.clear();
        assert_eq!(fixture.report(false)["complete"], true);
        fixture.reject("no_forwarded_puts");

        let mut fixture = tester_forwarded_trace();
        fixture
            .logs
            .retain(|(_, line)| !line.starts_with("HYDRACACHE_M3_OWNER_CALL "));
        let id = format!("{} 7", writer_generation(1));
        for (slot, line) in &mut fixture.logs {
            if line.starts_with(REPLY_PREFIX) {
                *slot = 1;
            }
            *line = line.replace(&format!("owner_call {}", "9c".repeat(32)), &id);
        }
        let direct = fixture.report(false);
        assert_eq!(direct["complete"], true, "{}", direct["errors"]);
        fixture.reject("missing_forward_hop");
    }

    #[test]
    fn plan027_b32_accepts_one_and_two_forwarded_writers() {
        for writers in [1, 2] {
            let report = forwarded_fixture(writers).report(true);
            assert_eq!(report["errors"], json!([]));
            assert_eq!(report["forwarded_puts"], writers);
            assert_eq!(report["complete"], true);
        }
        let report = forwarded_fixture(1).report(true);
        assert!(
            report["calls"][0]["put_path"][0]["line"].as_u64().unwrap()
                > report["calls"][0]["reply"][0]["line"].as_u64().unwrap()
        );
    }

    #[test]
    fn plan027_b32_fix2_rejects_unclaimed_writer_effect() {
        let mut fixture = tester_forwarded_trace();
        let path = fixture
            .records(&[])
            .0
            .remove(&(75101, 7))
            .unwrap()
            .put_path
            .pop()
            .unwrap()
            .record;
        let accepted = path.certificate_cut.unwrap().prefix;
        let extra = confirmation::Prefix {
            version: accepted.version + 1,
            previous: accepted.digest,
            digest: [77; 32],
            ..accepted
        };
        fixture
            .logs
            .extend(effect_log(1, 1, 24, 3, extra, Some(accepted)));
        fixture.reject("unclaimed_effect_on_writer_partition");

        fixture
            .logs
            .retain(|(_, line)| !line.starts_with("HYDRACACHE_M3_OWNER_CALL "));
        for (slot, line) in &mut fixture.logs {
            *line = line.replace(&format!("owner_call {}", "9c".repeat(32)), "75101 7");
            if line.starts_with(REPLY_PREFIX) {
                *slot = 1;
            }
        }
        let report = fixture.report(false);
        assert_eq!(report["complete"], false);
        assert_eq!(
            report["errors"][0]["error"],
            "unclaimed_effect_on_writer_partition"
        );
        fixture.logs.truncate(fixture.logs.len() - 2);
        assert_eq!(fixture.report(false)["complete"], true);
    }

    #[test]
    fn plan027_b32_fix2_accounts_for_seed_and_independent_direct_puts() {
        let fixture = tester_forwarded_trace();
        let mut invocation = fixture.records(&[]).0.remove(&(75101, 7)).unwrap();
        invocation.forwarded = None;
        let first = invocation.put_path[0]
            .record
            .replication
            .as_ref()
            .unwrap()
            .prefix;
        let seed = confirmation::Prefix {
            epoch: first.epoch - 1,
            digest: [11; 32],
            ..first
        };
        let first = confirmation::Prefix {
            version: seed.version + 1,
            previous: seed.digest,
            ..first
        };
        let second = confirmation::Prefix {
            version: first.version + 1,
            previous: first.digest,
            digest: [22; 32],
            ..first
        };
        let mut standalone = fixture.records(&[]).0.remove(&(75101, 7)).unwrap();
        standalone.forwarded = None;
        for (rows, prefix, prior, applied) in [
            (&mut invocation, first, seed, 23),
            (&mut standalone, second, first, 24),
        ] {
            let path = &mut rows.put_path[0].record;
            let replication = path.replication.as_mut().unwrap();
            replication.prefix = prefix;
            replication.prior = Some(prior);
            let cut = path.certificate_cut.as_mut().unwrap();
            cut.prefix = prefix;
            cut.applied = applied;
        }
        let mut records = OwnerRecords::from([((75101, 7), invocation), ((75101, 8), standalone)]);
        let [seed_epoch, seed_effect] = effect_log(1, 1, 12, 2, seed, None);
        let [first_epoch, first_effect] = effect_log(1, 1, 23, 3, first, Some(seed));
        let [second_epoch, second_effect] = effect_log(1, 1, 24, 3, second, Some(first));
        let payload = |(_, line): (u8, String)| {
            serde_json::from_str::<Value>(line.split_once(' ').unwrap().1).unwrap()
        };
        let epochs = [seed_epoch, first_epoch, second_epoch].map(payload);
        let effects = [seed_effect, first_effect, second_effect].map(payload);
        assert!(
            cluster_redelivery_errors_for_payloads(&records, &epochs, &effects, &[seed]).is_empty()
        );
        records.remove(&(75101, 8));
        let errors = cluster_redelivery_errors_for_payloads(&records, &epochs, &effects, &[seed]);
        assert_eq!(errors.len(), 1);
        assert_eq!(errors[0]["error"], "unclaimed_effect_on_writer_partition");
        assert_eq!(errors[0]["effect"]["after"], json!(second));
    }

    #[test]
    fn plan027_b32_fix3_rejects_second_effective_seed_index() {
        let seed = confirmation::Prefix {
            partition: 149,
            epoch: 4,
            version: 1,
            previous: [0; 32],
            digest: [11; 32],
        };
        let mut fixture = ForwardFixture {
            logs: effect_log(1, 1, 12, 2, seed, None).into(),
            attempts: Vec::new(),
            sdk_refusal: None,
        };
        fixture.logs.extend(effect_log(2, 2, 12, 2, seed, None));
        assert!(fixture.records(&[seed]).1.is_empty());

        fixture.logs.extend(effect_log(1, 1, 25, 3, seed, None));
        let errors = fixture.records(&[seed]).1;
        assert_eq!(errors.len(), 1, "{errors:?}");
        assert_eq!(errors[0]["error"], "repeated_effective_seed");
    }

    #[test]
    fn plan027_b32_fix3_checks_epoch_hash_against_put_raft() {
        let mut fixture = tester_forwarded_trace();
        let epoch_line = fixture
            .logs
            .iter()
            .position(|(_, line)| line.starts_with("HYDRACACHE_M3_EPOCH "))
            .unwrap();
        let (_, line) = &fixture.logs[epoch_line];
        let (tag, payload) = line.split_once(' ').unwrap();
        let mut epoch: Value = serde_json::from_str(payload).unwrap();
        let tag = tag.to_owned();
        epoch["node"] = json!(2);
        fixture.logs.push((2, format!("{tag} {epoch}")));
        assert_eq!(fixture.report(true)["run_passed"], true);
        fixture.logs.pop();

        epoch["hash"] = json!("0".repeat(64));
        fixture.logs.push((2, format!("{tag} {epoch}")));
        fixture.reject("conflicting_applied_raft_entry");
        fixture.logs.remove(epoch_line);
        fixture.reject("conflicting_applied_raft_entry");
    }

    #[test]
    fn plan027_b32_fix3_checks_epoch_term_without_put_raft() {
        let mut fixture = tester_forwarded_trace();
        let (_, line) = fixture
            .logs
            .iter()
            .find(|(_, line)| line.starts_with("HYDRACACHE_M3_EPOCH "))
            .unwrap();
        let (tag, payload) = line.split_once(' ').unwrap();
        let mut epoch: Value = serde_json::from_str(payload).unwrap();
        let tag = tag.to_owned();
        // Both replicas can log an applied prefix even when PUT_RAFT is absent.
        epoch["index"] = json!(24);
        fixture.logs.push((1, format!("{tag} {epoch}")));
        epoch["node"] = json!(2);
        epoch["entry_term"] = json!(4);
        fixture.logs.push((2, format!("{tag} {epoch}")));
        fixture.reject("conflicting_applied_raft_entry");
    }

    #[test]
    fn plan027_b32_fix3_rejects_conflicting_epoch_apply_results() {
        let mut fixture = tester_forwarded_trace();
        let (slot, line) = fixture
            .logs
            .iter()
            .find(|(_, line)| line.starts_with("HYDRACACHE_M3_EPOCH "))
            .unwrap();
        let conflicting = line.replace("\"unchanged\"", "\"duplicate\"");
        fixture.logs.push((*slot, line.clone()));
        assert_eq!(fixture.report(true)["run_passed"], true);
        // A subsequent matching row must not hide an earlier contradiction.
        fixture.logs.insert(0, (1, conflicting));
        fixture.reject("conflicting_epoch_apply_result");
    }

    #[test]
    fn plan027_b32_fix3_rejects_conflicting_put_raft_effects() {
        let mut fixture = tester_forwarded_trace();
        let (slot, line) = fixture
            .logs
            .iter()
            .find(|(_, line)| line.starts_with("HYDRACACHE_M3_PUT_RAFT "))
            .unwrap()
            .clone();
        let (tag, payload) = line.split_once(' ').unwrap();
        let mut repeated: Value = serde_json::from_str(payload).unwrap();
        fixture.logs.push((slot, line.clone()));
        assert_eq!(fixture.report(true)["run_passed"], true);

        let data = &mut repeated["data"];
        data["before"] = data["after"].clone();
        data["result"] = json!("duplicate");
        fixture.logs.push((slot, format!("{tag} {repeated}")));
        fixture.reject("conflicting_put_raft_effect");
    }

    #[test]
    fn plan027_b32_fix3_reconciles_ingress_deadline() {
        for offset_ms in [-1, 0, 1] {
            let expired = offset_ms >= 0;
            let mut fixture = tester_forwarded_trace();
            let ingress = fixture.hop("ingress_reply");
            let (header, payload) = fixture.logs[ingress].1.rsplit_once(" {").unwrap();
            let header = header.to_owned();
            let mut ingress_reply: Value = serde_json::from_str(&format!("{{{payload}")).unwrap();
            if expired {
                fixture.sdk_refusal = Some(("Unavailable", true));
                let (_, line) = fixture
                    .logs
                    .iter_mut()
                    .find(|(_, line)| line.starts_with(REPLY_PREFIX))
                    .unwrap();
                *line = format!(
                    "{REPLY_PREFIX}75101 7 {}",
                    json!(reply(
                        ReplyKind::None,
                        Some(StableErrorCode::StableErrorUnavailable as i32),
                        None
                    ))
                );
                fixture.reject("forward_reply_mismatch");
            }
            ingress_reply["reply_expired"] = json!(expired);
            fixture.logs[ingress].1 = format!("{header} {ingress_reply}");
            let report = fixture.report(true);
            assert_eq!(report["complete"], true, "{offset_ms} ms: {report}");
            assert_eq!(report["run_passed"], !expired, "{offset_ms} ms: {report}");
            assert_eq!(report["forwarded_puts"], 1, "{offset_ms} ms: {report}");
            ingress_reply["reply_expired"] = json!(!expired);
            fixture.logs[ingress].1 = format!("{header} {ingress_reply}");
            fixture.reject("forward_reply_mismatch");
        }
    }

    #[test]
    fn plan027_b32_fix2_rejects_conflicting_applied_hashes() {
        let mut fixture = forwarded_fixture(2);
        assert_eq!(fixture.report(true)["complete"], true);
        for (_, line) in &mut fixture.logs {
            if line.starts_with("HYDRACACHE_M3_EPOCH ")
                || line.starts_with("HYDRACACHE_M3_PUT_RAFT ")
            {
                *line = line.replace("\"index\":19", "\"index\":18");
            }
        }
        fixture.reject("conflicting_applied_raft_entry");
    }

    #[test]
    fn plan027_b32_fix2_rejects_conflicting_applied_terms() {
        let mut fixture = tester_forwarded_trace();
        let entry = fixture
            .logs
            .iter()
            .find(|(_, line)| line.starts_with("HYDRACACHE_M3_PUT_RAFT "))
            .unwrap();
        let (_, payload) = entry.1.split_once(' ').unwrap();
        let mut duplicate: Value = serde_json::from_str(payload).unwrap();
        duplicate["data"]["node"] = json!(2);
        duplicate["data"]["result"] = json!("duplicate");
        duplicate["data"]["before"] = duplicate["data"]["after"].clone();
        duplicate["data"]["entry_term"] = json!(4);
        duplicate["data"]["index"] = json!(24);
        let epoch_line = fixture
            .logs
            .iter()
            .find(|(_, line)| line.starts_with("HYDRACACHE_M3_EPOCH "))
            .unwrap();
        let (_, payload) = epoch_line.1.split_once(' ').unwrap();
        let mut epoch: Value = serde_json::from_str(payload).unwrap();
        epoch["node"] = json!(2);
        epoch["entry_term"] = json!(4);
        epoch["index"] = json!(24);
        epoch["result"] = json!("duplicate");
        let before_duplicate = fixture.logs.len();
        fixture
            .logs
            .push((2, format!("HYDRACACHE_M3_PUT_RAFT {duplicate}")));
        fixture
            .logs
            .push((2, format!("HYDRACACHE_M3_EPOCH {epoch}")));
        assert_eq!(fixture.report(true)["complete"], true);
        fixture.logs.truncate(before_duplicate);
        duplicate["data"]["index"] = json!(23);
        epoch["index"] = json!(23);
        fixture
            .logs
            .push((2, format!("HYDRACACHE_M3_PUT_RAFT {duplicate}")));
        fixture
            .logs
            .push((2, format!("HYDRACACHE_M3_EPOCH {epoch}")));
        fixture.reject("conflicting_applied_raft_entry");
    }

    #[test]
    fn plan027_b32_fix2_rejects_effect_from_future_term() {
        let mut fixture = tester_forwarded_trace();
        for (_, line) in &mut fixture.logs {
            *line = line.replace("\"entry_term\":3", "\"entry_term\":4");
        }
        fixture.reject("invalid_forward_effect");
    }

    #[test]
    fn plan027_b32_fix2_checks_ack_replica_placement() {
        let nodes = Some([101, 1, 2]);
        for (writer, expected_backup) in [(1, 2), (2, 1)] {
            for forged in [None, Some(101), Some(999)] {
                let mut fixture = forwarded_fixture_for([writer]);
                if let Some(node) = forged {
                    let (_, line) = fixture
                        .logs
                        .iter_mut()
                        .find(|(_, line)| line.starts_with(PUT_PATH_PREFIX))
                        .unwrap();
                    let (header, payload) = line.split_once(" {").unwrap();
                    let mut path: Value = serde_json::from_str(&format!("{{{payload}")).unwrap();
                    for target in [
                        "/replication/roles/backups/0/node",
                        "/replica_applies/0/expected/replica/node",
                        "/replica_applies/0/response/replica/node",
                        "/replica_acks/0/replica/node",
                    ] {
                        assert_eq!(*path.pointer(target).unwrap(), expected_backup);
                        *path.pointer_mut(target).unwrap() = json!(node);
                    }
                    *line = format!("{header} {path}");
                }
                let report = fixture.report_with_nodes(true, nodes);
                assert_eq!(
                    report["complete"],
                    forged.is_none(),
                    "writer={writer} forged={forged:?}: {}",
                    report["errors"]
                );
            }
        }
    }

    #[test]
    fn plan027_b32_fix2_admission_refusal_completeness() {
        for (reason, wire, sdk) in [
            (
                "owner_draining",
                StableErrorCode::StableErrorUnavailable,
                "Unavailable",
            ),
            (
                "owner_saturated",
                StableErrorCode::StableErrorQuotaExceeded,
                "QuotaExceeded",
            ),
            (
                "write_input_too_large",
                StableErrorCode::StableErrorQuotaExceeded,
                "QuotaExceeded",
            ),
        ] {
            let mut fixture = refused_forward(Some(("call_epoch_behind", 5, Some(6))));
            let decision = fixture.hop("route_refused");
            let payload = json!({"stage":"admission_refused", "reason":reason, "call_epoch":5});
            fixture.logs[decision].1 =
                format!("HYDRACACHE_M3_OWNER_CALL {} {payload}", "9c".repeat(32));
            let reply_line = fixture
                .logs
                .iter_mut()
                .find(|(_, line)| line.starts_with(REPLY_PREFIX))
                .unwrap();
            reply_line.1 = format!(
                "{REPLY_PREFIX}75101 7 {}",
                json!(reply(ReplyKind::None, Some(wire as i32), None))
            );
            fixture.sdk_refusal = Some((sdk, true));
            let report = fixture.report(true);
            assert_eq!(report["complete"], true, "{reason}: {}", report["errors"]);
            assert_eq!(report["run_passed"], false);
            let lost = fixture.logs.remove(decision);
            fixture.reject("missing_forward_route_decision");
            fixture.logs.insert(decision, lost);
            fixture.logs.insert(
                decision + 1,
                refused_forward(None)
                    .logs
                    .into_iter()
                    .find(|(_, line)| line.starts_with(PUT_PATH_PREFIX))
                    .unwrap(),
            );
            fixture.reject("execution_after_forward_route_refusal");
        }
        let mut fixture = refused_forward(None);
        fixture
            .logs
            .retain(|(_, line)| !line.starts_with(PUT_PATH_PREFIX));
        fixture.reject("missing_put_path");
    }

    #[test]
    fn plan027_b32_accepts_forwarded_effect_after_leader_removal() {
        let row = proposed_server_row("EffectAfterLeaderRemoved");
        let mut path = captured_path(&row).unwrap();
        let reads = captured_owner_rows(&row, &path);
        let roles = &path.replication.as_ref().unwrap().roles;
        let nodes = [1, roles.owner.node, roles.backups[0].node];
        path.direct_route_epoch = None;
        let mut fixture = forwarded_fixture(0);
        fixture.push_call(1, path, reads, b"first");
        let report = fixture.report_with_nodes(true, Some(nodes));
        assert_eq!(report["errors"], json!([]));
        assert_eq!(report["forwarded_puts"], 1);
    }

    #[test]
    fn plan027_b32_accepts_route_refusal_before_install() {
        let mut events = success_events();
        events.truncate(6);
        events.push(event("prepare", "forwarded_route_refused", None));
        events.push(event("decision", "before_apply", None));
        let mut path = path(Some((3, 5)), events);
        path.forwarded_epoch = Some(4);
        assert_eq!(
            validate_put_path(&path, Some(Outcome::Completed), false),
            Ok(("before_apply", ("prepare", "forwarded_route_refused")))
        );
        path.events.last_mut().unwrap().outcome = "success".into();
        assert_eq!(
            validate_put_path(&path, Some(Outcome::Completed), false),
            Err("unexplained_put_decision")
        );
        path.events.last_mut().unwrap().outcome = "before_apply".into();
        path.forwarded_epoch = None;
        assert_eq!(
            validate_put_path(&path, Some(Outcome::Completed), false),
            Err("invalid_put_path_order")
        );
    }

    #[test]
    fn plan027_b32_refuses_ambiguous_fingerprint_and_invocation() {
        let mut fixture = forwarded_fixture(1);
        let sent = fixture.logs[fixture.hop("sent")].clone();
        fixture
            .logs
            .push((sent.0, sent.1.replace("75101", "75102")));
        fixture.reject("ambiguous_forward_fingerprint");

        let mut fixture = forwarded_fixture(1);
        let (slot, sent) = &fixture.logs[fixture.hop("sent")];
        fixture.logs.push((
            *slot,
            sent.replace(&format!("{:064x}", 1), &format!("{:064x}", 2)),
        ));
        fixture.reject("ambiguous_forward_invocation");
    }

    #[test]
    fn plan027_b32_refuses_repeated_hops_and_unmatched_fingerprints() {
        for stage in ["received", "owner_reply", "ingress_reply"] {
            let mut fixture = forwarded_fixture(1);
            fixture.logs.push(fixture.logs[fixture.hop(stage)].clone());
            fixture.reject("repeated_forward_hop");
        }
        let mut fixture = forwarded_fixture(1);
        let received = fixture.hop("received");
        fixture.logs[received].1 = fixture.logs[received]
            .1
            .replace(&format!("{:064x}", 1), &format!("{:064x}", 2));
        fixture.reject("unmatched_forward_fingerprint");
    }

    #[test]
    fn plan027_b32_refuses_missing_or_mismatched_response() {
        for (stage, error) in [
            ("received", "missing_forward_receive"),
            ("owner_reply", "missing_forward_owner_reply"),
            ("ingress_reply", "missing_forward_ingress_reply"),
        ] {
            let mut fixture = forwarded_fixture(1);
            fixture.logs.remove(fixture.hop(stage));
            fixture.reject(error);
        }
        let mut fixture = forwarded_fixture(1);
        let received = fixture.hop("ingress_reply");
        fixture.logs[received].1 = fixture.logs[received].1.replace("stored", "refused");
        fixture.reject("forward_reply_mismatch");
    }

    #[test]
    fn plan027_b32_refuses_substituted_writer_or_placement() {
        let mut fixture = forwarded_fixture(2);
        let returned = fixture.hop("ingress_reply");
        fixture.logs[returned].1 = fixture.logs[returned].1.replace("75101", "75102");
        fixture.reject("wrong_forward_roles");

        let mut fixture = forwarded_fixture(1);
        let received = fixture.hop("received");
        fixture.logs[received].0 = 0;
        fixture.reject("wrong_forward_roles");
        fixture.logs[received].0 = 1;
        fixture.logs[received].1 = fixture.logs[received]
            .1
            .replace("\"epoch\":5", "\"epoch\":6");
        fixture.reject("invalid_forward_route");

        let mut fixture = forwarded_fixture(1);
        fixture.attempts[0].2 = crate::hex_digest(&sha2::Sha256::digest(b"m3-writer-2-1"));
        fixture.reject("wrong_forward_value");
    }

    #[test]
    fn plan027_b32_refuses_out_of_order_lines_within_either_process() {
        for (first, second) in [("sent", "ingress_reply"), ("received", "owner_reply")] {
            let mut fixture = forwarded_fixture(1);
            let (from, to) = (fixture.hop(first), fixture.hop(second));
            fixture.logs.swap(from, to);
            fixture.reject("invalid_forward_trace_order");
        }
    }

    #[test]
    fn plan027_b32_requires_one_raft_effect_after_read_index() {
        let mut fixture = forwarded_fixture(1);
        let prefix: confirmation::Prefix = serde_json::from_value(json!({
            "partition":149, "epoch":5, "version":1, "previous":vec![0; 32], "digest":vec![1; 32],
        }))
        .unwrap();
        fixture.logs.extend(effect_log(2, 2, 19, 3, prefix, None));
        fixture.reject("invalid_forward_effect");
        fixture.logs.retain(|(_, line)| {
            !line.starts_with("HYDRACACHE_M3_EPOCH") && !line.starts_with("HYDRACACHE_M3_PUT_RAFT")
        });
        fixture.reject("invalid_forward_effect");
        fixture.logs.extend(effect_log(1, 1, 17, 3, prefix, None));
        fixture.reject("invalid_forward_effect");
    }

    #[test]
    fn plan027_b32_requires_forwarding_in_forward_writer_mode() {
        forwarded_fixture(0).reject("no_forwarded_puts");
        let report = super::reconcile(
            capture(0),
            CALLS,
            two_writers(),
            Vec::new(),
            None,
            CLEAN_BACKUPS,
            true,
        );
        assert_eq!(report["complete"], false);
        assert_eq!(report["errors"][0]["error"], "missing_forward_hop");
        let report = forwarded_fixture(1).report(false);
        assert_eq!(report["complete"], false);
        assert_eq!(report["errors"][0]["error"], "unexpected_forward_hop");
    }

    fn continued_rows(reinstall: bool) -> OwnerRecords {
        let mut records = two_writers();
        let row = records.get_mut(&(writer_generation(1), 7)).unwrap();
        let path = &mut row.put_path[0].record;
        let epoch = if reinstall { 6 } else { 5 };
        let configuration = if reinstall { 2 } else { 18 };
        let roles =
            json!({"owner":{"node":1, "generation":1},"backups":[{"node":2, "generation":2}]});
        let installed = json!({
            "partition":149, "epoch":5, "version":1, "previous":vec![0; 32], "digest":vec![3; 32],
        });
        let mut next = installed.clone();
        if reinstall {
            next["epoch"] = json!(epoch);
            next["digest"] = json!(vec![4; 32]);
        }
        let backup = &roles["backups"][0];
        let context = "000000000000000000000000000000a0";
        let applied = 20;
        let configuration_cut = Authority {
            configuration_index: configuration,
            ..authority(1, epoch)
        };
        let mut read = owner_rows(1, context);
        read[0].event = serde_json::from_value(json!({
            "stage":"entered", "continuation_of":CONTEXT_ONE, "attempt":1,
        }))
        .unwrap();
        read[1].event = Event::Issued {
            installed_put: None,
            initial_put: None,
            context: context.to_owned(),
            authority: configuration_cut,
        };
        if let Event::Finished {
            index,
            retired_authority,
            ..
        } = &mut read[2].event
        {
            *index = Some(19);
            *retired_authority = Some(configuration_cut);
        }
        for record in &mut read {
            record.line += row.owner.len();
        }
        row.owner.extend(read);
        path.events[15].outcome = "refused".to_owned();
        path.events[15].epoch = Some(epoch);
        path.events.truncate(16);
        let mut refusal = fence_refusal(reinstall, false, false);
        refusal.configuration_changed = !reinstall;
        path.fence_refusal = Some(refusal);
        let start = if reinstall { "reinstall" } else { "retain" };
        let mut steps = vec![
            ("continuation", start, None),
            ("continuation", "coverage_exact", None),
        ];
        if reinstall {
            steps.extend([
                ("continuation", "flush_started", None),
                ("continuation", "durable", None),
            ]);
        }
        steps.extend([
            ("continuation", "ready", None),
            ("backup", "started", None),
            ("backup", "confirmed", None),
            ("proposal", "started", None),
            ("proposal", "admitted", Some((3, epoch))),
            ("certificate", "waiting", None),
            ("certificate", "observed", Some((3, epoch))),
            ("decision", "success", None),
        ]);
        path.events
            .extend(steps.into_iter().map(|(stage, outcome, authority)| {
                serde_json::from_value::<PutEvent>(event(stage, outcome, authority)).unwrap()
            }));
        path.continuations.push(serde_json::from_value(json!({
            "attempt":1, "image":1, "installed":installed, "prior":null,
            "configuration_before":2, "epoch":epoch, "configuration_index":configuration,
            "candidate_index":18, "invalidated":null,"last_transition_index":if reinstall { 18 } else { 0 }, "roles":roles,
            "previous_acks":[{"version":2, "replica":backup,"prefix":installed}],
            "probes":[{"slot":0,"response":{"echo":{
                "target":backup,"epoch":epoch,"partition":149,"required":null,"wave":null,
            }}}],
            "context":context,"proof_index":19,"local_image_exact":true,
            "prepared":{
                "term":3,"epoch":epoch,"leader":1,"configuration_index":configuration,
                "applied":applied,"commit":applied,"continuous":true,"no_own_task":true,
                "admitted":true,"scope_matches":true,"roles":roles,"prefix":next,"remaining_ns":100_000,
            },
            "durable":reinstall,
        })).unwrap());
        path.replica_acks =
            serde_json::from_value(json!([{"version":2,"replica":backup,"prefix":next}])).unwrap();
        path.replica_applies = [installed.clone(), next.clone()]
            .into_iter()
            .enumerate()
            .map(|(number, prefix)| {
                let ack = json!({"version":2,"replica":backup,"prefix":prefix});
                serde_json::from_value(
                    json!({"attempt":number,"slot":0,"expected":ack,"response":ack}),
                )
                .unwrap()
            })
            .collect();
        path.decision_remaining_ns = Some(100_000);
        path.continuity = Some(json!({
            "phase":"applied","effect_index":21,"proposal":{
                "prefix":next,"prior":null,"entered":true,"result":"submitted",
                "proof_context":160_u128.to_be_bytes(),
                "cut":{"node":1,"configuration_index":configuration,"epoch":epoch,"term":3,"leader":1,"applied":applied,"commit":applied},
            },
        }));
        row.put_path[0].line = row.owner.len() + 1;
        row.reply[0].line = row.owner.len() + 2;
        records
    }

    fn catching_up_rows() -> OwnerRecords {
        let mut rows = two_writers();
        let path = &mut confirmation_call(&mut rows).put_path[0].record;
        let target = json!({"node":2, "generation":2});
        let prefix = json!({
            "partition":149, "epoch":5, "version":1, "previous":vec![0; 32], "digest":vec![3; 32],
        });
        let ack = json!({"version":2, "replica":target, "prefix":prefix});
        let roles = json!({"owner":{"node":1, "generation":1},"backups":[target]});
        path.replication = Some(
            serde_json::from_value(json!({
                "prefix":prefix, "prior":null, "roles":roles, "configuration_index":2,
            }))
            .unwrap(),
        );
        let probe = |epoch, started, finished, exact| {
            json!({
                "slot":0,
                "request":{
                    "target":target, "partition":149, "epoch":epoch, "required":null, "wave":null,
                    "started_remaining_ns":started, "finished_remaining_ns":finished,
                },
                "response":if exact {
                    json!({"echo":{"target":target,"epoch":epoch,"partition":149,"required":null,"wave":null}})
                } else {
                    json!("call")
                },
            })
        };
        let failed = json!({
            "attempt":0, "slot":0, "expected":ack, "response":null, "error":"call",
            "recovery":{
                "configuration_index":2, "context":CONTEXT_ONE, "basis":"previous_prefix",
                "probes":[
                    probe(4, 99_000_000, 98_000_000, true),
                    probe(5, 93_000_000, 92_000_000, false),
                    probe(5, 87_000_000, 86_000_000, true),
                ],
                "image_checked_remaining_ns":85_000_000,
            },
        });
        path.replica_applies = serde_json::from_value(json!([
            failed, {"attempt":0,"slot":0,"expected":ack,"response":ack},
        ]))
        .unwrap();
        path.replica_acks = serde_json::from_value(json!([ack])).unwrap();
        let position = path
            .events
            .iter()
            .position(|event| event.step() == ("backup", "started"))
            .unwrap();
        let parse = |value| serde_json::from_value::<PutEvent>(value).unwrap();
        path.events
            .insert(position, parse(event("backup", "started", None)));
        path.events
            .insert(position + 1, parse(event("backup", "failed", None)));
        for (index, item) in path.events.iter_mut().enumerate() {
            item.remaining_us = if index <= position + 1 {
                100_000
            } else {
                84_000
            };
        }
        path.decision_remaining_ns = Some(84_000_000);
        path.continuity = Some(json!({
            "phase":"applied","effect_index":18,
            "registration":{
                "result":"registered","partition":149,"prior":null,
                "owner":roles["owner"],"backups":roles["backups"],
            },
            "proposal":{
                "prefix":prefix,"prior":null,"entered":true,"result":"submitted",
                "proof_context":u128::from_str_radix(CONTEXT_ONE, 16).unwrap().to_be_bytes(),
                "cut":{"node":1,"configuration_index":2,"epoch":5,"term":3,"leader":1,"applied":17,"commit":17},
            },
        }));
        rows
    }

    #[test]
    fn plan027_m3_ordinary_writer_does_not_need_a_tracked_proposal() {
        let mut rows = catching_up_rows();
        let path = &mut confirmation_call(&mut rows).put_path[0].record;
        path.continuity = None;
        let failed = path
            .events
            .iter()
            .position(|event| event.step() == ("backup", "failed"))
            .unwrap();
        path.events.drain(failed - 1..=failed);
        path.replica_applies.remove(0);
        path.replica_applies[0].expected.version = 1;
        path.replica_applies[0].response.as_mut().unwrap().version = 1;
        path.replica_acks[0].version = 1;
        let report = reconcile(capture(0), CALLS, rows, Vec::new());
        assert_eq!(report["complete"], true, "{report}");
    }

    #[test]
    fn plan027_m3_catchup_success_requires_a_timely_certified_effect() {
        let report = reconcile(capture(0), CALLS, catching_up_rows(), Vec::new());
        assert_eq!(report["complete"], true, "{report}");
        assert_timely_certified_catchup("CatchupApply");
        assert_timely_certified_catchup("CatchupSameEpoch");
    }

    #[test]
    fn plan027_m3_readiness_catchup_requires_a_timely_certified_effect() {
        assert_timely_certified_catchup("CatchupPinned");
    }

    fn assert_timely_certified_catchup(case: &str) {
        let captured = catchup_server_row(case);
        assert_eq!(replay_server_row(&captured), Ok(()));
        let results = ["deadline", "digest", "context", "effect"].map(|field| {
            let mut row = captured.clone();
            let path = &mut row["path"];
            let reason = match field {
                "deadline" => {
                    path["decision_remaining_ns"] = json!(0);
                    "invalid_continuation_ack_or_deadline"
                }
                "digest" => {
                    let byte = &mut path["continuity"]["proposal"]["prefix"]["digest"][0];
                    *byte = json!(byte.as_u64().unwrap() ^ 1);
                    "invalid_continuation_effect"
                }
                "context" => {
                    let byte = &mut path["continuity"]["proposal"]["proof_context"][0];
                    *byte = json!(byte.as_u64().unwrap() ^ 1);
                    "invalid_continuation_effect"
                }
                "effect" => {
                    path["continuity"]["effect_index"] =
                        path["continuity"]["proposal"]["cut"]["applied"].clone();
                    "invalid_continuation_effect"
                }
                _ => unreachable!(),
            };
            (field, replay_server_row(&row), Err(reason))
        });
        assert!(
            results
                .iter()
                .all(|(_, actual, expected)| actual == expected),
            "{results:?}"
        );
    }

    #[test]
    fn plan027_m3_short_replica_roster_is_a_diagnostic() {
        for (backups, listed) in [(1, 0), (2, 0), (2, 1)] {
            let mut records = catching_up_rows();
            let rows = confirmation_call(&mut records);
            let path = &mut rows.put_path[0].record;
            let probe = &path.replica_applies[0].recovery.as_ref().unwrap().probes[0];
            let mut probe = json!(probe);
            probe["request"]["epoch"] = json!(5);
            probe["request"]["started_remaining_ns"] = json!(100_000_000);
            probe["request"]["finished_remaining_ns"] = json!(100_000_000);
            probe["response"]["echo"]["epoch"] = json!(5);
            path.readiness_probes
                .push(serde_json::from_value(probe).unwrap());
            path.replication
                .as_mut()
                .unwrap()
                .roles
                .backups
                .truncate(listed);
            assert_eq!(
                validate_server(CALLS[0], rows, None, backups),
                Err("invalid_replication_cut"),
                "{listed} of {backups} backups"
            );
        }
    }

    #[test]
    fn plan027_m3_replica_retry_validates_same_slot_and_fresh_coverage() {
        let report = reconcile(capture(0), CALLS, catching_up_rows(), Vec::new());
        assert_eq!(report["complete"], true, "{report}");
        for (field, reason) in [
            ("previous_epoch", "invalid_replica_recovery_basis"),
            ("configuration", "invalid_replica_recovery_authority"),
            ("context", "invalid_replica_recovery_authority"),
            ("slot", "invalid_backup_probe_cut"),
            ("wire_version", "invalid_replica_apply"),
            ("deadline", "invalid_backup_probe_deadline"),
            ("pause", "invalid_backup_probe_retry"),
            ("current_epoch", "invalid_replica_recovery_image"),
            ("image", "invalid_replica_apply_retry"),
            ("apply", "invalid_replica_apply_count"),
            ("ack", "invalid_replica_apply_ack"),
            ("decode", "invalid_replica_apply_outcome"),
        ] {
            let mut rows = catching_up_rows();
            let path = &mut confirmation_call(&mut rows).put_path[0].record;
            let recovery = path.replica_applies[0].recovery.as_mut().unwrap();
            match field {
                "previous_epoch" => {
                    recovery.probes.remove(0);
                }
                "configuration" => recovery.configuration_index += 1,
                "context" => recovery.context = CONTEXT_TWO.to_owned(),
                "slot" => recovery.probes[2].slot += 1,
                "wire_version" => path.replica_applies[0].expected.version = 1,
                "deadline" => {
                    recovery.probes[2]
                        .request
                        .as_mut()
                        .unwrap()
                        .finished_remaining_ns = Some(0)
                }
                "pause" => {
                    recovery.probes[2]
                        .request
                        .as_mut()
                        .unwrap()
                        .started_remaining_ns += 1
                }
                "current_epoch" => {
                    recovery.probes.pop();
                }
                "image" => recovery.image_checked_remaining_ns = None,
                "apply" => {
                    path.replica_applies.pop();
                }
                "ack" => path.replica_acks.push(path.replica_acks[0].clone()),
                "decode" => path.replica_applies[0].error = Some(ApplyError::Decode),
                _ => unreachable!(),
            }
            confirmation_error(rows, reason);
        }
    }

    #[test]
    fn plan027_m3_replica_retry_without_basis_requires_a_fresh_exact_probe() {
        let captured = catchup_server_row("CatchupRepeatedApply");
        assert_eq!(replay_successful_server_row(&captured, 1), Ok(()));
        for (field, reason) in [
            ("no fresh probe", "invalid_replica_apply_retry"),
            ("previous epoch", "invalid_backup_probe_cut"),
            ("no pause", "invalid_backup_probe_retry"),
            ("no time remaining", "invalid_backup_probe_deadline"),
            ("no image", "invalid_replica_apply_retry"),
            ("explicit null", "invalid_replica_recovery_basis"),
            ("orphan basis time", "invalid_replica_recovery_basis"),
        ] {
            let mut row = captured.clone();
            let path = &mut row["path"];
            let failed_at = path["events"]
                .as_array()
                .unwrap()
                .iter()
                .filter(|event| event["stage"] == "backup" && event["outcome"] == "failed")
                .nth(1)
                .unwrap()["remaining_us"]
                .as_u64()
                .unwrap();
            let recovery = &mut path["replica_applies"][1]["recovery"];
            assert!(recovery.get("basis").is_none());
            assert!(recovery.get("basis_remaining_ns").is_none());
            let probe = &mut recovery["probes"][0];
            match field {
                "no fresh probe" => {
                    recovery["probes"] = json!([]);
                    recovery["image_checked_remaining_ns"] = Value::Null;
                }
                "previous epoch" => {
                    let old = json!(probe["request"]["epoch"].as_u64().unwrap() - 1);
                    probe["request"]["epoch"] = old.clone();
                    probe["response"]["echo"]["epoch"] = old;
                }
                "no pause" => probe["request"]["started_remaining_ns"] = json!(failed_at * 1000),
                "no time remaining" => probe["request"]["finished_remaining_ns"] = json!(0),
                "no image" => recovery["image_checked_remaining_ns"] = Value::Null,
                "explicit null" => recovery["basis"] = Value::Null,
                "orphan basis time" => recovery["basis_remaining_ns"] = json!(failed_at * 1000),
                _ => unreachable!(),
            }
            assert_eq!(
                replay_successful_server_row(&row, 1),
                Err(reason),
                "{field}"
            );
        }
    }

    #[test]
    fn plan027_owner_continuation_validates_both_paths_and_rejects_corruption() {
        for reinstall in [false, true] {
            let report = reconcile(capture(0), CALLS, continued_rows(reinstall), Vec::new());
            assert_eq!(report["complete"], true, "{report}");
        }
        for (field, reason) in [
            ("ack", "invalid_continuation_apply_ack"),
            ("echoed_ack", "invalid_continuation_apply_ack"),
            ("coverage", "invalid_continuation_coverage"),
            ("proof", "invalid_continuation_read"),
            ("version", "invalid_continuation_install"),
            ("flush", "invalid_continuation_ack_or_deadline"),
            ("effect", "invalid_continuation_effect"),
            ("deadline", "invalid_continuation_ack_or_deadline"),
        ] {
            let mut rows = continued_rows(true);
            let path = &mut confirmation_call(&mut rows).put_path[0].record;
            let continuation = &mut path.continuations[0];
            match field {
                "ack" => path.replica_acks[0].prefix = continuation.installed,
                "echoed_ack" => {
                    path.replica_applies[1].response.as_mut().unwrap().prefix =
                        continuation.installed
                }
                "coverage" => continuation.probes[0].response = Some(ProbeResponse::Error),
                "proof" => continuation.proof_index = Some(17),
                "version" => continuation.prepared.as_mut().unwrap().prefix.version += 1,
                "flush" => continuation.durable = false,
                "effect" => path.continuity.as_mut().unwrap()["effect_index"] = json!(20),
                "deadline" => path.decision_remaining_ns = Some(0),
                _ => unreachable!(),
            }
            confirmation_error(rows, reason);
        }
    }

    #[test]
    fn plan027_owner_continuation_validates_a_refused_backup() {
        for (field, reason) in [
            ("none", ""),
            ("ack", "invalid_continuation_ack"),
            ("refusal", "invalid_continuation_refusal"),
            ("mismatch", "invalid_put_path_order"),
            ("wrong_reply", "invalid_continuation_apply_outcome"),
        ] {
            let mut rows = continued_rows(true);
            let path = &mut confirmation_call(&mut rows).put_path[0].record;
            let position = path
                .events
                .iter()
                .position(|event| event.step() == ("backup", "confirmed"))
                .unwrap();
            path.events.drain(position + 1..position + 3);
            path.events[position].outcome = "failed".to_owned();
            let acks = std::mem::take(&mut path.continuations[0].previous_acks);
            path.replica_applies[0].response = None;
            match field {
                "none" => {
                    let report = reconcile(capture(0), CALLS, rows, Vec::new());
                    assert_eq!(report["complete"], true, "{report}");
                    continue;
                }
                "ack" => path.continuations[0].previous_acks = acks,
                "refusal" => path.fence_refusal = None,
                "wrong_reply" => {
                    let mut reply = path.replica_applies[0].expected.clone();
                    reply.replica.generation += 1;
                    path.replica_applies[0].response = Some(reply);
                }
                "mismatch" => path.events[position].outcome = "mismatch".to_owned(),
                _ => unreachable!(),
            }
            confirmation_error(rows, reason);
        }
    }

    fn captured_owner_node(path: &PutPath) -> Option<u64> {
        // The in-memory cluster uses sequential Raft node IDs. The value
        // transport still reports the production node ID derived from the member.
        path.replication
            .as_ref()
            .map(|cut| cut.roles.owner.node)
            .or_else(|| {
                path.continuations
                    .first()
                    .map(|attempt| attempt.roles.owner.node)
            })
            .or_else(|| {
                path.confirmations
                    .first()
                    .map(|attempt| attempt.original_roles.owner.node)
            })
    }

    fn captured_path(row: &Value) -> Result<PutPath, &'static str> {
        let mut path: PutPath = serde_json::from_value(row["path"].clone()).unwrap();
        let reported_node = captured_owner_node(&path);
        let raw_owner = row["reads"]
            .as_array()
            .unwrap()
            .iter()
            .find_map(|event| event["authority"]["node"].as_u64());
        if let (Some(reported), Some(raw), Some(node)) = (
            reported_node,
            raw_owner,
            path.continuity
                .as_mut()
                .and_then(|watch| watch.pointer_mut("/revocation/cut/node")),
        ) {
            if node.as_u64() == Some(raw) {
                *node = json!(reported);
            }
        }
        if let (Some(node), Some(cut)) = (
            reported_node,
            path.continuity
                .as_mut()
                .and_then(|watch| watch.pointer_mut("/proposal/cut")),
        ) {
            if raw_owner.is_none() || cut["node"].as_u64() != raw_owner {
                return Err("invalid_continuation_effect");
            }
            cut["node"] = json!(node);
            let watch = path.continuity.as_mut().unwrap();
            if let Some(effect) = watch.get_mut("effect_cut") {
                if effect["node"].as_u64() != raw_owner {
                    return Err("invalid_confirmation_authority_history");
                }
                effect["node"] = json!(node);
            }
            if let Some(changes) = watch
                .get_mut("authority_changes")
                .and_then(Value::as_array_mut)
            {
                for change in changes {
                    if change["cut"]["node"].as_u64() != raw_owner {
                        return Err("invalid_confirmation_authority_history");
                    }
                    change["cut"]["node"] = json!(node);
                }
            }
        }
        Ok(path)
    }

    fn captured_owner_rows(row: &Value, path: &PutPath) -> Vec<OwnerRow> {
        let reported_node = captured_owner_node(path);
        row["reads"]
            .as_array()
            .unwrap()
            .iter()
            .enumerate()
            .map(|(i, event)| {
                let mut event = event.clone();
                if let Some(node) = reported_node {
                    for authority in ["authority", "retired_authority"] {
                        if event[authority].is_object() {
                            event[authority]["node"] = json!(node);
                        }
                    }
                }
                OwnerRow {
                    member_slot: 1,
                    line: i + 1,
                    event: serde_json::from_value(event).unwrap(),
                }
            })
            .collect()
    }

    fn replay_successful_server_row(row: &Value, backups: usize) -> Result<(), &'static str> {
        replay_successful_server_decision(row, backups, "applied")
    }

    fn replay_successful_server_decision(
        row: &Value,
        backups: usize,
        sdk_outcome: &'static str,
    ) -> Result<(), &'static str> {
        replay_captured_reply(row, backups, sdk_outcome, None)
    }

    fn replay_captured_reply(
        row: &Value,
        backups: usize,
        sdk_outcome: &'static str,
        error: Option<StableErrorCode>,
    ) -> Result<(), &'static str> {
        replay_captured_reply_with_history(row, backups, sdk_outcome, error, false)
    }

    fn replay_captured_reply_with_history(
        row: &Value,
        backups: usize,
        sdk_outcome: &'static str,
        error: Option<StableErrorCode>,
        history_v1: bool,
    ) -> Result<(), &'static str> {
        let path = captured_path(row)?;
        let owner = captured_owner_rows(row, &path);
        let mut writer = attempt(1, sdk_outcome);
        use sha2::{Digest, Sha256};
        let value: &[u8] = match row["case"].as_str() {
            Some(
                "InitialThenPredecessor"
                | "InitialThenPredecessorDeadline"
                | "InitialThenPredecessorCoverageRefused",
            ) => b"second",
            _ => b"first",
        };
        let expected = crate::hex_digest(&Sha256::digest(value));
        if uses_observed_initial(&path, &owner) {
            writer.value_sha256 = Some(&expected);
        }
        writer.partition = path.replication.as_ref().map_or_else(
            || {
                row["path"]["continuity"]["registration"]["partition"]
                    .as_u64()
                    .unwrap() as u32
            },
            |cut| cut.prefix.partition,
        );
        if sdk_outcome == "sdk_error" {
            writer.error_code = Some(if error == Some(StableErrorCode::StableErrorUnavailable) {
                "Unavailable"
            } else {
                "DeadlineExceeded"
            });
            writer.retry_advice = Some("Never");
        }
        let reply = error.map_or_else(
            || reply(ReplyKind::Mutation, Some(0), Some(true)),
            |error| reply(ReplyKind::None, Some(error as i32), None),
        );
        let rows = InvocationRows {
            forwarded: None,
            redelivery: Vec::new(),
            put_path: vec![ServerRow {
                member_slot: 1,
                line: owner.len() + 1,
                record: path,
            }],
            reply: vec![ServerRow {
                member_slot: 1,
                line: owner.len() + 2,
                record: reply,
            }],
            owner,
            history_v1,
            ..Default::default()
        };
        validate_server_history(writer, &rows, None, backups).map(drop)
    }

    fn initial_server_row(case: &str) -> Value {
        include_str!("../fixtures/imap_put_initial_refresh_rows.jsonl")
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .find(|row| row["case"] == case)
            .unwrap_or_else(|| panic!("missing {case}"))
    }

    #[test]
    fn plan027_b33_forwarded_observed_fence_proof_is_bound_to_call_epoch() {
        for case in ["InitialFenceConfiguration", "InitialFenceEpoch"] {
            let row = normalize_initial_row(&observed_initial_server_row(case)).unwrap();
            let mut path = captured_path(&row).unwrap();
            let owner = captured_owner_rows(&row, &path);
            let epoch = path.direct_route_epoch.take().unwrap();
            path.forwarded_epoch = Some(epoch);
            let mut fixture = ForwardFixture {
                logs: Vec::new(),
                attempts: Vec::new(),
                sdk_refusal: None,
            };
            fixture.push_call(1, path, owner, b"first");
            let report = fixture.report(true);
            assert_eq!(report["run_passed"], true, "{case}: {}", report["errors"]);

            let index = fixture.hop("put_entered");
            fixture.logs[index].1 = fixture.logs[index].1.replace(
                &format!("\"local_epoch\":{epoch}"),
                &format!("\"local_epoch\":{}", epoch + 1),
            );
            fixture.reject("invalid_forward_route_decision");
        }
    }

    fn forwarded_fence_fixture(row: &Value) -> ForwardFixture {
        let mut path = captured_path(row).unwrap();
        let owner = captured_owner_rows(row, &path);
        path.forwarded_epoch = path.direct_route_epoch.take();
        let mut fixture = ForwardFixture {
            logs: Vec::new(),
            attempts: Vec::new(),
            sdk_refusal: None,
        };
        fixture.push_call(1, path, owner, b"first");
        fixture
    }

    fn b33_forwarded_server_row(case: &str) -> Value {
        include_str!("../fixtures/imap_put_forwarded_b33_rows.jsonl")
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .find(|row| row["case"] == case)
            .unwrap_or_else(|| panic!("missing {case}"))
    }

    fn b33_captured_forward(row: &Value, value: &[u8]) -> ForwardFixture {
        let raft = row["raft"].as_array();
        let owner = row["path"]["continuity"]["registration"]["owner"]["node"].as_u64();
        let row = normalize_initial_row_for_owner(row, owner).unwrap();
        let registration = &row["path"]["continuity"]["registration"];
        let epoch = row["decision"]["call_epoch"]
            .as_u64()
            .or_else(|| registration["cut"]["epoch"].as_u64());
        let refused =
            row["path"]["events"].as_array().unwrap().last().unwrap()["outcome"] == "before_apply";
        let mut path = captured_path(&row).unwrap();
        path.forwarded_epoch = epoch;
        let reads = captured_owner_rows(&row, &path);
        let error = match row["error"].as_str() {
            Some("DeadlineExceeded") => Some("DeadlineExceeded"),
            Some("Unavailable") => Some("Unavailable"),
            Some(error) => panic!("unexpected captured reply {error}"),
            None => refused.then_some("Unavailable"),
        };
        let mut fixture = ForwardFixture {
            logs: Vec::new(),
            attempts: Vec::new(),
            sdk_refusal: error.map(|error| (error, true)),
        };
        fixture.push_call(1, path, reads, value);
        if let Some(waited) = row["decision"]["wait_count"].as_u64() {
            fixture.record_epoch_wait(u8::try_from(waited).unwrap());
        }
        if let Some(hop) = row["hop"].as_array() {
            assert_eq!(hop.len(), 5);
            for record in hop {
                let index = fixture.hop(record["stage"].as_str().unwrap());
                fixture.logs[index].1 = format!("HYDRACACHE_M3_OWNER_CALL {:064x} {record}", 1);
            }
        }
        if let Some(records) = raft {
            fixture.logs.retain(|(_, line)| {
                !line.starts_with("HYDRACACHE_M3_EPOCH ")
                    && !line.starts_with("HYDRACACHE_M3_PUT_RAFT ")
            });
            let registration = &row["path"]["continuity"]["registration"];
            let owner = registration["owner"]["node"].clone();
            let backup = registration["backups"][0]["node"].clone();
            for entry in records {
                let mut record = entry["row"].clone();
                record["run"] = json!("synthetic");
                let (tag, node) = match entry["tag"].as_str().unwrap() {
                    "epoch" => ("HYDRACACHE_M3_EPOCH", &mut record["node"]),
                    "effect" => ("HYDRACACHE_M3_PUT_RAFT", &mut record["data"]["node"]),
                    "registration" => {
                        ("HYDRACACHE_M3_PUT_RAFT", &mut record["data"]["cut"]["node"])
                    }
                    "epoch_transition" => (
                        "HYDRACACHE_M3_PUT_RAFT",
                        &mut record["data"][1]["cut"]["node"],
                    ),
                    kind => panic!("unexpected Raft fixture record {kind}"),
                };
                let slot = match node.as_u64().unwrap() {
                    2 => {
                        *node = owner.clone();
                        1
                    }
                    3 => {
                        *node = backup.clone();
                        2
                    }
                    node => panic!("unexpected fixture node {node}"),
                };
                fixture.logs.push((slot, format!("{tag} {record}")));
            }
        }
        fixture
    }

    #[test]
    fn plan027_b33_forwarded_predecessor_election_reconciles() {
        let row = b33_forwarded_server_row("ForwardedPredecessorElection");
        let normalized = normalize_initial_row(&row).unwrap();
        let path = captured_path(&normalized).unwrap();
        let reads = captured_owner_rows(&normalized, &path);
        let predecessor = path.predecessor_read.as_ref().unwrap().prefix;
        assert_eq!(path.replication.as_ref().unwrap().prior, Some(predecessor));
        assert_eq!(predecessor.version, 1);
        assert_eq!(path.replication.as_ref().unwrap().prefix.version, 2);
        assert!(path.initial_registration.is_none());
        assert!(row["path"]["continuity"]["fresh_install"].is_null());
        assert_eq!(
            row["path"]["continuity"]["authority_changes"]
                .as_array()
                .unwrap()
                .len(),
            2
        );
        let proof = path.predecessor_read.as_ref().unwrap().proof_index.unwrap();
        let initial = reads
            .iter()
            .find_map(|row| match row.event {
                Event::Finished { index, .. } => index,
                _ => None,
            })
            .unwrap();
        let effects = row["raft"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|entry| {
                entry["tag"] == "effect" && entry["row"]["data"]["after"] == json!(predecessor)
            })
            .collect::<Vec<_>>();
        assert_eq!(effects.len(), 2);
        assert!(effects.iter().all(|effect| {
            let index = effect["row"]["data"]["index"].as_u64().unwrap();
            initial < index && index <= proof
        }));
        let mut fixture = b33_captured_forward(&row, b"second");
        let report = fixture.report_with_seeds(true, None, &[predecessor]);
        assert_eq!(report["run_passed"], true, "{}", report["errors"]);

        fixture.change_path(|path| {
            path["continuity"]["authority_changes"][0]["previous"]["leader"] = json!(3);
        });
        let report = fixture.report_with_seeds(true, None, &[predecessor]);
        assert_eq!(report["complete"], false);
        assert!(
            report["errors"]
                .as_array()
                .unwrap()
                .iter()
                .any(|row| row["error"] == "invalid_initial_history"),
            "{report}"
        );
    }

    #[test]
    fn plan027_b33_forwarded_initial_epoch_summary_cannot_hide_transition() {
        let mut row =
            normalize_initial_row(&observed_initial_server_row("InitialFenceEpoch")).unwrap();
        row["path"]["continuity"]["last_epoch_transition"]["cut"]["epoch"] = json!(5);
        forwarded_fence_fixture(&row).reject("invalid_initial_history");
    }

    #[test]
    fn plan027_b33_forwarded_epoch_summary_checks_every_cut_field() {
        let row = normalize_initial_row(&observed_initial_server_row("InitialFenceEpoch")).unwrap();
        for (field, value) in [
            ("node", json!(1)),
            ("term", json!(2)),
            ("leader", json!(3)),
            ("epoch", json!(7)),
            ("configuration_index", json!(1)),
            ("applied", json!(7)),
            ("commit", json!(9)),
            ("index", json!(7)),
        ] {
            let mut damaged = row.clone();
            damaged["path"]["continuity"]["last_epoch_transition"]["cut"][field] = value;
            forwarded_fence_fixture(&damaged).reject("invalid_initial_history");
        }
        for (field, value) in [
            ("previous_epoch", json!(4)),
            ("entry_term", json!(2)),
            ("command", json!("prefix")),
            ("previous_phase", json!("applied")),
            ("phase", json!("applied")),
        ] {
            let mut damaged = row.clone();
            damaged["path"]["continuity"]["last_epoch_transition"][field] = value;
            forwarded_fence_fixture(&damaged).reject("invalid_initial_history");
        }
        let mut damaged = row;
        damaged["path"]["continuity"]["last_epoch_transition"] = Value::Null;
        forwarded_fence_fixture(&damaged).reject("invalid_initial_history");
    }

    #[test]
    fn plan027_b33_forwarded_initial_image_cannot_forge_applied_index() {
        let mut row =
            normalize_initial_row(&observed_initial_server_row("InitialFenceEpoch")).unwrap();
        row["path"]["continuity"]["fresh_install"]["cut"]["index"] = json!(7);
        forwarded_fence_fixture(&row).reject("invalid_observed_initial_read");
    }

    #[test]
    fn plan027_b33_forwarded_initial_image_checks_every_cut_field() {
        let row = normalize_initial_row(&observed_initial_server_row("InitialFenceEpoch")).unwrap();
        for (field, value) in [
            ("node", json!(1)),
            ("term", json!(2)),
            ("leader", json!(3)),
            ("epoch", json!(7)),
            ("configuration_index", json!(1)),
            ("applied", json!(7)),
            ("commit", json!(9)),
        ] {
            let mut damaged = row.clone();
            damaged["path"]["continuity"]["fresh_install"]["cut"][field] = value;
            forwarded_fence_fixture(&damaged).reject("invalid_observed_initial_read");
        }
    }

    #[test]
    fn plan027_b33_forwarded_epoch_summary_can_follow_install() {
        let row = b33_forwarded_server_row("ForwardedLaterEpoch");
        let watch = &row["path"]["continuity"];
        assert_eq!(watch["fresh_install"]["cut"]["epoch"], 4);
        assert_eq!(watch["last_epoch_transition"]["cut"]["epoch"], 5);
        let mut fixture = b33_captured_forward(&row, b"initial");
        let report = fixture.report(true);
        assert_eq!(report["run_passed"], true, "{}", report["errors"]);
        fixture.change_path(|path| {
            path["continuity"]["last_epoch_transition"] = Value::Null;
        });
        fixture.reject("invalid_initial_history");
    }

    #[test]
    fn plan027_b33_forwarded_wait_requires_complete_registration() {
        let mut fixture = forwarded_fixture(1);
        fixture.record_epoch_wait(1);
        fixture.change_path(|path| {
            path["continuity"] = json!({"registration": {
                "result":"registered", "initial_joint":false, "partition":149,
                "watch":123, "cut":{"epoch":5}
            }});
        });
        fixture.reject("invalid_initial_history");
    }

    #[test]
    fn plan027_b33_forwarded_wait_reconciles_server_schedules() {
        for case in [
            "WaitCatchUp",
            "WaitThenRefresh",
            "WaitRefusedBeforeIssue",
            "WaitInterleaved",
        ] {
            let row = b33_forwarded_server_row(case);
            let fixture = b33_captured_forward(&row, b"late view");
            let seeds: Vec<confirmation::Prefix> = if case == "WaitInterleaved" {
                vec![serde_json::from_value(row["path"]["replication"]["prior"].clone()).unwrap()]
            } else {
                Vec::new()
            };
            let report = fixture.report_with_seeds(true, None, &seeds);
            assert_eq!(report["complete"], true, "{case}: {}", report["errors"]);
            assert_eq!(
                report["run_passed"],
                case != "WaitRefusedBeforeIssue",
                "{case}: {}",
                report["errors"]
            );
        }
    }

    fn b33_interleaving_report(row: &Value) -> Value {
        let fixture = b33_captured_forward(row, b"x");
        let seed: Option<confirmation::Prefix> =
            serde_json::from_value(row["seed"].clone()).unwrap();
        fixture.report_with_seeds(true, None, seed.as_slice())
    }

    fn assert_b33_interleavings(rows: &str) {
        let failures: Vec<_> = rows
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .filter_map(|row| {
                let report = b33_interleaving_report(&row);
                let passed = row["error"].is_null();
                (report["complete"] != true || report["run_passed"] != passed).then(|| {
                    json!({"case": row["case"], "errors": report["errors"],
                        "complete": report["complete"], "run_passed": report["run_passed"]})
                })
            })
            .collect();
        assert!(failures.is_empty(), "{failures:#?}");
    }

    #[test]
    fn plan027_b33_forwarded_interleaving_reconciles_server_traces() {
        assert_b33_interleavings(include_str!(
            "../fixtures/imap_put_forwarded_b33_interleaving.jsonl"
        ));
    }

    #[test]
    fn plan027_b33_forwarded_interleaving_does_not_authorize_an_observed_read_in_joint() {
        let fixture = include_str!("../fixtures/imap_put_forwarded_b33_interleaving.jsonl");
        let mut row = fixture
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .find(|row| row["case"].as_str().unwrap().ends_with("-Joint-Complete"))
            .unwrap();
        let watch = &row["path"]["continuity"]["registration"];
        assert_eq!(watch["initial_joint"], true);
        assert!(row["reads"][1]["initial_put"].is_null());
        row["reads"][1]["initial_put"] = json!([
            watch["watch"],
            0,
            watch["cut"]["commit"],
            watch["cut"]["term"]
        ]);
        row["reads"][2]["put_generation"] = json!(0);
        let report = b33_interleaving_report(&row);
        assert_eq!(report["complete"], false);
        assert!(
            report["errors"]
                .as_array()
                .unwrap()
                .iter()
                .any(|row| row["error"] == "invalid_observed_initial_read"),
            "{report}"
        );
    }

    #[test]
    fn plan027_b33_forwarded_interleaving_preserves_observed_deadline_evidence() {
        let mut row = observed_initial_server_row("InitialRound3StableQuorum");
        assert_eq!(replay_initial_deadline(&row), Ok(()));
        row["reads"][1]["initial_put"] = Value::Null;
        row["reads"][2]["put_generation"] = Value::Null;
        assert_eq!(
            replay_initial_deadline(&row),
            Err("invalid_observed_initial_read")
        );
    }

    #[test]
    fn plan027_b33_forwarded_interleaving_bounds_predecessor_raft_effect() {
        let fixture = include_str!("../fixtures/imap_put_forwarded_b33_interleaving.jsonl");
        let mut row = fixture
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .find(|row| row["case"] == "TesterInterleavedPredecessor")
            .unwrap();
        let prefix = row["path"]["predecessor_read"]["prefix"].clone();
        let later = json!(row["path"]["certificate_cut"]["applied"].as_u64().unwrap() + 1);
        let witness = row["raft"].as_array_mut().unwrap();
        let old_index = witness
            .iter()
            .find(|entry| entry["row"]["data"]["proposal"] == prefix)
            .unwrap()["row"]["data"]["index"]
            .clone();
        for entry in witness {
            if entry["row"]["data"]["proposal"] == prefix {
                entry["row"]["data"]["index"] = later.clone();
            } else if entry["tag"] == "epoch" && entry["row"]["index"] == old_index {
                entry["row"]["index"] = later.clone();
            }
        }
        let report = b33_interleaving_report(&row);
        assert_eq!(report["complete"], false);
        assert!(
            report["errors"]
                .as_array()
                .unwrap()
                .iter()
                .any(|row| row["error"] == "invalid_forward_predecessor_effect"),
            "{report}"
        );
    }

    #[test]
    fn plan027_b33_forwarded_interleaving_binds_readiness_to_the_intervening_prefix() {
        let fixture = include_str!("../fixtures/imap_put_forwarded_b33_interleaving.jsonl");
        let mut row = fixture
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .find(|row| row["case"] == "Interleaving-true-Pinned-Predecessor")
            .unwrap();
        let path = &row["path"];
        assert_eq!(
            path["readiness_probes"][0]["request"]["required"],
            row["seed"]
        );
        assert_eq!(
            path["replication"]["prior"],
            path["predecessor_read"]["prefix"]
        );
        assert_ne!(path["replication"]["prior"], row["seed"]);
        assert_eq!(b33_interleaving_report(&row)["run_passed"], true);

        let predecessor = path["predecessor_read"]["prefix"].clone();
        row["path"]["readiness_probes"][0]["request"]["required"] = predecessor.clone();
        row["path"]["readiness_probes"][0]["response"]["echo"]["required"] = predecessor;
        let report = b33_interleaving_report(&row);
        assert_eq!(report["complete"], false);
        assert!(
            report["errors"]
                .as_array()
                .unwrap()
                .iter()
                .any(|row| row["error"] == "invalid_initial_history"),
            "{report}"
        );
    }

    #[test]
    fn plan027_b33_forwarded_predecessor_requires_complete_readiness() {
        let fixture = include_str!("../fixtures/imap_put_forwarded_b33_interleaving.jsonl");
        let row = fixture
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .find(|row| row["case"] == "Interleaving-true-Pinned-Predecessor")
            .unwrap();
        assert_eq!(b33_interleaving_report(&row)["run_passed"], true);

        let mut decode = row.clone();
        decode["path"]["readiness_probes"][0]["response"] = json!("decode");
        let mut echo = row.clone();
        let epoch = &mut echo["path"]["readiness_probes"][0]["response"]["echo"]["epoch"];
        *epoch = json!(epoch.as_u64().unwrap() + 1);
        for (case, row, error) in [
            ("decode", decode, "invalid_readiness_coverage"),
            ("echo", echo, "invalid_backup_probe_response"),
        ] {
            let report = b33_interleaving_report(&row);
            assert_eq!(report["complete"], false, "{case}: {report}");
            assert!(
                report["errors"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|row| row["error"] == error),
                "{case}: {report}"
            );
        }
    }

    #[test]
    fn plan027_b33_forwarded_interleaving_reconciles_capture_matrix() {
        if let Ok(path) = std::env::var("PLAN027_B33_INTERLEAVING_MATRIX") {
            let rows = std::fs::read_to_string(path).unwrap();
            assert_eq!(rows.lines().count(), 260);
            assert_b33_interleavings(&rows);
        }
    }

    #[test]
    fn plan027_b33_forwarded_wait_registration_is_bound_to_reads_and_witness() {
        let row = b33_forwarded_server_row("WaitCatchUp");
        for (field, value) in [
            ("/watch", json!(123)),
            ("/initial_joint", json!(true)),
            ("/cut/term", json!(2)),
            ("/cut/leader", json!(3)),
            ("/cut/applied", json!(5)),
            ("/cut/index", json!(5)),
            ("/cut/commit", json!(7)),
            ("/owner/generation", json!(2)),
            ("/backups/0/generation", json!(2)),
        ] {
            let mut fixture = b33_captured_forward(&row, b"late view");
            fixture.change_path(|path| {
                *path["continuity"]["registration"]
                    .pointer_mut(field)
                    .unwrap() = value;
            });
            let report = fixture.report(true);
            assert_eq!(report["complete"], false, "{field}");
        }

        let row = b33_forwarded_server_row("WaitRefusedBeforeIssue");
        for (field, value) in [("/watch", json!(123)), ("/owner/generation", json!(2))] {
            let mut refused = b33_captured_forward(&row, b"late view");
            refused.change_path(|path| {
                *path["continuity"]["registration"]
                    .pointer_mut(field)
                    .unwrap() = value;
            });
            refused.reject("invalid_forwarded_watch_witness");
        }

        let mut refreshed =
            b33_captured_forward(&b33_forwarded_server_row("WaitThenRefresh"), b"late view");
        // A different valid epoch command still contradicts the actual Raft record.
        refreshed.change_path(|path| {
            path["continuity"]["last_epoch_transition"]["command"] = json!("start");
        });
        refreshed.reject("invalid_forwarded_watch_witness");
    }

    #[test]
    fn plan027_b33_forwarded_initial_epoch_requires_unaffected_partition() {
        let mut row =
            normalize_initial_row(&observed_initial_server_row("InitialFenceEpoch")).unwrap();
        assert_eq!(
            forwarded_fence_fixture(&row).report(true)["run_passed"],
            true
        );
        row["path"]["continuity"]["last_epoch_transition"]["affects_partition"] = json!(true);
        forwarded_fence_fixture(&row).reject("invalid_initial_history");
    }

    #[test]
    fn plan027_b33_forwarded_initial_epoch_must_follow_registration() {
        let mut row =
            normalize_initial_row(&observed_initial_server_row("InitialFenceEpoch")).unwrap();
        assert_eq!(
            forwarded_fence_fixture(&row).report(true)["run_passed"],
            true
        );
        let watch = &mut row["path"]["continuity"];
        watch["initial_transitions"][0]["cut"]["index"] =
            watch["registration"]["cut"]["index"].clone();
        forwarded_fence_fixture(&row).reject("invalid_initial_history");
    }

    #[test]
    fn plan027_b33_forwarded_initial_image_matches_replication() {
        let mut row =
            normalize_initial_row(&observed_initial_server_row("InitialFenceEpoch")).unwrap();
        assert_eq!(
            forwarded_fence_fixture(&row).report(true)["run_passed"],
            true
        );
        let byte = &mut row["path"]["continuity"]["fresh_install"]["prefix"]["digest"][0];
        *byte = json!(byte.as_u64().unwrap() ^ 1);
        forwarded_fence_fixture(&row).reject("invalid_observed_initial_read");
    }

    #[test]
    fn plan027_b33_forwarded_wait_requires_registration_at_call_epoch() {
        let mut fixture = forwarded_fixture(1);
        assert_eq!(fixture.report(true)["run_passed"], true);
        fixture.record_epoch_wait(1);
        fixture.reject("invalid_forward_route");

        for case in [
            "InitialRound3StableInstall",
            "InitialFenceConfiguration",
            "InitialFenceEpoch",
        ] {
            let row = normalize_initial_row(&observed_initial_server_row(case)).unwrap();
            let mut fixture = forwarded_fence_fixture(&row);
            fixture.record_epoch_wait(1);
            assert_eq!(fixture.report(true)["run_passed"], true, "{case}");
        }
    }

    fn observed_initial_server_row(case: &str) -> Value {
        include_str!("../fixtures/imap_put_initial_wait_rows.jsonl")
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .find(|row| row["case"] == case)
            .unwrap_or_else(|| panic!("missing {case}"))
    }

    fn replay_initial_server_row(row: &Value) -> Result<(), &'static str> {
        replay_initial_server_decision(row, "applied")
    }

    fn election_server_row(case: &str) -> Value {
        let mut row = include_str!("../fixtures/imap_put_election_rows.jsonl")
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .find(|row| row["case"] == case)
            .unwrap_or_else(|| panic!("missing {case}"));
        let owner = row["reads"]
            .as_array()
            .unwrap()
            .iter()
            .find_map(|event| event["authority"]["node"].as_u64())
            .unwrap();
        let reported = row["path"]["replication"]["roles"]["owner"]["node"]
            .as_u64()
            .unwrap();
        translate_captured_leader(&mut row, owner, reported);
        row
    }

    fn translate_captured_leader(value: &mut Value, owner: u64, reported: u64) {
        match value {
            Value::Object(fields) => {
                if let Some(leader) = fields
                    .get_mut("leader")
                    .filter(|leader| leader.as_u64() == Some(owner))
                {
                    *leader = json!(reported);
                }
                for value in fields.values_mut() {
                    translate_captured_leader(value, owner, reported);
                }
            }
            Value::Array(values) => {
                for value in values {
                    translate_captured_leader(value, owner, reported);
                }
            }
            _ => {}
        }
    }

    #[test]
    fn plan027_m3_replays_applied_leader_changes() {
        for (case, backups) in [
            ("AppliedLeaderLeave", 2),
            ("AppliedLeaderRemoved", 1),
            ("AppliedTermOnly", 1),
            ("AppliedUncommittedTerm", 1),
            ("BeforeEffectAfterRefresh", 1),
            ("BeforeEffectTermOnly", 1),
            ("CancelledTransferAfterProof", 1),
            ("CancelledTransferDuringProbe", 1),
            ("ContinuationConfiguration", 1),
            ("ContinuationTermOnly", 1),
            ("LeaderGapAfterRefresh", 1),
            ("LeaderGapBeforeProposal", 1),
            ("LeaderGapThenConfiguration", 1),
            ("LeaderGapThenConfigurationAfterRefresh", 1),
            ("LeaderGapThenConfigurationBeforeRead", 1),
            ("LeaderRemovedBeforeRead", 1),
            ("OtherPutBeforeRead", 1),
            ("UnregisteredTermOnly", 1),
        ] {
            let row = election_server_row(case);
            for outcome in ["applied", "local_timeout"] {
                let result = if case.ends_with("AfterRefresh") {
                    replay_initial_server_decision(&row, outcome)
                } else {
                    replay_successful_server_decision(&row, backups, outcome)
                };
                assert_eq!(result, Ok(()), "{case} {outcome}");
            }
        }
    }

    #[test]
    fn plan027_6d_captured_confirmation_rejects_changed_attempts() {
        let captured = election_server_row("CancelledTransferAfterProof");
        let validate =
            |row: &Value| replay_captured_reply_with_history(row, 1, "applied", None, true);
        assert_eq!(validate(&captured), Ok(()));
        for (pointer, replacement, expected) in [
            (
                "/path/confirmations/1/acks/0/prefix/version",
                json!(99),
                "invalid_confirmation_ack",
            ),
            (
                "/path/confirmations/1/decision/configuration_index",
                json!(1),
                "confirmation_authority_mismatch",
            ),
            (
                "/path/confirmations/1/configuration_index",
                Value::Null,
                "history_missing_candidate_configuration",
            ),
            (
                "/path/confirmations/1/decision/remaining_ns",
                json!(0),
                "invalid_confirmation_deadline",
            ),
        ] {
            let mut altered = captured.clone();
            let field = altered.pointer_mut(pointer).unwrap();
            assert_ne!(*field, replacement);
            *field = replacement;
            assert_eq!(validate(&altered), Err(expected), "{pointer}");
        }
        let mut missing = captured.clone();
        missing["path"]["confirmations"]
            .as_array_mut()
            .unwrap()
            .remove(0);
        assert_eq!(validate(&missing), Err("invalid_confirmation_outcome"));

        let mut missing = captured.clone();
        assert_eq!(
            missing["reads"].as_array_mut().unwrap().pop().unwrap()["stage"],
            "finished"
        );
        assert_eq!(validate(&missing), Err("missing_confirmation_read"));

        let mut duplicate = captured;
        let context = duplicate["path"]["confirmations"][1]["context"].clone();
        assert_ne!(duplicate["reads"][4]["context"], context);
        duplicate["path"]["confirmations"][0]["context"] = context.clone();
        duplicate["reads"][4]["context"] = context.clone();
        duplicate["reads"][5]["context"] = context;
        assert_eq!(validate(&duplicate), Err("repeated_raft_context"));
    }

    #[test]
    fn plan027_m3_refuses_regressing_authority_cuts() {
        for (case, outcome) in [
            ("AppliedTermOnly", "observed"),
            ("AppliedUncommittedTerm", "epoch_changed_exact"),
        ] {
            let mut row = election_server_row(case);
            let event = row["path"]["events"]
                .as_array_mut()
                .unwrap()
                .iter_mut()
                .find(|event| event["outcome"] == outcome)
                .unwrap();
            event["term"] = json!(3);
            assert!(replay_successful_server_row(&row, 1).is_err());
            row["path"]["certificate_cut"]["term"] = json!(3);
            if outcome == "epoch_changed_exact" {
                let earlier = row["path"]["events"]
                    .as_array_mut()
                    .unwrap()
                    .iter_mut()
                    .find(|event| event["outcome"] == "term_changed")
                    .unwrap();
                earlier["term"] = json!(3);
            }
            assert_eq!(
                replay_successful_server_row(&row, 1),
                Err("invalid_certificate_cut")
            );
        }
    }

    #[test]
    fn plan027_m3_refuses_unordered_proposed_revocation() {
        for (case, field, value) in [
            ("BeforeEffectTermOnly", "revocation/cut/commit", 100),
            ("BeforeEffectTermOnly", "revocation/cut/index", 100),
            ("BeforeEffectTermOnly", "revocation/cut/node", 9),
            ("BeforeEffectTermOnly", "proposal/prefix/digest/0", 0),
            ("BeforeEffectTermOnly", "proposal/cut/commit", 6),
            ("BeforeEffectAfterRefresh", "revocation/cut/commit", 5),
            ("LeaderGapAfterRefresh", "revocation/cut/commit", 100),
            ("LeaderGapAfterRefresh", "revocation/cut/index", 100),
        ] {
            let mut row = election_server_row(case);
            let field = row["path"]["continuity"]
                .pointer_mut(&format!("/{field}"))
                .unwrap();
            assert_ne!(*field, json!(value), "{case}");
            *field = json!(value);
            let result = if case.ends_with("AfterRefresh") {
                replay_initial_server_row(&row)
            } else {
                replay_successful_server_row(&row, 1)
            };
            assert_eq!(result, Err("invalid_continuation_effect"), "{case} {value}");
        }
    }

    #[test]
    fn plan027_m3_discarded_watch_cannot_hide_a_proposal() {
        for (case, source) in [
            ("LeaderGapBeforeProposal", "BeforeEffectTermOnly"),
            ("LeaderGapThenConfiguration", "BeforeEffectTermOnly"),
            ("LeaderGapAfterRefresh", "BeforeEffectAfterRefresh"),
            (
                "LeaderGapThenConfigurationAfterRefresh",
                "BeforeEffectAfterRefresh",
            ),
        ] {
            let proposed = election_server_row(source);
            for (field, value) in [
                (
                    "/continuity/proposal",
                    proposed["path"]["continuity"]["proposal"].clone(),
                ),
                ("/continuity/proposal", json!({})),
                ("/continuity/effect_index", json!(7)),
                ("/continuity/revocation/cut/index", json!(100)),
                ("/continuity/revocation/cut/configuration_index", json!(1)),
                ("/continuity/revocation/reason", json!("own_task_started")),
                ("/certificate_cut/generation", json!(0)),
                ("/certificate_cut/epoch", json!(5)),
                ("/certificate_cut", Value::Null),
            ] {
                let mut row = election_server_row(case);
                *row["path"].pointer_mut(field).unwrap() = value;
                let result = if case.ends_with("AfterRefresh") {
                    replay_initial_server_row(&row)
                } else {
                    replay_successful_server_row(&row, 1)
                };
                assert!(result.is_err(), "{case} {field}");
            }
        }
    }

    #[test]
    fn plan027_m3_revoked_registration_requires_each_field() {
        fn fields(value: &Value, path: String, found: &mut Vec<String>) {
            found.push(path.clone());
            if let Value::Object(object) = value {
                for (name, value) in object {
                    fields(value, format!("{path}/{name}"), found);
                }
            }
        }
        let mut accepted = Vec::new();
        for case in [
            "BeforeEffectTermOnly",
            "BeforeEffectAfterRefresh",
            "LeaderGapBeforeProposal",
            "LeaderGapAfterRefresh",
            "LeaderGapThenConfiguration",
            "LeaderGapThenConfigurationAfterRefresh",
            "LeaderGapThenConfigurationBeforeRead",
            "LeaderRemovedBeforeRead",
            "OtherPutBeforeRead",
        ] {
            let captured = election_server_row(case);
            let mut paths = Vec::new();
            for root in [
                "replication",
                "certificate_cut",
                "continuity/phase",
                "continuity/revocation",
                "continuity/proposal",
            ] {
                let root = format!("/path/{root}");
                let value = captured.pointer(&root).unwrap();
                if !value.is_null() {
                    fields(value, root, &mut paths);
                }
            }
            for field in paths {
                let mut row = captured.clone();
                let (parent, name) = field.rsplit_once('/').unwrap();
                let removed = row
                    .pointer_mut(parent)
                    .unwrap()
                    .as_object_mut()
                    .unwrap()
                    .remove(name)
                    .unwrap();
                // Some fields are required by the row type and panic while decoding.
                let result = std::panic::catch_unwind(|| {
                    if case.ends_with("AfterRefresh") {
                        replay_initial_server_row(&row)
                    } else {
                        replay_successful_server_row(&row, 1)
                    }
                });
                if !removed.is_null() && matches!(result, Ok(Ok(()))) {
                    accepted.push(format!("{case}{field}"));
                }
            }
        }
        assert!(accepted.is_empty(), "{accepted:#?}");
    }

    #[test]
    fn plan027_m3_revocation_phase_matches_its_proposal() {
        for (case, valid) in [
            ("BeforeEffectTermOnly", "proposed"),
            ("LeaderGapBeforeProposal", "watching"),
            ("LeaderGapThenConfiguration", "watching"),
            ("LeaderGapThenConfigurationBeforeRead", "watching"),
            ("LeaderRemovedBeforeRead", "watching"),
            ("OtherPutBeforeRead", "watching"),
        ] {
            for phase in [
                "watching",
                "proposed",
                "proposal_expired",
                "applied",
                "consumed",
                "revoked",
                "unknown",
            ] {
                let mut row = election_server_row(case);
                row["path"]["continuity"]["revocation"]["phase"] = json!(phase);
                assert_eq!(
                    replay_successful_server_row(&row, 1).is_ok(),
                    phase == valid,
                    "{case} {phase}"
                );
            }
        }
    }

    #[test]
    fn plan027_m3_refresh_requires_a_live_registration() {
        for case in [
            "LeaderGapAfterRefresh",
            "LeaderGapThenConfigurationAfterRefresh",
        ] {
            let mut row = election_server_row(case);
            row["path"]["continuity"]["revocation"]["cut"]["epoch"] = json!(3);
            assert_eq!(
                replay_initial_server_row(&row),
                Err("invalid_continuation_effect"),
                "{case}"
            );
        }
    }

    #[test]
    fn plan027_m3_different_effect_explains_the_prior() {
        let mut row = election_server_row("OtherPutBeforeRead");
        assert_eq!(
            row["path"]["continuity"]["revocation"]["reason"],
            "different_effect"
        );
        let prior = row["path"]["replication"]["prior"].clone();
        assert!(!prior.is_null());
        row["path"]["continuity"]["registration"]["prior"] = prior;
        assert_eq!(
            replay_successful_server_row(&row, 1),
            Err("invalid_continuation_effect")
        );
    }

    #[test]
    fn plan027_m3_ordinary_success_needs_time_before_the_deadline() {
        for case in [
            "AppliedTermOnly",
            "BeforeEffectTermOnly",
            "LeaderGapBeforeProposal",
            "UnregisteredTermOnly",
        ] {
            let mut row = election_server_row(case);
            row["path"]["decision_remaining_ns"] = json!(0);
            assert_eq!(
                replay_successful_server_row(&row, 1),
                Err("invalid_continuation_ack_or_deadline"),
                "{case}"
            );
        }
    }

    #[test]
    fn plan027_m3_decision_cut_requires_the_replication_cut() {
        let mut row = election_server_row("AppliedLeaderRemoved");
        row["path"].as_object_mut().unwrap().remove("replication");
        assert_eq!(
            replay_successful_server_row(&row, 1),
            Err("missing_replication_cut")
        );
    }

    #[test]
    fn plan027_m3_late_effect_requires_the_decision_cut() {
        let mut row = election_server_row("BeforeEffectTermOnly");
        row["path"]
            .as_object_mut()
            .unwrap()
            .remove("certificate_cut")
            .unwrap();
        assert_eq!(
            replay_successful_server_row(&row, 1),
            Err("missing_certificate_cut")
        );
    }

    #[test]
    fn plan027_m3_term_change_uses_the_installed_epoch() {
        for case in ["ContinuationConfiguration", "ContinuationTermOnly"] {
            let mut row = election_server_row(case);
            let original = row["path"]["start_epoch"].clone();
            let changed = row["path"]["events"]
                .as_array_mut()
                .unwrap()
                .iter_mut()
                .find(|event| event["outcome"] == "term_changed")
                .unwrap();
            assert_ne!(changed["epoch"], original);
            changed["epoch"] = original;
            assert_eq!(
                replay_successful_server_row(&row, 1),
                Err("unexplained_certificate_epoch"),
                "{case}"
            );
        }
    }

    #[test]
    fn plan027_m3_refuses_regressing_commit() {
        let mut row = election_server_row("AppliedLeaderLeave");
        row["path"]["continuity"]["effect_cut"]["commit"] = json!(100);
        assert_eq!(
            replay_successful_server_row(&row, 2),
            Err("invalid_confirmation_authority_history")
        );
    }

    #[test]
    fn plan027_m3_refuses_ordinary_success_after_watched_configuration_change() {
        let mut row = election_server_row("AppliedLeaderRemoved");
        let events = row["path"]["events"].as_array_mut().unwrap();
        let index = events.len() - 3;
        assert_eq!(events[index]["outcome"], "configuration_changed_exact");
        events[index]["outcome"] = json!("observed");
        events.remove(index + 1);
        row["path"]["confirmations"] = json!([]);
        row["reads"].as_array_mut().unwrap().truncate(3);
        assert_eq!(
            replay_successful_server_row(&row, 1),
            Err("invalid_ordinary_put_cut")
        );
    }

    #[test]
    fn plan027_m3_requires_transfer_reason_for_unchanged_retry() {
        for (case, error) in [
            (
                "CancelledTransferAfterProof",
                "invalid_confirmation_indices",
            ),
            (
                "CancelledTransferDuringProbe",
                "unexplained_confirmation_retry",
            ),
        ] {
            let mut row = election_server_row(case);
            let first = row["path"]["confirmations"][0].as_object_mut().unwrap();
            assert_eq!(
                first.remove("retry_reason"),
                Some(json!({"reason":"leader_transfer"}))
            );
            assert_eq!(replay_successful_server_row(&row, 1), Err(error), "{case}");
        }
    }

    #[test]
    fn plan027_m3_refuses_corrupted_election_evidence() {
        let captured = election_server_row("AppliedLeaderLeave");
        for (field, replacement, expected) in [
            (
                "/path/continuity/authority_changes/0/generation",
                json!(5),
                "invalid_confirmation_authority_history",
            ),
            (
                "/path/continuity/authority_changes/0/cut/applied",
                json!(0),
                "invalid_confirmation_authority_history",
            ),
            (
                "/path/continuity/effect_cut/index",
                json!(0),
                "invalid_confirmation_authority_history",
            ),
            (
                "/path/confirmations/0/attempt",
                json!(2),
                "invalid_confirmation_outcome",
            ),
            (
                "/path/confirmations/1/authority/watch",
                json!(0),
                "invalid_confirmation_authority_history",
            ),
            (
                "/path/confirmations/1/authority/commit_term",
                Value::Null,
                "invalid_confirmation_authority_history",
            ),
            (
                "/path/confirmations/1/decision/term",
                json!(1),
                "confirmation_authority_mismatch",
            ),
            (
                "/path/confirmations/1/configuration_index",
                json!(999),
                "confirmation_authority_mismatch",
            ),
            (
                "/path/confirmations/1/authority/started_remaining_ns",
                json!(101000000),
                "invalid_confirmation_deadline",
            ),
            (
                "/path/confirmations/1/probes/1/response",
                Value::Null,
                "invalid_confirmation_echo",
            ),
        ] {
            let mut row = captured.clone();
            *row.pointer_mut(field).unwrap() = replacement;
            assert_eq!(
                replay_successful_server_row(&row, 2),
                Err(expected),
                "{field}"
            );
        }
        let mut row = captured.clone();
        let old_probe = row["path"]["confirmations"][0]["probes"][0].clone();
        row["path"]["confirmations"][1]["probes"][0] = old_probe;
        assert_eq!(
            replay_successful_server_row(&row, 2),
            Err("invalid_confirmation_echo")
        );
        let mut waited = election_server_row("AppliedUncommittedTerm");
        waited["path"]["confirmations"][0]["authority"]["authority_wait_ns"] = json!(0);
        assert_eq!(
            replay_successful_server_row(&waited, 1),
            Err("invalid_confirmation_deadline")
        );
    }

    fn replay_initial_server_decision(
        row: &Value,
        sdk_outcome: &'static str,
    ) -> Result<(), &'static str> {
        replay_initial_reply(row, sdk_outcome, None)
    }

    fn replay_initial_reply(
        row: &Value,
        sdk_outcome: &'static str,
        error: Option<StableErrorCode>,
    ) -> Result<(), &'static str> {
        let row = normalize_initial_row(row)?;
        let backups = row["path"]["replication"]["roles"]["backups"]
            .as_array()
            .map_or(1, Vec::len);
        replay_captured_reply(&row, backups, sdk_outcome, error)
    }

    fn normalize_initial_row(row: &Value) -> Result<Value, &'static str> {
        normalize_initial_row_for_owner(row, None)
    }

    fn normalize_initial_row_for_owner(
        row: &Value,
        owner: Option<u64>,
    ) -> Result<Value, &'static str> {
        let mut row = row.clone();
        let node = owner
            .or_else(|| row["path"]["replication"]["roles"]["owner"]["node"].as_u64())
            .map_or_else(
                || row["path"]["continuity"]["registration"]["cut"]["node"].clone(),
                |node| json!(node),
            );
        let registration_node = row["path"]["continuity"]["registration"]["cut"]["node"].clone();
        // The Group fixture uses sequential Raft IDs and production IDs for value roles.
        // Check the raw links before translating the fixture's Raft owner ID.
        for event in row["reads"].as_array_mut().unwrap() {
            for field in ["authority", "retired_authority"] {
                if event[field].is_object() && event[field]["node"] != registration_node {
                    return Err("wrong_owner");
                }
            }
            if let Some(permit) = event.get_mut("initial_refresh") {
                for cut in ["before", "after"] {
                    if permit[cut]["node"] != registration_node {
                        return Err("wrong_owner");
                    }
                    permit[cut]["node"] = node.clone();
                }
            }
        }
        if let Some(original) = row["path"].get_mut("initial_registration") {
            if original["cut"]["node"] != registration_node {
                return Err("wrong_owner");
            }
            original["cut"]["node"] = node.clone();
        }
        if owner.is_some() || row["path"]["observed_initial"] == true {
            fn translate_nodes(value: &mut Value, raw: &Value, node: &Value) {
                match value {
                    Value::Object(fields) => {
                        if let Some(from) = fields.get_mut("node").filter(|from| *from == raw) {
                            *from = node.clone();
                        }
                        for item in fields.values_mut() {
                            translate_nodes(item, raw, node);
                        }
                    }
                    Value::Array(values) => {
                        for item in values {
                            translate_nodes(item, raw, node);
                        }
                    }
                    _ => {}
                }
            }
            translate_nodes(&mut row["path"], &registration_node, &node);
            for event in row["reads"].as_array_mut().unwrap() {
                for field in ["authority", "retired_authority"] {
                    if event[field].is_object() {
                        event[field]["node"] = node.clone();
                    }
                }
            }
        }
        row["path"]["continuity"]["registration"]["cut"]["node"] = node;
        Ok(row)
    }

    #[test]
    fn plan027_m3_round2_retains_the_original_fence_generation() {
        let mut row = observed_initial_server_row("InitialTransferThenRetain");
        assert_eq!(replay_initial_server_row(&row), Ok(()));
        let generation = &mut row["path"]["continuity"]["proposal_refusals"][0]["generation"];
        assert!(generation.as_u64().unwrap() > 0);
        *generation = json!(0);
        assert_eq!(
            replay_initial_server_row(&row),
            Err("invalid_installed_proposal_history")
        );
    }

    #[test]
    fn plan027_m3_round3_terminal_initial_fence() {
        let row = observed_initial_server_row("InitialFenceLeaderDeadline");
        assert_eq!(row["reads"].as_array().unwrap().len(), 3);
        assert_eq!(row["reads"][2]["outcome"], "completed");
        assert_eq!(row["path"]["initial_fences"].as_array().unwrap().len(), 1);
        assert!(
            row["path"]["initial_authority_waits"][0]["woke_remaining_ns"]
                .as_i64()
                .unwrap()
                < 0
        );
        assert!(row["path"]["replication"].is_null());
        assert!(row["path"]["continuity"]["proposal"].is_null());
        assert_eq!(row["path"]["replica_acks"], json!([]));
        assert_eq!(replay_initial_deadline(&row), Ok(()));
        for (pointer, value) in [
            (
                "/path/initial_fences/0/context",
                json!("00000000000000000000000000000000"),
            ),
            (
                "/path/initial_fences/0/refusal/leader_changed",
                json!(false),
            ),
            (
                "/path/initial_fences/0/refresh/reason",
                json!("configuration"),
            ),
            ("/path/initial_fences/0/refresh", Value::Null),
        ] {
            reject_initial_mutation(&row, pointer, value, replay_initial_deadline);
        }
    }

    fn replay_initial_deadline(row: &Value) -> Result<(), &'static str> {
        replay_initial_reply(
            row,
            "sdk_error",
            Some(StableErrorCode::StableErrorDeadlineExceeded),
        )
    }

    fn reject_initial_mutation(
        row: &Value,
        pointer: &str,
        value: Value,
        replay: fn(&Value) -> Result<(), &'static str>,
    ) {
        let mut damaged = row.clone();
        let field = damaged.pointer_mut(pointer).unwrap();
        assert_ne!(*field, value);
        *field = value;
        assert!(replay(&damaged).is_err(), "{pointer} was accepted");
        assert_eq!(replay(row), Ok(()));
    }

    #[test]
    fn plan027_m3_round3_first_quorum_deadline() {
        for (case, generation) in [
            ("InitialQuorumDeadline", 0),
            ("InitialElectionQuorumDeadline", 2),
        ] {
            let row = observed_initial_server_row(case);
            assert_ne!(row["path"]["observed_initial"], true);
            assert!(row["path"]["initial_authority_waits"].is_null());
            assert!(row["path"]["replication"].is_null());
            assert_eq!(row["reads"][1]["initial_put"][1], generation);
            assert_eq!(row["reads"][2]["outcome"], "timeout");
            assert_eq!(replay_initial_deadline(&row), Ok(()), "{case}");
        }
    }

    #[test]
    fn plan027_m3_round3_initial_role() {
        reject_initial_mutation(
            &observed_initial_server_row("InitialLeaderTransfer"),
            "/path/continuity/authority_changes/0/role",
            json!("leader"),
            replay_initial_server_row,
        );
    }

    #[test]
    fn plan027_m3_round3_initial_source() {
        reject_initial_mutation(
            &observed_initial_server_row("InitialLeaderTransfer"),
            "/path/continuity/authority_changes/0/source",
            json!(["MsgTimeoutNow", 3, 2]),
            replay_initial_server_row,
        );
    }

    #[test]
    fn plan027_m3_round3_initial_eligible() {
        reject_initial_mutation(
            &observed_initial_server_row("InitialLeaderTransfer"),
            "/reads/3/initial_refresh/after/eligible",
            json!(true),
            replay_initial_server_row,
        );
    }

    #[test]
    fn plan027_m3_round3_terminal_pending_generation() {
        reject_initial_mutation(
            &observed_initial_server_row("InitialTwoWaitsDeadline"),
            "/reads/2/put_generation",
            json!(999),
            replay_initial_deadline,
        );
    }

    #[test]
    fn plan027_m3_round3_waits_require_retired_context() {
        let row = observed_initial_server_row("InitialAbsentLeaderRestored");
        assert_eq!(replay_initial_server_row(&row), Ok(()));
        let mut damaged = row.clone();
        let context = row["reads"][1]["context"].clone();
        let waits = damaged["path"]["initial_authority_waits"]
            .as_array_mut()
            .unwrap();
        assert_eq!(waits.len(), 2);
        for wait in waits {
            assert!(wait["after_context"].is_null());
            wait["after_context"] = context.clone();
        }
        assert!(replay_initial_server_row(&damaged).is_err());
        assert_eq!(
            replay_initial_deadline(&observed_initial_server_row("InitialTwoWaitsDeadline")),
            Ok(())
        );
    }

    #[test]
    fn plan027_m3_round3_reused_pending_is_ordinary() {
        let row = observed_initial_server_row("InitialReusedPending");
        assert_eq!(row["reads"].as_array().unwrap().len(), 3);
        assert_eq!(row["reads"][1]["initial_put"][1], 0);
        assert_eq!(
            row["path"]["continuity"]["candidate_refusal"],
            "reused_pending"
        );
        assert_eq!(replay_initial_server_row(&row), Ok(()));
        reject_initial_mutation(
            &row,
            "/path/continuity/candidate_refusal",
            json!("revoked"),
            replay_initial_server_row,
        );
    }

    #[test]
    fn plan027_6d_requires_reason_for_reused_installation() {
        let captured = observed_initial_server_row("InitialReusedPending");
        let validate = |row: &Value| {
            replay_captured_reply_with_history(
                &normalize_initial_row(row)?,
                1,
                "applied",
                None,
                true,
            )
        };
        assert_eq!(validate(&captured), Ok(()));
        let mut missing = captured;
        assert!(missing["path"]["continuity"]
            .as_object_mut()
            .unwrap()
            .remove("candidate_refusal")
            .is_some());
        assert_eq!(validate(&missing), Err("missing_continuation_effect"));
    }

    #[test]
    fn plan027_m3_round3_reused_pending_cannot_claim_a_watched_certificate() {
        let row = observed_initial_server_row("InitialReusedPending");
        let mut damaged = row.clone();
        assert!(damaged["path"]["certificate_cut"]["generation"].is_null());
        damaged["path"]["certificate_cut"]["generation"] = json!(0);
        assert_eq!(
            replay_initial_server_row(&damaged),
            Err("invalid_reused_pending_success")
        );
        assert_eq!(replay_initial_server_row(&row), Ok(()));
    }

    #[test]
    fn plan027_m3_round4_replays_no_pause_before_first_q() {
        for case in ["InitialRound3StableBeforeQ", "InitialRound3ElectionBeforeQ"] {
            let row = observed_initial_server_row(case);
            let reads = row["reads"].as_array().unwrap();
            assert_eq!(reads.len(), 2, "{case}");
            assert_eq!(reads[0]["stage"], "entered", "{case}");
            assert_eq!(reads[1]["stage"], "finished", "{case}");
            assert_eq!(reads[1]["outcome"], "timeout", "{case}");
            let path = &row["path"];
            assert!(path["initial_authority_waits"].is_null(), "{case}");
            assert!(path["replication"].is_null(), "{case}");
            assert!(path["continuity"]["fresh_install"].is_null(), "{case}");
            assert!(path["continuity"]["proposal"].is_null(), "{case}");
            if case.contains("Election") {
                assert!(path["continuity"]["initial_transitions"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|transition| transition["generation"].as_u64().unwrap() > 0));
                let mut missing = row.clone();
                missing["path"]["continuity"]["registration"]
                    .as_object_mut()
                    .unwrap()
                    .remove("initial_joint")
                    .unwrap();
                assert!(replay_initial_deadline(&missing).is_err());
            }
            assert_eq!(replay_initial_deadline(&row), Ok(()), "{case}");
        }
    }

    fn replay_initial_refusal(row: &Value) -> Result<(), &'static str> {
        replay_initial_reply(
            row,
            "sdk_error",
            Some(StableErrorCode::StableErrorUnavailable),
        )
    }

    #[test]
    fn plan027_m3_round5_replays_backup_deadlines() {
        let results = [
            "InitialRound5BackupLeaderGap",
            "InitialRound5BackupRecovered",
        ]
        .map(|case| {
            let row = observed_initial_server_row(case);
            (case, replay_initial_refusal(&row))
        });
        assert_eq!(
            results.map(|(_, result)| result),
            [Ok(()); 2],
            "{results:?}"
        );
    }

    #[test]
    fn plan027_m3_round5_backup_deadline_requires_recovery_and_zero_budget() {
        for case in [
            "InitialRound5BackupLeaderGap",
            "InitialRound5BackupRecovered",
        ] {
            let row = observed_initial_server_row(case);
            for (field, replacement) in [
                ("/path/replica_applies/0/recovery", Value::Null),
                ("/path/decision_remaining_ns", json!(1)),
            ] {
                let mut damaged = row.clone();
                *damaged.pointer_mut(field).unwrap() = replacement;
                assert_eq!(
                    replay_initial_refusal(&damaged),
                    Err("invalid_put_path_order"),
                    "{case} {field}"
                );
            }
        }
    }

    #[test]
    fn plan027_m3_round5_replays_fence_deadlines() {
        let results = [
            "InitialRound5LocalFenceLeaderGap",
            "InitialRound5ProposalFenceLeaderGap",
        ]
        .map(|case| {
            let row = observed_initial_server_row(case);
            (case, replay_initial_refusal(&row))
        });
        assert_eq!(
            results.map(|(_, result)| result),
            [Ok(()); 2],
            "{results:?}"
        );
        for (case, _) in results {
            let mut row = observed_initial_server_row(case);
            row["path"]["fence_refusal"]["term_changed"] = json!(true);
            assert_eq!(
                replay_initial_refusal(&row),
                Err("invalid_fence_refusal"),
                "{case}"
            );
        }
    }

    #[test]
    fn plan027_m3_round5_binds_pre_replication_successor_prior() {
        let row = observed_initial_server_row("InitialRound4SuccessorPrepareD0");
        assert!(row["path"]["replication"].is_null());
        assert_eq!(
            row["path"]["continuity"]["registration"]["prior"],
            row["path"]["predecessor_read"]["prefix"]
        );
        assert_eq!(replay_initial_refusal(&row), Ok(()));
        for field in [
            "/path/predecessor_read/prefix/digest/0",
            "/path/continuity/registration/prior/digest/0",
        ] {
            let mut damaged = row.clone();
            *damaged.pointer_mut(field).unwrap() = json!(0);
            assert_eq!(
                replay_initial_refusal(&damaged),
                Err("invalid_successor_watch"),
                "{field}"
            );
        }
        let mut missing = row;
        missing["path"]["continuity"]["registration"]
            .as_object_mut()
            .unwrap()
            .remove("prior")
            .unwrap();
        assert_eq!(
            replay_initial_refusal(&missing),
            Err("invalid_successor_watch")
        );
    }

    #[test]
    fn plan027_m3_round4_replays_successor_deadline() {
        for (stage, terminal) in [("Prepare", "prepare"), ("Install", "local_install")] {
            for offset in [0, 1] {
                let case = format!("InitialRound4Successor{stage}D{offset}");
                let row = observed_initial_server_row(&case);
                let path = &row["path"];
                let events = path["events"].as_array().unwrap();
                let last = &events[events.len() - 2];
                assert_eq!(last["stage"], terminal, "{case}");
                assert_eq!(last["outcome"], "started", "{case}");
                assert_eq!(events.last().unwrap()["outcome"], "before_apply", "{case}");
                assert_eq!(path["decision_remaining_ns"], 0, "{case}");
                assert_eq!(path["predecessor_read"]["prefix"]["version"], 1, "{case}");
                assert!(path["replication"].is_null(), "{case}");
                assert!(path["continuity"]["fresh_install"].is_null(), "{case}");
                assert_eq!(replay_initial_refusal(&row), Ok(()), "{case}");

                // One nanosecond left still rounds to zero in the event.
                reject_initial_mutation(
                    &row,
                    "/path/decision_remaining_ns",
                    json!(1),
                    replay_initial_refusal,
                );
                let installed =
                    &observed_initial_server_row("InitialRound3StablePredecessor")["path"];
                for (field, value) in [
                    (
                        "fresh_install",
                        installed["continuity"]["fresh_install"].clone(),
                    ),
                    ("proposal", installed["continuity"]["proposal"].clone()),
                ] {
                    assert!(value.is_object(), "{field}");
                    let mut damaged = row.clone();
                    damaged["path"]["continuity"][field] = value;
                    assert_eq!(
                        replay_initial_refusal(&damaged),
                        Err("unexplained_put_decision")
                    );
                }
                let mut damaged = row.clone();
                damaged["path"]["replication"] = installed["replication"].clone();
                assert_eq!(
                    replay_initial_refusal(&damaged),
                    Err("unexplained_put_decision")
                );
                reject_initial_mutation(
                    &row,
                    "/path/predecessor_read/proof_index",
                    Value::Null,
                    replay_initial_refusal,
                );
            }
        }
    }

    #[test]
    fn plan027_m3_round4_registration_cannot_hide_missing_install() {
        let row = observed_initial_server_row("InitialRound3ElectionInstall");
        let mut damaged = row.clone();
        damaged["path"]["continuity"]
            .as_object_mut()
            .unwrap()
            .remove("fresh_install")
            .unwrap();
        damaged["path"]["observed_initial"] = json!(false);
        assert!(replay_initial_server_row(&damaged).is_err());
        damaged["path"]["observed_initial"] = json!(true);
        assert_eq!(
            replay_initial_server_row(&damaged),
            Err("invalid_installed_authority_history")
        );
        let mut path = captured_path(&damaged).unwrap();
        path.replication = None;
        path.certificate_cut = None;
        path.replica_applies.clear();
        path.replica_acks.clear();
        let watch = path.continuity.as_mut().unwrap().as_object_mut().unwrap();
        for field in ["proposal", "proposals", "effect_index", "effect_cut"] {
            watch.remove(field);
        }
        // Even when all the later records are missing, the pending event
        // establishes that the install was reached.
        assert_eq!(
            installed_authority_history(&path, None, true).map(|_| ()),
            Err("invalid_installed_authority_history")
        );
        assert_eq!(replay_initial_server_row(&row), Ok(()));
    }

    #[test]
    fn plan027_m3_round4_replays_predecessor_prepare_refusal() {
        for offset in [0, 1] {
            let row =
                observed_initial_server_row(&format!("InitialRound4PredecessorPrepareD{offset}"));
            let path = &row["path"];
            let events = path["events"].as_array().unwrap();
            let last = &events[events.len() - 2];
            assert_eq!(last["stage"], "prepare");
            assert_eq!(last["outcome"], "predecessor_failed");
            assert_eq!(path["decision_remaining_ns"], 0);
            assert!(path["predecessor_read"].is_null());
            assert!(path["continuity"]["fresh_install"].is_null());
            assert_eq!(replay_initial_refusal(&row), Ok(()));
        }
    }

    #[test]
    fn plan027_m3_round4_prepare_terminal_pairs() {
        let empty = path(None, vec![]);
        for (stage, outcomes, result) in [
            ("authority", &["refused"][..], "before_apply"),
            (
                "prepare",
                &[
                    "gate_refused",
                    "storage_busy",
                    "refreshed_route_refused",
                    "deadline_expired",
                    "predecessor_failed",
                    "predecessor_uncertified",
                    "predecessor_route_refused",
                    "roster_refused",
                    "route_epoch_refused",
                    "placement_missing",
                    "owner_refused",
                    "journal_unavailable",
                    "prior_unverified",
                    "pending_reuse_refused",
                    "promotion_unready",
                    "prior_read_failed",
                    "version_exhausted",
                    "clock_refused",
                    "record_refused",
                ][..],
                "before_apply",
            ),
            ("local_install", &["busy"][..], "before_apply"),
            ("prepare", &["identity_epoch_refused"][..], "refused"),
            ("local_install", &["snapshot_capacity"][..], "refused"),
            ("local_install", &["failed"][..], "ambiguous"),
        ] {
            for outcome in outcomes {
                for decision in ["before_apply", "refused", "ambiguous", "success"] {
                    let event = serde_json::from_value(event("decision", decision, None)).unwrap();
                    assert_eq!(
                        valid_put_decision((stage, outcome), &event, &empty),
                        decision == result,
                        "{stage}/{outcome} -> {decision}"
                    );
                }
            }
        }
    }

    #[test]
    fn plan027_m3_round4_requires_modern_fence_refresh() {
        let row = observed_initial_server_row("InitialRound3StableFenceRefresh");
        let mut damaged = row.clone();
        damaged["path"]["initial_fences"][0]
            .as_object_mut()
            .unwrap()
            .remove("refresh")
            .unwrap();
        assert!(replay_initial_server_row(&damaged).is_err());
        assert_eq!(replay_initial_server_row(&row), Ok(()));
    }

    #[test]
    fn plan027_m3_round4_rejects_tick_for_leader_removal() {
        reject_initial_mutation(
            &observed_initial_server_row("InitialRound3StableFenceRemoved"),
            "/path/continuity/authority_changes/0/source",
            json!(["tick", 0, 0]),
            replay_initial_deadline,
        );
    }

    #[test]
    fn plan027_m3_round3_replays_first_q_exits() {
        for (authority, waited, generation) in [
            ("Stable", false, 0),
            ("Joint", true, 0),
            ("Election", false, 2),
            ("Restored", true, 1),
        ] {
            for (stage, last_stage, outcome) in [
                ("BeforeQ", "read_index", "deadline_expired"),
                ("Quorum", "read_index", "deadline_expired"),
                ("PendingRetired", "read_index", "refused"),
                ("PendingWait", "read_index", "deadline_expired"),
                ("FenceDeadline", "authority", "refused"),
                ("FenceRefresh", "certificate", "observed"),
                ("FenceWait", "read_index", "deadline_expired"),
                ("Readiness", "prepare", "promotion_unready"),
                ("Prepare", "prepare", "storage_busy"),
                ("Install", "certificate", "observed"),
                ("ReuseRefused", "prepare", "pending_reuse_refused"),
                ("Predecessor", "certificate", "observed"),
                ("PredecessorDeadline", "prepare", "predecessor_failed"),
                ("PredecessorUnready", "prepare", "predecessor_failed"),
            ] {
                if (stage == "ReuseRefused" && authority == "Stable")
                    || (stage == "PredecessorUnready" && authority != "Joint")
                {
                    continue;
                }
                let case = format!("InitialRound3{authority}{stage}");
                let row = observed_initial_server_row(&case);
                let reads = row["reads"].as_array().unwrap();
                match stage {
                    "BeforeQ" => {
                        assert_eq!(reads.len(), if waited { 0 } else { 2 }, "{case}");
                        assert_eq!(
                            row["path"]["continuity"]["authority_changes"].is_array(),
                            matches!(authority, "Restored" | "Election"),
                            "{case}"
                        );
                    }
                    "FenceRefresh"
                    | "Predecessor"
                    | "PredecessorDeadline"
                    | "PredecessorUnready" => {
                        assert_eq!(reads.len(), 6, "{case}")
                    }
                    _ => assert_eq!(reads.len(), 3, "{case}"),
                }
                if stage != "BeforeQ" {
                    assert_eq!(reads[1]["initial_put"][1], generation, "{case}");
                }
                assert_eq!(
                    row["path"]["initial_authority_waits"].is_array(),
                    waited || matches!(stage, "PendingWait" | "FenceWait"),
                    "{case}"
                );
                assert_eq!(
                    row["path"]["initial_fences"].is_array(),
                    matches!(stage, "FenceRefresh" | "FenceWait"),
                    "{case}"
                );
                assert_eq!(
                    row["path"]["replication"].is_object(),
                    matches!(stage, "Install" | "FenceRefresh" | "Predecessor"),
                    "{case}"
                );
                assert_eq!(
                    row["path"]["predecessor_read"].is_object(),
                    matches!(
                        stage,
                        "Predecessor" | "PredecessorDeadline" | "PredecessorUnready"
                    ),
                    "{case}"
                );
                let events = row["path"]["events"].as_array().unwrap();
                let last = &events[events.len() - 2];
                assert_eq!(last["stage"], last_stage, "{case}");
                assert_eq!(last["outcome"], outcome, "{case}");
                let replay = match stage {
                    "BeforeQ" | "Quorum" | "PendingWait" | "FenceWait" | "PredecessorDeadline" => {
                        replay_initial_deadline(&row)
                    }
                    "Install" | "FenceRefresh" | "Predecessor" => replay_initial_server_row(&row),
                    _ => replay_initial_reply(
                        &row,
                        "sdk_error",
                        Some(StableErrorCode::StableErrorUnavailable),
                    ),
                };
                assert_eq!(replay, Ok(()), "{case}");
            }
        }
    }

    #[test]
    fn plan027_m3_round3_replays_fence_after_removing_the_leader() {
        let row = observed_initial_server_row("InitialRound3StableFenceRemoved");
        let witness = &row["path"]["initial_fences"][0]["refresh"];
        assert!(witness["after"]["leader"].is_null());
        assert!(witness["fence_leader"].as_u64().unwrap() > 0);
        assert_eq!(replay_initial_deadline(&row), Ok(()));
    }

    #[test]
    fn plan027_m3_round3_replays_prepare_and_fence_refusals() {
        for case in [
            "InitialFenceEpoch",
            "InitialFenceConfiguration",
            "InitialThenPredecessor",
        ] {
            assert_eq!(
                replay_initial_server_row(&observed_initial_server_row(case)),
                Ok(()),
                "{case}"
            );
        }
        assert_eq!(
            replay_initial_deadline(&observed_initial_server_row(
                "InitialThenPredecessorDeadline"
            )),
            Ok(())
        );
        for case in [
            "InitialFenceRevoked",
            "InitialThenPredecessorCoverageRefused",
        ] {
            assert_eq!(
                replay_initial_reply(
                    &observed_initial_server_row(case),
                    "sdk_error",
                    Some(StableErrorCode::StableErrorUnavailable)
                ),
                Ok(()),
                "{case}"
            );
        }
    }

    #[test]
    fn plan027_m3_round3_replays_refusals_before_first_q() {
        for (case, expected) in [
            ("InitialRound3BusyWithLeader", Ok(())),
            ("InitialLeaderGapContender", Err("missing_put_path")),
        ] {
            let row = observed_initial_server_row(case);
            assert!(row["reads"].as_array().unwrap().is_empty());
            let mut writer = attempt(1, "sdk_error");
            writer.partition = row["partition"].as_u64().unwrap() as u32;
            writer.error_code = Some("Unavailable");
            writer.retry_advice = Some("Never");
            let rows = InvocationRows {
                forwarded: None,
                redelivery: Vec::new(),
                owner: Vec::new(),
                put_path: row["path"]
                    .as_object()
                    .map(|_| ServerRow {
                        member_slot: 1,
                        line: 1,
                        record: captured_path(&row).unwrap(),
                    })
                    .into_iter()
                    .collect(),
                reply: vec![ServerRow {
                    member_slot: 1,
                    line: 2,
                    record: reply(
                        ReplyKind::None,
                        Some(StableErrorCode::StableErrorUnavailable as i32),
                        None,
                    ),
                }],
                ..Default::default()
            };
            assert_eq!(
                validate_server(writer, &rows, None, 1).map(|_| ()),
                expected,
                "{case}"
            );
        }
    }

    #[test]
    fn plan027_m3_round2_waits_before_install_through_elections() {
        let replay = |case| {
            replay_initial_reply(
                &observed_initial_server_row(case),
                "sdk_error",
                Some(StableErrorCode::StableErrorDeadlineExceeded),
            )
        };
        let retired = replay("InitialRetiredLeaderDeadline");
        let elections = replay("InitialTwoWaitsDeadline");
        assert_eq!((retired, elections), (Ok(()), Ok(())));
    }

    #[test]
    fn plan027_m3_round2_validates_separate_authority_waits_and_wakeup() {
        let row = observed_initial_server_row("InitialTwoWaitsDeadline");
        let replay = |row: &Value| {
            replay_initial_reply(
                row,
                "sdk_error",
                Some(StableErrorCode::StableErrorDeadlineExceeded),
            )
        };
        assert_eq!(replay(&row), Ok(()));
        let waits = row["path"]["initial_authority_waits"].as_array().unwrap();
        assert_eq!(waits.len(), 2);
        assert!(waits[0]["after_context"].is_null());
        assert_eq!(waits[1]["after_context"], row["reads"][1]["context"]);
        assert!(waits[1]["woke_remaining_ns"].as_i64().unwrap() < 0);
        let second_start = waits[1]["started_remaining_ns"].as_i64().unwrap();
        let overrun = row["path"]["initial_wait_deadline_overrun_ns"]
            .as_i64()
            .unwrap();
        for (pointer, value) in [
            ("/path/initial_authority_waits/1/after_context", Value::Null),
            (
                "/path/initial_authority_waits/1/scheduled_remaining_ns",
                json!(second_start - 10_000_000),
            ),
            (
                "/path/initial_authority_waits/1/woke_remaining_ns",
                json!(-overrun - 1),
            ),
        ] {
            let mut corrupted = row.clone();
            *corrupted.pointer_mut(pointer).unwrap() = value;
            assert_eq!(
                replay(&corrupted),
                Err("invalid_initial_authority_waits"),
                "{pointer}"
            );
        }
    }

    #[test]
    fn plan027_m3_round2_requires_fresh_readiness_for_each_replica() {
        let mut accepted = Vec::new();
        for (case, backups) in [("InitialCombined", 1), ("InitialCombinedTwoBackups", 2)] {
            let mut row = observed_initial_server_row(case);
            assert_eq!(replay_initial_server_row(&row), Ok(()), "{case}");
            let probes = row["path"]["readiness_probes"].as_array_mut().unwrap();
            assert_eq!(probes.len(), backups);
            probes.pop().unwrap();
            if replay_initial_server_row(&row).is_ok() {
                accepted.push(case);
            }
            if backups == 2 {
                row["path"]["readiness_probes"] = json!([]);
                if replay_initial_server_row(&row).is_ok() {
                    accepted.push(case);
                }
            }
        }
        assert!(
            accepted.is_empty(),
            "accepted missing readiness: {accepted:?}"
        );
    }

    #[test]
    fn plan027_m3_round2_checks_the_initial_authority_witnesses() {
        let mut accepted = Vec::new();
        for (case, pointer, changed) in [
            (
                "InitialLeaderTransfer",
                "/path/continuity/authority_changes/0/reason",
                json!("leader_lost"),
            ),
            (
                "InitialCombined",
                "/path/initial_fences/0/refusal/leader_changed",
                json!(true),
            ),
            (
                "InitialCombined",
                "/path/initial_fences/0/refusal/ineligible",
                json!(true),
            ),
        ] {
            let mut row = observed_initial_server_row(case);
            assert_eq!(replay_initial_server_row(&row), Ok(()), "{case}");
            *row.pointer_mut(pointer).unwrap() = changed;
            if replay_initial_server_row(&row).is_ok() {
                accepted.push(pointer);
            }
        }
        assert!(
            accepted.is_empty(),
            "accepted damaged authority evidence: {accepted:?}"
        );
    }

    #[test]
    fn plan027_m3_replays_initial_leader_transfer_and_combined_cut() {
        for case in [
            "InitialLeaderTransfer",
            "InitialCombined",
            "InitialAbsentLeaderRestored",
            "InitialSameTermLeaderRestored",
        ] {
            assert_eq!(
                replay_initial_server_row(&observed_initial_server_row(case)),
                Ok(()),
                "{case}"
            );
        }
        for case in [
            "InitialAbsentLeaderDeadline",
            "InitialRetiredLeaderDeadline",
        ] {
            let row = observed_initial_server_row(case);
            assert_eq!(
                replay_initial_reply(
                    &row,
                    "sdk_error",
                    Some(StableErrorCode::StableErrorDeadlineExceeded)
                ),
                Ok(()),
                "{case}"
            );
        }
    }

    #[test]
    fn plan027_m3_rejects_damaged_initial_authority_evidence() {
        use sha2::{Digest, Sha256};
        let leader = "InitialLeaderTransfer";
        let combined = "InitialCombined";
        for (case, field, changed) in [
            (leader, "/reads/4/initial_put/0", json!(99)),
            (leader, "/reads/4/initial_put/1", json!(0)),
            (leader, "/reads/4/initial_put/2", json!(99)),
            (leader, "/reads/4/initial_put/3", json!(1)),
            (leader, "/reads/4/authority/node", json!(99)),
            (leader, "/reads/3/initial_refresh/generations/1", json!(2)),
            (
                leader,
                "/reads/3/initial_refresh/remaining_us",
                json!(100001),
            ),
            (leader, "/reads/3/initial_refresh/source", json!("fence")),
            (
                leader,
                "/reads/3/refresh_of",
                json!("00000000000000000000000000000000"),
            ),
            (
                leader,
                "/path/continuity/initial_transitions/1/cut/leader",
                json!(1),
            ),
            (
                leader,
                "/path/continuity/fresh_install/generation",
                json!(0),
            ),
            (
                leader,
                "/path/continuity/fresh_install/prepare_started",
                json!(false),
            ),
            (
                combined,
                "/path/continuity/initial_transitions/0/cut/epoch",
                json!(7),
            ),
            (
                combined,
                "/path/continuity/initial_transitions/2/cut/configuration_index",
                json!(0),
            ),
            (
                combined,
                "/path/continuity/initial_transitions/2/joint",
                json!(true),
            ),
        ] {
            let original = observed_initial_server_row(case);
            let sha = Sha256::digest(serde_json::to_vec(&original).unwrap());
            assert_eq!(replay_initial_server_row(&original), Ok(()), "{case}");
            let mut corrupted = original;
            let entry = corrupted.pointer_mut(field).unwrap();
            assert_ne!(entry, &changed, "{field}");
            let saved = std::mem::replace(entry, changed);
            let refusal = replay_initial_server_row(&corrupted).expect_err(field);
            *corrupted.pointer_mut(field).unwrap() = saved;
            assert_eq!(Sha256::digest(serde_json::to_vec(&corrupted).unwrap()), sha);
            assert_eq!(replay_initial_server_row(&corrupted), Ok(()), "{field}");
            let digest = crate::hex_digest(&sha);
            eprintln!("{case} {field} {refusal} restored_sha256={digest}");
        }
    }

    #[test]
    fn plan027_m3_round3_validates_success_and_rejects_damaged_evidence() {
        let mut unexpected = Vec::new();
        let mut check = |case, outcome, fields: &[(&str, Value)], expected| {
            let mut row = initial_server_row(case);
            for (field, value) in fields {
                *row.pointer_mut(field).unwrap() = value.clone();
            }
            let actual = replay_initial_server_decision(&row, outcome);
            eprintln!("{case} {outcome} {fields:?}: {actual:?}");
            if actual != expected {
                unexpected.push((case, outcome, actual, expected));
            }
        };
        for outcome in ["applied", "local_timeout"] {
            check("InitialThenConfirmation", outcome, &[], Ok(()));
            check(
                "InitialThenConfirmation",
                outcome,
                &[("/path/continuity/effect_index", json!(0))],
                Err("invalid_continuation_effect"),
            );
            check(
                "InitialThenConfirmation",
                outcome,
                &[(
                    "/path/continuity/proposal/proof_context",
                    json!([0; 16].to_vec()),
                )],
                Err("invalid_continuation_effect"),
            );
        }
        check("InitialThenPredecessor", "applied", &[], Ok(()));
        check(
            "InitialThenPredecessor",
            "applied",
            &[
                ("/path/continuity/proposal/cut/applied", json!(9)),
                ("/path/continuity/proposal/cut/commit", json!(9)),
                ("/path/continuity/proposal/cut/index", json!(9)),
                ("/path/continuity/effect_index", json!(10)),
            ],
            Ok(()),
        );
        check(
            "InitialThenPredecessor",
            "applied",
            &[
                ("/reads/8/index", json!(6)),
                ("/path/predecessor_read/proof_index", json!(6)),
            ],
            Err("invalid_predecessor_read"),
        );
        check(
            "InitialThenPredecessor",
            "applied",
            &[
                ("/path/continuity/registration/cut/applied", json!(10)),
                ("/path/continuity/registration/cut/commit", json!(10)),
                ("/path/continuity/registration/cut/index", json!(10)),
            ],
            Err("invalid_continuation_effect"),
        );
        check("InitialLateTraceCompletion", "applied", &[], Ok(()));
        check(
            "InitialLateTraceCompletion",
            "local_timeout",
            &[("/path/decision_remaining_ns", json!(0))],
            Err("invalid_continuation_ack_or_deadline"),
        );
        assert!(unexpected.is_empty(), "{unexpected:?}");
    }

    #[test]
    fn plan027_m3_round3_validates_predecessor_read_deadline() {
        use StableErrorCode::{StableErrorDeadlineExceeded, StableErrorUnavailable};
        let row = initial_server_row("InitialThenPredecessorDeadline");
        let mut unexpected = Vec::new();
        for outcome in ["sdk_error", "local_timeout"] {
            for (code, expected) in [
                (StableErrorDeadlineExceeded, Ok(())),
                (StableErrorUnavailable, Err("invalid_hc2_reply")),
            ] {
                let actual = replay_initial_reply(&row, outcome, Some(code));
                eprintln!("{outcome} {code:?}: {actual:?}");
                if actual != expected {
                    unexpected.push((outcome, code, actual, expected));
                }
            }
        }
        assert!(unexpected.is_empty(), "{unexpected:?}");
    }

    #[test]
    fn plan027_m3_round4_requires_proof_for_completed_predecessor_read() {
        use StableErrorCode::{StableErrorDeadlineExceeded, StableErrorUnavailable};
        let mut row = initial_server_row("InitialThenPredecessorDeadline");
        let last = row["reads"].as_array().unwrap().len() - 1;
        let issued = row["reads"][last - 1]["authority"].clone();
        let context = row["reads"][last - 1]["context"].clone();
        row["reads"][last] = json!({
            "stage":"finished", "outcome":"completed", "caller":"completed",
            "retirement":"applied_delivered", "context":context, "index":8,
            "authority_changes":row["reads"][5]["authority_changes"],
            "retired_authority":issued,
        });
        assert_eq!(
            replay_initial_reply(&row, "local_timeout", Some(StableErrorDeadlineExceeded)),
            Ok(())
        );
        row["path"]["predecessor_read"]["deadline_expired"] = json!(false);
        for event in row["path"]["events"]
            .as_array_mut()
            .unwrap()
            .iter_mut()
            .rev()
            .take(2)
        {
            event["remaining_us"] = json!(1000);
        }
        row["path"]["decision_remaining_ns"] = json!(1_000_000);
        let mut results = Vec::new();
        for outcome in ["local_timeout", "sdk_error"] {
            let actual = replay_initial_reply(&row, outcome, Some(StableErrorUnavailable));
            eprintln!("Completed without proof or deadline ({outcome}): {actual:?}");
            results.push(actual);
        }
        assert_eq!(results, [Err("invalid_predecessor_read"); 2]);

        let refused = initial_server_row("InitialThenPredecessorCoverageRefused");
        for outcome in ["local_timeout", "sdk_error"] {
            assert_eq!(
                replay_initial_reply(&refused, outcome, Some(StableErrorUnavailable)),
                Ok(())
            );
            assert_eq!(
                replay_initial_reply(&refused, outcome, Some(StableErrorDeadlineExceeded)),
                Err("invalid_hc2_reply")
            );
        }
    }

    #[test]
    fn plan027_m3_round4_predecessor_proof_must_advance() {
        let mut row = initial_server_row("InitialThenPredecessor");
        let mut results = Vec::new();
        for index in [6, 7] {
            row["reads"][8]["index"] = json!(index);
            row["path"]["predecessor_read"]["proof_index"] = json!(index);
            let actual = replay_initial_server_row(&row);
            eprintln!("Predecessor proof at {index} after initial index 7: {actual:?}");
            results.push(actual);
        }
        assert_eq!(results, [Err("invalid_predecessor_read"); 2]);
    }

    #[test]
    fn plan027_m3_round4_proposal_cut_must_belong_to_proof_owner() {
        let mut row = initial_server_row("InitialThenConfirmation");
        let mut results = Vec::new();
        for outcome in ["applied", "local_timeout"] {
            assert_eq!(replay_initial_server_decision(&row, outcome), Ok(()));
            let original = row["path"]["continuity"]["proposal"]["cut"]["node"].clone();
            row["path"]["continuity"]["proposal"]["cut"]["node"] = json!(3);
            let actual = replay_initial_server_decision(&row, outcome);
            eprintln!("Proposal cut from another node ({outcome}): {actual:?}");
            results.push(actual);
            row["path"]["continuity"]["proposal"]["cut"]["node"] = original;
        }
        assert_eq!(results, [Err("invalid_continuation_effect"); 2]);

        let mut rows = confirmation_rows(&[2]);
        let watch = confirmation_call(&mut rows).put_path[0]
            .record
            .continuity
            .as_mut()
            .unwrap();
        watch["proposal"]["cut"]["node"] = json!(2);
        confirmation_error(rows, "invalid_continuation_effect");
    }

    #[test]
    fn plan027_m3_round4_revocation_after_strict_decision() {
        let row = initial_server_row("InitialLateWatchRevocation");
        let mut revoked = row.clone();
        let continuity = revoked["path"]["continuity"].as_object_mut().unwrap();
        continuity.extend(row["after_decision"].as_object().unwrap().clone());
        let mut simultaneous = revoked.clone();
        simultaneous["path"]["watch_revoked_remaining_ns"] =
            row["path"]["decision_remaining_ns"].clone();
        let mut raced = revoked.clone();
        raced["path"]["watch_revoked_remaining_ns"] = row["after_decision_remaining_ns"].clone();
        let mut results = Vec::new();
        for outcome in ["applied", "local_timeout"] {
            let success = replay_initial_server_decision(&row, outcome);
            let without_order = replay_initial_server_decision(&revoked, outcome);
            let same_tick = replay_initial_server_decision(&simultaneous, outcome);
            let ordered = replay_initial_server_decision(&raced, outcome);
            eprintln!(
                "Late revocation ({outcome}): captured={success:?}, unordered={without_order:?}, same tick={same_tick:?}, ordered={ordered:?}"
            );
            results.push((success, without_order, same_tick, ordered));
        }
        let invalid = Err("invalid_continuation_effect");
        assert_eq!(results, [(Ok(()), invalid, invalid, Ok(())); 2]);
    }

    #[test]
    fn plan027_m3_initial_refresh_replays_real_put_schedules() {
        for case in [
            "InitialFenceEpoch",
            "InitialFenceConfiguration",
            "InitialTwoConfigurations",
            "InitialThenPredecessor",
        ] {
            assert_eq!(
                replay_initial_server_row(&initial_server_row(case)),
                Ok(()),
                "{case}"
            );
        }
        assert_eq!(
            replay_initial_server_decision(
                &initial_server_row("InitialFenceEpoch"),
                "local_timeout"
            ),
            Ok(())
        );
        let refused = initial_server_row("InitialCombined");
        let path: PutPath = serde_json::from_value(refused["path"].clone()).unwrap();
        let owner = captured_owner_rows(&refused, &path);
        assert_eq!(validate_owner(1, false, &owner).unwrap().len(), 1);
        assert_eq!(
            validate_put_path(&path, Some(Outcome::Completed), false),
            Ok(("before_apply", ("authority", "refused")))
        );
        let revoked = initial_server_row("InitialFenceRevoked");
        let path: PutPath = serde_json::from_value(revoked["path"].clone()).unwrap();
        let owner = captured_owner_rows(&revoked, &path);
        let partition = path.continuity.as_ref().unwrap()["registration"]["partition"]
            .as_u64()
            .unwrap() as u32;
        let reads = validate_watched_initial_reads(&path, &owner, false, partition, 1).unwrap();
        assert!(matches!(
            reads.last().unwrap().outcome,
            Outcome::BeginUnavailable
        ));
        assert_eq!(
            validate_put_path(&path, Some(Outcome::BeginUnavailable), false),
            Ok(("before_apply", ("read_index", "refused")))
        );
    }

    #[test]
    fn plan027_m3_initial_refresh_rejects_each_damaged_witness() {
        let row = initial_server_row("InitialFenceConfiguration");
        for (field, replacement, expected) in [
            (
                "/reads/3/initial_refresh/after/term",
                json!(99),
                "invalid_initial_refresh",
            ),
            (
                "/reads/3/initial_refresh/after/configuration_index",
                json!(0),
                "invalid_initial_refresh",
            ),
            (
                "/reads/3/initial_refresh/watch",
                json!(99),
                "invalid_initial_refresh",
            ),
            (
                "/path/continuity/effect_index",
                json!(0),
                "invalid_continuation_effect",
            ),
            (
                "/reads/3/initial_refresh/remaining_us",
                json!(1_000_000),
                "invalid_initial_fence",
            ),
            (
                "/reads/3/refresh_of",
                json!("00000000000000000000000000000000"),
                "invalid_initial_refresh",
            ),
            (
                "/path/initial_fences/0/refusal/configuration_changed",
                json!(false),
                "invalid_initial_fence",
            ),
        ] {
            let mut damaged = row.clone();
            *damaged.pointer_mut(field).unwrap() = replacement;
            assert_eq!(
                replay_initial_server_row(&damaged),
                Err(expected),
                "{field}"
            );
            eprintln!("M3 initial corruption {field}: {expected}");
        }
        let mut damaged = initial_server_row("InitialTwoConfigurations");
        damaged["reads"].as_array_mut().unwrap().swap(3, 6);
        assert_eq!(
            replay_initial_server_row(&damaged),
            Err("invalid_initial_refresh")
        );
        eprintln!("M3 initial corruption attempt order: invalid_initial_refresh");

        let mut unexpected = Vec::new();
        for (case, outcome, fields, expected) in [
            (
                "InitialTwoConfigurations",
                "applied",
                &[
                    ("/reads/3/initial_refresh/applied", json!(8)),
                    ("/reads/3/initial_refresh/commit", json!(8)),
                ][..],
                "invalid_initial_refresh",
            ),
            (
                "InitialFenceConfiguration",
                "applied",
                &[("/path/continuity/registration/owner/generation", json!(2))],
                "invalid_replication_cut",
            ),
            (
                "InitialFenceConfiguration",
                "applied",
                &[(
                    "/path/continuity/registration/backups/0/generation",
                    json!(2),
                )],
                "invalid_replication_cut",
            ),
            (
                "InitialTwoConfigurations",
                "applied",
                &[(
                    "/path/continuity/registration/prior",
                    initial_server_row("InitialTwoConfigurations")["path"]["replication"]["prefix"]
                        .clone(),
                )],
                "invalid_replication_cut",
            ),
            (
                "InitialFenceEpoch",
                "applied",
                &[("/path/decision_remaining_ns", json!(0))],
                "invalid_continuation_ack_or_deadline",
            ),
            (
                "InitialFenceEpoch",
                "local_timeout",
                &[("/path/continuity/effect_index", json!(0))],
                "invalid_continuation_effect",
            ),
        ] {
            let mut damaged = initial_server_row(case);
            for (field, replacement) in fields {
                *damaged.pointer_mut(field).unwrap() = replacement.clone();
            }
            let result = replay_initial_server_decision(&damaged, outcome);
            let pointers: Vec<_> = fields.iter().map(|(field, _)| field).collect();
            eprintln!("M3 {case} {outcome} {pointers:?}: {result:?}");
            if result != Err(expected) {
                unexpected.push((case, fields[0].0, result, expected));
            }
        }
        assert!(unexpected.is_empty(), "{unexpected:?}");
    }

    #[test]
    fn plan027_m3_initial_replica_roles_are_distinct_and_current() {
        assert_eq!(
            replay_successful_server_row(&catchup_server_row("CatchupRepeatedApply"), 1),
            Ok(())
        );
        let captured = catchup_server_row("CatchupSecondSlot");
        assert_eq!(replay_successful_server_row(&captured, 2), Ok(()));
        let roles = &captured["path"]["replication"]["roles"];
        let mut zero_generation = roles["backups"][1].clone();
        zero_generation["generation"] = json!(0);
        let mut other_generation = zero_generation.clone();
        other_generation["generation"] = json!(2);
        let results = [
            ("duplicate backup", &roles["backups"][0]),
            ("owner as backup", &roles["owner"]),
            ("zero generation", &zero_generation),
            ("unregistered generation", &other_generation),
        ]
        .map(|(case, role)| {
            let mut row = captured.clone();
            let path = &mut row["path"];
            path["replication"]["roles"]["backups"][1] = role.clone();
            path["replica_acks"][1]["replica"] = role.clone();
            for apply in path["replica_applies"].as_array_mut().unwrap() {
                if apply["slot"] != 1 {
                    continue;
                }
                apply["expected"]["replica"] = role.clone();
                if apply["response"].is_object() {
                    apply["response"]["replica"] = role.clone();
                }
                if let Some(probes) = apply
                    .get_mut("recovery")
                    .and_then(|recovery| recovery.get_mut("probes"))
                    .and_then(Value::as_array_mut)
                {
                    for probe in probes {
                        probe["request"]["target"] = role.clone();
                        if let Some(echo) = probe["response"].get_mut("echo") {
                            echo["target"] = role.clone();
                        }
                    }
                }
            }
            (case, replay_successful_server_row(&row, 2))
        });
        assert!(
            results
                .iter()
                .all(|(_, result)| *result == Err("invalid_replication_cut")),
            "{results:?}"
        );
    }

    #[test]
    fn plan027_m3_catchup_accepts_revocation_after_exact_effect() {
        let captured = catchup_server_row("CatchupApplyThenTransfer");
        let mut later = captured.clone();
        let path = &mut later["path"];
        let remaining = json!(path["watch_revoked_remaining_ns"].as_u64().unwrap() - 1);
        path["watch_revoked_remaining_ns"] = remaining.clone();
        path["decision_remaining_ns"] = remaining;
        assert_eq!(
            [&captured, &later].map(|row| replay_successful_server_row(row, 1)),
            [Ok(()), Ok(())]
        );
        for field in ["before effect", "missing effect", "effect at proposal"] {
            let mut row = captured.clone();
            let watch = &mut row["path"]["continuity"];
            match field {
                "before effect" => {
                    watch["revocation"]["cut"]["applied"] =
                        json!(watch["effect_index"].as_u64().unwrap() - 1);
                }
                "missing effect" => {
                    watch.as_object_mut().unwrap().remove("effect_index");
                }
                "effect at proposal" => {
                    watch["effect_index"] = watch["proposal"]["cut"]["applied"].clone();
                }
                _ => unreachable!(),
            }
            assert_eq!(
                replay_successful_server_row(&row, 1),
                Err("invalid_continuation_effect"),
                "{field}"
            );
        }
        let mut row = captured;
        let remaining = &mut row["path"]["watch_revoked_remaining_ns"];
        *remaining = json!(remaining.as_u64().unwrap() + 1);
        assert_eq!(
            replay_successful_server_row(&row, 1),
            Err("invalid_replica_apply_retry")
        );
    }

    #[test]
    fn plan027_m3_continuation_rejects_revocation_even_after_effect() {
        for reinstall in [false, true] {
            let mut rows = continued_rows(reinstall);
            let watch = confirmation_call(&mut rows).put_path[0]
                .record
                .continuity
                .as_mut()
                .unwrap();
            let mut cut = watch["proposal"]["cut"].clone();
            cut["applied"] = watch["effect_index"].clone();
            cut["commit"] = watch["effect_index"].clone();
            watch["phase"] = json!("revoked");
            watch["revocation"] = json!({"phase":"applied","reason":"term_changed","cut":cut});
            confirmation_error(rows, "invalid_continuation_effect");
        }
    }

    fn replay_server_row(row: &Value) -> Result<(), &'static str> {
        replay_server_row_with_redelivery(row, false)
    }

    fn replay_server_row_with_redelivery(
        row: &Value,
        expect_redelivery: bool,
    ) -> Result<(), &'static str> {
        let mut path = captured_path(row)?;
        if expect_redelivery {
            let invalid = "invalid_captured_redelivery_owner";
            let owner = captured_owner_node(&path).ok_or(invalid)?;
            let watch = path.continuity.as_mut().ok_or(invalid)?;
            let raw_owner = row["path"]["continuity"]["registration"]["cut"]["node"]
                .as_u64()
                .ok_or(invalid)?;
            // Legacy replay already normalizes its common Raft observations.
            // Normalize the additional cuts carried by the redelivery fixtures.
            let normalize = |cut: &mut Value| {
                let node = cut.get_mut("node").ok_or(invalid)?;
                if node.as_u64() != Some(raw_owner) {
                    return Err(invalid);
                }
                *node = json!(owner);
                Ok(())
            };
            normalize(&mut watch["registration"]["cut"])?;
            normalize(&mut watch["fresh_install"]["cut"])?;
            for field in [
                "proposals",
                "effects",
                "redeliveries",
                "initial_transitions",
            ] {
                if let Some(history) = watch.get_mut(field).and_then(Value::as_array_mut) {
                    for entry in history {
                        normalize(&mut entry["cut"])?;
                    }
                }
            }
            if let Some(invalidations) =
                watch.get_mut("invalidations").and_then(Value::as_array_mut)
            {
                for entry in invalidations {
                    normalize(&mut entry["transition"]["cut"])?;
                }
            }
            if let Some(transition) = watch
                .get_mut("last_epoch_transition")
                .filter(|row| row.is_object())
            {
                normalize(&mut transition["cut"])?;
            }
        }
        if let Some(expected) = row["value_sha256"].as_str() {
            validate_proposed_value_digest(&path, Some(expected))?;
        }
        let mut in_redelivery = false;
        let (redelivery, records): (Vec<_>, Vec<_>) = captured_owner_rows(row, &path)
            .into_iter()
            .partition(|row| {
                if let Event::Entered { redelivery_of, .. } = &row.event {
                    in_redelivery = redelivery_of.is_some();
                }
                in_redelivery
            });
        validate_read_order(&path, &records, &redelivery)?;
        let partition = path.continuity.as_ref().unwrap()["registration"]["partition"]
            .as_u64()
            .unwrap() as u32;
        let backups = path
            .replication
            .as_ref()
            .map_or(1, |cut| cut.roles.backups.len());
        let boundary = records
            .iter()
            .position(|row| {
                matches!(
                    row.event,
                    Event::Entered {
                        confirmation_of: Some(_),
                        ..
                    } | Event::Entered {
                        attempt: Some(_),
                        ..
                    }
                )
            })
            .unwrap_or(records.len());
        let (initial, followups) = records.split_at(boundary);
        let observed_initial = uses_observed_initial(&path, initial);
        let success = path
            .events
            .last()
            .is_some_and(|event| event.step() == ("decision", "success"));
        let reads = if observed_initial {
            validate_observed_initial_reads(&path, initial, success, partition)?
        } else if path.first_read_context.is_some() {
            validate_watched_initial_reads(&path, initial, success, partition, backups)?
        } else {
            validate_owner(1, false, initial)?
        };
        let read = reads.last().ok_or("missing_owner_trace")?;
        validate_put_path(&path, Some(read.outcome), observed_initial)?;
        validate_readiness_probes(&path, Some(read), partition, backups)?;
        let (predecessor, followups) =
            validate_predecessor_read(&path, Some(read), followups, partition)?;
        let (continuations, tail) = validate_continuations(
            &path,
            predecessor.as_ref().or(Some(read)),
            followups,
            partition,
            backups,
            observed_initial,
        )?;
        let mut writer = attempt(1, "applied");
        writer.partition = partition;
        validate_confirmation(
            &path,
            writer,
            &reads,
            (predecessor.as_ref(), continuations.last()),
            tail,
            None,
            backups,
        )?;
        assert_eq!(continuations.len(), path.continuations.len());
        if expect_redelivery || !redelivery.is_empty() {
            validate_redelivery_reads(&path, &redelivery)?;
        }
        validate_put_success(
            &path,
            predecessor.as_ref().or(Some(read)),
            &continuations,
            false,
        )
    }

    #[test]
    fn plan027_m3_replays_installed_put_after_leadership_transfer() {
        let rows = include_str!("../fixtures/imap_put_installed_rows.jsonl");
        for line in rows.lines() {
            let row: Value = serde_json::from_str(line).unwrap();
            replay_server_row(&row).unwrap_or_else(|error| panic!("{}: {error}", row["case"]));
        }
    }

    #[test]
    fn plan027_m3_replays_proposed_put_after_leadership_transfer() {
        let rows = include_str!("../fixtures/imap_put_proposed_rows.jsonl");
        for line in rows.lines() {
            let row: Value = serde_json::from_str(line).unwrap();
            replay_server_row(&row).unwrap_or_else(|error| panic!("{}: {error}", row["case"]));
        }
    }

    #[test]
    fn plan027_m3_replays_captured_redeliveries() {
        let Some(file) = std::env::var_os("PLAN027_F1A_M3_FIXTURES") else {
            return;
        };
        let input = std::fs::read_to_string(file).unwrap();
        let mut count = 0;
        for line in input.lines() {
            let row: Value = serde_json::from_str(line).unwrap();
            replay_server_row_with_redelivery(&row, true)
                .unwrap_or_else(|error| panic!("{}: {error}", row["case"]));
            count += 1;
        }
        assert_eq!(count, 8);
        eprintln!("M3 replayed {count} captured redelivery schedules");
    }

    #[test]
    fn plan027_m3_redelivery_order_includes_predecessor_and_entered_confirmations() {
        let cases = [
            (
                include_str!("../fixtures/imap_put_catchup_rows.jsonl"),
                "PredecessorApplyRetried",
                true,
            ),
            (
                include_str!("../fixtures/imap_put_election_rows.jsonl"),
                "CancelledTransferDuringProbe",
                false,
            ),
        ];
        let fixtures = reinstall_fixtures();
        let lost = fixtures
            .iter()
            .find(|row| row["case"] == "RedeliveryThenReinstall { lost: true }")
            .unwrap();
        let mut results = Vec::new();
        for (input, case, predecessor) in cases {
            let row = if predecessor {
                input
                    .lines()
                    .map(|line| serde_json::from_str::<Value>(line).unwrap())
                    .find(|row| row["case"] == case)
                    .unwrap()
            } else {
                election_server_row(case)
            };
            assert_eq!(replay_server_row(&row), Ok(()), "{case}");
            let mut path = captured_path(&row).unwrap();
            let witness = captured_path(lost).unwrap();
            let started = witness
                .events
                .into_iter()
                .find(is_redelivery_start)
                .unwrap();
            path.events.insert(path.events.len() - 1, started);
            let mut owner = captured_owner_rows(&row, &path);
            let start = owner
                .iter()
                .position(|row| {
                    matches!(
                        row.event,
                        Event::Entered {
                            attempt: Some(_),
                            ..
                        }
                    )
                })
                .unwrap();
            let at = if predecessor { owner.len() } else { start };
            let mut redelivery: Vec<_> = captured_owner_rows(lost, &path)
                .into_iter()
                .skip(3)
                .take(3)
                .collect();
            let count = redelivery.len();
            assert_eq!(count, 3);
            for row in &mut owner[at..] {
                row.line += count;
            }
            for (offset, row) in redelivery.iter_mut().enumerate() {
                row.line = at + offset + 1;
            }
            results.push((case, validate_read_order(&path, &owner, &redelivery)));
            let swapped = if predecessor { start } else { owner.len() };
            for row in &mut owner[start..] {
                if predecessor {
                    row.line += count;
                } else {
                    row.line -= count;
                }
            }
            for (offset, row) in redelivery.iter_mut().enumerate() {
                row.line = swapped + offset + 1;
            }
            let error = validate_read_order(&path, &owner, &redelivery);
            eprintln!("{case} swapped: {error:?}");
            assert_eq!(error, Err("invalid_server_trace_order"), "{case} swapped");
        }
        assert_eq!(results, cases.map(|(_, case, _)| (case, Ok(()))));
    }

    fn reinstall_fixtures() -> Vec<Value> {
        let input = match std::env::var_os("PLAN027_F1A_REINSTALL_FIXTURES") {
            Some(file) => std::fs::read_to_string(file).unwrap().into(),
            None => std::borrow::Cow::Borrowed(include_str!(
                "../fixtures/imap_put_redelivery_reinstall_rows.jsonl"
            )),
        };
        input
            .lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect()
    }

    #[test]
    fn plan027_m3_lost_redelivery_requires_issued_authority_and_current_proposal() {
        let fixtures = reinstall_fixtures();
        let row = fixtures
            .iter()
            .find(|row| row["case"] == "RedeliveryThenReinstall { lost: true }")
            .unwrap();
        assert_eq!(replay_server_row_with_redelivery(row, true), Ok(()));
        let repeat = row["reads"]
            .as_array()
            .unwrap()
            .iter()
            .position(|read| read["redelivery_of"].is_string())
            .unwrap();
        let mut results = Vec::new();
        for (field, value) in [
            ("generation", json!(1)),
            ("leader", json!(1)),
            ("term", json!(3)),
            ("storage", json!("image_unverified")),
            (
                "proposal",
                row["path"]["continuity"]["proposals"][1]["proof_context"].clone(),
            ),
            ("refused", json!("read_index_refused")),
            ("configuration", json!(6)),
            ("finished generation", json!(999)),
        ] {
            let mut forged = row.clone();
            match field {
                "configuration" => {
                    forged["reads"][repeat + 1]["authority"]["configuration_index"] = value.clone();
                    forged["reads"][repeat + 2]["retired_authority"]["configuration_index"] = value;
                }
                "finished generation" => {
                    forged["reads"][repeat + 2]["put_generation"] = value;
                }
                "generation" => forged["reads"][repeat + 1]["installed_put"][2] = value,
                "leader" => {
                    // Keep the terminal diagnostics consistent with the forged issue.
                    forged["reads"][repeat + 1]["authority"]["leader"] = value.clone();
                    forged["reads"][repeat + 2]["retired_authority"]["leader"] = value;
                }
                "term" => {
                    forged["path"]["events"]
                        .as_array_mut()
                        .unwrap()
                        .iter_mut()
                        .find(|event| {
                            event["stage"] == "redelivery" && event["outcome"] == "started"
                        })
                        .unwrap()["term"] = value.clone();
                    forged["reads"][repeat + 1]["authority"]["term"] = value.clone();
                    forged["reads"][repeat + 2]["retired_authority"]["term"] = value;
                }
                "storage" | "refused" => {
                    forged["path"]["events"]
                        .as_array_mut()
                        .unwrap()
                        .iter_mut()
                        .find(|event| {
                            event["stage"] == "redelivery" && event["outcome"] == "cut_changed"
                        })
                        .unwrap()["outcome"] = value;
                }
                "proposal" => {
                    let bytes: [u8; 16] = serde_json::from_value(value).unwrap();
                    forged["reads"][repeat]["redelivery_of"] =
                        json!(format!("{:032x}", u128::from_be_bytes(bytes)));
                }
                _ => unreachable!(),
            }
            let result = replay_server_row_with_redelivery(&forged, true);
            eprintln!("lost redelivery, {field}: {result:?}");
            results.push((field, result));
        }
        assert_eq!(
            results,
            [
                "generation",
                "leader",
                "term",
                "storage",
                "proposal",
                "refused",
                "configuration",
                "finished generation"
            ]
            .map(|field| { (field, Err("invalid_redelivery_read")) })
        );
    }

    #[test]
    fn plan027_m3_accepts_a_put_cancelled_while_it_prepares_a_redelivery() {
        for row in reinstall_fixtures() {
            let mut path = captured_path(&row).unwrap();
            let owner = captured_owner_rows(&row, &path);
            let start = owner
                .iter()
                .position(|row| {
                    matches!(
                        row.event,
                        Event::Entered {
                            redelivery_of: Some(_),
                            ..
                        }
                    )
                })
                .unwrap();
            let read = &owner[start..start + 3];
            let started = path.events.iter().position(is_redelivery_start).unwrap();
            path.events.truncate(started + 2);
            // Keep only what the owner had recorded when the caller left.
            let watch = path.continuity.as_mut().unwrap().as_object_mut().unwrap();
            watch.remove("redeliveries");
            for (stage, outcome, accepted) in [
                ("decision", "cancelled", true),
                ("deadline", "expired", true),
                ("redelivery", "cut_changed", true),
                ("redelivery", "read_index_refused", false),
                ("certificate", "waiting", false),
            ] {
                path.events[started + 1].stage = stage.into();
                path.events[started + 1].outcome = outcome.into();
                assert_eq!(
                    validate_redelivery_reads(&path, read).is_ok(),
                    accepted,
                    "{} {stage}/{outcome}",
                    row["case"]
                );
            }
        }
    }

    #[test]
    fn plan027_m3_replays_redelivery_before_reinstall() {
        let mut cases = BTreeSet::new();
        let mut cluster_results = Vec::new();
        for row in reinstall_fixtures() {
            replay_server_row_with_redelivery(&row, true)
                .unwrap_or_else(|error| panic!("{}: {error}", row["case"]));
            let mut forged = row.clone();
            let reads = forged["reads"].as_array_mut().unwrap();
            let repeat = reads
                .iter()
                .position(|row| row["redelivery_of"].is_string())
                .unwrap();
            let completed = reads[repeat + 2]["outcome"] == "completed";
            assert_ne!(
                completed,
                row["case"] == "RedeliveryThenReinstall { lost: true }"
            );
            cases.insert(completed);
            let reinstall = reads
                .iter_mut()
                .find(|row| {
                    row["installed_put"]
                        .as_array()
                        .is_some_and(|binding| binding[1] == 2)
                })
                .unwrap();
            reinstall["installed_put"][1] = json!(1);
            assert_eq!(
                replay_server_row_with_redelivery(&forged, true),
                Err("invalid_installed_read_binding"),
            );
            let path = captured_path(&row).unwrap();
            let watch = path.continuity.as_ref().unwrap();
            let observed = &watch["effects"][0];
            let cut = &observed["cut"];
            let after = &observed["after"];
            let (_, hash) = redelivery_hashes(serde_json::from_value(after.clone()).unwrap());
            let epoch = json!({"run":"reinstall", "node":cut["node"], "index":cut["index"],
                "entry_term":cut["term"], "hash":hash, "result":"unchanged"});
            let effect = json!({"run":"reinstall", "data":{"node":cut["node"], "index":cut["index"],
                "entry_term":cut["term"], "entry_sha256":hash, "proposal":after,
                "before":observed["before"], "after":after, "result":"effective"}});
            let records = OwnerRecords::from([(
                (9, 1),
                InvocationRows {
                    put_path: vec![ServerRow {
                        member_slot: 1,
                        line: 10,
                        record: captured_path(&row).unwrap(),
                    }],
                    ..InvocationRows::default()
                },
            )]);
            assert!(cluster_redelivery_errors_for_payloads(
                &records,
                std::slice::from_ref(&epoch),
                std::slice::from_ref(&effect),
                &[],
            )
            .is_empty());
            let excluded = &watch["invalidations"][0]["prefix"];
            let (_, old_hash) =
                redelivery_hashes(serde_json::from_value(excluded.clone()).unwrap());
            let old_epoch = json!({"run":"reinstall", "node":cut["node"],
                "index":cut["index"].as_u64().unwrap() + 1, "entry_term":cut["term"],
                "hash":old_hash, "result":"duplicate"});
            let late = json!({"run":"reinstall", "data":{"node":old_epoch["node"],
                "index":old_epoch["index"], "entry_term":old_epoch["entry_term"],
                "entry_sha256":old_hash, "proposal":excluded,
                "before":after, "after":after, "result":"duplicate"}});
            assert!(
                cluster_redelivery_errors_for_payloads(
                    &records,
                    &[epoch.clone(), old_epoch.clone()],
                    &[effect.clone(), late.clone()],
                    &[],
                )
                .is_empty(),
                "late excluded proposal is a duplicate"
            );

            let mut effective_epoch = old_epoch.clone();
            effective_epoch["result"] = json!("unchanged");
            let mut effective = late.clone();
            effective["data"]["before"] = watch["invalidations"][0]["prior"].clone();
            effective["data"]["after"] = excluded.clone();
            effective["data"]["result"] = json!("effective");
            let mut unnamed = effective.clone();
            unnamed["data"].as_object_mut().unwrap().remove("proposal");
            let mut renamed = effective.clone();
            renamed["data"]["proposal"]["version"] = json!(99);
            let mut unknown = late;
            unknown["data"]["result"] = json!("unknown");
            for (name, epoch_row, effect_row) in [
                (
                    "effective row without a proposal",
                    effective_epoch.clone(),
                    unnamed,
                ),
                (
                    "effective row of another proposal",
                    effective_epoch.clone(),
                    renamed,
                ),
                ("effective excluded proposal", effective_epoch, effective),
                ("unknown result on excluded proposal", old_epoch, unknown),
            ] {
                let errors = cluster_redelivery_errors_for_payloads(
                    &records,
                    &[epoch.clone(), epoch_row],
                    &[effect.clone(), effect_row],
                    &[],
                );
                let error = errors.first().map(|row| row["error"].clone());
                eprintln!("{} {name}: {error:?}", row["case"]);
                cluster_results.push(error);
            }
            for errors in [
                cluster_redelivery_errors_for_payloads(&records, &[epoch], &[], &[]),
                cluster_redelivery_errors_for_payloads(&records, &[], &[effect], &[]),
            ] {
                assert_eq!(errors[0]["error"], "invalid_cluster_redelivery_effect");
            }
        }
        assert_eq!(cases, [false, true].into());
        assert_eq!(
            cluster_results,
            vec![Some(json!("invalid_cluster_redelivery_effect")); 8]
        );
    }

    #[test]
    fn plan027_m3_preserves_redelivery_evidence() {
        let Some(file) = std::env::var_os("PLAN027_F1A_M3_FIXTURES") else {
            return;
        };
        let input = std::fs::read_to_string(file).unwrap();
        let row: Value = serde_json::from_str(input.lines().next().unwrap()).unwrap();
        assert_eq!(replay_server_row_with_redelivery(&row, true), Ok(()));
        let generation = writer_generation(1);
        let reply = json!(reply(ReplyKind::Mutation, Some(0), Some(true)));
        let reads = row["reads"].as_array().unwrap();
        let path = row["path"].to_string();
        let log = reads
            .iter()
            .map(|read| format!("{PREFIX}{generation} 7 {read}\n"))
            .collect::<String>();
        let temp = tempfile::tempdir().unwrap();
        for slot in 0..3 {
            std::fs::write(
                temp.path().join(format!("member-{slot}.log")),
                if slot == 1 {
                    format!("{log}{PUT_PATH_PREFIX}{generation} 7 {path}\n{REPLY_PREFIX}{generation} 7 {reply}\n")
                } else {
                    String::new()
                },
            )
            .unwrap();
        }
        let (owner, errors) = owner_records(temp.path()).unwrap();
        let mut rewound = row.clone();
        rewound["reads"].as_array_mut().unwrap().rotate_left(3);
        let report = reconcile(capture(0), [attempt(1, "applied")], owner, errors.clone());
        let call = &report["calls"][0];
        let failures = [
            (
                replay_server_row_with_redelivery(&rewound, true)
                    == Err("invalid_server_trace_order"),
                "ReadIndex order",
            ),
            (
                call["redelivery"]
                    .as_array()
                    .is_some_and(|rows| rows.len() == 3),
                "reported rows",
            ),
            (
                errors
                    .iter()
                    .any(|row| row["error"] == "invalid_cluster_redelivery_effect"),
                "missing effect evidence",
            ),
        ];
        let failed: Vec<_> = failures
            .into_iter()
            .filter_map(|(ok, name)| (!ok).then_some(name))
            .collect();
        assert!(failed.is_empty(), "{failed:?}");
    }

    #[test]
    fn plan027_m3_rejects_repeated_proposal_and_effect() {
        let row = proposed_server_row("ProposedLeaveThenTransfer");
        let mut repeated = row.clone();
        repeated["path"]["continuity"]["proposals"][1] =
            row["path"]["continuity"]["proposals"][0].clone();
        assert_eq!(
            replay_server_row(&repeated),
            Err("invalid_submitted_put_history")
        );
        let mut repeated = row.clone();
        let effects = repeated["path"]["continuity"]["effects"]
            .as_array_mut()
            .unwrap();
        effects.push(effects[0].clone());
        assert_eq!(
            replay_server_row(&repeated),
            Err("invalid_submitted_put_history")
        );
        for field in ["invalidations", "effects"] {
            let mut missing = row.clone();
            missing["path"]["continuity"]
                .as_object_mut()
                .unwrap()
                .remove(field);
            assert_eq!(
                replay_server_row(&missing),
                Err("invalid_submitted_put_history")
            );
        }
    }

    #[test]
    fn plan027_m3_redelivery_requires_unchanged_logical_proposal_and_fresh_proof() {
        let mut row = proposed_server_row("BeforeEffectTermOnly");
        let path = &mut row["path"];
        let mut cut = path["continuity"]["authority_changes"][1]["cut"].clone();
        for field in ["applied", "commit", "index"] {
            cut[field] = json!(6);
        }
        let proposal = &path["continuity"]["proposals"][0];
        let (command_id_sha256, entry_sha256) =
            redelivery_hashes(serde_json::from_value(proposal["prefix"].clone()).unwrap());
        let redelivery_context = [0x42u8; 16];
        path["continuity"]["redeliveries"] = json!([{
            "original_context": proposal["proof_context"], "prefix": proposal["prefix"],
            "prior": proposal["prior"], "command_id_sha256":command_id_sha256,
            "entry_sha256":entry_sha256, "watch":9, "attempt":1, "generation":2,
            "original_configuration":0, "previous_term":1, "previous_generation":0,
            "proof_context":redelivery_context, "candidate_index":6, "proof_index":6,
            "cut":cut, "remaining_ns":100_000_000, "result":"submitted",
        }]);
        path["events"].as_array_mut().unwrap().splice(17..17, [
            json!({"stage":"redelivery", "outcome":"started", "term":2, "epoch":3, "remaining_us":100000}),
            json!({"stage":"redelivery", "outcome":"submitted", "term":null, "epoch":null, "remaining_us":100000}),
        ]);
        let context = format!("{:032x}", u128::from_be_bytes(redelivery_context));
        let authority = json!({"term":2, "epoch":3, "node":cut["node"],
            "leader":3, "configuration_index":0, "eligible":true});
        let events = [
            json!({"stage":"entered", "redelivery_of":row["path"]["proof_context"],"attempt":1}),
            json!({"stage":"issued","context":context,"authority":authority,"installed_put":[9,1,2]}),
            json!({"stage":"finished","context":context,"index":6,"put_generation":2,
                "outcome":"completed","caller":"completed","retirement":"applied_delivered",
                "retired_authority":authority,"authority_changes":{"configuration_index":false,
                    "eligible":false,"epoch":false,"leader_changed":false,"leader_lost":false,"term":false}}),
        ];
        row["reads"]
            .as_array_mut()
            .unwrap()
            .extend(events.iter().cloned());
        assert_eq!(
            replay_server_row(&row),
            Ok(()),
            "physical repeat is not a new logical proposal"
        );
        for (field, value) in [
            ("previous_term", json!(2)),
            ("previous_generation", json!(2)),
            ("watch", json!(10)),
            ("generation", json!(1)),
            ("original_configuration", json!(1)),
            ("original_context", json!(vec![0u8; 16])),
            (
                "prior",
                row["path"]["continuity"]["proposals"][0]["prefix"].clone(),
            ),
            ("entry_sha256", json!("00".repeat(32))),
            ("proof_index", json!(5)),
            ("remaining_ns", json!(0)),
        ] {
            let mut corrupted = row.clone();
            corrupted["path"]["continuity"]["redeliveries"][0][field] = value;
            assert_eq!(
                replay_server_row(&corrupted),
                Err("invalid_redelivery_history"),
                "{field}"
            );
        }
        for field in ["partition", "epoch", "version", "digest", "previous"] {
            let mut corrupted = row.clone();
            let value = &mut corrupted["path"]["continuity"]["redeliveries"][0]["prefix"][field];
            if let Some(number) = value.as_u64() {
                *value = json!(number + 1);
            } else {
                value[0] = json!(255);
            }
            assert_eq!(
                replay_server_row(&corrupted),
                Err("invalid_redelivery_history"),
                "{field}"
            );
        }
        let mut changed_configuration = row.clone();
        changed_configuration["path"]["continuity"]["redeliveries"][0]["cut"]
            ["configuration_index"] = json!(7);
        assert_eq!(
            replay_server_row(&changed_configuration),
            Err("invalid_redelivery_history")
        );
        let mut duplicate = row.clone();
        let watch = &mut duplicate["path"]["continuity"];
        watch["effects"][0]["before"] = watch["effects"][0]["after"].clone();
        assert_eq!(
            replay_server_row(&duplicate),
            Err("invalid_submitted_put_history"),
            "duplicate is not an effect"
        );
        let mut hidden = row.clone();
        hidden["path"]["continuity"]
            .as_object_mut()
            .unwrap()
            .remove("proposals");
        assert!(
            replay_server_row(&hidden).is_err(),
            "original logical proposal is required"
        );

        let path = captured_path(&row).unwrap();
        let mut records = OwnerRecords::new();
        for (i, event) in events.iter().enumerate() {
            add_log_row(&mut records, 1, i + 1, &format!("{PREFIX}9 1 {event}")).unwrap();
        }
        assert_eq!(
            validate_redelivery_reads(&path, &records[&(9, 1)].redelivery),
            Ok(vec![context.as_str()])
        );
        assert_eq!(
            validate_redelivery_reads(&path, &[]),
            Err("invalid_redelivery_read"),
            "read assigned to another invocation"
        );

        let run = "redelivery";
        let prefix = &row["path"]["continuity"]["proposals"][0]["prefix"];
        let hash = &row["path"]["continuity"]["redeliveries"][0]["entry_sha256"];
        let epoch = |node: u64, index: u64, result: &str| json!({"run":run,"node":node,"index":index,"entry_term":2,"hash":hash,"result":result});
        let effect = |node: u64, index: u64, before: Value, result: &str| {
            json!({"run":run,"data":{"node":node,"index":index,"entry_term":2,
                "entry_sha256":hash,"proposal":prefix,"before":before,"after":prefix,"result":result}})
        };
        records.get_mut(&(9, 1)).unwrap().put_path.push(ServerRow {
            member_slot: 1,
            line: 4,
            record: path,
        });
        let effects = [
            effect(2, 7, Value::Null, "effective"),
            effect(3, 7, Value::Null, "effective"),
            effect(3, 8, prefix.clone(), "duplicate"),
        ];
        let epochs = [
            epoch(2, 7, "unchanged"),
            epoch(3, 7, "unchanged"),
            epoch(3, 8, "duplicate"),
        ];
        assert!(
            cluster_redelivery_errors_for_payloads(&records, &epochs, &effects, &[]).is_empty()
        );
        let mut double = effects;
        double[2] = effect(3, 8, Value::Null, "effective");
        let mut epochs = epochs;
        epochs[2] = epoch(3, 8, "unchanged");
        assert_eq!(
            cluster_redelivery_errors_for_payloads(&records, &epochs, &double, &[])[0]["error"],
            "invalid_cluster_redelivery_effect",
            "two distinct journal indices cannot both be effects"
        );
    }

    #[test]
    fn plan027_m3_rejects_impossible_submitted_authority_phases() {
        let captured = proposed_server_row("BeforeEffectTermOnly");
        assert_eq!(replay_server_row(&captured), Ok(()));
        let mut accepted = Vec::new();
        for phase in ["proposal_expired", "unknown"] {
            let mut row = captured.clone();
            row["path"]["continuity"]["authority_changes"][0]["phase"] = json!(phase);
            if replay_server_row(&row).is_ok() {
                accepted.push(phase);
            }
        }
        let mut row = proposed_server_row("ProposedLeaveThenTransfer");
        let term = row["path"]["continuations"][1]["prepared"]["term"]
            .as_u64()
            .unwrap();
        row["path"]["continuity"]["invalidations"][0]["transition"]["cut"]["term"] =
            json!(term + 1);
        if replay_server_row(&row).is_ok() {
            accepted.push("invalidation after the installation term");
        }
        assert!(
            accepted.is_empty(),
            "accepted impossible history: {accepted:?}"
        );
    }

    #[test]
    fn plan027_m3_rejects_proposed_image_of_a_different_writer() {
        for (case, value) in [
            ("BeforeEffectTermOnly", b"first".as_slice()),
            ("ProposedLeaveThenTransfer", b"new".as_slice()),
        ] {
            let mut row = proposed_server_row(case);
            row["value_sha256"] = json!(super::super::super::sha256_hex(value));
            assert_eq!(replay_server_row(&row), Ok(()));
            for image in row["path"]["continuity"]["proposed_images"]
                .as_array_mut()
                .unwrap()
            {
                image["value_sha256"] =
                    json!(<[u8; 32]>::from(sha2::Sha256::digest(b"second writer")));
            }
            assert_eq!(
                replay_server_row(&row),
                Err("invalid_proposed_value_digest")
            );
        }
    }

    #[test]
    fn plan027_m3_accepts_effect_after_leader_removal_for_one_and_two_writers() {
        let fixtures = [
            ("EffectAfterLeaderRemoved", b"first".as_slice()),
            ("OtherEffectAfterLeaderRemoved", b"second writer".as_slice()),
        ];
        for writers in 1..=fixtures.len() {
            let mut records = OwnerRecords::new();
            let mut attempts = Vec::new();
            let expected = fixtures.map(|(_, value)| super::super::super::sha256_hex(value));
            for (index, &(case, _)) in fixtures[..writers].iter().enumerate() {
                let slot = (index + 1) as u8;
                let row = proposed_server_row(case);
                let path = captured_path(&row).unwrap();
                let mut owner = captured_owner_rows(&row, &path);
                for event in &mut owner {
                    event.member_slot = slot;
                }
                let partition = path.replication.as_ref().unwrap().prefix.partition;
                let line = owner.len() + 1;
                records.insert(
                    (writer_generation(slot), 7),
                    InvocationRows {
                        forwarded: None,
                        redelivery: Vec::new(),
                        owner,
                        put_path: vec![ServerRow {
                            member_slot: slot,
                            line,
                            record: path,
                        }],
                        reply: vec![ServerRow {
                            member_slot: slot,
                            line: line + 1,
                            record: reply(ReplyKind::Mutation, Some(0), Some(true)),
                        }],
                        ..Default::default()
                    },
                );
                attempts.push(WriterAttempt {
                    partition,
                    value_sha256: Some(&expected[index]),
                    ..attempt(slot, "applied")
                });
            }
            let mut sdk = capture(0);
            if writers == 1 {
                sdk.rows.truncate(sdk_slot(2, 1));
            }
            let report = reconcile(sdk, attempts, records, Vec::new());
            assert_eq!(report["errors"], json!([]), "{writers} writers");
        }
    }

    #[test]
    fn plan027_m3_successor_watch_is_bound_to_the_predecessor_read() {
        let mut row = proposed_server_row("SuccessorElectionThenConfiguration");
        assert_eq!(replay_server_row(&row), Ok(()));
        row["path"]["continuity"]["registration"]["cut"]["term"] =
            row["path"]["continuations"][0]["authority"]["term"].clone();
        assert_eq!(replay_server_row(&row), Err("invalid_successor_watch"));
    }

    fn proposed_server_row(case: &str) -> Value {
        include_str!("../fixtures/imap_put_proposed_rows.jsonl")
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .find(|row| row["case"] == case)
            .unwrap_or_else(|| panic!("missing {case}"))
    }

    fn installed_server_row(case: &str) -> Value {
        include_str!("../fixtures/imap_put_installed_rows.jsonl")
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .find(|row| row["case"] == case)
            .unwrap_or_else(|| panic!("missing {case}"))
    }

    #[test]
    fn plan027_m3_rejects_initial_proof_after_watching_generation_changes() {
        let mut row = installed_server_row("LeaderGapBeforeProposal");
        let path = &mut row["path"];
        path.as_object_mut().unwrap().remove("continuations");
        path.as_object_mut().unwrap().remove("proposed_images");
        let continuity = path["continuity"].as_object_mut().unwrap();
        continuity.remove("proposals");
        continuity.remove("effects");
        continuity.get_mut("proposal").unwrap()["proof_context"] =
            continuity["fresh_install"]["proof_context"].clone();
        path["replica_applies"][0]["attempt"] = json!(0);
        path["events"]
            .as_array_mut()
            .unwrap()
            .retain(|event| event["stage"] != "continuation");
        row["reads"].as_array_mut().unwrap().truncate(3);
        assert_eq!(
            replay_server_row(&row),
            Err("invalid_installed_proposal_history")
        );
    }

    #[test]
    fn plan027_m3_rejects_missing_flush_before_retaining_reinstalled_image() {
        let mut row = installed_server_row("InstalledTransferAfterReinstall");
        let path = &mut row["path"];
        path["continuations"][0]["durable"] = json!(false);
        path["continuations"][1]["image"] = json!(1);
        path["events"].as_array_mut().unwrap().retain(|event| {
            event["stage"] != "continuation"
                || !matches!(event["outcome"].as_str(), Some("flush_started" | "durable"))
        });
        assert_eq!(
            replay_server_row(&row),
            Err("invalid_continuation_durability")
        );
    }

    #[test]
    fn plan027_m3_installed_read_retirement_checks_the_removed_leader_and_configuration() {
        let change: ConfirmationAuthorityChange = serde_json::from_value(json!({
            "watch": 1, "partition": 2, "generation": 1, "reason": "leader_removed",
            "phase": "watching", "role": "follower", "source": ["configuration", 0, 0],
            "previous": {"term": 4, "leader": 3, "epoch": 5, "configuration_index": 6},
            "cut": {"node": 1, "term": 4, "leader": 0, "epoch": 5, "configuration_index": 7,
                "applied": 7, "commit": 7, "index": 7}
        }))
        .unwrap();
        let retired = Authority {
            node: 1,
            term: 4,
            leader: Some(3),
            epoch: 5,
            configuration_index: 7,
            eligible: true,
        };
        assert!(retires_in_installed_generation(&change, retired));
        assert!(!retires_in_installed_generation(
            &change,
            Authority {
                leader: Some(2),
                ..retired
            }
        ));
        assert!(!retires_in_installed_generation(
            &change,
            Authority {
                configuration_index: 6,
                ..retired
            }
        ));
    }

    #[test]
    fn plan027_m3_rejects_missing_or_mixed_installed_put_evidence() {
        let initial: Value = serde_json::from_str(
            include_str!("../fixtures/imap_put_installed_rows.jsonl")
                .lines()
                .next()
                .unwrap(),
        )
        .unwrap();
        assert_eq!(initial["case"], "InstalledLeaveThenTransfer");
        let final_attempt = "/path/continuations/1";
        for (pointer, replacement) in [
            ("/path/continuity/proposal_refusals", json!([])),
            ("/path/continuity/proposal_refusals/0/entered", json!(true)),
            ("/path/continuity/proposal_refusals/0/cut/term", json!(9)),
            ("/path/continuity/authority_changes/0/generation", json!(2)),
            (
                "/path/continuity/authority_changes/0/phase",
                json!("applied"),
            ),
            ("/path/continuity/authority_changes/0/source/1", json!(999)),
            ("/path/continuity/authority_changes/0/source", Value::Null),
            (
                "/path/continuity/fresh_install/prepare_started",
                json!(false),
            ),
            ("/path/continuity/proposal/generation", json!(0)),
            ("/path/continuity/proposal/entered", json!(false)),
            ("/path/continuity/effect_index", Value::Null),
            ("/path/continuations/0/durable", json!(true)),
            ("/path/continuations/1/prepared/scope_matches", json!(false)),
            ("/path/continuations/1/prepared/admitted", json!(false)),
            ("/path/continuations/1/local_image_exact", json!(false)),
            ("/path/continuations/1/durable", json!(false)),
            (
                "/path/continuations/1/probes/0/response/echo/epoch",
                json!(3),
            ),
            ("/path/replica_applies/1/attempt", json!(1)),
            ("/path/decision_remaining_ns", json!(0)),
            ("/path/continuations/1/authority/commit_term", json!(0)),
            ("/path/continuations/1/authority/term", json!(9)),
            ("/path/continuations/1/authority/generation", json!(0)),
            ("/path/continuations/1/authority/watch", json!(999)),
            (
                "/path/continuations/1/authority/remaining_ns",
                json!(3_000_000_000u64),
            ),
            ("/path/continuations/1/authority/waited_ns", json!(999)),
            (
                "/path/continuations/1/authority/previous_context",
                json!("unbound"),
            ),
            ("/reads/7/installed_put/2", json!(0)),
            ("/reads/5/put_generation", json!(0)),
        ] {
            let mut row = initial.clone();
            *row.pointer_mut(pointer)
                .unwrap_or_else(|| panic!("missing fixture field {pointer}")) = replacement;
            assert!(
                replay_server_row(&row).is_err(),
                "accepted corruption of {pointer}"
            );
        }
        let mut row = initial.clone();
        row.pointer_mut(final_attempt)
            .unwrap()
            .as_object_mut()
            .unwrap()
            .remove("authority");
        assert!(replay_server_row(&row).is_err());

        let mut row = initial.clone();
        let events = row["path"]["events"].as_array_mut().unwrap();
        let proposed = events
            .iter()
            .position(|event| event["stage"] == "proposal" && event["outcome"] == "admitted")
            .unwrap();
        events.splice(
            proposed - 1..proposed - 1,
            [events[proposed - 1].clone(), events[proposed].clone()],
        );
        assert!(
            replay_server_row(&row).is_err(),
            "accepted a second proposal"
        );
    }

    #[test]
    fn plan027_owner_continuation_replays_captured_server_rows() {
        let Some(file) = std::env::var_os("PLAN027_5A_M3_FIXTURES") else {
            eprintln!("M3 PLAN027_5A_M3_FIXTURES=<unset> rows=0");
            return;
        };
        let data = std::fs::read_to_string(&file).unwrap();
        eprintln!(
            "M3 PLAN027_5A_M3_FIXTURES={file:?} rows={}",
            data.lines().count()
        );
        let mut cases = BTreeSet::new();
        for row in data.lines() {
            let row: Value = serde_json::from_str(row).unwrap();
            let case = row["case"].as_str().unwrap();
            replay_server_row(&row).unwrap_or_else(|error| panic!("{case}: {error}"));
            cases.insert(case.to_string());
        }
        for case in [
            "Flush",
            "Ack",
            "Configuration",
            "BackupBehindAfterFlush",
            "StartBefore",
            "FirstApplied",
            "Predecessor",
        ] {
            assert!(cases.contains(case), "missing {case}");
        }
    }

    #[test]
    fn plan027_m3_recovery_needs_its_own_registration_and_revocation_time() {
        let captured = catchup_server_row("CatchupRepeatedApply");
        for field in ["result", "partition", "prior"] {
            let mut row = captured.clone();
            let registration = &mut row["path"]["continuity"]["registration"];
            registration[field] = match field {
                "result" => json!("refused"),
                "partition" => json!(registration["partition"].as_u64().unwrap() + 1),
                _ => captured["path"]["replication"]["prefix"].clone(),
            };
            assert_eq!(
                replay_successful_server_row(&row, 1),
                Err("invalid_replication_cut"),
                "{field}"
            );
        }
        let mut row = catchup_server_row("CatchupNewTerm");
        assert!(row["path"]["watch_revoked_remaining_ns"].is_u64());
        row["path"]["watch_revoked_remaining_ns"] = Value::Null;
        assert_eq!(
            replay_server_row(&row),
            Err("invalid_replica_recovery_authority")
        );
    }

    #[test]
    fn plan027_m3_rejects_a_new_cut_after_a_damaged_probe() {
        // The second backup refused the first cut. A new cut may follow a failed
        // probe, but never one whose reply was damaged or never arrived.
        let mut row = catchup_server_row("CatchupReinstallTwo");
        assert_eq!(replay_server_row(&row), Ok(()));
        let path = &mut row["path"];
        let context = path["proof_context"].clone();
        let configuration = path["replication"]["configuration_index"].clone();
        let prior = path["replication"]["prior"].clone();
        path["continuations"][0]["previous_acks"]
            .as_array_mut()
            .unwrap()
            .pop();
        let events = path["events"].as_array_mut().unwrap();
        let proposal = events
            .iter()
            .position(|event| event["stage"] == "proposal")
            .unwrap();
        events.drain(proposal..proposal + 2);
        events[proposal - 1]["outcome"] = json!("failed");
        let failed = events[proposal - 1]["remaining_us"].as_u64().unwrap() * 1000;
        let refused = &mut path["replica_applies"][1];
        assert_eq!(
            (&refused["attempt"], &refused["slot"]),
            (&json!(0), &json!(1))
        );
        refused["response"] = Value::Null;
        refused["error"] = json!("call");
        let prefix = refused["expected"]["prefix"].clone();
        refused["recovery"] = json!({
            "configuration_index": configuration, "context": context,
            "image_checked_remaining_ns": null,
            "probes": [{
                "request": {
                    "epoch": prefix["epoch"], "partition": prefix["partition"],
                    "required": prior, "target": refused["expected"]["replica"], "wave": null,
                    "started_remaining_ns": failed - 5_000_000,
                    "finished_remaining_ns": failed - 5_000_000,
                },
                "response": "call", "slot": 1,
            }],
        });
        assert_eq!(replay_server_row(&row), Ok(()));
        let mut unanswered = row.clone();
        let probe = &mut row["path"]["replica_applies"][1]["recovery"]["probes"][0];
        probe["response"] = json!("decode");
        assert_eq!(replay_server_row(&row), Err("invalid_replica_apply_cut"));
        let probe = &mut unanswered["path"]["replica_applies"][1]["recovery"]["probes"][0];
        probe["response"] = Value::Null;
        probe["request"]["finished_remaining_ns"] = Value::Null;
        assert_eq!(
            replay_server_row(&unanswered),
            Err("invalid_replica_apply_cut")
        );
    }

    fn catchup_server_row(case: &str) -> Value {
        let data = include_str!("../fixtures/imap_put_catchup_rows.jsonl");
        eprintln!(
            "M3 fixtures/imap_put_catchup_rows.jsonl rows={} case={case}",
            data.lines().count()
        );
        data.lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .find(|row| row["case"] == case)
            .unwrap_or_else(|| panic!("missing {case}"))
    }

    #[test]
    fn plan027_m3_allows_wait_started_before_term_revocation() {
        let row = catchup_server_row("CatchupNewTerm");
        assert_eq!(replay_server_row(&row), Ok(()));
        // Even an asserted exact image cannot authorise another Apply after
        // the term changed during the held probe.
        let mut row = row;
        let path = &mut row["path"];
        let applies = path["replica_applies"].as_array_mut().unwrap();
        let failed = applies.last_mut().unwrap();
        let recovery = &mut failed["recovery"];
        let remaining = recovery["probes"][0]["request"]["finished_remaining_ns"]
            .as_u64()
            .unwrap();
        recovery["image_checked_remaining_ns"] = json!(remaining);
        let mut repeated = failed.clone();
        repeated["recovery"] = Value::Null;
        applies.push(repeated);
        let events = path["events"].as_array_mut().unwrap();
        let decision = events.pop().unwrap();
        for outcome in ["started", "failed"] {
            let mut item = event("backup", outcome, None);
            item["remaining_us"] = json!(remaining / 1000);
            events.push(item);
        }
        events.push(decision);
        assert_eq!(replay_server_row(&row), Err("invalid_replica_apply_retry"));
    }

    #[test]
    fn plan027_m3_uses_the_successor_read_after_predecessor_completion() {
        let mut row = catchup_server_row("PredecessorApplyRetried");
        let path = &mut row["path"];
        let old = path["proof_context"].clone();
        let current = path["predecessor_read"]["context"].clone();
        assert_ne!(old, current);
        assert_eq!(path["replica_applies"][0]["recovery"]["context"], current);
        assert_eq!(replay_server_row(&row), Ok(()));
        row["path"]["replica_applies"][0]["recovery"]["context"] = old;
        assert_eq!(
            replay_server_row(&row),
            Err("invalid_replica_recovery_authority")
        );
    }

    #[test]
    fn plan027_m3_checks_each_coverage_result_against_its_event() {
        let mut row = catchup_server_row("CatchupReinstallTwo");
        assert_eq!(replay_server_row(&row), Ok(()));
        let events = row["path"]["events"].as_array_mut().unwrap();
        let exact = events
            .iter()
            .position(|event| event["outcome"] == "coverage_exact")
            .unwrap();
        let refused = events
            .iter()
            .position(|event| event["outcome"] == "coverage_refused")
            .unwrap();
        assert_eq!(refused, exact + 1);
        events[exact]["outcome"] = json!("coverage_refused");
        events[refused]["outcome"] = json!("coverage_exact");
        assert_eq!(
            replay_server_row(&row),
            Err("invalid_continuation_coverage")
        );
    }

    #[test]
    fn joins_real_identity_columns_even_when_connections_reuse_correlation() {
        let report = reconcile(capture(0), CALLS, two_writers(), Vec::new());
        assert_eq!(report["complete"], true);
        assert_eq!(
            report["calls"][0]["owner"][1]["event"]["context"],
            CONTEXT_ONE
        );
        assert_eq!(
            report["calls"][1]["owner"][1]["event"]["context"],
            CONTEXT_TWO
        );
        assert_eq!(report["calls"][0]["put_path"][0]["start_epoch"], 5);
        assert_eq!(report["calls"][1]["reply"][0]["applied"], true);
    }

    #[test]
    fn detects_missing_and_repeated_diagnostics() {
        let mut owner = two_writers();
        owner
            .get_mut(&(writer_generation(1), 7))
            .unwrap()
            .owner
            .remove(1);
        owner
            .get_mut(&(writer_generation(2), 7))
            .unwrap()
            .owner
            .extend(owner_rows(2, CONTEXT_TWO));
        let report = reconcile(capture(1), CALLS, owner, Vec::new());
        assert_eq!(report["complete"], false);
        assert_eq!(report["errors"][0]["error"], "repeated_sdk_stage");
        assert_eq!(report["errors"][1]["error"], "owner_context_mismatch");
        assert_eq!(
            report["errors"][2]["error"],
            "missing_or_repeated_owner_stage"
        );

        let mut sdk = capture(0);
        sdk.rows[sdk_slot(1, 1)].invoke_submit_ns = None;
        let report = reconcile(sdk, CALLS, two_writers(), Vec::new());
        assert_eq!(report["errors"][0]["error"], "missing_sdk_submit_or_send");
        assert_eq!(report["errors"][1]["error"], "unmatched_owner_trace");

        let mut owner = two_writers();
        owner
            .get_mut(&(writer_generation(1), 7))
            .unwrap()
            .owner
            .clear();
        owner.get_mut(&(writer_generation(2), 7)).unwrap().owner = owner_rows(1, CONTEXT_TWO);
        let report = reconcile(capture(0), CALLS, owner, Vec::new());
        assert_eq!(report["errors"][0]["error"], "missing_owner_trace");
        assert_eq!(report["errors"][1]["error"], "wrong_owner");

        let mut owner = two_writers();
        let second = owner.get_mut(&(writer_generation(2), 7)).unwrap();
        second.owner = owner_rows(2, CONTEXT_ONE);
        second.put_path[0].record.proof_context = Some(CONTEXT_ONE.to_owned());
        let report = reconcile(capture(0), CALLS, owner, Vec::new());
        assert_eq!(report["errors"][0]["error"], "repeated_raft_context");
    }

    #[test]
    fn refuses_to_infer_an_unrecorded_server_response() {
        let calls = [
            WriterAttempt {
                error_code: Some("Unavailable"),
                retry_advice: Some("Never"),
                peer_rejected: true,
                ..attempt(1, "sdk_error")
            },
            CALLS[1],
        ];
        let refusal = || {
            let mut records = two_writers();
            let rows = records.get_mut(&(writer_generation(1), 7)).unwrap();
            rows.owner.clear();
            rows.put_path[0].record = path(
                None,
                vec![
                    event("owner", "entered", None),
                    event("owner", "write_busy", None),
                    event("decision", "before_apply", None),
                ],
            );
            rows.reply[0].record = reply(
                ReplyKind::None,
                Some(StableErrorCode::StableErrorUnavailable as i32),
                None,
            );
            records
        };
        let mut sdk = capture(0);
        sdk.rows[sdk_slot(1, 1)].invoke_done_ns = None;
        let report = reconcile(sdk, calls, refusal(), Vec::new());
        assert_eq!(report["complete"], true);
        assert_eq!(report["calls"][0]["sdk"]["grpc_decoded_response_ns"], 8);
        assert!(report["calls"][0]["sdk"]["invoke_done_ns"].is_null());

        let mut sdk = capture(0);
        let row = &mut sdk.rows[sdk_slot(1, 1)];
        row.grpc_decoded_response_ns = None;
        row.invoke_done_ns = None;
        let report = reconcile(sdk, calls, refusal(), Vec::new());
        assert_eq!(report["errors"][0]["error"], "missing_sdk_response");
        assert_eq!(report["calls"][0]["reply"][0]["error"], 8);

        let mut sdk = capture(0);
        sdk.rows[sdk_slot(1, 1)].invoke_done_ns = None;
        let mut calls = calls;
        calls[0].peer_rejected = false;
        let report = reconcile(sdk, calls, refusal(), Vec::new());
        assert_eq!(
            report["errors"][0]["error"],
            "sdk_error_without_peer_refusal"
        );

        let mut sdk = capture(0);
        sdk.rows[sdk_slot(1, 1)].invoke_done_ns = None;
        calls[0].peer_rejected = true;
        calls[0].retry_advice = Some("SameConnection");
        let report = reconcile(sdk, calls, refusal(), Vec::new());
        assert_eq!(report["errors"][0]["error"], "hc2_sdk_outcome_mismatch");

        let mut sdk = capture(0);
        let row = &mut sdk.rows[sdk_slot(1, 1)];
        row.grpc_decoded_response_ns = None;
        row.invoke_done_ns = None;
        let calls = [attempt(1, "local_timeout"), CALLS[1]];
        let report = reconcile(sdk, calls, two_writers(), Vec::new());
        assert_eq!(report["complete"], true);
        assert_eq!(report["calls"][0]["sdk_outcome"], "local_timeout");
        assert!(report["calls"][0]["sdk"]["invoke_done_ns"].is_null());
    }

    #[test]
    fn plan012_detects_missing_repeated_wrong_owner_and_out_of_order_rows() {
        let id = (writer_generation(1), 7);
        let mutated = |change: fn(&mut InvocationRows)| {
            let mut rows = two_writers();
            change(rows.get_mut(&id).unwrap());
            reconcile(capture(0), CALLS, rows, Vec::new())
        };
        for (report, error) in [
            (mutated(|r| r.put_path.clear()), "missing_put_path"),
            (mutated(|r| r.reply.clear()), "missing_hc2_reply"),
            (
                mutated(|r| {
                    r.put_path.push(ServerRow {
                        member_slot: 1,
                        line: 6,
                        record: path(Some((3, 5)), success_events()),
                    })
                }),
                "repeated_put_path",
            ),
            (
                mutated(|r| {
                    r.reply.push(ServerRow {
                        member_slot: 1,
                        line: 6,
                        record: reply(ReplyKind::Mutation, Some(0), Some(true)),
                    })
                }),
                "repeated_hc2_reply",
            ),
            (mutated(|r| r.reply[0].member_slot = 2), "wrong_owner"),
            (mutated(|r| r.put_path[0].member_slot = 2), "wrong_owner"),
            (
                mutated(|r| r.reply[0].line = 3),
                "invalid_server_trace_order",
            ),
            (
                mutated(|r| r.owner[2].line = 6),
                "invalid_server_trace_order",
            ),
            (
                mutated(|r| r.reply[0].record.kind = ReplyKind::Unexpected),
                "invalid_hc2_reply",
            ),
            (
                mutated(|r| r.reply[0].record.applied = Some(false)),
                "invalid_hc2_reply",
            ),
        ] {
            assert_eq!(report["complete"], false);
            assert_eq!(report["errors"][0]["error"], error);
        }
        let mut rows = OwnerRecords::new();
        assert_eq!(
            add_log_row(
                &mut rows,
                1,
                4,
                &format!("{PUT_PATH_PREFIX}75101 7 {{\"start_term\":null,\"events\":[]}}"),
            ),
            Err("malformed_put_path_row")
        );
        assert_eq!(
            add_log_row(
                &mut rows,
                1,
                5,
                &format!(
                    "{REPLY_PREFIX}75101 7 {{\"error\":0,\"retry\":1,\"kind\":\"mutation\",\"cancelled\":false}}"
                ),
            ),
            Err("malformed_reply_row")
        );
    }

    #[test]
    fn plan012_requires_every_stage_up_to_the_recorded_exit() {
        let validate = |events| {
            validate_put_path(&path(Some((3, 5)), events), Some(Outcome::Completed), false)
                .map(|(decision, _)| decision.to_owned())
        };
        assert_eq!(validate(success_events()).as_deref(), Ok("success"));
        for index in 0..success_events().len() {
            let mut missing = success_events();
            missing.remove(index);
            assert!(validate(missing).is_err(), "missing event {index}");
            let mut repeated = success_events();
            repeated.insert(index, repeated[index].clone());
            assert!(validate(repeated).is_err(), "repeated event {index}");
        }
        let mut resumed = success_events();
        let mut again = success_events()[5..7].to_vec();
        resumed.splice(7..7, again.iter().cloned());
        assert_eq!(
            validate(resumed.clone()),
            Err("invalid_put_path_order"),
            "a second preparation needs a finished earlier write"
        );
        again.insert(0, event("prepare", "predecessor_finished", None));
        resumed = success_events();
        resumed.splice(7..7, again.iter().cloned());
        assert_eq!(validate(resumed.clone()).as_deref(), Ok("success"));
        resumed.splice(7..7, again);
        assert_eq!(validate(resumed), Err("invalid_put_path_order"));
        let mut busy = success_events()[..7].to_vec();
        for step in ["predecessor_finished", "storage_busy"] {
            busy.push(event("prepare", step, None));
        }
        busy.push(event("decision", "before_apply", None));
        assert_eq!(validate(busy).as_deref(), Ok("before_apply"));
        for step in ["predecessor_failed", "started"] {
            let mut stopped = success_events()[..7].to_vec();
            if step != "started" {
                stopped.push(event("prepare", step, None));
            }
            stopped.push(event("decision", "before_apply", None));
            assert_eq!(
                validate(stopped).is_ok(),
                step == "predecessor_failed",
                "{step}"
            );
        }
        let mut reordered = success_events();
        reordered.swap(12, 14);
        assert_eq!(validate(reordered), Err("invalid_put_path_order"));
        let mut remaining = success_events();
        remaining[4]["remaining_us"] = json!(101);
        assert_eq!(validate(remaining), Err("invalid_put_path_observation"));
        let mut decision = success_events();
        decision[18]["outcome"] = json!("before_apply");
        assert_eq!(validate(decision), Err("unexplained_put_decision"));
    }

    #[test]
    fn plan012_accepts_only_the_evidence_through_each_explicit_refusal() {
        for (prefix, cause, authority, decision) in [
            (5, ("authority", "refused"), Some((3, 6)), "before_apply"),
            (8, ("local_install", "snapshot_capacity"), None, "refused"),
            (8, ("local_install", "failed"), None, "ambiguous"),
            (
                11,
                ("local_authority", "refused"),
                Some((3, 6)),
                "ambiguous",
            ),
            (13, ("backup", "mismatch"), None, "ambiguous"),
            (15, ("proposal", "refused"), Some((3, 6)), "ambiguous"),
            (
                15,
                ("proposal", "runtime_unknown"),
                Some((3, 5)),
                "ambiguous",
            ),
            (
                17,
                ("certificate", "epoch_changed_exact"),
                Some((3, 6)),
                "ambiguous",
            ),
            (
                17,
                ("certificate", "epoch_changed_without_exact"),
                Some((3, 6)),
                "ambiguous",
            ),
            (17, ("deadline", "expired"), None, "ambiguous"),
            (18, ("certificate", "deadline_expired"), None, "ambiguous"),
        ] {
            let mut steps = success_events();
            steps.truncate(prefix);
            let mut cause_event = event(cause.0, cause.1, authority);
            let mut decision_event = event("decision", decision, None);
            if matches!(cause.1, "expired" | "deadline_expired") {
                cause_event["remaining_us"] = json!(0);
                decision_event["remaining_us"] = json!(0);
            }
            steps.push(cause_event);
            steps.push(decision_event);
            let mut proof = path(Some((3, 5)), steps.clone());
            if cause.1 == "refused" {
                proof.fence_refusal = Some(fence_refusal(true, false, false));
            }
            assert_eq!(
                validate_put_path(&proof, Some(Outcome::Completed), false),
                Ok((decision, cause)),
            );
            steps.remove(prefix);
            assert!(
                validate_put_path(&path(Some((3, 5)), steps), Some(Outcome::Completed), false)
                    .is_err()
            );
        }

        let mut steps = success_events();
        steps[17] = event("certificate", "observed", Some((4, 5)));
        assert_eq!(
            validate_put_path(
                &path(Some((3, 5)), steps.clone()),
                Some(Outcome::Completed),
                false
            ),
            Err("unexplained_certificate_term")
        );
        steps.insert(17, event("certificate", "term_changed", Some((4, 5))));
        assert_eq!(
            validate_put_path(
                &path(Some((3, 5)), steps.clone()),
                Some(Outcome::Completed),
                false
            ),
            Ok(("success", ("certificate", "observed")))
        );
        steps[18] = event("certificate", "observed", Some((3, 5)));
        assert_eq!(
            validate_put_path(
                &path(Some((3, 5)), steps.clone()),
                Some(Outcome::Completed),
                false
            ),
            Err("unexplained_certificate_term")
        );
        steps[18] = event("certificate", "observed", Some((4, 6)));
        assert_eq!(
            validate_put_path(
                &path(Some((3, 5)), steps.clone()),
                Some(Outcome::Completed),
                false
            ),
            Err("invalid_put_path_observation")
        );
        steps[17] = event("certificate", "term_changed", Some((4, 6)));
        steps[18] = event("certificate", "observed", Some((4, 5)));
        assert_eq!(
            validate_put_path(
                &path(Some((3, 5)), steps.clone()),
                Some(Outcome::Completed),
                false
            ),
            Err("unexplained_certificate_epoch")
        );
        steps[18] = event("certificate", "epoch_changed_exact", Some((4, 6)));
        steps[19] = event("decision", "ambiguous", None);
        assert_eq!(
            validate_put_path(&path(Some((3, 5)), steps), Some(Outcome::Completed), false),
            Ok(("ambiguous", ("certificate", "epoch_changed_exact")))
        );
    }

    #[test]
    fn plan012_checks_fence_refusal_causes_and_requires_an_observed_authority() {
        let start = Some((3, 5));
        let validate =
            |proof: &PutPath| validate_put_path(proof, Some(Outcome::Completed), false).map(|_| ());
        let mut steps = success_events();
        steps.truncate(5);
        steps.push(event("authority", "refused", None));
        steps.push(event("decision", "before_apply", None));
        assert_eq!(
            validate(&path(start, steps.clone())),
            Err("invalid_put_path_observation")
        );
        steps[5] = event("authority", "refused", start);
        let mut proof = path(start, steps);
        assert_eq!(validate(&proof), Err("invalid_fence_refusal"));
        for (refusal, result) in [
            (
                fence_refusal(false, false, false),
                Err("invalid_fence_refusal"),
            ),
            (
                fence_refusal(true, false, false),
                Err("invalid_fence_refusal"),
            ),
            (
                fence_refusal(false, false, true),
                Err("invalid_fence_refusal"),
            ),
            (fence_refusal(false, true, false), Ok(())),
        ] {
            proof.fence_refusal = Some(refusal);
            assert_eq!(validate(&proof), result);
        }

        let mut steps = success_events();
        steps.truncate(15);
        steps.push(event("proposal", "runtime_unknown", None));
        steps.push(event("decision", "ambiguous", None));
        assert_eq!(
            validate(&path(start, steps.clone())),
            Err("invalid_put_path_observation")
        );
        steps[15] = event("proposal", "refused", start);
        let mut proof = path(start, steps);
        assert_eq!(validate(&proof), Err("invalid_fence_refusal"));
        proof.fence_refusal = Some(fence_refusal(false, false, true));
        assert_eq!(validate(&proof), Ok(()));
    }

    #[test]
    fn plan012_snapshot_capacity_refusal_requires_the_matching_hc2_and_sdk_codes() {
        let id = (writer_generation(1), 7);
        let report = |wire_error, sdk_error_code| {
            let mut rows = two_writers();
            let first = rows.get_mut(&id).unwrap();
            let mut steps = success_events();
            steps.truncate(8);
            steps.push(event("local_install", "snapshot_capacity", None));
            steps.push(event("decision", "refused", None));
            first.put_path[0].record = path(Some((3, 5)), steps);
            first.reply[0].record = reply(ReplyKind::None, Some(wire_error as i32), None);
            let mut sdk = capture(0);
            sdk.rows[sdk_slot(1, 1)].invoke_done_ns = None;
            let calls = [
                WriterAttempt {
                    error_code: Some(sdk_error_code),
                    retry_advice: Some("Never"),
                    peer_rejected: true,
                    ..attempt(1, "sdk_error")
                },
                CALLS[1],
            ];
            reconcile(sdk, calls, rows, Vec::new())
        };
        assert_eq!(
            report(StableErrorCode::StableErrorQuotaExceeded, "QuotaExceeded")["complete"],
            true
        );
        assert_eq!(
            report(StableErrorCode::StableErrorUnavailable, "QuotaExceeded")["errors"][0]["error"],
            "invalid_hc2_reply"
        );
        assert_eq!(
            report(StableErrorCode::StableErrorQuotaExceeded, "Unavailable")["errors"][0]["error"],
            "hc2_sdk_outcome_mismatch"
        );
    }

    #[test]
    fn plan012_distinguishes_read_index_timeout_and_owner_cancellation() {
        let id = (writer_generation(1), 7);
        let mut rows = two_writers();
        let first = rows.get_mut(&id).unwrap();
        first.owner.remove(1);
        first.owner[1].event = Event::Finished {
            put_generation: None,
            context: None,
            outcome: Outcome::Timeout,
            caller: None,
            retirement: None,
            index: None,
            authority_changes: None,
            retired_authority: None,
        };
        first.put_path[0].record = path(
            None,
            vec![
                event("owner", "entered", None),
                event("read_index", "started", None),
                event("read_index", "refused", None),
                event("decision", "before_apply", None),
            ],
        );
        first.reply[0].record = reply(
            ReplyKind::None,
            Some(StableErrorCode::StableErrorDeadlineExceeded as i32),
            None,
        );
        let mut sdk = capture(0);
        sdk.rows[sdk_slot(1, 1)].invoke_done_ns = None;
        let calls = [
            WriterAttempt {
                error_code: Some("DeadlineExceeded"),
                retry_advice: Some("Never"),
                peer_rejected: true,
                ..attempt(1, "sdk_error")
            },
            CALLS[1],
        ];
        let report = reconcile(sdk, calls, rows, Vec::new());
        assert_eq!(report["complete"], true);
        assert_eq!(report["calls"][0]["reply"][0]["error"], 7);

        let mut rows = two_writers();
        let first = rows.get_mut(&id).unwrap();
        first.owner[2].event = Event::Finished {
            put_generation: None,
            context: Some(CONTEXT_ONE.to_owned()),
            outcome: Outcome::Cancelled,
            caller: Some(Caller::Dropped),
            retirement: Some(Retirement::CallerDropped),
            index: None,
            authority_changes: Some(authority(1, 5).changes_from(authority(1, 5))),
            retired_authority: Some(authority(1, 5)),
        };
        first.put_path[0].record = path(
            None,
            vec![
                event("owner", "entered", None),
                event("read_index", "started", None),
                event("decision", "cancelled", None),
            ],
        );
        first.reply[0].record = reply(ReplyKind::Cancelled, None, None);
        let mut sdk = capture(0);
        let row = &mut sdk.rows[sdk_slot(1, 1)];
        row.grpc_decoded_response_ns = None;
        row.invoke_done_ns = None;
        let calls = [attempt(1, "local_timeout"), CALLS[1]];
        let report = reconcile(sdk, calls, rows, Vec::new());
        assert_eq!(report["complete"], true);
        assert_eq!(report["calls"][0]["reply"][0]["cancelled"], true);

        let mut sdk = capture(0);
        sdk.rows[sdk_slot(1, 1)].grpc_decoded_response_ns = Some(4);
        let report = reconcile(sdk, CALLS, two_writers(), Vec::new());
        assert_eq!(report["errors"][0]["error"], "invalid_sdk_trace_order");
    }

    #[test]
    fn validates_refusals_timeouts_and_cancellation_without_inventing_contexts() {
        for (outcome, caller, retirement) in [
            (
                Outcome::Unavailable,
                Caller::ChannelClosed,
                Retirement::AuthorityChanged,
            ),
            (
                Outcome::Timeout,
                Caller::TimedOut,
                Retirement::CallerDropped,
            ),
            (
                Outcome::Cancelled,
                Caller::Dropped,
                Retirement::CallerDropped,
            ),
        ] {
            let mut rows = owner_rows(1, CONTEXT_ONE);
            rows[2].event = Event::Finished {
                put_generation: None,
                context: Some(CONTEXT_ONE.to_owned()),
                outcome,
                caller: Some(caller),
                retirement: Some(retirement),
                index: None,
                authority_changes: Some(authority(1, 6).changes_from(authority(1, 5))),
                retired_authority: Some(authority(1, 6)),
            };
            assert_eq!(
                validate_owner(1, false, &rows).map(|reads| reads[0].context),
                Ok(Some(CONTEXT_ONE))
            );
            assert_eq!(
                validate_owner(1, true, &rows).map(|reads| reads[0].context),
                Err("applied_without_read_index")
            );
        }

        for (outcome, expected) in [
            (Outcome::BeginUnavailable, Ok(None)),
            (Outcome::BeginBusy, Ok(None)),
            (Outcome::BeginRuntime, Err("unobserved_runtime_failure")),
        ] {
            let mut rows = owner_rows(1, CONTEXT_ONE);
            rows.remove(1);
            rows[1].event = Event::Finished {
                put_generation: None,
                context: None,
                outcome,
                caller: None,
                retirement: None,
                index: None,
                authority_changes: None,
                retired_authority: None,
            };
            assert_eq!(
                validate_owner(1, false, &rows).map(|reads| reads[0].context),
                expected
            );
            assert_eq!(
                validate_owner(1, true, &rows).map(|reads| reads[0].context),
                Err("applied_without_read_index")
            );
        }
        assert!(parse_record::<Event>("75101 7 {\"stage\":\"unknown\"}").is_none());
        assert!(parse_record::<Event>("75101 0 {\"stage\":\"entered\"}").is_none());
    }

    const PREVIOUS: &str = "0000000000000000000000000000000a";

    fn refreshed_rows() -> OwnerRecords {
        let mut records = two_writers();
        let row = records.get_mut(&(writer_generation(1), 7)).unwrap();
        let previous = authority(1, 4);
        let fresh = authority(1, 5);
        let mut first = owner_rows(1, PREVIOUS);
        first[1].event = Event::Issued {
            installed_put: None,
            initial_put: None,
            context: PREVIOUS.to_owned(),
            authority: previous,
        };
        first[2].event = Event::Finished {
            put_generation: None,
            context: Some(PREVIOUS.to_owned()),
            outcome: Outcome::Unavailable,
            caller: Some(Caller::ChannelClosed),
            retirement: Some(Retirement::AuthorityChanged),
            index: None,
            authority_changes: Some(fresh.changes_from(previous)),
            retired_authority: Some(fresh),
        };
        row.owner[0].event = Event::Entered {
            refresh_of: Some(PREVIOUS.to_owned()),
            initial_refresh: None,
            confirmation_of: None,
            continuation_of: None,
            redelivery_of: None,
            attempt: None,
        };
        for entry in &mut row.owner {
            entry.line += 3;
        }
        first.append(&mut row.owner);
        row.owner = first;
        row.put_path[0].line = 7;
        row.put_path[0].record.refreshed = true;
        row.reply[0].line = 8;
        records
    }

    #[test]
    fn plan019_validates_two_attempts_and_links_the_used_proof() {
        let report = reconcile(capture(0), CALLS, refreshed_rows(), Vec::new());
        assert_eq!(report["complete"], true, "{report}");
        assert_eq!(
            report["calls"][0]["owner"][3]["event"]["refresh_of"],
            PREVIOUS
        );
        assert_eq!(
            report["calls"][0]["put_path"][0]["proof_context"],
            CONTEXT_ONE
        );
    }

    fn add_route_update(records: &mut OwnerRecords) {
        let row = records.get_mut(&(writer_generation(1), 7)).unwrap();
        let path = &mut row.put_path[0].record;
        path.direct_route_epoch = Some(4);
        let prepare = path
            .events
            .iter()
            .position(|event| event.step() == ("prepare", "started"))
            .unwrap();
        let mut update: PutEvent =
            serde_json::from_value(event("route", "updated_under_proof", Some((3, 5)))).unwrap();
        update.remaining_us = path.events[prepare].remaining_us;
        path.events.insert(prepare, update);
    }

    #[test]
    fn plan027_trace_accepts_route_update_without_refresh() {
        let mut records = two_writers();
        add_route_update(&mut records);
        let report = reconcile(capture(0), CALLS, records, Vec::new());
        assert_eq!(report["complete"], true, "{report}");
    }

    #[test]
    fn plan027_trace_rejects_corrupted_route_updates() {
        for (case, expected) in [
            ("no_event", "missing_route_update_under_proof"),
            ("no_origin", "invalid_route_update_under_proof"),
            ("skipped_epoch", "invalid_route_update_under_proof"),
            ("wrong_proof_stamp", "invalid_put_path_observation"),
            ("wrong_proof_context", "read_index_proof_mismatch"),
            ("two_reads", "invalid_route_update_under_proof"),
            ("repeated_event", "invalid_put_path_order"),
        ] {
            let mut records = if case == "two_reads" {
                refreshed_rows()
            } else {
                two_writers()
            };
            add_route_update(&mut records);
            let row = records.get_mut(&(writer_generation(1), 7)).unwrap();
            let path = &mut row.put_path[0].record;
            let update = path
                .events
                .iter()
                .position(|event| event.step() == ("route", "updated_under_proof"))
                .unwrap();
            match case {
                "no_event" => {
                    path.events.remove(update);
                }
                "no_origin" => path.direct_route_epoch = None,
                "skipped_epoch" => path.direct_route_epoch = Some(3),
                "wrong_proof_stamp" => path.events[update].term = Some(4),
                "wrong_proof_context" => path.proof_context = Some(PREVIOUS.to_owned()),
                "two_reads" => {}
                "repeated_event" => path.events.insert(
                    update,
                    serde_json::from_value(event("route", "updated_under_proof", Some((3, 5))))
                        .unwrap(),
                ),
                _ => unreachable!(),
            }
            let report = reconcile(capture(0), CALLS, records, Vec::new());
            eprintln!("{case} errors={}", report["errors"]);
            assert_eq!(report["complete"], false, "{report}");
            assert_eq!(
                report["errors"],
                json!([{"error":expected, "writer_slot":1, "seq":1}]),
                "{report}"
            );
        }
    }

    #[test]
    fn plan027_trace_requires_evidence_for_a_confirmed_route_update() {
        for proven in [true, false] {
            let mut records = confirmation_rows(&[2]);
            let row = records.get_mut(&(writer_generation(1), 7)).unwrap();
            // One ordinary read replaces the two reads of a PLAN-019 refresh.
            row.owner.splice(..6, owner_rows(1, CONTEXT_ONE));
            for (line, entry) in row.owner.iter_mut().enumerate() {
                entry.line = line + 1;
            }
            row.put_path[0].record.refreshed = false;
            if proven {
                add_route_update(&mut records);
            }
            let report = reconcile(capture(0), CALLS, records, Vec::new());
            assert_eq!(report["complete"], proven, "{report}");
            if !proven {
                assert_eq!(
                    report["errors"],
                    json!([{"error":"invalid_confirmation_epoch", "writer_slot":1, "seq":1}])
                );
            }
        }
    }

    const CONFIRM_1: &str = "000000000000000000000000000000a1";
    const CONFIRM_2: &str = "000000000000000000000000000000a2";

    fn confirmation_rows(backups: &[u64]) -> OwnerRecords {
        let mut records = refreshed_rows();
        let row = records.get_mut(&(writer_generation(1), 7)).unwrap();
        let path = &mut row.put_path[0].record;
        let roles = json!({
            "owner":{"node":1, "generation":1},
            "backups": backups.iter().map(|node| json!({"node":node, "generation":2})).collect::<Vec<_>>(),
        });
        let prefix = json!({
            "partition":149, "epoch":5, "version":1, "previous":vec![0; 32], "digest":vec![3; 32],
        });
        let prior = Value::Null;
        let reserves = roles["backups"].as_array().unwrap();
        let acks: Vec<_> = reserves
            .iter()
            .map(|replica| json!({"version":2, "replica":replica, "prefix":prefix}))
            .collect();
        path.replica_acks = serde_json::from_value(json!(acks)).unwrap();
        path.decision_remaining_ns = Some(100_000);
        path.continuity = Some(json!({
            "phase":"consumed", "effect_index":18, "proposal":{
                "prefix":prefix, "prior":prior, "entered":true, "result":"submitted",
                "proof_context":u128::from_str_radix(CONTEXT_ONE, 16).unwrap().to_be_bytes(),
                "cut":{"node":1,"configuration_index":2,"epoch":5,"term":3,"leader":1,"applied":17,"commit":17},
            },
        }));

        for (number, epoch, transition, candidate, proof, context) in
            [(1, 7, 20, 21, 22, CONFIRM_1), (2, 8, 23, 23, 24, CONFIRM_2)]
        {
            let authority = authority(1, epoch);
            let mut proof_rows = owner_rows(1, context);
            proof_rows[0].event = serde_json::from_value(json!({
                "stage":"entered", "confirmation_of":CONTEXT_ONE, "attempt":number,
            }))
            .unwrap();
            proof_rows[1].event = Event::Issued {
                installed_put: None,
                initial_put: None,
                context: context.to_owned(),
                authority,
            };
            if let Event::Finished {
                index,
                retired_authority,
                ..
            } = &mut proof_rows[2].event
            {
                *index = Some(proof);
                *retired_authority = Some(authority);
            }
            for entry in &mut proof_rows {
                entry.line += row.owner.len();
            }
            row.owner.extend(proof_rows);
            let probes: Vec<_> = reserves.iter().enumerate().map(|(slot, target)| {
                json!({"slot":slot, "response":{"echo":{
                    "target":target, "epoch":epoch, "partition":149, "required":prefix, "wave":null,
                }}})
            }).collect();
            path.confirmations.push(serde_json::from_value(json!({
                "attempt":number, "partition":149, "route_epoch":4, "install_epoch":5,
                "epoch":epoch, "prefix":prefix, "prior":prior, "effect_index":18,
                "candidate_index":candidate, "transitions":epoch - 4,
                "last_transition_index":transition, "original_roles":roles, "acks":acks,
                "probes":probes, "read_index_entered":true, "context":context, "proof_index":proof,
                "local_image":if number == 2 { Some("exact") } else { None },
                "decision":if number == 2 { json!({
                    "term":3, "epoch":epoch, "leader":1, "configuration_index":2, "applied":25, "commit":25,
                    "continuous":true, "no_own_task":true, "admitted":true, "scope_matches":true,
                    "roles":roles, "prefix":prefix, "remaining_ns":100_890,
                }) } else { Value::Null },
                "outcome":if number == 2 { "confirmed" } else { "retry" },
            })).unwrap());
        }
        let last = path.events.len() - 2;
        // The second attempt follows a pause of 5 ms.
        for event in &mut path.events[..last] {
            event.remaining_us = 5_100;
        }
        path.events.splice(
            last..=last,
            [
                serde_json::from_value(event("certificate", "epoch_changed_exact", Some((3, 7))))
                    .unwrap(),
                serde_json::from_value(event(
                    "certificate",
                    "confirmed_after_epoch_change",
                    Some((3, 8)),
                ))
                .unwrap(),
            ],
        );
        path.events[last].remaining_us = 5_100;
        if backups.len() == 2 {
            second_backup(row);
        }
        row.put_path[0].line = row.owner.len() + 1;
        row.reply[0].line = row.owner.len() + 2;
        records
    }

    fn second_backup(row: &mut InvocationRows) {
        let events = &mut row.put_path[0].record.events;
        let at = 1 + events
            .iter()
            .position(|event| event.step() == ("backup", "confirmed"))
            .unwrap();
        let remaining_us = events[at - 1].remaining_us;
        events.splice(
            at..at,
            ["started", "confirmed"].map(|outcome| PutEvent {
                remaining_us,
                ..serde_json::from_value(event("backup", outcome, None)).unwrap()
            }),
        );
    }

    fn confirmation_call(records: &mut OwnerRecords) -> &mut InvocationRows {
        records.get_mut(&(writer_generation(1), 7)).unwrap()
    }

    fn confirmation_error(records: OwnerRecords, reason: &str) {
        let report = reconcile(capture(0), CALLS, records, Vec::new());
        assert_eq!(report["complete"], false, "{report}");
        assert_eq!(
            report["errors"],
            json!([{"error":reason, "writer_slot":1, "seq":1}]),
            "{report}",
        );
    }

    fn configuration_confirmation_rows() -> OwnerRecords {
        let mut records = confirmation_rows(&[2]);
        let row = confirmation_call(&mut records);
        let path = &mut row.put_path[0].record;
        let terminal = path.events.len() - 2;
        path.events[terminal - 1].outcome = "configuration_changed_exact".to_owned();
        path.events[terminal].outcome = "confirmed_after_configuration_change".to_owned();
        path.events[terminal - 1].epoch = Some(5);
        path.events[terminal].epoch = Some(5);
        for (i, attempt) in path.confirmations.iter_mut().enumerate() {
            let configuration_index = 21 + i as u64 * 2;
            attempt.configuration_index = Some(configuration_index);
            attempt.epoch = 5;
            attempt.transitions = 1;
            attempt.last_transition_index = 17;
            let Some(ProbeResponse::Echo { epoch, .. }) = &mut attempt.probes[0].response else {
                panic!("expected an exact probe");
            };
            *epoch = 5;
            if let Some(decision) = &mut attempt.decision {
                decision.epoch = 5;
                decision.configuration_index = configuration_index;
            }
            let authority = Authority {
                configuration_index,
                ..authority(1, 5)
            };
            let Event::Issued {
                authority: issued, ..
            } = &mut row.owner[7 + i * 3].event
            else {
                panic!("expected ReadIndex issuance");
            };
            *issued = authority;
            let Event::Finished {
                retired_authority, ..
            } = &mut row.owner[8 + i * 3].event
            else {
                panic!("expected ReadIndex retirement");
            };
            *retired_authority = Some(authority);
        }
        records
    }

    #[test]
    fn plan027_trace_requires_the_candidate_issued_and_final_configuration() {
        let report = reconcile(
            capture(0),
            CALLS,
            configuration_confirmation_rows(),
            Vec::new(),
        );
        assert_eq!(report["complete"], true, "{report}");

        let mut old = configuration_confirmation_rows();
        first_confirmation(&mut old).configuration_index = Some(2);
        confirmation_error(old, "confirmation_authority_mismatch");

        let mut ahead = configuration_confirmation_rows();
        first_confirmation(&mut ahead).configuration_index = Some(22);
        confirmation_error(ahead, "confirmation_authority_mismatch");

        let mut old = configuration_confirmation_rows();
        confirmation_call(&mut old).put_path[0].record.confirmations[1]
            .decision
            .as_mut()
            .unwrap()
            .configuration_index = 21;
        confirmation_error(old, "confirmation_authority_mismatch");
    }

    #[test]
    fn plan020_trace_accepts_confirmation_after_refresh() {
        for backups in [&[2][..], &[2, 3]] {
            let mut records = confirmation_rows(backups);
            // The other writer has the same number of backups and an ordinary PUT.
            if backups.len() == 2 {
                second_backup(records.get_mut(&(writer_generation(2), 7)).unwrap());
            }
            let count = backups.len();
            let report =
                super::reconcile(capture(0), CALLS, records, Vec::new(), None, count, false);
            assert_eq!(report["complete"], true, "{report}");
        }
        let report = super::reconcile(
            capture(0),
            CALLS,
            confirmation_rows(&[2, 3]),
            Vec::new(),
            Some([3, 1, 2]),
            CLEAN_BACKUPS,
            false,
        );
        assert_eq!(report["complete"], false, "{report}");
        assert_eq!(
            report["errors"][0]["error"], "invalid_backup_count",
            "{report}"
        );

        let mut records = confirmation_rows(&[2]);
        let row = confirmation_call(&mut records);
        row.owner.remove(7);
        row.owner[7].event = serde_json::from_value(json!({
            "stage":"finished", "outcome":"begin_busy", "retired_authority":null,
        }))
        .unwrap();
        let retry = &mut row.put_path[0].record.confirmations[0];
        retry.context = None;
        retry.proof_index = None;
        let report = reconcile(capture(0), CALLS, records, Vec::new());
        assert_eq!(report["complete"], true, "{report}");
    }

    #[test]
    fn plan020_trace_rejects_mixed_proofs() {
        let mut records = confirmation_rows(&[2]);
        let row = confirmation_call(&mut records);
        row.put_path[0].record.confirmations[1].context = Some(CONFIRM_1.to_owned());
        confirmation_error(records, "confirmation_context_mismatch");

        let mut records = confirmation_rows(&[2]);
        let row = confirmation_call(&mut records);
        let Event::Entered {
            confirmation_of, ..
        } = &mut row.owner[9].event
        else {
            panic!()
        };
        *confirmation_of = Some(PREVIOUS.to_owned());
        confirmation_error(records, "invalid_confirmation_link");

        let mut records = confirmation_rows(&[2]);
        confirmation_call(&mut records).owner[9].member_slot = 2;
        confirmation_error(records, "wrong_owner");

        let mut records = confirmation_rows(&[2]);
        let other = records.get_mut(&(writer_generation(2), 7)).unwrap();
        other.owner = owner_rows(2, CONFIRM_2);
        other.put_path[0].record.proof_context = Some(CONFIRM_2.to_owned());
        let report = reconcile(capture(0), CALLS, records, Vec::new());
        assert_eq!(report["complete"], false, "{report}");
        assert_eq!(
            report["errors"][0]["error"], "repeated_raft_context",
            "{report}"
        );

        let mut records = confirmation_rows(&[2]);
        let row = confirmation_call(&mut records);
        let Event::Issued { authority, .. } = &mut row.owner[10].event else {
            panic!()
        };
        authority.node = 2;
        let report = reconcile(capture(0), CALLS, records, Vec::new());
        assert_eq!(report["complete"], false, "{report}");
        assert_eq!(
            report["errors"][0]["error"], "invalid_owner_termination",
            "{report}"
        );
        assert_eq!(
            report["errors"][1]["error"], "raft_node_slot_mismatch",
            "{report}"
        );
    }

    #[test]
    fn plan020_trace_rejects_missing_or_late_evidence() {
        for (field, replacement, reason) in [
            (
                "/probes/0/response/echo/required",
                Value::Null,
                "invalid_confirmation_echo",
            ),
            (
                "/probes/0/response/echo/epoch",
                json!(7),
                "invalid_confirmation_echo",
            ),
            (
                "/probes/0/response/echo/target/generation",
                json!(3),
                "invalid_confirmation_echo",
            ),
            ("/probes/0/slot", json!(1), "invalid_confirmation_echo"),
            (
                "/acks/0/prefix/version",
                json!(2),
                "invalid_confirmation_ack",
            ),
            ("/prefix/version", json!(2), "invalid_confirmation_prefix"),
            ("/partition", json!(78), "invalid_confirmation_prefix"),
            ("/epoch", json!(7), "invalid_confirmation_epoch"),
            ("/transitions", json!(3), "invalid_confirmation_epoch"),
            (
                "/last_transition_index",
                json!(18),
                "invalid_confirmation_indices",
            ),
            ("/candidate_index", json!(25), "confirmation_index_mismatch"),
            ("/proof_index", json!(23), "confirmation_index_mismatch"),
            (
                "/decision/commit",
                json!(26),
                "invalid_confirmation_indices",
            ),
            // The epoch grew while the owner waited for storage.
            ("/decision/epoch", json!(9), "invalid_confirmation_epoch"),
            (
                "/decision/term",
                json!(4),
                "confirmation_authority_mismatch",
            ),
            (
                "/decision/leader",
                json!(2),
                "confirmation_authority_mismatch",
            ),
            (
                "/decision/configuration_index",
                json!(3),
                "confirmation_authority_mismatch",
            ),
            (
                "/decision/continuous",
                json!(false),
                "invalid_confirmation_final_cut",
            ),
            (
                "/decision/no_own_task",
                json!(false),
                "invalid_confirmation_final_cut",
            ),
            (
                "/decision/admitted",
                json!(false),
                "invalid_confirmation_final_cut",
            ),
            (
                "/decision/scope_matches",
                json!(false),
                "invalid_confirmation_final_cut",
            ),
            (
                "/local_image",
                Value::Null,
                "invalid_confirmation_final_cut",
            ),
            (
                "/local_image",
                json!("absent"),
                "invalid_confirmation_local_image",
            ),
            (
                "/local_image",
                json!("unreadable"),
                "invalid_confirmation_local_image",
            ),
            // The first proof delivered index 22 at the previous epoch.
            (
                "/last_transition_index",
                json!(22),
                "invalid_confirmation_indices",
            ),
            (
                "/decision/remaining_ns",
                json!(0),
                "invalid_confirmation_deadline",
            ),
            (
                "/decision/remaining_ns",
                json!(99_999),
                "invalid_confirmation_deadline",
            ),
            ("/decision", Value::Null, "missing_confirmation_final_cut"),
            ("/attempt", json!(3), "invalid_confirmation_outcome"),
        ] {
            let mut records = confirmation_rows(&[2]);
            let attempt = &mut confirmation_call(&mut records).put_path[0]
                .record
                .confirmations[1];
            let mut value = serde_json::to_value(&*attempt).unwrap();
            *value.pointer_mut(field).unwrap() = replacement;
            *attempt = serde_json::from_value(value).unwrap();
            confirmation_error(records, reason);
        }

        for (mutate, reason) in [
            (0, "missing_confirmation_read"),
            (1, "missing_or_repeated_owner_stage"),
            (2, "missing_or_repeated_owner_stage"),
            (3, "invalid_put_path_order"),
            (4, "missing_confirmation_evidence"),
        ] {
            let mut records = confirmation_rows(&[2]);
            let row = confirmation_call(&mut records);
            match mutate {
                0 => {
                    row.owner.pop();
                }
                1 => {
                    let duplicate = serde_json::to_value(&row.owner[10].event).unwrap();
                    row.owner.insert(
                        10,
                        OwnerRow {
                            member_slot: 1,
                            line: row.owner[10].line,
                            event: serde_json::from_value(duplicate).unwrap(),
                        },
                    );
                }
                2 => row.owner.swap(9, 10),
                3 => {
                    row.put_path[0].record.events.remove(17);
                }
                4 => row.put_path[0].record.confirmations.clear(),
                _ => unreachable!(),
            }
            confirmation_error(records, reason);
        }

        let mut records = confirmation_rows(&[2]);
        let row = confirmation_call(&mut records);
        let path = &mut row.put_path[0].record;
        let last = path.events.len() - 2;
        path.events[last].remaining_us = 0;
        path.events[last + 1].remaining_us = 0;
        path.decision_remaining_ns = Some(1);
        path.confirmations[1]
            .decision
            .as_mut()
            .unwrap()
            .remaining_ns = 1;
        assert_eq!(
            reconcile(capture(0), CALLS, records, Vec::new())["complete"],
            true
        );
    }

    fn first_confirmation(records: &mut OwnerRecords) -> &mut ConfirmationAttempt {
        &mut confirmation_call(records).put_path[0].record.confirmations[0]
    }

    #[test]
    fn plan020_trace_forbids_retry_without_exact_image() {
        let mut records = confirmation_rows(&[2]);
        first_confirmation(&mut records).local_image = Some(LocalImage::Exact);
        let report = reconcile(capture(0), CALLS, records, Vec::new());
        assert_eq!(report["complete"], true, "{report}");

        for image in [LocalImage::Absent, LocalImage::Unreadable] {
            let mut records = confirmation_rows(&[2]);
            first_confirmation(&mut records).local_image = Some(image);
            confirmation_error(records, "invalid_confirmation_local_image");
        }
    }

    /// Replace the first fresh proof with one that ended without an index.
    fn end_first_proof(
        outcome: Outcome,
        caller: Caller,
        retirement: Retirement,
        retired: Authority,
    ) -> OwnerRecords {
        let mut records = confirmation_rows(&[2]);
        let issued = authority(1, 7);
        confirmation_call(&mut records).owner[8].event = Event::Finished {
            put_generation: None,
            context: Some(CONFIRM_1.to_owned()),
            outcome,
            caller: Some(caller),
            retirement: Some(retirement),
            index: None,
            authority_changes: Some(retired.changes_from(issued)),
            retired_authority: Some(retired),
        };
        first_confirmation(&mut records).proof_index = None;
        records
    }

    #[test]
    fn plan020_trace_forbids_success_after_deadline_or_lost_authority() {
        let issued = authority(1, 7);
        let changed = |retired| {
            end_first_proof(
                Outcome::Unavailable,
                Caller::ChannelClosed,
                Retirement::AuthorityChanged,
                retired,
            )
        };
        // Another partition's transition keeps the authority of this PUT.
        let report = reconcile(capture(0), CALLS, changed(authority(1, 8)), Vec::new());
        assert_eq!(report["complete"], true, "{report}");
        // The next attempt cannot return to an epoch before the observed one.
        confirmation_error(changed(authority(1, 9)), "invalid_confirmation_epoch");

        for retired in [
            Authority {
                term: issued.term + 1,
                ..issued
            },
            Authority {
                leader: Some(2),
                ..issued
            },
            Authority {
                leader: None,
                eligible: false,
                ..issued
            },
            Authority {
                configuration_index: issued.configuration_index + 1,
                ..issued
            },
            Authority {
                eligible: false,
                ..issued
            },
            Authority {
                term: issued.term + 1,
                epoch: 8,
                ..issued
            },
            Authority { epoch: 6, ..issued },
        ] {
            confirmation_error(changed(retired), "invalid_confirmation_outcome");
        }

        confirmation_error(
            end_first_proof(
                Outcome::Timeout,
                Caller::TimedOut,
                Retirement::CallerDropped,
                issued,
            ),
            "invalid_confirmation_outcome",
        );
        let mut records = confirmation_rows(&[2]);
        let row = confirmation_call(&mut records);
        row.owner.remove(7);
        row.owner[7].event = serde_json::from_value(json!({
            "stage":"finished", "outcome":"timeout", "retired_authority":null,
        }))
        .unwrap();
        let first = first_confirmation(&mut records);
        first.context = None;
        first.proof_index = None;
        confirmation_error(records, "invalid_confirmation_outcome");
    }

    #[test]
    fn plan020_trace_needs_an_index_for_each_transition() {
        // Two transitions follow the effect at index 18.
        for (last, reason) in [(20, None), (19, Some("invalid_confirmation_indices"))] {
            let mut records = confirmation_rows(&[2]);
            first_confirmation(&mut records).last_transition_index = last;
            if let Some(reason) = reason {
                confirmation_error(records, reason);
            } else {
                let report = reconcile(capture(0), CALLS, records, Vec::new());
                assert_eq!(report["complete"], true, "{report}");
            }
        }
        // The next candidate was taken after the first proof delivered index 22.
        let mut records = confirmation_rows(&[2]);
        let path = &mut confirmation_call(&mut records).put_path[0].record;
        let [first, second] = path.confirmations.as_mut_slice() else {
            panic!()
        };
        first.proof_index = Some(24);
        second.candidate_index = 24;
        second.last_transition_index = 24;
        let Event::Finished { index, .. } = &mut confirmation_call(&mut records).owner[8].event
        else {
            panic!()
        };
        *index = Some(24);
        confirmation_error(records, "invalid_confirmation_indices");
    }

    #[test]
    fn plan020_trace_orders_attempts_in_one_epoch() {
        for (candidate, image, reason) in [
            (23, Some(LocalImage::Exact), None),
            // Raft retries after the exact image only while a later entry is not applied.
            (
                22,
                Some(LocalImage::Exact),
                Some("invalid_confirmation_indices"),
            ),
            // A wrong echo also explains a retry. The first cut was at index 21.
            (21, None, None),
            (
                21,
                Some(LocalImage::Exact),
                Some("invalid_confirmation_indices"),
            ),
            // After its proof the server skips the image only when the epoch grew.
            (22, None, Some("unexplained_confirmation_retry")),
        ] {
            let mut records = confirmation_rows(&[2]);
            let row = confirmation_call(&mut records);
            let current = authority(1, 7);
            if let Event::Issued { authority, .. } = &mut row.owner[10].event {
                *authority = current;
            }
            if let Event::Finished {
                retired_authority, ..
            } = &mut row.owner[11].event
            {
                *retired_authority = Some(current);
            }
            let path = &mut row.put_path[0].record;
            let confirmed = path.events.len() - 2;
            path.events[confirmed].epoch = Some(7);
            path.confirmations[0].local_image = image;
            let second = &mut path.confirmations[1];
            second.epoch = 7;
            second.transitions = 3;
            second.last_transition_index = 20;
            second.candidate_index = candidate;
            let Some(ProbeResponse::Echo { epoch, .. }) = &mut second.probes[0].response else {
                panic!()
            };
            *epoch = 7;
            second.decision.as_mut().unwrap().epoch = 7;
            if candidate == 21 && image.is_none() {
                stop_at_probe(row, Some(ProbeResponse::Error));
            }
            // The first proof delivered index 22, so an earlier cut is not a new one.
            if let Some(reason) = reason {
                confirmation_error(records, reason);
            } else {
                let report = reconcile(capture(0), CALLS, records, Vec::new());
                assert_eq!(report["complete"], true, "{report}");
            }
        }
    }

    /// End the first attempt at its probe, before a fresh proof.
    fn stop_at_probe(row: &mut InvocationRows, response: Option<ProbeResponse>) {
        row.owner.drain(6..9);
        let first = &mut row.put_path[0].record.confirmations[0];
        first.probes[0].response = response;
        first.read_index_entered = false;
        first.context = None;
        first.proof_index = None;
    }

    #[test]
    fn plan020_trace_allows_cancellation_only_while_the_server_waits() {
        for (image, probe, reason) in [
            (None, None, None),
            (
                Some(LocalImage::Exact),
                None,
                Some("invalid_confirmation_local_image"),
            ),
            // The probe is still in flight, or its answer has already ended the attempt.
            (None, Some(None), None),
            (
                None,
                Some(Some(ProbeResponse::Error)),
                Some("invalid_confirmation_outcome"),
            ),
        ] {
            let mut records = confirmation_rows(&[2]);
            let row = confirmation_call(&mut records);
            row.owner.truncate(9);
            row.put_path[0].line = 10;
            row.reply[0].line = 11;
            row.reply[0].record = serde_json::from_value(json!({
                "error":null, "retry":null, "kind":"cancelled", "applied":null, "cancelled":true,
            }))
            .unwrap();
            let path = &mut row.put_path[0].record;
            let end = path.events.len() - 2;
            path.events.splice(
                end..,
                [serde_json::from_value(event("decision", "cancelled", None)).unwrap()],
            );
            path.confirmations.truncate(1);
            path.confirmations[0].outcome = ConfirmationOutcome::Cancelled;
            path.confirmations[0].local_image = image;
            if let Some(response) = probe {
                stop_at_probe(row, response);
            }
            let mut sdk = capture(0);
            let timing = &mut sdk.rows[sdk_slot(1, 1)];
            timing.grpc_decoded_response_ns = None;
            timing.invoke_done_ns = None;
            let calls = [attempt(1, "local_timeout"), attempt(2, "applied")];
            let report = reconcile(sdk, calls, records, Vec::new());
            let expected = reason.map_or(
                json!([]),
                |reason| json!([{"error":reason, "writer_slot":1, "seq":1}]),
            );
            assert_eq!(report["errors"], expected, "{report}");
        }
    }

    #[test]
    fn plan020_trace_rejects_an_extra_backup_before_the_proposal() {
        let mut path = path(Some((3, 5)), success_events());
        path.events.truncate(14);
        for outcome in ["started", "failed"] {
            path.events
                .push(serde_json::from_value(event("backup", outcome, None)).unwrap());
        }
        assert_eq!(validate_backup_count(&path, 2), Ok(()));
        assert_eq!(validate_backup_count(&path, 1), Err("invalid_backup_count"));
    }

    #[test]
    fn plan020_trace_counts_the_pause_between_attempts() {
        // 5 100 us remained at the observation, rounded down.
        for (remaining_ns, valid) in [(100_999, true), (101_000, false)] {
            let mut records = confirmation_rows(&[2]);
            let path = &mut confirmation_call(&mut records).put_path[0].record;
            path.confirmations[1]
                .decision
                .as_mut()
                .unwrap()
                .remaining_ns = remaining_ns;
            if valid {
                let report = reconcile(capture(0), CALLS, records, Vec::new());
                assert_eq!(report["complete"], true, "{report}");
            } else {
                confirmation_error(records, "invalid_confirmation_deadline");
            }
        }
    }

    #[test]
    fn plan020_trace_requires_a_real_predecessor() {
        let successor = |version: u64, epoch: u64| {
            let prior = json!({
                "partition":149, "epoch":epoch, "version":version,
                "previous":vec![0; 32], "digest":vec![9; 32],
            });
            let prefix = json!({
                "partition":149, "epoch":5, "version":version + 1,
                "previous":vec![9; 32], "digest":vec![3; 32],
            });
            let mut records = confirmation_rows(&[2]);
            let path = &mut confirmation_call(&mut records).put_path[0].record;
            let proposal = &mut path.continuity.as_mut().unwrap()["proposal"];
            proposal["prefix"] = prefix.clone();
            proposal["prior"] = prior.clone();
            path.replica_acks[0].prefix = serde_json::from_value(prefix.clone()).unwrap();
            for attempt in &mut path.confirmations {
                let mut value = serde_json::to_value(&*attempt).unwrap();
                value["prior"] = prior.clone();
                for field in [
                    "/prefix",
                    "/acks/0/prefix",
                    "/probes/0/response/echo/required",
                    "/decision/prefix",
                ] {
                    if let Some(slot) = value.pointer_mut(field) {
                        *slot = prefix.clone();
                    }
                }
                *attempt = serde_json::from_value(value).unwrap();
            }
            records
        };
        // The route was registered at epoch 4 and refreshed to epoch 5.
        let report = reconcile(capture(0), CALLS, successor(1, 4), Vec::new());
        assert_eq!(report["complete"], true, "{report}");
        confirmation_error(successor(0, 4), "invalid_confirmation_prefix");
        confirmation_error(successor(1, 5), "invalid_confirmation_prefix");
    }

    #[test]
    fn plan020_trace_checks_expected_backups_without_confirmation() {
        let run = |backups, second: bool, refused: bool| {
            let mut records = two_writers();
            let mut calls = CALLS;
            let mut sdk = capture(0);
            for slot in [1, 2] {
                let row = records.get_mut(&(writer_generation(slot), 7)).unwrap();
                if second {
                    second_backup(row);
                }
            }
            if refused {
                let row = records.get_mut(&(writer_generation(1), 7)).unwrap();
                let events = &mut row.put_path[0].record.events;
                let end = events.len() - 2;
                events.splice(
                    end..,
                    [
                        event("certificate", "epoch_changed_exact", Some((3, 6))),
                        event("decision", "ambiguous", None),
                    ]
                    .map(|event| serde_json::from_value(event).unwrap()),
                );
                row.reply[0].record = reply(
                    ReplyKind::None,
                    Some(StableErrorCode::StableErrorUnavailable as i32),
                    None,
                );
                sdk.rows[sdk_slot(1, 1)].invoke_done_ns = None;
                calls[0] = WriterAttempt {
                    error_code: Some("Unavailable"),
                    retry_advice: Some("Never"),
                    peer_rejected: true,
                    ..attempt(1, "sdk_error")
                };
            }
            super::reconcile(sdk, calls, records, Vec::new(), None, backups, false)
        };
        for refused in [false, true] {
            for (backups, second) in [(1, false), (2, true)] {
                let report = run(backups, second, refused);
                assert_eq!(report["complete"], true, "{report}");
            }
            for (backups, second) in [(2, false), (1, true)] {
                let report = run(backups, second, refused);
                assert_eq!(report["complete"], false, "{report}");
                assert_eq!(
                    report["errors"],
                    json!([1, 2].map(
                        |slot| json!({"error":"invalid_backup_count", "writer_slot":slot, "seq":1})
                    )),
                    "{report}"
                );
            }
        }
    }

    #[test]
    fn plan019_rejects_mutated_refresh_traces() {
        let mutations: [fn(&mut InvocationRows); 15] = [
            |r| {
                r.owner.remove(4);
            },
            |r| r.owner.truncate(3),
            |r| {
                r.owner.drain(..3);
            },
            |r| r.owner.swap(2, 3),
            |r| {
                r.owner.rotate_left(3);
                for (index, row) in r.owner.iter_mut().enumerate() {
                    row.line = index + 1;
                }
            },
            |r| {
                let mut finished = owner_rows(1, CONTEXT_ONE).pop().unwrap();
                finished.line = 7;
                r.owner.push(finished);
                r.put_path[0].line += 1;
                r.reply[0].line += 1;
            },
            |r| {
                let mut third = owner_rows(1, CONTEXT_TWO);
                third[0].event = Event::Entered {
                    refresh_of: Some(CONTEXT_ONE.to_owned()),
                    initial_refresh: None,
                    confirmation_of: None,
                    continuation_of: None,
                    redelivery_of: None,
                    attempt: None,
                };
                for entry in &mut third {
                    entry.line += 6;
                }
                r.owner.extend(third);
                r.put_path[0].line += 3;
                r.reply[0].line += 3;
            },
            |r| r.owner[4].member_slot = 2,
            |r| {
                r.owner[3].event = Event::Entered {
                    refresh_of: Some(CONTEXT_TWO.to_owned()),
                    initial_refresh: None,
                    confirmation_of: None,
                    continuation_of: None,
                    redelivery_of: None,
                    attempt: None,
                }
            },
            |r| {
                if let Event::Issued { authority, .. } = &mut r.owner[4].event {
                    authority.epoch += 1;
                }
                if let Event::Finished {
                    retired_authority: Some(authority),
                    ..
                } = &mut r.owner[5].event
                {
                    authority.epoch += 1;
                }
            },
            |r| {
                if let Event::Issued { context, .. } = &mut r.owner[4].event {
                    *context = PREVIOUS.to_owned();
                }
                if let Event::Finished { context, .. } = &mut r.owner[5].event {
                    *context = Some(PREVIOUS.to_owned());
                }
            },
            |r| {
                if let Event::Issued { authority, .. } = &mut r.owner[1].event {
                    authority.epoch -= 1;
                }
            },
            |r| {
                if let Event::Finished { outcome, .. } = &mut r.owner[2].event {
                    *outcome = Outcome::Completed;
                }
            },
            |r| r.put_path[0].record.proof_context = Some(PREVIOUS.to_owned()),
            |r| r.put_path[0].record.refreshed = false,
        ];
        for (index, mutate) in mutations.into_iter().enumerate() {
            let mut rows = refreshed_rows();
            mutate(rows.get_mut(&(writer_generation(1), 7)).unwrap());
            let report = reconcile(capture(0), CALLS, rows, Vec::new());
            assert_eq!(report["complete"], false, "mutation {index}: {report}");
        }
        for context in [PREVIOUS, CONTEXT_ONE] {
            let mut records = refreshed_rows();
            let second = records.get_mut(&(writer_generation(2), 7)).unwrap();
            second.owner = owner_rows(2, context);
            second.put_path[0].record.proof_context = Some(context.to_owned());
            let report = reconcile(capture(0), CALLS, records, Vec::new());
            assert_eq!(report["complete"], false, "{report}");
            assert_eq!(report["errors"][0]["error"], "repeated_raft_context");
        }
    }

    #[test]
    fn plan019_refreshed_route_refusal_requires_two_attempts() {
        for refreshed in [true, false] {
            let mut records = if refreshed {
                refreshed_rows()
            } else {
                two_writers()
            };
            let first = records.get_mut(&(writer_generation(1), 7)).unwrap();
            let mut events = success_events();
            events.truncate(6);
            events.push(event("prepare", "refreshed_route_refused", None));
            events.push(event("decision", "before_apply", None));
            first.put_path[0].record = path(Some((3, 5)), events);
            first.put_path[0].record.refreshed = refreshed;
            first.reply[0].record = reply(
                ReplyKind::None,
                Some(StableErrorCode::StableErrorUnavailable as i32),
                None,
            );
            let mut sdk = capture(0);
            sdk.rows[sdk_slot(1, 1)].invoke_done_ns = None;
            let failed_call = WriterAttempt {
                error_code: Some("Unavailable"),
                retry_advice: Some("Never"),
                peer_rejected: true,
                ..attempt(1, "sdk_error")
            };
            let report = reconcile(sdk, [failed_call, CALLS[1]], records, Vec::new());
            assert_eq!(report["complete"], refreshed, "{report}");
            if !refreshed {
                assert_eq!(
                    report["errors"][0]["error"],
                    "read_index_refresh_path_mismatch"
                );
            }
        }
    }

    fn substitute_raft_node(rows: &mut [OwnerRow], node: u64) {
        for row in rows {
            match &mut row.event {
                Event::Issued { authority, .. }
                | Event::Finished {
                    retired_authority: Some(authority),
                    ..
                } => authority.node = node,
                _ => {}
            }
        }
    }

    #[test]
    fn plan019_rejects_raft_node_substitution_for_member_slot() {
        let expected = [10, 1, 2];
        let report = super::reconcile(
            capture(0),
            CALLS,
            refreshed_rows(),
            Vec::new(),
            Some(expected),
            CLEAN_BACKUPS,
            false,
        );
        assert_eq!(report["complete"], true, "{report}");

        // A node already used by another slot conflicts even without the fixture IDs.
        // An unused replacement is detectable only against the known fixture IDs.
        for (node, fixture) in [(2, None), (99, Some(expected))] {
            let mut records = refreshed_rows();
            let first = records.get_mut(&(writer_generation(1), 7)).unwrap();
            substitute_raft_node(&mut first.owner, node);
            let report = super::reconcile(
                capture(0),
                CALLS,
                records,
                Vec::new(),
                fixture,
                CLEAN_BACKUPS,
                false,
            );
            assert_eq!(report["complete"], false, "{report}");
            assert_eq!(
                report["errors"][0]["error"], "raft_node_slot_mismatch",
                "{report}"
            );
        }

        let mut records = refreshed_rows();
        let mut later_call = owner_rows(1, CONTEXT_TWO);
        substitute_raft_node(&mut later_call, 99);
        records.entry((writer_generation(1), 8)).or_default().owner = later_call;
        assert_eq!(
            validate_member_nodes(&records, None).unwrap_err()["error"],
            "raft_node_slot_mismatch"
        );
    }

    #[test]
    fn plan019_validates_refused_timed_out_cancelled_and_late_refresh() {
        for (outcome, mutate_timeout) in [
            (Outcome::BeginUnavailable, false),
            (Outcome::BeginBusy, false),
            (Outcome::Unavailable, false),
            (Outcome::Timeout, false),
            (Outcome::Timeout, true),
            (Outcome::Cancelled, false),
            (Outcome::Completed, false),
        ] {
            let mut records = refreshed_rows();
            let first = records.get_mut(&(writer_generation(1), 7)).unwrap();
            let mut context = Some(CONTEXT_ONE.to_owned());
            let current = authority(1, 5);
            let (caller, retired, retirement) = match outcome {
                Outcome::BeginUnavailable | Outcome::BeginBusy => {
                    first.owner.remove(4);
                    context = None;
                    (None, None, None)
                }
                Outcome::Unavailable => (
                    Some(Caller::ChannelClosed),
                    Some(authority(1, 6)),
                    Some(Retirement::AuthorityChanged),
                ),
                Outcome::Timeout => (
                    Some(Caller::TimedOut),
                    Some(current),
                    Some(Retirement::CallerDropped),
                ),
                Outcome::Cancelled => (
                    Some(Caller::Dropped),
                    Some(current),
                    Some(Retirement::CallerDropped),
                ),
                Outcome::Completed => (
                    Some(Caller::Completed),
                    Some(current),
                    Some(Retirement::AppliedDelivered),
                ),
                Outcome::BeginRuntime => unreachable!(),
            };
            first.owner.last_mut().unwrap().event = Event::Finished {
                put_generation: None,
                context,
                outcome,
                caller,
                retirement,
                index: (outcome == Outcome::Completed).then_some(17),
                authority_changes: retired.map(|view| view.changes_from(current)),
                retired_authority: retired,
            };

            let cancelled = outcome == Outcome::Cancelled;
            let deadline = matches!(outcome, Outcome::Timeout | Outcome::Completed);
            let mut events = vec![
                event("owner", "entered", None),
                event("read_index", "started", None),
            ];
            if !cancelled {
                let mut refusal = event(
                    "read_index",
                    if deadline {
                        "deadline_expired"
                    } else {
                        "refused"
                    },
                    None,
                );
                if deadline {
                    refusal["remaining_us"] = json!(0);
                }
                events.push(refusal);
            }
            let mut decision = event(
                "decision",
                if cancelled {
                    "cancelled"
                } else {
                    "before_apply"
                },
                None,
            );
            if deadline {
                decision["remaining_us"] = json!(0);
            }
            events.push(decision);
            first.put_path[0].record = path(None, events);
            first.put_path[0].record.refreshed = true;
            let mut sdk = capture(0);
            let row = &mut sdk.rows[sdk_slot(1, 1)];
            row.invoke_done_ns = None;
            let call = if cancelled {
                row.grpc_decoded_response_ns = None;
                first.reply[0].record = reply(ReplyKind::Cancelled, None, None);
                attempt(1, "local_timeout")
            } else {
                let (code, name) = if deadline {
                    (
                        StableErrorCode::StableErrorDeadlineExceeded,
                        "DeadlineExceeded",
                    )
                } else {
                    (StableErrorCode::StableErrorUnavailable, "Unavailable")
                };
                first.reply[0].record = reply(ReplyKind::None, Some(code as i32), None);
                WriterAttempt {
                    error_code: Some(name),
                    retry_advice: Some("Never"),
                    peer_rejected: true,
                    ..attempt(1, "sdk_error")
                }
            };
            if mutate_timeout {
                let event = &mut first.put_path[0].record.events[2];
                assert_eq!(event.step(), ("read_index", "deadline_expired"));
                event.outcome = "refused".into();
            }
            let report = reconcile(sdk, [call, CALLS[1]], records, Vec::new());
            assert_eq!(report["complete"], !mutate_timeout, "{report}");
            if mutate_timeout {
                assert_eq!(
                    report["errors"][0]["error"], "read_index_put_path_mismatch",
                    "{report}"
                );
            }
        }
    }
}
