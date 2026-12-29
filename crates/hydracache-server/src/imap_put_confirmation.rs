use super::*;
use crate::imap_owner_read::request_put_confirmation;
use hydracache_cluster_raft::RaftPutCheck;

#[cfg(feature = "od7-read-trace")]
use super::confirmation_trace::{Decision, LocalImage, Outcome, ProbeResponse};

#[cfg(feature = "od7-read-trace")]
type Trace<'a> = (&'a mut put_path::Trace, Option<PartitionValuePrefix>);

const RETRY_DELAY: Duration = Duration::from_millis(5);

impl<S: RaftLogStore> ValueBackend<S> {
    pub(super) async fn confirm_after_epoch_change(
        &self,
        lane: &Lane,
        mutation: &Mutation,
        prefix: PartitionValuePrefix,
        watch: &mut PutRouteWatch<'_, S>,
        deadline: Instant,
        #[cfg(feature = "od7-read-trace")] mut trace: Option<Trace<'_>>,
    ) -> Result<Instant, ClientErrorEnvelope> {
        #[cfg(feature = "od7-read-trace")]
        if let Some((trace, _)) = &mut trace {
            trace.track_image(mutation, prefix);
        }
        loop {
            if let Some(decided) = self
                .confirm_put_once(
                    lane,
                    mutation,
                    prefix,
                    watch,
                    deadline,
                    #[cfg(feature = "od7-read-trace")]
                    trace.as_mut().map(|(trace, prior)| (&mut **trace, *prior)),
                )
                .await?
            {
                return Ok(decided);
            }
            self.confirmation_epoch(watch, prefix, deadline)?;
            tokio::time::sleep_until((Instant::now() + RETRY_DELAY).min(deadline)).await;
        }
    }

    fn confirmation_epoch(
        &self,
        watch: &PutRouteWatch<'_, S>,
        prefix: PartitionValuePrefix,
        deadline: Instant,
    ) -> Result<ClusterEpoch, ClientErrorEnvelope> {
        if Instant::now() >= deadline {
            #[cfg(feature = "od7-read-trace")]
            watch.guard.note_candidate_refusal("deadline_expired");
            return Err(ambiguous());
        }
        if !watch.guard.intact() {
            #[cfg(feature = "od7-read-trace")]
            watch.guard.note_candidate_refusal("revoked");
            return Err(ambiguous());
        }
        let epoch = self.raft.metadata_snapshot().epoch;
        if epoch <= prefix.epoch {
            #[cfg(feature = "od7-read-trace")]
            watch.guard.note_candidate_refusal("epoch_not_advanced");
            return Err(ambiguous());
        }
        Ok(epoch)
    }

