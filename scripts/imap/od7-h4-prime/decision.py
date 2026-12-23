"""Evaluate the two independent plain traversals. Never replace a failed row."""

import argparse
from pathlib import Path

import analyse
import campaign as c

# At each reading the integer device reports truncated user and system ticks.
# Each delta is uncertain by less than one tick per component. Apply the
# conservative envelope over four processes and four measured blocks per arm.
TICKS = 2 * 4 * 4
MODES = ("linux", "c1")
TOTAL = 49152


def gate(row):
    """Keep provenance, observer equivalence, predictions and repetition distinct."""
    c.need(row["stage"] == "observation" and row["profile"] == "plain" and
           row["mode"] in MODES and row["policy"] in tuple("ABCDE"), "wrong observation")
    failure = []
    if row["status"] != "verified":
        failure.append("evidence_or_rate")
    if row["measured"] != 2 * TOTAL or row["warmup"] != 8192 or row["cpu_windows"] != 16:
        failure.append("coverage")
    tests = row["six"]
    c.need(set(tests) == {"all", "follower_slot_0", "follower_slot_1"}, "observer populations")
    failed_p99 = []
    for group, times in tests.items():
        c.need(set(times) == {"reply_from_schedule", "reply_from_sdk"}, "observer clocks")
        for clock, pair in times.items():
            a, b = pair["a_p99_ns"], pair["b_p99_ns"]
            if a <= 0 or 20 * abs(b - a) > a:
                failed_p99.append(group + "/" + clock)
    c.need(6 - len(failed_p99) == row["within_five"], "p99 disagreement")
    if failed_p99:
        failure.append("markers_p99")
    first, second = [row["arms"][x] for x in "AB"]
    a, b = first["cpu_ticks"], second["cpu_ticks"]
    cpu_upper_pct = 100 * ((b + TICKS) / (a - TICKS) - 1) if a > TICKS else None
    if a <= TICKS or 5 * (b + TICKS) > 6 * (a - TICKS):
        failure.append("markers_cpu" if 5 * b > 6 * a else "cpu_resolution")
    k_results = {}
    for label, arm in row["arms"].items():
        c.need(arm["count"] == TOTAL and len(arm["cpu_ticks_by_block"]) == 4, "arm count")
        values = arm["quickack"]
        for trigger in ("value", "window_update"):
            if any(values[trigger + "_" + f] for f in ("failures", "unbound")):
                failure.append("option_error_" + label)
        if row["mode"] == "linux":
            for fit, count in (("k_all", TOTAL), ("k_tail", 491)):
                r = arm[fit]
                c.need(r["total"] == count == r["finite"] + r["terminal"], "regression denominator")
                if row["policy"] in ("C", "E"):
                    passed = r["slope_us"] is not None and abs(r["slope_us"]) <= 500000 / c.check.RATE
                    k_results[label + "/" + fit] = passed
                    if not passed:
                        failure.append("slope_" + label + "_" + fit)
    if row["mode"] == "c1" and row["policy"] in ("D", "E"):
        if second["quickack"]["window_update_successes"] < 10:
            failure.append("insufficient_control_reads")
    return dict(passed=not failure, stops=failure, failed_p99=failed_p99,
                cpu_rounding_ticks_per_arm=TICKS, cpu_growth_upper_pct=cpu_upper_pct,
                slopes=k_results, wire_classification="not_observed")


def reduce_scope(rows):
    by_id = {r["id"]: r for r in rows}
    verdicts = []
    for policy in "ABCDE":
        for mode in MODES:
            names = [f"observation-{policy.lower()}-{mode}-{rep}" for rep in (1, 2)]
            selected = [by_id[n] for n in names]
            passed = [r.get("gate", {}).get("passed") for r in selected]
            reasons = [n + "/" + s for n, r in zip(names, selected)
                       for s in r.get("gate", {}).get("stops", [r["status"]])]
            ok = passed == [True, True]
            verdicts.append(dict(policy=policy, mode=mode, attempts=names, stops=reasons,
                                 admitted=ok, state="pass" if ok else "stop" if False in passed else "pending",
                                 observer_next=ok and policy != "A"))
    return verdicts


