//! Loopback R9 probe worker. The legacy §189 controller has a separate startup barrier.

use hydracache_server::od7_r9_window::{
    participant_stage_notified, publish_local_stop, Series, Stage, Stop,
};
use hydracache_server::od7_rtt::{grid_endpoint, RttEndpoint};
use hydracache_server::{ServerConfig, ServerRole};
use rustix::time::{clock_gettime, ClockId};
use serde::{Deserialize, Serialize};
use std::ffi::OsString;
use std::io::{self, BufWriter, Read, Write};
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::time::Duration;
use std::{env, fs, process};
use tokio::sync::watch;
use tokio::time::{sleep, Instant};

const POLL: Duration = Duration::from_millis(10);
const STAGES: [Stage; 3] = [Stage::Preflight, Stage::Warmup, Stage::Measurement];

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum CommandStage {
    Preflight,
    Warmup,
    Measurement,
}

impl From<CommandStage> for Stage {
    fn from(stage: CommandStage) -> Self {
        match stage {
            CommandStage::Preflight => Self::Preflight,
            CommandStage::Warmup => Self::Warmup,
            CommandStage::Measurement => Self::Measurement,
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Command {
    registration_sha256: Option<String>,
    stage: CommandStage,
    run: u64,
    loaded: bool,
    start_ns: u64,
}

#[derive(Serialize)]
struct Identity {
    pid: u32,
    slot: u8,
    registration_sha256: String,
}

#[derive(Serialize)]
struct Receipt<'a> {
    #[serde(flatten)]
    identity: &'a Identity,
    sequence: u64,
    start_ns: u64,
    bridge_before_ns: u64,
    bridge_after_ns: u64,
    series: Series,
    finish_ns: u64,
}

#[derive(Default)]
struct WorkerOptions {
    directory: Option<OsString>,
    slot: Option<OsString>,
}

impl WorkerOptions {
    fn requested(&self) -> bool {
        self.directory.is_some() || self.slot.is_some()
    }
}

pub(super) struct WorkerConfig {
    root: PathBuf,
    slot: u8,
    standalone: bool,
}

impl WorkerConfig {
    pub(super) fn from_env(config: &ServerConfig) -> io::Result<Option<Self>> {
        let standalone = WorkerOptions {
            directory: env::var_os("OD7_R9_DIR"),
            slot: env::var_os("OD7_R9_SLOT"),
        };
        let legacy = WorkerOptions {
            directory: env::var_os("OD7_LOCAL_189_DIR"),
            slot: env::var_os("OD7_LOCAL_189_SLOT"),
        };
        let legacy_controls = [
            "OD7_LOCAL_190_TRACE",
            "OD7_LOCAL_190_HOLD",
            "OD7_LOCAL_191_LEADER",
        ]
        .into_iter()
        .any(|key| env::var_os(key).is_some())
            || env::var("OD7_LOCAL_SCOPE").as_deref() == Ok("role191");
        Self::select(
            standalone,
            legacy,
            legacy_controls,
            env::var_os("HYDRACACHE_OD7_RTT_REGISTRATION").is_some(),
            config,
        )
    }

    fn select(
        standalone: WorkerOptions,
        legacy: WorkerOptions,
        legacy_controls: bool,
        registered: bool,
        config: &ServerConfig,
    ) -> io::Result<Option<Self>> {
        let legacy_requested = legacy.requested() || legacy_controls;
        if standalone.requested() && legacy_requested {
            return Err(invalid(
                "standalone R9 and §189 worker options cannot be combined",
            ));
        }
        let (options, required) = if standalone.requested() {
            (
                standalone,
                "set OD7_R9_DIR and OD7_R9_SLOT (0, 1 or 2) together",
            )
        } else if legacy_requested {
            if !cfg!(feature = "od7-read-trace") {
                return Err(invalid(
                    "legacy R9 worker and trace options require od7-read-trace",
                ));
            }
            (
                legacy,
                "set OD7_LOCAL_189_DIR and OD7_LOCAL_189_SLOT (0, 1 or 2) together",
            )
        } else {
            return Ok(None);
        };
        let directory = options.directory.ok_or_else(|| invalid(required))?;
        let slot = match options.slot.as_deref().and_then(std::ffi::OsStr::to_str) {
            Some("0") => 0,
            Some("1") => 1,
            Some("2") => 2,
            _ => return Err(invalid(required)),
        };
        if !registered
            || config.role != ServerRole::Member
            || !config.cluster_addr.ip().is_loopback()
        {
            return Err(invalid(
                "the R9 worker requires a registered member with a loopback cluster listener",
            ));
        }
        let root = fs::canonicalize(directory)?;
        if !root.is_dir() {
            return Err(invalid(
                "the R9 worker requires an existing control directory",
            ));
        }
        Ok(Some(Self {
            root,
            slot,
            standalone: !legacy_requested,
        }))
    }
}

pub(super) struct Worker {
    endpoint: RttEndpoint,
    standalone: bool,
    identity: Identity,
    commands: PathBuf,
    results: PathBuf,
    stop_file: PathBuf,
}

impl Worker {
    pub(super) fn new(config: WorkerConfig, address: SocketAddr) -> io::Result<Self> {
        let WorkerConfig {
            root,
            slot,
            standalone,
        } = config;
        let endpoint = grid_endpoint(address)
            .ok_or_else(|| invalid("the worker requires this daemon's R9 grid endpoint"))?;
        let registration = endpoint.registration();
        if endpoint.slot() != slot
            || registration
                .members
                .iter()
                .any(|m| !m.address.ip().is_loopback())
        {
            return Err(invalid(
                "OD7 §189 requires the registered local slot and a loopback roster",
            ));
        }
        let registration_sha256 = endpoint.registration_sha256().to_owned();
        let commands = root.join("commands");
        let results = root.join("results");
        fs::create_dir_all(&commands)?;
        fs::create_dir_all(&results)?;
        if standalone
            && (root.join("stop").try_exists()? || fs::read_dir(&commands)?.next().is_some())
        {
            return Err(invalid(
                "standalone R9 requires a fresh command directory and no stop marker",
            ));
        }
        Ok(Self {
            endpoint,
            standalone,
            identity: Identity {
                pid: process::id(),
                slot,
                registration_sha256,
            },
            commands,
            results,
            stop_file: root.join("stop"),
        })
    }

    pub(super) async fn run(self, mut shutdown: watch::Receiver<bool>) -> io::Result<()> {
        let Err(error) = self.run_stages(&mut shutdown).await else {
            return Ok(());
        };
        let mut detail = format!("worker slot {} failed: {error}", self.identity.slot);
        if let Err(stop_error) = publish_local_stop(&self.stop_file) {
            detail.push_str(&format!("; failed to signal stop: {stop_error}"));
        }
        Err(io::Error::new(error.kind(), detail))
    }

    async fn run_stages(&self, shutdown: &mut watch::Receiver<bool>) -> io::Result<()> {
        let slot = self.identity.slot;
        write_atomic(
            &self.results.join(format!("ready-{slot}.json")),
            &self.identity,
        )?;
        for sequence in 0.. {
            let path = self.commands.join(format!("{sequence}.json"));
            let Some(command) = (tokio::select! {
                biased;
                stopped = wait_for_stop(&self.stop_file, shutdown) => {
                    stopped?;
                    None
                }
                command = wait_for_command(&path) => Some(command?),
            }) else {
                return Ok(());
            };
            check_command_scope(
                &command,
                self.standalone,
                &self.identity.registration_sha256,
            )?;
            let stage = Stage::from(command.stage);
            if stage != STAGES[(sequence % STAGES.len() as u64) as usize] {
                return Err(invalid(
                    "OD7 §189 commands must order preflight, warmup and measurement",
                ));
            }
            let bridge_before_ns = monotonic_ns();
            let now = Instant::now();
            let bridge_after_ns = monotonic_ns();
            let bridge_ns = bridge_before_ns.midpoint(bridge_after_ns);
            let remaining = command
                .start_ns
                .checked_sub(bridge_ns)
                .ok_or_else(|| invalid("OD7 §189 command start has already passed"))?;
            let start = now
                .checked_add(Duration::from_nanos(remaining))
                .ok_or_else(|| invalid("OD7 §189 command start is out of range"))?;
            let stop = Stop::default();
            #[cfg(feature = "od7-read-trace")]
            let trace = stage == Stage::Measurement
                && env::var("OD7_LOCAL_190_TRACE").as_deref() == Ok("1");
            #[cfg(feature = "od7-read-trace")]
            let publication = OnceLock::new();
            let observed = OnceLock::new();
            let publication_result = OnceLock::new();
            let (series, stop_check) = {
                let probes = participant_stage_notified(
                    &self.endpoint,
                    stage,
                    command.run,
                    command.loaded,
                    start,
                    &stop,
                    |_reason| {
                        if observed.get().is_none() {
                            #[cfg(feature = "od7-read-trace")]
                            let timing = trace.then(|| (monotonic_ns(), monotonic_ns()));
                            let result = publish_local_stop(&self.stop_file);
                            #[cfg(feature = "od7-read-trace")]
                            if let Some((detected_ns, before_ns)) = timing {
                                let after_ns = monotonic_ns();
                                let error = result.as_ref().err().map(ToString::to_string);
                                publication.get_or_init(|| {
                                    serde_json::json!({"detected_ns":detected_ns,"reason":_reason,
                                        "before_ns":before_ns,"after_ns":after_ns,
                                        "created":matches!(&result, Ok(true)),"error":error})
                                });
                            }
                            publication_result.get_or_init(|| result);
                        }
                    },
                );
                tokio::pin!(probes);
                tokio::select! {
                    biased;
                    stopped = wait_for_stop(&self.stop_file, shutdown) => {
                        observed.get_or_init(monotonic_ns);
                        stop.close();
                        (probes.await, stopped)
                    }
                    series = &mut probes => (series, Ok(())),
                }
            };
            let finish_ns = monotonic_ns();
            let stopped = series.stopped.is_some();
            let failed = stage_failure(
                &series,
                observed.get().is_some(),
                publication_result.get().is_some(),
            );
            let notified = publication_result.into_inner().unwrap_or_else(|| {
                if stopped {
                    publish_local_stop(&self.stop_file)
                } else {
                    Ok(false)
                }
            });
            write_atomic(
                &self.results.join(format!("{sequence}-{slot}.json")),
                &Receipt {
                    identity: &self.identity,
                    sequence,
                    start_ns: command.start_ns,
                    bridge_before_ns,
                    bridge_after_ns,
                    series,
                    finish_ns,
                },
            )?;
            #[cfg(feature = "od7-read-trace")]
            if trace {
                // All senders must have joined before any receiver snapshot.
                let limit = Instant::now() + Duration::from_secs(5);
                while !(0..3).all(|s| self.results.join(format!("{sequence}-{s}.json")).is_file()) {
                    if Instant::now() >= limit {
                        break;
                    }
                    sleep(Duration::from_millis(5)).await;
                }
                let batch = self.endpoint.drain_local_190_trace();
                write_atomic(
                    &self
                        .results
                        .parent()
                        .expect("local run root")
                        .join(format!("trace-{slot}.json")),
                    &serde_json::json!({"identity":self.identity,"sequence":sequence,
                    "detector":publication.get(),"observed_ns":observed.get(),"finish_ns":finish_ns,
                    "snapshot_ns":monotonic_ns(),"batch":batch}),
                )?;
            }
            stop_check?;
            notified?;
            if let Some(reason) = failed {
                return Err(io::Error::other(format!(
                    "stage {sequence} failed: {reason}"
                )));
            }
            if stopped {
                return Ok(());
            }
        }
        Ok(())
    }
}

fn stage_failure(
    series: &Series,
    stop_observed: bool,
    local_detection: bool,
) -> Option<&'static str> {
    // The local callback can publish the marker while earlier probes are
    // draining. Reading our own marker later must not mask that failure.
    let external_stop = stop_observed && !local_detection;
    series
        .stopped
        .filter(|&reason| reason != "disabled" || !external_stop)
        .or_else(|| series.samples.iter().find_map(|probe| probe.issue))
}

fn check_command_scope(command: &Command, standalone: bool, registration: &str) -> io::Result<()> {
    // Historical §189 commands predate standalone control. Never accept one as
    // authority for a different process generation or a new registration.
    if command.registration_sha256.as_deref() != standalone.then_some(registration) {
        return Err(invalid("R9 command registration mismatch"));
    }
    Ok(())
}

async fn wait_for_command(path: &Path) -> io::Result<Command> {
    const LIMIT: u64 = 4096;
    let file = loop {
        match fs::File::open(path) {
            Ok(file) => break file,
            Err(error) if error.kind() == io::ErrorKind::NotFound => sleep(POLL).await,
            Err(error) => return Err(error),
        }
    };
    let mut bytes = Vec::new();
    file.take(LIMIT + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 > LIMIT {
        return Err(invalid("OD7 §189 command exceeds size limit"));
    }
    Ok(serde_json::from_slice(&bytes)?)
}

async fn wait_for_stop(path: &Path, shutdown: &mut watch::Receiver<bool>) -> io::Result<()> {
    loop {
        if path.try_exists()? {
            return Ok(());
        }
        tokio::select! {
            stopped = shutdown.wait_for(|requested| *requested) => {
                stopped.map_err(|error| io::Error::new(io::ErrorKind::BrokenPipe, error))?;
                return publish_local_stop(path).map(drop);
            }
            () = sleep(POLL) => {}
        }
    }
}

fn write_atomic(path: &Path, receipt: &impl Serialize) -> io::Result<()> {
    let mut file = tempfile::NamedTempFile::new_in(path.parent().expect("result directory"))?;
    {
        let mut output = BufWriter::new(file.as_file_mut());
        serde_json::to_writer(&mut output, receipt)?;
        output.flush()?;
    }
    file.persist_noclobber(path).map_err(|error| error.error)?;
    Ok(())
}

fn monotonic_ns() -> u64 {
    let value = clock_gettime(ClockId::Monotonic);
    value.tv_sec as u64 * 1_000_000_000 + value.tv_nsec as u64
}

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

#[cfg(test)]
mod tests {
    use super::*;
    use hydracache_server::od7_r9_window::Probe;
    use std::net::{Ipv4Addr, SocketAddrV4};

    fn config(ip: Ipv4Addr, role: ServerRole) -> ServerConfig {
        ServerConfig {
            role,
            cluster_addr: SocketAddrV4::new(ip, 1).into(),
            ..ServerConfig::default()
        }
    }

    fn options(root: &Path, slot: &str) -> WorkerOptions {
        WorkerOptions {
            directory: Some(root.as_os_str().to_owned()),
            slot: Some(slot.into()),
        }
    }

    #[test]
    fn stage_failure_distinguishes_external_stop_and_probe_errors() {
        let mut series = Series {
            stage: Stage::Warmup,
            run: 1,
            loaded: false,
            samples: Vec::new(),
            stopped: None,
        };
        assert_eq!(stage_failure(&series, false, false), None);
        series.stopped = Some("disabled");
        assert_eq!(stage_failure(&series, true, false), None);
        assert_eq!(stage_failure(&series, false, true), Some("disabled"));
        assert_eq!(stage_failure(&series, true, true), Some("disabled"));

        series.samples.push(Probe {
            id: 0,
            from: 0,
            to: 1,
            planned_ns: 0,
            sent_ns: 1,
            received_ns: 2,
            request: Vec::new(),
            response: Vec::new(),
            issue: Some("wrong_reply"),
        });
        assert_eq!(stage_failure(&series, true, false), Some("wrong_reply"));
        series.stopped = Some("timeout");
        assert_eq!(stage_failure(&series, true, true), Some("timeout"));
        series.stopped = Some("disabled");
        series.samples[0].issue = None;
        assert_eq!(stage_failure(&series, true, true), Some("disabled"));
    }

    #[tokio::test]
    async fn losing_the_stop_channel_is_a_failure() {
        let root = tempfile::tempdir().unwrap();
        let marker = root.path().join("stop");
        let (sender, mut shutdown) = watch::channel(false);
        drop(sender);
        let error = wait_for_stop(&marker, &mut shutdown).await.unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::BrokenPipe);
        assert!(!marker.exists());
    }

    #[test]
    fn standalone_commands_require_the_current_registration() {
        let mut command = Command {
            registration_sha256: None,
            stage: CommandStage::Preflight,
            run: 1,
            loaded: false,
            start_ns: 1,
        };
        assert!(check_command_scope(&command, false, "current").is_ok());
        assert!(check_command_scope(&command, true, "current").is_err());
        command.registration_sha256 = Some("current".into());
        assert!(check_command_scope(&command, true, "other").is_err());
        assert!(check_command_scope(&command, false, "current").is_err());
        assert!(check_command_scope(&command, true, "current").is_ok());
    }

    #[test]
    fn registered_daemon_without_worker_options_keeps_probes_idle() {
        let config = config(Ipv4Addr::LOCALHOST, ServerRole::Member);
        assert!(WorkerConfig::select(
            WorkerOptions::default(),
            WorkerOptions::default(),
            false,
            true,
            &config,
        )
        .unwrap()
        .is_none());
    }

    #[test]
    fn standalone_worker_requires_complete_registered_loopback_options() {
        let directory = tempfile::tempdir().unwrap();
        let root = directory.path();
        let member = config(Ipv4Addr::LOCALHOST, ServerRole::Member);
        let nonlocal = config(Ipv4Addr::UNSPECIFIED, ServerRole::Member);
        let client = config(Ipv4Addr::LOCALHOST, ServerRole::Client);
        let select = |standalone, registered, config| {
            WorkerConfig::select(
                standalone,
                WorkerOptions::default(),
                false,
                registered,
                config,
            )
        };
        let worker = select(options(root, "1"), true, &member).unwrap().unwrap();
        assert_eq!(worker.root, root.canonicalize().unwrap());
        assert_eq!(worker.slot, 1);
        assert!(select(options(root, "1"), false, &member).is_err());
        assert!(select(options(root, "1"), true, &nonlocal).is_err());
        assert!(select(options(root, "1"), true, &client).is_err());
        assert!(select(options(root, "3"), true, &member).is_err());
        assert!(select(options(&root.join("missing"), "1"), true, &member).is_err());
        for partial in [
            WorkerOptions {
                directory: Some(root.into()),
                slot: None,
            },
            WorkerOptions {
                directory: None,
                slot: Some("1".into()),
            },
        ] {
            assert!(select(partial, true, &member).is_err());
        }
    }

    #[test]
    fn legacy_options_require_tracing_and_never_combine_with_standalone_worker() {
        let directory = tempfile::tempdir().unwrap();
        let root = directory.path();
        let config = config(Ipv4Addr::LOCALHOST, ServerRole::Member);
        assert!(
            WorkerConfig::select(options(root, "1"), options(root, "1"), false, true, &config,)
                .is_err()
        );
        assert!(WorkerConfig::select(
            options(root, "1"),
            WorkerOptions::default(),
            true,
            true,
            &config,
        )
        .is_err());
        let legacy = WorkerConfig::select(
            WorkerOptions::default(),
            options(root, "2"),
            false,
            true,
            &config,
        );
        assert_eq!(legacy.is_ok(), cfg!(feature = "od7-read-trace"));
    }
}
