//! Diagnostic owner GET generator for the first I5 read matrix.

use std::future::Future;
use std::net::SocketAddr;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use serde::Serialize;
use serde_json::json;
use tokio::time::Instant;

use super::ax42_timer::{AbsolutePacer, Clock, TimerReport};
use super::measurement::{
    ns, paced_offset, run_pair_with_receipts, AdmissionReceipts, Attempt, Completion,
    DispatchTrace, Mode, PairObservation, Phase, WakeKind,
};
use super::saturation_evidence::{self, Decision};
use super::schedule::{self, CellPlan, Operation, Placement};
use super::{planned, save_sidecar, Od7Cluster, Od7Env, Saturation};
use super::{MAX_IN_FLIGHT, PAYLOADS, SATURATION_LEVELS};

const START_LEAD: Duration = Duration::from_millis(20);

#[path = "imap_od7_rv7_receipts.rs"]
pub(crate) mod rv7_receipts;
use rv7_receipts::{PhaseReceipts, Receipts};

#[derive(Clone, Copy, PartialEq, Serialize)]
struct Profile<'a> {
    run_id: &'a str,
    seed: u64,
    payload_bytes: usize,
    placement: &'a Placement,
}

#[derive(Clone, Copy)]
enum Load {
    Inflight1,
    Util50,
    Util80,
}

impl Load {
    const ALL: [Self; 3] = [Self::Inflight1, Self::Util50, Self::Util80];

    fn label(self) -> &'static str {
        match self {
            Self::Inflight1 => "inflight_1",
            Self::Util50 => "util_50",
            Self::Util80 => "util_80",
        }
    }

    fn parameters(
        self,
        profile: Profile<'_>,
        accepted: &FreshSaturation<'_>,
    ) -> Result<(Mode, usize), String> {
        if profile != accepted.profile {
            return Err("saturation belongs to a different I5 run, seed, size or placement".into());
        }
        let fraction = match self {
            Self::Inflight1 => return Ok((Mode::Closed, 1)),
            Self::Util50 => 0.5,
            Self::Util80 => 0.8,
        };
        Ok((
            Mode::Paced {
                rate: accepted.value.ops_per_sec * fraction,
            },
            MAX_IN_FLIGHT,
        ))
    }
}

struct FreshSaturation<'a> {
    profile: Profile<'a>,
    value: Saturation,
}

#[cfg(feature = "od7-p3")]
const V3_FIXED_CELLS: [(Load, Mode, usize, &str); 3] = [
    (
        Load::Inflight1,
        Mode::Closed,
        1,
        "a5f46af7f5c2d1e0e4ed71441d870dc836d624e1b0a482fce0f220b7b9758de6",
    ),
    (
        Load::Util50,
        // Preserve the V3 f64 calculation. Dividing the rational rate directly
        // moves IDs 2500 and 7500 by one nanosecond with paced_offset.
        Mode::Paced {
            rate: 1987.4002425789731,
        },
        MAX_IN_FLIGHT,
        "9568831147c927fc58e555f94bb32b3137842059d9428ed76ccfc3ffc5bcdf8a",
    ),
    (
        Load::Util80,
        Mode::Paced {
            rate: 3179.840388126357,
        },
        MAX_IN_FLIGHT,
        "7a1ca05597f217eaae6d9f42e861c88dc831ac15a5e1715074863623a6b91bc3",
    ),
];

#[cfg(feature = "od7-p3")]
fn v3_fixed_plans<'a>(
    profile: Profile<'a>,
    samples: usize,
) -> Result<Vec<(CellPlan<'a>, Mode, usize)>, String> {
    V3_FIXED_CELLS
        .into_iter()
        .map(|(load, mode, limit, expected)| {
            let (samples, expected) = match (samples, load.label()) {
                (10_000, _) | (50_000, "inflight_1") => (10_000, expected),
                (50_000, "util_50") => (
                    50_000,
                    "74454e8338660583def808e7cfba311130c004dd4a65f165a09b0afcb5ed5f19",
                ),
                (50_000, "util_80") => (
                    50_000,
                    "a212e92ab3abc7ba1d8a3843bd983d2aacb1953ff48b26aa91f4abfef3d5afb7",
                ),
                _ => return Err("unregistered fixed count".into()),
            };
            let plan = CellPlan::build(
                profile.placement,
                ("read", "owner", profile.payload_bytes),
                load.label(),
                profile.seed,
                samples,
            )?;
            if plan.digest() != expected {
                return Err(format!("V3 fixed plan differs for {}", plan.phase));
            }
            Ok((plan, mode, limit))
        })
        .collect()
}

#[derive(Serialize)]
struct PhaseEvidence {
    clock: Clock,
    timer: Option<TimerReport>,
    stop_reason: Option<&'static str>,
    ledger: Phase,
    dispatch: DispatchTrace,
}

#[derive(Serialize)]
struct PhaseArtifact<'a> {
    schema_version: u32,
    profile: Profile<'a>,
    plan_sha256: &'a str,
    mode: &'static str,
    offered_ops_per_sec: Option<f64>,
    in_flight_limit: usize,
    measurement: &'a PhaseEvidence,
}

