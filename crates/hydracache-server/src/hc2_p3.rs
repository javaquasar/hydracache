//! Test harness only. A window is a pair, never a queue of spawned tasks.
//! The normal service has no window. Only a test may attach one to a member.
use super::*;
use crate::imap_topology::PartitionPlacement;
use futures_util::future::BoxFuture;
use std::sync::atomic::AtomicBool;
use std::time::Duration;
use tokio::sync::oneshot;
use tokio::time::Instant;

pub(super) fn responses(
    receiver: mpsc::Receiver<QueuedResponse>,
    terminal: oneshot::Receiver<Status>,
) -> impl Stream<Item = Result<ServerEnvelope, Status>> {
    ReceiverStream::new(receiver)
        .map(|queued| {
            #[cfg(feature = "od7-read-trace")]
            od7_response_stage(&queued.frame, "hc2_reply_grpc_poll");
            queued.frame
        })
        .chain(
            futures_util::stream::once(async move { terminal.await.ok().map(Err) })
                .filter_map(std::future::ready),
        )
}

const MAX_REQUEST: usize = 4096;
const MAX_REPLY: usize = 129 * 1024;
const MAX_LOOKAHEAD: usize = 8 * 1024 * 1024;
const STALLED: Duration = Duration::from_secs(2);

#[derive(Debug)]
pub(crate) struct Window {
    permit: Semaphore,
    sending: AtomicBool,
    events: mpsc::UnboundedSender<Event>,
    hold: u64,
    release: Semaphore,
}

#[derive(Debug, PartialEq, Eq)]
enum Event {
    Proof(u64, u64),
    Ready(u64),
    Sent(u64),
    Deferred(u64),
    Cancelled(u64),
}

#[derive(Clone)]
struct Candidate {
    placement: PartitionPlacement,
    scope: [u8; 32],
    tenant: String,
    deadline: Instant,
    id: u64,
}

impl Candidate {
    fn independent(&self, b: &Self) -> bool {
        self.placement.partition != b.placement.partition
            && self.placement.epoch == b.placement.epoch
            && self.placement.primary == b.placement.primary
            && self.scope == b.scope
            && self.tenant == b.tenant
    }
}

tokio::task_local! {
    static EXPECTED: (Candidate, Arc<Window>);
}

pub(crate) fn matches_route(actual: &PartitionPlacement, scope: [u8; 32], tenant: &str) -> bool {
    EXPECTED
        .try_with(|(a, _)| &a.placement == actual && a.scope == scope && a.tenant == tenant)
        .unwrap_or(true)
}

pub(crate) fn clamp_deadline(deadline: Option<Instant>) -> Option<Instant> {
    EXPECTED
        .try_with(|(a, _)| Some(deadline.map_or(a.deadline, |d| d.min(a.deadline))))
        .unwrap_or(deadline)
}

// This hook is after the actual request_read_index call and before the lane.
pub(crate) async fn after_proof(invocation: u64) {
    if let Ok((id, w)) = EXPECTED.try_with(|(a, w)| (a.id, w.clone())) {
        let _ = w.events.send(Event::Proof(id, invocation));
        if id == w.hold {
            w.release.acquire().await.unwrap().forget();
        }
    }
}

pub(super) struct Connection<'a> {
    pub service: &'a Hc2ClientPlaneService,
    pub peer_id: &'a str,
    pub outbound: &'a OutboundQueue,
    pub identity: SessionIdentity,
    pub window: &'a Window,
}

