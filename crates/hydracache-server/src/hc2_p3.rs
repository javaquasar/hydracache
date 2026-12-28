//! Opt-in OD-7 diagnostic window. A member can hold one pair at a time.
use super::*;
use crate::imap_topology::PartitionPlacement;
use futures_util::future::BoxFuture;
use std::fmt::Write as _;
#[cfg(test)]
use std::future::Future;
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
    paired: bool,
    admitted_pairs: AtomicU64,
    started_followers_before_head_ready: AtomicU64,
    completed_pairs: AtomicU64,
    incompatible: [AtomicU64; Reason::ALL.len()],
    serial_limit: AtomicU64,
    serial_busy: AtomicU64,
    #[cfg(test)]
    events: Option<mpsc::UnboundedSender<Event>>,
    #[cfg(test)]
    hold: Option<u64>,
    #[cfg(test)]
    release: Semaphore,
}

#[derive(Debug, Default, PartialEq, Eq)]
pub(super) struct Snapshot {
    pub admitted_pairs: u64,
    pub started_followers_before_head_ready: u64,
    pub completed_pairs: u64,
    pub incompatible_followers: u64,
}

#[derive(Clone, Copy)]
enum Reason {
    Correlation,
    WindowFull,
    HeadReply,
    Operation,
    IneligibleGet,
    SamePartition,
    DifferentAuthority,
}

impl Reason {
    const ALL: [Self; 7] = [
        Self::Correlation,
        Self::WindowFull,
        Self::HeadReply,
        Self::Operation,
        Self::IneligibleGet,
        Self::SamePartition,
        Self::DifferentAuthority,
    ];

    fn label(self) -> &'static str {
        match self {
            Self::Correlation => "correlation",
            Self::WindowFull => "window_full",
            Self::HeadReply => "head_reply",
            Self::Operation => "operation",
            Self::IneligibleGet => "ineligible_get",
            Self::SamePartition => "same_partition",
            Self::DifferentAuthority => "different_authority",
        }
    }
}

impl Window {
    #[cfg(any(test, target_os = "linux"))]
    pub(crate) fn new(paired: bool) -> Self {
        Self {
            permit: Semaphore::new(1),
            paired,
            admitted_pairs: AtomicU64::new(0),
            started_followers_before_head_ready: AtomicU64::new(0),
            completed_pairs: AtomicU64::new(0),
            incompatible: Default::default(),
            serial_limit: AtomicU64::new(0),
            serial_busy: AtomicU64::new(0),
            #[cfg(test)]
            events: None,
            #[cfg(test)]
            hold: Some(0),
            #[cfg(test)]
            release: Semaphore::new(0),
        }
    }

    #[cfg(test)]
    fn for_test(paired: bool, hold: u64) -> (Self, mpsc::UnboundedReceiver<Event>) {
        let (events, receiver) = mpsc::unbounded_channel();
        (
            Self {
                events: Some(events),
                hold: Some(hold),
                ..Self::new(paired)
            },
            receiver,
        )
    }

    pub(super) fn paired(&self) -> bool {
        self.paired
    }

    fn reject_follower(&self, reason: Reason) {
        self.incompatible[reason as usize].fetch_add(1, Ordering::Relaxed);
    }

    fn snapshot(&self) -> Snapshot {
        Snapshot {
            admitted_pairs: self.admitted_pairs.load(Ordering::Relaxed),
            started_followers_before_head_ready: self
                .started_followers_before_head_ready
                .load(Ordering::Relaxed),
            completed_pairs: self.completed_pairs.load(Ordering::Relaxed),
            incompatible_followers: self
                .incompatible
                .iter()
                .map(|count| count.load(Ordering::Relaxed))
                .sum(),
        }
    }

    pub(super) fn prometheus(&self, output: &mut String) {
        let snapshot = self.snapshot();
        let prefix = "hydracache_hc2_od7_p3";
        let _ = writeln!(
            output,
            "# TYPE {prefix}_enabled gauge\n{prefix}_enabled {}",
            u8::from(self.paired)
        );
        for (name, value) in [
            ("admitted_pairs", snapshot.admitted_pairs),
            (
                "started_followers_before_head_ready",
                snapshot.started_followers_before_head_ready,
            ),
            ("completed_pairs", snapshot.completed_pairs),
            ("incompatible_followers", snapshot.incompatible_followers),
            ("serial_limit", self.serial_limit.load(Ordering::Relaxed)),
            ("serial_busy", self.serial_busy.load(Ordering::Relaxed)),
        ] {
            let _ = writeln!(
                output,
                "# TYPE {prefix}_{name}_total counter\n{prefix}_{name}_total {value}"
            );
        }
        let name = format!("{prefix}_incompatible_followers_by_reason_total");
        let _ = writeln!(output, "# TYPE {name} counter");
        for reason in Reason::ALL {
            let value = self.incompatible[reason as usize].load(Ordering::Relaxed);
            let _ = writeln!(output, "{name}{{reason=\"{}\"}} {value}", reason.label());
        }
    }

