//! Diagnostic owner-GET order experiment for the frozen S2 test harness.

use std::path::{Path, PathBuf};

use serde::Deserialize;
use serde_json::{json, Value};

use super::{
    fixed_owners::{self, Block, Roster},
    measurement::paced_offset,
    schedule::{CellPlan, Member, Operation, Placement, Slot, PARTITIONS},
};

const COUNT: usize = 12_288;
const WARMUP_COUNT: usize = 1_024;
const SEED: u64 = 75_007;
const VALUE_BYTES: usize = 128;
const LEADER: usize = 2;
const RATE: f64 = 1_745.185_762_579_507;
const PHASE: &str = "h4-ax42";
const ORIGINAL_SHA: &str = "b467ce72f2753fb36c44a7b61f0f7843d194b371af9afd532122e08fe86958ec";
const ORDER_SHA: &str = "aeb3a8e64997971b769166658bed127286858fe0f2d1b659784200b36a6fd196";
const CAP4_SHA: &str = "85fbbe0bded011fcd72d9f839f6abf874f3816fb3e12c0e383f11fad7b208a9c";
const WARMUP_SHA: &str = "467fae66e70b0e989944561a40d8e16924f3e1cd82e49319b58d92fcb5512494";
const ORDINAL: &[u8] = include_bytes!("order176a_inputs/order.csv");
const EXPORTED: &[u8] = include_bytes!("order176a_inputs/plan.json");
const REFERENCE: &[u8] = include_bytes!("order176a_inputs/owners-reference.json");

#[derive(Deserialize)]
struct ArchivedPlacement {
    members: Vec<Member>,
    leader: crate::imap_od7_read_refusal::Leader,
    primary: Vec<usize>,
}

#[derive(Deserialize)]
struct ArchivedPlan {
    placement: ArchivedPlacement,
}

fn original_placement() -> Placement {
    assert_eq!(crate::sha256_hex(EXPORTED), ORIGINAL_SHA);
    let parsed = serde_json::from_slice::<ArchivedPlan>(EXPORTED)
        .expect("pinned historical plan")
        .placement;
    assert_eq!(parsed.members[LEADER].node_id, parsed.leader.node_id);
    assert_eq!(parsed.leader.term, 1);
    Placement {
        members: parsed.members,
        leader: parsed.leader,
        primary: parsed.primary,
    }
}

fn new_plan(placement: &Placement, n: usize) -> CellPlan<'_> {
    CellPlan::build(placement, ("read", "owner", VALUE_BYTES), PHASE, SEED, n)
        .expect("registered point GET workload")
}

#[derive(Debug)]
struct Ordinal {
    original_by_ordinal: Vec<usize>,
    ordinal_by_original: Vec<usize>,
}

fn read_order(original: &CellPlan<'_>, csv: &[u8]) -> Result<Ordinal, String> {
    let source = std::str::from_utf8(csv).map_err(|e| e.to_string())?;
    let mut lines = source.lines();
    if lines.next() != Some("proposed_ordinal,original_id,owner,partition,use_index") {
        return Err("invalid ordinal CSV header".into());
    }
    let mut order = Vec::with_capacity(COUNT);
    for (ordinal, line) in lines.enumerate() {
        let fields = line
            .split(',')
            .map(str::parse::<usize>)
            .collect::<Result<Vec<_>, _>>()
            .map_err(|_| format!("invalid unsigned ordinal CSV field at {ordinal}"))?;
        let [id, source_id, owner, partition, use_index] = fields.as_slice() else {
            return Err(format!("invalid field count at ordinal {ordinal}"));
        };
        let slot = original
            .slots
            .get(*source_id)
            .ok_or_else(|| format!("unknown original id at {ordinal}"))?;
        if *id != ordinal
            || slot.owner != *owner
            || slot.partitions.as_slice() != [*partition]
            || slot.use_index != *use_index as u64
        {
            return Err(format!(
                "ordinal CSV disagrees with original slot {ordinal}"
            ));
        }
        order.push(*source_id);
    }
    validate_order(original, order)
}

