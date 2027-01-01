//! Owner-side path for the clean M3 fixture's anonymous PUTs.

use std::io::Write;

use hydracache_client_protocol::ClientErrorEnvelope;
use hydracache_cluster_raft::{
    RaftFenceRefusal, RaftFenceTrace, RaftPartitionSnapshot, RaftPutCandidate, RaftPutDiagnostic,
    RaftPutObservation,
};
use serde::Serialize;
use tokio::time::Instant;

use super::confirmation_trace::{
    Ack, ApplyError, ApplyRecovery, ConfirmationAttempt, ContinuationAttempt, Outcome,
    PredecessorRead, ProbeRequest, ProbeResponse, ProbeSlot, ReplicaApplyAttempt, ReplicationCut,
    Role, Roles,
};
use super::{
    CacheError, CacheResult, ClusterEpoch, ExactAck, Mutation, PartitionMember,
    PartitionValuePrefix, ReplicaPrefix, AMBIGUOUS_DETAIL,
};

fn remaining_ns(deadline: Instant, at: Instant) -> u64 {
    deadline
        .saturating_duration_since(at)
        .as_nanos()
        .min(u64::MAX as u128) as u64
}

pub(super) fn finish_probe(
    probe: &mut ProbeSlot,
    expected: &ReplicaPrefix,
    echo: &CacheResult<ReplicaPrefix>,
    deadline: Instant,
) {
    probe
        .request
        .as_mut()
        .expect("sent probe")
        .finished_remaining_ns = Some(remaining_ns(deadline, Instant::now()));
    probe.response = Some(match echo {
        Ok(echo) if echo == expected => ProbeResponse::Echo {
            target: (&echo.target).into(),
            epoch: echo.epoch.value(),
            partition: echo.partition.value(),
            required: echo.required.map(Into::into),
            wave: echo.wave.map(ClusterEpoch::value),
        },
        Ok(echo) => ProbeResponse::Mismatch {
            target: (&echo.target).into(),
            epoch: echo.epoch.value(),
            partition: echo.partition.value(),
            required: echo.required.map(Into::into),
            wave: echo.wave.map(ClusterEpoch::value),
        },
        Err(CacheError::Decode(_)) => ProbeResponse::Decode,
        Err(_) => ProbeResponse::Call,
    });
}

pub(super) fn stamp(snapshot: &RaftPartitionSnapshot) -> (u64, u64) {
    (snapshot.term, snapshot.epoch.value())
}

#[derive(Debug, Serialize)]
pub(super) struct Event {
    pub(super) stage: &'static str,
    pub(super) outcome: &'static str,
    pub(super) remaining_us: u64,
    pub(super) term: Option<u64>,
    pub(super) epoch: Option<u64>,
}

#[derive(Debug, Default, Serialize)]
pub(super) struct Path {
    pub(super) start_term: Option<u64>,
    pub(super) start_epoch: Option<u64>,
    pub(super) events: Vec<Event>,
    pub(super) refreshed: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) direct_route_epoch: Option<u64>,
    pub(super) proof_context: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    first_read_context: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    initial_registration: Option<serde_json::Value>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    initial_fences: Vec<InitialFence>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    initial_authority_waits: Vec<crate::imap_owner_read::InitialAuthorityPause>,
    #[serde(skip_serializing_if = "Option::is_none")]
    initial_wait_deadline_overrun_ns: Option<u64>,
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    observed_initial: bool,
    pub(super) fence_refusal: Option<RaftFenceRefusal>,
    pub(super) confirmations: Vec<ConfirmationAttempt>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub(super) continuations: Vec<ContinuationAttempt>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) predecessor_read: Option<PredecessorRead>,
    pub(super) replica_acks: Vec<Ack>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub(super) replica_applies: Vec<ReplicaApplyAttempt>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) replication: Option<ReplicationCut>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub(super) readiness_probes: Vec<ProbeSlot>,
    pub(super) continuity: Continuity,
    #[serde(skip_serializing_if = "Option::is_none")]
    watch_revoked_remaining_ns: Option<u64>,
    pub(super) decision_remaining_ns: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    certificate_cut: Option<super::confirmation_trace::CertificateCut>,
}

#[derive(Debug, Serialize)]
struct InitialFence {
    context: String,
    refusal: RaftFenceRefusal,
    readiness_probes: Vec<ProbeSlot>,
    #[serde(skip_serializing_if = "Option::is_none")]
    refresh: Option<serde_json::Value>,
}

