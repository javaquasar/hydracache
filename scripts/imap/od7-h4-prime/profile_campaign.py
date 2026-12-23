"""Register and execute the isolated, instrumented H4′ diagnostic profile."""

import argparse
from pathlib import Path
import subprocess
import sys
import types

import analyse
import campaign as plain
import decision
import profile_compose


HERE = Path(__file__).resolve().parent
MIB = 1024**2
PROFILE_SCHEMA = 1
CALIBRATION_BUDGET = dict(ext4_peak_bytes=256*MIB, drain_reserve_bytes=64*MIB,
                          local_peak_bytes=1536*MIB, max_seconds=180, drain_seconds=12)
BRANCH_FAILURES = {
    "c1_requires_ten_eligible_reads_with_one_successful_call_each",
    "c1_window_update_evidence_indeterminate",
    "c1_window_update_linked_write_to_tx_pause_at_least_25ms",
    "linux_strict_ack_upper_bound_exceeds_24_of_491",
}
ISOLATED_REPLAY = (
    "import runpy,sys; from pathlib import Path; p=Path(sys.argv.pop(1)).resolve(strict=True); "
    "sys.path.insert(0,str(p.parent)); runpy.run_path(str(p),run_name='__main__')"
)


def checked_path(work, path):
    supplied = path if path.is_absolute() else work / path
    resolved = supplied.resolve(strict=True)
    plain.need(resolved == supplied and resolved.is_relative_to(work) and resolved.is_file(),
               "profile inputs must be regular files inside the diagnostic work directory")
    return resolved


def build_proof(work, label, overlay_path):
    plain.need(plain.parent.ID.fullmatch(label), "invalid build identity")
    expected = work / f"transfer-{label}" / "data"
    build, source, digest = plain.check.verify_build(expected)
    normal_dir = work / "transfer-plain-01/data"
    normal_build, normal, plain_sha = plain.check.verify_build(normal_dir)
    overlay_sha = plain.file_sha(overlay_path)
    plain.need(build["session"] == (work/"session-instrument.txt").read_text().strip()
               and normal_build["session"] == (work/"session.txt").read_text().strip()
               and build["session"] != normal_build["session"]
               and source["parent_source_lock_sha256"] == normal_build["source_lock_sha256"]
               and source["diagnostic"] == dict(h4_prime_observer=True,
                                                protocol_sha256=plain.compose.PROTOCOL,
                                                overlay_sha256=overlay_sha)
               and all(build["binaries"][k]["sha256"] != v["sha256"]
                       for k, v in normal_build["binaries"].items()), "instrumented build provenance")
    overlay = plain.read(overlay_path)["sha256"]
    plain.need({"Cargo.toml", "Cargo.lock"} <= overlay.keys()
               and normal["files"].keys() <= source["files"].keys(),
               "observer overlay is incomplete or removed existing inputs")
    delta = {name for name, row in source["files"].items() if row != normal["files"].get(name)}
    for name in delta | overlay.keys():
        plain.need(plain.parent.source_name(name) and name in overlay and
                   source["files"][name]["sha256"] == overlay[name] and
                   source["files"][name]["mode"] == normal["files"].get(name, {"mode": 0o644})["mode"],
                   "source delta does not match the observer overlay: " + name)
    return dict(build_receipt_sha256=digest, source_lock_sha256=build["source_lock_sha256"],
                plain_build_receipt_sha256=plain_sha, overlay_sha256=overlay_sha)


def normalize_rows(rows):
    by_pair = {}
    for row in rows:
        key = (row["policy"], row["generator"])
        plain.need(key[0] in tuple("ABCDE") and key[1] in decision.MODES and key not in by_pair
                   and type(row["admitted"]) is bool, "malformed admission row")
        by_pair[key] = row
    return by_pair


