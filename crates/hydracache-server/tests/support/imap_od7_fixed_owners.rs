//! Preregistered physical owners for opt-in OD-7 owner GET fixtures.

use std::collections::{BTreeMap, BTreeSet};
use std::fs::{self, File, Metadata};
use std::io::{BufWriter, Read, Write};
use std::net::{Ipv4Addr, SocketAddr, TcpListener};
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use super::{
    ack_receipt::{Stamp, Variant},
    h4, schedule,
};
use schedule::PARTITIONS;

#[path = "imap_od7_fixed_owners_observation.rs"]
mod observation;
use observation::Observation;

#[cfg(feature = "od7-read-trace")]
#[path = "imap_od7_fixed_owners_polls.rs"]
mod polls;
#[cfg(feature = "od7-read-trace")]
pub(super) use polls::{execute_h4, save_successors};

const ENABLE: &str = "HYDRACACHE_OD7_FIXED_OWNERS";
const REFERENCE: &str = "HYDRACACHE_OD7_FIXED_OWNERS_REFERENCE";
const PORTS: &str = "HYDRACACHE_OD7_FIXED_OWNERS_PORTS";
const AX42: &str = "HYDRACACHE_OD7_FIXED_OWNERS_AX42_CONFIG";
const MEMBER_CPUS: &str = "HYDRACACHE_OD7_FIXED_OWNERS_MEMBER_CPUS";
const DEFAULT_PORTS: [u16; 12] = [
    24610, 24712, 24814, 24611, 24612, 24613, 24614, 24615, 24616, 24617, 24618, 24619,
];

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Roster {
    // Three member, three native client, three admin, then three HC/2 ports.
    ports: [u16; 12],
    pub(crate) identities: [String; 3],
}

impl Roster {
    fn new(ports: [u16; 12]) -> Result<Self, String> {
        if ports.contains(&0) || ports.iter().collect::<BTreeSet<_>>().len() != ports.len() {
            return Err("fixed owner roster needs 12 distinct nonzero ports".into());
        }
        Ok(Self {
            identities: std::array::from_fn(|slot| format!("member-127-0-0-1-{}", ports[slot])),
            ports,
        })
    }

    pub(crate) fn addresses(&self) -> [SocketAddr; 12] {
        self.ports
            .map(|port| SocketAddr::from((Ipv4Addr::LOCALHOST, port)))
    }

    pub(crate) fn reserve(&self) -> Result<Vec<TcpListener>, String> {
        // std's Unix TCP listener uses SO_REUSEADDR for TIME_WAIT. Each socket
        // must still bind exclusively while another listener is active.
        self.addresses()
            .into_iter()
            .enumerate()
            .map(|(slot, address)| {
                TcpListener::bind(address)
                    .map_err(|error| format!("fixed port slot {slot} ({address}): {error}"))
            })
            .collect()
    }

    fn slot(&self, identity: &str) -> Result<usize, String> {
        self.identities
            .iter()
            .position(|name| name == identity)
            .ok_or_else(|| format!("unknown fixed roster identity {identity}"))
    }

    fn bootstrap_slot(&self) -> usize {
        // Match the server's ordinary bootstrap nomination. Actual election
        // may differ and is independently checked from all live views.
        (0..3)
            .min_by_key(|&slot| hydracache::fnv1a64_bytes(self.identities[slot].as_bytes()).max(1))
            .expect("nonempty fixed roster")
    }
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Pair {
    primary: usize,
    backup: usize,
}

#[derive(Debug, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Block {
    pub(super) name: String,
    pub(super) phase: &'static str,
    pub(super) count: usize,
    pub(super) prefix: bool,
    pub(super) dispatch: Value,
}

impl Block {
    pub(super) fn build<'a>(
        &'a self,
        placement: &'a schedule::Placement,
    ) -> Result<schedule::CellPlan<'a>, String> {
        schedule::CellPlan::build(
            placement,
            ("read", "owner", 128),
            self.phase,
            75007,
            self.count,
        )
    }
}

