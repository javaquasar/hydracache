//! Complete ingress validation and bounded owner-group execution of HC/2 batches.

use super::*;
use crate::imap_hc2_route::{BatchExecution, BatchState};
use crate::imap_value_decision::WriteOp;
use crate::imap_value_journal::hash;
use crate::imap_value_plane::{is_fenced_outcome, MAX_VALUE_BYTES};
use hydracache_client_hc2::wire::{BatchItemReceipt, BatchItemState, BatchRequest, RetryDirective};

pub(super) const MAX_ACTIVE_BATCHES: usize = 8;
const MAX_BATCH_ITEMS: usize = 256;
const MAX_OWNER_GROUPS: usize = 4;
const MAX_BATCH_REPLY_BYTES: usize = 4 * 1024 * 1024;
const MAX_BATCH_RUN_MS: u64 = 10_000;

pub(super) async fn dispatch(
    service: &Hc2ClientPlaneService,
    member: &DistributedMember,
    correlation: u64,
    meta: RequestMeta,
    identity: ClientIdentity,
    batch: BatchRequest,
) -> InvocationResponse {
    if let Err(error) = member
        .plane
        .authorize(identity.client_id(), identity.tenant())
    {
        return wire_error(
            map_client_error(error.code),
            "HC/2 batch scope is not admitted",
        );
    }
    let Ok(_permit) = member.bulk.try_acquire() else {
        return wire_error(
            StableErrorCode::StableErrorQuotaExceeded,
            "HC/2 batch concurrency bound exceeded",
        );
    };
    let requests = match normalize(batch, service.state.limits(), member.plane.ttl_configured()) {
        Ok(requests) if meta.idempotency_key.len() <= 128 => requests,
        Ok(_) => {
            return wire_error(
                StableErrorCode::StableErrorInvalidRequest,
                "batch identity exceeds its bound",
            )
        }
        Err((code, detail)) => return wire_error(code, detail),
    };
    let latest = unix_time_ms().saturating_add(MAX_BATCH_RUN_MS);
    let deadline = if meta.deadline_unix_ms == 0 {
        latest
    } else {
        latest.min(meta.deadline_unix_ms)
    };
    let token = scoped_identity(&meta.idempotency_key);
    let issued_epoch = token.as_deref().and_then(|token| token.split(':').nth(1));
    let parent = meta.idempotency_key.as_ref();
    let mut results = vec![None; requests.len()];
    let envelopes = requests
        .into_iter()
        .enumerate()
        .map(|(index, request)| {
            let read = matches!(request, ClientRequest::Get { .. });
            let mut envelope = ClientRequestEnvelope::new(correlation.to_string(), request)
                .with_deadline_ms(deadline);
            if !read && !parent.is_empty() {
                envelope =
                    envelope.with_idempotency_key(item_identity(parent, issued_epoch, index));
            }
            envelope
        })
        .collect();
    let (groups, unassigned) =
        match member
            .plane
            .group_batch(identity.client_id(), identity.tenant(), deadline, envelopes)
        {
            Ok(grouped) => grouped,
            Err(error) => {
                return wire_error(
                    map_client_error(error.code),
                    "HC/2 batch placement is unavailable",
                )
            }
        };
    for item in unassigned {
        results[item.index] = Some((
            item.partition,
            BatchExecution::not_applied(crate::imap_owner_read::unavailable()),
        ));
    }
    let mut executions = futures_util::stream::iter(groups)
        .map(|group| async move {
            let outcomes = member.plane.call_batch(&group).await;
            group.items.into_iter().zip(outcomes)
        })
        .buffer_unordered(MAX_OWNER_GROUPS);
    while let Some(group) = executions.next().await {
        for (item, execution) in group {
            results[item.index] = Some((item.partition, execution));
        }
    }
    let mut remaining = MAX_BATCH_REPLY_BYTES.saturating_sub(results.len() * 128);
    let topology_epoch = service.topology_epoch();
    let (items, receipts) = results
        .into_iter()
        .enumerate()
        .map(|(index, result)| {
            let (partition, execution) =
                result.expect("one result for each admitted batch operation");
            let (state, retry) = item_state(&execution, !parent.is_empty());
            let envelope = match execution.outcome {
                Ok(value) => ClientResponseEnvelope::ok(correlation.to_string(), value),
                Err(error) => ClientResponseEnvelope::error(correlation.to_string(), error),
            };
            let mut response = from_dispatch_response(envelope);
            let bytes = response.encoded_len() + 10;
            if matches!(response.result, Some(invocation_response::Result::Value(_)))
                && bytes > remaining
            {
                response = wire_error(
                    StableErrorCode::StableErrorQuotaExceeded,
                    "batch value reply exceeds its bound",
                );
            } else {
                remaining = remaining.saturating_sub(bytes);
            }
            if let Some(meta) = &mut response.meta {
                meta.retry = retry as i32;
                meta.topology_epoch = topology_epoch;
            }
            let receipt = BatchItemReceipt {
                item_id: index as u32 + 1,
                partition_id: partition.value(),
                state: state as i32,
                applied_epoch: execution.applied.map(|proof| proof.epoch.value()),
                applied_version: execution.applied.map(|proof| proof.version),
            };
            (response, receipt)
        })
        .unzip();
    wire_success(Some(invocation_response::Result::Batch(BatchResult {
        items,
        receipts,
    })))
}

