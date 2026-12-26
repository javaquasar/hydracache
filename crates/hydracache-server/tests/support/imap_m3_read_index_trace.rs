use std::collections::{BTreeMap, BTreeSet};
use std::fs::File;
use std::io::{self, BufRead, BufReader};
use std::path::Path;

use hydracache_client_hc2::od7_pair::{Capture, RequestStages};
use hydracache_client_hc2::wire::{RetryDirective, StableErrorCode};
use hydracache_cluster_raft::RaftFenceRefusal;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use super::{writer_generation, Evidence, WriterResult, WriterSeed, MAX_ATTEMPTS};

const PREFIX: &str = "HYDRACACHE_M3_READ_INDEX ";
const PUT_PATH_PREFIX: &str = "HYDRACACHE_M3_PUT_PATH ";
const REPLY_PREFIX: &str = "HYDRACACHE_M3_REPLY ";

type Invocation = (u64, u64);
type OwnerRecords = BTreeMap<Invocation, InvocationRows>;

#[derive(Default, Serialize)]
struct InvocationRows {
    owner: Vec<OwnerRow>,
    put_path: Vec<ServerRow<PutPath>>,
    reply: Vec<ServerRow<Reply>>,
}

#[derive(Serialize)]
struct ServerRow<T> {
    member_slot: u8,
    line: usize,
    #[serde(flatten)]
    record: T,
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
    Entered,
    Issued {
        context: String,
    },
    Finished {
        context: Option<String>,
        outcome: Outcome,
        caller: Option<Caller>,
        retirement: Option<Retirement>,
        index: Option<u64>,
        authority_changes: Option<AuthorityChanges>,
    },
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

#[derive(Deserialize, Serialize)]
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
        records.entry(id).or_default().owner.push(OwnerRow {
            member_slot,
            line,
            event,
        });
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

fn owner_records(process_root: &Path) -> io::Result<(OwnerRecords, Vec<Value>)> {
    let mut records = OwnerRecords::new();
    let mut errors = Vec::new();
    for member_slot in 0..3 {
        let file = File::open(process_root.join(format!("member-{member_slot}.log")))?;
        for (line_number, line) in BufReader::new(file).lines().enumerate() {
            let line = line?;
            if let Err(error) = add_log_row(&mut records, member_slot, line_number + 1, &line) {
                errors.push(
                    json!({"error":error, "member_slot":member_slot, "line":line_number + 1}),
                );
            }
        }
    }
    Ok((records, errors))
}

fn validate_owner(
    writer_slot: u8,
    applied: bool,
    rows: &[OwnerRow],
) -> Result<Option<&str>, &'static str> {
    if rows.is_empty() {
        return Err("missing_owner_trace");
    }
    if rows.iter().any(|row| row.member_slot != writer_slot) {
        return Err("wrong_owner");
    }
    let (issued, finished) = match rows {
        [OwnerRow {
            event: Event::Entered,
            ..
        }, finished] => (None, &finished.event),
        [OwnerRow {
            event: Event::Entered,
            ..
        }, OwnerRow {
            event: Event::Issued { context },
            ..
        }, finished] => (Some(context.as_str()), &finished.event),
        _ => return Err("missing_or_repeated_owner_stage"),
    };
    let Event::Finished {
        context,
        outcome,
        caller,
        retirement,
        index,
        authority_changes,
    } = finished
    else {
        return Err("missing_or_repeated_owner_stage");
    };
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
        ) => index.is_none() && authority_changes.is_none(),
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
            authority_changes.is_some()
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
    Ok(issued)
}

#[derive(Clone, Copy)]
struct WriterAttempt<'a> {
    writer_slot: u8,
    seq: u64,
    outcome: &'a str,
    error_code: Option<&'a str>,
    retry_advice: Option<&'a str>,
    peer_rejected: bool,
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
        // The SDK propagates a refusal before reaching invoke_done.
        "sdk_error" if !attempt.peer_rejected => return Err("sdk_error_without_peer_refusal"),
        "sdk_error" => row.grpc_decoded_response_ns.is_some() && row.invoke_done_ns.is_none(),
        "local_timeout" => row.invoke_done_ns.is_none(),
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

