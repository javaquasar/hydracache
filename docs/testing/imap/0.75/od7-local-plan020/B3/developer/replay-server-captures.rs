// Included only in the portable evidence runner.
#[test]
fn plan020_trace_replays_server_captures() {
    let evidence = Path::new("docs/testing/imap/0.75/od7-local-plan020/B3/developer");
    let fixture_nodes = [b"a", b"b", b"c"].map(|name| hydracache::fnv1a64_bytes(name).max(1));
    for file in ["server-traces.jsonl", "corrupted-traces.jsonl"] {
        let contents = std::fs::read_to_string(evidence.join(file)).unwrap();
        for line in contents.lines() {
            let mut sample: Value = serde_json::from_str(line).unwrap();
            let case = sample["case"].as_str().unwrap().to_owned();
            let expected_error = sample["expected_error"].as_str().map(str::to_owned);
            let remap = |number: &mut Value| {
                if let Some(node @ 1..=3) = number.as_u64() {
                    *number = json!(fixture_nodes[node as usize - 1]);
                }
            };
            let (writer_slot, correlation) = (1, 7);
            let generation = writer_generation(writer_slot);
            let mut server = OwnerRecords::new();
            let mut line_number = 1;
            for entry in sample["owner"].as_array_mut().unwrap() {
                for field in ["authority", "retired_authority"] {
                    if let Some(authority) = entry.get_mut(field).filter(|auth| auth.is_object()) {
                        remap(&mut authority["node"]);
                        remap(&mut authority["leader"]);
                    }
                }
                add_log_row(
                    &mut server,
                    writer_slot,
                    line_number,
                    &format!("{PREFIX}{generation} {correlation} {entry}"),
                )
                .unwrap();
                line_number += 1;
            }
            let path = &mut sample["put_path"];
            for attempt in path["confirmations"].as_array_mut().unwrap() {
                if attempt["decision"].is_object() {
                    remap(&mut attempt["decision"]["leader"]);
                }
            }
            let (outcome, error_code, retry_advice, peer_rejected, reply) = match
                path["events"].as_array().unwrap().last().unwrap()["outcome"].as_str().unwrap()
            {
                "success" => ("applied", None, None, false, json!({
                    "error":0, "retry":RetryDirective::Never as i32, "kind":"mutation",
                    "applied":true, "cancelled":false,
                })),
                "ambiguous" => ("sdk_error", Some("Unavailable"), Some("Never"), true, json!({
                    "error":StableErrorCode::StableErrorUnavailable as i32,
                    "retry":RetryDirective::Never as i32, "kind":"none",
                    "applied":null, "cancelled":false,
                })),
                "cancelled" => ("local_timeout", None, None, false, json!({
                    "error":null, "retry":null, "kind":"cancelled", "applied":null, "cancelled":true,
                })),
                value => panic!("unexpected fixture decision {value}"),
            };
            add_log_row(
                &mut server,
                writer_slot,
                line_number,
                &format!("{PUT_PATH_PREFIX}{generation} {correlation} {path}"),
            )
            .unwrap();
            add_log_row(
                &mut server,
                writer_slot,
                line_number + 1,
                &format!("{REPLY_PREFIX}{generation} {correlation} {reply}"),
            )
            .unwrap();
            let sdk = Capture {
                rows: vec![RequestStages {
                    generation,
                    correlation,
                    invoke_submit_ns: Some(5),
                    grpc_send_poll_ns: Some(6),
                    grpc_decoded_response_ns: (outcome != "local_timeout").then_some(8),
                    invoke_done_ns: (outcome == "applied").then_some(9),
                }],
                repeated_stages: 0,
            };
            let report = reconcile(
                sdk,
                [WriterAttempt {
                    writer_slot, partition: 167, seq: 1, outcome, error_code, retry_advice,
                    peer_rejected,
                }],
                server,
                Vec::new(),
                Some(fixture_nodes),
                CLEAN_BACKUPS,
            );
            assert_eq!(report["complete"], expected_error.is_none(), "{case}: {report}");
            if let Some(reason) = expected_error {
                assert_eq!(
                    report["errors"],
                    json!([{"error":reason, "writer_slot":1, "seq":1}]),
                    "{case}: {report}",
                );
            }
            println!("{case} complete={} errors={}", report["complete"], report["errors"]);
        }
    }
}
