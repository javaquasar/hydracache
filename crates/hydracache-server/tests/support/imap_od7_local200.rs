//! Separate local C1 calibration and eight-OFF diagnostic. Neither can authorize ON.
use super::*;
use std::sync::{atomic::AtomicBool, Arc};

const MS: u64 = 1_000_000;
pub(in super::super) const POSITION: &str = "cpu200";

pub(in super::super) const SERIES: &str = "cpu201";
pub(super) fn timed(binding: &Value) -> bool {
    binding["position"] == POSITION || binding["position"] == SERIES
}
fn validate(input: &Value, fixture: &str, server: &str, position: &str) -> io::Result<()> {
    let blocks = match position {
        POSITION => json!(["OFF"]),
        SERIES => {
            need(
                input["helper_cpu"] == json!([0, 1, 2, 3, 4, 5, 6, 7])
                    && input["deadline_s"] == 600
                    && input["clock"] == "CLOCK_MONOTONIC"
                    && input["variant"] == "E"
                    && input["connections_per_slot"] == 1,
                "series constraints",
            )?;
            json!(vec!["OFF"; 8])
        }
        _ => return Err(io::Error::other("unexpected registration")),
    };
    need(
        input["schema_version"] == 1
            && input["scope"] == position
            && input["position"] == position
            && input["blocks"] == blocks
            && input["release_eligible"] == false
            && input["placement"] == "C"
            && input["s2"] == true
            && input["leader"] == 2
            && input["term"] == 1
            && input["map_sha256"] == MAP
            && input["plan_sha256"] == PLAN
            && input["fixture_sha256"] == fixture
            && input["server_sha256"] == server
            && server == SERVER
            && input["value_bytes"] == 128
            && input["seed"] == 75007
            && input["lead_ms"] == 20
            && input["warmup_s"] == 2
            && input["window_s"] == 30
            && input["reserve_mib"] == 64
            && input["timeout_ms"] == 5000
            && input["limits"] == json!({"max_sweep_ns":16*MS,"max_extra_ns":40*MS})
            && input["thresholds_ms"]
                == json!({"init":1000,"prepared":20,"before":20,
                "after":20,"flush":10,"post_gap":16,"pre_gap":40,"sweep":16}),
        "unregistered C1 calibration",
    )
}

pub(in super::super) fn config(root: &Path, fixture: &str, server: &str, position: &str) -> Config {
    let series = position == SERIES;
    let path = root.join(format!("{position}-registration.json"));
    let bytes = fs::read(path).unwrap();
    assert_eq!(
        crate::sha256_hex(&bytes),
        std::env::var(if series { "OD7_201_PIN" } else { "OD7_200_PIN" }).unwrap()
    );
    let input: Value = serde_json::from_slice(&bytes).unwrap();
    validate(&input, fixture, server, position).unwrap();
    assert_eq!(
        input["boot_sha256"],
        hash("/proc/sys/kernel/random/boot_id")
    );
    let helper = PathBuf::from(input["helper"].as_str().unwrap());
    let source = if series {
        "local201/loaded201.py"
    } else {
        "local200/loaded200.py"
    };
    assert!(helper.is_absolute() && helper.ends_with(source));
    let base = helper.parent().unwrap().parent().unwrap();
    assert_eq!(input["helper_sha256"], hash(&helper));
    if series {
        let path = "local200/loaded200.py";
        assert_eq!(input["sources"][path], hash(base.join(path)));
    }
    for name in [
        source,
        "local199/idle199.py",
        "local198/observer198.py",
        "local197/snapshot197.py",
        "local197/edges197.py",
        "local197/anchors197.py",
    ] {
        assert_eq!(input["sources"][name], hash(base.join(name)));
    }
    Config {
        helper,
        limits: input["limits"].clone(),
        timeout: Duration::from_secs(5),
    }
}

pub(super) fn check_response(op: &str, elapsed: u64) -> io::Result<()> {
    let ms = match op {
        "init" => 1000,
        "prepared" | "before" | "after" => 20,
        "flush" => 10,
        _ => return Err(io::Error::other("unknown calibration event")),
    };
    need(
        elapsed <= ms * MS,
        "calibration response exceeded registered limit",
    )
}

pub(in super::super) fn check_block(index: usize, marked: bool, ready: bool) -> io::Result<()> {
    need(
        index == 1 && !marked && ready,
        "only one unmarked block with observer is authorized",
    )
}

fn check_gap(edge: u64, sample: u64, cap: u64) -> io::Result<()> {
    need(
        edge.checked_sub(sample).is_some_and(|gap| gap <= cap * MS),
        "calibration edge outside limit",
    )
}

