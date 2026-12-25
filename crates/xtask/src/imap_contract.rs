use serde::de::DeserializeOwned;
use serde::Deserialize;
use std::collections::{BTreeMap, BTreeSet};
use std::error::Error;
use std::fs;
use std::path::{Path, PathBuf};

const RELEASE: &str = "0.75";
const SURFACES: [&str; 5] = ["resp", "hc1", "hc2-rust", "hc2-java", "hazelcast-facade"];
const REQUIRED_OPERATION_RETRY_CLASSES: [(&str, &str); 40] = [
    ("get", "safe_read"),
    ("put", "same_identity_only_after_admission"),
    ("delete", "same_identity_only_after_admission"),
    ("conditional_replace", "same_identity_only_after_admission"),
    ("conditional_remove", "same_identity_only_after_admission"),
    ("contains_key", "safe_read"),
    ("put_if_absent", "same_identity_only_after_admission"),
    ("replace_if_present", "same_identity_only_after_admission"),
    ("get_and_remove", "same_identity_only_after_admission"),
    ("get_and_put", "same_identity_only_after_admission"),
    ("get_all", "safe_read"),
    ("put_all_detailed", "per_item_same_identity_only"),
    ("remove_all_detailed", "per_item_same_identity_only"),
    ("set_ttl", "same_identity_only_after_admission"),
    ("remaining_ttl", "safe_read"),
    ("entry_listener", "repair_then_resubscribe"),
    ("size", "safe_snapshot_read"),
    ("is_empty", "safe_snapshot_read"),
    ("contains_value_bounded", "resume_same_snapshot_or_restart"),
    ("clear_detailed", "per_partition_same_identity_only"),
    ("destroy", "same_generation_identity_only"),
    ("evict", "same_identity_only_after_admission"),
    ("evict_all_detailed", "per_partition_same_identity_only"),
    ("key_set_page", "resume_same_snapshot_or_restart"),
    ("values_page", "resume_same_snapshot_or_restart"),
    ("entry_set_page", "resume_same_snapshot_or_restart"),
    ("get_or_default", "safe_read"),
    ("contains_entry", "safe_read"),
    ("set", "same_identity_only_after_admission"),
    ("get_entry_view", "safe_read"),
    ("try_put", "same_retained_identity_only"),
    ("try_remove", "same_retained_identity_only"),
    ("replace_all_detailed", "same_retained_identity_only"),
    ("remove_entry_listener", "same_registration_generation_only"),
    ("capability_descriptor", "safe_local_read"),
    ("replace_if_version", "same_retained_identity_only"),
    ("remove_if_version", "same_retained_identity_only"),
    ("set_ttl_if_version", "same_retained_identity_only"),
    ("query_operation_outcome", "safe_local_read"),
    ("local_statistics", "safe_local_read"),
];

pub(crate) fn required_operations() -> [&'static str; 40] {
    REQUIRED_OPERATION_RETRY_CLASSES.map(|(id, _)| id)
}

const RETRY_RULES: [(&str, bool, &str, &str, &str); 4] = [
    (
        "pre_admission_failure",
        false,
        "no; the request is proven not applied",
        "a new or existing identity may be used after correcting the admission failure",
        "original admission error",
    ),
    (
        "ambiguous_with_retained_identity",
        true,
        "yes until the retained outcome is found",
        "query or retry the exact operation with the same tenant namespace operation and request identity",
        "outcome_unknown if certainty cannot be restored before the deadline",
    ),
    (
        "ambiguous_without_identity",
        false,
        "yes and cannot be converted into success",
        "automatic mutation retry is forbidden; reconcile with an authoritative read",
        "outcome_unknown",
    ),
    (
        "dedup_evicted",
        true,
        "yes because absence of a bounded dedup record is not proof of non-application",
        "automatic mutation retry is forbidden; reconcile explicitly",
        "outcome_unknown_dedup_expired",
    ),
];

