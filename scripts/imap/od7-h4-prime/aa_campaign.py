"""Register and execute four independent plain A/A pairs for each admitted H4′ cell."""

import argparse
from pathlib import Path
import sys

import analyse
import campaign as c
import decision
import profile_campaign as profile
import profile_pair


HERE = Path(__file__).resolve().parent
DECISIONS = c.PROTOCOL.with_name("DECISIONS.md")
CELLS = [(p, g) for p in "ABCDE" for g in decision.MODES]
MIB = 1024**2
PLAIN_LABEL = "plain-01"
STATUS_UNISSUED = "unissued"


def pair_key(spec):
    return spec["quickack_variant"], spec["arm_a"]["generator"]


def present(path):
    return path.exists() or path.is_symlink()


def bound_attempt(folder, spec, registration_sha256, session, report):
    c.need(not present(folder/"failure.log"), "earlier technical stop has a retained failure log")
    c.need(not present(folder/"unissued.json"), "attempt has conflicting unissued and issued dispositions")
    receipt = c.read(folder/"attempt-receipt.json")
    copied_receipt = c.read(folder/"archive/data/attempt-receipt.json")
    transfer = c.read(folder/"archive/verified-transfer.json")
    export_path = folder/"archive/data/export-receipt.json"
    export = c.read(export_path)
    journal = c.read(folder/"journal/journal-disposal.json")
    attempt, scope = spec["attempt_id"], spec["scope"]
    export_sha = c.file_sha(export_path)
    c.need(receipt == copied_receipt and receipt["attempt"] == spec and receipt["scope"] == scope
           and receipt["build_receipt_sha256"] == spec["build_receipt_sha256"]
           and receipt["registration_sha256"] == registration_sha256
           and receipt["host_qdisc_unchanged"] is True and receipt["status"] == "completed",
           "retained attempt does not match the registration")
    identity = dict(key=attempt, area="attempts", scope=scope, session=session)
    c.need(all(transfer[k] == export[k] == value for k,value in identity.items())
           and export["schema_version"] == 1 and transfer["files_checked"] == len(export["files"])
           and transfer["manifest_sha256"] == export_sha
           and transfer["archive_sha256"] == c.file_sha(folder/"archive/evidence.tar.gz")
           and export["files"]["attempt-receipt.json"]["sha256"] == c.file_sha(folder/"attempt-receipt.json")
           == c.file_sha(folder/"archive/data/attempt-receipt.json"),
           "retained transfer does not match the attempt and session")
    c.need(journal["attempt_id"] == attempt and journal["scope"] == scope and journal["session"] == session
           and journal["journal_removed"] is True and journal["transfer_manifest_sha256"] == export_sha,
           "retained journal disposal does not match the transfer")
    c.need(report["attempt_id"] == attempt and report["execution_scope"] == scope
           and report["export_manifest_sha256"] == export_sha and report["qualification"] is False
           and report["manifest_sha256"] == export["files"]["evidence/manifest.json"]["sha256"]
           and report["started_utc"] == receipt["started_utc"] and report["finished_utc"] == receipt["finished_utc"],
           "analysis belongs to a different attempt, scope or archive")
    return transfer


def source_records(work, scope):
    folder, plan, reg, seal = c.checked_plan(work, scope)
    build, source, build_sha = c.check.verify_build(work/f"transfer-{PLAIN_LABEL}/data")
    lock_path = work/"frozen-analysis/lock.json"
    lock = c.read(lock_path)
    c.need(plan["phase"] == "observation" and len(reg["attempts"]) == 20
           and build == plan["build"] and build["session"] == (work/"session.txt").read_text().strip()
           and not source.get("diagnostic")
           and [spec["build_receipt_sha256"] for spec in reg["attempts"]] == [build_sha]*20
           and lock["sha256"] == c.file_sha(Path(analyse.__file__))
           and lock["registration"] == seal["registration_sha256"]
           and lock["protocol"] == reg["protocol_sha256"], "observation scope or analysis binding differs")
    rows, evidence = [], []
    for spec in reg["attempts"]:
        out = folder/"attempts"/spec["attempt_id"]
        report = c.read(out/"analysis.json")
        transfer = bound_attempt(out, spec, seal["registration_sha256"], build["session"], report)
        seal_path = out/"archive/data/export-receipt.json"
        journal_path = out/"journal/journal-disposal.json"
        c.need(report["status"] in ("verified", "not_admitted"), "original observation lacks a disposition")
        raw = analyse.summarize(out, spec)
        raw["gate"] = decision.gate(raw)
        rows.append(raw)
        evidence.append(dict(attempt=spec["attempt_id"], policy=spec["quickack_variant"],
                             generator=spec["arm_a"]["generator"], analysis_sha256=raw["analysis_sha256"],
                             archive_sha256=raw["archive_sha256"], export_sha256=transfer["manifest_sha256"],
                             journal_sha256=c.file_sha(journal_path), gate=raw["gate"],
                             storage=raw["storage"],
                             raw_export_bytes=sum(entry["bytes"] for entry in c.read(seal_path)["files"].values())))
    decisions = decision.reduce_scope(rows)
    full = dict(scope=scope, protocol_sha256=lock["protocol"],
                registration_sha256=lock["registration"], build_receipt_sha256=build_sha,
                qualification=False, observed=len(rows), rows=rows, decisions=decisions)
    pins = dict(scope=scope, registration_sha256=seal["registration_sha256"],
                seal_sha256=c.file_sha(folder/"seal.json"), frozen_analysis_sha256=c.file_sha(lock_path),
                build_receipt_sha256=build_sha, source_lock_sha256=build["source_lock_sha256"],
                budget=plan["budget"], rows=evidence)
    return pins, full


