"""Register and verify the four conditional unmarked A/A rounds after §161 P/I."""

import argparse
import json
from pathlib import Path
import sys
import traceback


SELF = Path(__file__).resolve()
sys.path.insert(0, str(SELF.parents[1]))
import sequence as seq


c = seq.c
need, read, save, sha = seq.need, seq.read, seq.save, seq.sha
CELLS = seq.BOTH
ORDERS = tuple(c.ORDERS)
PROFILES = {"plain", "instrumented"}
POPULATIONS = {"all", "follower_slot_0", "follower_slot_1"}
CLOCKS = {"reply_from_schedule", "reply_from_sdk"}


def prospective(scope, decisions, build_sha):
    need(set(decisions) == set(CELLS), "A/A needs one admission decision per both-sensor cell")
    attempts, positions = [], []
    for round_index, order in enumerate(ORDERS):
        cells = CELLS if round_index in (0, 3) else tuple(reversed(CELLS))
        for cell in cells:
            variant, generator, _ = cell.split("-")
            replicate = round_index + 1
            name = f"aa-{variant}-{generator}-{replicate}"
            decision = decisions[cell]
            need((decision["status"] == "eligible") is (decision["reason"] is None), "invalid A/A admission")
            selected = decision["status"] == "eligible"
            slot = len(attempts) if selected else None
            positions.append(dict(position=len(positions), slot=slot, attempt=name, cell=cell,
                                  replicate=replicate, order=order, **decision))
            if not selected:
                continue
            arm = dict(generator=generator, marked=False)
            spec = dict(slot=slot, scope=scope, attempt_id=name, cell=cell, profile="plain",
                        replicate=replicate, schema_version=2, group="aa-" + generator, kind="owner_get",
                        stage="aa", order=order, sensors="off", arm_a=arm, arm_b=arm.copy(),
                        operations_per_block=16_384 if generator == "c1" else 12_288,
                        warmup_operations=1024, quickack_variant=variant.upper(), map_sha256=c.MAP,
                        protocol_sha256=seq.PIN, build_receipt_sha256=build_sha,
                        network={"kind": "private_netns"}, control={"pacer_cpu": 4}, requires_gates=[])
            seq.reader.validate_spec(spec, "aa")
            attempts.append(spec)
    return positions, attempts


def decisions_from_pair(report):
    need(report["step"] == "pair" and report["complete"] is True and report["qualification"] is False,
         "A/A requires the completed repeat P/I sequence")
    eligible = report["eligible"]
    need(eligible == [cell for cell in CELLS if cell in eligible], "invalid P/I eligibility")
    decisions = {}
    for cell in CELLS:
        if cell in eligible:
            rows = [r for r in report["rows"] if r["cell"] == cell]
            comparisons = [r for r in report["comparisons"] if r["cell"] == cell]
            need(len(rows) == 4 and len(comparisons) == 2 and cell not in report["blocked"]
                 and [(r["replicate"], r["profile"]) for r in rows] ==
                 [(1, "plain"), (1, "instrumented"), (2, "instrumented"), (2, "plain")]
                 and all(r["status"] == "verified" for r in rows),
                 "A/A requires two successful P/I directions for the same cell")
            for which, verdict in enumerate(comparisons, 1):
                matched = [r["slot"] for r in rows if r["replicate"] == which]
                need(verdict["replicate"] == which and verdict["positions"] == matched
                     and matched[1] == matched[0] + 1 and set(verdict["arms"]) == {"A", "B"}
                     and all(contrast["passed"] is True for contrast in verdict["arms"].values()),
                     "A/A requires both registered same-arm comparisons in each direction")
            proof = [dict(attempt=r["attempt"], seal_sha256=r["seal_sha256"], analysis_sha256=r["analysis_sha256"],
                          archive_sha256=r["archive_sha256"], scope=r.get("scope", report.get("scope")),
                          registration_sha256=r.get("registration_sha256")) for r in rows]
            if report.get("scope") == "rmirror-01":
                need(cell == "b-linux-both" and [row["slot"] for row in rows] == [0, 1, 6, 7]
                     and [p["scope"] for p in proof] == ["rpair-01-p", "rpair-01-i", "rmirror-01-i", "rmirror-01-p"]
                     and len({p["registration_sha256"] for p in proof}) == 4
                     and all(p["registration_sha256"] is not None for p in proof),
                     "A/A needs four bound receipts from the original and mirror registrations")
            decisions[cell] = dict(status="eligible", reason=None, admission=proof)
        else:
            reason = report["blocked"].get(cell, "cell not admitted to both P/I directions")
            decisions[cell] = dict(status="withheld", reason=reason, admission=[])
    return decisions


