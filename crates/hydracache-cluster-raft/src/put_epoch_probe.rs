//! Diagnostic witnesses for PUT proposals and their applied effects.
use super::*;
use hydracache::{PartitionId, PrimaryRebalanceCommand};
use raft::storage::GetEntriesContext;
use std::sync::OnceLock;

fn one_epoch_later(old: Authority, new: Authority) -> bool {
    old.epoch.value().checked_add(1) == Some(new.epoch.value())
        && Authority {
            epoch: new.epoch,
            ..old
        } == new
}

impl PendingRead {
    pub(super) fn record_epoch_change(&self, current: Option<Authority>) {
        if let (Some(slot), Some(new)) = (&self.refresh, current) {
            if one_epoch_later(self.authority, new) {
                let _ = slot.set(new);
            }
        }
    }
}

/// A single-use permit for a different context, never a proof of authority.
pub struct RaftReadIndexRefresh<'a, S: RaftLogStore> {
    runtime: &'a RaftMetadataRuntime<S>,
    expected: Authority,
    old: ReadContext,
}

impl<'a, S: RaftLogStore> RaftReadIndexRefresh<'a, S> {
    pub fn begin(
        self,
    ) -> Result<(RaftReadIndexRequest<'a, S>, Vec<RaftWireMessage>), RaftReadIndexError> {
        self.runtime
            .issue_read_index(Some((self.expected, self.old)))
    }
}

impl<'a, S: RaftLogStore> RaftReadIndexRequest<'a, S> {
    /// Register the observer before waiting. A cancellation that raced registration
    /// leaves no witness and must fail closed.
    #[doc(hidden)]
    pub fn complete_for_put_probe(
        self,
    ) -> impl std::future::Future<
        Output = Result<RaftReadIndexProof<'a, S>, Option<RaftReadIndexRefresh<'a, S>>>,
    > {
        let runtime = self.runtime;
        let old = self.context;
        let slot = Arc::new(OnceLock::new());
        {
            let mut state = runtime.raft.lock().expect("raft metadata state poisoned");
            if let Some(pending) = state.reads.pending.get_mut(&old) {
                pending.refresh = Some(slot.clone());
            }
        }
        async move {
            self.complete().await.map_err(|_| {
                slot.get().map(|&expected| RaftReadIndexRefresh {
                    runtime,
                    expected,
                    old,
                })
            })
        }
    }
}

/// Diagnostic evidence for one admitted proposal. The caller separately verifies
/// both durable value witnesses, assignment, generation, request and deadline.
pub struct RaftPutReplyProbe<'a, S: RaftLogStore> {
    runtime: &'a RaftMetadataRuntime<S>,
    authority: Authority,
    after: u64,
    appended: Option<u64>,
    prefix: PartitionValuePrefix,
    effect: Option<EffectRegistration<'a, S>>,
}

/// In-memory observation of the exact prefix change in the original authority.
/// Indices identify the entry and the first entry in its apply invocation.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RaftPutEffectApplyObservation {
    pub term: u64,
    pub epoch: ClusterEpoch,
    pub index: u64,
    pub batch_first_index: u64,
    pub start: Option<RaftPutStartApplyObservation>,
}

/// The following disjoint Start, recorded in its own apply position.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RaftPutStartApplyObservation {
    pub epoch: ClusterEpoch,
    pub index: u64,
    pub batch_first_index: u64,
}

impl<'a, S: RaftLogStore> RaftValueWriteFence<'a, S> {
    /// Diagnostic only. The caller must attest that prepare did not reuse a pending
    /// mutation. An error after propose is ambiguous and must never trigger replay.
    #[doc(hidden)]
    pub fn propose_for_leader_probe(
        self,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        reused_pending: bool,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> Result<RaftPutReplyProbe<'a, S>, RaftReadIndexError> {
        use RaftReadIndexError::Unavailable;
        let runtime = self.0.runtime;
        let authority = self.0.authority;
        let mut state = runtime.raft.lock().expect("raft metadata state poisoned");
        let raft = &state.raw_node.raft;
        let after = state.applied_index;
        if reused_pending
            || raft.state != StateRole::Leader
            || raft.leader_id != raft.id
            || raft.hard_state().commit != after
            || raft.raft_log.last_index() != after
            || raft.raft_log.store.last_index().ok() != Some(after)
        {
            return Err(Unavailable);
        }
        let index = after.checked_add(1).ok_or(Unavailable)?;
        let end = index.checked_add(1).ok_or(Unavailable)?;
        self.propose_locked(&mut state, prefix, prior, ready)?;
        let raft = &state.raw_node.raft;
        if state.read_authority() != Some(authority)
            || raft.state != StateRole::Leader
            || raft.raft_log.last_index() != index
            || raft.raft_log.store.last_index().ok() != Some(index)
        {
            return Err(Unavailable);
        }
        let entries = raft
            .raft_log
            .store
            .entries(index, end, None, GetEntriesContext::empty(false))
            .map_err(|_| Unavailable)?;
        let [entry] = entries.as_slice() else {
            return Err(Unavailable);
        };
        let command = RaftMetadataCommand::CommitValuePrefix(prefix);
        let encoded = crate::encode_envelope(&RaftMetadataCommandEnvelope {
            command_id: command_id_for(&command),
            command,
        });
        if entry.term != authority.term
            || entry.index != index
            || entry.get_entry_type() != crate::EntryType::EntryNormal
            || entry.data != encoded
        {
            return Err(Unavailable);
        }
        Ok(RaftPutReplyProbe {
            runtime,
            authority,
            after,
            appended: Some(index),
            prefix,
            effect: None,
        })
    }

