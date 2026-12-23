//! Bounded diagnostic timestamps for the isolated §190 fixture.

use super::{Probe, Registration, RttError};
use rustix::time::{clock_gettime, ClockId};
use serde::Serialize;
use std::{
    env,
    path::Path,
    sync::{
        atomic::{AtomicUsize, Ordering},
        Mutex,
    },
    time::Duration,
};

const CAPACITY: usize = 4096;
const HOLD: Duration = Duration::from_millis(22);
const LAST_MEASUREMENT_ID: u64 = 10_001;

pub(super) fn monotonic_ns() -> u64 {
    let stamp = clock_gettime(ClockId::Monotonic);
    stamp.tv_sec as u64 * 1_000_000_000 + stamp.tv_nsec as u64
}

#[derive(Serialize)]
struct Identity {
    run: u64,
    id: u64,
    from: u8,
    to: u8,
    loaded: bool,
}

impl From<Probe> for Identity {
    fn from(probe: Probe) -> Self {
        Self {
            run: probe.run,
            id: probe.ordinal,
            from: probe.from,
            to: probe.to,
            loaded: probe.loaded,
        }
    }
}

#[derive(Serialize)]
struct ServerRow {
    #[serde(flatten)]
    identity: Identity,
    entered_ns: u64,
    body_ready_ns: u64,
    admitted_ns: u64,
    reply_ready_ns: u64,
    handler_return_ns: u64,
    hold_start_ns: Option<u64>,
    hold_end_ns: Option<u64>,
}

#[derive(Serialize)]
struct ClientRow {
    #[serde(flatten)]
    identity: Identity,
    http_start_ns: u64,
    headers_ns: Option<u64>,
    body_done_ns: Option<u64>,
    finished_ns: u64,
    verified: bool,
}

#[derive(Serialize)]
pub struct Local190TraceBatch {
    rows: Vec<ServerRow>,
    client_rows: Vec<ClientRow>,
    dropped: u64,
    active: usize,
}

struct Buffer<T> {
    rows: Vec<T>,
    dropped: u64,
}

impl<T> Buffer<T> {
    fn new() -> Self {
        Self {
            rows: Vec::with_capacity(CAPACITY),
            dropped: 0,
        }
    }