def verify_plain_admission(work, admission_path, build):
    result = plain.read(admission_path)
    scope = result["scope"]
    out, plan, reg, seal = plain.checked_plan(work, scope)
    plain.need(result["schema_version"] == PROFILE_SCHEMA and result["qualified"] is False
               and result["protocol_sha256"] == reg["protocol_sha256"]
               and result["plain_build_receipt_sha256"] == build["plain_build_receipt_sha256"]
               and seal["registration_sha256"] == result["registration_sha256"]
               and plan["phase"] == "observation" and len(reg["attempts"]) == 20,
               "plain admission refers to a different campaign")
    lock = plain.read(work/"frozen-analysis/lock.json")
    plain.need(lock["sha256"] == plain.file_sha(Path(analyse.__file__)) and
               lock["registration"] == result["registration_sha256"] and
               lock["protocol"] == result["protocol_sha256"], "plain analysis differs")
    records = []
    for spec in reg["attempts"]:
        evidence = analyse.summarize(out/"attempts"/spec["attempt_id"], spec)
        evidence["gate"] = decision.gate(evidence)
        records.append(evidence)
    observed = dict(scope=scope, protocol_sha256=lock["protocol"],
                    registration_sha256=lock["registration"],
                    build_receipt_sha256=reg["attempts"][0]["build_receipt_sha256"],
                    qualification=False, observed=len(records), rows=records,
                    decisions=decision.reduce_scope(records))
    plain.need(result == decision.admission(observed), "plain admission denied, missing, or substituted a pair")
    return {key for key, row in normalize_rows(result["rows"]).items() if row["admitted"]}


def roster(scope, build_sha, phase, admitted):
    selected = []
    for row in plain.roster(scope, build_sha, phase):
        pair = (row.get("quickack_variant"), row["arm_a"]["generator"])
        if pair in admitted:
            selected.append(dict(row, slot=len(selected), profile="instrumented"))
    return selected


def anchors(work):
    files = [Path(__file__), Path(profile_compose.__file__), Path(analyse.__file__),
             Path(decision.__file__), HERE/"profile_pair.py", *(HERE.glob("observe_*.py")),
             *(profile_compose.H56 / name for name in
               ("clock_recovery.py", "tcp_meta.py", "verify_clock.py", "h5/analyze.py",
                "h5/delivery.py", "h5/install.py", "h5/report.py"))]
    return plain.anchors(work) | {path.name: plain.file_sha(path) for path in files}


def bind_reference(reference, spec, build):
    plain.check_reference(reference, spec, build)
    plain.need(len(reference["blocks"]) == 2*len(spec["order"]), "reference block count")


def profile_checker(work):
    source_path = work/"tester/verify_prime.py"
    source = source_path.read_text("utf-8")
    anchor = '    allowed = set(required) | {'
    plain.need(source.count(anchor) == 1, "independent checker environment anchor changed")
    strict = '''    require(spec["profile"] == "instrumented", "wrong observer checker profile")
    required.update({
        "OD7_156_DIR": str(attempt / "diag"),
        "OD7_156_PORT_GATE": "1",
        "HYDRACACHE_OD7_H4_PRIME_OBSERVER_DIR": str(attempt / "diag"),
    })
'''
    checker = types.ModuleType("audit_prime_instrumented")
    checker.__file__ = str(source_path)
    exec(compile(source.replace(anchor, strict+anchor), str(source_path), "exec"), vars(checker))
    return checker


def cpu_by_arm(report, spec):
    ticks = {"A": 0, "B": 0}
    for label, block in zip(spec["order"], report["blocks"], strict=True):
        processes = block["measurement"]["cpu"]["combined"]
        plain.need(len(processes) == 4 and all(e["cpu_clock_ticks_per_sec"] == 100 for e in processes),
                   "unexpected process counter coverage")
        ticks[label] += sum(e["user_ticks"] + e["system_ticks"] for e in processes)
    return ticks


