//! Identical embedded GET workload compiled against B74 and current static dispatch.
#![cfg(target_os = "linux")]

use hydracache_client_protocol::{
    ClientRequest, ClientRequestEnvelope, ClientResponse, Namespace, StructuredKey,
};
use hydracache_client_transport_axum::{ClientIdentity, ClientSurfaceLimits, ClientSurfaceState};
use serde_json::json;
use std::fs::OpenOptions;
use std::io::{BufWriter, Write};
use std::path::Path;
use std::time::{Duration, Instant};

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

    fn phase(&self, count: usize, rate: u64, first_id: usize) -> (u64, Vec<[u64; 4]>) {
        let mut rows = Vec::with_capacity(count);
        let clock = Instant::now();
        for index in 0..count {
            let deadline = (rate != 0).then(|| (index as u64 * SECOND).div_ceil(rate));
            rows.push(self.read(first_id + index, clock, deadline));
        }
        (elapsed_ns(clock), rows)
    }
}

#[test]
#[ignore = "local D1 measurement; use d1_run.py to run paired processes"]
fn measure_static_embedded_get() {
    let arg = |key| std::env::var(format!("OD7_D1_{key}")).unwrap();
    let payload: usize = arg("PAYLOAD").parse().unwrap();
    assert!(matches!(payload, 128 | 4096));
    let samples: usize = arg("SAMPLES").parse().unwrap();
    let warmup: usize = arg("WARMUP").parse().unwrap();
    assert!(samples > 0 && warmup > 0);
    let rate: u64 = arg("RATE").parse().unwrap();
    let backend = Embedded::new(payload);
    let (warmup_ns, _) = backend.phase(warmup, rate, 0);
    let (wall_ns, rows) = backend.phase(samples, rate, warmup);
    assert_eq!(backend.surface.state_mutations(), KEYS as u64);
    write_json(
        Path::new(&arg("RAW")),
        &json!({
            "pid": std::process::id(), "seed": SEED, "keys": KEYS,
            "payload_bytes": payload, "rate": rate, "warmup": warmup,
            "samples": samples, "warmup_ns": warmup_ns, "wall_ns": wall_ns,
            "rows": rows, "mutations": backend.surface.state_mutations()
        }),
    );
}
