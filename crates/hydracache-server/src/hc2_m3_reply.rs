//! Observe an HC/2 dispatch decision. Only the SDK can confirm receipt.
use std::fmt;
use std::io::Write;
use std::sync::OnceLock;

use super::{invocation_response, od7_invocation_identity, InvocationResponse};
use hydracache_client_protocol::ClientResponse;
use hydracache_client_transport_axum::ClientBackendOutcome;
use serde_json::{json, Value};

pub(crate) fn m3_writer_invocation() -> Option<(u64, u64)> {
    #[cfg(test)]
    if INGRESS_REPLY_DELAY.try_with(|_| ()).is_ok() {
        return Some((75101, 7));
    }
    static ENABLED: OnceLock<bool> = OnceLock::new();
    let id = od7_invocation_identity()?;
    // The clean fixture reserves these generations for its overlapping writers.
    if !matches!(id.0, 75101 | 75102)
        || !*ENABLED.get_or_init(|| {
            std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref() == Ok("1")
                && std::env::var("HYDRACACHE_M3_WRITERS")
                    .ok()
                    .and_then(|v| v.parse::<u8>().ok())
                    .is_some_and(|n| (1..=2).contains(&n))
        })
    {
        return None;
    }
    Some(id)
}

pub(crate) fn forward_writers() -> bool {
    static ENABLED: OnceLock<bool> = OnceLock::new();
    *ENABLED.get_or_init(|| {
        std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref() == Ok("1")
            && std::env::var("HYDRACACHE_M3_FORWARD_WRITERS").as_deref() == Ok("1")
            && matches!(
                std::env::var("HYDRACACHE_M3_WRITERS").as_deref(),
                Ok("1" | "2")
            )
    })
}

#[derive(Clone, Copy)]
pub(crate) struct OwnerFingerprint(pub(crate) [u8; 32]);

impl fmt::Display for OwnerFingerprint {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        for byte in self.0 {
            write!(f, "{byte:02x}")?;
        }
        Ok(())
    }
}

impl OwnerFingerprint {
    pub(crate) fn record(self, payload: Value) {
        #[cfg(test)]
        if payload["stage"] == "ingress_reply" {
            use std::future::Future;
            use std::task::{Context, Waker};
            let _ = INGRESS_REPLY_DELAY.try_with(|delay| {
                // Advance the paused clock before the diagnostic sink returns.
                // The first poll advances time and then yields.
                let _ = std::pin::pin!(tokio::time::advance(*delay))
                    .poll(&mut Context::from_waker(Waker::noop()));
            });
        }
        #[cfg(test)]
        if OWNER_CALL_ROWS
            .try_with(|rows| rows.borrow_mut().push((self.0, payload.clone())))
            .is_ok()
        {
            return;
        }
        let _ = writeln!(
            std::io::stderr().lock(),
            "HYDRACACHE_M3_OWNER_CALL {self} {payload}"
        );
    }
}

tokio::task_local! {
    pub(crate) static ACCEPTED_OWNER_CALL: OwnerFingerprint;
    pub(crate) static REFRESHED_LOCAL_PUT: OwnerFingerprint;
    pub(crate) static OWNER_PUT_VIEW: (hydracache::ClusterEpoch, u8);
}

pub(crate) fn record_admission_refusal(epoch: hydracache::ClusterEpoch, reason: &'static str) {
    let _ = ACCEPTED_OWNER_CALL.try_with(|id| {
        id.record(json!({
            "stage": "admission_refused", "reason": reason, "call_epoch": epoch.value(),
        }));
    });
}

#[cfg(test)]
tokio::task_local! {
    pub(crate) static OWNER_CALL_ROWS: std::cell::RefCell<Vec<([u8; 32], Value)>>;
    pub(crate) static INGRESS_REPLY_DELAY: std::time::Duration;
}

pub(crate) enum OwnerTraceId {
    Direct(u64, u64),
    Forwarded(OwnerFingerprint),
}