def full_comparison(before, after, before_spec, after_spec, labels):
    baseline = cpu_by_arm(before, before_spec)
    observed = cpu_by_arm(after, after_spec)
    a, b = labels
    before_arm, after_arm = a.lower()+"_p99_ns", b.lower()+"_p99_ns"
    control = before["comparison"]["p99"]
    probe = after["comparison"]["p99"]
    output = {"p99": {}, "old_cpu_ticks": baseline[a], "new_cpu_ticks": observed[b]}
    for population in ("all", "follower_slot_0", "follower_slot_1"):
        for clock in ("reply_from_schedule", "reply_from_sdk"):
            p, q = control[population][clock], probe[population][clock]
            old, new = p[before_arm], q[after_arm]
            plain.need(p["count_per_arm"] == q["count_per_arm"] > 0, "profile population count differs")
            output["p99"][population+"/"+clock] = dict(
                old_ns=old, new_ns=new, within_5_percent=old > 0 and 20*abs(new-old) <= old)
    ticks = decision.TICKS
    output["cpu_rounding_ticks_per_arm"] = ticks
    output["cpu_within_20_percent"] = baseline[a] > ticks and 5*(observed[b]+ticks) <= 6*(baseline[a]-ticks)
    output["passed"] = output["cpu_within_20_percent"] and all(row["within_5_percent"]
                                                              for row in output["p99"].values())
    return output


def fitted_slopes(evidence, spec):
    gaps = analyse.placement(plain.read(evidence/"plan.json")["slots"])
    arms = {"A": [], "B": []}
    for index, label in enumerate(spec["order"]):
        block = plain.read(evidence/f"block-{index:03}.json")
        for row in block["measurement"]["phase"]["attempts"]:
            arms[label].append((row["primary"]["reply_ns"]-row["scheduled_ns"], gaps[row["id"]], index, row["id"]))
    result = {}
    for arm, rows in arms.items():
        plain.need(len(rows) == decision.TOTAL, "instrumented regression population")
        ordered = sorted(rows, key=lambda row: (row[0], row[2], row[3]))
        tail = ordered[-491:]
        result[arm] = {"all": analyse.fit(ordered), "tail": analyse.fit(tail),
                       "ties_across_cutoff": ordered[-492][0] == tail[0][0]}
    return result


def audit(work, out, build, spec, folder, native_audit):
    result = native_audit(work, out, build, spec, folder)
    data = folder/"archive/data"
    transfer = plain.read(folder/"archive/verified-transfer.json")
    export_sha = transfer["manifest_sha256"]
    result_dir = folder/"observer-replay"
    staging_parent = plain.DEFAULT.resolve()/"observer"
    staging_parent.mkdir(exist_ok=True)
    staging = staging_parent/(spec["scope"]+"-"+spec["attempt_id"]+"-replay")
    plain.need(staging_parent.resolve() == staging_parent and not staging.exists() and
               result_dir.resolve() == result_dir and not result_dir.exists() and
               result_dir.is_relative_to(work), "observer replay output must be a fresh diagnostic directory")
    args = [sys.executable, "-I", "-B", "-X", "utf8", "-c", ISOLATED_REPLAY, str(HERE/"observe_replay.py"),
            "--variant", spec["quickack_variant"], "--scope", spec["scope"], "--attempt", spec["attempt_id"],
            "--export-sha256", export_sha, "--diag", str(data/"diag"), "--evidence", str(data/"evidence"),
            "--tcp", str(data/"tcp.tsv"), "--tcp-meta", str(data/"tcp.json"),
            "--map-sha256", spec["map_sha256"], "--reference-sha256", spec["reference_sha256"],
            "--out", str(staging)]
    plain.save(folder/"observer-command.json", {"argv":args, "utc":plain.utc()})
    try:
        with (folder/"observer.stdout").open("xb") as stdout, (folder/"observer.stderr").open("xb") as stderr:
            completed = subprocess.run(args, stdout=stdout, stderr=stderr, timeout=1800)
    finally:
        if staging.is_dir():
            plain.need(staging.resolve() == staging and not result_dir.exists(), "observer output changed during replay")
            staging.rename(result_dir)
    plain.create_file(folder/"observer.exit", str(completed.returncode).encode())
    checker = plain.mod("prime_verify_clock", profile_compose.H56/"verify_clock.py")
    projection = checker.verify(data)
    plain.save(folder/"observer-clock-replay.json", projection)
    plain.need(projection["complete"] is True and projection["five_brackets"] is True,
               "observer clock replay incomplete")
    summary_path = result_dir/"summary.json"
    summary = plain.read(summary_path)
    plain.need(summary["scope"] == spec["scope"] and summary["attempt"] == spec["attempt_id"]
               and summary["stage"] == spec["stage"] and summary["generator"] == spec["arm_a"]["generator"]
               and summary["variant"] == spec["quickack_variant"] and summary["export_sha256"] == export_sha
               and summary["total_planned"] == len(spec["order"])*spec["operations_per_block"],
               "observer returned an unrelated result")
    plain.need(completed.returncode == (2 if summary["technical_reasons"] else 0),
               "observer replay exited inconsistently")
    result["observer"] = dict(summary_sha256=plain.file_sha(summary_path), export_sha256=export_sha,
                              clock_sha256=plain.file_sha(folder/"observer-clock-replay.json"),
                              technical_reasons=summary["technical_reasons"])
    if summary["technical_reasons"]:
        result["status"] = "not_admitted"
    if spec["stage"] == "observation":
        full_marker_admission(result, spec, folder)
    if result["status"] != "verified":
        reasons = set(result["observer"]["technical_reasons"])
        result["observer"]["stop_class"] = (
            "pair" if spec["stage"] == "observation" and not result.get("prime_stops")
            and reasons <= BRANCH_FAILURES else "technical")
    return result


