use super::*;

const RUN: &str = "plan027-6b-offline";
const NODES: [u64; 3] = [41, 52, 63];

struct Fixture {
    epochs: Vec<ServerRow<Value>>,
    effects: Vec<ServerRow<Value>>,
    partitions: Vec<PartitionHistory>,
    puts: Vec<PutBounds>,
}

impl Fixture {
    fn new() -> Self {
        let mut fixture = Self {
            epochs: vec![],
            effects: vec![],
            partitions: vec![],
            puts: vec![],
        };
        for (slot, node) in (0..3).zip(NODES) {
            for index in 1..=3 {
                fixture.epochs.push(row(
                    slot,
                    index,
                    json!({
                        "run":RUN, "event":"apply", "node":node, "index":index, "entry_term":1,
                        "hash":hash(index), "epoch":5, "before":5,
                        "config":if index == 3 {3} else {0},
                        "kind":if index == 3 {"conf"} else {"empty"},
                        "result":if index == 3 {"config"} else {"empty"}
                    }),
                ));
            }
        }
        let seed = Prefix {
            partition: 10,
            epoch: 5,
            version: 1,
            previous: [0; 32],
            digest: [1; 32],
        };
        let other = Prefix {
            partition: 20,
            ..seed
        };
        fixture.push_prefix(4, seed, None, Some(seed), "unchanged", "effective");
        fixture.push_prefix(5, other, None, Some(other), "unchanged", "effective");
        let mut previous = seed;
        for version in 2..=21 {
            let epoch = if version < 4 { 5 } else { 6 };
            let index = if version < 4 {
                4 + version
            } else {
                6 + version
            };
            if version == 4 {
                for member_slot in 0..3 {
                    fixture.epochs.extend([
                        row(member_slot, 8, json!({
                            "run":RUN, "event":"apply", "node":NODES[usize::from(member_slot)],
                            "index":8, "hash":hash(8), "term":8, "leader":41, "entry_term":2,
                            "epoch":6, "before":5, "config":3, "kind":"promote", "result":"changed"
                        })),
                        row(member_slot, 9, json!({
                            "run":RUN, "event":"apply", "node":NODES[usize::from(member_slot)],
                            "index":9, "hash":hash(9), "term":8, "leader":41, "entry_term":2,
                            "epoch":6, "before":6, "config":9, "kind":"conf", "result":"config"
                        })),
                    ]);
                }
            }
            let prefix = Prefix {
                version,
                epoch,
                previous: previous.digest,
                digest: [u8::try_from(version).unwrap(); 32],
                ..seed
            };
            fixture.push_prefix(
                index,
                prefix,
                Some(previous),
                Some(prefix),
                "unchanged",
                "effective",
            );
            fixture.puts.push(PutBounds {
                prefix,
                member_slot: 1,
                line: index as usize * 3 + 2,
                proof: index - 1,
                decision: index,
            });
            previous = prefix;
        }
        let terminal = previous;
        fixture.push_prefix(
            28,
            seed,
            Some(terminal),
            Some(terminal),
            "duplicate",
            "duplicate",
        );
        let stale = Prefix {
            epoch: 5,
            version: 22,
            previous: terminal.digest,
            digest: [22; 32],
            ..seed
        };
        fixture.push_prefix(
            29,
            stale,
            Some(terminal),
            Some(terminal),
            "unchanged",
            "ineffective",
        );
        fixture.push_prefix(
            30,
            terminal,
            Some(terminal),
            Some(terminal),
            "duplicate",
            "duplicate",
        );
        for rows in [&mut fixture.epochs, &mut fixture.effects] {
            rows.retain(|row| row.member_slot != 0 || row.line <= 9 * 3 + 1);
            rows.sort_by_key(|row| (row.member_slot, row.line));
        }
        fixture.partitions = vec![
            PartitionHistory {
                seed,
                terminal: Some(terminal),
            },
            PartitionHistory {
                seed: other,
                terminal: Some(other),
            },
        ];
        fixture
    }

    fn push_prefix(
        &mut self,
        index: u64,
        proposal: Prefix,
        before: Option<Prefix>,
        after: Option<Prefix>,
        epoch_result: &str,
        effect_result: &str,
    ) {
        for (member_slot, node) in (0..3).zip(NODES) {
            let (entry_term, epoch, configuration) = if index < 8 { (1, 5, 3) } else { (2, 6, 9) };
            let hash_index = match index {
                28 => 4,
                _ => index,
            };
            self.epochs.push(row(
                member_slot,
                index,
                json!({
                    "run":RUN, "event":"apply", "node":node, "index":index, "entry_term":entry_term,
                    "term":3 + member_slot, "leader":node, "hash":hash(hash_index), "epoch":epoch,
                    "before":epoch, "config":configuration, "kind":"prefix", "result":epoch_result
                }),
            ));
            self.effects.push(ServerRow {
                member_slot,
                line: index as usize * 3,
                record: json!({"run":RUN, "event":"effect", "data":{
                    "node":node, "index":index, "entry_term":entry_term, "entry_sha256":hash(hash_index),
                    "term":3 + member_slot, "leader":node, "epoch_before":epoch, "epoch_after":epoch,
                    "configuration_index":configuration, "proposal":proposal, "before":before,
                    "after":after, "result":effect_result
                }}),
            });
        }
    }

    fn verify(&self) -> Result<Value, Value> {
        validate(
            HistoryProfile::V1,
            HistoryInput {
                run: RUN,
                nodes: NODES,
                partitions: &self.partitions,
                successful_puts: &self.puts,
            },
            &self.epochs,
            &self.effects,
            &[],
        )
    }

    fn rejects(&self, reason: &str) {
        let error = self.verify().expect_err(reason);
        assert_eq!(error["error"], reason, "{error}");
    }

    fn change_effect(&mut self, slot: u8, index: u64, change: impl FnOnce(&mut Value)) {
        let row = self
            .effects
            .iter_mut()
            .find(|row| row.member_slot == slot && row.record["data"]["index"] == index)
            .unwrap();
        change(&mut row.record["data"]);
    }

    fn change_epoch(&mut self, slot: u8, index: u64, change: impl FnOnce(&mut Value)) {
        let row = self
            .epochs
            .iter_mut()
            .find(|row| row.member_slot == slot && row.record["index"] == index)
            .unwrap();
        change(&mut row.record);
    }
}

fn hash(index: u64) -> String {
    format!("{index:064x}")
}

fn row(member_slot: u8, index: u64, record: Value) -> ServerRow<Value> {
    ServerRow {
        member_slot,
        line: index as usize * 3 + 1,
        record,
    }
}

#[test]
fn full_history_keeps_twenty_one_versions_and_physical_repeats() {
    let report = Fixture::new().verify().unwrap();
    assert_eq!(report["effective_entries"], 22);
    assert_eq!(report["duplicate_entries"], 2);
    assert_eq!(report["ineffective_entries"], 1);
    assert_eq!(report["applied_through"], json!([9, 30, 30]));
    assert_eq!(
        report["prefix_entries"][0]["members"][0],
        json!({
            "member_slot":0, "node":41, "effect_line":12, "epoch_line":13
        })
    );
    assert_eq!(report["prefix_entries"][22]["index"], 28);
}

#[test]
fn replica_result_must_agree() {
    let mut fixture = Fixture::new();
    fixture.change_effect(2, 10, |data| data["result"] = json!("duplicate"));
    fixture.rejects("history_replica_effect_mismatch");
}

#[test]
fn prefix_apply_epochs_must_agree() {
    for field in ["epoch_before", "epoch_after"] {
        let mut fixture = Fixture::new();
        fixture.change_effect(2, 10, |data| data[field] = json!(5));
        fixture.rejects("history_epoch_effect_cut_mismatch");
    }
}

