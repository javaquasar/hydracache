"""Replay the closed §176g A/A decision and export observed controls without issuing work."""
import argparse
import csv
from datetime import datetime
import hashlib
import json
from pathlib import Path


def need(ok, what):
    if not ok:
        raise ValueError(what)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def rows(folder, name):
    with (folder / (name + ".csv")).open(encoding="utf-8", newline="") as src:
        return list(csv.DictReader(src))


def periods(tab, folder, name, p):
    obs = folder / "observations" / name
    meta = read(obs / "summary.json")
    need(meta["position"] == name and not meta["historical"] and meta["measured_gets"] == 98304
         and meta["archive_sha256"] == p["archive_sha256"]
         and meta["manifest_sha256"] == p["transfer_manifest_sha256"]
         and meta["arm_order"] == p["block_order"] and meta["sdk_threshold_ns"] == 1200000, "observations")
    for clock in ("schedule", "sdk"):
        for arm in "AB":
            need(meta["arm_p99_ns"][clock][arm] == p["p99_ns"][arm]["all"][clock], "p99")
    for x in rows(obs, "centers"):
        if x["method"] == "forward":
            tab["centers"].append(dict(position=name, **x))
    lags = rows(obs, "lag-blocks")
    for item in meta["lag_pairs_held_blocks"]:
        parts = [r for r in lags if int(r["lag_ms"]) == item["lag_ms"] and int(r["block"]) >= 2]
        need([int(r["block"]) for r in parts] == list(range(2, 8))
             and all(sum(int(r[k]) for r in parts) == item[k] for k in ("both_slow", "pairs")), "lags")
        tab["lags"].append(dict(position=name, **item))
    controls = []
    for w in rows(obs, "windows"):
        if w["method"] != "forward" or w["held_block"] != "-1":
            continue
        if w["radius_ms"] != "2" or w["shift_ms"] != "0":
            if w["arm"] != "all" or w["role"] != "all" or w["state"] != "no_same":
                continue
        n, inside, fixed, win, outside = [int(w[k]) for k in ("n", "inside", "fixed", "fixed_inside", "fixed_outside")]
        need(0 <= win <= inside <= n and 0 <= outside <= n-inside and win+outside == fixed, "stratum")
        if w["arm"] == w["role"] == "all" and w["state"] == "all" and w["shift_ms"] == "0" and w["radius_ms"] == "2":
            need(n == 73728, "held blocks")
            controls.append(int(w["period_ms"]))
        def ratio(a, b):
            return round(100 * a / b, 7) if b else ""
        tab["periods"].append(dict(position=name, **w, outside=n-inside, coverage_pct=ratio(inside, n),
                                   risk_inside_pct=ratio(win, inside), risk_outside_pct=ratio(outside, n-inside)))
    need(sorted(controls) == [50, 250, 749, 750, 751], "period controls")


