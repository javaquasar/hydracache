//! Continue the installed image of an eligible anonymous PUT after lost authority.

use super::*;
use crate::imap_owner_read::{request_put_continuation, PutAuthorityWait};
use hydracache_cluster_raft::{RaftFenceRefusal, RaftPutContinuationRefusal, RaftValueWriteFence};

#[cfg(all(test, feature = "od7-read-trace"))]
tokio::task_local! {
    pub(super) static AFTER_RECOVERY: Box<dyn Fn()>;
}

pub(super) async fn pause_backup_probe(deadline: Instant) {
    tokio::time::sleep_until((Instant::now() + Duration::from_millis(5)).min(deadline)).await;
}

pub(super) struct ContinuationImage<'a> {
    pub(super) mutation: &'a Mutation,
    pub(super) prefix: PartitionValuePrefix,
    pub(super) prior: Option<PartitionValuePrefix>,
    pub(super) configuration: u64,
}

impl<S: RaftLogStore> ValueBackend<S> {
    pub(super) async fn wait_failed_backup(
        &self,
        lane: &Lane,
        mutation: &Mutation,
        expected: ReplicaPrefix,
        authority: impl Fn() -> Result<(), RaftFenceRefusal>,
        deadline: Instant,
        #[cfg(feature = "od7-read-trace")] mut trace: Option<&mut put_path::Trace>,
    ) -> Result<(), RaftFenceRefusal> {
        let refused = RaftFenceRefusal {
            precondition: true,
            ..RaftFenceRefusal::default()
        };
        let current = || {
            if Instant::now() >= deadline {
                Err(refused)
            } else {
                authority()
            }
        };
        let check_image = || async {
            current()?;
            let _storage = lane.storage.acquire(deadline).await.map_err(|_| refused)?;
            self.check_installed(mutation).map_err(|_| refused)?;
            current()
        };
        check_image().await?;
        loop {
            // Also yield when exact probes succeed but Apply keeps failing.
            pause_backup_probe(deadline).await;
            current()?;
            #[cfg(feature = "od7-read-trace")]
            let probe = trace
                .as_deref_mut()
                .map(|trace| trace.recovery_probe(&expected));
            let echo = self.probe_backup_prefix(&expected, deadline).await;
            #[cfg(feature = "od7-read-trace")]
            if let Some(probe) = probe {
                put_path::finish_probe(probe, &expected, &echo, deadline);
            }
            match echo {
                Ok(echo) if echo == expected => break,
                Ok(_) | Err(CacheError::Decode(_)) => return Err(refused),
                Err(_) => current()?,
            }
        }
        check_image().await?;
        #[cfg(feature = "od7-read-trace")]
        if let Some(trace) = trace {
            trace.recovery_image_exact();
        }
        #[cfg(all(test, feature = "od7-read-trace"))]
        let _ = AFTER_RECOVERY.try_with(|after| after());
        Ok(())
    }