#[test]
fn seed_epoch_result_must_allow_effect() {
    let mut fixture = Fixture::new();
    for slot in 0..3 {
        fixture.change_epoch(slot, 4, |row| row["result"] = json!("duplicate"));
    }
    fixture.rejects("history_invalid_prefix_epoch_result");
}

#[test]
fn missing_effect_is_rejected() {
    let mut fixture = Fixture::new();
    fixture
        .effects
        .retain(|row| row.member_slot != 2 || row.record["data"]["index"] != 10);
    fixture.rejects("history_missing_put_raft_effect");
}

#[test]
fn orphan_effect_is_rejected() {
    let mut fixture = Fixture::new();
    for slot in 1..3 {
        fixture.change_epoch(slot, 10, |row| {
            row["kind"] = json!("empty");
            row["result"] = json!("empty");
        });
    }
    fixture.rejects("history_effect_without_prefix_apply");
}

#[test]
fn seed_precedes_dependent_put() {
    let mut fixture = Fixture::new();
    for slot in 0..3 {
        // Swap the seed and first write payloads, keeping the index and its apply row.
        let first = fixture
            .effects
            .iter()
            .find(|row| row.member_slot == slot && row.record["data"]["index"] == 6)
            .unwrap()
            .record["data"]
            .clone();
        let seed = fixture
            .effects
            .iter()
            .find(|row| row.member_slot == slot && row.record["data"]["index"] == 4)
            .unwrap()
            .record["data"]
            .clone();
        for (index, replacement) in [(4, first), (6, seed)] {
            fixture.change_effect(slot, index, |data| {
                for field in ["proposal", "before", "after"] {
                    data[field] = replacement[field].clone();
                }
            });
        }
    }
    fixture.rejects("history_transition_before_seed");
}

#[test]
fn direct_success_needs_effect_before_cut() {
    let mut fixture = Fixture::new();
    fixture.puts[0].decision -= 1;
    fixture.rejects("history_effect_after_put_decision");
}

#[test]
fn successful_put_needs_effect_after_execution_proof() {
    let mut fixture = Fixture::new();
    fixture.puts[0].proof += 1;
    fixture.rejects("history_effect_before_put_proof");
}

#[test]
fn terms_must_not_regress() {
    let mut fixture = Fixture::new();
    for slot in 1..3 {
        fixture.change_epoch(slot, 10, |row| row["entry_term"] = json!(1));
        fixture.change_effect(slot, 10, |data| data["entry_term"] = json!(1));
    }
    fixture.rejects("history_entry_term_regression");
}

#[test]
fn intermediate_apply_cannot_be_removed_from_all_members() {
    let mut fixture = Fixture::new();
    fixture.epochs.retain(|row| row.record["index"] != 15);
    fixture
        .effects
        .retain(|row| row.record["data"]["index"] != 15);
    fixture.rejects("history_apply_index_gap");
}

#[test]
fn full_prior_certificate_must_agree_with_chain() {
    let mut fixture = Fixture::new();
    for slot in 1..3 {
        fixture.change_effect(slot, 10, |data| data["before"]["epoch"] = json!(4));
    }
    fixture.rejects("history_predecessor_mismatch");
}

#[test]
fn previous_digest_and_next_version_must_match() {
    for (field, replacement) in [("previous", json!(vec![77_u8; 32])), ("version", json!(5))] {
        let mut fixture = Fixture::new();
        for slot in 1..3 {
            fixture.change_effect(slot, 10, |data| {
                data["proposal"][field] = replacement.clone();
                data["after"][field] = replacement.clone();
            });
        }
        fixture.rejects("history_invalid_prefix_successor");
    }
}

#[test]
fn an_eligible_write_cannot_be_labelled_ineffective() {
    let mut fixture = Fixture::new();
    for slot in 1..3 {
        fixture.change_effect(slot, 10, |data| {
            data["after"] = data["before"].clone();
            data["result"] = json!("ineffective");
        });
    }
    fixture.rejects("history_invalid_prefix_transition");
}

#[test]
fn epoch_duplicate_cannot_be_labelled_ineffective() {
    let mut fixture = Fixture::new();
    for slot in 1..3 {
        fixture.change_effect(slot, 28, |data| data["result"] = json!("ineffective"));
    }
    fixture.rejects("history_invalid_put_raft_result");
}

#[test]
fn both_survivors_must_reach_final_certificate() {
    let mut fixture = Fixture::new();
    fixture
        .epochs
        .retain(|row| row.member_slot != 2 || row.record["index"].as_u64().unwrap() < 27);
    fixture
        .effects
        .retain(|row| row.member_slot != 2 || row.record["data"]["index"].as_u64().unwrap() < 27);
    fixture.rejects("history_survivor_missing_terminal");
}

#[test]
fn apply_and_configuration_cuts_must_be_continuous() {
    let mut fixture = Fixture::new();
    for slot in 0..3 {
        fixture.change_epoch(slot, 7, |row| row["config"] = json!(6));
        fixture.change_effect(slot, 7, |data| data["configuration_index"] = json!(6));
    }
    fixture.rejects("history_invalid_configuration_transition");
}

#[test]
fn all_members_belong_to_the_registered_run_and_roster() {
    for (field, value) in [("run", json!("foreign")), ("node", json!(99))] {
        let mut fixture = Fixture::new();
        fixture.change_epoch(2, 10, |row| row[field] = value);
        fixture.rejects(if field == "run" {
            "history_run_mismatch"
        } else {
            "history_node_mismatch"
        });
    }
}

#[test]
fn epoch_duplicate_needs_a_prior_command() {
    let mut fixture = Fixture::new();
    for slot in 1..3 {
        fixture.change_epoch(slot, 29, |row| row["result"] = json!("duplicate"));
        fixture.change_effect(slot, 29, |data| data["result"] = json!("duplicate"));
    }
    fixture.rejects("history_inconsistent_duplicate_command");
}

#[test]
fn application_epoch_must_allow_the_proposed_transition() {
    let mut fixture = Fixture::new();
    for slot in 1..3 {
        fixture.change_effect(slot, 10, |data| {
            data["proposal"]["epoch"] = json!(7);
            data["after"]["epoch"] = json!(7);
        });
    }
    fixture.rejects("history_prefix_epoch_forbidden");
}

#[test]
fn member_logs_cannot_be_empty_or_start_after_their_seed() {
    let mut fixture = Fixture::new();
    fixture
        .epochs
        .retain(|row| row.member_slot != 0 || row.record["index"].as_u64().unwrap() >= 8);
    fixture.effects.retain(|row| row.member_slot != 0);
    fixture.rejects("history_apply_index_gap");

    fixture.epochs.retain(|row| row.member_slot != 0);
    fixture.rejects("history_member_missing_applies");
}

#[test]
fn effect_and_apply_must_identify_the_same_entry() {
    let mut fixture = Fixture::new();
    fixture.change_effect(2, 10, |data| data["entry_sha256"] = json!(hash(99)));
    fixture.rejects("history_epoch_effect_entry_mismatch");
}

#[test]
fn epoch_state_must_continue_between_applies() {
    let mut fixture = Fixture::new();
    for slot in 1..3 {
        fixture.change_epoch(slot, 10, |row| {
            row["before"] = json!(7);
            row["epoch"] = json!(7);
        });
        fixture.change_effect(slot, 10, |data| {
            data["epoch_before"] = json!(7);
            data["epoch_after"] = json!(7);
        });
    }
    fixture.rejects("history_epoch_discontinuity");
}

