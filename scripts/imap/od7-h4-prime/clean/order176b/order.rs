//! Fixed inputs and phase selection for the clean §176b test overlay.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use super::super::measurement::paced_offset;
use super::*;
use schedule::{CellPlan, Placement, Slot};

const MATRIX: &[u8] = include_bytes!("order176b_inputs/matrix.csv");
const MATRIX_SHA: &str = "065c39355a369882f8f34203a2773bf9dace4019af8fd68a6a784b89a38d39a9";
const ORDINAL: &[u8] = include_bytes!("order176b_inputs/order.csv");
const ORDER_SHA: &str = "aeb3a8e64997971b769166658bed127286858fe0f2d1b659784200b36a6fd196";
const SOURCE_SHA: &str = "728854a2fdb5ff438640acaa224902afb89e4f8935e5fbb1cb306ad1c09ce525";
const ARCHIVED: &[u8] = include_bytes!("order176b_inputs/plan.json");
const REFERENCE: &[u8] = include_bytes!("order176b_inputs/owners-reference.json");
pub(in super::super) const POSITION_ENV: &str = "HC_OD7_ORDER176B_POSITION";
const MAP_SHA: &str = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77";

#[derive(Clone, Debug, Eq, PartialEq, Serialize)]
pub(in super::super) struct Position {
    position: &'static str,
    phase: &'static str,
    traversal: usize,
    variant: &'static str,
    block_order: &'static str,
    warmup: usize,
    measured: usize,
}

impl Position {
    fn stage(&self) -> Stage {
        match self.phase {
            "calibration" => Stage::Calibration,
            "aa" => Stage::Aa,
            "comparison" => Stage::PolicyComparison,
            _ => unreachable!("checked by parse_matrix"),
        }
    }

    pub(in super::super) fn from_env() -> Result<Option<Self>, String> {
        match std::env::var(POSITION_ENV) {
            Err(std::env::VarError::NotPresent) => Ok(None),
            Err(_) => Err("invalid order 176b position encoding".into()),
            Ok(id) => select(&id).map(Some),
        }
    }

    pub(in super::super) fn binding(&self) -> Value {
        json!({"schema_version":1, "diagnostic_only":true, "qualification":false,
          "matrix_sha256":MATRIX_SHA, "ordinal_sha256":ORDER_SHA,
          "source_sha256":SOURCE_SHA, "position":self})
    }

    pub(in super::super) fn check_roster(
        &self,
        roster: &fixed_owners::Roster,
        map: &str,
    ) -> Result<(), String> {
        if map != MAP_SHA || *roster != archived_roster()? {
            return Err("wrong roster or map for §176b".into());
        }
        Ok(())
    }

    fn validate(&self, cfg: &Config, selected: Variant) -> Result<(), String> {
        cfg.validate_plan(selected)?;
        if selected != Variant::E
            || cfg.quickack_variant != Some(Variant::E)
            || cfg.observation_sensors != Some(Sensors::Off)
            || cfg.kind != Kind::OwnerGet
            || cfg.arm_a.generator != Generator::Linux
            || cfg.arm_a != cfg.arm_b
            || cfg.arm_a.marked
            || !cfg.network.isolated()
            || cfg.stage != self.stage()
            || cfg.order != self.block_order
            || cfg.warmup_operations != self.warmup
            || cfg.operations_per_block != self.measured
        {
            return Err("configuration differs from the selected §176b matrix position".into());
        }
        Ok(())
    }
}

