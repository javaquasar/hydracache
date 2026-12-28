//! Owner-side path for the clean M3 fixture's anonymous PUTs.

use std::io::Write;

use hydracache_client_protocol::ClientErrorEnvelope;
use hydracache_cluster_raft::{
    RaftFenceRefusal, RaftFenceTrace, RaftPartitionSnapshot, RaftPutCandidate,
};
use serde::Serialize;
use tokio::time::Instant;

use super::confirmation_trace::{Ack, ConfirmationAttempt, Outcome, ProbeSlot, Role, Roles};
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
    pub(super) proof_context: Option<String>,
    pub(super) fence_refusal: Option<RaftFenceRefusal>,
    pub(super) confirmations: Vec<ConfirmationAttempt>,
}

pub(super) struct Trace {
    invocation: Option<(u64, u64)>,
    deadline: Instant,
    path: Option<Path>,
    reply_term_changed: bool,
    fence_checks: Option<RaftFenceTrace>,
    acks: Vec<Ack>,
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
            #[cfg(test)]
            capture,
        })
    }

    pub(super) fn read_index_refreshed(&mut self) {
        self.path.as_mut().expect("active PUT path").refreshed = true;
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

    pub(super) fn acks(&mut self) -> &mut Vec<Ack> {
        &mut self.acks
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
            "confirmed_after_epoch_change",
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