#[test]
fn effect_must_be_written_at_its_apply() {
    let mut fixture = Fixture::new();
    fixture
        .effects
        .iter_mut()
        .find(|row| row.member_slot == 2 && row.record["data"]["index"] == 10)
        .unwrap()
        .line = 32;
    fixture.rejects("history_effect_log_order");
}

fn check_stopped_logs(
    input: &HistoryInput<'_>,
    epochs: &[ServerRow<Value>],
    stores: &[super::super::epoch_store::StoreReport],
) -> Result<(), Value> {
    index_applies(input, epochs)?.check_stores(stores, HistoryProfile::V1)
}

#[test]
fn plan027_6e_checks_every_stopped_store_and_its_committed_tail() {
    use super::super::epoch_store::{EntryReport, StoreReport};

    let fixture = Fixture::new();
    let input = || HistoryInput {
        run: RUN,
        nodes: NODES,
        partitions: &fixture.partitions,
        successful_puts: &fixture.puts,
    };
    let indexed = index_applies(&input(), &fixture.epochs).unwrap();
    let mut stores: Vec<_> = (0..3)
        .map(|slot| {
            let applied = indexed.tails[slot];
            let entries = (1..=applied)
                .map(|index| {
                    let row = &indexed.applies[&indexed.canonical[&index]].data;
                    EntryReport {
                        index,
                        term: row.entry.entry_term,
                        hash: super::super::super::hex_digest(&row.entry.entry_sha256),
                        entry_type: if row.kind == Kind::Conf {
                            "EntryConfChange"
                        } else {
                            "EntryNormal"
                        }
                        .into(),
                    }
                })
                .collect();
            StoreReport {
                slot,
                applied,
                commit: applied,
                snapshot_index: 0,
                snapshot_term: 0,
                entries,
            }
        })
        .collect();
    assert_eq!(
        validate(
            HistoryProfile::V2,
            input(),
            &fixture.epochs,
            &fixture.effects,
            &stores[..2]
        )
        .unwrap_err()["error"],
        "history_missing_stopped_members"
    );
    validate(
        HistoryProfile::V2,
        input(),
        &fixture.epochs,
        &fixture.effects,
        &stores,
    )
    .unwrap();
    // The member exited after it printed its last apply and before it saved it.
    stores[0].applied -= 1;
    let report = validate(
        HistoryProfile::V2,
        input(),
        &fixture.epochs,
        &fixture.effects,
        &stores,
    )
    .unwrap();
    assert_eq!(
        report["applied_lag"],
        json!([{"member_slot":0, "saved":stores[0].applied}])
    );
    let boundary = |stores: &[StoreReport], profile| {
        indexed.check_stores(stores, profile).unwrap_err()["error"].clone()
    };
    assert_eq!(
        boundary(&stores, HistoryProfile::V1),
        "history_stopped_apply_boundary_mismatch"
    );
    stores[0].applied -= 1;
    assert_eq!(
        boundary(&stores, HistoryProfile::V2),
        "history_stopped_apply_boundary_mismatch"
    );
    stores[0].applied += 1;
    stores[0].commit -= 1;
    assert_eq!(
        boundary(&stores, HistoryProfile::V2),
        "history_stopped_apply_boundary_mismatch"
    );
    stores[0].applied += 2;
    stores[0].commit += 2;
    assert_eq!(
        boundary(&stores, HistoryProfile::V2),
        "history_stopped_apply_boundary_mismatch"
    );
    stores[0].applied -= 1;
    stores[0].commit -= 1;
    let tail = &mut stores[2];
    let index = tail.applied + 1;
    let term = tail.entries.last().unwrap().term;
    tail.entries.push(EntryReport {
        index: index + 1,
        term,
        hash: hash(index + 1),
        entry_type: "EntryNormal".into(),
    });
    assert_eq!(
        indexed
            .check_stores(&stores, HistoryProfile::V2)
            .unwrap_err()["error"],
        "history_stopped_tail_index_gap"
    );
    stores[2].entries.last_mut().unwrap().index = index;
    indexed.check_stores(&stores, HistoryProfile::V2).unwrap();
    // Two members can hold different uncommitted entries only in different terms.
    let boundary = stores[1].entries.last().unwrap().index + 1;
    assert_eq!(boundary, index);
    stores[1].entries.push(EntryReport {
        index,
        term: term + 1,
        hash: hash(index),
        entry_type: "EntryNormal".into(),
    });
    indexed.check_stores(&stores, HistoryProfile::V2).unwrap();
    stores[1].entries.last_mut().unwrap().term = term;
    assert_eq!(
        indexed
            .check_stores(&stores, HistoryProfile::V2)
            .unwrap_err()["error"],
        "history_stopped_tail_entry_conflict"
    );
    let other = stores[1].entries.last_mut().unwrap();
    other.hash = hash(index + 1);
    indexed.check_stores(&stores, HistoryProfile::V2).unwrap();
    stores[1].entries.last_mut().unwrap().entry_type = "EntryConfChange".into();
    assert_eq!(
        indexed
            .check_stores(&stores, HistoryProfile::V2)
            .unwrap_err()["error"],
        "history_stopped_tail_entry_conflict"
    );
    stores[1].entries.pop();
    stores[2].entries.last_mut().unwrap().term = term - 1;
    assert_eq!(
        indexed
            .check_stores(&stores, HistoryProfile::V2)
            .unwrap_err()["error"],
        "history_stopped_tail_term_regressed"
    );
    stores[2].entries.pop();
    stores[2].entries.remove(6);
    assert_eq!(
        validate(
            HistoryProfile::V2,
            input(),
            &fixture.epochs,
            &fixture.effects,
            &stores
        )
        .unwrap_err()["error"],
        "history_stopped_commit_entry_missing"
    );
}

#[test]
fn stopped_store_proves_tail_and_entry_identity() {
    use super::super::epoch_store::{EntryReport, StoreReport};

    let fixture = Fixture::new();
    let input = HistoryInput {
        run: RUN,
        nodes: NODES,
        partitions: &fixture.partitions,
        successful_puts: &fixture.puts,
    };
    let mut stores = [9, 30, 30]
        .into_iter()
        .enumerate()
        .map(|(slot, applied)| StoreReport {
            slot,
            applied,
            commit: applied,
            snapshot_index: 3,
            snapshot_term: 1,
            entries: vec![],
        })
        .collect::<Vec<_>>();
    stores[0].entries.push(EntryReport {
        index: 6,
        term: 1,
        hash: hash(6),
        entry_type: "EntryNormal".into(),
    });
    check_stopped_logs(&input, &fixture.epochs, &stores).unwrap();
    stores[0].entries[0].hash = hash(99);
    assert_eq!(
        check_stopped_logs(&input, &fixture.epochs, &stores).unwrap_err()["error"],
        "history_stopped_entry_mismatch"
    );
    stores[0].entries[0].hash = hash(6);
    stores[0].applied += 1;
    stores[0].commit += 1;
    assert_eq!(
        check_stopped_logs(&input, &fixture.epochs, &stores).unwrap_err()["error"],
        "history_stopped_apply_boundary_mismatch"
    );
}

#[test]
fn review1_recomputes_repeat_with_different_entry_bytes() {
    let mut fixture = Fixture::new();
    fixture.verify().unwrap();
    for slot in 1..3 {
        fixture.change_epoch(slot, 30, |row| row["result"] = json!("unchanged"));
    }
    fixture.rejects("history_inconsistent_duplicate_command");
}

fn review1_check_departure(fixture: &Fixture, snapshot_term: u64) -> Result<(), Value> {
    use super::super::epoch_store::StoreReport;
    check_stopped_logs(
        &HistoryInput {
            run: RUN,
            nodes: NODES,
            partitions: &fixture.partitions,
            successful_puts: &fixture.puts,
        },
        &fixture.epochs,
        &[StoreReport {
            slot: 0,
            applied: 9,
            commit: 9,
            snapshot_index: 3,
            snapshot_term,
            entries: vec![],
        }],
    )
}

