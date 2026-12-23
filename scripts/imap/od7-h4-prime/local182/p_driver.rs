// Inserted into the isolated S2 trace module.
#[path = "typed_buffer.rs"]
mod typed_buffer;
#[path = "p_window.rs"]
mod prepared_window;
pub use typed_buffer::{InvocationFields, MessageFields, Payload};
use prepared_window::Window;
use typed_buffer::Row;

struct Prepared {
    window: Window,
    origin: Instant,
    fault_file: PathBuf,
}

static PREPARED: OnceLock<Prepared> = OnceLock::new();

pub struct Work(prepared_window::Ticket<'static>);

thread_local! {
    static THREAD_WORK: Cell<Option<u64>> = const { Cell::new(None) };
}

pub(crate) fn with_thread_work<T>(work: Option<&Work>, run: impl FnOnce() -> T) -> T {
    struct Reset(Option<u64>);
    impl Drop for Reset {
        fn drop(&mut self) { THREAD_WORK.set(self.0); }
    }
    let _reset = work.map(|work| Reset(THREAD_WORK.replace(Some(work.0.epoch()))));
    run()
}

pub fn buffer_enabled() -> bool {
    if CAPTURE.get().is_none() {
        let _ = capture();
    }
    PREPARED.get().is_some()
}

pub fn begin_work() -> Option<Work> {
    if !AX42_MARKED.load(Ordering::Acquire) {
        return None;
    }
    PREPARED.get()?.window.begin().map(Work)
}

fn retain_fault(prepared: &Prepared, error: &dyn fmt::Display) {
    match File::create_new(&prepared.fault_file) {
        Ok(mut file) => writeln!(file, "{error}").expect("retain prepared recorder fault"),
        Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {}
        Err(error) => panic!("retain prepared recorder fault: {error}"),
    }
}

fn prepared_row(origin: Instant, kind: &'static str, context: Option<Context>, payload: Payload) -> Row {
    Row { ns: origin.elapsed().as_nanos(), kind, context: context.map_or(0, u128::from_be_bytes), payload }
}

pub fn record_in_work(work: Option<&Work>, kind: &'static str, context: Option<Context>, payload: Payload) {
    if let Some((prepared, work)) = PREPARED.get().zip(work) {
        if let Err(error) = work.0.push(prepared_row(prepared.origin, kind, context, payload)) {
            retain_fault(prepared, &error);
        }
    }
}

pub fn record_typed(kind: &'static str, context: Option<Context>, payload: Payload) {
    let Some(prepared) = PREPARED.get() else { return };
    let row = || prepared_row(prepared.origin, kind, context, payload);
    let result = if let Some(epoch) = THREAD_WORK.get() {
        prepared.window.record_in_epoch(epoch, row)
    } else if AX42_MARKED.load(Ordering::Acquire) {
        prepared.window.record_with(row)
    } else {
        return;
    };
    if let Err(error) = result { retain_fault(prepared, &error); }
}

pub fn record_stream_error(code: usize, message: &str) {
    const CODES: [&str; 17] = [
        "Ok", "Cancelled", "Unknown", "InvalidArgument", "DeadlineExceeded", "NotFound",
        "AlreadyExists", "PermissionDenied", "ResourceExhausted", "FailedPrecondition",
        "Aborted", "OutOfRange", "Unimplemented", "Internal", "Unavailable", "DataLoss",
        "Unauthenticated",
    ];
    if let Some(work) = begin_work() {
        if message.len() > 4096 {
            let prepared = PREPARED.get().expect("prepared recorder");
            retain_fault(prepared, &prepared.window.reject("oversized stream diagnostic"));
        } else {
            record_in_work(Some(&work), "stream_error", None,
                Payload::StreamError(CODES[code], message.to_owned()));
        }
    }
}
