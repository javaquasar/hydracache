"""Build the §161 launcher from pinned §160 code, with fresh protocol and sensor bindings."""

import json
from pathlib import Path
import types

from freeze_repeat import HERE, PIN, PROTOCOL, WORK, c
import compose
import profile_campaign as pc
import profile_compose
import reader


def once(source, old, new):
    c.need(source.count(old) == 1, "unexpected §160 anchor: "+old[:68])
    return source.replace(old, new)


def pinned(filename, digest):
    path = HERE.parent/filename
    c.need(c.file_sha(path) == digest, "controller dependency changed: "+filename)
    return path.read_text("utf8")


def private_module(name, path, source):
    result = types.ModuleType(name)
    result.__file__ = str(path)
    exec(compile(source, str(path), "exec"), vars(result))
    return result


class Controller:
    PROTOCOL = PIN

    def __init__(self, plan):
        instrument = plan["profile"] == "instrumented"
        scope, rows, budget, scratch = (plan[k] for k in ("scope", "attempts", "budget", "scratch"))
        rows = json.loads(json.dumps(rows, sort_keys=True))
        budget = json.loads(json.dumps(budget, sort_keys=True))
        for row in rows:
            reader.validate_spec(row, row["stage"])
        if instrument:
            source = profile_compose.instrumented_controller(scope, rows, budget, scratch).decode()
        else:
            source = compose.compose().decode()
            source = once(source, '    rows = request["attempts"]\n', '''    rows = request["attempts"]
    need(request["scope"] == REPEAT_SCOPE and request["budget"] == REPEAT_BUDGET
         and rows == REPEAT_ROWS, "unregistered repeat roster")
''')
            source = once(source, '    short = spec["stage"] == "calibration"',
                          '''    need(scope == REPEAT_SCOPE and {k:v for k,v in spec.items() if k != "reference_sha256"}
         in REPEAT_ROWS, "unregistered repeat measure")
    short = spec["stage"] == "calibration"''')
            source = once(source, 'shutil.disk_usage(root).free >= SCRATCH_FLOOR, "insufficient protected storage to start"',
                          'shutil.disk_usage(root).free >= SCRATCH_FLOOR + REPEAT_SCRATCH, "insufficient protected storage to start"')
            source = once(source, '    post = False\n    with (stage / "resources.jsonl")',
                          '    post = False\n    scratch_before = shutil.disk_usage(stage).free\n    with (stage / "resources.jsonl")')
            source = once(source, '                    current_stop = disk_stop(snapshot, baseline, budget)',
                          '''                    current_stop = disk_stop(snapshot, baseline, budget)
                    if scratch_before - snapshot["tmpfs_free_bytes"] > REPEAT_SCRATCH:
                        current_stop = current_stop or "repeat tmpfs forecast exceeded"''')
            source = once(source, '    create_file(stage / "storage-final.json", json_bytes(storage))',
                          '''    if storage["retained_tmpfs_allocated_bytes"] > REPEAT_SCRATCH:
        reason = reason or "repeat tmpfs forecast exceeded after drain"
    create_file(stage / "storage-final.json", json_bytes(storage))''')
            entry = 'if __name__ == "__ax42__":'
            source = once(source, entry, f"REPEAT_SCOPE = {scope!r}\nREPEAT_ROWS = {rows!r}\n"
                          f"REPEAT_BUDGET = {budget!r}\nREPEAT_SCRATCH = {scratch!r}\n"+entry)
        source = once(source, 'PRIME_SHA = "'+compose.PROTOCOL+'"', 'PRIME_SHA = "'+PIN+'"')
        source = once(source, "if short else (1024, 12288)",
                      'if short else (1024, 16384 if spec["arm_a"]["generator"] == "c1" else 12288)')
        source = once(source, 'return {"HYDRACACHE_OD7_FIXED_OWNERS": "1",',
                      'return {"HC_OD7_REPEAT_OBSERVATION": attempt["sensors"], "HYDRACACHE_OD7_FIXED_OWNERS": "1",')
        source = once(source, '            config.update(network={"kind":"private_netns"',
                      '            config.update(observation_sensors=spec["sensors"], network={"kind":"private_netns"')
        source = once(source, 'config.update(schema_version=2, quickack_variant=attempt["quickack_variant"])',
                      'config.update(schema_version=2, quickack_variant=attempt["quickack_variant"], observation_sensors=attempt["sensors"])')
        if plan["phase"] == "calibration":
            source = once(source, "            stop.wait(1)", "            stop.wait(0.1)")
        compile(source, "controller.py", "exec")
        self.raw = source.encode()

    def compose(self):
        return self.raw