    fn record(&mut self, row: T) {
        if self.rows.len() < CAPACITY {
            self.rows.push(row);
        } else {
            self.dropped = self.dropped.saturating_add(1);
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct Hold {
    run: u64,
    id: u64,
}

impl Hold {
    fn parse(value: &str) -> Option<Self> {
        let (run, id) = value.split_once(':')?;
        let (run, id) = (run.parse().ok()?, id.parse().ok()?);
        (run > 0 && id <= LAST_MEASUREMENT_ID).then_some(Self { run, id })
    }
}

pub(super) struct Trace {
    server: Mutex<Buffer<ServerRow>>,
    client: Mutex<Buffer<ClientRow>>,
    active: AtomicUsize,
    hold: Option<Hold>,
}

impl Trace {
    fn new(hold: Option<Hold>) -> Self {
        Self {
            server: Mutex::new(Buffer::new()),
            client: Mutex::new(Buffer::new()),
            active: AtomicUsize::new(0),
            hold,
        }
    }

    pub(super) fn from_env(
        registration: &Registration,
        slot: u8,
    ) -> Result<Option<Self>, RttError> {
        let enabled = env::var_os("OD7_LOCAL_190_TRACE");
        let hold = env::var_os("OD7_LOCAL_190_HOLD");
        if enabled.is_none() && hold.is_none() {
            return Ok(None);
        }
        let root = env::var_os("OD7_LOCAL_189_DIR");
        let worker_slot = env::var("OD7_LOCAL_189_SLOT");
        if enabled.as_deref().is_none_or(|value| value != "1")
            || root.as_deref().is_none_or(|path| !Path::new(path).is_dir())
            || worker_slot.ok().and_then(|value| value.parse::<u8>().ok()) != Some(slot)
            || registration
                .members
                .iter()
                .any(|member| !member.address.ip().is_loopback())
        {
            return Err(RttError::Registration(
                "§190 observation requires the local loopback fixture",
            ));
        }
        let hold = hold
            .map(|value| {
                value
                    .to_str()
                    .and_then(Hold::parse)
                    .ok_or(RttError::Registration(
                        "§190 hold must name a nonzero run and a measurement ID",
                    ))
            })
            .transpose()?;
        Ok(Some(Self::new(hold)))
    }

    pub(super) fn server(&self) -> ServerSpan<'_> {
        let entered_ns = monotonic_ns();
        self.active.fetch_add(1, Ordering::AcqRel);
        ServerSpan {
            trace: self,
            entered_ns,
            body_ready_ns: 0,
            admitted_ns: 0,
            hold_start_ns: None,
            hold_end_ns: None,
        }
    }

    pub(super) fn client(&self, probe: Probe) -> ClientSpan<'_> {
        self.active.fetch_add(1, Ordering::AcqRel);
        ClientSpan {
            trace: self,
            row: Some(ClientRow {
                identity: probe.into(),
                http_start_ns: monotonic_ns(),
                headers_ns: None,
                body_done_ns: None,
                finished_ns: 0,
                verified: false,
            }),
        }
    }

    pub(super) fn drain(&self) -> Local190TraceBatch {
        let server_next = Buffer::new();
        let client_next = Buffer::new();
        let mut server = self.server.lock().expect("§190 R9 server trace poisoned");
        let mut client = self.client.lock().expect("§190 R9 client trace poisoned");
        let active = self.active.load(Ordering::Acquire);
        let server = std::mem::replace(&mut *server, server_next);
        let client = std::mem::replace(&mut *client, client_next);
        Local190TraceBatch {
            rows: server.rows,
            client_rows: client.rows,
            dropped: server.dropped.saturating_add(client.dropped),
            active,
        }
    }
}

pub(super) struct ServerSpan<'a> {
    trace: &'a Trace,
    entered_ns: u64,
    body_ready_ns: u64,
    admitted_ns: u64,
    hold_start_ns: Option<u64>,
    hold_end_ns: Option<u64>,
}

impl ServerSpan<'_> {
    pub(super) fn body_ready(&mut self) {
        self.body_ready_ns = monotonic_ns();
    }

    pub(super) async fn admit(&mut self, probe: Probe) -> bool {
        self.admitted_ns = monotonic_ns();
        if self.trace.hold
            != Some(Hold {
                run: probe.run,
                id: probe.ordinal,
            })
        {
            return false;
        }
        self.hold_start_ns = Some(monotonic_ns());
        tokio::time::sleep(HOLD).await;
        self.hold_end_ns = Some(monotonic_ns());
        true
    }

    pub(super) fn finish(self, probe: Probe, reply_ready_ns: u64) {
        let row = ServerRow {
            identity: probe.into(),
            entered_ns: self.entered_ns,
            body_ready_ns: self.body_ready_ns,
            admitted_ns: self.admitted_ns,
            reply_ready_ns,
            handler_return_ns: monotonic_ns(),
            hold_start_ns: self.hold_start_ns,
            hold_end_ns: self.hold_end_ns,
        };
        self.trace
            .server
            .lock()
            .expect("§190 R9 server trace poisoned")
            .record(row);
    }
}

impl Drop for ServerSpan<'_> {
    fn drop(&mut self) {
        self.trace.active.fetch_sub(1, Ordering::AcqRel);
    }
}

pub(super) struct ClientSpan<'a> {
    trace: &'a Trace,
    row: Option<ClientRow>,
}

impl ClientSpan<'_> {
    pub(super) fn headers(&mut self) {
        self.row.as_mut().expect("live R9 client span").headers_ns = Some(monotonic_ns());
    }

    pub(super) fn body_done(&mut self) {
        self.row.as_mut().expect("live R9 client span").body_done_ns = Some(monotonic_ns());
    }

    pub(super) fn verified(&mut self) {
        self.row.as_mut().expect("live R9 client span").verified = true;
    }
}

