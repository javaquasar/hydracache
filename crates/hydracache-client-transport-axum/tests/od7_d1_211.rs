//! Paired D1 embedded GET workload with caller-thread gross allocations.
//!
//! Build this identical source against B74 and the current static dispatch.
#![cfg(target_os = "linux")]

use hydracache_client_protocol::{
    ClientRequest, ClientRequestEnvelope, ClientResponse, Namespace, StructuredKey,
};
use hydracache_client_transport_axum::{ClientIdentity, ClientSurfaceLimits, ClientSurfaceState};
use serde_json::json;
use std::alloc::{GlobalAlloc, Layout, System};
use std::cell::Cell;
use std::fs::OpenOptions;
use std::io::{BufWriter, Write};
use std::marker::PhantomData;
use std::path::Path;
use std::rc::Rc;
use std::time::{Duration, Instant};

#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
struct AllocationCounters {
    gross_allocated_bytes: u64,
    allocations: u64,
    zeroed_allocations: u64,
    reallocations: u64,
    overflow: bool,
}

#[derive(Clone, Copy)]
enum AllocationKind {
    Alloc,
    Zeroed,
    Realloc,
}

impl AllocationCounters {
    fn record(&mut self, kind: AllocationKind, bytes: usize) {
        let calls = match kind {
            AllocationKind::Alloc => &mut self.allocations,
            AllocationKind::Zeroed => &mut self.zeroed_allocations,
            AllocationKind::Realloc => &mut self.reallocations,
        };
        let total = u64::try_from(bytes)
            .ok()
            .and_then(|bytes| self.gross_allocated_bytes.checked_add(bytes));
        if let (Some(total), Some(count)) = (total, calls.checked_add(1)) {
            self.gross_allocated_bytes = total;
            *calls = count;
        } else {
            // Allocator hooks must never panic. Refuse the receipt after leaving the scope.
            self.overflow = true;
        }
    }

    fn receipt(self, operations: usize, end_ns: u64) -> Option<serde_json::Value> {
        if self.overflow || operations == 0 || end_ns == 0 || self.gross_allocated_bytes == 0 {
            return None;
        }
        Some(json!({
            "schema_version": 1,
            "source": "rust_global_alloc_system",
            "scope": "calling_thread_measured_phase",
            "unit": "gross_allocated_bytes_per_operation",
            "operations": operations,
            "gross_allocated_bytes": self.gross_allocated_bytes,
            "gross_allocated_bytes_per_operation": self.gross_allocated_bytes as f64 / operations as f64,
            "start_ns": 0,
            "end_ns": end_ns,
            "allocations": self.allocations,
            "zeroed_allocations": self.zeroed_allocations,
            "reallocations": self.reallocations,
            "overflow": self.overflow,
        }))
    }
}

thread_local! {
    // The test invokes the embedded GET synchronously on this same thread.
    // Other test-harness threads do not belong to the measurement.
    static ALLOCATIONS: Cell<Option<AllocationCounters>> = const { Cell::new(None) };
}

fn record_success(pointer: *mut u8, bytes: usize, kind: AllocationKind) {
    if !pointer.is_null() {
        let _ = ALLOCATIONS.try_with(|current| {
            if let Some(mut counters) = current.get() {
                counters.record(kind, bytes);
                current.set(Some(counters));
            }
        });
    }
}

struct CountingAllocator;

#[global_allocator]
static ALLOCATOR: CountingAllocator = CountingAllocator;

unsafe impl GlobalAlloc for CountingAllocator {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        // SAFETY: Delegate the unchanged request to System.
        let pointer = unsafe { System.alloc(layout) };
        record_success(pointer, layout.size(), AllocationKind::Alloc);
        pointer
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        // SAFETY: Delegate the unchanged request to System.
        let pointer = unsafe { System.alloc_zeroed(layout) };
        record_success(pointer, layout.size(), AllocationKind::Zeroed);
        pointer
    }

    unsafe fn realloc(&self, pointer: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        // SAFETY: Delegate the live System pointer, original layout and new size.
        let new_pointer = unsafe { System.realloc(pointer, layout, new_size) };
        // Full destination size, regardless of whether System moved the allocation.
        record_success(new_pointer, new_size, AllocationKind::Realloc);
        new_pointer
    }

    unsafe fn dealloc(&self, pointer: *mut u8, layout: Layout) {
        // SAFETY: Delegate the live System pointer and its current layout.
        unsafe { System.dealloc(pointer, layout) };
    }
}

struct AllocationScope {
    armed: bool,
    _caller_thread: PhantomData<Rc<()>>,
}

impl AllocationScope {
    fn start() -> Self {
        ALLOCATIONS.with(|current| {
            assert!(current.get().is_none(), "nested D1 allocation scope");
            current.set(Some(AllocationCounters::default()));
        });
        Self {
            armed: true,
            _caller_thread: PhantomData,
        }
    }