fn save_phase(
    output: &Path,
    profile: Profile<'_>,
    plan_sha256: &str,
    mode: Mode,
    limit: usize,
    evidence: &PhaseEvidence,
) {
    let (mode, offered_ops_per_sec) = match mode {
        Mode::Closed => ("closed", None),
        Mode::Paced { rate } => ("linux_absolute", Some(rate)),
    };
    save_sidecar(
        output.join("phase.json"),
        &PhaseArtifact {
            schema_version: 1,
            profile,
            plan_sha256,
            mode,
            offered_ops_per_sec,
            in_flight_limit: limit,
            measurement: evidence,
        },
    );
}

#[derive(Debug, Serialize)]
struct Summary {
    r8_linux_absolute: bool,
    sample_count: usize,
    p99_ns: u64,
    completed_in_release_window: usize,
    completed_in_drain: usize,
    completion_ops_per_sec: f64,
    peak_active: usize,
    max_release_lag_ns: u64,
}

impl PhaseEvidence {
    fn check(&self, mode: Mode, limit: usize) -> Result<Summary, String> {
        let phase = &self.ledger;
        if let Some(reason) = self.stop_reason {
            return Err(reason.into());
        }
        let Some(mut latencies) = phase.samples() else {
            return Err(phase.error());
        };
        if phase.elapsed_ns == 0
            || self.dispatch.releases.len() != phase.planned
            || self.dispatch.reaps.len() != phase.planned
            || self.dispatch.window_end_ns > phase.elapsed_ns
            || phase.peak_active > limit
            || phase.planned == 0
        {
            return Err("incomplete I5 dispatch ledger".into());
        }
        let mut completed = vec![false; phase.planned];
        for reap in &self.dispatch.reaps {
            let id = reap.id as usize;
            if id >= phase.planned
                || std::mem::replace(&mut completed[id], true)
                || !phase.attempts[id].done_ns.is_some_and(|done| {
                    done <= reap.reaped_ns && reap.reaped_ns <= phase.elapsed_ns
                })
            {
                return Err("invalid or duplicate I5 completion ID".into());
            }
        }

        let mut completed_in_release_window = 0;
        let mut max_release_lag_ns = 0;
        let mut saw_absolute_wake = false;
        let mut previous_done = None;
        for (id, (release, row)) in self
            .dispatch
            .releases
            .iter()
            .zip(&phase.attempts)
            .enumerate()
        {
            let valid_times = row
                .permit_ns
                .zip(row.primary.start_ns)
                .is_some_and(|(permit, sdk)| row.released_ns <= permit && permit <= sdk)
                && row.done_ns.is_some_and(|done| done <= phase.elapsed_ns);
            if row.id != id as u64
                || release.id != row.id
                || row.scheduled_ns > row.released_ns
                || row.released_ns > self.dispatch.window_end_ns
                || !valid_times
            {
                return Err("invalid I5 release ID or timestamps".into());
            }
            match mode {
                Mode::Closed => {
                    if self.timer.is_some()
                        || release.ticket.is_some()
                        || release.wake_kind != WakeKind::Closed
                        || release.wake_ns.is_some()
                        || (limit == 1
                            && previous_done.is_some_and(|done| done != row.scheduled_ns))
                    {
                        return Err("invalid closed-loop I5 dispatch".into());
                    }
                }
                Mode::Paced { rate } => {
                    let Some(ticket) = &release.ticket else {
                        return Err("I5 paced release lacks a Linux absolute timer ticket".into());
                    };
                    let deadline = self.clock.start_mono_ns + ns(paced_offset(rate, row.id));
                    let bridge_span = self.clock.bridge_after_ns - self.clock.bridge_before_ns;
                    let producer_release = ticket
                        .producer_release_mono_ns
                        .saturating_sub(self.clock.start_mono_ns);
                    let wake_matches = match ticket.wake_mono_ns {
                        Some(wake) => {
                            saw_absolute_wake = true;
                            release.wake_kind == WakeKind::Slept
                                && ticket.decision_mono_ns < deadline
                                && (deadline..=ticket.producer_release_mono_ns).contains(&wake)
                                && release.wake_ns == Some(wake - self.clock.start_mono_ns)
                        }
                        None => {
                            release.wake_kind == WakeKind::AlreadyDue
                                && ticket.decision_mono_ns >= deadline
                                && release.wake_ns.is_none()
                        }
                    };
                    if ticket.id != row.id
                        || ticket.deadline_mono_ns != deadline
                        || row.scheduled_ns != deadline - self.clock.start_mono_ns
                        || ticket.producer_release_mono_ns < ticket.decision_mono_ns.max(deadline)
                        || release.decision_ns
                            != ticket
                                .decision_mono_ns
                                .saturating_sub(self.clock.start_mono_ns)
                        || release.producer_release_ns != Some(producer_release)
                        || !release.ticket_receive_ns.is_some_and(|ns| {
                            ns <= row.released_ns
                                && producer_release <= ns.saturating_add(bridge_span)
                        })
                        || !wake_matches
                    {
                        return Err("invalid I5 Linux absolute timer ticket".into());
                    }
                }
            }
            let done = row.done_ns.unwrap();
            previous_done = Some(done);
            completed_in_release_window += usize::from(done < self.dispatch.window_end_ns);
            max_release_lag_ns = max_release_lag_ns.max(row.released_ns - row.scheduled_ns);
        }

        let r8_linux_absolute = matches!(mode, Mode::Paced { .. });
        if r8_linux_absolute
            && (!saw_absolute_wake
                || self
                    .timer
                    .as_ref()
                    .is_none_or(|timer| timer.producer_terminal != "completed"))
        {
            return Err(
                "I5 paced phase lacks a completed Linux absolute timer with wake evidence".into(),
            );
        }
        latencies.sort_unstable();
        Ok(Summary {
            r8_linux_absolute,
            sample_count: phase.planned,
            p99_ns: latencies[(99 * phase.planned).div_ceil(100) - 1],
            completed_in_release_window,
            completed_in_drain: phase.planned - completed_in_release_window,
            completion_ops_per_sec: phase.planned as f64 / (phase.elapsed_ns as f64 / 1e9),
            peak_active: phase.peak_active,
            max_release_lag_ns,
        })
    }