#[derive(Debug, Default, Serialize)]
pub(super) struct Continuity {
    candidate_refusal: Option<&'static str>,
    #[serde(flatten)]
    watch: Option<RaftPutDiagnostic>,
    mutation: Option<InstalledImage>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    proposed_images: Vec<InstalledImage>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    installations: Vec<Installation>,
    #[serde(skip_serializing_if = "Option::is_none")]
    predecessor: Option<PredecessorCompletion>,
}

#[derive(Clone, Debug, Serialize)]
struct InstalledImage {
    prefix: super::confirmation_trace::Prefix,
    key_sha256: [u8; 32],
    value_sha256: Option<[u8; 32]>,
}

#[derive(Debug, Serialize)]
struct Installation {
    number: usize,
    kind: &'static str,
    attempt: u64,
    prior: Option<super::confirmation_trace::Prefix>,
    image: InstalledImage,
    flush: &'static str,
}

#[derive(Debug, Serialize)]
pub(super) struct PredecessorCompletion {
    prefix: super::confirmation_trace::Prefix,
    prior: Option<super::confirmation_trace::Prefix>,
    proof_context: Option<String>,
    attempt: u64,
    roles: Roles,
    pub(super) acks: Vec<Ack>,
    pub(super) proposal: &'static str,
    pub(super) outcome: &'static str,
}

impl InstalledImage {
    fn new(mutation: &Mutation, prefix: PartitionValuePrefix) -> Self {
        use crate::imap_value_repair::bytes_digest;
        use hydracache::ReplicatedSlot;

        Self {
            prefix: prefix.into(),
            key_sha256: bytes_digest(mutation.key.as_bytes()),
            value_sha256: match &mutation.record.state {
                ReplicatedSlot::Value { value, .. } => Some(bytes_digest(value)),
                ReplicatedSlot::Tombstone { .. } => None,
            },
        }
    }
}

pub(super) struct Trace {
    invocation: Option<crate::hc2::m3_reply::OwnerTraceId>,
    deadline: Instant,
    path: Option<Path>,
    reply_term_changed: bool,
    fence_checks: Option<RaftFenceTrace>,
    acks: Vec<Ack>,
    watch: Option<RaftPutObservation>,
    image: u64,
    #[cfg(test)]
    capture: Option<tokio::sync::mpsc::UnboundedSender<Path>>,
}

#[cfg(test)]
tokio::task_local! {
    pub(super) static CAPTURE: tokio::sync::mpsc::UnboundedSender<Path>;
}

impl Trace {
    pub(super) fn start(
        deadline: Instant,
        routed_epoch: Option<hydracache::ClusterEpoch>,
    ) -> Option<Self> {
        use crate::hc2::m3_reply::OwnerTraceId;

        let invocation = crate::hc2::m3_reply::owner_trace_id();
        #[cfg(test)]
        let capture = CAPTURE.try_with(Clone::clone).ok();
        #[cfg(test)]
        let enabled = invocation.is_some() || capture.is_some();
        #[cfg(not(test))]
        let enabled = invocation.is_some();
        let trace = enabled.then(|| Self {
            invocation,
            deadline,
            path: Some(Path {
                events: Vec::with_capacity(24),
                ..Path::default()
            }),
            reply_term_changed: false,
            fence_checks: None,
            acks: Vec::new(),
            watch: None,
            image: 1,
            #[cfg(test)]
            capture,
        });
        if let (Some(OwnerTraceId::Forwarded(id)), Some(epoch), Ok((local_epoch, wait_count))) = (
            trace.as_ref().and_then(|trace| trace.invocation.as_ref()),
            routed_epoch,
            crate::hc2::m3_reply::OWNER_PUT_VIEW.try_with(|view| *view),
        ) {
            let mut entered = serde_json::json!({
                "stage": "put_entered", "call_epoch": epoch.value(), "local_epoch": local_epoch.value(),
            });
            if wait_count != 0 {
                entered["wait_count"] = serde_json::json!(wait_count);
            }
            id.record(entered);
        }
        trace
    }

