//! Bound entry to the existing isolated S2 diagnostic runner.

use std::io::{Read, Write};

use super::*;

include!("imap_od7_176e_build_id.rs");

const SCOPE: &str = "order176e-s2-diagnostic";
const MAX_DOC: u64 = 1 << 20;
const CONFIG: &str = "HYDRACACHE_OD7_H4_AX42_CONFIG";
const REGISTER_CFG: &str = "HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG";
const COMMON_KEYS: &[&str] = &[
    "schema_version",
    "scope",
    "diagnostic_only",
    "qualification",
    "source_sha256",
    "overlay_sha256",
    "matrix_sha256",
    "build",
];

pub(super) struct Permit {
    issue: Value,
    authority_sha256: String,
    issue_sha256: String,
    plans: Value,
}

pub(super) struct Prepared {
    pub(super) blocks: Vec<fixed_owners::Block>,
    pub(super) admission: fixed_owners::Admission,
    pub(super) plans: Value,
}

fn need(ok: bool, message: impl Into<String>) -> Result<(), String> {
    if ok {
        Ok(())
    } else {
        Err(message.into())
    }
}

fn variable(name: &str) -> Result<String, String> {
    std::env::var(name).map_err(|error| format!("{name}: {error}"))
}

fn pin(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn field_pin(row: &Value, name: &str) -> Result<String, String> {
    row[name]
        .as_str()
        .filter(|s| pin(s))
        .map(str::to_owned)
        .ok_or_else(|| format!("{name} needs a lowercase SHA-256"))
}

fn exact_keys(row: &Value, keys: &[&str], extra: &[&str], label: &str) -> Result<(), String> {
    let o = row
        .as_object()
        .ok_or_else(|| format!("{label} must be a JSON object"))?;
    need(
        o.len() == keys.len() + extra.len()
            && keys.iter().chain(extra).all(|key| o.contains_key(*key)),
        format!("{label} has unexpected or missing fields"),
    )
}

fn common(row: &Value, extra: &[&str], label: &str) -> Result<(), String> {
    exact_keys(row, COMMON_KEYS, extra, label)?;
    need(
        row["schema_version"] == 1
            && row["scope"] == SCOPE
            && row["diagnostic_only"] == true
            && row["qualification"] == false,
        format!("{label} has the wrong diagnostic scope"),
    )?;
    need(
        row["source_sha256"] == SOURCE
            && row["overlay_sha256"] == OVERLAY
            && row["matrix_sha256"] == MATRIX,
        format!("{label} build inputs differ"),
    )?;
    let build = &row["build"];
    exact_keys(
        build,
        &["harness_sha256", "daemon_sha256"],
        &[],
        "build identity",
    )?;
    field_pin(build, "harness_sha256")?;
    field_pin(build, "daemon_sha256")?;
    Ok(())
}

fn read_doc(path: &Path) -> Result<Vec<u8>, String> {
    need(
        validate_absolute(path)
            && !path.is_symlink()
            && path.is_file()
            && path.canonicalize().ok().as_deref() == Some(path),
        "gate input must be a canonical regular file",
    )?;
    let mut raw = Vec::new();
    fs::File::open(path)
        .map_err(|e| e.to_string())?
        .take(MAX_DOC + 1)
        .read_to_end(&mut raw)
        .map_err(|e| e.to_string())?;
    need(raw.len() as u64 <= MAX_DOC, "oversized gate input")?;
    Ok(raw)
}

fn pinned_doc(kind: &str) -> Result<(Value, String), String> {
    let prefix = format!("HC_OD7_ORDER176E_{kind}");
    let expected = variable(&format!("{prefix}_SHA256"))?;
    need(pin(&expected), format!("{kind} needs a valid hash pin"))?;
    let raw = read_doc(Path::new(&variable(&prefix)?))?;
    need(
        crate::sha256_hex(&raw) == expected,
        format!("{kind} SHA-256 differs"),
    )?;
    let json = serde_json::from_slice(&raw).map_err(|err| format!("{kind}: {err}"))?;
    Ok((json, expected))
}

fn config_pair(cfg_path: &Path, config_bytes: &[u8]) -> Result<String, String> {
    need(
        cfg_path == Path::new(&variable(REGISTER_CFG)?),
        "runtime and registration config paths differ",
    )?;
    // Ensure the registration path is canonical. Preserve exactly the bytes already parsed.
    need(
        validate_absolute(cfg_path)
            && cfg_path.canonicalize().ok().as_deref() == Some(cfg_path)
            && cfg_path.is_file()
            && !cfg_path.is_symlink()
            && config_bytes.len() as u64 <= MAX_DOC,
        "invalid config path",
    )?;
    Ok(crate::sha256_hex(config_bytes))
}

fn identity(position: &order176b::Position) -> Result<(String, Value), String> {
    let binding = position.binding();
    let id = binding["position"]["position"]
        .as_str()
        .ok_or("missing matrix position id")?
        .to_owned();
    Ok((id, binding))
}

fn registration_plans(registration: &Value, target: &order176b::Position) -> Result<Value, String> {
    common(registration, &["positions"], "registration")?;
    let rows = registration["positions"]
        .as_array()
        .ok_or("registration positions must be an array")?;
    let expected = order176b::pinned_positions()?;
    need(
        rows.len() == expected.len(),
        "registration must contain all 14 positions exactly once",
    )?;
    let placement = order176b::archived_placement()?;
    let mut active = None;
    for (row, position) in rows.iter().zip(expected) {
        exact_keys(
            row,
            &["position", "binding", "plans"],
            &[],
            "registration position",
        )?;
        let (id, binding) = identity(&position)?;
        need(
            row["position"] == id && row["binding"] == binding,
            "registration position order or binding differs",
        )?;
        let length = usize::try_from(
            binding["position"]["measured"]
                .as_u64()
                .ok_or("missing measured length")?,
        )
        .map_err(|e| e.to_string())?;
        let plans = order176b::phase_plans(&placement, length, Some(&position))?.receipts();
        need(
            row["plans"] == plans,
            format!("registered full phase plans differ for {id}"),
        )?;
        if &position == target {
            active = Some(plans);
        }
    }
    active.ok_or("selected position absent from registration".into())
}

pub(super) fn verify_issue(
    cfg: &Config,
    path: &Path,
    raw: &[u8],
    position: &order176b::Position,
) -> Result<Permit, String> {
    need(
        cfg.network.isolated() && cfg.control.pacer_cpu == Some(cpu::PACER_CPU),
        "issued path requires the isolated Linux plan and pinned pacer CPU",
    )?;
    let config_sha256 = config_pair(path, raw)?;
    let (id, _) = identity(position)?;
    let (issue, issue_sha256) = pinned_doc("ISSUE")?;
    common(
        &issue,
        &[
            "issued",
            "position",
            "authority_sha256",
            "registration_sha256",
            "config_sha256",
            "reference_sha256",
        ],
        "issue",
    )?;
    need(
        issue["issued"] == true && issue["position"] == id,
        "run is not issued for this position",
    )?;
    need(
        issue["config_sha256"] == config_sha256,
        "issued runtime config differs",
    )?;
    field_pin(&issue, "reference_sha256")?;
    let (authority, authority_sha256) = pinned_doc("AUTHORITY")?;
    common(
        &authority,
        &["externally_authorized", "registration_sha256"],
        "authority",
    )?;
    need(
        authority["externally_authorized"] == true && issue["authority_sha256"] == authority_sha256,
        "missing issued diagnostic authority",
    )?;
    let (registration, registration_sha256) = pinned_doc("REGISTRATION")?;
    need(
        issue["registration_sha256"] == registration_sha256
            && authority["registration_sha256"] == registration_sha256,
        "issue and authority must bind the same registration",
    )?;
    need(
        issue["build"] == authority["build"] && issue["build"] == registration["build"],
        "issued, authorized and registered builds differ",
    )?;
    let plans = registration_plans(&registration, position)?;
    Ok(Permit {
        issue,
        authority_sha256,
        issue_sha256,
        plans,
    })
}

fn bound_admission(
    cfg: &Config,
    position: &order176b::Position,
    output: &Path,
    reference_sha256: &str,
) -> Result<Prepared, String> {
    let blocks = cfg.fixed_blocks();
    let admission = fixed_owners::Admission::from_bound_env(output, &blocks, reference_sha256)?;
    position.check_roster(&admission.roster(), &admission.stamp().map_sha256)?;
    let placement = order176b::archived_placement()?;
    let planned = order176b::phase_plans(&placement, cfg.operations_per_block, Some(position))?;
    let phases = blocks
        .iter()
        .map(|block| (block, planned.choose(block)))
        .collect::<Vec<_>>();
    admission.check_bound_plans(&phases)?;
    Ok(Prepared {
        blocks,
        admission,
        plans: planned.receipts(),
    })
}

pub(super) fn prepare_issued(cfg: &Config, permit: Permit) -> Result<Prepared, String> {
    let parent = cfg
        .evidence_dir
        .parent()
        .ok_or("evidence needs an attempt root")?;
    need(
        parent.canonicalize().map_err(|e| e.to_string())? == parent,
        "issued evidence requires a canonical attempt root",
    )?;
    let consumed = parent.join("order176e-consumed.json");
    need(
        !consumed.exists() && !consumed.is_symlink(),
        "issued position was already used",
    )?;
    let position = order176b::validate_configuration(cfg, Variant::from_env()?)?
        .ok_or("missing issued position binding")?;
    let (id, _) = identity(&position)?;
    need(
        permit.issue["position"] == id,
        "issued position changed before admission",
    )?;
    let reference = field_pin(&permit.issue, "reference_sha256")?;
    let result = bound_admission(cfg, &position, &cfg.evidence_dir, &reference)?;
    need(
        result.admission.issued_build() == permit.issue["build"],
        "current binaries differ from issue",
    )?;
    need(
        result.plans == permit.plans,
        "verified native phase plans differ from registration",
    )?;
    let receipt = json!({
        "schema_version":1,"scope":SCOPE,"mode":"issued-s2","diagnostic_only":true,
        "qualification":false,"issued":true,"synthetic":false,"position":id,
        "config_sha256":permit.issue["config_sha256"],"reference_sha256":reference,
        "registration_sha256":permit.issue["registration_sha256"],
        "authority_sha256":permit.authority_sha256,"issue_sha256":permit.issue_sha256,
        "source_sha256":SOURCE,"overlay_sha256":OVERLAY,"matrix_sha256":MATRIX,
        "build":result.admission.issued_build(),"plans":result.plans
    });
    let mut marker = fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(consumed)
        .map_err(|e| format!("issued position cannot be consumed: {e}"))?;
    serde_json::to_writer(&mut marker, &receipt).map_err(|e| e.to_string())?;
    marker
        .flush()
        .and_then(|_| marker.sync_all())
        .map_err(|e| e.to_string())?;
    write_json(&cfg.evidence_dir.join("order176e-issue.json"), &receipt)?;
    Ok(result)
}

fn preflight(output: &Path) -> Result<(), String> {
    let path = PathBuf::from(variable(CONFIG)?);
    let raw = read_doc(&path)?;
    let config_sha256 = config_pair(&path, &raw)?;
    need(
        variable("HC_OD7_ORDER176E_CONFIG_SHA256")? == config_sha256,
        "preflight config SHA-256 differs",
    )?;
    let cfg: Config = serde_json::from_slice(&raw).map_err(|e| e.to_string())?;
    let position = order176b::validate_configuration(&cfg, Variant::from_env()?)?
        .ok_or("preflight requires a matrix position")?;
    need(
        cfg.control.pacer_cpu == Some(cpu::PACER_CPU),
        "preflight pacer CPU differs",
    )?;
    let reference = variable("HC_OD7_ORDER176E_REFERENCE_SHA256")?;
    need(
        pin(&reference),
        "preflight reference needs a valid hash pin",
    )?;
    let bound = bound_admission(&cfg, &position, output, &reference)?;
    let placement = order176b::archived_placement()?;
    let plans = order176b::phase_plans(&placement, cfg.operations_per_block, Some(&position))?;
    let position_id = identity(&position)?.0;
    fixed_owners::save(&output.join("plan.json"), &plans.measurement)?;
    order176b::export_runtime(output, &position, &plans)?;
    let stamp = bound.admission.stamp();
    let row = stamp.attach(json!({
        "scope":SCOPE,"mode":"offline-preflight","diagnostic_only":true,"qualification":false,
        "issued":false,"execution_authorized":false,"synthetic":true,
        "position":position_id,"binding":position.binding(),"plans":bound.plans,
        "stages_planned":bound.blocks.len(),"get_count":0,"preload_operations":0,
        "config_sha256":config_sha256,"source_sha256":SOURCE,"overlay_sha256":OVERLAY,"matrix_sha256":MATRIX,
        "build":bound.admission.issued_build(),"cpu":bound.admission.issued_cpu()
    }));
    write_json(&output.join("preflight.json"), &row)?;
    seal(output)
}

#[tokio::test]
#[ignore = "separately issued isolated §176e diagnostic, never used for offline exports"]
async fn od7_order176e_s2_issued() {
    let _guard = crate::async_daemon_process_guard().await;
    run_mode(false, true).await;
}

#[test]
#[ignore = "offline §176e preflight, no network or GET"]
fn od7_order176e_preflight() {
    let output = PathBuf::from(variable("HC_OD7_ORDER176E_OUTPUT").unwrap());
    assert!(
        validate_absolute(&output)
            && output.is_dir()
            && !output.is_symlink()
            && output.canonicalize().ok().as_deref() == Some(output.as_path())
            && output.read_dir().unwrap().next().is_none()
    );
    preflight(&output).expect("native offline order preflight");
}
