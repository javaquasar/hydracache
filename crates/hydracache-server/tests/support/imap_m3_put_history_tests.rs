use super::super::history::{self, HistoryProfile, PartitionHistory, PutBounds};
use super::super::{
    decision_bounds, read_owner_records, validate_server, HistoryInput, ReadRecords, WriterAttempt,
};
use super::*;
use hydracache_client_hc2::od7_pair::RequestStages;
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
        backup: "c",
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
    let original = capture_path(case);
    let copy = tempfile::tempdir().unwrap();
    for member in [0, 2] {
        let name = format!("member-{member}.log");
        std::fs::copy(original.join(&name), copy.path().join(name)).unwrap();
    }
    let name = "member-1.log";
    let text = std::fs::read_to_string(original.join(name)).unwrap();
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
        let checked = validate_server(
            attempt,
            &RequestStages::default(),
            invocation,
            Some(&captured_nodes()),
            1,
        )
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
                if route == "forwarded" && outcome == "local_timeout" {
                    // 027.6d adds the record that explains a missing owner reply.
                    // Until then this history must stay incomplete, not accepted.
                    if result.as_ref().err().map(|error| &error["error"])
                        != Some(&json!("missing_forward_owner_reply"))
                    {
                        failures.push(format!("{case}: {result:?}"));
                    }
                    continue;
                }
                if result != Ok(json!(origins[..effects])) {
                    failures.push(format!("{case}: {result:?}"));
                }
                // No effect of A may pass without the record of its completion.
                let copy = changed_log(&case, |line| {
                    change_put_path(line, 2, |path| {
                        assert!(path["continuity"]["predecessor"].is_object());
                        path["continuity"]["predecessor"] = Value::Null;
                    })
                });
                let altered = replay_logs(copy.path(), &case);
                eprintln!("{case} without completion: {altered:?}");
                if effects > 0 && altered.is_ok() {
                    failures.push(format!("{case}: accepted without completion"));
                }
            }
        }
    }
    assert!(failures.is_empty(), "{failures:#?}");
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
