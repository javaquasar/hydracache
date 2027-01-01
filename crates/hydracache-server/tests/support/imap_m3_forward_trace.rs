//! Join an SDK invocation to its owner exchanges without comparing process clocks.

use super::*;

const HOP_PREFIX: &str = "HYDRACACHE_M3_OWNER_CALL ";
const OWNER_CALL: &str = "owner_call ";

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum ReplyKindAtHop {
    Stored,
    Refused,
    NotStarted,
    Unexpected,
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum SendStoppedReason {
    DrainingBeforeSend,
    DeadlineBeforeSend,
    TransportUnknown,
}

#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum SendRefusedReason {
    Expired,
    NoTransport,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq, PartialOrd, Ord)]
#[serde(rename_all = "snake_case")]
pub(super) enum RouteRefusal {
    Unauthorized,
    InvalidProtocol,
    PartitionUnroutable,
    SnapshotMissing,
    NoTransport,
    OwnerCallVersion,
    OuterEpochMismatch,
    SourcePeerMismatch,
    SourceIsTarget,
    TargetMismatch,
    PartitionMismatch,
    SourceMissing,
    SourceGenerationMismatch,
    PlacementMissing,
    CallEpochBehind,
    CallEpochAhead,
    RefreshUnavailable,
    PlacementOwnerMismatch,
    OwnerAppliedBehind,
    OwnerEpochWaitExhausted,
    OwnerIncompatibleRoster,
    OwnerWatchUnavailable,
    Expired,
    OwnerDraining,
    OwnerSaturated,
    WriteInputTooLarge,
    WriteInputInvalid,
}

impl RouteRefusal {
    pub(super) fn reply(self) -> (StableErrorCode, &'static str) {
        match self {
            Self::Unauthorized => (StableErrorCode::StableErrorUnauthorized, "Unauthorized"),
            Self::InvalidProtocol | Self::PartitionUnroutable => {
                (StableErrorCode::StableErrorInvalidRequest, "InvalidRequest")
            }
            Self::Expired => (
                StableErrorCode::StableErrorDeadlineExceeded,
                "DeadlineExceeded",
            ),
            Self::OwnerSaturated | Self::WriteInputTooLarge => {
                (StableErrorCode::StableErrorQuotaExceeded, "QuotaExceeded")
            }
            _ => (StableErrorCode::StableErrorUnavailable, "Unavailable"),
        }
    }

    fn is_admission(self) -> bool {
        matches!(
            self,
            Self::OwnerDraining
                | Self::OwnerSaturated
                | Self::WriteInputTooLarge
                | Self::WriteInputInvalid
        )
    }

    fn valid_epochs(self, call: u64, outer: u64, local: Option<u64>) -> bool {
        match self {
            Self::Unauthorized
            | Self::InvalidProtocol
            | Self::PartitionUnroutable
            | Self::SnapshotMissing => local.is_none(),
            Self::OwnerCallVersion => local.is_some(),
            Self::OuterEpochMismatch => outer != call && local.is_some(),
            Self::CallEpochBehind => outer == call && local.is_some_and(|epoch| call < epoch),
            Self::CallEpochAhead => outer == call && local.is_some_and(|epoch| call > epoch),
            Self::PlacementOwnerMismatch
            | Self::OwnerAppliedBehind
            | Self::OwnerIncompatibleRoster
            | Self::OwnerWatchUnavailable => outer == call && local == Some(call),
            Self::OwnerEpochWaitExhausted | Self::Expired => {
                outer == call && local.is_some_and(|epoch| epoch <= call)
            }
            Self::RefreshUnavailable | Self::NoTransport => false,
            _ => outer == call && local.is_some(),
        }
    }
}

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct Role {
    node: u64,
    generation: u64,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Intent {
    send_no: u8,
    intent_sha256: [u8; 32],
    scope: [u8; 32],
    expires_at_ms: u64,
    source: Role,
    #[serde(deserialize_with = "required_nullable")]
    source_admission_epoch: Option<u64>,
    target: Role,
    #[serde(deserialize_with = "required_nullable")]
    parent_fingerprint: Option<String>,
}

#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct AcceptedRefusal {
    epoch: u64,
    remaining_ns: u64,
}

#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum RefreshStop {
    Unavailable,
    Expired,
    Unauthorized,
    OwnerDraining,
    OwnerSaturated,
}

impl RefreshStop {
    fn refusal(self) -> RouteRefusal {
        match self {
            Self::Unavailable => RouteRefusal::RefreshUnavailable,
            Self::Expired => RouteRefusal::Expired,
            Self::Unauthorized => RouteRefusal::Unauthorized,
            Self::OwnerDraining => RouteRefusal::OwnerDraining,
            Self::OwnerSaturated => RouteRefusal::OwnerSaturated,
        }
    }
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "stage", rename_all = "snake_case", deny_unknown_fields)]
enum HopEvent {
    Sent {
        generation: u64,
        correlation: u64,
        partition: u32,
        epoch: u64,
        value_sha256: [u8; 32],
        #[serde(default, skip_serializing_if = "Option::is_none")]
        intent: Option<Intent>,
    },
    SendRefused {
        generation: u64,
        correlation: u64,
        partition: u32,
        epoch: u64,
        value_sha256: [u8; 32],
        source: Role,
        target: Role,
        reason: SendRefusedReason,
    },
    SendStopped {
        generation: u64,
        correlation: u64,
        send_no: u8,
        reason: SendStoppedReason,
        dropped: bool,
    },
    Received {
        partition: u32,
        epoch: u64,
        value_sha256: [u8; 32],
    },
    OwnerWaitCancelled {
        call_epoch: u64,
        observed_epoch: u64,
        applied: u64,
        commit: u64,
    },
    PutEntered {
        call_epoch: u64,
        local_epoch: u64,
        #[serde(skip_serializing_if = "Option::is_none")]
        wait_count: Option<u8>,
    },
    AdmissionRefused {
        reason: RouteRefusal,
        call_epoch: u64,
    },
    RouteRefused {
        reason: RouteRefusal,
        call_epoch: u64,
        outer_epoch: u64,
        #[serde(deserialize_with = "required_nullable")]
        local_epoch: Option<u64>,
    },
    NotStarted {
        call_epoch: u64,
        outer_epoch: u64,
        observed_epoch: u64,
        applied: u64,
        commit: u64,
        remaining_ns: u64,
        source_admission_epoch: u64,
        wait_count: u8,
    },
    OwnerReply {
        kind: ReplyKindAtHop,
    },
    IngressReply {
        generation: u64,
        correlation: u64,
        kind: ReplyKindAtHop,
        #[serde(skip_serializing_if = "Option::is_none")]
        reply_expired: Option<bool>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        refusal: Option<AcceptedRefusal>,
    },
    RouteRefreshed {
        epoch: u64,
        target: Role,
        backups: Vec<Role>,
        expires_at_ms: u64,
        pauses: u8,
        elapsed_ns: u64,
        remaining_ns: u64,
        local: bool,
    },
    RefreshStopped {
        reason: RefreshStop,
    },
    RefreshCancelled,
    RefreshDispatchRefused {
        reason: RefreshStop,
    },
    LocalPutEntered {
        epoch: u64,
        #[serde(deserialize_with = "required_nullable")]
        reason: Option<RefreshStop>,
    },
    LocalAdmissionRefused {
        epoch: u64,
        reason: RefreshStop,
    },
}

pub(super) enum ForwardDisposition {
    Put {
        reply_expired: bool,
        waited: bool,
    },
    Refused(RouteRefusal),
    RefreshRefused(RouteRefusal),
    SendRefused(RouteRefusal),
    Local,
    Unknown {
        dropped: bool,
        owner: Option<UnknownOwner>,
    },
}

pub(super) struct UnknownOwner {
    pub(super) waited: bool,
    reply: Option<ReplyKindAtHop>,
}

impl UnknownOwner {
    pub(super) fn check_decision(&self, decision: &str) -> Result<(), &'static str> {
        match (decision, self.reply) {
            ("success", Some(ReplyKindAtHop::Stored))
            | ("before_apply" | "refused" | "ambiguous", Some(ReplyKindAtHop::Refused))
            | ("cancelled", None) => Ok(()),
            (_, None) => Err("missing_forward_owner_reply"),
            _ => Err("forward_reply_mismatch"),
        }
    }
}

#[derive(Serialize)]
pub(super) struct ForwardHop {
    fingerprint: String,
    events: Vec<ServerRow<HopEvent>>,
}

