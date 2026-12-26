use std::collections::{BTreeMap, BTreeSet};
use std::fs::File;
use std::io::{self, BufRead, BufReader};
use std::path::Path;

use hydracache_client_hc2::od7_pair::{Capture, RequestStages};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use super::{writer_generation, Evidence, WriterResult, WriterSeed, MAX_ATTEMPTS};

const PREFIX: &str = "HYDRACACHE_M3_READ_INDEX ";

type Invocation = (u64, u64);
type OwnerRecords = BTreeMap<Invocation, Vec<OwnerRow>>;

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
    event: Event,
}

pub(super) fn sdk_slot(writer_slot: u8, seq: u64) -> usize {
    (u64::from(writer_slot - 1) * MAX_ATTEMPTS + seq - 1) as usize
}

fn parse_row(member_slot: u8, record: &str) -> Option<(Invocation, OwnerRow)> {
    let (generation, rest) = record.split_once(' ')?;
    let (correlation, payload) = rest.split_once(' ')?;
    let generation = generation.parse::<u64>().ok().filter(|value| *value != 0)?;
    let correlation = correlation
        .parse::<u64>()
        .ok()
        .filter(|value| *value != 0)?;
    let event = serde_json::from_str(payload).ok()?;
    Some(((generation, correlation), OwnerRow { member_slot, event }))
}