    #[doc(hidden)]
    pub fn propose_for_put_probe(
        self,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> Result<RaftPutReplyProbe<'a, S>, RaftReadIndexError> {
        let runtime = self.0.runtime;
        let authority = self.0.authority;
        let mut after = None;
        self.propose(prefix, prior, |view| {
            after = Some(view.applied_index);
            view.applied_index == view.commit_index && ready(view)
        })?;
        Ok(RaftPutReplyProbe {
            runtime,
            authority,
            after: after.ok_or(RaftReadIndexError::Unavailable)?,
            appended: None,
            prefix,
            effect: None,
        })
    }

    /// Register the predecessor before proposing under the same apply lock.
    /// A witness describes an interval in this runtime. Another call can have
    /// proposed the command that actually changed the prefix in that interval.
    #[doc(hidden)]
    pub fn propose_for_effect_probe(
        self,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        reused_pending: bool,
        ready: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> Result<RaftPutReplyProbe<'a, S>, RaftReadIndexError> {
        use RaftReadIndexError::Unavailable;
        let runtime = self.0.runtime;
        let authority = self.0.authority;
        let mut state = runtime.raft.lock().expect("raft metadata state poisoned");
        let after = state.applied_index;
        self.0.check_authority(&state)?;
        if reused_pending
            || prefix.partition.value() >= 271
            || state.raw_node.raft.hard_state().commit != after
            || state.put_effects.prefixes.contains_key(&prefix.partition)
            || state.applied_command_ids.contains(&command_id_for(
                &RaftMetadataCommand::CommitValuePrefix(prefix),
            ))
        {
            return Err(Unavailable);
        }

        let token = Arc::new(());
        state.put_effects.authority = Some(authority);
        state.put_effects.prefixes.insert(
            prefix.partition,
            WatchedPrefix {
                token: Arc::clone(&token),
                first: None,
            },
        );
        if let Err(error) = self.propose_locked(&mut state, prefix, prior, ready) {
            state.put_effects.remove(prefix.partition, &token);
            return Err(error);
        }
        Ok(RaftPutReplyProbe {
            runtime,
            authority,
            after,
            appended: None,
            prefix,
            effect: Some(EffectRegistration {
                runtime,
                partition: prefix.partition,
                token,
                prior,
            }),
        })
    }
}