    pub(super) fn read_index_refreshed<S: hydracache_cluster_raft::RaftLogStore>(
        &mut self,
        permit: &hydracache_cluster_raft::RaftReadIndexRefresh<'_, S>,
    ) {
        let path = self.path.as_mut().expect("active PUT path");
        path.refreshed |= !permit.observed_initial() && permit.changes_epoch();
        path.observed_initial |= permit.observed_initial();
        if permit.trace_initial_refresh().is_some() {
            path.first_read_context.get_or_insert_with(|| {
                crate::imap_owner_read::m3_read_trace::context_hex(permit.trace_previous_context())
            });
        }
    }

    pub(super) fn discard_initial_proof<S: hydracache_cluster_raft::RaftLogStore>(
        &mut self,
        refusal: RaftFenceRefusal,
        permit: &hydracache_cluster_raft::RaftReadIndexRefresh<'_, S>,
    ) {
        let path = self.path.as_mut().expect("active PUT path");
        let refresh = permit.observed_initial().then(|| {
            let mut witness = serde_json::json!(permit
                .trace_initial_refresh()
                .expect("observed fence permit"));
            witness["remaining_us"] =
                serde_json::json!(path.events.last().expect("fence refusal").remaining_us);
            witness
        });
        path.initial_fences.push(InitialFence {
            context: path.proof_context.take().expect("refused PUT proof"),
            refusal,
            readiness_probes: std::mem::take(&mut path.readiness_probes),
            refresh,
        });
        self.fence_checks = None;
        path.start_term = None;
        path.start_epoch = None;
    }

    pub(super) fn initial_authority_waits(
        &mut self,
        waits: Vec<crate::imap_owner_read::InitialAuthorityPause>,
    ) {
        let path = self.path.as_mut().expect("active PUT path");
        path.observed_initial = true;
        path.initial_authority_waits.extend(waits);
    }

    pub(super) fn observed_initial_context(&mut self, context: [u8; 16]) {
        let path = self.path.as_mut().expect("active PUT path");
        path.observed_initial = true;
        path.first_read_context
            .get_or_insert_with(|| crate::imap_owner_read::m3_read_trace::context_hex(context));
    }

    pub(super) fn direct_route(&mut self, epoch: u64) {
        self.path
            .as_mut()
            .expect("active PUT path")
            .direct_route_epoch = Some(epoch);
    }

    pub(super) fn read_index_completed(&mut self, authority: (u64, u64), context: [u8; 16]) {
        let path = self.path.as_mut().expect("active PUT path");
        path.start_term = Some(authority.0);
        path.start_epoch = Some(authority.1);
        path.proof_context = Some(crate::imap_owner_read::m3_read_trace::context_hex(context));
        self.record("read_index", "completed", Some(authority));
    }

    pub(super) fn track_fence(&mut self, checks: RaftFenceTrace) {
        self.fence_checks = Some(checks);
    }

    pub(super) fn replica_apply(
        &mut self,
        slot: usize,
        target: &PartitionMember,
        prefix: PartitionValuePrefix,
        version: u16,
    ) -> (&mut Vec<Ack>, &mut Option<Ack>) {
        let path = self.path.as_mut().expect("active PUT path");
        path.replica_applies.push(ReplicaApplyAttempt {
            attempt: path.continuations.len() as u64,
            slot,
            expected: Ack {
                version,
                replica: target.into(),
                prefix: prefix.into(),
            },
            response: None,
            error: None,
            recovery: None,
        });
        (
            &mut self.acks,
            &mut path
                .replica_applies
                .last_mut()
                .expect("apply attempt")
                .response,
        )
    }

    pub(super) fn replication(
        &mut self,
        mutation: &Mutation,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        configuration_index: u64,
    ) {
        self.path.as_mut().expect("active PUT path").replication = Some(ReplicationCut {
            prefix: prefix.into(),
            prior: prior.map(Into::into),
            roles: roles(&mutation.owner, &mutation.backups),
            configuration_index,
        });
    }

    pub(super) fn replica_apply_result(&mut self, ack: &ExactAck) {
        let path = self.path.as_mut().expect("active PUT path");
        path.replica_applies
            .last_mut()
            .expect("apply attempt")
            .error = match ack {
            ExactAck::Confirmed => None,
            ExactAck::Failed => Some(ApplyError::Call),
            ExactAck::Decode => Some(ApplyError::Decode),
            ExactAck::Mismatch => Some(ApplyError::Mismatch),
        };
    }