def admission(result):
    c.need(result["observed"] == len(result["rows"]) == 20 and result["qualification"] is False,
           "finish both traversals before admitting profiles")
    c.need(all(r.get("gate") == gate(r) for r in result["rows"]) and
           result["decisions"] == reduce_scope(result["rows"]), "plain decision drift")
    rows = {r["id"]:r for r in result["rows"]}
    choices = []
    for decision in result["decisions"]:
        evidence = [dict(id=name, analysis_sha256=rows[name]["analysis_sha256"]) for name in decision["attempts"]]
        choices.append(dict(policy=decision["policy"], generator=decision["mode"],
                            admitted=decision["observer_next"], attempts=evidence))
    return dict(schema_version=1, scope=result["scope"], protocol_sha256=result["protocol_sha256"],
                registration_sha256=result["registration_sha256"],
                plain_build_receipt_sha256=result["build_receipt_sha256"], qualified=False, rows=choices)


def snapshot(work, scope, output, recheck=False):
    folder, plan, reg, seal = c.checked_plan(work, scope)
    c.need(plan["phase"] == "observation" and len(reg["attempts"]) == 20, "expected plain traversal")
    lock = c.read(work / "frozen-analysis/lock.json")
    c.need(lock["sha256"] == c.file_sha(Path(analyse.__file__)) and
           seal["registration_sha256"] == lock["registration"] and
           lock["protocol"] == reg["protocol_sha256"], "reduction lock")
    cache = work / "reduction" / scope
    cache.mkdir(parents=True, exist_ok=True)
    records = []
    for spec in reg["attempts"]:
        name = spec["attempt_id"]
        attempt = folder / "attempts" / name
        path = cache / (name + ".json")
        if not (attempt / "journal/journal-disposal.json").is_file():
            state = "unissued" if not attempt.exists() else "stopped" if (attempt / "failure.log").exists() else "pending"
            records.append(dict(id=name, status=state))
            continue
        if not path.exists():
            row = analyse.summarize(attempt, spec)
            c.save(path, row)
        else:
            row = c.read(path)
            if recheck:
                c.need(row == analyse.summarize(attempt, spec), "raw reduction differs from cached summary")
        # Re-evaluate the gate on every pass and retain the evidence digests.
        c.need(row["analysis_sha256"] == c.file_sha(attempt / "analysis.json") and
               row["archive_sha256"] == c.file_sha(attempt / "archive/evidence.tar.gz") and
               row["id"] == name and row["reference_sha256"] == spec["reference_sha256"] and
               row["mode"] == spec["arm_a"]["generator"] and row["policy"] == spec["quickack_variant"],
               "wrong cached reduction")
        row["gate"] = gate(row)
        records.append(row)
        p, q = row["arms"].values()
        print(name, row["within_five"], [round(arm["p99_ns"] / 1e6, 4) for arm in (p, q)],
              round(row["cpu_growth_pct"], 2), q["quickack"]["window_update_successes"], row["gate"]["stops"],
              flush=True)
    result = dict(scope=scope, protocol_sha256=lock["protocol"], registration_sha256=lock["registration"],
                  build_receipt_sha256=reg["attempts"][0]["build_receipt_sha256"], qualification=False,
                  analysis_sha256=lock["sha256"], decision_sha256=c.file_sha(Path(__file__)),
                  observed=sum("gate" in r for r in records), rows=records, decisions=reduce_scope(records))
    c.save(output, result)
    return result


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("run without -O")
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--work", type=Path, default=c.DEFAULT)
    cli.add_argument("--scope", required=True)
    cli.add_argument("--out", type=Path, required=True)
    cli.add_argument("--admission", type=Path)
    args = cli.parse_args()
    result = snapshot(args.work.resolve(strict=True), args.scope, args.out, recheck=args.admission is not None)
    if args.admission:
        c.save(args.admission, admission(result))