def check_pins(work, entries):
    for record in entries:
        path = profile.checked_path(work, Path(record["path"]))
        c.need(c.file_sha(path) == record["sha256"], "supporting diagnostic evidence changed")
    return entries


def incident_attempt(work, receipt, source):
    binding = receipt["instrumented"]
    scope = binding["scope"]
    c.need(c.parent.ID.fullmatch(scope), "invalid instrumented incident scope")
    out = work/scope
    settings = c.read(profile.checked_path(work, out/"profile.json"))
    c.need(settings["scope"] == scope and settings["qualified"] is False
           and settings.get("profile", "instrumented") == "instrumented"
           and settings["phase"] in ("calibration", "observation"),
           "incident does not name an instrumented diagnostic registration")
    overlay_path = profile.checked_path(work, Path(settings["inputs"]["overlay_receipt"]["path"]))
    build = profile.build_proof(work, settings["label"], overlay_path)
    c.need(all(settings[key] == build[key] == binding[key] for key in
               ("build_receipt_sha256", "source_lock_sha256", "overlay_sha256"))
           and build["plain_build_receipt_sha256"] == source["build_receipt_sha256"],
           "incident does not use the active instrumented build and overlay")
    plain_input = profile.checked_path(work, Path(settings["inputs"]["plain_admission"]["path"]))
    plain_admission = c.read(plain_input)
    c.need(c.file_sha(plain_input) == settings["plain_admission_sha256"]
           and plain_admission["scope"] == source["scope"]
           and plain_admission["registration_sha256"] == source["registration_sha256"],
           "instrumented incident refers to other original observations")
    engine = profile.profile_runner(work, scope, settings)
    _, plan, registration, seal = engine.checked_plan(work, scope)
    c.need(binding["registration_sha256"] == seal["registration_sha256"]
           and seal["registration_sha256"] == c.file_sha(out/"registration.json"),
           "instrumented incident registration changed")
    for candidate in work.glob("*/profile.json"):
        if candidate.parent == out or not (candidate.parent/"seal.json").is_file():
            continue
        other = c.read(candidate)
        if other.get("profile", "instrumented") == "instrumented" and (
                other.get("plain_admission_sha256") == settings["plain_admission_sha256"]):
            newer = c.read(candidate.parent/"plan.json")
            c.need(c.check.utc_stamp(newer["registered_utc"]) <= c.check.utc_stamp(plan["registered_utc"]),
                   "instrumented incident is superseded by a newer registration")
    attempt = binding["attempt_id"]
    matches = [spec for spec in registration["attempts"] if spec["attempt_id"] == attempt]
    c.need(len(matches) == 1, "incident attempt is not in the live instrumented registration")
    spec, = matches
    folder = out/"attempts"/attempt
    execution_path = profile.checked_path(work, folder/"attempt-receipt.json")
    execution = c.read(execution_path)
    c.need(execution["attempt"] == spec and execution["scope"] == scope
           and execution["build_receipt_sha256"] == binding["build_receipt_sha256"]
           and execution["registration_sha256"] == binding["registration_sha256"]
           and c.file_sha(execution_path) == binding["receipt_sha256"],
           "instrumented incident attempt receipt differs")
    failure = binding["failure"]
    failed_path = profile.checked_path(work, Path(failure["path"]))
    failure_record = c.read(failed_path) if failed_path.suffix == ".json" else {}
    c.need(c.file_sha(failed_path) == failure["sha256"]
           and any(x["path"] == failure["path"] and x["sha256"] == failure["sha256"] for x in receipt["evidence"]),
           "instrumented incident proof does not bind the failure evidence")
    reason = failure["reason"]
    if failed_path == execution_path:
        recorded = execution["stop_reason"]
        exit_code = execution.get("exit_code")
        if recorded is None and type(exit_code) is int and exit_code != 0:
            recorded = f"exit_code={exit_code}"
        c.need(execution["status"] == "failed" and recorded == reason,
               "registered instrumented attempt did not fail as stated")
    elif failed_path == folder/"observer-replay/failure.json":
        c.need(execution["status"] == "completed" and not present(folder/"analysis.json")
               and failure_record["scope"] == scope and failure_record["attempt"] == attempt
               and failure_record["technical_stop"] == reason and present(folder/"failure.log"),
               "observer replay technical stop does not match the attempt")
    elif failed_path == folder/"analysis.json":
        bound_attempt(folder, spec, binding["registration_sha256"], plan["build"]["session"], failure_record)
        observer = failure_record["observer"]
        c.need(failure_record["status"] == "not_admitted" and observer["stop_class"] == "technical"
               and reason in observer["technical_reasons"] + failure_record.get("prime_stops", []),
               "analysis does not record the declared instrumented technical stop")
    else:
        raise ValueError("common incident requires a retained failure receipt from the registered instrumented attempt")
    c.need(isinstance(reason, str) and reason.strip(), "instrumented incident has no recorded failure reason")
    return binding


