//! Harness-side startup receipts and the pre-load admission gate.

use rustix::time::{clock_gettime, ClockId};
use serde::Deserialize;
use serde_json::{json, Value};
use std::fs::{File, OpenOptions};
use std::io::Write;
use std::path::PathBuf;

const DIRECTORY: &str = "HC_OD7_LOCAL_STARTUP_DIR";

pub(crate) struct Startup {
    pub(crate) directory: PathBuf,
    pub(crate) delays: [u64; 3],
    pub(crate) omit_tick: Option<usize>,
    pub(crate) omit_member: Option<usize>,
}

fn bool_env(name: &str) -> bool {
    match std::env::var(name).as_deref() {
        Ok("1") => true,
        Ok("0") | Err(std::env::VarError::NotPresent) => false,
        _ => panic!("invalid local startup switch {name}"),
    }
}

fn slot_env(name: &str) -> Option<usize> {
    std::env::var(name).ok().map(|value| {
        let slot: usize = value.parse().expect("invalid local startup slot");
        assert!(slot < 3);
        slot
    })
}

pub(crate) fn enabled() -> bool {
    std::env::var_os(DIRECTORY).is_some()
}

pub(crate) fn only() -> bool {
    bool_env("HC_OD7_LOCAL_STARTUP_ONLY")
}

pub(crate) fn configure() -> Startup {
    let directory = PathBuf::from(std::env::var_os(DIRECTORY).expect("startup output directory"));
    assert!(directory.is_absolute() && directory.canonicalize().unwrap() == directory);
    assert!(directory.read_dir().unwrap().next().is_none(), "fresh startup output directory");
    let delays = std::env::var("HC_OD7_LOCAL_STARTUP_DELAYS_MS")
        .unwrap_or_else(|_| "0,0,0".into()).split(',')
        .map(|part| part.parse::<u64>().expect("startup delay in milliseconds"))
        .collect::<Vec<_>>().try_into().expect("three startup delays");
    let omit_member = slot_env("HC_OD7_LOCAL_STARTUP_OMIT_MEMBER");
    assert!(omit_member.is_none() || bool_env("HC_OD7_LOCAL_STARTUP_BARRIER"));
    let startup = Startup {
        directory, delays,
        omit_tick: slot_env("HC_OD7_LOCAL_STARTUP_OMIT_TICK"),
        omit_member,
    };
    assert!(startup.delays.iter().all(|&delay| delay <= 2_000));
    std::fs::write(startup.directory.join("plan.json"),
        serde_json::to_vec(&json!({"order":[2,0,1],"delays_ms":delays,"only":only(),
            "barrier":bool_env("HC_OD7_LOCAL_STARTUP_BARRIER"),
            "omit_tick":startup.omit_tick,"omit_member":omit_member})).unwrap()).unwrap();
    startup
}

fn now() -> u64 {
    let time = clock_gettime(ClockId::Monotonic);
    time.tv_sec as u64 * 1_000_000_000 + time.tv_nsec as u64
}

pub(crate) fn spawn_record(info: &Startup, slot: usize, event: &str, pid: Option<u32>) {
    let mut file = OpenOptions::new().create(true).append(true)
        .open(info.directory.join("spawn.jsonl")).unwrap();
    let mut line = serde_json::to_vec(&json!({"slot":slot,"event":event,"ns":now(),"pid":pid})).unwrap();
    line.push(b'\n');
    file.write_all(&line).unwrap();
}

#[derive(Deserialize)]
struct Row {
    seq: usize,
    ns: u64,
    slot: usize,
    pid: u32,
    event: String,
    data: Value,
}

