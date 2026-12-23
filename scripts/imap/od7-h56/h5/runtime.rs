//! Instrumentation for the private OD-7 H5 fixture.
use std::collections::BTreeSet;
use std::fs::{self, File, OpenOptions};
use std::future::Future;
use std::io::{BufWriter, Write};
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use rustls::od7_h5::{Observer, OutboundChunks, Socket};
use serde::Serialize;

mod frames;
use frames::{Frame, Frames, Grpc, Identity, MessageRange, Parsed};

const MAX_PENDING: usize = 262_144;
static CAPTURE: OnceLock<Option<Capture>> = OnceLock::new();
static LISTENERS: Mutex<BTreeSet<SocketAddr>> = Mutex::new(BTreeSet::new());
static NEXT_SOCKET: AtomicU64 = AtomicU64::new(1);
tokio::task_local! { static ATTEMPT: (usize, u64); }

#[derive(Serialize)]
struct ClockIdentity {
    clock: &'static str,
    boot_id: String,
    time_namespace: String,
}

#[cfg(target_os = "linux")]
fn now() -> u64 {
    let mut time = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: time is valid, writable timespec storage for the duration of this call.
    assert_eq!(
        unsafe { libc::clock_gettime(libc::CLOCK_MONOTONIC, &mut time) },
        0
    );
    u64::try_from(time.tv_sec).unwrap() * 1_000_000_000 + u64::try_from(time.tv_nsec).unwrap()
}

#[cfg(not(target_os = "linux"))]
fn now() -> u64 {
    panic!("the H5 runtime requires a Linux CLOCK_MONOTONIC clock")
}

#[derive(Serialize)]
struct Row {
    mono_ns: u64,
    #[serde(flatten)]
    event: Event,
}

#[derive(Serialize)]
#[serde(tag = "event", rename_all = "snake_case")]
enum Event {
    Socket {
        socket: u64,
        client: bool,
        local: SocketAddr,
        peer: SocketAddr,
    },
    Io {
        socket: u64,
        write: bool,
        lo: u64,
        hi: u64,
        began_ns: u64,
    },
    Frame {
        socket: u64,
        #[serde(flatten)]
        frame: Frame,
    },
    Message {
        socket: u64,
        #[serde(flatten)]
        message: MessageRange,
    },
    Fault {
        socket: Option<u64>,
        reason: &'static str,
    },
    Stage {
        stage: &'static str,
        #[serde(flatten)]
        identity: Identity,
    },
    Submit {
        block: usize,
        id: u64,
        #[serde(flatten)]
        identity: Identity,
    },
}

struct Capture {
    dir: PathBuf,
    events: Mutex<Vec<Row>>,
    dropped: AtomicU64,
    sink: Mutex<Sink>,
}

struct Sink {
    out: BufWriter<File>,
    written: u64,
}

fn capture() -> Option<&'static Capture> {
    CAPTURE.get().and_then(Option::as_ref)
}

/// Return true when this process has an enabled H5 capture.
pub fn enabled() -> bool {
    capture().is_some()
}

fn emit(mono_ns: u64, event: Event) {
    if let Some(capture) = capture() {
        let mut events = capture.events.lock().unwrap();
        if events.len() == MAX_PENDING {
            capture.dropped.fetch_add(1, Ordering::Relaxed);
        } else {
            events.push(Row { mono_ns, event });
        }
    }
}

fn process_path(dir: &Path, pid: u32, kind: &str) -> PathBuf {
    dir.join(format!("h5-{pid}.{kind}"))
}

fn json_line(out: &mut BufWriter<File>, row: &impl Serialize) -> std::io::Result<()> {
    serde_json::to_writer(&mut *out, row)?;
    writeln!(out)
}