impl ForwardHop {
    pub(super) fn response_unknown(&self) -> bool {
        self.events.iter().any(|row| {
            matches!(
                row.record,
                HopEvent::SendStopped {
                    reason: SendStoppedReason::TransportUnknown,
                    ..
                } | HopEvent::IngressReply {
                    reply_expired: Some(true),
                    ..
                }
            )
        })
    }
}

#[derive(Default)]
pub(super) struct Counts {
    pub(super) owner_calls: usize,
    pub(super) not_started: usize,
    pub(super) refreshed: usize,
    pub(super) stopped: usize,
    pub(super) resends: usize,
    pub(super) local: usize,
}

#[derive(Default)]
struct PendingHop {
    invocation: InvocationRows,
    events: Vec<ServerRow<HopEvent>>,
}

struct SendEvent<'a> {
    row: &'a ServerRow<HopEvent>,
    invocation: Invocation,
    epoch: u64,
    intent: Option<&'a Intent>,
}

#[derive(Default)]
pub(super) struct ForwardTraces(BTreeMap<String, PendingHop>);

impl ForwardTraces {
    pub(super) fn parse(
        &mut self,
        member_slot: u8,
        line: usize,
        text: &str,
        history_v1: bool,
    ) -> Result<bool, &'static str> {
        let Some((prefix, record)) =
            [HOP_PREFIX, PREFIX, PUT_PATH_PREFIX]
                .into_iter()
                .find_map(|prefix| {
                    let record = text.strip_prefix(prefix)?;
                    let record = if prefix == HOP_PREFIX {
                        record
                    } else {
                        record.strip_prefix(OWNER_CALL)?
                    };
                    Some((prefix, record))
                })
        else {
            return Ok(false);
        };
        let (fingerprint, payload) = record.split_once(' ').ok_or("malformed_forward_row")?;
        if fingerprint.len() != 64
            || !fingerprint
                .bytes()
                .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
        {
            return Err("invalid_forward_fingerprint");
        }
        let pending = self.0.entry(fingerprint.to_owned()).or_default();
        let invalid = "malformed_forward_row";
        match prefix {
            HOP_PREFIX => {
                let record = serde_json::from_str(payload).map_err(|_| invalid)?;
                if !history_v1
                    && matches!(
                        record,
                        HopEvent::SendRefused { .. }
                            | HopEvent::SendStopped { .. }
                            | HopEvent::OwnerWaitCancelled { .. }
                            | HopEvent::RefreshCancelled
                            | HopEvent::RefreshDispatchRefused { .. }
                    )
                {
                    return Err(invalid);
                }
                pending.events.push(ServerRow {
                    member_slot,
                    line,
                    record,
                });
            }
            PREFIX => add_read_row(
                &mut pending.invocation,
                OwnerRow {
                    member_slot,
                    line,
                    event: serde_json::from_str(payload).map_err(|_| invalid)?,
                },
            ),
            PUT_PATH_PREFIX => pending.invocation.put_path.push(ServerRow {
                member_slot,
                line,
                record: serde_json::from_str(payload).map_err(|_| invalid)?,
            }),
            _ => unreachable!("matched trace prefix"),
        }
        Ok(true)
    }

    pub(super) fn bind(self, records: &mut OwnerRecords, errors: &mut Vec<Value>) {
        for (fingerprint, pending) in self.0 {
            if let Err(error) = Self::bind_one(records, &fingerprint, pending) {
                errors.push(json!({"error":error, "fingerprint":fingerprint}));
            }
        }
    }

    pub(super) fn bind_c(
        self,
        records: &mut OwnerRecords,
        errors: &mut Vec<Value>,
        placements: &BTreeMap<Invocation, u8>,
    ) {
        let mut groups = BTreeMap::<Invocation, Vec<(u8, ForwardHop, InvocationRows)>>::new();
        for (fingerprint, pending) in self.0 {
            let hop = ForwardHop {
                fingerprint,
                events: pending.events,
            };
            if let Some((_, id)) = hop.before_send_refusal() {
                groups
                    .entry(id)
                    .or_default()
                    .push((1, hop, pending.invocation));
                continue;
            }
            match hop.sent() {
                Ok(SendEvent {
                    invocation,
                    intent: Some(intent),
                    ..
                }) => {
                    groups.entry(invocation).or_default().push((
                        intent.send_no,
                        hop,
                        pending.invocation,
                    ));
                }
                Ok(_) => errors.push(
                    json!({"error":"missing_forward_send_intent", "fingerprint":hop.fingerprint}),
                ),
                Err(error) => errors.push(json!({"error":error, "fingerprint":hop.fingerprint})),
            }
        }
        for (id, mut group) in groups {
            if let Err(error) =
                Self::bind_chain(records, id, &mut group, placements.get(&id).copied())
            {
                errors.push(json!({"error":error, "generation":id.0, "correlation":id.1}));
            }
        }
    }

    fn bind_chain(
        records: &mut OwnerRecords,
        id: Invocation,
        group: &mut Vec<(u8, ForwardHop, InvocationRows)>,
        expected_slot: Option<u8>,
    ) -> Result<(), &'static str> {
        if group.len() > 2 {
            return Err("too_many_forward_sends");
        }
        group.sort_by_key(|(send_no, _, _)| *send_no);
        if group
            .iter()
            .enumerate()
            .any(|(i, (send_no, _, _))| usize::from(*send_no) != i + 1)
        {
            return Err("invalid_forward_send_sequence");
        }
        let (_, last, mut remote) = group.pop().expect("group from sent event");
        let first = if let Some((_, first, early)) = group.pop() {
            if has_execution(&early) {
                return Err("execution_after_forward_route_refusal");
            }
            Some(first)
        } else {
            None
        };
        let rows = records.entry(id).or_default();
        let local = first.is_none()
            && last
                .events
                .iter()
                .any(|row| matches!(row.record, HopEvent::RouteRefreshed { local: true, .. }));
        if local {
            if has_execution(&remote) {
                return Err("multiple_forward_executions");
            }
        } else {
            if has_execution(rows) {
                return Err(if first.is_some() {
                    "multiple_forward_executions"
                } else {
                    "unexpected_forward_local_execution"
                });
            }
            if last.before_send_refusal().is_none() {
                let epoch = last.sent()?.epoch;
                for path in &mut remote.put_path {
                    path.record.forwarded_epoch = Some(epoch);
                }
            }
            remote.reply = std::mem::take(&mut rows.reply);
            *rows = remote;
        }
        rows.first_forward = first;
        rows.forwarded = Some(last);
        rows.forward_profile_c = true;
        rows.expected_refresh_slot = expected_slot;
        Ok(())
    }

    fn bind_one(
        records: &mut OwnerRecords,
        fingerprint: &str,
        mut pending: PendingHop,
    ) -> Result<(), &'static str> {
        if pending.events.iter().any(|row| {
            matches!(
                row.record,
                HopEvent::Sent {
                    intent: Some(_),
                    ..
                } | HopEvent::NotStarted { .. }
                    | HopEvent::IngressReply {
                        refusal: Some(_),
                        ..
                    }
                    | HopEvent::SendRefused { .. }
                    | HopEvent::SendStopped { .. }
                    | HopEvent::OwnerWaitCancelled { .. }
                    | HopEvent::RouteRefreshed { .. }
                    | HopEvent::RefreshStopped { .. }
                    | HopEvent::RefreshCancelled
                    | HopEvent::RefreshDispatchRefused { .. }
                    | HopEvent::LocalPutEntered { .. }
                    | HopEvent::LocalAdmissionRefused { .. }
            )
        }) {
            return Err("unexpected_forward_profile");
        }
        let mut sends = pending.events.iter().filter_map(|row| match row.record {
            HopEvent::Sent {
                generation,
                correlation,
                epoch,
                ..
            } => Some(((generation, correlation), epoch)),
            _ => None,
        });
        let (id, epoch) = sends.next().ok_or("unmatched_forward_fingerprint")?;
        if sends.next().is_some() {
            return Err("ambiguous_forward_fingerprint");
        }
        let rows = records.entry(id).or_default();
        if rows.forwarded.is_some()
            || !rows.put_path.is_empty()
            || !rows.owner.is_empty()
            || !rows.redelivery.is_empty()
        {
            return Err("ambiguous_forward_invocation");
        }
        for path in &mut pending.invocation.put_path {
            path.record.forwarded_epoch = Some(epoch);
        }
        pending.invocation.reply = std::mem::take(&mut rows.reply);
        pending.invocation.forwarded = Some(ForwardHop {
            fingerprint: fingerprint.to_owned(),
            events: pending.events,
        });
        *rows = pending.invocation;
        Ok(())
    }
}

