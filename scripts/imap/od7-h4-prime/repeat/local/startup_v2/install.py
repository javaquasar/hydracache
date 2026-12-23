"""Apply the S2 startup timer experiment after the frozen §162 startup overlay."""
import argparse
import hashlib
import json
from pathlib import Path


PREFIX = "crates/hydracache-server/"
GRID = PREFIX + "src/grid_host.rs"
TRACE = PREFIX + "src/od7_local_startup.rs"
FIXTURE = PREFIX + "tests/support/imap_od7_ax42.rs"
HARNESS = PREFIX + "tests/support/od7_local_startup_harness.rs"
STAMP = "od7-local-startup-v2-overlay.json"
PREVIOUS_INSTALLER = "08e46fbbc7d09b50cb1477cdf82155102369636367d4d4fb803cc4fa1987a9ee"
PINS = {
    GRID: "8e942c92acbb7738c637d4ac32cd7dfb51a36f04217e6a55cf72f698a91161f9",
    TRACE: "b8c1b278e364e3e1df8fdf300b76282bbd4b5c718d48fe41aaaef77a5697ecc3",
}
CFG = '#[cfg(all(target_os = "linux", feature = "od7-read-trace"))]'


def once(text, old, updated):
    if text.count(old) != 1:
        raise ValueError(f"S2 expects exactly one frozen anchor: {old[:85]!r}")
    return text.replace(old, updated)


def drive(text, *, gate_after_first_poll=False):
    gate_placement = "after_first_poll" if gate_after_first_poll else "before_timer"
    first_poll = f"{CFG}\n        let mut startup_first_tick = true;"
    early_gate = f"""{CFG}
        if od7_local_startup::election_gate("tick").await.is_err() {{
            return;
        }}
        {first_poll}"""
    text = once(text, f"""        {CFG}
        let mut startup_first_tick = true;
        let mut interval = tokio::time::interval(GRID_DRIVE_INTERVAL);""",
         f"""        {first_poll if gate_after_first_poll else early_gate}
        {CFG}
        let startup_origin_before = od7_local_startup::clock_witness();
        let timer_origin = tokio::time::Instant::now();
        let mut interval = tokio::time::interval_at(timer_origin, GRID_DRIVE_INTERVAL);
        {CFG}
        od7_local_startup::timer_origin(startup_origin_before, GRID_DRIVE_INTERVAL, "{gate_placement}");""")
    late_gate = """
                            if od7_local_startup::election_gate("tick").await.is_err() {
                                break;
                            }""" if gate_after_first_poll else ""
    text = once(text, """                _ = interval.tick() => {
                    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
                    {
                        if startup_first_tick {
                            if od7_local_startup::election_gate("tick").await.is_err() {
                                break;
                            }
                            startup_first_tick = false;
                        }
                        od7_local_startup::state(&handles.raft, "before_tick");""",
         f"""                scheduled_tick = interval.tick() => {{
                    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
                    {{
                        if startup_first_tick {{
                            od7_local_startup::event("timer_first_poll", serde_json::Value::Null);{late_gate}
                            startup_first_tick = false;
                        }}
                        od7_local_startup::state(&handles.raft, "before_tick");""")
    text = once(text, """                        &handles,
                        &candidates,
                    ).await""", """                        &handles,
                        &candidates,
                        Some(scheduled_tick.duration_since(timer_origin).as_nanos() as u64),
                    ).await""")
    text = once(text, """    handles: &GridDriveHandles,
    candidates: &[ClusterCandidate],
) -> CacheResult<()> {
    handles.diagnostics.record_tick();""", """    handles: &GridDriveHandles,
    candidates: &[ClusterCandidate],
    _startup_due_offset_ns: Option<u64>,
) -> CacheResult<()> {
    handles.diagnostics.record_tick();""")
    text = once(text, f"""    {CFG}
    od7_local_startup::before_tick();
    let _ = send_raft_messages_with_diagnostics(
        &handles.message_sink,
        handles.raft.tick()?,""", f"""    {CFG}
    let startup_call = od7_local_startup::before_tick(_startup_due_offset_ns);
    let messages = handles.raft.tick();
    {CFG}
    od7_local_startup::after_tick(startup_call, messages.is_ok());
    let _ = send_raft_messages_with_diagnostics(
        &handles.message_sink,
        messages?,""")
    return once(text, "drive_grid_once(&handles, &[]).await", "drive_grid_once(&handles, &[], None).await")