#[derive(Debug, Clone, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Plan {
    ordered_keys_sha256: String,
    ordered_endpoints_sha256: String,
    schedule_sha256: String,
    k_histogram_by_endpoint: [BTreeMap<usize, usize>; 3],
    terminal_ids_by_endpoint: [usize; 3],
}

fn digest(value: &impl Serialize) -> String {
    crate::sha256_hex(&serde_json::to_vec(value).expect("serializable fixture contract"))
}

fn map_digest(roster: &Roster, leader_slot: usize, owners: &[Pair]) -> String {
    // JSON tuple with schema tag, slot-ordered ports and identities, the
    // leader slot, and partition-ordered pairs with named primary and backup.
    digest(&("od7-fixed-owners-v1", roster, leader_slot, owners))
}

fn plan_contract(
    block: &Block,
    roster: &Roster,
    plan: &schedule::CellPlan<'_>,
) -> Result<Plan, String> {
    if plan.phase != block.phase
        || plan.seed != 75007
        || plan.family != "read"
        || plan.route != "owner"
        || plan.payload_bytes != 128
        || plan.slots.len() < block.count
        || (!block.prefix && plan.slots.len() != block.count)
    {
        return Err(format!("{} has different H3.2 workload inputs", block.name));
    }
    let slots = &plan.slots[..block.count];
    let addresses = roster.addresses();
    let mut keys = Vec::with_capacity(slots.len());
    let mut endpoints = Vec::with_capacity(slots.len());
    let mut last = [None; 3];
    let mut histograms = std::array::from_fn(|_| BTreeMap::new());
    for (id, slot) in slots.iter().enumerate() {
        let [partition] = slot.partitions.as_slice() else {
            return Err("not a point GET".into());
        };
        if slot.id != id
            || *partition >= PARTITIONS
            || slot.endpoint >= 3
            || plan.placement.primary[*partition] != slot.owner
            || slot.owner != slot.endpoint
            || slot.operation != schedule::Operation::Get
            || !slot.predecessors.is_empty()
        {
            return Err(format!("{} has invalid GET route at id {id}", block.name));
        }
        let Some([key]) = plan.keys.get(*partition).map(Vec::as_slice) else {
            return Err("not a point key".into());
        };
        keys.push(key);
        endpoints.push(&addresses[9 + slot.endpoint]);
        if let Some(previous) = last[slot.endpoint].replace(id) {
            *histograms[slot.endpoint].entry(id - previous).or_default() += 1;
        }
    }
    let [Some(a), Some(b), Some(c)] = last else {
        return Err("missing endpoint terminal".into());
    };
    Ok(Plan {
        ordered_keys_sha256: digest(&keys),
        ordered_endpoints_sha256: digest(&endpoints),
        schedule_sha256: digest(&(block, slots)),
        k_histogram_by_endpoint: histograms,
        terminal_ids_by_endpoint: [a, b, c],
    })
}

#[derive(Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Build {
    harness_sha256: String,
    daemon_sha256: String,
}

#[derive(Debug, Eq, PartialEq)]
struct Binary {
    inode: u64,
    device: u64,
    size: u64,
    mtime: (i64, i64),
}

impl From<Metadata> for Binary {
    fn from(file: Metadata) -> Self {
        Self {
            inode: file.ino(),
            device: file.dev(),
            size: file.len(),
            mtime: (file.mtime(), file.mtime_nsec()),
        }
    }
}

fn binary(path: &Path) -> Result<(Binary, String), String> {
    let mut file = File::open(path).map_err(io_error)?;
    let id = Binary::from(file.metadata().map_err(io_error)?);
    let mut hash = Sha256::new();
    let mut buffer = vec![0; 128 * 1024];
    loop {
        let count = file.read(&mut buffer).map_err(io_error)?;
        if count == 0 {
            break;
        }
        hash.update(&buffer[..count]);
    }
    if id != Binary::from(file.metadata().map_err(io_error)?) {
        return Err("executable changed during hashing".into());
    }
    Ok((id, crate::hex_digest(&hash.finalize())))
}