fn has_execution(rows: &InvocationRows) -> bool {
    !rows.put_path.is_empty() || !rows.owner.is_empty() || !rows.redelivery.is_empty()
}

impl ForwardHop {
    fn before_send_refusal(&self) -> Option<(&ServerRow<HopEvent>, Invocation)> {
        self.events.iter().find_map(|row| match row.record {
            HopEvent::SendRefused {
                generation,
                correlation,
                ..
            } => Some((row, (generation, correlation))),
            _ => None,
        })
    }

    fn was_stopped(&self) -> bool {
        self.events
            .iter()
            .any(|row| matches!(row.record, HopEvent::SendStopped { .. }))
    }

    pub(super) fn count(&self, counts: &mut Counts) {
        for event in &self.events {
            match &event.record {
                HopEvent::Sent { intent, .. } => {
                    counts.owner_calls += 1;
                    counts.resends +=
                        usize::from(intent.as_ref().is_some_and(|intent| intent.send_no == 2));
                }
                HopEvent::NotStarted { .. } => counts.not_started += 1,
                HopEvent::RouteRefreshed { .. } => counts.refreshed += 1,
                HopEvent::LocalPutEntered { .. } => counts.local += 1,
                HopEvent::RefreshStopped { .. } => counts.stopped += 1,
                _ => {}
            }
        }
    }

    pub(super) fn local_execution_at(&self) -> Option<(u8, usize)> {
        self.events
            .iter()
            .find(|row| matches!(row.record, HopEvent::LocalPutEntered { .. }))
            .map(|row| (row.member_slot, row.line))
    }

    pub(super) fn execution_at(&self) -> Option<(u8, usize)> {
        self.local_execution_at().or_else(|| self.received_at())
    }

    fn sent(&self) -> Result<SendEvent<'_>, &'static str> {
        let mut sends = self.events.iter().filter_map(|row| match &row.record {
            HopEvent::Sent {
                generation,
                correlation,
                epoch,
                intent,
                ..
            } => Some(SendEvent {
                row,
                invocation: (*generation, *correlation),
                epoch: *epoch,
                intent: intent.as_ref(),
            }),
            _ => None,
        });
        let sent = sends.next().ok_or("unmatched_forward_fingerprint")?;
        if sends.next().is_some() {
            return Err("ambiguous_forward_fingerprint");
        }
        Ok(sent)
    }