    #[cfg(test)]
    fn record(&self, event: Event) {
        if let Some(events) = &self.events {
            let _ = events.send(event);
        }
    }
}

#[cfg(test)]
#[derive(Debug, PartialEq, Eq)]
enum Event {
    SerialStart(u64),
    Proof(u64, u128),
    Ready(u64),
    Sent(u64),
    Deferred(u64),
    Cancelled(u64),
}

#[derive(Clone)]
struct Candidate {
    placement: PartitionPlacement,
    term: u64,
    scope: [u8; 32],
    tenant: String,
    deadline: Instant,
    id: u64,
}

impl Candidate {
    fn check_follower(&self, b: &Self) -> Result<(), Reason> {
        if self.placement.partition == b.placement.partition {
            return Err(Reason::SamePartition);
        }
        if self.term != b.term
            || self.placement.epoch != b.placement.epoch
            || self.placement.primary != b.placement.primary
            || self.scope != b.scope
            || self.tenant != b.tenant
        {
            return Err(Reason::DifferentAuthority);
        }
        Ok(())
    }
}

tokio::task_local! {
    static EXPECTED: Candidate;
}

pub(crate) fn matches_route(
    actual: &PartitionPlacement,
    term: u64,
    scope: [u8; 32],
    tenant: &str,
) -> bool {
    EXPECTED
        .try_with(|a| {
            &a.placement == actual && a.term == term && a.scope == scope && a.tenant == tenant
        })
        .unwrap_or(true)
}

pub(crate) fn clamp_deadline(deadline: Option<Instant>) -> Option<Instant> {
    EXPECTED
        .try_with(|a| Some(deadline.map_or(a.deadline, |d| d.min(a.deadline))))
        .unwrap_or(deadline)
}

#[cfg(test)]
tokio::task_local! {
    static TEST_INVOCATION: (u64, Arc<Window>);
}

// Test-only hold after the actual request_read_index call and before the lane.
#[cfg(test)]
pub(crate) async fn after_proof(context: u128) {
    if let Ok((id, w)) = TEST_INVOCATION.try_with(|(id, w)| (*id, w.clone())) {
        w.record(Event::Proof(id, context));
        if w.hold.is_none_or(|held| id == held) {
            w.release.acquire().await.unwrap().forget();
        }
    }
}

#[cfg(test)]
pub(super) async fn serial_dispatch<T>(
    service: &Hc2ClientPlaneService,
    id: Option<u64>,
    dispatch: impl Future<Output = T>,
) -> T {
    match (service.p3.as_ref().filter(|window| !window.paired()), id) {
        (Some(window), Some(id)) => {
            window.record(Event::SerialStart(id));
            let response = TEST_INVOCATION.scope((id, window.clone()), dispatch).await;
            window.record(Event::Ready(id));
            response
        }
        _ => dispatch.await,
    }
}

#[cfg(test)]
pub(super) fn serial_sent(service: &Hc2ClientPlaneService, id: u64) {
    if let Some(window) = service.p3.as_ref().filter(|window| !window.paired()) {
        window.record(Event::Sent(id));
    }
}

struct Position<'a> {
    candidate: Candidate,
    ready: Arc<AtomicBool>,
    job: BoxFuture<'a, Result<(), Status>>,
}