def incident_proof(work, path, source):
    receipt = c.read(path)
    c.need(receipt["schema_version"] == 1 and receipt["kind"] == "observer_common_technical_stop"
           and receipt["protocol_sha256"] == c.compose.PROTOCOL and receipt["qualified"] is False
           and receipt["plain_scope"] == source["scope"]
           and receipt["plain_registration_sha256"] == source["registration_sha256"]
           and receipt["affected"] == "all_instrumented"
           and isinstance(receipt["reason"], str) and receipt["reason"].strip(),
           "common observer stop is not bound to the approved campaign")
    evidence, reviews = check_pins(work, receipt["evidence"]), check_pins(work, receipt["reviews"])
    c.need(evidence and len({e["path"] for e in evidence+reviews}) == len(evidence)+len(reviews)
           and sorted(e["role"] for e in reviews) == ["architect", "reviewer"],
           "common observer stop needs retained evidence and both reviews")
    binding = incident_attempt(work, receipt, source)
    diagnosis = c.digest(c.json_bytes({k:v for k,v in receipt.items() if k != "reviews"}))
    for pin in reviews:
        review = c.read(profile.checked_path(work, Path(pin["path"])))
        c.need(review == dict(schema_version=1, role=pin["role"], qualified=False,
                              decision="confirmed_common_instrumented_technical_stop", diagnosis_sha256=diagnosis,
                              scope=binding["scope"], attempt_id=binding["attempt_id"]),
               "common observer stop review is not an independent decision about the same failed attempt")
    return dict(kind=receipt["kind"], path=path.relative_to(work).as_posix(), sha256=c.file_sha(path))


def validate_profile_row(work, spec):
    folder = profile_pair.output_for(work, spec)
    report = c.read(folder/"analysis.json")
    out = work/spec["scope"]
    session = c.read(out/"plan.json")["build"]["session"]
    transfer = bound_attempt(folder, spec, c.read(out/"seal.json")["registration_sha256"], session, report)
    c.need(report["status"] == "verified" and not report.get("prime_stops"),
           "profile row lacks accepted, transfer-bound evidence")
    baseline = dict(report)
    c.need(profile.full_marker_admission(baseline, spec, folder)["status"] == "verified"
           and baseline["marker_admission"] == report["marker_admission"], "profile marker gate differs")
    if spec["profile"] == "instrumented":
        summary_path = folder/"observer-replay/summary.json"
        summary = c.read(summary_path)
        observer = report["observer"]
        c.need(observer["technical_reasons"] == summary["technical_reasons"] == []
               and observer["summary_sha256"] == c.file_sha(summary_path)
               and observer["clock_sha256"] == c.file_sha(folder/"observer-clock-replay.json")
               and observer["export_sha256"] == summary["export_sha256"] == transfer["manifest_sha256"]
               and summary["scope"] == spec["scope"] and summary["attempt"] == spec["attempt_id"]
               and summary["generator"] == spec["arm_a"]["generator"] and summary["variant"] == spec["quickack_variant"]
               and summary["stage"] == "observation"
               and summary["total_planned"] == 8*12288, "observer profile summary differs")
    return dict(attempt=spec["attempt_id"], scope=spec["scope"], analysis_sha256=c.file_sha(folder/"analysis.json"),
                archive_sha256=transfer["archive_sha256"], export_sha256=transfer["manifest_sha256"],
                journal_sha256=c.file_sha(folder/"journal/journal-disposal.json"))


