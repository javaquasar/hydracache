use super::*;
use hydracache::PartitionValuePrefix;
use hydracache_cluster_raft::{RaftLogStore, SledRaftLogStore};
use raft::{prelude::Entry, Storage};
use serde::Serialize;
use std::collections::BTreeSet;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum RaftCrash {
    RestartImmediately,
    ReplaceTail,
    CommittedBeforeApply,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
struct Position {
    term: u64,
    index: u64,
}

#[derive(Debug, PartialEq, Eq, Serialize)]
struct LogEntry {
    position: Position,
    kind: String,
    empty: bool,
    sha256: String,
    prefix: Option<PartitionValuePrefix>,
}

impl From<Entry> for LogEntry {
    fn from(entry: Entry) -> Self {
        // Only the normal value-prefix command is decoded. The hash identifies
        // the complete Raft payload, including the stable command id.
        let prefix = std::str::from_utf8(&entry.data)
            .ok()
            .and_then(|encoded| encoded.strip_prefix("v1|"))
            .and_then(|envelope| envelope.split_once('|'))
            .and_then(|(_, command)| command.strip_prefix("w10c-prefix|"))
            .map(|payload| serde_json::from_str(payload).expect("Raft value-prefix payload"));
        Self {
            position: Position {
                term: entry.term,
                index: entry.index,
            },
            kind: format!("{:?}", entry.get_entry_type()),
            empty: entry.data.is_empty(),
            sha256: sha256_hex(&entry.data),
            prefix,
        }
    }
}

#[derive(Debug, Serialize)]
struct DurableRaft {
    node: usize,
    term: u64,
    committed: u64,
    applied: u64,
    entries: Vec<LogEntry>,
}

impl DurableRaft {
    fn entry(&self, index: u64) -> &LogEntry {
        self.entries
            .iter()
            .find(|row| row.position.index == index)
            .expect("retained exact Raft index")
    }
}

fn read_raft(
    test: &mut Diagnostic,
    node: usize,
    partition: u32,
    original_index: Option<u64>,
) -> DurableRaft {
    assert!(test.cluster.daemons[node].0.try_wait().unwrap().is_some());
    let root = &test.cluster.spec.root;
    let scratch = tempfile::tempdir_in(root).unwrap();
    let path = scratch.path().join("raft-log");
    copy_member_fixture(
        &root.join(&test.cluster.spec.names[node]).join("raft-log"),
        &path,
    );
    let log = SledRaftLogStore::open(&path).unwrap();
    let hard_state = log.initial_state().unwrap().hard_state;
    let entries = log
        .retained_entries()
        .unwrap()
        .into_iter()
        .map(LogEntry::from)
        .filter(|row| {
            original_index == Some(row.position.index)
                || row
                    .prefix
                    .is_some_and(|prefix| prefix.partition.value() == partition)
        })
        .collect();
    DurableRaft {
        node,
        term: hard_state.term,
        committed: hard_state.commit,
        applied: log.applied_index().unwrap(),
        entries,
    }
}

fn prefix_fields(prefix: PartitionValuePrefix) -> String {
    format!(
        "{}\t{}\t{}\t{:02x?}",
        prefix.partition.value(),
        prefix.epoch.value(),
        prefix.version,
        prefix.digest
    )
}

fn prefix_at(trace: &str, stage: &str, prefix: PartitionValuePrefix) -> Vec<Position> {
    let prefix = prefix_fields(prefix);
    trace
        .lines()
        .filter_map(|line| {
            let (_, fields) = line.split_once(&format!("\t{stage}\t"))?;
            let (_, fields) = fields.split_once('\t')?;
            let position = fields.strip_prefix(&prefix)?.strip_prefix('\t')?;
            let (term, index) = position.split_once('\t')?;
            Some(Position {
                term: term.parse().unwrap(),
                index: index.parse().unwrap(),
            })
        })
        .collect()
}

#[derive(Debug, PartialEq, Eq, Serialize)]
struct Commit {
    raft_node: u64,
    position: Position,
    kind: String,
    empty: bool,
}

fn commit_at(trace: &str, index: u64) -> Option<Commit> {
    let mut entries = trace.lines().filter_map(|line| {
        let (_, fields) = line.split_once("\th2_raft_committed\t")?;
        let fields: Vec<_> = fields.split('\t').collect();
        let position = Position {
            term: fields[2].parse().unwrap(),
            index: fields[3].parse().unwrap(),
        };
        (position.index == index).then(|| Commit {
            raft_node: fields[1].parse().unwrap(),
            position,
            kind: fields[4].to_owned(),
            empty: fields[5].parse().unwrap(),
        })
    });
    let first = entries.next()?;
    assert!(
        entries.all(|entry| entry == first),
        "committed content changed at index {index}"
    );
    Some(first)
}

async fn replacement_quorum(test: &mut Diagnostic, old: Position) -> Vec<Commit> {
    let survivors: Vec<_> = (0..3).filter(|&node| node != test.owner).collect();
    let (authority, committed) = timeout(GUARD, async {
        loop {
            let mut views = Vec::new();
            for &node in &survivors {
                let address = test.cluster.spec.addresses[6 + node];
                let response = test
                    .http
                    .get(format!("http://{address}{ADMIN_CLUSTER_OVERVIEW_PATH}"))
                    .timeout(Duration::from_secs(1))
                    .send()
                    .await;
                let view = match response.and_then(reqwest::Response::error_for_status) {
                    Ok(response) => response.json::<Value>().await.ok().and_then(|body| {
                        serde_json::from_value::<imap_od7_read_refusal::Leader>(
                            body["leader"].clone(),
                        )
                        .ok()
                    }),
                    Err(_) => None,
                };
                views.push(view);
            }
            if let Some(view) = imap_od7_read_refusal::agreed_leader(&views) {
                let entries: Option<Vec<_>> = survivors
                    .iter()
                    .map(|&node| commit_at(&test.traces(node), old.index))
                    .collect();
                if let Some(entries) = entries {
                    assert!(view.term > old.term && view.epoch == test.epoch);
                    assert!(survivors
                        .iter()
                        .any(|&node| test.cluster.spec.names[node] == view.node_id));
                    assert!(entries.iter().all(|entry| entry.position.term == view.term));
                    assert_ne!(entries[0].raft_node, entries[1].raft_node);
                    assert_eq!(
                        (&entries[0].kind, entries[0].empty),
                        (&entries[1].kind, entries[1].empty)
                    );
                    break (view.clone(), entries);
                }
            }
            sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .expect("surviving voters committed the replacement before rejoin");
    assert!(test.cluster.daemons[test.owner]
        .0
        .try_wait()
        .unwrap()
        .is_some());
    test.mark(
        "replacement_quorum_before_restart",
        json!({"authority": authority, "entries": committed}),
    );
    committed
}

fn prove_before_retry(
    test: &Diagnostic,
    original: &LogEntry,
    forced: Option<&[Commit]>,
) -> Option<(bool, Vec<Commit>)> {
    let prefix = original.prefix.unwrap();
    let voters: Option<Vec<_>> = (0..3)
        .map(|node| commit_at(&test.trace_history(node), original.position.index))
        .collect();
    let voters = voters?;
    let final_position = voters[0].position;
    assert!(voters.iter().all(|row| row.position == final_position));
    assert_eq!(
        voters
            .iter()
            .map(|row| row.raft_node)
            .collect::<std::collections::BTreeSet<_>>()
            .len(),
        3
    );
    let retained = final_position == original.position;
    if let Some(forced) = forced {
        assert!(!retained && forced.iter().all(|row| row.position == final_position));
    }
    if retained {
        for node in 0..3 {
            let trace = test.trace_history(node);
            let committed = prefix_at(&trace, "h2_commit_entry", prefix);
            assert!(
                !committed.is_empty()
                    && committed
                        .iter()
                        .all(|position| *position == original.position)
            );
            let applied = prefix_at(&trace, "h2_apply_entry", prefix);
            if applied.is_empty() {
                return None;
            }
            assert_eq!(applied, [original.position]);
        }
    } else {
        assert!(final_position.term > original.position.term);
        for node in 0..3 {
            let trace = test.trace_history(node);
            assert!(prefix_at(&trace, "h2_commit_entry", prefix).is_empty());
            assert!(prefix_at(&trace, "h2_apply_entry", prefix).is_empty());
        }
    }
    Some((retained, voters))
}

pub(super) async fn raft_crash(test: &mut Diagnostic, mode: RaftCrash) {
    let before = agreed(&test.http, &test.cluster).await;
    let leader = test
        .cluster
        .spec
        .names
        .iter()
        .position(|name| *name == before.node_id)
        .unwrap();
    let committed = mode == RaftCrash::CommittedBeforeApply;
    test.owner = (leader + usize::from(committed)) % 3;
    test.backup = (test.owner + 1) % 3;
    let key = test
        .cluster
        .key_for(test.owner, Some(test.backup), "h2/raft-restart/");
    let p = partition(&key);
    let seed = test.write(&key, "raft-seed", b"prior").await;
    test.chain(seed).await;
    let prior = test.recovery_checkpoint(&key, 1, "before_crash").await;
    let stage = if committed {
        "h2_exit_committed"
    } else {
        "h2_exit_uncommitted"
    };
    fs::write(
        test.control(test.owner, "raft-exit"),
        format!("{stage}\t{p}\t2"),
    )
    .unwrap();
    let (writer, put) = test.put(&key, "raft-inflight", b"next", &[]).await;
    timeout(GUARD, async {
        loop {
            if let Some(status) = test.cluster.daemons[test.owner].0.try_wait().unwrap() {
                assert_eq!(status.code(), Some(86));
                break;
            }
            sleep(Duration::from_millis(1)).await;
        }
    })
    .await
    .expect("process exited at exact Raft prefix boundary");

    let cut = read_raft(test, test.owner, p, None);
    test.mark(
        "raft_crash_durable_cut",
        json!({"stage": stage, "session": writer, "raft": cut}),
    );
    let original = cut
        .entries
        .iter()
        .find(|row| row.prefix.is_some_and(|prefix| prefix.version == 2))
        .unwrap();
    let prefix = original.prefix.unwrap();
    let position = original.position;
    assert_eq!(
        (position.term, prefix.epoch.value(), prefix.previous),
        (before.term, before.epoch, prior.digest)
    );
    assert!(cut.applied < position.index);
    assert_eq!(cut.committed >= position.index, committed);
    let owner_trace = test.traces(test.owner);
    assert_eq!(prefix_at(&owner_trace, stage, prefix), [position]);
    assert!(prefix_at(&owner_trace, "h2_apply_entry", prefix).is_empty());
    test.mark(
        "raft_boundary_reached",
        json!({"stage": stage, "session": writer, "prefix": prefix, "position": position}),
    );
    let tuple = prefix_fields(prefix);
    for event in ["h2_owner_pending", "h2_owner_durable", "h2_exact_ack"] {
        let suffix = format!("\t{writer}\t{CORRELATION}\t{tuple}");
        assert_eq!(
            owner_trace
                .lines()
                .filter(|row| row.contains(&format!("\t{event}\t")) && row.ends_with(&suffix))
                .count(),
            1
        );
    }
    assert_eq!(
        test.traces(test.backup)
            .lines()
            .filter(|row| row.contains("\th2_backup_durable\t") && row.ends_with(&tuple))
            .count(),
        1
    );

    let replacement = if mode == RaftCrash::ReplaceTail {
        Some(replacement_quorum(test, position).await)
    } else {
        None
    };
    test.restart(test.owner).await;
    let recovered_epoch = test.epoch;
    assert!(recovered_epoch >= before.epoch);
    assert!(
        test.settle(writer, put).await.is_err(),
        "client received success from the stopped process"
    );
    let (retained, voters) = timeout(GUARD, async {
        loop {
            if let Some(retained) = prove_before_retry(test, original, replacement.as_deref()) {
                break retained;
            }
            sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .expect("every voter attested the exact committed entry before retry");
    assert!(!committed || retained);
    test.mark(
        "raft_fate_before_retry",
        json!({"stage": stage, "session": writer,
        "entry": original, "voters": voters, "fate": if retained { "retained" } else { "replaced" }}),
    );
    let observed = test
        .recovery_checkpoint(&key, if retained { 2 } else { 1 }, "before_retry")
        .await;
    assert_eq!(observed, if retained { prefix } else { prior });
    test.expect(&key, if retained { b"next" } else { b"prior" })
        .await;

    let stale = !retained && recovered_epoch > before.epoch;
    test.epoch = before.epoch;
    let (wrong, bad) = test.put(&key, "raft-inflight", b"changed", &[]).await;
    let wrong_result = test.settle(wrong, bad).await;
    if stale {
        unavailable(wrong_result);
        assert!(test.seen(test.owner, wrong, "h2_stale_mutation_unknown"));
        expect_unknown(test, &key).await;
        test.epoch = recovered_epoch;
    } else {
        assert_eq!(wrong_result.unwrap_err().code(), ErrorCode::Conflict);
    }
    assert!(!test.seen(test.owner, wrong, "h2_proposal_admitted"));
    let replay_id = if stale {
        "raft-recovered-current-epoch"
    } else {
        "raft-inflight"
    };
    let replay = test.write(&key, replay_id, b"next").await;
    assert_eq!(
        test.seen(test.owner, replay, "h2_proposal_admitted"),
        !retained
    );
    let second = test.write(&key, replay_id, b"next").await;
    assert!(!test.seen(test.owner, second, "h2_owner_pending"));
    assert!(!test.seen(test.owner, second, "h2_proposal_admitted"));
    if stale {
        test.epoch = before.epoch;
        expect_unknown(test, &key).await;
    }
    test.epoch = recovered_epoch;
    let final_prefix = test
        .recovery_checkpoint(&key, 2, "after_two_exact_retries")
        .await;
    if stale {
        assert_eq!(final_prefix.epoch.value(), recovered_epoch);
        assert_eq!(final_prefix.previous, prior.digest);
    } else {
        assert_eq!(final_prefix, prefix);
    }
    test.expect(&key, b"next").await;
    for node in 0..3 {
        test.wait("all voters applied the certified prefix", || {
            prefix_at(&test.trace_history(node), "h2_apply_entry", final_prefix).len() == 1
        })
        .await;
    }
    test.stop();
    let final_logs: Vec<_> = (0..3)
        .map(|node| read_raft(test, node, p, Some(position.index)))
        .collect();
    test.mark("raft_reopened_journals", json!(final_logs));
    let final_entry = final_logs[0].entry(position.index);
    for witness in voters {
        assert_eq!(
            (witness.position, witness.kind.as_str(), witness.empty),
            (
                final_entry.position,
                final_entry.kind.as_str(),
                final_entry.empty
            )
        );
    }
    for cut in &final_logs {
        let row = cut.entry(position.index);
        assert_eq!(row, final_entry);
        assert!(position.index <= cut.applied && position.index <= cut.committed);
        if retained {
            assert_eq!(row, original);
        } else {
            assert!(row.position.term > position.term);
            assert_ne!(row.sha256, original.sha256);
            assert_ne!(row.prefix, Some(prefix));
        }
        let trace = test.trace_history(cut.node);
        if stale {
            assert!(prefix_at(&trace, "h2_commit_entry", prefix).is_empty());
            assert!(prefix_at(&trace, "h2_apply_entry", prefix).is_empty());
        }
        let applications = prefix_at(&trace, "h2_apply_entry", final_prefix);
        assert_eq!(applications.len(), 1);
        let approved = cut.entry(applications[0].index);
        assert_eq!(approved.position, applications[0]);
        assert_eq!(approved.prefix, Some(final_prefix));
        assert!(approved.position.index <= cut.applied && approved.position.index <= cut.committed);
        let certified: Vec<_> = cut.entries.iter().filter_map(|row| row.prefix).collect();
        assert_eq!(certified, [prior, final_prefix]);
    }
    test.mark("raft_crash_reconciled", json!({"stage": stage, "session": writer, "retained": retained,
        "entry": original, "resolved_entry": final_entry, "exact_retry": replay, "second_exact_retry": second,
        "epoch_changed": recovered_epoch != before.epoch, "retry_operation_id": replay_id, "final_prefix": final_prefix}));
}

async fn expect_unknown(test: &mut Diagnostic, key: &Bytes) {
    let (session, put) = test.put(key, "raft-inflight", b"next", &[]).await;
    unavailable(test.settle(session, put).await);
    assert!(test.seen(test.owner, session, "h2_stale_mutation_unknown"));
    assert!(!test.seen(test.owner, session, "h2_proposal_admitted"));
}

pub(super) fn reconcile_journals(test: &mut Diagnostic) {
    let rows = test.events.lock().unwrap().clone();
    for (&partition, &(prefix, slots)) in &test.checkpoints {
        assert_ne!(slots[0], slots[1]);
        let attempts: Vec<_> = rows
            .iter()
            .filter(|row| row["event"] == "put_start" && row["partition"] == partition)
            .collect();
        let identities: Vec<_> = attempts
            .iter()
            .map(|row| row["wire_id"].as_str().unwrap().to_owned())
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect();
        let copies = slots.map(|node| {
            assert!(test.cluster.daemons[node].0.try_wait().unwrap().is_some());
            let root = &test.cluster.spec.root;
            let scratch = tempfile::tempdir_in(root).unwrap();
            let path = scratch.path().join("imap-hc2");
            copy_member_fixture(
                &root.join(&test.cluster.spec.names[node]).join("imap-hc2"),
                &path,
            );
            hydracache_server::od7_read_closed_journal(
                &path,
                &fixture_imap_scope(),
                prefix,
                &identities,
            )
            .unwrap()
        });
        test.mark(
            "value_reopened_journals",
            json!({"partition": partition, "slots": slots, "copies": copies}),
        );
        assert_eq!(copies[0], copies[1]);
        let effects = copies[0]["effects"].as_array().unwrap();
        let latest_start = attempts
            .iter()
            .map(|row| row["unix_ns"].as_u64().unwrap())
            .max()
            .unwrap();
        let mut versions = BTreeSet::new();
        let mut latest = BTreeMap::<_, (u64, &Value)>::new();
        for effect in effects {
            let matches = |attempt: &Value| {
                attempt["wire_id"] == effect["wire_id"]
                    && attempt["key"] == effect["key"]
                    && attempt["value"] == effect["value"]
            };
            assert!(
                attempts.iter().any(|attempt| matches(attempt)),
                "unexplained certified effect: {effect}"
            );
            let certificate: PartitionValuePrefix =
                serde_json::from_value(effect["prefix"].clone()).unwrap();
            assert_eq!(certificate.partition, prefix.partition);
            assert!(
                versions.insert(certificate.version),
                "duplicate certified version: {effect}"
            );
            let key = effect["key"].as_str().unwrap();
            let prior = latest.entry(key).or_insert((0, effect));
            if prior.0 < certificate.version {
                *prior = (certificate.version, effect);
            }
        }
        assert!(
            versions.into_iter().eq(1..=prefix.version),
            "certified history has a gap"
        );
        for attempt in attempts {
            let succeeded = rows.iter().any(|row| {
                row["event"] == "put_result"
                    && row["session"] == attempt["session"]
                    && row["success"] == true
            });
            if succeeded {
                let effects_for_attempt = effects
                    .iter()
                    .filter(|effect| {
                        effect["wire_id"] == attempt["wire_id"]
                            && effect["key"] == attempt["key"]
                            && effect["value"] == attempt["value"]
                    })
                    .count();
                assert_eq!(
                    effects_for_attempt, 1,
                    "missing or duplicate confirmed effect: {attempt}"
                );
            }
        }
        for (key, (_, effect)) in latest {
            let get = rows
                .iter()
                .rfind(|row| {
                    row["event"] == "get_result"
                        && row["key"] == key
                        && row["unix_ns"].as_u64().unwrap() > latest_start
                })
                .expect("independent GET after the last PUT attempt");
            assert_eq!(
                get["value"], effect["value"],
                "GET returned a value not explained by the journal"
            );
        }
        test.mark(
            "value_history_confirmed",
            json!({"partition": partition, "effects": effects}),
        );
    }
}