def full_marker_admission(result, spec, folder):
    gates = {"marker_effect": full_comparison(result, result, spec, spec, "AB")}
    if not gates["marker_effect"]["passed"]:
        result["status"] = "not_admitted"
    if spec["arm_a"]["generator"] == "linux" and spec["quickack_variant"] in ("C", "E"):
        slopes = fitted_slopes(folder/"archive/data/evidence", spec)
        gates["schedule_slopes"] = slopes
        if not all(arm[k]["within_half_period"] for arm in slopes.values() for k in ("all", "tail")):
            result["status"] = "not_admitted"
    if spec["arm_a"]["generator"] == "c1" and spec["quickack_variant"] in ("D", "E"):
        successes = 0
        for i, label in enumerate(spec["order"]):
            if label == "B":
                counts = result["fixed_owners"]["windows"][f"block-{i:03}-measurement"]["quickack"]
                successes += sum(row["window_update"]["successes"] for row in counts.values())
        gates["window_update_successes"] = successes
        if successes < 10:
            result["status"] = "not_admitted"
    result["marker_admission"] = gates
    return result


def pair_key(spec):
    return spec["quickack_variant"], spec["arm_a"]["generator"]


def prior_stops(out, earlier):
    blocked = {}
    for spec in earlier:
        folder = out/"attempts"/spec["attempt_id"]
        report_path = folder/"analysis.json"
        skipped = folder/"unissued.json"
        key = pair_key(spec)
        if skipped.is_file():
            plain.need(not report_path.exists() and key in blocked and
                       plain.read(skipped) == dict(attempt=spec, reason=blocked[key], qualification=False),
                       "earlier unissued row lacks a confirmed pair stop")
            continue
        report = plain.read(report_path)
        plain.need(key not in blocked and plain.read(folder/"journal/journal-disposal.json")["journal_removed"],
                   "earlier pair state or journal disposition changed")
        if report["status"] == "not_admitted" and report["observer"]["stop_class"] == "pair":
            blocked[key] = spec["attempt_id"]
        else:
            plain.need(report["status"] == "verified", "earlier technical stop")
    return blocked


