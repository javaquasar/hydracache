
// Bound to one reservation. This entry cannot consume a deployment registration.
fn load_issue(output: &Path, name: &str, cfg: &Config) -> Value {
    let path = output.parent().unwrap().join("issue.json");
    let raw = std::fs::read(path).unwrap();
    let digest = crate::sha256_hex(&raw);
    assert_eq!(std::env::var("HC_C4_ISSUE_SHA256").unwrap(), digest);
    let issue: Value = serde_json::from_slice(&raw).unwrap();
    let row = &issue["row"];
    assert_eq!(row["attempt_id"], name);
    assert_eq!(row["policy"], json!(cfg.quickack_variant));
    assert_eq!(row["payload_bytes"], json!(cfg.payload_bytes));
    assert_eq!(row["order"], json!(cfg.order));
    assert_eq!(row["warmup_operations"], cfg.warmup_operations);
    assert_eq!(row["operations_per_block"], cfg.operations_per_block);
    assert!(matches!(cfg.quickack_variant, Some(Variant::B | Variant::E)));
    assert_eq!(issue["key"].as_str().unwrap().len(), 64);
    assert_eq!(issue["local_only"], true);
    assert_eq!(issue["stand_authorized"], false);
    assert_eq!(issue["qualification"], false);
    assert_eq!(issue["runtime"], "s2-loopback");
    assert_eq!(issue["configuration"]["map_sha256"], MAP_SHA);
    assert_eq!(issue["configuration"]["generator"], "c4");
    assert_eq!(issue["configuration"]["sensors"], "off");
    assert_eq!(issue["configuration"]["inflight_limit"], 4);
    assert_eq!(issue["configuration"]["order_source"], "original");
    assert_eq!(issue["configuration"]["timer_rate"], Value::Null);
    assert!(matches!(issue["stop_at"].as_str(), Some("never" | "warmup" | "measurement")));
    let native = std::fs::read(output.parent().unwrap().join("native.json")).unwrap();
    assert_eq!(issue["native_sha256"], crate::sha256_hex(&native));
    let native: Value = serde_json::from_slice(&native).unwrap();
    assert_eq!(native["position"], name);
    assert_eq!(native["policy"], row["policy"]);
    assert_eq!(native["map_sha256"], MAP_SHA);
    assert_eq!(native["contracts"].as_array().unwrap().len(), cfg.order.len()*2);
    assert_eq!(native["stand_authorized"], false);
    write_json(&output.join("issue-consumed.json"), &json!({
        "issue_sha256":digest,"key":issue["key"],"profile":"P","position":name,
        "runtime":"s2-loopback","stand_authorized":false,
    })).unwrap();
    native
}

fn gate(output: &Path, block: usize, phase: &str) {
    let root = output.parent().unwrap();
    let stop = root.parent().unwrap().join("stop");
    let raw = std::fs::read(root.parent().unwrap().join("issue.json")).unwrap();
    assert_eq!(std::env::var("HC_C4_ISSUE_SHA256").unwrap(), crate::sha256_hex(&raw));
    let issue: Value = serde_json::from_slice(&raw).unwrap();
    let proceed = issue["stop_at"] != phase
        && matches!(std::fs::symlink_metadata(&stop), Err(e) if e.kind()==std::io::ErrorKind::NotFound);
    write_json(&output.join(format!("gate-{phase}.json")), &json!({
        "key":issue["key"],"block":block,"phase":phase,"proceed":proceed
    })).unwrap();
    assert!(proceed, "C4 stopped before {phase}");
}

fn coherent_pages(v: &Value) -> bool {
    v["observation"]["pages"].as_array().is_some_and(|pages| {
        pages.len() == 3 && pages.iter().all(|page| page["conflicts"].as_u64() == Some(0))
    })
}

#[test]
fn c4_177a_rejects_retried_pages() {
    let mut snapshot = json!({"passed": true, "observation":{"pages":[
        {"conflicts":0},{"conflicts":0},{"conflicts":0}]}});
    assert!(coherent_pages(&snapshot));
    for i in 0..3 {
        snapshot["observation"]["pages"][i]["conflicts"] = json!(1);
        assert!(!coherent_pages(&snapshot));
        snapshot["observation"]["pages"][i]["conflicts"] = json!(0);
    }
    snapshot["observation"]["pages"][2] = Value::Null;
    assert!(!coherent_pages(&snapshot));
}