fn buffered(bytes: &[u8]) -> Result<ClientEnvelope, Status> {
    ClientEnvelope::decode(bytes).map_err(|_| Status::internal("P3 buffered frame"))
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
        let (placement, term) = member
            .plane
            .p3_candidate(self.peer_id, &meta.tenant, &key)?;
        Some(Candidate {
            placement,
            term,
            scope: member.plane.event_scope(),
            tenant: meta.tenant.clone(),
            deadline,
            id: frame.correlation_id,
        })
    }

    #[cfg(test)]
    fn run<'a>(
        &'a self,
        frame: ClientEnvelope,
        candidate: Candidate,
        turn: Option<oneshot::Receiver<()>>,
    ) -> BoxFuture<'a, Result<(), Status>> {
        self.run_position(frame, candidate, turn, None)
    }

    fn run_position<'a>(
        &'a self,
        frame: ClientEnvelope,
        candidate: Candidate,
        turn: Option<oneshot::Receiver<()>>,
        progress: Option<(Arc<AtomicBool>, Option<Arc<AtomicBool>>)>,
    ) -> BoxFuture<'a, Result<(), Status>> {
        let id = candidate.id;
        let deadline = candidate.deadline;
        let (ready, predecessor) = progress.unzip();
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
            #[cfg(test)]
            let dispatch = TEST_INVOCATION.scope((id, self.service.p3.clone().unwrap()), dispatch);
            let dispatch = EXPECTED.scope(candidate.clone(), async {
                if predecessor
                    .flatten()
                    .is_some_and(|p| !p.load(Ordering::Relaxed))
                {
                    self.window
                        .started_followers_before_head_ready
                        .fetch_add(1, Ordering::Relaxed);
                }
                dispatch.await
            });
            let response = tokio::select! {
                biased;
                _ = tokio::time::sleep_until(deadline) => expired(),
                result = dispatch => result?,
            };
            if let Some(ready) = ready {
                ready.store(true, Ordering::Relaxed);
            }
            #[cfg(test)]
            self.window.record(Event::Ready(id));
            if let Some(turn) = turn {
                // A cancelled predecessor releases the turn as well.
                let _ = turn.await;
            }
            tokio::time::timeout(
                STALLED,
                self.send_invocation(id, response, Some((&candidate, wall))),
            )
            .await
            .map_err(|_| Status::deadline_exceeded("P3 output stalled"))??;
            #[cfg(test)]
            self.window.record(Event::Sent(id));
            Ok(())
        })
    }

    async fn send_invocation(
        &self,
        id: u64,
        response: InvocationResponse,
        guard: Option<(&Candidate, u64)>,
    ) -> Result<(), Status> {
        let mut frame = server_envelope(
            self.identity,
            id,
            server_envelope::Message::Invocation(response),
        );
        let mut expired_response = false;
        loop {
            let deadline = guard
                .map(|(candidate, _)| candidate.deadline)
                .filter(|_| !expired_response);
            let before = frame.encoded_len();
            if before > MAX_REPLY {
                return Err(Status::resource_exhausted("P3 reply too large"));
            }
            let reservation = self.outbound.reserve(Some(before));
            let reserved = match deadline {
                Some(deadline) => tokio::select! {
                    biased;
                    _ = tokio::time::sleep_until(deadline) => None,
                    result = reservation => Some(result?),
                },
                None => Some(reservation.await?),
            };

            let Some(server_envelope::Message::Invocation(response)) = &mut frame.message else {
                unreachable!("P3 only sends invocation responses");
            };
            let member = self
                .service
                .member
                .as_ref()
                .expect("P3 requires a distributed member");
            let view = member.grid.partition_snapshot();
            let topology_epoch = view
                .as_ref()
                .filter(|snapshot| snapshot.applied_index == snapshot.commit_index)
                .map_or(0, |snapshot| snapshot.epoch.value());
            let mut replaced = false;
            if let Some((candidate, wall)) = guard {
                let stale = response.result.is_some()
                    && !view.as_ref().is_some_and(|view| {
                        member
                            .plane
                            .p3_route_current(view, &candidate.placement, candidate.term)
                    });
                if !expired_response
                    && (reserved.is_none()
                        || unix_time_ms() >= wall
                        || Instant::now() >= candidate.deadline)
                {
                    *response = expired();
                    expired_response = true;
                    replaced = true;
                } else if stale {
                    *response = wire_error(
                        StableErrorCode::StableErrorUnavailable,
                        "P3 owner route changed",
                    );
                    replaced = true;
                }
            }
            if let Some(meta) = &mut response.meta {
                meta.topology_epoch = topology_epoch;
            }
            // Return both permits and reserve for the replacement's exact size.
            if let Some((slot, bytes)) = reserved {
                if !replaced
                    && frame.encoded_len() == before
                    && (expired_response
                        || guard.is_none_or(|(candidate, wall)| {
                            unix_time_ms() < wall && Instant::now() < candidate.deadline
                        }))
                {
                    OutboundQueue::enqueue(slot, bytes, Ok(frame));
                    return Ok(());
                }
            }
        }
    }

    fn position<'a>(
        &'a self,
        frame: ClientEnvelope,
        candidate: Candidate,
        predecessor: Option<(&Position<'_>, oneshot::Receiver<()>)>,
    ) -> Position<'a> {
        let ready = Arc::new(AtomicBool::new(false));
        let (previous, turn) = predecessor
            .map(|(head, turn)| (head.ready.clone(), turn))
            .unzip();
        let job = self.run_position(
            frame,
            candidate.clone(),
            turn,
            Some((ready.clone(), previous)),
        );
        Position {
            candidate,
            ready,
            job,
        }
    }

    fn follow<'a>(
        &'a self,
        head: &Position<'_>,
        frame: ClientEnvelope,
        candidate: Candidate,
    ) -> (Position<'a>, oneshot::Sender<()>) {
        let (release, turn) = oneshot::channel();
        self.window.admitted_pairs.fetch_add(1, Ordering::Relaxed);
        (self.position(frame, candidate, Some((head, turn))), release)
    }

    fn follower(
        &self,
        head: &Candidate,
        frame: &ClientEnvelope,
        fresh: bool,
        position_free: bool,
        head_ready: bool,
    ) -> Result<Candidate, Reason> {
        if !fresh {
            return Err(Reason::Correlation);
        }
        if !position_free {
            return Err(Reason::WindowFull);
        }
        if head_ready {
            return Err(Reason::HeadReply);
        }
        if !matches!(&frame.message, Some(client_envelope::Message::Invocation(request))
            if matches!(request.operation, Some(invocation_request::Operation::Get(_))))
        {
            return Err(Reason::Operation);
        }
        let follower = self.select_get(frame).ok_or(Reason::IneligibleGet)?;
        head.check_follower(&follower)?;
        Ok(follower)
    }
}

