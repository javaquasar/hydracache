//! Execution of an immutable OD-7 plan, with one completion signal per slot.

use std::sync::Arc;
use std::time::Duration;

use bytes::Bytes;
use hydracache_client_hc2::{BatchItemOutcome, BatchItemState, BatchOperation, Hc2Client};
use serde::Serialize;
use tokio::sync::watch;
use tokio::time::Instant;

use super::measurement::{
    ns, run_phase_at, run_phase_observed, Attempt, DispatchTrace, Issue, Mode, Phase, Rpc,
};
use super::require_mutation;
use super::schedule::{CellPlan, Operation, Slot};

const KEY_WAIT: Duration = Duration::from_millis(500);

#[derive(Clone, Copy, PartialEq, Eq)]
enum Completion {
    Pending,
    Settled,
    Failed,
}

struct Settlement<'a>(&'a watch::Sender<Completion>);

impl Drop for Settlement<'_> {
    fn drop(&mut self) {
        self.0.send_if_modified(|state| {
            if *state != Completion::Pending {
                return false;
            }
            *state = Completion::Failed;
            true
        });
    }
}

pub(super) async fn preload(
    plan: &CellPlan<'_>,
    clients: &[Hc2Client],
) -> Result<usize, (usize, Issue)> {
    #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
    crate::imap_od7::idle_guard::entering(crate::imap_od7::idle_guard::Path::PlannedPreload);
    if plan.family == "bulk_group" {
        // Every bulk write has a distinct value tag and uses phase-private keys.
        return Ok(0);
    }
    let value = payload(plan.seed, plan.payload_bytes, 0);
    let mut keys = std::collections::BTreeMap::new();
    for slot in &plan.slots {
        keys.entry(slot.partitions[0]).or_insert(slot.endpoint);
    }
    for (&partition, &endpoint) in &keys {
        let response = clients[endpoint]
            .put(
                plan.keys[partition][0].clone().into(),
                value.clone(),
                None,
                None,
            )
            .await;
        require_mutation(response).map_err(|issue| (partition, issue))?;
    }
    Ok(keys.len())
}

pub(super) async fn execute(
    plan: &CellPlan<'_>,
    clients: &[Hc2Client],
    mode: Mode,
    limit: usize,
) -> Phase {
    execute_with_trace(plan, clients, mode, limit, None).await
}

#[cfg(target_os = "linux")]
pub(super) async fn execute_observed(
    plan: &CellPlan<'_>,
    clients: &[Hc2Client],
    mode: Mode,
    limit: usize,
    trace: &mut DispatchTrace,
) -> Phase {
    execute_with_trace(plan, clients, mode, limit, Some(trace)).await
}

async fn execute_with_trace(
    plan: &CellPlan<'_>,
    clients: &[Hc2Client],
    mode: Mode,
    limit: usize,
    trace: Option<&mut DispatchTrace>,
) -> Phase {
    let run = Run::new(plan, clients);
    let start = Instant::now();
    let operation = |row, start| {
        let run = run.clone();
        async move { run.operation(row, start).await }
    };
    let count = plan.slots.len();
    match trace {
        Some(trace) => {
            run_phase_observed(
                count,
                mode,
                limit,
                start,
                super::measurement::Completion::Rpc,
                trace,
                operation,
            )
            .await
        }
        None => run_phase_at(count, mode, limit, start, None, operation).await,
    }
}

impl Run {
    pub(super) fn new(plan: &CellPlan<'_>, clients: &[Hc2Client]) -> Arc<Self> {
        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        crate::imap_od7::idle_guard::entering(crate::imap_od7::idle_guard::Path::Dispatch);
        Arc::new(Self {
            clients: clients.to_vec(),
            slots: plan.slots.clone(),
            keys: plan
                .keys
                .iter()
                .map(|keys| keys.iter().cloned().map(Bytes::from).collect())
                .collect(),
            signals: (0..plan.slots.len())
                .map(|_| watch::Sender::new(Completion::Pending))
                .collect(),
            seed: plan.seed,
            payload_bytes: plan.payload_bytes,
            epoch: plan.placement.leader.epoch,
        })
    }
}