/// Install the fixture capture before opening the first client or server session.
pub fn install() {
    let capture = CAPTURE.get_or_init(|| {
        let dir = PathBuf::from(std::env::var_os("HYDRACACHE_OD7_H5_DIR")?);
        assert!(
            dir.is_absolute() && dir.is_dir(),
            "H5 capture directory must already exist"
        );
        assert!(
            cfg!(target_os = "linux"),
            "H5 requires Linux monotonic/namespace evidence"
        );
        let started_ns = now();
        let clock_identity = ClockIdentity {
            clock: "CLOCK_MONOTONIC",
            boot_id: fs::read_to_string("/proc/sys/kernel/random/boot_id")
                .unwrap()
                .trim()
                .into(),
            time_namespace: fs::read_link("/proc/self/ns/time")
                .unwrap()
                .to_str()
                .unwrap()
                .into(),
        };
        let pid = std::process::id();
        let file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(process_path(&dir, pid, "jsonl"))
            .expect("fresh per-process H5 log");
        let mut out = BufWriter::new(file);
        json_line(
            &mut out,
            &serde_json::json!({"event": "start", "schema": 1, "pid": pid,
            "mono_lo_ns": started_ns, "mono_hi_ns": now(), "clock_identity": clock_identity}),
        )
        .unwrap();
        out.flush().unwrap();
        rustls::od7_h5::install(make_observer);
        h2::od7_h5::install(receive_observer);
        Some(Capture {
            dir,
            events: Mutex::new(Vec::new()),
            dropped: AtomicU64::new(0),
            sink: Mutex::new(Sink { out, written: 0 }),
        })
    });
    if let Some(capture) = capture {
        static WATCH: OnceLock<()> = OnceLock::new();
        WATCH.get_or_init(|| {
            std::thread::Builder::new()
                .name("od7-h5-flush".into())
                .spawn(move || watch(capture))
                .expect("spawn H5 fixture flush watcher");
        });
    }
}

/// Restrict server-side TLS instrumentation to the fixture's HC/2 listener.
pub fn listen(address: SocketAddr) {
    install();
    if enabled() {
        assert!(
            address.ip().is_loopback(),
            "H5 requires a private loopback HC/2 listener"
        );
        LISTENERS.lock().unwrap().insert(address);
    }
}

struct Connection {
    socket: u64,
    frames: Frames,
}

fn make_observer(client: bool, (local, peer): Socket) -> Option<Box<dyn Observer>> {
    if !enabled() || (!client && !LISTENERS.lock().unwrap().contains(&local)) {
        return None;
    }
    assert!(
        local.ip().is_loopback() && peer.ip().is_loopback(),
        "H5 requires loopback TCP peers"
    );
    let socket = NEXT_SOCKET.fetch_add(1, Ordering::Relaxed);
    emit(
        now(),
        Event::Socket {
            socket,
            client,
            local,
            peer,
        },
    );
    Some(Box::new(Connection {
        socket,
        frames: Frames::new(client),
    }))
}

impl Observer for Connection {
    fn record(&mut self, data: &OutboundChunks<'_>, lo: u64, hi: u64, tls13: bool) {
        let stamped = now();
        let socket = self.socket;
        self.frames.record(data, lo, hi, tls13, |parsed| {
            let event = match parsed {
                Parsed::Frame(frame) => Event::Frame { socket, frame },
                Parsed::Message(message) => Event::Message { socket, message },
                Parsed::Error(reason) => Event::Fault {
                    socket: Some(socket),
                    reason,
                },
            };
            emit(stamped, event);
        });
    }

    fn now(&self) -> u64 {
        now()
    }

    fn io(&mut self, write: bool, lo: u64, hi: u64, began_ns: u64) {
        emit(
            now(),
            Event::Io {
                socket: self.socket,
                write,
                lo,
                hi,
                began_ns,
            },
        );
    }
}