    pub(super) async fn continue_installed_put<'a>(
        &'a self,
        lane: &Lane,
        watch: &mut PutRouteWatch<'a, S>,
        installed: ContinuationImage<'_>,
        refresh: Option<RefreshRoute<'_>>,
        deadline: Instant,
        #[cfg(feature = "od7-read-trace")] mut trace: Option<&mut put_path::Trace>,
    ) -> Result<
        (
            RaftValueWriteFence<'a, S>,
            Option<PromotionWriteCut>,
            Option<(Mutation, PartitionValuePrefix)>,
        ),
        ClientErrorEnvelope,
    > {
        let ContinuationImage {
            mutation,
            prefix,
            prior,
            configuration,
        } = installed;
        let mut last_cut = None;
        let mut wait = PutAuthorityWait::default();
        'cut: while Instant::now() < deadline {
            let mut permit = match watch
                .guard
                .continuation_status(prefix, prior, configuration)
            {
                Ok(permit) => permit,
                Err(RaftPutContinuationRefusal::WaitForLeader) => {
                    wait.pause(deadline).await;
                    continue;
                }
                Err(RaftPutContinuationRefusal::Rejected) => {
                    put_path!(trace, "continuation", "permit_refused");
                    break;
                }
            };
            wait.ready();
            let epoch = permit.epoch();
            let generation = permit.authority_generation();
            let authority = (epoch, permit.configuration_index(), generation);
            // Coverage may retry under this permit. A new permit needs a newer cut.
            if last_cut.is_some_and(|(e, k, g)| {
                epoch < e || authority.1 < k || generation < g || authority == (e, k, g)
            }) {
                put_path!(trace, "continuation", "cut_unchanged");
                break;
            }
            last_cut = Some(authority);
            put_path!(
                trace,
                "continuation",
                if epoch > prefix.epoch {
                    "reinstall"
                } else {
                    "retain"
                }
            );
            #[cfg(feature = "od7-read-trace")]
            if let Some(trace) = trace.as_deref_mut() {
                trace.start_continuation(
                    mutation,
                    prefix,
                    prior,
                    configuration,
                    &permit,
                    wait.take_elapsed(),
                );
            }
            let proof = match request_put_continuation(
                &watch.guard,
                &mut permit,
                &self.raft_transport,
                deadline,
                #[cfg(feature = "od7-read-trace")]
                trace.as_deref_mut().map(put_path::Trace::continuation),
            )
            .await
            {
                Ok(proof) => proof,
                Err(_) => {
                    put_path!(trace, "continuation", "read_index_refused");
                    if watch.guard.continuation_cut_changed(&permit) {
                        continue;
                    }
                    break;
                }
            };
            #[cfg(feature = "od7-read-trace")]
            if let Some(trace) = trace.as_deref_mut() {
                let attempt = trace.continuation().1;
                attempt.proof_index = Some(proof.trace_confirmation().0);
                attempt.context.get_or_insert_with(|| {
                    crate::imap_owner_read::m3_read_trace::context_hex(proof.trace_context())
                });
            }
            let Some(snapshot) = self.raft.partition_snapshot() else {
                put_path!(trace, "continuation", "snapshot_unavailable");
                break;
            };
            if snapshot.epoch != epoch {
                put_path!(trace, "continuation", "cut_changed");
                continue;
            }

            let replacement = (epoch > prefix.epoch).then(|| {
                let mut next = mutation.clone();
                next.record.epoch = epoch;
                let certificate = next.certificate();
                (next, certificate)
            });
            let (image, next) = replacement
                .as_ref()
                .map_or((mutation, prefix), |(m, p)| (m, *p));
            let cut = PromotionWriteCut::from_snapshot(&snapshot, prefix.partition);
            let leader = proof.leader_id();
            let ready = |snapshot: &RaftPartitionSnapshot| {
                watch.scope == self.event_scope()
                    && refresh.is_none_or(|check| {
                        check(snapshot, (generation == 0).then_some(leader)) == Some(epoch)
                    })
                    && self.allows_installed(snapshot, image, prior, cut.as_ref(), deadline)
            };
            if watch.guard.continuation_cut_changed(&permit) {
                put_path!(trace, "continuation", "cut_changed");
                continue;
            }
            if !ready(&snapshot) {
                put_path!(trace, "continuation", "route_refused");
                break;
            }
            for (slot, target) in mutation.backups.iter().enumerate() {
                #[cfg(not(feature = "od7-read-trace"))]
                let _ = slot;
                let expected = ReplicaPrefix {
                    target: target.clone(),
                    epoch,
                    partition: prefix.partition,
                    required: prior,
                    wave: None,
                };
                loop {
                    if !watch.guard.continuation_current(&permit, ready) {
                        put_path!(trace, "continuation", "cut_changed");
                        continue 'cut;
                    }
                    #[cfg(feature = "od7-read-trace")]
                    let probe = trace
                        .as_deref_mut()
                        .map(|trace| trace.coverage_probe(slot, &expected));
                    let echo = self.probe_backup_prefix(&expected, deadline).await;
                    #[cfg(feature = "od7-read-trace")]
                    if let Some(probe) = probe {
                        put_path::finish_probe(probe, &expected, &echo, deadline);
                    }
                    if echo.as_ref().ok() == Some(&expected) {
                        put_path!(trace, "continuation", "coverage_exact");
                        break;
                    }
                    put_path!(trace, "continuation", "coverage_refused");
                    if matches!(echo, Ok(_) | Err(CacheError::Decode(_))) {
                        return Err(ambiguous());
                    }
                    if !watch.guard.continuation_current(&permit, ready) {
                        put_path!(trace, "continuation", "cut_changed");
                        continue 'cut;
                    }
                    pause_backup_probe(deadline).await;
                    if !watch.guard.continuation_current(&permit, ready) {
                        put_path!(trace, "continuation", "cut_changed");
                        continue 'cut;
                    }
                }
            }
            let _storage = lane.storage.acquire(deadline).await.map_err(|_| {
                put_path!(trace, "continuation", "storage_unavailable");
                ambiguous()
            })?;
            if watch.guard.continuation_cut_changed(&permit) {
                put_path!(trace, "continuation", "cut_changed");
                continue;
            }
            self.check_installed(mutation).inspect_err(|_| {
                put_path!(trace, "continuation", "image_unverified");
            })?;
            #[cfg(feature = "od7-read-trace")]
            if let Some(trace) = trace.as_deref_mut() {
                trace.continuation().1.local_image_exact = true;
            }
            let mut pending = None;
            let mut install_failed = false;
            let fence = watch
                .guard
                .continue_write(permit, proof, next, |snapshot, _| {
                    if !ready(snapshot) {
                        return false;
                    }
                    if replacement.is_some() {
                        #[cfg(test)]
                        pending::journal_cost::install();
                        match self.replica.journal.install(prior, image.clone(), true) {
                            Ok(InstallResult::Pending(flush)) => pending = Some(flush),
                            _ => {
                                install_failed = true;
                                return false;
                            }
                        }
                    }
                    #[cfg(feature = "od7-read-trace")]
                    if let Some(trace) = trace.as_deref_mut() {
                        trace.continuation().1.prepared = Some(confirmation_trace::Decision {
                            term: snapshot.term,
                            epoch: snapshot.epoch.value(),
                            leader,
                            configuration_index: authority.1,
                            applied: snapshot.applied_index,
                            commit: snapshot.commit_index,
                            continuous: true,
                            no_own_task: true,
                            admitted: true,
                            scope_matches: true,
                            roles: put_path::roles(&image.owner, &image.backups),
                            prefix: next.into(),
                            remaining_ns: deadline
                                .saturating_duration_since(Instant::now())
                                .as_nanos() as u64,
                        });
                    }
                    true
                });
            if install_failed {
                put_path!(trace, "continuation", "install_failed");
                return Err(ambiguous());
            }
            let Ok(fence) = fence else {
                put_path!(trace, "continuation", "cut_refused");
                continue;
            };
            if let Some(pending) = pending {
                #[cfg(feature = "od7-read-trace")]
                if let Some(trace) = trace.as_deref_mut() {
                    trace.installed("continuation", image, next, prior);
                }
                put_path!(trace, "continuation", "flush_started");
                pending.flush().map_err(|_| {
                    #[cfg(feature = "od7-read-trace")]
                    if let Some(trace) = trace.as_deref_mut() {
                        trace.installation_flush("failed");
                    }
                    put_path!(trace, "continuation", "flush_failed");
                    ambiguous()
                })?;
                self.replica.owner_applies.fetch_add(1, Ordering::Relaxed);
                put_path!(trace, "continuation", "durable");
                #[cfg(feature = "od7-read-trace")]
                if let Some(trace) = trace.as_deref_mut() {
                    trace.installation_flush("durable");
                    trace.continuation_durable();
                }
                self.check_installed(image).inspect_err(|_| {
                    put_path!(trace, "continuation", "image_unverified");
                })?;
            }
            return Ok((fence, cut, replacement));
        }
        if Instant::now() >= deadline {
            put_path!(trace, "deadline", "expired");
        }
        Err(ambiguous())
    }
}