def trace(text):
    text = once(text, "    next: u64,\n", "    next: u64,\n    tick_index: u32,\n")
    text = once(text, "Writer { file, next: 0, last_state: None }", "Writer { file, next: 0, tick_index: 0, last_state: None }")
    return once(text, """pub(super) fn before_tick() {
    if let Some(trace) = active() {
        if !trace.saw_first_tick.swap(true, Ordering::AcqRel) {
            event("first_tick", Value::Null);
        }
    }
}""", """pub(super) fn clock_witness() -> Option<u64> {
    active().map(|_| ns())
}

pub(super) fn timer_origin(before_ns: Option<u64>, period: Duration, gate_placement: &'static str) {
    if let Some(before_ns) = before_ns {
        event("timer_origin", json!({
            "before_ns":before_ns, "after_ns":ns(), "period_ns":period.as_nanos(),
            "gate_placement":gate_placement,
        }));
    }
}

pub(super) fn before_tick(due_offset_ns: Option<u64>) -> Option<u32> {
    if let Some(trace) = active() {
        if !trace.saw_first_tick.swap(true, Ordering::AcqRel) {
            event("first_tick", Value::Null);
        }
        let mut writer = trace.rows.lock().unwrap();
        if !trace.closed.load(Ordering::Acquire) && writer.tick_index < 16 {
            let index = writer.tick_index;
            write(trace, &mut writer, "tick_call",
                  json!({"index":index,"due_offset_ns":due_offset_ns}));
            writer.tick_index += 1;
            return Some(index);
        }
    }
    None
}

pub(super) fn after_tick(index: Option<u32>, succeeded: bool) {
    if let Some(index) = index {
        event("tick_return", json!({"index":index,"succeeded":succeeded}));
    }
}""")


def fixture(text):
    rejected = '                    return Err("local startup expected the first election term".into());'
    text = once(text, rejected, """                    crate::od7_local_startup_harness::retain_refused_ticks(
                        "term", std::array::from_fn(|slot| fixture.cluster.daemons[slot].0.id()),
                    ).await;
""" + rejected)
    for boundary in ("initial", "stable"):
        previous = '            admission.check("initial", &fixture.cluster, &[]).await?;' if boundary == "initial" else (
            '            let placement = admission.check("stable", &fixture.cluster, &[]).await?;')
        bind = "" if boundary == "initial" else "let placement = "
        text = once(text, previous,
            f"""            {bind}match admission.check("{boundary}", &fixture.cluster, &[]).await {{
                Ok(placement) => placement,
                Err(reason) => {{
                    if crate::od7_local_startup_harness::enabled() {{
                        crate::od7_local_startup_harness::retain_refused_ticks(
                            "{boundary}", std::array::from_fn(|slot| fixture.cluster.daemons[slot].0.id()),
                        ).await;
                    }}
                    return Err(reason);
                }}
            }};""")
    return once(text, """                crate::od7_local_startup_harness::finish(
                    std::array::from_fn(|slot| fixture.cluster.daemons[slot].0.id()),
                    placement.leader.term,
                ).await?;""", """                let pids = std::array::from_fn(|slot| fixture.cluster.daemons[slot].0.id());
                if let Err(reason) = crate::od7_local_startup_harness::wait_for_full_tick_prefix(pids).await {
                    crate::od7_local_startup_harness::record_refused_tick_drain("incomplete", pids).await;
                    return Err(reason);
                }
                if let Err(reason) = admission.check("startup-final", &fixture.cluster, &[]).await {
                    crate::od7_local_startup_harness::record_refused_tick_drain("startup-final", pids).await;
                    return Err(reason);
                }
                crate::od7_local_startup_harness::finish(pids, placement.leader.term).await?;""")


