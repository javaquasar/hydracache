"""Register and compare fresh unmarked Linux runs after both policies pass four A/A pairs."""

import argparse
from datetime import timedelta
from pathlib import Path
import sys
import types


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import aa_campaign as aa
import campaign as c
import profile_campaign as profile


STAGE = "policy_comparison"
CONTRASTS = (("A", "B"),)
FOLLOWUP = aa.DECISIONS.with_name("FOLLOWUP.md")
ORDERS = ("ABBABAAB", "BAABABBA")
AASCOPE = "aa-01"
CELLS = ("all", "follower_slot_0", "follower_slot_1")
CLOCKS = ("reply_from_schedule", "reply_from_sdk")


def edit_once(source, before, after):
    c.need(source.count(before) == 1, "comparison integration anchor changed")
    return source.replace(before, after)


def roster(scope, build_sha, contrasts):
    chosen = tuple(tuple(row) for row in contrasts)
    c.need(chosen in ((), CONTRASTS), "FOLLOWUP permits only the Linux A to B contrast")
    arm = dict(generator="linux", marked=False)
    rows = []
    for base, candidate in chosen:
        name = f"{base.lower()}-{candidate.lower()}"
        for replicate, (order, policies) in enumerate(zip(ORDERS, ((base,candidate), (candidate,base))), 1):
            for policy in policies:
                rows.append(dict(schema_version=2, attempt_id=f"pc-{name}-{replicate}-{policy.lower()}",
                                 group=STAGE+"-linux", slot=len(rows), scope=scope, kind="owner_get",
                                 stage=STAGE, order=order, replicate=replicate, operations_per_block=12288,
                                 warmup_operations=1024, protocol_sha256=c.compose.PROTOCOL,
                                 build_receipt_sha256=build_sha, profile="plain", network={"kind":"private_netns"},
                                 control={"pacer_cpu":4}, requires_gates=[], arm_a=dict(arm), arm_b=dict(arm),
                                 quickack_variant=policy, map_sha256=c.MAP))
    return rows


