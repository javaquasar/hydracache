// Inserted into the local copy of od7_read_trace.rs only.
#[path = "od7_local_typed_buffer.rs"]
mod typed_buffer;
pub use typed_buffer::{InvocationFields, MessageFields, Payload};
use typed_buffer::{admission, Admission, Row, Rows};

static BUFFER_EPOCH: AtomicU64 = AtomicU64::new(0);
static BUFFER_ENABLED: AtomicBool = AtomicBool::new(false);

struct Buffer {
    rows: Rows,
    fault_file: PathBuf,
    invalid: bool,
}

impl Buffer {
    fn new(dir: PathBuf) -> Self {
        Self {
            rows: Rows::new(MAX_ROWS),
            fault_file: dir.join("od7-local-buffer-fault"),
            invalid: false,
        }
    }

    fn fail(&mut self, reason: &str) {
        if !self.invalid {
            self.invalid = true;
            let mut receipt = File::create_new(&self.fault_file).expect("fresh buffer fault");
            writeln!(receipt, "{reason}").expect("retain buffer fault");
        }
    }
}

pub fn buffer_enabled() -> bool {
    if CAPTURE.get().is_none() {
        let _ = capture();
    }
    BUFFER_ENABLED.load(Ordering::Acquire)
}

pub fn buffer_epoch() -> u64 {
    BUFFER_EPOCH.load(Ordering::Acquire)
}

pub fn record_typed(kind: &'static str, context: Option<Context>, payload: Payload) {
    record_in_epoch(kind, context, payload, None);
}

fn record_in_epoch(kind: &'static str, context: Option<Context>, payload: Payload, prior_epoch: Option<u64>) {
    let source_epoch = buffer_epoch();
    if source_epoch == 0 && prior_epoch.is_none_or(|epoch| epoch == 0) && capture().is_none() {
        return;
    }
    let pair_time = AX42_CONTROLLED.load(Ordering::Acquire).then(Instant::now);
    let prior_time = pair_time
        .is_none()
        .then(|| SystemTime::now().duration_since(UNIX_EPOCH).unwrap());
    // An event admitted at the source still has to take the queue lock. The
    // watcher disables the epoch and drains while holding the same lock.
    let mut capture = CAPTURE
        .get()
        .and_then(Option::as_ref)
        .expect("OD-7 typed capture")
        .lock()
        .expect("OD-7 capture lock");
    if capture.buffer.is_some() {
        match admission(source_epoch, buffer_epoch(), prior_epoch) {
            Admission::Accept => {}
            Admission::Off => return,
            Admission::Stale => {
                capture.buffer.as_mut().expect("buffer").fail("event crossed capture epoch");
                capture.dropped += 1;
                return;
            }
        }
    } else if capture.mono_origin.is_some() && !ax42_marked() {
        return;
    }
    if capture.rows == MAX_ROWS && capture.mono_origin.is_some() {
        if let Some(buffer) = capture.buffer.as_mut() {
            buffer.fail("buffer row limit");
        }
        capture.dropped += 1;
        return;
    }
    assert!(capture.rows < MAX_ROWS, "OD-7 capture capacity exhausted");
    let ns = match pair_time.zip(capture.mono_origin) {
        Some((monotonic, origin)) => monotonic.saturating_duration_since(origin).as_nanos(),
        None => prior_time.expect("legacy trace clock").as_nanos(),
    };
    let row = Row { ns, kind, context: context.map_or(0, u128::from_be_bytes), payload };
    if let Some(buffer) = capture.buffer.as_mut() {
        if !buffer.rows.push(row) {
            buffer.fail("buffer capacity");
            capture.dropped += 1;
            return;
        }
    } else {
        row.write_to(capture.output.as_mut()).expect("write OD-7 capture");
    }
    capture.rows += 1;
}

pub fn record_stream_error(code: usize, message: &str) {
    const CODES: [&str; 17] = [
        "Ok", "Cancelled", "Unknown", "InvalidArgument", "DeadlineExceeded", "NotFound",
        "AlreadyExists", "PermissionDenied", "ResourceExhausted", "FailedPrecondition",
        "Aborted", "OutOfRange", "Unimplemented", "Internal", "Unavailable", "DataLoss",
        "Unauthenticated",
    ];
    if capture().is_none() {
        return;
    }
    if !BUFFER_ENABLED.load(Ordering::Acquire) {
        record("stream_error", None, format_args!("{}\t{message:?}", CODES[code]));
        return;
    }
    let epoch = buffer_epoch();
    if epoch == 0 {
        return;
    }
    if message.len() > 4096 {
        let mut capture = CAPTURE.get().and_then(Option::as_ref).expect("capture").lock().unwrap();
        capture.buffer.as_mut().expect("buffer").fail("oversized stream diagnostic");
        capture.dropped += 1;
        return;
    }
    record_in_epoch("stream_error", None, Payload::StreamError(CODES[code], message.to_owned()), Some(epoch));
}
