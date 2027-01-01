//! Complete the exact pending image of a predecessor before deciding a new write.

use hydracache_cluster_raft::{RaftReadIndexProof, RaftValueWriteFence};

use super::*;

#[cfg(test)]
pub(super) mod test_point {
    #[derive(Clone, Copy, PartialEq, Eq)]
    pub(crate) enum Point {
        ReadCurrent,
        #[cfg(feature = "od7-read-trace")]
        BeforeSuccessorDecision,
        #[cfg(feature = "od7-read-trace")]
        BeforePredecessorPrepare,
        CertifiedSuccessor,
        ReplaySuccessor,
        CheckProposedPrefix,
    }

    pub(crate) struct AckGate {
        pub(crate) entered: super::Semaphore,
        pub(crate) resume: super::Semaphore,
    }

    tokio::task_local! {
        pub(crate) static AT: Box<dyn Fn(Point)>;
        pub(crate) static AFTER_ACK: std::sync::Arc<AckGate>;
        pub(crate) static REFUSE_FIRST_PROPOSAL: std::sync::Arc<std::sync::atomic::AtomicBool>;
    }

    pub(crate) fn reach(point: Point) {
        let _ = AT.try_with(|callback| callback(point));
    }
}

#[cfg(test)]
impl ValueReplica {
    pub(crate) fn plan022_test_journal(&self) -> &ValueJournal {
        &self.journal
    }
}

#[cfg(test)]
pub(super) mod journal_cost {
    use std::cell::Cell;

    #[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
    pub(crate) struct Cost {
        pub(crate) reads: usize,
        pub(crate) installs: usize,
        pub(crate) decisions: usize,
    }

    tokio::task_local! { pub(crate) static COST: Cell<Cost>; }

    pub(crate) fn read() {
        let _ = COST.try_with(|cost| {
            let mut value = cost.get();
            value.reads += 1;
            cost.set(value);
        });
    }

    pub(crate) fn decision() {
        let _ = COST.try_with(|cost| {
            let mut value = cost.get();
            value.decisions += 1;
            cost.set(value);
        });
    }

    pub(crate) fn install() {
        let _ = COST.try_with(|cost| {
            let mut value = cost.get();
            value.installs += 1;
            cost.set(value);
        });
    }
}

pub(super) enum PreparedWrite<'db, 'req> {
    Answer(AppliedOutcome),
    Write(Box<InstalledWrite<'db>>, AppliedOutcome),
    Finish {
        predecessor: Box<Predecessor>,
        pending: PendingFlush<'db>,
        next: WriteInput<'req>,
    },
}

pub(super) struct Predecessor {
    pub(super) mutation: Mutation,
    cut: Option<PromotionWriteCut>,
    prefix: PartitionValuePrefix,
    prior: Option<PartitionValuePrefix>,
    term: u64,
}

#[derive(Debug)]
pub(super) struct CompletionRefused;

pub(super) enum ExactAck {
    Confirmed,
    Mismatch,
    Decode,
    Failed,
}

pub(super) async fn apply_exact_replica(
    transport: &dyn ReplicaTransport,
    target: &PartitionMember,
    mutation: &Mutation,
    prefix: PartitionValuePrefix,
    version: u16,
    #[cfg(feature = "od7-read-trace")] capture: Option<(
        &mut Vec<super::confirmation_trace::Ack>,
        &mut Option<super::confirmation_trace::Ack>,
    )>,
) -> ExactAck {
    let ack = transport
        .apply(ReplicaApply {
            version,
            target: target.clone(),
            mutation: mutation.clone(),
        })
        .await;
    let expected = ReplicaApplyAck {
        version,
        replica: target.clone(),
        prefix,
    };
    #[cfg(feature = "od7-read-trace")]
    if let (Ok(ack), Some((exact, response))) = (&ack, capture) {
        let received = super::confirmation_trace::Ack {
            version: ack.version,
            replica: (&ack.replica).into(),
            prefix: ack.prefix.into(),
        };
        if *ack == expected {
            exact.push(received.clone());
        }
        *response = Some(received);
    }
    match ack {
        Ok(ack) if ack == expected => ExactAck::Confirmed,
        // A reply that arrived but cannot be read is as untrusted as a wrong one.
        Ok(_) => ExactAck::Mismatch,
        Err(CacheError::Decode(_)) => ExactAck::Decode,
        Err(_) => ExactAck::Failed,
    }
}

