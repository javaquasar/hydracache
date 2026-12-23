//! Listener barrier for the opt-in OD-7 local S2 startup.
//!
//! The roster and environment use the H4-prime S2 format. Startup receipts
//! also attest which listener the member started.
use std::env;
use std::fs::{self, File, OpenOptions};
use std::future::{poll_fn, Future};
use std::io::{self, Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::task::Poll;
use std::time::Duration;

use hydracache::{CacheError, CacheResult};
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use tokio::sync::oneshot;
use tokio::time::{sleep_until, timeout_at, Instant};

const WAIT: Duration = Duration::from_secs(4);
const POLL: Duration = Duration::from_millis(5);
const SLOTS: usize = 3;
const CAMPAIGN_SLOT: usize = 2;
const MAX_FILE: u64 = 4096;
const DIR: &str = "HC_OD7_S2_DIR";
const ID: &str = "HC_OD7_S2_ID";
const SLOT: &str = "HC_OD7_S2_SLOT";
const PARENT: &str = "HC_OD7_S2_PARENT";

#[derive(Clone, Copy, Deserialize)]
#[serde(deny_unknown_fields)]
struct Member {
    slot: usize,
    pid: u32,
    start: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Roster {
    id: String,
    parent: u32,
    members: [Member; SLOTS],
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct Mark {
    #[serde(deserialize_with = "Option::deserialize")]
    registration_sha256: Option<String>,
    id: String,
    parent: u32,
    slot: usize,
    pid: u32,
    start: u64,
}

#[derive(Clone)]
pub(super) struct Gate {
    directory: PathBuf,
    directory_key: (u64, u64),
    executable_key: (u64, u64),
    uid: u32,
    local: Mark,
}

impl Gate {
    pub(super) fn from_env() -> CacheResult<Option<Self>> {
        if !super::grid_host::s2_requested() {
            return Ok(None);
        }
        let directory = PathBuf::from(required_env(DIR)?);
        let id = required_env(ID)?;
        let slot: usize = number(&required_env(SLOT)?, SLOT)?;
        let parent: u32 = number(&required_env(PARENT)?, PARENT)?;
        if !directory.is_absolute()
            || id.len() != 32
            || !id.bytes().all(|c| c.is_ascii_hexdigit())
            || slot >= SLOTS
            || parent == 0
        {
            return Err(refuse("invalid startup environment"));
        }
        let uid = fs::metadata("/proc/self").map_err(refuse)?.uid();
        let directory_key = private_directory(&directory, uid)?;
        let executable_key = inode(&fs::metadata("/proc/self/exe").map_err(refuse)?);
        let pid = std::process::id();
        let process = process(pid)?;
        if process.parent != parent {
            return Err(refuse("configured harness is not the direct parent"));
        }
        process_live(parent)?;
        Ok(Some(Self {
            directory,
            directory_key,
            executable_key,
            uid,
            local: Mark {
                registration_sha256: None,
                id,
                parent,
                slot,
                pid,
                start: process.start,
            },
        }))
    }

    pub(super) fn check_campaign_slot(&self, explicit_campaign: bool) -> CacheResult<()> {
        if explicit_campaign != (self.local.slot == CAMPAIGN_SLOT) {
            return Err(refuse(
                "startup slot does not match the explicit campaign node",
            ));
        }
        Ok(())
    }

    pub(super) async fn before_tick(
        &mut self,
        first_pending: oneshot::Receiver<Option<String>>,
        deadline: Instant,
    ) -> CacheResult<Roster> {
        self.local.registration_sha256 = timeout_at(deadline, first_pending)
            .await
            .map_err(|_| refuse("timed out waiting for the listener's first Pending"))?
            .map_err(|_| refuse("cluster transport ended before its first Pending"))?;
        let roster = wait(deadline, "roster", || {
            self.check_directory()?;
            self.read("roster.json")
        })
        .await?;
        self.check_members(&roster)?;
        self.publish_mark(&format!("ready-{}.json", self.local.slot))?;
        self.wait_release(&roster, deadline, "tick").await?;
        Ok(roster)
    }

    pub(super) async fn before_campaign(
        &self,
        roster: &Roster,
        deadline: Instant,
    ) -> CacheResult<()> {
        self.wait_release(roster, deadline, "campaign").await
    }

    async fn wait_release(
        &self,
        roster: &Roster,
        deadline: Instant,
        point: &str,
    ) -> CacheResult<()> {
        let release = format!("release-{point}-{}.json", self.local.slot);
        wait(deadline, &release, || {
            self.check_directory()?;
            self.check_members(roster)?;
            let mut all_ready = true;
            for member in roster.members {
                let expected = Mark {
                    registration_sha256: self.local.registration_sha256.clone(),
                    id: roster.id.clone(),
                    parent: roster.parent,
                    slot: member.slot,
                    pid: member.pid,
                    start: member.start,
                };
                all_ready &= self.check_mark(&format!("ready-{}.json", member.slot), &expected)?;
            }
            Ok(all_ready.then_some(()))
        })
        .await?;
        self.publish_mark(&release)
    }

    fn check_directory(&self) -> CacheResult<()> {
        if private_directory(&self.directory, self.uid)? != self.directory_key {
            return Err(refuse("startup directory was replaced"));
        }
        if self.directory.join("stop").try_exists().map_err(refuse)? {
            return Err(refuse("controller stopped S2 startup"));
        }
        Ok(())
    }

    fn check_members(&self, roster: &Roster) -> CacheResult<()> {
        if roster.id != self.local.id || roster.parent != self.local.parent {
            return Err(refuse("roster belongs to another startup"));
        }
        let mut slots = [false; SLOTS];
        let mut pids = [0; SLOTS];
        for (index, member) in roster.members.iter().enumerate() {
            if member.slot >= SLOTS
                || slots[member.slot]
                || member.pid == 0
                || pids.contains(&member.pid)
            {
                return Err(refuse("roster has an invalid or repeated slot or PID"));
            }
            slots[member.slot] = true;
            pids[index] = member.pid;
            if member.slot == self.local.slot
                && (member.pid != self.local.pid || member.start != self.local.start)
            {
                return Err(refuse(
                    "roster does not identify this server in its own slot",
                ));
            }
        }
        process_live(roster.parent)?;
        for member in roster.members {
            check_process(member, roster.parent)?;
            self.check_program(member)?;
        }
        Ok(())
    }

    fn check_program(&self, member: Member) -> CacheResult<()> {
        let proc = PathBuf::from(format!("/proc/{}", member.pid));
        if inode(&fs::metadata(proc.join("exe")).map_err(refuse)?) != self.executable_key {
            return Err(refuse(format!(
                "slot {} has a different executable",
                member.slot
            )));
        }
        let environ = fs::read(proc.join("environ")).map_err(refuse)?;
        let slot = member.slot.to_string();
        let parent = self.local.parent.to_string();
        let expected = [
            (DIR, self.directory.as_os_str().as_encoded_bytes()),
            (ID, self.local.id.as_bytes()),
            (SLOT, slot.as_bytes()),
            (PARENT, parent.as_bytes()),
        ];
        for (name, value) in expected {
            let mut entries = environ
                .split(|byte| *byte == 0)
                .filter_map(|entry| entry.strip_prefix(name.as_bytes())?.strip_prefix(b"="));
            if entries.next() != Some(value) || entries.next().is_some() {
                return Err(refuse(format!(
                    "slot {} has mismatched {name}",
                    member.slot
                )));
            }
        }
        Ok(())
    }

    fn read<T: DeserializeOwned>(&self, name: &str) -> CacheResult<Option<T>> {
        let path = self.directory.join(name);
        let metadata = match fs::symlink_metadata(&path) {
            Ok(metadata) => metadata,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(refuse(format!("{name}: {error}"))),
        };
        if !metadata.is_file() || metadata.uid() != self.uid || metadata.len() > MAX_FILE {
            return Err(refuse(format!("invalid barrier file {name}")));
        }
        let file = File::open(path).map_err(refuse)?;
        if inode(&file.metadata().map_err(refuse)?) != inode(&metadata) {
            return Err(refuse(format!("barrier file {name} was replaced")));
        }
        let mut bytes = Vec::new();
        file.take(MAX_FILE + 1)
            .read_to_end(&mut bytes)
            .map_err(refuse)?;
        if bytes.len() as u64 > MAX_FILE {
            return Err(refuse(format!("oversized barrier file {name}")));
        }
        serde_json::from_slice(&bytes)
            .map(Some)
            .map_err(|error| refuse(format!("{name}: {error}")))
    }

    fn check_mark(&self, name: &str, expected: &Mark) -> CacheResult<bool> {
        match self.read::<Mark>(name)? {
            None => Ok(false),
            Some(mark) if mark == *expected => Ok(true),
            Some(_) => Err(refuse(format!("{name} does not match the live roster"))),
        }
    }

    pub(super) fn publish_grid(&self) -> CacheResult<()> {
        self.check_directory()?;
        let task = fs::read_link("/proc/thread-self").map_err(refuse)?;
        let (process, thread) = task
            .to_str()
            .and_then(|path| path.split_once("/task/"))
            .ok_or_else(|| refuse("invalid current thread path"))?;
        let tid: u32 = number(thread, "grid thread ID")?;
        if number::<u32>(process, "grid process ID")? != self.local.pid || tid == 0 {
            return Err(refuse("grid thread does not belong to the startup member"));
        }
        self.publish(
            &format!("grid-{}.json", self.local.slot),
            &serde_json::json!({
                "slot": self.local.slot,
                "pid": self.local.pid,
                "tid": tid,
            }),
        )
    }

    fn publish_mark(&self, name: &str) -> CacheResult<()> {
        self.publish(name, &self.local)
    }

    fn publish(&self, name: &str, data: &impl Serialize) -> CacheResult<()> {
        let pending = self.directory.join(format!(".{name}.publishing"));
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&pending)
            .map_err(|error| refuse(format!("{name}: {error}")))?;
        let publish = (|| -> Result<(), Box<dyn std::error::Error>> {
            serde_json::to_writer(&mut file, data)?;
            file.flush()?;
            fs::hard_link(&pending, self.directory.join(name))?;
            Ok(())
        })();
        let cleanup = fs::remove_file(pending);
        publish.map_err(|error| refuse(format!("{name}: {error}")))?;
        cleanup.map_err(refuse)
    }
}

pub(super) fn deadline() -> Instant {
    Instant::now() + WAIT
}

pub(crate) async fn serve<F: Future>(
    serve: F,
    first_pending: Option<(oneshot::Sender<Option<String>>, Option<String>)>,
) -> F::Output {
    let Some((first_pending, registration_sha256)) = first_pending else {
        return serve.await;
    };
    let mut serve = std::pin::pin!(serve);
    let first = poll_fn(|cx| Poll::Ready(serve.as_mut().poll(cx))).await;
    match first {
        Poll::Ready(result) => result,
        Poll::Pending => {
            let _ = first_pending.send(registration_sha256);
            serve.await
        }
    }
}

async fn wait<T>(
    deadline: Instant,
    point: &str,
    mut check: impl FnMut() -> CacheResult<Option<T>>,
) -> CacheResult<T> {
    loop {
        if Instant::now() >= deadline {
            return Err(refuse(format!("timed out waiting for {point}")));
        }
        let observed = check()?;
        if let Some(value) = observed {
            if Instant::now() < deadline {
                return Ok(value);
            }
        }
        sleep_until((Instant::now() + POLL).min(deadline)).await;
    }
}

fn private_directory(path: &Path, uid: u32) -> CacheResult<(u64, u64)> {
    let metadata = fs::symlink_metadata(path).map_err(refuse)?;
    if !metadata.is_dir() || metadata.uid() != uid || metadata.mode() & 0o777 != 0o700 {
        return Err(refuse(
            "startup directory must be owned by this user with mode 0700",
        ));
    }
    Ok(inode(&metadata))
}

fn inode(metadata: &fs::Metadata) -> (u64, u64) {
    (metadata.dev(), metadata.ino())
}

struct Process {
    parent: u32,
    start: u64,
}

fn process(pid: u32) -> CacheResult<Process> {
    let stat = fs::read_to_string(format!("/proc/{pid}/stat"))
        .map_err(|error| refuse(format!("PID {pid} is unavailable: {error}")))?;
    let (_, tail) = stat
        .rsplit_once(") ")
        .ok_or_else(|| refuse("malformed process stat"))?;
    let mut fields = tail.split_whitespace();
    match fields.next() {
        Some("Z" | "X" | "x") | None => return Err(refuse(format!("PID {pid} is not live"))),
        _ => {}
    }
    let parent = number(fields.next().unwrap_or_default(), "process parent")?;
    let start = number(fields.nth(17).unwrap_or_default(), "process start")?;
    Ok(Process { parent, start })
}

fn process_live(pid: u32) -> CacheResult<()> {
    process(pid).map(|_| ())
}

fn check_process(member: Member, parent: u32) -> CacheResult<()> {
    let live = process(member.pid)?;
    if live.parent != parent || live.start != member.start {
        return Err(refuse(format!(
            "slot {} does not match its live PID, parent and start",
            member.slot
        )));
    }
    Ok(())
}

fn required_env(name: &str) -> CacheResult<String> {
    env::var(name).map_err(|error| refuse(format!("{name}: {error}")))
}

fn number<T: std::str::FromStr>(input: &str, name: &str) -> CacheResult<T> {
    input.parse().map_err(|_| refuse(format!("invalid {name}")))
}

pub(super) fn refuse(reason: impl std::fmt::Display) -> CacheError {
    CacheError::Backend(format!("OD7 S2 startup refused: {reason}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    fn gate(directory: &Path) -> Gate {
        fs::set_permissions(directory, fs::Permissions::from_mode(0o700)).unwrap();
        let uid = fs::metadata("/proc/self").unwrap().uid();
        let pid = std::process::id();
        let live = process(pid).ok().unwrap();
        Gate {
            directory: directory.to_owned(),
            directory_key: private_directory(directory, uid).unwrap(),
            executable_key: inode(&fs::metadata("/proc/self/exe").unwrap()),
            uid,
            local: Mark {
                registration_sha256: None,
                id: "0123456789abcdef0123456789abcdef".to_owned(),
                parent: live.parent,
                slot: 0,
                pid,
                start: live.start,
            },
        }
    }

    fn roster(gate: &Gate) -> Roster {
        Roster {
            id: gate.local.id.clone(),
            parent: gate.local.parent,
            members: [
                Member {
                    slot: 0,
                    pid: gate.local.pid,
                    start: gate.local.start,
                },
                Member {
                    slot: 1,
                    pid: u32::MAX,
                    start: 0,
                },
                Member {
                    slot: 2,
                    pid: u32::MAX - 1,
                    start: 0,
                },
            ],
        }
    }

    #[test]
    fn missing_roster_member_is_unavailable() {
        let directory = tempfile::tempdir().unwrap();
        let gate = gate(directory.path());
        let member = roster(&gate).members[1];
        let error = check_process(member, gate.local.parent).unwrap_err();
        assert!(error.to_string().contains("is unavailable"));
    }

    #[test]
    fn foreign_live_pid_with_its_real_start_is_refused() {
        let parent = process(std::process::id()).ok().unwrap().parent;
        let live = process(parent).ok().unwrap();
        let foreign = Member {
            slot: 1,
            pid: parent,
            start: live.start,
        };
        assert!(check_process(foreign, parent)
            .unwrap_err()
            .to_string()
            .contains("live PID, parent and start"));
    }

    #[test]
    fn executable_must_match_for_a_live_roster_member() {
        let directory = tempfile::tempdir().unwrap();
        let mut gate = gate(directory.path());
        let member = roster(&gate).members[0];
        check_process(member, gate.local.parent).unwrap();
        gate.executable_key.1 += 1;
        assert!(gate
            .check_program(member)
            .unwrap_err()
            .to_string()
            .contains("different executable"));
    }

    #[test]
    fn stale_start_of_live_member_is_refused() {
        let directory = tempfile::tempdir().unwrap();
        let gate = gate(directory.path());
        let mut member = roster(&gate).members[0];
        check_process(member, gate.local.parent).unwrap();
        member.start += 1;
        assert!(check_process(member, gate.local.parent).is_err());
    }

    #[test]
    fn stale_nonce_and_swapped_local_slot_are_refused() {
        let directory = tempfile::tempdir().unwrap();
        let gate = gate(directory.path());
        let mut roster = roster(&gate);
        roster.id = "fedcba9876543210fedcba9876543210".to_owned();
        assert!(gate
            .check_members(&roster)
            .unwrap_err()
            .to_string()
            .contains("another startup"));
        roster.id = gate.local.id.clone();
        roster.members[0].slot = 1;
        roster.members[1].slot = 0;
        assert!(gate
            .check_members(&roster)
            .unwrap_err()
            .to_string()
            .contains("its own slot"));
    }

    #[test]
    fn ready_mark_binds_the_actual_registration() {
        let directory = tempfile::tempdir().unwrap();
        let mut gate = gate(directory.path());
        gate.publish_mark("ready-0.json").unwrap();
        assert!(gate.check_mark("ready-0.json", &gate.local).unwrap());
        gate.local.registration_sha256 = Some("b".repeat(64));
        assert!(gate.check_mark("ready-0.json", &gate.local).is_err());
        let mut mark: serde_json::Value = gate.read("ready-0.json").unwrap().unwrap();
        mark.as_object_mut().unwrap().remove("registration_sha256");
        assert!(serde_json::from_value::<Mark>(mark).is_err());
    }

    #[test]
    fn writes_actual_grid_thread_and_refuses_duplicate_sample() {
        let directory = tempfile::tempdir().unwrap();
        let gate = gate(directory.path());
        gate.publish_grid().unwrap();
        let sample: serde_json::Value = gate.read("grid-0.json").unwrap().unwrap();
        assert_eq!(sample["slot"], 0);
        assert_eq!(sample["pid"], gate.local.pid);
        let tid = sample["tid"].as_u64().unwrap();
        assert!(tid > 0);
        assert!(Path::new(&format!("/proc/self/task/{tid}")).exists());
        assert!(gate.publish_grid().is_err());
    }

    #[test]
    fn stale_file_is_preserved_and_wrong_slot_release_is_refused() {
        let directory = tempfile::tempdir().unwrap();
        let gate = gate(directory.path());
        gate.publish_mark("ready-0.json").unwrap();
        assert!(gate.check_mark("ready-0.json", &gate.local).unwrap());
        assert!(gate.publish_mark("ready-0.json").is_err());
        assert!(gate.check_mark("ready-0.json", &gate.local).unwrap());
        let mut wrong_slot: Mark = gate.read("ready-0.json").unwrap().unwrap();
        wrong_slot.slot = 1;
        fs::write(
            directory.path().join("release-tick-0.json"),
            serde_json::to_vec(&wrong_slot).unwrap(),
        )
        .unwrap();
        assert!(gate.check_mark("release-tick-0.json", &gate.local).is_err());
        assert!(gate.publish_mark("release-tick-0.json").is_err());
    }

    #[tokio::test(start_paused = true)]
    async fn missing_roster_times_out_without_ready_after_first_pending() {
        let directory = tempfile::tempdir().unwrap();
        let mut gate = gate(directory.path());
        let deadline = deadline();
        let (first_pending, observed) = oneshot::channel();
        let task = tokio::spawn(serve(
            std::future::pending::<()>(),
            Some((first_pending, None)),
        ));
        let error = gate.before_tick(observed, deadline).await.err().unwrap();
        assert!(error.to_string().contains("timed out waiting for roster"));
        assert_eq!(Instant::now(), deadline);
        assert!(!directory.path().join("ready-0.json").exists());
        task.abort();
    }

    #[tokio::test]
    async fn stop_marker_refuses_startup() {
        let directory = tempfile::tempdir().unwrap();
        let mut gate = gate(directory.path());
        fs::write(directory.path().join("stop"), []).unwrap();
        let (first_pending, observed) = oneshot::channel();
        let task = tokio::spawn(serve(
            std::future::pending::<()>(),
            Some((first_pending, None)),
        ));
        let error = gate.before_tick(observed, deadline()).await.err().unwrap();
        assert!(error.to_string().contains("controller stopped"));
        assert!(!directory.path().join("ready-0.json").exists());
        task.abort();
    }

    #[tokio::test]
    async fn immediate_serve_exit_does_not_publish_ready() {
        let directory = tempfile::tempdir().unwrap();
        let mut gate = gate(directory.path());
        let (first_pending, observed) = oneshot::channel();
        serve(std::future::ready(()), Some((first_pending, None))).await;
        let error = gate.before_tick(observed, deadline()).await.err().unwrap();
        assert!(error.to_string().contains("ended before its first Pending"));
        assert!(!directory.path().join("ready-0.json").exists());
    }
}