fn validate_order(original: &CellPlan<'_>, order: Vec<usize>) -> Result<Ordinal, String> {
    if original.slots.len() != COUNT || order.len() != COUNT {
        return Err("incorrect slot count".into());
    }
    let mut inverse = vec![usize::MAX; COUNT];
    let mut last_owner_id = [None; 3];
    let mut streak = (usize::MAX, 0usize);
    for (ordinal, &source) in order.iter().enumerate() {
        let slot = original.slots.get(source).ok_or("unknown original id")?;
        if inverse[source] != usize::MAX {
            return Err(format!("duplicate original id {source}"));
        }
        inverse[source] = ordinal;
        if slot.use_index != original.slots[ordinal].use_index {
            return Err(format!("changed partition-use round at ordinal {ordinal}"));
        }
        let [partition] = slot.partitions.as_slice() else {
            return Err("ordered workload requires one partition per GET".into());
        };
        if slot.id != source
            || slot.owner >= 3
            || slot.endpoint != slot.owner
            || original.placement.primary.get(*partition) != Some(&slot.owner)
            || slot.operation != Operation::Get
            || !slot.predecessors.is_empty()
        {
            return Err(format!(
                "changed GET route or operation at ordinal {ordinal}"
            ));
        }
        if last_owner_id[slot.owner]
            .replace(source)
            .is_some_and(|last| last >= source)
        {
            return Err(format!("changed order of GETs for owner {}", slot.owner));
        }
        streak = if streak.0 == slot.owner {
            (slot.owner, streak.1 + 1)
        } else {
            (slot.owner, 1)
        };
        if slot.owner != LEADER && streak.1 > 4 {
            return Err(format!(
                "more than four consecutive follower GETs at {ordinal}"
            ));
        }
    }
    Ok(Ordinal {
        original_by_ordinal: order,
        ordinal_by_original: inverse,
    })
}

fn remap(original: &CellPlan<'_>, order: &Ordinal) -> Vec<Slot> {
    order
        .original_by_ordinal
        .iter()
        .enumerate()
        .map(|(ordinal, &source)| Slot {
            id: ordinal,
            ..original.slots[source].clone()
        })
        .collect()
}

fn get_plans(placement: &Placement) -> (CellPlan<'_>, CellPlan<'_>, CellPlan<'_>, Ordinal) {
    let original = new_plan(placement, COUNT);
    assert_eq!(crate::sha256_hex(ORDINAL), ORDER_SHA);
    assert_eq!(original.digest(), ORIGINAL_SHA);
    let order = read_order(&original, ORDINAL).expect("frozen valid ordinal CSV");
    let cap4 = CellPlan {
        slots: remap(&original, &order),
        keys: original.keys.clone(),
        ..original
    };
    let warmup = new_plan(placement, WARMUP_COUNT);
    assert_eq!(original.slots[..WARMUP_COUNT], warmup.slots);
    assert_eq!(original.keys, warmup.keys);
    assert_eq!(cap4.digest(), CAP4_SHA);
    assert_eq!(warmup.digest(), WARMUP_SHA);
    (original, cap4, warmup, order)
}

fn reference() -> Value {
    serde_json::from_slice(REFERENCE).expect("pinned owners reference")
}

fn roster(reference: &Value) -> Roster {
    serde_json::from_value(reference["reference"]["roster"].clone()).expect("pinned fixed roster")
}

fn counts(plan: &CellPlan<'_>) -> ([usize; 3], Vec<usize>, usize) {
    let mut owners = [0; 3];
    let mut partitions = vec![0; PARTITIONS];
    let mut previous = None;
    let mut streak = 0;
    let mut over_four = 0;
    for slot in &plan.slots {
        owners[slot.owner] += 1;
        partitions[slot.partitions[0]] += 1;
        streak = if previous == Some(slot.owner) {
            streak + 1
        } else {
            1
        };
        previous = Some(slot.owner);
        over_four += usize::from(slot.owner != LEADER && streak > 4);
    }
    (owners, partitions, over_four)
}

