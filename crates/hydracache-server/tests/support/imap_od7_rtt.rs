//! Test-only validation for the proposed 64-byte request and reply.
//! The transport adapter is deliberately separate from this contract check.

use serde::Serialize;

const BODY_BYTES: usize = 64;
const DIRECTIONS: [(u8, u8); 6] = [(0, 1), (0, 2), (1, 0), (1, 2), (2, 0), (2, 1)];
const MIN_SAMPLES: usize = 10_000;

#[derive(Clone, Copy, PartialEq, Eq, Serialize)]
struct Context {
    run: u64,
    loaded: bool,
    ordinal: usize,
    from: u8,
    to: u8,
}

impl Context {
    fn for_slot(run: u64, loaded: bool, ordinal: usize) -> Self {
        let (from, to) = DIRECTIONS[ordinal % DIRECTIONS.len()];
        Self {
            run,
            loaded,
            ordinal,
            from,
            to,
        }
    }

    fn body(self, response: bool) -> [u8; BODY_BYTES] {
        let mut bytes = [0; BODY_BYTES];
        bytes[..8].copy_from_slice(b"OD7RTTv1");
        bytes[8..16].copy_from_slice(&self.run.to_be_bytes());
        bytes[16..24].copy_from_slice(&(self.ordinal as u64).to_be_bytes());
        bytes[24..28].copy_from_slice(&[self.from, self.to, self.loaded.into(), response.into()]);
        // Keep the entire fixture body deterministic and checked. This is
        // test data. Transport authentication belongs to the adapter.
        bytes
    }

    fn check(self, from: u8, to: u8, request: &[u8], reply: &[u8]) -> Result<(), &'static str> {
        if from == to || (from, to) != (self.from, self.to) {
            return Err("wrong_direction");
        }
        if request.len() != BODY_BYTES || reply.len() != BODY_BYTES {
            return Err("wrong_body_length");
        }
        if request != self.body(false) || reply != self.body(true) {
            return Err("wrong_body_context");
        }
        Ok(())
    }
}

#[derive(Serialize)]
struct Sample {
    context: Context,
    request_bytes: usize,
    response_bytes: usize,
    elapsed_ns: u64,
}

fn summarize(run: u64, loaded: bool, samples: &[Sample]) -> Result<[usize; 6], &'static str> {
    if samples.len() < MIN_SAMPLES || !samples.len().is_multiple_of(DIRECTIONS.len()) {
        return Err("incomplete_direction_rounds");
    }
    let mut directions = [0; 6];
    for (ordinal, sample) in samples.iter().enumerate() {
        if sample.context != Context::for_slot(run, loaded, ordinal)
            || sample.request_bytes != BODY_BYTES
            || sample.response_bytes != BODY_BYTES
        {
            return Err("missing_or_invalid_probe");
        }
        directions[ordinal % DIRECTIONS.len()] += 1;
    }
    Ok(directions)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn h33_rejects_capabilities_short_long_corrupt_and_replayed_responses() {
        let probe = Context::for_slot(7, false, 5);
        let (from, to) = (probe.from, probe.to);
        let request = probe.body(false);
        let reply = probe.body(true);
        assert_eq!(probe.check(from, to, &request, &reply), Ok(()));
        for (request, reply) in [
            (&[][..], &[0; 34][..]),
            (&request[..63], &reply[..]),
            (&request[..], &reply[..63]),
            (&request[..], &[0; 65][..]),
            // A truncated read of the measured TLS reply.
            (&request[..], &reply[..20]),
        ] {
            assert_eq!(
                probe.check(from, to, request, reply),
                Err("wrong_body_length")
            );
        }
        let mut wrong = reply;
        wrong[63] ^= 1;
        assert_eq!(
            probe.check(from, to, &request, &wrong),
            Err("wrong_body_context")
        );
        assert_eq!(
            probe.check(from, from, &request, &reply),
            Err("wrong_direction")
        );
        assert_eq!(
            probe.check(to, from, &request, &reply),
            Err("wrong_direction")
        );
        let repeated = Context::for_slot(7, false, 11).body(true);
        assert_eq!(
            probe.check(from, to, &request, &repeated),
            Err("wrong_body_context")
        );
        let other_phase = Context::for_slot(7, true, 5).body(true);
        assert_eq!(
            probe.check(from, to, &request, &other_phase),
            Err("wrong_body_context")
        );
    }

    #[tokio::test(start_paused = true)]
    async fn h33_scenario_records_all_six_directions_in_both_states() {
        use std::time::Duration;
        use tokio::time::Instant;
        let run = 75_007;
        let rounds = MIN_SAMPLES.div_ceil(DIRECTIONS.len());
        let mut report = vec![];
        for loaded in [false, true] {
            let mut rows = vec![];
            for ordinal in 0..rounds * DIRECTIONS.len() {
                let context = Context::for_slot(run, loaded, ordinal);
                let request = context.body(false);
                let start = Instant::now();
                tokio::time::advance(Duration::from_micros(if loaded { 300 } else { 200 })).await;
                let reply = context.body(true);
                let elapsed_ns = super::super::measurement::ns(start.elapsed());
                context
                    .check(context.from, context.to, &request, &reply)
                    .unwrap();
                rows.push(Sample {
                    context,
                    request_bytes: request.len(),
                    response_bytes: reply.len(),
                    elapsed_ns,
                });
            }
            assert_eq!(summarize(run, loaded, &rows), Ok([1667; 6]));
            assert!(summarize(run, loaded, &rows[..9996]).is_err());
            rows.swap(0, 1);
            assert!(summarize(run, loaded, &rows).is_err());
            rows.swap(0, 1);
            rows[5].context = rows[4].context;
            assert!(summarize(run, loaded, &rows).is_err());
            rows[5].context = Context::for_slot(run, loaded, 5);
            report.push(rows);
        }
        if let Some(dir) = std::env::var_os("HYDRACACHE_OD7_H33_EXPORT_DIR") {
            super::super::save_sidecar(
                std::path::PathBuf::from(dir).join("scenario-rtt.json"),
                &serde_json::json!({
                    "transport": "scripted", "member_rtt_qualified": false, "samples": report,
                }),
            );
        }
    }
}
