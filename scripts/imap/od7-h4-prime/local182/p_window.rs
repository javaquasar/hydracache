//! Lifecycle for the prepared §162 rows.
use std::io::{self, Write};
use std::sync::{Condvar, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use super::typed_buffer::{InvocationFields, MessageFields, Payload, Row, Rows};

pub const CLOSE_WAIT: Duration = Duration::from_secs(2);

pub struct Window {
    state: Mutex<State>,
    idle: Condvar,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Phase {
    Off,
    Open,
    Closing,
}

struct State {
    phase: Phase,
    epoch: u64,
    busy: usize,
    rows: Rows,
    written: usize,
    fault: Option<&'static str>,
}

impl State {
    fn fail(&mut self, reason: &'static str) -> io::Error {
        io::Error::other(*self.fault.get_or_insert(reason))
    }

    fn healthy(&self) -> io::Result<()> {
        self.fault.map_or(Ok(()), |reason| Err(io::Error::other(reason)))
    }

    fn push(&mut self, row: Row) -> io::Result<()> {
        self.healthy()?;
        if !valid_kind(&row) {
            return Err(self.fail("unsupported typed event"));
        }
        if !self.rows.push(row) {
            return Err(self.fail("buffer capacity"));
        }
        self.written += 1;
        Ok(())
    }
}

fn valid_kind(row: &Row) -> bool {
    use InvocationFields as I;
    use MessageFields as M;
    use Payload::*;
    match (row.kind, &row.payload) {
        ("begin", Begin(..)) | ("owner_read", Owner(..)) | ("apply_lock", Two(..))
        | ("read_state" | "applied", PairIndex(..))
        | ("index_done" | "index_unavailable" | "index_timeout", One(..))
        | ("cancel", Empty)
        | ("send_started", Message(_, _, _, M::Started))
        | ("send_finished", Message(_, _, _, M::Finished(..)))
        | ("send_cancelled", Message(_, _, _, M::Cancelled(..)))
        | ("step", Message(_, _, _, M::Step(..)))
        | ("hc2_dispatch" | "hc2_dispatch_done" | "h2_dispatch_cancelled", Invocation(_, _, I::Empty, true))
        | ("hc2_reply_enqueued" | "hc2_reply_grpc_poll", Invocation(_, _, I::Empty, false))
        | ("hc2_read_quorum", Invocation(_, _, I::Quorum(..), true))
        | ("h2_get_read_index_context", Invocation(_, _, I::ReadContext(..), true)) => true,
        ("stream_error", StreamError(_, msg)) => msg.len() <= 4096,
        _ => false,
    }
}

impl Window {
    pub fn new(limit: usize) -> io::Result<Self> {
        Ok(Self {
            state: Mutex::new(State {
                phase: Phase::Off,
                epoch: 0,
                busy: 0,
                rows: Rows::prepared(limit).map_err(io::Error::other)?,
                written: 0,
                fault: None,
            }),
            idle: Condvar::new(),
        })
    }

    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().expect("OD-7 prepared recorder lock")
    }

    pub fn open(&self, epoch: u64) -> io::Result<()> {
        let mut state = self.lock();
        state.healthy()?;
        if state.phase != Phase::Off || state.busy != 0 || epoch <= state.epoch {
            return Err(state.fail("invalid capture open epoch"));
        }
        state.epoch = epoch;
        state.phase = Phase::Open;
        Ok(())
    }

    pub fn begin(&self) -> Option<Ticket<'_>> {
        let mut state = self.lock();
        if state.phase != Phase::Open || state.fault.is_some() {
            return None;
        }
        state.busy += 1;
        Some(Ticket { window: self, epoch: state.epoch })
    }

    /// A one-shot event joins and appends under one lock acquisition.
    #[allow(dead_code)] // Standalone replay feeds already timestamped rows.
    pub fn record(&self, row: Row) -> io::Result<()> {
        self.record_with(|| row)
    }

    pub fn record_with(&self, row: impl FnOnce() -> Row) -> io::Result<()> {
        let mut state = self.lock();
        state.healthy()?;
        if state.phase == Phase::Open {
            state.push(row())?;
        }
        Ok(())
    }

    pub fn reject(&self, reason: &'static str) -> io::Error {
        self.lock().fail(reason)
    }

    pub fn healthy(&self) -> io::Result<()> {
        self.lock().healthy()
    }

    pub fn record_in_epoch(&self, epoch: u64, row: impl FnOnce() -> Row) -> io::Result<()> {
        let mut state = self.lock();
        state.healthy()?;
        if state.epoch != epoch || state.phase == Phase::Off || state.busy == 0 {
            return Err(state.fail("late capture writer"));
        }
        state.push(row())
    }

    pub fn close(&self, epoch: u64, output: &mut dyn Write) -> io::Result<usize> {
        self.close_with_wait(epoch, output, CLOSE_WAIT)
    }

    fn close_with_wait(&self, epoch: u64, output: &mut dyn Write, wait: Duration) -> io::Result<usize> {
        let mut state = self.lock();
        state.healthy()?;
        if epoch != state.epoch || state.phase != Phase::Open {
            return Err(state.fail("invalid capture close epoch"));
        }
        state.phase = Phase::Closing;
        let deadline = Instant::now() + wait;
        while state.busy > 0 {
            let Some(left) = deadline.checked_duration_since(Instant::now()) else {
                return Err(state.fail("capture writers did not finish"));
            };
            state = self.idle.wait_timeout(state, left).expect("OD-7 writer condition").0;
        }
        state.healthy()?;
        if state.rows.drain(output).is_err() {
            return Err(state.fail("typed trace write failed"));
        }
        if output.flush().is_err() {
            return Err(state.fail("typed trace flush failed"));
        }
        let written = std::mem::take(&mut state.written);
        state.phase = Phase::Off;
        Ok(written)
    }
}

pub struct Ticket<'a> {
    window: &'a Window,
    epoch: u64,
}

impl Ticket<'_> {
    pub fn epoch(&self) -> u64 {
        self.epoch
    }

    pub fn push(&self, row: Row) -> io::Result<()> {
        self.window.record_in_epoch(self.epoch, || row)
    }
}

impl Drop for Ticket<'_> {
    fn drop(&mut self) {
        let mut state = self.window.lock();
        state.busy -= 1;
        if state.busy == 0 {
            self.window.idle.notify_all();
        }
    }
}

#[cfg(test)]
#[path = "test_p_window.rs"]
mod tests;