    fn verify_routes(&self, plan: &CellPlan<'_>) -> Result<(), String> {
        if self.ledger.attempts.iter().any(|row| {
            let Some(slot) = plan.slots.get(row.id as usize) else {
                return true;
            };
            row.failure().is_none()
                && (slot.operation != Operation::Get
                    || slot.owner != slot.endpoint
                    || row.owner_slot != Some(slot.owner)
                    || row.endpoint_slot != Some(slot.endpoint))
        }) {
            return Err("I5 completion differs from the planned R11 owner route".into());
        }
        Ok(())
    }
}

#[cfg(test)]
async fn run_phase<F, Fut>(
    count: usize,
    mode: Mode,
    limit: usize,
    timer_cpu: Option<usize>,
    stop: &AtomicBool,
    operation: F,
) -> Result<PhaseEvidence, String>
where
    F: Fn(Attempt, Instant) -> Fut,
    Fut: Future<Output = Attempt> + Send + 'static,
{
    run_phase_aligned(count, mode, limit, timer_cpu, stop, operation, None).await
}

async fn run_phase_aligned<F, Fut>(
    count: usize,
    mode: Mode,
    limit: usize,
    timer_cpu: Option<usize>,
    stop: &AtomicBool,
    operation: F,
    aligned_clock: Option<Clock>,
) -> Result<PhaseEvidence, String>
where
    F: Fn(Attempt, Instant) -> Fut,
    Fut: Future<Output = Attempt> + Send + 'static,
{
    run_phase_recorded(
        count,
        mode,
        limit,
        timer_cpu,
        stop,
        operation,
        aligned_clock,
        None,
    )
    .await
}

#[allow(clippy::too_many_arguments)]
async fn run_phase_recorded<F, Fut>(
    count: usize,
    mode: Mode,
    limit: usize,
    timer_cpu: Option<usize>,
    stop: &AtomicBool,
    operation: F,
    aligned_clock: Option<Clock>,
    receipts: Option<&PhaseReceipts<'_>>,
) -> Result<PhaseEvidence, String>
where
    F: Fn(Attempt, Instant) -> Fut,
    Fut: Future<Output = Attempt> + Send + 'static,
{
    if stop.load(Ordering::Relaxed) {
        return Err("external_disk_stop".into());
    }
    let mut dispatch = DispatchTrace::with_capacity(count);
    let (clock, mut timer) = match mode {
        Mode::Closed => (Clock::capture(Duration::ZERO), None),
        Mode::Paced { rate } => {
            if !rate.is_finite() || rate <= 0.0 {
                return Err("invalid I5 paced rate".into());
            }
            let clock = aligned_clock.unwrap_or_else(|| Clock::capture(START_LEAD));
            let timer = AbsolutePacer::start_on(clock, count, rate, timer_cpu)
                .map_err(|error| format!("start I5 absolute pacer: {error}"))?;
            (clock, Some(timer))
        }
    };
    let mut stop_reason = None;
    let ledger = run_pair_with_receipts(
        count,
        mode,
        limit,
        Completion::Rpc,
        PairObservation {
            clock,
            timer: timer.as_mut(),
            stop,
            at_window_end: &mut || {},
            stop_reason: &mut stop_reason,
        },
        &mut dispatch,
        operation,
        None,
        receipts.map(|r| r as &dyn AdmissionReceipts),
    )
    .await;
    let timer = timer.map(AbsolutePacer::finish);
    if let Some(reason) = receipts.and_then(AdmissionReceipts::stop_before_admission) {
        stop_reason.get_or_insert(reason);
    }
    if stop.load(Ordering::Relaxed) {
        stop_reason.get_or_insert("external_disk_stop");
    }
    Ok(PhaseEvidence {
        clock,
        timer,
        stop_reason,
        ledger,
        dispatch,
    })
}