def aa_proof(work):
    out = work/AASCOPE
    plan_path = out/"aa-plan.json"
    c.need(plan_path.is_file(), "policy comparison requires a registered A/A campaign")
    plan = c.read(plan_path)
    admission_path = profile.checked_path(work, Path(plan["admission"]["path"]))
    c.need(plan["scope"] == AASCOPE and plan["admission"]["sha256"] == c.file_sha(admission_path),
           "comparison must use the sealed aa-01 admission")
    admission = aa.verify_admission(work, admission_path)
    c.need(aa.aa_roster(AASCOPE, admission) == (plan["outline"], plan["attempts"])
           and aa.forecasts(admission) == plan["forecast"], "saved A/A roster differs from its admission")
    result = aa.results(work, AASCOPE)
    c.need(result["scope"] == AASCOPE and result["qualification"] is False, "invalid A/A summary")
    c.need(not any(row["status"] == "technical_stop" and row["generator"] == "linux" for row in result["rows"]),
           "A/A has an unresolved Linux technical stop")
    states = {(row["policy"], row["generator"]):row for row in result["cells"]}
    c.need(len(states) == len(result["cells"]) == 10 and set(states) == set(aa.CELLS), "A/A decision coverage differs")
    eligible = set()
    followup_sha = c.file_sha(FOLLOWUP)
    for policy in "AB":
        cell = states[policy, "linux"]
        if cell["admitted"]:
            c.need(cell["verified_pairs"] == cell["p99_passed_pairs"] == 4 and cell["statuses"] == ["verified"]*4,
                   "Linux policy lacks four complete A/A witnesses")
            eligible.add(policy)
    contrasts = [list(pair) for pair in CONTRASTS if all(p in eligible for p in pair)]
    if not contrasts:
        return dict(contrasts=[], followup_sha256=followup_sha, admission_sha256=c.file_sha(admission_path),
                    aa_plan_sha256=c.file_sha(plan_path),
                    aa_results_sha256=c.digest(c.json_bytes(result)), qualification=False)
    used = {p for pair in contrasts for p in pair}
    _, frozen, registration, seal = aa.runner(work, plan).checked_plan(work, AASCOPE)
    build, source, build_sha = c.check.verify_build(work/f"transfer-{aa.PLAIN_LABEL}/data")
    c.need(build == frozen["build"] and not source.get("diagnostic") and
           build_sha == plan["build_receipt_sha256"] == admission["plain"]["build_receipt_sha256"]
           and build["source_lock_sha256"] == admission["plain"]["source_lock_sha256"]
           and build["session"] == (work/"session.txt").read_text().strip(),
           "comparison must use the original plain binaries and session")
    attempts = []
    for spec in registration["attempts"]:
        if spec["quickack_variant"] not in used or spec["arm_a"]["generator"] != "linux":
            continue
        folder = out/"attempts"/spec["attempt_id"]
        report, flags = aa.checked_attempt(out, spec, seal, build["session"], resume=True)
        c.need(report["status"] == "verified" and all(flags.values()), "A/A raw witness does not pass")
        expanded = c.read(folder/"archive/data/export-receipt.json")
        attempts.append(dict(id=spec["attempt_id"], policy=spec["quickack_variant"], replicate=spec["replicate"],
                             analysis_sha256=c.file_sha(folder/"analysis.json"),
                             raw_export_bytes=sum(x["bytes"] for x in expanded["files"].values()),
                             archive_sha256=c.read(folder/"archive/verified-transfer.json")["archive_sha256"],
                             export_sha256=report["export_manifest_sha256"],
                             ledger_seal_sha256=c.file_sha(folder/"aa-analysis-seal.json"),
                             storage=report["storage"]))
    for policy in used:
        c.need([row["replicate"] for row in attempts if row["policy"] == policy] == [1,2,3,4],
               "four distinct registered A/A replicates are required")
    prior = plan["forecast"]["budget"]
    storage = dict(ext4=max(r["storage"]["maximum_ext4_consumed_bytes"] for r in attempts),
                   scratch=max(r["storage"]["retained_tmpfs_allocated_bytes"] for r in attempts),
                   export=max(r["raw_export_bytes"] for r in attempts))
    budget = prior | dict(ext4_peak_bytes=max(prior["ext4_peak_bytes"], aa.round_up(2*storage["ext4"])),
                          local_peak_bytes=max(prior["local_peak_bytes"], aa.round_up(6*storage["export"])))
    c.parent.validate_budget(budget)
    forecast = dict(budget=budget, measured_peaks=storage, tmpfs_forecast_per_run=aa.round_up(2*storage["scratch"]),
                    persistent_reserved_bytes=c.parent.FLOOR, tmpfs_reserved_bytes=c.parent.SCRATCH_FLOOR,
                    local_reserved_bytes=c.parent.LOCAL_FLOOR)
    return dict(contrasts=contrasts, followup_sha256=followup_sha, admission_sha256=c.file_sha(admission_path),
                aa_plan_sha256=c.file_sha(plan_path),
                aa_results_sha256=c.digest(c.json_bytes(result)), aa_registration_sha256=seal["registration_sha256"],
                aa_attempts=attempts, build_receipt_sha256=build_sha, source_lock_sha256=build["source_lock_sha256"],
                forecast=forecast, qualification=False)


class ComparisonCompose:
    PROTOCOL = c.compose.PROTOCOL

    def __init__(self, scope, rows, forecast):
        c.need(bool(rows) and rows == roster(scope, rows[0]["build_receipt_sha256"], CONTRASTS),
               "controller requires the four registered Linux A to B rows")
        source = aa.AACompose(scope, rows, forecast).compose().decode("utf-8")
        source = edit_once(source, 'spec["stage"] == "aa" and spec["kind"] == "owner_get"',
                           'spec["stage"] == "policy_comparison" and spec["kind"] == "owner_get"')
        source = edit_once(source, 'spec["stage"] in ("calibration", "observation", "aa")',
                           'spec["stage"] == "policy_comparison"')
        source = edit_once(source, 'spec["arm_b"] == {"generator": generator, "marked": spec["kind"] == "owner_get" and spec["stage"] != "aa"}',
                           'generator == "linux" and spec["arm_b"] == {"generator": generator, "marked": False}')
        compile(source, "controller.py", "exec")
        self.content = source.encode("utf-8")

    def compose(self):
        return self.content


def checker(work):
    path = work/"tester/verify_prime.py"
    source = edit_once(path.read_text(encoding="utf-8"),
                       'stage in {"calibration", "observation", "aa"} and stage == spec["stage"]',
                       'stage == "policy_comparison" and stage == spec["stage"]')
    reader = types.ModuleType("comparison_verify_prime")
    reader.__file__ = str(path)
    exec(compile(source, str(path), "exec"), vars(reader))
    return reader


