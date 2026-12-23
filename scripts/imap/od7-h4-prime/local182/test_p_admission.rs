use super::*;
use std::ffi::OsString;

pub(super) fn admit(
    config: &Config, local: bool, environment: impl IntoIterator<Item = (OsString, OsString)>,
) -> Result<(), String> {
    let generator = config.arm_a.generator;
    let valid_variant = match generator {
        Generator::Linux => matches!(config.quickack_variant, Some(Variant::B | Variant::E)),
        Generator::C1 => matches!(config.quickack_variant, Some(Variant::B | Variant::D | Variant::E)),
        Generator::Tokio => false,
    };
    if local || !config.network.isolated() || config.schema_version != 2
        || config.kind != Kind::OwnerGet || generator != config.arm_b.generator
        || !valid_variant || config.arm_a.marked || !config.arm_b.marked
        || config.observation_sensors != Some(Sensors::Both)
        || !matches!(config.stage, Stage::Calibration | Stage::Observation)
        || (config.stage == Stage::Calibration && config.order != "ABBA") {
        return Err("unregistered P shape".into());
    }
    let mut buffer = false;
    let mut both = false;
    for (key, value) in environment {
        let key = key.to_string_lossy();
        match key.as_ref() {
            "HYDRACACHE_OD7_LOCAL_TRACE_BUFFER" if value == "1" && !buffer => buffer = true,
            "HC_OD7_REPEAT_OBSERVATION" if value == "both" && !both => both = true,
            key if key.starts_with("HC_OD7_LOCAL_STARTUP")
                || key.starts_with("HYDRACACHE_OD7_LOCAL_TRACE")
                || key.starts_with("HC_OD7_S2_")
                || key == "HC_OD7_REPEAT_OBSERVATION" => return Err("unexpected P override".into()),
            _ => {}
        }
    }
    if !buffer || !both {
        return Err("P requires the prepared recorder and both sensor sets".into());
    }
    config.validate_plan(config.quickack_variant.unwrap())
}

pub(super) fn check_stop(stop: Option<&Path>) -> Result<(), String> {
    let path = stop.ok_or("missing stop marker")?;
    match fs::symlink_metadata(path) {
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Ok(_) => Err("fixture stopped before issue".into()),
        Err(error) => Err(format!("cannot verify stop marker: {error}")),
    }
}

pub(super) fn valid_row(kind: &str, f: &[&str]) -> bool {
    let integer = |v: &str| v.parse::<u64>().is_ok();
    let wide = |v: &str| v.parse::<u128>().is_ok();
    let flag = |v: &str| matches!(v, "true" | "false");
    let context = |v: &str| v.len() == 32 && v.bytes().all(|c| c.is_ascii_hexdigit());
    let msg = |v: &str| matches!(v, "MsgReadIndex" | "MsgReadIndexResp" | "MsgHeartbeat" | "MsgHeartbeatResponse");
    match (kind, f) {
        ("begin", [f, nums @ ..]) => flag(f) && nums.len() == 5 && nums.iter().all(|n| integer(n)),
        ("owner_read", [f, nums @ ..]) => flag(f) && nums.len() == 6 && nums.iter().all(|n| integer(n)),
        ("applied" | "read_state" | "apply_lock" | "hc2_reply_enqueued" | "hc2_reply_grpc_poll", [a, b]) =>
            integer(a) && integer(b),
        ("hc2_dispatch" | "hc2_dispatch_done" | "h2_dispatch_cancelled", [a, b, ""]) => integer(a) && integer(b),
        ("hc2_read_quorum", [a, b, n]) => integer(a) && integer(b) && integer(n),
        ("h2_get_read_index_context", [a, b, c]) => integer(a) && integer(b) && context(c),
        ("index_done" | "index_unavailable" | "index_timeout", [n]) => integer(n),
        ("cancel", [""]) => true,
        ("send_started", [m, a, b, ""]) => msg(m) && integer(a) && integer(b),
        ("send_cancelled", [m, a, b, t]) => msg(m) && integer(a) && integer(b) && wide(t),
        ("send_finished", [m, a, b, f, t]) => msg(m) && integer(a) && integer(b) && flag(f) && wide(t),
        ("step", [m, a, b, f, nums @ ..]) =>
            msg(m) && integer(a) && integer(b) && flag(f) && nums.len() == 5 && nums.iter().all(|n| integer(n)),
        ("stream_error", [code, detail]) =>
            matches!(*code, "Ok" | "Cancelled" | "Unknown" | "InvalidArgument" | "DeadlineExceeded"
                | "NotFound" | "AlreadyExists" | "PermissionDenied" | "ResourceExhausted"
                | "FailedPrecondition" | "Aborted" | "OutOfRange" | "Unimplemented" | "Internal"
                | "Unavailable" | "DataLoss" | "Unauthenticated")
                && detail.len() >= 2 && detail.starts_with('"') && detail.ends_with('"'),
        _ => false,
    }
}