    pub(super) fn start_recovery(&mut self, configuration_index: u64, context: [u8; 16]) {
        let path = self.path.as_mut().expect("active PUT path");
        path.replica_applies
            .last_mut()
            .expect("failed apply")
            .recovery = Some(ApplyRecovery {
            configuration_index,
            context: crate::imap_owner_read::m3_read_trace::context_hex(context),
            basis: None,
            basis_remaining_ns: None,
            probes: Vec::new(),
            image_checked_remaining_ns: None,
        });
    }

    fn recovery(&mut self) -> &mut ApplyRecovery {
        self.path
            .as_mut()
            .expect("active PUT path")
            .replica_applies
            .last_mut()
            .expect("failed apply")
            .recovery
            .as_mut()
            .expect("replica recovery")
    }

    pub(super) fn recovery_image_exact(&mut self) {
        self.recovery().image_checked_remaining_ns = Some(self.remaining_ns(Instant::now()));
    }

    pub(super) fn recovery_probe(&mut self, expected: &ReplicaPrefix) -> &mut ProbeSlot {
        let slot = self
            .path
            .as_ref()
            .expect("active PUT path")
            .replica_applies
            .last()
            .expect("failed apply")
            .slot;
        let probe = self.prefix_probe(slot, expected);
        let probes = &mut self.recovery().probes;
        probes.push(probe);
        probes.last_mut().expect("new recovery probe")
    }

    pub(super) fn readiness_probe(
        &mut self,
        slot: usize,
        expected: &ReplicaPrefix,
    ) -> &mut ProbeSlot {
        let probe = self.prefix_probe(slot, expected);
        let probes = &mut self
            .path
            .as_mut()
            .expect("active PUT path")
            .readiness_probes;
        probes.push(probe);
        probes.last_mut().expect("new readiness probe")
    }

    pub(super) fn coverage_probe(
        &mut self,
        slot: usize,
        expected: &ReplicaPrefix,
    ) -> &mut ProbeSlot {
        let probe = self.prefix_probe(slot, expected);
        let probes = &mut self.continuation().1.probes;
        probes.push(probe);
        probes.last_mut().expect("new continuation probe")
    }

    fn remaining_ns(&self, at: Instant) -> u64 {
        remaining_ns(self.deadline, at)
    }

    fn prefix_probe(&self, slot: usize, expected: &ReplicaPrefix) -> ProbeSlot {
        ProbeSlot {
            slot,
            request: Some(ProbeRequest {
                target: (&expected.target).into(),
                epoch: expected.epoch.value(),
                partition: expected.partition.value(),
                required: expected.required.map(Into::into),
                wave: expected.wave.map(ClusterEpoch::value),
                started_remaining_ns: self.remaining_ns(Instant::now()),
                finished_remaining_ns: None,
            }),
            response: None,
        }
    }

    pub(super) fn track_watch(&mut self, watch: RaftPutObservation) {
        let path = self.path.as_mut().expect("active PUT path");
        if path.first_read_context.is_some() && path.initial_registration.is_none() {
            if let Some(original) = &self.watch {
                let mut registration = serde_json::json!(original.trace_registration());
                let observation = serde_json::json!(original.snapshot());
                for field in ["initial_transitions", "authority_changes"] {
                    if let Some(history) = observation.get(field) {
                        registration[field] = history.clone();
                    }
                }
                path.initial_registration = Some(registration);
            }
        }
        self.watch = Some(watch);
    }

    pub(super) fn refuse_candidate(&mut self, reason: &'static str) {
        self.path
            .as_mut()
            .expect("active PUT path")
            .continuity
            .candidate_refusal
            .get_or_insert(reason);
    }

    pub(super) fn installed(
        &mut self,
        kind: &'static str,
        mutation: &Mutation,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
    ) {
        let path = self.path.as_mut().expect("active PUT path");
        let installations = &mut path.continuity.installations;
        installations.push(Installation {
            number: installations.len() + 1,
            kind,
            attempt: path
                .continuations
                .last()
                .map_or(0, |attempt| attempt.attempt),
            prior: prior.map(Into::into),
            image: InstalledImage::new(mutation, prefix),
            flush: "not_started",
        });
    }

    pub(super) fn installation_flush(&mut self, result: &'static str) {
        if let Some(installation) = self
            .path
            .as_mut()
            .expect("active PUT path")
            .continuity
            .installations
            .last_mut()
        {
            installation.flush = result;
        }
    }

