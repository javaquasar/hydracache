"""Verify registered §163 starts and the bounded term refusal from sealed archives."""
import argparse
from copy import deepcopy
from datetime import datetime
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import sys
import tarfile


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from startup import analyze


PERIOD = 50_000_000
TICKS = 16
TERM_ERROR = "local startup expected the first election term"
MAP = "710c5fcdcae0dd9dfc8fe104a14f32e4c37f51e40d3afb4f22d146ac6e8a3a77"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(body):
    return hashlib.sha256(body).hexdigest()


def load_archive(path, side):
    raw = path.read_bytes()
    require(len(raw) == side["bytes"] and sha(raw) == side["sha256"], "outer archive pin differs")
    blobs = {}
    with tarfile.open(path, "r|gz") as archive:
        for item in archive:
            parts = PurePosixPath(item.name).parts
            require(item.isfile() and item.name not in blobs and len(blobs) < 400
                    and item.size <= 8_000_000 and re.fullmatch(r"[a-zA-Z0-9._/-]+", item.name)
                    and PurePosixPath(item.name).as_posix() == item.name
                    and not item.name.startswith("/") and ".." not in parts, "invalid member")
            blobs[item.name] = archive.extractfile(item).read()
    manifest = blobs.pop("SHA256SUMS")
    seal = "".join(sha(blobs[name]) + "  " + name + "\n" for name in sorted(blobs)).encode()
    require(manifest == seal and side["files"] == len(blobs) + 1, "archive membership or seal differs")
    return blobs


def lines(blob):
    require(blob.endswith(b"\n"), "journal has an incomplete line")
    return [json.loads(row) for row in blob.splitlines()]


def selected(rows, event):
    return [r for r in rows if r["event"] == event]


def at(rows, event, point=None):
    values = [r for r in rows if r["event"] == event and (point is None or r["data"]["point"] == point)]
    require(len(values) == 1, f"missing or repeated {event} {point or ''}".strip())
    return values[0]


