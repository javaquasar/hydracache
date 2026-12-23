use std::collections::BTreeMap;
use std::path::Path;

use hydracache_client_hc2::{od7_pair, Hc2Client};
use serde::Serialize;
use serde_json::json;
use tokio::time::Instant;

use super::super::measurement::{run_phase_observed, Completion, DispatchTrace, Mode, Phase};
use super::super::{planned, schedule};

#[derive(Serialize)]
struct Poll {
    id: usize,
    endpoint: usize,
    generation: u64,
    correlation: u64,
    submit_ns: Option<u64>,
    poll_ns: Option<u64>,
    decoded_ns: Option<u64>,
    done_ns: Option<u64>,
    successor_id: Option<usize>,
    successor_id_delta: Option<i64>,
}

fn stage_issue(
    stages: &od7_pair::RequestStages,
    start: Option<u64>,
    reply: Option<u64>,
) -> Option<&'static str> {
    let Some(poll) = stages.grpc_send_poll_ns else {
        return Some("missing SDK request poll");
    };
    match (
        start,
        stages.invoke_submit_ns,
        stages.grpc_decoded_response_ns,
        stages.invoke_done_ns,
        reply,
    ) {
        (Some(start), Some(submit), Some(decoded), Some(done), Some(reply))
            if start <= submit
                && submit <= poll
                && poll <= decoded
                && decoded <= done
                && done <= reply =>
        {
            None
        }
        (Some(_), Some(_), Some(_), Some(_), Some(_)) => Some("out-of-order SDK stage chain"),
        _ => Some("poll present but SDK stage chain incomplete"),
    }
}

#[test]
fn observed_poll_with_missing_response_stages_is_not_a_missing_poll() {
    let stages = od7_pair::RequestStages {
        invoke_submit_ns: Some(1),
        grpc_send_poll_ns: Some(2),
        grpc_decoded_response_ns: Some(3),
        invoke_done_ns: Some(4),
        ..Default::default()
    };
    assert_eq!(stage_issue(&stages, Some(0), Some(5)), None);
    assert_eq!(
        stage_issue(&stages, Some(0), Some(3)),
        Some("out-of-order SDK stage chain")
    );
    for partial in [
        od7_pair::RequestStages {
            grpc_decoded_response_ns: None,
            ..stages
        },
        od7_pair::RequestStages {
            invoke_done_ns: None,
            ..stages
        },
    ] {
        assert_eq!(
            stage_issue(&partial, Some(0), Some(5)),
            Some("poll present but SDK stage chain incomplete")
        );
    }
    let missing = od7_pair::RequestStages {
        grpc_send_poll_ns: None,
        ..stages
    };
    assert_eq!(
        stage_issue(&missing, Some(0), Some(5)),
        Some("missing SDK request poll")
    );
}

pub(in super::super) fn save_successors(
    path: &Path,
    plan: &schedule::CellPlan<'_>,
    phase: &Phase,
    capture: &od7_pair::Capture,
) -> Result<(), String> {
    let mut issues = Vec::new();
    if capture.repeated_stages != 0
        || capture.rows.len() != phase.planned
        || phase.attempts.len() != phase.planned
        || plan.slots.len() < phase.planned
    {
        issues.push("incomplete poll capture or repeated request stages".to_owned());
    }
    let mut streams = BTreeMap::<(usize, u64), Vec<(u64, usize)>>::new();
    let mut polls = Vec::new();
    for (id, (stages, slot)) in capture.rows.iter().zip(&plan.slots).enumerate() {
        let attempt = phase.attempts.get(id);
        if stages.generation != 75001 + slot.endpoint as u64
            || stages.correlation == 0
            || attempt
                .is_none_or(|row| row.id != id as u64 || row.endpoint_slot != Some(slot.endpoint))
        {
            issues.push(format!("invalid stream identity or route for id {id}"));
        }
        if let Some(problem) = stage_issue(
            stages,
            attempt.and_then(|row| row.primary.start_ns),
            attempt.and_then(|row| row.primary.reply_ns),
        ) {
            issues.push(format!("{problem} for id {id}"));
        }
        if let Some(time) = stages.grpc_send_poll_ns {
            streams
                .entry((slot.endpoint, stages.generation))
                .or_default()
                .push((time, id));
        }
        polls.push(Poll {
            id,
            endpoint: slot.endpoint,
            generation: stages.generation,
            correlation: stages.correlation,
            submit_ns: stages.invoke_submit_ns,
            poll_ns: stages.grpc_send_poll_ns,
            decoded_ns: stages.grpc_decoded_response_ns,
            done_ns: stages.invoke_done_ns,
            successor_id: None,
            successor_id_delta: None,
        });
    }
    for ((endpoint, generation), mut stream) in streams {
        stream.sort_unstable();
        if stream.windows(2).any(|window| window[0].0 == window[1].0) {
            issues.push(format!(
                "tied SDK poll times on endpoint {endpoint}, generation {generation}"
            ));
            continue;
        }
        for window in stream.windows(2) {
            let (id, successor) = (window[0].1, window[1].1);
            polls[id].successor_id = Some(successor);
            polls[id].successor_id_delta = Some(successor as i64 - id as i64);
        }
    }
    super::save(
        path,
        &json!({"schema_version":1,"phase":plan.phase,"rows":polls,
        "planned":phase.planned,"repeated_stages":capture.repeated_stages,"issues":issues,
        "passed":issues.is_empty()}),
    )?;
    if issues.is_empty() {
        Ok(())
    } else {
        Err(issues.remove(0))
    }
}

pub(in super::super) async fn execute_h4(
    plan: &schedule::CellPlan<'_>,
    clients: &[Hc2Client],
    mode: Mode,
    limit: usize,
    trace: &mut DispatchTrace,
) -> (Phase, od7_pair::Capture) {
    let run = planned::Run::new(plan, clients);
    let start = Instant::now();
    let marks = od7_pair::Guard::start(start.into_std(), plan.slots.len());
    let phase = run_phase_observed(
        plan.slots.len(),
        mode,
        limit,
        start,
        Completion::Rpc,
        trace,
        |row, start| {
            let run = run.clone();
            async move { od7_pair::within(row.id as usize, run.operation(row, start)).await }
        },
    )
    .await;
    (phase, marks.finish())
}
