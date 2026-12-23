"""Add native P receipts to the disposable §182 overlay, then pin the final tree."""
import json
from pathlib import Path
import shutil

from p_build import HERE, p, require, save

ROOT = Path(p.old.TESTS)
ENTRY = ROOT / "imap_od7_ax42.rs"
MEASUREMENT = ROOT / "imap_od7_measurement.rs"
CAPTURE = ROOT / "p_receipts_184.rs"
ADMISSION = ROOT / "test_p_admission.rs"


def entry(source):
    once = p.old.once
    source = once(source, '#[path = "test_p_admission.rs"]',
        '#[path = "p_receipts_184.rs"]\nmod receipts_184;\n#[path = "test_p_admission.rs"]')
    source = once(source, "    stop: StopGuard,\n", "    stop: StopGuard,\n    stop_path: &'a Path,\n")
    source = once(source, "                stop: &self.stop.value,\n",
        "                stop: &self.stop.value,\n                first_release_stop: self.stop_path,\n")
    source = once(source, "        stop: StopGuard::start(cfg.control.stop_file.clone()),\n",
        """        stop: StopGuard::start(cfg.control.stop_file.clone()),
        stop_path: cfg.control.stop_file.as_deref().ok_or("missing stop path")?,
""")
    source = once(source, '''            if let (Some(admission), Some(fixture), Some(plan)) = (&mut fixed, &fixture, &plan) {
                admission.check(&format!("block-{index:03}-before-issue"), &fixture.cluster,
                    &[(&blocks[index * 2 + 1], plan)]).await?;
            }
''', '''            let mut admitted_after_warmup = false;
            if warmup_passed {
                let admission = if let (Some(admission), Some(fixture), Some(plan)) =
                    (&mut fixed, &fixture, &plan) {
                    admission.check(&format!("block-{index:03}-before-issue"), &fixture.cluster,
                        &[(&blocks[index * 2 + 1], plan)]).await.map(|_| ())
                } else {
                    Err("P missing fixed admission at the measurement boundary".into())
                };
                match admission {
                    Ok(()) => admitted_after_warmup = true,
                    Err(error) => {
                        receipts_184::retain_refused_warmup(output,index,&warmup,&error)?;
                        issue = Some(error);
                    }
                }
            }
''')
    source = once(source,
        "            let (measurement, phase_passed, server_marks) = if warmup_passed &&",
        "            let (measurement, phase_passed, server_marks) = if admitted_after_warmup &&")
    close_start = source.index('            write_json(&output.join(format!("p-close-cpu-block-{index:03}.json"))')
    close_end = source.index('            let writes_after = match &fixture', close_start)
    close_receipt = source[close_start:close_end]
    source = source[:close_start] + source[close_end:]
    source = once(source,
        "            let free_evidence_bytes = space(output, (remaining as u64) * 4096 + 8 * MIB)?;\n",
        """            let free_evidence_bytes = space(output, (remaining as u64) * 4096 + 8 * MIB)?;
            let capture = receipts_184::Capture::new(
                output, scratch,
                trace_root.ok_or("P lacks native trace root")?,
                &diagnostic.ok_or("P requires the native diagnostic directory")?.root);
            capture.before(index, free_root_bytes, free_evidence_bytes)?;
""")
    source = once(source, '            write_json(&output.join(format!("block-{index:03}.json")), &block)?;',
        '            write_json(&output.join(format!("block-{index:03}.json")), &block)?;\n'
        + close_receipt + '            capture.after(index)?;')
    # Keep original evidence/run.json and evidence/manifest.json formats.
    source = once(source, '        .expect("§156 diagnostics directory");',
        '        .expect("§156 diagnostics directory");\n    assert!(diagnostic.is_some(), "P requires native diagnostic export");')
    source = once(source,
        '    space(&cfg.private_root, 64 * MIB).expect("persistent space reserve");',
        '''    receipts_184::producer(&cfg.evidence_dir, Some(&server))
        .expect("P native executable evidence");
    space(&cfg.private_root, 64 * MIB).expect("persistent space reserve");''')
    source = once(source,
        '            diagnostic.retain_native_markers(trace_path, result.is_ok())\n',
        '''            let markers = diagnostic.retain_native_markers(trace_path, result.is_ok());
            let storage = receipts_184::Capture::new(
                &cfg.evidence_dir, scratch.path(), trace_path, &diagnostic.root).final_observation();
            markers.and(storage)
''')
    return source


def measurement(source):
    once = p.old.once
    source = once(source, "    pub stop: &'a std::sync::atomic::AtomicBool,\n",
        "    pub stop: &'a std::sync::atomic::AtomicBool,\n    pub first_release_stop: &'a std::path::Path,\n")
    return once(source, "        let released = ns(start.elapsed());\n",
        """        #[cfg(all(target_os = "linux", feature = "od7-read-trace"))]
        if let Some((observation, reason)) = pair.as_mut()
            .filter(|_| next == 0)
            .and_then(|observation| {
                first_release_refusal(observation.first_release_stop)
                    .map(|reason| (observation, reason))
            })
        {
            *observation.stop_reason = Some(reason);
            break;
        }
        let released = ns(start.elapsed());
""")


def extend(tree, output, old_tests):
    original_record = output / "assembly.json"
    previous = json.loads(original_record.read_bytes())
    original_record.rename(output / "assembly-182.json")
    changes = previous["changes"]
    for path, transform in ((ENTRY, entry), (MEASUREMENT, measurement), (ADMISSION, admission)):
        dest = tree / path
        key = path.as_posix()
        before = p.sha(dest)
        if key in changes:
            require(before == changes[key]["after"], "input composition differs")
            copy = output / "stage-182" / path
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(dest, copy)
        else:
            copy = output / "originals" / path
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(dest, copy)
            changes[key] = {"before": before}
        dest.write_text(transform(dest.read_text(encoding="utf-8")), encoding="utf-8", newline="\n")
        changes[key]["input_184"] = before
        changes[key]["after"] = p.sha(dest)
        shutil.copyfile(dest, output / "assembled" / path)
    native = HERE / "p_receipts.rs"
    shutil.copyfile(native, tree / CAPTURE)
    shutil.copyfile(native, output / "assembled" / CAPTURE)
    changes[CAPTURE.as_posix()] = {"after": p.sha(native)}
    appendix = (HERE / "p_first_stop.rs").read_text(encoding="utf-8")
    (tree / MEASUREMENT).write_text(
        (tree / MEASUREMENT).read_text(encoding="utf-8") + "\n" + appendix,
        encoding="utf-8", newline="\n")
    changes[MEASUREMENT.as_posix()]["after"] = p.sha(tree / MEASUREMENT)
    shutil.copyfile(tree / MEASUREMENT, output / "assembled" / MEASUREMENT)
    previous["input_scripts_184"] = {name: p.sha(HERE / name) for name in
                                    ("p_build.py", "p_stage.py", "p_receipts.rs", "p_first_stop.rs")}
    save(original_record, previous)
    return {**old_tests, "hc2-daemon-process": [
        *old_tests["hc2-daemon-process"], "local184_p_first_release_closed",
        "local184_p_first_release_paced", "local184_p_retained_warmup", "local184_p_native_capture",
        "local184_p_native_incomplete",
    ]}


def admission(source):
    return p.old.once(source,
        "        Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(()),",
        """        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            let parent = path.parent().ok_or("stop directory missing")?;
            if !fs::metadata(parent).is_ok_and(|info| info.is_dir()) {
                return Err("stop directory missing".into());
            }
            Ok(())
        },""")
