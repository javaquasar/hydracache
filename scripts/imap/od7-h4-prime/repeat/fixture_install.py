"""Install the §161 sensors and fixed start order in an isolated H4′ source copy."""

import argparse
import hashlib
import json
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
DEV = ROOT / "target/od7-pipeline-075/section-161/fixture-dev"
SUPPORT = "crates/hydracache-server/tests/support"
AX42 = f"{SUPPORT}/imap_od7_ax42.rs"
SDK = "crates/hydracache-client-hc2/src/od7_pair.rs"
PROCESS = "crates/hydracache-server/tests/hc2_daemon_process.rs"
TEMPLATE = f"{SUPPORT}/imap_od7_repeat_sensors.rs"
RECEIPT = "h4-prime-repeat-fixture-overlay.json"
ENVIRONMENT = "HC_OD7_REPEAT_OBSERVATION"
PROFILE_ENVIRONMENT = "HYDRACACHE_OD7_H4_PRIME_OBSERVER_DIR"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Overlay:
    def __init__(self, source):
        self.source = source
        self.inputs = {}
        self.outputs = {}

    def edit(self, name, old, new):
        if name not in self.outputs:
            path = self.source / name
            if path.resolve(strict=True) != path:
                raise ValueError(f"redirected fixture input: {name}")
            data = path.read_bytes()
            self.inputs[name] = sha(data)
            self.outputs[name] = data.decode("utf-8").replace("\r\n", "\n")
        data = self.outputs[name]
        if data.count(old) != 1:
            raise ValueError(f"expected exactly one §161 anchor in {name}: {old[:120]!r}")
        self.outputs[name] = data.replace(old, new)