fn expired() -> InvocationResponse {
    wire_error(
        StableErrorCode::StableErrorDeadlineExceeded,
        "deadline expired",
    )
}

#[expect(
    clippy::large_enum_variant,
    reason = "Boxing Serial would add a per-frame allocation to P3's serial fallback"
)]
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
        if !self.observe(first.correlation_id) || !plain || !self.data {
            return Ok(Next::Serial(first));
        }
        let Some(a) = cx.select_get(&first) else {
            return Ok(Next::Serial(first));
        };
        if cx.service.state.limits().max_streams_per_connection < 2
            || !cx
                .service
                .operations()
                .is_some_and(|o| o.config.max_inflight >= 2 && !o.is_draining())
        {
            cx.window.serial_limit.fetch_add(1, Ordering::Relaxed);
            return Ok(Next::Serial(first));
        }
        let Ok(_permit) = cx.window.permit.try_acquire() else {
            cx.window.serial_busy.fetch_add(1, Ordering::Relaxed);
            return Ok(Next::Serial(first));
        };
        let mut draining = cx.service.operations().map(|o| o.drain_signal());
        let mut stop = false;
        let mut eof = false;
        // The flag belongs to this already-observed frame. Only capacity or an
        // output stall can defer a fresh candidate for reconsideration.
        let mut deferred: Option<(Vec<u8>, bool)> = None;
        let mut head = cx.position(first, a, None);
        let mut tail: Option<(Position<'_>, oneshot::Sender<()>)> = None;
        let mut completes_pair = false;
        loop {
            let sent = tokio::select! {
                biased;
                _ = cx.outbound.sender.closed() => return Err(Status::cancelled("P3 stream lost")),
                _ = wait_for_member_drain(&mut draining), if !stop => {
                    stop = true;
                    continue;
                }
                result = &mut head.job => {
                    result?;
                    true
                }
                result = async { (&mut tail.as_mut().unwrap().0.job).await }, if tail.is_some() => {
                    result?;
                    return Err(Status::internal("P3 reply passed its predecessor"));
                }
                item = inbound.next(), if !stop && !eof && deferred.is_none() => {
                    let Some(frame) = item.transpose()? else { eof = true; continue };
                    let id = frame.correlation_id;
                    if id == 0 || frame.generation != cx.identity.protocol_generation
                        || frame.connection_generation != cx.identity.connection_generation
                        || matches!(frame.message, None | Some(client_envelope::Message::Handshake(_)))
                        || id == head.candidate.id || tail.as_ref().is_some_and(|(b, _)| id == b.candidate.id) {
                        reject(&cx.service.accounting);
                        return Err(Status::failed_precondition("invalid P3 envelope"));
                    }
                    let fresh = self.observe(id);
                    if let Some(client_envelope::Message::Cancel(cancel)) = &frame.message {
                        let target = cancel.correlation_id;
                        if target != head.candidate.id {
                            if tail.as_ref().is_some_and(|(b, _)| target == b.candidate.id) {
                                tail = None;
                                #[cfg(test)]
                                cx.window.record(Event::Cancelled(target));
                            }
                            continue;
                        }
                        #[cfg(test)]
                        cx.window.record(Event::Cancelled(target));
                        false
                    } else {
                        match cx.follower(&head.candidate, &frame, fresh, tail.is_none(), head.ready.load(Ordering::Relaxed)) {
                            Ok(b) => tail = Some(cx.follow(&head, frame, b)),
                            Err(reason) => {
                                let retry = matches!(reason, Reason::WindowFull | Reason::HeadReply);
                                if !retry {
                                    cx.window.reject_follower(reason);
                                }
                                if frame.encoded_len() > MAX_LOOKAHEAD {
                                    return Err(Status::resource_exhausted("P3 lookahead too large"));
                                }
                                deferred = Some((frame.encode_to_vec(), retry));
                                #[cfg(test)]
                                cx.window.record(Event::Deferred(id));
                            }
                        }
                        continue;
                    }
                }
            };
            if sent && completes_pair {
                cx.window.completed_pairs.fetch_add(1, Ordering::Relaxed);
            }
            // Drop the predecessor (and its invocation permit) before refilling.
            drop(head);
            stop |= cx.service.operations().is_some_and(|ops| ops.is_draining());
            if let Some((next, release)) = tail.take() {
                head = next;
                completes_pair = sent;
                let _ = release.send(());
                if !stop && !head.ready.load(Ordering::Relaxed) {
                    if let Some((bytes, true)) = &deferred {
                        let frame = buffered(bytes)?;
                        match cx.follower(&head.candidate, &frame, true, true, false) {
                            Ok(c) => {
                                deferred = None;
                                tail = Some(cx.follow(&head, frame, c));
                            }
                            Err(reason) => {
                                cx.window.reject_follower(reason);
                                deferred.as_mut().unwrap().1 = false;
                            }
                        }
                    }
                }
                continue;
            }
            if let Some((bytes, retry)) = deferred {
                let frame = buffered(&bytes)?;
                if stop {
                    if matches!(frame.message, Some(client_envelope::Message::Invocation(_))) {
                        let denied = wire_error(
                            StableErrorCode::StableErrorUnavailable,
                            "IMap member is draining",
                        );
                        tokio::time::timeout(
                            STALLED,
                            cx.send_invocation(frame.correlation_id, denied, None),
                        )
                        .await
                        .map_err(|_| Status::deadline_exceeded("P3 drain stalled"))??;
                    }
                    return Ok(Next::End);
                }
                if retry {
                    if let Some(candidate) = cx.select_get(&frame) {
                        head = cx.position(frame, candidate, None);
                        completes_pair = false;
                        deferred = None;
                        continue;
                    }
                    cx.window.reject_follower(Reason::HeadReply);
                }
                return Ok(Next::Serial(frame));
            }
            break;
        }
        Ok(if stop || eof {
            Next::End
        } else {
            Next::Continue
        })
    }
}

#[cfg(test)]
#[test]
fn p3_mode_and_zero_counters_are_visible_for_both_selected_modes() {
    for paired in [false, true] {
        let window = Window::new(paired);
        let mut metrics = String::new();
        window.prometheus(&mut metrics);
        assert!(metrics
            .lines()
            .any(|line| line == format!("hydracache_hc2_od7_p3_enabled {}", u8::from(paired))));
        for name in [
            "admitted_pairs",
            "started_followers_before_head_ready",
            "completed_pairs",
            "incompatible_followers",
        ] {
            assert!(metrics
                .lines()
                .any(|line| line == format!("hydracache_hc2_od7_p3_{name}_total 0")));
        }
        if paired {
            window.reject_follower(Reason::SamePartition);
            metrics.clear();
            window.prometheus(&mut metrics);
            assert!(metrics.contains("hydracache_hc2_od7_p3_incompatible_followers_total 1\n"));
            assert!(metrics.contains("hydracache_hc2_od7_p3_incompatible_followers_by_reason_total{reason=\"same_partition\"} 1\n"));
        }
    }
}

#[cfg(test)]
#[path = "hc2_p3_tests.rs"]
mod tests;