fn receive_observer(path: &str) -> Option<h2::od7_h5::Observer> {
    if path != "/hydracache.client.v2alpha.ClientPlaneAlpha/Open" || !enabled() {
        return None;
    }
    let mut grpc = Some(Grpc::default());
    Some(Box::new(move |data| {
        if let Some(parser) = grpc.as_mut() {
            let ready_ns = now();
            if let Err(reason) = parser.feed(data, 0, |message| {
                if message.target {
                    emit(
                        ready_ns,
                        Event::Stage {
                            stage: "server_ready",
                            identity: message.identity,
                        },
                    );
                }
            }) {
                emit(
                    ready_ns,
                    Event::Fault {
                        socket: None,
                        reason,
                    },
                );
                grpc = None;
            }
        }
    }))
}

/// Bind the registered fixture request ID to this invocation's future.
pub async fn within<T>(block: usize, id: u64, future: impl Future<Output = T>) -> T {
    ATTEMPT.scope((block, id), future).await
}

pub(crate) fn submit(generation: u64, correlation: u64) {
    let _ = ATTEMPT.try_with(|&(block, id)| {
        emit(
            now(),
            Event::Submit {
                block,
                id,
                identity: Identity {
                    generation,
                    correlation,
                },
            },
        )
    });
}

/// Mark a typed application boundary using the same clock as socket I/O.
pub fn stage(stage: &'static str, generation: u64, correlation: u64) {
    if enabled() {
        emit(
            now(),
            Event::Stage {
                stage,
                identity: Identity {
                    generation,
                    correlation,
                },
            },
        );
    }
}

fn publish(path: &Path, contents: &str) -> std::io::Result<()> {
    let staging = path.with_extension("pending");
    // The request and receipt channels use different filenames and staging paths.
    let staging = staging.with_file_name(format!(
        "{}.pending",
        path.file_name().unwrap().to_string_lossy()
    ));
    fs::write(&staging, contents)?;
    fs::rename(staging, path)
}

fn watch(capture: &Capture) {
    let pid = std::process::id();
    let request = process_path(&capture.dir, pid, "flush");
    let receipt = process_path(&capture.dir, pid, "receipt");
    let mut previous = String::new();
    loop {
        if let Ok(epoch) = fs::read_to_string(&request) {
            if epoch != previous {
                let block: usize = epoch.parse().expect("H5 flush block index");
                let (events, dropped, checkpoint_ns) = {
                    let mut pending = capture.events.lock().unwrap();
                    (
                        std::mem::take(&mut *pending),
                        capture.dropped.load(Ordering::Relaxed),
                        now(),
                    )
                };
                let mut sink = capture.sink.lock().unwrap();
                for event in &events {
                    json_line(&mut sink.out, event).expect("serialize H5 event");
                }
                sink.written += events.len() as u64;
                let row = serde_json::json!({"event": "checkpoint", "block": block,
                    "rows": sink.written, "dropped": dropped, "mono_ns": checkpoint_ns});
                json_line(&mut sink.out, &row).expect("write H5 checkpoint");
                sink.out.flush().expect("flush H5 checkpoint");
                publish(&receipt, &epoch).expect("publish H5 checkpoint receipt");
                previous = epoch;
            }
        }
        std::thread::sleep(Duration::from_millis(10));
    }
}

/// Flush and attest all processes after the measured block has drained.
pub async fn flush_members(
    block: usize,
    pids: impl IntoIterator<Item = u32>,
) -> Result<(), String> {
    let Some(capture) = capture() else {
        return Ok(());
    };
    let epoch = block.to_string();
    let mut receipts = Vec::new();
    for pid in pids {
        let request = process_path(&capture.dir, pid, "flush");
        publish(&request, &epoch)
            .map_err(|error| format!("H5 flush request for PID {pid}: {error}"))?;
        receipts.push(process_path(&capture.dir, pid, "receipt"));
    }
    let deadline = Instant::now() + Duration::from_secs(30);
    while !receipts.is_empty() {
        receipts.retain(|path| fs::read_to_string(path).as_deref().ok() != Some(&epoch));
        if !receipts.is_empty() {
            if Instant::now() >= deadline {
                return Err(format!(
                    "H5 block {block} flush receipts missing: {receipts:?}"
                ));
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }
    Ok(())
}