    fn one(
        &self,
        matches: impl Fn(&HopEvent) -> bool,
        missing: &'static str,
    ) -> Result<&ServerRow<HopEvent>, &'static str> {
        let mut matching = self.events.iter().filter(|row| matches(&row.record));
        let row = matching.next().ok_or(missing)?;
        if matching.next().is_some() {
            return Err("repeated_forward_hop");
        }
        Ok(row)
    }

    pub(super) fn received_at(&self) -> Option<(u8, usize)> {
        self.events.iter().find_map(|row| {
            matches!(row.record, HopEvent::Received { .. }).then_some((row.member_slot, row.line))
        })
    }

    pub(super) fn route_was_refused(&self) -> bool {
        self.events.iter().any(|row| {
            matches!(
                row.record,
                HopEvent::RouteRefused { .. }
                    | HopEvent::AdmissionRefused { .. }
                    | HopEvent::NotStarted { .. }
            )
        })
    }

    pub(super) fn partition(&self) -> Option<u32> {
        self.events.iter().find_map(|row| match row.record {
            HopEvent::Received { partition, .. } => Some(partition),
            _ => None,
        })
    }

    pub(super) fn validate(
        &self,
        attempt: WriterAttempt<'_>,
        reply: &ServerRow<Reply>,
        rows: &InvocationRows,
    ) -> Result<ForwardDisposition, &'static str> {
        self.validate_exchange(attempt, reply, rows, attempt.writer_slot, false)
    }

    pub(super) fn validate_c(
        &self,
        attempt: WriterAttempt<'_>,
        reply: &ServerRow<Reply>,
        rows: &InvocationRows,
        nodes: Option<&[u64; 3]>,
        backups: usize,
    ) -> Result<ForwardDisposition, &'static str> {
        let ingress = writer_ingress(attempt.writer_slot, true);
        let execution_slot = rows.expected_refresh_slot.unwrap_or(attempt.writer_slot);
        let first = rows.first_forward.as_ref().unwrap_or(self);
        if let Some((stop, _)) = first.before_send_refusal() {
            if rows.first_forward.is_some() {
                return Err("forward_retry_without_not_started");
            }
            if first
                .events
                .iter()
                .filter(|row| matches!(row.record, HopEvent::SendRefused { .. }))
                .count()
                != 1
            {
                return Err("repeated_forward_hop");
            }
            if first.events.len() != 1 || has_execution(rows) {
                return Err("conflicting_forward_ingress_result");
            }
            let HopEvent::SendRefused {
                generation,
                correlation,
                partition,
                epoch,
                value_sha256,
                source,
                target,
                reason,
            } = stop.record
            else {
                unreachable!()
            };
            let nodes = nodes.ok_or("wrong_forward_roles")?;
            if generation != writer_generation(attempt.writer_slot)
                || correlation == 0
                || stop.member_slot != ingress
                || source.node != nodes[usize::from(ingress)]
                || target.node != nodes[usize::from(attempt.writer_slot)]
                || source.generation == 0
                || target.generation == 0
            {
                return Err("wrong_forward_roles");
            }
            if partition != attempt.partition || epoch == 0 {
                return Err("invalid_forward_route");
            }
            if attempt.value_sha256 != Some(crate::hex_digest(&value_sha256).as_str()) {
                return Err("wrong_forward_value");
            }
            if stop.line >= reply.line {
                return Err("invalid_forward_trace_order");
            }
            return Ok(ForwardDisposition::SendRefused(match reason {
                SendRefusedReason::Expired => RouteRefusal::Expired,
                SendRefusedReason::NoTransport => RouteRefusal::NoTransport,
            }));
        }
        if first.was_stopped()
            && (rows.first_forward.is_some()
                || first.events.iter().any(|row| {
                    matches!(
                        row.record,
                        HopEvent::RouteRefreshed { .. }
                            | HopEvent::RefreshStopped { .. }
                            | HopEvent::RefreshCancelled
                            | HopEvent::RefreshDispatchRefused { .. }
                            | HopEvent::LocalPutEntered { .. }
                            | HopEvent::LocalAdmissionRefused { .. }
                    )
                }))
        {
            return Err("forward_retry_without_not_started");
        }
        let initial_send = first.sent()?;
        let original = initial_send.intent.ok_or("missing_forward_send_intent")?;
        let nodes = nodes.ok_or("wrong_forward_roles")?;
        if original.send_no != 1 || original.parent_fingerprint.is_some() {
            return Err("invalid_forward_send_sequence");
        }
        if original.source.node != nodes[usize::from(ingress)]
            || original.target.node != nodes[usize::from(attempt.writer_slot)]
            || original.source.generation == 0
            || original.target.generation == 0
        {
            return Err("wrong_forward_roles");
        }
        if original
            .source_admission_epoch
            .is_none_or(|epoch| epoch > initial_send.epoch)
            || original.expires_at_ms == 0
        {
            return Err("forward_intent_mismatch");
        }
        let refreshes: Vec<_> = first
            .events
            .iter()
            .filter(|row| {
                matches!(
                    row.record,
                    HopEvent::RouteRefreshed { .. }
                        | HopEvent::RefreshStopped { .. }
                        | HopEvent::RefreshCancelled
                )
            })
            .collect();
        let mut dispatch_refusals = first
            .events
            .iter()
            .filter(|row| matches!(row.record, HopEvent::RefreshDispatchRefused { .. }));
        let dispatch_refusal = dispatch_refusals.next();
        if dispatch_refusals.next().is_some()
            || (dispatch_refusal.is_some()
                && !matches!(refreshes.as_slice(), [row] if matches!(row.record, HopEvent::RouteRefreshed { .. })))
        {
            return Err("invalid_forward_refresh_dispatch_refusal");
        }
        if refreshes.len() > 1 {
            return Err("repeated_forward_refresh");
        }
        let first_is_exact = first
            .events
            .iter()
            .any(|row| matches!(row.record, HopEvent::NotStarted { .. }));
        if !first_is_exact {
            if rows.first_forward.is_some() || !refreshes.is_empty() {
                return Err("forward_retry_without_not_started");
            }
            if first.events.iter().any(|row| {
                matches!(
                    row.record,
                    HopEvent::LocalPutEntered { .. } | HopEvent::LocalAdmissionRefused { .. }
                )
            }) {
                return Err("unexpected_forward_local_execution");
            }
            return self.validate_exchange(attempt, reply, rows, attempt.writer_slot, false);
        }
        if first.was_stopped() {
            return self.validate_exchange(attempt, reply, rows, attempt.writer_slot, false);
        }
        let [refresh] = refreshes.as_slice() else {
            return Err("missing_forward_refresh_decision");
        };
        first.validate_exchange(
            attempt,
            reply,
            &InvocationRows::default(),
            attempt.writer_slot,
            true,
        )?;
        let accepted = first.one(
            |event| matches!(event, HopEvent::IngressReply { .. }),
            "missing_forward_ingress_reply",
        )?;
        let HopEvent::IngressReply {
            refusal: Some(refusal),
            ..
        } = accepted.record
        else {
            return Err("invalid_forward_not_started");
        };
        if refresh.member_slot != ingress
            || !(accepted.line < refresh.line && refresh.line < reply.line)
        {
            return Err("invalid_forward_trace_order");
        }
        let refresh_local = first.events.iter().filter(|row| {
            matches!(
                row.record,
                HopEvent::LocalPutEntered { .. } | HopEvent::LocalAdmissionRefused { .. }
            )
        });
        if matches!(refresh.record, HopEvent::RefreshCancelled) {
            if !rows.history_v1
                || refusal.remaining_ns == 0
                || rows.first_forward.is_some()
                || has_execution(rows)
                || refresh_local.count() != 0
            {
                return Err("invalid_forward_refresh_stop_reply");
            }
            return Ok(ForwardDisposition::Unknown {
                dropped: true,
                owner: None,
            });
        }
        if let HopEvent::RefreshStopped { reason } = refresh.record {
            if rows.first_forward.is_some() {
                return Err("invalid_forward_send_sequence");
            }
            if has_execution(rows) || refresh_local.count() != 0 {
                return Err("execution_after_forward_route_refusal");
            }
            let reason = reason.refusal();
            if (refusal.remaining_ns == 0 && reason != RouteRefusal::Expired)
                || !matches!(reply.record.kind, ReplyKind::None)
            {
                return Err("invalid_forward_refresh_stop_reply");
            }
            return Ok(ForwardDisposition::RefreshRefused(reason));
        }
        let HopEvent::RouteRefreshed {
            epoch,
            target,
            backups: ref roles,
            expires_at_ms,
            pauses,
            elapsed_ns,
            remaining_ns,
            local,
        } = refresh.record
        else {
            unreachable!("selected refresh decision");
        };
        if epoch < refusal.epoch {
            return Err("invalid_forward_refresh_epoch");
        }
        if expires_at_ms != original.expires_at_ms {
            return Err("forward_deadline_changed");
        }
        if refusal.remaining_ns == 0
            || remaining_ns == 0
            || elapsed_ns > 95_000_000
            || elapsed_ns
                .checked_add(remaining_ns)
                .is_none_or(|total| total > refusal.remaining_ns)
            || pauses > 6
        {
            return Err("forward_refresh_budget_exceeded");
        }
        let backup_slot = if execution_slot == ingress {
            attempt.writer_slot
        } else {
            ingress
        };
        if target.node != nodes[usize::from(execution_slot)]
            || roles.len() != backups
            || roles.iter().any(|role| {
                role.generation == 0
                    || if rows.history_v1 && backups == 2 {
                        role.node == target.node || !nodes.contains(&role.node)
                    } else {
                        role.node != nodes[usize::from(backup_slot)]
                    }
            })
            || roles
                .iter()
                .map(|role| role.node)
                .collect::<BTreeSet<_>>()
                .len()
                != roles.len()
            || target.generation == 0
            || (local && target != original.source)
        {
            return Err("wrong_forward_roles");
        }
        if rows
            .put_path
            .iter()
            .filter_map(|path| path.record.replication.as_ref())
            .any(|cut| {
                cut.roles.owner.node != target.node
                    || cut.roles.owner.generation != target.generation
                    || !cut.roles.backups.iter().zip(roles).all(|(proof, role)| {
                        proof.node == role.node && proof.generation == role.generation
                    })
            })
        {
            return Err("wrong_forward_roles");
        }
        if let Some(dispatch) = dispatch_refusal {
            let HopEvent::RefreshDispatchRefused { reason } = dispatch.record else {
                unreachable!()
            };
            if rows.first_forward.is_some()
                || has_execution(rows)
                || refresh_local.count() != 0
                || dispatch.member_slot != ingress
                || !(refresh.line < dispatch.line && dispatch.line < reply.line)
                || !matches!(reason, RefreshStop::OwnerDraining | RefreshStop::Expired)
            {
                return Err("invalid_forward_refresh_dispatch_refusal");
            }
            return Ok(ForwardDisposition::SendRefused(reason.refusal()));
        }
        if local {
            if rows.first_forward.is_some() || execution_slot != ingress {
                return Err("unexpected_forward_local_execution");
            }
            let mut local_rows = refresh_local;
            let decision = local_rows.next().ok_or("missing_forward_local_decision")?;
            if local_rows.next().is_some() {
                return Err("multiple_forward_executions");
            }
            if decision.member_slot != ingress
                || !(refresh.line < decision.line && decision.line < reply.line)
            {
                return Err("invalid_forward_trace_order");
            }
            match decision.record {
                HopEvent::LocalPutEntered {
                    epoch: local_epoch,
                    reason: None,
                } if local_epoch == epoch => {
                    if rows.put_path.iter().any(|path| {
                        path.record.direct_route_epoch != Some(epoch)
                            || path.record.forwarded_epoch.is_some()
                            || path.line <= decision.line
                    }) || rows
                        .owner
                        .iter()
                        .chain(&rows.redelivery)
                        .any(|row| row.line <= decision.line)
                    {
                        return Err("invalid_forward_route");
                    }
                    return Ok(ForwardDisposition::Local);
                }
                HopEvent::LocalAdmissionRefused {
                    epoch: local_epoch,
                    reason,
                } if local_epoch == epoch => {
                    if has_execution(rows) || !matches!(reply.record.kind, ReplyKind::None) {
                        return Err("invalid_forward_refresh_stop_reply");
                    }
                    return Ok(ForwardDisposition::RefreshRefused(reason.refusal()));
                }
                _ => return Err("invalid_forward_route"),
            }
        }
        if refresh_local.count() != 0 {
            return Err("multiple_forward_executions");
        }
        if rows.first_forward.is_none() {
            return Err("invalid_forward_send_sequence");
        }
        if self.events.iter().any(|row| {
            matches!(
                row.record,
                HopEvent::RouteRefreshed { .. }
                    | HopEvent::RefreshStopped { .. }
                    | HopEvent::RefreshCancelled
                    | HopEvent::RefreshDispatchRefused { .. }
                    | HopEvent::LocalPutEntered { .. }
                    | HopEvent::LocalAdmissionRefused { .. }
            )
        }) {
            return Err("repeated_forward_refresh");
        }
        let sent = self.sent()?;
        let intent = sent.intent.ok_or("missing_forward_send_intent")?;
        if intent.parent_fingerprint.as_deref() != Some(&first.fingerprint)
            || initial_send.invocation != sent.invocation
        {
            return Err("invalid_forward_retry_parent");
        }
        if intent.expires_at_ms != expires_at_ms {
            return Err("forward_deadline_changed");
        }
        if intent.intent_sha256 != original.intent_sha256
            || intent.scope != original.scope
            || intent.source != original.source
            || intent.source_admission_epoch != original.source_admission_epoch
        {
            return Err("forward_intent_mismatch");
        }
        if sent.epoch != epoch {
            return Err("invalid_forward_refresh_epoch");
        }
        if intent.target != target || intent.send_no != 2 || sent.row.member_slot != ingress {
            return Err("wrong_forward_roles");
        }
        if refresh.line >= sent.row.line {
            return Err("invalid_forward_trace_order");
        }
        if let Some((slot, line)) = self.received_at() {
            let returned = first.one(
                |event| matches!(event, HopEvent::OwnerReply { .. }),
                "missing_forward_owner_reply",
            )?;
            if returned.member_slot == slot && returned.line >= line {
                return Err("invalid_forward_trace_order");
            }
        }
        self.validate_exchange(attempt, reply, rows, execution_slot, false)
    }

    fn validate_not_started(
        decision: &HopEvent,
        epoch: u64,
        intent: Option<&Intent>,
    ) -> Result<u64, &'static str> {
        let HopEvent::NotStarted {
            call_epoch,
            outer_epoch,
            observed_epoch,
            applied,
            commit,
            remaining_ns,
            source_admission_epoch,
            wait_count,
        } = *decision
        else {
            return Err("invalid_forward_not_started");
        };
        if call_epoch != epoch
            || outer_epoch != epoch
            || observed_epoch <= epoch
            || applied != commit
            || applied == 0
            || !(1..=2_000_000_000).contains(&remaining_ns)
            || source_admission_epoch > call_epoch
            || intent.and_then(|intent| intent.source_admission_epoch)
                != Some(source_admission_epoch)
            || wait_count > 6
        {
            return Err("invalid_forward_not_started");
        }
        Ok(observed_epoch)
    }

    fn route_decision(
        decision: &HopEvent,
        epoch: u64,
        profile_c: bool,
    ) -> Result<(Option<RouteRefusal>, bool), &'static str> {
        Ok(match *decision {
            HopEvent::PutEntered {
                call_epoch,
                local_epoch,
                wait_count,
            } if call_epoch == epoch
                && local_epoch == epoch
                && wait_count.is_none_or(|count| (1..=6).contains(&count)) =>
            {
                (None, wait_count.is_some())
            }
            HopEvent::AdmissionRefused { reason, call_epoch }
                if call_epoch == epoch && reason.is_admission() =>
            {
                (Some(reason), false)
            }
            HopEvent::RouteRefused {
                reason,
                call_epoch,
                outer_epoch,
                local_epoch,
            } if call_epoch == epoch
                && !reason.is_admission()
                && (reason.valid_epochs(call_epoch, outer_epoch, local_epoch)
                    || (profile_c
                        && outer_epoch == call_epoch
                        && local_epoch.is_some()
                        && matches!(
                            reason,
                            RouteRefusal::Expired | RouteRefusal::OwnerEpochWaitExhausted
                        ))) =>
            {
                (Some(reason), false)
            }
            _ => return Err("invalid_forward_route_decision"),
        })
    }

    fn validate_stopped(
        &self,
        attempt: WriterAttempt<'_>,
        reply: &ServerRow<Reply>,
        rows: &InvocationRows,
        owner_slot: u8,
    ) -> Result<ForwardDisposition, &'static str> {
        let sent = self.sent()?;
        let stop = self.one(
            |event| matches!(event, HopEvent::SendStopped { .. }),
            "missing_forward_send_stop",
        )?;
        let HopEvent::SendStopped {
            generation,
            correlation,
            send_no,
            reason,
            dropped,
        } = stop.record
        else {
            unreachable!()
        };
        let HopEvent::Sent {
            partition,
            value_sha256,
            ..
        } = sent.row.record
        else {
            unreachable!()
        };
        let ingress = writer_ingress(attempt.writer_slot, true);
        if (generation, correlation) != sent.invocation
            || generation != writer_generation(attempt.writer_slot)
            || send_no != sent.intent.map_or(1, |intent| intent.send_no)
            || stop.member_slot != ingress
            || sent.row.member_slot != ingress
        {
            return Err("invalid_forward_send_stop");
        }
        if !(sent.row.line < stop.line && stop.line < reply.line) {
            return Err("invalid_forward_trace_order");
        }
        if attempt.value_sha256 != Some(crate::hex_digest(&value_sha256).as_str()) {
            return Err("wrong_forward_value");
        }
        if partition != attempt.partition || sent.epoch == 0 {
            return Err("invalid_forward_route");
        }
        if self
            .events
            .iter()
            .any(|row| matches!(row.record, HopEvent::IngressReply { .. }))
        {
            return Err("conflicting_forward_ingress_result");
        }
        let has_owner_rows = has_execution(rows)
            || self.events.iter().any(|row| {
                matches!(
                    row.record,
                    HopEvent::Received { .. }
                        | HopEvent::PutEntered { .. }
                        | HopEvent::OwnerWaitCancelled { .. }
                        | HopEvent::AdmissionRefused { .. }
                        | HopEvent::RouteRefused { .. }
                        | HopEvent::NotStarted { .. }
                        | HopEvent::OwnerReply { .. }
                )
            });
        if reason != SendStoppedReason::TransportUnknown {
            if has_owner_rows {
                return Err("receive_after_forward_send_stop");
            }
            if dropped {
                return Err("invalid_forward_send_stop");
            }
            let refusal = match reason {
                SendStoppedReason::DrainingBeforeSend => RouteRefusal::OwnerDraining,
                SendStoppedReason::DeadlineBeforeSend => RouteRefusal::Expired,
                SendStoppedReason::TransportUnknown => unreachable!(),
            };
            return Ok(ForwardDisposition::SendRefused(refusal));
        }
        let owner = if has_owner_rows {
            self.validate_unknown_owner(rows, owner_slot, &sent, partition, value_sha256)?
        } else {
            None
        };
        Ok(ForwardDisposition::Unknown { dropped, owner })
    }

    fn validate_unknown_owner(
        &self,
        rows: &InvocationRows,
        owner_slot: u8,
        sent: &SendEvent<'_>,
        partition: u32,
        value_sha256: [u8; 32],
    ) -> Result<Option<UnknownOwner>, &'static str> {
        let received = self.one(
            |event| matches!(event, HopEvent::Received { .. }),
            "missing_forward_receive",
        )?;
        let decision = self.one(
            |event| {
                matches!(
                    event,
                    HopEvent::PutEntered { .. }
                        | HopEvent::RouteRefused { .. }
                        | HopEvent::AdmissionRefused { .. }
                        | HopEvent::NotStarted { .. }
                        | HopEvent::OwnerWaitCancelled { .. }
                )
            },
            "missing_forward_route_decision",
        )?;
        let result = match self.one(
            |event| matches!(event, HopEvent::OwnerReply { .. }),
            "missing_forward_owner_reply",
        ) {
            Ok(result) => Some(result),
            Err("missing_forward_owner_reply") => None,
            Err(error) => return Err(error),
        };
        let HopEvent::Received {
            partition: accepted_partition,
            epoch,
            value_sha256: accepted_sha,
        } = received.record
        else {
            unreachable!()
        };
        if accepted_sha != value_sha256 {
            return Err("wrong_forward_value");
        }
        if epoch != sent.epoch || accepted_partition != partition {
            return Err("invalid_forward_route");
        }
        if received.member_slot != owner_slot
            || decision.member_slot != owner_slot
            || result.is_some_and(|row| row.member_slot != owner_slot)
        {
            return Err("wrong_forward_roles");
        }
        if received.line >= decision.line || result.is_some_and(|row| row.line <= decision.line) {
            return Err("invalid_forward_trace_order");
        }
        let kind = result.map(|row| match row.record {
            HopEvent::OwnerReply { kind } => kind,
            _ => unreachable!(),
        });
        if let HopEvent::OwnerWaitCancelled {
            call_epoch,
            observed_epoch,
            applied,
            commit,
        } = decision.record
        {
            if kind.is_some()
                || has_execution(rows)
                || call_epoch != epoch
                || observed_epoch > epoch
                || applied > commit
                || (observed_epoch == epoch && applied == commit)
            {
                return Err("invalid_forward_route_decision");
            }
            return Ok(None);
        }
        if matches!(decision.record, HopEvent::NotStarted { .. }) {
            Self::validate_not_started(&decision.record, epoch, sent.intent)?;
            if has_execution(rows) || kind != Some(ReplyKindAtHop::NotStarted) {
                return Err("invalid_forward_not_started");
            }
            return Ok(None);
        }
        let (refusal, waited) =
            Self::route_decision(&decision.record, epoch, rows.forward_profile_c)?;
        if refusal.is_some() {
            if has_execution(rows) {
                return Err("execution_after_forward_route_refusal");
            }
            if kind != Some(ReplyKindAtHop::Refused) {
                return Err(if kind.is_none() {
                    "missing_forward_owner_reply"
                } else {
                    "forward_reply_mismatch"
                });
            }
            return Ok(None);
        }
        if rows.put_path.iter().any(|path| {
            path.line <= decision.line || result.is_some_and(|result| path.line >= result.line)
        }) || rows
            .owner
            .iter()
            .chain(&rows.redelivery)
            .any(|row| row.line <= decision.line)
        {
            return Err("invalid_forward_trace_order");
        }
        Ok(Some(UnknownOwner {
            waited,
            reply: kind,
        }))
    }

    fn validate_exchange(
        &self,
        attempt: WriterAttempt<'_>,
        reply: &ServerRow<Reply>,
        rows: &InvocationRows,
        owner_slot: u8,
        intermediate: bool,
    ) -> Result<ForwardDisposition, &'static str> {
        if self.was_stopped() {
            if !rows.history_v1 {
                return Err("unexpected_forward_profile");
            }
            if intermediate {
                return Err("forward_retry_without_not_started");
            }
            return self.validate_stopped(attempt, reply, rows, owner_slot);
        }
        if self
            .events
            .iter()
            .any(|row| matches!(row.record, HopEvent::OwnerWaitCancelled { .. }))
        {
            return Err("conflicting_forward_route_decision");
        }
        let sent = self.one(
            |event| matches!(event, HopEvent::Sent { .. }),
            "missing_forward_send",
        )?;
        let received = self.one(
            |event| matches!(event, HopEvent::Received { .. }),
            "missing_forward_receive",
        )?;
        let mut decisions = self.events.iter().filter(|row| {
            matches!(
                row.record,
                HopEvent::PutEntered { .. }
                    | HopEvent::RouteRefused { .. }
                    | HopEvent::AdmissionRefused { .. }
                    | HopEvent::NotStarted { .. }
            )
        });
        let decision = decisions.next().ok_or("missing_forward_route_decision")?;
        let mut repeated = false;
        for other in decisions {
            if std::mem::discriminant(&decision.record) != std::mem::discriminant(&other.record) {
                return Err("conflicting_forward_route_decision");
            }
            repeated = true;
        }
        if repeated {
            return Err("repeated_forward_route_decision");
        }
        let result = self.one(
            |event| matches!(event, HopEvent::OwnerReply { .. }),
            "missing_forward_owner_reply",
        )?;
        let returned = self.one(
            |event| matches!(event, HopEvent::IngressReply { .. }),
            "missing_forward_ingress_reply",
        )?;
        let HopEvent::Sent {
            generation,
            correlation,
            partition,
            epoch,
            value_sha256,
            ref intent,
        } = sent.record
        else {
            unreachable!()
        };
        let HopEvent::Received {
            partition: accepted_partition,
            epoch: accepted_epoch,
            value_sha256: accepted_sha256,
        } = received.record
        else {
            unreachable!()
        };
        let HopEvent::OwnerReply { kind: owner_kind } = result.record else {
            unreachable!()
        };
        let HopEvent::IngressReply {
            generation: returned_generation,
            correlation: returned_correlation,
            kind: returned_kind,
            reply_expired,
            refusal: accepted_refusal,
        } = returned.record
        else {
            unreachable!()
        };
        let ingress = writer_ingress(attempt.writer_slot, true);
        if generation != writer_generation(attempt.writer_slot)
            || (returned_generation, returned_correlation) != (generation, correlation)
            || sent.member_slot != ingress
            || returned.member_slot != ingress
            || received.member_slot != owner_slot
            || decision.member_slot != owner_slot
            || result.member_slot != owner_slot
        {
            return Err("wrong_forward_roles");
        }
        if value_sha256 != accepted_sha256
            || attempt.value_sha256 != Some(crate::hex_digest(&value_sha256).as_str())
        {
            return Err("wrong_forward_value");
        }
        if partition != attempt.partition
            || accepted_partition != partition
            || epoch == 0
            || accepted_epoch != epoch
        {
            return Err("invalid_forward_route");
        }
        if !(sent.line < returned.line
            && returned.line < reply.line
            && received.line < decision.line
            && decision.line < result.line)
        {
            return Err("invalid_forward_trace_order");
        }
        if matches!(decision.record, HopEvent::NotStarted { .. }) {
            let accepted = accepted_refusal.ok_or("invalid_forward_not_started")?;
            let observed = Self::validate_not_started(&decision.record, epoch, intent.as_ref())?;
            if accepted.epoch != observed
                || accepted.remaining_ns > 2_000_000_000
                || reply_expired == Some(true)
                || owner_kind != ReplyKindAtHop::NotStarted
                || returned_kind != owner_kind
            {
                return Err("invalid_forward_not_started");
            }
            if has_execution(rows) {
                return Err("execution_after_forward_route_refusal");
            }
            let reason = if accepted.remaining_ns == 0 {
                RouteRefusal::Expired
            } else {
                RouteRefusal::CallEpochBehind
            };
            if !intermediate
                && (reply.record.kind != ReplyKind::None || reply.record.applied.is_some())
            {
                return Err("forward_reply_mismatch");
            }
            return Ok(ForwardDisposition::Refused(reason));
        }
        if intermediate || accepted_refusal.is_some() {
            return Err("forward_retry_without_not_started");
        }
        let (refusal, waited) =
            Self::route_decision(&decision.record, epoch, rows.forward_profile_c)?;
        if refusal.is_none()
            && (rows.put_path.iter().any(|path| {
                path.member_slot == owner_slot
                    && !(decision.line < path.line && path.line < result.line)
            }) || rows
                .owner
                .iter()
                .chain(&rows.redelivery)
                .any(|row| row.member_slot == owner_slot && row.line <= decision.line))
        {
            return Err("invalid_forward_trace_order");
        }
        let reply_expired = reply_expired == Some(true);
        if owner_kind != returned_kind
            || (refusal.is_some() && owner_kind != ReplyKindAtHop::Refused)
            || !matches!(
                (
                    owner_kind,
                    reply_expired,
                    reply.record.kind,
                    reply.record.applied
                ),
                (
                    ReplyKindAtHop::Stored,
                    false,
                    ReplyKind::Mutation,
                    Some(true)
                ) | (ReplyKindAtHop::Stored, true, ReplyKind::None, None)
                    | (ReplyKindAtHop::Refused, false, ReplyKind::None, None)
            )
        {
            return Err("forward_reply_mismatch");
        }
        Ok(match refusal {
            Some(reason) => ForwardDisposition::Refused(reason),
            None => ForwardDisposition::Put {
                reply_expired,
                waited,
            },
        })
    }
}