def export(folder, dest):
    final = read(folder / "accepted-series.json")
    base = folder / "order176e-176g-aa"
    tab = {k: [] for k in ("positions", "receipts", "periods", "centers", "lags")}
    history, checks, skipped, seen = [], [], [], set()
    counts = {v: dict(attempted=0, passed=0, checks_passed=0) for v in ("original", "cap4")}
    previous = None
    stopped = set()
    for i, name in enumerate(read(folder / "boundary.json")["approved"]):
        variant = name.split("-")[-1]
        if variant in stopped:
            skipped.append(name)
            continue
        loc = folder / "accepted" / name
        seal = digest(loc / "closed.json")
        closed = read(loc / "closed.json")
        p = read(loc / "closed-reader.json")
        a = read(loc / "primary.json")
        need(closed["previous"] == history and closed["position"] == p["position"] == name
             and p["s2_id"] not in seen and p["cleanup"]["removal_confirmed"]
             and p["technical_result"] == "PASS" and p["can_advance"] and not p["qualification"]
             and not p["authorization_granted_by_reader"] and p["variant"] == variant, "receipt")
        seen.add(p["s2_id"])
        history.append(dict(position=name, seal=seal))
        passed = 0
        for r in closed["checks"]:
            x, y = [p["p99_ns"][arm][r["role"]][r["clock"]] for arm in "AB"]
            need((x, y) == (r["a_ns"], r["b_ns"]) and (20 * abs(y-x) <= x) == r["passed"], "gate")
            passed += r["passed"]
            checks.append(dict(position=name, **r))
        need(len(closed["checks"]) == 6 and passed == p["gates_passed"], "six tests")
        if passed != 6:
            stopped.add(variant)
        counts[variant]["attempted"] += 1
        counts[variant]["passed"] += int(passed == 6)
        counts[variant]["checks_passed"] += passed
        start = datetime.fromisoformat(p["started_utc"])
        delta = "" if previous is None else (start - previous).total_seconds()
        previous = datetime.fromisoformat(p["finished_utc"])
        need(delta == "" or delta > 0, "time order")
        spaces = read(folder / "spaces" / name / "checked.json")
        need(all(spaces["observed"][k] >= x for k, x in spaces["limits"].items()), "space guard")
        warnings = a["witness"]["log_observations"]["warnings"]
        tab["positions"].append(dict(position=name, registered_index=i+1, variant=variant, order=p["block_order"],
                 started_utc=p["started_utc"], gap_after_previous_finish_s=delta, elapsed_ns=p["elapsed_ns"],
                 drain_ns=p["drain_ns"], measured=98304, warmup=8192, gates_passed=passed, aa=p["aa_result"],
                 technical=p["technical_result"], cpu_failed_windows=len(a["outcome"]["cpu_failed_windows"]),
                 warnings=len(warnings), warning_slots=" ".join(str(w["slot"]) for w in warnings),
                 first_seen=" ".join(w["first_observation"] for w in warnings),
                 pre_local=spaces["observed"]["local"], pre_ext4=spaces["observed"]["ext4"],
                 pre_tmpfs=spaces["observed"]["tmpfs"], **p["peaks"]))
        tab["receipts"].append(dict(position=name, registration=digest(base / "registration.json"),
                 stage_seal=closed["seal"], marker=closed["marker"], issue=p["native_issue_sha256"],
                 build=p["build_receipt_sha256"], archive=p["archive_sha256"], manifest=p["transfer_manifest_sha256"],
                 pin=digest(loc / "pin.json"), primary=digest(loc / "primary.json"), pending=digest(loc / "pending.json"),
                 pending_seal=digest(loc / "pending-seal.json"), cleanup=p["cleanup"]["receipt_sha256"],
                 second=digest(loc / "closed-reader.json"), closed=seal,
                 observation=digest(folder / "observations" / name / "summary.json")))
        periods(tab, folder, name, p)
    verdict = final["decision"]
    need(history == final["history"] and checks == verdict["checks"] and verdict["next_position"] is None
         and sorted(stopped) == verdict["stopped_orders"] and skipped == verdict["skipped"]
         and not any(verdict[x] for x in ("qualification", "execution_authorized", "authorized_for_comparison"))
         and verdict["aa_passed"] == (len(checks) == 48 and not stopped), "decision")
    actual = {x["position"] for x in history}
    need(actual == {p.name for p in (base / "attempts").iterdir()} ==
         {p.stem for p in (folder / "issued").iterdir()} == {p.name for p in (folder / "accepted").iterdir()},
         "unaccounted attempt")
    out = dict(registered=8, executed=len(history), skipped=skipped, stopped_orders=sorted(stopped),
               per_variant=counts, checks_passed=sum(x["passed"] for x in checks), checks_run=len(checks),
               checks_required=48, aa_passed=verdict["aa_passed"], global_reason=verdict["reason"],
               stage_decision=final["stage_decision"], authorization=False, comparisons=0, qualification=False,
               source=digest(folder / "accepted-series.json"))
    for label, data in tab.items():
        with (dest / (label + ".csv")).open("x", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, list(data[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(data)
    with (dest / "decision.json").open("x", encoding="utf-8", newline="\n") as f:
        json.dump(out, f, indent=2, sort_keys=True)
        f.write("\n")
    print(out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("section", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    export(args.section, args.output)