const MUTATION_RETRY_BOUNDARIES: [(&str, &str, &str); 10] = [
    (
        "received",
        "safe with a new identity because admission has not occurred",
        "not_applied",
    ),
    (
        "admitted",
        "same identity only",
        "outcome_unknown until retained dedup record is queried",
    ),
    (
        "routed",
        "refresh topology and retry the same identity",
        "not_applied or deduplicated outcome",
    ),
    (
        "owner_decided",
        "same identity only; never compose another mutation",
        "outcome_unknown",
    ),
    ("owner_applied", "same identity only", "outcome_unknown"),
    (
        "visible_owner",
        "same identity only",
        "outcome_unknown; visibility is not acknowledgement",
    ),
    (
        "replica_proved",
        "same identity only",
        "outcome_unknown until acknowledgement record is proven",
    ),
    (
        "acknowledged",
        "same identity returns retained outcome",
        "applied_acknowledged_response_not_yet_proven",
    ),
    (
        "responded",
        "not required; duplicate same identity returns the same outcome",
        "success_with_response",
    ),
    (
        "outcome_unknown",
        "only query or retry with a still-retained identity",
        "explicit_outcome_unknown",
    ),
];
const FAILURE_SCENARIOS: [&str; 9] = [
    "ready_owner",
    "stale_proxy",
    "missing_required_backup",
    "isolated_old_owner",
    "quorum_loss",
    "promotion",
    "repair",
    "full_member_restart",
    "whole_cluster_loss",
];
const RPO_PROFILES: [&str; 2] = ["in_memory", "durable"];
const RPO_FAULTS: [&str; 3] = [
    "owner_loss",
    "owner_plus_backup_loss",
    "whole_cluster_restart",
];
const REQUIRED_BOUNDS: [&str; 11] = [
    "request_entries",
    "request_bytes",
    "response_bytes",
    "key_bytes",
    "value_bytes",
    "listener_queue_events",
    "history_events",
    "dedup_entries_per_tenant",
    "scan_page_items",
    "scan_entries_per_request",
    "bulk_mutation_entries",
];
const REQUIRED_THREATS: [&str; 8] = [
    "tenant_substitution",
    "replay",
    "false_backup_ack",
    "redirect_loop",
    "stale_generation",
    "trust_rotation",
    "audit_redaction",
    "hostile_bounded_decode",
];

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct StatusContract {
    release: String,
    contract_version: u32,
    status: String,
    w0_disposition: String,
    production_capability: String,
    safe_foundation: SafeFoundationStatus,
    blocked_by_074: Vec<BlockedDependency>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct SafeFoundationStatus {
    phase: String,
    implemented: Vec<String>,
    deferred: Vec<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct BlockedDependency {
    id: String,
    required_artifact: String,
    reason: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct OperationContract {
    release: String,
    contract_version: u32,
    status: String,
    result_outcomes: Vec<String>,
    errors: Vec<ErrorContract>,
    ttl_directives: Vec<TtlContract>,
    operations: Vec<Operation>,
    api_extensions: ApiExtensions,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ApiExtensions {
    deadline_outcomes: Vec<String>,
    deadline_clock: String,
    mutation_identity: String,
    retry_after_admission: String,
    replacement_mode: String,
    entry_view_fields: Vec<String>,
    production_enabled: bool,
    interface_features: Vec<InterfaceFeature>,
    unsupported_families: Vec<String>,
    local_service: LocalServiceContract,
    local_lifecycle: LocalLifecycleContract,
    release_preparation: ReleasePreparationContract,
    cluster_integration: ClusterIntegrationContract,
    runtime_evolution: ClusterIntegrationContract,
    cluster_evolution: ClusterIntegrationContract,
    bounded_evolution: ClusterIntegrationContract,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ClusterIntegrationContract {
    scope: String,
    properties: BTreeMap<String, String>,
    test_ids: Vec<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ReleasePreparationContract {
    cluster_value_owner: String,
    replication: String,
    coordinator: String,
    map_wide: String,
    transfer: String,
    registry: String,
    capabilities: String,
    ci: String,
    migration: String,
    comparison: String,
    admission: String,
    test_ids: Vec<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct LocalLifecycleContract {
    retirement_scope: Vec<String>,
    retired_retry: String,
    pending_retirement: String,
    accounting_scope: String,
    resource_owners: Vec<String>,
    admission: String,
    listener_repair: String,
    repair_bounds: String,
    version_bulk: String,
    batch_outcomes: String,
    expiry_work: String,
    expired_visibility: String,
    checkpoint: String,
    qualification: String,
    test_ids: Vec<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct LocalServiceContract {
    value_owner: String,
    outcome_owner: String,
    version_scope: Vec<String>,
    query_outcomes: Vec<String>,
    missing_outcome: String,
    listener_kinds: Vec<String>,
    include_value: String,
    stream_buffer_pages: u32,
    stream_terminal: String,
    statistics_scope: String,
    differential_observations: Vec<String>,
    test_ids: Vec<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct InterfaceFeature {
    id: String,
    cancellation: String,
    test_ids: Vec<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ErrorContract {
    id: String,
    retry_class: String,
    certainty: String,
    test_id: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct TtlContract {
    id: String,
    zero_duration_allowed: bool,
    semantics: String,
    test_id: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Operation {
    id: String,
    disposition: String,
    outcomes: Vec<String>,
    errors: Vec<String>,
    ttl_policy: Vec<String>,
    retry_class: String,
    bound_ids: Vec<String>,
    test_ids: Vec<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct BoundsContract {
    release: String,
    contract_version: u32,
    status: String,
    bounds: Vec<Bound>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Bound {
    id: String,
    unit: String,
    minimum: u64,
    maximum: u64,
    enforcement: String,
    error: String,
    test_id: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct SurfaceContract {
    release: String,
    contract_version: u32,
    status: String,
    surfaces: Vec<Surface>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Surface {
    id: String,
    backend: String,
    key_codec: String,
    value_codec: String,
    ttl_mapping: String,
    response_projection: String,
    event_projection: String,
    cells: Vec<SurfaceCell>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct SurfaceCell {
    operation: String,
    disposition: String,
    unsupported_error: Option<String>,
    test_id: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct MutationContract {
    release: String,
    contract_version: u32,
    status: String,
    stages: Vec<MutationStage>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct MutationStage {
    id: String,
    reads_may_observe: bool,
    client_retry: String,
    failure_outcome: String,
    promoted_owner_proof_id: String,
    test_id: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct RetryContract {
    release: String,
    contract_version: u32,
    status: String,
    dedup_bound_id: String,
    rules: Vec<RetryRule>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct RetryRule {
    id: String,
    idempotency_identity_required: bool,
    ambiguous_outcome: String,
    retry: String,
    terminal_error: String,
    proof_id: String,
    test_id: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct FailureContract {
    release: String,
    contract_version: u32,
    status: String,
    cells: Vec<FailureCell>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct FailureCell {
    scenario: String,
    read_availability: String,
    write_availability: String,
    certainty: String,
    consistency: String,
    retry: String,
    readiness: String,
    proof_id: String,
    test_id: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct RpoRtoContract {
    release: String,
    contract_version: u32,
    status: String,
    cells: Vec<RpoRtoCell>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct RpoRtoCell {
    profile: String,
    fault: String,
    support: String,
    rpo: String,
    rto_class: String,
    proof_id: String,
    test_id: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct SecurityContract {
    release: String,
    contract_version: u32,
    status: String,
    threats: Vec<Threat>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Threat {
    id: String,
    asset: String,
    boundary: String,
    mitigation: String,
    failure: String,
    bound_or_proof: String,
    test_id: String,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct CanonicalKeyContract {
    release: String,
    contract_version: u32,
    status: String,
    codec_id: String,
    production_wire_identity: String,
    production_partition_hash: String,
    vectors: Vec<CanonicalKeyVector>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct CanonicalKeyVector {
    id: String,
    tenant: String,
    namespace: String,
    namespace_generation: u64,
    key_hex: String,
    encoded_hex: String,
    test_ids: Vec<String>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct TestRegistry {
    release: String,
    contract_version: u32,
    status: String,
    mappings: Vec<TestMapping>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct TestMapping {
    id_prefix: String,
    path: String,
    test: String,
}

pub fn run(args: Vec<String>) -> Result<(), Box<dyn Error>> {
    let release = parse_release(&args)?;
    let root = crate::doc_check::find_repo_root()?;
    let problems = check_at_root(&root, &release)?;
    if problems.is_empty() {
        println!("imap-contract-check {release}: OK (provisional W0 foundation)");
        return Ok(());
    }
    for problem in &problems {
        eprintln!("imap-contract-check {release}: {problem}");
    }
    Err(format!("imap-contract-check found {} problem(s)", problems.len()).into())
}

fn parse_release(args: &[String]) -> Result<String, Box<dyn Error>> {
    let mut release = None;
    let mut index = 0;
    while index < args.len() {
        match args[index].as_str() {
            "--release" => {
                index += 1;
                release = Some(
                    args.get(index)
                        .ok_or("imap-contract-check requires a value after --release")?
                        .clone(),
                );
            }
            other => return Err(format!("unknown imap-contract-check argument: {other}").into()),
        }
        index += 1;
    }
    let release = release.ok_or("imap-contract-check requires --release 0.75")?;
    if release != RELEASE {
        return Err(
            format!("imap-contract-check currently supports only release {RELEASE}").into(),
        );
    }
    Ok(release)
}

pub fn check_at_root(root: &Path, release: &str) -> Result<Vec<String>, Box<dyn Error>> {
    if release != RELEASE {
        return Ok(vec![format!(
            "unsupported release {release}; expected {RELEASE}"
        )]);
    }
    let dir = root.join("docs/testing/imap/0.75");
    let mut problems = check_contract_dir(&dir)?;
    let registry: TestRegistry = load(&dir, "test-registry.json")?;
    validate_registry_sources(root, &registry, &mut problems);
    Ok(problems)
}

pub fn check_contract_dir(dir: &Path) -> Result<Vec<String>, Box<dyn Error>> {
    let status: StatusContract = load(dir, "status.json")?;
    let operations: OperationContract = load(dir, "operation-contract.json")?;
    let bounds: BoundsContract = load(dir, "resource-bounds.json")?;
    let surfaces: SurfaceContract = load(dir, "surface-equivalence.json")?;
    let mutation: MutationContract = load(dir, "mutation-stages.json")?;
    let retry: RetryContract = load(dir, "retry-idempotency.json")?;
    let failure: FailureContract = load(dir, "failure-consistency-matrix.json")?;
    let rpo_rto: RpoRtoContract = load(dir, "rpo-rto-contract.json")?;
    let security: SecurityContract = load(dir, "security-contract.json")?;
    let canonical_key: CanonicalKeyContract = load(dir, "canonical-key-vectors.json")?;
    let test_registry: TestRegistry = load(dir, "test-registry.json")?;

    let mut problems = Vec::new();
    validate_headers(
        [
            (
                "status.json",
                &status.release,
                status.contract_version,
                &status.status,
            ),
            (
                "operation-contract.json",
                &operations.release,
                operations.contract_version,
                &operations.status,
            ),
            (
                "resource-bounds.json",
                &bounds.release,
                bounds.contract_version,
                &bounds.status,
            ),
            (
                "surface-equivalence.json",
                &surfaces.release,
                surfaces.contract_version,
                &surfaces.status,
            ),
            (
                "mutation-stages.json",
                &mutation.release,
                mutation.contract_version,
                &mutation.status,
            ),
            (
                "retry-idempotency.json",
                &retry.release,
                retry.contract_version,
                &retry.status,
            ),
            (
                "failure-consistency-matrix.json",
                &failure.release,
                failure.contract_version,
                &failure.status,
            ),
            (
                "rpo-rto-contract.json",
                &rpo_rto.release,
                rpo_rto.contract_version,
                &rpo_rto.status,
            ),
            (
                "security-contract.json",
                &security.release,
                security.contract_version,
                &security.status,
            ),
            (
                "canonical-key-vectors.json",
                &canonical_key.release,
                canonical_key.contract_version,
                &canonical_key.status,
            ),
            (
                "test-registry.json",
                &test_registry.release,
                test_registry.contract_version,
                &test_registry.status,
            ),
        ],
        &mut problems,
    );

    if status.w0_disposition != "open" {
        problems.push("status.json must keep w0_disposition=open until compatibility decisions and production evidence are admitted".into());
    }
    if status.production_capability != "disabled_fail_closed" {
        problems.push("status.json must keep production_capability=disabled_fail_closed".into());
    }
    if status.safe_foundation.phase != "scaffolded_not_admitted" {
        problems
            .push("status.json safe_foundation.phase must remain scaffolded_not_admitted".into());
    }
    let implemented = status
        .safe_foundation
        .implemented
        .iter()
        .map(String::as_str)
        .collect::<BTreeSet<_>>();
    for required in [
        "provisional_w0_contracts",
        "reference_mutation_model",
        "linearizability_oracle",
        "deterministic_fault_scenarios",
        "java_semantic_harness",
        "executable_authority_model_receipts",
        "evidence_schema_validation",
        "value_plane_threat_model",
        "fairness_namespace_reference_models",
        "extended_java_semantic_harness",
        "provisional_backend_interfaces",
        "hazelcast_source_provenance",
        "distributed_value_plane_simulator",
        "executable_security_guards",
        "complete_foundation_receipt_generation",
        "cross_language_reference_key_codec",
        "local_distributed_correctness_gate",
        "seeded_stateful_chaos_campaign",
        "bounded_replica_ack_tracker",
        "resumable_partition_transfer_model",
        "cluster_listener_watermark_model",
        "partition_grouped_bulk_retry_model",
        "complete_namespace_lifecycle_model",
        "composite_authority_explorer_and_shrinker",
        "cross_surface_reference_projection",
        "component_proof_receipts",
        "stateful_java_semantic_foundation",
        "contract_test_traceability",
        "abstract_durable_recovery_model",
        "dedup_lifecycle_model",
        "multi_subscriber_listener_model",
        "bulk_deadline_cancellation_model",
        "transfer_crash_matrix",
        "expanded_composite_interleavings",
        "seeded_java_property_harness",
        "new_code_coverage_ratchet",
        "extended_component_receipts",
        "exact_resource_cleanup_ledger",
        "test_only_loopback_fault_transport",
        "bounded_collection_and_lifecycle_api",
        "extended_point_and_timed_api",
        "explicit_replacement_api",
        "listener_removal_api",
        "rust_async_facade",
        "java_async_facade",
        "cursor_iterator_adapters",
        "capability_descriptor",
        "unified_local_imap_service",
        "generation_scoped_version_conditionals",
        "public_retained_outcome_query",
        "demand_bounded_streams",
        "rich_listener_lifecycle",
        "typed_cross_language_errors",
        "local_statistics_snapshot",
        "cross_language_execution_differential",
        "safe_outcome_retirement",
        "aggregate_payload_budgets",
        "atomic_listener_resynchronization",
        "version_conditional_bulk_api",
        "bounded_batch_outcome_query",
        "incremental_expiry_cleanup",
        "runtime_service_checkpoint_restore",
        "bounded_batch_entry_views",
        "concurrent_cross_language_qualification",
        "testkit_service_cluster_bridge",
        "runtime_replica_state_transfer",
        "authenticated_service_registry",
        "capability_drift_audit",
        "imap_ci_matrix",
        "migration_dry_run",
        "comparison_policy_validation",
        "release_admission_validation",
        "cluster_registry_backend",
        "authenticated_member_invocation",
        "cluster_subscription_coordinator",
        "runtime_online_transfer",
        "cluster_partition_admission",
        "actual_cluster_history_chaos",
        "cluster_health_and_drain",
        "unified_semantic_compatibility",
        "cluster_helper_futures",
        "capacity_aware_read_and_helper_retry",
        "read_only_helper_progress",
        "authenticated_transfer_controls",
        "extended_concurrent_histories",
        "bounded_proof_process_lifecycle",
        "exact_artifact_extended_receipts",
    ] {
        if !implemented.contains(required) {
            problems.push(format!(
                "status.json safe foundation is missing implemented slice {required}"
            ));
        }
    }
    if status.safe_foundation.deferred.is_empty() {
        problems.push("status.json safe foundation must retain deferred work".into());
    }
    if status.blocked_by_074.is_empty() {
        problems
            .push("status.json must name remaining predecessor integration dependencies".into());
    }
    for blocked in &status.blocked_by_074 {
        require_text("blocked dependency id", &blocked.id, &mut problems);
        require_text(
            "blocked dependency artifact",
            &blocked.required_artifact,
            &mut problems,
        );
        require_text("blocked dependency reason", &blocked.reason, &mut problems);
    }

    let bound_ids = validate_bounds(&bounds, &mut problems);
    let operation_ids = validate_operations(&operations, &bound_ids, &mut problems);
    validate_surfaces(&surfaces, &operation_ids, &mut problems);
    validate_mutation(&mutation, &mut problems);
    validate_retry(&retry, &bound_ids, &mut problems);
    validate_failure(&failure, &mut problems);
    validate_rpo_rto(&rpo_rto, &mut problems);
    validate_security(&security, &mut problems);
    validate_canonical_key(&canonical_key, &mut problems);
    crate::imap_latency_budget_075::validate_dir(dir, &mut problems)?;
    validate_test_registry(
        &test_registry,
        &operations,
        &bounds,
        &surfaces,
        &mutation,
        &retry,
        &failure,
        &rpo_rto,
        &security,
        &canonical_key,
        &mut problems,
    );
    Ok(problems)
}

#[allow(clippy::too_many_arguments)]
fn validate_test_registry(
    registry: &TestRegistry,
    operations: &OperationContract,
    bounds: &BoundsContract,
    surfaces: &SurfaceContract,
    mutation: &MutationContract,
    retry: &RetryContract,
    failure: &FailureContract,
    rpo_rto: &RpoRtoContract,
    security: &SecurityContract,
    canonical_key: &CanonicalKeyContract,
    problems: &mut Vec<String>,
) {
    let mut claimed = Vec::<&str>::new();
    claimed.extend(operations.errors.iter().map(|item| item.test_id.as_str()));
    claimed.extend(
        operations
            .ttl_directives
            .iter()
            .map(|item| item.test_id.as_str()),
    );
    claimed.extend(
        operations
            .operations
            .iter()
            .flat_map(|item| item.test_ids.iter().map(String::as_str)),
    );
    claimed.extend(
        operations
            .api_extensions
            .interface_features
            .iter()
            .flat_map(|item| item.test_ids.iter().map(String::as_str)),
    );
    claimed.extend(bounds.bounds.iter().map(|item| item.test_id.as_str()));
    claimed.extend(
        operations
            .api_extensions
            .local_service
            .test_ids
            .iter()
            .map(String::as_str),
    );
    claimed.extend(
        operations
            .api_extensions
            .local_lifecycle
            .test_ids
            .iter()
            .map(String::as_str),
    );
    claimed.extend(
        operations
            .api_extensions
            .release_preparation
            .test_ids
            .iter()
            .map(String::as_str),
    );
    claimed.extend(
        operations
            .api_extensions
            .cluster_integration
            .test_ids
            .iter()
            .map(String::as_str),
    );
    claimed.extend(
        operations
            .api_extensions
            .runtime_evolution
            .test_ids
            .iter()
            .map(String::as_str),
    );
    claimed.extend(
        operations
            .api_extensions
            .cluster_evolution
            .test_ids
            .iter()
            .map(String::as_str),
    );
    claimed.extend(
        operations
            .api_extensions
            .bounded_evolution
            .test_ids
            .iter()
            .map(String::as_str),
    );
    claimed.extend(
        surfaces
            .surfaces
            .iter()
            .flat_map(|surface| surface.cells.iter().map(|item| item.test_id.as_str())),
    );
    claimed.extend(mutation.stages.iter().map(|item| item.test_id.as_str()));
    claimed.extend(retry.rules.iter().map(|item| item.test_id.as_str()));
    claimed.extend(failure.cells.iter().map(|item| item.test_id.as_str()));
    claimed.extend(rpo_rto.cells.iter().map(|item| item.test_id.as_str()));
    claimed.extend(security.threats.iter().map(|item| item.test_id.as_str()));
    claimed.extend(
        canonical_key
            .vectors
            .iter()
            .flat_map(|item| item.test_ids.iter().map(String::as_str)),
    );

    let mut prefixes = BTreeSet::new();
    for mapping in &registry.mappings {
        if mapping.id_prefix.trim().is_empty()
            || mapping.path.trim().is_empty()
            || mapping.test.trim().is_empty()
        {
            problems.push("test registry mappings must have prefix, path and test".into());
        }
        if !prefixes.insert(mapping.id_prefix.as_str()) {
            problems.push(format!(
                "duplicate test registry prefix {}",
                mapping.id_prefix
            ));
        }
    }
    let mut used = BTreeSet::new();
    for test_id in claimed {
        let matches = registry
            .mappings
            .iter()
            .enumerate()
            .filter(|(_, mapping)| test_id.starts_with(&mapping.id_prefix))
            .collect::<Vec<_>>();
        if matches.len() != 1 {
            problems.push(format!(
                "contract test id {test_id} must resolve to exactly one executable mapping"
            ));
        } else {
            used.insert(matches[0].0);
        }
    }
    for (index, mapping) in registry.mappings.iter().enumerate() {
        if !used.contains(&index) {
            problems.push(format!(
                "test registry prefix {} is not used by a contract claim",
                mapping.id_prefix
            ));
        }
    }
}

fn validate_registry_sources(root: &Path, registry: &TestRegistry, problems: &mut Vec<String>) {
    for mapping in &registry.mappings {
        let relative = Path::new(&mapping.path);
        if relative.is_absolute()
            || relative
                .components()
                .any(|component| matches!(component, std::path::Component::ParentDir))
        {
            problems.push(format!(
                "test registry path must stay repository-relative: {}",
                mapping.path
            ));
            continue;
        }
        let path = root.join(relative);
        let Ok(source) = fs::read_to_string(&path) else {
            problems.push(format!(
                "test registry source does not exist: {}",
                mapping.path
            ));
            continue;
        };
        let rust_signature = format!("fn {}", mapping.test);
        let java_signature = format!("void {}(", mapping.test);
        if !source.contains(&rust_signature) && !source.contains(&java_signature) {
            problems.push(format!(
                "test registry target {} does not contain test {}",
                mapping.path, mapping.test
            ));
        }
    }
}

fn load<T: DeserializeOwned>(dir: &Path, name: &str) -> Result<T, Box<dyn Error>> {
    let path = dir.join(name);
    let bytes =
        fs::read(&path).map_err(|error| format!("cannot read {}: {error}", path.display()))?;
    serde_json::from_slice(&bytes)
        .map_err(|error| format!("invalid {}: {error}", path.display()).into())
}

fn validate_headers<'a>(
    headers: impl IntoIterator<Item = (&'a str, &'a String, u32, &'a String)>,
    problems: &mut Vec<String>,
) {
    for (file, release, version, status) in headers {
        if release != RELEASE {
            problems.push(format!("{file} release must be {RELEASE}"));
        }
        if version != 1 {
            problems.push(format!("{file} contract_version must be 1"));
        }
        if status != "provisional" {
            problems.push(format!(
                "{file} status must be provisional; W0 cannot be finalized before 0.74"
            ));
        }
    }
}

fn validate_bounds(bounds: &BoundsContract, problems: &mut Vec<String>) -> BTreeSet<String> {
    let mut ids = BTreeSet::new();
    for bound in &bounds.bounds {
        if !ids.insert(bound.id.clone()) {
            problems.push(format!("duplicate bound id {}", bound.id));
        }
        if bound.maximum == 0 || bound.maximum < bound.minimum {
            problems.push(format!("bound {} has invalid finite range", bound.id));
        }
        require_text("bound unit", &bound.unit, problems);
        require_text("bound enforcement", &bound.enforcement, problems);
        require_text("bound error", &bound.error, problems);
        require_test("bound", &bound.id, &bound.test_id, problems);
    }
    require_required_ids("bounds", &ids, REQUIRED_BOUNDS, problems);
    ids
}

fn validate_operations(
    contract: &OperationContract,
    bounds: &BTreeSet<String>,
    problems: &mut Vec<String>,
) -> BTreeSet<String> {
    let required_outcomes = [
        "inserted",
        "replaced",
        "removed",
        "present",
        "absent",
        "mismatch",
        "expired_before_operation",
        "counted",
        "empty",
        "non_empty",
        "partial",
        "page",
        "cleared",
        "evicted",
        "destroyed",
        "applied",
        "not_applied",
        "outcome_unknown",
        "entry_view",
        "listener_added",
        "listener_removed",
        "capabilities",
        "pending",
        "completed",
        "unknown",
        "statistics",
    ];
    let outcomes: BTreeSet<_> = contract.result_outcomes.iter().cloned().collect();
    require_required_ids("result outcomes", &outcomes, required_outcomes, problems);

    let mut error_ids = BTreeSet::new();
    for error in &contract.errors {
        if !error_ids.insert(error.id.clone()) {
            problems.push(format!("duplicate error id {}", error.id));
        }
        require_text("error retry_class", &error.retry_class, problems);
        require_text("error certainty", &error.certainty, problems);
        require_test("error", &error.id, &error.test_id, problems);
    }
    for id in [
        "retired_identity",
        "pending_retirement",
        "resource_budget_exhausted",
        "active_owners",
        "expiry_backlog",
    ] {
        if !error_ids.contains(id) {
            problems.push(format!("local IMap lifecycle is missing typed error {id}"));
        }
    }
    let mut ttl_ids = BTreeSet::new();
    for ttl in &contract.ttl_directives {
        if !ttl_ids.insert(ttl.id.clone()) {
            problems.push(format!("duplicate TTL directive {}", ttl.id));
        }
        require_text("TTL semantics", &ttl.semantics, problems);
        require_test("TTL directive", &ttl.id, &ttl.test_id, problems);
        if ttl.id == "expire_after" && ttl.zero_duration_allowed {
            problems.push("expire_after must reject zero duration".into());
        }
    }
    require_required_ids(
        "TTL directives",
        &ttl_ids,
        ["preserve", "eternal", "expire_after"],
        problems,
    );

    let mut operation_ids = BTreeSet::new();
    for operation in &contract.operations {
        if !operation_ids.insert(operation.id.clone()) {
            problems.push(format!("duplicate operation id {}", operation.id));
        }
        if !matches!(
            operation.disposition.as_str(),
            "supported" | "supported_with_documented_divergence" | "unsupported"
        ) {
            problems.push(format!(
                "operation {} has invalid disposition",
                operation.id
            ));
        }
        if operation.outcomes.is_empty() {
            problems.push(format!("operation {} has no result outcomes", operation.id));
        }
        for outcome in &operation.outcomes {
            if !outcomes.contains(outcome) {
                problems.push(format!(
                    "operation {} uses unknown outcome {outcome}",
                    operation.id
                ));
            }
        }
        if operation.errors.is_empty() {
            problems.push(format!("operation {} has no explicit errors", operation.id));
        }
        for error in &operation.errors {
            if !error_ids.contains(error) {
                problems.push(format!(
                    "operation {} uses unknown error {error}",
                    operation.id
                ));
            }
        }
        for ttl in &operation.ttl_policy {
            if !ttl_ids.contains(ttl) {
                problems.push(format!(
                    "operation {} uses unknown TTL directive {ttl}",
                    operation.id
                ));
            }
        }
        if operation.bound_ids.is_empty() {
            problems.push(format!("operation {} has no bounds", operation.id));
        }
        for bound in &operation.bound_ids {
            if !bounds.contains(bound) {
                problems.push(format!(
                    "operation {} uses unknown bound {bound}",
                    operation.id
                ));
            }
        }
        if operation.test_ids.is_empty() || operation.test_ids.iter().any(|id| id.trim().is_empty())
        {
            problems.push(format!("operation {} has a missing test id", operation.id));
        }
    }
    require_exact_ids(
        "operations",
        &operation_ids,
        required_operations(),
        problems,
    );
    let expected_retry_classes = BTreeMap::from(REQUIRED_OPERATION_RETRY_CLASSES);
    for operation in &contract.operations {
        let Some(expected) = expected_retry_classes.get(operation.id.as_str()) else {
            continue;
        };
        if operation.retry_class != *expected {
            problems.push(format!(
                "operation {} retry_class must be {expected}, found {}",
                operation.id, operation.retry_class
            ));
        }
    }
    validate_api_extensions(contract, problems);
    validate_local_service(&contract.api_extensions.local_service, problems);
    validate_local_lifecycle(&contract.api_extensions.local_lifecycle, problems);
    validate_release_preparation(&contract.api_extensions.release_preparation, problems);
    validate_cluster_integration(&contract.api_extensions.cluster_integration, problems);
    validate_runtime_evolution(&contract.api_extensions.runtime_evolution, problems);
    validate_cluster_evolution(&contract.api_extensions.cluster_evolution, problems);
    validate_bounded_evolution(&contract.api_extensions.bounded_evolution, problems);
    operation_ids
}

fn validate_bounded_evolution(contract: &ClusterIntegrationContract, problems: &mut Vec<String>) {
    let expected = [
        ("entry_views","ordered_indexed_full_tokens_duplicates_absence_ttl_whole_response_preflight"),
        ("helper_futures","actual_root_child_receipts_cancellation_drop_and_monotonic_certainty"),
        ("retry","read_helper_retry_parks_physical_permits_retains_identity_deadline_epoch_grants"),
        ("helper_progress","read_only_exact_digest_root_child_outcomes_proofs_bounded_safety_lane"),
        ("transfer_controls","authenticated_scoped_abort_cleanup_restart_with_epoch_and_owner_fences"),
        ("histories","independent_legal_partial_order_search_with_actual_process_canaries"),
        ("processes","shared_io_deadline_nonblocking_pipes_platform_scoped_limits_and_owned_cleanup"),
        ("receipts","self_contained_snapshots_bound_to_trusted_current_runners_source_runtime_and_replayed_controls"),
    ].into_iter().map(|(key,value)|(key.to_owned(),value.to_owned())).collect::<BTreeMap<_,_>>();
    let required = [
        "imap075::batch_views::full_tokens",
        "imap075::batch_views_java::token_scope",
        "imap075::helper_futures::certainty",
        "imap075::capacity_read_retry::park",
        "imap075::capacity_helper_retry::receipt",
        "imap075::helper_progress::readonly",
        "imap075::transfer_controls::scoped",
        "imap075::extended_histories::workers",
        "imap075::extended_histories_java::legal_orders",
        "imap075::extended_history_canary::broken_owner",
        "imap075::proof_process::descendants",
        "imap075::proof_process_deadline::io",
        "imap075::proof_process_count::explicit_capability",
        "imap075::extended_receipts::actual_replay",
    ]
    .into_iter()
    .collect::<BTreeSet<_>>();
    let actual = contract
        .test_ids
        .iter()
        .map(String::as_str)
        .collect::<BTreeSet<_>>();
    if contract.scope != "local_actual_owners_and_process_evidence"
        || contract.properties != expected
    {
        problems.push("IMap bounded evolution must preserve all eight local contracts and platform-scoped process limits".into());
    }
    if actual != required || actual.len() != contract.test_ids.len() {
        problems.push(
            "IMap bounded evolution requires distinct named executable proofs for all eight items"
                .into(),
        );
    }
}

fn validate_cluster_evolution(contract: &ClusterIntegrationContract, problems: &mut Vec<String>) {
    let expected = [
        ("reads","authenticated_read_futures_without_mutation_reservations"),
        ("helpers","actual_owners_ordered_typed_receipts_and_backup_proofs"),
        ("retry","bounded_opt_in_same_identity_receipt_deadline_preserves_explicit_epoch"),
        ("policy","namespace_scoped_monotonic_revocation_without_cross_namespace_cancellation"),
        ("maintenance","repair_drain_permits_retain_bounded_online_transfer_progress"),
        ("backpressure","delta_byte_and_count_credit_before_owner_or_journal_mutation_resumable_after_apply"),
        ("diagnostics","authenticated_redacted_bounded_pages_with_scope_revision_fences"),
        ("corpus","bounded_common_v2_actual_rust_java_against_independent_java_oracle_and_process_canaries"),
    ].into_iter().map(|(k,v)|(k.to_owned(),v.to_owned())).collect::<BTreeMap<_,_>>();
    let required = [
        "imap075::cluster_reads::no_reservation",
        "imap075::cluster_helpers::owners",
        "imap075::cluster_retry::certainty",
        "imap075::namespace_revocation::isolation",
        "imap075::stepped_maintenance::progress",
        "imap075::delta_backpressure::before_apply",
        "imap075::invocation_diagnostics::redaction",
        "imap075::extended_corpus_rust::canonical",
        "imap075::extended_corpus_java::oracle",
        "imap075::extended_process::canaries",
    ]
    .into_iter()
    .collect::<BTreeSet<_>>();
    let actual = contract
        .test_ids
        .iter()
        .map(String::as_str)
        .collect::<BTreeSet<_>>();
    if contract.scope != "local_actual_cluster_and_java_reference"
        || contract.properties != expected
    {
        problems.push(
            "IMap cluster evolution must preserve all eight bounded local-only contracts".into(),
        );
    }
    if actual != required || actual.len() != contract.test_ids.len() {
        problems.push(
            "IMap cluster evolution requires distinct executable proofs for all eight items".into(),
        );
    }
}

fn validate_runtime_evolution(contract: &ClusterIntegrationContract, problems: &mut Vec<String>) {
    let expected = [
        (
            "fingerprint",
            "versioned_framed_identity_includes_ttl_presence_and_bounded_shrink",
        ),
        (
            "request",
            "same_immutable_snapshot_for_validation_digest_and_dispatch",
        ),
        (
            "admission",
            "namespace_command_deadline_bound_attempt_with_exact_retry",
        ),
        (
            "policy",
            "immutable_scoped_grants_attenuate_and_revoke_queued_and_stream_access",
        ),
        (
            "replay",
            "bounded_window_with_irreversible_authenticated_retirement_floor",
        ),
        (
            "async",
            "actual_reserved_journal_and_typed_helper_owners_preserve_certainty",
        ),
        (
            "transfer",
            "sparse_owner_decisions_original_outcomes_fences_and_absolute_ttl",
        ),
        (
            "oracle",
            "independent_extended_model_checks_tokens_bulk_events_lifecycle_and_owners",
        ),
    ]
    .into_iter()
    .map(|(key, value)| (key.to_owned(), value.to_owned()))
    .collect::<BTreeMap<_, _>>();
    let required = [
        "imap075::fingerprint_java::canonical",
        "imap075::fingerprint_rust::golden",
        "imap075::request_snapshot::immutable",
        "imap075::invocation_receipt::binding",
        "imap075::operation_policy::attenuation",
        "imap075::replay_window::fences",
        "imap075::cluster_async::certainty",
        "imap075::typed_async_rust::owners",
        "imap075::typed_async_java::owners",
        "imap075::sparse_transfer::decisions",
        "imap075::semantic_v2::independence",
    ]
    .into_iter()
    .collect::<BTreeSet<_>>();
    let actual = contract
        .test_ids
        .iter()
        .map(String::as_str)
        .collect::<BTreeSet<_>>();
    if contract.scope != "local_testkit_and_java_reference" || contract.properties != expected {
        problems.push(
            "IMap runtime evolution must preserve all eight bounded local-only contracts".into(),
        );
    }
    if actual != required || actual.len() != contract.test_ids.len() {
        problems.push("IMap runtime evolution requires distinct executable Java/Rust proofs for all eight items".into());
    }
}

fn validate_cluster_integration(contract: &ClusterIntegrationContract, problems: &mut Vec<String>) {
    let expected = [
        (
            "registry",
            "same_authenticated_registry_to_cluster_owner_path",
        ),
        (
            "authentication",
            "validated_request_replica_and_ack_binding",
        ),
        (
            "listeners",
            "actual_owner_queues_partition_cut_vectors_and_gap_before_continuation",
        ),
        (
            "transfer",
            "bounded_runtime_snapshot_and_ordered_decision_deltas",
        ),
        (
            "admission",
            "bounded_tenant_partition_key_and_three_lane_permits",
        ),
        (
            "history",
            "actual_service_stages_checked_by_independent_history_oracle",
        ),
        ("health", "actual_owner_proof_transfer_and_drain_readiness"),
        (
            "semantics",
            "actual_unified_owner_adapter_and_explicit_signature_divergences",
        ),
    ]
    .into_iter()
    .map(|(key, value)| (key.to_owned(), value.to_owned()))
    .collect::<BTreeMap<_, _>>();
    if contract.scope != "testkit_actual_owners" || contract.properties != expected {
        problems.push(
            "IMap cluster integration must retain every actual-owner boundary and local scope"
                .into(),
        );
    }
    let expected = [
        "imap075::integrated_registry::owners",
        "imap075::member_envelope::binding",
        "imap075::cluster_subscription::progress",
        "imap075::online_transfer::decisions",
        "imap075::partition_admission::lanes",
        "imap075::actual_cluster_history::oracle",
        "imap075::runtime_health::drain",
        "imap075::semantic_compatibility::owner",
    ]
    .into_iter()
    .collect::<BTreeSet<_>>();
    let actual = contract
        .test_ids
        .iter()
        .map(String::as_str)
        .collect::<BTreeSet<_>>();
    if actual != expected || actual.len() != contract.test_ids.len() {
        problems
            .push("IMap cluster integration must name all eight unique executable proofs".into());
    }
}

fn validate_release_preparation(contract: &ReleasePreparationContract, problems: &mut Vec<String>) {
    for (label, actual, expected) in [
        (
            "cluster owner",
            contract.cluster_value_owner.as_str(),
            "actual_unified_imap_service",
        ),
        (
            "replication",
            contract.replication.as_str(),
            "owner_decision_and_receipt_without_command_reexecution",
        ),
        (
            "coordinator",
            contract.coordinator.as_str(),
            "bounded_actual_service_root_receipt_ledger",
        ),
        (
            "map wide",
            contract.map_wide.as_str(),
            "explicit_unsupported_for_undefined_cross_partition_semantics",
        ),
        (
            "transfer",
            contract.transfer.as_str(),
            "bounded_runtime_state_preserves_logical_incarnation",
        ),
        (
            "registry",
            contract.registry.as_str(),
            "authenticated_scope_before_actual_service_dispatch",
        ),
        (
            "capabilities",
            contract.capabilities.as_str(),
            "separate_bounded_unified_existing_sdk_claims",
        ),
        (
            "CI",
            contract.ci.as_str(),
            "complete_exact_source_local_matrix_not_ship_evidence",
        ),
        (
            "migration",
            contract.migration.as_str(),
            "api_only_cold_repopulation_dry_run",
        ),
        (
            "comparison",
            contract.comparison.as_str(),
            "equal_semantics_no_claim_before_qualification",
        ),
        (
            "admission",
            contract.admission.as_str(),
            "blocked_without_qualified_production_verifiers",
        ),
    ] {
        if actual != expected {
            problems.push(format!(
                "IMap release preparation {label} must be {expected}"
            ));
        }
    }
    let expected = [
        "imap075::service_cluster::routing",
        "imap075::replica_transfer::state",
        "imap075::service_registry::scope",
        "imap075::capability_audit::truth",
        "imap075::ci_matrix::complete",
        "imap075::migration_dry_run::staging",
        "imap075::comparison_policy::semantics",
        "imap075::release_admission::evidence",
    ]
    .into_iter()
    .collect::<BTreeSet<_>>();
    let actual = contract
        .test_ids
        .iter()
        .map(String::as_str)
        .collect::<BTreeSet<_>>();
    if actual != expected || actual.len() != contract.test_ids.len() {
        problems.push("IMap release preparation must name every unique executable proof".into());
    }
}

fn validate_local_lifecycle(contract: &LocalLifecycleContract, problems: &mut Vec<String>) {
    for (label, actual, expected) in [
        (
            "retired retry",
            contract.retired_retry.as_str(),
            "reject_before_admission_query_unknown",
        ),
        (
            "pending retirement",
            contract.pending_retirement.as_str(),
            "refuse_without_eviction",
        ),
        (
            "accounting scope",
            contract.accounting_scope.as_str(),
            "logical_owned_payload_bytes_not_rss",
        ),
        (
            "admission",
            contract.admission.as_str(),
            "preflight_before_visible_mutation",
        ),
        (
            "listener repair",
            contract.listener_repair.as_str(),
            "atomic_snapshot_watermark_then_live",
        ),
        (
            "repair bounds",
            contract.repair_bounds.as_str(),
            "items_and_bytes_before_gap_reset",
        ),
        (
            "version bulk",
            contract.version_bulk.as_str(),
            "ordered_per_item_no_cross_key_transaction",
        ),
        (
            "batch outcomes",
            contract.batch_outcomes.as_str(),
            "ordered_exact_pending_completed_unknown",
        ),
        (
            "expiry work",
            contract.expiry_work.as_str(),
            "bounded_entries_examined_per_step",
        ),
        (
            "expired visibility",
            contract.expired_visibility.as_str(),
            "never_visible_before_cleanup",
        ),
        (
            "checkpoint",
            contract.checkpoint.as_str(),
            "quiescent_runtime_only_fresh_map_instance",
        ),
        (
            "qualification",
            contract.qualification.as_str(),
            "concurrent_histories_respect_real_time_partial_order",
        ),
    ] {
        if actual != expected {
            problems.push(format!("local IMap lifecycle {label} must be {expected}"));
        }
    }
    for (label, actual, expected) in [
        (
            "retirement scope",
            &contract.retirement_scope,
            vec!["client", "namespace_generation"],
        ),
        (
            "resource owners",
            &contract.resource_owners,
            vec![
                "values",
                "outcomes",
                "pending",
                "listeners",
                "streams",
                "resync",
            ],
        ),
    ] {
        let values = actual.iter().map(String::as_str).collect::<BTreeSet<_>>();
        if values != expected.into_iter().collect() || values.len() != actual.len() {
            problems.push(format!(
                "local IMap lifecycle {label} must retain the complete unique contract"
            ));
        }
    }
    let tests = contract
        .test_ids
        .iter()
        .map(String::as_str)
        .collect::<BTreeSet<_>>();
    let required = [
        "imap075::retirement::fences",
        "imap075::payload_budget::owners",
        "imap075::listener_resync::cutover",
        "imap075::version_bulk::receipts",
        "imap075::batch_query::certainty",
        "imap075::incremental_expiry::work",
        "imap075::checkpoint::restore",
        "imap075::concurrent_execution::histories",
        "imap075::retirement_java::fences",
        "imap075::payload_budget_java::owners",
        "imap075::listener_resync_java::cutover",
        "imap075::version_bulk_java::receipts",
        "imap075::batch_query_java::certainty",
        "imap075::incremental_expiry_java::work",
        "imap075::checkpoint_java::restore",
    ]
    .into_iter()
    .collect::<BTreeSet<_>>();
    if tests != required || tests.len() != contract.test_ids.len() {
        problems
            .push("local IMap lifecycle must name each unique Rust/Java executable test".into());
    }
}

fn validate_local_service(service: &LocalServiceContract, problems: &mut Vec<String>) {
    for (label, actual, expected) in [
        (
            "value owner",
            service.value_owner.as_str(),
            "reference_collection_map",
        ),
        (
            "outcome owner",
            service.outcome_owner.as_str(),
            "same_retained_identity_ledger",
        ),
        (
            "missing outcome",
            service.missing_outcome.as_str(),
            "unknown_never_not_applied",
        ),
        (
            "include value",
            service.include_value.as_str(),
            "bounded_opt_in",
        ),
        (
            "stream terminal",
            service.stream_terminal.as_str(),
            "exactly_once_close_on_error_cancel_or_drop",
        ),
        (
            "statistics scope",
            service.statistics_scope.as_str(),
            "local_reference_only",
        ),
    ] {
        if actual != expected {
            problems.push(format!("local IMap service {label} must be {expected}"));
        }
    }
    for (label, actual, expected) in [
        (
            "version scope",
            &service.version_scope,
            vec!["map_instance", "namespace_generation", "entry_version"],
        ),
        (
            "query outcomes",
            &service.query_outcomes,
            vec!["pending", "completed", "unknown"],
        ),
        (
            "listener kinds",
            &service.listener_kinds,
            vec![
                "added",
                "updated",
                "removed",
                "expired",
                "evicted",
                "cleared",
                "destroyed",
            ],
        ),
        (
            "differential observations",
            &service.differential_observations,
            vec![
                "outcome",
                "error",
                "value",
                "ttl",
                "version",
                "events",
                "statistics",
            ],
        ),
    ] {
        let values = actual.iter().map(String::as_str).collect::<BTreeSet<_>>();
        if values != expected.into_iter().collect() || values.len() != actual.len() {
            problems.push(format!(
                "local IMap service {label} must retain the complete unique contract"
            ));
        }
    }
    if service.stream_buffer_pages != 1 {
        problems.push("local IMap service stream buffer must be one page".into());
    }
    if service.test_ids.is_empty() || service.test_ids.iter().any(|id| id.trim().is_empty()) {
        problems.push("local IMap service must name executable tests".into());
    }
}

fn validate_api_extensions(contract: &OperationContract, problems: &mut Vec<String>) {
    let extension = &contract.api_extensions;
    let outcomes = extension.deadline_outcomes.iter().cloned().collect();
    require_required_ids(
        "deadline certainty outcomes",
        &outcomes,
        ["applied", "not_applied", "outcome_unknown"],
        problems,
    );
    for (label, actual, expected) in [
        (
            "deadline clock",
            extension.deadline_clock.as_str(),
            "logical_time",
        ),
        (
            "timed mutation identity",
            extension.mutation_identity.as_str(),
            "required_for_timed_mutations",
        ),
        (
            "retry after admission",
            extension.retry_after_admission.as_str(),
            "same_retained_identity_only",
        ),
        (
            "replacement mode",
            extension.replacement_mode.as_str(),
            "explicit_bounded_entries",
        ),
    ] {
        if actual != expected {
            problems.push(format!("API extension {label} must be {expected}"));
        }
    }
    if extension.production_enabled {
        problems.push("API extension production capability must remain disabled".into());
    }
    let fields = extension
        .entry_view_fields
        .iter()
        .map(String::as_str)
        .collect::<BTreeSet<_>>();
    if fields != BTreeSet::from(["value", "version", "remaining_ttl"]) {
        problems.push("entry view must contain only value, version and remaining_ttl".into());
    }
    let mut features = BTreeSet::new();
    for feature in &extension.interface_features {
        if !features.insert(feature.id.clone()) {
            problems.push(format!("duplicate API interface feature {}", feature.id));
        }
        let expected = if feature.id == "cursor_iterator_adapters" {
            "stop_fetching_and_release_buffer"
        } else {
            "before_admission_not_applied_after_admission_outcome_unknown"
        };
        if feature.cancellation != expected {
            problems.push(format!(
                "API interface feature {} has unsafe cancellation semantics",
                feature.id
            ));
        }
        if feature.test_ids.is_empty() || feature.test_ids.iter().any(|id| id.trim().is_empty()) {
            problems.push(format!(
                "API interface feature {} has a missing test id",
                feature.id
            ));
        }
    }
    require_required_ids(
        "API interface features",
        &features,
        [
            "rust_async_facade",
            "java_async_facade",
            "cursor_iterator_adapters",
        ],
        problems,
    );
    let unsupported = extension.unsupported_families.iter().cloned().collect();
    require_required_ids(
        "API unsupported families",
        &unsupported,
        [
            "remote_entry_processor",
            "remote_predicate",
            "remote_interceptor",
            "distributed_transaction",
            "unbounded_scan",
        ],
        problems,
    );
    for operation in contract
        .operations
        .iter()
        .filter(|operation| matches!(operation.id.as_str(), "try_put" | "try_remove"))
    {
        if operation.retry_class != "same_retained_identity_only"
            || !["applied", "not_applied", "outcome_unknown"]
                .iter()
                .all(|outcome| operation.outcomes.iter().any(|actual| actual == outcome))
            || !operation
                .bound_ids
                .iter()
                .any(|bound| bound == "dedup_entries_per_tenant")
        {
            problems.push(format!(
                "timed operation {} must retain certainty, identity and dedup bounds",
                operation.id
            ));
        }
    }
    if let Some(operation) = contract
        .operations
        .iter()
        .find(|operation| operation.id == "replace_all_detailed")
    {
        if ![
            "request_entries",
            "request_bytes",
            "response_bytes",
            "dedup_entries_per_tenant",
        ]
        .iter()
        .all(|required| operation.bound_ids.iter().any(|bound| bound == required))
        {
            problems.push("replace_all_detailed must bound explicit replacement entries, bytes and retained outcomes".into());
        }
        if operation.ttl_policy != ["preserve"] {
            problems.push("replace_all_detailed must preserve existing expiry".into());
        }
        if ![
            "mutation_identity_conflict",
            "idempotency_capacity_exhausted",
        ]
        .iter()
        .all(|required| operation.errors.iter().any(|error| error == required))
        {
            problems.push(
                "replace_all_detailed must expose retained-identity conflict and capacity errors"
                    .into(),
            );
        }
        if operation.retry_class != "same_retained_identity_only" {
            problems.push(
                "replace_all_detailed must retry the unchanged request with the retained identity"
                    .into(),
            );
        }
    }
}

fn validate_surfaces(
    contract: &SurfaceContract,
    operations: &BTreeSet<String>,
    problems: &mut Vec<String>,
) {
    let mut surface_ids = BTreeSet::new();
    for surface in &contract.surfaces {
        if !surface_ids.insert(surface.id.clone()) {
            problems.push(format!("duplicate surface {}", surface.id));
        }
        for (label, value) in [
            ("backend", &surface.backend),
            ("key_codec", &surface.key_codec),
            ("value_codec", &surface.value_codec),
            ("ttl_mapping", &surface.ttl_mapping),
            ("response_projection", &surface.response_projection),
            ("event_projection", &surface.event_projection),
        ] {
            require_text(&format!("surface {} {label}", surface.id), value, problems);
        }
        let mut cells = BTreeSet::new();
        for cell in &surface.cells {
            if !cells.insert(cell.operation.clone()) {
                problems.push(format!(
                    "surface {} has duplicate operation cell {}",
                    surface.id, cell.operation
                ));
            }
            if !operations.contains(&cell.operation) {
                problems.push(format!(
                    "surface {} has unknown operation cell {}",
                    surface.id, cell.operation
                ));
            }
            if !matches!(cell.disposition.as_str(), "enabled" | "unsupported") {
                problems.push(format!(
                    "surface {} operation {} has invalid disposition",
                    surface.id, cell.operation
                ));
            }
            if cell.disposition == "unsupported"
                && cell
                    .unsupported_error
                    .as_deref()
                    .unwrap_or("")
                    .trim()
                    .is_empty()
            {
                problems.push(format!(
                    "surface {} operation {} must fail loudly with unsupported_error",
                    surface.id, cell.operation
                ));
            }
            require_test(
                "surface cell",
                &format!("{}:{}", surface.id, cell.operation),
                &cell.test_id,
                problems,
            );
        }
        for missing in operations.difference(&cells) {
            problems.push(format!(
                "surface {} is missing operation cell {missing}",
                surface.id
            ));
        }
    }
    require_exact_ids("surfaces", &surface_ids, SURFACES, problems);
}

fn validate_mutation(contract: &MutationContract, problems: &mut Vec<String>) {
    let mut stages = BTreeSet::new();
    for stage in &contract.stages {
        if !stages.insert(stage.id.clone()) {
            problems.push(format!("duplicate mutation stage {}", stage.id));
        }
        require_text("mutation client_retry", &stage.client_retry, problems);
        require_text("mutation failure_outcome", &stage.failure_outcome, problems);
        if let Some((_, retry, outcome)) = MUTATION_RETRY_BOUNDARIES
            .iter()
            .find(|(id, _, _)| *id == stage.id)
        {
            for (field, actual, expected) in [
                ("client_retry", stage.client_retry.as_str(), *retry),
                ("failure_outcome", stage.failure_outcome.as_str(), *outcome),
            ] {
                if actual != expected {
                    problems.push(format!(
                        "mutation stage {} {field} must be {expected}",
                        stage.id
                    ));
                }
            }
        }
        require_text(
            "mutation promoted_owner_proof_id",
            &stage.promoted_owner_proof_id,
            problems,
        );
        require_test("mutation stage", &stage.id, &stage.test_id, problems);
        if stage.id == "outcome_unknown" && !stage.reads_may_observe {
            problems.push("outcome_unknown must allow that reads may observe the mutation".into());
        }
    }
    let expected_order = MUTATION_RETRY_BOUNDARIES.map(|(id, ..)| id);
    require_required_ids("mutation stages", &stages, expected_order, problems);
    let actual_order: Vec<_> = contract
        .stages
        .iter()
        .map(|stage| stage.id.as_str())
        .collect();
    if actual_order != expected_order {
        problems.push("mutation stages must retain the canonical received-to-outcome order".into());
    }
}

fn validate_retry(contract: &RetryContract, bounds: &BTreeSet<String>, problems: &mut Vec<String>) {
    if contract.dedup_bound_id != "dedup_entries_per_tenant" {
        problems.push("retry dedup_bound_id must be dedup_entries_per_tenant".into());
    }
    if !bounds.contains(&contract.dedup_bound_id) {
        problems.push(format!(
            "retry dedup_bound_id {} is not declared",
            contract.dedup_bound_id
        ));
    }
    let mut ids = BTreeSet::new();
    for rule in &contract.rules {
        if !ids.insert(rule.id.clone()) {
            problems.push(format!("duplicate retry rule {}", rule.id));
        }
        require_text("retry proof_id", &rule.proof_id, problems);
        require_test("retry rule", &rule.id, &rule.test_id, problems);
        if let Some((_, identity_required, outcome, advice, error)) =
            RETRY_RULES.iter().find(|(id, ..)| *id == rule.id)
        {
            if rule.idempotency_identity_required != *identity_required {
                problems.push(format!(
                    "retry rule {} idempotency_identity_required must be {identity_required}",
                    rule.id
                ));
            }
            for (field, actual, expected) in [
                (
                    "ambiguous_outcome",
                    rule.ambiguous_outcome.as_str(),
                    *outcome,
                ),
                ("retry", rule.retry.as_str(), *advice),
                ("terminal_error", rule.terminal_error.as_str(), *error),
            ] {
                if actual != expected {
                    problems.push(format!("retry rule {} {field} must be {expected}", rule.id));
                }
            }
        }
    }
    require_exact_ids(
        "retry rules",
        &ids,
        RETRY_RULES.map(|(id, ..)| id),
        problems,
    );
}

fn validate_failure(contract: &FailureContract, problems: &mut Vec<String>) {
    let mut scenarios = BTreeSet::new();
    for cell in &contract.cells {
        if !scenarios.insert(cell.scenario.clone()) {
            problems.push(format!("duplicate failure cell {}", cell.scenario));
        }
        for (label, value) in [
            ("read_availability", &cell.read_availability),
            ("write_availability", &cell.write_availability),
            ("certainty", &cell.certainty),
            ("consistency", &cell.consistency),
            ("retry", &cell.retry),
            ("readiness", &cell.readiness),
            ("proof_id", &cell.proof_id),
        ] {
            require_text(
                &format!("failure {} {label}", cell.scenario),
                value,
                problems,
            );
        }
        require_test("failure cell", &cell.scenario, &cell.test_id, problems);
    }
    require_required_ids("failure scenarios", &scenarios, FAILURE_SCENARIOS, problems);
}

fn validate_rpo_rto(contract: &RpoRtoContract, problems: &mut Vec<String>) {
    let mut cells = BTreeSet::new();
    for cell in &contract.cells {
        let key = format!("{}:{}", cell.profile, cell.fault);
        if !cells.insert(key.clone()) {
            problems.push(format!("duplicate RPO/RTO cell {key}"));
        }
        if !RPO_PROFILES.contains(&cell.profile.as_str()) {
            problems.push(format!("unknown RPO/RTO profile {}", cell.profile));
        }
        if !RPO_FAULTS.contains(&cell.fault.as_str()) {
            problems.push(format!("unknown RPO/RTO fault {}", cell.fault));
        }
        for (label, value) in [
            ("support", &cell.support),
            ("rpo", &cell.rpo),
            ("rto_class", &cell.rto_class),
            ("proof_id", &cell.proof_id),
        ] {
            require_text(&format!("RPO/RTO {key} {label}"), value, problems);
        }
        require_test("RPO/RTO cell", &key, &cell.test_id, problems);
    }
    for profile in RPO_PROFILES {
        for fault in RPO_FAULTS {
            let key = format!("{profile}:{fault}");
            if !cells.contains(&key) {
                problems.push(format!("missing RPO/RTO cell {key}"));
            }
        }
    }
}

fn validate_security(contract: &SecurityContract, problems: &mut Vec<String>) {
    let mut ids = BTreeSet::new();
    for threat in &contract.threats {
        if !ids.insert(threat.id.clone()) {
            problems.push(format!("duplicate security threat {}", threat.id));
        }
        for (label, value) in [
            ("asset", &threat.asset),
            ("boundary", &threat.boundary),
            ("mitigation", &threat.mitigation),
            ("failure", &threat.failure),
            ("bound_or_proof", &threat.bound_or_proof),
        ] {
            require_text(
                &format!("security threat {} {label}", threat.id),
                value,
                problems,
            );
        }
        require_test("security threat", &threat.id, &threat.test_id, problems);
    }
    require_required_ids("security threats", &ids, REQUIRED_THREATS, problems);
}

fn validate_canonical_key(contract: &CanonicalKeyContract, problems: &mut Vec<String>) {
    if contract.codec_id != "hydracache.imap.reference-canonical-key.075.v1" {
        problems.push("canonical key contract has an unexpected reference codec id".into());
    }
    if contract.production_wire_identity != "unassigned"
        || contract.production_partition_hash != "unassigned"
    {
        problems.push("canonical key reference must not allocate production identities".into());
    }
    let mut ids = BTreeSet::new();
    for vector in &contract.vectors {
        if !ids.insert(vector.id.clone()) {
            problems.push(format!("duplicate canonical key vector {}", vector.id));
        }
        if vector.tenant.is_empty() || vector.namespace.is_empty() {
            problems.push(format!(
                "canonical key vector {} has empty identity",
                vector.id
            ));
        }
        if vector.namespace_generation == 0 {
            problems.push(format!(
                "canonical key vector {} has generation zero",
                vector.id
            ));
        }
        if vector.key_hex.len() % 2 != 0
            || vector.encoded_hex.is_empty()
            || vector.encoded_hex.len() % 2 != 0
            || !vector
                .key_hex
                .bytes()
                .chain(vector.encoded_hex.bytes())
                .all(|byte| byte.is_ascii_hexdigit())
        {
            problems.push(format!(
                "canonical key vector {} has invalid hex",
                vector.id
            ));
        }
        if vector.test_ids.is_empty() || vector.test_ids.iter().any(|id| id.trim().is_empty()) {
            problems.push(format!(
                "canonical key vector {} has no test ids",
                vector.id
            ));
        }
    }
    require_required_ids(
        "canonical key vectors",
        &ids,
        ["ascii-empty-key", "unicode-composed", "unicode-decomposed"],
        problems,
    );
}

fn require_exact_ids<const N: usize>(
    label: &str,
    actual: &BTreeSet<String>,
    required: [&str; N],
    problems: &mut Vec<String>,
) {
    require_required_ids(label, actual, required, problems);
    for id in actual {
        if !required.contains(&id.as_str()) {
            problems.push(format!("{label} unexpected id {id}"));
        }
    }
}

fn require_required_ids<const N: usize>(
    label: &str,
    actual: &BTreeSet<String>,
    required: [&str; N],
    problems: &mut Vec<String>,
) {
    for id in required {
        if !actual.contains(id) {
            problems.push(format!("{label} missing required id {id}"));
        }
    }
}

fn require_text(label: &str, value: &str, problems: &mut Vec<String>) {
    if value.trim().is_empty() {
        problems.push(format!("{label} must not be empty"));
    }
}

fn require_test(kind: &str, id: &str, test_id: &str, problems: &mut Vec<String>) {
    if test_id.trim().is_empty() {
        problems.push(format!("{kind} {id} has a missing test id"));
    }
}

pub fn contract_dir(root: &Path) -> PathBuf {
    root.join("docs/testing/imap/0.75")
}

pub fn problem_counts_by_prefix(problems: &[String]) -> BTreeMap<&str, usize> {
    let mut counts = BTreeMap::new();
    for problem in problems {
        let prefix = problem.split_whitespace().next().unwrap_or("unknown");
        *counts.entry(prefix).or_insert(0) += 1;
    }
    counts
}
