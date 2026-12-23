//! One-shot worker identity from the executing grid drive task.

use std::fs::{self, File};
use std::io::{self, Write};
use std::path::{Path, PathBuf};

use rustix::time::{clock_gettime, ClockId};
use serde::Serialize;

const FILE: &str = "grid-drive-thread.json";

#[derive(Debug, Serialize)]
struct ThreadIdentity {
    schema_version: u32,
    event: &'static str,
    pid: u32,
    tid: u32,
    start_ticks: u64,
    comm: String,
    observed_monotonic_ns: u64,
}

pub(super) fn pending() -> Option<PathBuf> {
    if std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref() != Ok("1")
        || std::env::var("HYDRACACHE_OD7_READ_TRACE").as_deref() != Ok("1")
    {
        return None;
    }
    let dir = PathBuf::from(std::env::var_os("HYDRACACHE_OD7_AX42_TRACE_CONTROL")?);
    dir.is_absolute().then_some(dir)
}

fn identity() -> Result<ThreadIdentity, &'static str> {
    // Unlike the thread name, this link identifies the native thread executing
    // the current poll. Tokio's blocking pool can have the same name.
    let task = fs::read_link("/proc/thread-self").map_err(|_| "thread-self link unavailable")?;
    let (process, thread) = task
        .to_str()
        .and_then(|path| path.split_once("/task/"))
        .ok_or("thread-self link malformed")?;
    let pid = std::process::id();
    let tid = thread
        .parse::<u32>()
        .ok()
        .filter(|&tid| tid > 0 && process.parse::<u32>().ok() == Some(pid))
        .ok_or("thread-self identity does not match daemon")?;
    let stat =
        fs::read_to_string("/proc/thread-self/stat").map_err(|_| "thread stat unavailable")?;
    let start_ticks = stat
        .rsplit_once(')')
        .and_then(|(_, fields)| fields.split_whitespace().nth(19))
        .and_then(|value| value.parse::<u64>().ok())
        .filter(|&ticks| ticks > 0)
        .ok_or("thread start tick unavailable")?;
    let comm =
        fs::read_to_string("/proc/thread-self/comm").map_err(|_| "thread name unavailable")?;
    let monotonic = clock_gettime(ClockId::Monotonic);
    Ok(ThreadIdentity {
        schema_version: 1,
        event: "grid_drive_completed",
        pid,
        tid,
        start_ticks,
        comm: comm.trim_end().into(),
        observed_monotonic_ns: monotonic.tv_sec as u64 * 1_000_000_000 + monotonic.tv_nsec as u64,
    })
}

pub(super) fn record(dir: &Path) {
    if let Err(error) = publish(dir, &identity()) {
        eprintln!("AX42 grid thread witness write failed: {}", error.kind());
    }
}

fn publish(dir: &Path, identity: &Result<ThreadIdentity, &'static str>) -> io::Result<()> {
    let staging = dir.join("grid-drive-thread.incoming");
    let mut file = File::create_new(&staging)?;
    let result = serde_json::to_writer(&mut file, identity)
        .map_err(io::Error::other)
        .and_then(|()| file.flush());
    drop(file);
    let result = result.and_then(|()| fs::hard_link(&staging, dir.join(FILE)));
    let removed = fs::remove_file(staging);
    result.and(removed)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn grid_worker_and_blocking_pool_share_comm_but_have_distinct_native_identity() {
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(1)
            .thread_name("hydracache-grid-host")
            .build()
            .unwrap();
        let (entered, blocked) = std::sync::mpsc::channel();
        let (unblock, done) = std::sync::mpsc::channel();
        let blocking = runtime.spawn_blocking(move || {
            entered.send(identity().unwrap()).unwrap();
            done.recv_timeout(std::time::Duration::from_secs(3))
                .unwrap();
        });
        let sleeper = blocked
            .recv_timeout(std::time::Duration::from_secs(3))
            .unwrap();
        let worker = runtime.spawn(async { identity().unwrap() });
        let reactor = runtime.block_on(worker).unwrap();
        unblock.send(()).unwrap();
        runtime.block_on(blocking).unwrap();
        assert_eq!(
            (reactor.pid, sleeper.pid),
            (std::process::id(), std::process::id())
        );
        assert_eq!(reactor.comm, "hydracache-grid");
        assert_eq!(reactor.comm, sleeper.comm);
        assert_ne!(reactor.tid, sleeper.tid);
        assert!(reactor.start_ticks > 0 && sleeper.start_ticks > 0);
    }
}
