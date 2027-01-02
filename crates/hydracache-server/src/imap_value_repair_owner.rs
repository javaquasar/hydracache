use super::*;
use crate::imap_value_journal::CapturedTransfer;
use crate::imap_value_repair::{
    admits_repair, admits_transfer, bytes_digest, is_prefix_at_most, version, BackupTransfer,
    RepairManifest, RepairStep, ReplicaRepairOutcome, FINAL_CUT_WAIT, FINAL_DELTA_BYTES,
    FINAL_DELTA_ROWS, REPAIR_WAIT,
};
use hydracache::PartitionReplicaRepair;

/// One lost ReadIndex reply must not use up the transfer's whole deadline.
const READ_ATTEMPT_WAIT: Duration = Duration::from_millis(500);

impl ValueReplica {
    pub(crate) fn receive_repair<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        source: &str,
        epoch: u64,
        request: RepairRequest,
    ) -> CacheResult<RepairReceipt> {
        self.receive_repair_at_cut(
            raft,
            source,
            epoch,
            request,
            #[cfg(test)]
            || {},
        )
    }

    pub(super) fn receive_repair_at_cut<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        source: &str,
        epoch: u64,
        request: RepairRequest,
        #[cfg(test)] during_scan: impl FnOnce(),
    ) -> CacheResult<RepairReceipt> {
        let plan = &request.manifest.plan;
        let partition = plan.partition;
        if self.local != plan.target
            || source != plan.owner.node.as_str()
            || epoch != plan.old_epoch.value()
            || request.manifest.scope != self.repair_scope()
        {
            return Err(repair_error(
                "transfer sender, target, epoch or scope does not match",
            ));
        }
        let _staging = self
            .repair_receiver
            .try_lock()
            .map_err(|_| repair_error("recipient busy"))?;
        let lane = self
            .lane(partition)
            .ok_or_else(|| repair_error("unknown partition"))?;
        if matches!(request.step, RepairStep::Install) {
            let _storage = lane
                .storage
                .try_lock()
                .map_err(|_| repair_error("recipient lane busy"))?;
            // Keep exclusive staging ownership across all cuts. Validation
            // reads only staged bytes and confers no right to publish them.
            let manifest = &request.manifest;
            raft.with_applied_partition_snapshot(|snapshot| admit_image(&snapshot, manifest))
                .ok_or_else(|| repair_error("recipient Raft view unavailable"))??;
            #[cfg(test)]
            let hook = std::cell::Cell::new(Some(during_scan));
            let prepared = self.journal.prepare_snapshot_install(manifest, |key| {
                #[cfg(test)]
                if let Some(hook) = hook.take() {
                    hook();
                }
                self.scope.admits_storage_key(key, partition)
            })?;
            prepared.recheck_root()?;
            let unavailable = || repair_error("recipient Raft view unavailable");
            let fenced = raft
                .with_applied_partition_snapshot(|snapshot| {
                    admit_image(&snapshot, manifest)?;
                    prepared.fence()
                })
                .ok_or_else(unavailable)??;
            let written = fenced.write_rows()?;
            let published = raft
                .with_applied_partition_snapshot(|snapshot| {
                    admit_image(&snapshot, manifest)?;
                    written.publish()
                })
                .ok_or_else(unavailable)??;
            let receipt = published.finish()?;
            // Raft may have advanced during the final disk barrier. A durable
            // image can survive the old transfer, but its receipt cannot.
            raft.with_applied_partition_snapshot(|snapshot| admit_image(&snapshot, manifest))
                .ok_or_else(unavailable)??;
            return Ok(receipt);
        }
        let RepairRequest { manifest, step } = request;
        let (delta, seal) = match &step {
            RepairStep::Delta { mutation } => (
                Some((
                    mutation.certificate(),
                    mutation.backups.clone(),
                    self.admits_mutation(mutation),
                )),
                None,
            ),
            RepairStep::Seal { prefix } => (None, Some(*prefix)),
            _ => (None, None),
        };
        let admit = |snapshot: &RaftPartitionSnapshot| {
            admit_image(snapshot, &manifest)?;
            let latest = snapshot.value_prefixes.get(&partition).copied();
            if let Some((certificate, backups, valid)) = &delta {
                if !valid
                    || !is_prefix_at_most(Some(*certificate), latest)
                    || self
                        .placement(snapshot, partition)
                        .is_none_or(|placement| placement.backups != *backups)
                {
                    return Err(repair_error(
                        "delta is outside the applied certificate or placement",
                    ));
                }
            }
            if seal.is_some_and(|prefix| prefix != latest) {
                return Err(repair_error(
                    "recipient has not applied the final Raft certificate",
                ));
            }
            Ok(())
        };
        let receive = |snapshot: RaftPartitionSnapshot| {
            admit(&snapshot)?;
            self.journal.install_received_step(
                &manifest,
                step,
                |key| self.scope.admits_storage_key(key, partition),
                |previous_partition| {
                    self.placement(&snapshot, previous_partition)
                        .is_some_and(|placement| {
                            placement.primary.node != self.local.node
                                && placement
                                    .backups
                                    .iter()
                                    .all(|backup| backup.node != self.local.node)
                        })
                },
            )
        };
        let unavailable = || repair_error("recipient Raft view unavailable");
        if delta.is_some() || seal.is_some() {
            let _storage = lane
                .storage
                .try_lock()
                .map_err(|_| repair_error("recipient lane busy"))?;
            let pending = raft
                .with_applied_partition_snapshot(receive)
                .ok_or_else(unavailable)??;
            // Keep the staging and storage locks through flush and revalidation.
            let receipt = pending.finish()?;
            raft.with_applied_partition_snapshot(|snapshot| admit(&snapshot))
                .ok_or_else(unavailable)??;
            Ok(receipt)
        } else {
            receive(raft.partition_snapshot().ok_or_else(unavailable)?)?.finish()
        }
    }

    pub(crate) async fn repair_backup<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        raft_transport: &Arc<dyn RaftMessageSink>,
        transport: &dyn ReplicaTransport,
        partition: PartitionId,
        replaced: PartitionMember,
        target: PartitionMember,
    ) -> CacheResult<ReplicaRepairOutcome> {
        self.transfer_backup(
            raft,
            raft_transport,
            transport,
            BackupTransfer {
                partition,
                replaced,
                target,
                wave: None,
            },
        )
        .await
    }

    pub(super) async fn transfer_backup<S: RaftLogStore>(
        &self,
        raft: &RaftMetadataRuntime<S>,
        raft_transport: &Arc<dyn RaftMessageSink>,
        transport: &dyn ReplicaTransport,
        slot: BackupTransfer,
    ) -> CacheResult<ReplicaRepairOutcome> {
        let BackupTransfer {
            partition,
            replaced,
            target,
            wave,
        } = slot;
        let _transfer = self
            .repair_sender
            .try_acquire()
            .map_err(|_| repair_error("sender busy"))?;
        let lane = self
            .lane(partition)
            .ok_or_else(|| repair_error("unknown partition"))?;
        let started = Instant::now();
        let deadline = started + REPAIR_WAIT;
        let writer = acquire_writer(lane, deadline).await?;
        // This read holds the writer lane. The caller retries a failed transfer.
        let proof = read_attempt(raft, raft_transport, deadline).await?;
        let (plan, backups) = proof
            .with_snapshot(|snapshot, _| {
                if !self.roster_compatible(&snapshot) {
                    return Err(repair_error("replica repair value generation mismatch"));
                }
                if let Some(prior) = snapshot.value_repairs.get(&partition).filter(|prior| {
                    prior.owner == self.local
                        && prior.replaced == replaced
                        && prior.target == target
                        && prior.wave == wave
                        && admitted(&snapshot, &self.local)
                        && admitted(&snapshot, &target)
                }) {
                    return Ok((prior.clone(), None));
                }
                let next_epoch = snapshot
                    .epoch
                    .value()
                    .checked_add(1)
                    .ok_or_else(|| repair_error("epoch exhausted"))?;
                let placement = self
                    .placement(&snapshot, partition)
                    .filter(|placement| placement.primary == self.local)
                    .ok_or_else(|| repair_error("local member does not own the partition"))?;
                let plan = PartitionReplicaRepair {
                    partition,
                    old_epoch: snapshot.epoch,
                    new_epoch: ClusterEpoch::new(next_epoch),
                    owner: self.local.clone(),
                    replaced,
                    target,
                    required: snapshot.value_prefixes.get(&partition).copied(),
                    snapshot_digest: [0; 32],
                    prior_backups: (!snapshot.value_promotions.contains_key(&partition))
                        .then(|| placement.backups.clone()),
                    wave,
                };
                if !admits_repair(&snapshot, &plan) {
                    return Err(repair_error("owner has no matching replacement slot"));
                }
                Ok((plan, Some(placement.backups)))
            })
            .map_err(|_| repair_error("owner Raft authority changed"))??;
        let Some(backups) = backups else {
            if let Some(capture) = self
                .journal
                .captured_transfer()?
                .filter(|capture| matches_slot(&capture.manifest.plan, &plan))
            {
                self.clear_capture(&capture.manifest)?;
            }
            return Ok(ReplicaRepairOutcome {
                plan,
                resumed_from: 0,
                chunks: 0,
                deltas: 0,
            });
        };
        let manifest = self.capture_image(plan, &backups)?;
        drop(writer);
        let transfer = LiveRepair {
            raft,
            raft_transport,
            transport,
            lane,
            journal: &self.journal,
            manifest: &manifest,
        };
        let progress = |stage: &str, next_chunk: u32| {
            if self
                .operations
                .as_ref()
                .is_some_and(|ops| ops.observes_evacuation())
            {
                eprintln!(
                    "HYDRACACHE_IMAP_SNAPSHOT stage={stage} partition={} epoch={} next_chunk={next_chunk} chunks={} bytes={} attempt_ms={}",
                    partition.value(),
                    manifest.plan.old_epoch.value(),
                    manifest.chunks(),
                    manifest.image_len,
                    started.elapsed().as_millis(),
                );
            }
        };
        timeout_at(deadline, async {
            let resumed_from = send_step(transport, &manifest, RepairStep::Status)
                .await?
                .next;
            progress("resume", resumed_from);
            for index in resumed_from..manifest.chunks() {
                let bytes = self.journal.captured_chunk(&manifest, index)?;
                let ack = send_step(
                    transport,
                    &manifest,
                    RepairStep::Chunk {
                        index,
                        digest: bytes_digest(&bytes),
                        bytes,
                    },
                )
                .await?;
                if ack.next != index + 1 || ack.installed {
                    return Err(repair_error("recipient acknowledged a different chunk"));
                }
                if index == resumed_from || ack.next == manifest.chunks() {
                    progress("chunk_staged", ack.next);
                }
            }
            let installed = send_step(transport, &manifest, RepairStep::Install).await?;
            if !installed.installed {
                return Err(repair_error("recipient did not confirm a durable image"));
            }
            progress("installed", manifest.chunks());
            let plan = transfer.finish(installed.applied, deadline).await?;
            progress("activated", manifest.chunks());
            if let Some(operations) = &self.operations {
                operations.counters.repairs.fetch_add(1, Ordering::Relaxed);
            }
            // Once the new epoch is applied, old-epoch owner applies are
            // fenced and new writes cannot append to this capture.
            self.journal.finish_capture(&manifest)?;
            Ok(ReplicaRepairOutcome {
                deltas: version(plan.required) - version(manifest.plan.required),
                plan,
                resumed_from,
                chunks: manifest.chunks(),
            })
        })
        .await
        .map_err(|_| repair_error("transfer or activation timed out"))?
    }

    fn capture_image(
        &self,
        plan: PartitionReplicaRepair,
        backups: &[PartitionMember],
    ) -> CacheResult<RepairManifest> {
        let scope = self.repair_scope();
        let mut resume = None;
        if let Some(CapturedTransfer { manifest, .. }) = self.journal.captured_transfer()? {
            let prior = &manifest.plan;
            if prior.old_epoch == plan.old_epoch && matches_slot(prior, &plan) {
                if manifest.scope != scope
                    || prior.prior_backups != plan.prior_backups
                    || !is_prefix_at_most(prior.required, plan.required)
                {
                    return Err(repair_error("source snapshot cut is no longer current"));
                }
                resume = Some(manifest);
            } else if prior.old_epoch == plan.old_epoch && prior.partition != plan.partition {
                return Err(repair_error(
                    "another partition has an unfinished source capture",
                ));
            } else {
                self.clear_capture(&manifest)?;
            }
        }
        let lane = self
            .lane(plan.partition)
            .ok_or_else(|| repair_error("unknown partition"))?;
        let _storage = lane
            .storage
            .try_lock()
            .map_err(|_| repair_error("owner storage lane busy"))?;
        let partition = plan.partition;
        let certified = plan.required;
        let manifest = if let Some(manifest) = resume {
            self.journal.verify_capture(&manifest)?;
            manifest
        } else {
            self.journal.capture_source_image(plan, scope, |key| {
                self.scope.admits_storage_key(key, partition)
            })?
        };
        self.journal
            .capture_pending_delta(&manifest, certified, |pending| {
                pending.backups == backups && self.admits_mutation(pending)
            })?;
        Ok(manifest)
    }

    fn clear_capture(&self, manifest: &RepairManifest) -> CacheResult<()> {
        let lane = self
            .lane(manifest.plan.partition)
            .ok_or_else(|| repair_error("unknown partition"))?;
        let _storage = lane
            .storage
            .try_lock()
            .map_err(|_| repair_error("source storage lane busy"))?;
        self.journal.finish_capture(manifest)
    }

    pub(super) fn repair_scope(&self) -> [u8; 32] {
        let (tenant, namespace, generation) = self.scope.identity();
        hash((1u16, tenant, namespace.as_str(), generation.get()))
    }
}

