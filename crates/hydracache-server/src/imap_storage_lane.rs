//! Exclusion shared by synchronous maintenance, reads and final proposals.
//! Only GET and the final PUT proposal queue. Dropping a Tokio lock future
//! cancels its FIFO reservation; no standard guard spans a suspension.
use tokio::sync::{Mutex, MutexGuard};
use tokio::time::{timeout_at, Instant};

#[derive(Default)]
pub(super) struct Storage {
    // Tokio mutexes do not poison on their own. Keep the poison bit inside
    // the same exclusion so it is published before waking the next waiter.
    poisoned: Mutex<bool>,
    #[cfg(test)]
    pub(super) queued: tokio::sync::Notify,
}

pub(super) struct Guard<'a>(MutexGuard<'a, bool>);

impl Drop for Guard<'_> {
    fn drop(&mut self) {
        if std::thread::panicking() {
            *self.0 = true;
        }
    }
}

impl<'a> Guard<'a> {
    fn checked(lock: MutexGuard<'a, bool>) -> Result<Self, ()> {
        if *lock {
            Err(())
        } else {
            Ok(Self(lock))
        }
    }
}

impl Storage {
    pub(super) fn try_lock(&self) -> Result<Guard<'_>, ()> {
        Guard::checked(self.poisoned.try_lock().map_err(|_| ())?)
    }

    pub(super) async fn acquire(&self, deadline: Instant) -> Result<Guard<'_>, ()> {
        let acquire = self.poisoned.lock();
        #[cfg(any(test, feature = "od7-read-trace"))]
        let mut future = std::pin::pin!(acquire);
        #[cfg(any(test, feature = "od7-read-trace"))]
        let acquire = {
            use std::future::{poll_fn, Future};
            #[cfg(feature = "od7-read-trace")]
            let mut noted_pending = false;
            poll_fn(move |cx| {
                let result = future.as_mut().poll(cx);
                if result.is_pending() {
                    #[cfg(test)]
                    self.queued.notify_one();
                    #[cfg(feature = "od7-read-trace")]
                    if !noted_pending {
                        noted_pending = true;
                        crate::imap_od7_lane_probe::point("h2_lane_pending");
                    }
                }
                result
            })
        };
        #[cfg(feature = "od7-read-trace")]
        let mut cancellation =
            crate::imap_od7_lane_probe::Cancellation::track("h2_lane_wait_cancelled", deadline);
        let queued = timeout_at(deadline, acquire).await;
        #[cfg(feature = "od7-read-trace")]
        cancellation.complete();
        #[cfg(feature = "od7-read-trace")]
        if queued.is_err() {
            crate::imap_od7_lane_probe::deadline("h2_lane_wait_expired", deadline);
        }
        let lock = queued.map_err(|_| ())?;
        Guard::checked(lock)
    }
}