fn contract(
    archived: &Value,
    order: &str,
    name: String,
    label: char,
    phase: &CellPlan<'_>,
    prefix: bool,
    stage: &str,
) -> Value {
    let reference = &archived["reference"];
    let template = reference["blocks"]
        .as_array()
        .expect("archived blocks")
        .iter()
        .find(|row| row["name"] == name)
        .expect("archived block template");
    let mut dispatch = template["dispatch"].clone();
    dispatch["label"] = json!(label);
    dispatch["stage"] = json!(stage);
    let block = Block {
        name,
        phase: PHASE,
        count: phase.slots.len(),
        prefix,
        dispatch,
    };
    let roster = roster(archived);
    let receipt = fixed_owners::plan_contract(&block, &roster, phase).expect("valid GET contract");
    let receipt = serde_json::to_value(receipt).unwrap();
    if stage == "policy_comparison" && order == "ABBABAAB" && phase.digest() != CAP4_SHA {
        assert_eq!(serde_json::to_value(&block).unwrap(), *template);
        assert_eq!(
            receipt,
            reference["plans"][block.name.as_str()],
            "{}",
            block.name
        );
    }
    json!({ "block": block, "contract": receipt })
}

fn scheduled_ns(count: usize) -> Vec<u64> {
    (0..count)
        .map(|id| paced_offset(RATE, id as u64).as_nanos().try_into().unwrap())
        .collect()
}

fn export(output: &Path) {
    let placement = original_placement();
    let (original, cap4, warmup, order) = get_plans(&placement);
    let (original_owners, original_partitions, original_deep) = counts(&original);
    let (owners, partitions, deep) = counts(&cap4);
    assert_eq!(owners, [4_125, 4_081, 4_082]);
    assert_eq!(owners, original_owners);
    assert_eq!(partitions, original_partitions);
    assert_eq!(partitions.iter().filter(|&&q| q == 45).count(), 178);
    assert_eq!(partitions.iter().filter(|&&q| q == 46).count(), 93);
    assert_eq!((original_deep, deep), (181, 0));
    let moved = order
        .original_by_ordinal
        .iter()
        .enumerate()
        .fold([0; 3], |mut n, (new, &old)| {
            n[new.abs_diff(old)] += 1;
            n
        });
    assert_eq!(moved, [11_971, 272, 45]);
    let archived = reference();
    for (stage, filename) in [
        ("policy_comparison", "contracts.json"),
        ("aa", "aa-contracts.json"),
    ] {
        let orders = ["ABBABAAB", "BAABABBA"].map(|order| {
            let blocks = order.chars().enumerate().map(|(index, label)| {
                let warmup_name = format!("block-{index:03}-warmup");
                let measurement_name = format!("block-{index:03}-measurement");
                json!({
                    "index": index,
                    "label": label,
                    "warmup": contract(&archived, order, warmup_name, label, &warmup, true, stage),
                    "original": contract(&archived, order, measurement_name.clone(), label, &original, false, stage),
                    "cap4": contract(&archived, order, measurement_name, label, &cap4, false, stage)
                })
            }).collect::<Vec<_>>();
            json!({"order":order, "blocks":blocks})
        });
        fixed_owners::save(
            &output.join(filename),
            &json!({
                "schema_version": 1,
                "diagnostic_only": true,
                "qualification": false,
                "orders": orders,
            }),
        )
        .unwrap();
    }
    export_calibration(output, &archived, &original, &cap4, &warmup, &order);
    fixed_owners::save(&output.join("plan-original.json"), &original).unwrap();
    fixed_owners::save(&output.join("plan-cap4.json"), &cap4).unwrap();
    fixed_owners::save(&output.join("warmup.json"), &warmup).unwrap();
    fixed_owners::save(
        &output.join("order.json"),
        &json!({
            "source_plan_sha256": original.digest(),
            "cap4_plan_sha256": cap4.digest(),
            "warmup_plan_sha256": warmup.digest(),
            "ordinal_csv_sha256": crate::sha256_hex(ORDINAL),
            "original_by_ordinal": order.original_by_ordinal,
            "ordinal_by_original": order.ordinal_by_original,
            "scheduled_ns": scheduled_ns(COUNT)
        }),
    )
    .unwrap();
}

fn evidence_path(name: &str) -> PathBuf {
    let path = PathBuf::from(
        std::env::var_os(name).expect("required absolute diagnostic output directory"),
    );
    assert!(path.is_absolute() && path.is_dir());
    assert_eq!(
        path.read_dir().unwrap().count(),
        0,
        "fresh empty evidence directory required"
    );
    path
}

mod tests {
    use super::*;

    #[test]
    #[ignore = "writes §176a plans to a fresh local evidence directory"]
    fn od7_order176a_plans() {
        export(&evidence_path("HC_OD7_ORDER176A_OUTPUT"));
    }

