//! PLAN-006 diagnostic witnesses. No production reply or automatic retry.
use super::*;
use hydracache::PrimaryRebalanceCommand;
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
        if !std::ptr::eq(self.runtime, proof.runtime)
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
}