// A PUT that was accepted before the disk signal must settle. Do not start
// another partition, even if the remaining keys are already in memory.
async fn preload_owner<F, Fut>(
    targets: std::collections::BTreeMap<usize, usize>,
    output: &Path,
    digest: &str,
    stop: &AtomicBool,
    receipts: Option<&PhaseReceipts<'_>>,
    mut put: F,
) -> Result<usize, String>
where
    F: FnMut(usize, usize) -> Fut,
    Fut: Future<Output = Result<(), String>>,
{
    let planned = targets.len();
    let mut confirmed = Vec::with_capacity(planned);
    let mut failed = None;
    let mut attempted = 0;
    if let Some(receipts) = receipts {
        receipts.preload_start()?;
    }
    for (partition, endpoint) in targets {
        if stop.load(Ordering::Acquire) {
            break;
        }
        if let Some(reason) = receipts.and_then(AdmissionReceipts::stop_before_admission) {
            failed = Some(reason.into());
            break;
        }
        attempted += 1;
        match put(partition, endpoint).await {
            Ok(()) => confirmed.push(partition),
            Err(error) => {
                failed = Some(format!("I5 preload partition {partition}: {error}"));
                break;
            }
        }
    }
    if let Some(receipts) = receipts {
        if let Err(error) = receipts.preload_end(confirmed.len()) {
            failed.get_or_insert(error);
        }
    }
    if failed.is_none() && (confirmed.len() < planned || stop.load(Ordering::Acquire)) {
        failed = Some("external_disk_stop".into());
    }
    save_sidecar(
        output.join("preload.json"),
        &json!({
            "plan_sha256":digest, "planned":planned, "attempted":attempted,
            "confirmed":confirmed, "failure":failed, "release_eligible":false
        }),
    );
    match failed {
        Some(message) => Err(message),
        None => Ok(confirmed.len()),
    }
}

struct OwnerGet<'a> {
    env: &'a Od7Env,
    clients: &'a [hydracache_client_hc2::Hc2Client],
    admin_addresses: &'a [SocketAddr],
    names: &'a [String],
    receipts: Option<&'a Receipts>,
    http: reqwest::Client,
    output: &'a Path,
    stop: &'a AtomicBool,
    timer_cpu: usize,
}

impl OwnerGet<'_> {
    async fn observe(&self) -> Result<Placement, String> {
        schedule::observe(&self.http, self.admin_addresses, self.names).await
    }

    async fn execute(
        &self,
        profile: Profile<'_>,
        phase: &str,
        count: usize,
        mode: Mode,
        limit: usize,
    ) -> Result<PhaseEvidence, String> {
        let plan = CellPlan::build(
            profile.placement,
            ("read", "owner", profile.payload_bytes),
            phase,
            profile.seed,
            count,
        )?;
        self.execute_plan(profile, &plan, mode, limit).await
    }

    async fn execute_plan(
        &self,
        profile: Profile<'_>,
        plan: &CellPlan<'_>,
        mode: Mode,
        limit: usize,
    ) -> Result<PhaseEvidence, String> {
        let phase = plan.phase;
        let output = self
            .output
            .join(format!("{}-{phase}", profile.payload_bytes));
        std::fs::create_dir(&output).map_err(|error| error.to_string())?;
        let plan_sha256 = plan.digest();
        save_sidecar(output.join("plan.json"), plan);
        if self.stop.load(Ordering::Relaxed) {
            return Err("external_disk_stop".into());
        }
        let initial = self.observe().await?;
        if initial != *profile.placement {
            save_sidecar(output.join("placement-before-preload.json"), &initial);
            return Err("I5 placement or authority changed before preload".into());
        }
        let targets = plan
            .slots
            .iter()
            .map(|s| (s.partitions[0], s.endpoint))
            .collect();
        let value = planned::payload(plan.seed, plan.payload_bytes, 0);
        let stop_file = self.env.run_dir.join("stop");
        let receipts = self.receipts.map(|sink| PhaseReceipts {
            sink,
            phase,
            clients: self.clients,
            stop_file: &stop_file,
        });
        let preload = preload_owner(
            targets,
            &output,
            &plan_sha256,
            self.stop,
            receipts.as_ref(),
            |partition, endpoint| {
                let key = plan.keys[partition][0].clone();
                let value = value.clone();
                async move {
                    let reply = self.clients[endpoint]
                        .put(key.into(), value, None, None)
                        .await;
                    super::require_mutation(reply).map_err(|issue| format!("{issue:?}"))
                }
            },
        )
        .await?;
        let before = self.observe().await?;
        save_sidecar(
            output.join("admission.json"),
            &json!({
                "profile": profile, "plan_sha256": plan_sha256,
                "preload_operations": preload, "placement": before,
            }),
        );
        if before != *profile.placement {
            return Err("I5 placement or authority changed before issue".into());
        }
        let run = planned::Run::new(plan, self.clients);
        let evidence = run_phase_recorded(
            plan.slots.len(),
            mode,
            limit,
            Some(self.timer_cpu),
            self.stop,
            |row, start| {
                let run = run.clone();
                async move { run.operation(row, start).await }
            },
            None,
            receipts.as_ref(),
        )
        .await?;
        save_phase(&output, profile, &plan_sha256, mode, limit, &evidence);
        let after = self.observe().await?;
        save_sidecar(output.join("placement-after.json"), &after);
        if after != before {
            return Err("I5 placement or authority changed during issue".into());
        }
        evidence.verify_routes(plan)?;
        Ok(evidence)
    }

    async fn ladder<'a>(&self, profile: Profile<'a>) -> Result<FreshSaturation<'a>, String> {
        let start = Instant::now();
        let mut best = None;
        for workers in SATURATION_LEVELS {
            let label = format!("saturation-{workers}");
            let count = self.env.samples.max(workers * 8);
            let started_ns = ns(start.elapsed());
            let phase = self
                .execute(profile, &label, count, Mode::Closed, workers)
                .await?;
            if let Some(reason) = phase.stop_reason {
                return Err(reason.into());
            }
            let level = saturation_evidence::level(
                workers,
                started_ns,
                ns(start.elapsed()),
                &phase.ledger,
                &mut best,
            );
            save_sidecar(
                self.output
                    .join(format!("{}-{label}/level.json", profile.payload_bytes)),
                &level,
            );
            match level.decision {
                Decision::Continue | Decision::BelowGain | Decision::LastLevel => {
                    phase.check(Mode::Closed, workers)?;
                    if level.decision != Decision::Continue {
                        break;
                    }
                }
                // Reusing a prior rung after a refusal requires independent
                // state integrity evidence. Stop here and keep the raw rung.
                Decision::ReadRefused | Decision::Invalid => return Err(phase.ledger.error()),
            }
        }
        let value = best.ok_or_else(|| "I5 saturation ladder did not accept a level".to_owned())?;
        save_sidecar(
            self.output
                .join(format!("{}-saturation.json", profile.payload_bytes)),
            &json!({
                "profile": profile, "ops_per_sec": value.ops_per_sec, "workers": value.concurrency,
            }),
        );
        Ok(FreshSaturation { profile, value })
    }

    async fn measure(&self, run_id: &str) -> Result<(), String> {
        self.measure_sizes(run_id, &PAYLOADS).await
    }

    async fn measure_sizes(&self, run_id: &str, sizes: &[usize]) -> Result<(), String> {
        let placement = self.observe().await?;
        self.measure_at_placement(run_id, sizes, &placement).await
    }

    async fn measure_at_placement(
        &self,
        run_id: &str,
        sizes: &[usize],
        placement: &Placement,
    ) -> Result<(), String> {
        for &payload_bytes in sizes {
            let profile = Profile {
                run_id,
                seed: self.env.seed,
                payload_bytes,
                placement,
            };
            let accepted = self
                .ladder(profile)
                .await
                .map_err(|error| format!("{payload_bytes} B ladder: {error}"))?;
            for load in Load::ALL {
                let (mode, limit) = load.parameters(profile, &accepted)?;
                let label = load.label();
                let phase = self
                    .execute(profile, label, self.env.samples, mode, limit)
                    .await
                    .map_err(|error| format!("{payload_bytes} B {label}: {error}"))?;
                let summary = phase
                    .check(mode, limit)
                    .map_err(|error| format!("{payload_bytes} B {label}: {error}"))?;
                save_sidecar(
                    self.output
                        .join(format!("{payload_bytes}-{label}/summary.json")),
                    &summary,
                );
            }
        }
        Ok(())
    }

    #[cfg(feature = "od7-p3")]
    async fn measure_v3_fixed(
        &self,
        run_id: &str,
        placement: &Placement,
        paced_samples: usize,
    ) -> Result<(), String> {
        let profile = Profile {
            run_id,
            seed: self.env.seed,
            payload_bytes: 128,
            placement,
        };
        let plans = v3_fixed_plans(profile, paced_samples)?;
        for (plan, mode, limit) in plans {
            let label = plan.phase;
            let phase = self
                .execute_plan(profile, &plan, mode, limit)
                .await
                .map_err(|error| format!("128 B {label}: {error}"))?;
            let summary = phase
                .check(mode, limit)
                .map_err(|error| format!("128 B {label}: {error}"))?;
            save_sidecar(
                self.output.join(format!("128-{label}/summary.json")),
                &summary,
            );
        }
        Ok(())
    }
}