impl Connection<'_> {
    fn select_get(&self, frame: &ClientEnvelope) -> Option<Candidate> {
        if frame.encoded_len() > MAX_REQUEST {
            return None;
        }
        let Some(client_envelope::Message::Invocation(request)) = &frame.message else {
            return None;
        };
        let meta = request.meta.as_ref()?;
        if !meta.idempotency_key.is_empty() || meta.deadline_unix_ms <= unix_time_ms() {
            return None;
        }
        let operation = request.operation.as_ref()?;
        if !matches!(operation, invocation_request::Operation::Get(_)) {
            return None;
        }
        let member = self.service.member.as_ref()?;
        let key = to_client_request(operation.clone()).ok()?;
        let deadline = Instant::now().checked_add(Duration::from_millis(
            meta.deadline_unix_ms.checked_sub(unix_time_ms())?,
        ))?;
        let placement = member
            .plane
            .p3_candidate(self.peer_id, &meta.tenant, &key)?;
        Some(Candidate {
            placement,
            scope: member.plane.event_scope(),
            tenant: meta.tenant.clone(),
            deadline,
            id: frame.correlation_id,
        })
    }

    fn run<'a>(
        &'a self,
        frame: ClientEnvelope,
        candidate: Candidate,
        turn: Option<oneshot::Receiver<()>>,
    ) -> BoxFuture<'a, Result<(), Status>> {
        let id = candidate.id;
        let deadline = candidate.deadline;
        let window = self.service.p3.clone().unwrap();
        // Detach small Bytes slices from potentially large transport buffers.
        let mut frame = ClientEnvelope::decode(frame.encode_to_vec().as_slice()).unwrap();
        let Some(client_envelope::Message::Invocation(request)) = frame.message.take() else {
            unreachable!()
        };
        let wall = request.meta.as_ref().unwrap().deadline_unix_ms;
        Box::pin(async move {
            let dispatch = dispatch_invocation_until_closed(
                self.service,
                self.peer_id,
                id,
                request,
                self.outbound,
            );
            #[cfg(feature = "od7-read-trace")]
            let dispatch = OD7_INVOCATION.scope((self.identity.connection_generation, id), async {
                od7_invocation_stage("hc2_dispatch", format_args!(""));
                let response = dispatch.await;
                od7_invocation_stage("hc2_dispatch_done", format_args!(""));
                response
            });
            let dispatch = EXPECTED.scope((candidate, window), dispatch);
            let mut response = tokio::select! {
                biased;
                _ = tokio::time::sleep_until(deadline) => expired(),
                result = dispatch => result?,
            };
            if let Some(meta) = &mut response.meta {
                meta.topology_epoch = self.service.topology_epoch();
            }
            let _ = self.window.events.send(Event::Ready(id));
            if let Some(turn) = turn {
                // A cancelled predecessor releases the turn as well.
                let _ = turn.await;
            }
            self.window.sending.store(true, Ordering::Relaxed);
            let frame = server_envelope(
                self.identity,
                id,
                server_envelope::Message::Invocation(response),
            );
            if frame.encoded_len() > MAX_REPLY {
                return Err(Status::resource_exhausted("P3 reply too large"));
            }
            let until = Instant::now() + STALLED;
            let send = async {
                if unix_time_ms() < wall && Instant::now() < deadline {
                    tokio::select! {
                        biased;
                        _ = tokio::time::sleep_until(deadline) => {},
                        sent = self.outbound.send(Ok(frame)) => return sent,
                    }
                }
                self.outbound
                    .send(Ok(server_envelope(
                        self.identity,
                        id,
                        server_envelope::Message::Invocation(expired()),
                    )))
                    .await
            };
            tokio::time::timeout_at(until, send)
                .await
                .map_err(|_| Status::deadline_exceeded("P3 output stalled"))??;
            let _ = self.window.events.send(Event::Sent(id));
            Ok(())
        })
    }
}

fn expired() -> InvocationResponse {
    wire_error(
        StableErrorCode::StableErrorDeadlineExceeded,
        "deadline expired",
    )
}

pub(super) enum Next {
    Serial(ClientEnvelope),
    Continue,
    End,
}

pub(super) struct Lookahead {
    high: u64,
    data: bool,
}

impl Lookahead {
    pub(super) fn new(high: u64, data: bool) -> Self {
        Self { high, data }
    }
    fn observe(&mut self, id: u64) -> bool {
        let fresh = id > self.high;
        self.high = self.high.max(id);
        fresh
    }

