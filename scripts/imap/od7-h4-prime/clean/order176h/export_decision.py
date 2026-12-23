"""Replay the closed §176h crossover decision and export observed controls without issuing work."""
import argparse
import csv
from datetime import datetime
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from order176h import dispatch, transition as tr
from order176d import matrix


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
    need(meta["position"] == name and meta["stage"] == "policy_comparison" and meta["measured_gets"] == 98304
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
    base = folder / tr.STAGE
    tab = {k: [] for k in ("positions", "receipts", "periods", "centers", "lags")}
    previous = None
    history, seen = [], set()
    frozen = folder.parent / "section-176f/rust01/export"
    envelope = tr.envelope(read(folder / "transition.json"))
    catalog = matrix.catalog(frozen)
    need(read(folder / "boundary.json")["approved"] == list(tr.NAMES), "position names")
    for i, name in enumerate(tr.NAMES):
        variant = name.split("-")[-1]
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
        need(closed["result"] == "PASS" and p["block_order"] == catalog[name]["block_order"], "incomplete comparison")
        start = datetime.fromisoformat(p["started_utc"])
        delta = "" if previous is None else (start - previous).total_seconds()
        previous = datetime.fromisoformat(p["finished_utc"])
        need(delta == "" or delta > 0, "time order")
        spaces = dispatch.check_space(folder, name, read(base / "attempts" / name / "passport.json"), catalog[name], envelope)
        warnings = a["witness"]["log_observations"]["warnings"]
        tab["positions"].append(dict(position=name, registered_index=i+1, variant=variant, order=p["block_order"],
                 started_utc=p["started_utc"], gap_after_previous_finish_s=delta, elapsed_ns=p["elapsed_ns"],
                 drain_ns=p["drain_ns"], measured=98304, warmup=8192, traversal=i//2+1,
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
    need(history == final["history"] and verdict["next_position"] is None and verdict["comparison_complete"]
         and verdict["reason"] == "sequence-ended" and len(verdict["checks"]) == 48
         and all(c["passed"] for c in verdict["checks"]) and not verdict["skipped"] and not verdict["stopped_orders"]
         and not verdict["qualification"] and not verdict["execution_authorized"], "incomplete sequence")
    for sub, keys in [(base / "attempts", tr.NAMES), (folder / "issued", [n+".json" for n in tr.NAMES]),
                      (folder / "reserved", [n+".json" for n in tr.NAMES]), (folder / "accepted", tr.NAMES)]:
        need(set(p.name for p in sub.iterdir()) == set(keys), "unaccounted attempt")
    out = dict(registered=4, executed=4, traversals=2, global_positions=14, inherited_aa_checks=48, scope=tr.STAGE,
               stage_decision=final["stage_decision"], authorization=False, qualification=False,
               source=digest(folder / "accepted-series.json"), previous=tr.FINAL)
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