    #[test]
    fn od7_order176a_rejects_bad_inputs() {
        let placement = original_placement();
        let original = new_plan(&placement, COUNT);
        let mut valid = read_order(&original, ORDINAL).unwrap();
        let mut missing = valid.original_by_ordinal.clone();
        missing.pop();
        assert!(validate_order(&original, missing)
            .unwrap_err()
            .contains("count"));
        let mut replacement = valid.original_by_ordinal.clone();
        replacement[0] = COUNT;
        assert!(validate_order(&original, replacement)
            .unwrap_err()
            .contains("unknown"));
        let mut duplicate = valid.original_by_ordinal.clone();
        duplicate[1] = duplicate[0];
        assert!(validate_order(&original, duplicate)
            .unwrap_err()
            .contains("duplicate"));
        let mut wrong_round = valid.original_by_ordinal.clone();
        wrong_round.swap(0, PARTITIONS);
        assert!(validate_order(&original, wrong_round)
            .unwrap_err()
            .contains("round"));
        let a = original.slots[valid.original_by_ordinal[0]].owner;
        let next = valid
            .original_by_ordinal
            .iter()
            .skip(1)
            .position(|&id| original.slots[id].owner == a)
            .unwrap()
            + 1;
        valid.original_by_ordinal.swap(0, next);
        assert!(validate_order(&original, valid.original_by_ordinal)
            .unwrap_err()
            .contains("owner"));
        let original_order = (0..COUNT).collect();
        assert!(validate_order(&original, original_order)
            .unwrap_err()
            .contains("four"));
        let messed =
            String::from_utf8(ORDINAL.to_vec())
                .unwrap()
                .replacen("0,0,2,113,0", "0,0,2,114,0", 1);
        assert!(read_order(&original, messed.as_bytes())
            .unwrap_err()
            .contains("disagrees"));
        let partition_keys: std::collections::BTreeSet<_> =
            original.keys.iter().flatten().collect();
        assert_eq!(partition_keys.len(), PARTITIONS);
    }
}

#[cfg(feature = "od7-read-trace")]
mod loopback {
    use std::{sync::atomic::AtomicBool, time::Duration};

    use hydracache_client_hc2::{GrpcQuickAckTriggerSnapshot, Hc2Client};
    use tokio::time::Instant;

    use super::*;
    use crate::imap_od7::{
        ack_receipt::Variant,
        ax42_timer::{AbsolutePacer, Clock},
        measurement::{run_pair_phase, Attempt, Completion, DispatchTrace, Mode, PairObservation},
        planned::{self, Run},
    };

    const LIMIT: usize = 1_024;

    fn counters(record: GrpcQuickAckTriggerSnapshot) -> Value {
        json!({
            "attempts": record.attempts,
            "successes": record.successes,
            "failures": record.failures,
            "unbound": record.unbound,
            "skipped": record.skipped,
        })
    }

