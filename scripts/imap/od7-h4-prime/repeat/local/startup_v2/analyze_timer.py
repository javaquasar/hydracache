"""Audit S2's actual Raft tick deadlines against the observed listener release."""
import argparse
import importlib.util
import json
from pathlib import Path


OLD = Path(__file__).resolve().parents[1] / "startup/analyze.py"
spec = importlib.util.spec_from_file_location("startup_journal_reader", OLD)
startup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(startup)
PERIOD = 50_000_000
LIMIT = 16


def member(rows, placement, barrier):
    need = startup.need
    need(placement in ("before_timer", "after_first_poll"), "invalid timer placement")
    origins = [row for row in rows if row["event"] == "timer_origin"]
    calls = [row for row in rows if row["event"] == "tick_call"]
    returned = [row for row in rows if row["event"] == "tick_return"]
    gate = [row for row in rows if row["event"] in ("barrier_wait","barrier_release","barrier_timeout")
            and row["data"]["point"] == "tick"]
    releases = [row for row in gate if row["event"]=="barrier_release"]
    first_poll = startup.at(rows,"timer_first_poll")
    first = startup.at(rows,"first_tick")
    need(len(origins) <= 1 and len(calls) <= LIMIT and len(releases) <= 1,
         "duplicate origin or listener release or tick limit exceeded")
    release = releases[0]["ns"] if releases else None
    if not origins:
        need(first_poll is None and not calls and not returned and first is None,
             "timer execution without a clock origin")
        return {"timer_created":False, "tick_calls":0,"tick_returns":0,
                "proved_debt":[],"uncertain_debt":[], "compressed_gaps":[],
                "failed_tick_indices":[], "release_ns":release}
    origin = origins[0]["data"]
    before, after = origin["before_ns"], origin["after_ns"]
    need(origin["gate_placement"] == placement and origin["period_ns"] == PERIOD
         and 0 <= before <= after <= origins[0]["ns"], "incorrect timer origin or period")
    need(first_poll is None or after <= first_poll, "poll before timer origin")
    if barrier and placement == "before_timer":
        need(release is not None and release <= before, "timer exists before listener gate release")
    if barrier and placement == "after_first_poll" and release is not None:
        need(first_poll is not None and first_poll <= release, "gate did not follow first deadline")
    need(not calls or first_poll is not None, "missing first returned deadline")
    if first is not None:
        need(calls and first_poll <= first <= calls[0]["ns"], "inconsistent first tick marker")
    need(len(returned) <= len(calls), "tick return without a call")
    debts, uncertain, gaps = [], [], []
    for index, call in enumerate(calls):
        due_offset = call["data"]["due_offset_ns"]
        need(call["data"]["index"] == index and due_offset == PERIOD * index
             and call["ns"] >= before + due_offset and
             (not barrier or release is not None and release <= call["ns"]),
             "wrong tick index, due time or election gate")
        if index:
            gap = call["ns"]-calls[index-1]["ns"]
            if gap < PERIOD//2:
                gaps.append({"index":index,"gap_ns":gap})
        if index >= len(returned):
            continue
        reply = returned[index]
        need(reply["data"]["index"] == index and type(reply["data"]["succeeded"]) is bool
             and reply["ns"] >= call["ns"], "wrong tick return")
        if index+1 < len(calls):
            need(reply["ns"] <= calls[index+1]["ns"], "overlapping Raft ticks")
        if index == 0 or release is None:
            continue
        detail = {"index":index,"due_lower_ns":before+due_offset,"due_upper_ns":after+due_offset,
                  "call_ns":call["ns"],"return_ns":reply["ns"],"returned_ok":reply["data"]["succeeded"]}
        if detail["due_upper_ns"] <= release:
            debts.append(detail)
        elif detail["due_lower_ns"] <= release:
            uncertain.append(detail)
    return {"timer_created":True, "tick_calls":len(calls),"tick_returns":len(returned),
            "failed_tick_indices":[row["data"]["index"] for row in returned if not row["data"]["succeeded"]],
            "proved_debt":debts,"uncertain_debt":uncertain,"compressed_gaps":gaps,"release_ns":release,
            "first_poll_ns":first_poll,"origin_before_ns":before,"origin_after_ns":after}


def audit(directory, evidence_dir, placement):
    plan = json.loads((directory / "plan.json").read_bytes())
    all_rows = {slot:startup.jsonl(directory / f"member-{slot}.jsonl") for slot in range(3)}
    evidence = startup.audit(plan, startup.jsonl(directory / "spawn.jsonl"), all_rows)
    native = startup.evidence(evidence_dir, evidence)
    timers = {str(slot):member(rows, placement, plan["barrier"]) for slot, rows in all_rows.items()}
    if native["startup_only_passed"]:
        startup.need(all(x["timer_created"] and not x["failed_tick_indices"]
                         and x["tick_calls"] == x["tick_returns"] == LIMIT
                         for x in timers.values()), "accepted startup lacks complete tick witness")
        # This boundary was checked again after the bounded timer drain.
        sealed = json.loads((evidence_dir / "manifest.json").read_bytes())["files"]
        startup.need("owners-startup-final.json" in sealed, "missing owner recheck after timer drain")
        final = json.loads((evidence_dir / "owners-startup-final.json").read_bytes())
        stable = json.loads((evidence_dir / "owners-stable.json").read_bytes())
        a = final["observation"]["Ok"]
        b = stable["observation"]["Ok"]
        startup.need(final["passed"] and final["map_sha256"] == stable["map_sha256"]
                     and final["member_pids"] == stable["member_pids"] and a["owners"] == b["owners"]
                     and a["leader_slot"] == b["leader_slot"] and a["placement"] == b["placement"],
                     "owner or term changed during timer drain")
    drain_path = directory/"refused-tick-drain.json"
    drain = None
    if drain_path.exists():
        drain = json.loads(drain_path.read_bytes())
        startup.need(drain["target_tick_returns"] == LIMIT and not drain["placement_admitted"]
                     and not native["harness_succeeded"] and not native["preload_present"],
                     "refusal drain cannot admit workload")
        startup.need(drain["observed_after_close"] == [x["tick_returns"] for x in timers.values()],
                     "refusal drain and primary returns disagree")
    return {"qualification":False,"gate_placement":placement,"native":native,"timers":timers,
            "refused_tick_drain":drain,"vote_counts":evidence["vote_counts"],
            "early_attempts":evidence["early_attempts"],"missing_evidence":evidence["missing_evidence"]}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("startup", type=Path)
    cli.add_argument("--evidence", required=True, type=Path)
    cli.add_argument("--gate-placement", required=True, choices=["before_timer","after_first_poll"])
    args = cli.parse_args()
    print(json.dumps(audit(args.startup, args.evidence, args.gate_placement), sort_keys=True, indent=2))
