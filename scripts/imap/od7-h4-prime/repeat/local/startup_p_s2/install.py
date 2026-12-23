"""Install the local §175a P/S2 comparison in a verified, disposable source copy."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path, PurePosixPath


HERE = Path(__file__).resolve().parent
LOCAL = HERE.parent
ROOT = HERE.parents[5]
DEFAULT_LOCK = ROOT / "target/od7-pipeline-075/section-175/source-plain-175/source-lock.json"
LOCK_SHA = "5da65bd14e488de1cf65823206f5fcd54798dd61affa56260ad48239c47a6b9e"
ARCHIVE_SHA = "711eb9dbd4ae011c8f45ef764e24a0d4cf7811283e73227cfbe9db05439d6712"
STAMP = "od7-local-startup-p-s2.json"
DEPENDENCIES = {
    "startup/install.py": "08e46fbbc7d09b50cb1477cdf82155102369636367d4d4fb803cc4fa1987a9ee",
    "startup/server.rs": "b8c1b278e364e3e1df8fdf300b76282bbd4b5c718d48fe41aaaef77a5697ecc3",
    "startup/harness.rs": "961a29f09bda850665b99ed7f78948e5f63ff1d1f1c8a1bbedd859c81b78cb53",
    "startup_v2/install.py": "fcfa15c26d62d250d199ed21ef39caa97b11a0c190a8e6f9893b371df86331d8",
    "owner_controls.py": "e1835485067a387110dd73c9dedad619780638aef85c891684eb527366a85601",
    "install_local.py": "acc91410193c87f354a094d4fafc778b72407a8b86d8accff38a06b772221f72",
}


def sha(content):
    return hashlib.sha256(content).hexdigest()


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, LOCAL / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def once(text, old, updated):
    if text.count(old) != 1:
        raise ValueError(f"unrecognized P/S2 overlay anchor {old[:105]!r}")
    return text.replace(old, updated)


def grid(text):
    text = once(text, 'let startup_origin_before = od7_local_startup::clock_witness();',
                '''let startup_origin_before = od7_local_startup::clock_witness();
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        let startup_gate_placement = if od7_local_startup::barrier_enabled() {
            "before_timer"
        } else {
            "none"
        };''')
    text = once(text, 'GRID_DRIVE_INTERVAL, "before_timer");',
                'GRID_DRIVE_INTERVAL, startup_gate_placement);')
    return once(text, '''                let _ = send_raft_messages_with_diagnostics(
                    &message_sink,
                    raft.campaign()?,''',
                '''                let campaign = raft.campaign();
                #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
                {
                    od7_local_startup::event("campaign_return",
                        serde_json::json!({"succeeded":campaign.is_ok()}));
                    od7_local_startup::state(&raft, "campaign_return");
                }
                let _ = send_raft_messages_with_diagnostics(
                    &message_sink,
                    campaign?,''')


def server(text):
    text = once(text, "    rows: Mutex<Writer>,", "    rows: Option<Mutex<Writer>>,")
    text = once(text, '''        let file = OpenOptions::new().write(true).create_new(true)
            .open(directory.join(format!("member-{slot}.jsonl"))).unwrap();''',
                '''        let record = match std::env::var("HC_OD7_LOCAL_STARTUP_RECORD").as_deref() {
            Ok("1") | Err(&std::env::VarError::NotPresent) => true,
            Ok("0") => false,
            _ => panic!("invalid local startup recording switch"),
        };
        let rows = record.then(|| {
            let file = OpenOptions::new().write(true).create_new(true)
                .open(directory.join(format!("member-{slot}.jsonl"))).unwrap();
            Mutex::new(Writer { file, next: 0, tick_index: 0, last_state: None })
        });''')
    text = once(text, "            rows: Mutex::new(Writer { file, next: 0, tick_index: 0, last_state: None }),",
                "            rows,")
    text = once(text, '''    init().filter(|trace| !trace.closed.load(Ordering::Acquire))
}

pub(super) fn enabled() -> bool {
    active().is_some()
}''',
                '''    init().filter(|trace| trace.rows.is_some() && !trace.closed.load(Ordering::Acquire))
}

pub(super) fn barrier_enabled() -> bool {
    init().is_some_and(|trace| trace.barrier)
}

pub(super) fn enabled() -> bool {
    barrier_enabled() || active().is_some()
}''')
    text = text.replace("trace.rows.lock().unwrap()", "trace.rows.as_ref().unwrap().lock().unwrap()")
    text = once(text, '''pub(super) async fn before_bind() {
    if let Some(trace) = active() {''',
                '''pub(super) async fn before_bind() {
    if let Some(trace) = init() {''')
    text = once(text, '''pub(super) fn serving() {
    if let Some(trace) = active() {
        event("serve_polled_pending", Value::Null);''',
                '''pub(super) fn serving() {
    event("serve_polled_pending", Value::Null);
    if let Some(trace) = init().filter(|trace| trace.barrier) {''')
    text = once(text, 'let Some(trace) = active().filter(|trace| trace.barrier)',
                'let Some(trace) = init().filter(|trace| trace.barrier)')
    text = once(text, '            event("barrier_timeout", json!({"point":point}));',
                '''            event("barrier_timeout", json!({"point":point}));
            if point == "campaign" || trace.slot != 2 {
                close();
            }''')
    return once(text, '''    if let Some(trace) = active().filter(|trace| trace.directory.join("stop").is_file()) {''',
                '''    if active().is_some_and(|trace| trace.directory.join("stop").is_file()) {
        close();
    }
}

pub(super) fn close() {
    if let Some(trace) = active() {''')


def daemons(text):
    text = once(text, '.env("HC_OD7_LOCAL_STARTUP_CHILD_SLOT", index.to_string())',
                '''.env("HC_OD7_LOCAL_STARTUP_CHILD_SLOT", index.to_string())
                .env("HC_OD7_LOCAL_STARTUP_RECORD", if startup.record { "1" } else { "0" })''')
    return once(text, '                    drop(guard);',
                '''                    od7_local_startup_harness::stop_missing_member(startup, absent).await;
                    drop(guard);''')


def fixture(text):
    initial = '            match admission.check("initial", &fixture.cluster, &[]).await {'
    text = once(text, initial, initial.replace("match", "let initial = match", 1))
    text = once(text, '''                        crate::od7_local_startup_harness::retain_refused_ticks(
                            "initial",''', '''                        tokio::time::sleep(Duration::from_millis(500)).await;
                        let _ = admission.check("stable-after-initial-refusal", &fixture.cluster, &[]).await;
                        crate::od7_local_startup_harness::retain_refused_ticks(
                            "initial",''')
    text = once(text, "if placement.leader.term != 1 {",
                "if initial.leader.term != 1 || placement.leader.term != 1 {")
    text = once(text, '''                crate::od7_local_startup_harness::finish(pids, placement.leader.term).await?;''',
                '''                if crate::od7_local_startup_harness::recording() {
                    crate::od7_local_startup_harness::finish(pids, placement.leader.term).await?;
                }''')
    text = once(text, '"preload_operations":0,"election_term":1',
                '''"preload_operations":0,"election_term":1,
                    "record":crate::od7_local_startup_harness::recording(),
                    "barrier":crate::od7_local_startup_harness::barrier()''')
    return once(text, '''    if crate::od7_local_startup_harness::enabled() {
        assert_eq!(cfg.kind, Kind::OwnerGet);''',
                '''    assert!(
        crate::od7_local_startup_harness::enabled() && crate::od7_local_startup_harness::only(),
        "this overlay only permits startup without workload",
    );
    if crate::od7_local_startup_harness::enabled() {
        assert_eq!(cfg.kind, Kind::OwnerGet);''')


def harness(text):
    text = once(text, "    pub(crate) delays: [u64; 3],",
                "    pub(crate) delays: [u64; 3],\n    pub(crate) record: bool,")
    text = once(text, "pub(crate) fn configure() -> Startup {", '''pub(crate) fn recording() -> bool {
    match std::env::var("HC_OD7_LOCAL_STARTUP_RECORD") {
        Err(std::env::VarError::NotPresent) => true,
        _ => bool_env("HC_OD7_LOCAL_STARTUP_RECORD"),
    }
}

pub(crate) fn barrier() -> bool {
    bool_env("HC_OD7_LOCAL_STARTUP_BARRIER")
}

pub(crate) fn configure() -> Startup {''')
    text = once(text, "        directory, delays,", "        directory, delays, record: recording(),")
    text = once(text, '"barrier":bool_env("HC_OD7_LOCAL_STARTUP_BARRIER"),', '"barrier":barrier(),"record":startup.record,')
    text = once(text, '''    let mut file = OpenOptions::new().create(true).append(true)
        .open(info.directory.join("spawn.jsonl")).unwrap();''',
                '''    if !info.record {
        return;
    }
    let mut file = OpenOptions::new().create(true).append(true)
        .open(info.directory.join("spawn.jsonl")).unwrap();''')
    text = once(text, '''pub(crate) async fn wait_for_full_tick_prefix(pids: [u32;3]) -> Result<(), String> {
    let directory''',
                '''pub(crate) async fn wait_for_full_tick_prefix(pids: [u32;3]) -> Result<(), String> {
    if !recording() {
        return Ok(());
    }
    let directory''')
    text = once(text, '''pub(crate) async fn retain_refused_ticks(boundary: &str, pids: [u32; 3]) {
    if let Some(directory)''',
                '''pub(crate) async fn retain_refused_ticks(boundary: &str, pids: [u32; 3]) {
    if !recording() {
        return;
    }
    if let Some(directory)''')
    return once(text, "const TARGET_TICK_RETURNS: usize = 16;", '''pub(crate) async fn stop_missing_member(info: &Startup, absent: usize) {
    let closed = std::array::from_fn::<_, 3, _>(|slot| info.directory.join(format!("closed-{slot}")).is_file());
    let observed = json!({"boundary":"missing_member","missing_slot":absent,
        "closed":closed,"placement_admitted":false,"preload_operations":0,
        "warmup_gets":0,"planned_gets":0});
    let file = File::create_new(info.directory.join("missing-member.json")).unwrap();
    serde_json::to_writer(file, &observed).unwrap();
}

const TARGET_TICK_RETURNS: usize = 16;''')


def install(source, source_lock=DEFAULT_LOCK):
    source = source.resolve(strict=True)
    if (source.name != "src" or (source / ".git").exists() or (source / STAMP).exists()
            or (source.is_relative_to(ROOT) and not source.is_relative_to(ROOT / "target"))):
        raise ValueError("use a fresh isolated source copy named src")
    raw_lock = source_lock.read_bytes()
    if sha(raw_lock) != LOCK_SHA:
        raise ValueError("wrong §175 source lock")
    lock = json.loads(raw_lock)
    if lock["archive_sha256"] != ARCHIVE_SHA or len(lock["files"]) != 1038:
        raise ValueError("wrong §175 source identity")
    actual = {p.relative_to(source).as_posix() for p in source.rglob("*") if not p.is_dir()}
    if actual != lock["files"].keys():
        raise ValueError("the isolated source copy differs from the frozen file set")
    for name, metadata in lock["files"].items():
        target = source / PurePosixPath(name)
        if target.resolve(strict=True) != target or sha(target.read_bytes()) != metadata["sha256"]:
            raise ValueError(f"changed §175 source input: {name}")
    for path, digest in DEPENDENCIES.items():
        if sha((LOCAL / path).read_bytes()) != digest:
            raise ValueError(f"changed historical overlay dependency: {path}")
    first = load("od7_startup_162", "startup/install.py")
    second = load("od7_startup_v2_162", "startup_v2/install.py")
    first.install(source)
    second.install(source)
    transforms = {first.GRID: grid, first.DAEMONS: daemons,
                  first.FIXTURE: fixture, second.TRACE: server, second.HARNESS: harness}
    for name, transform in transforms.items():
        target = source / name
        target.write_bytes(transform(target.read_bytes().decode("utf8")).encode())
    load("od7_owner_controls_162", "owner_controls.py").install(source)
    load("od7_local_fixture_162", "install_local.py").apply(source)
    modified = {name: sha((source/name).read_bytes()) for name in sorted(
        set(transforms) | {first.STAMP, second.STAMP,
                           first.PREFIX + "tests/support/imap_od7_fixed_owners.rs"})}
    receipt = {"schema_version": 1, "qualification": False, "source_lock_sha256": LOCK_SHA,
               "source_archive_sha256": ARCHIVE_SHA, "dependencies": DEPENDENCIES,
               "installer_sha256": sha(Path(__file__).read_bytes()), "outputs": modified,
               "timer_period_ns": 50_000_000, "recorded_ticks_per_slot": 16,
               "no_workload": True, "policies": {"P": "none", "S2": "before_timer"}}
    with (source / STAMP).open("x", encoding="utf8") as file:
        json.dump(receipt, file, indent=2, sort_keys=True)
        file.write("\n")
    return receipt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--source-lock", type=Path, default=DEFAULT_LOCK)
    args = parser.parse_args()
    print(json.dumps(install(args.source, args.source_lock), sort_keys=True))