    pub(super) fn start_predecessor(
        &mut self,
        mutation: &Mutation,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
    ) -> &mut PredecessorCompletion {
        let path = self.path.as_mut().expect("active PUT path");
        path.continuity.predecessor.insert(PredecessorCompletion {
            prefix: prefix.into(),
            prior: prior.map(Into::into),
            proof_context: path.proof_context.clone(),
            attempt: 0,
            roles: roles(&mutation.owner, &mutation.backups),
            acks: Vec::new(),
            proposal: "not_entered",
            outcome: "unknown",
        })
    }

    pub(super) fn track_image(&mut self, mutation: &Mutation, prefix: PartitionValuePrefix) {
        let continuity = &mut self.path.as_mut().expect("active PUT path").continuity;
        if continuity
            .mutation
            .as_ref()
            .is_some_and(|image| image.prefix == prefix.into())
        {
            return;
        }
        let installed = continuity
            .installations
            .iter()
            .rev()
            .find(|row| row.image.prefix == prefix.into());
        continuity.mutation = Some(installed.map_or_else(
            || InstalledImage::new(mutation, prefix),
            |row| row.image.clone(),
        ));
    }

    pub(super) fn proposed_image(&mut self, mutation: &Mutation, prefix: PartitionValuePrefix) {
        self.reply_term_changed = false;
        self.track_image(mutation, prefix);
        let continuity = &mut self.path.as_mut().expect("active PUT path").continuity;
        continuity
            .proposed_images
            .extend(continuity.mutation.clone());
    }

    pub(super) fn predecessor_read(
        &mut self,
        prefix: PartitionValuePrefix,
    ) -> (&str, &mut PredecessorRead) {
        let path = self.path.as_mut().expect("active PUT path");
        let read = path.predecessor_read.insert(PredecessorRead {
            prefix: prefix.into(),
            context: None,
            proof_index: None,
            deadline_expired: false,
        });
        (
            path.proof_context.as_deref().expect("initial PUT barrier"),
            read,
        )
    }

    pub(super) fn start_continuation(
        &mut self,
        mutation: &Mutation,
        installed: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        configuration_before: u64,
        permit: &hydracache_cluster_raft::RaftPutContinuation,
        (polls, waited_ns): (u64, u64),
    ) {
        let remaining_ns = self.remaining_ns(Instant::now());
        let path = self.path.as_mut().expect("active PUT path");
        let (invalidated, last_transition_index) = permit.trace_transition();
        let authority =
            permit
                .trace_installed_authority()
                .map(|(watch, term, leader, commit_term)| {
                    let previous_context = path
                        .continuations
                        .iter()
                        .rev()
                        .find_map(|attempt| attempt.context.clone())
                        .or_else(|| {
                            path.predecessor_read
                                .as_ref()
                                .and_then(|read| read.context.clone())
                        })
                        .or_else(|| path.proof_context.clone())
                        .expect("installed PUT proof context");
                    super::confirmation_trace::InstalledAuthority {
                        watch,
                        generation: permit.authority_generation(),
                        term,
                        leader,
                        commit_term,
                        previous_context,
                        polls,
                        waited_ns,
                        remaining_ns,
                    }
                });
        path.continuations.push(ContinuationAttempt {
            attempt: path.continuations.len() as u64 + 1,
            image: self.image,
            installed: installed.into(),
            prior: prior.map(Into::into),
            configuration_before,
            epoch: permit.epoch().value(),
            configuration_index: permit.configuration_index(),
            candidate_index: permit.index(),
            invalidated,
            last_transition_index,
            roles: roles(&mutation.owner, &mutation.backups),
            previous_acks: std::mem::take(&mut self.acks),
            probes: Vec::new(),
            context: None,
            proof_index: None,
            local_image_exact: false,
            prepared: None,
            durable: false,
            authority,
        });
    }

    pub(super) fn continuation(&mut self) -> (&str, &mut ContinuationAttempt) {
        let path = self.path.as_mut().expect("active PUT path");
        (
            path.proof_context.as_deref().expect("initial PUT barrier"),
            path.continuations.last_mut().expect("continuation attempt"),
        )
    }

    pub(super) fn continuation_durable(&mut self) {
        self.image += 1;
        self.continuation().1.durable = true;
    }