pub(super) fn close_cpu(before: &[Value], after: &[Value]) -> bool {
    before.len() == 4 && after.len() == 4 && before.iter().zip(after).all(|(a, b)| {
        let ordered = a["read_end_mono_ns"].as_u64().zip(b["read_begin_mono_ns"].as_u64())
            .is_some_and(|(x, y)| x <= y);
        let x = &a["usage"]["Ok"];
        let y = &b["usage"]["Ok"];
        ordered && a["process"] == b["process"] && x["start_ticks"].as_u64().is_some()
            && x["start_ticks"] == y["start_ticks"]
            && ["user_ticks", "system_ticks"].iter().all(|key| x[*key].as_u64().zip(y[*key].as_u64())
                .is_some_and(|(old, new)| old <= new))
    })
}

#[cfg(test)]
fn cfg() -> Value {
    json!({"schema_version":2, "quickack_variant":"E", "observation_sensors":"both",
        "kind":"owner_get","stage":"calibration","arm_a":{"generator":"linux","marked":false},
        "arm_b":{"generator":"linux","marked":true},"order":"ABBA",
        "operations_per_block":1024,"warmup_operations":271,"evidence_dir":"/e","private_root":"/p",
        "network":{"kind":"private_netns","namespace_inode":2,"host_namespace_inode":1,"netem_hook":"/hook"},
        "control":{"pacer_cpu":4,"stop_file":"/stop","placement_request":"/place1","placement_ready":"/place2",
        "placement_post_request":"/place3","placement_post_ready":"/place4"}})
}