impl Drop for ClientSpan<'_> {
    fn drop(&mut self) {
        let mut row = self.row.take().expect("live R9 client span");
        row.finished_ns = monotonic_ns();
        self.trace
            .client
            .lock()
            .expect("§190 R9 client trace poisoned")
            .record(row);
        self.trace.active.fetch_sub(1, Ordering::AcqRel);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::od7_rtt::tests::{body, Loopback};
    use std::sync::Arc;

    #[test]
    fn diagnostic_trace_is_bounded_and_drains_without_losing_drop_count() {
        let trace = Trace::new(None);
        let probe = Probe {
            run: 3,
            ordinal: 161,
            from: 2,
            to: 1,
            loaded: true,
        };
        let active = trace.server();
        for _ in 0..CAPACITY + 2 {
            drop(trace.client(probe));
        }
        let first = trace.drain();
        assert_eq!(first.client_rows.len(), CAPACITY);
        assert!(first
            .client_rows
            .iter()
            .all(|row| !row.verified && row.body_done_ns.is_none()));
        assert_eq!(first.dropped, 2);
        assert_eq!(first.active, 1);
        drop(active);
        let second = trace.drain();
        assert_eq!(second.active, 0);
        assert_eq!(second.dropped, 0);
        assert!(second.client_rows.is_empty());
    }

    #[test]
    fn fixture_hold_requires_a_valid_run_and_measurement_id() {
        assert_eq!(Hold::parse("3:161").unwrap().id, 161);
        for bad in ["0:161", "3:10002", "3:161:22", "3", "3:-1", "x:161"] {
            assert!(Hold::parse(bad).is_none());
        }
    }

    #[tokio::test]
    async fn local_trace_joins_http_boundaries_and_holds_only_the_selected_probe() {
        let nodes = Loopback::start_with_setup(10 * 60 * 1000, |endpoint| {
            let slot = endpoint.slot();
            let hold = (slot == 1).then_some(Hold { run: 3, id: 161 });
            Arc::get_mut(&mut endpoint.inner).unwrap().local_190_trace = Some(Trace::new(hold));
        })
        .await;
        for (run, id) in [(3, 155), (3, 161), (4, 161)] {
            nodes.endpoints[2]
                .exchange(1, body(run, id, true))
                .await
                .unwrap();
        }
        let server = nodes.endpoints[1].drain_local_190_trace().unwrap();
        let client = nodes.endpoints[2].drain_local_190_trace().unwrap();
        assert_eq!(
            (server.active, client.active, server.dropped, client.dropped),
            (0, 0, 0, 0)
        );
        assert_eq!(server.rows.len(), 3);
        assert_eq!(client.client_rows.len(), 3);
        for (received, sent) in server.rows.iter().zip(&client.client_rows) {
            let r = &received.identity;
            let s = &sent.identity;
            assert_eq!(
                (r.run, r.id, r.from, r.to, r.loaded),
                (s.run, s.id, s.from, s.to, s.loaded)
            );
            let headers = sent.headers_ns.unwrap();
            let body = sent.body_done_ns.unwrap();
            assert!(sent.verified);
            let ordered = [
                sent.http_start_ns,
                received.entered_ns,
                received.body_ready_ns,
                received.admitted_ns,
                received.reply_ready_ns,
                received.handler_return_ns,
                headers,
                body,
                sent.finished_ns,
            ];
            assert!(
                ordered.windows(2).all(|pair| pair[0] <= pair[1]),
                "{ordered:?}"
            );
            if (r.run, r.id) == (3, 161) {
                let start = received.hold_start_ns.unwrap();
                let end = received.hold_end_ns.unwrap();
                assert!(received.admitted_ns <= start);
                assert!(start + HOLD.as_nanos() as u64 <= end);
                assert!(end <= received.reply_ready_ns);
            } else {
                assert_eq!((received.hold_start_ns, received.hold_end_ns), (None, None));
            }
        }
    }
}