fn parse_matrix(bytes: &'static [u8]) -> Result<Vec<Position>, String> {
    if crate::sha256_hex(bytes) != MATRIX_SHA {
        return Err("matrix SHA-256 differs".into());
    }
    let raw = std::str::from_utf8(bytes).map_err(|e| e.to_string())?;
    let mut lines = raw.lines();
    if lines.next()
        != Some(
            "position,phase,traversal,variant,block_order,warmup,measured,policy,generator,sensors",
        )
    {
        return Err("matrix header differs".into());
    }
    let mut positions = Vec::new();
    for line in lines {
        let fields = line.split(',').collect::<Vec<_>>();
        let [position, phase, traversal, variant, block_order, warmup, measured, "E", "linux", "off"] =
            fields.as_slice()
        else {
            return Err("malformed position row".into());
        };
        if !matches!(*phase, "calibration" | "aa" | "comparison")
            || !matches!(*variant, "original" | "cap4")
        {
            return Err("unknown phase or variant".into());
        }
        let number = |value: &str| value.parse::<usize>().map_err(|e| e.to_string());
        positions.push(Position {
            position,
            phase,
            traversal: number(traversal)?,
            variant,
            block_order,
            warmup: number(warmup)?,
            measured: number(measured)?,
        });
    }
    if positions.len() != 14
        || positions
            .iter()
            .map(|p| p.position)
            .collect::<std::collections::BTreeSet<_>>()
            .len()
            != positions.len()
    {
        return Err("expected 14 unique positions".into());
    }
    Ok(positions)
}

fn select(id: &str) -> Result<Position, String> {
    parse_matrix(MATRIX)?
        .into_iter()
        .find(|pos| pos.position == id)
        .ok_or_else(|| format!("unknown §176b position {id:?}"))
}

pub(super) fn validate_configuration(
    cfg: &Config,
    variant: Variant,
) -> Result<Option<Position>, String> {
    let position = Position::from_env()?;
    if let Some(position) = &position {
        position.validate(cfg, variant)?;
    }
    Ok(position)
}

pub(in super::super) fn phase_plans<'a>(
    placement: &'a Placement,
    operations: usize,
    selection: Option<&Position>,
) -> Result<PhasePlans<'a>, String> {
    let original = CellPlan::build(
        placement,
        ("read", "owner", PAYLOAD_BYTES),
        "h4-ax42",
        SEED,
        if selection.is_some() {
            FULL_COUNT
        } else {
            operations
        },
    )?;
    let Some(selection) = selection else {
        return Ok(PhasePlans {
            measurement: original,
            warmup: None,
            original_by_ordinal: None,
        });
    };
    let placement_expected = archived_placement()?;
    if placement.members != placement_expected.members
        || placement.primary != placement_expected.primary
        || placement.leader.node_id != placement_expected.leader.node_id
        || placement.leader.term != 1
        || operations != selection.measured
    {
        return Err("runtime primary placement, leader or measured length differs".into());
    }
    let order = parse_permutation(&original, ORDINAL)?;
    let order = if selection.variant == "cap4" {
        order
    } else {
        (0..FULL_COUNT).collect()
    };
    let selected = order[..operations].to_vec();
    let mut prefix = selected.clone();
    prefix.sort_unstable();
    if prefix.into_iter().ne(0..operations) {
        return Err("measurement prefix no longer contains the same operations".into());
    }
    let original_warmup = CellPlan {
        slots: original.slots[..selection.warmup].to_vec(),
        keys: original.keys.clone(),
        ..original
    };
    let measurement = CellPlan {
        slots: selected
            .iter()
            .enumerate()
            .map(|(id, &source)| Slot {
                id,
                ..original.slots[source].clone()
            })
            .collect(),
        ..original
    };
    Ok(PhasePlans {
        measurement,
        warmup: Some(original_warmup),
        original_by_ordinal: Some(selected),
    })
}

pub(in super::super) struct PhasePlans<'a> {
    pub(in super::super) measurement: CellPlan<'a>,
    pub(in super::super) warmup: Option<CellPlan<'a>>,
    original_by_ordinal: Option<Vec<usize>>,
}

