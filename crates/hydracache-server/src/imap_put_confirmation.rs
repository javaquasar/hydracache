use super::*;
use crate::imap_owner_read::request_put_confirmation;
use hydracache_cluster_raft::RaftPutCheck;

const RETRY_DELAY: Duration = Duration::from_millis(5);

impl<S: RaftLogStore> ValueBackend<S> {
    pub(super) async fn confirm_after_epoch_change(
        &self,
        lane: &Lane,
        mutation: &Mutation,
        prefix: PartitionValuePrefix,
        watch: &mut PutRouteWatch<'_, S>,
        deadline: Instant,
    ) -> Result<Instant, ClientErrorEnvelope> {
        loop {
            if let Some(decided) = self
                .confirm_put_once(lane, mutation, prefix, watch, deadline)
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
        if Instant::now() >= deadline || !watch.guard.intact() {
            return Err(ambiguous());
        }
        let epoch = self.raft.metadata_snapshot().epoch;
        if epoch <= prefix.epoch {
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
    ) -> Result<Option<Instant>, ClientErrorEnvelope> {
        self.confirmation_epoch(watch, prefix, deadline)?;
        let Some(mut candidate) = watch.guard.candidate() else {
            return Ok(None);
        };
        let epoch = candidate.epoch();
        let transport = self.value_transport.as_ref().ok_or_else(ambiguous)?;
        if self.confirmation_epoch(watch, prefix, deadline)? != epoch {
            return Ok(None);
        }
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
            if self.confirmation_epoch(watch, prefix, deadline)? != epoch
                || !echo.is_ok_and(|echo| echo == request)
            {
                return Ok(None);
            }
        }
        let proof =
            request_put_confirmation(&watch.guard, &mut candidate, &self.raft_transport, deadline)
                .await;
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
        self.check_installed(mutation)?;
        let mut decided = None;
        let result = watch.guard.confirm(candidate, proof, |view, _| {
            if watch.partition != prefix.partition
                || watch.scope != self.event_scope()
                || mutation.owner != self.replica.local
                || !self.replica.roster_compatible(view)
                || !admitted(view, &mutation.owner)
                || !mutation.backups.iter().all(|role| admitted(view, role))
                || !self
                    .replica
                    .placement(view, prefix.partition)
                    .is_some_and(|placement| {
                        placement.primary == mutation.owner && placement.backups == mutation.backups
                    })
            {
                return false;
            }
            let now = Instant::now();
            if now >= deadline {
                return false;
            }
            decided = Some(now);
            true
        });
        match result {
            RaftPutCheck::Confirmed => Ok(decided),
            RaftPutCheck::Retry => Ok(None),
            RaftPutCheck::Rejected => Err(ambiguous()),
        }
    }
}