def profile_evidence(work, scope, plain_full, selected):
    c.need(c.parent.ID.fullmatch(scope), "invalid observation profile scope")
    if scope == "paired-02":
        import continuation
        return continuation.evidence(work, plain_full, selected, validate_profile_row)
    parent, plan, seal, regs = profile_pair.open_paired(work, scope)
    consent = profile.checked_path(work, Path(plan["inputs"]["plain_admission"]["path"]))
    c.need(c.read(consent) == decision.admission(plain_full), "profile admission is from other observations")
    profile_pair.read_history(work, parent, plan, regs, len(plan["rows"]))
    found = {key: [] for key in selected}
    for idx, row in enumerate(plan["rows"]):
        key = pair_key(row["P"])
        c.need(key in found, "a withheld cell was issued to the observer")
        outcome_path = parent/"pairs"/f"{idx:03}"/"outcome.json"
        outcome = c.read(outcome_path)
        record = dict(index=idx, replicate=row["P"]["replicate"], status=outcome["status"],
                      outcome_sha256=c.file_sha(outcome_path))
        if outcome["status"] == "observed":
            record["rows"] = {letter:validate_profile_row(work, regs[letter][idx]) for letter in "PI"}
        found[key].append(record)
    for records in found.values():
        c.need([r["replicate"] for r in records] == [1, 2],
               "an originally admitted observer cell is missing its two fresh dispositions")
    return found, dict(kind="fresh_profile_pairs", scope=scope, seal_sha256=c.file_sha(parent/"pair-seal.json"),
                       plan_sha256=seal["plan_sha256"])


def cell_decisions(original, fresh, unavailable_reason):
    rows = []
    for key in CELLS:
        policy, generator = key
        observations = [row for row in original["rows"] if (row["policy"], row["mode"]) == key]
        c.need(len(observations) == 2 and
               [row["id"] for row in observations] == [f"observation-{policy.lower()}-{generator}-{rep}" for rep in (1, 2)],
               "each A/A cell requires both original observation dispositions")
        original_pass = all(r["gate"]["passed"] for r in observations)
        evidence = fresh.get(key, [])
        if not original_pass:
            accepted, reason = False, "original_observer_gate_failed"
            c.need(not evidence, "withheld original cell has fresh profile evidence")
        elif policy == "A":
            accepted, reason = True, None
        elif unavailable_reason:
            accepted, reason = False, unavailable_reason
        else:
            accepted = [item["status"] for item in evidence] == ["observed", "observed"]
            reason = None if accepted else ("profile_pair_not_admitted" if evidence else "profile_cell_withheld")
        rows.append(dict(policy=policy, generator=generator, admitted=accepted, reason=reason,
                         original_attempts=[dict(id=r["id"], analysis_sha256=r["analysis_sha256"],
                                                 stops=r["gate"]["stops"]) for r in observations],
                         profile_pairs=evidence))
    return rows


def make_admission(work, plain_scope="obs-01", profile_scope=None, profile_incident=None):
    c.need(not (profile_scope and profile_incident), "choose profile observations or a documented common stop")
    source, original = source_records(work, plain_scope)
    selected = {(r["policy"], r["mode"]) for r in original["decisions"] if r["observer_next"]}
    fresh, issue = {}, None
    if profile_scope:
        fresh, observer = profile_evidence(work, profile_scope, original, selected)
    elif profile_incident:
        observer = incident_proof(work, profile.checked_path(work, Path(profile_incident)), source)
        issue = "common_observer_technical_stop"
    else:
        c.need(not selected, "eligible observer cells need their two profile dispositions or a documented common technical stop")
        observer = dict(kind="not_required")
    rows = cell_decisions(original, fresh, issue)
    return dict(schema_version=1, plain=source, observer=observer, rows=rows,
                protocol_sha256=c.compose.PROTOCOL, decisions_sha256=c.file_sha(DECISIONS), qualification=False)


def round_up(value):
    return (value+MIB-1)//MIB*MIB