def make(work, scope, previous):
    need(c.parent.ID.fullmatch(scope) and (previous is None or c.parent.ID.fullmatch(previous))
         and previous not in {scope, scope + "-p"}, "invalid A/A scope")
    bound = dict(scope=scope, previous=previous, protocol_sha256=seq.PIN,
                 program_sha256=sha(SELF), qualification=False)
    if previous is None:
        decisions = {cell: dict(status="withheld", reason="no completed P/I sequence supplied", admission=[])
                     for cell in CELLS}
        positions, _ = prospective(scope + "-p", decisions, None)
        return dict(bound, preview=True, profile=None, positions=positions, decisions=decisions)

    local = seq.check_local(work)
    prior = work / previous
    if previous == "rmirror-01":
        from resume import checked_admission
        previous_plan, report = checked_admission(work, previous)
    else:
        previous_plan, handles = seq.opened(work, previous)
        report = read(prior / "results.json")
        need(report == seq.evaluate(work, previous_plan, handles, len(handles)),
             "P/I summary differs from sealed attempts")
    need(previous_plan["step"] == "pair" and previous_plan["scope"] == previous,
         "wrong type of predecessor")
    decisions = decisions_from_pair(report)
    need(report["registration_sha256"] == sha(prior / "registered.json")
         and previous_plan["local_sha256"] == local, "P/I admission changed")
    plain = previous_plan["profiles"]["plain"]
    release_label = seq.LABELS["plain"]
    _, build_sha = seq.check_build(work, "plain", release_label)
    need(plain["label"] == release_label and plain["build_receipt_sha256"] == build_sha
         and set(previous_plan["profiles"]) == PROFILES, "A/A build differs from paired plain build")
    c.parent.validate_budget(plain["budget"])
    need(type(plain["scratch"]) is int and plain["scratch"] > 0, "missing plain forecast")
    positions, attempts = prospective(scope + "-p", decisions, build_sha)
    profile = (dict(profile="plain", label=release_label, scope=scope + "-p", phase="aa",
                    budget=plain["budget"], scratch=plain["scratch"],
                    build_receipt_sha256=build_sha, attempts=attempts)
               if attempts else None)
    pins = {name: sha(prior / name) for name in ("registered.json", "sequence.json", "results.json")}
    return dict(bound, preview=False, profile=profile, positions=positions, decisions=decisions,
                local_sha256=local, prerequisite=pins)


def runner(plan):
    active = seq.runner(plan["profile"])
    anchors = active.anchors
    extra = {"repeat_aa_program": plan["program_sha256"], "repeat_aa_plan": c.digest(c.json_bytes(plan))}
    active.anchors = lambda work: anchors(work) | extra
    return active


def registered_record(work, out, plan):
    launch = work / plan["profile"]["scope"] if plan["profile"] else None
    return dict(plan_sha256=sha(out / "sequence.json"),
                launch_seal_sha256=sha(launch / "seal.json") if launch else None)


def prepare(work, plan):
    need(plan["preview"] is False and plan == make(work, plan["scope"], plan["previous"]),
         "A/A preparation requires a current closed P/I admission")
    out = work / plan["scope"]
    out.mkdir()
    save(out / "sequence.json", plan)
    if plan["profile"]:
        profile = plan["profile"]
        active = runner(plan)
        active.prepare(work, profile["scope"], profile["label"], profile["phase"], None)
        active.checked_plan(work, profile["scope"])
    save(out / "registered.json", registered_record(work, out, plan))


def opened(work, scope):
    need(c.parent.ID.fullmatch(scope), "invalid A/A scope")
    out = work / scope
    need(out.resolve() == out and out.is_dir(), "A/A directory resolves elsewhere")
    plan = read(out / "sequence.json")
    need(plan["preview"] is False and plan == make(work, scope, plan["previous"]),
         "A/A plan differs from its closed predecessor")
    registered = read(out / "registered.json")
    need(registered == registered_record(work, out, plan), "A/A registration differs")
    if plan["profile"] is None:
        return out, plan, None, out, []
    active = runner(plan)
    profile = plan["profile"]
    launch, meta, registration, seal = active.checked_plan(work, profile["scope"])
    rows = registration["attempts"]
    need(meta["build"] == read(work / ("transfer-" + profile["label"]) / "data/build-receipt.json")
         and registration["budget"] == profile["budget"] and meta["phase"] == "aa"
         and seal["registration_sha256"] == sha(launch / "registration.json")
         and len(rows) == len(profile["attempts"]),
         "A/A registration points to a different plain release or budget")
    for slot, (row, spec) in enumerate(zip(rows, profile["attempts"], strict=True)):
        need(row["slot"] == slot and row == dict(spec, reference_sha256=row["reference_sha256"]),
             "A/A registered attempt changed")
    return out, plan, active, launch, rows


