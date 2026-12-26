//! Diagnostic wakeups for PUTs waiting for the local Raft Ready cycle.

use tokio::sync::watch;

use super::{
    Authority, RaftLogStore, RaftMetadataRuntime, RaftPartitionSnapshot, RaftReadIndexError,
    RaftRuntimeState, RaftValueWriteFence,
};

pub(crate) struct PutProgress {
    authority: Option<Authority>,
    authority_version: u64,
    applied_index: u64,
}

/// A diagnostic subscription scoped to the PUT's original ReadIndex authority.
pub struct RaftPutProgress<'a, S: RaftLogStore> {
    runtime: &'a RaftMetadataRuntime<S>,
    authority: Authority,
    authority_version: u64,
    updates: watch::Receiver<PutProgress>,
}

impl<'a, S: RaftLogStore> RaftValueWriteFence<'a, S> {
    /// Subscribe before proposing and inspecting the applied snapshot. The
    /// original ReadIndex authority must still hold when registering.
    pub fn subscribe_put_progress(&self) -> Result<RaftPutProgress<'a, S>, RaftReadIndexError> {
        let proof = &self.0;
        let mut state = proof
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        proof.check_authority(&state)?;
        let initial = PutProgress {
            authority: Some(proof.authority),
            authority_version: 0,
            applied_index: state.applied_index,
        };
        let updates = state
            .put_progress
            .get_or_insert_with(|| watch::channel(initial).0)
            .subscribe();
        let authority_version = updates.borrow().authority_version;
        Ok(RaftPutProgress {
            runtime: proof.runtime,
            authority: proof.authority,
            authority_version,
            updates,
        })
    }
}

impl<S: RaftLogStore> RaftPutProgress<'_, S> {
    /// Revalidate the original authority and inspect the completed Ready cut.
    /// The callback runs under the apply lock and must not await or reenter Raft.
    pub fn with_snapshot<T>(
        &mut self,
        action: impl FnOnce(&RaftPartitionSnapshot) -> T,
    ) -> Result<T, RaftReadIndexError> {
        let mut state = self
            .runtime
            .raft
            .lock()
            .expect("raft metadata state poisoned");
        let (version, completed_index) = {
            let update = self.updates.borrow_and_update();
            (update.authority_version, update.applied_index)
        };
        if version != self.authority_version
            || state.read_authority() != Some(self.authority)
            || state.applied_index != completed_index
        {
            return Err(RaftReadIndexError::Unavailable);
        }
        let view = state
            .cached_partition_snapshot()
            .ok_or(RaftReadIndexError::Unavailable)?;
        Ok(action(&view))
    }

    /// Wait for completed apply progress or invalidation of the original authority.
    pub async fn changed(&mut self) -> Result<(), RaftReadIndexError> {
        if self.updates.borrow().authority_version != self.authority_version {
            return Err(RaftReadIndexError::Unavailable);
        }
        self.updates
            .changed()
            .await
            .map_err(|_| RaftReadIndexError::Unavailable)?;
        if self.updates.borrow_and_update().authority_version != self.authority_version {
            return Err(RaftReadIndexError::Unavailable);
        }
        Ok(())
    }
}

impl<S: RaftLogStore> RaftRuntimeState<S> {
    pub(crate) fn finish_put_progress(&mut self) {
        let Some(progress) = &self.put_progress else {
            return;
        };
        if progress.receiver_count() == 0 {
            self.put_progress = None;
            return;
        }
        let authority = self.read_authority();
        progress.send_if_modified(|update| {
            let authority_changed = update.authority != authority;
            if authority_changed {
                update.authority = authority;
                update.authority_version = update.authority_version.wrapping_add(1);
            }
            // A failed Ready can materialize a prefix before failing mark_applied
            // or outbound processing. The fenced view only invalidates waiters.
            let applied = !self.partition_view_fenced && update.applied_index != self.applied_index;
            if applied {
                update.applied_index = self.applied_index;
            }
            authority_changed || applied
        });
    }
}

#[cfg(test)]
mod tests {
    use std::future::{ready, Future};
    use std::pin::pin;
    use std::task::{Context, Waker};
    use std::time::Duration;

    use hydracache::{ClusterCandidate, ClusterControlPlane, PartitionId, PartitionValuePrefix};

    use crate::{
        command_id_for, encode_envelope, InMemoryRaftLogStore, RaftMetadataCommand,
        RaftMetadataCommandEnvelope,
    };

    use super::*;

    async fn fixture() -> (RaftMetadataRuntime, PartitionValuePrefix) {
        let runtime = RaftMetadataRuntime::single_node("orders", 1).unwrap();
        runtime
            .join_member(ClusterCandidate::member("owner"))
            .await
            .unwrap();
        let prefix = PartitionValuePrefix {
            partition: PartitionId::new(1),
            epoch: runtime.partition_snapshot().unwrap().epoch,
            version: 1,
            previous: [0; 32],
            digest: [1; 32],
        };
        (runtime, prefix)
    }