fn item_state(execution: &BatchExecution, has_identity: bool) -> (BatchItemState, RetryDirective) {
    match execution.state {
        BatchState::Confirmed => (BatchItemState::Confirmed, RetryDirective::Never),
        BatchState::NotApplied => (
            BatchItemState::NotApplied,
            if execution
                .outcome
                .as_ref()
                .is_err_and(|error| error.retryable)
            {
                RetryDirective::SameConnection
            } else {
                RetryDirective::Never
            },
        ),
        BatchState::Unknown => (
            BatchItemState::OutcomeUnknown,
            if has_identity && !execution.outcome.as_ref().is_err_and(is_fenced_outcome) {
                RetryDirective::ReconnectIdempotent
            } else {
                RetryDirective::Never
            },
        ),
    }
}

fn normalize(
    batch: BatchRequest,
    limits: hydracache_client_transport_axum::ClientSurfaceLimits,
    ttl_configured: bool,
) -> Result<Vec<ClientRequest>, (StableErrorCode, &'static str)> {
    use StableErrorCode::*;
    if batch.items.is_empty()
        || batch.items.len() > limits.max_batch_entries.min(MAX_BATCH_ITEMS)
        || batch.encoded_len() > limits.max_batch_bytes
    {
        return Err((
            StableErrorQuotaExceeded,
            "batch exceeds its entry or byte bound",
        ));
    }
    batch
        .items
        .into_iter()
        .enumerate()
        .map(|(index, item)| {
            if item.item_id as usize != index + 1 {
                return Err((
                    StableErrorInvalidRequest,
                    "batch item IDs must match input order",
                ));
            }
            let operation = batch_operation(
                item.operation
                    .ok_or((StableErrorInvalidRequest, "batch operation is required"))?,
            );
            if !admitted_distributed_operation(&operation, ttl_configured) {
                return Err((
                    StableErrorUnsupported,
                    "batch item is outside the distributed profile",
                ));
            }
            let request = to_client_request(operation)
                .map_err(|detail| (StableErrorInvalidRequest, detail))?;
            let key = match &request {
                ClientRequest::Get { key, .. } => key,
                _ => {
                    let (_, key, write) = WriteOp::request(&request)
                        .ok_or((StableErrorUnsupported, "batch operation is unsupported"))?;
                    if !write.fits(limits.max_value_bytes.min(MAX_VALUE_BYTES)) {
                        return Err((
                            StableErrorQuotaExceeded,
                            "batch item exceeds the value bound",
                        ));
                    }
                    key
                }
            };
            if key.segments()[0].len() > 60 * 1024 {
                return Err((
                    StableErrorQuotaExceeded,
                    "batch item key exceeds the key bound",
                ));
            }
            Ok(request)
        })
        .collect()
}

