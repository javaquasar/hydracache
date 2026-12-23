//! Metadata from the existing QUICKACK read and option-call paths.

use std::cell::Cell;
use std::collections::BTreeMap;
use std::io;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};

use serde::Serialize;

use super::{Event, Socket, command, emit, now};

static MARKED_BLOCK: AtomicUsize = AtomicUsize::new(0);
static READERS: Mutex<BTreeMap<Socket, Arc<Mutex<Cursor>>>> = Mutex::new(BTreeMap::new());

#[derive(Default)]
struct Cursor {
    plain_hi: u64,
    reads: u64,
}

pub(crate) struct Reader {
    socket: Socket,
    cursor: Arc<Mutex<Cursor>>,
}

pub(crate) struct ReadGuard<'a> {
    socket: Socket,
    cursor: MutexGuard<'a, Cursor>,
    marked: Option<(usize, u64)>,
}

impl Reader {
    pub(crate) fn new(socket: Socket) -> Self {
        let mut readers = READERS.lock().unwrap();
        assert!(block().is_none(), "H4′ client connected during a marked block");
        let cursor = Arc::new(Mutex::new(Cursor::default()));
        assert!(readers.insert(socket, cursor.clone()).is_none(), "H4′ client reused a TCP tuple");
        Self { socket, cursor }
    }

    pub(crate) fn lock(&self) -> ReadGuard<'_> {
        let cursor = self.cursor.lock().unwrap();
        let marked = block().map(|index| (index, now()));
        ReadGuard { socket: self.socket, cursor, marked }
    }
}

#[derive(Clone, Copy, Serialize)]
struct Call {
    lo_ns: u64,
    hi_ns: u64,
    succeeded: bool,
}

thread_local! {
    static WINDOW_CALL: Cell<Option<Call>> = const { Cell::new(None) };
    static IN_WINDOW_READ: Cell<bool> = const { Cell::new(false) };
}

#[derive(Serialize)]
pub(super) struct WindowRead {
    block: usize,
    local: std::net::SocketAddr,
    peer: std::net::SocketAddr,
    plain_lo: u64,
    plain_hi: u64,
    read_number: u64,
    poll_began_ns: u64,
    observed_ns: u64,
    standalone: bool,
    skipped: u64,
    call: Option<Call>,
}

#[derive(Serialize)]
pub(super) struct WindowBoundary {
    block: usize,
    begin: bool,
    local: std::net::SocketAddr,
    peer: std::net::SocketAddr,
    plain_hi: u64,
    reads: u64,
}

pub(super) fn block() -> Option<usize> {
    MARKED_BLOCK.load(Ordering::Acquire).checked_sub(1)
}

pub(super) fn begin(index: usize) {
    mark(index, true);
}

pub(super) fn end(index: usize) {
    if let Some(active) = block() {
        assert_eq!(index, active, "H4′ marked block and checkpoint differ");
        mark(index, false);
    }
}

fn mark(index: usize, begin: bool) {
    // Both the read poll and its cursor update use the same lock as the boundary snapshot.
    // Registration takes the registry lock first and never acquires an individual reader lock.
    let readers = READERS.lock().unwrap();
    let cursors: Vec<_> = readers.iter().map(|(&socket, cursor)| (socket, cursor.lock().unwrap())).collect();
    if begin {
        assert_eq!(MARKED_BLOCK.swap(index + 1, Ordering::AcqRel), 0);
    } else {
        MARKED_BLOCK.store(0, Ordering::Release);
    }
    let stamped = now();
    for ((local, peer), cursor) in cursors {
        emit(stamped, Event::WindowBoundary { row: WindowBoundary {
            block: index, begin, local, peer, plain_hi: cursor.plain_hi, reads: cursor.reads,
        } });
    }
}

/// Enable stages in the specified measured block after all PIDs acknowledge.
pub async fn begin_members(index: usize, pids: impl IntoIterator<Item = u32>) -> Result<(), String> {
    command(format!("begin:{index}"), pids).await
}

/// Preserve the one socket option call and sample its bounds during a marked read.
pub fn option_call(operation: &str, call: impl FnOnce() -> io::Result<()>) -> io::Result<()> {
    if operation != "window_update" || !IN_WINDOW_READ.get() {
        return call();
    }
    let lo_ns = now();
    let result = call();
    let hi_ns = now();
    assert!(WINDOW_CALL.replace(Some(Call { lo_ns, hi_ns, succeeded: result.is_ok() })).is_none());
    result
}

impl ReadGuard<'_> {
    /// Record every positive plaintext read in the marked window, including classifier negatives.
    pub(crate) fn record(mut self, bytes: usize, standalone: bool, skipped: u64, classify: impl FnOnce()) {
        let plain_lo = self.cursor.plain_hi;
        let plain_hi = plain_lo + bytes as u64;
        self.cursor.plain_hi = plain_hi;
        self.cursor.reads += 1;
        let Some((block, poll_began_ns)) = self.marked else {
            classify();
            return;
        };
        let (local, peer) = self.socket;
        let read_number = self.cursor.reads;
        let observed_ns = now();
        assert!(!IN_WINDOW_READ.replace(true));
        classify();
        IN_WINDOW_READ.set(false);
        let call = WINDOW_CALL.take();
        emit(now(), Event::WindowRead { row: WindowRead {
            block, local, peer, plain_lo, plain_hi, read_number, poll_began_ns, observed_ns,
            standalone, skipped, call,
        } });
    }
}
