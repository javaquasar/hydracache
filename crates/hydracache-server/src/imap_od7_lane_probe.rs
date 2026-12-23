//! Private, bounded barriers for the local three-process OD-7 fixture.
use std::path::PathBuf;
use std::sync::OnceLock;
use std::time::Duration;

use hydracache::PartitionValuePrefix;
use hydracache_cluster_raft::od7_read_trace::record;
use tokio::time::{sleep, Instant};

const CONTROL_BUDGET: Duration = Duration::from_secs(3);

pub(crate) fn root() -> Option<&'static PathBuf> {
    static ROOT: OnceLock<Option<PathBuf>> = OnceLock::new();
    ROOT.get_or_init(|| {
        if std::env::var("HYDRACACHE_RUN_DAEMON_PROCESS_E2E").as_deref() != Ok("1") {
            return None;
        }
        let control = PathBuf::from(std::env::var_os("HYDRACACHE_OD7_LANE_TEST_DIR")?);
        control.is_dir().then_some(control)
    })
    .as_ref()
}

pub(crate) fn active() -> bool {
    root().is_some() && crate::hc2::od7_invocation_identity().is_some()
}

pub(crate) fn point(stage: &'static str) {
    if active() {
        crate::hc2::od7_invocation_stage(stage, format_args!(""));
    }
}

pub(crate) fn deadline(stage: &'static str, deadline: Instant) {
    if active() {
        let (remaining_ns, sample_mono_ns) = deadline_sample(deadline);
        crate::hc2::od7_invocation_stage(stage, format_args!("{remaining_ns}\t{sample_mono_ns}"));
    }
}

pub(crate) fn deadline_sample(deadline: Instant) -> (u128, u128) {
    static BASE: OnceLock<Instant> = OnceLock::new();
    let base = *BASE.get_or_init(Instant::now);
    let now = Instant::now();
    let remaining_ns = deadline.saturating_duration_since(now).as_nanos();
    let sample_mono_ns = now.duration_since(base).as_nanos();
    (remaining_ns, sample_mono_ns)
}

pub(crate) struct Cancellation {
    stage: &'static str,
    deadline: Instant,
    waiting: bool,
}

impl Cancellation {
    pub(crate) fn track(stage: &'static str, deadline: Instant) -> Self {
        Self {
            stage,
            deadline,
            waiting: active(),
        }
    }

    pub(crate) fn complete(&mut self) {
        self.waiting = false;
    }
}

impl Drop for Cancellation {
    fn drop(&mut self) {
        if self.waiting {
            deadline(self.stage, self.deadline);
        }
    }
}

pub(crate) fn prefix(stage: &'static str, certificate: PartitionValuePrefix, invocation: bool) {
    if root().is_none() {
        return;
    }
    let partition = certificate.partition.value();
    let epoch = certificate.epoch.value();
    let version = certificate.version;
    let digest = certificate.digest;
    if invocation {
        crate::hc2::od7_invocation_stage(
            stage,
            format_args!("{partition}\t{epoch}\t{version}\t{digest:02x?}"),
        );
    } else {
        record(
            stage,
            None,
            format_args!("{partition}\t{epoch}\t{version}\t{digest:02x?}"),
        );
    }
}

pub(crate) async fn barrier(stage: &'static str) -> Result<(), ()> {
    let (Some(root), Some((generation, correlation))) =
        (root(), crate::hc2::od7_invocation_identity())
    else {
        return Ok(());
    };
    let gate = root.join(format!("{generation}-{correlation}-{stage}"));
    let reached = gate.with_extension("reached");
    match std::fs::rename(gate.with_extension("arm"), &reached) {
        Ok(()) => {}
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(_) => return Err(()),
    }
    point(stage);
    let expiry = Instant::now() + CONTROL_BUDGET;
    let release = gate.with_extension("release");
    while Instant::now() < expiry {
        match std::fs::remove_file(&release) {
            Ok(()) => return Ok(()),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(_) => return Err(()),
        }
        sleep(Duration::from_millis(1)).await;
    }
    point("h2_gate_timeout");
    Err(())
}

#[derive(serde::Deserialize)]
#[serde(tag = "action", rename_all = "snake_case")]
pub(crate) enum AuthorityAction {
    Transfer { target: String },
    Promote { partition: u32, backup: String },
}

pub(crate) fn authority_action() -> Option<AuthorityAction> {
    let path = root()?.join("authority.json");
    let raw = std::fs::read(&path).ok()?;
    std::fs::remove_file(path).expect("consume the private authority action");
    Some(serde_json::from_slice(&raw).expect("valid private authority action"))
}

pub(crate) fn publish(name: &str, value: &impl serde::Serialize) {
    let path = root().expect("explicit test control").join(name);
    let temporary = path.with_extension("tmp");
    std::fs::write(&temporary, serde_json::to_vec(value).unwrap()).unwrap();
    std::fs::rename(temporary, path).unwrap();
}

/// Hold a known leader's entry and commit delivery to the fixture's owner.
/// ReadIndex responses take their normal path, but cannot apply a missing entry.
pub(crate) async fn before_commit_delivery(
    wire: &hydracache_cluster_raft::RaftWireMessage,
) -> hydracache::CacheResult<()> {
    use hydracache::CacheError;

    let Some(root) = root() else { return Ok(()) };
    let gate = root.join("commit-delivery.arm");
    let (leader, term, index): (u64, u64, u64) = match std::fs::read(&gate) {
        Ok(raw) => serde_json::from_slice(&raw).expect("valid fixture commit-delivery arm"),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(error) => return Err(CacheError::Backend(error.to_string())),
    };
    if wire.from != leader || wire.term != term {
        return Ok(());
    }
    let message = wire.decode()?;
    let holds_entry = message
        .entries
        .iter()
        .any(|entry| entry.term == term && entry.index == index);
    if !holds_entry && message.commit < index {
        return Ok(());
    }
    record(
        "h2_commit_delivery_held",
        None,
        format_args!(
            "{leader}\t{}\t{term}\t{index}\t{}\t{holds_entry}",
            wire.to, message.commit
        ),
    );
    let expiry = Instant::now() + CONTROL_BUDGET;
    while gate.exists() {
        if Instant::now() >= expiry {
            record(
                "h2_commit_delivery_timeout",
                None,
                format_args!("{term}\t{index}"),
            );
            return Err(CacheError::Backend(
                "fixture commit delivery was not released".into(),
            ));
        }
        sleep(Duration::from_millis(1)).await;
    }
    Ok(())
}