#[test]
fn review1_rejects_truncated_first_applies_even_before_seed() {
    let mut fixture = Fixture::new();
    review1_check_departure(&fixture, 1).unwrap();
    fixture
        .epochs
        .retain(|row| row.member_slot != 0 || row.record["index"] != 1);
    assert_eq!(
        review1_check_departure(&fixture, 1).unwrap_err()["error"],
        "history_apply_index_gap"
    );
}

#[test]
fn review1_distinguishes_logged_tail_from_verified_departure() {
    let mut fixture = Fixture::new();
    review1_check_departure(&fixture, 1).unwrap();
    assert_eq!(
        fixture.verify().unwrap()["departing_boundary_verified"],
        false
    );
    fixture
        .epochs
        .retain(|row| row.member_slot != 0 || row.line < 21);
    fixture
        .effects
        .retain(|row| row.member_slot != 0 || row.line < 21);
    assert_eq!(
        fixture.verify().unwrap()["departing_boundary_verified"],
        false
    );
    assert_eq!(
        review1_check_departure(&fixture, 1).unwrap_err()["error"],
        "history_stopped_apply_boundary_mismatch"
    );
}

#[test]
fn review1_checks_snapshot_term_against_apply_history() {
    let fixture = Fixture::new();
    review1_check_departure(&fixture, 1).unwrap();
    assert_eq!(
        review1_check_departure(&fixture, 2).unwrap_err()["error"],
        "history_stopped_snapshot_term_mismatch"
    );
}

fn snapshot_between_applies() -> Fixture {
    let mut fixture = Fixture::new();
    fixture
        .epochs
        .retain(|row| row.member_slot != 2 || !matches!(row.record["index"].as_u64(), Some(7 | 8)));
    fixture
        .effects
        .retain(|row| row.member_slot != 2 || row.record["data"]["index"] != 7);
    fixture.epochs.push(row(
        2,
        8,
        json!({
            "run":RUN, "event":"snapshot", "node":NODES[2], "index":8, "entry_term":2,
            "hash":hash(99), "epoch":6, "config":8, "kind":"unknown", "result":"installed"
        }),
    ));
    fixture
        .epochs
        .sort_by_key(|row| (row.member_slot, row.line));
    fixture
}

#[test]
fn review1_accepts_snapshot_between_applies() {
    let report = snapshot_between_applies().verify().unwrap();
    assert_eq!(report["effective_entries"], 22);
    assert_eq!(report["terminal"][2], report["terminal"][1]);
}

fn snapshot_logs() -> tempfile::TempDir {
    use super::super::read_index_trace::redelivery_hashes;
    use std::fs;

    let mut fixture = snapshot_between_applies();
    let template = fixture.partitions[0].seed;
    fixture
        .epochs
        .retain(|row| matches!(row.record["index"].as_u64(), Some(1..=3 | 8 | 9)));
    fixture.effects.clear();
    fixture.partitions.clear();
    let keys = [
        b"copy".to_vec(),
        b"ranking".to_vec(),
        b"writer-1".to_vec(),
        b"writer-2".to_vec(),
    ];
    let locations = keys
        .each_ref()
        .map(|key| crate::fixture_imap_scope().locate(key.clone()).unwrap());
    for (index, (partition, _)) in (4..=7).zip(&locations) {
        let seed = Prefix {
            partition: partition.value(),
            ..template
        };
        fixture.push_prefix(index, seed, None, Some(seed), "unchanged", "effective");
        let (_, hash) = redelivery_hashes(seed);
        for slot in 0..3 {
            fixture.change_epoch(slot, index, |row| row["hash"] = json!(hash));
            fixture.change_effect(slot, index, |data| data["entry_sha256"] = json!(hash));
        }
        fixture.partitions.push(PartitionHistory {
            seed,
            terminal: Some(seed),
        });
    }
    fixture
        .epochs
        .retain(|row| row.member_slot != 2 || row.record["index"] != 7);
    fixture
        .effects
        .retain(|row| row.member_slot != 2 || row.record["data"]["index"] != 7);
    fixture
        .epochs
        .sort_by_key(|row| (row.member_slot, row.line));
    let directory = tempfile::tempdir().unwrap();
    let root = directory.path();
    let processes = root.join("processes");
    let members = ["member-0", "member-1", "member-2"];
    let checkpoint = |prefix| json!({"digests":[{"prefix":prefix},{"prefix":prefix}]});
    let seed = |index: usize| {
        let prefix = fixture.partitions[index].seed;
        json!({"partition":prefix.partition,"checkpoint":checkpoint(prefix),
            "key_bytes":keys[index], "key_sha256":crate::sha256_hex(&keys[index]),
            "storage_key_sha256":crate::sha256_hex(locations[index].1.as_bytes())})
    };
    let mut timeline = vec![
        json!({"stage":"registration","data":HistoryProfile::V1.register(json!({
            "members":members,"writers":0,"forward_profile":"direct"
        }))}),
        json!({"stage":"raft_trace_run","data":{"run":RUN}}),
        json!({"stage":"clean_fixture","data":{"copy":seed(0),"ranking":seed(1),"writers":[seed(2),seed(3)]}}),
    ];
    timeline.extend(fixture.partitions.iter().map(|partition| {
        json!({"stage":"post_drain_verified","data":{
            "partition":partition.seed.partition,"checkpoint":checkpoint(partition.terminal.unwrap())
        }})
    }));
    fs::write(
        root.join("timeline.jsonl"),
        timeline
            .iter()
            .map(Value::to_string)
            .collect::<Vec<_>>()
            .join("\n"),
    )
    .unwrap();
    for (slot, member) in (0..3).zip(members) {
        let node = hydracache::fnv1a64_bytes(member.as_bytes()).max(1);
        let member_dir = processes.join(member);
        fs::create_dir_all(&member_dir).unwrap();
        fs::write(
            member_dir.join("node-identity.json"),
            json!({"node_id":member,"raft_node_id":node}).to_string(),
        )
        .unwrap();
        let mut rows = Vec::new();
        let mut seq = 0;
        for row in fixture.epochs.iter().filter(|row| row.member_slot == slot) {
            if row.record["event"] == "snapshot" {
                seq += 1;
                let append = json!({"run":RUN,"event":"append","node":node,"seq":seq,"index":8});
                rows.push((row.line - 1, format!("HYDRACACHE_M3_EPOCH {append}\n")));
            }
            seq += 1;
            let mut record = row.record.clone();
            record["seq"] = json!(seq);
            record["node"] = json!(node);
            rows.push((row.line, format!("HYDRACACHE_M3_EPOCH {record}\n")));
        }
        for row in fixture.effects.iter().filter(|row| row.member_slot == slot) {
            let mut record = row.record.clone();
            record["data"]["node"] = json!(node);
            rows.push((row.line, format!("HYDRACACHE_M3_PUT_RAFT {record}\n")));
        }
        rows.sort_by_key(|(line, _)| *line);
        fs::write(
            processes.join(format!("member-{slot}.log")),
            rows.iter().map(|(_, row)| row.as_str()).collect::<String>(),
        )
        .unwrap();
    }
    directory
}

fn replay_snapshot(root: &Path) -> Result<Value, Value> {
    use super::super::{epoch_store::StoreReport, read_index_trace::replay_full_history};

    let stores = [StoreReport {
        slot: 2,
        applied: 9,
        commit: 9,
        snapshot_index: 8,
        snapshot_term: 2,
        entries: vec![],
    }];
    replay_full_history(root, &stores).unwrap()
}