def forecasts(admission):
    selected = {(r["policy"], r["generator"]) for r in admission["rows"] if r["admitted"]}
    rows = [r for r in admission["plain"]["rows"] if (r["policy"], r["generator"]) in selected]
    if not rows:
        return None
    before = admission["plain"]["budget"]
    ext4 = max(r["storage"]["maximum_ext4_consumed_bytes"] for r in rows)
    tmpfs = max(r["storage"]["retained_tmpfs_allocated_bytes"] for r in rows)
    raw = max(r["raw_export_bytes"] for r in rows)
    # The A/A shape equals a full observation and records fewer streams. Keep
    # twice the measured peak and capacity for a transfer, extraction, and replay.
    budget = before | dict(ext4_peak_bytes=max(before["ext4_peak_bytes"], round_up(2*ext4)),
                           local_peak_bytes=max(before["local_peak_bytes"], round_up(6*raw)))
    c.parent.validate_budget(budget)
    return dict(budget=budget, original_attempts=[r["attempt"] for r in rows], measured_ext4_peak=ext4,
                measured_tmpfs_retention=tmpfs, measured_raw_export_peak=raw,
                tmpfs_forecast_per_run=round_up(2*tmpfs),
                local_reserved_bytes=c.parent.LOCAL_FLOOR,
                persistent_reserved_bytes=c.parent.FLOOR, tmpfs_reserved_bytes=c.parent.SCRATCH_FLOOR)


def aa_roster(scope, admission):
    rows = {(r["policy"], r["generator"]):r for r in admission["rows"]}
    c.need(set(rows) == set(CELLS) and len(admission["rows"]) == len(CELLS), "A/A needs ten cell decisions")
    outline, scheduled = [], []
    for spec in c.roster(scope, admission["plain"]["build_receipt_sha256"], "aa"):
        row = rows[pair_key(spec)]
        c.need(type(row["admitted"]) is bool and spec["arm_a"] == spec["arm_b"]
               and spec["arm_a"]["marked"] is False, "invalid A/A cell or arms")
        if row["admitted"]:
            outline.append(dict(original=spec, registration_slot=len(scheduled), disposition="selected", reason=None))
            scheduled.append(dict(spec, slot=len(scheduled)))
        else:
            c.need(row["reason"], "withheld A/A position needs a reason")
            outline.append(dict(original=spec, registration_slot=None, disposition="withheld", reason=row["reason"]))
    return outline, scheduled


class AACompose:
    PROTOCOL = c.compose.PROTOCOL

    def __init__(self, scope, attempts, forecast):
        # Use the same key order before registration and during replay.
        attempts = c.load(c.json_bytes(attempts))
        forecast = c.load(c.json_bytes(forecast))
        source = c.compose.compose().decode("utf-8")

        def patch(before, after):
            nonlocal source
            c.need(source.count(before) == 1, f"A/A controller anchor changed: {before!r}")
            source = source.replace(before, after)

        anchor = 'def prime_inputs(spec, scope, build):'
        guard = (f"AA_SCOPE = {scope!r}\nAA_ATTEMPTS = {attempts!r}\n"
                 f"AA_BUDGET = {forecast['budget']!r}\nAA_SCRATCH = {forecast['tmpfs_forecast_per_run']!r}\n\n"
                 + anchor + '\n'
                 '    need(scope == AA_SCOPE and spec["stage"] == "aa" and spec["kind"] == "owner_get"\n'
                 '         and {k:v for k,v in spec.items() if k != "reference_sha256"} in AA_ATTEMPTS,\n'
                 '         "A/A row differs from the frozen roster")')
        patch(anchor, guard)
        patch('    rows = request["attempts"]\n',
              '    rows = request["attempts"]\n'
              '    need(request["scope"] == AA_SCOPE and request["budget"] == AA_BUDGET\n'
              '         and rows == AA_ATTEMPTS, "wrong A/A registration roster or storage budget")\n')
        patch('shutil.disk_usage(root).free >= SCRATCH_FLOOR, "insufficient protected storage to start"',
              'shutil.disk_usage(root).free >= SCRATCH_FLOOR + AA_SCRATCH, "insufficient protected storage to start"')
        patch('    post = False\n    with (stage / "resources.jsonl")',
              '    post = False\n    scratch_before = shutil.disk_usage(stage).free\n'
              '    with (stage / "resources.jsonl")')
        patch('                    current_stop = disk_stop(snapshot, baseline, budget)',
              '                    current_stop = disk_stop(snapshot, baseline, budget)\n'
              '                    if scratch_before - snapshot["tmpfs_free_bytes"] > AA_SCRATCH:\n'
              '                        current_stop = current_stop or "A/A tmpfs forecast exceeded"')
        patch('    create_file(stage / "storage-final.json", json_bytes(storage))',
              '    if storage["retained_tmpfs_allocated_bytes"] > AA_SCRATCH:\n'
              '        reason = reason or "A/A tmpfs forecast exceeded after drain"\n'
              '    create_file(stage / "storage-final.json", json_bytes(storage))')
        compile(source, "controller.py", "exec")
        self.content = source.encode("utf-8")

    def compose(self):
        return self.content