    pub(super) fn confirmation(
        &mut self,
        candidate: &RaftPutCandidate,
        mutation: &Mutation,
        prefix: PartitionValuePrefix,
        prior: Option<PartitionValuePrefix>,
        route_epoch: u64,
        (authority_polls, authority_wait_ns): (u64, u64),
    ) -> (&str, &mut ConfirmationAttempt) {
        let path = self.path.as_mut().expect("active PUT path");
        let attempts = &mut path.confirmations;
        attempts.push(ConfirmationAttempt {
            attempt: attempts.len() as u64 + 1,
            partition: prefix.partition.value(),
            route_epoch,
            install_epoch: prefix.epoch.value(),
            epoch: candidate.epoch().value(),
            prefix: prefix.into(),
            prior: prior.map(Into::into),
            effect_index: candidate.effect_index(),
            candidate_index: candidate.index(),
            configuration_index: Some(candidate.configuration_index()),
            authority: candidate
                .trace_authority()
                .map(|(watch, generation, term, leader)| {
                    super::confirmation_trace::ConfirmationAuthority {
                        watch,
                        generation,
                        term,
                        leader,
                        commit_term: Some(term),
                        authority_polls,
                        authority_wait_ns,
                        started_remaining_ns: remaining_ns(self.deadline, Instant::now()),
                        read_remaining_ns: None,
                    }
                }),
            transitions: candidate.transitions(),
            last_transition_index: candidate.last_transition_index(),
            original_roles: roles(&mutation.owner, &mutation.backups),
            acks: self.acks.clone(),
            probes: (0..mutation.backups.len())
                .map(|slot| ProbeSlot {
                    slot,
                    response: None,
                    request: None,
                })
                .collect(),
            read_index_entered: false,
            context: None,
            proof_index: None,
            local_image: None,
            retry_reason: None,
            decision: None,
            outcome: Outcome::Cancelled,
        });
        (
            path.proof_context.as_deref().expect("initial PUT barrier"),
            attempts.last_mut().expect("new confirmation attempt"),
        )
    }

    pub(super) fn expire_confirmation(&mut self) {
        if let Some(attempt) = self
            .path
            .as_mut()
            .and_then(|path| path.confirmations.last_mut())
        {
            if attempt.outcome == Outcome::Cancelled {
                attempt.outcome = Outcome::Expired;
            }
        }
    }

    pub(super) fn confirmation_succeeded(&mut self) {
        let path = self.path.as_mut().expect("active PUT path");
        let attempt = path
            .confirmations
            .last()
            .expect("recorded confirmation attempt");
        let decision = attempt.decision.as_ref().expect("recorded strict decision");
        path.decision_remaining_ns = Some(decision.remaining_ns);
        path.events.push(Event {
            stage: "certificate",
            outcome: if attempt
                .authority
                .as_ref()
                .is_some_and(|authority| authority.generation != 0)
            {
                "confirmed_after_authority_change"
            } else if attempt.epoch == attempt.install_epoch {
                "confirmed_after_configuration_change"
            } else {
                "confirmed_after_epoch_change"
            },
            remaining_us: decision.remaining_ns / 1000,
            term: Some(decision.term),
            epoch: Some(decision.epoch),
        });
    }

    pub(super) fn exact_certificate(
        &mut self,
        cut: &hydracache_cluster_raft::RaftPutReplyCut,
        prefix: hydracache::PartitionValuePrefix,
        has_watch: bool,
        ordinary_decision: Option<Instant>,
    ) {
        let stamp = (cut.term, cut.epoch.value());
        let watch = self.watch.as_ref().map(RaftPutObservation::snapshot);
        let path = self.path.as_mut().expect("active PUT path");
        path.certificate_cut = Some(super::confirmation_trace::CertificateCut {
            term: cut.term,
            leader: cut.leader,
            epoch: stamp.1,
            configuration_index: cut.configuration_index,
            applied: cut.applied,
            commit: cut.commit,
            generation: has_watch.then(|| {
                watch
                    .as_ref()
                    .map_or(0, RaftPutDiagnostic::authority_generation)
            }),
            prefix: prefix.into(),
        });
        let Some(now) = ordinary_decision else {
            return;
        };
        path.decision_remaining_ns = Some(remaining_ns(self.deadline, now));
        path.events.push(Event {
            stage: "certificate",
            outcome: "observed",
            remaining_us: path.decision_remaining_ns.unwrap() / 1000,
            term: Some(stamp.0),
            epoch: Some(stamp.1),
        });
        // Raft cannot revoke the registration between this snapshot and the decision.
        path.continuity.watch = watch;
    }