impl Observer {
    pub(in super::super) fn prepared201(&mut self, i: usize) -> io::Result<()> {
        need(
            self.binding["position"] == SERIES
                && (1..=8).contains(&i)
                && self.index.len() == 2 * i - 1
                && self.index.contains_key("init.json")
                && self.events.is_empty()
                && (i == 1
                    || self
                        .index
                        .contains_key(&format!("{:03}/controller.json", i - 1))),
            "series order",
        )?;
        let result = self.rpc(json!({"op":"prepared","index":i}));
        fs::create_dir_all(self.root.join(format!("{i:03}")))?;
        self.record(&format!("{i:03}/prepared-controller.json"), result)
    }
    pub(in super::super) fn seal201(&self) -> io::Result<(String, u32)> {
        need(
            self.binding["position"] == SERIES
                && self.index.len() == 17
                && self.events.is_empty()
                && self.index.contains_key("init.json")
                && (1..=8).all(|i| {
                    ["prepared-controller", "controller"]
                        .iter()
                        .all(|k| self.index.contains_key(&format!("{i:03}/{k}.json")))
                }),
            "incomplete CPU series",
        )?;
        Ok((
            persist(&self.root.join("series-index.json"), &json!(self.index))?,
            self.child.id(),
        ))
    }

    pub(in super::super) fn prepared200(&mut self) -> io::Result<()> {
        let result = need(
            self.index.len() == 1 && self.index.contains_key("init.json") && self.events.is_empty(),
            "missing preflight or repeated preparation",
        )
        .and_then(|_| self.rpc(json!({"op":"prepared","index":1})));
        self.record("prepared-controller.json", result)
    }

    pub(in super::super) fn check_start200(&self, bridge: u64, start: u64) -> io::Result<()> {
        let evt = &self.events[0];
        let body: Value = serde_json::from_str(evt["response"].as_str().unwrap())?;
        need(
            evt["ack_ns"].as_u64().unwrap() <= bridge && start >= bridge + 20 * MS,
            "pre-start fence",
        )?;
        check_gap(start, body["started_ns"].as_u64().unwrap(), 40)
    }

    pub(in super::super) fn check_end200(&self, drain: u64) -> io::Result<()> {
        let evt = &self.events[1];
        let body: Value = serde_json::from_str(evt["response"].as_str().unwrap())?;
        need(
            drain <= evt["sent_ns"].as_u64().unwrap(),
            "post-drain fence",
        )?;
        check_gap(body["finished_ns"].as_u64().unwrap(), drain, 16)
    }