def fixture(overlay, profile):
    if profile == "instrumented":
        overlay.edit("crates/hydracache-client-hc2/src/od7_h5/mod.rs", '''        assert!(
            cfg!(target_os = "linux"),
            "H5 requires Linux monotonic/namespace evidence"
        );''', '''        const {
            assert!(
                cfg!(target_os = "linux"),
                "H5 requires Linux monotonic/namespace evidence"
            );
        }''')

    def edit(old, new):
        overlay.edit(AX42, old, new)

    edit("mod setup;\n", """mod setup;
#[path = "imap_od7_repeat_sensors.rs"]
mod repeat_sensors;
use repeat_sensors::Sensors;
""")
    edit("const FULL_COUNT: usize = 12_288;", """const FULL_COUNT: usize = 12_288;
const REPEAT_C1_COUNT: usize = 16_384;""")
    edit("    quickack_variant: Option<Variant>,\n    kind: Kind,",
         "    quickack_variant: Option<Variant>,\n    observation_sensors: Option<Sensors>,\n    kind: Kind,")
    edit("impl Config {\n    fn cpu_evidence", """impl Config {
    fn sensors_for(&self, arm: Arm, measured: bool) -> Sensors {
        self.observation_sensors.unwrap_or(Sensors::Both).for_window(arm.observe_stages(measured))
    }

    fn cpu_evidence""")
    edit('                    dispatch: json!({"kind":self.kind',
         '                    dispatch: {\n                        let mut dispatch = json!({"kind":self.kind')
    edit('"sdk_request_stages_observed":arm.observe_stages(phase == "measurement"),',
         '"sdk_request_stages_observed":self.sensors_for(arm, phase == "measurement").sdk(),')
    edit('                        "namespace_isolated":self.network.isolated()}),',
         '''                        "namespace_isolated":self.network.isolated()});
                        if let Some(sensors) = self.observation_sensors {
                            dispatch["observation_sensors"] = json!(sensors.name());
                            dispatch["server_request_events_observed"] =
                                json!(self.sensors_for(arm, phase == "measurement").server());
                        }
                        dispatch
                    },''')
    edit("        let short = self.stage == Stage::Calibration;", """        if let Some(sensors) = self.observation_sensors {
            if !self.cpu_evidence()
                || self.kind != Kind::OwnerGet
                || self.arm_a.generator != self.arm_b.generator
                || !matches!(self.arm_a.generator, Generator::C1 | Generator::Linux)
                || self.arm_a.marked
                || self.arm_b.marked != (sensors != Sensors::Off)
                || !matches!(self.stage, Stage::Calibration | Stage::Observation | Stage::Aa | Stage::PolicyComparison)
            {
                return Err("unregistered repeat observation mask or workload".into());
            }
        }
        let short = self.stage == Stage::Calibration;""")
    edit("            (SHORT_COUNT, schedule::PARTITIONS)\n        } else {\n            (FULL_COUNT, SHORT_COUNT)",
         """            (SHORT_COUNT, schedule::PARTITIONS)
        } else if self.observation_sensors.is_some() && self.arm_a.generator == Generator::C1 {
            (REPEAT_C1_COUNT, SHORT_COUNT)
        } else {
            (FULL_COUNT, SHORT_COUNT)""")
    edit("        quickack_variant: Some(Variant::A),\n        kind: Kind::OwnerGet,",
         "        quickack_variant: Some(Variant::A),\n        observation_sensors: None,\n        kind: Kind::OwnerGet,")
    edit("fn registers_external_full_and_calibration_arms_for_all_policies() {",
         """fn repeat_registration_binds_sensors_and_preserves_both_c1_orders() {
    let temp = tempfile::tempdir().unwrap();
    let registration = temp.path().join("config.json");
    for (stage, order, count, warmup) in [
        ("observation", "ABBABAAB", 16_384, 1024),
        ("observation", "BAABABBA", 16_384, 1024),
        ("calibration", "ABBA", 1024, 271),
        ("aa", "ABBABAAB", 16_384, 1024),
    ] {
        let masks: &[&str] = if stage == "aa" { &["off"] } else { &["sdk", "server", "both"] };
        for &mask in masks {
            let mut cfg = json!({
                "schema_version":2,"quickack_variant":Variant::E,"kind":"owner_get","stage":stage,
                "arm_a":{"generator":"c1","marked":false},
                "arm_b":{"generator":"c1","marked":mask != "off"},
                "observation_sensors":mask,
                "order":order,"operations_per_block":count,"warmup_operations":warmup,
                "evidence_dir":temp.path().join("evidence"), "private_root":temp.path().join("private"),
                "network":{"kind":"private_netns","namespace_inode":2,"host_namespace_inode":1,
                    "netem_hook":temp.path().join("netem")},
                "control":{"stop_file":temp.path().join("stop"),
                    "placement_request":temp.path().join("before-request"),
                    "placement_ready":temp.path().join("before-ready"),
                    "placement_post_request":temp.path().join("after-request"),
                    "placement_post_ready":temp.path().join("after-ready")}
            });
            let blocks = |cfg: &Value| {
                fs::write(&registration, serde_json::to_vec(cfg).unwrap()).unwrap();
                fixed_registration(&registration, Variant::E)
            };
            let registered = blocks(&cfg).unwrap();
            assert_eq!(registered.len(), 2 * order.len());
            for (index, label) in order.chars().enumerate() {
                for (offset, expected_count) in [(0, warmup), (1, count)] {
                    let block = &registered[2 * index + offset];
                    let marked = label == 'B' && offset == 1;
                    assert_eq!(block.count, expected_count);
                    assert_eq!(block.dispatch["observation_sensors"], mask);
                    assert_eq!(block.dispatch["sdk_request_stages_observed"],
                               marked && matches!(mask, "sdk" | "both"));
                    assert_eq!(block.dispatch["server_request_events_observed"],
                               marked && matches!(mask, "server" | "both"));
                }
            }
            cfg["operations_per_block"] = json!(count - 1);
            assert!(blocks(&cfg).is_err());
            cfg["operations_per_block"] = json!(count);
            cfg["arm_b"]["marked"] = json!(mask == "off");
            assert!(blocks(&cfg).is_err());
        }
    }
}

#[test]
fn registers_external_full_and_calibration_arms_for_all_policies() {""")
    edit("struct Measure<'a> {\n    index: usize,\n    arm: Arm,", """struct Measure<'a> {
    index: usize,
    arm: Arm,
    sensors: Sensors,""")
    edit("            index,\n            arm,\n            count,", "            index,\n            arm,\n            sensors,\n            count,")
    edit("        let marked = arm.observe_stages(measured);", "        let marked = sensors.sdk();")
    edit("        let marks = marked.then(|| od7_pair::Guard::start(clock.start.into_std(), count));",
         """        let marks = marked.then(|| od7_pair::Guard::start(clock.start.into_std(), count));
        let identities = (sensors == Sensors::Server)
            .then(|| od7_pair::Guard::start_identities(count));""")
    if profile == "plain":
        edit("                    if marked {\n                        od7_pair::within(",
             "                    if marked || sensors == Sensors::Server {\n                        od7_pair::within(")
    edit("        let captures = marks.map(od7_pair::Guard::finish);",
         """        let captures = marks.map(od7_pair::Guard::finish);
        let identities = identities.map(od7_pair::Guard::finish).and_then(|capture|
            repeat_sensors::identities(&capture, phase.attempts.iter().map(|row| row.endpoint_slot)));""")
    edit("        let passed = complete && routes_good && observations_good && cpu_issue.is_none();\n        Ok((\n            json!({",
         """        let identities_good = sensors != Sensors::Server || identities.is_some();
        let passed = complete && routes_good && observations_good && identities_good && cpu_issue.is_none();
        let mut result = json!({""")
    edit('                "resources":{"before":before,"window_end":end_window,"after":after}\n            }),\n            passed,\n            diagnostic_issue,\n        ))',
         '''                "resources":{"before":before,"window_end":end_window,"after":after}
        });
        if sensors == Sensors::Server {
            result["request_identities"] = json!(identities);
        }
        Ok((result, passed, diagnostic_issue))''')
    edit('    let Some(transport) = phase["transport"]["rows"].as_array() else {',
         '''    let identities = phase.get("request_identities");
    let rows = match identities {
        Some(identities) if phase["transport"].is_null() => &identities["rows"],
        None => &phase["transport"]["rows"],
        Some(_) => return false,
    };
    let Some(transport) = rows.as_array() else {''')
    edit('    let run = json!({\n        "schema_version":1,"kind":cfg.kind',
         '    let mut run = json!({\n        "schema_version":1,"kind":cfg.kind')
    edit('    let run = if let Some(stamp) = stamp.as_ref() {',
         '''    if let Some(sensors) = cfg.observation_sensors {
        run["observation_sensors"] = json!(sensors.name());
    }
    let run = if let Some(stamp) = stamp.as_ref() {''')
    edit("                match runner.phase(Measure {index,arm,count:cfg.warmup_operations,get:get(),",
         "                match runner.phase(Measure {index,arm,sensors:Sensors::Off,count:cfg.warmup_operations,get:get(),")
    edit("            let (measurement, phase_passed, server_marks) = if warmup_passed",
         """            let sensors = cfg.sensors_for(arm, true);
            let capture_server = sensors.server();
            let (measurement, phase_passed, server_marks) = if warmup_passed""")
    edit("                if arm.marked {\n                    if let Err(error) = server_trace",
         "                if capture_server {\n                    if let Err(error) = server_trace")
    edit("                    match runner.phase(Measure {index,arm,count:cfg.operations_per_block,get:get(),",
         "                    match runner.phase(Measure {index,arm,sensors,count:cfg.operations_per_block,get:get(),")
    edit("                let marks = if arm.marked {", "                let marks = if capture_server {")
    edit("            let server_off = if arm.marked {", "            let server_off = if capture_server {")
    edit('    cfg.validate().expect("H4 AX42 preflight");', f'''    cfg.validate().expect("H4 AX42 preflight");
    let expected_sensors = cfg.observation_sensors.expect("registered §161 observation mask");
    assert_eq!(
        std::env::var("{ENVIRONMENT}").as_deref(),
        Ok(expected_sensors.name()),
        "executed and registered §161 observation masks differ"
    );''')
    if profile == "instrumented":
        edit("    if let Some(observer) = std::env::var_os(\"" + PROFILE_ENVIRONMENT + "\") {",
             f'''    assert_eq!(expected_sensors, Sensors::Both, "the instrumented repeat supports both sensors");
    assert!(std::env::var_os("{PROFILE_ENVIRONMENT}").is_some(), "missing instrumented output");
    if let Some(observer) = std::env::var_os("{PROFILE_ENVIRONMENT}") {{''')
    else:
        edit('    space(&cfg.private_root, 64 * MIB).expect("persistent space reserve");',
             f'''    assert!(std::env::var_os("{PROFILE_ENVIRONMENT}").is_none(), "plain repeat cannot collect wire observations");
    space(&cfg.private_root, 64 * MIB).expect("persistent space reserve");''')