    pub(super) fn observe_reply_term(&mut self, authority: (u64, u64)) {
        let proof_term = self.path.as_ref().and_then(|path| {
            path.continuations
                .last()
                .and_then(|attempt| attempt.prepared.as_ref())
                .map(|cut| cut.term)
                .or(path.start_term)
        });
        if !self.reply_term_changed && proof_term != Some(authority.0) {
            self.reply_term_changed = true;
            self.record("certificate", "term_changed", Some(authority));
        }
    }

    pub(super) fn record(
        &mut self,
        stage: &'static str,
        outcome: &'static str,
        authority: Option<(u64, u64)>,
    ) {
        let now = Instant::now();
        let remaining_us = self
            .deadline
            .saturating_duration_since(now)
            .as_micros()
            .min(u64::MAX as u128) as u64;
        let (term, epoch) =
            authority.map_or((None, None), |(term, epoch)| (Some(term), Some(epoch)));
        let path = self.path.as_mut().expect("active PUT path");
        if (stage, outcome) == ("read_index", "deadline_expired")
            && !path.initial_authority_waits.is_empty()
        {
            path.initial_wait_deadline_overrun_ns = Some(remaining_ns(now, self.deadline));
        }
        path.events.push(Event {
            stage,
            outcome,
            remaining_us,
            term,
            epoch,
        });
    }

    pub(super) fn finish<T>(&mut self, result: &Result<T, ClientErrorEnvelope>) {
        let outcome = match result {
            Ok(_) => "success",
            Err(error) if error.message == AMBIGUOUS_DETAIL => "ambiguous",
            Err(error) if error.retryable => "before_apply",
            Err(_) => "refused",
        };
        self.complete(outcome);
    }

    fn complete(&mut self, outcome: &'static str) {
        let mut path = self.path.take().expect("active PUT path");
        let decision_remaining_ns = *path
            .decision_remaining_ns
            .get_or_insert_with(|| self.remaining_ns(Instant::now()));
        path.events.push(Event {
            stage: "decision",
            outcome,
            remaining_us: decision_remaining_ns / 1000,
            term: None,
            epoch: None,
        });
        path.fence_refusal = self.fence_checks.as_ref().and_then(RaftFenceTrace::refusal);
        path.replica_acks = std::mem::take(&mut self.acks);
        if let Some(watch) = path
            .continuity
            .watch
            .take()
            .or_else(|| self.watch.as_ref().map(RaftPutObservation::snapshot))
        {
            if path
                .replica_applies
                .iter()
                .any(|apply| apply.recovery.is_some())
            {
                path.watch_revoked_remaining_ns =
                    watch.revoked_at().map(|at| self.remaining_ns(at));
            }
            path.continuity.candidate_refusal = path
                .continuity
                .candidate_refusal
                .or(watch.candidate_refusal());
            path.continuity.watch = Some(watch);
        }
        if let Some(invocation) = &self.invocation {
            if let Ok(line) = serde_json::to_string(&path) {
                // The fixture treats a missing line as a diagnostic failure.
                let _ = writeln!(
                    std::io::stderr().lock(),
                    "HYDRACACHE_M3_PUT_PATH {invocation} {line}"
                );
            }
        }
        #[cfg(test)]
        if let Some(capture) = &self.capture {
            let _ = capture.send(path);
        }
    }
}

impl Drop for Trace {
    fn drop(&mut self) {
        if self.path.is_some() {
            self.complete("cancelled");
        }
    }
}

impl From<&PartitionMember> for Role {
    fn from(identity: &PartitionMember) -> Self {
        Self {
            node: crate::grid_host::raft_node_id(&identity.node),
            generation: identity.generation.value(),
        }
    }
}

pub(super) fn roles(owner: &PartitionMember, backups: &[PartitionMember]) -> Roles {
    Roles {
        owner: owner.into(),
        backups: backups.iter().map(Into::into).collect(),
    }
}

#[cfg(test)]
tokio::task_local! {
    pub(super) static DELAY_COMPLETION: bool;
    pub(super) static AFTER_STRICT_DECISION: (
        tokio::sync::mpsc::UnboundedSender<RaftPutObservation>,
        std::sync::Arc<tokio::sync::Notify>,
    );
}
