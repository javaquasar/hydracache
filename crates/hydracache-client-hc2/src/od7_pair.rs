//! Bounded request-stage collection for one opt-in diagnostic block.

use std::collections::HashMap;
use std::future::Future;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Mutex;
use std::time::Instant;

static ACTIVE: AtomicBool = AtomicBool::new(false);
static BLOCK: Mutex<Option<Block>> = Mutex::new(None);
tokio::task_local! { static SLOT: usize; }

#[derive(Debug, Default, Clone, Copy)]
pub struct RequestStages {
    pub generation: u64,
    pub correlation: u64,
    pub invoke_submit_ns: Option<u64>,
    pub grpc_send_poll_ns: Option<u64>,
    pub grpc_decoded_response_ns: Option<u64>,
    pub invoke_done_ns: Option<u64>,
}

struct Block {
    start: Instant,
    by_request: HashMap<(u64, u64), usize>,
    rows: Vec<RequestStages>,
    repeated_stages: u64,
}

pub struct Capture {
    pub rows: Vec<RequestStages>,
    pub repeated_stages: u64,
}

pub struct Guard {
    finished: bool,
}

impl Guard {
    pub fn start(start: Instant, count: usize) -> Self {
        let mut slot = BLOCK.lock().unwrap();
        assert!(slot.is_none(), "one request trace block at a time");
        *slot = Some(Block {
            start,
            by_request: HashMap::with_capacity(count),
            rows: vec![RequestStages::default(); count],
            repeated_stages: 0,
        });
        ACTIVE.store(true, Ordering::Release);
        Self { finished: false }
    }

    pub fn finish(mut self) -> Capture {
        ACTIVE.store(false, Ordering::Release);
        let block = BLOCK.lock().unwrap().take().expect("active trace block");
        self.finished = true;
        Capture {
            rows: block.rows,
            repeated_stages: block.repeated_stages,
        }
    }
}

impl Drop for Guard {
    fn drop(&mut self) {
        if !self.finished {
            ACTIVE.store(false, Ordering::Release);
            BLOCK.lock().unwrap().take();
        }
    }
}

pub async fn within<T>(slot: usize, operation: impl Future<Output = T>) -> T {
    SLOT.scope(slot, operation).await
}

pub(crate) fn record(generation: u64, correlation: u64, stage: &str) {
    if !ACTIVE.load(Ordering::Acquire) {
        return;
    }
    let now = Instant::now();
    let mut block = BLOCK.lock().unwrap();
    let Some(block) = block.as_mut() else { return };
    let request = (generation, correlation);
    let row_id = if stage == "invoke_submit" {
        let Ok(slot) = SLOT.try_with(|slot| *slot) else {
            return;
        };
        if slot >= block.rows.len()
            || block.by_request.contains_key(&request)
            || block.rows[slot].invoke_submit_ns.is_some()
        {
            block.repeated_stages += 1;
            return;
        }
        block.by_request.insert(request, slot);
        block.rows[slot].generation = generation;
        block.rows[slot].correlation = correlation;
        slot
    } else {
        let Some(&slot) = block.by_request.get(&request) else {
            return;
        };
        slot
    };
    let time: u64 = now
        .saturating_duration_since(block.start)
        .as_nanos()
        .try_into()
        .unwrap();
    let row = &mut block.rows[row_id];
    let target = match stage {
        "invoke_submit" => &mut row.invoke_submit_ns,
        "grpc_send_poll" => &mut row.grpc_send_poll_ns,
        "grpc_decoded_response" => &mut row.grpc_decoded_response_ns,
        "invoke_done" => &mut row.invoke_done_ns,
        _ => return,
    };
    if target.is_some() {
        block.repeated_stages += 1;
    } else {
        *target = Some(time);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn pair_trace_joins_poll_and_response_to_the_scoped_id() {
        let guard = Guard::start(Instant::now(), 3);
        within(2, async { record(75003, 1, "invoke_submit") }).await;
        record(75002, 1, "grpc_send_poll");
        record(75003, 1, "grpc_send_poll");
        record(75003, 1, "grpc_decoded_response");
        record(75003, 1, "invoke_done");
        let capture = guard.finish();
        assert_eq!(capture.repeated_stages, 0);
        assert!(capture.rows[0].invoke_submit_ns.is_none());
        assert!(capture.rows[1].invoke_submit_ns.is_none());
        let row = capture.rows[2];
        assert_eq!((row.generation, row.correlation), (75003, 1));
        assert!(row.invoke_submit_ns <= row.grpc_send_poll_ns);
        assert!(row.grpc_send_poll_ns <= row.grpc_decoded_response_ns);
        assert!(row.grpc_decoded_response_ns <= row.invoke_done_ns && row.invoke_done_ns.is_some());
    }
}
