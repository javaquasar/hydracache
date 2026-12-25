//! Private, one-shot controls for the local H2 lane extension.

use std::cell::Cell;
use std::io::Read;
use std::path::Path;
use std::sync::{Arc, Mutex, OnceLock};

use hydracache::{CacheResult, PartitionReplicaIdentity};
use hydracache_client_protocol::{ClientRequest, StructuredKey};
use hydracache_cluster_raft::SledRaftLogStore;
use serde::Deserialize;
use serde_json::{json, Value};
use tokio::sync::watch;
use tokio::time::{sleep, timeout, Duration, Instant};

use super::{
    storage_lane, ClusterEpoch, JournalView, PartitionId, PartitionValuePrefix,
    RaftPartitionSnapshot, ValueBackend, ValueJournal,
};
use crate::grid_host::MemberReadHost;
use crate::imap_od7_lane_probe as probe;
use crate::imap_value_journal::PartitionJournal;
use crate::imap_value_repair::{RepairReceipt, RepairRequest, RepairStep};

const CONTROL_BUDGET: Duration = Duration::from_secs(8);
const COPY_BUDGET: Duration = Duration::from_secs(16);
const MAX_COMMAND_BYTES: u64 = 8192;

/// Repair images preserve decisions and current rows. Read those fields from
/// a closed scratch journal without requiring historical subscription events.
#[doc(hidden)]
pub fn od7_audit_closed_repaired_journal(
    scratch: &Path,
    scope: &crate::imap_replicated_read::ReplicaReadScope,
    prefix: PartitionValuePrefix,
    identities: &[String],
) -> CacheResult<Value> {
    let journal = ValueJournal::open(scratch)?;
    let meta = journal.load(prefix.partition)?;
    let (digest, rows, retained) = journal.audit_image(prefix, |key| {
        scope.admits_storage_key(key, prefix.partition)
    })?;
    let mut decisions = Vec::new();
    for identity in identities {
        let Some((decision, Some(certificate))) = meta.retained_proven(Some(prefix), identity)
        else {
            return Err(hydracache::CacheError::Backend(
                "repaired fixture journal lacks a certified decision".into(),
            ));
        };
        decisions.push(
            json!({"wire_id": identity, "prefix": certificate, "request_sha256": decision.request}),
        );
    }
    if decisions.len() != retained {
        return Err(hydracache::CacheError::Backend(
            "repaired fixture journal has unexplained decisions".into(),
        ));
    }
    Ok(json!({"prefix": prefix, "image_sha256": digest, "rows": rows, "decisions": decisions}))
}

pub(crate) fn enabled() -> bool {
    static ENABLED: OnceLock<bool> = OnceLock::new();
    *ENABLED.get_or_init(|| {
        probe::root().is_some()
            && std::env::var("HYDRACACHE_OD7_LANE_EXTENSION").as_deref() == Ok("1")
    })
}

#[derive(Clone, Copy, Deserialize)]
struct Cut {
    partition: u32,
    term: u64,
    epoch: u64,
}

impl Cut {
    fn partition(self) -> PartitionId {
        PartitionId::new(self.partition)
    }

    fn matches(self, snapshot: &RaftPartitionSnapshot) -> bool {
        snapshot.term == self.term && snapshot.epoch.value() == self.epoch
    }
}

#[derive(Deserialize)]
struct Command {
    id: u64,
    node: String,
    cut: Cut,
    action: Action,
}

#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum Action {
    State,
    SaveReadMetadata {
        session: u64,
        correlation: u64,
        prefix: PartitionValuePrefix,
    },
    GetTtl {
        key_hex: String,
        busy: bool,
    },
    Repair {
        replaced: String,
        target: String,
        busy: bool,
    },
    WatchInstall {
        owner: String,
    },
    HoldRecipient {
        owner: String,
    },
}

struct SavedReadMetadata {
    cut: Cut,
    invocation: (u64, u64),
    prefix: PartitionValuePrefix,
    meta: PartitionJournal,
    expires: Instant,
}