    pub(super) async fn process<S>(
        &mut self,
        cx: &Connection<'_>,
        inbound: &mut S,
        first: ClientEnvelope,
        plain: bool,
    ) -> Result<Next, Status>
    where
        S: Stream<Item = Result<ClientEnvelope, Status>> + Unpin,
    {
        if !self.observe(first.correlation_id)
            || !plain
            || !self.data
            || cx.service.state.limits().max_streams_per_connection < 2
            || !cx
                .service
                .operations()
                .is_some_and(|o| o.config.max_inflight >= 2 && !o.is_draining())
        {
            return Ok(Next::Serial(first));
        }
        let Some(a) = cx.select_get(&first) else {
            return Ok(Next::Serial(first));
        };
        let Ok(_permit) = cx.window.permit.try_acquire() else {
            return Ok(Next::Serial(first));
        };
        cx.window.sending.store(false, Ordering::Relaxed);
        let mut draining = cx.service.operations().map(|o| o.drain_signal());
        let mut stop = false;
        let mut eof = false;
        let mut deferred = None;
        let mut head = Some(cx.run(first, a.clone(), None));
        let (tx, rx) = oneshot::channel();
        let mut release = Some(tx);
        let mut turn = Some(rx);
        let mut tail = None;
        let mut second = None;
        while head.is_some() || tail.is_some() {
            tokio::select! {
                biased;
                _=cx.outbound.sender.closed()=>return Err(Status::cancelled("P3 stream lost")),
                _=wait_for_member_drain(&mut draining), if !stop=> {stop=true;}
                result=async {head.as_mut().unwrap().await}, if head.is_some()=> {
                    result?;
                    head=None;
                }
                result=async {tail.as_mut().unwrap().await}, if tail.is_some()=> {
                    result?;
                    tail=None;
                }
                item=inbound.next(), if !stop && !eof && deferred.is_none()=> {
                    let Some(frame)=item.transpose()? else {eof=true;continue};
                    let id=frame.correlation_id;
                    if id==0 || frame.generation!=cx.identity.protocol_generation
                        || frame.connection_generation!=cx.identity.connection_generation
                        || matches!(frame.message,None|Some(client_envelope::Message::Handshake(_)))
                        || (id==a.id && head.is_some()) || (Some(id)==second && tail.is_some()) {
                        reject(&cx.service.accounting);
                        return Err(Status::failed_precondition("invalid P3 envelope"));
                    }
                    let fresh=self.observe(id);
                    if let Some(client_envelope::Message::Cancel(cancel))=&frame.message {
                        let target=cancel.correlation_id;
                        if target==a.id && head.take().is_some() ||
                            Some(target)==second && tail.take().is_some() {
                            let _=cx.window.events.send(Event::Cancelled(target));
                        }
                    } else if let Some(b)=(fresh && turn.is_some() && !cx.window.sending.load(Ordering::Relaxed))
                        .then(||cx.select_get(&frame)).flatten().filter(|b|a.independent(b)) {
                        second=Some(id);
                        tail=Some(cx.run(frame,b,turn.take()));
                    } else {
                        if frame.encoded_len()>MAX_LOOKAHEAD {
                            return Err(Status::resource_exhausted("P3 lookahead too large"));
                        }
                        deferred=Some(frame.encode_to_vec());
                        let _=cx.window.events.send(Event::Deferred(id));
                    }
                }
            }
            if head.is_none() {
                if let Some(tx) = release.take() {
                    let _ = tx.send(());
                }
            }
        }
        if let Some(bytes) = deferred {
            stop |= cx.service.operations().is_some_and(|ops| ops.is_draining());
            let frame = ClientEnvelope::decode(bytes.as_slice())
                .map_err(|_| Status::internal("P3 buffered frame"))?;
            if stop {
                if matches!(frame.message, Some(client_envelope::Message::Invocation(_))) {
                    let denied = wire_error(
                        StableErrorCode::StableErrorUnavailable,
                        "IMap member is draining",
                    );
                    let frame = server_envelope(
                        cx.identity,
                        frame.correlation_id,
                        server_envelope::Message::Invocation(denied),
                    );
                    tokio::time::timeout(STALLED, cx.outbound.send(Ok(frame)))
                        .await
                        .map_err(|_| Status::deadline_exceeded("P3 drain stalled"))??;
                }
                return Ok(Next::End);
            }
            return Ok(Next::Serial(frame));
        }
        Ok(if stop || eof {
            Next::End
        } else {
            Next::Continue
        })
    }
}

#[path = "hc2_p3_tests.rs"]
mod tests;