def profile_runner(work, scope, profile, paired_prior=None):
    # The historical campaign module is unchanged. Use a private instance with
    # only profile-specific construction, input seals and replay.
    filename = HERE/"campaign.py"
    runner = types.ModuleType("od7_instrumented_campaign")
    runner.__file__ = str(filename)
    source = filename.read_text("utf-8")
    instrumented = profile.get("profile", "instrumented") == "instrumented"
    if instrumented:
        session_file = '(work/"session.txt").read_text().strip()'
        plain.need(source.count(session_file) == 1, "campaign session anchor changed")
        source = source.replace(session_file, '(work/"session-instrument.txt").read_text().strip()')
        checker_call = 'verify = mod("audit_prime",work/"tester/verify_prime.py")'
        plain.need(source.count(checker_call) == 1, "campaign checker anchor changed")
        source = source.replace(checker_call, 'verify = profile_checker(work)')
    export_call = 'exported = hx.local_fetch(folder/"archive",identity)'
    plain.need(source.count(export_call) == 1, "campaign export anchor changed")
    source = source.replace(export_call, 'exported = hx.local_fetch(folder/"archive",identity | '
                            '{"byte_limit": budget["local_peak_bytes"] // 3})')
    earlier = '''    for row in reg["attempts"][:start]:
        prior = out/"attempts"/row["attempt_id"]
        need(read(prior/"analysis.json")["status"] == "verified" and
             read(prior/"journal/journal-disposal.json")["journal_removed"], "earlier row not accepted")'''
    plain.need(source.count(earlier) == 1, "campaign prior dispositions anchor changed")
    source = source.replace(earlier, '''    blocked = prior_stops(out, reg["attempts"][:start])
    not_admitted = False''')
    issue = '''        folder.mkdir()
        common = dict(session=build["session"],scope=scope)'''
    plain.need(source.count(issue) == 1, "campaign issue anchor changed")
    source = source.replace(issue, '''        folder.mkdir()
        pair = pair_key(item)
        if pair in blocked:
            save(folder/"unissued.json", dict(attempt=item, reason=blocked[pair], qualification=False))
            print("unissued", name, "prior pair stop", blocked[pair], flush=True)
            not_admitted = True
            continue
        common = dict(session=build["session"],scope=scope)''')
    result = '''            if report["status"] != "verified":
                return 3
        except Exception:
            create_file(folder/"failure.log",traceback.format_exc().encode())
            raise
    return 0'''
    plain.need(source.count(result) == 1, "campaign stop anchor changed")
    source = source.replace(result, '''            if report["status"] != "verified":
                if report.get("observer", {}).get("stop_class") != "pair":
                    return 3
                blocked[pair] = name
                not_admitted = True
        except Exception:
            create_file(folder/"failure.log",traceback.format_exc().encode())
            raise
    return 3 if not_admitted else 0''')
    runner.profile_checker = profile_checker
    runner.pair_key = pair_key
    runner.prior_stops = paired_prior or prior_stops
    exec(compile(source, str(filename), "exec"), vars(runner))
    attempts = profile["attempts"]
    budget = profile["budget"]
    if instrumented:
        runner.compose = profile_compose.Compose(scope, attempts, budget, profile["tmpfs_forecast_per_run"])
    runner.anchors = lambda path: anchors(path) | {"profile.json": plain.digest(plain.json_bytes(profile))}
    runner.plan_budget = lambda phase, admission: budget

    def registered(request_scope, build_sha, phase):
        plain.need(request_scope == scope and build_sha == profile["build_receipt_sha256"]
                   and phase == profile["phase"], "profile roster binding")
        return attempts

    runner.roster = registered
    native_audit = runner.audit
    if instrumented:
        runner.audit = lambda *args: audit(*args, native_audit)
    else:
        def plain_control(work, out, build, spec, folder):
            report = full_marker_admission(native_audit(work, out, build, spec, folder), spec, folder)
            if report["status"] != "verified":
                report["observer"] = dict(stop_class="technical" if report.get("prime_stops") else "pair")
            return report

        runner.audit = plain_control
    runner.check_reference = bind_reference
    return runner