pub(super) struct Run {
    clients: Vec<Hc2Client>,
    slots: Vec<Slot>,
    keys: Vec<Vec<Bytes>>,
    signals: Vec<watch::Sender<Completion>>,
    seed: u64,
    payload_bytes: usize,
    epoch: u64,
}

impl Run {
    pub(super) async fn operation(&self, mut row: Attempt, start: Instant) -> Attempt {
        let slot = &self.slots[row.id as usize];
        let done = Settlement(&self.signals[slot.id]);
        row.worker_start_ns = Some(ns(start.elapsed()));
        row.owner_slot = Some(slot.owner);
        if let Err(issue) = wait_for_predecessors(&self.signals, &slot.predecessors).await {
            row.issue = Some(issue);
        } else {
            row.key_ready_ns = Some(ns(start.elapsed()));
            let result = self.invoke(slot, &mut row, start).await;
            row.primary.issue = result.err();
            if row.failure().is_none() && slot.operation != Operation::Get {
                row.key_return_ns = Some(ns(start.elapsed()));
            }
        }
        row.done_ns = Some(ns(start.elapsed()));
        if row.failure().is_none() {
            done.0.send_replace(Completion::Settled);
        }
        row
    }

    async fn invoke(&self, slot: &Slot, row: &mut Attempt, start: Instant) -> Result<(), Issue> {
        let client = &self.clients[slot.endpoint];
        row.endpoint_slot = Some(slot.endpoint);
        let key = self.keys[slot.partitions[0]][0].clone();
        let value = |tag| payload(self.seed, self.payload_bytes, tag);
        match slot.operation {
            Operation::Get => {
                row.primary.start_ns = Some(ns(start.elapsed()));
                let result = client.get(key, None).await;
                row.primary.reply_ns = Some(ns(start.elapsed()));
                let got = result
                    .map_err(|error| Issue::sdk(error, false))?
                    .ok_or(Issue::MissingValue)?;
                row.observed_value_sha256 = Some(crate::sha256_hex(&got.value));
                if got.value != value(0) {
                    return Err(Issue::WrongValue);
                }
            }
            Operation::Delete | Operation::Put => {
                row.mutation_key_sha256 = Some(crate::sha256_hex(&key));
                let put_value =
                    (slot.operation == Operation::Put).then(|| value(slot.use_index + 1));
                row.primary.start_ns = Some(ns(start.elapsed()));
                let result = if let Some(value) = put_value {
                    row.mutation_method = Some("put");
                    client.put(key, value, None, None).await
                } else {
                    row.mutation_method = Some("delete");
                    client.delete(key, None).await
                };
                row.primary.reply_ns = Some(ns(start.elapsed()));
                require_mutation(result)?;
            }
            Operation::CompareAndSet | Operation::RemoveAndRestore => {
                let expected = value(slot.use_index);
                let replacement = value(slot.use_index + 1);
                let remove = slot.operation == Operation::RemoveAndRestore;
                row.primary.start_ns = Some(ns(start.elapsed()));
                let result = if remove {
                    client.remove_if_value(key.clone(), expected, None).await
                } else {
                    client
                        .compare_and_set(key.clone(), expected, replacement.clone(), None, None)
                        .await
                };
                row.primary.reply_ns = Some(ns(start.elapsed()));
                require_mutation(result)?;
                if remove {
                    let restore = row.restore.insert(Rpc::default());
                    restore.start_ns = Some(ns(start.elapsed()));
                    let result = client.put(key, replacement, None, None).await;
                    restore.reply_ns = Some(ns(start.elapsed()));
                    restore.issue = require_mutation(result).err();
                }
            }
            Operation::BatchPut => {
                let partitions: Vec<_> = slot.partitions.iter().flat_map(|&p| [p, p]).collect();
                let operations = partitions
                    .iter()
                    .enumerate()
                    .map(|(item, &p)| BatchOperation::Put {
                        key: self.keys[p][item % 2].clone(),
                        value: value((slot.id as u64) * 16 + item as u64 + 1),
                        ttl: None,
                    })
                    .collect();
                row.primary.start_ns = Some(ns(start.elapsed()));
                let result = client.batch_outcomes(operations, None).await;
                row.primary.reply_ns = Some(ns(start.elapsed()));
                let outcomes = result.map_err(|error| Issue::sdk(error, true))?;
                let evidence = inspect_batch(&partitions, self.epoch, &outcomes);
                let failed = evidence
                    .iter()
                    .find(|item| item.issue.is_some())
                    .map(|item| item.id);
                row.batch_items = Some(evidence);
                if let Some(item) = failed {
                    return Err(Issue::BatchEvidence { item });
                }
            }
        }
        Ok(())
    }
}