#[test]
fn local182_p_admission() {
    fn check(value: Value, local: bool, overrides: &[(&str, &str)]) -> bool {
        let config: Config = serde_json::from_value(value).unwrap();
        admit(&config, local, overrides.iter().map(|(key, value)| ((*key).into(), (*value).into()))).is_ok()
    }
    let exact = [("HYDRACACHE_OD7_LOCAL_TRACE_BUFFER", "1"), ("HC_OD7_REPEAT_OBSERVATION", "both")];
    let mut value = cfg();
    assert!(check(value.clone(), false, &exact));
    assert!(!check(value.clone(), true, &exact));
    assert!(!check(value.clone(), false, &exact[..1]));
    for (key, bad) in [("schema_version", json!(1)), ("arm_b", json!({"generator":"linux","marked":false})),
                       ("quickack_variant", json!("D")), ("observation_sensors", json!("off")),
                       ("stage", json!("aa")), ("order", json!("BAAB")), ("order", json!("ABBABAAB"))] {
        let mut bad_case = value.clone();
        bad_case[key] = bad;
        assert!(!check(bad_case, false, &exact), "{key}");
    }
    value["quickack_variant"] = json!("D");
    value["stage"] = json!("observation");
    value["order"] = json!("BAABABBA");
    value["arm_a"]["generator"] = json!("c1");
    value["arm_b"]["generator"] = json!("c1");
    value["operations_per_block"] = json!(16384);
    value["warmup_operations"] = json!(1024);
    assert!(check(value.clone(), false, &exact));
    for invalid in [("HC_OD7_S2_LOCAL","startup-only"), ("HYDRACACHE_OD7_LOCAL_TRACE_UNUSED","1")] {
        assert!(!check(value.clone(), false, &[exact[0], exact[1], invalid]));
    }
    let cfg: Config = serde_json::from_value(value).unwrap();
    let blocks = cfg.fixed_blocks();
    for block in blocks.chunks_exact(2) {
        assert!(!block[0].dispatch["server_request_events_observed"].as_bool().unwrap());
        assert_eq!(block[1].dispatch["server_request_events_observed"].as_bool(), Some(block[1].dispatch["label"] == "B"));
    }
    assert!(valid_row("hc2_dispatch", &["5","11",""]));
    assert!(!valid_row("hc2_dispatch", &["5","11"]));
    assert!(!valid_row("unknown", &["5","11",""]));
    let before = vec![json!({"process":{"pid":7},"usage":{"Ok":{"start_ticks":1,"user_ticks":2,"system_ticks":3}},
                             "read_begin_mono_ns":100,"read_end_mono_ns":200}); 4];
    let mut after = before.clone();
    for row in &mut after {
        row["read_begin_mono_ns"] = json!(200);
        row["usage"]["Ok"]["user_ticks"] = json!(3);
    }
    assert!(close_cpu(&before, &after));
    after[0]["usage"]["Ok"]["start_ticks"] = json!(2);
    assert!(!close_cpu(&before, &after));
}

#[test]
fn local182_p_stop_before_issue() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("stop");
    assert!(check_stop(Some(&path)).is_ok());
    fs::write(&path, "stop").unwrap();
    assert!(check_stop(Some(&path)).is_err());
    let absent = dir.path().join("target");
    let broken = dir.path().join("broken");
    std::os::unix::fs::symlink(absent, &broken).unwrap();
    assert!(check_stop(Some(&broken)).is_err());
    assert!(check_stop(None).is_err());
}

#[test]
fn local182_p_server_join() {
    let phase = json!({
        "phase":{"attempts":[{"id":0,"owner_slot":0,"endpoint_slot":0},{"id":1,"owner_slot":0,"endpoint_slot":0}]},
        "transport":{"rows":[{"id":0,"generation":75001,"correlation":1},{"id":1,"generation":75001,"correlation":2}]}
    });
    let event = |name: &str, stamp: u64, context: &str, fields: Value| json!({"slot":0,"context":context,"event":name,"fields":fields,"server_mono_ns":stamp});
    let mut rows = Vec::new();
    for index in 1..=2 {
        let c = format!("{index:032x}");
        let corr = index.to_string();
        rows.extend([
            event("hc2_dispatch",1,"0",json!(["75001",corr,""])),
            event("h2_get_read_index_context",2,"0",json!(["75001",corr,c])),
            event("hc2_read_quorum",3,"0",json!(["75001",corr,"3"])),
            event("hc2_dispatch_done",4,"0",json!(["75001",corr,""])),
            event("hc2_reply_grpc_poll",5,"0",json!(["75001",corr])),
            event("index_done",2,&c,json!(["2"])),
            event("owner_read",3,&c,json!(["true"])),
        ]);
    }
    assert!(correlate_server(&phase, &json!({"rows":rows})));
    for index in [2,3,4] {
        let mut missing = rows.clone();
        missing.remove(index);
        assert!(!correlate_server(&phase, &json!({"rows":missing})));
    }
    let mut duplicate = rows.clone();
    duplicate.push(rows[0].clone());
    assert!(!correlate_server(&phase, &json!({"rows":duplicate})));
    let mut reused = rows.clone();
    reused[8]["fields"][2] = reused[1]["fields"][2].clone();
    assert!(!correlate_server(&phase, &json!({"rows":reused})));
}