    fn finish(mut self) -> AllocationCounters {
        let counters = ALLOCATIONS
            .with(Cell::take)
            .expect("missing D1 allocation scope");
        self.armed = false;
        counters
    }
}

impl Drop for AllocationScope {
    fn drop(&mut self) {
        if self.armed {
            let _ = ALLOCATIONS.try_with(Cell::take);
        }
    }
}

const KEYS: usize = 271;
const SEED: usize = 75007;
const SECOND: u64 = 1_000_000_000;

fn elapsed_ns(start: Instant) -> u64 {
    start.elapsed().as_nanos().try_into().unwrap()
}

fn write_json(path: &Path, value: &serde_json::Value) {
    let output = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(path)
        .unwrap();
    let mut buffer = BufWriter::new(output);
    serde_json::to_writer(&mut buffer, value).unwrap();
    buffer.flush().unwrap();
}

struct Embedded {
    surface: ClientSurfaceState,
    identity: ClientIdentity,
    namespace: Namespace,
    keys: Vec<StructuredKey>,
    values: Vec<Vec<u8>>,
}

impl Embedded {
    fn new(payload_bytes: usize) -> Self {
        let surface = ClientSurfaceState::new(ClientSurfaceLimits::default()).unwrap();
        let identity = ClientIdentity::new("d1-client", "d1-tenant").unwrap();
        let namespace = Namespace::new("d1-profile").unwrap();
        let keys: Vec<_> = (0..KEYS)
            .map(|index| StructuredKey::new(vec![format!("key-{index:03}")]).unwrap())
            .collect();
        let values: Vec<Vec<_>> = (0..KEYS)
            .map(|index| {
                (0..payload_bytes)
                    .map(|offset| ((31 * index + offset + SEED + index / 256) % 256) as u8)
                    .collect()
            })
            .collect();
        for (index, (key, value)) in keys.iter().zip(&values).enumerate() {
            let id = format!("preload-{index}");
            let response = surface.dispatch_verified_request(
                &identity,
                ClientRequestEnvelope::new(
                    id.clone(),
                    ClientRequest::Put {
                        ns: namespace.clone(),
                        key: key.clone(),
                        value: value.clone(),
                        ttl_ms: None,
                        dimensions: Vec::new(),
                    },
                ),
            );
            assert_eq!(response.request_id, id);
            assert_eq!(response.result, Ok(ClientResponse::Stored));
        }
        Self {
            surface,
            identity,
            namespace,
            keys,
            values,
        }
    }

    fn read(&self, id: usize, clock: Instant, deadline: Option<u64>) -> [u64; 4] {
        let index = (SEED + id * 109) % KEYS;
        let request_id = format!("get-{id}");
        let request = ClientRequestEnvelope::new(
            request_id.clone(),
            ClientRequest::Get {
                ns: self.namespace.clone(),
                key: self.keys[index].clone(),
            },
        );
        if let Some(deadline) = deadline {
            loop {
                let remaining = deadline.saturating_sub(elapsed_ns(clock));
                if remaining == 0 {
                    break;
                }
                if remaining > 200_000 {
                    std::thread::sleep(Duration::from_nanos(remaining - 150_000));
                } else {
                    std::hint::spin_loop();
                }
            }
        }
        let started = elapsed_ns(clock);
        let response = self
            .surface
            .dispatch_verified_request(&self.identity, request);
        let replied = elapsed_ns(clock);
        assert_eq!(response.request_id, request_id);
        match response.result {
            Ok(ClientResponse::Value { value: Some(value) }) => {
                assert_eq!(value, self.values[index], "GET {id}");
            }
            other => panic!("GET {id} did not return a confirmed payload: {other:?}"),
        }
        [
            deadline.unwrap_or(started),
            started,
            replied,
            elapsed_ns(clock),
        ]
    }

    fn phase(
        &self,
        count: usize,
        rate: u64,
        first_id: usize,
        measured: bool,
    ) -> (u64, Vec<[u64; 4]>, Option<AllocationCounters>) {
        // Preallocate primary rows outside the counter. Requests, synchronous
        // dispatch, response checks and destruction all run inside the phase.
        let mut rows = Vec::with_capacity(count);
        let allocation = measured.then(AllocationScope::start);
        let clock = Instant::now();
        for index in 0..count {
            let deadline = (rate != 0).then(|| (index as u64 * SECOND).div_ceil(rate));
            rows.push(self.read(first_id + index, clock, deadline));
        }
        let wall_ns = elapsed_ns(clock);
        (wall_ns, rows, allocation.map(AllocationScope::finish))
    }
}