def calibration_receipts(work, path, build, admission_sha, allowed):
    proof = plain.read(path)
    scope = proof["scope"]
    plain.need(plain.parent.ID.fullmatch(scope), "invalid instrumented calibration scope")
    out = work/scope
    profile_path = out/"profile.json"
    profile = plain.read(profile_path)
    runner = profile_runner(work, scope, profile)
    _, plan, reg, seal = runner.checked_plan(work, scope)
    plain.need(proof["schema_version"] == PROFILE_SCHEMA and proof["qualified"] is False
               and proof["protocol_sha256"] == reg["protocol_sha256"]
               and proof["registration_sha256"] == seal["registration_sha256"]
               and proof["build_receipt_sha256"] == profile["build_receipt_sha256"] == build["build_receipt_sha256"]
               and proof["plain_admission_sha256"] == admission_sha == profile["plain_admission_sha256"]
               and plan["phase"] == "calibration", "calibration belongs to other inputs")
    plain.parent.validate_budget(proof["budget"])
    plain.need(type(proof["tmpfs_forecast_per_run"]) is int and proof["tmpfs_forecast_per_run"] > 0,
               "invalid full observer forecast")
    eligible = set()
    peaks = {"raw": 0, "ext4": 0, "tmpfs": 0}
    rows = normalize_rows(proof["rows"])
    plain.need(set(rows) == {pair_key(item) for item in reg["attempts"]} == allowed, "calibration roster differs")
    for registered in reg["attempts"]:
        key = pair_key(registered)
        row = rows[key]
        plain.need(row["attempt_id"] == registered["attempt_id"], "wrong calibration evidence")
        folder = out/"attempts"/row["attempt_id"]
        analysis = folder/"analysis.json"
        report = plain.read(analysis)
        summary_path = folder/"observer-replay/summary.json"
        summary = plain.read(summary_path)
        transfer_path = folder/"archive/verified-transfer.json"
        transfer = plain.read(transfer_path)
        export_path = folder/"archive/data/export-receipt.json"
        export = plain.read(export_path)
        receipt = plain.read(folder/"attempt-receipt.json")
        journal = plain.read(folder/"journal/journal-disposal.json")
        plain.need(plain.file_sha(export_path) == transfer["manifest_sha256"]
                   == report["observer"]["export_sha256"] == summary["export_sha256"]
                   and plain.file_sha(folder/"archive/evidence.tar.gz") == transfer["archive_sha256"]
                   and export["scope"] == scope == summary["scope"] and
                   export["key"] == registered["attempt_id"] == summary["attempt"] and
                   summary["generator"] == key[1] and summary["variant"] == key[0]
                   and summary["stage"] == "calibration"
                   and summary["total_planned"] == 4*1024 and receipt["attempt"] == registered
                   and receipt["status"] == "completed" and receipt["host_qdisc_unchanged"] is True
                   and receipt["registration_sha256"] == seal["registration_sha256"],
                   "short replay disagrees with the verified export or registered cell")
        plain.need(plain.file_sha(analysis) == row["analysis_sha256"] and report["qualification"] is False
                   and journal["journal_removed"] is True
                   and journal["transfer_manifest_sha256"] == transfer["manifest_sha256"]
                   and journal["scope"] == scope and journal["attempt_id"] == registered["attempt_id"]
                   and journal["session"] == transfer["session"] == export["session"] == plan["build"]["session"]
                   and report["observer"]["summary_sha256"] == plain.file_sha(summary_path)
                   and report["observer"]["technical_reasons"] == summary["technical_reasons"],
                   "calibration replay receipt differs")
        admitted = report["status"] == "verified" and not report["observer"]["technical_reasons"]
        plain.need(row["admitted"] is admitted is True, "observer calibration had a technical stop")
        eligible.add(key)
        storage = report["storage"]
        peaks["raw"] = max(peaks["raw"], sum(item["bytes"] for item in export["files"].values()))
        peaks["ext4"] = max(peaks["ext4"], storage["maximum_ext4_consumed_bytes"])
        peaks["tmpfs"] = max(peaks["tmpfs"], storage["retained_tmpfs_allocated_bytes"])
    # Full measurements issue 24 times as many measured GETs. Ensure the
    # forecast covers expansion and the separate working copy in the reader.
    plain.need(proof["budget"]["local_peak_bytes"] // 3 >= 24*peaks["raw"] and
               proof["budget"]["ext4_peak_bytes"] >= 24*peaks["ext4"] and
               proof["tmpfs_forecast_per_run"] >= 24*peaks["tmpfs"],
               "full observer forecast does not cover the short calibration projection")
    return eligible, proof


