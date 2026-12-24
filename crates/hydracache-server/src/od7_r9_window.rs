//! OD-7 diagnostic probe schedule. Only participant endpoints initiate exchanges.
//! The caller owns the background, topology observations and common clock bridge.
//! A completed series is never a qualification receipt.
use crate::od7_rtt::RttEndpoint;
use futures_util::{stream::FuturesUnordered, StreamExt};
use serde::Serialize;
use std::{
    future::Future,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::Duration,
};
use tokio::time::{sleep_until, timeout_at, Instant};

const EDGES: [(u8, u8); 6] = [(0, 1), (0, 2), (1, 0), (1, 2), (2, 0), (2, 1)];
const STEP_NS: u64 = 2_500_000;
const FIRST_NS: u64 = 2_500_000_000;
const LIMIT_NS: u64 = 100_000_000;
const MEASURE: usize = 6 * 1667;

#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum Stage {
    Preflight,
    Warmup,
    Measurement,
}
impl Stage {
    fn count(self) -> usize {
        match self {
            Self::Preflight => 6,
            Self::Warmup => 12,
            Self::Measurement => MEASURE,
        }
    }
    fn planned(self, id: usize) -> u64 {
        // Negotiation and excluded warmup are barriers, not paced observations.
        if self == Self::Measurement {
            FIRST_NS + id as u64 * STEP_NS
        } else {
            0
        }
    }
}

#[derive(Clone, Debug, Serialize)]
pub struct Probe {
    pub id: usize,
    pub from: u8,
    pub to: u8,
    pub planned_ns: u64,
    pub sent_ns: u64,
    pub received_ns: u64,
    pub request: Vec<u8>,
    pub response: Vec<u8>,
    pub issue: Option<&'static str>,
}

#[derive(Debug, Serialize)]
pub struct Series {
    pub stage: Stage,
    pub run: u64,
    pub loaded: bool,
    pub samples: Vec<Probe>,
    pub stopped: Option<&'static str>,
}

#[derive(Clone, Default)]
pub struct Stop(Arc<AtomicBool>);
impl Stop {
    /// Cooperative stop. Already admitted exchanges retain their original deadlines.
    pub fn close(&self) {
        self.0.store(true, Ordering::Release);
    }
    fn closed(&self) -> bool {
        self.0.load(Ordering::Acquire)
    }
}

/// Publish the local controller's stop marker before draining admitted probes.
#[cfg(any(test, target_os = "linux"))]
pub fn publish_local_stop(path: &std::path::Path) -> std::io::Result<bool> {
    use std::{fs, io};

    match fs::OpenOptions::new()
        .create_new(true)
        .write(true)
        .open(path)
    {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == io::ErrorKind::AlreadyExists => Ok(false),
        Err(error) => Err(error),
    }
}

fn wire(run: u64, loaded: bool, id: usize, reply: bool) -> [u8; 64] {
    let (a, b) = EDGES[id % 6];
    let mut buf = [0; 64];
    buf[..8].copy_from_slice(b"OD7RTTv1");
    buf[8..16].copy_from_slice(&run.to_be_bytes());
    buf[16..24].copy_from_slice(&(id as u64).to_be_bytes());
    buf[24..28].copy_from_slice(&[a, b, loaded as u8, reply as u8]);
    buf
}

fn elapsed_ns(t: Instant) -> u64 {
    t.elapsed().as_nanos().try_into().unwrap_or(u64::MAX)
}