def timer(rows, position, all_serving):
    origin = at(rows, "timer_origin")
    before, after = [origin["data"][key] for key in ("before_ns", "after_ns")]
    first_poll = at(rows, "timer_first_poll")["ns"]
    first = at(rows, "first_tick")["ns"]
    wait = at(rows, "barrier_wait", "tick")["ns"]
    release = at(rows, "barrier_release", "tick")["ns"]
    require(origin["data"]["period_ns"] == PERIOD
            and origin["data"]["gate_placement"] == (
                "before_timer" if position == "early" else "after_first_poll")
            and 0 <= before <= after <= origin["ns"] <= first_poll <= first and wait <= release <= first
            and all_serving <= release, "timer order or period differs")
    require(release <= before if position == "early" else first_poll <= wait,
            "gate does not surround the expected timer boundary")
    calls = selected(rows, "tick_call")
    returns = selected(rows, "tick_return")
    require(len(calls) == len(returns) == TICKS, "tick witness is incomplete")
    overdue, uncertain, gaps = [], [], []
    for i, (call, returned) in enumerate(zip(calls, returns, strict=True)):
        offset = i * PERIOD
        require(call["data"] == {"index": i, "due_offset_ns": offset}
                and returned["data"] == {"index": i, "succeeded": True}
                and max(first, release, before+offset) <= call["ns"] <= returned["ns"], "incorrect tick")
        if i:
            require(returns[i-1]["ns"] <= call["ns"], "overlapping ticks")
            gaps.append(call["ns"] - calls[i-1]["ns"])
            if after + offset <= release:
                overdue.append(i)
            elif before + offset <= release:
                uncertain.append(i)
    if position == "early":
        require(not overdue and not uncertain, "early barrier permits overdue deadlines")
    closed = at(rows, "closed")["ns"]
    require(returns[-1]["ns"] <= closed and rows[-1]["event"] == "closed", "journal closed too early")
    return dict(calls=len(calls), returns=len(returns), overdue_indices=overdue,
                uncertain_indices=uncertain, short_gaps=sum(gap < PERIOD//2 for gap in gaps),
                min_gap_ns=min(gaps), origin_width_ns=after-before, gate_wait_ns=release-wait,
                release_ns=release, last_return_ns=returns[-1]["ns"], closed_ns=closed)


def observe(doc, boundary, ref, pin, pids):
    require(doc["boundary"] == boundary and doc["member_pids"] == pids
            and doc["reference_sha256"] == pin, "native boundary pin or process identity differs")
    if not doc["passed"]:
        return None
    observation = doc["observation"]["Ok"]
    require(doc["map_sha256"] == ref["map_sha256"] == MAP and observation["owners"] == ref["owners"]
            and observation["leader_slot"] == ref["leader_slot"] == 2, "native owner map differs")
    return observation["placement"]


def checked_archive(runs, spec):
    tag = spec["tag"]
    side = json.loads((runs / (tag+".json")).read_bytes())
    blobs = load_archive(runs / (tag+".tar.gz"), side)
    return audit_archive(blobs, side, spec)


def audit_archive(blobs, side, spec):
    tag = spec["tag"]

    def doc(name):
        return json.loads(blobs[name])

    receipt = doc("receipt.json")
    config = doc("config.json")
    require(receipt == side["receipt"] and receipt["tag"] == tag, "attempt identity differs")
    require(receipt["scope"] == "local_loopback" and receipt["qualification"] is False
            and config["network"] == {"kind": "local_loopback"} and config["quickack_variant"] == "E"
            and receipt["shape"] == "startup" and receipt["family"] == "startup"
            and receipt["barrier"] is True and not receipt["omit_member"] and not receipt["omit_tick"],
            "scope or experiment differs")
    require(all(receipt[key] == spec[key] for key in ("harness_sha256", "server_sha256")),
            "trial binary differs from registered pair")
    if "overlay_sha256" in spec:
        require(receipt["overlay_sha256"] == spec["overlay_sha256"], "trial overlay differs")
    initial_time, final_time = [datetime.fromisoformat(receipt[key]) for key in ("started", "finished")]
    require(initial_time.tzinfo and final_time.tzinfo and initial_time <= final_time, "attempt clock order")
    reference = doc("reference.json")
    require(reference["build"] == {"harness_sha256": receipt["harness_sha256"],
                                  "daemon_sha256": receipt["server_sha256"]}, "native pair differs")
    roster = reference["roster"]
    pairs = reference["owners"]
    ordered = ["od7-fixed-owners-v1", dict(ports=roster["ports"], identities=roster["identities"]),
               reference["leader_slot"], [dict(primary=p["primary"], backup=p["backup"]) for p in pairs]]
    map_digest = sha(json.dumps(ordered, ensure_ascii=False, separators=(",", ":")).encode())
    require(reference["map_sha256"] == map_digest == MAP and reference["leader_slot"] == 2
            and len(pairs) == 271, "unexpected registered map")
    ref_sha = sha(blobs["reference.json"])
    sealed = doc("evidence/manifest.json")["files"]
    native = {n.removeprefix("evidence/"): sha(v) for n,v in blobs.items()
              if n.startswith("evidence/") and n != "evidence/manifest.json"}
    require(native == sealed, "native evidence manifest differs")
    note = doc("evidence/verdict.json")
    require(note["attempted_blocks"] == 0 and not any("preload" in n or n.startswith("block-") for n in sealed),
            "start attempted workload")
    require(note["passed"] == (receipt["exit_code"] == 0 == receipt["native_exit"]),
            "native verdict differs from exit")
    plan = doc("startup/plan.json")
    require(plan == dict(order=[2,0,1], delays_ms=spec["delays_ms"], barrier=True, only=True,
                         omit_tick=None, omit_member=None)
            and [int(part) for part in receipt["delays"].split(",")] == spec["delays_ms"],
            "startup-only input differed")
    spawn = lines(blobs["startup/spawn.jsonl"])
    members = {i: lines(blobs[f"startup/member-{i}.jsonl"]) for i in range(3)}
    timeline = analyze.audit(plan, spawn, members)
    require(not timeline["missing_evidence"] and not timeline["early_attempts"] and not timeline["ambiguous"],
            "incomplete startup journal or early ballot")
    pids = [r["pid"] for r in timeline["members"]]
    journal_terms = [r["terms"] for r in timeline["members"]]
    all_serving = max(at(rows, "serve_polled_pending")["ns"] for rows in members.values())
    timer_results = [timer(rows, spec["position"], all_serving) for rows in members.values()]
    for i, rows in members.items():
        require(blobs[f"startup/closed-{i}"] == b"" and blobs["startup/stop"] == b"",
                "missing close marker")
        require(all(r["ns"] >= all_serving for r in selected(rows, "vote_send_submit")),
                "vote submitted before all listeners serve")
    campaign = at(members[2], "campaign_begin")["ns"]
    require(all_serving <= at(members[2], "barrier_release", "campaign")["ns"] <= campaign,
            "campaign precedes listeners")
    observations = {}
    placements = {}
    for boundary in ("initial", "stable", "startup-final"):
        name = f"owners-{boundary}.json"
        if name in sealed:
            boundary_doc = doc("evidence/"+name)
            placement = observe(boundary_doc, boundary, reference, ref_sha, pids)
            if placement:
                placements[boundary] = placement
            raw_observed = boundary_doc["observation"].get("Ok")
            observations[boundary] = dict(passed=boundary_doc["passed"],
                term=raw_observed["placement"]["leader"]["term"] if raw_observed else None,
                leader=raw_observed["leader_slot"] if raw_observed else None)
    drain = (doc("startup/refused-tick-drain.json")
             if "startup/refused-tick-drain.json" in blobs else None)
    if note["passed"]:
        require(note["map_sha256"] == MAP and note["reference_sha256"] == ref_sha
                and "term-probe-163.json" not in sealed and drain is None, "wrong admitted map or scope")
        require(placements.keys() == {"initial", "stable", "startup-final"}
                and placements["initial"] == placements["stable"] == placements["startup-final"]
                and placements["stable"]["leader"]["term"] == 1
                and all(terms[-1] == 1 for terms in journal_terms), "stable owner witness differs")
        require(doc("evidence/startup-only.json") == dict(admitted=True, election_term=1, planned_gets=0,
                    warmup_gets=0, preload_operations=0), "incomplete startup-only receipt")
        owner = doc("evidence/owner-controls-162.json")
        require(owner["control"] == "cloned_stable_observation" and owner["role_swaps_rejected"] == list(range(271))
                and owner["alternate_leaders_rejected"] == [0,1]
                and owner["changed_term_rejected"] is owner["restored_accepted"] is True, "mutations not rejected")
        require(not spec.get("term_control", tag.endswith("-term")), "higher term was admitted")
        outcome = "passed"
    else:
        require("startup-only.json" not in sealed and "owner-controls-162.json" not in sealed,
                "refused attempt shows admission")
        require(drain and drain["target_tick_returns"] == TICKS and drain["stop_created"] is True
                and drain["closed"] == [True]*3 and drain["observed_before_stop"] == [TICKS]*3
                and drain["observed_after_close"] == [TICKS]*3 and drain["placement_admitted"] is False,
                "refusal did not seal the full tick drain")
        if spec.get("term_control", tag.endswith("-term")):
            require(note["error"] == TERM_ERROR and drain["boundary"] == "term"
                    and placements.keys() == {"initial", "stable"}
                    and placements["initial"] == placements["stable"]
                    and placements["stable"]["leader"]["term"] == 1
                    and all(terms[-1] == 1 for terms in journal_terms), "term branch was not observed")
            receipt_input = doc("evidence/term-probe-163.json")
            old = placements["stable"]
            controlled = deepcopy(old)
            controlled["leader"]["term"] = 2
            require(receipt_input == dict(schema_version=1, controlled_input=True, actual_initial_term=1,
                      actual_stable_term=1, initial_probe=controlled, stable_probe=controlled, member_pids=pids),
                    "controlled placements differ from live input")
            outcome = "controlled_term_refused"
        else:
            require("term-probe-163.json" not in sealed, "unexpected term input substitution")
            if drain["boundary"] in {"initial", "stable", "startup-final"}:
                boundary = drain["boundary"]
                require(not observations[boundary]["passed"]
                        and doc(f"evidence/owners-{boundary}.json")["error"] == note["error"],
                        "refusal reason differs at the native boundary")
            elif drain["boundary"] == "term":
                term = placements["stable"]["leader"]["term"]
                require(note["error"] == TERM_ERROR and placements["initial"] == placements["stable"]
                        and term > 1 and all(term in terms for terms in journal_terms),
                        "live term refusal lacks evidence")
            else:
                raise ValueError("unexpected refused condition")
            outcome = "native_start_refused"
    return (dict(tag=tag, outcome=outcome, archive_sha256=side["sha256"], position=spec["position"],
                 delays_ms=spec["delays_ms"], member_timers=timer_results, observations=observations,
                 ballots=timeline["vote_counts"], journal_terms=journal_terms, preload=0, get_blocks=0,
                 refusal_boundary=drain["boundary"] if drain else None), initial_time, final_time)


def replay(runs, registrations):
    raw = [path.read_bytes() for path in registrations]
    cases = [case for body in raw for case in json.loads(body)["startup_cases"]]
    tags = [r["tag"] for r in cases]
    require(len(set(tags)) == len(tags) > 0 and all(re.fullmatch(r"z\d\d-(early|late)-[a-z0-9]+", t) for t in tags),
            "invalid registered tags")
    results = []
    previous_finish = None
    for case in cases:
        tag = case["tag"]
        require(case["position"] in ("early", "late") and len(case["delays_ms"]) == 3
                and all(type(delay) is int and delay in (0,400) for delay in case["delays_ms"])
                and sum(case["delays_ms"]) <= 400, "invalid startup controls")
        if not (runs / (tag+".tar.gz")).is_file():
            results.append(dict(tag=tag, outcome="unissued"))
            continue
        try:
            result, began, completed = checked_archive(runs, case)
            require(previous_finish is None or previous_finish <= began, "attempt overlaps or is out of order")
            previous_finish = completed
            results.append(result)
        except ValueError as exc:
            reason = str(exc) if type(exc) is ValueError else type(exc).__name__
            results.append(dict(tag=tag, outcome="evidence_incomplete", reason=reason))
        except (KeyError, TypeError, OSError, tarfile.TarError) as exc:
            results.append(dict(tag=tag, outcome="evidence_incomplete", reason=type(exc).__name__))
    return dict(qualification=False, registration_hashes=[sha(body) for body in raw], rows=results)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--runs", required=True, type=Path)
    cli.add_argument("--registration", required=True, action="append", type=Path)
    cli.add_argument("--out", required=True, type=Path)
    args = cli.parse_args()
    result = replay(args.runs, args.registration)
    with args.out.open("x", encoding="utf-8", newline="\n") as out:
        json.dump(result, out, sort_keys=True, indent=2)
        out.write("\n")
    for row in result["rows"]:
        print(row["tag"], row["outcome"], row.get("reason", ""))
    sys.exit(0 if all(row["outcome"] in {"passed", "controlled_term_refused"} for row in result["rows"]) else 2)