pub(super) fn retry_image(
    pending: &Mutation,
    input: &WriteInput<'_>,
) -> Option<(Mutation, ClientResponse)> {
    let decision = pending.decision.as_ref()?;
    if pending.key != input.key
        || pending.identity != input.identity
        || decision.request != input.fingerprint
    {
        return None;
    }
    if pending.identity.is_none()
        && !(pending.expires_not_before_ms.is_none()
            && !pending.outcome_only
            && decision.response == ClientResponse::Stored
            && matches!((&pending.record.state, input.operation),
                (ReplicatedSlot::Value { value, .. }, WriteOp::Put(request, None)) if value.as_slice() == request))
    {
        return None;
    }
    Some((pending.clone(), decision.response.clone()))
}

impl Predecessor {
    #[cfg(feature = "od7-read-trace")]
    pub(super) fn trace_installation(&self, trace: &mut put_path::Trace) {
        trace.installed("predecessor", &self.mutation, self.prefix, self.prior);
    }

    fn admitted(&self, snapshot: &RaftPartitionSnapshot) -> bool {
        std::iter::once(&self.mutation.owner)
            .chain(&self.mutation.backups)
            .all(|member| admitted(snapshot, member))
    }

    fn still_pending<S: RaftLogStore>(
        &self,
        backend: &ValueBackend<S>,
        snapshot: &RaftPartitionSnapshot,
        deadline: Instant,
    ) -> bool {
        self.admitted(snapshot)
            && backend.allows_installed(
                snapshot,
                &self.mutation,
                self.prior,
                self.cut.as_ref(),
                deadline,
            )
    }

    pub(super) fn certified<S: RaftLogStore>(
        &self,
        backend: &ValueBackend<S>,
        snapshot: &RaftPartitionSnapshot,
        deadline: Instant,
    ) -> bool {
        if snapshot.term != self.term
            || snapshot.value_prefixes.get(&self.prefix.partition) != Some(&self.prefix)
        {
            return false;
        }
        let cut = PromotionWriteCut::from_snapshot(snapshot, self.prefix.partition);
        self.admitted(snapshot)
            && cut.is_some() == self.cut.is_some()
            && backend.allows_installed(
                snapshot,
                &self.mutation,
                Some(self.prefix),
                cut.as_ref(),
                deadline,
            )
    }

    fn check_applied<S: RaftLogStore>(
        &self,
        backend: &ValueBackend<S>,
        deadline: Instant,
    ) -> Result<(), CompletionRefused> {
        if backend.raft.with_applied_partition_snapshot(|snapshot| {
            self.certified(backend, &snapshot, deadline)
        }) == Some(true)
        {
            Ok(())
        } else {
            Err(CompletionRefused)
        }
    }

    fn check<S: RaftLogStore>(
        &self,
        backend: &ValueBackend<S>,
        fence: &RaftValueWriteFence<'_, S>,
        deadline: Instant,
    ) -> Result<bool, CompletionRefused> {
        let mut certified = false;
        fence
            .check(|snapshot| {
                certified = self.certified(backend, snapshot, deadline);
                certified || self.still_pending(backend, snapshot, deadline)
            })
            .map_err(|_| CompletionRefused)?;
        Ok(certified)
    }
}