def six_checks(report):
    results = report["six_p99"]
    populations = {"all", "follower_slot_0", "follower_slot_1"}
    clocks = {"reply_from_schedule", "reply_from_sdk"}
    c.need(set(results) == populations, "A/A must include all six nearest-rank p99")
    passed = {}
    for population, cell in results.items():
        c.need(set(cell) == clocks, "A/A p99 clocks differ")
        for clock, row in cell.items():
            a, b = row["a_p99_ns"], row["b_p99_ns"]
            n = row["count_per_arm"]
            c.need(type(a) is type(b) is type(n) is int and n ==
                   {"all": 49152, "follower_slot_0": 16500, "follower_slot_1": 16324}[population],
                   "A/A populations do not match the fixed owner map")
            ok = a > 0 and 20*abs(b-a) <= a
            c.need(row["within_5_percent"] is ok, "independent A/A reader disagrees")
            passed[population+"/"+clock] = ok
    return passed


def slope_checks(folder, spec):
    if pair_key(spec) not in (("C", "linux"), ("E", "linux")):
        return None
    raw = profile.fitted_slopes(folder/"archive/data/evidence", spec)
    slopes = {}
    for arm in "AB":
        slopes[arm] = {}
        for sample, count in (("all", 49152), ("tail", 491)):
            fit = raw[arm][sample]
            value = fit["slope_us"]
            c.need(fit["total"] == count == fit["finite"] + fit["terminal"], "A/A regression sample size differs")
            passed = value is not None and abs(value) <= 500000 / c.check.RATE
            c.need(fit["within_half_period"] is passed, "A/A regression conclusion differs")
            slopes[arm][sample] = passed
    return dict(raw=raw, checks=slopes, passed=all(v for arm in slopes.values() for v in arm.values()))


def audit(work, out, build, spec, folder):
    report = c.audit(work, out, build, spec, folder)
    if report["status"] not in ("verified", "not_admitted"):
        raise ValueError("A/A native fixture did not provide a complete paired result")
    checks = six_checks(report)
    p99 = all(checks.values())
    technical = bool(report.get("prime_stops"))
    c.need((report["status"] == "verified") is (p99 and not technical),
           "A/A verdict differs from the six replayed metrics or timing check")
    slopes = slope_checks(folder, spec)
    slope_passed = slopes is None or slopes["passed"]
    report["aa_checks"] = checks
    report["aa_p99_passed"] = p99
    report["aa_schedule_slopes"] = slopes
    report["aa_stop_reasons"] = (["timing_rate"] if technical else []) + (
        ["six_p99"] if not p99 else []) + (["schedule_slopes"] if not slope_passed else [])
    if report["aa_stop_reasons"]:
        report["status"] = "not_admitted"
        report["observer"] = dict(stop_class="technical" if technical else "pair")
    c.save(folder/"aa-analysis-seal.json", analysis_seal(
        folder, spec, c.read(out/"seal.json")["registration_sha256"], build["session"],
        c.digest(c.json_bytes(report)), report["export_manifest_sha256"]))
    return report


def analysis_seal(folder, item, registration_sha256, session, analysis_sha256, export_sha256):
    return dict(attempt=item["attempt_id"], scope=item["scope"], session=session,
                registration_sha256=registration_sha256, analysis_sha256=analysis_sha256,
                export_manifest_sha256=export_sha256, receipt_sha256=c.file_sha(folder/"attempt-receipt.json"),
                qualification=False)


def checked_attempt(out, item, seal, session, resume=False):
    folder = out/"attempts"/item["attempt_id"]
    c.need(not present(folder/"failure.log"), "earlier technical stop has a retained failure log")
    report = c.read(folder/"analysis.json")
    transfer = bound_attempt(folder, item, seal["registration_sha256"], session, report)
    c.need(c.read(folder/"aa-analysis-seal.json") == analysis_seal(
        folder, item, seal["registration_sha256"], session, c.file_sha(folder/"analysis.json"),
        transfer["manifest_sha256"]), "saved A/A analysis SHA-256 differs")
    if resume:
        c.need(not report.get("prime_stops"), "earlier A/A technical stop")
    flags = six_checks(report)
    p99 = all(flags.values())
    slopes = slope_checks(folder, item)
    slope_passed = slopes is None or slopes["passed"]
    reasons = (["timing_rate"] if report.get("prime_stops") else []) + (
        ["six_p99"] if not p99 else []) + (["schedule_slopes"] if not slope_passed else [])
    c.need(report["qualification"] is False and flags == report["aa_checks"]
           and p99 is report["aa_p99_passed"] and slopes == report["aa_schedule_slopes"]
           and reasons == report["aa_stop_reasons"], "A/A independent checks changed")
    c.need(report["status"] in ("verified", "not_admitted")
           and (report["status"] == "verified") is (p99 and slope_passed and not report.get("prime_stops")),
           "A/A disposition differs")
    return report, flags