pub(super) fn validate_path(path: &PutPath, waited: bool) -> Result<(), &'static str> {
    let registration = path
        .continuity
        .as_ref()
        .and_then(|watch| watch.get("registration"));
    let witnessed = registration.is_some_and(|registration| {
        registration["result"] == "registered"
            && registration["initial_joint"].is_boolean()
            && registration["cut"]["epoch"].as_u64() == path.forwarded_epoch
    });
    // The ReadIndex validator checks the complete waited registration.
    if path.direct_route_epoch.is_some()
        || path.refreshed
        || path.initial_registration.is_some()
        || (waited && !witnessed)
        || ((path.observed_initial || path.first_read_context.is_some()) && !witnessed)
        || (path.predecessor_read.is_some()
            && path.continuity.as_ref().is_some_and(|watch| {
                !watch["fresh_install"].is_null() || !watch["proposal"].is_null()
            }))
        || path.replication.as_ref().is_some_and(|cut| {
            Some(cut.prefix.epoch) != path.forwarded_epoch
                && !(path.observed_initial
                    && witnessed
                    && Some(cut.prefix.epoch) == path.start_epoch
                    && Some(cut.prefix.epoch) > path.forwarded_epoch)
        })
    {
        return Err("invalid_forward_route");
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const WRITER: u8 = 1;
    const INGRESS: u8 = 2;
    const OTHER: u8 = 0;
    const PARTITION: u32 = 149;
    const EPOCH: u64 = 5;
    const CORRELATION: u64 = 7;
    const DIGEST: [u8; 32] = [3; 32];
    const SENT: usize = 0;
    const RECEIVED: usize = 1;
    const DECISION: usize = 2;
    const OWNER_REPLY: usize = 3;
    const INGRESS_REPLY: usize = 4;

    struct Fixture {
        hop: ForwardHop,
        reply: ServerRow<Reply>,
        rows: InvocationRows,
        partition: u32,
        digest: String,
    }

    impl Fixture {
        fn new() -> Self {
            let generation = writer_generation(WRITER);
            Self {
                hop: ForwardHop {
                    fingerprint: "a".repeat(64),
                    events: vec![
                        row(
                            INGRESS,
                            10,
                            HopEvent::Sent {
                                generation,
                                correlation: CORRELATION,
                                partition: PARTITION,
                                epoch: EPOCH,
                                value_sha256: DIGEST,
                                intent: None,
                            },
                        ),
                        row(
                            WRITER,
                            20,
                            HopEvent::Received {
                                partition: PARTITION,
                                epoch: EPOCH,
                                value_sha256: DIGEST,
                            },
                        ),
                        row(
                            WRITER,
                            30,
                            HopEvent::PutEntered {
                                call_epoch: EPOCH,
                                local_epoch: EPOCH,
                                wait_count: None,
                            },
                        ),
                        row(
                            WRITER,
                            50,
                            HopEvent::OwnerReply {
                                kind: ReplyKindAtHop::Stored,
                            },
                        ),
                        row(
                            INGRESS,
                            20,
                            HopEvent::IngressReply {
                                generation,
                                correlation: CORRELATION,
                                kind: ReplyKindAtHop::Stored,
                                reply_expired: None,
                                refusal: None,
                            },
                        ),
                    ],
                },
                reply: row(
                    INGRESS,
                    30,
                    Reply {
                        kind: ReplyKind::Mutation,
                        applied: Some(true),
                        error: Some(0),
                        retry: None,
                        cancelled: false,
                    },
                ),
                rows: InvocationRows::default(),
                partition: PARTITION,
                digest: crate::hex_digest(&DIGEST),
            }
        }

        fn validate(&self) -> Result<ForwardDisposition, &'static str> {
            self.hop.validate(
                WriterAttempt {
                    writer_slot: WRITER,
                    partition: self.partition,
                    seq: 1,
                    outcome: "applied",
                    error_code: None,
                    retry_advice: None,
                    peer_rejected: false,
                    value_sha256: Some(&self.digest),
                },
                &self.reply,
                &self.rows,
            )
        }

        fn set_event_field(&mut self, index: usize, field: &str, value: Value) {
            let event = &mut self.hop.events[index].record;
            let mut payload = json!(event);
            payload
                .as_object_mut()
                .unwrap()
                .insert(field.to_owned(), value);
            *event = serde_json::from_value(payload).unwrap();
        }

        fn refused(&mut self, event: HopEvent) {
            self.hop.events[DECISION].record = event;
            self.set_event_field(OWNER_REPLY, "kind", json!("refused"));
            self.set_event_field(INGRESS_REPLY, "kind", json!("refused"));
            self.reply.record.kind = ReplyKind::None;
            self.reply.record.applied = None;
        }

        fn reject(&self, case: &str, error: &str) {
            assert_eq!(self.validate().err(), Some(error), "{case}");
        }
    }

    fn row<T>(member_slot: u8, line: usize, record: T) -> ServerRow<T> {
        ServerRow {
            member_slot,
            line,
            record,
        }
    }

    #[test]
    fn plan027_b32_fix5_requires_one_of_each_hop_stage() {
        for (index, error) in [
            (SENT, "missing_forward_send"),
            (RECEIVED, "missing_forward_receive"),
            (DECISION, "missing_forward_route_decision"),
            (OWNER_REPLY, "missing_forward_owner_reply"),
            (INGRESS_REPLY, "missing_forward_ingress_reply"),
        ] {
            let mut fixture = Fixture::new();
            let removed = fixture.hop.events.remove(index);
            fixture.reject(error, error);
            fixture.hop.events.insert(index, removed);
            let event = &fixture.hop.events[index];
            fixture.hop.events.push(row(
                event.member_slot,
                event.line + 1,
                serde_json::from_value(json!(event.record)).unwrap(),
            ));
            let error = if index == DECISION {
                "repeated_forward_route_decision"
            } else {
                "repeated_forward_hop"
            };
            fixture.reject(&format!("duplicate stage {index}"), error);
            if index == DECISION {
                fixture.hop.events.last_mut().unwrap().record =
                    admission(RouteRefusal::OwnerDraining, EPOCH);
                fixture.reject(
                    "both entered and refused",
                    "conflicting_forward_route_decision",
                );
            }
        }
    }

    #[test]
    fn plan027_b32_fix5_checks_each_hop_role_and_identity() {
        for (index, field) in [
            (SENT, "generation"),
            (INGRESS_REPLY, "generation"),
            (INGRESS_REPLY, "correlation"),
        ] {
            let mut fixture = Fixture::new();
            fixture.set_event_field(index, field, json!(99));
            if index == SENT {
                // Change both copies so only the comparison with the writer fails.
                fixture.set_event_field(INGRESS_REPLY, field, json!(99));
            }
            fixture.reject(&format!("stage {index} {field}"), "wrong_forward_roles");
        }
        for (index, stage) in [
            (SENT, "sent"),
            (RECEIVED, "received"),
            (DECISION, "decision"),
            (OWNER_REPLY, "owner reply"),
        ] {
            let mut fixture = Fixture::new();
            fixture.hop.events[index].member_slot = OTHER;
            fixture.reject(stage, "wrong_forward_roles");
        }
    }

    #[test]
    fn plan027_b32_fix5_rejects_ingress_reply_from_another_member() {
        let mut fixture = Fixture::new();
        fixture.hop.events[INGRESS_REPLY].member_slot = OTHER;
        fixture.reject("ingress reply", "wrong_forward_roles");
    }

    #[test]
    fn plan027_b32_fix5_rejects_received_value_with_another_hash() {
        let mut fixture = Fixture::new();
        fixture.set_event_field(RECEIVED, "value_sha256", json!(vec![4; 32]));
        fixture.reject("received another value", "wrong_forward_value");
    }

    #[test]
    fn plan027_b32_fix5_checks_sent_value_against_the_attempt() {
        let mut fixture = Fixture::new();
        fixture.digest = crate::hex_digest(&[4; 32]);
        fixture.reject(
            "sent a value different from the SDK attempt",
            "wrong_forward_value",
        );
    }

    #[test]
    fn plan027_b32_fix5_checks_each_route_field() {
        let mut fixture = Fixture::new();
        fixture.partition += 1;
        fixture.reject("SDK partition differs from send", "invalid_forward_route");

        for (field, value) in [
            ("partition", json!(PARTITION + 1)),
            ("epoch", json!(EPOCH + 1)),
        ] {
            let mut fixture = Fixture::new();
            fixture.set_event_field(RECEIVED, field, value);
            fixture.reject(field, "invalid_forward_route");
        }

        let mut fixture = Fixture::new();
        for index in [SENT, RECEIVED] {
            fixture.set_event_field(index, "epoch", json!(0));
        }
        fixture.hop.events[DECISION].record = HopEvent::PutEntered {
            call_epoch: 0,
            local_epoch: 0,
            wait_count: None,
        };
        fixture.reject("zero epoch throughout the hop", "invalid_forward_route");
    }

    #[test]
    fn plan027_b32_fix5_checks_each_hop_order_boundary() {
        let mut fixture = Fixture::new();
        fixture.reply.line = fixture.hop.events[INGRESS_REPLY].line;
        fixture.reject(
            "ingress reply before HC/2 reply",
            "invalid_forward_trace_order",
        );

        for (first, second) in [
            (SENT, INGRESS_REPLY),
            (RECEIVED, DECISION),
            (DECISION, OWNER_REPLY),
        ] {
            let mut fixture = Fixture::new();
            fixture.hop.events[first].line = fixture.hop.events[second].line;
            fixture.reject(
                &format!("stage {first} before stage {second}"),
                "invalid_forward_trace_order",
            );
        }
    }

    fn admission(reason: RouteRefusal, call_epoch: u64) -> HopEvent {
        HopEvent::AdmissionRefused { reason, call_epoch }
    }

    fn route(reason: RouteRefusal, call_epoch: u64, local_epoch: u64) -> HopEvent {
        HopEvent::RouteRefused {
            reason,
            call_epoch,
            outer_epoch: call_epoch,
            local_epoch: Some(local_epoch),
        }
    }

    #[test]
    fn plan027_b33_forwarded_owner_epoch_wait_is_bounded() {
        for count in [1, 6] {
            let mut fixture = Fixture::new();
            fixture.set_event_field(DECISION, "wait_count", json!(count));
            assert!(fixture.validate().is_ok());
        }
        for count in [0, 7] {
            let mut fixture = Fixture::new();
            fixture.set_event_field(DECISION, "wait_count", json!(count));
            fixture.reject("owner epoch wait count", "invalid_forward_route_decision");
        }
    }

    #[test]
    fn plan027_b32_fix5_checks_each_route_decision_guard() {
        for (call_epoch, local_epoch) in [(EPOCH + 1, EPOCH), (EPOCH, EPOCH + 1)] {
            let mut fixture = Fixture::new();
            fixture.hop.events[DECISION].record = HopEvent::PutEntered {
                call_epoch,
                local_epoch,
                wait_count: None,
            };
            fixture.reject(
                "PUT entered with another epoch",
                "invalid_forward_route_decision",
            );
        }

        for (case, event) in [
            (
                "admission call epoch",
                admission(RouteRefusal::OwnerDraining, EPOCH + 1),
            ),
            (
                "route reason at admission",
                admission(RouteRefusal::Expired, EPOCH),
            ),
            (
                "route call epoch",
                route(RouteRefusal::Expired, EPOCH + 1, EPOCH + 1),
            ),
            (
                "admission reason at routing",
                route(RouteRefusal::OwnerDraining, EPOCH, EPOCH),
            ),
            (
                "route epoch relation",
                route(RouteRefusal::Expired, EPOCH, EPOCH + 1),
            ),
        ] {
            let mut fixture = Fixture::new();
            fixture.refused(event);
            fixture.reject(case, "invalid_forward_route_decision");
        }
    }

    fn put_path() -> PutPath {
        let mut path: PutPath = serde_json::from_value(json!({
            "start_term":null, "start_epoch":null, "fence_refusal":null,
            "events":[], "refreshed":false, "proof_context":null,
        }))
        .unwrap();
        path.forwarded_epoch = Some(EPOCH);
        path
    }

    fn read_at(member_slot: u8, line: usize) -> OwnerRow {
        OwnerRow {
            member_slot,
            line,
            event: serde_json::from_value(json!({"stage":"entered"})).unwrap(),
        }
    }

    #[test]
    fn plan027_b32_fix5_checks_execution_order_on_the_owner() {
        for (line, case) in [
            (30, "PUT path at decision"),
            (50, "PUT path at owner reply"),
        ] {
            let mut fixture = Fixture::new();
            fixture.rows.put_path.push(row(WRITER, line, put_path()));
            fixture.reject(case, "invalid_forward_trace_order");
        }
        for redelivery in [false, true] {
            let mut fixture = Fixture::new();
            let reads = if redelivery {
                &mut fixture.rows.redelivery
            } else {
                &mut fixture.rows.owner
            };
            reads.push(read_at(WRITER, 30));
            fixture.reject(
                if redelivery {
                    "redelivery read at decision"
                } else {
                    "owner read at decision"
                },
                "invalid_forward_trace_order",
            );
        }
        let mut fixture = Fixture::new();
        fixture.rows.put_path.push(row(OTHER, 5, put_path()));
        fixture.rows.owner.push(read_at(OTHER, 5));
        assert!(
            fixture.validate().is_ok(),
            "line numbers from other members are incomparable"
        );

        let mut fixture = Fixture::new();
        fixture.rows.put_path.push(row(WRITER, 40, put_path()));
        fixture.rows.owner.push(read_at(WRITER, 40));
        assert!(matches!(
            fixture.validate(),
            Ok(ForwardDisposition::Put {
                reply_expired: false,
                waited: false,
            })
        ));
    }

    #[test]
    fn plan027_b32_fix5_checks_refusal_dispositions() {
        for (reason, event) in [
            (
                RouteRefusal::Expired,
                route(RouteRefusal::Expired, EPOCH, EPOCH),
            ),
            (
                RouteRefusal::OwnerDraining,
                admission(RouteRefusal::OwnerDraining, EPOCH),
            ),
        ] {
            let mut fixture = Fixture::new();
            fixture.refused(event);
            // Refusal must reach the caller, which separately rejects execution evidence.
            fixture.rows.put_path.push(row(WRITER, 30, put_path()));
            assert!(
                matches!(fixture.validate(), Ok(ForwardDisposition::Refused(actual)) if actual == reason)
            );
        }
    }

    #[test]
    fn plan027_b32_fix5_checks_reply_kinds_expiry_and_applied() {
        let mut fixture = Fixture::new();
        fixture.set_event_field(INGRESS_REPLY, "reply_expired", json!(false));
        assert!(matches!(
            fixture.validate(),
            Ok(ForwardDisposition::Put {
                reply_expired: false,
                waited: false,
            })
        ));
        fixture.set_event_field(INGRESS_REPLY, "kind", json!("refused"));
        fixture.reject("hop replies disagree", "forward_reply_mismatch");

        let mut fixture = Fixture::new();
        fixture.hop.events[DECISION].record = route(RouteRefusal::Expired, EPOCH, EPOCH);
        fixture.reject(
            "both hops report stored after refusal",
            "forward_reply_mismatch",
        );

        let mut fixture = Fixture::new();
        for kind in [json!("unexpected"), json!("refused")] {
            fixture.set_event_field(OWNER_REPLY, "kind", kind.clone());
            fixture.set_event_field(INGRESS_REPLY, "kind", kind);
            fixture.reject(
                "HC/2 reports applied without a stored hop reply",
                "forward_reply_mismatch",
            );
        }

        let mut fixture = Fixture::new();
        fixture.reply.record.applied = Some(false);
        fixture.reject("stored with applied=false", "forward_reply_mismatch");
        fixture.reply.record.applied = Some(true);
        fixture.reply.record.kind = ReplyKind::None;
        fixture.reject(
            "stored with a non-mutation HC/2 reply",
            "forward_reply_mismatch",
        );
        fixture.reply.record.kind = ReplyKind::Mutation;
        fixture.set_event_field(INGRESS_REPLY, "reply_expired", json!(true));
        fixture.reject(
            "expired reply still reports applied",
            "forward_reply_mismatch",
        );
        fixture.reply.record.applied = None;
        fixture.reject("expired reply has mutation kind", "forward_reply_mismatch");
        fixture.reply.record.kind = ReplyKind::None;
        fixture.reply.record.applied = Some(true);
        fixture.reject("expired reply has applied flag", "forward_reply_mismatch");
        fixture.reply.record.applied = None;
        assert!(matches!(
            fixture.validate(),
            Ok(ForwardDisposition::Put {
                reply_expired: true,
                waited: false,
            })
        ));

        fixture.refused(admission(RouteRefusal::OwnerDraining, EPOCH));
        fixture.reject("refused reply marked expired", "forward_reply_mismatch");
        fixture.set_event_field(INGRESS_REPLY, "reply_expired", json!(false));
        fixture.reply.record.kind = ReplyKind::Mutation;
        fixture.reject("refused reply has mutation kind", "forward_reply_mismatch");
        fixture.reply.record.kind = ReplyKind::None;
        fixture.reply.record.applied = Some(false);
        fixture.reject("refused reply has applied flag", "forward_reply_mismatch");
    }

    #[test]
    fn plan027_b32_fix5_checks_each_forwarded_put_path_field() {
        assert_eq!(validate_path(&put_path(), false), Ok(()));
        let replicated_path = || {
            let mut path = put_path();
            path.replication = Some(
                serde_json::from_value(json!({
                    "prefix":{"partition":PARTITION, "epoch":EPOCH, "version":1,
                              "previous":vec![0; 32], "digest":DIGEST},
                    "prior":null, "roles":{"owner":{"node":1, "generation":1},"backups":[]},
                    "configuration_index":2,
                }))
                .unwrap(),
            );
            path
        };
        assert_eq!(validate_path(&replicated_path(), false), Ok(()));
        for (case, change) in [
            (
                "direct route",
                (|p: &mut PutPath| p.direct_route_epoch = Some(EPOCH)) as fn(&mut PutPath),
            ),
            ("refresh", |p| p.refreshed = true),
            ("initial read context", |p| {
                p.first_read_context = Some("initial".to_owned())
            }),
            ("initial registration", |p| {
                p.initial_registration = Some(json!({}))
            }),
            ("observed initial", |p| p.observed_initial = true),
            ("replication epoch", |p| {
                p.replication.as_mut().unwrap().prefix.epoch += 1
            }),
        ] {
            let mut invalid = replicated_path();
            change(&mut invalid);
            assert_eq!(
                validate_path(&invalid, false),
                Err("invalid_forward_route"),
                "{case}"
            );
        }
    }
}
