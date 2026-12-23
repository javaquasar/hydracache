// Admission for the eight full C4 positions. The shared plan exporter stays local-only.
const C4_FULL_REGISTRY: &str = r#"@C4_FULL_REGISTRY@"#;

fn c4_full_hex(value: &str, count: usize) -> bool {
    value.len() == count
        && value.bytes().all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

fn c4_full_digest(value: &Value) -> &str {
    let value = value.as_str().expect("required SHA-256 string");
    assert!(c4_full_hex(value, 64), "expected lower-case SHA-256");
    value
}

fn c4_full_read(path: &Path) -> Vec<u8> {
    assert!(
        std::fs::symlink_metadata(path).unwrap().is_file(),
        "expected regular file: {}",
        path.display()
    );
    std::fs::read(path).unwrap()
}

fn c4_full_sort(value: &mut Value) {
    match value {
        Value::Object(object) => {
            let sorted: std::collections::BTreeMap<_, _> =
                std::mem::take(object).into_iter().collect();
            for (key, mut child) in sorted {
                c4_full_sort(&mut child);
                object.insert(key, child);
            }
        }
        Value::Array(children) => children.iter_mut().for_each(c4_full_sort),
        _ => {}
    }
}

fn c4_full_canonical(mut value: Value) -> Vec<u8> {
    c4_full_sort(&mut value);
    let mut raw = serde_json::to_vec_pretty(&value).unwrap();
    raw.push(b'\n');
    raw
}

fn load_issue(output: &Path, name: &str, cfg: &Config) -> Value {
    let registry: Value = serde_json::from_str(C4_FULL_REGISTRY).unwrap();
    let entries = registry.as_array().unwrap();
    let approved = entries
        .iter()
        .find(|entry| entry["row"]["attempt_id"] == name)
        .expect("C4 full entry accepts only eight comparison positions");
    assert_eq!(cfg.stage, Stage::PolicyComparison);
    assert!(matches!(cfg.order.as_str(), "ABBABAAB" | "BAABABBA"));
    assert_eq!(approved["row"]["order"], json!(cfg.order));
    assert_eq!(cfg.warmup_operations, 1024);
    assert_eq!(cfg.operations_per_block, 12288);
    assert_eq!(approved["row"]["policy"], json!(cfg.quickack_variant));
    assert_eq!(approved["row"]["payload_bytes"], json!(cfg.payload_bytes));

    let work = output.parent().unwrap();
    let raw = c4_full_read(&work.join("issue.json"));
    let digest = crate::sha256_hex(&raw);
    assert_eq!(std::env::var("HC_C4_ISSUE_SHA256").unwrap(), digest);
    let issue: Value = serde_json::from_slice(&raw).unwrap();
    assert_eq!(raw, c4_full_canonical(issue.clone()), "non-canonical C4 issue");
    assert_eq!(issue.as_object().unwrap().len(), 14, "unexpected C4 issue fields");
    let key = c4_full_digest(&issue["key"]);
    let mut unsigned = issue.clone();
    unsigned.as_object_mut().unwrap().remove("key").unwrap();
    assert_eq!(key, crate::sha256_hex(&c4_full_canonical(unsigned)));
    assert_eq!(issue["attempt_id"], name);
    assert_eq!(issue["row"], approved["row"]);
    assert_eq!(issue["configuration"], approved["configuration"]);
    assert_eq!(issue["profile"], "P");
    assert_eq!(issue["local_only"], false);
    assert_eq!(issue["stand_authorized"], true);
    assert_eq!(issue["qualification"], false);
    assert_eq!(issue["runtime"], "s2-c4-full");
    assert_eq!(issue["network_evidence"], "private_lo_tc");
    let campaign = issue["campaign"].as_str().unwrap();
    assert!(campaign
        .strip_prefix("c4-full-")
        .is_some_and(|suffix| c4_full_hex(suffix, 24)));

    let inputs = issue["inputs"].as_object().unwrap();
    assert_eq!(inputs.len(), 8, "unexpected C4 input fields");
    for field in [
        "protocol", "controller", "native_controller", "placing", "overlay", "references",
    ] {
        c4_full_digest(&inputs[field]);
    }
    let binaries = inputs["binaries"].as_object().unwrap();
    assert_eq!(binaries.len(), 2);
    c4_full_digest(&binaries["hydracache-server"]);
    let harness = binaries
        .keys()
        .find(|filename| {
            filename
                .strip_prefix("hc2_daemon_process-")
                .is_some_and(|suffix| c4_full_hex(suffix, 16))
        })
        .expect("missing pinned C4 harness");
    c4_full_digest(&binaries[harness]);

    let authorization_raw = c4_full_read(&work.join("authorization.json"));
    let authorization_sha = crate::sha256_hex(&authorization_raw);
    assert_eq!(std::env::var("HC_C4_AUTHORIZATION_SHA256").unwrap(), authorization_sha);
    assert_eq!(c4_full_digest(&inputs["authorization"]), authorization_sha);
    let authorization: Value = serde_json::from_slice(&authorization_raw).unwrap();
    let order: Vec<&Value> = entries.iter().map(|entry| &entry["row"]["attempt_id"]).collect();
    assert_eq!(authorization["campaign"], campaign);
    assert_eq!(authorization["scope"], "full-comparison");
    assert_eq!(authorization["order"], json!(order));
    assert_eq!(authorization["full"], true);
    assert_eq!(authorization["qualification"], false);
    let calibrations = authorization["calibrations"].as_array().expect("required calibration confirmations");
    assert_eq!(calibrations.len(), 4, "expected four calibration confirmations");
    let distinct: std::collections::BTreeSet<_> = calibrations.iter().map(c4_full_digest).collect();
    assert_eq!(distinct.len(), 4, "duplicate calibration confirmations");
    match (authorization["lane"].as_str(), issue["stop_at"].as_str()) {
        (Some("local" | "stand"), Some("never")) => {
            assert!(std::env::var_os("HC_C4_LOCAL_NEGATIVE").is_none());
        }
        (Some("local"), Some(phase @ ("warmup" | "measurement"))) => {
            assert_eq!(std::env::var("HC_C4_LOCAL_NEGATIVE").as_deref(), Ok(phase));
        }
        _ => panic!("C4 stop gate is outside the authorized lane"),
    }

    let native_raw = c4_full_read(&work.join("native.json"));
    assert_eq!(c4_full_digest(&issue["native_sha256"]), crate::sha256_hex(&native_raw));
    let native: Value = serde_json::from_slice(&native_raw).unwrap();
    assert_eq!(native["position"], name);
    assert_eq!(native["policy"], approved["row"]["policy"]);
    assert_eq!(native["payload_bytes"], approved["row"]["payload_bytes"]);
    assert_eq!(native["map_sha256"], MAP_SHA);
    assert_eq!(native["contracts"].as_array().unwrap().len(), cfg.order.len() * 2);
    assert_eq!(native["qualification"], false);
    assert_eq!(native["local_plan_only"], true);
    assert_eq!(native["stand_authorized"], false);
    write_json(&output.join("issue-consumed.json"), &json!({
        "issue_sha256":digest,"key":key,"profile":"P","position":name,
        "runtime":"s2-c4-full","stand_authorized":true,
    })).unwrap();
    native
}