#[test]
#[ignore = "local §211 D1 measurement; launch only under the paired D1 runner"]
fn measure_static_embedded_get() {
    let arg = |key| std::env::var(format!("OD7_D1_{key}")).unwrap();
    let payload: usize = arg("PAYLOAD").parse().unwrap();
    assert!(matches!(payload, 128 | 4096));
    let samples: usize = arg("SAMPLES").parse().unwrap();
    let warmup: usize = arg("WARMUP").parse().unwrap();
    assert!(samples > 0 && warmup > 0);
    let rate: u64 = arg("RATE").parse().unwrap();
    let backend = Embedded::new(payload);
    let (warmup_ns, _, _) = backend.phase(warmup, rate, 0, false);
    let (wall_ns, rows, allocation) = backend.phase(samples, rate, warmup, true);
    let allocation = allocation
        .and_then(|counters| counters.receipt(samples, wall_ns))
        .expect("D1 allocation counter missing, empty, or overflowed");
    assert_eq!(backend.surface.state_mutations(), KEYS as u64);
    write_json(
        Path::new(&arg("RAW")),
        &json!({
            "schema_version": 2, "pid": std::process::id(), "seed": SEED, "keys": KEYS,
            "payload_bytes": payload, "rate": rate, "warmup": warmup,
            "samples": samples, "warmup_ns": warmup_ns, "wall_ns": wall_ns,
            "rows": rows, "mutations": backend.surface.state_mutations(), "allocation": allocation
        }),
    );
}

#[test]
fn allocator_counts_successful_requests_at_full_gross_size() {
    let source = Layout::from_size_align(11, 8).unwrap();
    let destination = Layout::from_size_align(31, 8).unwrap();
    let zeroed = Layout::from_size_align(19, 8).unwrap();
    let scope = AllocationScope::start();
    // SAFETY: Valid nonzero layouts. The live allocation passes to realloc, and
    // each final pointer is released once with the layout currently in effect.
    unsafe {
        let pointer = ALLOCATOR.alloc(source);
        assert!(!pointer.is_null());
        let enlarged = ALLOCATOR.realloc(pointer, source, destination.size());
        if enlarged.is_null() {
            ALLOCATOR.dealloc(pointer, source);
            panic!("test realloc failed");
        }
        ALLOCATOR.dealloc(enlarged, destination);
        let cleared = ALLOCATOR.alloc_zeroed(zeroed);
        assert!(!cleared.is_null());
        assert_eq!(*cleared, 0);
        ALLOCATOR.dealloc(cleared, zeroed);
    }
    record_success(std::ptr::null_mut(), 99, AllocationKind::Alloc);
    assert_eq!(
        scope.finish(),
        AllocationCounters {
            gross_allocated_bytes: 61,
            allocations: 1,
            zeroed_allocations: 1,
            reallocations: 1,
            overflow: false,
        },
    );
}

#[test]
fn allocator_counts_only_the_phase_and_thread() {
    use std::sync::atomic::{AtomicBool, Ordering};

    let marker = std::ptr::dangling_mut::<u8>();
    record_success(marker, 10, AllocationKind::Alloc);
    let active = AtomicBool::new(false);
    let finished = AtomicBool::new(false);
    let counters = std::thread::scope(|threads| {
        threads.spawn(|| {
            while !active.load(Ordering::Acquire) {
                std::thread::yield_now();
            }
            record_success(std::ptr::dangling_mut::<u8>(), 100, AllocationKind::Alloc);
            finished.store(true, Ordering::Release);
        });
        // Synchronize without allocating on the caller during the scope.
        let scope = AllocationScope::start();
        active.store(true, Ordering::Release);
        while !finished.load(Ordering::Acquire) {
            std::thread::yield_now();
        }
        record_success(marker, 23, AllocationKind::Alloc);
        scope.finish()
    });
    record_success(marker, 50, AllocationKind::Zeroed);
    assert_eq!(counters.gross_allocated_bytes, 23);
    assert_eq!(counters.allocations, 1);
    assert_eq!(counters.zeroed_allocations, 0);
    assert_eq!(
        counters.receipt(2, 100).unwrap()["gross_allocated_bytes_per_operation"],
        11.5
    );
    assert_eq!(
        AllocationScope::start().finish(),
        AllocationCounters::default()
    );
}

#[test]
fn allocator_refuses_missing_and_overflowed_counters() {
    assert!(AllocationCounters::default().receipt(1, 100).is_none());
    let mut bytes = AllocationCounters {
        gross_allocated_bytes: u64::MAX,
        ..Default::default()
    };
    bytes.record(AllocationKind::Alloc, 1);
    assert!(bytes.overflow);
    assert!(bytes.receipt(1, 100).is_none());
    let mut calls = AllocationCounters {
        reallocations: u64::MAX,
        ..Default::default()
    };
    calls.record(AllocationKind::Realloc, 1);
    assert!(calls.overflow);
    assert!(calls.receipt(1, 100).is_none());
}

#[test]
fn allocator_disables_counting_on_unwind() {
    let scope_result = std::panic::catch_unwind(|| {
        let _scope = AllocationScope::start();
        panic!("D1 example failed");
    });
    assert!(scope_result.is_err());
    ALLOCATIONS.with(|current| assert!(current.get().is_none()));
    let scope = AllocationScope::start();
    record_success(std::ptr::dangling_mut::<u8>(), 4, AllocationKind::Alloc);
    assert_eq!(scope.finish().gross_allocated_bytes, 4);
}