pub(super) fn payload(seed: u64, size: usize, tag: u64) -> Bytes {
    let mut bytes = vec![0; size];
    bytes[..8].copy_from_slice(&seed.to_be_bytes());
    bytes[8..16].copy_from_slice(&tag.to_be_bytes());
    Bytes::from(bytes)
}

pub(super) async fn verify_bulk_readback(plan: &CellPlan<'_>, clients: &[Hc2Client]) {
    // This control uses one batch per plan so no later value can replace it.
    let slot = &plan.slots[0];
    for (i, &partition) in slot.partitions.iter().enumerate() {
        for item in 0..2 {
            let key = plan.keys[partition][item].clone();
            let result = clients[slot.endpoint]
                .get(Bytes::from(key), None)
                .await
                .unwrap()
                .unwrap();
            assert_eq!(
                result.value,
                payload(plan.seed, plan.payload_bytes, (2 * i + item + 1) as u64)
            );
        }
    }
}

async fn wait_for_predecessors(
    signals: &[watch::Sender<Completion>],
    prior: &[usize],
) -> Result<(), Issue> {
    // Admission follows ascending slot order and all dependencies point back.
    // A worker can only wait for a slot already admitted or settled.
    let deadline = Instant::now() + KEY_WAIT;
    for &id in prior {
        let mut state = signals[id].subscribe();
        let result = tokio::time::timeout_at(
            deadline,
            state.wait_for(|state| *state != Completion::Pending),
        )
        .await;
        match result {
            Ok(Ok(state)) if *state == Completion::Settled => {}
            Ok(_) => return Err(Issue::PredecessorFailed { id }),
            Err(_) => return Err(Issue::PredecessorTimeout { id }),
        }
    }
    Ok(())
}

#[derive(Debug, Serialize)]
pub(super) struct ItemEvidence {
    pub(super) id: usize,
    expected_partition: Option<usize>,
    received_id: Option<u32>,
    topology_epoch: Option<u64>,
    partition: Option<u32>,
    state: Option<String>,
    epoch: Option<u64>,
    version: Option<u64>,
    applied: Option<bool>,
    sdk_issue: Option<Issue>,
    pub(super) issue: Option<&'static str>,
}