async fn probe<F, Fut>(s: &SeriesMeta, id: usize, send: F) -> Probe
where
    F: FnOnce(u8, u8, [u8; 64]) -> Fut,
    Fut: Future<Output = Result<[u8; 64], &'static str>>,
{
    let (from, to) = EDGES[id % 6];
    let req = wire(s.run, s.loaded, id, false);
    let expected = wire(s.run, s.loaded, id, true);
    let start = Instant::now();
    let deadline = start + Duration::from_nanos(LIMIT_NS);
    let result = timeout_at(deadline, send(from, to, req)).await;
    let (response, mut issue) = match result {
        Ok(Ok(bytes)) => (bytes.to_vec(), (bytes != expected).then_some("wrong_reply")),
        Ok(Err(reason)) => (vec![], Some(reason)),
        Err(_) => (vec![], Some("timeout")),
    };
    let end = Instant::now();
    if end > deadline {
        issue = Some("timeout");
    }
    Probe {
        id,
        from,
        to,
        planned_ns: s.stage.planned(id),
        sent_ns: start.duration_since(s.origin).as_nanos() as u64,
        received_ns: end.duration_since(s.origin).as_nanos() as u64,
        request: req.to_vec(),
        response,
        issue,
    }
}

#[derive(Clone, Copy)]
struct SeriesMeta {
    stage: Stage,
    run: u64,
    loaded: bool,
    origin: Instant,
}

async fn collect<F, Fut>(
    s: SeriesMeta,
    slot: Option<u8>,
    halted: impl Fn() -> bool,
    send: F,
) -> Series
where
    F: Fn(u8, u8, [u8; 64]) -> Fut + Copy,
    Fut: Future<Output = Result<[u8; 64], &'static str>>,
{
    collect_notified(s, slot, halted, send, |_| {}).await
}