fn owner_records(process_root: &Path) -> io::Result<(OwnerRecords, Vec<Value>)> {
    let mut records = OwnerRecords::new();
    let mut errors = Vec::new();
    for member_slot in 0..3 {
        let file = File::open(process_root.join(format!("member-{member_slot}.log")))?;
        for (line_number, line) in BufReader::new(file).lines().enumerate() {
            let line = line?;
            let Some(record) = line.strip_prefix(PREFIX) else {
                continue;
            };
            if let Some((id, row)) = parse_row(member_slot, record) {
                records.entry(id).or_default().push(row);
            } else {
                errors.push(json!({"error":"malformed_owner_row", "member_slot":member_slot, "line":line_number + 1}));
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
        (None, Outcome::BeginUnavailable | Outcome::BeginBusy | Outcome::Timeout, None, None) => {
            index.is_none() && authority_changes.is_none()
        }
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

fn sdk_request(
    row: &RequestStages,
    writer_slot: u8,
    outcome: &str,
) -> Result<Invocation, &'static str> {
    if row.invoke_submit_ns.is_none() || row.grpc_send_poll_ns.is_none() {
        return Err("missing_sdk_submit_or_send");
    }
    if row.generation != writer_generation(writer_slot) || row.correlation == 0 {
        return Err("invalid_sdk_identity");
    }
    let response_recorded = match outcome {
        "applied" | "rejected" => {
            row.grpc_decoded_response_ns.is_some() && row.invoke_done_ns.is_some()
        }
        // The SDK propagates a refusal before reaching invoke_done.
        "sdk_error" => row.grpc_decoded_response_ns.is_some(),
        "local_timeout" => true,
        _ => return Err("unknown_sdk_outcome"),
    };
    if !response_recorded {
        return Err("missing_sdk_response");
    }
    Ok((row.generation, row.correlation))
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
    attempts: impl IntoIterator<Item = (u8, u64, &'a str)>,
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
    for (writer_slot, seq, outcome) in attempts {
        let slot = sdk_slot(writer_slot, seq);
        let row = sdk.rows.get(slot);
        let checked = row
            .ok_or("missing_sdk_slot")
            .and_then(|row| sdk_request(row, writer_slot, outcome));
        let (id, rows, error) = match checked {
            Ok(id) if slots.insert(slot) && sdk_ids.insert(id) => {
                let rows = owner.remove(&id).unwrap_or_default();
                let error = match validate_owner(writer_slot, outcome == "applied", &rows) {
                    Ok(Some(context)) if !contexts.insert(context.to_owned()) => {
                        Some("repeated_raft_context")
                    }
                    Ok(_) => None,
                    Err(error) => Some(error),
                };
                (Some(id), rows, error)
            }
            Ok(id) => (Some(id), Vec::new(), Some("repeated_sdk_request")),
            Err(error) => (None, Vec::new(), Some(error)),
        };
        if let Some(error) = error {
            errors.push(json!({"error":error, "writer_slot":writer_slot, "seq":seq}));
        }
        calls.push(json!({
            "writer_slot":writer_slot, "seq":seq,
            "generation":id.map(|id| id.0), "correlation":id.map(|id| id.1),
            "sdk_outcome":outcome,
            "sdk":row.map(sdk_record),
            "owner":rows,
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
        errors.push(json!({"error":"unmatched_owner_trace", "generation":generation, "correlation":correlation, "owner":rows}));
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
        result.attempts.iter().map(|attempt| {
            (
                writer.slot,
                attempt["seq"].as_u64().unwrap(),
                attempt["outcome"].as_str().unwrap(),
            )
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
    const CALLS: [(u8, u64, &str); 2] = [(1, 1, "applied"), (2, 1, "applied")];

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
        .map(|payload| {
            parse_row(
                member,
                &format!("{} 7 {payload}", writer_generation(member)),
            )
            .unwrap()
            .1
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
        [
            ((writer_generation(1), 7), owner_rows(1, CONTEXT_ONE)),
            ((writer_generation(2), 7), owner_rows(2, CONTEXT_TWO)),
        ]
        .into()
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
    }

    #[test]
    fn detects_missing_and_repeated_diagnostics() {
        let mut owner = two_writers();
        owner.get_mut(&(writer_generation(1), 7)).unwrap().remove(1);
        owner
            .get_mut(&(writer_generation(2), 7))
            .unwrap()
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
        owner.remove(&(writer_generation(1), 7));
        owner.insert((writer_generation(2), 7), owner_rows(1, CONTEXT_TWO));
        let report = reconcile(capture(0), CALLS, owner, Vec::new());
        assert_eq!(report["errors"][0]["error"], "missing_owner_trace");
        assert_eq!(report["errors"][1]["error"], "wrong_owner");

        let mut owner = two_writers();
        owner.insert((writer_generation(2), 7), owner_rows(2, CONTEXT_ONE));
        let report = reconcile(capture(0), CALLS, owner, Vec::new());
        assert_eq!(report["errors"][0]["error"], "repeated_raft_context");
    }

    #[test]
    fn refuses_to_infer_an_unrecorded_server_response() {
        let calls = [(1, 1, "sdk_error"), (2, 1, "applied")];
        let mut sdk = capture(0);
        sdk.rows[sdk_slot(1, 1)].invoke_done_ns = None;
        let report = reconcile(sdk, calls, two_writers(), Vec::new());
        assert_eq!(report["complete"], true);
        assert_eq!(report["calls"][0]["sdk"]["grpc_decoded_response_ns"], 8);
        assert!(report["calls"][0]["sdk"]["invoke_done_ns"].is_null());

        let mut sdk = capture(0);
        let row = &mut sdk.rows[sdk_slot(1, 1)];
        row.grpc_decoded_response_ns = None;
        row.invoke_done_ns = None;
        let report = reconcile(sdk, calls, two_writers(), Vec::new());
        assert_eq!(report["errors"][0]["error"], "missing_sdk_response");

        let mut sdk = capture(0);
        let row = &mut sdk.rows[sdk_slot(1, 1)];
        row.grpc_decoded_response_ns = None;
        row.invoke_done_ns = None;
        let calls = [(1, 1, "local_timeout"), (2, 1, "applied")];
        let report = reconcile(sdk, calls, two_writers(), Vec::new());
        assert_eq!(report["complete"], true);
        assert_eq!(report["calls"][0]["sdk_outcome"], "local_timeout");
        assert!(report["calls"][0]["sdk"]["invoke_done_ns"].is_null());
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
        assert!(parse_row(1, "75101 7 {\"stage\":\"unknown\"}").is_none());
        assert!(parse_row(1, "75101 0 {\"stage\":\"entered\"}").is_none());
    }
}