fn admit_image(snapshot: &RaftPartitionSnapshot, manifest: &RepairManifest) -> CacheResult<()> {
    if !admits_transfer(snapshot, &manifest.plan) {
        return Err(repair_error("recipient has no matching applied cut"));
    }
    if manifest.plan.wave.is_some()
        && snapshot
            .primary_rebalance
            .as_ref()
            .is_none_or(|wave| wave.scope != manifest.scope)
    {
        return Err(repair_error("primary wave has a different value scope"));
    }
    Ok(())
}

fn matches_slot(left: &PartitionReplicaRepair, right: &PartitionReplicaRepair) -> bool {
    left.partition == right.partition
        && left.owner == right.owner
        && left.replaced == right.replaced
        && left.target == right.target
        && left.wave == right.wave
}

pub(super) async fn acquire_writer(
    lane: &Lane,
    deadline: Instant,
) -> CacheResult<tokio::sync::SemaphorePermit<'_>> {
    timeout_at(deadline, lane.writer.acquire())
        .await
        .map_err(|_| repair_error("owner writer lane timed out"))?
        .map_err(|_| repair_error("owner writer lane closed"))
}

/// Ask for one ReadIndex. An expired deadline must not issue a request.
pub(super) async fn read_attempt<'a, S: RaftLogStore>(
    raft: &'a RaftMetadataRuntime<S>,
    raft_transport: &Arc<dyn RaftMessageSink>,
    deadline: Instant,
) -> CacheResult<RaftReadIndexProof<'a, S>> {
    let now = Instant::now();
    if now >= deadline {
        return Err(repair_error("owner Raft read deadline expired"));
    }
    request_read_index(raft, raft_transport, deadline.min(now + READ_ATTEMPT_WAIT))
        .await
        .map_err(|_| repair_error("owner Raft authority unavailable"))
}

