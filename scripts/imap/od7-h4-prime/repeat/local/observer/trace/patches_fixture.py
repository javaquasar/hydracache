"""Install the observer controls alongside the measurement fixture."""

from patches import after, before, one


def fixture(text):
    text = after(text, "mod repeat_sensors;\n", """#[path = "imap_od7_observer.rs"]
mod progress_control;
""")
    text = before(text, "    fixed_probe: Option<FixedProbe<'a>>,\n", """    progress_identities: Option<&'a Path>,
""")
    text = before(text, "            fixed_probe,\n        } = measure;\n", """            progress_identities,
""")
    text = before(text, "        let completion = if get.is_some() {\n", """        let progress_marked = progress_identities.is_some();
        let progress_capture = progress_marked.then(|| od7_pair::Guard::start_identities(count));
""")
    text = one(text, "                    if marked || sensors == Sensors::Server {\n", "                    if marked || sensors == Sensors::Server || progress_marked {\n")
    text = before(text, "        let captures = marks.map(od7_pair::Guard::finish);\n", """        let progress_issue = progress_identities.zip(progress_capture).and_then(|(path, capture)| {
            let capture = capture.finish();
            let identities = repeat_sensors::identities(&capture, phase.attempts.iter().map(|row| row.endpoint_slot));
            let partial: Vec<_> = capture.rows.iter().enumerate().filter(|(_, row)| row.generation != 0)
                .map(|(id, row)| json!({"id":id, "generation":row.generation, "correlation":row.correlation}))
                .collect();
            write_json(path, &json!({"index":index, "epoch": index + 1, "phase":"measurement",
                "expected":count, "identities":identities, "recorded":partial})).err()
        });
""")
    text = one(text, "        .or(cpu_issue.clone())\n", "        .or(progress_issue)\n        .or(cpu_issue.clone())\n")
    text = before(text, "    let fixture = if let Some(trace_root) = trace_root {\n", """    let mut progress = progress_control::ProgressGate::prepare(
        cfg.local_diagnostic() && cfg.observation_sensors == Some(Sensors::Off),
    )?;
""")
    text = before(text, "    let (placement, grid_admission) = if let Some(fixture) = &fixture {\n", """    if let Some(progress) = &mut progress {
        let member = &fixture.as_ref().ok_or("progress observer requires three fixture members")?.cluster.daemons;
        progress.bind(std::array::from_fn(|slot| member[slot].0.id()));
    }
""")
    text = one(text, "measured:false, pacer_cpu:cfg.control.pacer_cpu,plan:plan.as_ref(),fixed_probe:warmup_polls", "measured:false, pacer_cpu:cfg.control.pacer_cpu,plan:plan.as_ref(),fixed_probe:warmup_polls,progress_identities:None")
    text = before(text, "                let (phase, passed) = if gated {\n", """                if let Some(progress) = &mut progress {
                    if let Err(error) = progress.open(index, label).await {
                        issue = Some(error);
                        gated = false;
                    }
                }
                let progress_path = progress.as_ref().filter(|progress| progress.on_for(label))
                    .map(|progress| progress.root.join(format!("identities-{index:03}.json")));
""")
    text = one(text, "measured:true,pacer_cpu:cfg.control.pacer_cpu,plan:plan.as_ref(),fixed_probe:measurement_polls", "measured:true,pacer_cpu:cfg.control.pacer_cpu,plan:plan.as_ref(),fixed_probe:measurement_polls,progress_identities:progress_path.as_deref()")
    text = before(text, "                let marks = if capture_server {\n", """                if let Some(progress) = &mut progress {
                    if let Err(error) = progress.close().await {
                        if issue.is_none() { issue = Some(error); }
                    }
                }
""")
    return before(text, "        // Flush the still-live members before their process guards are dropped.\n", """        if let Some(progress) = &mut progress {
            let _ = progress.close().await;
        }
""")