def expected_counts(reference, spec):
    per_arm = {"A": [0] * 3, "B": [0] * 3}
    need(reference["leader_slot"] == 2, "A/A reference leader differs")
    for index, arm in enumerate(spec["order"]):
        window = reference["plans"][f"block-{index:03}-measurement"]
        counts = [sum(counts.values()) + 1 for counts in window["k_histogram_by_endpoint"]]
        need(len(counts) == 3 and sum(counts) == spec["operations_per_block"], "A/A owner population changed")
        per_arm[arm] = [prior + count for prior, count in zip(per_arm[arm], counts, strict=True)]
    need(per_arm["A"] == per_arm["B"] and min(per_arm["A"]) > 0, "A/A owner-arm populations differ")
    f0, f1, leader = per_arm["A"]
    return dict(all=f0 + f1 + leader, follower_slot_0=f0, follower_slot_1=f1)


def six_checks(metrics, counts):
    need(set(metrics) == set(counts) == POPULATIONS, "A/A needs all owner populations")
    result = {}
    for population, row in metrics.items():
        need(set(row) == CLOCKS, "A/A missing registered clock")
        for clock, point in row.items():
            a, b, count = (point[key] for key in ("a_p99_ns", "b_p99_ns", "count_per_arm"))
            need(type(a) is type(b) is type(count) is int and min(a, b, count) > 0
                 and count == counts[population], "A/A latency, denominator or baseline changed")
            ok = 20 * abs(b - a) <= a
            need(point["within_5_percent"] is ok, "A/A checker and integer p99 gate disagree")
            result[population + "/" + clock] = ok
    return result


def checked_result(launch, folder, spec):
    report, summary = seq.extract(folder, spec)
    passport = read(folder / "passport.json")
    need(passport["attempt"] == spec and passport["seal_sha256"] == sha(launch / "seal.json"),
         "A/A launch passport does not name this row and seal")
    need(report["comparison"]["equivalence_required"] is True and "marker_admission" not in report
         and summary["coverage"] == [{"sdk_by_slot": None, "server_by_slot": None}] * len(spec["order"]),
         "A/A attempted with sensor observation enabled or gate disabled")
    ref = launch / "references" / (spec["attempt_id"] + ".json")
    need(sha(ref) == spec["reference_sha256"], "A/A reference changed after launch")
    counts = expected_counts(read(ref), spec)
    checks = six_checks(summary["p99"], counts)
    verified = all(checks.values())
    need(report["comparison"]["status"] == summary["status"] ==
         ("verified" if verified else "not_admitted"), "A/A status differs from the six metrics")
    return report, dict(summary, p99_checks=checks, populations=counts)


def entries(folder):
    if not folder.exists():
        return {}
    need(folder.resolve() == folder and folder.is_dir(), "A/A attempt output redirects")
    result = {}
    for path in sorted(folder.rglob("*")):
        need(not path.is_symlink() and (path.is_dir() or path.is_file()), "invalid A/A output entry")
        if path.is_file():
            result[path.relative_to(folder).as_posix()] = sha(path)
    return result


def technical_record(folder, spec, log):
    return dict(slot=spec["slot"], cell=spec["cell"], profile=spec["profile"],
                replicate=spec["replicate"], attempt=spec["attempt_id"], status="technical_stop",
                attempt_directory=folder.is_dir(), error_sha256=sha(log), preserved=entries(folder),
                qualification=False)


def unchanged(work, out, plan):
    need(plan["program_sha256"] == sha(SELF) and seq.check_local(work) == plan["local_sha256"],
         "A/A program or local admission changed")
    prior = work / plan["previous"]
    need({name: sha(prior / name) for name in plan["prerequisite"]} == plan["prerequisite"]
         and read(out / "sequence.json") == plan
         and read(out / "registered.json") == registered_record(work, out, plan),
         "A/A plan or prerequisite changed")