static READ_METADATA: Mutex<Option<SavedReadMetadata>> = Mutex::new(None);

/// Substitute a captured metadata read once. The normal prefix predicate decides.
pub(super) fn sample_for_read(
    partition: PartitionId,
    snapshot: &RaftPartitionSnapshot,
    required: Option<PartitionValuePrefix>,
    live: JournalView,
) -> (
    JournalView,
    Option<(PartitionValuePrefix, PartitionValuePrefix)>,
) {
    if !enabled() {
        return (live, None);
    }
    let (Some(invocation), Some(required)) = (crate::hc2::od7_invocation_identity(), required)
    else {
        return (live, None);
    };
    let mut slot = READ_METADATA.lock().unwrap();
    let selected = slot.as_ref().is_some_and(|sample| {
        Instant::now() < sample.expires
            && sample.invocation == invocation
            && sample.cut.partition() == partition
            && sample.cut.matches(snapshot)
            && required.epoch == snapshot.epoch
            && sample.prefix.version.checked_add(1) == Some(required.version)
            && live.covers(Some(required))
    });
    if selected {
        let sample = slot.take().expect("selected metadata sample");
        (sample.meta.into(), Some((sample.prefix, required)))
    } else {
        (live, None)
    }
}

struct TtlLock {
    partition: PartitionId,
    acquired: Cell<Option<bool>>,
}

tokio::task_local! { static TTL_LOCK: TtlLock; }

pub(super) fn observe_ttl_lock(partition: PartitionId, acquired: bool) {
    let _ = TTL_LOCK.try_with(|probe| {
        if probe.partition == partition {
            probe.acquired.set(Some(acquired));
        }
    });
}

struct WatchedInstall {
    id: u64,
    cut: Cut,
    owner: String,
    expires: Instant,
}

static INSTALL: Mutex<Option<WatchedInstall>> = Mutex::new(None);

pub(crate) fn install_observation(
    snapshot: &RaftPartitionSnapshot,
    source: &str,
    request: &RepairRequest,
) -> Option<(u64, Value)> {
    if !enabled() || !matches!(request.step, RepairStep::Install) {
        return None;
    }
    let plan = &request.manifest.plan;
    let mut slot = INSTALL.lock().unwrap();
    let watch = slot.as_ref()?;
    if Instant::now() >= watch.expires
        || !watch.cut.matches(snapshot)
        || watch.cut.partition() != plan.partition
        || watch.cut.epoch != plan.old_epoch.value()
        || watch.owner != source
        || plan.owner.node.as_str() != source
    {
        return None;
    }
    let watch = slot.take().expect("matched install");
    Some((
        watch.id,
        json!({
            "operation": "install",
            "term": snapshot.term,
            "epoch": snapshot.epoch,
            "manifest": request.manifest,
            "remaining_ns": watch.expires.saturating_duration_since(Instant::now()).as_nanos(),
        }),
    ))
}

pub(crate) fn report_install(
    observation: Option<(u64, Value)>,
    outcome: &CacheResult<RepairReceipt>,
) {
    if let Some((id, mut record)) = observation {
        record["outcome"] = match outcome {
            Ok(receipt) => json!({"receipt": receipt}),
            Err(error) => json!({"error": error.to_string()}),
        };
        probe::publish(&format!("extension-{id}-install.json"), &record);
    }
}

pub(crate) async fn run(
    host: MemberReadHost,
    backend: Arc<ValueBackend<SledRaftLogStore>>,
    node: String,
    mut shutdown: watch::Receiver<bool>,
) {
    let root = probe::root().expect("explicit fixture directory");
    probe::publish("extension-ready.json", &node);
    let mut last_id = 0;
    loop {
        tokio::select! {
            _ = shutdown.changed() => break,
            _ = sleep(Duration::from_millis(2)) => {}
        }
        let Some(command) = take_command(root) else {
            continue;
        };
        let id = command.id;
        if command.node != node || id <= last_id {
            continue;
        }
        last_id = id;
        let result = tokio::select! {
            _ = shutdown.changed() => break,
            outcome = timeout(CONTROL_BUDGET, execute(&host, &backend, root, command)) =>
                outcome.unwrap_or_else(|_| Err("fixture command timed out".into())),
        };
        probe::publish(&format!("extension-{id}-result.json"), &result);
    }
}

