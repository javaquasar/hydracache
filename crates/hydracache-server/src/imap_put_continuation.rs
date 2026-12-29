//! Continue the installed image of a direct anonymous PUT after lost authority.

use super::*;
use crate::imap_owner_read::request_put_continuation;
use hydracache_cluster_raft::RaftValueWriteFence;

pub(super) struct ContinuationImage<'a> {
    pub(super) mutation: &'a Mutation,
    pub(super) prefix: PartitionValuePrefix,
    pub(super) prior: Option<PartitionValuePrefix>,
    pub(super) configuration: u64,
}

impl<S: RaftLogStore> ValueBackend<S> {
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
        while Instant::now() < deadline {
            let Some(mut permit) = watch.guard.continuation(prefix, prior, configuration) else {
                put_path!(trace, "continuation", "permit_refused");
                break;
            };
            let epoch = permit.epoch();
            let authority = (epoch, permit.configuration_index());
            // Only a newer cut justifies trying again. A copy refused in this
            // cut (including an epoch behind) keeps the unknown result.
            if last_cut.is_some_and(|last| authority <= last) {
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
                trace.start_continuation(mutation, prefix, prior, configuration, &permit);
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
                    continue;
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
                    && refresh.is_none_or(|check| check(snapshot, Some(leader)) == Some(epoch))
                    && self.allows_installed(snapshot, image, prior, cut.as_ref(), deadline)
            };
            if !ready(&snapshot) {
                put_path!(trace, "continuation", "route_refused");
                break;
            }
            let mut covered = true;
            for target in &mutation.backups {
                let expected = ReplicaPrefix {
                    target: target.clone(),
                    epoch,
                    partition: prefix.partition,
                    required: prior,
                    wave: None,
                };
                let echo = self.probe_backup_prefix(&expected, deadline).await;
                #[cfg(feature = "od7-read-trace")]
                if let Some(trace) = trace.as_deref_mut() {
                    use confirmation_trace::{ProbeResponse, ProbeSlot};
                    let attempt = trace.continuation().1;
                    attempt.probes.push(ProbeSlot {
                        slot: attempt.probes.len(),
                        response: Some(echo.as_ref().map_or(ProbeResponse::Error, |echo| {
                            ProbeResponse::Echo {
                                target: (&echo.target).into(),
                                epoch: echo.epoch.value(),
                                partition: echo.partition.value(),
                                required: echo.required.map(Into::into),
                                wave: echo.wave.map(|wave| wave.value()),
                            }
                        })),
                    });
                }
                if echo.as_ref() != Some(&expected) {
                    put_path!(trace, "continuation", "coverage_refused");
                    covered = false;
                    break;
                }
                put_path!(trace, "continuation", "coverage_exact");
            }
            if !covered {
                continue;
            }
            let _storage = lane.storage.acquire(deadline).await.map_err(|_| {
                put_path!(trace, "continuation", "storage_unavailable");
                ambiguous()
            })?;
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
                put_path!(trace, "continuation", "flush_started");
                pending.flush().map_err(|_| {
                    put_path!(trace, "continuation", "flush_failed");
                    ambiguous()
                })?;
                self.replica.owner_applies.fetch_add(1, Ordering::Relaxed);
                put_path!(trace, "continuation", "durable");
                #[cfg(feature = "od7-read-trace")]
                if let Some(trace) = trace.as_deref_mut() {
                    trace.continuation_durable();
                }
                self.check_installed(image).inspect_err(|_| {
                    put_path!(trace, "continuation", "image_unverified");
                })?;
            }
            return Ok((fence, cut, replacement));
        }
        Err(ambiguous())
    }
}
