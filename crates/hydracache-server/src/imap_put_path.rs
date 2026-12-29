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
    Ack, ConfirmationAttempt, ContinuationAttempt, Outcome, PredecessorRead, ProbeSlot,
    ReplicaApplyAttempt, Role, Roles,
};
use super::{Mutation, PartitionMember, PartitionValuePrefix, AMBIGUOUS_DETAIL};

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
    pub(super) fence_refusal: Option<RaftFenceRefusal>,
    pub(super) confirmations: Vec<ConfirmationAttempt>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub(super) continuations: Vec<ContinuationAttempt>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) predecessor_read: Option<PredecessorRead>,
    pub(super) replica_acks: Vec<Ack>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub(super) replica_applies: Vec<ReplicaApplyAttempt>,
    pub(super) continuity: Continuity,
    pub(super) decision_remaining_ns: u64,
}

#[derive(Debug, Default, Serialize)]
pub(super) struct Continuity {
    candidate_refusal: Option<&'static str>,
    #[serde(flatten)]
    watch: Option<RaftPutDiagnostic>,
    mutation: Option<InstalledImage>,
}

#[derive(Debug, Serialize)]
struct InstalledImage {
    prefix: super::confirmation_trace::Prefix,
    key_sha256: [u8; 32],
    value_sha256: Option<[u8; 32]>,
}

pub(super) struct Trace {
    invocation: Option<(u64, u64)>,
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
    pub(super) fn start(deadline: Instant) -> Option<Self> {
        let invocation = crate::hc2::m3_writer_invocation();
        #[cfg(test)]
        let capture = CAPTURE.try_with(Clone::clone).ok();
        #[cfg(test)]
        let enabled = invocation.is_some() || capture.is_some();
        #[cfg(not(test))]
        let enabled = invocation.is_some();
        enabled.then(|| Self {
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
        })
    }

    pub(super) fn read_index_refreshed(&mut self) {
        self.path.as_mut().expect("active PUT path").refreshed = true;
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

    pub(super) fn track_watch(&mut self, watch: RaftPutObservation) {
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

    pub(super) fn track_image(&mut self, mutation: &Mutation, prefix: PartitionValuePrefix) {
        use crate::imap_value_repair::bytes_digest;
        use hydracache::ReplicatedSlot;

        self.path
            .as_mut()
            .expect("active PUT path")
            .continuity
            .mutation = Some(InstalledImage {
            prefix: prefix.into(),
            key_sha256: bytes_digest(mutation.key.as_bytes()),
            value_sha256: match &mutation.record.state {
                ReplicatedSlot::Value { value, .. } => Some(bytes_digest(value)),
                ReplicatedSlot::Tombstone { .. } => None,
            },
        });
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
    ) {
        let path = self.path.as_mut().expect("active PUT path");
        let (invalidated, last_transition_index) = permit.trace_transition();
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
            transitions: candidate.transitions(),
            last_transition_index: candidate.last_transition_index(),
            original_roles: roles(&mutation.owner, &mutation.backups),
            acks: self.acks.clone(),
            probes: (0..mutation.backups.len())
                .map(|slot| ProbeSlot {
                    slot,
                    response: None,
                })
                .collect(),
            read_index_entered: false,
            context: None,
            proof_index: None,
            local_image: None,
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
        let attempt = self
            .path
            .as_ref()
            .and_then(|path| path.confirmations.last())
            .expect("recorded confirmation attempt");
        let decision = attempt.decision.as_ref().expect("recorded strict decision");
        self.record(
            "certificate",
            if attempt.epoch == attempt.install_epoch {
                "confirmed_after_configuration_change"
            } else {
                "confirmed_after_epoch_change"
            },
            Some((decision.term, decision.epoch)),
        );
    }

    pub(super) fn observe_reply_term(&mut self, authority: (u64, u64)) {
        if !self.reply_term_changed
            && self.path.as_ref().and_then(|path| path.start_term) != Some(authority.0)
        {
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
        let remaining_us = self
            .deadline
            .saturating_duration_since(Instant::now())
            .as_micros()
            .min(u64::MAX as u128) as u64;
        let (term, epoch) =
            authority.map_or((None, None), |(term, epoch)| (Some(term), Some(epoch)));
        self.path
            .as_mut()
            .expect("active PUT path")
            .events
            .push(Event {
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
        self.record("decision", outcome, None);
        let mut path = self.path.take().expect("active PUT path");
        path.fence_refusal = self.fence_checks.as_ref().and_then(RaftFenceTrace::refusal);
        path.replica_acks = std::mem::take(&mut self.acks);
        path.decision_remaining_ns = self
            .deadline
            .saturating_duration_since(Instant::now())
            .as_nanos()
            .min(u64::MAX as u128) as u64;
        if let Some(watch) = &self.watch {
            let watch = watch.snapshot();
            path.continuity.candidate_refusal = path
                .continuity
                .candidate_refusal
                .or(watch.candidate_refusal());
            path.continuity.watch = Some(watch);
        }
        if let Some((generation, correlation)) = self.invocation {
            if let Ok(line) = serde_json::to_string(&path) {
                // The fixture treats a missing line as a diagnostic failure.
                let _ = writeln!(
                    std::io::stderr().lock(),
                    "HYDRACACHE_M3_PUT_PATH {generation} {correlation} {line}"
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
