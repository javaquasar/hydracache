"""Audit local election traces and identify proved attempts before listener bind."""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path


VOTES = {"MsgRequestPreVote", "MsgRequestPreVoteResponse", "MsgRequestVote", "MsgRequestVoteResponse"}


def need(condition, reason):
    if not condition:
        raise ValueError(reason)


def jsonl(path):
    if not path.is_file():
        return []
    raw = path.read_bytes()
    need(raw.endswith(b"\n"), f"unfinished JSONL in {path.name}")
    return [json.loads(line) for line in raw.splitlines()]


def integer(value, minimum=0):
    return type(value) is int and value >= minimum


def at(rows, event):
    matches = [row for row in rows if row["event"] == event]
    need(len(matches) <= 1, f"duplicate {event}")
    return matches[0]["ns"] if matches else None


def identity(vote):
    need(vote["type"] in VOTES and type(vote["reject"]) is bool, "vote type")
    for field in ("from", "to", "term"):
        need(integer(vote[field], 1), f"invalid vote {field}")
    need(vote["from"] != vote["to"], "vote must cross local processes")
    return tuple(vote[key] for key in ("type", "from", "to", "term", "reject"))


def audit(plan, spawn, members):
    omit = plan["omit_member"]
    expected = [slot for slot in (2, 0, 1) if slot != omit]
    need(plan["order"] == [2, 0, 1] and len(plan["delays_ms"]) == 3
         and all(integer(ms) and ms <= 2000 for ms in plan["delays_ms"])
         and type(plan["barrier"]) is bool and type(plan["only"]) is bool
         and omit in (None, 0, 1, 2), "invalid startup plan")
    need(len(spawn) == 2 * len(expected), "incomplete spawn boundaries")
    need(all(a["ns"] <= b["ns"] for a, b in zip(spawn, spawn[1:])), "nonmonotonic spawn time")
    pids, ids, rows_by_event = {}, {}, defaultdict(list)
    summaries, issues = [], []
    for i, slot in enumerate(expected):
        start, end = spawn[i*2:i*2+2]
        need(start["slot"] == end["slot"] == slot and start["event"] == "spawn_begin"
             and end["event"] == "spawn_return" and start["pid"] is None
             and integer(end["pid"], 1), "spawn identity/order")
        need(end["pid"] not in pids.values(), "shared child PID")
        pids[slot] = end["pid"]
    for slot, rows in sorted(members.items()):
        if not rows:
            issues.append(f"missing_member_{slot}")
            continue
        need(slot in pids, "unexpected process startup journal")
        last = 0
        terms = []
        for i, row in enumerate(rows):
            need((row["seq"], row["slot"], row["pid"]) == (i, slot, pids[slot])
                 and integer(row["ns"]) and row["ns"] >= last and row["ns"] >=
                 next(record["ns"] for record in spawn if record["slot"] == slot),
                 "journal sequence, timestamp or process identity")
            last = row["ns"]
            rows_by_event[row["event"]].append(row)
            if row["event"] == "state":
                observed = row["data"]
                raft_id, term = observed["local_id"], observed["term"]
                need(integer(raft_id, 1) and integer(term), "invalid state identity")
                need(slot == ids.setdefault(raft_id, slot) and
                     not (terms and terms[-1] > term), "identity or term changed")
                terms.append(term)
        wanted = ("bind_delay", "bind_begin", "bind_ok", "serve_polled_pending", "first_tick",
                  "leader_observed", "closed")
        bounds = {kind: at(rows, kind) for kind in wanted}
        for kind, ns in bounds.items():
            if ns is None:
                issues.append(f"slot_{slot}_{kind}_missing")
        listener = [bounds[key] for key in wanted[:4] if bounds[key] is not None]
        need(listener == sorted(listener), "listener clock order")
        planned_delay = plan["delays_ms"][slot]
        if bounds["bind_delay"] is not None:
            need(next(row["data"]["ms"] for row in rows if row["event"] == "bind_delay")
                 == planned_delay, "delay differs from plan")
            if bounds["bind_begin"] is not None:
                need(bounds["bind_begin"] - bounds["bind_delay"] >= planned_delay * 1_000_000,
                     "observed delay shorter than assigned delay")
        campaign = at(rows, "campaign_begin")
        need(campaign is None or slot == 2, "foreign bootstrap campaign")
        if slot == 2 and campaign is None:
            issues.append("slot_2_campaign_begin_missing")
        if not terms:
            issues.append(f"slot_{slot}_state_missing")
        need(bounds["closed"] is None or rows[-1]["event"] == "closed", "record after close")
        gate = {}
        for point in (("tick", "campaign") if slot == 2 else ("tick",)):
            gate[point] = {
                kind:at([row for row in rows if row["event"] == kind and
                         row["data"].get("point") == point], kind)
                for kind in ("barrier_wait", "barrier_release")}
        summaries.append({"slot":slot, "bounds":bounds, "events":len(rows), "pid":pids[slot],
                          "terms":list(dict.fromkeys(terms)),
                          "campaign_begin":campaign,"gate":gate})
    need(len(ids) == len(set(ids.values())), "multiple local Raft identities on one slot")
    bind = {row["slot"]:row["bounds"]["bind_begin"] for row in summaries}
    expected = {key: defaultdict(list) for key in ("vote_send_submit", "vote_send_return",
                                                   "vote_step_begin", "vote_step_return")}
    for label, grouped in expected.items():
        for row in rows_by_event[label]:
            data = row["data"]["vote"] if label == "vote_send_return" else row["data"]
            key = identity(data)
            # Sender and receiver identity checks are independent of clock order.
            local_id = data["to" if label.startswith("vote_step") else "from"]
            need(ids.get(local_id) == row["slot"], "vote observed on wrong member")
            grouped[key].append(row)

    early = []
    uncertain = []
    for key, submissions in expected["vote_send_submit"].items():
        target = ids.get(key[2])
        boundary = bind.get(target)
        all_returns = expected["vote_send_return"].get(key, [])
        # For identical retries the trace cannot infer which return belongs to
        # which submit. Count only unambiguous single-attempt witnesses here.
        if len(submissions) != 1 or len(all_returns) != 1:
            if boundary is not None and any(row["ns"] < boundary for row in submissions):
                uncertain.append({"type":key[0],"target_slot":target,
                                  "reason":"duplicate_or_unreturned_submission"})
            continue
        submit, returned = submissions[0], all_returns[0]
        result = returned["data"]
        need(submit["ns"] <= returned["ns"], "vote return before submission")
        if boundary is None or submit["ns"] >= boundary:
            continue
        if returned["ns"] < boundary and result["connect_error"] is True and result["http_status"] is None:
            need(not any(row["ns"] < boundary for row in expected["vote_step_begin"].get(key, [])),
                 "a before-bind connect error has a conflicting recipient step")
            early.append({"type":key[0],"source_slot":submit["slot"],"target_slot":target,
                          "term":key[3],"submit_ns":submit["ns"],"return_ns":returned["ns"],
                          "bind_begin_ns":boundary})
        else:
            uncertain.append({"type":key[0],"target_slot":target,
                              "reason":"return_or_error_kind_does_not_prove_prebind_failure"})
    if plan["barrier"]:
        serving = [row["bounds"]["serve_polled_pending"] for row in summaries]
        started = [point for row in summaries for point in (row["bounds"]["first_tick"],
                   row["campaign_begin"]) if point is not None]
        need(not started or len(serving) == 3 and None not in serving and min(started) >= max(serving),
             "election before all serving witnesses in barrier mode")
        for row in summaries:
            endpoints = {"tick":row["bounds"]["first_tick"],"campaign":row["campaign_begin"]}
            for point, pair in row["gate"].items():
                wait, release, call = pair["barrier_wait"], pair["barrier_release"], endpoints[point]
                if wait is None or release is None or call is None:
                    issues.append(f"slot_{row['slot']}_{point}_barrier_boundary_missing")
                else:
                    need(len(serving) == 3 and None not in serving and
                         wait <= release <= call and max(serving) <= release, "invalid barrier witness")
    else:
        need(not any(row["event"].startswith("barrier_") for rows in members.values() for row in rows),
             "barrier active in a passive run")
    return {"schema_version":1,"qualification":False,"plan":plan,"members":summaries,
            "early_attempts":early,"ambiguous":uncertain,"missing_evidence":issues,
            "vote_counts":{label:sum(len(rows) for rows in grouped.values())
                           for label, grouped in expected.items()}}