#[test]
fn plan027_6d_review1_stopped_history_checks_send_stop() {
    use std::fs;

    let fixture = snapshot_logs();
    let root = fixture.path();
    let timeline = root.join("timeline.jsonl");
    let mut rows = fs::read_to_string(&timeline).unwrap();
    rows = rows.replace(
        r#""forward_profile":"direct""#,
        r#""forward_profile":"plan027-b33c""#,
    );
    rows = rows.replace(r#""writers":0"#, r#""writers":1"#);
    rows.push('\n');
    rows.push_str(
        &json!({"stage":"writer_complete","data":{"writer_slot":1,"attempts":1}}).to_string(),
    );
    fs::write(&timeline, rows).unwrap();
    let registration = Registration::read(root).unwrap();
    let partition = registration.partitions[2].seed.partition;
    let value = b"m3-writer-1-1";
    fs::write(
        root.join("writer-1.jsonl"),
        json!({
            "writer_slot":1,"seq":1,"partition":partition,"outcome":"sdk_error",
            "connection_generation":75101,"correlation":1,"value_sha256":crate::sha256_hex(value),
            "error_code":"DeadlineExceeded","retry_advice":"Never","sdk_peer_rejected":true
        })
        .to_string(),
    )
    .unwrap();

    let role = |slot| json!({"node":hydracache::fnv1a64_bytes(format!("member-{slot}").as_bytes()),"generation":1});
    let fingerprint = "a".repeat(64);
    let row = |event: Value| format!("HYDRACACHE_M3_OWNER_CALL {fingerprint} {event}\n");
    let sent = row(json!({
        "stage":"sent","generation":75101,"correlation":1,"partition":partition,"epoch":5,
        "value_sha256":<sha2::Sha256 as sha2::Digest>::digest(value).to_vec(),
        "intent":{"send_no":1,"intent_sha256":vec![0; 32],"scope":vec![0; 32],"expires_at_ms":2000,
            "source":role(2),"target":role(1),"source_admission_epoch":3,"parent_fingerprint":null}
    }));
    let terminal = row(
        json!({"stage":"send_stopped","generation":75101,"correlation":1,
        "send_no":1,"reason":"deadline_before_send","dropped":false}),
    );
    let reply = r#"HYDRACACHE_M3_REPLY 75101 1 {"applied":null,"cancelled":false,"error":7,"kind":"none","retry":1}"#;
    let ingress = root.join("processes/member-2.log");
    let original = fs::read_to_string(&ingress).unwrap();
    for (count, expected) in [
        (1, None),
        (0, Some("missing_forward_receive")),
        (2, Some("repeated_forward_hop")),
    ] {
        fs::write(
            &ingress,
            format!("{original}{sent}{}{reply}\n", terminal.repeat(count)),
        )
        .unwrap();
        let report = replay_snapshot(root);
        assert_eq!(
            report
                .as_ref()
                .err()
                .and_then(|error| error["detail"].as_str()),
            expected,
            "{report:?}"
        );
    }
}

#[test]
fn review2_rejects_applies_and_effects_removed_before_snapshot() {
    let directory = snapshot_logs();
    let root = directory.path();
    assert_eq!(replay_snapshot(root).unwrap()["effective_entries"], 4);

    let path = root.join("processes/member-2.log");
    let log = std::fs::read_to_string(&path).unwrap();
    let first_kept = log
        .lines()
        .position(|line| line.contains(r#""event":"append""#))
        .unwrap();
    std::fs::write(
        &path,
        log.split_inclusive('\n')
            .skip(first_kept)
            .collect::<String>(),
    )
    .unwrap();
    assert_eq!(
        replay_snapshot(root).unwrap_err(),
        json!({
            "error":"history_epoch_sequence_gap","member_slot":2,"line":1,"expected_seq":1,"seq":7,"index":8
        })
    );
}

#[test]
fn review2_checks_filtered_epoch_events_in_the_middle() {
    let directory = snapshot_logs();
    let root = directory.path();
    let path = root.join("processes/member-2.log");
    let log = std::fs::read_to_string(&path).unwrap();
    let append = log
        .split_inclusive('\n')
        .find(|line| line.contains(r#""event":"append""#))
        .unwrap();
    std::fs::write(&path, log.replacen(append, "", 1)).unwrap();
    assert_eq!(
        replay_snapshot(root).unwrap_err(),
        json!({
            "error":"history_epoch_sequence_gap","member_slot":2,"line":10,"expected_seq":7,"seq":8,"index":8
        })
    );

    std::fs::write(&path, log.replacen(append, "HYDRACACHE_M3_EPOCH {\n", 1)).unwrap();
    assert_eq!(
        replay_snapshot(root).unwrap_err(),
        json!({
            "error":"malformed_raft_trace_row","member_slot":2,"line":10
        })
    );
}

#[test]
fn review2_ignores_an_incomplete_final_epoch_row() {
    let directory = snapshot_logs();
    let root = directory.path();
    let path = root.join("processes/member-2.log");
    let log = std::fs::read_to_string(&path).unwrap();
    std::fs::write(&path, format!("{log}HYDRACACHE_M3_EPOCH {{\"seq\":10,")).unwrap();
    assert_eq!(replay_snapshot(root).unwrap()["effective_entries"], 4);

    // A complete last record without a newline still exposes a missing sequence number.
    let node = hydracache::fnv1a64_bytes(b"member-2").max(1);
    let append = json!({"run":RUN,"event":"append","node":node,"seq":11,"index":10});
    std::fs::write(&path, format!("{log}HYDRACACHE_M3_EPOCH {append}")).unwrap();
    assert_eq!(replay_snapshot(root).unwrap_err()["expected_seq"], 10);
}

#[test]
fn review1_rejects_epoch_jump_on_all_replicas() {
    let mut fixture = Fixture::new();
    fixture.verify().unwrap();
    for row in &mut fixture.epochs {
        if row.record["index"].as_u64().unwrap() >= 8 {
            row.record["epoch"] = json!(7);
            if row.record["before"] == 6 {
                row.record["before"] = json!(7);
            }
        }
    }
    for row in &mut fixture.effects {
        let data = &mut row.record["data"];
        if data["epoch_before"] == 6 {
            data["epoch_before"] = json!(7);
            data["epoch_after"] = json!(7);
            for field in ["proposal", "before", "after"] {
                if data[field]["epoch"] == 6 {
                    data[field]["epoch"] = json!(7);
                }
            }
        }
    }
    fixture.partitions[0].terminal.as_mut().unwrap().epoch = 7;
    for put in &mut fixture.puts {
        if put.prefix.epoch == 6 {
            put.prefix.epoch = 7;
        }
    }
    fixture.rejects("history_invalid_epoch_transition");
}

#[test]
fn saved_history_uses_the_registered_profile_and_original_writer_receipts() {
    let fixture = Fixture::new();
    let seed = fixture.partitions[0].seed;
    let terminal = fixture.partitions[0].terminal.unwrap();
    let checkpoint = |prefix| json!({"digests":[{"prefix":prefix},{"prefix":prefix}]});
    let start = |partition| {
        let prefix = Prefix { partition, ..seed };
        json!({"partition":partition,"checkpoint":checkpoint(prefix)})
    };
    let data = json!({"forward_profile":"direct", "writers":1, "members":["member-0","member-1","member-2"]});
    let timeline = |registration| {
        let mut rows = vec![
            json!({"stage":"registration","data":registration}),
            json!({"stage":"raft_trace_run","data":{"run":RUN}}),
            json!({"stage":"clean_fixture","data":{"copy":start(1),"ranking":start(2),"writers":[start(10),start(20)]}}),
            json!({"stage":"writer_complete","data":{"writer_slot":1,"attempts":2}}),
        ];
        for partition in [1, 2, 10, 20] {
            let prefix = if partition == 10 {
                terminal
            } else {
                Prefix { partition, ..seed }
            };
            let checkpoint = checkpoint(prefix);
            let mut receipt = json!({"partition":partition});
            if partition == 10 {
                receipt["receipt"] = json!({"checkpoint":checkpoint});
            } else {
                receipt["checkpoint"] = checkpoint;
            }
            rows.push(json!({"stage":"post_drain_verified","data":receipt}));
        }
        rows.iter().map(Value::to_string).collect::<Vec<_>>().join(
            "
",
        )
    };
    for bad in [
        data.clone(),
        json!({"history_profile":"future", "writers":1}),
    ] {
        let timeline = timeline(bad);
        assert!(Registration::from_timeline(timeline.as_bytes())
            .err()
            .unwrap()
            .to_string()
            .contains("history_profile"));
    }
    let timeline = timeline(HistoryProfile::V1.register(data));
    let registration = Registration::from_timeline(timeline.as_bytes()).unwrap();
    assert_eq!(registration.partitions.len(), 4);
    assert_eq!(registration.partitions[2].terminal, Some(terminal));

    let failed_audit = timeline
        .lines()
        .filter(|row| !row.contains(r#""stage":"post_drain_verified""#))
        .collect::<Vec<_>>()
        .join("\n");
    assert!(Registration::from_timeline(failed_audit.as_bytes()).is_ok());

    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("writer-1.jsonl");
    let ack = json!({"writer_slot":1,"seq":1,"outcome":"applied","connection_generation":75101,"correlation":1,"partition":10,"value_sha256":hash(99)});
    let unknown = json!({"writer_slot":1,"seq":2,"outcome":"timeout","connection_generation":75101,"correlation":2});
    std::fs::write(
        &path,
        format!(
            "{ack}
{unknown}
"
        ),
    )
    .unwrap();
    assert_eq!(
        registration
            .successful_puts(directory.path())
            .unwrap()
            .iter()
            .map(|put| put.id)
            .collect::<Vec<_>>(),
        [(75101, 1)]
    );
    std::fs::write(
        &path,
        format!(
            "{ack}
"
        ),
    )
    .unwrap();
    assert!(registration
        .successful_puts(directory.path())
        .unwrap_err()
        .to_string()
        .contains("attempt count"));
}
fn review1_bundle(root: &Path, active: bool) {
    use crate::imap_m3::{
        self as m3, bundle,
        clean_audit::read_evidence,
        epoch_store::{EntryReport, StoreReport},
        read_index_trace::{evaluate, redelivery_hashes},
        writer::{PostIntervals, StopReason, WriterProgress},
    };
    use hydracache::ClusterReplicationStrategy;
    use std::fs;

    let mut evidence = m3::Evidence::new(root.to_path_buf());
    let names = m3::PORTS[..3]
        .iter()
        .map(|port| format!("member-127-0-0-1-{port}"))
        .collect::<Vec<_>>();
    let nodes: [u64; 3] =
        std::array::from_fn(|slot| hydracache::fnv1a64_bytes(names[slot].as_bytes()));
    let roster = m3::placement_members(&names);
    let mut fixture = Fixture::new();
    fixture
        .epochs
        .retain(|row| row.record["index"].as_u64().unwrap() <= 3);
    fixture.effects.clear();
    let mut fixture_keys = Vec::new();
    let mut audit = Vec::new();
    let mut partitions = BTreeSet::new();
    for (number, (kind, slots, value)) in [
        ("copy", [0, 1], vec![0x5a; m3::SEED_BYTES]),
        ("ranking/1", [1, 2], b"m3-ranking-1-seed".to_vec()),
        ("writer/1", [1, 2], b"m3-writer-1-seed".to_vec()),
        ("writer/2", [2, 1], b"m3-writer-2-seed".to_vec()),
    ]
    .into_iter()
    .enumerate()
    {
        let (index, key, storage, partition) = (0..5000)
            .find_map(|index| {
                let key = format!("m3/{kind}/{index}").into_bytes();
                let (partition, storage) = m3::fixture_imap_scope().locate(key.clone()).ok()?;
                let partition = partition.value();
                let placement = m3::RendezvousClusterOwnership
                    .replicas_for_key(&format!("partition-{partition}"), &roster, 2)
                    .unwrap();
                (placement.primary == roster[slots[0]].node_id
                    && placement.backups == [roster[slots[1]].node_id.clone()]
                    && partitions.insert(partition))
                .then_some((index, key, storage, partition))
            })
            .unwrap();
        let prefix = Prefix {
            partition,
            version: 1,
            epoch: 5,
            previous: [0; 32],
            digest: [number as u8 + 1; 32],
        };
        fixture.push_prefix(
            number as u64 + 4,
            prefix,
            None,
            Some(prefix),
            "unchanged",
            "effective",
        );
        let checkpoint = |slots: [usize; 2], epoch| {
            let placement = slots.map(|slot| {
                json!({"member_slot":slot,"epoch":epoch,"certified_version":1,
                "primary":slot==slots[0],"backup":slot==slots[1]})
            });
            let digests = slots.map(|slot| json!({"schema_version":1,"member":{"node":names[slot],"generation":1},
                "topology_epoch":epoch,"primary":slot==slots[0],"prefix":prefix,"image_sha256":([15;32]),
                "rows":1,"retained_outcomes":1}));
            json!({"placement":placement,"digests":digests})
        };
        let value_sha256 = m3::sha256_hex(&value);
        let mut seed = json!({"partition":partition,"slots":slots,"key_fixture_index":index,
            "key_sha256":m3::sha256_hex(&key),"storage_key_sha256":m3::sha256_hex(storage.as_bytes()),
            "value_sha256":value_sha256,"ttl_ms":null,"checkpoint":checkpoint(slots, 5)});
        if number >= 2 {
            seed["writer_slot"] = json!(number - 1);
        }
        let (after_slots, epoch) = if number == 0 { ([2, 1], 6) } else { (slots, 5) };
        let final_checkpoint = checkpoint(after_slots, epoch);
        audit.push(json!({"event":"before","partition":partition,"slots":after_slots,"checkpoint":final_checkpoint}));
        for ingress in after_slots {
            audit.push(
                json!({"event":"get","partition":partition,"ingress_slot":ingress,"attempt":1,
                "result":{"outcome":"value","value_sha256":value_sha256,"ttl_none":true}}),
            );
        }
        audit.push(json!({"event":"after","partition":partition,"slots":after_slots,"checkpoint":final_checkpoint}));
        fixture_keys.push(seed);
    }
    let bytes = m3::SEED_BYTES;
    let image = m3::hex_digest(&[15; 32]);
    let partition = fixture_keys[0]["partition"].as_u64().unwrap() as u32;
    fixture_keys[0]["encoded_image_bytes"] = json!(bytes);
    fixture_keys[0]["value_bytes"] = json!(bytes);
    fixture_keys[0]["image_sha256"] = json!(image);
    fixture_keys[0]["audit_lines"] = json!([0, 1].map(|slot| (
        bytes,
        json!({"file":bundle::RAFT,"member_slot":slot,"line":30})
    )));
    let mut witness = Vec::new();
    bundle::json_line(&mut witness, &json!({"member_raft_nodes":nodes})).unwrap();
    let mut stores = Vec::new();
    let mut samples = Vec::new();
    for (slot, node) in nodes.into_iter().enumerate() {
        let mut entries = Vec::new();
        let mut rows = Vec::new();
        for row in fixture
            .epochs
            .iter()
            .filter(|row| usize::from(row.member_slot) == slot)
        {
            let mut record = row.record.clone();
            let index = record["index"].as_u64().unwrap();
            record["seq"] = json!(index);
            record["node"] = json!(node);
            record["leader"] = json!(nodes[0]);
            let entry_hash = if index >= 4 {
                redelivery_hashes(
                    checkpoint_prefix(
                        &fixture_keys[index as usize - 4]["checkpoint"],
                        fixture_keys[index as usize - 4]["partition"]
                            .as_u64()
                            .unwrap() as u32,
                    )
                    .unwrap(),
                )
                .1
            } else {
                hash(index)
            };
            record["hash"] = json!(entry_hash);
            entries.push(EntryReport {
                index,
                term: 1,
                hash: entry_hash.clone(),
                entry_type: if index == 3 {
                    "EntryConfChange"
                } else {
                    "EntryNormal"
                }
                .to_owned(),
            });
            rows.push((row.line, format!("HYDRACACHE_M3_EPOCH {record}\n")));
            if index >= 4 {
                let row = fixture
                    .effects
                    .iter()
                    .find(|row| {
                        usize::from(row.member_slot) == slot && row.record["data"]["index"] == index
                    })
                    .unwrap();
                let mut record = row.record.clone();
                record["data"]["node"] = json!(node);
                record["data"]["leader"] = json!(nodes[0]);
                record["data"]["entry_sha256"] = json!(entry_hash);
                rows.push((row.line, format!("HYDRACACHE_M3_PUT_RAFT {record}\n")));
            }
        }
        stores.push(StoreReport {
            slot,
            commit: 7,
            applied: 7,
            snapshot_index: 0,
            snapshot_term: 0,
            entries,
        });
        if slot < 2 {
            rows.push((
                30,
                format!("HYDRACACHE_M3_AUDIT partition={partition} image={image} bytes={bytes}\n"),
            ));
        }
        if slot == 0 {
            let timeline_rows = m3::STAGES.iter().map(|stage| format!("HYDRACACHE_IMAP_DRAIN stage={stage} complete=true"))
                .chain(["resume","chunk_staged","installed","activated"].into_iter().enumerate()
                    .map(|(cursor, stage)| format!("HYDRACACHE_IMAP_SNAPSHOT stage={stage} partition={partition} epoch=5 image={image} bytes={bytes} next_chunk={cursor}")));
            for (index, line) in timeline_rows.enumerate() {
                let source_line = 31 + index;
                samples.push(json!({"file":bundle::RAFT,"slot":0,"source_line":source_line,"since_post_us":10,"previous_poll_us":0,"line":line}));
                rows.push((source_line, format!("{line}\n")));
            }
        }
        if slot == 1 && active {
            rows.push((31, "HYDRACACHE_M3_REPLY 75101 1 {\"error\":null,\"retry\":null,\"applied\":null,\"kind\":\"cancelled\",\"cancelled\":true}\n".to_owned()));
        }
        rows.sort_by_key(|row| row.0);
        for (line, text) in rows {
            bundle::json_line(
                &mut witness,
                &json!({"member_slot":slot,"line":line,"text":text}),
            )
            .unwrap();
        }
    }

    let post = 30u64;
    let intervals = PostIntervals::new(u128::from(post));
    evidence.record("registration", HistoryProfile::V2.register(json!({"mode":"clean","writers":usize::from(active),"members":names,
        "forward_profile":"direct","forward_writers":false,"ports":m3::PORTS,"drain_ms":m3::DRAIN_MS,
        "max_writer_attempts":m3::MAX_ATTEMPTS,"put_timeout_ms":4000,"admin_timeout_ms":40000})));
    evidence.record("raft_trace_run", json!({"run":RUN}));
    for (stage, count) in [("pre_start_disk", 1), ("pre_post_disk", 3)] {
        evidence.record(
            stage,
            json!({"available_bytes":vec![m3::RESERVE_BYTES + m3::IMAGE_WORK_BYTES;count],
            "reserve_bytes":m3::RESERVE_BYTES,"image_work_bytes":m3::IMAGE_WORK_BYTES}),
        );
    }
    evidence.record(
        "clean_fixture",
        json!({"copy":fixture_keys[0],"ranking":fixture_keys[1],"writers":fixture_keys[2..]}),
    );
    evidence.record(
        "admin_post",
        json!({"partition":partition,"since_post_us":0,"log_lines":[30,30,30]}),
    );
    evidence.record("sdk_capture", json!({"repeated_stages":0,"extras":[]}));
    let body = br#"{"drain":{"timed_out":false,"remaining":0}}"#;
    evidence.record("admin_response", json!({"status":200,"timed_out":false,"since_post_us":post,
        "headers_since_post_us":22,"body_file":"admin-response.body","body_sha256":m3::sha256_hex(body),
        "post_intervals_us":intervals}));
    if active {
        let writer = fixture_keys[2]["partition"].clone();
        let attempt = json!({"writer_slot":1,"seq":1,"partition":writer,"started_us":1,"finished_us":2,"finished_in_post":true,
            "outcome":"local_timeout","error":"fixture timeout","error_code":null,"retry_advice":null,"sdk_peer_rejected":false,
            "value_sha256":m3::sha256_hex(b"m3-writer-1-1"),"ingress":format!("127.0.0.1:{}",m3::PORTS[10]),
            "connection_generation":75101,"correlation":1,"sdk_response_decoded":false,"sdk":{"generation":75101,
                "correlation":1,"invoke_submit_ns":1200,"grpc_send_poll_ns":1300,"grpc_decoded_response_ns":null,"invoke_done_ns":null}});
        let progress = WriterProgress::from_attempts(
            std::slice::from_ref(&attempt),
            StopReason::PostDone,
            intervals,
        )
        .unwrap();
        evidence.record(
            "writer_connect",
            json!({"writer_slot":1,"ingress_slot":1,"ingress_port":m3::PORTS[10]}),
        );
        evidence.record("writer_complete", json!({"writer_slot":1,"partition":writer,"attempts":1,"acknowledged":0,
            "applied_in_post":0,"hit_attempt_limit":false,"stop_reason":"post_done","progress":progress}));
        evidence.record(
            "writer_attempt_checks",
            json!({"writer_slot":1,"valid":true,"hit_admin_timeout":false}),
        );
        evidence.record(
            "writer_failed",
            json!({"writer_slot":1,"seq":1,"since_post_us":2}),
        );
        bundle::write_json(root, "writer-1.jsonl", &attempt).unwrap();
        for row in [&audit[8], &audit[11]] {
            let partition = writer.as_u64().unwrap() as u32;
            evidence.record(
                "writer_image",
                read_evidence::image_observation(
                    partition,
                    row["event"] == "before",
                    &row["checkpoint"],
                ),
            );
        }
    }
    let summary = m3::check_stages(&samples, partition, &image, bytes as u64);
    for mut sample in samples {
        sample.as_object_mut().unwrap().remove("line");
        evidence.record("stage_observed", sample);
    }
    evidence.record("stage_summary", summary);
    evidence.record(
        "departing_exit",
        json!({"status":"exit status: 0","success":true,"since_post_us":30,
        "observer_errors":[],"log_lines":[39,if active {31} else {30},30]}),
    );
    let mut reads = Vec::new();
    for row in audit {
        bundle::json_line(&mut reads, &row).unwrap();
    }
    fs::write(root.join(read_evidence::FILE), reads).unwrap();
    fs::write(root.join(bundle::RAFT), witness).unwrap();
    fs::write(root.join("admin-response.body"), body).unwrap();
    bundle::write_json(root, bundle::STORES, &stores).unwrap();
    let registration = Registration::read(root).unwrap();
    let assessment = evaluate(root, &registration, &stores).unwrap();
    assert_eq!(
        assessment.verdict["passed"], !active,
        "{}",
        assessment.verdict
    );
    if active {
        assert!(
            assessment.trace["calls"][0]["reply"][0]["line"].is_number(),
            "{}",
            assessment.trace
        );
    }
    bundle::write_history(root, &assessment.history).unwrap();
    bundle::write_json(root, "m3-read-index.json", &assessment.trace).unwrap();
    evidence.bundled = true;
    evidence
        .finish_bundle(usize::from(active), assessment.verdict)
        .unwrap();
}

#[test]
fn plan027_6e_review1_replays_each_required_file_after_rehash() {
    use crate::imap_m3::{bundle, clean_audit::read_evidence, epoch_store::replay_bundle};
    use std::fs;

    type Mutation = (&'static str, bool, fn(&mut Vec<Value>), &'static str);
    let mutations: &[Mutation] = &[
        (
            "timeline.jsonl",
            false,
            |rows| {
                rows.retain(|row| row["stage"] != "stage_observed");
            },
            "missing_stage_observation",
        ),
        (
            "timeline.jsonl",
            false,
            |rows| {
                rows.iter_mut()
                    .find(|row| row["stage"] == "departing_exit")
                    .unwrap()["data"]["observer_errors"] = json!(["watch failed"])
            },
            "observers_ok",
        ),
        (
            "timeline.jsonl",
            false,
            |rows| {
                rows.iter_mut()
                    .find(|row| row["stage"] == "stage_observed")
                    .unwrap()["data"]["source_line"] = json!(1000)
            },
            "invalid_stage_observation",
        ),
        (
            "timeline.jsonl",
            false,
            |rows| {
                rows.iter_mut()
                    .find(|row| row["stage"] == "clean_fixture")
                    .unwrap()["data"]["ranking"]["checkpoint"]["digests"][1]["image_sha256"] =
                    json!(([77; 32]))
            },
            "seed_copy_mismatch",
        ),
        (
            "timeline.jsonl",
            false,
            |rows| {
                let fixture = rows
                    .iter_mut()
                    .find(|row| row["stage"] == "clean_fixture")
                    .unwrap();
                let member = fixture["data"]["copy"]["checkpoint"]["digests"][0]["member"].clone();
                let other =
                    fixture["data"]["ranking"]["checkpoint"]["digests"][0]["member"].clone();
                assert_ne!(member, other);
                fixture["data"]["ranking"]["checkpoint"]["digests"][1]["member"] = member;
            },
            "seed_copy_mismatch",
        ),
        (
            "admin-response.body",
            false,
            |rows| rows[0]["drain"]["remaining"] = json!(1),
            "drain_body_ok",
        ),
        (
            "writer-1.jsonl",
            true,
            |rows| rows[0]["started_us"] = json!(3),
            "invalid_writer_attempt",
        ),
        (
            "writer-1.jsonl",
            true,
            |rows| rows[0]["error_code"] = json!("Unavailable"),
            "invalid_writer_attempt",
        ),
        (
            "writer-1.jsonl",
            true,
            |rows| rows[0]["sdk"] = json!({}),
            "invalid_sdk_record",
        ),
        (
            "writer-1.jsonl",
            true,
            |rows| rows[0]["sdk"]["correlation"] = json!(2),
            "sdk_receipt_mismatch",
        ),
        (
            "writer-1.jsonl",
            true,
            |rows| rows.push(rows[0].clone()),
            "invalid_writer_attempt",
        ),
        (
            "timeline.jsonl",
            true,
            |rows| {
                rows.iter_mut()
                    .find(|row| row["stage"] == "sdk_capture")
                    .unwrap()["data"]["repeated_stages"] = json!(1)
            },
            "repeated_sdk_stage",
        ),
        (
            "timeline.jsonl",
            true,
            |rows| {
                rows.iter_mut()
                    .find(|row| row["stage"] == "sdk_capture")
                    .unwrap()["data"]["extras"] =
                    json!([{"capture_slot":1,"sdk":{"grpc_send_poll_ns":12}}])
            },
            "unmatched_sdk_event",
        ),
        (
            "m3-read-index.json",
            true,
            |rows| rows[0]["calls"][0] = json!({}),
            "call_identity_mismatch",
        ),
        (
            "m3-read-index.json",
            true,
            |rows| rows[0]["calls"][0]["reply"][0]["line"] = json!(10_000),
            "call_source_mismatch: reply",
        ),
        (
            "m3-read-index.json",
            true,
            |rows| rows[0]["calls"][0]["reply"][0]["line"] = json!(30),
            "call_source_mismatch: reply",
        ),
        (
            "m3-read-index.json",
            true,
            |rows| {
                let calls = rows[0]["calls"].as_array_mut().unwrap();
                calls.push(calls[0].clone());
            },
            "call_count_mismatch",
        ),
        (
            "m3-read-index.json",
            true,
            |rows| rows[0]["calls"][0]["sdk"]["line"] = json!(2),
            "call_source_mismatch: sdk",
        ),
        (
            read_evidence::FILE,
            false,
            |rows| rows[1]["result"]["ttl_none"] = json!(false),
            "unexpected_get_ttl",
        ),
        (
            read_evidence::FILE,
            true,
            |rows| {
                for cut in [8, 11] {
                    for digest in rows[cut]["checkpoint"]["digests"].as_array_mut().unwrap() {
                        digest["image_sha256"] = json!(([77; 32]));
                    }
                }
            },
            "writer_image_digest_mismatch",
        ),
        (
            bundle::RAFT,
            false,
            |rows| rows[1]["line"] = json!(0),
            "invalid M3 Raft evidence provenance",
        ),
        (
            bundle::HISTORY,
            false,
            |rows| rows[1]["members"][0]["epoch_line"] = json!(12345),
            "M3 history report differs from replay",
        ),
        (
            bundle::STORES,
            false,
            |rows| {
                rows[0][2]["entries"]
                    .as_array_mut()
                    .unwrap()
                    .push(json!({"index":9,"term":1,"hash":hash(9),"entry_type":"EntryNormal"}));
            },
            "history_stopped_tail_index_gap",
        ),
        (
            bundle::VERDICT,
            false,
            |rows| rows[0]["results"]["drain_valid"] = json!(false),
            "verdict_mismatch: results",
        ),
    ];
    let temp = tempfile::tempdir().unwrap();
    for (index, (file, active, mutate, reason)) in mutations.iter().enumerate() {
        let root = temp.path().join(index.to_string());
        review1_bundle(&root, *active);
        let (before, _) = replay_bundle(&root).unwrap();
        assert_eq!(before.verdict["passed"], !active);
        let path = root.join(file);
        let mut rows: Vec<Value> = fs::read_to_string(&path)
            .unwrap()
            .lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect();
        mutate(&mut rows);
        let mut output = Vec::new();
        for row in rows {
            bundle::json_line(&mut output, &row).unwrap();
        }
        fs::write(&path, &output).unwrap();
        if *file == "admin-response.body" {
            let timeline = root.join("timeline.jsonl");
            let mut adjusted = Vec::new();
            for line in fs::read_to_string(&timeline).unwrap().lines() {
                let mut row: Value = serde_json::from_str(line).unwrap();
                if row["stage"] == "admin_response" {
                    row["data"]["body_sha256"] = json!(crate::imap_m3::sha256_hex(&output));
                }
                bundle::json_line(&mut adjusted, &row).unwrap();
            }
            fs::write(timeline, adjusted).unwrap();
        }
        bundle::preserve_partial(&root).unwrap();
        assert_eq!(
            replay_bundle(&root).err().unwrap().to_string(),
            *reason,
            "{file}, case {index}"
        );
    }
}
