use super::*;

struct ForwardWake {
    current: Mutex<Waker>, ticket: Ticket, poll: AtomicU64,
}

impl Wake for ForwardWake {
    fn wake(self: Arc<Self>) { self.wake_by_ref(); }
    fn wake_by_ref(self: &Arc<Self>) {
        self.ticket.mark(Kind::Wake, [self.poll.load(Ordering::Acquire), 0, 0, 0]);
        let actual = self.current.lock().expect("progress waker lock").clone();
        actual.wake();
    }
}

struct PendingFuture { ticket: Ticket, finished: bool, generation: u64 }
impl Drop for PendingFuture {
    fn drop(&mut self) {
        if !self.finished {
            self.ticket.mark(Kind::Cancel, [self.generation, 0, 0, 0]);
        }
    }
}

struct RestoreTask(u64);
impl Drop for RestoreTask {
    fn drop(&mut self) { TASK.with(|task| task.set(self.0)); }
}

async fn observe<F: Future>(ticket: Option<Ticket>, future: F, first: Kind, scopes_task: bool) -> F::Output {
    let Some(ticket) = ticket else { return future.await };
    let mut future = std::pin::pin!(future);
    let mut pending = PendingFuture { ticket, finished: false, generation: 0 };
    let mut notify: Option<Arc<ForwardWake>> = None;
    poll_fn(|cx| {
        let next = pending.generation + 1;
        let proxy = notify.get_or_insert_with(|| Arc::new(ForwardWake {
            current: Mutex::new(cx.waker().clone()), ticket, poll: AtomicU64::new(0),
        }));
        proxy.current.lock().expect("progress waker lock").clone_from(cx.waker());
        proxy.poll.store(next, Ordering::Release);
        pending.generation = next;
        let _task = scopes_task.then(|| RestoreTask(TASK.with(|slot| slot.replace(ticket.id))));
        ticket.mark(if next == 1 { first } else { Kind::Poll }, [next, 0, 0, 0]);
        let waker = Waker::from(proxy.clone());
        let mut proxy_cx = Context::from_waker(&waker);
        match future.as_mut().poll(&mut proxy_cx) {
            Poll::Ready(value) => {
                pending.finished = true;
                ticket.mark(Kind::FutureReady, [next, 0, 0, 0]);
                Poll::Ready(value)
            }
            Poll::Pending => {
                ticket.mark(Kind::Pending, [next, 0, 0, 0]);
                Poll::Pending
            }
        }
    }).await
}

pub async fn observe_task<F: Future>(ticket: Option<Ticket>, future: F) -> F::Output {
    observe(ticket, future, Kind::TaskFirstPoll, true).await
}

pub async fn observe_http<F: Future>(ticket: Option<Ticket>, future: F) -> F::Output {
    observe(ticket, future, Kind::HttpPoll, false).await
}

pub async fn observe_proof<F: Future>(ticket: Option<Ticket>, future: F) -> F::Output {
    observe(ticket, future, Kind::ProofPoll, false).await
}