fn take_command(root: &Path) -> Option<Command> {
    let path = root.join("extension-command.json");
    let file = std::fs::File::open(&path).ok()?;
    std::fs::remove_file(path).ok()?;
    let mut raw = Vec::new();
    file.take(MAX_COMMAND_BYTES + 1)
        .read_to_end(&mut raw)
        .ok()?;
    if raw.len() as u64 > MAX_COMMAND_BYTES {
        return None;
    }
    serde_json::from_slice(&raw).ok()
}

fn member(
    snapshot: &RaftPartitionSnapshot,
    name: &str,
) -> Result<PartitionReplicaIdentity, String> {
    let member = snapshot
        .members
        .iter()
        .find(|member| member.node_id.as_str() == name)
        .ok_or("unknown fixture replica")?;
    Ok(PartitionReplicaIdentity {
        node: member.node_id.clone(),
        generation: member.generation,
    })
}

fn watch_install(
    id: u64,
    cut: Cut,
    primary: &PartitionReplicaIdentity,
    owner: &str,
) -> Result<(), String> {
    if primary.node.as_str() != owner {
        return Err("Install observation must name the applied owner".into());
    }
    *INSTALL.lock().unwrap() = Some(WatchedInstall {
        id,
        cut,
        owner: owner.to_owned(),
        expires: Instant::now() + CONTROL_BUDGET,
    });
    Ok(())
}

async fn execute(
    host: &MemberReadHost,
    backend: &ValueBackend<SledRaftLogStore>,
    root: &Path,
    command: Command,
) -> Result<Value, String> {
    let Command {
        id, cut, action, ..
    } = command;
    let replica = &backend.replica;
    let partition = cut.partition();
    let snapshot = backend
        .raft
        .partition_snapshot()
        .ok_or("no applied Raft view")?;
    if !cut.matches(&snapshot) {
        return Err("fixture command is outside the expected Raft term or epoch".into());
    }
    let placement = replica
        .placement(&snapshot, partition)
        .ok_or("no placement")?;
    let required = snapshot.value_prefixes.get(&partition).copied();
    let lane = replica.lane(partition).ok_or("unknown partition lane")?;
    match action {
        Action::State => {
            let meta = replica
                .journal
                .load(partition)
                .map_err(|error| error.to_string())?;
            let (covers, retained) = meta.coverage_and_retained_count(required);
            Ok(
                json!({"operation": "state", "term": snapshot.term, "epoch": snapshot.epoch,
                "applied_index": snapshot.applied_index, "commit_index": snapshot.commit_index,
                "partition": partition, "primary": placement.primary, "backups": placement.backups,
                "required": required, "covers": covers, "retained": retained,
                "lookups": replica.store_lookups()}),
            )
        }
        Action::SaveReadMetadata {
            session,
            correlation,
            prefix,
        } => {
            if placement.primary != replica.local || required != Some(prefix) {
                return Err(
                    "read metadata must come from the owner at the requested certificate".into(),
                );
            }
            let _guard = lane
                .storage
                .try_lock()
                .map_err(|_| "snapshot storage lane busy")?;
            let meta = replica
                .journal
                .load(partition)
                .map_err(|error| error.to_string())?;
            if !meta.covers(Some(prefix)) {
                return Err("read metadata does not cover its source certificate".into());
            }
            *READ_METADATA.lock().unwrap() = Some(SavedReadMetadata {
                cut,
                invocation: (session, correlation),
                prefix,
                meta,
                expires: Instant::now() + COPY_BUDGET,
            });
            Ok(json!({"operation": "save_read_metadata", "prefix": prefix,
                "session": session, "correlation": correlation, "term": cut.term, "epoch": cut.epoch}))
        }
        Action::GetTtl { key_hex, busy } => {
            if placement.primary != replica.local {
                return Err("GetTtl must address the owner".into());
            }
            let _held = hold_if(&lane.storage, busy)?;
            get_ttl(backend, cut, key_hex, busy).await
        }
        Action::Repair {
            replaced,
            target,
            busy,
        } => {
            if placement.primary != replica.local {
                return Err("repair must address the owner".into());
            }
            let replaced = member(&snapshot, &replaced)?;
            let target = member(&snapshot, &target)?;
            let _held = hold_if(&lane.storage, busy)?;
            let deadline = Instant::now() + CONTROL_BUDGET;
            let outcome = match host
                .repair_partition_backup(partition, replaced.clone(), target.clone())
                .await
            {
                Ok(repair) => json!({"repair": repair}),
                Err(error) => json!({"error": error.to_string()}),
            };
            Ok(json!({"operation": "repair_partition_backup", "held": busy,
                "partition": partition, "term": cut.term, "epoch": cut.epoch,
                "required": required, "replaced": replaced, "target": target, "outcome": outcome,
                "remaining_ns": deadline.saturating_duration_since(Instant::now()).as_nanos()}))
        }
        Action::WatchInstall { owner } => {
            watch_install(id, cut, &placement.primary, &owner)?;
            Ok(json!({"operation": "watch_install", "owner": owner}))
        }
        Action::HoldRecipient { owner } => {
            let _guard = lane
                .storage
                .try_lock()
                .map_err(|_| "recipient fixture lane busy")?;
            watch_install(id, cut, &placement.primary, &owner)?;
            probe::publish(
                &format!("extension-{id}-reached.json"),
                &json!({"operation": "hold_recipient",
                "partition": partition, "term": cut.term, "epoch": cut.epoch, "owner": owner}),
            );
            let release = root.join(format!("extension-{id}-release"));
            loop {
                match std::fs::remove_file(&release) {
                    Ok(()) => break,
                    Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
                    Err(error) => return Err(error.to_string()),
                }
                sleep(Duration::from_millis(2)).await;
            }
            Ok(json!({"operation": "release_recipient", "partition": partition}))
        }
    }
}