    pub(in super::super) fn seal200(&self) -> io::Result<(String, u32)> {
        need(
            self.binding["position"] == POSITION
                && self.index.len() == 3
                && self.events.is_empty()
                && [
                    "init.json",
                    "prepared-controller.json",
                    "001/controller.json",
                ]
                .iter()
                .all(|k| self.index.contains_key(*k)),
            "incomplete single-block calibration",
        )?;
        Ok((
            persist(
                &self.root.join("calibration-index.json"),
                &json!(self.index),
            )?,
            self.child.id(),
        ))
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
#[ignore = "explicit one local C1 OFF calibration only"]
async fn local200_processes() {
    assert_eq!(std::env::var("OD7_200_MODE").as_deref(), Ok(POSITION));
    assert_eq!(std::env::var("OD7_LOCAL_SCOPE").as_deref(), Ok("role191"));
    assert_eq!(std::env::var("OD7_LOCAL_191_LEADER").as_deref(), Ok("2"));
    assert_eq!(std::env::var("OD7_LOCAL_190_TRACE").as_deref(), Ok("1"));
    for key in [
        "OD7_LOCAL_189_ROOT",
        "OD7_194_POSITION",
        "OD7_194_AA_FILE",
        "OD7_194_AA_SHA256",
        "OD7_198_CONFIG",
        "OD7_198_CONFIG_SHA256",
        "OD7_199_MODE",
        "OD7_201_MODE",
    ] {
        assert!(std::env::var_os(key).is_none());
    }
    let root = PathBuf::from(std::env::var_os("OD7_200_ROOT").unwrap());
    assert_eq!(root, Path::new("/var/tmp/od7-local-200/run-01"));
    for name in ["commands", "results", "i5-native"] {
        fs::create_dir(root.join(name)).unwrap();
    }
    super::super::run_fixture(&root, Arc::new(AtomicBool::new(false)), Some(POSITION)).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 3)]
#[ignore = "explicit eight local C1 OFF blocks only"]
async fn local201_processes() {
    assert_eq!(std::env::var("OD7_201_MODE").as_deref(), Ok(SERIES));
    assert_eq!(std::env::var("OD7_LOCAL_SCOPE").as_deref(), Ok("role191"));
    assert_eq!(std::env::var("OD7_LOCAL_191_LEADER").as_deref(), Ok("2"));
    assert_eq!(std::env::var("OD7_LOCAL_190_TRACE").as_deref(), Ok("1"));
    for key in [
        "OD7_LOCAL_189_ROOT",
        "OD7_194_POSITION",
        "OD7_194_AA_FILE",
        "OD7_194_AA_SHA256",
        "OD7_198_CONFIG",
        "OD7_198_CONFIG_SHA256",
        "OD7_199_MODE",
        "OD7_200_MODE",
    ] {
        assert!(std::env::var_os(key).is_none());
    }
    let root = PathBuf::from(std::env::var_os("OD7_201_ROOT").unwrap());
    assert_eq!(root, Path::new("/var/tmp/od7-local-201/run-01"));
    for name in ["commands", "results", "i5-native"] {
        fs::create_dir(root.join(name)).unwrap();
    }
    super::super::run_fixture(&root, Arc::new(AtomicBool::new(false)), Some(SERIES)).await;
}

#[test]
fn local200_limits_and_single_use() {
    check_block(1, false, true).unwrap();
    for (i, marked, active) in [
        (0, false, true),
        (2, false, true),
        (1, true, true),
        (1, false, false),
    ] {
        assert!(check_block(i, marked, active).is_err());
    }
    for (op, ms) in [
        ("init", 1000),
        ("prepared", 20),
        ("before", 20),
        ("after", 20),
        ("flush", 10),
    ] {
        check_response(op, ms * MS).unwrap();
        assert!(check_response(op, ms * MS + 1).is_err());
    }
    for lim in [16, 40] {
        check_gap(97 + lim * MS, 97, lim).unwrap();
        assert!(check_gap(98 + lim * MS, 97, lim).is_err());
        assert!(check_gap(96, 97, lim).is_err());
    }
}

#[test]
fn local200_registration_fail_closed() {
    let input = json!({"schema_version":1,"scope":"cpu200","position":"cpu200","blocks":["OFF"],
          "release_eligible":false,"placement":"C","s2":true,"leader":2,"term":1,
          "map_sha256":MAP,"plan_sha256":PLAN,"fixture_sha256":"this-fixture","server_sha256":SERVER,
          "value_bytes":128,"seed":75007,"lead_ms":20,"warmup_s":2,"window_s":30,"reserve_mib":64,
          "timeout_ms":5000,"limits":{"max_sweep_ns":16*MS,"max_extra_ns":40*MS},
          "thresholds_ms":{"init":1000,"prepared":20,"before":20,"after":20,"flush":10,
                           "post_gap":16,"pre_gap":40,"sweep":16}});
    validate(&input, "this-fixture", SERVER, POSITION).unwrap();
    for (k, v) in [
        ("position", json!("aa")),
        ("fixture_sha256", json!("other")),
        ("server_sha256", json!("other")),
        ("blocks", json!(["OFF", "OFF"])),
        ("blocks", json!(["ON"])),
        ("thresholds_ms", Value::Null),
        ("reserve_mib", json!(63)),
    ] {
        let mut bad = input.clone();
        bad[k] = v;
        assert!(validate(&bad, "this-fixture", SERVER, POSITION).is_err());
    }

    let mut series = input.clone();
    for (key,value) in json!({"position":SERIES,"scope":SERIES,"blocks":vec!["OFF";8],
        "helper_cpu":[0,1,2,3,4,5,6,7],"deadline_s":600,"clock":"CLOCK_MONOTONIC","variant":"E","connections_per_slot":1}).as_object().unwrap(){
        series[key]=value.clone();
    }
    assert!(validate(&series, "this-fixture", SERVER, POSITION).is_err());
    assert!(validate(&input, "this-fixture", SERVER, SERIES).is_err());
    validate(&series, "this-fixture", SERVER, SERIES).unwrap();
    for (k, v) in [
        ("blocks", json!(vec!["OFF"; 7])),
        ("blocks", json!(vec!["OFF"; 9])),
        ("blocks", json!(vec!["ON"; 8])),
        ("helper_cpu", json!([7])),
        ("deadline_s", json!(700)),
        ("variant", json!("B")),
    ] {
        let mut bad = series.clone();
        bad[k] = v;
        assert!(validate(&bad, "this-fixture", SERVER, SERIES).is_err());
    }
}