def evaluate(work, out, plan, active, launch, specs, issue=False):
    decided = {}
    blocked = {}
    prior_finish = None
    stop_path = out / "technical-stop.json"
    fault_log = out / "technical-error.log"
    fault = read(stop_path) if stop_path.is_file() else None
    if fault:
        need(not issue and type(fault["slot"]) is int and 0 <= fault["slot"] < len(specs),
             "invalid recorded technical stop")
    folders = launch / "attempts"
    expected_dirs = set()
    for spec in specs:
        name = spec["attempt_id"]
        cell = spec["cell"]
        slot = spec["slot"]
        folder = folders / name
        reason = "technical_stop_" + fault["attempt"] if fault and slot > fault["slot"] else blocked.get(cell)
        if reason:
            decision = seq.skipped(spec, reason)
            if issue:
                folder.mkdir()
                save(folder / "unissued.json", decision)
            need({item.name for item in folder.iterdir()} == {"unissued.json"}
                 and read(folder / "unissued.json") == decision, "A/A withheld row was replaced")
            expected_dirs.add(name)
            decided[slot] = decision
            continue
        if fault and slot == fault["slot"]:
            need(fault == technical_record(folder, spec, fault_log), "A/A technical result changed")
            if fault["attempt_directory"]:
                expected_dirs.add(name)
            decided[slot] = fault
            continue
        try:
            if issue:
                need(expected_dirs == {p.name for p in folders.iterdir()}, "non-contiguous A/A issue")
                unchanged(work, out, plan)
                active.registered_slot = slot
                code = active.launch(work, launch.name, slot, slot)
                need(code in {0, 3}, "unexpected A/A launch outcome")
                save(folder / "repeat-seal.json", seq.bind_attempt(folder, spec))
            report, entry = checked_result(launch, folder, spec)
            need(prior_finish is None or c.check.utc_stamp(prior_finish) <= c.check.utc_stamp(report["started_utc"]),
                 "overlapping A/A attempts")
            if issue:
                need(code == (0 if entry["status"] == "verified" else 3), "A/A native exit disagrees with gate")
        except Exception:
            if not issue:
                raise
            c.create_file(fault_log, traceback.format_exc().encode())
            fault = technical_record(folder, spec, fault_log)
            save(stop_path, fault)
            if fault["attempt_directory"]:
                expected_dirs.add(name)
            decided[slot] = fault
            continue
        prior_finish = report["finished_utc"]
        expected_dirs.add(name)
        decided[slot] = entry
        if entry["status"] == "not_admitted":
            blocked[cell] = name
    if specs:
        need(expected_dirs == {p.name for p in folders.iterdir()}, "unexpected A/A attempt output")
    results = [dict(position, outcome=decided.get(position["slot"])) for position in plan["positions"]]
    passing = [cell for cell in CELLS if
               [row["status"] for row in decided.values() if row["cell"] == cell] == ["verified"] * 4]
    return dict(scope=plan["scope"], previous=plan["previous"], stage="aa", complete=True, rows=results,
                eligible=passing, blocked=blocked, technical_stop=fault,
                registration_sha256=sha(out / "registered.json"), qualification=False)


def run(work, scope):
    out, plan, active, launch, specs = opened(work, scope)
    need(not (out / "results.json").exists(), "A/A sequence is already closed")
    save(out / "run-started.json", dict(registration_sha256=sha(out / "registered.json"), utc=c.utc()))
    result = evaluate(work, out, plan, active, launch, specs, issue=True)
    save(out / "results.json", result)
    return result


def summarize(work, scope):
    out, plan, active, launch, specs = opened(work, scope)
    start = read(out / "run-started.json")
    need(start["registration_sha256"] == sha(out / "registered.json"), "A/A execution seal changed")
    result = evaluate(work, out, plan, active, launch, specs)
    need(result == read(out / "results.json"), "A/A results differ from the sealed attempts")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", default="raa-01")
    parser.add_argument("--previous", help="completed stage-pair scope for plan or prepare")
    parser.add_argument("action", choices=("plan", "prepare", "run", "summarize"))
    args = parser.parse_args()
    work = seq.WORK.resolve()
    if args.action in {"plan", "prepare"}:
        plan = make(work, args.scope, args.previous)
        if args.action == "prepare":
            prepare(work, plan)
        print(json.dumps(plan, sort_keys=True))
    else:
        need(args.previous is None, "A/A takes its predecessor from the registration")
        result = run(work, args.scope) if args.action == "run" else summarize(work, args.scope)
        print(json.dumps(result, sort_keys=True))
        if args.action == "run":
            return 2 if result["technical_stop"] else (3 if result["blocked"] else 0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
