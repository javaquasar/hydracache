use super::super::history::{self, HistoryProfile, PartitionHistory, PutBounds};
use super::super::{
    decision_bounds, read_owner_records, reconcile, sdk_slot, validate_server_history,
    validate_traced_attempt, HistoryInput, ReadRecords, WriterAttempt,
};
use super::*;

#[test]
fn plan027_6e_replays_fixture_keys_without_storing_the_key_bytes() {
    let raw = b"m3/writer/1/13".to_vec();
    let (partition, storage) = fixture_imap_scope().locate(raw.clone()).unwrap();
    let mut seed = json!({
        "key_fixture_index":13,"partition":partition.value(),
        "key_sha256":sha256_hex(&raw),"storage_key_sha256":sha256_hex(storage.as_bytes()),
    });
    let profile = HistoryProfile::V2;
    assert_eq!(Key::read(&seed, profile, "writer/1").unwrap().raw, raw);
    seed["key_fixture_index"] = json!(14);
    assert_eq!(
        Key::read(&seed, profile, "writer/1").err(),
        Some("history_invalid_fixture_key")
    );
    seed["key_fixture_index"] = json!(5000);
    assert!(Key::read(&seed, profile, "writer/1").is_err());
}
use hydracache_client_hc2::od7_pair::{Capture, RequestStages};
use serde_json::json;

fn captured_writer() -> Writer<'static> {
    let scope = hydracache_server::imap_replicated_read::ReplicaReadScope::new(
        "tenant".to_owned(),
        Namespace::new("orders").unwrap(),
        std::num::NonZeroU64::MIN,
        |_| None,
    );
    let raw = b"key".to_vec();
    let (partition, storage) = scope.locate(raw.clone()).unwrap();
    let role = |name: &str| Role {
        node: hydracache::fnv1a64_bytes(name.as_bytes()).max(1),
        generation: 1,
    };
    Writer {
        slot: 1,
        key: Key {
            raw,
            storage,
            partition,
        },
        owner: "b",
        backups: vec!["c"],
        roles: Roles {
            owner: role("b"),
            backups: vec![role("c")],
        },
    }
}

fn captured_request(value: &[u8]) -> ClientRequest {
    ClientRequest::Put {
        ns: Namespace::new("orders").unwrap(),
        key: StructuredKey::new(vec!["key".to_owned()]).unwrap(),
        value: value.to_vec(),
        ttl_ms: None,
        dimensions: vec![],
    }
}

fn capture_path(case: &str) -> std::path::PathBuf {
    std::path::PathBuf::from(std::env::var_os("PLAN027_6C_M3_LOGS").expect("server log directory"))
        .join(case)
}

fn changed_log(case: &str, change: impl FnMut(&str) -> String) -> tempfile::TempDir {
    changed_member_log(case, 1, change)
}

fn changed_member_log(
    case: &str,
    changed: u8,
    change: impl FnMut(&str) -> String,
) -> tempfile::TempDir {
    let original = capture_path(case);
    let copy = tempfile::tempdir().unwrap();
    for member in (0..3).filter(|member| *member != changed) {
        let name = format!("member-{member}.log");
        std::fs::copy(original.join(&name), copy.path().join(name)).unwrap();
    }
    let name = format!("member-{changed}.log");
    let text = std::fs::read_to_string(original.join(&name)).unwrap();
    let rows: Vec<_> = text.lines().map(change).collect();
    assert!(text.lines().ne(rows.iter().map(String::as_str)));
    std::fs::write(copy.path().join(name), rows.join("\n") + "\n").unwrap();
    copy
}

/// Call 2 is the only forwarded call of a capture, and the owner logs it by
/// fingerprint.
fn change_put_path(line: &str, correlation: u64, change: impl FnOnce(&mut Value)) -> String {
    let prefix = super::super::PUT_PATH_PREFIX;
    let marker = format!("{prefix}75101 {correlation} ");
    let forwarded = format!("{prefix}owner_call ");
    let at = if line.starts_with(&marker) {
        marker.len()
    } else if correlation == 2 && line.starts_with(&forwarded) {
        line.find('{').unwrap()
    } else {
        return line.to_owned();
    };
    let mut path = serde_json::from_str(&line[at..]).unwrap();
    change(&mut path);
    format!("{}{path}", &line[..at])
}

fn captured_nodes() -> [u64; 3] {
    ["a", "b", "c"].map(|name| hydracache::fnv1a64_bytes(name.as_bytes()).max(1))
}

fn parsed_capture(root: &Path) -> Result<(ReadRecords, Vec<PartitionHistory>), Value> {
    let nodes = captured_nodes();
    let profile = HistoryProfile::V1;
    let records = read_owner_records(
        root,
        &[],
        Some(&nodes),
        Some("plan027-6c"),
        // The live stand passes the same empty table.
        Some(&BTreeMap::new()),
        Some(profile),
    )
    .expect("all three member logs");
    let mut partitions = BTreeMap::<u32, PartitionHistory>::new();
    for row in &records.effects {
        let effect = &row.record["data"];
        if row.member_slot == 2 && effect["result"] == "effective" {
            let prefix = Prefix::deserialize(&effect["after"]).unwrap();
            partitions
                .entry(prefix.partition)
                .or_insert(PartitionHistory {
                    seed: prefix,
                    terminal: None,
                })
                .terminal = Some(prefix);
        }
    }
    let partitions: Vec<_> = partitions.into_values().collect();
    let seeds: Vec<_> = partitions.iter().map(|p| p.seed).collect();
    let records = read_owner_records(
        root,
        &seeds,
        Some(&nodes),
        Some("plan027-6c"),
        // The live stand passes the same empty table.
        Some(&BTreeMap::new()),
        Some(profile),
    )
    .expect("all three member logs");
    if let Some(error) = records.errors.first().or(records.epoch_log_error.as_ref()) {
        return Err(error.clone());
    }
    Ok((records, partitions))
}

fn replay_logs(root: &Path, case: &str) -> Result<Value, Value> {
    let (records, partitions) = parsed_capture(root)?;
    let scenarios: &[(&[u8], &str)] = match case {
        "CancelledRedelivery" => &[(b"new", "local_timeout")],
        "Flush" => &[(b"first", "sdk_error"), (b"second", "applied")],
        "FlushChain" => &[
            (b"first", "sdk_error"),
            (b"second", "sdk_error"),
            (b"third", "applied"),
        ],
        "Deadline" | "ReadDeadline" | "CoverageDeadline" | "CoverageRefused" => {
            &[(b"first", "sdk_error"), (b"second", "sdk_error")]
        }
        "CancelAck" | "CancelRead" | "CancelCoverage" => {
            &[(b"first", "sdk_error"), (b"second", "local_timeout")]
        }
        "CancelAckLate" => &[(b"first", "local_timeout"), (b"second", "local_timeout")],
        _ => match matrix_outcome(case).expect("known case") {
            "applied" => &[(b"first", "sdk_error"), (b"second", "applied")],
            "local_timeout" => &[(b"first", "sdk_error"), (b"second", "local_timeout")],
            _ => &[(b"first", "sdk_error"), (b"second", "sdk_error")],
        },
    };
    let calls: Vec<_> = scenarios
        .iter()
        .enumerate()
        .map(|(offset, &(value, outcome))| {
            let error = if case.ends_with("ReadDeadline") && offset == 1 {
                "DeadlineExceeded"
            } else {
                "Unavailable"
            };
            (offset as u64 + 1, captured_request(value), outcome, error)
        })
        .collect();
    let bounds = capture_bounds(&records, &calls)?;
    let report = capture_history(&records, &partitions, &bounds)?;
    let (calls, effects) = capture_effects(&records, &report, &calls)?;
    assign_effects(&calls, &effects)
        .map(|origins| json!(origins))
        .map_err(|reason| json!({"error":reason}))
}

type CaptureCall = (u64, ClientRequest, &'static str, &'static str);

