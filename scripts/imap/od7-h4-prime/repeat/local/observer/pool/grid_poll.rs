// The ticket follows one future poll, never the worker thread after Pending.
#[cfg(feature = "od7-read-trace")]
async fn od7_http_progress<F: std::future::Future>(
    ticket: Option<progress::Ticket>,
    future: F,
) -> F::Output {
    use std::cell::Cell;
    thread_local! {
        static CURRENT: Cell<Option<progress::Ticket>> = const { Cell::new(None) };
    }
    struct Restore(Option<progress::Ticket>);
    impl Drop for Restore {
        fn drop(&mut self) {
            CURRENT.with(|x| x.set(self.0));
        }
    }
    fn report(stage: u64, conn: u64, detail: u64) {
        CURRENT.with(|x| {
            if let Some(t) = x.get() {
                t.mark(progress::Kind::HttpPool, [stage, conn, detail, 0]);
            }
        });
    }
    let Some(ticket) = ticket else { return future.await };
    let mut wrapped = std::pin::pin!(future);
    std::future::poll_fn(|cx| {
        let _restore = Restore(CURRENT.with(|x| x.replace(Some(ticket))));
        hyper_util::od7_timing::scoped(report, || wrapped.as_mut().poll(cx))
    }).await
}