    async fn fence(runtime: &RaftMetadataRuntime) -> RaftValueWriteFence<'_, InMemoryRaftLogStore> {
        let (pending, outbound) = runtime.begin_read_index().unwrap();
        assert!(outbound.is_empty());
        tokio::time::timeout(Duration::from_secs(2), pending.complete())
            .await
            .unwrap()
            .unwrap()
            .with_value_write_fence(|_, _| ())
            .unwrap()
            .1
    }

    #[tokio::test]
    async fn plan012_fence_separates_configuration_from_epoch_and_term() {
        let (runtime, _) = fixture().await;
        let proof = runtime
            .begin_read_index()
            .unwrap()
            .0
            .complete()
            .await
            .unwrap();
        let trace = proof.trace_fence_checks();
        let original = proof.trace_authority();
        // Isolate exactly one comparison without conducting a membership change.
        runtime.raft.lock().unwrap().reads.configuration_index += 1;
        assert!(matches!(
            proof.with_value_write_fence(|_, _| panic!("stale configuration")),
            Err(RaftReadIndexError::Unavailable)
        ));
        assert_eq!(trace.last_refusal(), Some(original));
        assert_eq!(
            trace.refusal(),
            Some(crate::RaftFenceRefusal {
                configuration_changed: true,
                ..Default::default()
            })
        );
    }

    #[tokio::test]
    async fn plan012_fence_retains_the_refusing_epoch_across_a_second_change() {
        let (runtime, _) = fixture().await;
        let proof = runtime
            .begin_read_index()
            .unwrap()
            .0
            .complete()
            .await
            .unwrap();
        let trace = proof.trace_fence_checks();
        let (_, issued) = proof.trace_authority();
        assert_eq!(trace.last_refusal(), None);
        runtime
            .join_member(ClusterCandidate::member("second"))
            .await
            .unwrap();
        let refused = runtime.partition_snapshot().unwrap();
        assert_ne!(issued, refused.epoch.value());
        assert!(matches!(
            proof.with_value_write_fence(|_, _| panic!("stale install")),
            Err(RaftReadIndexError::Unavailable)
        ));
        runtime
            .join_member(ClusterCandidate::member("third"))
            .await
            .unwrap();
        assert_ne!(runtime.partition_snapshot().unwrap().epoch, refused.epoch);
        assert_eq!(
            trace.last_refusal(),
            Some((refused.term, refused.epoch.value()))
        );
    }

    #[tokio::test]
    async fn plan012_fence_distinguishes_pre_proposal_check_from_failed_ready() {
        let (runtime, prefix) = fixture().await;
        let rejected = fence(&runtime).await;
        let trace = rejected.0.trace_fence_checks();
        let stamp = rejected.0.trace_authority();
        assert!(matches!(
            rejected.propose(prefix, None, |_| false),
            Err(RaftReadIndexError::Unavailable)
        ));
        assert_eq!(trace.last_refusal(), Some(stamp));
        assert_eq!(
            trace.refusal(),
            Some(crate::RaftFenceRefusal {
                precondition: true,
                ..Default::default()
            })
        );
        assert!(!runtime
            .partition_snapshot()
            .unwrap()
            .value_prefixes
            .contains_key(&prefix.partition));
        let admitted = fence(&runtime).await;
        let trace = admitted.0.trace_fence_checks();
        runtime
            .raft
            .lock()
            .unwrap()
            .raw_node
            .raft
            .raft_log
            .store
            .fail_next_mark_applied();
        assert!(matches!(
            admitted.propose(prefix, None, |_| true),
            Err(RaftReadIndexError::Runtime(_))
        ));
        assert_eq!(trace.last_refusal(), None);
        assert_eq!(
            runtime.raft.lock().unwrap().value_prefixes[&prefix.partition],
            prefix
        );
        assert!(runtime.partition_snapshot().is_none());
    }

    #[tokio::test]
    async fn put_progress_sees_ready_completed_before_subscribing() {
        let (runtime, prefix) = fixture().await;
        let fence = fence(&runtime).await;
        runtime.propose_value_prefix(prefix).unwrap();
        let mut progress = fence.subscribe_put_progress().unwrap();
        assert_eq!(
            progress
                .with_snapshot(|view| view.value_prefixes[&prefix.partition])
                .unwrap(),
            prefix,
        );
    }

    #[tokio::test]
    async fn put_progress_keeps_update_between_snapshot_and_wait() {
        let (runtime, prefix) = fixture().await;
        let fence = fence(&runtime).await;
        let mut progress = fence.subscribe_put_progress().unwrap();
        progress
            .with_snapshot(|view| assert!(!view.value_prefixes.contains_key(&prefix.partition)))
            .unwrap();
        runtime.drain_ready().unwrap();
        tokio::select! {
            biased;
            result = progress.changed() => panic!("empty Ready woke a waiter: {result:?}"),
            () = ready(()) => {},
        }
        fence.propose(prefix, None, |_| true).unwrap();
        tokio::time::timeout(Duration::from_secs(2), progress.changed())
            .await
            .unwrap()
            .unwrap();
        let applied = progress
            .with_snapshot(|view| {
                assert_eq!(view.applied_index, view.commit_index);
                assert_eq!(view.value_prefixes[&prefix.partition], prefix);
                view.applied_index
            })
            .unwrap();
        let state = runtime.raft.lock().unwrap();
        assert_eq!(state.raw_node.raft.raft_log.store.applied_index(), applied);
    }

    #[tokio::test]
    async fn put_progress_wakes_a_pending_wait_after_ready() {
        let (runtime, prefix) = fixture().await;
        let fence = fence(&runtime).await;
        let mut progress = fence.subscribe_put_progress().unwrap();
        tokio::time::timeout(Duration::from_secs(2), async {
            let (changed, applied) = tokio::join!(biased;
                progress.changed(),
                async { fence.propose(prefix, None, |_| true) },
            );
            changed.unwrap();
            applied.unwrap();
        })
        .await
        .unwrap();
        assert_eq!(
            progress
                .with_snapshot(|view| view.value_prefixes[&prefix.partition])
                .unwrap(),
            prefix
        );
    }

    #[tokio::test]
    async fn put_progress_reports_error_if_mark_applied_fails_after_materialization() {
        let (runtime, prefix) = fixture().await;
        let fence = fence(&runtime).await;
        let mut progress = fence.subscribe_put_progress().unwrap();
        {
            let state = runtime.raft.lock().unwrap();
            state.raw_node.raft.raft_log.store.fail_next_mark_applied();
        }
        let error = fence.propose(prefix, None, |_| true).unwrap_err();
        assert!(
            matches!(&error, RaftReadIndexError::Runtime(source) if source.to_string().contains("forced mark_applied failure")),
            "{error:?}",
        );
        {
            let state = runtime.raft.lock().unwrap();
            assert_eq!(state.value_prefixes[&prefix.partition], prefix);
            assert!(state.raw_node.raft.raft_log.store.applied_index() < state.applied_index);
        }
        assert!(matches!(
            progress.with_snapshot(|_| panic!("fenced snapshot")),
            Err(RaftReadIndexError::Unavailable)
        ));
        let result = tokio::time::timeout(Duration::from_secs(2), progress.changed())
            .await
            .unwrap();
        assert!(matches!(result, Err(RaftReadIndexError::Unavailable)));
    }

    #[tokio::test]
    async fn put_progress_waits_for_ready_finish_and_reports_its_failure() {
        let (runtime, prefix) = fixture().await;
        let fence = fence(&runtime).await;
        let mut progress = fence.subscribe_put_progress().unwrap();
        let command = RaftMetadataCommand::CommitValuePrefix(prefix);
        let envelope = RaftMetadataCommandEnvelope {
            command_id: command_id_for(&command),
            command,
        };
        {
            let mut state = runtime.raft.lock().unwrap();
            state
                .raw_node
                .propose(Vec::new(), encode_envelope(&envelope))
                .unwrap();
            let error = state
                .drain_ready_with::<()>(|_| {
                    let mut changed = pin!(progress.changed());
                    assert!(changed
                        .as_mut()
                        .poll(&mut Context::from_waker(Waker::noop()))
                        .is_pending());
                    Err(hydracache::CacheError::Backend(
                        "forced Ready finish failure".into(),
                    ))
                })
                .unwrap_err();
            assert!(
                error.to_string().contains("forced Ready finish failure"),
                "{error}"
            );
            assert_eq!(state.value_prefixes[&prefix.partition], prefix);
            assert_eq!(
                state.raw_node.raft.raft_log.store.applied_index(),
                state.applied_index
            );
        }
        let result = tokio::time::timeout(Duration::from_secs(2), progress.changed())
            .await
            .unwrap();
        assert!(matches!(result, Err(RaftReadIndexError::Unavailable)));
        assert!(matches!(
            progress.with_snapshot(|_| panic!("fenced snapshot")),
            Err(RaftReadIndexError::Unavailable)
        ));
    }

    #[tokio::test]
    async fn put_progress_rejects_an_epoch_change_with_a_matching_prefix() {
        let (runtime, prefix) = fixture().await;
        let fence = fence(&runtime).await;
        let mut progress = fence.subscribe_put_progress().unwrap();
        runtime.propose_value_prefix(prefix).unwrap();
        runtime
            .join_member(ClusterCandidate::member("other"))
            .await
            .unwrap();
        let view = runtime.partition_snapshot().unwrap();
        assert_eq!(view.value_prefixes[&prefix.partition], prefix);
        assert_ne!(view.epoch, prefix.epoch);
        let result = tokio::time::timeout(Duration::from_secs(2), progress.changed())
            .await
            .unwrap();
        assert!(matches!(result, Err(RaftReadIndexError::Unavailable)));
        assert!(matches!(
            fence.subscribe_put_progress(),
            Err(RaftReadIndexError::Unavailable)
        ));
    }
}