fn capture_bounds(records: &ReadRecords, calls: &[CaptureCall]) -> Result<Vec<PutBounds>, Value> {
    let writer = captured_writer();
    let mut bounds = Vec::new();
    for (seq, request, outcome, error_code) in calls {
        let ClientRequest::Put { value, .. } = request else {
            unreachable!()
        };
        let id = (75101, *seq);
        let error = |reason| json!({"error":reason,"call":id});
        let invocation = records
            .calls
            .get(&id)
            .ok_or_else(|| error("missing_put_path"))?;
        let attempt = WriterAttempt {
            writer_slot: 1,
            partition: writer.key.partition.value(),
            seq: *seq,
            outcome,
            error_code: (*outcome == "sdk_error").then_some(*error_code),
            retry_advice: Some("Never"),
            peer_rejected: false,
            value_sha256: Some(&sha256_hex(value)),
        };
        let checked = validate_server_history(attempt, invocation, Some(&captured_nodes()), 1)
            .map_err(error)?;
        if *outcome == "applied" {
            let super::super::ServerValidation::Put {
                execution_index: Some(proof),
                ..
            } = checked
            else {
                panic!("no execution proof")
            };
            bounds.push(decision_bounds(&invocation.put_path[0], proof).expect("PUT bounds"));
        }
    }
    Ok(bounds)
}

fn capture_history(
    records: &ReadRecords,
    partitions: &[PartitionHistory],
    bounds: &[PutBounds],
) -> Result<Value, Value> {
    history::validate(
        HistoryProfile::V1,
        HistoryInput {
            run: "plan027-6c",
            nodes: captured_nodes(),
            partitions,
            successful_puts: bounds,
        },
        &records.epochs,
        &records.effects,
        &[],
    )
}

