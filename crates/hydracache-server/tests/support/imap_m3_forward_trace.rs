//! Join one SDK invocation to one owner call without comparing process clocks.

use super::*;

const HOP_PREFIX: &str = "HYDRACACHE_M3_OWNER_CALL ";
const OWNER_CALL: &str = "owner_call ";

#[derive(Clone, Copy, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum ReplyKindAtHop {
    Stored,
    Refused,
    Unexpected,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq, PartialOrd, Ord)]
#[serde(rename_all = "snake_case")]
pub(super) enum RouteRefusal {
    Unauthorized,
    InvalidProtocol,
    PartitionUnroutable,
    SnapshotMissing,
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
            Self::OwnerEpochWaitExhausted => {
                outer == call && local.is_some_and(|epoch| epoch <= call)
            }
            Self::Expired => outer == call && local.is_some_and(|epoch| epoch <= call),
            _ => outer == call && local.is_some(),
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
    },
    Received {
        partition: u32,
        epoch: u64,
        value_sha256: [u8; 32],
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
    OwnerReply {
        kind: ReplyKindAtHop,
    },
    IngressReply {
        generation: u64,
        correlation: u64,
        kind: ReplyKindAtHop,
        #[serde(skip_serializing_if = "Option::is_none")]
        reply_expired: Option<bool>,
    },
}

pub(super) enum ForwardDisposition {
    Put { reply_expired: bool, waited: bool },
    Refused(RouteRefusal),
}

#[derive(Serialize)]
pub(super) struct ForwardHop {
    fingerprint: String,
    events: Vec<ServerRow<HopEvent>>,
}

#[derive(Default)]
struct PendingHop {
    invocation: InvocationRows,
    events: Vec<ServerRow<HopEvent>>,
}

#[derive(Default)]
pub(super) struct ForwardTraces(BTreeMap<String, PendingHop>);

impl ForwardTraces {
    pub(super) fn parse(
        &mut self,
        member_slot: u8,
        line: usize,
        text: &str,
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
            HOP_PREFIX => pending.events.push(ServerRow {
                member_slot,
                line,
                record: serde_json::from_str(payload).map_err(|_| invalid)?,
            }),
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

    fn bind_one(
        records: &mut OwnerRecords,
        fingerprint: &str,
        mut pending: PendingHop,
    ) -> Result<(), &'static str> {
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

impl ForwardHop {
    pub(super) fn received_at(&self) -> Option<(u8, usize)> {
        self.events.iter().find_map(|row| {
            matches!(row.record, HopEvent::Received { .. }).then_some((row.member_slot, row.line))
        })
    }

    pub(super) fn route_was_refused(&self) -> bool {
        self.events.iter().any(|row| {
            matches!(
                row.record,
                HopEvent::RouteRefused { .. } | HopEvent::AdmissionRefused { .. }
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
        let unique = |matches: fn(&HopEvent) -> bool, missing| {
            let mut matching = self.events.iter().filter(|row| matches(&row.record));
            let row = matching.next().ok_or(missing)?;
            if matching.next().is_some() {
                return Err("repeated_forward_hop");
            }
            Ok(row)
        };
        let sent = unique(
            |event| matches!(event, HopEvent::Sent { .. }),
            "missing_forward_send",
        )?;
        let received = unique(
            |event| matches!(event, HopEvent::Received { .. }),
            "missing_forward_receive",
        )?;
        let mut decisions = self.events.iter().filter(|row| {
            matches!(
                row.record,
                HopEvent::PutEntered { .. }
                    | HopEvent::RouteRefused { .. }
                    | HopEvent::AdmissionRefused { .. }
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
        let result = unique(
            |event| matches!(event, HopEvent::OwnerReply { .. }),
            "missing_forward_owner_reply",
        )?;
        let returned = unique(
            |event| matches!(event, HopEvent::IngressReply { .. }),
            "missing_forward_ingress_reply",
        )?;
        let HopEvent::Sent {
            generation,
            correlation,
            partition,
            epoch,
            value_sha256,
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
        } = returned.record
        else {
            unreachable!()
        };
        let ingress = writer_ingress(attempt.writer_slot, true);
        if generation != writer_generation(attempt.writer_slot)
            || (returned_generation, returned_correlation) != (generation, correlation)
            || sent.member_slot != ingress
            || returned.member_slot != ingress
            || received.member_slot != attempt.writer_slot
            || decision.member_slot != attempt.writer_slot
            || result.member_slot != attempt.writer_slot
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
        let (refusal, waited) = match decision.record {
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
                && reason.valid_epochs(call_epoch, outer_epoch, local_epoch) =>
            {
                (Some(reason), false)
            }
            _ => return Err("invalid_forward_route_decision"),
        };
        if refusal.is_none()
            && (rows.put_path.iter().any(|path| {
                path.member_slot == attempt.writer_slot
                    && !(decision.line < path.line && path.line < result.line)
            }) || rows
                .owner
                .iter()
                .chain(&rows.redelivery)
                .any(|row| row.member_slot == attempt.writer_slot && row.line <= decision.line))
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