impl<S: RaftLogStore> RaftPutReplyProbe<'_, S> {
    /// A local append alone implies neither quorum commit nor a safe client ACK.
    pub fn leader_append_index(&self) -> Option<u64> {
        self.appended
    }

    pub fn matching_leader_entry(
        self,
        proof: RaftReadIndexProof<'_, S>,
        validate: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> Option<u64> {
        let expected = self.appended?;
        self.matching_entry(proof, validate)
            .filter(|index| *index == expected)
    }

    /// Report a matching command under a fresh quorum proof. An earlier identical
    /// proposal can give the same result. This index cannot authorize a reply.
    /// This small diagnostic scan under the apply lock is unsuitable for a hot path.
    pub fn matching_entry(
        self,
        proof: RaftReadIndexProof<'_, S>,
        validate: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> Option<u64> {
        if self.effect.is_some()
            || !std::ptr::eq(self.runtime, proof.runtime)
            || !one_epoch_later(self.authority, proof.authority)
        {
            return None;
        }
        let mut state = self.runtime.raft.lock().ok()?;
        proof.check_authority(&state).ok()?;
        let view = state.cached_partition_snapshot()?;
        let count = view.applied_index.checked_sub(self.after)?;
        if !(2..=32).contains(&count)
            || view.applied_index != view.commit_index
            || proof.index.get() != view.applied_index
            || view.value_prefixes.get(&self.prefix.partition) != Some(&self.prefix)
        {
            return None;
        }
        let entries = state
            .raw_node
            .raft
            .raft_log
            .store
            .entries(
                self.after.checked_add(1)?,
                view.applied_index.checked_add(1)?,
                None,
                GetEntriesContext::empty(false),
            )
            .ok()?;
        if entries.len() as u64 != count {
            return None;
        }
        let mut exact = None;
        let mut transitioned = false;
        for (offset, entry) in entries.iter().enumerate() {
            if entry.term != self.authority.term
                || entry.index != self.after + offset as u64 + 1
                || entry.get_entry_type() != crate::EntryType::EntryNormal
            {
                return None;
            }
            match crate::decode_envelope(&entry.data).ok()?.command {
                RaftMetadataCommand::CommitValuePrefix(p)
                    if p.partition != self.prefix.partition => {}
                RaftMetadataCommand::CommitValuePrefix(p)
                    if p == self.prefix && !transitioned && exact.is_none() =>
                {
                    exact = Some(entry.index);
                }
                RaftMetadataCommand::NodeLeft { epoch, .. }
                    if !transitioned && exact.is_some() && epoch == view.epoch =>
                {
                    transitioned = true;
                }
                RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Start {
                    id,
                    tasks,
                    ..
                }) if !transitioned
                    && exact.is_some()
                    && id == view.epoch
                    && tasks
                        .iter()
                        .all(|task| task.partition != self.prefix.partition) =>
                {
                    transitioned = true;
                }
                _ => return None,
            }
        }
        if transitioned && validate(&view) {
            exact
        } else {
            None
        }
    }

    /// Return the first effective application in this observation interval.
    /// The caller checks the durable images, deadline and placement using a
    /// synchronous callback that must not reenter this runtime.
    #[doc(hidden)]
    pub fn matching_effect(
        self,
        proof: RaftReadIndexProof<'_, S>,
        validate: impl FnOnce(&RaftPartitionSnapshot) -> bool,
    ) -> Option<u64> {
        if !std::ptr::eq(self.runtime, proof.runtime)
            || !one_epoch_later(self.authority, proof.authority)
        {
            return None;
        }
        let mut state = self.runtime.raft.lock().ok()?;
        proof.check_authority(&state).ok()?;
        let first = self.exact_first_effect(&state.put_effects)?;
        let start = self.following_disjoint_start(&state, first, proof.authority)?;
        if start.index > proof.index.get() {
            return None;
        }
        let view = state.cached_partition_snapshot()?;
        if view.applied_index != view.commit_index
            || proof.index.get() != view.applied_index
            || view.value_prefixes.get(&self.prefix.partition) != Some(&self.prefix)
        {
            return None;
        }
        validate(&view).then_some(first.index)
    }

    /// Inspect the local apply observation while it is still current. This
    /// diagnostic witness supplies neither a quorum proof nor an ACK decision.
    #[doc(hidden)]
    pub fn effect_apply_observation(&self) -> Option<RaftPutEffectApplyObservation> {
        let state = self.runtime.raft.lock().ok()?;
        let first = self.exact_first_effect(&state.put_effects)?;
        let current = state.read_authority()?;
        if state.value_prefixes.get(&self.prefix.partition) != Some(&self.prefix) {
            return None;
        }
        let start = if current == first.authority {
            None
        } else {
            let start = self.following_disjoint_start(&state, first, current)?;
            Some(RaftPutStartApplyObservation {
                epoch: start.after.epoch,
                index: start.index,
                batch_first_index: start.batch_first_index,
            })
        };
        Some(RaftPutEffectApplyObservation {
            term: first.authority.term,
            epoch: first.authority.epoch,
            index: first.index,
            batch_first_index: first.batch_first_index,
            start,
        })
    }

    fn exact_first_effect(&self, effects: &PutEffects) -> Option<ObservedPrefix> {
        let effect = self.effect.as_ref()?;
        let first = effects.first(effect.partition, &effect.token)?;
        (first.authority == self.authority
            && first.before == effect.prior
            && first.after == self.prefix
            && first.index > self.after)
            .then_some(first)
    }

    fn following_disjoint_start(
        &self,
        state: &RaftRuntimeState<S>,
        first: ObservedPrefix,
        current: Authority,
    ) -> Option<ObservedStart> {
        let start = state.put_effects.start?;
        let wave = state.primary_rebalance.as_ref()?;
        (start.index > first.index
            && start.before == first.authority
            && start.after == current
            && wave.id == current.epoch
            && wave
                .tasks
                .iter()
                .all(|task| task.partition != self.prefix.partition))
        .then_some(start)
    }
}