fn audit(input: &str, slot: usize, pid: u32, term: u64) -> Result<(u64, u64, Option<u64>), String> {
    let read = |s: &str| serde_json::from_str::<Row>(s).map_err(|error| error.to_string());
    let rows = input.lines().map(read).collect::<Result<Vec<_>, _>>()?;
    if rows.is_empty() || !input.ends_with('\n')
        || rows.iter().enumerate().any(|(i, row)| (row.seq, row.slot, row.pid) != (i, slot, pid))
        || rows.windows(2).any(|pair| pair[0].ns > pair[1].ns)
        || rows.last().unwrap().event != "closed"
    {
        return Err(format!("invalid startup event sequence at slot {slot}"));
    }
    let one = |kind: &str| -> Result<u64, String> {
        let found = rows.iter().filter(|row| row.event == kind).collect::<Vec<_>>();
        match found.as_slice() {
            [row] => Ok(row.ns),
            _ => Err(format!("missing or duplicated startup {kind} at slot {slot}")),
        }
    };
    let bind = one("bind_begin")?;
    let bound = one("bind_ok")?;
    let serving = one("serve_polled_pending")?;
    let tick = one("first_tick")?;
    let ready = one("leader_observed")?;
    let campaign = if slot == 2 {
        Some(one("campaign_begin")?)
    } else if rows.iter().any(|row| row.event == "campaign_begin") {
        return Err(format!("unexpected explicit startup campaign at slot {slot}"));
    } else {
        None
    };
    if !(bind <= bound && bound <= serving && serving <= ready)
        || rows.iter().any(|row| row.event == "barrier_timeout")
    {
        return Err(format!("inconsistent listener or barrier result at slot {slot}"));
    }
    let last = rows.iter().rev().find(|row| row.event == "state")
        .ok_or_else(|| format!("no Raft state at slot {slot}"))?;
    if last.data["term"].as_u64() != Some(term) {
        return Err(format!("unexpected startup term at slot {slot}"));
    }
    Ok((serving, tick, campaign))
}

pub(crate) async fn finish(pids: [u32; 3], term: u64) -> Result<(), String> {
    let directory = PathBuf::from(std::env::var_os(DIRECTORY).ok_or("missing startup output")?);
    File::create_new(directory.join("stop")).map_err(|error| error.to_string())?;
    let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(2);
    while (0..3).any(|slot| !directory.join(format!("closed-{slot}")).is_file()) {
        if tokio::time::Instant::now() >= deadline {
            return Err("missing startup recorder close before preload".into());
        }
        tokio::time::sleep(std::time::Duration::from_millis(5)).await;
    }
    let mut limits = Vec::new();
    for (slot, pid) in pids.into_iter().enumerate() {
        let input = std::fs::read_to_string(directory.join(format!("member-{slot}.jsonl")))
            .map_err(|error| error.to_string())?;
        limits.push(audit(&input, slot, pid, term)?);
    }
    if bool_env("HC_OD7_LOCAL_STARTUP_BARRIER") {
        let all_ready = limits.iter().map(|(serving, _, _)| *serving).max().unwrap();
        if limits.iter().any(|(_, tick, campaign)| {
            *tick < all_ready || campaign.is_some_and(|point| point < all_ready)
        }) {
            return Err("an election boundary preceded listener admission".into());
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rows() -> Vec<Value> {
        ["bind_begin", "bind_ok", "serve_polled_pending", "first_tick", "campaign_begin",
         "leader_observed", "state", "closed"]
            .into_iter().enumerate().map(|(i, event)| json!({"seq":i,"ns":i,"slot":2,"pid":123,
                "event":event,"data":{"term":1}})).collect()
    }

    fn encoded(rows: &[Value]) -> String {
        rows.iter().map(|row| format!("{row}\n")).collect()
    }

    #[test]
    fn startup_admission_requires_identity_and_all_boundaries() {
        let mut events = rows();
        assert_eq!(audit(&encoded(&events), 2, 123, 1).unwrap(), (2, 3, Some(4)));
        assert!(audit(&encoded(&events), 2, 123, 2).is_err());
        assert!(audit(&encoded(&events), 1, 123, 1).is_err());
        assert!(audit(&encoded(&events), 2, 456, 1).is_err());
        events[3]["event"] = json!("state");
        assert!(audit(&encoded(&events), 2, 123, 1).is_err());
        events[3]["event"] = json!("first_tick");
        events[4]["event"] = json!("state");
        assert!(audit(&encoded(&events), 2, 123, 1).is_err());
        events[4]["event"] = json!("campaign_begin");
        events[5]["ns"] = json!(0);
        assert!(audit(&encoded(&events), 2, 123, 1).is_err());
        events[5]["ns"] = json!(5);
        assert!(audit(&encoded(&events[..6]), 2, 123, 1).is_err());
    }
}