impl<S: RaftLogStore> ValueBackend<S> {
    /// The caller holds storage and the Raft write fence during installation.
    pub(super) fn prepare_predecessor<'a>(
        &self,
        image: &Mutation,
        next: WriteInput<'a>,
        snapshot: &RaftPartitionSnapshot,
        prior: Option<PartitionValuePrefix>,
        cut: Option<PromotionWriteCut>,
        deadline: Instant,
    ) -> Result<PreparedWrite<'_, 'a>, ClientErrorEnvelope> {
        #[cfg(all(test, feature = "od7-read-trace"))]
        test_point::reach(test_point::Point::BeforePredecessorPrepare);
        let predecessor = Predecessor {
            mutation: image.clone(),
            cut,
            prefix: image.certificate(),
            prior,
            term: snapshot.term,
        };
        if image.identity.is_some()
            || image.outcome_only
            || image.owner != self.replica.local
            || image.record.partition != next.partition
            || prior.map_or(0, |p| p.version).checked_add(1) != Some(image.record.version)
            || image.previous != prior.map_or([0; 32], |p| p.digest)
            || !self.replica.admits_mutation(image)
            || !predecessor.still_pending(self, snapshot, deadline)
        {
            return Err(before_apply());
        }
        #[cfg(test)]
        journal_cost::install();
        let InstallResult::Pending(pending) = self
            .replica
            .journal
            .install(prior, image.clone(), true)
            .map_err(|_| before_apply())?
        else {
            return Err(before_apply());
        };
        Ok(PreparedWrite::Finish {
            predecessor: Box::new(predecessor),
            pending,
            next,
        })
    }

    pub(super) async fn finish_before_next_write(
        &self,
        lane: &Lane,
        predecessor: &Predecessor,
        fence: RaftValueWriteFence<'_, S>,
        next: &WriteInput<'_>,
        deadline: Instant,
        #[cfg(feature = "od7-read-trace")] mut trace: Option<&mut put_path::Trace>,
    ) -> Result<(RaftReadIndexProof<'_, S>, Option<PromotionWriteCut>), ClientErrorEnvelope> {
        #[cfg(feature = "od7-read-trace")]
        let completion = trace.as_deref_mut().map(|trace| {
            trace.start_predecessor(&predecessor.mutation, predecessor.prefix, predecessor.prior)
        });
        self.finish_anonymous_pending(
            lane,
            predecessor,
            fence,
            deadline,
            #[cfg(feature = "od7-read-trace")]
            completion,
        )
        .await
        .map_err(|_| before_apply())?;
        if Instant::now() >= deadline {
            return Err(before_apply());
        }
        let proof = crate::imap_owner_read::request_predecessor_read_index(
            &self.raft,
            &self.raft_transport,
            deadline,
            #[cfg(feature = "od7-read-trace")]
            trace.map(|trace| trace.predecessor_read(predecessor.prefix)),
        )
        .await?;
        predecessor
            .check_applied(self, deadline)
            .map_err(|_| before_apply())?;
        let ready = if predecessor.cut.is_some() {
            Some(
                self.ready_to_write(
                    lane,
                    next,
                    None,
                    None,
                    deadline,
                    #[cfg(feature = "od7-read-trace")]
                    None,
                )
                .await
                .ok_or_else(before_apply)?,
            )
        } else {
            self.check_pending_backup_coverage(predecessor, deadline)
                .await
                .map_err(|_| before_apply())?;
            None
        };
        Ok((proof, ready))
    }

    async fn finish_anonymous_pending(
        &self,
        lane: &Lane,
        predecessor: &Predecessor,
        fence: RaftValueWriteFence<'_, S>,
        deadline: Instant,
        #[cfg(feature = "od7-read-trace")] mut completion: Option<
            &mut put_path::PredecessorCompletion,
        >,
    ) -> Result<(), CompletionRefused> {
        let prefix = predecessor.prefix;
        let mutation = &predecessor.mutation;
        let finish = timeout_at(deadline, async {
            if predecessor.check(self, &fence, deadline)? {
                return Ok(());
            }
            let version = mutation.wire_version();
            for target in &mutation.backups {
                if predecessor.check(self, &fence, deadline)? {
                    return Ok(());
                }
                let transport = self.value_transport.as_ref().ok_or(CompletionRefused)?;
                #[cfg(feature = "od7-read-trace")]
                let mut response = None;
                let ack = apply_exact_replica(
                    transport.as_ref(),
                    target,
                    mutation,
                    prefix,
                    version,
                    #[cfg(feature = "od7-read-trace")]
                    completion
                        .as_deref_mut()
                        .map(|trace| (&mut trace.acks, &mut response)),
                )
                .await;
                #[cfg(test)]
                if matches!(ack, ExactAck::Confirmed) {
                    if let Ok(gate) = test_point::AFTER_ACK.try_with(Arc::clone) {
                        gate.entered.add_permits(1);
                        gate.resume.acquire().await.unwrap().forget();
                    }
                }
                if predecessor.check(self, &fence, deadline)? {
                    return Ok(());
                }
                if !matches!(ack, ExactAck::Confirmed) {
                    return Err(CompletionRefused);
                }
            }
            {
                let _storage = lane.storage.try_lock().map_err(|_| CompletionRefused)?;
                if predecessor.check(self, &fence, deadline)? {
                    return Ok(());
                }
                self.check_installed(mutation)
                    .map_err(|_| CompletionRefused)?;
                #[cfg(feature = "od7-read-trace")]
                if let Some(trace) = completion.as_deref_mut() {
                    trace.proposal = "entered";
                }
                let admission = fence.propose(prefix, predecessor.prior, |snapshot| {
                    #[cfg(test)]
                    if test_point::REFUSE_FIRST_PROPOSAL
                        .try_with(|visited| !visited.swap(true, Ordering::AcqRel))
                        .unwrap_or(false)
                    {
                        return false;
                    }
                    predecessor.still_pending(self, snapshot, deadline)
                });
                #[cfg(feature = "od7-read-trace")]
                if let Some(trace) = completion.as_deref_mut() {
                    trace.proposal = match &admission {
                        Ok(()) => "admitted",
                        Err(hydracache_cluster_raft::RaftReadIndexError::Runtime(_)) => {
                            "runtime_unknown"
                        }
                        Err(_) => "refused",
                    };
                }
                if admission.is_err() {
                    return predecessor.check_applied(self, deadline);
                }
            }
            if Instant::now() >= deadline {
                return Err(CompletionRefused);
            }
            let _ = send_raft_messages_with_diagnostics(
                &self.raft_transport,
                self.raft.take_outbound_messages(),
                None,
            )
            .await;
            loop {
                #[cfg(test)]
                test_point::reach(test_point::Point::CheckProposedPrefix);
                let view = self.raft.partition_snapshot().ok_or(CompletionRefused)?;
                if predecessor.certified(self, &view, deadline) {
                    return Ok(());
                }
                if view.term != predecessor.term
                    || !predecessor.still_pending(self, &view, deadline)
                {
                    return Err(CompletionRefused);
                }
                sleep(Duration::from_millis(5)).await;
            }
        });
        #[cfg(not(feature = "od7-read-trace"))]
        {
            finish.await.map_err(|_| CompletionRefused)?
        }
        #[cfg(feature = "od7-read-trace")]
        {
            let result = finish.await.map_err(|_| CompletionRefused)?;
            if let Some(trace) = completion {
                trace.outcome = match &result {
                    Ok(()) => "certified",
                    Err(_) if matches!(trace.proposal, "not_entered" | "refused") => "refused",
                    Err(_) => "unknown",
                };
            }
            result
        }
    }

    async fn check_pending_backup_coverage(
        &self,
        predecessor: &Predecessor,
        deadline: Instant,
    ) -> Result<(), CompletionRefused> {
        let prefix = predecessor.prefix;
        for target in &predecessor.mutation.backups {
            predecessor.check_applied(self, deadline)?;
            let expected = ReplicaPrefix {
                target: target.clone(),
                epoch: prefix.epoch,
                partition: prefix.partition,
                required: Some(prefix),
                wave: None,
            };
            if self
                .probe_backup_prefix(&expected, deadline)
                .await
                .as_ref()
                .ok()
                != Some(&expected)
            {
                return Err(CompletionRefused);
            }
        }
        Ok(())
    }
}