def verify_measurements(reader, folder, spec, report):
    c.need(report["status"] == "verified" and not report.get("prime_stops") and report["qualification"] is False
           and spec["stage"] == STAGE and spec["arm_a"] == spec["arm_b"] == dict(generator="linux", marked=False),
           "policy comparison stopped for an incomplete or invalid physical run")
    path = folder/"archive/data/evidence"
    get, _, _ = c.check.manifest_sources(path, report["manifest_sha256"])
    six = reader.six_p99(get, spec, 2)
    native = report["comparison"]["p99"]
    c.need(set(six) == set(native) == set(CELLS), "policy comparison requires three populations")
    frozen = {"A":{}, "B":{}}
    for population in CELLS:
        c.need(set(six[population]) == set(native[population]) == set(CLOCKS), "both p99 clocks are required")
        for clock in CLOCKS:
            raw = six[population][clock]
            origin = native[population][clock]
            fields = ("a_p99_ns","b_p99_ns","count_per_arm")
            c.need(all(raw[k] == origin[k] for k in fields) and all(type(raw[k]) is int and raw[k] > 0 for k in fields),
                   "independent measured ID/p99 differs")
            for arm in "AB":
                frozen[arm][population+"/"+clock] = dict(p99_ns=raw[arm.lower()+"_p99_ns"], count=raw["count_per_arm"])
    c.need(len(report["prime_blocks"]) == 8 and
           all(b["n"] == 12288 and b["label"] == spec["order"][i] for i,b in enumerate(report["prime_blocks"]))
           and len(report["cpu_windows"]) == 16, "incomplete measurement, rate or CPU windows")
    return dict(p99=frozen, cpu_ticks_by_arm=profile.cpu_by_arm(report, spec),
                measured_gets_per_arm=49152, warmup_gets=8192,
                issued_rates=[b["issued_per_second"] for b in report["prime_blocks"]],
                drain_ns=[b["measurement"]["drain_ns"] for b in report["blocks"]])


def audit_factory(work):
    reader = checker(work)
    filename = HERE.parent/"campaign.py"
    source = edit_once(filename.read_text(encoding="utf-8"),
                       'verify = mod("audit_prime",work/"tester/verify_prime.py")',
                       "verify = comparison_reader")
    module = types.ModuleType("comparison_native_audit")
    module.__file__ = str(filename)
    module.comparison_reader = reader
    exec(compile(source, str(filename), "exec"), vars(module))

    def audit(work, out, build, spec, folder):
        report = module.audit(work, out, build, spec, folder)
        seal = c.read(out/"seal.json")
        if spec["slot"]:
            previous = c.read(out/"registration.json")["attempts"][spec["slot"]-1]
            chronology(accepted(out, previous, seal, build["session"]), report)
        # Keep a technically complete rate refusal in analysis.json. The
        # shared launcher's terminal stop preserves it and ends the series.
        if report["status"] == "verified":
            report["policy_measurements"] = verify_measurements(reader, folder, spec, report)
        else:
            c.need(report.get("prime_stops"), "unexpected policy comparison disposition")
        c.save(folder/"comparison-analysis-seal.json", aa.analysis_seal(
            folder, spec, seal["registration_sha256"], build["session"],
            c.digest(c.json_bytes(report)), report["export_manifest_sha256"]))
        return report

    return audit


def accepted(out, spec, seal, session):
    folder = out/"attempts"/spec["attempt_id"]
    c.need(not aa.present(folder/"failure.log"), "earlier comparison technical stop")
    report = c.read(folder/"analysis.json")
    transfer = aa.bound_attempt(folder, spec, seal["registration_sha256"], session, report)
    c.need(c.read(folder/"comparison-analysis-seal.json") == aa.analysis_seal(
        folder, spec, seal["registration_sha256"], session, c.file_sha(folder/"analysis.json"),
        transfer["manifest_sha256"]), "comparison analysis digest changed")
    c.need(report["status"] == "verified" and not report.get("prime_stops")
           and "policy_measurements" in report, "earlier comparison technical stop")
    return report