fn capture_effects(
    records: &ReadRecords,
    report: &Value,
    invocations: &[CaptureCall],
) -> Result<(Vec<Call>, Vec<Transition>), Value> {
    let writer = captured_writer();
    let mut ledger = Ledger::new(&records.epochs);
    let effects: Vec<_> = ledger
        .read_effects(report)?
        .into_iter()
        .map(|(_, transition)| transition)
        .collect();
    let mut calls = Vec::new();
    for (seq, request, outcome, _) in invocations {
        let id = (75101, *seq);
        let invocation = &records.calls[&id];
        let mut call = Call {
            id,
            applied: *outcome == "applied",
            installed: vec![],
            submitted: vec![],
            invalidated: vec![],
            predecessor: None,
        };
        path_evidence(
            &invocation.put_path[0],
            invocation,
            &writer,
            request,
            &mut call,
            &mut ledger,
        )
        .map_err(|reason| json!({"error":reason,"call":id}))?;
        calls.push(call);
    }
    Ok((calls, effects))
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6c_review1_accepts_ack_cancellation() {
    for (case, expected) in [
        ("CancelAck", json!([])),
        ("CancelAckLate", json!([{"own_proposal":[75101,1]}])),
    ] {
        assert_eq!(
            replay_logs(&capture_path(case), case),
            Ok(expected),
            "{case}"
        );
    }
    for (pointer, field) in [
        ("/continuity", "predecessor"),
        ("/continuity/predecessor", "proof_context"),
    ] {
        let copy = changed_log("CancelAck", |line| {
            change_put_path(line, 2, |path| {
                let completion = path.pointer_mut(pointer).unwrap().as_object_mut().unwrap();
                assert!(completion.remove(field).is_some());
            })
        });
        assert_eq!(
            replay_logs(copy.path(), "CancelAck").unwrap_err()["error"],
            "unexplained_put_decision"
        );
    }
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6c_review1_accepts_successor_after_failed_flush() {
    assert_eq!(
        replay_logs(&capture_path("Flush"), "Flush"),
        Ok(json!([
            {"completed_by_successor":{"original":[75101,1],"successor":[75101,2]}},
            {"own_proposal":[75101,2]}
        ]))
    );
    let copy = changed_log("Flush", |line| {
        change_put_path(line, 2, |path| {
            path["continuity"]["predecessor"] = Value::Null;
        })
    });
    assert_eq!(
        replay_logs(copy.path(), "Flush").unwrap_err()["error"],
        "unclaimed_effect_on_writer_partition"
    );
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6c_review1_rejects_late_certification() {
    let case = "Deadline";
    let expected = json!([{"completed_by_successor":{"original":[75101,1],"successor":[75101,2]}}]);
    assert_eq!(replay_logs(&capture_path(case), case), Ok(expected));
    let copy = changed_log(case, |line| {
        change_put_path(line, 2, |path| {
            assert_eq!(path["continuity"]["predecessor"]["outcome"], "unknown");
            path["continuity"]["predecessor"]["outcome"] = json!("certified");
        })
    });
    assert_eq!(
        replay_logs(copy.path(), case).unwrap_err()["error"],
        "history_predecessor_outcome_mismatch"
    );
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6c_review1_accepts_cancelled_redelivery() {
    let case = "CancelledRedelivery";
    assert_eq!(
        replay_logs(&capture_path(case), case),
        Ok(json!([{"own_proposal":[75101,1]}]))
    );
}

fn captured_expired_proposals() -> (Value, Vec<Value>) {
    let path: Value = serde_json::from_str(
        &std::fs::read_to_string(capture_path("TwoExpiredProposals.json")).unwrap(),
    )
    .unwrap();
    let expected: Vec<_> = array(&path["continuity"]["installations"])
        .iter()
        .map(|row| row["image"].clone())
        .collect();
    assert_eq!(inspect_images(&path, &expected), Ok(()));
    (path, expected)
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6c_review1_rejects_missing_mutation() {
    let (mut path, expected) = captured_expired_proposals();
    assert!(path["continuity"]
        .as_object_mut()
        .unwrap()
        .remove("mutation")
        .is_some());
    assert_eq!(
        inspect_images(&path, &expected),
        Err("history_mutation_image_missing")
    );
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6c_review1_rejects_stale_mutation() {
    let (mut path, expected) = captured_expired_proposals();
    path["continuity"]["mutation"] = expected[0].clone();
    assert_eq!(
        inspect_images(&path, &expected),
        Err("history_mutation_image_mismatch")
    );
}

fn prefix(epoch: u64, version: u64, previous: [u8; 32], digest: u8) -> Prefix {
    Prefix {
        epoch,
        version,
        previous,
        digest: [digest; 32],
        partition: 17,
    }
}

fn images() -> (Value, Vec<Value>) {
    let image = |prefix| {
        json!({"prefix":prefix,"key_sha256":vec![3u8; 32],
        "value_sha256":vec![4u8; 32]})
    };
    let first = image(prefix(5, 2, [1; 32], 2));
    let second = image(prefix(6, 2, [1; 32], 5));
    let expected = vec![first.clone(), second.clone()];
    let path = json!({
        "continuity":{
            "registration":{"owner":{"generation":1},"backups":[{"generation":1}]},
            "mutation":second, "fresh_install":{"prefix":first["prefix"]},
            "proposed_images":[first, second],
            "installations":[
                {"number":1,"attempt":0,"kind":"write","image":first,"flush":"durable"},
                {"number":2,"attempt":1,"kind":"continuation","image":second,"flush":"durable"}
            ]
        },
        "events":[
            {"stage":"local_install","outcome":"pending"},
            {"stage":"local_flush","outcome":"durable"},
            {"stage":"continuation","outcome":"reinstall"},
            {"stage":"continuation","outcome":"durable"}
        ],
        "continuations":[{"attempt":1,"prepared":{"prefix":second["prefix"]},"durable":true}]
    });
    (path, expected)
}

macro_rules! image_case {
    ($name:ident, $pointer:literal, $replacement:expr, $error:literal) => {
        #[test]
        fn $name() {
            let (mut path, expected) = images();
            assert_eq!(inspect_images(&path, &expected), Ok(()));
            *path.pointer_mut($pointer).unwrap() = json!($replacement);
            assert_eq!(inspect_images(&path, &expected), Err($error));
        }
    };
}

image_case!(
    plan027_6c_rejects_mutation_value,
    "/continuity/mutation/value_sha256/0",
    9,
    "history_installed_value_digest_mismatch"
);
image_case!(
    plan027_6c_rejects_fresh_install_digest,
    "/continuity/fresh_install/prefix/digest/0",
    9,
    "history_fresh_install_mismatch"
);
image_case!(
    plan027_6c_rejects_first_key_digest,
    "/continuity/installations/0/image/key_sha256/0",
    9,
    "history_installed_key_digest_mismatch"
);
image_case!(
    plan027_6c_rejects_registration_backup_generation,
    "/continuity/registration/backups/0/generation",
    9,
    "history_registration_roles_mismatch"
);
image_case!(
    plan027_6c_rejects_intermediate_previous,
    "/continuity/installations/0/image/prefix/previous/0",
    9,
    "history_install_position_mismatch"
);
image_case!(
    plan027_6c_rejects_reinstallation_version,
    "/continuity/installations/1/image/prefix/version",
    9,
    "history_install_position_mismatch"
);
image_case!(
    plan027_6c_rejects_flush_result,
    "/continuity/installations/1/flush",
    "failed",
    "history_install_flush_mismatch"
);
image_case!(
    plan027_6c_rejects_intermediate_confirmed_value,
    "/continuity/installations/0/image/value_sha256/0",
    9,
    "history_installed_value_digest_mismatch"
);

fn predecessor() -> (Vec<Call>, Vec<(Prefix, Option<Prefix>)>) {
    let seed = prefix(5, 1, [0; 32], 1);
    let a = prefix(5, 2, seed.digest, 2);
    let b = prefix(5, 3, a.digest, 3);
    (
        vec![
            Call {
                id: (75101, 1),
                applied: false,
                installed: vec![(a, Some(seed))],
                submitted: vec![],
                invalidated: vec![],
                predecessor: None,
            },
            Call {
                id: (75101, 2),
                applied: true,
                installed: vec![(b, Some(a))],
                submitted: vec![b],
                invalidated: vec![],
                predecessor: Some((a, Some(seed))),
            },
        ],
        vec![(a, Some(seed)), (b, Some(a))],
    )
}

#[test]
fn plan027_6c_rejects_removed_send() {
    let (mut calls, effects) = predecessor();
    assert_eq!(assign_effects(&calls, &effects).map(drop), Ok(()));
    calls[1].submitted.clear();
    assert_eq!(
        assign_effects(&calls, &effects).map(drop),
        Err("history_effect_without_submission")
    );
}

#[test]
fn plan027_6c_rejects_storage_unavailable_without_completion() {
    let (mut calls, effects) = predecessor();
    calls[1].predecessor = None;
    assert_eq!(
        assign_effects(&calls, &effects).map(drop),
        Err("history_effect_without_submission")
    );
}

#[test]
fn plan027_6c_rejects_changed_predecessor_prefix() {
    let (mut calls, effects) = predecessor();
    calls[1].predecessor.as_mut().unwrap().0.digest[0] ^= 1;
    assert_eq!(
        assign_effects(&calls, &effects).map(drop),
        Err("history_predecessor_without_original")
    );
}

#[test]
fn plan027_6c_rejects_predecessor_claimed_by_successor() {
    let (mut calls, effects) = predecessor();
    calls[1].installed.push(effects[0]);
    calls[1].submitted.push(effects[0].0);
    assert_eq!(
        assign_effects(&calls, &effects).map(drop),
        Err("history_effect_multiple_originals")
    );
}

#[test]
fn plan027_6c_rejects_second_effect() {
    let (mut calls, mut effects) = predecessor();
    let second = prefix(5, 4, effects[1].0.digest, 4);
    effects.push((second, Some(effects[1].0)));
    calls[1].installed.push(effects[2]);
    calls[1].submitted.push(second);
    assert_eq!(
        assign_effects(&calls, &effects).map(drop),
        Err("history_call_multiple_effects")
    );
}

#[test]
fn plan027_6c_rejects_missing_invalidation() {
    let (mut calls, effects) = predecessor();
    let old = prefix(4, 3, effects[0].0.digest, 4);
    calls[1].installed.insert(0, (old, effects[1].1));
    calls[1].submitted.insert(0, old);
    calls[1].invalidated.push(old);
    assert_eq!(assign_effects(&calls, &effects).map(drop), Ok(()));
    calls[1].invalidated.clear();
    assert_eq!(
        assign_effects(&calls, &effects).map(drop),
        Err("history_missing_proposal_invalidation")
    );
}

#[test]
fn plan027_6c_rejects_success_without_effect() {
    let (calls, effects) = predecessor();
    assert_eq!(
        assign_effects(&calls, &effects[..1]).map(drop),
        Err("history_success_without_effect")
    );
}

fn check_cancellation_after_certifying_predecessor(case: &str, has_proof: bool) {
    let expected = json!([{"completed_by_successor":{"original":[75101,1],"successor":[75101,2]}}]);
    let (mut records, _) = parsed_capture(&capture_path(case)).unwrap();
    {
        let path = &records.calls[&(75101, 2)].put_path[0].record;
        assert_eq!(
            path.events
                .iter()
                .rev()
                .take(2)
                .map(|event| event.step())
                .collect::<Vec<_>>(),
            [("decision", "cancelled"), ("prepare", "started")]
        );
        assert_eq!(
            path.continuity.as_ref().unwrap()["predecessor"]["outcome"],
            "certified"
        );
        assert_eq!(
            path.predecessor_read
                .as_ref()
                .unwrap()
                .proof_index
                .is_some(),
            has_proof
        );
        assert_eq!(
            replay_logs(&capture_path(case), case),
            Ok(expected.clone()),
            "{case}"
        );

        for (pointer, replacement) in [
            ("/continuity/predecessor", Value::Null),
            ("/continuity/predecessor/outcome", json!("unknown")),
            ("/predecessor_read", Value::Null),
            (
                "/predecessor_read/prefix/digest/0",
                json!(path.predecessor_read.as_ref().unwrap().prefix.digest[0] ^ 1),
            ),
        ] {
            let copy = changed_log(case, |line| {
                change_put_path(line, 2, |path| {
                    let value = path.pointer_mut(pointer).unwrap();
                    assert_ne!(*value, replacement);
                    *value = replacement.clone();
                })
            });
            assert_eq!(
                replay_logs(copy.path(), case).unwrap_err()["error"],
                "unexplained_put_decision",
                "{pointer}"
            );
        }
    }
    records.calls.get_mut(&(75101, 2)).unwrap().history_v1 = false;
    let calls = [
        (1, captured_request(b"first"), "sdk_error", "Unavailable"),
        (
            2,
            captured_request(b"second"),
            "local_timeout",
            "Unavailable",
        ),
    ];
    assert_eq!(
        capture_bounds(&records, &calls).map(drop).unwrap_err()["error"],
        "unexplained_put_decision"
    );
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6c_review2_accepts_cancellation_during_predecessor_read() {
    check_cancellation_after_certifying_predecessor("CancelRead", false);
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6c_review2_accepts_cancellation_during_predecessor_coverage() {
    check_cancellation_after_certifying_predecessor("CancelCoverage", true);
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6c_review2_accepts_preinstall_deadline_and_coverage_refusal() {
    let expected = json!([{"completed_by_successor":{"original":[75101,1],"successor":[75101,2]}}]);
    for case in ["ReadDeadline", "CoverageDeadline", "CoverageRefused"] {
        assert_eq!(
            replay_logs(&capture_path(case), case),
            Ok(expected.clone()),
            "{case}"
        );
    }
}

const MATRIX_ENDS: [(&str, &str, usize); 13] = [
    ("CancelAck", "local_timeout", 0),
    ("AckDeadline", "sdk_error", 0),
    ("CancelProposalLate", "local_timeout", 1),
    ("CancelProposalNever", "local_timeout", 0),
    ("DeadlineLate", "sdk_error", 1),
    ("DeadlineNever", "sdk_error", 0),
    ("CancelRead", "local_timeout", 1),
    ("ReadDeadline", "sdk_error", 1),
    ("CancelCoverage", "local_timeout", 1),
    ("CoverageDeadline", "sdk_error", 1),
    ("CoverageRefused", "sdk_error", 1),
    ("OwnFlush", "sdk_error", 1),
    ("Success", "applied", 2),
];

fn matrix_outcome(case: &str) -> Option<&'static str> {
    let end = case.strip_prefix("M-")?.rsplit('-').next()?;
    MATRIX_ENDS
        .iter()
        .find(|(name, _, _)| *name == end)
        .map(|(_, outcome, _)| *outcome)
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6c_review3_predecessor_matrix() {
    let origins = [
        json!({"completed_by_successor":{"original":[75101,1],"successor":[75101,2]}}),
        json!({"own_proposal":[75101,2]}),
    ];
    let mut failures = Vec::new();
    for state in ["durable", "failed"] {
        for route in ["direct", "forwarded"] {
            for (end, outcome, effects) in MATRIX_ENDS {
                let case = format!("M-{state}-{route}-{end}");
                let result = replay_logs(&capture_path(&case), &case);
                if result != Ok(json!(origins[..effects])) {
                    failures.push(format!("{case}: {result:?}"));
                }
                if route == "forwarded" && outcome == "local_timeout" {
                    let copy = changed_member_log(&case, 2, |line| {
                        if line.contains(r#""stage":"send_stopped""#) {
                            String::new()
                        } else {
                            line.to_owned()
                        }
                    });
                    assert_eq!(
                        replay_logs(copy.path(), &case).unwrap_err()["error"],
                        "missing_forward_owner_reply",
                        "{case}"
                    );
                }
                // No effect of A may pass without the record of its completion.
                let copy = changed_log(&case, |line| {
                    change_put_path(line, 2, |path| {
                        assert!(path["continuity"]["predecessor"].is_object());
                        path["continuity"]["predecessor"] = Value::Null;
                    })
                });
                let altered = replay_logs(copy.path(), &case);
                let expected = match (state, route, end) {
                    (_, _, "AckDeadline" | "DeadlineNever") => None,
                    ("failed", "direct", _) if effects > 0 => {
                        Some("unclaimed_effect_on_writer_partition")
                    }
                    ("failed", _, "CancelProposalLate" | "DeadlineLate") => {
                        Some("unclaimed_effect_on_writer_partition")
                    }
                    (_, _, "DeadlineLate") => Some("history_effect_without_submission"),
                    (_, _, "ReadDeadline" | "CoverageDeadline" | "CoverageRefused") => {
                        Some("history_predecessor_completion_missing")
                    }
                    (_, _, "OwnFlush" | "Success") => Some("history_invalid_install_attempt"),
                    _ => Some("unexplained_put_decision"),
                };
                let actual = altered
                    .as_ref()
                    .err()
                    .and_then(|error| error["error"].as_str());
                if actual != expected || (expected.is_none() && altered != Ok(json!([]))) {
                    failures.push(format!(
                        "{case} without completion: expected {expected:?}; {altered:?}"
                    ));
                }
            }
        }
    }
    assert!(failures.is_empty(), "{failures:#?}");
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6d_rejects_changed_send_stop() {
    let case = "M-durable-forwarded-CancelAck";
    assert_eq!(replay_logs(&capture_path(case), case), Ok(json!([])));
    for (field, value, error) in [
        (
            "reason",
            json!("draining_before_send"),
            "receive_after_forward_send_stop",
        ),
        ("correlation", json!(1), "invalid_forward_send_stop"),
        ("send_no", json!(2), "invalid_forward_send_stop"),
        ("dropped", json!(false), "put_decision_reply_mismatch"),
    ] {
        let copy = changed_member_log(case, 2, |line| {
            let Some((head, body)) = line.split_once(" {") else {
                return line.to_owned();
            };
            if !line.contains(r#""stage":"send_stopped""#) {
                return line.to_owned();
            }
            let mut row: Value = serde_json::from_str(&format!("{{{body}")).unwrap();
            assert_ne!(row[field], value);
            row[field] = value.clone();
            format!("{head} {row}")
        });
        assert_eq!(
            replay_logs(copy.path(), case).unwrap_err()["error"],
            error,
            "{field}"
        );
    }
    let copy = changed_member_log(case, 2, |line| {
        if !line.contains(r#""stage":"send_stopped""#) {
            return line.to_owned();
        }
        format!(
            "HYDRACACHE_M3_OWNER_CALL {} {}",
            "a".repeat(64),
            line.splitn(3, ' ').nth(2).unwrap()
        )
    });
    assert_eq!(
        replay_logs(copy.path(), case).unwrap_err()["error"],
        "unmatched_forward_fingerprint"
    );
}

fn replay_refresh(root: &Path, case: &str) -> Result<Value, Value> {
    replay_refresh_sdk(root, case, None)
}

fn replay_refresh_sdk(
    root: &Path,
    case: &str,
    sdk_result: Option<(&str, bool)>,
) -> Result<Value, Value> {
    let topology: Value =
        serde_json::from_slice(&std::fs::read(capture_path(case).join("topology.json")).unwrap())
            .unwrap();
    let members: [&str; 3] =
        std::array::from_fn(|index| topology["members"][index].as_str().unwrap());
    let node = |name: &str| hydracache::fnv1a64_bytes(name.as_bytes()).max(1);
    let nodes = members.map(node);
    let owner = topology["execution"].as_str().unwrap();
    let execution = members.iter().position(|name| *name == owner).unwrap() as u8;
    let backups: Vec<_> = topology["backups"]
        .as_array()
        .unwrap()
        .iter()
        .map(|name| name.as_str().unwrap())
        .collect();
    let partitions = [
        PartitionHistory {
            seed: Prefix::deserialize(&topology["seed"]).unwrap(),
            terminal: Some(Prefix::deserialize(&topology["terminal"]).unwrap()),
        },
        PartitionHistory {
            seed: Prefix::deserialize(&topology["unrelated_seed"]).unwrap(),
            terminal: Some(Prefix::deserialize(&topology["unrelated_terminal"]).unwrap()),
        },
    ];
    let records = read_owner_records(
        root,
        &partitions.map(|partition| partition.seed),
        Some(&nodes),
        Some("plan027-6c"),
        Some(&BTreeMap::from([((75101, 1), execution)])),
        Some(HistoryProfile::V1),
    )
    .unwrap();
    if let Some(error) = records.errors.first().or(records.epoch_log_error.as_ref()) {
        return Err(error.clone());
    }
    let role = |name| Role {
        node: node(name),
        generation: 1,
    };
    let writer = Writer {
        owner,
        roles: Roles {
            owner: role(owner),
            backups: backups.iter().map(|&name| role(name)).collect(),
        },
        backups,
        ..captured_writer()
    };
    let applied = matches!(
        case,
        "Remote" | "Local" | "SameOwner" | "DrainAfterTransfer" | "SecondCallWaitsThenReauthorizes"
    );
    let cancelled = matches!(case, "CancelRefresh" | "CancelOwnerWait");
    let digest = sha256_hex(b"after refusal");
    let mut attempt = WriterAttempt {
        writer_slot: 1,
        partition: writer.key.partition.value(),
        seq: 1,
        value_sha256: Some(&digest),
        outcome: if applied {
            "applied"
        } else if cancelled {
            "local_timeout"
        } else {
            "sdk_error"
        },
        error_code: if applied || cancelled {
            None
        } else if case.ends_with("Deadline") || case.starts_with("DeadlineBefore") {
            Some("DeadlineExceeded")
        } else {
            Some("Unavailable")
        },
        retry_advice: (!applied && !cancelled).then_some("Never"),
        peer_rejected: !applied && !cancelled,
    };
    if let Some((outcome, decoded)) = sdk_result {
        attempt.outcome = outcome;
        attempt.peer_rejected = outcome == "sdk_error";
        attempt.error_code = attempt
            .peer_rejected
            .then_some(attempt.error_code.unwrap_or("Unavailable"));
        attempt.retry_advice = attempt.peer_rejected.then_some("Never");
        if outcome == "sdk_timeout" {
            attempt.outcome = "sdk_error";
            attempt.error_code = Some("DeadlineExceeded");
            attempt.retry_advice = Some("Never");
        }
        let slot = sdk_slot(1, 1);
        let mut rows = Vec::new();
        rows.resize_with(slot + 1, RequestStages::default);
        rows[slot] = RequestStages {
            generation: 75101,
            correlation: 1,
            invoke_submit_ns: Some(1),
            grpc_send_poll_ns: Some(2),
            grpc_decoded_response_ns: decoded.then_some(3),
            invoke_done_ns: (outcome == "applied").then_some(4),
        };
        let report = reconcile(
            Capture {
                rows,
                repeated_stages: 0,
            },
            [attempt],
            records.calls,
            records.errors,
            Some(nodes),
            writer.backups.len(),
            true,
        );
        if let Some(error) = report["errors"].as_array().unwrap().first() {
            return Err(error.clone());
        }
        return Ok(report);
    }
    let id = (75101, 1);
    let error = |reason| json!({"error":reason,"call":id});
    let empty = InvocationRows::default();
    let invocation = records.calls.get(&id).unwrap_or(&empty);
    let checked = validate_traced_attempt(
        attempt,
        invocation,
        Some(&nodes),
        writer.backups.len(),
        true,
    )
    .map_err(error)?;
    let mut bounds = Vec::new();
    if applied {
        let super::super::ServerValidation::Put {
            execution_index: Some(proof),
            ..
        } = checked
        else {
            panic!("missing successful PUT proof");
        };
        bounds.push(decision_bounds(&invocation.put_path[0], proof).expect("PUT bounds"));
    }
    let report = capture_history(&records, &partitions, &bounds)?;
    let mut ledger = Ledger::new(&records.epochs);
    let effects: Vec<_> = ledger
        .read_effects(&report)?
        .into_iter()
        .map(|(_, transition)| transition)
        .collect();
    let mut call = Call {
        id,
        applied,
        installed: vec![],
        submitted: vec![],
        invalidated: vec![],
        predecessor: None,
    };
    if let Some(path) = invocation.put_path.first() {
        path_evidence(
            path,
            invocation,
            &writer,
            &captured_request(b"after refusal"),
            &mut call,
            &mut ledger,
        )
        .map_err(error)?;
    }
    assign_effects(&[call], &effects)
        .map(|origins| json!(origins))
        .map_err(error)
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6d_review1_owner_wait_with_two_backups() {
    let case = "SecondCallWaitsThenReauthorizes";
    assert_eq!(
        replay_refresh(&capture_path(case), case),
        Ok(json!([{"own_proposal":[75101,1]}]))
    );
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6d_review1_sdk_terminal_matrix() {
    let mut failures = Vec::new();
    for (case, exact, cancellation_error) in [
        ("RouteRefused", "sdk_error", Some("forward_reply_mismatch")),
        (
            "RefreshRefused",
            "sdk_error",
            Some("invalid_forward_refresh_stop_reply"),
        ),
        (
            "SecondNotStarted",
            "sdk_error",
            Some("forward_reply_mismatch"),
        ),
        (
            "DrainBeforeSecond",
            "sdk_error",
            Some("put_decision_reply_mismatch"),
        ),
        (
            "FirstDeadline",
            "sdk_error",
            Some("put_decision_reply_mismatch"),
        ),
        (
            "SecondDeadline",
            "sdk_error",
            Some("put_decision_reply_mismatch"),
        ),
        (
            "SecondLost",
            "sdk_error",
            Some("put_decision_reply_mismatch"),
        ),
        (
            "LostStored",
            "sdk_error",
            Some("put_decision_reply_mismatch"),
        ),
        (
            "DrainAfterTransfer",
            "applied",
            Some("forward_reply_mismatch"),
        ),
        (
            "IngressRefused",
            "sdk_error",
            Some("forward_reply_mismatch"),
        ),
        (
            "DeadlineBeforeFirstSend",
            "sdk_error",
            Some("put_decision_reply_mismatch"),
        ),
        (
            "DeadlineBeforeOwnerCall",
            "sdk_error",
            Some("put_decision_reply_mismatch"),
        ),
        (
            "NoOwnerTransport",
            "sdk_error",
            Some("put_decision_reply_mismatch"),
        ),
        ("CancelRefresh", "local_timeout", None),
        ("CancelOwnerWait", "local_timeout", None),
    ] {
        // A dropped request has no exact SDK response. Its client-side
        // completion is the same local timeout as a reply lost at the SDK.
        for (outcome, decoded, expected) in [
            (
                if exact == "local_timeout" {
                    "sdk_error"
                } else {
                    exact
                },
                true,
                (exact == "local_timeout").then_some("hc2_sdk_outcome_mismatch"),
            ),
            ("local_timeout", false, None),
            // The reply can arrive after the writer stopped waiting, and the
            // equal timer of the SDK can stop the wait first.
            ("local_timeout", true, None),
            ("sdk_timeout", false, None),
            ("sdk_timeout", true, None),
            (
                if exact == "applied" {
                    "sdk_error"
                } else {
                    "applied"
                },
                true,
                Some("hc2_sdk_outcome_mismatch"),
            ),
        ] {
            let result = replay_refresh_sdk(&capture_path(case), case, Some((outcome, decoded)));
            let actual = result
                .as_ref()
                .err()
                .and_then(|error| error["error"].as_str());
            if actual != expected {
                failures.push(format!(
                    "{case} / {outcome} / decoded={decoded}: {actual:?}, expected {expected:?}"
                ));
            }
        }
        let original = capture_path(case);
        let changed = cancellation_error.map(|_| changed_member_log(case, 2, |line| {
            if line.starts_with("HYDRACACHE_M3_REPLY 75101 1 ") {
                r#"HYDRACACHE_M3_REPLY 75101 1 {"applied":null,"cancelled":true,"error":null,"kind":"cancelled","retry":null}"#.to_owned()
            } else {
                line.to_owned()
            }
        }));
        let root = changed
            .as_ref()
            .map_or(original.as_path(), tempfile::TempDir::path);
        let result = replay_refresh_sdk(root, case, Some(("local_timeout", false)));
        let actual = result
            .as_ref()
            .err()
            .and_then(|error| error["error"].as_str());
        if actual != cancellation_error {
            failures.push(format!(
                "{case} / cancelled: {actual:?}, expected {cancellation_error:?}"
            ));
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6d_review1_refused_before_sent() {
    for (case, reason) in [
        ("DeadlineBeforeFirstSend", "expired"),
        ("DeadlineBeforeOwnerCall", "expired"),
        ("NoOwnerTransport", "no_transport"),
    ] {
        assert_eq!(
            replay_refresh(&capture_path(case), case),
            Ok(json!([])),
            "{case}"
        );
        let report =
            replay_refresh_sdk(&capture_path(case), case, Some(("sdk_error", true))).unwrap();
        assert_eq!(report["route_refusals"][reason], 1, "{case}");
        assert_eq!(report["owner_calls"], 0, "{case}");
    }
}

fn stopped_fixture(case: &str, outcome: &str, error_code: Option<&str>) -> tempfile::TempDir {
    use std::fs;

    let captured = case.starts_with("Stopped");
    let base = capture_path(if captured { case } else { "StoppedRefused" });
    let topology: Value =
        serde_json::from_slice(&fs::read(base.join("topology.json")).unwrap()).unwrap();
    let members = array(&topology["members"]);
    let checkpoints = array(&topology["checkpoints"]);
    let checkpoint = |prefix| json!({"digests":[{"prefix":prefix},{"prefix":prefix}]});
    let seed = |slot: usize| {
        let row = &checkpoints[slot];
        let key = Vec::<u8>::deserialize(&row["key"]).unwrap();
        json!({
            "partition":row["seed"]["partition"], "key_bytes":key,
            "key_sha256":sha256_hex(&key),
            "storage_key_sha256":sha256_hex(row["storage"].as_str().unwrap().as_bytes()),
            "checkpoint":checkpoint(&row["seed"]),
        })
    };
    let mut timeline = vec![
        json!({"stage":"registration","data":HistoryProfile::V1.register(json!({
            "members":members,"writers":1,"forward_profile":"plan027-b33c"
        }))}),
        json!({"stage":"raft_trace_run","data":{"run":"plan027-6c"}}),
        json!({"stage":"clean_fixture","data":{"copy":seed(1),"ranking":seed(2),"writers":[seed(0),seed(3)]}}),
        json!({"stage":"writer_complete","data":{"writer_slot":1,"attempts":1}}),
    ];
    timeline.extend(checkpoints.iter().map(|row| {
        json!({"stage":"post_drain_verified","data":{
            "partition":row["terminal"]["partition"], "checkpoint":checkpoint(&row["terminal"])
        }})
    }));
    let directory = tempfile::tempdir().unwrap();
    let root = directory.path();
    fs::write(
        root.join("timeline.jsonl"),
        timeline
            .iter()
            .map(Value::to_string)
            .collect::<Vec<_>>()
            .join("\n"),
    )
    .unwrap();
    let value = b"m3-writer-1-1";
    let partition = &checkpoints[0]["seed"]["partition"];
    fs::write(root.join("writer-1.jsonl"), json!({
        "writer_slot":1,"seq":1,"partition":partition,"outcome":outcome,"connection_generation":75101,
        "correlation":1,"value_sha256":sha256_hex(value),"error_code":error_code,
        "retry_advice":error_code.map(|_| "Never"), "sdk_peer_rejected":outcome == "sdk_error",
        "sdk_response_decoded":outcome != "local_timeout",
    }).to_string()).unwrap();

    let source = capture_path(case);
    let node = |name: &str| hydracache::fnv1a64_bytes(name.as_bytes()).max(1);
    let source_to_fixture: BTreeMap<_, _> = if captured {
        BTreeMap::new()
    } else {
        let topology: Value =
            serde_json::from_slice(&fs::read(source.join("topology.json")).unwrap()).unwrap();
        array(&topology["members"])
            .iter()
            .zip(members)
            .map(|(from, to)| (node(from.as_str().unwrap()), node(to.as_str().unwrap())))
            .collect()
    };
    let processes = root.join("processes");
    for (slot, member) in members.iter().enumerate() {
        let name = member.as_str().unwrap();
        let member = processes.join(name);
        fs::create_dir_all(&member).unwrap();
        fs::write(
            member.join("node-identity.json"),
            json!({"node_id":name,"raft_node_id":node(name)}).to_string(),
        )
        .unwrap();
        let filename = format!("member-{slot}.log");
        let mut log = fs::read_to_string(base.join(&filename)).unwrap();
        if !captured {
            // These exchanges have no owner execution. Use the clean fixture's
            // roster and writer identity while retaining the captured decisions.
            log = log
                .lines()
                .filter(|line| {
                    line.starts_with("HYDRACACHE_M3_EPOCH ")
                        || line.starts_with("HYDRACACHE_M3_PUT_RAFT ")
                })
                .map(|line| format!("{line}\n"))
                .collect();
            for line in fs::read_to_string(source.join(&filename)).unwrap().lines() {
                if line.starts_with("HYDRACACHE_M3_REPLY ") {
                    log.push_str(&format!("{line}\n"));
                } else if line.starts_with("HYDRACACHE_M3_OWNER_CALL ") {
                    let (prefix, payload) = line.rsplit_once(" {").unwrap();
                    let mut row: Value = serde_json::from_str(&format!("{{{payload}")).unwrap();
                    if row.get("partition").is_some() {
                        row["partition"] = partition.clone();
                        row["value_sha256"] = json!(Sha256::digest(value).to_vec());
                    }
                    let remap = |role: &mut Value| {
                        if let Some(node) = role["node"].as_u64() {
                            role["node"] = json!(source_to_fixture[&node]);
                        }
                    };
                    for field in ["source", "target"] {
                        if let Some(role) = row.get_mut(field) {
                            remap(role);
                        }
                    }
                    if let Some(intent) = row.get_mut("intent") {
                        remap(&mut intent["source"]);
                        remap(&mut intent["target"]);
                    }
                    if let Some(backups) = row.get_mut("backups").and_then(Value::as_array_mut) {
                        // The clean fixture uses a single backup, the ingress.
                        backups.retain(|role| role["node"] == node("c"));
                        for role in backups {
                            remap(role);
                        }
                    }
                    log.push_str(&format!("{prefix} {row}\n"));
                }
            }
        }
        fs::write(processes.join(filename), log).unwrap();
    }
    directory
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6d_review1_full_history_terminal_matrix() {
    use super::super::replay_full_history;
    use std::fs;

    for (case, outcome, code, member, terminal, missing, repeated) in [
        (
            "RouteRefused",
            "sdk_error",
            Some("Unavailable"),
            1,
            "route_refused",
            "missing_forward_route_decision",
            "repeated_forward_route_decision",
        ),
        (
            "RefreshRefused",
            "sdk_error",
            Some("Unavailable"),
            2,
            "refresh_stopped",
            "missing_forward_refresh_decision",
            "repeated_forward_refresh",
        ),
        (
            "SecondNotStarted",
            "sdk_error",
            Some("Unavailable"),
            2,
            "ingress_reply",
            "missing_forward_ingress_reply",
            "repeated_forward_hop",
        ),
        (
            "DrainBeforeSecond",
            "sdk_error",
            Some("Unavailable"),
            2,
            "send_stopped",
            "missing_forward_receive",
            "repeated_forward_hop",
        ),
        (
            "FirstDeadline",
            "sdk_error",
            Some("DeadlineExceeded"),
            2,
            "send_stopped",
            "missing_forward_receive",
            "repeated_forward_hop",
        ),
        (
            "SecondDeadline",
            "sdk_error",
            Some("DeadlineExceeded"),
            2,
            "send_stopped",
            "missing_forward_receive",
            "repeated_forward_hop",
        ),
        (
            "SecondLost",
            "sdk_error",
            Some("Unavailable"),
            2,
            "send_stopped",
            "missing_forward_receive",
            "repeated_forward_hop",
        ),
        (
            "CancelRefresh",
            "local_timeout",
            None,
            2,
            "refresh_cancelled",
            "missing_forward_refresh_decision",
            "repeated_forward_refresh",
        ),
        (
            "CancelOwnerWait",
            "local_timeout",
            None,
            1,
            "owner_wait_cancelled",
            "missing_forward_route_decision",
            "repeated_forward_hop",
        ),
        (
            "DrainBeforeDispatch",
            "sdk_error",
            Some("Unavailable"),
            2,
            "refresh_dispatch_refused",
            "invalid_forward_send_sequence",
            "invalid_forward_refresh_dispatch_refusal",
        ),
        (
            "DeadlineBeforeFirstSend",
            "sdk_error",
            Some("DeadlineExceeded"),
            2,
            "send_refused",
            "missing_forward_hop",
            "repeated_forward_hop",
        ),
        (
            "DeadlineBeforeOwnerCall",
            "sdk_error",
            Some("DeadlineExceeded"),
            2,
            "send_refused",
            "missing_forward_hop",
            "repeated_forward_hop",
        ),
        (
            "NoOwnerTransport",
            "sdk_error",
            Some("Unavailable"),
            2,
            "send_refused",
            "missing_forward_hop",
            "repeated_forward_hop",
        ),
        (
            "StoppedStored",
            "applied",
            None,
            2,
            "ingress_reply",
            "missing_forward_ingress_reply",
            "repeated_forward_hop",
        ),
        (
            "StoppedRefused",
            "sdk_error",
            Some("Unavailable"),
            2,
            "ingress_reply",
            "missing_forward_ingress_reply",
            "repeated_forward_hop",
        ),
        (
            "StoppedLostStored",
            "sdk_error",
            Some("Unavailable"),
            2,
            "send_stopped",
            "missing_forward_ingress_reply",
            "repeated_forward_hop",
        ),
    ] {
        let fixture = stopped_fixture(case, outcome, code);
        let root = fixture.path();
        let replay = || replay_full_history(root, &[]).unwrap();
        let report = replay().unwrap_or_else(|error| panic!("{case}: {error}"));
        let origins: Vec<_> = array(&report["put_effect_origins"])
            .iter()
            .map(|row| &row["origin"])
            .collect();
        if matches!(case, "StoppedStored" | "StoppedLostStored") {
            assert_eq!(origins, [&json!({"own_proposal":[75101,1]})], "{case}");
        } else {
            assert!(origins.is_empty(), "{case}");
        }
        // Both client timers give the same result, with or without a late reply.
        let receipt = root.join("writer-1.jsonl");
        let original = fs::read_to_string(&receipt).unwrap();
        for (outcome, code) in [
            ("local_timeout", None),
            ("sdk_error", Some("DeadlineExceeded")),
        ] {
            for decoded in [false, true] {
                let mut row: Value = serde_json::from_str(&original).unwrap();
                row["outcome"] = json!(outcome);
                row["error_code"] = json!(code);
                row["retry_advice"] = json!(code.map(|_| "Never"));
                row["sdk_peer_rejected"] = json!(false);
                row["sdk_response_decoded"] = json!(decoded);
                fs::write(&receipt, row.to_string()).unwrap();
                let late =
                    replay().unwrap_or_else(|error| panic!("{case} {outcome} {decoded}: {error}"));
                assert_eq!(late["put_effect_origins"], report["put_effect_origins"]);
            }
        }
        fs::write(&receipt, original).unwrap();
        let path = root.join(format!("processes/member-{member}.log"));
        let log = fs::read_to_string(&path).unwrap();
        let marker = format!(r#""stage":"{terminal}""#);
        let row = log
            .split_inclusive('\n')
            .rfind(|row| row.contains(&marker))
            .unwrap();
        let offset = log.rfind(row).unwrap();
        for (replacement, expected) in [(String::new(), missing), (row.repeat(2), repeated)] {
            fs::write(
                &path,
                format!(
                    "{}{replacement}{}",
                    &log[..offset],
                    &log[offset + row.len()..]
                ),
            )
            .unwrap();
            let error = replay().expect_err(case);
            assert_eq!(
                error.get("detail").unwrap_or(&error["error"]),
                expected,
                "{case}: {error}"
            );
        }
    }
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6d_refresh_captures() {
    for (case, expected) in [
        ("Remote", json!([{"own_proposal":[75101,1]}])),
        ("Local", json!([{"own_proposal":[75101,1]}])),
        ("SameOwner", json!([{"own_proposal":[75101,1]}])),
        ("LostStored", json!([{"own_proposal":[75101,1]}])),
        ("DrainAfterTransfer", json!([{"own_proposal":[75101,1]}])),
        ("DrainBeforeSecond", json!([])),
        ("FirstDeadline", json!([])),
        ("SecondDeadline", json!([])),
        ("SecondLost", json!([])),
        ("LostRefusal", json!([])),
        ("CancelRefresh", json!([])),
        ("CancelOwnerWait", json!([])),
        ("DrainBeforeDispatch", json!([])),
    ] {
        assert_eq!(
            replay_refresh(&capture_path(case), case),
            Ok(expected),
            "{case}"
        );
    }
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6d_rejects_changed_refresh_logs() {
    let update = |line: &str, update: &dyn Fn(&mut Value)| {
        let Some(payload) = line.strip_prefix("HYDRACACHE_M3_OWNER_CALL ") else {
            return line.to_owned();
        };
        let (fingerprint, body) = payload.split_once(' ').unwrap();
        let mut row: Value = serde_json::from_str(body).unwrap();
        if row["stage"] != "sent" || row["intent"]["send_no"] != 2 {
            return line.to_owned();
        }
        update(&mut row);
        format!("HYDRACACHE_M3_OWNER_CALL {fingerprint} {row}")
    };
    let no_effect = Ok(json!([]));
    let case = "SecondDeadline";
    assert_eq!(replay_refresh(&capture_path(case), case), no_effect);
    for (field, value, reason) in [
        (
            "parent_fingerprint",
            json!("0".repeat(64)),
            "invalid_forward_retry_parent",
        ),
        ("expires_at_ms", json!(1), "forward_deadline_changed"),
    ] {
        let copy = changed_member_log(case, 2, |line| {
            update(line, &|row| row["intent"][field] = value.clone())
        });
        assert_eq!(
            replay_refresh(copy.path(), case).unwrap_err()["error"],
            reason
        );
    }
    let ingress = std::fs::read_to_string(capture_path(case).join("member-2.log")).unwrap();
    let sent = ingress
        .lines()
        .find(|line| line.contains(r#""send_no":2,"source""#))
        .unwrap();
    let (_, payload) = sent.split_once(' ').unwrap();
    let (fingerprint, body) = payload.split_once(' ').unwrap();
    let send: Value = serde_json::from_str(body).unwrap();
    let receive = json!({"stage":"received","partition":send["partition"],
        "epoch":send["epoch"],"value_sha256":send["value_sha256"]});
    let copy = changed_member_log(case, 1, |line| {
        if line.contains(r#""stage":"owner_reply""#) {
            format!("{line}\nHYDRACACHE_M3_OWNER_CALL {fingerprint} {receive}")
        } else {
            line.to_owned()
        }
    });
    assert_eq!(
        replay_refresh(copy.path(), case).unwrap_err()["error"],
        "receive_after_forward_send_stop"
    );

    let case = "LostRefusal";
    assert_eq!(replay_refresh(&capture_path(case), case), no_effect);
    let copy = changed_member_log(case, 2, |line| {
        if line.starts_with("HYDRACACHE_M3_REPLY ") {
            format!("{sent}\n{line}")
        } else {
            line.to_owned()
        }
    });
    assert_eq!(
        replay_refresh(copy.path(), case).unwrap_err()["error"],
        "forward_retry_without_not_started"
    );

    let case = "LostStored";
    assert_eq!(
        replay_refresh(&capture_path(case), case),
        Ok(json!([{"own_proposal":[75101,1]}]))
    );
    let copy = changed_member_log(case, 2, |line| {
        if line.contains(r#""stage":"send_stopped""#) {
            let fingerprint = line.split(' ').nth(1).unwrap();
            let reply = json!({"stage":"ingress_reply","generation":75101,"correlation":1,
                "kind":"stored","refusal":null,"reply_expired":false});
            format!("{line}\nHYDRACACHE_M3_OWNER_CALL {fingerprint} {reply}")
        } else {
            line.to_owned()
        }
    });
    assert_eq!(
        replay_refresh(copy.path(), case).unwrap_err()["error"],
        "conflicting_forward_ingress_result"
    );
    let copy = changed_member_log(case, 2, |line| {
        let Some(payload) = line.strip_prefix("HYDRACACHE_M3_REPLY 75101 1 ") else {
            return line.to_owned();
        };
        let mut reply: Value = serde_json::from_str(payload).unwrap();
        assert_eq!(reply["kind"], "none");
        reply["kind"] = json!("mutation");
        reply["applied"] = json!(true);
        reply["error"] = json!(0);
        format!("HYDRACACHE_M3_REPLY 75101 1 {reply}")
    });
    assert_eq!(
        replay_refresh(copy.path(), case).unwrap_err()["error"],
        "put_decision_reply_mismatch"
    );
    let case = "DrainBeforeDispatch";
    assert_eq!(replay_refresh(&capture_path(case), case), no_effect);
    let copy = changed_member_log(case, 2, |line| {
        if line.contains(r#""stage":"refresh_dispatch_refused""#) {
            line.replace(r#""reason":"owner_draining""#, r#""reason":"unavailable""#)
        } else {
            line.to_owned()
        }
    });
    assert_eq!(
        replay_refresh(copy.path(), case).unwrap_err()["error"],
        "invalid_forward_refresh_dispatch_refusal"
    );
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6d_rejects_proposal_after_effect() {
    let case = "Remote";
    assert_eq!(
        replay_refresh(&capture_path(case), case),
        Ok(json!([{"own_proposal":[75101,1]}]))
    );
    let rows = std::fs::read_to_string(capture_path(case).join("member-0.log")).unwrap();
    let proposal = rows
        .lines()
        .find(|line| {
            line.starts_with("HYDRACACHE_M3_PUT_RAFT ") && line.contains(r#""event":"proposal""#)
        })
        .unwrap();
    let payload: Value = serde_json::from_str(proposal.split_once(' ').unwrap().1).unwrap();
    let prefix = &payload["data"][1]["prefix"];
    let duplicate = changed_member_log(case, 0, |line| {
        if line == proposal {
            format!("{line}\n{line}")
        } else {
            line.to_owned()
        }
    });
    assert_eq!(
        replay_refresh(duplicate.path(), case).unwrap_err()["error"],
        "history_repeated_proposal"
    );
    let copy = changed_member_log(case, 0, |line| {
        if let Some(payload) = line.strip_prefix("HYDRACACHE_M3_PUT_RAFT ") {
            let record: Value = serde_json::from_str(payload).unwrap();
            if record["event"] == "effect" && record["data"]["after"] == *prefix {
                return format!("{line}\n{proposal}");
            }
        }
        line.to_owned()
    });
    assert_eq!(
        replay_refresh(copy.path(), case).unwrap_err()["error"],
        "history_proposal_after_effect"
    );
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6c_review4_rejects_impossible_completion_results() {
    // The roster is checked before the server can find a pending predecessor.
    let case = "M-failed-forwarded-DeadlineLate";
    let copy = changed_log(case, |line| {
        change_put_path(line, 2, |path| {
            let events = path["events"].as_array_mut().unwrap();
            let at = events.len() - 2;
            assert_eq!(events[at]["outcome"], "predecessor_failed");
            events[at]["outcome"] = json!("roster_refused");
        })
    });
    assert_eq!(
        replay_logs(copy.path(), case).unwrap_err()["error"],
        "unclaimed_effect_on_writer_partition"
    );
    // A failed proposal returns at once, so the call cannot be dropped there.
    for (proposal, late) in [
        ("runtime_unknown", true),
        ("refused", false),
        ("runtime_unknown", false),
    ] {
        let end = if late { "Late" } else { "Never" };
        let case = format!("M-durable-direct-CancelProposal{end}");
        let copy = changed_log(&case, |line| {
            change_put_path(line, 2, |path| {
                let value = &mut path["continuity"]["predecessor"]["proposal"];
                assert_eq!(*value, "admitted");
                *value = json!(proposal);
            })
        });
        assert_eq!(
            replay_logs(copy.path(), &case).unwrap_err()["error"],
            "unexplained_put_decision",
            "{case} {proposal}"
        );
    }
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6c_review3_rejects_cancellation_after_predecessor_finished() {
    let case = "CancelCoverage";
    let copy = changed_log(case, |line| {
        change_put_path(line, 2, |path| {
            let events = path["events"].as_array_mut().unwrap();
            let started = events[events.len() - 2].clone();
            let accepted = events[events.len() - 3].clone();
            assert_eq!(started["outcome"], "started");
            assert_eq!(accepted["outcome"], "accepted");
            let mut finished = started.clone();
            finished["outcome"] = json!("predecessor_finished");
            let mut accepted = accepted;
            accepted["remaining_us"] = started["remaining_us"].clone();
            let end = events.len() - 1;
            events.splice(end..end, [finished, accepted, started]);
        })
    });
    assert_eq!(
        replay_logs(copy.path(), case).unwrap_err()["error"],
        "unexplained_put_decision"
    );
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6c_review2_assigns_effects_across_failed_flush_chain() {
    assert_eq!(
        replay_logs(&capture_path("FlushChain"), "FlushChain"),
        Ok(json!([
            {"completed_by_successor":{"original":[75101,1],"successor":[75101,2]}},
            {"completed_by_successor":{"original":[75101,2],"successor":[75101,3]}},
            {"own_proposal":[75101,3]}
        ]))
    );
    let copy = changed_log("FlushChain", |line| {
        change_put_path(line, 3, |path| {
            path["continuity"]["predecessor"] = Value::Null
        })
    });
    assert_eq!(
        replay_logs(copy.path(), "FlushChain").unwrap_err()["error"],
        "unclaimed_effect_on_writer_partition"
    );
}

#[test]
#[ignore = "requires fresh socket-free server logs"]
fn plan027_6c_review2_rejects_compensating_effect() {
    let (mut original, original_partitions) = parsed_capture(&capture_path("Flush")).unwrap();
    assert!(replay_logs(&capture_path("Flush"), "Flush").is_ok());
    let (mut foreign, partitions) = parsed_capture(&capture_path("Foreign")).unwrap();
    let b = original.calls.remove(&(75101, 2)).unwrap();
    assert!(foreign.calls.insert((75101, 2), b).is_some());
    let request = captured_request(b"second");
    let scenarios = [
        (1, captured_request(b"first"), "sdk_error", "Unavailable"),
        (2, request.clone(), "applied", "Unavailable"),
        (3, request, "applied", "Unavailable"),
    ];
    let bounds = capture_bounds(&foreign, &scenarios).unwrap();
    let [b, c] = bounds.as_slice() else {
        panic!("both successful calls have full bounds")
    };
    assert_ne!(b.prefix.digest, c.prefix.digest);
    assert!(c.prefix.epoch > b.prefix.epoch);
    assert_eq!(b.prefix.version, c.prefix.version);
    assert_eq!(b.prefix.partition, c.prefix.partition);
    assert!(original_partitions
        .iter()
        .any(|partition| partition.terminal == Some(b.prefix)));
    assert!(partitions
        .iter()
        .any(|partition| partition.terminal == Some(c.prefix)));
    let value = |id| {
        foreign.calls[&(75101, id)].put_path[0]
            .record
            .continuity
            .as_ref()
            .unwrap()["installations"]
            .as_array()
            .unwrap()
            .last()
            .unwrap()["image"]["value_sha256"]
            .clone()
    };
    assert_eq!(value(2), json!(<[u8; 32]>::from(Sha256::digest(b"second"))));
    assert_eq!(value(2), value(3));
    let seeds: Vec<_> = partitions.iter().map(|partition| partition.seed).collect();
    assert_eq!(
        super::super::cluster_redelivery_errors(
            &foreign.calls,
            &foreign.epochs,
            &foreign.effects,
            &seeds,
        ),
        Vec::<Value>::new()
    );
    let error = capture_history(&foreign, &partitions, &bounds).unwrap_err();
    assert_eq!(error["error"], "history_success_without_effect");
    assert_eq!(error["prefix"], json!(b.prefix));
    assert_eq!(error["line"], b.line);

    // The full Raft check rejects B's missing certificate before attribution.
    // Retain every parsed call, while checking the Raft history with C's bounds.
    let report = capture_history(&foreign, &partitions, &bounds[1..]).unwrap();
    let (mut calls, effects) = capture_effects(&foreign, &report, &scenarios).unwrap();
    assert_eq!(calls[1].submitted, [b.prefix]);
    assert_eq!(effects.last().unwrap().0, c.prefix);
    assert_eq!(
        assign_effects(&calls, &effects).map(drop),
        Err("history_success_without_effect")
    );
    calls[1].applied = false;
    assert!(matches!(
        assign_effects(&calls, &effects).unwrap().last(),
        Some(&EffectOrigin::OwnProposal((75101, 3)))
    ));
}