def client_identity(overlay):
    def edit(old, new):
        overlay.edit(SDK, old, new)

    edit("static ACTIVE: AtomicBool = AtomicBool::new(false);",
         """static ACTIVE: AtomicBool = AtomicBool::new(false);
static IDENTITIES: AtomicBool = AtomicBool::new(false);""")
    edit("    pub fn start(start: Instant, count: usize) -> Self {\n        let mut slot",
         """    pub fn start(start: Instant, count: usize) -> Self {
        Self::start_capture(start, count, false)
    }

    pub fn start_identities(count: usize) -> Self {
        Self::start_capture(Instant::now(), count, true)
    }

    fn start_capture(start: Instant, count: usize, identities: bool) -> Self {
        let mut slot""")
    edit("            by_request: HashMap::with_capacity(count),",
         "            by_request: HashMap::with_capacity(if identities { 0 } else { count }),")
    edit("        ACTIVE.store(true, Ordering::Release);",
         """        if identities {
            IDENTITIES.store(true, Ordering::Release);
        } else {
            ACTIVE.store(true, Ordering::Release);
        }""")
    edit("        let block = BLOCK.lock().unwrap().take().expect(\"active trace block\");",
         """        IDENTITIES.store(false, Ordering::Release);
        let block = BLOCK.lock().unwrap().take().expect("active trace block");""")
    edit("            BLOCK.lock().unwrap().take();",
         """            IDENTITIES.store(false, Ordering::Release);
            BLOCK.lock().unwrap().take();""")
    edit("    if !ACTIVE.load(Ordering::Acquire) {\n        return;\n    }",
         """    if !ACTIVE.load(Ordering::Acquire) {
        if stage == "invoke_submit" && IDENTITIES.load(Ordering::Acquire) {
            record_identity(generation, correlation);
        }
        return;
    }""")
    edit("#[cfg(test)]\nmod tests {", """fn record_identity(generation: u64, correlation: u64) {
    let Ok(slot) = SLOT.try_with(|slot| *slot) else { return };
    let mut block = BLOCK.lock().unwrap();
    let Some(block) = block.as_mut() else { return };
    if let Some(row) = block.rows.get_mut(slot).filter(|row| row.correlation == 0) {
        row.generation = generation;
        row.correlation = correlation;
    } else {
        block.repeated_stages += 1;
    }
}

#[cfg(test)]
mod tests {""")