impl<'a> PhasePlans<'a> {
    pub(in super::super) fn choose(&self, block: &fixed_owners::Block) -> &CellPlan<'a> {
        if block.prefix {
            self.warmup.as_ref().unwrap_or(&self.measurement)
        } else {
            &self.measurement
        }
    }

    fn mapping(&self) -> Option<Value> {
        self.original_by_ordinal.as_ref().map(|forward| {
            let mut inverse = vec![0; forward.len()];
            for (slot, &old) in forward.iter().enumerate() {
                inverse[old] = slot;
            }
            json!({"original_by_ordinal":forward,"ordinal_by_original":inverse,
                "scheduled_ns":offsets(forward.len()),
                "warmup_scheduled_ns":offsets(self.warmup.as_ref().unwrap().slots.len())})
        })
    }

    pub(in super::super) fn receipts(&self) -> Value {
        json!({"warmup_sha256":self.warmup.as_ref().map(CellPlan::digest),
            "measurement_sha256":self.measurement.digest()})
    }
}

fn offsets(n: usize) -> Vec<u64> {
    (0..n)
        .map(|id| paced_offset(RATE, id as u64).as_nanos() as u64)
        .collect()
}

fn parse_permutation(plan: &CellPlan<'_>, bytes: &[u8]) -> Result<Vec<usize>, String> {
    if crate::sha256_hex(bytes) != ORDER_SHA {
        return Err("ordinal SHA-256 differs".into());
    }
    let mut lines = std::str::from_utf8(bytes)
        .map_err(|e| e.to_string())?
        .lines();
    if lines.next() != Some("proposed_ordinal,original_id,owner,partition,use_index") {
        return Err("ordinal header differs".into());
    }
    let mut selected = Vec::new();
    let mut seen = vec![false; FULL_COUNT];
    let mut last = [None; 3];
    let mut previous = None;
    let mut streak = 0;
    for (number, line) in lines.enumerate() {
        let fields = line
            .split(',')
            .map(str::parse::<usize>)
            .collect::<Result<Vec<_>, _>>()
            .map_err(|e| e.to_string())?;
        let [id, source, owner, partition, round] = fields.as_slice() else {
            return Err("invalid ordinal row".into());
        };
        let slot = plan.slots.get(*source).ok_or("unknown original ID")?;
        let target = plan.slots.get(number).ok_or("too many ordinals")?;
        if number != *id
            || slot.id != *source
            || slot.endpoint != slot.owner
            || slot.owner >= 3
            || slot.owner != *owner
            || slot.partitions.as_slice() != [*partition]
            || slot.use_index != *round as u64
            || slot.use_index != target.use_index
            || slot.operation != schedule::Operation::Get
            || !slot.predecessors.is_empty()
            || std::mem::replace(&mut seen[*source], true)
            || last[*owner]
                .replace(*source)
                .is_some_and(|id| id >= *source)
        {
            return Err(format!(
                "invalid slot, duplicate, round or owner order at {number}"
            ));
        }
        streak = if previous == Some(*owner) {
            streak + 1
        } else {
            1
        };
        previous = Some(*owner);
        if *owner != 2 && streak > 4 {
            return Err("follower streak exceeds four".into());
        }
        selected.push(*source);
    }
    if seen.iter().any(|entry| !entry) {
        return Err("ordinal list is incomplete".into());
    }
    Ok(selected)
}

#[derive(Deserialize)]
struct ArchivedPlacement {
    members: Vec<schedule::Member>,
    leader: crate::imap_od7_read_refusal::Leader,
    primary: Vec<usize>,
}

fn archived_placement() -> Result<Placement, String> {
    #[derive(Deserialize)]
    struct ArchivedPlan {
        placement: ArchivedPlacement,
    }
    let ArchivedPlan { placement } = serde_json::from_slice(ARCHIVED).map_err(|e| e.to_string())?;
    Ok(Placement {
        members: placement.members,
        leader: placement.leader,
        primary: placement.primary,
    })
}

fn archived_roster() -> Result<fixed_owners::Roster, String> {
    let source: Value = serde_json::from_slice(REFERENCE).map_err(|e| e.to_string())?;
    serde_json::from_value(source["reference"]["roster"].clone()).map_err(|e| e.to_string())
}