def harness(text):
    return once(text, "#[cfg(test)]\nmod tests {", """const TARGET_TICK_RETURNS: usize = 16;

fn tick_returns(directory: &std::path::Path, pids: [u32;3]) -> [usize;3] {
    std::array::from_fn(|slot| {
        std::fs::read_to_string(directory.join(format!("member-{slot}.jsonl")))
            .map(|body| body.lines().filter_map(|line| serde_json::from_str::<Row>(line).ok())
                .filter(|row| row.event == "tick_return" && row.pid == pids[slot]).count())
            .unwrap_or(0)
    })
}

fn alive(pid: u32) -> bool {
    std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()
        .and_then(|stat| stat.rsplit_once(") ").and_then(|(_, tail)| tail.chars().next()))
        .is_some_and(|state| !matches!(state, 'Z' | 'X' | 'x'))
}

async fn bounded_ticks(directory: &std::path::Path, pids: [u32;3]) -> [usize;3] {
    let deadline = tokio::time::Instant::now() + std::time::Duration::from_millis(1200);
    loop {
        let current = tick_returns(directory, pids);
        if (0..3).all(|slot| current[slot] >= TARGET_TICK_RETURNS || !alive(pids[slot]))
            || tokio::time::Instant::now() >= deadline {
            return current;
        }
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
}

pub(crate) async fn wait_for_full_tick_prefix(pids: [u32;3]) -> Result<(), String> {
    let directory = PathBuf::from(std::env::var_os(DIRECTORY).ok_or("missing startup output")?);
    if bounded_ticks(&directory, pids).await == [TARGET_TICK_RETURNS;3] {
        Ok(())
    } else {
        Err("local startup lacks all 16 Raft tick returns per slot".into())
    }
}

/// A refused placement remains refused while its recorder drains.
pub(crate) async fn retain_refused_ticks(boundary: &str, pids: [u32; 3]) {
    if let Some(directory) = std::env::var_os(DIRECTORY).map(PathBuf::from) {
        bounded_ticks(&directory, pids).await;
        record_refused_tick_drain(boundary, pids).await;
    }
}

pub(crate) async fn record_refused_tick_drain(boundary: &str, pids: [u32;3]) {
    let Some(directory) = std::env::var_os(DIRECTORY).map(PathBuf::from) else { return };
    let outcomes = tick_returns(&directory, pids);
    let stop = File::create_new(directory.join("stop"));
    let deadline = tokio::time::Instant::now() + std::time::Duration::from_millis(250);
    let closed = |slot: usize| directory.join(format!("closed-{slot}")).is_file();
    while (0..3).any(|slot| alive(pids[slot]) && !closed(slot))
        && tokio::time::Instant::now() < deadline {
        tokio::time::sleep(std::time::Duration::from_millis(5)).await;
    }
    let receipt = json!({"boundary":boundary,"target_tick_returns":TARGET_TICK_RETURNS,
        "observed_before_stop":outcomes,"observed_after_close":tick_returns(&directory,pids),
        "closed":std::array::from_fn::<_,3,_>(closed),
        "stop_created":stop.is_ok(),"placement_admitted":false});
    if let Ok(mut file) = File::create_new(directory.join("refused-tick-drain.json")) {
        let _ = serde_json::to_writer(&mut file, &receipt);
    }
}

#[cfg(test)]
mod tests {""")


def sha(body):
    return hashlib.sha256(body).hexdigest()


def install(source, *, gate_after_first_poll=False):
    source = source.resolve(strict=True)
    if (source / STAMP).exists() or (source / ".git").exists():
        raise ValueError("use a fresh disposable startup overlay copy")
    previous = source / "od7-local-startup-overlay.json"
    if previous.resolve(strict=True) != previous:
        raise ValueError("redirected startup receipt")
    raw = previous.read_bytes()
    receipt = json.loads(raw)
    if receipt["installer_sha256"] != PREVIOUS_INSTALLER or receipt["qualification"] is not False:
        raise ValueError("S2 requires the final startup overlay")
    # All five original outputs must still match, including the files updated
    # later by install_local.py, so this overlay must precede that operation.
    required = {GRID, TRACE, FIXTURE, HARNESS, PREFIX+"tests/hc2_daemon_process.rs"}
    if set(receipt["outputs"]) != required:
        raise ValueError("unexpected startup output names")
    output = {}
    for name in sorted(required):
        path = source / name
        if path.resolve(strict=True) != path:
            raise ValueError(f"redirected S2 input: {name}")
        content = path.read_bytes()
        if sha(content) != receipt["outputs"][name]:
            raise ValueError(f"S2 input differs from startup receipt: {name}")
        if name in (GRID, TRACE):
            if sha(content) != PINS[name]:
                raise ValueError(f"S2 does not recognize this frozen startup input: {name}")
            text = content.decode("utf8")
            output[name] = (drive(text, gate_after_first_poll=gate_after_first_poll)
                            if name == GRID else trace(text)).encode()
        elif name in (FIXTURE, HARNESS):
            output[name] = (fixture if name == FIXTURE else harness)(content.decode("utf8")).encode()
    for name, content in output.items():
        (source / name).write_bytes(content)
    result = {"version":1,"qualification":False,"previous_sha256":sha(raw),
              "inputs":receipt["outputs"], "outputs":{name:sha(content) for name,content in output.items()},
              "gate_placement":"after_first_poll" if gate_after_first_poll else "before_timer",
              "timer_period_ns":50_000_000,"maximum_retained_tick_calls":16}
    with (source / STAMP).open("x", encoding="utf-8") as file:
        json.dump(result, file, indent=2, sort_keys=True)
        file.write("\n")
    return result


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--gate-after-first-poll", action="store_true",
                     help="control build only: preserve starting the timer before waiting")
    cli.add_argument("source", type=Path)
    args = cli.parse_args()
    print(json.dumps(install(args.source, gate_after_first_poll=args.gate_after_first_poll), sort_keys=True))