def prior_stops(out, earlier):
    seal = c.read(out/"seal.json")
    session = c.read(out/"plan.json")["build"]["session"]
    previous = None
    for spec in earlier:
        current = accepted(out, spec, seal, session)
        if previous is not None:
            chronology(previous, current)
        previous = current
    return {}


def runner(work, spec):
    proof = spec["admission"]
    c.need(proof["followup_sha256"] == c.file_sha(FOLLOWUP)
           and proof["contrasts"] == [list(pair) for pair in CONTRASTS],
           "comparison admission does not match FOLLOWUP")
    inner = dict(scope=spec["scope"], profile="plain", phase=STAGE, attempts=spec["attempts"],
                 build_receipt_sha256=proof["build_receipt_sha256"], budget=proof["forecast"]["budget"])
    module = profile.profile_runner(work, spec["scope"], inner, prior_stops)
    module.compose = ComparisonCompose(spec["scope"], spec["attempts"], proof["forecast"])
    module.audit = audit_factory(work)
    module.anchors = lambda path: c.anchors(path) | {
        "policy_comparison.py":c.file_sha(Path(__file__)), "aa_campaign.py":c.file_sha(Path(aa.__file__)),
        "profile_campaign.py":c.file_sha(Path(profile.__file__)), "DECISIONS.md":c.file_sha(aa.DECISIONS),
        "FOLLOWUP.md":c.file_sha(FOLLOWUP),
        "comparison-plan.json":c.digest(c.json_bytes(spec)),
    }
    return module


def preview(work, scope):
    proof = aa_proof(work)
    rows = roster(scope, proof.get("build_receipt_sha256"), proof["contrasts"])
    spec = dict(schema_version=1, scope=scope, qualification=False, policy_comparison=True, admission=proof, attempts=rows)
    if rows:
        runner(work, spec)
    return spec


def register(work, scope):
    spec = preview(work, scope)
    c.need(spec["attempts"], "no eligible Linux contrast after four A/A pairs")
    out = work/scope
    c.need(not out.exists(), "comparison scope already exists")
    try:
        runner(work, spec).prepare(work, scope, aa.PLAIN_LABEL, STAGE, None)
    finally:
        if out.is_dir():
            c.save(out/"comparison-plan.json", spec)
    return spec


def open_plan(work, scope):
    out = work/scope
    spec = c.read(out/"comparison-plan.json")
    c.need(spec["schema_version"] == 1 and spec["scope"] == scope and spec["qualification"] is False
           and spec["policy_comparison"] is True, "wrong policy comparison scope")
    engine = runner(work, spec)
    _, plan, reg, seal = engine.checked_plan(work, scope)
    c.need(reg["attempts"] and reg["qualified"] is False and plan["phase"] == STAGE, "comparison was not registered")
    return out, spec, engine, plan, reg, seal


def run(work, scope, start, stop):
    _, spec, engine, _, reg, _ = open_plan(work, scope)
    c.need(0 <= start <= stop < len(reg["attempts"]), "comparison attempt range is outside the registration")
    c.need(spec["admission"] == aa_proof(work), "A/A admission or input evidence changed since registration")
    return engine.launch(work, scope, start, stop)


def differences(base, candidate):
    measurements = {}
    for arm in "AB":
        first, second = base["p99"][arm], candidate["p99"][arm]
        values = {}
        for key in (population+"/"+clock for population in CELLS for clock in CLOCKS):
            x, y = first[key], second[key]
            a, b = x["p99_ns"], y["p99_ns"]
            c.need(x["count"] == y["count"] > 0 and a > 0 and b > 0, "policy comparison populations differ")
            values[key] = dict(base_p99_ns=a, candidate_p99_ns=b, delta_ns=b-a, relative_pct=(b-a)*100/a,
                               count_per_run=x["count"])
        n = base["measured_gets_per_arm"]
        a, b = base["cpu_ticks_by_arm"][arm], candidate["cpu_ticks_by_arm"][arm]
        c.need(n == candidate["measured_gets_per_arm"] == 49152 and type(a) is type(b) is int and a >= 0 and b >= 0,
               "CPU populations differ")
        measurements[arm] = dict(p99=values, cpu=dict(base_ticks=a,candidate_ticks=b,tick_rate_hz=100,
                                                     base_ns_per_get=a*10**7/n,candidate_ns_per_get=b*10**7/n,
                                                     relative_pct=(b-a)*100/a if a else None))
    return measurements