/// Call only after the parent fixture has admitted the registered diagnosis.
/// The caller owns authorization, S2, disk monitoring and paired D1/R9/journal evidence.
#[allow(dead_code)] // The standalone Linux checks exercise the generator before fixture admission.
pub(crate) async fn measure_registered_owner_get(
    env: &Od7Env,
    cluster: &Od7Cluster<'_>,
    members: &crate::MemberCluster,
    run_id: &str,
    timer_cpu: usize,
    stop: &AtomicBool,
) -> Result<(), String> {
    if run_id.len() != 64
        || !run_id
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        || env.emulated_rtt_us != Some(200)
        || env.seed != 75_007
        || !(1..=schedule::SLOT_LIMIT).contains(&env.samples)
        || cluster.clients.len() != 3
    {
        return Err(
            "I5 requires a registered 200 us, seed 75007, three-member owner GET diagnosis".into(),
        );
    }
    let output = env.run_dir.join("i5-native");
    std::fs::create_dir(&output).map_err(|error| error.to_string())?;
    let fixture = OwnerGet {
        env,
        clients: cluster.clients,
        admin_addresses: &members.spec.addresses[6..9],
        names: &members.spec.names,
        receipts: None,
        output: &output,
        stop,
        timer_cpu,
        http: reqwest::Client::builder()
            .timeout(Duration::from_secs(2))
            .build()
            .map_err(|error| error.to_string())?,
    };
    let result = fixture.measure(run_id).await;
    save_sidecar(
        output.join("diagnostic.json"),
        &json!({
            "schema_version": 1, "run_id": run_id, "emulated_rtt_us": 200,
            "output_kind": "i5_diagnostic", "release_eligible": false,
            "failure": result.as_ref().err(),
        }),
    );
    result
}