def prepare(work, args):
    paths = {field: checked_path(work, getattr(args, field)) for field in ("plain_admission", "overlay_receipt")}
    build = build_proof(work, args.build, paths["overlay_receipt"])
    allowed = verify_plain_admission(work, paths["plain_admission"], build)
    admission_sha = plain.file_sha(paths["plain_admission"])
    if args.phase == "observation":
        plain.need(args.calibration_admission is not None, "full profile requires observer calibration admission")
        paths["calibration_admission"] = checked_path(work, args.calibration_admission)
        allowed, proof = calibration_receipts(work, paths["calibration_admission"], build, admission_sha, allowed)
        budget, scratch = proof["budget"], proof["tmpfs_forecast_per_run"]
    else:
        plain.need(args.calibration_admission is None, "calibration has no prior observer admission")
        budget, scratch = CALIBRATION_BUDGET, 1024*MIB
    if args.phase == "observation":
        from profile_pair import prepare_paired
        return prepare_paired(work, args, build, paths, allowed, budget, scratch)
    expected = roster(args.scope, build["build_receipt_sha256"], args.phase, allowed)
    plain.need(expected, "no instrumented pairs admitted")
    profile = dict(schema_version=PROFILE_SCHEMA, qualified=False, scope=args.scope,
                   phase=args.phase, label=args.build, attempts=expected, budget=budget,
                   tmpfs_forecast_per_run=scratch, plain_admission_sha256=admission_sha,
                   inputs={key: dict(path=path.relative_to(work).as_posix(), sha256=plain.file_sha(path))
                           for key, path in paths.items()}, **build)
    runner = profile_runner(work, args.scope, profile)
    if args.offline:
        return profile
    out = work/args.scope
    plain.need(not out.exists(), "profile scope already exists")
    try:
        runner.prepare(work, args.scope, args.build, args.phase, paths.get("calibration_admission"))
    finally:
        if out.is_dir():
            plain.save(out/"profile.json", profile)
    return profile


def run(work, scope, start, stop):
    if (work/scope/"pair-plan.json").is_file():
        from profile_pair import run_paired
        return run_paired(work, scope, start, stop)
    profile = plain.read(work/scope/"profile.json")
    plain.need(profile["schema_version"] == PROFILE_SCHEMA and profile["scope"] == scope
               and profile["qualified"] is False and profile["phase"] == "calibration",
               "use the enclosing profile pair scope for full observation")
    for key, record in profile["inputs"].items():
        path = checked_path(work, Path(record["path"]))
        plain.need(plain.file_sha(path) == record["sha256"], "observer profile input drift: " + key)
    build = build_proof(work, profile["label"], work/profile["inputs"]["overlay_receipt"]["path"])
    plain.need(all(profile[key] == value for key, value in build.items()), "profile build drift")
    return profile_runner(work, scope, profile).launch(work, scope, start, stop)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True)
    parser.add_argument("--work", type=Path, default=plain.DEFAULT)
    commands = parser.add_subparsers(dest="action", required=True)
    first = commands.add_parser("prepare")
    first.add_argument("--build", default="instrument-01")
    first.add_argument("--phase", choices=("calibration", "observation"), required=True)
    first.add_argument("--plain-admission", type=Path, required=True)
    first.add_argument("--overlay-receipt", type=Path, required=True)
    first.add_argument("--calibration-admission", type=Path)
    first.add_argument("--offline", action="store_true", help="validate inputs without contacting the fixture host")
    second = commands.add_parser("run")
    second.add_argument("first", type=int)
    second.add_argument("last", type=int)
    args = parser.parse_args()
    work = args.work.resolve(strict=True)
    plain.need(__debug__ and plain.parent.ID.fullmatch(args.scope), "invalid diagnostic scope")
    if args.action == "prepare":
        profile = prepare(work, args)
        if args.offline:
            sys.stdout.buffer.write(plain.json_bytes(profile))
        return 0
    return run(work, args.scope, args.first, args.last)


if __name__ == "__main__":
    raise SystemExit(main())