def evidence(directory, trace):
    manifest = json.loads((directory / "manifest.json").read_bytes())["files"]
    for subject, digest in manifest.items():
        leaf = directory / subject
        need(leaf.parent == directory and leaf.is_file() and not leaf.is_symlink(),
             "unexpected evidence path")
        need(hashlib.sha256(leaf.read_bytes()).hexdigest() == digest, "evidence checksum")
    note = json.loads((directory / "verdict.json").read_bytes())
    summary = {"sealed":True,"harness_succeeded":note["passed"], "blocks":note["attempted_blocks"],
               "preload_present": "preload.json" in manifest}
    for name in ("owners-initial.json", "owners-stable.json"):
        if name in manifest:
            doc = json.loads((directory / name).read_bytes())
            observed = doc["observation"].get("Ok")
            summary[name.split(".")[0]] = {
                "passed":doc["passed"], "leader_slot":observed["leader_slot"] if observed else None,
                "term":observed["placement"]["leader"]["term"] if observed else None,
                "owner_pairs":len(observed["owners"]) if observed else None,
            }
    if "startup-only.json" in manifest:
        receipt = json.loads((directory / "startup-only.json").read_bytes())
        need(note["passed"] and receipt.get("admitted") and summary["blocks"] == 0
             and not summary["preload_present"] and receipt["planned_gets"] == receipt["warmup_gets"]
             == receipt["preload_operations"] == 0, "unexpected load in startup-only")
        need(trace["plan"]["only"] and not trace["missing_evidence"] and len(trace["members"]) == 3
             and all(row["terms"] and row["terms"][-1] == 1 for row in trace["members"]),
             "startup receipt lacks positive witnesses")
        reference = json.loads((directory / "owners-reference.json").read_bytes())["reference"]
        need("owners-reference.json" in manifest and reference["leader_slot"] == 2
             and len(reference["owners"]) == 271, "unexpected startup owner reference")
        expected_pids = [row["pid"] for row in trace["members"]]
        for name in ("owners-initial.json", "owners-stable.json"):
            need(name in manifest, "missing owner boundary")
            doc = json.loads((directory / name).read_bytes())
            actual = doc["observation"].get("Ok")
            need(doc["passed"] and doc["reference_sha256"] ==
                 json.loads((directory / "owners-reference.json").read_bytes())["sha256"]
                 and doc["map_sha256"] == reference["map_sha256"]
                 and actual["leader_slot"] == 2 and actual["placement"]["leader"]["term"] == 1
                 and actual["owners"] == reference["owners"] and doc["member_pids"] == expected_pids,
                 "owner, term or identity differs at native admission")
        summary["eligible_prebind_evidence"] = bool(trace["early_attempts"])
        summary["startup_only_passed"] = True
    else:
        summary["startup_only_passed"] = False
        summary["eligible_prebind_evidence"] = False
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("startup", type=Path)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    source = args.startup
    registration = json.loads((source / "plan.json").read_bytes())
    result = audit(registration, jsonl(source / "spawn.jsonl"),
                   {slot:jsonl(source / f"member-{slot}.jsonl") for slot in range(3)})
    if args.evidence:
        result["evidence"] = evidence(args.evidence, result)
    print(json.dumps(result, indent=2, sort_keys=True))
