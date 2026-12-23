//! Offline replacement for the single GET at the SDK boundary.
use super::{Bytes, CellPlan, Issue, payload};
use std::sync::{
    Arc,
    atomic::{AtomicU64, Ordering},
};
use std::time::Duration;

pub(crate) type Counts = Arc<[AtomicU64; 3]>;

pub(crate) struct OfflineSdk181 {
    keys: Vec<(usize, Bytes)>,
    value: Bytes,
    counts: Counts,
    latency_ns: u64,
    refuse: Option<usize>,
}

impl OfflineSdk181 {
    pub(crate) fn new(
        plan: &CellPlan<'_>, counts: Counts, latency_ns: u64, refuse: Option<usize>,
    ) -> Self {
        Self {
            keys: plan.slots.iter().map(|slot| {
                (slot.endpoint, Bytes::from(plan.keys[slot.partitions[0]][0].clone()))
            }).collect(),
            value: payload(plan.seed, plan.payload_bytes, 0),
            counts, latency_ns, refuse,
        }
    }

    pub(crate) async fn get(&self, id: usize, endpoint: usize, key: &Bytes)
        -> Result<Option<Bytes>, Issue>
    {
        let expected = &self.keys[id];
        assert_eq!(expected.0, endpoint, "GET reached the wrong fake endpoint");
        assert_eq!(expected.1, *key, "GET gave the fake SDK a different key");
        self.counts[endpoint].fetch_add(1, Ordering::Relaxed);
        let ticks = self.latency_ns + endpoint as u64 * 15_000 + (id % 77) as u64 * 100;
        tokio::time::advance(Duration::from_nanos(ticks)).await;
        if self.refuse == Some(id) {
            Ok(None)
        } else {
            Ok(Some(self.value.clone()))
        }
    }
}