pub(in super::super) fn export_runtime(
    output: &Path,
    position: &Position,
    plans: &PhasePlans<'_>,
) -> Result<(), String> {
    let warmup = plans.warmup.as_ref().ok_or("missing separate warmup")?;
    fixed_owners::save(&output.join("warmup-plan.json"), warmup)?;
    fixed_owners::save(
        &output.join("order176b.json"),
        &json!({
            "binding":position.binding(),"plans":plans.receipts(),"mapping":plans.mapping(),
            "initial_epoch":plans.measurement.placement.leader.epoch,
            "diagnostic_only":true,"qualification":false
        }),
    )
}

mod tests {
    use super::*;

    pub(super) fn config(position: &Position) -> Config {
        let arm = Arm {
            generator: Generator::Linux,
            marked: false,
        };
        Config {
            schema_version: 2,
            quickack_variant: Some(Variant::E),
            observation_sensors: Some(Sensors::Off),
            kind: Kind::OwnerGet,
            stage: position.stage(),
            arm_a: arm,
            arm_b: arm,
            order: position.block_order.into(),
            operations_per_block: position.measured,
            warmup_operations: position.warmup,
            evidence_dir: PathBuf::from("/tmp/order176b-evidence"),
            private_root: PathBuf::from("/tmp/order176b-private"),
            network: Network::PrivateNetns {
                namespace_inode: 2,
                host_namespace_inode: 1,
                netem_hook: PathBuf::new(),
            },
            control: Control {
                stop_file: Some("/tmp/order176b-stop".into()),
                placement_request: Some("/tmp/order176b-request".into()),
                placement_ready: Some("/tmp/order176b-ready".into()),
                placement_post_request: Some("/tmp/order176b-post-request".into()),
                placement_post_ready: Some("/tmp/order176b-post-ready".into()),
                pacer_cpu: Some(cpu::PACER_CPU),
            },
        }
    }

    fn export(output: &Path) -> Result<(), String> {
        let roster = archived_roster()?;
        let placement = archived_placement()?;
        let mut positions = Vec::new();
        let mut plans_index = BTreeMap::new();
        let mut maps_index = BTreeMap::new();
        let mut contract_hashes = std::collections::BTreeSet::new();
        let mut apps = 0;
        for position in parse_matrix(MATRIX)? {
            let cfg = config(&position);
            position.validate(&cfg, Variant::E)?;
            position.check_roster(&roster, MAP_SHA)?;
            let plans = phase_plans(&placement, cfg.operations_per_block, Some(&position))?;
            let blocks = cfg.fixed_blocks();
            let phase = |block: &fixed_owners::Block| {
                let plan = plans.choose(block);
                let contract = fixed_owners::plan_contract(block, &roster, plan)?;
                Ok::<_, String>(json!({"block":block,"contract":contract}))
            };
            let mut records = Vec::new();
            for (index, pair) in blocks.chunks_exact(2).enumerate() {
                assert!(pair[0].prefix && !pair[1].prefix);
                let warmup = phase(&pair[0])?;
                let measurement = phase(&pair[1])?;
                for value in [&warmup, &measurement] {
                    apps += 1;
                    contract_hashes.insert(
                        value["contract"]["schedule_sha256"]
                            .as_str()
                            .unwrap()
                            .to_owned(),
                    );
                }
                records.push(json!({"index":index,"label":pair[1].dispatch["label"],
                    "warmup":warmup,"measurement":measurement}));
            }
            for plan in [plans.warmup.as_ref().unwrap(), &plans.measurement] {
                plans_index
                    .entry(plan.digest())
                    .or_insert_with(|| serde_json::to_value(plan).unwrap());
            }
            maps_index
                .entry(plans.measurement.digest())
                .or_insert_with(|| {
                    let mut mapping = plans.mapping().expect("selected position has ordinal maps");
                    mapping
                        .as_object_mut()
                        .unwrap()
                        .remove("warmup_scheduled_ns");
                    mapping
                });
            let mut record = serde_json::to_value(&position).unwrap();
            record["binding"] = position.binding();
            record["plans"] = plans.receipts();
            record["blocks"] = json!(records);
            positions.push(record);
        }
        assert_eq!(
            (positions.len(), apps, contract_hashes.len()),
            (14, 208, 108)
        );
        fixed_owners::save(
            &output.join("positions.json"),
            &json!({"schema_version":1, "diagnostic_only":true,
            "qualification":false, "execution_authorized":false,"matrix_sha256":MATRIX_SHA,
            "contract_applications":apps,"unique_contracts":112,"unique_schedule_hashes":contract_hashes.len(),
            "observed_archive_epoch":placement.leader.epoch,"positions":positions}),
        )?;
        fixed_owners::save(&output.join("plans.json"), &plans_index)?;
        fixed_owners::save(
            &output.join("order.json"),
            &json!({"measurement":maps_index,
            "warmup":{"271":offsets(271),"1024":offsets(1024)}}),
        )
    }