def chronology(first, second):
    before = c.check.utc_stamp(first["finished_utc"])
    after = c.check.utc_stamp(second["started_utc"])
    c.need(before <= after, "policy runs overlap or ran in reverse order")
    return (after-before) // timedelta(microseconds=1)


def run_time(report):
    start = c.check.utc_stamp(report["started_utc"])
    finish = c.check.utc_stamp(report["finished_utc"])
    c.need(start <= finish, "policy run receipt time is reversed")
    return dict(started_utc=report["started_utc"], finished_utc=report["finished_utc"],
                elapsed_us=(finish-start)//timedelta(microseconds=1))


def results(work, scope):
    out, spec, _, plan, reg, seal = open_plan(work, scope)
    collected = {}
    stages = []
    halted = False
    for row in reg["attempts"]:
        folder = out/"attempts"/row["attempt_id"]
        state = "unissued"
        if aa.present(folder/"failure.log"):
            state = "technical_stop"
        elif (folder/"analysis.json").is_file() and (folder/"journal/journal-disposal.json").is_file():
            report = c.read(folder/"analysis.json")
            if report["status"] == "verified" and not halted:
                collected[row["attempt_id"]] = accepted(out, row, seal, plan["build"]["session"])
                state = "verified"
            else:
                state = "technical_stop" if not halted else "blocked_after_technical_stop"
        elif (folder/"attempt-receipt.json").is_file():
            state = "pending_disposition"
        if state != "verified":
            halted = True
        stages.append(dict(attempt=row["attempt_id"], policy=row["quickack_variant"], slot=row["slot"],
                           order=row["order"], replicate=row["replicate"], status=state))
    contrasts = []
    for base, candidate in spec["admission"]["contrasts"]:
        prefix = f"pc-{base.lower()}-{candidate.lower()}"
        comparisons = []
        by_round = []
        for n in (1,2):
            bname, cname = (f"{prefix}-{n}-{policy.lower()}" for policy in (base,candidate))
            if bname not in collected or cname not in collected:
                continue
            b, k = collected[bname], collected[cname]
            run_gap = chronology(b,k) if n == 1 else chronology(k,b)
            bm, km = b["policy_measurements"], k["policy_measurements"]
            comparisons.append(dict(replicate=n, process_order=[base,candidate] if n == 1 else [candidate,base],
                                    within_run_order=ORDERS[n-1], process_gap_us=run_gap,
                                    attempts=[bname,cname] if n == 1 else [cname,bname], effects=differences(bm,km),
                                    base_run=run_time(b), candidate_run=run_time(k),
                                    base_rates=bm["issued_rates"], candidate_rates=km["issued_rates"],
                                    base_drain_ns=bm["drain_ns"], candidate_drain_ns=km["drain_ns"]))
            by_round.append((bm,km))
        drift = None
        if len(by_round) == 2:
            head, tail = by_round
            drift = dict(base_second_vs_first=differences(head[0],tail[0]),
                         candidate_second_vs_first=differences(head[1],tail[1]),
                         effect_change_pct_points={arm:{key:comparisons[1]["effects"][arm]["p99"][key]["relative_pct"]-
                                                                   values["relative_pct"]
                                                      for key,values in comparisons[0]["effects"][arm]["p99"].items()}
                                                   for arm in "AB"})
        contrasts.append(dict(base=base, candidate=candidate, rounds=comparisons, drift=drift, complete=len(comparisons) == 2))
    return dict(scope=scope, qualification=False, diagnostic_only=True, generator="linux", payload_bytes=128,
                attempts=stages, contrasts=contrasts, effect_threshold=None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True, help="fresh policy comparison scope")
    parser.add_argument("--work", type=Path, default=c.DEFAULT)
    commands = parser.add_subparsers(dest="action", required=True)
    for name in ("preview", "register", "results"):
        commands.add_parser(name)
    active = commands.add_parser("run")
    active.add_argument("first", type=int)
    active.add_argument("last", type=int)
    args = parser.parse_args()
    work = args.work.resolve(strict=True)
    c.need(__debug__ and c.parent.ID.fullmatch(args.scope) and args.scope != AASCOPE, "invalid comparison scope")
    if args.action == "run":
        return run(work, args.scope, args.first, args.last)
    values = {"preview":preview, "register":register, "results":results}[args.action](work, args.scope)
    sys.stdout.buffer.write(c.json_bytes(values))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
