use super::*;
use crate::imap_owner_read::request_put_confirmation;
use hydracache_cluster_raft::{RaftPutCandidate, RaftPutCheck};

#[cfg(feature = "od7-read-trace")]
use super::confirmation_trace::{
    Decision, LocalImage, Outcome, ProbeRequest, ProbeResponse, RetryReason,
};

#[cfg(feature = "od7-read-trace")]
type Trace<'a> = (&'a mut put_path::Trace, Option<PartitionValuePrefix>);

pub(super) const RETRY_DELAY: Duration = Duration::from_millis(5);
pub(super) const MAX_AUTHORITY_POLL_DELAY: Duration = Duration::from_millis(20);

type Route<'a, 'r, S> = (&'a mut PutRouteWatch<'r, S>, Option<RefreshRoute<'a>>);

impl<S: RaftLogStore> ValueBackend<S> {
    pub(super) async fn confirm_after_authority_change(
        &self,
        lane: &Lane,
        mutation: &Mutation,
        prefix: PartitionValuePrefix,
        (watch, refresh): Route<'_, '_, S>,
        deadline: Instant,
        #[cfg(feature = "od7-read-trace")] mut trace: Option<Trace<'_>>,
    ) -> Result<Instant, ClientErrorEnvelope> {
        #[cfg(feature = "od7-read-trace")]
        if let Some((trace, _)) = &mut trace {
            trace.track_image(mutation, prefix);
        }
        let mut poll_delay = RETRY_DELAY;
        #[cfg(feature = "od7-read-trace")]
        let mut authority_wait = (0u64, 0u64);
        loop {
            self.check_confirmation_live(watch, deadline)?;
            let Some(candidate) = watch.guard.candidate() else {
                let started = Instant::now();
                tokio::time::sleep_until((started + poll_delay).min(deadline)).await;
                #[cfg(feature = "od7-read-trace")]
                {
                    authority_wait.0 += 1;
                    authority_wait.1 += started.elapsed().as_nanos().min(u64::MAX as u128) as u64;
                }
                poll_delay = (poll_delay * 2).min(MAX_AUTHORITY_POLL_DELAY);
                continue;
            };
            if let Some(decided) = self
                .confirm_put_once(
                    lane,
                    (mutation, prefix),
                    (watch, refresh),
                    candidate,
                    deadline,
                    #[cfg(feature = "od7-read-trace")]
                    trace.as_mut().map(|(trace, prior)| {
                        ((&mut **trace, *prior), std::mem::take(&mut authority_wait))
                    }),
                )
                .await?
            {
                return Ok(decided);
            }
            poll_delay = RETRY_DELAY;
            self.check_confirmation_live(watch, deadline)?;
            tokio::time::sleep_until((Instant::now() + RETRY_DELAY).min(deadline)).await;
        }
    }

    fn check_confirmation_live(
        &self,
        watch: &PutRouteWatch<'_, S>,
        deadline: Instant,
    ) -> Result<(), ClientErrorEnvelope> {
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
        Ok(())
    }

    async fn confirm_put_once(
        &self,
        lane: &Lane,
        (mutation, prefix): (&Mutation, PartitionValuePrefix),
        (watch, refresh): Route<'_, '_, S>,
        mut candidate: RaftPutCandidate,
        deadline: Instant,
        #[cfg(feature = "od7-read-trace")] trace: Option<(Trace<'_>, (u64, u64))>,
    ) -> Result<Option<Instant>, ClientErrorEnvelope> {
        let epoch = candidate.epoch();
        let reauthorize_route = candidate.reacquired_leader();
        #[cfg(feature = "od7-read-trace")]
        let mut trace = trace.map(|((trace, prior), authority_wait)| {
            trace.confirmation(
                &candidate,
                mutation,
                prefix,
                prior,
                watch.epoch.value(),
                authority_wait,
            )
        });
        #[cfg(feature = "od7-read-trace")]
        let mut retry_reason = None;
        let result = async {
            macro_rules! candidate_current {
                () => {{
                    let check = watch.guard.check_candidate(&candidate);
                    #[cfg(feature = "od7-read-trace")]
                    if check
                        == Err(hydracache_cluster_raft::RaftPutCandidateRefusal::LeaderTransfer)
                    {
                        retry_reason = Some(RetryReason::LeaderTransfer);
                    }
                    check.is_ok()
                }};
            }
            let transport = self.value_transport.as_ref().ok_or_else(ambiguous)?;
            #[cfg(feature = "od7-read-trace")]
            let mut probe_slots = trace
                .as_mut()
                .map(|(_, attempt)| (attempt.authority.is_some(), attempt.probes.iter_mut()));
            for target in &mutation.backups {
                if !candidate_current!() {
                    return Ok(None);
                }
                let request = ReplicaPrefix {
                    target: target.clone(),
                    epoch,
                    partition: prefix.partition,
                    required: Some(prefix),
                    wave: None,
                };
                #[cfg(feature = "od7-read-trace")]
                let mut probe = probe_slots.as_mut().map(|(record_request, slots)| {
                    (*record_request, slots.next().expect("backup slot"))
                });
                #[cfg(feature = "od7-read-trace")]
                if let Some((true, slot)) = &mut probe {
                    slot.request = Some(ProbeRequest {
                        target: target.into(),
                        epoch: epoch.value(),
                        partition: prefix.partition.value(),
                        required: Some(prefix.into()),
                        wave: None,
                        started_remaining_ns: remaining_ns(deadline),
                        finished_remaining_ns: None,
                    });
                }
                let echo = timeout_at(deadline, transport.probe(request.clone()))
                    .await
                    .map_err(|_| ambiguous())?;
                #[cfg(feature = "od7-read-trace")]
                if let Some((_, slot)) = probe {
                    if let Some(request) = &mut slot.request {
                        request.finished_remaining_ns = Some(remaining_ns(deadline));
                    }
                    slot.response = Some(match echo.as_ref() {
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
                self.check_confirmation_live(watch, deadline)?;
                if !candidate_current!() || !echo.is_ok_and(|echo| echo == request) {
                    return Ok(None);
                }
            }
            if !candidate_current!() {
                return Ok(None);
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
            self.check_confirmation_live(watch, deadline)?;
            if !candidate_current!() {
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
                    || (reauthorize_route
                        && refresh.is_none_or(|check| check(view, None) != Some(epoch)))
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
                RaftPutCheck::RetryDuringLeaderTransfer => {
                    #[cfg(feature = "od7-read-trace")]
                    {
                        retry_reason = Some(RetryReason::LeaderTransfer);
                    }
                    Ok(None)
                }
                RaftPutCheck::Rejected => Err(ambiguous()),
            }
        }
        .await;
        #[cfg(feature = "od7-read-trace")]
        if let Some((_, attempt)) = trace {
            attempt.retry_reason = retry_reason;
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

#[cfg(feature = "od7-read-trace")]
fn remaining_ns(deadline: Instant) -> u64 {
    deadline
        .saturating_duration_since(Instant::now())
        .as_nanos()
        .min(u64::MAX as u128) as u64
}