def prior_stops(out, earlier):
    blocked = {}
    seal = c.read(out/"seal.json")
    session = c.read(out/"plan.json")["build"]["session"]
    for item in earlier:
        folder = out/"attempts"/item["attempt_id"]
        c.need(not present(folder/"failure.log"), "earlier technical stop has a retained failure log")
        key = pair_key(item)
        if key in blocked:
            c.need(not any(present(folder/name) for name in
                           ("analysis.json", "attempt-receipt.json", "aa-analysis-seal.json", "passport.json",
                            "archive", "journal", "launch")) and
                   c.read(folder/"unissued.json") ==
                   dict(attempt=item, reason=blocked[key], qualification=False), "dependent A/A disposition changed")
            continue
        report, _ = checked_attempt(out, item, seal, session, resume=True)
        if report["status"] != "verified":
            c.need(report["status"] == "not_admitted" and report["observer"].get("stop_class") == "pair",
                   "earlier A/A technical stop")
            blocked[key] = item["attempt_id"]
    return blocked


def runner(work, spec):
    scope = spec["scope"]
    budget = spec["forecast"]["budget"]
    inner = dict(scope=scope, profile="plain", phase="aa", attempts=spec["attempts"], budget=budget,
                 build_receipt_sha256=spec["build_receipt_sha256"])
    module = profile.profile_runner(work, scope, inner, prior_stops)
    module.compose = AACompose(scope, spec["attempts"], spec["forecast"])
    module.audit = audit
    module.anchors = lambda path: c.anchors(path) | {
        "aa_campaign.py":c.file_sha(Path(__file__)), "profile_campaign.py":c.file_sha(Path(profile.__file__)),
        "continuation.py":c.file_sha(HERE/"continuation.py"),
        "decision.py":c.file_sha(Path(decision.__file__)), "analyse.py":c.file_sha(Path(analyse.__file__)),
        "DECISIONS.md":c.file_sha(DECISIONS),
        "aa-plan.json":c.digest(c.json_bytes(spec)),
    }
    return module


def verify_admission(work, path):
    declared = c.read(path)
    observer = declared["observer"]
    expected = make_admission(work, declared["plain"]["scope"],
                              profile_scope=observer.get("scope") if observer["kind"] == "fresh_profile_pairs" else None,
                              profile_incident=observer.get("path") if observer["kind"] == "observer_common_technical_stop" else None)
    c.need(declared == expected, "A/A admission differs from the ten independently recomputed decisions")
    return expected


def prepare(work, scope, admission_path, offline=False):
    admission_path = profile.checked_path(work, admission_path)
    admission = verify_admission(work, admission_path)
    outline, selected = aa_roster(scope, admission)
    forecast = forecasts(admission)
    spec = dict(schema_version=1, scope=scope, qualification=False, outline=outline, attempts=selected,
                admission=dict(path=admission_path.relative_to(work).as_posix(), sha256=c.file_sha(admission_path)),
                build_receipt_sha256=admission["plain"]["build_receipt_sha256"], forecast=forecast)
    if offline:
        if selected:
            runner(work, spec)
        return spec
    out = work/scope
    c.need(not out.exists(), "A/A scope already exists")
    if not selected:
        out.mkdir()
        c.save(out/"aa-plan.json", spec)
        return spec
    engine = runner(work, spec)
    try:
        engine.prepare(work, scope, PLAIN_LABEL, "aa", None)
    finally:
        if out.is_dir():
            c.save(out/"aa-plan.json", spec)
    return spec


def run(work, scope, start, stop):
    out = work/scope
    spec = c.read(out/"aa-plan.json")
    c.need(spec["scope"] == scope and spec["schema_version"] == 1 and spec["qualification"] is False,
           "wrong A/A scope")
    admission_path = profile.checked_path(work, Path(spec["admission"]["path"]))
    admission = c.read(admission_path)
    build, source, digest = c.check.verify_build(work/f"transfer-{PLAIN_LABEL}/data")
    c.need(c.file_sha(admission_path) == spec["admission"]["sha256"]
           and c.file_sha(DECISIONS) == admission["decisions_sha256"]
           and build["source_lock_sha256"] == admission["plain"]["source_lock_sha256"]
           and build["session"] == (work/"session.txt").read_text().strip() and not source.get("diagnostic")
           and digest == spec["build_receipt_sha256"] == admission["plain"]["build_receipt_sha256"],
           "A/A admission, method or original build changed")
    outline, selected = aa_roster(scope, admission)
    c.need(spec["outline"] == outline and spec["attempts"] == selected and spec["forecast"] == forecasts(admission)
           and 0 <= start <= stop < len(selected), "A/A roster, forecast or interval changed")
    return runner(work, spec).launch(work, scope, start, stop)