    #[test]
    #[ignore = "writes §176b dry-run contracts to an explicit empty local directory"]
    fn od7_order176b_dry_run() {
        let path = PathBuf::from(
            std::env::var_os("HC_OD7_ORDER176B_OUTPUT").expect("explicit output path"),
        );
        assert!(
            validate_absolute(&path) && path.is_dir() && path.read_dir().unwrap().next().is_none()
        );
        export(&path).unwrap();
        seal(&path).unwrap();
    }

    #[test]
    #[ignore = "checks a local offline fixed-owner reference without starting processes"]
    fn od7_order176b_reference_admission() {
        let config = PathBuf::from(
            std::env::var_os("HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG")
                .expect("explicit test configuration"),
        );
        let output = PathBuf::from(
            std::env::var_os("HC_OD7_ORDER176B_OUTPUT").expect("explicit local output directory"),
        );
        assert!(validate_absolute(&output) && output.is_dir());
        assert!(output.read_dir().unwrap().next().is_none());
        let blocks = fixed_registration(&config, Variant::from_env().unwrap()).unwrap();
        assert!(fixed_owners::Admission::from_env(&output, &blocks)
            .expect("fixed reference admission")
            .is_some());
    }

    #[test]
    fn od7_order176b_rejects_bad_inputs() {
        let pos = select("aa-2-cap4").unwrap();
        let peer = select("aa-3-cap4").unwrap();
        let mut cfg = config(&pos);
        assert!(pos.validate(&cfg, Variant::E).is_ok());
        assert_ne!(pos.binding(), peer.binding());
        assert!(select("aa-2").is_err());
        assert!(parse_matrix(b"bad matrix").is_err());
        assert!(pos
            .check_roster(&archived_roster().unwrap(), "wrong")
            .is_err());
        cfg.stage = Stage::PolicyComparison;
        assert!(pos.validate(&cfg, Variant::E).is_err());
        cfg.stage = Stage::Aa;
        cfg.order = "ABBABAAB".into();
        assert!(pos.validate(&cfg, Variant::E).is_err());
        cfg.order = pos.block_order.into();
        assert!(pos.validate(&cfg, Variant::B).is_err());
        cfg.warmup_operations = 271;
        assert!(pos.validate(&cfg, Variant::E).is_err());
        let mut placement = archived_placement().unwrap();
        let original = phase_plans(&placement, FULL_COUNT, Some(&pos)).unwrap();
        let roster = archived_roster().unwrap();
        let block = cfg.fixed_blocks().remove(0);
        let good = fixed_owners::plan_contract(&block, &roster, original.warmup.as_ref().unwrap())
            .unwrap();
        let bad = fixed_owners::plan_contract(&block, &roster, &original.measurement).unwrap();
        assert_ne!(good, bad);
        assert!(parse_permutation(&original.measurement, b"wrong order").is_err());
        placement.leader.term += 1;
        assert!(phase_plans(&placement, FULL_COUNT, Some(&pos)).is_err());
    }
}