def anchors():
    paths = [HERE.parent.parent/n for n in (*c.parent.CHECKER_FILES, "od7_h4_ax42.py")]
    paths += [p for p in HERE.parent.glob("*.py")]
    paths += [p for p in HERE.glob("*.py") if not p.stem.startswith("test_") and not p.stem.endswith("_tests")]
    paths += [HERE/"fixture_sensors.rs", reader.PRIME, PROTOCOL, PROTOCOL.with_name("SAMPLING.md")]
    paths += [profile_compose.H56/n for n in ("clock_recovery.py", "tcp_meta.py", "verify_clock.py",
                                              "h5/analyze.py", "h5/delivery.py", "h5/install.py", "h5/report.py")]
    return {p.relative_to(c.ROOT).as_posix(): c.file_sha(p) for p in paths}


def observer():
    source = pinned("profile_campaign.py", "73f480b3879b1912dfc644246529942bb16c22aa4a4adeb4bc41aa0f1b17bb22")
    source = once(source, 'str(HERE/"observe_replay.py")', 'str(HERE/"repeat/reader_observer.py")')
    source = once(source, 'plain.DEFAULT.resolve()/"observer"', 'work.resolve()/"observer"')
    source = once(source, 'BRANCH_FAILURES = {', 'BRANCH_FAILURES = {\n    "c1_b_positive_control_missing_resolved_window_update_pause",')
    return private_module("repeat_observer", HERE.parent/"profile_campaign.py", source)


def require_windows(data, evidence, spec):
    traffic = c.check_traffic(data, evidence, spec)
    counts = [sum(t["in_block"] == i for t in traffic["samples"]) for i in range(len(spec["order"]))]
    c.need(all(counts), "at least one measured block lacks a complete live network witness")
    return dict(traffic, block_counts=counts)


def runner(plan):
    source = pinned("campaign.py", "28e03d06b423fee077df44835588bbadb8074adff707ccaad1110b8efde74862")
    if plan["profile"] == "instrumented":
        source = once(source, '(work/"session.txt")', '(work/"session-instrument.txt")')
    source = once(source, 'verify = mod("audit_prime",work/"tester/verify_prime.py")', 'verify = repeat_reader')
    source = once(source, 'exported = hx.local_fetch(folder/"archive",identity)',
                  'exported = hx.local_fetch(folder/"archive",identity | {"byte_limit": budget["local_peak_bytes"]//3})')
    source = once(source, 'dispatch["sdk_request_stages_observed"] == (arm["marked"] and phase == "measurement")',
                  '''dispatch["observation_sensors"] == spec["sensors"]
                 and dispatch["sdk_request_stages_observed"] is
                     (arm["marked"] and phase == "measurement" and spec["sensors"] in ("sdk","both"))
                 and dispatch["server_request_events_observed"] is
                     (arm["marked"] and phase == "measurement" and spec["sensors"] in ("server","both"))''')
    source = once(source, 'need(set(reference["plans"]) == set(expected)',
                  'need(len(reference["blocks"]) == len(expected) and set(reference["plans"]) == set(expected)')
    # The repeat driver owns sequencing and checks the sealed history, including
    # failed comparisons, before asking this private instance for exactly one row.
    source = once(source, '''    for row in reg["attempts"][:start]:
        prior = out/"attempts"/row["attempt_id"]
        need(read(prior/"analysis.json")["status"] == "verified" and
             read(prior/"journal/journal-disposal.json")["journal_removed"], "earlier row not accepted")''',
                  '''    need(start == stop and registered_slot == start, "repeat needs its checked prefix")''')
    native = private_module("repeat_runner", HERE.parent/"campaign.py", source)
    native.registered_slot = None
    native.PROTOCOL = PROTOCOL
    native.compose = Controller(plan)
    native.repeat_reader = reader
    native.check_traffic = require_windows
    native.anchors = lambda work: anchors() | {"repeat_plan":c.digest(c.json_bytes(plan))}
    native.plan_budget = lambda phase, admission: plan["budget"]

    def roster(scope, build_sha, phase):
        c.need(scope == plan["scope"] and build_sha == plan["build_receipt_sha256"]
               and phase == plan["phase"], "wrong registered set")
        return plan["attempts"]

    native.roster = roster
    audit = native.audit
    if plan["profile"] == "instrumented":
        extra = observer()
        native.audit = lambda *args: extra.audit(*args, audit)
    else:
        def plain(work, out, build, spec, folder):
            result = audit(work, out, build, spec, folder)
            if spec["stage"] == "observation":
                return pc.full_marker_admission(result, spec, folder)
            return result
        native.audit = plain
    return native