impl fmt::Display for OwnerTraceId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Direct(generation, correlation) => write!(f, "{generation} {correlation}"),
            Self::Forwarded(fingerprint) => write!(f, "owner_call {fingerprint}"),
        }
    }
}

pub(crate) fn owner_trace_id() -> Option<OwnerTraceId> {
    if let Ok(fingerprint) = ACCEPTED_OWNER_CALL.try_with(|fingerprint| *fingerprint) {
        return Some(OwnerTraceId::Forwarded(fingerprint));
    }
    m3_writer_invocation()
        .map(|(generation, correlation)| OwnerTraceId::Direct(generation, correlation))
}

pub(crate) fn owner_reply_kind(outcome: &ClientBackendOutcome) -> &'static str {
    match outcome {
        Ok(ClientResponse::Stored) => "stored",
        Err(_) => "refused",
        Ok(_) => "unexpected",
    }
}

fn fields(response: Option<&InvocationResponse>) -> Value {
    let meta = response.and_then(|r| r.meta.as_ref());
    let (kind, applied) = match response.map(|r| r.result.as_ref()) {
        Some(Some(invocation_response::Result::Mutation(result))) => {
            ("mutation", Some(result.applied))
        }
        Some(Some(_)) => ("unexpected", None),
        Some(None) => ("none", None),
        None => ("cancelled", None),
    };
    json!({"error":meta.map(|m|m.error), "retry":meta.map(|m|m.retry),
        "kind":kind,"applied":applied, "cancelled":response.is_none()})
}

pub(super) struct Reply(Option<(u64, u64)>);

impl Reply {
    pub(super) fn begin(put: bool) -> Option<Self> {
        if !put {
            return None;
        }
        Some(Self(Some(m3_writer_invocation()?)))
    }

    fn emit(&mut self, response: Option<&InvocationResponse>) {
        if let Some((generation, correlation)) = self.0.take() {
            let _ = writeln!(
                std::io::stderr().lock(),
                "HYDRACACHE_M3_REPLY {generation} {correlation} {}",
                fields(response)
            );
        }
    }

    pub(super) fn finish(mut self, response: Option<&InvocationResponse>) {
        self.emit(response);
    }
}

impl Drop for Reply {
    fn drop(&mut self) {
        self.emit(None);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::hc2::{wire_error, wire_success, MutationResult, StableErrorCode};
    use hydracache_client_hc2::wire::RetryDirective;

    #[tokio::test]
    async fn plan027_b32_owner_trace_uses_the_scoped_owner_fingerprint() {
        assert!(owner_trace_id().is_none());
        ACCEPTED_OWNER_CALL
            .scope(OwnerFingerprint([0xab; 32]), async {
                tokio::task::yield_now().await;
                assert_eq!(
                    owner_trace_id().unwrap().to_string(),
                    format!("owner_call {}", "ab".repeat(32))
                );
                assert!(m3_writer_invocation().is_none());
            })
            .await;
        assert!(owner_trace_id().is_none());
    }

    #[test]
    fn plan012_dispatch_keeps_refusal_distinct_from_cancellation() {
        let code = StableErrorCode::StableErrorUnavailable;
        let error = wire_error(code, "detail omitted");
        assert_eq!(
            fields(Some(&error)),
            json!({"error":code as i32,"retry":RetryDirective::Never as i32,"kind":"none","applied":null,"cancelled":false})
        );
        assert_eq!(
            fields(None),
            json!({"error":null,"retry":null,"kind":"cancelled","applied":null,"cancelled":true})
        );
        let value = wire_success(Some(invocation_response::Result::Value(Default::default())));
        assert_eq!(fields(Some(&value))["kind"], "unexpected");
        for applied in [true, false] {
            let response = wire_success(Some(invocation_response::Result::Mutation(
                MutationResult { applied },
            )));
            assert_eq!(
                fields(Some(&response)),
                json!({"error":StableErrorCode::StableErrorUnspecified as i32,"retry":RetryDirective::Never as i32,"kind":"mutation","applied":applied,"cancelled":false})
            );
        }
    }
}
