//! Read only disposable copies. See the accompanying replay instructions.
use hydracache::{PartitionValuePrefix, PrimaryRebalanceCommand};
use hydracache_cluster_raft::SledRaftLogStore;
use raft::storage::GetEntriesContext;
use raft::Storage;
use std::path::PathBuf;

#[test]
fn archived_votes() {
    let root = PathBuf::from(std::env::var_os("PLAN008_COLD").expect("isolated input required"));
    for case in ["r0", "r1a", "r2a", "r1b", "r2b"] {
        let dir = root.join(case);
        let voters = std::fs::read_to_string(dir.join("voters"))
            .unwrap()
            .split_whitespace()
            .map(|s| s.parse::<u64>().unwrap())
            .collect::<Vec<_>>();
        assert_eq!(voters.len(), 3);
        let rows = std::fs::read_to_string(dir.join("refusals")).unwrap();
        let mut reference = None;
        for slot in 0..3 {
            let path = dir.join(slot.to_string());
            assert!(path.join("db").is_file() && path.join("conf").is_file());
            let store = SledRaftLogStore::open(path).unwrap();
            let state = store.initial_state().unwrap();
            let hard = state.hard_state;
            let vote = voters.iter().position(|v| *v == hard.vote);
            let known = state.conf_state.voters.iter().all(|v| voters.contains(v));
            assert!(known && hard.commit <= store.last_index().unwrap());
            assert_eq!((hard.term, vote), (1, Some(1)));
            let mut observed = vec![];
            for row in rows.lines() {
                let mut fields = row.split_whitespace();
                let owner: usize = fields.next().unwrap().parse().unwrap();
                let partition: u32 = fields.next().unwrap().parse().unwrap();
                let applied: u64 = fields.next().unwrap().parse().unwrap();
                let digest = fields.next().unwrap();
                assert!(applied <= hard.commit && store.first_index().unwrap() == 1);
                let entries = store
                    .entries(1, applied + 1, None, GetEntriesContext::empty(false))
                    .unwrap();
                assert_eq!(entries.len() as u64, applied);
                let mut prior = None;
                let mut exact = None;
                let mut wave = None;
                let mut other = 0;
                for (offset, e) in entries.iter().enumerate() {
                    assert_eq!((e.index, e.term), (offset as u64 + 1, 1));
                    let text = std::str::from_utf8(&e.data).unwrap_or_default();
                    if let Some((_, json)) = text.split_once("|w10c-prefix|") {
                        let p: PartitionValuePrefix = serde_json::from_str(json).unwrap();
                        if p.partition.value() as u64 != u64::from(partition) {
                            continue;
                        }
                        assert_eq!(p.epoch.value(), 3);
                        match p.version {
                            1 => {
                                assert!(prior.replace(p.digest).is_none());
                            }
                            2 => {
                                assert_eq!(prior, Some(p.previous));
                                assert_eq!(
                                    p.digest
                                        .iter()
                                        .map(|b| format!("{b:02x}"))
                                        .collect::<String>(),
                                    digest
                                );
                                assert!(exact.replace(e.index).is_none());
                            }
                            _ => panic!("unexpected version"),
                        }
                    } else if let Some((_, json)) = text.split_once("|w10f-primary-wave|") {
                        let c: PrimaryRebalanceCommand = serde_json::from_str(json).unwrap();
                        if let PrimaryRebalanceCommand::Start { id, tasks, .. } = c {
                            assert_eq!(id.value(), 4);
                            assert!(tasks
                                .iter()
                                .all(|t| t.partition.value() as u64 != u64::from(partition)));
                            assert!(wave.replace(e.index).is_none());
                        } else if exact.is_some() {
                            other += 1;
                        }
                    } else if exact.is_some() {
                        other += 1;
                    }
                }
                let (put, change) = (exact.unwrap(), wave.unwrap());
                assert!(put < change);
                observed.push((owner, partition, put, change, applied, other));
                if slot == owner {
                    eprintln!("PLAN008 refusal={case} owner={owner} leader={} partition={partition} put={put} wave={change} observed={applied} other={other}",owner==1);
                }
            }
            assert_eq!(&observed, reference.get_or_insert_with(|| observed.clone()));
            eprintln!("PLAN008 case={case} slot={slot} term={} vote_slot={vote:?} commit={} voters={} first={} last={}",
                hard.term, hard.commit, state.conf_state.voters.len(),
                store.first_index().unwrap(), store.last_index().unwrap());
        }
    }
}