// M3's clean writer partitions each have one backup. A valid path therefore
// has one backup branch, or explicitly terminates before reaching it.
fn valid_put_transition(previous: PutStep<'_>, next: PutStep<'_>) -> bool {
    if next == ("deadline", "expired") {
        return matches!(
            previous,
            ("local_authority", "accepted")
                | ("backup", "started" | "confirmed")
                | ("proposal", "started" | "admitted")
                | ("certificate", "waiting" | "term_changed" | "observed")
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
            ("read_index", "completed" | "refused")
        ) | (("read_index", "completed"), ("readiness", "started"))
            | (("readiness", "started"), ("readiness", "checked"))
            | (
                ("readiness", "checked"),
                ("prepare", "gate_refused" | "storage_busy")
                    | ("authority", "accepted" | "refused")
            )
            | (
                ("authority", "accepted"),
                (
                    "prepare",
                    "started" | "refreshed_route_refused" | "deadline_expired"
                )
            )
            | (
                ("prepare", "started"),
                ("local_install", "started")
                    | (
                        "prepare",
                        "roster_refused"
                            | "route_epoch_refused"
                            | "placement_missing"
                            | "owner_refused"
                            | "journal_unavailable"
                            | "prior_unverified"
                            | "identity_epoch_refused"
                            | "promotion_unready"
                            | "prior_read_failed"
                            | "version_exhausted"
                            | "clock_refused"
                            | "record_refused"
                    )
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
                ("proposal", "started") | ("backup", "gate_refused")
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
                ("proposal", "admitted"),
                ("certificate", "waiting") | ("proposal", "gate_refused")
            )
            | (("certificate", "waiting"), ("certificate", "term_changed"))
            | (
                ("certificate", "waiting" | "term_changed"),
                (
                    "certificate",
                    "observed"
                        | "snapshot_unavailable"
                        | "epoch_changed_exact"
                        | "epoch_changed_without_exact"
                        | "progress_closed"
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

fn valid_put_decision(last: PutStep<'_>, decision: &str) -> bool {
    matches!(
        (last, decision),
        (
            (
                "owner",
                "write_busy" | "partition_missing" | "partition_busy"
            ) | ("read_index", "refused")
                | ("authority", "refused")
                | (
                    "prepare",
                    "gate_refused"
                        | "storage_busy"
                        | "refreshed_route_refused"
                        | "deadline_expired"
                        | "roster_refused"
                        | "route_epoch_refused"
                        | "placement_missing"
                        | "owner_refused"
                        | "journal_unavailable"
                        | "prior_unverified"
                        | "promotion_unready"
                        | "prior_read_failed"
                        | "version_exhausted"
                        | "clock_refused"
                        | "record_refused"
                )
                | ("local_install", "busy"),
            "before_apply"
        ) | (("certificate", "observed"), "success")
            | (
                ("prepare", "identity_epoch_refused") | ("local_install", "snapshot_capacity"),
                "refused"
            )
            | (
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
                            | "epoch_changed_without_exact"
                            | "progress_closed"
                            | "gate_refused"
                            | "validation_refused"
                            | "deadline_expired"
                    )
                    | ("deadline", "expired"),
                "ambiguous"
            )
            | (
                ("read_index", "started")
                    | ("readiness", "started" | "checked")
                    | ("local_install", "pending")
                    | ("backup", "started" | "confirmed")
                    | ("proposal", "started" | "admitted")
                    | ("certificate", "waiting" | "term_changed" | "observed"),
                "cancelled"
            )
    )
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
        | ("proposal", "admitted") => observed.is_some() && observed == start,
        ("authority", "refused") => observed.is_some(),
        ("proposal", "runtime_unknown") => observed.is_some() && observed == start,
        ("local_authority" | "proposal", "refused") => true,
        ("certificate", "term_changed") => observed
            .zip(start)
            .is_some_and(|(observed, start)| observed.0 > start.0),
        ("certificate", "epoch_changed_exact" | "epoch_changed_without_exact") => observed
            .zip(start)
            .is_some_and(|(observed, start)| observed.1 != start.1),
        ("certificate", "observed") => observed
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

fn validate_put_path(
    path: &PutPath,
    read_outcome: Option<Outcome>,
) -> Result<(&str, PutStep<'_>), &'static str> {
    let [steps @ .., decision] = path.events.as_slice() else {
        return Err("missing_put_decision");
    };
    if decision.stage != "decision" {
        return Err("missing_put_decision");
    }
    if steps.first().map(PutEvent::step) != Some(("owner", "entered"))
        || !steps
            .windows(2)
            .all(|pair| valid_put_transition(pair[0].step(), pair[1].step()))
    {
        return Err("invalid_put_path_order");
    }
    let last = steps.last().unwrap().step();
    if !valid_put_decision(last, &decision.outcome) {
        return Err("unexplained_put_decision");
    }
    let start = path.start_term.zip(path.start_epoch);
    if !path
        .events
        .windows(2)
        .all(|pair| pair[0].remaining_us >= pair[1].remaining_us)
        || !path
            .events
            .iter()
            .all(|event| valid_put_observation(event, start))
        || path.start_term.is_some() != path.start_epoch.is_some()
    {
        return Err("invalid_put_path_observation");
    }
    if !valid_fence_refusal(steps.last().unwrap(), start, path.fence_refusal.as_ref()) {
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
    match (started, completed, refused, read_outcome) {
        (false, None, false, None) => {}
        (true, _, _, None) => return Err("missing_owner_trace"),
        (true, Some(_), false, Some(Outcome::Completed)) => {}
        (
            true,
            None,
            true,
            Some(
                Outcome::BeginUnavailable
                | Outcome::BeginBusy
                | Outcome::Unavailable
                | Outcome::Timeout,
            ),
        ) => {}
        (true, None, false, Some(Outcome::Cancelled)) if decision.outcome == "cancelled" => {}
        _ => return Err("read_index_put_path_mismatch"),
    }
    if completed.is_none() && path.start_term.is_some() {
        return Err("read_index_put_path_mismatch");
    }
    if let Some((start_term, start_epoch)) = start {
        let mut changed_term = None;
        for (index, event) in steps.iter().enumerate() {
            match event.step() {
                ("certificate", "term_changed") => {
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
                    "observed" | "epoch_changed_exact" | "epoch_changed_without_exact",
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

fn validate_reply(
    decision: &str,
    last: PutStep<'_>,
    read_outcome: Option<Outcome>,
    reply: &Reply,
    row: &RequestStages,
    attempt: WriterAttempt<'_>,
) -> Result<(), &'static str> {
    let never = Some(RetryDirective::Never as i32);
    let (peer_error, sdk_error_code) = match (read_outcome, last) {
        (Some(Outcome::Timeout), _) => (
            StableErrorCode::StableErrorDeadlineExceeded,
            "DeadlineExceeded",
        ),
        (_, ("local_install", "snapshot_capacity")) => {
            (StableErrorCode::StableErrorQuotaExceeded, "QuotaExceeded")
        }
        _ => (StableErrorCode::StableErrorUnavailable, "Unavailable"),
    };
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
        // A dispatch decision can precede a local timeout without SDK receipt.
        ("local_timeout", _) if row.grpc_decoded_response_ns.is_none() => Ok(()),
        _ => Err("hc2_sdk_outcome_mismatch"),
    }
}

fn validate_server<'a>(
    attempt: WriterAttempt<'_>,
    sdk: &RequestStages,
    rows: &'a InvocationRows,
) -> Result<Option<&'a str>, &'static str> {
    let path = match rows.put_path.as_slice() {
        [] => return Err("missing_put_path"),
        [path] => path,
        _ => return Err("repeated_put_path"),
    };
    let reply = match rows.reply.as_slice() {
        [] => return Err("missing_hc2_reply"),
        [reply] => reply,
        _ => return Err("repeated_hc2_reply"),
    };
    if path.member_slot != attempt.writer_slot || reply.member_slot != attempt.writer_slot {
        return Err("wrong_owner");
    }
    let context = if rows.owner.is_empty() {
        None
    } else {
        validate_owner(
            attempt.writer_slot,
            attempt.outcome == "applied",
            &rows.owner,
        )?
    };
    if rows.owner.last().is_some_and(|row| row.line >= path.line) || path.line >= reply.line {
        return Err("invalid_server_trace_order");
    }
    let read_outcome = match rows.owner.last() {
        Some(OwnerRow {
            event: Event::Finished { outcome, .. },
            ..
        }) => Some(*outcome),
        _ => None,
    };
    let (decision, last) = validate_put_path(&path.record, read_outcome)?;
    validate_reply(decision, last, read_outcome, &reply.record, sdk, attempt)?;
    Ok(context)
}

fn sdk_record(row: &RequestStages) -> Value {
    json!({
        "generation":row.generation, "correlation":row.correlation,
        "invoke_submit_ns":row.invoke_submit_ns, "grpc_send_poll_ns":row.grpc_send_poll_ns,
        "grpc_decoded_response_ns":row.grpc_decoded_response_ns, "invoke_done_ns":row.invoke_done_ns,
    })
}

fn reconcile<'a>(
    sdk: Capture,
    attempts: impl IntoIterator<Item = WriterAttempt<'a>>,
    mut owner: OwnerRecords,
    mut errors: Vec<Value>,
) -> Value {
    let mut calls = Vec::new();
    let mut sdk_ids = BTreeSet::new();
    let mut slots = BTreeSet::new();
    let mut contexts = BTreeSet::new();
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
        let slot = sdk_slot(writer_slot, seq);
        let row = sdk.rows.get(slot);
        let checked = row
            .ok_or("missing_sdk_slot")
            .and_then(|row| sdk_request(row, writer_slot).map(|id| (row, id)));
        let (id, rows, error) = match checked {
            Ok((row, id)) if slots.insert(slot) && sdk_ids.insert(id) => {
                let rows = owner.remove(&id).unwrap_or_default();
                if let Err(error) = sdk_completion(row, attempt) {
                    errors.push(json!({"error":error, "writer_slot":writer_slot, "seq":seq}));
                }
                let error = match validate_server(attempt, row, &rows) {
                    Ok(Some(context)) if !contexts.insert(context.to_owned()) => {
                        Some("repeated_raft_context")
                    }
                    Ok(_) => None,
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
        calls.push(json!({
            "writer_slot":writer_slot, "seq":seq,
            "generation":id.map(|id| id.0), "correlation":id.map(|id| id.1),
            "sdk_outcome":outcome,
            "sdk_error_code":attempt.error_code, "sdk_retry_advice":attempt.retry_advice,
            "sdk_peer_rejected":attempt.peer_rejected,
            "sdk":row.map(sdk_record),
            "owner":rows.owner, "put_path":rows.put_path, "reply":rows.reply,
        }));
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
            "owner":rows.owner, "put_path":rows.put_path, "reply":rows.reply,
        }));
    }
    json!({"complete":errors.is_empty(), "calls":calls, "errors":errors})
}

pub(super) fn save(
    evidence: &mut Evidence,
    process_root: &Path,
    writers: &[WriterSeed],
    results: &[WriterResult],
    sdk: Capture,
) -> io::Result<bool> {
    let (owner, errors) = owner_records(process_root)?;
    let attempts = writers.iter().zip(results).flat_map(|(writer, result)| {
        result.attempts.iter().map(|attempt| WriterAttempt {
            writer_slot: writer.slot,
            seq: attempt["seq"].as_u64().unwrap(),
            outcome: attempt["outcome"].as_str().unwrap(),
            error_code: attempt["error_code"].as_str(),
            retry_advice: attempt["retry_advice"].as_str(),
            peer_rejected: attempt["sdk_peer_rejected"] == true,
        })
    });
    let report = reconcile(sdk, attempts, owner, errors);
    let complete = report["complete"] == true;
    std::fs::write(evidence.root.join("m3-read-index.json"), report.to_string())?;
    evidence.record(
        "m3_read_index",
        json!({
            "complete":complete,
            "calls":report["calls"].as_array().unwrap().len(),
            "errors":report["errors"].as_array().unwrap().len(),
        }),
    );
    Ok(complete)
}

#[cfg(test)]
mod tests {
    use super::*;

    const CONTEXT_ONE: &str = "00000000000000000000000000000001";
    const CONTEXT_TWO: &str = "00000000000000000000000000000002";
    const CALLS: [WriterAttempt<'static>; 2] = [attempt(1, "applied"), attempt(2, "applied")];

    const fn attempt(writer_slot: u8, outcome: &'static str) -> WriterAttempt<'static> {
        WriterAttempt {
            writer_slot,
            seq: 1,
            outcome,
            error_code: None,
            retry_advice: None,
            peer_rejected: false,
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

    fn owner_rows(member: u8, context: &str) -> Vec<OwnerRow> {
        [
            json!({"stage":"entered"}),
            json!({"stage":"issued", "context":context}),
            json!({
                "stage":"finished", "context":context, "outcome":"completed",
                "caller":"completed", "retirement":"applied_delivered", "index":17,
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
                for (line, prefix, payload) in [
                    (
                        4,
                        PUT_PATH_PREFIX,
                        json!(path(Some((3, 5)), success_events())),
                    ),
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
        owner.get_mut(&(writer_generation(2), 7)).unwrap().owner = owner_rows(2, CONTEXT_ONE);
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
                &format!("{REPLY_PREFIX}75101 7 {{\"error\":0,\"retry\":1,\"kind\":\"mutation\",\"cancelled\":false}}"),
            ),
            Err("malformed_reply_row")
        );
    }

    #[test]
    fn plan012_requires_every_stage_up_to_the_recorded_exit() {
        let validate = |events| {
            validate_put_path(&path(Some((3, 5)), events), Some(Outcome::Completed))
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
                validate_put_path(&proof, Some(Outcome::Completed)),
                Ok((decision, cause)),
            );
            steps.remove(prefix);
            assert!(
                validate_put_path(&path(Some((3, 5)), steps), Some(Outcome::Completed)).is_err()
            );
        }

        let mut steps = success_events();
        steps[17] = event("certificate", "observed", Some((4, 5)));
        assert_eq!(
            validate_put_path(&path(Some((3, 5)), steps.clone()), Some(Outcome::Completed)),
            Err("unexplained_certificate_term")
        );
        steps.insert(17, event("certificate", "term_changed", Some((4, 5))));
        assert_eq!(
            validate_put_path(&path(Some((3, 5)), steps.clone()), Some(Outcome::Completed)),
            Ok(("success", ("certificate", "observed")))
        );
        steps[18] = event("certificate", "observed", Some((3, 5)));
        assert_eq!(
            validate_put_path(&path(Some((3, 5)), steps.clone()), Some(Outcome::Completed)),
            Err("unexplained_certificate_term")
        );
        steps[18] = event("certificate", "observed", Some((4, 6)));
        assert_eq!(
            validate_put_path(&path(Some((3, 5)), steps.clone()), Some(Outcome::Completed)),
            Err("invalid_put_path_observation")
        );
        steps[17] = event("certificate", "term_changed", Some((4, 6)));
        steps[18] = event("certificate", "observed", Some((4, 5)));
        assert_eq!(
            validate_put_path(&path(Some((3, 5)), steps.clone()), Some(Outcome::Completed)),
            Err("unexplained_certificate_epoch")
        );
        steps[18] = event("certificate", "epoch_changed_exact", Some((4, 6)));
        steps[19] = event("decision", "ambiguous", None);
        assert_eq!(
            validate_put_path(&path(Some((3, 5)), steps), Some(Outcome::Completed)),
            Ok(("ambiguous", ("certificate", "epoch_changed_exact")))
        );
    }

    #[test]
    fn plan012_checks_fence_refusal_causes_and_requires_an_observed_authority() {
        let start = Some((3, 5));
        let validate =
            |proof: &PutPath| validate_put_path(proof, Some(Outcome::Completed)).map(|_| ());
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
            context: None,
            outcome: Outcome::Timeout,
            caller: None,
            retirement: None,
            index: None,
            authority_changes: None,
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
            context: Some(CONTEXT_ONE.to_owned()),
            outcome: Outcome::Cancelled,
            caller: Some(Caller::Dropped),
            retirement: Some(Retirement::CallerDropped),
            index: None,
            authority_changes: Some(AuthorityChanges {
                leader_lost: false,
                leader_changed: false,
                term: false,
                configuration_index: false,
                epoch: false,
                eligible: false,
            }),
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
                context: Some(CONTEXT_ONE.to_owned()),
                outcome,
                caller: Some(caller),
                retirement: Some(retirement),
                index: None,
                authority_changes: Some(AuthorityChanges {
                    leader_lost: false,
                    leader_changed: false,
                    term: false,
                    configuration_index: false,
                    epoch: true,
                    eligible: false,
                }),
            };
            assert_eq!(validate_owner(1, false, &rows), Ok(Some(CONTEXT_ONE)));
            assert_eq!(
                validate_owner(1, true, &rows),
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
                context: None,
                outcome,
                caller: None,
                retirement: None,
                index: None,
                authority_changes: None,
            };
            assert_eq!(validate_owner(1, false, &rows), expected);
            assert_eq!(
                validate_owner(1, true, &rows),
                Err("applied_without_read_index")
            );
        }
        assert!(parse_record::<Event>("75101 7 {\"stage\":\"unknown\"}").is_none());
        assert!(parse_record::<Event>("75101 0 {\"stage\":\"entered\"}").is_none());
    }
}