    struct MemberLogs<'a> {
        root: &'a Path,
        output: &'a Path,
    }

    impl Drop for MemberLogs<'_> {
        fn drop(&mut self) {
            for slot in 0..3 {
                let name = format!("member-{slot}.log");
                let path = self.root.join(&name);
                if path.is_file() {
                    let result = (|| {
                        let mut input = std::fs::File::open(path)?;
                        let mut output = std::fs::File::create_new(self.output.join(name))?;
                        std::io::copy(&mut input, &mut output)
                    })();
                    if let Err(error) = result {
                        eprintln!("unable to preserve local member {slot} log: {error}");
                    }
                }
            }
        }
    }

    async fn map_boundary(
        output: &Path,
        http: &reqwest::Client,
        roster: &Roster,
        archived: &Value,
        pinned: &Placement,
        label: String,
    ) -> bool {
        let check = fixed_owners::order176a_observe(http, roster, archived, pinned).await;
        fixed_owners::save(&output.join(format!("owners-{label}.json")), &check).unwrap();
        check.as_ref().is_ok_and(|value| value["passed"] == true)
    }

    async fn execute(
        output: &Path,
        name: &str,
        plan: &CellPlan<'_>,
        clients: &[Hc2Client],
        rate: f64,
    ) -> bool {
        let n = plan.slots.len();
        let clock = Clock::capture(Duration::from_millis(5));
        let mut timer =
            match AbsolutePacer::start_on(clock, n, rate, None) {
                Ok(timer) => timer,
                Err(error) => {
                    fixed_owners::save(&output.join(format!("loopback-{name}.json")), &json!({
                    "schema_version": 1, "diagnostic_only": true, "qualification": false,
                    "plan_sha256": plan.digest(), "rate": rate, "phase": null, "clock": clock,
                    "issue": error.to_string(), "passed": false,
                })).unwrap();
                    return false;
                }
            };
        let run = Run::new_for_order_smoke(plan, clients);
        let mut dispatch = DispatchTrace::with_capacity(n);
        let mut stop_reason = None;
        let phase = run_pair_phase(
            n,
            Mode::Paced { rate },
            LIMIT,
            Completion::Rpc,
            PairObservation {
                clock,
                timer: Some(&mut timer),
                stop: &AtomicBool::new(false),
                at_window_end: &mut || {},
                stop_reason: &mut stop_reason,
            },
            &mut dispatch,
            |row: Attempt, start: Instant| {
                let run = run.clone();
                async move { run.operation(row, start).await }
            },
        )
        .await;
        let timer = timer.finish();
        let offset: Vec<_> = (0..n)
            .map(|id| paced_offset(rate, id as u64).as_nanos() as u64)
            .collect();
        let expected_value = crate::sha256_hex(&planned::payload(SEED, VALUE_BYTES, 0));
        let mut seen = vec![false; n];
        let rows_ok = phase.attempts.iter().all(|row| {
            let at = row.id as usize;
            let Some(slot) = plan.slots.get(at) else {
                return false;
            };
            let key = plan.keys[slot.partitions[0]][0].as_bytes();
            !std::mem::replace(&mut seen[at], true)
                && row.scheduled_ns == offset[at]
                && row.owner_slot == Some(slot.owner)
                && row.endpoint_slot == Some(slot.endpoint)
                && row.observed_value_sha256.as_ref() == Some(&expected_value)
                && row.read_key_sha256.as_ref() == Some(&crate::sha256_hex(key))
                && row.sample().is_some()
        });
        let passed = phase.samples().is_some()
            && rows_ok
            && seen.into_iter().all(|hit| hit)
            && timer.producer_terminal == "completed"
            && timer.error.is_none()
            && stop_reason.is_none();
        fixed_owners::save(
            &output.join(format!("loopback-{name}.json")),
            &json!({
                "schema_version": 1,
                "diagnostic_only": true,
                "qualification": false,
                "plan_sha256": plan.digest(),
                "clock": clock,
                "rate": rate,
                "phase": phase,
                "dispatch": dispatch,
                "timer": timer,
                "stop_reason": stop_reason,
                "passed": passed,
            }),
        )
        .unwrap();

        if !passed {
            eprintln!("local SDK failed {name}: {}", phase.error());
        }
        passed
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
    #[ignore = "explicit local three-process §176a smoke only"]
    async fn od7_order176a_loopback() {
        let output = evidence_path("HC_OD7_ORDER176A_LOOPBACK");
        assert_eq!(
            std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref(),
            Ok("1")
        );
        let profile = std::env::var("HC_OD7_ORDER176A_VARIANT").expect("explicit local profile");
        assert!(
            matches!(profile.as_str(), "original" | "cap4"),
            "unknown local profile"
        );
        let rate_mode = std::env::var("HC_OD7_ORDER176A_RATE").expect("explicit local rate");
        let rate = match rate_mode.as_str() {
            "full" => RATE,
            "quarter" => RATE / 4.0,
            _ => panic!("local rate requires full or quarter"),
        };
        let _guard = crate::async_daemon_process_guard().await;
        let scratch = tempfile::Builder::new()
            .prefix("od7-order176a-private-")
            .tempdir_in(output.parent().unwrap())
            .expect("local ephemeral state for member files and PKI");
        let pinned = original_placement();
        let archived = reference();

        let (control, cap4, warmup, _order) = get_plans(&pinned);
        let plan = if profile == "original" {
            &control
        } else {
            &cap4
        };
        fixed_owners::save(
            &output.join("loopback-config.json"),
            &json!({
                "schema_version": 1, "diagnostic_only": true, "qualification": false,
                "profile": profile, "rate_mode": rate_mode, "rate": rate,
                "measurement_plan_sha256": plan.digest(), "warmup_plan_sha256": warmup.digest(),
                "limit": LIMIT, "warmup_gets": WARMUP_COUNT, "planned_gets": COUNT,
            }),
        )
        .unwrap();
        let root = scratch.path().join("cluster");
        let _logs = MemberLogs {
            root: &root,
            output: &output,
        };
        crate::od7_s2::begin(&output).expect("fresh private S2 startup directory");
        let cluster = crate::MemberCluster::start_fixture(
            "od7-order176a-local",
            &crate::pki(),
            crate::MemberOptions {
                artifact_root: Some(root.clone()),
                minimum_owned_partitions: 8,
                fixed_owners: Some(roster(&archived)),
                quickack_policy: Some(Variant::E.policy()),
                ..Default::default()
            },
        )
        .await;
        assert!(cluster
            .spec
            .addresses
            .iter()
            .all(|address| address.ip().is_loopback()));

        let s2 = crate::od7_s2::verified(&cluster.daemons);
        if let Err(error) = &s2 {
            fixed_owners::save(&output.join("s2-admission-error.json"), &error).unwrap();
        }
        let s2 = s2.expect("original S2 startup evidence");
        fixed_owners::save(&output.join("s2-admission.json"), &s2).unwrap();
        assert_eq!(cluster.adapters.len(), 3);
        assert!(cluster
            .adapters
            .iter()
            .all(|a| a.quickack_policy() == Variant::E.policy()));
        let http = reqwest::Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(2))
            .build()
            .unwrap();
        let roster = roster(&archived);
        assert_eq!(cluster.spec.addresses, roster.addresses());
        assert_eq!(cluster.spec.names, roster.identities);
        let map_boundary = |label: &str| {
            map_boundary(
                &output,
                &http,
                &roster,
                &archived,
                &pinned,
                label.to_owned(),
            )
        };

        assert!(
            map_boundary("initial").await,
            "initial local owner map differs"
        );
        tokio::time::sleep(Duration::from_millis(500)).await;
        assert!(
            map_boundary("preload").await,
            "local owner map differs before preload"
        );
        let preload = planned::preload(&control, &cluster.clients).await;
        fixed_owners::save(&output.join("loopback-preload.json"), &preload).unwrap();
        assert_eq!(preload.expect("populate 271 exact keys"), PARTITIONS);
        let before_quickack: Vec<_> = cluster
            .adapters
            .iter()
            .map(|a| a.quickack_metrics())
            .collect();
        let before_warmup = map_boundary("before-warmup").await;
        let warmup_ok = if before_warmup {
            execute(
                &output,
                &format!("{profile}-warmup"),
                &warmup,
                &cluster.clients,
                rate,
            )
            .await
        } else {
            false
        };
        let before_measurement = map_boundary("before-measurement").await;
        let measurement_issued = warmup_ok && before_measurement;
        let measurement_ok = if measurement_issued {
            execute(
                &output,
                &format!("{profile}-measurement"),
                plan,
                &cluster.clients,
                rate,
            )
            .await
        } else {
            false
        };
        let final_map = map_boundary("final").await;
        let stable = before_warmup && before_measurement && final_map;
        let s2_end = crate::od7_s2::verified(&cluster.daemons);
        fixed_owners::save(&output.join("s2-final.json"), &s2_end).unwrap();
        let same_s2 = s2_end.as_ref().is_ok_and(|value| value == &s2);
        let (measurement_owners, _, _) = counts(plan);
        let (warmup_owners, _, _) = counts(&warmup);
        let mut quickack_good = true;
        let quickack: Vec<_> = cluster.adapters.iter().enumerate().map(|(slot, adapter)| {
            let from = before_quickack[slot];
            let to = adapter.quickack_metrics();
            let expected = (measurement_owners[slot] + warmup_owners[slot]) as u64;
            let good = to.value.attempts.checked_sub(from.value.attempts) == Some(expected)
                && to.value.successes.checked_sub(from.value.successes) == Some(expected)
                && to.value.failures == from.value.failures
                && to.value.unbound == from.value.unbound
                && to.value.skipped == from.value.skipped
                && to.window_update.failures == from.window_update.failures
                && to.window_update.unbound == from.window_update.unbound;
            quickack_good &= good;
            json!({
                "slot": slot, "value_attempts_expected": expected,
                "before": {"value": counters(from.value), "window_update": counters(from.window_update)},
                "after": {"value": counters(to.value), "window_update": counters(to.window_update)},
                "passed": good,
            })
        }).collect();
        fixed_owners::save(
            &output.join("loopback.json"),
            &json!({
                "diagnostic_only": true,
                "qualification": false,
                "measurement_comparison": false,
                "request_keys_audited": true,
                "timer_cpu_pinned": false,
                "quickack_variant": "E",
                "preloaded": PARTITIONS,
                "placement_stable": stable,

                "profile": profile,
                "rate_mode": rate_mode,
                "rate": rate,
                "warmup_passed": warmup_ok,
                "measurement_issued": measurement_issued,
                "measurement_passed": measurement_ok,
                "owner_pairs_match_at_all_boundaries": stable,
                "quickack": quickack,
                "s2_startup_identity_stable": same_s2,
                "complete": warmup_ok && measurement_ok && stable && same_s2 && quickack_good,
            }),
        )
        .unwrap();

        assert!(stable, "local owner topology changed");
        assert!(
            warmup_ok,
            "local warmup failed, see immutable phase evidence"
        );
        assert!(
            measurement_ok,
            "local measurement failed, see immutable phase evidence"
        );
        assert!(same_s2, "S2 startup identity changed");
        assert!(
            quickack_good,
            "local QUICKACK deltas differ from successful owner GETs"
        );
    }
}

