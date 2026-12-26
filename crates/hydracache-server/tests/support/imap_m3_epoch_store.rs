use std::fs::{self, File, OpenOptions};
use std::io::{BufRead, BufReader, Write};
use std::path::{Component, Path, PathBuf};

use hydracache_cluster_raft::{RaftLogStore, SledRaftLogStore};
use raft::Storage;
use serde::Serialize;
use serde_json::Value;

use super::super::{copy_member_fixture, sha256_hex};

#[derive(Serialize)]
struct StoreReport {
    slot: usize,
    commit: u64,
    applied: u64,
    snapshot_index: u64,
    snapshot_term: u64,
    entries: Vec<EntryReport>,
}

#[derive(Serialize)]
struct EntryReport {
    index: u64,
    term: u64,
    hash: String,
    entry_type: String,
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

fn read_store(slot: usize, copy: &Path) -> StoreReport {
    let log = SledRaftLogStore::open(copy).expect("open a copied M3 Raft log");
    let commit = log
        .initial_state()
        .expect("read copied Raft state")
        .hard_state
        .commit;
    let applied = log.applied_index().expect("read copied applied index");
    // A zero request index keeps the stored snapshot boundary (zero if absent).
    let snapshot = log.snapshot(0, 0).expect("read copied snapshot metadata");
    let snapshot = snapshot.get_metadata();
    // The store exposes the recovered retained log. Compacted history and
    // per-command application outcomes cannot be recovered from these entries.
    let entries = log
        .retained_entries()
        .expect("read copied retained entries")
        .into_iter()
        .map(|entry| EntryReport {
            index: entry.index,
            term: entry.term,
            hash: sha256_hex(&entry.data),
            entry_type: format!("{:?}", entry.get_entry_type()),
        })
        .collect();
    StoreReport {
        slot,
        commit,
        applied,
        snapshot_index: snapshot.index,
        snapshot_term: snapshot.term,
        entries,
    }
}

#[test]
#[ignore = "requires the evidence directory of a stopped clean M3 run"]
fn plan014_epoch_store() {
    let root = PathBuf::from(std::env::var_os("HYDRACACHE_M3_DIR").expect("set HYDRACACHE_M3_DIR"));
    assert!(root.is_absolute(), "use an absolute HYDRACACHE_M3_DIR");
    let members = stopped_clean_members(&root);
    let process_root = root.join("processes");
    let sources = members.map(|member| process_root.join(member).join("raft-log"));
    for (slot, source) in sources.iter().enumerate() {
        let mut files = fs::read_dir(source)
            .unwrap_or_else(|_| panic!("missing Raft log directory for M3 slot {slot}"));
        assert!(
            files
                .next()
                .transpose()
                .expect("read M3 Raft log directory")
                .is_some(),
            "empty Raft log directory for M3 slot {slot}"
        );
    }

    let output = root.join("epoch-store.json");
    assert!(!output.exists(), "epoch-store.json already exists");
    let copies = root.join("epoch-store-copies");
    fs::create_dir(&copies).expect("create a fresh M3 Raft log copy directory");
    let reports: Vec<_> = sources
        .iter()
        .enumerate()
        .map(|(slot, source)| {
            let copy = copies.join(format!("member-{slot}"));
            copy_member_fixture(source, &copy);
            read_store(slot, &copy)
        })
        .collect();

    let mut output = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(output)
        .expect("create the M3 Raft log report");
    serde_json::to_writer_pretty(&mut output, &reports).expect("write the M3 Raft log report");
    writeln!(output).expect("finish the M3 Raft log report");
    output.sync_all().expect("sync the M3 Raft log report");
}
