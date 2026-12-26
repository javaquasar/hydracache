//! Observe an HC/2 dispatch decision. Only the SDK can confirm receipt.
use std::io::Write;
use std::sync::OnceLock;

use super::{invocation_response, od7_invocation_identity, InvocationResponse};
use serde_json::{json, Value};

pub(crate) fn m3_writer_invocation() -> Option<(u64, u64)> {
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