struct LiveRepair<'a, S: RaftLogStore> {
    raft: &'a RaftMetadataRuntime<S>,
    raft_transport: &'a Arc<dyn RaftMessageSink>,
    transport: &'a dyn ReplicaTransport,
    lane: &'a Lane,
    journal: &'a ValueJournal,
    manifest: &'a RepairManifest,
}

impl<S: RaftLogStore> LiveRepair<'_, S> {
    async fn certified(&self, deadline: Instant) -> CacheResult<Option<PartitionValuePrefix>> {
        // A new leader drops a read asked before its first commit and never
        // answers it. Ask again with a new request; a failed transfer resumes
        // from its staged image.
        let deadline = deadline.min(Instant::now() + FINAL_CUT_WAIT);
        let proof = loop {
            if let Ok(proof) = read_attempt(self.raft, self.raft_transport, deadline).await {
                break proof;
            }
            tokio::time::sleep_until(deadline.min(Instant::now() + Duration::from_millis(20)))
                .await;
            if Instant::now() >= deadline {
                return Err(repair_error(
                    "owner Raft authority unavailable during catch-up",
                ));
            }
        };
        proof
            .with_snapshot(|snapshot, _| {
                if !admits_transfer(&snapshot, &self.manifest.plan) {
                    return Err(repair_error("replica placement changed during catch-up"));
                }
                Ok(snapshot
                    .value_prefixes
                    .get(&self.manifest.plan.partition)
                    .copied())
            })
            .map_err(|_| repair_error("catch-up ReadIndex was fenced"))?
    }

    async fn finish(
        &self,
        mut cursor: Option<PartitionValuePrefix>,
        deadline: Instant,
    ) -> CacheResult<PartitionReplicaRepair> {
        loop {
            let watermark = self.certified(deadline).await?;
            let (deltas, _) = self
                .journal
                .captured_deltas(self.manifest, cursor, watermark)?;
            self.send_deltas(deltas).await?;
            cursor = watermark;
            let writer = acquire_writer(self.lane, deadline).await?;
            let cut_deadline = deadline.min(Instant::now() + FINAL_CUT_WAIT);
            let final_prefix = self.certified(cut_deadline).await?;
            if version(final_prefix).saturating_sub(version(cursor)) > FINAL_DELTA_ROWS {
                drop(writer);
                let (gap, _) = self
                    .journal
                    .captured_deltas(self.manifest, cursor, final_prefix)?;
                self.send_deltas(gap).await?;
                cursor = final_prefix;
                continue;
            }
            let (tail, bytes) =
                self.journal
                    .captured_deltas(self.manifest, cursor, final_prefix)?;
            if bytes > FINAL_DELTA_BYTES {
                drop(writer);
                self.send_deltas(tail).await?;
                cursor = final_prefix;
                continue;
            }
            let result = timeout_at(cut_deadline, async {
                self.send_deltas(tail).await?;
                let confirmed = self
                    .send_progress(RepairStep::Seal {
                        prefix: final_prefix,
                    })
                    .await?;
                if !confirmed.installed || confirmed.applied != final_prefix {
                    return Err(repair_error("recipient did not seal the final prefix"));
                }
                self.activate(final_prefix).await
            })
            .await
            .map_err(|_| repair_error("final replica cut timed out"))?;
            drop(writer);
            return result;
        }
    }

    async fn send_deltas(&self, deltas: Vec<Mutation>) -> CacheResult<()> {
        for mutation in deltas {
            let expected = mutation.certificate();
            let ack = self
                .send_progress(RepairStep::Delta {
                    mutation: Box::new(mutation),
                })
                .await?;
            if !ack.installed || ack.applied != Some(expected) {
                return Err(repair_error("recipient acknowledged a different delta"));
            }
        }
        Ok(())
    }

    async fn send_progress(&self, step: RepairStep) -> CacheResult<RepairReceipt> {
        // The recipient can be one Raft append behind the source. A retry is
        // safe because both steps acknowledge the exact durable certificate.
        for _ in 0..3 {
            if let Ok(ack) = send_step(self.transport, self.manifest, step.clone()).await {
                return Ok(ack);
            }
            sleep(Duration::from_millis(20)).await;
        }
        send_step(self.transport, self.manifest, step).await
    }

    async fn activate(
        &self,
        final_prefix: Option<PartitionValuePrefix>,
    ) -> CacheResult<PartitionReplicaRepair> {
        let mut plan = self.manifest.plan.clone();
        plan.required = final_prefix;
        if self
            .raft
            .with_applied_partition_snapshot(|snapshot| admits_repair(&snapshot, &plan))
            != Some(true)
        {
            return Err(repair_error(
                "certified placement changed before activation",
            ));
        }
        let propose = || self.raft.propose_value_repair(plan.clone());
        #[cfg(feature = "od7-read-trace")]
        let propose = || {
            let origin = if plan.wave.is_some() {
                "wave_seed"
            } else if plan.replaced.node == plan.target.node {
                "same_node_repair"
            } else {
                "backup_replace"
            };
            hydracache_cluster_raft::od7_epoch_trace::with_origin(origin, propose)
        };
        propose()?;
        let _ = send_raft_messages_with_diagnostics(
            self.raft_transport,
            self.raft.take_outbound_messages(),
            None,
        )
        .await;
        loop {
            let snapshot = self
                .raft
                .partition_snapshot()
                .ok_or_else(|| repair_error("activation view unavailable"))?;
            if snapshot.value_repairs.get(&plan.partition) == Some(&plan) {
                return Ok(plan);
            }
            if snapshot.epoch != plan.old_epoch {
                return Err(repair_error(
                    "replacement did not commit at the expected cut",
                ));
            }
            sleep(Duration::from_millis(5)).await;
        }
    }
}

async fn send_step(
    transport: &dyn ReplicaTransport,
    manifest: &RepairManifest,
    step: RepairStep,
) -> CacheResult<RepairReceipt> {
    let receipt = transport
        .repair(RepairRequest {
            manifest: manifest.clone(),
            step,
        })
        .await?;
    if receipt.manifest != *manifest
        || receipt.next > manifest.chunks()
        || (receipt.installed && receipt.next != manifest.chunks())
        || (receipt.installed && !is_prefix_at_most(manifest.plan.required, receipt.applied))
        || (!receipt.installed && receipt.applied.is_some())
    {
        return Err(repair_error("recipient acknowledged another transfer"));
    }
    Ok(receipt)
}