struct EffectRegistration<'a, S: RaftLogStore> {
    runtime: &'a RaftMetadataRuntime<S>,
    partition: PartitionId,
    token: Arc<()>,
    prior: Option<PartitionValuePrefix>,
}

impl<S: RaftLogStore> Drop for EffectRegistration<'_, S> {
    fn drop(&mut self) {
        if let Ok(mut state) = self.runtime.raft.lock() {
            state.put_effects.remove(self.partition, &self.token);
        }
    }
}

#[derive(Default)]
pub(crate) struct PutEffects {
    prefixes: BTreeMap<PartitionId, WatchedPrefix>,
    start: Option<ObservedStart>,
    authority: Option<Authority>,
}

impl PutEffects {
    fn first(&self, partition: PartitionId, token: &Arc<()>) -> Option<ObservedPrefix> {
        let watched = self.prefixes.get(&partition)?;
        if Arc::ptr_eq(&watched.token, token) {
            watched.first
        } else {
            None
        }
    }

    fn remove(&mut self, partition: PartitionId, token: &Arc<()>) {
        if self
            .prefixes
            .get(&partition)
            .is_some_and(|watched| Arc::ptr_eq(&watched.token, token))
        {
            self.prefixes.remove(&partition);
        }
        if self.prefixes.is_empty() {
            self.start = None;
            self.authority = None;
        }
    }
}

struct WatchedPrefix {
    token: Arc<()>,
    first: Option<ObservedPrefix>,
}

#[derive(Clone, Copy)]
struct ObservedPrefix {
    authority: Authority,
    index: u64,
    batch_first_index: u64,
    before: Option<PartitionValuePrefix>,
    after: PartitionValuePrefix,
}

#[derive(Clone, Copy)]
struct ObservedStart {
    index: u64,
    batch_first_index: u64,
    before: Authority,
    after: Authority,
}

enum BeforeApply {
    Prefix(PartitionId, Option<PartitionValuePrefix>),
    Start(ClusterEpoch),
}

pub(crate) struct PutEffectBeforeApply(Authority, BeforeApply);

impl<S: RaftLogStore> RaftRuntimeState<S> {
    pub(crate) fn clear_put_effects(&mut self) {
        self.put_effects = PutEffects::default();
    }

    pub(crate) fn finish_put_effects(&mut self) {
        if let Some(previous) = self.put_effects.authority {
            if !self.read_authority().is_some_and(|current| {
                Authority {
                    epoch: previous.epoch,
                    ..current
                } == previous
            }) {
                self.clear_put_effects();
            }
        }
    }

    pub(crate) fn before_put_effect(
        &self,
        command: &RaftMetadataCommand,
    ) -> Option<PutEffectBeforeApply> {
        if self.put_effects.prefixes.is_empty() {
            return None;
        }
        let kind = match command {
            RaftMetadataCommand::CommitValuePrefix(prefix) => {
                let watched = self.put_effects.prefixes.get(&prefix.partition)?;
                if watched.first.is_some() {
                    return None;
                }
                BeforeApply::Prefix(
                    prefix.partition,
                    self.value_prefixes.get(&prefix.partition).copied(),
                )
            }
            RaftMetadataCommand::PrimaryRebalance(PrimaryRebalanceCommand::Start {
                id, ..
            }) => BeforeApply::Start(*id),
            _ => return None,
        };
        Some(PutEffectBeforeApply(self.read_authority()?, kind))
    }

    pub(crate) fn observe_put_effect(
        &mut self,
        before: Option<PutEffectBeforeApply>,
        term: u64,
        index: u64,
        batch_first_index: u64,
    ) {
        let Some(PutEffectBeforeApply(authority, before)) = before else {
            return;
        };
        if term != authority.term {
            return;
        }
        match before {
            BeforeApply::Prefix(partition, before) => {
                if self.read_authority() != Some(authority) {
                    return;
                }
                if let Some(after) = self.value_prefixes.get(&partition).copied() {
                    if before != Some(after) {
                        if let Some(watched) = self.put_effects.prefixes.get_mut(&partition) {
                            watched.first = Some(ObservedPrefix {
                                authority,
                                index,
                                batch_first_index,
                                before,
                                after,
                            });
                        }
                    }
                }
            }
            BeforeApply::Start(id) => {
                if let Some(after) = self.read_authority() {
                    if id == after.epoch && one_epoch_later(authority, after) {
                        self.put_effects.start = Some(ObservedStart {
                            index,
                            batch_first_index,
                            before: authority,
                            after,
                        });
                    }
                }
            }
        }
    }
}