fn hold_if(
    storage: &storage_lane::Storage,
    busy: bool,
) -> Result<Option<storage_lane::Guard<'_>>, String> {
    busy.then(|| {
        storage
            .try_lock()
            .map_err(|_| "fixture could not hold the storage lane".into())
    })
    .transpose()
}

async fn get_ttl(
    backend: &ValueBackend<SledRaftLogStore>,
    cut: Cut,
    key_hex: String,
    busy: bool,
) -> Result<Value, String> {
    let replica = &backend.replica;
    let (tenant, ns, _) = replica.scope.identity();
    let key = StructuredKey::new(vec![key_hex]).map_err(|error| error.to_string())?;
    if replica.route_partition(tenant, ns, &key) != Some(cut.partition()) {
        return Err("GetTtl key does not address the designated partition".into());
    }
    let request = ClientRequest::GetTtl {
        ns: ns.clone(),
        key,
    };
    let before = replica.store_lookups();
    let deadline = Instant::now() + Duration::from_millis(500);
    let (outcome, acquired) = TTL_LOCK
        .scope(
            TtlLock {
                partition: cut.partition(),
                acquired: Cell::new(None),
            },
            async {
                let outcome = backend
                    .read
                    .read_at(
                        tenant,
                        &request,
                        deadline,
                        Some(ClusterEpoch::new(cut.epoch)),
                    )
                    .await;
                (outcome, TTL_LOCK.with(|probe| probe.acquired.get()))
            },
        )
        .await;
    Ok(
        json!({"operation": "get_ttl", "partition": cut.partition(), "term": cut.term, "epoch": cut.epoch,
        "held": busy, "acquired": acquired, "before_lookups": before, "after_lookups": replica.store_lookups(),
        "remaining_ns": deadline.saturating_duration_since(Instant::now()).as_nanos(), "outcome": outcome}),
    )
}