fn build() -> Result<(Build, [Binary; 2]), String> {
    let (harness, harness_sha256) = binary(Path::new("/proc/self/exe"))?;
    let (daemon, daemon_sha256) = binary(Path::new(env!("CARGO_BIN_EXE_hydracache-server")))?;
    Ok((
        Build {
            harness_sha256,
            daemon_sha256,
        },
        [harness, daemon],
    ))
}

#[derive(Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
struct Cpu {
    harness: String,
    members: [String; 3],
    grid: Option<[String; 3]>,
}

fn affinity(pid: u32) -> Result<String, String> {
    let status = fs::read_to_string(format!("/proc/{pid}/status")).map_err(io_error)?;
    status
        .lines()
        .find_map(|line| line.strip_prefix("Cpus_allowed_list:"))
        .map(str::trim)
        .filter(|mask| !mask.is_empty())
        .map(str::to_owned)
        .ok_or_else(|| format!("missing CPU affinity for PID {pid}"))
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Reference {
    schema_version: u32,
    quickack_variant: Variant,
    roster: Roster,
    leader_slot: usize,
    owners: Vec<Pair>,
    map_sha256: String,
    blocks: Value,
    plans: BTreeMap<String, Plan>,
    build: Build,
    cpu: Cpu,
}

fn require_variant(reference: &Reference, selected: Variant) -> Result<(), String> {
    if reference.quickack_variant != selected {
        return Err("preregistered QUICKACK variant differs from selected variant".into());
    }
    Ok(())
}

fn require_adapter_variants(expected: Variant, actual: &[Variant]) -> Result<(), String> {
    if actual != [expected; 3] {
        return Err("runtime QUICKACK adapter variants differ from preregistration".into());
    }
    Ok(())
}

fn io_error(error: std::io::Error) -> String {
    error.to_string()
}

fn env_path(name: &str) -> Result<PathBuf, String> {
    let value = std::env::var_os(name).ok_or_else(|| format!("required {name}"))?;
    let path = PathBuf::from(value);
    if !path.is_absolute() {
        return Err(format!("{name} requires an absolute path"));
    }
    Ok(path)
}

pub(super) fn save(path: &Path, value: &impl Serialize) -> Result<(), String> {
    let file = File::create_new(path).map_err(|error| format!("{}: {error}", path.display()))?;
    let mut writer = BufWriter::new(file);
    serde_json::to_writer(&mut writer, value).map_err(|error| error.to_string())?;
    writer.flush().map_err(io_error)
}

fn enabled() -> Result<bool, String> {
    match std::env::var(ENABLE).as_deref() {
        Ok("1") if std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref() == Ok("1") => {
            Ok(true)
        }
        Err(std::env::VarError::NotPresent) if std::env::var_os(REFERENCE).is_none() => Ok(false),
        _ => Err(format!(
            "fixed owners require {ENABLE}=1 and the daemon process opt-in"
        )),
    }
}

fn required() -> Result<(), String> {
    if !enabled()? {
        return Err(format!("required {ENABLE}=1"));
    }
    Ok(())
}

fn env_ports() -> Result<Option<[u16; 12]>, String> {
    std::env::var_os(PORTS)
        .map(|value| {
            let raw = value.to_str().ok_or("invalid port list encoding")?;
            raw.split(',')
                .map(|part| part.parse::<u16>().map_err(|error| error.to_string()))
                .collect::<Result<Vec<_>, _>>()?
                .try_into()
                .map_err(|_| "need 12 comma-separated ports".into())
        })
        .transpose()
}

pub(crate) fn register() -> Result<(), String> {
    use crate::{ClusterReplicationStrategy, RendezvousClusterOwnership};

    required()?;
    let variant = Variant::from_env()?;
    let roster = Roster::new(env_ports()?.unwrap_or(DEFAULT_PORTS))?;
    let leader_slot = roster.bootstrap_slot();
    let names = roster.identities.to_vec();
    let members = crate::placement_members(&names);
    let owners = (0..PARTITIONS)
        .map(|id| {
            let replicas = RendezvousClusterOwnership
                .replicas_for_key(&format!("partition-{id}"), &members, 2)
                .ok_or("offline rendezvous placement is unavailable")?;
            let [backup] = replicas.backups.as_slice() else {
                return Err("offline backup is ambiguous".into());
            };
            Ok(Pair {
                primary: roster.slot(replicas.primary.as_str())?,
                backup: roster.slot(backup.as_str())?,
            })
        })
        .collect::<Result<Vec<_>, String>>()?;
    let placement = schedule::Placement {
        members: names
            .iter()
            .map(|node_id| schedule::Member {
                node_id: node_id.clone(),
                generation: 1,
            })
            .collect(),
        leader: crate::imap_od7_read_refusal::Leader {
            node_id: names[leader_slot].clone(),
            term: 1,
            epoch: 1,
        },
        primary: owners.iter().map(|pair| pair.primary).collect(),
    };
    let blocks = match std::env::var_os(AX42) {
        None => h4::owner_blocks(),
        #[cfg(feature = "od7-read-trace")]
        Some(path) => super::h4_ax42::fixed_registration(Path::new(&path), variant)?,
        #[cfg(not(feature = "od7-read-trace"))]
        Some(_) => return Err("AX42 registration requires od7-read-trace".into()),
    };
    let plans = blocks
        .iter()
        .map(|block| {
            Ok((
                block.name.clone(),
                plan_contract(block, &roster, &block.build(&placement)?)?,
            ))
        })
        .collect::<Result<BTreeMap<_, _>, String>>()?;
    let harness = affinity(std::process::id())?;
    let member_cpus = match std::env::var_os(MEMBER_CPUS) {
        None => std::array::from_fn(|_| harness.clone()),
        Some(value) => value
            .to_str()
            .ok_or("invalid CPU list encoding")?
            .split(';')
            .map(str::to_owned)
            .collect::<Vec<_>>()
            .try_into()
            .map_err(|_| "need three semicolon-separated CPU masks")?,
    };
    let grid = blocks
        .first()
        .and_then(|block| serde_json::from_value(block.dispatch["grid_cpus"].clone()).ok());
    save(
        &env_path(REFERENCE)?,
        &Reference {
            schema_version: 2,
            quickack_variant: variant,
            map_sha256: map_digest(&roster, leader_slot, &owners),
            roster,
            leader_slot,
            owners,
            blocks: json!(blocks),
            plans,
            build: build()?.0,
            cpu: Cpu {
                harness,
                members: member_cpus,
                grid,
            },
        },
    )
}

pub(super) struct Admission {
    reference: Reference,
    reference_sha256: String,
    binaries: [Binary; 2],
    previous: Option<Observation>,
    output: PathBuf,
    grid_threads: Option<[(u32, u32, u64); 3]>,
}

impl Admission {
    pub(super) fn from_env(output: &Path, blocks: &[Block]) -> Result<Option<Self>, String> {
        if !enabled()? {
            if std::env::var_os(super::ack_receipt::VARIANT_ENV).is_some() {
                return Err("selecting QUICKACK requires fixed owner preregistration".into());
            }
            return Ok(None);
        }
        let raw = fs::read(env_path(REFERENCE)?).map_err(io_error)?;
        Self::from_raw(output, blocks, &raw).map(Some)
    }

    fn from_raw(output: &Path, blocks: &[Block], raw: &[u8]) -> Result<Self, String> {
        let reference_sha256 = crate::sha256_hex(raw);
        let result = Self::validated(output, blocks, raw, &reference_sha256);
        if let Err(error) = &result {
            save(
                &output.join("owners-reference-rejected.json"),
                &json!({"schema_version":2,
                "sha256":reference_sha256,"quickack_variant":Variant::from_env().ok(),"error":error}),
            )?;
        }
        result
    }

    fn validated(
        output: &Path,
        blocks: &[Block],
        raw: &[u8],
        reference_sha256: &str,
    ) -> Result<Self, String> {
        let reference: Reference =
            serde_json::from_slice(raw).map_err(|error| error.to_string())?;
        require_variant(&reference, Variant::from_env()?)?;
        if reference.schema_version != 2
            || reference.roster != Roster::new(reference.roster.ports)?
            || env_ports()?.is_some_and(|ports| ports != reference.roster.ports)
            || reference.leader_slot >= 3
            || reference.owners.len() != PARTITIONS
            || reference
                .owners
                .iter()
                .any(|pair| pair.primary >= 3 || pair.backup >= 3 || pair.primary == pair.backup)
            || reference.map_sha256
                != map_digest(&reference.roster, reference.leader_slot, &reference.owners)
            || reference.blocks != json!(blocks)
            || reference.plans.len() != blocks.len()
            || blocks
                .iter()
                .any(|block| !reference.plans.contains_key(&block.name))
        {
            return Err(
                "invalid reference or preregistered roster, owner map or block plan differs".into(),
            );
        }
        let (actual, binaries) = build()?;
        if reference.build != actual || reference.cpu.harness != affinity(std::process::id())? {
            return Err("preregistered build or harness CPU affinity differs".into());
        }
        save(
            &output.join("owners-reference.json"),
            &json!({"sha256":reference_sha256,"reference":reference}),
        )?;
        Ok(Self {
            reference,
            reference_sha256: reference_sha256.to_owned(),
            binaries,
            previous: None,
            output: output.to_owned(),
            grid_threads: None,
        })
    }

    pub(super) fn roster(&self) -> Roster {
        self.reference.roster.clone()
    }

    pub(super) fn stamp(&self) -> Stamp {
        Stamp {
            quickack_variant: self.reference.quickack_variant,
            reference_sha256: self.reference_sha256.clone(),
            map_sha256: self.reference.map_sha256.clone(),
        }
    }

    pub(super) fn variant(&self) -> Variant {
        self.reference.quickack_variant
    }

    #[cfg(feature = "od7-read-trace")]
    pub(super) fn bind_grid(&mut self, grid: [(u32, u32, u64); 3]) {
        self.grid_threads = Some(grid);
    }

    fn compare_plan(&self, name: &str, actual: &Plan) -> Result<(), String> {
        if self.reference.plans.get(name) != Some(actual) {
            return Err(format!(
                "{}: registered keys, endpoint order, schedule or k/terminal plan differs",
                name
            ));
        }
        Ok(())
    }

    fn check_plan(&self, block: &Block, plan: &schedule::CellPlan<'_>) -> Result<(), String> {
        let actual = plan_contract(block, &self.reference.roster, plan)?;
        self.compare_plan(&block.name, &actual)
    }

    pub(super) async fn check(
        &mut self,
        label: &str,
        cluster: &crate::MemberCluster,
        plans: &[(&Block, &schedule::CellPlan<'_>)],
    ) -> Result<schedule::Placement, String> {
        let roster = &self.reference.roster;
        let http = reqwest::Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(2))
            .build()
            .map_err(|error| error.to_string())?;
        let observed = observation::observe(&http, roster).await;
        let pids = cluster
            .daemons
            .iter()
            .map(|child| child.0.id())
            .collect::<Vec<_>>();
        let runtime = self.runtime(cluster, &pids);
        let adapter_variants = cluster
            .adapters
            .iter()
            .map(|adapter| Variant::from_policy(adapter.quickack_policy()))
            .collect::<Vec<_>>();
        let plan_receipts: BTreeMap<_, _> = plans
            .iter()
            .map(|(block, plan)| (block.name.as_str(), plan_contract(block, roster, plan)))
            .collect();
        let result = (|| {
            if cluster.spec.addresses != roster.addresses()
                || cluster.spec.names != roster.identities
            {
                return Err("running cluster uses different slot identity or listeners".into());
            }
            require_adapter_variants(self.variant(), &adapter_variants)?;
            runtime.as_ref().map_err(Clone::clone)?;
            let observed = observed.as_ref().map_err(Clone::clone)?;
            self.compare(observed)?;
            for (name, plan) in &plan_receipts {
                self.compare_plan(name, plan.as_ref().map_err(Clone::clone)?)?;
            }
            Ok::<(), String>(())
        })();
        let map_sha256 = observed
            .as_ref()
            .ok()
            .map(|observation| map_digest(roster, observation.leader_slot, &observation.owners));
        save(
            &self.output.join(format!("owners-{label}.json")),
            &json!({
                "schema_version":2,"boundary":label,"reference_sha256":self.reference_sha256,
                "quickack_variant":self.variant(),"adapter_variants":adapter_variants,
                "map_sha256":map_sha256,"observation":observed,"member_pids":pids,
            "harness_pid":std::process::id(),"runtime":runtime,"plans":plan_receipts,
                "passed":result.is_ok(),"error":result.as_ref().err(),
            }),
        )?;
        result?;
        let observed = observed?;
        let placement = observed.placement.clone();
        self.previous = Some(observed);
        Ok(placement)
    }

    fn compare(&self, observed: &Observation) -> Result<(), String> {
        let expected = &self.reference;
        if observed.leader_slot != expected.leader_slot {
            return Err(format!(
                "different leader slot: expected {}, observed {} ({})",
                expected.leader_slot, observed.leader_slot, observed.placement.leader.node_id
            ));
        }
        if map_digest(&expected.roster, observed.leader_slot, &observed.owners)
            != expected.map_sha256
            || observed.owners != expected.owners
        {
            return Err("actual primary/backup role map differs from preregistration".into());
        }
        if let Some(previous) = &self.previous {
            if previous.placement != observed.placement
                || previous
                    .pages
                    .iter()
                    .zip(&observed.pages)
                    .any(|(before, after)| before.sequence > after.sequence)
            {
                return Err(
                    "stale or changed term, epoch, member generation or observation sequence"
                        .into(),
                );
            }
        }
        Ok(())
    }

    fn runtime(&self, cluster: &crate::MemberCluster, pids: &[u32]) -> Result<Cpu, String> {
        for (index, pid) in std::iter::once(std::process::id())
            .chain(pids.iter().copied())
            .enumerate()
        {
            let live = Binary::from(fs::metadata(format!("/proc/{pid}/exe")).map_err(io_error)?);
            if live != self.binaries[usize::from(index > 0)] {
                return Err(format!("executable changed for PID {pid}"));
            }
        }
        if pids.len() != 3 || cluster.clients.len() != 3 {
            return Err("runtime roster or connection count changed".into());
        }
        let grid = self
            .grid_threads
            .map(|grid| {
                let mut masks = Vec::new();
                for (slot, (pid, tid, start)) in grid.into_iter().enumerate() {
                    let path = PathBuf::from(format!("/proc/{pid}/task/{tid}"));
                    let stat = fs::read_to_string(path.join("stat")).map_err(io_error)?;
                    let actual = stat
                        .rsplit_once(") ")
                        .and_then(|(_, data)| data.split_whitespace().nth(19))
                        .and_then(|field| field.parse::<u64>().ok());
                    if pid != pids[slot] || actual != Some(start) {
                        return Err(format!("grid thread identity changed in slot {slot}"));
                    }
                    masks.push(affinity(tid)?);
                }
                masks
                    .try_into()
                    .map_err(|_| "expected three grid thread masks".to_owned())
            })
            .transpose()?;
        let actual = Cpu {
            harness: affinity(std::process::id())?,
            members: [affinity(pids[0])?, affinity(pids[1])?, affinity(pids[2])?],
            grid,
        };
        if actual != self.reference.cpu {
            return Err(format!("CPU placement differs: {actual:?}"));
        }
        Ok(actual)
    }
}

pub(crate) async fn restarts() -> Result<(), String> {
    use futures_util::FutureExt as _;

    required()?;
    let output = env_path("HYDRACACHE_OD7_RUN_DIR")?;
    if output.read_dir().map_err(io_error)?.next().is_some() {
        return Err("restart evidence directory must be empty".into());
    }
    let blocks = h4::owner_blocks();
    let raw = fs::read(env_path(REFERENCE)?).map_err(io_error)?;
    let mut outcomes = Vec::new();
    for attempt in ["launch-a", "launch-b"] {
        let out = output.join(attempt);
        fs::create_dir(&out).map_err(io_error)?;
        let result = std::panic::AssertUnwindSafe(restart_attempt(
            &out,
            &blocks,
            &raw,
            attempt == "launch-a",
        ))
        .catch_unwind()
        .await
        .unwrap_or_else(|_| Err("fixed owner process fixture panicked".into()));
        let stop = result.is_err();
        outcomes.push((attempt, result));
        if stop {
            break;
        }
    }
    save(
        &output.join("verdict.json"),
        &json!({"schema_version":2,"registration":"offline",
        "quickack_variant":Variant::from_env().ok(),"reference_sha256":crate::sha256_hex(&raw),
        "map_sha256":serde_json::from_slice::<Reference>(&raw).ok().map(|reference| reference.map_sha256),
        "issued_gets":0,"issued_preload_puts":0,"attempts":outcomes, "passed":outcomes.len() == 2 && outcomes.iter().all(|(_, result)| result.is_ok())}),
    )?;
    outcomes
        .into_iter()
        .try_for_each(|(attempt, result)| result.map_err(|error| format!("{attempt}: {error}")))
}

async fn restart_attempt(
    output: &Path,
    blocks: &[Block],
    raw: &[u8],
    controls: bool,
) -> Result<(), String> {
    // The private journals share this filesystem. Preserve the same reserve
    // and daemon allowance as the local owner GET smoke.
    h4::space(output, 0, 64 * 1024 * 1024);
    let mut admission = Admission::from_raw(output, blocks, raw)?;
    if controls {
        let occupied = TcpListener::bind(admission.roster().addresses()[7]).map_err(io_error)?;
        let conflict = admission
            .roster()
            .reserve()
            .err()
            .ok_or("occupied port was accepted")?;
        save(
            &output.join("owners-port-conflict.json"),
            &json!({"slot":7,"error":conflict}),
        )?;
        if !conflict.contains("fixed port slot 7") {
            return Err(conflict);
        }
        drop(occupied);
    }
    let scratch = tempfile::Builder::new()
        .prefix("od7-fixed-private-")
        .tempdir_in(output.parent().unwrap())
        .map_err(io_error)?;
    let cluster = crate::MemberCluster::start_fixture(
        "od7-fixed-owners",
        &crate::pki(),
        crate::MemberOptions {
            artifact_root: Some(scratch.path().join("members")),
            fixed_owners: Some(admission.roster()),
            quickack_policy: Some(admission.variant().policy()),
            ..Default::default()
        },
    )
    .await;
    let placement = admission.check("initial", &cluster, &[]).await?;
    let plans = blocks
        .iter()
        .map(|block| block.build(&placement))
        .collect::<Result<Vec<_>, _>>()?;
    let registered = blocks.iter().zip(&plans).collect::<Vec<_>>();
    tokio::time::sleep(Duration::from_millis(500)).await;
    admission
        .check("before-blocks", &cluster, &registered)
        .await?;
    if controls {
        negative_controls(&mut admission, output, &blocks[0], &placement)?;
    }
    for &(block, plan) in &registered {
        admission
            .check(&format!("{}-block", block.name), &cluster, &[(block, plan)])
            .await?;
    }
    admission.check("final", &cluster, &registered).await?;
    Ok(())
}

fn negative_controls(
    admission: &mut Admission,
    output: &Path,
    block: &Block,
    placement: &schedule::Placement,
) -> Result<(), String> {
    let mut actual = admission
        .previous
        .take()
        .ok_or("missing live control baseline")?;
    admission.compare(&actual)?;
    let original = actual.owners[0];
    actual.owners[0] = Pair {
        primary: original.backup,
        backup: original.primary,
    };
    let swapped = admission
        .compare(&actual)
        .err()
        .ok_or("swapped roles were accepted")?;
    actual.owners[0] = original;
    let leader_slot = actual.leader_slot;
    actual.leader_slot = (leader_slot + 1) % 3;
    let leader = admission
        .compare(&actual)
        .err()
        .ok_or("different leader was accepted")?;
    actual.leader_slot = leader_slot;
    admission.previous = Some(actual.clone());
    actual.placement.leader.term += 1;
    let stale = admission
        .compare(&actual)
        .err()
        .ok_or("changed term was accepted")?;
    actual.placement.leader.term -= 1;
    actual.placement.leader.epoch += 1;
    let epoch = admission
        .compare(&actual)
        .err()
        .ok_or("changed epoch was accepted")?;
    actual.placement.leader.epoch -= 1;
    actual.placement.members[0].generation += 1;
    let generation = admission
        .compare(&actual)
        .err()
        .ok_or("changed member generation was accepted")?;
    actual.placement.members[0].generation -= 1;
    actual.pages[0].sequence -= 1;
    let sequence = admission
        .compare(&actual)
        .err()
        .ok_or("stale observation sequence was accepted")?;
    let mut plan = block.build(placement)?;
    admission.check_plan(block, &plan)?;
    plan.keys.swap(0, 1);
    let keys = admission
        .check_plan(block, &plan)
        .err()
        .ok_or("changed key order was accepted")?;
    plan.keys.swap(0, 1);
    plan.slots[0].endpoint = (plan.slots[0].endpoint + 1) % 3;
    let endpoints = admission
        .check_plan(block, &plan)
        .err()
        .ok_or("changed endpoint was accepted")?;
    let registered = admission
        .reference
        .plans
        .get_mut(&block.name)
        .ok_or("missing control plan")?;
    registered.terminal_ids_by_endpoint[0] += 1;
    let plan = block.build(placement)?;
    let terminals = admission
        .check_plan(block, &plan)
        .err()
        .ok_or("changed terminal was accepted")?;
    let registered = admission.reference.plans.get_mut(&block.name).unwrap();
    registered.terminal_ids_by_endpoint[0] -= 1;
    *registered.k_histogram_by_endpoint[0].entry(0).or_default() += 1;
    let histogram = admission
        .check_plan(block, &plan)
        .err()
        .ok_or("changed k was accepted")?;
    admission
        .reference
        .plans
        .get_mut(&block.name)
        .unwrap()
        .k_histogram_by_endpoint[0]
        .remove(&0);
    admission.check_plan(block, &plan)?;
    save(
        &output.join("owners-negative-controls.json"),
        &json!({
            "swapped_roles":swapped,"leader_drift":leader,"changed_term":stale,
            "changed_epoch":epoch,"changed_member_generation":generation,"stale_sequence":sequence,
            "changed_keys":keys,"changed_endpoint":endpoints,"changed_terminal":terminals,"changed_k":histogram,
        }),
    )
}

#[test]
fn fixed_quickack_runtime_requires_three_matching_policies() {
    assert!(require_adapter_variants(Variant::E, &[Variant::E; 3]).is_ok());
    assert!(require_adapter_variants(Variant::A, &[Variant::A; 3]).is_ok());
    assert!(require_adapter_variants(Variant::A, &[Variant::B, Variant::A, Variant::A]).is_err());
    assert!(require_adapter_variants(Variant::E, &[Variant::E; 2]).is_err());
    assert!(require_adapter_variants(Variant::E, &[Variant::E; 4]).is_err());
}