def start_order(overlay):
    old = "        let daemons = (0..3).map(|index| spec.spawn(index)).collect();"
    overlay.edit(PROCESS, old, """        let daemons = if label == "od7-h4-ax42"
            && has_fixed_owners
            && std::env::var_os("HC_OD7_REPEAT_OBSERVATION").is_some()
        {
            repeat_start_daemons(|slot| spec.spawn(slot))
        } else {
            (0..3).map(|index| spec.spawn(index)).collect()
        };""")
    overlay.edit(PROCESS, "impl MemberCluster {\n", """fn repeat_start_daemons<T>(mut spawn: impl FnMut(usize) -> T) -> Vec<T> {
    // Spawn in bootstrap order and keep the result indexed by physical slot.
    let slot2 = spawn(2);
    let slot0 = spawn(0);
    let slot1 = spawn(1);
    vec![slot0, slot1, slot2]
}

#[test]
fn repeat_leader_first_spawn_preserves_physical_slots() {
    let mut called = Vec::new();
    let daemons = repeat_start_daemons(|slot| {
        called.push(slot);
        slot
    });
    assert_eq!(called, [2, 0, 1]);
    assert_eq!(daemons, [0, 1, 2]);
}

impl MemberCluster {
""")


def prepare(source, profile, apply=False):
    if not source.is_dir() or (source / ".git").exists() or (source / RECEIPT).exists():
        raise ValueError("a fresh disposable source tree is required")
    if apply and (source.parent != DEV or source.name in ("input-plain", "input-instrument")):
        raise ValueError(f"apply requires a disposable copy directly beneath {DEV}")
    template = source / TEMPLATE
    if template.exists() or template.is_symlink() or template.parent.resolve(strict=True) != template.parent:
        raise ValueError("repeat fixture template has an existing or redirected destination")
    fixture_text = (source / AX42).read_text(encoding="utf-8")
    observer_present = PROFILE_ENVIRONMENT in fixture_text
    if observer_present != (profile == "instrumented"):
        raise ValueError("source fixture does not match the requested plain/instrumented profile")
    overlay = Overlay(source)
    fixture(overlay, profile)
    client_identity(overlay)
    start_order(overlay)
    overlay.outputs[TEMPLATE] = (HERE / "fixture_sensors.rs").read_text(encoding="utf-8")
    outputs = {name: content.encode("utf-8") for name, content in overlay.outputs.items()}
    manifest = {"schema_version": 1, "profile": profile, "inputs": overlay.inputs,
                "sha256": {name: sha(data) for name, data in outputs.items()}}
    if apply:
        for name, data in outputs.items():
            path = source / name
            with path.open("xb" if name == TEMPLATE else "wb") as file:
                file.write(data)
        with (source / RECEIPT).open("x", encoding="utf-8", newline="\n") as file:
            json.dump(manifest, file, indent=2, sort_keys=True)
            file.write("\n")
    return manifest


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--source", type=Path, required=True)
    cli.add_argument("--profile", choices=["plain", "instrumented"], required=True)
    cli.add_argument("--apply", action="store_true")
    args = cli.parse_args()
    print(json.dumps(prepare(args.source.resolve(strict=True), args.profile, args.apply), indent=2, sort_keys=True))