def results(work, scope):
    out = work/scope
    plan = c.read(out/"aa-plan.json")
    c.need(plan["scope"] == scope and plan["qualification"] is False, "wrong A/A plan")
    seal, specs, session = None, {}, None
    if (out/"seal.json").is_file():
        _, sealed_plan, registration, seal = runner(work, plan).checked_plan(work, scope)
        session = sealed_plan["build"]["session"]
        specs = {spec["attempt_id"]: spec for spec in registration["attempts"]}
    states = []
    for row in plan["outline"]:
        spec = row["original"]
        folder = out/"attempts"/spec["attempt_id"]
        p99, slope = None, None
        if row["disposition"] == "withheld":
            state = "withheld"
        elif (folder/"failure.log").is_file():
            state = "technical_stop"
        elif (folder/"unissued.json").is_file():
            c.need(c.read(folder/"unissued.json")["attempt"] == specs[spec["attempt_id"]],
                   "unissued A/A result differs from the registration")
            state = STATUS_UNISSUED
        elif (folder/"analysis.json").is_file() and (folder/"journal/journal-disposal.json").is_file():
            report, _ = checked_attempt(out, specs[spec["attempt_id"]], seal, session)
            state = report["status"]
            if not report.get("prime_stops"):
                p99 = report["aa_p99_passed"]
                if report["aa_schedule_slopes"] is not None:
                    slope = report["aa_schedule_slopes"]["passed"]
            if state == "not_admitted" and report["observer"]["stop_class"] == "technical":
                state = "technical_stop"
        elif (folder/"attempt-receipt.json").is_file():
            state = "pending_disposition"
        else:
            state = "pending"
        states.append(dict(policy=spec["quickack_variant"], generator=spec["arm_a"]["generator"],
                           replicate=spec["replicate"], attempt=spec["attempt_id"], status=state,
                           six_p99_passed=p99, schedule_slopes_passed=slope))
    cells = []
    for policy, generator in CELLS:
        rows = [r for r in states if (r["policy"], r["generator"]) == (policy, generator)]
        cells.append(dict(policy=policy, generator=generator, verified_pairs=sum(r["status"] == "verified" for r in rows),
                          p99_passed_pairs=sum(r["six_p99_passed"] is True for r in rows),
                          schedule_slope_passed_pairs=sum(r["schedule_slopes_passed"] is True for r in rows)
                          if (policy, generator) in (("C","linux"), ("E","linux")) else None,
                          statuses=[r["status"] for r in rows],
                          admitted=len(rows) == 4 and all(r["status"] == "verified" for r in rows)))
    return dict(scope=scope, qualification=False, rows=states, cells=cells)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True, help="fresh A/A scope")
    parser.add_argument("--work", type=Path, default=c.DEFAULT)
    actions = parser.add_subparsers(dest="action", required=True)
    first = actions.add_parser("admission")
    first.add_argument("--plain-scope", default="obs-01")
    proof = first.add_mutually_exclusive_group()
    proof.add_argument("--profile-scope")
    proof.add_argument("--profile-incident", type=Path)
    first.add_argument("--output", type=Path, default=Path("aa-admission.json"))
    second = actions.add_parser("prepare")
    second.add_argument("--admission", type=Path, default=Path("aa-admission.json"))
    second.add_argument("--offline", action="store_true", help="verify the inputs and print the roster without network access")
    third = actions.add_parser("run")
    third.add_argument("first", type=int)
    third.add_argument("last", type=int)
    actions.add_parser("results")
    args = parser.parse_args()
    work = args.work.resolve(strict=True)
    c.need(__debug__ and c.parent.ID.fullmatch(args.scope), "invalid A/A scope")
    if args.action == "admission":
        value = make_admission(work, args.plain_scope, args.profile_scope, args.profile_incident)
        output = work / args.output
        c.need(output.resolve() == output and output.is_relative_to(work), "A/A admission must be retained under work")
        c.save(output, value)
    elif args.action == "prepare":
        spec = prepare(work, args.scope, args.admission, args.offline)
        sys.stdout.buffer.write(c.json_bytes(spec))
    elif args.action == "results":
        sys.stdout.buffer.write(c.json_bytes(results(work, args.scope)))
    else:
        return run(work, args.scope, args.first, args.last)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