async fn collect_notified<F, Fut>(
    s: SeriesMeta,
    slot: Option<u8>,
    halted: impl Fn() -> bool,
    send: F,
    detected: impl FnOnce(&'static str),
) -> Series
where
    F: Fn(u8, u8, [u8; 64]) -> Fut + Copy,
    Fut: Future<Output = Result<[u8; 64], &'static str>>,
{
    let SeriesMeta {
        stage,
        run,
        loaded,
        origin,
    } = s;
    let mut out = Series {
        stage,
        run,
        loaded,
        samples: Vec::with_capacity(stage.count()),
        stopped: None,
    };
    if run == 0 || slot.is_some_and(|x| x >= 3) {
        out.stopped = Some("invalid_scope");
        detected("invalid_scope");
        return out;
    }
    let mut notify = Some(detected);
    let mut pending = FuturesUnordered::new();
    let mut busy = [false; 6];
    let mut last_end = [0_u64; 6];
    let mut ids = (0..stage.count())
        .filter(|id| slot.is_none_or(|v| v == EDGES[id % 6].0))
        .peekable();
    while ids.peek().is_some() || !pending.is_empty() {
        if halted() && out.stopped.is_none() {
            out.stopped = Some("disabled");
        }
        // Notify before polling the next in-flight reply. Already admitted
        // exchanges still keep their own deadlines and terminal outcomes.
        if let Some(reason) = out.stopped {
            if let Some(callback) = notify.take() {
                callback(reason);
            }
        }
        let next = ids.peek().copied().filter(|_| out.stopped.is_none());
        if next.is_none() && pending.is_empty() {
            break;
        }
        let due = origin + Duration::from_nanos(stage.planned(next.unwrap_or(0)));
        tokio::select! {
            biased;
            item=pending.next(), if !pending.is_empty()=>{
                let row:Probe=item.expect("nonempty pending queue");
                busy[row.id%6]=false;
                last_end[row.id%6]=row.received_ns;
                if out.stopped.is_none(){out.stopped=row.issue;}
                out.samples.push(row);
            }
            ()=sleep_until(due), if next.is_some()=>{
                let id=next.expect("guarded by next");
                if halted(){out.stopped=Some("disabled");continue;}
                if busy[id%6] || (stage==Stage::Measurement && last_end[id%6]>stage.planned(id)){out.stopped=Some("direction_busy");continue;}
                if stage==Stage::Measurement && elapsed_ns(origin)>=stage.planned(id)+6*STEP_NS {
                    out.stopped=Some("missed_round");continue;
                }
                busy[id%6]=true;
                ids.next();
                pending.push(probe(&s,id,send));
            }
        }
        // Excluded rounds are sequential. Every edge must finish before the next ID.
        if stage != Stage::Measurement && !pending.is_empty() {
            let row = pending.next().await.expect("admitted");
            busy[row.id % 6] = false;
            out.stopped = row.issue;
            out.samples.push(row);
        }
    }
    if stage == Stage::Measurement && out.stopped.is_none() {
        sleep_until(origin + Duration::from_secs(30)).await;
        if halted() {
            out.stopped = Some("disabled");
        }
    }
    if let (Some(reason), Some(callback)) = (out.stopped, notify) {
        callback(reason);
    }
    out.samples.sort_unstable_by_key(|row| row.id);
    out
}

/// Run one participant's two directions only. The distributed harness must join all
/// three receipts at each barrier. A failed stage cannot be retried under the same run.
pub async fn participant_stage(
    endpoint: &RttEndpoint,
    stage: Stage,
    run: u64,
    loaded: bool,
    common_start: Instant,
    stop: &Stop,
) -> Series {
    participant_stage_notified(endpoint, stage, run, loaded, common_start, stop, |_| {}).await
}

/// Local diagnostic callback runs once at detection, before draining pending RPCs.
pub async fn participant_stage_notified(
    endpoint: &RttEndpoint,
    stage: Stage,
    run: u64,
    loaded: bool,
    common_start: Instant,
    stop: &Stop,
    detected: impl FnOnce(&'static str),
) -> Series {
    collect_notified(
        SeriesMeta {
            stage,
            run,
            loaded,
            origin: common_start,
        },
        Some(endpoint.slot()),
        || stop.closed() || !endpoint.active(),
        |_, to, req| async move { endpoint.exchange(to, req).await.map_err(|_| "rpc_failed") },
        detected,
    )
    .await
}

/// A single-clock diagnostic controller for three local identities. No remote
/// impersonation or external control RPC. Use participant_stage in distinct processes.
pub async fn local_window(
    endpoints: &[RttEndpoint; 3],
    base_run: u64,
    loaded: bool,
    stop: &Stop,
) -> Vec<Series> {
    let mut phases = Vec::new();
    if base_run == 0
        || base_run.checked_add(2).is_none()
        || endpoints.iter().enumerate().any(|(i, e)| {
            usize::from(e.slot()) != i || e.registration() != endpoints[0].registration()
        })
    {
        return vec![Series {
            stage: Stage::Preflight,
            run: base_run,
            loaded,
            samples: vec![],
            stopped: Some("invalid_registration"),
        }];
    }
    for (offset, stage) in [Stage::Preflight, Stage::Warmup, Stage::Measurement]
        .into_iter()
        .enumerate()
    {
        let series = collect(
            SeriesMeta {
                stage,
                run: base_run + offset as u64,
                loaded,
                origin: Instant::now(),
            },
            None,
            || stop.closed() || !endpoints.iter().all(RttEndpoint::active),
            |from, to, req| async move {
                endpoints[usize::from(from)]
                    .exchange(to, req)
                    .await
                    .map_err(|_| "rpc_failed")
            },
        )
        .await;
        let ok = series.stopped.is_none() && series.samples.len() == stage.count();
        phases.push(series);
        if !ok {
            break;
        }
    }
    phases
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{fs, path::PathBuf};
    fn meta() -> SeriesMeta {
        SeriesMeta {
            stage: Stage::Measurement,
            run: 9,
            loaded: false,
            origin: Instant::now(),
        }
    }
    fn answer(mut body: [u8; 64]) -> [u8; 64] {
        body[27] = 1;
        body
    }

    #[tokio::test(start_paused = true)]
    async fn balanced_rounds_preserve_start_and_latency() {
        let s = collect(
            meta(),
            None,
            || false,
            |_, _, r| async move {
                tokio::time::sleep(Duration::from_millis(1)).await;
                Ok(answer(r))
            },
        )
        .await;
        assert_eq!(s.stopped, None);
        assert_eq!(s.samples.len(), MEASURE);
        assert_eq!(s.samples[MEASURE - 1].planned_ns, 27_502_500_000);
        for (i, p) in s.samples.iter().enumerate() {
            assert_eq!(p.id, i);
            assert!(p.sent_ns >= p.planned_ns && p.received_ns > p.sent_ns);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn busy_direction_blocks_new_ids_and_drains_existing_ones() {
        let origin = meta();
        let directory = tempfile::tempdir().unwrap();
        let stop_file = directory.path().join("stop");
        let marker = &stop_file;
        let noticed = std::cell::Cell::new(None);
        let s = collect_notified(
            origin,
            None,
            || false,
            |from, to, r| async move {
                if (from, to) == (0, 1) {
                    tokio::time::sleep(Duration::from_millis(25)).await;
                    assert!(marker.is_file(), "stop must be visible during drain");
                }
                Ok(answer(r))
            },
            |reason| {
                assert!(publish_local_stop(marker).unwrap());
                noticed.set(Some((reason, elapsed_ns(origin.origin))));
            },
        )
        .await;
        let (reason, at) = noticed.get().unwrap();
        assert_eq!(reason, "direction_busy");
        assert!(at >= origin.stage.planned(6) && at < s.samples[0].received_ns);
        assert_eq!(s.stopped, Some("direction_busy"));
        assert_eq!(s.samples.len(), 6);
        assert_eq!(s.samples.last().unwrap().id, 5);
        assert_eq!(s.samples[0].issue, None);
        assert!(!publish_local_stop(marker).unwrap());
    }

    #[test]
    fn local_stop_preserves_marker_creation_errors() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("missing/stop");
        assert_eq!(
            publish_local_stop(&path).unwrap_err().kind(),
            std::io::ErrorKind::NotFound
        );
    }

    #[tokio::test(start_paused = true)]
    async fn invalid_scope_notifies_without_issuing_probes() {
        let mut origin = meta();
        origin.run = 0;
        let noticed = std::cell::Cell::new(None);
        let s = collect_notified(
            origin,
            None,
            || false,
            |_, _, _| async { panic!("invalid scope issued a probe") },
            |reason| noticed.set(Some(reason)),
        )
        .await;
        assert_eq!(noticed.get(), Some("invalid_scope"));
        assert_eq!(s.stopped, Some("invalid_scope"));
        assert!(s.samples.is_empty());
    }

    #[tokio::test(start_paused = true)]
    async fn malformed_response_deadline_and_disablement() {
        let bad = collect(
            meta(),
            None,
            || false,
            |_, _, r| async move {
                let mut out = answer(r);
                out[63] = 1;
                Ok(out)
            },
        )
        .await;
        assert_eq!(bad.stopped, Some("wrong_reply"));
        assert_eq!(bad.samples.len(), 1);
        let mut m = meta();
        m.stage = Stage::Preflight;
        let timed = collect(m, None, || false, |_, _, _| std::future::pending()).await;
        assert_eq!(timed.stopped, Some("timeout"));
        assert_eq!(timed.samples.len(), 1);
        let gate = Stop::default();
        let off = collect(
            meta(),
            None,
            || gate.closed(),
            |_, _, r| {
                gate.close();
                async move {
                    tokio::time::sleep(Duration::from_millis(4)).await;
                    Ok(answer(r))
                }
            },
        )
        .await;
        assert_eq!(off.stopped, Some("disabled"));
        assert_eq!(off.samples.len(), 1);
        assert_eq!(off.samples[0].issue, None);
    }

    #[tokio::test(start_paused = true)]
    async fn participant_ids_and_excluded_rounds() {
        for slot in 0..3 {
            let mut m = meta();
            m.stage = Stage::Warmup;
            let s = collect(
                m,
                Some(slot),
                || false,
                |_, _, r| async move { Ok(answer(r)) },
            )
            .await;
            assert_eq!(s.samples.len(), 4);
            assert!(s.samples.iter().all(|p| p.from == slot && p.id < 12));
        }
    }

    #[tokio::test(start_paused = true)]
    async fn revoked_after_last_reply_invalidates_the_thirty_second_window() {
        let nodes = crate::od7_rtt::tests::Loopback::start().await;
        let gate = Stop::default();
        let revoked = async {
            tokio::time::sleep(Duration::from_secs(28)).await;
            nodes.endpoints[2].disable();
        };
        let phase = collect(
            meta(),
            None,
            || gate.closed() || !nodes.endpoints.iter().all(RttEndpoint::active),
            |_, _, req| async move { Ok(answer(req)) },
        );
        let (s, ()) = tokio::join!(phase, revoked);
        assert_eq!(s.samples.len(), MEASURE);
        assert!(!gate.closed());
        assert_eq!(s.stopped, Some("disabled"));
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 3)]
    #[ignore = "explicit local 60s diagnostic transport check, no real IMap load"]
    async fn local_tls_rounds() {
        let dir = PathBuf::from(
            std::env::var_os("OD7_R9_LOCAL_EXPORT").expect("new local evidence directory"),
        );
        fs::create_dir(&dir).unwrap();
        let nodes = crate::od7_rtt::tests::Loopback::start().await;
        use sha2::{Digest, Sha256};
        fn hex(bytes: &[u8]) -> String {
            use std::fmt::Write;
            let mut s = String::new();
            for byte in bytes {
                write!(s, "{byte:02x}").unwrap();
            }
            s
        }
        let reg = nodes.endpoints[0].registration();
        let actual_build = crate::od7_rtt::runtime_build_sha256().unwrap();
        let binding = serde_json::json!({
            "registration_id":hex(&Sha256::digest(serde_json::to_vec(reg).unwrap())),
            "build_sha256":hex(&actual_build),
            "build_matches_registration":actual_build==reg.build_sha256,
            "member_generations":reg.members.each_ref().map(|m|m.generation),
            "roster_sha256":hex(&Sha256::digest(serde_json::to_vec(&reg.members).unwrap())),
            "network_us":0,"kind":"local_tls","live_background":false,"same_process_clock":true
        });
        let binding_bytes = serde_json::to_vec(&binding).unwrap();
        let pinned = hex(&Sha256::digest(&binding_bytes));
        fs::write(dir.join("binding.json"), binding_bytes).unwrap();
        #[derive(Serialize)]
        struct BoundPhase<'a> {
            binding_sha256: &'a str,
            #[serde(flatten)]
            phase: &'a Series,
        }
        let export = |name: &str, phases: &[Series]| {
            let rows: Vec<_> = phases
                .iter()
                .map(|phase| BoundPhase {
                    binding_sha256: &pinned,
                    phase,
                })
                .collect();
            fs::write(
                dir.join(format!("{name}.json")),
                serde_json::to_vec(&rows).unwrap(),
            )
            .unwrap();
        };
        let stop = Stop::default();
        for (base, loaded, label) in [(31, false, "idle"), (41, true, "under_load")] {
            let result = local_window(&nodes.endpoints, base, loaded, &stop).await;
            export(label, &result);
            let last = result.last().unwrap();
            println!(
                "phase {label}, last {:?}, completed {}, stop {:?}",
                last.stage,
                last.samples.len(),
                last.stopped
            );
            assert_eq!(last.stopped, None);
            assert_eq!(last.samples.len(), MEASURE);
            assert_eq!(result.len(), 3);
        }
        nodes.endpoints[2].disable();
        let partial = local_window(&nodes.endpoints, 51, false, &stop).await;
        export("disabled", &partial);
        assert_eq!(partial.len(), 1);
        assert_eq!(partial[0].stopped, Some("disabled"));
        assert!(partial[0].samples.is_empty());
    }
}
