"""Restrict the P fixture to the registered measurement shape."""
from pathlib import Path
from p_install import old
once = old.once

def fixture(source):
    source = old.fixture_main(source)
    start = source.index('fn correlate_server(')
    end = source.index('async fn execute(', start)
    source = source[:start] + (Path(__file__).parent / 'p_correlate.rs').read_text('utf8') + '\n' + source[end:]
    source = once(source, '#[path = "imap_od7_ax42_cpu.rs"]', '''#[path = "test_p_admission.rs"]
mod prepared_p;
#[path = "imap_od7_ax42_cpu.rs"]''')
    start = '    assert!(matches!(cfg.quickack_variant, Some(Variant::B | Variant::E)));'
    end = '    cfg.validate().expect("H4 AX42 preflight");'
    left, rest = source.split(start, 1)
    _, right = rest.split(end, 1)
    body = '''    prepared_p::admit(&cfg, local, std::env::vars_os())
        .expect("registered P configuration");
    cfg.validate().expect("H4 P preflight");
    let server = std::env::current_exe().expect("P executable")
        .with_file_name("hydracache-server");
    assert!(server.is_file() && !server.is_symlink(), "P requires its sibling server binary");'''
    source = left + body + right
    source = once(source, '                match runner.phase(Measure {index,arm,sensors:Sensors::Off,', '''                prepared_p::check_stop(cfg.control.stop_file.as_deref())?;
                match runner.phase(Measure {index,arm,sensors:Sensors::Off,''')
    source = once(source, '                let (phase, passed) = if gated {', '''                if gated {
                    if let Err(error) = prepared_p::check_stop(cfg.control.stop_file.as_deref()) {
                        issue = Some(error);
                        gated = false;
                    }
                }
                let (phase, passed) = if gated {''')
    source = once(source, '            let capture_server = sensors.server();', '''            let capture_server = sensors.server();
            let mut recorder_before_close = None;
            let mut recorder_after_close = None;''')
    source = once(source, '                    if let Err(error) = trace.gate(false).await { issue = Some(error); }',
                  '''                    recorder_before_close = Some(resources(&runner.processes, false));
                    if let Err(error) = trace.gate(false).await { issue = Some(error); }
                    recorder_after_close = Some(resources(&runner.processes, false));''')
    source = once(source, '''                Some(match trace.gate(false).await {
                    Ok(()) => trace.off_receipt(),
                    Err(error) => Err(error),
                })''', '''                recorder_before_close = Some(resources(&runner.processes, false));
                let receipt = match trace.gate(false).await {
                    Ok(()) => trace.off_receipt(),
                    Err(error) => Err(error),
                };
                recorder_after_close = Some(resources(&runner.processes, false));
                Some(receipt)''')
    source = once(source, '            let writes_after = match &fixture',
                  '''            write_json(&output.join(format!("p-close-cpu-block-{index:03}.json")), &json!({
                "block":index,"label":label,"marked":capture_server,
                "before":recorder_before_close,"after":recorder_after_close
            }))?;
            let writes_after = match &fixture''')
    source = once(source, '            let passed = phase_passed && stable && no_write_effects && readiness_after.as_ref().is_none_or(ready)',
                  '''            let closing_sample = recorder_before_close.as_ref().zip(recorder_after_close.as_ref())
                .is_some_and(|(before, after)| prepared_p::close_cpu(before, after));
            let passed = phase_passed && stable && no_write_effects && closing_sample && readiness_after.as_ref().is_none_or(ready)''')
    return source

def fixture_support(source):
    source = old.fixture_support(source)
    source = once(source, '                    self.off_receipt()?;\n                }\n                return Ok(());',
                  '''                    self.off_receipt()?;
                }
                if !self.buffer_faults().is_empty()
                    || self.receipts.iter().flatten().any(|receipt| receipt.dropped != 0) {
                    return Err("server marker buffer fault".into());
                }
                return Ok(());''')
    source = once(source, '            if let Some(receipt) = self.receipts[slot] {',
                  '''            if self.receipts[slot].is_none() {
                errors.push(json!({"slot":slot,"issue":"missing server marker close receipt"}));
            }
            if let Some(receipt) = self.receipts[slot] {''')
    source = once(source, '            for line in String::from_utf8_lossy(&data).lines() {',
                  '''            let Ok(decoded) = std::str::from_utf8(&data) else {
                errors.push(json!({"slot":slot,"issue":"invalid marker UTF-8"}));
                continue;
            };
            for line in decoded.lines() {''')
    raw = "                let Some(kind) = fields.next() else { continue };"
    source = once(source, raw, """                let Some(kind) = fields.next() else {
                    errors.push(json!({"slot":slot,"issue":"missing marker event"}));
                    continue;
                };""")
    for anchor, problem in [('let Some(time) = fields.next()', 'clock'),
                            ('let Some(context) = fields.next()', 'context')]:
        start = source.index(anchor, source.index('            for line in decoded.lines() {'))
        end = source.index("                    continue;", start)
        source = source[:end] + f'                    errors.push(json!({{"slot":slot,"issue":"invalid marker {problem}"}}));\n' + source[end:]
    return once(source, '                let payload = fields.collect::<Vec<_>>();',
                '''                let payload = fields.collect::<Vec<_>>();
                if !super::prepared_p::valid_row(kind, &payload) {
                    errors.push(json!({"slot":slot,"issue":"invalid marker event or fields"}));
                    continue;
                }''')

def daemon(source):
    return once(source, '''    fn spawn_with_value_profile(&self, index: usize, value_profile: bool) -> ChildGuard {
        self.spawn_binary(''', '''    fn spawn_with_value_profile(&self, index: usize, value_profile: bool) -> ChildGuard {
        if std::env::var("HYDRACACHE_OD7_LOCAL_TRACE_BUFFER").as_deref() == Ok("1") {
            let binary = std::env::current_exe().expect("P executable").with_file_name("hydracache-server");
            assert!(binary.is_file() && !binary.is_symlink(), "P must use the sibling server");
            return self.spawn_binary(index, value_profile, &binary);
        }
        self.spawn_binary(''')
