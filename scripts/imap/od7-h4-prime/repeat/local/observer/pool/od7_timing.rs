//! Diagnostics only. Thread-local sink installed for exactly one synchronous HTTP poll.
use std::cell::Cell;
use std::sync::atomic::{AtomicU64, Ordering};

type Sink = fn(u64, u64, u64);
thread_local! { static ACTIVE: Cell<Option<Sink>> = const { Cell::new(None) }; }
static NEXT: AtomicU64 = AtomicU64::new(1);

pub(crate) fn connection() -> u64 {
    NEXT.fetch_add(1, Ordering::Relaxed)
}

pub(crate) fn mark(stage: u64, connection: u64, detail: u64) {
    ACTIVE.with(|c| {
        if let Some(record) = c.get() {
            record(stage, connection, detail);
        }
    })
}

/// Restore the previous sink on return or unwind, before yielding to the executor.
pub fn scoped<T>(sink: Sink, action: impl FnOnce() -> T) -> T {
    struct Restore(Option<Sink>);
    impl Drop for Restore {
        fn drop(&mut self) {
            ACTIVE.with(|c| c.set(self.0));
        }
    }
    let _reset = Restore(ACTIVE.with(|c| c.replace(Some(sink))));
    action()
}

#[cfg(test)]
mod tests {
    use super::*;
    static MARKS: AtomicU64 = AtomicU64::new(0);
    fn count(_: u64, _: u64, n: u64) { MARKS.fetch_add(n, Ordering::Relaxed); }
    #[test]
    fn only_during_poll_in_current_thread() {
        mark(0, 0, 100);
        scoped(count, || {
            mark(0, 0, 1);
            scoped(|_, _, _| {}, || mark(0, 0, 100));
            std::thread::spawn(|| mark(0, 0, 100)).join().unwrap();
            mark(0, 0, 2);
        });
        let result = std::panic::catch_unwind(|| scoped(count, || panic!("test unwind")));
        assert!(result.is_err());
        mark(0, 0, 100);
        assert_eq!(MARKS.load(Ordering::Relaxed), 3);
        assert_ne!(connection(), connection());
    }
}