fn prefix<'a>(plan: &CellPlan<'a>, n: usize) -> CellPlan<'a> {
    CellPlan {
        slots: plan.slots[..n].to_vec(),
        keys: plan.keys.clone(),
        ..*plan
    }
}

fn export_calibration(
    output: &Path,
    archived: &Value,
    original: &CellPlan<'_>,
    cap4: &CellPlan<'_>,
    warmup: &CellPlan<'_>,
    order: &Ordinal,
) {
    let source = prefix(original, WARMUP_COUNT);
    let alternative = prefix(cap4, WARMUP_COUNT);
    let warmup = prefix(warmup, PARTITIONS);
    let short = &order.original_by_ordinal[..WARMUP_COUNT];
    let mut ids = short.to_vec();
    ids.sort_unstable();
    assert!(ids.into_iter().eq(0..WARMUP_COUNT));
    assert_eq!(
        short
            .iter()
            .enumerate()
            .filter(|(i, id)| *i != **id)
            .count(),
        28,
    );
    let (a_owners, a_parts, _) = counts(&source);
    let (b_owners, b_parts, deep) = counts(&alternative);
    assert_eq!(a_owners, [347, 340, 337]);
    assert_eq!(a_owners, b_owners);
    assert_eq!(a_parts, b_parts);
    assert_eq!(deep, 0);
    assert!(counts(&warmup).1.into_iter().all(|count| count == 1));

    let roster = roster(archived);
    let make = |index, label, name, plan: &CellPlan<'_>, is_warmup| {
        let template = &archived["reference"]["blocks"][0]["dispatch"];
        let mut dispatch = template.clone();
        dispatch["label"] = json!(label);
        dispatch["stage"] = json!("calibration");
        let block = Block {
            name: format!("block-{index:03}-{name}"),
            phase: PHASE,
            count: plan.slots.len(),
            prefix: is_warmup,
            dispatch,
        };
        let row = fixed_owners::plan_contract(&block, &roster, plan).unwrap();
        json!({"block": block, "contract": row})
    };
    let orders = [("original", source), ("cap4", alternative)].map(|(profile, plan)| {
        let blocks = "ABBA"
            .chars()
            .enumerate()
            .map(|(i, label)| {
                json!({
                    "index": i, "label": label,
                    "warmup": make(i, label, "warmup", &warmup, true),
                    "measurement": make(i, label, "measurement", &plan, false),
                })
            })
            .collect::<Vec<_>>();
        json!({"profile": profile, "plan_sha256": plan.digest(), "blocks": blocks})
    });
    let receipt = json!({
        "schema_version": 1,
        "diagnostic_only": true,
        "qualification": false,
        "issued": false,
        "order": "ABBA",
        "warmup_plan_sha256": warmup.digest(),
        "warmup_count": PARTITIONS,
        "measurement_count": WARMUP_COUNT,
        "measurement_owner_counts": a_owners,
        "cap4_moved": 28,
        "orders": orders,
    });
    fixed_owners::save(&output.join("calibration.json"), &receipt).unwrap();
}