pub(super) fn inspect_batch(
    partitions: &[usize],
    expected_epoch: u64,
    outcomes: &[BatchItemOutcome],
) -> Vec<ItemEvidence> {
    let mut last = std::collections::BTreeMap::new();
    (0..partitions.len().max(outcomes.len()))
        .map(|i| {
            let mut item = ItemEvidence {
                id: i + 1,
                expected_partition: partitions.get(i).copied(),
                received_id: None,
                topology_epoch: None,
                partition: None,
                state: None,
                epoch: None,
                version: None,
                applied: None,
                sdk_issue: None,
                issue: None,
            };
            let Some(outcome) = outcomes.get(i) else {
                item.issue = Some("missing_result");
                return item;
            };
            item.received_id = Some(outcome.item_id);
            item.topology_epoch = Some(outcome.topology_epoch);
            if let Some(receipt) = outcome.receipt {
                item.partition = Some(receipt.partition_id);
                item.state = Some(format!("{:?}", receipt.state));
                item.epoch = receipt.applied.map(|proof| proof.epoch);
                item.version = receipt.applied.map(|proof| proof.version);
            }
            match &outcome.result {
                Ok(result) => item.applied = result.mutation.as_ref().map(|m| m.applied),
                Err(error) => item.sdk_issue = Some(Issue::sdk(error.clone(), true)),
            }
            item.issue = match (item.expected_partition, &outcome.result, outcome.receipt) {
                (None, _, _) => Some("extra_result"),
                (_, _, _) if outcome.item_id as usize != item.id => Some("result_id"),
                (_, Ok(result), _) if result.item_id as usize != item.id => Some("result_id"),
                (_, _, None) => Some("missing_receipt"),
                (_, _, Some(receipt)) if receipt.state != BatchItemState::Confirmed => {
                    Some("receipt_state")
                }
                (Some(p), _, Some(receipt)) if receipt.partition_id as usize != p => {
                    Some("partition")
                }
                (_, Err(_), _) => Some("sdk_result"),
                (_, _, _) if item.applied != Some(true) => Some("not_applied"),
                // A busy endpoint can have no fully applied metadata snapshot
                // when returning the batch. Keep that zero separately from the
                // per-mutation applied proof, which is mandatory.
                (_, _, _)
                    if item.topology_epoch != Some(0)
                        && item.topology_epoch != Some(expected_epoch) =>
                {
                    Some("topology_epoch")
                }
                (_, _, _) if item.epoch != Some(expected_epoch) => Some("applied_epoch"),
                (Some(p), _, _) => match item.version {
                    Some(version)
                        if version > 0 && last.get(&p).is_none_or(|&before| version > before) =>
                    {
                        last.insert(p, version);
                        None
                    }
                    _ => Some("version_order"),
                },
            };
            item
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use hydracache_client_hc2::{
        AppliedVersion, BatchItemReceipt, BatchItemResult, ClientError, ErrorCode, MutationResult,
        RetryAdvice,
    };

    fn successful() -> (Vec<usize>, Vec<BatchItemOutcome>) {
        let partitions: Vec<_> = (0..16).map(|item| item / 2).collect();
        let items = partitions
            .iter()
            .enumerate()
            .map(|(i, &p)| BatchItemOutcome {
                item_id: i as u32 + 1,
                topology_epoch: 3,
                result: Ok(BatchItemResult {
                    item_id: i as u32 + 1,
                    value: None,
                    mutation: Some(MutationResult { applied: true }),
                }),
                receipt: Some(BatchItemReceipt {
                    partition_id: p as u32,
                    state: BatchItemState::Confirmed,
                    applied: Some(AppliedVersion {
                        epoch: 3,
                        version: 5 + (i % 2) as u64,
                    }),
                }),
            })
            .collect();
        (partitions, items)
    }

    #[test]
    fn h32_checks_receipts_and_preserves_partial_items() {
        let (partitions, mut items) = successful();
        items[0].topology_epoch = 0;
        assert!(inspect_batch(&partitions, 3, &items)
            .iter()
            .all(|i| i.issue.is_none()));
        for (case, expected) in [
            ("missing", "missing_receipt"),
            ("id", "result_id"),
            ("partition", "partition"),
            ("version", "version_order"),
            ("same", "version_order"),
            ("stale", "applied_epoch"),
            ("epoch", "topology_epoch"),
            ("unknown", "receipt_state"),
            ("not", "receipt_state"),
            ("unapplied", "not_applied"),
            ("sdk", "sdk_result"),
        ] {
            let (_, mut bad) = successful();
            let row = &mut bad[1];
            let proof = row.receipt.as_mut().unwrap();
            match case {
                "missing" => row.receipt = None,
                "id" => row.item_id += 1,
                "partition" => proof.partition_id += 1,
                "version" => proof.applied.as_mut().unwrap().version = 4,
                "same" => proof.applied.as_mut().unwrap().version = 5,
                "stale" => proof.applied.as_mut().unwrap().epoch = 2,
                "epoch" => row.topology_epoch += 1,
                "unknown" => proof.state = BatchItemState::OutcomeUnknown,
                "not" => proof.state = BatchItemState::NotApplied,
                "unapplied" => {
                    row.result
                        .as_mut()
                        .unwrap()
                        .mutation
                        .as_mut()
                        .unwrap()
                        .applied = false
                }
                "sdk" => {
                    row.result = Err(ClientError::new(
                        ErrorCode::Unavailable,
                        RetryAdvice::Never,
                        "test",
                    ))
                }
                _ => unreachable!(),
            }
            let checks = inspect_batch(&partitions, 3, &bad);
            assert_eq!(checks[1].issue, Some(expected));
            assert_eq!(checks[1].id, 2);
            assert!(checks[15].issue.is_none());
        }
        assert_eq!(
            inspect_batch(&partitions, 3, &items[..15])[15].issue,
            Some("missing_result")
        );
        for row in &mut items {
            row.receipt = None;
        }
        assert!(inspect_batch(&partitions, 3, &items)
            .iter()
            .all(|i| i.issue == Some("missing_receipt")));
    }

    #[tokio::test(start_paused = true)]
    async fn h32_wait_is_bounded_and_cancelled_predecessor_cannot_release_key() {
        let signals = [watch::Sender::new(Completion::Pending)];
        assert!(matches!(
            wait_for_predecessors(&signals, &[0]).await,
            Err(Issue::PredecessorTimeout { id: 0 })
        ));
        drop(Settlement(&signals[0]));
        assert!(matches!(
            wait_for_predecessors(&signals, &[0]).await,
            Err(Issue::PredecessorFailed { id: 0 })
        ));
    }

    #[tokio::test(start_paused = true)]
    async fn h32_out_of_order_completions_keep_key_dependencies() {
        use super::super::schedule::model;
        let placement = model([96, 85, 90]);
        let cell = ("conditional", "non_owner", 128);
        let plan = CellPlan::build(&placement, cell, "reorder", 75_007, 544).unwrap();
        let digest = plan.digest();
        assert_eq!(plan.slots[271].predecessors, [0]);
        assert_eq!(plan.slots[272].predecessors, [1]);
        assert_eq!(plan.slots[271].operation, Operation::RemoveAndRestore);
        let signals: Vec<_> = (0..544)
            .map(|_| watch::Sender::new(Completion::Pending))
            .collect();
        signals[1].send_replace(Completion::Settled);
        assert!(
            wait_for_predecessors(&signals, &plan.slots[272].predecessors)
                .await
                .is_ok()
        );
        let mut delayed = std::pin::pin!(wait_for_predecessors(
            &signals,
            &plan.slots[271].predecessors
        ));
        assert!(futures_util::poll!(&mut delayed).is_pending());
        signals[0].send_replace(Completion::Settled);
        assert!(delayed.await.is_ok());
        assert_eq!(plan.digest(), digest);
        assert_eq!(plan.slots[0].partitions, plan.slots[271].partitions);
        assert_eq!(plan.slots[271].use_index, 1);
        assert_ne!(
            payload(plan.seed, plan.payload_bytes, 0),
            payload(plan.seed, plan.payload_bytes, 1)
        );
        assert_ne!(
            payload(plan.seed, plan.payload_bytes, 1),
            payload(plan.seed, plan.payload_bytes, 2)
        );
    }
}