fn item_identity(parent: &[u8], issued_epoch: Option<&str>, index: usize) -> String {
    let identity = hex(&hash(("hc2-imap-batch-v1", parent, index as u64)));
    match issued_epoch {
        Some(epoch) => format!("w10e:{epoch}:batch:{identity}"),
        None => format!("batch:{identity}"),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use hydracache_client_hc2::wire::{batch_item, BatchItem, GetRequest};

    #[test]
    fn whole_batch_pre_admission_rejects_duplicates_and_empty_operations() {
        let get = |item_id| BatchItem {
            item_id,
            operation: Some(batch_item::Operation::Get(GetRequest {
                key: Bytes::from_static(b"a"),
            })),
        };
        let admit = |items| normalize(BatchRequest { items }, Default::default(), false);
        assert!(admit(vec![get(1), get(2)]).is_ok());
        assert!(admit(vec![get(1), get(1)]).is_err());
        assert!(admit(vec![
            get(1),
            BatchItem {
                item_id: 2,
                operation: None
            }
        ])
        .is_err());
        assert!(admit(Vec::new()).is_err());
    }

    #[test]
    fn plan021_distributed_batch_rejects_legacy_cas_ttl_with_or_without_clock() {
        use hydracache_client_hc2::wire::{CompareAndSetRequest, PutRequest};

        for ttl_configured in [false, true] {
            let batch = |ttl_ms| BatchRequest {
                items: vec![
                    BatchItem {
                        item_id: 1,
                        operation: Some(batch_item::Operation::Put(PutRequest {
                            key: Bytes::from_static(b"first"),
                            value: Bytes::from_static(b"X"),
                            ttl_ms: 0,
                        })),
                    },
                    BatchItem {
                        item_id: 2,
                        operation: Some(batch_item::Operation::CompareAndSet(
                            CompareAndSetRequest {
                                key: Bytes::from_static(b"k"),
                                expected: Bytes::from_static(b"A"),
                                replacement: Bytes::from_static(b"B"),
                                ttl_ms,
                            },
                        )),
                    },
                ],
            };
            assert!(normalize(batch(0), Default::default(), ttl_configured).is_ok());
            let (code, detail) =
                normalize(batch(500), Default::default(), ttl_configured).unwrap_err();
            let response = wire_error(code, detail);
            assert!(response.result.is_none());
            let meta = response.meta.unwrap();
            assert_eq!(meta.error(), StableErrorCode::StableErrorUnsupported);
            assert_eq!(meta.retry(), RetryDirective::Never);
        }
    }

    #[test]
    fn replay_ids_are_stable_ordered_and_cannot_alias_public_tokens() {
        let id = item_identity(b"w10e:4:nonce", Some("4"), 0);
        assert_eq!(id, item_identity(b"w10e:4:nonce", Some("4"), 0));
        assert_ne!(id, item_identity(b"w10e:4:nonce", Some("4"), 1));
        assert_ne!(id, item_identity(b"w10e:4:other", Some("4"), 0));
        assert!(id.starts_with("w10e:4:batch:"));
        assert!(scoped_identity(id.as_bytes()).is_none());
        assert!(item_identity(b"opaque", None, 0).starts_with("batch:"));
    }

    #[test]
    fn m2_batch_preserves_terminal_certainty_after_epoch_marker_reclamation() {
        use hydracache_client_protocol::ClientErrorEnvelope;

        // After the new epoch is certified an old scoped ID may have no
        // marker left. A parent batch ID must not re-enable automatic retry.
        let error = ClientErrorEnvelope::new(
            ClientErrorCode::BackendUnavailable,
            false,
            "W10e outcome_unknown",
        );
        let execution = BatchExecution::from_error(error, false);
        let encoded = serde_json::to_vec(&execution).unwrap();
        let remote: BatchExecution = serde_json::from_slice(&encoded).unwrap();
        for result in [execution, remote] {
            assert_eq!(
                item_state(&result, true),
                (BatchItemState::OutcomeUnknown, RetryDirective::Never)
            );
            let response = from_dispatch_response(ClientResponseEnvelope::error(
                "reclaimed".to_owned(),
                result.outcome.unwrap_err(),
            ));
            assert_eq!(response.meta.unwrap().safe_detail, "request rejected");
        }
    }

    #[test]
    fn m2_batch_keeps_certainty_and_disables_retry_for_both_terminal_errors() {
        use crate::imap_value_plane::{DEDUP_EXPIRED_DETAIL, IDEMPOTENCY_CAPACITY_DETAIL};
        use hydracache_client_protocol::ClientErrorEnvelope;

        for (code, detail, expected) in [
            (
                ClientErrorCode::TenantQuota,
                IDEMPOTENCY_CAPACITY_DETAIL,
                BatchItemState::NotApplied,
            ),
            (
                ClientErrorCode::BackendUnavailable,
                DEDUP_EXPIRED_DETAIL,
                BatchItemState::OutcomeUnknown,
            ),
        ] {
            let error = ClientErrorEnvelope::new(code, false, detail);
            let execution = BatchExecution::from_error(error, false);
            assert!(execution.applied.is_none());
            assert_eq!(
                item_state(&execution, true),
                (expected, RetryDirective::Never)
            );
            let response = from_dispatch_response(ClientResponseEnvelope::error(
                "m2".to_owned(),
                execution.outcome.unwrap_err(),
            ));
            assert_eq!(response.meta.unwrap().safe_detail, detail);
        }

        let generic = BatchExecution::from_error(
            ClientErrorEnvelope::new(ClientErrorCode::BackendUnavailable, false, "unknown"),
            false,
        );
        assert_eq!(
            item_state(&generic, true),
            (
                BatchItemState::OutcomeUnknown,
                RetryDirective::ReconnectIdempotent
            )
        );
    }
}
