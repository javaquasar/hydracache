//! OD-7 sidecars join the phase ledger to the plan and an immutable run ID.
use std::path::Path;

use super::measurement::{Mode, Phase};
use super::schedule::CellPlan;
use serde::Serialize;

pub(super) fn write_identity(output: &Path) {
    let nonce = crate::test_root("od7-evidence");
    let registered = std::env::var("HYDRACACHE_OD7_EVIDENCE_RUN_ID").ok();
    let id = registered.unwrap_or_else(|| crate::sha256_hex(nonce.to_string_lossy().as_bytes()));
    assert!(
        id.len() == 64
            && id
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    );
    super::save_sidecar(
        output.join("h34-identity.json"),
        &serde_json::json!({
            "schema_version": 1, "run_id": id,
        }),
    );
}

pub(super) fn save_bound_phase(
    output: &Path,
    name: &str,
    plan: &CellPlan<'_>,
    mode: Mode,
    in_flight_limit: usize,
    result: &Phase,
) {
    let identity: serde_json::Value =
        serde_json::from_slice(&std::fs::read(output.join("h34-identity.json")).unwrap()).unwrap();
    let mode = match mode {
        Mode::Closed => serde_json::json!({"kind": "closed"}),
        Mode::Paced { rate } => serde_json::json!({"kind": "paced", "rate": rate}),
    };
    #[derive(Serialize)]
    struct BoundPhase<'a> {
        schema_version: u32,
        run_id: &'a serde_json::Value,
        plan_sha256: String,
        mode: serde_json::Value,
        in_flight_limit: usize,
        ledger: &'a Phase,
    }
    super::save_sidecar(
        output.join(format!("{name}-ledger.json")),
        &BoundPhase {
            schema_version: 1,
            run_id: &identity["run_id"],
            plan_sha256: plan.digest(),
            mode,
            in_flight_limit,
            ledger: result,
        },
    );
}