#[cfg(test)]
mod tests {
    use std::path::PathBuf;
    use std::sync::Arc;

    use super::*;

    #[tokio::test]
    async fn i5_disk_stop_after_one_put_preserves_the_receipt_and_blocks_gets() {
        let dir = tempfile::tempdir().unwrap();
        let stop = AtomicBool::new(false);
        let mut puts = 0;
        let mut gets = 0;
        let result = async {
            preload_owner(
                (0..271).map(|p| (p, p % 3)).collect(),
                dir.path(),
                "plan",
                &stop,
                None,
                |_, _| {
                    puts += 1;
                    let signal = &stop;
                    async move {
                        tokio::task::yield_now().await;
                        signal.store(true, Ordering::Release);
                        Ok(())
                    }
                },
            )
            .await?;
            gets += 1;
            Ok::<(), String>(())
        }
        .await;
        assert_eq!(result.unwrap_err(), "external_disk_stop");
        assert_eq!((puts, gets), (1, 0));
        let bytes = std::fs::read(dir.path().join("preload.json")).unwrap();
        let receipt: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(receipt["confirmed"], json!([0]));
        assert_eq!(receipt["failure"], "external_disk_stop");
        assert_eq!(receipt["attempted"], 1);
        eprintln!("disk_stop GETs={gets} receipt={receipt}");
    }
    use crate::imap_od7::measurement::run_phase_observed;

    const RUN_ID: &str = "1880000000000000000000000000000000000000000000000000000000000000";