    async fn confirm_put_once(
        &self,
        lane: &Lane,
        mutation: &Mutation,
        prefix: PartitionValuePrefix,
        watch: &mut PutRouteWatch<'_, S>,
        deadline: Instant,
        #[cfg(feature = "od7-read-trace")] trace: Option<Trace<'_>>,
    ) -> Result<Option<Instant>, ClientErrorEnvelope> {
        self.confirmation_epoch(watch, prefix, deadline)?;
        let Some(mut candidate) = watch.guard.candidate() else {
            return Ok(None);
        };
        let epoch = candidate.epoch();
        #[cfg(feature = "od7-read-trace")]
        let mut trace = trace.map(|(trace, prior)| {
            trace.confirmation(&candidate, mutation, prefix, prior, watch.epoch.value())
        });
        let result = async {
            let transport = self.value_transport.as_ref().ok_or_else(ambiguous)?;
            if self.confirmation_epoch(watch, prefix, deadline)? != epoch {
                return Ok(None);
            }
            #[cfg(feature = "od7-read-trace")]
            let mut probe_slots = trace.as_mut().map(|(_, attempt)| attempt.probes.iter_mut());
            for target in &mutation.backups {
                let request = ReplicaPrefix {
                    target: target.clone(),
                    epoch,
                    partition: prefix.partition,
                    required: Some(prefix),
                    wave: None,
                };
                let echo = timeout_at(deadline, transport.probe(request.clone()))
                    .await
                    .map_err(|_| ambiguous())?;
                #[cfg(feature = "od7-read-trace")]
                if let Some(slots) = &mut probe_slots {
                    slots.next().expect("confirmation backup slot").response =
                        Some(match echo.as_ref() {
                            Ok(echo) => ProbeResponse::Echo {
                                target: (&echo.target).into(),
                                epoch: echo.epoch.value(),
                                partition: echo.partition.value(),
                                required: echo.required.map(Into::into),
                                wave: echo.wave.map(ClusterEpoch::value),
                            },
                            Err(_) => ProbeResponse::Error,
                        });
                }
                if self.confirmation_epoch(watch, prefix, deadline)? != epoch
                    || !echo.is_ok_and(|echo| echo == request)
                {
                    return Ok(None);
                }
            }
            let proof = request_put_confirmation(
                &watch.guard,
                &mut candidate,
                &self.raft_transport,
                deadline,
                #[cfg(feature = "od7-read-trace")]
                trace
                    .as_mut()
                    .map(|(context, attempt)| (*context, &mut **attempt)),
            )
            .await;
            #[cfg(feature = "od7-read-trace")]
            let proof_stamp = proof
                .as_ref()
                .ok()
                .filter(|_| trace.is_some())
                .map(|proof| proof.trace_confirmation());
            #[cfg(feature = "od7-read-trace")]
            if let (Some((_, attempt)), Some((index, _, _))) = (&mut trace, proof_stamp) {
                attempt.proof_index = Some(index);
            }
            if self.confirmation_epoch(watch, prefix, deadline)? != epoch {
                return Ok(None);
            }
            let Ok(proof) = proof else {
                return Ok(None);
            };
            let _storage = lane
                .storage
                .acquire(deadline)
                .await
                .map_err(|_| ambiguous())?;
            let installed = self.has_installed(mutation);
            #[cfg(feature = "od7-read-trace")]
            if let Some((_, attempt)) = &mut trace {
                attempt.local_image = Some(match &installed {
                    Ok(true) => LocalImage::Exact,
                    Ok(false) => LocalImage::Absent,
                    Err(_) => LocalImage::Unreadable,
                });
            }
            if !matches!(installed, Ok(true)) {
                #[cfg(feature = "od7-read-trace")]
                watch.guard.note_candidate_refusal("local_image_unverified");
                return Err(ambiguous());
            }
            let mut decided = None;
            #[cfg(feature = "od7-read-trace")]
            let mut final_cut = None;
            let result = watch.guard.confirm(candidate, proof, |view, _| {
                if watch.partition != prefix.partition
                    || watch.scope != self.event_scope()
                    || mutation.owner != self.replica.local
                    || !self.replica.roster_compatible(view)
                    || !admitted(view, &mutation.owner)
                    || !mutation.backups.iter().all(|role| admitted(view, role))
                {
                    return false;
                }
                let Some(placement) = self.replica.placement(view, prefix.partition) else {
                    return false;
                };
                if placement.primary != mutation.owner || placement.backups != mutation.backups {
                    return false;
                }
                let now = Instant::now();
                #[cfg(feature = "od7-read-trace")]
                if trace.is_some() {
                    final_cut = Some((
                        view.term,
                        view.epoch.value(),
                        view.applied_index,
                        view.commit_index,
                        view.value_prefixes[&prefix.partition],
                        placement,
                        deadline.saturating_duration_since(now),
                    ));
                }
                if now >= deadline {
                    return false;
                }
                decided = Some(now);
                true
            });
            #[cfg(feature = "od7-read-trace")]
            if let (
                Some((_, attempt)),
                Some((_, leader, configuration_index)),
                Some((term, epoch, applied, commit, prefix, placement, remaining)),
            ) = (&mut trace, proof_stamp, final_cut)
            {
                attempt.decision = Some(Decision {
                    term,
                    epoch,
                    leader,
                    configuration_index,
                    applied,
                    commit,
                    // Raft verifies uninterrupted authority and excludes an active own task
                    // before calling the closure. The server checks admission and scope there.
                    continuous: true,
                    no_own_task: true,
                    admitted: true,
                    scope_matches: true,
                    roles: put_path::roles(&placement.primary, &placement.backups),
                    prefix: prefix.into(),
                    remaining_ns: remaining.as_nanos().min(u64::MAX as u128) as u64,
                });
            }
            match result {
                RaftPutCheck::Confirmed => Ok(decided),
                RaftPutCheck::Retry => Ok(None),
                RaftPutCheck::Rejected => Err(ambiguous()),
            }
        }
        .await;
        #[cfg(feature = "od7-read-trace")]
        if let Some((_, attempt)) = trace {
            attempt.outcome = match result {
                Ok(Some(_)) => Outcome::Confirmed,
                _ if Instant::now() >= deadline => Outcome::Expired,
                Ok(None) => Outcome::Retry,
                Err(_) => Outcome::Rejected,
            };
        }
        result
    }
}
