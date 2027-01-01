use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Write};
use std::path::{Component, Path, PathBuf};

use hydracache_cluster_raft::{RaftLogStore, SledRaftLogStore};
use raft::Storage;
use serde::Serialize;
use serde_json::Value;

use super::super::sha256_hex;

#[derive(Serialize)]
pub(super) struct StoreReport {
    pub(super) slot: usize,
    pub(super) commit: u64,
    pub(super) applied: u64,
    pub(super) snapshot_index: u64,
    pub(super) snapshot_term: u64,
    pub(super) entries: Vec<EntryReport>,
}

#[derive(Serialize)]
pub(super) struct EntryReport {
    pub(super) index: u64,
    pub(super) term: u64,
    pub(super) hash: String,
    pub(super) entry_type: String,
}

fn stopped_clean_members(root: &Path) -> [String; 3] {
    let timeline = File::open(root.join("timeline.jsonl")).expect("open the M3 timeline");
    let mut members = None;
    let mut cluster_dropped = false;
    for line in BufReader::new(timeline).lines() {
        let line = line.expect("read the M3 timeline");
        let record: Value = serde_json::from_str(&line).expect("decode an M3 timeline row");
        let stage = record["stage"].as_str();
        // Both terminal stages are written after the local process guards drop.
        cluster_dropped = matches!(stage, Some("complete" | "incomplete"));
        if stage == Some("registration") {
            assert!(members.is_none(), "duplicate M3 registration");
            assert!(record["data"]["mode"] == "clean", "use a clean M3 run");
            members = Some(
                serde_json::from_value::<[String; 3]>(record["data"]["members"].clone())
                    .unwrap_or_else(|_| panic!("expected three M3 member slots")),
            );
        }
    }
    assert!(cluster_dropped, "M3 timeline has no terminal stage");
    let members = members.expect("M3 registration with member slots");
    assert!(
        members.iter().all(|name| {
            let mut components = Path::new(name).components();
            name.starts_with("member-")
                && matches!(components.next(), Some(Component::Normal(_)))
                && components.next().is_none()
        }),
        "invalid M3 member directory name"
    );
    assert!(
        members[0] != members[1] && members[0] != members[2] && members[1] != members[2],
        "M3 member slots must have distinct directories"
    );
    members
}

fn read_store(slot: usize, copy: &Path) -> io::Result<StoreReport> {
    let log = SledRaftLogStore::open(copy).map_err(io::Error::other)?;
    let commit = log
        .initial_state()
        .map_err(io::Error::other)?
        .hard_state
        .commit;
    let applied = log.applied_index().map_err(io::Error::other)?;
    // A zero request index keeps the stored snapshot boundary (zero if absent).
    let snapshot = log.snapshot(0, 0).map_err(io::Error::other)?;
    let snapshot = snapshot.get_metadata();
    // The store exposes the recovered retained log. Compacted history and
    // per-command application outcomes cannot be recovered from these entries.
    let entries = log
        .retained_entries()
        .map_err(io::Error::other)?
        .into_iter()
        .map(|entry| EntryReport {
            index: entry.index,
            term: entry.term,
            hash: sha256_hex(&entry.data),
            entry_type: format!("{:?}", entry.get_entry_type()),
        })
        .collect();
    Ok(StoreReport {
        slot,
        commit,
        applied,
        snapshot_index: snapshot.index,
        snapshot_term: snapshot.term,
        entries,
    })
}

fn copy_directory(source: &Path, copy: &Path) -> io::Result<()> {
    fs::create_dir(copy)?;
    for entry in fs::read_dir(source)? {
        let entry = entry?;
        let target = copy.join(entry.file_name());
        if entry.file_type()?.is_dir() {
            copy_directory(&entry.path(), &target)?;
        } else {
            fs::copy(entry.path(), target)?;
        }
    }
    Ok(())
}

fn copy_stopped_store(slot: usize, source: &Path, copies: &Path) -> io::Result<StoreReport> {
    if fs::read_dir(source)?.next().transpose()?.is_none() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "empty M3 Raft log",
        ));
    }
    let copy = copies.join(format!("member-{slot}"));
    copy_directory(source, &copy)?;
    read_store(slot, &copy)
}

#[cfg(target_os = "linux")]
pub(super) fn departed_store(process_root: &Path, member: &str) -> io::Result<StoreReport> {
    let copies = tempfile::tempdir()?;
    copy_stopped_store(
        0,
        &process_root.join(member).join("raft-log"),
        copies.path(),
    )
}

fn copy_stopped_stores(root: &Path, copies: &Path) -> Vec<StoreReport> {
    stopped_clean_members(root)
        .iter()
        .enumerate()
        .map(|(slot, member)| {
            let source = root.join("processes").join(member).join("raft-log");
            copy_stopped_store(slot, &source, copies).unwrap_or_else(|error| {
                panic!("cannot read stopped Raft store for M3 slot {slot}: {error}")
            })
        })
        .collect()
}

fn run_root() -> PathBuf {
    let root = PathBuf::from(std::env::var_os("HYDRACACHE_M3_DIR").expect("set HYDRACACHE_M3_DIR"));
    assert!(root.is_absolute(), "use an absolute HYDRACACHE_M3_DIR");
    root
}

#[test]
#[ignore = "requires the evidence directory of a stopped clean M3 run"]
fn plan014_epoch_store() {
    let root = run_root();
    let output = root.join("epoch-store.json");
    assert!(!output.exists(), "epoch-store.json already exists");
    let copies = root.join("epoch-store-copies");
    fs::create_dir(&copies).expect("create a fresh M3 Raft log copy directory");
    let reports = copy_stopped_stores(&root, &copies);
    let mut output = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(output)
        .expect("create the M3 Raft log report");
    serde_json::to_writer_pretty(&mut output, &reports).expect("write the M3 Raft log report");
    writeln!(output).expect("finish the M3 Raft log report");
    output.sync_all().expect("sync the M3 Raft log report");
}

#[test]
#[ignore = "requires a stopped clean M3 run registered with plan027-6-v1"]
fn plan027_history_stopped_members() {
    let root = run_root();
    let copies = tempfile::tempdir().expect("create temporary M3 Raft log copies");
    let reports = copy_stopped_stores(&root, copies.path());
    let history = super::read_index_trace::replay_full_history(&root, &reports)
        .expect("read stopped M3 history inputs")
        .unwrap_or_else(|error| panic!("{error}"));
    println!("{history}");
}