    fn profile(placement: &Placement, payload_bytes: usize) -> Profile<'_> {
        Profile {
            run_id: RUN_ID,
            seed: 75_007,
            payload_bytes,
            placement,
        }
    }

    #[cfg(feature = "od7-p3")]
    #[test]
    fn v3_fixed_cells_match_every_registered_offset() {
        let [(c1, mode, limit, _), util_50, util_80] = V3_FIXED_CELLS;
        assert_eq!(c1.label(), "inflight_1");
        assert!(matches!(mode, Mode::Closed));
        assert_eq!(limit, 1);
        for ((load, mode, limit, _), (label, divisor)) in [util_50, util_80]
            .into_iter()
            .zip([("util_50", 5000), ("util_80", 8000)])
        {
            assert_eq!(load.label(), label);
            assert_eq!(limit, MAX_IN_FLIGHT);
            let Mode::Paced { rate } = mode else {
                panic!("{label} must use the absolute pacer");
            };
            for id in 0..50_000 {
                // Duration::from_secs_f64 rounds these four half-ns ties down.
                let round_down =
                    matches!((divisor, id), (5000, 17500 | 22500) | (8000, 28000 | 36000));
                let expected_ns =
                    (id * 2_515_849_547 + divisor / 2) / divisor - u64::from(round_down);
                assert_eq!(
                    paced_offset(rate, id),
                    Duration::from_nanos(expected_ns),
                    "{label} ID {id}"
                );
            }
        }
    }

    #[cfg(feature = "od7-p3")]
    #[test]
    #[ignore = "offline V3 plan required"]
    fn v3_fixed_scout_plans_from_archived_placement() {
        let file = std::fs::File::open(std::env::var_os("OD7_V3_PLAN").unwrap()).unwrap();
        let plan: serde_json::Value = serde_json::from_reader(file).unwrap();
        let observed = &plan["placement"];
        let placement = Placement {
            members: serde_json::from_value(observed["members"].clone()).unwrap(),
            leader: serde_json::from_value(observed["leader"].clone()).unwrap(),
            primary: serde_json::from_value(observed["primary"].clone()).unwrap(),
        };
        let plans = v3_fixed_plans(profile(&placement, 128), 50_000).unwrap();
        assert_eq!(
            plans
                .iter()
                .map(|(p, _, _)| p.slots.len())
                .collect::<Vec<_>>(),
            [10_000, 50_000, 50_000]
        );
        for (plan, _, _) in plans {
            eprintln!("{} {} {}", plan.phase, plan.slots.len(), plan.digest());
        }
        assert!(v3_fixed_plans(profile(&placement, 128), 49_999).is_err());
    }

    #[cfg(feature = "od7-p3")]
    #[test]
    fn v3_fixed_plans_reject_different_placement() {
        let placement = schedule::model([91, 90, 90]);
        let error = v3_fixed_plans(profile(&placement, 128), 10_000)
            .err()
            .unwrap();
        assert_eq!(error, "V3 fixed plan differs for inflight_1");
    }

    fn known_ladder<'a>(profile: Profile<'a>, output: Option<&Path>) -> FreshSaturation<'a> {
        let elapsed = if profile.payload_bytes == 128 {
            10_000_000
        } else {
            20_000_000
        };
        let mut best = None;
        // 100 successful rows at both levels cause selection of the first.
        // These are control inputs for rate calculation, independent of the host.
        for workers in [1, 2] {
            let rows = (0..100)
                .map(|id| {
                    let mut row = Attempt::released(id, 0, 0);
                    row.permit_ns = Some(0);
                    row.primary.start_ns = Some(0);
                    row.primary.reply_ns = Some(10);
                    row.done_ns = Some(10);
                    row
                })
                .collect();
            let phase = Phase {
                planned: 100,
                elapsed_ns: elapsed,
                first_failure_id: None,
                attempts: rows,
                peak_active: workers,
            };
            let level = saturation_evidence::level(
                workers,
                (workers as u64 - 1) * elapsed,
                workers as u64 * elapsed,
                &phase,
                &mut best,
            );
            assert_eq!(
                level.decision,
                if workers == 1 {
                    Decision::Continue
                } else {
                    Decision::BelowGain
                }
            );
            if let Some(output) = output {
                let rung = output.join(format!("{}-saturation-{workers}", profile.payload_bytes));
                std::fs::create_dir(&rung).unwrap();
                save_sidecar(rung.join("level.json"), &level);
            }
        }
        let value = best.unwrap();
        if let Some(output) = output {
            save_sidecar(
                output.join(format!("{}-saturation.json", profile.payload_bytes)),
                &json!({
                    "profile": profile, "ops_per_sec": value.ops_per_sec, "workers": value.concurrency,
                    "local_control": true,
                }),
            );
        }
        FreshSaturation { profile, value }
    }

    fn completed(mut row: Attempt, start: Instant) -> Attempt {
        let now = ns(start.elapsed());
        row.worker_start_ns = Some(now);
        row.key_ready_ns = Some(now);
        row.primary.start_ns = Some(now);
        row.primary.reply_ns = Some(now);
        row.done_ns = Some(now);
        row
    }

    #[tokio::test]
    async fn i5_native_six_cells_use_real_ticks_and_separate_size_ladders() {
        let placement = schedule::model([91, 90, 90]);
        let output = std::env::var_os("HYDRACACHE_I5_NATIVE_TEST_OUTPUT").map(PathBuf::from);
        if let Some(output) = &output {
            std::fs::create_dir(output).unwrap();
        }
        let stop = AtomicBool::new(false);
        for (payload, rate50, rate80) in [(128, 5_000.0, 8_000.0), (4096, 2_500.0, 4_000.0)] {
            let profile = profile(&placement, payload);
            let accepted = known_ladder(profile, output.as_deref());
            for (load, expected_rate) in
                Load::ALL
                    .into_iter()
                    .zip([None, Some(rate50), Some(rate80)])
            {
                let (mode, limit) = load.parameters(profile, &accepted).unwrap();
                let plan = CellPlan::build(
                    &placement,
                    ("read", "owner", payload),
                    load.label(),
                    profile.seed,
                    101,
                )
                .unwrap();
                let destinations = Arc::new(
                    plan.slots
                        .iter()
                        .map(|slot| {
                            assert_eq!(slot.owner, slot.endpoint);
                            assert_eq!(Operation::Get, slot.operation);
                            slot.owner
                        })
                        .collect::<Vec<_>>(),
                );
                let evidence =
                    run_phase(plan.slots.len(), mode, limit, None, &stop, |row, start| {
                        let destinations = destinations.clone();
                        async move {
                            let owner = destinations[row.id as usize];
                            let mut row = completed(row, start);
                            row.owner_slot = Some(owner);
                            row.endpoint_slot = Some(owner);
                            row
                        }
                    })
                    .await
                    .unwrap();
                let summary = evidence.check(mode, limit).unwrap();
                evidence.verify_routes(&plan).unwrap();
                assert_eq!(summary.sample_count, 101);
                assert_eq!(summary.r8_linux_absolute, expected_rate.is_some());
                if let Some(rate) = expected_rate {
                    let Mode::Paced { rate: offered } = mode else {
                        panic!("expected paced mode");
                    };
                    assert_eq!(rate, offered);
                    assert_eq!(
                        evidence.ledger.attempts[100].scheduled_ns,
                        ns(Duration::from_secs_f64(100.0 / rate))
                    );
                    assert!(evidence
                        .dispatch
                        .releases
                        .iter()
                        .any(|release| release.wake_kind == WakeKind::Slept));
                } else {
                    assert_eq!(summary.peak_active, 1);
                    assert!(evidence
                        .ledger
                        .attempts
                        .windows(2)
                        .all(|pair| { pair[0].done_ns == Some(pair[1].scheduled_ns) }));
                }
                let mut ns_from_deadline = evidence
                    .ledger
                    .attempts
                    .iter()
                    .map(|row| row.primary.reply_ns.unwrap() - row.scheduled_ns)
                    .collect::<Vec<_>>();
                ns_from_deadline.sort_unstable();
                assert_eq!(summary.p99_ns, ns_from_deadline[99]);
                assert_eq!(
                    summary.completed_in_release_window + summary.completed_in_drain,
                    101
                );
                assert_eq!(
                    summary.completion_ops_per_sec,
                    101.0 / (evidence.ledger.elapsed_ns as f64 / 1e9)
                );
                eprintln!(
                    "I5 local control {payload} B {}: rate {expected_rate:?}, {} IDs, p99 {} ns, peak active {}",
                    load.label(), summary.sample_count, summary.p99_ns, summary.peak_active
                );
                if let Some(output) = &output {
                    let cell = output.join(format!("{payload}-{}", load.label()));
                    std::fs::create_dir(&cell).unwrap();
                    let digest = plan.digest();
                    save_sidecar(cell.join("plan.json"), &plan);
                    save_sidecar(
                        cell.join("admission.json"),
                        &json!({
                            "profile": profile, "plan_sha256": digest, "preload_operations": 0,
                            "placement": placement, "local_control": true,
                        }),
                    );
                    save_phase(&cell, profile, &digest, mode, limit, &evidence);
                    save_sidecar(cell.join("placement-after.json"), &placement);
                    save_sidecar(cell.join("summary.json"), &summary);
                }
            }
        }
        if let Some(output) = &output {
            save_sidecar(
                output.join("diagnostic.json"),
                &json!({
                    "schema_version": 1, "run_id": RUN_ID, "emulated_rtt_us": 200,
                    "output_kind": "i5_local_timer_control", "release_eligible": false,
                    "local_control": true, "failure": null,
                }),
            );
        }
    }

    #[test]
    fn i5_native_rejects_stale_saturation_for_both_paced_loads() {
        let placement = schedule::model([91, 90, 90]);
        let mut drift = placement.clone();
        drift.primary.swap(0, 91);
        assert_ne!(drift, placement);
        let original = profile(&placement, 128);
        let accepted = known_ladder(original, None);
        for load in [Load::Util50, Load::Util80] {
            for mismatched in [
                profile(&placement, 4096),
                profile(&drift, 128),
                Profile {
                    run_id: "another",
                    ..original
                },
                Profile {
                    seed: original.seed + 1,
                    ..original
                },
            ] {
                let error = load.parameters(mismatched, &accepted).err().unwrap();
                assert!(error.contains("different I5 run"));
            }
        }
        eprintln!(
            "I5 rejected saturation from another size, placement, run or seed for both util rates"
        );
    }

    #[tokio::test(flavor = "current_thread")]
    async fn i5_native_late_consumer_keeps_original_deadline_and_retains_depth() {
        let mode = Mode::Paced { rate: 1_000.0 };
        let mut evidence = run_phase(
            12,
            mode,
            32,
            None,
            &AtomicBool::new(false),
            |row, start| async move {
                if row.id == 0 {
                    std::thread::sleep(Duration::from_millis(32));
                }
                completed(row, start)
            },
        )
        .await
        .unwrap();
        let summary = evidence.check(mode, 32).unwrap();
        let last = &evidence.ledger.attempts[11];
        assert_eq!(last.scheduled_ns, 11_000_000);
        assert!(last.released_ns >= 32_000_000);
        assert!(summary.max_release_lag_ns >= 21_000_000);
        assert!(summary.p99_ns >= 32_000_000);
        assert!(summary.peak_active > 1);
        evidence.ledger.attempts[11].id = 10;
        let error = evidence.check(mode, 32).unwrap_err();
        assert!(error.contains("release ID"));
        eprintln!("I5 rejected repeated ID: {error}");
        evidence.ledger.attempts.pop();
        let error = evidence.check(mode, 32).unwrap_err();
        assert!(error.contains("released 11/12"));
        eprintln!("I5 rejected missing ID: {error}");
    }

    #[tokio::test]
    async fn i5_native_never_attests_tokio_pacing() {
        let clock = Clock::capture(Duration::from_millis(2));
        let mut dispatch = DispatchTrace::with_capacity(2);
        let mode = Mode::Paced { rate: 1_000.0 };
        let ledger = run_phase_observed(
            2,
            mode,
            32,
            clock.start,
            Completion::Rpc,
            &mut dispatch,
            |row, start| async move { completed(row, start) },
        )
        .await;
        assert_eq!(ledger.attempts.len(), 2);
        let evidence = PhaseEvidence {
            clock,
            timer: None,
            stop_reason: None,
            ledger,
            dispatch,
        };
        let error = evidence.check(mode, 32).unwrap_err();
        assert!(error.contains("timer ticket"));
        eprintln!("I5 rejected Tokio evidence: {error}");
    }

    #[tokio::test]
    async fn i5_native_refusal_keeps_attempts_without_attestation() {
        let mode = Mode::Paced { rate: 100.0 };
        let stop = AtomicBool::new(true);
        let blocked = run_phase(16, mode, 32, None, &stop, |_, _| async {
            panic!("a stopped I5 driver must not invoke a GET")
        })
        .await;
        assert_eq!(blocked.err().as_deref(), Some("external_disk_stop"));

        stop.store(false, Ordering::Relaxed);
        let evidence = run_phase(16, mode, 32, None, &stop, |row, start| async move {
            let mut row = completed(row, start);
            if row.id == 0 {
                row.primary.issue = Some(super::super::measurement::Issue::WrongValue);
            }
            row
        })
        .await
        .unwrap();
        assert_eq!(evidence.ledger.first_failure_id, Some(0));
        assert_eq!(
            evidence.ledger.attempts.len(),
            evidence.dispatch.reaps.len()
        );
        assert!(evidence.dispatch.releases[0].ticket.is_some());
        assert!(evidence
            .ledger
            .attempts
            .iter()
            .enumerate()
            .all(|(id, row)| { row.id == id as u64 && row.done_ns.is_some() }));
        let error = evidence.check(mode, 32).unwrap_err();
        assert!(error.contains("WrongValue"));
        eprintln!("I5 captured a failed GET and declined timer attestation: {error}");
    }
}

#[cfg(feature = "od7-r9")]
#[path = "imap_od7_local189.rs"]
pub(crate) mod local189;
